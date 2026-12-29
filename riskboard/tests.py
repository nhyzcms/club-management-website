"""风控系统后台（riskboard）：单例策略 + 总览数据 + admin 页面。"""
from datetime import timedelta
from unittest.mock import patch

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
        with self.captureOnCommitCallbacks(execute=True):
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
        self.assertIn("总览与开关", body)
        self.assertIn("档位与当前生效状态", body)
        self.assertIn("评分系统", body)
        self.assertIn("已关闭", body)

    def test_post_toggles_switches(self):
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post("/admin/riskboard/riskpolicy/1/change/", {
                "risk_score_enabled": "on",
                "risk_challenge_enabled": "on",
                "challenge_mode": "pow",
                "challenge_difficulty": "12",
                "risk_throttle_rpm": "60",
                "observe_intel_daily_limit": "200",
                "observe_intel_high_band_probability": "50",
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
        self.assertIn("observe_intel_high_band_probability", body)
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


class ScoreSnapshotStoreTest(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(risk_score_enabled=True)

    def test_note_signal_writes_and_updates_same_bucket_snapshot(self):
        from riskboard.models import ScoreSnapshot
        from riskboard.score_store import bucket_start_for

        prefix = "203.0.113.5/32"
        risk_score.note_signal(prefix, "r1_scan")
        snap = ScoreSnapshot.objects.get(prefix=prefix)
        self.assertEqual(snap.bucket_start, bucket_start_for(risk_score._bucket()))
        self.assertEqual(snap.score, 50)
        self.assertEqual(snap.band, "observe")
        self.assertEqual(snap.signals, ["r1_scan"])
        self.assertEqual(snap.categories[0]["cat"], "probe")
        self.assertEqual(snap.categories[0]["points"], 50.0)

        risk_score.note_signal(prefix, "ua_mismatch")  # +60 token → 110 → 截断 100
        self.assertEqual(ScoreSnapshot.objects.filter(prefix=prefix).count(), 1)
        snap.refresh_from_db()
        self.assertEqual(snap.score, 100)
        self.assertEqual(snap.band, "ban")
        self.assertEqual(sorted(snap.signals), ["r1_scan", "ua_mismatch"])
        self.assertEqual({c["cat"] for c in snap.categories}, {"probe", "token"})

    def test_different_buckets_create_separate_rows(self):
        from riskboard.models import ScoreSnapshot
        from riskboard.score_store import record_score_snapshot

        prefix = "198.51.100.7/32"
        current = risk_score._bucket()
        record_score_snapshot(prefix, current - 1, score=40, band="observe", categories=[], signals=["ip_hop"])
        record_score_snapshot(prefix, current, score=60, band="challenge", categories=[], signals=["ip_hop", "new_token_burst"])
        rows = list(ScoreSnapshot.objects.filter(prefix=prefix).order_by("bucket_start"))
        self.assertEqual(len(rows), 2)
        self.assertEqual([r.score for r in rows], [40, 60])
        self.assertEqual(rows[-1].band, "challenge")


class StatsOverviewTest(TestCase):
    def setUp(self):
        from riskboard.score_store import record_score_snapshot

        cache.clear()
        current = risk_score._bucket()
        self.prefix_a = "203.0.113.5/32"
        self.prefix_b = "198.51.100.7/32"
        self.prefix_c = "2001:db8::/64"
        self.prefix_d = "192.0.2.9/32"
        record_score_snapshot(
            self.prefix_a, current - 2, score=40, band="observe",
            categories=[{"cat": "probe", "max": 40, "sum": 40, "points": 40.0}],
            signals=["r2_404_flood"],
        )
        record_score_snapshot(
            self.prefix_a, current, score=90, band="throttle",
            categories=[{"cat": "probe", "max": 50, "sum": 80, "points": 65.0}],
            signals=["r1_scan", "write_burst"],
        )
        record_score_snapshot(
            self.prefix_b, current, score=65, band="challenge",
            categories=[{"cat": "token", "max": 60, "sum": 60, "points": 60.0}],
            signals=["ua_mismatch"],
        )
        record_score_snapshot(
            self.prefix_c, current - 5, score=20, band="allow",
            categories=[{"cat": "token", "max": 20, "sum": 20, "points": 20.0}],
            signals=["new_token_burst"],
        )
        record_score_snapshot(
            self.prefix_d, current - 24 * 26, score=100, band="ban",
            categories=[{"cat": "probe", "max": 50, "sum": 50, "points": 50.0}],
            signals=["r1_scan"],
        )

    def test_collect_stats_cards_and_charts(self):
        data = overview.collect_stats(days=7)
        cards = data["cards"]
        self.assertEqual(cards["total_prefixes"], 4)
        self.assertEqual(cards["active_now"], 2)  # A(当前) + B(当前)
        self.assertEqual(cards["high_risk"], 3)  # A 90 / B 65 / D 100
        self.assertEqual(cards["top_score"], 100)
        self.assertEqual(cards["top_prefix"], self.prefix_d)
        self.assertEqual(cards["active_bans"], 0)

        charts = data["charts"]
        self.assertEqual(len(charts["ops"]["labels"]), 7)
        self.assertEqual(len(charts["daily"]["labels"]), 7)
        self.assertEqual(len(charts["daily"]["datasets"]), 2)
        bands = dict(zip(charts["bands"]["labels"], charts["bands"]["data"]))
        self.assertEqual(bands["放行 0–29"], 1)
        self.assertEqual(bands["观察 30–59"], 0)
        self.assertEqual(bands["挑战 60–79"], 1)
        self.assertEqual(bands["限流 80–99"], 1)
        self.assertEqual(bands["封禁 ≥100"], 1)
        signals = dict(zip(charts["signals"]["labels"], charts["signals"]["data"]))
        self.assertEqual(signals["r1_scan"], 1)  # 7 天内只有 A 当前小时；D 在 26 天前
        self.assertEqual(signals["write_burst"], 1)

    def test_collect_stats_range_30d_includes_old_snapshot(self):
        data = overview.collect_stats(days=30)
        self.assertEqual(len(data["charts"]["daily"]["labels"]), 30)
        signals = dict(zip(data["charts"]["signals"]["labels"], data["charts"]["signals"]["data"]))
        self.assertEqual(signals["r1_scan"], 2)

    def test_history_query_filter_sort_and_pagination(self):
        rows = overview.collect_stats(days=7, query="203.0.113.5")["rows"]
        self.assertEqual([r["prefix"] for r in rows], [self.prefix_a])
        self.assertEqual(rows[0]["last_score"], 90)
        self.assertEqual(rows[0]["last_band"], "throttle")
        self.assertEqual(rows[0]["max_score"], 90)
        self.assertEqual(rows[0]["bucket_count"], 2)
        self.assertEqual(rows[0]["last_signals"], ["r1_scan", "write_burst"])

        ban_rows = overview.collect_stats(band="ban")["rows"]
        self.assertEqual([r["prefix"] for r in ban_rows], [self.prefix_d])

        by_score = overview.collect_stats(sort="score")["rows"]
        self.assertEqual(by_score[0]["prefix"], self.prefix_d)

        by_buckets = overview.collect_stats(sort="buckets")["rows"]
        self.assertEqual(by_buckets[0]["prefix"], self.prefix_a)

        page1 = overview.collect_stats(page=1, page_size=2)
        page2 = overview.collect_stats(page=2, page_size=2)
        self.assertEqual(page1["matched"], 4)
        self.assertEqual(page1["pages"], 2)
        self.assertEqual(len(page1["rows"]), 2)
        self.assertEqual(len(page2["rows"]), 2)
        self.assertTrue(page2["has_prev"])

    def test_row_attaches_observed_intel(self):
        from riskboard.intel_store import record_observation

        record_observation("203.0.113.5", _sample_intel("203.0.113.5"), source="observe")
        rows = overview.collect_stats(query="203.0.113.5")["rows"]
        self.assertIsNotNone(rows[0]["intel"])
        self.assertEqual(rows[0]["intel"].ip, "203.0.113.5")
        self.assertEqual(rows[0]["intel"].country, "美国")
        self.assertEqual(rows[0]["recent"][0]["score"], 90)

    def test_paginated_snapshots_reuse_rollup_and_limit_recent_history(self):
        from riskboard.score_store import record_score_snapshot

        current = risk_score._bucket()
        for offset in range(3, 15):
            record_score_snapshot(
                self.prefix_a, current - offset, score=40, band="observe", categories=[], signals=[],
            )
        with patch.object(overview, "_snapshot_rollup", wraps=overview._snapshot_rollup) as rollup:
            page = overview.collect_stats(query="203.0.113.5")
            overview.collect_stats(query="198.51.100.7")
        rollup.assert_called_once()
        self.assertEqual(len(page["rows"][0]["recent"]), 8)
        self.assertEqual(page["rows"][0]["recent"][0]["score"], 90)

    def test_empty_stats(self):
        from riskboard.models import ScoreSnapshot

        ScoreSnapshot.objects.all().delete()
        data = overview.collect_stats()
        self.assertEqual(data["total_prefixes"], 0)
        self.assertEqual(data["rows"], [])
        self.assertEqual(data["pages"], 1)
        self.assertEqual(data["cards"]["active_now"], 0)
        self.assertEqual(len(data["charts"]["bands"]["data"]), 5)


class StatsAdminPageTest(TestCase):
    def setUp(self):
        from riskboard.score_store import record_score_snapshot

        cache.clear()
        self.admin = User.objects.create_superuser(
            username="stats-admin", password="pw-test-123", email="s@example.com",
        )
        self.client = Client()
        self.client.force_login(self.admin)
        current = risk_score._bucket()
        record_score_snapshot(
            "203.0.113.5/32", current, score=72, band="challenge",
            categories=[{"cat": "probe", "max": 50, "sum": 50, "points": 50.0}],
            signals=["r1_scan"],
        )
        record_score_snapshot(
            "198.51.100.7/32", current - 2, score=100, band="ban",
            categories=[{"cat": "credential", "max": 50, "sum": 50, "points": 50.0}],
            signals=["r3_login_spray"],
        )

    def test_page_renders_stats_charts_and_table(self):
        resp = self.client.get("/admin/riskboard/riskstats/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("风控统计", body)
        self.assertIn("历史最高档位分布", body)
        self.assertIn("所有被打分 IP", body)
        self.assertIn("203.0.113.5/32", body)
        self.assertIn("198.51.100.7/32", body)
        self.assertIn("rk-chart-ops", body)
        self.assertIn("rk-chart-bands", body)
        self.assertIn("chart.umd.min.js", body)
        self.assertIn('id="rk-stats-charts"', body)
        self.assertIn("展开详情", body)

    def test_page_filters_and_empty_state(self):
        resp = self.client.get("/admin/riskboard/riskstats/?q=203.0.113.5")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("匹配 1 个前缀", body)
        self.assertIn("203.0.113.5/32", body)
        # 198.51.100.7/32 只会在「历史最高分」卡片出现一次，表格已不含它
        self.assertEqual(body.count("198.51.100.7/32"), 1)

        resp = self.client.get("/admin/riskboard/riskstats/?band=ban")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertNotIn("203.0.113.5/32", body)
        self.assertIn("198.51.100.7/32", body)

        from riskboard.models import ScoreSnapshot

        ScoreSnapshot.objects.all().delete()
        resp = self.client.get("/admin/riskboard/riskstats/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("还没有历史评分快照", resp.content.decode())

    def test_policy_page_links_to_stats_and_intel_probability(self):
        resp = self.client.get("/admin/riskboard/riskpolicy/1/change/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("/admin/riskboard/riskstats/", body)
        self.assertIn("observe_intel_high_band_probability", body)
