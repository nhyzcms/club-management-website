import { afterEach, describe, expect, it, vi } from "vitest";
import {
  EMAIL_DOMAIN_BLOCKED_MESSAGE,
  REASON,
  classifyHttpResponse,
  createRequest,
  getCSRFToken,
  humanizeApiError,
  readResponse,
  resetCSRFCookieName,
  setCSRFCookieName,
  setSupersedeHandler,
} from "../shared";

// ---------- classifyHttpResponse：reason 串 → 类型化 kind（唯一映射点） ----------

describe("classifyHttpResponse", () => {
  it("按 reason 映射挤号 / 登录保护 / 限流 / 停用 / 邮箱未认证 / 邮箱后缀白名单", () => {
    expect(classifyHttpResponse(409, { reason: REASON.SESSION_SUPERSEDED, takeover: { device_name: "X" } }))
      .toEqual({ kind: "session_superseded", takeover: { device_name: "X" } });
    expect(classifyHttpResponse(409, { reason: REASON.LOGIN_PROTECTION, retry_after: 120 }))
      .toEqual({ kind: "login_protection", retryAfter: 120 });
    expect(classifyHttpResponse(429, { reason: REASON.LOGIN_THROTTLED }))
      .toEqual({ kind: "login_throttled", retryAfter: 0 });
    expect(classifyHttpResponse(403, { reason: REASON.ACCOUNT_DISABLED }))
      .toEqual({ kind: "account_disabled" });
    expect(classifyHttpResponse(403, { reason: REASON.EMAIL_NOT_VERIFIED, email: "a@b.c" }))
      .toEqual({ kind: "email_not_verified", email: "a@b.c" });
    expect(classifyHttpResponse(400, { reason: REASON.EMAIL_DOMAIN_NOT_ALLOWED, domain: "gmail.com" }))
      .toEqual({ kind: "email_domain_not_allowed", domain: "gmail.com" });
  });

  it("注册查重 / 已注销 / 强制改密 reason 各自成 kind", () => {
    expect(classifyHttpResponse(409, { reason: REASON.ACCOUNT_EXISTS, field: "real_name" }))
      .toEqual({ kind: "account_exists", field: "real_name" });
    expect(classifyHttpResponse(409, { reason: REASON.ACCOUNT_EXISTS }))
      .toEqual({ kind: "account_exists", field: "" });
    expect(classifyHttpResponse(409, { reason: REASON.ACCOUNT_DELETED }))
      .toEqual({ kind: "account_deleted" });
    expect(classifyHttpResponse(403, { reason: REASON.PASSWORD_CHANGE_REQUIRED }))
      .toEqual({ kind: "password_change_required" });
  });

  it("无 reason 时按状态码回退（401 / 403 / 404 / 其余）", () => {
    expect(classifyHttpResponse(401, {})).toEqual({ kind: "auth" });
    expect(classifyHttpResponse(403, {})).toEqual({ kind: "forbidden" });
    expect(classifyHttpResponse(404, {})).toEqual({ kind: "not_found" });
    expect(classifyHttpResponse(500, {})).toEqual({ kind: "http", status: 500 });
  });

  it("挤号缺 takeover 时兜底空对象", () => {
    expect(classifyHttpResponse(409, { reason: REASON.SESSION_SUPERSEDED }))
      .toEqual({ kind: "session_superseded", takeover: {} });
  });

  it("邮箱后缀错误缺 domain 时兜底空串", () => {
    expect(classifyHttpResponse(400, { reason: REASON.EMAIL_DOMAIN_NOT_ALLOWED }))
      .toEqual({ kind: "email_domain_not_allowed", domain: "" });
  });
});

// ---------- readResponse ----------

describe("readResponse", () => {
  const res = (status: number, body?: unknown, jsonThrows = false) =>
    ({
      status,
      ok: status >= 200 && status < 300,
      json: async () => {
        if (jsonThrows) throw new Error("bad json");
        return body;
      },
    }) as unknown as Response;

  it("204 → 成功且数据为 null", async () => {
    expect(await readResponse(res(204))).toEqual({ ok: true, data: null });
  });

  it("2xx JSON → 成功数据", async () => {
    expect(await readResponse(res(200, { a: 1 }))).toEqual({ ok: true, data: { a: 1 } });
  });

  it("非 JSON 的 403 → 按状态码归类为 forbidden，而不是网络错误", async () => {
    // 回归 #415：Django 的 CSRF 403 是 HTML 页，旧实现把它伪装成
    // 「网络连接失败 / Failed to fetch」，真实原因被彻底掩盖。
    expect(await readResponse(res(403, undefined, true))).toEqual({
      ok: false,
      error: { kind: "forbidden" },
      message: "请求失败（403）",
    });
  });

  it("非 JSON 的 502 → http 错误并带状态码", async () => {
    expect(await readResponse(res(502, undefined, true))).toEqual({
      ok: false,
      error: { kind: "http", status: 502 },
      message: "请求失败（502）",
    });
  });

  it("2xx 但响应体不是 JSON → 响应格式异常（不是网络错误）", async () => {
    expect(await readResponse(res(200, undefined, true))).toEqual({
      ok: false,
      error: { kind: "http", status: 200 },
      message: "响应格式异常（200）",
    });
  });

  it("错误响应 → 类型化错误 + detail / error 文案", async () => {
    expect(await readResponse(res(400, { detail: "标题必填" }))).toMatchObject({
      ok: false,
      error: { kind: "http", status: 400 },
      message: "标题必填",
    });
    expect(await readResponse(res(500, { error: "boom" }))).toMatchObject({
      ok: false,
      message: "boom",
    });
  });
});

// ---------- humanizeApiError ----------

describe("humanizeApiError", () => {
  it("登录保护文案带分钟估算", () => {
    expect(humanizeApiError({ kind: "login_protection", retryAfter: 61 })).toContain("约 2 分钟");
    expect(humanizeApiError({ kind: "login_protection", retryAfter: 0 })).not.toContain("分钟后");
  });

  it("常见 kind 均有中文文案", () => {
    expect(humanizeApiError({ kind: "auth" })).toContain("重新登录");
    expect(humanizeApiError({ kind: "network" })).toContain("网络");
    expect(humanizeApiError({ kind: "http", status: 500 })).toContain("请求失败");
  });

  it("注册重复命中按字段给「请登录原账户」", () => {
    expect(humanizeApiError({ kind: "account_exists", field: "username" }))
      .toContain("用户名已注册，请登录原账户");
    expect(humanizeApiError({ kind: "account_exists", field: "email" }))
      .toContain("邮箱已注册，请登录原账户");
    expect(humanizeApiError({ kind: "account_exists", field: "real_name_card_no" }))
      .toContain("姓名 + 校牌号已注册，请登录原账户");
    expect(humanizeApiError({ kind: "account_deleted" })).toContain("已注销");
    expect(humanizeApiError({ kind: "password_change_required" })).toContain("修改密码");
  });

  it("邮箱后缀被拦：逐字回固定文案（与后端一致）", () => {
    expect(humanizeApiError({ kind: "email_domain_not_allowed", domain: "gmail.com" }))
      .toBe(EMAIL_DOMAIN_BLOCKED_MESSAGE);
    expect(EMAIL_DOMAIN_BLOCKED_MESSAGE).toBe(
      "该邮箱后缀暂不可用，请换用其他邮箱。详询社长或服务器管理员",
    );
  });
});

// ---------- getCSRFToken ----------

describe("getCSRFToken", () => {
  afterEach(() => {
    document.cookie = "csrftoken=; expires=Thu, 01 Jan 1970 00:00:00 GMT";
  });

  it("从 cookie 读取（含 URL 解码）", () => {
    document.cookie = "csrftoken=abc%3D123";
    expect(getCSRFToken()).toBe("abc=123");
  });

  it("缺失时返回空串", () => {
    expect(getCSRFToken()).toBe("");
  });

  it("test 环境的 test_csrftoken 也能读到（#415）", () => {
    document.cookie = "test_csrftoken=xyz789";
    expect(getCSRFToken()).toBe("xyz789");
    document.cookie = "test_csrftoken=; expires=Thu, 01 Jan 1970 00:00:00 GMT";
  });
});

// 生产与 test 同主机名、cookie 不按端口隔离：两个环境的 token 会同时存在。
// 靠「取第一个匹配」会拿到对方环境的 token → 所有 POST 403（登录/退出/保存配置）。
describe("getCSRFToken：按 /version/ 下发的名字精确读取", () => {
  afterEach(() => {
    resetCSRFCookieName();
    for (const name of ["csrftoken", "test_csrftoken"]) {
      document.cookie = `${name}=; expires=Thu, 01 Jan 1970 00:00:00 GMT`;
    }
  });

  it("两个 cookie 共存时各取各的，不串台", () => {
    document.cookie = "csrftoken=prod-token";
    document.cookie = "test_csrftoken=test-token";
    setCSRFCookieName("test_csrftoken");
    expect(getCSRFToken()).toBe("test-token");
    setCSRFCookieName("csrftoken");
    expect(getCSRFToken()).toBe("prod-token");
  });

  it("名字已下发但该 cookie 不存在：返回空串，绝不退回另一环境", () => {
    document.cookie = "csrftoken=prod-token";
    setCSRFCookieName("test_csrftoken");
    expect(getCSRFToken()).toBe("");
  });

  it("未下发名字（旧后端）时沿用旧行为", () => {
    document.cookie = "test_csrftoken=legacy";
    expect(getCSRFToken()).toBe("legacy");
  });

  it("非法名字被忽略，退回旧行为", () => {
    document.cookie = "csrftoken=abc";
    setCSRFCookieName("bad name; document.cookie");
    expect(getCSRFToken()).toBe("abc");
  });
});

// ---------- createRequest：fetch 适配器 ----------

describe("createRequest", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    setSupersedeHandler(null);
    document.cookie = "csrftoken=; expires=Thu, 01 Jan 1970 00:00:00 GMT";
  });

  const okJson = (data: unknown) =>
    ({ status: 200, ok: true, json: async () => data }) as unknown as Response;

  it("拼接 base+path，带 credentials / CSRF，JSON 成功返回数据", async () => {
    document.cookie = "csrftoken=tok1";
    const fetchMock = vi.fn(async () => okJson({ hello: "world" }));
    vi.stubGlobal("fetch", fetchMock);

    const request = createRequest("/news");
    const data = await request("/news/1/");
    expect(data).toEqual({ hello: "world" });

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/news/news/1/");
    expect(init.credentials).toBe("include");
    const headers = init.headers as Record<string, string>;
    expect(headers["Content-Type"]).toBe("application/json");
    expect(headers["X-CSRFToken"]).toBe("tok1");
    // 设备标识改由服务端签发的 device_token Cookie 承载（ADR-0044），
    // 前端不再手写设备头。
    expect(headers["X-Device-Id"]).toBeUndefined();
  });

  it("FormData 请求不设 Content-Type（交给浏览器带 boundary）", async () => {
    const fetchMock = vi.fn(async () => okJson({}));
    vi.stubGlobal("fetch", fetchMock);

    const request = createRequest("/news");
    await request("/news/upload_cover/", { method: "POST", body: new FormData() });

    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect((init.headers as Record<string, string>)["Content-Type"]).toBeUndefined();
  });

  it("网络层异常 → Failed to fetch + kind=network", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => {
      throw new TypeError("Failed to fetch");
    }));
    const request = createRequest("");
    await expect(request("/x/")).rejects.toMatchObject({
      status: 0,
      apiError: { kind: "network" },
    });
  });

  it("请求未返回时超时并取消底层 fetch", async () => {
    vi.useFakeTimers();
    try {
      vi.stubGlobal("fetch", vi.fn((_url: string, { signal }: RequestInit) => new Promise((_resolve, reject) => {
        signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")));
      })));
      const result = expect(createRequest("/auth")("/me/")).rejects.toMatchObject({
        apiError: { kind: "network" },
      });
      await vi.advanceTimersByTimeAsync(30_000);
      await result;
    } finally {
      vi.useRealTimers();
    }
  });

  it("错误响应 → 抛带 status / apiError 的错误；挤号触发已注册的处理器", async () => {
    const fetchMock = vi.fn(async () => ({
      status: 409,
      ok: false,
      json: async () => ({ reason: "session_superseded", takeover: { device_name: "iPad" } }),
    }) as unknown as Response);
    vi.stubGlobal("fetch", fetchMock);

    const handler = vi.fn();
    setSupersedeHandler(handler);

    const request = createRequest("");
    await expect(request("/x/")).rejects.toMatchObject({
      status: 409,
      apiError: { kind: "session_superseded" },
    });
    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler.mock.calls[0][0]).toMatchObject({
      kind: "session_superseded",
      takeover: { device_name: "iPad" },
    });
  });

  it("邮箱后缀被拦 → 抛 apiError.kind=email_domain_not_allowed（不触发挤号）", async () => {
    const fetchMock = vi.fn(async () => ({
      status: 400,
      ok: false,
      json: async () => ({
        error: EMAIL_DOMAIN_BLOCKED_MESSAGE,
        reason: "email_domain_not_allowed",
        domain: "gmail.com",
      }),
    }) as unknown as Response);
    vi.stubGlobal("fetch", fetchMock);

    const handler = vi.fn();
    setSupersedeHandler(handler);

    const request = createRequest("/auth");
    await expect(request("/verification/email/bind/", { method: "POST" })).rejects.toMatchObject({
      status: 400,
      apiError: { kind: "email_domain_not_allowed", domain: "gmail.com" },
    });
    expect(handler).not.toHaveBeenCalled();
  });
});
