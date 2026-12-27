"""风控后台总览（只读）：给 Django admin「风控系统」变更页顶部的状态区喂数据。"""
from __future__ import annotations

from datetime import timedelta

from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from accounts.risk import STAT_KEY
from accounts.risk_rules import BAN_RULES

#: 每日计数（与 manage.py risk_report 同源，key = ``rk:stat:<日子>:<名>``）。
_BASE_METRICS = (
    ("requests", "请求"),
    ("not_found", "404"),
    ("scan_hit", "扫描路径"),
    ("login_spray", "撞库信号"),
    ("flag_token_burst", "发号爆发"),
    ("flag_ip_hop", "令牌跳 IP"),
    ("blocked", "已拦截"),
    ("challenge_shown", "挑战页"),
    ("challenge_pass", "挑战通过"),
    ("throttled", "限流 429"),
    ("intel_query", "观察情报查询"),
    ("intel_hit", "观察情报命中"),
    ("intel_fail", "观察情报失败"),
    ("write_burst", "写突发"),
)


def _stat(day: str, name: str) -> int:
    try:
        return int(cache.get(STAT_KEY.format(day=day, name=name)) or 0)
    except Exception:  # pragma: no cover - 缓存故障只显示 0
        return 0


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:  # pragma: no cover - 总览失败不能把后台页面搞 500
        return default


def collect(days: int = 7) -> dict:
    """汇总风控状态：今日/近 N 日计数、分数直方图、阈值建议、挑战反馈、封禁概况。"""
    from accounts import risk_score

    days = max(1, int(days))
    today = timezone.localdate()
    day_strs = [(today - timedelta(days=offset)).strftime("%Y%m%d") for offset in range(days)]
    today_str = today.strftime("%Y%m%d")

    metrics_meta = list(_BASE_METRICS) + [
        (rule.stat, f"封禁·{rule.label}") for rule in BAN_RULES.values()
    ]
    metrics = []
    for key, label in metrics_meta:
        metrics.append({
            "key": key,
            "label": label,
            "today": _stat(today_str, key),
            "week": sum(_stat(d, key) for d in day_strs),
        })

    today_of = {m["key"]: m["today"] for m in metrics}
    dist = _safe(lambda: risk_score.score_distribution(days), {}) or {}
    max_count = max(dist.values()) if dist else 0
    dist_rows = [
        {
            "bucket": bucket,
            "label": f"{bucket}–{bucket + 9}",
            "count": dist[bucket],
            "pct": round(dist[bucket] * 100 / max_count) if max_count else 0,
        }
        for bucket in sorted(dist)
    ]
    hints = _safe(lambda: risk_score.threshold_hints(days), {}) or {}
    challenge = _safe(lambda: risk_score.challenge_stats(days), {}) or {}
    if challenge.get("shown"):
        challenge["pass_pct"] = round(challenge["passed"] * 100 / challenge["shown"])

    from common.policy import get_policy

    policy = _safe(get_policy)
    score_on = bool(getattr(policy, "risk_score_enabled", False))
    challenge_on = score_on and bool(getattr(policy, "risk_challenge_enabled", False))
    throttle_on = score_on and bool(getattr(policy, "risk_throttle_enabled", False))
    score_ban_on = score_on and bool(getattr(policy, "risk_score_ban_enabled", False))
    throttle_rpm = int(getattr(policy, "risk_throttle_rpm", 60) or 60)

    bands = [
        {"name": "allow", "range": f"0–{risk_score.BAND_OBSERVE - 1}", "action": "放行", "enabled": True},
        {
            "name": "observe",
            "range": f"{risk_score.BAND_OBSERVE}–{risk_score.BAND_CHALLENGE - 1}",
            "action": "只观察（记分，不拦）",
            "enabled": True,
        },
        {
            "name": "challenge",
            "range": f"{risk_score.BAND_CHALLENGE}–{risk_score.BAND_THROTTLE - 1}",
            "action": "PoW 挑战页",
            "enabled": challenge_on,
        },
        {
            "name": "throttle",
            "range": f"{risk_score.BAND_THROTTLE}–{risk_score.BAND_BAN - 1}",
            "action": f"限流：每分钟 ≤{throttle_rpm} 次，超出 429",
            "enabled": throttle_on,
        },
        {
            "name": "ban",
            "range": f"≥{risk_score.BAND_BAN}",
            "action": "封禁（r9_score 阶梯）",
            "enabled": score_ban_on,
        },
    ]

    active_bans = 0
    recent_bans = []
    try:
        from accounts.models import RiskBan

        active_bans = RiskBan.objects.filter(
            status=RiskBan.STATUS_ACTIVE, expires_at__gt=timezone.now(),
        ).count()
        recent_bans = list(RiskBan.objects.order_by("-created_at")[:8])
    except Exception:  # pragma: no cover
        pass

    from accounts import observe_intel

    intel_status = _safe(observe_intel.status, {}) or {}

    return {
        "days": days,
        "today": today_str,
        "intel": intel_status,
        "score_enabled": score_on,
        "challenge_enabled": challenge_on,
        "throttle_enabled": throttle_on,
        "score_ban_enabled": score_ban_on,
        "challenge_mode": getattr(policy, "challenge_mode", "turnstile"),
        "difficulty": getattr(policy, "challenge_difficulty", 16),
        "metrics": metrics,
        "throttled_today": today_of.get("throttled", 0),
        "blocked_today": today_of.get("blocked", 0),
        "dist": dist_rows,
        "dist_total": sum(dist.values()) if dist else 0,
        "hints": hints,
        "challenge": challenge,
        "bands": bands,
        "active_bans": active_bans,
        "recent_bans": recent_bans,
        "ban_url": _safe(lambda: reverse("admin:accounts_riskban_changelist"), ""),
    }

def collect_scores(query: str = "", limit: int = 300) -> dict:
    """后台「评分状态」页：当前小时桶里每个 IP 前缀 → 分数 / 档位 / 信号。"""
    from accounts import observe_intel, risk_score

    rows = _safe(lambda: risk_score.active_scores(), []) or []
    total = len(rows)
    q = (query or "").strip().lower()
    if q:
        rows = [r for r in rows if q in r["prefix"].lower()]
    matched = len(rows)
    shown = rows[: max(1, int(limit))] if limit else rows
    for row in shown:
        row["intel"] = _safe(lambda p=row["prefix"]: observe_intel.get_intel(p), None)

    thresholds = [
        {"name": "allow", "range": f"0–{risk_score.BAND_OBSERVE - 1}", "action": "放行"},
        {"name": "observe", "range": f"{risk_score.BAND_OBSERVE}–{risk_score.BAND_CHALLENGE - 1}",
         "action": "观察（记分）"},
        {"name": "challenge", "range": f"{risk_score.BAND_CHALLENGE}–{risk_score.BAND_THROTTLE - 1}",
         "action": "PoW 挑战页"},
        {"name": "throttle", "range": f"{risk_score.BAND_THROTTLE}–{risk_score.BAND_BAN - 1}",
         "action": f"限流（每分钟 ≤{risk_score.throttle_rpm()} 次，超出 429）"},
        {"name": "ban", "range": f"≥{risk_score.BAND_BAN}", "action": "封禁（r9_score）"},
    ]
    signals_today = _safe(lambda: risk_score.day_signal_counts(), {}) or {}
    return {
        "bucket": _safe(lambda: risk_score._bucket(), 0),
        "seconds_left": _safe(lambda: risk_score.retry_after_seconds(), 0),
        "score_enabled": _safe(lambda: risk_score.enabled(), False),
        "rows": shown,
        "total": total,
        "matched": matched,
        "query": (query or "").strip(),
        "limit": limit,
        "truncated": matched > len(shown),
        "thresholds": thresholds,
        "signals_today": list(signals_today.items()),
        "hist": _safe(lambda: risk_score.histogram(), {}) or {},
    }


def collect_intel(query: str = "", ip_type: str = "", sort: str = "recent", limit: int = 300) -> dict:
    """后台「IP 情报」页：所有曾向 ipchaxun 查过情报的 IP + 按 API 返回字段的分布统计。"""
    from django.db.models import Count, F, Q, Sum

    from riskboard.models import ObservedIP

    base = ObservedIP.objects.all()
    qs = base
    q = (query or "").strip()
    if q:
        cond = (
            Q(ip__icontains=q)
            | Q(asn_name__icontains=q)
            | Q(country__icontains=q)
            | Q(region__icontains=q)
            | Q(city__icontains=q)
            | Q(ip_type__icontains=q)
        )
        if q.isdigit():
            cond |= Q(asn_number=int(q))
        qs = qs.filter(cond)
    if ip_type:
        qs = qs.filter(ip_type=ip_type)
    sort = sort if sort in ("recent", "risk", "seen", "first") else "recent"
    matched = qs.count()
    total = base.count()
    orders = {
        "recent": ("-last_seen",),
        "risk": (F("proxy_score").desc(nulls_last=True), "-last_seen"),
        "seen": ("-seen_count", "-last_seen"),
        "first": ("-first_seen",),
    }
    lim = max(1, int(limit or 300))
    rows = list(qs.order_by(*orders[sort])[:lim])

    today = timezone.localdate()
    hits = int(base.aggregate(v=Sum("seen_count"))["v"] or 0)
    types = list(
        base.exclude(ip_type="").values("ip_type").annotate(c=Count("id")).order_by("-c", "ip_type")[:8]
    )
    type_options = list(
        base.exclude(ip_type="").values_list("ip_type", flat=True).distinct().order_by("ip_type")
    )
    countries = list(
        base.exclude(country="").values("country").annotate(c=Count("id")).order_by("-c", "country")[:8]
    )
    asns = list(
        base.exclude(asn_number__isnull=True)
        .values("asn_number", "asn_name")
        .annotate(c=Count("id"))
        .order_by("-c", "asn_number")[:6]
    )
    levels = list(
        base.exclude(threat_level="")
        .values("threat_level")
        .annotate(c=Count("id"))
        .order_by("-c", "threat_level")
    )
    factor_counts: dict[str, int] = {}
    for obj in rows:
        intel = obj.intel if isinstance(obj.intel, dict) else {}
        for label in (intel.get("risk_factors") or [])[:8]:
            label = str(label)
            factor_counts[label] = factor_counts.get(label, 0) + 1
    factors = sorted(factor_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]

    return {
        "rows": rows,
        "total": total,
        "matched": matched,
        "query": q,
        "ip_type": ip_type or "",
        "sort": sort,
        "limit": lim,
        "truncated": matched > len(rows),
        "today_new": base.filter(first_seen__date=today).count(),
        "hits": hits,
        "hosting": base.filter(is_hosting=True).count(),
        "listed": base.filter(threat_listed=True).count(),
        "high_proxy": base.filter(proxy_score__gte=50).count(),
        "types": types,
        "type_options": type_options,
        "countries": countries,
        "asns": asns,
        "levels": levels,
        "factors": factors,
        "last_seen": base.order_by("-last_seen").values_list("last_seen", flat=True).first(),
    }
