"""风控评分层（2026-12-25 新风控系统 · 影子先行）。

设计定稿：``~/nanhui-design-drafts/2026-12-25-启发式风控研究报告-讨论.md`` §12。
- 键：IP 前缀（IPv4 ``/32``、IPv6 ``/64``，与 ``accounts.risk.ip_prefix`` 同款）。
- 信号按 1 小时桶累加：同一信号同一 prefix 每小时只记一次（防同一波刷满）。
- 类别内收益递减：同 category 只取最高分，其余 ×0.5；总分截断 0–100。
- 开关（后台「风控系统」→ RiskPolicy，默认全关）：
    ``risk_score_enabled``      — 评分总开关（关 = 信号不计分）
    ``risk_challenge_enabled``  — 分数到 challenge 档时出 PoW 挑战页
    ``risk_throttle_enabled``   — 分数到 throttle 档时回 429 + Retry-After
    ``risk_score_ban_enabled``  — 分数到 ban 档时写入封禁台账（score_gate，1h→6h→1d）并拦截
"""
from __future__ import annotations

import logging
import math
import time

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.utils import timezone

logger = logging.getLogger(__name__)

#: 1 小时滚动分（按小时桶）；桶过期即归零。
BUCKET_SECONDS = 3600
SCORE_TTL = 2 * BUCKET_SECONDS
HIST_TTL = 8 * 24 * 3600
SIGNAL_STAT_TTL = 30 * 24 * 3600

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
    "r6_ua_mismatch": ("token", 40),
    "write_burst": ("behavior", 25),
    "ballot_abuse": ("ballot", 35),
}

CATEGORIES = tuple(sorted({cat for cat, _ in SIGNALS.values()}))


def _policy():
    try:
        from common.policy import get_policy

        return get_policy()
    except Exception:  # pragma: no cover - 策略读不到 = 全关（宁可少拦）
        return None


def enabled() -> bool:
    """评分系统总开关（后台「风控系统」→ risk_score_enabled）。关 = 信号不计分。"""
    policy = _policy()
    return bool(getattr(policy, "risk_score_enabled", False)) if policy else False


def request_actions() -> tuple[bool, bool, bool]:
    """Read the challenge, throttle and ban switches from one policy snapshot."""
    policy = _policy()
    if not policy or not policy.risk_score_enabled:
        return False, False, False
    return policy.risk_challenge_enabled, policy.risk_throttle_enabled, policy.risk_score_ban_enabled


def challenge_enabled() -> bool:
    """真要出挑战页。必须先开评分总开关。"""
    return enabled() and bool(getattr(_policy(), "risk_challenge_enabled", False))


def throttle_enabled() -> bool:
    """评分到 throttle 档（80–99）时启用真实限流（每分钟 N 次，超出 429）。必须先开评分总开关。"""
    return enabled() and bool(getattr(_policy(), "risk_throttle_enabled", False))


def throttle_rpm() -> int:
    """throttle 档每分钟允许的匿名非豁免请求数（后台 RiskPolicy.risk_throttle_rpm，默认 60）。"""
    policy = _policy()
    try:
        return max(1, min(600, int(getattr(policy, "risk_throttle_rpm", 60) or 60)))
    except Exception:  # pragma: no cover
        return 60


#: throttle 档限流窗口：1 分钟固定窗口（按 epoch 分钟切桶，窗口内计数）。
THROTTLE_WINDOW = 60


def throttle_allowed(prefix: str, now: float | None = None) -> bool:
    """throttle 档真实限流：同一前缀每分钟最多 ``throttle_rpm()`` 次。

    固定窗口计数（key = 当前分钟 + 前缀）；缓存故障 fail-open（返回 True）。
    """
    if not prefix:
        return True
    t = time.time() if now is None else now
    window = int(t // THROTTLE_WINDOW)
    key = f"rk:thr:{window}:{prefix}"
    try:
        cache.add(key, 0, timeout=2 * THROTTLE_WINDOW)
        count = int(cache.incr(key) or 0)
    except Exception:  # pragma: no cover - 缓存故障放行
        return True
    return count <= throttle_rpm()


def throttle_window_retry_after(now: float | None = None) -> int:
    """距离当前限流分钟窗口结束的秒数（1–60）。"""
    t = time.time() if now is None else now
    return max(1, int(THROTTLE_WINDOW - (t % THROTTLE_WINDOW)))


def score_ban_enabled() -> bool:
    """评分到 ban 档（≥100）启用读取封禁台账 block。必须先开评分总开关。"""
    return enabled() and bool(getattr(_policy(), "risk_score_ban_enabled", False))


def _bucket(now: float | None = None) -> int:
    return int((now if now is not None else time.time()) // BUCKET_SECONDS)


def _day() -> str:
    # 与 risk_common 写入和 risk_report 聚合使用同一日界，避免宿主时区不同导致跨日漏计。
    return timezone.localdate().strftime("%Y%m%d")


def _max_key(bucket: int, prefix: str, cat: str) -> str:
    return f"rk:sc:max:{bucket}:{prefix}:{cat}"


def _sum_key(bucket: int, prefix: str, cat: str) -> str:
    return f"rk:sc:sum:{bucket}:{prefix}:{cat}"


def _hist_key(score: int) -> str:
    # 分数直方图：每 10 分一个桶（0–9 → 0；10–19 → 10；…）
    return f"rk:hist:{_day()}:score:{(score // 10) * 10}"


def intel_adjust_key(bucket: int, prefix: str) -> str:
    return f"rk:sc:intel:{bucket}:{prefix}"


def intel_done_key(bucket: int, prefix: str) -> str:
    return f"rk:sc:intel_done:{bucket}:{prefix}"


def intel_meta_key(bucket: int, prefix: str) -> str:
    return f"rk:sc:intel_meta:{bucket}:{prefix}"


def intel_adjustment(prefix: str, *, bucket: int | None = None) -> int:
    """当前小时桶里观察期情报给出的加减分（没有返回 0；缓存故障返回 0）。"""
    if not prefix:
        return 0
    b = _bucket() if bucket is None else int(bucket)
    try:
        return int(cache.get(intel_adjust_key(b, prefix)) or 0)
    except Exception:  # pragma: no cover
        return 0


def _signal_tags_key(bucket: int, prefix: str) -> str:
    return f"rk:sc:sigs:{bucket}:{prefix}"


def get_signal_tags(prefix: str, *, bucket: int | None = None) -> list[str]:
    if not prefix:
        return []
    b = _bucket() if bucket is None else int(bucket)
    try:
        value = cache.get(_signal_tags_key(b, prefix))
    except Exception:  # pragma: no cover
        return []
    if not isinstance(value, list):
        return []
    return [str(x) for x in value if isinstance(x, str)]


def add_signal_tag(prefix: str, signal: str, *, bucket: int | None = None) -> list[str]:
    """把附加信号名（如 intel_adjust）挂到该前缀当前桶的 signals 列表。"""
    if not prefix or not signal:
        return []
    b = _bucket() if bucket is None else int(bucket)
    tags = get_signal_tags(prefix, bucket=b)
    if signal not in tags:
        tags.append(signal)
        try:
            cache.set(_signal_tags_key(b, prefix), tags, timeout=SCORE_TTL)
        except Exception:  # pragma: no cover
            pass
    return tags


def note_signal(prefix: str, signal: str, *, points: int | None = None) -> int:
    """记一枚信号，返回当前分数（缓存故障返回 0，绝不抛）。"""
    if not prefix or not enabled():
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
        sk = f"rk:sig:{_day()}:{signal}"
        cache.add(sk, 0, timeout=SIGNAL_STAT_TTL)
        cache.incr(sk)
    except Exception:  # pragma: no cover
        pass
    try:
        mx = cache.get(_max_key(bucket, prefix, cat))
        if mx is None or pts > int(mx):
            cache.set(_max_key(bucket, prefix, cat), pts, SCORE_TTL)
        cache.add(_sum_key(bucket, prefix, cat), 0, timeout=SCORE_TTL)
        cache.incr(_sum_key(bucket, prefix, cat), pts)
    except Exception:  # pragma: no cover
        logger.exception("risk_score 写分失败 prefix=%s signal=%s", prefix, signal)
    signals_seen: list[str] = [signal]
    try:
        siglist_key = f"rk:sc:sigs:{bucket}:{prefix}"
        cached_sigs = cache.get(siglist_key)
        if isinstance(cached_sigs, list):
            signals_seen = [str(x) for x in cached_sigs if isinstance(x, str)]
        if signal not in signals_seen:
            signals_seen.append(signal)
        cache.set(siglist_key, signals_seen, SCORE_TTL)
    except Exception:  # pragma: no cover
        signals_seen = [signal]
    score = score_of(prefix)
    band = band_of(score)
    try:
        cache.add(_hist_key(score), 0, timeout=HIST_TTL)
        cache.incr(_hist_key(score))
    except Exception:  # pragma: no cover
        pass
    # 历史落库：每个前缀 × 小时桶一条快照 + 逐条加分记录（失败不影响计分）。
    try:
        from riskboard.score_store import record_score_event, record_score_snapshot

        record_score_snapshot(
            prefix=prefix, bucket_epoch=bucket, score=score, band=band,
            categories=score_categories(prefix, bucket=bucket), signals=signals_seen,
        )
        record_score_event(
            prefix=prefix, signal=signal, category=cat, points=pts,
            score=score, band=band,
        )
    except Exception:  # pragma: no cover
        logger.exception("risk_score 历史快照记录异常 prefix=%s", prefix)
    # 情报查询：观察档（30–59）直接查一次；更高档位（≥60）按概率查（可配置）。
    try:
        from accounts import observe_intel

        if score >= BAND_CHALLENGE:
            observe_intel.schedule_high_band(prefix)
        elif score >= BAND_OBSERVE:
            # 已有缓存情报则立即套用（异步查询回来的则在自己线程里套用）
            observe_intel.apply_observe_intel(prefix)
            observe_intel.schedule(prefix)
            score = score_of(prefix)
    except Exception:  # pragma: no cover
        pass
    return score


def _category_points(mx: int, sm: int) -> float:
    """同类别得分：最高一条全额 + 其余折半。"""
    return mx + 0.5 * max(0, sm - mx)


def _clamp_score(total: float) -> int:
    """把总分截断到 0..MAX_SCORE 并取整。"""
    return int(max(0, min(MAX_SCORE, round(total))))


def score_of(prefix: str, *, bucket: int | None = None) -> int:
    """某 IP 前缀当前（1 小时桶）的总分：Σ(类别最高 + 其余 ×0.5)，截断 0–100。"""
    if not prefix:
        return 0
    b = _bucket() if bucket is None else bucket
    keys = [(_max_key(b, prefix, category), _sum_key(b, prefix, category)) for category in CATEGORIES]
    adj_key = intel_adjust_key(b, prefix)
    try:
        values = cache.get_many([key for pair in keys for key in pair] + [adj_key])
    except Exception:  # pragma: no cover
        return 0
    total = 0.0
    for max_key, sum_key in keys:
        mx = int(values.get(max_key) or 0)
        sm = int(values.get(sum_key) or 0)
        if mx <= 0:
            continue
        total += _category_points(mx, sm)
    total += int(values.get(adj_key) or 0)
    return _clamp_score(total)


def score_categories(prefix: str, *, bucket: int | None = None) -> list[dict]:
    """某前缀当前桶的分类计分明细（与 ``active_scores`` 同口径，给历史快照用）。"""
    if not prefix:
        return []
    b = _bucket() if bucket is None else int(bucket)
    cats: list[dict] = []
    for cat in CATEGORIES:
        try:
            mx = int(cache.get(_max_key(b, prefix, cat)) or 0)
            sm = int(cache.get(_sum_key(b, prefix, cat)) or 0)
        except Exception:  # pragma: no cover
            continue
        if mx <= 0:
            continue
        pts = _category_points(mx, sm)
        cats.append({"cat": cat, "max": mx, "sum": sm, "points": round(pts, 1)})
    adj = intel_adjustment(prefix, bucket=b)
    if adj:
        cats.append({"cat": "intel", "max": adj, "sum": adj, "points": float(adj)})
    return cats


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


# ---------------------------------------------------------------------------
# 后台「评分状态」页枚举：当前小时桶里每个 IP 前缀 → 分数 / 分档 / 信号
# ---------------------------------------------------------------------------


def _cache_backend():
    try:
        from django.core.cache import caches

        return caches["default"]
    except Exception:  # pragma: no cover
        return None


def _iter_cache_keys(pattern: str) -> list[str]:
    """列出缓存里匹配通配符 ``pattern`` 的完整 key（含缓存前缀）。

    Redis 后端走底层 SCAN（不阻塞）；LocMem（本地/测试）直接看内部 dict。
    仅用于后台只读展示——任何异常返回 []。
    """
    backend = _cache_backend()
    if backend is None:
        return []
    try:
        full_pattern = backend.make_key(pattern)
        raw = getattr(backend, "_cache", None)
        if raw is not None and hasattr(raw, "get_client"):
            client = raw.get_client()
            keys = []
            for k in client.scan_iter(match=full_pattern, count=500):
                keys.append(k.decode("utf-8", "replace") if isinstance(k, bytes) else str(k))
            return keys
        store = getattr(backend, "_cache", None)
        if isinstance(store, dict):
            import fnmatch

            return [k for k in list(store.keys()) if fnmatch.fnmatch(k, full_pattern)]
    except Exception:  # pragma: no cover - 缓存故障只显示空
        return []
    return []


def _strip_cache_prefix(full_key: str, backend=None) -> str:
    prefix = ""
    try:
        b = backend or _cache_backend()
        if b is not None:
            prefix = str(b.make_key(""))
    except Exception:  # pragma: no cover
        prefix = ""
    return full_key[len(prefix):] if prefix and full_key.startswith(prefix) else full_key


def active_scores(bucket: int | None = None, limit: int = 500) -> list[dict]:
    """当前小时桶里有分的 IP 前缀（按分数降序）。

    每项：``{"prefix", "score", "band", "categories": [{"cat","max","sum","points"}],
    "signals": [signal, ...]}``；只读，给后台「评分状态」页用。上限 ``limit`` 个前缀。
    """
    import re

    b = _bucket() if bucket is None else int(bucket)
    backend = _cache_backend()
    maxes: dict[str, dict[str, int]] = {}
    sums: dict[str, dict[str, int]] = {}
    flags: dict[str, list[str]] = {}
    intel_adj: dict[str, int] = {}

    max_re = re.compile(rf"^rk:sc:max:{b}:(.+):([a-z_]+)$")
    sum_re = re.compile(rf"^rk:sc:sum:{b}:(.+):([a-z_]+)$")
    once_re = re.compile(rf"^rk:sc:once:{b}:(.+):([a-z0-9_]+)$")
    intel_re = re.compile(rf"^rk:sc:intel:{b}:(.+)$")

    def _val(logical: str) -> int:
        try:
            return int(cache.get(logical) or 0)
        except Exception:  # pragma: no cover
            return 0

    for raw in _iter_cache_keys(f"rk:sc:max:{b}:*"):
        logical = _strip_cache_prefix(raw, backend)
        m = max_re.match(logical)
        if not m:
            continue
        prefix, cat = m.group(1), m.group(2)
        v = _val(logical)
        if v > 0:
            maxes.setdefault(prefix, {})[cat] = v

    for raw in _iter_cache_keys(f"rk:sc:sum:{b}:*"):
        logical = _strip_cache_prefix(raw, backend)
        m = sum_re.match(logical)
        if not m:
            continue
        prefix, cat = m.group(1), m.group(2)
        sums.setdefault(prefix, {})[cat] = _val(logical)

    for raw in _iter_cache_keys(f"rk:sc:once:{b}:*"):
        logical = _strip_cache_prefix(raw, backend)
        m = once_re.match(logical)
        if not m:
            continue
        prefix, signal = m.group(1), m.group(2)
        flags.setdefault(prefix, []).append(signal)

    for raw in _iter_cache_keys(f"rk:sc:intel:{b}:*"):
        logical = _strip_cache_prefix(raw, backend)
        m = intel_re.match(logical)
        if not m:
            continue
        prefix = m.group(1)
        v = _val(logical)
        if v:
            intel_adj[prefix] = v

    rows: list[dict] = []
    for prefix in sorted(set(maxes) | set(intel_adj)):
        cat_max = maxes.get(prefix, {})
        total = 0.0
        cats = []
        for cat in sorted(cat_max):
            mx = cat_max[cat]
            sm = sums.get(prefix, {}).get(cat, mx)
            pts = _category_points(mx, sm)
            total += pts
            cats.append({"cat": cat, "max": mx, "sum": sm, "points": round(pts, 1)})
        adj = intel_adj.get(prefix, 0)
        if adj:
            total += adj
            cats.append({"cat": "intel", "max": adj, "sum": adj, "points": float(adj)})
        score = _clamp_score(total)
        signals = sorted(flags.get(prefix, []))
        if adj and "intel_adjust" not in signals:
            signals.append("intel_adjust")
        rows.append(
            {
                "prefix": prefix,
                "score": score,
                "band": band_of(score),
                "categories": cats,
                "signals": signals,
            }
        )
    rows.sort(key=lambda r: (-r["score"], r["prefix"]))
    return rows[: max(1, int(limit))]


def day_signal_counts(day: str | None = None) -> dict[str, int]:
    """某天（默认今天）各信号触发次数（``rk:sig:{day}:{signal}``），降序。"""
    d = day or _day()
    backend = _cache_backend()
    head = f"rk:sig:{d}:"
    out: dict[str, int] = {}
    for raw in _iter_cache_keys(f"{head}*"):
        logical = _strip_cache_prefix(raw, backend)
        if not logical.startswith(head):
            continue
        name = logical[len(head):]
        try:
            val = int(cache.get(logical) or 0)
        except Exception:  # pragma: no cover
            val = 0
        if val:
            out[name] = val
    return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))


# ---------------------------------------------------------------------------
# 自学习取数：直方图分位数定阈建议 / 信号罕见度 / 挑战通过率（2026-12-25 §11）
# ---------------------------------------------------------------------------


def _daily_hist_day(day: str) -> dict[int, int]:
    out: dict[int, int] = {}
    for lower in range(0, 101, 10):
        try:
            val = cache.get(f"rk:hist:{day}:score:{lower}")
        except Exception:  # pragma: no cover
            val = None
        if val:
            out[lower] = int(val)
    return out


def score_distribution(days: int = 7) -> dict[int, int]:
    """最近 N 天合并分数直方图 {桶下界: 次数}。"""
    from datetime import timedelta

    out: dict[int, int] = {}
    today = timezone.localdate()
    for offset in range(max(1, int(days))):
        day = (today - timedelta(days=offset)).strftime("%Y%m%d")
        for lower, n in _daily_hist_day(day).items():
            out[lower] = out.get(lower, 0) + n
    return out


def _quantile(dist: dict[int, int], total: int, p: float) -> int:
    target = total * p
    acc = 0
    ordered = sorted(dist)
    for lower in ordered:
        acc += dist[lower]
        if acc >= target:
            return lower
    return ordered[-1] if ordered else 0


def threshold_hints(days: int = 7) -> dict:
    """分位数定阈建议（只给建议，不自动生效；人工确认后改常量）。

    - 样本 < 200 时不给建议（噪声大）；
    - 目标 = 周级 p99.9 × 1.25 安全系数，相对当前 BAND_CHALLENGE 限 ±30%；
    - 下限不低于 BAND_OBSERVE（防止阈值跌到明显安全区）。
    """
    dist = score_distribution(days)
    total = sum(dist.values())
    hint: dict = {"samples": total, "p95": None, "p99": None, "p999": None, "suggested_challenge": None}
    if total < 200 or not dist:
        return hint
    p95 = _quantile(dist, total, 0.95)
    p99 = _quantile(dist, total, 0.99)
    p999 = _quantile(dist, total, 0.999)
    hint.update(p95=p95, p99=p99, p999=p999)
    if p999 > 0:
        raw = round(p999 * 1.25)
        lo = round(BAND_CHALLENGE * 0.7)
        hi = round(BAND_CHALLENGE * 1.3)
        hint["suggested_challenge"] = max(BAND_OBSERVE, lo, min(hi, raw))
    return hint


def signal_rarity(signal: str, days: int = 28) -> float | None:
    """信号罕见度 = -log10(信号次数 / 同期请求数)；样本不足返回 None。

    罕见度越高越像「真异常」；每日只记 8 天前开始的信号日计数（TTL 30 天）。
    """
    from datetime import timedelta

    today = timezone.localdate()
    signal_count = 0
    requests = 0
    for offset in range(max(1, int(days))):
        day = (today - timedelta(days=offset)).strftime("%Y%m%d")
        try:
            signal_count += int(cache.get(f"rk:sig:{day}:{signal}") or 0)
            requests += int(cache.get(f"rk:stat:{day}:requests") or 0)
        except Exception:  # pragma: no cover
            continue
    if not signal_count or not requests:
        return None
    return round(-math.log10(max(signal_count / requests, 1e-9)), 2)


def challenge_stats(days: int = 7) -> dict:
    """挑战反馈闭环：展示 / 通过 / 通过率（通过率异常低≈误伤，过高≈可能形同虚设）。"""
    from datetime import timedelta

    today = timezone.localdate()
    shown = passed = 0
    for offset in range(max(1, int(days))):
        day = (today - timedelta(days=offset)).strftime("%Y%m%d")
        try:
            shown += int(cache.get(f"rk:stat:{day}:challenge_shown") or 0)
            passed += int(cache.get(f"rk:stat:{day}:challenge_pass") or 0)
        except Exception:  # pragma: no cover
            continue
    rate = round(passed / shown, 3) if shown else None
    return {"shown": shown, "passed": passed, "pass_rate": rate}


# ---------------------------------------------------------------------------
# throttle 档响应：429 + Retry-After（到当前小时桶结束，最多 1 小时）
# ---------------------------------------------------------------------------

def retry_after_seconds(now: float | None = None) -> int:
    """距离当前小时桶结束的秒数（评分桶以 1 小时为周期，换桶后分数自然回落）。"""
    t = time.time() if now is None else now
    return max(1, int(BUCKET_SECONDS - (t % BUCKET_SECONDS)))


def throttled_response(request, prefix: str = "", retry_after: int | None = None):
    """throttle 档限流触发的 429 响应：JSON（API）或短 HTML（导航），带 Retry-After。

    ``retry_after`` 默认取到当前小时桶结束（旧行为）；真实限流传分钟窗口的剩余秒数。
    """
    retry = retry_after_seconds() if retry_after is None else max(1, int(retry_after))
    accept = ""
    try:
        accept = request.headers.get("Accept", "") or ""
    except Exception:  # pragma: no cover
        pass
    if "text/html" in accept:
        from django.shortcuts import render

        from common.gate_pages import wait_text

        context = {
            "prefix": prefix or "",
            "minutes": max(1, retry // 60),
            "retry_seconds": retry,
            "wait_text": wait_text(retry),
        }
        resp = render(request, "accounts/gate/throttled.html", context, status=429)
    else:
        resp = JsonResponse(
            {
                "detail": "请求过于频繁，请稍后重试。",
                "reason": "risk_throttled",
                "retry_after": retry,
            },
            status=429,
        )
    resp["Retry-After"] = str(retry)
    return resp
