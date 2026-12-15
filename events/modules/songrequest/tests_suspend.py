"""跑操点歌 · 活动级中止服务（管理员填写原因 / 学生端提示 / 写入口关闭 / 可恢复）。"""
from __future__ import annotations

from rest_framework.test import APIClient

from .models import SongAuditLog, SongSeason, SongSubmission
from .tests import SongFixture


class SuspendTests(SongFixture):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)

    def suspend(self, reason="操场施工，暂停点歌"):
        return self.client.post(
            "/events/song/admin/season/",
            {"action": "suspend", "season_id": self.season.pk, "reason": reason},
            format="json",
        )

    def test_suspend_requires_reason(self):
        resp = self.suspend("   ")
        self.assertEqual(resp.status_code, 400)
        self.season.refresh_from_db()
        self.assertFalse(self.season.suspended)

    def test_suspend_reason_max_length(self):
        resp = self.suspend("长" * 201)
        self.assertEqual(resp.status_code, 400)
        self.season.refresh_from_db()
        self.assertFalse(self.season.suspended)

    def test_suspend_only_active_season(self):
        draft = SongSeason.objects.create(
            name="草稿学期",
            start_date=self.season.start_date,
            end_date=self.season.end_date,
            status=SongSeason.STATUS_DRAFT,
        )
        resp = self.client.post(
            "/events/song/admin/season/",
            {"action": "suspend", "season_id": draft.pk, "reason": "原因"},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        draft.refresh_from_db()
        self.assertFalse(draft.suspended)

    def test_suspend_requires_manage_permission(self):
        for user in (self.broadcaster, self.student_user):
            client = APIClient()
            client.force_authenticate(user=user)
            resp = client.post(
                "/events/song/admin/season/",
                {"action": "suspend", "season_id": self.season.pk, "reason": "原因"},
                format="json",
            )
            self.assertEqual(resp.status_code, 403)

    def test_suspend_marks_season_and_portal(self):
        resp = self.suspend("操场维修")
        self.assertEqual(resp.status_code, 200)
        self.season.refresh_from_db()
        self.assertTrue(self.season.suspended)
        self.assertEqual(self.season.suspend_reason, "操场维修")
        self.assertEqual(self.season.suspended_by_id, self.teacher.pk)
        self.assertIsNotNone(self.season.suspended_at)

        guest = APIClient().get("/events/song/portal/")
        self.assertEqual(guest.status_code, 200)
        self.assertTrue(guest.data["suspended"])
        self.assertEqual(guest.data["suspend_reason"], "操场维修")
        self.assertTrue(guest.data["season"]["suspended"])
        self.assertEqual(guest.data["suspend_reason"], guest.data["season"]["suspend_reason"])
        self.assertEqual(guest.data["week"], [])
        self.assertEqual(guest.data["today"], [])

        log = SongAuditLog.objects.filter(action="season_suspend").first()
        self.assertIsNotNone(log)
        self.assertEqual(log.detail.get("reason"), "操场维修")

        seasons = self.client.get("/events/song/admin/seasons/")
        self.assertEqual(seasons.status_code, 200)
        row = next(item for item in seasons.data["seasons"] if item["id"] == self.season.pk)
        self.assertTrue(row["suspended"])
        self.assertEqual(row["suspend_reason"], "操场维修")

    def test_suspend_blocks_student_writes_but_keeps_admin_working(self):
        self.assertEqual(self.suspend("临时中止").status_code, 200)

        student_client = APIClient()
        student_client.force_authenticate(user=self.student_user)

        submit = student_client.post(
            "/events/song/submissions/",
            {
                "title": "晴天", "artist": "周杰伦",
                "url": "https://music.163.com/song?id=1",
            },
            format="json",
        )
        self.assertEqual(submit.status_code, 400)
        self.assertTrue(submit.data.get("suspended"))
        self.assertIn("点歌系统暂时中止服务", submit.data["detail"])
        self.assertEqual(submit.data.get("suspend_reason"), "临时中止")
        self.assertFalse(SongSubmission.objects.filter(season=self.season).exists())

        profile = student_client.post(
            "/events/song/profile/",
            {"real_name": "张三", "grade_key": "g6", "class_name": "1班"},
            format="json",
        )
        self.assertEqual(profile.status_code, 400)

        preview = student_client.post(
            "/events/song/metadata/",
            {"url": "https://music.163.com/song?id=1"},
            format="json",
        )
        self.assertEqual(preview.status_code, 400)

        # 管理端在服务中止期间仍可正常读取配置。
        config = self.client.get(f"/events/song/admin/config/?season={self.season.pk}")
        self.assertEqual(config.status_code, 200)
        self.assertTrue(config.data["season"]["suspended"])

    def test_resume_restores_service_without_data_loss(self):
        self.student = self.make_student(
            "甲", self.grades[0], self.grades[0].classes.first(),
        )
        sub = self.make_submission(self.student, title="晴天", artist="周杰伦")

        self.assertEqual(self.suspend("场地调整").status_code, 200)
        resp = self.client.post(
            "/events/song/admin/season/",
            {"action": "resume", "season_id": self.season.pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.season.refresh_from_db()
        self.assertFalse(self.season.suspended)
        self.assertEqual(self.season.suspend_reason, "")
        self.assertIsNone(self.season.suspended_at)
        self.assertIsNone(self.season.suspended_by_id)
        self.assertTrue(SongSubmission.objects.filter(pk=sub.pk).exists())
        self.assertTrue(
            SongAuditLog.objects.filter(action="season_resume").exists()
        )

        guest = APIClient().get("/events/song/portal/")
        self.assertFalse(guest.data["suspended"])
        self.assertEqual(guest.data["suspend_reason"], "")

    def test_archive_or_activate_clears_suspension(self):
        self.assertEqual(self.suspend("临时中止").status_code, 200)
        resp = self.client.post(
            "/events/song/admin/season/",
            {"action": "archive", "season_id": self.season.pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.season.refresh_from_db()
        self.assertEqual(self.season.status, SongSeason.STATUS_ARCHIVED)
        self.assertFalse(self.season.suspended)
        self.assertEqual(self.season.suspend_reason, "")
