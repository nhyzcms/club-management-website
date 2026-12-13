import { afterEach, describe, expect, it, vi } from "vitest";
import { versionApi } from "../version";
import { getCSRFToken, resetCSRFCookieName } from "../shared";

const okJson = (data: unknown) =>
  ({ status: 200, ok: true, json: async () => data }) as unknown as Response;

// 生产与 test 同主机名、cookie 不按端口隔离：两套 csrftoken / test_csrftoken 会共存。
// 前端靠 /version/ 下发的名字精确读取，这里验证接线确实生效。
describe("versionApi.get 记住本环境的 CSRF cookie 名", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    resetCSRFCookieName();
    for (const name of ["csrftoken", "test_csrftoken"]) {
      document.cookie = `${name}=; expires=Thu, 01 Jan 1970 00:00:00 GMT`;
    }
  });

  it("test 环境下读 test_csrftoken，不会串到生产的 csrftoken", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        okJson({ version: "1.6.0", environment: "test", csrf_cookie_name: "test_csrftoken" }),
      ),
    );
    document.cookie = "csrftoken=prod-token";
    document.cookie = "test_csrftoken=test-token";

    await versionApi.get();

    expect(getCSRFToken()).toBe("test-token");
  });

  it("生产环境下读 csrftoken", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        okJson({ version: "1.6.0", environment: "production", csrf_cookie_name: "csrftoken" }),
      ),
    );
    document.cookie = "csrftoken=prod-token";
    document.cookie = "test_csrftoken=test-token";

    await versionApi.get();

    expect(getCSRFToken()).toBe("prod-token");
  });
});
