"""统一附件端点：POST /attachments/（上传）、DELETE /attachments/{id}/（删除）、
GET /attachments/{id}/file/（鉴权发文件）。"""
import logging
import mimetypes

from django.conf import settings
from django.http import FileResponse, Http404, HttpResponse
from django.utils.http import content_disposition_header
from rest_framework import mixins, status, viewsets
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .create import PARENTS, create_attachment, parent_of, spec_for
from .models import Attachment
from .permissions import can_manage_parent_attachments, can_upload_to_parent
from .serializers import AttachmentSerializer
from .validation import feedback_quota_error, upload_error
from .visibility import can_view

log = logging.getLogger(__name__)


class AttachmentViewSet(
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """统一附件：仅提供创建（上传）与删除；列表随父级详情返回。"""

    queryset = Attachment.objects.select_related("uploaded_by", "target")
    serializer_class = AttachmentSerializer
    permission_classes = [IsAuthenticated]

    # ── 上传：POST /attachments/ ──
    def create(self, request, *args, **kwargs):
        file = request.FILES.get("file")
        if not file:
            return Response(
                {"detail": "请选择文件"}, status=status.HTTP_400_BAD_REQUEST,
            )

        err = upload_error(file)
        if err:
            return Response({"detail": err}, status=status.HTTP_400_BAD_REQUEST)

        specified = []
        for spec in PARENTS.values():
            if not spec.endpoint:
                continue
            pid = request.data.get(f"{spec.key}_id")
            if pid not in (None, ""):
                specified.append((spec, pid))
        endpoint_ids = " / ".join(f"{s.key}_id" for s in PARENTS.values() if s.endpoint)
        if len(specified) != 1:
            return Response(
                {"detail": f"必须且只能指定一个父级（{endpoint_ids}）"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        spec, pid = specified[0]
        try:
            parent = spec.model.objects.get(pk=pid)
        except (spec.model.DoesNotExist, ValueError, TypeError):
            return Response(
                {"detail": "指定的父级不存在"}, status=status.HTTP_404_NOT_FOUND,
            )

        if not can_upload_to_parent(request.user, parent):
            return Response(
                {"detail": "无权操作此父级的附件"}, status=status.HTTP_403_FORBIDDEN,
            )

        # 反馈附件配额（仅反馈父级；同步 / tus 共用的校验收在 validation）
        quota_err = feedback_quota_error(parent, file.size)
        if quota_err:
            return Response({"detail": quota_err}, status=status.HTTP_400_BAD_REQUEST)

        attachment = create_attachment(user=request.user, parent=parent, file=file)
        return Response(
            AttachmentSerializer(attachment, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    # ── 删除：DELETE /attachments/{id}/ ──
    def destroy(self, request, *args, **kwargs):
        attachment = self.get_object()
        parent = parent_of(attachment)
        spec = spec_for(parent)
        # 反馈证据链：了结后只有持 read_feedback 者能删（审计 M-9）。
        # 上传在了结时已锁死；删除若不锁，创建者/上传者可把证据抽走，审计链断裂。
        if (
            spec is not None and spec.key == "feedback" and parent is not None
            and parent.status != "pending"
        ):
            if not request.user.has_perm("reviews.read_feedback"):
                return Response(
                    {"detail": "反馈已了结，证据附件仅处理人可删除"},
                    status=status.HTTP_403_FORBIDDEN,
                )
            log.info(
                "feedback evidence deleted after close: attachment=%s feedback=%s by=%s",
                attachment.pk, parent.pk, request.user.pk,
            )
        # 统一规则；此外附件上传者始终可删自己上传的（用户故事 #12）。
        allowed = (
            can_manage_parent_attachments(request.user, parent)
            or attachment.uploaded_by_id == request.user.pk
        )
        if not allowed:
            return Response(
                {"detail": "无权删除此附件"}, status=status.HTTP_403_FORBIDDEN,
            )
        attachment.delete()  # post_delete 信号回收磁盘文件
        return Response(status=status.HTTP_204_NO_CONTENT)


class AttachmentFileView(APIView):
    """GET /attachments/<pk>/file/ —— 鉴权后发附件（#437）。

    ``/media/`` 由 nginx 直出、不经过 Django，历史上 ``file_url`` 直接返回存储直链，
    等于把「父对象受众鉴权」整段跳过：父详情 403 了，链接照样能读。现在一律走这里，
    由 ``visibility.can_view`` 判定宿主读权限。

    生产走 X-Accel-Redirect（``ATTACHMENT_X_ACCEL=1``）：Django 只回一个头，字节由
    nginx 的 ``internal`` location 直接发，不经过 Python，Range 请求也由 nginx 处理。
    否则退回 ``FileResponse``——开发环境没有 nginx，功能要能跑。

    **不存在与无权一律 404**：状态码本身不能当「某 id 是否存在」的探针。
    公开新闻的附件对匿名开放，所以这里不能用 ``IsAuthenticated``。
    """

    permission_classes = [AllowAny]

    def get(self, request, pk):
        attachment = (
            Attachment.objects.select_related("target", "uploaded_by")
            .filter(pk=pk)
            .first()
        )
        if attachment is None or not attachment.file:
            raise Http404
        if not can_view(request.user, attachment):
            raise Http404

        name = attachment.file.name
        # 路径来自模型的 upload_to（attachments/<uuid>.<ext>），不是用户输入；
        # 仍然挡一道，避免将来换存储后端时把逃逸路径带进 X-Accel-Redirect。
        if not name or name.startswith("/") or ".." in name.split("/"):
            raise Http404

        content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if settings.ATTACHMENT_X_ACCEL:
            response = HttpResponse(content_type=content_type)
            response["X-Accel-Redirect"] = f"{settings.MEDIA_URL}{name}"
            response["Content-Disposition"] = content_disposition_header(
                True, attachment.file_name,
            )
            # 与 nginx 侧重复声明：配置没更新时这层也能兜住（#439）。
            response["Cache-Control"] = "private, no-store"
            response["Referrer-Policy"] = "no-referrer"
            return response

        return FileResponse(
            attachment.file.open("rb"),
            content_type=content_type,
            as_attachment=False,
            filename=attachment.file_name,
        )
