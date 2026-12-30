#!/usr/bin/env bash
# deploy.sh — 容器化部署（生产侧唯一入口）。
#
# 由 CI 通过 SSH 强制命令调用，也可人工在服务器上执行。
#
#   deploy.sh stage  <tag>   拉镜像并记为待发布（不切换）
#   deploy.sh apply  <tag>   切换到这个 tag（迁移 + collectstatic + 重建容器 + 健康检查）
#   deploy.sh now    <tag>   stage + apply（忽略窗口）
#   deploy.sh tick           被 systemd timer 调用：有待发布且在窗口内就 apply
#   deploy.sh rollback       切回上一个 tag（不回滚数据库，见 --restore-db）
#   deploy.sh backup         独立数据库备份
#   deploy.sh status         打印当前状态
#
# 全局参数：--dry-run 只打印将执行什么；--force 忽略「已经是这个 tag」跳过。
#
# 为什么切换要卡窗口：本站在上课时段也在用，重建容器有 5–15 秒的不可用窗口。
# 与旧的 Release 更新器保持同一个口径（默认 01:00–03:00 Asia/Shanghai）。
set -euo pipefail

APP_DIR="${CLUB_APP_DIR:-/opt/club}"
COMPOSE_FILE="$APP_DIR/docker-compose.yml"
ENV_FILE="$APP_DIR/.env"
RUN_DIR="$APP_DIR/run"
BACKUP_DIR="$APP_DIR/backups/db"
LOG_FILE="${CLUB_DEPLOY_LOG:-/var/log/club-deploy.log}"

IMAGE_REPO="${CLUB_IMAGE_REPO:-ghcr.io/nhyzcms/club-management-website}"
CONTAINER_NAME="club-app"
APPLIED_FILE="$RUN_DIR/applied-release"
PENDING_FILE="$RUN_DIR/pending-release"
FAILED_FILE="$RUN_DIR/failed-release"

KEEP_IMAGES="${CLUB_DEPLOY_KEEP_IMAGES:-3}"
KEEP_DUMPS="${CLUB_DEPLOY_KEEP_DUMPS:-5}"
HEALTH_TIMEOUT="${CLUB_DEPLOY_HEALTH_TIMEOUT:-90}"

DRY_RUN=0
FORCE=0
RESTORE_DB=""

# ── 参数解析 ────────────────────────────────────────────────────────────
ARGS=()
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --force) FORCE=1 ;;
    --restore-db=*) RESTORE_DB="${arg#*=}" ;;
    -h|--help) sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) ARGS+=("$arg") ;;
  esac
done
set -- ${ARGS[@]+"${ARGS[@]}"}
CMD="${1:-status}"
shift || true

# ── 基础工具 ────────────────────────────────────────────────────────────
log() {
  local line
  line="$(printf '[%s] %s' "$(date -Is)" "$*")"
  printf '%s\n' "$line" >&2
  (printf '%s\n' "$line" >>"$LOG_FILE") 2>/dev/null || true
}

die() { log "ERROR: $*"; exit 1; }

run() {
  if [ "$DRY_RUN" = "1" ]; then
    log "[dry-run] $*"
  else
    log "+ $*"
    "$@"
  fi
}

env_get() {
  # 从 .env 里取一个键（不 source，避免键值里的空格/引号把当前 shell 打乱）
  local key="$1" default="${2:-}"
  if [ -f "$ENV_FILE" ]; then
    local value
    value="$(grep -E "^${key}=" "$ENV_FILE" | tail -1 | cut -d= -f2- || true)"
    value="${value%\"}"; value="${value#\"}"
    value="${value%\'}"; value="${value#\'}"
    if [ -n "$value" ]; then printf '%s' "$value"; return; fi
  fi
  printf '%s' "$default"
}

tag_ok() {
  # 只接受我们自己的两种标签形态：sha-<40位小写hex> 或 sha-<前7~40位>
  [[ "$1" =~ ^sha-[0-9a-f]{7,40}$ ]]
}

# ── 状态读写 ────────────────────────────────────────────────────────────
read_applied() {
  # applied-release 是 key=value 文本；兼容旧更新器只写了一行 sha 的格式
  APPLIED_TAG=""; APPLIED_SHA=""; APPLIED_AT=""; APPLIED_PREV=""
  [ -f "$APPLIED_FILE" ] || return 0
  while IFS='=' read -r k v; do
    case "$k" in
      tag) APPLIED_TAG="$v" ;;
      sha) APPLIED_SHA="$v" ;;
      applied_at) APPLIED_AT="$v" ;;
      previous) APPLIED_PREV="$v" ;;
      *) [ -n "$k" ] && [ -z "$APPLIED_SHA" ] && [ ${#k} -ge 7 ] && APPLIED_SHA="$k" ;;
    esac
  done <"$APPLIED_FILE"
}

write_applied() {
  local tag="$1" prev="$2"
  {
    printf 'tag=%s\n' "$tag"
    printf 'sha=%s\n' "${tag#sha-}"
    printf 'applied_at=%s\n' "$(date -Is)"
    printf 'previous=%s\n' "$prev"
  } >"$APPLIED_FILE.tmp"
  mv "$APPLIED_FILE.tmp" "$APPLIED_FILE"
}

read_pending() {
  PENDING_TAG=""; PENDING_SHA=""; PENDING_AT=""
  [ -f "$PENDING_FILE" ] || return 0
  while IFS='=' read -r k v; do
    case "$k" in
      tag) PENDING_TAG="$v" ;;
      sha) PENDING_SHA="$v" ;;
      staged_at) PENDING_AT="$v" ;;
    esac
  done <"$PENDING_FILE"
}

write_pending() {
  local tag="$1"
  {
    printf 'tag=%s\n' "$tag"
    printf 'sha=%s\n' "${tag#sha-}"
    printf 'staged_at=%s\n' "$(date -Is)"
  } >"$PENDING_FILE.tmp"
  mv "$PENDING_FILE.tmp" "$PENDING_FILE"
}

clear_pending_for() {
  read_pending
  if [ "$DRY_RUN" = "0" ] && [ "$PENDING_TAG" = "$1" ]; then rm -f "$PENDING_FILE"; fi
}

record_failed_release() {
  printf 'tag=%s\nupdated_at=%s\nstate=%s\n' "$1" "$(date -Is)" "$2" >"$FAILED_FILE.tmp"
  mv "$FAILED_FILE.tmp" "$FAILED_FILE"
}

# ── 窗口判定 ────────────────────────────────────────────────────────────
in_window() {
  local tz start end now s e
  tz="$(env_get CLUB_DEPLOY_TZ Asia/Shanghai)"
  start="$(env_get CLUB_DEPLOY_WINDOW_START 01:00)"
  end="$(env_get CLUB_DEPLOY_WINDOW_END 03:00)"
  now="$(TZ="$tz" date +%H%M)"
  s="$((10#${start/:/}))"
  e="$((10#${end/:/}))"
  now="$((10#$now))"
  if [ "$s" -le "$e" ]; then
    [ "$now" -ge "$s" ] && [ "$now" -lt "$e" ]
  else
    # 跨零点窗口，例如 23:00–02:00
    [ "$now" -ge "$s" ] || [ "$now" -lt "$e" ]
  fi
}

# ── 镜像 ────────────────────────────────────────────────────────────────
image_ref() { printf '%s:%s' "$IMAGE_REPO" "$1"; }

image_present() {
  docker image inspect "$(image_ref "$1")" >/dev/null 2>&1
}

ensure_image() {
  local tag="$1" attempts="${PULL_ATTEMPTS:-3}" attempt=1 delay="${PULL_RETRY_DELAY:-15}"
  if image_present "$tag"; then
    log "镜像已存在：$(image_ref "$tag")"
    return 0
  fi
  # GHCR 的层走 pkg-containers.githubusercontent.com，国内链路会中途断流
  # （dockerd: "Download failed, retrying (n/5): unexpected EOF"），整次 pull 因此失败。
  # 单次失败不代表镜像有问题，重跑通常能续上；别让一次断流把整次更新判死。
  while :; do
    if run timeout "${PULL_TIMEOUT:-1200}" docker pull "$(image_ref "$tag")"; then
      return 0
    fi
    if [ "$attempt" -ge "$attempts" ]; then
      die "拉取镜像失败（已试 ${attempt} 次）：$(image_ref "$tag")"
    fi
    log "⚠️ 第 ${attempt}/${attempts} 次拉取失败，${delay}s 后重试"
    sleep "$delay"
    attempt=$((attempt + 1))
    delay=$((delay * 2))
  done
}

# ── 备份 ────────────────────────────────────────────────────────────────
db_dump() {
  local tag="${1:-}" stamp file host port user pass name pattern retention offsite
  BACKUP_PIN_CREATED=""
  [ "$(env_get DB_ENGINE sqlite)" = "postgresql" ] || { log "非 PostgreSQL，跳过数据库备份"; return 0; }

  host="$(env_get DB_HOST 127.0.0.1)"
  # pgbouncer（6432）是 transaction 池模式，pg_dump 会失败——直连 PostgreSQL
  port="$(env_get CLUB_DEPLOY_DB_DUMP_PORT 5432)"
  user="$(env_get DB_USER club)"
  pass="$(env_get DB_PASSWORD "")"
  name="$(env_get DB_NAME club)"

  stamp="$(date +%Y%m%d-%H%M%S)"
  if [ -n "$tag" ]; then
    pattern=club
    retention="$KEEP_DUMPS"
  else
    pattern=daily
    retention=14
  fi
  file="$BACKUP_DIR/$pattern-$stamp.sql.gz"

  if [ "$DRY_RUN" = "1" ]; then
    log "[dry-run] pg_dump $name → $file"
    return 0
  fi

  mkdir -p "$BACKUP_DIR"
  log "备份数据库 → $file"
  if ! (umask 077; PGPASSWORD="$pass" pg_dump -h "$host" -p "$port" -U "$user" --no-owner --no-privileges "$name" | gzip -9 >"$file.tmp") \
      || ! gzip -t "$file.tmp"; then
    rm -f "$file.tmp"
    die "数据库备份失败，中止部署（不带着无备份的状态迁移）"
  fi
  mv "$file.tmp" "$file"
  log "备份完成：$(du -h "$file" | cut -f1)"

  ls -1t "$BACKUP_DIR"/"$pattern"-*.sql.gz 2>/dev/null | tail -n +"$((retention + 1))" | while read -r old; do
    log "清理旧备份：$old"
    rm -f "$old"
  done
  if [ -n "$tag" ]; then
    local pin="$BACKUP_DIR/pre-${tag}.sql.gz"
    if [ ! -f "$pin" ]; then
      ln "$file" "$pin"
      BACKUP_PIN_CREATED="$pin"
    fi
  else
    offsite="$(env_get CLUB_DEPLOY_OFFSITE_DIR)"
    if [ -n "$offsite" ]; then
      mountpoint -q -- "$offsite" || die "异机备份目录未挂载：$offsite（本机备份已保留）"
      local remote="$offsite/${file##*/}"
      if ! install -m 600 "$file" "$remote.tmp" || ! gzip -t "$remote.tmp" || ! mv "$remote.tmp" "$remote"; then
        rm -f "$remote.tmp"
        die "异机备份未完成（本机备份已保留）"
      fi
      log "异机备份完成：$remote"
    fi
  fi
}

restore_db() (
  local file="$1" current_tag="$2"
  [ -f "$file" ] || die "备份文件不存在：$file"
  [ "$(env_get DB_ENGINE sqlite)" = "postgresql" ] || die "数据库恢复仅支持 PostgreSQL"
  local host port user pass name sql snapshot image
  image="$(image_ref "$current_tag")"
  host="$(env_get DB_HOST 127.0.0.1)"
  port="$(env_get CLUB_DEPLOY_DB_DUMP_PORT 5432)"
  user="$(env_get DB_USER club)"
  pass="$(env_get DB_PASSWORD "")"
  name="$(env_get DB_NAME club)"
  log "恢复数据库 $file → $name（替换专用数据库的 public schema）"
  if [ "$DRY_RUN" = "1" ]; then
    log "[dry-run] 校验备份、停止应用、备份当前库并在单个事务中恢复"
    return 0
  fi
  # 先完整解压，避免读取压缩流中途失败时 psql 把已读入的部分提交。
  sql="$(mktemp "$RUN_DIR/restore.XXXXXXXX")" || die "无法创建临时恢复文件"
  trap 'rm -f -- "$sql"' EXIT
  gzip -dc -- "$file" >"$sql" || die "备份解压或完整性校验失败"
  [ -s "$sql" ] || die "备份为空"
  mkdir -p "$BACKUP_DIR"
  snapshot="$(mktemp "$BACKUP_DIR/pre-restore-$(date +%Y%m%d-%H%M%S)-XXXXXXXX")" || die "无法创建恢复前备份文件"
  trap 'rm -f -- "$sql" "$snapshot"' EXIT
  run env CLUB_IMAGE="$image" docker compose -f "$COMPOSE_FILE" stop app || die "无法停止待恢复的应用"
  if ! (PGPASSWORD="$pass" pg_dump -h "$host" -p "$port" -U "$user" --no-owner --no-privileges "$name" | gzip -9 >"$snapshot") ||
     ! gzip -t "$snapshot" || ! mv -- "$snapshot" "$snapshot.sql.gz"; then
    run env CLUB_IMAGE="$image" docker compose -f "$COMPOSE_FILE" start app || log "应用重启失败，请检查容器状态"
    die "恢复前备份失败，数据库恢复未开始"
  fi
  log "已保存恢复前备份：$snapshot.sql.gz"
  # 只支持项目的单一 public schema。删除和导入必须在同一事务内。
  if ! PGPASSWORD="$pass" psql -X -h "$host" -p "$port" -U "$user" -d "$name" -v ON_ERROR_STOP=1 --single-transaction \
    -c "$(cat <<'SQL'
    DO $check$
      BEGIN
        IF EXISTS (SELECT 1 FROM pg_namespace
                   WHERE nspname NOT IN ('public', 'information_schema')
                     AND nspname !~ '^pg_') THEN
          RAISE EXCEPTION 'restore requires a dedicated database with public as its only application schema';
        END IF;
      END
    $check$;
SQL
    )" \
    -c 'DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public; GRANT USAGE ON SCHEMA public TO PUBLIC;' \
    -f "$sql" -c "SELECT 'public.django_migrations'::regclass;" >/dev/null; then
    run env CLUB_IMAGE="$image" docker compose -f "$COMPOSE_FILE" start app || log "应用重启失败，请检查容器状态"
    die "数据库恢复失败，恢复事务未提交"
  fi
  log "数据库已恢复"
)

# ── 容器生命周期 ────────────────────────────────────────────────────────
one_shot() {
  # 用与运行时相同的镜像跑一次性命令（迁移 / collectstatic）
  local tag="$1"; shift
  local ref
  ref="$(image_ref "$tag")"
  run docker run --rm \
    --network host \
    --env-file "$ENV_FILE" \
    -v "$APP_DIR/.env:/app/.env:ro" \
    -v "$APP_DIR/data:/opt/club/data" \
    -v "$APP_DIR/staticfiles:/app/staticfiles" \
    -v "$RUN_DIR:/app/run" \
    "$ref" "$@"
}

compose_up() {
  local tag="$1"
  run env CLUB_IMAGE="$(image_ref "$tag")" docker compose -f "$COMPOSE_FILE" up -d --no-deps --force-recreate app
}

health_check() {
  local tag="$1" deadline status running_image expected_image commit
  if [ "$DRY_RUN" = "1" ]; then log "[dry-run] 等待健康检查"; return 0; fi
  expected_image="$(docker image inspect -f '{{.Id}}' "$(image_ref "$tag")")" || return 1
  log "等待容器健康检查（最多 ${HEALTH_TIMEOUT}s）"
  deadline=$((SECONDS + HEALTH_TIMEOUT))
  while [ "$SECONDS" -lt "$deadline" ]; do
    status="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$CONTAINER_NAME" 2>/dev/null || echo missing)"
    case "$status" in
      healthy)
        running_image="$(docker inspect -f '{{.Image}}' "$CONTAINER_NAME")" || return 1
        if [ "$running_image" != "$expected_image" ]; then
          log "容器运行镜像与目标 $tag 不一致"
          return 1
        fi
        # 前一版镜像可能还没有新版探活脚本。直接探测其 HTTP 响应。
        docker exec "$CONTAINER_NAME" python -c '
import http.client, json, os, socket
hosts = os.environ.get("ALLOWED_HOSTS", "").split(",")
host = next((h.strip().lstrip(".") for h in hosts if h.strip() not in ("", "*")), "localhost")
with socket.socket(socket.AF_UNIX) as conn:
    conn.settimeout(3)
    conn.connect("/app/run/gunicorn.sock")
    conn.sendall(f"GET /healthz/ HTTP/1.1\r\nHost: {host}\r\nX-Forwarded-Proto: https\r\nConnection: close\r\n\r\n".encode("ascii"))
    with http.client.HTTPResponse(conn) as response:
        response.begin()
        raise SystemExit(0 if response.status == 200 and json.loads(response.read(4096)) == {"status": "ok"} else 1)
' || return 1
        commit="$(docker exec "$CONTAINER_NAME" python -c 'import json; print(json.load(open("/app/build_info.json"))["commit"])')" || return 1
        [[ "$commit" =~ ^[0-9a-f]{40}$ && "$commit" == "${tag#sha-}"* ]] || return 1
        log "容器健康且提交匹配：$commit"
        return 0
        ;;
      unhealthy|exited|dead|missing) log "容器状态：$status"; return 1 ;;
    esac
    sleep 3
  done
  log "健康检查超时（最后状态：${status:-unknown}）"
  return 1
}

prune_images() {
  local keep="$1" tags
  # 只清理本仓库的 sha- 标签，别碰别的东西
  mapfile -t tags < <(docker image ls "$IMAGE_REPO" --format '{{.Tag}}' | grep -E '^sha-' || true)
  if [ "${#tags[@]}" -le "$KEEP_IMAGES" ]; then return 0; fi

  local -a sorted
  mapfile -t sorted < <(for t in "${tags[@]}"; do
      printf '%s %s\n' "$(docker image inspect "$(image_ref "$t")" --format '{{.Created}}' 2>/dev/null)" "$t"
    done | sort -r | awk '{print $2}')

  local i=0
  for t in "${sorted[@]}"; do
    i=$((i + 1))
    [ "$i" -le "$KEEP_IMAGES" ] && continue
    [ "$t" = "$keep" ] && continue
    log "清理旧镜像：$(image_ref "$t")"
    docker image rm "$(image_ref "$t")" >/dev/null 2>&1 || true
  done
}

# ── 动作 ────────────────────────────────────────────────────────────────
do_stage() {
  local tag="$1"
  tag_ok "$tag" || die "非法 tag：$tag（只接受 sha-<hex>）"
  read_applied
  if [ "$tag" = "$APPLIED_TAG" ] && [ "$FORCE" = "0" ]; then
    log "该 tag 已经在运行（$tag），stage 跳过"
    clear_pending_for "$tag"
    return 0
  fi
  ensure_image "$tag"
  if [ "$DRY_RUN" = "0" ]; then
    write_pending "$tag"
    log "已登记待发布：$tag（当前运行 ${APPLIED_TAG:-未知}）"
  else
    log "[dry-run] 将登记待发布：$tag（当前运行 ${APPLIED_TAG:-未知}）"
  fi
}

do_apply() {
  local tag="$1"
  tag_ok "$tag" || die "非法 tag：$tag"

  read_applied
  if [ "$tag" = "$APPLIED_TAG" ] && [ "$FORCE" = "0" ]; then
    log "该 tag 已经在运行（$tag），apply 跳过"
    clear_pending_for "$tag"
    return 0
  fi

  if [ "$DRY_RUN" = "0" ]; then
    # 先登记尝试并移出待发布队列。中途被杀也需要人工确认后重新 stage。
    record_failed_release "$tag" applying
    clear_pending_for "$tag"
  fi
  ensure_image "$tag"

  log "开始切换：${APPLIED_TAG:-无} → $tag"
  db_dump "$tag"

  log "执行数据库迁移"
  one_shot "$tag" migrate

  log "收集静态文件（nginx 直出 /static/）"
  one_shot "$tag" collectstatic

  log "重建应用容器"
  if ! compose_up "$tag" || ! health_check "$tag"; then
    log "新版本健康检查失败，回滚到 ${APPLIED_TAG:-上一个镜像}"
    if [ -n "$APPLIED_TAG" ] && compose_up "$APPLIED_TAG" && health_check "$APPLIED_TAG"; then
      record_failed_release "$tag" rolled_back
      die "部署失败，旧版本已通过健康检查"
    fi
    record_failed_release "$tag" rollback_failed
    die "部署失败，旧版本未通过恢复检查，请人工处理"
  fi

  if [ "$DRY_RUN" = "1" ]; then return 0; fi
  write_applied "$tag" "$APPLIED_TAG"
  if [ -n "$BACKUP_PIN_CREATED" ]; then rm -f "$BACKUP_PIN_CREATED"; fi
  rm -f "$FAILED_FILE"
  if ! docker exec "$CONTAINER_NAME" python /app/scripts/prune-static.py; then
    log "静态产物清理未执行或未完成；应用版本已通过健康检查"
  fi
  prune_images "$tag"
  log "✅ 部署完成：$tag（上一个：${APPLIED_TAG:-无}）"
}

do_tick() {
  read_pending
  if [ -z "$PENDING_TAG" ]; then
    return 0
  fi
  if in_window; then
    log "窗口内，应用待发布版本：$PENDING_TAG"
    do_apply "$PENDING_TAG"
  else
    log "窗口外，保留待发布版本：$PENDING_TAG（窗口 $(env_get CLUB_DEPLOY_WINDOW_START 01:00)–$(env_get CLUB_DEPLOY_WINDOW_END 03:00) $(env_get CLUB_DEPLOY_TZ Asia/Shanghai)）"
  fi
}

do_rollback() {
  read_applied
  local target="${1:-$APPLIED_PREV}"
  [ -n "$target" ] || die "没有可回滚的目标（applied-release 里没有 previous，也没有给参数）"
  tag_ok "$target" || die "非法 tag：$target"
  log "回滚：${APPLIED_TAG:-无} → $target"
  if [ -n "$RESTORE_DB" ]; then
    ensure_image "$target"
    restore_db "$RESTORE_DB" "${APPLIED_TAG:-$target}"
  fi
  log "注意：数据库迁移不会自动回退。schema 已前移时，仅回退代码可能需要配 --restore-db=<备份>"
  do_apply "$target"
}

do_status() {
  read_applied; read_pending
  printf '运行中:   %s\n' "${APPLIED_TAG:-（无记录）}"
  printf '提交:     %s\n' "${APPLIED_SHA:-（无记录）}"
  printf '应用时间: %s\n' "${APPLIED_AT:-（无记录）}"
  printf '上一版本: %s\n' "${APPLIED_PREV:-（无记录）}"
  printf '待发布:   %s\n' "${PENDING_TAG:-（无）}"
  if [ -f "$FAILED_FILE" ]; then printf '未完成:   %s\n' "$(tr '\n' ' ' <"$FAILED_FILE")"; fi
  if in_window; then printf '窗口:     当前在窗口内\n'; else printf '窗口:     当前在窗口外\n'; fi
  printf '容器:     %s\n' "$(docker inspect -f '{{.State.Status}} / {{if .State.Health}}{{.State.Health.Status}}{{else}}no-health{{end}}' "$CONTAINER_NAME" 2>/dev/null || echo '不存在')"
  printf '镜像:     %s\n' "$(docker inspect -f '{{.Config.Image}}' "$CONTAINER_NAME" 2>/dev/null || echo '-')"
}

# ── 主分派 ──────────────────────────────────────────────────────────────
if [ "$CMD" != "backup" ]; then
  command -v docker >/dev/null || die "未安装 docker"
  [ -f "$COMPOSE_FILE" ] || die "缺少 $COMPOSE_FILE（先跑 scripts/install-docker-host.sh）"
fi

case "$CMD" in
  stage|apply|now|tick|rollback|backup)
    mkdir -p "$RUN_DIR"
    exec 9>"$RUN_DIR/deploy.lock"
    if flock -n -E 75 9; then
      :
    else
      lock_status=$?
      if [ "$lock_status" = "75" ] && [ "$CMD" = "tick" ]; then exit 0; fi
      die "无法取得部署锁（退出码 $lock_status）"
    fi
    ;;
esac

case "$CMD" in
  stage)    do_stage "${1:?stage 需要 tag}" ;;
  apply)    do_apply "${1:?apply 需要 tag}" ;;
  now)      do_stage "${1:?now 需要 tag}" && do_apply "${1}" ;;
  tick)     do_tick ;;
  rollback) do_rollback "${1:-}" ;;
  backup)   db_dump ;;
  status)   do_status ;;
  *)        die "未知命令：$CMD（stage / apply / now / tick / rollback / backup / status）" ;;
esac
