"""把观察到的 IP 情报落库（riskboard.ObservedIP）。"""
from __future__ import annotations

import logging

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import ObservedIP

logger = logging.getLogger(__name__)


def _clip(value, length: int) -> str:
    return str(value or "")[:length]


def _to_int(value) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _to_bool(value) -> bool | None:
    if value is None:
        return None
    return bool(value)


def _fields_from_intel(intel: dict) -> dict:
    intel = intel if isinstance(intel, dict) else {}
    asn = intel.get("asn") if isinstance(intel.get("asn"), dict) else {}
    country = intel.get("country") if isinstance(intel.get("country"), dict) else {}
    threat = intel.get("threat") if isinstance(intel.get("threat"), dict) else {}
    return {
        "intel": intel,
        "ip_type": _clip(intel.get("type"), 32),
        "asn_number": _to_int(asn.get("number")),
        "asn_name": _clip(asn.get("name") or asn.get("info"), 200),
        "country": _clip(country.get("name"), 80),
        "country_code": _clip(country.get("code"), 8),
        "region": _clip(intel.get("subdivision"), 80),
        "city": _clip(intel.get("city"), 80),
        "proxy_score": _to_int(intel.get("proxy_score")),
        "is_hosting": _to_bool(intel.get("is_hosting")),
        "threat_listed": bool(threat.get("listed")),
        "threat_level": _clip(threat.get("level"), 16),
    }


def _parse_when(value) -> object:
    if value is None:
        return None
    if isinstance(value, str):
        parsed = parse_datetime(value)
        if parsed is None:
            return None
        if timezone.is_naive(parsed):
            parsed = timezone.make_aware(parsed)
        return parsed
    return value


def record_observation(
    ip: str,
    intel: dict,
    *,
    source: str = ObservedIP.SOURCE_OBSERVE,
    prefix: str = "",
    seen_at=None,
    only_create: bool = False,
) -> ObservedIP | None:
    """写入或更新一条 IP 情报。

    - 同 IP 去重：新观察会更新最新情报、累加 ``seen_count`` / ``sources[source]``。
    - ``only_create`` 用于缓存回填：已有记录只跳过，不覆盖也不计数。
    - 任何异常都吞掉（返回 None），绝不影响风控/登录流程。
    """
    intel = intel if isinstance(intel, dict) else {}
    ip = str(ip or intel.get("ip") or "").strip()
    if not ip:
        return None
    source = _clip(source or ObservedIP.SOURCE_OBSERVE, 16)
    prefix = _clip(prefix, 80)
    fields = _fields_from_intel(intel)
    try:
        when = _parse_when(seen_at) or timezone.now()
        existing = ObservedIP.objects.filter(ip=ip).first()
        if existing is None:
            try:
                with transaction.atomic():
                    return ObservedIP.objects.create(
                        ip=ip, prefix=prefix, source=source, sources={source: 1},
                        seen_count=1, first_seen=when, last_seen=when, **fields,
                    )
            except IntegrityError:
                existing = ObservedIP.objects.filter(ip=ip).first()
                if existing is None:
                    return None
        if only_create:
            return existing
        sources = dict(existing.sources or {})
        sources[source] = int(sources.get(source, 0) or 0) + 1
        existing.prefix = prefix or existing.prefix
        existing.source = source
        existing.sources = sources
        existing.seen_count = int(existing.seen_count or 0) + 1
        if existing.first_seen and when < existing.first_seen:
            existing.first_seen = when
        if not existing.last_seen or when > existing.last_seen:
            existing.last_seen = when
        for key, value in fields.items():
            setattr(existing, key, value)
        existing.save(update_fields=[
            "prefix", "source", "sources", "seen_count", "first_seen", "last_seen",
            *fields.keys(),
        ])
        return existing
    except Exception:  # pragma: no cover - fail-open：落库失败不能影响主流程
        logger.exception("记录 IP 情报失败 ip=%s", ip)
        return None
