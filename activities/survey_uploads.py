"""Validate, account for and persist survey attachments."""

import hashlib
import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.db.models import Q, Sum
from django.utils import timezone

from attachments.validation import upload_error
from common.api_errors import PublicError
from common.policy import get_policy
from common.transaction_locks import transaction_key_lock
from common.uploads import sniff_image_extension, sniff_pdf

from .models import SurveyUpload

logger = logging.getLogger(__name__)


class SurveyUploadError(PublicError):
    code = "invalid_survey_upload"

    def __init__(self, public_message, *, status=400):
        super().__init__(public_message)
        self.status = status


def store_survey_upload(file, *, device_id, owner_ip, user):
    if not file:
        raise SurveyUploadError("请选择文件。")
    problem = upload_error(file)
    if problem:
        raise SurveyUploadError(problem)
    try:
        extension = sniff_image_extension(file)
    except ValidationError:
        if not sniff_pdf(file):
            raise SurveyUploadError("仅支持图片（JPG / PNG / GIF / WebP）或 PDF。") from None
        extension = ".pdf"

    digest = hashlib.sha256()
    for chunk in file.chunks():
        digest.update(chunk)
    file.seek(0)
    policy = get_policy()
    size = file.size or 0
    path = None
    try:
        with transaction_key_lock("activities:survey-upload-quota"):
            recent = SurveyUpload.objects.filter(created_at__gte=timezone.now() - timedelta(hours=24))
            usage = recent.aggregate(
                total=Sum("size", default=0),
                device=Sum("size", filter=Q(device_id=device_id), default=0),
                network=Sum("size", filter=Q(owner_ip=owner_ip), default=0),
            )
            if usage["total"] + size > policy.survey_upload_daily_bytes:
                raise SurveyUploadError("今日问卷附件上传总量已达上限，请明天再试或联系管理员。", status=429)
            if device_id and usage["device"] + size > settings.SURVEY_UPLOAD_DEVICE_DAILY_BYTES:
                raise SurveyUploadError("当前设备的问卷附件上传量已达今日上限，请明天再试。", status=429)
            if owner_ip and usage["network"] + size > settings.SURVEY_UPLOAD_IP_DAILY_BYTES:
                raise SurveyUploadError("当前网络的问卷附件上传量已达今日上限，请明天再试。", status=429)
            path = default_storage.save(f"survey_uploads/{uuid.uuid4().hex}{extension}", file)
            SurveyUpload.objects.create(
                path=path, owner_ip=owner_ip, device_id=device_id, user=user, size=size,
                sha256=digest.hexdigest(),
            )
    except Exception:  # noqa: BLE001 — 清理已落盘文件后重新抛出
        if path is not None:
            try:
                default_storage.delete(path)
            except OSError:
                logger.exception("无法清理未入库的问卷附件")
        raise
    return default_storage.url(path)
