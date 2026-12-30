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
    from django.db.models import Count, F, Max, Q, Sum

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
    orders = {
        "recent": ("-last_seen",),
        "risk": (F("proxy_score").desc(nulls_last=True), "-last_seen"),
        "seen": ("-seen_count", "-last_seen"),
        "first": ("-first_seen",),
    }
    lim = max(1, int(limit or 300))
    rows = list(qs.order_by(*orders[sort])[:lim])

    today = timezone.localdate()
    totals = base.aggregate(
        total=Count("pk"), today_new=Count("pk", filter=Q(first_seen__date=today)),
        hits=Sum("seen_count", default=0), hosting=Count("pk", filter=Q(is_hosting=True)),
        listed=Count("pk", filter=Q(threat_listed=True)), high_proxy=Count("pk", filter=Q(proxy_score__gte=50)),
        last_seen=Max("last_seen"),
    )
    matched = qs.count() if q or ip_type else totals["total"]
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
        **totals,
        "matched": matched,
        "query": q,
        "ip_type": ip_type or "",
        "sort": sort,
        "limit": lim,
        "truncated": matched > len(rows),
        "types": types,
        "type_options": type_options,
        "countries": countries,
        "asns": asns,
        "levels": levels,
        "factors": factors,
    }


def _snapshot_rollup(start_dt):
    from collections import Counter

    from django.db.models import Count, Max, Min
    from django.db.models.functions import TruncDate

    from accounts import risk_score
    from .models import ScoreSnapshot

    in_range = ScoreSnapshot.objects.filter(bucket_start__gte=start_dt)

    # 每日活跃 IP（按本地日期去重）与首次被打分 IP
    active_by_day = dict(
        in_range.order_by().annotate(day=TruncDate("bucket_start"))
        .values("day").annotate(total=Count("prefix", distinct=True)).values_list("day", "total")
    )
    prefix_stats = ScoreSnapshot.objects.order_by().values("prefix").annotate(
        first_bucket=Min("bucket_start"), max_score=Max("score"),
    ).values_list("prefix", "first_bucket", "max_score")
    new_by_day = Counter()
    band_counts = Counter()
    total_prefixes = 0
    top_score, top_prefix = 0, ""
    for prefix, first_bucket, score in prefix_stats.iterator(chunk_size=2000):
        new_by_day[timezone.localtime(first_bucket).date()] += 1
        score = int(score or 0)
        band_counts[risk_score.band_of(score)] += 1
        total_prefixes += 1
        if (score, prefix) > (top_score, top_prefix):
            top_score, top_prefix = score, prefix

    # 信号命中（按 前缀×小时桶 的快照计数）
    signal_counter: Counter = Counter()
    for sigs in in_range.values_list("signals", flat=True).iterator():
        if isinstance(sigs, list):
            for sig in sigs:
                signal_counter[str(sig)] += 1
    top_signals = sorted(signal_counter.items(), key=lambda kv: (-kv[1], kv[0]))[:8]

    return active_by_day, new_by_day, band_counts, total_prefixes, top_score, top_prefix, top_signals


def collect_stats(
    days=7, query: str = "", band: str = "", sort: str = "recent", page=1, page_size: int = 100,
) -> dict:
    """后台「风控统计」页：策略指标 / 多种图表数据 / 所有历史被打分 IP 查询。"""
    from collections import defaultdict
    from datetime import datetime, time as dt_time, timedelta

    from django.db.models import Count, F, Max, Min, OuterRef, Q, Subquery, Window
    from django.db.models.functions import RowNumber

    from accounts import risk_score
    from accounts.models import RiskBan
    from riskboard.models import ObservedIP, ScoreSnapshot
    from riskboard.score_store import bucket_start_for

    try:
        days = int(days)
    except (TypeError, ValueError):
        days = 7
    if days not in (7, 14, 30):
        days = 7
    band_order = ("allow", "observe", "challenge", "throttle", "ban")
    band_labels = {
        "allow": "放行 0–29", "observe": "观察 30–59", "challenge": "挑战 60–79",
        "throttle": "限流 80–99", "ban": "封禁 ≥100",
    }
    band_ranges = {"allow": (0, 29), "observe": (30, 59), "challenge": (60, 79),
                   "throttle": (80, 99), "ban": (100, 100)}

    today = timezone.localdate()
    now = timezone.now()
    day_list = [today - timedelta(days=offset) for offset in range(days - 1, -1, -1)]
    start_day = day_list[0]
    start_dt = timezone.make_aware(datetime.combine(start_day, dt_time.min))

    # 图表和历史汇总与列表分页/搜索无关，多个管理请求共享一次计算。
    last_snapshot_at = ScoreSnapshot.objects.order_by("-updated_at").values_list("updated_at", flat=True).first()
    rollup_key = f"riskboard:rollup:v1:{days}:{start_dt.isoformat()}"
    rollup = _safe(lambda: cache.get(rollup_key)) if last_snapshot_at else None
    if rollup is None:
        rollup = _snapshot_rollup(start_dt)
        if last_snapshot_at:
            _safe(lambda: cache.set(rollup_key, rollup, timeout=60))
    active_by_day, new_by_day, band_counts, total_prefixes, top_score, top_prefix, top_signals = rollup
    high_risk = sum(band_counts.get(b, 0) for b in ("challenge", "throttle", "ban"))

    # 近 7 天处置操作（来自 rk:stat 日计数，缓存保留约 8 天）
    ops_days = [today - timedelta(days=offset) for offset in range(6, -1, -1)]
    ops_labels = [f"{d:%m-%d}" for d in ops_days]

    def _series(metric: str) -> list[int]:
        return [_stat(d.strftime("%Y%m%d"), metric) for d in ops_days]

    charts = {
        "ops": {
            "labels": ops_labels,
            "datasets": [
                {"label": "挑战页展示", "data": _series("challenge_shown"), "color": "#2a6fb8"},
                {"label": "挑战通过", "data": _series("challenge_pass"), "color": "#2e9e5b"},
                {"label": "限流 429", "data": _series("throttled"), "color": "#d68a00"},
                {"label": "封禁拦截", "data": _series("blocked"), "color": "#c0392b"},
            ],
        },
        "daily": {
            "labels": [f"{d:%m-%d}" for d in day_list],
            "datasets": [
                {"label": "活跃被打分 IP", "data": [active_by_day.get(d, 0) for d in day_list], "color": "#2a6fb8"},
                {"label": "首次被打分 IP", "data": [new_by_day.get(d, 0) for d in day_list], "color": "#7c5cbf"},
            ],
        },
        "bands": {
            "labels": [band_labels[b] for b in band_order],
            "data": [band_counts.get(b, 0) for b in band_order],
            "colors": ["#8a94a6", "#2a6fb8", "#d68a00", "#c25e00", "#c0392b"],
        },
        "signals": {
            "labels": [name for name, _ in top_signals],
            "data": [count for _, count in top_signals],
        },
    }

    today_str = today.strftime("%Y%m%d")
    shown_today = _stat(today_str, "challenge_shown")
    passed_today = _stat(today_str, "challenge_pass")
    current_bucket_count = int(risk_score._bucket())
    active_now = (
        ScoreSnapshot.objects.filter(bucket_start=bucket_start_for(current_bucket_count))
        .values("prefix").distinct().count()
    )
    intel_counts = ObservedIP.objects.aggregate(
        intel_total=Count("pk"), intel_today=Count("pk", filter=Q(first_seen__date=today)),
    )
    cards = {
        "total_prefixes": total_prefixes,
        "active_now": active_now,
        "today_new": new_by_day.get(today, 0),
        "today_active": active_by_day.get(today, 0),
        "high_risk": high_risk,
        "top_prefix": top_prefix,
        "top_score": top_score,
        "active_bans": RiskBan.objects.filter(
            status=RiskBan.STATUS_ACTIVE, expires_at__gt=now,
        ).count(),
        **intel_counts,
        "shown_today": shown_today,
        "passed_today": passed_today,
        "pass_rate_today": round(passed_today * 100 / shown_today) if shown_today else None,
        "throttled_today": _stat(today_str, "throttled"),
        "blocked_today": _stat(today_str, "blocked"),
    }

    # ---- 所有被打分 IP（全量历史，分页 + 搜索 + 档位筛选 + 排序） ----
    latest = ScoreSnapshot.objects.filter(prefix=OuterRef("prefix")).order_by("-bucket_start")
    agg = (
        ScoreSnapshot.objects.values("prefix")
        .annotate(
            first_bucket=Min("bucket_start"),
            last_bucket=Max("bucket_start"),
            max_score=Max("score"),
            bucket_count=Count("id"),
            last_score=Subquery(latest.values("score")[:1]),
            last_band=Subquery(latest.values("band")[:1]),
            last_signals=Subquery(latest.values("signals")[:1]),
            last_categories=Subquery(latest.values("categories")[:1]),
            last_updated=Subquery(latest.values("updated_at")[:1]),
        )
    )
    q = (query or "").strip()
    if q:
        agg = agg.filter(prefix__icontains=q)
    band = band if band in band_ranges else ""
    if band:
        lo, hi = band_ranges[band]
        agg = agg.filter(max_score__gte=lo, max_score__lte=hi)
    sort = sort if sort in ("recent", "score", "buckets", "first") else "recent"
    orders = {
        "recent": ("-last_bucket", "prefix"),
        "score": ("-max_score", "-last_bucket", "prefix"),
        "buckets": ("-bucket_count", "-last_bucket", "prefix"),
        "first": ("-first_bucket", "prefix"),
    }
    agg = agg.order_by(*orders[sort])
    matched = agg.count()
    try:
        page_num = max(1, int(page))
    except (TypeError, ValueError):
        page_num = 1
    page_size = max(1, int(page_size or 100))
    pages = max(1, (matched + page_size - 1) // page_size)
    page_num = min(page_num, pages)
    offset = (page_num - 1) * page_size
    rows = list(agg[offset:offset + page_size])

    prefixes = [row["prefix"] for row in rows]
    intel_by_ip = {}
    history_map: dict[str, list] = defaultdict(list)
    if prefixes:
        ips = set()
        for prefix in prefixes:
            try:
                ips.add(risk_score_network_ip(prefix))
            except Exception:  # pragma: no cover
                pass
        for obj in ObservedIP.objects.filter(ip__in=ips):
            intel_by_ip[obj.ip] = obj
        for snap in (
            ScoreSnapshot.objects.filter(prefix__in=prefixes)
            .annotate(history_rank=Window(
                expression=RowNumber(), partition_by=[F("prefix")], order_by=F("bucket_start").desc(),
            ))
            .filter(history_rank__lte=8)
            .order_by("prefix", "-bucket_start")
            .values("prefix", "bucket_start", "score", "band", "signals")
        ):
            history_map[snap["prefix"]].append(snap)

    for row in rows:
        max_score_value = int(row.get("max_score") or 0)
        last_score_value = int(row.get("last_score") or 0)
        row["max_score"] = max_score_value
        row["max_band"] = risk_score.band_of(max_score_value)
        row["last_score"] = last_score_value
        row["last_band"] = row.get("last_band") or risk_score.band_of(last_score_value)
        if not isinstance(row.get("last_signals"), list):
            row["last_signals"] = []
        if not isinstance(row.get("last_categories"), list):
            row["last_categories"] = []
        try:
            row["intel"] = intel_by_ip.get(risk_score_network_ip(row["prefix"]))
        except Exception:  # pragma: no cover
            row["intel"] = None
        row["recent"] = history_map.get(row["prefix"], [])

    return {
        "days": days,
        "day_options": (7, 14, 30),
        "score_enabled": risk_score.enabled(),
        "cards": cards,
        "charts": charts,
        "rows": rows,
        "matched": matched,
        "total_prefixes": total_prefixes,
        "query": q,
        "band": band,
        "band_options": [(b, band_labels[b]) for b in band_order],
        "sort": sort,
        "sort_options": [
            ("recent", "最近被打分"), ("score", "历史最高分"),
            ("buckets", "被打分小时数"), ("first", "首次被打分最近"),
        ],
        "page": page_num,
        "pages": pages,
        "page_size": page_size,
        "has_prev": page_num > 1,
        "has_next": page_num < pages,
        "last_snapshot_at": last_snapshot_at,
    }


def risk_score_network_ip(prefix: str) -> str:
    """IP 前缀 → 对应 IP（用于把评分记录关联到 ObservedIP / 情报页）。"""
    from accounts.observe_intel import query_ip

    return query_ip(prefix)
