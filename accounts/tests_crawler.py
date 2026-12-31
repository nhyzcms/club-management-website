"""已验证爬虫有限豁免（2026-12-25）：规则 / FCrDNS / 缓存 / 开关 / 中间件 / R2。"""
from unittest import mock

from django.core.cache import cache
from django.test import RequestFactory, TestCase
from django.utils import timezone

from . import crawler, risk
from .device_token import COOKIE_NAME
from .models import DeviceToken
from .risk import STAT_KEY

GOOGLEBOT_UA = (
    "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
)
BINGBOT_UA = (
    "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)"
)
BAIDU_UA = (
    "Mozilla/5.0 (compatible; Baiduspider/2.0; +http://www.baidu.com/search/spider.html)"
)
CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
)


def _addr(ip):
    import socket

    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]


class DetectRuleTest(TestCase):
    def test_recognises_known_families(self):
        self.assertEqual(crawler.detect_rule(GOOGLEBOT_UA).name, "googlebot")
        self.assertEqual(crawler.detect_rule(BINGBOT_UA).name, "bingbot")
        self.assertEqual(crawler.detect_rule(BAIDU_UA).name, "baiduspider")

    def test_normal_browser_and_empty_ua_are_not_crawlers(self):
        self.assertIsNone(crawler.detect_rule(CHROME_UA))
        self.assertIsNone(crawler.detect_rule(""))
        self.assertIsNone(crawler.detect_rule(None))


class FcrdnsTest(TestCase):
    def test_hostname_suffix_boundary(self):
        self.assertTrue(crawler._hostname_matches("crawl-66-249-66-1.googlebot.com", ("googlebot.com",)))
        self.assertTrue(crawler._hostname_matches("crawl-66-249-66-1.googlebot.com.", ("googlebot.com",)))
        # 后缀必须按点边界匹配：evilgooglebot.com 不能算
        self.assertFalse(crawler._hostname_matches("evilgooglebot.com", ("googlebot.com",)))

    def test_verified_when_reverse_and_forward_agree(self):
        with mock.patch.object(crawler.socket, "gethostbyaddr", return_value=("crawl-1-2-3-4.googlebot.com", [], [])):
            with mock.patch.object(crawler.socket, "getaddrinfo", return_value=_addr("66.249.66.1")):
                self.assertTrue(crawler._fcrdns_ok("66.249.66.1", ("googlebot.com", "google.com")))

    def test_reverse_mismatch_suffix_fails(self):
        with mock.patch.object(crawler.socket, "gethostbyaddr", return_value=("crawler.example.net", [], [])):
            self.assertFalse(crawler._fcrdns_ok("66.249.66.1", ("googlebot.com",)))

    def test_forward_mismatch_fails(self):
        with mock.patch.object(crawler.socket, "gethostbyaddr", return_value=("crawl-1-2-3-4.googlebot.com", [], [])):
            with mock.patch.object(crawler.socket, "getaddrinfo", return_value=_addr("203.0.113.9")):
                self.assertFalse(crawler._fcrdns_ok("66.249.66.1", ("googlebot.com",)))


class VerifiedCrawlerTest(TestCase):
    def setUp(self):
        cache.clear()

    def _req(self, ua, ip="66.249.66.1", path="/", method="get"):
        return getattr(RequestFactory(), method)(path, HTTP_USER_AGENT=ua, REMOTE_ADDR=ip)

    def test_verified_sets_positive_cache_and_counts(self):
        with mock.patch("accounts.crawler._fcrdns_ok", return_value=True) as dns:
            self.assertEqual(crawler.verified_crawler(self._req(GOOGLEBOT_UA)), "googlebot")
        dns.assert_called_once()
        day = timezone.localdate().strftime("%Y%m%d")
        self.assertEqual(int(cache.get(STAT_KEY.format(day=day, name="crawler_verified")) or 0), 1)
        # 第二次命中缓存，不再 DNS
        with mock.patch("accounts.crawler._fcrdns_ok") as dns2:
            self.assertEqual(crawler.verified_crawler(self._req(GOOGLEBOT_UA)), "googlebot")
        dns2.assert_not_called()

    def test_failed_lookup_is_negative_cached(self):
        with mock.patch("accounts.crawler._fcrdns_ok", return_value=False) as dns:
            self.assertEqual(crawler.verified_crawler(self._req(GOOGLEBOT_UA)), "")
        self.assertEqual(dns.call_count, 1)
        with mock.patch("accounts.crawler._fcrdns_ok", return_value=True) as dns2:
            self.assertEqual(crawler.verified_crawler(self._req(GOOGLEBOT_UA)), "")
        dns2.assert_not_called()

    def test_normal_ua_never_dns(self):
        with mock.patch("accounts.crawler._fcrdns_ok") as dns:
            self.assertEqual(crawler.verified_crawler(self._req(CHROME_UA)), "")
        dns.assert_not_called()

    def test_budget_exhaustion_skips_lookup(self):
        with mock.patch("accounts.crawler._budget_ok", return_value=False):
            with mock.patch("accounts.crawler._fcrdns_ok") as dns:
                self.assertEqual(crawler.verified_crawler(self._req(GOOGLEBOT_UA)), "")
        dns.assert_not_called()

    def test_exempt_for_only_get_public_paths(self):
        with mock.patch("accounts.crawler._fcrdns_ok", return_value=True):
            self.assertEqual(crawler.exempt_for(self._req(GOOGLEBOT_UA, path="/news/")), "googlebot")
            self.assertEqual(crawler.exempt_for(self._req(GOOGLEBOT_UA, path="/news/", method="post")), "")
            self.assertEqual(crawler.exempt_for(self._req(GOOGLEBOT_UA, path="/auth/csrf/")), "")
            self.assertEqual(crawler.exempt_for(self._req(GOOGLEBOT_UA, path="/admin/login/")), "")


class CrawlerMiddlewareTest(TestCase):
    """开关默认关：行为不变、只计数；打开后：已验证爬虫不发号。"""

    def setUp(self):
        cache.clear()

    def test_default_off_keeps_issuing_and_counts(self):
        with mock.patch("accounts.crawler._fcrdns_ok", return_value=True):
            resp = self.client.get("/healthz/", HTTP_USER_AGENT=GOOGLEBOT_UA)
        self.assertIn(COOKIE_NAME, resp.cookies)      # 默认仍发号（行为不变）
        self.assertEqual(DeviceToken.objects.count(), 1)
        day = timezone.localdate().strftime("%Y%m%d")
        self.assertEqual(
            int(cache.get(STAT_KEY.format(day=day, name="crawler_verified")) or 0), 1
        )

    def test_enabled_skips_issuing_for_verified_crawler(self):
        from common.testing import set_policy

        set_policy(crawler_exempt_enabled=True)
        with mock.patch("accounts.crawler._fcrdns_ok", return_value=True):
            resp = self.client.get("/healthz/", HTTP_USER_AGENT=GOOGLEBOT_UA)
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(COOKIE_NAME, resp.cookies)
        self.assertEqual(DeviceToken.objects.count(), 0)

    def test_enabled_still_issues_for_normal_browser(self):
        from common.testing import set_policy

        set_policy(crawler_exempt_enabled=True)
        resp = self.client.get("/healthz/", HTTP_USER_AGENT=CHROME_UA)
        self.assertIn(COOKIE_NAME, resp.cookies)

    def test_enabled_does_not_exempt_post(self):
        from common.testing import set_policy

        set_policy(crawler_exempt_enabled=True)
        with mock.patch("accounts.crawler._fcrdns_ok", return_value=True):
            resp = self.client.post("/healthz/", HTTP_USER_AGENT=GOOGLEBOT_UA)
        self.assertIn(COOKIE_NAME, resp.cookies)

    def test_enabled_does_not_exempt_auth_path(self):
        from django.test import Client

        from common.testing import set_policy

        set_policy(crawler_exempt_enabled=True)
        with mock.patch("accounts.crawler._fcrdns_ok", return_value=True):
            resp = Client().get("/auth/csrf/", HTTP_USER_AGENT=GOOGLEBOT_UA)
        self.assertIn(COOKIE_NAME, resp.cookies)


class CrawlerR2Test(TestCase):
    def setUp(self):
        cache.clear()

    def _run(self, verified, enabled):
        from common.testing import set_policy

        set_policy(crawler_exempt_enabled=enabled)
        req = RequestFactory().get("/missing/")
        if verified:
            req.crawler_verified = "googlebot"
        ctx = risk.ResponseContext(
            request=req, status_code=404, ip="66.249.66.1",
            prefix="66.249.66.1/32", path="/missing/",
        )
        from .risk_rules import R2FloodRule

        R2FloodRule().run(ctx)
        key = f"rk:r4:f:66.249.66.1/32:{risk._bucket(risk.FLOOD_FAST_WINDOW)}"
        return cache.get(key)

    def test_verified_crawler_404_not_counted_when_enabled(self):
        self.assertIsNone(self._run(verified=True, enabled=True))

    def test_crawler_404_counted_when_disabled(self):
        self.assertEqual(self._run(verified=True, enabled=False), 1)

    def test_normal_request_404_counted_when_enabled(self):
        self.assertEqual(self._run(verified=False, enabled=True), 1)
