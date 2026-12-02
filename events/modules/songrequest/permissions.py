"""跑操点歌访问控制（命名工作流权限 + has_perm，绝不查组名）。"""
from rest_framework import permissions


class CanManageSong(permissions.BasePermission):
    """配置 / 审核 / 广播 / 全部数据：``events.manage_songrequest``。"""

    def has_permission(self, request, view):  # type: ignore[override]
        user = request.user
        return bool(
            user and user.is_authenticated
            and (user.is_superuser or user.has_perm("events.manage_songrequest"))
        )


class CanReviewSong(permissions.BasePermission):
    """人工审核：``review_songrequest`` 或 ``manage_songrequest``。"""

    def has_permission(self, request, view):  # type: ignore[override]
        user = request.user
        return bool(
            user and user.is_authenticated
            and (
                user.is_superuser
                or user.has_perm("events.review_songrequest")
                or user.has_perm("events.manage_songrequest")
            )
        )


class CanBroadcastSong(permissions.BasePermission):
    """广播台：``broadcast_songrequest`` 或 ``manage_songrequest``。"""

    def has_permission(self, request, view):  # type: ignore[override]
        user = request.user
        return bool(
            user and user.is_authenticated
            and (
                user.is_superuser
                or user.has_perm("events.broadcast_songrequest")
                or user.has_perm("events.manage_songrequest")
            )
        )
