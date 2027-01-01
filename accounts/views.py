import json
import logging
import re
from contextlib import ExitStack
from urllib.parse import quote
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import EmailValidator
from django.db import IntegrityError, transaction
from django.http import FileResponse, Http404, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from django.contrib.auth import login, logout as auth_logout, update_session_auth_hash
from django.contrib.auth.signals import user_login_failed
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.db.models import Q
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_encode, urlsafe_base64_decode
from django.core.mail import send_mail
from rest_framework.exceptions import NotFound
from rest_framework.pagination import PageNumberPagination
from rest_framework.request import Request

from common.policy import get_policy
from common.transaction_locks import transaction_key_lock
from common.uploads import extension_of, rename_upload, sniff_image_extension

from . import factors, member_lookup, stepup
from .authcode import AuthCodeError, redeem_authcode
from .deletion import AccountDeletionError, delete_account
from .email_domains import (
    EMAIL_DOMAIN_BLOCKED_MESSAGE,
    EMAIL_DOMAIN_BLOCKED_REASON,
    email_domain,
    is_allowed_email_domain,
)
from .forms import LoginForm, PasswordResetForm, PasswordResetConfirmForm, ProfileForm, ChangePasswordForm
from .queries import deleted_q, expiry_disabled_q, must_change_password_q
from .status import (
    DELETED,
    account_state,
    lifecycle_of,
    needs_password_change,
    set_needs_password_change,
)
from .member_codes import verify_signature
from .member_roster import ClaimError, claim_candidates, claim_identity, normalize_card_no
from .models import (
    AccountIdentity,
    MemberEquipment,
    MemberIdentity,
    PasswordResetRequest,
    Profile,
    IdentityProof,
    UserSession,
    Verification,
    is_verified,
    verification_valid_days,
)
from .password_reset import (
    pending_request_for,
    resolve_account,
)
from .registration_guard import duplicate_message, find_duplicate, normalize_name
from .tokens import email_bind_token, email_verification_token
from .devices import (
    get_or_create_device,
    record_login_event,
    session_device_label,
    session_device_type,
    session_ip,
)
from . import login_challenge as challenges
from .validity_summary import account_validity, ack_notice
from .throttles import (
    AuthCodeRedeemThrottle,
    MemberCheckThrottle,
    MemberClaimIpThrottle,
    MemberClaimThrottle,
    MemberLookupThrottle,
    PasswordResetEmailThrottle,
    PasswordResetRequestThrottle,
    PasswordResetTargetThrottle,
    RegisterThrottle,
    ResendVerificationThrottle,
    StepUpEmailIpThrottle,
    StepUpEmailUserThrottle,
    login_blocked_response,
)
from .turnstile import passes_turnstile, turnstile_error_response
from .utils import (
    MAX_ACTIVE_SESSIONS,
    SESSION_HISTORY_LIMIT,
    record_user_session,
)
from .validity import enforce_account_validity
from .visibility import content_visibility, is_admin_viewer, profile_view_for

logger = logging.getLogger(__name__)

# 登录保护（多端登录后重定义，ADR-0028）：10 分钟窗口内同一账号最多成功登录
# LOGIN_PROTECTION_MAX_LOGINS 次。放开了「第二台设备必须等 10 分钟」的单会话限制
# （三端同时登录是产品要求），仍保留对「账号密码共享 / 反复挤号」的节流。
LOGIN_PROTECTION_SECONDS = 600
LOGIN_PROTECTION_MAX_LOGINS = 5
CONTENT_LIMIT = 15  # 个人中心每个内容 tab 返回的最近条数

_EXPIRED_UNVERIFIED_MESSAGE = "本账户超过 60 日未认证，已被系统停用。请联系社长或服务器管理员处理。"


def _verification_closed_response():
    return JsonResponse(
        {"error": "认证通道已关闭", "reason": "verification_closed"},
        status=403,
    )


IDENTITY_CHOICE_KEYS = {key for key, _label in Profile.IDENTITY_CHOICES}
# 教师部门枚举（2026-11-07）：注册页教师身份的选填下拉，空 = 不选择。
TEACHER_DEPARTMENT_KEYS = {key for key, _label in Profile.TEACHER_DEPARTMENT_CHOICES}

# 人工通道身份证明约束（#38，与自助注册原证明约束一致）
PROOF_MIN_COUNT = 1
PROOF_MAX_COUNT = 3
PROOF_MAX_BYTES = 5 * 1024 * 1024  # 单张 ≤ 5MB
# 头像允许的真实格式（由 Pillow 判定，不看客户端声明的 content_type）
AVATAR_EXTENSIONS = frozenset({".jpg", ".png", ".gif", ".webp"})
# 真实姓名 / 校牌号的自助补录（2026-11-11）：
# - 姓名每个自然年可自助修改一次（注册当年度也算一年）；注册 / 管理员修改不占用
#   这次机会。自然年按学校所在时区算，与 Django TIME_ZONE=UTC 解耦。
# - 校牌号只能从空补录一次，已绑定名册时以名册为准，本人不可改。
REAL_NAME_TZ = ZoneInfo("Asia/Shanghai")
REAL_NAME_MAX_LENGTH = 100
CARD_NO_MAX_LENGTH = 20
# 身份证明 / 密码重置证明：只收真实解码成功的图片（不含 GIF，避免动图绕过）
PROOF_EXTENSIONS = frozenset({".jpg", ".png", ".webp"})
# 证明文件直出时的 Content-Type：只认这几种扩展名，其余一律当二进制附件下载，
# 防止历史遗留的 .html/.svg 之类被浏览器当文档执行（存储型 XSS）。
_PROOF_CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _proof_content_type(name: str) -> str:
    return _PROOF_CONTENT_TYPES.get(extension_of(name), "application/octet-stream")


def _json_body(request):
    try:
        return json.loads(request.body)
    except json.JSONDecodeError:
        return None


def _form_errors(form):
    errors = []
    for field_errors in form.errors.values():
        errors.extend(field_errors)
    for error in form.non_field_errors():
        errors.append(error)
    return errors[0] if len(errors) == 1 else errors


def _send_verification_email(user):
    """发邮箱认证邮件到**已绑定邮箱**（User.email，2026-12-25 解构后）。

    链接 = FRONTEND_URL + #/verify-email?uid=&token=。令牌绑 email 通道 identifier + status
    （见 accounts.tokens）：状态翻转后旧令牌失效。发信失败仅记日志、不抛。
    """
    email = (user.email or "").strip().lower()
    if not email:
        # 注册时先留 email 通道 pending（identifier=待认证地址）——沿用旧路径兜底
        v = user.verifications.filter(channel=Verification.CHANNEL_EMAIL).first()
        email = (v.identifier or "").strip().lower() if v else ""
    if not email:
        return  # 没绑邮箱：没有可发的
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = email_verification_token.make_token(user)
    link = f"{settings.FRONTEND_URL}/#/verify-email?uid={uid}&token={token}"
    try:
        send_mail(
            subject="邮箱认证 - 南汇一中传媒社",
            message=(
                "你好！请点击下方链接完成邮箱认证：\n\n"
                f"{link}\n\n"
                "如果你没有发起过邮箱认证，请忽略此邮件。"
            ),
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", None),
            recipient_list=[email],
            fail_silently=True,
        )
    except Exception:  # noqa: BLE001 — 邮件发送/注册兜底失败记录日志并返回错误
        logger.exception("发送邮箱认证邮件失败: user_pk=%s", user.pk)


@require_POST
def login_view(request):
    body = _json_body(request)
    if body is None:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    form = LoginForm(body)
    if not form.is_valid():
        return JsonResponse({"error": _form_errors(form)}, status=400)

    username = form.get_username()
    # 邮箱不存在时 get_username 为 None；仍用提交的用户名/邮箱作撞库计数键。
    throttle_ident = username or form.cleaned_data.get("username") or form.cleaned_data.get("email") or ""
    blocked = login_blocked_response(request, throttle_ident)
    if blocked is not None:
        return blocked

    # 用 check_password 而非 authenticate：密码正确后再区分「停用 / 未认证」，
    # 错误密码统一回 401，不泄露账号存在性与状态（防枚举）。
    candidate = User.objects.filter(username=username).first() if username else None
    password = form.cleaned_data["password"]
    if candidate is None or not candidate.has_usable_password():
        User().set_password(password)  # 与 Django ModelBackend 一样保留默认哈希成本。
        password_valid = False
    else:
        password_valid = candidate.check_password(password)
    if not password_valid:
        user_login_failed.send(
            sender=User,
            request=request,
            credentials={"username": throttle_ident},
        )
        record_login_event(request, user=candidate, status="failed")
        return JsonResponse({"error": "Invalid credentials"}, status=401)

    # 密码正确 → 确为本人，可安全揭示账号状态（停用 / 放行）。
    # 惰性执行身份有效期（ADR-0041）：过期管理员撤销 / 超期未认证停用。
    action = enforce_account_validity(candidate)
    if action == "unverified_expired":
        return JsonResponse(
            {"error": _EXPIRED_UNVERIFIED_MESSAGE, "reason": "account_expired_unverified"},
            status=403,
        )
    if not candidate.is_active:
        # 已被 cron / 惰性执行停用的「超期未认证」账号（带 expiry_disabled_at 标记）也走专属提示。
        if Profile.objects.filter(user=candidate).filter(expiry_disabled_q()).exists():
            return JsonResponse(
                {"error": _EXPIRED_UNVERIFIED_MESSAGE, "reason": "account_expired_unverified"},
                status=403,
            )
        return JsonResponse(
            {"error": "账号已停用，请联系信息组。", "reason": "account_disabled"},
            status=403,
        )
    # 登录与认证解耦（ADR-0006 决策 6）：未认证账号可登录为访客，仅 is_active 拒停用。
    # 写操作门禁由 IsVerified 单独管（未认证能登、能读，不能写）。

    # 登录保护（ADR-0028）：10 分钟窗口内同一账号最多 5 次成功登录。
    # 单会话时代的「他方 10 分钟内不许登录」已随多端登录取消（三端必须能立刻依次登录），
    # 这里只保留对「账号密码共享 / 反复挤号」的节流；名额顶替交给 record_user_session。
    window_start = timezone.now() - timedelta(seconds=LOGIN_PROTECTION_SECONDS)
    recent_logins = list(
        UserSession.objects.filter(user=candidate, created_at__gte=window_start)
        .order_by("created_at")
        .values_list("created_at", flat=True)
    )
    if len(recent_logins) >= LOGIN_PROTECTION_MAX_LOGINS:
        retry_at = recent_logins[-LOGIN_PROTECTION_MAX_LOGINS] + timedelta(
            seconds=LOGIN_PROTECTION_SECONDS
        )
        retry_after = max(1, int((retry_at - timezone.now()).total_seconds()))
        return JsonResponse(
            {
                "error": "Login protection active",
                "reason": "login_protection",
                "retry_after": retry_after,
            },
            status=409,
        )

    previous_key = request.session.session_key

    device, is_new_device = get_or_create_device(candidate, request)
    # 黑名单设备（管理员封禁）：密码对了也不放行——封禁是「不许再登」，不是「重做验证」。
    if device is not None and device.is_blocked:
        record_login_event(request, user=candidate, device=device, status="blocked", method="password")
        return JsonResponse(
            {"detail": "该设备已被管理员封禁，请更换设备或联系管理员。", "reason": "device_blocked"},
            status=403,
        )
    # 陌生设备（未通过过二次验证）→ 有 2FA 就挑战；没有任何 2FA 则本次豁免放行。
    #
    # 设备号来自 ``DeviceTokenMiddleware``（ADR-0047）：即使客户端没带 Cookie，
    # 中间件也会在请求阶段签发一个，所以「脚本直连」同样是陌生设备，必须挑战。
    # 这条口径来自 2026-10-31 审计 S-1——旧实现把「缺 Cookie」当成「无需挑战」，
    # 等于一个可删除的 Cookie 就能关掉整个二次验证。
    exempt = False
    if settings.LOGIN_CHALLENGE_ENABLED and (device is None or not device.is_trusted):
        methods = challenges.available_factors(candidate)
        if methods:
            challenge_device_id = device.device_id if device is not None else request.device_token
            challenge = challenges.create_challenge(
                candidate, challenge_device_id, bool(form.cleaned_data.get("remember"))
            )
            record_login_event(
                request,
                user=candidate,
                device=device,
                status="challenge",
                method="password",
                second_factor="",
                is_new_device=True,
            )
            response = JsonResponse(challenges.challenge_payload(challenge), status=202)
            # 设备 Cookie 由 DeviceTokenMiddleware 统一签发（ADR-0047）：挑战绑定的
            # device_id 就是本请求的 device_token，验证通过后它成为被信任的那台设备。
            return response
        exempt = True

    login(request, candidate)
    if previous_key and previous_key != request.session.session_key:
        # 同一浏览器重复登录 / 换账号：旧会话行让位，别让一台设备占掉两个名额。
        UserSession.objects.filter(session_key=previous_key, revoked_at__isnull=True).update(
            revoked_at=timezone.now(),
            revoked_reason=UserSession.REVOKE_REPLACED,
            replaced_by_session_key=request.session.session_key,
        )
    # 管理员手动重置过密码 → 本次登录必须先去改密（前端据 must_change_password 跳转；
    # 会话值供 PasswordChangeRequiredMiddleware 免查库判定）。
    must_change = Profile.objects.filter(
        user=candidate,
    ).filter(must_change_password_q()).exists()
    request.session["pwd_change_required"] = must_change
    # 「记住登录」：勾选 → 持久 cookie（settings.REMEMBER_LOGIN_SECONDS = 30 天）；
    # 不勾 → set_expiry(0)，Django 视为浏览器会话 cookie（max-age 不下发，关浏览器失效）。
    request.session.set_expiry(
        settings.REMEMBER_LOGIN_SECONDS if form.cleaned_data.get("remember") else 0
    )
    record_login_event(
        request,
        user=candidate,
        device=device,
        status="success",
        method="password",
        second_factor="exempt" if exempt else "none",
        is_new_device=is_new_device,
        session_key=request.session.session_key or "",
    )
    payload = {
        "user": {"id": candidate.id, "username": candidate.username, "email": candidate.email},
        "must_change_password": must_change,
    }
    if exempt:
        # 本次豁免不等于信任：设备仍陌生，下次登录仍会要求；前端提示尽快绑定。
        payload["must_bind_2fa"] = True
    return JsonResponse(payload)



@ensure_csrf_cookie
def csrf_token_view(request):
    """显式下发 csrftoken cookie。

    供前端 SPA 启动时请求一次。开发态 webpack 直接服务模板、不经 Django 渲染，
    无法靠 {% csrf_token %} 下发 cookie；此端点把 cookie 下发与 HTML 渲染解耦，
    避免全新访客的匿名 POST（登录、找回密码等）被 403。
    """
    return JsonResponse({"detail": "CSRF cookie set"})


@require_POST
@login_required
def logout_view(request):
    """退出当前设备（只下线本机，其余设备保持登录态，ADR-0028）。"""
    session_key = request.session.session_key
    auth_logout(request)
    if session_key:
        UserSession.objects.filter(session_key=session_key).update(
            revoked_at=timezone.now(), revoked_reason=UserSession.REVOKE_LOGOUT,
        )
    return JsonResponse({"message": "Logged out"})


@require_GET
@login_required
def verification_status_view(request):
    """账号认证状态（#36）：总 is_verified + 各通道当前状态，数据驱动面板铺卡。

    每个已定义通道一卡，按 CHANNELS 序。无 Verification 行的通道 status="none"（前端映射
    「未绑定 / 未提交」；后台委任 none 不铺卡）。通道对象键集与前端 VerificationPanel 契约
    （见契约测试）。``is_verified`` 已含有效期判定（ADR-0041），键集契约保持不变。

    单一认证路径：账号已认证（任一通道 approved 且未过期）后，其余通道一律返回派生状态
    ``not_required``（「无需再次认证」），前端据此收掉表单；唯一例外是 **实名认证
    （manual）**——通过邮箱 / 认证码 / 委任认证后仍可继续提交实名材料，状态按真实值返回，
    方便需要实名核验的场景。该状态**不落库**——认证过期后 ``is_verified`` 回落为 False，
    通道自动恢复真实状态、可重新申请，无需数据迁移或补偿任务。
    """
    user = request.user
    rows = {v.channel: v for v in user.verifications.all()}
    now = timezone.now()
    active_channels = {
        v.channel
        for v in rows.values()
        if v.status == Verification.STATUS_APPROVED
        and (v.expires_at is None or v.expires_at > now)
    }
    verified = is_verified(user)
    channels = []
    for channel, _label in Verification.CHANNELS:
        v = rows.get(channel)
        status = v.status if v else "none"
        # 已认证时，除生效中的那条 approved 通道外都收口为「无需再次认证」。
        # 实名认证例外：其他通道认证通过后仍允许继续实名认证。
        if (
            verified
            and active_channels
            and channel not in active_channels
            and channel != Verification.CHANNEL_MANUAL
        ):
            status = Verification.STATUS_NOT_REQUIRED
        channels.append({
            "channel": channel,
            "status": status,
            "identifier": v.identifier if v else "",
            "verified_at": v.verified_at.isoformat() if v and v.verified_at else None,
        })
    return JsonResponse({"is_verified": verified, "channels": channels})


@require_GET
def validity_summary_view(request):
    """账号有效期快照（ADR-0041）：状态 / 到期时间 / 剩余天数 / 一次性提示键。

    只读、无副作用；前端在注册后、认证通过后与每次进入站点时各取一次，据
    ``notice_pending`` 决定是否弹「有效期说明」。

    匿名访问返回 **401 JSON**（而不是 ``@login_required`` 的 302）：本端点只被 XHR
    调用，跳转到 ``/login/`` 会让匿名访客多下载一份 SPA HTML；前端把 401 当「未登录」静默。
    """
    if not request.user.is_authenticated:
        return JsonResponse({"error": "未登录。"}, status=401)
    return JsonResponse(account_validity(request.user))


@require_POST
@login_required
def validity_ack_view(request):
    """标记有效期提示已读：body ``{"key": "..."}``。

    键必须是**当前**快照键（状态或到期时间已变则拒绝），防止客户端拿旧键把新提示
    一并吞掉。返回 ``{"acknowledged": bool}``。
    """
    body = _json_body(request)
    if body is None:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    key = (body.get("key") or "").strip()
    if not key:
        return JsonResponse({"error": "缺少 key。"}, status=400)
    return JsonResponse({"acknowledged": ack_notice(request.user, key)})


def _send_bind_email(user, email: str) -> None:
    """安全中心：给待绑定邮箱发确认链接（uid / token / email / action=bind）。"""
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = email_bind_token.make_token(user, email)
    link = (
        f"{settings.FRONTEND_URL}/#/verify-email?uid={uid}&token={token}"
        f"&email={quote(email)}&action=bind"
    )
    try:
        send_mail(
            subject="绑定邮箱 - 南汇一中传媒社",
            message=(
                "你好！请点击下方链接确认绑定此邮箱：\n\n"
                f"{link}\n\n"
                "如果不是你本人发起，请忽略此邮件。"
            ),
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", None),
            recipient_list=[email],
            fail_silently=True,
        )
    except Exception:  # noqa: BLE001 — 邮件发送/注册兜底失败记录日志并返回错误
        logger.exception("发送邮箱绑定确认邮件失败: user_pk=%s", user.pk)


@require_POST
@login_required
def verification_email_bind_view(request):
    """安全中心：绑定 / 改绑邮箱 —— 给新地址发确认链接（点链接才写 User.email）。

    2026-12-25 解构：绑定 / 修改邮箱归安全中心；认证通道另走「用已绑定邮箱认证」。
    校验：格式、后缀白名单（ADR-0023）、唯一性；换绑（已有邮箱或曾认证过）需 stepup change_email。
    不动 Verification；换绑成功后原 email 通道 approved 作废回 pending（见 confirm）。
    """
    if not ResendVerificationThrottle().allow_request(request, None):
        return JsonResponse({"error": "请求过于频繁，请稍后再试。"}, status=429)

    body = _json_body(request)
    if body is None:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    email = (body.get("email") or "").strip().lower()
    if not email:
        return JsonResponse({"error": "请输入邮箱。"}, status=400)
    try:
        EmailValidator()(email)
    except ValidationError:
        return JsonResponse({"error": "邮箱格式不正确"}, status=400)

    user = request.user
    current = (user.email or "").strip().lower()
    existing = user.verifications.filter(channel=Verification.CHANNEL_EMAIL).first()
    has_channel = existing is not None
    same_address = email == current or (
        existing is not None and email == (existing.identifier or "").strip().lower()
    )
    if not same_address and (bool(current) or has_channel) and not stepup.grant_from_request(request, "change_email"):
        return stepup.stepup_required_response("change_email")
    if not same_address and not is_allowed_email_domain(email):
        return _email_domain_blocked_response(email)
    if _email_taken(email, exclude_user=user):
        return JsonResponse({"error": "该邮箱已被占用"}, status=400)

    _send_bind_email(user, email)
    return JsonResponse({"message": "确认邮件已发送到新邮箱，请查收。"})


def verify_email_bind_confirm_view(request):
    """安全中心绑定确认：点邮件链接（uid/token/email）→ 写 User.email。

    换绑（地址变了）时：原 email 通道 approved 作废 → 回 pending，须用新邮箱重新认证。
    """
    uid = request.GET.get("uid", "")
    token = request.GET.get("token", "")
    email = (request.GET.get("email") or "").strip().lower()
    user = _user_from_uid(uid)
    if user is None or not token or not email or not email_bind_token.check_token(user, token, email):
        return JsonResponse({"error": "链接无效或已过期。", "reason": "invalid"}, status=400)
    if _email_taken(email, exclude_user=user):
        return JsonResponse({"error": "该邮箱已被占用"}, status=400)

    changed = (user.email or "").strip().lower() != email
    if changed:
        user.email = email
        user.save(update_fields=["email"])
        v = user.verifications.filter(channel=Verification.CHANNEL_EMAIL).first()
        if v is not None:
            v.identifier = email
            if v.status == Verification.STATUS_APPROVED:
                v.status = Verification.STATUS_PENDING
                v.verified_at = None
                v.verified_by = None
                v.expires_at = None
            v.save(update_fields=["identifier", "status", "verified_at", "verified_by", "expires_at"])
    return JsonResponse({"message": "邮箱绑定成功。"})


@require_POST
@login_required
def verification_email_send_view(request):
    """认证通道 - 邮箱认证：给已绑定邮箱（User.email）发确认信。

    解构后认证只认安全中心绑定的 User.email；没绑邮箱 → 400。
    """
    if not get_policy().verification_enabled:
        return _verification_closed_response()
    if not ResendVerificationThrottle().allow_request(request, None):
        return JsonResponse({"error": "请求过于频繁，请稍后再试。"}, status=429)
    user = request.user
    email = (user.email or "").strip().lower()
    if not email:
        return JsonResponse({"error": "请先在安全中心绑定邮箱。"}, status=400)
    v = user.verifications.filter(channel=Verification.CHANNEL_EMAIL).first()
    if v is not None and v.status == Verification.STATUS_APPROVED and (
        v.expires_at is None or v.expires_at > timezone.now()
    ):
        return JsonResponse({"message": "该邮箱已认证。"})
    if v is None:
        Verification.objects.create(
            user=user, channel=Verification.CHANNEL_EMAIL,
            status=Verification.STATUS_PENDING, identifier=email,
        )
    else:
        v.status = Verification.STATUS_PENDING
        v.identifier = email
        v.verified_at = None
        v.verified_by = None
        v.expires_at = None
        v.save(update_fields=["status", "identifier", "verified_at", "verified_by", "expires_at"])
    _send_verification_email(user)
    return JsonResponse({"message": "认证邮件已发送，请查收。"})


@require_POST
@login_required
def verification_manual_submit_view(request):
    """实名认证通道（manual）：提交身份证明（#38 / ADR-0006；2026-12-18 改名）。

    multipart：real_name + identity（在校生 / 外校生 / 毕业生 / 家长 / 教师）+ card_no
    （校牌号：在校生 / 毕业生必填，其余身份不读）+ proof_files[]（1~3 张 jpg/png/webp，
    单张 ≤5MB）。把 manual 通道置 pending + IdentityProof 累加（永久留底，审核通过后亦不删）。
    仅当 manual 当前 none / rejected / 已过期 可提交（pending 审核中、已通过且未过期 不可重复）。
    real_name / identity / pending_card_no 写入 AccountIdentity（人工审核需知真实身份）。
    通过后实名资料锁定（见 ``_realname_locked``）：重新提交时不可改姓名 / 身份 / 校牌号。
    """
    if not get_policy().verification_enabled:
        return _verification_closed_response()
    real_name = (request.POST.get("real_name") or "").strip()
    identity = (request.POST.get("identity") or "").strip()
    card_no = (request.POST.get("card_no") or "").strip()
    proof_files = request.FILES.getlist("proof_files")

    errors = []
    if not real_name:
        errors.append("请填写真实姓名")
    if identity not in IDENTITY_CHOICE_KEYS:
        errors.append("请选择有效身份")
    # 校牌号（2026-12-18）：在校生 / 毕业生必填（与注册选填不同——实名认证要一次收齐）；
    # 其余身份不登记，忽略传入值。
    if identity in Profile.CARD_NO_IDENTITIES:
        if not card_no:
            errors.append("请填写校牌号")
        elif len(card_no) > CARD_NO_MAX_LENGTH:
            errors.append(f"校牌号不能超过 {CARD_NO_MAX_LENGTH} 个字符")
    else:
        card_no = ""
    if len(proof_files) < PROOF_MIN_COUNT:
        errors.append(f"请至少上传 {PROOF_MIN_COUNT} 张身份证明照片")
    elif len(proof_files) > PROOF_MAX_COUNT:
        errors.append(f"身份证明最多 {PROOF_MAX_COUNT} 张")
    for f in proof_files:
        if f.size > PROOF_MAX_BYTES:
            errors.append(f"证明材料「{f.name}」超过 5MB 上限")
            continue
        # 只认真实解码成功的图片；落盘扩展名由服务端按识别结果改写。
        try:
            rename_upload(f, sniff_image_extension(f, allowed=PROOF_EXTENSIONS))
        except ValidationError:
            errors.append(f"证明材料「{f.name}」格式不支持（仅 JPG / PNG / WebP）")
    if errors:
        return JsonResponse({"error": errors[0] if len(errors) == 1 else errors}, status=400)

    user = request.user
    existing = user.verifications.filter(channel=Verification.CHANNEL_MANUAL).first()
    # 审核中 → 不可重复提交；已通过且未过期 → 无需重交；驳回 / 已过期 → 允许重交（重新认证）
    if existing is not None and existing.status == Verification.STATUS_PENDING:
        return JsonResponse({"error": "当前审核中，请勿重复提交"}, status=400)
    if (
        existing is not None
        and existing.status == Verification.STATUS_APPROVED
        and (existing.expires_at is None or existing.expires_at > timezone.now())
    ):
        return JsonResponse({"error": "当前已通过认证，无需重复提交"}, status=400)

    # 已通过实名认证（含已过期、重新认证）：实名资料锁定，重新提交不得改姓名 / 身份 / 校牌号。
    if existing is not None and existing.status == Verification.STATUS_APPROVED:
        prev_identity = AccountIdentity.objects.filter(user=user).first()
        member_row = MemberIdentity.objects.filter(user=user).first()
        prev_card = (
            (member_row.card_no if member_row is not None
             else getattr(prev_identity, "pending_card_no", ""))
            or ""
        ).strip()
        if prev_identity is not None and (
            (prev_identity.real_name or "").strip() != real_name
            or (prev_identity.identity or "").strip() != identity
            or prev_card != card_no
        ):
            return JsonResponse(
                {"error": "已通过实名认证，实名资料不可修改；如需更正请联系管理员"},
                status=400,
            )

    with transaction.atomic():
        # none → 建 pending；rejected（重交）/ 已过期（重新认证）→ 回 pending + 清旧审核痕迹
        Verification.objects.update_or_create(
            user=user, channel=Verification.CHANNEL_MANUAL,
            defaults={
                "status": Verification.STATUS_PENDING,
                "verified_at": None,
                "verified_by": None,
                "moderated_at": None,
                "expires_at": None,
            },
        )
        for f in proof_files:
            IdentityProof.objects.create(user=user, file=f)
        _get_or_create_profile(user)  # 确保 Profile 与新表行存在
        updates = {"real_name": real_name or "", "identity": identity or ""}
        # 校牌号写入暂存（待名册匹配）；已绑定名册的以名册为准，不动暂存。
        if not MemberIdentity.objects.filter(user=user).exists():
            updates["pending_card_no"] = card_no
        AccountIdentity.objects.filter(user=user).update(**updates)

    from messaging.services import notify_perm  # 局部导入：避免潜在循环依赖

    notify_perm(
        "review",
        "identity_submitted",
        "accounts.can_review_identity",
        actor=user,
        payload={
            "type": "identity",
            "id": user.pk,
            "username": user.username,
            "url": "/reviews",
        },
    )
    return JsonResponse({"message": "身份证明已提交，等待管理员审核。"})


@require_POST
@login_required
def verification_authcode_redeem_view(request):
    """认证码通道：兑换认证码（ADR-0020）。

    码由持 accounts.add_authcode 的用户在 Django 后台生成、线下分发；成员在此兑换，
    即时通过（无 pending、无人工环节）。无效 / 过期 / 用尽 / 吊销计入按账号节流
    （只计失败）；成功不占额度。ADR-0041：已通过且未过期的账号不可再兑换；认证过期
    后允许重新兑换（重新认证）。
    """
    if not get_policy().verification_enabled:
        return _verification_closed_response()

    throttle = AuthCodeRedeemThrottle()
    if throttle.is_blocked(request):
        return JsonResponse({"error": "请求过于频繁，请稍后再试。"}, status=429)

    body = _json_body(request)
    if body is None:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    code = (body.get("code") or "").strip()
    if not code:
        return JsonResponse({"error": "请输入认证码。"}, status=400)

    if is_verified(request.user):
        return JsonResponse({"error": "账号已完成认证，无需使用认证码。"}, status=400)

    try:
        redeem_authcode(request.user, code)
    except AuthCodeError as exc:
        throttle.allow_request(request, None)  # 只计失败：成功不占额度
        return JsonResponse(exc.payload(message_key="error"), status=400)

    return JsonResponse({"message": "认证码认证通过，账号已完成认证。"})


def _member_identity_payload(row: MemberIdentity) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "cohort": row.cohort,
        "code": row.code,
        "card_no": row.card_no,
        "status": row.status,
        "bound_at": row.bound_at.isoformat() if row.bound_at else None,
    }


@require_GET
@login_required
def member_identity_view(request):
    """社员身份（ADR-0025）：本人绑定状态 + 可认领候选。

    候选 = 「未绑定」且姓名与本人真实姓名（归一后）一致的名册行；
    认领开关关闭 / 已绑定时不返回候选。
    """
    policy = get_policy()
    bound = MemberIdentity.objects.filter(user=request.user).first()
    candidates = []
    if policy.member_claim_enabled and bound is None:
        candidates = claim_candidates(request.user)
    return JsonResponse({
        "enabled": policy.member_claim_enabled,
        "bound": _member_identity_payload(bound) if bound is not None else None,
        "candidates": [
            {"id": row.id, "name": row.name, "cohort": row.cohort}
            for row in candidates
        ],
    })


@require_POST
@login_required
def member_claim_view(request):
    """自助认领（ADR-0025）：选一条未绑定身份 + 手机号后四位校验即绑定。

    失败（手机号不对 / 已绑定等）按账号与 IP 双通道节流（只计失败）；
    服务端强制「账号真实姓名 == 名册行姓名」，不信任前端候选列表。
    """
    if not get_policy().member_claim_enabled:
        return JsonResponse({"error": "自助认领已关闭。", "reason": "claim_closed"}, status=403)

    user_throttle = MemberClaimThrottle()
    ip_throttle = MemberClaimIpThrottle()
    if user_throttle.is_blocked(request) or ip_throttle.is_blocked(request):
        return JsonResponse({"error": "请求过于频繁，请稍后再试。"}, status=429)

    body = _json_body(request)
    if body is None:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    phone_last4 = (body.get("phone_last4") or "").strip()
    try:
        identity_id = int(body.get("identity_id"))
    except (TypeError, ValueError):
        return JsonResponse({"error": "请选择身份并输入手机号后四位。"}, status=400)
    if not phone_last4:
        return JsonResponse({"error": "请选择身份并输入手机号后四位。"}, status=400)

    try:
        row = claim_identity(request.user, identity_id, phone_last4)
    except ClaimError as exc:
        user_throttle.allow_request(request, None)  # 只计失败：成功不占额度
        ip_throttle.allow_request(request, None)
        return JsonResponse(exc.payload(message_key="error"), status=400)

    return JsonResponse({
        "message": "认领成功。",
        "member": _member_identity_payload(row),
    })


@require_GET
def member_check_view(request):
    """扫码校验（公开，ADR-0025）：``?c=<识别码>&s=<签名>``。

    签名不符 / 码不存在一律 404（语义不可区分，防枚举）；命中返回最小公开字段：
    姓名、届数、组别、状态、头像（可选）。电话 / 学号 / 邮箱绝不出现。
    """
    throttle = MemberCheckThrottle()
    if not throttle.allow_request(request, None):
        return JsonResponse({"error": "请求过于频繁，请稍后再试。"}, status=429)

    code = (request.GET.get("c") or "").strip()
    sig = (request.GET.get("s") or "").strip()
    not_found = JsonResponse({"found": False}, status=404)
    if not verify_signature(code, sig):
        return not_found

    row = MemberIdentity.objects.filter(code=code).first()
    if row is None:
        return not_found

    return JsonResponse({"found": True, **member_lookup.public_member_payload(row)})


@require_http_methods(["GET", "POST"])
def member_lookup_view(request):
    """社员查询（公开）：按真实姓名 / 社员编号查，结果与扫码校验页同源同形。

    - ``GET``：只读当前额度（不计数），前端用它显示「今日还可查 N 次」。
    - ``POST`` ``{"q": "..."}``：查一次并**先扣额度**（未命中同样计数，防枚举遍历）。

    额度按查询者身份分档（未登录 3 / 未认证 10 / 已认证非社员 20 / 社员·教师·管理员不限），
    见 :mod:`accounts.member_lookup`。超限返回 429 + 额度快照，前端据此提示。
    """
    if request.method == "GET":
        return JsonResponse({"quota": member_lookup.quota_snapshot(request)})

    body = _json_body(request)
    if body is None:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    query = str(body.get("q") or "").strip()
    if not query:
        return JsonResponse({"error": "请输入真实姓名或社员编号。"}, status=400)

    # 12 位条码载荷：签名即证明，不消耗 24 小时额度（现场连扫几十张工牌），
    # 防枚举改由 IP 频控兜底——签名空间 10^6，配上 300 次/时 已无可行遍历路径。
    if member_lookup.is_signed_payload(query):
        throttle = MemberLookupThrottle()
        if not throttle.allow_request(request, None):
            return JsonResponse({"error": "请求过于频繁，请稍后再试。"}, status=429)
        rows = member_lookup.resolve_signed_payload(query)
        return JsonResponse({
            "found": bool(rows),
            "results": [member_lookup.public_member_payload(row) for row in rows],
            "quota": member_lookup.quota_snapshot(request),
        })

    allowed, quota = member_lookup.consume(request)
    if not allowed:
        return JsonResponse(
            {
                "error": (
                    f"查询次数已达上限（每 {member_lookup.WINDOW_HOURS} 小时最多 "
                    f"{quota['limit']} 次），请稍后再试。"
                ),
                "quota": quota,
                "retry_after": member_lookup.retry_after(quota),
            },
            status=429,
        )

    rows = member_lookup.search_members(query)
    code_visible = is_verified(request.user)
    return JsonResponse({
        "found": bool(rows),
        "results": [
            member_lookup.public_member_payload(row, code_visible=code_visible) for row in rows
        ],
        "quota": quota,
    })


# ---- 我的设备（2026-11-10）----
# 社员登记「能带到社团活动用的物品」；只存物品名（用户明确要求最小字段）。
# 与 AccountDevice（登录设备）无关。权限：已绑定社员身份即可（不看名册状态），
# 只允许本人读写，管理员在 Django 后台浏览。

MEMBER_EQUIPMENT_LIMIT = 30
MEMBER_EQUIPMENT_NAME_MAX = 100


def _is_member(user) -> bool:
    return MemberIdentity.objects.filter(user=user).exists()


def _equipment_payload(row: MemberEquipment) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def _equipment_name(body) -> str | None:
    """取并校验物品名：去首尾空白，1–100 字；不合法返回 None。"""
    if not isinstance(body, dict):
        return None
    name = str(body.get("name") or "").strip()
    if not name or len(name) > MEMBER_EQUIPMENT_NAME_MAX:
        return None
    return name


@require_http_methods(["GET", "POST"])
@login_required
def member_equipment_view(request):
    """我的设备列表 / 新增。非社员一律 403（前端也不显示入口）。"""
    if not _is_member(request.user):
        return JsonResponse(
            {"error": "仅社员可以登记设备。", "reason": "members_only"}, status=403,
        )

    if request.method == "GET":
        rows = MemberEquipment.objects.filter(user=request.user)
        return JsonResponse({
            "limit": MEMBER_EQUIPMENT_LIMIT,
            "items": [_equipment_payload(row) for row in rows],
        })

    body = _json_body(request)
    name = _equipment_name(body)
    if name is None:
        return JsonResponse(
            {"error": f"请填写物品名（1–{MEMBER_EQUIPMENT_NAME_MAX} 字）。"}, status=400,
        )
    if MemberEquipment.objects.filter(user=request.user).count() >= MEMBER_EQUIPMENT_LIMIT:
        return JsonResponse(
            {"error": f"最多登记 {MEMBER_EQUIPMENT_LIMIT} 项设备，请先删掉不再提供的。"},
            status=400,
        )
    row = MemberEquipment.objects.create(user=request.user, name=name)
    return JsonResponse({"item": _equipment_payload(row)}, status=201)


@require_http_methods(["PATCH", "DELETE"])
@login_required
def member_equipment_detail_view(request, pk):
    """改名 / 删除自己的一条设备。别人的条目按不存在处理（404）。"""
    if not _is_member(request.user):
        return JsonResponse(
            {"error": "仅社员可以登记设备。", "reason": "members_only"}, status=403,
        )
    row = MemberEquipment.objects.filter(pk=pk, user=request.user).first()
    if row is None:
        return JsonResponse({"error": "设备不存在。"}, status=404)

    if request.method == "DELETE":
        row.delete()
        return JsonResponse({"ok": True})

    body = _json_body(request)
    name = _equipment_name(body)
    if name is None:
        return JsonResponse(
            {"error": f"请填写物品名（1–{MEMBER_EQUIPMENT_NAME_MAX} 字）。"}, status=400,
        )
    row.name = name
    row.save(update_fields=["name", "updated_at"])
    return JsonResponse({"item": _equipment_payload(row)})


# ---- 安全验证（Step-up，ADR-0026）----


def _mask_email(address: str) -> str:
    """邮箱打码：本地部分保留前 2 位（user@x.com → us***@x.com）。"""
    local, _, domain = (address or "").partition("@")
    if not domain:
        return "***"
    return f"{local[:2]}***@{domain}"


@require_GET
@login_required
def stepup_status_view(request):
    """验证方式总览：可用因子（按 scope 过滤）+ 邮箱地址/冷却。

    ``scope`` 由前端带上（例 ?scope=manage_totp），用于过滤「该操作不允许使用」的因子；
    新增验证方式只需在 accounts/factors.py 注册，这里自动随之变化。
    """
    user = request.user
    scope = (request.GET.get("scope") or "").strip()
    questions = user.security_questions.all()
    return JsonResponse({
        "scopes": stepup.SCOPES,
        "factors": [
            {
                "key": factor.key,
                "label": factor.label,
                "hint": factor.hint,
                "sends_code": factor.sends_code,
            }
            for factor in factors.for_user(user, scope)
        ],
        "email": {
            "available": stepup.email_available(user),
            "address": _mask_email(user.email) if stepup.email_available(user) else "",
            "cooldown_remaining": stepup.email_cooldown_remaining(user),
        },
        "questions": {
            "configured": questions.exists(),
            "count": questions.count(),
        },
        "grant_ttl": stepup.GRANT_TTL_SECONDS,
    })


@require_POST
@login_required
def stepup_email_send_view(request):
    """发送安全验证码：60 秒冷却 + 账号 / IP 双通道小时上限（策略）。"""
    user = request.user
    if not stepup.email_available(user):
        return JsonResponse(
            {"error": "当前账号没有已认证邮箱，无法使用邮箱验证码。", "reason": "email_unavailable"},
            status=400,
        )
    remaining = stepup.email_cooldown_remaining(user)
    if remaining > 0:
        return JsonResponse(
            {"error": f"发送太频繁，请 {remaining} 秒后再试。", "reason": "cooldown", "retry_after": remaining},
            status=429,
        )
    if not StepUpEmailUserThrottle().allow_request(request, None) or not StepUpEmailIpThrottle().allow_request(request, None):
        return JsonResponse({"error": "请求过于频繁，请稍后再试。"}, status=429)
    try:
        stepup.send_email_code(user)
    except stepup.StepUpError as exc:
        return JsonResponse(exc.payload(message_key="error"), status=400)
    except Exception:  # noqa: BLE001 — 邮件发送/注册兜底失败记录日志并返回错误
        logger.exception("发送安全验证码失败：user_pk=%s", user.pk)
        return JsonResponse({"error": "邮件发送失败，请稍后重试。"}, status=500)
    return JsonResponse({"message": "验证码已发送，请查收邮件。"})


@require_POST
@login_required
def stepup_verify_view(request):
    """验证：{method, scope, code / question_id+answer} → 签发 grant（TTL 10 分钟、同 scope 复用）。"""
    body = _json_body(request)
    if body is None:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    scope = (body.get("scope") or "").strip()
    method = (body.get("method") or "").strip()
    if scope not in stepup.SCOPES:
        return JsonResponse({"error": "未知的验证作用域。"}, status=400)

    factor = factors.get(method)
    if factor is None:
        return JsonResponse({"error": "未知的验证方式。"}, status=400)
    if scope in factor.excluded_scopes:
        return JsonResponse(
            {"error": f"「{factor.label}」不能用于当前操作，请换一种方式。"}, status=400
        )

    user = request.user
    if not factor.available(user):
        return JsonResponse({"error": f"「{factor.label}」当前不可用。"}, status=400)
    try:
        factor.verify(user, body)
    except (stepup.StepUpError, factors.FactorError) as exc:
        stepup.record_event(user, scope, factor.key, "fail", request)
        return JsonResponse(exc.payload(message_key="error"), status=400)

    stepup.record_event(user, scope, factor.key, "ok", request)
    return JsonResponse({
        "message": "验证通过。",
        "grant": stepup.issue_grant(user, scope),
        "expires_in": stepup.GRANT_TTL_SECONDS,
    })


@login_required
def stepup_questions_view(request):
    """GET：题库 + 本人已设（只出题干）；POST：设置 / 更换 / 清除（首设＝密码确认，之后＝grant）。"""
    user = request.user
    if request.method == "GET":
        return JsonResponse({
            "bank": stepup.question_bank(),
            "mine": [
                {"id": q.id, "key": q.question_key, "text": q.question_text}
                for q in user.security_questions.all()
            ],
        })
    if request.method != "POST":
        return JsonResponse({"error": "Method Not Allowed"}, status=405)

    body = _json_body(request)
    if body is None:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    items = body.get("items")
    if not isinstance(items, list):
        return JsonResponse({"error": "items 须为数组。"}, status=400)

    if not user.security_questions.exists():
        # 首次设置＝重输登录密码（防「偷到会话但没有密码」的人自设验证方式再改密码）
        password = body.get("password") or ""
        if not password or not user.check_password(password):
            return JsonResponse(
                {"error": "请输入当前登录密码以确认身份。", "reason": "password_required"},
                status=400,
            )
    elif not stepup.grant_from_request(request, "manage_questions"):
        return stepup.stepup_required_response("manage_questions")

    try:
        stepup.set_security_questions(user, items)
    except stepup.StepUpError as exc:
        return JsonResponse(exc.payload(message_key="error"), status=400)
    return JsonResponse({"message": "安全问题已更新。", "count": user.security_questions.count()})


@require_GET
@login_required
def stepup_events_view(request):
    """本人最近的安全验证记录（轻量审计，倒序 20 条）。"""
    rows = request.user.stepup_events.all()[:20]
    return JsonResponse({"results": [
        {
            "scope": row.scope,
            "scope_label": stepup.SCOPES.get(row.scope, row.scope),
            "method": row.method,
            "result": row.result,
            "ip": row.ip,
            "created_at": row.created_at.isoformat(),
        }
        for row in rows
    ]})


@login_required
def me_view(request):
    profile = _get_or_create_profile(request.user)
    return JsonResponse(_profile_response(request.user, profile))


@require_GET
@login_required
def sessions_view(request):
    """登录设备（多端登录，ADR-0028）：本人最近的登录记录 + 名额占用。

    ``revoked_at IS NULL`` 为在线设备（最多 ``max_active`` 台），其余是历史记录
    （``revoked_reason`` 说明是被顶替、手动下线还是主动退出）。``is_this_device``
    由服务端比对当前请求的 session key 得出，前端据此标「本机」。
    数据按用户裁剪到 ``SESSION_HISTORY_LIMIT`` 条，分页沿用同一上限做单页，
    返回完整信封（count/next/previous/results）供前端统一消费。
    """
    qs = UserSession.objects.filter(user=request.user).select_related("account_device").order_by("-created_at", "-id")
    paginator = PageNumberPagination()
    paginator.page_size = SESSION_HISTORY_LIMIT
    page = paginator.paginate_queryset(qs, Request(request))  # 单页（存储层已裁剪）
    current_key = request.session.session_key
    return JsonResponse({
        "count": paginator.page.paginator.count,
        "next": paginator.get_next_link(),
        "previous": paginator.get_previous_link(),
        "max_active": MAX_ACTIVE_SESSIONS,
        "active_count": _active_sessions(request.user).count(),
        "results": [
            {
                "id": r.id, # type: ignore
                "device_name": session_device_label(r),
                "device_type": session_device_type(r),
                "client_kind": r.client_kind,
                "ip_address": session_ip(r),
                "created_at": r.created_at.isoformat(),
                "last_seen_at": r.last_seen_at.isoformat() if r.last_seen_at else None,
                "is_active": r.is_active,
                "is_this_device": bool(current_key) and r.session_key == current_key,
                "revoked_at": r.revoked_at.isoformat() if r.revoked_at else None,
                "revoked_reason": r.revoked_reason,
            }
            for r in page
        ],
    })


def _active_sessions(user):
    return UserSession.objects.filter(user=user, revoked_at__isnull=True)


@require_POST
@login_required
def session_revoke_view(request, session_id):
    """在个人中心下线一台设备（只限本人的记录）。

    需要 ``manage_devices`` 安全验证（审计 M-6）：会话被盗时，攻击者不能仅凭
    session cookie 把受害者的其他设备踢下线。

    只写 ``revoked_at``、不删 Django Session：被下线设备的下一次请求会拿到
    401 ``session_superseded`` + ``revoked_reason=manual``，前端弹「该设备已被下线」。
    下线本机等价于退出登录。
    """
    if not stepup.grant_from_request(request, "manage_devices"):
        return stepup.stepup_required_response("manage_devices")

    row = UserSession.objects.filter(id=session_id, user=request.user).first()
    if row is None:
        return JsonResponse({"error": "登录记录不存在"}, status=404)
    changed = False
    if row.revoked_at is None:
        row.revoked_at = timezone.now()
        row.revoked_reason = UserSession.REVOKE_MANUAL
        row.save(update_fields=["revoked_at", "revoked_reason"])
        changed = True
    is_this_device = bool(request.session.session_key) and (
        row.session_key == request.session.session_key
    )
    if changed and is_this_device:
        auth_logout(request)
    return JsonResponse({
        "revoked": changed,
        "was_current": is_this_device,
        "active_count": _active_sessions(request.user).count(),
        "max_active": MAX_ACTIVE_SESSIONS,
    })


@require_POST
@login_required
def sessions_revoke_others_view(request):
    """下线其他所有设备（保留本机）。需要 ``manage_devices`` 安全验证。"""
    if not stepup.grant_from_request(request, "manage_devices"):
        return stepup.stepup_required_response("manage_devices")
    updated = (
        _active_sessions(request.user)
        .exclude(session_key=request.session.session_key)
        .update(revoked_at=timezone.now(), revoked_reason=UserSession.REVOKE_MANUAL)
    )
    return JsonResponse({
        "revoked": updated,
        "active_count": _active_sessions(request.user).count(),
        "max_active": MAX_ACTIVE_SESSIONS,
    })


@require_POST
def password_reset_view(request):
    body = _json_body(request)
    if body is None:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    # 每 IP / 每邮箱双维度限流（审计 M-3）：同步 SMTP 不能被匿名刷成邮件轰炸。
    if not PasswordResetEmailThrottle().allow_request(request, None):
        return JsonResponse(
            {"error": "请求过于频繁，请稍后再试。", "reason": "password_reset_throttled"},
            status=429,
        )
    request._password_reset_email = (body.get("email") or "").strip().lower()
    if not PasswordResetTargetThrottle().allow_request(request, None):
        return JsonResponse(
            {"error": "该邮箱请求过于频繁，请稍后再试。", "reason": "password_reset_throttled"},
            status=429,
        )

    form = PasswordResetForm(body)
    if not form.is_valid():
        return JsonResponse({"error": _form_errors(form)}, status=400)

    if not passes_turnstile(request, body.get("turnstile_token") or ""):
        return turnstile_error_response()

    email = form.cleaned_data["email"]
    for user in User.objects.filter(email=email):
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)
        send_mail(
            subject="Password Reset",
            message=f"{settings.FRONTEND_URL}/#/reset-password?uid={uid}&token={token}",
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", None),
            recipient_list=[email],
            fail_silently=True,
        )

    return JsonResponse({"message": "If an account with that email exists, a reset link has been sent."})


@require_POST
def password_reset_confirm_view(request):
    body = _json_body(request)
    if body is None:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    form = PasswordResetConfirmForm(body)
    if not form.is_valid():
        return JsonResponse({"error": _form_errors(form)}, status=400)

    try:
        user_id = force_str(urlsafe_base64_decode(form.cleaned_data["uid"]))
        user = User.objects.get(pk=user_id)
    except (User.DoesNotExist, ValueError, TypeError):
        return JsonResponse({"error": "Invalid reset link"}, status=400)

    if not default_token_generator.check_token(user, form.cleaned_data["token"]):
        return JsonResponse({"error": "Invalid or expired token"}, status=400)

    user.set_password(form.cleaned_data["new_password"])
    user.save()
    return JsonResponse({"message": "Password has been reset successfully."})


#: 审计 #276：忘记密码申请的**统一回执**。账号不存在 / 已注销 / 已停用 /
#: 已有待处理申请 / 正常受理，五种情况的响应体逐字相同——存在性不能靠
#: 状态码或文案差异推断出来。
_RESET_REQUEST_ACK = (
    "若账号存在，申请已提交。管理员核对身份证明后会重置密码，请留意站内通知。"
)


@require_POST
def password_reset_request_view(request):
    """忘记密码 → 向管理员申请手动重置（匿名，multipart）。

    字段：``account``（用户名 / 邮箱 / 唯一真实姓名）、``contact``（可选）、
    ``note``（可选）、``proof``（身份证明 1 张，≤5MB，JPG/PNG/WebP）、
    ``turnstile_token``（启用时必填）。

    证明落私有存储；管理员在审核台核对后批准（见 accounts.password_reset）。
    """
    if not PasswordResetRequestThrottle().allow_request(request, None):
        return JsonResponse(
            {"error": "提交过于频繁，请稍后再试。", "reason": "request_throttled"},
            status=429,
        )

    if not passes_turnstile(request, request.POST.get("turnstile_token") or ""):
        return turnstile_error_response()

    identifier = (request.POST.get("account") or "").strip()
    contact = (request.POST.get("contact") or "").strip()[:254]
    note = (request.POST.get("note") or "").strip()[:2000]
    proof = request.FILES.get("proof")

    errors = []
    if not identifier:
        errors.append("请填写用户名或邮箱")
    if proof is None:
        errors.append("请上传身份证明（学生证/校牌）")
    else:
        if proof.size > PROOF_MAX_BYTES:
            errors.append("身份证明不能超过 5MB")
        else:
            try:
                rename_upload(proof, sniff_image_extension(proof, allowed=PROOF_EXTENSIONS))
            except ValidationError:
                errors.append("身份证明仅支持 JPG / PNG / WebP 格式")
    if errors:
        return JsonResponse({"error": errors[0] if len(errors) == 1 else errors}, status=400)

    user, why = resolve_account(identifier)
    if user is None and why == "ambiguous":
        # 审计 #276：这是唯一保留 400 的分支。姓名唯一性本来就公开（`/about/`
        # 有名册），它不回答「某用户名是否注册过」；而不提示的话用户会卡在
        # 「提交不了、也不知道该改填什么」。
        return JsonResponse(
            {
                "error": "该姓名对应多个账号，请改填用户名或邮箱以便准确定位。",
                "reason": "account_ambiguous",
            },
            status=400,
        )

    # 审计 #276：账号存在性不通过响应区分。不存在 / 已注销 / 已停用 /
    # 已有待处理申请 四种情况回同一段文案，攻击者拿不到「这个用户名是否
    # 注册过、是否被停用、是否有在办申请」的信号——本站用户名多为真实姓名
    # 与拼音，枚举价值不低，而 5 次/日 的 IP 配额只能拖慢、不能消除。
    if (
        user is None
        or Profile.objects.filter(user=user).filter(deleted_q()).exists()
        or not user.is_active
        or pending_request_for(user) is not None
    ):
        return JsonResponse({"message": _RESET_REQUEST_ACK}, status=201)

    reset_request = PasswordResetRequest.objects.create(
        user=user, identifier=identifier, contact=contact, note=note, proof=proof,
    )

    from messaging.services import notify_perm  # 局部导入：避免潜在循环依赖

    notify_perm(
        "review",
        "password_reset_requested",
        "accounts.review_password_reset",
        payload={
            "type": "password_reset",
            "id": reset_request.pk,
            "username": user.username,
            "url": "/reviews",
        },
    )
    return JsonResponse({"message": _RESET_REQUEST_ACK}, status=201)


@require_GET
def password_reset_proof_file_view(request, pk):
    """密码重置申请的身份证明鉴权下载：仅申请人本人或持审批权者可读。"""
    reset_request = get_object_or_404(PasswordResetRequest, pk=pk)
    user = request.user
    if not user.is_authenticated:
        return HttpResponseForbidden("请先登录。")
    if reset_request.user_id != user.pk and not user.has_perm("accounts.review_password_reset"):
        return HttpResponseForbidden("无权访问该身份证明。")

    if not reset_request.proof or not reset_request.proof.storage.exists(reset_request.proof.name):
        raise Http404("证明文件不存在")

    content_type = _proof_content_type(reset_request.proof.name)
    response = FileResponse(reset_request.proof.open("rb"), content_type=content_type)
    response["X-Content-Type-Options"] = "nosniff"
    if content_type == "application/octet-stream":
        response["Content-Disposition"] = "attachment"
    return response


def _duplicate_registration_response(duplicate):
    return JsonResponse({
        "error": duplicate_message(duplicate),
        "reason": "account_deleted" if duplicate.deleted else "account_exists",
        "field": duplicate.field,
    }, status=409)


@require_POST
def register_view(request):
    """注册（ADR-0006，2026-09 修订）：建登录身份（用户名 + 密码 + Turnstile）+ 真实姓名 / 身份（必填）。

    注册↔认证分离：邮箱 / 身份证明仍挪在认证面板；但 real_name / identity 为注册必填，
    写入 Profile（identity 须合法枚举）。新号无 Verification 行 ⇒ 未认证（访客）。
    若提供邮箱：须过**后缀白名单**（ADR-0023），再建 email 通道 pending（identifier=待认证地址）
    并发认证信，``User.email`` 保持空（待认证邮箱不住 User.email）——认证通过才晋升
    （见 verify_email_view）。

    2026-10-23（ADR-0025 增补）：在校生 / 毕业生可选填「校牌号」（``card_no``），
    先存 ``Profile.card_no``，并尝试按「姓名 + 校牌号」唯一命中名册行直接绑定。

    2026-11-07：教师身份可选填「所属部门」（``department``，德育处 / 体育组），
    写入 ``AccountIdentity.department``；其余身份忽略该字段。
    """
    if not get_policy().registration_enabled:
        return JsonResponse(
            {"error": "当前未开放注册。", "reason": "registration_closed"},
            status=403,
        )
    # 限流优先：挡机器刷号（在所有校验之前）。
    if not RegisterThrottle().allow_request(request, None):
        return JsonResponse({"error": "注册请求过于频繁，请稍后再试。"}, status=429)

    username = User.normalize_username((request.POST.get("username") or "").strip())
    password = request.POST.get("password") or ""
    password2 = request.POST.get("password2") or ""
    real_name = (request.POST.get("real_name") or "").strip()
    identity = (request.POST.get("identity") or "").strip()
    card_no = (request.POST.get("card_no") or "").strip()
    department = (request.POST.get("department") or "").strip()
    email = (request.POST.get("email") or "").strip().lower()  # 邮箱大小写不敏感：归一化小写
    turnstile_token = request.POST.get("turnstile_token") or ""

    # 邮箱后缀白名单（ADR-0023）：不支持的域名立即拒绝（带专属 reason，前端弹窗提示换邮箱）。
    if email and not is_allowed_email_domain(email):
        return _email_domain_blocked_response(email)

    errors = []

    if not username:
        errors.append("用户名不能为空")
    elif is_phone_like_username(username):
        errors.append("用户名不能使用手机号，请改用姓名或昵称")
    if not password:
        errors.append("密码不能为空")
    if password != password2:
        errors.append("两次输入的密码不一致")
    if password:
        try:
            validate_password(password)
        except ValidationError as e:
            errors.extend(e.messages)

    # 真实姓名 / 身份：注册页必填（identity 须合法枚举）。
    if not real_name:
        errors.append("真实姓名不能为空")
    if not identity:
        errors.append("请选择身份")
    elif identity not in IDENTITY_CHOICE_KEYS:
        errors.append("请选择有效身份")

    # 校牌号（ADR-0025 2026-10-23 增补）：只有在校生 / 毕业生登记，其余身份忽略；
    # 选填——没填不影响注册，填了先存 Profile，与名册行 MemberIdentity.card_no 是同一个值。
    if identity not in Profile.CARD_NO_IDENTITIES:
        card_no = ""
    elif len(card_no) > 20:
        errors.append("校牌号过长（最多 20 个字符）")

    # 所属部门（2026-11-07）：只有教师登记，其余身份忽略；选填——空 = 不选择，
    # 填了则须是合法枚举（德育处 / 体育组），防脏值入库。
    if identity != "teacher":
        department = ""
    elif department and department not in TEACHER_DEPARTMENT_KEYS:
        errors.append("请选择有效部门")

    # 邮箱可选；填了须格式合法。唯一性统一走下面的「三条件查重」。
    if email:
        try:
            EmailValidator()(email)
        except ValidationError:
            errors.append("邮箱格式不正确")

    if errors:
        return JsonResponse({"error": errors[0] if len(errors) == 1 else errors}, status=400)

    # 注册查重（2026-10）：用户名 / 邮箱各自唯一；真实姓名**不单独**判重，
    # 只有「姓名 + 校牌号」同时一致才视为同一账户（同名学生可以各自注册）。
    # 命中即引导回登录（见 accounts.registration_guard）。
    duplicate = find_duplicate(
        username=username, real_name=real_name, card_no=card_no, email=email,
    )
    if duplicate is not None:
        return _duplicate_registration_response(duplicate)

    # Turnstile：两项密钥都空则关闭并放行；启用时校验失败拒注册。
    if not passes_turnstile(request, turnstile_token):
        return turnstile_error_response()

    started_email = False
    try:
        with ExitStack() as locks:
            locks.enter_context(transaction_key_lock(f"accounts.register.username:{username.casefold()}"))
            if email:
                locks.enter_context(transaction_key_lock(f"accounts.register.email:{email}"))
            if card_no:
                locks.enter_context(transaction_key_lock(
                    f"accounts.register.card:{normalize_name(real_name)}:{normalize_card_no(card_no)}",
                ))
            duplicate = find_duplicate(username=username, real_name=real_name, card_no=card_no, email=email)
            if duplicate is not None:
                return _duplicate_registration_response(duplicate)
            # User.email 只装已认证邮箱：注册阶段留空；邮箱认证通过才晋升写入。
            user = User.objects.create_user(
                username=username, email="", password=password, is_active=True
            )
            profile = Profile.objects.create(user=user)
            # 实名资料在 AccountIdentity（B4 PR 3b2 删掉了 Profile 上的旧列）。
            # Profile.save() 已经补出新表行，这里只写值。
            AccountIdentity.objects.filter(user=user).update(
                real_name=real_name or "",
                identity=identity or "",
                pending_card_no=card_no or "",
                department=department or "",
            )
            if email and get_policy().verification_enabled:
                Verification.objects.create(
                    user=user, channel=Verification.CHANNEL_EMAIL,
                    status=Verification.STATUS_PENDING, identifier=email,
                )
                started_email = True
    except IntegrityError:
        duplicate = find_duplicate(username=username, real_name=real_name, card_no=card_no, email=email)
        if duplicate is not None:
            return _duplicate_registration_response(duplicate)
        logger.exception("注册建号约束失败: username=%s", username)
        return JsonResponse({"error": "注册失败，请稍后重试。"}, status=500)
    except Exception:  # noqa: BLE001 — 邮件发送/注册兜底失败记录日志并返回错误
        logger.exception("注册建号失败: username=%s", username)
        return JsonResponse({"error": "注册失败，请稍后重试。"}, status=500)

    if started_email:
        _send_verification_email(user)

    # 注册即登录（ADR-0025）：认领等注册后置步骤需要在登录态下完成。
    # 会话记录由 user_logged_in 信号统一写 UserSession（accounts/signals.py）。
    login(request, user)

    return JsonResponse(
        {
            "message": "注册成功。" + ("请查收邮件完成邮箱认证。" if started_email else ""),
            "user": {"id": user.id, "username": user.username},
            "logged_in": True,
        },
        status=201,
    )


@require_GET
def verify_email_view(request):
    """邮箱认证：GET /auth/verify-email/?uid=&token= → email 通道 approved + 晋升 User.email。

    令牌绑 identifier + 通道 status（见 tokens）：改待认证邮箱或认证通过后旧令牌失效。
    认证通过：identifier 晋升写入 User.email（绑定邮箱生效，可用邮箱登录 / 重置密码）。
    ADR-0041：通过时设 expires_at = 通过日 + 认证有效期。
    不校验后缀白名单（ADR-0023 决策 4）：令牌已限定为既有 pending 地址，落地即完成该地址的认证。
    """
    if not get_policy().verification_enabled:
        return _verification_closed_response()
    user = _user_from_uid(request.GET.get("uid", ""))
    token = request.GET.get("token", "")
    if user is None or not email_verification_token.check_token(user, token):
        return JsonResponse({"error": "认证链接无效或已过期。", "reason": "invalid"}, status=400)

    v = user.verifications.filter(channel=Verification.CHANNEL_EMAIL).first()
    if v is None or not v.identifier:
        return JsonResponse({"error": "认证链接无效或已过期。", "reason": "invalid"}, status=400)

    # approved：identifier 晋升 → User.email（绑定邮箱生效）；令牌随 status 翻转失效，不可重放。
    if v.status != Verification.STATUS_APPROVED:
        v.status = Verification.STATUS_APPROVED
        v.verified_at = timezone.now()
        v.verified_by = None  # 邮箱自证，无审核人
        v.expires_at = v.verified_at + timedelta(days=verification_valid_days())
        v.save(update_fields=["status", "verified_at", "verified_by", "expires_at"])
    if user.email != v.identifier:
        user.email = v.identifier
        user.save(update_fields=["email"])
    return JsonResponse({"message": "邮箱认证成功。"})


@require_POST
def resend_verification_view(request):
    """重发邮箱认证邮件：POST {email}，按 email 通道 identifier 查待验账号。

    不泄密：无论邮箱是否存在 / 是否在验 / 已认证，返回同样提示（防账号探测）。
    只对「存在 pending email 通道、账号启用」的账号真正发信（发往待验 identifier）。
    不校验后缀白名单（ADR-0023 决策 4）：只重发既有待认证地址，不接收新地址。
    """
    if not get_policy().verification_enabled:
        return _verification_closed_response()
    if not ResendVerificationThrottle().allow_request(request, None):
        return JsonResponse({"error": "请求过于频繁，请稍后再试。"}, status=429)

    body = _json_body(request)
    if body is None:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    email = (body.get("email") or "").strip().lower()
    if not email:
        return JsonResponse({"error": "请输入邮箱。"}, status=400)

    if not passes_turnstile(request, body.get("turnstile_token") or ""):
        return turnstile_error_response()

    v = (
        Verification.objects.select_related("user")
        .filter(
            channel=Verification.CHANNEL_EMAIL,
            status=Verification.STATUS_PENDING,
            identifier__iexact=email,
        )
        .first()
    )
    if v is not None and v.user.is_active:
        _send_verification_email(v.user)

    return JsonResponse({"message": "如果该邮箱正在认证中，认证邮件已重发。"})


@login_required
def identity_proof_file_view(request, pk):
    """身份证明鉴权下载（#31）：仅本人或持 can_review_identity 者可读。

    文件存 PRIVATE_MEDIA_ROOT 私有存储，绝不经公开 MEDIA_URL 暴露（DEBUG 下亦然——
    config/urls.py 的 static(MEDIA_URL) 只服务 MEDIA_ROOT，私有存储在其外）。
    """
    proof = get_object_or_404(IdentityProof, pk=pk)
    user = request.user
    if proof.user_id != user.pk and not user.has_perm("accounts.can_review_identity"):
        return HttpResponseForbidden("无权访问该身份证明。")

    if not proof.file.storage.exists(proof.file.name):
        raise Http404("证明文件不存在")

    # Content-Type 只按服务端白名单（.jpg/.png/.webp/.gif）给出；任何其它扩展名
    # 一律 application/octet-stream + 附件下载，杜绝历史遗留的 .html/.svg 被当文档执行。
    content_type = _proof_content_type(proof.file.name)
    response = FileResponse(proof.file.open("rb"), content_type=content_type)
    response["X-Content-Type-Options"] = "nosniff"
    if content_type == "application/octet-stream":
        response["Content-Disposition"] = "attachment"
    return response


def _get_or_create_profile(user):
    profile, _ = Profile.objects.get_or_create(user=user)
    return profile


def _email_domain_blocked_response(email):
    """邮箱后缀不在白名单（ADR-0023）：固定文案 + 专属 reason + 命中的域名。

    前端据 reason 映射成类型化 ``email_domain_not_allowed`` 并用 NoticeModal 弹窗展示文案
    （文案在 accounts.email_domains 与 frontend/src/api/shared.ts 各一份，契约测试钉死一致）。
    """
    return JsonResponse(
        {
            "error": EMAIL_DOMAIN_BLOCKED_MESSAGE,
            "reason": EMAIL_DOMAIN_BLOCKED_REASON,
            "domain": email_domain(email),
        },
        status=400,
    )


def _email_taken(email, exclude_user=None):
    """邮箱是否已被他账号有效持有：User.email（已认证绑定）或他人 email 通道 identifier（含 pending）。

    绑定唯一性（ADR-0006 决策 10）：一个邮箱同一时刻只能被一个账号有效持有（已绑定或正在验）。
    """
    users = User.objects.filter(email__iexact=email)
    vs = Verification.objects.filter(channel=Verification.CHANNEL_EMAIL, identifier__iexact=email)
    if exclude_user is not None:
        users = users.exclude(pk=exclude_user.pk)
        vs = vs.exclude(user=exclude_user)
    return users.exists() or vs.exists()


def _user_from_uid(uid):
    """uid（urlsafe_base64）→ User；非法返回 None。"""
    try:
        user_id = force_str(urlsafe_base64_decode(uid))
        return User.objects.get(pk=user_id)
    except (User.DoesNotExist, ValueError, TypeError, OverflowError):
        return None


def _capabilities(user):
    """前端能力契约：由 has_perm 派生的语义化布尔（解耦权限代号）。"""
    return {
        "can_manage_news": user.has_perm("news.manage_news"),
        "can_manage_tasks": user.has_perm("tasks.manage_tasks"),
        "can_assign_task": user.has_perm("tasks.assign_task"),
        "can_manage_tags": user.has_perm("common.manage_tags"),
        "can_change_activity": user.has_perm("activities.manage_activity"),
        "can_view_feedback": user.has_perm("reviews.read_feedback"),
        "can_review_collections": user.has_perm("activities.review_collection"),
        "can_edit_about": user.has_perm("about.manage_aboutpage"),
        "can_manage_panoramas": user.has_perm("about.manage_panoramas"),
        "can_manage_exam": user.has_perm("exam_board.manage_exams"),
        "can_review_content": user.has_perm("reviews.moderate"),
        "can_review_identity": user.has_perm("accounts.can_review_identity"),
        "can_force_publish": user.has_perm("reviews.force_publish"),
        "can_manage_comment_thread": user.has_perm("messaging.manage_comment_thread"),
        "can_mute_user": user.has_perm("reviews.mute_user"),
        "can_manage_announcement": user.has_perm("messaging.manage_announcement"),
        "can_manage_announcements": user.has_perm("announcements.manage_announcements"),
        # 密码重置审批（忘记密码 → 管理员手动重置）：审核台「密码重置」桌。
        "can_review_password_reset": user.has_perm("accounts.review_password_reset"),
        # 活动（events app）：可管理任意活动。装载形态的 can_manage_event_types
        # 等模块注册表落地时再加——能力键集是冻结契约，不预留空键。
        "can_manage_events": user.has_perm("events.manage_events"),
        # 明信片互寄：管理端 / 审核台（复核）两张门禁。
        "can_manage_postcard": user.has_perm("events.manage_postcard"),
        "can_review_postcard": user.has_perm("events.review_postcard")
        or user.has_perm("events.manage_postcard")
        or user.is_superuser,
        # 跑操点歌：管理 / 审核 / 广播三张门禁。
        "can_manage_songrequest": user.has_perm("events.manage_songrequest"),
        "can_review_songrequest": user.has_perm("events.review_songrequest")
        or user.has_perm("events.manage_songrequest")
        or user.is_superuser,
        "can_broadcast_songrequest": user.has_perm("events.broadcast_songrequest")
        or user.has_perm("events.manage_songrequest")
        or user.is_superuser,
        "can_unarchive_songrequest": user.has_perm("events.unarchive_songrequest"),
    }


def _role_for(user):
    """身份徽章 {label, variant}：超管 > 管理员 > 用户 > 访客（ADR-0005 决策 7 / ADR-0006）。

    与组、权限解耦——纯身份态派生；variant 供前端徽章配色。「用户 / 访客」分界读
    ``is_verified``（任一认证通道通过即用户，否则访客）。
    """
    if not user.is_authenticated:
        return {"label": "访客", "variant": "visitor"}
    if user.is_superuser:
        return {"label": "超级管理员", "variant": "superadmin"}
    if user.is_staff:
        return {"label": "管理员", "variant": "admin"}
    if is_verified(user):
        return {"label": "用户", "variant": "user"}
    return {"label": "访客", "variant": "visitor"}


#: 用户名开头的学号段（4–12 位数字，可带空格）。只用于展示层脱敏，不改库。
_STUDENT_NO_PREFIX = re.compile(r"^\s*\d{4,12}\s*")
#: 号码型用户名（手机号等）：整串只有数字与常见分隔符（+ 空格 - ( ) .）。
NUMBER_LIKE_USERNAME_RE = re.compile(r"^\+?[\d\s\-().]{6,}$")


def _mask_number_like(username: str) -> str:
    """号码型用户名脱敏：整串打码，只保留末 4 位数字（issue #539）。"""
    digits = re.sub(r"\D", "", username or "")
    if not digits:
        return "***"
    return f"***{digits[-4:]}" if len(digits) > 4 else "***"


def is_phone_like_username(username: str) -> bool:
    """用户名是否像手机号（11 位大陆手机号 / 带 + 或 00 国际区号 / 86 开头 13 位）。

    注册时拒收这类用户名（issue #539）；展示层另有 :func:`public_username` 兜底。
    """
    raw = (username or "").strip()
    if not NUMBER_LIKE_USERNAME_RE.match(raw):
        return False
    digits = re.sub(r"\D", "", raw)
    if not (7 <= len(digits) <= 15):
        return False
    if raw.startswith("+") or raw.startswith("00"):
        return True
    if len(digits) == 11 and digits.startswith("1"):
        return True
    return len(digits) == 13 and digits.startswith("861")


def public_username(username: str) -> str:
    """用户目录对非管理员展示的用户名：剥学号前缀 / 号码型整串打码（#379 / #539）。

    学号是个人信息，用户名却常形如 ``26xxxxx 姓名``；手机号格式（``+86 1**
    **** **81``）此前不匹配学号正则、原样下发（issue #539）。规则：
    - 号码型（整串只有数字与 + 空格 - 等分隔符）→ 整串打码，只留末 4 位；
    - 否则剥掉开头的学号段，保留姓名；剥空（纯数字学号）同样打码，**不回退原文**。
    """
    raw = (username or "").strip()
    if not raw:
        return raw
    if NUMBER_LIKE_USERNAME_RE.match(raw):
        return _mask_number_like(raw)
    cleaned = _STUDENT_NO_PREFIX.sub("", raw).strip()
    if cleaned:
        return cleaned
    return _mask_number_like(raw)


def _public_role_for(viewed, viewer):
    """**对外**展示的身份徽章：超级管理员一律显示为「管理员」（ADR-0042）。

    超管的存在只在后台与本人可见——访客 / 普通成员查看他人主页时看不到
    ``superadmin`` 徽章，避免通过徽章反推出站点存在超级管理员账户。
    本人查看自己的快照仍走 :func:`_role_for`（``/auth/me/``），不受影响。

    issue #379 追加：管理员徽章也不对普通用户展示（与用户名里的学号组合
    就是「目标名单」）。非管理员看他人一律得到粗粒度的「用户」。
    """
    role = _role_for(viewed)
    is_self = viewer is not None and getattr(viewer, "pk", None) == viewed.pk
    viewer_is_admin = viewer is not None and is_admin_viewer(viewer)
    if not is_self and not viewer_is_admin:
        if role["variant"] in ("admin", "superadmin"):
            return {"label": "用户", "variant": "user"}
        return role
    if role["variant"] == "superadmin" and not is_self:
        return {"label": "管理员", "variant": "admin"}
    return role


def _real_name_edit_state(identity):
    """返回 (本人现在能否改真实姓名, 锁定到什么时候)。

    自然年一次：上一次**本人自助**修改落在当前自然年 → 锁定到次年 1 月 1 日；
    没有改过（或上次在上一年）→ 可以改。注册时填的姓名不写
    ``real_name_changed_at``，所以注册当年度仍有一次修改机会。
    """
    real_name = ((getattr(identity, "real_name", "") or "") if identity else "").strip()
    if not real_name:
        return True, None
    changed_at = getattr(identity, "real_name_changed_at", None) if identity else None
    now = timezone.now().astimezone(REAL_NAME_TZ)
    if changed_at is None or changed_at.astimezone(REAL_NAME_TZ).year != now.year:
        return True, None
    return False, datetime(now.year + 1, 1, 1, tzinfo=REAL_NAME_TZ)


def _realname_locked(user) -> bool:
    """实名认证（manual）通过后实名资料锁定：本人侧 real_name / 身份 / 校牌号全部只读。

    口径（2026-12-18 定）：manual 通道**存在 approved 记录**即锁（含已过期——过期
    属于要重新认证，不属于可以改资料）。管理员后台的更正入口不受此限。
    """
    return Verification.objects.filter(
        user=user,
        channel=Verification.CHANNEL_MANUAL,
        status=Verification.STATUS_APPROVED,
    ).exists()


def _profile_response(user, profile):
    identity = getattr(user, "identity_record", None)
    member = getattr(user, "member_identity", None)
    real_name = (getattr(identity, "real_name", "") or "").strip() if identity else ""
    realname_locked = _realname_locked(user)
    real_name_editable, real_name_locked_until = _real_name_edit_state(identity)
    if realname_locked:
        real_name_editable = False
        real_name_locked_until = None
    if real_name_editable:
        real_name_locked_reason = ""
    elif realname_locked:
        real_name_locked_reason = "verified"
    else:
        real_name_locked_reason = "yearly"
    if member is not None:
        # 已绑定名册：校牌号以学校档案为准，本人不可改（改也只会与名册冲突）。
        card_no = (member.card_no or "").strip()
        card_no_editable = False
        card_no_locked_reason = "member"
    else:
        card_no = (getattr(identity, "pending_card_no", "") or "").strip() if identity else ""
        # 只允许「从空补录一次」；已有值（含注册时填的）要更正请联系管理员。
        card_no_editable = not card_no
        card_no_locked_reason = "filled" if card_no else ""
    if realname_locked:
        card_no_editable = False
        card_no_locked_reason = "verified"
    return {
        "user": {
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "permissions": _capabilities(user),
        },
        # 管理员重置后的强制改密标记（前端启动 / 登录后据此跳转改密页）。
        "must_change_password": needs_password_change(user),
        # 身份徽章（ADR-0005 决策 7）：前端据此（而非单看 is_verified）决定是否提示去认证——
        # 超管 / 管理员 / 已认证用户均不提示，仅访客（未认证普通成员）提示。
        "role": _role_for(user),
        "profile": {
            "avatar": profile.avatar.url if profile.avatar else None,
            "nickname": profile.nickname,
            "birthday": profile.birthday.isoformat() if profile.birthday else None,
            "gender": profile.gender,
            "bio": profile.bio,
            # 实名资料（2026-11-11）：本人自助补录 / 每年一次修改；已绑定名册时
            # 校牌号以名册为准。只经本人接口返回，别加到他人主页的序列化里。
            "real_name": real_name,
            "real_name_editable": real_name_editable,
            "real_name_locked_until": (
                None if real_name_editable or real_name_locked_until is None
                else real_name_locked_until.isoformat()
            ),
            # 姓名锁定原因：""=可改 / "yearly"=本年度已改过 / "verified"=已通过实名认证。
            "real_name_locked_reason": real_name_locked_reason,
            "identity": getattr(identity, "identity", "") if identity else "",
            "card_no": card_no,
            "card_no_editable": card_no_editable,
            "card_no_locked_reason": card_no_locked_reason,
            # 认证态（ADR-0006）：前端据此显访客提示 / 引导去认证面板。
            "is_verified": is_verified(user),
        },
    }


@login_required
def profile_view(request):
    profile = _get_or_create_profile(request.user)
    return JsonResponse(_profile_response(request.user, profile))


@require_POST
@login_required
def profile_update_view(request):
    profile = _get_or_create_profile(request.user)

    avatar = request.FILES.get("avatar")
    if avatar:
        if avatar.size > 2 * 1024 * 1024:
            return JsonResponse({"error": "头像文件不能超过 2MB"}, status=400)
        # 客户端声明的 content_type / 文件名都不可信：用 Pillow 真实解码，并按识别出的
        # 格式改写文件名扩展名。否则「abc.html 声称 image/png」会在 /media/avatars/
        # 留下浏览器当文档执行的 .html（同源存储型 XSS）。
        try:
            ext = sniff_image_extension(avatar, allowed=AVATAR_EXTENSIONS)
        except ValidationError as exc:
            return JsonResponse({"error": exc.messages[0]}, status=400)
        profile.avatar = rename_upload(avatar, ext)

    form = ProfileForm(request.POST)
    if not form.is_valid():
        return JsonResponse({"error": _form_errors(form)}, status=400)

    # 实名资料自助补录（2026-11-11）：姓名 / 校牌号只在「还没有值」时接受，
    # 姓名满一年可再改一次。字段没随请求提交（老客户端）时按「不改」处理。
    name_supplied = "real_name" in request.POST
    card_supplied = "card_no" in request.POST
    new_name = (request.POST.get("real_name") or "").strip()
    new_card = (request.POST.get("card_no") or "").strip()
    name_changed = card_changed = False

    with transaction.atomic():
        identity = (
            AccountIdentity.objects.select_for_update()
            .filter(user=request.user)
            .first()
        )
        if identity is None:  # 正常由 Profile.save() 补行，这里兜底
            identity = AccountIdentity.objects.create(user=request.user)
        old_name = (identity.real_name or "").strip()
        member = MemberIdentity.objects.filter(user=request.user).first()
        old_card = ((member.card_no if member is not None else identity.pending_card_no) or "").strip()

        if name_supplied and new_name != old_name:
            locked_until = None
            if not new_name:
                return JsonResponse({"error": "真实姓名不能为空"}, status=400)
            if _realname_locked(request.user):
                return JsonResponse(
                    {"error": "已通过实名认证，实名资料不可自行修改；如需更正请联系管理员"},
                    status=400,
                )
            if len(new_name) > REAL_NAME_MAX_LENGTH:
                return JsonResponse(
                    {"error": f"真实姓名不能超过 {REAL_NAME_MAX_LENGTH} 个字符"}, status=400,
                )
            if old_name:
                editable, locked_until = _real_name_edit_state(identity)
                if not editable:
                    return JsonResponse(
                        {
                            "error": (
                                "真实姓名每个自然年只能修改一次，"
                                f"{locked_until.astimezone(REAL_NAME_TZ):%Y-%m-%d} 后可再次修改"
                            ),
                        },
                        status=400,
                    )
            identity.real_name = new_name
            identity.real_name_changed_at = timezone.now()
            name_changed = True

        if card_supplied and new_card != old_card:
            if _realname_locked(request.user):
                return JsonResponse(
                    {"error": "已通过实名认证，实名资料不可自行修改；如需更正请联系管理员"},
                    status=400,
                )
            if member is not None:
                return JsonResponse(
                    {"error": "校牌号以社员名册为准，如需更正请联系管理员"}, status=400,
                )
            if not new_card:
                return JsonResponse({"error": "校牌号不能为空"}, status=400)
            if len(new_card) > CARD_NO_MAX_LENGTH:
                return JsonResponse(
                    {"error": f"校牌号不能超过 {CARD_NO_MAX_LENGTH} 个字符"}, status=400,
                )
            if old_card:
                return JsonResponse(
                    {"error": "校牌号已登记，如需更正请联系管理员"}, status=400,
                )
            if identity.identity not in ("", *Profile.CARD_NO_IDENTITIES):
                return JsonResponse({"error": "当前身份无需登记校牌号"}, status=400)
            identity.pending_card_no = new_card
            card_changed = True

        update_fields = []
        if name_changed:
            update_fields += ["real_name", "real_name_changed_at"]
        if card_changed:
            update_fields.append("pending_card_no")
        if update_fields:
            identity.save(update_fields=update_fields)

        for field in ("nickname", "birthday", "gender", "bio"):
            setattr(profile, field, form.cleaned_data[field])
        profile.save()

    return JsonResponse(_profile_response(request.user, profile))


def _rotate_session_record(request, user):
    """改密后同步本设备登录记录到轮换后的 session key（ADR-0028）。

    ``update_session_auth_hash`` 会轮换 session key（防会话固定）：旧 key 的记录标为
    「设备重登」让出名额，新 key 重新登记为本机，否则同一台设备会占掉两个名额 /
    下一次请求被判「已下线」。
    """
    previous_key = request.session.session_key
    update_session_auth_hash(request, user)
    new_key = request.session.session_key
    if previous_key and previous_key != new_key:
        UserSession.objects.filter(session_key=previous_key).update(
            revoked_at=timezone.now(),
            revoked_reason=UserSession.REVOKE_REPLACED,
            replaced_by_session_key=new_key or "",
        )
    record_user_session(request, user, new_key or "")


@require_POST
@login_required
def force_change_password_view(request):
    """管理员重置后的首次登录强制改密（不要求原密码，因为默认密码是公开的）。

    只允许在 ``Profile.must_change_password=True`` 时调用；成功后清标记并保持当前会话。
    """
    profile = _get_or_create_profile(request.user)
    if not needs_password_change(request.user):
        return JsonResponse(
            {"error": "当前账号无需强制改密。", "reason": "not_required"},
            status=400,
        )

    body = _json_body(request)
    if body is None:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    new_password = body.get("new_password") or ""
    new_password2 = body.get("new_password2") or ""
    errors = []
    if not new_password:
        errors.append("新密码不能为空")
    if new_password != new_password2:
        errors.append("两次输入的密码不一致")
    if new_password:
        try:
            validate_password(new_password)
        except ValidationError as e:
            errors.extend(e.messages)
    if new_password and request.user.check_password(new_password):
        errors.append("新密码不能与原密码相同")
    if errors:
        return JsonResponse({"error": errors[0] if len(errors) == 1 else errors}, status=400)

    request.user.set_password(new_password)
    request.user.save(update_fields=["password"])
    set_needs_password_change(request.user, False)
    _rotate_session_record(request, request.user)
    request.session["pwd_change_required"] = False
    return JsonResponse({"message": "密码已修改，请使用新密码继续使用。"})


@require_POST
@login_required
def change_password_view(request):
    # 敏感操作：需安全验证（ADR-0026）。缺 grant → 403 step_up_required，
    # 前端跳 /#/verify?action=change_password&next=…，验证完成后回跳重试。
    if not stepup.grant_from_request(request, "change_password"):
        return stepup.stepup_required_response("change_password")

    body = _json_body(request)
    if body is None:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    form = ChangePasswordForm(body)
    if not form.is_valid():
        return JsonResponse({"error": _form_errors(form)}, status=400)

    if not request.user.check_password(form.cleaned_data["old_password"]):
        return JsonResponse({"error": "原密码不正确"}, status=400)

    request.user.set_password(form.cleaned_data["new_password"])
    request.user.save()
    # 保持当前会话（否则改密后本会话立即失效）——安全验证「完成即回跳重试」流程的前提。
    # 轮换后的 session key 与本设备记录同步见 _rotate_session_record（ADR-0028）。
    _rotate_session_record(request, request.user)
    # 自行改密同样解除强制改密（管理员重置后用户若从个人中心改密，也视为已完成）。
    profile = _get_or_create_profile(request.user)
    if needs_password_change(request.user):
        set_needs_password_change(request.user, False)
    request.session["pwd_change_required"] = False
    return JsonResponse({"message": "密码修改成功"})


@require_POST
@login_required
def delete_account_view(request):
    """自助注销账号（ADR-0027）：密码 + 逐字确认口令，成功后立即登出。

    软删除：账号行保留（后台可见「已注销」）、真实姓名与账号编码不删；
    邮箱 / 验证材料 / 会话等敏感信息由 ``accounts.deletion.delete_account`` 清除。
    """
    body = _json_body(request)
    if body is None:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    # 敏感操作：有可用安全验证方式时必须先完成 Step-up（ADR-0026）；
    # 既没认证邮箱也没设安全问题的账号退回「密码 + 逐字确认」。
    if not stepup.grant_from_request(request, "delete_account") and stepup.stepup_available(request.user):
        return stepup.stepup_required_response("delete_account")

    if (body.get("confirm") or "") != "注销账号":
        return JsonResponse(
            {"error": "请完整输入「注销账号」以确认。", "reason": "confirmation_required"},
            status=400,
        )
    password = body.get("password") or ""
    if not password:
        return JsonResponse({"error": "请输入当前密码。", "reason": "password_required"}, status=400)
    if not request.user.check_password(password):
        return JsonResponse({"error": "密码不正确。", "reason": "password_incorrect"}, status=400)

    try:
        delete_account(request.user)
    except AccountDeletionError as exc:
        return JsonResponse(
            {"error": exc.message, "reason": exc.reason}, status=exc.status,
        )

    auth_logout(request)
    return JsonResponse({"message": "账号已注销"})


@require_GET
@login_required
def users_view(request):
    """用户列表（给任务表单选人用）：DRF 分页 + 可选 ?search=（用户名/昵称模糊）。

    分页信封与 DRF 默认保持一致（count/next/previous/results，页大小 20）。
    search 为空时返回全部激活用户的第一页（任务表单搜人用，前端按需追加页）。
    """
    qs = User.objects.select_related("profile").filter(is_active=True).order_by("username", "id")
    search = (request.GET.get("search") or "").strip()
    show_full = is_admin_viewer(request.user)
    if search:
        username_match = Q(username__icontains=search)
        if not show_full:
            # issue #539：号码型用户名（手机号等）不参与非管理员的原始 username 模糊匹配，
            # 否则 ?search=<数字片段> 仍可当 oracle 用；昵称匹配不受影响。
            username_match &= ~Q(username__regex=r"^\+?[0-9\s\-().]+$")
        qs = qs.filter(Q(profile__nickname__icontains=search) | username_match)

    paginator = PageNumberPagination()
    try:
        page = paginator.paginate_queryset(qs, Request(request))
    except NotFound:
        # 越界页：返回空 results，信封仍在（前端页码器不会请求越界页，防御性处理）
        return JsonResponse({"count": qs.count(), "next": None, "previous": None, "results": []})

    # 用户名里常带学号（`26xxxxx 姓名`）。学号属个人信息，不该在用户目录里
    # 批量下发（issue #379）：非管理员视角只保留学号之后的部分（姓名/昵称），
    # 管理员仍看到完整用户名（后台处置需要）。
    data = []
    for u in page:
        profile = getattr(u, "profile", None)
        data.append({
            "id": u.id, # type: ignore
            "username": u.username if show_full else public_username(u.username),
            "nickname": profile.nickname if profile else "",
            "avatar": profile.avatar.url if profile and profile.avatar else None,
        })
    return JsonResponse({
        "count": paginator.page.paginator.count,
        "next": paginator.get_next_link(),
        "previous": paginator.get_previous_link(),
        "results": data,
    })


@require_GET
@login_required
def user_profile_view(request, id):
    """查看任意用户的主页资料（按请求者身份裁剪字段，委托可见性模块）。

    已注销账号（``Profile.deleted_at``）返回**墓碑响应**（``deleted: true``）：只给 id /
    注册时间，不泄露用户名 / 昵称 / 资料 / 权限；前端渲染「该用户已注销」。
    其它已停用账号仍按「用户不存在」处理（不暴露停用状态）。
    """
    viewed = User.objects.select_related("profile").filter(pk=id).first()
    if viewed is None:
        return JsonResponse({"error": "用户不存在"}, status=404)

    profile = _get_or_create_profile(viewed)
    if account_state(viewed)[0] == DELETED:
        return JsonResponse({
            "deleted": True,
            "user": {
                "id": viewed.id,
                "username": "",
                "date_joined": viewed.date_joined.isoformat(),
            },
            "profile": {"avatar": None, "nickname": "", "bio": ""},
            "role": {"label": "已注销", "variant": "visitor"},
            "viewer": {
                "is_owner": False,
                "is_admin": profile_view_for(request.user, viewed).is_admin,
                "is_member": False,
            },
        })

    if not viewed.is_active:
        return JsonResponse({"error": "用户不存在"}, status=404)

    visibility = profile_view_for(request.user, viewed)

    username = (
        viewed.username
        if (visibility.is_owner or visibility.is_admin)
        else public_username(viewed.username)
    )
    data = {
        "user": {
            "id": viewed.id,
            "username": username,
            "date_joined": viewed.date_joined.isoformat(),
        },
        "profile": {
            "avatar": profile.avatar.url if profile.avatar else None,
            "nickname": profile.nickname,
            "bio": profile.bio,
        },
        "role": _public_role_for(viewed, request.user),
        "viewer": {
            "is_owner": visibility.is_owner,
            "is_admin": visibility.is_admin,
            "is_member": _is_member(viewed),
        },
    }

    if visibility.can_see_private:
        data["user"]["email"] = viewed.email
        data["profile"]["birthday"] = profile.birthday.isoformat() if profile.birthday else None
        data["profile"]["gender"] = profile.gender

    if visibility.can_see_sensitive:
        data["permissions"] = _capabilities(viewed)
        data["groups"] = list(viewed.groups.values_list("name", flat=True))

    return JsonResponse(data)


@require_GET
@login_required
def user_content_view(request, id):
    """某用户的 tab 内容（按身份裁剪可见性，委托可见性模块）。

    分页（CONTENT_LIMIT/页）：前端内容面板「加载更多」逐页向下翻。
    """
    viewed = User.objects.filter(pk=id, is_active=True).first()
    if viewed is None:
        return JsonResponse({"error": "用户不存在"}, status=404)

    type_ = request.GET.get("type")
    if type_ not in ("news", "feedback", "tasks", "activities", "tutorials"):
        return JsonResponse({"error": "无效的 type"}, status=400)

    visibility = content_visibility(request.user, viewed, type_)
    if visibility.denied:
        return JsonResponse({"error": "无权查看他人任务"}, status=403)

    from reviews.visibility import status_of
    if type_ == "news":
        from news.models import News
        qs = News.objects.filter(author=viewed).filter(visibility.extra_q).order_by("-created_at", "-id")
    elif type_ == "feedback":
        from reviews.models import Feedback
        qs = Feedback.objects.filter(creator=viewed).filter(visibility.extra_q).order_by("-created_at", "-id")
    elif type_ == "activities":
        from activities.models import Activity
        qs = Activity.objects.filter(creator=viewed).filter(visibility.extra_q).order_by("-created_at", "-id")
    elif type_ == "tutorials":
        from tutorials.models import Tutorial
        qs = Tutorial.objects.filter(uploader=viewed).filter(visibility.extra_q).order_by("-created_at", "-id")
    else:  # tasks（visibility.denied 已保证仅本人到此）
        from tasks.models import Task
        qs = Task.objects.filter(assignee=viewed).filter(visibility.extra_q).order_by("-created_at", "-id")

    paginator = PageNumberPagination()
    paginator.page_size = CONTENT_LIMIT
    try:
        page = paginator.paginate_queryset(qs, Request(request))
    except NotFound:
        return JsonResponse({"count": qs.count(), "next": None, "previous": None, "results": []})

    if type_ == "news":
        results = [{
            "id": n.id,
            "title": n.title,
            "cover_image": n.cover_image.url if n.cover_image else None,
            "is_published": n.is_published,
            "review_status": status_of(n),
            "published_at": (n.published_at or n.created_at).isoformat(),
        } for n in page]
    elif type_ == "feedback":
        results = [{
            "id": p.id,
            "title": p.title,
            "category": p.category,
            "status": p.status,
            "created_at": p.created_at.isoformat(),
        } for p in page]
    elif type_ == "activities":
        results = [{
            "id": a.id,
            "title": a.title,
            "type": a.type,
            "status": a.status,
            "review_status": status_of(a),
            "created_at": a.created_at.isoformat(),
        } for a in page]
    elif type_ == "tutorials":
        results = [{
            "id": t.id,
            "title": t.title,
            "review_status": status_of(t),
            "created_at": t.created_at.isoformat(),
        } for t in page]
    else:
        results = [{
            "id": t.id,
            "title": t.title,
            "status": t.status,
            "priority": t.priority,
            "created_at": t.created_at.isoformat(),
        } for t in page]

    return JsonResponse({
        "count": paginator.page.paginator.count,
        "next": paginator.get_next_link(),
        "previous": paginator.get_previous_link(),
        "results": results,
    })
