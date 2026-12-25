"""已验证爬虫（搜索引擎）的有限豁免（2026-12-25）。

只对「能证明身份」的搜索引擎爬虫给**有限**豁免，UA 自称不算数：

    UA 命中候选 → FCrDNS（PTR → 后缀白名单 → 正查回同一个 IP）→ 通过才认。

结果缓存（通过 24 h / 未通过 1 h）+ 全局 DNS 查询预算（每小时 120 次），
防止伪造 UA 的请求把 DNS 打爆。

**豁免范围**（``exempt_active()`` 打开时；默认关，只观察）：

* 不发设备令牌（``DeviceTokenMiddleware`` 跳过签发、不写 ``DeviceToken`` 台账）
* 不参与 R2 404 洪水计分（爬虫按链接抓、撞死链是常态）

其余（R1 敏感路径 / 登录 / 写操作 / 限流）照旧，且豁免只覆盖 GET/HEAD 的
非 ``/auth/``、``/admin/`` 路径（公开只读）。

开关是站点策略 ``crawler_exempt_enabled``（RateLimitPolicy，默认 False）：
开着 = 只记 ``crawler_verified`` 计数、不改任何行为，观察一阵再打开。
"""
from __future__ import annotations

import ipaddress
import logging
import socket
import threading
from dataclasses import dataclass

from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

VERIFIED_CACHE_KEY = "crawler:verified:{ip}"
VERIFIED_TTL = 24 * 3600
NEGATIVE_CACHE_KEY = "crawler:neg:{ip}"
NEGATIVE_TTL = 3600
#: DNS 验证预算（每小时）：伪造 bot UA 的请求不能无限触发反查。
LOOKUP_BUDGET_KEY = "crawler:lookup:{hour}"
LOOKUP_BUDGET_TTL = 2 * 3600
LOOKUP_BUDGET_PER_HOUR = 120
#: 单次 DNS 反查 / 正查的超时（秒）。DNS 挂掉时不能拖住请求。
DNS_TIMEOUT_SECONDS = 2.0


@dataclass(frozen=True)
class CrawlerRule:
    name: str                         # 家族标识（写进 request.crawler_verified）
    label: str                        # 后台 / 日志用显示名
    ua_markers: tuple[str, ...]       # UA 关键词（大小写不敏感）
    rdns_suffixes: tuple[str, ...]    # FCrDNS PTR 主机名后缀白名单


#: 只放「验证方式明确」的家族；加一家 = 加一行 + 在 tests_crawler 里钉住真 UA。
#: 后缀来源：Google（googlebot.com / google.com）、Bing（search.msn.com）的
#: 官方爬虫验证说明；Baidu 是 FCrDNS 约定（baiduspider-*.crawl.baidu.com）。
CRAWLER_RULES: dict[str, CrawlerRule] = {
    "googlebot": CrawlerRule(
        "googlebot", "Googlebot", ("Googlebot",), ("googlebot.com", "google.com"),
    ),
    "bingbot": CrawlerRule(
        "bingbot", "Bingbot", ("bingbot",), ("search.msn.com",),
    ),
    "baiduspider": CrawlerRule(
        "baiduspider", "Baiduspider", ("Baiduspider",), ("crawl.baidu.com", "baidu.com"),
    ),
}


def detect_rule(user_agent: str) -> CrawlerRule | None:
    """UA 命中候选家族（纯字符串，不发网络请求）。"""
    ua = (user_agent or "").lower()
    if not ua:
        return None
    for rule in CRAWLER_RULES.values():
        if any(marker.lower() in ua for marker in rule.ua_markers):
            return rule
    return None


def exempt_active() -> bool:
    """豁免开关（站点策略 ``crawler_exempt_enabled``，默认 False = 只观察）。"""
    try:
        from common.policy import get_policy

        return bool(getattr(get_policy(), "crawler_exempt_enabled", False))
    except Exception:  # pragma: no cover - 策略读不到 → 不豁免
        return False


def _hostname_matches(hostname: str, suffixes: tuple[str, ...]) -> bool:
    host = (hostname or "").rstrip(".").lower()
    if not host:
        return False
    return any(host == suffix or host.endswith("." + suffix) for suffix in suffixes)


def _fcrdns_ok(ip: str, suffixes: tuple[str, ...]) -> bool:
    """FCrDNS：反查 PTR → 后缀白名单 → 正查确认解析回同一个 IP。"""
    try:
        want = ipaddress.ip_address(ip)
    except ValueError:
        return False
    try:
        hostname = socket.gethostbyaddr(ip)[0]
    except OSError:
        return False
    if not _hostname_matches(hostname, suffixes):
        return False
    try:
        infos = socket.getaddrinfo(hostname, None)
    except OSError:
        return False
    for info in infos:
        try:
            if ipaddress.ip_address(str(info[4][0]).split("%")[0]) == want:
                return True
        except (IndexError, ValueError):
            continue
    return False


def _run_with_timeout(fn, *args, timeout: float = DNS_TIMEOUT_SECONDS):
    """在线程里跑阻塞的 DNS 查询，超时按未验证处理（不拖请求）。"""
    box: dict[str, object] = {}

    def target():
        try:
            box["value"] = fn(*args)
        except Exception:  # pragma: no cover - 线程内异常一律按失败
            box["value"] = False

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    return box.get("value", False)


def _budget_ok() -> bool:
    try:
        hour = timezone.localtime().strftime("%Y%m%d%H")
        key = LOOKUP_BUDGET_KEY.format(hour=hour)
        cache.add(key, 0, timeout=LOOKUP_BUDGET_TTL)
        return int(cache.incr(key)) <= LOOKUP_BUDGET_PER_HOUR
    except Exception:  # pragma: no cover - 缓存故障 → 不查（按未验证）
        return False


def _note_verified() -> None:
    """观测计数：已验证爬虫的请求数（``risk_report`` 的「已验证爬虫」列）。"""
    try:
        from .risk import note_stat

        note_stat("crawler_verified")
    except Exception:  # pragma: no cover - 计数失败不影响主流程
        logger.debug("crawler_verified 计数失败", exc_info=True)


def verified_crawler(request) -> str:
    """返回「已验证爬虫」家族名；未命中 UA / 未验证 / 没预算 → ``""``。

    只在请求没有有效设备令牌时由中间件调用。绝大多数请求在 UA 匹配那一行
    就返回（普通浏览器 UA 不命中任何关键词）；命中候选才看缓存、必要时 FCrDNS。
    """
    rule = detect_rule(request.META.get("HTTP_USER_AGENT", ""))
    if rule is None:
        return ""

    from .utils import get_client_ip

    ip = get_client_ip(request) or ""
    if not ip:
        return ""

    vkey = VERIFIED_CACHE_KEY.format(ip=ip)
    nkey = NEGATIVE_CACHE_KEY.format(ip=ip)
    try:
        cached = cache.get(vkey)
        if cached:
            if cached == rule.name:
                _note_verified()
                return rule.name
            return ""
        if cache.get(nkey):
            return ""
    except Exception:  # pragma: no cover - 缓存故障：不验证（宁缺勿滥）
        return ""

    if not _budget_ok():
        return ""

    ok = bool(_run_with_timeout(_fcrdns_ok, ip, rule.rdns_suffixes))
    try:
        if ok:
            cache.set(vkey, rule.name, VERIFIED_TTL)
            _note_verified()
            return rule.name
        cache.set(nkey, 1, NEGATIVE_TTL)
    except Exception:  # pragma: no cover
        pass
    return ""


def exempt_for(request) -> str:
    """这次请求是否符合「有限豁免」的范围？符合 → 家族名，否则 ``""``。

    * 已验证爬虫（``verified_crawler``）
    * 仅 GET / HEAD
    * 仅公开路径（排除 ``/auth/``、``/admin/``）

    ``request.crawler_verified`` 会顺手挂上（尚未验证时不挂）。
    """
    if request.method not in ("GET", "HEAD"):
        return ""
    path = getattr(request, "path", "") or ""
    if path.startswith(("/auth/", "/admin/")):
        return ""
    name = verified_crawler(request)
    if name:
        request.crawler_verified = name
    return name
