"""人工通道审核服务（ADR-0006）：通过 / 驳回 / 停用。

Admin 批量动作与 ``/auth/identity-reviews/`` API 共用本模块——政策门禁、
``verified_at`` / ``verified_by``、邮件、会话吊销走同一条路径。访问控制不在此
（ADR-0005：权限由调用方的 ``permission_classes`` / admin ``get_actions`` 判定）。

ADR-0041：通过时设 ``expires_at`` = 通过日 + 认证有效期；驳回清空 ``expires_at``。
"""
from datetime import timedelta

from django.conf import settings
from django.contrib.sessions.models import Session
from django.core.mail import send_mail
from django.db.models import F
from django.urls import reverse
from django.utils import timezone
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from common.api_errors import PublicError
from common.policy import get_policy
from messaging.services import notify

from .models import AccountIdentity, IdentityProof, Profile, UserSession, Verification, verification_valid_days
from .permissions import CanReviewIdentity


class VerificationClosed(Exception):
    """认证通道已关闭，无法通过或驳回身份审核。"""


class IdentityReviewDenied(PublicError):
    """审核动作被权限边界拒绝（自审 / 停用超管）。"""

    code = "identity_review_denied"


def _require_not_self(user, reviewer):
    if reviewer is not None and user.pk == reviewer.pk:
        raise IdentityReviewDenied("不能审核自己的身份材料")


def _require_verification_open():
    if not get_policy().verification_enabled:
        raise VerificationClosed("认证通道已关闭")


def _send(user, subject, message):
    send_mail(
        subject=subject,
        message=message,
        from_email=getattr(settings, "DEFAULT_FROM_EMAIL", None),
        recipient_list=[user.email],
        fail_silently=True,
    )


def revoke_user_sessions(user):
    """立即吊销用户**所有**设备的会话（安全事件：停用 / 重置密码 / 撤销认证 / 注销）。

    is_active=False 只挡新登录；不吊销既有会话的话，被停用账号仍可用当前会话直到过期。
    与「顶替 / 手动下线」不同，这里直接删 Django Session 行：安全事件要立即断线，
    不需要给被吊销设备看「接管设备」提示。``revoked_reason`` 留 ``security`` 以便审计。
    """
    keys = list(UserSession.objects.filter(user=user).values_list("session_key", flat=True))
    UserSession.objects.filter(user=user, revoked_at__isnull=True).update(
        revoked_at=timezone.now(), revoked_reason=UserSession.REVOKE_SECURITY,
    )
    if keys:
        Session.objects.filter(session_key__in=keys).delete()


def approve_manual(user, reviewer):
    """通过身份审核：manual 通道置 approved（+ verified_at / verified_by / expires_at），并发邮件。

    认证态单一事实源是 Verification 行（ADR-0006）。任一未过期 approved 通道 ⇒ 账号已认证。
    expires_at = 通过日 + 认证有效期（ADR-0041）。
    """
    _require_verification_open()
    _require_not_self(user, reviewer)
    now = timezone.now()
    expires_at = now + timedelta(days=verification_valid_days())
    verification, _ = Verification.objects.get_or_create(
        user=user, channel=Verification.CHANNEL_MANUAL,
        defaults={"status": Verification.STATUS_APPROVED, "verified_at": now,
                  "moderated_at": now, "verified_by": reviewer, "expires_at": expires_at},
    )
    if verification.status != Verification.STATUS_APPROVED:
        verification.status = Verification.STATUS_APPROVED
        verification.verified_at = now
        verification.moderated_at = now
        verification.verified_by = reviewer
        verification.expires_at = expires_at
        verification.save(
            update_fields=["status", "verified_at", "moderated_at", "verified_by", "expires_at"],
        )
    notify(
        user,
        "review",
        "identity_resolved",
        actor=reviewer,
        payload={
            "type": "identity",
            "id": user.pk,
            "result": "approved",
            "url": "/profile",
        },
    )
    return verification


def reject_manual(user, reviewer):
    """驳回身份审核：manual 通道置 rejected，并发邮件提示可在面板重交。

    驳回 ≠ 停用账号：账号仍可登录（访客）、可重交证明；仅 manual 通道记驳回态。
    reviewer 保留与 approve 对称的签名，驳回不写入 verified_by。
    """
    _require_verification_open()
    _require_not_self(user, reviewer)
    now = timezone.now()
    verification, _ = Verification.objects.get_or_create(
        user=user, channel=Verification.CHANNEL_MANUAL,
        defaults={"status": Verification.STATUS_REJECTED, "moderated_at": now},
    )
    if verification.status != Verification.STATUS_REJECTED:
        verification.status = Verification.STATUS_REJECTED
        verification.verified_at = None
        verification.verified_by = None
        verification.expires_at = None
        verification.moderated_at = now
        verification.save(
            update_fields=["status", "verified_at", "verified_by", "expires_at", "moderated_at"],
        )
    notify(
        user,
        "review",
        "identity_resolved",
        actor=reviewer,
        payload={
            "type": "identity",
            "id": user.pk,
            "result": "rejected",
            "url": "/profile",
        },
    )
    return verification


def disable_user(user):
    """停用账号：置 is_active=False，吊销既有会话，并发邮件通知当事人联系信息组。

    账号级动作，与认证通道无关——被停用账号既不能登录、既有会话也被立即吊销。
    认证通道关闭时仍可执行。

    超级管理员不走该路径（审计 M-8）：审核动作是「社务管理」，不能把平台所有者
    一键停用；需要停用超管时由超管本人在 admin / shell 处理。
    """
    if user.is_superuser:
        raise IdentityReviewDenied("不能停用超级管理员")
    if user.is_active:
        user.is_active = False
        user.save(update_fields=["is_active"])
        revoke_user_sessions(user)
    _send(
        user,
        "账号已被停用 - 南汇一中传媒社",
        "你的账号已被停用。如有疑问，请联系信息组。",
    )
    return user


def _profile_attr(user, name):
    """读 ``AccountIdentity`` 的实名字段（B4 PR 3b2 之后不在 ``Profile`` 上）。"""
    try:
        identity = user.identity_record
    except AccountIdentity.DoesNotExist:
        return ""
    return getattr(identity, name, "") or ""


class IdentityProofBriefSerializer(serializers.ModelSerializer):
    url = serializers.SerializerMethodField()

    class Meta:
        model = IdentityProof
        fields = ["id", "uploaded_at", "url"]
        read_only_fields = fields

    def get_url(self, obj):
        return reverse("identity_proof_file", args=[obj.pk])


class IdentityReviewSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source="user.username", read_only=True)
    real_name = serializers.SerializerMethodField()
    identity = serializers.SerializerMethodField()
    department = serializers.SerializerMethodField()
    verified_by = serializers.SerializerMethodField()
    proofs = serializers.SerializerMethodField()

    class Meta:
        model = Verification
        fields = [
            "id", "user_id", "username", "real_name", "identity", "department",
            "status", "verified_at", "moderated_at", "verified_by", "proofs",
        ]
        read_only_fields = fields

    def get_real_name(self, obj):
        return _profile_attr(obj.user, "real_name")

    def get_identity(self, obj):
        return _profile_attr(obj.user, "identity")

    def get_department(self, obj):
        # 教师身份的所属部门（德育处 / 体育组）；其余身份恒为空串。
        return _profile_attr(obj.user, "department")

    def get_verified_by(self, obj):
        reviewer = obj.verified_by
        if reviewer is None:
            return None
        return {"id": reviewer.id, "username": reviewer.username}

    def get_proofs(self, obj):
        proofs = obj.user.identity_proofs.all()
        return IdentityProofBriefSerializer(proofs, many=True).data


def _verification_closed_payload():
    return Response(
        {"error": "认证通道已关闭", "reason": "verification_closed"},
        status=status.HTTP_403_FORBIDDEN,
    )


def _identity_denied_payload(exc):
    return Response(
        exc.payload(reason="identity_review_denied"),
        status=status.HTTP_403_FORBIDDEN,
    )


class IdentityReviewViewSet(viewsets.ReadOnlyModelViewSet):
    """人工通道审核队列：一用户一行（其 manual Verification），通过 / 驳回 / 停用。"""

    serializer_class = IdentityReviewSerializer
    # 排序在 get_queryset 里按「待审先到先审 / 历史按审核时间倒序」处理；
    # 清空 OrderingFilter 的默认与可选字段，避免它把带 nulls_last 的排序覆盖掉。
    ordering_fields = []

    def get_queryset(self):
        qs = (
            Verification.objects.filter(channel=Verification.CHANNEL_MANUAL)
            .select_related("user", "user__identity_record", "verified_by")
            .prefetch_related("user__identity_proofs")
        )
        if getattr(self, "action", None) == "list":
            channel_status = self.request.query_params.get("status", Verification.STATUS_PENDING)
            if channel_status:
                qs = qs.filter(status=channel_status)
        ordering = (self.request.query_params.get("ordering") or "").strip()
        if ordering == "-moderated_at":
            # 审核台「已通过 / 已驳回」历史：最新处理的排最前。
            # 旧驳回行没有 moderated_at，放末尾（PostgreSQL DESC 默认 NULLS FIRST，必须显式）。
            return qs.order_by(F("moderated_at").desc(nulls_last=True), "-pk")
        return qs.order_by("pk")

    def get_permissions(self):
        return [IsAuthenticated(), CanReviewIdentity()]

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        verification = self.get_object()
        try:
            approve_manual(verification.user, reviewer=request.user)
        except VerificationClosed:
            return _verification_closed_payload()
        except IdentityReviewDenied as exc:
            return _identity_denied_payload(exc)
        verification.refresh_from_db()
        return Response(self.get_serializer(verification).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        verification = self.get_object()
        try:
            reject_manual(verification.user, reviewer=request.user)
        except VerificationClosed:
            return _verification_closed_payload()
        except IdentityReviewDenied as exc:
            return _identity_denied_payload(exc)
        verification.refresh_from_db()
        return Response(self.get_serializer(verification).data)

    @action(detail=True, methods=["post"])
    def disable(self, request, pk=None):
        verification = self.get_object()
        try:
            disable_user(verification.user)
        except IdentityReviewDenied as exc:
            return _identity_denied_payload(exc)
        verification.refresh_from_db()
        return Response(self.get_serializer(verification).data)
