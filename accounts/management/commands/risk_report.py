"""风控日报（ADR-0053）：看这一周封了谁、按什么规则、R2 是否该继续开。

用法：

    uv run python manage.py risk_report           # 最近 7 天
    uv run python manage.py risk_report --days 3  # 上线首日看 3 天

数据来源两处，各自回答不同问题：

* **缓存日计数**（``rk:stat:<日期>:<指标>``）—— 回答了「本周有多少请求、404 占比
  多少、命中多少扫描路径」。7 天后自动过期。
* **``RiskBan`` 表** —— 回答了「哪几个网段、因为什么规则、是候选还是真封了」。

只看表会漏掉"没到阈值但很接近"的网段，只看计数又不知道具体是谁——两个一起看。
"""
from __future__ import annotations

from collections import Counter
from datetime import timedelta

from django.core.cache import cache
from django.core.management.base import BaseCommand
from django.utils import timezone

from accounts.models import RiskBan
from accounts.risk import STAT_KEY
from accounts.risk_rules import BAN_RULES

_BASE_METRICS = (
    ("requests", "请求"),
    ("not_found", "404"),
    ("scan_hit", "扫描路径"),
    ("login_spray", "撞库信号"),
    ("flag_token_burst", "发号爆发"),
    ("flag_ip_hop", "令牌跳 IP"),
    ("blocked", "已拦截"),
    ("crawler_verified", "已验证爬虫"),
)
#: 封禁计数项从规则清单派生（加规则不用再来改这里）。
METRICS = _BASE_METRICS + tuple(
    (rule.stat, f"封禁·{rule.label}") for rule in BAN_RULES.values()
)


class Command(BaseCommand):
    help = "输出风控计分与封禁台账摘要（只读）。"

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=7, help="回看天数（默认 7）")

    def handle(self, *args, **options):
        days = max(1, int(options["days"]))
        today = timezone.localdate()

        self.stdout.write("== 每日计分 ==")
        header = "日期        " + "".join(f"{label:>10}" for _key, label in METRICS)
        self.stdout.write(header)
        for offset in range(days - 1, -1, -1):
            day = (today - timedelta(days=offset)).strftime("%Y%m%d")
            values = []
            for key, _label in METRICS:
                try:
                    values.append(int(cache.get(STAT_KEY.format(day=day, name=key)) or 0))
                except Exception:
                    values.append(0)
            self.stdout.write(f"{day:<12}" + "".join(f"{v:>10}" for v in values))

        requests = sum(
            int(cache.get(STAT_KEY.format(day=(today - timedelta(days=o)).strftime("%Y%m%d"), name="requests")) or 0)
            for o in range(days)
        )
        not_found = sum(
            int(cache.get(STAT_KEY.format(day=(today - timedelta(days=o)).strftime("%Y%m%d"), name="not_found")) or 0)
            for o in range(days)
        )
        if requests:
            self.stdout.write(
                f"\n{days} 天合计：请求 {requests}，404 {not_found}（{not_found / requests:.1%}）"
            )
        else:
            self.stdout.write("\n缓存里没有计分（刚重启 / 缓存已过期 / 总闸关闭）。")

        since = timezone.now() - timedelta(days=days)
        rows = RiskBan.objects.filter(created_at__gte=since)
        self.stdout.write("\n== 封禁台账（按规则 / 状态） ==")
        counts = Counter(rows.values_list("rule", "status"))
        if not counts:
            self.stdout.write("（无记录）")
        for (rule, status), n in sorted(counts.items()):
            self.stdout.write(f"{rule:<16}{status:<12}{n:>6}")

        self.stdout.write("\n== 命中次数最多的网段 ==")
        top = Counter(rows.values_list("prefix", flat=True)).most_common(10)
        if not top:
            self.stdout.write("（无记录）")
        for prefix, n in top:
            rules = sorted(set(rows.filter(prefix=prefix).values_list("rule", flat=True)))
            self.stdout.write(f"{prefix:<24}{n:>4}  {','.join(rules)}")

        active = RiskBan.objects.filter(
            status=RiskBan.STATUS_ACTIVE, expires_at__gt=timezone.now(),
        ).count()
        self.stdout.write(f"\n当前生效封禁：{active} 条")
