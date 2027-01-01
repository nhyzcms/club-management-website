"""IP 封禁与风控规则分发（ADR-0053）。

这里的每一条约束都是对着**实测数据**定的，改之前先读：

* **不按请求数封 IP**。2026-12-03 有个真实登录用户一天打了 845 个请求——SPA 在轮询
  ``/auth/me/``、``/ws/messaging/``、``/news/feed/``。按频次封会连活人一起封掉。
* **登录用户不参与计分**。带有效会话的请求不进 R1/R2；这也是误封的自愈路径：
  认证入口不封，登录后自动豁免。
* **封禁不封认证入口**。``/auth/``、``/admin/``、``/static/``、``/media/`` 永远放行。
  否则误封的人连"登录自证"这条路都没有。
* **IPv6 按 /64 封**。客户端可以随意改低 64 位，封单个地址等于没封。
* **规则只记分，不直接封禁**（2026-12-31 起）。R1/R2/R3/R6 命中只向
  ``risk_score`` 发信号；评分档位 ≥100 时由 ``middleware._score_response``
  调用 ``create_score_ban()`` 写入 ``RiskBan``（score_gate）并拦截，按 1h/6h/1d
  阶梯到期解除，**不随小时桶清空而解除**。
* **失败即放行**。缓存故障一律当作"没有封禁"——宁可少拦，不可误伤。

规则类是 ``accounts/risk_rules.py`` 的 ``RiskRule`` 子类，经显式 ``RULES`` 注册表
按事件分发；本文件保留 dispatcher、封禁台账（create_ban/active_ban/should_block/
lift/activate）与旧公共 API 兼容。
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Callable

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.utils import timezone

from .risk_common import (
    STAT_KEY,
    STAT_TTL,
    bucket as _bucket,
    get_cache as _get,
    incr as _incr,
    ip_prefix,
    note_stat,
    once as _once,
)
from .risk_rules import (
    BAN_RULES,
    DEVICE_RULES_BY_FLAG,
    DISTINCT_404_THRESHOLD,
    DISTINCT_404_WINDOW,
    FLOOD_FAST_THRESHOLD,
    FLOOD_FAST_WINDOW,
    FLOOD_MIN_SAMPLES,
    FLOOD_RATIO,
    FLOOD_SLOW_THRESHOLD,
    FLOOD_SLOW_WINDOW,
    LOGIN_FAIL_THRESHOLD,
    LOGIN_MULTI_IP_THRESHOLD,
    LOGIN_MULTI_IP_WINDOW,
    LOGIN_USERNAME_THRESHOLD,
    LOGIN_WINDOW,
    RULES_BY_EVENT,
    SCAN_PATH_RE,
    SCAN_THRESHOLD,
    SCAN_WINDOW,
    SCOPE_ALL,
    SCOPE_LOGIN,
    UA_MISMATCH_THRESHOLD,
    UA_MISMATCH_WINDOW,
    WRITE_BURST_READ_RATIO,
    WRITE_BURST_THRESHOLD,
    WRITE_BURST_WINDOW,
    WRITE_METHODS,
    DeviceFlagContext,
    LoginFailureContext,
    ResponseContext,
    RuleEvent,
)
from .utils import get_client_ip

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 封禁台账常量与开关
# ---------------------------------------------------------------------------

#: 阶梯时长从 ``risk_rules.BAN_RULES[name].ladder`` 取；这里保留一份只读派生供
#: 排查/文档引用（历史名字，别往里写）。
BAN_LADDER: dict[str, tuple[timedelta, ...]] = {
    name: rule.ladder for name, rule in BAN_RULES.items()
}
#: 阶梯的统计回看窗口。
STRIKE_WINDOW = timedelta(days=30)
#: 同一网段同规则的记录间隔：扫描器一秒一个 404，不去重会把表灌满。
BAN_DEDUPE_WINDOW = timedelta(hours=6)
#: 评分档位封禁（中间件专用，不属于 BAN_RULES 规则清单）：30 天内第 N 次落档 → 第 N 档时长。
SCORE_BAN_LADDER = (timedelta(hours=1), timedelta(hours=6), timedelta(days=1))

#: 被封时仍然放行的前缀（认证入口 / 后台 / 静态资源）。
#: /legacy/ 不再豁免：只读页同样会被扫描器打出大量 404、也同样是匿名可打的 CPU 入口，
#: 封禁时必须一并挡住；被封时的提示页由 legacy 自己的模板渲染（见 middleware.RiskGuardMiddleware）。
EXEMPT_PREFIXES = ("/auth/", "/admin/", "/static/", "/media/")

BAN_KEY = "rk:ban:{prefix}"


def enabled() -> bool:
    """总开关（env ``RISK_BAN=0`` 一键停用，用于线上异常时应急）。"""
    return bool(getattr(settings, "RISK_BAN_ENABLED", True))


def enforce() -> bool:
    """是否真的拦。

    2026-12-04 取消影子期：封禁**默认就是生效的**，唯一的总闸是环境变量
    ``RISK_BAN=0``（应急一键停）。误杀由管理员在后台解封 / ``lift_ban`` 处理。
    """
    return enabled()


def rule_enabled(name: str) -> bool:
    """该规则是否生效（历史封禁元数据 / 人工操作兼容）。

    没配 ``policy_switch`` 的规则恒为 True（跟全局总闸）；配了就读
    ``SitePolicy`` 里对应的布尔字段（如 R2 的 ``risk_ban_r2_enabled``）。
    策略读不到时按「该规则关着」处理（老 ``r2_enabled`` 的行为）——宁可少拦。
    """
    rule = BAN_RULES[name]
    if not rule.policy_switch:
        return True
    try:
        from common.policy import get_policy

        return bool(getattr(get_policy(), rule.policy_switch, True))
    except Exception:  # pragma: no cover - 策略表读不到时按关闭处理
        return False


def r2_enabled() -> bool:
    """R2（404 洪水）单独开关：它是唯一可能误伤真人的规则，最后开。"""
    return rule_enabled("r2_404_flood")


# ---------------------------------------------------------------------------
# 计分：dispatcher（规则类在 risk_rules.py）
# ---------------------------------------------------------------------------


def _should_score(request) -> bool:
    """只有匿名请求参与计分。

    登录用户的 SPA 会高频轮询（实测单日 845 个请求），任何按频次的规则都必须先把
    他们排除；登录用户的异常由账号层（登录事件 / 二次验证）负责。

    legacy 只读页是例外：它承诺不读 Cookie / 不碰 session（见 ``legacy/README.md``），
    所以一律按匿名计分、也一律可被封——**不访问 ``request.user``**，否则
    AuthenticationMiddleware 会读取 session，响应凭空多出 ``Vary: Cookie``（共享缓存失效），
    带 sessionid 的请求还会多查一次库。
    """
    from .middleware import is_legacy_readonly_path

    if is_legacy_readonly_path(getattr(request, "path", "") or ""):
        return True
    user = getattr(request, "user", None)
    return not (user is not None and getattr(user, "is_authenticated", False))


def should_apply_score(request) -> bool:
    """Score-band enforcement applies to anonymous traffic outside exempt paths."""
    return _scope_all(request.path) and _should_score(request)


def note_response(request, status_code: int) -> None:
    """响应后计分：把请求交给响应期规则类（R1 扫描 / R2 404 / R404 / WriteBurst）。"""
    if not enabled() or not _should_score(request):
        return
    ip = get_client_ip(request) or ""
    prefix = ip_prefix(ip)
    if not prefix:
        return

    path = getattr(request, "path", "") or ""
    note_stat("requests")

    # ---- 分母：两个窗口各记一次总请求数（公共输入，不属于某条规则）----
    _incr(f"rk:rq:f:{prefix}:{_bucket(FLOOD_FAST_WINDOW)}", FLOOD_FAST_WINDOW * 2)
    _incr(f"rk:rq:s:{prefix}:{_bucket(FLOOD_SLOW_WINDOW)}", FLOOD_SLOW_WINDOW * 2)

    ctx = ResponseContext(
        request=request, status_code=status_code, ip=ip, prefix=prefix, path=path,
    )
    for rule in RULES_BY_EVENT[RuleEvent.RESPONSE]:
        rule.run(ctx)


def note_login_failure(request, username: str = "") -> None:
    """R3：登录失败入口（把请求交给各条登录期规则）。"""
    if not enabled():
        return
    ip = get_client_ip(request) or ""
    prefix = ip_prefix(ip)
    if not prefix:
        return
    ctx = LoginFailureContext(
        request=request, ip=ip, prefix=prefix, username=username or "",
    )
    for rule in RULES_BY_EVENT[RuleEvent.LOGIN_FAILURE]:
        rule.run(ctx)


def note_device_flags(request, flags, token_id: str, issued: bool) -> None:
    """把设备令牌侧的信号分发给对应规则（ADR-0047 的 R4 / R5）。"""
    if not enabled() or not flags:
        return
    ip = get_client_ip(request) or ""
    ctx = DeviceFlagContext(
        request=request, token_id=token_id, issued=issued,
        ip=ip, prefix=ip_prefix(ip),
    )
    for flag in flags:
        rules = DEVICE_RULES_BY_FLAG.get(flag)
        if not rules:
            logger.warning("未知 device risk flag=%r", flag)
            continue
        for rule in rules:
            rule.run(ctx)


# ---------------------------------------------------------------------------
# 封禁
# ---------------------------------------------------------------------------


def _recent(prefix: str, rule: str) -> bool:
    """同网段同规则最近是否已经记过。

    已人工解除（lifted）的不算：管理员刚放行的网段又犯，应该立刻重新封，
    而不是被 6 小时去重窗口挡在门外。
    """
    from .models import RiskBan

    return RiskBan.objects.filter(
        prefix=prefix, rule=rule, created_at__gte=timezone.now() - BAN_DEDUPE_WINDOW,
    ).exclude(status=RiskBan.STATUS_LIFTED).exists()


def _strike(prefix: str, rule: str) -> int:
    """30 天内**真正生效过**的第几次（影子期的 candidate 不计入）。

    为什么排除 candidate：观察一周后扫描器会攒下几十条候选，如果把它们算进阶梯，
    开关一打开第一条封禁就直接跳到 30 天——那是拿观察数据当判决书。
    已解除（lifted）仍计入：解封是人工宽容，不是无罪。
    """
    from .models import RiskBan

    return RiskBan.objects.filter(
        prefix=prefix, rule=rule,
        status__in=[RiskBan.STATUS_ACTIVE, RiskBan.STATUS_EXPIRED, RiskBan.STATUS_LIFTED],
        created_at__gte=timezone.now() - STRIKE_WINDOW,
    ).count() + 1


def create_ban(prefix: str, rule: str, *, scope: str | None = None, evidence: dict | None = None):
    """落一条封禁（规则开关关着时是 candidate），返回 ``RiskBan`` 或 None。

    规则元数据全部查 ``BAN_RULES``（阶梯 / 默认 scope / 开关 / 计数名）。
    去重：同网段同规则 6 小时内只记一条。扫描器一秒一个 404，不去重这张表会被灌满。

    2026-12-31 起规则类只发信号、评分档位由中间件经 ``create_score_ban`` 落台账，
    不再走这里；保留给历史/人工操作与后台兼容。
    """
    if not enabled() or not prefix:
        return None
    from .models import RiskBan
    from common.transaction_locks import transaction_key_lock

    try:
        rule_def = BAN_RULES[rule]
        live = enforce() and rule_enabled(rule)
        with transaction_key_lock(f"accounts.risk_ban:{prefix}:{rule}"):
            if _recent(prefix, rule):
                return None
            strike = _strike(prefix, rule)
            ladder = rule_def.ladder
            duration = ladder[min(strike - 1, len(ladder) - 1)]
            now = timezone.now()
            obj = RiskBan.objects.create(
                prefix=prefix,
                rule=rule,
                status=RiskBan.STATUS_ACTIVE if live else RiskBan.STATUS_CANDIDATE,
                scope=scope or rule_def.scope,
                strike=strike,
                evidence=evidence or {},
                expires_at=now + duration if live else None,
            )
        if live:
            _cache_ban(prefix, obj)
        note_stat(rule_def.stat)
        return obj
    except Exception:  # pragma: no cover - 台账写失败不能影响请求
        logger.exception("risk ban 写入失败 prefix=%s rule=%s", prefix, rule)
        return None


def create_score_ban(prefix: str, *, score: int):
    """评分档位 ≥100 时由中间件调用：写入封禁台账并缓存，按阶梯时长等到期解除。

    不走 ``BAN_RULES`` / ``create_ban``（中间件处置不是规则类）；历史 status 仍用 active，
    到期由缓存 TTL 与派生显示处理。
    """
    if not enabled() or not prefix:
        return None
    from .models import RiskBan
    from common.transaction_locks import transaction_key_lock

    try:
        live = enforce()
        with transaction_key_lock(f"accounts.risk_score_ban:{prefix}"):
            now = timezone.now()
            # 只在同规则「仍在生效期内」时去重；到期后的旧记录不再挡新一次落档（否则阶梯不会升级）。
            if RiskBan.objects.filter(
                prefix=prefix, rule=RiskBan.RULE_SCORE_GATE,
                status=RiskBan.STATUS_ACTIVE, expires_at__gt=now,
            ).exists():
                return None
            strike = _strike(prefix, RiskBan.RULE_SCORE_GATE)
            duration = SCORE_BAN_LADDER[min(strike - 1, len(SCORE_BAN_LADDER) - 1)]
            obj = RiskBan.objects.create(
                prefix=prefix,
                rule=RiskBan.RULE_SCORE_GATE,
                status=RiskBan.STATUS_ACTIVE if live else RiskBan.STATUS_CANDIDATE,
                scope="all",
                strike=strike,
                evidence={"score": score},
                expires_at=now + duration if live else None,
            )
        if live:
            _cache_ban(prefix, obj)
        if live:
            note_stat("score_ban")
        return obj
    except Exception:  # pragma: no cover - 台账写失败不能影响请求
        logger.exception("risk score ban 写入失败 prefix=%s", prefix)
        return None


def _cache_ban(prefix: str, obj) -> None:
    ttl = max(1, int((obj.expires_at - timezone.now()).total_seconds()))
    try:
        cache.set(
            BAN_KEY.format(prefix=prefix),
            {
                "rule": obj.rule,
                "scope": obj.scope,
                "prefix": obj.prefix,
                "until": obj.expires_at.isoformat(),
                "ban_id": obj.pk,
            },
            ttl,
        )
    except Exception:  # pragma: no cover
        logger.exception("risk ban 缓存写入失败 prefix=%s", prefix)


def active_ban(request):
    """当前请求的 IP 是否处在生效封禁中；返回 ban dict 或 None。"""
    if not enabled() or not enforce():
        return None
    ip = get_client_ip(request)
    prefix = ip_prefix(ip)
    if not prefix:
        return None
    try:
        return cache.get(BAN_KEY.format(prefix=prefix))
    except Exception:  # pragma: no cover - 缓存故障 = 不拦
        return None


def _scope_all(path: str) -> bool:
    """全站：除豁免前缀（认证入口 / 后台 / 静态资源）外都挡。"""
    return not path.startswith(EXEMPT_PREFIXES)


def _scope_login(path: str) -> bool:
    """仅登录接口。"""
    return path.startswith("/auth/login")


#: scope → 「这条封禁挡不挡当前路径」。新 scope：加一个函数 + 这里登记一行。
SCOPE_MATCHERS: dict[str, Callable[[str], bool]] = {
    SCOPE_ALL: _scope_all,
    SCOPE_LOGIN: _scope_login,
}


def should_block(request, ban) -> bool:
    """这条封禁是否作用于当前请求。

    未知 scope：**不拦**（fail-open，日志留痕；契约测试保证表里的 scope 都注册过）。
    宁可少拦，不可因为一个拼写错误把封禁范围放大成"全站"。
    """
    if not ban:
        return False
    if not _should_score(request):
        return False  # 登录用户永远豁免（误封自愈路径）
    matcher = SCOPE_MATCHERS.get(ban.get("scope") or "")
    if matcher is None:
        logger.warning("risk ban 未知 scope=%r，按不拦截处理", ban.get("scope"))
        return False
    return matcher(getattr(request, "path", "") or "")


def _seconds_left(ban) -> int:
    try:
        until = timezone.datetime.fromisoformat(ban["until"])
    except (KeyError, TypeError, ValueError):
        return 0
    return max(0, int((until - timezone.now()).total_seconds()))


def blocked_response(request, ban):
    """被封时的响应：API/SPA 给 JSON，浏览器导航给 HTML（Django 模板）。"""
    retry = _seconds_left(ban)
    if "text/html" in (request.headers.get("Accept") or ""):
        from django.shortcuts import render

        from common.gate_pages import wait_text

        context = {
            "prefix": str(ban.get("prefix", "")),
            "minutes": max(1, retry // 60),
            "retry_seconds": retry,
            "wait_text": wait_text(retry) if retry else "限制已到期",
            "ban_id": str(ban.get("ban_id", "")),
            "rule": str(ban.get("rule", "")),
        }
        resp = render(request, "accounts/gate/banned.html", context, status=403)
    else:
        resp = JsonResponse(
            {
                "detail": "当前网络触发了访问保护，已被临时限制。",
                "reason": "risk_banned",
                "retry_after": retry,
            },
            status=403,
        )
    if retry:
        resp["Retry-After"] = str(retry)
    return resp


def activate(obj, actor=None) -> bool:
    """把影子期候选转成正式封禁（后台动作，用于人工确认后立即生效）。"""
    from .models import RiskBan

    if obj.status != RiskBan.STATUS_CANDIDATE:
        return False
    rule = BAN_RULES.get(obj.rule)
    if rule is None:
        logger.warning("activate 未知规则 rule=%s ban=%s", obj.rule, obj.pk)
        return False
    ladder = rule.ladder
    duration = ladder[min(max(obj.strike, 1) - 1, len(ladder) - 1)]
    obj.status = RiskBan.STATUS_ACTIVE
    obj.expires_at = timezone.now() + duration
    obj.save(update_fields=["status", "expires_at"])
    _cache_ban(obj.prefix, obj)
    return True


def lift(prefix_or_all: str, actor=None) -> int:
    """解除封禁：清缓存 + 标记 lifted。返回处理条数。"""
    from .models import RiskBan

    qs = RiskBan.objects.filter(status__in=[RiskBan.STATUS_ACTIVE, RiskBan.STATUS_CANDIDATE])
    if prefix_or_all != "all":
        qs = qs.filter(prefix=prefix_or_all)
    rows = list(qs)
    now = timezone.now()
    for row in rows:
        row.status = RiskBan.STATUS_LIFTED
        row.lifted_at = now
        row.lifted_by = actor
        row.save(update_fields=["status", "lifted_at", "lifted_by"])
        try:
            cache.delete(BAN_KEY.format(prefix=row.prefix))
        except Exception:  # pragma: no cover
            pass
    return len(rows)
