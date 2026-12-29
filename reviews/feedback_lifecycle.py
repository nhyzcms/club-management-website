"""意见反馈状态机（ADR-0003：状态转移不是访问控制，与 permission_classes 分离）。"""
from django.utils import timezone

from messaging.services import notify, notify_perm

from common.api_errors import PublicError
from .models import Feedback


class FeedbackDenied(PublicError):
    """当前状态不允许该反馈动作。"""

    code = "feedback_transition_denied"


def submit(*, title, description="", category, contact="", creator=None):
    """创建一条待处理反馈。匿名 ``creator=None``；署名才记创建人。

    新反馈按权限通知处理者（``reviews.read_feedback``）。
    """
    feedback = Feedback.objects.create(
        title=title,
        description=description or "",
        category=category,
        contact=contact or "",
        creator=creator,
        status=Feedback.STATUS_PENDING,
    )
    notify_perm(
        "review",
        "feedback_submitted",
        "reviews.read_feedback",
        payload={
            "type": "feedback",
            "id": feedback.pk,
            "title": feedback.title,
            "url": f"/feedback/{feedback.pk}",
        },
    )
    return feedback


def close(feedback, actor, *, note=""):
    """了结一条待处理反馈。非法转移抛 FeedbackDenied。"""
    if feedback.status != Feedback.STATUS_PENDING:
        raise FeedbackDenied("当前状态不可了结")
    note = (note or "").strip()
    feedback.status = Feedback.STATUS_CLOSED
    feedback.moderated_by = actor
    feedback.moderated_at = feedback.updated_at = timezone.now()
    feedback.moderation_note = note
    changed = Feedback.objects.filter(pk=feedback.pk, status=Feedback.STATUS_PENDING).update(
        status=Feedback.STATUS_CLOSED, moderated_by=actor, moderated_at=feedback.moderated_at,
        moderation_note=note, updated_at=feedback.updated_at,
    )
    if not changed:
        raise FeedbackDenied("当前状态不可了结")
    if feedback.creator_id is not None:
        payload = {
            "type": "feedback",
            "id": feedback.pk,
            "url": f"/feedback/{feedback.pk}",
        }
        if note:
            payload["reason"] = note
        notify(
            feedback.creator,
            "review",
            "closed",
            actor=actor,
            payload=payload,
        )
    return feedback
