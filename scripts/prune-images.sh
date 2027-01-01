#!/usr/bin/env bash
# prune-images.sh — 自动回收旧的应用容器镜像（只动本仓库的 sha-* / test-* 标签）。
#
# 用法：
#   sudo /opt/club/scripts/prune-images.sh [--dry-run] [--keep-sha N] [--keep-test N] [--verbose]
#
# 保留规则：
#   1. 任意容器（运行中 / 已退出）正在使用的镜像永远保留；
#   2. /opt/club/run 与 /opt/club-test/run 里 applied / previous / pending / failed
#      记录指向的镜像永远保留（回滚与待发布窗口）；
#   3. 其余标签按创建时间新→旧，分别保留最近 KEEP_SHA 个 sha-* 与 KEEP_TEST 个 test-*；
#   4. 只删除仓库 IMAGE_REPO 的 sha-* / test-* 标签，其它仓库与 :latest 不碰。
#
# 环境变量：CLUB_IMAGE_REPO / CLUB_IMAGE_PRUNE_KEEP_SHA / CLUB_IMAGE_PRUNE_KEEP_TEST /
#           CLUB_IMAGE_PRUNE_STATE_DIRS（空格分隔的 run 目录）/ CLUB_IMAGE_PRUNE_LOCK。
set -euo pipefail

IMAGE_REPO="${CLUB_IMAGE_REPO:-ghcr.io/nhyzcms/club-management-website}"
KEEP_SHA="${CLUB_IMAGE_PRUNE_KEEP_SHA:-3}"
KEEP_TEST="${CLUB_IMAGE_PRUNE_KEEP_TEST:-2}"
STATE_DIRS="${CLUB_IMAGE_PRUNE_STATE_DIRS:-/opt/club/run /opt/club-test/run}"
LOCK_FILE="${CLUB_IMAGE_PRUNE_LOCK:-/run/lock/club-image-prune.lock}"
DRY_RUN=0
VERBOSE=0

say() { printf '[prune-images] %s\n' "$*"; }
warn() { printf '[prune-images] WARNING: %s\n' "$*" >&2; }
die() { printf '[prune-images] ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
  sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --verbose|-v) VERBOSE=1 ;;
    --keep-sha) KEEP_SHA="${2:?--keep-sha 需要数字}"; shift ;;
    --keep-test) KEEP_TEST="${2:?--keep-test 需要数字}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知参数：$1（--help 查看用法）" ;;
  esac
  shift
done

[[ "$KEEP_SHA" =~ ^[1-9][0-9]*$ ]] || die "--keep-sha 必须是正整数：$KEEP_SHA"
[[ "$KEEP_TEST" =~ ^[1-9][0-9]*$ ]] || die "--keep-test 必须是正整数：$KEEP_TEST"

command -v docker >/dev/null 2>&1 || die "未找到 docker"

# 同一时间只允许一个实例；锁不可写时退回 /tmp。
if ! mkdir -p "$(dirname "$LOCK_FILE")" 2>/dev/null || [ ! -w "$(dirname "$LOCK_FILE")" ]; then
  LOCK_FILE="/tmp/club-image-prune.lock"
fi
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  say "已有 prune-images 实例在运行，跳过"
  exit 0
fi

CTR_BIN="$(command -v ctr 2>/dev/null || true)"
if [ -z "$CTR_BIN" ] && [ -x /usr/bin/ctr ]; then CTR_BIN=/usr/bin/ctr; fi

declare -A CTR_REFS=()
if [ -n "$CTR_BIN" ]; then
  while IFS= read -r ref; do
    [ -n "$ref" ] && CTR_REFS["$ref"]=1
  done < <("$CTR_BIN" -n moby images ls -q 2>/dev/null || true)
fi

list_repo_tags() {
  {
    # 普通 Docker 存储（overlay2 / devicemapper 等）
    docker image ls "$IMAGE_REPO" --format '{{.Tag}}' 2>/dev/null || true
    # Docker 26 + containerd image store 下，docker image ls 列不出 OCI index 镜像，
    # 但 ctr -n moby 能看到；这一步需要 root（systemd 以 root 运行）。
    for ref in "${!CTR_REFS[@]}"; do
      case "$ref" in
        "$IMAGE_REPO":*) printf '%s\n' "${ref#"$IMAGE_REPO":}" ;;
      esac
    done
  } | grep -E '^(sha|test)-[0-9a-f]{7,40}$' | sort -u || true
}

# containerd image store 下必须用 ctr 删，docker rmi 会残留 ctr refs / snapshots；
# 普通 Docker 存储仍走 docker image rm。
remove_image() {
  local ref="$1" out
  if [ -n "${CTR_REFS[$ref]:-}" ]; then
    if out="$("$CTR_BIN" -n moby images rm "$ref" 2>&1)"; then return 0; fi
    printf '%s\n' "$out"
    return 1
  fi
  if out="$(docker image rm "$ref" 2>&1)"; then return 0; fi
  printf '%s\n' "$out"
  return 1
}

declare -A CREATED=()
declare -A IMAGE_ID=()
declare -A SIZE=()
mapfile -t tags < <(list_repo_tags)
if [ "${#tags[@]}" -eq 0 ]; then
  say "未发现 ${IMAGE_REPO} 的 sha-*/test-* 标签"
  exit 0
fi

candidates=()
for tag in "${tags[@]}"; do
  ref="$IMAGE_REPO:$tag"
  created="$(docker image inspect "$ref" --format '{{.Created}}' 2>/dev/null || true)"
  if [ -z "$created" ]; then
    warn "跳过无法 inspect 的镜像：$ref"
    continue
  fi
  candidates+=("$tag")
  CREATED["$tag"]="$created"
  IMAGE_ID["$tag"]="$(docker image inspect "$ref" --format '{{.Id}}' 2>/dev/null || true)"
  SIZE["$tag"]="$(docker image inspect "$ref" --format '{{.Size}}' 2>/dev/null || true)"
done
if [ "${#candidates[@]}" -eq 0 ]; then
  say "没有可处理的镜像"
  exit 0
fi

# 永远保留：任意容器（含已停止的）正在使用的镜像 ID。
declare -A PROTECTED_IDS=()
mapfile -t container_ids < <(docker ps -aq 2>/dev/null || true)
if [ "${#container_ids[@]}" -gt 0 ]; then
  while IFS= read -r id; do
    [ -n "$id" ] && PROTECTED_IDS["$id"]=1
  done < <(docker inspect --format '{{.Image}}' "${container_ids[@]}" 2>/dev/null || true)
fi

# 永远保留：状态文件里的 tag（tag / previous / 旧单行格式）。
declare -A PROTECTED_TAGS=()
for dir in $STATE_DIRS; do
  for file in applied-release pending-release failed-release; do
    path="$dir/$file"
    [ -f "$path" ] || continue
    while IFS= read -r tag; do
      [ -n "$tag" ] && PROTECTED_TAGS["$tag"]=1
    done < <(awk -F= '
      $1 == "tag" || $1 == "previous" { print $2; next }
      NF == 1 && $0 ~ /^sha-[0-9a-f]{7,40}$/ { print $0 }
    ' "$path" 2>/dev/null || true)
  done
done

# 每个前缀按创建时间新→旧排序；ISO 8601 时间戳可直接字符串排序。
mapfile -t ordered < <(
  for tag in "${candidates[@]}"; do
    printf '%s %s\n' "${CREATED[$tag]}" "$tag"
  done | sort -r
)

declare -A SEEN=()
kept=0
removed=0
failed=0
removed_bytes=0

for line in "${ordered[@]}"; do
  tag="${line#* }"
  prefix="${tag%%-*}"
  case "$prefix" in
    sha) limit="$KEEP_SHA" ;;
    test) limit="$KEEP_TEST" ;;
    *) continue ;;
  esac
  SEEN["$prefix"]=$(( ${SEEN[$prefix]:-0} + 1 ))
  seen="${SEEN[$prefix]}"
  ref="$IMAGE_REPO:$tag"
  id="${IMAGE_ID[$tag]:-}"

  if [ "$seen" -le "$limit" ]; then
    kept=$((kept + 1))
    [ "$VERBOSE" = 1 ] && say "保留（新）：$tag"
    continue
  fi
  if [ -n "${PROTECTED_TAGS[$tag]:-}" ]; then
    kept=$((kept + 1))
    say "保留（状态记录保护）：$tag"
    continue
  fi
  if [ -n "$id" ] && [ -n "${PROTECTED_IDS[$id]:-}" ]; then
    kept=$((kept + 1))
    say "保留（容器使用中）：$tag"
    continue
  fi

  size="${SIZE[$tag]:-0}"
  if [ "$DRY_RUN" = 1 ]; then
    say "[dry-run] 将删除：$ref"
    removed=$((removed + 1))
    removed_bytes=$((removed_bytes + size))
    continue
  fi

  if err="$(remove_image "$ref" 2>&1)"; then
    say "已删除：$ref"
    removed=$((removed + 1))
    removed_bytes=$((removed_bytes + size))
  else
    warn "删除失败：$ref：$(printf '%s' "$err" | tr '\n' ' ' | cut -c1-200)"
    failed=$((failed + 1))
  fi
done

size_text="$(awk -v b="$removed_bytes" 'BEGIN { printf "%.1f MiB", b / 1048576 }')"
if [ "$DRY_RUN" = 1 ]; then
  say "预览完成：候选 ${#candidates[@]} 个，保留 $kept 个，将删除 $removed 个（约 $size_text）"
else
  say "完成：候选 ${#candidates[@]} 个，保留 $kept 个，已删除 $removed 个（约 $size_text 逻辑大小，未去重）"
fi
[ "$failed" -eq 0 ] || exit 1
