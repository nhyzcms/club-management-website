import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image, PngImagePlugin

from scripts import dynamic_test as runner, dynamic_workflow, test_diagnostics


class CompletionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(runner.subprocess, "check_output", return_value="abc"))

    def test_release_is_only_dual_full_regression(self):
        args = runner.options(["--suite", "release"])
        self.assertEqual(runner.plan(args), [
            "backend", "backend-postgres", "frontend", "build", "chromium", "chromium-postgres",
            "firefox", "firefox-postgres", "webkit", "webkit-postgres",
        ])
        with patch.dict(os.environ, TEST_SUITE="release", TEST_DATABASE="auto", TEST_BROWSER="auto",
                        TEST_MODULE="", TEST_ISSUE=""):
            self.assertEqual(dynamic_workflow.selection(), args)
        for flags in (["--browser", "webkit"], ["--database", "sqlite"], ["--module", "home"]):
            with self.assertRaises(SystemExit):
                runner.options(["--suite", "release", *flags])
        with self.assertRaises(SystemExit):
            runner.options(["--suite", "post-deploy"])

    def test_first_failure_survives_error_and_cancellation(self):
        args = runner.options(["--suite", "quick"])
        report = runner.initial_report(args, "run")
        with patch.object(runner, "execute", side_effect=[dict(status="FAILED"), OSError, KeyboardInterrupt]):
            self.assertEqual(runner.run(args, self.root, report), 130)
        saved = json.loads((self.root / "report.json").read_text(encoding="utf-8"))
        self.assertFalse(saved["complete"])
        self.assertEqual(saved["first_failure"], "backend")
        self.assertEqual(saved["executed_browsers"], [])
        self.assertEqual(saved["results"][3]["status"], "BLOCKED")

    def test_flaky_is_not_a_clean_pass(self):
        path = self.root / "result"
        path.write_text(json.dumps({"specs": [{"tests": [
            {"projectName": "chromium", "status": "flaky"},
            {"projectName": "chromium", "status": "expected"},
        ]}]}))
        self.assertEqual(runner.counts("chromium", path), (1, 1, 0))

    def test_cancelled_summary_keeps_first_error(self):
        report = runner.initial_report(runner.options(["--suite", "quick"]), "run")
        report["results"][0]["status"] = "FAILED"
        runner.save(self.root, report)
        with patch.dict(os.environ, RUN_STATUS="cancelled", GITHUB_STEP_SUMMARY=str(self.root / "summary")):
            self.assertEqual(dynamic_workflow.summarize(self.root), 1)
        saved = json.loads((self.root / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "CANCELLED")
        self.assertFalse(saved["complete"])
        self.assertEqual(saved["first_failure"], "backend")

    def test_only_redacted_evidence_survives(self):
        def failed(cmd, **kwargs):
            artifacts = Path(next(x.split("=", 1)[1] for x in cmd if x.startswith("--output=")))
            artifacts.mkdir()
            metadata = PngImagePlugin.PngInfo()
            metadata.add_text("token", "secret-value")
            Image.new("RGB", (100, 100), "red").save(artifacts / "secret-value-failed-1.png", pnginfo=metadata)
            with ZipFile(artifacts / "trace.zip", "w") as archive:
                archive.writestr("test.trace", '\n'.join([
                    '{"type":"before","method":"fill","params":{"value":"secret-value"}}',
                    '{"type":"before","method":"secret-value"}',
                    '{"type":"after","error":{"message":"secret-value"}}',
                ]))
                archive.writestr("trace.network", "secret-value")
            Path(kwargs["env"]["PLAYWRIGHT_JSON_OUTPUT_FILE"]).write_text(json.dumps(
                {"specs": [{"tests": [{"projectName": "chromium", "status": "unexpected"}]}]}))
            return runner.subprocess.CompletedProcess(cmd, 1)

        with patch.object(runner.subprocess, "run", side_effect=failed):
            result = runner.execute("chromium", None, self.root / "chromium")
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(list((self.root / "chromium").iterdir()), [])
        folder = self.root / "diagnostics/chromium"
        self.assertEqual({p.name for p in folder.iterdir()}, {"failure.log", "trace-0.json", "layout-0.png"})
        self.assertEqual(json.loads((folder / "trace-0.json").read_text()), ["fill", "other", "error"])
        for file in folder.iterdir():
            self.assertNotIn(b"secret-value", file.read_bytes())
        with Image.open(folder / "layout-0.png") as image:
            self.assertFalse(image.info)
            self.assertEqual(image.mode, "L")

    def test_broken_trace_never_copied(self):
        (self.root / "trace.zip").write_bytes(b"private")
        dest = self.root / "out"
        test_diagnostics.export(self.root, dest, 1)
        self.assertEqual([p.name for p in dest.iterdir()], ["failure.log"])
