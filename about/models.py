import uuid

from django.conf import settings
from django.core.files.storage import default_storage
from django.db import models
from django.db.models.signals import post_delete
from django.dispatch import receiver

from common.uploads import safe_extension

from .tiling import delete_prefix


def about_document_path(instance, filename):
    ext = safe_extension(filename)[1:]
    return f"about_documents/{instance.key}.{ext}"


class SingletonManager(models.Manager):
    """单例管理器：get_solo() 始终返回唯一的那一行（缺失则按默认值创建）。"""

    def get_solo(self):
        obj, _ = self.get_or_create(pk=1, defaults={"title": "关于我们"})
        return obj


class AboutPage(models.Model):
    """站点门户单例：社团概览静态行 + 关于页元数据。区块正文见 AboutBlock。"""

    title = models.CharField("标题", max_length=200, default="关于我们")
    content = models.TextField("正文（HTML）", blank=True, default="")
    founded = models.CharField("成立", max_length=40, default="2026.03")
    advisor = models.CharField("指导", max_length=80, default="信息组")
    intro = models.CharField("简介", max_length=200, blank=True, default="")
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    objects = SingletonManager()

    class Meta:
        verbose_name = verbose_name_plural = "关于页"
        permissions = [
            ("manage_aboutpage", "可编辑关于页"),
        ]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        # 单例约束：任何写入都落到 pk=1；若已存在则降级为更新，避免 INSERT 主键冲突。
        self.pk = 1
        if self._state.adding and AboutPage.objects.filter(pk=1).exists():
            self._state.adding = False
            kwargs.pop("force_insert", None)
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        pass


class AboutBlock(models.Model):
    """关于页可独立编辑的区块（关于社团 / 关于一中 / … / 校园一览）。"""

    key = models.SlugField("键", max_length=40, unique=True)
    title = models.CharField("标题", max_length=200)
    content = models.TextField("正文（HTML）", blank=True, default="")
    order = models.PositiveSmallIntegerField("排序", default=0)
    panorama_url = models.URLField("校园全景图外链", blank=True, default="")
    document = models.FileField("文档附件", upload_to=about_document_path, blank=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "关于区块"
        verbose_name_plural = "关于区块"
        ordering = ["order", "id"]

    def __str__(self):
        return f"{self.title} ({self.key})"


def panorama_source_path(instance, filename):
    extension = safe_extension(filename, ".jpg")
    return f"panorama/sources/{uuid.uuid4().hex}{extension}"


def new_tile_dir() -> str:
    return f"panorama/tiles/{uuid.uuid4().hex}"


class Panorama(models.Model):
    """一张可球面浏览的校园全景图（等距柱状 / equirectangular）。"""

    PROJECTION_EQUIRECTANGULAR = "equirectangular"
    PROJECTION_CHOICES = [
        (PROJECTION_EQUIRECTANGULAR, "等距柱状（equirectangular）"),
    ]

    ORIGIN_UPLOAD = "upload"
    ORIGIN_DJI = "dji"
    ORIGIN_IMPORT = "import"
    ORIGIN_CHOICES = [
        (ORIGIN_UPLOAD, "手动上传"),
        (ORIGIN_DJI, "DJI 全景图导入"),
        (ORIGIN_IMPORT, "静态素材导入"),
    ]

    STATUS_PROCESSING = "processing"
    STATUS_READY = "ready"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [
        (STATUS_PROCESSING, "切片中"),
        (STATUS_READY, "可浏览"),
        (STATUS_FAILED, "切片失败"),
    ]

    title = models.CharField("标题", max_length=200)
    description = models.TextField("描述", blank=True, default="")
    order = models.PositiveSmallIntegerField("排序", default=0)
    is_published = models.BooleanField("公开", default=True)

    # ── 原图（存档 / 重切片输入，不经浏览路径对外）────────────────────────
    source = models.ImageField("原图", upload_to=panorama_source_path, blank=True)
    source_name = models.CharField("原文件名", max_length=255, blank=True, default="")
    source_bytes = models.BigIntegerField("原图大小（字节）", default=0)
    width = models.PositiveIntegerField("宽", default=0)
    height = models.PositiveIntegerField("高", default=0)
    projection = models.CharField(
        "投影",
        max_length=32,
        choices=PROJECTION_CHOICES,
        default=PROJECTION_EQUIRECTANGULAR,
    )

    # ── 展示适配（从 XMP 读出，可人工微调）────────────────────────────────
    initial_yaw = models.FloatField("初始偏航角（度）", default=0.0)
    initial_pitch = models.FloatField("初始俯仰角（度）", default=0.0)
    initial_fov = models.FloatField("初始视场角（度）", default=100.0)
    capture_heading = models.FloatField("拍摄朝向（度）", null=True, blank=True)

    # ── 来源元数据 ────────────────────────────────────────────────────────
    origin = models.CharField(
        "来源", max_length=16, choices=ORIGIN_CHOICES, default=ORIGIN_UPLOAD,
    )
    device_model = models.CharField("设备型号", max_length=120, blank=True, default="")
    metadata = models.JSONField("元数据", default=dict, blank=True)

    # ── 切片产物（值均为相对 MEDIA_ROOT 的路径）──────────────────────────
    tile_dir = models.CharField("瓦片目录", max_length=160, blank=True, default="")
    tile_levels = models.JSONField("瓦片层级", default=list, blank=True)
    preview_name = models.CharField("预览图", max_length=255, blank=True, default="")
    thumb_name = models.CharField("缩略图", max_length=255, blank=True, default="")

    status = models.CharField(
        "切片状态", max_length=16, choices=STATUS_CHOICES, default=STATUS_PROCESSING,
    )
    error = models.TextField("失败原因", blank=True, default="")
    tiling_queued_at = models.DateTimeField("加入切片队列时间", null=True, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="panoramas",
        verbose_name="创建者",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "panorama_panorama"
        verbose_name = "校园全景图"
        verbose_name_plural = "校园全景图"
        ordering = ["order", "-created_at"]
        permissions = [
            ("manage_panoramas", "可管理校园全景图"),
        ]

    def __str__(self):
        return self.title

    @property
    def tiling_queued(self) -> bool:
        return self.tiling_queued_at is not None

    @property
    def tiling_failed(self) -> bool:
        return bool(self.error)

    # ── URL 助手（序列化器与前端取片模板共用）────────────────────────────
    def asset_url(self, name: str) -> str | None:
        return default_storage.url(name) if name else None

    @property
    def preview_url(self) -> str | None:
        """预览图（最小层整幅，~1024×512）：首屏兜底与分享图。"""
        return self.asset_url(self.preview_name)

    @property
    def thumb_url(self) -> str | None:
        """缩略图（~640×320）：列表卡片用。"""
        return self.asset_url(self.thumb_name)

    @property
    def tile_url_template(self) -> str | None:
        """Marzipano 取片模板，``{z}`` 由前端按层级索引替换。

        只含 ``{z}``：``EquirectGeometry`` 的每层是一整幅图（``EquirectTile``
        仅携带 ``z``），``{y}`` / ``{x}`` 属立方体贴图的记法——写上会被替换为
        空串（``…/1//.jpg``）导致全量 404（见 ADR-0022 修订）。
        """
        if not self.tile_dir:
            return None
        return f"{default_storage.url(self.tile_dir)}/{{z}}.jpg"

    def delete_assets(self) -> None:
        """回收瓦片目录 + 预览 / 缩略图，并就地清空对应字段值（幂等）。"""
        if self.tile_dir:
            delete_prefix(self.tile_dir)
        for name in (self.preview_name, self.thumb_name):
            if name and default_storage.exists(name):
                default_storage.delete(name)
        self.tile_dir = ""
        self.tile_levels = []
        self.preview_name = ""
        self.thumb_name = ""


@receiver(post_delete, sender=Panorama)
def _purge_panorama_assets(sender, instance: Panorama, **kwargs):
    """记录删除即回收磁盘产物（含 queryset.delete() 这条路）。"""
    instance.delete_assets()
