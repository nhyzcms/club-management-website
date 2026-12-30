"""跑操点歌 · 数据模型（events 形态模块）。

所有模型 ``app_label = "events"``：新增形态不加 Django app（modules 框架约定），
迁移集中在 ``events/migrations/``。模型注册靠 ``events.apps.ready()`` 导入本模块。

领域形状：学期（SongSeason）→ 年级（SongGrade）→ 班级（SongClass）；
学生在**每个学期**一条档案（SongStudent），因此「班级首次登记锁死、下学期
自动解锁」= 新学期没有旧行的自然结果。投稿（SongSubmission）走
AI 初审 → 人工审核 → 待播池；每周每个年级一个名额（SongDraw），班级轮换
游标落在 SongGrade / SongClass 上。
"""
from __future__ import annotations

import uuid
from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

from common.ai_search import MAX_RESULTS_CAP as SEARCH_MAX_RESULTS_CAP
from common.ai_search import SEARCH_PROVIDER_CHOICES

from common.uploads import safe_extension


def _default_run_weekdays() -> list[int]:
    """默认周一至周五（ISO 星期：1=周一 … 7=周日）。"""
    return [1, 2, 3, 4, 5]


def _default_blocked_regions() -> list[str]:
    """仅供历史迁移 0009 引用；新代码不再使用地区限制。"""
    return ["jp", "kr"]


def _default_blocked_languages() -> list[str]:
    """默认禁用日语 / 韩语歌词；语言比地区更贴近“适不适合跑操”的真实规则。"""
    return ["ja", "ko"]


class SongSeason(models.Model):
    """学期（一次点歌活动的完整周期）。"""

    STATUS_DRAFT = "draft"
    STATUS_ACTIVE = "active"
    STATUS_ARCHIVED = "archived"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "草稿"),
        (STATUS_ACTIVE, "进行中"),
        (STATUS_ARCHIVED, "已归档"),
    ]

    name = models.CharField("学期名称", max_length=80)
    start_date = models.DateField("开始日期")
    end_date = models.DateField("结束日期")
    #: ISO 星期几：1=周一 … 7=周日；空 = 不跑操。
    run_weekdays = models.JSONField("跑操日（ISO 星期）", default=_default_run_weekdays, blank=True)
    #: 待播队列水位：队列里 queued 条目少于它时自动往队尾补水（1~30）。
    queue_target_size = models.PositiveSmallIntegerField(
        "待播水位", default=8,
        validators=[MinValueValidator(1), MaxValueValidator(30)],
    )
    #: 队尾年级轮转游标：上一次入列（队尾追加）的年级；NULL = 还没抽过。
    #: 原位补位（失效 / 撤回 / 重抽 / 改班）不推进它。
    last_queued_grade = models.ForeignKey(
        "SongGrade", verbose_name="上次入列年级", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="+",
    )
    status = models.CharField("状态", max_length=12, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    #: 活动级中止：学生页只显示提示与原因，全部学生写入口关闭；管理员可随时恢复。
    suspended = models.BooleanField("已中止服务", default=False)
    suspend_reason = models.CharField("中止原因", max_length=200, blank=True, default="")
    suspended_at = models.DateTimeField("中止时间", null=True, blank=True)
    suspended_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="中止操作人", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="song_seasons_suspended",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="创建人", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="song_seasons",
    )
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌学期"
        verbose_name_plural = "跑操点歌学期"
        ordering = ["-start_date", "-id"]
        permissions = [
            ("manage_songrequest", "可管理跑操点歌（配置/审核/广播）"),
            ("review_songrequest", "可审核跑操点歌"),
            ("broadcast_songrequest", "可操作跑操点歌广播台"),
            #: 敏感动作单独授权：超管仍有隐式权限作为兜底，日常可授给管理员。
            ("unarchive_songrequest", "可取消归档跑操点歌学期"),
        ]
        constraints = [
            # 同一时间只能有一个进行中的学期：开学时先归档旧的，再激活新的。
            models.UniqueConstraint(
                fields=["status"],
                condition=Q(status="active"),
                name="songrequest_one_active_season",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name}（{self.get_status_display()}）"  # type: ignore[attr-defined]

    def is_running_on(self, day) -> bool:
        """该自然日是否在学期内且是跑操日（纯读，不做状态流转）。"""
        if self.status != self.STATUS_ACTIVE:
            return False
        if day < self.start_date or day > self.end_date:
            return False
        return day.isoweekday() in (self.run_weekdays or [])


class SongGrade(models.Model):
    """年级（每学期一组；同时承载该年级的班级轮换游标）。"""

    season = models.ForeignKey(
        SongSeason, verbose_name="学期", on_delete=models.CASCADE, related_name="grades",
    )
    key = models.SlugField("年级键", max_length=24)
    label = models.CharField("年级名称", max_length=24)
    sort = models.PositiveSmallIntegerField("排序", default=0)
    #: 停用后不再参与周名额抽取；历史投稿 / 排期保留，可随时恢复。
    active = models.BooleanField("启用", default=True)
    #: 当前轮次（从 1 开始）；一轮 = 该年级所有班级各被消费一次（轮空也算）。
    round_no = models.PositiveIntegerField("当前轮次", default=1)
    #: 下一轮从哪个班级开始（SongClass.sort 的索引；越界取模）。
    cursor = models.PositiveIntegerField("轮换游标", default=0)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌年级"
        verbose_name_plural = "跑操点歌年级"
        ordering = ["sort", "id"]
        constraints = [
            models.UniqueConstraint(fields=["season", "key"], name="songrequest_unique_grade_key"),
        ]

    def __str__(self) -> str:
        return f"{self.season.name} · {self.label}"


class SongClass(models.Model):
    """班级（轮换状态落在这一行）。"""

    grade = models.ForeignKey(
        SongGrade, verbose_name="年级", on_delete=models.CASCADE, related_name="classes",
    )
    name = models.CharField("班级名称", max_length=32)
    sort = models.PositiveSmallIntegerField("排序", default=0)
    #: 停用后不再被抽到；历史投稿 / 排期保留，可随时恢复。
    active = models.BooleanField("启用", default=True)
    #: 最近被消费的轮次（播过或轮空都算）；< 当前 round_no 即本轮未消费。
    last_round = models.PositiveIntegerField("最近消费轮次", default=0)
    #: 本轮轮空（无稿件）→ 下一轮优先补。
    makeup_due = models.BooleanField("待补播", default=False)
    last_played_at = models.DateTimeField("最近播放时间", null=True, blank=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌班级"
        verbose_name_plural = "跑操点歌班级"
        ordering = ["sort", "id"]
        constraints = [
            models.UniqueConstraint(fields=["grade", "name"], name="songrequest_unique_class_name"),
        ]

    def __str__(self) -> str:
        return f"{self.grade.label} {self.name}"


class SongStudent(models.Model):
    """学生本学期档案：姓名 / 年级 / 班级 + 提交与成功次数。"""

    season = models.ForeignKey(
        SongSeason, verbose_name="学期", on_delete=models.CASCADE, related_name="students",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="账号", on_delete=models.CASCADE,
        related_name="song_students",
    )
    real_name = models.CharField("点歌人姓名", max_length=64)
    grade = models.ForeignKey(
        SongGrade, verbose_name="年级", null=True, blank=True,
        on_delete=models.PROTECT, related_name="students",
    )
    klass = models.ForeignKey(
        SongClass, verbose_name="班级", null=True, blank=True,
        on_delete=models.PROTECT, related_name="students",
    )
    #: 首次提交后锁定；新学期新行 = 自动解锁。
    class_locked_at = models.DateTimeField("班级锁定时间", null=True, blank=True)
    submit_count = models.PositiveSmallIntegerField("本学期提交次数", default=0)
    success_count = models.PositiveSmallIntegerField("本学期成功播放次数", default=0)
    last_submit_date = models.DateField("最近提交日期", null=True, blank=True)
    day_submit_count = models.PositiveSmallIntegerField("当日提交次数", default=0)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌学生档案"
        verbose_name_plural = "跑操点歌学生档案"
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["season", "user"], name="songrequest_unique_student_season"),
        ]

    def __str__(self) -> str:
        return f"{self.real_name}（{self.grade.label if self.grade_id else '未分年级'}）"

    @property
    def can_submit(self) -> bool:
        """是否还有本学期提交资格（成功播放后不再收稿）。"""
        return self.success_count == 0 and self.submit_count < 3


class SongRule(models.Model):
    """学期准入规则（教师可改；AI prompt 与硬规则共用一份真源）。"""

    season = models.OneToOneField(
        SongSeason, verbose_name="学期", on_delete=models.CASCADE, related_name="rule",
    )
    #: 官方 38 部网络动漫名单（可增删）；命中即 AI 硬打回。
    banned_ip_keywords = models.JSONField("黑名单 IP / 作品", default=list, blank=True)
    #: 官方 120 首网络音乐名单（「歌名（歌手）」）；命中即 AI 硬打回。
    banned_song_keys = models.JSONField("黑名单歌曲", default=list, blank=True)
    banned_artists = models.JSONField("禁用歌手", default=list, blank=True)
    banned_title_keywords = models.JSONField("禁用歌名词", default=list, blank=True)
    #: 禁用歌词语言：ja / ko / en / other；other 的具体语种写在 blocked_language_other。
    blocked_languages = models.JSONField("禁用歌词语言", default=_default_blocked_languages, blank=True)
    #: 勾选「其他」时管理员填写的语种，多个用空格分隔（如「法语 德语」）。
    blocked_language_other = models.CharField(
        "其他禁用语言", max_length=200, blank=True, default="",
    )
    allow_instrumental = models.BooleanField("允许纯音乐", default=True)
    custom_prompt = models.TextField("教师补充规则", blank=True, default="")
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="最后修改人", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="song_rules_updated",
    )
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌准入规则"
        verbose_name_plural = "跑操点歌准入规则"

    def __str__(self) -> str:
        return f"{self.season.name} · 准入规则"


def _announcement_upload_path(instance, filename: str) -> str:
    """公告文件按学期分目录、随机文件名；保留原始文件名在 original_name。"""
    ext = safe_extension(filename)
    return f"song_announcements/season-{instance.season_id}/{uuid.uuid4().hex}{ext}"


class SongAnnouncement(models.Model):
    """每个学期一份点歌公告（PDF / Word）；上传新版会替换旧版并清空已读记录。"""

    season = models.OneToOneField(
        SongSeason, verbose_name="学期", on_delete=models.CASCADE,
        related_name="announcement",
    )
    file = models.FileField("公告文件", upload_to=_announcement_upload_path, max_length=255)
    original_name = models.CharField("原始文件名", max_length=255)
    extracted_text = models.TextField("提取正文", blank=True, default="")
    extract_note = models.CharField("提取说明", max_length=300, blank=True, default="")
    extraction_pending = models.BooleanField("等待提取正文", default=False)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="上传人", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="song_announcements_uploaded",
    )
    uploaded_at = models.DateTimeField("上传时间", auto_now_add=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌公告"
        verbose_name_plural = "跑操点歌公告"
        ordering = ["-uploaded_at", "-id"]

    def __str__(self) -> str:
        return self.original_name


class SongAnnouncementAck(models.Model):
    """学生已认真阅读某学期公告；公告被替换时旧记录随公告级联删除。"""

    announcement = models.ForeignKey(
        SongAnnouncement, verbose_name="公告", on_delete=models.CASCADE,
        related_name="acks",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="学生账号", on_delete=models.CASCADE,
        related_name="song_announcement_acks",
    )
    acknowledged_at = models.DateTimeField("确认时间", auto_now_add=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌公告已读"
        verbose_name_plural = "跑操点歌公告已读"
        constraints = [
            models.UniqueConstraint(
                fields=["announcement", "user"],
                name="songrequest_unique_announcement_ack",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.announcement.original_name} · {self.user_id}"


class SongSubmission(models.Model):
    """一首投稿（从提交到播放/失效的完整生命周期）。"""

    STATUS_AI_PENDING = "ai_pending"
    STATUS_MANUAL_PENDING = "manual_pending"
    STATUS_APPROVED = "approved"
    STATUS_SCHEDULED = "scheduled"
    STATUS_PLAYED = "played"
    STATUS_AI_REJECTED = "ai_rejected"
    STATUS_REJECTED = "rejected"
    STATUS_WITHDRAWN = "withdrawn"
    STATUS_INVALID = "invalid"
    STATUS_CHOICES = [
        (STATUS_AI_PENDING, "AI 初审中"),
        (STATUS_MANUAL_PENDING, "待人工审核"),
        (STATUS_APPROVED, "待播放"),
        (STATUS_SCHEDULED, "已排期"),
        (STATUS_PLAYED, "已播放"),
        (STATUS_AI_REJECTED, "初审未通过"),
        (STATUS_REJECTED, "审核未通过"),
        (STATUS_WITHDRAWN, "已撤回"),
        (STATUS_INVALID, "链接失效"),
    ]
    #: 「同一时间只能有一首」的待播 / 已排期状态（待审阶段可同时多首）。
    POOL_STATUSES = (STATUS_APPROVED, STATUS_SCHEDULED)
    #: 仍在流程中（未结束）的状态；去重与「已撤回恢复」等按它判定。
    ACTIVE_STATUSES = (STATUS_AI_PENDING, STATUS_MANUAL_PENDING) + POOL_STATUSES

    PLATFORM_NETEASE = "netease"
    PLATFORM_QQ = "qq"
    PLATFORM_KUGOU = "kugou"
    PLATFORM_OTHER = "other"
    PLATFORM_CHOICES = [
        (PLATFORM_NETEASE, "网易云音乐"),
        (PLATFORM_QQ, "QQ 音乐"),
        (PLATFORM_KUGOU, "酷狗音乐"),
        (PLATFORM_OTHER, "其他"),
    ]

    season = models.ForeignKey(
        SongSeason, verbose_name="学期", on_delete=models.CASCADE, related_name="submissions",
    )
    student = models.ForeignKey(
        SongStudent, verbose_name="学生", on_delete=models.CASCADE, related_name="submissions",
    )
    title = models.CharField("歌名", max_length=120)
    artist = models.CharField("演唱者", max_length=120)
    platform = models.CharField("平台", max_length=12, choices=PLATFORM_CHOICES, default=PLATFORM_NETEASE)
    url = models.CharField("单曲链接", max_length=500)
    #: 归一化曲目键 ``平台:曲目ID``；同曲去重的主键。
    url_key = models.CharField("曲目键", max_length=120, db_index=True)
    title_norm = models.CharField("歌名归一化", max_length=120, blank=True, default="")
    artist_norm = models.CharField("演唱者归一化", max_length=120, blank=True, default="")
    status = models.CharField(
        "状态", max_length=16, choices=STATUS_CHOICES, default=STATUS_AI_PENDING,
    )
    #: 平台曲目页元数据快照（交叉验证）：source / status(matched|unavailable) /
    #: title / artist / album / duration_ms / reason / checked_at。学生填写的
    #: title/artist 与它归一化后必须一致，否则投稿在落库前就被打回。
    meta_snapshot = models.JSONField("平台元数据快照", default=dict, blank=True)
    ai_verdict = models.JSONField("AI 判定快照", default=dict, blank=True)
    ai_comment = models.CharField("AI 理由", max_length=500, blank=True, default="")
    ai_confidence = models.FloatField("AI 置信度", null=True, blank=True)
    ai_queued_at = models.DateTimeField("本轮 AI 初审入队时间", null=True, blank=True)
    ai_checked_at = models.DateTimeField("AI 审核时间", null=True, blank=True)
    review_note = models.CharField("人工审核理由", max_length=500, blank=True, default="")
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="审核人", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="song_submissions_reviewed",
    )
    reviewed_at = models.DateTimeField("人工审核时间", null=True, blank=True)
    #: AI 打回后申请人工复核（每首一次）。
    appeal_requested = models.BooleanField("已申请人工复核", default=False)
    #: 最近一次可恢复操作的前置状态（目前是撤回）；管理端恢复投稿用。
    undo_state = models.JSONField("可恢复状态", default=dict, blank=True)
    created_at = models.DateTimeField("提交时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)
    played_at = models.DateTimeField("播放时间", null=True, blank=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌投稿"
        verbose_name_plural = "跑操点歌投稿"
        ordering = ["-created_at", "-id"]
        constraints = [
            # 待审阶段可同时多首；待播池 / 已排期仍每人同时最多一首（DB 兜底，不靠视图自觉）。
            models.UniqueConstraint(
                fields=["student"],
                condition=Q(status__in=["approved", "scheduled"]),
                name="songrequest_one_pooled_submission",
            ),
        ]
        indexes = [
            models.Index(fields=["season", "status"], name="songreq_season_status_idx"),
            models.Index(fields=["season", "title_norm", "artist_norm"], name="songreq_title_artist_idx"),
            models.Index(fields=["season", "url_key"], name="songreq_url_key_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.title} - {self.artist}（{self.get_status_display()}）"  # type: ignore[attr-defined]

    @property
    def is_active(self) -> bool:
        return self.status in self.ACTIVE_STATUSES


class SongWeek(models.Model):
    """周计划：每个年级每周恰好一个名额（grade_order 决定本周谁先播）。"""

    season = models.ForeignKey(
        SongSeason, verbose_name="学期", on_delete=models.CASCADE, related_name="weeks",
    )
    iso_year = models.PositiveSmallIntegerField("ISO 年")
    iso_week = models.PositiveSmallIntegerField("ISO 周")
    #: 本周年级顺序（SongGrade id 列表）；每周轮转，保证不同星期几都轮到。
    grade_order = models.JSONField("年级顺序", default=list, blank=True)
    #: 周报（本周入选名单）发给管理员的时刻；NULL = 还没发。周结束后惰性发送一次。
    report_sent_at = models.DateTimeField("周报发送时间", null=True, blank=True)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌周计划"
        verbose_name_plural = "跑操点歌周计划"
        ordering = ["-iso_year", "-iso_week"]
        constraints = [
            models.UniqueConstraint(
                fields=["season", "iso_year", "iso_week"], name="songrequest_unique_week",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.season.name} · {self.iso_year}-W{self.iso_week:02d}"


class SongDayStop(models.Model):
    """停跑日：当天不再排任何新歌；「本日继续播放」删除记录后重新排期。"""

    season = models.ForeignKey(
        SongSeason, verbose_name="学期", on_delete=models.CASCADE, related_name="day_stops",
    )
    date = models.DateField("停跑日期")
    stopped_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="操作人", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="song_day_stops",
    )
    created_at = models.DateTimeField("记录时间", auto_now_add=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌停跑日"
        verbose_name_plural = "跑操点歌停跑日"
        ordering = ["-date", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["season", "date"], name="songrequest_unique_day_stop",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.season.name} · {self.date} 停跑"


class SongDraw(models.Model):
    """抽取记录：周名额 + 班级 + 歌曲 + 广播操作状态。"""

    STATUS_PENDING = "pending"
    STATUS_SCHEDULED = "scheduled"
    STATUS_DEFERRED = "deferred"
    STATUS_PLAYED = "played"
    STATUS_INVALID = "invalid"
    STATUS_VACANT = "vacant"
    STATUS_CHOICES = [
        (STATUS_PENDING, "待排期"),
        (STATUS_SCHEDULED, "已排期"),
        (STATUS_DEFERRED, "顺延"),
        (STATUS_PLAYED, "已播放"),
        (STATUS_INVALID, "链接失效"),
        (STATUS_VACANT, "无候选"),
    ]

    week = models.ForeignKey(
        SongWeek, verbose_name="周计划", on_delete=models.CASCADE, related_name="draws",
    )
    grade = models.ForeignKey(
        SongGrade, verbose_name="年级", on_delete=models.PROTECT, related_name="draws",
    )
    klass = models.ForeignKey(
        SongClass, verbose_name="班级", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="draws",
    )
    submission = models.ForeignKey(
        SongSubmission, verbose_name="歌曲", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="draws",
    )
    slot_index = models.PositiveSmallIntegerField("周内序号", default=1)
    scheduled_date = models.DateField("排期日期", null=True, blank=True)
    status = models.CharField("状态", max_length=12, choices=STATUS_CHOICES, default=STATUS_PENDING)
    #: 候选 ID 快照（审计：当时池子里有哪些歌）。
    pool_snapshot = models.JSONField("候选快照", default=list, blank=True)
    #: 从哪一天顺延过来的（停跑 / 节假日）。
    deferred_from = models.DateField("原排期日期", null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="操作人", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="song_draws_decided",
    )
    decided_at = models.DateTimeField("操作时间", null=True, blank=True)
    note = models.CharField("备注", max_length=300, blank=True, default="")
    #: 最近一次可撤销操作的前置状态（失效 / 重抽）；不解析审计日志。
    undo_state = models.JSONField("可撤销状态", default=dict, blank=True)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌抽取记录"
        verbose_name_plural = "跑操点歌抽取记录"
        ordering = ["week__iso_year", "week__iso_week", "slot_index"]
        constraints = [
            models.UniqueConstraint(fields=["week", "grade"], name="songrequest_one_slot_per_grade"),
        ]
        indexes = [
            models.Index(fields=["week", "scheduled_date"], name="songreq_draw_date_idx"),
            models.Index(fields=["week", "status"], name="songreq_draw_status_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.grade.label} · {self.scheduled_date or '待排期'}（{self.get_status_display()}）"  # type: ignore[attr-defined]


class SongQueueItem(models.Model):
    """待播队列条目（水位 K 自动补水 + 年级轮转 + 原位补位）。

    取代旧「每周每级一个名额（SongDraw / SongWeek）」的周排期模型：
    - ``position`` 队列序号：队尾追加取 ``max(position) + 1``；原位补位的新条目
      继承被替换条目的 ``position``（旧条目状态变为 invalid / withdrawn /
      replaced / rejected 保留为历史，``replaces`` 指向它，补位链完整可查）；
    - 同一学期同一 ``position`` 至多只能有一条 ``queued``（部分唯一约束兜底）；
    - 班级「有效次数」= 该班 ``status ∈ {queued, played}`` 的条目数（实时算，
      不再有轮次 / 游标 / 待补播这些状态字段）。
    """

    STATUS_QUEUED = "queued"
    STATUS_PLAYED = "played"
    STATUS_INVALID = "invalid"
    STATUS_WITHDRAWN = "withdrawn"
    STATUS_REPLACED = "replaced"
    STATUS_REJECTED = "rejected"
    STATUS_CHOICES = [
        (STATUS_QUEUED, "待播"),
        (STATUS_PLAYED, "已播放"),
        (STATUS_INVALID, "链接失效"),
        (STATUS_WITHDRAWN, "学生撤回"),
        (STATUS_REPLACED, "已替换"),
        (STATUS_REJECTED, "审核不通过"),
    ]
    #: 计入班级「有效次数」的状态。
    EFFECTIVE_STATUSES = (STATUS_QUEUED, STATUS_PLAYED)

    season = models.ForeignKey(
        SongSeason, verbose_name="学期", on_delete=models.CASCADE, related_name="queue_items",
    )
    position = models.PositiveIntegerField("队列位置")
    grade = models.ForeignKey(
        SongGrade, verbose_name="年级", on_delete=models.PROTECT, related_name="queue_items",
    )
    klass = models.ForeignKey(
        SongClass, verbose_name="班级", null=True, blank=True,
        on_delete=models.PROTECT, related_name="queue_items",
    )
    submission = models.ForeignKey(
        SongSubmission, verbose_name="歌曲", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="queue_items",
    )
    status = models.CharField(
        "状态", max_length=12, choices=STATUS_CHOICES, default=STATUS_QUEUED,
    )
    #: 原位补位：本条目替换掉的那一条（原条目保留为 invalid/withdrawn/replaced）。
    replaces = models.ForeignKey(
        "self", verbose_name="替换自", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="replacements",
    )
    class ReplacementReason(models.TextChoices):
        REDRAW = "redraw", "教师重抽"
        INVALID = "invalid", "链接失效"
        WITHDRAWN = "withdrawn", "学生撤回"
        REJECTED = "rejected", "审核不通过"
        CLASS_CHANGED = "class_changed", "学生改班"
        STRUCTURE_CHANGED = "structure_changed", "年级或班级停用"

    replacement_reason = models.CharField(
        "替换原因", max_length=20, choices=ReplacementReason.choices, blank=True, default="",
    )
    legacy_draw = models.OneToOneField(
        "SongDraw", verbose_name="原排期记录", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="queue_item",
    )
    played_at = models.DateTimeField("播放时间", null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="操作人", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="song_queue_decided",
    )
    decided_at = models.DateTimeField("操作时间", null=True, blank=True)
    note = models.CharField("备注", max_length=300, blank=True, default="")
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌队列条目"
        verbose_name_plural = "跑操点歌队列条目"
        ordering = ["position", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["season", "position"],
                condition=Q(status__in=["queued", "played"]),
                name="songrequest_one_effective_pos",
            ),
            models.UniqueConstraint(
                fields=["submission"],
                condition=Q(status__in=["queued", "played"], submission__isnull=False),
                name="songrequest_one_effective_song",
            ),
        ]
        indexes = [
            models.Index(fields=["season", "status", "position"], name="songreq_queue_pos_idx"),
        ]

    def __str__(self) -> str:
        return f"#{self.position} {self.grade.label}（{self.get_status_display()}）"  # type: ignore[attr-defined]


class SongQueueExport(models.Model):
    """管理员导出「待播歌单」时留下的快照。

    判断「要不要提醒重新导出」只看**还没播的那段前缀**：快照里的歌曲按播放
    情况剔除已播的，再与当前队列前 N 条 queued 的歌曲 ID 序列比较 —— 队尾
    自动补水追加的新歌在比较范围之外，不会误报。
    """

    class Kind(models.TextChoices):
        MANUAL = "manual", "人工导出"
        AUTOMATIC = "automatic", "自动快照"

    kind = models.CharField("快照来源", max_length=12, choices=Kind.choices, default=Kind.MANUAL)
    season = models.ForeignKey(
        SongSeason, verbose_name="学期", on_delete=models.CASCADE, related_name="queue_exports",
    )
    #: 导出那一刻队列里所有 queued 条目的歌曲 ID 有序列表。
    submission_ids = models.JSONField("导出快照（歌曲 ID 有序）", default=list, blank=True)
    exported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="导出人", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="song_queue_exports",
    )
    exported_at = models.DateTimeField("导出时间", auto_now_add=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌待播歌单导出快照"
        verbose_name_plural = "跑操点歌待播歌单导出快照"
        ordering = ["-exported_at", "-id"]

    def __str__(self) -> str:
        return f"{self.season.name} · {self.exported_at:%Y-%m-%d %H:%M}"


class SongWeekReport(models.Model):
    """队列模型的周报发送记录：每学期每 ISO 周至多一条（幂等标记）。"""

    season = models.ForeignKey(
        SongSeason, verbose_name="学期", on_delete=models.CASCADE, related_name="week_reports",
    )
    iso_year = models.PositiveSmallIntegerField("ISO 年")
    iso_week = models.PositiveSmallIntegerField("ISO 周")
    sent_at = models.DateTimeField("发送时间", null=True, blank=True)
    snapshot = models.JSONField("已发送周报", default=dict, blank=True)
    corrections = models.JSONField("发送后更正", default=list, blank=True)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌周报记录"
        verbose_name_plural = "跑操点歌周报记录"
        ordering = ["-iso_year", "-iso_week"]
        constraints = [
            models.UniqueConstraint(
                fields=["season", "iso_year", "iso_week"],
                name="songrequest_unique_week_report",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.season.name} · {self.iso_year}-W{self.iso_week:02d}"


class SongAIConfig(models.Model):
    """AI 连接配置：全局单例（连接参数跨学期复用）。

    ``api_key`` 写后不可读：管理端 GET 只回 ``api_key_set`` 布尔，绝不回显
    明文。只在 Django 后台配置；教师端只读显示是否启用。
    """

    base_url = models.CharField("Base URL（OpenAI 兼容，含 /v1）", max_length=256, blank=True, default="")
    api_key = models.CharField("API Key", max_length=512, blank=True, default="")
    model = models.CharField("模型 ID", max_length=128, blank=True, default="")
    extra_headers = models.JSONField("自定义请求头", default=dict, blank=True)
    timeout_seconds = models.PositiveSmallIntegerField("单次调用超时（秒）", default=20)
    temperature = models.DecimalField(
        "温度", max_digits=3, decimal_places=1, default=Decimal("0.0"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("2"))],
    )
    prompt_prefix = models.TextField("前置提示词", blank=True, default="")
    enabled = models.BooleanField("启用 AI 审核", default=False)
    # ── 联网搜索（AI 审核 agent 工具）────────────────────────────────
    search_provider = models.CharField(
        "联网搜索服务", max_length=16, choices=SEARCH_PROVIDER_CHOICES, blank=True, default="",
        help_text="留空 = 不挂载联网搜索工具；预设走 common.ai_search。",
    )
    #: 写后不可读（同 api_key）：管理端只回 search_api_key_set。
    search_api_key = models.CharField("搜索 API Key", max_length=256, blank=True, default="")
    search_base_url = models.CharField(
        "搜索 Base URL", max_length=255, blank=True, default="",
        help_text="仅 SearXNG 必填；其余预设留空即用预设地址。",
    )
    search_max_results = models.PositiveSmallIntegerField(
        "单次搜索返回条数", default=5,
        validators=[MinValueValidator(1), MaxValueValidator(SEARCH_MAX_RESULTS_CAP)],
    )
    agent_max_steps = models.PositiveSmallIntegerField(
        "审核 Agent 最大轮数", default=6,
        validators=[MinValueValidator(2), MaxValueValidator(12)],
    )
    #: 单例哨兵：约束保证最多一行，避免并发首次保存生成两行互相覆盖。
    singleton = models.BooleanField("单例", default=True, editable=False)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌 AI 审核配置"
        verbose_name_plural = "跑操点歌 AI 审核配置"
        constraints = [
            models.UniqueConstraint(
                fields=["singleton"],
                condition=Q(singleton=True),
                name="songrequest_ai_config_singleton",
            ),
        ]

    def __str__(self) -> str:
        return "跑操点歌 AI 审核配置"

    @classmethod
    def load(cls):
        """取单例（无则 None——未配置 = AI 关闭，投稿直接转人工）。"""
        return cls.objects.order_by("pk").first()

    @property
    def ready(self) -> bool:
        """AI 可用：启用 + base_url + model 齐备（api_key 允许空）。"""
        return bool(self.enabled and self.base_url.strip() and self.model.strip())


class SongConfigSnapshot(models.Model):
    """学期 / AI 配置保存前的快照，用于「撤销上次保存」。"""

    KIND_SEASON = "season"
    KIND_AI = "ai"
    KIND_CHOICES = [(KIND_SEASON, "学期配置"), (KIND_AI, "AI 配置")]

    kind = models.CharField("类型", max_length=12, choices=KIND_CHOICES)
    season = models.ForeignKey(
        SongSeason, verbose_name="学期", null=True, blank=True,
        on_delete=models.CASCADE, related_name="config_snapshots",
    )
    payload = models.JSONField("快照内容", default=dict, blank=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="操作人", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="song_config_snapshots",
    )
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌配置快照"
        verbose_name_plural = "跑操点歌配置快照"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["season", "kind"], name="songreq_snapshot_season_idx"),
            models.Index(fields=["kind", "created_at"], name="songreq_snapshot_kind_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} · {self.created_at:%Y-%m-%d %H:%M}"


class SongAuditLog(models.Model):
    """审核 / 重抽 / 广播操作审计（只增不改）。"""

    season = models.ForeignKey(
        SongSeason, verbose_name="学期", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="audit_logs",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="操作人", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="song_audit_logs",
    )
    action = models.CharField("动作", max_length=32)
    target_type = models.CharField("对象类型", max_length=32, blank=True, default="")
    target_id = models.PositiveIntegerField("对象 ID", null=True, blank=True)
    detail = models.JSONField("详情", default=dict, blank=True)
    created_at = models.DateTimeField("时间", auto_now_add=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌审计"
        verbose_name_plural = "跑操点歌审计"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["season", "action"], name="songreq_audit_action_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.action} · {self.created_at:%Y-%m-%d %H:%M}"


class SongDayAttempt(models.Model):
    """当天已尝试抽取、但确实没有任何可播歌曲的记录（「无候选」状态）。

    无候选不再落成一条 ``scheduled_date=当天`` 的 vacant 行（那样会占住当天，
    缺的名额也逃不掉）。ensure_day 会先扫完所有可排名额，一个都没抽出歌才写
    这条 —— 同一天重复打开只返回空、不重抽；下一个跑操日重新评估。
    """

    season = models.ForeignKey(
        SongSeason, verbose_name="学期", on_delete=models.CASCADE, related_name="day_attempts",
    )
    date = models.DateField("日期")
    created_at = models.DateTimeField("时间", auto_now_add=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌当天无候选"
        verbose_name_plural = "跑操点歌当天无候选"
        constraints = [
            models.UniqueConstraint(
                fields=["season", "date"], name="songrequest_day_attempt_unique",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.season.name} · {self.date} 无可播歌曲"


class SongNextWeekExport(models.Model):
    """次周准备歌单的导出版本记录（用于提示「已导出后清单有变化」）。

    导出时把当前下周排期的内容指纹存下来；广播台/管理台每次对比当前指纹，
    不一致就提示「次周歌单已变化，请重新导出／补齐文件」。
    """

    season = models.ForeignKey(
        SongSeason, verbose_name="学期", on_delete=models.CASCADE, related_name="next_week_exports",
    )
    iso_year = models.PositiveSmallIntegerField("ISO 年")
    iso_week = models.PositiveSmallIntegerField("ISO 周")
    fingerprint = models.CharField("清单指纹", max_length=64)
    exported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="导出人", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="song_next_week_exports",
    )
    exported_at = models.DateTimeField("导出时间", auto_now_add=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌次周歌单导出记录"
        verbose_name_plural = "跑操点歌次周歌单导出记录"
        constraints = [
            models.UniqueConstraint(
                fields=["season", "iso_year", "iso_week"],
                name="songrequest_next_week_export_unique",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.season.name} · {self.iso_year}-W{self.iso_week:02d}"


class SongQuotaAdjustment(models.Model):
    """投稿额度的自动调整流水（链接失效退还 / 撤销失效恢复）。

    「链接失效 → 自动退还投稿次数」必须幂等：同一首投稿重复点、并发点都只退
    一次。这里用**流水余额**判定——累计退还额 > 累计恢复额 才算「已退未还」，
    退过就不再退；撤销失效把额度补回后，再次失效可以再退一次。

    判定与扣减都在事务里、锁学生行；流水只是账本与审计依据。
    """

    KIND_REFUND = "refund"
    KIND_RESTORE = "restore"
    KIND_CHOICES = [
        (KIND_REFUND, "失效退还"),
        (KIND_RESTORE, "撤销失效恢复"),
    ]

    submission = models.ForeignKey(
        SongSubmission, verbose_name="投稿", on_delete=models.CASCADE,
        related_name="quota_adjustments",
    )
    student = models.ForeignKey(
        SongStudent, verbose_name="学生", on_delete=models.CASCADE,
        related_name="quota_adjustments",
    )
    kind = models.CharField("类型", max_length=12, choices=KIND_CHOICES)
    submit_delta = models.PositiveSmallIntegerField("累计次数变动", default=0)
    day_delta = models.PositiveSmallIntegerField("当日次数变动", default=0)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="操作人", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="song_quota_adjustments",
    )
    note = models.CharField("备注", max_length=300, blank=True, default="")
    created_at = models.DateTimeField("时间", auto_now_add=True)

    class Meta:
        app_label = "events"
        verbose_name = "跑操点歌额度调整"
        verbose_name_plural = "跑操点歌额度调整"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["submission", "kind"], name="songreq_quota_adj_sub_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} · 投稿 #{self.submission_id}"  # type: ignore[attr-defined]
