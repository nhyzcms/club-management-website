from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0019_alter_songseason_options"),
    ]

    operations = [
        migrations.AddField(
            model_name="songaiconfig",
            name="singleton",
            field=models.BooleanField(default=True, editable=False, verbose_name="单例"),
        ),
    ]
