"""合并 #468 / #469 并行引入的两个点歌迁移叶子。

两个 PR 都从 0010 分叉：0011/0012 是默认名单与 OpenCode 请求头，0013 是
停跑日。合并进 develop 后 migration graph 出现两个 leaf，Django 会直接报
``Conflicting migrations detected``，部署的 migrate 步骤会失败。这个空迁移
把两个叶子收成一个，后续迁移从 0014 继续。
"""
from __future__ import annotations

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0012_songrequest_opencode_headers"),
        ("events", "0013_song_day_stop"),
    ]

    operations = []
