"""风控规则共用的底层计数 / 缓存 / 统计原语。

从 ``accounts/risk.py`` 提取，供 ``risk_rules.py`` 的规则类与 ``risk.py`` 的
dispatcher 共用；``risk.py`` 仍 re-export 这些名字，旧导入路径不变。
"""
from __future__ import annotations

import ipaddress
import time

from django.core.cache import cache
from django.utils import timezone

#: 按天计数的观测 key（``manage.py risk_report`` / riskboard 读它）。
STAT_KEY = "rk:stat:{day}:{name}"
STAT_TTL = 8 * 24 * 3600


def bucket(seconds: int) -> int:
    return int(time.time() // seconds)


def incr(key: str, ttl: int) -> int:
    """自增并返回当前值；缓存不可用时返回 0（调用方按"未达阈值"处理）。"""
    try:
        cache.add(key, 0, timeout=ttl)
        return int(cache.incr(key))
    except Exception:  # pragma: no cover - 缓存故障只降级
        return 0


def get_cache(key: str, default=None):
    try:
        return cache.get(key, default)
    except Exception:  # pragma: no cover
        return default


def once(key: str, ttl: int) -> bool:
    """缓存原子置位：该 key 第一次出现返回 True（「每个令牌只计一次」用）。"""
    try:
        return bool(cache.add(key, 1, timeout=ttl))
    except Exception:  # pragma: no cover - 缓存故障按「已计过」处理
        return False


def note_stat(name: str, delta: int = 1) -> None:
    """按天计数的观测指标（``manage.py risk_report`` 读它）。"""
    day = timezone.localdate().strftime("%Y%m%d")
    incr(STAT_KEY.format(day=day, name=name), STAT_TTL)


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
