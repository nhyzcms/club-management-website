"""Wait for a complete main CI for exactly the commit being published."""

import json
import os
import re
import subprocess
import sys
import time

REQUIRED = {
    "source-guard": "校验来源分支",
    "docs-guard": "docs/ 不得出现在 main",
    "backend": "Test",
    "frontend": "Build",
    "frontend-test": "Run unit tests",
    "e2e": "Run and verify all E2E projects",
    "release": "Upload workflow artifact",
}


def api(path):
    data = subprocess.check_output(
        ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/{path}"],
        timeout=60,
    )
    return json.loads(data)


def verified_run(sha):
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("需要完整提交 SHA")
    runs = api(f"workflows/ci.yml/runs?branch=main&head_sha={sha}&per_page=100")
    eligible = [run for run in runs["workflow_runs"]
                if run["head_sha"] == sha and run["head_branch"] == "main"
                and run["event"] in ("push", "workflow_dispatch")]
    if not eligible:
        return None
    run = max(eligible, key=lambda r: r["id"])
    if run["status"] != "completed":
        return None
    if run["conclusion"] != "success":
        raise ValueError(f"CI {run['id']} 未通过：{run['conclusion']}")
    jobs = api(f"runs/{run['id']}/jobs?filter=latest&per_page=100")["jobs"]
    for name, step in REQUIRED.items():
        matches = [job for job in jobs if job["name"] == name]
        if len(matches) != 1 or matches[0]["conclusion"] != "success" or not any(
            s["name"] == step and s["conclusion"] == "success" for s in matches[0]["steps"]
        ):
            raise ValueError(f"CI 缺少成功的检查：{name} / {step}")
    return int(run["id"])


def wait(sha, timeout=5400):
    deadline = time.monotonic() + timeout
    while True:
        run_id = verified_run(sha)
        if run_id is not None:
            return run_id
        if time.monotonic() >= deadline:
            raise TimeoutError(f"未取得 {sha} 的完整 main CI")
        print(f"等待 {sha} 的 main CI", flush=True)
        time.sleep(30)


if __name__ == "__main__":
    result = wait(sys.argv[1])
    print(f"已验证 main CI {result}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"run_id={result}", file=output)
