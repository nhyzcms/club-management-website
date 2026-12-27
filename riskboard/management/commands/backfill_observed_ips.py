"""把缓存中现存的观察情报回填到「IP 情报」表（上线新页面时一次性补历史）。"""
from django.core.management.base import BaseCommand

from accounts import observe_intel
from riskboard.intel_store import record_observation
from riskboard.models import ObservedIP


class Command(BaseCommand):
    help = "把缓存中现存的 ipchaxun 观察情报回填到「IP 情报」表（幂等：已有的 IP 跳过，不覆盖）"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="只统计不写入")

    def handle(self, *args, **options):
        items = observe_intel.iter_cached_intel()
        created = skipped = 0
        for suffix, intel in items:
            ip = str(intel.get("ip") or suffix.split("/", 1)[0]).strip()
            if not ip or ObservedIP.objects.filter(ip=ip).exists():
                skipped += 1
                continue
            if options["dry_run"]:
                created += 1
                continue
            prefix = suffix if "/" in suffix else ""
            record_observation(
                ip, intel, source=ObservedIP.SOURCE_BACKFILL, prefix=prefix,
                seen_at=intel.get("fetched_at"), only_create=True,
            )
            if ObservedIP.objects.filter(ip=ip).exists():
                created += 1
            else:
                skipped += 1
        note = "（dry-run，未写入）" if options["dry_run"] else ""
        self.stdout.write(f"缓存情报 {len(items)} 条：回填 {created}，跳过 {skipped}{note}")
