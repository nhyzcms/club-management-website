"""规则类抽象 + 纯计分行为的回归测试（2026-12-31）。

覆盖：
- 规则命中只发信号、不直接写 RiskBan；
- create_ban 不再反向喂分；
- 多信号叠加到 ≥100 后，由中间件写入 score_gate 封禁台账并拦截；小时桶清空不提前解封。
"""
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.test import Client, RequestFactory, TestCase, override_settings

from common.testing import set_policy

from . import risk, risk_score
from .models import RiskBan

IP = "203.0.113.77"


def _req(path="/", ip=IP, user=None, accept="application/json"):
    request = RequestFactory().get(path, HTTP_ACCEPT=accept, REMOTE_ADDR=ip)
    request.user = user if user is not None else AnonymousUser()
    return request


@override_settings(RISK_BAN_ENABLED=True)
class PureScoringRuleTests(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(risk_score_enabled=True, risk_ban_r2_enabled=False)

    def test_r1_scan_emits_signal_and_never_bans(self):
        client = Client()
        for _ in range(risk.SCAN_THRESHOLD):
            client.get("/.env", REMOTE_ADDR=IP)
        self.assertEqual(risk_score.score_of(risk.ip_prefix(IP)), 50)
        self.assertFalse(RiskBan.objects.exists())

    def test_create_ban_does_not_feed_score_back(self):
        self.assertIsNotNone(risk.create_ban(risk.ip_prefix(IP), "r1_scan"))
        self.assertEqual(risk_score.score_of(risk.ip_prefix(IP)), 0)

    def test_rule_hits_reach_band_ban_only_through_middleware(self):
        set_policy(
            risk_score_enabled=True,
            risk_score_ban_enabled=True,
            risk_ban_r2_enabled=False,
        )
        client = Client()
        # R1：probe 50
        for _ in range(risk.SCAN_THRESHOLD):
            client.get("/.env", REMOTE_ADDR=IP)
        self.assertFalse(RiskBan.objects.exists())
        # R3：credential 50 → 总分 100（rules 仍只发信号）
        for index in range(risk.LOGIN_FAIL_THRESHOLD):
            risk.note_login_failure(_req("/auth/login/"), f"spray-{index}")
        self.assertEqual(risk_score.score_of(risk.ip_prefix(IP)), 100)
        self.assertFalse(RiskBan.objects.exists())

        # 下一次请求经过中间件评分档位：写入 score_gate 封禁台账并 403
        response = client.get("/version/", REMOTE_ADDR=IP)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["reason"], "risk_banned")
        ban = RiskBan.objects.get(prefix=risk.ip_prefix(IP))
        self.assertEqual(ban.rule, RiskBan.RULE_SCORE_GATE)
        self.assertEqual(ban.status, RiskBan.STATUS_ACTIVE)

    def test_score_ban_persists_after_hour_bucket_clear(self):
        from unittest.mock import patch

        set_policy(
            risk_score_enabled=True,
            risk_score_ban_enabled=True,
            risk_ban_r2_enabled=False,
        )
        client = Client()
        for _ in range(risk.SCAN_THRESHOLD):
            client.get("/.env", REMOTE_ADDR=IP)
        for index in range(risk.LOGIN_FAIL_THRESHOLD):
            risk.note_login_failure(_req("/auth/login/"), f"persist-{index}")
        self.assertEqual(client.get("/version/", REMOTE_ADDR=IP).status_code, 403)

        # 模拟小时桶清空：分数读数为 0，但封禁台账/缓存仍在 → 仍拦截
        with patch.object(risk_score, "score_of", return_value=0):
            self.assertEqual(client.get("/version/", REMOTE_ADDR=IP).status_code, 403)
        self.assertTrue(
            RiskBan.objects.filter(prefix=risk.ip_prefix(IP), rule=RiskBan.RULE_SCORE_GATE).exists()
        )

    def test_create_score_ban_uses_ladder_and_expired_record_does_not_block_new_strike(self):
        from datetime import timedelta

        from django.core.cache import cache
        from django.utils import timezone

        prefix = risk.ip_prefix(IP)
        first = risk.create_score_ban(prefix, score=100)
        self.assertEqual(first.rule, RiskBan.RULE_SCORE_GATE)
        self.assertGreaterEqual(first.expires_at - first.created_at, timedelta(minutes=59))
        self.assertLessEqual(first.expires_at - first.created_at, timedelta(hours=1, seconds=1))
        # 生效期内不重复创建
        self.assertIsNone(risk.create_score_ban(prefix, score=100))

        # 旧记录到期（缓存也清掉）→ 第二轮按阶梯升到 6 小时
        RiskBan.objects.filter(pk=first.pk).update(
            expires_at=timezone.now() - timedelta(minutes=1),
            created_at=timezone.now() - timedelta(hours=2),
        )
        cache.delete(risk.BAN_KEY.format(prefix=prefix))
        second = risk.create_score_ban(prefix, score=100)
        self.assertEqual(second.strike, 2)
        self.assertGreaterEqual(second.expires_at - second.created_at, timedelta(hours=5, minutes=59))

    def test_rules_do_not_call_create_ban_directly(self):
        from unittest.mock import patch

        from . import risk_rules

        with patch.object(risk, "create_ban", side_effect=AssertionError("规则不应直接封禁")):
            risk.note_response(_req("/.env"), 404)
            risk.note_response(_req("/.env"), 404)
            risk.note_response(_req("/.env"), 404)
            risk.note_login_failure(_req("/auth/login/"), "u1")
            risk.note_device_flags(_req("/"), ["ua_mismatch"], "d" * 32, issued=False)
        self.assertEqual(risk_score.score_of(risk.ip_prefix(IP)), 100)
        self.assertFalse(RiskBan.objects.exists())
        self.assertTrue(risk_rules.RULES)


@override_settings(RISK_BAN_ENABLED=True)
class RuleScoringDisabledTests(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(risk_score_enabled=False, risk_ban_r2_enabled=True)

    def test_rules_do_nothing_when_score_system_off(self):
        client = Client()
        for _ in range(risk.SCAN_THRESHOLD):
            client.get("/.env", REMOTE_ADDR=IP)
        self.assertEqual(risk_score.score_of(risk.ip_prefix(IP)), 0)
        self.assertFalse(RiskBan.objects.exists())


@override_settings(RISK_BAN_ENABLED=True)
class ScoreEventRecordTests(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(risk_score_enabled=True)

    def test_note_signal_records_event_and_dedupes_same_hour(self):
        from riskboard.models import ScoreEvent

        prefix = risk.ip_prefix(IP)
        risk_score.note_signal(prefix, "r1_scan")
        event = ScoreEvent.objects.get(prefix=prefix)
        self.assertEqual(event.signal, "r1_scan")
        self.assertEqual(event.category, "probe")
        self.assertEqual(event.points, 50)
        self.assertEqual(event.score_after, 50)
        self.assertEqual(event.band, "observe")
        # 同小时重复同一信号不重复加分，也不重复写记录
        risk_score.note_signal(prefix, "r1_scan")
        self.assertEqual(ScoreEvent.objects.filter(prefix=prefix).count(), 1)

    def test_multiple_signals_record_each_addition(self):
        from riskboard.models import ScoreEvent

        prefix = risk.ip_prefix(IP)
        risk_score.note_signal(prefix, "r1_scan")      # probe 50
        risk_score.note_signal(prefix, "ua_mismatch")  # token 60 → 总分 100
        events = list(ScoreEvent.objects.filter(prefix=prefix).order_by("id"))
        self.assertEqual([e.points for e in events], [50, 60])
        self.assertEqual([e.score_after for e in events], [50, 100])
        self.assertEqual([e.band for e in events], ["observe", "ban"])
