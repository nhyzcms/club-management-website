"""legacy 只读版测试：可见性、只读约束、安全响应头、富文本清洗。

这些断言全部走 Django test client，不依赖浏览器、不进 e2e——
Playwright 没有 IE 引擎，旧浏览器只能用「给定 UA → 断言 HTML 片段」的方式验收。
"""

import io
import os
import random
import re
import shutil
import time
from datetime import timedelta
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image

from about.models import AboutBlock, AboutPage
from accounts.models import MemberIdentity
from common.models import Tag
from common.throttles import PublicReadThrottle
from news.models import News
from reviews.lifecycle import open_review

from .queries import image_box, public_news
from .sanitize import MAX_HTML_CHARS, sanitize_legacy_html
from .views import PRODUCTION_URL, TEST_ENV_URL, LegacyImageThrottle

#: 用例共用 127.0.0.1 这一个 IP，真实阈值（300/min）会让彼此干扰；限流本身另有专测。
_TEST_RATE = "100000/min"
_original_rate = None


def setUpModule():
    global _original_rate
    _original_rate = PublicReadThrottle.RATE
    PublicReadThrottle.RATE = _TEST_RATE


def tearDownModule():
    PublicReadThrottle.RATE = _original_rate


IE8_UA = "Mozilla/4.0 (compatible; MSIE 8.0; Windows NT 6.1; Trident/4.0)"
IE6_UA = "Mozilla/4.0 (compatible; MSIE 6.0; Windows NT 5.1; SV1)"
IE5_UA = "Mozilla/4.0 (compatible; MSIE 5.5; Windows 98)"
IE4_UA = "Mozilla/4.0 (compatible; MSIE 4.01; Windows 95)"
IE3_UA = "Mozilla/2.0 (compatible; MSIE 3.01; Windows 95)"
IE2_UA = "Mozilla/2.0 (compatible; MSIE 2.0; Windows 95)"
IE1_UA = "Mozilla/2.0 (compatible; MSIE 1.0; Windows 95)"


class _AttrNameCollector(HTMLParser):
    """收集整页出现过的属性名（小写、去重）。

    用来断言「渲染结果里不存在 on* 事件属性」：只看字符串会出现
    'onerror=alert(1)' 恰好在 title 文本里的误报，按属性解析才分得清
    「是属性」和「是属性值里的一段字」。
    """

    def __init__(self):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.names = set()

    def handle_starttag(self, tag, attrs):
        for name, _value in attrs:
            self.names.add((name or "").lower())

    handle_startendtag = handle_starttag


def attribute_names(html):
    collector = _AttrNameCollector()
    collector.feed(html)
    collector.close()
    return collector.names


class LegacyTestCase(TestCase):
    def setUp(self):
        self.author = User.objects.create_user("legacy_author", password="x")
        now = timezone.now()
        self.approved = News.objects.create(
            title="已过审的新闻标题",
            summary="已过审的摘要",
            content="<p>正文</p>",
            author=self.author,
            is_published=True,
            published_at=now - timedelta(hours=1),
        )
        open_review(news=self.approved, actor=self.author, force_publish=True)
        self.pending = News.objects.create(
            title="待审核的新闻标题",
            author=self.author,
            is_published=True,
            published_at=now,
        )
        open_review(news=self.pending, actor=self.author)
        self.draft = News.objects.create(
            title="未发布的草稿标题",
            author=self.author,
            is_published=False,
            published_at=now,
        )
        open_review(news=self.draft, actor=self.author, force_publish=True)


class VisibilityTest(LegacyTestCase):
    def test_home_lists_only_approved_and_published(self):
        body = self.client.get("/legacy/").content.decode()
        self.assertIn("已过审的新闻标题", body)
        # 反证：待审核 / 未发布任一条件漏掉，这两条都会出现在页面上。
        self.assertNotIn("待审核的新闻标题", body)
        self.assertNotIn("未发布的草稿标题", body)

    def test_public_news_queryset_matches_main_site_api(self):
        ids = list(public_news().values_list("id", flat=True))
        api = self.client.get("/news/news/")
        self.assertEqual(api.status_code, 200)
        payload = api.json()
        rows = payload["results"] if isinstance(payload, dict) else payload
        self.assertEqual(ids, [row["id"] for row in rows])

    def test_public_news_preloads_authors_for_cards(self):
        """列表卡片取作者名不再逐条回表：多条不同作者也只多花列表本身那 1 次查询。"""
        from .queries import author_name

        other = User.objects.create_user("legacy_author_2", password="x")
        approved = News.objects.create(
            title="另一位作者的已过审新闻",
            author=other,
            is_published=True,
            published_at=timezone.now() - timedelta(minutes=30),
        )
        open_review(news=approved, actor=other, force_publish=True)
        with self.assertNumQueries(1):
            rows = list(public_news())
            names = [author_name(row) for row in rows]
        self.assertGreaterEqual(len(names), 2)
        self.assertTrue(all(names))

    def test_read_only_never_touches_cookie_or_session(self):
        response = self.client.get("/legacy/")
        self.assertEqual(response.cookies, {})
        self.assertFalse(self.client.session.keys())


class ReadOnlyMethodTest(LegacyTestCase):
    def test_write_methods_rejected_at_view_layer(self):
        from django.test import RequestFactory

        from . import views

        factory = RequestFactory()
        for view, path in ((views.home, "/legacy/"), (views.about, "/legacy/about/")):
            for method in ("post", "put", "patch", "delete"):
                response = view(getattr(factory, method)(path))
                self.assertEqual(response.status_code, 405, f"{method.upper()} {path}")
                self.assertIn("GET", response.headers["Allow"])

    def test_csrf_still_guards_the_endpoint(self):
        # 真实浏览器的 POST 在抵达视图之前就被 CSRF 中间件拦下：403 而非 405。
        # 视图自己也不接写方法（上一条测试），两道关都在。
        from django.test import Client

        strict = Client(enforce_csrf_checks=True)
        self.assertEqual(strict.post("/legacy/").status_code, 403)
        self.assertEqual(strict.delete("/legacy/about/").status_code, 403)

    def test_head_is_allowed(self):
        self.assertEqual(self.client.head("/legacy/").status_code, 200)
        self.assertEqual(self.client.head("/legacy/about/").status_code, 200)


class HeaderTest(LegacyTestCase):
    def test_security_headers(self):
        for path in ("/legacy/", "/legacy/about/"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response["Content-Type"].startswith("text/html; charset=utf-8"))
            self.assertEqual(
                response["Content-Security-Policy"],
                "default-src 'none'; style-src 'self'; img-src 'self'; "
                "base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
            )
            self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")
            self.assertEqual(response["X-Frame-Options"], "DENY")
            self.assertEqual(response["X-Content-Type-Options"], "nosniff")
            self.assertEqual(response["Referrer-Policy"], "no-referrer")
            self.assertEqual(response["Cache-Control"], "public, max-age=60")

    def test_ie_user_agent_gets_same_document(self):
        # IE6/IE8 仍不分支；只有 IE3/IE4 拿独立输出，但共享缓存必须按 UA 区分。
        ie8 = self.client.get("/legacy/", headers={"user-agent": IE8_UA})
        ie6 = self.client.get("/legacy/", headers={"user-agent": IE6_UA})
        modern = self.client.get("/legacy/")
        self.assertEqual(ie8.content, modern.content)
        self.assertEqual(ie6.content, modern.content)
        self.assertIn("user-agent", (ie8.headers.get("Vary") or "").lower())
        self.assertIn("user-agent", (modern.headers.get("Vary") or "").lower())
        # 也不该依赖 Cookie：整段豁免账号中间件后，共享缓存才可能命中。
        self.assertNotIn("cookie", (ie8.headers.get("Vary") or "").lower())
        self.assertNotIn("Set-Cookie", ie8.headers)

    def test_page_is_scriptless(self):
        body = self.client.get("/legacy/").content.decode()
        self.assertNotIn("<script", body.lower())
        self.assertNotIn("javascript:", body.lower())
        self.assertIn("/static/legacy/legacy.css", body)

    def test_ie7_middle_dots_are_wrapped_outside_title(self):
        response = self.client.get(
            "/legacy/news/",
            headers={"user-agent": "Mozilla/4.0 (compatible; MSIE 7.0; Windows NT 6.1)"},
        )
        body = response.content.decode()
        self.assertIn('<span class="branddot">·</span>', body)
        self.assertIn("<title>新闻 · 南汇一中传媒社</title>", body)


class IE4LayoutTest(LegacyTestCase):
    """IE 4.01 / Win95 现在统一跳到 /legacy-retro/；降级 HTML 仍做单元测试。"""

    def test_ie4_redirects_to_retro(self):
        response = self.client.get("/legacy/", headers={"user-agent": IE4_UA})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/legacy-retro/")

    def test_ie4_redirect_preserves_path_and_query(self):
        response = self.client.get("/legacy/news/?q=abc&page=2", headers={"user-agent": IE4_UA})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/legacy-retro/news/?q=abc&page=2")

    def test_ie4_retro_page_uses_retro_stylesheet(self):
        response = self.client.get("/legacy-retro/", headers={"user-agent": IE4_UA})
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("/static/legacy/legacy-retro.css", body)
        self.assertNotIn("legacy-ie4.css", body)
        self.assertIn("user-agent", (response.headers.get("Vary") or "").lower())

    def test_ie4_variant_classes_are_collapsed(self):
        from .views import _degrade_ie4_html

        html = (
            '<a class="btn btn-primary">a</a>'
            '<span class="st st-open">b</span>'
            '<a class="type-tab active">c</a>'
            '<div class="news-item last">d</div>'
            '<p class="notice notice-inline">e</p>'
            '<div class="article article-plain">f</div>'
        )
        out = _degrade_ie4_html(html)
        self.assertIn('class="btn-primary"', out)
        self.assertIn('class="st-open"', out)
        self.assertIn('class="type-tab-active"', out)
        self.assertIn('class="news-item"', out)
        self.assertIn('class="notice"', out)
        self.assertIn('class="article"', out)
        self.assertNotIn("btn btn-primary", out)

    def test_ie4_drops_image_height_attributes(self):
        from .views import _degrade_ie4_html

        html = (
            '<p><img src="/a.jpg" alt="x>y height=1" width="440" height="280"></p>'
            '<img src="/b.jpg" width="960" height="480">'
            '<img src="/c.jpg">'
        )
        out = _degrade_ie4_html(html)
        imgs = re.findall(r"<img\b[^>]*>", out)
        self.assertEqual(len(imgs), 3)
        for tag in imgs:
            self.assertNotIn('height="', tag)
        self.assertIn('width="440"', imgs[0])
        self.assertIn('alt="x&gt;y height=1"', imgs[0])
        self.assertIn('width="960"', imgs[1])
        self.assertIn('<img src="/c.jpg">', out)


class LegacyIE4CssTest(TestCase):
    """IE 4.01 真机能力已写成 probe4/probe5；这里把 CSS 边界钉在测试里。"""

    CSS_PATH = Path(__file__).resolve().parent.parent / "static" / "legacy" / "legacy-ie4.css"

    def setUp(self):
        self.css = self.CSS_PATH.read_text(encoding="utf-8")
        self.code = re.sub(r"/\*.*?\*/", "", self.css, flags=re.S)

    def test_stylesheet_has_rules(self):
        self.assertTrue(self.css.strip())
        self.assertIn(".news-item", self.code)

    def test_no_features_ie4_ignores(self):
        flat = re.sub(r"\s+", "", self.code).lower()
        for token in (
            "float:", "position:", "inline-block", "@media",
            "max-width", "min-width", "overflow", "zoom", "*html",
            "margin-left:auto", "margin-right:auto", "display:inline",
            "rgba(", "border-radius", "box-shadow", "opacity",
            "display:flex", "display:grid", ":last-child", ":nth-child",
        ):
            self.assertNotIn(token, flat, "IE4 不认 %s，别写进 legacy-ie4.css" % token)

    def test_selectors_are_single_class_or_element(self):
        for selector in re.findall(r"([^{}]+)\{", self.code):
            for part in selector.split(","):
                part = part.strip()
                if not part:
                    continue
                self.assertNotRegex(part, r"\.[\w-]+\.[\w-]+", part)
                for char in (">", "+", ":", "[", "]"):
                    self.assertNotIn(char, part, part)

    def test_test_banner_is_centered(self):
        self.assertRegex(self.code, r"\.test-banner\s*\{[^}]*text-align:\s*center")


class IE3LayoutTest(LegacyTestCase):
    """IE 3.01 / Win95 现在跳到 /legacy-retro/；GEB2312 由 retro 渲染路径继续处理。"""

    @override_settings(SITE_ENV="test")
    def test_ie3_test_banner_uses_full_width_table(self):
        body = self.client.get("/legacy-retro/", headers={"user-agent": IE3_UA}).content.decode("gbk")
        self.assertIn(
            '<table width="100%" cellpadding="4" cellspacing="0" border="0" bgcolor="#fdf0cf">',
            body,
        )
        self.assertIn('class="testbadge"', body)

    def test_ie3_gets_gb2312_retro_page(self):
        response = self.client.get("/legacy-retro/", headers={"user-agent": IE3_UA})
        self.assertEqual(response.status_code, 200)
        self.assertIn("charset=gb2312", response.headers["Content-Type"])
        self.assertIn("user-agent", (response.headers.get("Vary") or "").lower())
        body = response.content.decode("gbk")
        self.assertIn("/static/legacy/legacy-retro.css", body)
        self.assertNotIn("/static/legacy/legacy-ie3.css", body)
        self.assertNotIn("/static/legacy/legacy-ie4.css", body)
        self.assertNotIn("/static/legacy/legacy.css", body)
        self.assertIn("charset=gb2312", body)

    def test_ie1_and_ie2_get_gb2312_retro_page(self):
        """IE1/IE2 与 IE3 一样不认 UTF-8，retro 页面必须按 GBK 输出。"""
        for ua in (IE1_UA, IE2_UA):
            response = self.client.get(
                "/legacy-retro/", headers={"user-agent": ua}
            )
            self.assertEqual(response.status_code, 200, ua)
            self.assertIn("charset=gb2312", response.headers["Content-Type"], ua)
            self.assertIn(
                "user-agent", (response.headers.get("Vary") or "").lower(), ua
            )
            body = response.content.decode("gbk")
            self.assertIn("/static/legacy/legacy-retro.css", body, ua)
            self.assertNotIn("/static/legacy/legacy-ie3.css", body, ua)
            self.assertNotIn("/static/legacy/legacy-ie4.css", body, ua)
            self.assertNotIn("/static/legacy/legacy.css", body, ua)
            self.assertIn("charset=gb2312", body, ua)

    def test_retro_spacer_gif_uses_existing_static(self):
        body = self.client.get("/legacy-retro/").content.decode()
        self.assertIn("/static/legacy/blank.gif", body)
        self.assertNotIn("/static/legacy/retro/blank.gif", body)

    def test_ie3_redirects_to_retro(self):
        response = self.client.get("/legacy/", headers={"user-agent": IE3_UA})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/legacy-retro/")

    def test_ie3_replaces_unsupported_named_entities(self):
        from .views import _degrade_ie3_html

        out = _degrade_ie3_html("<p>&larr; 返回 &rsaquo; 关于</p>")
        self.assertIn("&lt;- 返回 &gt; 关于", out)
        self.assertNotIn("&larr;", out)
        self.assertNotIn("&rsaquo;", out)

    def test_ie3_normalizes_numeric_entities(self):
        from .views import _degrade_ie3_html

        out = _degrade_ie3_html(
            '<p>It&#x27;s &#34;ok&#34; &#60;x&#62; &#8592; &#160;</p>'
        )
        self.assertNotIn("&#", out)
        self.assertIn('It\'s &quot;ok&quot; &lt;x&gt; &lt;- &nbsp;', out)

    def test_ie3_dividers_only_in_list_containers(self):
        from .views import _degrade_ie3_html

        prose = _degrade_ie3_html('<div class="prose"><ul><li>正文项</li></ul></div>')
        self.assertNotIn("</li><hr", prose)
        listing = _degrade_ie3_html('<ul class="newslist"><li>新闻项</li></ul>')
        self.assertIn("</li><hr", listing)

    def test_ie3_variant_classes_are_collapsed(self):
        from .views import _degrade_ie3_html

        html = (
            '<a class="btn btn-primary">a</a>'
            '<span class="st st-open">b</span>'
            '<img src="/a.jpg" width="200" height="100">'
        )
        out = _degrade_ie3_html(html)
        self.assertIn('class="btnprimary"', out)
        self.assertIn('class="stopen"', out)
        self.assertIn('width="200"', out)
        self.assertNotIn("height=", out)
        self.assertIn('border="0"', out)


class OldBrowserRedirectTest(LegacyTestCase):
    """IE1–4 统一导流到 /legacy-retro/；IE5+ 和现代浏览器保持旧入口。"""

    def test_netscape_304_defaults_to_gbk_with_gb2312_declaration(self):
        ua = "Mozilla/3.04 (Win95; U)"
        response = self.client.get("/legacy-retro/news/", HTTP_USER_AGENT=ua)
        self.assertEqual(response["Content-Type"], "text/html; charset=gb2312")
        body = response.content.decode("gbk")
        self.assertIn('charset=gb2312', body)
        self.assertIn('name="charset" value="gbk"', body)
        self.assertIn("已过审的新闻标题", body)
        vary = {header.strip().lower() for header in response["Vary"].split(",")}
        self.assertIn("user-agent", vary)
        self.assertNotIn("cookie", vary)

        explicit = self.client.get("/legacy-retro/news/?charset=utf-8", HTTP_USER_AGENT=ua)
        self.assertEqual(explicit["Content-Type"], "text/html; charset=utf-8")
        other = self.client.get("/legacy-retro/news/", HTTP_USER_AGENT="Mozilla/3.03 (Win95; U)")
        self.assertEqual(other["Content-Type"], "text/html; charset=utf-8")

    def test_retro_dark_panels_have_html_foreground_colors(self):
        home = self.client.get("/legacy-retro/").content.decode("utf-8")
        self.assertIn('<font class="herotitle" color="#ffffff" size="7"><b>', home)
        self.assertIn('class="btndark" href="/"><font color="#eaf4ff">', home)
        self.assertIn('<font class="hd" color="#ffffff">社团概览</font>', home)
        self.assertIn('<font class="foot" color="#c7d7e6">', home)
        self.assertIn('class="footlink" href="/"><font color="#8fc5ef">', home)

    def test_retro_uses_ascii_separators_and_html_heading_sizes(self):
        ua = "Mozilla/3.04 (Win95; U)"
        home = self.client.get("/legacy-retro/?charset=gbk", HTTP_USER_AGENT=ua).content.decode("gbk")
        self.assertNotIn("&nbsp;|&nbsp;", home)
        self.assertIn(">首页</a> |", home)
        self.assertIn('class="brandlink" href="/legacy-retro/?charset=gbk"><font size="5"><b>', home)
        self.assertIn('<font class="sectiontitle" size="4"><b>最新消息</b></font>', home)

        news = self.client.get("/legacy-retro/news/", HTTP_USER_AGENT=ua).content.decode("gbk")
        self.assertIn('<font class="pagehead" size="5"><b>新闻</b></font>', news)
        self.assertIn('<font size="4"><b>已过审的新闻标题</b></font>', news)

    def test_retro_encoding_choice_overrides_user_agent(self):
        gbk = self.client.get("/legacy-retro/?charset=gbk", HTTP_USER_AGENT="Mozilla/3.04 (Win95; I)")
        self.assertEqual(gbk["Content-Type"], "text/html; charset=gb2312")
        self.assertIn('charset=gb2312', gbk.content.decode("gbk"))
        self.assertIn('href="/legacy-retro/news/?charset=gbk"', gbk.content.decode("gbk"))
        self.assertFalse(gbk.cookies)

        utf8 = self.client.get("/legacy-retro/?charset=utf-8", HTTP_USER_AGENT=IE3_UA)
        self.assertEqual(utf8["Content-Type"], "text/html; charset=utf-8")
        self.assertIn('charset=utf-8', utf8.content.decode("utf-8"))
        self.assertIn('href="/legacy-retro/news/?charset=utf-8"', utf8.content.decode("utf-8"))

    def test_retro_encoding_switch_keeps_search_and_page(self):
        response = self.client.get("/legacy-retro/news/?q=%D0%C2%CE%C5&page=2&charset=gbk")
        body = response.content.decode("gbk")
        self.assertIn('name="q" value="新闻"', body)
        self.assertIn('name="charset" value="gbk"', body)
        self.assertIn('href="?q=%E6%96%B0%E9%97%BB&amp;page=2&amp;charset=utf-8"', body)

    def test_ie1_to_ie4_redirects(self):
        for ua in (IE1_UA, IE2_UA, IE3_UA, IE4_UA):
            response = self.client.get("/legacy/", headers={"user-agent": ua})
            self.assertEqual(response.status_code, 302, ua)
            self.assertEqual(response["Location"], "/legacy-retro/", ua)
            self.assertIn("user-agent", (response.headers.get("Vary") or "").lower(), ua)

    def test_ie5_and_newer_keep_legacy(self):
        for ua in (IE5_UA, IE6_UA, IE8_UA):
            response = self.client.get("/legacy/", headers={"user-agent": ua})
            self.assertEqual(response.status_code, 200, ua)
            self.assertIn("/static/legacy/legacy.css", response.content.decode())

    def test_retro_path_is_not_redirected(self):
        response = self.client.get("/legacy-retro/", headers={"user-agent": IE4_UA})
        self.assertEqual(response.status_code, 200)
        self.assertIn("/static/legacy/legacy-retro.css", response.content.decode())

    def test_legacy_new_redirects_to_legacy_retro(self):
        response = self.client.get("/legacy-new/")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "/legacy-retro/")

    def test_legacy_new_subpath_and_query_are_preserved(self):
        response = self.client.get("/legacy-new/news/4/?from=share")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "/legacy-retro/news/4/?from=share")

    def test_retro_and_legacy_new_are_cookie_free(self):
        for path in (
            "/legacy-retro/",
            "/legacy-retro/news/",
            "/legacy-retro/img/" + "0" * 40 + ".jpg",
            "/legacy-new/",
            "/legacy-new/news/4/?from=share",
        ):
            response = self.client.get(path)
            self.assertIn(response.status_code, (200, 301, 404), path)
            self.assertNotIn("Set-Cookie", response.headers, path)
            self.assertNotIn("cookie", (response.headers.get("Vary") or "").lower(), path)

    def test_readonly_path_predicate_covers_retro_and_redirects(self):
        from accounts.middleware import is_legacy_readonly_path

        for path in (
            "/legacy",
            "/legacy/",
            "/legacy/news/",
            "/legacy-retro",
            "/legacy-retro/",
            "/legacy-retro/news/",
            "/legacy-new",
            "/legacy-new/",
            "/legacy-new/news/4/",
        ):
            self.assertTrue(is_legacy_readonly_path(path), path)
        for path in ("/", "/legacyfoo", "/legacy-retrofoo", "/legacy-newfoo", "/legacyx/news/"):
            self.assertFalse(is_legacy_readonly_path(path), path)


class LegacyIE3CssTest(TestCase):
    """IE3 真机能力已写成 probe-ie3b；这里钉住 IE3 样式表的能力边界。"""

    CSS_PATH = Path(__file__).resolve().parent.parent / "static" / "legacy" / "legacy-ie3.css"

    def setUp(self):
        self.css = self.CSS_PATH.read_text(encoding="utf-8")
        self.code = re.sub(r"/\*.*?\*/", "", self.css, flags=re.S)

    def test_stylesheet_has_rules(self):
        self.assertTrue(self.css.strip())
        self.assertIn(".topbar", self.code)
        self.assertIn("background:", self.code)

    def test_no_properties_ie3_ignores(self):
        flat = re.sub(r"\s+", "", self.code).lower()
        for token in (
            "border:", "width:", "height:", "display:", "float:", "position:",
            "background-color", "background-image", "max-width", "min-width",
            "overflow", "line-height", "font-family", "@media", "@import",
            "margin-left:auto", "margin-right:auto", "rgba(", ":hover",
            "*html",
        ):
            self.assertNotIn(token, flat, "IE3 不认 %s，别写进 legacy-ie3.css" % token)

    def test_selectors_are_ie3_compatible(self):
        for selector in re.findall(r"([^{}]+)\{", self.code):
            for part in selector.split(","):
                part = part.strip()
                if not part:
                    continue
                self.assertNotRegex(part, r"\.[\w-]+\.[\w-]+", part)
                self.assertNotIn("-", part, part)
                for char in (">", "+", ":", "[", "]"):
                    self.assertNotIn(char, part, part)

    def test_test_banner_is_centered(self):
        self.assertRegex(self.code, r"\.testbanner\s*\{[^}]*text-align:\s*center")


class SanitizeTest(TestCase):
    def setUp(self):
        AboutPage.objects.create(
            title="关于南汇一中传媒社",
            founded="2026.03",
            advisor="信息组",
            intro="<p>简介正文</p>",
        )
        # 这个类测的是 HTML 清洗，不碰磁盘：默认把「原图存在」打开，
        # 缺图分支单独用 test_missing_original_becomes_placeholder 覆盖。
        self._exists = mock.patch("legacy.sanitize.source_exists", return_value=True)
        self._exists.start()
        self.addCleanup(self._exists.stop)

    def _about(self, content):
        AboutBlock.objects.update_or_create(
            key="story",
            defaults={"title": "我们做什么", "content": content, "order": 1},
        )
        return self.client.get("/legacy/about/").content.decode()

    def test_blocks_render(self):
        body = self._about("<p>正常段落</p>")
        self.assertIn("我们做什么", body)
        self.assertIn("正常段落", body)

    def test_script_removed_with_body(self):
        body = self._about("<p>前</p><script>alert('xss')</script><p>后</p>")
        self.assertNotIn("<script", body.lower())
        # 整块删除，而不是 bleach strip=True 那样把脚本源码当正文留下。
        self.assertNotIn("alert('xss')", body)
        self.assertIn("前", body)
        self.assertIn("后", body)

    def test_iframe_and_video_removed(self):
        body = self._about(
            '<iframe src="https://evil.example/x"></iframe>'
            '<video src="/media/v.mp4"></video><p>正文</p>'
        )
        self.assertNotIn("<iframe", body.lower())
        self.assertNotIn("<video", body.lower())
        self.assertNotIn("evil.example", body)
        self.assertIn("正文", body)

    def test_event_handlers_and_style_stripped(self):
        body = self._about(
            '<p style="color:red" onclick="alert(1)">带样式段落</p>'
            '<a href="/x" onmouseover="alert(2)">链接</a>'
        )
        self.assertNotIn("onclick", body.lower())
        self.assertNotIn("onmouseover", body.lower())
        self.assertNotIn("style=", body.lower())
        self.assertIn("带样式段落", body)
        self.assertIn("链接", body)

    def test_javascript_href_dropped(self):
        body = self._about('<a href="javascript:alert(1)">点我</a>')
        self.assertNotIn("javascript:", body.lower())
        self.assertIn("点我", body)
        self.assertNotIn('href="javascript', body.lower())

    def test_same_origin_image_kept(self):
        body = self._about('<p><img src="/media/news/cover.jpg" alt="封面"></p>')
        self.assertIn('src="/media/news/cover.jpg"', body)
        self.assertNotIn("外链图片未自动加载", body)

    def test_external_image_replaced_by_placeholder(self):
        body = self._about(
            '<p><img src="https://cdn.example.com/pic.png" alt="外链"></p>'
        )
        self.assertNotIn('src="https://cdn.example.com/pic.png"', body)
        self.assertIn("外链图片未自动加载", body)
        self.assertIn("cdn.example.com", body)
        self.assertIn("1 张外链图片未自动加载", body)
        self.assertIn('rel="nofollow noopener noreferrer"', body)

    def test_absolute_url_on_own_host_is_inlined(self):
        # 主站编辑常把图片写成 http://<本站>/media/… 的绝对地址；那是站内图，
        # 不该被当成外链拦掉，也不该把主机名留在页面里。
        body = self._about(
            '<p><img src="http://testserver/media/news/local.jpg" alt="站内"></p>'
        )
        self.assertNotIn("外链图片未自动加载", body)
        self.assertIn('src="/media/news/local.jpg"', body)
        self.assertNotIn("http://testserver", body)

    def test_protocol_relative_external_image_blocked(self):
        body = self._about('<p><img src="//cdn.example.com/a.png" alt="外链"></p>')
        self.assertIn("外链图片未自动加载", body)
        self.assertIn("cdn.example.com", body)
        self.assertNotIn('src="//cdn.example.com', body)

    def test_query_string_not_double_escaped(self):
        # bleach 已把 & 转成 &amp;，写回属性时不能再转一次（否则参数变成 a=1&amp;amp;b=2）。
        body = self._about(
            '<p><img src="https://cdn.example.com/pic.png?a=1&b=2" alt="外链"></p>'
        )
        self.assertIn("a=1&amp;b=2", body)
        self.assertNotIn("&amp;amp;", body)

    def test_same_origin_absolute_with_query_rewritten_once(self):
        body = self._about(
            '<p><img src="http://testserver/media/a.jpg?w=1&amp;h=2" alt="站内"></p>'
        )
        self.assertIn('src="/media/a.jpg?w=1&amp;h=2"', body)
        self.assertNotIn("&amp;amp;", body)

    def test_backslash_path_not_treated_as_own(self):
        # 老浏览器把 \\ 当 /，'/\\evil.example/x.png' 会变成协议相对地址去外站取图。
        body = self._about('<p><img src="/\\evil.example/x.png" alt="怪地址"></p>')
        self.assertNotIn("<img", body)
        self.assertIn("外链图片未自动加载", body)
        self.assertNotIn("href=\"/\\evil.example", body)
    def test_webp_image_replaced_by_format_note(self):
        # IE8 解不了 WebP：硬塞 <img> 只会显示破图标，不如直接写清楚。
        body = self._about('<p><img src="/media/news/cover.webp" alt="封面"></p>')
        self.assertNotIn('src="/media/news/cover.webp"', body)
        self.assertIn("WEBP 格式", body)
        self.assertIn("旧版浏览器无法直接显示", body)

    def test_missing_original_becomes_placeholder(self):
        # 磁盘上的原图被删了：不要再输出 <img src>（那是破图标），换成文字说明。
        with mock.patch("legacy.sanitize.source_exists", return_value=False):
            body = self._about('<p><img src="/media/news/gone.jpg" alt="缺"></p>')
        self.assertNotIn("<img", body)
        self.assertNotIn("/media/news/gone.jpg", body)
        self.assertIn("原图已丢失", body)

    def test_empty_content_still_renders(self):
        body = self._about("")
        self.assertIn("我们做什么", body)

    def test_src_inside_title_does_not_become_attributes(self):
        # 审计 2026-11：旧实现按 <img[^>]*> 取整段、再取第一个 src= 拼回去。
        # title 里写 "src=… onerror=… 就会提前闭合 title 属性，
        # onerror 从「一段文字」变成真事件属性（存进正文即可匿名触发）。
        body = self._about(
            '<p><img title="x src=http://testserver/media/a.png onerror=alert(1) z"'
            ' src="/media/nope.png"></p>'
        )
        self.assertIn('src="/media/nope.png"', body)
        # 原样保留：title 值一个字节都没被改动。
        self.assertIn('title="x src=http://testserver/media/a.png onerror=alert(1) z"', body)
        names = attribute_names(body)
        self.assertEqual(sorted(n for n in names if n.startswith("on")), [])

    def test_escaped_quote_inside_title_does_not_become_attributes(self):
        body = self._about(
            '<p><img title="x &quot; src=http://testserver/media/a.png onerror=alert(1) z"'
            ' src="/media/nope.png"></p>'
        )
        self.assertIn('src="/media/nope.png"', body)
        names = attribute_names(body)
        self.assertEqual(sorted(n for n in names if n.startswith("on")), [])

    def test_gt_inside_alt_does_not_leak_external_image(self):
        # 审计 2026-11：<img\b[^>]*> 在引号里的 '>' 处截断，整段原样透出，
        # 外链图既没被拦、计数还是 0。
        body = self._about('<p><img alt="x>y" src="https://cdn.example.com/a.png"></p>')
        self.assertIn("1 张外链图片未自动加载", body)
        self.assertNotIn('src="https://cdn.example.com/a.png"', body)

    def test_absolute_own_host_with_backslash_is_unsafe(self):
        # 审计 2026-11：绝对地址走 netloc 分支时没查反斜杠，
        # 'http://<本站>/\evil.example/a.png' 会被改写成 '/\evil.example/a.png'，
        # 浏览器（WHATWG 解析）会去 evil.example 取图。
        body = self._about(r'<p><img src="http://testserver/\evil.example/a.png" alt="怪"></p>')
        self.assertNotIn("<img", body)
        self.assertIn("外链图片未自动加载", body)
        self.assertIn("无法识别的地址", body)
        self.assertNotIn("evil.example", body)

    def test_absolute_own_host_with_control_char_is_unsafe(self):
        # urlsplit 会吞掉 \t / \r，netloc 看起来仍是本站，归一化后却成了 //host。
        body = self._about(
            '<p><img src="http://testserver/\tevil.example/a.png" alt="怪"></p>'
        )
        self.assertNotIn("<img", body)
        self.assertIn("外链图片未自动加载", body)
        self.assertNotIn("evil.example", body)

    # 2026-11 二审向量：审计方要求逐条覆盖（见 artex 报告 §7）。
    def test_title_payload_with_extra_spaces(self):
        body = self._about(
            '<p><img title="a  src=http://testserver/media/a.png onerror=alert(1) z"'
            ' src="/media/nope.png"></p>'
        )
        self.assertEqual(sorted(n for n in attribute_names(body) if n.startswith("on")), [])

    def test_title_payload_with_tab_and_newline(self):
        for sep in ("\t", "\n"):
            body = self._about(
                '<p><img title="a%ssrc=http://testserver/media/a.png onerror=alert(1) z"'
                ' src="/media/nope.png"></p>' % sep
            )
            self.assertEqual(
                sorted(n for n in attribute_names(body) if n.startswith("on")), [], sep,
            )

    def test_alt_payload_does_not_become_attributes(self):
        body = self._about(
            '<p><img alt="x src=http://testserver/media/a.png onerror=alert(1) z"'
            ' src="/media/nope.png"></p>'
        )
        self.assertEqual(sorted(n for n in attribute_names(body) if n.startswith("on")), [])

    def test_own_host_with_double_slash_is_external(self):
        # http://<本站>//evil.example/a.png 归一化后是 //evil.example/a.png，
        # 浏览器会当成协议相对地址去 evil.example 取图（IE8 不执行 CSP）。
        for src in (
            "http://testserver//evil.example/a.png",
            "//testserver//evil.example/a.png",
            "http://evil.com@testserver//evil.example/a.png",
        ):
            body = self._about('<p><img src="%s" alt="怪"></p>' % src)
            self.assertNotIn("<img", body, src)
            self.assertNotIn('src="//evil.example', body, src)
            self.assertIn("外链图片未自动加载", body, src)
            self.assertIn("1 张外链图片未自动加载", body, src)

    def test_overlong_content_is_clipped(self):
        # 清洗是纯 CPU 的，超长正文在入口截断：生产单 worker，一篇 1MB 的
        # 稿件每个读者都要付好几秒，够把整站拖住。
        body = self._about("<p>%s</p>" % ("长" * (MAX_HTML_CHARS + 4096)))
        self.assertIn("legacy-truncated", body)
        self.assertLess(len(body), MAX_HTML_CHARS * 4)

    def test_same_content_hits_cache(self):
        html = "<p>%s</p>" % ("缓存" * 6000)
        first = sanitize_legacy_html(html, ["testserver"])
        second = sanitize_legacy_html(html, ["testserver"])
        self.assertEqual(first, second)
        self.assertEqual(first[0], second[0])


class ImageBoxTest(TestCase):
    """封面 / 展品 / 教程封面共用同一套「旧浏览器能不能显示」的判断。"""

    class _FakeStorage:
        def __init__(self, exists):
            self._exists = exists

        def exists(self, name):
            return self._exists

    class _FakeImage:
        def __init__(self, name, exists=True):
            self.name = name
            self.storage = ImageBoxTest._FakeStorage(exists)

        @property
        def url(self):
            return "/media/" + self.name

    def test_supported_format_returns_url(self):
        box = image_box(self._FakeImage("news/a.jpg"))
        self.assertEqual(box["url"], "/media/news/a.jpg")
        self.assertEqual(box["note"], "")

    def test_unsupported_formats_return_note_instead_of_url(self):
        for name in ("news/a.webp", "news/b.AVIF", "news/c.svg", "news/d.heic"):
            box = image_box(self._FakeImage(name))
            self.assertEqual(box["url"], "", name)
            self.assertIn("旧版浏览器无法直接显示", box["note"], name)

    def test_missing_file_returns_empty_box(self):
        self.assertEqual(
            image_box(None), {"url": "", "fallback": "", "mime": "", "note": ""},
        )

    def test_deleted_source_file_is_not_given_to_the_template(self):
        # 数据库里还留着路径、磁盘上的图却被删了：模板不能再拿到 URL。
        box = image_box(self._FakeImage("news/gone.jpg", exists=False))
        self.assertEqual(box["url"], "")
        self.assertEqual(box["fallback"], "")
        self.assertEqual(box["note"], "")


class IE3ImageFallbackTest(TestCase):
    """IE3 不能显示 PNG / BMP：IE3 页面把正文里这类图转成 JPEG 兜底。"""

    def setUp(self):
        self.tmp = Path(settings.BASE_DIR) / ".tmp-legacy-ie3-img"
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.media = self.tmp / "media"
        (self.media / "news").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.overridden = override_settings(MEDIA_ROOT=self.media, DATA_DIR=self.tmp)
        self.overridden.enable()
        self.addCleanup(self.overridden.disable)
        Image.new("RGB", (200, 100), (20, 90, 160)).save(
            self.media / "news" / "small.png", "PNG"
        )

    def test_ie3_gets_picture_with_jpeg_fallback(self):
        body, _external, _unsupported = sanitize_legacy_html(
            '<p><img src="/media/news/small.png" alt="图"></p>',
            ["testserver"],
            ie3=True,
        )
        self.assertIn("<picture>", body)
        self.assertIn("/legacy/img/", body)
        self.assertIn('width="200"', body)
        self.assertIn('height="100"', body)

    def test_modern_browser_keeps_png_directly(self):
        body, _external, _unsupported = sanitize_legacy_html(
            '<p><img src="/media/news/small.png" alt="图"></p>',
            ["testserver"],
        )
        self.assertNotIn("<picture>", body)
        self.assertIn('src="/media/news/small.png"', body)


class ImageFormatSniffTest(TestCase):
    """格式判断看文件头，不看扩展名：上传图常被改名。"""

    def setUp(self):
        super().setUp()
        self.tmp = Path(settings.BASE_DIR) / ".tmp-legacy-sniff"
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.media = self.tmp / "media"
        (self.media / "news").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.overridden = override_settings(MEDIA_ROOT=self.media, DATA_DIR=self.tmp)
        self.overridden.enable()
        self.addCleanup(self.overridden.disable)

    def test_webp_bytes_with_jpg_extension_need_fallback(self):
        from .images import needs_fallback, source_type

        (self.media / "news" / "actually-webp.jpg").write_bytes(
            b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 16)
        self.assertTrue(needs_fallback("/media/news/actually-webp.jpg"))
        self.assertEqual(source_type("/media/news/actually-webp.jpg"), "image/webp")

    def test_jpeg_bytes_with_webp_extension_do_not_need_fallback(self):
        from .images import needs_fallback, source_type

        (self.media / "news" / "actually-jpeg.webp").write_bytes(
            b"\xff\xd8\xff\xe0" + b"\x00" * 16)
        self.assertFalse(needs_fallback("/media/news/actually-jpeg.webp"))
        self.assertEqual(source_type("/media/news/actually-jpeg.webp"), "image/jpeg")

    def test_svg_is_detected_without_a_helpful_extension(self):
        from .images import needs_fallback, source_type

        (self.media / "news" / "drawing.bin").write_bytes(
            b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"></svg>')
        self.assertTrue(needs_fallback("/media/news/drawing.bin"))
        self.assertEqual(source_type("/media/news/drawing.bin"), "image/svg+xml")

    def test_missing_file_still_uses_the_extension(self):
        from .images import needs_fallback, source_type

        self.assertTrue(needs_fallback("/media/news/missing.webp"))
        self.assertEqual(source_type("/media/news/missing.webp"), "image/webp")


class ImageOrientationTest(TestCase):
    """服务端转码前先按 EXIF Orientation 摆正，否则手机竖拍图会躺倒。"""

    def setUp(self):
        super().setUp()
        self.tmp = Path(settings.BASE_DIR) / ".tmp-legacy-exif"
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.media = self.tmp / "media"
        (self.media / "news").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.overridden = override_settings(MEDIA_ROOT=self.media, DATA_DIR=self.tmp)
        self.overridden.enable()
        self.addCleanup(self.overridden.disable)
        photo = Image.new("RGB", (1600, 800), (10, 80, 160))
        exif = Image.Exif()
        exif[274] = 6  # Orientation: rotate 90° CW
        photo.save(self.media / "news" / "rotated.jpg", "JPEG", exif=exif)

    def test_exif_orientation_is_applied_before_scaling(self):
        from .images import scaled_url

        got = scaled_url("/media/news/rotated.jpg", 700)
        self.assertIsNotNone(got, "图片应该能读出来")
        # 摆正后是 800×1600，再限宽到 700 → 700×1400；不摆正会得到 700×350。
        self.assertEqual((got[1], got[2]), (700, 1400))


class ImageCacheLifetimeTest(TestCase):
    """图片缓存的寿命必须 ≥ 引用它的 HTML 的寿命。

    旧实现按张数（CACHE_KEEP=400）淘汰，会把「7 天后仍被页面引用」的图删掉，
    读者看到的就是 404 破图。这里把「按年龄淘汰 + 命中续命 + 升级过渡」钉住。
    """

    def setUp(self):
        super().setUp()
        self.tmp = Path(settings.BASE_DIR) / ".tmp-legacy-cache-age"
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.media = self.tmp / "media"
        (self.media / "news").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.overridden = override_settings(MEDIA_ROOT=self.media, DATA_DIR=self.tmp)
        self.overridden.enable()
        self.addCleanup(self.overridden.disable)
        from .images import _intrinsic_size_cached

        _intrinsic_size_cached.cache_clear()
        self.cache = self.tmp / "legacy-cache"

    def _cache_file(self, name, age_seconds):
        path = self.cache / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"jpeg")
        stamp = time.time() - age_seconds
        os.utime(path, (stamp, stamp))
        return path

    def _mark_policy_start(self, age_seconds):
        from .images import PRUNE_MARKER

        self.cache.mkdir(parents=True, exist_ok=True)
        (self.cache / PRUNE_MARKER).write_text(
            str(int(time.time() - age_seconds)), encoding="utf-8",
        )

    def test_prune_removes_only_files_older_than_window(self):
        from . import images

        self._mark_policy_start(images.CACHE_TTL_SECONDS + 60)
        fresh = self._cache_file("fresh.jpg", 10)
        week_old = self._cache_file("week-old.jpg", 7 * 24 * 3600)
        expired = self._cache_file("expired.jpg", 8 * 24 * 3600 + 60)
        images._prune()
        self.assertTrue(fresh.exists())
        self.assertTrue(week_old.exists(), "7 天内的文件可能仍被 HTML 引用")
        self.assertFalse(expired.exists(), "超过 TTL + 余量的文件才该删")

    def test_first_prune_after_upgrade_keeps_cache_and_marker(self):
        from . import images

        expired = self._cache_file("legacy.jpg", 30 * 24 * 3600)
        images._prune()
        self.assertTrue(expired.exists(), "升级后的第一轮不能删旧缓存")
        self.assertTrue((self.cache / images.PRUNE_MARKER).is_file())
        # 过渡期结束后，同一批旧文件才允许按年龄清理。
        self._mark_policy_start(images.CACHE_TTL_SECONDS + 60)
        images._prune()
        self.assertFalse(expired.exists())

    def test_cache_hit_touches_file(self):
        from .images import scaled_url

        Image.new("RGB", (900, 600), (10, 80, 160)).save(
            self.media / "news" / "big.jpg", "JPEG")
        self.assertIsNotNone(scaled_url("/media/news/big.jpg", 700))
        cached = list(self.cache.glob("*.jpg"))
        self.assertEqual(len(cached), 1)
        old = time.time() - 9 * 24 * 3600
        os.utime(cached[0], (old, old))
        self.assertIsNotNone(scaled_url("/media/news/big.jpg", 700))
        self.assertGreater(cached[0].stat().st_mtime, old + 3600,
                          "页面再渲染一次就该给缓存文件续命")

    def test_image_proxy_hit_touches_file(self):
        from .images import fallback_file

        token = "a" * 40
        path = self._cache_file(token + ".jpg", 9 * 24 * 3600)
        old = path.stat().st_mtime
        self.assertEqual(fallback_file(token), path)
        self.assertGreater(path.stat().st_mtime, old + 3600,
                          "浏览器直接读图也要续命")

    def test_html_and_image_cache_share_ttl(self):
        from . import images, sanitize

        self.assertEqual(sanitize.CACHE_SECONDS, images.CACHE_TTL_SECONDS)
        self.assertEqual(images.CACHE_TTL_SECONDS, 7 * 24 * 3600)


class CoverWebpSourceTest(TestCase):
    """WebP 封面：<source> 指原图，<img> 是缩到卡宽的 JPEG，尺寸按 JPEG 写。"""

    def setUp(self):
        super().setUp()
        self.tmp = Path(settings.BASE_DIR) / ".tmp-legacy-coverwebp"
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.media = self.tmp / "media"
        (self.media / "tutorial_covers").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.overridden = override_settings(MEDIA_ROOT=self.media, DATA_DIR=self.tmp)
        self.overridden.enable()
        self.addCleanup(self.overridden.disable)
        Image.new("RGB", (900, 600), (10, 80, 160)).save(
            self.media / "tutorial_covers" / "cover.webp", "WEBP")

    def test_webp_cover_source_is_original_and_img_is_jpeg(self):
        from .queries import _display_cover, image_box

        class _FakeImage:
            name = "tutorial_covers/cover.webp"
            storage = ImageBoxTest._FakeStorage(True)

            @property
            def url(self):
                return "/media/" + self.name

        box = image_box(_FakeImage())
        self.assertEqual(box["url"], "/media/tutorial_covers/cover.webp")
        img, dim, src = _display_cover(box, 520)
        self.assertEqual(src, "/media/tutorial_covers/cover.webp")
        self.assertTrue(img.startswith("/legacy/img/"), img)
        self.assertIn("sig=", img)
        self.assertEqual(dim, (520, 347))


class NewsListTest(LegacyTestCase):
    def test_list_shows_only_public_items(self):
        body = self.client.get("/legacy/news/").content.decode()
        self.assertIn("已过审的新闻标题", body)
        self.assertNotIn("待审核的新闻标题", body)
        self.assertNotIn("未发布的草稿标题", body)

    def test_list_ids_match_main_site_api_first_page(self):
        ids = list(public_news().values_list("id", flat=True)[:20])
        body = self.client.get("/legacy/news/").content.decode()
        positions = [body.find(f"/legacy/news/{pk}/") for pk in ids]
        self.assertTrue(all(p >= 0 for p in positions))
        self.assertEqual(positions, sorted(positions))

    def test_featured_only_on_unfiltered_first_page(self):
        self.approved.featured = True
        self.approved.save(update_fields=["featured"])
        first = self.client.get("/legacy/news/").content.decode()
        self.assertIn("头条", first)
        # 头条在列表里只出现一次（feature 卡与列表项互斥）
        self.assertEqual(first.count("/legacy/news/%d/" % self.approved.pk), 2)  # 卡片标题 + 缩略图/标题链接
        searched = self.client.get("/legacy/news/", {"q": "已过审"}).content.decode()
        self.assertNotIn("头条配图", searched)

    def test_search_matches_title_and_reports_empty(self):
        hit = self.client.get("/legacy/news/", {"q": "已过审"}).content.decode()
        self.assertIn("已过审的新闻标题", hit)
        miss = self.client.get("/legacy/news/", {"q": "不存在的关键词xyz"}).content.decode()
        self.assertIn("该关键词下暂无公开内容", miss)
        self.assertIn("清除筛选", miss)
        # 侧栏的「热门阅读」是全局口径、不随关键词变；只有主列该为空。
        main_col = miss.split('class="news-side"')[0]
        self.assertNotIn("已过审的新闻标题", main_col)
        self.assertIn("已过审的新闻标题", miss)

    def test_pagination_pages_and_clamps(self):
        for i in range(25):
            item = News.objects.create(
                title="分页样本 %02d" % i, author=self.author,
                is_published=True, published_at=timezone.now(),
            )
            open_review(news=item, actor=self.author, force_publish=True)
        first = self.client.get("/legacy/news/")
        self.assertEqual(first.status_code, 200)
        self.assertContains(first, "第 1 / 2 页")
        second = self.client.get("/legacy/news/", {"page": 2}).content.decode()
        self.assertIn("第 2 / 2 页", second)
        # 非法 / 越界页码不报错：退回第 1 页，或收敛到最后一页
        self.assertEqual(self.client.get("/legacy/news/", {"page": "abc"}).status_code, 200)
        clamp = self.client.get("/legacy/news/", {"page": 999}).content.decode()
        self.assertIn("第 2 / 2 页", clamp)

    def test_search_keeps_keyword_across_pages(self):
        for i in range(23):
            item = News.objects.create(
                title="搜索样本 %02d" % i, author=self.author,
                is_published=True, published_at=timezone.now(),
            )
            open_review(news=item, actor=self.author, force_publish=True)
        body = self.client.get("/legacy/news/", {"q": "搜索样本"}).content.decode()
        self.assertIn("第 1 / 2 页", body)
        self.assertIn("q=%E6%90%9C%E7%B4%A2%E6%A0%B7%E6%9C%AC", body)
        second = self.client.get("/legacy/news/", {"q": "搜索样本", "page": 2}).content.decode()
        self.assertIn("第 2 / 2 页", second)
        self.assertNotIn("已过审的新闻标题", second)

    def test_list_headers_and_no_script(self):
        response = self.client.get("/legacy/news/")
        self.assertEqual(response["X-Frame-Options"], "DENY")
        self.assertEqual(response["Referrer-Policy"], "no-referrer")
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertNotIn("<script", response.content.decode().lower())

    def test_tag_cloud_counts_only_public_news(self):
        """审计 2026-11：标签云计数恒 0（把 Q(pk__in=…) 挂到 Tag 上，pk 解析成 Tag.pk），
        cnt__gt=0 又把空计数全滤掉，页面上的标签云从 v1.2.0 起一直是空的。"""
        public_tag = Tag.objects.create(name="公开标签", color="#3a7")
        pending_tag = Tag.objects.create(name="待审标签", color="#a37")
        self.approved.tags.add(public_tag)
        self.pending.tags.add(pending_tag)
        body = self.client.get("/legacy/news/").content.decode()
        self.assertIn('公开标签 <span class="branddot">·</span> 1', body)
        # 待审稿件既不该出现在列表里，也不该借标签名泄露出来。
        self.assertNotIn("待审标签", body)

    def test_control_characters_in_query_return_400(self):
        """审计 2026-11：?q=%00 在线上 PG 上直接 500（文本字段不收 NUL）。"""
        response = self.client.get("/legacy/news/", {"q": "\x00"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("无法搜索", response.content.decode())
        # 错误页也别让缓存叼走：换个关键词的人不该拿到上一个 400。
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_control_characters_never_reach_the_database(self):
        for value in ("\x00", "公开\x07标签", "\x1f", "\x7f"):
            response = self.client.get("/legacy/news/", {"q": value})
            self.assertEqual(response.status_code, 400, repr(value))


class NewsDetailTest(LegacyTestCase):
    def setUp(self):
        super().setUp()
        # 正文站内图、WebP 封面都要真的在磁盘上：_file_url 会查 storage.exists。
        self.tmp = Path(settings.BASE_DIR) / ".tmp-legacy-newsdetail"
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.media = self.tmp / "media"
        (self.media / "news").mkdir(parents=True)
        (self.media / "news_covers" / "thumbs").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.overridden = override_settings(MEDIA_ROOT=self.media, DATA_DIR=self.tmp)
        self.overridden.enable()
        self.addCleanup(self.overridden.disable)
        Image.new("RGB", (240, 160), (200, 20, 20)).save(
            self.media / "news" / "local.jpg", "JPEG")
        Image.new("RGB", (240, 160), (20, 120, 60)).save(
            self.media / "news_covers" / "thumbs" / "1000013849.webp", "WEBP")

    def test_crumb_sits_above_both_columns(self):
        """面包屑必须在两栏之上：留在正文栏里时，侧栏会比正文卡片高一行。"""
        body = self.client.get("/legacy/news/%d/" % self.approved.pk).content.decode()
        self.assertLess(body.index('class="crumb detail-crumb"'),
                        body.index('class="detail-layout"'))
        col = body.index('class="article-col"')
        art = body.index('class="detail-article"')
        self.assertNotIn("detail-crumb", body[col:art],
                         "面包屑要在 article-col 外面，否则两栏顶端不齐")
    def test_detail_renders_content(self):
        self.approved.content = "<p>正文第一段</p><h2>小标题</h2><p>第二段</p>"
        self.approved.save(update_fields=["content"])
        body = self.client.get("/legacy/news/%d/" % self.approved.pk).content.decode()
        self.assertIn("已过审的新闻标题", body)
        self.assertIn("正文第一段", body)
        self.assertIn("小标题", body)
        self.assertIn("阅读", body)
        self.assertIn("来源：传媒社", body)

    def test_hidden_items_are_404(self):
        for pk in (self.pending.pk, self.draft.pk, 999999):
            response = self.client.get("/legacy/news/%d/" % pk)
            self.assertEqual(response.status_code, 404, pk)
        body = self.client.get("/legacy/news/%d/" % self.pending.pk).content.decode()
        self.assertIn("不存在", body)
        self.assertNotIn("待审核的新闻标题", body)

    def test_detail_does_not_count_a_read(self):
        # 只读：不写 NewsView、不 +1 阅读数（主站详情才计数）
        before = News.objects.get(pk=self.approved.pk).views
        self.client.get("/legacy/news/%d/" % self.approved.pk)
        self.assertEqual(News.objects.get(pk=self.approved.pk).views, before)

    def test_detail_sanitizes_and_replaces_external_images(self):
        self.approved.content = (
            "<p>安全段落</p><script>alert('xss')</script>"
            '<img src="https://cdn.example.com/a.png" alt="外链">'
            '<img src="/media/news/local.jpg" alt="站内">'
        )
        self.approved.save(update_fields=["content"])
        body = self.client.get("/legacy/news/%d/" % self.approved.pk).content.decode()
        self.assertNotIn("<script", body.lower())
        self.assertNotIn("alert('xss')", body)
        self.assertNotIn('src="https://cdn.example.com/a.png"', body)
        self.assertIn("外链图片未自动加载", body)
        self.assertIn('src="/media/news/local.jpg"', body)

    def test_retro_cover_is_centered(self):
        self.approved.cover_image.name = "news/local.jpg"
        self.approved.save(update_fields=["cover_image"])
        body = self.client.get("/legacy-retro/news/%d/" % self.approved.pk).content.decode()
        self.assertRegex(
            body,
            r'<td align="center">\s*<img [^>]*alt="已过审的新闻标题" width="600"',
        )

    def test_retro_content_images_break_lines(self):
        self.approved.content = (
            '<p>前文<img src="/media/news/local.jpg" alt="甲">'
            '<img src="/media/news/local.jpg" alt="乙">后文</p>'
        )
        self.approved.save(update_fields=["content"])
        body = self.client.get("/legacy-retro/news/%d/" % self.approved.pk).content.decode()
        self.assertRegex(
            body,
            r'前文<br><img [^>]*alt="甲"[^>]*><br><img [^>]*alt="乙"[^>]*><br>后文',
        )

    def test_webp_cover_uses_jpeg_fallback(self):
        # 线上确有 WebP 封面（旧编辑器上传）：现代浏览器拿原图，旧浏览器拿 JPEG 兜底，
        # <img src> 绝不能直接指 WebP，否则 IE8 是破图标。
        self.approved.cover_image.name = "news_covers/thumbs/1000013849.webp"
        self.approved.save(update_fields=["cover_image"])
        body = self.client.get("/legacy/news/%d/" % self.approved.pk).content.decode()
        self.assertIn("<picture>", body)
        self.assertIn('type="image/webp"', body)
        self.assertIn('srcset="/media/news_covers/thumbs/1000013849.webp"', body)
        self.assertIn("/legacy/img/", body)
        self.assertNotIn('<img src="/media/news_covers/thumbs/1000013849.webp"', body)
        listed = self.client.get("/legacy/news/").content.decode()
        self.assertNotIn("1000013849.webp", listed)

    def test_related_excludes_self(self):
        body = self.client.get("/legacy/news/%d/" % self.approved.pk).content.decode()
        self.assertNotIn("/legacy/news/%d/" % self.approved.pk + '"', body.split("相关阅读")[1] if "相关阅读" in body else "")

    def test_news_views_are_read_only(self):
        from django.test import RequestFactory

        from . import views

        factory = RequestFactory()
        cases = (
            (views.news_list, "/legacy/news/"),
            (views.news_detail, "/legacy/news/1/"),
        )
        for view, path in cases:
            for method in ("post", "put", "patch", "delete"):
                response = view(getattr(factory, method)(path), pk=1) if view is views.news_detail else view(getattr(factory, method)(path))
                self.assertEqual(response.status_code, 405, "%s %s" % (method.upper(), path))

    def test_head_allowed(self):
        self.assertEqual(self.client.head("/legacy/news/").status_code, 200)
        self.assertEqual(
            self.client.head("/legacy/news/%d/" % self.approved.pk).status_code, 200,
        )

    def test_detail_headers(self):
        response = self.client.get("/legacy/news/%d/" % self.approved.pk)
        self.assertEqual(response["Content-Security-Policy"], (
            "default-src 'none'; style-src 'self'; img-src 'self'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
        ))
        self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")
        self.assertNotIn("Set-Cookie", response.headers)


# ==================== PR3：活动 / 教程 ====================


class _ReviewFixtureMixin:
    """造「已过审」/「待审」对象：open_review 之后按需走一次 APPROVE。

    不能自己批自己（reviews/lifecycle 的 L-10 限制），所以另建一个持
    reviews.moderate 的审核员来执行 APPROVE。
    """

    def _make_moderator(self):
        from django.contrib.auth.models import Permission

        user = User.objects.create_user("legacy_mod", password="x")
        user.user_permissions.add(
            Permission.objects.get(content_type__app_label="reviews", codename="moderate"),
        )
        return User.objects.get(pk=user.pk)

    def _approve(self, review):
        from reviews.lifecycle import APPROVE, apply
        from reviews.models import Review

        if review is not None and review.status != Review.STATUS_APPROVED:
            apply(APPROVE, review, self.mod)
        return review


class ActivitiesTest(_ReviewFixtureMixin, LegacyTestCase):
    def setUp(self):
        super().setUp()
        # 展品封面现在要过 storage.exists：给这个类一份临时 MEDIA_ROOT 和一张真图。
        self.tmp = Path(settings.BASE_DIR) / ".tmp-legacy-activities"
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.media = self.tmp / "media"
        (self.media / "attachments").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.overridden = override_settings(MEDIA_ROOT=self.media, DATA_DIR=self.tmp)
        self.overridden.enable()
        self.addCleanup(self.overridden.disable)
        Image.new("RGB", (240, 160), (10, 80, 160)).save(
            self.media / "attachments" / "demo.jpg", "JPEG")
        from activities.models import Activity
        from reviews.lifecycle import open_review

        self.mod = self._make_moderator()
        now = timezone.now()
        common = {
            "creator": self.author,
            "status": "open",
            "body": "<p>活动正文</p>",
            "start_at": now - timedelta(hours=1),
            "end_at": now + timedelta(days=3),
        }
        self.delib = Activity.objects.create(
            type="deliberation", audience="public", title="公开众议标题", **common,
        )
        self._approve(open_review(activity=self.delib, actor=self.author))
        self.exhibition = Activity.objects.create(
            type="exhibition", audience="public", title="公开展示标题", **common,
        )
        self._approve(open_review(activity=self.exhibition, actor=self.author))
        self.survey = Activity.objects.create(
            type="survey", audience="public", title="公开调研标题", **common,
        )
        self._approve(open_review(activity=self.survey, actor=self.author))
        self.members_only = Activity.objects.create(
            type="deliberation", audience="members", title="仅成员可见标题", **common,
        )
        self._approve(open_review(activity=self.members_only, actor=self.author))
        self.pending = Activity.objects.create(
            type="deliberation", audience="public", title="待审活动标题", **common,
        )
        open_review(activity=self.pending, actor=self.author)
        self.collection = Activity.objects.create(
            type="collection", audience="public", title="征集活动标题", **common,
        )
        self._approve(open_review(activity=self.collection, actor=self.author))

    def test_list_shows_only_public_and_reviewed(self):
        body = self.client.get("/legacy/activities/").content.decode()
        for title in ("公开众议标题", "公开展示标题", "公开调研标题"):
            self.assertIn(title, body)
        # 反证：受众条件、审核条件、类型白名单任一漏掉，下面三行都会露出来。
        self.assertNotIn("仅成员可见标题", body)
        self.assertNotIn("待审活动标题", body)
        self.assertNotIn("征集活动标题", body)

    def test_public_activity_without_review_keeps_legacy_exception(self):
        from activities.models import Activity
        from common.models import ContentTarget
        from reviews.models import Review

        now = timezone.now()
        activity = Activity.objects.create(
            type="deliberation",
            audience="public",
            title="无审核记录活动标题",
            creator=self.author,
            status="open",
            body="<p>历史兼容活动</p>",
            start_at=now - timedelta(hours=1),
            end_at=now + timedelta(days=3),
        )
        target = ContentTarget.objects.create(kind="activity", object_id=activity.pk)
        self.assertFalse(Review.objects.filter(target=target).exists())

        from .queries import public_activities

        self.assertTrue(public_activities().filter(pk=activity.pk).exists())
        body = self.client.get("/legacy/activities/").content.decode()
        self.assertIn("无审核记录活动标题", body)

    def test_list_ids_match_main_site_api(self):
        from .queries import public_activities

        api = self.client.get("/activities/activities/")
        self.assertEqual(api.status_code, 200)
        payload = api.json()
        rows = payload["results"] if isinstance(payload, dict) else payload
        self.assertEqual(
            sorted(public_activities().values_list("id", flat=True)),
            sorted(row["id"] for row in rows),
        )

    def test_type_tab_filters(self):
        body = self.client.get("/legacy/activities/", {"type": "survey"}).content.decode()
        self.assertIn("公开调研标题", body)
        self.assertNotIn("公开众议标题", body)

    def test_unknown_type_falls_back_to_all(self):
        body = self.client.get("/legacy/activities/", {"type": "bogus"}).content.decode()
        self.assertIn("公开众议标题", body)

    def test_detail_shows_vote_aggregate(self):
        from activities.models import Ballot, BallotSelection, VoteOption

        option_a = VoteOption.objects.create(activity=self.delib, text="选项甲", order=1)
        VoteOption.objects.create(activity=self.delib, text="选项乙", order=2)
        ballot = Ballot.objects.create(activity=self.delib, voter=self.author)
        BallotSelection.objects.create(ballot=ballot, option=option_a)

        body = self.client.get(f"/legacy/activities/{self.delib.pk}/").content.decode()
        self.assertIn("选项甲", body)
        self.assertIn("选项乙", body)
        # 1 票 / 1 票合计 = 100%，全在模板里算好，页面不跑脚本。
        self.assertIn("100%", body)

    def test_secret_ballot_does_not_leak_voter(self):
        from activities.models import Ballot

        self.delib.is_secret_ballot = True
        self.delib.save(update_fields=["is_secret_ballot"])
        voter = User.objects.create_user("secret_voter", password="x")
        Ballot.objects.create(activity=self.delib, voter=voter)
        body = self.client.get(f"/legacy/activities/{self.delib.pk}/").content.decode()
        # 秘密投票：连投票人是谁都不能出现在页面上。
        self.assertNotIn("secret_voter", body)

    def test_members_only_detail_is_404(self):
        response = self.client.get(f"/legacy/activities/{self.members_only.pk}/")
        self.assertEqual(response.status_code, 404)
        self.assertIn("这个活动不存在", response.content.decode())

    def test_pending_detail_is_404(self):
        self.assertEqual(
            self.client.get(f"/legacy/activities/{self.pending.pk}/").status_code, 404,
        )

    def test_collection_detail_is_404(self):
        self.assertEqual(
            self.client.get(f"/legacy/activities/{self.collection.pk}/").status_code, 404,
        )

    def test_exhibition_shows_same_origin_cover_only(self):
        from activities.models import Exhibit
        from attachments.models import Attachment
        from common.models import ContentTarget

        with_cover = Exhibit.objects.create(activity=self.exhibition, title="有封面的展品")
        without = Exhibit.objects.create(activity=self.exhibition, title="没封面的展品")
        target = ContentTarget.objects.create(kind="exhibit", object_id=with_cover.pk)
        Attachment.objects.create(
            uploaded_by=self.author,
            target=target,
            file="attachments/demo.jpg",
            file_type="image",
            file_name="demo.jpg",
            file_size=1024,
        )
        body = self.client.get(f"/legacy/activities/{self.exhibition.pk}/").content.decode()
        self.assertIn("有封面的展品", body)
        self.assertIn("没封面的展品", body)
        self.assertIn('src="/media/attachments/demo.jpg"', body)
        self.assertIn("暂无配图", body)

    def test_survey_detail_does_not_render_questionnaire(self):
        body = self.client.get(f"/legacy/activities/{self.survey.pk}/").content.decode()
        self.assertIn("不显示问卷", body)
        # 调研表单一个输入控件都不许出现：旧浏览器提交不了，页面也绝不接收。
        for tag in ("<form", "<input", "<textarea", "<select"):
            self.assertNotIn(tag, body)

    def test_activity_body_is_sanitized(self):
        self.delib.body = '<p>正常段落</p><script>alert("x")</script>'
        self.delib.save(update_fields=["body"])
        body = self.client.get(f"/legacy/activities/{self.delib.pk}/").content.decode()
        self.assertIn("正常段落", body)
        self.assertNotIn('alert("x")', body)

    def test_home_lists_public_activities_only(self):
        body = self.client.get("/legacy/").content.decode()
        self.assertIn("近期活动", body)
        self.assertIn("公开众议标题", body)
        self.assertNotIn("仅成员可见标题", body)

    def test_detail_headers_and_no_cookie(self):
        response = self.client.get(f"/legacy/activities/{self.delib.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Frame-Options"], "DENY")
        self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")
        self.assertTrue(response["Content-Security-Policy"].startswith("default-src 'none'"))
        self.assertEqual(response.cookies, {})

    def test_activity_views_reject_write_methods(self):
        from django.test import RequestFactory

        from . import views

        factory = RequestFactory()
        for view, path in (
            (views.activities_list, "/legacy/activities/"),
            (views.activity_detail, f"/legacy/activities/{self.delib.pk}/"),
        ):
            for method in ("post", "put", "patch", "delete"):
                response = view(getattr(factory, method)(path), pk=self.delib.pk) if "detail" in view.__name__ else view(getattr(factory, method)(path))
                self.assertEqual(response.status_code, 405, f"{method.upper()} {path}")


class TutorialsTest(_ReviewFixtureMixin, LegacyTestCase):
    def setUp(self):
        super().setUp()
        from reviews.lifecycle import open_review
        from tutorials.models import Tutorial

        self.mod = self._make_moderator()
        self.video = Tutorial.objects.create(
            title="视频教程标题",
            description="教程简介文字",
            file="tutorials/demo.mp4",
            file_type="video",
            file_name="demo.mp4",
            file_size=1048576,
            uploader=self.author,
        )
        self._approve(open_review(tutorial=self.video, actor=self.author))
        self.document = Tutorial.objects.create(
            title="文档教程标题",
            file="tutorials/demo.pdf",
            file_type="document",
            file_name="demo.pdf",
            file_size=2048,
            uploader=self.author,
        )
        self._approve(open_review(tutorial=self.document, actor=self.author))
        self.pending = Tutorial.objects.create(
            title="待审教程标题",
            file="tutorials/pending.mp4",
            file_type="video",
            file_name="pending.mp4",
            file_size=1024,
            uploader=self.author,
        )
        open_review(tutorial=self.pending, actor=self.author)

    def test_file_url_rejects_external_or_ambiguous_urls(self):
        from types import SimpleNamespace

        from .queries import _file_url

        for unsafe in ("//cdn.example/file.pdf", r"/\cdn.example/file.pdf"):
            with self.subTest(url=unsafe):
                self.assertEqual(_file_url(SimpleNamespace(url=unsafe)), "")
        self.assertEqual(
            _file_url(SimpleNamespace(url="/media/tutorials/demo.pdf")),
            "/media/tutorials/demo.pdf",
        )

    def test_list_shows_only_approved(self):
        body = self.client.get("/legacy/tutorials/").content.decode()
        self.assertIn("视频教程标题", body)
        self.assertIn("文档教程标题", body)
        self.assertNotIn("待审教程标题", body)

    def test_list_reuses_news_row_layout(self):
        """列表直接复用新闻栏：主栏行 + 侧栏，不再是三栏卡片网格。"""
        body = self.client.get("/legacy/tutorials/").content.decode()
        self.assertIn('class="news-layout"', body)
        self.assertIn('class="news-main"', body)
        self.assertIn('class="news-side"', body)
        self.assertIn('class="news-item"', body)
        self.assertIn('class="thumb"', body)
        self.assertIn("热门教程", body)
        self.assertIn("教程形式", body)
        self.assertIn("播放", body)
        self.assertIn("收藏", body)
        self.assertNotIn("tgrid", body)
        self.assertNotIn("tcard", body)

    def test_list_ids_match_main_site_api(self):
        from .queries import public_tutorials

        api = self.client.get("/tutorials/tutorials/")
        self.assertEqual(api.status_code, 200)
        payload = api.json()
        rows = payload["results"] if isinstance(payload, dict) else payload
        self.assertEqual(
            sorted(public_tutorials().values_list("id", flat=True)),
            sorted(row["id"] for row in rows),
        )

    def test_detail_gives_download_link_not_embed(self):
        body = self.client.get(f"/legacy/tutorials/{self.video.pk}/").content.decode()
        self.assertIn("/media/tutorials/demo.mp4", body)
        self.assertIn("demo.mp4", body)
        # 旧浏览器不吃 <video>：页面里绝不能出现内嵌播放器。
        self.assertNotIn("<video", body)
        self.assertNotIn("<iframe", body)
        self.assertNotIn("<script", body)
        self.assertIn("不内嵌视频", body)

    def test_detail_renders_description(self):
        body = self.client.get(f"/legacy/tutorials/{self.video.pk}/").content.decode()
        self.assertIn("教程简介文字", body)

    def test_retro_cover_placeholder_is_centered(self):
        body = self.client.get(f"/legacy-retro/tutorials/{self.video.pk}/").content.decode()
        self.assertRegex(
            body,
            r'<table align="center" width="600"[^>]*bgcolor="#eef2f7"',
        )

    def test_pending_detail_is_404(self):
        self.assertEqual(
            self.client.get(f"/legacy/tutorials/{self.pending.pk}/").status_code, 404,
        )

    def test_detail_headers(self):
        response = self.client.get(f"/legacy/tutorials/{self.video.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Frame-Options"], "DENY")
        self.assertEqual(response.cookies, {})

    def test_tutorial_views_reject_write_methods(self):
        from django.test import RequestFactory

        from . import views

        factory = RequestFactory()
        self.assertEqual(views.tutorials_list(factory.post("/legacy/tutorials/")).status_code, 405)
        self.assertEqual(
            views.tutorial_detail(factory.delete("/x/"), pk=self.video.pk).status_code, 405,
        )

class AboutBlocksTest(TestCase):
    """关于页的区块级行为：全景说明、附件下载、锚点目录。"""

    def setUp(self):
        # 迁移里已经种了默认区块，这里按键覆盖而不是新建。
        AboutPage.objects.update_or_create(
            pk=1, defaults={
                "title": "关于南汇一中传媒社", "founded": "2026.03",
                "advisor": "信息组", "intro": "<p>简介正文</p>",
            },
        )
        AboutBlock.objects.update_or_create(
            key="campus-overview", defaults={
                "title": "校园全景", "order": 3,
                "content": '<iframe src="https://pano.example/view"></iframe><p>全景说明</p>',
            },
        )
        doc, _ = AboutBlock.objects.update_or_create(
            key="support", defaults={
                "title": "支持我们", "order": 4, "content": "<p>支持正文</p>",
            },
        )
        # 不落盘：只赋值文件名，url 可用、size 取不到时走「未知大小」分支。
        doc.document = "about_documents/support.pdf"
        doc.save(update_fields=["document"])

    def _body(self):
        return self.client.get("/legacy/about/").content.decode()

    def test_campus_panorama_block_only_shows_note(self):
        body = self._body()
        self.assertIn("校园全景图需要支持 WebGL 的浏览器", body)
        # 正文与 iframe 整块不输出，只保留说明。
        self.assertNotIn("全景说明", body)
        self.assertNotIn("pano.example", body)
        self.assertNotIn("<iframe", body.lower())

    def test_attachment_becomes_download_link(self):
        body = self._body()
        self.assertIn('href="/media/about_documents/support.pdf"', body)
        self.assertIn("support.pdf", body)
        self.assertIn("附件：", body)

    def test_asset_url_carries_content_hash(self):
        """CSS 链接带内容指纹：nginx 给 /static/ 7 天缓存，没有指纹就会看到旧样式。"""
        body = self._body()
        self.assertRegex(body, r'legacy\.css\?v=[0-9a-f]{8}"')

    def test_toc_links_to_every_block(self):
        body = self._body()
        self.assertIn('href="#intro"', body)
        self.assertIn('href="#block-campus-overview"', body)
        self.assertIn('href="#block-support"', body)
        self.assertIn('id="block-campus-overview"', body)
        self.assertIn('id="block-support"', body)

class HomeOverviewTest(TestCase):
    """首页「社团概览」：第二行是成员数，口径同主站 /news/news/overview/。"""

    def test_overview_shows_roster_member_count(self):
        MemberIdentity.objects.create(code="L001", name="甲同学", admit_year=2026, cohort=1)
        MemberIdentity.objects.create(code="L002", name="乙同学", admit_year=2026, cohort=1)
        body = self.client.get("/legacy/").content.decode()
        self.assertIn("社团概览", body)
        self.assertIn('<span class="v">2</span>', body)
        # 指导教师挪去「关于我们」页了，概览卡不再占这一行。
        self.assertNotIn("指导教师", body)


class HomeSidebarTest(TestCase):
    """首页侧栏「小工具」卡：教程集锦入口。"""

    def test_home_sidebar_links_the_tutorials(self):
        body = self.client.get("/legacy/").content.decode()
        self.assertIn("小工具", body)
        self.assertIn('href="/legacy/tutorials/"', body)
        self.assertNotIn("/legacy/schedule/", body)


class RoutingTest(TestCase):
    def test_missing_trailing_slash_redirects_to_legacy_home(self):
        """少写斜杠不能掉进 SPA 兜底——那正是旧浏览器看到白屏的老路。"""
        resp = self.client.get("/legacy")
        self.assertEqual(resp.status_code, 301)
        self.assertEqual(resp["Location"], "/legacy/")

    def test_redirect_writes_no_cookie_and_no_cookie_vary(self):
        """审计 2026-11 观察①：前缀只写 "/legacy/" 时，"/legacy" 这一跳没被豁免，
        响应会种设备 Cookie、Vary 里带 Cookie，共享缓存从此永不命中。"""
        resp = self.client.get("/legacy")
        self.assertEqual(list(resp.cookies.keys()), [])
        self.assertNotIn("cookie", (resp.headers.get("Vary") or "").lower())


class UnknownPathTest(TestCase):
    def test_unknown_legacy_path_uses_legacy_404_page(self):
        """兜底路由：不能让旧浏览器吃 Django 默认的英文纯文本 404。"""
        for path in ("/legacy/nope/", "/legacy/news/abc/"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 404, path)
            body = resp.content.decode()
            self.assertIn("这个页面不存在", body, path)
            self.assertIn("兼容性精简版", body, path)
            self.assertNotIn("Page not found", body, path)


class RateLimitTest(TestCase):
    """公开读限流：阈值临时调低，验证第 3 次请求 429 且页面仍可读、头仍齐全。"""

    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_third_request_is_throttled_but_still_readable(self):
        with mock.patch.object(PublicReadThrottle, "RATE", "2/min"):
            cache.clear()
            self.assertEqual(self.client.get("/legacy/").status_code, 200)
            self.assertEqual(self.client.get("/legacy/").status_code, 200)
            resp = self.client.get("/legacy/")
        self.assertEqual(resp.status_code, 429)
        self.assertIn("请求太频繁", resp.content.decode())
        self.assertGreaterEqual(int(resp["Retry-After"]), 1)
        # 限流页同样是 legacy 页面：安全头一个不少，也不种 Cookie。
        self.assertEqual(resp["X-Frame-Options"], "DENY")
        self.assertIn("default-src 'none'", resp["Content-Security-Policy"])
        self.assertEqual(list(resp.cookies.keys()), [])
        # 429 是按「这个请求」的状态生成的，被缓存 60 秒会分发给别的访客。
        self.assertEqual(resp["Cache-Control"], "no-store")

    def test_image_endpoint_has_its_own_budget(self):
        """审计 2026-11：image() 此前完全没有限流，脚本可以无限打磁盘读 + 同步转码。
        现在按自己的额度计数，且用完了不把 429 缓存出去。"""
        url = "/legacy/img/" + "0" * 40 + ".jpg"
        with mock.patch.object(LegacyImageThrottle, "RATE", "2/min"):
            cache.clear()
            self.assertEqual(self.client.get(url).status_code, 404)
            self.assertEqual(self.client.get(url).status_code, 404)
            resp = self.client.get(url)
        # 额度用尽不返回空白 429：给一张固定的占位 JPEG，页面最多是占位图，不是破图标。
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "image/jpeg")
        self.assertTrue(resp.content.startswith(b"\xff\xd8"), "应当是 JPEG 字节")
        self.assertEqual(resp["X-Legacy-Throttled"], "1")
        self.assertEqual(resp["Cache-Control"], "no-store")
        self.assertGreaterEqual(int(resp["Retry-After"]), 1)

    def test_blocked_requests_do_not_leak_other_pages(self):
        with mock.patch.object(PublicReadThrottle, "RATE", "1/min"):
            cache.clear()
            self.assertEqual(self.client.get("/legacy/news/").status_code, 200)
            resp = self.client.get("/legacy/about/")
        self.assertEqual(resp.status_code, 429)
        self.assertNotIn("关于南汇一中传媒社", resp.content.decode())


class MobileLayoutTest(TestCase):
    """手机窄屏适配（实验性）：只验证开关存在，不验证具体断点效果。

    真机矩阵没有做，也没打算做——这里能守住的是两件会「悄悄变坏」的事：
    一是 viewport 声明被删掉（手机又回到 980px 虚拟宽度），
    二是媒体查询被写成不带 only 的形式（老浏览器就可能误用覆盖规则）。
    """

    def test_viewport_meta_declared(self):
        body = self.client.get("/legacy/").content.decode()
        self.assertIn('<meta name="viewport" content="width=device-width, initial-scale=1">', body)

    def test_every_media_query_is_hidden_from_old_browsers(self):
        from django.contrib.staticfiles import finders

        path = finders.find("legacy/legacy.css")
        self.assertTrue(path, "找不到 legacy/legacy.css")
        with open(path, encoding="utf-8") as fh:
            css = fh.read()
        # 注释里也会出现「@media」字样（解释为什么把规则藏进媒体查询），先摘掉再扫。
        css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        queries = re.findall(r"@media[^{]*", css)
        self.assertGreaterEqual(len(queries), 2, "手机适配的媒体查询不见了")
        for query in queries:
            head = query.replace("@media", "").strip()
            # \0screen 是 IE8 专用：IE6/7 根本没有媒体查询，IE9+ 也解析不了；
            # 其余查询必须带 only，让老浏览器整块丢弃。
            self.assertTrue(
                head.startswith("only screen") or head == "\\0screen",
                query,
            )
        self.assertIn("@media only screen and (max-width: 720px)", css)


class WebpFallbackTest(LegacyTestCase):
    """WebP 分层：能解 WebP 的浏览器看原图，解不了的（IE 全系）看 JPEG 兜底。

    这一版之前的做法是一律换成文字说明，结果现代浏览器也被一起降级了
    （用户报「你是直接把 WebP 拦截导致所有浏览器都看不了」）。
    """

    def setUp(self):
        super().setUp()
        self.tmp = Path(settings.BASE_DIR) / ".tmp-legacy-webp"
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.media = self.tmp / "media"
        thumbs = self.media / "news_covers" / "thumbs"
        thumbs.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.overridden = override_settings(MEDIA_ROOT=self.media, DATA_DIR=self.tmp)
        self.overridden.enable()
        self.addCleanup(self.overridden.disable)
        Image.new("RGB", (900, 600), (10, 80, 160)).save(thumbs / "sample.webp", "WEBP")
        self.approved.cover_image.name = "news_covers/thumbs/sample.webp"
        self.approved.save(update_fields=["cover_image"])

    def _detail(self):
        return self.client.get("/legacy/news/%d/" % self.approved.pk).content.decode()

    def _fallback_urls(self, body):
        return sorted(set(re.findall(r"/legacy/img/[0-9a-f]{40}\.jpg", body)))

    def _signed_urls(self, body):
        from html import unescape

        return sorted(set(
            unescape(url)
            for url in re.findall(r'/legacy/img/[0-9a-f]{40}\.jpg\?[^"]+', body)
        ))

    def test_detail_wraps_webp_in_picture(self):
        body = self._detail()
        self.assertIn("<picture>", body)
        self.assertIn('type="image/webp"', body)
        self.assertIn('srcset="/media/news_covers/thumbs/sample.webp"', body)
        # 原图没被藏起来：能解 WebP 的浏览器照样看到它。
        self.assertNotIn("WEBP 格式", body)

    def test_small_webp_cover_still_uses_jpeg_fallback(self):
        """比栏宽还小的 WebP 封面：不缩放，但 <img> 仍必须是 JPEG 兜底。

        用户真机回归：474×670 的 WebP 封面在 IE6 里是一整块空白——因为它没超
        700，缩放分支原样返回了 .webp，兜底图被覆盖掉，旧 IE 解不了 WebP。
        """
        small = self.tmp / "media" / "news_covers" / "thumbs" / "small.webp"
        Image.new("RGB", (420, 560), (200, 30, 30)).save(small, "WEBP")
        self.approved.cover_image.name = "news_covers/thumbs/small.webp"
        self.approved.save(update_fields=["cover_image"])
        body = self._detail()
        self.assertIn("<picture>", body)
        self.assertIn('srcset="/media/news_covers/thumbs/small.webp"', body)
        self.assertRegex(
            body,
            r'<img src="/legacy/img/[0-9a-f]{40}\.jpg\?[^"]*" alt="[^"]*" width="420" height="560">',
            "WebP 头图的 <img> 必须指向 JPEG 兜底并带上真实像素")

    def test_fallback_url_serves_jpeg(self):
        urls = self._fallback_urls(self._detail())
        self.assertEqual(len(urls), 1)
        response = self.client.get(urls[0])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/jpeg")
        body = b"".join(response.streaming_content)
        self.assertTrue(body.startswith(b"\xff\xd8"), "不是 JPEG")
        self.assertIn("max-age=604800", response["Cache-Control"])
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(list(response.cookies.keys()), [])

    def test_signed_url_rebuilds_deleted_cache(self):
        from .images import _cache_file

        url = self._signed_urls(self._detail())[0]
        token = url.split("/legacy/img/", 1)[1].split(".jpg", 1)[0]
        target = _cache_file(token)
        self.assertTrue(target.is_file(), "先渲染一次，应有缓存文件")
        target.unlink()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/jpeg")
        self.assertTrue(b"".join(response.streaming_content).startswith(b"\xff\xd8"))
        self.assertTrue(target.is_file(), "签名 URL 应重新生成缓存")

    def test_tampered_signed_url_is_404(self):
        from .images import _cache_file

        url = self._signed_urls(self._detail())[0]
        token = url.split("/legacy/img/", 1)[1].split(".jpg", 1)[0]
        _cache_file(token).unlink()
        bad = re.sub(r"sig=[^&]+", "sig=AAAAAAAA", url)
        response = self.client.get(bad)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_regeneration_rejects_path_traversal(self):
        from .images import regenerate_variant

        self.assertIsNone(regenerate_variant("a" * 40, "../manage.py"))
        self.assertIsNone(regenerate_variant("a" * 40, "news/../manage.py"))

    def test_malformed_signed_url_is_404_not_500(self):
        url = "/legacy/img/" + "a" * 40 + ".jpg?src=!!!&w=0&h=0&sig=AAAA"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_fallback_head_has_no_body(self):
        url = self._fallback_urls(self._detail())[0]
        response = self.client.head(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"")
        self.assertGreater(int(response["Content-Length"]), 0, "HEAD 也要给出长度")
        self.assertEqual(response["Content-Type"], "image/jpeg")

    def test_missing_fallback_token_is_not_cacheable(self):
        missing = "/legacy/img/" + "0" * 40 + ".jpg"
        response = self.client.get(missing)
        self.assertEqual(response.status_code, 404)
        # 内容哈希命中即命中：不存在的 token 不必让反代记住。
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response["X-Robots-Tag"], "noindex")

    def test_fallback_token_is_not_a_file_browser(self):
        missing = "/legacy/img/" + "0" * 40 + ".jpg"
        self.assertEqual(self.client.get(missing).status_code, 404)
        # 目录穿越 / 乱写的 token 落进 legacy 自己的 404 页，读不到别的文件。
        for bad in ("/legacy/img/..%2f..%2fmanage.py", "/legacy/img/nope.jpg"):
            response = self.client.get(bad)
            self.assertEqual(response.status_code, 404, bad)
            self.assertIn("这个页面不存在", response.content.decode())

    def test_no_user_agent_branching(self):
        # <picture> 让浏览器自己选图，服务端不对 UA 分流：两种 UA 拿到一模一样
        # 的字节，缓存与 Vary 都不用特殊处理。
        modern = self.client.get("/legacy/news/%d/" % self.approved.pk).content
        old = self.client.get(
            "/legacy/news/%d/" % self.approved.pk, HTTP_USER_AGENT=IE8_UA,
        ).content
        self.assertEqual(modern, old)

    def test_svg_still_gets_text_note(self):
        svg = self.media / "news_covers" / "thumbs" / "logo.svg"
        svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>',
            encoding="utf-8",
        )
        self.approved.cover_image.name = "news_covers/thumbs/logo.svg"
        self.approved.save(update_fields=["cover_image"])
        body = self._detail()
        self.assertNotIn("<picture>", body)
        self.assertIn("SVG 格式", body)

    def test_query_token_changes_when_source_changes(self):
        first = self._fallback_urls(self._detail())[0]
        Image.new("RGB", (900, 600), (200, 10, 10)).save(
            self.media / "news_covers" / "thumbs" / "sample.webp", "WEBP",
        )
        second = self._fallback_urls(self._detail())[0]
        self.assertNotEqual(first, second, "源图换了，兜底图 URL 也要换")

    def test_stale_signed_url_cannot_cache_replaced_source_under_old_token(self):
        from .images import _cache_file, _token_for, variant_url

        rel = "news_covers/thumbs/stale-token.bin"
        source = self.media / rel
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"old")
        old_mtime_ns = 1_700_000_000_100_000_000
        os.utime(source, ns=(old_mtime_ns, old_mtime_ns))
        old_stat = source.stat()
        old_token = _token_for(rel, old_stat)
        old_url = variant_url(old_token, rel)

        source.write_bytes(b"new")
        new_mtime_ns = old_mtime_ns + 50_000_000
        os.utime(source, ns=(new_mtime_ns, new_mtime_ns))
        new_stat = source.stat()
        self.assertEqual(old_stat.st_size, new_stat.st_size)
        self.assertEqual(int(old_stat.st_mtime), int(new_stat.st_mtime))
        self.assertNotEqual(old_token, _token_for(rel, new_stat))

        target = _cache_file(old_token)

        def fake_convert(_source, target_path, size=None, fit_width=0):
            Path(target_path).write_bytes(b"converted image")
            return True

        with mock.patch("legacy.images._convert", side_effect=fake_convert) as convert:
            response = self.client.get(old_url)
        self.assertEqual(response.status_code, 404)
        convert.assert_not_called()
        self.assertFalse(target.exists())

    def test_oversized_source_is_not_converted(self):
        # 字节数小不代表不吃内存：12000x12000 的 WebP 只有几百 KB，
        # 解码却要 ~2.3GB。转码发生在请求线程、生产单 worker，
        # 所以按像素先拦（阈值与 news.thumbnails.MAX_COVER_PIXELS 对齐）。
        with mock.patch("legacy.images.MAX_PIXELS", 1000):
            body = self._detail()
        self.assertNotIn("/legacy/img/", body)
        self.assertIn("WEBP 格式", body)

    def test_vanished_fallback_file_is_404(self):
        # fallback_file() 判完 is_file() 到这里之间，图可能被 _prune() 清掉。
        gone = self.tmp / "legacy-cache" / "gone.jpg"
        with mock.patch("legacy.views.fallback_file", return_value=gone):
            response = self.client.get("/legacy/img/" + "a" * 40 + ".jpg")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_prose_webp_also_gets_fallback(self):
        self.approved.content = '<p>图：</p><img src="/media/news_covers/thumbs/sample.webp" alt="正文图">'
        self.approved.save(update_fields=["content"])
        body = self._detail()
        self.assertIn("<picture>", body)
        self.assertIn('alt="正文图"', body)
        self.assertNotIn("旧版浏览器无法直接显示", body)


class CoverCropTest(LegacyTestCase):
    """封面在服务端按框的像素尺寸裁好（cover：盖满后居中裁掉多余）。

    旧浏览器没有 object-fit / background-size，IE6 连 max-width 都不认，
    浏览器端做不出「定框 + 居中裁切」。所以裁切前移到服务端：页面里只把宽高
    定死，现代浏览器和 IE6 拿到的是同一张图、同一个构图。
    """

    def setUp(self):
        super().setUp()
        self.tmp = Path(settings.BASE_DIR) / ".tmp-legacy-crop"
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.media = self.tmp / "media"
        covers = self.media / "news_covers" / "covers"
        covers.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.overridden = override_settings(MEDIA_ROOT=self.media, DATA_DIR=self.tmp)
        self.overridden.enable()
        self.addCleanup(self.overridden.disable)
        # 3:2 的源图：裁成 440×280 / 960×480 都要切掉左右或上下。
        Image.new("RGB", (1200, 800), (10, 80, 160)).save(covers / "wide.jpg", "JPEG")
        self.approved.cover_image.name = "news_covers/covers/wide.jpg"
        self.approved.featured = True
        self.approved.save(update_fields=["cover_image", "featured"])
        # 头条会从列表里被剔除，缩略图那条要另找一条新闻。
        self.other = News.objects.create(
            title="列表里的另一条新闻",
            summary="列表摘要",
            content="<p>正文</p>",
            author=self.author,
            is_published=True,
            published_at=timezone.now() - timedelta(minutes=30),
        )
        open_review(news=self.other, actor=self.author, force_publish=True)
        self.other.cover_image.name = "news_covers/covers/wide.jpg"
        self.other.save(update_fields=["cover_image"])

    def _body(self, path="/legacy/news/"):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    @staticmethod
    def _src_in(body, class_name):
        block = re.search(
            r'<div class="%s">(.*?)</div>' % re.escape(class_name), body, flags=re.S,
        )
        if not block:
            return ""
        src = re.search(r'<img src="([^"]+)"', block.group(1))
        return src.group(1) if src else ""

    def _size(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        body = b"".join(response.streaming_content)
        self.assertTrue(body.startswith(b"\xff\xd8"), "不是 JPEG")
        return Image.open(io.BytesIO(body)).size

    def test_list_thumb_is_cropped_to_the_box(self):
        # 框是 220×140，按 2 倍像素生成 → 440×280，页面按框宽铺满正好 218×139。
        url = self._src_in(self._body(), "thumb")
        self.assertTrue(url.startswith("/legacy/img/"), url)
        self.assertEqual(self._size(url), (440, 280))

    def test_feature_cover_is_cropped_to_the_box(self):
        url = self._src_in(self._body(), "feature-media")
        self.assertTrue(url.startswith("/legacy/img/"), url)
        self.assertEqual(self._size(url), (960, 480))

    def test_cropped_images_carry_their_pixel_size(self):
        # IE6 只认 <img> 上的 width/height：缺了它，图片首帧会按错的比例拉高，
        # 要等一次重排（改窗口大小 / 重新进页面）才回正。
        body = self._body()
        self.assertIn('width="440" height="280"', body)
        self.assertIn('width="960" height="480"', body)

    def test_sizes_get_separate_cache_files(self):
        body = self._body()
        thumb = self._src_in(body, "thumb")
        feature = self._src_in(body, "feature-media")
        self.assertNotEqual(thumb, feature, "两种尺寸必须各占一份缓存，否则互相覆盖")
        self.assertNotIn("<picture>", body, "能裁的图不再需要 <picture> 分层")

    def test_crops_are_baseline_jpegs(self):
        """裁切图必须存基线 JPEG：IE6 解渐进式时先按第一遍扫描的不完整尺寸排版，
        解码完又不重排，配 CSS 百分比宽度就是「首帧被拉长、拖一下窗口才回正」。"""
        url = self._src_in(self._body(), "thumb")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        body = b"".join(response.streaming_content)
        with Image.open(io.BytesIO(body)) as img:
            self.assertFalse(img.info.get("progressive"),
                             "裁切图不能是渐进式 JPEG，IE6 会在首帧按错尺寸摆")

    def test_svg_cover_falls_back_to_text_note(self):
        svg = self.media / "news_covers" / "covers" / "logo.svg"
        svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>',
            encoding="utf-8",
        )
        for news in (self.approved, self.other):
            news.cover_image.name = "news_covers/covers/logo.svg"
            news.save(update_fields=["cover_image"])
        body = self._body()
        self.assertEqual(self._src_in(body, "thumb"), "")
        self.assertIn("SVG 格式", body)


class SiteEnvironmentTest(TestCase):
    """同一镜像跑生产与 test：横幅/页脚是两边唯一的可见差别。

    这两处误判的代价很不对称——生产页脚若挂出横幅，读者会以为看到的是假站；
    test 页脚若没有「测试环境」，投稿人会把测试数据当成真的录进来。
    """

    def _body(self, path="/legacy/", secure=True):
        response = self.client.get(path, secure=secure)
        self.assertEqual(response.status_code, 200)
        return response.content.decode("utf-8")

    def test_production_has_env_entry_but_no_banner(self):
        body = self._body()
        self.assertNotIn('class="test-banner"', body)
        self.assertIn('class="footer-test-env"', body)
        self.assertIn(TEST_ENV_URL + "legacy/", body)

    def test_http_page_uses_http_test_legacy_entry(self):
        # 明文页走 52604 的 legacy，HTTPS 页走 52603 的 legacy，避免 IE6 从 HTTP
        # 页面点测试环境时跳回 TLS。
        body = self._body(secure=False)
        self.assertIn(settings.LEGACY_HTTP_TEST_URL, body)
        self.assertNotIn(TEST_ENV_URL + "legacy/", body)

    @override_settings(SITE_ENV="test")
    def test_test_not_found_http_page_returns_to_http_production(self):
        # 测试环境的 404 页横幅也有「返回生产」；没把 request 传给模板时它
        # 会固定给 HTTPS，IE6 从明文页点进去又掉回 TLS 死路。
        response = self.client.get("/legacy/nope/", secure=False)
        self.assertEqual(response.status_code, 404)
        body = response.content.decode("utf-8")
        self.assertIn(settings.LEGACY_HTTP_PRODUCTION_URL, body)
        self.assertNotIn(PRODUCTION_URL, body)

    def test_ie5_shim_restores_feature_and_badges(self):
        # IE5.01 继承 legacy.css 的 * html 规则且不认 inline-block：hero 与头条
        # 的徽标、更新日志的当前版本芯片靠这段条件注释里的规则兜住；头条卡片
        # 不要再覆盖 .feature-body/.feature-meta，让 IE5 沿用 IE6 的 240px 定高与
        # 绝对定位作者行（bottom:20px），否则作者行会贴在摘要下面、卡片下半空
        # 出一截（IE5.01 实测）。
        response = self.client.get("/legacy/")
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")
        for rule in (
            "* html .wrap, * html .topbar-inner, * html .hero-inner, * html .footer-inner",
            "* html .hero-badge { float: left; }",
            "* html .changelog-current { float: right; }",
            "* html .changelog-release h3 { width: 100%; }",
        ):
            self.assertIn(rule, body)
        self.assertNotIn("* html .feature-body", body)
        self.assertNotIn("* html .feature-inner", body)
        self.assertNotIn("* html .feature-meta", body)
        # 头条徽标不能浮：clear:left 会清掉前面左浮动的头图，把标题顶到图下。
        self.assertNotIn("* html .feature-body .badge", body)
        self.assertNotIn("* html .feature-body h2", body)

    def test_about_uses_conditional_table_markup_for_old_ie(self):
        bodies = []
        for ua in (None, IE5_UA, IE6_UA):
            headers = {} if ua is None else {"user-agent": ua}
            response = self.client.get("/legacy/about/", headers=headers)
            self.assertEqual(response.status_code, 200)
            body = response.content.decode("utf-8")
            bodies.append(body)
            self.assertIn("<!--[if lt IE 7]><table width=\"100%\"", body)
            self.assertIn('width="22%"', body)
            self.assertIn("<!--[if lt IE 7]></td></tr></table><![endif]-->", body)
        self.assertEqual(bodies[0], bodies[1])
        self.assertEqual(bodies[0], bodies[2])

    @override_settings(SITE_ENV="test")
    def test_test_http_page_uses_http_production_entry(self):
        body = self._body(secure=False)
        self.assertIn(settings.LEGACY_HTTP_PRODUCTION_URL, body)
        self.assertNotIn(PRODUCTION_URL, body)

    @override_settings(SITE_ENV="test")
    def test_test_env_shows_banner_and_hides_entry(self):
        body = self._body()
        self.assertIn('class="test-banner"', body)
        self.assertIn(
            '测试环境 <span class="branddot">·</span> 数据与生产隔离 '
            '<span class="branddot">·</span> 请勿录入真实数据',
            body,
        )
        self.assertIn("返回生产", body)
        self.assertIn(PRODUCTION_URL, body)
        self.assertNotIn('class="footer-test-env"', body)

    @override_settings(SITE_ENV="TEST")
    def test_env_name_is_case_insensitive(self):
        # compose 里手抄成 SITE_ENV=TEST 不该让横幅消失。
        self.assertIn('class="test-banner"', self._body())

    @override_settings(SITE_ENV="test")
    def test_404_also_carries_banner(self):
        # 测试环境里最容易撞见的就是 404：地址还是生产的、路径已改过。
        response = self.client.get("/legacy/definitely-not-here/")
        self.assertEqual(response.status_code, 404)
        self.assertIn('class="test-banner"', response.content.decode("utf-8"))

    @staticmethod
    def _build_info(**kwargs):
        info = {
            "version": "1.5.0",
            "base_version": "1.5.0",
            "channel": "release",
            "tag": "v1.5.0",
            "commit": "e9c18c985ad7e0b47180fbbd4588c793c1712428",
            "commit_short": "e9c18c9",
            "commits_since_tag": 0,
            "built_at": "2026-12-05T08:00:00Z",
            "built_by": "ci",
            "source": "build_info.json",
        }
        info.update(kwargs)
        return info

    def test_footer_shows_short_version_for_release(self):
        with mock.patch("legacy.views.build_info", return_value=self._build_info()):
            body = self._body()
        self.assertIn(">v1.5.0</span>", body)
        self.assertIn('class="footer-changelog"', body)

    def test_footer_shows_commits_since_tag_for_dev(self):
        # 与主站 formatVersion() 同形：dev 版写 v1.5.0+3，完整串只进 title。
        dev = self._build_info(
            version="1.5.0-dev.3.g3e698c6", channel="dev", commits_since_tag=3,
        )
        with mock.patch("legacy.views.build_info", return_value=dev):
            body = self._body()
        self.assertIn(">v1.5.0+3</span>", body)
        self.assertIn("v1.5.0 之后第 3 个提交", body)

    def test_changelog_page_renders_current_release(self):
        entry = {
            "version": "1.5.0",
            "released": "2026-12-01",
            "summary": "本次更新说明摘要",
            "sections": [{"title": "新增", "items": ["第一条变更"]}],
        }
        with mock.patch("legacy.views.changelog_history", return_value=[entry]):
            body = self._body("/legacy/changelog/")
        self.assertIn("本次更新说明摘要", body)
        self.assertIn("第一条变更", body)
        self.assertIn("发布于 2026-12-01", body)

    def test_changelog_page_renders_recent_releases(self):
        newer = {
            "version": "1.5.0",
            "released": "2026-12-01",
            "summary": "本次更新说明摘要",
            "sections": [{"title": "新增", "items": ["第一条变更"]}],
        }
        older = {
            "version": "1.4.0",
            "released": "2026-11-20",
            "summary": None,
            "sections": [{"title": "修复", "items": ["更早的一条"]}],
        }
        with mock.patch("legacy.views.changelog_history", return_value=[newer, older]) as history:
            body = self._body("/legacy/changelog/")
        history.assert_called_once_with()
        self.assertIn("v1.5.0", body)
        self.assertIn("v1.4.0", body)
        self.assertLess(body.index("v1.5.0"), body.index("v1.4.0"))
        self.assertIn("最近 2 次发版", body)
        self.assertEqual(body.count('class="changelog-current"'), 1)

    def test_changelog_page_shows_five_releases_max(self):
        entries = [
            {
                "version": "1.%d.0" % n,
                "released": "2026-12-01",
                "summary": None,
                "sections": [{"title": "新增", "items": ["第 %d 版" % n]}],
            }
            for n in range(9, 1, -1)
        ]
        with mock.patch("common.changelog.changelog_entries", return_value=entries):
            body = self._body("/legacy/changelog/")
        self.assertIn("最近 5 次发版", body)
        self.assertIn("v1.9.0", body)
        self.assertIn("v1.5.0", body)
        self.assertNotIn("v1.4.0", body)

    def test_changelog_page_single_release_has_no_count(self):
        entry = {"version": "1.5.0", "released": "2026-12-01", "summary": None, "sections": []}
        with mock.patch("legacy.views.changelog_history", return_value=[entry]):
            body = self._body("/legacy/changelog/")
        self.assertIn("v1.5.0", body)
        self.assertNotIn("最近 1 次发版", body)

    def test_changelog_page_without_entry_is_not_an_error(self):
        with mock.patch("legacy.views.changelog_history", return_value=[]):
            body = self._body("/legacy/changelog/")
        self.assertIn("没有写发行说明", body)

    def test_changelog_page_is_get_only(self):
        self.assertEqual(self.client.post("/legacy/changelog/").status_code, 405)

    def test_entry_urls_match_frontend_constants(self):
        # 两处地址各写一份（服务端模板拿不到前端常量），改一边忘了另一边会当场失败。
        source_path = Path(settings.BASE_DIR) / "frontend" / "src" / "constants.ts"
        if not source_path.is_file():
            self.skipTest("镜像里没有前端源码，只有 dist")
        source = source_path.read_text(encoding="utf-8")
        self.assertIn('PRODUCTION_URL = "%s"' % PRODUCTION_URL, source)
        self.assertIn('TEST_ENV_URL = "%s"' % TEST_ENV_URL, source)


class OldBrowserLandingTest(TestCase):
    """80 上的老浏览器落地页：IE6 只能吃 HTML 4.01 + 内联样式。

    443 只收 TLS 1.2（XP 最高 TLS 1.0），IE6 拿不到任何 HTTPS 响应，所以旧浏览器提示
    只能放在明文 80 的落地页里。这页不经过 Django 渲染，靠测试守住：文件随镜像发布、
    能独立显示（零外部请求）、链接不把人带回 https。
    """

    PAGE = Path(__file__).resolve().parent.parent / "static" / "legacy" / "old-browser.html"

    def setUp(self):
        # IE3 不认 UTF-8；落地页用 GBK(GB2312 兼容) 编码，让 IE3/4/5 都能读中文。
        self.html = self.PAGE.read_text(encoding="gbk")

    def test_page_ships_with_the_image(self):
        # nginx 用 alias 直接指 collectstatic 产物；文件没了，80 的 302 就是 404，
        # IE6 看到的是 nginx 默认错误页而不是这条说明。
        self.assertTrue(self.PAGE.is_file(), "老浏览器落地页不见了")

    def test_page_is_html4_and_self_contained(self):
        self.assertIn("<!DOCTYPE HTML PUBLIC", self.html)
        self.assertIn("charset=gb2312", self.html)
        # IE3 忽略 <table align="center">；居中靠外层 100% 表格的 <td align="center">，
        # 内层保持 620px 定宽。不用 <center>：IE8/IE9 会把入口文字也一起居中。
        self.assertIn('align="center"', self.html)
        self.assertIn('align="left"', self.html)
        self.assertIn('width="620"', self.html)
        # IE3 对 <style> 块解析不完整（无单位 line-height 会把多行压在一起）。
        self.assertNotIn("<style", self.html.lower())
        # HTML 4.01 不允许 <p> 里放块级 <table>；去掉外层 <p> 避免 IE3 解析异常。
        self.assertNotIn("<p><table", self.html.lower())
        # IE6 跳过模块脚本，三个普通入口仍在脚本之前。
        script = '<script type="module" src="/static/legacy/https-entry.js">'
        self.assertEqual(self.html.lower().count("<script"), 1)
        self.assertLess(self.html.index('href="/legacy/"'), self.html.index(script))
        self.assertNotIn('rel="stylesheet"', self.html)
        self.assertNotIn("@import", self.html)

    def test_centering_is_ie3_safe(self):
        # IE3 支持 td 的 align 属性，但不认 <table align="center">。
        # 外层 100% 表格 + td align=center 负责居中，620px 内层表格禁止再用 align=center。
        self.assertRegex(
            self.html,
            r'<table width="100%"[^>]*>\s*<tr><td align="center">\s*'
            r'<table width="620"[^>]*>\s*<tr><td align="left"',
        )
        self.assertNotRegex(
            self.html,
            r'<table width="620"[^>]*\balign="center"',
            'IE3 会忽略 <table align="center">，居中必须由外层单元格承担',
        )

    def test_manual_links_cover_https_and_plain_http(self):
        self.assertIn(
            '<p><a id="full-site" href="https://8.153.145.175/">进入完整版(HTTPS, 适合现代浏览器)</a> | '
            '<a href="/legacy/">只读精简版 (HTTP, 老浏览器入口)</a> | '
            '<a href="/legacy-retro/?charset=gbk">Retro (GBK, 上古浏览器入口)</a></p>',
            self.html,
        )

    def test_page_names_the_cause_and_the_way_out(self):
        # 文案是这页唯一的说明渠道：说清「不是站点坏了」并给出精简版入口。
        self.assertIn("精简版", self.html)
        self.assertIn("TLS 1.2", self.html)


class LegacyCssCompatTest(TestCase):
    """IE6 的 * html 补丁是手写 CSS，没有浏览器能替我们验收，只能把边界钉在测试里。

    IE6 缺 max/min-width/height、overflow-x/y、position:fixed；对 .a.b 只按 .b 匹配；
    媒体查询与 CSS3 选择器一概不认。这一节只留给「不补就读不下去」的几处：一旦有人顺手
    加进 rgba/border-radius，IE6 会把整条规则连同后面的声明一起丢掉，而真机上没人会发现。
    所以白名单写在这里，改之前先改 README 的核对表。
    """

    CSS_PATH = Path(__file__).resolve().parent.parent / "static" / "legacy" / "legacy.css"
    MARKER = "/* ==================== IE6 象征性兼容"
    #: 只允许 CSS 2.1 + 官方表里 IE6 = Yes 的声明。
    ALLOWED_PROPS = {
        "height", "width", "display", "float", "position", "padding",
        "padding-top", "margin", "margin-left", "line-height", "font-family",
        "word-wrap",
    }

    def setUp(self):
        self.css = self.CSS_PATH.read_text(encoding="utf-8")
        self.assertIn(self.MARKER, self.css, "IE6 补丁整节不见了？")
        # 从 /* 开始切：少了开头，注释剥不掉，注释里的属性名会被当成声明。
        self.block = self.css[self.css.index(self.MARKER):]
        # 注释里也写着属性名（「max/min-width」之类），先剥掉再按声明解析。
        self.code = re.sub(r"/\*.*?\*/", "", self.block, flags=re.S)

    def test_block_is_ie6_only(self):
        # * html 是唯一「IE6 认、IE7 起忽略」的写法；换成别的就不是 IE6 专属了。
        for selector in re.findall(r"([^{}]+)\{", self.code):
            selector = selector.strip()
            if not selector:
                continue
            self.assertTrue(
                selector == "body" or selector.startswith("* html "),
                "IE6 补丁里的选择器必须以 '* html ' 开头（或是对全站生效的 body）：%r" % selector,
            )

    def test_block_uses_only_ie6_safe_properties(self):
        props = set(re.findall(r"([a-z-]+)\s*:", self.code))
        self.assertTrue(props, "IE6 补丁是空的：等于没补")
        self.assertLessEqual(props, self.ALLOWED_PROPS)

    def test_no_css3_in_ie6_block(self):
        # 先去掉空白再比对，这样「display: grid」「display:grid」两种写法都拦得住；
        # 不能直接查 "grid"/"flex" —— 清浮动的选择器名里就有 .home-grid。
        flat = re.sub(r"\s+", "", self.code)
        for token in ("rgba(", "border-radius", "box-shadow", "text-shadow", "transform",
                      "display:flex", "display:grid", "grid-template", "flex:", "rem",
                      "calc(", ":last-child", "opacity"):
            self.assertNotIn(token, flat, "IE6 不认 %s，别写进这一节" % token)

    def test_long_words_wrap_for_every_browser(self):
        # word-wrap 从 IE5.5 起就支持，所以这条不需要 hack：现代浏览器也只是「需要时才断」。
        rules = re.findall(r"([^{}]+)\{([^{}]*)\}", re.sub(r"/\*.*?\*/", "", self.css, flags=re.S))
        wrapping = [sel.strip() for sel, decl in rules if "word-wrap" in decl]
        self.assertTrue(any("body" in sel for sel in wrapping), "全站缺少 word-wrap: break-word")

    def test_float_containers_get_haslayout(self):
        """IE6 的 hasLayout 只认 height/width/float/zoom，overflow 是 IE7 才进触发清单。

        所以任何「靠 overflow 清浮动、自己又没定高定宽」的容器，在 IE6 里都关不住 float：
        子浮动逃出父框后会在行内横向累积，新闻列表因此一条比一条右移成阶梯状、键值行塌成
        0 高把后面的链接顶进行里。这类容器必须在 IE6 补丁里补 height: 1%（IE6 的 hasLayout
        开关，父高 auto 时解析成 auto，不会压扁内容）。
        """
        base = self.css[: self.css.index(self.MARKER)]
        base = re.sub(r"/\*.*?\*/", "", base, flags=re.S)
        # 媒体查询里的规则 IE6 一条都不生效，清掉再比对（否则会误报窄屏样式）。
        base = re.sub(r"@media[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}", "", base)
        needs = set()
        for selector, decl in re.findall(r"([^{}]+)\{([^{}]*)\}", base):
            if "overflow" not in decl:
                continue
            if re.search(r"(?:^|[;\s])(?:height|width)\s*:", decl):
                continue  # 自己定高定宽 → 本来就有 hasLayout
            for one in selector.split(","):
                one = " ".join(one.split())
                if one and not one.startswith("@"):
                    needs.add(one)
        patched = set()
        for selector, decl in re.findall(r"([^{}]+)\{([^{}]*)\}", self.code):
            if "height" not in decl:
                continue
            for one in selector.split(","):
                one = " ".join(one.split())
                if one.startswith("* html "):
                    patched.add(one[len("* html "):])
        self.assertEqual(
            sorted(needs - patched), [],
            "这些容器在 IE6 里没有 hasLayout（overflow 不触发），浮动会逃出父框",
        )

    def test_content_images_have_no_ie6_sizing(self):
        """正文图/头图在 IE6 里一条 CSS 尺寸都不给。

        旧规则是 width: 100%; height: auto —— IE6 会自己算高度，算错的方向是纵向
        拉长（用户真机回归）。服务端已把图缩到栏宽以内、把真实像素写进属性，
        浏览器按属性比例画就是对的。现代与 IE7/8 的缩放挂在基础层的 html>body
        子选择器上；IE6 不认子选择器，整条丢弃，所以这里守的是「IE6 没有尺寸规则」。
        """
        self.assertNotIn("* html .article-hero img", self.code,
                         "头图在 IE6 里只靠属性，不该有 CSS 规则")
        match = re.search(r"\* html \.prose img \{([^}]*)\}", self.code)
        self.assertIsNotNone(match, "正文图需要一条 display: block 的 IE6 规则")
        decl = match.group(1)
        self.assertIn("display: block", decl)
        for prop in ("width", "height", "max-width", "max-height"):
            self.assertNotIn(prop + ":", decl,
                             "IE6 不能给正文图 %s（旧浏览器会算错比例）" % prop)
        base = re.sub(r"/\*.*?\*/", "", self.css, flags=re.S)
        self.assertIn(
            "html>body .article-hero img { display: block; max-width: 100%; height: auto;",
            base)
        self.assertIn(
            "html>body .prose img { display: block; max-width: 100%; height: auto;",
            base)
        # 基础层不能再有无前缀的 .prose img / .article-hero img：IE6 拿不到 html>body
        # 前缀，但会认无前缀选择器，一旦漏出去就又开始算高度、纵向拉长。
        flat = re.sub(r"@media[^{]*\{(?:[^{}]*\{[^{}]*\}[^{}]*)*\}", "", base)
        flat = re.sub(r"\* html \.prose img \{[^}]*\}", "", flat)
        selectors = [sel.strip() for sel, _ in re.findall(r"([^{}]+)\{([^{}]*)\}", flat)]
        self.assertNotIn(".prose img", selectors, "正文图缩放漏成了 IE6 也认的选择器")
        self.assertNotIn(".article-hero img", selectors)

    def test_ie7_8_scale_rules_live_in_base_layer(self):
        """IE7/8 落在两条通道之间：@media 从 IE9 起才认，* html 只有 IE6 认。

        它们认 CSS 2.1 子选择器，所以缩放规则挂在基础层的 html>body 上；IE6 不认
        子选择器，整条丢弃，仍按 <img> 属性排版。这条测试同时守住「规则不在媒体
        查询里」和「IE6 补丁区里没有子选择器」。
        """
        base = re.sub(r"/\*.*?\*/", "", self.css, flags=re.S)
        outside_media = re.sub(
            r"@media[^{]*\{(?:[^{}]*\{[^{}]*\}[^{}]*)*\}", "", base)
        for selector in ("html>body .article-hero img", "html>body .prose img",
                         "html>body .exhibit-media img", "html>body .media-box img"):
            self.assertIn(selector, outside_media,
                          "IE7/8 认不了媒体查询，缩放规则要留在基础层：%s" % selector)
        exhibit = re.search(r"html>body \.exhibit-media img \{[^}]*\}", base)
        self.assertIsNotNone(exhibit)
        self.assertIn("max-width: 100%", exhibit.group(0))
        self.assertIn("max-height: 180px", exhibit.group(0))
        self.assertNotIn("html>body", self.code,
                         "IE6 补丁区里不能写子选择器：IE6 会丢掉整条规则")

    def test_ie8_width_auto_and_modern_strut(self):
        """IE8 的 height 属性怪癖走 \0screen；居中标尺必须放在基础层，现代也要。"""
        self.assertIn("@media \\0screen {", self.css)
        self.assertIn("html>body .prose img,", self.css)
        self.assertIn("html>body .media-box img { width: auto; }", self.css)
        outside = re.sub(r"@media[^{]*\{(?:[^{}]*\{[^{}]*\}[^{}]*)*\}", "", self.css)
        self.assertIn("html>body .exhibit-media:before", outside,
                      "居中标尺不能只写在 IE8 媒体块里，现代浏览器同样需要")
        self.assertIn("height: 180px; vertical-align: middle;", self.css)

    def test_narrow_exhibit_override_matches_base_specificity(self):
        """窄屏覆盖必须带同样的 html>body 前缀，否则压不过基础规则。

        基础规则是 html>body .exhibit-media img（0,1,2），窄屏里若只写
        .exhibit-media img（0,1,1），width:100% / max-height:none 会被基础规则盖掉，
        手机上的展品封面就退回 180px 定高的小图。
        """
        self.assertIn(
            "html>body .exhibit-media img { width: 100%; height: auto; max-height: none; }",
            self.css)

    def test_cover_boxes_are_fixed_size(self):
        # 封面框的像素尺寸是服务端裁切的依据（queries.THUMB_CROP / FEATURE_CROP
        # 按它乘 2 生成），改这里必须同步改 queries，否则图会被拉伸。
        base = re.sub(r"/\*.*?\*/", "", self.css, flags=re.S)
        self.assertRegex(
            base, r"\.news-item \.thumb \{[^}]*width: 220px; height: 140px;",
            "列表缩略图框必须定死 220×140（queries.THUMB_CROP 按它生成）")
        self.assertIn(".news-item .thumb img { display: block; width: 100%; height: auto;", base)
        self.assertIn(".feature-media { float: left; width: 480px; height: 240px;", base)
        self.assertIn(".feature-body { margin-left: 480px;", base)

    def test_feature_body_does_not_float(self):
        # 两条 50% 浮动在 IE6 上取整后溢出，右栏会掉到图片下面、作者行错位。
        # 现在正文是普通块 + 固定左外边距，两种内核结果一致。
        base = re.sub(r"/\*.*?\*/", "", self.css, flags=re.S)
        body = re.search(r"\.feature-body\s*\{([^}]*)\}", base).group(1)
        self.assertNotIn("float", body)
        self.assertIn("margin-left: 480px", body)

    def test_cover_images_are_pinned_to_the_box_on_ie6(self):
        """IE6 拿不到容器高时先把图片按行高摆，解码完又不重排：首次进入是扁的。

        裁切比例已经是框的 2 倍，宽高都写死既不变形，也不用等图片解码。
        """
        self.assertIn("* html .news-item .thumb img { width: 220px; height: 140px; }", self.code)
        self.assertIn("* html .feature-media img { width: 480px; height: 240px; }", self.code)

    def test_placeholders_do_not_hardcode_offsets(self):
        """占位文字的位置只由父框决定，不写死「上内边距 = 半个框高」。

        以前是三处硬编码：.ph-img 56px、.news-item .thumb .ph-img 84px、
        .exhibit-media .ph-img 78px，框一改尺寸就偏。现在统一成一条：
        top:50% 取框高、margin-top:-0.8em 回退半个行盒，换尺寸不用重算。
        """
        base = re.sub(r"/\*.*?\*/", "", self.css, flags=re.S)
        # 媒体查询里另有「回到普通流 + 上下留白」和「只给现代浏览器缩放」的写法，
        # 这里把整块 @media 摘掉，只看旧浏览器真正会解析到的那部分。
        head = re.sub(r"@media[^{]*\{(?:[^{}]*\{[^{}]*\}[^{}]*)*\}", "", base)
        match = re.search(r"\.ph-img\s*\{([^}]*)\}", head)
        self.assertIsNotNone(match, "找不到 .ph-img")
        decl = match.group(1)
        self.assertIn("position: absolute", decl)
        self.assertIn("top: 50%", decl)
        self.assertIn("margin-top: -0.8em", decl)
        self.assertIn("height: 1.6em", decl)
        self.assertIn("width: 100%", decl)
        self.assertNotIn("right:", decl, "IE6 会把 left+right 拉伸收缩成内容宽，文字贴左")
        for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", head):
            if "ph-img" in selector:
                self.assertNotIn("padding-top", body,
                                 "%s 又写死了上内边距，框一改尺寸就会偏" % selector.strip())

    def test_active_tab_survives_hover(self):
        """IE6 把 :hover 的优先级算高了：选中项只写 .type-tab.active 时，
        鼠标划过会被 .type-tab:hover 的浅底盖住，蓝底变白。把 :hover 一并写进
        选中态规则（特异性 0,3,0）才压得住，IE8/现代浏览器的结果不变。
        """
        base = re.sub(r"/\*.*?\*/", "", self.css, flags=re.S)
        self.assertIn(".type-tab.active, .type-tab.active:hover { background: #0756a2;", base)
        self.assertNotIn(".type-tab.active { background: #0756a2;", base,
                         "选中态要同时覆盖 :hover，否则 IE6 里会变白")

    def test_placeholders_avoid_glyphs_missing_on_xp(self):
        """▶（U+25B6）与 ▤（U+25A4）在 Windows XP 的宋体里缺字形，IE6 直接画成
        豆腐块。占位区一律写类型文字，跨系统都不会缺字。

        占位文字本身由父框定位（`.ph-img`，见上一条）；教程列表改用新闻行后，
        `.tcard-ph` 已经不存在，这里只守住「模板里不许再出现那两个符号」。
        """
        tpl_dir = Path(settings.BASE_DIR) / "legacy" / "templates" / "legacy"
        for path in sorted(tpl_dir.glob("*.html")):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("&#9636;", text, "%s 里的 ▤ 在 XP 宋体里没有字形" % path.name)
            self.assertNotIn("&#9654;", text, "%s 里的 ▶ 在 XP 宋体里没有字形" % path.name)

    def test_cards_are_not_floated_in_ie6(self):
        # IE6 会把浮动元素的水平 margin 翻倍；卡片现在直接不浮动、退成 520px 定宽块，
        # 双倍 margin 的问题随之消失。反过来 display:inline 会让 IE6 忽略 width，
        # 卡片框比图宽一截、图贴左（真机回归过），所以两个方向都要钉住。
        for selector in (".exhibit-card", ".media-box"):
            self.assertNotIn("* html " + selector + " { display: inline", self.code,
                             "IE6 里 %s 不能退回 display:inline" % selector)
        self.assertIn("* html .exhibit-card", self.code)
        self.assertIn("float: none; width: 520px", self.code)

    def test_card_covers_become_fixed_width_on_ie6(self):
        """卡片封面在 IE6 里退成定宽单列，图片一条 CSS 尺寸都不给。

        图由服务端按 CARD_MAX_WIDTH 预缩、真实像素写进属性；IE6 一旦拿到百分比宽度，
        高度就停在属性值上 = 纵向拉长（用户真机回归）。
        """
        for selector in (".exhibit-card", ".media-box"):
            self.assertIn("* html " + selector, self.code,
                          "IE6 里 %s 要退成定宽单列" % selector)
        for selector in (".exhibit-media img", ".media-box img"):
            self.assertNotIn("* html " + selector + " { width: 100%", self.code,
                             "IE6 里 %s 不能再按百分比改宽" % selector)
        # 正文图/头图同样不能有尺寸声明：见 test_content_images_have_no_ie6_sizing。
        self.assertNotIn("* html .article-hero img", self.code)

    def test_crumb_owns_the_gap_above_cards(self):
        """上留白归面包屑：.detail-layout 不再有上内边距，两栏才从同一条线开始。"""
        base = re.sub(r"/\*.*?\*/", "", self.css, flags=re.S)
        match = re.search(r"\.detail-layout\s*\{([^}]*)\}", base)
        self.assertIsNotNone(match)
        self.assertIn("padding: 0 0 8px", match.group(1))
        match = re.search(r"\.detail-crumb\s*\{([^}]*)\}", base)
        self.assertIsNotNone(match)
        self.assertIn("margin: 28px 0 16px", match.group(1))

class IntrinsicSizeTest(TestCase):
    """正文图片必须带原始像素宽高。

    用户报（IE6 真机）：第一次打开某篇新闻时图片被纵向拉长，改窗口大小或重新
    进入就正常。IE6 的图片缩放是在排版里现算的——只有 CSS 宽度、没有
    width/height 属性时，首帧会按错的比例算高度，一次重排才回正。属性把宽高比
    提前交给引擎；现代浏览器由 max-width: 100%; height: auto 覆盖，观感不变。
    """

    def setUp(self):
        self.tmp = Path(settings.BASE_DIR) / ".tmp-legacy-size"
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.media = self.tmp / "media"
        (self.media / "news").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.overridden = override_settings(MEDIA_ROOT=self.media, DATA_DIR=self.tmp)
        self.overridden.enable()
        self.addCleanup(self.overridden.disable)
        Image.new("RGB", (240, 160), (200, 20, 20)).save(
            self.media / "news" / "small.jpg", "JPEG"
        )

    def _render(self, html):
        body, _external, _unsupported = sanitize_legacy_html(html, ["testserver"])
        return body

    def test_same_origin_image_gets_size_attributes(self):
        body = self._render('<p><img src="/media/news/small.jpg" alt="小图"></p>')
        self.assertIn('src="/media/news/small.jpg"', body)
        self.assertIn('width="240"', body)
        self.assertIn('height="160"', body)

    def test_author_size_attributes_are_kept(self):
        body = self._render(
            '<p><img src="/media/news/small.jpg" width="120" height="80"></p>'
        )
        self.assertIn('width="120"', body)
        self.assertIn('height="80"', body)
        self.assertNotIn('width="240"', body)

    def test_missing_file_becomes_placeholder(self):
        body = self._render('<p><img src="/media/news/none.jpg" alt="缺"></p>')
        self.assertNotIn("<img", body)
        self.assertNotIn("/media/news/none.jpg", body)
        self.assertIn("原图已丢失", body)

    def test_external_image_is_still_a_placeholder(self):
        body = self._render('<p><img src="https://cdn.example.com/a.png"></p>')
        self.assertNotIn("<img", body)

    def test_picture_fallback_carries_size(self):
        Image.new("RGB", (800, 600), (10, 80, 160)).save(
            self.media / "news" / "shot.webp", "WEBP"
        )
        body = self._render('<p><img src="/media/news/shot.webp" alt="图"></p>')
        self.assertIn("<picture>", body)
        # 兜底 JPEG 同样走服务端预缩：800 宽的图被压到栏宽 700，属性写的是缩放后的像素。
        self.assertIn('width="700"', body)
        self.assertIn('height="525"', body)

    def test_wide_image_is_scaled_to_the_column(self):
        """1600 宽的截图在正文里只留 700 宽，新旧浏览器看一眼都一样。"""
        Image.new("RGB", (1600, 520), (20, 120, 60)).save(
            self.media / "news" / "wide.jpg", "JPEG"
        )
        body = self._render('<p><img src="/media/news/wide.jpg" alt="宽图"></p>')
        self.assertIn('width="700"', body)
        self.assertIn('height="228"', body)
        self.assertRegex(body, r'src="/legacy/img/[0-9a-f]{40}\.jpg\?[^"]*"')
        # 现代浏览器宽屏仍能取到原图（srcset 指回原路径 + 原始宽）。
        self.assertIn('srcset="/media/news/wide.jpg 1600w"', body)


class _FastpathTempDirTestCase(TestCase):
    """性能改写的公共隔离基类：临时 MEDIA_ROOT / DATA_DIR + 前后清缓存，不碰仓库 media。"""

    def setUp(self):
        super().setUp()
        from . import images

        self.tmp = Path(settings.BASE_DIR) / (
            ".tmp-legacy-fastpath-%s-%s" % (self.__class__.__name__, self._testMethodName)
        )
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.media = self.tmp / "media"
        (self.media / "news").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.overridden = override_settings(MEDIA_ROOT=self.media, DATA_DIR=self.tmp)
        self.overridden.enable()
        self.addCleanup(self.overridden.disable)
        cache.clear()
        self.addCleanup(cache.clear)
        images._intrinsic_size_cached.cache_clear()
        self.addCleanup(images._intrinsic_size_cached.cache_clear)
        images._PRUNE_LAST_SWEEP.clear()
        self.addCleanup(images._PRUNE_LAST_SWEEP.clear)

    def _save_image(self, rel, size=(800, 600), fmt="JPEG"):
        from . import images

        path = self.media / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", size, (30, 90, 150)).save(path, fmt)
        images._intrinsic_size_cached.cache_clear()
        return path


class VariantConcurrencyTest(_FastpathTempDirTestCase):
    def test_distinct_misses_can_overlap_without_reencoding_same_token(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from . import images

        self._save_image("news/one.jpg")
        self._save_image("news/two.jpg")
        tokens = {"news/one.jpg": "01" + "a" * 38, "news/two.jpg": "02" + "b" * 38}
        active = Barrier(2)

        def convert(source, target, size, fit_width):
            active.wait(timeout=5)
            target.write_bytes(b"jpeg")
            return True

        requests = ["/media/news/one.jpg", "/media/news/one.jpg", "/media/news/two.jpg"]
        with (
            mock.patch.object(images, "_token_for", side_effect=lambda rel, *_: tokens[rel]),
            mock.patch.object(images, "_convert", side_effect=convert) as encoder,
            ThreadPoolExecutor(max_workers=3) as workers,
        ):
            first, repeat, second = workers.map(images.fallback_url, requests)
        self.assertIn(tokens["news/one.jpg"], first)
        self.assertEqual(first, repeat)
        self.assertIn(tokens["news/two.jpg"], second)
        self.assertEqual(encoder.call_count, 2)


class PruneSweepThrottleTest(_FastpathTempDirTestCase):
    """_prune 只对过渡期后的全目录扫描做间隔节流，不动 marker 与过渡期保护。"""

    def _make_expired(self, name="expired.jpg"):
        from . import images

        cache_dir = Path(settings.DATA_DIR) / "legacy-cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        path = cache_dir / name
        path.write_bytes(b"jpeg")
        stamp = time.time() - (images.CACHE_TTL_SECONDS + images.PRUNE_GRACE_SECONDS + 3600)
        os.utime(path, (stamp, stamp))
        return path

    def _mark_past_transition(self):
        from . import images

        cache_dir = Path(settings.DATA_DIR) / "legacy-cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / images.PRUNE_MARKER).write_text(
            str(int(time.time() - images.CACHE_TTL_SECONDS - 60)), encoding="utf-8",
        )

    def test_second_sweep_within_interval_is_skipped(self):
        from . import images

        self._mark_past_transition()
        first = self._make_expired("first.jpg")
        images._prune()
        self.assertFalse(first.exists(), "过渡期后的第一轮应当照常清理过期文件")

        second = self._make_expired("second.jpg")
        images._prune()
        self.assertTrue(second.exists(), "60 秒间隔内的重复扫描应被节流")

        with mock.patch.object(images, "PRUNE_SWEEP_INTERVAL_SECONDS", 0):
            images._prune()
        self.assertFalse(second.exists(), "超过节流间隔后必须恢复清理")

    def test_monotonic_clock_controls_throttle(self):
        from . import images

        self._mark_past_transition()
        with mock.patch("time.monotonic", return_value=1000.0):
            first = self._make_expired("a.jpg")
            images._prune()
            self.assertFalse(first.exists())
        with mock.patch("time.monotonic", return_value=1000.0 + images.PRUNE_SWEEP_INTERVAL_SECONDS - 1):
            second = self._make_expired("b.jpg")
            images._prune()
            self.assertTrue(second.exists())
        with mock.patch("time.monotonic", return_value=1000.0 + images.PRUNE_SWEEP_INTERVAL_SECONDS + 1):
            images._prune()
            self.assertFalse(second.exists())

    def test_marker_creation_and_transition_are_not_throttled(self):
        from . import images

        # 先让目录跑过一次全量扫描，使节流表里有记录。
        self._mark_past_transition()
        expired_old = self._make_expired("old.jpg")
        images._prune()
        self.assertFalse(expired_old.exists())

        # 换 DATA_DIR 后节流表对它是陌生的；先把表塞满模拟刚扫完别的目录。
        with override_settings(DATA_DIR=self.tmp / "second"):
            images._PRUNE_LAST_SWEEP[str(images.cache_dir())] = time.monotonic()
            # 没有 marker：仍然立即写 marker 保留过渡期，且不被节流跳过。
            images._prune()
            self.assertTrue((images.cache_dir() / images.PRUNE_MARKER).is_file())
            # 仍在过渡期内：即使节流表显示刚扫过，也不删任何文件。
            expired_during = self._make_expired("during.jpg")
            images._prune()
            self.assertTrue(expired_during.exists())

    def test_prune_throttle_is_per_cache_directory(self):
        from . import images

        self._mark_past_transition()
        images._prune()

        with override_settings(DATA_DIR=self.tmp / "other-data"):
            other_dir = images.cache_dir()
            other_dir.mkdir(parents=True, exist_ok=True)
            (other_dir / images.PRUNE_MARKER).write_text(
                str(int(time.time() - images.CACHE_TTL_SECONDS - 60)), encoding="utf-8",
            )
            other_file = other_dir / "other-expired.jpg"
            other_file.write_bytes(b"jpeg")
            stamp = time.time() - (images.CACHE_TTL_SECONDS + images.PRUNE_GRACE_SECONDS + 3600)
            os.utime(other_file, (stamp, stamp))
            images._prune()
            self.assertFalse(other_file.exists(), "另一个缓存目录不能被前一个目录的节流连坐")

    def test_schedule_prune_does_not_block_caller(self):
        import threading

        from . import images

        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def slow_prune():
            started.set()
            release.wait(2)
            finished.set()

        with mock.patch.object(images, "_prune", side_effect=slow_prune):
            before = time.monotonic()
            images._schedule_prune()
            self.assertLess(time.monotonic() - before, 0.5, "请求线程不应等待清理完成")
            self.assertTrue(started.wait(1), "清理应在后台线程启动")
            release.set()
            self.assertTrue(finished.wait(1))
        for _ in range(100):
            if images._PRUNE_LOCK.acquire(blocking=False):
                images._PRUNE_LOCK.release()
                break
            time.sleep(0.01)
        else:
            self.fail("后台线程结束后应释放清理锁")


def _reference_retro_break_images(html):
    """优化前的 O(K×N) 实现原样保留作测试 oracle：用于逐字节差分证明新实现等价。"""
    from . import sanitize

    lowered = html.lower()
    if "<img" not in lowered and "<picture" not in lowered:
        return html
    edits = []
    for match in sanitize._RETRO_MEDIA_RE.finditer(html):
        start, end = match.span()
        before = html[:start].rstrip()
        after = html[end:].lstrip()
        break_before = False
        if before:
            last = re.search(r"<([^>]*)>$", before)
            if last is None:
                break_before = True
            else:
                break_before = sanitize._tag_name(last.group(1)) not in sanitize._LAYOUT_BLOCK_TAGS
        break_after = False
        if after:
            first = re.match(r"<([^>]*)>", after)
            if first is None:
                break_after = True
            else:
                name = sanitize._tag_name(first.group(1))
                if name not in ("img", "picture"):
                    break_after = name not in sanitize._LAYOUT_BLOCK_TAGS
        if break_before:
            edits.append((start, start, "<br>"))
        if break_after:
            edits.append((end, end, "<br>"))
    for start, end, replacement in sorted(edits, reverse=True):
        html = html[:start] + replacement + html[end:]
    return html


class RetroBreakEquivalenceTest(TestCase):
    """_retro_break_images 线性化后必须与旧实现逐字节相同（IE1–4 分行行为不动）。"""

    def test_fixed_edge_cases_match_reference(self):
        from .sanitize import _retro_break_images

        cases = [
            "",
            "纯文本没有图片",
            "<p>段落</p><br><img src='/media/a.jpg'><br>",
            "<IMG SRC='/media/a.jpg'>",
            "前文 <img src='/media/a.jpg'> 后文",
            "前文<img src='/media/a.jpg'><img src='/media/b.jpg'>后文",
            "<picture><source type='image/webp' srcset='/a.webp'><img src='/a.jpg'></picture>",
            "<p>前</p><picture><img src='/a.jpg'></picture><img src='/b.jpg'>后",
            "<picture><img src='/a.jpg'></picture><picture><img src='/b.jpg'></picture>",
            "\u3000\t\n\r\f\v\u00a0<img src='/a.jpg'>\u3000\u00a0 ",
            "<span><img src='/a.jpg'></span><strong>x</strong><img src='/b.jpg'>",
            "<div><blockquote><pre><table><tr><td><img src='/a.jpg'>",
            "</p></div><br><hr><img src='/a.jpg'>",
            "<a title='x>y'>链接</a><img src='/a.jpg'><a href='1'>尾</a>",
            "<img alt='未闭合><img src='/b.jpg'>",
            "<picture 未闭合中间 <img src='/a.jpg'> 没有闭合 picture",
            "<PICTURE><IMG SRC='/a.jpg'></PICTURE><P>尾</P>",
            "<img src='/a.jpg'><>><img src='/b.jpg'><>",
            "<><</td><<div><img src='/a.jpg'>",
            "<p<span><img src='/a.jpg'><span<b>",
            "a</td><<div><img src='/a.jpg'",
            "   <img src='/a.jpg'>   ",
            "\n\n<p>换行</p>\n<img src='/a.jpg'>\n<p>下段</p>\n",
        ]
        for html in cases:
            with self.subTest(html=html):
                self.assertEqual(_retro_break_images(html), _reference_retro_break_images(html))

    def test_randomized_soup_matches_reference(self):
        from .sanitize import _retro_break_images

        tokens = [
            "<img src='/a.jpg'>", "<IMG SRC='/b.jpg'>", '<img alt="x>y" src="/c.jpg">',
            "<picture><img src='/d.jpg'></picture>", "</picture>", "<picture>",
            "<p>", "</p>", "<div>", "</div>", "<br>", "<hr>", "<span>", "</span>",
            "<td>", "</td>", "正文", " ", "\t", "\n", "\u3000", "\u00a0", "<>", "<", ">",
            "<a href='1'>", "</a>", "\x00",
        ]
        rng = random.Random(20261224)
        for i in range(3000):
            html = "".join(rng.choice(tokens) for _ in range(rng.randint(1, 36)))
            self.assertEqual(
                _retro_break_images(html), _reference_retro_break_images(html),
                msg="第 %d 组随机输入不一致: %r" % (i, html),
            )


class SanitizeCacheAndScopeTest(_FastpathTempDirTestCase):
    """CACHE_MIN_CHARS=1024 缓存策略、缓存模式隔离、单渲染源路径作用域与并发安全。"""

    def _mid_html(self):
        return (
            "<p>前文中文标点，带·间隔号。<img src=\"/media/news/shot.jpg\" alt=\"图\">"
            '<img src="/media/news/shot.jpg" alt="图2">'
            '<img src="https://evil.example/ext.png" alt="外">'
            + ("补充说明文字。" * 130)
            + "</p>"
        )

    def test_threshold_is_1024_chars(self):
        from . import sanitize

        self.assertEqual(sanitize.CACHE_MIN_CHARS, 1024)
        self._save_image("news/shot.jpg")
        # 1KB–4KB 之间：应当进缓存，第二次调用不再触碰 bleach 或文件系统。
        html_mid = "<p>" + ("中" * 1100) + '<img src="/media/news/shot.jpg"></p>'
        self.assertTrue(1024 <= len(html_mid) < 4096)
        cache.clear()
        first = sanitize_legacy_html(html_mid, ["testserver"])
        with mock.patch("legacy.sanitize.bleach.clean", side_effect=AssertionError("缓存命中不应重跑 bleach")):
            with mock.patch("legacy.images._source_path", side_effect=AssertionError("缓存命中不应查磁盘")):
                second = sanitize_legacy_html(html_mid, ["testserver"])
        self.assertEqual(first, second)

        # 不足 1KB：仍按原设计不缓存，第二次照常重新算。
        html_small = '<p><img src="/media/news/shot.jpg">' + ("短" * 100) + "</p>"
        self.assertLess(len(html_small), 1024)
        cache.clear()
        first_small = sanitize_legacy_html(html_small, ["testserver"])
        from . import images

        with mock.patch("legacy.sanitize.source_exists", wraps=images.source_exists) as spy:
            second_small = sanitize_legacy_html(html_small, ["testserver"])
        self.assertGreaterEqual(spy.call_count, 1, "小于 1KB 的正文不应走缓存")
        self.assertEqual(first_small, second_small)

    def test_cache_isolates_ie3_retro_and_hosts_and_matches_uncached(self):
        from . import sanitize

        self._save_image("news/shot.jpg")
        html = self._mid_html()
        self.assertGreaterEqual(len(html), sanitize.CACHE_MIN_CHARS)
        combinations = [
            (False, False, ["testserver"]),
            (False, True, ["testserver"]),
            (True, False, ["testserver"]),
            (True, True, ["testserver"]),
            (False, False, ["other.example"]),
        ]
        uncached = {}
        for ie3, retro, hosts in combinations:
            with mock.patch.object(sanitize, "CACHE_MIN_CHARS", 10**9):
                uncached[(ie3, retro, tuple(hosts))] = sanitize_legacy_html(html, hosts, ie3=ie3, retro=retro)

        cache.clear()
        for ie3, retro, hosts in combinations:
            with self.subTest(ie3=ie3, retro=retro, hosts=hosts):
                expected = uncached[(ie3, retro, tuple(hosts))]
                miss = sanitize_legacy_html(html, hosts, ie3=ie3, retro=retro)
                self.assertEqual(miss, expected, "首次 miss 结果与无缓存结果不一致")
                with mock.patch("legacy.sanitize.bleach.clean", side_effect=AssertionError("不应重算")):
                    hit = sanitize_legacy_html(html, hosts, ie3=ie3, retro=retro)
                self.assertEqual(hit, expected, "缓存命中结果或标志隔离被破坏")
                # 反复交错调用（模拟同一页被现代 IE、IE3、retro 同时读）也必须全部命中各自正确的键。
                again = sanitize_legacy_html(html, hosts, ie3=ie3, retro=retro)
                self.assertEqual(again, expected)

        # 反序再取一遍，确保后写入的模式没有覆盖先写入的键。
        for ie3, retro, hosts in reversed(combinations):
            expected = uncached[(ie3, retro, tuple(hosts))]
            self.assertEqual(sanitize_legacy_html(html, hosts, ie3=ie3, retro=retro), expected)

    def test_source_path_scope_resets_between_renders(self):
        from . import images

        url = "/media/news/fresh.jpg"
        html = "<p>" + ("字" * 1050) + "".join(
            '<img src="%s" alt="第%d张">' % (url, i) for i in range(5)
        ) + "</p>"

        # 第一轮：文件不存在 → 缺图占位。
        with mock.patch.object(images, "_media_root", wraps=images._media_root) as root_spy:
            out1 = sanitize_legacy_html(html, ["testserver"], ie3=True)[0]
        self.assertIn("原图已丢失", out1)
        # 同一轮里 5 张相同图片的多次 _source_path 查询共享了一次 _media_root 解析。
        self.assertLessEqual(root_spy.call_count, 3, "同一轮渲染内没有复用源路径解析缓存")

        # 文件落盘后清掉整页 HTML 缓存再渲染，立刻看到新文件（源路径作用域没有跨请求残留）。
        self._save_image("news/fresh.jpg", size=(1200, 800))
        cache.clear()
        out2 = sanitize_legacy_html(html, ["testserver"], ie3=True)[0]
        self.assertNotIn("原图已丢失", out2)
        self.assertIn("<img", out2)

        # 删掉文件后再渲染，也立即回到缺图占位。
        (self.media / "news" / "fresh.jpg").unlink()
        cache.clear()
        out3 = sanitize_legacy_html(html, ["testserver"], ie3=True)[0]
        self.assertIn("原图已丢失", out3)

    def test_concurrent_mixed_mode_renders_match_single_thread(self):
        from concurrent.futures import ThreadPoolExecutor

        from . import sanitize

        self._save_image("news/shot.jpg")
        htmls = [
            self._mid_html(),
            "<p>" + ("无图正文" * 300) + '<a href="/legacy/news/1/">看</a></p>',
            "<p>" + ("混合" * 300) + '<img src="/media/news/missing.webp" alt="缺">'
            '<img src="/media/news/shot.jpg" width="200" height="150"></p>',
        ]
        jobs = []
        for idx in range(36):
            h = htmls[idx % len(htmls)]
            jobs.append((h, ["testserver"], idx % 2 == 0, (idx // 2) % 2 == 1))
        expected = []
        with mock.patch.object(sanitize, "CACHE_MIN_CHARS", 10**9):
            for job in jobs:
                expected.append(sanitize_legacy_html(*job))
        cache.clear()
        with ThreadPoolExecutor(max_workers=8) as pool:
            actual = list(pool.map(lambda j: sanitize_legacy_html(*j), jobs * 2))
        self.assertEqual(actual, expected + expected)


class BrowserCompatRenderCacheViewTest(LegacyTestCase):
    """端到端钉住老浏览器输出契约：缓存阈值调整后，缓存命中/未命中页面字节一致。"""

    def setUp(self):
        super().setUp()
        from . import images

        self.tmp = Path(settings.BASE_DIR) / (".tmp-legacy-viewcompat-" + self._testMethodName)
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.media = self.tmp / "media"
        (self.media / "news").mkdir(parents=True)
        Image.new("RGB", (1200, 800), (40, 100, 160)).save(self.media / "news" / "pic.jpg", "JPEG")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.overridden = override_settings(MEDIA_ROOT=self.media, DATA_DIR=self.tmp)
        self.overridden.enable()
        self.addCleanup(self.overridden.disable)
        cache.clear()
        self.addCleanup(cache.clear)
        images._intrinsic_size_cached.cache_clear()
        self.addCleanup(images._intrinsic_size_cached.cache_clear)
        self.approved.content = (
            "<p>简介·正文"
            '<img src="/media/news/pic.jpg" alt="配图">'
            '<img src="/media/news/pic.jpg" alt="配图二">'
            '<img src="https://outside.example/x.png" alt="外链">'
            "</p><p>" + ("补充正文" * 300) + "</p>"
        )
        self.approved.save(update_fields=["content"])

    def test_legacy_ie6_cache_hit_matches_miss_and_keeps_image_attrs(self):
        url = "/legacy/news/%d/" % self.approved.pk
        first = self.client.get(url, headers={"user-agent": IE6_UA})
        self.assertEqual(first.status_code, 200)
        self.assertIn("charset=utf-8", first["Content-Type"].lower())
        self.assertIn("user-agent", (first["Vary"] or "").lower())
        body1 = first.content.decode("utf-8")
        self.assertNotIn("<script", body1.lower())
        self.assertRegex(body1, r'<img [^>]*width="700"[^>]*height="467"|width="700"')
        # 触发缓存命中的第二次请求：禁止重算 bleach 也必须给出逐字节相同的响应。
        with mock.patch("legacy.sanitize.bleach.clean", side_effect=AssertionError("应命中缓存")):
            second = self.client.get(url, headers={"user-agent": IE6_UA})
        self.assertEqual(first.content, second.content)
        self.assertIn('srcset="/media/news/pic.jpg 1200w"', body1)
        self.assertIn("外链图片未自动加载", body1)

    def test_retro_ie3_gbk_output_and_legacy_are_not_cross_contaminated(self):
        url = "/legacy-retro/news/%d/" % self.approved.pk
        ie3_first = self.client.get(url, headers={"user-agent": IE3_UA})
        self.assertEqual(ie3_first.status_code, 200)
        self.assertIn("charset=gb2312", ie3_first["Content-Type"].lower())
        self.assertIn("user-agent", (ie3_first["Vary"] or "").lower())
        text3 = ie3_first.content.decode("gbk")
        self.assertNotIn("<script", text3.lower())
        self.assertIn("·", text3, "GBK 直接编码的中文间隔号应在 retro 中完整保留")
        # IE3 在 retro 下同样走缓存（ie3=True + retro=True 键），命中后与首次字节一致。
        with mock.patch("legacy.sanitize.bleach.clean", side_effect=AssertionError("应命中 retro/ie3 缓存")):
            ie3_second = self.client.get(url, headers={"user-agent": IE3_UA})
        self.assertEqual(ie3_first.content, ie3_second.content)

        # 穿插读取其它模式：IE8 直达 retro（ie3=False, retro=True）与 IE6 legacy（ie3=False, retro=False）。
        ie8_retro = self.client.get(url, headers={"user-agent": IE8_UA})
        self.assertEqual(ie8_retro.status_code, 200)
        text8 = ie8_retro.content.decode("utf-8")
        self.assertIn('width="700"', text8)

        legacy_ie6 = self.client.get("/legacy/news/%d/" % self.approved.pk, headers={"user-agent": IE6_UA})
        self.assertEqual(legacy_ie6.status_code, 200)
        text6 = legacy_ie6.content.decode("utf-8")
        self.assertNotEqual(text6, text8)
        # 再回来取 IE3，仍然与最开始完全一致。
        ie3_third = self.client.get(url, headers={"user-agent": IE3_UA})
        self.assertEqual(ie3_first.content, ie3_third.content)
