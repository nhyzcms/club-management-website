"""Keep unexpected infrastructure errors out of API responses."""

import logging
import uuid

from django.conf import settings
from rest_framework.response import Response
from rest_framework.views import exception_handler, set_rollback

logger = logging.getLogger(__name__)


def handle_api_exception(exc, context):
    handled = exception_handler(exc, context)
    if handled is not None or settings.DEBUG:
        return handled

    set_rollback()
    request_id = uuid.uuid4().hex
    view = type(context.get("view")).__name__
    logger.error("API request failed view=%s request_id=%s", view, request_id, exc_info=exc)
    return Response({
        "detail": "服务器暂时无法处理请求，请稍后重试。",
        "code": "internal_error",
        "request_id": request_id,
    }, status=500)
