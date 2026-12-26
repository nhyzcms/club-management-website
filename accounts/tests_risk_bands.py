"""评分档位处置（2026-12-25 新风控扩展）：throttle 429 / ban r9_score 闸门。"""
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, TestCase, override_settings

from accounts import risk_score
from accounts.models import RiskBan
from common.testing import set_policy

PREFIX = "127.0.0.1/32"


def _fill(*signals: str) -> None:
    for sig in signals:
        risk_score.note_signal(PREFIX, sig)


@override_settings(RISK_BAN_ENABLED=True)
class ThrottleGateTest(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(risk_score_enabled=True, risk_throttle_enabled=True)
        # r3_login_spray(credential 50) + ip_hop(token 30) = 80 → throttle 档
        _fill("r3_login_spray", "ip_hop")
        self.assertEqual(risk_score.band_of(risk_score.score_of(PREFIX)), "throttle")

    def test_json_429_with_retry_after(self):
        resp = self.client.get(
            "/version/", HTTP_ACCEPT="application/json", REMOTE_ADDR="127.0.0.1",
        )
        self.assertEqual(resp.status_code, 429)
        self.assertGreater(int(resp["Retry-After"]), 0)
        self.assertLessEqual(int(resp["Retry-After"]), 3600)
        self.assertEqual(resp.json()["reason"], "risk_throttled")

    def test_html_navigation_429(self):
        resp = self.client.get("/", HTTP_ACCEPT="text/html", REMOTE_ADDR="127.0.0.1")
        # 导航请求的 429 会被站点统一的 ThrottleHTMLMiddleware 换成标准 429 页
        self.assertEqual(resp.status_code, 429)
        self.assertIn("后可重试", resp.content.decode())

    def test_off_by_default(self):
        set_policy(risk_throttle_enabled=False)
        resp = self.client.get(
            "/version/", HTTP_ACCEPT="application/json", REMOTE_ADDR="127.0.0.1",
        )
        self.assertEqual(resp.status_code, 200)

    def test_auth_entry_exempt(self):
        resp = self.client.get(
            "/auth/csrf/", HTTP_ACCEPT="application/json", REMOTE_ADDR="127.0.0.1",
        )
        self.assertNotEqual(resp.status_code, 429)

    def test_logged_in_user_exempt(self):
        user = User.objects.create_user(username="throttle-user", password="pw-test-123")
        client = Client()
        client.force_login(user)
        resp = client.get(
            "/version/", HTTP_ACCEPT="application/json", REMOTE_ADDR="127.0.0.1",
        )
        self.assertEqual(resp.status_code, 200)


@override_settings(RISK_BAN_ENABLED=True)
class ScoreBanGateTest(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(risk_score_enabled=True, risk_score_ban_enabled=True)
        # r3_login_spray(credential 50) + ua_mismatch(token 60) = 110 → 截断 100 → ban 档
        _fill("r3_login_spray", "ua_mismatch")
        self.assertEqual(risk_score.band_of(risk_score.score_of(PREFIX)), "ban")

    def test_ban_gate_creates_r9_score_and_blocks(self):
        resp = self.client.get(
            "/version/", HTTP_ACCEPT="application/json", REMOTE_ADDR="127.0.0.1",
        )
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(
            RiskBan.objects.filter(rule="r9_score", prefix=PREFIX).exists()
        )

    def test_off_by_default(self):
        set_policy(risk_score_ban_enabled=False)
        resp = self.client.get(
            "/version/", HTTP_ACCEPT="application/json", REMOTE_ADDR="127.0.0.1",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(RiskBan.objects.filter(rule="r9_score").exists())

    def test_logged_in_user_exempt(self):
        user = User.objects.create_user(username="scoreban-user", password="pw-test-123")
        client = Client()
        client.force_login(user)
        resp = client.get(
            "/version/", HTTP_ACCEPT="application/json", REMOTE_ADDR="127.0.0.1",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(RiskBan.objects.filter(rule="r9_score").exists())

    def test_retry_after_seconds_bounded(self):
        from accounts import risk_score as rs

        self.assertTrue(1 <= rs.retry_after_seconds(0) <= 3600)
