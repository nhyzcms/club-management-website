import { beforeEach, describe, expect, it, vi } from "vitest";
import { cachedRequest, clearAppShellDataCache, invalidateCachedRequest, peekCached } from "../appShellData";

beforeEach(() => {
  clearAppShellDataCache();
});

describe("appShellData", () => {
  it("TTL 内返回缓存且不再调用 load", async () => {
    const load = vi.fn(async () => 7);
    expect(await cachedRequest("inbox", load, { ttlMs: 1000 })).toBe(7);
    expect(peekCached<number>("inbox", 1000)).toBe(7);
    expect(await cachedRequest("inbox", load, { ttlMs: 1000 })).toBe(7);
    expect(load).toHaveBeenCalledTimes(1);
  });

  it("并发调用单飞合并", async () => {
    let resolve!: (n: number) => void;
    const load = vi.fn(() => new Promise<number>((r) => { resolve = r; }));
    const p1 = cachedRequest("dm", load);
    const p2 = cachedRequest("dm", load);
    expect(load).toHaveBeenCalledTimes(1);
    resolve(3);
    await expect(Promise.all([p1, p2])).resolves.toEqual([3, 3]);
  });

  it("force 忽略 TTL 重新加载", async () => {
    const load = vi.fn(async () => 1);
    await cachedRequest("notif", load, { ttlMs: 60_000 });
    load.mockResolvedValueOnce(9);
    expect(await cachedRequest("notif", load, { ttlMs: 60_000, force: true })).toBe(9);
    expect(peekCached<number>("notif", 60_000)).toBe(9);
    expect(load).toHaveBeenCalledTimes(2);
  });

  it("编辑使旧请求失效，即使它比编辑后的请求更晚返回", async () => {
    let resolve!: (text: string) => void;
    const old = cachedRequest("public:about-overview", () => new Promise<string>((done) => { resolve = done; }));
    invalidateCachedRequest("public:about-overview");
    await cachedRequest("public:about-overview", async () => "已编辑");
    resolve("旧内容");
    await old;
    expect(peekCached("public:about-overview")).toBe("已编辑");
  });

  it("null 也能缓存（横幅无内容）", async () => {
    const load = vi.fn(async () => null);
    expect(await cachedRequest<null>("banner", load)).toBeNull();
    expect(peekCached<null>("banner")).toBeNull();
    expect(await cachedRequest<null>("banner", load)).toBeNull();
    expect(load).toHaveBeenCalledTimes(1);
  });

  it("失败不污染缓存且保留旧值", async () => {
    await cachedRequest("x", async () => 5, { ttlMs: 1 });
    const load = vi.fn(async () => { throw new Error("boom"); });
    await expect(cachedRequest("x", load, { force: true })).rejects.toThrow("boom");
    // 旧值仍在（TTL 到期但未被错误结果覆盖）
    expect(peekCached<number>("x", 0)).toBeUndefined();
    expect(peekCached<number>("x", 60_000)).toBe(5);
  });
});
