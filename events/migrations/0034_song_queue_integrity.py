from django.db import migrations, models
from django.db.models import Count, Q


def verify_effective_items(apps, schema_editor):
    item = apps.get_model("events", "SongQueueItem")
    effective = item.objects.using(schema_editor.connection.alias).filter(
        status__in=["queued", "played"],
    )
    for fields, scope in (
        (("season_id", "position"), effective),
        (("submission_id",), effective.filter(submission_id__isnull=False)),
    ):
        conflicts = list(
            scope.order_by().values(*fields).annotate(total=Count("pk")).filter(total__gt=1)[:20]
        )
        if conflicts:
            raise RuntimeError(
                f"待播队列存在冲突记录，请按播放审计核对后重试迁移：{conflicts}",
            )


class Migration(migrations.Migration):
    dependencies = [("events", "0033_song_week_report")]

    operations = [
        migrations.RunPython(verify_effective_items, migrations.RunPython.noop),
        migrations.AddField(
            model_name="songqueueitem",
            name="replacement_reason",
            field=models.CharField(
                "替换原因", blank=True, default="", max_length=20,
                choices=[
                    ("redraw", "教师重抽"), ("invalid", "链接失效"), ("withdrawn", "学生撤回"),
                    ("class_changed", "学生改班"), ("structure_changed", "年级或班级停用"),
                ],
            ),
        ),
        migrations.RemoveConstraint(
            model_name="songqueueitem", name="songrequest_one_queued_per_position",
        ),
        migrations.AddConstraint(
            model_name="songqueueitem",
            constraint=models.UniqueConstraint(
                fields=("season", "position"), condition=Q(status__in=["queued", "played"]),
                name="songrequest_one_effective_pos",
            ),
        ),
        migrations.AddConstraint(
            model_name="songqueueitem",
            constraint=models.UniqueConstraint(
                fields=("submission",),
                condition=Q(status__in=["queued", "played"], submission__isnull=False),
                name="songrequest_one_effective_song",
            ),
        ),
    ]
