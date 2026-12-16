"""受控的网页正文抓取（AI 审核 agent 的 ``fetch_page`` 工具）。

安全边界（站点上传/SSRF 事故后固化）：

- 只允许 ``http`` / ``https``；
- 目标主机名与每一跳重定向都做 DNS 解析 + 公网 IP 校验：回环 / 私网 /
  链路本地（含云元数据 169.254.169.254）/ CGNAT（含阿里云元数据 100.100.100.200）/
  保留地址一律拒绝；
- 只读 HTML / 纯文本，响应体上限 400 KiB，超时上限 10s；
- 正文提取走标准库 ``html.parser``（不引 readability / bs4），截断到 5000 字。

任何失败 raise ``FetchError``（中文结论，可直接回给模型）。
"""
from __future__ import annotations

import ipaddress
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

MAX_BYTES = 400 * 1024
MAX_CHARS = 5000
MAX_REDIRECTS = 3
DEFAULT_TIMEOUT = 10.0
USER_AGENT = "nhyz-review-agent/1.0 (+club website AI review)"

_BLOCKED_NETS = [
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
    ipaddress.ip_network("2001:db8::/32"),
]

_ALLOWED_CONTENT_TYPES = ("text/html", "application/xhtml+xml", "text/plain")


class FetchError(Exception):
    """网页抓取失败（中文、可回给模型让它换一个 URL 或直接提交判定）。"""


def _ip_is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
        or ip.is_reserved or ip.is_unspecified
    ):
        return False
    return not any(ip in net for net in _BLOCKED_NETS if ip.version == net.version)


def validate_url(url: str) -> urllib.parse.SplitResult:
    """校验 URL 的 scheme / 主机名 / 解析出的全部 IP 均为公网地址。"""
    raw = str(url or "").strip()
    if not raw:
        raise FetchError("URL 不能为空")
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme not in ("http", "https"):
        raise FetchError("只允许抓取 http / https 网页")
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise FetchError("URL 缺少主机名")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise FetchError("不能抓取本机 / 内网地址")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        ipaddress.ip_address(host)
        hosts = [(socket.AF_INET6 if ":" in host else socket.AF_INET, host)]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise FetchError(f"域名解析失败：{host}") from exc
        hosts = [(info[0], info[4][0]) for info in infos]
    if not hosts:
        raise FetchError(f"域名解析失败：{host}")
    for _family, ip_text in hosts:
        try:
            ip = ipaddress.ip_address(str(ip_text).split("%")[0])
        except ValueError as exc:
            raise FetchError("域名解析结果异常") from exc
        if not _ip_is_public(ip):
            raise FetchError("目标地址不是公网地址，已拒绝抓取")
    return parts


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _TextExtractor(HTMLParser):
    _SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "iframe", "canvas"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._title_parts: list[str] = []
        self._text_parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        lowered = tag.lower()
        if lowered == "title":
            self._in_title = True
        elif lowered in self._SKIP_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag):
        lowered = tag.lower()
        if lowered == "title":
            self._in_title = False
        elif lowered in self._SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data):
        if self._in_title:
            self._title_parts.append(data)
        elif self._skip_depth == 0 and data.strip():
            self._text_parts.append(data)

    @property
    def title(self) -> str:
        return " ".join("".join(self._title_parts).split())

    @property
    def text(self) -> str:
        return " ".join(" ".join(self._text_parts).split())


def extract_text(html: str) -> tuple[str, str]:
    parser = _TextExtractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001 —— 残缺 HTML 也要尽量给正文
        pass
    return parser.title[:200], parser.text[:MAX_CHARS]


def _decode(raw: bytes, content_type: str = "") -> str:
    encodings: list[str] = []
    match = re.search(r"charset=([A-Za-z0-9_\-]+)", content_type or "", re.I)
    if match:
        encodings.append(match.group(1))
    meta = re.search(rb"charset=[\"']?([A-Za-z0-9_\-]+)", raw[:2048], re.I)
    if meta:
        encodings.append(meta.group(1).decode("ascii", "ignore"))
    encodings += ["utf-8", "gb18030"]
    for encoding in encodings:
        try:
            return raw.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "replace")


def fetch_page(url: str, *, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """抓取一个公开网页并提取正文文本。

    返回 ``{"url", "final_url", "title", "text"}``；失败 raise FetchError。
    """
    validate_url(url)
    timeout = max(3.0, min(float(timeout or DEFAULT_TIMEOUT), 15.0))
    opener = urllib.request.build_opener(_SafeRedirectHandler)
    request = urllib.request.Request(
        str(url).strip(), headers={"User-Agent": USER_AGENT, "Accept": "text/html,text/plain;q=0.9,*/*;q=0.1"},
    )
    try:
        with opener.open(request, timeout=timeout) as resp:
            content_type = str(resp.headers.get("Content-Type") or "").lower()
            if content_type and not content_type.startswith(_ALLOWED_CONTENT_TYPES):
                raise FetchError("只能读取 HTML / 纯文本网页")
            raw = resp.read(MAX_BYTES + 1)
            final_url = resp.geturl()
    except FetchError:
        raise
    except urllib.error.HTTPError as exc:
        raise FetchError(f"网页返回 HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise FetchError(f"网页抓取失败（{type(exc).__name__}）") from exc
    raw = raw[:MAX_BYTES]
    decoded = _decode(raw, content_type)
    if "html" in content_type or decoded.lstrip().lower().startswith(("<!doctype html", "<html")):
        title, text = extract_text(decoded)
    else:
        title, text = "", " ".join(decoded.split())[:MAX_CHARS]
    if not text.strip():
        raise FetchError("网页没有可读正文（可能需要 JavaScript 渲染）")
    return {"url": str(url).strip(), "final_url": final_url, "title": title, "text": text}
