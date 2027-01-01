"""跑操点歌 · API 视图。

公开 / 学生端点只返回自己的数据；教师与广播端点由命名权限收口。所有写入口
先做状态检查，再调 ``lifecycle`` / ``services`` / ``draw``，视图本身不写状态。
"""
from __future__ import annotations

import io
import mimetypes
from datetime import timedelta
from urllib.parse import quote

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Count, Prefetch, Q
from django.db.models.functions import Substr
from django.http import FileResponse, HttpResponse
from django.utils import timezone
from django.utils.cache import patch_cache_control
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from rest_framework import status as http_status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from accounts.models import is_verified
from common import ai_openai, ai_search
from common.api_errors import PublicValueError
from common.http_cache import revalidate_anonymous_json, revalidate_json

from . import ai as ai_mod
from . import rereview_jobs
from . import announcements as announcement_mod
from . import snapshots
from .defaults import RULE_FIELDS, default_rule_values
from . import draw as draw_mod
from . import lifecycle, metadata as metadata_mod, report as report_mod, services
from . import inheritance as inheritance_mod
from .models import (
    SongAIConfig,
    SongAnnouncement,
    SongAnnouncementAck,
    SongAuditLog,
    SongClass,
    SongDayAttempt,
    SongDayStop,
    SongDraw,
    SongGrade,
    SongQueueItem,
    SongRule,
    SongSeason,
    SongStudent,
    SongSubmission,
    SongWeek,
)
from .links import LinkError, parse_song_url
from .permissions import CanBroadcastSong, CanManageSong, CanReviewSong
from .timeutils import SONG_TZ, song_today
from .rules import rule_summary
from .serializers import (
    AIConfigInput,
    AIConfigProbeInput,
    AnnouncementUploadInput,
    ConfigInput,
    MetadataPreviewInput,
    ProfileInput,
    RejectNoteInput,
    ReviewChangeInput,
    ReviewInput,
    StudentProfileInput,
    SeasonActionInput,
    SubmissionInput,
)


#: 参与点歌的身份：在校生 + 教师（其余身份即使认证通过也不开放）。
SONG_IDENTITIES = frozenset({"student", "teacher"})


class SongSubmitThrottle(SimpleRateThrottle):
    """投稿尝试按账号限流（配额之外的第二道，防刷无效请求）。"""

    scope = "song_submit"
    rate = "30/hour"

    def get_cache_key(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return None
        return self.cache_format % {"scope": self.scope, "ident": request.user.pk}


class SongMetadataThrottle(SimpleRateThrottle):
    """链接元数据预览按账号限流（每次预览都可能触达平台接口）。"""

    scope = "song_metadata"
    rate = "60/hour"

    def get_cache_key(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return None
        return self.cache_format % {"scope": self.scope, "ident": request.user.pk}


class SongAITestThrottle(SimpleRateThrottle):
    """AI 测试连接：一次请求 = 一次真实模型调用，按账号限流。"""

    scope = "song_ai_test"
    rate = "20/hour"

    def get_cache_key(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return None
        return self.cache_format % {"scope": self.scope, "ident": request.user.pk}


class SongAIModelsThrottle(SimpleRateThrottle):
    """AI 模型列表：反复拉取会打爆上游，按账号限流。"""

    scope = "song_ai_models"
    rate = "30/hour"

    def get_cache_key(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return None
        return self.cache_format % {"scope": self.scope, "ident": request.user.pk}


class SongAISearchTestThrottle(SimpleRateThrottle):
    """联网搜索测试：一次请求 = 一次真实搜索调用，按账号限流。"""

    scope = "song_ai_search_test"
    rate = "30/hour"

    def get_cache_key(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return None
        return self.cache_format % {"scope": self.scope, "ident": request.user.pk}


def _season():
    return SongSeason.objects.filter(status=SongSeason.STATUS_ACTIVE).first()


def _selected_season(request, *, required=False):
    """管理端学期选择：``?season=<id>``，缺省 = 进行中 / 最近一个学期。

    返回 ``(season, error_response)``；只负责取行，不判断可写性。
    """
    raw = request.query_params.get("season")
    if raw in (None, "", "0"):
        season = _season() or SongSeason.objects.order_by("-start_date", "-id").first()
    else:
        try:
            pk = int(raw)
        except (TypeError, ValueError):
            return None, Response({"detail": "学期参数不正确"}, status=400)
        season = SongSeason.objects.filter(pk=pk).first()
        if season is None:
            return None, Response({"detail": "学期不存在"}, status=404)
    if season is None and required:
        return None, Response({"detail": "还没有任何学期"}, status=400)
    return season, None


def _archived_guard(season) -> Response | None:
    """历史学期只读：归档后配置 / 审核 / 重抽都不许再改。"""
    if season is not None and season.status == SongSeason.STATUS_ARCHIVED:
        return Response(
            {"detail": "该学期已归档，只能查看，不能修改"},
            status=http_status.HTTP_400_BAD_REQUEST,
        )
    return None


def _suspended_guard(season) -> Response | None:
    """活动级中止：学生写入口一律关闭；管理端接口不受影响。"""
    if season is not None and season.suspended:
        return Response(
            {
                "detail": "点歌系统暂时中止服务，请等待系统恢复。",
                "suspended": True,
                "suspend_reason": season.suspend_reason,
            },
            status=http_status.HTTP_400_BAD_REQUEST,
        )
    return None


def _season_summary(season) -> dict:
    submissions = SongSubmission.objects.filter(season=season)
    classes = SongClass.objects.filter(grade__season=season, grade__active=True, active=True)
    return {
        **_season_payload(season),
        "is_active": season.status == SongSeason.STATUS_ACTIVE,
        "writable": season.status != SongSeason.STATUS_ARCHIVED,
        "counts": {
            "students": SongStudent.objects.filter(season=season).count(),
            "submissions": submissions.count(),
            "played": submissions.filter(status=SongSubmission.STATUS_PLAYED).count(),
            "classes": classes.count(),
            "covered_classes": classes.filter(
                draws__status=SongDraw.STATUS_PLAYED,
            ).distinct().count(),
        },
    }


_AI_HEADER_MASK = ai_openai.HEADER_MASK


class _AIDraft:
    """用请求里的草稿参数覆盖已保存配置（**不落库**）。

    管理端「测试连接 / 模型列表」必须在管理员还没点保存时就能验证当前填写
    的值，否则会出现「测试通过、保存后又报配置不完整」的老问题。这里只做
    只读合并，绝不回显 api_key。
    """

    def __init__(self, base, data: dict):
        def text(key: str, fallback: str) -> str:
            value = data.get(key)
            if value is None or value == "":
                value = fallback
            return str(value or "").strip()

        def number(key: str, cast, fallback, low, high):
            raw = data.get(key)
            if raw is None or raw == "":
                raw = fallback
            try:
                return max(low, min(high, cast(raw)))
            except (TypeError, ValueError):
                return fallback

        headers = data.get("extra_headers")
        if isinstance(headers, str):
            try:
                import json

                headers = json.loads(headers)
            except ValueError:
                headers = None
        if not isinstance(headers, dict):
            headers = getattr(base, "extra_headers", None) or {}

        self.enabled = True
        self.base_url = text("base_url", getattr(base, "base_url", ""))
        self.model = text("model", getattr(base, "model", ""))
        self.api_key = text("api_key", getattr(base, "api_key", ""))
        base_headers = getattr(base, "extra_headers", None) or {}
        self.extra_headers = {
            str(key).strip(): (
                str(value)
                if str(value) != _AI_HEADER_MASK
                else str(base_headers.get(str(key).strip(), ""))
            )
            for key, value in headers.items()
            if str(key).strip()
        }
        self.timeout_seconds = number(
            "timeout_seconds", int, int(getattr(base, "timeout_seconds", 20) or 20), 5, 120,
        )
        self.temperature = number(
            "temperature", float, float(getattr(base, "temperature", 0) or 0), 0.0, 2.0,
        )
        self.prompt_prefix = str(
            data.get("prompt_prefix")
            if data.get("prompt_prefix") is not None
            else getattr(base, "prompt_prefix", "") or ""
        )
        self.search_provider = str(
            data.get("search_provider")
            if data.get("search_provider") is not None
            else getattr(base, "search_provider", "") or ""
        ).strip().lower()
        self.search_api_key = str(
            data.get("search_api_key") or getattr(base, "search_api_key", "") or ""
        )
        self.search_base_url = str(
            data.get("search_base_url")
            if data.get("search_base_url") is not None
            else getattr(base, "search_base_url", "") or ""
        ).strip()
        self.search_max_results = number(
            "search_max_results", int, int(getattr(base, "search_max_results", 5) or 5), 1, 10,
        )
        self.agent_max_steps = number(
            "agent_max_steps", int, int(getattr(base, "agent_max_steps", 6) or 6), 2, 12,
        )

    @property
    def ready(self) -> bool:
        return bool(self.base_url and self.model)


def _ai_probe_config(request):
    """测试连接 / 模型列表的唯一取值入口：已保存配置 + 本次草稿参数。"""
    serializer = AIConfigProbeInput(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = {key: value for key, value in serializer.validated_data.items() if key != "dry_run"}
    base = SongAIConfig.load()
    if not data:
        return base, bool(serializer.validated_data.get("dry_run"))
    return _AIDraft(base, data), bool(serializer.validated_data.get("dry_run"))


def _ai_config_payload(cfg) -> dict:
    if cfg is None:
        return {
            "configured": False,
            "enabled": False,
            "ready": False,
            "base_url": "",
            "model": "",
            "extra_headers": {},
            "timeout_seconds": 20,
            "temperature": 0.0,
            "prompt_prefix": "",
            "api_key_set": False,
            "search_provider": "",
            "search_provider_label": "",
            "search_api_key_set": False,
            "search_base_url": "",
            "search_max_results": 5,
            "agent_max_steps": 6,
            "search_ready": False,
            "warnings": [],
            "can_undo": snapshots.has_snapshot(snapshots.SongConfigSnapshot.KIND_AI),
        }
    warnings = []
    if ai_openai.is_opencode_base(cfg.base_url):
        missing = ai_openai.missing_opencode_headers(cfg.extra_headers)
        if missing:
            warnings.append("OpenCode-GO 缺少请求头：" + "、".join(missing) + "（点「补全请求头」）")
    return {
        "configured": bool(cfg.base_url or cfg.model or cfg.api_key),
        "enabled": bool(cfg.enabled),
        "ready": cfg.ready,
        "base_url": cfg.base_url,
        "model": cfg.model,
        "extra_headers": ai_openai.mask_headers(cfg.extra_headers),
        "timeout_seconds": cfg.timeout_seconds,
        "temperature": float(cfg.temperature or 0),
        "prompt_prefix": cfg.prompt_prefix or "",
        "api_key_set": bool(cfg.api_key),
        "search_provider": ai_search.normalize_provider(cfg.search_provider),
        "search_provider_label": ai_search.SEARCH_PRESETS.get(
            ai_search.normalize_provider(cfg.search_provider), {},
        ).get("label", ""),
        "search_api_key_set": bool(cfg.search_api_key),
        "search_base_url": cfg.search_base_url or "",
        "search_max_results": int(cfg.search_max_results or 5),
        "agent_max_steps": int(cfg.agent_max_steps or 6),
        "search_ready": ai_search.is_ready(
            cfg.search_provider, cfg.search_api_key, cfg.search_base_url,
        ),
        "warnings": warnings,
        "can_undo": snapshots.has_snapshot(snapshots.SongConfigSnapshot.KIND_AI),
    }



def _season_payload(season) -> dict | None:
    if season is None:
        return None
    return {
        "id": season.pk,
        "name": season.name,
        "start_date": season.start_date.isoformat(),
        "end_date": season.end_date.isoformat(),
        "run_weekdays": season.run_weekdays,
        "status": season.status,
        "status_label": season.get_status_display(),  # type: ignore[attr-defined]
        "suspended": bool(season.suspended),
        "suspend_reason": season.suspend_reason or "",
    }


ANNOUNCEMENT_PREVIEW_CHARS = 1000


def _announcement_payload(announcement, *, acknowledged: bool = False, preview_only: bool = False) -> dict | None:
    if announcement is None:
        return None
    if acknowledged:
        text = ""
    elif preview_only:
        text = announcement.text_preview
    else:
        text = announcement.extracted_text
    return {
        "id": announcement.pk,
        "file_name": announcement.original_name,
        "text": text[:ANNOUNCEMENT_PREVIEW_CHARS] if preview_only else text,
        "has_more_text": preview_only and len(text) > ANNOUNCEMENT_PREVIEW_CHARS,
        "extract_note": announcement.extract_note,
        "extraction_pending": announcement.extraction_pending,
        "uploaded_at": announcement.uploaded_at.isoformat(),
        "file_url": f"/events/song/announcement/file/?season={announcement.season_id}",
        "acknowledged": bool(acknowledged),
    }


def _grades_payload(season, *, include_inactive: bool = False) -> list[dict]:
    """年级 / 班级选项。

    学生端（默认）只返回启用中的年级与班级；管理端带 ``include_inactive``
    返回全部，供「已停用」区恢复。
    """
    if season is None:
        return []
    grades = season.grades.order_by("sort", "id")
    classes = SongClass.objects.order_by("sort", "id")
    if not include_inactive:
        grades = grades.filter(active=True, classes__active=True).distinct()
        classes = classes.filter(active=True)
    rows = []
    for grade in grades.prefetch_related(Prefetch("classes", queryset=classes, to_attr="display_classes")):
        rows.append({
            "id": grade.pk,
            "key": grade.key,
            "label": grade.label,
            "sort": grade.sort,
            "round_no": grade.round_no,
            "active": grade.active,
            "classes": [
                {
                    "id": klass.pk,
                    "name": klass.name,
                    "sort": klass.sort,
                    "active": klass.active,
                }
                for klass in grade.display_classes
            ],
        })
    return rows


def _portal_grades(season, *, authenticated: bool) -> list[dict]:
    if season is None or authenticated:
        return _grades_payload(season)
    # 访客只展示选项。已登录学生和管理端始终看到最新配置。
    return cache.get_or_set(
        f"songrequest:public-grades:v1:{season.pk}",
        lambda: _grades_payload(season),
        timeout=15,
    )


def _submission_payload(sub: SongSubmission, *, teacher: bool = False) -> dict:
    data = {
        "id": sub.pk,
        "title": sub.title,
        "artist": sub.artist,
        "platform": sub.platform,
        "platform_label": sub.get_platform_display(),  # type: ignore[attr-defined]
        "url": sub.url,
        "status": sub.status,
        "status_label": sub.get_status_display(),  # type: ignore[attr-defined]
        "ai_comment": sub.ai_comment,
        "review_note": lifecycle.visible_review_note(sub),
        "created_at": sub.created_at.isoformat(),
        "updated_at": sub.updated_at.isoformat(),
        "played_at": sub.played_at.isoformat() if sub.played_at else None,
        # 平台元数据交叉验证结果（学生端只看布尔；教师端能看到快照详情）。
        "metadata_verified": (sub.meta_snapshot or {}).get("status") == "matched",
        "can_withdraw": sub.status in (
            SongSubmission.STATUS_AI_PENDING,
            SongSubmission.STATUS_MANUAL_PENDING,
            SongSubmission.STATUS_APPROVED,
            SongSubmission.STATUS_SCHEDULED,
        ),
        "can_appeal": (
            sub.status == SongSubmission.STATUS_AI_REJECTED and not sub.appeal_requested
        ),
    }
    if teacher:
        data["student"] = {
            "id": sub.student_id,
            "real_name": services.student_real_name(sub.student),
            "grade": sub.student.grade.label if sub.student.grade_id else "",
            "grade_key": sub.student.grade.key if sub.student.grade_id else "",
            "class_name": sub.student.klass.name if sub.student.klass_id else "",
        }
        data["ai_checked_at"] = sub.ai_checked_at.isoformat() if sub.ai_checked_at else None
        data["ai_verdict"] = sub.ai_verdict
        data["ai_confidence"] = sub.ai_confidence
        data["appeal_requested"] = sub.appeal_requested
        data["metadata"] = sub.meta_snapshot or {}
        data["ai_retryable"] = bool(
            sub.status == SongSubmission.STATUS_MANUAL_PENDING
            and sub.ai_checked_at
            and any(
                marker in (sub.ai_comment or "")
                for marker in ("AI 初审暂不可用", "AI 初审超时", "AI 初审异常", "未启用")
            )
        )
        data["can_undo_review"] = lifecycle.can_undo_review(sub)
        data["can_restore"] = sub.status == SongSubmission.STATUS_WITHDRAWN
    return data


def _draw_payload(draw: SongDraw, *, public: bool = False) -> dict:
    sub = draw.submission
    data = {
        "id": draw.pk,
        "week": {"iso_year": draw.week.iso_year, "iso_week": draw.week.iso_week},
        "slot_index": draw.slot_index,
        "grade": draw.grade.label,
        "class_name": draw.klass.name if draw.klass_id else "",
        "scheduled_date": draw.scheduled_date.isoformat() if draw.scheduled_date else None,
        "status": draw.status,
        "status_label": draw.get_status_display(),  # type: ignore[attr-defined]
        "deferred_from": draw.deferred_from.isoformat() if draw.deferred_from else None,
        "note": lifecycle.visible_draw_note(draw),
        "undo_action": (
            "" if draw.status == SongDraw.STATUS_PLAYED
            else (draw.undo_state or {}).get("action", "")
        ),
        "can_undo_played": draw.status == SongDraw.STATUS_PLAYED,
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
    return data


def _student_gate(request):
    """已登录 + 已认证 + 在校生 / 教师（超管放行，便于测试）。

    教师（2026-12 起）也参与点歌：进页面同样要登记任教年级 / 班级，
    投稿进对应班级名单，规则与在校生一致。
    """
    user = request.user
    if not is_verified(user) and not user.is_superuser:
        return Response(
            {"detail": "点歌需要先完成账号认证"},
            status=http_status.HTTP_403_FORBIDDEN,
        )
    identity = getattr(user, "identity_record", None)
    if not user.is_superuser and getattr(identity, "identity", "") not in SONG_IDENTITIES:
        return Response(
            {"detail": "点歌平台仅限已认证在校生 / 教师使用"},
            status=http_status.HTTP_403_FORBIDDEN,
        )
    return None


def _rule_payload(season) -> dict | None:
    if season is None:
        return None
    rule = SongRule.objects.filter(season=season).first()
    if rule is None:
        return {
            "blocked_languages": [], "blocked_language_labels": [],
            "blocked_language_other": "", "allow_instrumental": True,
            "banned_song_count": 0, "banned_ip_count": 0, "custom_prompt": "",
        }
    return rule_summary(rule)


def _queue_public_payload(item) -> dict:
    """队列条目的公开形态（学生页 / 公开歌单：不含学生姓名）。"""
    sub = item.submission
    data = {
        "id": item.pk,
        "position": item.position,
        "grade": item.grade.label,
        "class_name": item.klass.name if item.klass_id else "",
        "status": item.status,
        "status_label": item.get_status_display(),  # type: ignore[attr-defined]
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
    return data


class PortalView(APIView):
    """学生点歌台首屏：学期 / 我的档案 / 剩余次数 / 规则 / 歌单。"""

    permission_classes = [AllowAny]

    def get(self, request):
        season = _season()
        today = song_today()
        is_authenticated = bool(request.user and request.user.is_authenticated)
        is_admin = bool(
            is_authenticated
            and (
                request.user.is_superuser
                or request.user.has_perm("events.manage_songrequest")
                or request.user.has_perm("events.review_songrequest")
            )
        )
        can_broadcast = bool(
            is_authenticated
            and (
                request.user.is_superuser
                or request.user.has_perm("events.broadcast_songrequest")
                or request.user.has_perm("events.manage_songrequest")
            )
        )
        cfg = SongAIConfig.load()
        announcement = (
            SongAnnouncement.objects.filter(season=season).defer("extracted_text").annotate(
                text_preview=Substr("extracted_text", 1, ANNOUNCEMENT_PREVIEW_CHARS + 1),
            ).first()
            if season is not None else None
        )
        acknowledged = bool(
            announcement is not None
            and is_authenticated
            and SongAnnouncementAck.objects.filter(
                announcement=announcement, user=request.user,
            ).exists()
        )
        suspended = bool(season is not None and season.suspended)
        payload = {
            "authenticated": is_authenticated,
            "is_admin": is_admin,
            "can_broadcast": can_broadcast,
            "ai_ready": bool(cfg and cfg.ready),
            "user_id": request.user.pk if is_authenticated else None,
            "season": _season_payload(season),
            "suspended": suspended,
            "suspend_reason": (season.suspend_reason or "") if suspended else "",
            "announcement": _announcement_payload(announcement, acknowledged=acknowledged, preview_only=True),
            "grades": [] if suspended else _portal_grades(season, authenticated=is_authenticated),
            "rule": None if suspended else _rule_payload(season),
            "me": None,
            "queue": [],
            "week": [],
            "today": [],
        }
        if season is not None and not suspended:
            # 页面访问顺带把超时卡住的 AI 投稿转人工；10 分钟一次，避免每次 GET 都扫表。
            if not settings.DOMAIN_MAINTENANCE_SCHEDULED and season.status == SongSeason.STATUS_ACTIVE and cache.add(
                "songrequest:ai_sweep", 1, 600,
            ):
                try:
                    ai_mod.sweep_stuck(season)
                except Exception:  # noqa: BLE001 —— 兜底不影响首屏
                    pass
            try:
                if season.start_date <= today <= season.end_date:
                    from . import queue as queue_mod
                    if not settings.DOMAIN_MAINTENANCE_SCHEDULED and season.status == SongSeason.STATUS_ACTIVE:
                        queue_mod.refill(season)
                    payload["queue"] = [
                        _queue_public_payload(item)
                        for item in queue_mod.queued_items(season)
                        .select_related("grade", "klass", "submission__student")
                    ]
            except Exception:  # noqa: BLE001 —— 首屏不因抽取异常白屏
                pass
        if request.user and request.user.is_authenticated:
            payload["me"] = services.quotas(season, request.user) if season else None
            identity_record = getattr(request.user, "identity_record", None)
            payload["profile"] = {
                "nickname": getattr(getattr(request.user, "profile", None), "nickname", ""),
                "identity": getattr(identity_record, "identity", ""),
                "department": getattr(identity_record, "department", ""),
                # 姓名锁定用：点歌档案直接取这一份，前端只读展示。
                "real_name": services.account_real_name(request.user),
                "is_verified": is_verified(request.user),
            }
            payload["can_participate"] = bool(
                request.user.is_superuser
                or (
                    is_verified(request.user)
                    and getattr(identity_record, "identity", "") in SONG_IDENTITIES
                )
            )
        return revalidate_anonymous_json(request, Response(payload))


class ProfileView(APIView):
    """首次登记年级 / 班级（姓名锁定账户实名，登记即锁定）。"""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        blocked = _student_gate(request)
        if blocked:
            return blocked
        season = _season()
        if season is None:
            return Response({"detail": "当前没有进行中的点歌学期"}, status=400)
        blocked = _suspended_guard(season)
        if blocked:
            return blocked
        serializer = ProfileInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            student = services.set_profile(
                season, request.user,
                grade_key=serializer.validated_data["grade_key"],
                class_name=serializer.validated_data["class_name"],
            )
        except services.SubmissionError as exc:
            return Response(exc.payload(), status=400)
        return Response({
            "student": {
                "real_name": services.student_real_name(student),
                "grade": student.grade.label if student.grade_id else "",
                "class_name": student.klass.name if student.klass_id else "",
                "class_locked": student.class_locked_at is not None,
            },
            "me": services.quotas(season, request.user),
        })


class SubmissionListCreateView(APIView):
    """我的投稿列表 / 提交点歌。"""

    permission_classes = [IsAuthenticated]
    throttle_classes = [SongSubmitThrottle]

    def get_throttles(self):
        # 限流只针对投稿尝试；GET「我的投稿」会被前端每 30 秒轮询，不能被
        # 30/hour 误伤，否则活跃投稿 15 分钟后列表会被 429 清空。
        if self.request.method == "POST":
            return [throttle() for throttle in self.throttle_classes]
        return []

    def get(self, request):
        season = _season()
        if season is None:
            return Response({"results": []})
        rows = (
            SongSubmission.objects.filter(season=season, student__user=request.user)
            .select_related("student__grade", "student__klass")
            .order_by("-created_at", "-id")
        )
        return Response({"results": [_submission_payload(row) for row in rows]})

    def post(self, request):
        blocked = _student_gate(request)
        if blocked:
            return blocked
        season = _season()
        if season is None:
            return Response({"detail": "当前没有进行中的点歌学期"}, status=400)
        blocked = _suspended_guard(season)
        if blocked:
            return blocked
        serializer = SubmissionInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            submission = services.create_submission(
                season, request.user,
                title=serializer.validated_data["title"],
                artist=serializer.validated_data["artist"],
                platform=serializer.validated_data.get("platform") or None,
                url=serializer.validated_data["url"],
            )
        except services.MetadataMismatch as exc:
            # 交叉验证不通过：把平台元数据回传，前端可一键填回表单再提交。
            return Response(
                exc.payload(fetched=exc.fetched),
                status=http_status.HTTP_400_BAD_REQUEST,
            )
        except services.SubmissionError as exc:
            return Response(exc.payload(), status=400)
        return Response(
            {
                "submission": _submission_payload(submission),
                "me": services.quotas(season, request.user),
            },
            status=http_status.HTTP_201_CREATED,
        )


class SubmissionActionView(APIView):
    """撤回 / 申请人工复核。"""

    permission_classes = [IsAuthenticated]

    def post(self, request, pk: int, action: str):
        blocked = _student_gate(request)
        if blocked:
            return blocked
        season = _season()
        blocked = _suspended_guard(season)
        if blocked:
            return blocked
        submission = SongSubmission.objects.filter(pk=pk, student__user=request.user).first()
        if submission is None:
            return Response({"detail": "投稿不存在"}, status=404)
        try:
            if action == "withdraw":
                submission = lifecycle.withdraw_submission(submission, request.user)
            elif action == "appeal":
                submission = lifecycle.appeal_ai_rejection(submission, request.user)
            else:
                return Response({"detail": "未知操作"}, status=400)
        except lifecycle.SongStateError as exc:
            return Response(exc.payload(), status=400)
        return Response({"submission": _submission_payload(submission)})


class PlaylistView(APIView):
    """公开歌单（待播队列）：只显示年级 / 班级 / 歌名，不显示学生姓名。"""

    permission_classes = [AllowAny]

    def get(self, request):
        season = _season()
        if season is None:
            return Response({"week": [], "today": [], "queue": []})
        today = song_today()
        if not (season.start_date <= today <= season.end_date):
            return Response({"week": [], "today": [], "queue": []})
        try:
            from . import queue as queue_mod

            rows = [
                _queue_public_payload(item)
                for item in queue_mod.queued_items(season)
                .select_related("grade", "klass", "submission__student")
            ]
        except Exception:  # noqa: BLE001 —— 公开歌单不因抽取异常 500
            return Response({"week": [], "today": [], "queue": []})
        return Response({"week": [], "today": [], "queue": rows})


class MetadataPreviewView(APIView):
    """链接预览：识别平台并抓平台元数据（提交前展示，供交叉核对）。

    平台一律从链接识别，学生不用手选；酷狗等抓不到的链接返回
    ``metadata=None`` + ``reason``，前端降级为「按你填写的信息校验」。
    """

    permission_classes = [IsAuthenticated]
    throttle_classes = [SongMetadataThrottle]

    def post(self, request):
        blocked = _student_gate(request)
        if blocked:
            return blocked
        blocked = _suspended_guard(_season())
        if blocked:
            return blocked
        serializer = MetadataPreviewInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            parsed = parse_song_url(serializer.validated_data["url"])
        except LinkError as exc:
            return Response(exc.payload(), status=400)
        result = metadata_mod.fetch_metadata(parsed)
        meta = result.metadata
        return Response({
            "platform": parsed.platform,
            "platform_label": dict(SongSubmission.PLATFORM_CHOICES).get(
                parsed.platform, parsed.platform,
            ),
            "track_id": parsed.track_id,
            "url_key": parsed.url_key,
            "canonical_url": parsed.canonical_url,
            "metadata": (
                {
                    "title": meta.title,
                    "artist": meta.artist,
                    "album": meta.album,
                    "duration_ms": meta.duration_ms,
                }
                if meta is not None else None
            ),
            "reason": result.reason,
        })


class TrackIndexView(APIView):
    """已知曲目索引：给前端做提交前查重（只有元数据，不含学生信息）。

    口径与后端 ``services._duplicate_reason`` 一致：待播 / 审核中的活跃投稿 +
    近 30 天已播放。归一化与比较在前端完成，后端仍会兜底复核。
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        season = _season()
        if season is None:
            return Response({"results": []})
        cutoff = timezone.now() - timedelta(days=services.RECENT_PLAYED_DAYS)
        rows = (
            SongSubmission.objects.filter(season=season)
            .filter(
                Q(status__in=SongSubmission.ACTIVE_STATUSES)
                | Q(status=SongSubmission.STATUS_PLAYED, played_at__gte=cutoff)
            )
            .order_by("-created_at", "-id")
            .values("id", "title", "artist", "platform", "url_key", "status", "played_at")
        )
        results = [
            {**row, "played_at": row["played_at"].isoformat() if row["played_at"] else None}
            for row in rows
        ]
        return Response({"results": results})


# ---------------------------------------------------------------------------
# 教师端
# ---------------------------------------------------------------------------

def _rule_values(rule) -> dict:
    return {field: getattr(rule, field) for field in RULE_FIELDS}


def _previous_season(exclude_pk=None):
    """最近一个已有规则的学期；都没有规则时退回最近学期。"""
    seasons = SongSeason.objects.all()
    if exclude_pk:
        seasons = seasons.exclude(pk=exclude_pk)
    return (
        seasons.filter(rule__isnull=False).order_by("-start_date", "-id").first()
        or seasons.order_by("-start_date", "-id").first()
    )


class AdminConfigView(APIView):
    permission_classes = [CanManageSong]

    def _ai_summary(self) -> dict:
        ai = SongAIConfig.load()
        return {
            "configured": bool(ai and ai.base_url and ai.model),
            "enabled": bool(ai and ai.ready),
            "model": ai.model if ai else "",
        }

    def _payload(self, season) -> dict:
        rule = SongRule.objects.filter(season=season).first() if season else None
        announcement = (
            SongAnnouncement.objects.filter(season=season).first()
            if season else None
        )
        return {
            "season": _season_payload(season),
            "writable": bool(season and season.status != SongSeason.STATUS_ARCHIVED),
            "queue_target_size": season.queue_target_size if season else 8,
            "announcement": _announcement_payload(announcement),
            "grades": _grades_payload(season, include_inactive=True),
            "rule": _rule_values(rule) if rule else None,
            "inherited_from": None,
            "previous_structure": None,
            "can_undo": bool(season and snapshots.has_snapshot("season", season)),
            "ai": self._ai_summary(),
        }

    def _template_payload(self) -> dict:
        """新建学期模板：继承最近一个学期已保存的准入规则（可覆盖）。"""
        previous = _previous_season()
        previous_rule = SongRule.objects.filter(season=previous).first() if previous else None
        if previous_rule is not None:
            rule = _rule_values(previous_rule)
            inherited_from = {"id": previous.pk, "name": previous.name}
        else:
            rule = default_rule_values()
            inherited_from = None
        source = _season() or SongSeason.objects.order_by("-start_date", "-id").first()
        previous_structure = None
        if source is not None:
            previous_structure = {
                "season": {"id": source.pk, "name": source.name},
                "grades": [
                    {
                        "key": grade.key,
                        "label": grade.label,
                        "sort": grade.sort,
                        "classes": [
                            klass.name
                            for klass in grade.classes.order_by("sort", "id")
                        ],
                    }
                    for grade in source.grades.order_by("sort", "id")
                ],
            }
        return {
            "season": None,
            "writable": True,
            "announcement": None,
            "grades": [],
            "rule": rule,
            "inherited_from": inherited_from,
            "previous_structure": previous_structure,
            "ai": self._ai_summary(),
        }

    def get(self, request):
        if request.query_params.get("template") in ("1", "true", "yes"):
            return Response(self._template_payload())
        season, error = _selected_season(request)
        if error:
            return error
        return Response(self._payload(season))

    def _sync_grades(self, season, grades_data) -> tuple[int, int, set[int], set[int]]:
        """把提交的年级/班级同步为「启用」，未提交的置为停用。

        年级按 ``id`` 优先匹配，班级也按 ``id`` 优先匹配；这样改年级键或
        班级名时更新原行，不会把学生 / 历史投稿甩到已停用的旧行上。
        旧客户端不传 id 时仍按 key / name 匹配。
        """
        existing = list(season.grades.all())
        by_id = {grade.pk: grade for grade in existing}
        by_key = {grade.key: grade for grade in existing}
        seen_grade_ids: set[int] = set()
        deactivated_grade_ids: set[int] = set()
        deactivated_class_ids: set[int] = set()

        for index, data in enumerate(grades_data):
            grade = by_id.get(data.get("id")) if data.get("id") else None
            if grade is None:
                grade = by_key.get(data["key"])
            if grade is None:
                grade = SongGrade.objects.create(
                    season=season, key=data["key"], label=data["label"],
                    sort=data.get("sort", index), active=True,
                )
                by_id[grade.pk] = grade
                by_key[grade.key] = grade
            else:
                if grade.key != data["key"]:
                    if SongGrade.objects.filter(
                        season=season, key=data["key"],
                    ).exclude(pk=grade.pk).exists():
                        raise PublicValueError(f"年级键「{data['key']}」已被占用")
                    by_key.pop(grade.key, None)
                    grade.key = data["key"]
                    by_key[grade.key] = grade
                grade.label = data["label"]
                grade.sort = data.get("sort", index)
                grade.active = True
                grade.save(update_fields=["key", "label", "sort", "active"])

            seen_grade_ids.add(grade.pk)
            classes = list(grade.classes.all())
            by_class_id = {klass.pk: klass for klass in classes}
            by_class_name = {klass.name: klass for klass in classes}
            desired_ids: set[int] = set()

            for order, item in enumerate(data.get("classes", [])):
                name = item["name"]
                class_id = item.get("id")
                klass = by_class_id.get(class_id) if class_id else None
                if klass is None:
                    klass = by_class_name.get(name)
                if klass is None:
                    klass = SongClass.objects.create(
                        grade=grade, name=name, sort=order, active=True,
                    )
                    by_class_id[klass.pk] = klass
                    by_class_name[klass.name] = klass
                else:
                    old_name = klass.name
                    if old_name != name:
                        if SongClass.objects.filter(
                            grade=grade, name=name,
                        ).exclude(pk=klass.pk).exists():
                            raise PublicValueError(f"{grade.label} 的班级名称「{name}」已被占用")
                        by_class_name.pop(old_name, None)
                        klass.name = name
                        by_class_name[name] = klass
                    klass.sort = order
                    klass.active = True
                    klass.save(update_fields=["name", "sort", "active"])
                desired_ids.add(klass.pk)

            for klass in classes:
                if klass.pk not in desired_ids and klass.active:
                    klass.active = False
                    klass.save(update_fields=["active"])
                    deactivated_class_ids.add(klass.pk)

        for grade in existing:
            if grade.pk not in seen_grade_ids and grade.active:
                grade.active = False
                grade.save(update_fields=["active"])
                deactivated_grade_ids.add(grade.pk)

        return (
            len(deactivated_grade_ids),
            len(deactivated_class_ids),
            deactivated_grade_ids,
            deactivated_class_ids,
        )

    def put(self, request):
        serializer = ConfigInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        season_data = data["season"]

        season = None
        if season_data.get("id"):
            season = SongSeason.objects.filter(pk=season_data["id"]).first()
            if season is None:
                return Response({"detail": "学期不存在"}, status=404)
            blocked = _archived_guard(season)
            if blocked:
                return blocked

        # 更新已有学期时，未显式提交 status 就保持原状态，避免静默降级。
        target_status = season_data.get("status") or (
            season.status if season is not None else SongSeason.STATUS_DRAFT
        )
        is_new = season is None
        if target_status == SongSeason.STATUS_ACTIVE:
            if season is None:
                return Response(
                    {"detail": "请先保存为草稿并上传点歌公告，再启用新学期"},
                    status=http_status.HTTP_400_BAD_REQUEST,
                )
            if (
                season.status != SongSeason.STATUS_ACTIVE
                and not SongAnnouncement.objects.filter(season=season).exists()
            ):
                return Response(
                    {"detail": "请先上传点歌公告，再启用学期"},
                    status=http_status.HTTP_400_BAD_REQUEST,
                )

        with transaction.atomic():
            if not is_new:
                season = SongSeason.objects.select_for_update(no_key=True).get(pk=season.pk)
                snapshots.snapshot_season(season, request.user)
            # 唯一约束要求：先把别的 active 归档，再把目标设为 active。
            if target_status == SongSeason.STATUS_ACTIVE:
                SongSeason.objects.filter(status=SongSeason.STATUS_ACTIVE).exclude(
                    pk=season.pk if season else 0,
                ).update(
                    status=SongSeason.STATUS_ARCHIVED, suspended=False, suspend_reason="",
                    suspended_at=None, suspended_by=None,
                )

            if season is None:
                season = SongSeason.objects.create(
                    name=season_data["name"],
                    start_date=season_data["start_date"],
                    end_date=season_data["end_date"],
                    run_weekdays=season_data["run_weekdays"],
                    status=target_status,
                    queue_target_size=season_data.get("queue_target_size", 8),
                    created_by=request.user,
                )
            else:
                season.name = season_data["name"]
                season.start_date = season_data["start_date"]
                season.end_date = season_data["end_date"]
                season.run_weekdays = season_data["run_weekdays"]
                season.status = target_status
                if "queue_target_size" in season_data:
                    season.queue_target_size = season_data["queue_target_size"]
                if target_status != SongSeason.STATUS_ACTIVE:
                    season.suspended = False
                    season.suspend_reason = ""
                    season.suspended_at = None
                    season.suspended_by = None
                season.save(update_fields=[
                    "name", "start_date", "end_date", "run_weekdays", "status",
                    "queue_target_size",
                    "suspended", "suspend_reason", "suspended_at", "suspended_by",
                    "updated_at",
                ])

            try:
                (
                    deactivated_grades,
                    deactivated_classes,
                    deactivated_grade_ids,
                    deactivated_class_ids,
                ) = self._sync_grades(season, data["grades"])
            except PublicValueError as exc:
                transaction.set_rollback(True)
                return Response(exc.payload(), status=400)

            # 新队列模型：停用年级 / 班级后，队列里指向停用对象的条目也要换掉。
            from . import queue as queue_mod

            queue_mod.on_structure_changed(
                season, actor=request.user,
                deactivated_grade_ids=deactivated_grade_ids,
                deactivated_class_ids=deactivated_class_ids,
            )

            rule_data = data.get("rule") or {}
            if is_new:
                previous = _previous_season(exclude_pk=season.pk)
                previous_rule = SongRule.objects.filter(season=previous).first() if previous else None
                baseline = (
                    _rule_values(previous_rule) if previous_rule is not None
                    else default_rule_values()
                )
                rule = SongRule.objects.create(season=season, **baseline)
            else:
                rule = services.ensure_rule(season)
            for field in RULE_FIELDS:
                if field in rule_data:
                    setattr(rule, field, rule_data[field])
            rule.updated_by = request.user
            rule.save()

        lifecycle.audit(
            season, request.user, "season_config_update",
            target_type="season", target_id=season.pk,
            detail={
                "name": season.name,
                "status": season.status,
                "grades": len(data["grades"]),
                "deactivated_grades": deactivated_grades,
                "deactivated_classes": deactivated_classes,
                "reassigned_draws": 0,
                "run_weekdays": season.run_weekdays,
            },
        )
        return Response(self._payload(season))

class AdminAnnouncementUploadView(APIView):
    """上传 / 替换学期公告；启用学期前必须有一份。"""

    permission_classes = [CanManageSong]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        serializer = AnnouncementUploadInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        season = SongSeason.objects.filter(pk=serializer.validated_data["season"]).first()
        if season is None:
            return Response({"detail": "学期不存在"}, status=404)
        blocked = _archived_guard(season)
        if blocked:
            return blocked

        file = serializer.validated_data["file"]
        extension = announcement_mod.file_extension(file.name)
        if extension not in announcement_mod.ALLOWED_EXTENSIONS:
            return Response(
                {"detail": "公告只支持 PDF、Word（.docx / .doc）文件"},
                status=http_status.HTTP_400_BAD_REQUEST,
            )
        if int(getattr(file, "size", 0) or 0) > announcement_mod.MAX_BYTES:
            return Response(
                {"detail": "公告文件不能超过 20 MB"},
                status=http_status.HTTP_400_BAD_REQUEST,
            )

        pending = extension != ".doc"
        note = announcement_mod.PENDING_NOTE if pending else announcement_mod.LEGACY_DOC_NOTE
        with transaction.atomic():
            season = SongSeason.objects.select_for_update().filter(pk=season.pk).first()
            if season is None:
                return Response({"detail": "学期不存在"}, status=404)
            blocked = _archived_guard(season)
            if blocked:
                return blocked
            old = (
                SongAnnouncement.objects.select_for_update()
                .filter(season=season)
                .first()
            )
            if old is not None:
                old.delete()
            announcement = SongAnnouncement.objects.create(
                season=season,
                file=file,
                original_name=str(file.name)[:255],
                extract_note=note,
                extraction_pending=pending,
                uploaded_by=request.user,
            )
        lifecycle.audit(
            season, request.user, "announcement_upload",
            target_type="announcement", target_id=announcement.pk,
            detail={"file_name": announcement.original_name, "extract_note": note},
        )
        return Response({
            "announcement": _announcement_payload(announcement),
        }, status=http_status.HTTP_201_CREATED)


class AnnouncementAckView(APIView):
    """学生确认已认真阅读当前学期公告。"""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        blocked = _student_gate(request)
        if blocked:
            return blocked
        season = _season()
        if season is None:
            return Response({"detail": "当前没有进行中的点歌学期"}, status=400)
        blocked = _suspended_guard(season)
        if blocked:
            return blocked
        announcement = SongAnnouncement.objects.filter(season=season).first()
        if announcement is None:
            return Response({"detail": "当前学期还没有公告"}, status=400)
        SongAnnouncementAck.objects.get_or_create(
            announcement=announcement, user=request.user,
        )
        return Response({"acknowledged": True})


class AnnouncementTextView(APIView):
    """公告正文按需加载，权限与原文件一致。"""

    permission_classes = [AllowAny]

    def get(self, request, pk):
        announcement = SongAnnouncement.objects.select_related("season").filter(pk=pk).first()
        if announcement is None:
            return Response({"detail": "公告不存在"}, status=404)
        if announcement.season.status != SongSeason.STATUS_ACTIVE and not CanManageSong().has_permission(request, self):
            return Response({"detail": "没有权限查看该学期公告"}, status=403)
        payload = {
            "text": announcement.extracted_text,
            "extract_note": announcement.extract_note,
            "extraction_pending": announcement.extraction_pending,
        }
        response = Response(payload)
        if announcement.extraction_pending:
            patch_cache_control(response, private=True, no_store=True)
            return response
        return revalidate_json(request, response)


class AnnouncementFileView(APIView):
    """公告原文件下载 / 内嵌预览；非进行中学期需要管理权限。"""

    permission_classes = [AllowAny]

    def get(self, request):
        raw = request.query_params.get("season")
        try:
            season_id = int(raw) if raw else (_season().pk if _season() else 0)
        except (TypeError, ValueError):
            return Response({"detail": "学期参数不正确"}, status=400)
        season = SongSeason.objects.filter(pk=season_id).first()
        if season is None:
            return Response({"detail": "学期不存在"}, status=404)
        if season.status != SongSeason.STATUS_ACTIVE and not CanManageSong().has_permission(
            request, self,
        ):
            return Response({"detail": "没有权限查看该学期公告"}, status=403)
        announcement = SongAnnouncement.objects.filter(season=season).first()
        if announcement is None:
            return Response({"detail": "该学期还没有公告"}, status=404)
        try:
            response = FileResponse(
                announcement.file.open("rb"),
                content_type=(
                    mimetypes.guess_type(announcement.original_name)[0]
                    or "application/octet-stream"
                ),
            )
        except FileNotFoundError:
            return Response({"detail": "公告文件已丢失"}, status=404)
        response["Content-Disposition"] = (
            "inline; filename*=UTF-8''"
            + quote(announcement.original_name or "announcement")
        )
        return response


class AdminSeasonActionView(APIView):
    permission_classes = [CanManageSong]

    def post(self, request):
        serializer = SeasonActionInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        action = serializer.validated_data["action"]
        season_id = serializer.validated_data.get("season_id")
        if season_id:
            season = SongSeason.objects.filter(pk=season_id).first()
            if season is None:
                return Response({"detail": "学期不存在"}, status=404)
        else:
            season = _season() or SongSeason.objects.order_by("-start_date", "-id").first()
            if season is None:
                return Response({"detail": "当前没有学期"}, status=400)
        if action == "unarchive":
            # 超管 has_perm 恒为 True，作为兜底；日常可把该权限授给管理员。
            if not request.user.has_perm("events.unarchive_songrequest"):
                return Response(
                    {"detail": "没有取消归档权限（events.unarchive_songrequest）"},
                    status=403,
                )
            if season.status != SongSeason.STATUS_ARCHIVED:
                return Response({"season": _season_payload(season)})
            season.status = SongSeason.STATUS_DRAFT
            season.save(update_fields=["status", "updated_at"])
            lifecycle.audit(
                season, request.user, "season_unarchive",
                target_type="season", target_id=season.pk,
            )
            return Response({"season": _season_payload(season)})
        blocked = _archived_guard(season)
        if blocked and action == "archive":
            # 归档本身对已归档学期是幂等的：直接返回现状，不报错。
            return Response({"season": _season_payload(season)})
        if blocked:
            return blocked
        if action == "suspend":
            if season.status != SongSeason.STATUS_ACTIVE:
                return Response(
                    {"detail": "只有进行中的学期可以中止服务"},
                    status=http_status.HTTP_400_BAD_REQUEST,
                )
            reason = (serializer.validated_data.get("reason") or "").strip()
            if not reason:
                return Response(
                    {"reason": ["请填写中止原因"]},
                    status=http_status.HTTP_400_BAD_REQUEST,
                )
            season.suspended = True
            season.suspend_reason = reason
            season.suspended_at = timezone.now()
            season.suspended_by = request.user
            season.save(update_fields=[
                "suspended", "suspend_reason", "suspended_at", "suspended_by", "updated_at",
            ])
            lifecycle.audit(
                season, request.user, "season_suspend",
                target_type="season", target_id=season.pk, detail={"reason": reason},
            )
            return Response({"season": _season_payload(season)})
        if action == "resume":
            if not season.suspended:
                return Response({"season": _season_payload(season)})
            previous_reason = season.suspend_reason
            season.suspended = False
            season.suspend_reason = ""
            season.suspended_at = None
            season.suspended_by = None
            season.save(update_fields=[
                "suspended", "suspend_reason", "suspended_at", "suspended_by", "updated_at",
            ])
            lifecycle.audit(
                season, request.user, "season_resume",
                target_type="season", target_id=season.pk,
                detail={"reason": previous_reason},
            )
            return Response({"season": _season_payload(season)})
        inheritance_result = None
        if action == "archive":
            season.status = SongSeason.STATUS_ARCHIVED
            season.suspended = False
            season.suspend_reason = ""
            season.suspended_at = None
            season.suspended_by = None
            season.save(update_fields=[
                "status", "suspended", "suspend_reason", "suspended_at", "suspended_by",
                "updated_at",
            ])
        elif action == "activate":
            if (
                season.status != SongSeason.STATUS_ACTIVE
                and not SongAnnouncement.objects.filter(season=season).exists()
            ):
                return Response(
                    {"detail": "请先上传点歌公告，再启用学期"},
                    status=http_status.HTTP_400_BAD_REQUEST,
                )
            was_active = season.status == SongSeason.STATUS_ACTIVE
            with transaction.atomic():
                SongSeason.objects.exclude(pk=season.pk).filter(
                    status=SongSeason.STATUS_ACTIVE,
                ).update(
                    status=SongSeason.STATUS_ARCHIVED, suspended=False, suspend_reason="",
                    suspended_at=None, suspended_by=None,
                )
                season.status = SongSeason.STATUS_ACTIVE
                season.suspended = False
                season.suspend_reason = ""
                season.suspended_at = None
                season.suspended_by = None
                season.save(update_fields=[
                    "status", "suspended", "suspend_reason", "suspended_at", "suspended_by",
                    "updated_at",
                ])
                if (
                    not was_active
                    and serializer.validated_data.get("inherit_unplayed")
                    and serializer.validated_data.get("use_previous_grade_class", True)
                ):
                    inheritance_result = inheritance_mod.inherit_unplayed(
                        season, actor=request.user,
                    )
        audit_detail = {}
        if inheritance_result is not None:
            audit_detail["inheritance"] = {
                "previous_season_id": (
                    inheritance_result["previous_season"]["id"]
                    if inheritance_result.get("previous_season") else None
                ),
                "inherited_count": inheritance_result.get("inherited_count", 0),
                "skipped_count": inheritance_result.get("skipped_count", 0),
                "student_profiles_created": inheritance_result.get(
                    "student_profiles_created", 0,
                ),
            }
        lifecycle.audit(
            season, request.user, f"season_{action}",
            target_type="season", target_id=season.pk,
            detail=audit_detail or None,
        )
        if action == "activate" and season.status == SongSeason.STATUS_ACTIVE:
            try:
                from . import queue as queue_mod

                queue_mod.refill(season)
            except Exception:  # noqa: BLE001 —— 补水失败不拦启用
                pass
        payload = {"season": _season_payload(season)}
        if inheritance_result is not None:
            payload["inheritance"] = inheritance_result
        return Response(payload)



class AdminSeasonInheritancePreviewView(APIView):
    """启用新学期前预览：上学期可继承的未播放歌曲与跳过原因（只读）。"""

    permission_classes = [CanManageSong]

    def get(self, request):
        season, error = _selected_season(request)
        if error:
            return error
        if season is None:
            return Response({
                "previous_season": None,
                "eligible_count": 0,
                "skipped_count": 0,
                "total_count": 0,
                "skipped_groups": [],
            })
        return Response(inheritance_mod.preview(season))


class AdminReviewQueueView(APIView):
    permission_classes = [CanReviewSong]

    def get(self, request):
        season, error = _selected_season(request)
        if error:
            return error
        if season is None:
            return Response({"season": None, "results": [], "count": 0})
        # 线程被杀 / 进程重启导致 ai_pending 卡住：超过 10 分钟转人工并通知审核人。
        # 已归档学期只读，不再改写它的状态。
        if season.status != SongSeason.STATUS_ARCHIVED:
            ai_mod.sweep_stuck(season, actor=request.user)
        jobs = rereview_jobs.active_jobs()
        rows = (
            SongSubmission.objects.filter(
                season=season, status=SongSubmission.STATUS_MANUAL_PENDING,
            )
            .select_related("student__grade", "student__klass")
            .order_by("created_at", "id")
        )
        return Response({
            "season": _season_payload(season),
            "writable": season.status != SongSeason.STATUS_ARCHIVED,
            "count": rows.count(),
            "results": [
                {**_submission_payload(row, teacher=True),
                 "ai_rereview": rereview_jobs.public(jobs[row.pk]) if row.pk in jobs else None}
                for row in rows
            ],
        })


class AdminReviewDecisionView(APIView):
    permission_classes = [CanReviewSong]

    def post(self, request, pk: int):
        serializer = ReviewInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        submission = (
            SongSubmission.objects.filter(pk=pk).select_related("season").first()
        )
        if submission is None:
            return Response({"detail": "投稿不存在"}, status=404)
        blocked = _archived_guard(submission.season)
        if blocked:
            return blocked
        try:
            submission = lifecycle.apply_review(
                pk, serializer.validated_data["action"],
                serializer.validated_data.get("note", ""), request.user,
            )
        except SongSubmission.DoesNotExist:
            return Response({"detail": "投稿不存在"}, status=404)
        except lifecycle.SongStateError as exc:
            return Response(exc.payload(), status=400)
        return Response({"submission": _submission_payload(submission, teacher=True)})


class AdminReviewChangeView(APIView):
    permission_classes = [CanReviewSong]

    def post(self, request, pk: int):
        season, error = _selected_season(request, required=True)
        if error:
            return error
        serializer = ReviewChangeInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            submission = lifecycle.change_review(
                season.pk, pk, reviewer=request.user, **serializer.validated_data,
            )
        except SongSubmission.DoesNotExist:
            return Response({"detail": "该学期没有这条投稿"}, status=404)
        except lifecycle.SongStateError as exc:
            return Response(exc.payload(), status=400)
        return Response({"submission": _submission_payload(submission, teacher=True)})


class AdminReviewUndoView(APIView):
    """撤销人工审核，回到待人工审核。"""

    permission_classes = [CanReviewSong]

    def post(self, request, pk: int):
        submission = (
            SongSubmission.objects.filter(pk=pk).select_related("season").first()
        )
        if submission is None:
            return Response({"detail": "投稿不存在"}, status=404)
        blocked = _archived_guard(submission.season)
        if blocked:
            return blocked
        try:
            submission = lifecycle.undo_review(pk, request.user)
        except SongSubmission.DoesNotExist:
            return Response({"detail": "投稿不存在"}, status=404)
        except lifecycle.SongStateError as exc:
            return Response(exc.payload(), status=400)
        return Response({"submission": _submission_payload(submission, teacher=True)})


class AdminPoolView(APIView):
    permission_classes = [CanReviewSong]

    def get(self, request):
        season, error = _selected_season(request)
        if error:
            return error
        if season is None:
            return Response({"season": None, "grades": [], "total": 0, "results": []})
        rows = (
            SongSubmission.objects.filter(
                season=season, status=SongSubmission.STATUS_APPROVED,
            )
            .select_related("student__grade", "student__klass")
            .order_by("student__grade__sort", "student__klass__sort", "id")
        )
        return Response({
            "season": _season_payload(season),
            "total": rows.count(),
            "results": [_submission_payload(row, teacher=True) for row in rows],
        })


class AdminPoolRejectView(APIView):
    """教师兜底驳回待播池里的歌曲。"""

    permission_classes = [CanReviewSong]

    def post(self, request, submission_id: int):
        serializer = RejectNoteInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            submission = lifecycle.reject_pool_submission(
                submission_id, request.user, serializer.validated_data["note"],
            )
        except SongSubmission.DoesNotExist:
            return Response({"detail": "投稿不存在"}, status=404)
        except lifecycle.SongStateError as exc:
            return Response(exc.payload(), status=400)
        return Response({"submission": _submission_payload(submission, teacher=True)})


class AdminWeekView(APIView):
    permission_classes = [CanManageSong]

    def get(self, request):
        season, error = _selected_season(request)
        if error:
            return error
        if season is None:
            return Response({"season": None, "week": None, "draws": [], "carry": []})
        iso_year = request.query_params.get("iso_year")
        iso_week = request.query_params.get("iso_week")
        week = None
        if iso_year and iso_week:
            try:
                week = SongWeek.objects.filter(
                    season=season, iso_year=int(iso_year), iso_week=int(iso_week),
                ).first()
            except (TypeError, ValueError):
                return Response({"detail": "周次参数不正确"}, status=400)
            if week is None:
                return Response({"detail": "该周没有排期"}, status=404)
        else:
            week = season.weeks.order_by("-iso_year", "-iso_week").first()

        draws = []
        if week is not None:
            draws = list(
                SongDraw.objects.filter(week=week)
                .select_related("grade", "klass", "submission", "week")
                .order_by("slot_index")
            )
        carry_qs = SongDraw.objects.filter(
            week__season=season,
            scheduled_date__isnull=True,
            status__in=[SongDraw.STATUS_PENDING, SongDraw.STATUS_DEFERRED],
        ).select_related("grade", "klass", "submission", "week")
        if week is not None:
            carry_qs = carry_qs.exclude(week=week)
        carry = list(carry_qs.order_by("week__iso_year", "week__iso_week", "slot_index"))
        return Response({
            "season": _season_payload(season),
            "week": {
                "iso_year": week.iso_year,
                "iso_week": week.iso_week,
                "grade_order": week.grade_order,
            } if week is not None else None,
            "draws": [_draw_payload(row) for row in draws],
            "carry": [_draw_payload(row) for row in carry],
        })


class RetiredAdminScheduleView(APIView):
    """旧排期写接口统一返回切换提示。"""

    permission_classes = [CanManageSong]

    def post(self, request, **kwargs):
        return Response({"detail": "旧周排期已停用，请使用待播队列。"}, status=410)


class AdminStatsView(APIView):
    permission_classes = [CanManageSong]

    def get(self, request):
        season, error = _selected_season(request)
        if error:
            return error
        if season is None:
            return Response({"season": None})
        submissions = SongSubmission.objects.filter(season=season)
        by_status = list(submissions.values("status").annotate(count=Count("id")).order_by())
        played = submissions.filter(status=SongSubmission.STATUS_PLAYED).count()
        classes = SongClass.objects.filter(grade__season=season, grade__active=True, active=True)
        from .models import SongQueueItem

        covered_ids = set(
            SongQueueItem.objects.filter(
                season=season, status=SongQueueItem.STATUS_PLAYED, klass_id__isnull=False,
            ).values_list("klass_id", flat=True)
        ) | set(
            SongDraw.objects.filter(
                week__season=season, status=SongDraw.STATUS_PLAYED, klass_id__isnull=False,
            ).values_list("klass_id", flat=True)
        )
        covered = classes.filter(pk__in=covered_ids).count()
        return Response({
            "season": _season_payload(season),
            "submissions": submissions.count(),
            "students": SongStudent.objects.filter(season=season).count(),
            "played": played,
            "classes": classes.count(),
            "covered_classes": covered,
            "by_status": by_status,
        })



class AdminWeekReportView(APIView):
    """周报：一周结束后的「入选名单」（管理页清单 + CSV 导出的数据源）。"""

    permission_classes = [CanManageSong]

    def get(self, request):
        season, error = _selected_season(request)
        if error:
            return error
        if season is None:
            return Response({"season": None, "report": None, "weeks": []})
        iso_year = request.query_params.get("iso_year")
        iso_week = request.query_params.get("iso_week")
        if iso_year and iso_week:
            try:
                report = report_mod.report_for(season, int(iso_year), int(iso_week))
            except (TypeError, ValueError):
                return Response({"detail": "周次参数不正确"}, status=400)
        else:
            report = report_mod.latest_report(season)

        weeks = [
            {
                "iso_year": week.iso_year,
                "iso_week": week.iso_week,
                "label": report_mod.week_label(week.iso_year, week.iso_week),
                "reported": week.report_sent_at is not None,
            }
            for week in SongWeek.objects.filter(season=season)
            .order_by("-iso_year", "-iso_week")[:26]
        ]
        return Response({"report": report, "weeks": weeks})


class AdminSeasonsView(APIView):
    """学期一览：管理端顶部切换器 + 历史归档查看。"""

    permission_classes = [CanManageSong]

    def get(self, request):
        active = _season()
        seasons = SongSeason.objects.order_by("-start_date", "-id")
        return Response({
            "active_id": active.pk if active else None,
            "seasons": [_season_summary(season) for season in seasons],
        })


class AdminAIConfigView(APIView):
    """AI 审核配置（全局单例）：GET 只回掩码，PUT 写入；key 写后不可读。"""

    permission_classes = [CanManageSong]

    def get(self, request):
        return Response(_ai_config_payload(SongAIConfig.load()))

    def put(self, request):
        serializer = AIConfigInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with transaction.atomic():
            cfg = SongAIConfig.load()
            if cfg is not None:
                snapshots.snapshot_ai(request.user)
            cfg = cfg or SongAIConfig()

            def apply_fields(target: SongAIConfig) -> None:
                for field in (
                    "enabled", "base_url", "model", "extra_headers",
                    "timeout_seconds", "temperature", "prompt_prefix",
                    "search_provider", "search_base_url", "search_max_results",
                    "agent_max_steps",
                ):
                    if field in data:
                        value = data[field]
                        if field == "extra_headers":
                            existing = target.extra_headers or {}
                            value = {
                                key: (
                                    existing.get(key, "")
                                    if str(item) == _AI_HEADER_MASK
                                    else str(item)
                                )
                                for key, item in value.items()
                                if str(key or "").strip()
                            }
                        setattr(target, field, value)
                # 留空 = 保持原值；只有明确带新 key 才覆盖。
                if data.get("api_key"):
                    target.api_key = data["api_key"]
                if data.get("search_api_key"):
                    target.search_api_key = data["search_api_key"]
                target.save()

            try:
                with transaction.atomic():
                    apply_fields(cfg)
            except IntegrityError:
                # 并发首次保存：另一请求先插入，重取单例行后再写。
                cfg = SongAIConfig.load() or SongAIConfig()
                apply_fields(cfg)
        lifecycle.audit(
            _season(), request.user, "ai_config_update",
            target_type="ai_config",
            detail={
                "enabled": cfg.enabled,
                "base_url": cfg.base_url,
                "model": cfg.model,
                "temperature": float(cfg.temperature or 0),
                "api_key_changed": bool(data.get("api_key")),
                "search_provider": cfg.search_provider,
                "search_api_key_changed": bool(data.get("search_api_key")),
                "agent_max_steps": int(cfg.agent_max_steps or 6),
            },
        )
        return Response(_ai_config_payload(cfg))


class AdminConfigUndoView(APIView):
    """撤销当前学期上一次配置保存。"""

    permission_classes = [CanManageSong]

    def post(self, request):
        season, error = _selected_season(request, required=True)
        if error:
            return error
        blocked = _archived_guard(season)
        if blocked:
            return blocked
        snapshot = snapshots.latest_snapshot(snapshots.SongConfigSnapshot.KIND_SEASON, season)
        if snapshot is None:
            return Response({"detail": "没有可撤销的配置保存"}, status=400)
        try:
            season = snapshots.restore_season(snapshot, request.user)
        except PublicValueError as exc:
            return Response(exc.payload(), status=400)
        return Response({"season": _season_payload(season), "restored": True})


class AdminAIUndoView(APIView):
    """撤销上一次 AI 配置保存。"""

    permission_classes = [CanManageSong]

    def post(self, request):
        snapshot = snapshots.latest_snapshot(snapshots.SongConfigSnapshot.KIND_AI)
        if snapshot is None:
            return Response({"detail": "没有可撤销的 AI 配置保存"}, status=400)
        cfg = snapshots.restore_ai(snapshot, request.user)
        return Response(_ai_config_payload(cfg))


class AdminAITestView(APIView):
    """测试连接：已保存配置 + 本次草稿参数，发一次最小对话请求。"""

    permission_classes = [CanManageSong]
    throttle_classes = [SongAITestThrottle]

    def post(self, request):
        cfg, dry_run = _ai_probe_config(request)
        if cfg is None or not str(cfg.base_url or "").strip() or not str(cfg.model or "").strip():
            return Response({
                "ok": False,
                "error": "配置不完整：需要填写 Base URL 与模型 ID 后才能测试",
            })
        result = ai_openai.test_connection(cfg)
        if not dry_run:
            lifecycle.audit(
                _season(), request.user, "ai_test", target_type="ai_config",
                detail={
                    "ok": bool(result.get("ok")),
                    "latency_ms": result.get("latency_ms"),
                },
            )
        return Response(result)


class AdminAIModelsView(APIView):
    """拉取服务商模型列表（管理端「模型选择」下拉的数据源，不内置清单）。"""

    permission_classes = [CanManageSong]
    throttle_classes = [SongAIModelsThrottle]

    def post(self, request):
        cfg, _ = _ai_probe_config(request)
        if cfg is None or not str(getattr(cfg, "base_url", "") or "").strip():
            return Response({"ok": False, "error": "请先填写 Base URL"})
        try:
            models = ai_openai.list_models(cfg)
        except ai_openai.AIModelsError as exc:
            return Response(exc.payload(message_key="error", ok=False))
        return Response({"ok": True, "models": models})


class AdminAISearchTestView(APIView):
    """测试联网搜索：已保存配置 + 本次草稿参数，发一次固定词真实搜索。"""

    permission_classes = [CanManageSong]
    throttle_classes = [SongAISearchTestThrottle]

    def post(self, request):
        cfg, dry_run = _ai_probe_config(request)
        result = ai_search.test_connection(cfg)
        if not dry_run:
            lifecycle.audit(
                _season(), request.user, "ai_search_test", target_type="ai_config",
                detail={
                    "ok": bool(result.get("ok")),
                    "latency_ms": result.get("latency_ms"),
                    "count": result.get("count"),
                    "provider": str(getattr(cfg, "search_provider", "") or ""),
                },
            )
        return Response(result)


class AdminAISubmissionRereviewView(APIView):
    permission_classes = [CanReviewSong]

    def post(self, request, pk: int):
        sub = SongSubmission.objects.select_related("season").filter(pk=pk).first()
        if sub is None:
            return Response({"detail": "投稿不存在"}, status=404)
        blocked = _archived_guard(sub.season)
        if blocked:
            return blocked
        try:
            return Response(rereview_jobs.start(sub, request.user), status=202)
        except rereview_jobs.Conflict as exc:
            return Response(exc.payload(), status=409)
        except rereview_jobs.RateLimited as exc:
            return Response(exc.payload(), status=429)

    def get(self, request, pk: int):
        task = rereview_jobs.lookup(pk, request.query_params.get("job_id", ""))
        if task is None:
            return Response({"detail": "任务不存在或已过期，请刷新审核队列"}, status=404)
        if task["status"] == "succeeded":
            sub = SongSubmission.objects.select_related("student__grade", "student__klass").filter(pk=pk).first()
            if sub is None or sub.status != SongSubmission.STATUS_MANUAL_PENDING:
                task.update(status="skipped", detail="投稿已离开审核队列。")
            else:
                task["result"] = _submission_payload(sub, teacher=True)
        return Response(task)


class AdminAISubmissionRetryView(APIView):
    """AI 修好后，把「AI 不可用 / 超时」转人工的投稿重新送 AI 初审。"""

    permission_classes = [CanReviewSong]

    def post(self, request, pk: int):
        cfg = SongAIConfig.load()
        if cfg is None or not cfg.ready:
            return Response(
                {"detail": "AI 尚未启用或配置不完整，请先到「AI 审核」页保存并测试连接"},
                status=400,
            )
        submission = (
            SongSubmission.objects.filter(pk=pk).select_related("season").first()
        )
        if submission is None:
            return Response({"detail": "投稿不存在"}, status=404)
        blocked = _archived_guard(submission.season)
        if blocked:
            return blocked
        if submission.status != SongSubmission.STATUS_MANUAL_PENDING:
            return Response(
                {"detail": "只有「待人工审核」的投稿可以重试 AI 初审"},
                status=400,
            )
        with transaction.atomic():
            locked = (
                SongSubmission.objects.select_for_update()
                .select_related("season")
                .get(pk=pk)
            )
            if locked.status != SongSubmission.STATUS_MANUAL_PENDING:
                return Response(
                    {"detail": "投稿状态已变化，请刷新后再试"},
                    status=400,
                )
            locked.status = SongSubmission.STATUS_AI_PENDING
            locked.ai_verdict = {}
            locked.ai_comment = ""
            locked.ai_confidence = None
            queued_at = timezone.now()
            locked.ai_queued_at = queued_at
            locked.ai_checked_at = None
            locked.save(update_fields=[
                "status", "ai_verdict", "ai_comment", "ai_confidence",
                "ai_queued_at", "ai_checked_at", "updated_at",
            ])
            lifecycle.audit(
                locked.season, request.user, "ai_retry",
                target_type="submission", target_id=locked.pk,
            )
        transaction.on_commit(lambda: ai_mod.queue_review(pk, queued_at))
        return Response({"submission": _submission_payload(locked, teacher=True)})


class AdminAIRereviewView(APIView):
    """AI 重审所有歌曲：GET 进度 / 可重审数量，POST 发起（异步）。"""

    permission_classes = [CanManageSong]

    def get(self, request):
        season, error = _selected_season(request)
        if error:
            return error
        return Response(ai_mod.rereview_status_payload(season))

    def post(self, request):
        season, error = _selected_season(request, required=True)
        if error:
            return error
        blocked = _archived_guard(season)
        if blocked:
            return blocked
        try:
            payload = ai_mod.start_rereview(season, request.user)
        except ai_mod.RereviewConflict as exc:
            return Response(exc.payload(), status=http_status.HTTP_409_CONFLICT)
        except ai_mod.RereviewUnavailable as exc:
            return Response(exc.payload(), status=400)
        return Response(payload)


class AdminAIRereviewStopView(APIView):
    """停止正在进行的 AI 重审（当前歌曲跑完后停）。"""

    permission_classes = [CanManageSong]

    def post(self, request):
        season, error = _selected_season(request, required=True)
        if error:
            return error
        try:
            payload = ai_mod.stop_rereview(season, request.user)
        except ai_mod.RereviewUnavailable as exc:
            return Response(exc.payload(), status=400)
        return Response(payload)


def _admin_submission_queryset(request, season):
    """管理端投稿检索：状态 / 年级键 / 班级名 / 关键词（歌名、歌手、学生）。"""
    qs = SongSubmission.objects.filter(season=season).select_related(
        "season", "student__grade", "student__klass", "student__user", "reviewed_by",
        "reviewed_by__identity_record",
    )
    status_filter = request.query_params.get("status")
    if status_filter == "manual_approved":
        qs = qs.filter(
            reviewed_at__isnull=False,
            status__in=(*SongSubmission.POOL_STATUSES, SongSubmission.STATUS_PLAYED),
        )
    elif status_filter and status_filter in dict(SongSubmission.STATUS_CHOICES):
        qs = qs.filter(status=status_filter)
    grade = (request.query_params.get("grade") or "").strip()
    if grade:
        qs = qs.filter(student__grade__key=grade)
    klass = (request.query_params.get("klass") or "").strip()
    if klass:
        qs = qs.filter(student__klass__name=klass)
    keyword = (request.query_params.get("q") or "").strip()
    if keyword:
        qs = qs.filter(
            Q(title__icontains=keyword)
            | Q(artist__icontains=keyword)
            | Q(student__real_name__icontains=keyword)
            | Q(student__user__identity_record__real_name__icontains=keyword)
            | Q(student__user__username__icontains=keyword)
        )
    return qs.order_by("-created_at", "-id")


def _page_params(request, *, default_size=30):
    try:
        page = max(1, int(request.query_params.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        size = int(request.query_params.get("page_size", default_size))
    except (TypeError, ValueError):
        size = default_size
    return page, min(100, max(10, size))


def _admin_student_queryset(request, season):
    """管理端学生名单检索：学期内全部已登记学生（含未投稿）；年级 / 班级 / 关键词。"""
    qs = (
        SongStudent.objects.filter(season=season)
        .select_related("grade", "klass", "user", "user__identity_record")
        .annotate(submission_count=Count("submissions"))
    )
    grade = (request.query_params.get("grade") or "").strip()
    if grade:
        qs = qs.filter(grade__key=grade)
    klass = (request.query_params.get("klass") or "").strip()
    if klass:
        qs = qs.filter(klass__name=klass)
    keyword = (request.query_params.get("q") or "").strip()
    if keyword:
        qs = qs.filter(
            Q(real_name__icontains=keyword)
            | Q(user__identity_record__real_name__icontains=keyword)
            | Q(user__username__icontains=keyword)
        )
    return qs.order_by("grade__sort", "grade_id", "klass__sort", "klass_id", "id")


def _student_row_payload(student) -> dict:
    return {
        "id": student.pk,
        "real_name": services.student_real_name(student),
        "grade": student.grade.label if student.grade_id else "",
        "grade_key": student.grade.key if student.grade_id else "",
        "class_name": student.klass.name if student.klass_id else "",
        "class_locked": student.class_locked_at is not None,
        "submit_count": student.submit_count,
        "success_count": student.success_count,
        "submission_count": getattr(student, "submission_count", 0),
    }


class AdminStudentListView(APIView):
    """管理端学生名单：列出本学期所有已登记学生（未投稿也可在此更正资料）。"""

    permission_classes = [CanManageSong]

    def get(self, request):
        season, error = _selected_season(request, required=True)
        if error:
            return error
        rows = _admin_student_queryset(request, season)
        total = rows.count()
        page, size = _page_params(request)
        start = (page - 1) * size
        return Response({
            "season": _season_payload(season),
            "total": total,
            "page": page,
            "page_size": size,
            "results": [_student_row_payload(row) for row in rows[start:start + size]],
        })


class AdminStudentProfileView(APIView):
    """管理端更正学生姓名 / 年级 / 班级；可解锁让本人重新登记。"""

    permission_classes = [CanManageSong]

    def post(self, request, pk: int):
        student = (
            SongStudent.objects.filter(pk=pk)
            .select_related("season", "grade", "klass", "user")
            .first()
        )
        if student is None:
            return Response({"detail": "学生档案不存在"}, status=404)
        blocked = _archived_guard(student.season)
        if blocked:
            return blocked
        serializer = StudentProfileInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        grade = None
        klass = None
        if data.get("grade_key"):
            grade = SongGrade.objects.filter(
                season=student.season, key=data["grade_key"], active=True,
            ).first()
            if grade is None:
                return Response({"detail": "年级不存在或已停用"}, status=400)
            klass = SongClass.objects.filter(
                grade=grade, name=data["class_name"], active=True,
            ).first()
            if klass is None:
                return Response({"detail": "班级不存在或已停用"}, status=400)
        if not data.get("real_name") and grade is None and not data.get("unlock"):
            return Response({"detail": "没有要修改的内容"}, status=400)
        try:
            student = services.update_student_profile(
                student,
                real_name=data.get("real_name", ""),
                grade=grade,
                klass=klass,
                unlock=bool(data.get("unlock")),
                actor=request.user,
            )
        except services.StudentProfileError as exc:
            detail = {
                "season_archived": "该学期已归档",
                "grade_unavailable": "年级不存在或已停用",
                "class_unavailable": "班级不存在或已停用",
            }.get(exc.code, "无法修改学生资料")
            return Response({"detail": detail}, status=400)
        return Response({"student": {
            "id": student.pk,
            "real_name": services.student_real_name(student),
            "grade": student.grade.label if student.grade_id else "",
            "grade_key": student.grade.key if student.grade_id else "",
            "class_name": student.klass.name if student.klass_id else "",
            "class_locked": student.class_locked_at is not None,
        }})


class AdminStudentRefundView(APIView):
    """管理端退还 1 次提交次数。"""

    permission_classes = [CanManageSong]

    def post(self, request, pk: int):
        student = (
            SongStudent.objects.filter(pk=pk)
            .select_related("season", "user")
            .first()
        )
        if student is None:
            return Response({"detail": "学生档案不存在"}, status=404)
        blocked = _archived_guard(student.season)
        if blocked:
            return blocked
        student = services.refund_submission_quota(student, request.user)
        return Response({"student": {
            "id": student.pk,
            "submit_count": student.submit_count,
            "day_submit_count": student.day_submit_count,
        }})


class AdminSubmissionRestoreView(APIView):
    """恢复学生已撤回的投稿：回到待播池 / 待人工审核，不恢复原排期。"""

    permission_classes = [CanManageSong]

    def post(self, request, pk: int):
        submission = (
            SongSubmission.objects.filter(pk=pk).select_related("season").first()
        )
        if submission is None:
            return Response({"detail": "投稿不存在"}, status=404)
        blocked = _archived_guard(submission.season)
        if blocked:
            return blocked
        try:
            submission = lifecycle.restore_withdrawn(pk, request.user)
        except SongSubmission.DoesNotExist:
            return Response({"detail": "投稿不存在"}, status=404)
        except lifecycle.SongStateError as exc:
            return Response(exc.payload(), status=400)
        return Response({"submission": _submission_payload(submission, teacher=True)})


class AdminSubmissionListView(APIView):
    permission_classes = [CanManageSong]

    def get(self, request):
        season, error = _selected_season(request, required=True)
        if error:
            return error
        rows = _admin_submission_queryset(request, season)
        total = rows.count()
        page, size = _page_params(request)
        start = (page - 1) * size
        payload = [
            _submission_payload(row, teacher=True)
            for row in rows[start:start + size]
        ]
        return Response({
            "season": _season_payload(season),
            "total": total,
            "page": page,
            "page_size": size,
            "results": payload,
        })


_AUDIT_ACTION_LABELS = {
    "ai_review": "AI 初审",
    "ai_fallback": "AI 转人工",
    "ai_retry": "重试 AI 初审",
    "ai_rereview": "AI 重审",
    "ai_rereview_single": "单曲重审任务",
    "ai_rereview_start": "开始 AI 重审",
    "ai_rereview_stop": "停止 AI 重审",
    "ai_rereview_finish": "AI 重审完成",
    "approve": "人工通过",
    "reject": "人工驳回",
    "review_changed": "更改人工审核结果",
    "appeal": "申请复核",
    "withdraw": "学生撤回",
    "played": "标记已播放",
    "invalid": "标记链接失效",
    "stop": "当日停跑",
    "resume": "恢复今日播放",
    "undo_played": "撤销播放",
    "undo_invalid": "撤销链接失效",
    "undo_redraw": "撤销重抽",
    "undo_review": "撤销审核",
    "student_profile": "更正学生资料",
    "quota_refund": "退还提交次数",
    "restore_withdrawn": "恢复撤回投稿",
    "config_restore": "恢复配置快照",
    "redraw": "重抽",
    "class_change": "改班后补位",
    "structure_change": "年级或班级调整后补位",
    "season_activate": "启用学期",
    "season_archive": "归档学期",
    "season_unarchive": "取消归档",
    "season_suspend": "中止点歌服务",
    "season_resume": "恢复点歌服务",
    "season_config_update": "保存学期配置",
    "announcement_upload": "上传点歌公告",
    "ai_config_update": "保存 AI 配置",
    "ai_test": "测试 AI 连接",
    "ai_search_test": "测试联网搜索",
    "export_submissions": "导出投稿 Excel",
    "export_schedule": "导出排期 Excel",
}


_AUDIT_SONG_FIELDS = ("song_name", "student_name", "grade", "class_name")
_AUDIT_DECISIONS = {"approve": "通过", "reject": "不通过", "undo_review": "撤销审核"}
_AUDIT_SOURCES = {"manual": "人工审核", "pool": "待播池", "queue": "待播队列"}


def _audit_song_id(row, detail, queue_submissions):
    snapshot = detail.get("song_snapshot")
    if row.target_type == "submission":
        return row.target_id
    if row.target_type not in ("draw", "queue"):
        return None
    if isinstance(snapshot, dict):
        value = snapshot.get("id")
    elif "submission" in detail:
        value = detail["submission"]
    else:
        value = queue_submissions.get(row.target_id) if row.target_type == "queue" else None
    return value if type(value) is int and value > 0 else None


def _audit_decision(action, detail):
    if action == "review_changed":
        before, after = detail.get("before"), detail.get("after")
        if before in ("approve", "reject") and after in ("approve", "reject"):
            return f"{_AUDIT_DECISIONS[before]} → {_AUDIT_DECISIONS[after]}"
    return _AUDIT_DECISIONS.get(action, "")


def _audit_summary(detail):
    summary = {}
    source = detail.get("source")
    if isinstance(source, str) and source in _AUDIT_SOURCES:
        summary["来源"] = _AUDIT_SOURCES[source]
    day = detail.get("date")
    if isinstance(day, str):
        summary["日期"] = day
    for field, label in (("count", "条数"), ("replacement", "补位投稿")):
        if type(detail.get(field)) is int:
            summary[label] = str(detail[field])
    return summary


class AdminAuditView(APIView):
    permission_classes = [CanManageSong]

    def get(self, request):
        season, error = _selected_season(request)
        if error:
            return error
        if season is None:
            return Response({"season": None, "total": 0, "page": 1, "page_size": 50, "results": []})
        qs = SongAuditLog.objects.filter(season=season).select_related(
            "actor", "actor__identity_record",
        )
        action = (request.query_params.get("action") or "").strip()
        if action:
            qs = qs.filter(action=action)
        qs = qs.order_by("-created_at", "-id")
        total = qs.count()
        page, size = _page_params(request, default_size=50)
        start = (page - 1) * size
        page_rows = list(qs[start:start + size])
        entries = [(row, row.detail if isinstance(row.detail, dict) else {}) for row in page_rows]
        queue_ids = {
            row.target_id for row, detail in entries
            if row.target_type == "queue" and "submission" not in detail and "song_snapshot" not in detail
        }
        # 队列补位创建独立条目。旧排期条目会原位复用，只信任事件里留下的投稿标识。
        queue_submissions = dict(SongQueueItem.objects.filter(
            season=season, pk__in=queue_ids,
        ).values_list("pk", "submission_id"))
        references = [_audit_song_id(row, detail, queue_submissions) for row, detail in entries]
        submissions = SongSubmission.objects.filter(season=season).select_related(
            "season", "student__grade", "student__klass", "student__user__identity_record",
        ).in_bulk({pk for pk in references if pk is not None})
        queued = set(SongQueueItem.objects.filter(
            season=season, status=SongQueueItem.STATUS_QUEUED, submission_id__in=submissions,
        ).values_list("submission_id", flat=True))
        rows = []
        for (row, detail), sub_id in zip(entries, references, strict=True):
            sub = submissions.get(sub_id)
            snapshot = detail.get("song_snapshot")
            if isinstance(snapshot, dict) and snapshot.get("id") == sub_id:
                song = {key: snapshot.get(key, "") for key in _AUDIT_SONG_FIELDS}
            elif sub is not None:
                current = lifecycle.audit_song_snapshot(sub)
                song = {key: current[key] for key in _AUDIT_SONG_FIELDS}
                if isinstance(detail.get("title"), str):
                    song["song_name"] = detail["title"]
            elif row.target_type in ("submission", "queue", "draw"):
                name = detail.get("title")
                song = {"song_name": name if isinstance(name, str) else ""}
            else:
                song = None
            action = lifecycle.review_change_action(sub) if sub is not None else None
            if sub is not None and sub.status == SongSubmission.STATUS_SCHEDULED and sub.pk not in queued:
                action = None
            rows.append({
                "id": row.pk,
                "action": row.action,
                "action_label": _AUDIT_ACTION_LABELS.get(row.action, row.action),
                "actor": services.actor_display_name(row.actor) if row.actor else "系统",
                "target_type": row.target_type,
                "target_id": row.target_id,
                "song": song,
                "decision": _audit_decision(row.action, detail),
                "summary": _audit_summary(detail),
                "review_change": (
                    {"id": sub.pk, "status_label": sub.get_status_display(),
                     "version": sub.updated_at.isoformat(), "action": action}
                    if sub is not None else None
                ),
                "created_at": row.created_at.isoformat(),
            })
        return Response({
            "season": _season_payload(season),
            "total": total,
            "page": page,
            "page_size": size,
            "results": rows,
        })


# —— Excel 导出 ——
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_XLSX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)


def _export_cell(value) -> str:
    """公式注入防护：危险前缀前置单引号，Excel 强制按文本。"""
    text = "" if value is None else str(value)
    if text.startswith(_FORMULA_PREFIXES):
        return "'" + text
    return text


def _xlsx_response(workbook, filename: str) -> HttpResponse:
    buf = io.BytesIO()
    workbook.save(buf)
    response = HttpResponse(buf.getvalue(), content_type=_XLSX_CONTENT_TYPE)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def _styled_sheet(workbook, title: str, columns: list[str], rows: list[list]):
    sheet = workbook.active
    sheet.title = title
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="4472C4")
    sheet.append(columns)
    for cell in sheet[1]:
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center")
    for row in rows:
        sheet.append([_export_cell(value) for value in row])
    for index, column in enumerate(columns, start=1):
        width = max(10, min(42, len(column) * 2 + 6))
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.freeze_panes = "A2"
    return sheet


def _export_local_time(value) -> str:
    """导出文件里的时间统一用学校本地时区（Asia/Shanghai），与界面一致。"""
    if not value:
        return ""
    return timezone.localtime(value, SONG_TZ).strftime("%Y-%m-%d %H:%M")


class AdminExportSubmissionsView(APIView):
    permission_classes = [CanManageSong]

    def get(self, request):
        season, error = _selected_season(request, required=True)
        if error:
            return error
        rows = _admin_submission_queryset(request, season)
        columns = [
            "提交时间", "年级", "班级", "学生", "歌名", "演唱者", "平台", "链接",
            "状态", "AI 理由", "审核理由", "审核人", "审核时间", "播放时间",
            "元数据核验",
        ]
        data = []
        for sub in rows:
            student = sub.student
            data.append([
                _export_local_time(sub.created_at),
                student.grade.label if student.grade_id else "",
                student.klass.name if student.klass_id else "",
                services.student_real_name(student),
                sub.title,
                sub.artist,
                sub.get_platform_display(),  # type: ignore[attr-defined]
                sub.url,
                sub.get_status_display(),  # type: ignore[attr-defined]
                sub.ai_comment,
                lifecycle.visible_review_note(sub),
                services.actor_display_name(sub.reviewed_by)
                if sub.reviewed_by_id else "",
                _export_local_time(sub.reviewed_at),
                _export_local_time(sub.played_at),
                "通过" if (sub.meta_snapshot or {}).get("status") == "matched" else "",
            ])
        workbook = Workbook()
        _styled_sheet(workbook, "投稿", columns, data)
        lifecycle.audit(
            season, request.user, "export_submissions",
            target_type="season", target_id=season.pk,
            detail={"count": len(data), "status": request.query_params.get("status", "")},
        )
        stamp = timezone.localtime(timezone.now(), SONG_TZ).strftime("%Y%m%d-%H%M")
        return _xlsx_response(workbook, f"song-submissions-{stamp}.xlsx")


class AdminExportScheduleView(APIView):
    permission_classes = [CanManageSong]

    def get(self, request):
        season, error = _selected_season(request, required=True)
        if error:
            return error
        week = None
        iso_year = request.query_params.get("iso_year")
        iso_week = request.query_params.get("iso_week")
        if iso_year and iso_week:
            try:
                week = SongWeek.objects.filter(
                    season=season, iso_year=int(iso_year), iso_week=int(iso_week),
                ).first()
            except (TypeError, ValueError):
                return Response({"detail": "周次参数不正确"}, status=400)
            if week is None:
                return Response({"detail": "该周没有排期"}, status=404)
        else:
            week = season.weeks.order_by("-iso_year", "-iso_week").first()
        if week is None:
            return Response({"detail": "该学期还没有排期"}, status=404)

        draws = (
            SongDraw.objects.filter(week=week)
            .select_related("grade", "klass", "submission__student")
            .order_by("slot_index")
        )
        columns = [
            "周次", "排期日期", "年级", "班级", "歌曲", "演唱者", "平台", "链接",
            "学生", "状态", "顺延自", "备注",
        ]
        data = []
        for draw in draws:
            sub = draw.submission
            data.append([
                report_mod.week_label(week.iso_year, week.iso_week),
                draw.scheduled_date.isoformat() if draw.scheduled_date else "",
                draw.grade.label,
                draw.klass.name if draw.klass_id else "",
                sub.title if sub else "",
                sub.artist if sub else "",
                sub.get_platform_display() if sub else "",  # type: ignore[attr-defined]
                sub.url if sub else "",
                services.student_real_name(sub.student) if sub else "",
                draw.get_status_display(),  # type: ignore[attr-defined]
                draw.deferred_from.isoformat() if draw.deferred_from else "",
                lifecycle.visible_draw_note(draw),
            ])
        workbook = Workbook()
        _styled_sheet(
            workbook, report_mod.week_label(week.iso_year, week.iso_week), columns, data,
        )
        lifecycle.audit(
            season, request.user, "export_schedule",
            target_type="week", target_id=week.pk,
            detail={
                "week": report_mod.week_label(week.iso_year, week.iso_week),
                "count": len(data),
            },
        )
        stamp = timezone.localtime(timezone.now(), SONG_TZ).strftime("%Y%m%d-%H%M")
        return _xlsx_response(
            workbook,
            f"song-schedule-{week.iso_year}-W{week.iso_week:02d}-{stamp}.xlsx",
        )


class AdminNextWeekExportView(APIView):
    """导出次周准备歌单（xlsx）：当周未处理顺延歌曲 + 下周已抽中歌曲。"""

    permission_classes = [CanManageSong]

    def get(self, request):
        season, error = _selected_season(request, required=True)
        if error:
            return error
        today = song_today()
        monday, _sunday = draw_mod.next_week_bounds(today)
        iso_year, iso_week = int(monday.isocalendar()[0]), int(monday.isocalendar()[1])
        week = SongWeek.objects.filter(
            season=season, iso_year=iso_year, iso_week=iso_week,
        ).first()
        draws = []
        if week is not None:
            draws = list(
                SongDraw.objects.filter(week=week)
                .select_related("grade", "klass", "submission__student", "week")
                .order_by("scheduled_date", "slot_index")
            )
        if not draws or not any(draw.scheduled_date for draw in draws):
            return Response(
                {"detail": "还没有生成下周排期：请使用管理台的待播队列导出歌单"},
                status=400,
            )
        columns = [
            "日期", "顺序", "年级", "班级", "歌曲", "演唱者", "平台", "链接",
            "学生", "原周次", "顺延来源", "当前状态",
        ]
        data = []
        for draw in draws:
            sub = draw.submission
            carried = draw.week_id != week.pk
            deferred_source = (
                draw.deferred_from.isoformat() if draw.deferred_from
                else ("跨周带入" if carried else "")
            )
            data.append([
                draw.scheduled_date.isoformat() if draw.scheduled_date else "",
                draw.slot_index,
                draw.grade.label,
                draw.klass.name if draw.klass_id else "",
                sub.title if sub else "",
                sub.artist if sub else "",
                sub.get_platform_display() if sub else "",  # type: ignore[attr-defined]
                sub.url if sub else "",
                sub.student.real_name if sub else "",
                report_mod.week_label(draw.week.iso_year, draw.week.iso_week),
                deferred_source,
                draw.get_status_display(),  # type: ignore[attr-defined]
            ])

        fingerprint = draw_mod.next_week_fingerprint(season, iso_year, iso_week)
        now_local = timezone.localtime(timezone.now(), SONG_TZ)
        workbook = Workbook()
        _styled_sheet(workbook, report_mod.week_label(iso_year, iso_week), columns, data)
        meta = workbook.create_sheet("说明")
        meta.append(["项目", "值"])
        meta.append(["周次", report_mod.week_label(iso_year, iso_week)])
        meta.append(["导出时间", now_local.strftime("%Y-%m-%d %H:%M")])
        meta.append(["清单版本", fingerprint[:12]])
        meta.append(["行数", len(data)])
        meta.append(["说明", "管理员按此清单自行准备离线音频文件；清单如有变化需重新导出。"])
        return _xlsx_response(
            workbook,
            f"song-next-week-{iso_year}-W{iso_week:02d}-{now_local.strftime('%Y%m%d-%H%M')}.xlsx",
        )


def _next_running_day(season, today):
    """today 之后的下一个跑操日：跳过非跑操日与停跑日；学期内没有则 None。"""
    day = today + timedelta(days=1)
    while day <= season.end_date:
        if season.is_running_on(day) and not SongDayStop.objects.filter(
            season=season, date=day,
        ).exists():
            return day
        day += timedelta(days=1)
    return None


class BroadcastTodayView(APIView):
    permission_classes = [CanBroadcastSong]

    def get(self, request):
        season = _season()
        if season is None:
            return Response({
                "season": None, "draws": [], "stopped": False, "next_day": None,
            })
        today = song_today()
        rows = list(
            SongDraw.objects.filter(week__season=season, scheduled_date=today)
            .select_related("grade", "klass", "submission", "week").order_by("slot_index", "pk")
        )
        stopped = SongDayStop.objects.filter(season=season, date=today).exists()
        no_candidate = bool(
            not rows and not stopped and season.is_running_on(today)
            and SongDayAttempt.objects.filter(season=season, date=today).exists()
        )
        try:
            next_week_changed = draw_mod.next_week_export_changed(season, today)
        except Exception:  # noqa: BLE001 —— 提示失败不影响广播台
            next_week_changed = False
        next_day = _next_running_day(season, today)
        next_rows = (
            SongDraw.objects.filter(week__season=season, scheduled_date=next_day)
            .select_related("grade", "klass", "submission")
            .order_by("slot_index")
            if next_day else []
        )
        return Response({
            "season": _season_payload(season),
            "date": today.isoformat(),
            "running": season.is_running_on(today),
            "stopped": stopped,
            "draws": [_draw_payload(row) for row in rows],
            "no_candidate": no_candidate,
            "next_week_changed": next_week_changed,
            # 下一跑操日只回已落库排期的记录；通常为空（当天首次访问才惰性抽取）。
            "next_day": {
                "date": next_day.isoformat(),
                "draws": [_draw_payload(row) for row in next_rows],
            } if next_day else None,
        })


class RetiredBroadcastScheduleView(APIView):
    permission_classes = [CanBroadcastSong]

    def post(self, request, **kwargs):
        return Response({"detail": "旧周排期已停用，请刷新并进入待播队列。"}, status=410)
