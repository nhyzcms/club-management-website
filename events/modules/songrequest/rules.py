"""准入规则命中（教师维护的硬名单 + AI 的软判定）。

硬规则只做**确定性匹配**：黑名单歌曲 / 歌手 / 歌名词 / 作品 IP。命中即打回；
其余（地区、公序良俗、跑操适配）交给 AI 输出 + 人工复核——尤其是「歌曲涉及
哪个 IP」这类需要外部知识的事，不能靠字符串猜。

匹配口径（2026-12 起）：

- 歌手 / 禁曲里的多演唱者按 ``/``、``、``、``&`` 等拆成 token，命中任一即算；
- 中文 token 用子串匹配（「周杰伦」能命中「周杰伦 Jay」），拉丁 token 用精确
  token 匹配（避免 ``HOUSE`` 命中 ``Glasshouse``）；
- ``网络歌手`` / ``沈阳 mm`` 这类非具体歌手标签只比歌名；
- 作品 IP 按长度倒序匹配，``黑礁第二季`` 优先于 ``黑礁``，理由更准确。
"""
from __future__ import annotations

import re
import unicodedata

from .defaults import GENERIC_SONG_ARTISTS
from .links import normalize_artist, normalize_title

#: 「歌名（歌手）」「歌名(歌手)」「歌名 - 歌手」三种常见写法。
_SONG_KEY_RE = re.compile(r"^(?P<title>.+?)\s*[\(（]\s*(?P<artist>[^\)）]+)\s*[\)）]\s*$")
_SONG_DASH_RE = re.compile(r"^(?P<title>.+?)\s+[-–—]\s+(?P<artist>.+)$")
_ARTIST_SPLIT_RE = re.compile(r"[/、,，&＆;；]+")
_CJK_RE = re.compile(r"[\u3400-\u9fff]")


def parse_song_key(raw: str) -> tuple[str, str]:
    """把一条黑名单条目拆成 (title_norm, artist_norm)；无法拆分时 artist 为空。"""
    text = (raw or "").strip()
    match = _SONG_KEY_RE.match(text) or _SONG_DASH_RE.match(text)
    if match:
        return normalize_title(match.group("title")), normalize_artist(match.group("artist"))
    return normalize_title(text), ""


def artist_tokens(raw: str) -> list[str]:
    """多演唱者拆成归一化 token；``A/B`` 与 ``B、A`` 都能命中其中任意一人。"""
    text = (raw or "").strip()
    if not text:
        return []
    tokens = []
    for part in _ARTIST_SPLIT_RE.split(text):
        token = normalize_artist(part)
        if token and token not in tokens:
            tokens.append(token)
    return tokens


def _is_cjk(token: str) -> bool:
    return bool(_CJK_RE.search(token))


def artist_matches(token: str, artist_norm: str) -> bool:
    """单个歌手 token 是否命中投稿的演唱者。

    中文走子串（「周杰伦」命中「周杰伦 Jay」）；拉丁走 token 精确匹配
    （``HOUSE`` 不应命中 ``Glasshouse``）。
    """
    if not token or not artist_norm:
        return False
    if _is_cjk(token):
        return token in artist_norm
    return token in artist_norm.split("/")


def _iter_strings(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item or "").strip()]


def _generic_artists() -> set[str]:
    return {normalize_artist(item) for item in GENERIC_SONG_ARTISTS}


def hard_rule_hit(rule, *, title: str, artist: str) -> tuple[bool, list[str]]:
    """确定性硬规则命中。返回 (命中?, 面向学生的中文理由列表)。"""
    title_norm = normalize_title(title)
    artist_norm = normalize_artist(artist)
    reasons: list[str] = []
    generic = _generic_artists()

    for raw in _iter_strings(getattr(rule, "banned_song_keys", [])):
        banned_title, banned_artist = parse_song_key(raw)
        if not banned_title or banned_title != title_norm:
            continue
        # 没有演唱者 / 通用标签：只比歌名。
        if not banned_artist or banned_artist in generic:
            reasons.append(f"歌曲在官方网络音乐黑名单中：{raw}")
            break
        if any(artist_matches(token, artist_norm) for token in artist_tokens(banned_artist)):
            reasons.append(f"歌曲在官方网络音乐黑名单中：{raw}")
            break

    for raw in _iter_strings(getattr(rule, "banned_artists", [])):
        if any(artist_matches(token, artist_norm) for token in artist_tokens(raw)):
            reasons.append(f"演唱者在教师禁播名单中：{raw}")
            break

    for raw in _iter_strings(getattr(rule, "banned_title_keywords", [])):
        key = normalize_title(raw)
        if key and key in title_norm:
            reasons.append(f"歌名包含禁播词：{raw}")
            break

    # 作品 IP 关键词：只在歌名 / 演唱者文本里出现时命中（没有单独 IP 字段，
    # 所以这是启发式；真正的 IP 归属交给 AI + 人工）。长名优先，理由更准确。
    haystack = f"{title_norm} {artist_norm}"
    for raw in sorted(_iter_strings(getattr(rule, "banned_ip_keywords", [])), key=len, reverse=True):
        key = normalize_title(raw)
        if key and key in haystack:
            reasons.append(f"歌曲涉及黑名单作品：{raw}")
            break

    return bool(reasons), reasons


LANGUAGE_LABELS = {"ja": "日语", "ko": "韩语", "en": "英语", "other": "其他"}
_LANGUAGE_ALIASES = {
    "ja": ("ja", "japanese", "日语", "日文"),
    "ko": ("ko", "korean", "韩语", "韩文", "朝鲜语"),
    "en": ("en", "english", "英语", "英文"),
}


def _normalize_language(value) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip().lower()


def language_blocked(rule, language: str) -> bool:
    """AI 判定的歌词语言是否在教师禁播列表里。

    AI 被要求输出中文语言名（如「日语」「法语」）；这里同时兼容常见英文名，
    自定义「其他」按管理员填写的空格分隔语种做子串匹配。
    """
    text = _normalize_language(language)
    if not text:
        return False
    blocked = {str(item).strip().lower() for item in _iter_strings(getattr(rule, "blocked_languages", []))}
    for code in blocked:
        aliases = _LANGUAGE_ALIASES.get(code)
        if aliases and any(_normalize_language(alias) in text for alias in aliases):
            return True
    if "other" in blocked:
        for token in str(getattr(rule, "blocked_language_other", "") or "").split():
            key = _normalize_language(token)
            if key and key in text:
                return True
    return False


def rule_summary(rule) -> dict:
    """给前端展示的规则摘要（不暴露内部 prompt）。"""
    blocked = [str(x).strip().lower() for x in _iter_strings(getattr(rule, "blocked_languages", []))]
    return {
        "blocked_languages": blocked,
        "blocked_language_labels": [LANGUAGE_LABELS.get(item, item) for item in blocked],
        "blocked_language_other": str(getattr(rule, "blocked_language_other", "") or ""),
        "allow_instrumental": bool(getattr(rule, "allow_instrumental", True)),
        "banned_song_count": len(_iter_strings(getattr(rule, "banned_song_keys", []))),
        "banned_ip_count": len(_iter_strings(getattr(rule, "banned_ip_keywords", []))),
        "custom_prompt": str(getattr(rule, "custom_prompt", "") or ""),
    }
