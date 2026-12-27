"""风控系统开关（2026-12-25 新风控 · 后台可配）。

单例表（pk 恒为 1）；保存后自动清 ``common.policy`` 缓存，立即生效。
读取入口统一走 ``common.policy.get_policy()``（见 SitePolicy 的 risk_* 字段）。
"""
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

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
