"""配置与密钥卫生（#27）：env 化的设置项与模板的就地断言。

这里只钉「结构不变量」——限流 scope 存在、私有存储与公开 MEDIA_ROOT 隔离、
邮件后端选择函数的分支、.env.example 入库且含必要键。具体业务行为由各 app 的测试覆盖。
"""
import os
from unittest.mock import patch
from tempfile import TemporaryDirectory
from pathlib import Path

from django.conf import settings
from django.test import TestCase, override_settings

from common.api_errors import PublicError


class SettingsHygieneTest(TestCase):
    @override_settings(DEBUG=False)
    def test_unexpected_api_exception_returns_safe_message(self):
        with patch("common.views.get_policy", side_effect=RuntimeError("private diagnostic")), self.assertLogs("common.api_errors") as captured:
            response = self.client.get("/site-policy/")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["code"], "internal_error")
        self.assertNotContains(response, "private diagnostic", status_code=500)
        self.assertIn(response.json()["request_id"], "\n".join(captured.output))

    def test_known_business_error_keeps_its_public_message_and_code(self):
        with patch("common.views.get_policy", side_effect=PublicError("操作条件不满足。")):
            response = self.client.get("/site-policy/")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"detail": "操作条件不满足。", "code": "invalid_request"})

    def test_schedule_file_uses_configured_media_root(self):
        with TemporaryDirectory() as media_root, self.settings(MEDIA_ROOT=media_root):
            folder = Path(media_root) / "file"
            folder.mkdir()
            (folder / "schedule.txt").write_text("schedule", encoding="utf-8")
            response = self.client.get("/file/schedule.txt")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(b"".join(response.streaming_content), b"schedule")
            response.close()

    def test_operational_throttle_rates_not_in_settings(self):
        # Live rates come from get_policy(); settings must not be the source.
        rates = settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]
        self.assertNotIn("register", rates)
        self.assertNotIn("resend_verification", rates)
        self.assertNotIn("feedback_anon", rates)
        self.assertNotIn("reports_user", rates)
        self.assertNotIn("login", rates)
        self.assertEqual(settings.REST_FRAMEWORK.get("NUM_PROXIES"), 1)

    def test_proxy_ssl_header_trusts_nginx(self):
        self.assertEqual(
            settings.SECURE_PROXY_SSL_HEADER,
            ("HTTP_X_FORWARDED_PROTO", "https"),
        )

    def test_hsts_seconds_follow_debug(self):
        from config import settings as cfg

        # Django 测试会把 settings.DEBUG 改成 False，但不重跑 import。测公式本身。
        self.assertEqual(cfg._https_security(True)["SECURE_HSTS_SECONDS"], 0)
        self.assertFalse(cfg._https_security(True)["SESSION_COOKIE_SECURE"])
        self.assertFalse(cfg._https_security(True)["CSRF_COOKIE_SECURE"])
        prod = cfg._https_security(False)
        self.assertEqual(prod["SECURE_HSTS_SECONDS"], 31536000)
        self.assertTrue(prod["SESSION_COOKIE_SECURE"])
        self.assertTrue(prod["CSRF_COOKIE_SECURE"])

    @override_settings(SECURE_HSTS_SECONDS=31536000, SECURE_SSL_REDIRECT=False)
    def test_hsts_header_on_https_request(self):
        resp = self.client.get("/auth/csrf/", secure=True)
        self.assertTrue(
            resp.headers["Strict-Transport-Security"].startswith("max-age=31536000"),
        )

    def test_test_env_cookie_names_are_isolated_from_production(self):
        # #415：生产与 test 同主机名，同名 cookie 的 Secure 属性会让非安全源
        # 的写入被浏览器静默丢弃（Leave Secure Cookies Alone）。test 必须换名。
        from config import settings as cfg

        prod = cfg._cookie_names("production")
        self.assertEqual(prod["CSRF_COOKIE_NAME"], "csrftoken")
        self.assertEqual(prod["SESSION_COOKIE_NAME"], "sessionid")
        self.assertEqual(prod["DEVICE_TOKEN_COOKIE_NAME"], "device_token")

        test = cfg._cookie_names("test")
        self.assertEqual(test["CSRF_COOKIE_NAME"], "test_csrftoken")
        self.assertEqual(test["SESSION_COOKIE_NAME"], "test_sessionid")
        self.assertEqual(test["DEVICE_TOKEN_COOKIE_NAME"], "test_device_token")
        # 大小写 / 空格归一
        self.assertEqual(cfg._cookie_names(" TEST ")["SESSION_COOKIE_NAME"], "test_sessionid")

    def test_private_media_root_is_separate_from_public_media(self):
        # 身份证明等审计留底绝不能落在公开 MEDIA_ROOT 之内（DEBUG 下后者被整目录公开服务）。
        private = Path(settings.PRIVATE_MEDIA_ROOT).resolve()
        media = Path(settings.MEDIA_ROOT).resolve()
        self.assertNotEqual(private, media)
        self.assertNotEqual(private, media.parent)  # 不能恰好是 media 的父目录
        self.assertFalse(private.is_relative_to(media))

    def test_media_roots_derive_from_data_dir(self):
        # 统一数据根：媒体路径全部派生自 DATA_DIR（CLUB_DATA_DIR 可配置；见 docs/operations/data-root.md）。
        self.assertEqual(Path(settings.MEDIA_ROOT), Path(settings.DATA_DIR) / "media")
        self.assertEqual(
            Path(settings.PRIVATE_MEDIA_ROOT), Path(settings.DATA_DIR) / "private_media"
        )

    def test_email_backend_helper(self):
        from config import settings as cfg

        self.assertEqual(
            cfg._email_backend_for(""),
            "django.core.mail.backends.console.EmailBackend",
        )
        self.assertEqual(
            cfg._email_backend_for("someone@163.com"),
            "django.core.mail.backends.smtp.EmailBackend",
        )

    def test_allowed_hosts_parser(self):
        from config import settings as cfg

        self.assertEqual(cfg._parse_allowed_hosts(""), [])
        self.assertEqual(cfg._parse_allowed_hosts("a.com, b.com ,c.com"), ["a.com", "b.com", "c.com"])

    def test_secret_key_uses_dev_fallback_when_env_unset(self):
        # 证明 SECRET_KEY 走 env 读取 + dev 占位回退（生产用 .env 覆盖）。
        if os.environ.get("SECRET_KEY"):
            self.skipTest("SECRET_KEY 已在环境里显式设置，跳过回退断言")
        self.assertTrue(settings.SECRET_KEY)
        self.assertTrue(settings.SECRET_KEY.startswith("django-insecure-"))

    def test_debug_parser_defaults_off(self):
        # 审计 H-6：缺省 / 空 / 无法识别一律按关闭；只有显式真值才开。
        from config import settings as cfg

        for raw in (None, "", "  ", "0", "false", "no", "off", "banana"):
            self.assertFalse(cfg._parse_debug(raw), raw)
        for raw in ("1", "true", "TRUE", "yes", "on", " 1 "):
            self.assertTrue(cfg._parse_debug(raw), raw)

    def test_env_example_defaults_debug_off(self):
        # 模板是生产安全默认；本地开发需手动改 1。
        text = (Path(settings.BASE_DIR) / ".env.example").read_text(encoding="utf-8")
        self.assertIn("DJANGO_DEBUG=0", text)
        self.assertNotIn("DJANGO_DEBUG=1", text)

    def test_start_sh_does_not_autocopy_env(self):
        # 生产缺 .env 必须报错退出，不能把模板默认值带进生产。
        text = (Path(settings.BASE_DIR) / "start.sh").read_text(encoding="utf-8")
        self.assertNotIn("[ -f .env ] || cp .env.example .env", text)
        self.assertIn("缺少 $DIR/.env", text)

    def test_secret_key_helper_empty_string_falls_back_in_debug(self):
        # .env.example 的 `SECRET_KEY=` 会把空串写进 environ；必须当未设置处理。
        from django.core.exceptions import ImproperlyConfigured

        from config import settings as cfg

        self.assertEqual(cfg._secret_key("", debug=True), cfg._DEV_SECRET_KEY)
        self.assertEqual(cfg._secret_key(None, debug=True), cfg._DEV_SECRET_KEY)
        self.assertEqual(cfg._secret_key("  real-key  ", debug=True), "real-key")
        with self.assertRaises(ImproperlyConfigured):
            cfg._secret_key("", debug=False)
        with self.assertRaises(ImproperlyConfigured):
            cfg._secret_key("   ", debug=False)

    def test_env_example_committed_with_required_keys(self):
        # .env.example 必须入库且覆盖全部需保密/可配置项。
        example = Path(settings.BASE_DIR) / ".env.example"
        self.assertTrue(example.exists(), ".env.example 必须入库")
        text = example.read_text(encoding="utf-8")
        for key in (
            "SECRET_KEY",
            "DJANGO_DEBUG",
            "ALLOWED_HOSTS",
            "FRONTEND_URL",
            "EMAIL_HOST_USER",
            "EMAIL_HOST_PASSWORD",
            "TURNSTILE_SITE_KEY",
            "TURNSTILE_SECRET_KEY",
            "UPDATE_GITHUB_TOKEN",
            "UPDATE_GITHUB_REPO",
            "CLUB_DATA_DIR",
        ):
            self.assertIn(key, text, f".env.example 缺少 {key}")


class LoginRedirectContractTest(TestCase):
    """issue #416：`LOGIN_URL` 必须可达，且未登录的 XHR 不能拿到 HTML 页。

    背景：`#399` 移除 SPA catch-all 之后，`/login/` 变成 404 HTML；
    `@login_required` 的 302 会让 XHR 跟着跳过去，前端把 HTML 归为「网络错误」。
    """

    def test_login_url_is_translated_by_spa_deep_link(self):
        from config.urls import SPA_PATH_PREFIXES
        from urllib.parse import urlsplit

        login_path = urlsplit(settings.LOGIN_URL).path.strip("/")
        self.assertEqual(login_path, "login")
        self.assertIn(login_path, SPA_PATH_PREFIXES)

    def test_clean_login_link_redirects_to_hash_route(self):
        resp = self.client.get("/login/", {"next": "/tasks"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["Location"], "/#/login?next=%2Ftasks")

    def test_anonymous_me_gets_json_401_not_html_redirect(self):
        resp = self.client.get("/auth/me/")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp["Content-Type"], "application/json")
        self.assertTrue(resp.json()["login_required"])

    def test_anonymous_directory_request_gets_json_401(self):
        resp = self.client.get("/auth/users/")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp["Content-Type"], "application/json")

    def test_non_login_redirects_are_untouched(self):
        # /index 是历史入口，302 回 `/`，不是登录跳转——中间件不能改写它。
        resp = self.client.get("/index")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["Location"], "/")


class OpsHardeningTest(TestCase):
    """M-10 结构不变量：备份目录 / sudoers 健康检查 / nginx 上传上限。"""

    def test_install_script_defaults(self):
        text = (Path(settings.BASE_DIR) / "scripts" / "install.sh").read_text(encoding="utf-8")
        self.assertIn('-m 700 "$DIR/run" "$DIR/backups"', text)
        self.assertIn("-m 700 \"$DIR/backups/releases\"", text)
        self.assertIn("$SYSTEMCTL is-active --quiet $SERVICE_NAME", text)
        self.assertIn("client_max_body_size 600M", text)
        self.assertNotIn("client_max_body_size 20M", text)
