"""`/admin/` 的 IP 白名单（issue #382）：默认 no-op，配置后非白名单 404。"""
from django.test import TestCase, override_settings


class AdminIPAllowlistTest(TestCase):
    def test_default_setting_is_empty_and_noop(self):
        from django.conf import settings as dj_settings

        self.assertEqual(dj_settings.ADMIN_ALLOWED_IPS, [])
        resp = self.client.get("/admin/")
        self.assertEqual(resp.status_code, 302)  # 未登录 → 后台登录页

    @override_settings(ADMIN_ALLOWED_IPS=["10.0.0.1"])
    def test_allowed_ip_reaches_admin(self):
        resp = self.client.get("/admin/", REMOTE_ADDR="10.0.0.1")
        self.assertEqual(resp.status_code, 302)

    @override_settings(ADMIN_ALLOWED_IPS=["10.0.0.1"])
    def test_other_ip_gets_404_not_403(self):
        """403 等于告诉扫描器「这里有个后台」；统一 404。"""
        resp = self.client.get("/admin/", REMOTE_ADDR="10.0.0.2")
        self.assertEqual(resp.status_code, 404)

    @override_settings(ADMIN_ALLOWED_IPS=["10.0.0.1"])
    def test_admin_login_post_also_blocked(self):
        resp = self.client.post(
            "/admin/login/", {"username": "x", "password": "y"}, REMOTE_ADDR="10.0.0.2",
        )
        self.assertEqual(resp.status_code, 404)

    @override_settings(ADMIN_ALLOWED_IPS=["10.0.0.1"])
    def test_other_paths_unaffected(self):
        self.assertEqual(
            self.client.get("/auth/csrf/", REMOTE_ADDR="10.0.0.2").status_code, 200,
        )
        self.assertEqual(
            self.client.get("/healthz/", REMOTE_ADDR="10.0.0.2").status_code, 200,
        )

    @override_settings(ADMIN_ALLOWED_IPS=["10.0.0.1"])
    def test_xff_last_hop_is_authoritative(self):
        """与 get_client_ip 同口径：XFF 末段（nginx 追加真实来源）。"""
        ok = self.client.get(
            "/admin/", REMOTE_ADDR="", HTTP_X_FORWARDED_FOR="1.2.3.4, 10.0.0.1",
        )
        self.assertEqual(ok.status_code, 302)
        denied = self.client.get(
            "/admin/", REMOTE_ADDR="", HTTP_X_FORWARDED_FOR="10.0.0.1, 1.2.3.4",
        )
        self.assertEqual(denied.status_code, 404)
