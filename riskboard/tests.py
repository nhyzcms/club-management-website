"""风控系统后台（riskboard）：单例策略 + 总览数据 + admin 页面。"""
from datetime import timedelta

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from accounts import risk_score
from accounts.models import RiskBan
from common.policy import get_policy, invalidate_policy_cache
from common.testing import set_policy

from . import overview
from .models import RiskPolicy


class RiskPolicyModelTest(TestCase):
    def setUp(self):
        cache.clear()

    def test_defaults_when_no_row(self):
        policy = get_policy()
        self.assertFalse(policy.risk_score_enabled)
        self.assertFalse(policy.risk_challenge_enabled)
        self.assertFalse(policy.risk_throttle_enabled)
        self.assertFalse(policy.risk_score_ban_enabled)
        self.assertEqual(policy.challenge_mode, "turnstile")
        self.assertEqual(policy.challenge_difficulty, 16)

    def test_save_is_singleton_and_invalidates_cache(self):
        self.assertFalse(get_policy().risk_score_enabled)  # 先缓存一份
        row = RiskPolicy(pk=99, risk_score_enabled=True, challenge_mode="pow",
                         challenge_difficulty=12)
        row.save()
        self.assertEqual(row.pk, 1)
        self.assertEqual(RiskPolicy.objects.count(), 1)
        policy = get_policy()
        self.assertTrue(policy.risk_score_enabled)
        self.assertEqual(policy.challenge_mode, "pow")
        self.assertEqual(policy.challenge_difficulty, 12)

    def test_set_policy_roundtrip(self):
        set_policy(risk_score_enabled=True, risk_throttle_enabled=True)
        self.assertTrue(risk_score.enabled())
        self.assertTrue(risk_score.throttle_enabled())
        self.assertFalse(risk_score.challenge_enabled())

    def test_challenge_mode_from_policy(self):
        from accounts import turnstile

        set_policy(challenge_mode="pow")
        self.assertTrue(turnstile.is_pow_mode())
        self.assertEqual(turnstile.challenge_mode(), "pow")
        set_policy(challenge_mode="off")
        self.assertTrue(turnstile.passes_turnstile(None, ""))


class OverviewTest(TestCase):
    def setUp(self):
        cache.clear()

    def test_collect_reads_metrics_and_policy(self):
        today = timezone.localdate().strftime("%Y%m%d")
        cache.set(f"rk:stat:{today}:requests", 42, 60)
        cache.set(f"rk:stat:{today}:throttled", 3, 60)
        set_policy(risk_score_enabled=True, risk_throttle_enabled=True)
        data = overview.collect(days=1)
        self.assertTrue(data["score_enabled"])
        self.assertTrue(data["throttle_enabled"])
        self.assertFalse(data["score_ban_enabled"])
        self.assertEqual(data["throttled_today"], 3)
        metrics = {m["key"]: m for m in data["metrics"]}
        self.assertEqual(metrics["requests"]["today"], 42)
        self.assertEqual(metrics["requests"]["week"], 42)
        self.assertEqual(data["challenge_mode"], "turnstile")
        bands = {b["name"]: b for b in data["bands"]}
        self.assertTrue(bands["throttle"]["enabled"])
        self.assertFalse(bands["challenge"]["enabled"])

    def test_overview_shows_ban_counts(self):
        prefix = "203.0.113.9/32"
        RiskBan.objects.create(
            prefix=prefix, rule="r9_score", status=RiskBan.STATUS_ACTIVE,
            scope="all", strike=1, expires_at=timezone.now() + timedelta(hours=1),
        )
        data = overview.collect(days=1)
        self.assertEqual(data["active_bans"], 1)
        self.assertEqual(len(data["recent_bans"]), 1)


@override_settings(RISK_BAN_ENABLED=True)
class AdminPageTest(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_superuser(
            username="risk-admin", password="pw-test-123", email="a@example.com",
        )
        self.client = Client()
        self.client.force_login(self.admin)

    def test_changelist_redirects_to_change(self):
        resp = self.client.get("/admin/riskboard/riskpolicy/")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/admin/riskboard/riskpolicy/1/change/", resp["Location"])

    def test_change_page_renders_overview_and_form(self):
        resp = self.client.get("/admin/riskboard/riskpolicy/1/change/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("风控系统", body)
        self.assertIn("档位与当前生效状态", body)
        self.assertIn("评分系统", body)
        self.assertIn("已关闭", body)

    def test_post_toggles_switches(self):
        resp = self.client.post("/admin/riskboard/riskpolicy/1/change/", {
            "risk_score_enabled": "on",
            "risk_challenge_enabled": "on",
            "challenge_mode": "pow",
            "challenge_difficulty": "12",
            "risk_throttle_rpm": "60",
            "observe_intel_daily_limit": "200",
        })
        self.assertEqual(resp.status_code, 302)
        row = RiskPolicy.objects.get(pk=1)
        self.assertTrue(row.risk_score_enabled)
        self.assertTrue(row.risk_challenge_enabled)
        self.assertFalse(row.risk_throttle_enabled)
        self.assertEqual(row.challenge_mode, "pow")
        self.assertEqual(row.challenge_difficulty, 12)
        policy = get_policy()
        self.assertTrue(policy.risk_score_enabled)
        self.assertFalse(policy.risk_score_ban_enabled)
        self.assertEqual(policy.challenge_mode, "pow")


class ActiveScoresTest(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(risk_score_enabled=True)

    def test_lists_prefixes_sorted_with_categories_and_signals(self):
        p1 = "203.0.113.5/32"
        p2 = "198.51.100.7/32"
        risk_score.note_signal(p1, "r1_scan")  # probe 50
        risk_score.note_signal(p2, "new_token_burst")  # token 20
        risk_score.note_signal(p2, "ip_hop")  # token 30 → 30 + 0.5*(50-30) = 40
        rows = risk_score.active_scores()
        self.assertEqual([r["prefix"] for r in rows], [p1, p2])
        self.assertEqual(rows[0]["score"], 50)
        self.assertEqual(rows[0]["band"], "observe")
        self.assertIn("r1_scan", rows[0]["signals"])
        self.assertEqual(rows[1]["score"], 40)
        self.assertEqual(rows[1]["band"], "observe")
        self.assertEqual({c["cat"] for c in rows[1]["categories"]}, {"token"})
        self.assertEqual(sorted(rows[1]["signals"]), ["ip_hop", "new_token_burst"])

    def test_ipv6_prefix_survives_key_parsing(self):
        p6 = "2001:db8:abcd::/64"
        risk_score.note_signal(p6, "r1_scan")
        rows = risk_score.active_scores()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["prefix"], p6)
        self.assertEqual(rows[0]["score"], 50)

    def test_no_scores_when_disabled_or_empty(self):
        set_policy(risk_score_enabled=False)
        self.assertEqual(risk_score.note_signal("203.0.113.9/32", "r1_scan"), 0)
        self.assertEqual(risk_score.active_scores(), [])

    def test_day_signal_counts(self):
        risk_score.note_signal("203.0.113.5/32", "r1_scan")
        risk_score.note_signal("203.0.113.6/32", "r1_scan")
        risk_score.note_signal("203.0.113.7/32", "write_burst")
        self.assertEqual(
            risk_score.day_signal_counts(), {"r1_scan": 2, "write_burst": 1},
        )


class ScoreStatusAdminTest(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_superuser(
            username="score-admin", password="pw-test-123", email="a@example.com",
        )
        self.client = Client()
        self.client.force_login(self.admin)

    def test_page_renders_scores_and_filters(self):
        set_policy(risk_score_enabled=True)
        risk_score.note_signal("203.0.113.5/32", "r1_scan")
        resp = self.client.get("/admin/riskboard/riskstatus/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("评分状态", body)
        self.assertIn("203.0.113.5/32", body)
        self.assertIn("r1_scan", body)
        self.assertIn("probe", body)

        resp = self.client.get("/admin/riskboard/riskstatus/?q=198.51")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("203.0.113.5/32", resp.content.decode())
        self.assertIn("没有匹配", resp.content.decode())

    def test_page_empty_state_and_disabled_banner(self):
        resp = self.client.get("/admin/riskboard/riskstatus/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("没有任何 IP 前缀被记分", body)
        self.assertIn("评分系统当前处于关闭状态", body)

    def test_policy_page_links_to_score_status(self):
        resp = self.client.get("/admin/riskboard/riskpolicy/1/change/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("/admin/riskboard/riskstatus/", resp.content.decode())


class ObserveIntelAdminTest(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_superuser(
            username="intel-admin", password="pw-test-123", email="intel@example.com",
        )
        self.client = Client()
        self.client.force_login(self.admin)

    def test_score_page_shows_intel(self):
        from accounts import observe_intel

        set_policy(risk_score_enabled=True, observe_intel_enabled=True)
        prefix = "203.0.113.5/32"
        risk_score.note_signal(prefix, "r1_scan")
        cache.set(observe_intel.intel_key(prefix), {
            "ip": "203.0.113.5", "type": "datacenter", "type_reason": "hosting ASN",
            "proxy_score": 50, "is_hosting": True,
            "asn": {"number": 64500, "name": "EXAMPLE-AS", "info": "示例云"},
            "country": {"code": "US", "name": "美国"},
            "threat": {"listed": False, "score": 0, "level": "low"},
            "risk_factors": ["hosting"],
            "fetched_at": "2026-12-27T04:00:00+08:00",
        }, 3600)
        resp = self.client.get("/admin/riskboard/riskstatus/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("观察情报", body)
        self.assertIn("datacenter", body)
        self.assertIn("示例云", body)
        self.assertIn("proxy_score 50", body)

    def test_policy_page_has_intel_fields(self):
        resp = self.client.get("/admin/riskboard/riskpolicy/1/change/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("observe_intel_enabled", body)
        self.assertIn("ipchaxun_api_key", body)
        self.assertIn("observe_intel_daily_limit", body)
        self.assertIn("观察期情报", body)


def _sample_intel(ip="203.0.113.5", **overrides):
    intel = {
        "ip": ip,
        "addr": "203.0.113.0/24",
        "type": "datacenter",
        "type_reason": "托管 ASN",
        "type_confidence": 90,
        "type_sources": [{"name": "内置托管 ASN 规则", "evidence": "AS64500"}],
        "proxy_score": 50,
        "is_hosting": True,
        "asn": {"number": 64500, "name": "EXAMPLE-AS", "info": "示例云"},
        "country": {"code": "US", "name": "美国"},
        "registered_country": {"code": "US", "name": "美国"},
        "continent": {"code": "NA", "name": "北美洲"},
        "origin": {
            "type": "native", "registered_country": "US", "actual_country": "US",
            "asn_country": "US", "registry": "arin", "allocated_date": "2020-01-01",
            "source": "nro-delegated", "reason": "一致",
        },
        "subdivision": "California",
        "city": "Los Angeles",
        "geo_cn": {"division_full": "", "division_short": "", "division_code": None, "isp": "Example"},
        "location": {
            "latitude": 34.05, "longitude": -118.24, "time_zone": "America/Los_Angeles",
            "accuracy_radius": 5000,
        },
        "network_intel": {
            "bgp": {"prefix": "203.0.113.0/24", "asns": [64500], "country_code": "US",
                    "registry": "arin", "allocated_at": "2020-01-01"},
            "rdap": {"name": "EXAMPLE", "handle": "NET-203-0-113", "type": "ALLOCATED",
                     "country_code": "US", "start_address": "203.0.113.0",
                     "end_address": "203.0.113.255"},
            "peeringdb": {"asn": 64500, "name": "Example Network", "info_type": "Content",
                          "website": "https://example.com", "updated_at": "2026-12-01T00:00:00Z"},
        },
        "threat": {"listed": False, "score": 0, "level": "low", "updated_at": "2026-12-27T00:00:00Z"},
        "risk_factors": ["hosting", "proxy_score"],
        "risk_factor_details": [
            {"code": "hosting", "label": "数据中心或托管网络特征", "level": "medium", "detail": "托管"},
        ],
        "fetched_at": "2026-12-27T04:00:00+08:00",
    }
    intel.update(overrides)
    return intel


class ObservedIPStoreTest(TestCase):
    def test_record_creates_with_denormalized_fields(self):
        from riskboard.intel_store import record_observation

        row = record_observation(
            "203.0.113.5", _sample_intel(), source="observe", prefix="203.0.113.5/32",
            seen_at="2026-12-27T04:00:00+08:00",
        )
        self.assertIsNotNone(row)
        self.assertEqual(row.ip, "203.0.113.5")
        self.assertEqual(row.prefix, "203.0.113.5/32")
        self.assertEqual(row.source, "observe")
        self.assertEqual(row.sources, {"observe": 1})
        self.assertEqual(row.seen_count, 1)
        self.assertEqual(row.ip_type, "datacenter")
        self.assertEqual(row.asn_number, 64500)
        self.assertEqual(row.asn_name, "EXAMPLE-AS")
        self.assertEqual(row.country, "美国")
        self.assertEqual(row.country_code, "US")
        self.assertEqual(row.region, "California")
        self.assertEqual(row.city, "Los Angeles")
        self.assertEqual(row.proxy_score, 50)
        self.assertTrue(row.is_hosting)
        self.assertFalse(row.threat_listed)
        self.assertEqual(row.threat_level, "low")
        self.assertEqual(row.intel["geo_cn"]["isp"], "Example")
        self.assertEqual(row.intel["risk_factor_details"][0]["label"], "数据中心或托管网络特征")

    def test_second_observation_updates_counts_and_keeps_prefix(self):
        from riskboard.intel_store import record_observation

        record_observation("203.0.113.5", _sample_intel(), source="observe", prefix="203.0.113.5/32")
        row = record_observation(
            "203.0.113.5", _sample_intel(proxy_score=80, type="proxy"),
            source="geolocate", prefix="",
        )
        self.assertEqual(row.seen_count, 2)
        self.assertEqual(row.sources, {"observe": 1, "geolocate": 1})
        self.assertEqual(row.source, "geolocate")
        self.assertEqual(row.prefix, "203.0.113.5/32")
        self.assertEqual(row.proxy_score, 80)
        self.assertEqual(row.ip_type, "proxy")
        self.assertEqual(row.source_labels, ["登录定位×1", "观察档×1"])

    def test_only_create_skips_existing(self):
        from riskboard.intel_store import record_observation

        record_observation("203.0.113.5", _sample_intel(proxy_score=80), source="observe")
        row = record_observation(
            "203.0.113.5", _sample_intel(proxy_score=10), source="backfill", only_create=True,
        )
        self.assertEqual(row.seen_count, 1)
        self.assertEqual(row.proxy_score, 80)
        self.assertEqual(row.sources, {"observe": 1})

    def test_empty_ip_returns_none(self):
        from riskboard.intel_store import record_observation

        self.assertIsNone(record_observation("", {"type": "datacenter"}))


class IntelOverviewTest(TestCase):
    def setUp(self):
        from riskboard.intel_store import record_observation

        self.rows = [
            record_observation("203.0.113.5", _sample_intel("203.0.113.5"), source="observe"),
            record_observation(
                "198.51.100.7",
                _sample_intel(
                    "198.51.100.7", type="residential", proxy_score=10, is_hosting=False,
                    threat={"listed": True, "score": 90, "level": "high"},
                    asn={"number": 64501, "name": "HOME-ISP", "info": "家庭宽带"},
                    country={"code": "CN", "name": "中国"},
                    subdivision="江苏", city="南京",
                ),
                source="geolocate",
            ),
            record_observation(
                "2001:db8::5",
                _sample_intel(
                    "2001:db8::5", type="mobile", proxy_score=None, is_hosting=None,
                    country={"code": "JP", "name": "日本"},
                    asn={"number": 64502, "name": "MOBILE-NET", "info": ""},
                    threat={"listed": False, "score": 0, "level": "low"},
                ),
                source="observe",
            ),
        ]

    def test_collect_stats_and_distributions(self):
        data = overview.collect_intel()
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["hits"], 3)
        self.assertEqual(data["hosting"], 1)
        self.assertEqual(data["listed"], 1)
        self.assertEqual(data["high_proxy"], 1)
        self.assertEqual({t["ip_type"]: t["c"] for t in data["types"]},
                         {"datacenter": 1, "residential": 1, "mobile": 1})
        self.assertIn("中国", [c["country"] for c in data["countries"]])
        self.assertEqual(len(data["asns"]), 3)
        levels = {l["threat_level"]: l["c"] for l in data["levels"]}
        self.assertEqual(levels["high"], 1)
        self.assertEqual(data["factors"][0][0], "hosting")

    def test_collect_query_filter_and_sort(self):
        self.assertEqual(overview.collect_intel(query="203.0.113.5")["matched"], 1)
        self.assertEqual(overview.collect_intel(query="64501")["matched"], 1)
        self.assertEqual(overview.collect_intel(query="南京")["matched"], 1)
        self.assertEqual(overview.collect_intel(query="HOME-ISP")["matched"], 1)
        self.assertEqual(overview.collect_intel(ip_type="residential")["matched"], 1)
        risk_rows = overview.collect_intel(sort="risk")["rows"]
        self.assertEqual([r.ip for r in risk_rows], ["203.0.113.5", "198.51.100.7", "2001:db8::5"])
        self.assertEqual(overview.collect_intel(sort="first")["sort"], "first")
        self.assertEqual(overview.collect_intel(query="不存在")["matched"], 0)


class IntelAdminPageTest(TestCase):
    def setUp(self):
        from riskboard.intel_store import record_observation

        cache.clear()
        self.admin = User.objects.create_superuser(
            username="intel-page-admin", password="pw-test-123", email="i@example.com",
        )
        self.client = Client()
        self.client.force_login(self.admin)
        record_observation("203.0.113.5", _sample_intel(), source="observe", prefix="203.0.113.5/32")
        record_observation(
            "198.51.100.7",
            _sample_intel(
                "198.51.100.7", type="residential", country={"code": "CN", "name": "中国"},
                subdivision="江苏", city="南京", asn={"number": 64501, "name": "HOME-ISP", "info": ""},
                threat={"listed": True, "score": 90, "level": "high"},
            ),
            source="geolocate",
        )

    def test_page_renders_cards_table_and_detail(self):
        resp = self.client.get("/admin/riskboard/observedip/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("IP 情报", body)
        self.assertIn("203.0.113.5", body)
        self.assertIn("198.51.100.7", body)
        self.assertIn("南京", body)
        self.assertIn("HOME-ISP", body)
        self.assertIn("观察档×1", body)
        self.assertIn("登录定位×1", body)
        self.assertIn("展开完整情报", body)
        self.assertIn("数据中心或托管网络特征", body)
        self.assertIn("America/Los_Angeles", body)

    def test_page_search_filter_and_empty_state(self):
        resp = self.client.get("/admin/riskboard/observedip/?q=南京")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("198.51.100.7", body)
        self.assertNotIn("203.0.113.5", body)

        resp = self.client.get("/admin/riskboard/observedip/?q=no-such-ip")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("没有符合当前筛选条件", resp.content.decode())

        resp = self.client.get("/admin/riskboard/observedip/?type=residential&sort=risk")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("198.51.100.7", resp.content.decode())

    def test_page_empty_state_and_readonly(self):
        from riskboard.models import ObservedIP

        ObservedIP.objects.all().delete()
        resp = self.client.get("/admin/riskboard/observedip/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("还没有观察过任何 IP", resp.content.decode())
        resp = self.client.get("/admin/riskboard/observedip/add/")
        self.assertEqual(resp.status_code, 403)

    def test_policy_page_links_to_intel_page(self):
        resp = self.client.get("/admin/riskboard/riskpolicy/1/change/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("/admin/riskboard/observedip/", resp.content.decode())


class BackfillIntelCommandTest(TestCase):
    def setUp(self):
        cache.clear()

    def test_backfill_from_cache_is_idempotent(self):
        from django.core.management import call_command

        from accounts import observe_intel
        from riskboard.models import ObservedIP

        cache.set(observe_intel.intel_key("203.0.113.5/32"), _sample_intel("203.0.113.5"), 3600)
        cache.set(observe_intel.intel_key("198.51.100.7"), _sample_intel("198.51.100.7"), 3600)
        call_command("backfill_observed_ips")
        self.assertEqual(ObservedIP.objects.count(), 2)
        row = ObservedIP.objects.get(ip="203.0.113.5")
        self.assertEqual(row.source, "backfill")
        self.assertEqual(row.prefix, "203.0.113.5/32")
        self.assertEqual(row.sources, {"backfill": 1})
        self.assertEqual(ObservedIP.objects.get(ip="198.51.100.7").prefix, "")

        call_command("backfill_observed_ips")
        self.assertEqual(ObservedIP.objects.count(), 2)
        row.refresh_from_db()
        self.assertEqual(row.seen_count, 1)
