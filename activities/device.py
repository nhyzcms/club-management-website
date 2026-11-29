"""访客标识：统一设备令牌（ADR-0047）与客户端 IP。

2026-11 起全站只有一个设备标识 ``device_token``：服务端签发、HMAC 签名、
HttpOnly Cookie 承载，由 ``accounts.middleware.DeviceTokenMiddleware`` 在
请求阶段挂到 ``request.device_token``。

旧的 ``X-Device-Id``（前端 UUID）已弃用：它由客户端任意构造，脚本每次换一个
就能绕开「一人一份」，而且 XSS 可读。新令牌的 HttpOnly 属性挡掉了后者；
前者仍只能靠发号限流与 IP 维度压制。
"""
from rest_framework.request import Request

from accounts.device_token import device_token_from_request


def device_id_from_request(request: Request) -> str:
    """当前请求的设备号（32 位 hex），永远非空。"""
    return device_token_from_request(request)


def client_ip_from_request(request: Request) -> str:
    """客户端 IP：生产为 Nginx（``$proxy_add_x_forwarded_for``）反代，真实 IP 由
    Nginx 追加在 ``X-Forwarded-For`` **末段**（最左可被客户端伪造，不可信）；
    无该头时回退 ``REMOTE_ADDR``（开发直连 / 无代理部署）。
    """
    xff = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return (request.META.get("REMOTE_ADDR") or "").strip()
