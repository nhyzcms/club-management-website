"""跑操点歌 · 待播队列接口（新模型：水位 K + 年级轮转 + 原位补位）。

URL 挂在 ``/events/song/`` 下：

- 管理端：``admin/queue/``（查看）、``admin/queue/refill/``、``admin/queue/enqueue/``、
  ``admin/queue/<id>/redraw/``、``admin/queue/<id>/undo-redraw/``、
  ``admin/queue/export.xlsx``、``admin/queue/report/``
- 广播台：``broadcast/queue/``、``broadcast/queue/<id>/played/``、
  ``broadcast/queue/<id>/invalid/``、``broadcast/queue/<id>/undo/played/``、
  ``broadcast/queue/<id>/undo/invalid/``

旧的周排期接口（admin/week、broadcast/today …）保留不动，供历史归档与旧客户端
使用；前端已全部切到本模块。
"""
from __future__ import annotations

from datetime import datetime, time, timedelta

from django.utils import timezone
from openpyxl import Workbook
from rest_framework import status as http_status
from rest_framework.response import Response
from rest_framework.views import APIView

from . import lifecycle, queue, queue_report, services
from .models import (
    SongQueueExport,
    SongQueueItem,
    SongSeason,
    SongSubmission,
)
from .permissions import CanBroadcastSong, CanManageSong
from .timeutils import SONG_TZ, song_today
from .views import (
    _archived_guard,
    _season,
    _season_payload,
    _selected_season,
    _suspended_guard,
    _xlsx_response,
    _styled_sheet,
    _export_local_time,
)


# --------------------------------------------------------------------------- #
# 序列化
# --------------------------------------------------------------------------- #
def _item_payload(item: SongQueueItem, *, public: bool = False) -> dict:
    sub = item.submission
    data = {
        "id": item.pk,
        "position": item.position,
        "grade": item.grade.label,
        "class_name": item.klass.name if item.klass_id else "",
        "status": item.status,
        "status_label": item.get_status_display(),  # type: ignore[attr-defined]
        "note": item.note or "",
        "replaces": item.replaces_id,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "played_at": item.played_at.isoformat() if item.played_at else None,
        "decided_at": item.decided_at.isoformat() if item.decided_at else None,
        "song": None,
    }
    if sub is not None:
        data["song"] = {
            "id": sub.pk,
            "title": sub.title,
            "artist": sub.artist,
            "platform": sub.platform,
            "platform_label": sub.get_platform_display(),  # type: ignore[attr-defined]
            "url": sub.url,
        }
        if not public:
            data["song"]["student_name"] = services.student_real_name(sub.student)
    if not public:
        data["can_undo_redraw"] = bool(
            item.status == SongQueueItem.STATUS_QUEUED
            and item.replaces_id
            and item.replaces is not None
            and item.replaces.status == SongQueueItem.STATUS_REPLACED
        )
        data["can_undo_invalid"] = bool(
            item.status == SongQueueItem.STATUS_INVALID
            and item.replacements.filter(status=SongQueueItem.STATUS_QUEUED).exists()
        )
    return data


def _queue_state(season) -> dict:
    """管理端 / 广播台共用的队列快照。"""
    queued = list(
        queue.queued_items(season)
        .select_related("grade", "klass", "submission__student__user", "replaces")
    )
    recent = list(
        SongQueueItem.objects.filter(season=season)
        .exclude(status=SongQueueItem.STATUS_QUEUED)
        .select_related("grade", "klass", "submission__student__user", "replaces")
        .order_by("-decided_at", "-id")[:30]
    )
    last_export = (
        SongQueueExport.objects.filter(season=season).order_by("-exported_at", "-id").first()
    )
    return {
        "season": _season_payload(season),
        "target_size": season.queue_target_size,
        "queued_count": len(queued),
        "queue": [_item_payload(item) for item in queued],
        "recent": [_item_payload(item) for item in recent],
        "export_changed": queue.export_changed(season),
        "last_export_at": last_export.exported_at.isoformat() if last_export else None,
        "last_queued_grade": (
            season.last_queued_grade.label if season.last_queued_grade_id else ""
        ),
        "pool_count": SongSubmission.objects.filter(
            season=season, status=SongSubmission.STATUS_APPROVED,
        ).count(),
    }


def _season_writable(season) -> bool:
    return season.status != SongSeason.STATUS_ARCHIVED


# --------------------------------------------------------------------------- #
# 管理端
# --------------------------------------------------------------------------- #
class AdminQueueView(APIView):
    permission_classes = [CanManageSong]

    def get(self, request):
        season, error = _selected_season(request)
        if error:
            return error
        if season is None:
            return Response({"season": None, "queue": [], "recent": []})
        if _season_writable(season):
            try:
                queue_report.maybe_run_weekly(season)  # 惰性每周任务 + 兜底补水
            except Exception:  # noqa: BLE001 —— 读接口不因后台任务失败
                queue.refill(season)
        season.refresh_from_db(fields=["last_queued_grade_id", "queue_target_size"])
        return Response(_queue_state(season))


class AdminQueueRefillView(APIView):
    """补满到水位 K。"""

    permission_classes = [CanManageSong]

    def post(self, request):
        season, error = _selected_season(request, required=True)
        if error:
            return error
        blocked = _archived_guard(season)
        if blocked:
            return blocked
        blocked = _suspended_guard(season)
        if blocked:
            return blocked
        added = queue.refill(season)
        lifecycle.audit(
            season, request.user, "queue_refill",
            target_type="season", target_id=season.pk, detail={"added": len(added)},
        )
        season.refresh_from_db(fields=["last_queued_grade_id"])
        return Response(_queue_state(season))


class AdminQueueEnqueueView(APIView):
    """手动补充抽取：队尾再追加一首（不受水位限制）。"""

    permission_classes = [CanManageSong]

    def post(self, request):
        season, error = _selected_season(request, required=True)
        if error:
            return error
        blocked = _archived_guard(season)
        if blocked:
            return blocked
        blocked = _suspended_guard(season)
        if blocked:
            return blocked
        item = queue.enqueue_one(season)
        if item is None:
            return Response({"detail": "没有可入队的候选歌曲。"}, status=400)
        lifecycle.audit(
            season, request.user, "queue_enqueue",
            target_type="queue", target_id=item.pk, detail={"submission": item.submission_id},
        )
        season.refresh_from_db(fields=["last_queued_grade_id"])
        return Response(_queue_state(season))


class AdminQueueRedrawView(APIView):
    permission_classes = [CanManageSong]

    def post(self, request, item_id: int):
        item = SongQueueItem.objects.filter(pk=item_id).select_related("season").first()
        if item is None:
            return Response({"detail": "队列条目不存在"}, status=404)
        blocked = _archived_guard(item.season)
        if blocked:
            return blocked
        try:
            queue.redraw(item_id, request.user)
        except lifecycle.SongStateError as exc:
            return Response({"detail": str(exc)}, status=400)
        item.season.refresh_from_db(fields=["last_queued_grade_id"])
        return Response(_queue_state(item.season))


class AdminQueueRedrawUndoView(APIView):
    permission_classes = [CanManageSong]

    def post(self, request, item_id: int):
        item = SongQueueItem.objects.filter(pk=item_id).select_related("season").first()
        if item is None:
            return Response({"detail": "队列条目不存在"}, status=404)
        blocked = _archived_guard(item.season)
        if blocked:
            return blocked
        try:
            queue.undo_redraw(item_id, request.user)
        except lifecycle.SongStateError as exc:
            return Response({"detail": str(exc)}, status=400)
        item.season.refresh_from_db(fields=["last_queued_grade_id"])
        return Response(_queue_state(item.season))


class AdminQueueExportView(APIView):
    """导出待播歌单（xlsx）并记录快照（之后只比较「未播前缀」是否变化）。"""

    permission_classes = [CanManageSong]

    def get(self, request):
        season, error = _selected_season(request, required=True)
        if error:
            return error
        if _season_writable(season):
            queue.refill(season)
        items = list(
            queue.queued_items(season)
            .select_related("grade", "klass", "submission__student__user")
        )
        columns = ["顺序", "年级", "班级", "歌曲", "演唱者", "平台", "链接", "学生"]
        data = []
        for item in items:
            sub = item.submission
            data.append([
                item.position,
                item.grade.label,
                item.klass.name if item.klass_id else "",
                sub.title if sub else "",
                sub.artist if sub else "",
                sub.get_platform_display() if sub else "",  # type: ignore[attr-defined]
                sub.url if sub else "",
                services.student_real_name(sub.student) if sub else "",
            ])
        workbook = Workbook()
        _styled_sheet(workbook, "待播歌单", columns, data)
        meta = workbook.create_sheet("说明")
        meta.append(["项目", "值"])
        meta.append(["学期", season.name])
        meta.append(["导出时间", _export_local_time(timezone.now())])
        meta.append(["水位", season.queue_target_size])
        meta.append(["行数", len(data)])
        meta.append(["说明", "管理员按此清单准备离线音频；清单若变化会提示重新导出。"])
        snapshot = queue.export_snapshot(season, actor=request.user)
        lifecycle.audit(
            season, request.user, "export_queue",
            target_type="season", target_id=season.pk,
            detail={"count": len(data), "snapshot": snapshot.pk},
        )
        stamp = timezone.localtime(timezone.now(), SONG_TZ).strftime("%Y%m%d-%H%M")
        return _xlsx_response(workbook, f"song-queue-{stamp}.xlsx")


class AdminQueueReportView(APIView):
    """周报（队列模型）：一周 = ISO 周，名单 = 该周已播放条目。"""

    permission_classes = [CanManageSong]

    def get(self, request):
        season, error = _selected_season(request)
        if error:
            return error
        if season is None:
            return Response({"season": None, "report": None, "weeks": []})
        if _season_writable(season):
            try:
                queue_report.maybe_run_weekly(season)
            except Exception:  # noqa: BLE001 —— 周报补发失败不拦读取
                pass
        iso_year = request.query_params.get("iso_year")
        iso_week = request.query_params.get("iso_week")
        if iso_year and iso_week:
            try:
                report = queue_report.report_for(season, int(iso_year), int(iso_week))
            except (TypeError, ValueError):
                return Response({"detail": "周次参数不正确"}, status=400)
        else:
            report = queue_report.latest_report(season)
        return Response({
            "season": _season_payload(season),
            "report": report,
            "weeks": queue_report.weeks_overview(season),
        })


# --------------------------------------------------------------------------- #
# 广播台
# --------------------------------------------------------------------------- #
def _played_today(season, today):
    start = timezone.make_aware(datetime.combine(today, time.min), SONG_TZ)
    end = start + timedelta(days=1)
    return list(
        SongQueueItem.objects.filter(
            season=season, status=SongQueueItem.STATUS_PLAYED,
            played_at__gte=start, played_at__lt=end,
        )
        .select_related("grade", "klass", "submission__student__user", "replaces")
        .order_by("-played_at", "-id")
    )


class BroadcastQueueView(APIView):
    permission_classes = [CanBroadcastSong]

    def get(self, request):
        season = _season()
        if season is None:
            return Response({"season": None, "queue": [], "played_today": [], "recent_invalid": []})
        if _season_writable(season):
            try:
                queue_report.maybe_run_weekly(season)
            except Exception:  # noqa: BLE001
                queue.refill(season)
        today = song_today()
        played_today = _played_today(season, today)
        last_played = (
            SongQueueItem.objects.filter(season=season, status=SongQueueItem.STATUS_PLAYED)
            .order_by("-played_at", "-id").first()
        )
        invalid_items = list(
            SongQueueItem.objects.filter(
                season=season, status=SongQueueItem.STATUS_INVALID,
            )
            .select_related("grade", "klass", "submission__student__user", "replaces")
            .order_by("-decided_at", "-id")[:10]
        )
        state = _queue_state(season)
        return Response({
            "season": state["season"],
            "date": today.isoformat(),
            "running": season.is_running_on(today),
            "queue": state["queue"],
            "played_today": [
                _item_payload(item) | {"can_undo_played": bool(last_played and last_played.pk == item.pk)}
                for item in played_today
            ],
            "recent_invalid": [_item_payload(item) for item in invalid_items],
            "export_changed": state["export_changed"],
        })


class BroadcastQueueActionView(APIView):
    permission_classes = [CanBroadcastSong]

    def post(self, request, item_id: int, action: str):
        item = SongQueueItem.objects.filter(pk=item_id).select_related("season").first()
        if item is None:
            return Response({"detail": "队列条目不存在"}, status=404)
        blocked = _archived_guard(item.season)
        if blocked:
            return blocked
        active = _season()
        if active is None or item.season_id != active.pk:
            return Response(
                {"detail": "只能操作当前进行中的学期"},
                status=http_status.HTTP_400_BAD_REQUEST,
            )
        note = (request.data or {}).get("note", "") if isinstance(request.data, dict) else ""
        try:
            if action == "played":
                queue.mark_played(item_id, request.user)
            elif action == "invalid":
                queue.mark_invalid(item_id, request.user, note or "")
            else:
                return Response({"detail": "未知操作"}, status=400)
        except lifecycle.SongStateError as exc:
            return Response({"detail": str(exc)}, status=400)
        item.season.refresh_from_db(fields=["last_queued_grade_id"])
        return Response(_queue_state(item.season))


class BroadcastQueueUndoView(APIView):
    permission_classes = [CanBroadcastSong]

    def post(self, request, item_id: int, action: str):
        item = SongQueueItem.objects.filter(pk=item_id).select_related("season").first()
        if item is None:
            return Response({"detail": "队列条目不存在"}, status=404)
        blocked = _archived_guard(item.season)
        if blocked:
            return blocked
        try:
            if action == "played":
                queue.undo_played(item_id, request.user)
            elif action == "invalid":
                queue.undo_invalid(item_id, request.user)
            else:
                return Response({"detail": "未知的撤销动作"}, status=400)
        except lifecycle.SongStateError as exc:
            return Response({"detail": str(exc)}, status=400)
        item.season.refresh_from_db(fields=["last_queued_grade_id"])
        return Response(_queue_state(item.season))
