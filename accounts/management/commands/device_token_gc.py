"""设备令牌未激活回收（2026-12-25）——手动 / 补跑入口。

平时靠惰性触发：``accounts.device_token.maybe_purge_unactivated()`` 挂在发号
路径上，每小时最多一批（500 行）。这个命令用于上线后一次性清存量、或需要
立刻回收时手动跑。

用法::

    uv run python manage.py device_token_gc                 # 回收一批
    uv run python manage.py device_token_gc --all           # 循环分批直到清空
    uv run python manage.py device_token_gc --dry-run       # 只看会删多少行
    uv run python manage.py device_token_gc --backfill-used --all
        # 先把「被登录会话 / 设备记录引用过」的令牌标成已激活（避免误删存量里
        # 真被用过的台账），再清未激活的

规则：``last_seen_at IS NULL``（签发后 1 小时内没被带回来过）且
``revoked_at IS NULL``（封禁台账保留）→ 删除。
"""
from __future__ import annotations

from django.core.management.base import BaseCommand
from django.utils import timezone

from accounts import device_token
from accounts.models import AccountDevice, DeviceToken, UserSession


class Command(BaseCommand):
    help = "回收签发后未被使用过（未激活）的设备令牌台账行。"

    def add_arguments(self, parser):
        parser.add_argument(
            "--hours", type=int, default=1,
            help="签发超过多少小时仍未被使用即回收（默认 1）。",
        )
        parser.add_argument("--batch", type=int, default=device_token.GC_BATCH,
                            help="单批最多删除行数（默认 500）。")
        parser.add_argument("--all", action="store_true",
                            help="循环分批删除，直到没有可回收的行。")
        parser.add_argument("--dry-run", action="store_true",
                            help="只统计不删除。")
        parser.add_argument("--backfill-used", action="store_true",
                            help="先把被 UserSession / AccountDevice 引用过的令牌标成已激活。")

    def handle(self, *args, **options):
        now = timezone.now()
        ttl_seconds = max(1, int(options["hours"])) * 3600

        if options["backfill_used"]:
            used_ids = set(
                UserSession.objects.exclude(device_id="").values_list("device_id", flat=True)
            ) | set(
                AccountDevice.objects.exclude(device_id="").values_list("device_id", flat=True)
            )
            qs = DeviceToken.objects.filter(
                token_id__in=used_ids, last_seen_at__isnull=True
            )
            count = qs.count()
            if options["dry_run"]:
                self.stdout.write(f"[dry-run] 将回填 last_seen_at：{count} 行")
            else:
                qs.update(last_seen_at=now)
                self.stdout.write(f"已回填 last_seen_at：{count} 行")

        if options["dry_run"]:
            from datetime import timedelta

            cutoff = now - timedelta(seconds=ttl_seconds)
            remaining = DeviceToken.objects.filter(
                last_seen_at__isnull=True,
                revoked_at__isnull=True,
                issued_at__lt=cutoff,
            ).count()
            self.stdout.write(f"[dry-run] 可回收未激活令牌：{remaining} 行")
            return

        total = 0
        while True:
            removed = device_token.purge_unactivated(
                now=now, batch=int(options["batch"]), ttl_seconds=ttl_seconds
            )
            total += removed
            if not removed or not options["all"]:
                break

        if total:
            self.stdout.write(self.style.SUCCESS(f"已回收未激活令牌：{total} 行"))
        else:
            self.stdout.write("没有可回收的未激活令牌。")
