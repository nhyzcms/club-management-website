"""平台单曲元数据抓取（投稿时的交叉验证真源）。

学生填写的歌名 / 演唱者要和链接指向的曲目一致。落库前服务端按链接抓一次平台
元数据，归一化后与学生输入比对：不一致直接打回并回传平台信息，前端可一键改正。

技术边界（2026-12 实测，勿凭想象扩展）：

- 网易云 ``music.163.com/api/song/detail``、QQ 音乐
  ``c.y.qq.com/v8/fcg-bin/fcg_play_single_song.fcg`` 两个网页端接口可匿名读取
  歌名 / 歌手 / 专辑；两家都没有面向第三方的公开 API，也没有 CORS 头——
  浏览器直连会被跨域拦截，所以抓取只能在服务端做，前端只做归一化与比较。
- 酷狗 ``wwwapi.kugou.com/yy/index.php?r=play/getdata`` 需要 mid / 签名
  （实测 ``status=0, err_code=20010``），因此酷狗链接降级为「仅学生填写」，
  不做交叉验证；这不是遗漏，是接口现实。
- 任何失败（超时 / 网络 / 响应形状变化 / 无此曲目）都不拦投稿：返回
  ``MetadataResult(None, reason)``，投稿按学生填写的信息继续走。只在成功时
  写缓存，避免一次偶发网络问题把整天的投稿都毒化成「不可校验」。
- 只走标准库 ``urllib``（与 ``common.ai_openai`` 同一约定：不为一次 JSON
  调用引入 SDK）。
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from django.conf import settings
from django.core.cache import cache

from .links import ParsedLink, PLATFORM_KUGOU, PLATFORM_NETEASE, PLATFORM_QQ

logger = logging.getLogger(__name__)

#: 单次抓取硬超时（秒）。投稿是同步链路，宁可降级也不能挂住 worker。
TIMEOUT_SECONDS = 4.0
#: 响应读取上限：正常单曲响应 < 20 KB，超过即判异常。
MAX_BYTES = 256 * 1024
#: 成功结果缓存时长：同一条链接的重复预览 / 重试不必反复打平台。
CACHE_TTL_SECONDS = 24 * 60 * 60

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

_NETEASE_HEADERS = {"User-Agent": _UA, "Referer": "https://music.163.com/"}
_QQ_HEADERS = {"User-Agent": _UA, "Referer": "https://y.qq.com/"}

#: 明确无法自动抓取的平台 → 面向学生的中文原因。
UNAVAILABLE_REASONS = {
    PLATFORM_KUGOU: "酷狗单曲接口需要登录态，暂时只能按你填写的信息校验",
}


@dataclass(frozen=True)
class TrackMetadata:
    """平台曲目页上的权威元数据。"""

    platform: str
    title: str
    artist: str
    album: str = ""
    duration_ms: int | None = None


@dataclass(frozen=True)
class MetadataResult:
    """抓取结果：成功时 metadata 非空，失败时 reason 是可直接展示的中文。"""

    metadata: TrackMetadata | None
    reason: str = ""


def _get_json(url: str, headers: dict) -> dict:
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("platform response too large")
    data = json.loads(raw.decode("utf-8", "replace"))
    if not isinstance(data, dict):
        raise ValueError("platform response is not an object")
    return data


def _text(value) -> str:
    return str(value or "").strip()


def _fetch_netease(track_id: str) -> TrackMetadata | None:
    query = urllib.parse.urlencode({"id": track_id, "ids": f"[{track_id}]"})
    data = _get_json(
        f"https://music.163.com/api/song/detail/?{query}", _NETEASE_HEADERS,
    )
    songs = data.get("songs") or []
    if not songs or not isinstance(songs[0], dict):
        return None
    song = songs[0]
    title = _text(song.get("name"))
    artists = [
        _text(item.get("name"))
        for item in (song.get("artists") or [])
        if isinstance(item, dict) and _text(item.get("name"))
    ]
    if not title or not artists:
        return None
    album = song.get("album") if isinstance(song.get("album"), dict) else {}
    duration = song.get("duration")
    return TrackMetadata(
        platform=PLATFORM_NETEASE,
        title=title,
        artist=" / ".join(artists),
        album=_text(album.get("name")),
        duration_ms=int(duration) if isinstance(duration, (int, float)) and duration > 0 else None,
    )


def _fetch_qq(track_id: str) -> TrackMetadata | None:
    query = urllib.parse.urlencode({
        "songmid": track_id, "format": "json", "platform": "yqq",
    })
    data = _get_json(
        f"https://c.y.qq.com/v8/fcg-bin/fcg_play_single_song.fcg?{query}", _QQ_HEADERS,
    )
    rows = data.get("data") or []
    if not rows or not isinstance(rows[0], dict):
        return None
    row = rows[0]
    title = _text(row.get("title") or row.get("songname"))
    artists = [
        _text(item.get("name"))
        for item in (row.get("singer") or [])
        if isinstance(item, dict) and _text(item.get("name"))
    ]
    if not title or not artists:
        return None
    album = row.get("album") if isinstance(row.get("album"), dict) else {}
    interval = row.get("interval")
    return TrackMetadata(
        platform=PLATFORM_QQ,
        title=title,
        artist=" / ".join(artists),
        album=_text(album.get("name")),
        duration_ms=int(interval) * 1000 if isinstance(interval, (int, float)) and interval > 0 else None,
    )


_FETCHERS = {
    PLATFORM_NETEASE: _fetch_netease,
    PLATFORM_QQ: _fetch_qq,
}


def _cache_key(parsed: ParsedLink) -> str:
    return f"songrequest:meta:{parsed.url_key}"


def fetch_metadata(parsed: ParsedLink) -> MetadataResult:
    """按解析后的链接抓平台元数据；永不抛异常（失败一律降级）。"""
    if not getattr(settings, "SONGREQUEST_METADATA_FETCH", True):
        return MetadataResult(None, "元数据抓取已关闭，按你填写的信息校验")

    key = _cache_key(parsed)
    cached = cache.get(key)
    if isinstance(cached, dict):
        try:
            return MetadataResult(TrackMetadata(**cached), "")
        except TypeError:  # 缓存形状变了（旧版本残留）：忽略，重新抓
            cache.delete(key)

    fetcher = _FETCHERS.get(parsed.platform)
    if fetcher is None:
        return MetadataResult(None, UNAVAILABLE_REASONS.get(parsed.platform, "该平台暂不支持自动校验"))

    try:
        metadata = fetcher(parsed.track_id)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        logger.info("songrequest metadata fetch failed: %s (%s)", parsed.url_key, exc)
        return MetadataResult(None, "平台元数据暂时读取失败，按你填写的信息校验")
    except Exception:  # noqa: BLE001 —— 第三方响应形状变化不能拖垮投稿链路
        logger.exception("songrequest metadata fetch crashed: %s", parsed.url_key)
        return MetadataResult(None, "平台元数据暂时读取失败，按你填写的信息校验")

    if metadata is None:
        return MetadataResult(None, "链接里没有找到可校验的曲目信息，请确认是单曲页")

    cache.set(
        key,
        {
            "platform": metadata.platform,
            "title": metadata.title,
            "artist": metadata.artist,
            "album": metadata.album,
            "duration_ms": metadata.duration_ms,
        },
        CACHE_TTL_SECONDS,
    )
    return MetadataResult(metadata, "")
