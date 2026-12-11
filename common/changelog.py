"""本版本的发行说明，给前端「更新了什么」弹窗用。

两种来源，按可靠性排序：

1. ``changelog.json`` / ``changelog_history.json`` —— CI 在构建镜像前由
   ``scripts/gen_changelog.py`` 生成，随镜像分发。生产走这条。
   前者只有当前版本（旧的单个弹窗），后者是最近 N 个版本（页脚「更新日志」）。
2. ``CHANGELOG.md`` —— 本地开发没有构建产物，直接解析仓库里的 Markdown 兜底。
   两边用的是同一个解析函数，所以本地看到的内容和线上不会分叉。

注意这条兜底**只在本地成立**：``.dockerignore`` 排除了 ``*.md``，镜像里没有
CHANGELOG.md。生产完全依赖那两个 JSON——它们没进去，弹窗就是静默失效，
所以 ``image.yml`` 的冒烟测试会断言 ``/changelog/`` 的内容与构建时写入的一致。
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from django.conf import settings

from .changelog_parse import (
    HISTORY_LIMIT_DEFAULT,
    HISTORY_LIMIT_MAX,
    parse_entries,
    parse_entry,
)
from .version import build_info


def _json_path() -> Path:
    configured = getattr(settings, "CHANGELOG_JSON_PATH", None)
    if configured:
        return Path(configured)
    return Path(settings.BASE_DIR) / "changelog.json"


def _history_json_path() -> Path:
    configured = getattr(settings, "CHANGELOG_HISTORY_JSON_PATH", None)
    if configured:
        return Path(configured)
    return Path(settings.BASE_DIR) / "changelog_history.json"


def _markdown_path() -> Path:
    configured = getattr(settings, "CHANGELOG_MARKDOWN_PATH", None)
    if configured:
        return Path(configured)
    return Path(settings.BASE_DIR) / "CHANGELOG.md"


def _read_json(path: Path):
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


@lru_cache(maxsize=1)
def changelog_entry() -> dict | None:
    """当前版本的发行说明；查不到返回 None（前端据此不弹窗）。"""
    data = _read_json(_json_path())
    if isinstance(data, dict) and data.get("sections"):
        return data

    md = _markdown_path()
    if md.is_file():
        try:
            return parse_entry(md.read_text(encoding="utf-8"), build_info()["base_version"])
        except OSError:
            return None
    return None


@lru_cache(maxsize=1)
def changelog_entries() -> tuple[dict, ...]:
    """最近几次发版，按文档顺序（新的在前）。

    优先读构建产物 ``changelog_history.json``；老镜像里没有这个文件，就退回
    「当前一版」（``changelog.json``）。本地开发两边都没有时解析 CHANGELOG.md。
    """
    data = _read_json(_history_json_path())
    if isinstance(data, list):
        entries = [e for e in data if isinstance(e, dict) and e.get("sections")]
        if entries:
            return tuple(entries)

    md = _markdown_path()
    if md.is_file():
        try:
            entries = parse_entries(md.read_text(encoding="utf-8"), HISTORY_LIMIT_MAX)
        except OSError:
            entries = []
        if entries:
            return tuple(entries)

    entry = changelog_entry()
    return (entry,) if entry and entry.get("sections") else ()


def changelog_history(limit: int = HISTORY_LIMIT_DEFAULT) -> list[dict]:
    """截取最近 ``limit`` 次发版；越界参数夹到 [1, HISTORY_LIMIT_MAX]。"""
    try:
        count = int(limit)
    except (TypeError, ValueError):
        count = HISTORY_LIMIT_DEFAULT
    count = max(1, min(count, HISTORY_LIMIT_MAX))
    return list(changelog_entries()[:count])
