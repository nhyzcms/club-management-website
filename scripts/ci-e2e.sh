#!/usr/bin/env bash
# 从 frontend/ 运行。每个项目重建数据库，即使前一个项目失败也继续收集结果。
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
mkdir "$RUNNER_TEMP/playwright"
status=0
for browser in chromium firefox webkit; do
  echo "::group::Playwright E2E — $browser"
  out="$RUNNER_TEMP/playwright/$browser"
  mkdir -p "$out"
  export PLAYWRIGHT_HTML_OUTPUT_DIR="$out/html"
  export PLAYWRIGHT_HTML_OPEN=never
  cli=(node "$root/frontend/node_modules/@playwright/test/cli.js" test "--project=$browser" --forbid-only)
  PLAYWRIGHT_JSON_OUTPUT_FILE="$out/plan.json" "${cli[@]}" --list --reporter=json || status=1
  PLAYWRIGHT_JSON_OUTPUT_FILE="$out/results.json" "${cli[@]}" --reporter=list,json,html 2>&1 \
    | tee -a "$RUNNER_TEMP/e2e.log" || status=1
  python3 "$root/scripts/ci_results.py" "$browser" "$out" || status=1
  echo "::endgroup::"
done
exit "$status"
