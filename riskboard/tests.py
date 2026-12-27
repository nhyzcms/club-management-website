"""风控系统后台（riskboard）：单例策略 + 总览数据 + admin 页面。"""
from datetime import timedelta

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from accounts import risk_score
from accounts.models import RiskBan
from common.policy import get_policy, invalidate_policy_cache
from common.testing import set_policy

from . import overview
from .models import RiskPolicy


class RiskPolicyModelTest(TestCase):
    def setUp(self):
        cache.clear()

    def test_defaults_when_no_row(self):
        policy = get_policy()
        self.assertFalse(policy.risk_score_enabled)
        self.assertFalse(policy.risk_challenge_enabled)
        self.assertFalse(policy.risk_throttle_enabled)
        self.assertFalse(policy.risk_score_ban_enabled)
        self.assertEqual(policy.challenge_mode, "turnstile")
        self.assertEqual(policy.challenge_difficulty, 16)

    def test_save_is_singleton_and_invalidates_cache(self):
        self.assertFalse(get_policy().risk_score_enabled)  # 先缓存一份
        row = RiskPolicy(pk=99, risk_score_enabled=True, challenge_mode="pow",
                         challenge_difficulty=12)
        row.save()
        self.assertEqual(row.pk, 1)
        self.assertEqual(RiskPolicy.objects.count(), 1)
        policy = get_policy()
        self.assertTrue(policy.risk_score_enabled)
        self.assertEqual(policy.challenge_mode, "pow")
        self.assertEqual(policy.challenge_difficulty, 12)

    def test_set_policy_roundtrip(self):
        set_policy(risk_score_enabled=True, risk_throttle_enabled=True)
        self.assertTrue(risk_score.enabled())
        self.assertTrue(risk_score.throttle_enabled())
        self.assertFalse(risk_score.challenge_enabled())

    def test_challenge_mode_from_policy(self):
        from accounts import turnstile

        set_policy(challenge_mode="pow")
        self.assertTrue(turnstile.is_pow_mode())
        self.assertEqual(turnstile.challenge_mode(), "pow")
        set_policy(challenge_mode="off")
        self.assertTrue(turnstile.passes_turnstile(None, ""))


class OverviewTest(TestCase):
    def setUp(self):
        cache.clear()

    def test_collect_reads_metrics_and_policy(self):
        today = timezone.localdate().strftime("%Y%m%d")
        cache.set(f"rk:stat:{today}:requests", 42, 60)
        cache.set(f"rk:stat:{today}:throttled", 3, 60)
        set_policy(risk_score_enabled=True, risk_throttle_enabled=True)
        data = overview.collect(days=1)
        self.assertTrue(data["score_enabled"])
        self.assertTrue(data["throttle_enabled"])
        self.assertFalse(data["score_ban_enabled"])
        self.assertEqual(data["throttled_today"], 3)
        metrics = {m["key"]: m for m in data["metrics"]}
        self.assertEqual(metrics["requests"]["today"], 42)
        self.assertEqual(metrics["requests"]["week"], 42)
        self.assertEqual(data["challenge_mode"], "turnstile")
        bands = {b["name"]: b for b in data["bands"]}
        self.assertTrue(bands["throttle"]["enabled"])
        self.assertFalse(bands["challenge"]["enabled"])

    def test_overview_shows_ban_counts(self):
        prefix = "203.0.113.9/32"
        RiskBan.objects.create(
            prefix=prefix, rule="r9_score", status=RiskBan.STATUS_ACTIVE,
            scope="all", strike=1, expires_at=timezone.now() + timedelta(hours=1),
        )
        data = overview.collect(days=1)
        self.assertEqual(data["active_bans"], 1)
        self.assertEqual(len(data["recent_bans"]), 1)


@override_settings(RISK_BAN_ENABLED=True)
class AdminPageTest(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_superuser(
            username="risk-admin", password="pw-test-123", email="a@example.com",
        )
        self.client = Client()
        self.client.force_login(self.admin)

    def test_changelist_redirects_to_change(self):
        resp = self.client.get("/admin/riskboard/riskpolicy/")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/admin/riskboard/riskpolicy/1/change/", resp["Location"])

    def test_change_page_renders_overview_and_form(self):
        resp = self.client.get("/admin/riskboard/riskpolicy/1/change/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("风控系统", body)
        self.assertIn("档位与当前生效状态", body)
        self.assertIn("评分系统", body)
        self.assertIn("已关闭", body)

    def test_post_toggles_switches(self):
        resp = self.client.post("/admin/riskboard/riskpolicy/1/change/", {
            "risk_score_enabled": "on",
            "risk_challenge_enabled": "on",
            "challenge_mode": "pow",
            "challenge_difficulty": "12",
            "risk_throttle_rpm": "60",
            "observe_intel_daily_limit": "200",
        })
        self.assertEqual(resp.status_code, 302)
        row = RiskPolicy.objects.get(pk=1)
        self.assertTrue(row.risk_score_enabled)
        self.assertTrue(row.risk_challenge_enabled)
        self.assertFalse(row.risk_throttle_enabled)
        self.assertEqual(row.challenge_mode, "pow")
        self.assertEqual(row.challenge_difficulty, 12)
        policy = get_policy()
        self.assertTrue(policy.risk_score_enabled)
        self.assertFalse(policy.risk_score_ban_enabled)
        self.assertEqual(policy.challenge_mode, "pow")


class ActiveScoresTest(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(risk_score_enabled=True)

    def test_lists_prefixes_sorted_with_categories_and_signals(self):
        p1 = "203.0.113.5/32"
        p2 = "198.51.100.7/32"
        risk_score.note_signal(p1, "r1_scan")  # probe 50
        risk_score.note_signal(p2, "new_token_burst")  # token 20
        risk_score.note_signal(p2, "ip_hop")  # token 30 → 30 + 0.5*(50-30) = 40
        rows = risk_score.active_scores()
        self.assertEqual([r["prefix"] for r in rows], [p1, p2])
        self.assertEqual(rows[0]["score"], 50)
        self.assertEqual(rows[0]["band"], "observe")
        self.assertIn("r1_scan", rows[0]["signals"])
        self.assertEqual(rows[1]["score"], 40)
        self.assertEqual(rows[1]["band"], "observe")
        self.assertEqual({c["cat"] for c in rows[1]["categories"]}, {"token"})
        self.assertEqual(sorted(rows[1]["signals"]), ["ip_hop", "new_token_burst"])

    def test_ipv6_prefix_survives_key_parsing(self):
        p6 = "2001:db8:abcd::/64"
        risk_score.note_signal(p6, "r1_scan")
        rows = risk_score.active_scores()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["prefix"], p6)
        self.assertEqual(rows[0]["score"], 50)

    def test_no_scores_when_disabled_or_empty(self):
        set_policy(risk_score_enabled=False)
        self.assertEqual(risk_score.note_signal("203.0.113.9/32", "r1_scan"), 0)
        self.assertEqual(risk_score.active_scores(), [])

    def test_day_signal_counts(self):
        risk_score.note_signal("203.0.113.5/32", "r1_scan")
        risk_score.note_signal("203.0.113.6/32", "r1_scan")
        risk_score.note_signal("203.0.113.7/32", "write_burst")
        self.assertEqual(
            risk_score.day_signal_counts(), {"r1_scan": 2, "write_burst": 1},
        )


class ScoreStatusAdminTest(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_superuser(
            username="score-admin", password="pw-test-123", email="a@example.com",
        )
        self.client = Client()
        self.client.force_login(self.admin)

    def test_page_renders_scores_and_filters(self):
        set_policy(risk_score_enabled=True)
        risk_score.note_signal("203.0.113.5/32", "r1_scan")
        resp = self.client.get("/admin/riskboard/riskstatus/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("评分状态", body)
        self.assertIn("203.0.113.5/32", body)
        self.assertIn("r1_scan", body)
        self.assertIn("probe", body)

        resp = self.client.get("/admin/riskboard/riskstatus/?q=198.51")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("203.0.113.5/32", resp.content.decode())
        self.assertIn("没有匹配", resp.content.decode())

    def test_page_empty_state_and_disabled_banner(self):
        resp = self.client.get("/admin/riskboard/riskstatus/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("没有任何 IP 前缀被记分", body)
        self.assertIn("评分系统当前处于关闭状态", body)

    def test_policy_page_links_to_score_status(self):
        resp = self.client.get("/admin/riskboard/riskpolicy/1/change/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("/admin/riskboard/riskstatus/", resp.content.decode())


class ObserveIntelAdminTest(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_superuser(
            username="intel-admin", password="pw-test-123", email="intel@example.com",
        )
        self.client = Client()
        self.client.force_login(self.admin)

    def test_score_page_shows_intel(self):
        from accounts import observe_intel

        set_policy(risk_score_enabled=True, observe_intel_enabled=True)
        prefix = "203.0.113.5/32"
        risk_score.note_signal(prefix, "r1_scan")
        cache.set(observe_intel.intel_key(prefix), {
            "ip": "203.0.113.5", "type": "datacenter", "type_reason": "hosting ASN",
            "proxy_score": 50, "is_hosting": True,
            "asn": {"number": 64500, "name": "EXAMPLE-AS", "info": "示例云"},
            "country": {"code": "US", "name": "美国"},
            "threat": {"listed": False, "score": 0, "level": "low"},
            "risk_factors": ["hosting"],
            "fetched_at": "2026-12-27T04:00:00+08:00",
        }, 3600)
        resp = self.client.get("/admin/riskboard/riskstatus/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("观察情报", body)
        self.assertIn("datacenter", body)
        self.assertIn("示例云", body)
        self.assertIn("proxy_score 50", body)

    def test_policy_page_has_intel_fields(self):
        resp = self.client.get("/admin/riskboard/riskpolicy/1/change/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("observe_intel_enabled", body)
        self.assertIn("ipchaxun_api_key", body)
        self.assertIn("observe_intel_daily_limit", body)
        self.assertIn("观察期情报", body)
