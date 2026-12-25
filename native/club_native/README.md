# club_native — 原生图像内核（PyO3 `abi3-py314`）

纯内存进、纯字节出的图像编解码扩展，由 Python 薄封装 `common/native_image.py` 调用。
**不访问文件系统、数据库或 Django 对象**；所有解码、EXIF 摆正、Lanczos3 缩放与 JPEG 编码都在
`py.detach()`（释放 GIL）内执行。

## 导出的两个入口（编码参数刻意分开，不靠布尔开关猜测）

| Python 函数 | 适用模块 | 输出编码 | 输入格式 |
| --- | --- | --- | --- |
| `club_native.legacy_jpeg_bytes(data, size, fit_width, max_edge, max_pixels, quality, use_dct_scale)` | `legacy/images.py::_convert` | **强制 baseline JPEG（SOF0，非 progressive）**，`quality=82`、`optimize=True`（优化 Huffman） | JPEG（支持 DCT/IDCT 预缩放）、PNG、WebP |
| `club_native.panorama_jpegs_bytes(data, level_widths, preview_width, thumb_width, max_pixels, quality)` | `panorama/tiling.py::build_native_tiles` | **强制 progressive JPEG（SOF2）**，`quality=82`、`optimize=True` | JPEG、PNG、WebP（与 `process_panorama` 一致不做 EXIF 旋转） |

AVIF / BMP / TIFF / GIF / SVG / 坏文件，以及**非 8-bit 位深的 PNG**（如 16-bit 灰度 `I;16` 在 Pillow 与 Rust
下的值域映射不同）一律返回 `None`，由 Python 侧无感回退到原 Pillow 实现。
不引入 `rav1d` / `mp4parse`（避免 MPL-2.0 依赖），传递依赖全部为 MIT / Apache-2.0 / BSD / Zlib 等宽松许可证。

## Panic 安全与契约保证

- **Rust panic 不逃逸**：两个 PyO3 入口在 `py.detach()` 闭包内用 `std::panic::catch_unwind` 就地包住像素计算，
  panic 转成 `None` 回退 Pillow（不会变成继承 `BaseException` 的 PyO3 `PanicException` 打穿 `except Exception`）；
  默认 panic hook 仍向 stderr 打印现场供容器日志排查。
- **Python 双层兜底**：`common/native_image.py` 与 `legacy/images.py::_convert_native` 的异常捕获放行
  `KeyboardInterrupt` / `SystemExit`，其余 `BaseException`（含任何意外的 `PanicException`）一律回退 Pillow。
- `legacy_jpeg_bytes` 返回值必须非空且解析 JPEG 段标记确认为 `0xFFC0`（SOF0 baseline），SOF 帧头宽高与报告宽高
  完全一致；cover 尺寸严格等于 `size`、限宽不超 `fit_width`、兜底不超 `max_edge`；EXIF 摆正后不写回 EXIF 方向标签。
- `panorama_jpegs_bytes` 返回值与预览/缩略图必须全部是 `0xFFC2`（SOF2 progressive），SOF 帧头宽高与报告宽高一致，
  `z` 严格按 `0..len(levels)-1`（z=0 最小层）升序。
- 像素上限（legacy 40MP、panorama 200MP）在**读头阶段**、分配像素缓冲之前检查。

## 构建方式

依赖已精确锁定在 `Cargo.toml` / `Cargo.lock`（`pyo3 =0.29.3` 开 `abi3-py314`，其余 5 个 crate 同样 `=版本` 锁定）。
`abi3-py314` 产物与 Python 3.14+ ABI 前向兼容。

### 生产镜像（Dockerfile `rust-builder` 阶段，自动完成）

`rust:1.100.1-slim-trixie`（与 `python:3.14-slim` 同为 Debian trixie）中设置 `PYO3_NO_PYTHON=1` 直接构建：

```bash
cargo build --release --locked
# 把 target/release/libclub_native.so 拷贝为镜像内
# /app/.venv/lib/python3.14/site-packages/club_native.abi3.so
```

### 本地开发（可选，不编译也能跑 Django，自动用 Pillow）

需要 Rust ≥ 1.88（本仓库锁定 `1.100.1`）与本机 C 编译器。编译后把动态库放进虚拟环境 `site-packages` 并命名为
`club_native.abi3.so`（Windows 下本地 Python 3.15 测试可直接命名为 `club_native.pyd` 或 `.abi3.pyd`）：

```bash
cd native/club_native
cargo build --release --locked
# Linux/macOS: target/release/libclub_native.so -> <venv>/lib/python3.14/site-packages/club_native.abi3.so
```

## 运行开关

- 默认启用；环境变量 `NATIVE_IMAGE_ENABLED=0`（或 `false`/`off`/`no`）立即切回纯 Pillow 路径。
- token、缓存文件名、`sig` 签名与目录完全不变，开关切换无需清理 `legacy-cache`。
