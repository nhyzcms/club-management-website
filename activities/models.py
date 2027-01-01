"""活动模型（ADR 0007 / 0011 / 0014）：活动独立于申报，分众议 / 征集 / 展示 / 调研。

与申报(proposals)分离——申报退化为纯反馈容器。状态机与守卫集中在 lifecycle.py
（遵循 ADR 0003），此处只给 DB 枚举与字段。

问卷 Schema 与作答是独立模型（``Questionnaire`` / ``QuestionnaireResponse``）；
调研活动以外键指向问卷，门户调研页与加入页只作投影入口。

命名说明（2026-11 定）：本 app 承载的四种形态（众议 / 征集 / 展示 / 调研）在
**用户可见中文里统称「活动」**。2026-10 曾把它们改叫「互动」、把带时间窗的
events 叫「活动」；该改名已撤销——events 通用模块下线，只保留明信片互寄用的
``Event`` 壳，中文文案统一写「活动」。代码层保留 ``Activity`` / ``activities`` /
``/activities/`` 与 DB 元数据里的旧中文（``verbose_name`` 等）不作改动
（全站引用太多，收益为零、风险极高）。
"""
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models


def default_survey_schema():
    """调研默认 Schema：一页空问卷（形状与 recruitment.default_schema 相同，内容为空）。"""
    return {
        "title": "",
        "pages": [{"name": "page1", "elements": []}],
    }


def default_join_schema():
    """自我介绍问卷默认 Schema（与历史 recruitment.default_schema 同形）。"""
    return {
        "title": "自我介绍问卷",
        "pages": [
            {
                "name": "page1",
                "elements": [
                    {
                        "type": "radiogroup",
                        "name": "grade",
                        "title": "年级",
                        "isRequired": True,
                        "choices": ["高一", "高二", "高三"],
                    },
                    {
                        "type": "checkbox",
                        "name": "skills",
                        "title": "擅长方向（可多选）",
                        "choices": ["摄影", "剪辑", "平面设计", "撰稿"],
                    },
                    {
                        "type": "dropdown",
                        "name": "source",
                        "title": "你如何得知本社团？",
                        "choices": ["同学介绍", "海报", "其他"],
                    },
                    {
                        "type": "text",
                        "name": "other_source",
                        "title": "其他来源",
                        "visibleIf": "{source} = '其他'",
                    },
                    {
                        "type": "comment",
                        "name": "intro",
                        "title": "自我介绍",
                        "isRequired": True,
                    },
                ],
            }
        ],
        "triggers": [
            {
                "type": "skip",
                "expression": "{grade} = '高三'",
                "gotoName": "intro",
            }
        ],
    }


class Questionnaire(models.Model):
    """问卷：独立于活动窗口的 SurveyJS Schema。调研活动外键指向一份；加入为 kind=join 单例。"""

    KIND_SURVEY = "survey"
    KIND_JOIN = "join"
    KIND_CHOICES = [
        (KIND_SURVEY, "调研"),
        (KIND_JOIN, "自我介绍"),
    ]

    kind = models.CharField("用途", max_length=12, choices=KIND_CHOICES)
    # schema["title"] 的冗余。JSONField 里的值在 SQL 层没法建索引、没法排序，
    # admin 列表要按标题搜索就必须落到真实列上。每次 save() 从 schema 重算，
    # 调用方不需要（也不应该）手动维护。
    title = models.CharField("标题", max_length=200, blank=True, default="")
    schema = models.JSONField("问卷 Schema", default=default_survey_schema)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "问卷"
        verbose_name_plural = "问卷"
        ordering = ["-updated_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["kind"],
                condition=models.Q(kind="join"),
                name="unique_join_questionnaire",
            ),
        ]

    def save(self, *args, **kwargs):
        # title 是派生值：始终以 schema["title"] 为准，避免两处不一致。
        self.title = ((self.schema or {}).get("title") or "")[:200]
        super().save(*args, **kwargs)

    def __str__(self):
        label = self.get_kind_display()  # type: ignore[attr-defined]
        return f"{label}: {self.title}" if self.title else label

    @classmethod
    def get_join(cls):
        obj, _ = cls.objects.get_or_create(
            kind=cls.KIND_JOIN,
            defaults={"schema": default_join_schema()},
        )
        return obj


class QuestionnaireResponse(models.Model):
    """问卷结果：一份问卷上的一次提交。已登录一人可多行（次数上限由各通道逻辑控制，
    如加入问卷 ≤5 次、调研 1 次）；访客按设备标识。"""

    questionnaire = models.ForeignKey(
        Questionnaire, on_delete=models.CASCADE,
        related_name="responses", verbose_name="问卷",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="questionnaire_responses", verbose_name="作答者",
    )
    device_id = models.CharField("设备标识", max_length=36, blank=True, default="")
    # 调研「一人一份 / 一设备一份」的 DB 级判重键（审计 M-2）。
    # 仅 ``activities.respond`` 写：``q{问卷id}:u{user_id}`` / ``q{问卷id}:d{device_id}``。
    # 加入问卷允许 5 次、历史行未回填 → 留空；多个 NULL 不受唯一约束限制。
    dedupe_key = models.CharField(
        "判重键", max_length=80, null=True, blank=True, unique=True,
    )
    answers = models.JSONField("作答", default=dict)
    # 作答时的问卷 Schema 快照（2026-10）。
    # ``Questionnaire.schema`` 是可编辑的 JSON：改题（改名 / 删题 / 改选项）之后，
    # 历史作答若按新 schema 解释就会错位——统计对不上、已删题目凭空消失、且无痕。
    # 快照让每条作答永远能被「它当时看到的题目」解释。历史行留空 dict，
    # 读取侧回退到当前 schema（与旧行为一致）。
    schema_snapshot = models.JSONField("作答时的问卷快照", default=dict, blank=True)
    submitted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "问卷结果"
        verbose_name_plural = "问卷结果"
        ordering = ["-submitted_at"]
        indexes = [
            models.Index(
                fields=["questionnaire", "user"],
                name="qresp_questionnaire_user_idx",
            ),
            models.Index(
                fields=["questionnaire", "device_id"],
                name="qresp_questionnaire_dev_idx",
            ),
        ]

    def save(self, *args, **kwargs):
        """新建时自动快照当前 schema。

        放在 model 层而不是两处调用点（``activities/views.py`` 的 ``respond``
        与 ``recruitment/views.py`` 的 ``create``），是为了让**任何**写路径都被覆盖
        ——admin、shell、未来的新入口都不必记得手动传快照。只在新建时写，
        不覆盖调用方显式给出的值。
        """
        if self._state.adding and not self.schema_snapshot and self.questionnaire_id:
            self.schema_snapshot = self.questionnaire.schema
        super().save(*args, **kwargs)

    def __str__(self):
        who = self.user_id if self.user_id else (self.device_id or "guest")
        return f"{who} -> {self.questionnaire_id}"  # type: ignore


class SurveyUpload(models.Model):
    """问卷文件题上传台账（审计 #271）。

    该端点是全站唯一「匿名可传、且不建任何归属记录」的写入口。没有台账时，
    配额无从计算、滥用无从溯源、孤儿文件无从回收——只能靠删目录清空。

    文件仍在 ``MEDIA_ROOT/survey_uploads/``，本表只记元数据：视图每次落盘写一行，
    配额按 24h 内 ``size`` 求和，清理命令按「是否被某条作答引用」判断孤儿。
    """

    path = models.CharField("存储路径", max_length=500, unique=True)
    owner_ip = models.GenericIPAddressField("上传 IP", null=True, blank=True)
    device_id = models.CharField("设备标识", max_length=64, blank=True, default="")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="survey_uploads", verbose_name="上传者",
    )
    size = models.PositiveBigIntegerField("字节数")
    sha256 = models.CharField("内容摘要", max_length=64, blank=True, default="")
    created_at = models.DateTimeField("上传时间", auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "问卷附件上传"
        verbose_name_plural = "问卷附件上传"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["created_at"], name="survey_upload_created_idx"),
        ]

    def __str__(self):
        return f"{self.path} ({self.size}B)"


class Activity(models.Model):
    """活动：发起人对全社团开放的协作事项，四类型之一。"""

    TYPE_CHOICES = [
        ("deliberation", "众议"),
        ("collection", "征集"),
        ("exhibition", "展示"),
        ("survey", "调研"),
    ]
    # 受众：public=游客可参与；members=须登录 + 任一认证；real_name=须登录 + 实名认证
    # （manual 通道 approved 未过期）；member_only=须绑定社员名册（毕业 / 退社也算，
    # 2026-11 口径）。众议 / 征集 / 展示 / 调研通用。
    AUDIENCE_CHOICES = [
        ("public", "公开"),
        ("members", "需要认证"),
        ("real_name", "需要实名认证"),
        ("member_only", "仅社员"),
    ]
    # 状态语义随类型而异（状态机见 lifecycle.py）：
    #   排期：scheduled（待开始，start_at 之前）→ 到点开放
    #   众议 / 调研：open（投票中 / 征答中）→ closed（已截止）
    #   征集：collecting（收件中）→ reviewing（复审中）→ archived（已归档）
    STATUS_CHOICES = [
        ("scheduled", "待开始"),
        ("open", "进行中"),
        ("closed", "已结束"),
        ("collecting", "收件中"),
        ("reviewing", "复审中"),
        ("archived", "已归档"),
    ]

    type = models.CharField("类型", max_length=12, choices=TYPE_CHOICES)
    status = models.CharField("状态", max_length=12, choices=STATUS_CHOICES)
    title = models.CharField("标题", max_length=200)
    body = models.TextField("正文（HTML）", blank=True, default="")

    creator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="created_activities", verbose_name="发起人",
    )

    # 开始时间（可选）：设了未来时间则创建后处于 scheduled，到点自动开放；不填则创建即开放。
    start_at = models.DateTimeField("开始时间", null=True, blank=True)
    # 窗口截止时间：众议=投票截止、征集=收件截止。到点由 lifecycle 惰性流转。
    end_at = models.DateTimeField("截止时间", null=True, blank=True)
    # 长期活动：不设截止期限，``end_at`` 恒为 None，永不被 lifecycle 惰性结算；
    # 只能由发起人 / 持 activities.manage_activity 者手动「结束」（close 动作）终结。
    # 与 end_at 的关系是「要么有截止，要么长期」——序列化器保证 is_permanent=True 时 end_at=None。
    is_permanent = models.BooleanField("长期有效（不设截止）", default=False)

    # 众议专属：每人最多选几项（K）；K=1 即一人一票。征集忽略此字段。
    max_choices_per_voter = models.PositiveIntegerField("每人最多选几项", default=1)

    # 众议专属：秘密投票（默认公开）。秘密下仅聚合计数可见，个人明细仅超管可见。
    is_secret_ballot = models.BooleanField("秘密投票", default=False)

    # 征集专属配置（提交时校验）：
    #   allowed_extensions 空=不限（除全局禁用后缀）；逗号分隔，如 ".jpg,.png,.pdf"
    #   max_file_size null=用站点策略同步上传上限
    #   max_files_per_submission 单个作品的文件数上限
    #   max_submissions null=不限（设了则满额自动 collecting→reviewing）
    allowed_extensions = models.TextField("允许后缀（逗号分隔）", blank=True, default="")
    max_file_size = models.BigIntegerField("单文件大小上限（字节）", null=True, blank=True)
    max_files_per_submission = models.PositiveIntegerField("单作品文件数上限", default=5)
    max_submissions = models.PositiveIntegerField("最大征集数量", null=True, blank=True)

    # 征集专属：是否需要复审。True（默认）= 收集→复审→归档，仅录用作品公开；
    # False = 收集→归档（跳过复审），作品提交即公开。
    review_enabled = models.BooleanField("需要复审", default=True)

    # 展示专属：是否启用活动级投票（复用众议机制：每展品一选项 + 1..K）。
    # True = 创建时为每展品建 VoteOption，成员可对展品投票；False（默认）= 纯陈列，
    # 不建选项，仅赞/踩（ExhibitRating）。创建后不可改。
    voting_enabled = models.BooleanField("启用投票", default=False)

    # 受众：调研=作答资格；众议/展示=投票资格；征集=投稿资格。
    # 创建后不可改（与展示 voting_enabled 同思路）。
    audience = models.CharField(
        "受众", max_length=12, choices=AUDIENCE_CHOICES, default="members",
    )
    # 调研专属：指向独立问卷。其他类型为空。
    # **删除活动不会删除问卷**（2026-10 起）：问卷与作答是历史资产，
    # 活动只是它的一个入口。删活动后问卷变「孤儿」（无 activity 引用但保留作答），
    # 由后台「孤儿问卷」筛选可见、人工处置——绝不连带删除作答。
    questionnaire = models.OneToOneField(
        Questionnaire, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="survey_activity", verbose_name="问卷",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "互动"
        verbose_name_plural = "互动"
        ordering = ["-created_at"]
        permissions = [
            ("review_collection", "可复审征集作品"),
            ("manage_activity", "可管理任意互动"),
        ]
        constraints = [
            # 长期活动与截止时间互斥（2026-10 补 DB 层兜底）：
            # 此前只有 clean() + 序列化器拦，admin / shell / 未来的写路径都能绕过，
            # 一旦落进「长期但又有 end_at」的行，lifecycle 的惰性结算与 is_permanent
            # 语义就会互相打架（到底算不算结束？）。
            models.CheckConstraint(
                condition=models.Q(is_permanent=False) | models.Q(end_at__isnull=True),
                name="activity_permanent_has_no_end_at",
                violation_error_message="长期活动不能设截止时间；请清空截止时间或取消「长期有效」。",
            ),
        ]

    def __str__(self):
        return f"{self.get_type_display()}: {self.title}" # type: ignore

    @property
    def schema(self):
        """门户投影：调研读关联问卷 Schema；无问卷时给默认空表。"""
        if self.questionnaire_id:
            return self.questionnaire.schema
        return default_survey_schema()

    @schema.setter
    def schema(self, value):
        if not self.questionnaire_id:
            return
        self.questionnaire.schema = value
        self.questionnaire.save(update_fields=["schema", "updated_at"])

    def clean(self):
        """长期活动与截止时间互斥（admin / ModelForm 路径的安全网；API 侧由序列化器先拦）。"""
        super().clean()
        if self.is_permanent and self.end_at is not None:
            raise ValidationError(
                {"end_at": "长期活动不能设截止时间；请清空截止时间或取消「长期有效」"}
            )

    def save(self, *args, **kwargs):
        # B8（2026-10-31）：这里原来会为 survey 类型顺手建一份 Questionnaire。
        # model 层做跨表创建有三个问题：admin / shell 里建活动会意外多出一份问卷、
        # 事务边界说不清、而且「建活动」和「建问卷」是两件事，只是恰好一起发生。
        # 现在由 activities/serializers.py 的 create() 显式创建。
        super().save(*args, **kwargs)


class VoteOption(models.Model):
    """众议的投票选项（发起人创建时定义，开放即锁定）。"""

    activity = models.ForeignKey(
        Activity, on_delete=models.CASCADE,
        related_name="options", verbose_name="互动",
    )
    text = models.CharField("选项文本", max_length=200)
    order = models.PositiveIntegerField("顺序", default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "投票选项"
        verbose_name_plural = "投票选项"
        ordering = ["order", "id"]

    def __str__(self):
        return f"{self.activity_id}:{self.text}" # type: ignore


class Ballot(models.Model):
    """一次投票中的一张选票（一经投出不可改）。

    登录用户一人一张（voter）；公开受众的游客按设备标识一张（device_id），
    并记录 IP（voter_ip）备查。具体选择（选了哪些选项）见 BallotSelection。
    秘密投票下 voter 仅超管可见（序列化层裁剪），DB 仍记录以强制一人一张 + 防重复。
    """

    activity = models.ForeignKey(
        Activity, on_delete=models.CASCADE,
        related_name="ballots", verbose_name="互动",
    )
    voter = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="activity_ballots", verbose_name="投票人",
        null=True, blank=True,  # 公开受众的游客票为空
    )
    voter_ip = models.GenericIPAddressField("游客IP", null=True, blank=True)
    device_id = models.CharField("设备标识", max_length=36, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "选票"
        verbose_name_plural = "选票"
        unique_together = ["activity", "voter"]
        constraints = [
            models.UniqueConstraint(
                fields=["activity", "device_id"],
                condition=models.Q(voter__isnull=True) & ~models.Q(device_id=""),
                name="unique_ballot_per_device",
            ),
        ]
        ordering = ["created_at"]

    def __str__(self):
        who = self.voter_id if self.voter_id else "游客"
        return f"{who} -> {self.activity_id}" # type: ignore


class BallotSelection(models.Model):
    """选票上勾选的一个选项（每选项每张选票最多一次）。"""

    ballot = models.ForeignKey(
        Ballot, on_delete=models.CASCADE,
        related_name="selections", verbose_name="选票",
    )
    option = models.ForeignKey(
        VoteOption, on_delete=models.CASCADE,
        related_name="selections", verbose_name="选项",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "投票选择"
        verbose_name_plural = "投票选择"
        unique_together = ["ballot", "option"]

    def __str__(self):
        return f"{self.ballot_id}:{self.option_id}" # type: ignore


class Submission(models.Model):
    """征集作品：一名成员在一次征集中提交的实体（一束文件）。

    一人一作品（unique [activity, submitter]）；提交即锁定（提交者不可改/撤）。
    文件复用统一附件系统（attachments.Attachment.submission 父级）。复审见 T5。
    """

    REVIEW_CHOICES = [
        ("pending", "待复审"),
        ("accepted", "录用"),
        ("rejected", "退稿"),
    ]

    activity = models.ForeignKey(
        Activity, on_delete=models.CASCADE,
        related_name="submissions", verbose_name="互动",
    )
    submitter = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="activity_submissions", verbose_name="提交者",
    )
    review_status = models.CharField(
        "复审状态", max_length=10, choices=REVIEW_CHOICES, default="pending",
    )
    # B2：审计三件套统一命名（原 review_comment / reviewed_by / reviewed_at）
    moderation_note = models.TextField("复审评语", blank=True, default="")
    moderated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="reviewed_submissions", verbose_name="复审人",
    )
    moderated_at = models.DateTimeField("复审时间", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "作品"
        verbose_name_plural = "作品"
        unique_together = ["activity", "submitter"]
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.submitter_id} -> {self.activity_id} ({self.review_status})" # type: ignore


class Exhibit(models.Model):
    """展品：展示活动里的一个陈列单元（一束文件），创建时录入并冻结。

    每个展品同时是一个投票选项（``vote_option`` 一对一指向众议的 VoteOption），
    故成员可对展品投票（1..K）。赞/踩见 ExhibitRating。文件复用统一附件系统
    （attachments.Attachment.exhibit 父级）。
    """

    activity = models.ForeignKey(
        Activity, on_delete=models.CASCADE,
        related_name="exhibits", verbose_name="所属展示",
    )
    title = models.CharField("标题", max_length=200, blank=True, default="")
    # 展品即选项：创建时与一个 VoteOption 一对一绑定，投票计数走该 option。
    vote_option = models.OneToOneField(
        VoteOption, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="exhibit", verbose_name="对应投票选项",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "展品"
        verbose_name_plural = "展品"
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.activity_id}:{self.title or self.id}" # type: ignore


class ExhibitRating(models.Model):
    """展品评分：一名成员对一个展品的赞/踩。三态（none/like/dislike）靠「无行=none」表达。

    唯一 [exhibit, user]：每人每展品一条。互斥（一行只记 like 或 dislike）；可改（翻转 choice）；
    可撤（再点当前态 = 删行 = none）。
    """

    RATING_CHOICES = [
        ("like", "赞"),
        ("dislike", "踩"),
    ]

    exhibit = models.ForeignKey(
        Exhibit, on_delete=models.CASCADE,
        related_name="ratings", verbose_name="展品",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="exhibit_ratings", verbose_name="评分人",
    )
    choice = models.CharField("选择", max_length=8, choices=RATING_CHOICES)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "展品评分"
        verbose_name_plural = "展品评分"
        unique_together = ["exhibit", "user"]
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.user_id} -> {self.exhibit_id} ({self.choice})" # type: ignore

