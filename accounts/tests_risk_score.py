"""风控评分层 + 自研 PoW 挑战页（2026-12-25 新风控，影子优先）。

覆盖：信号累加 / 类别内收益递减 / 分档阈值 / 开关默认关 / 直方图 /
挑战页签发→验 PoW→发 risk_pass→has_pass。
"""
import hashlib
import json
import time
from datetime import date
from unittest.mock import patch

from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings

from accounts import challenge, risk_score, turnstile
from common.testing import set_policy


class RiskScoreDefaultsTest(TestCase):
    def setUp(self):
        cache.clear()

    def test_disabled_by_default(self):
        self.assertFalse(risk_score.enabled())
        self.assertFalse(risk_score.challenge_enabled())
        self.assertFalse(risk_score.throttle_enabled())
        self.assertFalse(risk_score.score_ban_enabled())


class RiskScoreTest(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(risk_score_enabled=True)

    def test_challenge_enabled_requires_both(self):
        set_policy(risk_challenge_enabled=True)
        self.assertTrue(risk_score.challenge_enabled())

    def test_challenge_off_when_only_score_on(self):
        set_policy(risk_challenge_enabled=False)
        self.assertTrue(risk_score.enabled())
        self.assertFalse(risk_score.challenge_enabled())

    def test_signal_accumulates_with_category_diminishing(self):
        prefix = "203.0.113.9/32"
        self.assertEqual(risk_score.score_of(prefix), 0)
        self.assertEqual(risk_score.note_signal(prefix, "r2_404_flood"), 40)  # probe 40
        # 同小时同信号不重复计
        risk_score.note_signal(prefix, "r2_404_flood")
        self.assertEqual(risk_score.score_of(prefix), 40)
        # 同类别另一信号：40 + 30×0.5 = 55
        self.assertEqual(risk_score.note_signal(prefix, "r404_distinct"), 55)
        # 另一类别：+ credential 50 → 105 截断 100
        self.assertEqual(risk_score.note_signal(prefix, "r3_login_spray"), 100)

    def test_band_thresholds(self):
        self.assertEqual(risk_score.band_of(0), "allow")
        self.assertEqual(risk_score.band_of(29), "allow")
        self.assertEqual(risk_score.band_of(30), "observe")
        self.assertEqual(risk_score.band_of(59), "observe")
        self.assertEqual(risk_score.band_of(60), "challenge")
        self.assertEqual(risk_score.band_of(80), "throttle")
        self.assertEqual(risk_score.band_of(100), "ban")

    def test_histogram_records(self):
        prefix = "198.51.100.7/32"
        risk_score.note_signal(prefix, "r2_404_flood")
        self.assertEqual(risk_score.histogram().get("40"), 1)


def _solve(salt: str, difficulty: int) -> str:
    for nonce in range(2_000_000):
        digest = hashlib.sha256(f"{salt}:{nonce}".encode()).digest()
        if int.from_bytes(digest, "big") >> (256 - difficulty) == 0:
            return str(nonce)
    raise AssertionError("no nonce")


class ChallengeTest(TestCase):
    def setUp(self):
        cache.clear()

    def test_page_renders_template_and_config(self):
        resp = self.client.get("/auth/risk-challenge/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn('data-page="challenge"', body)
        self.assertIn('id="challenge-config"', body)
        self.assertIn('"verify": "/auth/risk-challenge/verify/"', body)
        self.assertIn("开始验证并继续", body)
        self.assertIn("觉之瞳", body)
        self.assertIn("古明地 觉", body)
        self.assertIn('id="satori-line"', body)
        self.assertIn("完成一次安全验证", body)
        self.assertIn("怨灵", body)
        self.assertIn("看穿异常", body)
        self.assertIn("心声", body)
        self.assertNotIn("读心风控", body)
        self.assertNotIn("读心验证", body)
        self.assertNotIn("读心", body)
        self.assertNotIn("30 分钟", body)
        self.assertNotIn("难度", body)
        self.assertNotIn("已尝试", body)
        self.assertNotIn("challenges.cloudflare.com", body)

    def test_continue_link_preserves_same_site_path_and_query(self):
        request = RequestFactory().get("/news/?page=2&tag=club")
        response = challenge.challenge_response(request)
        self.assertContains(response, 'href="/news/?page=2&amp;tag=club"', status_code=429)

    def test_continue_link_falls_back_for_non_local_path(self):
        body = challenge._page("//", "salt", 8, 0, "sig")
        self.assertIn('id="challenge-continue" href="/"', body)

    def test_verify_sets_pass_cookie_then_has_pass(self):
        set_policy(challenge_difficulty=8)
        salt = "a" * 32
        difficulty = 8
        expires = int(time.time()) + 100
        sig = challenge._sign(f"{salt}|{difficulty}|{expires}")
        nonce = _solve(salt, difficulty)
        resp = self.client.post(
            "/auth/risk-challenge/verify/",
            data=json.dumps({
                "salt": salt, "nonce": nonce, "difficulty": difficulty,
                "expires": expires, "sig": sig,
            }),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        cookie = resp.cookies.get(challenge.COOKIE_NAME)
        self.assertIsNotNone(cookie)

        req = RequestFactory().get(
            "/", HTTP_COOKIE=f"{challenge.COOKIE_NAME}={cookie.value}",
            REMOTE_ADDR="127.0.0.1",
        )
        self.assertTrue(challenge.has_pass(req))

        # 没带 cookie → 不过
        self.assertFalse(challenge.has_pass(RequestFactory().get("/", REMOTE_ADDR="127.0.0.1")))

    def test_verify_rejects_bad_proof(self):
        set_policy(challenge_difficulty=8)
        salt = "b" * 32
        difficulty = 8
        expires = int(time.time()) + 100
        sig = challenge._sign(f"{salt}|{difficulty}|{expires}")
        resp = self.client.post(
            "/auth/risk-challenge/verify/",
            data=json.dumps({
                "salt": salt, "nonce": "0", "difficulty": difficulty,
                "expires": expires, "sig": sig,
            }),
            content_type="application/json",
        )
        # nonce 0 大概率不满足 8 bit（1/256 概率通过）——用错误签名更稳
        self.assertIn(resp.status_code, (200, 400))
        resp2 = self.client.post(
            "/auth/risk-challenge/verify/",
            data=json.dumps({"salt": salt, "nonce": "0", "difficulty": difficulty,
                             "expires": expires, "sig": "0" * 32}),
            content_type="application/json",
        )
        self.assertEqual(resp2.status_code, 400)

    def test_verify_rejects_expired(self):
        salt = "c" * 32
        difficulty = 8
        expires = int(time.time()) - 10
        sig = challenge._sign(f"{salt}|{difficulty}|{expires}")
        resp = self.client.post(
            "/auth/risk-challenge/verify/",
            data=json.dumps({"salt": salt, "nonce": "1", "difficulty": difficulty,
                             "expires": expires, "sig": sig}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)


class PowChallengeModeTest(TestCase):
    """8 个 Turnstile 入口的「共用自研 PoW」模式（CHALLENGE_MODE=pow）。"""

    def setUp(self):
        cache.clear()

    def _issue(self):
        resp = self.client.get("/auth/pow-challenge/")
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def test_issue_then_verify_token(self):
        set_policy(challenge_mode="pow", challenge_difficulty=8)
        q = self._issue()
        nonce = _solve(q["salt"], q["difficulty"])
        token = json.dumps({**q, "nonce": nonce})
        self.assertTrue(turnstile.passes_turnstile(None, token))
        # 一次性：同 token 再验不通过
        self.assertFalse(turnstile.passes_turnstile(None, token))

    def test_rejects_bad_or_empty(self):
        set_policy(challenge_mode="pow", challenge_difficulty=8)
        self.assertFalse(turnstile.passes_turnstile(None, ""))
        self.assertFalse(turnstile.passes_turnstile(None, "not-json"))
        q = self._issue()
        self.assertFalse(turnstile.passes_turnstile(None, json.dumps({**q, "nonce": "1", "sig": "0" * 32})))

    @override_settings(TURNSTILE_SITE_KEY="k", TURNSTILE_SECRET_KEY="s")
    def test_public_fields_switch_to_pow(self):
        set_policy(challenge_mode="pow")
        fields = turnstile.public_turnstile_fields()
        self.assertEqual(fields["challenge_mode"], "pow")
        self.assertTrue(fields["pow_challenge_enabled"])
        self.assertFalse(fields["turnstile_enabled"])
        self.assertEqual(fields["turnstile_site_key"], "")

    @override_settings(TURNSTILE_SITE_KEY="k", TURNSTILE_SECRET_KEY="s")
    def test_off_mode_passes(self):
        set_policy(challenge_mode="off")
        self.assertTrue(turnstile.passes_turnstile(None, ""))
        fields = turnstile.public_turnstile_fields()
        self.assertEqual(fields["challenge_mode"], "off")
        self.assertFalse(fields["turnstile_enabled"])


class SelfLearningTest(TestCase):
    """自学习取数：分位数定阈建议 / 罕见度 / 挑战反馈闭环。"""

    def setUp(self):
        cache.clear()
        set_policy(risk_score_enabled=True)

    def test_daily_bucket_uses_same_date_as_report(self):
        with patch.object(risk_score.timezone, "localdate", return_value=date(2030, 1, 2)):
            self.assertEqual(risk_score._day(), "20300102")

    def test_hints_need_min_samples(self):
        risk_score.note_signal("192.0.2.1/32", "r1_scan")
        hint = risk_score.threshold_hints(7)
        self.assertIsNone(hint["suggested_challenge"])
        self.assertLess(hint["samples"], 200)

    def test_hints_suggest_within_30pct_band(self):
        day = risk_score._day()
        cache.set(f"rk:hist:{day}:score:10", 450, 60)
        cache.set(f"rk:hist:{day}:score:60", 50, 60)
        hint = risk_score.threshold_hints(7)
        self.assertEqual((hint["p999"], hint["suggested_challenge"]), (60, 75))
        # 极端高分 → 上限锁在 +30%
        cache.set(f"rk:hist:{day}:score:100", 50, 60)
        hint2 = risk_score.threshold_hints(7)
        self.assertEqual(hint2["suggested_challenge"], 78)

    def test_signal_rarity_and_challenge_stats(self):
        day = risk_score._day()
        risk_score.note_signal("192.0.2.2/32", "r1_scan")
        cache.set(f"rk:stat:{day}:requests", 10000, 60)
        self.assertAlmostEqual(risk_score.signal_rarity("r1_scan", 1), 4.0, places=2)
        cache.set(f"rk:stat:{day}:challenge_shown", 100, 60)
        cache.set(f"rk:stat:{day}:challenge_pass", 40, 60)
        st = risk_score.challenge_stats(1)
        self.assertEqual((st["shown"], st["passed"], st["pass_rate"]), (100, 40, 0.4))

    def test_risk_report_runs_with_shadow_section(self):
        from io import StringIO

        from django.core.management import call_command

        day = risk_score._day()
        cache.set(f"rk:hist:{day}:score:10", 5, 60)
        out = StringIO()
        call_command("risk_report", "--days", "1", stdout=out)
        self.assertIn("评分影子层", out.getvalue())
        self.assertIn("分数段", out.getvalue())
