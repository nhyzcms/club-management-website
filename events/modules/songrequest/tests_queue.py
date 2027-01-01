"""跑操点歌 · 待播队列（SongQueueItem）单元测试。

覆盖：水位补水 / 年级轮转游标 / 选班（有效次数最少）/ 已播放（只认队首）/
链接失效原位补位 + 撤销 / 重抽 + 撤销 / 学生撤回 / 学生改班 / 导出快照比对。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from io import StringIO
from zoneinfo import ZoneInfo
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone

from . import lifecycle, queue, queue_report, services
from .models import (
    SongClass,
    SongGrade,
    SongQueueExport,
    SongQueueItem,
    SongSeason,
    SongStudent,
    SongWeekReport,
    SongSubmission,
)
from .tests import SongFixture


class ConcurrentPlaybackTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_retried_confirmation_in_two_connections_counts_once(self):
        season = SongSeason.objects.create(
            name="concurrent playback", start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31), status=SongSeason.STATUS_ACTIVE,
        )
        grade = SongGrade.objects.create(season=season, key="g1", label="高一")
        klass = SongClass.objects.create(grade=grade, name="1班")
        user = get_user_model().objects.create_user(username="concurrent-playback")
        student = SongStudent.objects.create(season=season, user=user, grade=grade, klass=klass)
        submission = SongSubmission.objects.create(
            season=season, student=student, title="test", artist="test",
            status=SongSubmission.STATUS_APPROVED, platform=SongSubmission.PLATFORM_NETEASE,
        )
        item, = queue.refill(season)
        barrier = Barrier(2, timeout=10)

        def confirm():
            try:
                barrier.wait()
                return queue.mark_played(item.pk, user).status
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            operations = [executor.submit(confirm) for _ in range(2)]
            self.assertEqual([op.result(timeout=20) for op in operations], [queue.PLAYED] * 2)
        student.refresh_from_db()
        submission.refresh_from_db()
        self.assertEqual(student.success_count, 1)
        self.assertEqual(submission.status, SongSubmission.STATUS_PLAYED)
        self.assertEqual(season.audit_logs.filter(action="played").count(), 1)

    @skipUnlessDBFeature("has_select_for_update")
    def test_two_weekly_workers_create_only_one_report_notification(self):
        from messaging.models import Notification

        season = SongSeason.objects.create(
            name="concurrent reports", start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31), status=SongSeason.STATUS_ARCHIVED,
        )
        grade = SongGrade.objects.create(season=season, key="g1", label="高一")
        manager = get_user_model().objects.create_superuser(username="concurrent-reports")
        played_at = datetime(2026, 12, 27, 23, 5, tzinfo=ZoneInfo("Asia/Shanghai"))
        SongQueueItem.objects.create(
            season=season, grade=grade, position=1, status=queue.PLAYED, played_at=played_at,
        )
        barrier = Barrier(2, timeout=10)

        def settle():
            try:
                barrier.wait()
                return queue_report.finalize_week(season, 2026, 52, today=date(2026, 12, 28))
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            workers = [executor.submit(settle) for _ in range(2)]
            self.assertEqual(sum(worker.result(timeout=20) is not None for worker in workers), 1)
        self.assertEqual(SongWeekReport.objects.filter(season=season).count(), 1)
        self.assertEqual(Notification.objects.filter(
            recipient=manager, category="songrequest", event="week_report",
        ).count(), 1)


class QueueTestBase(SongFixture):
    def seed(self, grade: SongGrade, klass: SongClass, n: int = 1, tag: str = "x"):
        """在某个班造 n 个学生 + n 首 approved 投稿。"""
        made = []
        for index in range(n):
            student = self.make_student(
                f"s-{tag}-{grade.key}-{klass.name}-{index}", grade, klass,
            )
            made.append(self.make_submission(
                student,
                title=f"歌 {tag}{grade.key}{klass.name}{index}",
                artist="歌手",
                url_key=f"netease:{tag}{grade.key}{klass.name}{index}".replace("班", "b"),
            ))
        return made

    def set_target(self, target: int):
        self.season.queue_target_size = target
        self.season.save(update_fields=["queue_target_size"])

    def items(self, status=None):
        qs = SongQueueItem.objects.filter(season=self.season).order_by("position", "id")
        if status is not None:
            qs = qs.filter(status=status)
        return list(qs)


class RefillTests(QueueTestBase):
    def test_only_visitor_grade_options_reuse_cached_results(self):
        from .views import _portal_grades

        key = f"songrequest:public-grades:v1:{self.season.pk}"
        cache.delete(key)
        self.addCleanup(cache.delete, key)
        with self.assertNumQueries(2):
            initial = _portal_grades(self.season, authenticated=False)
        self.grades[0].classes.update(active=False)
        with self.assertNumQueries(0):
            self.assertEqual(_portal_grades(self.season, authenticated=False), initial)
        self.assertNotIn(self.grades[0].pk, [
            row["id"] for row in _portal_grades(self.season, authenticated=True)
        ])

    def test_empty_pool_and_grade_options_have_bounded_queries(self):
        from .views import _grades_payload

        with self.assertNumQueries(1):
            self.assertIsNone(queue._next_grade_with_class(self.season))
        self.grades[0].classes.update(active=False)
        with self.assertNumQueries(2):
            rows = _grades_payload(self.season)
        self.assertEqual([r["id"] for r in rows], [g.pk for g in self.grades[1:]])
        self.assertTrue(all(len(r["classes"]) == 2 for r in rows))
        with self.assertNumQueries(2):
            admin = _grades_payload(self.season, include_inactive=True)
        self.assertFalse(admin[0]["classes"][0]["active"])

    def test_batch_candidates_respect_exclusions_and_inactive_classes(self):
        grade = self.grades[0]
        first, second = grade.classes.all()
        excluded, = self.seed(grade, first, tag="exclude")
        self.seed(grade, second, tag="disabled")
        second.active = False
        second.save(update_fields=["active"])
        self.assertIsNone(queue._next_grade_with_class(self.season, exclude_ids=[excluded.pk]))
        self.assertEqual(queue.pick_class(self.season, grade), first)

    def test_refill_fills_to_target_and_rotates_grades(self):
        # 每个年级 1 班各 1 首候选
        for grade in self.grades:
            self.seed(grade, grade.classes.get(name="1班"), 1, tag="a")
        self.season.queue_target_size = 8
        self.season.save(update_fields=["queue_target_size"])

        added = queue.refill(self.season)
        self.assertEqual(len(added), 5)  # 只有 5 首候选，补不满 8 就停手
        self.assertEqual([item.position for item in added], [1, 2, 3, 4, 5])
        self.assertEqual(
            [item.grade.key for item in added], ["g6", "g7", "g1", "g2", "g3"],
        )
        self.season.refresh_from_db()
        self.assertEqual(self.season.last_queued_grade_id, self.grades[-1].pk)
        for item in added:
            self.assertEqual(item.status, SongQueueItem.STATUS_QUEUED)
            self.assertEqual(item.submission.status, SongSubmission.STATUS_SCHEDULED)

    def test_rotation_wraps_and_updates_cursor(self):
        for grade in self.grades:
            self.seed(grade, grade.classes.get(name="1班"), 2, tag="b")
        added = queue.refill(self.season, target=8)
        self.assertEqual(len(added), 8)
        self.assertEqual(
            [item.grade.key for item in added],
            ["g6", "g7", "g1", "g2", "g3", "g6", "g7", "g1"],
        )
        self.season.refresh_from_db()
        self.assertEqual(self.season.last_queued_grade_id, self.grades[2].pk)  # 高一

    def test_pick_class_prefers_least_effective_count(self):
        grade = self.grades[0]
        one = grade.classes.get(name="1班")
        two = grade.classes.get(name="2班")
        self.seed(grade, one, 2, tag="c")
        self.seed(grade, two, 2, tag="d")
        added = queue.refill(self.season, target=2)
        self.assertCountEqual([item.klass_id for item in added], [one.pk, two.pk])

    def test_ties_are_passed_to_random_choice(self):
        grade = self.grades[0]
        classes = list(grade.classes.all())
        for klass in classes:
            self.seed(grade, klass, tag="ties")
        with patch.object(queue.random, "choice", return_value=classes[-1]) as choose:
            self.assertEqual(queue.pick_class(self.season, grade), classes[-1])
        self.assertCountEqual(choose.call_args.args[0], classes)

    def test_no_candidates_leaves_cursor_alone(self):
        self.assertEqual(queue.refill(self.season), [])
        self.season.refresh_from_db()
        self.assertIsNone(self.season.last_queued_grade_id)

    def test_refill_is_idempotent(self):
        grade = self.grades[0]
        self.seed(grade, grade.classes.get(name="1班"), 3, tag="e")
        first = queue.refill(self.season, target=2)
        self.assertEqual(len(first), 2)
        self.assertEqual(queue.refill(self.season, target=2), [])
        self.assertEqual(queue.queued_count(self.season), 2)


class PlayedTests(QueueTestBase):
    def setUp(self):
        super().setUp()
        for grade in self.grades:
            self.seed(grade, grade.classes.get(name="1班"), 2, tag="p")
        self.set_target(4)
        queue.refill(self.season)

    def test_mark_played_only_accepts_head(self):
        items = self.items(status=SongQueueItem.STATUS_QUEUED)
        with self.assertRaises(lifecycle.SongStateError):
            queue.mark_played(items[1].pk, self.broadcaster)

    def test_mark_played_marks_submission_and_refills(self):
        head = queue.queued_items(self.season).first()
        submission = head.submission
        queue.mark_played(head.pk, self.broadcaster)
        head.refresh_from_db()
        submission.refresh_from_db()
        self.assertEqual(head.status, SongQueueItem.STATUS_PLAYED)
        self.assertIsNotNone(head.played_at)
        self.assertEqual(submission.status, SongSubmission.STATUS_PLAYED)
        self.assertEqual(submission.student.__class__.objects.get(pk=submission.student_id).success_count, 1)
        # 播掉一首 → 自动补水，队列回到水位
        self.assertEqual(queue.queued_count(self.season), 4)
        # 已播的班级算有效次数
        self.assertEqual(queue.effective_class_count(self.season, head.klass_id), 1)

    def test_undo_played_only_latest(self):
        first = queue.queued_items(self.season).first()
        queue.mark_played(first.pk, self.broadcaster)
        second = queue.queued_items(self.season).first()
        queue.mark_played(second.pk, self.broadcaster)
        with self.assertRaises(lifecycle.SongStateError):
            queue.undo_played(first.pk, self.broadcaster)
        queue.undo_played(second.pk, self.broadcaster)
        second.refresh_from_db()
        self.assertEqual(second.status, SongQueueItem.STATUS_QUEUED)
        self.assertIsNone(second.played_at)
        second.submission.refresh_from_db()
        self.assertEqual(second.submission.status, SongSubmission.STATUS_SCHEDULED)


class InvalidTests(QueueTestBase):
    def setUp(self):
        super().setUp()
        for grade in self.grades:
            self.seed(grade, grade.classes.get(name="1班"), 2, tag="i")
        self.set_target(4)
        queue.refill(self.season)

    def test_mark_invalid_replaces_in_place(self):
        head = queue.queued_items(self.season).first()
        sub = head.submission
        queue.mark_invalid(head.pk, self.broadcaster)
        head.refresh_from_db()
        sub.refresh_from_db()
        self.assertEqual(head.status, SongQueueItem.STATUS_INVALID)
        self.assertEqual(sub.status, SongSubmission.STATUS_INVALID)
        replacement = head.replacements.get(status=SongQueueItem.STATUS_QUEUED)
        self.assertEqual(replacement.position, head.position)
        self.assertEqual(replacement.grade_id, head.grade_id)
        self.assertNotEqual(replacement.submission_id, sub.pk)
        self.assertEqual(queue.queued_count(self.season), 4)

    def test_undo_invalid_restores_original_and_returns_replacement(self):
        head = queue.queued_items(self.season).first()
        sub = head.submission
        queue.mark_invalid(head.pk, self.broadcaster)
        replacement = head.replacements.get(status=SongQueueItem.STATUS_QUEUED)
        queue.undo_invalid(head.pk, self.broadcaster)
        head.refresh_from_db()
        sub.refresh_from_db()
        replacement.refresh_from_db()
        self.assertEqual(head.status, SongQueueItem.STATUS_QUEUED)
        self.assertEqual(sub.status, SongSubmission.STATUS_SCHEDULED)
        self.assertEqual(replacement.status, SongQueueItem.STATUS_REPLACED)
        replacement.submission.refresh_from_db()
        self.assertEqual(replacement.submission.status, SongSubmission.STATUS_APPROVED)
        self.assertEqual(queue.queued_count(self.season), 4)

    def test_undo_invalid_forbidden_after_replacement_played(self):
        head = queue.queued_items(self.season).first()
        queue.mark_invalid(head.pk, self.broadcaster)
        replacement = head.replacements.get(status=SongQueueItem.STATUS_QUEUED)
        queue.mark_played(replacement.pk, self.broadcaster)
        with self.assertRaises(lifecycle.SongStateError):
            queue.undo_invalid(head.pk, self.broadcaster)


class RedrawTests(QueueTestBase):
    def setUp(self):
        super().setUp()
        grade = self.grades[0]
        self.seed(grade, grade.classes.get(name="1班"), 3, tag="r")
        self.set_target(2)
        queue.refill(self.season)

    def test_redraw_and_undo(self):
        head = queue.queued_items(self.season).first()
        old_sub = head.submission
        replacement = queue.redraw(head.pk, self.teacher)
        self.assertIsNotNone(replacement)
        head.refresh_from_db()
        old_sub.refresh_from_db()
        self.assertEqual(head.status, SongQueueItem.STATUS_REPLACED)
        self.assertEqual(old_sub.status, SongSubmission.STATUS_APPROVED)
        self.assertEqual(replacement.position, head.position)
        self.assertEqual(replacement.replaces_id, head.pk)

        queue.undo_redraw(replacement.pk, self.teacher)
        head.refresh_from_db()
        replacement.refresh_from_db()
        old_sub.refresh_from_db()
        self.assertEqual(head.status, SongQueueItem.STATUS_QUEUED)
        self.assertEqual(old_sub.status, SongSubmission.STATUS_SCHEDULED)
        self.assertEqual(replacement.status, SongQueueItem.STATUS_REPLACED)
        replacement.submission.refresh_from_db()
        self.assertEqual(replacement.submission.status, SongSubmission.STATUS_APPROVED)

    def test_requeued_original_cannot_be_restored_again(self):
        head = queue.queued_items(self.season).first()
        replacement = queue.redraw(head.pk, self.teacher)
        tail = queue.enqueue_one(self.season)
        self.assertEqual(tail.submission_id, head.submission_id)
        self.assertFalse(queue.can_undo(replacement, "redraw"))
        with self.assertRaises(lifecycle.SongStateError):
            queue.undo_redraw(replacement.pk, self.teacher)
        self.assertEqual(
            list(queue.queued_items(self.season).filter(submission=head.submission)), [tail],
        )

    def test_redraw_without_candidate_keeps_original(self):
        queue.refill(self.season, target=3)
        head = queue.queued_items(self.season).first()
        with self.assertRaisesMessage(lifecycle.SongStateError, "已保留原曲"):
            queue.redraw(head.pk, self.teacher)
        head.refresh_from_db()
        self.assertEqual(head.status, queue.QUEUED)
        self.assertEqual(head.submission.status, SongSubmission.STATUS_SCHEDULED)


class QueueRejectTests(QueueTestBase):
    def setUp(self):
        super().setUp()
        grade = self.grades[0]
        self.seed(grade, grade.classes.get(name="1班"), 3, tag="rej")
        self.set_target(2)
        queue.refill(self.season)

    def test_reject_replaces_in_place_and_is_audited_and_notified(self):
        from messaging.models import Notification

        head = queue.queued_items(self.season).first()
        sub = head.submission
        queue.reject_queued(head.pk, self.teacher, "  版权风险  ")
        head.refresh_from_db()
        sub.refresh_from_db()
        self.assertEqual(head.status, SongQueueItem.STATUS_REJECTED)
        self.assertEqual(head.note, "版权风险")
        self.assertEqual(head.decided_by_id, self.teacher.pk)
        self.assertIsNotNone(head.decided_at)
        self.assertEqual(sub.status, SongSubmission.STATUS_REJECTED)
        self.assertEqual(sub.review_note, "版权风险")
        self.assertEqual(sub.reviewed_by_id, self.teacher.pk)
        self.assertEqual(sub.undo_state["action"], "late_reject")
        self.assertEqual(sub.undo_state["source"], "queue")

        replacement = head.replacements.get(status=SongQueueItem.STATUS_QUEUED)
        self.assertEqual(replacement.position, head.position)
        self.assertEqual(replacement.grade_id, head.grade_id)
        self.assertEqual(replacement.replaces_id, head.pk)
        self.assertEqual(replacement.replacement_reason, SongQueueItem.ReplacementReason.REJECTED)
        self.assertNotEqual(replacement.submission_id, sub.pk)
        self.assertEqual(queue.queued_count(self.season), 2)

        audit = self.season.audit_logs.get(
            action="reject", target_type="submission", target_id=sub.pk,
        )
        self.assertEqual(audit.actor_id, self.teacher.pk)
        self.assertEqual(audit.detail["source"], "queue")
        self.assertEqual(audit.detail["note"], "版权风险")
        self.assertEqual(audit.detail["queue_item"], head.pk)
        sent = Notification.objects.get(
            recipient=sub.student.user, category="songrequest", event="rejected",
        )
        self.assertEqual(sent.payload["note"], "版权风险")

        self.assertFalse(lifecycle.can_undo_review(sub))
        with self.assertRaises(lifecycle.SongStateError):
            lifecycle.undo_review(sub.pk, self.teacher)
        with self.assertRaises(lifecycle.SongStateError):
            queue.undo_redraw(replacement.pk, self.teacher)
        with self.assertRaisesMessage(lifecycle.SongStateError, "已经审核不通过"):
            queue.reject_queued(head.pk, self.teacher, "重复操作")

        iso = self.today.isocalendar()
        report = queue_report.build_report(self.season, iso.year, iso.week)
        self.assertEqual(report["counts"]["rejected"], 1)

    def test_queued_review_change_rolls_back_audit_and_keeps_original_song(self):
        head = queue.queued_items(self.season).first()
        sub = head.submission
        SongSubmission.objects.filter(pk=sub.pk).update(reviewed_at=timezone.now())
        with patch.object(queue, "_in_place_refill_locked", side_effect=RuntimeError("补位失败")):
            with self.assertRaisesMessage(RuntimeError, "补位失败"):
                lifecycle.change_review(self.season.pk, sub.pk, "reject", "不通过理由",
                                        self.teacher, sub.updated_at)
        head.refresh_from_db()
        sub.refresh_from_db()
        self.assertEqual(head.status, SongQueueItem.STATUS_QUEUED)
        self.assertEqual(sub.status, SongSubmission.STATUS_SCHEDULED)
        self.assertFalse(self.season.audit_logs.filter(action="review_changed").exists())

        lifecycle.change_review(self.season.pk, sub.pk, "reject", "不通过理由",
                                self.teacher, sub.updated_at)
        self.assertEqual(head.replacements.get().position, head.position)
        log = self.season.audit_logs.get(action="review_changed")
        self.assertEqual((log.target_id, log.detail["song_snapshot"]["id"]), (sub.pk, sub.pk))

    def test_reject_requires_reason_and_keeps_everything_unchanged(self):
        head = queue.queued_items(self.season).first()
        before = queue.queued_count(self.season)
        with self.assertRaisesMessage(lifecycle.SongStateError, "必须填写理由"):
            queue.reject_queued(head.pk, self.teacher, "   ")
        head.refresh_from_db()
        head.submission.refresh_from_db()
        self.assertEqual(head.status, SongQueueItem.STATUS_QUEUED)
        self.assertEqual(head.submission.status, SongSubmission.STATUS_SCHEDULED)
        self.assertEqual(queue.queued_count(self.season), before)
        self.assertFalse(self.season.audit_logs.filter(action="reject").exists())

    def test_reject_rejected_or_archived_season(self):
        head = queue.queued_items(self.season).first()
        self.season.status = SongSeason.STATUS_ARCHIVED
        self.season.save(update_fields=["status"])
        with self.assertRaisesMessage(lifecycle.SongStateError, "已归档"):
            queue.reject_queued(head.pk, self.teacher, "版权风险")


class QueueRejectFallbackTests(QueueTestBase):
    def test_reject_without_same_grade_candidate_enqueues_another_grade(self):
        first_grade, second_grade = self.grades[:2]
        self.seed(first_grade, first_grade.classes.first(), 1, tag="fallback-a")
        self.seed(second_grade, second_grade.classes.first(), 1, tag="fallback-b")
        self.set_target(1)
        queue.refill(self.season)
        head = queue.queued_items(self.season).first()
        self.assertFalse(head.replacements.exists())
        queue.reject_queued(head.pk, self.teacher, "不适合播放")
        head.refresh_from_db()
        self.assertEqual(head.status, SongQueueItem.STATUS_REJECTED)
        replacement = queue.queued_items(self.season).get()
        self.assertNotEqual(replacement.grade_id, head.grade_id)
        self.assertGreater(replacement.position, head.position)
        self.assertIsNone(replacement.replaces_id)
        self.assertEqual(replacement.submission.status, SongSubmission.STATUS_SCHEDULED)
        self.assertEqual(queue.queued_count(self.season), 1)


class PoolRejectTests(QueueTestBase):
    def setUp(self):
        super().setUp()
        from rest_framework.test import APIClient

        grade = self.grades[0]
        self.class_a = grade.classes.get(name="1班")
        self.student = self.make_student("pool-reject-a", grade, self.class_a)
        self.submission = self.make_submission(self.student, title="待播池歌曲", artist="歌手")
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)

    def test_pool_reject_marks_submission_and_does_not_schedule_other_pool_rows(self):
        from messaging.models import Notification

        other_student = self.make_student("pool-reject-b", self.grades[0], self.class_a)
        other = self.make_submission(other_student, title="另一首", artist="歌手")
        resp = self.client.post(
            f"/events/song/admin/pool/{self.submission.pk}/reject/",
            {"note": "  歌词不合适  "}, format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["submission"]["status"], SongSubmission.STATUS_REJECTED)
        self.submission.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.submission.status, SongSubmission.STATUS_REJECTED)
        self.assertEqual(self.submission.review_note, "歌词不合适")
        self.assertEqual(self.submission.reviewed_by_id, self.teacher.pk)
        self.assertEqual(self.submission.undo_state["action"], "late_reject")
        self.assertEqual(self.submission.undo_state["source"], "pool")
        self.assertEqual(other.status, SongSubmission.STATUS_APPROVED)
        self.assertFalse(SongQueueItem.objects.filter(season=self.season).exists())
        audit = self.season.audit_logs.get(
            action="reject", target_type="submission", target_id=self.submission.pk,
        )
        self.assertEqual(audit.detail["source"], "pool")
        sent = Notification.objects.get(
            recipient=self.student.user, category="songrequest", event="rejected",
        )
        self.assertEqual(sent.payload["note"], "歌词不合适")
        self.assertFalse(lifecycle.can_undo_review(self.submission))
        with self.assertRaises(lifecycle.SongStateError):
            lifecycle.undo_review(self.submission.pk, self.teacher)
        pool = self.client.get("/events/song/admin/pool/")
        self.assertEqual(pool.status_code, 200)
        self.assertEqual([row["id"] for row in pool.data["results"]], [other.pk])

    def test_pool_reject_validation_and_state_guards(self):
        self.submission.status = SongSubmission.STATUS_MANUAL_PENDING
        self.submission.save(update_fields=["status"])
        resp = self.client.post(
            f"/events/song/admin/pool/{self.submission.pk}/reject/",
            {"note": "不合适"}, format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.submission.status = SongSubmission.STATUS_APPROVED
        self.submission.save(update_fields=["status"])
        resp = self.client.post(
            f"/events/song/admin/pool/{self.submission.pk}/reject/",
            {"note": "  "}, format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, SongSubmission.STATUS_APPROVED)
        self.season.status = SongSeason.STATUS_ARCHIVED
        self.season.save(update_fields=["status"])
        resp = self.client.post(
            f"/events/song/admin/pool/{self.submission.pk}/reject/",
            {"note": "不合适"}, format="json",
        )
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post(
            "/events/song/admin/pool/999999/reject/", {"note": "不合适"}, format="json",
        )
        self.assertEqual(resp.status_code, 404)

    def test_pool_reject_requires_review_permission(self):
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(user=self.student_user)
        resp = client.post(
            f"/events/song/admin/pool/{self.submission.pk}/reject/",
            {"note": "不合适"}, format="json",
        )
        self.assertEqual(resp.status_code, 403)
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, SongSubmission.STATUS_APPROVED)


class InvalidChainTests(QueueTestBase):
    def test_undo_invalid_handles_the_current_occupant_of_the_position(self):
        grade = self.grades[0]
        self.seed(grade, grade.classes.first(), 3, tag="chain")
        self.set_target(1)
        original, = queue.refill(self.season)
        queue.mark_invalid(original.pk, self.broadcaster)
        first = queue.queued_items(self.season).get()
        current = queue.redraw(first.pk, self.teacher)
        queue.undo_invalid(original.pk, self.broadcaster)
        current.refresh_from_db()
        self.assertEqual(current.status, queue.REPLACED)
        self.assertEqual(queue.queued_items(self.season).get(), original)

    def test_played_descendant_blocks_undo_invalid(self):
        grade = self.grades[0]
        self.seed(grade, grade.classes.first(), 3, tag="chain-played")
        self.set_target(1)
        original, = queue.refill(self.season)
        queue.mark_invalid(original.pk, self.broadcaster)
        first = queue.queued_items(self.season).get()
        current = queue.redraw(first.pk, self.teacher)
        queue.mark_played(current.pk, self.broadcaster)
        with self.assertRaisesMessage(lifecycle.SongStateError, "补位歌曲已经播放"):
            queue.undo_invalid(original.pk, self.broadcaster)


class WithdrawAndClassChangeTests(QueueTestBase):
    def test_withdraw_replaces_in_place(self):
        grade = self.grades[0]
        self.seed(grade, grade.classes.get(name="1班"), 2, tag="w")
        self.set_target(1)
        queue.refill(self.season)
        head = queue.queued_items(self.season).first()
        head.submission.status = SongSubmission.STATUS_WITHDRAWN
        head.submission.save(update_fields=["status"])
        queue.on_submission_withdrawn(head.submission, self.student_user)
        head.refresh_from_db()
        self.assertEqual(head.status, SongQueueItem.STATUS_WITHDRAWN)
        self.assertTrue(
            head.replacements.filter(status=SongQueueItem.STATUS_QUEUED).exists()
        )

    def test_class_change_same_grade_moves_item(self):
        grade = self.grades[0]
        one = grade.classes.get(name="1班")
        two = grade.classes.get(name="2班")
        self.seed(grade, one, 1, tag="cc")
        self.set_target(1)
        queue.refill(self.season)
        item = queue.queued_items(self.season).first()
        student = item.submission.student
        student.klass = two
        student.save(update_fields=["klass"])
        queue.on_student_class_changed(student, actor=self.teacher)
        item.refresh_from_db()
        self.assertEqual(item.status, SongQueueItem.STATUS_QUEUED)
        self.assertEqual(item.klass_id, two.pk)

    def test_class_change_cross_grade_replaces_and_refills_same_grade(self):
        grade = self.grades[0]
        other_grade = self.grades[1]
        one = grade.classes.get(name="1班")
        self.seed(grade, one, 2, tag="cg")
        self.set_target(1)
        queue.refill(self.season)
        item = queue.queued_items(self.season).first()
        student = item.submission.student
        student.grade = other_grade
        student.klass = other_grade.classes.get(name="1班")
        student.save(update_fields=["grade", "klass"])
        queue.on_student_class_changed(student, actor=self.teacher)
        item.refresh_from_db()
        self.assertEqual(item.status, SongQueueItem.STATUS_REPLACED)
        replacement = item.replacements.get(status=SongQueueItem.STATUS_QUEUED)
        self.assertEqual(replacement.position, item.position)
        self.assertEqual(replacement.grade_id, grade.pk)
        item.submission.refresh_from_db()
        self.assertEqual(item.submission.status, SongSubmission.STATUS_APPROVED)
        self.assertFalse(queue.can_undo(replacement, "redraw"))
        with self.assertRaises(lifecycle.SongStateError):
            queue.undo_redraw(replacement.pk, self.teacher)

    def test_profile_and_audit_roll_back_on_queue_failure(self):
        grade = self.grades[0]
        old_class, new_class = list(grade.classes.all())
        submission, = self.seed(grade, old_class, tag="rollback")
        item, = queue.refill(self.season)
        student = submission.student
        with patch.object(queue, "on_student_class_changed", side_effect=RuntimeError("queue")):
            with self.assertRaisesMessage(RuntimeError, "queue"):
                services.update_student_profile(
                    student, real_name="", grade=grade, klass=new_class,
                    unlock=False, actor=self.teacher,
                )
        student.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(student.klass_id, old_class.pk)
        self.assertEqual(item.klass_id, old_class.pk)
        self.assertFalse(self.season.audit_logs.filter(action="student_profile").exists())


class ExportSnapshotTests(QueueTestBase):
    def test_export_snapshot_ignores_tail_refill_but_flags_in_place_change(self):
        for grade in self.grades:
            self.seed(grade, grade.classes.get(name="1班"), 2, tag="x")
        self.set_target(3)
        queue.refill(self.season)
        queue.export_snapshot(self.season, actor=self.teacher)
        self.assertFalse(queue.export_changed(self.season))

        # 队尾补水（新歌入列）不算变更
        queue.enqueue_one(self.season)
        self.assertFalse(queue.export_changed(self.season))

        # 未播前缀里换了一首（原位补位）→ 变更
        head = queue.queued_items(self.season).first()
        queue.mark_invalid(head.pk, self.broadcaster)
        self.assertTrue(queue.export_changed(self.season))

    def test_played_items_are_dropped_from_prefix(self):
        for grade in self.grades:
            self.seed(grade, grade.classes.get(name="1班"), 2, tag="y")
        self.set_target(3)
        queue.refill(self.season)
        queue.export_snapshot(self.season, actor=self.teacher)
        head = queue.queued_items(self.season).first()
        queue.mark_played(head.pk, self.broadcaster)
        self.assertFalse(queue.export_changed(self.season))


class QueueApiTests(QueueTestBase):
    def setUp(self):
        super().setUp()
        from rest_framework.test import APIClient

        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)
        for grade in self.grades:
            self.seed(grade, grade.classes.get(name="1班"), 2, tag="api")
        self.set_target(3)

    def test_admin_queue_refills_on_read(self):
        resp = self.client.get("/events/song/admin/queue/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["queued_count"], 3)
        self.assertEqual(len(resp.data["queue"]), 3)
        self.assertEqual(resp.data["target_size"], 3)

    @override_settings(DOMAIN_MAINTENANCE_SCHEDULED=True)
    def test_maintenance_command_refills_instead_of_read_request(self):
        url = "/events/song/admin/queue/"
        self.assertEqual(self.client.get(url).data["queued_count"], 0)
        with patch("events.management.commands.maintain_domain_state.song_today", return_value=self.season.start_date):
            call_command("maintain_domain_state", stdout=StringIO())
        self.assertEqual(self.client.get(url).data["queued_count"], 3)

    def test_admin_refill_and_enqueue(self):
        resp = self.client.post("/events/song/admin/queue/refill/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["queued_count"], 3)
        resp = self.client.post("/events/song/admin/queue/enqueue/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["queued_count"], 4)

    def test_admin_queue_requires_permission(self):
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(user=self.student_user)
        resp = client.get("/events/song/admin/queue/")
        self.assertEqual(resp.status_code, 403)

    def test_admin_redraw_and_undo(self):
        self.client.post("/events/song/admin/queue/refill/")
        item = queue.queued_items(self.season).first()
        resp = self.client.post(f"/events/song/admin/queue/{item.pk}/redraw/")
        self.assertEqual(resp.status_code, 200)
        replacement = queue.queued_items(self.season).first()
        self.assertEqual(replacement.position, item.position)
        self.assertEqual(replacement.replaces_id, item.pk)
        payload = next(row for row in resp.data["queue"] if row["id"] == replacement.pk)
        self.assertTrue(payload["can_undo_redraw"])
        resp = self.client.post(f"/events/song/admin/queue/{replacement.pk}/undo-redraw/")
        self.assertEqual(resp.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.status, SongQueueItem.STATUS_QUEUED)

    def test_admin_queue_reject_replaces_and_returns_updated_queue(self):
        before = self.client.get("/events/song/admin/queue/")
        self.assertEqual(before.status_code, 200)
        item = queue.queued_items(self.season).first()
        url = f"/events/song/admin/queue/{item.pk}/reject/"
        resp = self.client.post(url, {"note": ""}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("必须填写理由", resp.data["detail"])
        item.refresh_from_db()
        self.assertEqual(item.status, SongQueueItem.STATUS_QUEUED)

        resp = self.client.post(url, {"note": "  不适合校园播放  "}, format="json")
        self.assertEqual(resp.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.status, SongQueueItem.STATUS_REJECTED)
        self.assertEqual(item.note, "不适合校园播放")
        self.assertEqual(item.submission.status, SongSubmission.STATUS_REJECTED)
        replacement = item.replacements.get(status=SongQueueItem.STATUS_QUEUED)
        self.assertNotIn(item.pk, [row["id"] for row in resp.data["queue"]])
        self.assertIn(replacement.pk, [row["id"] for row in resp.data["queue"]])
        recent = next(row for row in resp.data["recent"] if row["id"] == item.pk)
        self.assertEqual(recent["status"], SongQueueItem.STATUS_REJECTED)
        self.assertEqual(recent["status_label"], "审核不通过")
        self.assertEqual(resp.data["pool_count"], before.data["pool_count"] - 1)

        again = self.client.post(url, {"note": "再次提交"}, format="json")
        self.assertEqual(again.status_code, 400)
        self.assertIn("已经审核不通过", again.data["detail"])
        missing = self.client.post(
            "/events/song/admin/queue/999999/reject/", {"note": "无效条目"}, format="json",
        )
        self.assertEqual(missing.status_code, 404)

    def test_admin_queue_reject_requires_manage_permission(self):
        from rest_framework.test import APIClient

        self.client.get("/events/song/admin/queue/")
        item = queue.queued_items(self.season).first()
        client = APIClient()
        client.force_authenticate(user=self.student_user)
        resp = client.post(
            f"/events/song/admin/queue/{item.pk}/reject/", {"note": "无权操作"}, format="json",
        )
        self.assertEqual(resp.status_code, 403)
        item.refresh_from_db()
        self.assertEqual(item.status, SongQueueItem.STATUS_QUEUED)

    def test_broadcast_played_and_undo(self):
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(user=self.broadcaster)
        resp = client.get("/events/song/broadcast/queue/")
        self.assertEqual(resp.status_code, 200)
        head = resp.data["queue"][0]
        resp = client.post(f"/events/song/broadcast/queue/{head['id']}/played/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["queued_count"], 3)
        resp = client.get("/events/song/broadcast/queue/")
        played_today = resp.data["played_today"]
        self.assertEqual(len(played_today), 1)
        self.assertTrue(played_today[0]["can_undo_played"])
        resp = client.post(f"/events/song/broadcast/queue/{head['id']}/undo/played/")
        self.assertEqual(resp.status_code, 200)

    def test_broadcast_invalid_then_undo(self):
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(user=self.broadcaster)
        client.get("/events/song/broadcast/queue/")
        head = queue.queued_items(self.season).first()
        resp = client.post(f"/events/song/broadcast/queue/{head.pk}/invalid/")
        self.assertEqual(resp.status_code, 200)
        head.refresh_from_db()
        self.assertEqual(head.status, SongQueueItem.STATUS_INVALID)
        self.assertTrue(head.replacements.filter(status=SongQueueItem.STATUS_QUEUED).exists())
        resp = client.post(f"/events/song/broadcast/queue/{head.pk}/undo/invalid/")
        self.assertEqual(resp.status_code, 200)
        head.refresh_from_db()
        self.assertEqual(head.status, SongQueueItem.STATUS_QUEUED)

    def test_export_creates_snapshot(self):
        resp = self.client.get("/events/song/admin/queue/export.xlsx")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("spreadsheetml", resp["Content-Type"])
        self.assertFalse(queue.export_changed(self.season))

    def test_report_after_playing_last_week(self):
        from datetime import timedelta


        self.client.post("/events/song/admin/queue/refill/")
        head = queue.queued_items(self.season).first()
        queue.mark_played(head.pk, self.broadcaster)
        SongQueueItem.objects.filter(pk=head.pk).update(
            played_at=timezone.now() - timedelta(days=7),
        )
        resp = self.client.get("/events/song/admin/queue/report/")
        self.assertIsNone(resp.data["report"])
        call_command("songrequest_weekly", stdout=StringIO())
        resp = self.client.get("/events/song/admin/queue/report/")
        self.assertEqual(resp.status_code, 200)
        report = resp.data["report"]
        self.assertIsNotNone(report)
        self.assertEqual(report["counts"]["played"], 1)
        self.assertIsNotNone(report["reported_at"])

    def test_student_withdraw_replaces_in_queue(self):
        from rest_framework.test import APIClient

        client = APIClient()
        self.client.post("/events/song/admin/queue/refill/")
        item = queue.queued_items(self.season).first()
        client.force_authenticate(user=item.submission.student.user)
        resp = client.post(f"/events/song/submissions/{item.submission_id}/withdraw/")
        self.assertEqual(resp.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.status, SongQueueItem.STATUS_WITHDRAWN)
        self.assertTrue(item.replacements.filter(status=SongQueueItem.STATUS_QUEUED).exists())


class WeeklyCommandTests(QueueTestBase):
    def test_weekly_command_refills_and_snapshots(self):
        from io import StringIO

        from django.core.management import call_command

        for grade in self.grades:
            self.seed(grade, grade.classes.get(name="1班"), 1, tag="wk")
        self.set_target(4)
        out = StringIO()
        call_command("songrequest_weekly", stdout=out)
        self.assertEqual(queue.queued_count(self.season), 4)
        from .models import SongQueueExport

        self.assertTrue(SongQueueExport.objects.filter(season=self.season).exists())
        self.assertIn("refilled", out.getvalue())


class ReliableWeeklyTests(QueueTestBase):
    def setUp(self):
        super().setUp()
        self.zone = ZoneInfo("Asia/Shanghai")
        self.sunday = datetime(2026, 12, 27, 23, 5, tzinfo=self.zone)
        self.monday = datetime(2026, 12, 28, 0, 0, tzinfo=self.zone)
        grade = self.grades[0]
        self.seed(grade, grade.classes.first(), tag="report")
        self.item, = queue.refill(self.season)
        queue.mark_played(self.item.pk, self.broadcaster)
        SongQueueItem.objects.filter(pk=self.item.pk).update(played_at=self.sunday)

    def test_previous_iso_week_settles_at_monday_midnight_and_only_once(self):
        with patch.object(queue_report, "notify_perm") as notify:
            self.assertEqual(queue_report.finalize_finished_weeks(self.season, today=self.sunday.date()), [])
            report, = queue_report.finalize_finished_weeks(self.season, today=self.monday.date())
            self.assertEqual(report["week"]["label"], "2026-W52")
            self.assertEqual(queue_report.finalize_finished_weeks(
                self.season, today=(self.monday + timedelta(days=7)).date(),
            ), [])
            notify.assert_called_once()

    def test_archived_season_reports_retry_independently_of_snapshot(self):
        self.season.status = SongSeason.STATUS_ARCHIVED
        self.season.save(update_fields=["status"])
        queue.export_snapshot(self.season)
        with patch("events.management.commands.songrequest_weekly.song_today", return_value=self.monday.date()):
            with patch.object(queue_report, "notify_perm", side_effect=RuntimeError("dispatch")):
                with self.assertLogs("events.management.commands.songrequest_weekly", level="ERROR"):
                    with self.assertRaises(CommandError):
                        call_command("songrequest_weekly", stdout=StringIO())
            self.assertFalse(SongWeekReport.objects.filter(season=self.season).exists())
            out = StringIO()
            call_command("songrequest_weekly", stdout=out)
            self.assertIn("2026-W52", out.getvalue())
            stored = SongWeekReport.objects.get(season=self.season)
            self.assertIsNotNone(stored.sent_at)

    def test_sent_report_preserves_original_rows_and_records_playback_undo(self):
        report, = queue_report.finalize_finished_weeks(self.season, today=self.monday.date())
        queue.undo_played(self.item.pk, self.broadcaster)
        corrected = queue_report.report_for(self.season, 2026, 52)
        self.assertEqual(corrected["rows"], report["rows"])
        self.assertEqual(corrected["corrections"][0]["item_id"], self.item.pk)

    def test_auto_snapshot_cannot_clear_manual_export_warning(self):
        queue.undo_played(self.item.pk, self.broadcaster)
        queue.export_snapshot(self.season, actor=self.teacher)
        queue.mark_invalid(self.item.pk, self.broadcaster)
        self.assertTrue(queue.export_changed(self.season))
        with patch("django.utils.timezone.now", return_value=self.monday):
            self.assertIsNotNone(queue_report.weekly_snapshot(self.season))
            self.assertIsNone(queue_report.weekly_snapshot(self.season))
        self.assertTrue(queue.export_changed(self.season))
