import hashlib

from django.http import HttpResponse, JsonResponse
from rest_framework.throttling import SimpleRateThrottle

from common.policy import get_policy
from common.throttles import IPLimitThrottle as _IPLimitThrottle

# 基类已搬到 common/throttles.py（公开读接口也要用，见审计 #280）；
# 这里保留 `_IPLimitThrottle` 这个名字，下面十几个子类无需改动。
__all__ = [
    "RegisterThrottle", "PasswordResetRequestThrottle", "PasswordResetEmailThrottle",
    "ResendVerificationThrottle", "AuthCodeRedeemThrottle", "MemberClaimThrottle",
    "MemberClaimIpThrottle", "MemberCheckThrottle", "MemberLookupThrottle",
    "StepUpEmailUserThrottle", "StepUpEmailIpThrottle", "LoginIpThrottle",
    "LoginUsernameThrottle",
]


class RegisterThrottle(_IPLimitThrottle):
    """自助注册节流：每个 IP 每天 N 次（N 来自 get_policy()）。"""

    scope = "register"

    def get_rate(self):
        return f"{get_policy().register_per_ip_per_day}/day"


class PasswordResetRequestThrottle(_IPLimitThrottle):
    """手动重置密码申请节流：每 IP 每天 5 次（防匿名刷上传 / 猜账号）。

    未做成站点策略项：这是低频兜底能力，固定上限即可，避免再引一次设置迁移。
    """

    scope = "password_reset_request"

    def get_rate(self):
        return "5/day"


class PasswordResetEmailThrottle(_IPLimitThrottle):
    """自助找回密码：每 IP 每小时 5 封（审计 M-3）。

    每次请求都会同步发 SMTP；不限流可做邮件轰炸 / 占满单 worker。
    """

    scope = "password_reset_email"

    def get_rate(self):
        return "5/hour"


class PasswordResetTargetThrottle(SimpleRateThrottle):
    """自助找回密码：同一邮箱每小时 3 封，防换 IP 轰炸单个受害者。"""

    scope = "password_reset_target"
    rate = "3/hour"

    def get_cache_key(self, request, view=None):
        email = (getattr(request, "_password_reset_email", "") or "").strip().lower()
        if not email:
            return None
        digest = hashlib.sha256(email.encode("utf-8")).hexdigest()[:32]
        return self.cache_format % {"scope": self.scope, "ident": digest}


class ResendVerificationThrottle(_IPLimitThrottle):
    """重发邮箱认证邮件节流：每个 IP 每小时 N 次（N 来自 get_policy()）。"""

    scope = "resend_verification"

    def get_rate(self):
        return f"{get_policy().resend_verification_per_ip_per_hour}/hour"


class AuthCodeRedeemThrottle(_IPLimitThrottle):
    """认证码兑换节流：每个账号每小时 N 次失败（N 来自 get_policy()）。

    按账号（user.pk）计数、**只计失败**——成功兑换不占额度；调用方在兑换失败时
    显式调用 allow_request 记账（与登录节流同口径）。
    """

    scope = "authcode_redeem"

    def get_cache_key(self, request, view):
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False) or not user.pk:
            return None
        return self.cache_format % {"scope": self.scope, "ident": f"u{user.pk}"}

    def get_rate(self):
        return f"{get_policy().authcode_redeem_per_user_per_hour}/hour"


class MemberClaimThrottle(_IPLimitThrottle):
    """自助认领节流：每账号每小时 N 次失败（N 来自 get_policy()）。

    按账号（user.pk）计数、**只计失败**——成功认领不占额度；调用方在失败时
    显式调用 allow_request 记账（与认证码兑换同口径）。
    """

    scope = "member_claim"

    def get_cache_key(self, request, view):
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False) or not user.pk:
            return None
        return self.cache_format % {"scope": self.scope, "ident": f"u{user.pk}"}

    def get_rate(self):
        return f"{get_policy().member_claim_per_user_per_hour}/hour"


class MemberClaimIpThrottle(_IPLimitThrottle):
    """自助认领节流：每 IP 每天 N 次失败（N 来自 get_policy()）。"""

    scope = "member_claim_ip"

    def get_rate(self):
        return f"{get_policy().member_claim_per_ip_per_day}/day"


class MemberCheckThrottle(_IPLimitThrottle):
    """扫码校验公开端点频控：每 IP 每小时 N 次（计全部请求）。"""

    scope = "member_check"

    def get_rate(self):
        return f"{get_policy().member_check_per_ip_per_hour}/hour"


class MemberLookupThrottle(_IPLimitThrottle):
    """12 位条码载荷查询频控：每 IP 每小时 N 次（计全部请求）。

    条码签名路径不消耗 24 小时额度，防枚举靠这一档兜住；与二维码校验分开计数，
    否则现场连续核对会把操作者自己挡在门外。
    """

    scope = "member_lookup"

    def get_rate(self):
        return f"{get_policy().member_lookup_per_ip_per_hour}/hour"


class StepUpEmailUserThrottle(_IPLimitThrottle):
    """安全验证发码节流：每账号每小时 N 次（N 来自 get_policy()）。"""

    scope = "stepup_email_user"

    def get_cache_key(self, request, view):
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False) or not user.pk:
            return None
        return self.cache_format % {"scope": self.scope, "ident": f"u{user.pk}"}

    def get_rate(self):
        return f"{get_policy().stepup_email_per_user_per_hour}/hour"


class StepUpEmailIpThrottle(_IPLimitThrottle):
    """安全验证发码节流：每 IP 每小时 N 次（N 来自 get_policy()）。"""

    scope = "stepup_email_ip"

    def get_rate(self):
        return f"{get_policy().stepup_email_per_ip_per_hour}/hour"


class LoginIpThrottle(_IPLimitThrottle):
    """登录失败节流：每个 IP 每小时 N 次（N 来自 get_policy()）。"""

    scope = "login"

    def get_rate(self):
        return f"{get_policy().login_per_ip_per_hour}/hour"


class LoginUsernameThrottle(_IPLimitThrottle):
    """登录失败节流：每个用户名（或邮箱）每小时 N 次。

    ident 来自 request._login_throttle_ident（由调用方写入），不是 IP。
    """

    scope = "login_username"

    def get_cache_key(self, request, view):
        ident = (getattr(request, "_login_throttle_ident", None) or "").strip().lower()
        if not ident:
            return None
        return self.cache_format % {"scope": self.scope, "ident": ident}

    def get_rate(self):
        return f"{get_policy().login_per_username_per_hour}/hour"


def _attach_ident(request, username):
    request._login_throttle_ident = (username or "").strip().lower()


def is_login_blocked(request, username=""):
    _attach_ident(request, username)
    return LoginIpThrottle().is_blocked(request) or LoginUsernameThrottle().is_blocked(request)


def record_login_failure(request, username=""):
    """Count a failed password check. Successful logins do not call this."""
    _attach_ident(request, username)
    LoginIpThrottle().allow_request(request, None)
    LoginUsernameThrottle().allow_request(request, None)
    # R3（ADR-0053）：单账号的失败已经由上面两条 throttle 兜住；这里补的是
    # 「同一 IP 换着用户名试」的喷洒，那是 per-username 计数看不见的。
    from . import risk

    risk.note_login_failure(request, username)


def login_retry_after(request, username=""):
    _attach_ident(request, username)
    return max(
        LoginIpThrottle().retry_after(request),
        LoginUsernameThrottle().retry_after(request),
    )


def login_blocked_response(request, username="", *, as_html=False):
    """429 if this login is blocked, else None."""
    if not is_login_blocked(request, username):
        return None
    retry = login_retry_after(request, username)
    if as_html:
        from django.template.loader import render_to_string

        from common.gate_pages import wait_text

        body = render_to_string(
            "accounts/gate/login_throttled.html",
            {
                "retry_seconds": retry or 0,
                "wait_text": wait_text(retry) if retry else "",
            },
        )
        resp = HttpResponse(body, status=429, content_type="text/html; charset=utf-8")
        if retry:
            resp["Retry-After"] = str(retry)
        return resp
    body = {
        "error": "登录尝试过于频繁，请稍后再试。",
        "reason": "login_throttled",
        "retry_after": retry,
    }
    resp = JsonResponse(body, status=429)
    if retry:
        resp["Retry-After"] = str(retry)
    return resp
