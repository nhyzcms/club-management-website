from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0038_postcard_ai_config_singleton"),
    ]

    operations = [
        migrations.AddField(
            model_name="songannouncement",
            name="extraction_pending",
            field=models.BooleanField(default=False, verbose_name="等待提取正文"),
        ),
    ]
