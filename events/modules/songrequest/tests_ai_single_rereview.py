"""单曲重审的权限、互斥及写回保护。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import mock

from django.core.cache import cache
from django.db import connections
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from common.ai_agent import AgentError

from . import ai, rereview_jobs as jobs
from .models import SongAuditLog, SongSeason, SongSubmission
from .tests import _perm
from .tests_ai_rereview import SongAIRereviewBase


class SingleRereviewTests(SongAIRereviewBase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)
        self.sub = self._submission(status=SongSubmission.STATUS_MANUAL_PENDING)
        self.sub.ai_comment = "旧意见"
        self.sub.appeal_requested = True
        self.sub.save()
        self.url = self._url(self.sub)
        pool = mock.patch.object(jobs._pool, "submit", return_value=True)
        self.submit = pool.start()
        self.addCleanup(pool.stop)

    def _url(self, sub):
        return f"/events/song/admin/submissions/{sub.pk}/ai-rereview/"

    def _start(self):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 202, response.content)
        return self.submit.call_args.args[0]

    def _status(self, job):
        return self.client.get(self.url, {"job_id": job["job_id"]}).data

    def test_reviewer_can_rereview_appeal_without_changing_status(self):
        self.broadcaster.user_permissions.add(_perm("review_songrequest"))
        self.client.force_authenticate(user=self.broadcaster)
        job = self._start()
        queue = self.client.get("/events/song/admin/review/").data
        self.assertEqual(queue["results"][0]["ai_rereview"], self._status(job))
        self.assertNotIn("version", self._status(job))
        with mock.patch.object(ai, "call_agent", return_value=self._result(decision="reject")):
            jobs._run(job)
        result = self._status(job)
        self.assertEqual(result["status"], "succeeded")
        self.assertTrue(result["result"]["ai_checked_at"])
        self.assertEqual(result["result"]["ai_confidence"], 0.9)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, "manual_pending")
        self.assertTrue(self.sub.appeal_requested)
        self.assertEqual(self.sub.ai_verdict["decision"], "reject")
        log = SongAuditLog.objects.get(action="ai_rereview")
        self.assertEqual(log.actor, self.broadcaster)
        self.assertEqual(log.detail["previous_comment"], "旧意见")
        self.assertEqual(self.client.post(self.url).status_code, 429)
        self.assertFalse(jobs.active_jobs())

    def test_student_and_wrong_task_denied(self):
        job = self._start()
        other = self._submission()
        self.assertEqual(self.client.get(self._url(other), {"job_id": job["job_id"]}).status_code, 404)
        self.client.force_authenticate(user=self.student_user)
        self.assertEqual(self.client.post(self.url).status_code, 403)
        self.assertEqual(self.client.get(self.url, {"job_id": job["job_id"]}).status_code, 403)

    def test_requires_pending_ready_and_writable(self):
        self.assertEqual(self.client.post(self._url(self._submission())).status_code, 409)
        self.cfg.enabled = False
        self.cfg.save()
        self.assertEqual(self.client.post(self.url).status_code, 400)
        self.season.status = SongSeason.STATUS_ARCHIVED
        self.season.save()
        self.assertIn("归档", self.client.post(self.url).data["detail"])
        self.submit.assert_not_called()

    def test_failed_call_keeps_old_opinion_and_sanitizes_error(self):
        job = self._start()
        with mock.patch.object(ai, "call_agent", side_effect=AgentError("private-path", retryable=False)):
            jobs._run(job)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.ai_comment, "旧意见")
        self.assertEqual(self._status(job)["status"], "failed")
        self.assertNotIn("private-path", str(self._status(job)))
        self.assertTrue(SongAuditLog.objects.filter(action="ai_rereview_single", detail__status="failed").exists())

    def test_batch_duplicate_and_capacity(self):
        with mock.patch.object(ai, "spawn_rereview"):
            batch = ai.start_rereview(self.season, self.teacher)
        self.assertEqual(self.client.post(self.url).status_code, 409)
        ai._release_rereview(batch["task"]["job_id"])
        self._start()
        self.assertEqual(self.client.post(self.url).status_code, 409)
        with self.assertRaises(ai.RereviewConflict):
            ai.start_rereview(self.season, self.teacher)
        for expected in (202, 202, 409):
            sub = self._submission(status="manual_pending")
            self.assertEqual(self.client.post(self._url(sub)).status_code, expected)

    def test_late_verdict_cannot_overwrite_changed_submission(self):
        for change in ("approved", "rejected", "withdrawn", "ai_pending", "version", "archived"):
            with self.subTest(change=change):
                cache.clear()
                SongSubmission.objects.filter(pk=self.sub.pk).update(status="manual_pending")
                job = self._start()

                def change_during_call(*args):
                    rows = SongSubmission.objects.filter(pk=self.sub.pk)
                    if change == "version":
                        rows.update(updated_at=timezone.now())
                    elif change == "archived":
                        SongSeason.objects.filter(pk=self.season.pk).update(status=SongSeason.STATUS_ARCHIVED)
                    else:
                        rows.update(status=change)
                    return self._result()

                with mock.patch.object(ai, "call_agent", side_effect=change_during_call):
                    jobs._run(job)
                self.sub.refresh_from_db()
                self.assertEqual(self.sub.ai_comment, "旧意见")
                self.assertEqual(self._status(job)["status"], "skipped")

    def test_lost_lease_cannot_write_or_release_new_job(self):
        old = self._start()

        def replace(*args):
            cache.clear()
            self._start()
            return self._result()

        with mock.patch.object(ai, "call_agent", side_effect=replace):
            jobs._run(old)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.ai_comment, "旧意见")
        self.assertTrue(jobs.owns(self.submit.call_args.args[0]))

    def test_per_reviewer_rate_limit(self):
        cache.set(jobs._PREFIX + f"user:{self.teacher.pk}", [timezone.now().timestamp()] * 10, 60)
        self.assertEqual(self.client.post(self.url).status_code, 429)
        self.submit.assert_not_called()

    def test_interruption_and_full_pool(self):
        self.submit.return_value = False
        self.assertEqual(self.client.post(self.url).status_code, 409)
        self.assertFalse(jobs.active_jobs())
        cache.clear()
        self.submit.return_value = True
        job = self._start()
        cache.delete(jobs._ACTIVE)
        self.assertEqual(self._status(job)["status"], "failed")


class ConcurrentRereviewTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_two_connections_only_admit_one_job(self):
        fixture = SongAIRereviewBase()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        sub = fixture._submission(status=SongSubmission.STATUS_MANUAL_PENDING)
        barrier = Barrier(2, timeout=10)

        def start():
            try:
                barrier.wait()
                jobs.start(sub, fixture.teacher)
                return "started"
            except jobs.Conflict:
                return "conflict"
            finally:
                connections.close_all()

        with mock.patch.object(jobs._pool, "submit", return_value=True) as submit:
            with ThreadPoolExecutor(max_workers=2) as pool:
                attempts = [pool.submit(start) for _ in range(2)]
                self.assertCountEqual([a.result(timeout=20) for a in attempts], ["started", "conflict"])
            submit.assert_called_once()
