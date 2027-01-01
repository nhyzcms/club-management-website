"""风控规则清单与规则类（类抽象 + 纯计分，ADR-0053）。

两层分离：
* **规则层（本文件）**：``RiskRule`` ABC + 各类 ``evaluate``，只判断与发信号，**不封禁**；
* **执行层（risk.py / middleware.py）**：规则类不封禁；评分档位 gate 由 middleware
  调用 ``create_score_ban()`` 写入 ``RiskBan``（score_gate，1h→6h→1d）并拦截。

旧 ``BanRule`` / ``BAN_RULES`` 仍保留：给历史 ``RiskBan`` 记录 / 后台 choices /
人工操作做兼容元数据；新规则不再直接使用其 ladder/scope。

加一条规则：
1. 在下面写一个 ``RiskRule`` 子类（声明 name/label/event/emits 等，实现 evaluate）；
2. 把它加进 ``RULES``（显式注册，不用 ``__subclasses__``）；
3. 若发出新信号，在 ``accounts/risk_score.py`` 的 ``SIGNALS`` 补 category/points。
"""
from __future__ import annotations

import hashlib
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import ClassVar

from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest
from django.utils import timezone

from .risk_common import bucket, get_cache, incr, note_stat, once

logger = logging.getLogger("accounts.risk")


# ---------------------------------------------------------------------------
# 历史封禁元数据（RiskBan 台账 / 后台 choices 兼容）
# ---------------------------------------------------------------------------

SCOPE_ALL = "all"
SCOPE_LOGIN = "login"


@dataclass(frozen=True)
class BanRule:
    name: str                        # 规则标识（写进 RiskBan.rule）
    label: str                       # 后台显示名
    scope: str                       # 作用范围：SCOPE_ALL / SCOPE_LOGIN
    ladder: tuple[timedelta, ...]    # 30 天内第 N 次犯 → 第 N 档封禁时长（超出取末档）
    policy_switch: str | None = None  # SitePolicy 的布尔字段名；None = 不单独设开关

    @property
    def stat(self) -> str:
        """日报计数名：r1_scan → ban_r1（与历史统计 key 保持一致）。"""
        return "ban_" + self.name.split("_")[0]


BAN_RULES: dict[str, BanRule] = {
    "r1_scan": BanRule(
        "r1_scan", "扫描敏感路径", SCOPE_ALL,
        (timedelta(hours=24), timedelta(days=7), timedelta(days=30)),
    ),
    "r2_404_flood": BanRule(
        "r2_404_flood", "404 洪水", SCOPE_ALL,
        (timedelta(hours=1), timedelta(hours=6), timedelta(days=1), timedelta(days=7)),
        policy_switch="risk_ban_r2_enabled",
    ),
    "r3_login_spray": BanRule(
        "r3_login_spray", "登录撞库/喷洒", SCOPE_LOGIN,
        (timedelta(hours=1), timedelta(hours=6), timedelta(days=1)),
    ),
    "r6_ua_mismatch": BanRule(
        "r6_ua_mismatch", "设备令牌 UA 不符", SCOPE_ALL,
        (timedelta(hours=1), timedelta(hours=6), timedelta(days=1)),
    ),
    # 评分档位 ≥100 的封禁由 accounts.middleware.RiskGuardMiddleware 直接处理，不再走规则/台账。
}

#: 供 ``RiskBan.RULE_CHOICES`` 用（顺序与 BAN_RULES 一致，值必须保持历史字符串不变）。
RULE_CHOICES = tuple((rule.name, rule.label) for rule in BAN_RULES.values())


# ---------------------------------------------------------------------------
# 阈值 / 规则输入（从 risk.py 移来；risk.py 仍 re-export 兼容旧导入）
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

#: 候选 #2：窗口内 404 的不同路径数（枚举扫描器 vs 正常死链）
DISTINCT_404_WINDOW = 600
DISTINCT_404_THRESHOLD = 30

#: 候选 #4：账号级登录失败跨 IP 聚合（账号被多 IP 试）
LOGIN_MULTI_IP_WINDOW = 3600
LOGIN_MULTI_IP_THRESHOLD = 5

#: 候选 #5：写操作突发且无前置读取
WRITE_BURST_WINDOW = 300
WRITE_BURST_THRESHOLD = 25
WRITE_BURST_READ_RATIO = 0.2
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: R6：设备令牌 UA 家族不符 / 同 IP 多枚令牌阈值
UA_MISMATCH_WINDOW = 3600
UA_MISMATCH_THRESHOLD = 5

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


def _enforce() -> bool:
    """与 ``risk.enforce()`` 同义（这里不 import risk.py，避免循环依赖）。"""
    return bool(getattr(settings, "RISK_BAN_ENABLED", True))


# ---------------------------------------------------------------------------
# 规则上下文与抽象基类
# ---------------------------------------------------------------------------

class RuleEvent(StrEnum):
    RESPONSE = "response"
    LOGIN_FAILURE = "login_failure"
    DEVICE_FLAG = "device_flag"


@dataclass(frozen=True)
class ResponseContext:
    request: HttpRequest
    status_code: int
    ip: str
    prefix: str
    path: str


@dataclass(frozen=True)
class LoginFailureContext:
    request: HttpRequest
    ip: str
    prefix: str
    username: str


@dataclass(frozen=True)
class DeviceFlagContext:
    request: HttpRequest
    token_id: str
    issued: bool
    ip: str = ""
    prefix: str = ""


class RiskRule(ABC):
    """信号规则基类：模板方法 run() 负责开关检查、异常隔离、发信号。"""

    name: ClassVar[str]
    label: ClassVar[str]
    event: ClassVar[RuleEvent]
    emits: ClassVar[tuple[str, ...]] = ()
    policy_switch: ClassVar[str | None] = None
    stat: ClassVar[str | None] = None
    flags: ClassVar[tuple[str, ...]] = ()

    def is_enabled(self) -> bool:
        """没配 policy_switch 的规则恒开；读策略失败按规则关着处理（与旧 rule_enabled 一致）。"""
        if not self.policy_switch:
            return True
        try:
            from common.policy import get_policy

            return bool(getattr(get_policy(), self.policy_switch, True))
        except Exception:  # pragma: no cover - 策略表读不到时按关闭处理
            return False

    def run(self, ctx) -> None:
        """模板方法：规则开关 → evaluate → 单规则异常隔离。"""
        if not self.is_enabled():
            return
        try:
            self.evaluate(ctx)
        except Exception:  # pragma: no cover - 单条规则故障不影响其它规则
            logger.exception("risk rule 异常 name=%s event=%s", self.name, self.event.value)

    @abstractmethod
    def evaluate(self, ctx) -> None:
        """子类只做阈值/判定并调用 self.emit(...)；禁止直接 create_ban。"""

    def emit(self, ctx, signal: str, *, points: int | None = None) -> None:
        """把规则命中记入评分层（延迟 import，避免 risk_score ↔ risk_rules 环）。"""
        try:
            from . import risk_score

            risk_score.note_signal(ctx.prefix, signal, points=points)
        except Exception:  # pragma: no cover - 记分失败不能打断规则内后续副作用（如令牌吊销）
            logger.exception("risk rule emit 异常 name=%s signal=%s", self.name, signal)


# ---------------------------------------------------------------------------
# 响应期规则
# ---------------------------------------------------------------------------

class WriteBurstRule(RiskRule):
    name = "write_burst"
    label = "写操作突发无前置读"
    event = RuleEvent.RESPONSE
    emits = ("write_burst",)
    stat = "write_burst"

    def evaluate(self, ctx: ResponseContext) -> None:
        b = bucket(WRITE_BURST_WINDOW)
        if ctx.request.method in WRITE_METHODS:
            writes = incr(f"rk:wr:{ctx.prefix}:{b}", WRITE_BURST_WINDOW * 2)
            if writes == WRITE_BURST_THRESHOLD:
                reads = int(get_cache(f"rk:rd:{ctx.prefix}:{b}") or 0)
                if reads <= writes * WRITE_BURST_READ_RATIO:
                    note_stat("write_burst")
                    self.emit(ctx, "write_burst")
        else:
            incr(f"rk:rd:{ctx.prefix}:{b}", WRITE_BURST_WINDOW * 2)


class R1ScanRule(RiskRule):
    name = "r1_scan"
    label = "扫描敏感路径"
    event = RuleEvent.RESPONSE
    emits = ("r1_scan",)
    stat = "scan_hit"

    def evaluate(self, ctx: ResponseContext) -> None:
        if not SCAN_PATH_RE.search(ctx.path):
            return
        note_stat("scan_hit")
        hits = incr(f"rk:sc:{ctx.prefix}:{bucket(SCAN_WINDOW)}", SCAN_WINDOW * 2)
        if hits >= SCAN_THRESHOLD:
            self.emit(ctx, "r1_scan")


def _ratio_ok(prefix: str, window: int, not_found: int) -> bool:
    total = int(
        get_cache(f"rk:rq:{'f' if window == FLOOD_FAST_WINDOW else 's'}:{prefix}:{bucket(window)}") or 0
    )
    if total < FLOOD_MIN_SAMPLES:
        return False
    return (not_found / total) >= FLOOD_RATIO


class R2FloodRule(RiskRule):
    name = "r2_404_flood"
    label = "404 洪水"
    event = RuleEvent.RESPONSE
    emits = ("r2_404_flood",)
    policy_switch = "risk_ban_r2_enabled"
    stat = "not_found"

    def evaluate(self, ctx: ResponseContext) -> None:
        if ctx.status_code != 404:
            return
        # 已验证爬虫的公开抓取不参与 404 洪水计分（爬虫按链接抓，撞死链是常态）。
        if getattr(ctx.request, "crawler_verified", ""):
            from . import crawler

            if crawler.exempt_active():
                return
        note_stat("not_found")
        fast_404 = incr(
            f"rk:r4:f:{ctx.prefix}:{bucket(FLOOD_FAST_WINDOW)}", FLOOD_FAST_WINDOW * 2
        )
        slow_404 = incr(
            f"rk:r4:s:{ctx.prefix}:{bucket(FLOOD_SLOW_WINDOW)}", FLOOD_SLOW_WINDOW * 2
        )
        if fast_404 >= FLOOD_FAST_THRESHOLD and _ratio_ok(ctx.prefix, FLOOD_FAST_WINDOW, fast_404):
            self.emit(ctx, "r2_404_flood")
        elif slow_404 >= FLOOD_SLOW_THRESHOLD and _ratio_ok(ctx.prefix, FLOOD_SLOW_WINDOW, slow_404):
            self.emit(ctx, "r2_404_flood")


class R404DistinctRule(RiskRule):
    name = "r404_distinct"
    label = "404 不同路径枚举"
    event = RuleEvent.RESPONSE
    emits = ("r404_distinct",)

    def evaluate(self, ctx: ResponseContext) -> None:
        if ctx.status_code != 404:
            return
        path = ctx.path or ""
        if path.startswith(("/static/", "/media/", "/favicon")):
            return
        digest = hashlib.sha1(path.encode("utf-8", "replace")).hexdigest()[:16]
        b = bucket(DISTINCT_404_WINDOW)
        seen = f"rk:r404p:{ctx.prefix}:{b}:{digest}"
        if not cache.add(seen, 1, timeout=DISTINCT_404_WINDOW * 2):
            return
        n = incr(f"rk:r404n:{ctx.prefix}:{b}", DISTINCT_404_WINDOW * 2)
        if n >= DISTINCT_404_THRESHOLD:
            self.emit(ctx, "r404_distinct")


# ---------------------------------------------------------------------------
# 登录失败期规则
# ---------------------------------------------------------------------------

class R3LoginSprayRule(RiskRule):
    name = "r3_login_spray"
    label = "登录撞库/喷洒"
    event = RuleEvent.LOGIN_FAILURE
    emits = ("r3_login_spray",)
    stat = "login_spray"

    def evaluate(self, ctx: LoginFailureContext) -> None:
        b = bucket(LOGIN_WINDOW)
        fails = incr(f"rk:lf:{ctx.prefix}:{b}", LOGIN_WINDOW * 2)

        # 用户名集合必须**每次都记**：只在达到失败阈值之后再记的话，集合里永远只有
        # 最后一次的那个名字，"换着用户名试"这个特征就消失了（最初的实现就是错的）。
        key = f"rk:lu:{ctx.prefix}:{b}"
        names = get_cache(key, [])
        if not isinstance(names, list):
            names = []
        username = (ctx.username or "")[:150]
        if username and username not in names and len(names) < 50:
            names.append(username)
            try:
                cache.set(key, names, LOGIN_WINDOW * 2)
            except Exception:  # pragma: no cover
                pass

        if fails < LOGIN_FAIL_THRESHOLD or len(names) < LOGIN_USERNAME_THRESHOLD:
            return
        note_stat("login_spray")
        self.emit(ctx, "r3_login_spray")


class LoginMultiIpRule(RiskRule):
    name = "login_fail_multi_ip"
    label = "同账号多 IP 登录失败"
    event = RuleEvent.LOGIN_FAILURE
    emits = ("login_fail_multi_ip",)

    def evaluate(self, ctx: LoginFailureContext) -> None:
        username = (ctx.username or "")[:150]
        if not username:
            return
        ub = bucket(LOGIN_MULTI_IP_WINDOW)
        ukey = f"rk:lfp:{username}:{ub}"
        ips = get_cache(ukey, [])
        if not isinstance(ips, list):
            ips = []
        if ctx.prefix not in ips and len(ips) < 50:
            ips.append(ctx.prefix)
            cache.set(ukey, ips, LOGIN_MULTI_IP_WINDOW * 2)
        if len(ips) >= LOGIN_MULTI_IP_THRESHOLD:
            self.emit(ctx, "login_fail_multi_ip")


# ---------------------------------------------------------------------------
# 设备令牌信号规则（保留令牌吊销；不再封 IP）
# ---------------------------------------------------------------------------

class NewTokenBurstRule(RiskRule):
    name = "new_token_burst"
    label = "新令牌爆发"
    event = RuleEvent.DEVICE_FLAG
    emits = ("new_token_burst",)
    flags = ("new_token_burst",)
    stat = "flag_token_burst"

    def evaluate(self, ctx: DeviceFlagContext) -> None:
        note_stat("flag_token_burst")
        self.emit(ctx, "new_token_burst")


def _revoke_token(ctx: DeviceFlagContext, flag: str) -> None:
    """吊销设备令牌（缓存镜像 + 台账）；不是 IP 封禁。"""
    if not (_enforce() and ctx.token_id):
        return
    from .device_token import mark_revoked

    mark_revoked(ctx.token_id)
    try:
        from .models import DeviceToken

        DeviceToken.objects.filter(token_id=ctx.token_id, revoked_at__isnull=True).update(
            revoked_at=timezone.now(), risk_flags={flag: True},
        )
    except Exception:  # pragma: no cover - 台账缺失不影响主流程
        logger.exception("device token %s 落库失败 token=%s", flag, ctx.token_id)


class IpHopRule(RiskRule):
    name = "ip_hop"
    label = "令牌跳 IP"
    event = RuleEvent.DEVICE_FLAG
    emits = ("ip_hop",)
    flags = ("ip_hop",)
    stat = "flag_ip_hop"

    def evaluate(self, ctx: DeviceFlagContext) -> None:
        note_stat("flag_ip_hop")
        self.emit(ctx, "ip_hop")
        _revoke_token(ctx, "ip_hop")


class UaMismatchRule(RiskRule):
    name = "r6_ua_mismatch"
    label = "设备令牌 UA 不符"
    event = RuleEvent.DEVICE_FLAG
    emits = ("ua_mismatch", "r6_ua_mismatch")
    flags = ("ua_mismatch",)
    stat = "flag_ua_mismatch"

    def evaluate(self, ctx: DeviceFlagContext) -> None:
        note_stat("flag_ua_mismatch")
        self.emit(ctx, "ua_mismatch")
        _revoke_token(ctx, "ua_mismatch")
        # 每个令牌只在第一次被吊销时给 IP 计 1 次；否则吊销后每个请求都再触发一次。
        if not once(f"rk:uari:{ctx.token_id}", UA_MISMATCH_WINDOW * 2):
            return
        if not ctx.prefix:
            return
        hits = incr(f"rk:ua:{ctx.prefix}:{bucket(UA_MISMATCH_WINDOW)}", UA_MISMATCH_WINDOW * 2)
        if hits >= UA_MISMATCH_THRESHOLD:
            self.emit(ctx, "r6_ua_mismatch")


# ---------------------------------------------------------------------------
# 显式注册表（顺序固定；不要用 __subclasses__ 自动发现）
# ---------------------------------------------------------------------------

RULES: tuple[RiskRule, ...] = (
    WriteBurstRule(),
    R1ScanRule(),
    R2FloodRule(),
    R404DistinctRule(),
    R3LoginSprayRule(),
    LoginMultiIpRule(),
    NewTokenBurstRule(),
    IpHopRule(),
    UaMismatchRule(),
)

RULES_BY_EVENT: dict[RuleEvent, tuple[RiskRule, ...]] = {
    event: tuple(rule for rule in RULES if rule.event is event)
    for event in RuleEvent
}

DEVICE_RULES_BY_FLAG: dict[str, tuple[RiskRule, ...]] = {
    flag: tuple(rule for rule in RULES if flag in rule.flags)
    for flag in ("new_token_burst", "ip_hop", "ua_mismatch")
}
