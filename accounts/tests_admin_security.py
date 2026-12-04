"""管理端登录记录（P4）：只读。

「查看即留痕」（``AdminAccessLog``）已在 2026-12-04 移除——那张表零使用，
留着只是给每次打开列表加一次写库。这里保留的是仍然有效的只读约束。
"""
from django.contrib import admin
from django.contrib.auth.models import User
from django.test import TestCase

from accounts import models


class AdminLoginReadonlyTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("root_audit", "root@example.com", "Passw0rd!2026")
        self.member = User.objects.create_user("member_a", password="Passw0rd!2026")
        self.client.force_login(self.admin)

    def test_changelist_is_reachable(self):
        for path in ("/admin/accounts/loginevent/", "/admin/accounts/accountdevice/"):
            self.assertEqual(self.client.get(path).status_code, 200)

    def test_add_is_forbidden(self):
        resp = self.client.get("/admin/accounts/loginevent/add/")
        self.assertEqual(resp.status_code, 403)

    def test_member_cannot_open_admin(self):
        self.client.force_login(self.member)
        resp = self.client.get("/admin/accounts/loginevent/")
        self.assertIn(resp.status_code, (302, 403))

    def test_audit_tables_are_gone(self):
        """两张零使用的后台表已删除：模型与 admin 注册都不应再出现。"""
        registered = {f"{m._meta.app_label}.{m.__name__}" for m in admin.site._registry}
        for name in ("AdminAccessLog", "AccountDeletionLog"):
            self.assertFalse(hasattr(models, name), name)
            self.assertNotIn(f"accounts.{name}", registered)
