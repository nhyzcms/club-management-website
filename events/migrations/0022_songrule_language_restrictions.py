"""把跑操点歌的「地区限制」迁移为「歌词语言限制」。

旧枚举 jp/kr/western/other 映射为 ja/ko/en/other；其它旧值放进
blocked_language_other，避免老师自定义的条目丢失。
"""
from __future__ import annotations

from django.db import migrations, models


REGION_TO_LANGUAGE = {"jp": "ja", "kr": "ko", "western": "en"}


def regions_to_languages(apps, schema_editor):
    SongRule = apps.get_model("events", "SongRule")
    for rule in SongRule.objects.all().iterator():
        languages: list[str] = []
        other: list[str] = []
        for raw in rule.blocked_regions or []:
            code = str(raw).strip().lower()
            if not code:
                continue
            mapped = REGION_TO_LANGUAGE.get(code)
            if mapped:
                languages.append(mapped)
            elif code == "other":
                languages.append("other")
            else:
                other.append(str(raw).strip())
        rule.blocked_languages = list(dict.fromkeys(languages))
        rule.blocked_language_other = " ".join(dict.fromkeys(other))
        rule.save(update_fields=["blocked_languages", "blocked_language_other"])


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0021_song_ai_config_singleton"),
    ]

    operations = [
        migrations.AddField(
            model_name="songrule",
            name="blocked_languages",
            field=models.JSONField(blank=True, default=list, verbose_name="禁用歌词语言"),
        ),
        migrations.AddField(
            model_name="songrule",
            name="blocked_language_other",
            field=models.CharField(
                blank=True, default="", max_length=200, verbose_name="其他禁用语言",
            ),
        ),
        migrations.RunPython(regions_to_languages, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name="songrule",
            name="blocked_regions",
        ),
    ]
