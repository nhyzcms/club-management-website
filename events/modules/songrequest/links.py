"""音乐平台单曲链接解析与归一化。

只做**形态校验**：平台域名 / 单曲路径 / 曲目 ID。**不抓取页面**——三家平台
都没有面向第三方公开的单曲元数据 / 播放状态接口，抓取会撞反爬、登录墙与
版权问题；可播放性由广播室播放当日确认（需求里的兜底流程）。

明确拒绝：歌单、排行榜、电台、MV、短视频（抖音 / 快手 / B 站）、QQ 音乐短链
（短链需要跟随跳转才能拿到 songmid，服务端不稳定）。
"""
from __future__ import annotations

from common.api_errors import PublicValueError

import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

PLATFORM_NETEASE = "netease"
PLATFORM_QQ = "qq"
PLATFORM_KUGOU = "kugou"

PLATFORM_HOSTS = {
    PLATFORM_NETEASE: {"music.163.com", "y.music.163.com", "m.music.163.com"},
    PLATFORM_QQ: {"y.qq.com", "i.y.qq.com"},
    PLATFORM_KUGOU: {"www.kugou.com", "m.kugou.com", "kugou.com"},
}

#: 这些路径段出现即判定「不是单曲页」，比逐条白名单更抗平台改版。
_BAD_PATH_WORDS = (
    "playlist", "toplist", "discover", "rank", "radio", "dj", "video", "mv",
    "album", "artist", "search", "user", "download", "live",
)
_BAD_HOSTS = (
    "douyin.com", "iesdouyin.com", "kuaishou.com", "bilibili.com", "b23.tv",
    "weibo.com", "xiaohongshu.com", "youtube.com", "youtu.be",
)
_NETEASE_ID_RE = re.compile(r"^\d{1,20}$")
_QQ_MID_RE = re.compile(r"^[0-9A-Za-z]{8,24}$")
_KUGOU_HASH_RE = re.compile(r"^[0-9A-Fa-f]{16,64}$")
_KUGOU_MIX_RE = re.compile(r"^\d{1,20}$")


class LinkError(PublicValueError):
    """链接不合格；公开文案可直接展示给学生。"""

    code = "invalid_song_url"


@dataclass(frozen=True)
class ParsedLink:
    platform: str
    track_id: str
    url_key: str
    canonical_url: str


def _strip(url: str) -> str:
    return (url or "").strip()


def _host_ok(host: str, platform: str) -> bool:
    host = host.lower().split(":")[0]
    return any(host == h or host.endswith("." + h) for h in PLATFORM_HOSTS[platform])


def _path_ok(path: str) -> bool:
    low = (path or "").lower()
    return not any(f"/{word}" in low or low.startswith(word) for word in _BAD_PATH_WORDS)


def _parse_netease(parts, query: dict) -> ParsedLink | None:
    if not _host_ok(parts.hostname or "", PLATFORM_NETEASE):
        return None
    # 形如 /song?id=123、/#/song?id=123、/m/song?id=123。
    # 注意：fragment 里的 query 不是 urlsplit 的 query，需要单独拆。
    fragment = parts.fragment or ""
    frag_path, _, frag_query = fragment.partition("?")
    combined_path = f"{parts.path} {frag_path}".lower()
    if "/song" not in combined_path:
        raise LinkError("请粘贴网易云「单曲」页面链接，不要粘贴歌单 / 电台 / 视频链接")
    candidates = []
    if "id" in query:
        candidates.extend(query["id"])
    if frag_query:
        candidates.extend(parse_qs(frag_query).get("id", []))
    # 也兼容 /song/123 这种路径式。
    if not candidates:
        match = re.search(r"/song/(\d{1,20})", combined_path)
        if match:
            candidates.append(match.group(1))
    track_id = next((c for c in candidates if _NETEASE_ID_RE.match(c or "")), "")
    if not track_id:
        raise LinkError("网易云链接里没有找到单曲 ID，请重新复制单曲页链接")
    return ParsedLink(
        platform=PLATFORM_NETEASE,
        track_id=track_id,
        url_key=f"{PLATFORM_NETEASE}:{track_id}",
        canonical_url=f"https://music.163.com/song?id={track_id}",
    )


def _parse_qq(parts, query: dict) -> ParsedLink | None:
    if not _host_ok(parts.hostname or "", PLATFORM_QQ):
        return None
    # 短链需要跟随跳转，服务端不稳定；直接拒绝并让用户复制完整单曲页。
    if "fcgi-bin" in (parts.path or "") or "__" in query:
        raise LinkError("QQ 音乐短链无法识别曲目，请打开歌曲页后复制浏览器地址栏的完整链接")
    track_id = ""
    match = re.search(r"/songDetail/([0-9A-Za-z]{8,24})", parts.path or "")
    if match:
        track_id = match.group(1)
    if not track_id:
        match = re.search(r"/song/([0-9A-Za-z]{8,24})(?:\.html)?", parts.path or "")
        if match:
            track_id = match.group(1)
    if not track_id:
        candidates = query.get("songmid") or query.get("songMid") or []
        track_id = next((c for c in candidates if _QQ_MID_RE.match(c or "")), "")
    if not track_id:
        raise LinkError("QQ 音乐链接里没有找到单曲 ID，请复制「歌曲详情」页的完整链接")
    return ParsedLink(
        platform=PLATFORM_QQ,
        track_id=track_id,
        url_key=f"{PLATFORM_QQ}:{track_id}",
        canonical_url=f"https://y.qq.com/n/ryqq/songDetail/{track_id}",
    )


def _parse_kugou(parts, query: dict) -> ParsedLink | None:
    if not _host_ok(parts.hostname or "", PLATFORM_KUGOU):
        return None
    match = re.search(r"/mixsong/([0-9A-Fa-f]{16,64})\.html", parts.path or "")
    if match:
        track_id = match.group(1)
    else:
        candidates = query.get("hash") or []
        track_id = next((c for c in candidates if _KUGOU_HASH_RE.match(c or "")), "")
    if not track_id:
        # 新版酷狗分享页常带 mixsongid（纯数字），也接受。
        candidates = query.get("mixsongid") or query.get("mixSongId") or []
        track_id = next((c for c in candidates if _KUGOU_MIX_RE.match(c or "")), "")
        if not track_id:
            match = re.search(r"/mixsong/(\d{1,20})", parts.path or "")
            if match:
                track_id = match.group(1)
    if not track_id:
        raise LinkError("酷狗链接里没有找到单曲 ID，请复制「单曲」页链接")
    return ParsedLink(
        platform=PLATFORM_KUGOU,
        track_id=track_id,
        url_key=f"{PLATFORM_KUGOU}:{track_id}",
        canonical_url=f"https://www.kugou.com/mixsong/{track_id}.html",
    )


def parse_song_url(url: str, platform: str | None = None) -> ParsedLink:
    """解析单曲链接；不合格 raise LinkError（中文、可直接展示）。

    ``platform`` 是学生在下拉里选的平台；与链接实际域名不一致时拒绝，避免
    「选网易云却贴 QQ 链接」污染后续统计。
    """
    raw = _strip(url)
    if not raw:
        raise LinkError("请填写单曲链接")
    if len(raw) > 500:
        raise LinkError("链接过长（最多 500 字符）")
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise LinkError("链接格式不正确") from exc
    if parts.scheme not in ("http", "https"):
        raise LinkError("链接必须以 http:// 或 https:// 开头")
    host = (parts.hostname or "").lower()
    if not host:
        raise LinkError("链接里没有域名")
    if any(host == bad or host.endswith("." + bad) for bad in _BAD_HOSTS):
        raise LinkError("不接受短视频 / 社交平台链接，请使用音乐平台的单曲页")
    if not _path_ok(parts.path or ""):
        raise LinkError("这是歌单 / 榜单 / 视频页，请粘贴「单曲」页面链接")

    query = parse_qs(parts.query or "")
    for parser in (_parse_netease, _parse_qq, _parse_kugou):
        parsed = parser(parts, query)
        if parsed is None:
            continue
        if platform and platform != parsed.platform:
            raise LinkError("链接与所选平台不一致，请选择正确的平台")
        return parsed
    raise LinkError("只接受网易云音乐、QQ 音乐、酷狗音乐的单曲链接")


def _base(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").strip().lower()


_SUFFIX_RE = re.compile(
    r"\s*[\(\（\[\【]\s*(live|remix|伴奏|纯音乐|cover|翻唱|dj版?|现场版?|instrumental)\s*[\)\）\]\】]\s*$",
    re.IGNORECASE,
)
_PUNCT_RE = re.compile(r"[\s\-_·•・,，.。!！?？:：;；'\"“”‘’()（）\[\]【】<>《》/\\|+&＆]+")


def normalize_title(title: str) -> str:
    """歌名归一化：用于同曲去重（不是展示）。"""
    text = _base(title)
    # 反复剥掉末尾的 (Live)/(Remix)/(伴奏) 等常见后缀。
    for _ in range(3):
        new = _SUFFIX_RE.sub("", text)
        if new == text:
            break
        text = new
    return _PUNCT_RE.sub("", text)[:120]


def normalize_artist(artist: str) -> str:
    """演唱者归一化：多歌手拆分排序后拼接，消除「A/B」与「B、A」的差异。"""
    text = _base(artist)
    text = re.sub(r"\b(feat|ft)\.?\b", "/", text)
    parts = [p for p in re.split(r"[/、,，&＆;；]+", text) if p.strip()]
    if not parts:
        return ""
    parts = sorted({_PUNCT_RE.sub("", p) for p in parts if _PUNCT_RE.sub("", p)})
    return "/".join(parts)[:120]
