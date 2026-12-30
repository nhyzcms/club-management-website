"""配置快照：保存前留一份，支持「撤销上次保存」。"""
from __future__ import annotations

from datetime import date

from django.db import transaction

from . import lifecycle, services
from .defaults import RULE_FIELDS
from common.api_errors import PublicValueError

from .models import (
    SongAIConfig,
    SongClass,
    SongConfigSnapshot,
    SongGrade,
    SongRule,
    SongSeason,
)

SEASON_LIMIT = 20
AI_LIMIT = 10


def _rule_values(rule) -> dict:
    return {field: getattr(rule, field) for field in RULE_FIELDS}


def _season_state(season: SongSeason) -> dict:
    return {
        "season": {
            "id": season.pk,
            "name": season.name,
            "start_date": season.start_date.isoformat(),
            "end_date": season.end_date.isoformat(),
            "run_weekdays": list(season.run_weekdays or []),
            "queue_target_size": season.queue_target_size,
            "status": season.status,
        },
        "grades": [
            {
                "key": grade.key,
                "label": grade.label,
                "sort": grade.sort,
                "active": grade.active,
                "classes": [
                    {"name": klass.name, "sort": klass.sort, "active": klass.active}
                    for klass in grade.classes.order_by("sort", "id")
                ],
            }
            for grade in season.grades.order_by("sort", "id")
        ],
        "rule": _rule_values(services.ensure_rule(season)),
    }


def _trim(kind: str, season) -> None:
    limit = AI_LIMIT if kind == SongConfigSnapshot.KIND_AI else SEASON_LIMIT
    qs = SongConfigSnapshot.objects.filter(kind=kind, season=season).order_by("-created_at", "-id")
    extra = list(qs.values_list("id", flat=True)[limit:])
    if extra:
        SongConfigSnapshot.objects.filter(id__in=extra).delete()


def snapshot_season(season: SongSeason, actor) -> SongConfigSnapshot:
    snapshot = SongConfigSnapshot.objects.create(
        kind=SongConfigSnapshot.KIND_SEASON,
        season=season,
        payload=_season_state(season),
        actor=actor,
    )
    _trim(SongConfigSnapshot.KIND_SEASON, season)
    return snapshot


def snapshot_ai(actor) -> SongConfigSnapshot | None:
    cfg = SongAIConfig.load()
    if cfg is None:
        return None
    snapshot = SongConfigSnapshot.objects.create(
        kind=SongConfigSnapshot.KIND_AI,
        season=None,
        payload={
            "enabled": cfg.enabled,
            "base_url": cfg.base_url,
            # 快照不存明文 Key：撤销配置只恢复连接参数，不把旧 Key 写回/留存。
            "api_key_set": bool(cfg.api_key),
            "model": cfg.model,
            "extra_headers": cfg.extra_headers or {},
            "timeout_seconds": cfg.timeout_seconds,
            "temperature": float(cfg.temperature or 0),
            "prompt_prefix": cfg.prompt_prefix or "",
            "search_provider": cfg.search_provider or "",
            # 搜索 Key 同 api_key：快照只记「是否设置过」，不存明文。
            "search_api_key_set": bool(cfg.search_api_key),
            "search_base_url": cfg.search_base_url or "",
            "search_max_results": int(cfg.search_max_results or 5),
            "agent_max_steps": int(cfg.agent_max_steps or 6),
        },
        actor=actor,
    )
    _trim(SongConfigSnapshot.KIND_AI, None)
    return snapshot


def has_snapshot(kind: str, season=None) -> bool:
    return SongConfigSnapshot.objects.filter(kind=kind, season=season).exists()


def latest_snapshot(kind: str, season=None) -> SongConfigSnapshot | None:
    return (
        SongConfigSnapshot.objects.filter(kind=kind, season=season)
        .order_by("-created_at", "-id")
        .first()
    )


def restore_season(snapshot: SongConfigSnapshot, actor) -> SongSeason:
    """把学期配置恢复到快照；不删除现有年级 / 班级，只改启用状态。"""
    season = snapshot.season
    if season is None:
        raise PublicValueError("快照没有关联学期")
    data = snapshot.payload or {}
    season_data = data.get("season") or {}
    with transaction.atomic():
        season = SongSeason.objects.select_for_update(no_key=True).get(pk=season.pk)
        previously_active_grades = set(season.grades.filter(active=True).values_list("pk", flat=True))
        previously_active_classes = set(
            SongClass.objects.filter(grade__season=season, active=True).values_list("pk", flat=True)
        )
        for field in ("name",):
            if season_data.get(field):
                setattr(season, field, season_data[field])
        if season_data.get("start_date"):
            season.start_date = date.fromisoformat(season_data["start_date"])
        if season_data.get("end_date"):
            season.end_date = date.fromisoformat(season_data["end_date"])
        if "run_weekdays" in season_data:
            season.run_weekdays = list(season_data["run_weekdays"] or [])
        if "queue_target_size" in season_data:
            season.queue_target_size = season_data["queue_target_size"]
        target_status = season_data.get("status")
        if target_status == SongSeason.STATUS_ACTIVE:
            SongSeason.objects.filter(status=SongSeason.STATUS_ACTIVE).exclude(pk=season.pk).update(
                status=SongSeason.STATUS_ARCHIVED,
            )
        if target_status:
            season.status = target_status
        season.save(update_fields=[
            "name", "start_date", "end_date", "run_weekdays", "queue_target_size", "status", "updated_at",
        ])

        desired_keys = set()
        for grade_data in data.get("grades") or []:
            key = grade_data.get("key")
            if not key:
                continue
            desired_keys.add(key)
            grade, _ = SongGrade.objects.update_or_create(
                season=season, key=key,
                defaults={
                    "label": grade_data.get("label", key),
                    "sort": grade_data.get("sort", 0),
                    "active": grade_data.get("active", True),
                },
            )
            desired_classes = set()
            for class_data in grade_data.get("classes") or []:
                name = class_data.get("name")
                if not name:
                    continue
                desired_classes.add(name)
                SongClass.objects.update_or_create(
                    grade=grade, name=name,
                    defaults={
                        "sort": class_data.get("sort", 0),
                        "active": class_data.get("active", True),
                    },
                )
            SongClass.objects.filter(grade=grade).exclude(name__in=desired_classes).update(active=False)
        SongGrade.objects.filter(season=season).exclude(key__in=desired_keys).update(active=False)

        from . import queue

        queue.on_structure_changed(
            season, actor=actor,
            deactivated_grade_ids=season.grades.filter(
                pk__in=previously_active_grades, active=False,
            ).values_list("pk", flat=True),
            deactivated_class_ids=SongClass.objects.filter(
                pk__in=previously_active_classes, active=False,
            ).values_list("pk", flat=True),
        )

        rule = services.ensure_rule(season)
        rule_data = data.get("rule") or {}
        for field in RULE_FIELDS:
            if field in rule_data:
                setattr(rule, field, rule_data[field])
        rule.updated_by = actor
        rule.save()
        lifecycle.audit(
            season, actor, "config_restore",
            target_type="snapshot", target_id=snapshot.pk,
            detail={"kind": SongConfigSnapshot.KIND_SEASON},
        )
        snapshot.delete()
    return season


def restore_ai(snapshot: SongConfigSnapshot, actor) -> SongAIConfig:
    cfg = SongAIConfig.load() or SongAIConfig()
    data = snapshot.payload or {}
    with transaction.atomic():
        for field in (
            "enabled", "base_url", "model", "extra_headers",
            "timeout_seconds", "temperature", "prompt_prefix",
            "search_provider", "search_base_url", "search_max_results",
            "agent_max_steps",
        ):
            if field in data:
                setattr(cfg, field, data[field])
        # 兼容旧快照：仍带 api_key 时才恢复；新快照不保存明文 Key。
        if data.get("api_key"):
            cfg.api_key = data["api_key"]
        cfg.save()
        lifecycle.audit(
            None, actor, "config_restore",
            target_type="snapshot", target_id=snapshot.pk,
            detail={"kind": SongConfigSnapshot.KIND_AI},
        )
        snapshot.delete()
    return cfg
