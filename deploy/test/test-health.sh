#!/usr/bin/env bash
# 在临时目录用替身验证真实部署入口，禁止接触宿主 Docker 或网络。
set -euo pipefail
cd "$(dirname "$0")"
export TEST_ROOT
TEST_ROOT=$(mktemp -d)
trap 'rm -f "$TEST_ROOT/docker-compose.yml" "$TEST_ROOT/.env" "$TEST_ROOT/.last-good"; rmdir "$TEST_ROOT"' EXIT
touch "$TEST_ROOT/docker-compose.yml" "$TEST_ROOT/.env"
export SKIP_PULL=1 HEALTH_TIMEOUT=1
docker() { return 0; }
sleep() { return 0; }
curl() {
  [[ "$1" == -fsS && "$*" == *'%{http_code}'* ]] || return 2
  printf '%s\n%s' "$BODY" "$CODE"
  return "$RC"
}
export -f docker sleep curl
export CODE=200 BODY='{"status": "ok"}' RC=0
bash scripts/deploy.sh deploy test-1234567
reject() {
  if CODE="$1" BODY="$2" RC="$3" bash scripts/deploy.sh deploy test-7654321; then
    echo "错误接受 HTTP $1 / $2 / curl $3" >&2
    exit 1
  fi
  [[ $(cat "$TEST_ROOT/.last-good") == test-1234567 ]]
}
reject 302 "$BODY" 0
reject 500 "$BODY" 22
reject 200 "$BODY" 28
reject 200 '{"status":"down"}' 0
reject 200 '<html>ok</html>' 0
reject 200 '' 0
reject 200 '{"status":"ok","status":"down"}' 0
echo '探活回归通过'
