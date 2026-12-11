"""附件读取可见性：附件继承其宿主的受众（#437）。

历史上 ``AttachmentSerializer.file_url`` 直接返回 ``/media/attachments/<uuid>.<ext>``
存储直链，而 ``/media/`` 由 nginx 直出、完全不经过 Django —— 父对象详情接口判了
403，拿着这条链接依然能读到字节。链接会流进浏览器历史、代理日志、聊天转发与截图，
一次泄露长期有效，且事后无法按用户吊销。

现在 ``file_url`` 指向 ``/attachments/<pk>/file/``（见 ``views.AttachmentFileView``），
由本模块判定；通过后 X-Accel-Redirect 交给 nginx 的 internal location 发文件。
nginx 侧 ``/media/attachments/`` 已设 ``internal``，外部直链一律 404。

判定口径 = **宿主详情页的读权限**，逐 kind 对齐既有规则，不新造语义：

- ``news``：审核轴公开 + 作者预览 + ``reviews.moderate``（复用 reviews.visibility）
- ``task``：创建者 / 活跃参与者 / ``tasks.manage_tasks``
- ``feedback``：创建者 / ``reviews.read_feedback``
- ``submission``：提交者 / 活动发起人 / ``manage_activity`` / ``review_collection``
- ``exhibit``：活动发起人 / ``manage_activity``

父级身份读 ``attachments.create`` 注册表，不在本模块 ``isinstance`` 分叉
（与 permissions.py 同一约定，见 ADR 0002）。
"""
from .create import parent_of, spec_for
from .permissions import (
    can_manage_parent_attachments,
    has_parent_manage_permission,
    is_parent_creator,
)

#: 走审核轴（reviews.visibility）判定的宿主 kind。
_REVIEWED_KINDS = {"news", "activity", "tutorial"}


def _can_view_reviewed(user, parent, kind):
    """审核轴宿主：直接复用详情视图的可见性，不重写一遍审核规则。

    走 ``visible_queryset(..., action="retrieve")``：持 ``reviews.moderate`` 看全部、
    作者看自己的、其余只看 ``public_q``——正是详情接口的口径。
    """
    from reviews.visibility import visible_queryset

    qs = type(parent)._default_manager.filter(pk=parent.pk)
    return visible_queryset(qs, user, kind, action="retrieve").exists()


def can_view(user, attachment):
    """当前用户能否读取该附件的字节。

    ``user`` 可以是 ``AnonymousUser``——公开新闻的附件对匿名开放。
    宿主已消失（target 悬空）时只放行上传者本人，避免历史行永久不可读。
    """
    parent = parent_of(attachment)
    if parent is None:
        # 没有宿主：B9 删旧列之前漏回填的历史行，或者宿主被绕过信号删除。
        # 只给上传者——没有受众信息可依据，就不外放。
        return bool(
            user and user.is_authenticated and attachment.uploaded_by_id == user.pk
        )

    spec = spec_for(parent)
    if spec is None:
        return False
    kind = spec.key

    if kind in _REVIEWED_KINDS:
        return _can_view_reviewed(user, parent, kind)

    if kind == "task":
        return can_manage_parent_attachments(user, parent)

    if kind == "feedback":
        if not user or not user.is_authenticated:
            return False
        return is_parent_creator(user, parent) or user.has_perm("reviews.read_feedback")

    if kind == "submission":
        # 对齐活动详情的 get_submissions：匿名一律拿不到（返回 []）；
        # 已登录里复审者见全部，其余只见 accepted（关闭复审时全部可见）。
        if not user or not user.is_authenticated:
            return False
        if parent.submitter_id == user.pk:
            return True
        if has_parent_manage_permission(user, parent):
            return True
        if parent.activity.review_enabled:
            return parent.review_status == "accepted"
        return True

    if kind == "exhibit":
        # 展品跟随所属活动的可见性：活动详情是 AllowAny + 审核轴过滤，
        # get_exhibits 不再按人筛 —— 这里也不能只放管理员，否则公开展示页
        # 的图片对匿名访客全部 404。
        return _can_view_reviewed(user, parent.activity, "activity")

    return False
