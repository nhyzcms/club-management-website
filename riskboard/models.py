"""风控系统开关（2026-12-25 新风控 · 后台可配）。

单例表（pk 恒为 1）；保存后自动清 ``common.policy`` 缓存，立即生效。
读取入口统一走 ``common.policy.get_policy()``（见 SitePolicy 的 risk_* 字段）。
"""
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from common.models import _SingletonPolicy

CHALLENGE_MODE_CHOICES = (
    ("turnstile", "Turnstile（Cloudflare）"),
    ("pow", "自研 PoW"),
    ("off", "关闭"),
)


class RiskPolicy(_SingletonPolicy):
    """风控系统总开关与分档处置开关。"""

    risk_score_enabled = models.BooleanField(
        "启用评分系统",
        default=False,
        help_text=(
            "总开关。开启后按 IP 前缀（IPv4 /32、IPv6 /64）在 1 小时窗口内累积信号分，"
            "并写分数直方图；关闭则信号不再计分。"
        ),
    )
    risk_challenge_enabled = models.BooleanField(
        "启用挑战页（60–79 分）",
        default=False,
        help_text=(
            "分数落 challenge 档、且该 IP 前缀没有有效 risk_pass 时："
            "浏览器导航请求返回自研 PoW 挑战页。需先启用评分系统。"
        ),
    )
    risk_throttle_enabled = models.BooleanField(
        "启用限流（80–99 分）",
        default=False,
        help_text=(
            "分数落 throttle 档时启用真实限流：匿名非豁免请求每分钟最多 N 次"
            "（N = 下面的限流阈值），超出回 429 + Retry-After（到下一分钟）。"
            "豁免 /auth/ /admin/ /static/ /media/ 与已登录用户。需先启用评分系统。"
        ),
    )
    risk_throttle_rpm = models.PositiveSmallIntegerField(
        "限流阈值（每分钟请求数）",
        default=60,
        validators=[MinValueValidator(1), MaxValueValidator(600)],
        help_text=(
            "throttle 档（80–99 分）下每个 IP 前缀每分钟允许的匿名非豁免请求数；"
            "超出回 429，未超限正常放行。默认 60。"
        ),
    )
    risk_score_ban_enabled = models.BooleanField(
        "启用评分封禁（≥100 分）",
        default=False,
        help_text=(
            "分数落 ban 档时落一条 RiskBan（规则 r9_score，阶梯 1h → 6h → 1d）并返回 403。"
            "只作用于匿名请求（已登录用户豁免）。需先启用评分系统。"
        ),
    )
    challenge_mode = models.CharField(
        "人机校验模式（8 个入口）",
        max_length=16,
        choices=CHALLENGE_MODE_CHOICES,
        default="turnstile",
        help_text=(
            "注册 / 密码重置 / 找回密码 / 重发认证邮件 / 游客投票 / 明信片登记 / "
            "明信片建议 / 匿名反馈 这 8 个入口用哪套人机校验。"
        ),
    )
    challenge_difficulty = models.PositiveSmallIntegerField(
        "PoW 难度（bit）",
        default=16,
        validators=[MinValueValidator(8), MaxValueValidator(24)],
        help_text=(
            "仅自研 PoW 使用：浏览器要找 nonce 使 sha256(salt:nonce) 前 N bit 为 0。"
            "16 bit 手机一般 <1 秒；越大越慢。"
        ),
    )
    observe_intel_enabled = models.BooleanField(
        "启用观察期情报查询（ipchaxun）",
        default=False,
        help_text=(
            "开启后：某 IP 前缀进入观察档（30–59 分）时，异步向 ipchaxun.com.cn 查询一次 "
            "IP 情报（归属地/ASN/代理分/威胁情报），缓存 24h，在「评分状态」页展示。"
            "只读观察，不改分档、不拦截。"
        ),
    )
    ipchaxun_api_key = models.CharField(
        "IPCHAXUN API Key",
        max_length=128,
        blank=True,
        default="",
        help_text=(
            "ipchaxun Open API Key（ipk_live_…）。留空则走免 Key 公开接口"
            "（匿名限流 60 次/分钟，不稳定）。"
        ),
    )
    observe_intel_daily_limit = models.PositiveSmallIntegerField(
        "观察情报每日查询上限",
        default=200,
        validators=[MinValueValidator(1), MaxValueValidator(5000)],
        help_text="每天最多调用 ipchaxun 的次数（按自然日计，缓存里的计数器自动过期）。",
    )
    class Meta:
        verbose_name = "风控开关"
        verbose_name_plural = "风控开关"

class RiskStatus(RiskPolicy):
    """虚模型（proxy）：只给 Django admin「风控状态」页当挂靠点，不建表、不读本表数据。"""

    class Meta:
        proxy = True
        verbose_name = "评分状态"
        verbose_name_plural = "评分状态"


class ObservedIP(models.Model):
    """已经向 ipchaxun 查过情报的 IP（「风控系统 → IP 情报」页的数据源）。

    每次成功查到情报（观察档异步查询 / 安全中心登录定位 / 缓存回填）都会 upsert 一条，
    按 IP 去重、保留最近一次的完整情报与累计观察次数。
    """

    SOURCE_OBSERVE = "observe"
    SOURCE_GEOLOCATE = "geolocate"
    SOURCE_BACKFILL = "backfill"
    SOURCE_LABELS = {
        SOURCE_OBSERVE: "观察档",
        SOURCE_GEOLOCATE: "登录定位",
        SOURCE_BACKFILL: "缓存回填",
    }

    ip = models.CharField("IP", max_length=64, unique=True)
    prefix = models.CharField("触发前缀", max_length=80, blank=True, default="")
    source = models.CharField("最近来源", max_length=16, default=SOURCE_OBSERVE)
    sources = models.JSONField("来源统计", default=dict, blank=True)
    seen_count = models.PositiveIntegerField("观察次数", default=1)
    intel = models.JSONField("情报数据", default=dict, blank=True)

    # 反规范化字段：检索、筛选、排序与概览统计（也方便 admin 直接展示）
    ip_type = models.CharField("IP 类型", max_length=32, blank=True, default="")
    asn_number = models.IntegerField("ASN 号", null=True, blank=True)
    asn_name = models.CharField("ASN 名称", max_length=200, blank=True, default="")
    country = models.CharField("国家/地区", max_length=80, blank=True, default="")
    country_code = models.CharField("国家代码", max_length=8, blank=True, default="")
    region = models.CharField("省/州", max_length=80, blank=True, default="")
    city = models.CharField("城市", max_length=80, blank=True, default="")
    proxy_score = models.IntegerField("代理风险分", null=True, blank=True)
    is_hosting = models.BooleanField("数据中心/托管", null=True, blank=True)
    threat_listed = models.BooleanField("威胁情报标记", default=False)
    threat_level = models.CharField("威胁等级", max_length=16, blank=True, default="")

    first_seen = models.DateTimeField("首次观察", default=timezone.now)
    last_seen = models.DateTimeField("最近观察", default=timezone.now, db_index=True)

    class Meta:
        ordering = ("-last_seen",)
        verbose_name = "IP 情报"
        verbose_name_plural = "IP 情报"

    def __str__(self):
        return str(self.ip)

    @property
    def source_labels(self) -> list[str]:
        labels = self.SOURCE_LABELS
        try:
            items = sorted((self.sources or {}).items(), key=lambda kv: str(kv[0]))
        except Exception:  # pragma: no cover
            return []
        return [f"{labels.get(str(k), k)}×{v}" for k, v in items]
