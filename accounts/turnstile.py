"""人机校验（Cloudflare Turnstile / 自研 PoW / 关闭）服务端入口。

模式由后台「风控系统」的 ``challenge_mode`` 决定：
``turnstile``（默认）/ ``pow``（自研挑战）/ ``off``（关闭）。
每种模式是一个 ``ChallengeMode`` 派生类，统一提供：

- ``verify(request, token)``：校验通过与否（关闭时恒通过）
- ``public_fields()``：下发给 SPA 的公开字段（secret 永不下发）
- ``error_response(drf=...)``：校验失败时的 400 响应

模块级 ``passes_turnstile`` / ``public_turnstile_fields`` / ``turnstile_error_response``
保留为兼容入口，内部按当前模式委托给对应派生类。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
import json
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings
from django.http import JsonResponse

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
FAIL_MESSAGE = "人机校验失败，请刷新后重试。"


def _site_key():
    return (getattr(settings, "TURNSTILE_SITE_KEY", None) or "").strip()


def _secret_key():
    return (getattr(settings, "TURNSTILE_SECRET_KEY", None) or "").strip()


def _turnstile_keys_present() -> bool:
    return bool(_site_key() and _secret_key())


def _json_or_drf_error(message: str, *, drf: bool):
    if drf:
        from rest_framework.response import Response

        return Response({"detail": message}, status=400)
    return JsonResponse({"error": message}, status=400)


class ChallengeMode(ABC):
    """一种人机校验模式的接口；派生类实现具体校验与公开字段。"""

    key: str = ""

    @abstractmethod
    def verify(self, request, token: str = "") -> bool:
        raise NotImplementedError

    @abstractmethod
    def public_fields(self) -> dict:
        raise NotImplementedError

    def error_response(self, *, drf: bool = False):
        return _json_or_drf_error(FAIL_MESSAGE, drf=drf)


class TurnstileMode(ChallengeMode):
    key = "turnstile"

    def verify(self, request, token: str = "") -> bool:
        # 两项都配了才开；只配一半视为关闭，避免前端无挂件而后端拒注册。
        if not _turnstile_keys_present():
            return True
        if not token:
            return False
        from .utils import get_client_ip

        return verify_turnstile(token, str(get_client_ip(request) or ""))

    def public_fields(self) -> dict:
        enabled = _turnstile_keys_present()
        return {
            "turnstile_enabled": enabled,
            "turnstile_site_key": _site_key() if enabled else "",
            "challenge_mode": self.key,
            "pow_challenge_enabled": False,
        }


class PowMode(ChallengeMode):
    key = "pow"

    def verify(self, request, token: str = "") -> bool:
        from . import challenge

        return challenge.verify_pow_token(token or "")

    def public_fields(self) -> dict:
        return {
            "turnstile_enabled": False,
            "turnstile_site_key": "",
            "challenge_mode": self.key,
            "pow_challenge_enabled": True,
        }


class OffMode(ChallengeMode):
    key = "off"

    def verify(self, request, token: str = "") -> bool:
        return True

    def public_fields(self) -> dict:
        return {
            "turnstile_enabled": False,
            "turnstile_site_key": "",
            "challenge_mode": self.key,
            "pow_challenge_enabled": False,
        }


CHALLENGE_MODES: dict[str, ChallengeMode] = {
    mode.key: mode for mode in (TurnstileMode(), PowMode(), OffMode())
}


def challenge_mode() -> str:
    """人机校验模式（后台「风控系统」可配）：``turnstile``（默认）/``pow``（自研）/``off``。"""
    try:
        from common.policy import get_policy

        mode = str(getattr(get_policy(), "challenge_mode", "turnstile") or "turnstile")
    except Exception:  # pragma: no cover - 策略读不到按默认
        mode = "turnstile"
    mode = mode.strip().lower()
    return mode if mode in CHALLENGE_MODES else "turnstile"


def _current_mode() -> ChallengeMode:
    return CHALLENGE_MODES[challenge_mode()]


def is_pow_mode() -> bool:
    return challenge_mode() == "pow"


def is_turnstile_enabled():
    """两项都配了才开；只配一半视为关闭，避免前端无挂件而后端拒注册。"""
    if is_pow_mode():
        return False
    return _turnstile_keys_present()


def public_turnstile_fields():
    """给 SPA 的公开字段。secret 永不下发；未启用时 sitekey 也留空。"""
    return _current_mode().public_fields()


def verify_turnstile(token, remote_ip=""):
    """校验 Turnstile token。返回 True 表示通过（或功能已关闭）。"""
    if not is_turnstile_enabled():
        return True
    if not token:
        return False
    data = urllib.parse.urlencode(
        {
            "secret": _secret_key(),
            "response": token,
            "remoteip": remote_ip or "",
        }
    ).encode()
    req = urllib.request.Request(SITEVERIFY_URL, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 — 受信 URL
            result = json.loads(resp.read().decode())
            return bool(result.get("success"))
    except (urllib.error.URLError, OSError, ValueError):
        # 网络故障 / 解析失败 → 视为未通过（不因网络抖动放行机器人）。
        return False


def passes_turnstile(request, token=""):
    """人机校验统一入口（按 CHALLENGE_MODE 分派给对应模式类）。"""
    return _current_mode().verify(request, token or "")


def turnstile_error_response(*, drf=False):
    """启用且校验未通过时的 400。``drf=True`` 用 ``detail``（REST 视图）。"""
    return _current_mode().error_response(drf=drf)
