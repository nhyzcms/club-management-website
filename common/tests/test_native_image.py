"""原生 Rust 图像内核（`club_native`）与 Pillow 回退路径的契约测试。

无论运行环境是否安装了 Rust 扩展，本文件测试都应全部通过：
- 无扩展环境测 mock 开关、回退与 SOF 标记解析；
- 有扩展环境额外跑真实 Rust 与 Pillow 的逐字节 URL/token/尺寸契约对拍；
- CI 的 `backend` job 会设置 ``REQUIRE_NATIVE_IMAGE=1``，强制要求扩展已编译装好，
  防止「忘了拷 `.so` → 全部静默走 Pillow → 测试照样全绿」。
"""
from __future__ import annotations

import io
import os
import struct
import tempfile
import zlib
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import TestCase, override_settings
from PIL import Image, ImageDraw

from common import native_image
from legacy import images as legacy_images
from about.models import Panorama
from about.services import process_panorama
from about.tiling import build_native_tiles


def _make_jpeg_bytes(width, height, *, progressive=False, quality=85, exif_orientation=None, color=(32, 140, 210)):
    im = Image.new("RGB", (width, height), color)
    draw = ImageDraw.Draw(im)
    for x in range(0, max(1, width - 8), 41):
        y = (x * 7) % max(1, height - 8)
        draw.rectangle((x, y, min(width - 1, x + 8), min(height - 1, y + 8)), fill=(240, 120, 40))
    buf = io.BytesIO()
    kwargs = {"quality": quality, "progressive": progressive}
    if exif_orientation is not None:
        exif = Image.Exif()
        exif[274] = exif_orientation
        kwargs["exif"] = exif
    im.save(buf, "JPEG", **kwargs)
    return buf.getvalue()


def _make_png_rgba_bytes(width, height):
    im = Image.new("RGBA", (width, height), (200, 30, 60, 128))
    draw = ImageDraw.Draw(im)
    draw.rectangle((0, 0, width // 2, height - 1), fill=(20, 180, 90, 0))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def _psnr(a_bytes: bytes, b_bytes: bytes) -> float:
    import math

    a = Image.open(io.BytesIO(a_bytes)).convert("RGB")
    b = Image.open(io.BytesIO(b_bytes)).convert("RGB")
    if a.size != b.size:
        return 0.0
    # 抽样计算 PSNR（大图全量逐点算在测试里没必要）
    pa, pb = a.tobytes(), b.tobytes()
    step = 3
    sse = 0
    count = 0
    for i in range(0, len(pa), step):
        for c in range(3):
            d = pa[i + c] - pb[i + c]
            sse += d * d
            count += 1
    if sse == 0:
        return 99.0
    return 10 * math.log10(255 * 255 * count / sse)


def _mae(a_bytes: bytes, b_bytes: bytes) -> float:
    a = Image.open(io.BytesIO(a_bytes)).convert("RGB")
    b = Image.open(io.BytesIO(b_bytes)).convert("RGB")
    if a.size != b.size:
        return 255.0
    pa, pb = a.tobytes(), b.tobytes()
    return sum(abs(pa[i] - pb[i]) for i in range(len(pa))) / len(pa)


def _make_asym_rgb(width: int, height: int) -> Image.Image:
    """带方向不对称色块的测试图，用来抓镜像/转置方向错误（EXIF 2/4/5/7 极易互换）。"""
    im = Image.new("RGB", (width, height), (30, 60, 120))
    px = im.load()
    for y in range(height):
        for x in range(width):
            px[x, y] = (int(200 * x / max(1, width - 1)), int(180 * y / max(1, height - 1)), 70)
    rw, rh = max(4, width // 12), max(4, height // 12)
    for y in range(rh):
        for x in range(rw):
            px[x, y] = (255, 0, 0)  # 左上：纯红
    for y in range(rh):
        for x in range(width - rw, width):
            px[x, y] = (0, 255, 0)  # 右上：纯绿
    return im


def _make_png16(color_type: int, width: int, height: int) -> bytes:
    """构造 16-bit PNG：color_type=0 灰度、2 真彩、6 灰度外的 RGBA（4 通道）。"""
    channels = {0: 1, 2: 3, 6: 4}[color_type]
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # filter None
        for x in range(width):
            for c in range(channels):
                sample = 1200 + ((x * 1500 + y * 997 + c * 7777) % 48000)
                rows.extend(struct.pack(">H", sample))

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 16, color_type, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(rows)))
        + chunk(b"IEND", b"")
    )


class _SimulatedRustPanic(BaseException):
    """模拟 PyO3 的 `PanicException`（继承 BaseException 而非 Exception）。"""


class JpegMarkerAndSwitchTest(TestCase):
    """SOF 解析与 NATIVE_IMAGE_ENABLED 开关语义（不依赖真实 Rust 扩展）。"""

    def test_baseline_and_progressive_markers_distinguished(self):
        base = _make_jpeg_bytes(80, 60, progressive=False)
        prog = _make_jpeg_bytes(80, 60, progressive=True)
        self.assertEqual(native_image.jpeg_sof_marker(base), native_image.JPEG_SOF0_BASELINE)
        self.assertEqual(native_image.jpeg_sof_marker(prog), native_image.JPEG_SOF2_PROGRESSIVE)
        self.assertTrue(native_image.is_baseline_jpeg(base))
        self.assertFalse(native_image.is_baseline_jpeg(prog))
        self.assertTrue(native_image.is_progressive_jpeg(prog))
        self.assertFalse(native_image.is_progressive_jpeg(base))

    def test_marker_inside_entropy_like_app_segment_not_misread(self):
        """熵数据/元数据段里塞 0xFFC2 字节，也不能把 baseline 误判成 progressive。"""
        raw = bytearray(_make_jpeg_bytes(40, 30, progressive=False))
        # 在 SOI 后插一段 APP13 私有数据，内容里专门放 0xFF 0xC2
        payload = b"\xff\xc2\xff\xc0" * 10
        app13 = b"\xff\xed" + (len(payload) + 2).to_bytes(2, "big") + payload
        fake = bytes(raw[:2]) + app13 + bytes(raw[2:])
        self.assertEqual(native_image.jpeg_sof_marker(fake), native_image.JPEG_SOF0_BASELINE)
        self.assertIsNone(native_image.jpeg_sof_marker(b"not a jpeg"))
        self.assertIsNone(native_image.jpeg_sof_marker(b"\xff\xd8\xff\xda\x00\x08" + b"\xff\xc2" * 20))

    def test_env_switch_controls_enablement_and_parses_falsy_values(self):
        fake_module = mock.Mock()
        with mock.patch.object(native_image, "_club_native", fake_module):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("NATIVE_IMAGE_ENABLED", None)
                self.assertTrue(native_image.is_native_enabled())
            for val in ("0", "false", "OFF", " no "):
                with mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": val}):
                    self.assertFalse(native_image.is_native_enabled())
            with mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": "1"}):
                self.assertTrue(native_image.is_native_enabled())

        with mock.patch.object(native_image, "_club_native", None):
            with mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": "1"}):
                self.assertFalse(native_image.is_native_enabled())

    def test_native_fallback_logs_invalid_output_once_and_ignores_declines(self):
        module = mock.Mock()
        module.legacy_jpeg_bytes.side_effect = [None, (), ()]
        with (
            mock.patch.object(native_image, "_club_native", module),
            mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": "1"}),
            mock.patch.dict(native_image._LAST_WARNING, clear=True),
            self.assertLogs(native_image.logger, level="WARNING") as logs,
        ):
            for _ in range(3):
                result = native_image.legacy_jpeg_bytes(
                    b"input", size=None, fit_width=512, max_edge=512,
                    max_pixels=1_000_000, quality=82,
                )
                self.assertIsNone(result)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("reason=invalid_output", logs.records[0].getMessage())

    def test_wrapper_rejects_progressive_output_from_native(self):
        """即使底层 Rust 返回值被篡改/传错，Python 包装层也绝不放行 progressive 给 legacy。"""
        prog = _make_jpeg_bytes(40, 30, progressive=True)
        fake_module = mock.Mock()
        fake_module.legacy_jpeg_bytes.return_value = (prog, 40, 30)
        with mock.patch.object(native_image, "_club_native", fake_module), \
                mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": "1"}):
            out = native_image.legacy_jpeg_bytes(
                b"anything", size=None, fit_width=700, max_edge=1600, max_pixels=40_000_000, quality=82,
            )
            self.assertIsNone(out)

    def test_legacy_convert_falls_back_when_native_fails_or_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "legacy-cache").mkdir()
            src = tmp_path / "src.jpg"
            src.write_bytes(_make_jpeg_bytes(1600, 1000))
            with override_settings(DATA_DIR=tmp_path):
                for side_effect in (None, RuntimeError("boom")):
                    dst = tmp_path / f"out_{type(side_effect).__name__}.jpg"
                    with mock.patch.object(native_image, "_club_native") as fake_mod:
                        fake_mod.legacy_jpeg_bytes.side_effect = side_effect
                        fake_mod.legacy_jpeg_bytes.return_value = None
                        with mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": "1"}):
                            ok = legacy_images._convert(src, dst, size=None, fit_width=700)
                    self.assertTrue(ok)
                    self.assertTrue(dst.is_file())
                    with Image.open(dst) as im:
                        self.assertEqual(im.size, (700, 438))

    def test_env_zero_never_calls_native_in_legacy_convert(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "legacy-cache").mkdir()
            src = tmp_path / "src.jpg"
            src.write_bytes(_make_jpeg_bytes(1600, 1000))
            with override_settings(DATA_DIR=tmp_path), \
                    mock.patch.object(native_image, "_club_native") as fake_mod, \
                    mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": "0"}):
                ok = legacy_images._convert(src, tmp_path / "legacy-cache" / "x.jpg", size=None, fit_width=700)
                self.assertTrue(ok)
                fake_mod.legacy_jpeg_bytes.assert_not_called()

    def test_base_exception_panic_falls_back_for_legacy_and_panorama(self):
        """PyO3 的 PanicException 是 BaseException 子类，绝不能穿透回退层让请求失败或卡 processing。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "src.jpg"
            src.write_bytes(_make_jpeg_bytes(1600, 1000))

            # 1) legacy _convert：原生抛 BaseException 子类时回退 Pillow 并产出正确 JPEG
            with override_settings(DATA_DIR=tmp_path / "data"), \
                    mock.patch.object(native_image, "_club_native") as fake_mod, \
                    mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": "1"}):
                fake_mod.legacy_jpeg_bytes.side_effect = _SimulatedRustPanic("boom in jpeg")
                dst = legacy_images.cache_dir() / "ok.jpg"
                legacy_images.cache_dir().mkdir(parents=True, exist_ok=True)
                self.assertTrue(legacy_images._convert(src, dst, size=None, fit_width=700))
                with Image.open(dst) as im:
                    self.assertEqual(im.size, (700, 438))
                self.assertTrue(native_image.is_baseline_jpeg(dst.read_bytes()))

                # 2) panorama：原生抛 BaseException 子类时 native_image.panorama_jpegs 返回 None
                fake_mod.panorama_jpegs_bytes.side_effect = _SimulatedRustPanic("boom in pano")
                self.assertIsNone(
                    native_image.panorama_jpegs(
                        _make_jpeg_bytes(2048, 1024),
                        level_widths=(1024, 2048),
                        preview_width=1024,
                        thumb_width=640,
                        max_pixels=200_000_000,
                        quality=82,
                    )
                )

            # 3) 全景整链路 process_panorama：原生 panic 不卡在 STATUS_PROCESSING，最终 READY 且层级正确
            mroot = tmp_path / "media_pano"
            mroot.mkdir()
            raw_2k = _make_jpeg_bytes(2048, 1024)
            with override_settings(MEDIA_ROOT=mroot, DATA_DIR=tmp_path / "data_pano"), \
                    mock.patch.object(native_image, "_club_native") as fake_mod, \
                    mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": "1"}):
                fake_mod.panorama_jpegs_bytes.side_effect = _SimulatedRustPanic("panic inside pano native")
                p = Panorama.objects.create(
                    title="panic_fallback", source_name="s.jpg", status=Panorama.STATUS_PROCESSING,
                )
                p.source.save("s.jpg", ContentFile(raw_2k), save=False)
                p.save(update_fields=["source"])
                process_panorama(p)
                p.refresh_from_db()
                self.assertEqual(p.status, Panorama.STATUS_READY, p.error)
                self.assertEqual(p.error, "")
                self.assertEqual([lv["z"] for lv in p.tile_levels], [0, 1])
                self.assertEqual([lv["width"] for lv in p.tile_levels], [1024, 2048])

    def test_keyboard_interrupt_and_system_exit_are_not_swallowed(self):
        """运维中断与进程退出信号必须照常向上抛，不能被原生兜底吞掉。"""
        for signal_exc in (KeyboardInterrupt(), SystemExit(0)):
            with mock.patch.object(native_image, "_club_native") as fake_mod, \
                    mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": "1"}):
                fake_mod.legacy_jpeg_bytes.side_effect = signal_exc
                with self.assertRaises(type(signal_exc)):
                    native_image.legacy_jpeg_bytes(
                        b"x", size=None, fit_width=700, max_edge=1600, max_pixels=40_000_000, quality=82,
                    )
                fake_mod.panorama_jpegs_bytes.side_effect = signal_exc
                with self.assertRaises(type(signal_exc)):
                    native_image.panorama_jpegs(
                        b"x", level_widths=(1024,), preview_width=1024, thumb_width=640,
                        max_pixels=200_000_000, quality=82,
                    )

    def test_wrapper_rejects_sof_dimensions_mismatching_reported_dims(self):
        """Rust 报告的宽高若与真实 JPEG SOF 帧头像素宽高不一致，必须拒绝并回退。"""
        jpg_40_30 = _make_jpeg_bytes(40, 30, progressive=False)
        prog_20_10 = _make_jpeg_bytes(20, 10, progressive=True)
        prog_1024_512 = _make_jpeg_bytes(1024, 512, progressive=True)

        with mock.patch.object(native_image, "_club_native") as fake_mod, \
                mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": "1"}):
            fake_mod.legacy_jpeg_bytes.return_value = (jpg_40_30, 41, 30)
            self.assertIsNone(
                native_image.legacy_jpeg_bytes(
                    b"input", size=None, fit_width=700, max_edge=1600, max_pixels=40_000_000, quality=82,
                )
            )
            fake_mod.panorama_jpegs_bytes.return_value = (
                [(0, 21, 10, prog_20_10)], prog_1024_512, prog_20_10,
            )
            self.assertIsNone(
                native_image.panorama_jpegs(
                    b"input", level_widths=(1024,), preview_width=1024, thumb_width=640,
                    max_pixels=200_000_000, quality=82,
                )
            )


class NativeExtensionRealTest(TestCase):
    """真实 Rust 扩展与 Pillow 的端到端对拍（无扩展时 skip；CI 设 REQUIRE_NATIVE_IMAGE=1 强制要求）。"""

    def setUp(self):
        if os.environ.get("REQUIRE_NATIVE_IMAGE") == "1" and not native_image.native_available():
            self.fail("REQUIRE_NATIVE_IMAGE=1 但 club_native 扩展未能导入——拒绝静默回退 Pillow")
        if not native_image.native_available():
            self.skipTest("club_native 扩展未安装，跳过真实 Rust 对拍")
        # 真实内核测试始终测「原生开启」路径；开关关闭的回退语义由 JpegMarkerAndSwitchTest 覆盖。
        _env_patcher = mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": "1"})
        _env_patcher.start()
        self.addCleanup(_env_patcher.stop)

    def _convert_both(self, src: Path, size=None, fit_width=0):
        out = {}
        for label, enabled in (("py", "0"), ("rs", "1")):
            base = src.parent / f"data_{label}_{size}_{fit_width}"
            with override_settings(DATA_DIR=base), mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": enabled}):
                legacy_images.cache_dir().mkdir(parents=True, exist_ok=True)
                target = legacy_images.cache_dir() / f"{label}.jpg"
                ok = legacy_images._convert(src, target, size=size, fit_width=fit_width)
                out[label] = (ok, target)
        return out["py"], out["rs"]

    def test_jpeg_variants_baseline_dims_and_token_url_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cases = [
                (_make_jpeg_bytes(4000, 3000), None, 700, (700, 525)),
                (_make_jpeg_bytes(4000, 3000), None, 520, (520, 390)),
                (_make_jpeg_bytes(4000, 3000), (400, 300), 0, (400, 300)),
                (_make_jpeg_bytes(4000, 3000), None, 0, (1600, 1200)),
                (_make_jpeg_bytes(3000, 2000, exif_orientation=6), None, 700, (700, 1050)),
                # 奇数比例触发银行家舍入，验证 `<img width height>` 不会与 Pillow 差 1px
                (_make_jpeg_bytes(3201, 2137), None, 700, (700, int(round(2137 * (700 / 3201))))),
                (_make_jpeg_bytes(3213, 2149), None, 700, (700, int(round(2149 * (700 / 3213))))),
                (_make_jpeg_bytes(480, 360), None, 0, (480, 360)),
                (_make_jpeg_bytes(480, 360), None, 700, (480, 360)),
            ] + [
                (_make_jpeg_bytes(w0, h0), None, 700, (700, max(1, int(round(h0 * (700 / float(w0)))))))
                for w0, h0 in (
                    (2001, 1000), (2001, 1111), (3007, 2001), (4093, 3071),
                    (5003, 3337), (6001, 3999), (8191, 2731), (3200, 2135),
                )
            ] + [
                # expected_dims=None 时只强制「Rust 尺寸 == Pillow 尺寸」（含 thumbnail 银行家边界）
                (_make_jpeg_bytes(w0, h0), None, 0, None)
                for w0, h0 in ((3201, 2137), (2001, 1001), (1601, 901), (2503, 1251))
            ]
            for idx, (raw, size, fit_w, expected_dims) in enumerate(cases):
                src = tmp_path / f"case_{idx}.jpg"
                src.write_bytes(raw)
                st = src.stat()
                rel = src.name
                token = legacy_images._token_for(rel, st, fit_w if size is None else size[0], 0 if size is None else size[1])

                (ok_py, dst_py), (ok_rs, dst_rs) = self._convert_both(src, size=size, fit_width=fit_w)
                self.assertTrue(ok_py and ok_rs, f"case {idx} failed to convert")
                self.assertTrue(native_image.is_baseline_jpeg(dst_rs.read_bytes()))
                with Image.open(dst_rs) as im_rs, Image.open(dst_py) as im_py:
                    if expected_dims is not None:
                        self.assertEqual(im_rs.size, expected_dims, f"case {idx} native dims mismatch")
                    self.assertEqual(im_py.size, im_rs.size, f"case {idx} py vs rs dims mismatch")
                    self.assertFalse(im_rs.info.get("progressive"), f"case {idx} progressive leaked to legacy")
                    self.assertEqual(im_rs.mode, "RGB")
                # 缓存文件名与 token/URL 契约完全不受实现影响
                url = legacy_images.variant_url(token, rel, fit_w if size is None else size[0], 0 if size is None else size[1])
                qs = parse_qs(urlparse(url).query)
                parsed = legacy_images.verify_variant(
                    token,
                    qs["src"][0],
                    fit_w if size is None else size[0],
                    0 if size is None else size[1],
                    qs["sig"][0],
                )
                self.assertEqual(parsed, (rel, fit_w if size is None else size[0], 0 if size is None else size[1]))
                self.assertGreater(_psnr(dst_py.read_bytes(), dst_rs.read_bytes()), 24.0)

    def test_prepare_and_regenerate_share_cache_across_modes(self):
        """同一张图先用 Rust 生成缓存，再切 Pillow 命中；URL/token 不变且均无需清缓存。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            media_root = tmp_path / "media"
            (media_root / "news").mkdir(parents=True)
            src = media_root / "news" / "cover.jpg"
            src.write_bytes(_make_jpeg_bytes(3000, 2000))
            url_path = "/media/news/cover.jpg"
            with override_settings(MEDIA_ROOT=media_root, DATA_DIR=tmp_path / "data"):
                with mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": "1"}):
                    url_rs = legacy_images.scaled_url(url_path, 700)
                # 切回 Pillow：缓存文件仍在，命中同一 URL，不重写文件字节
                cached_file = legacy_images.cache_dir() / (__import__("pathlib").Path(url_rs[0].split("?", 1)[0]).stem + ".jpg")
                before_bytes = cached_file.read_bytes()
                with mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": "0"}):
                    url_py = legacy_images.scaled_url(url_path, 700)
                self.assertEqual(url_rs, url_py)
                self.assertEqual(cached_file.read_bytes(), before_bytes)
                # 删掉缓存后用 Pillow 重建：URL 完全一致
                cached_file.unlink()
                with mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": "0"}):
                    url_py_regen = legacy_images.scaled_url(url_path, 700)
                self.assertEqual(url_rs, url_py_regen)

    def test_transparent_png_white_background(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "rgba.png"
            src.write_bytes(_make_png_rgba_bytes(1920, 1080))
            (ok_py, dst_py), (ok_rs, dst_rs) = self._convert_both(src, size=None, fit_width=700)
            self.assertTrue(ok_py and ok_rs)
            with Image.open(dst_rs) as im:
                self.assertEqual(im.mode, "RGB")
                # 左上完全透明像素叠白后应接近 (255,255,255)
                self.assertGreater(sum(im.getpixel((10, 10))) / 3, 245)

    def test_pixel_bomb_and_corrupt_rejected_by_both(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with override_settings(DATA_DIR=tmp_path / "data"):
                # 伪造 SOF0 头尺寸 8000x6000 = 48MP > 40MP 上限，文件本身并非真像素解码炸弹
                fake_bomb = bytearray(_make_jpeg_bytes(100, 100))
                sof = fake_bomb.find(b"\xff\xc0")
                self.assertGreater(sof, 0)
                fake_bomb[sof + 5:sof + 7] = (6000).to_bytes(2, "big")
                fake_bomb[sof + 7:sof + 9] = (8000).to_bytes(2, "big")
                bomb = tmp_path / "bomb.jpg"
                bomb.write_bytes(bytes(fake_bomb))
                self.assertFalse(legacy_images._convert_pillow(bomb, tmp_path / "data" / "b1.jpg"))
                with mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": "1"}):
                    self.assertFalse(legacy_images._convert(bomb, tmp_path / "data" / "b2.jpg"))
                self.assertFalse((tmp_path / "data" / "b2.jpg").exists())

                bad = tmp_path / "corrupt.jpg"
                bad.write_bytes(b"\xff\xd8\xff\xe0\x00\x10not really jpeg at all")
                with mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": "1"}):
                    self.assertFalse(legacy_images._convert(bad, tmp_path / "data" / "bad.jpg"))

    def test_avif_falls_back_to_pillow_and_stays_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            im = Image.new("RGB", (800, 600), (30, 120, 200))
            src = tmp_path / "sample.avif"
            try:
                im.save(src, "AVIF")
            except Exception as exc:  # noqa: BLE001
                self.skipTest(f"本机 Pillow 不支持 AVIF 编码：{exc}")
            with override_settings(DATA_DIR=tmp_path / "data"):
                legacy_images.cache_dir().mkdir(parents=True, exist_ok=True)
                target = legacy_images.cache_dir() / "avif.jpg"
                with mock.patch.object(native_image._club_native, "legacy_jpeg_bytes", wraps=native_image._club_native.legacy_jpeg_bytes) as native_fn:
                    ok = legacy_images._convert(src, target, size=None, fit_width=700)
                    native_fn.assert_called_once()  # 原生明确返回 None（未接管），再落到 Pillow
                self.assertTrue(ok)
                self.assertTrue(native_image.is_baseline_jpeg(target.read_bytes()))

    def test_panorama_native_progressive_and_levels_match_pillow(self):
        raw_4k = _make_jpeg_bytes(4096, 2048)
        # 非标准比例直接测底层 tiling 函数，核对逐级减半与银行家舍入
        native_odd = build_native_tiles(_make_jpeg_bytes(4000, 1333), "panorama/tiles/odd_test")
        self.assertIsNotNone(native_odd)
        levels_odd, preview_odd, thumb_odd = native_odd
        self.assertEqual([r["width"] for r in levels_odd], [1024, 2048])
        for r in levels_odd:
            self.assertGreater(r["height"], 0)
            jpg_data = default_storage.open(f"panorama/tiles/odd_test/{r['z']}.jpg").read()
            self.assertTrue(native_image.is_progressive_jpeg(jpg_data))
            self.assertEqual(Image.open(io.BytesIO(jpg_data)).size, (r["width"], r["height"]))
        self.assertEqual(Image.open(io.BytesIO(preview_odd)).size, (1024, int(round(1024 * 1333 / 4000))))
        self.assertEqual(Image.open(io.BytesIO(thumb_odd)).size, (640, int(round(640 * 1333 / 4000))))

        # 通过真实 process_panorama 全链路对拍两种模式生成的层级清单与 progressive 契约
        records = {}
        for label, enabled in (("py", "0"), ("rs", "1")):
            mroot = Path(tempfile.mkdtemp(prefix=f"pn_{label}_"))
            self.addCleanup(lambda p=mroot: __import__("shutil").rmtree(p, ignore_errors=True))
            with override_settings(MEDIA_ROOT=mroot, DATA_DIR=mroot), mock.patch.dict(os.environ, {"NATIVE_IMAGE_ENABLED": enabled}):
                p = Panorama.objects.create(title=f"t_{label}", source_name="s.jpg", status=Panorama.STATUS_PROCESSING)
                p.source.save("s.jpg", ContentFile(raw_4k), save=False)
                p.save(update_fields=["source"])
                process_panorama(p)
                p.refresh_from_db()
                self.assertEqual(p.status, Panorama.STATUS_READY, p.error)
                tile_files = []
                for entry in p.tile_levels:
                    name = f"{p.tile_dir}/{entry['z']}.jpg"
                    data = default_storage.open(name).read()
                    self.assertTrue(native_image.is_progressive_jpeg(data))
                    tile_files.append((entry["z"], Image.open(io.BytesIO(data)).size))
                preview_img = Image.open(io.BytesIO(default_storage.open(p.preview_name).read()))
                thumb_img = Image.open(io.BytesIO(default_storage.open(p.thumb_name).read()))
                self.assertTrue(native_image.is_progressive_jpeg(default_storage.open(p.preview_name).read()))
                self.assertTrue(native_image.is_progressive_jpeg(default_storage.open(p.thumb_name).read()))
                records[label] = (p.tile_levels, tile_files, preview_img.size, thumb_img.size)
        self.assertEqual(records["py"], records["rs"])
        self.assertEqual([x["z"] for x in records["rs"][0]], [0, 1, 2])

    def test_panorama_half_decode_preserves_geometry_and_checks_original_pixel_limit(self):
        width, height = 2048, 1024
        source = _make_jpeg_bytes(width, height)
        kwargs = dict(level_widths=(256, 512, 1024), preview_width=512, thumb_width=256, quality=82)
        result = native_image.panorama_jpegs(source, max_pixels=width * height, **kwargs)
        self.assertIsNotNone(result)
        levels, preview, thumb = result
        self.assertEqual([item[:3] for item in levels], [(0, 256, 128), (1, 512, 256), (2, 1024, 512)])
        for jpg in [item[3] for item in levels] + [preview, thumb]:
            self.assertTrue(native_image.is_progressive_jpeg(jpg))
        with Image.open(io.BytesIO(preview)) as image:
            self.assertEqual(image.size, (512, 256))
        with Image.open(io.BytesIO(thumb)) as image:
            self.assertEqual(image.size, (256, 128))
        self.assertIsNone(native_image.panorama_jpegs(source, max_pixels=width * height - 1, **kwargs))

    def test_16bit_png_falls_back_to_pillow_identical_output(self):
        """16-bit PNG 值域在 Pillow 与 Rust 中映射不同，原生必须主动让给 Pillow 使产物字节一致。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            for color_type in (0, 2, 6):
                src = tmp_path / f"png16_{color_type}.png"
                src.write_bytes(_make_png16(color_type, 240, 120))
                with override_settings(DATA_DIR=tmp_path / f"data_{color_type}"), \
                        mock.patch.object(
                            native_image._club_native,
                            "legacy_jpeg_bytes",
                            wraps=native_image._club_native.legacy_jpeg_bytes,
                        ) as native_fn:
                    legacy_images.cache_dir().mkdir(parents=True, exist_ok=True)
                    dst_rs = tmp_path / f"rs_{color_type}.jpg"
                    self.assertTrue(legacy_images._convert(src, dst_rs, size=None, fit_width=700))
                    # 原生被调用过但返回 None，随后由 Pillow 接管
                    native_fn.assert_called_once()

                with override_settings(DATA_DIR=tmp_path / f"data_py_{color_type}"):
                    legacy_images.cache_dir().mkdir(parents=True, exist_ok=True)
                    dst_py = tmp_path / f"py_{color_type}.jpg"
                    self.assertTrue(legacy_images._convert_pillow(src, dst_py, size=None, fit_width=700))

                self.assertEqual(dst_rs.read_bytes(), dst_py.read_bytes())

    def test_exif_orientations_one_to_eight_match_pillow_layout(self):
        """EXIF 1..8（含最容易翻转错的 2/4/5/7）尺寸与像素布局必须与 Pillow exif_transpose 一致。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            for orient in range(1, 9):
                im = _make_asym_rgb(800, 500)
                exif = Image.Exif()
                exif[274] = orient
                src = tmp_path / f"exif_{orient}.jpg"
                im.save(src, "JPEG", quality=92, exif=exif)

                (ok_py, dst_py), (ok_rs, dst_rs) = self._convert_both(src, size=None, fit_width=400)
                self.assertTrue(ok_py and ok_rs)
                with Image.open(dst_py) as a, Image.open(dst_rs) as b:
                    self.assertEqual(a.size, b.size, f"EXIF {orient} dims mismatch")
                self.assertLess(
                    _mae(dst_py.read_bytes(), dst_rs.read_bytes()), 5.0,
                    f"EXIF {orient} pixel orientation differs from Pillow",
                )

    def test_cover_crop_boundary_roundtrip_never_returns_none(self):
        """极端长宽比 cover 时未裁边直接取原尺寸，不能因浮点 +1e-13 越界误回退 Pillow。"""
        cases = [
            (1839, 1827, (110, 277)),
            (1839, 1827, (277, 110)),
            (1839, 1827, (50, 800)),
            (1839, 1827, (800, 50)),
            (4099, 2051, (320, 180)),
            (4099, 2051, (180, 320)),
            (2400, 1601, (160, 160)),
        ]
        for w0, h0, size in cases:
            raw = _make_jpeg_bytes(w0, h0)
            out = native_image.legacy_jpeg_bytes(
                raw, size=size, fit_width=0, max_edge=1600, max_pixels=40_000_000, quality=82,
            )
            self.assertIsNotNone(out, f"cover {size} on {w0}x{h0} unexpectedly returned None")
            self.assertTrue(native_image.is_baseline_jpeg(out))
            with Image.open(io.BytesIO(out)) as im:
                self.assertEqual(im.size, size)
