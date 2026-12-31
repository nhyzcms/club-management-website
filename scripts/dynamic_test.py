"""本地隔离回归入口。用项目虚拟环境的 Python 调用，详见 CONTRIBUTING.md。"""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
FRONT = ROOT / "frontend"
BROWSERS = ("chromium", "firefox", "webkit")
STEPS = ("backend", "frontend", "build", *BROWSERS)
QUICK = {"backend": "common.tests.test_version", "frontend": "theme"}


def options(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", required=True, choices=("backend", "frontend", "e2e", "quick", "full"))
    parser.add_argument("--module", help="Django 点分标签，或前端测试文件名片段")
    parser.add_argument("--browser", choices=(*BROWSERS, "all"))
    parser.add_argument("--issue", type=int)
    args = parser.parse_args(argv)
    if args.module is not None and (args.suite not in ("backend", "frontend", "e2e")
                        or not re.fullmatch(r"[A-Za-z0-9_][\w-]*(?:\.\w+)*", args.module)):
        parser.error("--module 仅用于单套件，不能传入路径或命令")
    if args.browser and args.suite in ("backend", "frontend"):
        parser.error("--browser 需要包含 E2E 的套件")
    if args.issue is not None and args.issue <= 0:
        parser.error("Issue 编号必须为正整数")
    return args


def plan(args):
    if args.suite in ("backend", "frontend"):
        return [args.suite]
    browser = args.browser or ("all" if args.suite == "full" else "chromium")
    steps = [] if args.suite == "e2e" else ["backend", "frontend"]
    return steps + ["build"] + (list(BROWSERS) if browser == "all" else [browser])


def environment(directory):
    # 不继承外部服务、凭据或上级目录的 .env。每个内核单独启动本地服务。
    allowed = {"PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "COMSPEC", "PATHEXT",
               "LOCALAPPDATA", "APPDATA", "LANG", "LC_ALL",
               "CI", "PLAYWRIGHT_BROWSERS_PATH", "REQUIRE_NATIVE_IMAGE", "UV_CACHE_DIR"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    env.update(TEMP=str(directory), TMP=str(directory), TMPDIR=str(directory),
               PYTHON_DOTENV_DISABLED="1", DB_ENGINE="sqlite", REDIS_URL="",
               DJANGO_DB_FILE=(directory / "test.sqlite3").as_posix(),
               CLUB_DATA_DIR=directory.as_posix(), UV_FROZEN="1", PYTHONIOENCODING="utf-8")
    return env


def command(step, module, output):
    labels = [module] if module else []
    if step == "backend":
        return [sys.executable, "manage.py", "test", "--noinput", *labels]
    if step == "build":
        return ["npm.cmd" if os.name == "nt" else "npm", "run", "build"]
    if step == "frontend":
        return ["node", "node_modules/vitest/vitest.mjs", "run", "--reporter=default",
                "--reporter=json", f"--outputFile.json={output}", *labels]
    return ["node", "node_modules/@playwright/test/cli.js", "test", f"--project={step}",
            "--reporter=list,json", *([re.escape(module)] if module else [])]


def counts(step, output):
    if step == "backend":
        log = output.read_text(encoding="utf-8", errors="replace")
        total = int(re.findall(r"^Ran (\d+) tests? in ", log, re.M)[-1])
        summary = re.findall(r"^(?:OK|FAILED)(?: \((.*)\))?\s*$", log, re.M)[-1]
        stats = dict(re.findall(r"(\w+)=(\d+)", summary))
        failed = sum(int(stats.get(k, 0)) for k in ("failures", "errors"))
        skipped = int(stats.get("skipped", 0))
        return max(0, total - failed - skipped), failed, skipped
    data = json.loads(output.read_text(encoding="utf-8"))
    if step == "frontend":
        return (data["numPassedTests"], data["numFailedTests"],
                data["numPendingTests"] + data.get("numTodoTests", 0))

    def tests(suite):
        for spec in suite.get("specs", []):
            for test in spec["tests"]:
                if test["projectName"] == step:
                    yield test["status"]
        for child in suite.get("suites", []):
            yield from tests(child)

    statuses = list(tests(data))
    return statuses.count("expected"), statuses.count("unexpected"), statuses.count("skipped")


def execute(step, module, directory):
    directory.mkdir()
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        env = environment(Path(tmp))
        output = Path(tmp) / "result"
        if step in BROWSERS:
            env["PLAYWRIGHT_JSON_OUTPUT_FILE"] = str(output)
        if step == "build":
            env["CLUB_TEST_DIST_ONLY"] = "1"
        cmd = command(step, module, output)
        if step == "backend":
            with output.open("wb") as log:
                code = subprocess.run(cmd, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT).returncode
            print(output.read_text(encoding="utf-8", errors="replace"), flush=True)
        else:
            if step in BROWSERS:
                cmd.append(f"--output={directory / 'artifacts'}")
            code = subprocess.run(cmd, cwd=FRONT, env=env).returncode
        if step == "build":
            return {"status": "ERROR", "reason": "前端构建失败"} if code else {"status": "PASSED"}
        try:
            passed, failed, skipped = counts(step, output)
        except (OSError, ValueError, IndexError, KeyError, TypeError):
            return {"status": "ERROR", "reason": "未取得有效测试结果，请检查依赖与控制台输出"}
        result = dict(passed=passed, failed=failed, skipped=skipped)
        if failed:
            return dict(result, status="FAILED", reason="用例失败")
        if code:
            return dict(result, status="ERROR", reason=f"进程退出码 {code}")
        if not passed:
            return dict(result, status="ERROR", reason="没有实际执行的用例")
        return dict(result, status="PASSED")


def save(directory, report):
    lines = [f"# Dynamic tests · {report['status']}", "",
             f"Run `{report['run_id']}` · Commit `{report['commit']}` · SQLite",
             f"Suite `{report['suite']}` · Module `{report['module'] or '—'}` · Issue {report['issue'] or '—'}",
             report.get("reason", ""),
             "", "| 项目 | 状态 | 通过 / 失败 / 跳过 | 秒 | 说明 |", "|---|---|---|---|---|"]
    for item in report["results"]:
        totals = " / ".join(str(item.get(k, "—")) for k in ("passed", "failed", "skipped"))
        lines.append(f"| {item['name']} | {item['status']} | {totals} | "
                     f"{item.get('duration_seconds', 0)} | {item.get('reason', '')} |")
    (directory / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (directory / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def initial_report(args, run_id):
    try:
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        sha = "unknown"
    selected = plan(args)
    items = {}
    for step in STEPS:
        items[step] = dict(name=step, status="BLOCKED", reason="未完成") if step in selected else dict(
            name=step, status="SKIPPED", reason="未选择")
    return dict(schema_version=1, run_id=run_id, commit=sha, environment="isolated-sqlite",
                **vars(args), results=list(items.values()), status="BLOCKED")


def run(args, directory, report):
    print(directory, flush=True)
    start = time.monotonic()
    items = {item["name"]: item for item in report["results"]}
    save(directory, report)
    for step in plan(args):
        item = items[step]
        if step in BROWSERS and items["build"]["status"] != "PASSED":
            item["reason"] = "前端构建未通过"
            continue
        then = time.monotonic()
        try:
            module = args.module
            if args.suite == "quick":
                module = QUICK.get(step, "home.spec" if step in BROWSERS else None)
            result = execute(step, module, directory / step)
        except OSError as exc:
            result = dict(status="ERROR", reason=f"执行失败 ({type(exc).__name__})")
        except KeyboardInterrupt:
            result = dict(status="CANCELLED", reason="用户中断")
        item["reason"] = ""
        item.update(result, duration_seconds=round(time.monotonic() - then, 3))
        save(directory, report)
        if result["status"] == "CANCELLED":
            break
    statuses = {item["status"] for item in items.values()}
    report["status"] = next(s for s in ("CANCELLED", "ERROR", "FAILED", "BLOCKED", "PASSED") if s in statuses)
    report["duration_seconds"] = round(time.monotonic() - start, 3)
    save(directory, report)
    print(report["status"], directory / "report.md")
    return {"PASSED": 0, "CANCELLED": 130}.get(report["status"], 1)


def main(argv=None):
    args = options(argv)
    parent = ROOT / "run" / "dynamic-tests"
    parent.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(dir=parent, prefix=time.strftime("%Y%m%d-%H%M%S-")))
    return run(args, directory, initial_report(args, directory.name))


if __name__ == "__main__":
    sys.exit(main())
