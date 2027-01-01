import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from scripts import smoke, test_env_acceptance as acceptance


class TestDeploymentAcceptance(unittest.TestCase):
    def setUp(self):
        self.env = {
            "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_REF": "refs/heads/develop",
            "APPLY_OUTCOME": "success", "BROWSER_SETUP": "success",
            "EXPECTED_REVISION": "a" * 40, "EXPECTED_VERSION": "1.2.3-dev.4.g1234567",
            "EXPECTED_BUILD_TIME": "2027-01-01T00:00:00Z", "EXPECTED_DIGEST": "sha256:" + "a" * 64,
            "TEST_BASIC_AUTH_USER": "synthetic", "TEST_BASIC_AUTH_PASSWORD": "private-value",
        }
        self.http = self.enterContext(patch.object(smoke, "check_http"))
        self.browser = self.enterContext(patch.object(smoke, "check_browser"))

    def test_stage_only_failed_apply_untrusted_or_missing_credentials(self):
        for changes in ({"APPLY_OUTCOME": "skipped"}, {"APPLY_OUTCOME": "failure"},
                        {"GITHUB_REF": "refs/heads/feature/x"}, {"TEST_BASIC_AUTH_PASSWORD": ""}):
            report = acceptance.observe(self.env | changes)
            self.assertEqual(report["status"], "BLOCKED")
        self.http.assert_not_called()
        self.browser.assert_not_called()

    def test_missing_identity(self):
        for key in ("EXPECTED_DIGEST", "EXPECTED_REVISION", "EXPECTED_BUILD_TIME", "EXPECTED_VERSION"):
            self.assertEqual(acceptance.observe(self.env | {key: ""})["status"], "ERROR")
        self.http.assert_not_called()

    def test_matches_applied_image(self):
        report = acceptance.observe(self.env)
        self.assertEqual(report["status"], "PASSED")
        self.http.assert_called_once_with(acceptance.ORIGIN, "synthetic:private-value",
                                          ("a" * 40, self.env["EXPECTED_VERSION"], self.env["EXPECTED_BUILD_TIME"]))
        self.browser.assert_called_once_with(acceptance.ORIGIN, "chromium", "synthetic:private-value")
        self.assertNotIn("private-value", json.dumps(report))

    def test_wrong_version_blocks_browser(self):
        self.http.side_effect = smoke.Failed("版本不符")
        report = acceptance.observe(self.env)
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual(report["results"][1]["status"], "BLOCKED")
        self.browser.assert_not_called()

    def test_setup_failed_still_checks_http(self):
        report = acceptance.observe(self.env | {"BROWSER_SETUP": "failure"})
        self.assertEqual(report["status"], "ERROR")
        self.http.assert_called_once()
        self.browser.assert_not_called()

    def test_timeout_reports_without_credentials(self):
        self.browser.side_effect = TimeoutError("private-value")
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary"
            with patch.dict("os.environ", self.env | {"RUNNER_TEMP": tmp, "GITHUB_STEP_SUMMARY": str(summary)}):
                self.assertEqual(acceptance.main(), 1)
            directory = Path(tmp) / "test-acceptance"
            self.assertEqual({p.name for p in directory.iterdir()}, {"report.md", "report.json"})
            for path in [summary, *directory.iterdir()]:
                content = path.read_text(encoding="utf-8")
                self.assertNotIn("private-value", content)
                self.assertIn("FAILED", content)

    def test_trusted_job_contract(self):
        path = smoke.ROOT / ".github/workflows/test-env.yml"
        jobs = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]
        deploy = jobs["sync-build-deploy"]
        job = jobs["observe-test"]
        self.assertEqual(job["permissions"], {"contents": "read"})
        self.assertEqual(job["environment"], "test-smoke")
        self.assertIn("refs/heads/develop", job["if"])
        self.assertIn("outputs.apply == 'success'", job["if"])
        self.assertEqual(job["continue-on-error"], "true")
        self.assertEqual(deploy["outputs"]["revision"], "${{ steps.merge.outputs.full_sha }}")
        self.assertEqual(deploy["outputs"]["apply"], "${{ steps.apply.outcome }}")
        self.assertNotIn("TEST_SSH", str(job))
        self.assertNotIn("TEST_BASIC", str(deploy))
        for step in job["steps"]:
            if step.get("id") != "observe":
                self.assertNotIn("TEST_BASIC", str(step))
