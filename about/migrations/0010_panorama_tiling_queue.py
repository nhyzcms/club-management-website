from django.db import migrations, models
from django.utils import timezone


def recover_pending_uploads(apps, schema_editor):
    panorama = apps.get_model("about", "Panorama")
    panorama.objects.using(schema_editor.connection.alias).filter(status="processing").exclude(source="").update(
        tiling_queued_at=timezone.now(),
    )


class Migration(migrations.Migration):
    dependencies = [
        ("about", "0009_panorama_merge"),
    ]

    operations = [
        migrations.AddField(
            model_name="panorama",
            name="tiling_queued_at",
            field=models.DateTimeField(null=True, blank=True, verbose_name="加入切片队列时间"),
        ),
        migrations.RunPython(recover_pending_uploads, migrations.RunPython.noop),
    ]
