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
