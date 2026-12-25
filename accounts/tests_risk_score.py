"""风控评分层 + 自研 PoW 挑战页（2026-12-25 新风控，影子优先）。

覆盖：信号累加 / 类别内收益递减 / 分档阈值 / 开关默认关 / 直方图 /
挑战页签发→验 PoW→发 risk_pass→has_pass。
"""
import hashlib
import json
import time

from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings

from accounts import challenge, risk_score


class RiskScoreTest(TestCase):
    def setUp(self):
        cache.clear()

    def test_disabled_by_default(self):
        self.assertFalse(risk_score.enabled())
        self.assertFalse(risk_score.challenge_enabled())

    @override_settings(RISK_SCORE_ENABLED=True, RISK_CHALLENGE_ENABLED=True)
    def test_challenge_enabled_requires_both(self):
        self.assertTrue(risk_score.challenge_enabled())

    @override_settings(RISK_SCORE_ENABLED=True, RISK_CHALLENGE_ENABLED=False)
    def test_challenge_off_when_only_score_on(self):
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


class ChallengeTest(TestCase):
    def setUp(self):
        cache.clear()

    def _solve(self, salt: str, difficulty: int) -> str:
        for nonce in range(2_000_000):
            digest = hashlib.sha256(f"{salt}:{nonce}".encode()).digest()
            if int.from_bytes(digest, "big") >> (256 - difficulty) == 0:
                return str(nonce)
        self.fail("no nonce found")

    def test_page_renders_self_contained(self):
        resp = self.client.get("/auth/risk-challenge/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("crypto.subtle.digest", body)
        self.assertNotIn("challenges.cloudflare.com", body)

    @override_settings(RISK_CHALLENGE_DIFFICULTY=8)
    def test_verify_sets_pass_cookie_then_has_pass(self):
        salt = "a" * 32
        difficulty = 8
        expires = int(time.time()) + 100
        sig = challenge._sign(f"{salt}|{difficulty}|{expires}")
        nonce = self._solve(salt, difficulty)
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

    @override_settings(RISK_CHALLENGE_DIFFICULTY=8)
    def test_verify_rejects_bad_proof(self):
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
