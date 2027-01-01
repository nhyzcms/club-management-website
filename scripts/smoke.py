"""Read-only checks shared by disposable runs and trusted post-deploy jobs."""
import base64
from contextlib import contextmanager
from html.parser import HTMLParser
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Entry(HTMLParser):
    def __init__(self):
        super().__init__()
        self.root = False
        self.assets = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "div" and attrs.get("id") == "root":
            self.root = True
        if tag == "script" and "src" in attrs:
            self.assets.append((attrs["src"], "js"))
        if tag == "link" and attrs.get("rel") == "stylesheet":
            self.assets.append((attrs.get("href"), "css"))


class Failed(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise Failed(reason)


def fetch(origin, path, auth):
    headers = {"Cache-Control": "no-cache"}
    if auth:
        headers["Authorization"] = "Basic " + base64.b64encode(auth.encode()).decode("ascii")
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(Request(origin + path, headers=headers), timeout=8) as response:
        require(response.status == 200, "HTTP 状态异常")
        body = response.read(8_388_609)
        require(0 < len(body) <= 8_388_608, "响应为空或超出上限")
        return response.headers.get_content_type(), body


def check_http(origin, auth=None, expected=None):
    def data(path):
        mime, body = fetch(origin, path, auth)
        require(mime == "application/json", "接口类型错误")
        value = json.loads(body)
        require(isinstance(value, dict), "接口结构错误")
        return value

    require(data("/healthz/").get("status") == "ok", "存活检查失败")
    version = data("/version/")
    require(version.get("environment") == "test" and isinstance(version.get("version"), str)
            and version["version"].strip(), "站点环境或版本无效")
    if expected:
        require((version.get("commit"), version["version"], version.get("built_at")) == expected,
                "实际提交、版本或构建时间与部署目标不符")
    policy = data("/site-policy/")
    require(all(type(policy.get(k)) is bool for k in ("registration_enabled", "comments_enabled")),
            "站点策略无效")
    mime, body = fetch(origin, "/", auth)
    entry = Entry()
    entry.feed(body.decode())
    require(mime == "text/html" and entry.root, "首页缺少挂载节点")
    require(any(ext == "js" for _, ext in entry.assets) and len(entry.assets) <= 32, "入口资源清单无效")
    for path, ext in entry.assets:
        require(path and re.fullmatch(r"/static/[a-zA-Z0-9_./-]+", path)
                and ".." not in path and path.endswith("." + ext), "入口资源地址无效")
        mime, body = fetch(origin, path, auth)
        allowed = ("text/javascript", "application/javascript") if ext == "js" else ("text/css",)
        require(mime in allowed and body.strip() and not body.lstrip().startswith(b"<"),
                "入口资源为空、类型错误或回落到 HTML")


def check_browser(origin, browser, auth=None):
    # Only the fixed runner sees the optional Basic credential, never argv or browser launch env.
    keep = {"PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "LOCALAPPDATA", "APPDATA", "TEMP",
            "TMP", "TMPDIR", "PLAYWRIGHT_BROWSERS_PATH"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    scratch = ROOT / "run"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        env.update(TMP=tmp, TEMP=tmp, TMPDIR=tmp)
        result = subprocess.run(["node", "scripts/read-only-smoke.cjs"], cwd=ROOT / "frontend",
                                env=env, input=json.dumps([origin, browser, auth]), text=True,
                                capture_output=True, timeout=55)
    if result.returncode == 2:
        raise OSError("browser unavailable")
    require(result.returncode == 0 and result.stdout.strip() == "PASS",
            "浏览器超时、白屏、登录弹窗缺失或脚本异常")


def check(action):
    start = time.monotonic()
    try:
        action()
        result = dict(status="PASSED", passed=1, failed=0)
    except HTTPError as exc:
        result = dict(status="FAILED", failed=1, reason="服务不可用或维护中" if exc.code == 503
                      else f"HTTP {exc.code}")
        exc.close()
    except Failed as exc:
        result = dict(status="FAILED", failed=1, reason=str(exc))
    except ValueError:
        result = dict(status="FAILED", failed=1, reason="响应无法解析")
    except (URLError, HTTPException, TimeoutError, subprocess.TimeoutExpired):
        result = dict(status="FAILED", failed=1, reason="连接失败或超时")
    except OSError:
        result = dict(status="ERROR", reason="验收环境不可用")
    return dict(result, duration_seconds=round(time.monotonic() - start, 3))


@contextmanager
def isolated(manage, env):
    env.update(DJANGO_DEBUG="1", SITE_ENV="test", ALLOWED_HOSTS="127.0.0.1")
    subprocess.run([*manage, "migrate", "--noinput"], cwd=ROOT, env=env, check=True, timeout=180)
    port_file = Path(env["TMPDIR"]) / "port"
    server = subprocess.Popen([manage[0], "-m", "scripts.smoke"], stdin=subprocess.PIPE,
                              cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(120):
            if server.poll() is not None:
                break
            if port_file.exists():
                yield "http://127.0.0.1:" + str(int(port_file.read_text()))
                return
            time.sleep(0.25)
        raise OSError("local server unavailable")
    finally:
        # Closing the pipe reaches the interpreter even behind a Windows venv launcher.
        server.stdin.close()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()


def serve():
    import sys
    from threading import Thread

    from django.contrib.staticfiles.handlers import StaticFilesHandler
    from django.core.servers.basehttp import ThreadedWSGIServer, WSGIRequestHandler
    from config.wsgi import application

    with ThreadedWSGIServer(("127.0.0.1", 0), WSGIRequestHandler) as server:
        server.set_app(StaticFilesHandler(application))
        Thread(target=server.serve_forever, daemon=True).start()
        port = Path(os.environ["TMPDIR"]) / "port"
        scratch = port.with_suffix(".tmp")
        scratch.write_text(str(server.server_port))
        scratch.replace(port)
        sys.stdin.buffer.read(1)
        server.shutdown()


if __name__ == "__main__":
    serve()
