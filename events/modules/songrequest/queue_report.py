"""跑操点歌 · 周报（队列模型）。

口径：
- 一周 = ISO 周（周一 ~ 周日，Asia/Shanghai）；
- 名单 = 该周**已播放**（``played_at`` 落在本周）的队列条目：年级 / 班级 / 学生 /
  歌名 / 演唱者 / 平台 / 链接 / 播放时间；
- 另给出该周被决定（``decided_at`` 落在本周）的失效 / 撤回 / 替换数量；
- 每个学期每个 ISO 周只发一次：``SongWeekReport.sent_at`` 是幂等标记；
- 发送渠道走 ``messaging`` 权限投递（``events.manage_songrequest`` 持有者）。

触发点（都幂等，互为兜底）：
1. **惰性每周任务** ``maybe_run_weekly``：页面读取时检查「最近一次周日 23:00 之后
   还没跑过」→ 补跑一次（补水 → 冻结导出快照 → 补发周报）。不需要 cron / 计时器，
   进程重启或错过时间点都会在下次访问时自动补上；
2. 管理命令 ``songrequest_weekly``（手动跑 / 备用）；
3. 管理员打开周报接口时（``finalize_finished_weeks``）。
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta

from django.db import transaction
from django.utils import timezone

from messaging.services import notify_perm

from . import services
from .models import SongQueueExport, SongQueueItem, SongWeekReport
from .timeutils import SONG_TZ, song_today


logger = logging.getLogger(__name__)


def week_label(iso_year: int, iso_week: int) -> str:
    return f"{iso_year}-W{iso_week:02d}"


def iso_bounds(iso_year: int, iso_week: int) -> tuple[date, date]:
    monday = date.fromisocalendar(iso_year, iso_week, 1)
    return monday, monday + timedelta(days=6)


def _week_range(iso_year: int, iso_week: int) -> tuple[datetime, datetime]:
    """该 ISO 周在 Asia/Shanghai 的 [起, 止) 时刻。"""
    monday, _sunday = iso_bounds(iso_year, iso_week)
    start = timezone.make_aware(datetime.combine(monday, time.min), SONG_TZ)
    return start, start + timedelta(days=7)


def build_report(season, iso_year: int, iso_week: int) -> dict:
    """组装某个 ISO 周的周报（只读，不发通知）。"""
    start, end = _week_range(iso_year, iso_week)
    monday, sunday = iso_bounds(iso_year, iso_week)
    played = (
        SongQueueItem.objects.filter(
            season=season,
            status=SongQueueItem.STATUS_PLAYED,
            played_at__gte=start,
            played_at__lt=end,
        )
        .select_related("grade", "klass", "submission__student")
        .order_by("played_at", "position", "id")
    )
    rows = []
    for item in played:
        sub = item.submission
        rows.append({
            "item_id": item.pk,
            "position": item.position,
            "grade": item.grade.label,
            "class_name": item.klass.name if item.klass_id else "",
            "student_name": services.student_real_name(sub.student) if sub else "",
            "title": sub.title if sub else "",
            "artist": sub.artist if sub else "",
            "platform": sub.platform if sub else "",
            "platform_label": sub.get_platform_display() if sub else "",  # type: ignore[attr-defined]
            "url": sub.url if sub else "",
            "played_at": item.played_at.isoformat() if item.played_at else None,
        })
    decided = SongQueueItem.objects.filter(
        season=season, decided_at__gte=start, decided_at__lt=end,
    ).exclude(status=SongQueueItem.STATUS_QUEUED)
    counts = {
        "played": len(rows),
        "invalid": decided.filter(status=SongQueueItem.STATUS_INVALID).count(),
        "withdrawn": decided.filter(status=SongQueueItem.STATUS_WITHDRAWN).count(),
        "replaced": decided.filter(status=SongQueueItem.STATUS_REPLACED).count(),
    }
    record = SongWeekReport.objects.filter(
        season=season, iso_year=iso_year, iso_week=iso_week,
    ).first()
    return {
        "week": {
            "iso_year": iso_year,
            "iso_week": iso_week,
            "label": week_label(iso_year, iso_week),
            "start_date": monday.isoformat(),
            "end_date": sunday.isoformat(),
        },
        "rows": rows,
        "counts": counts,
        "reported_at": record.sent_at.isoformat() if record and record.sent_at else None,
    }


def _notify(report: dict) -> None:
    """把周报推给持管理权限的人；失败只记日志（名单仍可在管理页查）。"""
    week = report["week"]
    counts = report["counts"]
    try:
        notify_perm(
            "songrequest",
            "week_report",
            "events.manage_songrequest",
            payload={
                "type": "song_week_report",
                "week": week["label"],
                "title": f"{week['label']} 周报：已播放 {counts['played']} 首",
                "url": "/song/manage",
                "group": f"songweek:{week['label']}",
                "counts": counts,
            },
        )
    except Exception:  # noqa: BLE001 —— 通知失败不影响落标记 / 管理页读取
        logger.exception("songrequest week report notify failed: %s", week["label"])


def finalize_week(season, iso_year: int, iso_week: int) -> dict | None:
    """给一个已结束的周发一次周报；已发过返回 None。"""
    with transaction.atomic():
        record, _ = SongWeekReport.objects.get_or_create(
            season=season, iso_year=iso_year, iso_week=iso_week,
        )
        record = SongWeekReport.objects.select_for_update().get(pk=record.pk)
        if record.sent_at is not None:
            return None
        report = build_report(season, iso_year, iso_week)
        record.sent_at = timezone.now()
        record.save(update_fields=["sent_at"])
    if report["counts"]["played"]:
        _notify(report)
    report["reported_at"] = record.sent_at.isoformat()
    return report


def _played_weeks(season) -> list[tuple[int, int]]:
    """该学期有播放记录的 ISO 周（按时间升序）。"""
    weeks: set[tuple[int, int]] = set()
    played_times = SongQueueItem.objects.filter(
        season=season, status=SongQueueItem.STATUS_PLAYED, played_at__isnull=False,
    ).values_list("played_at", flat=True)
    for played_at in played_times:
        iso = timezone.localtime(played_at, SONG_TZ).date().isocalendar()
        weeks.add((int(iso[0]), int(iso[1])))
    return sorted(weeks)


def pending_finished_weeks(season, *, today=None) -> list[tuple[int, int]]:
    """已结束（严格早于本周）但还没发周报的 ISO 周列表。"""
    if season is None:
        return []
    today = today or song_today()
    current = today.isocalendar()
    current_key = (int(current[0]), int(current[1]))
    sent_keys = set(
        SongWeekReport.objects.filter(season=season, sent_at__isnull=False)
        .values_list("iso_year", "iso_week")
    )
    pending = []
    for year, week in _played_weeks(season):
        if (year, week) >= current_key:
            continue
        if (year, week) in sent_keys:
            continue
        pending.append((year, week))
    return pending


def finalize_finished_weeks(season, *, today=None) -> list[dict]:
    """把所有「已结束但还没发」的周补发一遍；返回本次发出的报告列表。"""
    if season is None:
        return []
    sent: list[dict] = []
    for year, week in pending_finished_weeks(season, today=today):
        report = finalize_week(season, year, week)
        if report is not None:
            sent.append(report)
    return sent


def last_sunday_23(now: datetime | None = None) -> datetime:
    """最近一次「周日 23:00（Asia/Shanghai）」的时刻（<= now）。"""
    now = now or timezone.now()
    local = timezone.localtime(now, SONG_TZ)
    days_since_sunday = (local.weekday() + 1) % 7  # 周一=1 … 周日=0
    sunday = local.date() - timedelta(days=days_since_sunday)
    due = timezone.make_aware(datetime.combine(sunday, time(23, 0)), SONG_TZ)
    if due > now:
        due -= timedelta(days=7)
    return due


def maybe_run_weekly(season, *, now: datetime | None = None) -> bool:
    """惰性每周任务：最近一次周日 23:00 之后还没跑过 → 跑一次。

    幂等：用「自动导出快照」（exported_by IS NULL 且 exported_at >= 最近周日 23:00）
    作为已跑标记；多 worker 同时跑也无害（补水 / 周报本身幂等，快照多一条取最新）。
    返回 True 表示本次真的跑了。
    """
    if season is None:
        return False
    due = last_sunday_23(now)
    if SongQueueExport.objects.filter(
        season=season, exported_by__isnull=True, exported_at__gte=due,
    ).exists():
        return False
    from . import queue as queue_mod

    queue_mod.refill(season)
    queue_mod.export_snapshot(season, actor=None)
    finalize_finished_weeks(season)
    return True


def latest_report(season) -> dict | None:
    """最近一个已发送的周报（管理页默认展示）。"""
    if season is None:
        return None
    record = (
        SongWeekReport.objects.filter(season=season, sent_at__isnull=False)
        .order_by("-iso_year", "-iso_week")
        .first()
    )
    if record is None:
        return None
    return build_report(season, record.iso_year, record.iso_week)


def report_for(season, iso_year: int, iso_week: int) -> dict | None:
    return build_report(season, iso_year, iso_week)


def weeks_overview(season) -> list[dict]:
    """可选周次列表（有播放记录的周 ∪ 已发送周报的周），新的在前。"""
    keys: set[tuple[int, int]] = set(_played_weeks(season))
    for year, week in SongWeekReport.objects.filter(season=season).values_list(
        "iso_year", "iso_week",
    ):
        keys.add((int(year), int(week)))
    reported = set(
        SongWeekReport.objects.filter(season=season, sent_at__isnull=False)
        .values_list("iso_year", "iso_week")
    )
    rows = []
    for year, week in sorted(keys, reverse=True)[:26]:
        rows.append({
            "iso_year": year,
            "iso_week": week,
            "label": week_label(year, week),
            "reported": (year, week) in reported,
        })
    return rows
