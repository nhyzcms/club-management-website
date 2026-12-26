"""候选规则 #2/#4/#5 埋点（2026-12-25 新风控）：只记分，不封 IP。

- #2 404 不同路径数（probe 30）
- #4 账号级登录失败跨 IP 聚合（credential 25）
- #5 写操作突发且无前置读取（behavior 25）
"""
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings

from accounts import risk, risk_score
from common.testing import set_policy

IP = "203.0.113.50"


def _req(path="/", ip=IP, method="get"):
    request = getattr(RequestFactory(), method)(
        path, HTTP_ACCEPT="application/json", REMOTE_ADDR=ip,
    )
    request.user = AnonymousUser()
    return request


@override_settings(RISK_BAN_ENABLED=True)
class RiskSignalRulesTest(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(risk_score_enabled=True)

    def test_distinct_404_paths_emit_signal(self):
        for i in range(risk.DISTINCT_404_THRESHOLD):
            risk.note_response(_req(f"/missing-{i}"), 404)
        prefix = risk.ip_prefix(IP)
        # 30 个不同路径同样触发 R2 洪水（40）+ 新增 distinct 信号（同类内 ×0.5 → +15）= 55
        self.assertEqual(risk_score.score_of(prefix), 55)
        # 重复同一路径不累加
        for _ in range(10):
            risk.note_response(_req("/missing-0"), 404)
        self.assertEqual(risk_score.score_of(prefix), 55)

    def test_login_failures_across_ips(self):
        for i in range(risk.LOGIN_MULTI_IP_THRESHOLD):
            risk.note_login_failure(_req(ip=f"203.0.113.{i + 1}"), "victim")
        last_prefix = risk.ip_prefix(f"203.0.113.{risk.LOGIN_MULTI_IP_THRESHOLD}")
        self.assertEqual(risk_score.score_of(last_prefix), 25)

    def test_write_burst_without_prior_reads(self):
        for _ in range(risk.WRITE_BURST_THRESHOLD):
            risk.note_response(_req("/api/x/", method="post"), 201)
        self.assertEqual(risk_score.score_of(risk.ip_prefix(IP)), 25)

    def test_write_burst_ignored_when_reads_dominate(self):
        for _ in range(risk.WRITE_BURST_THRESHOLD):
            risk.note_response(_req("/api/x/"), 200)
        for _ in range(risk.WRITE_BURST_THRESHOLD):
            risk.note_response(_req("/api/x/", method="post"), 201)
        self.assertEqual(risk_score.score_of(risk.ip_prefix(IP)), 0)
