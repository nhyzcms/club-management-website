"""执行器只依赖标准库，可在尚未安装业务依赖时运行。"""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import dynamic_test as runner


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(runner, "ROOT", self.root))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))

    def run_suite(self, *args):
        with patch.object(runner.subprocess, "check_output", return_value="abc123"):
            code = runner.main(args)
        report = next(self.root.rglob("report.json"))
        data = json.loads(report.read_text(encoding="utf-8"))
        self.assertIn(data["status"], report.with_suffix(".md").read_text(encoding="utf-8"))
        return code, {row["name"]: row["status"] for row in data["results"]}

    def test_plans(self):
        self.assertEqual(runner.plan(runner.options(["--suite", "full"])), list(runner.STEPS))
        self.assertEqual(runner.plan(runner.options(["--suite", "e2e", "--browser", "webkit"])),
                         ["build", "webkit"])

    def test_playwright_filter_applies_only_to_file_name(self):
        pattern = runner.command("chromium", "home", None)[-1]
        self.assertRegex("/home/runner/e2e/home.spec.ts", pattern)
        self.assertNotRegex("/home/runner/e2e/reviews.spec.ts", pattern)
        self.assertNotRegex(r"C:\home\e2e\mobile.spec.ts", pattern)

    def test_reject_unsafe_or_ignored_options(self):
        for args in (["--module", "../accounts"], ["--module", "a;echo"], ["--browser", "firefox"]):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                runner.options(["--suite", "backend", *args])

    def test_environment_does_not_inherit_services(self):
        with patch.dict(os.environ, DB_ENGINE="postgresql", REDIS_URL="redis://host",
                        DJANGO_DB_FILE="shared", DJANGO_SETTINGS_MODULE="other", GITHUB_TOKEN="secret"):
            env = runner.environment(self.root)
        self.assertEqual(env["DB_ENGINE"], "sqlite")
        self.assertEqual(env["REDIS_URL"], "")
        self.assertEqual(env["PYTHON_DOTENV_DISABLED"], "1")
        self.assertEqual(Path(env["DJANGO_DB_FILE"]).parent, self.root)
        self.assertNotIn("DJANGO_SETTINGS_MODULE", env)
        self.assertNotIn("GITHUB_TOKEN", env)

    def test_django_counts_before_teardown(self):
        log = self.root / "log"
        log.write_text("Ran 4 tests in 0.3s\n\nFAILED (failures=1, skipped=1)\nDestroying test database\n")
        self.assertEqual(runner.counts("backend", log), (2, 1, 1))

    def test_postgres_failure_does_not_hide_sqlite_result(self):
        with patch.object(runner, "execute", side_effect=[{"status": "PASSED"}, OSError]):
            code, statuses = self.run_suite("--suite", "backend", "--database", "both")
        self.assertEqual(code, 1)
        self.assertEqual(statuses["backend"], "PASSED")
        self.assertEqual(statuses["backend-postgres"], "ERROR")

    def test_postgres_only_does_not_start_sqlite(self):
        args = runner.options(["--suite", "backend", "--database", "postgres"])
        self.assertEqual(runner.plan(args), ["backend-postgres"])

    def test_browser_error_does_not_skip_later_engines(self):
        outcomes = [{"status": "PASSED"}, OSError("startup"), {"status": "PASSED"}, {"status": "PASSED"}]
        with patch.object(runner, "execute", side_effect=outcomes) as execute:
            code, statuses = self.run_suite("--suite", "e2e", "--database", "postgres", "--browser", "all")
        self.assertEqual(code, 1)
        self.assertEqual(execute.call_count, 4)
        self.assertEqual(statuses["chromium-postgres"], "ERROR")
        self.assertEqual(statuses["firefox-postgres"], "PASSED")
        self.assertEqual(statuses["webkit-postgres"], "PASSED")
        self.assertEqual(statuses["chromium"], "SKIPPED")

    def test_browser_login_state_is_private_and_removed_on_failure(self):
        with patch.object(runner.subprocess, "run", side_effect=OSError) as proc:
            for attempt in ("one", "retry"):
                with self.assertRaises(OSError):
                    runner.execute("webkit", None, self.root / attempt)
        first, retry = [call.kwargs["env"] for call in proc.call_args_list]
        self.assertNotEqual(first["CLUB_E2E_AUTH"], retry["CLUB_E2E_AUTH"])
        for env in (first, retry):
            self.assertFalse(Path(env["CLUB_E2E_AUTH"]).parent.exists())
            self.assertEqual(Path(env["CLUB_E2E_AUTH"]).parent, Path(env["CLUB_DATA_DIR"]))
            self.assertTrue(1024 <= int(env["CLUB_E2E_PORT"]) <= 65535)

    def test_browser_excludes_setup(self):
        output = self.root / "result"
        tests = [{"projectName": "setup", "status": "expected"}]
        for expected in [(0, 0, 0), (0, 1, 0)]:
            output.write_text(json.dumps({"suites": [{"suites": [{"specs": [{"tests": tests}]}]}]}))
            self.assertEqual(runner.counts("webkit", output), expected)
            tests.append({"projectName": "webkit", "status": "unexpected"})

    def test_zero_tests_and_skips_are_not_success(self):
        with patch.object(runner.subprocess, "run") as proc:
            proc.return_value.returncode = 0
            for n in (0, 3):
                with patch.object(runner, "counts", return_value=(0, 0, n)):
                    self.assertEqual(runner.execute("frontend", None, self.root / str(n))["status"], "ERROR")

    def test_missing_dependencies(self):
        with patch.object(runner.subprocess, "run", side_effect=FileNotFoundError):
            code, statuses = self.run_suite("--suite", "frontend")
        self.assertEqual(code, 1)
        self.assertEqual(statuses["frontend"], "ERROR")

    def test_bad_report_cannot_pass_on_zero_exit(self):
        with patch.object(runner.subprocess, "run") as proc:
            proc.return_value.returncode = 0
            code, statuses = self.run_suite("--suite", "frontend")
        self.assertEqual(code, 1)
        self.assertEqual(statuses["frontend"], "ERROR")

    def test_build_does_not_update_tracked_static_files(self):
        with patch.object(runner.subprocess, "run") as proc:
            proc.return_value.returncode = 0
            result = runner.execute("build", None, self.root / "build")
        self.assertEqual(result["status"], "PASSED")
        self.assertEqual(proc.call_args.kwargs["env"]["CLUB_TEST_DIST_ONLY"], "1")

    def test_build_error_blocks_browsers(self):
        with patch.object(runner, "execute", return_value={"status": "ERROR"}) as execute:
            code, statuses = self.run_suite("--suite", "e2e", "--browser", "all")
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(code, 1)
        self.assertEqual(statuses["backend"], "SKIPPED")
        for browser in runner.BROWSERS:
            self.assertEqual(statuses[browser], "BLOCKED")

    def test_cancel_keeps_previous_results(self):
        with patch.object(runner, "execute", side_effect=[{"status": "PASSED"}, KeyboardInterrupt]):
            code, statuses = self.run_suite("--suite", "full")
        self.assertEqual(code, 130)
        self.assertEqual(statuses["backend"], "PASSED")
        self.assertEqual(statuses["frontend"], "CANCELLED")
        self.assertEqual(statuses["build"], "BLOCKED")

    def test_failure_not_hidden_by_later_success(self):
        with patch.object(runner, "execute", side_effect=[
            {"status": s} for s in ("FAILED", "PASSED", "PASSED", "PASSED")
        ]) as execute:
            code, statuses = self.run_suite("--suite", "quick")
        self.assertEqual(code, 1)
        self.assertEqual(statuses["chromium"], "PASSED")
        self.assertEqual(execute.call_args.args[1], "home.spec")

    def test_single_module_success(self):
        with patch.object(runner, "execute", return_value={"status": "PASSED"}) as execute:
            code, statuses = self.run_suite("--suite", "backend", "--module", "accounts")
        self.assertEqual(code, 0)
        self.assertEqual(execute.call_args.args[1], "accounts")
        self.assertEqual(statuses["frontend"], "SKIPPED")
