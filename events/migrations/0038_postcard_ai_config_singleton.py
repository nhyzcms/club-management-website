from django.db import migrations, models


def keep_effective_config(apps, schema_editor):
    config = apps.get_model("events", "PostcardAIConfig")
    rows = config.objects.using(schema_editor.connection.alias)
    effective_id = rows.order_by("pk").values_list("pk", flat=True).first()
    if effective_id is None:
        return
    # 旧版始终读取最早的一行，保留部署升级前实际生效的值。
    rows.exclude(pk=effective_id).delete()
    if effective_id != 1:
        rows.filter(pk=effective_id).update(pk=1)


class Migration(migrations.Migration):
    dependencies = [("events", "0037_songsubmission_ai_queued_at")]

    operations = [
        migrations.RunPython(keep_effective_config, reverse_code=migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="postcardaiconfig",
            constraint=models.CheckConstraint(condition=models.Q(id=1), name="postcard_ai_config_singleton"),
        ),
    ]
