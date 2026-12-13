"""跑操点歌的学校本地日期口径。

Django 全局 ``TIME_ZONE`` 是 UTC；跑操按北京时间安排，若直接用
``timezone.localdate()``，北京时间 00:00–08:00 会被算成前一天（周一早上会被
算成周日），导致首屏/广播台看不到当天排期。这里把点歌活动使用的“今天”
统一收口到 Asia/Shanghai，避免影响全站其它模块。
"""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.utils import timezone

SONG_TZ = ZoneInfo("Asia/Shanghai")


def song_today(now: datetime | None = None) -> date:
    """返回点歌活动口径的“今天”（北京时间）。"""
    if now is None:
        return timezone.localdate(timezone=SONG_TZ)
    return timezone.localdate(now, timezone=SONG_TZ)


def song_now() -> datetime:
    """当前时间（带时区）；需要展示/比较本地日期时配合 ``song_today``。"""
    return timezone.now()
