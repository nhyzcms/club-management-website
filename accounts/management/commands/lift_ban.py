"""解除风控封禁（ADR-0053）——服务器侧应急通道。

用法：

    uv run python manage.py lift_ban 203.0.113.7/32
    uv run python manage.py lift_ban 203.0.113.7     # 自动补 /32
    uv run python manage.py lift_ban all             # 全部解除

**后台动作与这个命令都会清缓存**：只改数据库不清缓存 = 看起来解了、实际还在拦。
"""
from __future__ import annotations

import ipaddress

from django.core.management.base import BaseCommand

from accounts import risk


class Command(BaseCommand):
    help = "解除指定网段（或全部）的风控封禁。"

    def add_arguments(self, parser):
        parser.add_argument("prefix", help="网段（1.2.3.4 / 1.2.3.4/32 / 2001:db8::/64）或 all")

    def handle(self, *args, **options):
        raw = (options["prefix"] or "").strip()
        if raw != "all":
            if "/" not in raw:
                try:
                    addr = ipaddress.ip_address(raw)
                except ValueError:
                    self.stderr.write(f"不是合法 IP / 网段：{raw}")
                    return
                raw = str(ipaddress.ip_network(f"{addr}/{'32' if addr.version == 4 else '64'}", strict=False))
        count = risk.lift(raw)
        if count:
            self.stdout.write(self.style.SUCCESS(f"已解除 {count} 条封禁：{raw}"))
        else:
            self.stdout.write(f"没有生效中的封禁：{raw}")
