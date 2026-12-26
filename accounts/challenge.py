"""自研挑战页（Proof-of-Work，2026-12-25 新风控系统 §13）。

Cloudflare Turnstile 的挑战页在国内客户端不可访问 → 自己写：
  GET  /auth/risk-challenge/?next=/path  → HTML（内联 CSS/JS，无外部依赖）
  POST /auth/risk-challenge/verify/      → 验签 + 验 hash → 发 ``risk_pass`` cookie

PoW：浏览器找 nonce 使 ``sha256("<salt>:<nonce>")`` 前 ``difficulty`` bit 为 0。
难度起步 16 bit（手机 < 1s）。通过后 30 分钟内免挑战；7 天内通过 3 次 → 24 小时。
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import time
from urllib.parse import quote

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

COOKIE_NAME = "risk_pass"
CHALLENGE_TTL = 300
PASS_TTL = 30 * 60
PASS_TTL_TRUSTED = 24 * 3600
TRUST_PASS_THRESHOLD = 3
TRUST_WINDOW = 7 * 24 * 3600
DEFAULT_DIFFICULTY = 16


def _secret() -> bytes:
    return (str(getattr(settings, "SECRET_KEY", "")) + "|risk-challenge").encode()


def _sign(payload: str) -> str:
    return hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()[:32]


def _prefix(request) -> str:
    from .risk import ip_prefix
    from .utils import get_client_ip

    return ip_prefix(get_client_ip(request) or "")


def _difficulty() -> int:
    try:
        from common.policy import get_policy

        value = getattr(get_policy(), "challenge_difficulty", DEFAULT_DIFFICULTY)
        return max(8, min(24, int(value)))
    except Exception:  # pragma: no cover
        return DEFAULT_DIFFICULTY


def _pow_ok(salt: str, nonce: str, difficulty: int) -> bool:
    digest = hashlib.sha256(f"{salt}:{nonce}".encode()).digest()
    value = int.from_bytes(digest, "big")
    return (value >> (256 - difficulty)) == 0 if difficulty else True


def has_pass(request) -> bool:
    """该 IP 前缀是否持有有效的 risk_pass cookie。"""
    prefix = _prefix(request)
    if not prefix:
        return False
    raw = request.COOKIES.get(COOKIE_NAME) or ""
    try:
        got_prefix, exp_raw, sig = raw.split("|")
        exp = int(exp_raw)
    except (ValueError, AttributeError):
        return False
    if not hmac.compare_digest(sig, _sign(f"{got_prefix}|{exp}")):
        return False
    if exp <= int(time.time()):
        return False
    return got_prefix == prefix


def _set_pass(response, request):
    prefix = _prefix(request)
    try:
        from django.core.cache import cache

        n = cache.add(f"rk:passn:{prefix}", 1, timeout=TRUST_WINDOW)
        if not n:
            cache.incr(f"rk:passn:{prefix}")
        count = int(cache.get(f"rk:passn:{prefix}") or 1)
    except Exception:  # pragma: no cover
        count = 1
    ttl = PASS_TTL_TRUSTED if count >= TRUST_PASS_THRESHOLD else PASS_TTL
    exp = int(time.time()) + ttl
    value = f"{prefix}|{exp}|{_sign(f'{prefix}|{exp}')}"
    response.set_cookie(
        COOKIE_NAME, value, max_age=ttl, httponly=True, samesite="Lax", path="/",
    )
    return response


def _page(next_url: str, salt: str, difficulty: int, expires: int, sig: str) -> str:
    safe_next = quote(next_url or "/", safe="/")
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>正在确认访问 · 南汇一中传媒社</title>
<style>
 body {{ font-family: system-ui, -apple-system, "Segoe UI", sans-serif; background:#f4f6fb; color:#1a2233;
        display:flex; min-height:100vh; align-items:center; justify-content:center; margin:0 }}
 .card {{ background:#fff; border:1px solid #e2e8f3; border-radius:14px; padding:28px 26px; max-width:420px;
          width:calc(100% - 40px); box-shadow:0 4px 24px rgba(30,50,90,.08); text-align:center }}
 h1 {{ font-size:19px; margin:0 0 8px }} p {{ color:#5b6478; font-size:14px; line-height:1.6; margin:6px 0 }}
 button {{ margin-top:14px; width:100%; border:0; border-radius:10px; padding:11px 16px; font-size:15px;
           background:#2a5bd7; color:#fff; cursor:pointer }}
 button:disabled {{ opacity:.6; cursor:default }}
 .hint {{ font-size:12.5px; color:#8a93a6; margin-top:10px }}
</style></head><body>
<div class="card">
 <h1>访问前，先确认一下</h1>
 <p id="msg">这个网络刚刚出现了较多异常请求。点一下按钮完成一个小验证，之后 30 分钟内不用再验。</p>
 <button id="go" type="button">我是正常访问，继续</button>
 <p class="hint" id="hint">正在准备…</p>
 <p><a href="{safe_next}" id="back" style="display:none;color:#2a5bd7">继续访问 →</a></p>
</div>
<script>
(function () {{
  var salt = "{salt}", diff = {difficulty}, expires = {expires}, sig = "{sig}";
  var nextUrl = decodeURIComponent("{safe_next}");
  var btn = document.getElementById("go"), hint = document.getElementById("hint");
  var msg = document.getElementById("msg");
  hint.textContent = "验证完成后会自动继续。";
  function hex(buf) {{ return Array.from(new Uint8Array(buf)).map(function (b) {{ return b.toString(16).padStart(2, "0"); }}).join(""); }}
  async function solve() {{
    btn.disabled = true; msg.textContent = "正在验证…";
    var enc = new TextEncoder();
    for (var nonce = 0; nonce < 100000000; nonce++) {{
      var buf = await crypto.subtle.digest("SHA-256", enc.encode(salt + ":" + nonce));
      var h = hex(buf);
      var ok = true;
      var fullBits = Math.floor(diff / 4), rem = diff % 4;
      for (var i = 0; i < fullBits; i++) if (h[i] !== "0") {{ ok = false; break; }}
      if (ok && rem) {{ var nib = parseInt(h[fullBits] || "0", 16); if (nib >> (4 - rem) !== 0) ok = false; }}
      if (ok) return nonce;
    }}
    throw new Error("pow");
  }}
  btn.addEventListener("click", async function () {{
    try {{
      var nonce = await solve();
      var res = await fetch("/auth/risk-challenge/verify/", {{
        method: "POST", headers: {{ "Content-Type": "application/json" }}, credentials: "same-origin",
        body: JSON.stringify({{ salt: salt, nonce: String(nonce), difficulty: diff, expires: expires, sig: sig, next: nextUrl }})
      }});
      if (!res.ok) throw new Error("verify");
      msg.textContent = "验证通过，正在继续…";
      window.location.href = nextUrl || "/";
    }} catch (e) {{
      btn.disabled = false; msg.textContent = "验证没通过，请再点一次。";
    }}
  }});
}})();
</script></body></html>"""


def challenge_response(request, status: int = 429):
    """给 challenge 档的请求回挑战页（HTML）。"""
    try:
        from .risk import note_stat

        note_stat("challenge_shown")
    except Exception:  # pragma: no cover
        pass
    next_url = getattr(request, "path", "/") or "/"
    if request.META.get("QUERY_STRING"):
        next_url = f"{next_url}?{request.META['QUERY_STRING']}"
    salt = hashlib.sha256(f"{time.time()}-{request.META.get('REMOTE_ADDR','')}".encode()).hexdigest()[:32]
    difficulty = _difficulty()
    expires = int(time.time()) + CHALLENGE_TTL
    sig = _sign(f"{salt}|{difficulty}|{expires}")
    return HttpResponse(_page(next_url, salt, difficulty, expires, sig), status=status,
                        content_type="text/html; charset=utf-8")


def issue_view(request):
    """GET /auth/pow-challenge/ —— 给前端小部件签发 PoW 参数（JSON，不设 cookie）。"""
    cached = request.GET.get("_")  # 背景：防缓存由前端加时间戳
    del cached
    salt = hashlib.sha256(
        f"{time.time()}-{request.META.get('REMOTE_ADDR', '')}-{time.monotonic_ns()}".encode()
    ).hexdigest()[:32]
    difficulty = _difficulty()
    expires = int(time.time()) + CHALLENGE_TTL
    return JsonResponse({
        "salt": salt, "difficulty": difficulty, "expires": expires,
        "sig": _sign(f"{salt}|{difficulty}|{expires}"),
    })


def verify_pow_token(token: str) -> bool:
    """校验前端小部件提交的 PoW 凭据（JSON：salt/nonce/difficulty/expires/sig）。

    用于 8 个原 Turnstile 入口（CHALLENGE_MODE=pow）。一次性：同 (salt, nonce) 只认一次。
    """
    if not token:
        return False
    try:
        data = json.loads(token)
    except (TypeError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    salt = str(data.get("salt") or "")
    nonce = str(data.get("nonce") or "")
    sig = str(data.get("sig") or "")
    try:
        difficulty = int(data.get("difficulty") or 0)
        expires = int(data.get("expires") or 0)
    except (TypeError, ValueError):
        return False
    if not salt or not sig:
        return False
    if expires <= int(time.time()):
        return False
    if not hmac.compare_digest(sig, _sign(f"{salt}|{difficulty}|{expires}")):
        return False
    if difficulty < 8 or difficulty > 24:
        return False
    if not _pow_ok(salt, nonce, difficulty):
        return False
    try:
        from django.core.cache import cache

        if not cache.add(f"rk:pow:{salt}:{nonce}", 1, timeout=CHALLENGE_TTL * 2):
            return False
    except Exception:  # pragma: no cover
        pass
    return True


def challenge_view(request):
    """GET /auth/risk-challenge/ —— 手动打开挑战页（通常由中间件自动返回）。"""
    return challenge_response(request, status=200)


def wants_challenge_html(request) -> bool:
    """只拦「导航类」请求（浏览器地址栏 / iframe）；API 的 fetch 不拦。"""
    accept = request.META.get("HTTP_ACCEPT", "") or ""
    if "text/html" not in accept:
        return False
    if request.method not in ("GET", "HEAD"):
        return False
    path = getattr(request, "path", "") or ""
    return not (path.startswith("/auth/") or path.startswith("/admin/") or path.startswith("/static/")
                or path.startswith("/media/") or path.startswith("/api/"))


@csrf_exempt
def verify_view(request):
    """POST 验证 PoW → 发 risk_pass cookie。"""
    if request.method != "POST":
        return JsonResponse({"error": "method not allowed"}, status=405)
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"error": "invalid json"}, status=400)
    salt = str(body.get("salt") or "")
    nonce = str(body.get("nonce") or "")
    try:
        difficulty = int(body.get("difficulty") or 0)
        expires = int(body.get("expires") or 0)
    except (TypeError, ValueError):
        return JsonResponse({"error": "invalid"}, status=400)
    sig = str(body.get("sig") or "")
    if not salt or not sig:
        return JsonResponse({"error": "invalid"}, status=400)
    if not hmac.compare_digest(sig, _sign(f"{salt}|{difficulty}|{expires}")):
        return JsonResponse({"error": "invalid sig"}, status=400)
    if expires <= int(time.time()):
        return JsonResponse({"error": "expired"}, status=400)
    if difficulty < 8 or difficulty > 24:
        return JsonResponse({"error": "invalid difficulty"}, status=400)
    if not _pow_ok(salt, nonce, difficulty):
        return JsonResponse({"error": "invalid proof"}, status=400)
    try:
        from django.core.cache import cache

        if not cache.add(f"rk:chal:{salt}", 1, timeout=CHALLENGE_TTL):
            return JsonResponse({"error": "used"}, status=400)
    except Exception:  # pragma: no cover
        pass
    try:
        from .risk import note_stat

        note_stat("challenge_pass")
    except Exception:  # pragma: no cover
        pass
    resp = JsonResponse({"ok": True})
    return _set_pass(resp, request)
