"""通用 AI agent 组件测试：搜索预设 / 网页抓取 / 队列 / LangGraph 运行器。"""
from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, TestCase

from common import ai_agent, ai_egress, ai_openai, ai_queue, ai_search, ai_web


class _FakeResp:
    def __init__(self, body):
        self._raw = body if isinstance(body, bytes) else json.dumps(body).encode()

    def read(self, *args):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class AISearchPresetTests(SimpleTestCase):
    def _urlopen(self, body):
        return mock.patch(
            "common.ai_search.urllib.request.urlopen", return_value=_FakeResp(body),
        )

    def test_is_ready_rules(self):
        self.assertFalse(ai_search.is_ready(""))
        self.assertFalse(ai_search.is_ready("bogus"))
        self.assertFalse(ai_search.is_ready("bocha", api_key=""))
        self.assertTrue(ai_search.is_ready("bocha", api_key="k"))
        self.assertFalse(ai_search.is_ready("deepseek", api_key=""))
        self.assertTrue(ai_search.is_ready("deepseek", api_key="k"))
        self.assertFalse(ai_search.is_ready("searxng"))
        self.assertTrue(ai_search.is_ready("searxng", base_url="https://s.example"))

    def test_bocha_request_and_parse(self):
        body = {"code": 200, "data": {"webPages": {"value": [
            {"name": "标题A", "url": "https://a.example/1", "summary": "摘要A"},
        ]}}}
        with self._urlopen(body) as urlopen:
            results = ai_search.search(
                "某歌曲", provider="bocha", api_key="bk", max_results=5,
            )
        self.assertEqual(results, [{"title": "标题A", "url": "https://a.example/1", "snippet": "摘要A"}])
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.bochaai.com/v1/web-search")
        self.assertEqual(request.get_header("Authorization"), "Bearer bk")
        payload = json.loads(request.data)
        self.assertEqual(payload["query"], "某歌曲")
        self.assertEqual(payload["count"], 5)

    def test_deepseek_request_and_parse(self):
        body = {"results": [
            {
                "title": "歌曲背景", "url": "https://ds.example/1",
                "snippet": "短摘要", "summary": "长摘要：歌手资料与争议",
            },
            {"title": "无摘要", "url": "https://ds.example/2", "snippet": "仅有短摘要"},
            {"title": "缺链接", "url": "", "snippet": "忽略"},
        ]}
        with self._urlopen(body) as urlopen:
            results = ai_search.search(
                "某歌曲 争议", provider="deepseek", api_key="dk", max_results=3,
            )
        self.assertEqual(results, [
            {"title": "歌曲背景", "url": "https://ds.example/1", "snippet": "长摘要：歌手资料与争议"},
            {"title": "无摘要", "url": "https://ds.example/2", "snippet": "仅有短摘要"},
        ])
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.deepseek.com/v1/tools/search")
        self.assertEqual(request.get_header("Authorization"), "Bearer dk")
        self.assertEqual(request.get_method(), "POST")
        payload = json.loads(request.data)
        self.assertEqual(payload["query"], "某歌曲 争议")
        self.assertEqual(payload["count"], 3)

    def test_tavily_request_and_parse(self):
        body = {"results": [{"title": "T", "url": "https://t.example", "content": "C"}]}
        with self._urlopen(body) as urlopen:
            results = ai_search.search("q", provider="tavily", api_key="tk", max_results=3)
        self.assertEqual(results[0]["url"], "https://t.example")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.tavily.com/search")
        self.assertEqual(request.get_header("Authorization"), "Bearer tk")
        self.assertEqual(json.loads(request.data)["max_results"], 3)

    def test_serper_request_and_parse(self):
        body = {"organic": [{"title": "S", "link": "https://s.example", "snippet": "SN"}]}
        with self._urlopen(body) as urlopen:
            results = ai_search.search("q", provider="serper", api_key="sk", max_results=2)
        self.assertEqual(results[0]["title"], "S")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://google.serper.dev/search")
        self.assertEqual(request.get_header("X-api-key"), "sk")
        self.assertEqual(json.loads(request.data)["num"], 2)

    def test_searxng_uses_custom_base_and_query(self):
        body = {"results": [{"title": "X", "url": "https://x.example", "content": "CC"}]}
        with self._urlopen(body) as urlopen:
            results = ai_search.search(
                "关键词", provider="searxng", base_url="https://searx.example/", max_results=4,
            )
        self.assertEqual(results[0]["snippet"], "CC")
        request = urlopen.call_args.args[0]
        self.assertIn("https://searx.example/search?", request.full_url)
        self.assertIn("format=json", request.full_url)

    def test_errors_are_friendly(self):
        with self.assertRaises(ai_search.SearchError):
            ai_search.search("", provider="bocha", api_key="k")
        with self.assertRaises(ai_search.SearchError):
            ai_search.search("q", provider="bogus")
        with self.assertRaises(ai_search.SearchError):
            ai_search.search("q", provider="bocha", api_key="")
        with mock.patch(
            "common.ai_search.urllib.request.urlopen",
            side_effect=urllib.error.HTTPError("https://x", 401, "Unauthorized", {}, None),
        ):
            with self.assertRaises(ai_search.SearchError) as ctx:
                ai_search.search("q", provider="tavily", api_key="bad")
        self.assertIn("鉴权失败", str(ctx.exception))
        self.assertNotIn("bad", str(ctx.exception))
        with mock.patch(
            "common.ai_search.urllib.request.urlopen",
            side_effect=urllib.error.HTTPError("https://x", 402, "Payment Required", {}, None),
        ):
            with self.assertRaises(ai_search.SearchError) as ctx:
                ai_search.search("q", provider="deepseek", api_key="dk")
        self.assertIn("余额不足", str(ctx.exception))

    def test_empty_results_ok(self):
        with self._urlopen({"results": []}):
            self.assertEqual(ai_search.search("q", provider="tavily", api_key="k"), [])

    def test_connection_probe_reports_ok_and_failure(self):
        cfg = SimpleNamespace(
            search_provider="tavily", search_api_key="tk", search_base_url="",
            search_max_results=3, timeout_seconds=20,
        )
        body = {"results": [{"title": "上海天气", "url": "https://w.example/1", "content": "晴"}]}
        with self._urlopen(body) as urlopen:
            result = ai_search.test_connection(cfg)
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["sample_title"], "上海天气")
        self.assertGreaterEqual(result["latency_ms"], 0)
        payload = json.loads(urlopen.call_args.args[0].data)
        self.assertEqual(payload["query"], ai_search.TEST_QUERY)

        # 有响应但 0 条结果按失败处理（引擎不可用 / 额度异常最常见）。
        with self._urlopen({"results": []}):
            empty = ai_search.test_connection(cfg)
        self.assertFalse(empty["ok"])
        self.assertIn("没有返回任何结果", empty["error"])

        # 未启用 / 缺 Key：直接给人话，不发请求。
        no_provider = ai_search.test_connection(SimpleNamespace(search_provider=""))
        self.assertFalse(no_provider["ok"])
        self.assertIn("未启用联网搜索", no_provider["error"])
        no_key = ai_search.test_connection(SimpleNamespace(search_provider="bocha"))
        self.assertFalse(no_key["ok"])
        self.assertIn("API Key", no_key["error"])
        self.assertNotIn("tk", json.dumps(result, ensure_ascii=False))


class AIWebTests(SimpleTestCase):
    def test_validate_url_blocks_internal_targets(self):
        for url in (
            "http://localhost/", "http://127.0.0.1:8000/", "http://[::1]/",
            "http://10.0.0.1/", "http://192.168.1.1/", "http://169.254.169.254/latest/meta-data/",
            "http://100.100.100.200/", "http://foo.local/", "file:///etc/passwd",
            "ftp://example.com/x", "http://0.0.0.0/",
        ):
            with self.subTest(url=url):
                with self.assertRaises(ai_web.FetchError):
                    ai_web.validate_url(url)

    def test_redirect_handler_blocks_internal_hop(self):
        handler = ai_web._SafeRedirectHandler()
        request = urllib.request.Request("https://example.com/")
        with self.assertRaises(ai_web.FetchError):
            handler.redirect_request(request, None, 302, "Found", {}, "http://127.0.0.1/x")

    def test_extract_text_strips_scripts_and_keeps_title(self):
        html = (
            "<html><head><title> 标题 &amp; 标题 </title><style>body{}</style></head>"
            "<body><script>alert('x')</script><p>第一段</p><noscript>别显示</noscript>"
            "<p>第二段</p></body></html>"
        )
        title, text = ai_web.extract_text(html)
        self.assertEqual(title, "标题 & 标题")
        self.assertEqual(text, "第一段 第二段")
        self.assertNotIn("alert", text)

    def test_fetch_page_reads_public_html(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = "<html><head><title>页面</title></head><body><p>正文内容</p></body></html>".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/page"
            # 测试里放行回环地址，只验证抓取 / 解析链路本身。
            with mock.patch.object(ai_web, "validate_url", side_effect=urllib.parse.urlsplit):
                page = ai_web.fetch_page(url)
        finally:
            server.shutdown()
        self.assertEqual(page["title"], "页面")
        self.assertIn("正文内容", page["text"])

    def test_fetch_page_rejects_binary_content(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"\x89PNG\r\n\x1a\n"
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/a.png"
            with mock.patch.object(ai_web, "validate_url", side_effect=urllib.parse.urlsplit):
                with self.assertRaises(ai_web.FetchError):
                    ai_web.fetch_page(url)
        finally:
            server.shutdown()


class AIQueueTests(SimpleTestCase):
    def test_bounded_pool_buffers_and_rejects_when_full(self):
        gate = threading.Event()
        started = threading.Event()
        done = threading.Event()
        seen: list[int] = []

        def handler(item):
            seen.append(item)
            started.set()
            gate.wait(3)
            if len(seen) == 3:
                done.set()

        pool = ai_queue.BoundedWorkerPool(name="test-pool", workers=1, maxsize=2, handler=handler)
        self.assertTrue(pool.submit(1))
        self.assertTrue(started.wait(2))  # 1 被 worker 取走执行（不占队列）
        self.assertTrue(pool.submit(2))  # 排队 1
        self.assertTrue(pool.submit(3))  # 排队 2（队列已满）
        self.assertFalse(pool.submit(4))  # 满了 → False
        gate.set()
        self.assertTrue(done.wait(3))
        deadline = time.time() + 2
        while time.time() < deadline and seen != [1, 2, 3]:
            time.sleep(0.01)
        self.assertEqual(seen, [1, 2, 3])
        self.assertEqual(pool.pending, 0)


def _tool_call(name: str, args: dict, call_id: str = "call_1") -> dict:
    return {
        "role": "assistant", "content": None,
        "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
        }],
    }


class AIProviderEgressTests(SimpleTestCase):
    def test_dns_must_only_return_public_addresses(self):
        addresses = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ]
        with mock.patch.object(socket, "getaddrinfo", return_value=addresses), \
                mock.patch.object(socket, "create_connection") as connect:
            req = urllib.request.Request("https://provider.example/v1")
            with self.assertRaises(urllib.error.URLError):
                ai_egress.open_provider_request(req, timeout=1)
            connect.assert_not_called()

    def test_provider_redirect_is_returned_without_following_it(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "https://other.example/v1")
                self.end_headers()

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                req = urllib.request.Request(f"http://provider.example:{server.server_port}/v1")
                with mock.patch.object(ai_egress, "public_addresses", return_value=("127.0.0.1",)) as resolve:
                    with self.assertRaises(urllib.error.HTTPError) as error:
                        ai_egress.open_provider_request(req, timeout=1)
                    resolve.assert_called_once_with("provider.example", server.server_port)
                self.assertEqual(error.exception.code, 302)
                error.exception.close()
            finally:
                server.shutdown()

    def test_agent_connection_uses_resolved_ip_with_original_tls_identity(self):
        import httpx

        req = httpx.Request("POST", "https://provider.example:8443/v1")
        with mock.patch.object(ai_egress, "public_addresses", return_value=("2606:4700:4700::1111",)) as resolve:
            ai_egress.pin_provider_request(req)
        resolve.assert_called_once_with("provider.example", 8443)
        self.assertEqual(req.url.host, "2606:4700:4700::1111")
        self.assertEqual(req.headers["Host"], "provider.example:8443")
        self.assertEqual(req.extensions["sni_hostname"], "provider.example")

    def test_provider_response_size_is_bounded(self):
        with self.assertRaises(ai_openai.AIClientError) as error:
            ai_openai.read_chat_response(_FakeResp(b"x" * (ai_openai.CHAT_MAX_BYTES + 1)))
        self.assertFalse(error.exception.retryable)


class _MockLLMServer:
    """按脚本回复的 OpenAI 兼容 /chat/completions 假服务（记录每次请求）。"""

    def __init__(self, responder):
        self.responder = responder
        self.requests: list[dict] = []
        self.headers_seen: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(length))
                outer.requests.append(payload)
                outer.headers_seen.append(dict(self.headers))
                message = outer.responder(payload, len(outer.requests))
                body = {
                    "id": "cmpl-test", "object": "chat.completion", "created": 1, "model": "m",
                    "choices": [{
                        "index": 0, "message": message,
                        "finish_reason": "tool_calls" if message.get("tool_calls") else "stop",
                    }],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                }
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()

    def cfg(self, **overrides):
        values = dict(
            base_url=f"http://provider.example:{self.port}/v1",
            api_key="test-key", model="mock-model", timeout_seconds=10,
            temperature=0, prompt_prefix="", extra_headers={"x-test-header": "1"},
            search_provider="", search_api_key="", search_base_url="",
            search_max_results=3, agent_max_steps=4,
        )
        values.update(overrides)
        return SimpleNamespace(**values)


class AIAgentRuntimeTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(ai_egress, "public_addresses", return_value=("127.0.0.1",)))

    def test_deadline_cancels_in_flight_agent(self):
        agent = mock.Mock()
        pending = threading.Event()

        async def invoke(*args, **kwargs):
            pending.set()
            await asyncio.sleep(30)

        agent.ainvoke.side_effect = invoke
        with self.assertRaises(TimeoutError):
            async_to_sync(ai_agent._invoke_with_deadline)(agent, {}, {}, time.monotonic() + 0.25)
        self.assertTrue(pending.is_set())

    def test_tool_loop_then_structured_verdict(self):
        from pydantic import BaseModel

        class DemoVerdict(BaseModel):
            decision: str
            reasons: list[str]

        search_calls: list[dict] = []

        def responder(payload, n):
            if n == 1:
                return _tool_call("web_search", {"query": "某歌曲 背景"}, "call_1")
            names = [t["function"]["name"] for t in payload.get("tools", [])]
            self.assertIn("DemoVerdict", names)
            return _tool_call("DemoVerdict", {"decision": "pass", "reasons": ["查证后无问题"]}, "call_2")

        llm = _MockLLMServer(responder)
        try:
            cfg = llm.cfg(
                search_provider="tavily", search_api_key="k", prompt_prefix="前置规则",
            )
            trace: list = []
            tools = ai_agent.make_web_tools(cfg, trace)
            with mock.patch(
                "common.ai_search.search",
                side_effect=lambda *a, **kw: (
                    search_calls.append(kw) or [{"title": "T", "url": "https://e.example", "snippet": "S"}]
                ),
            ):
                result = ai_agent.run_agent(
                    cfg=cfg, system_prompt="系统提示", user_content="请审核",
                    tools=tools, verdict_schema=DemoVerdict, max_steps=4, trace=trace,
                )
        finally:
            llm.close()
        self.assertEqual(result.verdict, {"decision": "pass", "reasons": ["查证后无问题"]})
        self.assertEqual(result.steps, 2)
        self.assertEqual(result.tool_calls, 2)
        self.assertEqual(len(search_calls), 1)
        # system prompt 前置提示合并 + 自定义头透传
        self.assertEqual(llm.requests[0]["messages"][0]["content"], "前置规则\n\n系统提示")
        self.assertEqual(llm.headers_seen[0].get("x-test-header"), "1")
        # 工具轨迹与模型轮次都记录了
        self.assertTrue(any(e.get("type") == "tool" and e.get("name") == "web_search" for e in result.trace))
        self.assertTrue(any(e.get("type") == "model" and e.get("tool_calls") for e in result.trace))
        # 工具结果里带「不可信外部内容」提示
        tool_msgs = [m for m in llm.requests[1]["messages"] if m.get("role") == "tool"]
        self.assertTrue(tool_msgs)
        self.assertIn("不可信", str(tool_msgs[0]["content"]))

    def test_image_content_blocks_pass_through(self):
        from pydantic import BaseModel

        class DemoVerdict(BaseModel):
            matched: bool

        def responder(payload, n):
            return _tool_call("DemoVerdict", {"matched": True})
 
        llm = _MockLLMServer(responder)
        try:
            result = ai_agent.run_agent(
                cfg=llm.cfg(),
                system_prompt="s",
                user_content=[
                    {"type": "text", "text": "看图"},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
                ],
                tools=[], verdict_schema=DemoVerdict, deadline=time.monotonic() + 15,
            )
        finally:
            llm.close()
        self.assertEqual(result.verdict, {"matched": True})
        content = llm.requests[0]["messages"][1]["content"]
        self.assertEqual(content[1]["type"], "image_url")
        self.assertEqual(content[1]["image_url"]["url"], "data:image/jpeg;base64,AAAA")

    def test_missing_verdict_raises(self):
        from pydantic import BaseModel

        class DemoVerdict(BaseModel):
            x: str

        llm = _MockLLMServer(lambda payload, n: {"role": "assistant", "content": "我觉得通过"})
        try:
            with self.assertRaises(ai_agent.AgentError) as ctx:
                ai_agent.run_agent(
                    cfg=llm.cfg(), system_prompt="s", user_content="u",
                    tools=[], verdict_schema=DemoVerdict,
                )
        finally:
            llm.close()
        self.assertIn("未提交判定", str(ctx.exception))

    def test_http_auth_error_is_friendly_and_not_retryable(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.dumps({"error": {"message": "invalid api key sk-secret"}}).encode()
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            from pydantic import BaseModel

            class DemoVerdict(BaseModel):
                x: str

            cfg = SimpleNamespace(
                base_url=f"http://provider.example:{server.server_address[1]}/v1",
                api_key="sk-secret", model="m", timeout_seconds=5, temperature=0,
                prompt_prefix="", extra_headers={},
            )
            with self.assertRaises(ai_agent.AgentError) as ctx:
                ai_agent.run_agent(
                    cfg=cfg, system_prompt="s", user_content="u",
                    tools=[], verdict_schema=DemoVerdict,
                )
        finally:
            server.shutdown()
        self.assertIn("鉴权失败", str(ctx.exception))
        self.assertFalse(ctx.exception.retryable)
        self.assertNotIn("sk-secret", str(ctx.exception))

    def test_web_tool_budgets_and_errors(self):
        cfg = SimpleNamespace(
            search_provider="tavily", search_api_key="k", search_base_url="",
            search_max_results=2, timeout_seconds=5, prompt_prefix="",
        )
        trace: list = []
        tools = ai_agent.make_web_tools(cfg, trace)
        search_tool = next(t for t in tools if t.name == "web_search")
        fetch_tool = next(t for t in tools if t.name == "fetch_page")
        with mock.patch("common.ai_search.search", side_effect=ai_search.SearchError("上游挂了")):
            out = search_tool.invoke({"query": "x"})
        self.assertIn("ERROR", out)
        self.assertIn("上游挂了", out)
        with mock.patch(
            "common.ai_search.search",
            return_value=[{"title": "T", "url": "https://e.example", "snippet": "S"}],
        ):
            # 前面那次失败也计入次数：共 MAX_SEARCH_CALLS 次机会，用完即上限。
            for _ in range(ai_agent.MAX_SEARCH_CALLS - 1):
                self.assertNotIn("上限", search_tool.invoke({"query": "x"}))
            limited = search_tool.invoke({"query": "x"})
        self.assertIn("上限", limited)
        with mock.patch("common.ai_web.fetch_page", side_effect=ai_web.FetchError("拒绝抓取")):
            self.assertIn("ERROR", fetch_tool.invoke({"url": "http://x.example"}))
        self.assertEqual(len([e for e in trace if e.get("type") == "tool"]), ai_agent.MAX_SEARCH_CALLS + 1)


class AIReviewTraceModelTests(TestCase):
    def test_save_trace_ok_and_failure(self):
        from common.ai_agent import AgentResult
        from common.ai_trace import save_trace
        from common.models import AIReviewTrace

        save_trace("songrequest", 42, result=AgentResult(
            verdict={"decision": "pass"}, trace=[{"type": "model"}], steps=2,
            tool_calls=1, duration_ms=1200, model="m",
        ))
        row = AIReviewTrace.objects.get(kind="songrequest", target_id=42)
        self.assertEqual(row.status, AIReviewTrace.STATUS_OK)
        self.assertEqual(row.verdict, {"decision": "pass"})
        self.assertEqual(row.trace, [{"type": "model"}])
        self.assertEqual(row.steps, 2)

        save_trace("postcard", 7, error="网络不可达", model="m2")
        failed = AIReviewTrace.objects.get(kind="postcard", target_id=7)
        self.assertEqual(failed.status, AIReviewTrace.STATUS_FAILED)
        self.assertIn("网络不可达", failed.error)
