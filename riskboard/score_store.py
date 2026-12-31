"""评分历史快照落库（riskboard.ScoreSnapshot）。

只在每次新信号计分后调用；任何异常都吞掉（fail-open），绝不影响风控计分/请求。
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone as dt_timezone

from django.db import IntegrityError
from django.utils import timezone

from .models import ScoreEvent, ScoreSnapshot

logger = logging.getLogger(__name__)


def bucket_start_for(bucket_epoch: int) -> datetime:
    """把 ``time.time() // 3600`` 的小时桶号转成 aware datetime（UTC 整点）。"""
    return datetime.fromtimestamp(int(bucket_epoch) * 3600, tz=dt_timezone.utc)


def record_score_snapshot(
    prefix: str,
    bucket_epoch: int,
    *,
    score: int,
    band: str,
    categories: list | None = None,
    signals: list | None = None,
) -> ScoreSnapshot | None:
    """upsert 一个 (prefix, 小时桶) 快照；失败返回 None。"""
    prefix = str(prefix or "").strip()
    if not prefix:
        return None
    try:
        start = bucket_start_for(bucket_epoch)
        defaults = {
            "score": max(0, int(score)),
            "band": str(band or "allow")[:16],
            "categories": list(categories or []),
            "signals": [str(x) for x in (signals or [])],
        }
        try:
            obj, _ = ScoreSnapshot.objects.update_or_create(
                prefix=prefix, bucket_start=start, defaults=defaults,
            )
            return obj
        except IntegrityError:
            obj = ScoreSnapshot.objects.filter(prefix=prefix, bucket_start=start).first()
            if obj is None:
                return None
            for key, value in defaults.items():
                setattr(obj, key, value)
            obj.save(update_fields=[*defaults.keys(), "updated_at"])
            return obj
    except Exception:  # pragma: no cover - 落库失败不影响计分
        logger.exception("评分历史快照写入失败 prefix=%s", prefix)
        return None


def record_score_event(
    *, prefix: str, signal: str, category: str, points: int,
    score: int, band: str,
) -> ScoreEvent | None:
    """写一条逐条加分记录；失败返回 None（fail-open，不影响计分/请求）。"""
    prefix = str(prefix or "").strip()
    if not prefix:
        return None
    try:
        return ScoreEvent.objects.create(
            prefix=prefix,
            signal=str(signal or "")[:48],
            category=str(category or "")[:24],
            points=max(0, int(points)),
            score_after=max(0, int(score)),
            band=str(band or "allow")[:16],
        )
    except Exception:  # pragma: no cover - 落库失败不影响计分
        logger.exception("加分记录写入失败 prefix=%s signal=%s", prefix, signal)
        return None
