"""AI 审核 agent 的联网搜索：服务商预设 + 统一结果格式（零第三方 SDK）。

与 ``common/ai_openai.py`` 同一条底线：走标准库 ``urllib``，不为一次 HTTP
调用引入 SDK；只保留能验证的协议形状。

预设（2026-12 在阿里云 cn-shanghai 生产容器实测出网可达）：

- ``bocha``   博查 Web Search API —— ``POST https://api.bochaai.com/v1/web-search``，
  ``Authorization: Bearer <key>``，响应读 ``data.webPages.value[]``；
- ``deepseek`` DeepSeek Search API（自研搜索引擎）—— ``POST https://api.deepseek.com/v1/tools/search``，
  ``Authorization: Bearer <DeepSeek API Key>``，响应读 ``results[]``（优先取长摘要 ``summary``）；
  按成功请求计费（5 元/千次），与对话内 ``deepseek_web_search`` 服务端工具不是一回事：
  独立接口不限模型，结果能进本地 trace 与「不可信外部内容」包装；
- ``tavily``  Tavily Search API —— ``POST https://api.tavily.com/search``，
  ``Authorization: Bearer <key>``，响应读 ``results[]``；
- ``serper``  Serper（Google SERP）—— ``POST https://google.serper.dev/search``，
  ``X-API-KEY: <key>``，响应读 ``organic[]``；
- ``searxng`` 自建 SearXNG —— ``GET {base_url}/search?q=...&format=json``，
  响应读 ``results[]``（实例须在 settings.yml 开 json format）。

未设预设的说明：

- Bing Search API 已于 2025-08-11 退役（微软官方生命周期公告），不再设预设；
- Brave / DuckDuckGo / Google 直连在生产出网实测不可达，不设预设。

所有错误只抛 ``SearchError``（中文结论，不回显 api_key）。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
import json
import urllib.error
import urllib.parse
import urllib.request

#: 单次搜索最多返回条数上限（防模型一次要 50 条把上下文打爆）。
MAX_RESULTS_CAP = 10
#: 管理端「测试搜索」固定查询词（走真实搜索路径，不写死结果）。
TEST_QUERY = "上海天气"
#: 摘要长度上限（面向模型的证据片段，够判断即可）。
SNIPPET_MAX = 500
TITLE_MAX = 200
URL_MAX = 500


class SearchError(Exception):
    """联网搜索失败；``str(exc)`` 是可直接展示的中文结论。"""


#: 预设注册表：key → 元信息。``needs_key`` 为 False 的（searxng）只需 base_url。
SEARCH_PRESETS: dict[str, dict] = {
    "bocha": {
        "label": "博查 Bocha",
        "base_url": "https://api.bochaai.com/v1/web-search",
        "needs_key": True,
        "needs_base_url": False,
    },
    "deepseek": {
        "label": "DeepSeek（联网搜索）",
        "base_url": "https://api.deepseek.com/v1/tools/search",
        "needs_key": True,
        "needs_base_url": False,
    },
    "tavily": {
        "label": "Tavily",
        "base_url": "https://api.tavily.com/search",
        "needs_key": True,
        "needs_base_url": False,
    },
    "serper": {
        "label": "Serper (Google)",
        "base_url": "https://google.serper.dev/search",
        "needs_key": True,
        "needs_base_url": False,
    },
    "searxng": {
        "label": "SearXNG（自建）",
        "base_url": "",
        "needs_key": False,
        "needs_base_url": True,
    },
}

#: Django model choices / 管理端下拉共用（顺序即展示顺序）。
SEARCH_PROVIDER_CHOICES: list[tuple[str, str]] = [
    (key, str(item["label"])) for key, item in SEARCH_PRESETS.items()
]


def normalize_provider(value) -> str:
    key = str(value or "").strip().lower()
    return key if key in SEARCH_PRESETS else ""


def is_ready(provider, api_key: str = "", base_url: str = "") -> bool:
    """这套搜索配置是否能发起调用（未配置 = 审核 agent 不挂联网搜索工具）。"""
    key = normalize_provider(provider)
    if not key:
        return False
    preset = SEARCH_PRESETS[key]
    if preset["needs_key"] and not str(api_key or "").strip():
        return False
    if preset["needs_base_url"] and not str(base_url or "").strip():
        return False
    return True


def _clip(value, limit: int) -> str:
    text = str(value or "").strip()
    return text[:limit]


def _clean_results(items: list) -> list[dict]:
    results: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        url = _clip(item.get("url") or item.get("link"), URL_MAX)
        if not url or url in seen:
            continue
        seen.add(url)
        results.append({
            "title": _clip(item.get("title") or item.get("name"), TITLE_MAX),
            "url": url,
            "snippet": _clip(
                item.get("snippet") or item.get("summary") or item.get("content"), SNIPPET_MAX,
            ),
        })
    return results


def _http_error_text(code: int, provider: str) -> str:
    if code in (401, 403):
        return f"{provider} 鉴权失败：API Key 无效或额度不足"
    if code == 402:
        return f"{provider} 账户余额不足，请充值后重试"
    if code == 404:
        return f"{provider} 接口不存在：请检查搜索 Base URL"
    if code == 429:
        return f"{provider} 被上游限流：请稍后重试"
    if 500 <= code < 600:
        return f"{provider} 服务暂时不可用（HTTP {code}）"
    return f"{provider} 请求被拒绝（HTTP {code}）"


def _request_json(
    url: str, *, data: dict | None = None, headers: dict | None = None,
    timeout: float = 12.0,
) -> dict:
    body = json.dumps(data).encode("utf-8") if data is not None else None
    request = urllib.request.Request(
        url, data=body, method="POST" if data is not None else "GET",
        headers={"Content-Type": "application/json", "Accept": "application/json", **(headers or {})},
    )
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        raw = resp.read(1024 * 1024)  # 1 MiB 足够；异常大响应放弃
    try:
        parsed = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise SearchError("搜索服务返回的不是 JSON") from exc
    if not isinstance(parsed, dict):
        raise SearchError("搜索服务返回结构不认识")
    return parsed


class SearchProvider(ABC):
    """一个搜索服务商的适配器基类：同一结果格式，各自实现请求与解析。"""

    key: str = ""

    @abstractmethod
    def run(
        self, query: str, api_key: str, base_url: str, timeout: float, count: int,
    ) -> list[dict]:
        raise NotImplementedError


class BochaProvider(SearchProvider):
    key = "bocha"

    def run(self, query, api_key, base_url, timeout, count):
        url = base_url or SEARCH_PRESETS[self.key]["base_url"]
        payload = _request_json(
            url,
            data={"query": query, "summary": True, "count": count, "freshness": "noLimit"},
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )
        code = payload.get("code")
        if code not in (None, 200, 0, "200"):
            raise SearchError(f"博查返回错误（code={code}）：{str(payload.get('msg') or '')[:80]}")
        data = payload.get("data")
        web_pages = (data.get("webPages") if isinstance(data, dict) else None) or {}
        value = web_pages.get("value") if isinstance(web_pages, dict) else None
        return _clean_results(value if isinstance(value, list) else [])


class DeepseekProvider(SearchProvider):
    key = "deepseek"

    def run(self, query, api_key, base_url, timeout, count):
        url = base_url or SEARCH_PRESETS[self.key]["base_url"]
        payload = _request_json(
            url,
            data={"query": query, "count": count},
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )
        results = payload.get("results")
        if not isinstance(results, list):
            return []
        # DeepSeek 的 summary 是给模型读的长摘要（约 600–800 字），snippet 只有 100–200 字；
        # 统一结果格式只有 snippet 字段，优先用 summary（_clean_results 再截到 SNIPPET_MAX）。
        items = [
            {**item, "snippet": item.get("summary") or item.get("snippet") or item.get("content")}
            for item in results if isinstance(item, dict)
        ]
        return _clean_results(items)


class TavilyProvider(SearchProvider):
    key = "tavily"

    def run(self, query, api_key, base_url, timeout, count):
        url = base_url or SEARCH_PRESETS[self.key]["base_url"]
        payload = _request_json(
            url,
            data={"query": query, "max_results": count, "search_depth": "basic"},
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )
        results = payload.get("results")
        return _clean_results(results if isinstance(results, list) else [])


class SerperProvider(SearchProvider):
    key = "serper"

    def run(self, query, api_key, base_url, timeout, count):
        url = base_url or SEARCH_PRESETS[self.key]["base_url"]
        payload = _request_json(
            url,
            data={"q": query, "num": count},
            headers={"X-API-KEY": api_key},
            timeout=timeout,
        )
        organic = payload.get("organic")
        return _clean_results(organic if isinstance(organic, list) else [])


class SearxngProvider(SearchProvider):
    key = "searxng"

    def run(self, query, api_key, base_url, timeout, count):
        base = str(base_url or "").strip().rstrip("/")
        if not base:
            raise SearchError("SearXNG 需要填写实例 Base URL")
        qs = urllib.parse.urlencode({"q": query, "format": "json"})
        payload = _request_json(f"{base}/search?{qs}", timeout=timeout)
        results = payload.get("results")
        cleaned = _clean_results(results if isinstance(results, list) else [])
        return cleaned[:count]


SEARCH_PROVIDERS: dict[str, SearchProvider] = {
    provider.key: provider
    for provider in (
        BochaProvider(), DeepseekProvider(), TavilyProvider(), SerperProvider(), SearxngProvider(),
    )
}


def search(
    query: str, *, provider: str, api_key: str = "", base_url: str = "",
    timeout: float = 12.0, max_results: int = 5,
) -> list[dict]:
    """按预设发起一次网页搜索，返回 ``[{title, url, snippet}]``。

    任何失败 raise ``SearchError``（中文、不回显密钥）。结果可能为空列表。
    """
    text = str(query or "").strip()
    if not text:
        raise SearchError("搜索关键词不能为空")
    if len(text) > 300:
        text = text[:300]
    key = normalize_provider(provider)
    if not key:
        raise SearchError("未选择有效的搜索服务预设")
    preset = SEARCH_PRESETS[key]
    if preset["needs_key"] and not str(api_key or "").strip():
        raise SearchError("尚未填写搜索服务 API Key")
    if preset["needs_base_url"] and not str(base_url or "").strip():
        raise SearchError("SearXNG 需要填写实例 Base URL")
    try:
        count = max(1, min(int(max_results or 5), MAX_RESULTS_CAP))
    except (TypeError, ValueError):
        count = 5
    try:
        results = SEARCH_PROVIDERS[key].run(
            text, str(api_key or "").strip(),
            str(base_url or "").strip(), timeout, count,
        )
    except SearchError:
        raise
    except urllib.error.HTTPError as exc:
        raise SearchError(_http_error_text(exc.code, str(preset["label"]))) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SearchError(f"{preset['label']} 网络不可达或超时（{type(exc).__name__}）") from exc
    return results[:count]


def test_connection(cfg) -> dict:
    """用配置里的搜索参数发一次真实查询，验证联通（管理端「测试搜索」）。

    返回 ``{ok, latency_ms, count, sample_title}`` 或 ``{ok: False, error}``；
    错误是可直接展示的中文结论，**绝不回显 API Key**。
    """
    import time

    provider = normalize_provider(getattr(cfg, "search_provider", ""))
    api_key = str(getattr(cfg, "search_api_key", "") or "").strip()
    base_url = str(getattr(cfg, "search_base_url", "") or "").strip()
    if not provider:
        return {"ok": False, "error": "未启用联网搜索：请先选择搜索服务预设"}
    preset = SEARCH_PRESETS[provider]
    if preset["needs_key"] and not api_key:
        return {"ok": False, "error": f"{preset['label']} 需要填写搜索 API Key"}
    if preset["needs_base_url"] and not base_url:
        return {"ok": False, "error": f"{preset['label']} 需要填写实例 Base URL"}
    try:
        count = max(1, min(int(getattr(cfg, "search_max_results", 5) or 5), MAX_RESULTS_CAP))
    except (TypeError, ValueError):
        count = 5
    try:
        timeout = float(getattr(cfg, "timeout_seconds", 20) or 20)
    except (TypeError, ValueError):
        timeout = 20.0
    timeout = max(5.0, min(timeout, 15.0))
    started = time.monotonic()
    try:
        results = search(
            TEST_QUERY, provider=provider, api_key=api_key, base_url=base_url,
            timeout=timeout, max_results=count,
        )
    except SearchError as exc:
        return {"ok": False, "error": str(exc)}
    latency_ms = int((time.monotonic() - started) * 1000)
    if not results:
        return {
            "ok": False,
            "latency_ms": latency_ms,
            "error": f"{preset['label']} 已联通但没有返回任何结果（可能实例引擎不可用或额度异常）",
        }
    return {
        "ok": True,
        "latency_ms": latency_ms,
        "count": len(results),
        "sample_title": _clip(results[0].get("title"), 120),
    }
