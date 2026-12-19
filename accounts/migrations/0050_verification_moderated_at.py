"""Verification 增加 ``moderated_at``（审核台身份桌历史按审核处理时间倒序）。

回填：人工通道已通过的旧行用 ``verified_at`` 落到 ``moderated_at``——那个时间本来就是
通过（审核处理）时刻。旧驳回行历史上没有留下处理时间，保持 NULL；列表排序把它们
放在末尾（``nulls_last``）而不是冒充一个时间。
"""
from django.db import migrations, models
from django.db.models import F


def backfill(apps, schema_editor):
    Verification = apps.get_model("accounts", "Verification")
    Verification.objects.filter(
        channel="manual", moderated_at__isnull=True, verified_at__isnull=False,
    ).update(moderated_at=F("verified_at"))


def unbackfill(apps, schema_editor):
    pass  # 字段随后删除，无需回滚数据


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0049_alter_verification_channel"),
    ]

    operations = [
        migrations.AddField(
            model_name="verification",
            name="moderated_at",
            field=models.DateTimeField(blank=True, null=True, verbose_name="审核时间"),
        ),
        migrations.RunPython(backfill, unbackfill),
    ]
