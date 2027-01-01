"""风控封禁（ADR-0053）的测试。

三个约定，破坏任何一个都会让这组测试变成噪音：

* **每个用例先 ``cache.clear()``**：计分全部走缓存桶，locmem 跨用例共享，
  前一用例攒的命中会算到后一用例头上（症状：第一个请求就被封）。
* **变更 IP 要显式传 ``REMOTE_ADDR``**：不传永远是 127.0.0.1，"换 IP"根本没换。
* **默认就是拦**（2026-12-04 取消影子期）：命中即写 ``active`` 行。唯一的「不拦」
  是 ``RISK_BAN_ENABLED=False`` 总闸，以及 R2 自己的策略开关。
"""
import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser, User
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, RequestFactory, TestCase, override_settings
from django.utils import timezone

from common.testing import set_policy

from . import risk, risk_rules, risk_score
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
class EnforceModeTests(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(risk_ban_r2_enabled=False)

    def _legacy_ban(self, ip=IP, rule="r1_scan"):
        """人工/历史封禁（规则层不再直接写 RiskBan，封禁台账机制仍保留）。"""
        ban = risk.create_ban(risk.ip_prefix(ip), rule)
        self.assertIsNotNone(ban)
        return ban

    def test_default_policy_enforces_immediately(self):
        """历史封禁台账写入即生效：人工/旧记录仍按 active 拦截。"""
        self._legacy_ban(IP2)
        client = Client()
        self.assertEqual(client.get("/version/", REMOTE_ADDR=IP2).status_code, 403)

    def test_block_after_scan_ban(self):
        ban = self._legacy_ban(IP)
        self.assertEqual(ban.status, RiskBan.STATUS_ACTIVE)
        self.assertIsNotNone(ban.expires_at)

        client = Client()
        blocked = client.get("/version/", REMOTE_ADDR=IP)
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.json()["reason"], "risk_banned")
        self.assertIn("Retry-After", blocked)
        # 别的 IP 不受影响
        self.assertEqual(client.get("/version/", REMOTE_ADDR=IP2).status_code, 200)

    def test_auth_entry_is_never_blocked(self):
        self._legacy_ban(IP)
        client = Client()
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
        self._legacy_ban(IP)
        client = Client()
        response = client.get("/version/", REMOTE_ADDR=IP, HTTP_ACCEPT="text/html")
        self.assertEqual(response.status_code, 403)
        self.assertIn("访问被临时限制", response.content.decode())

    def test_login_ban_blocks_only_login_path(self):
        self._legacy_ban(IP, "r3_login_spray")
        client = Client()
        self.assertEqual(client.get("/version/", REMOTE_ADDR=IP).status_code, 200)
        self.assertEqual(client.get("/auth/login/", REMOTE_ADDR=IP).status_code, 403)

    def test_ladder_escalates_on_second_offence(self):
        self._legacy_ban(IP)
        # 第一轮封禁生效后请求会被拦，先解除（模拟到期），再犯第二次
        RiskBan.objects.update(created_at=timezone.now() - timedelta(hours=7))
        risk.lift(IP + "/32")
        second = self._legacy_ban(IP)
        self.assertEqual(second.strike, 2)
        self.assertGreaterEqual(second.expires_at - second.created_at, timedelta(days=7) - timedelta(minutes=1))

    def test_lift_clears_cache_and_allows_next_request(self):
        self._legacy_ban(IP)
        client = Client()
        self.assertEqual(client.get("/version/", REMOTE_ADDR=IP).status_code, 403)
        self.assertEqual(risk.lift(IP + "/32"), 1)
        self.assertEqual(client.get("/version/", REMOTE_ADDR=IP).status_code, 200)

    def test_lift_ban_command(self):
        self._legacy_ban(IP)
        client = Client()
        call_command("lift_ban", "203.0.113.7", verbosity=0)
        self.assertEqual(client.get("/version/", REMOTE_ADDR=IP).status_code, 200)


@override_settings(RISK_BAN_ENABLED=True)
class FloodRuleTests(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(risk_ban_r2_enabled=True, risk_score_enabled=True)

    def _score(self):
        return risk_score.score_of(risk.ip_prefix(IP))

    def test_fast_flood_emits_signal_without_ban(self):
        client = Client()
        for _ in range(risk.FLOOD_FAST_THRESHOLD):
            client.get(NO_SUCH, REMOTE_ADDR=IP)
        self.assertEqual(self._score(), 40)
        self.assertFalse(RiskBan.objects.exists())
        # 同小时重复命中同一信号不叠分
        for _ in range(5):
            client.get(NO_SUCH, REMOTE_ADDR=IP)
        self.assertEqual(self._score(), 40)

    def test_just_below_threshold_does_nothing(self):
        client = Client()
        for _ in range(risk.FLOOD_FAST_THRESHOLD - 1):
            client.get(NO_SUCH, REMOTE_ADDR=IP)
        self.assertEqual(self._score(), 0)
        self.assertFalse(RiskBan.objects.exists())

    def test_normal_browsing_with_dead_links_is_not_a_flood(self):
        client = Client()
        for _ in range(risk.FLOOD_FAST_THRESHOLD):
            client.get("/version/", REMOTE_ADDR=IP)
            client.get(NO_SUCH, REMOTE_ADDR=IP)  # 404 占比 50%
        self.assertEqual(self._score(), 0)
        self.assertFalse(RiskBan.objects.exists())

    def test_r2_switch_off_emits_no_signal(self):
        set_policy(risk_ban_r2_enabled=False, risk_score_enabled=True)
        client = Client()
        for _ in range(risk.FLOOD_FAST_THRESHOLD):
            client.get(NO_SUCH, REMOTE_ADDR=IP)
        self.assertEqual(self._score(), 0)
        self.assertFalse(RiskBan.objects.exists())


@override_settings(RISK_BAN_ENABLED=True)
class LoginRuleTests(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(risk_score_enabled=True)

    def test_single_username_is_not_spray(self):
        request = _req("/auth/login/")
        for _ in range(risk.LOGIN_FAIL_THRESHOLD):
            risk.note_login_failure(request, "same-user")
        self.assertEqual(risk_score.score_of(risk.ip_prefix(IP)), 0)
        self.assertFalse(RiskBan.objects.exists())

    def test_few_failures_across_many_users_is_not_spray(self):
        request = _req("/auth/login/")
        for index in range(risk.LOGIN_FAIL_THRESHOLD - 1):
            risk.note_login_failure(request, f"user{index}")
        self.assertEqual(risk_score.score_of(risk.ip_prefix(IP)), 0)
        self.assertFalse(RiskBan.objects.exists())

    def test_spray_emits_signal_without_login_ban(self):
        request = _req("/auth/login/")
        for index in range(risk.LOGIN_FAIL_THRESHOLD):
            risk.note_login_failure(request, f"user{index}")
        self.assertEqual(risk_score.score_of(risk.ip_prefix(IP)), 50)
        self.assertFalse(RiskBan.objects.exists())


@override_settings(RISK_BAN_ENABLED=True)
class DeviceFlagTests(TestCase):
    def setUp(self):
        cache.clear()

    def _token(self):
        return DeviceToken.objects.create(token_id="a" * 32, issued_ip=IP)

    def test_ip_hop_always_revokes_token(self):
        token = self._token()
        risk.note_device_flags(_req(), ["ip_hop"], token.token_id, issued=False)
        token.refresh_from_db()
        self.assertIsNotNone(token.revoked_at)

    def test_burst_is_counted_but_never_ban(self):
        risk.note_device_flags(_req(), ["new_token_burst"], "b" * 32, issued=True)
        self.assertFalse(RiskBan.objects.exists())


@override_settings(RISK_BAN_ENABLED=False)
class KillSwitchTests(TestCase):
    def test_nothing_happens_when_switch_is_off(self):
        cache.clear()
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

    def test_effective_status_is_derived_from_expires_at(self):
        active = RiskBan.objects.create(
            prefix=IP + "/32", rule="r1_scan", status=RiskBan.STATUS_ACTIVE,
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        expired = RiskBan.objects.create(
            prefix=IP2 + "/32", rule="r1_scan", status=RiskBan.STATUS_ACTIVE,
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        self.assertEqual(active.effective_status, RiskBan.STATUS_ACTIVE)
        self.assertEqual(expired.effective_status, RiskBan.STATUS_EXPIRED)
        self.assertEqual(expired.get_effective_status_display(), "已到期")
        # 派生显示不改写历史 status
        self.assertEqual(expired.status, RiskBan.STATUS_ACTIVE)
        self.assertEqual(expired.__str__().split()[-1], "active")

    def test_admin_status_filter_uses_derived_expired(self):
        from django.contrib import admin as dj_admin
        from django.contrib.auth.models import AnonymousUser

        from .admin import RiskBanStatusFilter

        RiskBan.objects.create(
            prefix=IP + "/32", rule="r1_scan", status=RiskBan.STATUS_ACTIVE,
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        expired = RiskBan.objects.create(
            prefix=IP2 + "/32", rule="r1_scan", status=RiskBan.STATUS_ACTIVE,
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        request = RequestFactory().get("/", {"state": "expired"})
        request.user = AnonymousUser()
        filt = RiskBanStatusFilter(
            request, {"state": ["expired"]}, RiskBan, dj_admin.site._registry[RiskBan],
        )
        self.assertEqual(list(filt.queryset(request, RiskBan.objects.all())), [expired])

@override_settings(RISK_BAN_ENABLED=True)
class RuleRegistryTests(TestCase):
    """规则清单（accounts/risk_rules.py 的 BAN_RULES）的契约与扩展性。"""

    def setUp(self):
        cache.clear()

    def test_rule_registry_contract(self):
        from common.policy import SitePolicy

        from . import risk_rules

        defaults = SitePolicy.defaults()
        self.assertTrue(risk_rules.BAN_RULES)
        for key, rule in risk_rules.BAN_RULES.items():
            with self.subTest(rule=key):
                self.assertEqual(rule.name, key)
                self.assertTrue(rule.label)
                self.assertIn(rule.scope, risk.SCOPE_MATCHERS)
                self.assertTrue(rule.ladder)
                self.assertTrue(all(isinstance(step, timedelta) for step in rule.ladder))
                if rule.policy_switch:
                    self.assertIsInstance(getattr(defaults, rule.policy_switch), bool)
        self.assertEqual(
            tuple(RiskBan.RULE_CHOICES),
            risk_rules.RULE_CHOICES + ((RiskBan.RULE_SCORE_GATE, "评分阈值（中间件）"),),
        )

        # 新规则类注册表：元数据/信号/分发契约
        names = [rule.name for rule in risk_rules.RULES]
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(risk_rules.RULES)
        for rule in risk_rules.RULES:
            with self.subTest(rule=rule.name):
                self.assertTrue(rule.label)
                self.assertIsInstance(rule.event, risk_rules.RuleEvent)
                self.assertTrue(rule.emits)
                for signal in rule.emits:
                    self.assertIn(signal, risk_score.SIGNALS)
                if rule.policy_switch:
                    self.assertIsInstance(getattr(defaults, rule.policy_switch), bool)
                if rule.event is risk_rules.RuleEvent.DEVICE_FLAG:
                    self.assertTrue(rule.flags)
        for event in risk_rules.RuleEvent:
            self.assertIn(event, risk_rules.RULES_BY_EVENT)
            self.assertEqual(
                risk_rules.RULES_BY_EVENT[event],
                tuple(r for r in risk_rules.RULES if r.event is event),
            )
        for flag in ("new_token_burst", "ip_hop", "ua_mismatch"):
            self.assertTrue(risk_rules.DEVICE_RULES_BY_FLAG[flag])

    def test_unknown_scope_is_not_blocked(self):
        request = _req("/version/")
        with self.assertLogs("accounts.risk", level="WARNING"):
            self.assertFalse(risk.should_block(request, {"scope": "nope", "rule": "r1_scan"}))

    def test_unknown_rule_does_not_raise(self):
        with self.assertLogs("accounts.risk", level="ERROR"):
            self.assertIsNone(risk.create_ban(IP + "/32", "r9_nope"))

    def test_new_rule_works_from_registry_only(self):
        from .risk_rules import BAN_RULES, SCOPE_ALL, BanRule

        new_rule = BanRule("r9_test", "测试规则", SCOPE_ALL, (timedelta(minutes=5),))
        with patch.dict(BAN_RULES, {"r9_test": new_rule}):
            ban = risk.create_ban(IP + "/32", "r9_test")
            self.assertIsNotNone(ban)
            ban.refresh_from_db()
            self.assertEqual(ban.status, RiskBan.STATUS_ACTIVE)
            self.assertEqual(ban.scope, "all")
            self.assertGreaterEqual(ban.expires_at - ban.created_at, timedelta(minutes=4, seconds=59))
            self.assertTrue(risk.should_block(_req("/version/"), risk.active_ban(_req("/version/"))))
        # 出表后 create_ban 不再认这条规则（记日志、返回 None，不抛）
        with self.assertLogs("accounts.risk", level="ERROR"):
            self.assertIsNone(risk.create_ban(IP2 + "/32", "r9_test"))

    def test_handler_failure_is_isolated(self):
        class BoomRule(risk_rules.RiskRule):
            name = "boom"
            label = "必然抛异常的规则"
            event = risk_rules.RuleEvent.RESPONSE

            def evaluate(self, ctx):
                raise RuntimeError("boom")

        set_policy(risk_score_enabled=True)
        with patch.dict(
            risk.RULES_BY_EVENT,
            {risk.RuleEvent.RESPONSE: (BoomRule(), risk_rules.R1ScanRule())},
        ):
            request = _req("/.env")
            with self.assertLogs("accounts.risk", level="ERROR"):
                for _ in range(risk.SCAN_THRESHOLD):
                    risk.note_response(request, 404)
        self.assertEqual(risk_score.score_of(risk.ip_prefix(IP)), 50)
        self.assertFalse(RiskBan.objects.exists())

@override_settings(RISK_BAN_ENABLED=True)
class UaMismatchRuleTests(TestCase):
    """R6：UA 家族不符 → 吊销令牌；同 IP 多枚令牌触发 → 封 IP。"""

    def setUp(self):
        cache.clear()
        set_policy(risk_score_enabled=True)

    def _token(self, token_id):
        return DeviceToken.objects.create(token_id=token_id, issued_ip=IP)

    def test_mismatch_revokes_token_and_counts_once_per_token(self):
        token = self._token("c" * 32)
        request = _req("/")
        risk.note_device_flags(request, ["ua_mismatch"], token.token_id, issued=False)
        token.refresh_from_db()
        self.assertIsNotNone(token.revoked_at)
        self.assertTrue(token.risk_flags.get("ua_mismatch"))
        # 同一令牌重复触发不再计数（否则吊销后每个请求都会再 +1，秒刷阈值）
        for _ in range(risk.UA_MISMATCH_THRESHOLD + 2):
            risk.note_device_flags(request, ["ua_mismatch"], token.token_id, issued=False)
        self.assertEqual(risk_score.score_of(risk.ip_prefix(IP)), 60)
        self.assertFalse(RiskBan.objects.exists())

    def test_distinct_tokens_from_same_ip_reach_threshold_and_score(self):
        request = _req("/")
        for index in range(risk.UA_MISMATCH_THRESHOLD - 1):
            risk.note_device_flags(request, ["ua_mismatch"], f"{index:032d}", issued=False)
        self.assertEqual(risk_score.score_of(risk.ip_prefix(IP)), 60)
        risk.note_device_flags(
            request, ["ua_mismatch"], f"{risk.UA_MISMATCH_THRESHOLD - 1:032d}", issued=False
        )
        # ua_mismatch 60 + r6_ua_mismatch 40 同类折半 = 80；只记分，不直接封禁
        self.assertEqual(risk_score.score_of(risk.ip_prefix(IP)), 80)
        self.assertFalse(RiskBan.objects.exists())

UA_IE6 = "Mozilla/4.0 (compatible; MSIE 6.0; Windows NT 5.1)"
UA_IE4 = "Mozilla/4.0 (compatible; MSIE 4.01; Windows 95)"
UA_IE3 = "Mozilla/2.0 (compatible; MSIE 3.02; Windows 3.1)"
UA_MODERN = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36"
IP_LEGACY = "192.0.2.44"


@override_settings(RISK_BAN_ENABLED=True)
class LegacyReadonlyPathTests(TestCase):
    """旧版只读页（/legacy/、/legacy-retro/）也受风控保护，但不能破坏它的无状态约定。

    背景：以前 RiskGuardMiddleware 直接跳过 /legacy/。结果是扫描器在 /legacy/ 下
    枚举不存在页面（404 洪水 R2 不计）、发封面/页面请求都不进桶；被封的 IP 仍能
    匿名打 /legacy/ 的 CPU 入口（首屏 ~150 次 SQL）。修复后 legacy 按匿名口径计分、
    一样封禁，但计分不能读 request.user / session，否则响应会带 Vary: Cookie，
    共享缓存整层失效、旧浏览器（不带 Cookie）只能拿到缓存之外的响应。
    """

    def setUp(self):
        cache.clear()
        set_policy(risk_ban_r2_enabled=False)

    def _ban_by_scan(self, ip=IP_LEGACY):
        """保留旧测试名：用历史 r1_scan 封禁台账条目构造「已封」状态（规则层已不直接封）。"""
        self.assertIsNotNone(risk.create_ban(risk.ip_prefix(ip), "r1_scan"))
        self.assertTrue(RiskBan.objects.filter(prefix=ip + "/32", status=RiskBan.STATUS_ACTIVE).exists())
        return Client()

    def test_ban_blocks_standard_legacy_page_with_legacy_headers(self):
        client = self._ban_by_scan()
        response = client.get("/legacy/", REMOTE_ADDR=IP_LEGACY, HTTP_USER_AGENT=UA_IE6)
        self.assertEqual(response.status_code, 403)
        html = response.content.decode("utf-8")
        self.assertIn("访问被临时限制", html)
        self.assertIn("legacy/legacy.css", html)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIn("Retry-After", response)
        self.assertTrue(response["Content-Security-Policy"])
        vary = [v.strip() for v in response["Vary"].split(",")]
        self.assertIn("User-Agent", vary)
        self.assertNotIn("Cookie", vary)
        self.assertFalse(response.has_header("Set-Cookie"))
        # 别的 IP 照常访问（403 不能被共享缓存带给别人）
        other = client.get("/legacy/", REMOTE_ADDR=IP2, HTTP_USER_AGENT=UA_IE6)
        self.assertEqual(other.status_code, 200)

    def test_ban_page_follows_retro_route_for_ie4(self):
        client = Client()
        # IE4 请求 /legacy/ 先被导流中间件 302 到 /legacy-retro/（这一步在风控之前）
        redirect = client.get("/legacy/", REMOTE_ADDR=IP2, HTTP_USER_AGENT=UA_IE4)
        self.assertEqual(redirect.status_code, 302)
        self.assertEqual(redirect["Location"], "/legacy-retro/")

        client = self._ban_by_scan()
        response = client.get("/legacy-retro/", REMOTE_ADDR=IP_LEGACY, HTTP_USER_AGENT=UA_IE4)
        self.assertEqual(response.status_code, 403)
        html = response.content.decode("utf-8")
        self.assertIn("legacy/legacy-retro.css", html)
        self.assertIn("访问被临时限制", html)
        self.assertIn("no-store", response["Cache-Control"])

    def test_ban_page_is_gbk_for_ie3(self):
        client = self._ban_by_scan()
        response = client.get("/legacy-retro/", REMOTE_ADDR=IP_LEGACY, HTTP_USER_AGENT=UA_IE3)
        self.assertEqual(response.status_code, 403)
        self.assertIn("gb2312", response["Content-Type"])
        self.assertIn("访问被临时限制", response.content.decode("gbk"))

    def test_legacy_404s_are_scored_under_r2_without_direct_ban(self):
        set_policy(risk_ban_r2_enabled=True, risk_score_enabled=True)
        ip = "192.0.2.45"
        client = Client()
        for index in range(risk.FLOOD_FAST_THRESHOLD):
            missing = client.get(
                f"/legacy/no-such-page-{index}/", REMOTE_ADDR=ip, HTTP_USER_AGENT=UA_IE6
            )
            self.assertEqual(missing.status_code, 404)
        self.assertFalse(RiskBan.objects.exists())
        self.assertEqual(risk_score.score_of(risk.ip_prefix(ip)), 40)
        # 规则不再直接封禁，只读页仍可访问（是否拦截由评分档位决定）
        self.assertEqual(
            client.get("/legacy/", REMOTE_ADDR=ip, HTTP_USER_AGENT=UA_IE6).status_code, 200
        )

    def test_legacy_scoring_does_not_read_session_or_add_vary_cookie(self):
        # 匿名
        client = Client()
        anon = client.get("/legacy/", REMOTE_ADDR=IP2, HTTP_USER_AGENT=UA_MODERN)
        self.assertEqual(anon.status_code, 200)
        vary = [v.strip() for v in anon["Vary"].split(",")]
        self.assertIn("User-Agent", vary)
        self.assertNotIn("Cookie", vary)
        self.assertFalse(anon.has_header("Set-Cookie"))
        # 带登录会话也一样：legacy 一律按匿名口径计分，不碰 session
        user = User.objects.create_user(username="legacy-reader", password="x")
        client.force_login(user)
        authed = client.get("/legacy/", REMOTE_ADDR=IP2, HTTP_USER_AGENT=UA_MODERN)
        self.assertEqual(authed.status_code, 200)
        vary = [v.strip() for v in authed["Vary"].split(",")]
        self.assertIn("User-Agent", vary)
        self.assertNotIn("Cookie", vary)
        # 计分确实生效：被封的 IP，即使带着登录会话访问 legacy 也一样被拦
        # （legacy 按匿名口径计分/封禁，不看登录态；封禁是 IP 维度的）
        banned = self._ban_by_scan()
        response = banned.get("/legacy/", REMOTE_ADDR=IP_LEGACY, HTTP_USER_AGENT=UA_MODERN)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(client.get("/legacy/", REMOTE_ADDR=IP_LEGACY).status_code, 403)
