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
import ipaddress
import logging
import re
import secrets
from datetime import timedelta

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
LEDGER_CACHE_KEY = "devtok:ledger:{network}:{day}"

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

#: 激活（2026-12-25）：令牌第一次被客户端带回来（Cookie 验签通过）时写
#: ``last_seen_at``。缓存闸门避免每请求 UPDATE：同一令牌只有第一次会尝试写库。
USED_CACHE_KEY = "devtok:used:{token}"
USED_CACHE_TTL = 30 * 24 * 3600

#: 未激活回收：签发后 ``UNACTIVATED_TTL_SECONDS`` 内没被带回来过的一次性令牌
#: 视为垃圾（爬虫/扫描器不留 Cookie），惰性回收掉。
UNACTIVATED_TTL_SECONDS = 3600
#: 惰性回收闸门：每小时最多跑一次（挂在发号路径上，不新增 cron）。
GC_CACHE_KEY = "devtok:unact:gc"
GC_INTERVAL_SECONDS = 3600
#: 单次回收 DELETE 的行数上限（分批，避免一次删太多）。
GC_BATCH = 500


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
        fam = (
            DeviceToken.objects.filter(token_id=token_id)
            .values_list("issued_ua_family", flat=True)
            .first()
        )
    except Exception:  # pragma: no cover
        return ""
    fam = str(fam or "")
    try:
        cache.set(key, fam, USED_CACHE_TTL)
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

    maybe_purge_unactivated()

    ip = _client_ip(request)
    day = timezone.localdate().strftime("%Y%m%d")
    limit = _policy_value(
        "device_token_issue_per_ip_per_day", DEFAULT_ISSUE_PER_IP_PER_DAY
    )
    count = _bump(ISSUE_CACHE_KEY.format(ip=ip or "unknown", day=day), ISSUE_CACHE_TTL)
    over_limit = bool(limit and count > limit)
    hard_cap = max(1, limit) * 2 if limit else 0
    allow_ledger = count > 0 and (not hard_cap or count <= hard_cap)
    if allow_ledger and hard_cap:
        try:
            address = ipaddress.ip_address(ip)
            network = ipaddress.ip_network((address, 64 if address.version == 6 else 24), strict=False)
        except ValueError:
            network = None
        if network is not None:
            network_count = _bump(LEDGER_CACHE_KEY.format(network=network, day=day), ISSUE_CACHE_TTL)
            network_cap = hard_cap if network.version == 6 else hard_cap * 16
            allow_ledger = 0 < network_count <= network_cap

    # UA 家族哈希：先进缓存（超 hard_cap 不落台账的令牌也能做 UA 比对）
    ua = request.META.get("HTTP_USER_AGENT", "")
    family = _ua_family(ua)
    if family:
        try:
            cache.set(UA_FAMILY_CACHE_KEY.format(token=token_id), family, USED_CACHE_TTL if allow_ledger else ISSUE_CACHE_TTL)
        except Exception:  # pragma: no cover
            pass

    if not allow_ledger:
        return over_limit

    try:
        DeviceToken.objects.create(
            token_id=token_id,
            issued_ip=ip or None,
            issued_ua_family=family,
            over_limit=over_limit,
        )
    except Exception:  # pragma: no cover - DB 抖动不阻断请求
        logger.exception("device_token 台账写入失败 token=%s", token_id)

    return over_limit


# ---------------------------------------------------------------------------
# 激活（用过一次）与未激活回收（2026-12-25）
# ---------------------------------------------------------------------------


def note_used(token_id: str) -> None:
    """令牌被客户端带回来过 → 首次激活写 ``last_seen_at``。

    中间件在 Cookie 验签通过（且**不是**本次新签发）时调用。用 ``cache.add``
    做一次性闸门：同一令牌只有第一次会尝试写库，之后每请求仅一次缓存命中；
    写库条件是 ``last_seen_at IS NULL``，所以只会写第一次。
    """
    if not token_id:
        return
    key = USED_CACHE_KEY.format(token=token_id)
    try:
        if not cache.add(key, 1, timeout=USED_CACHE_TTL):
            return
    except Exception:  # pragma: no cover - 缓存故障：不记
        return

    from .models import DeviceToken

    try:
        DeviceToken.objects.filter(
            token_id=token_id, last_seen_at__isnull=True
        ).update(last_seen_at=timezone.now())
    except Exception:  # pragma: no cover - 激活写入失败不影响请求
        logger.exception("device_token 激活写入失败 token=%s", token_id)
        try:
            cache.delete(key)  # 放手让下次请求重试
        except Exception:  # pragma: no cover
            pass


def purge_unactivated(
    *, now=None, batch: int = GC_BATCH, ttl_seconds: int = UNACTIVATED_TTL_SECONDS
) -> int:
    """回收「签发后 ttl 内从未被带回来过」的令牌台账行，返回删除行数。

    只删 ``last_seen_at IS NULL``（未激活）且 ``revoked_at IS NULL`` 的行
    （封禁台账保留），单次最多删 ``batch`` 行；激活行、封禁行、宽限期内的
    新行都不动。
    """
    from .models import DeviceToken

    cutoff = (now or timezone.now()) - timedelta(seconds=ttl_seconds)
    ids = list(
        DeviceToken.objects.filter(
            last_seen_at__isnull=True,
            revoked_at__isnull=True,
            issued_at__lt=cutoff,
        )
        .order_by("id")
        .values_list("id", flat=True)[:batch]
    )
    if not ids:
        return 0
    deleted, _ = DeviceToken.objects.filter(
        id__in=ids, last_seen_at__isnull=True, revoked_at__isnull=True, issued_at__lt=cutoff,
    ).delete()
    return deleted


def maybe_purge_unactivated() -> None:
    """惰性回收入口：缓存闸门限频（每小时最多一次），挂在发号路径上。

    不新增 cron：新令牌签发正是表在增长的那条路径；宕机或错过时间，
    下次发号按 ``issued_at`` 的时间条件照样能补。
    """
    try:
        if not cache.add(GC_CACHE_KEY, 1, timeout=GC_INTERVAL_SECONDS):
            return
    except Exception:  # pragma: no cover - 缓存故障：跳过本轮
        return
    try:
        removed = 0
        for _ in range(4):
            batch_removed = purge_unactivated()
            removed += batch_removed
            if batch_removed < GC_BATCH:
                break
        if removed:
            logger.info("device_token 未激活回收 %d 行", removed)
    except Exception:  # pragma: no cover - 回收失败不影响请求
        logger.exception("device_token 未激活回收失败")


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
