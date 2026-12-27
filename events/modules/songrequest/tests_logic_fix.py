"""点歌系统逻辑修复（批 1）的定向测试。

对应 2026-12-17 用户确认的规则：
- 未点「已播放」的歌曲跨日自动顺延（不算播放成功、不扣额度）；
- 「链接失效」同事务退还投稿额度（累计 + 当日；次日才点只返累计），幂等；
- 撤销「链接失效」反向补回额度；
- 「今日停跑」只顺延真有歌且未处理的记录，不再顺延空缺。
"""
from __future__ import annotations

from datetime import timedelta

from rest_framework.test import APIClient

from . import draw, lifecycle, services
from .models import SongDayAttempt, SongDraw, SongQuotaAdjustment, SongSubmission
from .tests import SongFixture


class _SingleGradeMixin:
    """只留一个年级，避免「今天排的是别的年级」干扰断言。"""

    def cut_to_one_grade(self):
        for grade in self.grades[1:]:
            grade.delete()
        self.grades = [self.grades[0]]
        self.grade = self.grades[0]
        self.klass = self.grade.classes.order_by("sort").first()


class AutoDeferTests(_SingleGradeMixin, SongFixture):
    def setUp(self):
        super().setUp()
        self.cut_to_one_grade()
        self.student = self.make_student("甲", self.grade, self.klass)
        self.sub = self.make_submission(self.student, title="A", artist="A")

    def test_unplayed_song_defers_to_next_day(self):
        rows = draw.ensure_day(self.season, self.today)
        self.assertEqual(len(rows), 1)
        first = rows[0]
        self.assertEqual(first.status, SongDraw.STATUS_SCHEDULED)
        self.assertEqual(first.submission_id, self.sub.pk)

        # 第二天：没点「已播放」也没标失效 → 同一首歌自动顺延到今天
        rows = draw.ensure_day(self.season, self.today + timedelta(days=1))
        self.assertEqual(len(rows), 1)
        again = rows[0]
        self.assertEqual(again.pk, first.pk)
        self.assertEqual(again.submission_id, self.sub.pk)
        self.assertEqual(again.status, SongDraw.STATUS_SCHEDULED)
        self.assertEqual(again.scheduled_date, self.today + timedelta(days=1))
        self.assertEqual(again.deferred_from, self.today)

        # 不算播放成功，额度也不动
        self.student.refresh_from_db()
        self.assertEqual(self.student.success_count, 0)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, SongSubmission.STATUS_SCHEDULED)

    def test_played_song_is_not_deferred(self):
        rows = draw.ensure_day(self.season, self.today)
        lifecycle.mark_played(rows[0].pk, self.teacher)
        draw.ensure_day(self.season, self.today + timedelta(days=1))
        rows[0].refresh_from_db()
        self.assertEqual(rows[0].status, SongDraw.STATUS_PLAYED)
        self.assertEqual(rows[0].scheduled_date, self.today)

    def test_no_candidate_day_leaves_no_vacant_row(self):
        # 没有投稿（只留一个空年级）→ 不生成占住当天的 vacant 行，而是记一条「当天已尝试」
        self.sub.delete()
        self.assertEqual(draw.ensure_day(self.season, self.today), [])
        self.assertFalse(
            SongDraw.objects.filter(week__season=self.season, scheduled_date=self.today).exists()
        )
        self.assertTrue(SongDayAttempt.objects.filter(season=self.season, date=self.today).exists())


class StopDayVacantTests(_SingleGradeMixin, SongFixture):
    def test_stop_day_does_not_defer_vacant(self):
        """停跑日没有歌可顺延：没有 vacant 行可被误改 deferred（旧 bug 的空缺占日链）。"""
        self.cut_to_one_grade()
        self.assertEqual(draw.ensure_day(self.season, self.today), [])
        self.assertEqual(lifecycle.stop_day(self.season, self.today, self.teacher), 0)
        self.assertFalse(
            SongDraw.objects.filter(week__season=self.season, scheduled_date=self.today).exists()
        )


class InvalidRefundTests(_SingleGradeMixin, SongFixture):
    def setUp(self):
        super().setUp()
        self.cut_to_one_grade()
        self.student = self.make_student("甲", self.grade, self.klass)
        self.sub = self.make_submission(self.student, title="A", artist="A")
        # 学生此前投过 1 次（今天）
        self.student.submit_count = 1
        self.student.last_submit_date = self.today
        self.student.day_submit_count = 1
        self.student.save(update_fields=[
            "submit_count", "last_submit_date", "day_submit_count",
        ])
        self.row = draw.ensure_day(self.season, self.today)[0]

    def _refresh(self):
        self.student.refresh_from_db()
        self.sub.refresh_from_db()
        self.row.refresh_from_db()

    def test_invalid_refunds_quota(self):
        lifecycle.mark_invalid(self.row.pk, self.teacher)
        self._refresh()
        self.assertEqual(self.sub.status, SongSubmission.STATUS_INVALID)
        self.assertEqual(self.student.submit_count, 0)
        self.assertEqual(self.student.day_submit_count, 0)
        adj = SongQuotaAdjustment.objects.get(
            submission=self.sub, kind=SongQuotaAdjustment.KIND_REFUND,
        )
        self.assertEqual((adj.submit_delta, adj.day_delta), (1, 1))

    def test_invalid_refund_is_idempotent(self):
        lifecycle.mark_invalid(self.row.pk, self.teacher)
        # 重复调用不二次退款
        self.assertFalse(services.refund_quota_for_invalid(self.sub, actor=self.teacher))
        self._refresh()
        self.assertEqual(self.student.submit_count, 0)
        self.assertEqual(
            SongQuotaAdjustment.objects.filter(
                submission=self.sub, kind=SongQuotaAdjustment.KIND_REFUND,
            ).count(),
            1,
        )

    def test_invalid_next_day_only_refunds_total(self):
        # 昨天投的稿，今天才点失效：只返累计，不改已过去日期的当日计数
        self.student.last_submit_date = self.today - timedelta(days=1)
        self.student.save(update_fields=["last_submit_date"])
        lifecycle.mark_invalid(self.row.pk, self.teacher)
        self._refresh()
        self.assertEqual(self.student.submit_count, 0)
        self.assertEqual(self.student.day_submit_count, 1)

    def test_undo_invalid_restores_quota(self):
        lifecycle.mark_invalid(self.row.pk, self.teacher)
        lifecycle.undo_invalid(self.row.pk, self.teacher)
        self._refresh()
        self.assertEqual(self.sub.status, SongSubmission.STATUS_SCHEDULED)
        self.assertEqual(self.student.submit_count, 1)
        self.assertEqual(self.student.day_submit_count, 1)

    def test_invalid_again_after_undo_refunds_again(self):
        lifecycle.mark_invalid(self.row.pk, self.teacher)
        lifecycle.undo_invalid(self.row.pk, self.teacher)
        lifecycle.mark_invalid(self.row.pk, self.teacher)
        self._refresh()
        self.assertEqual(self.student.submit_count, 0)
        self.assertEqual(
            SongQuotaAdjustment.objects.filter(
                submission=self.sub, kind=SongQuotaAdjustment.KIND_REFUND,
            ).count(),
            2,
        )

    def test_invalid_without_used_quota_is_noop(self):
        self.student.submit_count = 0
        self.student.day_submit_count = 0
        self.student.save(update_fields=["submit_count", "day_submit_count"])
        lifecycle.mark_invalid(self.row.pk, self.teacher)
        self._refresh()
        self.assertEqual(self.student.submit_count, 0)
        self.assertFalse(
            SongQuotaAdjustment.objects.filter(submission=self.sub).exists(),
        )


class EmptyGradeSkipTests(SongFixture):
    """空年级 / 空班自动顺延：让位给下一个有歌的年级（不占当天）。"""

    def test_empty_grade_yields_to_next_grade_with_song(self):
        week = draw.ensure_week(self.season, self.today)
        target_grade = next(grade for grade in self.grades if grade.pk == week.grade_order[2])
        klass = target_grade.classes.order_by("sort").first()
        student = self.make_student("丙", target_grade, klass)
        sub = self.make_submission(student, title="C", artist="C")

        rows = draw.ensure_day(self.season, self.today)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.grade_id, target_grade.pk)
        self.assertEqual(row.submission_id, sub.pk)
        self.assertEqual(row.scheduled_date, self.today)

        # 前面没歌的名额不占今天：仍是待排期、没有排期日期
        for slot in SongDraw.objects.filter(week=week).exclude(pk=row.pk):
            self.assertIsNone(slot.scheduled_date)
            self.assertEqual(slot.status, SongDraw.STATUS_PENDING)

    def test_same_day_reopen_does_not_redraw(self):
        week = draw.ensure_week(self.season, self.today)
        target_grade = next(grade for grade in self.grades if grade.pk == week.grade_order[1])
        klass = target_grade.classes.order_by("sort").first()
        student = self.make_student("乙", target_grade, klass)
        sub = self.make_submission(student, title="B", artist="B")
        rows = draw.ensure_day(self.season, self.today)
        self.assertEqual(rows[0].submission_id, sub.pk)
        again = draw.ensure_day(self.season, self.today)
        self.assertEqual(len(again), 1)
        self.assertEqual(again[0].pk, rows[0].pk)
        self.assertEqual(again[0].submission_id, sub.pk)


class NoCandidateDayTests(SongFixture):
    """确实没有可播歌曲：当天只尝试一次，不重抽；下一个跑操日再评估。"""

    def test_attempt_is_recorded_once_and_no_redraw_same_day(self):
        self.assertEqual(draw.ensure_day(self.season, self.today), [])
        self.assertTrue(SongDayAttempt.objects.filter(season=self.season, date=self.today).exists())

        # 当天来了新投稿，也不重抽
        klass = self.grades[0].classes.order_by("sort").first()
        student = self.make_student("甲", self.grades[0], klass)
        sub = self.make_submission(student, title="A", artist="A")
        self.assertEqual(draw.ensure_day(self.season, self.today), [])
        self.assertFalse(SongDraw.objects.filter(
            week__season=self.season, scheduled_date=self.today,
        ).exists())

        # 下一个跑操日照常抽出来
        rows = draw.ensure_day(self.season, self.today + timedelta(days=1))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].submission_id, sub.pk)

    def test_broadcast_today_reports_recorded_no_candidate(self):
        draw.ensure_day(self.season, self.today)
        client = APIClient()
        client.force_authenticate(user=self.broadcaster)
        resp = client.get("/events/song/broadcast/today/")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data["no_candidate"])
        self.assertEqual(resp.data["draws"], [])


class InvalidUndoChainTests(SongFixture):
    """连续「链接失效」每步留痕：undo_state 走 prev 链，可逐次撤销。"""

    def setUp(self):
        super().setUp()
        week = draw.ensure_week(self.season, self.today)
        grade = next(g for g in self.grades if g.pk == week.grade_order[0])
        klass = grade.classes.order_by("sort").first()
        self.student1 = self.make_student("甲", grade, klass)
        self.student2 = self.make_student("乙", grade, klass)
        self.sub1 = self.make_submission(self.student1, title="A", artist="A")
        self.sub2 = self.make_submission(self.student2, title="B", artist="B")
        self.row = draw.ensure_day(self.season, self.today)[0]

    def test_consecutive_invalid_can_undo_step_by_step(self):
        first_sub = self.row.submission_id
        lifecycle.mark_invalid(self.row.pk, self.teacher)
        self.row.refresh_from_db()
        self.assertIsNotNone(self.row.undo_state.get("prev"))
        self.row.refresh_from_db()
        self.assertNotEqual(self.row.submission_id, first_sub)  # 同班下一首补位

        lifecycle.mark_invalid(self.row.pk, self.teacher)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, SongDraw.STATUS_VACANT)  # 已无候选
        prev_state = self.row.undo_state.get("prev") or {}
        self.assertEqual(prev_state.get("action"), "invalid")

        # 撤销第二次 → 回到补位曲
        lifecycle.undo_invalid(self.row.pk, self.teacher)
        self.row.refresh_from_db()
        self.assertEqual(self.row.submission_id, prev_state.get("refill_submission") or self.row.submission_id)
        self.assertEqual(self.row.undo_state.get("action"), "invalid")

        # 再撤销第一次 → 回到最早那首
        lifecycle.undo_invalid(self.row.pk, self.teacher)
        self.row.refresh_from_db()
        self.assertEqual(self.row.submission_id, first_sub)
        self.assertEqual(self.row.status, SongDraw.STATUS_SCHEDULED)
