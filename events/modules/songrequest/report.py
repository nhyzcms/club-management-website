"""跑操点歌 · 周报（一周结束后的「入选名单」）。

口径：
- 一周 = ISO 周（周一 ~ 周日）；本周结束、进入下一 ISO 周后才算「已结束」；
- 名单 = 该周全部抽取记录（每个年级一个名额），带班级 / 学生 / 歌曲 / 链接 /
  状态；已播放、顺延、失效、空缺都如实列出，管理员据此人工下载与归档；
- 每个周只发一次：``SongWeek.report_sent_at`` 是幂等标记；
- 发送渠道走 ``messaging`` 权限投递（``events.manage_songrequest`` 持有者），
  与站内其他通知同一套订阅 / 静默规则。

触发点（三条都幂等，互为兜底）：
1. 学生首屏 / 管理页惰性触发（``finalize_finished_weeks``）；
2. 管理命令 ``songrequest_week_report``（可挂 cron）；
3. 管理员打开周报接口时。
"""
from __future__ import annotations

import logging

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from messaging.services import notify_perm

from . import lifecycle, services
from .models import SongDraw, SongWeek
from .timeutils import song_today


logger = logging.getLogger(__name__)


def week_label(iso_year: int, iso_week: int) -> str:
    return f"{iso_year}-W{iso_week:02d}"


def _iso_bounds(iso_year: int, iso_week: int) -> tuple[str, str]:
    """返回 (周一, 周日) 的 ISO 日期字符串（纯展示用，不参与判定）。"""
    from datetime import date, timedelta

    monday = date.fromisocalendar(iso_year, iso_week, 1)
    return monday.isoformat(), (monday + timedelta(days=6)).isoformat()


def build_report(week: SongWeek) -> dict:
    """组装某个周计划的入选名单（只读，不发通知）。"""
    draws = (
        SongDraw.objects.filter(week=week)
        .select_related("grade", "klass", "submission__student", "week")
        .order_by("slot_index", "id")
    )
    rows = []
    counts = {
        "slots": 0, "selected": 0, "played": 0, "scheduled": 0,
        "deferred": 0, "invalid": 0, "vacant": 0,
    }
    for draw in draws:
        counts["slots"] += 1
        submission = draw.submission
        if submission is not None:
            counts["selected"] += 1
        if draw.status == SongDraw.STATUS_PLAYED:
            counts["played"] += 1
        elif draw.status == SongDraw.STATUS_INVALID:
            counts["invalid"] += 1
        elif draw.status == SongDraw.STATUS_VACANT:
            counts["vacant"] += 1
        elif draw.status == SongDraw.STATUS_DEFERRED:
            counts["deferred"] += 1
        else:
            counts["scheduled"] += 1
        rows.append({
            "draw_id": draw.pk,
            "slot_index": draw.slot_index,
            "grade": draw.grade.label,
            "class_name": draw.klass.name if draw.klass_id else "",
            "student_name": services.student_real_name(submission.student) if submission is not None else "",
            "title": submission.title if submission is not None else "",
            "artist": submission.artist if submission is not None else "",
            "platform": submission.platform if submission is not None else "",
            "platform_label": submission.get_platform_display() if submission is not None else "",  # type: ignore[attr-defined]
            "url": submission.url if submission is not None else "",
            "status": draw.status,
            "status_label": draw.get_status_display(),  # type: ignore[attr-defined]
            "scheduled_date": draw.scheduled_date.isoformat() if draw.scheduled_date else None,
            "deferred_from": draw.deferred_from.isoformat() if draw.deferred_from else None,
            "note": lifecycle.visible_draw_note(draw),
        })
    start, end = _iso_bounds(week.iso_year, week.iso_week)
    return {
        "week": {
            "iso_year": week.iso_year,
            "iso_week": week.iso_week,
            "label": week_label(week.iso_year, week.iso_week),
            "start_date": start,
            "end_date": end,
        },
        "rows": rows,
        "counts": counts,
        "reported_at": week.report_sent_at.isoformat() if week.report_sent_at else None,
    }


def _notify(report: dict) -> None:
    """把名单推给持管理权限的人；失败只记日志（名单仍可在管理页查）。"""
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
                "title": f"{week['label']} 入选名单：{counts['selected']} 首",
                "url": "/song/manage",
                "group": f"songweek:{week['label']}",
                "counts": counts,
            },
        )
    except Exception:  # noqa: BLE001 —— 通知失败不影响周报落标记 / 管理页读取
        logger.exception("songrequest week report notify failed: %s", week["label"])


def finalize_week(week: SongWeek) -> dict | None:
    """给一个已结束的周发一次名单；已发过返回 None。"""
    with transaction.atomic():
        locked = SongWeek.objects.select_for_update().filter(pk=week.pk).first()
        if locked is None or locked.report_sent_at is not None:
            return None
        report = build_report(locked)
        locked.report_sent_at = timezone.now()
        locked.save(update_fields=["report_sent_at"])
    # 只有「真的抽到歌」才发通知；整周空缺只落已发标记，避免每周「0 首」噪音。
    if report["counts"]["selected"]:
        _notify(report)
    report["reported_at"] = locked.report_sent_at.isoformat()
    return report


def finalize_finished_weeks(season, *, today=None) -> list[dict]:
    """把所有「已结束但还没发」的周补发一遍；返回本次发出的报告列表。"""
    if season is None:
        return []
    today = today or song_today()
    iso = today.isocalendar()
    weeks = (
        SongWeek.objects.filter(season=season, report_sent_at__isnull=True)
        .filter(Q(iso_year__lt=iso[0]) | Q(iso_year=iso[0], iso_week__lt=iso[1]))
        .order_by("iso_year", "iso_week")
    )
    sent = []
    for week in weeks:
        report = finalize_week(week)
        if report is not None:
            sent.append(report)
    return sent


def latest_report(season) -> dict | None:
    """最近一个已发送的周报（管理页默认展示）。"""
    if season is None:
        return None
    week = (
        SongWeek.objects.filter(season=season, report_sent_at__isnull=False)
        .order_by("-iso_year", "-iso_week")
        .first()
    )
    return build_report(week) if week is not None else None


def report_for(season, iso_year: int, iso_week: int) -> dict | None:
    week = SongWeek.objects.filter(
        season=season, iso_year=iso_year, iso_week=iso_week,
    ).first()
    return build_report(week) if week is not None else None
