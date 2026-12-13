"""给已结束的跑操点歌周补发「入选名单」周报（幂等，可重复执行）。

典型用法（生产容器内）::

    docker exec club-app .venv/bin/python manage.py songrequest_week_report
    docker exec club-app .venv/bin/python manage.py songrequest_week_report --dry-run

网页端已有惰性补发（学生首屏 / 管理页），本命令用于：
- 服务器长期无人访问后一次性补齐积压周报；
- 需要挂 cron 时作为确定性的调度入口。
"""
from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from events.modules.songrequest import report
from events.modules.songrequest.models import SongSeason, SongWeek
from events.modules.songrequest.timeutils import song_today



class Command(BaseCommand):
    help = "发送已结束周的跑操点歌入选名单（每个周只发一次）"

    def add_arguments(self, parser):
        parser.add_argument("--season-id", type=int, default=None, help="指定学期 ID；默认取进行中的学期")
        parser.add_argument("--dry-run", action="store_true", help="只列出待补发的周，不发通知")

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

        if options.get("dry_run"):
            today = song_today()
            iso = today.isocalendar()
            weeks = (
                SongWeek.objects.filter(season=season, report_sent_at__isnull=True)
                .filter(Q(iso_year__lt=iso[0]) | Q(iso_year=iso[0], iso_week__lt=iso[1]))
                .order_by("iso_year", "iso_week")
            )
            if not weeks:
                self.stdout.write("没有待补发的周报。")
                return
            for week in weeks:
                dry = report.build_report(week)
                counts = dry["counts"]
                self.stdout.write(
                    f"[dry-run] {dry['week']['label']}：入选 {counts['selected']} 首"
                    f"（已播放 {counts['played']}，名额 {counts['slots']}）"
                )
            return

        sent = report.finalize_finished_weeks(season)
        if not sent:
            self.stdout.write("没有需要补发的周报。")
            return
        for item in sent:
            counts = item["counts"]
            self.stdout.write(
                f"已发送 {item['week']['label']}：入选 {counts['selected']} 首"
                f"（已播放 {counts['played']}，名额 {counts['slots']}）"
            )
