"""活动后台：草稿/时间窗/状态一览；发布与归档走 API 动作，后台只做数据修正。

``PostcardSeasonAdmin`` 是明信片互寄的年度（批次）管理页：只读一览 + 一键删除
整届活动的全部数据（用户 2026-11-09 要求）。
"""
from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.db.models import Count
from django.template.response import TemplateResponse

from .models import Event
from .modules.postcard import lifecycle as postcard_lifecycle
from .modules.postcard.models import PostcardConfig


@admin.register(Event)
class EventAdmin(admin.ModelAdmin):
    list_display = [
        "id", "title", "status", "visibility", "module_key",
        "start_at", "end_at", "organizer",
    ]
    list_filter = ["status", "visibility", "module_key"]
    search_fields = ["title", "summary"]
    date_hierarchy = "start_at"
    autocomplete_fields = []
    readonly_fields = ["created_at", "updated_at"]
    fieldsets = (
        (None, {"fields": ("title", "summary", "body")}),
        ("时间窗", {"fields": ("start_at", "end_at"), "description": "到 end_at 自动结束；留空则不自动关闭。"}),
        ("运营", {"fields": ("status", "visibility", "module_key", "organizer")}),
        ("记录", {"fields": ("created_at", "updated_at")}),
    )


@admin.register(PostcardConfig)
class PostcardSeasonAdmin(admin.ModelAdmin):
    """明信片互寄 · 年度（批次）管理：只读一览 + 删除整批。

    删除动作走 admin 自带确认页；执行时先清私有存储里的照片 / 样例图 / 公告
    PDF，再删 Event——config / 条码 / 登记 / 条目 / 照片行 / 建议 / 审计全部
    随级联删除，**不可恢复**。日常配置仍走网站管理端，这里只做批次治理。
    """

    list_display = [
        "event_title", "event_status", "start_at", "end_at",
        "registration_total", "barcode_total",
    ]
    list_filter = ["event__status"]
    search_fields = ["event__title"]
    ordering = ["-event__start_at", "-id"]
    actions = ["delete_season"]

    def get_queryset(self, request):
        return (
            super().get_queryset(request)
            .select_related("event")
            .annotate(
                registration_total=Count("event__postcard_registrations", distinct=True),
                barcode_total=Count("event__postcard_barcodes", distinct=True),
            )
        )

    @admin.display(description="活动", ordering="event__title")
    def event_title(self, obj):
        return obj.event.title

    @admin.display(description="状态", ordering="event__status")
    def event_status(self, obj):
        return obj.event.get_status_display()

    @admin.display(description="登记单", ordering="registration_total")
    def registration_total(self, obj):
        return obj.registration_total

    @admin.display(description="条码数", ordering="barcode_total")
    def barcode_total(self, obj):
        return obj.barcode_total

    @admin.display(description="登记开始", ordering="event__start_at")
    def start_at(self, obj):
        return obj.event.start_at

    @admin.display(description="结束", ordering="event__end_at")
    def end_at(self, obj):
        return obj.event.end_at

    def has_add_permission(self, request):
        """批次只能由网站「开启新一届」创建，后台不新增，避免造出半截活动。"""
        return False

    def has_change_permission(self, request, obj=None):
        """配置编辑走网站管理端（有壳锁与审计）；后台只读。"""
        return False

    @admin.action(description="删除该年度互寄批次（含全部数据，不可恢复）", permissions=["delete"])
    def delete_season(self, request, queryset):
        """两步删除：先回确认页（Django 自带 action 不会自动确认），确认后才真删。"""
        if request.POST.get("post") != "yes":
            rows = [
                {
                    "pk": config.pk,
                    "title": config.event.title,
                    "registrations": getattr(config, "registration_total", 0),
                    "barcodes": getattr(config, "barcode_total", 0),
                }
                for config in queryset.select_related("event")
            ]
            return TemplateResponse(
                request,
                "admin/events/postcardconfig/delete_season_confirmation.html",
                {
                    **self.admin_site.each_context(request),
                    "title": "确认删除互寄年度批次",
                    "rows": rows,
                    "action": "delete_season",
                    "action_checkbox_name": ACTION_CHECKBOX_NAME,
                    "opts": self.model._meta,
                },
            )
        for config in queryset.select_related("event"):
            event = config.event
            title = event.title
            stats = postcard_lifecycle.delete_season(event)
            self.message_user(
                request,
                f"已删除「{title}」：照片 {stats['photos']} 张、样例 {stats['samples']} 张、"
                f"公告 PDF {'已删除' if stats['announcement_pdf'] else '无'}；"
                "登记、条码、审计等数据已随活动一并删除。",
                level=messages.WARNING,
            )
        return None


# ---------------------------------------------------------------------------
# 跑操点歌（events.modules.songrequest）
#
# 2026-12 起管理能力全部搬到网站前端 /#/song/manage：配置、AI、审核、排期、
# 投稿检索、审计、导出都在那里。Django 后台只保留「只读一览 + 删除整学期」，
# 避免出现两处都能写、以哪边为准说不清的问题。
# ---------------------------------------------------------------------------
from .modules.songrequest.models import (  # noqa: E402
    SongAIConfig,
    SongAuditLog,
    SongDayStop,
    SongDraw,
    SongGrade,
    SongRule,
    SongSeason,
    SongSubmission,
)


def _can_view_song_admin(user) -> bool:
    return bool(user.is_superuser or user.has_perm("events.manage_songrequest"))


class _SongReadOnlyAdmin(admin.ModelAdmin):
    """只读一览：不新增、不修改、不删除（删除只留给学期）。"""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        return _can_view_song_admin(request.user)


@admin.register(SongAIConfig)
class SongAIConfigAdmin(_SongReadOnlyAdmin):
    """AI 配置只读：读写都在网站前端；api_key 永远不在后台回显。"""

    list_display = ["__str__", "enabled", "model", "api_key_set", "updated_at"]
    readonly_fields = [
        "enabled", "base_url", "api_key_set", "model", "extra_headers",
        "timeout_seconds", "temperature", "prompt_prefix",
        "search_provider", "search_api_key_set", "search_base_url",
        "search_max_results", "agent_max_steps",
        "created_at", "updated_at",
    ]
    fieldsets = (
        ("连接", {"fields": ("enabled", "base_url", "api_key_set", "model")}),
        ("联网搜索（Agent 工具）", {
            "fields": (
                "search_provider", "search_api_key_set", "search_base_url",
                "search_max_results", "agent_max_steps",
            ),
        }),
        ("高级", {"fields": ("extra_headers", "timeout_seconds", "temperature", "prompt_prefix")}),
        ("记录", {"fields": ("created_at", "updated_at")}),
    )

    @admin.display(boolean=True, description="已配置 Key")
    def api_key_set(self, obj):
        return bool(obj and obj.api_key)

    @admin.display(boolean=True, description="已配置搜索 Key")
    def search_api_key_set(self, obj):
        return bool(obj and obj.search_api_key)


@admin.register(SongSeason)
class SongSeasonAdmin(admin.ModelAdmin):
    """学期一览 + 删除整学期（危险操作，二次确认）。

    日常配置走网站管理端；这里只做数据治理。删除会级联清掉年级、班级、学生
    档案、投稿、周计划、抽取记录与准入规则；审计日志保留（season 置空）以便追溯。
    """

    list_display = [
        "id", "name", "status", "start_date", "end_date", "run_weekdays", "created_at",
    ]
    list_filter = ["status"]
    search_fields = ["name"]
    readonly_fields = [
        "name", "start_date", "end_date", "run_weekdays", "status",
        "created_by", "created_at", "updated_at",
    ]
    fields = readonly_fields
    actions = ["delete_season"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        return _can_view_song_admin(request.user)

    def has_delete_permission(self, request, obj=None):
        # 删除整学期只给超级管理员：普通管理员误点一次就全没了。
        return bool(request.user.is_superuser)

    @admin.action(
        description="删除该学期及全部数据（不可恢复）",
        permissions=["delete"],
    )
    def delete_season(self, request, queryset):
        seasons = list(queryset)
        names = [season.name for season in seasons]
        required = names[0] if len(names) == 1 else "DELETE"
        if request.POST.get("post") == "yes" and request.POST.get("confirm_name", "").strip() == required:
            for season in seasons:
                title = season.name
                counts = {
                    "students": season.students.count(),
                    "submissions": season.submissions.count(),
                    "draws": SongDraw.objects.filter(week__season=season).count(),
                }
                season.delete()
                self.message_user(
                    request,
                    f"已删除「{title}」：学生档案 {counts['students']} 条、投稿 "
                    f"{counts['submissions']} 条、抽取记录 {counts['draws']} 条；"
                    "审计日志保留（学期字段置空）。",
                    level=messages.WARNING,
                )
            return None
        if request.POST.get("post") == "yes":
            self.message_user(
                request,
                f"确认文字不正确，未删除。请输入「{required}」。",
                level=messages.ERROR,
            )
        rows = []
        for season in seasons:
            rows.append({
                "pk": season.pk,
                "title": season.name,
                "status": season.get_status_display(),
                "students": season.students.count(),
                "submissions": season.submissions.count(),
                "draws": SongDraw.objects.filter(week__season=season).count(),
            })
        return TemplateResponse(
            request,
            "admin/events/songseason/delete_season_confirmation.html",
            {
                **self.admin_site.each_context(request),
                "title": "确认删除点歌学期",
                "rows": rows,
                "required_name": required,
                "action": "delete_season",
                "action_checkbox_name": ACTION_CHECKBOX_NAME,
                "opts": self.model._meta,
            },
        )


@admin.register(SongGrade)
class SongGradeAdmin(_SongReadOnlyAdmin):
    list_display = ["season", "label", "key", "sort", "round_no", "cursor"]
    list_filter = ["season"]
    search_fields = ["label", "key"]


@admin.register(SongRule)
class SongRuleAdmin(_SongReadOnlyAdmin):
    list_display = [
        "season", "blocked_languages", "blocked_language_other",
        "allow_instrumental", "updated_at",
    ]
    readonly_fields = [
        "season", "banned_ip_keywords", "banned_song_keys", "banned_artists",
        "banned_title_keywords", "blocked_languages", "blocked_language_other",
        "allow_instrumental", "custom_prompt", "updated_by", "updated_at",
    ]


@admin.register(SongSubmission)
class SongSubmissionAdmin(_SongReadOnlyAdmin):
    list_display = ["id", "title", "artist", "student", "status", "created_at", "played_at"]
    list_filter = ["status", "platform", "season"]
    search_fields = ["title", "artist", "student__real_name"]
    readonly_fields = [field.name for field in SongSubmission._meta.fields]


@admin.register(SongDayStop)
class SongDayStopAdmin(_SongReadOnlyAdmin):
    list_display = ["season", "date", "stopped_by", "created_at"]
    list_filter = ["season"]
    readonly_fields = [field.name for field in SongDayStop._meta.fields]


@admin.register(SongDraw)
class SongDrawAdmin(_SongReadOnlyAdmin):
    list_display = ["id", "grade", "klass", "submission", "scheduled_date", "status", "slot_index"]
    list_filter = ["status", "grade__season"]
    readonly_fields = [field.name for field in SongDraw._meta.fields]


@admin.register(SongAuditLog)
class SongAuditLogAdmin(_SongReadOnlyAdmin):
    list_display = ["id", "action", "season", "actor", "target_type", "target_id", "created_at"]
    list_filter = ["action"]
    readonly_fields = [field.name for field in SongAuditLog._meta.fields]
