"""旧浏览器也能看的图片兜底。

WebP / AVIF 这类格式现代浏览器直接就能显示，IE 全系（含 IE11）不能。
为了不让现代浏览器被一起拖回 JPEG，页面里用 <picture>：

    <picture>
      <source type="image/webp" srcset="/media/x.webp">
      <img src="/legacy/img/<token>.jpg" alt="">
    </picture>

- 能解 WebP 的浏览器走 <source>，看到原图；
- 解不了的浏览器（IE8–IE11、老 Safari 等）忽略 <picture>/<source>，
  落到 <img>，看到这里生成的 JPEG 兜底图；
- 两样都做不到（SVG / HEIC 之类转不了）才退回文字说明。

兜底图第一次用到时用 Pillow 转一份，存 CLUB_DATA_DIR/legacy-cache/<token>.jpg，
之后直接读文件。token 里带了源文件的 mtime 与大小，源图换了 token 就变，
不会把旧图缓存到天荒地老。
"""

import hashlib
import os
import re
import tempfile
import threading
from functools import lru_cache
from pathlib import Path

from django.conf import settings

# IE8 及更早版本解不了的图片格式（和 queries / sanitize 共用同一份判断）。
UNSUPPORTED_EXTS = (".webp", ".avif", ".svg", ".heic", ".heif")

# 源图上限：超过就不转（避免拿一张 80MB 的图把 2 核小机器拖死）。
MAX_SOURCE_BYTES = 24 * 1024 * 1024
# 像素上限：字节数小不代表不吃内存——12000x12000 的 WebP 只有几百 KB，
# 解码却要 ~2.3GB（实测）。转码发生在请求线程里，生产默认单 worker，
# 一张这样的图就能把整站打 OOM，所以先看像素、再看字节。
# 阈值与 news.thumbnails.MAX_COVER_PIXELS 对齐。
MAX_PIXELS = 40_000_000
# 输出最长边与质量：旧浏览器窗口普遍不大，1600px 已经够用。
MAX_EDGE = 1600
JPEG_QUALITY = 82
# 编码器版本进缓存键：改了保存参数而源图没变时，旧缓存必须失效，
# 否则线上会继续发上一次编码出来的文件。
ENCODER_VERSION = 2
CACHE_KEEP = 400
# 服务端裁切（cover）：旧浏览器没有 object-fit / background-size，IE6/IE7 连
# max-width 都不认，浏览器端做不出「定框 + 居中裁切」。所以封面先由这里按框的
# 实际像素裁好（等比放大到盖满框，再从中心裁掉多余），页面只要把宽高定死，
# 现代浏览器与 IE6 看到的就是同一张图。上限沿用 MAX_EDGE，防止有人拿
# 夸张的尺寸让服务器去解码 / 生成巨图。
MAX_CROP_EDGE = 1600
MIN_CROP_EDGE = 16
# 正文 / 头图在页面里的显示宽度上限。1024 窗口下 .wrap 是 96%（≈983px），
# 正文栏占 72%≈707px，所以取 700：缩过的图正好填满一栏，浏览器不需要再缩放。
# 旧浏览器（IE6 / IE8）没有可靠的「按容器宽等比缩放」，缩放在服务端做完，
# 页面只写真实像素宽高，浏览器一个 CSS 尺寸都不用给。
CONTENT_MAX_WIDTH = 700
# 卡片封面（教程 / 展品 / 继续阅读）的显示宽度上限：IE6 里这些卡片退成 520px 单列，
# 图先缩到 520 宽，页面只写属性，浏览器一条 CSS 尺寸都不用给。
CARD_MAX_WIDTH = 520

# <picture><source type> 的取值：浏览器据此决定用不用这张图。
SOURCE_TYPES = {
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".svg": "image/svg+xml",
    ".heic": "image/heic",
    ".heif": "image/heif",
}

TOKEN_RE = re.compile(r"^[0-9a-f]{40}$")
_LOCK = threading.Lock()


def cache_dir():
    return Path(settings.DATA_DIR) / "legacy-cache"


def needs_fallback(path):
    name = (path or "").split("?", 1)[0].lower()
    return name.endswith(UNSUPPORTED_EXTS)


def source_type(path):
    """图片路径 → MIME；认不出的返回空串。"""
    name = (path or "").split("?", 1)[0].lower()
    for ext, mime in SOURCE_TYPES.items():
        if name.endswith(ext):
            return mime
    return ""


def intrinsic_size(url_path):
    """站内图片的原始像素尺寸 (宽, 高)；读不到返回 None。

    只读文件头：Pillow 的 Image.open 是惰性的，不解码像素，也不生成缓存文件。
    正文里可能几十张图，每张都解码会把请求线程拖住；这里只回答「多大」。
    文件不存在 / 格式不认 / 像素超限都按「不知道」处理，页面照旧渲染。

    结果按 URL 缓存：同一篇文章的清洗结果本来就有整页缓存（见 sanitize.py），
    这里再挡一层，避免不同页面引用同一张图时反复开文件。
    """
    return _intrinsic_size_cached(url_path or "")


@lru_cache(maxsize=512)
def _intrinsic_size_cached(url_path):
    source = _source_path(url_path)
    if source is None:
        return None
    try:
        from PIL import Image

        with Image.open(source) as img:
            if img.width <= 0 or img.height <= 0:
                return None
            if img.width * img.height > MAX_PIXELS:
                return None
            return (img.width, img.height)
    except Exception:
        # 坏图 / 没装 Pillow / 解码炸弹，都只意味着「不知道尺寸」。
        return None


def variant_url(token):
    return "/legacy/img/" + token + ".jpg"


def _cache_file(token):
    return cache_dir() / (token + ".jpg")


def _source_path(url_path):
    """站内图片 URL → MEDIA_ROOT 下的真实文件；越界 / 不存在返回 None。"""
    media_url = settings.MEDIA_URL or "/media/"
    path = (url_path or "").split("?", 1)[0]
    if not path.startswith(media_url):
        return None
    rel = path[len(media_url):].lstrip("/")
    if not rel or "\\" in rel or ".." in rel.split("/"):
        return None
    root = Path(settings.MEDIA_ROOT).resolve()
    try:
        source = (root / rel).resolve()
        source.relative_to(root)
    except (OSError, ValueError):
        return None
    return source if source.is_file() else None


def _token_for(rel, stat_result, width=0, height=0):
    """缓存键：源文件路径 + mtime + 大小 + 裁切尺寸。

    尺寸必须进来，否则同一张源图的「220×140 缩略图」和「480×240 头条图」
    会抢同一个文件，谁后写谁生效。
    """
    raw = "%s|%d|%d|%dx%d|e%d" % (
        rel, int(stat_result.st_mtime), int(stat_result.st_size), width, height,
        ENCODER_VERSION,
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _prune():
    """缓存目录别无限长：超过 CACHE_KEEP 张就按修改时间删掉最旧的一批。"""
    try:
        files = sorted(cache_dir().glob("*.jpg"), key=lambda p: p.stat().st_mtime)
    except OSError:
        return
    for old in files[: max(0, len(files) - CACHE_KEEP)]:
        try:
            old.unlink()
        except OSError:
            pass


def _convert(source, target, size=None, fit_width=0):
    """把任意 Pillow 能读的图转成 JPEG。

    - size 给 (宽, 高)：cover 裁切（等比盖满后从中心裁掉多余）；
    - fit_width 给宽度：只限宽、等比缩小、不裁切、不放大；
    - 两者都没有：按 MAX_EDGE 缩边（格式兜底）。
    转不了（SVG / 坏文件）返回 False。
    """
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return False
    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", None)
    tmp = None
    try:
        with Image.open(source) as img:
            # 先看像素再看像素内容：load() 之前判，解码炸弹到不了内存。
            if img.width * img.height > MAX_PIXELS:
                return False
            img.load()
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                flat = Image.new("RGB", rgba.size, (255, 255, 255))
                flat.paste(rgba, mask=rgba.split()[-1])
                img = flat
            else:
                img = img.convert("RGB")
            if size is None and fit_width:
                # 等比缩到宽度 ≤ fit_width：旧浏览器按这个像素排版，不必再缩放。
                if img.width > fit_width:
                    ratio = fit_width / float(img.width)
                    img = img.resize(
                        (fit_width, max(1, int(round(img.height * ratio)))),
                        resample,
                    )
            elif size is None:
                img.thumbnail((MAX_EDGE, MAX_EDGE))
            else:
                # fit() 先按「盖满」等比缩放，再以 (0.5, 0.5) 为中心裁切，
                # 输出的就是 size 本身，不多不少。
                img = ImageOps.fit(img, size, method=resample, centering=(0.5, 0.5))
            # 临时名必须唯一：多 worker 会同时对同一张源图首次转码，
            # 固定叫 <token>.tmp 时两边会互相覆写（Windows 直接一方失败，
            # Linux 上可能产出半截 JPEG 然后被 max-age 长期缓存）。
            fd, tmp = tempfile.mkstemp(dir=str(cache_dir()), suffix=".tmp")
            os.close(fd)
            os.chmod(tmp, 0o644)
            # 不要写成 progressive=True：IE6 解渐进式 JPEG 时先按第一遍扫描的
            # 不完整尺寸排版，图片解码完又不重排，配 CSS 百分比宽度就是「首帧被拉长、
            # 拖一下窗口才回正」。基线 JPEG 没有这个中间态，现代浏览器照常显示。
            img.save(tmp, "JPEG", quality=JPEG_QUALITY, optimize=True)
    except Exception:
        # Pillow 抛的异常类型很多（UnidentifiedImageError / OSError /
        # DecompressionBombError…），这里只关心「没转成」，不该把页面打 500。
        _discard(tmp)
        return False
    try:
        os.replace(tmp, str(target))
    except OSError:
        _discard(tmp)
        return False
    return True


def _discard(path):
    """删掉转码中途的临时文件；没建成就什么也不做。"""
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def _prepare(url_path, width=0, height=0):
    """生成（或复用）缓存文件，返回站内 URL；做不了返回空串。

    只处理 MEDIA_ROOT 下的本地文件：对象存储 / 外链不转，也不代理。
    width/height 都为 0 时是格式兜底（只转码缩边），否则按该尺寸 cover 裁切。
    """
    source = _source_path(url_path)
    if source is None:
        return ""
    try:
        stat_result = source.stat()
    except OSError:
        return ""
    if stat_result.st_size <= 0 or stat_result.st_size > MAX_SOURCE_BYTES:
        return ""
    rel = str(source.relative_to(Path(settings.MEDIA_ROOT).resolve())).replace(os.sep, "/")
    token = _token_for(rel, stat_result, width, height)
    target = _cache_file(token)
    if target.is_file():
        return variant_url(token)
    with _LOCK:
        if target.is_file():
            return variant_url(token)
        try:
            cache_dir().mkdir(parents=True, exist_ok=True)
        except OSError:
            return ""
        size = (width, height) if width and height else None
        fit_width = width if size is None else 0
        if not _convert(source, target, size, fit_width):
            return ""
        _prune()
    return variant_url(token)


def fallback_url(url_path):
    """站内图片路径 → 兜底 JPEG 的站内 URL；做不了兜底返回空串。"""
    return _prepare(url_path)


def crop_url(url_path, width, height):
    """站内图片路径 → 按 width×height 居中裁好的 JPEG 站内 URL。

    尺寸不合法、源图不在 MEDIA_ROOT、转码失败都返回空串，调用方退回原图。
    """
    try:
        width = int(width)
        height = int(height)
    except (TypeError, ValueError):
        return ""
    if not (MIN_CROP_EDGE <= width <= MAX_CROP_EDGE):
        return ""
    if not (MIN_CROP_EDGE <= height <= MAX_CROP_EDGE):
        return ""
    return _prepare(url_path, width, height)


def scaled_url(url_path, max_width=CONTENT_MAX_WIDTH):
    """站内图片 → (URL, 宽, 高)：旧浏览器直接按这三个值排版。

    原图不宽于 max_width 时原样返回（不放大）；更宽时生成等比缩小版。
    读不到尺寸 / 转不了返回 None，调用方退回原来的做法。
    """
    size = intrinsic_size(url_path)
    if not size:
        return None
    width, height = size
    if width <= 0 or height <= 0:
        return None
    try:
        max_width = int(max_width)
    except (TypeError, ValueError):
        return None
    if max_width <= 0 or width <= max_width:
        return url_path, width, height
    url = _prepare(url_path, max_width)
    if not url:
        return None
    return url, max_width, max(1, int(round(height * max_width / float(width))))


def scaled_fallback(url_path, max_width=CONTENT_MAX_WIDTH):
    """WebP / AVIF → 旧浏览器能显示的 JPEG（宽 ≤ max_width）：(URL, 宽, 高) 或 None。"""
    size = intrinsic_size(url_path)
    if not size:
        return None
    width, height = size
    if width <= 0 or height <= 0:
        return None
    if max_width and width > max_width:
        url = _prepare(url_path, max_width)
        if not url:
            return None
        return url, max_width, max(1, int(round(height * max_width / float(width))))
    url = fallback_url(url_path)
    if not url:
        return None
    return url, width, height


def fallback_file(token):
    """兜底图的真实路径（给视图用）；token 非法 / 文件不存在返回 None。"""
    if not TOKEN_RE.match(token or ""):
        return None
    path = _cache_file(token)
    return path if path.is_file() else None
