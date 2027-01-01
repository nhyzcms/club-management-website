"""用临时文件模拟 Actions 的环境文件协议，不依赖线上 runner。"""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from scripts import dynamic_workflow as workflow


class DynamicWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.summary = self.root / "summary"
        self.output = self.root / "output"
        self.enterContext(patch.dict(os.environ, {
            "RUNNER_TEMP": str(self.root), "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_OUTPUT": str(self.output), "GITHUB_STEP_SUMMARY": str(self.summary),
            "GITHUB_SHA": "abc", "TEST_SUITE": "quick", "TEST_BROWSER": "auto",
            "TEST_DATABASE": "sqlite", "TEST_MODULE": "", "TEST_ISSUE": "728", "RUN_STATUS": "success",
        }))
        self.enterContext(patch.object(workflow.runner.subprocess, "check_output", return_value="abc"))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))

    def report(self):
        return json.loads((self.root / "dynamic-report" / "report.json").read_text(encoding="utf-8"))

    def test_dispatch_contract(self):
        path = workflow.runner.ROOT / ".github/workflows/dynamic-test.yml"
        config = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        self.assertEqual(list(config["on"]), ["workflow_dispatch"])
        self.assertEqual(config["permissions"], {"contents": "read"})
        inputs = config["on"]["workflow_dispatch"]["inputs"]
        self.assertEqual(set(inputs), {"suite", "browser", "module", "issue", "database"})
        self.assertEqual(inputs["browser"]["options"], ["auto", *workflow.runner.BROWSERS, "all"])
        for suite in inputs["suite"]["options"]:
            workflow.runner.options(["--suite", suite])
        steps = config["jobs"]["regression"]["steps"]
        for step in steps:
            if "uses" in step:
                self.assertRegex(step["uses"], r"@[a-f0-9]{40}$")
            self.assertNotIn("${{ inputs.", step.get("run", ""))
        self.assertEqual(steps[-2]["if"], "always()")
        self.assertEqual(steps[-1]["if"], "always()")
        self.assertEqual(steps[-1]["with"]["path"].splitlines(), [
            "${{ runner.temp }}/dynamic-report/report.json",
            "${{ runner.temp }}/dynamic-report/report.md",
        ])

    def test_full_selects_three_browsers(self):
        os.environ["TEST_SUITE"] = "full"
        workflow.main(["plan"])
        self.assertEqual(self.output.read_text(), "browsers=chromium firefox webkit\n")

    def test_dual_backend(self):
        os.environ.update(TEST_DATABASE="both", TEST_SUITE="backend")
        self.assertEqual(workflow.runner.plan(workflow.selection()), ["backend", "backend-postgres"])
        workflow.main(["plan"])
        self.assertEqual(self.report()["database"], "both")
        self.assertEqual(self.output.read_text(), "browsers=\n")

    def test_dual_e2e_installs_each_engine_once(self):
        os.environ.update(TEST_DATABASE="both", TEST_SUITE="e2e", TEST_BROWSER="all")
        workflow.main(["plan"])
        self.assertEqual(self.output.read_text(), "browsers=chromium firefox webkit\n")
        self.assertEqual(workflow.runner.plan(workflow.selection()), [
            "build", "chromium", "chromium-postgres", "firefox", "firefox-postgres",
            "webkit", "webkit-postgres",
        ])

    def test_postgres_quick_uses_home_filter(self):
        os.environ["TEST_DATABASE"] = "postgres"
        workflow.main(["plan"])
        with patch.object(workflow.runner, "execute", return_value={"status": "PASSED"}) as execute:
            self.assertEqual(workflow.main(["run"]), 0)
        self.assertEqual([call.args[:2] for call in execute.call_args_list], [
            ("backend-postgres", "common.tests.test_version"), ("frontend", "theme"),
            ("build", None), ("chromium-postgres", "home.spec"),
        ])

    def test_e2e_filter_and_browser(self):
        os.environ.update(TEST_SUITE="e2e", TEST_MODULE="home", TEST_BROWSER="webkit")
        workflow.main(["plan"])
        self.assertEqual(self.output.read_text(), "browsers=webkit\n")
        self.assertEqual(self.report()["module"], "home")

    def test_invalid_input_not_echoed_to_report(self):
        os.environ.update(TEST_SUITE="backend", TEST_MODULE="unsafe\nbrowsers=all")
        with self.assertRaises(SystemExit):
            workflow.main(["plan"])
        self.assertFalse(self.output.exists())
        self.assertEqual(workflow.main(["summary"]), 1)
        self.assertNotIn("unsafe", self.summary.read_text(encoding="utf-8"))
        self.assertEqual(self.report()["status"], "ERROR")

    def test_dependency_failure(self):
        workflow.main(["plan"])
        self.assertEqual(self.output.read_text(), "browsers=chromium\n")
        os.environ["RUN_STATUS"] = "failure"
        self.assertEqual(workflow.main(["summary"]), 1)
        report = self.report()
        self.assertEqual(report["status"], "ERROR")
        states = {step["name"]: step["status"] for step in report["results"]}
        self.assertEqual(states["chromium"], "BLOCKED")
        self.assertEqual(states["firefox"], "SKIPPED")

    def test_cancel_before_run(self):
        workflow.main(["plan"])
        os.environ["RUN_STATUS"] = "cancelled"
        self.assertNotEqual(workflow.main(["summary"]), 0)
        self.assertEqual(self.report()["status"], "CANCELLED")

    def test_failed_run_preserved(self):
        os.environ.update(TEST_SUITE="backend", TEST_MODULE="accounts")
        workflow.main(["plan"])
        self.assertEqual(self.output.read_text(), "browsers=\n")
        with patch.object(workflow.runner, "execute", return_value={"status": "FAILED"}):
            self.assertEqual(workflow.main(["run"]), 1)
        self.assertEqual(workflow.main(["summary"]), 1)
        self.assertEqual(self.report()["status"], "FAILED")

    def test_success(self):
        workflow.main(["plan"])
        with patch.object(workflow.runner, "execute", return_value={"status": "PASSED"}):
            self.assertEqual(workflow.main(["run"]), 0)
        self.assertEqual(workflow.main(["summary"]), 0)
        self.assertEqual(self.report()["run_id"], "123-2")
        self.assertEqual(self.report()["issue"], 728)
        self.assertIn("PASSED", self.summary.read_text(encoding="utf-8"))
