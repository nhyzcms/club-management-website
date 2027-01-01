"""Regression tests for CI exit status, reports and production gates."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from scripts import ci_results, require_main_ci as gate


def workflow(name):
    path = Path(__file__).resolve().parents[2] / ".github/workflows" / (name + ".yml")
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]


class ResultTests(unittest.TestCase):
    def test_django_requires_real_execution(self):
        self.assertEqual(ci_results.django("Found 3 tests.\nRan 3 tests in 1s\nOK (skipped=1)\n"), 3)
        for log in ("", "Ran 0 tests in 0s\nOK", "Ran 1 test in 1s\nOK (skipped=1)",
                    "Ran 2 tests in 1s\nFAILED (errors=1)", "Found 2 test(s).\nRan 1 test in 1s\nOK"):
            with self.subTest(log=log), self.assertRaises(ValueError):
                ci_results.django(log)

    def test_incomplete_or_wrong_browser_reports(self):
        test = dict(projectName="webkit", status="expected", expectedStatus="passed",
                    results=[{"status": "passed"}])
        setup = dict(test, projectName="setup")
        specs = [{"title": name, "id": name, "tests": [item]}
                 for name, item in (("login", setup), ("a", test), ("b", test))]
        plan = {"errors": [], "suites": [{"specs": specs}]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "plan.json").write_text(json.dumps(plan))
            with self.assertRaises(FileNotFoundError):
                ci_results.verify("webkit", root)
            output = root / "results.json"
            output.write_text("{")
            with self.assertRaises(ValueError):
                ci_results.verify("webkit", root)
            output.write_text(json.dumps(plan))
            self.assertEqual(ci_results.verify("webkit", root), 2)
            for invalid in ([], specs[:1], specs[:2], specs + specs[1:]):
                output.write_text(json.dumps({"errors": [], "suites": [{"specs": invalid}]}))
                with self.assertRaises(ValueError):
                    ci_results.verify("webkit", root)
            for change in (dict(status="flaky"), dict(projectName="chromium"), dict(results=[]),
                           dict(status="skipped"), dict(results=[dict(status="failed")])):
                invalid = deepcopy(plan)
                invalid["suites"][0]["specs"][1]["tests"][0].update(change)
                output.write_text(json.dumps(invalid))
                with self.subTest(change=change), self.assertRaises(ValueError):
                    ci_results.verify("webkit", root)


class MainGateTests(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.run_info = dict(id=42, head_branch="main", event="push", head_sha=self.sha,
                             status="completed", conclusion="success")
        self.jobs = [dict(name=name, conclusion="success",
                          steps=[dict(name=step, conclusion="success")])
                     for name, step in gate.REQUIRED.items()]

    def verify(self, *runs):
        with patch.object(gate, "api", side_effect=[{"workflow_runs": runs}, {"jobs": self.jobs}]):
            return gate.wait(self.sha, timeout=0)

    def test_only_complete_main_ci(self):
        self.assertEqual(self.verify(self.run_info), 42)
        self.assertEqual(self.verify(dict(self.run_info, event="workflow_dispatch")), 42)
        for change in (dict(head_branch="develop"), dict(head_sha="b" * 40), dict(event="pull_request"),
                       dict(status="in_progress")):
            with self.subTest(change=change), self.assertRaises(TimeoutError):
                self.verify(dict(self.run_info, **change))
        with self.assertRaises(TimeoutError):
            self.verify()
        with self.assertRaises(ValueError):
            gate.verified_run("short")

    def test_newer_failure_beats_older_green(self):
        for conclusion in ("failure", "cancelled", "skipped", "timed_out"):
            with self.subTest(conclusion=conclusion), self.assertRaises(ValueError):
                self.verify(self.run_info, dict(self.run_info, id=43, conclusion=conclusion))

    def test_no_missing_skipped_or_failed_checks(self):
        for job in self.jobs:
            for obj in (job, job["steps"][0]):
                for outcome in ("failure", "skipped", "cancelled"):
                    with patch.dict(obj, conclusion=outcome), self.assertRaises(ValueError):
                        self.verify(self.run_info)
            with patch.dict(job, steps=[]), self.assertRaises(ValueError):
                self.verify(self.run_info)
        self.jobs.pop()
        with self.assertRaises(ValueError):
            self.verify(self.run_info)

    def test_workflows_cannot_publish_ahead_of_checks(self):
        ci = workflow("ci")
        for job, step in gate.REQUIRED.items():
            self.assertEqual(ci[job]["name"], job)
            self.assertIn(step, [s.get("name") for s in ci[job]["steps"]])
            self.assertNotIn("continue-on-error", ci[job])
            for item in ci[job]["steps"]:
                self.assertNotIn("continue-on-error", item)
        self.assertEqual(ci["e2e"]["if"], "github.base_ref == 'main' || github.ref == 'refs/heads/main'")
        self.assertNotIn("gh release", str(ci))
        for workflow_name, job, protected in (
            ("image", "image", "Push image"),
            ("deploy", "deploy", "Run remote command"),
            ("release", "tag", "Create tag and release"),
        ):
            steps = workflow(workflow_name)[job]["steps"]
            check = next(s for s in steps if "require_main_ci.py" in s.get("run", ""))
            publish = next(s for s in steps if s.get("name") == protected)
            self.assertLess(steps.index(check), steps.index(publish))
            self.assertNotIn("continue-on-error", check)
            if job == "image":
                self.assertEqual(check["if"], publish["if"])
            if job == "deploy":
                self.assertEqual(check["env"]["TARGET_SHA"], "${{ steps.target.outputs.sha }}")
        tag = workflow("release")["tag"]
        self.assertEqual([s["id"] for s in tag["steps"] if "continue-on-error" in s], ["milestones"])
