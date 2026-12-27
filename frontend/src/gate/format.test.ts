import { describe, expect, it } from "vitest";

import { formatRemaining } from "./format";

describe("formatRemaining", () => {
  it("formats seconds below a minute", () => {
    expect(formatRemaining(0)).toBe("0 秒");
    expect(formatRemaining(42)).toBe("42 秒");
  });

  it("formats minutes and seconds", () => {
    expect(formatRemaining(60)).toBe("1 分钟");
    expect(formatRemaining(125)).toBe("2 分 5 秒");
    expect(formatRemaining(3599)).toBe("59 分 59 秒");
  });

  it("formats hours", () => {
    expect(formatRemaining(3600)).toBe("1 小时");
    expect(formatRemaining(3660)).toBe("1 小时 1 分钟");
  });

  it("clamps negative values", () => {
    expect(formatRemaining(-5)).toBe("0 秒");
  });
});
