"""风控封禁规则清单（声明式，ADR-0053）。

这张表是「有哪些封禁规则」的**唯一清单**：规则标识 / 后台显示名 / 作用范围 /
阶梯时长 / 可选的政策开关。以下消费方全部从它派生，不用逐处改：

* ``RiskBan.RULE_CHOICES``（后台筛选、表单选项）→ ``RULE_CHOICES``
* ``accounts.risk.create_ban`` / ``activate`` → 阶梯取 ``BanRule.ladder``
* ``accounts.risk.should_block`` → 作用范围取 ``BanRule.scope``，由
  ``accounts.risk.SCOPE_MATCHERS`` 决定实际挡哪些路径
* ``manage.py risk_report`` 的封禁计数项 → ``BanRule.stat`` + ``label``

加一条「封禁类」规则只需要三步：

1. 在下面的 ``BAN_RULES`` 加一条 ``BanRule``；
2. 在 ``accounts/risk.py`` 写一个 handler 函数，登记进对应的 handler 表
   （``RESPONSE_HANDLERS`` / ``LOGIN_FAILURE_HANDLERS`` / ``DEVICE_FLAG_HANDLERS``）；
3. 在 ``accounts/tests_risk_ban.py`` 加该规则的用例（契约测试会自动覆盖它）。

要点：

* ``policy_switch`` 是 ``common.policy.SitePolicy`` 里的布尔字段名，用来**单独关掉**
  这条规则（关掉后命中只写 candidate 行、不拦）。没有就填 ``None``——跟全局总闸
  ``RISK_BAN`` 走（或永远生效）。
* ``scope`` 的值必须注册在 ``accounts.risk.SCOPE_MATCHERS`` 里（契约测试会检查）；
  写错不会「默默按全站封」，``should_block`` 对未知 scope 直接不拦（fail-open）。
* 阶梯：30 天内同规则第 N 次犯（只数生效过的），取第 N 档；超出取最后一档。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

#: 封禁作用范围（实际拦哪些路径见 accounts/risk.py 的 SCOPE_MATCHERS）。
SCOPE_ALL = "all"
SCOPE_LOGIN = "login"


@dataclass(frozen=True)
class BanRule:
    name: str                        # 规则标识（写进 RiskBan.rule）
    label: str                       # 后台显示名
    scope: str                       # 作用范围：SCOPE_ALL / SCOPE_LOGIN
    ladder: tuple[timedelta, ...]    # 30 天内第 N 次犯 → 第 N 档封禁时长（超出取末档）
    policy_switch: str | None = None  # SitePolicy 的布尔字段名；None = 不单独设开关

    @property
    def stat(self) -> str:
        """日报计数名：r1_scan → ban_r1（与历史统计 key 保持一致）。"""
        return "ban_" + self.name.split("_")[0]


BAN_RULES: dict[str, BanRule] = {
    "r1_scan": BanRule(
        "r1_scan", "扫描敏感路径", SCOPE_ALL,
        (timedelta(hours=24), timedelta(days=7), timedelta(days=30)),
    ),
    "r2_404_flood": BanRule(
        "r2_404_flood", "404 洪水", SCOPE_ALL,
        (timedelta(hours=1), timedelta(hours=6), timedelta(days=1), timedelta(days=7)),
        policy_switch="risk_ban_r2_enabled",
    ),
    "r3_login_spray": BanRule(
        "r3_login_spray", "登录撞库/喷洒", SCOPE_LOGIN,
        (timedelta(hours=1), timedelta(hours=6), timedelta(days=1)),
    ),
    "r6_ua_mismatch": BanRule(
        "r6_ua_mismatch", "设备令牌 UA 不符", SCOPE_ALL,
        (timedelta(hours=1), timedelta(hours=6), timedelta(days=1)),
    ),
    # 2026-12-25 新风控：评分层封禁（≥100 分）落台账号。开关在后台「风控系统」→ RiskPolicy.risk_score_ban_enabled。
    "r9_score": BanRule(
        "r9_score", "风控评分超阈值", SCOPE_ALL,
        (timedelta(hours=1), timedelta(hours=6), timedelta(days=1)),
    ),
}

#: 供 ``RiskBan.RULE_CHOICES`` 用（顺序与 BAN_RULES 一致，值必须保持历史字符串不变）。
RULE_CHOICES = tuple((rule.name, rule.label) for rule in BAN_RULES.values())
