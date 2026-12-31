"""明信片互寄 · 数据模型（events 形态模块，方案见 docs/plans/postcard-exchange.md）。

所有模型 ``app_label = "events"``（modules 框架约定：新增形态不加 Django app，
迁移集中在 ``events/migrations/``）。模型注册靠 ``events.apps.ready()`` 导入本模块。

归属三轨：登记不强制登录（活动期间任何访客可登记），同一寄出人靠
``device_id``（全站 ``ncdid`` Cookie）+ ``fingerprint_hash``（前端轻量指纹的
SHA-256）+ ``user``（若当时已登录）三轨识别；**修改/查看自己的记录必须出示
6 位登记码**——登记码即防 IDOR 的能力凭证，绝不按自增 id 暴露写入口。
"""
from __future__ import annotations

import os
from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from common.ai_search import MAX_RESULTS_CAP as SEARCH_MAX_RESULTS_CAP
from common.ai_search import SEARCH_PROVIDER_CHOICES

from events.models import Event


def _private_storage():
    """私有文件存储：与公开 MEDIA_ROOT 隔离，只经鉴权视图下发（同身份证明模式）。"""
    from django.core.files.storage import FileSystemStorage

    return FileSystemStorage(location=settings.PRIVATE_MEDIA_ROOT)


def postcard_photo_upload_path(instance, filename):
    """照片落 PRIVATE_MEDIA_ROOT/postcards/<event>/<reg>/<item>-<side>.<ext>。"""
    item = instance.item
    return os.path.join(
        "postcards", str(item.registration.event_id), str(item.registration_id),
        f"{item.pk}-{instance.side}{os.path.splitext(filename)[1].lower()}",
    )


def postcard_announcement_upload_path(instance, filename):
    """公告 PDF 落私有存储（经 CSP:sandbox 视图下发，杜绝 PDF 内嵌 JS 执行）。"""
    return os.path.join("postcards", str(instance.event_id), f"announcement{os.path.splitext(filename)[1].lower()}")


class PostcardConfig(models.Model):
    """明信片互寄活动配置：与 Event 一对一。

    时间轴：``Event.start_at`` = 登记开始、``Event.end_at`` = 活动结束（壳层字段，
    列表/日历直接可用）；本表补 ``ship_at``（寄出节点）与 ``distribute_at``
    （下发节点）两个可空里程碑——空 = 跳过该阶段。阶段推导见 ``state.py``。
    """

    GRADE_CHOICES = [
        ("g1", "高一"),
        ("g2", "高二"),
        ("g3", "高三"),
    ]

    #: 寄达区固定清单（用户 2026-11-08 指定，按此顺序写死）：上海市 16 区，
    #: 拼音序。下拉即按此顺序展示；登记校验与管理端学校配置都以它为准。
    REGION_CHOICES = [
        "浦东新区", "宝山区", "崇明区", "奉贤区", "虹口区", "黄浦区",
        "嘉定区", "金山区", "静安区", "闵行区", "普陀区", "青浦区",
        "松江区", "徐汇区", "杨浦区", "长宁区",
    ]

    event = models.OneToOneField(
        Event, on_delete=models.CASCADE, related_name="postcard_config", verbose_name="所属活动",
    )
    # 可参与年级：GRADE_CHOICES 的子集（键数组）；空 = 全部三个年级。
    allowed_grades = models.JSONField("可参与年级", default=list, blank=True)
    # 寄达校清单：[{"region": "浦东新区", "name": "××中学", "no": 1}, ...]；登记
    # 表单的寄达区下拉 = 上面写死的 REGION_CHOICES（固定顺序），寄达校下拉按所选
    # 区从本清单过滤并按 no（区内编号，「浦东新区1」→ 1）排序。no 缺省以兼容旧
    # 清单；管理端新录入与海报导入都带编号。
    destination_schools = models.JSONField("寄达校清单", default=list, blank=True)
    ship_at = models.DateTimeField("寄出节点", null=True, blank=True)
    distribute_at = models.DateTimeField("下发节点", null=True, blank=True)
    # 公告正文：模块自有字段（活动期间可随时编辑——进度/公告更新是刚需，
    # 不受 Event 壳「开始后锁定」约束）。写入前经 common.rich_text.sanitize_html
    # 白名单净化（word 导入由前端 mammoth 转 HTML 后同样走这道闸）。
    announcement_body = models.TextField("公告正文（HTML，已净化）", blank=True, default="")
    # 公告 PDF（可选，同样活动期间可换）。存私有存储，经 CSP:sandbox 视图下发。
    announcement_pdf = models.FileField(
        "公告 PDF", upload_to=postcard_announcement_upload_path, storage=_private_storage,
        null=True, blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "events"
        verbose_name = "明信片互寄配置"
        verbose_name_plural = "明信片互寄配置"
        permissions = [
            ("manage_postcard", "可管理明信片互寄（配置/条码/记录/导出/统计）"),
            ("review_postcard", "可复核与签收明信片"),
        ]

    def __str__(self):
        return f"明信片互寄配置（活动 #{self.event_id}）"

    @property
    def grade_labels(self) -> list[str]:
        labels = dict(self.GRADE_CHOICES)
        keys = self.allowed_grades or [k for k, _ in self.GRADE_CHOICES]
        return [labels[k] for k in keys if k in labels]

    def grade_options(self) -> list[dict]:
        """登记表单年级下拉：``[{value, label}]``——value 即 RegisterInput 的 grade 键。

        PR3 起用户侧表单直接消费（portal 载荷）；只给标签会让前端反向猜键，脆。
        """
        labels = dict(self.GRADE_CHOICES)
        keys = self.allowed_grades or [k for k, _ in self.GRADE_CHOICES]
        return [{"value": k, "label": labels[k]} for k in keys if k in labels]

    def regions(self) -> list[str]:
        """寄达区下拉数据：固定 16 区清单（REGION_CHOICES，写死顺序）。"""
        return list(self.REGION_CHOICES)


class PostcardBarcode(models.Model):
    """明信片条码：7 位随机数字，Code128 编码，单活动内唯一（跨活动可复用）。

    管理员提前批量生成（1500~10000、步进 500、默认 6000），整版 A4 PDF 导出
    （40×20mm、2mm 裁切间隙）后贴/印在明信片上。登记时用户扫码录入，签收时
    管理员扫码定位——一条码一明信片，绑定关系由 ``PostcardItem`` 的 OneToOne
    收口。
    """

    event = models.ForeignKey(
        Event, on_delete=models.CASCADE, related_name="postcard_barcodes", verbose_name="所属活动",
    )
    code = models.CharField("条码号", max_length=7, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "events"
        verbose_name = "明信片条码"
        verbose_name_plural = "明信片条码"
        constraints = [
            models.UniqueConstraint(fields=["event", "code"], name="postcard_barcode_unique_per_event"),
        ]
        indexes = [models.Index(fields=["event"], name="postcard_barcode_event_idx")]

    def __str__(self):
        return self.code


class PostcardRegistration(models.Model):
    """一次登记：一名寄出人在一个时刻提交的一束明信片（1~5 张）。

    ``reg_code`` 6 位随机登记码是**唯一识别本次登记的凭证**（弹窗提醒用户保存），
    也是用户事后查看/修改自己记录的口令——接口按 (event, reg_code) 定位，
    绝不暴露自增 id 写入口。
    """

    STATUS_REGISTERED = "registered"
    STATUS_REPORTED = "reported"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = [
        (STATUS_REGISTERED, "已登记"),
        (STATUS_REPORTED, "已报寄"),
        (STATUS_CANCELLED, "已取消"),
    ]

    event = models.ForeignKey(
        Event, on_delete=models.CASCADE, related_name="postcard_registrations", verbose_name="所属活动",
    )
    reg_code = models.CharField("登记码", max_length=6, db_index=True)
    sender_name = models.CharField("寄出人姓名", max_length=64)
    grade = models.CharField("年级", max_length=2, choices=PostcardConfig.GRADE_CHOICES)
    class_no = models.PositiveSmallIntegerField("班级")
    dest_region = models.CharField("寄达区", max_length=64)
    dest_school = models.CharField("寄达校", max_length=128)
    status = models.CharField("状态", max_length=12, choices=STATUS_CHOICES, default=STATUS_REGISTERED)
    # 归属三轨（见模块 docstring）。
    device_id = models.CharField("设备标识", max_length=40, blank=True, default="", db_index=True)
    fingerprint_hash = models.CharField("指纹哈希", max_length=64, blank=True, default="", db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="postcard_registrations", verbose_name="登记时登录用户",
    )
    #: 单次提交的只读轮询凭证（32 位十六进制）：审核未通过前不发放登记码，
    #: 前端用它在「审核中」阶段拉状态 / 申请人工复核（不泄露 6 位能力凭证）。
    access_token = models.CharField("轮询凭证", max_length=32, blank=True, default="", db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "events"
        verbose_name = "明信片登记"
        verbose_name_plural = "明信片登记"
        ordering = ["-created_at", "-id"]
        indexes = [
            # 同一发件人（姓名 + 年级 + 班级，2026-11-08 用户指定）在活动内共用登记码，
            # 因此 (event, reg_code) 不再唯一——查询按该索引聚合整批提交。
            models.Index(fields=["event", "reg_code"], name="postcard_reg_code_idx"),
            models.Index(fields=["event", "status"], name="postcard_reg_status_idx"),
            models.Index(fields=["event", "sender_name"], name="postcard_reg_name_idx"),
        ]

    def __str__(self):
        return f"{self.sender_name}·{self.reg_code}"

    @property
    def grade_label(self) -> str:
        return dict(PostcardConfig.GRADE_CHOICES).get(self.grade, self.grade)

    def sync_status_from_items(self):
        """按条目联动登记单状态：全部已报寄 → 已报寄；否则维持已登记。

        取消不联动（管理员可单独取消某张或整单）。原子 update 防并发翻车。
        """
        if self.status == self.STATUS_CANCELLED:
            return
        # 已取消的条目不再参与联动（否则一张取消就让整单永远停在「已登记」）。
        active = self.items.exclude(status=PostcardItem.STATUS_CANCELLED)
        all_reported = active.exists() and not active.exclude(
            status=PostcardItem.STATUS_REPORTED
        ).exists()
        target = self.STATUS_REPORTED if all_reported else self.STATUS_REGISTERED
        if target != self.status:
            PostcardRegistration.objects.filter(pk=self.pk).update(
                status=target, updated_at=timezone.now(),
            )
            self.status = target


class PostcardItem(models.Model):
    """登记单内的一张明信片：绑定一个条码（OneToOne → 一条码一明信片）。"""

    STATUS_REGISTERED = "registered"
    STATUS_REPORTED = "reported"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = PostcardRegistration.STATUS_CHOICES

    registration = models.ForeignKey(
        PostcardRegistration, on_delete=models.CASCADE, related_name="items", verbose_name="所属登记",
    )
    barcode = models.OneToOneField(
        PostcardBarcode, on_delete=models.PROTECT, related_name="item", verbose_name="条码",
    )
    status = models.CharField("状态", max_length=12, choices=STATUS_CHOICES, default=STATUS_REGISTERED)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "events"
        verbose_name = "明信片条目"
        verbose_name_plural = "明信片条目"
        indexes = [models.Index(fields=["registration"], name="postcard_item_reg_idx")]

    def __str__(self):
        return f"{self.barcode.code}（{self.get_status_display()}）"  # type: ignore[attr-defined]


class PostcardPhoto(models.Model):
    """明信片正/反面照片：私有存储 + 审核状态机。

    生命周期（方案 §7）：AI/人工通过 → 立即删；复核失败 → 用户关标签页
    sendBeacon 删 + TTL 兜底；活动结束 → 全量清除。登记数据永久保留，
    照片行删除不影响登记记录。
    """

    SIDE_FRONT = "front"
    SIDE_BACK = "back"
    SIDE_CHOICES = [(SIDE_FRONT, "正面"), (SIDE_BACK, "反面")]

    REVIEW_PENDING = "pending"            # 待 AI（PR1：登记即过，PR2 起 AI 审）
    REVIEW_AI_PASSED = "ai_passed"
    REVIEW_AI_FAILED = "ai_failed"        # AI 判不匹配（用户可申请人工复核）
    REVIEW_MANUAL_PENDING = "manual_pending"
    REVIEW_MANUAL_PASSED = "manual_passed"
    REVIEW_MANUAL_FAILED = "manual_failed"
    REVIEW_CHOICES = [
        (REVIEW_PENDING, "待审核"),
        (REVIEW_AI_PASSED, "AI 通过"),
        (REVIEW_AI_FAILED, "AI 不匹配"),
        (REVIEW_MANUAL_PENDING, "待人工复核"),
        (REVIEW_MANUAL_PASSED, "人工通过"),
        (REVIEW_MANUAL_FAILED, "人工不通过"),
    ]

    item = models.ForeignKey(
        PostcardItem, on_delete=models.CASCADE, related_name="photos", verbose_name="所属条目",
    )
    side = models.CharField("面", max_length=5, choices=SIDE_CHOICES)
    file = models.FileField("照片", upload_to=postcard_photo_upload_path, storage=_private_storage)
    review_state = models.CharField("审核状态", max_length=16, choices=REVIEW_CHOICES, default=REVIEW_PENDING)
    ai_verdict = models.JSONField("AI 判定详情", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "events"
        verbose_name = "明信片照片"
        verbose_name_plural = "明信片照片"
        constraints = [
            models.UniqueConstraint(fields=["item", "side"], name="postcard_photo_side_unique"),
        ]

    def __str__(self):
        return f"{self.item_id}-{self.side}"

    def delete_file(self):
        """只删物理文件（行保留与否由调用方决定）；失败静默——清理不该拖垮主流程。"""
        try:
            if self.file and self.file.storage.exists(self.file.name):
                self.file.storage.delete(self.file.name)
        except Exception:  # noqa: BLE001
            pass


class PostcardSuggestion(models.Model):
    """活动建议箱：任何访客可提（限流 + Turnstile），管理员后台可读。"""

    event = models.ForeignKey(
        Event, on_delete=models.CASCADE, related_name="postcard_suggestions", verbose_name="所属活动",
    )
    content = models.TextField("建议内容", max_length=1000)
    contact = models.CharField("联系方式（可选）", max_length=128, blank=True, default="")
    device_id = models.CharField("设备标识", max_length=40, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "events"
        verbose_name = "明信片活动建议"
        verbose_name_plural = "明信片活动建议"
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"建议 #{self.pk}"


#: 预置「网络动漫产品黑名单」形象 IP（广电历次通报下架条目，2026-11 由管理员给定）。
#: 这是 AI 配置的**初始默认值**而非硬编码约束——管理员可在后台编辑增删。
DEFAULT_IP_BLACKLIST = [
    "东京残响", "blood-c", "学园默示录", "死亡代理人", "寄生兽", "骷髅人",
    "another（替身）", "地狱刑警", "爆炸头武士", "东京食尸鬼第二季",
    "刀剑神域第二季", "东京ESP", "东京暗鸦", "鬼泣", "记忆女神的女儿们",
    "新妹魔王的契约者", "进击的巨人", "尸体派对", "噬血狂袭", "死亡笔记",
    "亡灵幻境（死囚乐园）", "约会大作战第二季", "心理测量者", "女恶魔人",
    "日在校园(school days)", "妖精狩猎者", "妖精的旋律", "high school（恶魔高校）",
    "百花缭乱 武士少女", "美少女死神 还我H之魂！", "女生万岁第二季",
    "我的狐仙女友", "无赖勇者的鬼畜美学", "樱通信", "暗杀教室", "黑执事3",
    "大剑", "吸血鬼同盟",
]

#: 预置的前置提示词（管理员运营口径：先比对模板与参与表，格式不对就简明告知）。
#: 同样是**默认值**，管理员可随意改写或清空。
DEFAULT_PROMPT_PREFIX = (
    "你是明信片审核员。你应当将用户上传的明信片与已有模板和参与表相对比，"
    "确保用户书写的格式正确，寄达校存在于参与校名单中。"
    "如不符合要求，应当简明扼要地告知用户"
)


def _default_ip_blacklist() -> list:
    return list(DEFAULT_IP_BLACKLIST)


def postcard_sample_upload_path(instance, filename):
    """AI 样例照片落私有存储（uuid 文件名，不经公开 MEDIA_URL 暴露）。"""
    import uuid

    return os.path.join(
        "postcards", str(instance.event_id),
        f"sample-{uuid.uuid4().hex[:12]}{os.path.splitext(filename)[1].lower()}",
    )


class PostcardAIConfig(models.Model):
    """AI 审核配置：**全局单例**（连接参数与黑名单跨活动复用）。

    ``api_key`` 写后不可读：管理端 GET 只回 ``api_key_set`` 布尔，绝不回显
    明文（堵死任何读取面泄露）。活动级门禁在样例侧（``PostcardAISample``）：
    活动开始前必须配样例，否则登记接口拒绝开放。
    """

    base_url = models.CharField(
        "Base URL（OpenAI 兼容，含 /v1）", max_length=256, blank=True, default="",
    )
    api_key = models.CharField("API Key", max_length=512, blank=True, default="")
    model = models.CharField("模型 ID", max_length=128, blank=True, default="")
    # 自定义请求头：{"x-api-key": "..."} 等（部分兼容服务不用 Bearer）。
    extra_headers = models.JSONField("自定义请求头", default=dict, blank=True)
    timeout_seconds = models.PositiveSmallIntegerField("单次调用超时（秒）", default=20)
    #: 采样温度（0–2，步进 0.1）：越低输出越确定、越可复现，越高越随机、越发散。
    #: 审核判定要求口径稳定，默认 0（同 OpenAI 兼容服务的最低值）。
    temperature = models.DecimalField(
        "温度", max_digits=3, decimal_places=1, default=Decimal("0.0"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("2"))],
    )
    ip_blacklist = models.JSONField("动漫黑名单 IP 清单", default=_default_ip_blacklist, blank=True)
    #: 前置提示词：每次 AI 请求都作为第一条 system 消息前置（审图 / 样例解读 /
    #: 海报识别 / 测试连接统一生效，见 ai._with_prefix）。可在后台改写或清空。
    prompt_prefix = models.TextField("前置提示词", blank=True, default=DEFAULT_PROMPT_PREFIX)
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
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "events"
        verbose_name = "明信片 AI 审核配置"
        verbose_name_plural = "明信片 AI 审核配置"
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name="postcard_ai_config_singleton")]

    def __str__(self):
        return "明信片 AI 审核配置"

    def save(self, *args, **kwargs):
        if self.pk is None:
            self.pk = 1
            kwargs["force_insert"] = True
        return super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        """取单例（无则 None——未配置 = AI 关闭，照片直接走人工复核）。"""
        return cls.objects.filter(pk=1).first()

    @property
    def ready(self) -> bool:
        """AI 可用：启用 + base_url + model 齐备（api_key 允许空——部分兼容服务免鉴权）。"""
        return bool(self.enabled and self.base_url.strip() and self.model.strip())


class PostcardAISample(models.Model):
    """AI 审核样例：管理员上传的「明信片信息填写样例」照片 + 说明。

    每活动**至少一条才开放登记**（需求：活动开始前必须上传样例）。照片走
    与用户照片同一道安全管线（魔数 + 重编码 + 私有存储）——管理员账号同样
    不可信（可能被盗），上传面一律收口。
    """

    event = models.ForeignKey(
        Event, on_delete=models.CASCADE, related_name="postcard_ai_samples", verbose_name="所属活动",
    )
    image = models.FileField("样例照片", upload_to=postcard_sample_upload_path, storage=_private_storage)
    caption = models.CharField("说明", max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "events"
        verbose_name = "明信片 AI 审核样例"
        verbose_name_plural = "明信片 AI 审核样例"
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"样例 #{self.pk}"

    def delete_file(self):
        """只删物理文件；失败静默——清理不拖垮主流程（同 PostcardPhoto）。"""
        try:
            if self.image and self.image.storage.exists(self.image.name):
                self.image.storage.delete(self.image.name)
        except Exception:  # noqa: BLE001
            pass


class PostcardAuditLog(models.Model):
    """管理员操作审计：配置变更 / 条码生成 / 导出 / 记录修改删除 / 签收 / 复核。"""

    event = models.ForeignKey(
        Event, on_delete=models.CASCADE, related_name="postcard_audit_logs", verbose_name="所属活动",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="postcard_audit_logs", verbose_name="操作者",
    )
    action = models.CharField("动作", max_length=32)
    target = models.CharField("对象", max_length=256, blank=True, default="")
    detail = models.JSONField("详情", null=True, blank=True)
    ip = models.GenericIPAddressField("来源 IP", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "events"
        verbose_name = "明信片审计日志"
        verbose_name_plural = "明信片审计日志"
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.action}·{self.target}"
