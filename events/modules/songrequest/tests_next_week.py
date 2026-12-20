"""点歌逻辑修复 批 2 · 提前生成下周排期 + 次周准备歌单导出。"""
from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import TransactionTestCase
from rest_framework.test import APIClient

from . import draw, lifecycle
from .models import SongClass, SongDraw, SongGrade, SongNextWeekExport, SongSeason, SongWeek
from .tests import SongFixture
from .timeutils import song_today


class NextWeekBase(SongFixture):
    def setUp(self):
        super().setUp()
        # 只跑周一到周五（默认就是 1-5）
        self.season.run_weekdays = [1, 2, 3, 4, 5]
        self.season.save(update_fields=["run_weekdays"])
        self.monday = self.today - timedelta(days=self.today.isoweekday() - 1)
        self.saturday = self.monday + timedelta(days=5)
        self.next_monday, _ = draw.next_week_bounds(self.today)

    def add_songs(self, count: int):
        made = []
        for grade in self.grades[:count]:
            klass = grade.classes.order_by("sort").first()
            student = self.make_student(f"学{grade.pk}", grade, klass)
            made.append(self.make_submission(student, title=f"歌{grade.pk}", artist="人"))
        return made


class NextWeekGenerateTests(NextWeekBase):
    def test_blocked_while_week_still_running(self):
        with self.assertRaises(lifecycle.SongStateError):
            draw.generate_next_week(self.season, today=self.monday + timedelta(days=2))

    def test_generate_fills_next_week_run_days(self):
        self.add_songs(5)
        result = draw.generate_next_week(self.season, today=self.saturday)
        self.assertEqual(result["count"], 5)
        iso = self.next_monday.isocalendar()
        week = SongWeek.objects.get(
            season=self.season, iso_year=int(iso[0]), iso_week=int(iso[1]),
        )
        rows = SongDraw.objects.filter(week=week, scheduled_date__isnull=False)
        self.assertEqual(rows.count(), 5)
        dates = sorted(rows.values_list("scheduled_date", flat=True))
        self.assertEqual(dates, [self.next_monday + timedelta(days=i) for i in range(5)])

    def test_generated_days_are_stable_for_ensure_day(self):
        self.add_songs(2)
        draw.generate_next_week(self.season, today=self.saturday)
        rows = draw.ensure_day(self.season, self.next_monday)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].scheduled_date, self.next_monday)

    def test_unplayed_current_week_song_carries_into_next_week(self):
        self.add_songs(1)
        rows = draw.ensure_day(self.season, self.monday)
        self.assertEqual(len(rows), 1)
        carried = rows[0]
        draw.generate_next_week(self.season, today=self.saturday)
        carried.refresh_from_db()
        self.assertEqual(carried.scheduled_date, self.next_monday)
        self.assertEqual(carried.status, SongDraw.STATUS_SCHEDULED)
        self.assertEqual(carried.deferred_from, self.monday)


class NextWeekExportViewTests(NextWeekBase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)

    def test_export_without_generation_is_rejected(self):
        with mock.patch("events.modules.songrequest.views.song_today", return_value=self.saturday):
            resp = self.client.get(
                f"/events/song/admin/export/next-week.xlsx?season={self.season.pk}",
            )
        self.assertEqual(resp.status_code, 400)

    def test_export_ok_and_change_detection(self):
        self.add_songs(3)
        draw.generate_next_week(self.season, today=self.saturday)
        with mock.patch("events.modules.songrequest.views.song_today", return_value=self.saturday):
            resp = self.client.get(
                f"/events/song/admin/export/next-week.xlsx?season={self.season.pk}",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("spreadsheet", resp["Content-Type"])
        record = SongNextWeekExport.objects.get(season=self.season)
        self.assertEqual(len(record.fingerprint), 40)
        self.assertFalse(draw.next_week_export_changed(self.season, today=self.saturday))

        # 改一首歌 → 指纹变化 → 提示重新导出
        row = SongDraw.objects.filter(
            week__iso_year=record.iso_year, week__iso_week=record.iso_week,
        ).exclude(submission=None).first()
        row.status = SongDraw.STATUS_VACANT
        row.save(update_fields=["status"])
        self.assertTrue(draw.next_week_export_changed(self.season, today=self.saturday))

    def test_generate_endpoint(self):
        self.add_songs(2)
        with mock.patch("events.modules.songrequest.draw.song_today", return_value=self.saturday):
            resp = self.client.post(
                f"/events/song/admin/next-week/generate/?season={self.season.pk}",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["count"], 2)


class NextWeekGenerateTransactionTests(TransactionTestCase):
    """回归：线上 PostgreSQL 下事务外 ``select_for_update`` 直接 500。

    普通 TestCase 整条用例被事务包住，SQLite 又不支持 FOR UPDATE，所以这个坑
    只有在 autocommit 下才暴露。这里用 TransactionTestCase 让连接处于 autocommit，
    断言顺延调用确实发生在事务内。
    """

    def test_defer_stale_draws_runs_inside_transaction(self):
        today = song_today()
        season = SongSeason.objects.create(
            name="2026-2027 第一学期",
            start_date=today - timedelta(days=30),
            end_date=today + timedelta(days=120),
            run_weekdays=[1, 2, 3, 4, 5],
            status=SongSeason.STATUS_ACTIVE,
        )
        grade = SongGrade.objects.create(season=season, key="g1", label="高一", sort=1)
        SongClass.objects.create(grade=grade, name="1班", sort=1)
        saturday = today - timedelta(days=today.isoweekday() - 1) + timedelta(days=5)
        self.assertTrue(connection.get_autocommit())
        seen = {}
        real = draw.defer_stale_draws

        def spy(season_arg, day_arg):
            seen["in_atomic_block"] = connection.in_atomic_block
            return real(season_arg, day_arg)

        with mock.patch.object(draw, "defer_stale_draws", side_effect=spy):
            draw.generate_next_week(season, today=saturday)
        self.assertTrue(
            seen.get("in_atomic_block"),
            "defer_stale_draws 必须在事务内执行（select_for_update 需要）",
        )
