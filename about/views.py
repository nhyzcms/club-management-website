import logging

from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.generics import RetrieveUpdateAPIView
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet
from rest_framework.mixins import RetrieveModelMixin, UpdateModelMixin

from .models import AboutBlock, AboutPage, Panorama
from common.http_cache import revalidate_json
from common.throttles import PublicReadThrottle

from .permissions import CanEditAbout, CanManagePanorama, CanViewPanorama
from .serializers import (
    AboutBlockSerializer,
    AboutOverviewSerializer,
    PanoramaDetailSerializer,
    PanoramaListSerializer,
    validate_about_document,
)
from .services import PanoramaImportError, import_panorama, process_panorama

logger = logging.getLogger(__name__)

class AboutPageView(RetrieveUpdateAPIView):
    """GET /about/ 公开聚合；PUT /about/overview/ 由 ClubOverviewView 处理。

    本视图只做公开读：返回全部区块 + 社团概览静态行。
    """

    permission_classes = [CanEditAbout]
    http_method_names = ["get", "head", "options"]
    # 审计 #280：本视图一次吐出完整名册与联系方式（线上约 9KB），此前无任何限流。
    throttle_classes = [PublicReadThrottle]

    def get(self, request, *args, **kwargs):
        page = AboutPage.objects.get_solo()
        blocks = AboutBlock.objects.all()
        return Response({
            "blocks": AboutBlockSerializer(blocks, many=True, context={"request": request}).data,
            "overview": AboutOverviewSerializer(page).data,
            "updated_at": page.updated_at,
        })


class ClubOverviewView(RetrieveUpdateAPIView):
    """GET/PUT /about/overview/：社团概览静态行（成立 / 指导 / 简介）。"""

    serializer_class = AboutOverviewSerializer
    permission_classes = [CanEditAbout]
    http_method_names = ["get", "put", "patch", "head", "options"]
    # 审计 #280：只计 GET/HEAD/OPTIONS，PUT/PATCH 不占读额度（见 PublicReadThrottle）。
    throttle_classes = [PublicReadThrottle]

    def retrieve(self, request, *args, **kwargs):
        return revalidate_json(request, super().retrieve(request, *args, **kwargs))

    def get_object(self):
        return AboutPage.objects.get_solo()


class AboutBlockViewSet(RetrieveModelMixin, UpdateModelMixin, GenericViewSet):
    """GET/PATCH /about/blocks/<key>/：按键读写单个关于区块。"""

    serializer_class = AboutBlockSerializer
    permission_classes = [CanEditAbout]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    lookup_field = "key"
    queryset = AboutBlock.objects.all()
    http_method_names = ["get", "patch", "head", "options"]
    # 审计 #280：与 /about/ 同一份数据，不挂限流就等于留了个绕过口。
    throttle_classes = [PublicReadThrottle]

    def partial_update(self, request, *args, **kwargs):
        block = self.get_object()
        payload = {}
        for field in ("title", "content", "panorama_url"):
            if field in request.data:
                payload[field] = request.data.get(field)
        upload = request.FILES.get("document")
        if upload:
            validate_about_document(upload)
            if block.document:
                block.document.delete(save=False)
            block.document = upload
        elif str(request.data.get("clear_document", "")).lower() in ("1", "true", "yes"):
            if block.document:
                block.document.delete(save=False)
            block.document = ""

        serializer = self.get_serializer(block, data=payload, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        if upload or str(request.data.get("clear_document", "")).lower() in ("1", "true", "yes"):
            block.save(update_fields=["document", "updated_at"])
        return Response(self.get_serializer(block).data, status=status.HTTP_200_OK)


def _as_bool(value, default: bool) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() not in ("0", "false", "no", "off", "")


def _as_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class PanoramaViewSet(viewsets.ModelViewSet):
    """校园全景图：公开读已发布；持 ``about.manage_panoramas`` 者增删改。

    读走「身份 + 可见性」不门禁权限（ADR-0005 决策 8）：公开侧只出
    ``is_published=True`` 且 ``status=ready`` 的条目，管理者可见全部
    （含切片中 / 切片失败，便于排查）。
    """

    parser_classes = [JSONParser, MultiPartParser, FormParser]
    # 审计 #280：列表 / 详情是公开读，且 search_fields 走 SQLite LIKE，
    # 此前无任何限流。只计 GET/HEAD/OPTIONS，上传 / 切片等写操作不受影响。
    throttle_classes = [PublicReadThrottle]
    filterset_fields = ["origin", "status"]
    search_fields = ["title", "description", "device_model"]
    ordering_fields = ["order", "created_at", "updated_at"]
    ordering = ["order", "-created_at"]

    def _can_manage(self) -> bool:
        user = self.request.user
        return bool(
            user.is_authenticated and user.has_perm("about.manage_panoramas")
        )

    def get_queryset(self):
        queryset = Panorama.objects.select_related("created_by")
        if self._can_manage():
            return queryset
        return queryset.filter(is_published=True, status=Panorama.STATUS_READY)

    def get_serializer_class(self):
        if self.action == "list":
            return PanoramaListSerializer
        return PanoramaDetailSerializer

    def get_permissions(self):
        if self.action in ("list", "retrieve"):
            return [CanViewPanorama()]
        return [CanManagePanorama()]

    def create(self, request, *args, **kwargs):
        upload = request.FILES.get("source") or request.FILES.get("file")
        if upload is None:
            return Response(
                {"detail": "请上传全景图（等距柱状 JPEG，或装着全景图的 zip）"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        title = (request.data.get("title") or "").strip()
        if not title:
            return Response({"detail": "请填写标题"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            panorama = import_panorama(
                upload=upload,
                title=title,
                description=(request.data.get("description") or ""),
                order=max(0, min(_as_int(request.data.get("order"), 0), 9999)),
                is_published=_as_bool(request.data.get("is_published"), True),
                user=request.user if request.user.is_authenticated else None,
            )
        except PanoramaImportError as exc:
            return Response(
                {"detail": str(exc), "reason": exc.reason},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            PanoramaDetailSerializer(panorama, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["post"])
    def reprocess(self, request, pk=None):
        """重新切片：换源图 / 切片失败后重来 / 调层级重来。"""
        panorama = self.get_object()
        if not panorama.source:
            return Response(
                {"detail": "该条目没有可用的原图，请重新上传。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            process_panorama(panorama)
        except Exception:
            logger.exception("全景图重新切片失败 panorama_id=%s", panorama.pk)
            Panorama.objects.filter(pk=panorama.pk).exclude(status=Panorama.STATUS_READY).update(
                status=Panorama.STATUS_FAILED,
                error="processing_failed",
                updated_at=timezone.now(),
            )
            return Response(
                {"detail": "切片失败，请稍后重试。", "reason": "processing_failed"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(PanoramaDetailSerializer(panorama, context={"request": request}).data)
