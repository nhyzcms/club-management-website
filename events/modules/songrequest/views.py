"""跑操点歌 · API 视图。

公开 / 学生端点只返回自己的数据；教师与广播端点由命名权限收口。所有写入口
先做状态检查，再调 ``lifecycle`` / ``services`` / ``draw``，视图本身不写状态。
"""
from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.db.models import Count
from django.utils import timezone
from rest_framework import status as http_status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from accounts.models import is_verified

from . import draw as draw_mod
from . import lifecycle, services
from .models import (
    SongAIConfig,
    SongClass,
    SongDraw,
    SongGrade,
    SongRule,
    SongSeason,
    SongStudent,
    SongSubmission,
)
from .permissions import CanBroadcastSong, CanManageSong, CanReviewSong
from .rules import rule_summary
from .serializers import (
    ConfigInput,
    DrawActionInput,
    ProfileInput,
    ReviewInput,
    SeasonActionInput,
    SubmissionInput,
)


class SongSubmitThrottle(SimpleRateThrottle):
    """投稿尝试按账号限流（配额之外的第二道，防刷无效请求）。"""

    scope = "song_submit"
    rate = "30/hour"

    def get_cache_key(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return None
        return self.cache_format % {"scope": self.scope, "ident": request.user.pk}


def _season():
    return SongSeason.objects.filter(status=SongSeason.STATUS_ACTIVE).first()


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
    }


def _grades_payload(season) -> list[dict]:
    if season is None:
        return []
    rows = []
    for grade in season.grades.order_by("sort", "id").prefetch_related("classes"):
        rows.append({
            "key": grade.key,
            "label": grade.label,
            "sort": grade.sort,
            "round_no": grade.round_no,
            "classes": [
                {"name": klass.name, "sort": klass.sort}
                for klass in grade.classes.order_by("sort", "id")
            ],
        })
    return rows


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
        "review_note": sub.review_note,
        "created_at": sub.created_at.isoformat(),
        "played_at": sub.played_at.isoformat() if sub.played_at else None,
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
            "real_name": sub.student.real_name,
            "grade": sub.student.grade.label if sub.student.grade_id else "",
            "class_name": sub.student.klass.name if sub.student.klass_id else "",
        }
        data["ai_verdict"] = sub.ai_verdict
        data["ai_confidence"] = sub.ai_confidence
        data["appeal_requested"] = sub.appeal_requested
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
        "note": draw.note,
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
            data["song"]["student_name"] = sub.student.real_name
    return data


def _student_gate(request):
    """已登录 + 已认证 + 在校生（超管放行，便于测试）。"""
    user = request.user
    if not is_verified(user) and not user.is_superuser:
        return Response(
            {"detail": "点歌需要先完成账号认证"},
            status=http_status.HTTP_403_FORBIDDEN,
        )
    identity = getattr(user, "identity_record", None)
    if not user.is_superuser and getattr(identity, "identity", "") != "student":
        return Response(
            {"detail": "点歌平台仅限已认证在校生使用"},
            status=http_status.HTTP_403_FORBIDDEN,
        )
    return None


def _rule_payload(season) -> dict | None:
    if season is None:
        return None
    rule = SongRule.objects.filter(season=season).first()
    if rule is None:
        return {
            "blocked_regions": [], "blocked_region_labels": [],
            "allow_instrumental": True, "banned_song_count": 0,
            "banned_ip_count": 0, "custom_prompt": "",
        }
    return rule_summary(rule)


class PortalView(APIView):
    """学生点歌台首屏：学期 / 我的档案 / 剩余次数 / 规则 / 歌单。"""

    permission_classes = [AllowAny]

    def get(self, request):
        season = _season()
        today = timezone.localdate()
        payload = {
            "authenticated": bool(request.user and request.user.is_authenticated),
            "season": _season_payload(season),
            "grades": _grades_payload(season),
            "rule": _rule_payload(season),
            "me": None,
            "week": [],
            "today": [],
        }
        if season is not None:
            try:
                if season.start_date <= today <= season.end_date:
                    week = draw_mod.ensure_week(season, today)
                    if season.is_running_on(today):
                        draw_mod.ensure_day(season, today)
                    payload["week"] = [
                        _draw_payload(row, public=True)
                        for row in SongDraw.objects.filter(week=week)
                        .select_related("grade", "klass", "submission", "week")
                        .order_by("slot_index")
                    ]
                    payload["today"] = [
                        _draw_payload(row, public=True)
                        for row in SongDraw.objects.filter(
                            week__season=season, scheduled_date=today,
                        ).select_related("grade", "klass", "submission", "week").order_by("slot_index")
                    ]
            except Exception:  # noqa: BLE001 —— 首屏不因抽取异常白屏
                pass
        if request.user and request.user.is_authenticated:
            payload["me"] = services.quotas(season, request.user) if season else None
            payload["profile"] = {
                "nickname": getattr(getattr(request.user, "profile", None), "nickname", ""),
                "identity": getattr(getattr(request.user, "identity_record", None), "identity", ""),
                "is_verified": is_verified(request.user),
            }
        return Response(payload)


class ProfileView(APIView):
    """首次登记姓名 / 年级 / 班级（登记即锁定）。"""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        blocked = _student_gate(request)
        if blocked:
            return blocked
        season = _season()
        if season is None:
            return Response({"detail": "当前没有进行中的点歌学期"}, status=400)
        serializer = ProfileInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            student = services.set_profile(
                season, request.user,
                real_name=serializer.validated_data["real_name"],
                grade_key=serializer.validated_data["grade_key"],
                class_name=serializer.validated_data["class_name"],
            )
        except services.SubmissionError as exc:
            return Response({"detail": str(exc)}, status=400)
        return Response({
            "student": {
                "real_name": student.real_name,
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
        serializer = SubmissionInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            submission = services.create_submission(
                season, request.user,
                title=serializer.validated_data["title"],
                artist=serializer.validated_data["artist"],
                platform=serializer.validated_data["platform"],
                url=serializer.validated_data["url"],
            )
        except services.SubmissionError as exc:
            return Response({"detail": str(exc)}, status=400)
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
            return Response({"detail": str(exc)}, status=400)
        return Response({"submission": _submission_payload(submission)})


class PlaylistView(APIView):
    """公开歌单：只显示年级 / 班级 / 歌名，不显示学生姓名。"""

    permission_classes = [AllowAny]

    def get(self, request):
        season = _season()
        if season is None:
            return Response({"week": [], "today": []})
        today = timezone.localdate()
        if not (season.start_date <= today <= season.end_date):
            return Response({"week": [], "today": []})
        week = draw_mod.ensure_week(season, today)
        if season.is_running_on(today):
            draw_mod.ensure_day(season, today)
        return Response({
            "week": [
                _draw_payload(row, public=True)
                for row in SongDraw.objects.filter(week=week)
                .select_related("grade", "klass", "submission", "week")
                .order_by("slot_index")
            ],
            "today": [
                _draw_payload(row, public=True)
                for row in SongDraw.objects.filter(week__season=season, scheduled_date=today)
                .select_related("grade", "klass", "submission", "week").order_by("slot_index")
            ],
        })


# ---------------------------------------------------------------------------
# 教师端
# ---------------------------------------------------------------------------

class AdminConfigView(APIView):
    permission_classes = [CanManageSong]

    def _payload(self, season) -> dict:
        rule = SongRule.objects.filter(season=season).first() if season else None
        ai = SongAIConfig.load()
        return {
            "season": _season_payload(season),
            "grades": _grades_payload(season),
            "rule": {
                "banned_ip_keywords": list(getattr(rule, "banned_ip_keywords", []) or []),
                "banned_song_keys": list(getattr(rule, "banned_song_keys", []) or []),
                "banned_artists": list(getattr(rule, "banned_artists", []) or []),
                "banned_title_keywords": list(getattr(rule, "banned_title_keywords", []) or []),
                "blocked_regions": list(getattr(rule, "blocked_regions", []) or []),
                "allow_instrumental": bool(getattr(rule, "allow_instrumental", True)),
                "custom_prompt": str(getattr(rule, "custom_prompt", "") or ""),
            } if rule else None,
            "ai": {
                "configured": bool(ai and ai.base_url and ai.model),
                "enabled": bool(ai and ai.ready),
                "model": ai.model if ai else "",
            },
        }

    def get(self, request):
        return Response(self._payload(_season() or SongSeason.objects.order_by("-start_date").first()))

    def put(self, request):
        serializer = ConfigInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        season_data = data["season"]
        target_status = season_data.get("status") or SongSeason.STATUS_DRAFT
        with transaction.atomic():
            # 唯一约束要求：先把别的 active 归档，再把目标设为 active。
            if target_status == SongSeason.STATUS_ACTIVE:
                SongSeason.objects.filter(status=SongSeason.STATUS_ACTIVE).exclude(
                    pk=season_data.get("id") or 0,
                ).update(status=SongSeason.STATUS_ARCHIVED)

            season = None
            if season_data.get("id"):
                season = SongSeason.objects.filter(pk=season_data["id"]).first()
            if season is None:
                season = SongSeason.objects.create(
                    name=season_data["name"],
                    start_date=season_data["start_date"],
                    end_date=season_data["end_date"],
                    run_weekdays=season_data["run_weekdays"],
                    status=target_status,
                    created_by=request.user,
                )
            else:
                season.name = season_data["name"]
                season.start_date = season_data["start_date"]
                season.end_date = season_data["end_date"]
                season.run_weekdays = season_data["run_weekdays"]
                season.status = target_status
                season.save(update_fields=[
                    "name", "start_date", "end_date", "run_weekdays", "status", "updated_at",
                ])

            for index, grade_data in enumerate(data["grades"]):
                grade, _ = SongGrade.objects.update_or_create(
                    season=season, key=grade_data["key"],
                    defaults={
                        "label": grade_data["label"],
                        "sort": grade_data.get("sort", index),
                    },
                )
                for class_index, class_name in enumerate(grade_data.get("classes", [])):
                    SongClass.objects.update_or_create(
                        grade=grade, name=class_name,
                        defaults={"sort": class_index},
                    )

            rule_data = data.get("rule") or {}
            rule, _ = SongRule.objects.get_or_create(season=season)
            for field in (
                "banned_ip_keywords", "banned_song_keys", "banned_artists",
                "banned_title_keywords", "blocked_regions", "allow_instrumental",
                "custom_prompt",
            ):
                if field in rule_data:
                    setattr(rule, field, rule_data[field])
            rule.updated_by = request.user
            rule.save()
        return Response(self._payload(season))


class AdminSeasonActionView(APIView):
    permission_classes = [CanManageSong]

    def post(self, request):
        serializer = SeasonActionInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        action = serializer.validated_data["action"]
        season = _season()
        if season is None:
            return Response({"detail": "当前没有进行中的学期"}, status=400)
        if action == "archive":
            season.status = SongSeason.STATUS_ARCHIVED
            season.save(update_fields=["status", "updated_at"])
        elif action == "activate":
            SongSeason.objects.exclude(pk=season.pk).filter(
                status=SongSeason.STATUS_ACTIVE,
            ).update(status=SongSeason.STATUS_ARCHIVED)
            season.status = SongSeason.STATUS_ACTIVE
            season.save(update_fields=["status", "updated_at"])
        lifecycle.audit(season, request.user, f"season_{action}", target_type="season", target_id=season.pk)
        return Response({"season": _season_payload(season)})


class AdminReviewQueueView(APIView):
    permission_classes = [CanReviewSong]

    def get(self, request):
        season = _season()
        if season is None:
            return Response({"results": [], "count": 0})
        # 线程被杀 / 进程重启导致 ai_pending 卡住：超过 10 分钟转人工。
        cutoff = timezone.now() - timedelta(minutes=10)
        SongSubmission.objects.filter(
            season=season,
            status=SongSubmission.STATUS_AI_PENDING,
            created_at__lt=cutoff,
        ).update(
            status=SongSubmission.STATUS_MANUAL_PENDING,
            ai_comment="AI 初审超时，已转人工审核",
            ai_checked_at=timezone.now(),
        )
        rows = (
            SongSubmission.objects.filter(
                season=season, status=SongSubmission.STATUS_MANUAL_PENDING,
            )
            .select_related("student__grade", "student__klass")
            .order_by("created_at", "id")
        )
        return Response({
            "count": rows.count(),
            "results": [_submission_payload(row, teacher=True) for row in rows],
        })


class AdminReviewDecisionView(APIView):
    permission_classes = [CanReviewSong]

    def post(self, request, pk: int):
        serializer = ReviewInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            submission = lifecycle.apply_review(
                pk, serializer.validated_data["action"],
                serializer.validated_data.get("note", ""), request.user,
            )
        except SongSubmission.DoesNotExist:
            return Response({"detail": "投稿不存在"}, status=404)
        except lifecycle.SongStateError as exc:
            return Response({"detail": str(exc)}, status=400)
        return Response({"submission": _submission_payload(submission, teacher=True)})


class AdminPoolView(APIView):
    permission_classes = [CanReviewSong]

    def get(self, request):
        season = _season()
        if season is None:
            return Response({"grades": [], "total": 0})
        rows = (
            SongSubmission.objects.filter(
                season=season, status=SongSubmission.STATUS_APPROVED,
            )
            .select_related("student__grade", "student__klass")
            .order_by("student__grade__sort", "student__klass__sort", "id")
        )
        return Response({
            "total": rows.count(),
            "results": [_submission_payload(row, teacher=True) for row in rows],
        })


class AdminWeekView(APIView):
    permission_classes = [CanManageSong]

    def get(self, request):
        season = _season()
        if season is None:
            return Response({"season": None, "draws": [], "carry": []})
        today = timezone.localdate()
        overview = draw_mod.week_overview(season, today)
        return Response({
            "season": _season_payload(season),
            "week": {
                "iso_year": overview["week"].iso_year,
                "iso_week": overview["week"].iso_week,
                "grade_order": overview["week"].grade_order,
            },
            "draws": [_draw_payload(row) for row in overview["draws"]],
            "carry": [_draw_payload(row) for row in overview["carry"]],
        })


class AdminRedrawView(APIView):
    permission_classes = [CanManageSong]

    def post(self, request, draw_id: int):
        try:
            row = draw_mod.teacher_redraw(draw_id, request.user)
        except SongDraw.DoesNotExist:
            return Response({"detail": "抽取记录不存在"}, status=404)
        except lifecycle.SongStateError as exc:
            return Response({"detail": str(exc)}, status=400)
        return Response({"draw": _draw_payload(row)})


class AdminStatsView(APIView):
    permission_classes = [CanManageSong]

    def get(self, request):
        season = _season()
        if season is None:
            return Response({"season": None})
        submissions = SongSubmission.objects.filter(season=season)
        by_status = list(submissions.values("status").annotate(count=Count("id")).order_by())
        played = submissions.filter(status=SongSubmission.STATUS_PLAYED).count()
        classes = SongClass.objects.filter(grade__season=season)
        covered = classes.filter(draws__status=SongDraw.STATUS_PLAYED).distinct().count()
        return Response({
            "season": _season_payload(season),
            "submissions": submissions.count(),
            "students": SongStudent.objects.filter(season=season).count(),
            "played": played,
            "classes": classes.count(),
            "covered_classes": covered,
            "by_status": by_status,
        })


# ---------------------------------------------------------------------------
# 广播室
# ---------------------------------------------------------------------------

class BroadcastTodayView(APIView):
    permission_classes = [CanBroadcastSong]

    def get(self, request):
        season = _season()
        if season is None:
            return Response({"season": None, "draws": []})
        today = timezone.localdate()
        rows = draw_mod.ensure_day(season, today)
        return Response({
            "season": _season_payload(season),
            "date": today.isoformat(),
            "running": season.is_running_on(today),
            "draws": [_draw_payload(row) for row in rows],
        })


class BroadcastDrawActionView(APIView):
    permission_classes = [CanBroadcastSong]

    def post(self, request, draw_id: int):
        serializer = DrawActionInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        action = serializer.validated_data["action"]
        try:
            if action == "played":
                row = lifecycle.mark_played(draw_id, request.user)
            else:
                row = lifecycle.mark_invalid(
                    draw_id, request.user, serializer.validated_data.get("note", ""),
                )
        except SongDraw.DoesNotExist:
            return Response({"detail": "抽取记录不存在"}, status=404)
        except lifecycle.SongStateError as exc:
            return Response({"detail": str(exc)}, status=400)
        return Response({"draw": _draw_payload(row)})


class BroadcastStopView(APIView):
    permission_classes = [CanBroadcastSong]

    def post(self, request):
        season = _season()
        if season is None:
            return Response({"detail": "当前没有进行中的学期"}, status=400)
        count = lifecycle.stop_day(season, timezone.localdate(), request.user)
        return Response({"count": count})
