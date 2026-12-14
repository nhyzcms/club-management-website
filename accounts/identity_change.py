"""管理员修改用户身份（2026-12）。

身份（在校生 / 外校生 / 毕业生 / 家长 / 教师）由用户自己注册 / 提交证明时填写，
此前管理员无法更正。现在唯一入口是 Django 后台「账户 → 实名资料」内联，读取权限
``accounts.manage_identity``（见 ``accounts.models.can_manage_identity_for``）。

本模块只负责**写入后的连带处理**，校验与门禁仍由调用方（内联表单 / admin）负责：

- 身份离开「教师」时清空所属部门（``department`` 只对教师有意义）；
- 给当事人发站内信 + 邮件，说明身份被谁从什么改成了什么、原因是什么
  （超管改自己的身份时跳过：自己不需要被告知，History 已留痕）；
- 改动原因由后台 History（``LogEntry``）留档，不另建审计表。

身份不是纯展示字段：``teacher`` + 已认证会让社员查询不限额度
（``accounts/member_lookup.py:lookup_limit``），所以权限门禁按「命名权限 + 下位账号」
双条件，和有效期（``accounts.manage_validity``）完全同一口径。
"""
from django.conf import settings
from django.core.mail import send_mail

from messaging.services import notify

from .models import Profile

IDENTITY_LABELS = dict(Profile.IDENTITY_CHOICES)


class IdentityChangeError(Exception):
    """身份变更请求不合法（取值 / 原因）。"""


def identity_label(value) -> str:
    """身份枚举 key → 中文；空值（未填写）返回「未填写」。"""
    if not value:
        return "未填写"
    return IDENTITY_LABELS.get(value, value)


def _send_email(user, old, new, reason, actor):
    """纯文本邮件（失败不阻断后台保存，与账号停用同一口径）。"""
    actor_name = getattr(actor, "username", "") or "管理员"
    lines = [
        f"你的账号身份已被管理员修改：{identity_label(old)} → {identity_label(new)}。",
        "",
        f"操作人：{actor_name}",
        f"原因：{reason}",
        "",
        "如对这次修改有疑问，请联系社长或信息组。",
    ]
    if user.email:
        send_mail(
            subject="账号身份已变更 - 南汇一中传媒社",
            message="\n".join(lines),
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", None),
            recipient_list=[user.email],
            fail_silently=True,
        )


def apply_identity_change(identity, old, new, actor, reason):
    """身份已由表单写入，这里做校验 + 连带处理。返回是否真正发生变更。

    ``identity`` 是已保存的 ``AccountIdentity``（``identity`` 字段已是新值）。
    """
    if old == new:
        return False
    if new not in IDENTITY_LABELS:
        raise IdentityChangeError("身份取值不合法")
    reason = (reason or "").strip()
    if not reason:
        raise IdentityChangeError("更改身份必须填写变更原因")

    update_fields = []
    if new != "teacher" and identity.department:
        identity.department = ""
        update_fields.append("department")
    if update_fields:
        identity.save(update_fields=update_fields)

    user = identity.user
    if actor is not None and getattr(actor, "pk", None) == user.pk:
        # 超管可以改自己的身份（没有更高一级可求助）；自己不必收「你的身份被改了」。
        return True
    notify(
        user,
        "review",
        "identity_changed",
        actor=actor,
        payload={
            "type": "identity",
            "id": user.pk,
            "result": "changed",
            "old": old,
            "new": new,
            "url": "/profile",
        },
    )
    _send_email(user, old, new, reason, actor)
    return True
