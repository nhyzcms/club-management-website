"""授予「社长」「信息组」身份改名权限（2026-12）。

后台「账户 → 实名资料」里的身份字段由命名工作流权限 ``accounts.manage_identity``
收口（另有「目标账号层级更低」的硬条件，见 ``accounts.models.can_manage_identity_for``）。
与 accounts/0006（审核）、0012（认证码）、0016（名册）同模式：只授这两个默认组，
其余人由有权限者在后台转授；超级管理员天然拥有。
"""
from django.db import migrations

GROUPS = ["社长", "信息组"]
CODENAMES = [
    ("accounts", "manage_identity"),
]


def grant(apps, schema_editor):
    from django.contrib.auth.management import create_permissions
    from django.contrib.contenttypes.management import create_contenttypes
    from django.apps import apps as real_apps

    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")

    # 先确保所有 app 的 ContentType 与 Permission 已生成（含 Meta.permissions 自定义项）
    for app_config in real_apps.get_app_configs():
        create_contenttypes(app_config, apps=apps, verbosity=0)
        create_permissions(app_config, apps=apps, verbosity=0)

    for group_name in GROUPS:
        group, _ = Group.objects.get_or_create(name=group_name)
        for app_label, codename in CODENAMES:
            perm = Permission.objects.filter(
                content_type__app_label=app_label, codename=codename,
            ).first()
            if perm is not None:
                group.permissions.add(perm)


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0047_accountidentity_manage_identity"),
    ]

    operations = [
        migrations.RunPython(grant, migrations.RunPython.noop),
    ]
