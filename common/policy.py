"""Runtime site policy snapshot.

Operational knobs live in the ``SiteSettings`` singleton. Callers import
``get_policy()`` only — never query the model. Secrets / infra stay in
``config/settings.py`` + ``.env`` (ADR-0010).
"""
from __future__ import annotations

from dataclasses import dataclass, fields

from django.core.cache import cache
from django.db.utils import OperationalError, ProgrammingError
from redis.exceptions import RedisError

CACHE_KEY = "common.site_policy"
CACHE_TTL_SECONDS = 30

# Defaults equal today's previously hardcoded values (behavior-neutral deploy).
DEFAULT_VERIFICATION_ENABLED = True
DEFAULT_CONTENT_REVIEW_ENABLED = True
DEFAULT_REGISTRATION_ENABLED = True
DEFAULT_REGISTER_PER_IP_PER_DAY = 5
DEFAULT_RESEND_VERIFICATION_PER_IP_PER_HOUR = 5
DEFAULT_LOGIN_PER_IP_PER_HOUR = 30
DEFAULT_LOGIN_PER_USERNAME_PER_HOUR = 10
DEFAULT_FEEDBACK_ANON_PER_IP_PER_DAY = 10
DEFAULT_REPORTS_PER_USER_PER_DAY = 10
# 公开受众投票：游客按设备标识判重（ADR-0019），设备号可轮换，故再按
# （IP + 活动）限速兜底。学校 NAT 出口多人共用一个 IP，额度按「一次班会/
# 一节课能投完」估：120/时；现场大型评选可在站点策略里调高。
DEFAULT_PUBLIC_VOTE_PER_IP_PER_HOUR = 120
DEFAULT_AUTHCODE_REDEEM_PER_USER_PER_HOUR = 10
# 社员身份编号（ADR-0025）：自助认领 / 扫码校验开关与限流。
DEFAULT_MEMBER_CLAIM_ENABLED = True
DEFAULT_MEMBER_CLAIM_PER_USER_PER_HOUR = 5
DEFAULT_MEMBER_CLAIM_PER_IP_PER_DAY = 20
DEFAULT_MEMBER_CHECK_PER_IP_PER_HOUR = 60
# 条码载荷查询（查询入口的 12 位签名路径）：现场一个人连扫几十上百张工牌，
# 60/时 会把操作者自己限流掉，所以单独一档、放宽到 300/时。
DEFAULT_MEMBER_LOOKUP_PER_IP_PER_HOUR = 300
# 安全验证（ADR-0026）：邮箱验证码每小时上限（按账号 / 按 IP）
DEFAULT_STEPUP_EMAIL_PER_USER_PER_HOUR = 5
DEFAULT_STEPUP_EMAIL_PER_IP_PER_HOUR = 10
# 设备令牌与风控（ADR-0047 / 0053）：发号配额 + 两条交叉信号阈值 + 拦截开关。
# 只是默认值；观察期结束后按实测 P95 调，不写死在代码里。
DEFAULT_DEVICE_TOKEN_ISSUE_PER_IP_PER_DAY = 10
DEFAULT_NEW_TOKEN_BURST_PER_IP_PER_HOUR = 5
DEFAULT_DEVICE_IP_HOP_PER_DAY = 15
# R2（404 洪水）单独开关：它是四条封禁规则里唯一可能误伤真人的一条（其余三条
# 只对扫描器 / 撞库成立），2026-12-04 起默认开；误杀人工解封。
DEFAULT_RISK_BAN_R2_ENABLED = True
# 已验证搜索引擎爬虫的有限豁免（2026-12-25）：默认关 = 只记 crawler_verified
# 计数观察；打开后已验证爬虫的公开只读请求免发设备令牌、免 R2 404 洪水计分。
DEFAULT_CRAWLER_EXEMPT_ENABLED = False
# 新风控系统（2026-12-25）：评分/挑战/限流/封禁 四档 + 人机校验模式；在后台「风控系统」配置。
DEFAULT_RISK_SCORE_ENABLED = False
DEFAULT_RISK_CHALLENGE_ENABLED = False
DEFAULT_RISK_THROTTLE_ENABLED = False
DEFAULT_RISK_THROTTLE_RPM = 60
DEFAULT_RISK_SCORE_BAN_ENABLED = False
DEFAULT_CHALLENGE_MODE = "turnstile"
DEFAULT_CHALLENGE_DIFFICULTY = 16
# 观察期外部 IP 情报（ipchaxun.com.cn，2026-12-27）：observe 档异步查一次并展示
DEFAULT_OBSERVE_INTEL_ENABLED = False
DEFAULT_IPCHAXUN_API_KEY = ""
DEFAULT_OBSERVE_INTEL_DAILY_LIMIT = 200
DEFAULT_OBSERVE_INTEL_HIGH_BAND_PROBABILITY = 50
# 调研作答频控（issue #377）：「一人一份」由 dedupe_key 唯一约束保证；这一层防的是
# 「换设备 / 换 IP 反复提交不同问卷」与「同一出口的脚本高频」。默认值足够一个班在
# 同一 NAT 出口下填完，对脚本是硬上限。
DEFAULT_SURVEY_RESPOND_PER_IP_PER_HOUR = 60
DEFAULT_SURVEY_RESPOND_PER_DEVICE_PER_HOUR = 20
# 问卷文件题上传（匿名可传，审计 #271）：按 IP / 设备号双维限流，
# 另加每日全局字节配额兜住磁盘。一张问卷正常传 1–2 个附件，20/时
# 足够一个班在同一 NAT 出口下填完；额度可在站点策略里按现场调。
DEFAULT_SURVEY_UPLOAD_PER_IP_PER_HOUR = 20
DEFAULT_SURVEY_UPLOAD_PER_DEVICE_PER_HOUR = 20
DEFAULT_SURVEY_UPLOAD_DAILY_BYTES = 200 * 1024 * 1024
DEFAULT_SYNC_UPLOAD_MAX_BYTES = 50 * 1024 * 1024
DEFAULT_TUS_MEDIA_MAX_BYTES = 500 * 1024 * 1024
DEFAULT_COMMENT_MAX_DEPTH = 8
DEFAULT_COMMENTS_ENABLED = True
DEFAULT_DMS_ENABLED = True
# 身份有效期（ADR-0041）：认证/管理员/注册宽限三档期限，天数可后台配置。
DEFAULT_VERIFICATION_VALID_DAYS = 365
DEFAULT_ADMIN_VALID_DAYS = 730
DEFAULT_REGISTRATION_VERIFY_DAYS = 60


@dataclass(frozen=True)
class SitePolicy:
    verification_enabled: bool
    content_review_enabled: bool
    registration_enabled: bool
    register_per_ip_per_day: int
    resend_verification_per_ip_per_hour: int
    login_per_ip_per_hour: int
    login_per_username_per_hour: int
    feedback_anon_per_ip_per_day: int
    reports_per_user_per_day: int
    public_vote_per_ip_per_hour: int
    authcode_redeem_per_user_per_hour: int
    member_claim_enabled: bool
    member_claim_per_user_per_hour: int
    member_claim_per_ip_per_day: int
    member_check_per_ip_per_hour: int
    member_lookup_per_ip_per_hour: int
    stepup_email_per_user_per_hour: int
    stepup_email_per_ip_per_hour: int
    survey_upload_per_ip_per_hour: int
    survey_upload_per_device_per_hour: int
    # 设备令牌与风控（ADR-0047）
    device_token_issue_per_ip_per_day: int
    new_token_burst_per_ip_per_hour: int
    device_ip_hop_per_day: int
    risk_ban_r2_enabled: bool
    crawler_exempt_enabled: bool
    survey_respond_per_ip_per_hour: int
    survey_respond_per_device_per_hour: int
    survey_upload_daily_bytes: int
    sync_upload_max_bytes: int
    tus_media_max_bytes: int
    comments_enabled: bool
    comment_max_depth: int
    dms_enabled: bool
    verification_valid_days: int
    admin_valid_days: int
    registration_verify_days: int
    # 新风控（2026-12-25 · riskboard.RiskPolicy）
    risk_score_enabled: bool
    risk_challenge_enabled: bool
    risk_throttle_enabled: bool
    risk_throttle_rpm: int
    risk_score_ban_enabled: bool
    challenge_mode: str
    challenge_difficulty: int
    observe_intel_enabled: bool
    ipchaxun_api_key: str
    observe_intel_daily_limit: int
    observe_intel_high_band_probability: int

    @classmethod
    def defaults(cls) -> SitePolicy:
        return cls(
            verification_enabled=DEFAULT_VERIFICATION_ENABLED,
            content_review_enabled=DEFAULT_CONTENT_REVIEW_ENABLED,
            registration_enabled=DEFAULT_REGISTRATION_ENABLED,
            register_per_ip_per_day=DEFAULT_REGISTER_PER_IP_PER_DAY,
            resend_verification_per_ip_per_hour=DEFAULT_RESEND_VERIFICATION_PER_IP_PER_HOUR,
            login_per_ip_per_hour=DEFAULT_LOGIN_PER_IP_PER_HOUR,
            login_per_username_per_hour=DEFAULT_LOGIN_PER_USERNAME_PER_HOUR,
            feedback_anon_per_ip_per_day=DEFAULT_FEEDBACK_ANON_PER_IP_PER_DAY,
            reports_per_user_per_day=DEFAULT_REPORTS_PER_USER_PER_DAY,
            public_vote_per_ip_per_hour=DEFAULT_PUBLIC_VOTE_PER_IP_PER_HOUR,
            authcode_redeem_per_user_per_hour=DEFAULT_AUTHCODE_REDEEM_PER_USER_PER_HOUR,
            member_claim_enabled=DEFAULT_MEMBER_CLAIM_ENABLED,
            member_claim_per_user_per_hour=DEFAULT_MEMBER_CLAIM_PER_USER_PER_HOUR,
            member_claim_per_ip_per_day=DEFAULT_MEMBER_CLAIM_PER_IP_PER_DAY,
            member_check_per_ip_per_hour=DEFAULT_MEMBER_CHECK_PER_IP_PER_HOUR,
            member_lookup_per_ip_per_hour=DEFAULT_MEMBER_LOOKUP_PER_IP_PER_HOUR,
            stepup_email_per_user_per_hour=DEFAULT_STEPUP_EMAIL_PER_USER_PER_HOUR,
            stepup_email_per_ip_per_hour=DEFAULT_STEPUP_EMAIL_PER_IP_PER_HOUR,
            survey_upload_per_ip_per_hour=DEFAULT_SURVEY_UPLOAD_PER_IP_PER_HOUR,
            survey_upload_per_device_per_hour=DEFAULT_SURVEY_UPLOAD_PER_DEVICE_PER_HOUR,
            device_token_issue_per_ip_per_day=DEFAULT_DEVICE_TOKEN_ISSUE_PER_IP_PER_DAY,
            new_token_burst_per_ip_per_hour=DEFAULT_NEW_TOKEN_BURST_PER_IP_PER_HOUR,
            device_ip_hop_per_day=DEFAULT_DEVICE_IP_HOP_PER_DAY,
            risk_ban_r2_enabled=DEFAULT_RISK_BAN_R2_ENABLED,
            crawler_exempt_enabled=DEFAULT_CRAWLER_EXEMPT_ENABLED,
            survey_respond_per_ip_per_hour=DEFAULT_SURVEY_RESPOND_PER_IP_PER_HOUR,
            survey_respond_per_device_per_hour=DEFAULT_SURVEY_RESPOND_PER_DEVICE_PER_HOUR,
            survey_upload_daily_bytes=DEFAULT_SURVEY_UPLOAD_DAILY_BYTES,
            sync_upload_max_bytes=DEFAULT_SYNC_UPLOAD_MAX_BYTES,
            tus_media_max_bytes=DEFAULT_TUS_MEDIA_MAX_BYTES,
            comments_enabled=DEFAULT_COMMENTS_ENABLED,
            comment_max_depth=DEFAULT_COMMENT_MAX_DEPTH,
            dms_enabled=DEFAULT_DMS_ENABLED,
            verification_valid_days=DEFAULT_VERIFICATION_VALID_DAYS,
            admin_valid_days=DEFAULT_ADMIN_VALID_DAYS,
            registration_verify_days=DEFAULT_REGISTRATION_VERIFY_DAYS,
            risk_score_enabled=DEFAULT_RISK_SCORE_ENABLED,
            risk_challenge_enabled=DEFAULT_RISK_CHALLENGE_ENABLED,
            risk_throttle_enabled=DEFAULT_RISK_THROTTLE_ENABLED,
            risk_throttle_rpm=DEFAULT_RISK_THROTTLE_RPM,
            risk_score_ban_enabled=DEFAULT_RISK_SCORE_BAN_ENABLED,
            challenge_mode=DEFAULT_CHALLENGE_MODE,
            challenge_difficulty=DEFAULT_CHALLENGE_DIFFICULTY,
            observe_intel_enabled=DEFAULT_OBSERVE_INTEL_ENABLED,
            ipchaxun_api_key=DEFAULT_IPCHAXUN_API_KEY,
            observe_intel_daily_limit=DEFAULT_OBSERVE_INTEL_DAILY_LIMIT,
            observe_intel_high_band_probability=DEFAULT_OBSERVE_INTEL_HIGH_BAND_PROBABILITY,
        )


# 缓存无 TTL（``timeout=None``），而 dataclass 字段会随发版增删。旧快照反序列化后
# 仍是 ``SitePolicy`` 实例，但 ``__dict__`` 与当前字段集不一致——直接返回会让读新
# 字段的调用方抛 ``AttributeError``（实测：新增作答频控字段后，生产上
# ``POST /activities/<pk>/respond/`` 因节流器初始化读缺失字段而全量 500）。
# 缓存是派生物，形状不符就重建，代价只是一次 DB 读。
_POLICY_FIELDS = frozenset(f.name for f in fields(SitePolicy))


def format_byte_cap(n: int) -> str:
    """Human label for an upload cap (e.g. ``50MB``) used in error text."""
    if n >= 1024 * 1024 and n % (1024 * 1024) == 0:
        return f"{n // (1024 * 1024)}MB"
    if n >= 1024 and n % 1024 == 0:
        return f"{n // 1024}KB"
    return f"{n} 字节"


def _snapshot(rows) -> SitePolicy:
    """把四张策略表的行组装成一个 ``SitePolicy``。

    ``rows`` 是 ``{"auth": ..., "rate": ..., "upload": ..., "content": ...}``，
    任一项可以是 ``None``（表里还没建行 / 迁移未跑）——那时用该字段的默认值，
    而不是整份回落 defaults。这样「只配了频控、没配上传」也能正常工作。
    """
    auth = rows.get("auth")
    rate = rows.get("rate")
    upload = rows.get("upload")
    content = rows.get("content")
    risk = rows.get("risk")

    def pick(row, name, default):
        return getattr(row, name, default) if row is not None else default

    return SitePolicy(
        verification_enabled=pick(
            auth, "verification_enabled", DEFAULT_VERIFICATION_ENABLED,
        ),
        content_review_enabled=pick(
            content, "content_review_enabled", DEFAULT_CONTENT_REVIEW_ENABLED,
        ),
        registration_enabled=pick(
            auth, "registration_enabled", DEFAULT_REGISTRATION_ENABLED,
        ),
        register_per_ip_per_day=pick(
            rate, "register_per_ip_per_day", DEFAULT_REGISTER_PER_IP_PER_DAY,
        ),
        resend_verification_per_ip_per_hour=pick(
            rate, "resend_verification_per_ip_per_hour",
            DEFAULT_RESEND_VERIFICATION_PER_IP_PER_HOUR,
        ),
        login_per_ip_per_hour=pick(
            rate, "login_per_ip_per_hour", DEFAULT_LOGIN_PER_IP_PER_HOUR,
        ),
        login_per_username_per_hour=pick(
            rate, "login_per_username_per_hour", DEFAULT_LOGIN_PER_USERNAME_PER_HOUR,
        ),
        feedback_anon_per_ip_per_day=pick(
            rate, "feedback_anon_per_ip_per_day", DEFAULT_FEEDBACK_ANON_PER_IP_PER_DAY,
        ),
        reports_per_user_per_day=pick(
            rate, "reports_per_user_per_day", DEFAULT_REPORTS_PER_USER_PER_DAY,
        ),
        public_vote_per_ip_per_hour=pick(
            rate, "public_vote_per_ip_per_hour", DEFAULT_PUBLIC_VOTE_PER_IP_PER_HOUR,
        ),
        authcode_redeem_per_user_per_hour=pick(
            rate, "authcode_redeem_per_user_per_hour",
            DEFAULT_AUTHCODE_REDEEM_PER_USER_PER_HOUR,
        ),
        member_claim_enabled=pick(
            auth, "member_claim_enabled", DEFAULT_MEMBER_CLAIM_ENABLED,
        ),
        member_claim_per_user_per_hour=pick(
            rate, "member_claim_per_user_per_hour",
            DEFAULT_MEMBER_CLAIM_PER_USER_PER_HOUR,
        ),
        member_claim_per_ip_per_day=pick(
            rate, "member_claim_per_ip_per_day", DEFAULT_MEMBER_CLAIM_PER_IP_PER_DAY,
        ),
        member_check_per_ip_per_hour=pick(
            rate, "member_check_per_ip_per_hour", DEFAULT_MEMBER_CHECK_PER_IP_PER_HOUR,
        ),
        member_lookup_per_ip_per_hour=pick(
            rate, "member_lookup_per_ip_per_hour", DEFAULT_MEMBER_LOOKUP_PER_IP_PER_HOUR,
        ),
        stepup_email_per_user_per_hour=pick(
            rate, "stepup_email_per_user_per_hour", DEFAULT_STEPUP_EMAIL_PER_USER_PER_HOUR,
        ),
        stepup_email_per_ip_per_hour=pick(
            rate, "stepup_email_per_ip_per_hour", DEFAULT_STEPUP_EMAIL_PER_IP_PER_HOUR,
        ),
        survey_upload_per_ip_per_hour=pick(
            rate, "survey_upload_per_ip_per_hour", DEFAULT_SURVEY_UPLOAD_PER_IP_PER_HOUR,
        ),
        survey_upload_per_device_per_hour=pick(
            rate, "survey_upload_per_device_per_hour",
            DEFAULT_SURVEY_UPLOAD_PER_DEVICE_PER_HOUR,
        ),
        device_token_issue_per_ip_per_day=pick(
            rate, "device_token_issue_per_ip_per_day",
            DEFAULT_DEVICE_TOKEN_ISSUE_PER_IP_PER_DAY,
        ),
        new_token_burst_per_ip_per_hour=pick(
            rate, "new_token_burst_per_ip_per_hour",
            DEFAULT_NEW_TOKEN_BURST_PER_IP_PER_HOUR,
        ),
        device_ip_hop_per_day=pick(
            rate, "device_ip_hop_per_day", DEFAULT_DEVICE_IP_HOP_PER_DAY,
        ),
        risk_ban_r2_enabled=pick(
            rate, "risk_ban_r2_enabled", DEFAULT_RISK_BAN_R2_ENABLED,
        ),
        crawler_exempt_enabled=pick(
            rate, "crawler_exempt_enabled", DEFAULT_CRAWLER_EXEMPT_ENABLED,
        ),
        survey_respond_per_ip_per_hour=pick(
            rate, "survey_respond_per_ip_per_hour", DEFAULT_SURVEY_RESPOND_PER_IP_PER_HOUR,
        ),
        survey_respond_per_device_per_hour=pick(
            rate, "survey_respond_per_device_per_hour",
            DEFAULT_SURVEY_RESPOND_PER_DEVICE_PER_HOUR,
        ),
        survey_upload_daily_bytes=pick(
            upload, "survey_upload_daily_bytes", DEFAULT_SURVEY_UPLOAD_DAILY_BYTES,
        ),
        sync_upload_max_bytes=pick(
            upload, "sync_upload_max_bytes", DEFAULT_SYNC_UPLOAD_MAX_BYTES,
        ),
        tus_media_max_bytes=pick(
            upload, "tus_media_max_bytes", DEFAULT_TUS_MEDIA_MAX_BYTES,
        ),
        comments_enabled=pick(content, "comments_enabled", DEFAULT_COMMENTS_ENABLED),
        comment_max_depth=pick(content, "comment_max_depth", DEFAULT_COMMENT_MAX_DEPTH),
        dms_enabled=pick(content, "dms_enabled", DEFAULT_DMS_ENABLED),
        verification_valid_days=pick(
            auth, "verification_valid_days", DEFAULT_VERIFICATION_VALID_DAYS,
        ),
        admin_valid_days=pick(auth, "admin_valid_days", DEFAULT_ADMIN_VALID_DAYS),
        registration_verify_days=pick(
            auth, "registration_verify_days", DEFAULT_REGISTRATION_VERIFY_DAYS,
        ),
        risk_score_enabled=pick(risk, "risk_score_enabled", DEFAULT_RISK_SCORE_ENABLED),
        risk_challenge_enabled=pick(risk, "risk_challenge_enabled", DEFAULT_RISK_CHALLENGE_ENABLED),
        risk_throttle_enabled=pick(risk, "risk_throttle_enabled", DEFAULT_RISK_THROTTLE_ENABLED),
        risk_throttle_rpm=pick(risk, "risk_throttle_rpm", DEFAULT_RISK_THROTTLE_RPM),
        risk_score_ban_enabled=pick(risk, "risk_score_ban_enabled", DEFAULT_RISK_SCORE_BAN_ENABLED),
        challenge_mode=pick(risk, "challenge_mode", DEFAULT_CHALLENGE_MODE),
        challenge_difficulty=pick(risk, "challenge_difficulty", DEFAULT_CHALLENGE_DIFFICULTY),
        observe_intel_enabled=pick(risk, "observe_intel_enabled", DEFAULT_OBSERVE_INTEL_ENABLED),
        ipchaxun_api_key=pick(risk, "ipchaxun_api_key", DEFAULT_IPCHAXUN_API_KEY),
        observe_intel_daily_limit=pick(
            risk, "observe_intel_daily_limit", DEFAULT_OBSERVE_INTEL_DAILY_LIMIT,
        ),
        observe_intel_high_band_probability=pick(
            risk, "observe_intel_high_band_probability",
            DEFAULT_OBSERVE_INTEL_HIGH_BAND_PROBABILITY,
        ),
    )


def get_policy() -> SitePolicy:
    """Return the cached site-policy snapshot.

    五张表各读一行（都按 pk=1）。表里没行时该领域回落默认值，不是整份回落——
    「只配了频控、没配上传」是合法状态。
    """
    try:
        cached = cache.get(CACHE_KEY)
    except RedisError:
        cached = None
    if isinstance(cached, SitePolicy) and set(vars(cached)) == _POLICY_FIELDS:
        return cached
    from .models import (
        AuthPolicy,
        ContentPolicy,
        RateLimitPolicy,
        UploadPolicy,
    )

    try:
        from riskboard.models import RiskPolicy

        rows = {
            "auth": AuthPolicy.objects.filter(pk=1).first(),
            "rate": RateLimitPolicy.objects.filter(pk=1).first(),
            "upload": UploadPolicy.objects.filter(pk=1).first(),
            "content": ContentPolicy.objects.filter(pk=1).first(),
            "risk": RiskPolicy.objects.filter(pk=1).first(),
        }
    except (OperationalError, ProgrammingError):
        return SitePolicy.defaults()
    policy = _snapshot(rows)
    try:
        cache.set(CACHE_KEY, policy, timeout=CACHE_TTL_SECONDS)
    except RedisError:
        pass
    return policy


def invalidate_policy_cache() -> None:
    try:
        cache.delete(CACHE_KEY)
    except RedisError:
        pass
