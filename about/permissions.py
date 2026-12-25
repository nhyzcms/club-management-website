from rest_framework import permissions


class CanEditAbout(permissions.BasePermission):
    """关于区块 / 社团概览写：复用 about.manage_aboutpage，不按块拆权限。"""

    def has_permission(self, request, view):
        if request.method in permissions.SAFE_METHODS:
            return True
        user = request.user
        return bool(user and user.is_authenticated and user.has_perm("about.manage_aboutpage"))

class CanViewPanorama(permissions.BasePermission):
    """公开读：列表 / 详情匿名可读。

    可见性（未发布 / 切片未就绪的条目）由视图 ``get_queryset`` 收窄，
    不在这里判权——读走「身份 + 可见性」（ADR-0005 决策 8）。
    """

    def has_permission(self, request, view):
        return True


class CanManagePanorama(permissions.BasePermission):
    """增 / 删 / 改 / 重切片：须持 ``about.manage_panoramas``。"""

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and user.has_perm("about.manage_panoramas")
        )

