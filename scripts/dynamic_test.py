"""本地隔离回归入口。用项目虚拟环境的 Python 调用，详见 CONTRIBUTING.md。"""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time

if __package__:
    from . import smoke, test_diagnostics
    from .test_postgres import postgres
else:
    import smoke
    import test_diagnostics
    from test_postgres import postgres

ROOT = Path(__file__).resolve().parents[1]
FRONT = ROOT / "frontend"
PROJECT_PYTHON = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
MANAGE = [str(PROJECT_PYTHON) if PROJECT_PYTHON.exists() else sys.executable, "manage.py"]
BROWSERS = ("chromium", "firefox", "webkit")
STEPS = ("backend", "frontend", "build", *BROWSERS)
QUICK = {"backend": "common.tests.test_version", "frontend": "theme"}


def options(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", required=True, choices=("backend", "frontend", "e2e", "quick", "full", "smoke", "release"))
    parser.add_argument("--module", help="Django 点分标签，或前端测试文件名片段")
    parser.add_argument("--browser", choices=(*BROWSERS, "all"))
    parser.add_argument("--issue", type=int)
    parser.add_argument("--database", choices=("sqlite", "postgres", "both"))
    args = parser.parse_args(argv)
    if args.suite == "release":
        if args.database not in (None, "both") or args.browser not in (None, "all"):
            parser.error("release 回归固定使用双库和三个浏览器")
        args.database, args.browser = "both", "all"
    args.database = args.database or "sqlite"
    if args.database != "sqlite" and args.suite in ("frontend", "smoke"):
        parser.error("该套件不支持 PostgreSQL")
    if args.module is not None and (args.suite not in ("backend", "frontend", "e2e")
                        or not re.fullmatch(r"[A-Za-z0-9_][\w-]*(?:\.\w+)*", args.module)):
        parser.error("--module 仅用于单套件，不能传入路径或命令")
    if args.browser and args.suite in ("backend", "frontend"):
        parser.error("--browser 需要包含 E2E 的套件")
    if args.issue is not None and args.issue <= 0:
        parser.error("Issue 编号必须为正整数")
    return args


def base_plan(args):
    if args.suite in ("backend", "frontend"):
        return [args.suite]
    browser = args.browser or ("all" if args.suite == "full" else "chromium")
    if args.suite == "smoke":
        return ["build", "http", *(BROWSERS if browser == "all" else [browser])]
    steps = [] if args.suite == "e2e" else ["backend", "frontend"]
    return steps + ["build"] + (list(BROWSERS) if browser == "all" else [browser])


def database_steps(steps, database):
    for step in steps:
        if step in ("frontend", "build") or database != "postgres":
            yield step
        if step not in ("frontend", "build") and database != "sqlite":
            yield step + "-postgres"


def plan(args):
    return list(database_steps(base_plan(args), args.database))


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
        return [*MANAGE, "test", "--noinput", "--verbosity=2", *labels]
    if step == "build":
        return ["npm.cmd" if os.name == "nt" else "npm", "run", "build"]
    if step == "frontend":
        return ["node", "node_modules/vitest/vitest.mjs", "run", "--reporter=default",
                "--reporter=json", f"--outputFile.json={output}", *labels]
    # Playwright 对绝对路径匹配。home 不能命中 CI 的 /home/runner/ 前缀。
    pattern = rf"{re.escape(module)}[^/\\]*$" if module else None
    return ["node", "node_modules/@playwright/test/cli.js", "test", f"--project={step}",
            "--reporter=list,json", *([pattern] if pattern else [])]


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
    return statuses.count("expected"), statuses.count("unexpected") + statuses.count("flaky"), statuses.count("skipped")


def execute(step, module, directory):
    diagnostics = directory.parent / "diagnostics" / step
    directory.mkdir()
    with ExitStack() as stack:
        # 缩短 Windows 下嵌套测试上传文件的路径，同时保留每次调用的隔离。
        scratch = ROOT / "run" if os.name == "nt" and step.startswith("backend") else directory
        scratch.mkdir(exist_ok=True)
        tmp = stack.enter_context(tempfile.TemporaryDirectory(dir=scratch))
        env = environment(Path(tmp))
        use_postgres = step.endswith("-postgres")
        step = step.removesuffix("-postgres")
        if use_postgres:
            env.update(stack.enter_context(postgres()))
            env.pop("DJANGO_DB_FILE")
        if use_postgres and step == "backend":
            check = [*MANAGE, "makemigrations", "--check", "--dry-run"]
            if subprocess.run(check, cwd=ROOT, env={**env, "DJANGO_DEBUG": "1"}).returncode:
                return {"status": "ERROR", "reason": "迁移漂移检查失败"}
        output = Path(tmp) / "result"
        if step in BROWSERS:
            # Playwright 本身共用构建产物，服务端口、登录态与媒体按本次内核运行隔离。
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                env["CLUB_E2E_PORT"] = str(sock.getsockname()[1])
            env["CLUB_E2E_AUTH"] = (Path(tmp) / "auth.json").as_posix()
            env["PLAYWRIGHT_JSON_OUTPUT_FILE"] = str(output)
        if step == "build":
            env["CLUB_TEST_DIST_ONLY"] = "1"
        cmd = command(step, module, output)
        if step == "backend":
            # 新容器每次都是空库。由外层销毁整个集群，避免异步连接尚在退出时 DROP DATABASE 失败。
            if use_postgres:
                cmd.append("--keepdb")
            with output.open("wb") as log:
                code = subprocess.run(cmd, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT).returncode
            log_text = output.read_text(encoding="utf-8", errors="replace")
            if not os.getenv("GITHUB_ACTIONS"):
                print(log_text, flush=True)
        else:
            if step in BROWSERS:
                cmd.append(f"--output={Path(tmp) / 'artifacts'}")
            quiet = subprocess.DEVNULL if os.getenv("GITHUB_ACTIONS") else None
            code = subprocess.run(cmd, cwd=FRONT, env=env, stdout=quiet, stderr=quiet).returncode
        if code:
            test_diagnostics.export(Path(tmp) / "artifacts" if step in BROWSERS else None, diagnostics, code)
        if step == "build":
            return {"status": "ERROR", "reason": "前端构建失败"} if code else {"status": "PASSED"}
        try:
            passed, failed, skipped = counts(step, output)
        except (OSError, ValueError, IndexError, KeyError, TypeError):
            return {"status": "ERROR", "reason": "未取得有效测试结果，请检查依赖与控制台输出"}
        result = dict(passed=passed, failed=failed, skipped=skipped)
        if step == "backend" and skipped:
            reasons = sorted({skip_category(reason) for reason in
                              re.findall(r"\.\.\. skipped ['\"](.+)['\"]$", log_text, re.M)})
            if reasons:
                result["skip_reasons"] = reasons
        if failed:
            return dict(result, status="FAILED", reason="用例失败")
        if code:
            return dict(result, status="ERROR", reason=f"进程退出码 {code}")
        if not passed:
            return dict(result, status="ERROR", reason="没有实际执行的用例")
        return dict(result, status="PASSED", reason="、".join(result.get("skip_reasons", [])))


def skip_category(reason):
    for word in ("NOWAIT", "PostgreSQL", "SQLite", "Docker", "Bash", "Redis"):
        if word.lower() in reason.lower():
            return f"{word} 专项条件未满足"
    return "用例前置条件未满足"


def save(directory, report):
    results = report["results"]
    report["complete"] = report["status"] not in ("BLOCKED", "CANCELLED", "ERROR") and not any(
        item["status"] in ("BLOCKED", "CANCELLED") for item in results)
    for item in results:
        if item["status"] in ("FAILED", "ERROR"):
            report.setdefault("first_failure", item["name"])
            break
    executed = [item["name"] for item in results if item["name"].removesuffix("-postgres") in BROWSERS
                and (item.get("passed", 0) or item.get("failed", 0))]
    report["executed_browsers"] = executed
    label = "浏览器只读验收" if report["suite"] in ("smoke", "post-deploy") else "E2E"
    lines = [f"# Dynamic tests · {report['status']}", "",
             f"环境 `{report['environment']}` · 耗时 {report.get('duration_seconds', '—')} 秒 · "
             f"报告{'完整' if report['complete'] else '不完整'} · 首个失败项 `{report.get('first_failure', '—')}`",
             f"{label} 已执行并报告用例的浏览器：{'、'.join(executed) or '无'}",
             f"Run `{report['run_id']}` · Commit `{report['commit']}` · DB `{report.get('database', '—')}`",
             f"Suite `{report['suite']}` · Module `{report['module'] or '—'}` · Issue {report['issue'] or '—'}",
             report.get("reason", ""),
             "", "| 项目 | 状态 | 通过 / 失败 / 跳过 | 秒 | 说明 |", "|---|---|---|---|---|"]
    for item in report["results"]:
        totals = " / ".join(str(item.get(k, "—")) for k in ("passed", "failed", "skipped"))
        lines.append(f"| {item['name']} | {item['status']} | {totals} | "
                     f"{item.get('duration_seconds', 0)} | {item.get('reason', '')} |")
    tmp = directory / "report.json.tmp"
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(directory / "report.json")
    (directory / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def initial_report(args, run_id):
    try:
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        sha = "unknown"
    selected = plan(args)
    items = {}
    steps = (*STEPS[:3], "http", *BROWSERS) if args.suite == "smoke" else STEPS
    for step in database_steps(steps, "sqlite" if args.database == "sqlite" else "both"):
        items[step] = dict(name=step, status="BLOCKED", reason="未完成") if step in selected else dict(
            name=step, status="SKIPPED", reason="未选择")
    return dict(schema_version=1, run_id=run_id, commit=sha, environment=f"isolated-{args.database}",
                **vars(args), results=list(items.values()), status="BLOCKED")


def run_smoke(args, directory, report, items):
    current = items["build"]
    try:
        start = time.monotonic()
        current["reason"] = ""
        current.update(execute("build", None, directory / "build"))
        current["duration_seconds"] = round(time.monotonic() - start, 3)
        if current["status"] != "PASSED":
            return
        current = items["http"]
        current["reason"] = ""
        with tempfile.TemporaryDirectory(dir=directory) as tmp, smoke.isolated(MANAGE, environment(Path(tmp))) as origin:
            current.update(smoke.check(lambda: smoke.check_http(origin)))
            if current["status"] != "PASSED":
                return
            for browser in plan(args)[2:]:
                save(directory, report)
                current = items[browser]
                current["reason"] = ""
                current.update(smoke.check(lambda: smoke.check_browser(origin, browser)))
    except (OSError, subprocess.SubprocessError):
        current.update(status="ERROR", reason="隔离环境初始化或清理失败")
    except KeyboardInterrupt:
        current.update(status="CANCELLED", reason="用户中断")


def run(args, directory, report):
    print(directory, flush=True)
    start = time.monotonic()
    items = {item["name"]: item for item in report["results"]}
    save(directory, report)
    if args.suite == "smoke":
        run_smoke(args, directory, report, items)
    else:
        run_regression(args, directory, report, items)
    statuses = {item["status"] for item in items.values()}
    report["status"] = next(s for s in ("CANCELLED", "ERROR", "FAILED", "BLOCKED", "PASSED") if s in statuses)
    report["duration_seconds"] = round(time.monotonic() - start, 3)
    save(directory, report)
    print(report["status"], directory / "report.md")
    return {"PASSED": 0, "CANCELLED": 130}.get(report["status"], 1)


def run_regression(args, directory, report, items):
    for step in plan(args):
        item = items[step]
        base = step.removesuffix("-postgres")
        if base in BROWSERS and items["build"]["status"] != "PASSED":
            item["reason"] = "前端构建未通过"
            continue
        then = time.monotonic()
        try:
            module = args.module
            if args.suite == "quick":
                module = QUICK.get(base, "home.spec" if base in BROWSERS else None)
            result = execute(step, module, directory / step)
        except (OSError, subprocess.SubprocessError) as exc:
            result = dict(status="ERROR", reason=f"执行失败 ({type(exc).__name__})")
        except KeyboardInterrupt:
            result = dict(status="CANCELLED", reason="用户中断")
        item["reason"] = ""
        item.update(result, duration_seconds=round(time.monotonic() - then, 3))
        save(directory, report)
        if result["status"] == "CANCELLED":
            break


def main(argv=None):
    args = options(argv)
    parent = ROOT / "run" / "dynamic-tests"
    parent.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(dir=parent, prefix=time.strftime("%Y%m%d-%H%M%S-")))
    return run(args, directory, initial_report(args, directory.name))


if __name__ == "__main__":
    sys.exit(main())
