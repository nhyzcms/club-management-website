#!/usr/bin/env bash
# test 环境部署脚本（在 /opt/club-test 下以 clubdeploy 身份运行）。
#
#   deploy.sh deploy <tag>   # 拉镜像 → migrate → collectstatic → 起容器 → 探活（失败自动回滚）
#   deploy.sh status         # 当前镜像 / 容器状态 / 探活
#   deploy.sh logs           # 跟 web 日志
#   deploy.sh down           # 停栈（数据保留）
#
# tag 由 CI 传入（test-<sha12>），也接受 sha-<sha> / vX.Y.Z 便于人工验证。
# 唯一真源是 /opt/club-test/.last-good：部署成功才写，回滚读它。
set -euo pipefail

ROOT="${TEST_ROOT:-/opt/club-test}"
COMPOSE="$ROOT/docker-compose.yml"
ENV_FILE="$ROOT/.env"
LAST_GOOD="$ROOT/.last-good"
IMAGE_REPO="${IMAGE_REPO:-ghcr.io/nhyzcms/club-management-website}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:18003/healthz/}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-180}"

log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*"; }
die() { printf '[%s] ❌ %s\n' "$(date '+%F %T')" "$*" >&2; exit 1; }

[ -f "$COMPOSE" ] || die "缺少 $COMPOSE（应由 CI 的 sync 步骤写入）"
[ -f "$ENV_FILE" ] || die "缺少 $ENV_FILE（先按 README 生成）"

compose() { docker compose -f "$COMPOSE" "$@"; }

health() {
  # curl -f 仍接受 302。仅接受本站 /healthz/ 返回的 200 和单字段 JSON。
  local response pattern='^[[:space:]]*\{[[:space:]]*"status"[[:space:]]*:[[:space:]]*"ok"[[:space:]]*\}[[:space:]]*$'
  response="$(curl -fsS --max-time 3 --max-filesize 4096 -w '\n%{http_code}' "$HEALTH_URL" 2>/dev/null)" || return 1
  [[ ${response##*$'\n'} == 200 && ${response%$'\n'*} =~ $pattern ]]
}

wait_health() {
  local waited=0
  while [ "$waited" -lt "$HEALTH_TIMEOUT" ]; do
    if health; then
      log "探活通过（${waited}s）"
      return 0
    fi
    sleep 3
    waited=$((waited + 3))
  done
  return 1
}

# GHCR 的层文件走 pkg-containers.githubusercontent.com，这条链路在国内经常被中途掐断，
# dockerd 会打「Download failed, retrying (n/5): unexpected EOF」，重试到上限整次失败——
# 表现出来就是拉十几分钟后超时。单次失败不代表镜像有问题：docker 按层记账，
# 已经下完的层下一轮直接跳过，所以重试一定是往前走的。
#
# 原来的「3 次 × 900s」太慢太钝：一轮挂住就要等满 15 分钟，最坏 45 分钟，
# 把 workflow 的 timeout-minutes: 60 吃掉一大半；被超时杀掉时环境还停在半更新状态。
# 改成「多轮 × 短超时 + 总预算」：单轮 5 分钟没进展就换下一轮，
# 总耗时超过 PULL_BUDGET（默认 40 分钟）才判死。
pull_web() {
  local attempts="${PULL_ATTEMPTS:-12}" attempt=1 delay="${PULL_RETRY_DELAY:-15}"
  local budget="${PULL_BUDGET:-2400}" start
  start="$(date +%s)"
  while :; do
    # compose 是 shell 函数，timeout 不能直接执行函数——必须写全 docker compose。
    if timeout "${PULL_TIMEOUT:-300}" docker compose -f "$COMPOSE" pull web; then
      return 0
    fi
    local elapsed=$(( $(date +%s) - start ))
    if [ "$attempt" -ge "$attempts" ] || [ "$elapsed" -ge "$budget" ]; then
      die "拉取镜像失败（${attempt} 轮 / ${elapsed}s，已达重试上限或总预算）。持续断流时可用 SKIP_PULL=1 配合 crane/skopeo 预置镜像"
    fi
    log "⚠️ 第 ${attempt}/${attempts} 次拉取失败（已用 ${elapsed}/${budget}s），${delay}s 后重试"
    sleep "$delay"
    attempt=$((attempt + 1))
    delay=$((delay * 2))
    [ "$delay" -gt 120 ] && delay=120
  done
}

cmd_deploy() {
  local tag="${1:?用法: deploy.sh deploy <tag>}"
  # 只接受可预期的三类 tag，避免把任意字符串拼进镜像引用。
  [[ "$tag" =~ ^(test|sha)-[0-9a-f]{7,40}$ || "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] \
    || die "非法镜像 tag：$tag"

  local prev=""
  if [ -f "$LAST_GOOD" ]; then prev="$(cat "$LAST_GOOD")"; fi

  export CLUB_TEST_IMAGE="$IMAGE_REPO:$tag"
  log "部署 $CLUB_TEST_IMAGE（上一版：${prev:-无}）"

  log "拉取镜像（GHCR 可能较慢；实测首次 472MB 约 12 分钟，上限给 30 分钟）"
  if [ "${SKIP_PULL:-0}" = "1" ]; then
    # 应急通道：Docker 的 GHCR 代理隧道不稳时，先用 crane/skopeo 把镜像落到
    # 本地，再 SKIP_PULL=1 重跑。正常 CI 路径不设这个变量，行为不变。
    log "SKIP_PULL=1：跳过拉取，使用本地已有镜像"
  else
    pull_web
  fi

  log "数据库迁移"
  compose run --rm web migrate

  log "收集静态文件"
  compose run --rm web collectstatic --noinput

  log "启动容器"
  compose up -d --remove-orphans

  if wait_health; then
    printf '%s\n' "$tag" > "$LAST_GOOD"
    log "✅ 部署成功：$tag"
    log "   入口：http://<公网 IP>:52603/（HTTP Basic）"
    return 0
  fi

  log "❌ 健康检查失败（${HEALTH_TIMEOUT}s），web 日志尾部："
  compose logs --tail 80 web || true
  if [ -n "$prev" ] && [ "$prev" != "$tag" ]; then
    log "尝试回滚到 $prev"
    export CLUB_TEST_IMAGE="$IMAGE_REPO:$prev"
    compose up -d --remove-orphans || true
  fi
  die "部署失败"
}

cmd_status() {
  echo "=== 当前部署 ==="
  echo "  last-good: $(cat "$LAST_GOOD" 2>/dev/null || echo '（尚无成功部署记录）')"
  echo "=== 容器 ==="
  compose ps || true
  echo "=== 探活 ==="
  if health; then echo "  $HEALTH_URL → 200"; else die "$HEALTH_URL → 探活失败"; fi
}

cmd_logs() { compose logs -f --tail 100 web; }
cmd_down() { compose down --remove-orphans; log "已停止（数据保留）"; }

case "${1:-status}" in
  deploy) shift; cmd_deploy "$@" ;;
  status) shift; cmd_status ;;
  logs)   shift; cmd_logs ;;
  down)   shift; cmd_down ;;
  *) echo "用法: $0 {deploy <tag>|status|logs|down}" >&2; exit 2 ;;
esac
