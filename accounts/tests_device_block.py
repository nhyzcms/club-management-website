"""账号设备封禁（2026-12-04）：admin 动作 + 登录拒绝 + 会话吊销。

与「撤销设备」的区别写在这里，测试就是这条口径的守卫：

* 撤销 = 这台设备要重新做一次二次验证，人还能登；
* 封禁 = 这台设备**不许再登**，密码对了也 403，只有管理员能解。
"""
import json

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.utils import timezone

from accounts.device_token import build_cookie_value, new_token_id
from accounts.models import AccountDevice, UserSession


class DeviceBlockBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("blockee", "blockee@example.com", "Passw0rd!2026")
        self.admin = User.objects.create_superuser("root", "root@example.com", "Passw0rd!2026")
        self.token_id = new_token_id()
        self.cookie = build_cookie_value(self.token_id)
        self.device = AccountDevice.objects.create(
            user=self.user, device_id=self.token_id, label="lab-pc", platform="Windows",
        )

    def login(self, password="Passw0rd!2026"):
        return self.client.post(
            "/auth/login/",
            data=json.dumps({"username": "blockee", "password": password}),
            content_type="application/json",
            HTTP_COOKIE=f"device_token={self.cookie}",
        )


class LoginBlockTests(DeviceBlockBase):
    def test_blocked_device_cannot_login(self):
        self.device.blocked_at = timezone.now()
        self.device.save(update_fields=["blocked_at"])
        resp = self.login()
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()["reason"], "device_blocked")
        self.assertFalse(UserSession.objects.filter(account_device=self.device).exists())

    def test_blocked_device_rejects_even_correct_password_on_retry(self):
        self.device.blocked_at = timezone.now()
        self.device.save(update_fields=["blocked_at"])
        for _ in range(3):
            self.assertEqual(self.login().status_code, 403)

    def test_unblocked_device_can_login(self):
        """反证：同一台设备不解封就是 403，解封后必须能进。"""
        self.device.blocked_at = timezone.now()
        self.device.save(update_fields=["blocked_at"])
        self.assertEqual(self.login().status_code, 403)

        AccountDevice.objects.filter(pk=self.device.pk).update(blocked_at=None)
        resp = self.login()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(
            UserSession.objects.filter(account_device=self.device, revoked_at__isnull=True).exists()
        )

    def test_blocked_device_is_not_trusted(self):
        self.device.trusted_at = timezone.now()
        self.device.blocked_at = timezone.now()
        self.assertFalse(self.device.is_trusted)


class AdminBlockActionTests(DeviceBlockBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.session = UserSession.objects.create(
            user=self.user,
            session_key="k" * 40,
            account_device=self.device,
            device_id=self.token_id,
        )

    def run_action(self, action, pk):
        return self.client.post(
            "/admin/accounts/accountdevice/",
            {"action": action, "_selected_action": [str(pk)]},
        )

    def test_block_action_marks_device_and_revokes_sessions(self):
        resp = self.run_action("block_devices", self.device.pk)
        self.assertEqual(resp.status_code, 302)

        self.device.refresh_from_db()
        self.assertIsNotNone(self.device.blocked_at)
        self.assertEqual(self.device.blocked_reason, "管理员封禁")

        self.session.refresh_from_db()
        self.assertIsNotNone(self.session.revoked_at)
        self.assertEqual(self.session.revoked_reason, UserSession.REVOKE_SECURITY)

    def test_unblock_action_clears_flag(self):
        self.run_action("block_devices", self.device.pk)
        self.run_action("unblock_devices", self.device.pk)

        self.device.refresh_from_db()
        self.assertIsNone(self.device.blocked_at)
        self.assertEqual(self.device.blocked_reason, "")

    def test_changelist_still_readonly(self):
        """能发动作 ≠ 能改字段：所有字段仍是只读。"""
        resp = self.client.get("/admin/accounts/accountdevice/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("封禁该设备", resp.content.decode())
