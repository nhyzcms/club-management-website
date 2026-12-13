"""给已保存的 OpenCode-GO AI 配置补上缺失的请求头。

2026-12 实测：OpenCode-GO 缺少 ``x-opencode-session`` 会直接 400
MissingSessionID，导致「测试连接」和实际审核全部失败。只补缺失的键，
不覆盖管理员已经填过的自定义头。
"""
from __future__ import annotations

from django.db import migrations

OPENCODE_HOST = "opencode.ai"
OPENCODE_HEADERS = {
    "User-Agent": "nhyz-song-review/1.0",
    "x-opencode-client": "nhyz-song-review",
    "x-opencode-session": "nhyz-song-review",
}


def merge_opencode_headers(apps, schema_editor):
    SongAIConfig = apps.get_model("events", "SongAIConfig")
    for cfg in SongAIConfig.objects.all().iterator():
        if OPENCODE_HOST not in str(cfg.base_url or "").lower():
            continue
        headers = dict(cfg.extra_headers or {})
        existing = {str(key).strip().lower() for key in headers if str(key or "").strip()}
        changed = False
        for key, value in OPENCODE_HEADERS.items():
            if key.lower() not in existing:
                headers[key] = value
                changed = True
        if changed:
            cfg.extra_headers = headers
            cfg.save(update_fields=["extra_headers"])


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0011_songrequest_default_blacklists"),
    ]

    operations = [
        migrations.RunPython(merge_opencode_headers, migrations.RunPython.noop),
    ]
