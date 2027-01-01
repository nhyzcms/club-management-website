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
之后直接读文件。token 里带了源文件的纳秒精度 mtime 与大小，源图换了 token 就变，
不会把旧图缓存到天荒地老。缓存文件按年龄保留（HTML TTL + 1 天），
页面渲染与图片请求命中都会刷新 mtime，见 CACHE_TTL_SECONDS / _prune()。

新生成的 URL 还带 src/w/h/sig（HMAC）：缓存文件即使被清理，图片端点也能验签；
只有 token 仍匹配当前源版本时才重新生成，避免旧 URL 把新图写入旧缓存键。旧的无参数 token URL
仍然只查缓存，给存量 HTML 留 7 天过渡期。已有旧版 token 的缓存文件仍可直接服务；
缓存 miss 时若无法确认源版本，则拒绝重建，避免错误复用旧 URL。
"""

import base64
import binascii
import hashlib
import hmac
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path

from django.conf import settings

# IE8 及更早版本解不了的图片格式。实际格式优先看文件头（detect_format），
# 这里只在文件读不到时按扩展名兜底（/static/ 资源、测试假路径等）。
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
ENCODER_VERSION = 3  # 3：先按 EXIF 方向摆正再转码，旧缓存全部作废

# 图片缓存与引用它的 HTML 同寿命：清洗后的页面最多缓存 7 天
# （sanitize.CACHE_SECONDS），图片再多留 1 天余量。按「年龄」淘汰，不按张数——
# 旧实现只留 400 张，会把「7 天后仍被 HTML 引用」的图删掉，页面就出现 404 破图。
CACHE_TTL_SECONDS = 7 * 24 * 3600
PRUNE_GRACE_SECONDS = 24 * 3600
# 页面渲染或图片请求命中缓存时刷新 mtime（最多每小时一次）：被引用的图不会因为
# 生成得早而被当成过期文件。
TOUCH_INTERVAL_SECONDS = 3600
# 第一次启用按年龄淘汰时，旧缓存还没有 touch 机制；先跳过一轮 TTL，等旧 HTML
# 过期再开始删，避免升级瞬间删掉仍被旧页面引用的图片。
PRUNE_MARKER = ".age-prune-v1"
# 过了升级过渡期后，全目录扫描按进程内间隔节流：marker 与过渡期判断开销很小照常跑，
# 但不再每次冷转码都 glob + 逐个 stat 几千个缓存文件（文件年龄本来就按天计）。
PRUNE_SWEEP_INTERVAL_SECONDS = 60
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
# 卡片封面（教程 / 展品）的显示宽度上限：IE6 里这些卡片退成 520px 单列，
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
_PRUNE_LOCK = threading.Lock()
# Lock stripes bound bookkeeping while deduplicating each token within a worker.
_VARIANT_LOCKS = tuple(threading.Lock() for _ in range(64))
_CONVERSION_SLOTS = threading.BoundedSemaphore(2)
# cache_dir 字符串 → 上次全目录扫描的 monotonic 时间（_prune 在 _PRUNE_LOCK 内调用）。
_PRUNE_LAST_SWEEP = {}
# 单次清洗渲染内的源路径解析缓存：默认 None（不缓存），只在 source_path_scope 内有效。
_SOURCE_PATH_CACHE = ContextVar("legacy_source_path_cache", default=None)


def cache_dir():
    return Path(settings.DATA_DIR) / "legacy-cache"


@lru_cache(maxsize=16)
def _media_root_for(raw_root):
    """按 MEDIA_ROOT 字符串缓存 resolve() 结果；override_settings 换目录自然换键。"""
    return Path(raw_root).resolve()


def _media_root():
    return _media_root_for(str(settings.MEDIA_ROOT))


# 旧浏览器解不了、需要服务端转 JPEG 的实际格式（按文件头判断）。
FALLBACK_FORMATS = frozenset({"webp", "avif", "svg", "heic", "heif"})

FORMAT_TYPES = {
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "bmp": "image/bmp",
    "tiff": "image/tiff",
    "webp": "image/webp",
    "avif": "image/avif",
    "svg": "image/svg+xml",
    "heic": "image/heic",
    "heif": "image/heif",
}


def _sniff_image_format(head):
    """文件头 → 实际图片格式（小写）；认不出返回空串。"""
    if not head:
        return ""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:2] == b"BM":
        return "bmp"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if head[4:8] == b"ftyp":
        brands = head[8:64].lower()
        if b"avif" in brands or b"avis" in brands:
            return "avif"
        if any(brand in brands for brand in (
            b"heic", b"heix", b"hevc", b"hevx",
            b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"msf1",
        )):
            return "heic"
    # SVG 没有固定魔数：允许 BOM / XML 声明 / 注释在前，只认开头的 <svg。
    text = head.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if text.startswith(b"<svg") or b"<svg" in text[:1024]:
        return "svg"
    return ""


def detect_format(url_path):
    """站内图片路径 → 按文件头判断的实际格式；读不到文件返回空串。

    结果按 (真实路径, mtime, 大小) 缓存：列表页同一张图会被 needs_fallback()
    和 source_type() 各问一次，没必要开两遍文件；源文件换了缓存键自然失效。
    """
    source = _source_path(url_path)
    if source is None:
        return ""
    try:
        stat_result = source.stat()
    except OSError:
        return ""
    return _detect_format_cached(str(source), stat_result.st_mtime_ns, stat_result.st_size)


@lru_cache(maxsize=512)
def _detect_format_cached(path, mtime_ns, size):
    try:
        with open(path, "rb") as fh:
            head = fh.read(512)
    except OSError:
        return ""
    return _sniff_image_format(head)


def needs_fallback(path):
    """实际格式是否需要给旧浏览器转 JPEG。

    文件头优先；文件读不到（例如 /static/ 资源、测试里的假路径）才退回扩展名，
    保持「URL 指向什么就按什么处理」的旧行为。
    """
    fmt = detect_format(path)
    if fmt:
        return fmt in FALLBACK_FORMATS
    name = (path or "").split("?", 1)[0].lower()
    return name.endswith(UNSUPPORTED_EXTS)


def source_type(path):
    """图片路径 → MIME；优先按文件头，读不到再按扩展名。"""
    fmt = detect_format(path)
    if fmt:
        return FORMAT_TYPES.get(fmt, "")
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
            # EXIF 5–8 表示要转 90°/270°：视觉宽高与文件里的像素宽高相反。
            # 转码会先摆正，所以这里的「宽高」也必须是摆正后的，否则属性会写反。
            if img.getexif().get(274, 1) in (5, 6, 7, 8):
                return (img.height, img.width)
            return (img.width, img.height)
    except Exception:  # noqa: BLE001 — 图片解码或转码失败时降级
        # 坏图 / 没装 Pillow / 解码炸弹，都只意味着「不知道尺寸」。
        return None


def _signing_key():
    """签名密钥：优先独立配置，未配置回退 SECRET_KEY。"""
    return (getattr(settings, "LEGACY_IMAGE_SIGNING_KEY", "") or settings.SECRET_KEY).encode("utf-8")


def _variant_signature(token, rel, width, height):
    payload = "v2|%s|%s|%d|%d" % (token, rel, width, height)
    digest = hmac.new(_signing_key(), payload.encode("utf-8"), hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _valid_variant_rel(rel):
    """签名里带回来的源相对路径：只允许 MEDIA_ROOT 下的普通子路径。"""
    return (
        bool(rel)
        and len(rel) <= 512
        and not rel.startswith(("/", "\\"))
        and "\\" not in rel
        and "\x00" not in rel
        and ".." not in rel.split("/")
    )


def _valid_variant_size(width, height):
    """URL 里的 w/h：0/0 全图兜底；w 单独出现限宽；w+h 裁切。"""
    if width == 0 and height == 0:
        return True
    if height == 0:
        return MIN_CROP_EDGE <= width <= MAX_CROP_EDGE
    return (
        width >= MIN_CROP_EDGE and width <= MAX_CROP_EDGE
        and height >= MIN_CROP_EDGE and height <= MAX_CROP_EDGE
    )


def variant_url(token, rel="", width=0, height=0):
    """兜底图 URL。

    新页面带 src/w/h/sig，缓存文件被清理后可以按签名重新生成；
    rel 为空时仍返回裸 token URL，供旧 HTML / 测试兼容。
    """
    base = "/legacy/img/" + token + ".jpg"
    if not rel:
        return base
    width, height = int(width or 0), int(height or 0)
    src = base64.urlsafe_b64encode(rel.encode("utf-8")).decode("ascii").rstrip("=")
    sig = _variant_signature(token, rel, width, height)
    return "%s?src=%s&w=%d&h=%d&sig=%s" % (base, src, width, height, sig)


def verify_variant(token, src, width, height, sig):
    """校验签名 URL；成功返回 (rel, w, h)，失败返回 None。"""
    if not TOKEN_RE.match(token or "") or not src or not sig:
        return None
    try:
        padded = src + "=" * (-len(src) % 4)
        rel = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        width, height = int(width or 0), int(height or 0)
    except (binascii.Error, ValueError, UnicodeError, TypeError):
        return None
    if not _valid_variant_rel(rel) or not _valid_variant_size(width, height):
        return None
    expected = _variant_signature(token, rel, width, height)
    try:
        if not hmac.compare_digest(expected, sig):
            return None
    except TypeError:
        return None
    return rel, width, height


def _cache_file(token):
    return cache_dir() / (token + ".jpg")


def _source_path(url_path):
    """站内图片 URL → MEDIA_ROOT 下的真实文件；越界 / 不存在返回 None。"""
    scope_cache = _SOURCE_PATH_CACHE.get()
    scope_key = None
    if scope_cache is not None:
        scope_key = (str(settings.MEDIA_ROOT), settings.MEDIA_URL or "/media/", url_path or "")
        if scope_key in scope_cache:
            return scope_cache[scope_key]
    media_url = settings.MEDIA_URL or "/media/"
    path = (url_path or "").split("?", 1)[0]
    source = None
    if path.startswith(media_url):
        rel = path[len(media_url):].lstrip("/")
        if rel and "\\" not in rel and ".." not in rel.split("/"):
            root = _media_root()
            try:
                candidate = (root / rel).resolve()
                candidate.relative_to(root)
            except (OSError, ValueError):
                candidate = None
            if candidate is not None and candidate.is_file():
                source = candidate
    if scope_cache is not None:
        scope_cache[scope_key] = source
    return source


@contextmanager
def source_path_scope():
    """单次正文清洗内复用 _source_path 解析结果（ContextVar，线程间互不串扰）。

    一篇文章里同一封面/配图常重复出现，而 source_exists、detect_format、
    intrinsic_size、_prepare 各自都会再 resolve + is_file 一遍。作用域退出即丢弃，
    跨请求绝不缓存，刚上传或刚删除的原图在下一次渲染立刻可见。
    """
    token = _SOURCE_PATH_CACHE.set({})
    try:
        yield
    finally:
        _SOURCE_PATH_CACHE.reset(token)


def source_exists(url_path):
    """同源上传图的原文件是否真的还在。

    只检查 MEDIA_ROOT 下的上传图；/static/ 等随代码发布的资源不归这里管，
    一律当作存在（缺静态文件是部署问题，不是作者删了原图）。图片字段和正文
    都用它决定「照常输出」还是「换成缺图占位」。
    """
    media_url = settings.MEDIA_URL or "/media/"
    path = (url_path or "").split("?", 1)[0]
    if not path.startswith(media_url):
        return True
    return _source_path(path) is not None


def _token_for(rel, stat_result, width=0, height=0):
    """缓存键：源文件路径 + 纳秒精度 mtime + 大小 + 裁切尺寸。

    尺寸必须进来，否则同一张源图的「220×140 缩略图」和「480×240 头条图」
    会抢同一个文件，谁后写谁生效。mtime 使用 st_mtime_ns，避免同秒同尺寸替换
    复用旧 token。
    """
    raw = "%s|%d|%d|%dx%d|e%d" % (
        rel, int(stat_result.st_mtime_ns), int(stat_result.st_size), width, height,
        ENCODER_VERSION,
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _source_token_matches(token, rel, source, width=0, height=0):
    """确认源文件仍是 token 对应的版本；缓存 miss 再生成时防止旧 URL 指向新图。"""
    try:
        stat_result = source.stat()
    except OSError:
        return False
    if stat_result.st_size <= 0 or stat_result.st_size > MAX_SOURCE_BYTES:
        return False
    return hmac.compare_digest(token, _token_for(rel, stat_result, width, height))


def _touch(path, force=False):
    """刷新缓存文件的 mtime（按 TOUCH_INTERVAL_SECONDS 节流）。

    HTML 缓存 7 天，图片文件按 mtime 算年龄；页面渲染时命中旧文件要续命，
    否则「7 天前生成、但今天仍被页面引用」的图会被 _prune 当成过期文件删掉。
    """
    try:
        now = time.time()
        if not force and now - path.stat().st_mtime < TOUCH_INTERVAL_SECONDS:
            return
        os.utime(path, None)
    except OSError:
        pass


def _prune():
    """按年龄淘汰缓存文件，保留窗口 = HTML TTL + 1 天余量。

    不设张数上限：张数上限和「HTML 引用 7 天」是两套寿命，凑在一起必然有
    窗口把仍被引用的图删掉。文件只在 mtime 早于窗口时才删；页面渲染命中和
    图片请求都会 _touch 续命，所以仍被引用的文件不会进入删除窗口。

    升级过渡：旧版本没有 touch 机制，第一次运行先只写 marker、本轮不删，
    给存量 HTML 留一个 TTL 的过渡期；下一轮才按年龄清理。
    """
    try:
        cache_dir().mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    marker = cache_dir() / PRUNE_MARKER
    now = time.time()
    if not marker.exists():
        try:
            marker.write_text(str(int(now)), encoding="utf-8")
        except OSError:
            return
        return
    try:
        raw_marker = marker.read_text(encoding="utf-8")
        policy_start = int(raw_marker.strip() or 0)
    except (OSError, ValueError):
        raw_marker = ""
        policy_start = 0
    if now < policy_start + CACHE_TTL_SECONDS:
        # 过渡期：存量文件可能仍被旧 HTML 引用，先不删。
        return
    # 过渡期内写 marker、读 marker 都不节流；只对真正会 glob + stat 全目录的清理节流。
    # 键带上 marker 的 inode 与内容：缓存目录被删后重建（inode 变了）时立即视为新目录，
    # 不会被旧目录遗留的节流记录挡住第一轮清理。
    try:
        marker_ino = marker.stat().st_ino
    except OSError:
        marker_ino = None
    cache_key = (str(cache_dir()), raw_marker, marker_ino)
    mono_now = time.monotonic()
    last_sweep = _PRUNE_LAST_SWEEP.get(cache_key)
    if last_sweep is not None and mono_now - last_sweep < PRUNE_SWEEP_INTERVAL_SECONDS:
        return
    _PRUNE_LAST_SWEEP[cache_key] = mono_now
    if len(_PRUNE_LAST_SWEEP) > 64:
        _PRUNE_LAST_SWEEP.pop(next(iter(_PRUNE_LAST_SWEEP)))
    cutoff = now - (CACHE_TTL_SECONDS + PRUNE_GRACE_SECONDS)
    try:
        with os.scandir(cache_dir()) as entries:
            for entry in entries:
                if entry.name.endswith(".jpg"):
                    expires_before = cutoff
                elif entry.name.endswith(".tmp"):
                    expires_before = now - PRUNE_GRACE_SECONDS
                else:
                    continue
                try:
                    if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < expires_before:
                        _discard(entry.path)
                except OSError:
                    pass
    except OSError:
        return


def _schedule_prune():
    """把缓存清理扫尾从请求线程挪到后台；只做非阻塞触发，不拖慢响应。"""
    if not _PRUNE_LOCK.acquire(blocking=False):
        return

    def run():
        try:
            _prune()
        finally:
            _PRUNE_LOCK.release()

    try:
        threading.Thread(target=run, name="legacy-image-prune", daemon=True).start()
    except Exception:  # pragma: no cover - 线程创建失败时释放锁，下个请求再试
        _PRUNE_LOCK.release()


def _convert(source, target, size=None, fit_width=0):
    """优先尝试原生 Rust 图像内核；未启用、不支持格式或失败时原样回退 Pillow。

    两种实现的输出尺寸、token、缓存文件名完全一致（同一 `ENCODER_VERSION`），
    因此 `NATIVE_IMAGE_ENABLED` 开关可在运行期任意切换而不需要清理缓存。
    """
    try:
        if _convert_native(source, target, size=size, fit_width=fit_width):
            return True
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException:  # noqa: BLE001 - 原生转码的任何意外都不允许打穿到请求层
        pass
    return _convert_pillow(source, target, size=size, fit_width=fit_width)


def _convert_native(source, target, size=None, fit_width=0):
    """用 Rust 原生内核生成 legacy 兜底 JPEG（强制 baseline SOF0）。

    返回 True 表示已原子写入 target；False 表示未接管（交回 `_convert_pillow`）。
    原生转码前先读原始文件字节并检查 `MAX_SOURCE_BYTES`，解码前在 Rust 侧再查
    `MAX_PIXELS`，转码结束释放 GIL（在扩展内部 `py.detach`）。
    """
    try:
        from common import native_image

        if not native_image.is_native_enabled():
            return False
        source_path = Path(os.fspath(source))
        st_size = source_path.stat().st_size
        if st_size <= 0 or st_size > MAX_SOURCE_BYTES:
            return False
        data = source_path.read_bytes()
        jpg = native_image.legacy_jpeg_bytes(
            data,
            size=size,
            fit_width=fit_width,
            max_edge=MAX_EDGE,
            max_pixels=MAX_PIXELS,
            quality=JPEG_QUALITY,
        )
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException:  # noqa: BLE001 - 含 PyO3 PanicException，任何原生意外都回退 Pillow
        return False
    if not jpg:
        return False

    tmp = None
    try:
        cache_dir().mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(cache_dir()), suffix=".tmp")
        with os.fdopen(fd, "wb") as handle:
            handle.write(jpg)
        os.chmod(tmp, 0o644)
    except OSError:
        _discard(tmp)
        return False
    try:
        os.replace(tmp, str(target))
    except OSError:
        _discard(tmp)
        return False
    return True


def _convert_pillow(source, target, size=None, fit_width=0):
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
            # 手机竖拍的照片靠 EXIF Orientation 标记方向；转码不写回 EXIF，
            # 不先摆正的话浏览器拿到的就是一张躺倒的图。摆正后再缩放/裁切。
            img = ImageOps.exif_transpose(img)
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
    except Exception:  # noqa: BLE001 — 图片解码或转码失败时降级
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
    rel = str(source.relative_to(_media_root())).replace(os.sep, "/")
    token = _token_for(rel, stat_result, width, height)
    target = _cache_file(token)
    if target.is_file():
        _touch(target)
        return variant_url(token, rel, width, height)
    with _VARIANT_LOCKS[int(token[:2], 16) % len(_VARIANT_LOCKS)]:
        if target.is_file():
            _touch(target)
            return variant_url(token, rel, width, height)
        try:
            cache_dir().mkdir(parents=True, exist_ok=True)
        except OSError:
            return ""
        size = (width, height) if width and height else None
        fit_width = width if size is None else 0
        with _CONVERSION_SLOTS:
            converted = _convert(source, target, size, fit_width)
        if not converted:
            return ""
        # 源文件可能在 stat 与转码之间被替换；不要把新内容写进旧 token 的缓存键。
        if not _source_token_matches(token, rel, source, width, height):
            _discard(target)
            return ""
    _schedule_prune()
    return variant_url(token, rel, width, height)


def regenerate_variant(token, rel, width=0, height=0):
    """缓存文件被清理后，按签名 URL 里的源路径/尺寸重新生成；失败返回 None。

    只给视图调用（签名已在 verify_variant 校验）；还必须确认 token 仍对应当前源版本，
    不能把替换后的新图写进旧 URL 的缓存键。写入走缓存键锁与原子替换，避免多个
    请求同时为同一个 token 转码；生成后按正常缓存路径返回。
    """
    if not TOKEN_RE.match(token or "") or not _valid_variant_rel(rel):
        return None
    try:
        width, height = int(width or 0), int(height or 0)
    except (TypeError, ValueError):
        return None
    if not _valid_variant_size(width, height):
        return None
    media_url = settings.MEDIA_URL or "/media/"
    source = _source_path(media_url.rstrip("/") + "/" + rel)
    if source is None:
        return None
    try:
        stat_result = source.stat()
    except OSError:
        return None
    if stat_result.st_size <= 0 or stat_result.st_size > MAX_SOURCE_BYTES:
        return None
    if not hmac.compare_digest(token, _token_for(rel, stat_result, width, height)):
        return None
    target = _cache_file(token)
    if target.is_file():
        _touch(target)
        return target
    with _VARIANT_LOCKS[int(token[:2], 16) % len(_VARIANT_LOCKS)]:
        if target.is_file():
            _touch(target)
            return target
        try:
            cache_dir().mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        size = (width, height) if width and height else None
        fit_width = width if size is None else 0
        with _CONVERSION_SLOTS:
            converted = _convert(source, target, size, fit_width)
        if not converted:
            return None
        if not _source_token_matches(token, rel, source, width, height):
            _discard(target)
            return None
    _schedule_prune()
    return target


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
    """兜底图的真实路径（给视图用）；token 非法 / 文件不存在返回 None。

    浏览器直接请求 /legacy/img/… 时也在这里续命：页面 HTML 可能还有几天才过期，
    但只要图被读到，就不该进 _prune 的删除窗口。
    """
    if not TOKEN_RE.match(token or ""):
        return None
    path = _cache_file(token)
    if not path.is_file():
        return None
    _touch(path)
    return path
