"""统一审核：正交于对象自身生命周期，只门控公开可见性。

一条 Review 恰好挂一个父级（新闻 / 活动 / 教程）。
状态机见 lifecycle.py；此处只给字段与约束。
"""
from django.conf import settings
from django.db import models
from django.utils import timezone



class Review(models.Model):
    """审核记录：待审 → 通过 / 驳回，通过后可下架。"""

    # B1：双写期把旧列折射到 target（B9 删旧列时一并移除）。

    STATUS_PENDING = "pending"
    STATUS_APPROVED = "approved"
    STATUS_REJECTED = "rejected"
    STATUS_REMOVED = "removed"
    STATUS_CHOICES = [
        (STATUS_PENDING, "待审"),
        (STATUS_APPROVED, "通过"),
        (STATUS_REJECTED, "驳回"),
        (STATUS_REMOVED, "下架"),
    ]

    status = models.CharField("状态", max_length=12, choices=STATUS_CHOICES, default=STATUS_PENDING)
    # B2：审计三件套统一命名（moderated_by / moderated_at / moderation_note）。
    # 原为 reviewer / reviewed_at / comment——六张表曾用五套不同的名字指同一组概念。
    moderation_note = models.TextField("评语", blank=True, default="")
    moderated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="moderated_reviews", verbose_name="审核人",
    )
    moderated_at = models.DateTimeField("审核时间", null=True, blank=True)

    # B9：3 个旧列（news / activity / tutorial）已删，target 是唯一锚点。
    target = models.OneToOneField(
        "common.ContentTarget", on_delete=models.CASCADE,
        null=True, blank=True, related_name="review", verbose_name="内容目标",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "审核"
        verbose_name_plural = "审核"
        ordering = ["-created_at"]
        permissions = [
            ("force_publish", "可免审发布"),
            ("moderate", "可审核内容"),
        ]
        constraints = []

    def __str__(self):
        return f"{self.get_status_display()}:{self.target}"


class Feedback(models.Model):
    """意见反馈：无对象投递箱。待处理 → 已了结。"""

    CATEGORY_SUGGESTION = "suggestion"
    CATEGORY_COMPLAINT = "complaint"
    CATEGORY_OTHER = "other"
    CATEGORY_CHOICES = [
        (CATEGORY_SUGGESTION, "建议"),
        (CATEGORY_COMPLAINT, "投诉"),
        (CATEGORY_OTHER, "其他"),
    ]

    STATUS_PENDING = "pending"
    STATUS_CLOSED = "closed"
    STATUS_CHOICES = [
        (STATUS_PENDING, "待处理"),
        (STATUS_CLOSED, "已了结"),
    ]

    category = models.CharField("类别", max_length=20, choices=CATEGORY_CHOICES)
    status = models.CharField("状态", max_length=12, choices=STATUS_CHOICES, default=STATUS_PENDING)
    title = models.CharField("标题", max_length=200)
    description = models.TextField("详细说明", blank=True, default="")
    contact = models.CharField("联系方式（选填）", max_length=100, blank=True, default="")
    creator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="created_feedbacks", verbose_name="创建人",
    )
    # B2：审计三件套（原 closed_by / closed_at / close_note）
    moderated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="closed_feedbacks", verbose_name="了结人",
    )
    moderated_at = models.DateTimeField("了结时间", null=True, blank=True)
    moderation_note = models.TextField("了结说明", blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "意见反馈"
        verbose_name_plural = "意见反馈"
        ordering = ["-created_at"]
        default_permissions = ("add", "change", "delete")
        permissions = [
            ("read_feedback", "可查看并了结意见反馈"),
        ]

    def __str__(self):
        return f"{self.get_category_display()}: {self.title}"


class UserMute(models.Model):
    """全站禁言（纪律处罚）。归属审核模块；表名沿用 messaging 时期（数据零迁移）。"""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="mutes", verbose_name="被禁言用户",
    )
    muted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="issued_mutes", verbose_name="操作人",
    )
    reason = models.TextField("理由", blank=True, default="")
    starts_at = models.DateTimeField("开始时间", default=timezone.now)
    ends_at = models.DateTimeField("结束时间", null=True, blank=True)
    lifted_at = models.DateTimeField("解除时间", null=True, blank=True)

    class Meta:
        db_table = "messaging_usermute"
        verbose_name = "禁言"
        verbose_name_plural = "禁言"
        ordering = ["-starts_at"]
        permissions = [
            ("mute_user", "全站禁言"),
        ]
        indexes = [
            models.Index(fields=["user", "lifted_at", "ends_at"]),
        ]

    def __str__(self):
        return f"{self.user.username} muted by {self.muted_by.username}"
