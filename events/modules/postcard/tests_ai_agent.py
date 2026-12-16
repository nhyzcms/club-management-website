"""明信片 AI 审核 · agent 审核流测试（结构化判定 / 轨迹 / 配置字段）。"""
from __future__ import annotations

from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from common.ai_agent import AgentError, AgentResult
from common.models import AIReviewTrace

from . import ai as ai_mod
from .models import PostcardAIConfig, PostcardPhoto
from .tests import (
    _add_sample,
    _admin,
    _ai_config,
    _barcodes,
    _config_event,
    _make_registration,
    _verdict,
)


class PostcardAgentReviewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.event, _ = _config_event()
        _barcodes(self.event, ["2000001"])
        self.sample = _add_sample(self.event)
        self.cfg = _ai_config()
        self.cfg.search_provider = "tavily"
        self.cfg.search_api_key = "search-sk"
        self.cfg.save(update_fields=["search_provider", "search_api_key"])
        self.reg = _make_registration(self.event, ["2000001"])
        self.item = self.reg.items.first()

    def _agent_result(self, **overrides):
        verdict = {
            "matched": True,
            "mismatched_items": [],
            "blacklist_hit": False,
            "blacklist_names": [],
            "comment": "通过：填写规范，与登记信息一致",
            "sources": ["https://example.org/rule"],
        }
        verdict.update(overrides)
        return AgentResult(
            verdict=verdict, trace=[{"type": "model"}, {"type": "tool", "name": "web_search"}],
            steps=2, tool_calls=2, duration_ms=88, model="m",
        )

    def test_call_once_uses_agent_and_saves_trace(self):
        captured = {}

        def fake_run(**kwargs):
            captured.update(kwargs)
            return self._agent_result()

        with mock.patch.object(ai_mod.ai_agent, "run_agent", side_effect=fake_run):
            verdict = ai_mod.call_once(self.cfg, self.item, [self.sample])
        self.assertTrue(verdict["matched"])
        self.assertIn("通过：填写规范", verdict["comment"])
        self.assertEqual(verdict["sources"], ["https://example.org/rule"])
        self.assertIs(captured["verdict_schema"], ai_mod.PostcardVerdict)
        tool_names = [tool.name for tool in captured["tools"]]
        self.assertIn("web_search", tool_names)
        self.assertIn("fetch_page", tool_names)
        content = captured["user_content"]
        self.assertEqual(content[0]["type"], "text")
        self.assertIn("PostcardVerdict", content[0]["text"])
        self.assertGreaterEqual(len(content), 3)  # 文本 + 样例图 + 照片
        trace = AIReviewTrace.objects.get(kind="postcard", target_id=self.item.pk)
        self.assertEqual(trace.status, AIReviewTrace.STATUS_OK)
        self.assertEqual(trace.verdict["matched"], True)
        self.assertEqual(trace.tool_calls, 2)

    def test_call_once_converts_agent_error(self):
        with mock.patch.object(
            ai_mod.ai_agent, "run_agent", side_effect=AgentError("网络不可达", retryable=False),
        ):
            with self.assertRaises(ai_mod.AIReviewError):
                ai_mod.call_once(self.cfg, self.item, [self.sample])

    def test_review_registration_with_agent_verdict(self):
        with mock.patch.object(ai_mod.ai_agent, "run_agent", return_value=self._agent_result()):
            stats = ai_mod.review_registration(self.reg)
        self.assertEqual(stats, {"passed": 1, "failed": 0, "manual": 0})
        photo = PostcardPhoto.objects.first()
        self.assertEqual(photo.review_state, PostcardPhoto.REVIEW_AI_PASSED)

    def test_failure_trace_written_after_retries(self):
        with mock.patch.object(ai_mod, "call_once", side_effect=ai_mod.AIReviewError("down")), \
                mock.patch.object(ai_mod, "_sleep", lambda *_a: None):
            with self.assertRaises(ai_mod.AIRetryExhausted):
                ai_mod.review_item_with_retry(self.cfg, self.item, [self.sample])
        trace = AIReviewTrace.objects.get(kind="postcard", target_id=self.item.pk)
        self.assertEqual(trace.status, AIReviewTrace.STATUS_FAILED)

    def test_verdict_schema_requires_comment(self):
        from pydantic import ValidationError

        with self.assertRaises(ValidationError):
            ai_mod.PostcardVerdict(
                matched=True, mismatched_items=[], blacklist_hit=False,
                blacklist_names=[], comment="",
            )

    def test_normalize_verdict_validates_types(self):
        with self.assertRaises(ai_mod.AIReviewError):
            ai_mod._normalize_verdict({"matched": "yes", "blacklist_hit": False})
        out = ai_mod._normalize_verdict({
            "matched": True, "blacklist_hit": False, "comment": "通过",
            "mismatched_items": [], "blacklist_names": [],
            "sources": ["https://a.example", 123],
        })
        self.assertEqual(out["sources"], ["https://a.example", "123"])


class PostcardAIConfigSearchTests(TestCase):
    def setUp(self):
        self.event, _ = _config_event()
        self.client = APIClient()
        self.client.force_authenticate(user=_admin())

    def test_config_roundtrip_hides_search_key(self):
        resp = self.client.put("/events/postcard/admin/ai/config/", {
            "enabled": True,
            "base_url": "https://ai.example/v1",
            "model": "m",
            "search_provider": "serper",
            "search_api_key": "sk-search",
            "search_max_results": 3,
            "agent_max_steps": 8,
        }, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertNotIn("sk-search", resp.content.decode())
        data = self.client.get("/events/postcard/admin/ai/config/").json()
        self.assertEqual(data["search_provider"], "serper")
        self.assertTrue(data["search_api_key_set"])
        self.assertTrue(data["search_ready"])
        self.assertEqual(data["search_max_results"], 3)
        self.assertEqual(data["agent_max_steps"], 8)
        cfg = PostcardAIConfig.load()
        self.assertEqual(cfg.search_api_key, "sk-search")
        # 留空保持
        self.client.put("/events/postcard/admin/ai/config/", {"search_provider": "bocha"}, format="json")
        cfg.refresh_from_db()
        self.assertEqual(cfg.search_api_key, "sk-search")
        self.assertEqual(cfg.search_provider, "bocha")

    def test_invalid_search_provider_rejected(self):
        resp = self.client.put("/events/postcard/admin/ai/config/", {
            "search_provider": "not-a-provider",
        }, format="json")
        self.assertEqual(resp.status_code, 400)
