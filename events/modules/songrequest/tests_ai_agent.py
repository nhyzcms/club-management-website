"""跑操点歌 · agent 审核流测试（工具调用判定 / 理由 / 轨迹 / 队列 / 配置）。"""
from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.utils import timezone
from rest_framework.test import APIClient

from common.ai_agent import AgentError, AgentResult
from common.models import AIReviewTrace

from . import ai
from .models import SongAIConfig, SongAuditLog, SongSubmission
from .tests import SongFixture


class SongAgentReviewTests(SongFixture):
    def setUp(self):
        super().setUp()
        self.cfg = SongAIConfig.objects.create(
            base_url="https://ai.example/v1", api_key="sk", model="m",
            enabled=True, prompt_prefix="前置提示词：按校规审核",
            search_provider="tavily", search_api_key="search-sk",
        )
        self.student = self.make_student(
            "小明", self.grades[0], self.grades[0].classes.first(),
        )

    def _verdict(self, **overrides):
        data = {
            "decision": "pass",
            "ip_blacklist_hit": False,
            "ip_names": [],
            "language": "华语",
            "morality_risk": "none",
            "run_suitability": "suitable",
            "confidence": 0.9,
            "reasons": ["已查证歌曲背景，无违规内容"],
            "sources": ["https://example.org/song"],
        }
        data.update(overrides)
        return data

    def test_pass_keeps_reason_and_saves_trace(self):
        sub = self.make_submission(self.student, status=SongSubmission.STATUS_AI_PENDING)
        result = AgentResult(
            verdict=self._verdict(), trace=[{"type": "model"}], steps=2,
            tool_calls=2, duration_ms=123, model="m",
        )
        with mock.patch.object(ai, "call_agent", return_value=result):
            out = ai.review_submission(sub.pk)
        sub.refresh_from_db()
        self.assertEqual(out["status"], "manual_pending")
        self.assertEqual(sub.status, SongSubmission.STATUS_MANUAL_PENDING)
        self.assertIn("已查证歌曲背景", sub.ai_comment)  # 通过也要给理由
        self.assertEqual(sub.ai_verdict["sources"], ["https://example.org/song"])
        trace = AIReviewTrace.objects.get(kind="songrequest", target_id=sub.pk)
        self.assertEqual(trace.status, AIReviewTrace.STATUS_OK)
        self.assertEqual(trace.verdict["decision"], "pass")
        self.assertEqual(trace.steps, 2)

    def test_reject_with_ip_hit(self):
        self.rule.banned_ip_keywords = ["进击的巨人"]
        self.rule.save(update_fields=["banned_ip_keywords"])
        sub = self.make_submission(self.student, status=SongSubmission.STATUS_AI_PENDING)
        result = AgentResult(
            verdict=self._verdict(
                decision="reject", ip_blacklist_hit=True, ip_names=["进击的巨人"],
                reasons=["歌曲涉及禁用作品《进击的巨人》"],
            ),
            trace=[], steps=2, tool_calls=2, duration_ms=100, model="m",
        )
        with mock.patch.object(ai, "call_agent", return_value=result):
            out = ai.review_submission(sub.pk)
        sub.refresh_from_db()
        self.assertEqual(out["status"], "ai_rejected")
        self.assertEqual(sub.status, SongSubmission.STATUS_AI_REJECTED)
        self.assertIn("进击的巨人", sub.ai_comment)

    def test_failure_falls_back_to_manual_and_records_failed_trace(self):
        sub = self.make_submission(self.student, status=SongSubmission.STATUS_AI_PENDING)
        internal_error = "sqlite: /media/internal/provider.json"
        with mock.patch.object(ai, "call_agent", side_effect=AgentError(internal_error, retryable=False)), \
                mock.patch.object(ai, "_sleep", lambda *_a: None):
            out = ai.review_submission(sub.pk)
        sub.refresh_from_db()
        self.assertFalse(out["ok"])
        self.assertEqual(sub.status, SongSubmission.STATUS_MANUAL_PENDING)
        self.assertEqual(sub.ai_comment, ai.REVIEW_UNAVAILABLE)
        trace = AIReviewTrace.objects.get(kind="songrequest", target_id=sub.pk)
        self.assertEqual(trace.status, AIReviewTrace.STATUS_FAILED)
        self.assertEqual(trace.error, internal_error)

    def test_retry_then_manual(self):
        sub = self.make_submission(self.student, status=SongSubmission.STATUS_AI_PENDING)
        with mock.patch.object(ai, "call_agent", side_effect=AgentError("超时", retryable=True)) as call, \
                mock.patch.object(ai, "_sleep", lambda *_a: None):
            ai.review_submission(sub.pk)
        self.assertEqual(call.call_count, ai.RETRY_ATTEMPTS)
        sub.refresh_from_db()
        self.assertEqual(sub.status, SongSubmission.STATUS_MANUAL_PENDING)

    def test_superseded_queue_item_does_not_call_agent(self):
        sub = self.make_submission(self.student, status=SongSubmission.STATUS_AI_PENDING)
        queued_at = timezone.now()
        SongSubmission.objects.filter(pk=sub.pk).update(ai_queued_at=queued_at)
        with mock.patch.object(ai, "call_agent") as call_agent:
            ai._worker((sub.pk, queued_at - timedelta(minutes=11)))
        call_agent.assert_not_called()
        sub.refresh_from_db()
        self.assertEqual(sub.status, SongSubmission.STATUS_AI_PENDING)

    def test_late_worker_cannot_write_to_new_attempt(self):
        for outcome in (
            AgentResult(verdict=self._verdict(), trace=[]),
            AgentError("旧请求失败", retryable=False),
            RuntimeError("旧任务异常"),
        ):
            with self.subTest(outcome=type(outcome).__name__):
                sub = self.make_submission(self.student, status=SongSubmission.STATUS_AI_PENDING)
                queued_at = timezone.now() - timedelta(minutes=11)
                new_queued_at = timezone.now()
                rows = SongSubmission.objects.filter(pk=sub.pk)
                rows.update(ai_queued_at=queued_at)

                def start_next_attempt(*args):
                    self.assertEqual(ai.sweep_stuck(self.season), [sub.pk])
                    rows.update(
                        status=SongSubmission.STATUS_AI_PENDING,
                        ai_queued_at=new_queued_at,
                        ai_comment="",
                        ai_checked_at=None,
                    )
                    if isinstance(outcome, Exception):
                        raise outcome
                    return outcome

                with mock.patch.object(ai, "call_agent", side_effect=start_next_attempt) as call_agent:
                    ai._worker((sub.pk, queued_at))
                call_agent.assert_called_once()
                sub.refresh_from_db()
                self.assertEqual(sub.status, SongSubmission.STATUS_AI_PENDING)
                self.assertEqual(sub.ai_queued_at, new_queued_at)
                self.assertEqual(sub.ai_comment, "")
                self.assertEqual(sub.ai_verdict, {})
                self.assertIsNone(sub.ai_checked_at)
                self.assertEqual(
                    list(SongAuditLog.objects.filter(
                        target_type="submission", target_id=sub.pk,
                    ).values_list("action", flat=True)),
                    ["ai_fallback"],
                )

    def test_call_agent_wires_tools_and_prompt(self):
        sub = self.make_submission(self.student, status=SongSubmission.STATUS_AI_PENDING)
        captured = {}

        def fake_run(**kwargs):
            captured.update(kwargs)
            return AgentResult(verdict=self._verdict(), trace=[])

        with mock.patch.object(ai.ai_agent, "run_agent", side_effect=fake_run):
            result = ai.call_agent(self.cfg, self.rule, sub)
        self.assertEqual(result.verdict["decision"], "pass")
        tool_names = [tool.name for tool in captured["tools"]]
        self.assertIn("web_search", tool_names)
        self.assertIn("fetch_page", tool_names)
        self.assertIs(captured["verdict_schema"], ai.SongVerdict)
        self.assertEqual(captured["max_steps"], 6)
        self.assertIn("按校规审核", self.cfg.prompt_prefix)
        self.assertIn("SongVerdict", captured["system_prompt"])
        self.assertNotIn("未配置联网搜索", captured["system_prompt"])
        self.assertIn("【投稿】", captured["user_content"])
        self.assertEqual(captured["trace"], [])  # 共享 trace 列表已含工具轨迹（无工具调用时为空）

    def test_call_agent_without_search_marks_no_search(self):
        self.cfg.search_provider = ""
        sub = self.make_submission(self.student, status=SongSubmission.STATUS_AI_PENDING)
        captured = {}

        def fake_run(**kwargs):
            captured.update(kwargs)
            return AgentResult(verdict=self._verdict(), trace=[])

        with mock.patch.object(ai.ai_agent, "run_agent", side_effect=fake_run):
            ai.call_agent(self.cfg, self.rule, sub)
        tool_names = [tool.name for tool in captured["tools"]]
        self.assertNotIn("web_search", tool_names)
        self.assertIn("fetch_page", tool_names)
        self.assertIn("未配置联网搜索服务", captured["system_prompt"])

    def test_verdict_schema_requires_reasons(self):
        from pydantic import ValidationError

        with self.assertRaises(ValidationError):
            ai.SongVerdict(
                decision="pass", ip_blacklist_hit=False, language="华语",
                morality_risk="none", run_suitability="suitable",
                confidence=0.9, reasons=[],
            )


class SongAIConfigSearchTests(SongFixture):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)

    def test_config_roundtrip_hides_search_key(self):
        resp = self.client.put("/events/song/admin/ai/", {
            "enabled": True,
            "base_url": "https://ai.example/v1",
            "model": "m",
            "api_key": "sk",
            "search_provider": "bocha",
            "search_api_key": "bk-secret",
            "search_max_results": 4,
            "agent_max_steps": 7,
        }, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertNotIn("bk-secret", resp.content.decode())
        self.assertTrue(resp.data["search_api_key_set"])
        self.assertTrue(resp.data["search_ready"])
        self.assertEqual(resp.data["search_provider"], "bocha")
        self.assertEqual(resp.data["search_max_results"], 4)
        self.assertEqual(resp.data["agent_max_steps"], 7)
        cfg = SongAIConfig.load()
        self.assertEqual(cfg.search_api_key, "bk-secret")
        # 留空保持不变
        resp2 = self.client.put("/events/song/admin/ai/", {"search_provider": "tavily"}, format="json")
        self.assertEqual(resp2.status_code, 200, resp2.content)
        cfg.refresh_from_db()
        self.assertEqual(cfg.search_api_key, "bk-secret")
        self.assertEqual(cfg.search_provider, "tavily")

    def test_deepseek_provider_roundtrip(self):
        resp = self.client.put("/events/song/admin/ai/", {
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-flash",
            "search_provider": "deepseek",
            "search_api_key": "dk-secret",
        }, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["search_provider"], "deepseek")
        self.assertEqual(resp.data["search_provider_label"], "DeepSeek（联网搜索）")
        self.assertTrue(resp.data["search_ready"])
        self.assertNotIn("dk-secret", resp.content.decode())
        cfg = SongAIConfig.load()
        self.assertEqual(cfg.search_provider, "deepseek")
        self.assertEqual(cfg.search_api_key, "dk-secret")

    def test_invalid_search_provider_rejected(self):
        resp = self.client.put("/events/song/admin/ai/", {
            "base_url": "https://ai.example/v1", "model": "m",
            "search_provider": "bing",
        }, format="json")
        self.assertEqual(resp.status_code, 400)

    def test_searxng_requires_base_url_for_ready(self):
        SongAIConfig.objects.create(
            base_url="https://ai.example/v1", model="m", enabled=True,
            search_provider="searxng", search_base_url="",
        )
        resp = self.client.get("/events/song/admin/ai/")
        self.assertFalse(resp.data["search_ready"])
        SongAIConfig.objects.update(search_base_url="https://searx.example")
        resp2 = self.client.get("/events/song/admin/ai/")
        self.assertTrue(resp2.data["search_ready"])

    def test_snapshot_and_restore_search_fields(self):
        from . import snapshots
        SongAIConfig.objects.create(
            base_url="https://ai.example/v1", model="m", enabled=True,
            search_provider="tavily", search_api_key="sk-old", search_base_url="",
            search_max_results=3, agent_max_steps=5,
        )
        snapshot = snapshots.snapshot_ai(self.teacher)
        self.assertTrue(snapshot.payload["search_api_key_set"])
        self.assertNotIn("sk-old", str(snapshot.payload))
        SongAIConfig.objects.update(
            search_provider="serper", search_max_results=8, agent_max_steps=9,
        )
        snapshots.restore_ai(snapshot, self.teacher)
        cfg = SongAIConfig.load()
        self.assertEqual(cfg.search_provider, "tavily")
        self.assertEqual(cfg.search_max_results, 3)
        self.assertEqual(cfg.agent_max_steps, 5)
        self.assertEqual(cfg.search_api_key, "sk-old")  # 快照不存明文，撤销不动 Key
