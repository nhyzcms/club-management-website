#!/usr/bin/env bash
# E2E 专用服务编排（Playwright webServer 调用）：
#   独立 SQLite 或执行器创建的 PostgreSQL → migrate → seed_e2e → Django runserver。
# Django 直接托管 frontend/dist（SPA / API / media 同源）。
set -euo pipefail
cd "$(dirname "$0")/.."

# 审计 H-6 起 DJANGO_DEBUG 缺省为 0（生产安全），但 E2E 是本地测试服务器：
# 显式开 DEBUG，才有静态文件 / media 直出与 seed_e2e 的既有行为。
export DJANGO_DEBUG=1
export PYTHON_DOTENV_DISABLED=1 DJANGO_SETTINGS_MODULE=config.settings REDIS_URL=""
reject_target() {
  echo "拒绝初始化非隔离的 E2E 目标" >&2
  exit 2
}
port="${CLUB_E2E_PORT:-8010}"
[[ "$port" =~ ^[1-9][0-9]{3,4}$ ]] && (( port >= 1024 && port <= 65535 )) || reject_target
case "${DB_ENGINE:-sqlite}" in
  sqlite)
    if [[ -n "${CLUB_E2E_PORT:-}" ]]; then
      # 动态回归只允许执行器创建的空目录，不删除外部指定的文件。
      [[ -n "${CLUB_DATA_DIR:-}" && "${DJANGO_DB_FILE:-}" == "$CLUB_DATA_DIR/test.sqlite3" ]] || reject_target
      [[ ! -e "$DJANGO_DB_FILE" && ! -L "$DJANGO_DB_FILE" ]] || reject_target
    else
      [[ -z "${DJANGO_DB_FILE:-}" && -z "${CLUB_DATA_DIR:-}" && -z "${DB_HOST:-}" && -z "${DB_NAME:-}" ]] || reject_target
      [[ ! -L run ]] || reject_target
      export DJANGO_DB_FILE=run/e2e.sqlite3
    fi
    ;;
  postgresql)
    # 必须先确认本地临时容器的标签、用户和端口映射，才允许执行任何 Django 命令。
    [[ -z "${DOCKER_HOST:-}" && -z "${DJANGO_DB_FILE:-}" && -n "${CLUB_E2E_PORT:-}" ]] || reject_target
    [[ "${DB_NAME:-}" =~ ^club_test_[0-9a-f]{16}$ && "${DB_USER:-}" == "$DB_NAME" ]] || reject_target
    [[ "${DB_HOST:-}" == 127.0.0.1 && "${DB_PORT:-}" =~ ^[1-9][0-9]{3,4}$ ]] || reject_target
    [[ "$(docker inspect --format '{{index .Config.Labels "club.disposable"}}' "$DB_NAME")" == "$DB_NAME" ]] || reject_target
    [[ "$(docker port "$DB_NAME" 5432/tcp)" == "127.0.0.1:$DB_PORT" ]] || reject_target
    ;;
  *) reject_target ;;
esac
if [ ! -f frontend/dist/index.html ]; then
  echo "缺少前端构建产物：请先 cd frontend && npm run build" >&2
  exit 1
fi
if [[ -z "${CLUB_E2E_PORT:-}" ]]; then
  mkdir -p run
  rm -f -- run/e2e.sqlite3
fi
# E2E 关闭「陌生设备二次验证」：seed 账号带安全问题，否则 API 登录只拿到 202 挑战、
# storageState 无会话，全部登录态用例会级联失败。挑战流程本身由单测覆盖。
export LOGIN_CHALLENGE=0

uv run python manage.py migrate --noinput
uv run python manage.py seed_e2e
# E2E 没有部署环境的定时任务。只消费本轮的全景切片队列，随 runserver 一起退出。
exec uv run python - "$port" <<'PY'
import sys
from threading import Thread
from time import sleep

import django
from django.conf import settings
from django.core.management import call_command
from django.db import close_old_connections

# 仅临时 SQLite：并行的已读请求先取得写锁，避免读事务升级时直接报 database is locked。
database = settings.DATABASES["default"]
if database["ENGINE"] == "django.db.backends.sqlite3":
    database.setdefault("OPTIONS", {}).update(transaction_mode="IMMEDIATE", timeout=15)
django.setup()
from about.services import process_next_panorama


def tile_panoramas():
    while True:
        sleep(1)
        close_old_connections()
        process_next_panorama()


Thread(target=tile_panoramas, daemon=True).start()
call_command("runserver", "127.0.0.1:" + sys.argv[1], use_reloader=False)
PY
