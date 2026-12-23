"""跑操点歌 · 每周自动任务（建议周日 23:00 由 cron 触发）。

做三件事（全部幂等，可重复执行）：

1. 把待播队列补到水位 K（``queue.refill``）；
2. 冻结一次「待播歌单」导出快照（``queue.export_snapshot``）——之后若有未播前缀
   变化，管理台 / 广播台会提示重新导出；
3. 补发已结束周的周报（``queue_report.finalize_finished_weeks``）。

生产容器内示例::

    docker exec club-app .venv/bin/python manage.py songrequest_weekly
    docker exec club-app .venv/bin/python manage.py songrequest_weekly --dry-run
"""
from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from events.modules.songrequest import queue, queue_report
from events.modules.songrequest.models import SongSeason


class Command(BaseCommand):
    help = "跑操点歌每周自动任务：补水 → 冻结导出快照 → 补发已结束周的周报"

    def add_arguments(self, parser):
        parser.add_argument("--season-id", type=int, default=None, help="指定学期 ID；默认取进行中的学期")
        parser.add_argument("--dry-run", action="store_true", help="只报告会做什么，不写库、不发通知")
        parser.add_argument("--skip-snapshot", action="store_true", help="不冻结导出快照")

    def handle(self, *args, **options):
        season_id = options.get("season_id")
        if season_id:
            season = SongSeason.objects.filter(pk=season_id).first()
            if season is None:
                raise CommandError(f"学期不存在：{season_id}")
        else:
            season = SongSeason.objects.filter(status=SongSeason.STATUS_ACTIVE).first()
            if season is None:
                raise CommandError("当前没有进行中的点歌学期；可用 --season-id 指定")

        summary: dict = {
            "season": season.name,
            "queued_before": queue.queued_count(season),
            "target_size": season.queue_target_size,
        }
        if options["dry_run"]:
            summary["dry_run"] = True
            summary["export_changed"] = queue.export_changed(season)
            summary["pending_reports"] = len(queue_report.pending_finished_weeks(season))
            self.stdout.write(json.dumps(summary, ensure_ascii=False))
            return

        added = queue.refill(season)
        summary["refilled"] = len(added)
        summary["queued_after"] = queue.queued_count(season)

        if not options["skip_snapshot"]:
            snapshot = queue.export_snapshot(season, actor=None)
            summary["snapshot_id"] = snapshot.pk
            summary["snapshot_count"] = len(snapshot.submission_ids or [])

        reports = queue_report.finalize_finished_weeks(season)
        summary["reports_sent"] = [
            {"week": report["week"]["label"], "played": report["counts"]["played"]}
            for report in reports
        ]
        self.stdout.write(json.dumps(summary, ensure_ascii=False))
