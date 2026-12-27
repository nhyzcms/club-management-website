"""跑操点歌 · 管理端兜底（学生资料 / 退还次数 / 恢复撤回投稿）。"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone
from rest_framework.test import APIClient

from messaging.models import Notification

from . import draw, lifecycle, services
from .models import SongClass, SongGrade, SongSeason, SongSubmission
from .tests import SongFixture
from .timeutils import song_today


class StudentCorrectionTests(SongFixture):
    def setUp(self):
        super().setUp()
        grade = self.grades[0]
        klass = grade.classes.order_by("sort").first()
        self.student = self.make_student("甲", grade, klass)
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)

    def test_update_profile_and_notify(self):
        new_grade = self.grades[1]
        new_class = new_grade.classes.order_by("sort").last()
        resp = self.client.post(
            f"/events/song/admin/students/{self.student.pk}/profile/",
            {"real_name": "更正后", "grade_key": new_grade.key, "class_name": new_class.name},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.student.refresh_from_db()
        self.assertEqual(self.student.real_name, "更正后")
        from accounts.models import AccountIdentity
        self.assertEqual(
            AccountIdentity.objects.get(user=self.student.user).real_name, "更正后",
        )
        self.assertEqual(self.student.grade_id, new_grade.pk)
        self.assertEqual(self.student.klass_id, new_class.pk)
        self.assertIsNotNone(self.student.class_locked_at)
        self.assertTrue(Notification.objects.filter(
            recipient=self.student.user, category="songrequest", event="correction",
        ).exists())

    def test_name_is_read_from_account_real_name(self):
        """读取姓名强制走账户实名 AccountIdentity.real_name（不是档案快照）。"""
        from accounts.models import AccountIdentity
        AccountIdentity.objects.filter(user=self.student.user).update(real_name="新实名")
        self.student.refresh_from_db()
        self.assertEqual(self.student.real_name, "甲")  # 快照仍是旧值
        self.assertEqual(services.student_real_name(self.student), "新实名")
        self.assertEqual(
            services.quotas(self.season, self.student.user)["real_name"], "新实名",
        )

    def test_unlock_class(self):
        resp = self.client.post(
            f"/events/song/admin/students/{self.student.pk}/profile/",
            {"unlock": True},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.student.refresh_from_db()
        self.assertIsNone(self.student.class_locked_at)

    def test_inactive_grade_rejected(self):
        grade = self.student.grade
        SongGrade.objects.filter(pk=grade.pk).update(active=False)
        resp = self.client.post(
            f"/events/song/admin/students/{self.student.pk}/profile/",
            {"grade_key": grade.key, "class_name": self.student.klass.name},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)

    def test_profile_update_returns_fixed_message_for_service_error(self):
        with patch.object(
            services, "update_student_profile",
            side_effect=services.StudentProfileError("grade_unavailable"),
        ):
            resp = self.client.post(
                f"/events/song/admin/students/{self.student.pk}/profile/",
                {"unlock": True},
                format="json",
            )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json(), {"detail": "年级不存在或已停用"})

    def test_refund_submission_quota(self):
        self.student.submit_count = 3
        self.student.day_submit_count = 2
        self.student.last_submit_date = song_today()
        self.student.save(update_fields=["submit_count", "day_submit_count", "last_submit_date"])
        resp = self.client.post(
            f"/events/song/admin/students/{self.student.pk}/refund/", format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.student.refresh_from_db()
        self.assertEqual(self.student.submit_count, 2)
        self.assertEqual(self.student.day_submit_count, 1)
        self.assertTrue(Notification.objects.filter(
            recipient=self.student.user, category="songrequest", event="correction",
        ).exists())


class RestoreWithdrawnTests(SongFixture):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)

    def _student_and_submission(self):
        grade = self.grades[0]
        klass = grade.classes.order_by("sort").first()
        student = self.make_student("甲", grade, klass)
        submission = self.make_submission(student, title="A", artist="A")
        return student, submission

    def test_restore_approved_submission(self):
        student, submission = self._student_and_submission()
        lifecycle.withdraw_submission(submission, student.user)
        submission.refresh_from_db()
        self.assertEqual(submission.status, SongSubmission.STATUS_WITHDRAWN)
        resp = self.client.post(f"/events/song/admin/submissions/{submission.pk}/restore/")
        self.assertEqual(resp.status_code, 200)
        submission.refresh_from_db()
        self.assertEqual(submission.status, SongSubmission.STATUS_APPROVED)

    def test_restore_scheduled_submission_goes_to_pool(self):
        week = draw.ensure_week(self.season, self.today)
        first = next(grade for grade in self.grades if grade.pk == week.grade_order[0])
        klass = first.classes.order_by("sort").first()
        student = self.make_student("甲", first, klass)
        submission = self.make_submission(student, title="A", artist="A")
        draw.ensure_day(self.season, self.today)
        submission.refresh_from_db()
        self.assertEqual(submission.status, SongSubmission.STATUS_SCHEDULED)
        lifecycle.withdraw_submission(submission, student.user)
        resp = self.client.post(f"/events/song/admin/submissions/{submission.pk}/restore/")
        self.assertEqual(resp.status_code, 200)
        submission.refresh_from_db()
        self.assertEqual(submission.status, SongSubmission.STATUS_APPROVED)

    def test_restore_allowed_with_new_pending(self):
        student, submission = self._student_and_submission()
        lifecycle.withdraw_submission(submission, student.user)
        self.make_submission(student, title="B", artist="B", status=SongSubmission.STATUS_MANUAL_PENDING)
        resp = self.client.post(f"/events/song/admin/submissions/{submission.pk}/restore/")
        self.assertEqual(resp.status_code, 200)
        submission.refresh_from_db()
        self.assertEqual(submission.status, SongSubmission.STATUS_APPROVED)

    def test_restore_blocked_when_student_has_other_pooled(self):
        student, submission = self._student_and_submission()
        lifecycle.withdraw_submission(submission, student.user)
        self.make_submission(student, title="B", artist="B", status=SongSubmission.STATUS_APPROVED)
        resp = self.client.post(f"/events/song/admin/submissions/{submission.pk}/restore/")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("待播池", resp.data["detail"])

    def test_restore_blocked_for_archived_season(self):
        student, submission = self._student_and_submission()
        lifecycle.withdraw_submission(submission, student.user)
        SongSeason.objects.filter(pk=self.season.pk).update(status=SongSeason.STATUS_ARCHIVED)
        resp = self.client.post(f"/events/song/admin/submissions/{submission.pk}/restore/")
        self.assertEqual(resp.status_code, 400)


class ProfileLockRegressionTests(SongFixture):
    def test_name_only_edit_keeps_unlocked_class(self):
        grade = self.grades[0]
        klass = grade.classes.order_by("sort", "id").first()
        student = self.make_student("甲", grade, klass)
        student.class_locked_at = None
        student.save(update_fields=["class_locked_at"])
        client = APIClient()
        client.force_authenticate(user=self.teacher)
        resp = client.post(
            f"/events/song/admin/students/{student.pk}/profile/",
            {"real_name": "只改姓名"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        student.refresh_from_db()
        self.assertIsNone(student.class_locked_at)
