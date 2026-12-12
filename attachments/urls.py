from django.urls import include, path
from rest_framework.routers import SimpleRouter

from .views import AttachmentFileView, AttachmentViewSet

# SimpleRouter（无根 API 视图，避免与列表视图在 /attachments/ 撞）。
# 资源前缀为空：由根 URL 的 ``attachments/`` 挂载提供 → /attachments/ 与 /attachments/{id}/。
router = SimpleRouter()
router.register(r"", AttachmentViewSet, basename="unified-attachment")

urlpatterns = [
    # 附件读取必须过鉴权（#437）：放在 router 之前，明确优先于 detail 路由。
    path("<int:pk>/file/", AttachmentFileView.as_view(), name="attachment-file"),
    path("", include(router.urls)),
]
