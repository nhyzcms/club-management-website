"""点歌系统逻辑修复（批 1）的定向测试。

对应 2026-12-17 用户确认的规则：
- 未点「已播放」的歌曲跨日自动顺延（不算播放成功、不扣额度）；
- 「链接失效」同事务退还投稿额度（累计 + 当日；次日才点只返累计），幂等；
- 撤销「链接失效」反向补回额度；
- 「今日停跑」只顺延真有歌且未处理的记录，不再顺延空缺。
"""
from __future__ import annotations

from datetime import timedelta

from . import draw, lifecycle, services
from .models import SongDraw, SongQuotaAdjustment, SongSubmission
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

    def test_vacant_is_not_redeferred(self):
        # 没有投稿（只留一个空年级）→ 当天 vacant
        self.sub.delete()
        rows = draw.ensure_day(self.season, self.today)
        self.assertEqual(rows[0].status, SongDraw.STATUS_VACANT)
        # 第二天不能再把昨天的 vacant 抓回来当顺延件
        draw.ensure_day(self.season, self.today + timedelta(days=1))
        rows[0].refresh_from_db()
        self.assertEqual(rows[0].status, SongDraw.STATUS_VACANT)
        self.assertEqual(rows[0].scheduled_date, self.today)


class StopDayVacantTests(_SingleGradeMixin, SongFixture):
    def test_stop_day_does_not_defer_vacant(self):
        self.cut_to_one_grade()
        rows = draw.ensure_day(self.season, self.today)
        self.assertEqual(rows[0].status, SongDraw.STATUS_VACANT)
        self.assertEqual(lifecycle.stop_day(self.season, self.today, self.teacher), 0)
        rows[0].refresh_from_db()
        self.assertEqual(rows[0].status, SongDraw.STATUS_VACANT)
        self.assertEqual(rows[0].scheduled_date, self.today)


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
