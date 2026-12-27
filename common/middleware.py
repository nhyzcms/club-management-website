"""站点级通用中间件：test 环境 Basic 闸门 / /admin/ IP 白名单 / 429 HTML 页。"""
import base64
import binascii
import hashlib
import hmac
import json
import os

from django.conf import settings
from django.core import signing
from django.http import HttpResponse, HttpResponseNotFound

#: 探测端点不参与 Basic 闸门：容器 healthcheck / 反代探活拿不到用户密码。
BASIC_AUTH_EXEMPT_PATHS = frozenset({"/healthz", "/healthz/"})

#: 首次 Basic 通过后种一个签名 Cookie：浏览器不必每个请求都重新弹框。
#: 只用于 test 环境；生产两个 env 变量不配 = 中间件 no-op，不会种 Cookie。
BASIC_AUTH_COOKIE_NAME = "club_test_gate"
BASIC_AUTH_COOKIE_SALT = "common.basic_auth_gate"
BASIC_AUTH_COOKIE_MAX_AGE = 30 * 24 * 3600

class AdminIPAllowlistMiddleware:
    """按 ``ADMIN_ALLOWED_IPS`` 限制 `/admin/` 的来源 IP（issue #382）。

    默认留空 = **no-op**（生产升级不会因为漏配变量把管理员锁在门外）；
    配置后非白名单来源一律 404——返回 403 等于告诉扫描器「这里有个后台」。

    取 IP 复用站点的统一口径（`get_client_ip`：XFF 末段，REMOTE_ADDR 缺失或
    回环时信任转发头），不在这里另写一套。只拦 `/admin`，SPA / API / 静态不受影响。
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        allowed = getattr(settings, "ADMIN_ALLOWED_IPS", None) or []
        if allowed and (request.path == "/admin" or request.path.startswith("/admin/")):
            from accounts.utils import get_client_ip

            if get_client_ip(request) not in allowed:
                return HttpResponseNotFound("Not Found")
        return self.get_response(request)


class BasicAuthGateMiddleware:
    """HTTP Basic 闸门：只由环境变量显式启用，专供 test 环境。

    动机：test 环境带 ``DJANGO_DEBUG=1`` 且直接挂公网（不经 nginx），
    错误页会给出 traceback / 局部变量 / settings 片段。用一层 Basic 认证
    把「谁能看这些」限定在拿到测试账号的人。

    生产是 **no-op**：两个变量都没配时直接放行——默认有关卡会让一次
    部署漏配变量变成「线上全站 401」。反过来，只配了一半也按未启用处理，
    避免半吊子配置把站点锁死在一个没人知道的密码后面。
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        expected_user = os.environ.get("TEST_BASIC_AUTH_USER", "")
        expected_password = os.environ.get("TEST_BASIC_AUTH_PASSWORD", "")
        if not expected_user or not expected_password:
            return self.get_response(request)
        if request.path in BASIC_AUTH_EXEMPT_PATHS:
            return self.get_response(request)
        if self._authorized(request, expected_user, expected_password):
            response = self.get_response(request)
            # 首次 Basic 通过后种 Cookie：后续请求（含 SPA 的 XHR）不再触发
            # 浏览器认证弹窗。改密码会让旧 Cookie 失效（p 是密码的 HMAC 标签）。
            self._set_gate_cookie(response, request, expected_user, expected_password)
            return response
        if self._cookie_authorized(request, expected_user, expected_password):
            return self.get_response(request)

        response = HttpResponse(
            "Authentication required.",
            status=401,
            content_type="text/plain; charset=utf-8",
        )
        response["WWW-Authenticate"] = 'Basic realm="club-test", charset="UTF-8"'
        response["Cache-Control"] = "no-store"
        return response

    @staticmethod
    def _password_tag(password: str) -> str:
        """Cookie 里只放密码的 HMAC 标签，不放密码本身。"""
        return hmac.new(
            settings.SECRET_KEY.encode("utf-8"),
            password.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:24]

    def _set_gate_cookie(self, response, request, expected_user, expected_password) -> None:
        token = signing.dumps(
            {"u": expected_user, "p": self._password_tag(expected_password)},
            salt=BASIC_AUTH_COOKIE_SALT,
        )
        response.set_cookie(
            BASIC_AUTH_COOKIE_NAME, token,
            max_age=BASIC_AUTH_COOKIE_MAX_AGE,
            path="/",
            httponly=True,
            samesite="Lax",
            secure=request.is_secure(),
        )

    def _cookie_authorized(self, request, expected_user, expected_password) -> bool:
        token = request.COOKIES.get(BASIC_AUTH_COOKIE_NAME, "")
        if not token:
            return False
        try:
            data = signing.loads(
                token, salt=BASIC_AUTH_COOKIE_SALT,
                max_age=BASIC_AUTH_COOKIE_MAX_AGE,
            )
        except signing.BadSignature:
            return False
        if not isinstance(data, dict):
            return False
        return bool(
            data.get("u") == expected_user
            and data.get("p") == self._password_tag(expected_password)
        )

    @staticmethod
    def _authorized(request, expected_user, expected_password):
        header = request.META.get("HTTP_AUTHORIZATION", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "basic" or not token:
            return False
        try:
            decoded = base64.b64decode(token, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return False
        user, sep, password = decoded.partition(":")
        if not sep:
            return False
        try:
            # compare_digest 只接受 ASCII str / bytes：非 ASCII 输入若直接比较
            # 会抛 TypeError（500），这里统一编码后比较并吞掉编码失败。
            return hmac.compare_digest(user.encode("utf-8"), expected_user.encode("utf-8")) and hmac.compare_digest(
                password.encode("utf-8"), expected_password.encode("utf-8")
            )
        except UnicodeEncodeError:
            return False

class ThrottleHTMLMiddleware:
    """把浏览器导航拿到的 429 从 JSON 换成一张人看的页面。

    只改「导航请求」：``Accept`` 含 ``text/html``（浏览器地址栏 / 表单提交）且
    响应是 JSON。SPA 与 API 客户端拿到的仍是 DRF 原样的 JSON 契约，前端靠
    ``detail`` 字段分支不受影响。
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if getattr(response, "status_code", None) != 429:
            return response
        if "text/html" not in (request.headers.get("Accept") or ""):
            return response
        # 保留只读版自带的编码、CSP、Retry-After 和 no-store。
        if getattr(response, "legacy_throttle_notice", False):
            return response
        # 不按响应类型过滤：DRF 的可浏览 API 在 429 时会给一页调试 HTML，
        # 对人来说还不如一张说明卡；统一换成我们的页面。

        from django.shortcuts import render

        from common.gate_pages import wait_text

        wait = self._retry_seconds(response)
        wait_seconds = wait if wait and wait > 0 else None
        context = {
            "wait_seconds": wait_seconds,
            "wait_text": wait_text(wait_seconds) if wait_seconds else "",
        }
        return render(request, "common/gate/throttled.html", context, status=429)

    @staticmethod
    def _retry_seconds(response) -> int | None:
        header = response.get("Retry-After")
        if header and header.isdigit():
            return int(header)
        try:
            payload = json.loads(response.content.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        value = payload.get("retry_after") if isinstance(payload, dict) else None
        try:
            return int(float(value)) if value not in (None, "") else None
        except (TypeError, ValueError):
            return None
