"""IP 封禁（风控 R1–R4，ADR-0053）。

这里的每一条约束都是对着**实测数据**定的，改之前先读：

* **不按请求数封 IP**。2026-12-03 有个真实登录用户一天打了 845 个请求——SPA 在轮询
  ``/auth/me/``、``/ws/messaging/``、``/news/feed/``。按频次封会连活人一起封掉。
* **登录用户不参与计分**。带有效会话的请求不进 R1/R2；这也是误封的自愈路径：
  认证入口不封，登录后自动豁免。
* **封禁不封认证入口**。``/auth/``、``/admin/``、``/static/``、``/media/`` 永远放行。
  否则误封的人连"登录自证"这条路都没有。
* **IPv6 按 /64 封**。客户端可以随意改低 64 位，封单个地址等于没封。
* **默认即生效**（2026-12-04 取消影子期）。``RISK_BAN=0`` 是唯一总闸；命中即封，
  误杀由人工解除（后台动作 / ``manage.py lift_ban``）。
* **失败即放行**。缓存故障一律当作"没有封禁"——宁可少拦，不可误伤。

计分全部走缓存桶（按时间片取整的计数器），不依赖 Redis 专有数据结构：
用的是 ``cache.incr``，locmem 与 Redis 都支持，测试里不用起真 Redis。

规则怎么加（2026-12-19 起是声明式清单）：
规则元数据（name/label/scope/ladder/开关）在 ``accounts/risk_rules.py`` 的
``BAN_RULES``；本文件是「怎么判」——每条规则一个 handler 函数，登记在三张表之一：

* ``RESPONSE_HANDLERS``：响应期（拿到 status_code 后）计分 → R1 / R2
* ``LOGIN_FAILURE_HANDLERS``：登录失败入口 → R3
* ``DEVICE_FLAG_HANDLERS``：设备令牌信号（flag → 处置）→ R4 / R5

三张表都由 ``_run_handlers`` 逐个调用：**单条规则抛异常只记日志，不影响同一请求内
其它规则**。加一条规则 = risk_rules.py 一行声明 + 这里一个 handler + 测试；
``create_ban``/``should_block``/``RULE_CHOICES``/后台/``risk_report`` 都不用动。
"""
from __future__ import annotations

import hashlib
import ipaddress
import logging
import re
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable

from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.html import escape

from .risk_rules import BAN_RULES, SCOPE_ALL, SCOPE_LOGIN
from .utils import get_client_ip

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 阈值（秒 / 次）。改这里等于改产品行为，必须同步改测试。
# ---------------------------------------------------------------------------

#: R1：命中"扫描器才会请求的路径"
SCAN_WINDOW = 600
SCAN_THRESHOLD = 3

#: R2：404 洪水（快窗口 / 慢窗口两档；慢窗口是对着真实的慢速扫描器加的）
FLOOD_FAST_WINDOW = 300
FLOOD_FAST_THRESHOLD = 20
FLOOD_SLOW_WINDOW = 3600
FLOOD_SLOW_THRESHOLD = 60
#: 404 占比门槛：低于它说明是"正常浏览 + 偶尔死链"，不封。
FLOOD_RATIO = 0.8
#: 分母最小样本：只有 3 个请求且全是 404，不该判洪水。
FLOOD_MIN_SAMPLES = 20

#: R3：登录失败（撞库 / 喷洒）
LOGIN_WINDOW = 900
LOGIN_FAIL_THRESHOLD = 10
LOGIN_USERNAME_THRESHOLD = 5

#: 候选 #2：窗口内 404 的不同路径数（枚举扫描器 vs 正常死链）→ 只记分，不单独封
DISTINCT_404_WINDOW = 600
DISTINCT_404_THRESHOLD = 30

#: 候选 #4：账号级登录失败跨 IP 聚合（账号被多 IP 试）→ 只记分，供 step-up/限流
LOGIN_MULTI_IP_WINDOW = 3600
LOGIN_MULTI_IP_THRESHOLD = 5

#: 候选 #5：写操作突发且无前置读取（新 token/session 短时连续写且 GET 少）→ 只记分
WRITE_BURST_WINDOW = 300
WRITE_BURST_THRESHOLD = 25
WRITE_BURST_READ_RATIO = 0.2
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: R6：设备令牌 UA 家族不符（先吊销令牌）；同 IP 窗口内多枚令牌触发就封 IP
UA_MISMATCH_WINDOW = 3600
UA_MISMATCH_THRESHOLD = 5

#: 阶梯时长从 ``risk_rules.BAN_RULES[name].ladder`` 取；这里保留一份只读派生供
#: 排查/文档引用（历史名字，别往里写）。
BAN_LADDER: dict[str, tuple[timedelta, ...]] = {
    name: rule.ladder for name, rule in BAN_RULES.items()
}
#: 阶梯的统计回看窗口。
STRIKE_WINDOW = timedelta(days=30)
#: 同一网段同规则的记录间隔：扫描器一秒一个 404，不去重会把表灌满。
BAN_DEDUPE_WINDOW = timedelta(hours=6)

#: 被封时仍然放行的前缀（认证入口 / 后台 / 静态资源）。
#: /legacy/ 不再豁免：只读页同样会被扫描器打出大量 404、也同样是匿名可打的 CPU 入口，
#: 封禁时必须一并挡住；被封时的提示页由 legacy 自己的模板渲染（见 middleware.RiskGuardMiddleware）。
EXEMPT_PREFIXES = ("/auth/", "/admin/", "/static/", "/media/")

#: 扫描器路径：正常用户永不请求。只做"计分"，真正的静态拒绝在 nginx。
SCAN_PATH_RE = re.compile(
    r"""(?ix)
    ^/\.(?:(?:env|git|svn|hg|ds_store|aws|docker|npmrc)\b)
    | ^/wp-(?:admin|content|login|includes|config|json|xmlrpc)
    | ^/php(?:info|myadmin|admin)\b
    | ^/(?:vendor|wordpress|thinkphp|zend|yii|laravel|drupal|joomla)/ 
    | ^/etc/passwd
    | \.php$
    | ^/\.well-known/(?!pki-validation|acme-challenge|security\.txt)
    """
)

BAN_KEY = "rk:ban:{prefix}"
STAT_KEY = "rk:stat:{day}:{name}"
STAT_TTL = 8 * 24 * 3600


# ---------------------------------------------------------------------------
# 开关与工具
# ---------------------------------------------------------------------------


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
    """该规则是否生效。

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


def ip_prefix(ip: str | None) -> str:
    """把 IP 归一成封禁粒度：IPv4 → /32，IPv6 → /64。非法值返回空串。"""
    ip = (ip or "").strip()
    if not ip:
        return ""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ""
    length = 32 if addr.version == 4 else 64
    return str(ipaddress.ip_network(f"{addr}/{length}", strict=False))


def _bucket(seconds: int) -> int:
    return int(time.time() // seconds)


def _incr(key: str, ttl: int) -> int:
    """自增并返回当前值；缓存不可用时返回 0（调用方按"未达阈值"处理）。"""
    try:
        cache.add(key, 0, timeout=ttl)
        return int(cache.incr(key))
    except Exception:  # pragma: no cover - 缓存故障只降级
        return 0


def _get(key: str, default=None):
    try:
        return cache.get(key, default)
    except Exception:  # pragma: no cover
        return default


def _once(key: str, ttl: int) -> bool:
    """缓存原子置位：该 key 第一次出现返回 True（「每个令牌只计一次」用）。"""
    try:
        return bool(cache.add(key, 1, timeout=ttl))
    except Exception:  # pragma: no cover - 缓存故障按「已计过」处理
        return False


def note_stat(name: str, delta: int = 1) -> None:
    """按天计数的观测指标（``manage.py risk_report`` 读它）。"""
    day = timezone.localdate().strftime("%Y%m%d")
    _incr(STAT_KEY.format(day=day, name=name), STAT_TTL)


# ---------------------------------------------------------------------------
# 计分：handler 表 + 上下文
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


def _run_handlers(handlers, ctx: Any, event: str) -> None:
    """逐个执行 handler；**单条规则抛异常只记日志**，不影响同一请求内其它规则。"""
    for handler in handlers:
        try:
            handler(ctx)
        except Exception:  # pragma: no cover - 规则故障隔离
            logger.exception(
                "risk handler 异常 event=%s handler=%s",
                event, getattr(handler, "__name__", handler),
            )


@dataclass(frozen=True)
class ResponseContext:
    request: HttpRequest
    status_code: int
    ip: str
    prefix: str
    path: str


def _rule_r1_scan(ctx: ResponseContext) -> None:
    """R1：扫描敏感路径（``SCAN_PATH_RE`` 命中计次，够阈值封 IP）。"""
    if not SCAN_PATH_RE.search(ctx.path):
        return
    note_stat("scan_hit")
    hits = _incr(f"rk:sc:{ctx.prefix}:{_bucket(SCAN_WINDOW)}", SCAN_WINDOW * 2)
    if hits >= SCAN_THRESHOLD:
        create_ban(
            ctx.prefix,
            "r1_scan",
            evidence={"hits": hits, "window_seconds": SCAN_WINDOW, "path": ctx.path[:80], "ip": ctx.ip},
        )


def _rule_r2_404_flood(ctx: ResponseContext) -> None:
    """R2：404 洪水（快 / 慢双窗口 + 404 占比门槛）。"""
    if ctx.status_code != 404:
        return
    # 已验证爬虫的公开抓取不参与 404 洪水计分（爬虫按链接抓，撞死链是常态）。
    if getattr(ctx.request, "crawler_verified", ""):
        from . import crawler

        if crawler.exempt_active():
            return
    note_stat("not_found")
    fast_404 = _incr(f"rk:r4:f:{ctx.prefix}:{_bucket(FLOOD_FAST_WINDOW)}", FLOOD_FAST_WINDOW * 2)
    slow_404 = _incr(f"rk:r4:s:{ctx.prefix}:{_bucket(FLOOD_SLOW_WINDOW)}", FLOOD_SLOW_WINDOW * 2)
    if fast_404 >= FLOOD_FAST_THRESHOLD and _ratio_ok(ctx.prefix, FLOOD_FAST_WINDOW, fast_404):
        create_ban(
            ctx.prefix, "r2_404_flood",
            evidence={
                "window": "fast", "seconds": FLOOD_FAST_WINDOW,
                "not_found": fast_404, "ip": ctx.ip, "path": ctx.path[:80],
            },
        )
    elif slow_404 >= FLOOD_SLOW_THRESHOLD and _ratio_ok(ctx.prefix, FLOOD_SLOW_WINDOW, slow_404):
        create_ban(
            ctx.prefix, "r2_404_flood",
            evidence={
                "window": "slow", "seconds": FLOOD_SLOW_WINDOW,
                "not_found": slow_404, "ip": ctx.ip, "path": ctx.path[:80],
            },
        )


def _rule_r404_distinct(ctx: ResponseContext) -> None:
    """候选 #2（2026-12-25）：窗口内 404 的不同路径数 → 枚举扫描信号（只记分）。

    正常站点的死链是零散、少量路径；扫描器是大量**不同**路径。只统计站内路径，
    静态资源 404 不计。达阈只 ``note_signal``（probe 30），不直接封。
    """
    if ctx.status_code != 404:
        return
    path = ctx.path or ""
    if path.startswith(("/static/", "/media/", "/favicon")):
        return
    try:
        digest = hashlib.sha1(path.encode("utf-8", "replace")).hexdigest()[:16]
        bucket = _bucket(DISTINCT_404_WINDOW)
        seen = f"rk:r404p:{ctx.prefix}:{bucket}:{digest}"
        if not cache.add(seen, 1, timeout=DISTINCT_404_WINDOW * 2):
            return
        n = _incr(f"rk:r404n:{ctx.prefix}:{bucket}", DISTINCT_404_WINDOW * 2)
        if n >= DISTINCT_404_THRESHOLD:
            from . import risk_score

            risk_score.note_signal(ctx.prefix, "r404_distinct")
    except Exception:  # pragma: no cover
        logger.exception("r404_distinct 规则异常 prefix=%s", ctx.prefix)


#: 响应期规则（拿到 status_code 之后跑）。加规则：写 handler + 加进这个元组。
RESPONSE_HANDLERS: tuple[Callable[[ResponseContext], None], ...] = (
    _rule_r1_scan,
    _rule_r2_404_flood,
    _rule_r404_distinct,
)


def note_response(request, status_code: int) -> None:
    """响应后计分：把请求交给响应期各规则（R1 扫描路径 / R2 404 洪水）。"""
    if not _should_score(request):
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

    # 候选 #5：写操作突发且无前置读取 → 只记分（behavior 25）。
    try:
        b = _bucket(WRITE_BURST_WINDOW)
        if request.method in WRITE_METHODS:
            writes = _incr(f"rk:wr:{prefix}:{b}", WRITE_BURST_WINDOW * 2)
            if writes == WRITE_BURST_THRESHOLD:
                reads = int(_get(f"rk:rd:{prefix}:{b}") or 0)
                if reads <= writes * WRITE_BURST_READ_RATIO:
                    from . import risk_score

                    note_stat("write_burst")
                    risk_score.note_signal(prefix, "write_burst")
        else:
            _incr(f"rk:rd:{prefix}:{b}", WRITE_BURST_WINDOW * 2)
    except Exception:  # pragma: no cover
        logger.exception("write_burst 规则异常 prefix=%s", prefix)

    ctx = ResponseContext(
        request=request, status_code=status_code, ip=ip, prefix=prefix, path=path,
    )
    _run_handlers(RESPONSE_HANDLERS, ctx, "response")


def _ratio_ok(prefix: str, window: int, not_found: int) -> bool:
    total = int(_get(f"rk:rq:{'f' if window == FLOOD_FAST_WINDOW else 's'}:{prefix}:{_bucket(window)}") or 0)
    if total < FLOOD_MIN_SAMPLES:
        return False
    return (not_found / total) >= FLOOD_RATIO


@dataclass(frozen=True)
class LoginFailureContext:
    request: HttpRequest
    ip: str
    prefix: str
    username: str


def _rule_r3_login_spray(ctx: LoginFailureContext) -> None:
    """R3：同一 IP 在窗口内失败够多、且覆盖够多不同用户名 → 视为撞库/喷洒。"""
    bucket = _bucket(LOGIN_WINDOW)
    fails = _incr(f"rk:lf:{ctx.prefix}:{bucket}", LOGIN_WINDOW * 2)

    # 用户名集合必须**每次都记**：只在达到失败阈值之后再记的话，集合里永远只有
    # 最后一次的那个名字，"换着用户名试"这个特征就消失了（最初的实现就是错的）。
    key = f"rk:lu:{ctx.prefix}:{bucket}"
    names = _get(key, [])
    if not isinstance(names, list):
        names = []
    username = (ctx.username or "")[:150]
    if username and username not in names and len(names) < 50:
        names.append(username)
        try:
            cache.set(key, names, LOGIN_WINDOW * 2)
        except Exception:  # pragma: no cover
            pass

    # 候选 #4：账号级登录失败跨 IP 聚合（同账号短时间内被多个 IP 试）→ 只记分
    if username:
        try:
            from . import risk_score

            ub = _bucket(LOGIN_MULTI_IP_WINDOW)
            ukey = f"rk:lfp:{username}:{ub}"
            ips = _get(ukey, [])
            if not isinstance(ips, list):
                ips = []
            if ctx.prefix not in ips and len(ips) < 50:
                ips.append(ctx.prefix)
                cache.set(ukey, ips, LOGIN_MULTI_IP_WINDOW * 2)
            if len(ips) >= LOGIN_MULTI_IP_THRESHOLD:
                risk_score.note_signal(ctx.prefix, "login_fail_multi_ip")
        except Exception:  # pragma: no cover
            logger.exception("login_fail_multi_ip 规则异常")

    if fails < LOGIN_FAIL_THRESHOLD or len(names) < LOGIN_USERNAME_THRESHOLD:
        return
    note_stat("login_spray")
    create_ban(
        ctx.prefix, "r3_login_spray",
        evidence={
            "failures": fails, "usernames": len(names),
            "window_seconds": LOGIN_WINDOW, "ip": ctx.ip,
        },
    )


#: 登录失败期规则。加规则：写 handler + 加进这个元组。
LOGIN_FAILURE_HANDLERS: tuple[Callable[[LoginFailureContext], None], ...] = (
    _rule_r3_login_spray,
)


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
    _run_handlers(LOGIN_FAILURE_HANDLERS, ctx, "login_failure")


@dataclass(frozen=True)
class DeviceFlagContext:
    request: HttpRequest
    token_id: str
    issued: bool


def _flag_new_token_burst(ctx: DeviceFlagContext) -> None:
    """R5 信号：同 IP 新令牌爆发 → 只统计，不封 IP（校园 NAT 开学季会误伤）。"""
    note_stat("flag_token_burst")
    try:
        from . import risk_score
        from .utils import get_client_ip

        risk_score.note_signal(ip_prefix(get_client_ip(ctx.request) or ""), "new_token_burst")
    except Exception:  # pragma: no cover
        pass


def _flag_ip_hop(ctx: DeviceFlagContext) -> None:
    """R4 信号：同 token 一天内跳 N 个 IP → **作废令牌**，不封 IP。"""
    note_stat("flag_ip_hop")
    try:
        from . import risk_score
        from .utils import get_client_ip

        risk_score.note_signal(ip_prefix(get_client_ip(ctx.request) or ""), "ip_hop")
    except Exception:  # pragma: no cover
        pass
    if not (enforce() and ctx.token_id):
        return
    from .device_token import mark_revoked

    mark_revoked(ctx.token_id)
    try:
        from .models import DeviceToken

        DeviceToken.objects.filter(token_id=ctx.token_id, revoked_at__isnull=True).update(
            revoked_at=timezone.now(), risk_flags={"ip_hop": True},
        )
    except Exception:  # pragma: no cover - 台账缺失不影响主流程
        logger.exception("device token ip_hop 落库失败 token=%s", ctx.token_id)


def _flag_ua_mismatch(ctx: DeviceFlagContext) -> None:
    """R6：同令牌 UA 家族不符 → **吊销该令牌**；同 IP 多次触发 → 封 IP。

    * 吊销：缓存镜像 ``mark_revoked`` + 台账 ``revoked_at`` / ``risk_flags``。
    * 计数：**每个令牌只在第一次被吊销时给 IP 计 1 次**（``rk:uari:`` 一次性键）。
      否则吊销后客户端不会自动换令牌，同一个令牌下面每个请求都再触发一次，
      几秒就能把阈值刷满（被浏览器升级误伤的恰恰会是这条路）。
    * 够阈值（同 IP 60 分钟内 ``UA_MISMATCH_THRESHOLD`` 枚令牌）→ 封该 IP。
    """
    note_stat("flag_ua_mismatch")
    try:
        from . import risk_score
        from .utils import get_client_ip

        risk_score.note_signal(ip_prefix(get_client_ip(ctx.request) or ""), "ua_mismatch")
    except Exception:  # pragma: no cover
        pass
    if not (enforce() and ctx.token_id):
        return
    from .device_token import mark_revoked

    mark_revoked(ctx.token_id)
    try:
        from .models import DeviceToken

        DeviceToken.objects.filter(token_id=ctx.token_id, revoked_at__isnull=True).update(
            revoked_at=timezone.now(), risk_flags={"ua_mismatch": True},
        )
    except Exception:  # pragma: no cover - 台账缺失不影响主流程
        logger.exception("device token ua_mismatch 落库失败 token=%s", ctx.token_id)

    if not _once(f"rk:uari:{ctx.token_id}", UA_MISMATCH_WINDOW * 2):
        return
    ip = get_client_ip(ctx.request) or ""
    prefix = ip_prefix(ip)
    if not prefix:
        return
    hits = _incr(f"rk:ua:{prefix}:{_bucket(UA_MISMATCH_WINDOW)}", UA_MISMATCH_WINDOW * 2)
    if hits >= UA_MISMATCH_THRESHOLD:
        create_ban(
            prefix, "r6_ua_mismatch",
            scope="all",
            evidence={
                "tokens": hits, "window_seconds": UA_MISMATCH_WINDOW, "ip": ip,
            },
        )


#: 设备信号 → 处置。加一种信号：在 device_token.assess_request 产 flag，
#: 然后在这里登记一个 handler（key = flag 名）。
DEVICE_FLAG_HANDLERS: dict[str, Callable[[DeviceFlagContext], None]] = {
    "new_token_burst": _flag_new_token_burst,
    "ip_hop": _flag_ip_hop,
    "ua_mismatch": _flag_ua_mismatch,
}


def note_device_flags(request, flags, token_id: str, issued: bool) -> None:
    """把设备令牌侧的信号分发给对应处置（ADR-0047 的 R4 / R5）。"""
    if not flags:
        return
    ctx = DeviceFlagContext(request=request, token_id=token_id, issued=issued)
    for flag in flags:
        handler = DEVICE_FLAG_HANDLERS.get(flag)
        if handler is None:
            logger.warning("未知 device risk flag=%r", flag)
            continue
        _run_handlers((handler,), ctx, f"device_flag:{flag}")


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
    """
    if not enabled() or not prefix:
        return None
    try:
        from . import risk_score

        risk_score.note_signal(prefix, rule)  # 影子分：硬规则命中同样记进评分层
    except Exception:  # pragma: no cover
        pass
    from .models import RiskBan

    try:
        rule_def = BAN_RULES[rule]
        if _recent(prefix, rule):
            return None
        strike = _strike(prefix, rule)
        ladder = rule_def.ladder
        duration = ladder[min(strike - 1, len(ladder) - 1)]
        live = enforce() and rule_enabled(rule)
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


# 注意：这个模板走 str.format，CSS 的花括号必须写成 {{ }}（与中间件的下线页同理）。
_BANNED_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>访问被临时限制</title>
<style>
 body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
  background:#f5f6f8;color:#1f2329;padding:24px;
  font:15px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}}
 .card{{width:100%;max-width:420px;background:#fff;border-radius:16px;padding:32px 28px;
  box-shadow:0 8px 30px rgba(15,23,42,.08);text-align:center}}
 h1{{font-size:18px;margin:0 0 12px}}
 p{{margin:0 0 10px;color:#4b5563;font-size:14px}}
 code{{background:#f1f5f9;border-radius:6px;padding:2px 6px;font-size:13px}}
 .foot{{margin-top:14px;font-size:12px;color:#9ca3af}}
</style></head><body><main class="card">
<h1>访问被临时限制</h1>
<p>当前网络（<code>{prefix}</code>）触发了站点的访问保护，约 <b>{minutes}</b> 分钟后自动解除。</p>
<p>如果是误判，请在解除后重试；仍然不行请联系社团管理员，附上这个编号：<code>{ban_id}</code>。</p>
<div class="foot">南汇一中传媒社 · 原因 {rule}</div>
</main></body></html>"""


def blocked_response(request, ban):
    """被封时的响应：API/SPA 给 JSON，浏览器导航给 HTML。"""
    retry = _seconds_left(ban)
    if "text/html" in (request.headers.get("Accept") or ""):
        resp = HttpResponse(
            _BANNED_HTML.format(
                prefix=escape(ban.get("prefix", "")),
                minutes=max(1, retry // 60),
                ban_id=escape(str(ban.get("ban_id", ""))),
                rule=escape(str(ban.get("rule", ""))),
            ),
            status=403,
            content_type="text/html; charset=utf-8",
        )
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
