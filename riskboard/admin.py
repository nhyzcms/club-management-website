"""风控系统后台（2026-12-25 新风控）：总览 + 开关配置（单例）。"""
from django.contrib import admin
from django.http import HttpResponseRedirect
from django.urls import reverse

from . import overview
from .models import RiskPolicy


@admin.register(RiskPolicy)
class RiskPolicyAdmin(admin.ModelAdmin):
    """风控系统：顶部总览（状态/指标/直方图/封禁），下方开关表单。"""

    change_form_template = "admin/riskboard/riskpolicy/change_form.html"
    fieldsets = (
        (
            "评分系统",
            {
                "fields": ("risk_score_enabled",),
                "description": (
                    "评分按 IP 前缀（IPv4 /32、IPv6 /64）在 1 小时窗口内累加信号分："
                    "0–29 放行 / 30–59 观察 / 60–79 挑战 / 80–99 限流 / ≥100 封禁。"
                    "关闭评分系统后所有信号不再计分。"
                ),
            },
        ),
        (
            "分档处置（均需先启用评分系统）",
            {"fields": ("risk_challenge_enabled", "risk_throttle_enabled", "risk_score_ban_enabled")},
        ),
        (
            "人机校验（8 个入口共用）",
            {"fields": ("challenge_mode", "challenge_difficulty")},
        ),
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj, _ = RiskPolicy.objects.get_or_create(pk=1)
        opts = self.model._meta
        return HttpResponseRedirect(
            reverse(f"admin:{opts.app_label}_{opts.model_name}_change", args=[obj.pk])
        )

    def change_view(self, request, object_id, form_url="", extra_context=None):
        # 单例行：首次进入（还没有行）时惰性建出来，之后正常走 admin 表单流程。
        if not RiskPolicy.objects.filter(pk=1).exists():
            RiskPolicy.objects.get_or_create(pk=1)
        if str(object_id) != "1":
            return HttpResponseRedirect(
                reverse("admin:riskboard_riskpolicy_change", args=[1])
            )
        extra_context = dict(extra_context or {})
        extra_context["risk_overview"] = overview.collect()
        return super().change_view(request, object_id, form_url, extra_context)
