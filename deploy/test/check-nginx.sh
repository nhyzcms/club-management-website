#!/usr/bin/env bash
# 静态校验 test 环境的 nginx server 块，防止「Host 丢端口」这类事故复发。
#
# 背景（2026-12-13）：52603 改 https 后，`proxy_set_header Host $host;` 把端口丢了，
# Django 推导出的 origin 是 https://8.153.145.175，与浏览器发的
# https://8.153.145.175:52603 不相等 → 所有 POST 被 CSRF 拒绝（登录、退出、保存配置）。
#
# 用法：
#   sudo ./check-nginx.sh [配置文件路径]     # 默认 /etc/nginx/conf.d/club-test.conf
set -euo pipefail

CONF="${1:-/etc/nginx/conf.d/club-test.conf}"
fail() { echo "FAIL: $*" >&2; exit 1; }

[ -f "$CONF" ] || fail "$CONF 不存在"

if ! grep -qE '^[[:space:]]*proxy_set_header[[:space:]]+Host[[:space:]]+\$http_host;' "$CONF"; then
  fail "$CONF 的 Host 不是 \$http_host：\$host 会丢端口，所有 POST 会被 CSRF 拒绝（403）"
fi

if grep -qE '^[[:space:]]*proxy_set_header[[:space:]]+Host[[:space:]]+\$host;' "$CONF"; then
  fail "$CONF 仍有 proxy_set_header Host \$host;（丢端口）"
fi

grep -qE '^[[:space:]]*proxy_set_header[[:space:]]+X-Forwarded-Proto[[:space:]]+\$scheme;' "$CONF" \
  || fail "$CONF 缺少 X-Forwarded-Proto \$scheme（Django 会认不出 HTTPS）"

grep -qE '^[[:space:]]*proxy_set_header[[:space:]]+X-Forwarded-For[[:space:]]+' "$CONF" \
  || fail "$CONF 缺少 X-Forwarded-For"

echo "OK: $CONF 的 Host / X-Forwarded-Proto / X-Forwarded-For 转发正常"
