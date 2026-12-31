"""跑操点歌 · AI 重审所有歌曲测试。"""
from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from common.ai_agent import AgentError, AgentResult

from . import ai
from .models import SongAIConfig, SongAuditLog, SongSubmission, SongSeason
from .tests import SongFixture


class SongAIRereviewBase(SongFixture):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.cfg = SongAIConfig.objects.create(
            base_url="https://ai.example/v1", api_key="sk", model="m", enabled=True,
        )
        self._seq = 0

    def tearDown(self):
        cache.clear()
        super().tearDown()

    def _student(self, name):
        return self.make_student(name, self.grades[0], self.grades[0].classes.first())

    def _submission(self, *, status=SongSubmission.STATUS_APPROVED, title=None, artist="周杰伦"):
        self._seq += 1
        title = title or f"歌曲{self._seq}"
        student = self._student(f"学生{self._seq}")
        return self.make_submission(
            student, title=title, artist=artist, status=status,
            url_key=f"netease:{self._seq}",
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
            "reasons": ["重审通过理由"],
            "sources": [],
        }
        data.update(overrides)
        return data

    def _result(self, **overrides):
        return AgentResult(
            verdict=self._verdict(**overrides), trace=[], steps=1,
            tool_calls=1, duration_ms=50, model="m",
        )


class SongAIRereviewCoreTests(SongAIRereviewBase):
    def test_candidates_exclude_ai_and_manual_rejected(self):
        approved = self._submission(status=SongSubmission.STATUS_APPROVED)
        ai_rejected = self._submission(status=SongSubmission.STATUS_AI_REJECTED)
        rejected = self._submission(status=SongSubmission.STATUS_REJECTED)
        withdrawn = self._submission(status=SongSubmission.STATUS_WITHDRAWN)
        invalid = self._submission(status=SongSubmission.STATUS_INVALID)
        ids = ai.rereview_candidate_ids(self.season)
        self.assertIn(approved.pk, ids)
        self.assertIn(withdrawn.pk, ids)
        self.assertIn(invalid.pk, ids)
        self.assertNotIn(ai_rejected.pk, ids)
        self.assertNotIn(rejected.pk, ids)

    def test_skips_already_failed_without_ai_call(self):
        sub = self._submission(status=SongSubmission.STATUS_AI_REJECTED)
        with mock.patch.object(ai, "call_agent") as call:
            out = ai.rereview_submission(sub.pk, actor=self.teacher)
        self.assertTrue(out["skipped"])
        self.assertFalse(call.called)

    def test_overwrites_ai_opinion_but_keeps_status(self):
        sub = self._submission(status=SongSubmission.STATUS_APPROVED)
        old_time = timezone.now() - timedelta(days=1)
        SongSubmission.objects.filter(pk=sub.pk).update(
            ai_comment="旧意见", ai_verdict={"decision": "pass"},
            ai_confidence=0.2, ai_checked_at=old_time,
        )
        result = self._result(
            decision="reject", ip_blacklist_hit=True, ip_names=["进击的巨人"],
            reasons=["歌曲涉及禁播作品《进击的巨人》"],
        )
        with mock.patch.object(ai, "call_agent", return_value=result):
            out = ai.rereview_submission(sub.pk, actor=self.teacher)
        sub.refresh_from_db()
        self.assertTrue(out["ok"])
        self.assertTrue(out["rejected"])
        self.assertEqual(sub.status, SongSubmission.STATUS_APPROVED)
        self.assertEqual(sub.ai_verdict["decision"], "reject")
        self.assertIn("进击的巨人", sub.ai_comment)
        self.assertEqual(sub.ai_confidence, 0.9)
        self.assertGreater(sub.ai_checked_at, old_time)
        self.assertTrue(
            SongAuditLog.objects.filter(action="ai_rereview", target_id=sub.pk).exists()
        )

    def test_hard_rule_rejected_without_model_call(self):
        self.rule.banned_artists = ["坏歌手"]
        self.rule.save(update_fields=["banned_artists"])
        sub = self._submission(artist="坏歌手")
        with mock.patch.object(ai, "call_agent") as call:
            out = ai.rereview_submission(sub.pk, actor=self.teacher)
        self.assertFalse(call.called)
        sub.refresh_from_db()
        self.assertTrue(out["rejected"])
        self.assertEqual(out["source"], "hard_rule")
        self.assertTrue(sub.ai_verdict["hard_rule_hit"])
        self.assertIn("坏歌手", sub.ai_comment)
        self.assertEqual(sub.status, SongSubmission.STATUS_APPROVED)

    def test_ai_failure_keeps_previous_opinion(self):
        sub = self._submission()
        old_time = timezone.now() - timedelta(days=1)
        SongSubmission.objects.filter(pk=sub.pk).update(
            ai_comment="旧意见", ai_verdict={"decision": "pass"},
            ai_confidence=0.4, ai_checked_at=old_time,
        )
        with mock.patch.object(
            ai, "call_agent",
            side_effect=AgentError("sqlite: /media/internal/provider.json", retryable=False),
        ), mock.patch.object(ai, "_sleep", lambda *_a: None):
            out = ai.rereview_submission(sub.pk, actor=self.teacher)
        sub.refresh_from_db()
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "AI 重审暂不可用，请稍后重试。")
        self.assertEqual(sub.ai_comment, "旧意见")
        self.assertEqual(sub.ai_verdict, {"decision": "pass"})
        self.assertEqual(sub.ai_confidence, 0.4)
        self.assertEqual(sub.ai_checked_at, old_time)

    def test_status_change_to_failed_during_run_is_skipped(self):
        sub = self._submission(status=SongSubmission.STATUS_MANUAL_PENDING)
        result = self._result(decision="pass")
        # 模拟 AI 调用期间被人工/其他流程判为未通过
        def flip(*_args, **_kwargs):
            SongSubmission.objects.filter(pk=sub.pk).update(
                status=SongSubmission.STATUS_REJECTED,
            )
            return result

        with mock.patch.object(ai, "call_agent", side_effect=flip):
            out = ai.rereview_submission(sub.pk, actor=self.teacher)
        sub.refresh_from_db()
        self.assertTrue(out["skipped"])
        self.assertEqual(sub.status, SongSubmission.STATUS_REJECTED)
        self.assertEqual(sub.ai_comment, "")


class SongAIRereviewBatchTests(SongAIRereviewBase):
    def setUp(self):
        super().setUp()
        # 在主线程同步调用批任务，仅隔离后台线程退出时的连接清理。
        self.enterContext(mock.patch.object(ai.connection, "close"))

    def test_start_status_conflict_stop_and_batch(self):
        first = self._submission(status=SongSubmission.STATUS_APPROVED)
        second = self._submission(status=SongSubmission.STATUS_MANUAL_PENDING)
        self._submission(status=SongSubmission.STATUS_AI_REJECTED)
        with mock.patch.object(ai, "spawn_rereview") as spawn:
            data = ai.start_rereview(self.season, self.teacher)
        self.assertEqual(data["eligible_count"], 2)
        task = data["task"]
        self.assertEqual(task["status"], "running")
        self.assertEqual(task["total"], 2)
        self.assertEqual(task["done"], 0)
        spawn.assert_called_once()
        job_id = task["job_id"]
        ids = spawn.call_args[0][2]
        self.assertEqual(set(ids), {first.pk, second.pk})

        with self.assertRaises(ai.RereviewConflict):
            ai.start_rereview(self.season, self.teacher)

        with mock.patch.object(
            ai, "rereview_submission",
            side_effect=[
                {"ok": True, "rejected": False},
                {"ok": True, "rejected": True},
            ],
        ):
            ai.run_rereview_batch(job_id, self.season.pk, ids, self.teacher.pk)
        data = ai.rereview_status_payload(self.season)
        task = data["task"]
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["done"], 2)
        self.assertEqual(task["succeeded"], 2)
        self.assertEqual(task["rejected"], 1)
        self.assertEqual(task["failed"], 0)
        self.assertIsNotNone(task["finished_at"])
        self.assertTrue(
            SongAuditLog.objects.filter(
                action="ai_rereview_finish", season=self.season,
            ).exists()
        )
        # 完成后可再次发起
        with mock.patch.object(ai, "spawn_rereview"):
            again = ai.start_rereview(self.season, self.teacher)
        self.assertEqual(again["task"]["status"], "running")

    def test_stop_stops_batch_before_next_song(self):
        sub = self._submission()
        with mock.patch.object(ai, "spawn_rereview"):
            data = ai.start_rereview(self.season, self.teacher)
        job_id = data["task"]["job_id"]
        stopped = ai.stop_rereview(self.season, self.teacher)
        self.assertTrue(stopped["task"]["stopping"])
        with mock.patch.object(ai, "rereview_submission") as run:
            ai.run_rereview_batch(job_id, self.season.pk, [sub.pk], self.teacher.pk)
        self.assertFalse(run.called)
        task = ai.rereview_status_payload(self.season)["task"]
        self.assertEqual(task["status"], "stopped")
        self.assertEqual(task["done"], 0)

    def test_batch_counts_failures(self):
        sub = self._submission()
        with mock.patch.object(ai, "spawn_rereview"):
            data = ai.start_rereview(self.season, self.teacher)
        job_id = data["task"]["job_id"]
        with mock.patch.object(
            ai, "rereview_submission",
            return_value={"ok": False, "reason": "timeout"},
        ):
            ai.run_rereview_batch(job_id, self.season.pk, [sub.pk], self.teacher.pk)
        task = ai.rereview_status_payload(self.season)["task"]
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["failed"], 1)
        self.assertEqual(task["last_error"], "timeout")


class SongAIRereviewAPITests(SongAIRereviewBase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)
        self._submission(status=SongSubmission.STATUS_APPROVED)
        self._submission(status=SongSubmission.STATUS_REJECTED)

    def test_requires_ready_ai(self):
        SongAIConfig.objects.all().delete()
        resp = self.client.post(f"/events/song/admin/ai/rereview/?season={self.season.pk}")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("AI", resp.data["detail"])

    def test_requires_manager_permission(self):
        client = APIClient()
        client.force_authenticate(user=self.student_user)
        resp = client.get(f"/events/song/admin/ai/rereview/?season={self.season.pk}")
        self.assertEqual(resp.status_code, 403)
        resp2 = client.post(f"/events/song/admin/ai/rereview/?season={self.season.pk}")
        self.assertEqual(resp2.status_code, 403)

    def test_status_start_conflict_and_stop(self):
        resp = self.client.get(f"/events/song/admin/ai/rereview/?season={self.season.pk}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["eligible_count"], 1)
        self.assertIsNone(resp.data["task"])

        with mock.patch.object(ai, "spawn_rereview"):
            started = self.client.post(f"/events/song/admin/ai/rereview/?season={self.season.pk}")
        self.assertEqual(started.status_code, 200, started.content)
        self.assertEqual(started.data["task"]["status"], "running")
        self.assertEqual(started.data["task"]["total"], 1)

        conflict = self.client.post(f"/events/song/admin/ai/rereview/?season={self.season.pk}")
        self.assertEqual(conflict.status_code, 409)

        stopped = self.client.post(
            f"/events/song/admin/ai/rereview/stop/?season={self.season.pk}",
        )
        self.assertEqual(stopped.status_code, 200, stopped.content)
        self.assertTrue(stopped.data["task"]["stopping"])

        again = self.client.post(
            f"/events/song/admin/ai/rereview/stop/?season={self.season.pk}",
        )
        self.assertEqual(again.status_code, 200)

    def test_stop_without_task_is_400(self):
        resp = self.client.post(
            f"/events/song/admin/ai/rereview/stop/?season={self.season.pk}",
        )
        self.assertEqual(resp.status_code, 400)

    def test_archived_season_cannot_start(self):
        SongSeason.objects.filter(pk=self.season.pk).update(status=SongSeason.STATUS_ARCHIVED)
        with mock.patch.object(ai, "spawn_rereview"):
            resp = self.client.post(f"/events/song/admin/ai/rereview/?season={self.season.pk}")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("归档", resp.data["detail"])

    def test_no_candidates_is_400(self):
        SongSubmission.objects.filter(season=self.season).update(
            status=SongSubmission.STATUS_REJECTED,
        )
        with mock.patch.object(ai, "spawn_rereview"):
            resp = self.client.post(f"/events/song/admin/ai/rereview/?season={self.season.pk}")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("没有可重审", resp.data["detail"])
