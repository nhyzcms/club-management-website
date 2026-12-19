"""统一设备标识 ``device_token``（ADR-0047）。

取代旧的两套并行标识：

* 前端生成的 ``X-Device-Id``（UUID，存 localStorage，每个请求手动挂头）
* 服务端下发的 ``club_device`` Cookie（32 位 hex）

新令牌由服务端签发、HMAC 签名、HttpOnly Cookie 承载。DB 里只存 **id 部分**
（32 hex）——``UserSession.device_id`` 是 ``max_length=40``，签名不能拼进存库
的值。

值形状::

    device_token = <id>.<sig>
    id  : 32 位小写 hex（secrets.token_hex(16)，128 bit）
    sig : 16 位小写 hex（HMAC-SHA256 前 8 字节，64 bit）

不用 ``django.core.signing.dumps()``：它把时间戳编进值里，同一设备每次重签
得到的字符串都不同，设备身份会漂移；分段拼接在 id 不变时签名稳定。

技术边界（写在这里是为了让后来者别把它当成比实际更强的东西）：

* 浏览器没有硬件 ID，这只是一个应用层身份；
* 清 Cookie / 无痕 / 代理池可以绕过，签名只提高伪造成本；
* 「丢弃再获取新令牌」只能靠发号限流压制（见 ``issue_token``）。
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

#: 默认 Cookie 名。旧名 ``club_device`` 只在清理阶段被读取（用于 delete）。
COOKIE_NAME = "device_token"


def cookie_name() -> str:
    """实际使用的 Cookie 名（test 环境带 ``test_`` 前缀，见 settings._cookie_names）。

    运行时读 settings 而不是模块常量：`override_settings` 在测试里也要生效。
    """
    return getattr(settings, "DEVICE_TOKEN_COOKIE_NAME", "") or COOKIE_NAME
LEGACY_COOKIE_NAME = "club_device"
COOKIE_MAX_AGE = 2 * 365 * 24 * 3600

TOKEN_ID_RE = re.compile(r"[0-9a-f]{32}")
SIG_HEX_LEN = 16
SIGNING_CONTEXT = "device-token:v1:"
MAX_COOKIE_VALUE_LEN = 128

#: 发号计数（每 IP 每日新签发数）。缓存不可用时降级为不计数。
ISSUE_CACHE_KEY = "devtok:issue:{ip}:{day}"
ISSUE_CACHE_TTL = 48 * 3600

#: 风控：同 IP 每小时新令牌数 / 同令牌每日 IP 跳变数。
BURST_CACHE_KEY = "devtok:ipnew:{ip}:{hour}"
BURST_CACHE_TTL = 2 * 3600
LAST_IP_CACHE_KEY = "devtok:lastip:{token}"
LAST_IP_CACHE_TTL = 24 * 3600
HOP_CACHE_KEY = "devtok:iphop:{token}:{day}"
HOP_CACHE_TTL = 48 * 3600
#: 管理员封禁的令牌（缓存镜像，避免每请求查库）。
REVOKE_CACHE_KEY = "devtok:revoked:{token}"

#: R6：UA 家族哈希（抹掉版本号后的 UA 摘要）。签发时写缓存 + 台账 risk_flags，
#: 请求时比对——不一致即「同令牌换了客户端」。
UA_FAMILY_CACHE_KEY = "devtok:uafam:{token}"
_UA_VERSION_RE = re.compile(r"\d+(?:[._]\d+)*")

#: 默认阈值（policy 未配置时的兜底；实际值走 RateLimitPolicy）。
DEFAULT_ISSUE_PER_IP_PER_DAY = 10
DEFAULT_NEW_TOKEN_BURST_PER_IP_PER_HOUR = 5
DEFAULT_IP_HOP_PER_DAY = 15


def _signing_key() -> bytes:
    """签名密钥：优先独立 env，缺失时从 ``SECRET_KEY`` 派生。

    独立 env 的意义是「轮换 SECRET_KEY 不会让所有设备令牌失效」。回退派生
    只在未配置时生效，避免「升级时忘了加 env」直接变成整站不可用。
    """
    raw = (getattr(settings, "DEVICE_TOKEN_SIGNING_KEY", "") or "").strip()
    if not raw:
        raw = f"device-token-fallback:{settings.SECRET_KEY}"
    return hashlib.sha256(raw.encode()).digest()


def new_token_id() -> str:
    return secrets.token_hex(16)


def sign(token_id: str) -> str:
    msg = (SIGNING_CONTEXT + token_id).encode()
    return hmac.new(_signing_key(), msg, hashlib.sha256).hexdigest()[:SIG_HEX_LEN]


def build_cookie_value(token_id: str) -> str:
    return f"{token_id}.{sign(token_id)}"


def verify_cookie_value(raw: str) -> str:
    """合法则返回 ``token_id``，否则返回空串。不查库。"""
    raw = (raw or "").strip()
    if not raw or len(raw) > MAX_COOKIE_VALUE_LEN:
        return ""
    parts = raw.split(".")
    if len(parts) != 2:
        return ""
    token_id, sig = parts
    if not TOKEN_ID_RE.fullmatch(token_id):
        return ""
    if not hmac.compare_digest(sig, sign(token_id)):
        return ""
    return token_id


def is_revoked(token_id: str) -> bool:
    """管理员封禁的令牌（缓存镜像；缓存不可用时视为未封禁）。"""
    if not token_id:
        return False
    try:
        return bool(cache.get(REVOKE_CACHE_KEY.format(token=token_id)))
    except Exception:  # pragma: no cover
        return False


def mark_revoked(token_id: str) -> None:
    try:
        cache.set(REVOKE_CACHE_KEY.format(token=token_id), 1, None)
    except Exception:  # pragma: no cover
        pass


def device_token_from_request(request) -> str:
    """读中间件挂上的令牌 id。

    中间件在**请求阶段**就赋值，所以首访即提交的请求也能拿到；DRF 的
    ``Request.__getattr__`` 会代理到内层 ``HttpRequest``，两类视图都能用。
    """
    return (getattr(request, "device_token", "") or "").strip()


# ---------------------------------------------------------------------------
# 发号台账与发号限流
# ---------------------------------------------------------------------------


def _ua_hash(ua: str) -> str:
    """UA 只存摘要：够识别「同一 UA 批量发号」，不扩大隐私面。"""
    if not ua:
        return ""
    return hashlib.sha256(("ua:" + ua).encode()).hexdigest()[:32]


def _ua_family(ua: str) -> str:
    """UA 家族哈希：把版本号数字抹掉再哈希。

    为什么要抹版本号：完整 UA 摘要里带着浏览器版本（Chrome/145 → Chrome/146），
    浏览器一次自动升级就会整个变掉——拿完整摘要判「UA 不符」的话，每个长期令牌
    在浏览器升级后都会被判成「不符」。抹掉数字后：同浏览器升级不触发，
    Chrome→Firefox / Windows→Linux 这种「换了客户端」才会。
    """
    if not ua:
        return ""
    family = _UA_VERSION_RE.sub("", ua)
    return hashlib.sha256(("uafam:" + family).encode()).hexdigest()[:32]


def ua_family_of(token_id: str) -> str:
    """令牌签发时的 UA 家族哈希（缓存优先，miss 时查台账一次并回填）。"""
    if not token_id:
        return ""
    key = UA_FAMILY_CACHE_KEY.format(token=token_id)
    try:
        fam = cache.get(key)
    except Exception:  # pragma: no cover
        fam = None
    if fam is not None:
        return str(fam or "")
    from .models import DeviceToken

    try:
        flags = (
            DeviceToken.objects.filter(token_id=token_id)
            .values_list("risk_flags", flat=True)
            .first()
        )
    except Exception:  # pragma: no cover
        return ""
    fam = ""
    if isinstance(flags, dict):
        fam = str(flags.get("ua_family") or "")
    try:
        cache.set(key, fam, None)
    except Exception:  # pragma: no cover
        pass
    return fam


def _client_ip(request) -> str:
    """与全站同源：生产取 XFF 第一跳（nginx 写入）。延迟导入避免循环。"""
    from .utils import get_client_ip

    return get_client_ip(request) or ""


def _policy_value(field: str, default: int) -> int:
    try:
        from common.policy import get_policy

        return int(getattr(get_policy(), field, default))
    except Exception:  # pragma: no cover - 策略表未就绪时不影响签发
        return default


def _bump(cache_key: str, ttl: int) -> int:
    """自增并返回当前值；缓存不可用时返回 0（调用方视为「未超限」）。"""
    try:
        cache.add(cache_key, 0, timeout=ttl)
        return int(cache.incr(cache_key))
    except Exception:  # pragma: no cover - 缓存故障只降级，不阻断
        return 0


def record_issue(token_id: str, request) -> bool:
    """登记新令牌并发号计数。返回 ``True`` 表示已超该 IP 的日配额。

    台账写入失败不抛：令牌照样可用，只是风控侧置信度低。

    **表增长护栏**：超过日配额后仍会签发，但同一 IP 每天最多写
    ``2 × limit`` 行台账。爬虫每次清 Cookie 会无限制造新令牌，不设上限
    这张表会被灌满；超限之后的令牌只在缓存里计数，不再落库。
    """
    from .models import DeviceToken

    ip = _client_ip(request)
    day = timezone.localdate().strftime("%Y%m%d")
    limit = _policy_value(
        "device_token_issue_per_ip_per_day", DEFAULT_ISSUE_PER_IP_PER_DAY
    )
    count = _bump(ISSUE_CACHE_KEY.format(ip=ip or "unknown", day=day), ISSUE_CACHE_TTL)
    over_limit = bool(limit and count > limit)

    # UA 家族哈希：先进缓存（超 hard_cap 不落台账的令牌也能做 UA 比对）
    ua = request.META.get("HTTP_USER_AGENT", "")
    family = _ua_family(ua)
    if family:
        try:
            cache.set(UA_FAMILY_CACHE_KEY.format(token=token_id), family, None)
        except Exception:  # pragma: no cover
            pass

    hard_cap = max(1, limit) * 2 if limit else 0
    if hard_cap and count > hard_cap:
        return over_limit

    try:
        DeviceToken.objects.create(
            token_id=token_id,
            issued_ip=ip or None,
            issued_ua_hash=_ua_hash(ua),
            risk_flags={"ua_family": family} if family else {},
            over_limit=over_limit,
        )
    except Exception:  # pragma: no cover - DB 抖动不阻断请求
        logger.exception("device_token 台账写入失败 token=%s", token_id)

    return over_limit


def assess_request(request, token_id: str) -> list[str]:
    """轻量风控信号（只读缓存 + 偶发计数），返回标记列表。

    只做能在中间件里廉价完成的几条；「同 IP + 同令牌高频」交给
    限流层，避免两套计数漂移。

    信号：``new_token_burst``（同 IP 发号爆发）、``ip_hop``（同令牌跳 IP）、
    ``ua_mismatch``（同令牌换了 UA 家族——cookie 被搬到别的浏览器 / 设备）。
    """
    flags: list[str] = []
    ip = _client_ip(request)
    day = timezone.localdate().strftime("%Y%m%d")
    hour = timezone.localtime().strftime("%Y%m%d%H")

    # R1：同 IP 每小时新令牌爆发（签发时已计数，这里只读）
    if ip:
        burst_limit = _policy_value(
            "new_token_burst_per_ip_per_hour", DEFAULT_NEW_TOKEN_BURST_PER_IP_PER_HOUR
        )
        try:
            burst = cache.get(BURST_CACHE_KEY.format(ip=ip, hour=hour)) or 0
        except Exception:  # pragma: no cover
            burst = 0
        if burst_limit and int(burst) >= burst_limit:
            flags.append("new_token_burst")

    # R2：同令牌每天 IP 跳变
    hop_limit = _policy_value("device_ip_hop_per_day", DEFAULT_IP_HOP_PER_DAY)
    if ip and token_id and hop_limit:
        last_key = LAST_IP_CACHE_KEY.format(token=token_id)
        try:
            last_ip = cache.get(last_key)
            if last_ip and last_ip != ip:
                hops = _bump(HOP_CACHE_KEY.format(token=token_id, day=day), HOP_CACHE_TTL)
                if hops > hop_limit:
                    flags.append("ip_hop")
            if last_ip != ip:
                cache.set(last_key, ip, LAST_IP_CACHE_TTL)
        except Exception:  # pragma: no cover
            pass

    # R6：同令牌 UA 家族不符（cookie 被搬到别的浏览器 / 设备）
    if token_id:
        expected_family = ua_family_of(token_id)
        current_family = _ua_family(request.META.get("HTTP_USER_AGENT", ""))
        if expected_family and current_family and expected_family != current_family:
            flags.append("ua_mismatch")

    return flags


def note_issue_burst(request) -> None:
    """签发时给「同 IP 新令牌」计数（R1 的数据源）。"""
    ip = _client_ip(request)
    if not ip:
        return
    hour = timezone.localtime().strftime("%Y%m%d%H")
    _bump(BURST_CACHE_KEY.format(ip=ip, hour=hour), BURST_CACHE_TTL)
