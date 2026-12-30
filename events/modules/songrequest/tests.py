"""跑操点歌 · 定向测试（配额 / 去重 / 轮换 / 广播 / AI 策略 / 权限）。"""
from __future__ import annotations

import io
import json
import urllib.error
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.contrib.auth.models import Permission, User
from django.db import IntegrityError, transaction
from django.test import Client, TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Verification
from accounts.test_helpers import grant_verification
from accounts.testing import make_profile
from messaging.models import Notification

from common import ai_openai
from common.ai_agent import AgentResult

from . import ai, draw, lifecycle, report, services
from . import defaults as song_defaults
from .links import LinkError, normalize_artist, normalize_title, parse_song_url
from .metadata import MetadataResult, TrackMetadata
from .timeutils import song_today
from .models import (
    SongAIConfig,
    SongAuditLog,
    SongClass,
    SongDraw,
    SongGrade,
    SongRule,
    SongSeason,
    SongStudent,
    SongSubmission,
    SongWeek,
)


def _perm(codename: str) -> Permission:
    return Permission.objects.get(content_type__app_label="events", codename=codename)


class SongFixture(TestCase):
    """公共夹具：一个进行中的学期 + 五个年级 + 每级两个班。"""

    def setUp(self):
        self.today = song_today()
        self.season = SongSeason.objects.create(
            name="2026-2027 第一学期",
            start_date=self.today - timedelta(days=30),
            end_date=self.today + timedelta(days=120),
            run_weekdays=[1, 2, 3, 4, 5, 6, 7],
            status=SongSeason.STATUS_ACTIVE,
        )
        self.grades = []
        for index, (key, label) in enumerate(
            [("g6", "六年级"), ("g7", "七年级"), ("g1", "高一"), ("g2", "高二"), ("g3", "高三")]
        ):
            grade = SongGrade.objects.create(
                season=self.season, key=key, label=label, sort=index,
            )
            for class_index in range(1, 3):
                SongClass.objects.create(
                    grade=grade, name=f"{class_index}班", sort=class_index,
                )
            self.grades.append(grade)
        self.rule, _ = SongRule.objects.get_or_create(season=self.season)

        self.student_user = self._user("student", identity="student", verified=True)
        self.teacher = self._user("teacher", identity="teacher", verified=True)
        self.broadcaster = self._user("broadcast", identity="student", verified=True)
        self.teacher.user_permissions.add(_perm("manage_songrequest"))
        self.broadcaster.user_permissions.add(_perm("broadcast_songrequest"))

    def _user(self, name, *, identity, verified):
        user = User.objects.create_user(username=name, password="p")
        make_profile(user, identity=identity, real_name="张三" if identity == "student" else "李老师")
        if verified:
            grant_verification(user)
        return user

    def make_student(self, name, grade, klass, *, success=0):
        user = User.objects.create_user(username=name, password="p")
        make_profile(user, identity="student", real_name=name)
        grant_verification(user)
        return SongStudent.objects.create(
            season=self.season, user=user, real_name=name,
            grade=grade, klass=klass, class_locked_at=timezone.now(),
            success_count=success,
        )

    def make_submission(
        self, student, *, title="晴天", artist="周杰伦", status=SongSubmission.STATUS_APPROVED,
        url_key=None, played_at=None,
    ):
        return SongSubmission.objects.create(
            season=self.season, student=student, title=title, artist=artist,
            platform=SongSubmission.PLATFORM_NETEASE,
            url=f"https://music.163.com/song?id={abs(hash((title, artist))) % 10**9}",
            url_key=url_key or f"netease:{abs(hash((title, artist))) % 10**9}",
            title_norm=normalize_title(title), artist_norm=normalize_artist(artist),
            status=status, played_at=played_at,
        )


class LinkTests(TestCase):
    def test_netease(self):
        parsed = parse_song_url("https://music.163.com/song?id=123456")
        self.assertEqual(parsed.platform, "netease")
        self.assertEqual(parsed.url_key, "netease:123456")

    def test_netease_fragment(self):
        parsed = parse_song_url("https://music.163.com/#/song?id=123456")
        self.assertEqual(parsed.url_key, "netease:123456")

    def test_qq(self):
        parsed = parse_song_url("https://y.qq.com/n/ryqq/songDetail/003abcDEF")
        self.assertEqual(parsed.url_key, "qq:003abcDEF")

    def test_kugou(self):
        parsed = parse_song_url(
            "https://www.kugou.com/mixsong/abcdef1234567890.html",
        )
        self.assertEqual(parsed.url_key, "kugou:abcdef1234567890")

    def test_rejects_playlist_and_video(self):
        for url in (
            "https://music.163.com/playlist?id=123",
            "https://y.qq.com/n/ryqq/playlist/123",
            "https://www.douyin.com/video/123",
            "https://www.bilibili.com/video/BV1xx",
        ):
            with self.assertRaises(LinkError):
                parse_song_url(url)

    def test_rejects_qq_short_link(self):
        with self.assertRaises(LinkError):
            parse_song_url("https://c6.y.qq.com/base/fcgi-bin/u?__=abc")

    def test_platform_mismatch(self):
        with self.assertRaises(LinkError):
            parse_song_url("https://music.163.com/song?id=123", platform="qq")

    def test_normalize(self):
        self.assertEqual(normalize_title("晴天 (Live)"), normalize_title("晴天"))
        self.assertEqual(normalize_artist("周杰伦 / 方文山"), normalize_artist("方文山、周杰伦"))


class SeasonConstraintTests(SongFixture):
    def test_only_one_active(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SongSeason.objects.create(
                    name="另一个", start_date=self.today, end_date=self.today + timedelta(days=1),
                    status=SongSeason.STATUS_ACTIVE,
                )

    def test_is_running_on(self):
        self.assertTrue(self.season.is_running_on(self.today))
        self.assertFalse(self.season.is_running_on(self.season.end_date + timedelta(days=1)))


class ProfileQuotaTests(SongFixture):
    def test_profile_locks_class(self):
        student = services.set_profile(
            self.season, self.student_user,
            grade_key="g6", class_name="1班",
        )
        self.assertIsNotNone(student.class_locked_at)
        with self.assertRaises(services.SubmissionError):
            services.set_profile(
                self.season, self.student_user,
                grade_key="g6", class_name="2班",
            )

    @mock.patch("events.modules.songrequest.ai.queue_review", return_value="")
    def test_teacher_can_register_and_submit(self, _queue):
        """教师与学生同权：登记任教年级 / 班级后即可投稿。"""
        student = services.set_profile(
            self.season, self.teacher,
            grade_key="g6", class_name="1班",
        )
        self.assertEqual(student.real_name, "李老师")
        self.assertIsNotNone(student.class_locked_at)
        submission = services.create_submission(
            self.season, self.teacher,
            title="歌唱祖国", artist="群星", platform="netease",
            url="https://music.163.com/song?id=77",
        )
        self.assertEqual(submission.status, SongSubmission.STATUS_AI_PENDING)
        self.assertIsNotNone(submission.ai_queued_at)

    def test_profile_name_comes_from_account(self):
        """姓名锁定账户实名：即使调用方硬塞姓名也不采纳。"""
        student = services.set_profile(
            self.season, self.student_user,
            grade_key="g6", class_name="1班",
        )
        self.assertEqual(student.real_name, "张三")

    def test_profile_requires_account_real_name(self):
        user = User.objects.create_user(username="noname", password="p")
        make_profile(user, identity="student", real_name="")
        grant_verification(user)
        with self.assertRaises(services.SubmissionError) as ctx:
            services.set_profile(self.season, user, grade_key="g6", class_name="1班")
        self.assertIn("真实姓名", str(ctx.exception))

    @mock.patch("events.modules.songrequest.ai.queue_review", return_value="")
    def test_multiple_pending_allowed(self, _queue):
        services.set_profile(
            self.season, self.student_user,
            grade_key="g6", class_name="1班",
        )
        first = services.create_submission(
            self.season, self.student_user,
            title="晴天", artist="周杰伦", platform="netease",
            url="https://music.163.com/song?id=1",
        )
        self.assertEqual(first.status, SongSubmission.STATUS_AI_PENDING)
        second = services.create_submission(
            self.season, self.student_user,
            title="七里香", artist="周杰伦", platform="netease",
            url="https://music.163.com/song?id=2",
        )
        self.assertEqual(second.status, SongSubmission.STATUS_AI_PENDING)
        quotas = services.quotas(self.season, self.student_user)
        self.assertTrue(quotas["active"])
        self.assertEqual(quotas["daily_used"], 2)
        # 每日上限仍生效（而非「已有一首活跃投稿」）。
        with self.assertRaises(services.SubmissionError) as ctx:
            services.create_submission(
                self.season, self.student_user,
                title="稻香", artist="周杰伦", platform="netease",
                url="https://music.163.com/song?id=3",
            )
        self.assertIn("每天最多提交", str(ctx.exception))

    @mock.patch("events.modules.songrequest.ai.queue_review", return_value="")
    def test_daily_limit_after_rejects(self, _queue):
        services.set_profile(
            self.season, self.student_user,
            grade_key="g6", class_name="1班",
        )
        for index in range(2):
            sub = services.create_submission(
                self.season, self.student_user,
                title=f"歌{index}", artist="歌手", platform="netease",
                url=f"https://music.163.com/song?id={index}",
            )
            sub.status = SongSubmission.STATUS_REJECTED
            sub.save(update_fields=["status"])
        with self.assertRaises(services.SubmissionError) as ctx:
            services.create_submission(
                self.season, self.student_user,
                title="第三首", artist="歌手", platform="netease",
                url="https://music.163.com/song?id=3",
            )
        self.assertIn("每天最多", str(ctx.exception))

    @mock.patch("events.modules.songrequest.ai.queue_review", return_value="")
    def test_dedupe_active_and_recent(self, _queue):
        services.set_profile(
            self.season, self.student_user,
            grade_key="g6", class_name="1班",
        )
        other = self.make_student("李四", self.grades[0], self.grades[0].classes.first())
        self.make_submission(other, title="晴天", artist="周杰伦", status=SongSubmission.STATUS_APPROVED)
        with self.assertRaises(services.SubmissionError) as ctx:
            services.create_submission(
                self.season, self.student_user,
                title="晴天", artist="周杰伦", platform="netease",
                url="https://music.163.com/song?id=999",
            )
        self.assertIn("已经在待播池", str(ctx.exception))

    @mock.patch("events.modules.songrequest.ai.queue_review", return_value="")
    def test_dedupe_recent_played(self, _queue):
        services.set_profile(
            self.season, self.student_user,
            grade_key="g6", class_name="1班",
        )
        other = self.make_student("李四", self.grades[0], self.grades[0].classes.first())
        self.make_submission(
            other, title="晴天", artist="周杰伦",
            status=SongSubmission.STATUS_PLAYED,
            played_at=timezone.now() - timedelta(days=10),
        )
        with self.assertRaises(services.SubmissionError) as ctx:
            services.create_submission(
                self.season, self.student_user,
                title="晴天", artist="周杰伦", platform="netease",
                url="https://music.163.com/song?id=998",
            )
        self.assertIn("30 天", str(ctx.exception))


class RotationTests(SongFixture):
    def setUp(self):
        super().setUp()
        self.grade = self.grades[0]
        # 轮换测试只留一个年级，避免「每天排的是别的年级」干扰断言。
        for grade in self.grades[1:]:
            grade.delete()
        self.grades = [self.grade]
        self.class_a = self.grade.classes.order_by("sort").first()
        self.class_b = self.grade.classes.order_by("sort").last()
        self.student_a = self.make_student("甲", self.grade, self.class_a)
        self.student_a2 = self.make_student("甲二", self.grade, self.class_a)
        self.student_b = self.make_student("乙", self.grade, self.class_b)
        self.student_b2 = self.make_student("乙二", self.grade, self.class_b)

    def test_round_rotation_and_skip(self):
        self.make_submission(self.student_a, title="A1", artist="A")
        self.make_submission(self.student_a2, title="A2", artist="A")
        self.make_submission(self.student_b, title="B1", artist="B")
        self.make_submission(self.student_b2, title="B2", artist="B")
        day = self.today
        rows = draw.ensure_day(self.season, day)
        first = next(row for row in rows if row.grade_id == self.grade.pk)
        self.assertEqual(first.klass_id, self.class_a.pk)
        lifecycle.mark_played(first.pk, self.teacher)

        rows = draw.ensure_day(self.season, day + timedelta(days=7))
        second = next(row for row in rows if row.grade_id == self.grade.pk)
        self.assertEqual(second.klass_id, self.class_b.pk)
        # 测试用未来日期推进轮换；真实广播只能确认今天，所以先把排期挪到今天。
        second.scheduled_date = self.today
        second.save(update_fields=["scheduled_date"])
        lifecycle.mark_played(second.pk, self.teacher)

        # 两个班都播过 → 进入下一轮，应该又回到 A。
        rows = draw.ensure_day(self.season, day + timedelta(days=14))
        third = next(row for row in rows if row.grade_id == self.grade.pk)
        self.assertEqual(third.klass_id, self.class_a.pk)

    def test_empty_class_gets_makeup(self):
        # A 班没有候选，B 班有 → 先抽 B，A 标记待补。
        self.make_submission(self.student_b, title="B", artist="B")
        rows = draw.ensure_day(self.season, self.today)
        first = next(row for row in rows if row.grade_id == self.grade.pk)
        self.assertEqual(first.klass_id, self.class_b.pk)
        self.class_a.refresh_from_db()
        self.assertTrue(self.class_a.makeup_due)

        # 下一轮 A 有候选 → 优先补 A。
        self.make_submission(self.student_a, title="A", artist="A")
        lifecycle.mark_played(first.pk, self.teacher)
        # 让 B 的轮次也过去：把 round 推进到 2，再抽。
        self.grade.refresh_from_db()
        self.grade.round_no = 2
        self.grade.cursor = 0
        self.grade.save(update_fields=["round_no", "cursor"])
        rows = draw.ensure_day(self.season, self.today + timedelta(days=7))
        second = next(row for row in rows if row.grade_id == self.grade.pk)
        self.assertEqual(second.klass_id, self.class_a.pk)
        self.assertFalse(second.submission is None)

    def test_week_has_one_slot_per_grade(self):
        week = draw.ensure_week(self.season, self.today)
        self.assertEqual(week.draws.count(), len(self.grades))
        self.assertEqual(len(set(week.draws.values_list("grade_id", flat=True))), len(self.grades))


class BroadcastTests(SongFixture):
    def setUp(self):
        super().setUp()
        # 轮转修复后「今天第一个名额」不一定是 grades[0]；跟着本周顺序走。
        week = draw.ensure_week(self.season, self.today)
        first_pk = week.grade_order[0]
        self.grade = next(grade for grade in self.grades if grade.pk == first_pk)
        self.klass = self.grade.classes.order_by("sort").first()
        self.student = self.make_student("甲", self.grade, self.klass)
        self.sub = self.make_submission(self.student, title="A", artist="A")

    def test_played_marks_success(self):
        rows = draw.ensure_day(self.season, self.today)
        row = next(row for row in rows if row.grade_id == self.grade.pk)
        lifecycle.mark_played(row.pk, self.teacher)
        self.sub.refresh_from_db()
        self.student.refresh_from_db()
        self.assertEqual(self.sub.status, SongSubmission.STATUS_PLAYED)
        self.assertEqual(self.student.success_count, 1)

    def test_invalid_refills_or_vacant(self):
        rows = draw.ensure_day(self.season, self.today)
        row = next(row for row in rows if row.grade_id == self.grade.pk)
        lifecycle.mark_invalid(row.pk, self.teacher)
        self.sub.refresh_from_db()
        row.refresh_from_db()
        self.assertEqual(self.sub.status, SongSubmission.STATUS_INVALID)
        self.assertEqual(row.status, SongDraw.STATUS_VACANT)

    def test_stop_defers_and_reschedules(self):
        rows = draw.ensure_day(self.season, self.today)
        row = next(row for row in rows if row.grade_id == self.grade.pk)
        self.assertEqual(lifecycle.stop_day(self.season, self.today, self.teacher), 1)
        row.refresh_from_db()
        self.assertEqual(row.status, SongDraw.STATUS_DEFERRED)
        self.assertIsNone(row.scheduled_date)
        rows = draw.ensure_day(self.season, self.today + timedelta(days=1))
        again = next(item for item in rows if item.grade_id == self.grade.pk)
        self.assertEqual(again.status, SongDraw.STATUS_SCHEDULED)
        self.assertEqual(again.submission_id, self.sub.pk)


class AITests(SongFixture):
    def test_parse_verdict(self):
        verdict = ai.parse_verdict(
            '{"decision":"reject","hard_rule_hit":false,"ip_blacklist_hit":true,'
            '"ip_names":["某作品"],"language":"日语","morality_risk":"high",'
            '"run_suitability":"unsuitable","confidence":0.9,"reasons":["不适合"]}'
        )
        self.assertEqual(verdict["decision"], "reject")
        self.assertTrue(verdict["ip_blacklist_hit"])
        self.assertEqual(verdict["language"], "日语")

    def test_should_reject(self):
        verdict = {
            "decision": "pass", "hard_rule_hit": False, "ip_blacklist_hit": False,
            "language": "日语", "morality_risk": "none", "run_suitability": "suitable",
            "confidence": 0.9, "reasons": [],
        }
        reject, _ = ai.should_reject(verdict, self.rule)
        self.assertTrue(reject)
        verdict["confidence"] = 0.5
        reject, _ = ai.should_reject(verdict, self.rule)
        self.assertFalse(reject)

    def test_other_language_uses_admin_filled_tokens(self):
        self.rule.blocked_languages = ["other"]
        self.rule.blocked_language_other = "法语 德语"
        self.rule.save(update_fields=["blocked_languages", "blocked_language_other"])
        verdict = {
            "decision": "pass", "language": "法语", "hard_rule_hit": False,
            "ip_blacklist_hit": False, "morality_risk": "none",
            "run_suitability": "suitable", "confidence": 0.9, "reasons": [],
        }
        self.assertTrue(ai.should_reject(verdict, self.rule)[0])
        verdict["language"] = "英语"
        self.assertFalse(ai.should_reject(verdict, self.rule)[0])

    def test_hard_rule_rejects_without_ai(self):
        self.rule.banned_artists = ["周杰伦"]
        self.rule.save(update_fields=["banned_artists"])
        services.set_profile(
            self.season, self.student_user,
            grade_key="g6", class_name="1班",
        )
        sub = services.create_submission(
            self.season, self.student_user,
            title="晴天", artist="周杰伦", platform="netease",
            url="https://music.163.com/song?id=1",
        )
        result = ai.review_submission(sub.pk)
        sub.refresh_from_db()
        self.assertEqual(result["source"], "hard_rule")
        self.assertEqual(sub.status, SongSubmission.STATUS_AI_REJECTED)

    def test_ai_unavailable_goes_manual(self):
        services.set_profile(
            self.season, self.student_user,
            grade_key="g6", class_name="1班",
        )
        sub = services.create_submission(
            self.season, self.student_user,
            title="晴天", artist="周杰伦", platform="netease",
            url="https://music.163.com/song?id=2",
        )
        ai.review_submission(sub.pk)
        sub.refresh_from_db()
        self.assertEqual(sub.status, SongSubmission.STATUS_MANUAL_PENDING)


class PermissionTests(SongFixture):
    def setUp(self):
        super().setUp()
        self.client = APIClient()

    def test_unverified_student_cannot_submit(self):
        user = User.objects.create_user(username="unverified", password="p")
        make_profile(user, identity="student", real_name="未认证")
        self.client.force_authenticate(user=user)
        resp = self.client.post("/events/song/submissions/", {
            "title": "晴天", "artist": "周杰伦", "platform": "netease",
            "url": "https://music.163.com/song?id=1",
        }, format="json")
        self.assertEqual(resp.status_code, 403)

    def test_student_cannot_review(self):
        self.client.force_authenticate(user=self.student_user)
        resp = self.client.get("/events/song/admin/review/")
        self.assertEqual(resp.status_code, 403)

    def test_teacher_can_review(self):
        self.client.force_authenticate(user=self.teacher)
        resp = self.client.get("/events/song/admin/review/")
        self.assertEqual(resp.status_code, 200)

    def test_broadcaster_can_today(self):
        self.client.force_authenticate(user=self.broadcaster)
        resp = self.client.get("/events/song/broadcast/today/")
        self.assertEqual(resp.status_code, 200)

    def test_portal_marks_teacher_for_admin_entry(self):
        self.client.force_authenticate(user=self.teacher)
        resp = self.client.get("/events/song/portal/")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data["is_admin"])
        self.assertTrue(resp.data["can_broadcast"])

    def test_teacher_can_participate(self):
        """教师已认证 → 允许参与点歌（2026-12 新需求）。"""
        self.client.force_authenticate(user=self.teacher)
        resp = self.client.get("/events/song/portal/")
        self.assertTrue(resp.data["can_participate"])
        self.assertEqual(resp.data["profile"]["real_name"], "李老师")
        resp = self.client.post("/events/song/profile/", {
            "grade_key": "g6", "class_name": "1班",
        }, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["student"]["real_name"], "李老师")

    def test_graduate_cannot_participate(self):
        user = User.objects.create_user(username="graduate", password="p")
        make_profile(user, identity="graduate", real_name="已毕业")
        grant_verification(user)
        self.client.force_authenticate(user=user)
        resp = self.client.get("/events/song/portal/")
        self.assertFalse(resp.data["can_participate"])
        resp = self.client.post("/events/song/profile/", {
            "grade_key": "g6", "class_name": "1班",
        }, format="json")
        self.assertEqual(resp.status_code, 403)

    def test_profile_payload_name_is_ignored(self):
        """前端即使还传 real_name，也不会写进档案。"""
        self.client.force_authenticate(user=self.student_user)
        resp = self.client.post("/events/song/profile/", {
            "real_name": "冒名", "grade_key": "g6", "class_name": "1班",
        }, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["student"]["real_name"], "张三")

    def test_portal_marks_broadcaster(self):
        self.client.force_authenticate(user=self.broadcaster)
        resp = self.client.get("/events/song/portal/")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data["is_admin"])
        self.assertTrue(resp.data["can_broadcast"])

    def test_portal_hides_admin_entry_from_students_and_guests(self):
        self.client.force_authenticate(user=self.student_user)
        resp = self.client.get("/events/song/portal/")
        self.assertFalse(resp.data["is_admin"])
        self.assertFalse(resp.data["can_broadcast"])

        guest = APIClient()
        resp = guest.get("/events/song/portal/")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data["is_admin"])
        self.assertFalse(resp.data["can_broadcast"])


class MetadataCrossCheckTests(SongFixture):
    """平台元数据 × 学生填写：交叉验证只在成功抓到元数据时生效。"""

    def setUp(self):
        super().setUp()
        services.set_profile(
            self.season, self.student_user,
            grade_key="g6", class_name="1班",
        )

    @mock.patch("events.modules.songrequest.ai.queue_review", return_value="")
    @mock.patch("events.modules.songrequest.services.metadata_module.fetch_metadata")
    def test_matching_metadata_creates_submission(self, fetch, _queue):
        fetch.return_value = MetadataResult(
            TrackMetadata(
                platform="netease", title="晴天 (Live)", artist="周杰伦",
                album="叶惠美", duration_ms=269000,
            ),
            "",
        )
        submission = services.create_submission(
            self.season, self.student_user,
            title="晴天", artist="周杰伦",
            url="https://music.163.com/song?id=186016",
        )
        # 平台从链接识别，前端不再传 platform。
        self.assertEqual(submission.platform, "netease")
        self.assertEqual(submission.meta_snapshot["status"], "matched")
        self.assertEqual(submission.meta_snapshot["album"], "叶惠美")
        self.assertEqual(submission.meta_snapshot["artist"], "周杰伦")

    @mock.patch("events.modules.songrequest.ai.queue_review", return_value="")
    @mock.patch("events.modules.songrequest.services.metadata_module.fetch_metadata")
    def test_mismatched_metadata_blocks_and_returns_fetched(self, fetch, _queue):
        fetch.return_value = MetadataResult(
            TrackMetadata(platform="netease", title="晴天", artist="周杰伦"), "",
        )
        with self.assertRaises(services.MetadataMismatch) as ctx:
            services.create_submission(
                self.season, self.student_user,
                title="七里香", artist="周杰伦",
                url="https://music.163.com/song?id=186016",
            )
        self.assertEqual(ctx.exception.fetched, {"title": "晴天", "artist": "周杰伦"})
        self.assertIn("晴天", str(ctx.exception))
        self.assertEqual(SongSubmission.objects.filter(season=self.season).count(), 0)
        student = SongStudent.objects.get(season=self.season, user=self.student_user)
        self.assertEqual(student.submit_count, 0)

    @mock.patch("events.modules.songrequest.ai.queue_review", return_value="")
    @mock.patch("events.modules.songrequest.services.metadata_module.fetch_metadata")
    def test_unavailable_metadata_does_not_block(self, fetch, _queue):
        fetch.return_value = MetadataResult(None, "酷狗单曲接口需要登录态，暂时只能按你填写的信息校验")
        submission = services.create_submission(
            self.season, self.student_user,
            title="晴天", artist="周杰伦",
            url="https://www.kugou.com/mixsong/abcdef1234567890.html",
        )
        self.assertEqual(submission.platform, "kugou")
        self.assertEqual(submission.meta_snapshot["status"], "unavailable")
        self.assertIn("酷狗", submission.meta_snapshot["reason"])

    @mock.patch("events.modules.songrequest.ai.queue_review", return_value="")
    def test_dedupe_uses_normalized_metadata_across_platforms(self, _queue):
        other = self.make_student("李四", self.grades[0], self.grades[0].classes.first())
        self.make_submission(
            other, title="晴天 (Live)", artist="周杰伦 / 方文山",
            status=SongSubmission.STATUS_APPROVED,
        )
        with self.assertRaises(services.SubmissionError) as ctx:
            services.create_submission(
                self.season, self.student_user,
                title="晴天", artist="方文山、周杰伦",
                url="https://y.qq.com/n/ryqq/songDetail/003abcDEF",
            )
        self.assertIn("待播池", str(ctx.exception))


class MetadataAPITests(SongFixture):
    """链接预览 / 已知曲目索引端点。"""

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(user=self.student_user)
        services.set_profile(
            self.season, self.student_user,
            grade_key="g6", class_name="1班",
        )

    @mock.patch("events.modules.songrequest.views.metadata_mod.fetch_metadata")
    def test_preview_returns_platform_and_metadata(self, fetch):
        fetch.return_value = MetadataResult(
            TrackMetadata(platform="netease", title="晴天", artist="周杰伦", album="叶惠美"), "",
        )
        resp = self.client.post(
            "/events/song/metadata/",
            {"url": "https://music.163.com/song?id=186016"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["platform"], "netease")
        self.assertEqual(resp.data["metadata"]["title"], "晴天")
        self.assertEqual(resp.data["canonical_url"], "https://music.163.com/song?id=186016")

    def test_preview_rejects_playlist_link(self):
        resp = self.client.post(
            "/events/song/metadata/",
            {"url": "https://music.163.com/playlist?id=123"},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)

    @mock.patch("events.modules.songrequest.views.metadata_mod.fetch_metadata")
    def test_submit_mismatch_returns_fetched_metadata(self, fetch):
        fetch.return_value = MetadataResult(
            TrackMetadata(platform="netease", title="晴天", artist="周杰伦"), "",
        )
        resp = self.client.post(
            "/events/song/submissions/",
            {
                "title": "七里香", "artist": "周杰伦",
                "url": "https://music.163.com/song?id=186016",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data["code"], "metadata_mismatch")
        self.assertEqual(resp.data["fetched"]["title"], "晴天")
        self.assertFalse(SongSubmission.objects.filter(season=self.season).exists())

    @mock.patch("events.modules.songrequest.ai.queue_review", return_value="")
    def test_track_index_lists_active_and_recent_only(self, _queue):
        grade = self.grades[0]
        klass = grade.classes.first()
        active_student = self.make_student("活跃", grade, klass)
        self.make_submission(active_student, title="晴天", artist="周杰伦")
        recent_student = self.make_student("近期", grade, klass)
        self.make_submission(
            recent_student, title="七里香", artist="周杰伦",
            status=SongSubmission.STATUS_PLAYED,
            played_at=timezone.now() - timedelta(days=10),
        )
        old_student = self.make_student("久远", grade, klass)
        self.make_submission(
            old_student, title="夜曲", artist="周杰伦",
            status=SongSubmission.STATUS_PLAYED,
            played_at=timezone.now() - timedelta(days=45),
        )
        rejected_student = self.make_student("拒绝", grade, klass)
        self.make_submission(
            rejected_student, title="退后", artist="周杰伦",
            status=SongSubmission.STATUS_REJECTED,
        )

        resp = self.client.get("/events/song/tracks/")
        self.assertEqual(resp.status_code, 200)
        titles = {row["title"] for row in resp.data["results"]}
        self.assertEqual(titles, {"晴天", "七里香"})


class WeekReportTests(SongFixture):
    """一周结束后的入选名单：通知管理员 + 幂等 + 管理端读取。"""

    def setUp(self):
        super().setUp()
        self.grade = self.grades[0]
        self.klass = self.grade.classes.order_by("sort").first()
        self.student = self.make_student("甲", self.grade, self.klass)
        self.sub = self.make_submission(self.student, title="晴天", artist="周杰伦")
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)

    def _finished_week(self) -> SongWeek:
        week = draw.ensure_week(self.season, self.today - timedelta(days=7))
        row = SongDraw.objects.get(week=week, grade=self.grade)
        row.submission = self.sub
        row.status = SongDraw.STATUS_SCHEDULED
        row.scheduled_date = self.today - timedelta(days=7)
        row.save(update_fields=["submission", "status", "scheduled_date"])
        return week

    def test_finalize_sends_once_and_is_idempotent(self):
        week = self._finished_week()
        sent = report.finalize_finished_weeks(self.season, today=self.today)
        self.assertEqual(len(sent), 1)
        week.refresh_from_db()
        self.assertIsNotNone(week.report_sent_at)
        self.assertEqual(sent[0]["counts"]["selected"], 1)
        self.assertIn("晴天", [row["title"] for row in sent[0]["rows"]])

        notifications = Notification.objects.filter(
            recipient=self.teacher, category="songrequest", event="week_report",
        )
        self.assertEqual(notifications.count(), 1)

        # 再跑一次：不发通知、不重复发名单。
        again = report.finalize_finished_weeks(self.season, today=self.today)
        self.assertEqual(again, [])
        self.assertEqual(notifications.count(), 1)

    def test_current_week_is_not_reported(self):
        draw.ensure_week(self.season, self.today)
        sent = report.finalize_finished_weeks(self.season, today=self.today)
        self.assertEqual(sent, [])

    def test_admin_report_endpoint_returns_latest(self):
        self._finished_week()
        report.finalize_finished_weeks(self.season, today=self.today)
        resp = self.client.get("/events/song/admin/report/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["report"]["counts"]["selected"], 1)
        self.assertIn("甲", [row["student_name"] for row in resp.data["report"]["rows"]])
        self.assertTrue(resp.data["weeks"][0]["reported"])


class AdminConsoleTests(SongFixture):
    """管理台（前端 /#/song/manage）依赖的接口：AI / 学期 / 检索 / 审计 / 导出。"""

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)
        self.klass = self.grades[0].classes.order_by("sort").first()
        self.student = self.make_student("小明", self.grades[0], self.klass)
        self.submission = self.make_submission(
            self.student, status=SongSubmission.STATUS_MANUAL_PENDING,
        )

    def test_ai_config_never_returns_api_key(self):
        SongAIConfig.objects.create(
            base_url="https://example.test/v1", model="demo", api_key="sk-secret", enabled=True,
        )
        resp = self.client.get("/events/song/admin/ai/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertNotIn("sk-secret", body)
        self.assertTrue(resp.data["api_key_set"])
        self.assertTrue(resp.data["ready"])

    def test_ai_config_blank_key_keeps_saved_key(self):
        cfg = SongAIConfig.objects.create(
            base_url="https://example.test/v1", model="old", api_key="old-key", enabled=False,
        )
        resp = self.client.put(
            "/events/song/admin/ai/",
            {"model": "new-model", "api_key": "", "enabled": True},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        cfg.refresh_from_db()
        self.assertEqual(cfg.api_key, "old-key")
        self.assertEqual(cfg.model, "new-model")
        self.assertTrue(cfg.enabled)

    def test_ai_test_uses_draft_parameters(self):
        with mock.patch(
            "events.modules.songrequest.views.ai_openai.test_connection",
            return_value={"ok": True, "latency_ms": 12, "reply": "正常"},
        ) as probe:
            resp = self.client.post(
                "/events/song/admin/ai/test/",
                {"base_url": "https://draft.test/v1", "model": "draft-model", "api_key": "sk-x"},
                format="json",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data["ok"])
        cfg = probe.call_args[0][0]
        self.assertEqual(cfg.base_url, "https://draft.test/v1")
        self.assertEqual(cfg.model, "draft-model")
        # 草稿只用于试跑，不落库。
        self.assertFalse(SongAIConfig.objects.exists())

    def test_ai_models_returns_provider_list(self):
        with mock.patch(
            "events.modules.songrequest.views.ai_openai.list_models",
            return_value=["m1", "m2"],
        ):
            resp = self.client.post(
                "/events/song/admin/ai/models/",
                {"base_url": "https://draft.test/v1"},
                format="json",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["models"], ["m1", "m2"])

    def test_ai_search_test_uses_draft_parameters(self):
        with mock.patch(
            "events.modules.songrequest.views.ai_search.test_connection",
            return_value={"ok": True, "latency_ms": 20, "count": 2, "sample_title": "上海天气"},
        ) as probe:
            resp = self.client.post(
                "/events/song/admin/ai/search-test/",
                {
                    "search_provider": "tavily",
                    "search_api_key": "sk-search-draft",
                    "search_max_results": 3,
                },
                format="json",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data["ok"])
        cfg = probe.call_args[0][0]
        self.assertEqual(cfg.search_provider, "tavily")
        self.assertEqual(cfg.search_api_key, "sk-search-draft")
        self.assertEqual(cfg.search_max_results, 3)
        # 草稿只用于试跑，不落库。
        self.assertFalse(SongAIConfig.objects.exists())

    def test_ai_config_requires_manage_permission(self):
        self.client.force_authenticate(user=self.student_user)
        self.assertEqual(self.client.get("/events/song/admin/ai/").status_code, 403)
        self.assertEqual(self.client.post("/events/song/admin/ai/models/").status_code, 403)
        self.assertEqual(self.client.post("/events/song/admin/ai/search-test/").status_code, 403)

    def test_seasons_list_and_historical_read(self):
        old = SongSeason.objects.create(
            name="2025-2026 第一学期",
            start_date=self.today - timedelta(days=400),
            end_date=self.today - timedelta(days=300),
            status=SongSeason.STATUS_ARCHIVED,
        )
        resp = self.client.get("/events/song/admin/seasons/")
        self.assertEqual(resp.status_code, 200)
        names = [row["name"] for row in resp.data["seasons"]]
        self.assertIn(old.name, names)
        self.assertEqual(resp.data["active_id"], self.season.pk)
        # 历史学期可读。
        detail = self.client.get(f"/events/song/admin/config/?season={old.pk}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data["season"]["id"], old.pk)
        self.assertFalse(detail.data["writable"])

    def test_archived_season_is_read_only(self):
        self.season.status = SongSeason.STATUS_ARCHIVED
        self.season.save(update_fields=["status"])
        resp = self.client.put(
            "/events/song/admin/config/",
            {
                "season": {
                    "id": self.season.pk, "name": self.season.name,
                    "start_date": self.season.start_date.isoformat(),
                    "end_date": self.season.end_date.isoformat(),
                    "run_weekdays": [1, 2, 3],
                },
                "grades": [{"key": "g6", "label": "六年级", "classes": ["1班"]}],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        review = self.client.post(
            f"/events/song/admin/review/{self.submission.pk}/",
            {"action": "approve", "note": ""}, format="json",
        )
        self.assertEqual(review.status_code, 400)

    def test_submission_search_filters(self):
        other_grade = self.grades[1]
        other_student = self.make_student("小红", other_grade, other_grade.classes.first())
        self.make_submission(
            other_student, title="稻香", artist="周杰伦",
            status=SongSubmission.STATUS_PLAYED,
        )
        by_grade = self.client.get(f"/events/song/admin/submissions/?grade={other_grade.key}")
        self.assertEqual(by_grade.status_code, 200)
        self.assertEqual(by_grade.data["total"], 1)
        self.assertEqual(by_grade.data["results"][0]["student"]["grade"], other_grade.label)
        by_status = self.client.get("/events/song/admin/submissions/?status=manual_pending")
        self.assertEqual(by_status.data["total"], 1)
        by_q = self.client.get("/events/song/admin/submissions/?q=小明")
        self.assertEqual(by_q.data["total"], 1)

    def test_audit_list_has_human_labels(self):
        SongAuditLog.objects.create(
            season=self.season, actor=self.teacher, action="approve",
            target_type="submission", target_id=self.submission.pk,
        )
        resp = self.client.get("/events/song/admin/audit/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["total"], 1)
        self.assertEqual(resp.data["results"][0]["action_label"], "人工通过")
        self.assertEqual(resp.data["results"][0]["actor"], "李老师")

    def test_audit_shows_historical_result_and_song_without_raw_fields(self):
        SongAuditLog.objects.create(
            season=self.season, actor=self.teacher, action="reject",
            target_type="submission", target_id=self.submission.pk,
            detail={"title": "当时的歌名", "artist": "演唱者", "note": "内部审核备注"},
        )
        SongAuditLog.objects.create(
            season=self.season, actor=self.teacher, action="ai_test",
        )
        resp = self.client.get("/events/song/admin/audit/")
        self.assertEqual(resp.status_code, 200)
        rows = {row["action"]: row for row in resp.data["results"]}
        self.assertEqual(rows["reject"]["song"], {
            "song_name": "当时的歌名", "student_name": "小明",
            "grade": self.grades[0].label, "class_name": self.klass.name,
        })
        self.assertEqual(rows["reject"]["decision"], "不通过")
        self.assertEqual(rows["reject"]["review_change"]["status_label"], "待人工审核")
        self.assertIsNone(rows["reject"]["review_change"]["action"])
        self.assertIsNone(rows["ai_test"]["song"])
        self.assertNotIn("detail", rows["reject"])
        self.assertNotContains(resp, "内部审核备注")
        self.assertNotContains(resp, "演唱者")

    def test_manual_approved_search_and_excel_share_filters(self):
        from openpyxl import load_workbook

        included = set()
        statuses = (
            SongSubmission.STATUS_APPROVED, SongSubmission.STATUS_SCHEDULED,
            SongSubmission.STATUS_PLAYED, SongSubmission.STATUS_MANUAL_PENDING,
            SongSubmission.STATUS_REJECTED, SongSubmission.STATUS_INVALID,
            SongSubmission.STATUS_WITHDRAWN,
        )
        for index, status in enumerate(statuses * 4):
            student = self.make_student(f"甲{index}", self.grades[0], self.klass)
            sub = self.make_submission(student, title=f"筛选歌曲{index}", status=status)
            SongSubmission.objects.filter(pk=sub.pk).update(reviewed_at=timezone.now())
            if status in (*SongSubmission.POOL_STATUSES, SongSubmission.STATUS_PLAYED):
                included.add(sub.title)
        self.make_submission(self.student, title="筛选歌曲无人工记录")
        params = {
            "status": "manual_approved", "grade": self.grades[0].key,
            "klass": self.klass.name, "q": "筛选歌曲", "page_size": 10,
        }
        first = self.client.get("/events/song/admin/submissions/", params)
        second = self.client.get("/events/song/admin/submissions/", {**params, "page": 2})
        self.assertEqual(first.data["total"], len(included))
        self.assertEqual(len(first.data["results"]), 10)
        self.assertEqual({r["title"] for r in first.data["results"] + second.data["results"]}, included)
        export = self.client.get("/events/song/admin/export/submissions.xlsx", params)
        self.assertEqual(export.status_code, 200)
        sheet = load_workbook(io.BytesIO(export.content)).active
        self.assertEqual({row[4] for row in sheet.iter_rows(min_row=2, values_only=True)}, included)

    def test_review_change_tracks_both_directions_and_rejects_stale_request(self):
        lifecycle.apply_review(self.submission.pk, "reject", "第一次不通过", self.teacher)
        self.submission.refresh_from_db()
        version = self.submission.updated_at.isoformat()
        url = f"/events/song/admin/review/{self.submission.pk}/change/?season={self.season.pk}"
        payload = {"action": "approve", "version": version}
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.client.post(url, payload, format="json").status_code, 400)
        self.submission.refresh_from_db()
        data = {"action": "reject", "version": self.submission.updated_at.isoformat()}
        self.assertEqual(self.client.post(url, data, format="json").status_code, 400)
        response = self.client.post(url, {**data, "note": "再次驳回"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, SongSubmission.STATUS_REJECTED)
        self.assertEqual(self.submission.review_note, "再次驳回")
        resp = self.client.get("/events/song/admin/audit/")
        rows = resp.data["results"]
        self.assertEqual([row["decision"] for row in rows], [
            "通过 → 不通过", "不通过 → 通过", "不通过",
        ])
        self.assertIsNone(rows[-1]["review_change"]["action"])
        self.assertEqual(rows[-1]["song"]["student_name"], "小明")
        new_version = self.submission.updated_at.isoformat()
        self.assertEqual(self.client.post(
            url, {"action": "approve", "version": new_version}, format="json",
        ).status_code, 400)

    def test_review_change_requires_matching_season_and_permission(self):
        lifecycle.apply_review(self.submission.pk, "reject", "第一次不通过", self.teacher)
        self.submission.refresh_from_db()
        other = SongSeason.objects.create(
            name="其他学期", start_date=self.season.end_date + timedelta(days=1),
            end_date=self.season.end_date + timedelta(days=20),
        )
        url = f"/events/song/admin/review/{self.submission.pk}/change/"
        data = {"action": "approve", "version": self.submission.updated_at.isoformat()}
        self.assertEqual(self.client.post(f"{url}?season={other.pk}", data, format="json").status_code, 404)
        self.client.force_authenticate(user=self.student.user)
        self.assertEqual(self.client.post(url, data, format="json").status_code, 403)
        self.client.force_authenticate(user=self.teacher)
        self.season.status = SongSeason.STATUS_ARCHIVED
        self.season.save(update_fields=["status"])
        archived = self.client.post(f"{url}?season={self.season.pk}", data, format="json")
        self.assertEqual(archived.status_code, 400)
        self.assertFalse(self.season.audit_logs.filter(action="review_changed").exists())

    def test_reject_audit_detail_keeps_full_note(self):
        note = "不通过原因说明：" + "歌词不适合作跑操曲目。" * 25
        resp = self.client.post(
            f"/events/song/admin/review/{self.submission.pk}/",
            {"action": "reject", "note": note},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        log = SongAuditLog.objects.filter(action="reject").latest("id")
        self.assertEqual(log.detail["note"], note[:500])
        self.assertGreater(len(log.detail["note"]), 200)

    def test_audit_actor_uses_account_real_name_not_western_user_fields(self):
        """回归：User.get_full_name() 按「名 姓」拼中文名会颠倒，审计改读账户实名。"""
        from accounts.models import AccountIdentity

        self.teacher.first_name = "煜"
        self.teacher.last_name = "阙"
        self.teacher.save(update_fields=["first_name", "last_name"])
        AccountIdentity.objects.filter(user=self.teacher).update(real_name="阙煜")
        SongAuditLog.objects.create(
            season=self.season, actor=self.teacher, action="approve",
            target_type="submission", target_id=self.submission.pk,
        )
        resp = self.client.get("/events/song/admin/audit/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["results"][0]["actor"], "阙煜")

    def test_audit_actor_falls_back_to_username_without_real_name(self):
        from accounts.models import AccountIdentity

        AccountIdentity.objects.filter(user=self.teacher).update(real_name="")
        SongAuditLog.objects.create(
            season=self.season, actor=self.teacher, action="approve",
            target_type="submission", target_id=self.submission.pk,
        )
        resp = self.client.get("/events/song/admin/audit/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["results"][0]["actor"], self.teacher.username)

    def test_export_reviewer_uses_account_real_name(self):
        from openpyxl import load_workbook

        self.submission.reviewed_by = self.teacher
        self.submission.reviewed_at = timezone.now()
        self.submission.save(update_fields=["reviewed_by", "reviewed_at"])
        resp = self.client.get("/events/song/admin/export/submissions.xlsx")
        self.assertEqual(resp.status_code, 200)
        sheet = load_workbook(io.BytesIO(resp.content)).active
        self.assertEqual(sheet.cell(row=2, column=12).value, "李老师")

    def test_export_submissions_xlsx_blocks_formula_injection(self):
        self.submission.title = "=1+1"
        self.submission.save(update_fields=["title"])
        resp = self.client.get("/events/song/admin/export/submissions.xlsx")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("spreadsheetml", resp["Content-Type"])
        from openpyxl import load_workbook

        workbook = load_workbook(io.BytesIO(resp.content))
        sheet = workbook.active
        titles = [row[4] for row in sheet.iter_rows(min_row=2, values_only=True)]
        self.assertIn("'=1+1", titles)

    def test_export_submissions_uses_local_time(self):
        """投稿导出时间按北京时间输出，与界面一致（不是 UTC）。"""
        self.submission.created_at = datetime(2026, 12, 15, 14, 30, tzinfo=dt_timezone.utc)
        self.submission.reviewed_at = datetime(2026, 12, 15, 14, 31, tzinfo=dt_timezone.utc)
        self.submission.played_at = datetime(2026, 12, 15, 14, 32, tzinfo=dt_timezone.utc)
        self.submission.save(update_fields=["created_at", "reviewed_at", "played_at"])
        resp = self.client.get("/events/song/admin/export/submissions.xlsx")
        self.assertEqual(resp.status_code, 200)
        from openpyxl import load_workbook

        workbook = load_workbook(io.BytesIO(resp.content))
        row = next(workbook.active.iter_rows(min_row=2, values_only=True))
        self.assertEqual(row[0], "2026-12-15 22:30")
        self.assertEqual(row[12], "2026-12-15 22:31")
        self.assertEqual(row[13], "2026-12-15 22:32")

    def test_submissions_expose_can_undo_review(self):
        """投稿检索返回可撤销审核标记；已排期 / 另有活跃投稿时不可撤销。"""
        self.submission.status = SongSubmission.STATUS_APPROVED
        self.submission.save(update_fields=["status"])
        resp = self.client.get("/events/song/admin/submissions/")
        row = next(item for item in resp.data["results"] if item["id"] == self.submission.pk)
        self.assertTrue(row["can_undo_review"])

        from . import queue

        queue.refill(self.season)
        resp = self.client.get("/events/song/admin/submissions/")
        row = next(item for item in resp.data["results"] if item["id"] == self.submission.pk)
        self.assertFalse(row["can_undo_review"])

    def test_rejected_submission_can_undo_with_new_pending(self):
        self.submission.status = SongSubmission.STATUS_REJECTED
        self.submission.save(update_fields=["status"])
        second = self.make_submission(
            self.student, title="七里香", artist="周杰伦",
            status=SongSubmission.STATUS_MANUAL_PENDING,
        )
        resp = self.client.get("/events/song/admin/submissions/")
        first_row = next(item for item in resp.data["results"] if item["id"] == self.submission.pk)
        second_row = next(item for item in resp.data["results"] if item["id"] == second.pk)
        self.assertTrue(first_row["can_undo_review"])
        self.assertFalse(second_row["can_undo_review"])

    def test_export_schedule_xlsx(self):
        draw.ensure_week(self.season, self.today)
        resp = self.client.get("/events/song/admin/export/schedule.xlsx")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("spreadsheetml", resp["Content-Type"])


class SongAdminSiteTests(SongFixture):
    """Django 后台只剩只读一览 + 删除整学期；删除必须走二次确认。"""

    def setUp(self):
        super().setUp()
        self.client = Client()
        self.root = User.objects.create_superuser("root", "root@example.test", "p")
        self.client.force_login(self.root)

    def test_season_changelist_is_read_only(self):
        resp = self.client.get("/admin/events/songseason/")
        self.assertEqual(resp.status_code, 200)
        # 没有「增加」入口。
        self.assertNotContains(resp, "songseason/add/")

    def test_delete_season_requires_confirmation_then_deletes(self):
        url = "/admin/events/songseason/"
        payload = {
            "action": "delete_season",
            "index": 0,
            "_selected_action": [str(self.season.pk)],
            "select_across": "0",
        }
        first = self.client.post(url, payload)
        self.assertEqual(first.status_code, 200)
        self.assertContains(first, "确认删除")
        self.assertTrue(SongSeason.objects.filter(pk=self.season.pk).exists())

        wrong = self.client.post(url, {**payload, "post": "yes", "confirm_name": "wrong"})
        self.assertEqual(wrong.status_code, 200)
        self.assertTrue(SongSeason.objects.filter(pk=self.season.pk).exists())

        second = self.client.post(
            url, {**payload, "post": "yes", "confirm_name": self.season.name},
        )
        self.assertEqual(second.status_code, 302)
        self.assertFalse(SongSeason.objects.filter(pk=self.season.pk).exists())


class DefaultRuleTests(SongFixture):
    def test_ensure_rule_seeds_official_lists(self):
        season = SongSeason.objects.create(
            name="默认名单学期", start_date=self.today, end_date=self.today + timedelta(days=30),
            status=SongSeason.STATUS_DRAFT,
        )
        rule = services.ensure_rule(season)
        self.assertEqual(len(rule.banned_ip_keywords), 39)
        self.assertEqual(len(rule.banned_artists), 9)
        self.assertEqual(len(rule.banned_song_keys), 118)
        self.assertIn("我的英雄学院", rule.banned_ip_keywords)
        self.assertIn("张哲瀚", rule.banned_artists)
        self.assertIn("超强XX歌", rule.banned_song_keys)
        self.assertNotIn("败类（网络歌手）", rule.banned_song_keys)
        self.assertNotIn("败类（宋威）", rule.banned_song_keys)
        self.assertNotIn("网络歌手", rule.banned_artists)
        self.assertNotIn("沈阳 mm", rule.banned_artists)

    def test_missing_rule_falls_back_to_defaults(self):
        from .models import SongStudent, SongSubmission
        student = self.make_student("默认", self.grades[0], self.grades[0].classes.first())
        sub = self.make_submission(student)
        self.rule.delete()
        rule = ai._rule_for(sub)
        self.assertEqual(len(rule.banned_ip_keywords), 39)
        self.assertEqual(len(rule.banned_song_keys), 118)


class RuleMatchingTests(SongFixture):
    def test_song_title_only_after_generic_label_removed(self):
        self.rule.banned_song_keys = ["飞向别人的床"]
        hit, reasons = ai.hard_rule_hit(self.rule, title="飞向别人的床", artist="任何人")
        self.assertTrue(hit)
        self.assertIn("官方网络音乐黑名单", reasons[0])

    def test_multi_artist_song_matches_any_member(self):
        self.rule.banned_song_keys = ["拉屎歌（小峰峰/二饼）"]
        hit, _ = ai.hard_rule_hit(self.rule, title="拉屎歌", artist="二饼")
        self.assertTrue(hit)
        hit, _ = ai.hard_rule_hit(self.rule, title="拉屎歌", artist="路人")
        self.assertFalse(hit)

    def test_banned_artist_alias_matches_both_names(self):
        self.rule.banned_artists = ["李昊石/HOUSE"]
        self.assertTrue(ai.hard_rule_hit(self.rule, title="X", artist="李昊石")[0])
        self.assertTrue(ai.hard_rule_hit(self.rule, title="X", artist="HOUSE")[0])
        self.assertFalse(ai.hard_rule_hit(self.rule, title="X", artist="Glasshouse")[0])

    def test_ip_longest_first_reason(self):
        self.rule.banned_ip_keywords = ["黑礁", "黑礁第二季"]
        hit, reasons = ai.hard_rule_hit(self.rule, title="黑礁第二季主题曲", artist="X")
        self.assertTrue(hit)
        self.assertIn("黑礁第二季", reasons[0])

    def test_generic_artist_label_is_title_only(self):
        self.rule.banned_song_keys = ["败类（网络歌手）"]
        self.assertTrue(ai.hard_rule_hit(self.rule, title="败类", artist="张三")[0])


class AISafetyTests(SongFixture):
    class Cfg:
        base_url = "https://example.test/v1"
        api_key = "sk-test"
        model = "demo"
        extra_headers = {}
        timeout_seconds = 20
        temperature = 0
        prompt_prefix = ""

    def test_model_hard_rule_hit_is_not_trusted(self):
        verdict = {
            "decision": "pass", "hard_rule_hit": True, "ip_blacklist_hit": False,
            "language": "华语", "morality_risk": "none", "run_suitability": "suitable",
            "confidence": 0.1, "reasons": [],
        }
        reject, _ = ai.should_reject(verdict, self.rule)
        self.assertFalse(reject)

    def test_unsuitable_run_does_not_auto_reject(self):
        verdict = {
            "decision": "pass", "hard_rule_hit": False, "ip_blacklist_hit": False,
            "language": "华语", "morality_risk": "none",
            "run_suitability": "unsuitable", "confidence": 0.95, "reasons": ["慢歌"],
        }
        self.assertFalse(ai.should_reject(verdict, self.rule)[0])

    def test_ip_hit_needs_confidence_or_name_intersection(self):
        self.rule.banned_ip_keywords = ["进击的巨人"]
        verdict = {
            "decision": "reject", "hard_rule_hit": False, "ip_blacklist_hit": True,
            "ip_names": [], "language": "华语", "morality_risk": "none",
            "run_suitability": "suitable", "confidence": 0.5, "reasons": [],
        }
        self.assertFalse(ai.should_reject(verdict, self.rule)[0])
        verdict["ip_names"] = ["进击的巨人"]
        self.assertTrue(ai.should_reject(verdict, self.rule)[0])

    def test_chat_http_error_is_actionable_and_not_retryable(self):
        with mock.patch(
            "common.ai_openai.open_provider_request",
            side_effect=urllib.error.HTTPError("https://x", 401, "Unauthorized", {}, None),
        ):
            with self.assertRaises(ai_openai.AIClientError) as ctx:
                ai_openai.chat(self.Cfg, [{"role": "user", "content": "hi"}])
        self.assertIn("鉴权失败", str(ctx.exception))
        self.assertFalse(ctx.exception.retryable)

    def test_chat_server_error_is_retryable(self):
        with mock.patch(
            "common.ai_openai.open_provider_request",
            side_effect=urllib.error.HTTPError("https://x", 503, "Unavailable", {}, None),
        ):
            with self.assertRaises(ai_openai.AIClientError) as ctx:
                ai_openai.chat(self.Cfg, [{"role": "user", "content": "hi"}])
        self.assertTrue(ctx.exception.retryable)

    def test_list_models_filters_non_chat(self):
        body = {
            "data": [
                {"id": "chat-1", "type": "chat"},
                {"id": "embed-1", "type": "embedding"},
                {"id": "image-1", "type": "image"},
                {"id": "text-embedding-3-small"},
            ]
        }
        reader = mock.MagicMock()
        reader.read.return_value = json.dumps(body).encode()
        response = mock.MagicMock()
        response.__enter__.return_value = reader
        with mock.patch("common.ai_openai.open_provider_request", return_value=response):
            models = ai_openai.list_models(self.Cfg)
        self.assertEqual(models, ["chat-1"])

    def test_opencode_header_helpers(self):
        merged = ai_openai.with_opencode_headers({"X-Custom": "1"})
        self.assertEqual(merged["X-Custom"], "1")
        self.assertIn("x-opencode-session", merged)
        self.assertEqual(ai_openai.missing_opencode_headers(merged), [])
        self.assertIn("x-opencode-session", ai_openai.missing_opencode_headers({}))

    def test_sweep_stuck_moves_legacy_submission_to_manual(self):
        student = self.make_student("卡住", self.grades[0], self.grades[0].classes.first())
        sub = self.make_submission(student, status=SongSubmission.STATUS_AI_PENDING)
        SongSubmission.objects.filter(pk=sub.pk).update(
            created_at=timezone.now() - timedelta(minutes=30),
        )
        moved = ai.sweep_stuck(self.season)
        self.assertEqual(moved, [sub.pk])
        sub.refresh_from_db()
        self.assertEqual(sub.status, SongSubmission.STATUS_MANUAL_PENDING)
        self.assertIn("超时", sub.ai_comment)

    def test_sweep_stuck_uses_enqueue_time_for_retries(self):
        student = self.make_student("卡住", self.grades[0], self.grades[0].classes.first())
        sub = self.make_submission(student, status=SongSubmission.STATUS_AI_PENDING)
        now = timezone.now()
        SongSubmission.objects.filter(pk=sub.pk).update(
            created_at=now - timedelta(hours=1),
            ai_queued_at=now - timedelta(minutes=9),
        )
        with mock.patch.object(ai.timezone, "now", return_value=now):
            self.assertEqual(ai.sweep_stuck(self.season), [])
        with mock.patch.object(ai.timezone, "now", return_value=now + timedelta(minutes=2)):
            self.assertEqual(ai.sweep_stuck(self.season), [sub.pk])
        sub.refresh_from_db()
        self.assertEqual(sub.status, SongSubmission.STATUS_MANUAL_PENDING)
        self.assertIn("超时", sub.ai_comment)


class AIConfigConsoleTests(SongFixture):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)
        self.klass = self.grades[0].classes.first()
        self.student = self.make_student("小明", self.grades[0], self.klass)

    def test_ai_test_draft_keeps_saved_temperature(self):
        SongAIConfig.objects.create(
            base_url="https://saved.test/v1", model="saved", api_key="sk", enabled=True,
            temperature="1.5",
        )
        with mock.patch(
            "events.modules.songrequest.views.ai_openai.test_connection",
            return_value={"ok": True},
        ) as probe:
            resp = self.client.post(
                "/events/song/admin/ai/test/",
                {"base_url": "https://draft.test/v1", "model": "draft"},
                format="json",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertAlmostEqual(probe.call_args[0][0].temperature, 1.5)

    def test_ai_config_payload_warns_missing_opencode_header(self):
        SongAIConfig.objects.create(
            base_url="https://opencode.ai/zen/go/v1", model="m", api_key="sk", enabled=True,
            extra_headers={"User-Agent": "x"},
        )
        resp = self.client.get("/events/song/admin/ai/")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(any("OpenCode" in item for item in resp.data["warnings"]))

    def test_ai_retry_requires_ready_config(self):
        sub = self.make_submission(self.student, status=SongSubmission.STATUS_MANUAL_PENDING)
        resp = self.client.post(f"/events/song/admin/submissions/{sub.pk}/ai-retry/")
        self.assertEqual(resp.status_code, 400)

    def test_ai_retry_of_old_submission_survives_queue_refresh(self):
        SongAIConfig.objects.create(
            base_url="https://example.test/v1", model="m", api_key="sk", enabled=True,
        )
        sub = self.make_submission(self.student, status=SongSubmission.STATUS_MANUAL_PENDING)
        created_at = timezone.now() - timedelta(minutes=30)
        SongSubmission.objects.filter(pk=sub.pk).update(
            created_at=created_at,
            ai_comment="AI 初审暂不可用（network）", ai_checked_at=timezone.now(),
        )
        with mock.patch.object(ai._pool, "submit", return_value=True) as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                resp = self.client.post(f"/events/song/admin/submissions/{sub.pk}/ai-retry/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.client.get("/events/song/admin/review/").status_code, 200)
        sub.refresh_from_db()
        self.assertEqual(sub.created_at, created_at)
        self.assertIsNotNone(sub.ai_queued_at)
        enqueue.assert_called_once_with((sub.pk, sub.ai_queued_at))
        self.assertEqual(sub.status, SongSubmission.STATUS_AI_PENDING)
        self.assertEqual(sub.ai_comment, "")
        verdict = AgentResult(verdict={"decision": "pass", "reasons": ["新的 AI 审核意见"]}, trace=[])
        with mock.patch.object(ai, "call_agent", return_value=verdict) as call_agent:
            ai._worker((sub.pk, sub.ai_queued_at))
        self.assertEqual(call_agent.call_count, 1)
        sub.refresh_from_db()
        self.assertEqual(sub.status, SongSubmission.STATUS_MANUAL_PENDING)
        self.assertEqual(sub.ai_comment, "新的 AI 审核意见")

    def test_portal_reports_ai_ready(self):
        SongAIConfig.objects.create(
            base_url="https://example.test/v1", model="m", api_key="sk", enabled=True,
        )
        guest = APIClient()
        resp = guest.get("/events/song/portal/")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data["ai_ready"])
