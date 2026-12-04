# 风控封禁台账（ADR-0053）。
#
# 依赖 develop 上已有的 0042（它只做 usersession.account_device 的 help_text 同步）。
# 本文件先前误编为 0042，与 develop 的同名叶节点冲突，合并后重编为 0043。
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0042_alter_usersession_account_device'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='RiskBan',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('prefix', models.CharField(db_index=True, max_length=64, verbose_name='IP / 网段')),
                ('rule', models.CharField(choices=[('r1_scan', '扫描敏感路径'), ('r2_404_flood', '404 洪水'), ('r3_login_spray', '登录撞库/喷洒')], max_length=24, verbose_name='触发规则')),
                ('status', models.CharField(choices=[('candidate', '影子期候选（未拦截）'), ('active', '生效中'), ('expired', '已到期'), ('lifted', '已人工解除')], default='candidate', max_length=16, verbose_name='状态')),
                ('scope', models.CharField(choices=[('all', '全站（认证入口除外）'), ('login', '仅登录接口')], default='all', max_length=8, verbose_name='生效范围')),
                ('strike', models.PositiveSmallIntegerField(default=1, verbose_name='30 天内第几次')),
                ('evidence', models.JSONField(blank=True, default=dict, verbose_name='判定依据')),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True, verbose_name='时间')),
                ('expires_at', models.DateTimeField(blank=True, db_index=True, null=True, verbose_name='到期时间')),
                ('lifted_at', models.DateTimeField(blank=True, null=True, verbose_name='解除时间')),
                ('lifted_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='risk_bans_lifted', to=settings.AUTH_USER_MODEL, verbose_name='解除人')),
            ],
            options={
                'verbose_name': '风控封禁',
                'verbose_name_plural': '风控封禁',
                'ordering': ['-created_at', '-id'],
                'indexes': [models.Index(fields=['prefix', 'status'], name='risk_ban_prefix_idx'), models.Index(fields=['expires_at'], name='risk_ban_expires_idx')],
            },
        ),
    ]
