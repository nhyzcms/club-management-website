from django.conf import settings
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.http import base36_to_int, int_to_base36


class EmailVerificationTokenGenerator(PasswordResetTokenGenerator):
    """邮箱认证令牌：绑 **email 通道 identifier + status**（ADR-0006）。

    复用 PasswordResetTokenGenerator 模式（带时间戳、SECRET_KEY 签名、默认 7 天过期）。
    待认证邮箱住 ``Verification.identifier``（非 User.email）。_make_hash_value 绑 identifier + status：
      - 改待认证邮箱（identifier 变）→ 旧令牌失效，须认证新邮箱；
      - 认证通过（status → approved）→ 令牌随即失效，不可重放。
    """

    def _make_hash_value(self, user, timestamp):
        v = user.verifications.filter(channel="email").first()
        identifier = getattr(v, "identifier", "") or ""
        status = getattr(v, "status", "") or ""
        return f"{user.pk}{identifier}{status}{timestamp}"


email_verification_token = EmailVerificationTokenGenerator()


class EmailBindTokenGenerator(PasswordResetTokenGenerator):
    """安全中心「绑定 / 改绑邮箱」确认令牌（2026-12-25 解构邮箱绑定与认证）。

    哈希绑 user.pk + 当前 User.email + 新邮箱：
      - 改绑成功后 User.email 变 → 旧链接立即失效（不可重放）；
      - 免状态：不落库，签名为唯一凭据。
    """

    key_salt = "accounts.tokens.EmailBindTokenGenerator"

    def _make_hash_value(self, user, timestamp, new_email=""):
        old_email = (user.email or "").strip().lower()
        return f"{user.pk}|{old_email}|{new_email}|{timestamp}"

    def _make_token_with_email(self, user, timestamp, new_email, secret):
        ts_b36 = int_to_base36(timestamp)
        hash_string = salted_hmac(
            self.key_salt,
            self._make_hash_value(user, timestamp, new_email),
            secret=secret,
            algorithm=self.algorithm,
        ).hexdigest()[::2]
        return "%s-%s" % (ts_b36, hash_string)

    def make_token(self, user, new_email):
        return self._make_token_with_email(
            user, self._num_seconds(self._now()), new_email, self.secret
        )

    def check_token(self, user, token, new_email):
        if not (user and token):
            return False
        try:
            ts_b36, _ = token.split("-")
        except ValueError:
            return False
        try:
            ts = base36_to_int(ts_b36)
        except ValueError:
            return False
        for secret in [self.secret, *self.secret_fallbacks]:
            if constant_time_compare(
                self._make_token_with_email(user, ts, new_email, secret), token
            ):
                break
        else:
            return False
        return (self._num_seconds(self._now()) - ts) <= settings.PASSWORD_RESET_TIMEOUT


email_bind_token = EmailBindTokenGenerator()
