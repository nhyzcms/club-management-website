"""旧浏览器只读版（/legacy/）的视图。

硬约束：
- 只读：只接受 GET / HEAD，其余一律 405；
- 无状态：不读 session、不写 Cookie，也不用 render(request, ...)——
  那会跑一遍 context processors（其中就有 auth / messages），
  轻则多查库，重则给访客种下 session。
- 独立响应头：CSP 默认全禁，只放行同源样式与图片。
"""

import hashlib
import re
from functools import lru_cache, wraps
from html import escape as html_escape
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path

from django.conf import settings
from django.core.exceptions import DisallowedHost
from django.http import FileResponse, HttpResponse, QueryDict
from django.template.loader import render_to_string
from django.urls import resolve, reverse
from django.views.decorators.http import require_http_methods

from about.models import AboutBlock, AboutPage
from accounts.models import MemberIdentity
from common.changelog import changelog_history
from common.throttles import PublicReadThrottle
from common.version import build_info

from .queries import (
    _file_url,
    activities_page,
    activity_card,
    author_name,
    cover_box,
    exhibit_cards,
    featured_news,
    get_activity,
    get_news,
    get_tutorial,
    hot_news,
    hot_tutorials,
    human_size,
    latest_activities,
    latest_news,
    news_card,
    news_page,
    news_tags,
    related_activities,
    related_news,
    tutorial_card,
    tutorial_types,
    tutorials_page,
    vote_options,
)
from .images import (
    fallback_file,
    regenerate_variant,
    scaled_fallback,
    scaled_url,
    verify_variant,
)
from .sanitize import bare_host, sanitize_legacy_html


def _own_hosts(request):
    """本站认可的主机名集合：用来判断正文里的绝对地址是不是「自己的图」。

    取三处：当前请求的 Host、settings.ALLOWED_HOSTS（跳过 * 与 .example.com
    这类通配）、FRONTEND_URL 的主机。比较前统一去端口、去 www.（bare_host）。
    主站编辑把图片写成 http://8.153.145.175/media/… 这种绝对地址很常见，
    没有这一步就会被当成外链拦掉。
    """
    hosts = set()

    def add(value):
        text = str(value or "").strip()
        if not text:
            return
        if "://" in text:
            text = text.split("://", 1)[1]
        text = text.split("/", 1)[0]
        if text.startswith("*") or text.startswith("."):
            return
        host = bare_host(text)
        if host:
            hosts.add(host)

    try:
        add(request.get_host())
    except DisallowedHost:
        pass
    for item in getattr(settings, "ALLOWED_HOSTS", None) or []:
        add(item)
    add(getattr(settings, "FRONTEND_URL", ""))
    return hosts


def _asset_version(name="legacy.css"):
    """静态资源指纹：取指定样式内容的 MD5 前 8 位。

    nginx 对 /static/ 下非哈希文件给 7 天缓存（scripts/install.sh:298-301），
    样式改了但 URL 不变，老访客最多 7 天看不到新样式；带上这个参数后，
    CSS 一变 URL 就变，浏览器必然重取。取内容哈希而不是手写版本号，
    是为了避免"改了 CSS 忘了改版本号"。
    """
    for path in (
        Path(settings.STATIC_ROOT) / "legacy" / name,
        Path(settings.BASE_DIR) / "static" / "legacy" / name,
    ):
        try:
            if path.is_file():
                return hashlib.md5(path.read_bytes()).hexdigest()[:8]
        except OSError:
            continue
    return "0"


LEGACY_ASSET_VERSION = _asset_version()
LEGACY_IE4_ASSET_VERSION = _asset_version("legacy-ie4.css")
LEGACY_IE3_ASSET_VERSION = _asset_version("legacy-ie3.css")
LEGACY_RETRO_ASSET_VERSION = _asset_version("legacy-retro.css")

#: IE 4.01 / Win95 真机实测：IE4 不认条件注释、@media、position:absolute、
#: inline-block，且带多类名（class="a b"）的元素会丢掉全部类样式；只有多类名
#: 归一成单个类之后，`a b` 的兜底类规则在 IE4 上才真正可用。
#: 这里只保留有语义的变体类（按钮/状态/当前标签），其余修饰（last、inline 等）
#: 直接丢掉，由 legacy-ie4.css 的基础类兜住。
_IE4_VARIANT_CLASSES = {
    "btn btn-primary": "btn-primary",
    "btn btn-ghost": "btn-ghost",
    "type-tab active": "type-tab-active",
}
_IE4_ST_CLASS = re.compile(r"^st (st-[a-z]+)$")
_HTML_CLASS_ATTR = re.compile(r'(?<=\s)class=(["\'])(.*?)\1')
_IE4_LABEL_VALUE = re.compile(r'</span>(\s*)<span class="v">')


def _is_ie4(request):
    """IE 4.x（Windows 95/98/NT）访问时返回 True。"""
    if request is None:
        return False
    ua = request.META.get("HTTP_USER_AGENT", "")
    return "MSIE 4." in ua


#: IE 1–3 都不认 UTF-8，中文页面统一用 GBK 字节 + GB2312 声明。
#: IE1/IE2 只做象征式兼容：沿用 IE3 的 GBK 与降级分支，不追求完整排版。
_OLD_IE_GBK_UA = re.compile(r"MSIE\s+[1-3](?:\.|\b)", re.IGNORECASE)
# Navigator 3.04 on Win95 wraps Chinese inside tables when the GBK bytes are labelled GB2312.
_NETSCAPE_304_WIN95_UA = "mozilla/3.04 (win95; u)"


def _is_ie3(request):
    """IE 1–3（GBK 分支）访问时返回 True；UA 形如 MSIE 1.0 / 2.0 / 3.01。"""
    if request is None:
        return False
    ua = request.META.get("HTTP_USER_AGENT", "")
    return bool(_OLD_IE_GBK_UA.search(ua))


def _is_retro(request):
    return bool(getattr(request, "legacy_retro", False))


def _degrade_ie4_html(html):
    """把多类名压成一个类，绕开 IE4「多类名元素整条类规则失效」的限制。"""
    def replace(match):
        tokens = match.group(2).split()
        if not tokens:
            return 'class=""'
        name = " ".join(tokens)
        mapped = _IE4_VARIANT_CLASSES.get(name)
        if mapped is None:
            st = _IE4_ST_CLASS.match(name)
            mapped = st.group(1) if st else tokens[0]
        return 'class="%s"' % mapped

    html = _HTML_CLASS_ATTR.sub(replace, html)
    # IE4 不认行内 span 的 margin/padding，标签和值之间用真正的空格隔开。
    html = _IE4_LABEL_VALUE.sub('</span>&#160;<span class="v">', html)
    return _strip_ie4_img_heights(html)


def _degrade_ie3_html(html):
    """IE3：压单类、类名去连字符、标签/值间插 &nbsp;、图片补 border=0。

    probe-ie3c 实测：IE3 不认带连字符的类选择器（.x-y 失效），所以 HTML
    里的类名和 legacy-ie3.css 的选择器都统一去掉连字符；同时 IE3 不认
    数字字符引用，标签和值之间用真正的 &nbsp;。
    """
    def replace(match):
        tokens = match.group(2).split()
        if not tokens:
            return 'class=""'
        name = " ".join(tokens)
        mapped = _IE4_VARIANT_CLASSES.get(name)
        if mapped is None:
            st = _IE4_ST_CLASS.match(name)
            mapped = st.group(1) if st else tokens[0]
        return 'class="%s"' % mapped.replace("-", "")

    html = _HTML_CLASS_ATTR.sub(replace, html)
    html = _IE4_LABEL_VALUE.sub('</span>&nbsp;<span class="v">', html)
    # IE3 只认少量命名实体；probe-ie3c 未确认 &larr; / &rsaquo;，换成基础实体。
    html = html.replace("&larr;", "&lt;-").replace("&rsaquo;", "&gt;")
    html = _normalize_ie3_entities(html)
    html = _add_ie3_dividers(html)
    return _strip_ie4_img_heights(html, add_border=True)


_IE3_HR = '<hr size="1" noshade color="#d0d7e2">'
_IE3_NUMERIC_ENTITY = re.compile(r"&#(?:x([0-9a-fA-F]+)|([0-9]+));")
_IE3_ENTITY_MAP = {
    34: "&quot;",
    38: "&amp;",
    39: "'",
    60: "&lt;",
    62: "&gt;",
    160: "&nbsp;",
    171: "&laquo;",
    187: "&raquo;",
    8250: "&gt;",
    8592: "&lt;-",
}


def _normalize_ie3_entities(html):
    """IE3 不认数字字符引用：能换成命名实体的就换，其余直接还原成字符。"""
    def replace(match):
        try:
            code = int(match.group(1), 16) if match.group(1) else int(match.group(2))
            if code <= 0 or code > 0x10FFFF:
                return match.group(0)
            return _IE3_ENTITY_MAP.get(code) or chr(code)
        except (ValueError, OverflowError):
            return match.group(0)

    return _IE3_NUMERIC_ENTITY.sub(replace, html)


def _add_ie3_dividers(html):
    """IE3 不支持 CSS border；用历史浏览器能画的 <hr> 补回分隔线。"""
    html = re.sub(
        r'(<div class="(?:newsitem|propcard|relitem|sidecard|card)">)',
        _IE3_HR + r'\1',
        html,
    )
    for cls in ("sectionhead", "metarow", "articlemeta"):
        html = re.sub(
            r'(<div class="%s">)(.*?)(</div>)' % cls,
            lambda m: m.group(1) + m.group(2) + _IE3_HR + m.group(3),
            html,
            flags=re.S,
        )
    # 页头页尾没有单独类可挂线，就在页头后的主体容器前补一条线。
    html = re.sub(
        r'(<div class="(?:newslayout|listwrap|aboutlayout|article)">)',
        _IE3_HR + r'\1',
        html,
    )
    html = html.replace('<p class="footernote">', _IE3_HR + '<p class="footernote">')
    # 只有本来靠 CSS 下边框分行的列表才补 <hr>，正文里的 <ul>/<ol> 不动。
    html = re.sub(
        r'(<(?:ul|ol) class="(?:newslist|actlist|toollist|plainlist|hotlist)">)(.*?)(</(?:ul|ol)>)',
        lambda m: m.group(1) + m.group(2).replace('</li>', '</li>' + _IE3_HR) + m.group(3),
        html,
        flags=re.S,
    )
    html = re.sub(
        r'(<div class="aboutnavinner">)(.*?)(</div>)',
        lambda m: m.group(1) + m.group(2).replace('</li>', '</li>' + _IE3_HR) + m.group(3),
        html,
        flags=re.S,
    )
    return html


class _IE4ImageTagRewriter(HTMLParser):
    """删掉 <img> 的 height 属性，只改 img 开始标签，其余字节原样保留。

    IE4 真机实测（probe6）：同时有 width/height 属性、CSS 只覆盖 width 时，
    height 属性仍然保留，图片会被拉成错误比例；只留 width 时 IE4 会按比例
    算高度。所以 IE4 页面不能带 height 属性。属性值里的 `>` / `height=`
    必须按 HTML 词法解析，不能拿正则截标签。
    """

    def __init__(self, text, add_border=False):
        super().__init__(convert_charrefs=True)
        self._text = text
        self._add_border = add_border
        self._line_starts = [0]
        for match in re.finditer("\n", text):
            self._line_starts.append(match.end())
        self.edits = []

    def _offset(self):
        line, column = self.getpos()
        index = line - 1
        if index < 0 or index >= len(self._line_starts):
            return None
        return self._line_starts[index] + column

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            self._rewrite(attrs)

    def handle_startendtag(self, tag, attrs):
        if tag == "img":
            self._rewrite(attrs)

    def _rewrite(self, attrs):
        has_height = any((name or "").lower() == "height" for name, _value in attrs)
        has_border = any((name or "").lower() == "border" for name, _value in attrs)
        if not has_height and not (self._add_border and not has_border):
            return
        raw = self.get_starttag_text()
        start = self._offset()
        if not raw or start is None or self._text[start:start + len(raw)] != raw:
            return
        kept = []
        for name, value in attrs:
            if (name or "").lower() == "height":
                continue
            if value is None:
                kept.append(name or "")
            else:
                kept.append('%s="%s"' % (name, html_escape(value, quote=True)))
        if self._add_border and not has_border:
            kept.append('border="0"')
        tag = "<img"
        if kept:
            tag += " " + " ".join(kept)
        tag += ">"
        self.edits.append((start, start + len(raw), tag))


def _strip_ie4_img_heights(html, add_border=False):
    rewriter = _IE4ImageTagRewriter(html, add_border=add_border)
    try:
        rewriter.feed(html)
        rewriter.close()
    except Exception:  # noqa: BLE001 - 解析失败时宁可保留原样，也不要输出半截 HTML
        return html
    text = html
    for start, end, replacement in sorted(rewriter.edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text

LEGACY_CSP = (
    "default-src 'none'; style-src 'self'; img-src 'self'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


#: 主站与 test 环境的固定入口，与 ``frontend/src/constants.ts`` 里的
#: ``PRODUCTION_URL`` / ``TEST_ENV_URL`` 是同一对地址。legacy 是服务端直出，
#: 拿不到前端的常量，只能再写一份；``SiteEnvironmentTest`` 会读那个文件比对字面值，
#: 只改一边会当场失败。
PRODUCTION_URL = "https://8.153.145.175/"
TEST_ENV_URL = "https://8.153.145.175:52603/"


def _site_env():
    """运行时环境名（``production`` / ``test``）。

    settings 里已经小写化过一次，这里再兜一遍：手抄成 ``SITE_ENV=TEST``
    不该让测试横幅消失——环境名的大小写不决定用户看到什么。
    """
    return (settings.SITE_ENV or "").strip().lower() or "production"


def _version_label(info):
    """页脚用的短版本号，规则与主站 ``formatVersion()`` 逐字一致。

    开发版写 ``v1.4.0+3``（1.4.0 之后第 3 个提交），发布版写 ``v1.4.0``。
    完整的 ``1.4.0-dev.3.g3e698c6`` 放在 title 里：那串把「基于哪个版本」和
    「落后 tag 几个提交」挤在一起，直接贴到页脚会被读成「1.4.0 的测试版」。
    """
    if info.get("channel") == "dev" and info.get("base_version") and info.get("commits_since_tag"):
        return "v%s+%s" % (info["base_version"], info["commits_since_tag"])
    return "v%s" % info.get("version", "")


def _version_title(info):
    """悬停提示，等价于主站 ``versionTooltip()``：哪个提交、什么时候构建。"""
    parts = ["发布版本" if info.get("channel") == "release" else "开发版本"]
    if info.get("channel") == "dev":
        if info.get("tag") and info.get("commits_since_tag"):
            parts.append("%s 之后第 %s 个提交" % (info["tag"], info["commits_since_tag"]))
        if info.get("version"):
            parts.append("构建版本 %s" % info["version"])
    if info.get("commit_short"):
        parts.append("提交 %s" % info["commit_short"])
    if info.get("built_at"):
        parts.append("构建于 %s" % info["built_at"])
    if info.get("source") != "build_info.json":
        parts.append("版本来自本地源码")
    return " · ".join(parts)


def _site_meta(request=None):
    """每页都要的站点元信息：环境、版本、两个入口。

    ``build_info()`` 自带 lru_cache，这里不再包一层；一次调用就是取缓存 + 拼串。
    明文 HTTP 页面的两个入口都切成明文地址：生产 80 是给 IE6 的，从 HTTP 页
    点回 HTTP 才不跳 TLS；测试环境也按页面协议分别指向 52604（明文）或 52603
    （HTTPS）的 ``/legacy/``。能进入明文页的 IE6/7 不识别 HSTS，不会被升级。
    """
    info = build_info()
    env = _site_env()
    production_url = PRODUCTION_URL
    test_env_url = TEST_ENV_URL.rstrip("/") + "/legacy/"
    if request is not None and not request.is_secure():
        production_url = settings.LEGACY_HTTP_PRODUCTION_URL or production_url
        test_env_url = settings.LEGACY_HTTP_TEST_URL or test_env_url
    return {
        "site_env": env,
        "is_test_env": env == "test",
        "version_label": _version_label(info),
        "version_title": _version_title(info),
        "changelog_url": reverse(
            "legacy_retro:changelog"
            if getattr(request, "legacy_retro", False)
            else "legacy:changelog"
        ),
        "production_url": production_url,
        "test_env_url": test_env_url,
    }


_RAW_TEXT_TAGS = {"title", "style", "script"}
_TAG_TOKEN = re.compile(r"<[^>]*>")


def _wrap_middle_dots(html):
    """把正文文本节点里的 U+00B7 包进 Arial 的 span。

    IE7 在默认字体下对 U+00B7 的回退失败，会把「·」画成方框；只有明确
    指定 Arial 才正常。这里只改文本节点，跳过属性、title/style/script。
    """
    if "·" not in html:
        return html
    out = []
    pos = 0
    raw_tag = None
    for match in _TAG_TOKEN.finditer(html):
        text = html[pos:match.start()]
        if text:
            if raw_tag is None and "·" in text:
                text = text.replace("·", '<span class="branddot">·</span>')
            out.append(text)
        tag = match.group(0)
        out.append(tag)
        stripped = tag[1:].lstrip("/").lower()
        name = stripped.split(None, 1)[0].split(">", 1)[0] if stripped else ""
        if name in _RAW_TEXT_TAGS:
            if tag.startswith("</"):
                if raw_tag == name:
                    raw_tag = None
            elif not tag.rstrip().endswith("/>"):
                raw_tag = name
        pos = match.end()
    tail = html[pos:]
    if tail:
        if raw_tag is None and "·" in tail:
            tail = tail.replace("·", '<span class="branddot">·</span>')
        out.append(tail)
    return "".join(out)


def _retro_query(request):
    query = request.GET.copy()
    # Some old browsers submit forms using the document's encoding.
    if query.get("charset") == "gbk" and "\ufffd" in query.get("q", ""):
        fallback = QueryDict(request.META.get("QUERY_STRING", ""), encoding="gbk")
        query["q"] = fallback.get("q", query["q"])
    return query


@lru_cache(maxsize=32)
def _degrade_cached_html(body, is_ie3):
    return _degrade_ie3_html(body) if is_ie3 else _degrade_ie4_html(body)


def _render(template_name, context, status=200, request=None):
    retro = _is_retro(request)
    is_ie4 = _is_ie4(request)
    is_ie3 = _is_ie3(request)
    if is_ie3:
        is_ie4 = False
    if retro:
        template_name = template_name.replace("legacy/", "legacy_retro/", 1)
    if retro:
        version = LEGACY_RETRO_ASSET_VERSION
    elif is_ie3:
        version = LEGACY_IE3_ASSET_VERSION
    elif is_ie4:
        version = LEGACY_IE4_ASSET_VERSION
    else:
        version = LEGACY_ASSET_VERSION
    context.setdefault("asset_version", version)
    context.setdefault("is_ie4", is_ie4)
    context.setdefault("is_ie3", is_ie3)
    use_gbk = is_ie3
    if retro:
        query = _retro_query(request)
        selection = query.get("charset")
        if selection in ("gbk", "utf-8"):
            use_gbk = selection == "gbk"
        else:
            selection = ""
            use_gbk = is_ie3 or request.META.get("HTTP_USER_AGENT", "").lower() == _NETSCAPE_304_WIN95_UA
        query["charset"] = "utf-8"
        context["utf8_query"] = query.urlencode()
        query["charset"] = "gbk"
        context["gbk_query"] = query.urlencode()
        context["retro_charset"] = selection
        context["form_charset"] = selection or ("gbk" if use_gbk else "")
        context["page_charset"] = "gb2312" if use_gbk else "utf-8"
    # 环境与版本逐页注入：横幅在 404 上也要出现（测试环境最容易撞见的就是 404）。
    for key, value in _site_meta(request).items():
        context.setdefault(key, value)
    body = render_to_string(template_name, context)
    if not retro:
        if is_ie3 or is_ie4:
            if status == 200 and len(body) <= 128_000 and (request is None or request.method in ("GET", "HEAD")):
                body = _degrade_cached_html(body, is_ie3)
            else:
                body = _degrade_ie3_html(body) if is_ie3 else _degrade_ie4_html(body)
        else:
            body = _wrap_middle_dots(body)
    if use_gbk:
        response = HttpResponse(
            body.encode("gbk", "replace"),
            content_type="text/html; charset=gb2312",
            status=status,
        )
    else:
        response = HttpResponse(
            body, content_type="text/html; charset=utf-8", status=status,
        )
    response["Content-Security-Policy"] = LEGACY_CSP
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["X-Frame-Options"] = "DENY"
    response["X-Content-Type-Options"] = "nosniff"
    response["Referrer-Policy"] = "no-referrer"
    # HTML 按 UA 分 GBK（IE1–3）/ IE4 / 其他三套字节；共享缓存必须按 UA 分键。
    response["Vary"] = "User-Agent"
    if status in (200, 404):
        # 允许反代短缓存；内容层是活的，60 秒足够削峰又不至于让撤稿停留太久。
        # 404 也缓存：扫目录的脚本一晚上能打出上万次未命中，缓存后只打一次。
        response["Cache-Control"] = "public, max-age=60"
    else:
        # 429 / 400 是按「这个请求」的状态生成的：缓存 60 秒会让别的访客
        # 直接领到限流页或错误页（审计 2026-11）。
        response["Cache-Control"] = "no-store"
    return response


# 控制字符（含 NUL）。PostgreSQL 的文本字段不接受 \x00，直接拿去 ILIKE 会抛
# ValueError → 500（审计 2026-11：GET /legacy/news/?q=%00 匿名可打 500）。
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _too_many_requests(request):
    """公开读限流：与 /about/、/panorama/ 共用同一份 IP 额度（300/min）。

    复用主站那段审计过的基类（common/throttles.PublicReadThrottle），
    不再自己发明一套计数逻辑：阈值、NAT 场景的取舍、缓存后端都跟随主站。
    """
    throttle = PublicReadThrottle()
    if throttle.allow_request(request, None):
        return None
    wait = max(1, int(throttle.wait() or 60))
    return _throttle_notice(request, wait)


def risk_throttled_response(request, wait):
    """风控先于 URL 分发，仅在已限流时解析路由以识别兜底图。"""
    if resolve(request.path_info).view_name in ("legacy:image", "legacy_retro:image"):
        return _image_throttled(wait)
    return _throttle_notice(request, wait)


def _throttle_notice(request, wait):
    response = _risk_notice(request, 429, "请求太频繁",
                            "这个页面被请求得太频繁，请等 %d 秒后再刷新。" % wait)
    response["Retry-After"] = str(wait)
    response.legacy_throttle_notice = True
    return response


def banned_response(request, ban):
    """被风控封禁时给旧浏览器的 403 页（由 ``accounts.middleware.RiskGuardMiddleware`` 调用）。

    不复用 ``risk.blocked_response``：那是给现代浏览器写的 HTML5 页面（UTF-8、flexbox，
    Accept 不含 text/html 还会回 JSON）；legacy 必须走 ``_render`` 才能保住老浏览器约定：
    retro 模板表、IE3 的 GBK、IE4/IE3 降级、CSP，以及 403 的 ``Cache-Control: no-store``
    （封禁按 IP，不能被共享缓存）。
    """
    from django.utils import timezone as _timezone

    try:
        until = _timezone.datetime.fromisoformat(ban["until"])
        retry = max(0, int((until - _timezone.now()).total_seconds()))
    except (KeyError, TypeError, ValueError):
        retry = 0
    minutes = max(1, retry // 60)
    message = (
        "当前网络（%s）触发了站点的访问保护，约 %d 分钟后自动解除。"
        "如果是误判，请在解除后重试；仍然不行请联系社团管理员。"
        % (ban.get("prefix", ""), minutes)
    )
    if ban.get("ban_id"):
        message += "附上这个编号：%s。" % ban["ban_id"]
    response = _risk_notice(request, 403, "访问被临时限制", message)
    if retry:
        response["Retry-After"] = str(retry)
    return response


def _risk_notice(request, status, heading, message):
    # request.legacy_retro 是 URL 分发时才挂上的；风控在路由之前拦截，
    # 这里按路径补上，否则 retro 访客会拿到标准版模板（链接也会指错）。
    retro = request.path.startswith("/legacy-retro")
    had_attr = hasattr(request, "legacy_retro")
    old = getattr(request, "legacy_retro", None)
    if retro:
        request.legacy_retro = True
    try:
        response = _render("legacy/notice.html", {
            "heading": heading,
            "message": message,
        }, status=status, request=request)
    finally:
        if retro:
            if had_attr:
                request.legacy_retro = old
            else:
                del request.legacy_retro
    return response


class LegacyImageThrottle(PublicReadThrottle):
    """WebP 兜底图按独立额度计数。

    一个列表页就可能带十几张兜底图，若与页面共用 300/min，正常翻两页
    就会撞上限；但完全不限流（v1.2.1 的状态）等于对外开了一个无上限的
    磁盘读 + 首次同步转码入口。1200/min 足够一屏十几张图的人看几十屏。
    """

    scope = "legacy_image"
    RATE = "1200/min"


def readonly(view):
    """legacy 所有页面共用的入口：先限流，再交给视图。"""
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        limited = _too_many_requests(request)
        if limited is not None:
            return limited
        return view(request, *args, **kwargs)
    return wrapper


@readonly
@require_http_methods(["GET", "HEAD"])
def not_found(request, *args, **kwargs):
    """兜住 /legacy/ 下所有没匹配上的路径。

    不兜的话 Django 会回默认 404（英文纯文本页、无样式），旧浏览器上反而
    比主站还难看，也丢掉了「入口在哪」的指路。这里统一给中文的 legacy 404。
    """
    return _render("legacy/missing.html", {
        "what": "这个页面不存在，可能是地址写错了，或内容已经下线。",
    }, status=404, request=request)


@readonly
@require_http_methods(["GET", "HEAD"])
def changelog(request):
    """最近几次发版的发行说明（默认 5 次，与主站「更新日志」一致）。

    数据源与主站是同一个 ``common.changelog.changelog_history()``：不复制内容、
    不另开数据表。老镜像里还没有 ``changelog_history.json`` 时它退回「当前一版」，
    页面照常能开，只是少几行。
    没有内容时给空状态而不是 404——「这一版没写说明」不该看起来像页面挂了。
    """
    return _render("legacy/changelog.html", {"entries": changelog_history()}, request=request)


@readonly
@require_http_methods(["GET", "HEAD"])
def home(request):
    page = AboutPage.objects.first()
    intro_html, _, _ = sanitize_legacy_html(
        page.intro if page else "",
        _own_hosts(request),
        ie3=_is_ie3(request),
        retro=_is_retro(request),
    )
    return _render("legacy/home.html", {
        "page": page,
        "intro_html": intro_html,
        # 成员数口径与主站 /news/news/overview/ 相同：社员名册行数（ADR-0025），
        # 一个人一个编号，与是否注册账号无关。名册是公开数字，读取不碰任何账号状态。
        "members": MemberIdentity.objects.count(),
        "news": [news_card(n) for n in latest_news(limit=5)],
        "activities": [activity_card(a) for a in latest_activities(limit=3)],
    }, request=request)


def _about_document(block):
    """关于区块的附件：只给同源下载链接，不做内嵌预览（IE8 没有 PDF 阅读器）。"""
    field = block.document
    if not field:
        return None
    url = _file_url(field)
    if not url:
        return None
    try:
        size = field.size
    except (OSError, ValueError):
        size = 0
    return {
        "url": url,
        "name": field.name.rsplit("/", 1)[-1] or "附件",
        "size": human_size(size),
    }


@readonly
@require_http_methods(["GET", "HEAD"])
def about(request):
    page = AboutPage.objects.first()
    hosts = _own_hosts(request)
    ie3 = _is_ie3(request)
    retro = _is_retro(request)
    intro_html, _, _ = sanitize_legacy_html(
        page.intro if page else "", hosts, ie3=ie3, retro=retro,
    )
    blocks = []
    external_total = 0
    unsupported_total = 0
    for block in AboutBlock.objects.all():
        # 校园全景靠 WebGL（Marzipano）渲染，旧浏览器无解：整块不输出正文，
        # 只在原位置换成一句可读说明，避免“标题下面一块空白”。
        is_panorama = block.key == "campus-overview"
        if is_panorama:
            html = ""
        else:
            html, external, unsupported = sanitize_legacy_html(
                block.content, hosts, ie3=ie3, retro=retro,
            )
            external_total += external
            unsupported_total += unsupported
        blocks.append({
            "key": block.key,
            "title": block.title,
            "html": html,
            "is_panorama": is_panorama,
            "doc": _about_document(block),
        })
    return _render("legacy/about.html", {
        "page": page,
        "intro_html": intro_html,
        "blocks": blocks,
        "external_total": external_total,
        "unsupported_total": unsupported_total,
    }, request=request)


@readonly
@require_http_methods(["GET", "HEAD"])
def news_list(request):
    query = _retro_query(request) if _is_retro(request) else request.GET
    keyword = query.get("q", "")
    if _CONTROL_CHARS.search(keyword):
        # 不把控制字符送进 ILIKE：线上 PG 对 \x00 直接抛 ValueError，
        # 匿名访客拼一个 %00 就能换一个 500。给 400 + 可读提示。
        return _render("legacy/notice.html", {
            "heading": "无法搜索",
            "message": "搜索词里含有无法处理的字符，请换一个关键词再试。",
        }, status=400, request=request)
    page = news_page(request.GET.get("page", 1), keyword=keyword)
    items = [news_card(n) for n in page.object_list]
    feature = None
    # 头条只在未筛选的第一页出现，且从列表里剔除，避免同一篇出现两次。
    if page.number == 1 and not keyword.strip():
        top = featured_news()
        if top is not None:
            feature = news_card(top, feature=True)
            items = [i for i in items if i["id"] != feature["id"]]
    return _render("legacy/news_list.html", {
        "keyword": keyword.strip()[:80],
        "page": page,
        "items": items,
        "feature": feature,
        "hot": [news_card(n) for n in hot_news(limit=5)],
        "tags": news_tags(limit=20),
    }, request=request)


@readonly
@require_http_methods(["GET", "HEAD"])
def news_detail(request, pk):
    news = get_news(pk)
    if news is None:
        return _render("legacy/missing.html", {
            "what": "这篇新闻不存在，或尚未公开。",
        }, status=404, request=request)
    content_html, external_total, unsupported_total = sanitize_legacy_html(
        news.content,
        _own_hosts(request),
        ie3=_is_ie3(request),
        retro=_is_retro(request),
    )
    cover = cover_box(news)
    # 头图同样交给服务端缩放：旧浏览器只认 <img> 的 width/height 属性，
    # 图被缩到栏宽以内之后它不必再按百分比推算高度，首帧就不会被拉长。
    cover_img, cover_size, cover_orig = cover["url"], None, ""
    cover_fallback = cover["fallback"]
    if cover["url"] and cover_fallback:
        # WebP/AVIF 头图：<img> 走 JPEG 兜底（旧浏览器解不了 WebP），
        # 尺寸按兜底图算。<source> 仍然指向原图，现代浏览器观感不变。
        fb = scaled_fallback(cover["url"])
        if fb:
            cover_fallback = fb[0]
            cover_size = (fb[1], fb[2])
        else:
            cover_fallback = ""
    elif cover["url"]:
        scaled = scaled_url(cover["url"])
        if scaled:
            cover_img = scaled[0]
            cover_size = (scaled[1], scaled[2])
            if cover_img != cover["url"]:
                cover_orig = cover["url"]
    return _render("legacy/news_detail.html", {
        "news": news,
        "card": news_card(news),
        "author": author_name(news),
        "cover": cover_img,
        "cover_fallback": cover_fallback,
        "cover_orig": cover_orig,
        "cover_mime": cover["mime"],
        "cover_note": cover["note"],
        "cover_size": cover_size,
        "content_html": content_html,
        "external_total": external_total,
        "unsupported_total": unsupported_total,
        "related": [news_card(n) for n in related_news(news)],
    }, request=request)


@lru_cache(maxsize=1)
def _throttled_image_bytes():
    """图片额度用尽时的占位 JPEG（进程内只生成一次）。

    不能回 429 + 空 body：<img> 拿到非 2xx 只会显示破图标，读者不知道
    发生了什么；回一张固定的灰底占位图，页面至少是完整的。限流本身仍然
    生效——昂贵的磁盘读/转码在 throttle.allow_request 处已经拦住了。
    """
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return b""
    image = Image.new("RGB", (320, 120), (238, 242, 247))
    draw = ImageDraw.Draw(image)
    draw.rectangle([0, 0, 319, 119], outline=(203, 213, 225))
    draw.text((16, 52), "Too many image requests", fill=(107, 118, 134))
    buffer = BytesIO()
    image.save(buffer, "JPEG", quality=80)
    return buffer.getvalue()


def _image_throttled(wait):
    """限流兜底：200 + 占位图 + X-Legacy-Throttled，别让整页破图。"""
    response = HttpResponse(_throttled_image_bytes(), content_type="image/jpeg", status=200)
    response["Cache-Control"] = "no-store"
    response["Retry-After"] = str(wait)
    response["X-Legacy-Throttled"] = "1"
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Robots-Tag"] = "noindex"
    return response


def _image_missing():
    """兜底图不存在的统一响应。

    未命中不缓存：token 是内容哈希，命中即命中，不必让反代记住 404；
    顺手带上 noindex，避免被当成可索引的图片地址。
    """
    response = HttpResponse(status=404)
    response["Cache-Control"] = "no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Robots-Tag"] = "noindex"
    return response


@require_http_methods(["GET", "HEAD"])
def image(request, token):
    """WebP 的 JPEG 兜底图（见 legacy/images.py）。

    单独的静态文件，按自己的额度限流（LegacyImageThrottle，1200/min）：
    一个列表页就可能带十几张图，与页面共用 300/min 会把正常浏览打成 429，
    但完全不限流等于对外开了无上限的磁盘读 + 首次同步转码入口。
    token 是内容哈希，只能命中本进程生成过的文件，不能用来越权读
    MEDIA_ROOT 里的其它东西。
    """
    throttle = LegacyImageThrottle()
    if not throttle.allow_request(request, None):
        return _image_throttled(max(1, int(throttle.wait() or 60)))
    path = fallback_file(token)
    if path is None:
        # 缓存被清理后，签名 URL 自带源路径/尺寸，可以按需重转；
        # 旧的无参数 URL 仍然只查缓存，miss 就是 404。
        params = verify_variant(
            token,
            request.GET.get("src", ""),
            request.GET.get("w", "0"),
            request.GET.get("h", "0"),
            request.GET.get("sig", ""),
        )
        if params is not None:
            path = regenerate_variant(token, *params)
    if path is None:
        return _image_missing()
    headers = {
        "Cache-Control": "public, max-age=604800",
        "X-Content-Type-Options": "nosniff",
        "X-Robots-Tag": "noindex",
    }
    if request.method == "HEAD":
        try:
            size = path.stat().st_size
        except OSError:
            return _image_missing()
        response = HttpResponse(content_type="image/jpeg")
        # HEAD 要与 GET 的头一致：FileResponse 自己会补 Content-Length，
        # 空响应不会，少了它客户端/缓存会以为资源长度未知。
        response["Content-Length"] = str(size)
    else:
        try:
            handle = path.open("rb")
        except OSError:
            # fallback_file() 判完 is_file() 到这里之间，另一个请求可能刚好
            # 被 _prune() 清掉了这张图：按 404 处理，别把 FileNotFoundError 冒成 500。
            return _image_missing()
        response = FileResponse(handle, content_type="image/jpeg")
    for key, value in headers.items():
        response[key] = value
    return response


@readonly
@require_http_methods(["GET", "HEAD"])
def activities_list(request):
    type_key = (request.GET.get("type") or "").strip()
    page = activities_page(request.GET.get("page", 1), type_filter=type_key)
    return _render("legacy/activities_list.html", {
        "page": page,
        "items": [activity_card(a) for a in page.object_list],
        "type_key": type_key,
        "type_tabs": [
            {"key": "deliberation", "label": "众议"},
            {"key": "exhibition", "label": "展示"},
            {"key": "survey", "label": "调研"},
        ],
    }, request=request)


@readonly
@require_http_methods(["GET", "HEAD"])
def activity_detail(request, pk):
    activity = get_activity(pk)
    if activity is None:
        return _render("legacy/missing.html", {
            "what": "这个活动不存在，或没有对游客公开。",
        }, status=404, request=request)
    body_html, external_total, unsupported_total = sanitize_legacy_html(
        activity.body,
        _own_hosts(request),
        ie3=_is_ie3(request),
        retro=_is_retro(request),
    )
    options = vote_options(activity) if activity.type == "deliberation" else []
    exhibits = exhibit_cards(activity) if activity.type == "exhibition" else []
    return _render("legacy/activity_detail.html", {
        "card": activity_card(activity),
        "body_html": body_html,
        "external_total": external_total,
        "unsupported_total": unsupported_total,
        "options": options,
        "exhibits": exhibits,
        "related": [activity_card(a) for a in related_activities(activity)],
    }, request=request)


@readonly
@require_http_methods(["GET", "HEAD"])
def tutorials_list(request):
    page = tutorials_page(request.GET.get("page", 1))
    return _render("legacy/tutorials_list.html", {
        "page": page,
        "items": [tutorial_card(t) for t in page.object_list],
        "hot": [tutorial_card(t) for t in hot_tutorials(limit=5)],
        "types": tutorial_types(),
    }, request=request)


@readonly
@require_http_methods(["GET", "HEAD"])
def tutorial_detail(request, pk):
    tutorial = get_tutorial(pk)
    if tutorial is None:
        return _render("legacy/missing.html", {
            "what": "这个教程不存在，或尚未公开。",
        }, status=404, request=request)
    return _render("legacy/tutorial_detail.html", {
        "card": tutorial_card(tutorial),
    }, request=request)
