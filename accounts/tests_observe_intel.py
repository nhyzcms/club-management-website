"""观察档外部 IP 情报（ipchaxun.com.cn）测试。"""
import json
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from django.core.cache import cache
from django.test import TestCase, override_settings

from accounts import observe_intel, risk_score
from common.testing import set_policy

SAMPLE = {
    "ip": "203.0.113.5",
    "type": "datacenter",
    "type_reason": "ASN 属于已知云服务/托管提供商",
    "proxy_score": 50,
    "is_hosting": True,
    "as": {"number": 64500, "name": "EXAMPLE-AS", "info": "示例云"},
    "country": {"code": "US", "name": "美国"},
    "threat_intel": {"listed": False, "score": 0, "level": "low"},
    "risk_factors": [{"name": "hosting"}],
}


class FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ObserveIntelBase(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(
            risk_score_enabled=True,
            observe_intel_enabled=True,
            ipchaxun_api_key="ipk_live_test",
            observe_intel_daily_limit=5,
        )


class QueryAndNormalizeTest(TestCase):
    def test_query_ip_ipv4_and_ipv6(self):
        self.assertEqual(observe_intel.query_ip("203.0.113.5/32"), "203.0.113.5")
        self.assertEqual(observe_intel.query_ip("2001:db8:abcd::/64"), "2001:db8:abcd::")
        self.assertEqual(observe_intel.query_ip("bad"), "bad")

    def test_fetch_intel_open_api_with_key(self):
        with patch("accounts.observe_intel.urlopen") as m:
            m.return_value = FakeResponse(SAMPLE)
            intel = observe_intel.fetch_intel("203.0.113.5/32")
            req = m.call_args.args[0]
            self.assertIn("/api/v1/open/query?ip=203.0.113.5", req.full_url)
            headers = {k.lower(): v for k, v in req.header_items()}
            self.assertEqual(headers.get("x-api-key"), "ipk_live_test")
            self.assertEqual(intel["type"], "datacenter")
            self.assertEqual(intel["asn"]["number"], 64500)
            self.assertEqual(intel["country"]["name"], "美国")
            self.assertEqual(intel["proxy_score"], 50)
            self.assertTrue(intel["is_hosting"])
            self.assertFalse(intel["threat"]["listed"])
            self.assertEqual(intel["risk_factors"], ["hosting"])
            self.assertIn("fetched_at", intel)

    def test_fetch_intel_public_when_no_key(self):
        set_policy(ipchaxun_api_key="")
        with patch("accounts.observe_intel.urlopen") as m:
            m.return_value = FakeResponse(SAMPLE)
            observe_intel.fetch_intel("203.0.113.5/32")
            req = m.call_args.args[0]
            self.assertIn("/api/v1/query?ip=203.0.113.5", req.full_url)
            headers = {k.lower(): v for k, v in req.header_items()}
            self.assertNotIn("x-api-key", headers)


class ScheduleAndStoreTest(ObserveIntelBase):
    def test_fetch_and_store_caches(self):
        with patch("accounts.observe_intel.urlopen", return_value=FakeResponse(SAMPLE)):
            intel = observe_intel.fetch_and_store("203.0.113.5/32")
        self.assertEqual(intel["type"], "datacenter")
        cached = observe_intel.get_intel("203.0.113.5/32")
        self.assertEqual(cached["asn"]["name"], "EXAMPLE-AS")
        # intel_hit 日计数 +1
        self.assertGreaterEqual(int(cache.get(f"rk:stat:{observe_intel.timezone.localdate():%Y%m%d}:intel_hit") or 0), 1)

    def test_schedule_disabled_does_nothing(self):
        set_policy(observe_intel_enabled=False)
        with patch("accounts.observe_intel.threading.Thread") as t:
            self.assertFalse(observe_intel.schedule("203.0.113.5/32"))
            t.assert_not_called()

    def test_schedule_spawns_once_per_prefix(self):
        with patch("accounts.observe_intel.threading.Thread") as t:
            self.assertTrue(observe_intel.schedule("203.0.113.5/32"))
            self.assertFalse(observe_intel.schedule("203.0.113.5/32"))
            t.assert_called_once()
            args = t.call_args.kwargs
            self.assertEqual(args["args"], ("203.0.113.5/32",))

    def test_schedule_skips_when_intel_cached(self):
        cache.set(observe_intel.intel_key("203.0.113.5/32"), {"type": "datacenter"}, 3600)
        with patch("accounts.observe_intel.threading.Thread") as t:
            self.assertFalse(observe_intel.schedule("203.0.113.5/32"))
            t.assert_not_called()

    def test_schedule_daily_limit(self):
        set_policy(observe_intel_daily_limit=1)
        with patch("accounts.observe_intel.threading.Thread") as t:
            self.assertTrue(observe_intel.schedule("203.0.113.5/32"))
            self.assertFalse(observe_intel.schedule("198.51.100.7/32"))
            self.assertEqual(t.call_count, 1)

    def test_failure_sets_backoff_and_fail_open(self):
        err = HTTPError("https://x", 429, "rate_limited", hdrs=None, fp=None)
        with patch("accounts.observe_intel.urlopen", side_effect=err):
            self.assertIsNone(observe_intel.fetch_and_store("203.0.113.5/32"))
        self.assertIsNotNone(cache.get(observe_intel.BACKOFF_KEY))
        self.assertIsNotNone(cache.get(observe_intel.LAST_ERROR_KEY))
        with patch("accounts.observe_intel.threading.Thread") as t:
            self.assertFalse(observe_intel.schedule("198.51.100.7/32"))
            t.assert_not_called()
        st = observe_intel.status()
        self.assertTrue(st["cooling"])
        self.assertEqual(st["last_error"]["status"], 429)

    def test_network_error_does_not_raise(self):
        with patch("accounts.observe_intel.urlopen", side_effect=OSError("boom")):
            self.assertIsNone(observe_intel.fetch_and_store("203.0.113.5/32"))
        self.assertEqual(observe_intel.get_intel("203.0.113.5/32"), None)

    def test_status_counts(self):
        with patch("accounts.observe_intel.threading.Thread"):
            observe_intel.schedule("203.0.113.5/32")
        st = observe_intel.status()
        self.assertTrue(st["enabled"])
        self.assertEqual(st["limit"], 5)
        self.assertEqual(st["calls_today"], 1)
        self.assertFalse(st["cooling"])


class ObserveBandHookTest(ObserveIntelBase):
    def test_observe_band_triggers_schedule(self):
        with patch("accounts.observe_intel.schedule") as sched:
            risk_score.note_signal("203.0.113.5/32", "r1_scan")  # probe 50 → observe
            sched.assert_called_once_with("203.0.113.5/32")
            sched.reset_mock()
            risk_score.note_signal("198.51.100.9/32", "new_token_burst")  # token 20 → allow
            sched.assert_not_called()

    def test_high_band_uses_probability_schedule(self):
        with patch("accounts.observe_intel.schedule") as low, \
             patch("accounts.observe_intel.schedule_high_band") as high:
            risk_score.note_signal("203.0.113.5/32", "r1_scan")  # 50 → observe → 直接 schedule
            low.assert_called_once_with("203.0.113.5/32")
            high.assert_not_called()
            risk_score.note_signal("203.0.113.5/32", "ua_mismatch")  # +60 token → 110 ban
            high.assert_called_once_with("203.0.113.5/32")
            self.assertEqual(low.call_count, 1)

    @override_settings()
    def test_disabled_risk_score_no_schedule(self):
        set_policy(risk_score_enabled=False)
        with patch("accounts.observe_intel.schedule") as sched:
            risk_score.note_signal("203.0.113.5/32", "r1_scan")
            sched.assert_not_called()


class ObserveIntelScoringTest(ObserveIntelBase):
    """观察档情报加减分：只在观察档套用一次，可正可负，落评分记录。"""

    def _seed_observe(self, prefix="203.0.113.5/32"):
        set_policy(observe_intel_enabled=False)
        risk_score.note_signal(prefix, "r2_404_flood")  # probe 40 → observe
        set_policy(observe_intel_enabled=True)
        self.assertEqual(risk_score.score_of(prefix), 40)

    def test_adjustment_positive_high_threat_capped(self):
        adj, reasons = observe_intel.score_adjustment({
            "threat": {"listed": True, "score": 90, "level": "high"},
            "type": "datacenter", "is_hosting": True, "proxy_score": 80,
            "risk_factors": ["hosting"],
        })
        self.assertEqual(adj, observe_intel.ADJUST_MAX)
        self.assertIn("threat_listed:+20", reasons)

    def test_adjustment_hosting_and_proxy_score(self):
        adj, reasons = observe_intel.score_adjustment({
            "threat": {"listed": False, "score": 0, "level": "low"},
            "type": "datacenter", "is_hosting": True, "proxy_score": 50,
            "risk_factors": ["hosting", "proxy_score"],
        })
        self.assertEqual(adj, 20)  # hosting 10 + proxy_score 10
        self.assertIn("hosting:+10", reasons)
        self.assertIn("proxy_score>=50:+10", reasons)

    def test_adjustment_clean_residential_negative(self):
        adj, reasons = observe_intel.score_adjustment({
            "threat": {"listed": False, "score": 0, "level": "low"},
            "type": "residential", "is_hosting": False, "proxy_score": 5,
            "risk_factors": [], "risk_factor_details": [],
        })
        self.assertEqual(adj, observe_intel.ADJUST_MIN)
        self.assertIn("clean_threat:-5", reasons)
        self.assertIn("trusted_type:-10", reasons)
        self.assertIn("clean_network:-10", reasons)

    def test_adjustment_unknown_intel_is_neutral(self):
        self.assertEqual(observe_intel.score_adjustment({}), (0, []))
        self.assertEqual(observe_intel.score_adjustment({"ip": "203.0.113.5"}), (0, []))

    def test_apply_positive_only_in_observe_once(self):
        from riskboard.models import ScoreEvent, ScoreSnapshot

        prefix = "203.0.113.5/32"
        self._seed_observe(prefix)
        intel = {
            "ip": "203.0.113.5",
            "threat": {"listed": False, "score": 0, "level": "low"},
            "type": "datacenter", "is_hosting": True, "proxy_score": 50,
            "risk_factors": ["hosting", "proxy_score"],
        }
        self.assertEqual(observe_intel.apply_observe_intel(prefix, intel), 20)
        self.assertEqual(risk_score.score_of(prefix), 60)
        self.assertEqual(risk_score.band_of(60), "challenge")
        snap = ScoreSnapshot.objects.get(prefix=prefix)
        self.assertEqual(snap.score, 60)
        self.assertIn({"cat": "intel", "max": 20, "sum": 20, "points": 20.0}, snap.categories)
        event = ScoreEvent.objects.get(prefix=prefix, signal="intel_adjust")
        self.assertEqual(event.points, 20)
        self.assertEqual(event.score_after, 60)
        # 已套用过一次 → 不再叠加
        self.assertEqual(observe_intel.apply_observe_intel(prefix, intel), 0)
        self.assertEqual(risk_score.score_of(prefix), 60)

    def test_apply_negative_drops_below_observe(self):
        from riskboard.models import ScoreEvent

        prefix = "203.0.113.5/32"
        self._seed_observe(prefix)
        intel = {
            "ip": "203.0.113.5",
            "threat": {"listed": False, "score": 0, "level": "low"},
            "type": "residential", "is_hosting": False, "proxy_score": 5,
            "risk_factors": [], "risk_factor_details": [],
        }
        self.assertEqual(observe_intel.apply_observe_intel(prefix, intel), -25)
        self.assertEqual(risk_score.score_of(prefix), 15)
        self.assertEqual(risk_score.band_of(15), "allow")
        event = ScoreEvent.objects.get(prefix=prefix, signal="intel_adjust")
        self.assertEqual(event.points, -25)
        self.assertEqual(event.score_after, 15)

    def test_apply_once_per_bucket_even_while_still_observe(self):
        prefix = "198.51.100.7/32"
        self._seed_observe(prefix)
        intel = {"threat": {"listed": False, "score": 20, "level": "low"}}
        self.assertEqual(observe_intel.apply_observe_intel(prefix, intel), 5)
        self.assertEqual(risk_score.score_of(prefix), 45)
        self.assertEqual(observe_intel.apply_observe_intel(prefix, intel), 0)
        self.assertEqual(risk_score.score_of(prefix), 45)

    def test_apply_noop_when_intel_disabled_or_not_observe(self):
        prefix = "203.0.113.5/32"
        self._seed_observe(prefix)
        intel = {"type": "residential", "is_hosting": False, "proxy_score": 5,
                 "threat": {"listed": False, "score": 0, "level": "low"}, "risk_factors": []}
        set_policy(observe_intel_enabled=False)
        self.assertEqual(observe_intel.apply_observe_intel(prefix, intel), 0)
        set_policy(observe_intel_enabled=True)
        # 低分（allow）不套用
        allow_prefix = "198.51.100.8/32"
        risk_score.note_signal(allow_prefix, "new_token_burst")  # 20
        self.assertEqual(observe_intel.apply_observe_intel(allow_prefix, intel), 0)

    def test_note_signal_applies_cached_intel(self):
        from accounts import observe_intel as oi

        prefix = "203.0.113.5/32"
        cache.set(oi.intel_key(prefix), {
            "ip": "203.0.113.5",
            "threat": {"listed": False, "score": 0, "level": "low"},
            "type": "datacenter", "is_hosting": True, "proxy_score": 50,
            "risk_factors": ["hosting", "proxy_score"],
        }, 3600)
        with patch("accounts.observe_intel.schedule", return_value=False) as sched:
            score = risk_score.note_signal(prefix, "r2_404_flood")
        self.assertEqual(score, 60)
        self.assertEqual(risk_score.score_of(prefix), 60)
        sched.assert_called_once_with(prefix)

    def test_fetch_and_store_applies_adjustment(self):
        prefix = "203.0.113.5/32"
        self._seed_observe(prefix)
        with patch("accounts.observe_intel.urlopen", return_value=FakeResponse(SAMPLE)):
            intel = observe_intel.fetch_and_store(prefix)
        self.assertIsNotNone(intel)
        self.assertEqual(risk_score.score_of(prefix), 60)


class HighBandProbabilityTest(ObserveIntelBase):
    def test_default_probability_is_50(self):
        from common.policy import SitePolicy

        self.assertEqual(SitePolicy.defaults().observe_intel_high_band_probability, 50)
        self.assertEqual(observe_intel.high_band_probability(), 50)

    def test_zero_probability_never_schedules(self):
        set_policy(observe_intel_high_band_probability=0)
        with patch("accounts.observe_intel.schedule") as sched:
            self.assertFalse(observe_intel.schedule_high_band("203.0.113.8/32"))
            sched.assert_not_called()

    def test_probability_roll_and_once_per_hour_bucket(self):
        set_policy(observe_intel_high_band_probability=50)
        with patch("accounts.observe_intel.schedule", return_value=True) as sched,\
             patch("accounts.observe_intel.random.random", return_value=0.9):
            self.assertFalse(observe_intel.schedule_high_band("203.0.113.8/32"))
            sched.assert_not_called()
        with patch("accounts.observe_intel.schedule", return_value=True) as sched,\
             patch("accounts.observe_intel.random.random", return_value=0.1):
            self.assertTrue(observe_intel.schedule_high_band("203.0.113.9/32"))
            sched.assert_called_once_with("203.0.113.9/32")
            # 同一小时桶不重复抽（即使概率掷骰通过）
            sched.reset_mock()
        with patch("accounts.observe_intel.schedule", return_value=True) as sched,\
             patch("accounts.observe_intel.random.random", return_value=0.0):
            self.assertFalse(observe_intel.schedule_high_band("203.0.113.9/32"))
            sched.assert_not_called()

    def test_disabled_never_schedules(self):
        set_policy(observe_intel_enabled=False, observe_intel_high_band_probability=100)
        with patch("accounts.observe_intel.schedule") as sched:
            self.assertFalse(observe_intel.schedule_high_band("203.0.113.8/32"))
            sched.assert_not_called()


class GeolocateViaIpchaxunTest(TestCase):
    """安全中心设备 IP 定位改走 ipchaxun（失败回退 ip2region）。"""

    CN_NANJING = {
        "ip": "114.114.114.114",
        "type": "datacenter",
        "subdivision": "江苏",
        "city": "南京",
        "country": {"code": "CN", "name": "中国"},
        "location": {"latitude": 34.7732, "longitude": 113.722, "time_zone": "Asia/Shanghai"},
    }
    CN_PUDONG = {
        "ip": "183.192.1.1",
        "type": "carrier",
        "subdivision": "上海",
        "city": "浦东新区",
        "country": {"code": "CN", "name": "中国"},
        "location": {"latitude": 31.2222, "longitude": 121.4581, "time_zone": "Asia/Shanghai"},
    }

    def setUp(self):
        cache.clear()

    def test_uses_ipchaxun_and_city_table_coords(self):
        from accounts.geolocate import geolocate

        set_policy(ipchaxun_api_key="ipk_live_test", observe_intel_daily_limit=50)
        with patch("accounts.observe_intel.urlopen", return_value=FakeResponse(self.CN_NANJING)) as m:
            geo = geolocate("114.114.114.114")
        self.assertEqual(m.call_count, 1)
        req = m.call_args.args[0]
        self.assertIn("/api/v1/open/query?ip=114.114.114.114", req.full_url)
        self.assertEqual(geo["country"], "中国")
        self.assertEqual(geo["region"], "江苏")
        self.assertEqual(geo["city"], "南京")
        # 城市坐标表优先（不采信对不上的 API location）
        self.assertAlmostEqual(geo["latitude"], 32.0603, places=3)
        self.assertAlmostEqual(geo["longitude"], 118.7969, places=3)
        # 同一 IP 第二次直接走缓存
        with patch("accounts.observe_intel.urlopen") as m2:
            geo2 = geolocate("114.114.114.114")
            m2.assert_not_called()
        self.assertEqual(geo2, geo)

    def test_uses_api_location_when_city_unknown(self):
        from accounts.geolocate import geolocate

        set_policy(ipchaxun_api_key="ipk_live_test")
        with patch("accounts.observe_intel.urlopen", return_value=FakeResponse(self.CN_PUDONG)):
            geo = geolocate("183.192.1.1")
        self.assertEqual(geo["region"], "上海")
        self.assertEqual(geo["city"], "浦东新区")
        self.assertAlmostEqual(geo["latitude"], 31.2222, places=3)
        self.assertAlmostEqual(geo["longitude"], 121.4581, places=3)

    def test_without_key_uses_ip2region_no_network(self):
        from accounts.geolocate import geolocate

        set_policy(ipchaxun_api_key="")
        with patch("accounts.observe_intel.urlopen") as u, patch(
            "accounts.geolocate._search_ip2region", return_value=("中国", "江苏", "南京")
        ):
            geo = geolocate("114.114.114.114")
            u.assert_not_called()
        self.assertEqual(geo["city"], "南京")
        self.assertAlmostEqual(geo["latitude"], 32.0603, places=3)

    def test_api_failure_falls_back_to_ip2region(self):
        from accounts.geolocate import geolocate

        set_policy(ipchaxun_api_key="ipk_live_test")
        with patch("accounts.observe_intel.urlopen", side_effect=OSError("boom")), patch(
            "accounts.geolocate._search_ip2region", return_value=("中国", "广东", "广州")
        ):
            geo = geolocate("1.2.3.4")
        self.assertEqual(geo["city"], "广州")
        # 失败被记录（退避/失败短缓存），同一 IP 再查不会重复打外网
        with patch("accounts.observe_intel.urlopen") as u, patch(
            "accounts.geolocate._search_ip2region", return_value=("中国", "广东", "广州")
        ):
            geolocate("1.2.3.4")
            u.assert_not_called()

    def test_private_ip_returns_empty_without_lookup(self):
        from accounts.geolocate import geolocate

        with patch("accounts.observe_intel.urlopen") as u:
            self.assertEqual(geolocate("192.168.1.10"), {"city": "", "region": "", "country": "", "latitude": None, "longitude": None})
            u.assert_not_called()
