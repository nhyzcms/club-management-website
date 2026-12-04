"""风控封禁（ADR-0053）的测试。

三个约定，破坏任何一个都会让这组测试变成噪音：

* **每个用例先 ``cache.clear()``**：计分全部走缓存桶，locmem 跨用例共享，
  前一用例攒的命中会算到后一用例头上（症状：第一个请求就被封）。
* **变更 IP 要显式传 ``REMOTE_ADDR``**：不传永远是 127.0.0.1，"换 IP"根本没换。
* **影子 / 拦截两种模式都要测**：影子期写的是 ``candidate`` 行且不拦，
  两者混了会得出"开了开关也没生效"的错误结论。
"""
import json
from datetime import timedelta

from django.contrib.auth.models import AnonymousUser, User
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, RequestFactory, TestCase, override_settings
from django.utils import timezone

from common.testing import set_policy

from . import risk
from .models import DeviceToken, RiskBan

IP = "203.0.113.7"
IP2 = "198.51.100.9"
NO_SUCH = "/definitely-not-here/"


def _req(path="/", ip=IP, user=None, accept="application/json"):
    request = RequestFactory().get(path, HTTP_ACCEPT=accept, REMOTE_ADDR=ip)
    request.user = user if user is not None else AnonymousUser()
    return request


@override_settings(RISK_BAN_ENABLED=True)
class PrefixTests(TestCase):
    def test_ipv4_is_single_address(self):
        self.assertEqual(risk.ip_prefix("203.0.113.7"), "203.0.113.7/32")

    def test_ipv6_is_sixty_four(self):
        self.assertEqual(risk.ip_prefix("2001:db8:1:2:aaaa::1"), "2001:db8:1:2::/64")

    def test_garbage_is_empty(self):
        self.assertEqual(risk.ip_prefix("not-an-ip"), "")
        self.assertEqual(risk.ip_prefix(""), "")
        self.assertEqual(risk.ip_prefix(None), "")


@override_settings(RISK_BAN_ENABLED=True)
class ShadowModeTests(TestCase):
    """影子期：写候选行、绝不拦截。"""

    def setUp(self):
        cache.clear()
        set_policy(device_risk_enforce_enabled=False, risk_ban_r2_enabled=False)

    def test_scan_paths_create_candidate_but_do_not_block(self):
        client = Client()
        for _ in range(risk.SCAN_THRESHOLD):
            response = client.get("/.env", REMOTE_ADDR=IP)
            self.assertEqual(response.status_code, 404)

        ban = RiskBan.objects.get(prefix=IP + "/32")
        self.assertEqual(ban.rule, RiskBan.RULE_SCAN)
        self.assertEqual(ban.status, RiskBan.STATUS_CANDIDATE)
        self.assertIsNone(ban.expires_at)

        # 关键：影子期没有拦。第 4 个请求仍然是 404，不是 403。
        self.assertEqual(client.get(NO_SUCH, REMOTE_ADDR=IP).status_code, 404)

    def test_two_hits_are_not_enough(self):
        client = Client()
        for _ in range(risk.SCAN_THRESHOLD - 1):
            client.get("/.env", REMOTE_ADDR=IP)
        self.assertFalse(RiskBan.objects.exists())

    def test_same_prefix_is_deduped(self):
        client = Client()
        for _ in range(risk.SCAN_THRESHOLD + 5):
            client.get("/.env", REMOTE_ADDR=IP)
        self.assertEqual(RiskBan.objects.filter(prefix=IP + "/32").count(), 1)

    def test_login_spray_records_candidate(self):
        client = Client()
        for index in range(risk.LOGIN_FAIL_THRESHOLD):
            client.post(
                "/auth/login/",
                data=json.dumps({"username": f"nobody{index % 5}", "password": "wrong"}),
                content_type="application/json",
                REMOTE_ADDR=IP,
            )
        ban = RiskBan.objects.get(prefix=IP + "/32")
        self.assertEqual(ban.rule, RiskBan.RULE_LOGIN)
        self.assertEqual(ban.status, RiskBan.STATUS_CANDIDATE)
        self.assertEqual(ban.scope, "login")


@override_settings(RISK_BAN_ENABLED=True)
class EnforceModeTests(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(device_risk_enforce_enabled=True, risk_ban_r2_enabled=False)

    def test_block_after_scan_ban(self):
        client = Client()
        for _ in range(risk.SCAN_THRESHOLD):
            client.get("/.env", REMOTE_ADDR=IP)
        ban = RiskBan.objects.get(prefix=IP + "/32")
        self.assertEqual(ban.status, RiskBan.STATUS_ACTIVE)
        self.assertIsNotNone(ban.expires_at)

        blocked = client.get("/version/", REMOTE_ADDR=IP)
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.json()["reason"], "risk_banned")
        self.assertIn("Retry-After", blocked)
        # 别的 IP 不受影响
        self.assertEqual(client.get("/version/", REMOTE_ADDR=IP2).status_code, 200)

    def test_auth_entry_is_never_blocked(self):
        client = Client()
        for _ in range(risk.SCAN_THRESHOLD):
            client.get("/.env", REMOTE_ADDR=IP)
        # 认证入口放行，误封的人还能登录自证
        self.assertNotEqual(client.get("/auth/csrf/", REMOTE_ADDR=IP).status_code, 403)

    def test_logged_in_user_is_exempt(self):
        user = User.objects.create_user(username="banned-but-real", password="pw-test-123")
        client = Client()
        client.force_login(user)
        for _ in range(risk.SCAN_THRESHOLD):
            client.get("/.env", REMOTE_ADDR=IP)
        # 已登录用户不参与计分，也就不该有记录
        self.assertFalse(RiskBan.objects.filter(prefix=IP + "/32").exists())
        self.assertEqual(client.get("/version/", REMOTE_ADDR=IP).status_code, 200)

    def test_header_accept_html_gets_page(self):
        client = Client()
        for _ in range(risk.SCAN_THRESHOLD):
            client.get("/.env", REMOTE_ADDR=IP)
        response = client.get("/version/", REMOTE_ADDR=IP, HTTP_ACCEPT="text/html")
        self.assertEqual(response.status_code, 403)
        self.assertIn("访问被临时限制", response.content.decode())

    def test_login_ban_blocks_only_login_path(self):
        client = Client()
        for index in range(risk.LOGIN_FAIL_THRESHOLD):
            client.post(
                "/auth/login/",
                data=json.dumps({"username": f"nobody{index % 5}", "password": "wrong"}),
                content_type="application/json",
                REMOTE_ADDR=IP,
            )
        self.assertEqual(client.get("/version/", REMOTE_ADDR=IP).status_code, 200)
        self.assertEqual(client.get("/auth/login/", REMOTE_ADDR=IP).status_code, 403)

    def test_ladder_escalates_on_second_offence(self):
        client = Client()
        for _ in range(risk.SCAN_THRESHOLD):
            client.get("/.env", REMOTE_ADDR=IP)
        # 第一轮封禁生效后请求会被拦，先解除（模拟到期），再犯第二次
        RiskBan.objects.update(created_at=timezone.now() - timedelta(hours=7))
        risk.lift(IP + "/32")
        for _ in range(risk.SCAN_THRESHOLD):
            client.get("/.env", REMOTE_ADDR=IP)

        second = RiskBan.objects.order_by("-id").first()
        self.assertEqual(second.strike, 2)
        self.assertGreaterEqual(second.expires_at - second.created_at, timedelta(days=7) - timedelta(minutes=1))

    def test_lift_clears_cache_and_allows_next_request(self):
        client = Client()
        for _ in range(risk.SCAN_THRESHOLD):
            client.get("/.env", REMOTE_ADDR=IP)
        self.assertEqual(client.get("/version/", REMOTE_ADDR=IP).status_code, 403)
        self.assertEqual(risk.lift(IP + "/32"), 1)
        self.assertEqual(client.get("/version/", REMOTE_ADDR=IP).status_code, 200)

    def test_lift_ban_command(self):
        client = Client()
        for _ in range(risk.SCAN_THRESHOLD):
            client.get("/.env", REMOTE_ADDR=IP)
        call_command("lift_ban", "203.0.113.7", verbosity=0)
        self.assertEqual(client.get("/version/", REMOTE_ADDR=IP).status_code, 200)


@override_settings(RISK_BAN_ENABLED=True)
class FloodRuleTests(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(device_risk_enforce_enabled=True, risk_ban_r2_enabled=True)

    def test_fast_flood_creates_ban(self):
        client = Client()
        for _ in range(risk.FLOOD_FAST_THRESHOLD):
            client.get(NO_SUCH, REMOTE_ADDR=IP)
        self.assertTrue(
            RiskBan.objects.filter(prefix=IP + "/32", rule=RiskBan.RULE_FLOOD).exists()
        )

    def test_just_below_threshold_does_nothing(self):
        client = Client()
        for _ in range(risk.FLOOD_FAST_THRESHOLD - 1):
            client.get(NO_SUCH, REMOTE_ADDR=IP)
        self.assertFalse(RiskBan.objects.exists())

    def test_normal_browsing_with_dead_links_is_not_a_flood(self):
        client = Client()
        for _ in range(risk.FLOOD_FAST_THRESHOLD):
            client.get("/version/", REMOTE_ADDR=IP)
            client.get(NO_SUCH, REMOTE_ADDR=IP)  # 404 占比 50%
        self.assertFalse(RiskBan.objects.exists())

    def test_r2_switch_off_keeps_rule_shadowed(self):
        set_policy(risk_ban_r2_enabled=False)
        client = Client()
        for _ in range(risk.FLOOD_FAST_THRESHOLD):
            client.get(NO_SUCH, REMOTE_ADDR=IP)
        ban = RiskBan.objects.get(rule=RiskBan.RULE_FLOOD)
        self.assertEqual(ban.status, RiskBan.STATUS_CANDIDATE)
        self.assertEqual(client.get("/version/", REMOTE_ADDR=IP).status_code, 200)


@override_settings(RISK_BAN_ENABLED=True)
class LoginRuleTests(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(device_risk_enforce_enabled=True)

    def test_single_username_is_not_spray(self):
        request = _req("/auth/login/")
        for _ in range(risk.LOGIN_FAIL_THRESHOLD):
            risk.note_login_failure(request, "same-user")
        self.assertFalse(RiskBan.objects.exists())

    def test_few_failures_across_many_users_is_not_spray(self):
        request = _req("/auth/login/")
        for index in range(risk.LOGIN_FAIL_THRESHOLD - 1):
            risk.note_login_failure(request, f"user{index}")
        self.assertFalse(RiskBan.objects.exists())

    def test_spray_creates_login_scope_ban(self):
        request = _req("/auth/login/")
        for index in range(risk.LOGIN_FAIL_THRESHOLD):
            risk.note_login_failure(request, f"user{index}")
        ban = RiskBan.objects.get()
        self.assertEqual(ban.scope, "login")


@override_settings(RISK_BAN_ENABLED=True)
class DeviceFlagTests(TestCase):
    def setUp(self):
        cache.clear()

    def _token(self):
        return DeviceToken.objects.create(token_id="a" * 32, issued_ip=IP)

    def test_ip_hop_revokes_token_when_enforcing(self):
        set_policy(device_risk_enforce_enabled=True)
        token = self._token()
        risk.note_device_flags(_req(), ["ip_hop"], token.token_id, issued=False)
        token.refresh_from_db()
        self.assertIsNotNone(token.revoked_at)

    def test_ip_hop_does_not_revoke_in_shadow(self):
        set_policy(device_risk_enforce_enabled=False)
        token = self._token()
        risk.note_device_flags(_req(), ["ip_hop"], token.token_id, issued=False)
        token.refresh_from_db()
        self.assertIsNone(token.revoked_at)

    def test_burst_is_counted_but_never_ban(self):
        set_policy(device_risk_enforce_enabled=True)
        risk.note_device_flags(_req(), ["new_token_burst"], "b" * 32, issued=True)
        self.assertFalse(RiskBan.objects.exists())


@override_settings(RISK_BAN_ENABLED=False)
class KillSwitchTests(TestCase):
    def test_nothing_happens_when_switch_is_off(self):
        cache.clear()
        set_policy(device_risk_enforce_enabled=True)
        client = Client()
        for _ in range(risk.SCAN_THRESHOLD + 2):
            client.get("/.env", REMOTE_ADDR=IP)
        self.assertFalse(RiskBan.objects.exists())
        self.assertEqual(client.get("/version/", REMOTE_ADDR=IP).status_code, 200)


@override_settings(RISK_BAN_ENABLED=True)
class OpsSurfaceTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_report_runs(self):
        call_command("risk_report", days=3, verbosity=0)

    def test_activate_candidate(self):
        ban = RiskBan.objects.create(prefix=IP + "/32", rule=RiskBan.RULE_SCAN)
        self.assertTrue(risk.activate(ban))
        ban.refresh_from_db()
        self.assertEqual(ban.status, RiskBan.STATUS_ACTIVE)
        self.assertIsNotNone(ban.expires_at)
