"""Keep unexpected infrastructure errors out of API responses."""

import logging
import uuid

logger = logging.getLogger(__name__)


class PublicError(Exception):
    """An intentional business refusal with a caller-facing message."""

    code = "invalid_request"

    def __init__(self, public_message: str):
        super().__init__(public_message)
        self.public_message = public_message

    def payload(self, *, message_key="detail", **fields):
        return {**fields, message_key: self.public_message, "code": self.code}


class PublicValueError(PublicError, ValueError):
    """A public input error for callers that also use ValueError."""


def handle_api_exception(exc, context):
    from django.conf import settings
    from rest_framework.response import Response
    from rest_framework.views import exception_handler, set_rollback

    if isinstance(exc, PublicError):
        set_rollback()
        return Response(exc.payload(), status=400)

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
