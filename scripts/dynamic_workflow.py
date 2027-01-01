"""GitHub Actions 只负责准备环境和发布摘要，选择与执行复用本地 CLI。"""

import argparse
import json
import os
from pathlib import Path

from . import dynamic_test as runner


def selection():
    argv = ["--suite=" + os.environ["TEST_SUITE"]]
    for name in ("browser", "module", "issue", "database"):
        value = os.environ.get("TEST_" + name.upper(), "").strip()
        if value and not (name in ("browser", "database") and value == "auto"):
            argv.append(f"--{name}={value}")
    return runner.options(argv)


def prepare(directory, run_id):
    directory.mkdir()
    try:
        args = selection()
    except SystemExit:
        # 不把未验证的表单内容写入 Markdown 或工作流输出。
        runner.save(directory, dict(
            schema_version=1, run_id=run_id, commit=os.environ["GITHUB_SHA"],
            environment="isolated-sqlite", suite="invalid", module=None, issue=None,
            browser=None, results=[], status="ERROR", reason="参数无效，请检查套件、模块、浏览器和 Issue 编号。",
        ))
        raise
    report = runner.initial_report(args, run_id)
    runner.save(directory, report)
    browsers = [name for name in runner.base_plan(args) if name in runner.BROWSERS]
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print("browsers=" + " ".join(browsers), file=output)


def summarize(directory):
    report = json.loads((directory / "report.json").read_text(encoding="utf-8"))
    cancelled = os.environ["RUN_STATUS"] == "cancelled"
    if report["status"] == "BLOCKED" or cancelled:
        report["status"] = "CANCELLED" if cancelled else "ERROR"
        report["reason"] = "工作流取消，结果不完整" if cancelled else "环境准备或执行中断，请检查失败步骤"
        runner.save(directory, report)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        summary.write((directory / "report.md").read_text(encoding="utf-8"))
    return 0 if report["status"] == "PASSED" else 1


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("plan", "run", "summary"))
    phase = parser.parse_args(argv).phase
    directory = Path(os.environ["RUNNER_TEMP"]) / "dynamic-report"
    run_id = f"{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    if phase == "plan":
        prepare(directory, run_id)
        return 0
    if phase == "summary":
        return summarize(directory)
    args = selection()
    return runner.run(args, directory, runner.initial_report(args, run_id))


if __name__ == "__main__":
    raise SystemExit(main())
