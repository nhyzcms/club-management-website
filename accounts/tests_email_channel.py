"""邮箱认证通道端到端（#37）：面板 绑定 / 重发 / 换邮 + 邮箱登录只认 User.email + 重置需绑定邮箱。

核心生命周期（注册带邮箱 / verify-email / 晋升 User.email）见 tests_verify；本文件覆盖面板
驱动的绑定动作及其安全断言。

用例邮箱统一用白名单内域名（@163.com），否则会被后缀白名单拦下（见 tests_email_domain / ADR-0023）。
"""
import json
from urllib.parse import parse_qs

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.test import Client, TestCase
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from accounts import stepup
from accounts.models import Verification
from accounts.tokens import email_verification_token

BIND = "/auth/verification/email/bind/"


def _grant(user):
    """换绑邮箱需安全验证（ADR-0026）：测试内直签 grant。"""
    return stepup.issue_grant(user, "change_email")


def _bind(client, email, grant=""):
    headers = {"HTTP_X_STEPUP_GRANT": grant} if grant else {}
    return client.post(BIND, data=json.dumps({"email": email}), content_type="application/json", **headers)


def _login(client, **fields):
    return client.post("/auth/login/", data=json.dumps(fields), content_type="application/json")


def make_approved_email_user(username="u", email="u@163.com", password="StrongPass123!"):
    """已绑定（认证通过）邮箱的用户：email 通道 approved + User.email = identifier。"""
    u = User.objects.create_user(username=username, password=password, is_active=True)
    u.email = email
    u.save()
    Verification.objects.create(
        user=u, channel=Verification.CHANNEL_EMAIL,
        status=Verification.STATUS_APPROVED, identifier=email,
    )
    return u


class EmailBindTest(TestCase):
    """安全中心：绑定 / 改绑邮箱 —— 发确认链接到新邮箱，点链接才写 User.email。"""

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username="u", password="p", is_active=True)

    def _client(self):
        c = Client()
        c.force_login(self.user)
        return c

    def _confirm(self, mail_body):
        line = next(ln for ln in mail_body.splitlines() if "verify-email" in ln)
        q = parse_qs(line.split("?", 1)[1].strip())
        return Client().get(
            f"/auth/email-bind/confirm/?uid={q['uid'][0]}&token={q['token'][0]}&email={q['email'][0]}"
        )

    def test_bind_sends_confirmation_link_without_writing(self):
        resp = _bind(self._client(), "new@163.com")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertFalse(
            Verification.objects.filter(user=self.user, channel=Verification.CHANNEL_EMAIL).exists()
        )
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("new@163.com", mail.outbox[0].to)
        self.assertIn("action=bind", mail.outbox[0].body)

    def test_bind_requires_login(self):
        self.assertEqual(_bind(Client(), "new@163.com").status_code, 401)

    def test_bind_rejects_invalid_email(self):
        self.assertEqual(_bind(self._client(), "not-an-email").status_code, 400)

    def test_bind_rejects_taken_verified_email(self):
        make_approved_email_user("other", "taken@163.com")
        resp = _bind(self._client(), "taken@163.com")
        self.assertEqual(resp.status_code, 400)

    def test_bind_rejects_taken_pending_identifier(self):
        other = User.objects.create_user(username="other", password="p")
        Verification.objects.create(
            user=other, channel=Verification.CHANNEL_EMAIL,
            status=Verification.STATUS_PENDING, identifier="pending@163.com",
        )
        resp = _bind(self._client(), "pending@163.com")
        self.assertEqual(resp.status_code, 400)

    def test_confirm_writes_user_email_but_not_verified(self):
        _bind(self._client(), "new@163.com")
        resp = self._confirm(mail.outbox[0].body)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "new@163.com")
        self.assertFalse(
            Verification.objects.filter(
                user=self.user, channel=Verification.CHANNEL_EMAIL,
                status=Verification.STATUS_APPROVED,
            ).exists()
        )

    def test_change_email_requires_stepup_and_confirm_resets_approved(self):
        self.user.email = "old@163.com"
        self.user.save()
        Verification.objects.create(
            user=self.user, channel=Verification.CHANNEL_EMAIL,
            status=Verification.STATUS_APPROVED, identifier="old@163.com",
        )
        self.assertEqual(_bind(self._client(), "new@163.com").status_code, 403)
        resp = _bind(self._client(), "new@163.com", grant=_grant(self.user))
        self.assertEqual(resp.status_code, 200, resp.content)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "old@163.com")
        self.assertEqual(self._confirm(mail.outbox[0].body).status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "new@163.com")
        v = Verification.objects.get(user=self.user, channel=Verification.CHANNEL_EMAIL)
        self.assertEqual((v.status, v.identifier), (Verification.STATUS_PENDING, "new@163.com"))
        self.assertIsNone(v.verified_at)

    def test_confirm_rejects_tampered_email(self):
        _bind(self._client(), "new@163.com")
        line = next(ln for ln in mail.outbox[0].body.splitlines() if "verify-email" in ln)
        q = parse_qs(line.split("?", 1)[1].strip())
        resp = Client().get(
            f"/auth/email-bind/confirm/?uid={q['uid'][0]}&token={q['token'][0]}&email=evil@163.com"
        )
        self.assertEqual(resp.status_code, 400)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "")

    def test_verification_send_requires_bound_email(self):
        resp = self._client().post("/auth/verification/email/send/")
        self.assertEqual(resp.status_code, 400)

    def test_verification_send_mails_bound_email_then_approves(self):
        self.user.email = "bound@163.com"
        self.user.save()
        resp = self._client().post("/auth/verification/email/send/")
        self.assertEqual(resp.status_code, 200, resp.content)
        v = Verification.objects.get(user=self.user, channel=Verification.CHANNEL_EMAIL)
        self.assertEqual((v.status, v.identifier), (Verification.STATUS_PENDING, "bound@163.com"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("bound@163.com", mail.outbox[0].to)
        line = next(ln for ln in mail.outbox[0].body.splitlines() if "verify-email" in ln)
        q = parse_qs(line.split("?", 1)[1].strip())
        resp = Client().get(f"/auth/verify-email/?uid={q['uid'][0]}&token={q['token'][0]}")
        self.assertEqual(resp.status_code, 200, resp.content)
        v.refresh_from_db()
        self.assertEqual(v.status, Verification.STATUS_APPROVED)


class EmailLoginTest(TestCase):
    """邮箱登录只认 User.email（已绑定）；待认证邮箱登不进。"""

    def setUp(self):
        cache.clear()

    def test_pending_email_cannot_login(self):
        # 待认证邮箱住 identifier、不进 User.email → 邮箱登录无匹配 → 凭据无效
        u = User.objects.create_user(username="u", password="StrongPass123!", is_active=True)
        Verification.objects.create(
            user=u, channel=Verification.CHANNEL_EMAIL,
            status=Verification.STATUS_PENDING, identifier="pending@163.com",
        )
        resp = _login(Client(), email="pending@163.com", password="StrongPass123!")
        self.assertEqual(resp.status_code, 401)

    def test_bound_email_can_login(self):
        make_approved_email_user("u", "bound@163.com", "StrongPass123!")
        resp = _login(Client(), email="bound@163.com", password="StrongPass123!")
        self.assertEqual(resp.status_code, 200)


class PasswordResetRequiresBoundEmailTest(TestCase):
    """密码重置按 User.email（已认证绑定）发链接；无绑定邮箱不发。"""

    def setUp(self):
        cache.clear()

    def test_reset_for_bound_email_sends_link(self):
        make_approved_email_user("u", "bound@163.com", "oldsecret123")
        resp = Client().post(
            "/auth/password-reset/",
            data=json.dumps({"email": "bound@163.com"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)

    def test_reset_for_pending_email_sends_nothing(self):
        # 待认证邮箱不在 User.email → 无匹配账号 → 不发重置链接（防未认证邮箱重置）
        u = User.objects.create_user(username="u", password="p", is_active=True)
        Verification.objects.create(
            user=u, channel=Verification.CHANNEL_EMAIL,
            status=Verification.STATUS_PENDING, identifier="pending@163.com",
        )
        Client().post(
            "/auth/password-reset/",
            data=json.dumps({"email": "pending@163.com"}),
            content_type="application/json",
        )
        self.assertEqual(len(mail.outbox), 0)

    def test_reset_no_leak_for_unknown(self):
        resp = Client().post(
            "/auth/password-reset/",
            data=json.dumps({"email": "nobody@163.com"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)  # 提示一致（防枚举）
        self.assertEqual(len(mail.outbox), 0)
