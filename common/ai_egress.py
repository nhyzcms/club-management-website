"""Direct outbound requests to public AI provider addresses."""

import asyncio
import http.client
import ipaddress
import socket
import time
from urllib import error, parse, request


class ProviderAddressError(OSError):
    """The provider hostname could not be resolved to public addresses."""


def is_public_address(address):
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv6Address) and (ip.is_site_local or ip.scope_id):
        return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved)


def public_addresses(host, port):
    try:
        records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses = tuple(dict.fromkeys(info[4][0] for info in records))
        if addresses and all(is_public_address(address) for address in addresses):
            return addresses
    except (OSError, ValueError) as exc:
        raise ProviderAddressError("无法解析 AI 服务域名。") from exc
    raise ProviderAddressError("AI 服务地址必须解析到公网。")


def _connect_public(address, timeout, source_address=None):
    host, port = address
    deadline = time.monotonic() + timeout
    last_error = ProviderAddressError("无法连接 AI 服务。")
    for ip in public_addresses(host, port):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("AI 服务连接超时")
        try:
            return socket.create_connection((ip, port), remaining, source_address)
        except OSError as exc:
            last_error = exc
    raise last_error


class _PublicHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_public


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_public


class _PublicHTTPHandler(request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_PublicHTTPConnection, req)


class _PublicHTTPSHandler(request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PublicHTTPSConnection, req, context=self._context)


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_provider_request(req, *, timeout):
    parts = parse.urlsplit(req.full_url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        raise error.URLError("AI 服务地址无效。")
    req.remove_header("Host")
    req.remove_header("Proxy-authorization")
    opener = request.build_opener(
        request.ProxyHandler({}), _PublicHTTPHandler(), _PublicHTTPSHandler(), _NoRedirect(),
    )
    return opener.open(req, timeout=timeout)


def _set_provider_address(req, addresses):
    url = req.url
    req.headers.pop("Proxy-Authorization", None)
    req.headers["Host"] = url.netloc.decode("ascii")
    # HTTPX connects to the checked IP while HTTP Core validates TLS for the configured hostname.
    req.extensions["sni_hostname"] = url.raw_host.decode("ascii")
    req.url = url.copy_with(host=addresses[0])


def pin_provider_request(req):
    url = req.url
    addresses = public_addresses(url.raw_host.decode("ascii"), url.port or (443 if url.scheme == "https" else 80))
    _set_provider_address(req, addresses)


async def pin_provider_request_async(req):
    await asyncio.to_thread(pin_provider_request, req)
