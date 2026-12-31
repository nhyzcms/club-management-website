from django.db import migrations


def sanitize_legacy_review_comments(apps, schema_editor):
    submission = apps.get_model("events", "SongSubmission")
    submission.objects.using(schema_editor.connection.alias).filter(
        ai_comment__startswith="AI 初审暂不可用（",
        ai_comment__endswith="），已转人工审核",
    ).update(ai_comment="AI 初审暂不可用，已转人工审核")


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0039_songannouncement_extraction_pending"),
    ]

    operations = [
        migrations.RunPython(sanitize_legacy_review_comments, migrations.RunPython.noop),
    ]
