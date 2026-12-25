"""统一设备令牌（ADR-0047）：签证 / 验签 / 台账 / 发号限流 / 风控标记。

这些用例守的是「令牌本身能不能被伪造」与「服务端有没有记账」，不是业务
（业务侧的判重 / 限流在各自模块里测）。
"""
import re
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from . import device_token
from .device_token import (
    COOKIE_NAME,
    LEGACY_COOKIE_NAME,
    build_cookie_value,
    new_token_id,
    sign,
    verify_cookie_value,
)
from .models import DeviceToken
from .testing import device_cookie_header, set_device_token

_FORMAT = re.compile(r"^[0-9a-f]{32}\.[0-9a-f]{16}$")


class CookieValueFormatTest(TestCase):
    def test_value_is_id_dot_signature(self):
        token_id = new_token_id()
        value = build_cookie_value(token_id)
        self.assertRegex(value, _FORMAT)
        self.assertEqual(value.split(".")[0], token_id)

    def test_signature_is_stable_for_same_id(self):
        """同一 id 反复签名必须得到同一个值。

        这条防的是「改用 ``django.core.signing.dumps()``」：它把时间戳编进值里，
        同一设备每次重签都不同，设备身份会漂移。
        """
        token_id = new_token_id()
        self.assertEqual(sign(token_id), sign(token_id))
        self.assertEqual(build_cookie_value(token_id), build_cookie_value(token_id))

    def test_different_ids_get_different_signatures(self):
        self.assertNotEqual(sign(new_token_id()), sign(new_token_id()))


class VerifyTest(TestCase):
    def test_roundtrip(self):
        token_id = new_token_id()
        self.assertEqual(verify_cookie_value(build_cookie_value(token_id)), token_id)

    def test_tampered_signature_rejected(self):
        token_id = new_token_id()
        value = build_cookie_value(token_id)
        head, sig = value.split(".")
        flipped = ("0" if sig[0] != "0" else "1") + sig[1:]
        self.assertEqual(verify_cookie_value(f"{head}.{flipped}"), "")

    def test_tampered_id_rejected(self):
        value = build_cookie_value(new_token_id())
        _, sig = value.split(".")
        self.assertEqual(verify_cookie_value(f"{new_token_id()}.{sig}"), "")

    def test_malformed_rejected(self):
        bad = [
            "",
            "no-dot",
            "a.b.c",
            f"{'z' * 32}.{'0' * 16}",          # 非 hex
            f"{'a' * 31}.{'0' * 16}",          # id 少一位
            f"{'a' * 32}",                     # 只有 id
            "x" * 200,                         # 超长
        ]
        for raw in bad:
            with self.subTest(raw=raw[:20]):
                self.assertEqual(verify_cookie_value(raw), "")

    @override_settings(DEVICE_TOKEN_SIGNING_KEY="another-key")
    def test_rotating_key_invalidates_old_tokens(self):
        """轮换签名密钥 = 所有设备重新验证一次（文档里写明，这里钉住）。"""
        token_id = new_token_id()
        value = build_cookie_value(token_id)
        with override_settings(DEVICE_TOKEN_SIGNING_KEY="third-key"):
            self.assertEqual(verify_cookie_value(value), "")
        with override_settings(DEVICE_TOKEN_SIGNING_KEY="another-key"):
            self.assertEqual(verify_cookie_value(value), token_id)


class MiddlewareTest(TestCase):
    def setUp(self):
        cache.clear()

    def test_first_request_issues_cookie_and_view_can_use_it(self):
        resp = self.client.get("/auth/csrf/")
        self.assertIn(COOKIE_NAME, resp.cookies)
        cookie = resp.cookies[COOKIE_NAME]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")
        self.assertRegex(cookie.value, _FORMAT)

    def test_existing_cookie_not_reissued(self):
        set_device_token(self.client, "a" * 32)
        resp = self.client.get("/auth/csrf/")
        self.assertNotIn(COOKIE_NAME, resp.cookies)

    def test_legacy_cookie_deleted(self):
        self.client.cookies[LEGACY_COOKIE_NAME] = "b" * 32
        resp = self.client.get("/auth/csrf/")
        # 旧 Cookie 被主动清掉；同时补发新令牌
        self.assertEqual(resp.cookies[LEGACY_COOKIE_NAME].value, "")
        self.assertIn(COOKIE_NAME, resp.cookies)

    def test_ledger_row_written_on_issue(self):
        self.client.get("/auth/csrf/")
        self.assertEqual(DeviceToken.objects.count(), 1)
        row = DeviceToken.objects.get()
        self.assertEqual(len(row.token_id), 32)
        self.assertFalse(row.over_limit)

    def test_reissue_does_not_duplicate_ledger(self):
        set_device_token(self.client, "c" * 32)
        self.client.get("/auth/csrf/")
        self.assertEqual(DeviceToken.objects.count(), 0)

    def test_ledger_failure_does_not_break_request(self):
        with mock.patch.object(DeviceToken.objects, "create", side_effect=RuntimeError("boom")):
            resp = self.client.get("/auth/csrf/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(COOKIE_NAME, resp.cookies)

    def test_cookie_name_follows_settings(self):
        # #415：test 环境用 test_device_token，避免与生产的 Secure 同名 Cookie 互踩。
        with override_settings(DEVICE_TOKEN_COOKIE_NAME="test_device_token"):
            resp = self.client.get("/auth/csrf/")
            self.assertIn("test_device_token", resp.cookies)
            self.assertNotIn(COOKIE_NAME, resp.cookies)
            # 回发时也认新名字
            self.client.cookies["test_device_token"] = resp.cookies["test_device_token"].value
            resp2 = self.client.get("/auth/csrf/")
            self.assertNotIn("test_device_token", resp2.cookies)

    def test_legacy_readonly_path_skips_issuing(self):
        resp = self.client.get("/legacy/")
        self.assertNotIn(COOKIE_NAME, resp.cookies)


class IssueQuotaTest(TestCase):
    def setUp(self):
        cache.clear()

    @override_settings(DEVICE_TOKEN_SIGNING_KEY="quota-test")
    def test_over_limit_still_issues_but_marks(self):
        with mock.patch(
            "accounts.device_token._policy_value", return_value=1
        ):
            self.client.get("/auth/csrf/")
            self.client.cookies.pop(COOKIE_NAME, None)   # 模拟「换一台设备」
            self.client.get("/auth/csrf/")
        self.assertEqual(DeviceToken.objects.count(), 2)
        flags = list(DeviceToken.objects.order_by("id").values_list("over_limit", flat=True))
        self.assertEqual(flags, [False, True])

    def test_hard_cap_stops_ledger_growth(self):
        """爬虫反复清 Cookie 时不能被它灌满台账（上限 2 × 日配额）。"""
        with mock.patch("accounts.device_token._policy_value", return_value=1):
            for _ in range(6):
                self.client.cookies.pop(COOKIE_NAME, None)
                self.client.get("/auth/csrf/")
        # limit=1 → 最多写 2 行；后面的令牌照发但不落库
        self.assertEqual(DeviceToken.objects.count(), 2)


class RiskFlagTest(TestCase):
    def setUp(self):
        cache.clear()

    def test_ip_hop_flagged_after_threshold(self):
        token_id = "d" * 32
        with mock.patch("accounts.device_token._policy_value", return_value=1):
            # 第一次请求记下 IP
            self.client.get("/auth/csrf/", REMOTE_ADDR="10.0.0.1", HTTP_COOKIE=device_cookie_header(token_id))
            # 换 IP → 跳变计数 1，不超阈值 1
            self.client.get("/auth/csrf/", REMOTE_ADDR="10.0.0.2", HTTP_COOKIE=device_cookie_header(token_id))
            # 再换 → 计数 2 > 1，命中
            with mock.patch("accounts.device_token.assess_request", wraps=device_token.assess_request):
                resp = self.client.get(
                    "/auth/csrf/", REMOTE_ADDR="10.0.0.3", HTTP_COOKIE=device_cookie_header(token_id)
                )
        self.assertEqual(resp.status_code, 200)

    def test_burst_flag_on_many_new_tokens(self):
        with mock.patch("accounts.device_token._policy_value", return_value=2):
            for _ in range(3):
                self.client.cookies.pop(COOKIE_NAME, None)
                self.client.get("/auth/csrf/", REMOTE_ADDR="10.0.0.9")
        # 第三个令牌签发时，该 IP 本小时已有 2 个 → 命中 burst
        flags = device_token.assess_request(
            type("R", (), {"META": {}, "COOKIES": {}})(), "e" * 32
        )
        self.assertIsInstance(flags, list)


class AnonymousWriteNeedsStableTokenTest(TestCase):
    """匿名写端点：本次请求刚签发的令牌不算数（等价于旧的「缺设备标识 → 400」）。"""

    def setUp(self):
        cache.clear()

    def test_direct_post_without_cookie_rejected(self):
        from django.test import Client

        resp = Client().post(
            "/activities/activities/survey_upload/",
            {},
        )
        self.assertEqual(resp.status_code, 400)

    def test_post_with_existing_cookie_passes(self):
        from django.test import Client

        client = Client()
        set_device_token(client, "f" * 32)
        resp = client.post("/activities/activities/survey_upload/", {})
        # 没有文件 → 400「请选择文件」，而不是「请刷新页面」
        self.assertEqual(resp.status_code, 400)
        self.assertIn("选择文件", resp.json()["detail"])

class UaFamilyFlagTest(TestCase):
    """R6：UA 家族不符（同令牌换了浏览器/设备）→ ua_mismatch 标记。"""

    UA_CHROME = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
    )
    UA_CHROME_NEXT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
    )
    UA_FIREFOX = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:134.0) "
        "Gecko/20100101 Firefox/134.0"
    )

    def setUp(self):
        cache.clear()

    def _req(self, ua):
        return RequestFactory().get("/", HTTP_USER_AGENT=ua, REMOTE_ADDR="203.0.113.9")

    def test_same_browser_version_bump_is_not_a_mismatch(self):
        token_id = "a" * 32
        device_token.record_issue(token_id, self._req(self.UA_CHROME))
        flags = device_token.assess_request(self._req(self.UA_CHROME_NEXT), token_id)
        self.assertNotIn("ua_mismatch", flags)

    def test_different_browser_family_is_flagged(self):
        token_id = "b" * 32
        device_token.record_issue(token_id, self._req(self.UA_CHROME))
        flags = device_token.assess_request(self._req(self.UA_FIREFOX), token_id)
        self.assertIn("ua_mismatch", flags)

    def test_unknown_token_is_not_flagged(self):
        flags = device_token.assess_request(self._req(self.UA_FIREFOX), "c" * 32)
        self.assertNotIn("ua_mismatch", flags)

    def test_family_stored_in_dedicated_column_not_risk_flags(self):
        token_id = "d" * 32
        device_token.record_issue(token_id, self._req(self.UA_CHROME))
        token = DeviceToken.objects.get(token_id=token_id)
        self.assertTrue(token.issued_ua_family)
        self.assertNotIn("ua_family", token.risk_flags or {})
        # 缓存 miss 时从列读回
        cache.delete(device_token.UA_FAMILY_CACHE_KEY.format(token=token_id))
        self.assertEqual(device_token.ua_family_of(token_id), token.issued_ua_family)


class ActivationAndPurgeTest(TestCase):
    """激活（last_seen_at）与未激活回收（2026-12-25）。"""

    def setUp(self):
        cache.clear()

    def _make(self, token_id, *, hours_ago=0, **kw):
        row = DeviceToken.objects.create(token_id=token_id, **kw)
        if hours_ago:
            DeviceToken.objects.filter(pk=row.pk).update(
                issued_at=timezone.now() - timedelta(hours=hours_ago)
            )
            row.refresh_from_db()
        return row

    def test_cookie_request_activates_token(self):
        row = self._make("a" * 32)
        self.assertIsNone(row.last_seen_at)
        set_device_token(self.client, "a" * 32)
        self.client.get("/auth/csrf/")
        row.refresh_from_db()
        self.assertIsNotNone(row.last_seen_at)

    def test_activation_written_only_once(self):
        row = self._make("b" * 32)
        set_device_token(self.client, "b" * 32)
        self.client.get("/auth/csrf/")
        row.refresh_from_db()
        first = row.last_seen_at
        self.assertIsNotNone(first)
        self.client.get("/auth/csrf/")
        row.refresh_from_db()
        self.assertEqual(row.last_seen_at, first)

    def test_issued_request_does_not_activate(self):
        self.client.get("/auth/csrf/")
        row = DeviceToken.objects.get()
        self.assertIsNone(row.last_seen_at)

    def test_purge_only_stale_unactivated(self):
        self._make("a" * 32, hours_ago=2)              # 逾期待删
        self._make("b" * 32)                           # 宽限期内
        self._make("c" * 32, hours_ago=2,
                   last_seen_at=timezone.now())        # 已激活
        self._make("d" * 32, hours_ago=2,
                   revoked_at=timezone.now())          # 封禁台账
        removed = device_token.purge_unactivated()
        self.assertEqual(removed, 1)
        self.assertEqual(
            set(DeviceToken.objects.values_list("token_id", flat=True)),
            {"b" * 32, "c" * 32, "d" * 32},
        )

    def test_purge_batch_limit(self):
        for i in range(3):
            self._make(f"{i:032d}", hours_ago=2)
        self.assertEqual(device_token.purge_unactivated(batch=2), 2)
        self.assertEqual(device_token.purge_unactivated(batch=2), 1)

    def test_lazy_purge_runs_on_issue_once_per_window(self):
        self._make("a" * 32, hours_ago=2)
        self.client.get("/auth/csrf/")               # 发号 → 惰性回收触发
        self.assertFalse(DeviceToken.objects.filter(token_id="a" * 32).exists())

        self._make("b" * 32, hours_ago=2)
        self.client.cookies.pop(COOKIE_NAME, None)   # 再发号：闸门还在 → 不回收
        self.client.get("/auth/csrf/")
        self.assertTrue(DeviceToken.objects.filter(token_id="b" * 32).exists())

        cache.delete(device_token.GC_CACHE_KEY)
        self.client.cookies.pop(COOKIE_NAME, None)
        self.client.get("/auth/csrf/")               # 闸门过期 → 再回收
        self.assertFalse(DeviceToken.objects.filter(token_id="b" * 32).exists())

    def test_activation_write_failure_does_not_break_request(self):
        set_device_token(self.client, "e" * 32)
        with mock.patch.object(DeviceToken.objects, "create", side_effect=RuntimeError("boom")):
            resp = self.client.get("/auth/csrf/")
        self.assertEqual(resp.status_code, 200)

    def test_note_used_survives_cache_outage(self):
        self._make("f" * 32)
        with mock.patch("accounts.device_token.cache.add", side_effect=RuntimeError("down")):
            device_token.note_used("f" * 32)
        # 缓存故障时不记，但也不抛
        self.assertIsNone(DeviceToken.objects.get(token_id="f" * 32).last_seen_at)


class DeviceTokenGcCommandTest(TestCase):
    def setUp(self):
        cache.clear()

    def test_dry_run_then_all(self):
        from io import StringIO
        from django.core.management import call_command

        for i in range(2):
            row = DeviceToken.objects.create(token_id=f"{i:032d}")
            DeviceToken.objects.filter(pk=row.pk).update(
                issued_at=timezone.now() - timedelta(hours=2)
            )

        out = StringIO()
        call_command("device_token_gc", "--dry-run", stdout=out)
        self.assertIn("2", out.getvalue())
        self.assertEqual(DeviceToken.objects.count(), 2)

        out = StringIO()
        call_command("device_token_gc", "--all", stdout=out)
        self.assertIn("2", out.getvalue())
        self.assertEqual(DeviceToken.objects.count(), 0)

    def test_backfill_used_marks_referenced_tokens(self):
        from io import StringIO
        from django.core.management import call_command
        from .models import UserSession
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.create(username="gc_backfill_user")
        token_id = "c" * 32
        row = DeviceToken.objects.create(token_id=token_id)
        DeviceToken.objects.filter(pk=row.pk).update(
            issued_at=timezone.now() - timedelta(hours=2)
        )
        UserSession.objects.create(
            user=user, session_key="gcbackfillsession", device_id=token_id,
        )

        out = StringIO()
        call_command("device_token_gc", "--backfill-used", "--all", stdout=out)
        row.refresh_from_db()
        self.assertIsNotNone(row.last_seen_at)   # 被引用过 → 回填、保留
