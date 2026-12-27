from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("events", "0036_song_weekly_delivery")]

    operations = [
        migrations.AddField(
            model_name="songsubmission",
            name="ai_queued_at",
            field=models.DateTimeField("本轮 AI 初审入队时间", null=True, blank=True),
        ),
    ]
