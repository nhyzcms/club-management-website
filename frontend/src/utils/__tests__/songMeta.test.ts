import { describe, expect, it } from "vitest";
import {
  detectSongLink,
  duplicateReason,
  metadataMatches,
  normalizeArtist,
  normalizeTitle,
  type KnownTrack,
} from "../songMeta";

function linkOf(url: string) {
  const result = detectSongLink(url);
  if (!result.ok) throw new Error(`expected valid link: ${url} (${result.error})`);
  return result.link;
}

const DAY = 24 * 60 * 60 * 1000;

function track(overrides: Partial<KnownTrack> = {}): KnownTrack {
  return {
    title: "晴天",
    artist: "周杰伦",
    url_key: "netease:1",
    status: "approved",
    played_at: null,
    ...overrides,
  };
}

describe("detectSongLink", () => {
  it("识别网易云单曲（含 #/song 片段）", () => {
    expect(linkOf("https://music.163.com/song?id=123456").urlKey).toBe("netease:123456");
    expect(linkOf("https://music.163.com/#/song?id=123456").urlKey).toBe("netease:123456");
    expect(linkOf("https://music.163.com/song?id=123456").platformLabel).toBe("网易云音乐");
  });

  it("识别 QQ 音乐单曲", () => {
    const link = linkOf("https://y.qq.com/n/ryqq/songDetail/003abcDEF");
    expect(link.platform).toBe("qq");
    expect(link.urlKey).toBe("qq:003abcDEF");
  });

  it("识别酷狗单曲", () => {
    const link = linkOf("https://www.kugou.com/mixsong/abcdef1234567890.html");
    expect(link.platform).toBe("kugou");
    expect(link.urlKey).toBe("kugou:abcdef1234567890");
  });

  it("拒绝歌单 / 榜单 / 短视频 / QQ 短链", () => {
    for (const url of [
      "https://music.163.com/playlist?id=123",
      "https://y.qq.com/n/ryqq/playlist/123",
      "https://www.douyin.com/video/123",
      "https://www.bilibili.com/video/BV1xx",
      "https://c6.y.qq.com/base/fcgi-bin/u?__=abc",
    ]) {
      expect(detectSongLink(url).ok).toBe(false);
    }
  });

  it("非 http(s) 开头直接拒绝", () => {
    expect(detectSongLink("music.163.com/song?id=1").ok).toBe(false);
    expect(detectSongLink("").ok).toBe(false);
  });
});

describe("normalize", () => {
  it("歌名归一化剥掉版本后缀与标点", () => {
    expect(normalizeTitle("晴天 (Live)")).toBe(normalizeTitle("晴天"));
    expect(normalizeTitle("《晴天》")).toBe(normalizeTitle("晴天"));
    expect(normalizeTitle("Song (Remix)")).toBe(normalizeTitle("Song"));
  });

  it("演唱者归一化消除顺序与分隔符差异", () => {
    expect(normalizeArtist("周杰伦 / 方文山")).toBe(normalizeArtist("方文山、周杰伦"));
    expect(normalizeArtist("A feat. B")).toBe(normalizeArtist("B/A"));
  });
});

describe("duplicateReason", () => {
  const now = Date.parse("2026-12-11T00:00:00+08:00");

  it("活跃投稿按元数据命中", () => {
    const reason = duplicateReason("晴天", "周杰伦", "", [track()], now);
    expect(reason).toContain("待播池");
  });

  it("近 30 天播放过命中，超过 30 天不命中", () => {
    const recent = track({
      status: "played",
      url_key: "netease:2",
      played_at: new Date(now - 10 * DAY).toISOString(),
    });
    expect(duplicateReason("晴天", "周杰伦", "", [recent], now)).toContain("30 天");

    const old = { ...recent, played_at: new Date(now - 45 * DAY).toISOString() };
    expect(duplicateReason("晴天", "周杰伦", "", [old], now)).toBe("");
  });

  it("同曲目链接命中", () => {
    const reason = duplicateReason("别的名字", "别的歌手", "netease:1", [track()], now);
    expect(reason).toContain("待播池");
  });

  it("驳回 / 撤回的历史不算重复", () => {
    const rejected = track({ status: "rejected" });
    expect(duplicateReason("晴天", "周杰伦", "", [rejected], now)).toBe("");
  });
});

describe("metadataMatches", () => {
  it("归一化后一致即通过", () => {
    expect(metadataMatches("晴天", "周杰伦", "晴天 (Live)", "周杰伦")).toBe(true);
    expect(metadataMatches("晴天", "周杰伦", "七里香", "周杰伦")).toBe(false);
    expect(metadataMatches("晴天", "周杰伦 / 方文山", "晴天", "方文山、周杰伦")).toBe(true);
  });
});
