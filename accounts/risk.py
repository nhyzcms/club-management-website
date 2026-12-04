"""IP 封禁（风控 R1–R4，ADR-0053）。

这里的每一条约束都是对着**实测数据**定的，改之前先读：

* **不按请求数封 IP**。2026-12-03 有个真实登录用户一天打了 845 个请求——SPA 在轮询
  ``/auth/me/``、``/ws/messaging/``、``/news/feed/``。按频次封会连活人一起封掉。
* **登录用户不参与计分**。带有效会话的请求不进 R1/R2；这也是误封的自愈路径：
  认证入口不封，登录后自动豁免。
* **封禁不封认证入口**。``/auth/``、``/admin/``、``/static/``、``/media/`` 永远放行。
  否则误封的人连"登录自证"这条路都没有。
* **IPv6 按 /64 封**。客户端可以随意改低 64 位，封单个地址等于没封。
* **影子优先**。``device_risk_enforce_enabled=False`` 时只写 ``candidate`` 行、
  缓存里不落封禁，一个请求都不拦。
* **失败即放行**。缓存故障一律当作"没有封禁"——宁可少拦，不可误伤。

计分全部走缓存桶（按时间片取整的计数器），不依赖 Redis 专有数据结构：
用的是 ``cache.incr``，locmem 与 Redis 都支持，测试里不用起真 Redis。
"""
from __future__ import annotations

import ipaddress
import logging
import re
import time
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.html import escape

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

#: 阶梯时长：30 天内同规则第 N 次犯，取第 N 档（超出取最后一档）。
BAN_LADDER = {
    "r1_scan": (timedelta(hours=24), timedelta(days=7), timedelta(days=30)),
    "r2_404_flood": (timedelta(hours=1), timedelta(hours=6), timedelta(days=1), timedelta(days=7)),
    "r3_login_spray": (timedelta(hours=1), timedelta(hours=6), timedelta(days=1)),
}
#: 阶梯的统计回看窗口。
STRIKE_WINDOW = timedelta(days=30)
#: 同一网段同规则的记录间隔：扫描器一秒一个 404，不去重会把表灌满。
BAN_DEDUPE_WINDOW = timedelta(hours=6)

#: 被封时仍然放行的前缀（认证入口 / 后台 / 静态资源）。
EXEMPT_PREFIXES = ("/auth/", "/admin/", "/static/", "/media/", "/legacy/")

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
    """是否真的拦。False = 影子期（只记录候选）。"""
    try:
        from common.policy import get_policy

        return bool(get_policy().device_risk_enforce_enabled)
    except Exception:  # pragma: no cover - 策略表不可用时按影子处理
        return False


def r2_enabled() -> bool:
    """R2（404 洪水）单独开关：它是唯一可能误伤真人的规则，最后开。"""
    try:
        from common.policy import get_policy

        return bool(get_policy().risk_ban_r2_enabled)
    except Exception:  # pragma: no cover
        return False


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


def note_stat(name: str, delta: int = 1) -> None:
    """按天计数的观测指标（``manage.py risk_report`` 读它）。"""
    day = timezone.localdate().strftime("%Y%m%d")
    _incr(STAT_KEY.format(day=day, name=name), STAT_TTL)


# ---------------------------------------------------------------------------
# 计分
# ---------------------------------------------------------------------------


def _should_score(request) -> bool:
    """只有匿名请求参与计分。

    登录用户的 SPA 会高频轮询（实测单日 845 个请求），任何按频次的规则都必须先把
    他们排除；登录用户的异常由账号层（登录事件 / 二次验证）负责。
    """
    user = getattr(request, "user", None)
    return not (user is not None and getattr(user, "is_authenticated", False))


def note_response(request, status_code: int) -> None:
    """响应后计分：R1（扫描路径）+ R2（404 洪水）。"""
    if not _should_score(request):
        return
    ip = get_client_ip(request)
    prefix = ip_prefix(ip)
    if not prefix:
        return

    path = getattr(request, "path", "") or ""
    note_stat("requests")

    # ---- 分母：两个窗口各记一次总请求数 ----
    _incr(f"rk:rq:f:{prefix}:{_bucket(FLOOD_FAST_WINDOW)}", FLOOD_FAST_WINDOW * 2)
    _incr(f"rk:rq:s:{prefix}:{_bucket(FLOOD_SLOW_WINDOW)}", FLOOD_SLOW_WINDOW * 2)

    # ---- R1：扫描敏感路径 ----
    if SCAN_PATH_RE.search(path):
        note_stat("scan_hit")
        hits = _incr(f"rk:sc:{prefix}:{_bucket(SCAN_WINDOW)}", SCAN_WINDOW * 2)
        if hits >= SCAN_THRESHOLD:
            create_ban(
                prefix,
                "r1_scan",
                scope="all",
                evidence={"hits": hits, "window_seconds": SCAN_WINDOW, "path": path[:80], "ip": ip},
            )

    # ---- R2：404 洪水 ----
    if status_code == 404:
        note_stat("not_found")
        fast_404 = _incr(f"rk:r4:f:{prefix}:{_bucket(FLOOD_FAST_WINDOW)}", FLOOD_FAST_WINDOW * 2)
        slow_404 = _incr(f"rk:r4:s:{prefix}:{_bucket(FLOOD_SLOW_WINDOW)}", FLOOD_SLOW_WINDOW * 2)
        if fast_404 >= FLOOD_FAST_THRESHOLD and _ratio_ok(prefix, FLOOD_FAST_WINDOW, fast_404):
            create_ban(
                prefix, "r2_404_flood", scope="all",
                evidence={
                    "window": "fast", "seconds": FLOOD_FAST_WINDOW,
                    "not_found": fast_404, "ip": ip, "path": path[:80],
                },
            )
        elif slow_404 >= FLOOD_SLOW_THRESHOLD and _ratio_ok(prefix, FLOOD_SLOW_WINDOW, slow_404):
            create_ban(
                prefix, "r2_404_flood", scope="all",
                evidence={
                    "window": "slow", "seconds": FLOOD_SLOW_WINDOW,
                    "not_found": slow_404, "ip": ip, "path": path[:80],
                },
            )


def _ratio_ok(prefix: str, window: int, not_found: int) -> bool:
    total = int(_get(f"rk:rq:{'f' if window == FLOOD_FAST_WINDOW else 's'}:{prefix}:{_bucket(window)}") or 0)
    if total < FLOOD_MIN_SAMPLES:
        return False
    return (not_found / total) >= FLOOD_RATIO


def note_login_failure(request, username: str = "") -> None:
    """R3：同一 IP 在窗口内失败够多、且覆盖够多不同用户名 → 视为撞库/喷洒。"""
    if not enabled():
        return
    ip = get_client_ip(request)
    prefix = ip_prefix(ip)
    if not prefix:
        return
    bucket = _bucket(LOGIN_WINDOW)
    fails = _incr(f"rk:lf:{prefix}:{bucket}", LOGIN_WINDOW * 2)

    # 用户名集合必须**每次都记**：只在达到失败阈值之后再记的话，集合里永远只有
    # 最后一次的那个名字，"换着用户名试"这个特征就消失了（最初的实现就是错的）。
    key = f"rk:lu:{prefix}:{bucket}"
    names = _get(key, [])
    if not isinstance(names, list):
        names = []
    username = (username or "")[:150]
    if username and username not in names and len(names) < 50:
        names.append(username)
        try:
            cache.set(key, names, LOGIN_WINDOW * 2)
        except Exception:  # pragma: no cover
            pass

    if fails < LOGIN_FAIL_THRESHOLD or len(names) < LOGIN_USERNAME_THRESHOLD:
        return
    note_stat("login_spray")
    create_ban(
        prefix, "r3_login_spray", scope="login",
        evidence={
            "failures": fails, "usernames": len(names),
            "window_seconds": LOGIN_WINDOW, "ip": ip,
        },
    )


def note_device_flags(request, flags, token_id: str, issued: bool) -> None:
    """把设备令牌侧的两条信号接到封禁/处置上（ADR-0047 的 R4 / R5）。

    * ``ip_hop``（同 token 一天内跳 N 个 IP）→ **作废令牌**，不封 IP；
    * ``new_token_burst``（同 IP 一小时签发太多）→ 只为统计，不封 IP（校园 NAT
      开学季会被误伤）。
    """
    if not flags:
        return
    if "new_token_burst" in flags:
        note_stat("flag_token_burst")
    if "ip_hop" in flags:
        note_stat("flag_ip_hop")
        if enforce() and token_id:
            from .device_token import mark_revoked

            mark_revoked(token_id)
            try:
                from .models import DeviceToken

                DeviceToken.objects.filter(token_id=token_id, revoked_at__isnull=True).update(
                    revoked_at=timezone.now(), risk_flags={"ip_hop": True},
                )
            except Exception:  # pragma: no cover - 台账缺失不影响主流程
                logger.exception("device token ip_hop 落库失败 token=%s", token_id)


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


def create_ban(prefix: str, rule: str, *, scope: str = "all", evidence: dict | None = None):
    """落一条封禁（影子期是 candidate），返回 ``RiskBan`` 或 None。

    去重：同网段同规则 6 小时内只记一条。扫描器一秒一个 404，不去重这张表会被灌满。
    """
    if not enabled() or not prefix:
        return None
    from .models import RiskBan

    try:
        if _recent(prefix, rule):
            return None
        ladder = BAN_LADDER[rule]
        strike = _strike(prefix, rule)
        duration = ladder[min(strike - 1, len(ladder) - 1)]
        live = enforce() and not (rule == "r2_404_flood" and not r2_enabled())
        now = timezone.now()
        obj = RiskBan.objects.create(
            prefix=prefix,
            rule=rule,
            status=RiskBan.STATUS_ACTIVE if live else RiskBan.STATUS_CANDIDATE,
            scope=scope,
            strike=strike,
            evidence=evidence or {},
            expires_at=now + duration if live else None,
        )
        if live:
            _cache_ban(prefix, obj)
        note_stat("ban_" + rule.split("_")[0])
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


def should_block(request, ban) -> bool:
    """这条封禁是否作用于当前请求。"""
    if not ban:
        return False
    if not _should_score(request):
        return False  # 登录用户永远豁免（误封自愈路径）
    path = getattr(request, "path", "") or ""
    if ban.get("scope") == "login":
        return path.startswith("/auth/login")
    return not path.startswith(EXEMPT_PREFIXES)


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
    ladder = BAN_LADDER[obj.rule]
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
