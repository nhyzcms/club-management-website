# 移除两张零使用的后台审计表（2026-12-04 用户决定）。
#
# 为什么不留「查看即留痕」和「彻底删除审计」：
# 生产上这两张表分别只有 11 行与 0 行，后台页面从未被真正使用；`AdminAccessLog`
# 的代价却是**每次打开登录事件 / 设备列表都写一次库**。彻底删除账号的审计改为
# 结构化日志（accounts/hard_delete.py，grep `hard_delete`），不再落表。
#
# 数据不迁移：两张表的内容没有业务引用（无外键指向、无代码读取）。
# 编号：0043 = RiskBan、0044 = 设备封禁字段，删表顺延到 0045。
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0044_accountdevice_blocked_at_and_more"),
    ]

    operations = [
        migrations.DeleteModel(name="AccountDeletionLog"),
        migrations.DeleteModel(name="AdminAccessLog"),
    ]
