from contextlib import nullcontext
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from scripts import dynamic_test as runner, smoke


class SmokeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(runner.subprocess, "check_output", return_value="abc"))
        self.version = {"version": "v1", "commit": "a" * 40, "environment": "test", "built_at": "now"}
        self.responses = {
            "/healthz/": ("application/json", b'{"status":"ok"}'),
            "/version/": ("application/json", json.dumps(self.version).encode()),
            "/site-policy/": ("application/json", b'{"registration_enabled":false,"comments_enabled":true}'),
            "/": ("text/html", b'<div id="root"></div><script src="/static/main.js"></script>'),
            "/static/main.js": ("text/javascript", b'console.log(1)'),
        }
        self.fetch = self.enterContext(patch.object(smoke, "fetch", side_effect=lambda _, path, auth: self.responses[path]))

    def http(self, sha="a" * 40):
        return smoke.check(lambda: smoke.check_http("https://example.invalid", expected=(sha, "v1", "now")))

    def test_version_bound(self):
        self.assertEqual(self.http()["status"], "PASSED")
        self.assertEqual(self.http("b" * 40)["status"], "FAILED")
        self.responses["/version/"] = ("application/json", json.dumps(dict(self.version, built_at="old")).encode())
        self.assertEqual(self.http()["status"], "FAILED")

    def test_missing_asset_or_html_fallback(self):
        for body in (b"", b" <html>SPA</html>"):
            self.responses["/static/main.js"] = ("application/javascript", body)
            self.assertEqual(self.http()["status"], "FAILED")

    def test_external_entry_never_fetched(self):
        self.responses["/"] = ("text/html", b'<div id="root"></div><script src="//other/x.js"></script>')
        self.assertEqual(self.http()["status"], "FAILED")
        self.assertEqual(self.fetch.call_count, 4)

    def test_maintenance_and_no_leak(self):
        self.fetch.side_effect = HTTPError("private", 503, "private", {}, io.BytesIO())
        result = self.http()
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("维护", result["reason"])
        self.assertNotIn("private", str(result))

    def test_browser_timeout(self):
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("private", 1)):
            result = smoke.check(lambda: smoke.check_browser("https://example.invalid", "chromium"))
        self.assertEqual(result["status"], "FAILED")
        self.assertNotIn("private", str(result))

    def test_browser_blocked_if_http_failed(self):
        args = runner.options(["--suite", "smoke"])
        report = runner.initial_report(args, "smoke")
        with tempfile.TemporaryDirectory() as tmp, patch.object(runner, "execute", return_value={"status": "PASSED"}), \
                patch.object(smoke, "isolated", return_value=nullcontext("local")), \
                patch.object(smoke, "check_http", side_effect=smoke.Failed("版本不符")), \
                patch.object(smoke, "check_browser") as browser:
            self.assertEqual(runner.run(args, Path(tmp), report), 1)
            browser.assert_not_called()
            states = {r["name"]: r["status"] for r in report["results"]}
            self.assertEqual(states["http"], "FAILED")
            self.assertEqual(states["chromium"], "BLOCKED")
            self.assertEqual(states["firefox"], "SKIPPED")

    def test_build_error_preserved(self):
        args = runner.options(["--suite", "smoke", "--browser", "all"])
        report = runner.initial_report(args, "smoke")
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            runner, "execute", return_value={"status": "ERROR", "reason": "构建失败"}
        ):
            self.assertEqual(runner.run(args, Path(tmp), report), 1)
            self.assertEqual(report["status"], "ERROR")
