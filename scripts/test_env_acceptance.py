"""Observe a test deployment without deploy permissions or production targets."""
import json
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError

from . import dynamic_test, smoke

ORIGIN = "https://8.153.145.175:52603"


def check_gate():
    mime, body = smoke.fetch(ORIGIN, "/healthz/", None)
    smoke.require(mime == "application/json" and json.loads(body) == {"status": "ok"}, "探活异常")
    try:
        smoke.fetch(ORIGIN, "/version/", None)
    except HTTPError as exc:
        exc.close()
        if exc.code == 401:
            return
    raise smoke.Failed("测试站未按预期要求 Basic 认证")


def observe(env, manifest):
    revision, version, built, digest = (
        str(manifest.get(k, "")) for k in ("commit", "version", "built_at", "digest")
    )
    http = dict(name="http", status="BLOCKED", reason="尚未部署")
    browser = dict(name="chromium", status="BLOCKED", reason="HTTP 验收未通过")
    report = dict(schema_version=1, suite="post-deploy", environment="test", database="—",
                  module=None, issue=730, commit="unknown", run_id=env["GITHUB_RUN_ID"] + "-" + env["GITHUB_RUN_ATTEMPT"],
                  results=[http, browser], status="BLOCKED")
    if env.get("GITHUB_REF") != "refs/heads/develop" or env.get("APPLY_OUTCOME") != "success":
        return report
    if not (re.fullmatch("[a-f0-9]{40}", revision) and re.fullmatch("sha256:[a-f0-9]{64}", digest)
            and re.fullmatch(r"[a-zA-Z0-9.+-]{1,100}", version)
            and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", built)):
        http.update(status="ERROR", reason="部署成功但缺少有效构建清单")
        report.update(status="ERROR", reason="镜像标识不完整")
        return report
    report.update(commit=revision, image_digest=digest, version=version, built_at=built,
                  reason=f"测试镜像 `{digest}` · {version} · {built}")
    user, password = env.get("TEST_BASIC_AUTH_USER"), env.get("TEST_BASIC_AUTH_PASSWORD")
    if not user or not password:
        http.update(reason="缺少测试站 Basic 凭据")
        gate = smoke.check(check_gate)
        report["results"].insert(0, dict(name="anonymous-gate", **gate))
        if gate["status"] != "PASSED":
            report["status"] = gate["status"]
        return report
    auth = f"{user}:{password}"
    http.update(reason="")
    http.update(smoke.check(lambda: smoke.check_http(ORIGIN, auth, (revision, version, built))))
    if http["status"] != "PASSED":
        report["status"] = http["status"]
        return report
    if env.get("BROWSER_SETUP") != "success":
        browser.update(status="ERROR", reason="浏览器安装失败")
    else:
        browser.update(reason="")
        browser.update(smoke.check(lambda: smoke.check_browser(ORIGIN, "chromium", auth)))
    report["status"] = browser["status"]
    return report


def main():
    start = time.monotonic()
    try:
        manifest = json.loads((Path(os.environ["RUNNER_TEMP"]) / "manifest/applied.json").read_bytes())
    except (OSError, ValueError):
        manifest = {}
    report = observe(os.environ, manifest if isinstance(manifest, dict) else {})
    report["duration_seconds"] = round(time.monotonic() - start, 3)
    directory = Path(os.environ["RUNNER_TEMP"]) / "test-acceptance"
    directory.mkdir(exist_ok=True)
    dynamic_test.save(directory, report)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        summary.write((directory / "report.md").read_text(encoding="utf-8"))
    for item in report["results"]:
        print("Acceptance", item["name"], item["status"], item.get("reason", ""))
    if report["status"] != "PASSED":
        print("::warning::测试站只读验收未通过或受阻，请检查验收报告。不会自动回滚。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
