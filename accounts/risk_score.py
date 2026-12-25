"""风控评分层（2026-12-25 新风控系统 · 影子先行）。

设计定稿：``~/nanhui-design-drafts/2026-12-25-启发式风控研究报告-讨论.md`` §12。
- 键：IP 前缀（IPv4 ``/32``、IPv6 ``/64``，与 ``accounts.risk.ip_prefix`` 同款）。
- 信号按 1 小时桶累加：同一信号同一 prefix 每小时只记一次（防同一波刷满）。
- 类别内收益递减：同 category 只取最高分，其余 ×0.5；总分截断 0–100。
- 开关（env，默认关）：
    ``RISK_SCORE_ENABLED``      — 算分 + 记直方图（影子，不做任何处置）
    ``RISK_CHALLENGE_ENABLED``  — 分数到 challenge 档时真的出挑战页
"""
from __future__ import annotations

import logging
import time

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

#: 1 小时滚动分（按小时桶）；桶过期即归零。
BUCKET_SECONDS = 3600
SCORE_TTL = 2 * BUCKET_SECONDS
HIST_TTL = 8 * 24 * 3600

#: 分档阈值（定稿 v1 初始值；后续可挪 policy 调）。
BAND_OBSERVE = 30
BAND_CHALLENGE = 60
BAND_THROTTLE = 80
BAND_BAN = 100
MAX_SCORE = 100

#: 信号表：signal → (category, points)（§9.2 初始信号表）。
SIGNALS: dict[str, tuple[str, int]] = {
    "r1_scan": ("probe", 50),
    "r2_404_flood": ("probe", 40),
    "r404_distinct": ("probe", 30),
    "r3_login_spray": ("credential", 50),
    "login_fail_multi_ip": ("credential", 25),
    "new_token_burst": ("token", 20),
    "ip_hop": ("token", 30),
    "ua_mismatch": ("token", 60),
    "write_burst": ("behavior", 25),
    "ballot_abuse": ("ballot", 35),
}

CATEGORIES = tuple(sorted({cat for cat, _ in SIGNALS.values()}))


def enabled() -> bool:
    """影子开关：算了分也没有任何处置，只写统计。"""
    return bool(getattr(settings, "RISK_SCORE_ENABLED", False))


def challenge_enabled() -> bool:
    """真要出挑战页。必须先开 ``RISK_SCORE_ENABLED``。"""
    return bool(getattr(settings, "RISK_CHALLENGE_ENABLED", False)) and enabled()


def _bucket(now: float | None = None) -> int:
    return int((now if now is not None else time.time()) // BUCKET_SECONDS)


def _day() -> str:
    return time.strftime("%Y%m%d")


def _max_key(bucket: int, prefix: str, cat: str) -> str:
    return f"rk:sc:max:{bucket}:{prefix}:{cat}"


def _sum_key(bucket: int, prefix: str, cat: str) -> str:
    return f"rk:sc:sum:{bucket}:{prefix}:{cat}"


def _hist_key(score: int) -> str:
    # 分数直方图：每 10 分一个桶（0–9 → 0；10–19 → 10；…）
    return f"rk:hist:{_day()}:score:{(score // 10) * 10}"


def note_signal(prefix: str, signal: str, *, points: int | None = None) -> int:
    """记一枚信号，返回当前分数（缓存故障返回 0，绝不抛）。"""
    if not prefix:
        return 0
    cat, default_pts = SIGNALS.get(signal, ("misc", 10))
    pts = default_pts if points is None else int(points)
    bucket = _bucket()
    once_key = f"rk:sc:once:{bucket}:{prefix}:{signal}"
    try:
        if not cache.add(once_key, 1, timeout=SCORE_TTL):
            return score_of(prefix)  # 同一小时内已记过
    except Exception:  # pragma: no cover - 缓存故障只降级
        return 0
    try:
        mx = cache.get(_max_key(bucket, prefix, cat))
        if mx is None or pts > int(mx):
            cache.set(_max_key(bucket, prefix, cat), pts, SCORE_TTL)
        cache.add(_sum_key(bucket, prefix, cat), 0, timeout=SCORE_TTL)
        cache.incr(_sum_key(bucket, prefix, cat), pts)
    except Exception:  # pragma: no cover
        logger.exception("risk_score 写分失败 prefix=%s signal=%s", prefix, signal)
    score = score_of(prefix)
    try:
        cache.add(_hist_key(score), 0, timeout=HIST_TTL)
        cache.incr(_hist_key(score))
    except Exception:  # pragma: no cover
        pass
    return score


def score_of(prefix: str, *, bucket: int | None = None) -> int:
    """某 IP 前缀当前（1 小时桶）的总分：Σ(类别最高 + 其余 ×0.5)，截断 0–100。"""
    if not prefix:
        return 0
    b = _bucket() if bucket is None else bucket
    total = 0.0
    for cat in CATEGORIES:
        try:
            mx = cache.get(_max_key(b, prefix, cat)) or 0
            sm = cache.get(_sum_key(b, prefix, cat)) or 0
        except Exception:  # pragma: no cover
            return 0
        mx = int(mx)
        sm = int(sm)
        if mx <= 0:
            continue
        total += mx + 0.5 * max(0, sm - mx)
    return int(min(MAX_SCORE, round(total)))


def band_of(score: int) -> str:
    """分数 → 档位：allow / observe / challenge / throttle / ban。"""
    if score >= BAND_BAN:
        return "ban"
    if score >= BAND_THROTTLE:
        return "throttle"
    if score >= BAND_CHALLENGE:
        return "challenge"
    if score >= BAND_OBSERVE:
        return "observe"
    return "allow"


def histogram() -> dict[str, int]:
    """今日分数直方图 {桶下限: 计数}（``manage.py risk_report`` / 观察用）。"""
    out: dict[str, int] = {}
    for lower in range(0, 101, 10):
        try:
            val = cache.get(f"rk:hist:{_day()}:score:{lower}")
        except Exception:  # pragma: no cover
            val = None
        if val:
            out[str(lower)] = int(val)
    return out
