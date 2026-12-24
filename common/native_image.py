"""可选的原生（Rust `club_native`）图像编码内核薄封装。

只接管纯像素计算（JPEG/PNG/WebP 解码、缩放、JPEG 编码）：
- 不改变任何缓存 token、URL、HMAC 签名或文件落盘方式；
- 原生模块未安装、`NATIVE_IMAGE_ENABLED=0`、遇到原生未覆盖的格式（如 AVIF/BMP/TIFF/SVG）、
  原生解码失败或抛异常、或输出编码模式/尺寸校验不通过时，一律返回 ``None``，
  由调用方原样执行既有 Pillow 代码——最坏结果是回退成原速度，绝不产出更差的失败。
"""
from __future__ import annotations

import os

try:
    import club_native as _club_native
except Exception:  # noqa: BLE001 - 本机未编译 Rust 扩展或动态库 ABI 不匹配时直接走 Pillow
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


def jpeg_sof_marker(data: bytes) -> int | None:
    """解析 JPEG 第一个 SOF（Start Of Frame）标记字节；不是有效 JPEG 返回 None。

    按 JPEG 标记段长度逐段跳过，绝不在压缩数据里做 `b"\\xff\\xc2" in data` 这种会误判的子串匹配。
    入口只扫到 SOS（0xDA）即停——SOF 一定出现在扫描数据之前。
    """
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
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
        if marker == 0xD9 or marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue  # 无长度段标记（EOI / RSTn / TEM）
        if pos + 2 > n:
            return None
        seg_len = int.from_bytes(data[pos:pos + 2], "big")
        if seg_len < 2 or pos + seg_len > n:
            return None
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB):
            return marker
        pos += seg_len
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
    try:
        result = _club_native.legacy_jpeg_bytes(
            data,
            size=size,
            fit_width=int(fit_width),
            max_edge=int(max_edge),
            max_pixels=int(max_pixels),
            quality=int(quality),
            use_dct_scale=True,
        )
    except Exception:  # noqa: BLE001 - 原生扩展任何意外都不允许外溢成页面 500
        return None
    if not result:
        return None
    jpg, out_w, out_h = result
    if out_w <= 0 or out_h <= 0 or not is_baseline_jpeg(jpg):
        return None
    if size is not None and (out_w != size[0] or out_h != size[1]):
        return None
    if size is None and fit_width and out_w > fit_width:
        return None
    if size is None and not fit_width and (out_w > max_edge or out_h > max_edge):
        return None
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
    try:
        result = _club_native.panorama_jpegs_bytes(
            data,
            level_widths=[int(w) for w in level_widths],
            preview_width=int(preview_width),
            thumb_width=int(thumb_width),
            max_pixels=int(max_pixels),
            quality=int(quality),
        )
    except Exception:  # noqa: BLE001
        return None
    if not result:
        return None
    raw_levels, preview_bytes, thumb_bytes = result
    if not is_progressive_jpeg(preview_bytes) or not is_progressive_jpeg(thumb_bytes):
        return None
    expected_zs = list(range(len(raw_levels)))
    actual_zs = [int(z) for z, _, _, _ in raw_levels]
    if actual_zs != expected_zs or not expected_zs:
        return None
    levels: list[tuple[int, int, int, bytes]] = []
    for z, w, h, jpg in raw_levels:
        if w <= 0 or h <= 0 or not is_progressive_jpeg(jpg):
            return None
        levels.append((int(z), int(w), int(h), jpg))
    return levels, preview_bytes, thumb_bytes
