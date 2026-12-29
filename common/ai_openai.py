"""OpenAI 兼容协议客户端（零依赖 urllib）。

从 ``events/modules/postcard/ai.py`` 抽出的**协议层**：只负责
``{base_url}/chat/completions`` 与 ``/models`` 的请求 / 响应形状，不含任何
业务 prompt，也不 import 任何模块。点歌台用它，明信片那边暂不迁移。

约定（沿用 postcard 的实测结论）：

- 只走标准库：2C2G 服务器不为一次 JSON 调用引入 SDK；
- 单次调用有硬超时，绝不挂起 worker；
- 错误只抛 ``AIClientError`` / ``AIModelsError``，消息面向日志或管理员，
  **绝不回显 api_key**；
- ``api_key`` 允许为空（部分 OpenAI 兼容服务免鉴权）；
- ``extra_headers`` 供服务商专属头（x-api-key / x-opencode-session 等）。
"""
from __future__ import annotations

import ipaddress
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from common.api_errors import PublicError, PublicValueError
from common.ai_egress import is_public_address, open_provider_request

#: `/models` 响应读取上限（防异常大响应吃内存）。
MODELS_MAX_BYTES = 512 * 1024
CHAT_MAX_BYTES = 512 * 1024
CHAT_TOO_LARGE = "模型响应过大"
MODELS_LIMIT = 300
#: 合法模型 ID：字母数字开头，含 . _ : / @ + -（兼容 openai/xxx、厂商前缀）。
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,127}$")


class AIClientError(Exception):
    """单次调用失败（网络 / 超时 / 响应形状 / JSON 解析）。

    ``retryable`` 为 False 时（4xx 鉴权 / 参数错误等）调用方不应重试，
    避免 3 次无效请求把失败窗口拉长。
    """

    def __init__(self, message: str, *, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


class AIModelsError(PublicError):
    """拉取服务商模型列表失败；公开文案是可直接展示的中文结论。"""

    code = "ai_models_unavailable"


class InvalidProviderURL(PublicValueError):
    code = "invalid_base_url"


HEADER_MASK = "••••"


def mask_headers(headers) -> dict:
    sensitive = ("authorization", "api-key", "api_key", "token", "secret", "cookie")
    return {
        str(key): HEADER_MASK if any(hint in str(key).lower() for hint in sensitive) else str(value)
        for key, value in (headers or {}).items() if str(key or "").strip()
    }


def restore_masked_headers(headers, saved) -> dict:
    previous = {str(key).strip().lower(): str(value) for key, value in (saved or {}).items()}
    return {
        key: previous[key.lower()] if value == HEADER_MASK else value
        for name, value in headers.items()
        if (key := str(name).strip()) and (value != HEADER_MASK or key.lower() in previous)
    }


def validate_base_url(raw: str) -> str:
    """校验 AI Base URL，挡住明显的内网 / 本机地址（SSRF 防护）。

    只检查字面主机名，不做 DNS 解析：避免保存配置时依赖服务器出网 / DNS，
    也避免测试环境使用不可解析域名时误伤。字面 IP 的私网、回环、链路本地、
    保留地址以及 ``localhost`` / ``*.local`` 会被拒绝。
    """
    value = str(raw or "").strip()
    if not value:
        return ""
    try:
        parts = urllib.parse.urlsplit(value)
    except ValueError as exc:
        raise InvalidProviderURL("Base URL 格式不正确") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise InvalidProviderURL("Base URL 必须是 http(s) 地址")
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise InvalidProviderURL("Base URL 不能包含凭证、查询参数或片段")
    try:
        port = parts.port
    except ValueError as exc:
        raise InvalidProviderURL("Base URL 端口无效") from exc
    if port == 0:
        raise InvalidProviderURL("Base URL 端口无效")
    host = parts.hostname.lower().rstrip(".")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise InvalidProviderURL("Base URL 不能指向本机或内网地址")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return value
    if not is_public_address(ip):
        raise InvalidProviderURL("Base URL 不能指向内网 / 本机地址")
    return value


def request_headers(cfg) -> dict:
    """所有出站请求的公共头真源（对话 / 模型列表 / 测试连接共用）。"""
    headers = {"Content-Type": "application/json"}
    api_key = str(getattr(cfg, "api_key", "") or "")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    for key, value in (getattr(cfg, "extra_headers", None) or {}).items():
        if isinstance(key, str) and isinstance(value, str) and key.strip():
            headers[key.strip()] = value
    return headers


def with_prefix(cfg, messages: list) -> list:
    """把「前置提示词」并入第一条 system 消息（单点注入，防各 prompt 漏改）。"""
    prefix = str(getattr(cfg, "prompt_prefix", "") or "").strip()
    if not prefix:
        return messages
    if messages and messages[0].get("role") == "system" and isinstance(messages[0].get("content"), str):
        first = messages[0]
        return [
            {"role": "system", "content": f"{prefix}\n\n{first['content']}"},
            *messages[1:],
        ]
    return [{"role": "system", "content": prefix}, *messages]


def temperature(cfg) -> float:
    """采样温度 0–2；越界 / 脏值回落 0（审核判定要口径稳定）。"""
    try:
        value = float(getattr(cfg, "temperature", 0) or 0)
    except (TypeError, ValueError):
        return 0.0
    return min(2.0, max(0.0, value))


def chat(cfg, messages: list, max_tokens: int | None = None) -> str:
    """单次对话调用，返回模型回复正文。任何失败 raise AIClientError。"""
    try:
        base = validate_base_url(str(getattr(cfg, "base_url", "") or "")).rstrip("/")
    except InvalidProviderURL as exc:
        raise AIClientError(f"config: {exc.public_message}", retryable=False) from exc
    if not base:
        raise AIClientError("config: base_url empty")
    model = str(getattr(cfg, "model", "") or "").strip()
    if not model:
        raise AIClientError("config: model empty")

    payload = {
        "model": model,
        "messages": with_prefix(cfg, messages),
        "temperature": temperature(cfg),
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens
    request = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers=request_headers(cfg),
        method="POST",
    )
    try:
        with open_provider_request(
            request, timeout=int(getattr(cfg, "timeout_seconds", 20) or 20)
        ) as resp:
            body = read_chat_response(resp)
    except urllib.error.HTTPError as exc:
        retryable = exc.code in (408, 425, 429) or 500 <= exc.code < 600
        raise AIClientError(http_error_text(exc.code), retryable=retryable) from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise AIClientError(f"network: {type(exc).__name__}") from exc
    try:
        text = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise AIClientError("response: unexpected shape") from exc
    if not isinstance(text, str) or not text.strip():
        raise AIClientError("response: empty content")
    return text


def http_error_text(code: int) -> str:
    """把厂商 HTTP 状态码收敛成一句可操作的中文（不回显响应体）。"""
    if code in (401, 403):
        return "鉴权失败：API Key 无效或没有该模型的权限"
    if code == 400:
        return "请求被拒绝（HTTP 400）：请检查请求头、模型 ID 是否被服务商支持"
    if code == 404:
        return "接口不存在：请检查 Base URL 是否包含 /v1"
    if code == 429:
        return "被上游限流：请稍后重试或检查额度"
    if 300 <= code < 400:
        return "AI 服务返回跳转，请填写最终服务地址"
    if 500 <= code < 600:
        return f"上游服务错误（HTTP {code}），请稍后重试"
    return f"请求被拒绝（HTTP {code}）"


def list_models(cfg) -> list[str]:
    """拉取服务商模型列表（``GET {base_url}/models``）。失败 raise AIModelsError。"""
    try:
        base = validate_base_url(str(getattr(cfg, "base_url", "") or "")).rstrip("/")
    except InvalidProviderURL as exc:
        raise AIModelsError(exc.public_message) from exc
    if not base:
        raise AIModelsError("请先填写 Base URL")
    headers = request_headers(cfg)
    headers["Accept"] = "application/json"
    timeout = max(5, min(int(getattr(cfg, "timeout_seconds", 20) or 20), 120))
    request = urllib.request.Request(base + "/models", headers=headers, method="GET")
    try:
        with open_provider_request(request, timeout=timeout) as resp:
            raw = resp.read(MODELS_MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise AIModelsError("该服务没有 /models 接口（HTTP 404）：请手动填写模型 ID") from exc
        raise AIModelsError(http_error_text(exc.code)) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AIModelsError(f"无法连接服务（{type(exc).__name__}）：请检查 Base URL 与服务器出网") from exc
    if len(raw) > MODELS_MAX_BYTES:
        raise AIModelsError("模型列表响应过大，已放弃解析")
    try:
        body = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise AIModelsError("服务返回的不是 JSON：Base URL 可能填错了") from exc

    items = body.get("data") if isinstance(body, dict) else body
    if not isinstance(items, list):
        items = body.get("models") if isinstance(body, dict) else None
    models: list[str] = []
    seen: set[str] = set()
    for item in items if isinstance(items, list) else []:
        item_type = ""
        if isinstance(item, dict):
            model_id = item.get("id")
            item_type = str(item.get("type") or "").strip().lower()
        else:
            model_id = item
        if not isinstance(model_id, str):
            continue
        model_id = model_id.strip()
        # 只排掉明确的非对话类型；不认识的 type（language/text 等）照常保留。
        if item_type and (
            item_type in {"embedding", "image", "audio", "video", "rerank"}
            or "embed" in item_type
        ):
            continue
        if not item_type and "embedding" in model_id.lower():
            continue
        if model_id in seen or not MODEL_ID_RE.match(model_id):
            continue
        seen.add(model_id)
        models.append(model_id)
        if len(models) >= MODELS_LIMIT:
            break
    if not models:
        raise AIModelsError("服务没有返回可用模型（/models 为空或结构不认识）：请手动填写模型 ID")
    return models


def read_chat_response(response):
    raw = response.read(CHAT_MAX_BYTES + 1)
    if len(raw) > CHAT_MAX_BYTES:
        raise AIClientError(CHAT_TOO_LARGE, retryable=False)
    return json.loads(raw.decode("utf-8", "replace"))


def test_connection(cfg) -> dict:
    """发一次最小对话请求，验证 URL / Key / 模型。返回 {ok, ...}，绝不回显 key。"""
    import time

    try:
        base = validate_base_url(str(getattr(cfg, "base_url", "") or "")).rstrip("/")
    except InvalidProviderURL as exc:
        return exc.payload(message_key="error", ok=False)
    model = str(getattr(cfg, "model", "") or "").strip()
    payload = {
        "model": model,
        "messages": with_prefix(cfg, [{"role": "user", "content": "只回复两个字：正常"}]),
        "max_tokens": 64,
        "temperature": temperature(cfg),
    }
    request = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers=request_headers(cfg),
        method="POST",
    )
    started = time.monotonic()
    try:
        with open_provider_request(
            request, timeout=max(5, min(int(getattr(cfg, "timeout_seconds", 20) or 20), 120))
        ) as resp:
            body = read_chat_response(resp)
        text = body["choices"][0]["message"]["content"]
        return {
            "ok": True,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "model": model,
            "reply": str(text or "").strip()[:120],
        }
    except AIClientError:
        return {"ok": False, "error": CHAT_TOO_LARGE}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": http_error_text(exc.code)}
    except (urllib.error.URLError, TimeoutError, OSError):
        return {"ok": False, "error": "网络不可达或超时：请检查 Base URL 与服务器出网"}
    except (KeyError, IndexError, TypeError, ValueError):
        return {"ok": False, "error": "响应不是 OpenAI 兼容格式（缺 choices[0].message.content）"}


# ---------------------------------------------------------------------------
# OpenCode-GO 专属请求头（2026-12 实测：缺 x-opencode-session 会 400）
# ---------------------------------------------------------------------------

OPENCODE_HOST = "opencode.ai"
OPENCODE_DEFAULT_HEADERS = {
    "User-Agent": "nhyz-song-review/1.0",
    "x-opencode-client": "nhyz-song-review",
    "x-opencode-session": "nhyz-song-review",
}


def is_opencode_base(base_url: str) -> bool:
    return OPENCODE_HOST in str(base_url or "").lower()


def missing_opencode_headers(extra_headers) -> list[str]:
    """返回缺失的 OpenCode 必需头（大小写不敏感）；非 OpenCode 地址返回空。"""
    headers = {
        str(key).strip().lower(): str(value)
        for key, value in (extra_headers or {}).items()
        if str(key or "").strip()
    }
    return [
        key for key in OPENCODE_DEFAULT_HEADERS
        if not headers.get(key.lower())
    ]


def with_opencode_headers(extra_headers) -> dict:
    """只补缺失的 OpenCode 头，不覆盖用户已填的值。"""
    merged = dict(extra_headers or {})
    existing = {str(key).strip().lower() for key in merged if str(key or "").strip()}
    for key, value in OPENCODE_DEFAULT_HEADERS.items():
        if key.lower() not in existing:
            merged[key] = value
    return merged
