from django.db import migrations, models


def keep_first_config(apps, schema_editor):
    SongAIConfig = apps.get_model("events", "SongAIConfig")
    ids = list(SongAIConfig.objects.order_by("pk").values_list("pk", flat=True))
    if len(ids) > 1:
        SongAIConfig.objects.filter(pk__in=ids[1:]).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0020_songaiconfig_singleton"),
    ]

    operations = [
        migrations.RunPython(keep_first_config, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="songaiconfig",
            constraint=models.UniqueConstraint(
                condition=models.Q(("singleton", True)),
                fields=("singleton",),
                name="songrequest_ai_config_singleton",
            ),
        ),
    ]
