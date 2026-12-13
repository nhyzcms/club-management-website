"""点歌日期口径：北京时间 00:00–08:00 必须仍算当天。"""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase

from .timeutils import song_today


class SongTodayTests(SimpleTestCase):
    def test_beijing_morning_keeps_same_calendar_day(self):
        value = datetime(2026, 12, 14, 7, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        self.assertEqual(song_today(value), date(2026, 12, 14))

    def test_beijing_late_night_keeps_same_calendar_day(self):
        value = datetime(2026, 12, 14, 23, 59, tzinfo=ZoneInfo("Asia/Shanghai"))
        self.assertEqual(song_today(value), date(2026, 12, 14))
