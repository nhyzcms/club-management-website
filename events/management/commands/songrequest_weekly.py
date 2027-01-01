"""按上海时区的 ISO 周结算所有待发送的队列周报。"""
from __future__ import annotations

import json
import logging

from django.core.management.base import BaseCommand, CommandError

from events.modules.songrequest import queue, queue_report
from events.modules.songrequest.models import SongSeason
from events.modules.songrequest.timeutils import song_today

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "补水、保存每周自动快照，并结算所有已结束的点歌周报"

    def add_arguments(self, parser):
        parser.add_argument("--season-id", type=int, help="只处理指定学期")
        parser.add_argument("--dry-run", action="store_true", help="只列出待处理报告")
        parser.add_argument("--skip-snapshot", action="store_true", help="跳过本周的自动快照")

    def handle(self, *args, **options):
        season_id = options["season_id"]
        if season_id is not None:
            seasons = SongSeason.objects.filter(pk=season_id)
            if not seasons.exists():
                raise CommandError(f"学期不存在：{season_id}")
        else:
            seasons = SongSeason.objects.exclude(status=SongSeason.STATUS_DRAFT)

        today = song_today()
        failures = 0
        for season in seasons.iterator():
            pending = queue_report.pending_finished_weeks(season, today=today)
            summary = {"season": season.name, "pending_reports": len(pending)}
            if options["dry_run"]:
                self.stdout.write(json.dumps(summary | {"dry_run": True}, ensure_ascii=False))
                continue
            if season.status == SongSeason.STATUS_ACTIVE:
                try:
                    summary["refilled"] = len(queue.refill(season))
                    if not options["skip_snapshot"]:
                        snapshot = queue_report.weekly_snapshot(season)
                        if snapshot is not None:
                            summary["snapshot_id"] = snapshot.pk
                except Exception:  # noqa: BLE001 — 单季或单周失败不阻断批量作业
                    logger.exception("点歌补水或自动快照失败，仍继续结算周报：season=%s", season.pk)
                    failures += 1
            sent = []
            for year, week in pending:
                try:
                    report = queue_report.finalize_week(season, year, week, today=today)
                except Exception:  # noqa: BLE001 — 单季或单周失败不阻断批量作业
                    logger.exception("点歌周报结算失败：season=%s week=%s-%s", season.pk, year, week)
                    failures += 1
                    continue
                if report is not None:
                    sent.append(report["week"]["label"])
            self.stdout.write(json.dumps(summary | {"reports_sent": sent}, ensure_ascii=False))
        if failures:
            raise CommandError(f"{failures} 项点歌周任务失败，后续可以重试")
