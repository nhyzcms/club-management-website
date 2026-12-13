"""跑操点歌 · 配置生命周期（停用/恢复、继承、状态保持、取消归档）。"""
from __future__ import annotations

from datetime import timedelta

from django.contrib.auth.models import Permission, User
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from . import draw, services
from .links import normalize_artist, normalize_title
from .models import (
    SongClass,
    SongDraw,
    SongGrade,
    SongRule,
    SongSeason,
    SongStudent,
    SongSubmission,
)
from .tests import SongFixture


class ConfigFixture(SongFixture):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)

    def payload(self, *, season_id=None, grades=None, status=None, rule=None, name=None,
                start=None, end=None):
        season = {
            "name": name or self.season.name,
            "start_date": (start or self.season.start_date).isoformat(),
            "end_date": (end or self.season.end_date).isoformat(),
            "run_weekdays": self.season.run_weekdays,
        }
        if season_id is not None:
            season["id"] = season_id
        if status is not None:
            season["status"] = status
        body = {
            "season": season,
            "grades": grades if grades is not None else [
                {
                    "key": grade.key, "label": grade.label, "sort": index,
                    "classes": [klass.name for klass in grade.classes.order_by("sort")],
                }
                for index, grade in enumerate(self.season.grades.order_by("sort"))
            ],
        }
        if rule is not None:
            body["rule"] = rule
        return body


class DeactivationTests(ConfigFixture):
    def test_removed_grade_and_class_are_deactivated(self):
        grade = self.grades[0]
        # 班级停用用「保留的年级」来验证：删掉它的第一个班。
        klass = self.grades[1].classes.order_by("sort").first()
        grades = []
        for index, item in enumerate(self.season.grades.order_by("sort")):
            if item.pk == grade.pk:
                continue
            names = [c.name for c in item.classes.order_by("sort")]
            if item.pk == self.grades[1].pk:
                names = names[1:]
            grades.append({
                "key": item.key, "label": item.label, "sort": index, "classes": names,
            })
        resp = self.client.put(
            "/events/song/admin/config/",
            self.payload(season_id=self.season.pk, grades=grades),
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        grade.refresh_from_db()
        klass.refresh_from_db()
        self.assertFalse(grade.active)
        self.assertFalse(klass.active)
        # 新的一周不再给停用年级建名额，也不再把班级抽出来。
        new_week = draw.ensure_week(self.season, self.today + timedelta(days=7))
        self.assertFalse(new_week.draws.filter(grade=grade).exists())
        self.assertNotEqual(draw.pick_class(self.season, self.grades[1]), klass)

    def test_reactivation_restores_grade_and_class(self):
        grade = self.grades[0]
        klass = grade.classes.order_by("sort").first()
        grades = [
            {
                "key": item.key, "label": item.label, "sort": index,
                "classes": [c.name for c in item.classes.order_by("sort")],
            }
            for index, item in enumerate(self.season.grades.order_by("sort"))
            if item.pk != grade.pk
        ]
        self.client.put(
            "/events/song/admin/config/",
            self.payload(season_id=self.season.pk, grades=grades),
            format="json",
        )
        grade.refresh_from_db()
        self.assertFalse(grade.active)
        # 恢复年级及其班级。
        restore = grades + [{
            "key": grade.key, "label": grade.label, "sort": len(grades),
            "classes": [c.name for c in grade.classes.order_by("sort")],
        }]
        self.client.put(
            "/events/song/admin/config/",
            self.payload(season_id=self.season.pk, grades=restore),
            format="json",
        )
        grade.refresh_from_db()
        klass.refresh_from_db()
        self.assertTrue(grade.active)
        self.assertTrue(klass.active)

    def test_inactive_class_is_not_used_for_profile_or_submission(self):
        grade = self.grades[0]
        klass = grade.classes.order_by("sort").first()
        other = grade.classes.order_by("sort").last()
        student = User.objects.create_user("inactive-student", password="p")
        from accounts.test_helpers import grant_verification
        from accounts.testing import make_profile

        make_profile(student, identity="student", real_name="停用测试")
        grant_verification(student)
        services.set_profile(
            self.season, student, real_name="停用测试",
            grade_key=grade.key, class_name=other.name,
        )
        SongClass.objects.filter(pk=klass.pk).update(active=False)
        with self.assertRaises(services.SubmissionError):
            services.set_profile(
                self.season, student, real_name="停用测试",
                grade_key=grade.key, class_name=klass.name,
            )
        SongClass.objects.filter(pk=other.pk).update(active=False)
        with self.assertRaises(services.SubmissionError):
            services.create_submission(
                self.season, student, title="A", artist="A",
                url="https://music.163.com/song?id=99",
            )

    def test_populate_draw_releases_inactive_class(self):
        grade = self.grades[0]
        klass = grade.classes.order_by("sort").first()
        student = self.make_student("班级停用", grade, klass)
        sub = self.make_submission(student, title="A", artist="A")
        week = draw.ensure_week(self.season, self.today)
        row = week.draws.get(grade=grade)
        row.klass = klass
        row.submission = sub
        sub.status = SongSubmission.STATUS_SCHEDULED
        sub.save(update_fields=["status"])
        row.status = SongDraw.STATUS_SCHEDULED
        row.scheduled_date = self.today
        row.save(update_fields=["klass", "submission", "status", "scheduled_date"])
        SongClass.objects.filter(pk=klass.pk).update(active=False)
        draw.populate_draw(row, self.season)
        row.refresh_from_db()
        sub.refresh_from_db()
        self.assertNotEqual(row.klass_id, klass.pk)
        self.assertIn(sub.status, (SongSubmission.STATUS_APPROVED, SongSubmission.STATUS_SCHEDULED))


class StatusPreserveTests(ConfigFixture):
    def test_put_without_status_keeps_active(self):
        resp = self.client.put(
            "/events/song/admin/config/",
            self.payload(season_id=self.season.pk),
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.season.refresh_from_db()
        self.assertEqual(self.season.status, SongSeason.STATUS_ACTIVE)


class InheritanceTests(ConfigFixture):
    def test_template_inherits_previous_rule(self):
        self.rule.banned_artists = ["测试艺人"]
        self.rule.custom_prompt = "测试规则"
        self.rule.save(update_fields=["banned_artists", "custom_prompt"])
        resp = self.client.get("/events/song/admin/config/?template=1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["inherited_from"]["id"], self.season.pk)
        self.assertEqual(resp.data["rule"]["banned_artists"], ["测试艺人"])
        self.assertEqual(resp.data["grades"], [])

    def test_template_includes_previous_structure(self):
        grade = self.grades[0]
        klass = grade.classes.order_by("sort").first()
        SongGrade.objects.filter(pk=grade.pk).update(active=False)
        SongClass.objects.filter(pk=klass.pk).update(active=False)
        resp = self.client.get("/events/song/admin/config/?template=1")
        self.assertEqual(resp.status_code, 200)
        structure = resp.data["previous_structure"]
        self.assertEqual(structure["season"]["id"], self.season.pk)
        copied = next(item for item in structure["grades"] if item["key"] == grade.key)
        self.assertIn(klass.name, copied["classes"])
        self.assertNotIn("active", copied)

    def test_new_season_inherits_previous_rule(self):
        self.rule.banned_artists = ["测试艺人"]
        self.rule.custom_prompt = "测试规则"
        self.rule.save(update_fields=["banned_artists", "custom_prompt"])
        start = self.today + timedelta(days=30)
        end = start + timedelta(days=100)
        resp = self.client.put(
            "/events/song/admin/config/",
            self.payload(
                name="新学期", start=start, end=end, status=SongSeason.STATUS_DRAFT,
                grades=[{"key": "g6", "label": "六年级", "sort": 0, "classes": ["1班"]}],
            ),
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        season = SongSeason.objects.get(pk=resp.data["season"]["id"])
        rule = SongRule.objects.get(season=season)
        self.assertEqual(rule.banned_artists, ["测试艺人"])
        self.assertEqual(rule.custom_prompt, "测试规则")

    def test_explicit_rule_overrides_inheritance(self):
        self.rule.banned_artists = ["旧规则"]
        self.rule.save(update_fields=["banned_artists"])
        start = self.today + timedelta(days=30)
        resp = self.client.put(
            "/events/song/admin/config/",
            self.payload(
                name="覆盖学期", start=start, end=start + timedelta(days=60),
                status=SongSeason.STATUS_DRAFT,
                grades=[{"key": "g6", "label": "六年级", "sort": 0, "classes": ["1班"]}],
                rule={"banned_artists": ["新规则"]},
            ),
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        season = SongSeason.objects.get(pk=resp.data["season"]["id"])
        self.assertEqual(SongRule.objects.get(season=season).banned_artists, ["新规则"])


class UnarchiveTests(ConfigFixture):
    def test_unarchive_permission_is_grantable(self):
        season = SongSeason.objects.create(
            name="已归档", start_date=self.today - timedelta(days=400),
            end_date=self.today - timedelta(days=300),
            status=SongSeason.STATUS_ARCHIVED,
        )
        resp = self.client.post(
            "/events/song/admin/season/",
            {"action": "unarchive", "season_id": season.pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 403)
        # 授权给日常管理员（manage 仍保留），不再只限超管。
        self.teacher.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="events", codename="unarchive_songrequest",
            )
        )
        self.teacher = User.objects.get(pk=self.teacher.pk)
        self.client.force_authenticate(user=self.teacher)
        resp = self.client.post(
            "/events/song/admin/season/",
            {"action": "unarchive", "season_id": season.pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        season.refresh_from_db()
        self.assertEqual(season.status, SongSeason.STATUS_DRAFT)

        # 超管仍有隐式权限，作为兜底。
        another = SongSeason.objects.create(
            name="另一个已归档", start_date=self.today - timedelta(days=800),
            end_date=self.today - timedelta(days=700),
            status=SongSeason.STATUS_ARCHIVED,
        )
        root = User.objects.create_superuser("root-song", password="p")
        self.client.force_authenticate(user=root)
        resp = self.client.post(
            "/events/song/admin/season/",
            {"action": "unarchive", "season_id": another.pk},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)


class SeasonScopedDedupeTests(ConfigFixture):
    @override_settings(SONGREQUEST_METADATA_FETCH=False)
    def test_previous_season_played_song_does_not_block_new_season(self):
        from . import services as song_services

        previous = SongSeason.objects.create(
            name="旧学期", start_date=self.today - timedelta(days=400),
            end_date=self.today - timedelta(days=300),
            status=SongSeason.STATUS_ARCHIVED,
        )
        old_user = User.objects.create_user("old-season-student", password="p")
        old_student = SongStudent.objects.create(
            season=previous, user=old_user, real_name="旧同学",
        )
        SongSubmission.objects.create(
            season=previous, student=old_student, title="晴天", artist="周杰伦",
            platform=SongSubmission.PLATFORM_NETEASE,
            url="https://music.163.com/song?id=777",
            url_key="netease:777",
            title_norm=normalize_title("晴天"), artist_norm=normalize_artist("周杰伦"),
            status=SongSubmission.STATUS_PLAYED, played_at=timezone.now(),
        )
        song_services.set_profile(
            self.season, self.student_user, real_name="张三",
            grade_key=self.grades[0].key,
            class_name=self.grades[0].classes.order_by("sort").first().name,
        )
        submission = song_services.create_submission(
            self.season, self.student_user, title="晴天", artist="周杰伦",
            url="https://music.163.com/song?id=777",
        )
        self.assertEqual(submission.season_id, self.season.pk)


class ConfigChangeDrawTests(ConfigFixture):
    def test_deactivating_class_reassigns_scheduled_draw(self):
        for other in self.grades[1:]:
            other.delete()
        self.grades = [self.grades[0]]
        grade = self.grades[0]
        class_a, class_b = list(grade.classes.order_by("sort", "id"))
        student = self.make_student("甲", grade, class_a)
        sub = self.make_submission(student, title="A", artist="A")
        draw.ensure_week(self.season, self.today)
        rows = draw.ensure_day(self.season, self.today)
        row = next(item for item in rows if item.grade_id == grade.pk)
        self.assertEqual(row.klass_id, class_a.pk)

        grades = []
        for item in self.season.grades.order_by("sort"):
            names = [klass.name for klass in item.classes.order_by("sort")]
            if item.pk == grade.pk:
                names = [class_b.name]
            grades.append({
                "key": item.key, "label": item.label,
                "sort": item.sort, "classes": names,
            })
        resp = self.client.put(
            "/events/song/admin/config/",
            self.payload(season_id=self.season.pk, grades=grades),
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        row.refresh_from_db()
        sub.refresh_from_db()
        self.assertNotEqual(row.klass_id, class_a.pk)
        self.assertEqual(sub.status, SongSubmission.STATUS_APPROVED)

    def test_renaming_grade_and_class_preserves_student_reference(self):
        grade = self.grades[0]
        klass = grade.classes.order_by("sort", "id").first()
        student = self.make_student("甲", grade, klass)
        grades = [{
            "id": grade.pk,
            "key": "grade-renamed",
            "label": "改名年级",
            "sort": grade.sort,
            "classes": [{"id": klass.pk, "name": "改名班级"}],
        }]
        resp = self.client.put(
            "/events/song/admin/config/",
            self.payload(season_id=self.season.pk, grades=grades),
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        grade.refresh_from_db()
        klass.refresh_from_db()
        student.refresh_from_db()
        self.assertEqual(grade.key, "grade-renamed")
        self.assertEqual(klass.name, "改名班级")
        self.assertEqual(student.grade_id, grade.pk)
        self.assertEqual(student.klass_id, klass.pk)
        self.assertTrue(services.quotas(self.season, student.user)["can_submit"])
