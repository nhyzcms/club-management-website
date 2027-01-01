"""评分档位处置（2026-12-25 新风控扩展）：throttle 429 / ban 中间件直接 403。"""
import time
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, RequestFactory, TestCase, override_settings

from django.utils import timezone

from accounts import risk, risk_score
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
        with patch.object(risk_score, "score_of") as score_of:
            for _ in range(3):
                resp = self.client.get(
                    "/version/", HTTP_ACCEPT="application/json", REMOTE_ADDR="127.0.0.1",
                )
                self.assertEqual(resp.status_code, 200)
            score_of.assert_not_called()

    def test_auth_entry_exempt(self):
        with patch.object(risk_score, "score_of") as score_of:
            for _ in range(3):
                resp = self.client.get(
                    "/auth/csrf/", HTTP_ACCEPT="application/json", REMOTE_ADDR="127.0.0.1",
                )
                self.assertNotEqual(resp.status_code, 429)
            score_of.assert_not_called()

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

    def test_real_score_blocks_legacy_and_main(self):
        response = self.client.get("/legacy-retro/", HTTP_ACCEPT="text/html")
        self.assertEqual(response.status_code, 403)
        self.assertIn("legacy-retro.css", response.content.decode())
        self.assertEqual(self.client.get("/version/").status_code, 403)
        # 评分封禁由中间件写入 score_gate 台账并拦截
        self.assertEqual(
            RiskBan.objects.filter(rule=RiskBan.RULE_SCORE_GATE, prefix=PREFIX).count(), 1
        )

    def test_ban_gate_creates_score_gate_ban_and_blocks(self):
        resp = self.client.get(
            "/version/", HTTP_ACCEPT="application/json", REMOTE_ADDR="127.0.0.1",
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()["reason"], "risk_banned")
        self.assertTrue(
            RiskBan.objects.filter(rule=RiskBan.RULE_SCORE_GATE, prefix=PREFIX).exists()
        )

    def test_off_by_default(self):
        set_policy(risk_score_ban_enabled=False)
        resp = self.client.get(
            "/version/", HTTP_ACCEPT="application/json", REMOTE_ADDR="127.0.0.1",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(RiskBan.objects.exists())

    def test_logged_in_user_exempt(self):
        user = User.objects.create_user(username="scoreban-user", password="pw-test-123")
        client = Client()
        client.force_login(user)
        resp = client.get(
            "/version/", HTTP_ACCEPT="application/json", REMOTE_ADDR="127.0.0.1",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(RiskBan.objects.exists())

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
        self.assertIn("觉之瞳", body)
        self.assertIn("古明地 觉", body)
        self.assertIn('id="satori-line"', body)
        self.assertIn('data-satori-pools=', body)
        self.assertIn("203.0.113.9/32", body)
        self.assertIn('data-countdown-seconds="45"', body)
        self.assertIn('data-countdown-bar', body)
        self.assertNotIn('限流窗口', body)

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
        self.assertIn("觉之瞳", body)
        self.assertIn("古明地 觉", body)
        self.assertIn('data-satori-pools=', body)
        self.assertIn("203.0.113.9/32", body)
        self.assertIn("ban-123", body)
        self.assertNotIn("r1_scan", body)
        self.assertIn("闭门谢客", body)


@override_settings(RISK_BAN_ENABLED=True)
class LegacyBandTest(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        set_policy(
            risk_score_enabled=True, risk_throttle_enabled=True,
            risk_challenge_enabled=True, risk_score_ban_enabled=True, risk_throttle_rpm=1,
        )
        self.score = self.enterContext(patch.object(risk_score, "score_of", return_value=80))
        self.clock = self.enterContext(patch("accounts.risk_score.time", wraps=time))
        self.clock.time.return_value = 125.0
        self.client = Client(HTTP_ACCEPT="text/html")

    def assert_private(self, response):
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertGreater(int(response["Retry-After"]), 0)
        self.assertNotIn("cookie", response.get("Vary", "").lower())
        self.assertFalse(response.cookies)

    def test_public_read_notice_keeps_headers_for_html_navigation(self):
        self.score.return_value = 0
        with patch("common.throttles.PublicReadThrottle.RATE", "1/min"):
            self.assertEqual(self.client.get("/legacy/").status_code, 200)
            response = self.client.get("/legacy/")
        self.assertEqual(response.status_code, 429)
        self.assert_private(response)
        self.assertIn("请求太频繁", response.content.decode())
        self.assertIn("Content-Security-Policy", response)

    def test_window_resets(self):
        self.assertEqual(self.client.get("/legacy/").status_code, 200)
        self.assertEqual(self.client.get("/legacy-retro/").status_code, 429)
        self.clock.time.return_value = 180.0
        self.assertEqual(self.client.get("/legacy-retro/").status_code, 200)

    @override_settings(RISK_BAN_ENABLED=False)
    def test_emergency_stop(self):
        self.score.return_value = 100
        self.assertEqual(self.client.get("/legacy/").status_code, 200)
        self.score.assert_not_called()

    def test_shared_budget(self):
        self.assertEqual(self.client.get("/version/").status_code, 200)
        for path in ("/legacy/", "/legacy-retro/", "/legacy-new/", "/legacy"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 429)
                self.assert_private(response)
                self.assertIn("User-Agent", response["Vary"])
                self.assertIn("Content-Security-Policy", response)
                self.assertEqual(response["Retry-After"], "55")

    def test_compat_challenge_without_session(self):
        self.score.return_value = 60
        set_policy(risk_throttle_enabled=False)
        self.client.force_login(User.objects.create_user(username="legacy-band"))
        self.assertEqual(self.client.get("/legacy/").status_code, 200)
        response = self.client.get("/legacy-retro/", HTTP_USER_AGENT="Mozilla/2.0 (compatible; MSIE 3.02; Windows 3.1)")
        self.assertEqual(response.status_code, 429)
        self.assert_private(response)
        html = response.content.decode("gbk")
        self.assertIn("请求太频繁", html)
        self.assertIn("legacy-retro.css", html)
        self.assertNotIn("<script", html.lower())

    def test_images_and_head(self):
        self.client.get("/legacy/")
        for base in ("legacy", "legacy-retro"):
            response = self.client.get(f"/{base}/img/{'a' * 40}.jpg")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "image/jpeg")
            self.assertEqual(response["X-Legacy-Throttled"], "1")
            self.assert_private(response)
        response = self.client.head("/legacy/")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.content, b"")
        self.assert_private(response)

    def test_score_ban_and_existing_ban(self):
        self.score.return_value = 100
        for path in ("/legacy-retro/", "/legacy/"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 403)
            self.assert_private(response)
            self.assertIn("访问被临时限制", response.content.decode())
        self.assertEqual(
            RiskBan.objects.filter(rule=RiskBan.RULE_SCORE_GATE, prefix=PREFIX).count(), 1
        )

    def test_score_ban_persists_after_score_drops_until_lift(self):
        self.score.return_value = 100
        self.assertEqual(self.client.get("/legacy/").status_code, 403)
        self.assertEqual(self.client.get("/legacy-retro/").status_code, 403)
        # 小时桶清空/分数归零：封禁仍按台账 TTL 持续，等时间到或人工解除
        self.score.return_value = 0
        self.assertEqual(self.client.get("/legacy-retro/").status_code, 403)
        self.assertEqual(risk.lift(PREFIX), 1)
        self.assertEqual(self.client.get("/legacy-retro/").status_code, 200)

    def test_switches(self):
        for score, switch in ((0, None), (40, None), (60, "risk_challenge_enabled"),
                              (80, "risk_throttle_enabled"), (100, "risk_score_ban_enabled")):
            with self.subTest(score=score):
                self.score.return_value = score
                if switch:
                    set_policy(**{switch: False})
                for _ in range(2):
                    self.assertEqual(self.client.get("/legacy/").status_code, 200)
                if switch:
                    set_policy(**{switch: True})
        self.assertFalse(RiskBan.objects.exists())

    def test_disabled_skips_score_lookup(self):
        set_policy(risk_score_enabled=False)
        self.assertEqual(self.client.get("/legacy/").status_code, 200)
        self.score.assert_not_called()
