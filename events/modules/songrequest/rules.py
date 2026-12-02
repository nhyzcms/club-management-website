"""准入规则命中（教师维护的硬名单 + AI 的软判定）。

硬规则只做**确定性匹配**：黑名单歌曲 / 歌手 / 歌名词 / 作品 IP。命中即打回；
其余（地区、公序良俗、跑操适配）交给 AI 输出 + 人工复核——尤其是「歌曲涉及
哪个 IP」这类需要外部知识的事，不能靠字符串猜。
"""
from __future__ import annotations

import re

from .links import normalize_artist, normalize_title

#: 「歌名（歌手）」「歌名(歌手)」「歌名 - 歌手」三种常见写法。
_SONG_KEY_RE = re.compile(r"^(?P<title>.+?)\s*[\(（]\s*(?P<artist>[^\)）]+)\s*[\)）]\s*$")
_SONG_DASH_RE = re.compile(r"^(?P<title>.+?)\s+[-–—]\s+(?P<artist>.+)$")


def parse_song_key(raw: str) -> tuple[str, str]:
    """把一条黑名单条目拆成 (title_norm, artist_norm)；无法拆分时 artist 为空。"""
    text = (raw or "").strip()
    match = _SONG_KEY_RE.match(text) or _SONG_DASH_RE.match(text)
    if match:
        return normalize_title(match.group("title")), normalize_artist(match.group("artist"))
    return normalize_title(text), ""


def _iter_strings(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item or "").strip()]


def hard_rule_hit(rule, *, title: str, artist: str) -> tuple[bool, list[str]]:
    """确定性硬规则命中。返回 (命中?, 面向学生的中文理由列表)。"""
    title_norm = normalize_title(title)
    artist_norm = normalize_artist(artist)
    reasons: list[str] = []

    for raw in _iter_strings(getattr(rule, "banned_song_keys", [])):
        banned_title, banned_artist = parse_song_key(raw)
        if not banned_title:
            continue
        if banned_title == title_norm and (not banned_artist or banned_artist == artist_norm):
            reasons.append(f"歌曲在官方网络音乐黑名单中：{raw}")
            break

    for raw in _iter_strings(getattr(rule, "banned_artists", [])):
        if normalize_artist(raw) and normalize_artist(raw) in artist_norm:
            reasons.append(f"演唱者在教师禁播名单中：{raw}")
            break

    for raw in _iter_strings(getattr(rule, "banned_title_keywords", [])):
        key = normalize_title(raw)
        if key and key in title_norm:
            reasons.append(f"歌名包含禁播词：{raw}")
            break

    # 作品 IP 关键词：只在歌名 / 演唱者文本里出现时命中（没有单独 IP 字段，
    # 所以这是启发式；真正的 IP 归属交给 AI + 人工）。
    haystack = f"{title_norm} {artist_norm}"
    for raw in _iter_strings(getattr(rule, "banned_ip_keywords", [])):
        key = normalize_title(raw)
        if key and key in haystack:
            reasons.append(f"歌曲涉及黑名单作品：{raw}")
            break

    return bool(reasons), reasons


def region_blocked(rule, region: str) -> bool:
    """AI 判定的地区是否在教师禁播列表里。"""
    blocked = {str(item).strip().lower() for item in _iter_strings(getattr(rule, "blocked_regions", []))}
    return (region or "").strip().lower() in blocked


def rule_summary(rule) -> dict:
    """给前端展示的规则摘要（不暴露内部 prompt）。"""
    blocked = [str(x).strip().lower() for x in _iter_strings(getattr(rule, "blocked_regions", []))]
    labels = {"jp": "日本", "kr": "韩国", "western": "欧美", "other": "其他"}
    return {
        "blocked_regions": blocked,
        "blocked_region_labels": [labels.get(item, item) for item in blocked],
        "allow_instrumental": bool(getattr(rule, "allow_instrumental", True)),
        "banned_song_count": len(_iter_strings(getattr(rule, "banned_song_keys", []))),
        "banned_ip_count": len(_iter_strings(getattr(rule, "banned_ip_keywords", []))),
        "custom_prompt": str(getattr(rule, "custom_prompt", "") or ""),
    }
