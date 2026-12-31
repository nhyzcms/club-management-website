from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction

from .policy import (
    DEFAULT_ADMIN_VALID_DAYS,
    DEFAULT_AUTHCODE_REDEEM_PER_USER_PER_HOUR,
    DEFAULT_COMMENT_MAX_DEPTH,
    DEFAULT_COMMENTS_ENABLED,
    DEFAULT_CONTENT_REVIEW_ENABLED,
    DEFAULT_DMS_ENABLED,
    DEFAULT_FEEDBACK_ANON_PER_IP_PER_DAY,
    DEFAULT_REGISTRATION_VERIFY_DAYS,
    DEFAULT_REPORTS_PER_USER_PER_DAY,
    DEFAULT_PUBLIC_VOTE_PER_IP_PER_HOUR,
    DEFAULT_LOGIN_PER_IP_PER_HOUR,
    DEFAULT_LOGIN_PER_USERNAME_PER_HOUR,
    DEFAULT_MEMBER_CHECK_PER_IP_PER_HOUR,
    DEFAULT_MEMBER_LOOKUP_PER_IP_PER_HOUR,
    DEFAULT_MEMBER_CLAIM_ENABLED,
    DEFAULT_MEMBER_CLAIM_PER_IP_PER_DAY,
    DEFAULT_MEMBER_CLAIM_PER_USER_PER_HOUR,
    DEFAULT_STEPUP_EMAIL_PER_IP_PER_HOUR,
    DEFAULT_STEPUP_EMAIL_PER_USER_PER_HOUR,
    DEFAULT_SURVEY_UPLOAD_DAILY_BYTES,
    DEFAULT_SURVEY_UPLOAD_PER_DEVICE_PER_HOUR,
    DEFAULT_SURVEY_UPLOAD_PER_IP_PER_HOUR,
    DEFAULT_DEVICE_TOKEN_ISSUE_PER_IP_PER_DAY,
    DEFAULT_NEW_TOKEN_BURST_PER_IP_PER_HOUR,
    DEFAULT_DEVICE_IP_HOP_PER_DAY,
    DEFAULT_RISK_BAN_R2_ENABLED,
    DEFAULT_CRAWLER_EXEMPT_ENABLED,
    DEFAULT_SURVEY_RESPOND_PER_IP_PER_HOUR,
    DEFAULT_SURVEY_RESPOND_PER_DEVICE_PER_HOUR,
    DEFAULT_REGISTER_PER_IP_PER_DAY,
    DEFAULT_REGISTRATION_ENABLED,
    DEFAULT_RESEND_VERIFICATION_PER_IP_PER_HOUR,
    DEFAULT_SYNC_UPLOAD_MAX_BYTES,
    DEFAULT_TUS_MEDIA_MAX_BYTES,
    DEFAULT_VERIFICATION_ENABLED,
    DEFAULT_VERIFICATION_VALID_DAYS,
    invalidate_policy_cache,
)

class Tag(models.Model):
    """标签（跨模块公共概念：新闻与任务共用）。

    原属 ``tasks``，2026-10 移到 ``common``（B7）：``news.News.tags`` 一直
    引用 ``tasks.Tag``，等于「新闻依赖任务」——一个纯展示模块为了标签
    拖进整个任务域。GitHub 上这类东西也不会挂在某个业务模块下。

    ``db_table`` 写死旧表名：迁移是纯状态搬运，**零 DDL**、数据不动。
    权限 codename 的 app_label 由 ``tasks`` 变 ``common``，既有授权由
    ``common/0014_copy_tag_permission`` 复制过去（旧权限行保留，不再读取）。
    """

    name = models.CharField("名称", max_length=50, unique=True)
    color = models.CharField("颜色", max_length=7, default="#007bff")

    class Meta:
        db_table = "tasks_tag"
        verbose_name = "标签"
        verbose_name_plural = "标签"
        ordering = ["name"]
        permissions = [
            ("manage_tags", "可管理标签"),
        ]

    def __str__(self):
        return self.name


class ContentTarget(models.Model):
    """「可被评论 / 审核 / 举报 / 挂附件的对象」的统一锚点。

    ## 为什么需要它

    在此之前，同一个概念被实现了四遍：``Attachment`` 用 5 个可空外键、
    ``Review`` 3 个、``ReportCase`` 5 个、``CommentThread`` 3 个，每张表再配一条
    2^n 项的 ``CheckConstraint`` 保证「恰好挂在一个父级上」。

    代价不是代码丑，是**加一种可评论的东西要改四张表**：加列、重写约束、
    改所有 queryset 与序列化器。而且每加一种宿主，约束的项数就翻一倍。

    ## 形态

    ``(kind, object_id)`` 唯一标识一个对象。宿主模型删除时由
    ``common/targets.py`` 的信号删掉这条 target，``CASCADE`` 会带走挂在它上面的
    附件 / 审核 / 举报 / 评论区。

    新增一种宿主 = ``KIND_CHOICES`` 加一项 + ``targets.KIND_TO_MODEL`` 加一行，
    **零 DDL**。

    ## 为什么不给 object_id 加外键

    它指向 8 张不同的表。要拿到数据库级外键完整性，就得在每张宿主表上各加一个
    反向 OneToOne——那是再改 8 张表，换来的只是「防止信号漏接」。代价不对等。
    孤儿 target 由 ``prune_orphan_targets`` 管理命令兜底（B9）。
    """

    KIND_NEWS = "news"
    KIND_ACTIVITY = "activity"
    KIND_TUTORIAL = "tutorial"
    KIND_TASK = "task"
    KIND_COMMENT = "comment"
    KIND_SUBMISSION = "submission"
    KIND_EXHIBIT = "exhibit"
    KIND_FEEDBACK = "feedback"
    KIND_CHOICES = [
        (KIND_NEWS, "新闻"),
        (KIND_ACTIVITY, "活动"),
        (KIND_TUTORIAL, "教程"),
        (KIND_TASK, "任务"),
        (KIND_COMMENT, "评论"),
        (KIND_SUBMISSION, "作品"),
        (KIND_EXHIBIT, "展品"),
        (KIND_FEEDBACK, "意见反馈"),
    ]

    kind = models.CharField("类型", max_length=20, choices=KIND_CHOICES)
    object_id = models.PositiveBigIntegerField("对象 ID")
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        verbose_name = "内容目标"
        verbose_name_plural = "内容目标"
        ordering = ["-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["kind", "object_id"], name="uniq_content_target",
            ),
        ]

    def __str__(self):
        return f"{self.get_kind_display()}#{self.object_id}"


class SiteSettings(models.Model):
    """Singleton operational knobs (pk always 1). Edit in Django admin."""

    verification_enabled = models.BooleanField(
        "认证通道开启",
        default=DEFAULT_VERIFICATION_ENABLED,
        help_text="关闭后不可新开或完成任何认证通道；已通过者仍算已认证。",
    )
    verification_valid_days = models.PositiveIntegerField(
        "认证有效期（天）",
        default=DEFAULT_VERIFICATION_VALID_DAYS,
        validators=[MinValueValidator(1)],
        help_text="认证码 / 人工核验 / 邮箱认证通过后，认证状态的有效天数；过期需重新认证。",
    )
    admin_valid_days = models.PositiveIntegerField(
        "管理员身份有效期（天）",
        default=DEFAULT_ADMIN_VALID_DAYS,
        validators=[MinValueValidator(1)],
        help_text="管理员身份自授予之日起的有效天数；过期需重新授予。超级管理员不受限。",
    )
    registration_verify_days = models.PositiveIntegerField(
        "注册后认证宽限（天）",
        default=DEFAULT_REGISTRATION_VERIFY_DAYS,
        validators=[MinValueValidator(1)],
        help_text="注册后未完成认证的宽限天数；超期将停用该账号。",
    )
    content_review_enabled = models.BooleanField(
        "开启内容审核",
        default=DEFAULT_CONTENT_REVIEW_ENABLED,
        help_text="关闭后新建新闻、活动、教程直接通过，不进待审队列；已有待审条目不会批量通过。",
    )
    registration_enabled = models.BooleanField(
        "开放自助注册",
        default=DEFAULT_REGISTRATION_ENABLED,
        help_text="关闭后自助注册接口返回 403。",
    )
    register_per_ip_per_day = models.PositiveIntegerField(
        "每 IP 每日注册次数",
        default=DEFAULT_REGISTER_PER_IP_PER_DAY,
    )
    resend_verification_per_ip_per_hour = models.PositiveIntegerField(
        "每 IP 每小时重发认证邮件次数",
        default=DEFAULT_RESEND_VERIFICATION_PER_IP_PER_HOUR,
    )
    login_per_ip_per_hour = models.PositiveIntegerField(
        "每 IP 每小时登录失败次数",
        default=DEFAULT_LOGIN_PER_IP_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="门户登录与 Django admin 登录共用。只计失败，成功登录不占额度。",
    )
    login_per_username_per_hour = models.PositiveIntegerField(
        "每用户名每小时登录失败次数",
        default=DEFAULT_LOGIN_PER_USERNAME_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="按用户名或邮箱计，防针对单一账号的撞库。",
    )
    feedback_anon_per_ip_per_day = models.PositiveIntegerField(
        "每 IP 每日匿名反馈次数",
        default=DEFAULT_FEEDBACK_ANON_PER_IP_PER_DAY,
    )
    reports_per_user_per_day = models.PositiveIntegerField(
        "每用户每日举报次数",
        default=DEFAULT_REPORTS_PER_USER_PER_DAY,
        validators=[MinValueValidator(1)],
        help_text="已认证成员提交举报的日上限。",
    )
    authcode_redeem_per_user_per_hour = models.PositiveIntegerField(
        "每账号每小时认证码兑换失败次数",
        default=DEFAULT_AUTHCODE_REDEEM_PER_USER_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="认证码兑换只计失败；成功兑换不占额度。",
    )
    member_claim_enabled = models.BooleanField(
        "开放社员身份自助认领",
        default=DEFAULT_MEMBER_CLAIM_ENABLED,
        help_text="关闭后：认领接口 403、注册后的认领阶段不展示；已绑定关系不受影响。",
    )
    member_claim_per_user_per_hour = models.PositiveIntegerField(
        "每账号每小时认领失败次数",
        default=DEFAULT_MEMBER_CLAIM_PER_USER_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="自助认领只计失败；成功认领不占额度。",
    )
    member_claim_per_ip_per_day = models.PositiveIntegerField(
        "每 IP 每日认领失败次数",
        default=DEFAULT_MEMBER_CLAIM_PER_IP_PER_DAY,
        validators=[MinValueValidator(1)],
    )
    member_check_per_ip_per_hour = models.PositiveIntegerField(
        "每 IP 每小时扫码校验次数",
        default=DEFAULT_MEMBER_CHECK_PER_IP_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="工牌二维码校验的公开端点频控（计全部请求）。",
    )
    member_lookup_per_ip_per_hour = models.PositiveIntegerField(
        "每 IP 每小时条码载荷查询次数",
        default=DEFAULT_MEMBER_LOOKUP_PER_IP_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="12 位条码载荷的匿名查询频控；现场连续核对需要比二维码校验更宽。",
    )
    stepup_email_per_user_per_hour = models.PositiveIntegerField(
        "安全验证：每账号每小时验证码次数",
        default=DEFAULT_STEPUP_EMAIL_PER_USER_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="安全验证邮箱验证码的每小时上限（按账号）。",
    )
    stepup_email_per_ip_per_hour = models.PositiveIntegerField(
        "安全验证：每 IP 每小时验证码次数",
        default=DEFAULT_STEPUP_EMAIL_PER_IP_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="安全验证邮箱验证码的每小时上限（按 IP）。",
    )
    sync_upload_max_bytes = models.PositiveBigIntegerField(
        "同步上传单文件上限（字节）",
        default=DEFAULT_SYNC_UPLOAD_MAX_BYTES,
        help_text="任意类型走同步通路的上限；超过则仅图片/视频可走 tus。",
    )
    tus_media_max_bytes = models.PositiveBigIntegerField(
        "tus 图/视频上限（字节）",
        default=DEFAULT_TUS_MEDIA_MAX_BYTES,
    )
    comments_enabled = models.BooleanField(
        "启用评论区",
        default=DEFAULT_COMMENTS_ENABLED,
        help_text="关闭后前端不再显示评论区，且无法发表新评论；已有评论保留。",
    )
    comment_max_depth = models.PositiveSmallIntegerField(
        "评论最大嵌套深度",
        default=DEFAULT_COMMENT_MAX_DEPTH,
        validators=[MinValueValidator(1), MaxValueValidator(32)],
        help_text="1 表示仅允许根评论；超过则拒绝，不改挂。",
    )
    dms_enabled = models.BooleanField(
        "启用私信",
        default=DEFAULT_DMS_ENABLED,
        help_text="关闭后前端不再显示私信入口，且无法发起或发送私信；已有会话保留。",
    )

    class Meta:
        verbose_name = "站点策略"
        verbose_name_plural = "站点策略"

    def __str__(self):
        return "站点策略"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)
        transaction.on_commit(invalidate_policy_cache, using=self._state.db)

    def delete(self, *args, **kwargs):
        return 0, {}


# ── B5：SiteSettings 拆五 ────────────────────────────────────────────────
#
# 为什么拆：SiteSettings 一张表 33 个字段，横跨认证、频控、上传、自动更新、
# 内容五个互不相干的领域。admin 里是一个 33 个输入框的表单，改上传上限要连带
# 提交全部字段；两个人同时编辑不同领域会互相覆盖。
#
# 拆开后每张表只装一个领域，各自 singleton（pk=1）。**读取入口不变**——
# get_policy() 仍返回同一个 SitePolicy dataclass，调用方一行都不用改。


class _SingletonPolicy(models.Model):
    """五张策略表的公共基类：pk 恒为 1，保存后清策略缓存。"""

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)
        transaction.on_commit(invalidate_policy_cache, using=self._state.db)

    def delete(self, *args, **kwargs):
        # 策略表永远保留一行，删掉会让 get_policy() 静默回落默认值
        return 0, {}

    def __str__(self):
        return self._meta.verbose_name


class AuthPolicy(_SingletonPolicy):
    """认证与身份：谁能注册、认证多久有效、注册后多久必须认证。"""

    verification_enabled = models.BooleanField(
        "认证通道开启",
        default=DEFAULT_VERIFICATION_ENABLED,
        help_text="关闭后不可新开或完成任何认证通道；已通过者仍算已认证。",
    )
    verification_valid_days = models.PositiveIntegerField(
        "认证有效期（天）",
        default=DEFAULT_VERIFICATION_VALID_DAYS,
        validators=[MinValueValidator(1)],
        help_text="认证码 / 人工核验 / 邮箱认证通过后，认证状态的有效天数；过期需重新认证。",
    )
    admin_valid_days = models.PositiveIntegerField(
        "管理员身份有效期（天）",
        default=DEFAULT_ADMIN_VALID_DAYS,
        validators=[MinValueValidator(1)],
        help_text="管理员身份自授予之日起的有效天数；过期需重新授予。超级管理员不受限。",
    )
    registration_verify_days = models.PositiveIntegerField(
        "注册后认证宽限（天）",
        default=DEFAULT_REGISTRATION_VERIFY_DAYS,
        validators=[MinValueValidator(1)],
        help_text="注册后未完成认证的宽限天数；超期将停用该账号。",
    )
    registration_enabled = models.BooleanField(
        "开放自助注册",
        default=DEFAULT_REGISTRATION_ENABLED,
        help_text="关闭后自助注册接口返回 403。",
    )
    member_claim_enabled = models.BooleanField(
        "开放社员身份自助认领",
        default=DEFAULT_MEMBER_CLAIM_ENABLED,
        help_text="关闭后：认领接口 403、注册后的认领阶段不展示；已绑定关系不受影响。",
    )

    class Meta:
        verbose_name = "认证策略"
        verbose_name_plural = "认证策略"


class RateLimitPolicy(_SingletonPolicy):
    """频控额度。全部是「每 X 每 Y 最多 N 次」的同构参数，集中在一处才看得出松紧。"""

    register_per_ip_per_day = models.PositiveIntegerField(
        "每 IP 每日注册次数",
        default=DEFAULT_REGISTER_PER_IP_PER_DAY,
    )
    resend_verification_per_ip_per_hour = models.PositiveIntegerField(
        "每 IP 每小时重发认证邮件次数",
        default=DEFAULT_RESEND_VERIFICATION_PER_IP_PER_HOUR,
    )
    login_per_ip_per_hour = models.PositiveIntegerField(
        "每 IP 每小时登录失败次数",
        default=DEFAULT_LOGIN_PER_IP_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="门户登录与 Django admin 登录共用。只计失败，成功登录不占额度。",
    )
    login_per_username_per_hour = models.PositiveIntegerField(
        "每用户名每小时登录失败次数",
        default=DEFAULT_LOGIN_PER_USERNAME_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="按用户名或邮箱计，防针对单一账号的撞库。",
    )
    feedback_anon_per_ip_per_day = models.PositiveIntegerField(
        "每 IP 每日匿名反馈次数",
        default=DEFAULT_FEEDBACK_ANON_PER_IP_PER_DAY,
    )
    reports_per_user_per_day = models.PositiveIntegerField(
        "每用户每日举报次数",
        default=DEFAULT_REPORTS_PER_USER_PER_DAY,
        validators=[MinValueValidator(1)],
        help_text="已认证成员提交举报的日上限。",
    )
    public_vote_per_ip_per_hour = models.PositiveIntegerField(
        "公开投票：每 IP 每小时投票次数",
        default=DEFAULT_PUBLIC_VOTE_PER_IP_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="仅对未登录游客按（IP + 活动）计数；NAT 出口多人共用 IP 时需调高。",
    )
    authcode_redeem_per_user_per_hour = models.PositiveIntegerField(
        "每账号每小时认证码兑换失败次数",
        default=DEFAULT_AUTHCODE_REDEEM_PER_USER_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="认证码兑换只计失败；成功兑换不占额度。",
    )
    member_claim_per_user_per_hour = models.PositiveIntegerField(
        "每账号每小时认领失败次数",
        default=DEFAULT_MEMBER_CLAIM_PER_USER_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="自助认领只计失败；成功认领不占额度。",
    )
    member_claim_per_ip_per_day = models.PositiveIntegerField(
        "每 IP 每日认领失败次数",
        default=DEFAULT_MEMBER_CLAIM_PER_IP_PER_DAY,
        validators=[MinValueValidator(1)],
    )
    member_check_per_ip_per_hour = models.PositiveIntegerField(
        "每 IP 每小时扫码校验次数",
        default=DEFAULT_MEMBER_CHECK_PER_IP_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="工牌二维码校验的公开端点频控（计全部请求）。",
    )
    member_lookup_per_ip_per_hour = models.PositiveIntegerField(
        "每 IP 每小时条码载荷查询次数",
        default=DEFAULT_MEMBER_LOOKUP_PER_IP_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="12 位条码载荷的匿名查询频控；现场连续核对需要比二维码校验更宽。",
    )
    stepup_email_per_user_per_hour = models.PositiveIntegerField(
        "安全验证：每账号每小时验证码次数",
        default=DEFAULT_STEPUP_EMAIL_PER_USER_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="安全验证邮箱验证码的每小时上限（按账号）。",
    )
    stepup_email_per_ip_per_hour = models.PositiveIntegerField(
        "安全验证：每 IP 每小时验证码次数",
        default=DEFAULT_STEPUP_EMAIL_PER_IP_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="安全验证邮箱验证码的每小时上限（按 IP）。",
    )
    survey_upload_per_ip_per_hour = models.PositiveIntegerField(
        "问卷上传：每 IP 每小时次数",
        default=DEFAULT_SURVEY_UPLOAD_PER_IP_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="问卷文件题（匿名可传）的每小时上限；学校 NAT 出口多人共用 IP 时需调高。",
    )
    survey_upload_per_device_per_hour = models.PositiveIntegerField(
        "问卷上传：每设备每小时次数",
        default=DEFAULT_SURVEY_UPLOAD_PER_DEVICE_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="按统一 device_token 计数；无设备号的请求只受 IP 维度约束。",
    )
    # —— 设备令牌与风控（ADR-0047）——
    device_token_issue_per_ip_per_day = models.PositiveIntegerField(
        "设备令牌：每 IP 每日新签发数",
        default=DEFAULT_DEVICE_TOKEN_ISSUE_PER_IP_PER_DAY,
        validators=[MinValueValidator(1)],
        help_text="超过后仍然签发，但会标记 over_limit 交业务层加严，不直接拒绝。",
    )
    new_token_burst_per_ip_per_hour = models.PositiveIntegerField(
        "风控：每 IP 每小时新令牌爆发阈值",
        default=DEFAULT_NEW_TOKEN_BURST_PER_IP_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="同 IP 每小时新签发数达到该值即标记 new_token_burst。",
    )
    device_ip_hop_per_day = models.PositiveIntegerField(
        "风控：每令牌每日 IP 跳变阈值",
        default=DEFAULT_DEVICE_IP_HOP_PER_DAY,
        validators=[MinValueValidator(1)],
        help_text="手机在校园 WiFi / 4G / 家庭 WiFi 间切换属正常，阈值应高于日常上限。",
    )
    risk_ban_r2_enabled = models.BooleanField(
        "风控：404 洪水封禁",
        default=DEFAULT_RISK_BAN_R2_ENABLED,
        help_text="四条规则里唯一可能误伤真人的一条；误杀人工解封即可（2026-12-04 起默认开）。",
    )
    crawler_exempt_enabled = models.BooleanField(
        "风控：已验证爬虫豁免",
        default=DEFAULT_CRAWLER_EXEMPT_ENABLED,
        help_text=(
            "打开后：已验证的搜索引擎爬虫（FCrDNS）的公开只读请求不发设备令牌、"
            "不参与 R2 404 洪水计分。默认关 = 只记「已验证爬虫」计数观察，不改行为。"
        ),
    )
    survey_respond_per_ip_per_hour = models.PositiveIntegerField(
        "调研作答：每 IP 每小时次数",
        default=DEFAULT_SURVEY_RESPOND_PER_IP_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="防止同一出口的脚本高频提交；学校 NAT 整班同填时需调高。",
    )
    survey_respond_per_device_per_hour = models.PositiveIntegerField(
        "调研作答：每设备每小时次数",
        default=DEFAULT_SURVEY_RESPOND_PER_DEVICE_PER_HOUR,
        validators=[MinValueValidator(1)],
        help_text="按统一 device_token 计数；防换设备轮询不同问卷。",
    )

    class Meta:
        verbose_name = "频控策略"
        verbose_name_plural = "频控策略"


class UploadPolicy(_SingletonPolicy):
    """上传体积上限。"""

    sync_upload_max_bytes = models.PositiveBigIntegerField(
        "同步上传单文件上限（字节）",
        default=DEFAULT_SYNC_UPLOAD_MAX_BYTES,
        help_text="任意类型走同步通路的上限；超过则仅图片/视频可走 tus。",
    )
    tus_media_max_bytes = models.PositiveBigIntegerField(
        "tus 图/视频上限（字节）",
        default=DEFAULT_TUS_MEDIA_MAX_BYTES,
    )
    survey_upload_daily_bytes = models.PositiveBigIntegerField(
        "问卷上传每日字节配额",
        default=DEFAULT_SURVEY_UPLOAD_DAILY_BYTES,
        help_text="全局每 24 小时的问卷附件写入上限，防匿名端点把磁盘写满。",
    )

    class Meta:
        verbose_name = "上传策略"
        verbose_name_plural = "上传策略"


class ContentPolicy(_SingletonPolicy):
    """内容侧开关：审核、评论区、私信。"""

    content_review_enabled = models.BooleanField(
        "开启内容审核",
        default=DEFAULT_CONTENT_REVIEW_ENABLED,
        help_text="关闭后新建新闻、活动、教程直接通过，不进待审队列；已有待审条目不会批量通过。",
    )
    comments_enabled = models.BooleanField(
        "启用评论区",
        default=DEFAULT_COMMENTS_ENABLED,
        help_text="关闭后前端不再显示评论区，且无法发表新评论；已有评论保留。",
    )
    comment_max_depth = models.PositiveSmallIntegerField(
        "评论最大嵌套深度",
        default=DEFAULT_COMMENT_MAX_DEPTH,
        validators=[MinValueValidator(1), MaxValueValidator(32)],
        help_text="1 表示仅允许根评论；超过则拒绝，不改挂。",
    )
    dms_enabled = models.BooleanField(
        "启用私信",
        default=DEFAULT_DMS_ENABLED,
        help_text="关闭后前端不再显示私信入口，且无法发起或发送私信；已有会话保留。",
    )

    class Meta:
        verbose_name = "内容策略"
        verbose_name_plural = "内容策略"


class AIReviewTrace(models.Model):
    """AI 审核 agent 每次运行的调用轨迹（可观测 / 教师复核留痕）。

    写入走 ``common.ai_trace.save_trace``（失败静默，绝不拖垮审核主流程）。
    ``trace`` 是 JSON 数组：模型轮次（tool_calls / usage）+ 工具调用（参数 /
    耗时 / 结果摘要）；``verdict`` 是最终工具调用提交的结构化判定。
    """

    KIND_SONGREQUEST = "songrequest"
    KIND_POSTCARD = "postcard"
    KIND_CHOICES = [
        (KIND_SONGREQUEST, "跑操点歌 AI 初审"),
        (KIND_POSTCARD, "明信片 AI 审核"),
    ]
    STATUS_OK = "ok"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [(STATUS_OK, "完成"), (STATUS_FAILED, "失败")]

    kind = models.CharField("审核模块", max_length=16, choices=KIND_CHOICES, db_index=True)
    target_id = models.PositiveBigIntegerField("审核对象 ID", db_index=True)
    status = models.CharField("状态", max_length=12, choices=STATUS_CHOICES, default=STATUS_OK)
    model = models.CharField("模型 ID", max_length=128, blank=True, default="")
    verdict = models.JSONField("判定结果", default=dict, blank=True)
    trace = models.JSONField("调用轨迹", default=list, blank=True)
    error = models.TextField("错误信息", blank=True, default="")
    steps = models.PositiveSmallIntegerField("模型轮数", default=0)
    tool_calls = models.PositiveSmallIntegerField("工具调用数", default=0)
    duration_ms = models.PositiveIntegerField("耗时（毫秒）", default=0)
    created_at = models.DateTimeField("时间", auto_now_add=True)

    class Meta:
        verbose_name = "AI 审核轨迹"
        verbose_name_plural = "AI 审核轨迹"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["kind", "target_id", "-created_at"], name="common_aitrace_kind_target"),
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} #{self.target_id}（{self.get_status_display()}）"
