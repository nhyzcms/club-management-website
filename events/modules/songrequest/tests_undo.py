"""跑操点歌 · 误操作补偿（撤销播放/失效/重抽/审核）。"""
from __future__ import annotations

from django.utils import timezone
from rest_framework.test import APIClient

from messaging.models import Notification

from . import draw, lifecycle
from .models import SongDraw, SongSeason, SongSubmission
from .tests import SongFixture


class UndoBroadcastTests(SongFixture):
    def setUp(self):
        super().setUp()
        week = draw.ensure_week(self.season, self.today)
        first = next(grade for grade in self.grades if grade.pk == week.grade_order[0])
        klass = first.classes.order_by("sort").first()
        self.student1 = self.make_student("甲", first, klass)
        self.student2 = self.make_student("乙", first, klass)
        self.sub1 = self.make_submission(self.student1, title="A", artist="A")
        self.sub2 = self.make_submission(self.student2, title="B", artist="B")
        self.rows = draw.ensure_day(self.season, self.today)
        self.row = self.rows[0]
        self.client = APIClient()
        self.client.force_authenticate(user=self.broadcaster)

    def test_undo_played(self):
        lifecycle.mark_played(self.row.pk, self.teacher)
        self.row.refresh_from_db()
        submission = self.row.submission
        submission.refresh_from_db()
        student = submission.student
        student.refresh_from_db()
        self.assertEqual(submission.status, SongSubmission.STATUS_PLAYED)
        self.assertEqual(student.success_count, 1)

        resp = self.client.post(f"/events/song/broadcast/draws/{self.row.pk}/undo/played/")
        self.assertEqual(resp.status_code, 200)
        self.row.refresh_from_db()
        submission.refresh_from_db()
        student.refresh_from_db()
        self.assertEqual(self.row.status, SongDraw.STATUS_SCHEDULED)
        self.assertEqual(submission.status, SongSubmission.STATUS_SCHEDULED)
        self.assertIsNone(submission.played_at)
        self.assertEqual(student.success_count, 0)
        self.assertTrue(Notification.objects.filter(
            recipient=student.user, category="songrequest", event="correction",
        ).exists())

    def test_undo_played_clears_action_note(self):
        self.row.note = "原备注"
        self.row.save(update_fields=["note"])
        lifecycle.mark_played(self.row.pk, self.teacher)
        resp = self.client.post(f"/events/song/broadcast/draws/{self.row.pk}/undo/played/")
        self.assertEqual(resp.status_code, 200)
        self.row.refresh_from_db()
        self.assertEqual(self.row.note, "原备注")

    def test_undo_invalid_restores_notes(self):
        old = self.row.submission
        old.review_note = "原审核备注"
        old.save(update_fields=["review_note"])
        self.row.note = "原备注"
        self.row.save(update_fields=["note"])
        lifecycle.mark_invalid(self.row.pk, self.teacher)
        self.row.refresh_from_db()
        old.refresh_from_db()
        self.assertEqual(old.status, SongSubmission.STATUS_INVALID)
        self.assertNotEqual(old.review_note, "原审核备注")
        self.assertEqual(self.row.note, "原曲链接失效，已补位")

        resp = self.client.post(f"/events/song/broadcast/draws/{self.row.pk}/undo/invalid/")
        self.assertEqual(resp.status_code, 200)
        self.row.refresh_from_db()
        old.refresh_from_db()
        self.assertEqual(old.status, SongSubmission.STATUS_SCHEDULED)
        self.assertEqual(old.review_note, "原审核备注")
        self.assertEqual(self.row.note, "原备注")

    def test_resume_day_clears_stop_note(self):
        self.row.note = "原备注"
        self.row.save(update_fields=["note"])
        lifecycle.stop_day(self.season, self.today, self.teacher)
        self.row.refresh_from_db()
        self.assertEqual(self.row.note, "今日停跑顺延")
        lifecycle.resume_day(self.season, self.today, self.teacher)
        self.row.refresh_from_db()
        self.assertEqual(self.row.note, "原备注")
        self.assertEqual(self.row.status, SongDraw.STATUS_SCHEDULED)

    def test_undo_invalid_restores_original_and_releases_refill(self):
        lifecycle.mark_invalid(self.row.pk, self.teacher)
        self.row.refresh_from_db()
        invalid = next(
            sub for sub in (self.sub1, self.sub2)
            if sub.status == SongSubmission.STATUS_INVALID
            or SongSubmission.objects.get(pk=sub.pk).status == SongSubmission.STATUS_INVALID
        )
        invalid.refresh_from_db()
        refill = self.row.submission
        self.assertIsNotNone(refill)
        self.assertNotEqual(refill.pk, invalid.pk)

        resp = self.client.post(f"/events/song/broadcast/draws/{self.row.pk}/undo/invalid/")
        self.assertEqual(resp.status_code, 200)
        self.row.refresh_from_db()
        invalid.refresh_from_db()
        refill.refresh_from_db()
        self.assertEqual(invalid.status, SongSubmission.STATUS_SCHEDULED)
        self.assertEqual(refill.status, SongSubmission.STATUS_APPROVED)
        self.assertEqual(self.row.submission_id, invalid.pk)
        self.assertEqual(self.row.status, SongDraw.STATUS_SCHEDULED)
        self.assertTrue(Notification.objects.filter(
            recipient=invalid.student.user, category="songrequest", event="correction",
        ).exists())

    def test_undo_invalid_blocked_after_refill_played(self):
        lifecycle.mark_invalid(self.row.pk, self.teacher)
        lifecycle.mark_played(self.row.pk, self.teacher)
        resp = self.client.post(f"/events/song/broadcast/draws/{self.row.pk}/undo/invalid/")
        self.assertEqual(resp.status_code, 400)

    def test_undo_requires_broadcast_permission(self):
        lifecycle.mark_played(self.row.pk, self.teacher)
        client = APIClient()
        client.force_authenticate(user=self.student_user)
        resp = client.post(f"/events/song/broadcast/draws/{self.row.pk}/undo/played/")
        self.assertEqual(resp.status_code, 403)

    def test_undo_played_blocked_for_archived_season(self):
        lifecycle.mark_played(self.row.pk, self.teacher)
        SongSeason.objects.filter(pk=self.season.pk).update(status=SongSeason.STATUS_ARCHIVED)
        resp = self.client.post(f"/events/song/broadcast/draws/{self.row.pk}/undo/played/")
        self.assertEqual(resp.status_code, 400)


class UndoRedrawTests(SongFixture):
    def setUp(self):
        super().setUp()
        week = draw.ensure_week(self.season, self.today)
        first = next(grade for grade in self.grades if grade.pk == week.grade_order[0])
        klass = first.classes.order_by("sort").first()
        self.student1 = self.make_student("甲", first, klass)
        self.student2 = self.make_student("乙", first, klass)
        self.sub1 = self.make_submission(self.student1, title="A", artist="A")
        self.sub2 = self.make_submission(self.student2, title="B", artist="B")
        self.row = draw.ensure_day(self.season, self.today)[0]
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)

    def test_undo_redraw(self):
        old_id = self.row.submission_id
        self.row.note = "原备注"
        self.row.save(update_fields=["note"])
        draw.teacher_redraw(self.row.pk, self.teacher)
        self.row.refresh_from_db()
        new_id = self.row.submission_id
        self.assertNotEqual(new_id, old_id)
        old = SongSubmission.objects.get(pk=old_id)
        self.assertEqual(old.status, SongSubmission.STATUS_APPROVED)

        resp = self.client.post(f"/events/song/admin/week/{self.row.pk}/undo-redraw/")
        self.assertEqual(resp.status_code, 200)
        self.row.refresh_from_db()
        old.refresh_from_db()
        new = SongSubmission.objects.get(pk=new_id)
        self.assertEqual(old.status, SongSubmission.STATUS_SCHEDULED)
        self.assertEqual(new.status, SongSubmission.STATUS_APPROVED)
        self.assertEqual(self.row.submission_id, old_id)
        self.assertEqual(self.row.note, "原备注")

    def test_undo_redraw_blocked_after_play(self):
        draw.teacher_redraw(self.row.pk, self.teacher)
        lifecycle.mark_played(self.row.pk, self.teacher)
        resp = self.client.post(f"/events/song/admin/week/{self.row.pk}/undo-redraw/")
        self.assertEqual(resp.status_code, 400)


class UndoReviewTests(SongFixture):
    def setUp(self):
        super().setUp()
        grade = self.grades[0]
        klass = grade.classes.order_by("sort").first()
        self.student = self.make_student("甲", grade, klass)
        self.sub = self.make_submission(self.student, status=SongSubmission.STATUS_MANUAL_PENDING)
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)

    def test_undo_approve(self):
        lifecycle.apply_review(self.sub.pk, "approve", "", self.teacher)
        resp = self.client.post(f"/events/song/admin/review/{self.sub.pk}/undo/")
        self.assertEqual(resp.status_code, 200)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, SongSubmission.STATUS_MANUAL_PENDING)
        self.assertEqual(self.sub.review_note, "")
        self.assertIsNone(self.sub.reviewed_by_id)
        self.assertTrue(Notification.objects.filter(
            recipient=self.student.user, category="songrequest", event="correction",
        ).exists())

    def test_undo_reject(self):
        lifecycle.apply_review(self.sub.pk, "reject", "理由", self.teacher)
        resp = self.client.post(f"/events/song/admin/review/{self.sub.pk}/undo/")
        self.assertEqual(resp.status_code, 200)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, SongSubmission.STATUS_MANUAL_PENDING)

    def test_undo_reject_allowed_with_new_pending(self):
        lifecycle.apply_review(self.sub.pk, "reject", "理由", self.teacher)
        self.make_submission(self.student, title="B", artist="B", status=SongSubmission.STATUS_MANUAL_PENDING)
        resp = self.client.post(f"/events/song/admin/review/{self.sub.pk}/undo/")
        self.assertEqual(resp.status_code, 200)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, SongSubmission.STATUS_MANUAL_PENDING)

    def test_approve_second_blocked_while_first_in_pool(self):
        second = self.make_submission(
            self.student, title="B", artist="B", status=SongSubmission.STATUS_MANUAL_PENDING,
        )
        lifecycle.apply_review(self.sub.pk, "approve", "", self.teacher)
        resp = self.client.post(
            f"/events/song/admin/review/{second.pk}/", {"action": "approve"}, format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("待播池", resp.data["detail"])
        second.refresh_from_db()
        self.assertEqual(second.status, SongSubmission.STATUS_MANUAL_PENDING)

    def test_approve_blocked_after_already_played(self):
        self.student.success_count = 1
        self.student.save(update_fields=["success_count"])
        resp = self.client.post(
            f"/events/song/admin/review/{self.sub.pk}/", {"action": "approve"}, format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("已有一首歌被播放", resp.data["detail"])
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, SongSubmission.STATUS_MANUAL_PENDING)

    def test_undo_review_blocked_for_archived_season(self):
        lifecycle.apply_review(self.sub.pk, "approve", "", self.teacher)
        SongSeason.objects.filter(pk=self.season.pk).update(status=SongSeason.STATUS_ARCHIVED)
        resp = self.client.post(f"/events/song/admin/review/{self.sub.pk}/undo/")
        self.assertEqual(resp.status_code, 400)


class RedrawFallbackRegressionTests(SongFixture):
    def test_teacher_redraw_tries_next_class_when_current_class_only_has_excluded_song(self):
        for grade in self.grades[1:]:
            grade.delete()
        self.grades = [self.grades[0]]
        grade = self.grades[0]
        class_a, class_b = list(grade.classes.order_by("sort", "id"))
        student_a = self.make_student("甲", grade, class_a)
        student_b = self.make_student("乙", grade, class_b)
        self.make_submission(student_a, title="A", artist="A")
        self.make_submission(student_b, title="B", artist="B")

        draw.ensure_week(self.season, self.today)
        row = draw.ensure_day(self.season, self.today)[0]
        self.assertEqual(row.klass_id, class_a.pk)
        grade.refresh_from_db()
        grade.round_no = 2
        grade.cursor = 0
        grade.save(update_fields=["round_no", "cursor"])
        row.status = SongDraw.STATUS_DEFERRED
        row.scheduled_date = None
        row.save(update_fields=["status", "scheduled_date"])

        draw.teacher_redraw(row.pk, self.teacher)
        row.refresh_from_db()
        self.assertEqual(row.klass_id, class_b.pk)
        self.assertIsNotNone(row.submission_id)
