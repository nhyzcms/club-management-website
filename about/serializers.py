from rest_framework import serializers

from common.rich_text import sanitize_html
from common.uploads import extension_of, sniff_pdf, sniff_zip

from .models import AboutBlock, AboutPage, Panorama

_DOC_MAX_BYTES = 20 * 1024 * 1024


class AboutBlockSerializer(serializers.ModelSerializer):
    document_url = serializers.SerializerMethodField()
    document_name = serializers.SerializerMethodField()

    class Meta:
        model = AboutBlock
        fields = [
            "key", "title", "content", "order", "panorama_url",
            "document_url", "document_name", "updated_at",
        ]
        read_only_fields = ["key", "order", "document_url", "document_name", "updated_at"]

    def get_document_url(self, obj):
        if not obj.document:
            return None
        request = self.context.get("request")
        url = obj.document.url
        return request.build_absolute_uri(url) if request else url

    def get_document_name(self, obj):
        if not obj.document:
            return ""
        return obj.document.name.rsplit("/", 1)[-1]

    def validate_content(self, value):
        return sanitize_html(value or "")

    def validate_panorama_url(self, value):
        value = (value or "").strip()
        if value and not (value.startswith("https://") or value.startswith("http://")):
            raise serializers.ValidationError("全景图外链须为 http(s) URL")
        return value


class AboutOverviewSerializer(serializers.ModelSerializer):
    class Meta:
        model = AboutPage
        fields = ["founded", "advisor", "intro", "updated_at"]
        read_only_fields = ["updated_at"]

    def validate_founded(self, value):
        value = (value or "").strip()
        if not value:
            raise serializers.ValidationError("请填写成立时间")
        if len(value) > 40:
            raise serializers.ValidationError("成立时间过长")
        return value

    def validate_advisor(self, value):
        value = (value or "").strip()
        if not value:
            raise serializers.ValidationError("请填写指导")
        if len(value) > 80:
            raise serializers.ValidationError("指导过长")
        return value

    def validate_intro(self, value):
        return (value or "").strip()[:200]


class AboutPageSerializer(serializers.Serializer):
    """公开聚合：全部区块 + 社团概览静态行。"""

    blocks = AboutBlockSerializer(many=True)
    overview = AboutOverviewSerializer()
    updated_at = serializers.DateTimeField()


def validate_about_document(file):
    """PDF / .docx 文档附件：大小 + **真实内容**（PDF 验 %PDF-、docx 验 ZIP 容器）。

    不再信任客户端声明的 content_type —— 任何一个可伪造的字段都不该决定文件去向。
    """
    if file.size > _DOC_MAX_BYTES:
        raise serializers.ValidationError({"document": "文档不能超过 20MB"})
    ext = extension_of(file.name)
    if ext == ".pdf":
        if not sniff_pdf(file):
            raise serializers.ValidationError({"document": "文件不是有效的 PDF"})
        return
    if ext == ".docx":
        if not sniff_zip(file):
            raise serializers.ValidationError({"document": "文件不是有效的 .docx"})
        return
    raise serializers.ValidationError({"document": "仅支持 PDF 或 .docx"})


_SENSITIVE_METADATA_KEYS = ("gps", "latitude", "longitude", "serial")


def _redact_metadata(value):
    """递归移除 GPS / 经纬度 / 序列号字段（大小写不敏感）。"""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(token in lowered for token in _SENSITIVE_METADATA_KEYS):
                continue
            out[key] = _redact_metadata(item)
        return out
    if isinstance(value, list):
        return [_redact_metadata(item) for item in value]
    return value


def _absolute(context, url: str | None) -> str | None:
    """相对 MEDIA_URL 的资产地址 → 绝对地址（无请求上下文时原样返回）。"""
    if not url:
        return None
    request = context.get("request")
    return request.build_absolute_uri(url) if request else url


def _absolute_raw(context, url: str | None) -> str | None:
    """绝对化但**不做百分号转义**——取片模板里的 ``{z}`` 必须原样保留。

    ``Request.build_absolute_uri`` 会对路径做 URL quoting（`{` → `%7B`），
    Marzipano 却是按字面量替换占位符的：转义后一个都换不上，线上取片全 404。
    故模板单独走这条“拼前缀”路径（已是绝对 URL 的原样返回）。
    """
    if not url:
        return None
    if url.startswith(("http://", "https://", "//")):
        return url
    request = context.get("request")
    if not request:
        return url
    return request.build_absolute_uri("/").rstrip("/") + url


class PanoramaListSerializer(serializers.ModelSerializer):
    """列表项：卡片所需（缩略图 + 状态 + 尺寸），不含取片模板等重字段。"""

    thumb_url = serializers.SerializerMethodField()
    preview_url = serializers.SerializerMethodField()

    class Meta:
        model = Panorama
        fields = [
            "id", "title", "description", "order", "is_published", "status", "tiling_queued", "tiling_failed",
            "width", "height", "origin", "device_model", "capture_heading",
            "thumb_url", "preview_url", "created_at", "updated_at",
        ]
        read_only_fields = fields

    def get_thumb_url(self, obj):
        return _absolute(self.context, obj.thumb_url)

    def get_preview_url(self, obj):
        return _absolute(self.context, obj.preview_url)


class PanoramaDetailSerializer(serializers.ModelSerializer):
    """详情：额外给出取片模板、层级表与原始参数（前端据此建 Marzipano 场景）。

    可写字段只有「人调得着」的那些（标题 / 描述 / 排序 / 公开 / 初始视角）；
    尺寸、元数据、取片产物一律只读——它们由切片流水线写。
    """

    thumb_url = serializers.SerializerMethodField()
    preview_url = serializers.SerializerMethodField()
    source_url = serializers.SerializerMethodField()
    tile_url_template = serializers.SerializerMethodField()
    metadata = serializers.SerializerMethodField()
    error = serializers.SerializerMethodField()

    class Meta:
        model = Panorama
        fields = [
            "id", "title", "description", "order", "is_published",
            "status", "error", "tiling_queued", "tiling_failed", "origin", "device_model", "metadata",
            "width", "height", "projection", "source_name", "source_bytes",
            "initial_yaw", "initial_pitch", "initial_fov", "capture_heading",
            "tile_levels", "tile_url_template",
            "preview_url", "thumb_url", "source_url",
            "created_by", "created_at", "updated_at",
        ]
        read_only_fields = [
            "status", "error", "tiling_queued", "tiling_failed", "origin", "device_model", "metadata",
            "width", "height", "projection", "source_name", "source_bytes",
            "capture_heading", "tile_levels", "tile_url_template",
            "preview_url", "thumb_url", "source_url",
            "created_by", "created_at", "updated_at",
        ]

    def get_thumb_url(self, obj):
        return _absolute(self.context, obj.thumb_url)

    def get_preview_url(self, obj):
        return _absolute(self.context, obj.preview_url)

    def get_metadata(self, obj):
        """公开侧隐去 GPS / 序列号等设备隐私字段（审计 L-3）。

        全景原图的 XMP 常含拍摄点经纬度、无人机序列号；管理者保留全量用于追溯，
        匿名 / 普通成员只看到机型、投影、尺寸等展示所需字段。
        """
        meta = obj.metadata or {}
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user and user.is_authenticated and user.has_perm("about.manage_panoramas"):
            return meta
        return _redact_metadata(meta)

    def get_error(self, obj):
        return "切片失败，请重新处理。" if obj.error else ""

    def get_tile_url_template(self, obj):
        return _absolute_raw(self.context, obj.tile_url_template)

    def get_source_url(self, obj):
        """原图（5~8MB）是受限读：只给持管理权限的人，避免公网白拿大文件。

        这是字段掩码（可见性轴的收窄），不是访问控制——写入仍由
        ``CanManagePanorama`` 门禁（ADR-0005 决策 1 / 8）。
        """
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if not (
            user
            and user.is_authenticated
            and user.has_perm("about.manage_panoramas")
        ):
            return None
        return _absolute(self.context, obj.asset_url(obj.source.name))
