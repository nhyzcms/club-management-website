import os
from threading import Event
from unittest.mock import patch

from django.test import TransactionTestCase, override_settings

from common import readiness


@override_settings(SECRET_KEY="test-probe-only", REDIS_URL="")
class ReadinessTests(TransactionTestCase):
    def ready(self):
        return self.client.get("/readyz/", HTTP_X_READY_PROBE=readiness.signer().sign("/readyz/"))

    @patch("common.readiness.probe")
    def test_internal_only(self, probe):
        with patch("time.time", return_value=1):
            stale = readiness.signer().sign("/readyz/")
        for token in ("", "invalid", stale, readiness.signer().sign("/healthz/")):
            self.assertEqual(self.client.get("/readyz/", HTTP_X_READY_PROBE=token,
                                             HTTP_X_FORWARDED_FOR="127.0.0.1").status_code, 404)
        with self.settings(SECRET_KEY="django-insecure-dev"):
            self.assertEqual(self.ready().status_code, 404)
        self.assertEqual(self.client.post("/readyz/").status_code, 404)
        self.assertEqual(self.client.get("/healthz/").status_code, 200)
        probe.assert_not_called()

    @patch.dict(os.environ, TEST_BASIC_AUTH_USER="a", TEST_BASIC_AUTH_PASSWORD="b")
    def test_basic_gate_and_signature_both_required(self):
        self.assertEqual(self.ready().status_code, 401)
        auth = {"HTTP_AUTHORIZATION": "Basic YTpi"}
        self.assertEqual(self.client.get("/readyz/", **auth).status_code, 404)
        self.assertEqual(self.client.get("/readyz/", **auth,
                                         HTTP_X_READY_PROBE=readiness.signer().sign("/readyz/")).status_code, 200)

    @patch("common.readiness.Redis.from_url")
    def test_database_without_redis(self, redis):
        response = self.ready()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})
        self.assertEqual(response["Cache-Control"], "no-store")
        redis.assert_not_called()

    def test_failure_and_recovery(self):
        with patch("common.readiness.database_ready", side_effect=OSError("private")), self.assertLogs(
            "common.readiness", level="WARNING"
        ) as logs:
            response = self.ready()
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json(), {"status": "unavailable"})
            self.assertNotIn("private", str(logs.output))
        self.assertEqual(self.ready().status_code, 200)

    @override_settings(REDIS_URL="redis://example.invalid")
    @patch("common.readiness.Redis.from_url")
    def test_redis_required_when_configured(self, redis):
        ping = redis.return_value.__enter__.return_value.ping
        ping.side_effect = [TimeoutError(), True]
        self.assertEqual(self.ready().status_code, 503)
        self.assertEqual(self.ready().status_code, 200)

    def test_timeout_bounded_and_no_pileup(self):
        gate = Event()
        with patch.object(readiness, "DEADLINE", 0.05), patch.object(
            readiness, "database_ready", side_effect=lambda: gate.wait(3)
        ) as db:
            try:
                self.assertEqual(self.ready().status_code, 503)
                self.assertEqual(self.ready().status_code, 503)
                db.assert_called_once()
            finally:
                gate.set()
                self.assertTrue(readiness._slot.acquire(timeout=2))
                readiness._slot.release()
