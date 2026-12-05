# 2026-12-04 取消风控影子期：封禁默认生效，唯一总闸是 env ``RISK_BAN=0``。
#
# 两件事：
# 1. 删掉「风控拦截开关」``device_risk_enforce_enabled``——它只控制「记不记录 /
#    拦不拦」，取消影子期后没有第二个档位可调，留着就是让人以为关掉就能停封。
# 2. 把现有的 R2（404 洪水）开关打开：这条规则原先默认关、等影子期数据；
#    现在决策是「命中即封，误杀人工解封」，所以历史行也一并翻开（只动这一列，
#    其他策略值原样保留）。
from django.db import migrations, models


def enable_r2(apps, schema_editor):
    Policy = apps.get_model("common", "RateLimitPolicy")
    Policy.objects.update(risk_ban_r2_enabled=True)


def noop(apps, schema_editor):
    """回滚不重新关掉 R2：开或关是运维判断，不该被 migrate 回滚悄悄改回去。"""


class Migration(migrations.Migration):

    dependencies = [
        ("common", "0026_ratelimitpolicy_risk_ban_r2_enabled_and_more"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="ratelimitpolicy",
            name="device_risk_enforce_enabled",
        ),
        migrations.AlterField(
            model_name="ratelimitpolicy",
            name="risk_ban_r2_enabled",
            field=models.BooleanField(
                default=True,
                help_text="四条规则里唯一可能误伤真人的一条；误杀人工解封即可（2026-12-04 起默认开）。",
                verbose_name="风控：404 洪水封禁",
            ),
        ),
        migrations.RunPython(enable_r2, noop),
    ]
