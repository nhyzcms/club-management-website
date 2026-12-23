"""跑操点歌 · 排期正确性与停跑补偿的定向测试。"""
from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.utils import timezone
from rest_framework.test import APIClient

from messaging.models import Notification

from . import draw, lifecycle, report
from .models import SongDayStop, SongDraw, SongSubmission, SongWeek
from .tests import SongFixture


class WeekPlanTests(SongFixture):
    def test_slot_order_follows_grade_rotation(self):
        week = draw.ensure_week(self.season, self.today)
        iso_week = self.today.isocalendar()[1]
        shift = (iso_week - 1) % len(self.grades)
        expected = [grade.pk for grade in self.grades[shift:] + self.grades[:shift]]
        self.assertEqual(week.grade_order, expected)
        self.assertEqual(
            list(week.draws.order_by("slot_index").values_list("grade_id", flat=True)),
            expected,
        )

    def test_missing_draw_is_recreated(self):
        week = draw.ensure_week(self.season, self.today)
        grade = self.grades[0]
        SongDraw.objects.filter(week=week, grade=grade).delete()
        again = draw.ensure_week(self.season, self.today)
        self.assertTrue(SongDraw.objects.filter(week=again, grade=grade).exists())

    def test_pending_slot_is_synced_to_rotation(self):
        week = draw.ensure_week(self.season, self.today)
        first = week.draws.order_by("slot_index").first()
        first.slot_index = 99
        first.save(update_fields=["slot_index"])
        again = draw.ensure_week(self.season, self.today)
        first.refresh_from_db()
        self.assertNotEqual(first.slot_index, 99)
        self.assertEqual(
            list(again.draws.order_by("slot_index").values_list("grade_id", flat=True)),
            again.grade_order,
        )


class DayStopTests(SongFixture):
    def setUp(self):
        super().setUp()
        week = draw.ensure_week(self.season, self.today)
        first_pk = week.grade_order[0]
        self.grade = next(grade for grade in self.grades if grade.pk == first_pk)
        self.klass = self.grade.classes.order_by("sort").first()
        self.student = self.make_student("甲", self.grade, self.klass)
        self.sub = self.make_submission(self.student, title="A", artist="A")
        self.rows = draw.ensure_day(self.season, self.today)
        self.row = next(row for row in self.rows if row.grade_id == self.grade.pk)

    def test_stop_blocks_same_day(self):
        self.assertEqual(lifecycle.stop_day(self.season, self.today, self.teacher), 1)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, SongDraw.STATUS_DEFERRED)
        self.assertIsNone(self.row.scheduled_date)
        self.assertTrue(SongDayStop.objects.filter(season=self.season, date=self.today).exists())
        # 同一天反复访问页面也不能把歌排回来。
        self.assertEqual(draw.ensure_day(self.season, self.today), [])
        # 下一个跑操日照常顺延。
        rows = draw.ensure_day(self.season, self.today + timedelta(days=1))
        again = next(item for item in rows if item.grade_id == self.grade.pk)
        self.assertEqual(again.status, SongDraw.STATUS_SCHEDULED)
        self.assertEqual(again.submission_id, self.sub.pk)

    def test_resume_restores_today(self):
        lifecycle.stop_day(self.season, self.today, self.teacher)
        self.assertEqual(lifecycle.resume_day(self.season, self.today, self.teacher), 1)
        self.assertFalse(SongDayStop.objects.filter(season=self.season, date=self.today).exists())
        rows = draw.ensure_day(self.season, self.today)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].scheduled_date, self.today)

    def test_stop_is_idempotent(self):
        self.assertEqual(lifecycle.stop_day(self.season, self.today, self.teacher), 1)
        self.assertEqual(lifecycle.stop_day(self.season, self.today, self.teacher), 0)
        self.assertEqual(
            SongDayStop.objects.filter(season=self.season, date=self.today).count(), 1,
        )

    def test_broadcast_today_reports_stopped(self):
        lifecycle.stop_day(self.season, self.today, self.teacher)
        client = APIClient()
        client.force_authenticate(user=self.broadcaster)
        resp = client.get("/events/song/broadcast/today/")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data["stopped"])
        self.assertEqual(resp.data["draws"], [])

    def test_broadcast_resume_endpoint(self):
        lifecycle.stop_day(self.season, self.today, self.teacher)
        client = APIClient()
        client.force_authenticate(user=self.broadcaster)
        resp = client.post("/events/song/broadcast/resume/")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data["stopped"])
        self.assertFalse(SongDayStop.objects.filter(season=self.season, date=self.today).exists())
        resp = client.get("/events/song/broadcast/today/")
        self.assertFalse(resp.data["stopped"])
        self.assertEqual(len(resp.data["draws"]), 1)


class BroadcastNextDayTests(SongFixture):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(user=self.broadcaster)

    def test_next_day_reports_tomorrow_without_persisted_draws(self):
        resp = self.client.get("/events/song/broadcast/today/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.data["next_day"],
            {"date": (self.today + timedelta(days=1)).isoformat(), "draws": []},
        )

    def test_next_day_includes_persisted_schedule(self):
        tomorrow = self.today + timedelta(days=1)
        grade = self.grades[0]
        klass = grade.classes.order_by("sort").first()
        student = self.make_student("乙", grade, klass)
        self.make_submission(student, title="下一首", artist="歌手")
        rows = draw.ensure_day(self.season, tomorrow)
        self.assertEqual(len(rows), 1)
        resp = self.client.get("/events/song/broadcast/today/")
        self.assertEqual(resp.status_code, 200)
        payload = resp.data["next_day"]
        self.assertEqual(payload["date"], tomorrow.isoformat())
        self.assertEqual(len(payload["draws"]), 1)
        self.assertEqual(payload["draws"][0]["song"]["title"], "下一首")
        self.assertEqual(payload["draws"][0]["scheduled_date"], tomorrow.isoformat())

    def test_next_day_skips_non_running_weekday(self):
        self.season.run_weekdays = [self.today.isoweekday()]
        self.season.save(update_fields=["run_weekdays"])
        resp = self.client.get("/events/song/broadcast/today/")
        self.assertEqual(
            resp.data["next_day"]["date"], (self.today + timedelta(days=7)).isoformat(),
        )

    def test_next_day_skips_stopped_day(self):
        self.season.run_weekdays = [self.today.isoweekday()]
        self.season.save(update_fields=["run_weekdays"])
        stopped = self.today + timedelta(days=7)
        SongDayStop.objects.create(season=self.season, date=stopped)
        resp = self.client.get("/events/song/broadcast/today/")
        self.assertEqual(
            resp.data["next_day"]["date"], (self.today + timedelta(days=14)).isoformat(),
        )

    def test_no_next_day_after_season_ends(self):
        self.season.end_date = self.today
        self.season.save(update_fields=["end_date"])
        resp = self.client.get("/events/song/broadcast/today/")
        self.assertIsNone(resp.data["next_day"])


class AdminWeekGuardTests(SongFixture):
    def test_no_new_week_after_end_date(self):
        draw.ensure_week(self.season, self.today)
        before = SongWeek.objects.filter(season=self.season).count()
        self.season.end_date = self.today - timedelta(days=1)
        self.season.save(update_fields=["end_date"])
        client = APIClient()
        client.force_authenticate(user=self.teacher)
        resp = client.get("/events/song/admin/week/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(SongWeek.objects.filter(season=self.season).count(), before)


class WeekReportNoiseTests(SongFixture):
    def test_empty_week_is_marked_reported_without_notification(self):
        week = draw.ensure_week(self.season, self.today - timedelta(days=14))
        report.finalize_finished_weeks(self.season, today=self.today)
        week.refresh_from_db()
        self.assertIsNotNone(week.report_sent_at)
        self.assertEqual(
            Notification.objects.filter(
                recipient=self.teacher, category="songrequest", event="week_report",
            ).count(),
            0,
        )


class PlaylistGuardTests(SongFixture):
    def test_playlist_returns_empty_on_scheduler_error(self):
        with mock.patch(
            "events.modules.songrequest.queue.queued_items",
            side_effect=RuntimeError("boom"),
        ):
            resp = APIClient().get("/events/song/playlist/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, {"week": [], "today": [], "queue": []})


class DayGuardRegressionTests(SongFixture):
    def setUp(self):
        super().setUp()
        for grade in self.grades[1:]:
            grade.delete()
        self.grades = [self.grades[0]]
        self.grade = self.grades[0]
        self.klass = self.grade.classes.order_by("sort", "id").first()
        self.student = self.make_student("甲", self.grade, self.klass)
        self.sub = self.make_submission(self.student, title="A", artist="A")
        draw.ensure_week(self.season, self.today)
        self.row = draw.ensure_day(self.season, self.today)[0]

    def test_mark_played_rejects_deferred_without_today_slot(self):
        self.row.status = SongDraw.STATUS_DEFERRED
        self.row.scheduled_date = None
        self.row.save(update_fields=["status", "scheduled_date"])
        with self.assertRaises(lifecycle.SongStateError):
            lifecycle.mark_played(self.row.pk, self.teacher)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, SongSubmission.STATUS_SCHEDULED)

    def test_broadcast_action_blocked_for_archived_season(self):
        from django.utils import timezone as django_timezone
        from .models import SongSeason

        SongSeason.objects.filter(pk=self.season.pk).update(
            status=SongSeason.STATUS_ARCHIVED,
            updated_at=django_timezone.now(),
        )
        client = APIClient()
        client.force_authenticate(user=self.broadcaster)
        resp = client.post(
            f"/events/song/broadcast/draws/{self.row.pk}/",
            {"action": "played"},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, SongSubmission.STATUS_SCHEDULED)

    def test_get_my_submissions_is_not_submit_throttled(self):
        from django.core.cache import cache

        cache.clear()
        client = APIClient()
        client.force_authenticate(user=self.student.user)
        codes = [client.get("/events/song/submissions/").status_code for _ in range(31)]
        self.assertEqual(codes, [200] * 31)
