//! 原生图像编码内核（PyO3 `abi3-py314` 扩展，Python 导入名为 `club_native`）。
//!
//! 设计边界（纯内存进、纯字节出）：
//! - 不碰文件系统、不碰数据库、不碰 Django 对象；
//! - 所有解码 / EXIF 摆正 / Lanczos3 缩放 / JPEG 编码都在 `py.detach()`（释放 GIL）内执行；
//! - 仅原生处理 JPEG / PNG / WebP；AVIF、BMP、TIFF、GIF、SVG 等一律返回 `None`，
//!   由 Python 调用方无感回退到 Pillow 原路径。
//!
//! 两个入口的编码参数刻意分开，不靠调用顺序上的布尔开关猜测：
//! - `legacy_jpeg_bytes`：**始终 baseline（SOF0、非 progressive）**，对应 IE6 首帧不拉伸的契约；
//! - `panorama_jpegs_bytes`：**始终 progressive（SOF2）+ optimize**，对应 Marzipano 层级图。

use std::io::{BufReader, Cursor};

use fast_image_resize as fir;
use fir::images::{Image as FirImage, ImageRef as FirImageRef};
use image::metadata::Orientation;
use image::{DynamicImage, ImageReader, RgbImage};
use jpeg_encoder::{ColorType as JpegColorType, Encoder as JpegEncoder, SamplingFactor};
use pyo3::prelude::*;
use zune_jpeg::zune_core::colorspace::ColorSpace;
use zune_jpeg::zune_core::options::{DecoderOptions, JpegScale};
use zune_jpeg::JpegDecoder;

const ABI_VERSION: u32 = 1;

/// 稳定的接口版本与基本自测，供镜像冒烟测试与 Python 测试确认扩展真的加载了。
#[pyfunction]
fn api_version() -> u32 {
    ABI_VERSION
}

fn is_jpeg(data: &[u8]) -> bool {
    data.len() >= 3 && data[..3] == [0xFF, 0xD8, 0xFF]
}

fn is_native_container(data: &[u8]) -> bool {
    if is_jpeg(data) {
        return true;
    }
    if data.len() >= 8 && &data[..8] == b"\x89PNG\r\n\x1a\n" {
        return true;
    }
    data.len() >= 12 && &data[..4] == b"RIFF" && &data[8..12] == b"WEBP"
}

fn read_exif_orientation(data: &[u8]) -> u8 {
    if !is_jpeg(data) {
        return 1;
    }
    if let Ok(reader) = exif::Reader::new().read_from_container(&mut BufReader::new(Cursor::new(data))) {
        if let Some(field) = reader.get_field(exif::Tag::Orientation, exif::In::PRIMARY) {
            if let Some(v) = field.value.get_uint(0) {
                if (1..=8).contains(&v) {
                    return v as u8;
                }
            }
        }
    }
    1
}

fn apply_exif_rgb(rgb: Vec<u8>, w: u32, h: u32, orientation: u8) -> Option<(u32, u32, Vec<u8>)> {
    if orientation <= 1 || orientation > 8 {
        return Some((w, h, rgb));
    }
    let expected_len = (w as usize).checked_mul(h as usize)?.checked_mul(3)?;
    if rgb.len() != expected_len {
        return None;
    }
    let o = Orientation::from_exif(orientation)?;
    let buf = RgbImage::from_raw(w, h, rgb)?;
    let mut dynimg = DynamicImage::ImageRgb8(buf);
    dynimg.apply_orientation(o);
    let w2 = dynimg.width();
    let h2 = dynimg.height();
    Some((w2, h2, dynimg.into_rgb8().into_raw()))
}

/// 像素预检（不解码像素）：width/height 必须非零且 `w*h <= max_pixels`。
fn within_pixel_limit(w: u64, h: u64, max_pixels: u64) -> bool {
    w > 0 && h > 0 && w.checked_mul(h).map(|p| p <= max_pixels).unwrap_or(false)
}

/// 只读 JPEG 头并选择 IDCT 预缩放档位；全程校验像素上限后才分配像素缓冲。
fn decode_jpeg_legacy(
    data: &[u8],
    target_w: u32,
    target_h: u32,
    use_dct_scale: bool,
    orientation: u8,
    max_pixels: u64,
) -> Option<(u32, u32, Vec<u8>)> {
    let opts = DecoderOptions::new_fast().jpeg_set_out_colorspace(ColorSpace::RGB);
    let mut dec = JpegDecoder::new_with_options(Cursor::new(data), opts);
    dec.decode_headers().ok()?;
    let (w0, h0) = dec.dimensions()?;
    if !within_pixel_limit(w0 as u64, h0 as u64, max_pixels) {
        return None;
    }
    if use_dct_scale {
        if let Some(sc) = pick_jpeg_scale(w0 as u32, h0 as u32, target_w, target_h, orientation) {
            let (dw, dh) = dec.scaled_dimensions(sc)?;
            let mut buf = vec![0u8; dec.scaled_output_buffer_size(sc)?];
            if buf.len() < (dw as usize).checked_mul(dh as usize)?.checked_mul(3)? {
                return None;
            }
            dec.decode_scaled_into(sc, &mut buf).ok()?;
            return Some((dw as u32, dh as u32, buf));
        }
    }
    let (dw, dh) = dec.dimensions()?;
    let mut pixels = dec.decode().ok()?;
    let expected = dw.checked_mul(dh)?.checked_mul(3)?;
    if pixels.len() < expected {
        return None;
    }
    pixels.truncate(expected);
    Some((dw as u32, dh as u32, pixels))
}

/// 非 JPEG（PNG / WebP）：先用 image 头解析查宽高，确认不超过 max_pixels 再全量解码，
/// 并在解码后复核一次实际像素尺寸与 8-bit 位深。
///
/// 位深必须是 8-bit：16-bit 灰度 PNG 在 Pillow 里以 `I;16` 打开，`convert("RGB")` 会把
/// >255 的样本直接截成 255（白），而 `image` crate 的 `to_rgb8()` 会按 1/257 缩放成正常灰度，
/// 两者产物完全不同。非 8-bit 一律返回 `None` 回退 Pillow，保证两种实现产物一致。
fn decode_png_webp_pixels(data: &[u8], max_pixels: u64) -> Option<(u32, u32, DynamicImage)> {
    if !is_native_container(data) {
        return None;
    }
    let reader = ImageReader::new(Cursor::new(data)).with_guessed_format().ok()?;
    let (hw, hh) = reader.into_dimensions().ok()?;
    if !within_pixel_limit(hw as u64, hh as u64, max_pixels) {
        return None;
    }
    let img = image::load_from_memory(data).ok()?;
    if !within_pixel_limit(img.width() as u64, img.height() as u64, max_pixels) {
        return None;
    }
    match img {
        DynamicImage::ImageLuma8(_)
        | DynamicImage::ImageLumaA8(_)
        | DynamicImage::ImageRgb8(_)
        | DynamicImage::ImageRgba8(_) => Some((img.width(), img.height(), img)),
        _ => None,
    }
}

fn rgba_to_white_rgb(rgba: &image::RgbaImage) -> Vec<u8> {
    let (w, h) = rgba.dimensions();
    let mut out = vec![255u8; (w as usize) * (h as usize) * 3];
    for (i, px) in rgba.pixels().enumerate() {
        let a = px.0[3] as u32;
        if a == 255 {
            out[i * 3] = px.0[0];
            out[i * 3 + 1] = px.0[1];
            out[i * 3 + 2] = px.0[2];
        } else if a != 0 {
            let na = 255 - a;
            out[i * 3] = ((px.0[0] as u32 * a + 255 * na + 127) / 255) as u8;
            out[i * 3 + 1] = ((px.0[1] as u32 * a + 255 * na + 127) / 255) as u8;
            out[i * 3 + 2] = ((px.0[2] as u32 * a + 255 * na + 127) / 255) as u8;
        }
    }
    out
}

fn pick_jpeg_scale(
    orig_w: u32,
    orig_h: u32,
    target_w: u32,
    target_h: u32,
    orientation: u8,
) -> Option<JpegScale> {
    // 选「最小的、仍不欠采样的」IDCT 缩放档位：放大回目标尺寸前像素数只多不少。
    let swap = matches!(orientation, 5 | 6 | 7 | 8);
    let (ow, oh) = if swap { (orig_h, orig_w) } else { (orig_w, orig_h) };
    if target_w == 0 || target_h == 0 || ow == 0 || oh == 0 {
        return None;
    }
    let need_w = target_w as f64 / ow as f64;
    let need_h = target_h as f64 / oh as f64;
    let need = need_w.max(need_h);
    let candidates = [
        (0.125, JpegScale::Eighth),
        (0.25, JpegScale::Quarter),
        (0.375, JpegScale::ThreeEighths),
        (0.5, JpegScale::Half),
        (0.625, JpegScale::FiveEighths),
        (0.75, JpegScale::ThreeQuarters),
        (0.875, JpegScale::SevenEighths),
    ];
    for (frac, s) in candidates {
        if frac + 1e-9 >= need {
            return Some(s);
        }
    }
    None
}

/// 与 Python `round(height * (fit_width / float(width)))` 一致的银行家舍入。
fn fit_width_target_h(height: u32, fit_width: u32, width: u32) -> u32 {
    if width == 0 {
        return 1;
    }
    let ratio = (fit_width as f64) / (width as f64);
    ((height as f64) * ratio).round_ties_even().max(1.0) as u32
}

/// 与 Pillow `Image.thumbnail((box, box))` 的 `preserve_aspect_ratio` 完全一致的目标尺寸。
fn thumbnail_target(src_w: u32, src_h: u32, box_w: u32, box_h: u32) -> Option<(u32, u32)> {
    if src_w == 0 || src_h == 0 || box_w == 0 || box_h == 0 {
        return Some((1, 1));
    }
    if box_w >= src_w && box_h >= src_h {
        return None; // 不放大
    }
    let aspect = src_w as f64 / src_h as f64;
    // Python: max(min(math.floor(number), math.ceil(number), key=key), 1)
    // min 在 key 相等时取先出现的参数（floor 在前）。
    let round_aspect = |number: f64, axis: f64, is_x: bool| -> f64 {
        let f = number.floor();
        let c = number.ceil();
        let key = |n: f64| -> f64 {
            if is_x {
                (aspect - n / axis).abs()
            } else if n == 0.0 {
                0.0
            } else {
                (aspect - axis / n).abs()
            }
        };
        if key(f) <= key(c) { f } else { c }.max(1.0)
    };
    if (box_w as f64) / (box_h as f64) >= aspect {
        let y = box_h;
        let x = round_aspect(y as f64 * aspect, y as f64, true) as u32;
        Some((x, y))
    } else {
        let x = box_w;
        let y = round_aspect(x as f64 / aspect, x as f64, false) as u32;
        Some((x, y))
    }
}

fn lanczos_resize_to(
    src: &[u8],
    sw: u32,
    sh: u32,
    tw: u32,
    th: u32,
    crop_cover: bool,
) -> Option<Vec<u8>> {
    if sw == tw && sh == th && !crop_cover {
        return Some(src.to_vec());
    }
    let src_img = FirImageRef::new(sw, sh, src, fir::PixelType::U8x3).ok()?;
    let mut dst = FirImage::new(tw, th, fir::PixelType::U8x3);
    let mut resizer = fir::Resizer::new();
    let opts;
    if crop_cover {
        // 与 Pillow ImageOps.fit / FIR CropBox::fit_src_into_dst_size 一致：未裁的那条边直接
        // 取精确原尺寸，不做 tw/(th/sh) 二次除法——否则 IEEE-754 舍入会让 box_h 比 sh 大 1e-13，
        // 触发 fast_image_resize 的 SizeIsOutOfImageBoundaries 误回退。
        let sw_f = sw as f64;
        let sh_f = sh as f64;
        let tw_f = tw as f64;
        let th_f = th as f64;
        let src_ratio = sw_f / sh_f;
        let dst_ratio = tw_f / th_f;
        let (raw_w, raw_h) = if (src_ratio - dst_ratio).abs() < f64::EPSILON {
            (sw_f, sh_f)
        } else if src_ratio >= dst_ratio {
            (dst_ratio * sh_f, sh_f)
        } else {
            (sw_f, sw_f / dst_ratio)
        };
        let left = ((sw_f - raw_w) * 0.5).clamp(0.0, sw_f);
        let top = ((sh_f - raw_h) * 0.5).clamp(0.0, sh_f);
        let box_w = (raw_w.min(sw_f - left)).max(1.0);
        let box_h = (raw_h.min(sh_f - top)).max(1.0);
        opts = fir::ResizeOptions::new()
            .resize_alg(fir::ResizeAlg::Convolution(fir::FilterType::Lanczos3))
            .crop(left, top, box_w, box_h);
    } else {
        opts = fir::ResizeOptions::new()
            .resize_alg(fir::ResizeAlg::Convolution(fir::FilterType::Lanczos3));
    }
    resizer.resize(&src_img, &mut dst, Some(&opts)).ok()?;
    Some(dst.into_vec())
}

/// 纯 Rust baseline JPEG 编码（progressive=False，optimized Huffman，4:2:0）。
fn encode_jpeg(
    rgb: &[u8],
    w: u32,
    h: u32,
    quality: u8,
    progressive: bool,
) -> Option<Vec<u8>> {
    if w == 0 || h == 0 || w > u16::MAX as u32 || h > u16::MAX as u32 {
        return None;
    }
    if rgb.len() != (w as usize).checked_mul(h as usize)?.checked_mul(3)? {
        return None;
    }
    let mut out = Vec::with_capacity((w as usize) * (h as usize) / 3);
    let mut enc = JpegEncoder::new(&mut out, quality);
    enc.set_optimized_huffman_tables(true);
    enc.set_progressive(progressive);
    enc.set_sampling_factor(SamplingFactor::F_2_2);
    enc.encode(rgb, w as u16, h as u16, JpegColorType::Rgb).ok()?;
    Some(out)
}

fn legacy_jpeg_impl(
    data: &[u8],
    size: Option<(u32, u32)>,
    fit_width: u32,
    max_edge: u32,
    max_pixels: u64,
    quality: u8,
    use_dct_scale: bool,
) -> Option<(Vec<u8>, u32, u32)> {
    if !is_native_container(data) {
        return None;
    }
    let orient = read_exif_orientation(data);

    // 先用一次头解析（不分配像素缓冲）拿到 EXIF 摆正后的原始宽高 (orig_vw, orig_vh)。
    // 注意：启用 DCT 预缩放后解码缓冲 (sw, sh) 是中间尺寸（整数截断过），
    // 最终输出宽高必须由原始 (orig_vw, orig_vh) 计算，不能拿中间缓冲再算一遍比例，
    // 否则会出现 3201×2137 中间截成 1068 高、最终 467 被二次舍入成 468 的偏差。
    let (orig_vw, orig_vh, sw, sh, rgb) = if is_jpeg(data) {
        let opts = DecoderOptions::new_fast().jpeg_set_out_colorspace(ColorSpace::RGB);
        let mut probe = JpegDecoder::new_with_options(Cursor::new(data), opts);
        probe.decode_headers().ok()?;
        let (w0, h0) = probe.dimensions()?;
        if !within_pixel_limit(w0 as u64, h0 as u64, max_pixels) {
            return None;
        }
        drop(probe);
        let swap = matches!(orient, 5 | 6 | 7 | 8);
        let (vw, vh) = if swap {
            (h0 as u32, w0 as u32)
        } else {
            (w0 as u32, h0 as u32)
        };
        let probe_target = if let Some((cw, ch)) = size {
            (cw, ch)
        } else if fit_width > 0 {
            let tw = fit_width.min(vw);
            (tw, fit_width_target_h(vh, tw, vw))
        } else {
            thumbnail_target(vw, vh, max_edge, max_edge).unwrap_or((vw, vh))
        };
        let (dw, dh, raw) = decode_jpeg_legacy(
            data,
            probe_target.0,
            probe_target.1,
            use_dct_scale,
            orient,
            max_pixels,
        )?;
        let (dec_w, dec_h, oriented) = apply_exif_rgb(raw, dw, dh, orient)?;
        (vw, vh, dec_w, dec_h, oriented)
    } else {
        let (_hw, _hh, img) = decode_png_webp_pixels(data, max_pixels)?;
        let mut dynimg = img;
        if let Some(o) = Orientation::from_exif(orient) {
            dynimg.apply_orientation(o);
        }
        let vw = dynimg.width();
        let vh = dynimg.height();
        let raw = if dynimg.color().has_alpha() {
            rgba_to_white_rgb(&dynimg.to_rgba8())
        } else {
            dynimg.to_rgb8().into_raw()
        };
        (vw, vh, vw, vh, raw)
    };

    let (tw, th, crop_cover) = if let Some((cw, ch)) = size {
        if cw == 0 || ch == 0 {
            return None;
        }
        (cw, ch, true)
    } else if fit_width > 0 {
        if orig_vw <= fit_width {
            (orig_vw, orig_vh, false)
        } else {
            (fit_width, fit_width_target_h(orig_vh, fit_width, orig_vw), false)
        }
    } else {
        match thumbnail_target(orig_vw, orig_vh, max_edge, max_edge) {
            Some((tw2, th2)) => (tw2, th2, false),
            None => (orig_vw, orig_vh, false),
        }
    };

    let out_rgb = lanczos_resize_to(&rgb, sw, sh, tw, th, crop_cover)?;
    drop(rgb); // 编码前立即释放原像素缓冲
    let jpeg = encode_jpeg(&out_rgb, tw, th, quality, false)?;
    Some((jpeg, tw, th))
}

/// 在释放 GIL 的闭包内就地捕获 Rust panic 并转成 `None`（交回 Python 回退 Pillow）。
///
/// 如果不在这里接住，PyO3 的 `#[pyfunction]` trampoline 会把 panic 转成 `PanicException`
/// —— 它继承 `PyBaseException` 而不是 `Exception`，会穿透普通 `except Exception` 让请求失败。
/// 默认 panic hook 在 unwind 前仍会向 stderr 输出位置与原因（容器内 `docker logs` 可见）。
fn guarded<F, T>(f: F) -> Option<T>
where
    F: FnOnce() -> Option<T>,
{
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(f))
        .ok()
        .flatten()
}

#[pyfunction]
#[pyo3(signature = (data, size=None, fit_width=0, max_edge=1600, max_pixels=40_000_000, quality=82, use_dct_scale=true))]
fn legacy_jpeg_bytes(
    py: Python<'_>,
    data: &[u8],
    size: Option<(u32, u32)>,
    fit_width: u32,
    max_edge: u32,
    max_pixels: u64,
    quality: u8,
    use_dct_scale: bool,
) -> Option<(Vec<u8>, u32, u32)> {
    let owned = data.to_vec();
    py.detach(move || {
        guarded(|| {
            legacy_jpeg_impl(
                &owned,
                size,
                fit_width,
                max_edge,
                max_pixels,
                quality,
                use_dct_scale,
            )
        })
    })
}

/// Python `_resized` 的精确高度：`max(1, round(width * source.height / source.width))`。
fn python_round_mul_div(width: u32, source_h: u32, source_w: u32) -> u32 {
    if source_w == 0 {
        return 1;
    }
    let num = (width as u64) * (source_h as u64);
    ((num as f64) / (source_w as f64)).round_ties_even().max(1.0) as u32
}

/// Decode at half size only when the largest requested layer matches it exactly.
fn decode_panorama_half(
    data: &[u8],
    level_widths: &[u32],
    preview_width: u32,
    thumb_width: u32,
    max_pixels: u64,
) -> Option<(u32, u32, Vec<u8>)> {
    let largest = level_widths.iter().copied().max()?;
    if largest == 0 || preview_width > largest || thumb_width > largest {
        return None;
    }
    let opts = DecoderOptions::new_fast().jpeg_set_out_colorspace(ColorSpace::RGB);
    let mut decoder = JpegDecoder::new_with_options(Cursor::new(data), opts);
    decoder.decode_headers().ok()?;
    let (width, height) = decoder.dimensions()?;
    if width as u32 != largest.checked_mul(2)?
        || height % 2 != 0
        || !within_pixel_limit(width as u64, height as u64, max_pixels)
    {
        return None;
    }
    let scale = JpegScale::Half;
    let mut pixels = vec![0; decoder.scaled_output_buffer_size(scale)?];
    decoder.decode_scaled_into(scale, &mut pixels).ok()?;
    Some((largest, (height / 2) as u32, pixels))
}

fn panorama_jpegs_impl(
    data: &[u8],
    level_widths: &[u32],
    preview_width: u32,
    thumb_width: u32,
    max_pixels: u64,
    quality: u8,
) -> Option<(Vec<(u32, u32, u32, Vec<u8>)>, Vec<u8>, Vec<u8>)> {
    if !is_native_container(data) {
        return None;
    }
    // 全景图与 services.process_panorama 一致：`img.convert("RGB")`（不做 EXIF transpose、
    // RGBA 走 to_rgb8 直接丢弃 alpha 通道，与 Pillow convert("RGB") 行为一致）。
    let (dw, dh, master): (u32, u32, Vec<u8>) = if is_jpeg(data) {
        if let Some(decoded) = decode_panorama_half(data, level_widths, preview_width, thumb_width, max_pixels) {
            decoded
        } else {
            let opts = DecoderOptions::new_fast().jpeg_set_out_colorspace(ColorSpace::RGB);
            let mut dec = JpegDecoder::new_with_options(Cursor::new(data), opts);
            dec.decode_headers().ok()?;
            let (w0, h0) = dec.dimensions()?;
            if !within_pixel_limit(w0 as u64, h0 as u64, max_pixels) {
                return None;
            }
            let mut px = dec.decode().ok()?;
            let need = w0.checked_mul(h0)?.checked_mul(3)?;
            if px.len() < need {
                return None;
            }
            px.truncate(need);
            (w0 as u32, h0 as u32, px)
        }
    } else {
        let (_hw, _hh, img) = decode_png_webp_pixels(data, max_pixels)?;
        let rgb = img.to_rgb8();
        (rgb.width(), rgb.height(), rgb.into_raw())
    };

    let mut levels: Vec<u32> = level_widths.iter().copied().filter(|w| *w <= dw).collect();
    if levels.is_empty() {
        levels.push(dw.max(1));
    }

    // 预览和缩略图从同一解码缓冲缩放。
    let mut preview_bytes = Vec::new();
    let mut thumb_bytes = Vec::new();
    for (idx, wtarget) in [preview_width.min(dw).max(1), thumb_width.min(dw).max(1)]
        .into_iter()
        .enumerate()
    {
        let th = python_round_mul_div(wtarget, dh, dw);
        let scaled = if dw == wtarget && dh == th {
            None
        } else {
            Some(lanczos_resize_to(&master, dw, dh, wtarget, th, false)?)
        };
        let slice_ref: &[u8] = match &scaled {
            Some(b) => b.as_slice(),
            None => master.as_slice(),
        };
        let jpg = encode_jpeg(slice_ref, wtarget, th, quality, true)?;
        if idx == 0 {
            preview_bytes = jpg;
        } else {
            thumb_bytes = jpg;
        }
    }
    // Reuse the current layer buffer and release the full-size RGB image
    // after the first resize, before encoding the largest layer.
    let mut current = master;
    let mut current_width = dw;
    let mut current_height = dh;
    let mut level_results = Vec::with_capacity(levels.len());
    for (z, &width) in levels.iter().enumerate().rev() {
        let height = python_round_mul_div(width, current_height, current_width);
        if (width, height) != (current_width, current_height) {
            current = lanczos_resize_to(
                &current, current_width, current_height, width, height, false,
            )?;
        }
        let jpg = encode_jpeg(&current, width, height, quality, true)?;
        level_results.push((z as u32, width, height, jpg));
        (current_width, current_height) = (width, height);
    }
    level_results.reverse();
    Some((level_results, preview_bytes, thumb_bytes))
}

#[pyfunction]
#[pyo3(signature = (data, level_widths, preview_width=1024, thumb_width=640, max_pixels=200_000_000, quality=82))]
fn panorama_jpegs_bytes(
    py: Python<'_>,
    data: &[u8],
    level_widths: Vec<u32>,
    preview_width: u32,
    thumb_width: u32,
    max_pixels: u64,
    quality: u8,
) -> Option<(Vec<(u32, u32, u32, Vec<u8>)>, Vec<u8>, Vec<u8>)> {
    let owned = data.to_vec();
    py.detach(move || {
        guarded(|| {
            panorama_jpegs_impl(
                &owned,
                &level_widths,
                preview_width,
                thumb_width,
                max_pixels,
                quality,
            )
        })
    })
}

#[pymodule]
fn club_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(api_version, m)?)?;
    m.add_function(wrap_pyfunction!(legacy_jpeg_bytes, m)?)?;
    m.add_function(wrap_pyfunction!(panorama_jpegs_bytes, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::guarded;

    #[test]
    fn guarded_returns_none_on_panic_without_unwinding_out() {
        let out: Option<u32> = guarded(|| -> Option<u32> {
            panic!("simulated native decoder panic");
        });
        assert_eq!(out, None);
    }

    #[test]
    fn guarded_propagates_normal_some_and_none() {
        assert_eq!(guarded(|| Some(42u32)), Some(42));
        assert_eq!(guarded(|| None::<u32>), None);
    }
}
