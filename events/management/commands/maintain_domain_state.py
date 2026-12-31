from django.core.management.base import BaseCommand

from about.services import process_next_panorama
from activities import lifecycle
from events.modules.songrequest import ai, announcements, queue
from events.modules.songrequest.models import SongSeason
from events.modules.songrequest.timeutils import song_today


class Command(BaseCommand):
    help = "推进已到期活动、补充点歌队列并回收超时审核任务"

    def handle(self, *args, **options):
        opened = lifecycle.transition_due_starts()
        closed = lifecycle.transition_overdue()
        moved = lifecycle.transition_overdue_collections()

        season = SongSeason.objects.filter(status=SongSeason.STATUS_ACTIVE, suspended=False).first()
        added = []
        if season is not None:
            ai.sweep_stuck(season)
            if season.start_date <= song_today() <= season.end_date:
                added = queue.refill(season)
        extracted = announcements.extract_next_announcement()
        tilted = process_next_panorama()
        self.stdout.write(
            f"开放 {len(opened)}，结算 {len(closed)}，结束收件 {len(moved)}，补歌 {len(added)}，"
            f"提取公告 {int(extracted)}，全景切片 {int(tilted)}"
        )
