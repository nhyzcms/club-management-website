"""可选的原生（Rust `club_native`）图像编码内核薄封装。

只接管纯像素计算（JPEG/PNG/WebP 解码、缩放、JPEG 编码）：
- 不改变任何缓存 token、URL、HMAC 签名或文件落盘方式；
- 原生模块未安装、`NATIVE_IMAGE_ENABLED=0`、遇到原生未覆盖的格式（如 AVIF/BMP/TIFF/SVG）、
  原生解码失败或抛异常、或输出编码模式/尺寸校验不通过时，一律返回 ``None``，
  由调用方原样执行既有 Pillow 代码——最坏结果是回退成原速度，绝不产出更差的失败。
"""
from __future__ import annotations

import logging
import os
import threading
import time

logger = logging.getLogger(__name__)
_WARNING_LOCK = threading.Lock()
_LAST_WARNING: dict[tuple[str, str], float] = {}


def _warn_fallback(operation: str, reason: str, error_type: str = "") -> None:
    """Log at most once per minute per operation and reason in each worker."""
    key = (operation, reason)
    with _WARNING_LOCK:
        now = time.monotonic()
        previous = _LAST_WARNING.get(key)
        if previous is not None and now - previous < 60:
            return
        _LAST_WARNING[key] = now
    logger.warning(
        "Native image fallback: operation=%s reason=%s exception=%s",
        operation, reason, error_type or "-",
    )


def _invalid_output(operation: str) -> None:
    _warn_fallback(operation, "invalid_output")

try:
    import club_native as _club_native
except (KeyboardInterrupt, SystemExit):
    raise
except BaseException:  # noqa: BLE001 - 含动态库 ABI 不符或 PyO3 初始化 PanicException
    _club_native = None


JPEG_SOF0_BASELINE = 0xC0
JPEG_SOF2_PROGRESSIVE = 0xC2


def native_available() -> bool:
    """原生模块本身能否导入（不受环境变量开关影响）。"""
    return _club_native is not None


def is_native_enabled() -> bool:
    """运行期开关：默认开启；``NATIVE_IMAGE_ENABLED=0``（或 false/off/no）立即回退 Pillow。

    运行时每次读取环境变量，方便 `.env` / 容器重启与测试即时切换；关闭后**不需要清缓存**，
    因为两种实现共用完全相同的缓存文件名与 `ENCODER_VERSION` 契约。
    """
    flag = os.environ.get("NATIVE_IMAGE_ENABLED", "1").strip().lower()
    return _club_native is not None and flag not in ("0", "false", "off", "no")


def _jpeg_sof_info(data: bytes) -> tuple[int, int, int] | None:
    """返回 JPEG 第一个 SOF 段的 ``(marker, width, height)``；不是有效 JPEG 返回 None。

    按 JPEG 标记段长度逐段跳过，绝不在压缩数据里做 `b"\\xff\\xc2" in data` 这种会误判的子串匹配。
    入口只扫到 SOS（0xDA）即停——SOF 一定出现在扫描数据之前。
    """
    if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) < 4 or bytes(data[:2]) != b"\xff\xd8":
        return None
    data = bytes(data) if not isinstance(data, bytes) else data
    pos = 2
    n = len(data)
    while pos + 1 < n:
        if data[pos] != 0xFF:
            pos += 1
            continue
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            return None
        marker = data[pos]
        pos += 1
        if marker == 0xDA:  # SOS：后续是熵编码流，不再有帧头
            return None
        if marker == 0x00:  # 字节填充
            continue
        if marker == 0xD9 or marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue  # 无长度段标记（EOI / RSTn / TEM）
        if pos + 2 > n:
            return None
        seg_len = int.from_bytes(data[pos:pos + 2], "big")
        if seg_len < 2 or pos + seg_len > n:
            return None
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB):
            if seg_len < 7:
                return None
            height = int.from_bytes(data[pos + 3:pos + 5], "big")
            width = int.from_bytes(data[pos + 5:pos + 7], "big")
            return marker, width, height
        pos += seg_len
    return None


def jpeg_sof_marker(data: bytes) -> int | None:
    """解析 JPEG 第一个 SOF（Start Of Frame）标记字节；不是有效 JPEG 返回 None。"""
    info = _jpeg_sof_info(data)
    return info[0] if info is not None else None


def _call_native(operation, func, *args, **kwargs):
    """调用 Rust 扩展；把任何原生错误（含 PyO3 ``PanicException``）统一归一为未接管。

    PyO3 把 Rust ``panic!`` 转成 ``PanicException``，它继承 ``BaseException`` 而非 ``Exception``，
    普通 ``except Exception`` 接不住。这里除了 ``KeyboardInterrupt`` / ``SystemExit``（进程关闭
    与键盘中断信号必须继续向上传播）外一律返回 ``None``，由调用方回退 Pillow。
    """
    try:
        return func(*args, **kwargs)
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as exc:  # noqa: BLE001 - 防 PanicException 逃逸
        _warn_fallback(operation, "exception", type(exc).__name__)
        return None


def is_baseline_jpeg(data: bytes) -> bool:
    """是否为 IE6 可安全首帧解码的 baseline JPEG（SOF0，非 progressive SOF2）。"""
    return jpeg_sof_marker(data) == JPEG_SOF0_BASELINE


def is_progressive_jpeg(data: bytes) -> bool:
    """是否为 progressive JPEG（SOF2，全景层级图契约）。"""
    return jpeg_sof_marker(data) == JPEG_SOF2_PROGRESSIVE


def legacy_jpeg_bytes(
    data: bytes,
    *,
    size: tuple[int, int] | None,
    fit_width: int,
    max_edge: int,
    max_pixels: int,
    quality: int,
) -> bytes | None:
    """尝试用原生内核转一张 legacy JPEG（baseline 非隔行）。

    返回合法的 JPEG 字节表示接管成功；返回 ``None`` 表示调用方必须走 Pillow。
    """
    if not is_native_enabled() or not data:
        return None
    result = _call_native(
        "legacy",
        _club_native.legacy_jpeg_bytes,
        data,
        size=size,
        fit_width=int(fit_width),
        max_edge=int(max_edge),
        max_pixels=int(max_pixels),
        quality=int(quality),
        use_dct_scale=True,
    )
    if result is None:
        return None
    if not isinstance(result, (tuple, list)) or len(result) != 3:
        return _invalid_output("legacy")
    try:
        jpg, out_w, out_h = bytes(result[0]), int(result[1]), int(result[2])
    except (TypeError, ValueError, MemoryError):
        return _invalid_output("legacy")
    info = _jpeg_sof_info(jpg)
    if out_w <= 0 or out_h <= 0 or info is None or info[0] != JPEG_SOF0_BASELINE:
        return _invalid_output("legacy")
    # 报告尺寸必须与 JPEG SOF 帧头里实际编码的像素尺寸一致（防元数据与文件不一致）
    if info[1] != out_w or info[2] != out_h:
        return _invalid_output("legacy")
    if size is not None and (out_w != size[0] or out_h != size[1]):
        return _invalid_output("legacy")
    if size is None and fit_width and out_w > fit_width:
        return _invalid_output("legacy")
    if size is None and not fit_width and (out_w > max_edge or out_h > max_edge):
        return _invalid_output("legacy")
    return jpg


def panorama_jpegs(
    data: bytes,
    *,
    level_widths: tuple[int, ...] | list[int],
    preview_width: int,
    thumb_width: int,
    max_pixels: int,
    quality: int,
) -> tuple[list[tuple[int, int, int, bytes]], bytes, bytes] | None:
    """尝试用原生内核生成全景图层级图、预览图、缩略图（全部 progressive JPEG）。

    返回 ``([(z, w, h, jpeg_bytes), ...] 按 z 升序, preview_bytes, thumb_bytes)`` 或 ``None``。
    """
    if not is_native_enabled() or not data:
        return None
    result = _call_native(
        "panorama",
        _club_native.panorama_jpegs_bytes,
        data,
        level_widths=[int(w) for w in level_widths],
        preview_width=int(preview_width),
        thumb_width=int(thumb_width),
        max_pixels=int(max_pixels),
        quality=int(quality),
    )
    if result is None:
        return None
    if not isinstance(result, (tuple, list)) or len(result) != 3:
        return _invalid_output("panorama")
    try:
        raw_levels, preview_raw, thumb_raw = result
        preview_bytes, thumb_bytes = bytes(preview_raw), bytes(thumb_raw)
        raw_levels = list(raw_levels)
    except (TypeError, ValueError, MemoryError):
        return _invalid_output("panorama")
    prev_info = _jpeg_sof_info(preview_bytes)
    th_info = _jpeg_sof_info(thumb_bytes)
    if not prev_info or prev_info[0] != JPEG_SOF2_PROGRESSIVE or prev_info[1] <= 0 or prev_info[2] <= 0:
        return _invalid_output("panorama")
    if not th_info or th_info[0] != JPEG_SOF2_PROGRESSIVE or th_info[1] <= 0 or th_info[2] <= 0:
        return _invalid_output("panorama")
    if prev_info[1] > int(preview_width) or th_info[1] > int(thumb_width):
        return _invalid_output("panorama")
    if not raw_levels:
        return _invalid_output("panorama")
    levels: list[tuple[int, int, int, bytes]] = []
    for expected_z, item in enumerate(raw_levels):
        if not isinstance(item, (tuple, list)) or len(item) != 4:
            return _invalid_output("panorama")
        try:
            z, w, h = int(item[0]), int(item[1]), int(item[2])
            jpg = bytes(item[3])
        except (TypeError, ValueError, MemoryError):
            return _invalid_output("panorama")
        info = _jpeg_sof_info(jpg)
        if z != expected_z or w <= 0 or h <= 0 or info is None:
            return _invalid_output("panorama")
        if info[0] != JPEG_SOF2_PROGRESSIVE or info[1] != w or info[2] != h:
            return _invalid_output("panorama")
        levels.append((z, w, h, jpg))
    return levels, preview_bytes, thumb_bytes
