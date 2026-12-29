"""跑操点歌周报：按上海时区 ISO 周结算，由 songrequest_weekly 调度。"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

from django.db import transaction
from django.utils import timezone

from messaging.services import notify_perm

from . import services
from .models import SongQueueExport, SongQueueItem, SongSeason, SongWeekReport
from .timeutils import SONG_TZ, song_today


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
    record = SongWeekReport.objects.filter(
        season=season, iso_year=iso_year, iso_week=iso_week,
    ).first()
    if record is not None and record.snapshot:
        return record.snapshot | {
            "reported_at": record.sent_at.isoformat() if record.sent_at else None,
            "corrections": record.corrections,
        }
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
        "rejected": decided.filter(status=SongQueueItem.STATUS_REJECTED).count(),
    }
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
        "corrections": record.corrections if record else [],
    }


def _notify(season, report: dict) -> None:
    week = report["week"]
    counts = report["counts"]
    notify_perm(
        "songrequest",
        "week_report",
        "events.manage_songrequest",
        payload={
            "type": "song_week_report",
            "season_id": season.pk,
            "week": week["label"],
            "title": f"{week['label']} 周报：已播放 {counts['played']} 首",
            "url": "/song/manage",
            "group": f"songweek:{season.pk}:{week['label']}",
            "counts": counts,
        },
    )


def finalize_week(season, iso_year: int, iso_week: int, *, today=None) -> dict | None:
    """将站内通知、外发投递记录和周报标记一起提交。"""
    _monday, sunday = iso_bounds(iso_year, iso_week)
    if sunday >= (today or song_today()):
        return None
    with transaction.atomic():
        season = SongSeason.objects.select_for_update(no_key=True).get(pk=season.pk)
        record, _ = SongWeekReport.objects.get_or_create(
            season=season, iso_year=iso_year, iso_week=iso_week,
        )
        if record.sent_at is not None:
            return None
        report = build_report(season, iso_year, iso_week)
        if report["counts"]["played"]:
            _notify(season, report)
        record.snapshot = report
        record.sent_at = timezone.now()
        record.save(update_fields=["snapshot", "sent_at"])
    return report | {"reported_at": record.sent_at.isoformat()}


def record_playback_undo(item, played_at, *, now):
    if played_at is None:
        return
    year, week, _day = timezone.localtime(played_at, SONG_TZ).date().isocalendar()
    record = SongWeekReport.objects.select_for_update().filter(
        season_id=item.season_id, iso_year=year, iso_week=week, sent_at__isnull=False,
    ).first()
    if record is not None:
        record.corrections = [
            *record.corrections,
            {"item_id": item.pk, "title": item.submission.title, "at": now.isoformat()},
        ]
        record.save(update_fields=["corrections"])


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
        report = finalize_week(season, year, week, today=today)
        if report is not None:
            sent.append(report)
    return sent


def weekly_snapshot(season, *, now=None) -> SongQueueExport | None:
    """每个上海时间 ISO 周生成一份自动快照，与周报结算独立。"""
    from . import queue

    local = timezone.localtime(now or timezone.now(), SONG_TZ)
    monday = local.date() - timedelta(days=local.weekday())
    start = timezone.make_aware(datetime.combine(monday, time.min), SONG_TZ)
    with transaction.atomic():
        season = SongSeason.objects.select_for_update(no_key=True).get(pk=season.pk)
        if season.status != SongSeason.STATUS_ACTIVE:
            return None
        if SongQueueExport.objects.filter(
            season=season, kind=SongQueueExport.Kind.AUTOMATIC,
            exported_at__gte=start, exported_at__lt=start + timedelta(days=7),
        ).exists():
            return None
        return queue.export_snapshot(season)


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
