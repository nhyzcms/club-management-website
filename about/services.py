"""校园全景图的导入流水线与切片编排（见 docs/adr/0022-campus-panorama-library.md）。

两种导入输入：

1. **单张全景图**——DJI Fly / DJI GO 4 合成的等距柱状 JPEG，或任意 2:1 全景图；
2. **zip 压缩包**——只作传输外壳：抽出包内最合适的那张图落进 media，**压缩包本身
   从不持久化**（解压完即丢弃），并防 zip-slip / zip bomb。

网页提交由后台维护任务切片，命令行导入可同步处理。首次切片失败时保留原图；
重新切片失败时，已经发布的产物继续可用。
"""
from __future__ import annotations

import contextlib
import logging
import os
import shutil
import tempfile
import threading
import uuid
import zipfile

from django.core.files import File
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Case, F, Value, When
from django.utils import timezone
from PIL import Image, UnidentifiedImageError

from common.api_errors import PublicError
from common.native_image import is_native_enabled
from common.policy import format_byte_cap, get_policy
from common.transaction_locks import transaction_key_lock

from .dji import (
    PanoramaMetadata,
    adapt_initial_view,
    device_label,
    is_equirect_ratio,
    read_metadata,
)
from .models import Panorama, new_tile_dir
from .tiling import (
    MAX_SOURCE_PIXELS,
    build_level_images,
    build_native_tiles,
    build_preview_and_thumb,
)

logger = logging.getLogger(__name__)

# Limit decoded full-size images to one per worker, including Pillow fallback.
_TILING_SLOT = threading.BoundedSemaphore()

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
ARCHIVE_EXTENSIONS = {".zip"}
# 解压产物上限 = 同步上传上限 × 该倍数（防 zip bomb；上限本身由站点策略配置）。
ARCHIVE_EXPANSION_FACTOR = 4
NATIVE_INPUT_BUFFER_LIMIT = 16 * 1024 * 1024


class PanoramaImportError(PublicError):
    """导入被拒（校验失败）。``reason`` 供前端分支，``message`` 面向使用者。"""

    code = "invalid_panorama"

    def __init__(self, message: str, reason: str = "invalid") -> None:
        super().__init__(message)
        self.reason = reason


def is_full_equirect(meta: PanoramaMetadata) -> bool:
    """完整球面全景 = 宽高比 2:1，且 GPano 没报「这是一张裁切过的全景」。"""
    if not is_equirect_ratio(meta.width, meta.height):
        return False
    if meta.full_width and meta.cropped_width and meta.cropped_width < meta.full_width:
        return False
    return True


@contextlib.contextmanager
def resolved_source(upload):
    """把上传物归一成「一个可读的全景图文件」：图片原样，zip 解包挑图。

    产出 ``(原文件名, 文件句柄)``；临时目录随 ``with`` 退出清理——**压缩包不进 media**。
    """
    upload.seek(0)
    head = upload.read(4)
    upload.seek(0)
    if head[:2] != b"PK":
        yield (getattr(upload, "name", "") or "panorama.jpg"), upload
        return

    tmpdir = tempfile.mkdtemp(prefix="panorama-import-")
    try:
        name, path = _extract_panorama_from_archive(upload, tmpdir)
        with open(path, "rb") as handle:
            yield name, handle
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _extract_panorama_from_archive(upload, tmpdir: str) -> tuple[str, str]:
    """从 zip 里挑出最合适的一张全景图并落盘到 ``tmpdir``。

    只读成员流、自己写到指定目标路径（**不用 ``extractall``**）→ 结构上不存在
    zip-slip（路径穿越）的利用面；成员尺寸与解压总量双重封顶。
    """
    expansion_cap = get_policy().sync_upload_max_bytes * ARCHIVE_EXPANSION_FACTOR
    try:
        archive = zipfile.ZipFile(upload)
    except zipfile.BadZipFile:
        raise PanoramaImportError("压缩包已损坏，无法解压。", reason="bad_zip")

    with archive:
        candidates = []
        expanded = 0
        for info in archive.infolist():
            if info.is_dir():
                continue
            base = os.path.basename(info.filename)
            if not base or base.startswith(".") or "__MACOSX" in info.filename:
                continue
            if os.path.splitext(base)[1].lower() not in IMAGE_EXTENSIONS:
                continue
            expanded += info.file_size
            if expanded > expansion_cap:
                raise PanoramaImportError(
                    f"压缩包解压后体积过大（上限 {format_byte_cap(expansion_cap)}）。",
                    reason="archive_too_large",
                )
            candidates.append(info)

        if not candidates:
            raise PanoramaImportError("压缩包里没有找到图片文件。", reason="no_image_in_archive")

        best, best_key = None, None
        for info in candidates:
            try:
                with archive.open(info) as handle, Image.open(handle) as img:
                    width, height = img.size
            except Exception:  # noqa: BLE001 — 全景切片/清理失败按失败态处理
                continue
            key = (1 if is_equirect_ratio(width, height) else 0, width * height)
            if best_key is None or key > best_key:
                best, best_key = info, key
        if best is None:
            raise PanoramaImportError("压缩包里的图片无法识别。", reason="unreadable_image")

        extension = os.path.splitext(best.filename)[1].lower() or ".jpg"
        destination = os.path.join(tmpdir, f"source{extension}")
        with archive.open(best) as source, open(destination, "wb") as target:
            shutil.copyfileobj(source, target, 1024 * 1024)

    return os.path.basename(best.filename), destination


def _read_and_validate(handle, name: str) -> tuple[PanoramaMetadata, int]:
    """读出元数据并做全部准入校验；不通过抛 ``PanoramaImportError``。"""
    handle.seek(0, os.SEEK_END)
    size = handle.tell()
    handle.seek(0)
    if size <= 0:
        raise PanoramaImportError("上传的文件是空的。", reason="empty_file")

    # 同步上传上限复用站点策略（后台「站点策略 → 上传」可调），不另造旋钮。
    cap = get_policy().sync_upload_max_bytes
    if size > cap:
        raise PanoramaImportError(
            f"文件不能超过 {format_byte_cap(cap)}。", reason="too_large",
        )

    extension = os.path.splitext(name)[1].lower()
    if extension and extension not in IMAGE_EXTENSIONS | ARCHIVE_EXTENSIONS:
        raise PanoramaImportError(
            "只支持 JPEG / PNG / WebP 图片，或装着全景图的 zip。",
            reason="unsupported_format",
        )

    try:
        meta = read_metadata(handle)
    except Image.DecompressionBombError:
        raise PanoramaImportError("图片像素过大，无法处理。", reason="too_many_pixels") from None
    except UnidentifiedImageError:
        raise PanoramaImportError(
            "无法识别的图片格式（仅支持 JPEG / PNG / WebP）。", reason="unsupported_image",
        )

    if meta.width * meta.height > MAX_SOURCE_PIXELS:
        raise PanoramaImportError("图片像素过大，无法处理。", reason="too_many_pixels")

    if not is_full_equirect(meta):
        raise PanoramaImportError(
            "这不是一张可用的球面全景图：需要宽高比 2:1 的等距柱状（equirectangular）图。"
            "DJI 设备请用「全景 → 球面 / Sphere」模式，或用 DJI Fly 导出的 360 全景原图"
            "（广角 / 竖幅 / 自拍模式拍出的不是完整球面，无法球面浏览）。",
            reason="not_equirectangular",
        )
    return meta, size


def _metadata_payload(meta: PanoramaMetadata) -> dict:
    """入库的元数据快照：GPano / drone-dji 全量 + 机型（便于事后追溯与适配）。"""
    return {
        "make": meta.make,
        "model": meta.model,
        "projection": meta.projection,
        "full_pano_width": meta.full_width or None,
        "cropped_area_width": meta.cropped_width or None,
        "gpano": {k: v for k, v in meta.fields.items() if k.startswith("GPano:")},
        "dji": {k: v for k, v in meta.fields.items() if k.startswith("drone-dji:")},
    }


def import_panorama(
    *,
    upload,
    title: str,
    description: str = "",
    order: int = 0,
    is_published: bool = True,
    user=None,
    origin: str | None = None,
    defer_tiling: bool = False,
) -> Panorama:
    """校验并保存原图，按调用方要求同步切片或登记后台任务。

    校验失败（非全景图 / 超限 / 坏包）抛 ``PanoramaImportError``，**不留记录**；
    切片失败保留记录并置 ``status=failed``（可重切片），由调用方按需回报。
    """
    with resolved_source(upload) as (name, handle):
        meta, size = _read_and_validate(handle, name)
        yaw, pitch, fov = adapt_initial_view(meta)
        panorama = Panorama(
            title=title[:200],
            description=description[:2000],
            order=order,
            is_published=is_published,
            origin=origin or (Panorama.ORIGIN_DJI if meta.is_dji else Panorama.ORIGIN_UPLOAD),
            source_name=os.path.basename(name)[:255],
            source_bytes=size,
            width=meta.width,
            height=meta.height,
            projection=Panorama.PROJECTION_EQUIRECTANGULAR,
            initial_yaw=yaw,
            initial_pitch=pitch,
            initial_fov=fov,
            capture_heading=meta.heading_degrees,
            device_model=device_label(meta)[:120],
            metadata=_metadata_payload(meta),
            created_by=user,
            status=Panorama.STATUS_PROCESSING,
            tiling_queued_at=timezone.now() if defer_tiling else None,
        )
        handle.seek(0)
        panorama.source.save(os.path.basename(name) or "panorama.jpg", File(handle), save=False)
        try:
            panorama.save(force_insert=True)
        except Exception:  # noqa: BLE001 — 全景切片/清理失败按失败态处理
            try:
                panorama.source.delete(save=False)
            except OSError:
                logger.exception("无法清理未入库的全景原图")
            raise

    if defer_tiling:
        return panorama
    try:
        process_panorama(panorama)
    except Exception:  # noqa: BLE001 — 全景切片/清理失败按失败态处理
        logger.exception("全景图首次切片失败 panorama_id=%s", panorama.pk)
        panorama.status = Panorama.STATUS_FAILED
        panorama.error = "processing_failed"
        panorama.save(update_fields=["status", "error", "updated_at"])
    return panorama


def queue_panorama(panorama: Panorama) -> Panorama:
    """Request a reprocess while retaining existing assets until a replacement is ready."""
    Panorama.objects.filter(pk=panorama.pk, tiling_queued_at__isnull=True).update(
        tiling_queued_at=timezone.now(),
        status=Case(
            When(status=Panorama.STATUS_READY, then=F("status")),
            default=Value(Panorama.STATUS_PROCESSING),
        ),
        error="",
    )
    panorama.refresh_from_db()
    return panorama


def process_next_panorama() -> bool:
    """Build one job from durable storage so a restart can retry interrupted work."""
    with transaction_key_lock("panorama-tiling"):
        panorama = Panorama.objects.filter(tiling_queued_at__isnull=False).order_by("tiling_queued_at", "id").first()
        if panorama is None:
            return False
        try:
            process_panorama(panorama)
        except Exception:  # noqa: BLE001 — 全景切片/清理失败按失败态处理
            logger.exception("全景图后台切片失败 panorama_id=%s", panorama.pk)
            Panorama.objects.filter(pk=panorama.pk, tiling_queued_at=panorama.tiling_queued_at).update(
                tiling_queued_at=None,
                status=Case(
                    When(status=Panorama.STATUS_READY, then=F("status")),
                    default=Value(Panorama.STATUS_FAILED),
                ),
                error="processing_failed",
                updated_at=timezone.now(),
            )
        return True


def process_panorama(panorama: Panorama) -> Panorama:
    """（重新）切片：读存档原图 → 多级层级图 + 预览 + 缩略图 → ``status=ready``。"""
    with _TILING_SLOT:
        return _replace_panorama_assets(panorama)


def _replace_panorama_assets(panorama: Panorama) -> Panorama:
    fields = ["source", "tile_dir", "tile_levels", "preview_name", "thumb_name", "status", "error"]
    panorama.refresh_from_db(fields=fields)
    if not panorama.source:
        raise ValueError("该条目没有可用的原图")

    old_assets = Panorama(
        tile_dir=panorama.tile_dir,
        preview_name=panorama.preview_name,
        thumb_name=panorama.thumb_name,
    )
    new_assets = Panorama(tile_dir=new_tile_dir())
    try:
        with default_storage.open(panorama.source.name, "rb") as handle:
            native = None
            if is_native_enabled():
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(0)
                if size <= NATIVE_INPUT_BUFFER_LIMIT:
                    native = build_native_tiles(handle.read(NATIVE_INPUT_BUFFER_LIMIT + 1), new_assets.tile_dir)
            if native is not None:
                levels, preview_bytes, thumb_bytes = native
            else:
                handle.seek(0)
                with Image.open(handle) as img:
                    if img.width * img.height > MAX_SOURCE_PIXELS:
                        raise PanoramaImportError("图片像素过大，无法处理。", reason="too_many_pixels")
                    if img.mode == "RGB":
                        levels = build_level_images(img, new_assets.tile_dir)
                        preview_bytes, thumb_bytes = build_preview_and_thumb(img)
                    else:
                        with img.convert("RGB") as rgb:
                            levels = build_level_images(rgb, new_assets.tile_dir)
                            preview_bytes, thumb_bytes = build_preview_and_thumb(rgb)

        new_assets.preview_name = default_storage.save(
            f"panorama/assets/preview-{uuid.uuid4().hex}.jpg", ContentFile(preview_bytes),
        )
        new_assets.thumb_name = default_storage.save(
            f"panorama/assets/thumb-{uuid.uuid4().hex}.jpg", ContentFile(thumb_bytes),
        )
        # Another worker may have replaced or deleted this record during encoding.
        updated = Panorama.objects.filter(
            pk=panorama.pk, tile_dir=old_assets.tile_dir, source=panorama.source.name,
        ).update(
            tile_dir=new_assets.tile_dir, tile_levels=levels, preview_name=new_assets.preview_name,
            thumb_name=new_assets.thumb_name, status=Panorama.STATUS_READY, error="",
            tiling_queued_at=None,
            updated_at=timezone.now(),
        )
        if not updated:
            raise ValueError("全景图已被更新或删除，请刷新后重试")
    except Exception:  # noqa: BLE001 — 全景切片/清理失败按失败态处理
        try:
            new_assets.delete_assets()
        except Exception:  # noqa: BLE001 — 全景切片/清理失败按失败态处理
            logger.exception("Could not remove incomplete panorama assets (id=%s)", panorama.pk)
        raise

    transaction.on_commit(old_assets.delete_assets, robust=True)
    panorama.refresh_from_db()
    return panorama
