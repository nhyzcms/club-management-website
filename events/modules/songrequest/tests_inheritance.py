"""跑操点歌 · 新学期继承上学期未播放歌曲。"""
from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from .models import (
    SongClass,
    SongDraw,
    SongGrade,
    SongSeason,
    SongStudent,
    SongSubmission,
    SongWeek,
)
from .tests_announcement import AnnouncementFixture
from .links import normalize_artist, normalize_title


class InheritanceFixture(AnnouncementFixture):
    def make_target(self):
        target = SongSeason.objects.create(
            name="新学期",
            start_date=self.today + timedelta(days=140),
            end_date=self.today + timedelta(days=260),
            run_weekdays=[1, 2, 3, 4, 5],
            status=SongSeason.STATUS_DRAFT,
            created_by=self.teacher,
        )
        # 新学期启用 g6 / g7，但 g6 只保留 1班（2班停用），g3 整个年级未启用。
        for old_grade in self.season.grades.order_by("sort", "id"):
            if old_grade.key == "g3":
                continue
            new_grade = SongGrade.objects.create(
                season=target, key=old_grade.key, label=old_grade.label,
                sort=old_grade.sort, active=True,
            )
            for old_class in old_grade.classes.order_by("sort", "id"):
                if old_grade.key == "g6" and old_class.name == "2班":
                    continue
                SongClass.objects.create(
                    grade=new_grade, name=old_class.name, sort=old_class.sort, active=True,
                )
        return target

    def seed_old_submissions(self):
        g6, g7, g3 = self.grades[0], self.grades[1], self.grades[4]
        g6_1 = g6.classes.order_by("sort", "id").first()
        g6_2 = g6.classes.order_by("sort", "id").last()
        g7_1 = g7.classes.order_by("sort", "id").first()
        g3_1 = g3.classes.order_by("sort", "id").first()

        rows = {}
        specs = [
            ("eligible-approved", g6, g6_1, "eligible-a", SongSubmission.STATUS_APPROVED),
            ("eligible-scheduled", g7, g7_1, "eligible-b", SongSubmission.STATUS_SCHEDULED),
            ("skip-grade", g3, g3_1, "skip-grade", SongSubmission.STATUS_APPROVED),
            ("skip-class", g6, g6_2, "skip-class", SongSubmission.STATUS_APPROVED),
            ("played", g7, g7_1, "played", SongSubmission.STATUS_PLAYED),
            ("rejected", g7, g7_1, "rejected", SongSubmission.STATUS_REJECTED),
            ("pending", g7, g7_1, "pending", SongSubmission.STATUS_AI_PENDING),
        ]
        for username, grade, klass, title, status in specs:
            student = self.make_student(username, grade, klass)
            submission = self.make_submission(
                student, title=title, artist="测试歌手", status=status,
                played_at=timezone.now() if status == SongSubmission.STATUS_PLAYED else None,
            )
            rows[username] = (student, submission)
        no_profile_user = self._user("skip-profile", identity="student", verified=True)
        no_profile_student = SongStudent.objects.create(
            season=self.season, user=no_profile_user, real_name="无班级",
        )
        rows["skip-profile"] = (
            no_profile_student,
            self.make_submission(
                no_profile_student, title="skip-profile", artist="测试歌手",
                status=SongSubmission.STATUS_APPROVED,
            ),
        )

        week = SongWeek.objects.create(season=self.season, iso_year=2026, iso_week=10)
        draw = SongDraw.objects.create(
            week=week, grade=g7, klass=g7_1,
            submission=rows["eligible-scheduled"][1],
            status=SongDraw.STATUS_SCHEDULED, scheduled_date=self.today,
        )
        return rows, draw


class InheritanceTests(InheritanceFixture):
    def test_preview_counts_eligible_and_skipped_by_status(self):
        target = self.make_target()
        rows, _draw = self.seed_old_submissions()
        resp = self.client.get(
            f"/events/song/admin/season/inheritance/?season={target.pk}",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        data = resp.data
        self.assertEqual(data["previous_season"]["id"], self.season.pk)
        self.assertEqual(data["eligible_count"], 2)
        self.assertEqual(data["skipped_count"], 3)
        self.assertEqual(data["total_count"], 5)
        reasons = {group["reason"]: group for group in data["skipped_groups"]}
        self.assertIn("年级未在新学期启用", reasons)
        self.assertIn("班级未在新学期启用", reasons)
        self.assertIn("学生档案缺少年级或班级", reasons)
        self.assertEqual(reasons["年级未在新学期启用"]["count"], 1)
        self.assertEqual(reasons["班级未在新学期启用"]["count"], 1)
        self.assertEqual(reasons["学生档案缺少年级或班级"]["count"], 1)
        # 预览不写数据。
        self.assertEqual(SongSubmission.objects.filter(season=target).count(), 0)
        self.assertEqual(rows["eligible-approved"][0].submit_count, 0)

    def test_activate_without_inherit_does_not_copy(self):
        target = self.make_target()
        self.seed_old_submissions()
        self.assertEqual(self.upload(season=target).status_code, 201)
        resp = self.client.post(
            "/events/song/admin/season/",
            {"action": "activate", "season_id": target.pk, "inherit_unplayed": False},
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertNotIn("inheritance", resp.data)
        self.assertEqual(SongSubmission.objects.filter(season=target).count(), 0)
        self.assertEqual(SongStudent.objects.filter(season=target).count(), 0)

    def test_activate_with_inherit_copies_unplayed_and_keeps_old_records(self):
        target = self.make_target()
        rows, draw = self.seed_old_submissions()
        self.assertEqual(self.upload(season=target).status_code, 201)
        old_created_at = rows["eligible-approved"][1].created_at
        resp = self.client.post(
            "/events/song/admin/season/",
            {
                "action": "activate", "season_id": target.pk,
                "inherit_unplayed": True, "use_previous_grade_class": True,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        result = resp.data["inheritance"]
        self.assertEqual(result["inherited_count"], 2)
        self.assertEqual(result["skipped_count"], 3)
        self.assertEqual(result["student_profiles_created"], 2)

        copied = list(SongSubmission.objects.filter(season=target).order_by("title"))
        self.assertEqual(len(copied), 2)
        by_title = {item.title: item for item in copied}
        # 启用新学期后待播队列自动补水：继承来的两首直接入队（approved → scheduled）。
        self.assertEqual(by_title["eligible-a"].status, SongSubmission.STATUS_SCHEDULED)
        self.assertEqual(by_title["eligible-b"].status, SongSubmission.STATUS_SCHEDULED)
        self.assertEqual(by_title["eligible-a"].created_at, old_created_at)
        self.assertEqual(by_title["eligible-a"].title_norm, normalize_title("eligible-a"))
        self.assertEqual(by_title["eligible-a"].artist_norm, normalize_artist("测试歌手"))

        old_student_a, old_sub_a = rows["eligible-approved"]
        new_student_a = SongStudent.objects.get(season=target, user=old_student_a.user)
        self.assertEqual(new_student_a.grade.key, "g6")
        self.assertEqual(new_student_a.klass.name, "1班")
        self.assertIsNotNone(new_student_a.class_locked_at)
        self.assertEqual(new_student_a.submit_count, 1)
        self.assertEqual(new_student_a.day_submit_count, 0)
        self.assertIsNone(new_student_a.last_submit_date)
        self.assertEqual(new_student_a.success_count, 0)

        old_sub_a.refresh_from_db()
        old_sub_b = rows["eligible-scheduled"][1]
        old_sub_b.refresh_from_db()
        self.assertEqual(old_sub_a.status, SongSubmission.STATUS_APPROVED)
        self.assertEqual(old_sub_b.status, SongSubmission.STATUS_SCHEDULED)
        draw.refresh_from_db()
        self.assertEqual(draw.status, SongDraw.STATUS_SCHEDULED)
        self.season.refresh_from_db()
        self.assertEqual(self.season.status, SongSeason.STATUS_ARCHIVED)

    def test_activate_with_inherit_requires_previous_grade_class(self):
        target = self.make_target()
        self.seed_old_submissions()
        self.assertEqual(self.upload(season=target).status_code, 201)
        resp = self.client.post(
            "/events/song/admin/season/",
            {
                "action": "activate", "season_id": target.pk,
                "inherit_unplayed": True, "use_previous_grade_class": False,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(SongSubmission.objects.filter(season=target).count(), 0)

    def test_repeat_activate_does_not_copy_twice(self):
        target = self.make_target()
        self.seed_old_submissions()
        self.assertEqual(self.upload(season=target).status_code, 201)
        body = {
            "action": "activate", "season_id": target.pk,
            "inherit_unplayed": True, "use_previous_grade_class": True,
        }
        first = self.client.post("/events/song/admin/season/", body, format="json")
        self.assertEqual(first.status_code, 200, first.data)
        second = self.client.post("/events/song/admin/season/", body, format="json")
        self.assertEqual(second.status_code, 200, second.data)
        self.assertNotIn("inheritance", second.data)
        self.assertEqual(SongSubmission.objects.filter(season=target).count(), 2)
        old_student_a = SongStudent.objects.get(
            season=self.season, user__username="eligible-approved",
        )
        new_student = SongStudent.objects.get(season=target, user=old_student_a.user)
        self.assertEqual(new_student.submit_count, 1)
