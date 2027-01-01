import io
import uuid
from datetime import timedelta

from django import forms
from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.contrib.admin.options import BaseModelAdmin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.db.models import F, OuterRef, Q, Subquery
from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join

from common.policy import get_policy

from .authcode import generate_authcode_value, normalize_authcode
from .identity_change import IdentityChangeError, apply_identity_change, identity_label
from .identity_review import IdentityReviewDenied, approve_manual, disable_user, reject_manual
from .member_barcode import export_svg_zip as export_barcode_svg_zip
from .member_barcode import export_zip as export_barcode_zip
from .member_qr import export_zip
from .utils import get_client_ip
from .member_roster import (
    HEADERS,
    ParsedRow,
    RosterParseError,
    auto_match_identities,
    commit_import,
    parse_roster,
    plan_import,
)
from .models import (
    AccountDevice,
    AccountIdentity,
    AccountLifecycle,
    AuthCode,
    AuthCodeRedemption,
    DeviceToken,
    IdentityImportBatch,
    IdentityProof,
    LoginEvent,
    MemberEquipment,
    MemberIdentity,
    Profile,
    RiskBan,
    SecurityQuestion,
    StepUpEvent,
    Verification,
    can_manage_identity_for,
    can_manage_validity_for,
    is_verified,
)


# ---- 审核动作（#31 / ADR-0006）----
# 同时挂在 ProfileAdmin 与 IdentityProofAdmin：queryset 元素都有 .user，按 user 操作其
# manual 认证通道。仅持 accounts.can_review_identity 者可用（get_actions 收口 + 动作内二次校验）。
# 业务路径在 identity_review（与 /auth/identity-reviews/ API 共用）。


def approve_identity(modeladmin, request, queryset):
    """通过身份审核：manual 认证通道置 approved（+ verified_at / verified_by），并发邮件。"""
    if not get_policy().verification_enabled:
        modeladmin.message_user(
            request, "认证通道已关闭，无法通过身份审核。", level=messages.ERROR,
        )
        return
    count = 0
    skipped = 0
    for obj in queryset.select_related("user"):
        if not request.user.has_perm("accounts.can_review_identity"):
            continue  # 防御：get_actions 已收口，此处双保险
        try:
            approve_manual(obj.user, reviewer=request.user)
        except IdentityReviewDenied:
            skipped += 1
            continue
        count += 1
    msg = f"已通过 {count} 个账号的身份审核。"
    if skipped:
        msg += f" 跳过 {skipped} 个（不能审核自己）。"
    modeladmin.message_user(request, msg)


approve_identity.short_description = "通过身份审核"


def reject_identity(modeladmin, request, queryset):
    """驳回身份审核：manual 通道置 rejected，并发邮件提示可在面板重交（#38）。"""
    if not get_policy().verification_enabled:
        modeladmin.message_user(
            request, "认证通道已关闭，无法驳回身份审核。", level=messages.ERROR,
        )
        return
    count = 0
    skipped = 0
    for obj in queryset.select_related("user"):
        if not request.user.has_perm("accounts.can_review_identity"):
            continue
        try:
            reject_manual(obj.user, reviewer=request.user)
        except IdentityReviewDenied:
            skipped += 1
            continue
        count += 1
    msg = f"已驳回 {count} 个账号的身份审核。"
    if skipped:
        msg += f" 跳过 {skipped} 个（不能审核自己）。"
    modeladmin.message_user(request, msg)


reject_identity.short_description = "驳回身份审核"


def disable_account(modeladmin, request, queryset):
    """停用账号：置 is_active=False，并发邮件通知当事人联系信息组。"""
    count = 0
    skipped = 0
    for obj in queryset.select_related("user"):
        if not request.user.has_perm("accounts.can_review_identity"):
            continue
        try:
            disable_user(obj.user)
        except IdentityReviewDenied:
            skipped += 1
            continue
        count += 1
    msg = f"已停用 {count} 个账号。"
    if skipped:
        msg += f" 跳过 {skipped} 个（超级管理员不可停用）。"
    modeladmin.message_user(request, msg)


disable_account.short_description = "停用账号"


_IDENTITY_ACTIONS = (approve_identity, reject_identity, disable_account)


class _IdentityReviewActionsMixin:
    """只把审核动作暴露给持 can_review_identity 者。"""

    def get_actions(self, request):
        actions = super().get_actions(request)  # type: ignore[misc]
        if not request.user.has_perm("accounts.can_review_identity"):
            for fn in _IDENTITY_ACTIONS:
                actions.pop(fn.__name__, None)
        return actions


class VerifiedFilter(admin.SimpleListFilter):
    """按账号「已认证」过滤（任一未过期 Verification 通道 approved 即已认证）。"""

    title = "认证状态"
    parameter_name = "verified"

    def lookups(self, request, model_admin):
        return [("yes", "已认证"), ("no", "未认证")]

    def queryset(self, request, qs):
        now = timezone.now()
        approved = Profile.objects.filter(
            user__pk__in=Verification.objects.filter(
                status=Verification.STATUS_APPROVED
            )
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .values_list("user_id", flat=True)
        )
        if self.value() == "yes":
            return qs.filter(pk__in=approved)
        if self.value() == "no":
            return qs.exclude(pk__in=approved)
        return qs


class ManualChannelStatusFilter(admin.SimpleListFilter):
    """按该用户人工通道 Verification 状态过滤身份证明行。"""

    title = "人工通道状态"
    parameter_name = "manual_status"

    def lookups(self, request, model_admin):
        return Verification.STATUSES

    def queryset(self, request, qs):
        value = self.value()
        if not value:
            return qs
        return qs.filter(
            user_id__in=Verification.objects.filter(
                channel=Verification.CHANNEL_MANUAL, status=value,
            ).values("user_id")
        )


def _identity_field(profile, name):
    """读 ``AccountIdentity`` 的字段；缺行返回空串（与 CharField 的空值一致）。"""
    try:
        return getattr(profile.user.identity_record, name)
    except ObjectDoesNotExist:
        return ""


def _lifecycle_field(profile, name):
    """读 ``AccountLifecycle`` 的字段；缺行返回 ``None``（与时间/布尔字段的空值一致）。"""
    try:
        return getattr(profile.user.lifecycle, name)
    except ObjectDoesNotExist:
        return None


class ProfileAdmin(_IdentityReviewActionsMixin, admin.ModelAdmin):
    list_display = (
        "user", "real_name_of", "identity_of", "card_no_of",
        "verified", "deleted", "registration_deadline_of",
    )
    list_filter = (VerifiedFilter, "user__identity_record__identity", "user__lifecycle__deleted_at")
    search_fields = (
        "user__username", "user__email",
        "user__identity_record__real_name", "user__identity_record__pending_card_no",
    )
    actions = list(_IDENTITY_ACTIONS)

    def get_queryset(self, request):
        # list_display 用的是 callable（``user__`` 双下划线在 list_display 不生效），
        # 必须一次性 join 好，否则每行多两次查询。
        return super().get_queryset(request).select_related(
            "user__identity_record", "user__lifecycle",
        )

    @admin.display(description="真实姓名")
    def real_name_of(self, obj):
        return _identity_field(obj, "real_name")

    @admin.display(description="身份")
    def identity_of(self, obj):
        return _identity_field(obj, "identity")

    @admin.display(description="校牌号")
    def card_no_of(self, obj):
        return _identity_field(obj, "pending_card_no")

    @admin.display(description="注册认证截止")
    def registration_deadline_of(self, obj):
        return _lifecycle_field(obj, "registration_deadline")

    @admin.display(boolean=True, description="已认证")
    def verified(self, obj):
        return is_verified(obj.user)

    @admin.display(boolean=True, description="已注销")
    def deleted(self, obj):
        return _lifecycle_field(obj, "deleted_at") is not None

    def get_readonly_fields(self, request, obj=None):
        # B4 之后这 8 个字段已不在 Profile 上，改由 AccountIdentity / AccountLifecycle
        # 承载；本页只浏览展示资料，生命周期字段的编辑走各自的 admin 或业务路径。
        return ()


class IdentityProofAdmin(_IdentityReviewActionsMixin, admin.ModelAdmin):
    """身份证明材料（审计留底）：只读浏览 + 审核动作；图经鉴权下载视图服务（不经公开 MEDIA_URL）。"""

    list_display = ("id", "user", "uploaded_at", "manual_channel_status", "proof_thumb")
    readonly_fields = ("user", "uploaded_at", "proof_image")
    search_fields = ("user__username", "user__email")
    list_filter = (ManualChannelStatusFilter, "uploaded_at")
    actions = list(_IDENTITY_ACTIONS)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        manual = Verification.objects.filter(
            user_id=OuterRef("user_id"),
            channel=Verification.CHANNEL_MANUAL,
        )
        return qs.annotate(manual_status=Subquery(manual.values("status")[:1]))

    # 永久留底：不允许增 / 改 / 删
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    # 仅持 can_review_identity 者可见此审核台（含证明图）
    def has_module_permission(self, request):
        return request.user.has_perm("accounts.can_review_identity")

    def has_view_permission(self, request, obj=None):
        return request.user.has_perm("accounts.can_review_identity")

    @admin.display(description="人工通道状态", ordering="manual_status")
    def manual_channel_status(self, obj):
        status = getattr(obj, "manual_status", None)
        if not status:
            return "—"
        return dict(Verification.STATUSES).get(status, status)

    @admin.display(description="缩略图")
    def proof_thumb(self, obj):
        if not obj.pk:
            return "-"
        url = f"/auth/identity-proof/{obj.pk}/"
        return format_html(
            '<a href="{}" target="_blank" rel="noopener">'
            '<img src="{}" style="max-height:240px;border-radius:4px" />'
            "</a>",
            url,
            url,
        )

    @admin.display(description="证明材料")
    def proof_image(self, obj):
        if not obj.pk:
            return "-"
        proofs = IdentityProof.objects.filter(user_id=obj.user_id).order_by("-uploaded_at")
        return format_html_join(
            "",
            '<img src="/auth/identity-proof/{}/" alt="身份证明" '
            'style="max-width:100%;max-height:72vh;display:block;'
            'margin:0 auto 16px;border-radius:6px" />',
            ((p.pk,) for p in proofs),
        )


class ProfileInline(admin.StackedInline):
    """用户详情页内嵌展示资料（头像 / 昵称 / 生日 / 性别 / 简介）。

    B4（2026-10-30）把实名与生命周期字段拆到 ``AccountIdentity`` /
    ``AccountLifecycle`` 之后，本 inline 只剩展示资料。**不要再往
    ``get_readonly_fields()`` 里写生命周期字段名**——Profile 上没有这些列，
    ``label_for_field`` 会抛 ``AttributeError``，整页 500（2026-11-01 事故）。
    """

    model = Profile
    fk_name = "user"  # Profile 仅 user 一个 FK→User；显式绑定，防后续新增 FK 时歧义


class AccountIdentityInlineForm(forms.ModelForm):
    """实名资料内联：身份可改（需 ``accounts.manage_identity``）+ 必填变更原因。

    原因不落到 ``AccountIdentity``（没有这一列），由 admin 写进该用户的后台 History；
    这里只负责在「身份真的变了」时强制填写，避免空原因溜过表单层。
    """

    change_reason = forms.CharField(
        label="身份变更原因",
        required=False,
        max_length=200,
        help_text="更改身份时必填；会记入该用户的后台历史，并发给本人。",
    )

    class Meta:
        model = AccountIdentity
        fields = (
            "real_name",
            "identity",
            "change_reason",
            "pending_card_no",
            "real_name_changed_at",
        )

    def clean(self):
        cleaned = super().clean()
        old = (self.initial.get("identity") or "")
        new = cleaned.get("identity") or ""
        if old != new and not (cleaned.get("change_reason") or "").strip():
            self.add_error("change_reason", "更改身份必须填写变更原因。")
        return cleaned


class AccountIdentityInline(admin.StackedInline):
    """实名资料（B4 拆表）：真实姓名可由管理员更正，身份改名权限者更正。

    - ``real_name`` 可改（2026-11-11）：本人年度一次的限制只约束自助修改，
      管理员在后台更正不受影响，也不写 ``real_name_changed_at``；
    - ``identity`` 可改（2026-12）：仅持 ``accounts.manage_identity`` 且目标账号层级
      更低时（``can_manage_identity_for``；超级管理员豁免，可改自己与其他超管）；
      离开「教师」时由
      ``identity_change.apply_identity_change`` 清空部门、发站内信 + 邮件；
    - ``pending_card_no`` / ``real_name_changed_at`` 仍只读（校牌号走名册导入 / 绑定）。
    """

    model = AccountIdentity
    form = AccountIdentityInlineForm
    fk_name = "user"
    extra = 0
    max_num = 1
    can_delete = False
    fields = ("real_name", "identity", "change_reason", "pending_card_no", "real_name_changed_at")
    readonly_fields = ("identity", "pending_card_no", "real_name_changed_at")

    def has_add_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        """跳过 InlineModelAdmin 的「无模型 CRUD 权限就清空」检查。

        默认实现在 ``obj=None`` 时（权限探针阶段）按 ``accounts.view/change_accountidentity``
        把集合清成 ``none()``；身份改名走命名权限 ``accounts.manage_identity``，照默认实现
        只持该权限的人会拿到空表单集——界面看着能改，提交后什么都不发生。
        """
        if request.user.has_perm("accounts.manage_identity"):
            return BaseModelAdmin.get_queryset(self, request)
        return super().get_queryset(request)

    def has_change_permission(self, request, obj=None):
        # 持身份改名权限的人可以编辑本内联（否则自己连真实姓名也改不了）；
        # 身份字段本身仍由 get_readonly_fields 按同一判定收口。
        if obj is not None and can_manage_identity_for(request.user, obj):
            return True
        return super().has_change_permission(request, obj)

    def get_readonly_fields(self, request, obj=None):
        ro = list(self.readonly_fields)
        if obj is not None and can_manage_identity_for(request.user, obj):
            ro.remove("identity")
        else:
            ro.append("change_reason")
        return ro


class AccountLifecycleInline(admin.StackedInline):
    """账号生命周期（B4 拆表）：系统字段只读；注册认证截止沿用原权限口径。

    ``registration_deadline`` 仅持 ``accounts.manage_validity`` 且目标是下位权限
    用户时可改，其余（超期停用 / 注销 / 提示已读 / 强制改密）一律系统维护。
    """

    model = AccountLifecycle
    fk_name = "user"
    extra = 0
    max_num = 1
    can_delete = False
    fields = (
        "registration_deadline",
        "expiry_disabled_at",
        "deleted_at",
        "validity_notice_ack",
        "must_change_password",
    )
    readonly_fields = (
        "expiry_disabled_at",
        "deleted_at",
        "validity_notice_ack",
        "must_change_password",
    )

    def has_add_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        ro: list[str] = list(self.readonly_fields)
        if not can_manage_validity_for(request.user, obj):
            ro.append("registration_deadline")
        return ro


class VerificationInline(admin.TabularInline):
    """用户详情页内嵌认证通道（ADR-0041）：expires_at 可改 = 修改有效期。

    通道由系统 / 流程创建，不手建、不删除；「有效期至」仅在当前操作者持
    accounts.manage_validity 且目标是下位权限用户时可编辑（平级 / 上位拒绝）。
    """

    model = Verification
    fk_name = "user"  # Verification 有 user 与 verified_by 两个 User FK，显式绑定
    extra = 0
    can_delete = False
    fields = ("channel", "status", "identifier", "verified_at", "expires_at")
    readonly_fields = ("channel", "status", "identifier", "verified_at")

    def has_add_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        ro = list(self.readonly_fields)
        if not can_manage_validity_for(request.user, obj):
            ro.append("expires_at")
        return ro


class MemberEquipmentInline(admin.TabularInline):
    """用户详情页内嵌「我的设备」：管理员点开社员即可看到其登记物品。

    只读展示（新增/修改走社员自己的个人中心）；允许删除明显不合适的条目。
    """

    model = MemberEquipment
    fk_name = "user"
    extra = 0
    fields = ("name", "created_at", "updated_at")
    readonly_fields = ("name", "created_at", "updated_at")

    def has_add_permission(self, request, obj=None):
        return False


class CustomUserAdmin(UserAdmin):
    list_display = ("username", "email", "first_name", "last_name", "is_staff", "is_active", "deleted")
    list_filter = ("is_staff", "is_active", "lifecycle__deleted_at")
    search_fields = ("username", "email", "first_name", "last_name")
    ordering = ("username",)
    inlines = [
        ProfileInline,
        AccountIdentityInline,
        AccountLifecycleInline,
        VerificationInline,
        MemberEquipmentInline,
    ]
    actions = ["ban_users", "mute_users", "force_delete_accounts"]

    #: 强制删除要逐字输入的确认口令（防止误点 / 手滑）。
    FORCE_DELETE_CONFIRM_TEXT = "彻底删除"

    def get_queryset(self, request):
        # 已注销列读 user.lifecycle：一次性 select_related，避免列表 N+1。
        return super().get_queryset(request).select_related("lifecycle")

    def save_formset(self, request, form, formset, change):
        """实名资料内联保存后处理身份变更（清部门 / 通知 / 原因入 History）。"""
        changes = []
        if change and formset.model is AccountIdentity:
            for inline_form in formset.forms:
                data = getattr(inline_form, "cleaned_data", None)
                if not data or not data.get("identity"):
                    continue
                old = inline_form.initial.get("identity") or ""
                new = data["identity"]
                if old != new:
                    changes.append(
                        (inline_form.instance, old, new, data.get("change_reason") or "")
                    )
        super().save_formset(request, form, formset, change)
        for identity, old, new, reason in changes:
            try:
                changed = apply_identity_change(
                    identity, old, new, actor=request.user, reason=reason,
                )
            except IdentityChangeError as exc:  # 表单已校验过，这里只兜底
                self.message_user(
                    request,
                    f"身份已保存，但后续处理失败：{exc}",
                    level=messages.WARNING,
                )
                continue
            if not changed:
                continue
            self.log_change(
                request,
                form.instance,
                f"身份：{identity_label(old)} → {identity_label(new)}；原因：{reason.strip()}",
            )
            self.message_user(
                request,
                f"已将 {form.instance.username} 的身份改为「{identity_label(new)}」，并通知本人。",
                level=messages.SUCCESS,
            )

    @admin.display(boolean=True, description="已注销")
    def deleted(self, obj):
        lifecycle = getattr(obj, "lifecycle", None)
        return bool(lifecycle and lifecycle.deleted_at is not None)

    def get_actions(self, request):
        actions = super().get_actions(request)
        if not request.user.has_perm("reviews.mute_user"):
            actions.pop("mute_users", None)
        return actions

    @admin.action(description="封禁")
    def ban_users(self, request, queryset):
        """批量封禁：停用账号、吊销会话、发邮件。不可封禁自己或超级管理员。"""
        ok = skip = 0
        for user in queryset:
            if user.pk == request.user.pk or user.is_superuser or not user.is_active:
                skip += 1
                continue
            disable_user(user)
            ok += 1
        self.message_user(request, f"已封禁 {ok} 个账号。跳过 {skip} 个。")

    @admin.action(description="全站禁言")
    def mute_users(self, request, queryset):
        """批量全站禁言（永久）。需 reviews.mute_user；已禁言 / 自己跳过。"""
        from messaging.services import MessagingError
        from reviews.discipline import mute_user

        if not request.user.has_perm("reviews.mute_user"):
            self.message_user(request, "没有全站禁言权限。", level=messages.ERROR)
            return
        ok = skip = 0
        for user in queryset:
            try:
                mute_user(request.user, user, reason="后台批量禁言")
                ok += 1
            except MessagingError:
                skip += 1
        self.message_user(request, f"已禁言 {ok} 个账号。跳过 {skip} 个。")

    @admin.action(description="强制彻底删除（不可恢复）")
    def force_delete_accounts(self, request, queryset):
        """物理删除账号（ADR-0052）：先出确认页，逐字输入口令后才执行。

        管理员可删普通账号；删管理员 / 超管需要超级管理员（规则在
        :func:`accounts.hard_delete.can_hard_delete` 里统一收口，这里只在确认页上
        把不可删的标出来）。
        """
        from .hard_delete import (
            MODE_CHOICES,
            MODE_KEEP,
            HardDeleteError,
            can_hard_delete,
            hard_delete_account,
        )

        if request.POST.get("post") != "yes":
            targets = []
            for user in queryset.select_related("profile"):
                allowed, why = can_hard_delete(request.user, user)
                targets.append((user, allowed, why))
            context = {
                **self.admin_site.each_context(request),
                "title": "强制彻底删除账号",
                "targets": targets,
                "mode_choices": MODE_CHOICES,
                "confirm_text": self.FORCE_DELETE_CONFIRM_TEXT,
                "action_name": "force_delete_accounts",
                "action_checkbox_name": helpers.ACTION_CHECKBOX_NAME,
                "opts": self.model._meta,
                "media": self.media,
            }
            return TemplateResponse(
                request, "admin/accounts/force_delete_confirm.html", context,
            )

        typed = (request.POST.get("confirm") or "").strip()
        if typed != self.FORCE_DELETE_CONFIRM_TEXT:
            self.message_user(
                request,
                f"未执行：确认文字应为「{self.FORCE_DELETE_CONFIRM_TEXT}」。",
                level=messages.ERROR,
            )
            return HttpResponseRedirect(request.get_full_path())

        mode = request.POST.get("mode") or MODE_KEEP
        reason = (request.POST.get("reason") or "").strip()
        ip = get_client_ip(request)

        ok = skipped = 0
        failures: list[str] = []
        for user in queryset:
            try:
                hard_delete_account(
                    user, actor=request.user, mode=mode, reason=reason, ip=ip,
                )
                ok += 1
            except HardDeleteError as exc:
                skipped += 1
                failures.append(f"{user.username}：{exc.message}")
        if ok:
            self.message_user(request, f"已彻底删除 {ok} 个账号，审计记录已留存。")
        for line in failures:
            self.message_user(request, f"跳过 {line}", level=messages.WARNING)
        if not ok and not skipped:
            self.message_user(request, "没有可删除的账号。", level=messages.WARNING)
        return HttpResponseRedirect(request.get_full_path())


admin.site.unregister(User)
admin.site.register(User, CustomUserAdmin)
admin.site.register(Profile, ProfileAdmin)
admin.site.register(IdentityProof, IdentityProofAdmin)


# ---- 认证码（ADR-0020，生成侧）----
# 生成 / 吊销全在 Django 后台（不建前端管理页）；权限 = 标准 CRUD
# （accounts.add_authcode / view / change / delete，由 0012 授权迁移授给 社长 / 信息组；
# 后台操作需 is_staff）。生成 / 吊销不受站点「认证通道」开关约束（可先备码）；
# 兑换侧受约束（见 views.verification_authcode_redeem_view）。


class AuthCodeStatusFilter(admin.SimpleListFilter):
    """按派生状态过滤：有效 / 已过期 / 已用尽 / 已吊销（优先级：吊销 > 过期 > 用尽）。"""

    title = "状态"
    parameter_name = "status"

    def lookups(self, request, model_admin):
        return [
            ("valid", "有效"),
            ("expired", "已过期"),
            ("exhausted", "已用尽"),
            ("revoked", "已吊销"),
        ]

    def queryset(self, request, qs):
        value = self.value()
        if not value:
            return qs
        now = timezone.now()
        if value == "revoked":
            return qs.filter(revoked_at__isnull=False)
        qs = qs.filter(revoked_at__isnull=True)
        if value == "expired":
            return qs.filter(expires_at__lte=now)
        qs = qs.filter(expires_at__gt=now)
        if value == "exhausted":
            return qs.filter(used_count__gte=F("max_uses"))
        if value == "valid":
            return qs.filter(used_count__lt=F("max_uses"))
        return qs


class AuthCodeAdminForm(forms.ModelForm):
    """后台表单：码值归一化（去空格 / 连字符、转大写）后做唯一校验。"""

    class Meta:
        model = AuthCode
        fields = "__all__"

    def clean_code(self):
        value = normalize_authcode(self.cleaned_data.get("code", ""))
        if not value:
            raise forms.ValidationError("请输入有效的认证码。")
        return value


@admin.action(description="吊销认证码（不回溯已通过者）")
def revoke_authcodes(modeladmin, request, queryset):
    """软吊销：只停后续兑换，不改已通过用户的认证状态。"""
    if not request.user.has_perm("accounts.change_authcode"):
        modeladmin.message_user(request, "没有吊销认证码的权限。", level=messages.ERROR)
        return
    now = timezone.now()
    count = 0
    for obj in queryset:
        if obj.revoked_at is not None:
            continue
        obj.revoked_at = now
        obj.save(update_fields=["revoked_at"])
        count += 1
    modeladmin.message_user(request, f"已吊销 {count} 个认证码（已吊销的跳过）。")


class AuthCodeRedemptionInline(admin.TabularInline):
    """码详情页内嵌兑换记录（只读）。"""

    model = AuthCodeRedemption
    extra = 0
    can_delete = False
    readonly_fields = ("user", "redeemed_at")

    def has_add_permission(self, request, obj=None):
        return False


class AuthCodeAdmin(admin.ModelAdmin):
    """认证码：后台直接创造（新增预生成 12 位码、可手改）+ 软吊销 + 删除规则。"""

    form = AuthCodeAdminForm
    fields = ("code", "note", "expires_at", "max_uses", "used_count", "created_by", "created_at", "revoked_at")
    list_display = ("code", "status_display", "uses_display", "expires_at", "created_by", "note", "created_at")
    list_filter = (AuthCodeStatusFilter, "created_by", "created_at")
    search_fields = ("code", "note", "created_by__username")
    inlines = [AuthCodeRedemptionInline]
    actions = [revoke_authcodes]
    ordering = ("-created_at",)

    def get_readonly_fields(self, request, obj=None):
        # 生成后：码 / 可用次数 / 生成人不可改；备注与有效期可改（「延期」场景）。
        if obj is None:
            return ("created_by", "created_at", "used_count", "revoked_at")
        return ("code", "max_uses", "created_by", "created_at", "used_count", "revoked_at")

    def get_changeform_initial_data(self, request):
        # 新增表单自动预生成 12 位码（可手改 = 自定义码）；有效期初始「当前 +30 天」。
        return {
            "code": generate_authcode_value(),
            "expires_at": timezone.now() + timedelta(days=30),
            "max_uses": 1,
        }

    def save_model(self, request, obj, form, change):
        if not change and obj.created_by_id is None:
            obj.created_by = request.user  # 生成人自动 = 当前操作者
        super().save_model(request, obj, form, change)

    def has_delete_permission(self, request, obj=None):
        # 仅从未使用且未吊销的码可删（纠错清理）；其余留审计。
        if obj is not None and (obj.used_count > 0 or obj.revoked_at is not None):
            return False
        return super().has_delete_permission(request, obj)

    @admin.display(description="状态")
    def status_display(self, obj):
        return {
            "valid": "有效",
            "expired": "已过期",
            "exhausted": "已用尽",
            "revoked": "已吊销",
        }.get(obj.status, obj.status)

    @admin.display(description="已用次数")
    def uses_display(self, obj):
        return f"{obj.used_count}/{obj.max_uses}"


class AuthCodeRedemptionAdmin(admin.ModelAdmin):
    """兑换记录（审计）：全局只读追溯，按用户 / 码搜索；随认证码查看权限可见。"""

    list_display = ("user", "authcode", "redeemed_at")
    search_fields = ("user__username", "user__email", "authcode__code")
    list_filter = ("redeemed_at",)

    def has_module_permission(self, request):
        return request.user.has_perm("accounts.view_authcode")

    def has_view_permission(self, request, obj=None):
        return request.user.has_perm("accounts.view_authcode")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


admin.site.register(AuthCode, AuthCodeAdmin)
admin.site.register(AuthCodeRedemption, AuthCodeRedemptionAdmin)


# ---- 社员身份编号（ADR-0025）----
# 名册模块整体由命名工作流权限 accounts.manage_member_roster 收口：
# 列表 / 编辑 / 导入 / 导出二维码 / 自动重匹配 / 解绑，全部走同一枚权限。

_ROSTER_PERM = "accounts.manage_member_roster"


def _rows_to_payload(rows):
    """ParsedRow → 可缓存的纯数据（预检与确认之间暂存）。"""
    return [
        {
            "row_no": r.row_no,
            "values": r.values,
            "errors": list(r.errors),
            "warnings": list(r.warnings),
        }
        for r in rows
    ]


def _rows_from_payload(payload):
    return [
        ParsedRow(
            row_no=item["row_no"],
            values=item["values"],
            errors=list(item.get("errors", [])),
            warnings=list(item.get("warnings", [])),
        )
        for item in payload
    ]


class MemberIdentityBoundFilter(admin.SimpleListFilter):
    title = "绑定状态"
    parameter_name = "bound"

    def lookups(self, request, model_admin):
        return [("yes", "已绑定"), ("no", "未绑定")]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(user__isnull=False)
        if self.value() == "no":
            return queryset.filter(user__isnull=True)
        return queryset


@admin.action(description="导出二维码（ZIP / PNG）")
def export_member_qr(modeladmin, request, queryset):
    """批量导出所选社员身份的二维码（文件名：识别码_姓名.png，512px 上下）。"""
    rows = list(queryset.order_by("code"))
    if not rows:
        modeladmin.message_user(request, "没有可导出的行。", level=messages.WARNING)
        return
    payload = export_zip(rows)
    stamp = timezone.localtime().strftime("%Y%m%d-%H%M")
    response = HttpResponse(payload, content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="member-qr-{stamp}.zip"'
    return response


@admin.action(description="导出条形码（扫码 / 扫码枪查询 · ZIP / PNG）")
def export_member_barcode(modeladmin, request, queryset):
    """批量导出所选社员身份的 Code128 条形码（文件名：识别码_姓名.png；内容 = 裸识别码）。

    定位：仅供扫码枪 / 手工输入到后台检索。微信等手机扫码软件扫一维条码只会显示数字、
    不会打开链接（2026-10-19 实测）——「扫码打开校验页」请用二维码导出（带签名 URL）。
    """
    rows = list(queryset.order_by("code"))
    if not rows:
        modeladmin.message_user(request, "没有可导出的行。", level=messages.WARNING)
        return
    payload = export_barcode_zip(rows)
    stamp = timezone.localtime().strftime("%Y%m%d-%H%M")
    response = HttpResponse(payload, content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="member-barcode-{stamp}.zip"'
    return response


@admin.action(description="导出条形码 SVG（矢量 · 透明底 · ZIP）")
def export_member_barcode_svg(modeladmin, request, queryset):
    """批量导出所选社员身份的 Code128 条形码 SVG（文件名：识别码_姓名.svg）。

    与 PNG 导出的几何完全一致，区别只有两点：矢量（印刷任意放大不糊）、
    **背景透明**（不画底色矩形，条间空隙露出工牌底色）。内容同为 12 位签名载荷。
    """
    rows = list(queryset.order_by("code"))
    if not rows:
        modeladmin.message_user(request, "没有可导出的行。", level=messages.WARNING)
        return
    payload = export_barcode_svg_zip(rows)
    stamp = timezone.localtime().strftime("%Y%m%d-%H%M")
    response = HttpResponse(payload, content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="member-barcode-svg-{stamp}.zip"'
    return response


@admin.action(description="重新运行自动匹配（所选未绑定行）")
def rerun_member_match(modeladmin, request, queryset):
    matched = auto_match_identities(rows=list(queryset))
    modeladmin.message_user(request, f"自动匹配完成：新绑定 {matched} 条。")


@admin.action(description="解绑账号（保留名册行）")
def unbind_member_identity(modeladmin, request, queryset):
    count = 0
    for row in queryset.filter(user__isnull=False):
        row.user = None
        row.bound_at = None
        row.bound_by = None
        row.bind_method = ""
        row.save(update_fields=["user", "bound_at", "bound_by", "bind_method", "updated_at"])
        count += 1
    modeladmin.message_user(request, f"已解绑 {count} 条。")


class MemberIdentityAdmin(admin.ModelAdmin):
    """社员身份：名册行管理 + 导入子页面（两步式）+ 二维码导出。"""

    change_list_template = "admin/accounts/memberidentity/change_list.html"

    list_display = (
        "name", "cohort", "code", "user_display",
        "bind_method_display", "status", "phone",
    )
    list_filter = (MemberIdentityBoundFilter, "cohort", "status")
    search_fields = ("name", "code", "card_no", "phone", "user__username")
    actions = (export_member_qr, export_member_barcode, export_member_barcode_svg, rerun_member_match, unbind_member_identity)
    readonly_fields = ("bound_at", "bound_by", "bind_method", "created_at", "updated_at")
    fieldsets = (
        (
            "名册信息",
            {"fields": ("name", "class_no", "card_no", "admit_year",
                        "joined_on_raw", "cohort", "gender", "phone")},
        ),
        ("编号", {"fields": ("code", "status")}),
        ("绑定", {"fields": ("user", "bind_method", "bound_at", "bound_by", "import_batch")}),
        ("时间", {"fields": ("created_at", "updated_at")}),
    )

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if "user" in form.base_fields:
            form.base_fields["user"].required = False  # 允许置空 = 解绑
        return form

    def save_model(self, request, obj, form, change):
        # 后台手动绑定 / 解绑时补记绑定元数据（只在 user 变化时动）。
        if change:
            previous = (
                MemberIdentity.objects.filter(pk=obj.pk)
                .values_list("user_id", flat=True)
                .first()
            )
            if previous != obj.user_id:
                if obj.user_id:
                    obj.bound_at = timezone.now()
                    obj.bound_by = request.user
                    obj.bind_method = MemberIdentity.BIND_ADMIN
                else:
                    obj.bound_at = None
                    obj.bound_by = None
                    obj.bind_method = ""
        super().save_model(request, obj, form, change)

    def get_actions(self, request):
        actions = super().get_actions(request)
        if not request.user.has_perm(_ROSTER_PERM):
            for name in ("export_member_qr", "export_member_barcode", "export_member_barcode_svg", "rerun_member_match", "unbind_member_identity"):
                actions.pop(name, None)
        return actions

    # ---- 模块权限收口（全部走 manage_member_roster；超管天然放行）----
    def has_module_permission(self, request):
        return request.user.has_perm(_ROSTER_PERM)

    def has_view_permission(self, request, obj=None):
        return request.user.has_perm(_ROSTER_PERM)

    def has_add_permission(self, request):
        return request.user.has_perm(_ROSTER_PERM)

    def has_change_permission(self, request, obj=None):
        return request.user.has_perm(_ROSTER_PERM)

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

    @admin.display(description="绑定账号")
    def user_display(self, obj):
        return obj.user.username if obj.user_id else "—"

    @admin.display(description="绑定方式")
    def bind_method_display(self, obj):
        return obj.get_bind_method_display() if obj.bind_method else "—"

    # ---- 导入子页面（上传 → 预检 → 确认）+ 模板下载 ----
    def get_urls(self):
        custom = [
            path(
                "import/",
                self.admin_site.admin_view(self.import_view),
                name="accounts_memberidentity_import",
            ),
            path(
                "import/template/",
                self.admin_site.admin_view(self.template_view),
                name="accounts_memberidentity_import_template",
            ),
        ]
        return custom + super().get_urls()

    def _require_roster_perm(self, request):
        if not request.user.has_perm(_ROSTER_PERM):
            raise PermissionDenied

    def import_view(self, request):
        self._require_roster_perm(request)
        context = {
            **self.admin_site.each_context(request),
            "title": "导入名册",
            "opts": self.model._meta,
            "headers": HEADERS,
            "preview": None,
            "report": None,
        }

        if request.method == "POST" and request.POST.get("cancel"):
            pass  # 取消：留在上传态

        elif request.method == "POST" and request.POST.get("stash"):
            stash_key = f"member-roster-import:{request.POST.get('stash')}"
            stash = cache.get(stash_key)
            if stash is None:
                messages.error(request, "预检数据已过期，请重新上传。")
            else:
                batch = commit_import(
                    _rows_from_payload(stash["rows"]),
                    file_name=stash["file_name"],
                    operator=request.user,
                )
                cache.delete(stash_key)
                report = dict(batch.summary or {})
                report["file_name"] = batch.file_name
                context["report"] = report

        elif request.method == "POST" and request.FILES.get("file"):
            upload = request.FILES["file"]
            try:
                rows = parse_roster(upload.name, upload.read())
            except RosterParseError as exc:
                messages.error(request, str(exc))
            else:
                plan = plan_import(rows)
                stash_id = uuid.uuid4().hex
                cache.set(
                    f"member-roster-import:{stash_id}",
                    {"file_name": upload.name, "rows": _rows_to_payload(rows)},
                    timeout=900,
                )
                context["preview"] = {
                    "stash_id": stash_id,
                    "file_name": upload.name,
                    "counts": plan["counts"],
                    "items": [
                        {
                            "row_no": item["row"].row_no,
                            "name": item["row"].values.get("姓名", ""),
                            "cohort": item["row"].values.get("届数", ""),
                            "action": item["action"],
                            "code": item["code"] or "",
                            "note": item["note"],
                        }
                        for item in plan["items"]
                    ],
                }

        return render(request, "admin/accounts/memberidentity/import.html", context)

    def template_view(self, request):
        self._require_roster_perm(request)
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "名册"
        sheet.append(HEADERS)
        sheet.append(["张三", "1", "1", 2026, "20260303", 2, "男", "13800000000"])
        buffer = io.BytesIO()
        workbook.save(buffer)
        response = HttpResponse(
            buffer.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = 'attachment; filename="member-roster-template.xlsx"'
        return response


class IdentityImportBatchAdmin(admin.ModelAdmin):
    """导入批次（审计）：只读列表，随名册管理权限可见。"""

    list_display = ("file_name", "uploaded_by", "uploaded_at", "summary_display")
    list_filter = ("uploaded_at",)
    search_fields = ("file_name", "uploaded_by__username")

    def has_module_permission(self, request):
        return request.user.has_perm(_ROSTER_PERM)

    def has_view_permission(self, request, obj=None):
        return request.user.has_perm(_ROSTER_PERM)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

    @admin.display(description="统计")
    def summary_display(self, obj):
        s = obj.summary or {}
        if not s:
            return "—"
        return (
            f"新增 {s.get('created', 0)} · 更新 {s.get('updated', 0)} · "
            f"冲突 {s.get('conflicts', 0)} · 错误 {s.get('errors', 0)} · "
            f"自动绑定 {s.get('auto_matched', 0)}"
        )


admin.site.register(MemberIdentity, MemberIdentityAdmin)
admin.site.register(IdentityImportBatch, IdentityImportBatchAdmin)


# ---- 安全验证（Step-up，ADR-0026）----


@admin.register(SecurityQuestion)
class SecurityQuestionAdmin(admin.ModelAdmin):
    """安全问题（安全验证）：供信息组排查 / 重置；答案只存哈希（后台不可见明文）。"""

    list_display = ("user", "question_text", "created_at", "updated_at")
    search_fields = ("user__username", "user__email", "question_text")
    ordering = ("-created_at",)


@admin.register(StepUpEvent)
class StepUpEventAdmin(admin.ModelAdmin):
    """安全验证记录（审计，只读）：谁 / 何时 / 哪方式 / 成败 / IP。"""

    list_display = ("user", "scope", "method", "result", "ip", "created_at")
    list_filter = ("scope", "method", "result")
    search_fields = ("user__username",)
    ordering = ("-created_at",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


# ---- 账号安全中心（P4）：登录事件 / 设备（只读）----

@admin.register(LoginEvent)
class LoginEventAdmin(admin.ModelAdmin):
    """登录事件（只读）：账号属社团资产，管理端据此处置滥用 / 冻结 / 回收。"""

    list_display = ("created_at", "user", "status", "second_factor", "is_new_device", "city", "ip", "device")
    list_filter = ("status", "method", "second_factor", "is_new_device", "city")
    search_fields = ("user__username", "user__email", "ip", "city", "device__label")
    date_hierarchy = "created_at"
    raw_id_fields = ("user", "device")
    ordering = ("-created_at",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

@admin.register(AccountDevice)
class AccountDeviceAdmin(admin.ModelAdmin):
    """设备记录（只读 + 封禁动作）：字段仍是事实，不允许手改。

    唯一能做的动作是「封禁该设备」：写 ``blocked_at``，同时吊销这台设备的在线
    会话。封禁后该设备的登录请求一律 403（``accounts/views.py`` LoginView），
    登录信号也不会给它建会话（``accounts/utils.record_user_session``）。
    想让犯人换个手法绕过？换 UA 会得到新的 device_token，但账号还在——所以
    封禁是**提高成本**，不是身份认证的替代品。
    """

    list_display = (
        "user", "label", "platform", "last_city", "last_seen",
        "trusted_at", "revoked_at", "blocked_at",
    )
    list_filter = ("platform", "last_city", "blocked_at")
    search_fields = ("user__username", "device_id", "label", "model")
    raw_id_fields = ("user",)
    ordering = ("-last_seen",)
    actions = ("block_devices", "unblock_devices")

    @admin.action(description="封禁该设备（立即下线，禁止再登录）")
    def block_devices(self, request, queryset):
        from .models import UserSession

        now = timezone.now()
        sessions = 0
        for device in queryset:
            device.blocked_at = now
            device.blocked_reason = device.blocked_reason or "管理员封禁"
            device.revoked_at = now
            device.save(update_fields=["blocked_at", "blocked_reason", "revoked_at"])
            sessions += UserSession.objects.filter(
                account_device=device, revoked_at__isnull=True,
            ).update(revoked_at=now, revoked_reason=UserSession.REVOKE_SECURITY)
        self.message_user(request, f"已封禁 {queryset.count()} 台设备，吊销 {sessions} 个在线会话。")

    @admin.action(description="解除封禁")
    def unblock_devices(self, request, queryset):
        updated = queryset.update(blocked_at=None, blocked_reason="")
        self.message_user(request, f"已解除 {updated} 台设备的封禁。")

    def get_readonly_fields(self, request, obj=None):
        # 字段全是事实，不允许手改；但保留「可改」权限位，否则 changelist 不给
        # 勾选、封禁动作根本发不出去（同 DeviceTokenAdmin 的做法）。
        return [f.name for f in self.model._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

@admin.register(DeviceToken)
class DeviceTokenAdmin(admin.ModelAdmin):
    """设备令牌签发台账（ADR-0047）：只读 + 封禁。

    字段全部只读（签发即事实）；唯一可做的动作是封禁。封禁写 ``revoked_at``
    与缓存镜像，消费端（限流 / 风控）读 ``request.device_token_revoked`` 决定
    是否拒绝——不在中间件里直接拦截，避免全站误伤。
    """

    list_display = (
        "token_id", "issued_at", "issued_ip", "over_limit", "risk_flags",
        "last_seen_at", "revoked_at",
    )
    list_filter = ("over_limit", "revoked_at", ("last_seen_at", admin.EmptyFieldListFilter))
    search_fields = ("token_id", "issued_ip")
    date_hierarchy = "issued_at"
    ordering = ("-issued_at", "-id")
    list_per_page = 50
    actions = ("revoke_tokens",)

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.action(description="封禁所选设备令牌")
    def revoke_tokens(self, request, queryset):
        from .device_token import mark_revoked

        rows = list(queryset.filter(revoked_at__isnull=True))
        now = timezone.now()
        for row in rows:
            row.revoked_at = now
            row.save(update_fields=["revoked_at"])
            mark_revoked(row.token_id)
        self.message_user(request, f"已封禁 {len(rows)} 个设备令牌。", messages.SUCCESS)


@admin.register(MemberEquipment)
class MemberEquipmentAdmin(admin.ModelAdmin):
    """社员设备（2026-11-10）：按社员浏览 / 搜索物品名，管理员可改名或删除。

    入口：本列表，或用户详情页下方的「社员设备」内嵌（只读）。
    """

    list_display = ("name", "member", "cohort", "created_at", "updated_at")
    list_filter = ("user__member_identity__cohort",)
    search_fields = ("name", "user__username", "user__member_identity__name")
    ordering = ("-updated_at", "-id")
    list_per_page = 50

    @admin.display(description="社员", ordering="user__username")
    def member(self, obj):
        identity = getattr(obj.user, "member_identity", None)
        label = identity.name if identity else obj.user.username
        return format_html(
            '<a href="{}">{}</a>', reverse("admin:auth_user_change", args=[obj.user_id]), label,
        )

    @admin.display(description="届数", ordering="user__member_identity__cohort")
    def cohort(self, obj):
        identity = getattr(obj.user, "member_identity", None)
        return identity.cohort if identity else "—"


class RiskBanStatusFilter(admin.SimpleListFilter):
    """按「原始 status + expires_at」派生状态筛选（不改写历史 status）。"""

    title = "状态"
    parameter_name = "state"

    def lookups(self, request, model_admin):
        return RiskBan.STATUS_CHOICES

    def queryset(self, request, qs):
        value = self.value()
        if not value:
            return qs
        now = timezone.now()
        if value == RiskBan.STATUS_ACTIVE:
            return qs.filter(status=RiskBan.STATUS_ACTIVE).filter(
                Q(expires_at__isnull=True) | Q(expires_at__gt=now)
            )
        if value == RiskBan.STATUS_EXPIRED:
            return qs.filter(status=RiskBan.STATUS_ACTIVE, expires_at__lte=now)
        return qs.filter(status=value)


@admin.register(RiskBan)
class RiskBanAdmin(admin.ModelAdmin):
    """风控封禁台账（ADR-0053）：只读 + 两个动作（解除 / 候选转正式）。

    为什么不让手改：``expires_at`` 与缓存里的封禁是同一件事的两份表述，手改数据库
    不会改缓存——看起来解封了、实际还在拦。要解封请用「解除所选封禁」动作或
    ``manage.py lift_ban``，两个入口都会清缓存。
    """

    list_display = (
        "created_at", "prefix", "rule", "effective_status_display", "strike",
        "expires_at", "lifted_by",
    )
    list_filter = (RiskBanStatusFilter, "rule")
    search_fields = ("prefix",)
    date_hierarchy = "created_at"
    ordering = ("-created_at", "-id")
    list_per_page = 50
    actions = ("lift_bans", "activate_bans")
    readonly_fields = (
        "prefix", "rule", "effective_status_display", "scope", "strike", "evidence",
        "created_at", "expires_at", "lifted_at", "lifted_by", "score_events_display",
    )
    fields = readonly_fields

    @admin.display(description="状态", ordering="status")
    def effective_status_display(self, obj):
        return obj.get_effective_status_display()

    @admin.display(description="评分记录（最近 30 条）")
    def score_events_display(self, obj):
        from riskboard.models import ScoreEvent

        events = list(
            ScoreEvent.objects.filter(prefix=obj.prefix).order_by("-created_at", "-id")[:30]
        )
        if not events:
            return "暂无评分记录（旧封禁或未开启评分）"
        rows = format_html_join(
            "",
            "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>",
            (
                (
                    timezone.localtime(e.created_at).strftime("%m-%d %H:%M:%S"),
                    e.signal, e.category, f"{e.points:+d}",
                    f"{e.score_after}（{e.band}）",
                )
                for e in events
            ),
        )
        return format_html(
            '<table style="border-collapse:collapse"><thead><tr>'
            "<th>时间</th><th>信号</th><th>类别</th><th>分值</th><th>变动后</th>"
            "</tr></thead><tbody>{}</tbody></table>",
            rows,
        )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

    @admin.action(description="解除所选封禁（立即生效）")
    def lift_bans(self, request, queryset):
        from . import risk

        prefixes = sorted(set(queryset.values_list("prefix", flat=True)))
        total = 0
        for prefix in prefixes:
            total += risk.lift(prefix, actor=request.user)
        self.message_user(request, f"已解除 {total} 条封禁（{len(prefixes)} 个网段）。", messages.SUCCESS)

    @admin.action(description="把候选转为正式封禁")
    def activate_bans(self, request, queryset):
        from . import risk

        rows = list(queryset.filter(status=RiskBan.STATUS_CANDIDATE))
        done = sum(1 for row in rows if risk.activate(row))
        self.message_user(
            request,
            f"已激活 {done} 条；其余 {len(rows) - done} 条不是候选状态。" if rows else "没有候选记录。",
            messages.SUCCESS if done else messages.WARNING,
        )
