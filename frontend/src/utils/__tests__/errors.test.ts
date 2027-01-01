import { describe, expect, it } from "vitest";

import { errKind, errMessage, errName, errStatus, isForbidden } from "../errors";

describe("utils/errors", () => {
  it("解析 fetch 包装错误的 message / status / apiError", () => {
    const err = {
      message: "用户名或密码错误",
      status: 400,
      apiError: { kind: "http" },
    };
    expect(errMessage(err)).toBe("用户名或密码错误");
    expect(errStatus(err)).toBe(400);
    expect(errKind(err)).toBe("http");
    expect(isForbidden(err)).toBe(false);
  });

  it("网络错误与无权限错误给出固定文案", () => {
    expect(errMessage({ apiError: { kind: "network" } })).toBe("网络异常，请稍后重试。");
    expect(errMessage({ apiError: { kind: "forbidden" } })).toBe("没有权限执行该操作。");
    expect(isForbidden({ apiError: { kind: "forbidden" } })).toBe(true);
  });

  it("无消息时按 status / fallback 收口", () => {
    expect(errMessage({ status: 500 })).toBe("请求失败（500）");
    expect(errMessage({ message: "  " }, "加载失败")).toBe("加载失败");
    expect(errMessage("直接字符串")).toBe("直接字符串");
    expect(errMessage(null)).toBe("操作失败，请稍后重试。");
  });

  it("errName 只取字符串 name", () => {
    expect(errName({ name: "NotAllowedError" })).toBe("NotAllowedError");
    expect(errName(null)).toBe("");
  });
});
