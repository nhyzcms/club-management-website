"""风控系统后台（2026-12-25 新风控）：总览 + 开关配置（单例）。"""
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse

from . import overview
from .models import ObservedIP, RiskPolicy, RiskStats, RiskStatus, ScoreEvent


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
            {"fields": ("risk_challenge_enabled", "risk_throttle_enabled", "risk_throttle_rpm", "risk_score_ban_enabled")},
        ),
        (
            "人机校验（8 个入口共用）",
            {"fields": ("challenge_mode", "challenge_difficulty")},
        ),
        (
            "观察期情报（ipchaxun.com.cn）",
            {
                "fields": (
                    "observe_intel_enabled", "ipchaxun_api_key",
                    "observe_intel_daily_limit", "observe_intel_high_band_probability",
                )
            },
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


@admin.register(RiskStatus)
class RiskStatusAdmin(admin.ModelAdmin):
    """「评分状态」页：只读展示当前小时桶里每个 IP 前缀的分数、档位、命中信号。"""

    change_list_template = "admin/riskboard/riskstatus/change_list.html"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        query = request.GET.get("q", "")
        context = {
            **self.admin_site.each_context(request),
            "title": "风控系统 · 评分状态",
            "opts": self.model._meta,
            "scores": overview.collect_scores(query=query),
            "policy_change_url": reverse("admin:riskboard_riskpolicy_changelist"),
        }
        return TemplateResponse(request, self.change_list_template, context)


@admin.register(ObservedIP)
class ObservedIPAdmin(admin.ModelAdmin):
    """「IP 情报」页：展示所有曾向 ipchaxun 查过情报的 IP（只读）。"""

    change_list_template = "admin/riskboard/observedip/change_list.html"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        query = request.GET.get("q", "")
        ip_type = request.GET.get("type", "")
        sort = request.GET.get("sort", "recent")
        context = {
            **self.admin_site.each_context(request),
            "title": "风控系统 · IP 情报",
            "opts": self.model._meta,
            "intel": overview.collect_intel(query=query, ip_type=ip_type, sort=sort),
            "policy_change_url": reverse("admin:riskboard_riskpolicy_changelist"),
            "status_url": reverse("admin:riskboard_riskstatus_changelist"),
        }
        return TemplateResponse(request, self.change_list_template, context)


@admin.register(RiskStats)
class RiskStatsAdmin(admin.ModelAdmin):
    """「风控统计」页：策略指标 + 图表 + 所有历史被打分 IP 查询。"""

    change_list_template = "admin/riskboard/riskstats/change_list.html"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        context = {
            **self.admin_site.each_context(request),
            "title": "风控系统 · 风控统计",
            "opts": self.model._meta,
            "stats": overview.collect_stats(
                days=request.GET.get("days", 7),
                query=request.GET.get("q", ""),
                band=request.GET.get("band", ""),
                sort=request.GET.get("sort", "recent"),
                page=request.GET.get("page", 1),
            ),
            "policy_change_url": reverse("admin:riskboard_riskpolicy_changelist"),
            "status_url": reverse("admin:riskboard_riskstatus_changelist"),
            "intel_url": reverse("admin:riskboard_observedip_changelist"),
        }
        return TemplateResponse(request, self.change_list_template, context)


@admin.register(ScoreEvent)
class ScoreEventAdmin(admin.ModelAdmin):
    """「评分记录」页：每次信号入账 / 情报加减分逐条记录，可按前缀/信号查询。"""

    list_display = ("created_at", "prefix", "signal", "category", "points", "score_after", "band")
    list_filter = ("signal", "category", "band")
    search_fields = ("prefix", "signal")
    date_hierarchy = "created_at"
    ordering = ("-created_at", "-id")
    list_per_page = 100
    readonly_fields = list_display

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser
