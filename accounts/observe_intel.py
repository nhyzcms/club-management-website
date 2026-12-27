"""观察档（observe）外部 IP 情报适配（ipchaxun.com.cn，2026-12-27）。

观察档（30–59 分）原本只计分、不做任何事。现在：某个 IP 前缀的分数落在
observe 档时，异步向 ipchaxun Open API 查一次 IP 情报（归属地 / ASN /
`proxy_score` / `is_hosting` / `threat_intel` / `risk_factors`），
结果缓存 24h，在后台「风控系统 → 评分状态」页展示。

原则：
- **只读观察，不改分档、不拦截**（情报仅展示，后续要不要参与评分由人决定）；
- 失败 fail-open：任何异常都吞掉，绝不影响计分/请求；
- 配额保护：同一前缀 24h 只查一次、每日查询上限（后台可配）、
  429/401/409/5xx 进入短暂退避；无 API Key 时退回公开接口（匿名限流 60/min）；
- 查询在后台线程里做，不阻塞请求。
"""
from __future__ import annotations

import ipaddress
import json
import logging
import random
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.core.cache import cache
from django.utils import timezone

from accounts.risk import note_stat

logger = logging.getLogger(__name__)

OPEN_ENDPOINT = "https://www.ipchaxun.com.cn/api/v1/open/query"
PUBLIC_ENDPOINT = "https://www.ipchaxun.com.cn/api/v1/query"
HTTP_TIMEOUT = 5

INTEL_TTL = 24 * 3600
JOB_TTL = 1800  # 占位 30 分钟：失败后还有机会重试（配合 FAIL_TTL / 退避）
FAIL_TTL = 300
BACKOFF_TTL = 600  # 429 / 配额 / 鉴权错误：10 分钟内不再尝试
BACKOFF_SOFT_TTL = 120  # 5xx / 网络错误

BACKOFF_KEY = "rk:intel:backoff"
LAST_ERROR_KEY = "rk:intel:last_error"


def _policy():
    try:
        from common.policy import get_policy

        return get_policy()
    except Exception:  # pragma: no cover
        return None


def enabled() -> bool:
    """观察情报开关（后台「风控系统」→ RiskPolicy.observe_intel_enabled）。"""
    policy = _policy()
    return bool(getattr(policy, "observe_intel_enabled", False)) if policy else False


def api_key() -> str:
    policy = _policy()
    key = getattr(policy, "ipchaxun_api_key", "") if policy else ""
    return str(key or "").strip()


def daily_limit() -> int:
    policy = _policy()
    try:
        return max(1, int(getattr(policy, "observe_intel_daily_limit", 200) or 200))
    except Exception:
        return 200


def high_band_probability() -> int:
    """高分档（≥60 分）按概率查情报的百分比（0–100，默认 50）。"""
    policy = _policy()
    try:
        return max(0, min(100, int(getattr(policy, "observe_intel_high_band_probability", 50))))
    except Exception:  # pragma: no cover
        return 50


def intel_key(prefix: str) -> str:
    return f"rk:intel:v1:{prefix}"


def _job_key(prefix: str) -> str:
    return f"rk:intel:job:{prefix}"


def _fail_key(prefix: str) -> str:
    return f"rk:intel:fail:{prefix}"


def _day_calls_key() -> str:
    return f"rk:intel:calls:{timezone.localdate():%Y%m%d}"


def query_ip(prefix: str) -> str:
    """前缀 → 可查询的 IP：IPv4 /32 取本地址；IPv6 /64 取网络首地址。"""
    try:
        return str(ipaddress.ip_network(prefix, strict=False).network_address)
    except ValueError:
        return prefix.split("/", 1)[0]


def normalize(data: dict) -> dict:
    """从 ipchaxun 响应里挑出后台展示需要的字段（省缓存空间）。"""
    if not isinstance(data, dict):
        return {}
    asn = data.get("as") or {}
    country = data.get("country") or {}
    threat = data.get("threat_intel") or {}
    factors = []
    for item in (data.get("risk_factors") or [])[:8]:
        if isinstance(item, str):
            factors.append(item[:80])
        elif isinstance(item, dict):
            label = item.get("name") or item.get("reason") or item.get("label")
            if label:
                factors.append(str(label)[:80])
            else:
                try:
                    factors.append(json.dumps(item, ensure_ascii=False)[:80])
                except Exception:  # pragma: no cover
                    factors.append(str(item)[:80])
        else:
            factors.append(str(item)[:80])
    location = data.get("location") or {}

    def _dict(value):
        return value if isinstance(value, dict) else {}

    registered = _dict(data.get("registered_country"))
    continent = _dict(data.get("continent"))
    origin_raw = _dict(data.get("origin"))
    geo_raw = _dict(data.get("geo_cn"))
    division = _dict(geo_raw.get("division"))
    network = _dict(data.get("network_intel"))
    bgp = _dict(network.get("bgp"))
    rdap = _dict(network.get("rdap"))
    pdb = _dict(network.get("peeringdb"))
    type_sources = []
    for item in (data.get("type_sources") or [])[:5]:
        if isinstance(item, dict):
            type_sources.append({
                "name": str(item.get("name") or "")[:120],
                "evidence": str(item.get("evidence") or "")[:120],
            })
    factor_details = []
    for item in (data.get("risk_factors") or [])[:8]:
        if isinstance(item, dict):
            factor_details.append({
                "code": str(item.get("code") or "")[:40],
                "label": str(item.get("label") or item.get("name") or "")[:120],
                "level": str(item.get("level") or "")[:20],
                "detail": str(item.get("detail") or item.get("reason") or "")[:200],
            })
    return {
        "ip": str(data.get("ip") or ""),
        "addr": str(data.get("addr") or ""),
        "type_confidence": data.get("type_confidence"),
        "type_sources": type_sources,
        "registered_country": {
            "code": str(registered.get("code") or ""),
            "name": str(registered.get("name") or ""),
        },
        "continent": {
            "code": str(continent.get("code") or ""),
            "name": str(continent.get("name") or ""),
        },
        "origin": {
            "type": str(origin_raw.get("type") or ""),
            "registered_country": str(origin_raw.get("registered_country") or ""),
            "actual_country": str(origin_raw.get("actual_country") or ""),
            "asn_country": str(origin_raw.get("asn_country") or ""),
            "registry": str(origin_raw.get("registry") or ""),
            "allocated_date": str(origin_raw.get("allocated_date") or ""),
            "source": str(origin_raw.get("source") or ""),
            "reason": str(origin_raw.get("reason") or "")[:300],
        },
        "geo_cn": {
            "division_full": " · ".join(str(x) for x in (division.get("full") or [])[:4]),
            "division_short": " · ".join(str(x) for x in (division.get("short") or [])[:4]),
            "division_code": geo_raw.get("division_code"),
            "isp": str(geo_raw.get("isp") or ""),
        },
        "network_intel": {
            "bgp": {
                "prefix": str(bgp.get("prefix") or ""),
                "asns": [x for x in (bgp.get("asns") or [])[:6]],
                "country_code": str(bgp.get("country_code") or ""),
                "registry": str(bgp.get("registry") or ""),
                "allocated_at": str(bgp.get("allocated_at") or ""),
            },
            "rdap": {
                "name": str(rdap.get("name") or ""),
                "handle": str(rdap.get("handle") or ""),
                "type": str(rdap.get("type") or ""),
                "country_code": str(rdap.get("country_code") or ""),
                "start_address": str(rdap.get("start_address") or ""),
                "end_address": str(rdap.get("end_address") or ""),
            },
            "peeringdb": {
                "asn": pdb.get("asn"),
                "name": str(pdb.get("name") or ""),
                "info_type": str(pdb.get("info_type") or ""),
                "website": str(pdb.get("website") or ""),
                "updated_at": str(pdb.get("updated_at") or ""),
            },
        },
        "risk_factor_details": factor_details,
        "powered_by": str(data.get("powered_by") or ""),
        "type": str(data.get("type") or ""),
        "type_reason": str(data.get("type_reason") or ""),
        "proxy_score": data.get("proxy_score"),
        "is_hosting": bool(data.get("is_hosting")) if data.get("is_hosting") is not None else None,
        "asn": {
            "number": asn.get("number"),
            "name": str(asn.get("name") or ""),
            "info": str(asn.get("info") or ""),
        },
        "country": {
            "code": str(country.get("code") or ""),
            "name": str(country.get("name") or ""),
        },
        "subdivision": str(data.get("subdivision") or ""),
        "city": str(data.get("city") or ""),
        "location": {
            "latitude": location.get("latitude"),
            "longitude": location.get("longitude"),
            "time_zone": str(location.get("time_zone") or ""),
            "accuracy_radius": location.get("accuracy_radius"),
        },
        "threat": {
            "listed": bool(threat.get("listed")),
            "score": threat.get("score"),
            "level": str(threat.get("level") or ""),
            "updated_at": str(threat.get("updated_at") or ""),
        },
        "risk_factors": factors,
        "fetched_at": timezone.now().isoformat(timespec="seconds"),
    }


def get_intel(prefix: str) -> dict | None:
    """读缓存里的情报（没有返回 None）。"""
    try:
        value = cache.get(intel_key(prefix))
    except Exception:  # pragma: no cover
        return None
    return value if isinstance(value, dict) else None


def fetch_intel(prefix: str, key: str | None = None, *, timeout: float = HTTP_TIMEOUT) -> dict:
    """真正发起 HTTP 查询；有 API Key 走 Open API，否则走公开接口。失败抛异常。"""
    api_key_value = api_key() if key is None else key
    ip = query_ip(prefix)
    params = urlencode({"ip": ip})
    if api_key_value:
        url = f"{OPEN_ENDPOINT}?{params}"
        headers = {"X-API-Key": api_key_value, "Accept": "application/json"}
    else:
        url = f"{PUBLIC_ENDPOINT}?{params}"
        headers = {"Accept": "application/json"}
    req = Request(url, headers=headers, method="GET")
    with urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 固定 https 域名
        raw = resp.read()
    data = json.loads(raw.decode("utf-8", "replace"))
    return normalize(data)


def _record_failure(prefix: str, exc: Exception) -> None:
    try:
        note_stat("intel_fail")
    except Exception:  # pragma: no cover
        pass
    code = getattr(exc, "code", None)
    try:
        cache.set(_fail_key(prefix), str(code or type(exc).__name__)[:120], FAIL_TTL)
        if code in (401, 403, 409, 429):
            cache.set(BACKOFF_KEY, int(time.time()), BACKOFF_TTL)
        elif isinstance(code, int) and code >= 500:
            cache.set(BACKOFF_KEY, int(time.time()), BACKOFF_SOFT_TTL)
        cache.set(
            LAST_ERROR_KEY,
            {"at": timezone.now().isoformat(timespec="seconds"), "status": code,
             "error": str(exc)[:200], "prefix": prefix},
            7 * 24 * 3600,
        )
    except Exception:  # pragma: no cover
        pass


def _record_observation(intel: dict, source: str, prefix: str = "") -> None:
    """落库一条观察记录（失败吞掉，不影响主流程）。"""
    try:
        from riskboard.intel_store import record_observation

        ip = str((intel or {}).get("ip") or "")
        if not ip and prefix:
            ip = query_ip(prefix)
        record_observation(ip, intel, source=source, prefix=prefix)
    except Exception:  # pragma: no cover - 落库失败不影响观察/定位
        logger.exception("observe_intel 记录观察失败 prefix=%s", prefix)


def fetch_and_store(prefix: str) -> dict | None:
    """查询并写入缓存（工作线程 / 测试直接用）。失败记录退避，返回 None。"""
    try:
        intel = fetch_intel(prefix)
    except Exception as exc:  # noqa: BLE001 - 外部接口失败一律吞掉（fail-open）
        _record_failure(prefix, exc)
        return None
    try:
        cache.set(intel_key(prefix), intel, INTEL_TTL)
    except Exception:  # pragma: no cover
        pass
    try:
        note_stat("intel_hit")
    except Exception:  # pragma: no cover
        pass
    _record_observation(intel, "observe", prefix=prefix)
    return intel


def _worker(prefix: str) -> None:
    try:
        fetch_and_store(prefix)
    except Exception:  # pragma: no cover
        logger.exception("observe_intel worker failed prefix=%s", prefix)


def _reserve_budget() -> bool:
    """占今日一次查询预算（失败/退避时返回 False）。"""
    try:
        if cache.get(BACKOFF_KEY):
            return False
        day_key = _day_calls_key()
        cache.add(day_key, 0, timeout=2 * 24 * 3600)
        used = int(cache.incr(day_key) or 0)
    except Exception:  # pragma: no cover - 缓存故障直接跳过
        return False
    return used <= daily_limit()


def schedule(prefix: str) -> bool:
    """observe 档命中时调用：满足条件就起后台线程查一次；不阻塞、不抛异常。"""
    if not prefix or not enabled():
        return False
    try:
        if cache.get(intel_key(prefix)) or cache.get(_fail_key(prefix)):
            return False
        if cache.get(BACKOFF_KEY):
            return False
        if not cache.add(_job_key(prefix), 1, timeout=JOB_TTL):
            return False
    except Exception:  # pragma: no cover - 缓存故障直接跳过
        return False
    if not _reserve_budget():
        return False
    try:
        note_stat("intel_query")
    except Exception:  # pragma: no cover
        pass
    try:
        threading.Thread(
            target=_worker, args=(prefix,), daemon=True, name="risk-observe-intel",
        ).start()
    except Exception:  # pragma: no cover
        logger.exception("observe_intel 启动线程失败 prefix=%s", prefix)
        return False
    return True


def schedule_high_band(prefix: str) -> bool:
    """分数进入比观察更高的档位（≥60：challenge/throttle/ban）时按概率查一次情报。

    每个前缀每个小时桶最多抽一次（不管中没中都不重复抽），避免信号累加时反复触发；
    概率来自 RiskPolicy.observe_intel_high_band_probability（0–100）。
    """
    if not prefix or not enabled():
        return False
    chance = high_band_probability()
    if chance <= 0:
        return False
    try:
        bucket = int(time.time() // 3600)
        roll_key = f"rk:intel:roll:{bucket}:{prefix}"
        if not cache.add(roll_key, 1, timeout=3600):
            return False
    except Exception:  # pragma: no cover - 缓存故障不查
        return False
    if chance < 100 and random.random() * 100 >= chance:
        return False
    return schedule(prefix)


def lookup_intel(ip: str, *, timeout: float = HTTP_TIMEOUT) -> dict | None:
    """同步查询单个 IP 情报（安全中心 geolocate 用）。

    仅当配置了 API Key 时才发请求（没 Key 返回 None → 调用方退回 ip2region）；
    带 24h 缓存、退避和每日预算（与观察档共用 observe_intel_daily_limit）。
    """
    if not ip or not api_key():
        return None
    try:
        cached = cache.get(intel_key(ip))
        if isinstance(cached, dict):
            return cached
    except Exception:  # pragma: no cover
        pass
    if not _reserve_budget():
        return None
    try:
        intel = fetch_intel(ip, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - fail-open
        _record_failure(ip, exc)
        return None
    try:
        cache.set(intel_key(ip), intel, INTEL_TTL)
    except Exception:  # pragma: no cover
        pass
    try:
        note_stat("intel_hit")
    except Exception:  # pragma: no cover
        pass
    _record_observation(intel, "geolocate", prefix="")
    return intel


def iter_cached_intel() -> list[tuple[str, dict]]:
    """缓存里现存的观察情报（key 后缀, intel）——给回填命令用。"""
    out: list[tuple[str, dict]] = []
    try:
        from accounts import risk_score

        backend = risk_score._cache_backend()
        keys = risk_score._iter_cache_keys("rk:intel:v1:*")
        marker = "rk:intel:v1:"
        for raw in keys:
            logical = risk_score._strip_cache_prefix(raw, backend)
            if not logical.startswith(marker):
                continue
            suffix = logical[len(marker):]
            try:
                value = cache.get(logical)
            except Exception:  # pragma: no cover
                continue
            if isinstance(value, dict):
                out.append((suffix, value))
    except Exception:  # pragma: no cover
        return []
    return out


def status() -> dict:
    """后台展示用：开关 / 今日已查 / 上限 / 最近一次错误。"""
    try:
        used = int(cache.get(_day_calls_key()) or 0)
    except Exception:  # pragma: no cover
        used = 0
    try:
        last_error = cache.get(LAST_ERROR_KEY)
    except Exception:  # pragma: no cover
        last_error = None
    try:
        cooling = bool(cache.get(BACKOFF_KEY))
    except Exception:  # pragma: no cover
        cooling = False
    return {
        "enabled": enabled(),
        "limit": daily_limit(),
        "calls_today": used,
        "high_band_probability": high_band_probability(),
        "last_error": last_error if isinstance(last_error, dict) else None,
        "cooling": cooling,
    }
