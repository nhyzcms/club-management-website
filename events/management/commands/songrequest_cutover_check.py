"""在应用队列切换迁移前列出各学期的待承接排期。"""
import json
from importlib import import_module

from django.apps import apps
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "只读盘点仍有效的旧排期、现有待播曲和无法接管的记录"

    def handle(self, *args, **options):
        plan = import_module("events.migrations.0035_song_legacy_cutover").plan_cutover
        for season_id, draws, queued, orphaned, history in plan(apps, "default"):
            self.stdout.write(json.dumps({
                "season_id": season_id,
                "draws_to_migrate": [row["pk"] for row in draws],
                "already_queued": [row["pk"] for row in draws if row["submission_id"] in queued],
                "pending_without_valid_draw": orphaned,
                "historical_only_draws": history,
            }, ensure_ascii=False))
