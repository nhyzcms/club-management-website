from django.db import migrations, models


def mark_automatic_exports(apps, schema_editor):
    apps.get_model("events", "SongQueueExport").objects.using(
        schema_editor.connection.alias,
    ).filter(exported_by__isnull=True).update(kind="automatic")


class Migration(migrations.Migration):
    dependencies = [("events", "0035_song_legacy_cutover")]
    operations = [
        migrations.AddField(
            model_name="songqueueexport", name="kind",
            field=models.CharField(
                "快照来源", max_length=12, default="manual",
                choices=[("manual", "人工导出"), ("automatic", "自动快照")],
            ),
        ),
        migrations.RunPython(mark_automatic_exports, migrations.RunPython.noop),
        migrations.AddField(
            model_name="songweekreport", name="snapshot",
            field=models.JSONField("已发送周报", default=dict, blank=True),
        ),
        migrations.AddField(
            model_name="songweekreport", name="corrections",
            field=models.JSONField("发送后更正", default=list, blank=True),
        ),
    ]
