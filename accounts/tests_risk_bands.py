"""评分档位处置（2026-12-25 新风控扩展）：throttle 429 / ban r9_score 闸门。"""
from datetime import timedelta

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, RequestFactory, TestCase, override_settings

from django.utils import timezone

from accounts import risk_score
from accounts.models import RiskBan
from common.testing import set_policy

PREFIX = "127.0.0.1/32"


def _fill(*signals: str) -> None:
    for sig in signals:
        risk_score.note_signal(PREFIX, sig)


@override_settings(RISK_BAN_ENABLED=True)
class ThrottleGateTest(TestCase):
    """throttle 档（80–99）= 真实限流：每分钟 ≤rpm 次，超出 429。"""

    def setUp(self):
        cache.clear()
        set_policy(
            risk_score_enabled=True, risk_throttle_enabled=True, risk_throttle_rpm=1,
        )
        # r3_login_spray(credential 50) + ip_hop(token 30) = 80 → throttle 档
        _fill("r3_login_spray", "ip_hop")
        self.assertEqual(risk_score.band_of(risk_score.score_of(PREFIX)), "throttle")

    def test_under_limit_passes_then_429_with_window_retry(self):
        first = self.client.get(
            "/version/", HTTP_ACCEPT="application/json", REMOTE_ADDR="127.0.0.1",
        )
        self.assertEqual(first.status_code, 200)  # 额度内：正常放行
        resp = self.client.get(
            "/version/", HTTP_ACCEPT="application/json", REMOTE_ADDR="127.0.0.1",
        )
        self.assertEqual(resp.status_code, 429)
        self.assertGreater(int(resp["Retry-After"]), 0)
        self.assertLessEqual(int(resp["Retry-After"]), 60)
        self.assertEqual(resp.json()["reason"], "risk_throttled")

    def test_html_navigation_429(self):
        ok = self.client.get(
            "/version/", HTTP_ACCEPT="text/html", REMOTE_ADDR="127.0.0.1",
        )
        self.assertEqual(ok.status_code, 200)
        resp = self.client.get(
            "/version/", HTTP_ACCEPT="text/html", REMOTE_ADDR="127.0.0.1",
        )
        # 导航请求的 429 会被站点统一的 ThrottleHTMLMiddleware 换成标准 429 页
        self.assertEqual(resp.status_code, 429)
        self.assertIn("后可重试", resp.content.decode())

    def test_default_rpm_is_60(self):
        from common.policy import SitePolicy

        self.assertEqual(SitePolicy.defaults().risk_throttle_rpm, 60)

    def test_window_resets_next_minute(self):
        prefix = "203.0.113.9/32"
        self.assertTrue(risk_score.throttle_allowed(prefix, now=120.1))
        self.assertFalse(risk_score.throttle_allowed(prefix, now=120.5))
        self.assertTrue(risk_score.throttle_allowed(prefix, now=180.0))
        self.assertEqual(risk_score.throttle_window_retry_after(now=120.0), 60)
        self.assertTrue(1 <= risk_score.throttle_window_retry_after(now=120.1) <= 60)

    def test_off_by_default(self):
        set_policy(risk_throttle_enabled=False)
        for _ in range(3):
            resp = self.client.get(
                "/version/", HTTP_ACCEPT="application/json", REMOTE_ADDR="127.0.0.1",
            )
            self.assertEqual(resp.status_code, 200)

    def test_auth_entry_exempt(self):
        for _ in range(3):
            resp = self.client.get(
                "/auth/csrf/", HTTP_ACCEPT="application/json", REMOTE_ADDR="127.0.0.1",
            )
            self.assertNotEqual(resp.status_code, 429)

    def test_logged_in_user_exempt(self):
        user = User.objects.create_user(username="throttle-user", password="pw-test-123")
        client = Client()
        client.force_login(user)
        for _ in range(3):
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


class RiskGateTemplateTest(TestCase):
    """挑战 / 限流页面由 Django 模板渲染（不再在 Python 里拼 HTML 字符串）。"""

    def test_risk_throttled_html_uses_template(self):
        from accounts import risk_score

        req = RequestFactory().get("/version/", HTTP_ACCEPT="text/html")
        resp = risk_score.throttled_response(req, "203.0.113.9/32", retry_after=45)
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp["Retry-After"], "45")
        body = resp.content.decode()
        self.assertIn('data-page="throttled"', body)
        self.assertIn("请求太频繁", body)
        self.assertIn("203.0.113.9/32", body)
        self.assertIn('data-countdown-seconds="45"', body)
        self.assertIn('data-countdown-bar', body)

    def test_banned_html_uses_template(self):
        from accounts import risk

        ban = {
            "prefix": "203.0.113.9/32", "ban_id": "ban-123", "rule": "r1_scan",
            "until": (timezone.now() + timedelta(minutes=20)).isoformat(),
        }
        req = RequestFactory().get("/version/", HTTP_ACCEPT="text/html")
        resp = risk.blocked_response(req, ban)
        self.assertEqual(resp.status_code, 403)
        body = resp.content.decode()
        self.assertIn('data-page="banned"', body)
        self.assertIn("访问被临时限制", body)
        self.assertIn("203.0.113.9/32", body)
        self.assertIn("ban-123", body)
        self.assertIn("r1_scan", body)
