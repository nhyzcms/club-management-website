"""旧浏览器只读版的富文本清洗。

与主站 common.rich_text.sanitize_html 的目标不同：主站要让现代浏览器里的
富文本「尽量还原」，这里宁可少留——旧浏览器解析器老、XSS 面更大，
所以内联样式、脚本、iframe、第三方图片一律不留。

图片的四种处理：
1. 同源（相对路径，或主机名与本站相同的绝对地址）→ 原样内嵌，只把
   绝对地址归一成路径，避免老浏览器多做一次 DNS / 连接；
2. 跨域 → 换成「未自动加载」的文字占位（不代理、不泄露访客 IP）；
3. 同源、格式旧浏览器解不了（WebP / AVIF）→ 包成 <picture>：能解 WebP 的
   浏览器看原图，解不了（IE 全系）的落到 JPEG 兜底（见 legacy/images.py）；
4. 连兜底也做不了（SVG / HEIC）→ 换成文字说明，否则页面上是破图标；
5. 原图文件已被删（DB 里还有路径）→ 换成「原图已丢失」文字占位，不链 404。

**图必须按属性解析，不能拿正则改字符串。** 早先的实现用 `<img\\b[^>]*>` 找
标签、再用正则找「第一个 src=」改写，两处都错（2026-11 审计）：

* 属性值里的 `>` 会让 `[^>]*` 提前收尾：`<img alt="x>y" src="…">` 被当成
  不完整标签，整段原样透出，跨域图反而没被换成占位；
* `title` / `alt` 里出现 `src=` 时，改写点落在别人的属性值中间，拼进去的
  裸引号把外层属性截断，`onerror` 从字符串变成真事件属性（存储型 XSS）。

html5lib / tinyhtml5 都不在依赖里（bleach 6.4 不要求它们，生产环境也没装），
所以这里用标准库 html.parser 解析属性、按「属性 → 转义 → 拼回」重写；
标签边界由解析器的词法给出（它按引号正确找 `>`），不再由正则猜。
其余字节（bleach 已清洗过的段落、链接）一个都不动，改动面只有 <img> 本身。
"""

import hashlib
import re
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlsplit

import bleach
from django.core.cache import cache

from .images import (
    CACHE_TTL_SECONDS,
    UNSUPPORTED_EXTS,
    detect_format,
    fallback_url,
    intrinsic_size,
    needs_fallback,
    scaled_fallback,
    scaled_url,
    source_exists,
    source_path_scope,
    source_type,
)

ALLOWED_TAGS = [
    "p", "br", "hr", "strong", "b", "em", "i", "u", "s", "del", "sub", "sup",
    "h2", "h3", "h4", "blockquote", "ul", "ol", "li",
    "a", "img", "figure", "figcaption", "span", "code", "pre",
    "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption",
]
ALLOWED_ATTRS = {
    "a": ["href", "title"],
    "img": ["src", "alt", "title", "width", "height"],
    "th": ["colspan", "rowspan"],
    "td": ["colspan", "rowspan"],
}
ALLOWED_PROTOCOLS = ["http", "https", "mailto", "tel"]

#: <img> 上会保留的属性。bleach 已经按 ALLOWED_ATTRS 过滤过一遍，这里再列一次
#: 是为了「改写时只拼回白名单里的名字」——多一层也不花什么钱。
IMAGE_ATTRS = frozenset(ALLOWED_ATTRS["img"])

# IE8 及更早版本解不了的图片格式：遇到这类同源图先试 JPEG 兜底。
UNSUPPORTED_IMAGE_EXTS = UNSUPPORTED_EXTS
# 正文硬上限：清洗是纯 CPU 的，含表格/列表的真实排版超过线性
# （实测 256KB 0.5s、512KB 1.8s、1MB 8s）。生产默认单 worker，
# 一篇超长稿件的读者一多就能把整站拖死，所以在入口截断。
# 线上现存最长正文约 3KB，256KB 足够覆盖正常的长文与 Word 粘贴。
MAX_HTML_CHARS = 256 * 1024

# 清洗结果缓存：同一篇正文每个请求都要重跑一遍 bleach + 属性改写，
# 而它是纯函数（正文 + 本站主机名 → HTML），结果按内容哈希复用。
# 缓存 1KB 以上的正文：低于 1KB 的单段短文重算 bleach 只要零点几毫秒，确实比查缓存便宜；
# 但 1KB–4KB 带几张图的段落实测重算要 1–3ms（还占着 GIL），而一次缓存读只要几十微秒。
# 缓存键每个只有几百字节到几 KB、TTL 与图片缓存同为 7 天，内存代价极小。
# 缓存值与 key 格式都没变，因此不需要改 CACHE_TAG。
CACHE_MIN_CHARS = 1024
# 和图片缓存同一个寿命：HTML 里引用的 /legacy/img/ 文件也活这么久，
# 两边漂移就会出现「页面还在、图已被清」的 404。
CACHE_SECONDS = CACHE_TTL_SECONDS
# 清洗逻辑一改就得让旧缓存失效，动逻辑时把这个 tag 一起改。
# 3：兜底图 URL 改成带签名的可重转格式，旧缓存的裸 token URL 需要重新渲染。
CACHE_TAG = "legacy-render-3"

# 超限截断的占位说明：静态文字，不经过任何解析。
_TRUNCATED_NOTE = '<p class="legacy-truncated">（正文过长，只显示前一部分）</p>'

# script / style / iframe 等整块删除：bleach 的 strip=True 只剥标签、保留文字，
# 脚本源码会被当成正文显示出来。
#
# 这里用「找开始标签 → 找对应的结束标签」的线性扫描，不用 `<(script).*?</\1>`
# 那种正则：正文里堆 N 个未闭合的开始标签时，正则每失败一次就扫到文末，
# 复杂度 O(N x 文长)（实测 275KB 要 21 秒，等于让一个匿名读者把单 worker 占住）。
_BLOCK_TAGS = (
    "script", "style", "iframe", "object", "embed",
    "video", "audio", "canvas", "svg", "noscript",
)
_BLOCK_START_RE = re.compile(
    r"<(" + "|".join(_BLOCK_TAGS) + r")\b",
    re.I,
)
_BLOCK_CLOSE_RES = {}


def _block_close_re(name):
    """</name ...> 的匹配器；按名字缓存，避免每个标签都重新编译。"""
    pattern = _BLOCK_CLOSE_RES.get(name)
    if pattern is None:
        pattern = re.compile(r"</%s\s*>" % name, re.I)
        _BLOCK_CLOSE_RES[name] = pattern
    return pattern


def _strip_blocks(text):
    """整块删掉 script/style/iframe 等；没闭合的开始标签只丢标签本身。"""
    out = []
    pos = 0
    while True:
        match = _BLOCK_START_RE.search(text, pos)
        if match is None:
            break
        out.append(text[pos:match.start()])
        closer = _block_close_re(match.group(1).lower()).search(text, match.end())
        if closer is None:
            # 没闭合：只丢掉这个开始标签，后面的文字让 bleach 去剥。
            pos = match.end()
        else:
            pos = closer.end()
    out.append(text[pos:])
    return "".join(out)


def _strip_comments(text):
    """线性删掉 <!-- -->；未闭合的注释直接丢弃到文末（宁可少显示）。"""
    out = []
    pos = 0
    while True:
        start = text.find("<!--", pos)
        if start < 0:
            break
        out.append(text[pos:start])
        end = text.find("-->", start + 4)
        pos = len(text) if end < 0 else end + 3
    out.append(text[pos:])
    return "".join(out)


_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*:", re.I)

#: 出现在 URL 里就一票否决的字符：引号与尖括号本身是「属性已经破了」的信号；
#: 反斜杠会被旧浏览器当成 /（'/\\evil.example/x.png' → '//evil.example/x.png'）；
#: 控制字符会被 urlsplit 悄悄吃掉，凭空造出协议相对地址。
_UNSAFE_CHARS = frozenset("\"'<>\\`")


def bare_host(netloc):
    """netloc → 可比对的主机名：去凭证、去端口、小写、去尾点、去 www. 前缀。"""
    host = (netloc or "").strip()
    if not host:
        return ""
    host = host.rsplit("@", 1)[-1]
    host = host.split(":")[0]
    host = host.strip().strip(".").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _unsafe_url(value):
    """这个值不适合塞进 src/href：见 _UNSAFE_CHARS 上面的说明。"""
    for ch in value:
        if ch in _UNSAFE_CHARS or ord(ch) < 32 or ord(ch) == 127:
            return True
    return False


def _path_of(parts):
    path = parts.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    if parts.query:
        path += "?" + parts.query
    return path


def _safe_path(path):
    """归一化之后的最后一道闸：必须是单个 / 开头的干净路径。

    绝对地址走 urlsplit 之后要重新过一遍：协议相对（//host/x）与反斜杠
    （/\\host/x）这两种写法在浏览器里都等于「去别的站取图」。
    """
    if not path or not path.startswith("/") or path.startswith("//"):
        return None
    if _unsafe_url(path):
        return None
    return path


def _same_origin_path(src, own_hosts):
    """返回站内路径；跨域或危险协议返回 None。

    主站编辑在正文里插图常常写成 http://<本站域名或 IP>/media/… 这样的
    绝对地址，浏览器打开时与相对地址等效。早先只认以 / 开头的写法，
    结果自己的图被当成外链拦掉（用户报的「外链图片未自动加载：8.153.145.175」），
    所以这里按主机名比对，同源就改写成路径。

    **先验原始值、再验归一化结果**：`http://<本站>/\\x.png` 与
    `http://<本站>/\\tx.png` 的 netloc 都是本站，但拼出来的路径会被浏览器
    解释成外站地址，只看 netloc 就漏了。
    """
    value = (src or "").strip()
    if not value or _unsafe_url(value):
        return None
    if value.startswith("//"):
        parts = urlsplit("http:" + value)
        if bare_host(parts.netloc) not in own_hosts:
            return None
        return _safe_path(_path_of(parts))
    if _SCHEME_RE.match(value):
        parts = urlsplit(value)
        if parts.scheme.lower() not in ("http", "https"):
            return None
        if bare_host(parts.netloc) not in own_hosts:
            return None
        return _safe_path(_path_of(parts))
    if value.startswith("/"):
        return _safe_path(value)
    return None


def _host_of(src):
    try:
        parts = urlsplit(src)
    except ValueError:
        return ""
    return bare_host(parts.netloc) or (parts.path or "")


def _attr(value):
    """写回属性值：解析器已经把实体还原成字符了，这里只做一次转义。"""
    return escape(value, quote=True)


def _tag(name, attrs):
    parts = ["<", name]
    for key, value in attrs:
        parts.append(' %s="%s"' % (key, _attr(value)))
    parts.append(">")
    return "".join(parts)


def _external_placeholder(src):
    unsafe = _unsafe_url(src)
    host = "无法识别的地址" if unsafe else (_host_of(src) or "外部站点")
    link = ""
    if not unsafe:
        link = (
            '<br><a href="' + _attr(src) + '" target="_blank" rel="nofollow noopener noreferrer">'
            "在新窗口查看（可能向该站暴露你的 IP 与访问时间）</a>"
        )
    return '<div class="legacy-extimg">外链图片未自动加载：' + escape(host) + link + "</div>"


def _display_image(attrs, path):
    """把 <img> 变成「旧浏览器按像素排版」的版本。

    旧浏览器（IE6 / IE8）拿到百分比宽度时算不出正确高度：图片会先按错误的
    比例排版，解码完之后也不重排（首帧被纵向拉长，拖窗口才回正）。所以不用
    浏览器缩放——服务端先把图等比缩到栏宽以内（CONTENT_MAX_WIDTH），再把
    真实像素写成 width/height 属性；页面里这张图在旧浏览器中一个 CSS 尺寸
    都没有，只能按属性的比例画，结果必然正确。

    现代浏览器照旧由 CSS 的 max-width: 100%; height: auto 处理窄窗口，
    另外用 srcset 指向原图，宽屏仍然拿原始分辨率（不会因为缩过而发糊）。
    作者自己写了 width 和 height 的，尊重作者，一个值都不改。
    """
    names = {name for name, _value in attrs}
    if "width" in names and "height" in names:
        return attrs
    scaled = scaled_url(path)
    if scaled is None:
        return attrs
    url, width, height = scaled
    out = [(name, url if name == "src" else value) for name, value in attrs]
    if url != path:
        size = intrinsic_size(path)
        if size:
            out.append(("srcset", "%s %dw" % (path, size[0])))
            out.append(("sizes", "(min-width: 1250px) 864px, 70vw"))
    if "width" not in names:
        out.append(("width", str(width)))
    if "height" not in names:
        out.append(("height", str(height)))
    return out


def _with_intrinsic_size(attrs, path):
    """兜底分支用：只补原始宽高，不做缩放（缩放在 scaled_fallback 里）。"""
    names = {name for name, _value in attrs}
    if "width" in names and "height" in names:
        return attrs
    size = intrinsic_size(path)
    if not size:
        return attrs
    width, height = size
    extra = []
    if "width" not in names:
        extra.append(("width", str(width)))
    if "height" not in names:
        extra.append(("height", str(height)))
    return attrs + extra


def _picture_with_fallback(path, attrs, fallback):
    """同源 WebP：原图放 <source>，JPEG 兜底放 <img>。

    现代浏览器挑 <source>，看到的是原图；IE 全系不认 <picture>/<source>，
    只渲染里面的 <img>，看到兜底图。不判 UA，也就不会让同一 URL 出现
    两份内容（缓存、Vary 都不用管）。
    """
    inner = [("src", fallback)] + [
        (name, value) for name, value in attrs if name != "src"
    ]
    return (
        '<picture><source type="%s" srcset="%s">%s</picture>'
        % (_attr(source_type(path)), _attr(path), _tag("img", inner))
    )


def _format_placeholder(path):
    name = path.split("?", 1)[0]
    ext = name.rsplit(".", 1)[-1].upper() if "." in name else ""
    link = ""
    if not _unsafe_url(path):
        link = (
            '<br><a href="' + _attr(path) + '" target="_blank" rel="nofollow noopener noreferrer">'
            "在新窗口打开原图（可以另存后用看图软件查看）</a>"
        )
    return (
        '<div class="legacy-extimg">'
        "这张图片是 " + escape(ext or "新") + " 格式，旧版浏览器无法直接显示。" + link + "</div>"
    )


def _missing_placeholder():
    """原图文件已不在 MEDIA_ROOT：给一句可读说明，不给破图标、也不链 404。"""
    # 用 span 而不是 div：这段会被塞进 <p> 里（正文图通常独占一段），
    # 块级 div 会提前闭合 <p>；span 由 CSS 的 display:block 负责观感。
    return '<span class="legacy-extimg">这张图片的原图已丢失，无法显示。</span>'


_IE3_FALLBACK_FORMATS = frozenset({"png", "bmp", "tiff"})


def _is_unsupported(path, ie3=False):
    # 按文件头判断实际格式：上传图常被改名（.jpg 里其实是 WebP），
    # 只看扩展名会让 IE 拿到解不了的图。读不到文件时 needs_fallback 会退回扩展名。
    if needs_fallback(path):
        return True
    return ie3 and detect_format(path) in _IE3_FALLBACK_FORMATS


class _ImageRewriter(HTMLParser):
    """找出所有 <img>，用解析出的属性生成替换文本；其它字节原样保留。

    只记「替换区间」而不是重建整篇文档：bleach 的输出已经清洗过，没必要
    再经历一次序列化（那会把 &nbsp; 之类的实体改成裸字符，凭空扩大 diff）。
    """

    def __init__(self, text, hosts, ie3=False):
        HTMLParser.__init__(self, convert_charrefs=True)
        self._text = text
        self._hosts = hosts
        self._ie3 = ie3
        self._line_starts = [0]
        for match in re.finditer("\n", text):
            self._line_starts.append(match.end())
        self.edits = []
        self.external = 0
        self.unsupported = 0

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
        raw = self.get_starttag_text()
        start = self._offset()
        if not raw or start is None:
            return
        if self._text[start:start + len(raw)] != raw:
            # 行/列换算与解析器对不上时宁可不动：改错位置比少改一张图危险得多。
            return
        replacement = self._replacement(attrs)
        if replacement is not None:
            self.edits.append((start, start + len(raw), replacement))

    def _replacement(self, attrs):
        kept = []
        seen = set()
        for name, value in attrs:
            key = (name or "").lower()
            if key not in IMAGE_ATTRS or key in seen:
                continue
            seen.add(key)
            kept.append((key, value or ""))
        src = ""
        for name, value in kept:
            if name == "src":
                src = value.strip()
                break
        if not src:
            return None
        path = _same_origin_path(src, self._hosts)
        if path is None:
            self.external += 1
            return _external_placeholder(src)
        # 先看文件在不在：缺文件时 scaled_url / fallback_url 都会返回空，
        # 旧代码于是原样留下 <img>，读者看到的是破图标。占位要在格式判断之前，
        # 否则「缺失的 SVG」会被误报成「格式不支持」。
        if not source_exists(path):
            return _missing_placeholder()
        if _is_unsupported(path, self._ie3):
            scaled = scaled_fallback(path)
            if scaled:
                url, width, height = scaled
                inner = [("src", url)] + [
                    (name, value) for name, value in kept
                    if name not in ("src", "width", "height")
                ] + [("width", str(width)), ("height", str(height))]
                return _picture_with_fallback(path, inner, url)
            fallback = fallback_url(path)
            if fallback:
                sized = _with_intrinsic_size(kept, path)
                return _picture_with_fallback(path, sized, fallback)
            self.unsupported += 1
            return _format_placeholder(path)
        sized = _display_image(kept, path)
        if sized == kept:
            # 没缩放、也没补尺寸：只把同源绝对地址改成相对，少一次 DNS。
            if path == src:
                return None
            return _tag("img", [(name, path if name == "src" else value) for name, value in kept])
        return _tag("img", sized)


def _rewrite_images(cleaned, hosts, ie3=False):
    # HTMLParser 只会从字面 <img（不分大小写）解析出 img 标签；bleach 输出里全是转义文本时
    # 没必要再起一趟解析器。用大小写不敏感的子串做超集预判，绝不会漏掉真正的标签。
    if "<img" not in cleaned.lower():
        return cleaned, 0, 0
    rewriter = _ImageRewriter(cleaned, hosts, ie3=ie3)
    try:
        with source_path_scope():
            rewriter.feed(cleaned)
            rewriter.close()
    except Exception:  # noqa: BLE001 - 解析器不该抛，抛了也绝不能把原图放出去
        return re.sub(r"<img\b[^>]*>", "", cleaned), 0, 0
    text = cleaned
    if rewriter.edits:
        # edits 是不重叠的标签区间；一次性正序拼接与逐条倒序切片结果完全相同，但只分配一次。
        parts = []
        pos = 0
        for start, end, replacement in sorted(rewriter.edits):
            parts.append(text[pos:start])
            parts.append(replacement)
            pos = end
        parts.append(text[pos:])
        text = "".join(parts)
    return text, rewriter.external, rewriter.unsupported


_LAYOUT_BLOCK_TAGS = frozenset((
    "p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6",
    "blockquote", "pre", "table", "thead", "tbody", "tfoot", "tr", "td",
    "th", "caption", "figure", "figcaption", "hr", "br",
))
_RETRO_MEDIA_RE = re.compile(
    r"<picture\b[^>]*>.*?</picture>|<img\b[^>]*>",
    re.I | re.S,
)
_TAG_NAME_RE = re.compile(r"/?\s*([a-zA-Z0-9]+)")


def _tag_name(raw):
    match = _TAG_NAME_RE.match(raw.strip())
    return match.group(1).lower() if match else ""


def _last_nonspace_before(text, end):
    """等价于 text[:end].rstrip() 后最后一个字符的下标；全空白返回 -1（零字符串切片）。"""
    pos = end - 1
    while pos >= 0 and text[pos].isspace():
        pos -= 1
    return pos


def _first_nonspace_after(text, start):
    """等价于 text[start:].lstrip() 后第一个字符的下标；全空白返回 len(text)（零切片）。"""
    pos = start
    n = len(text)
    while pos < n and text[pos].isspace():
        pos += 1
    return pos


def _retro_break_images(html):
    """retro 没有可用的 CSS 块级图片规则，用 <br> 把内联图片分行。

    只处理清洗后已经转义过的标签：属性里的 ``>`` 已是 ``&gt;``，
    所以按标签边界扫描是安全的。``<picture>`` 整体算一张图，不能把
    ``<br>`` 插进它内部（旧浏览器不认 picture，只渲染里面的 img）。
    """
    lowered = html.lower()
    if "<img" not in lowered and "<picture" not in lowered:
        return html
    edits = []
    for match in _RETRO_MEDIA_RE.finditer(html):
        start, end = match.span()
        # 旧实现每张图都复制 html[:start].rstrip() 与 html[end:].lstrip()，
        # K 张图就是 O(K×N) 的整串拷贝；这里只按下标回看相邻字符与邻近标签边界，
        # 相邻两次 media 匹配之间夹着前一张图自己的 '>'，切片互不相交，总复杂度 O(N)。
        break_before = False
        before_end = _last_nonspace_before(html, start) + 1  # before 去尾空白后的长度
        if before_end > 0:
            # 原逻辑 re.search(r"<([^>]*)>$", before)：before 已 rstrip，不会以 \n 结尾，
            # 所以 $ 只锚在末尾。注意 [^>]* 允许再含 '<'，而 re.search 从左往右找首个可匹配起点：
            # 因此匹配起点是「上一个 '>' 之后最左边的那个 '<'」，而不是最右边那个 '<'。
            inner_name = None
            if html[before_end - 1] == ">":
                gt_before = html.rfind(">", 0, before_end - 1)
                lt_before = html.find("<", gt_before + 1, before_end - 1)
                if lt_before != -1:
                    inner_name = _tag_name(html[lt_before + 1:before_end - 1])
            if inner_name is None:
                break_before = True
            else:
                break_before = inner_name not in _LAYOUT_BLOCK_TAGS
        break_after = False
        after_start = _first_nonspace_after(html, end)
        if after_start < len(html):
            # 原逻辑 re.match(r"<([^>]*)>", after)：以 '<' 开头且后面有 '>' 才匹配。
            first_name = None
            matched_after = False
            if html[after_start] == "<":
                gt_after = html.find(">", after_start + 1)
                if gt_after != -1:
                    matched_after = True
                    first_name = _tag_name(html[after_start + 1:gt_after])
            if not matched_after:
                break_after = True
            else:
                if first_name not in ("img", "picture"):
                    break_after = first_name not in _LAYOUT_BLOCK_TAGS
        if break_before:
            edits.append((start, start, "<br>"))
        if break_after:
            edits.append((end, end, "<br>"))
    if not edits:
        return html
    # 全部是互不重叠的点插入，正序拼接与旧版 sorted(..., reverse=True) 逐次切片完全等价。
    parts = []
    pos = 0
    for start, end, replacement in sorted(edits):
        parts.append(html[pos:start])
        parts.append(replacement)
        pos = end
    parts.append(html[pos:])
    return "".join(parts)


def _clip(text):
    """超过 MAX_HTML_CHARS 就在标签边界截断，返回 (截断后的文本, 是否截断)。"""
    if len(text) <= MAX_HTML_CHARS:
        return text, False
    cut = text.rfind("<", 0, MAX_HTML_CHARS)
    if cut <= 0:
        cut = MAX_HTML_CHARS
    return text[:cut], True


def _cache_key(text, hosts, ie3=False, retro=False):
    digest = hashlib.sha1(CACHE_TAG.encode("ascii"))
    digest.update(b"\x1d" + (b"ie3" if ie3 else b"std"))
    if retro:
        digest.update(b"+retro")
    for host in sorted(hosts):
        digest.update(b"\x1f")
        digest.update(host.encode("utf-8", "replace"))
    digest.update(b"\x1e")
    digest.update(text.encode("utf-8", "replace"))
    return "legacy:render:" + digest.hexdigest()


def _cached(key):
    try:
        return cache.get(key)
    except Exception:  # noqa: BLE001 - 缓存坏了最多是重算，不能把页面打 500
        return None


def _store(key, value):
    try:
        cache.set(key, value, CACHE_SECONDS)
    except Exception:  # noqa: BLE001
        pass


def sanitize_legacy_html(html, own_hosts=(), ie3=False, retro=False):
    """清洗正文，返回 (安全 HTML, 跨域图片张数, 格式不支持张数)。

    own_hosts 是本机认可的主机名集合（见 views._own_hosts），
    用来判断「本站的绝对地址」不是外链。
    """
    if not html:
        return "", 0, 0
    hosts = frozenset(bare_host(h) for h in own_hosts if h)
    text, truncated = _clip(html)
    key = None
    if len(text) >= CACHE_MIN_CHARS:
        key = _cache_key(text, hosts, ie3, retro)
        hit = _cached(key)
        if hit is not None:
            out, external, unsupported = hit
            if truncated:
                out = out + _TRUNCATED_NOTE
            return out, external, unsupported
    text = _strip_comments(text)
    text = _strip_blocks(text)
    cleaned = bleach.clean(
        text,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRS,
        protocols=ALLOWED_PROTOCOLS,
        strip=True,
        strip_comments=True,
    )
    out, external, unsupported = _rewrite_images(cleaned, hosts, ie3=ie3)
    if retro:
        out = _retro_break_images(out)
    if key is not None:
        _store(key, (out, external, unsupported))
    if truncated:
        out = out + _TRUNCATED_NOTE
    return out, external, unsupported
