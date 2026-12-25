# 2026-12-25：解构邮箱绑定与认证 —— 存量 pending 的 email 通道「待认证地址」
# 回填为已绑定邮箱（User.email = identifier）；通道仍保持 pending，等待重新认证。

from django.conf import settings
from django.db import migrations


def backfill(apps, schema_editor):
    Verification = apps.get_model("accounts", "Verification")
    User = apps.get_model(*settings.AUTH_USER_MODEL.split("."))
    rows = Verification.objects.filter(channel="email", status="pending").exclude(identifier="")
    for v in rows.iterator():
        User.objects.filter(pk=v.user_id).exclude(email=v.identifier).update(email=v.identifier)


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0052_device_token_ua_family"),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
