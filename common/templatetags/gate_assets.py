"""把 webpack 打好的站内直出页单文件 bundle 内联进 Django 模板。

构建产物：``frontend/dist/gate/gate.<contenthash>.js``（样式由 style-loader 注入，
所以只有一个文件）。模板用 ``{% load gate_assets %}`` + ``{% gate_bundle %}``
放到 <head> 里：脚本先执行并注入样式，再等 DOMContentLoaded 绑定页面交互，
因此不会出现无样式闪烁；最终响应是自包含的单文件 HTML，无外部请求。
"""
from __future__ import annotations

import json
import random
from functools import lru_cache
from pathlib import Path

from django import template
from django.conf import settings
from django.utils.safestring import mark_safe

from common import satori

register = template.Library()


def _bundle_dir() -> Path:
    configured = getattr(settings, "GATE_BUNDLE_DIR", None)
    if configured:
        return Path(configured)
    return Path(settings.BASE_DIR) / "frontend" / "dist" / "gate"


def _find_bundle() -> Path | None:
    directory = _bundle_dir()
    try:
        files = list(directory.glob("gate.*.js"))
    except OSError:
        return None
    if not files:
        return None
    try:
        return max(files, key=lambda p: p.stat().st_mtime)
    except OSError:
        return None


@lru_cache(maxsize=4)
def _read_bundle(path_str: str, mtime_ns: int, size: int) -> str:
    try:
        return Path(path_str).read_text(encoding="utf-8")
    except OSError:  # pragma: no cover - 构建产物读取失败时退回无脚本
        return ""


def load_gate_bundle() -> str:
    """读取最新的 gate.<hash>.js 文本；没有构建产物时返回空串。"""
    path = _find_bundle()
    if path is None:
        return ""
    try:
        stat = path.stat()
    except OSError:  # pragma: no cover
        return ""
    return _read_bundle(str(path), stat.st_mtime_ns, stat.st_size)


@register.simple_tag
def gate_bundle():
    """内联站内直出页的 webpack 单文件 bundle（无构建产物时什么也不输出）。"""
    code = load_gate_bundle()
    if not code:
        return ""
    # 防止 JS 里的 `</script>` 提前闭合标签（与常见 JSON/脚本内联做法一致）
    safe = code.replace("</", "<\\/")
    return mark_safe(f"<script>\n{safe}\n</script>")


@register.inclusion_tag("common/gate/satori.html")
def satori_bubble(kind: str, state: str = "wait"):
    """古明地觉的心声气泡：服务端先随机抽一句，并把整组台词池交给前端轮换。"""
    pools = satori.line_pools(kind)
    return {
        "satori_kind": kind,
        "satori_line": satori.pick_line(kind, state, rng=random),
        "satori_pools": json.dumps(pools, ensure_ascii=False),
    }


@register.inclusion_tag("common/gate/art.html")
def satori_art(kind: str):
    """觉之瞳主题插画（含画师 Pixiv 署名）。"""
    art = satori.art_info(kind)
    art["kind"] = kind
    return {"art": art}
