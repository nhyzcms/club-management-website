"""接管仍有效的旧排期，旧记录保留供审计。"""
from datetime import date

from django.db import migrations, models
from django.db.models import F, Max


def _draw_order(row):
    return (
        row["deferred_from"] or row["scheduled_date"]
        or date.fromisocalendar(row["week__iso_year"], row["week__iso_week"], 1),
        row["week__iso_year"], row["week__iso_week"], row["slot_index"], row["pk"],
    )


def plan_cutover(apps, alias):
    season = apps.get_model("events", "SongSeason").objects.using(alias)
    draws = apps.get_model("events", "SongDraw").objects.using(alias)
    items = apps.get_model("events", "SongQueueItem").objects.using(alias)
    submissions = apps.get_model("events", "SongSubmission").objects.using(alias)
    for season_id in season.exclude(status="archived").values_list("pk", flat=True):
        rows = draws.filter(
            week__season_id=season_id, status__in=["scheduled", "deferred"],
            submission_id__isnull=False,
        ).values(
            "pk", "scheduled_date", "deferred_from", "week__iso_year", "week__iso_week",
            "slot_index", "grade_id", "klass_id", "grade__active", "klass__active",
            "klass__grade_id", "submission_id", "submission__season_id",
            "submission__status", "submission__student__season_id",
            "submission__student__grade_id", "submission__student__klass_id",
            "submission__student__success_count",
        )
        queued = dict(items.filter(season_id=season_id, status="queued").values_list(
            "submission_id", "position",
        ))
        played = set(items.filter(status="played").values_list("submission_id", flat=True))
        eligible, historical_only = {}, []
        for row in sorted(rows, key=_draw_order):
            sid = row["submission_id"]
            if (
                sid in eligible or sid in played or row["submission__status"] != "scheduled"
                or row["submission__season_id"] != season_id
                or row["submission__student__season_id"] != season_id
                or row["submission__student__success_count"] != 0
                or not row["grade__active"] or not row["klass__active"]
                or row["grade_id"] != row["klass__grade_id"]
                or row["grade_id"] != row["submission__student__grade_id"]
                or row["klass_id"] != row["submission__student__klass_id"]
            ):
                historical_only.append(row["pk"])
                continue
            eligible[sid] = row
        orphaned = list(
            submissions.filter(season_id=season_id, status="scheduled")
            .exclude(pk__in=set(eligible) | queued.keys() | played)
            .values_list("pk", flat=True)
        )
        yield season_id, list(eligible.values()), queued, orphaned, historical_only


def migrate_queue(apps, schema_editor):
    alias = schema_editor.connection.alias
    items = apps.get_model("events", "SongQueueItem").objects.using(alias)
    submissions = apps.get_model("events", "SongSubmission").objects.using(alias)
    audits = apps.get_model("events", "SongAuditLog").objects.using(alias)
    for season_id, rows, _queued, orphaned, historical_only in plan_cutover(apps, alias):
        season_items = items.filter(season_id=season_id)
        queued = {
            sid: (pk, pos, legacy)
            for sid, pk, pos, legacy in season_items.filter(status="queued").values_list(
                "submission_id", "pk", "position", "legacy_draw_id",
            )
        }
        rows = [row for row in rows if not queued.get(row["submission_id"], (None, None, None))[2]]
        if rows:
            moving = {position for _pk, position, _legacy in queued.values()}
            offset = (season_items.aggregate(last=Max("position"))["last"] or 0) + len(rows) + 1
            # 整个位置一起迁移，保留已经存在的补位关系和该位置的历史。
            season_items.filter(position__in=moving).update(position=F("position") + offset)
            position = (season_items.filter(position__lt=offset).aggregate(last=Max("position"))["last"] or 0)
            for row in rows:
                sid = row["submission_id"]
                position += 1
                if sid in queued:
                    pk, old_position, _legacy = queued.pop(sid)
                    season_items.filter(position=old_position + offset).update(position=position)
                    season_items.filter(pk=pk).update(
                        legacy_draw_id=row["pk"], grade_id=row["grade_id"], klass_id=row["klass_id"],
                    )
                else:
                    season_items.create(
                        season_id=season_id, position=position, grade_id=row["grade_id"],
                        klass_id=row["klass_id"], submission_id=sid, status="queued",
                        legacy_draw_id=row["pk"], note="承接旧排期",
                    )
            for _pk, old_position, _legacy in sorted(queued.values(), key=lambda value: value[1]):
                position += 1
                season_items.filter(position=old_position + offset).update(position=position)
        if orphaned:
            submissions.filter(pk__in=orphaned, status="scheduled").update(status="approved")
        if rows or orphaned or (
            historical_only and not audits.filter(season_id=season_id, action="legacy_queue_cutover").exists()
        ):
            audits.create(
                season_id=season_id, action="legacy_queue_cutover", target_type="season",
                target_id=season_id, detail={
                    "migrated_draw_ids": [row["pk"] for row in rows],
                    "released_submission_ids": orphaned,
                    "historical_only_draw_ids": historical_only,
                },
            )


class Migration(migrations.Migration):
    dependencies = [("events", "0034_song_queue_integrity")]
    operations = [
        migrations.AddField(
            model_name="songqueueitem", name="legacy_draw",
            field=models.OneToOneField(
                "events.songdraw", verbose_name="原排期记录", null=True, blank=True,
                on_delete=models.SET_NULL, related_name="queue_item",
            ),
        ),
        migrations.RunPython(migrate_queue),
    ]
