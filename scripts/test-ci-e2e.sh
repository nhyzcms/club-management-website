#!/usr/bin/env bash
# 真实 Playwright CLI + 不依赖浏览器的微型用例。每轮使用独立报告目录。
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
tmp=$(mktemp -d "$root/frontend/ci-fixture.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
cd "$tmp"
cat > playwright.config.js <<'JS'
module.exports = {
  projects: ['chromium', 'firefox', 'webkit'].map(name => ({name})),
  webServer: process.env.FAULT === 'server'
    ? {command: 'node -e "process.exit(1)"', port: 39871} : undefined,
};
JS
cat > example.spec.js <<'JS'
const {test, expect} = require('@playwright/test');
test('business', async ({}, info) => {
  if (info.project.name === 'firefox') {
    test.skip(process.env.FAULT === 'skip');
    expect(process.env.FAULT).not.toBe('assert');
  }
});
JS

# 报告完整但进程在收尾时异常退出。单靠检查 JSON 无法发现，必须保留 pipefail。
node() {
  command node "$@" || return $?
  if [[ "$FAULT" == exit && "$*" == *--project=firefox* && "$*" != *--list* ]]; then
    echo 'injected exit 42'
    return 42
  fi
  return 0
}
export -f node

for fault in pass assert server skip exit; do
  export RUNNER_TEMP="$tmp/$fault" FAULT=$fault
  mkdir "$RUNNER_TEMP"
  rc=0
  bash "$root/scripts/ci-e2e.sh" > "$fault.log" 2>&1 || rc=$?
  echo "$fault: exit $rc"
  if [[ "$fault" == pass ]]; then
    [[ $rc == 0 ]] || { cat "$fault.log"; exit 1; }
  else
    [[ $rc == 1 ]] || { cat "$fault.log"; exit 1; }
  fi
  [[ $(grep -c '^::group::Playwright E2E' "$fault.log") == 3 ]]
  case "$fault" in
    assert) grep -q '1 failed' "$fault.log"; grep -q 'webkit: 1 ' "$fault.log" ;;
    exit) grep -q 'injected exit 42' "$fault.log"; grep -q 'firefox: 1 ' "$fault.log" ;;
    server) grep -q 'config.webServer' "$fault.log" ;;
    skip) grep -q '1 skipped' "$fault.log" ;;
  esac
done
