import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";

import { api } from "../api/client";
import { songApi, type SongDraw } from "../api/song";

vi.mock("../components/AppShell", () => ({
  default: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}));

vi.mock("../api/client", () => ({
  api: { me: vi.fn() },
}));

import SongBroadcastPage from "../pages/song/SongBroadcastPage";

function makeDraw(overrides: Partial<SongDraw> = {}): SongDraw {
  return {
    id: 1,
    week: { iso_year: 2026, iso_week: 51 },
    slot_index: 1,
    grade: "高一",
    class_name: "3班",
    scheduled_date: "2026-12-19",
    status: "scheduled",
    status_label: "已排期",
    deferred_from: null,
    note: "",
    undo_action: "",
    can_undo_played: false,
    song: {
      id: 11,
      title: "晴天",
      artist: "周杰伦",
      platform: "netease",
      platform_label: "网易云音乐",
      url: "https://music.163.com/song?id=1",
      student_name: "张三",
    },
    ...overrides,
  };
}

function mockBroadcast(payload: {
  draws: SongDraw[];
  next_day: { date: string; draws: SongDraw[] } | null;
}) {
  vi.spyOn(api, "me").mockResolvedValue({
    user: { permissions: { can_broadcast_songrequest: true } },
  } as never);
  vi.spyOn(songApi, "broadcastToday").mockResolvedValue({
    season: {
      id: 1, name: "2026-2027 第一学期", start_date: "2026-09-01",
      end_date: "2027-01-20", run_weekdays: [1, 2, 3, 4, 5],
      status: "active", status_label: "进行中",
    },
    date: "2026-12-19",
    running: true,
    stopped: false,
    draws: payload.draws,
    next_day: payload.next_day,
  });
}

describe("广播台：下一跑操日待播放曲目", () => {
  afterEach(() => vi.restoreAllMocks());

  it("下一跑操日无落库排期时显示日期与待抽取", async () => {
    mockBroadcast({ draws: [], next_day: { date: "2026-12-21", draws: [] } });
    render(<SongBroadcastPage />);
    await screen.findByText("2026-12-21");
    expect(screen.getByText(/待抽取/)).toBeTruthy();
  });

  it("展示下一跑操日已落库的曲目与打开链接播放", async () => {
    const nextDraw = makeDraw({
      id: 2,
      scheduled_date: "2026-12-21",
      grade: "高二",
      class_name: "5班",
      song: {
        id: 12,
        title: "稻香",
        artist: "周杰伦",
        platform: "qq",
        platform_label: "QQ音乐",
        url: "https://y.qq.com/n/ryqq/songDetail/1",
        student_name: "李四",
      },
    });
    mockBroadcast({ draws: [], next_day: { date: "2026-12-21", draws: [nextDraw] } });
    render(<SongBroadcastPage />);
    await screen.findByText("稻香");
    expect(screen.getByText("高二")).toBeTruthy();
    expect(screen.getByText("5班")).toBeTruthy();
    const link = screen.getByRole("link", { name: "打开链接播放" }) as HTMLAnchorElement;
    expect(link.href).toBe("https://y.qq.com/n/ryqq/songDetail/1");
  });

  it("今日未播完时先显示今日剩余，再显示下一跑操日", async () => {
    const todayDraw = makeDraw({ id: 1, grade: "高一" });
    const nextDraw = makeDraw({
      id: 2, grade: "高二", scheduled_date: "2026-12-21",
      song: {
        id: 13, title: "夜曲", artist: "周杰伦", platform: "netease",
        platform_label: "网易云音乐", url: "https://music.163.com/song?id=2",
        student_name: "王五",
      },
    });
    mockBroadcast({ draws: [todayDraw], next_day: { date: "2026-12-21", draws: [nextDraw] } });
    render(<SongBroadcastPage />);
    await screen.findByText("今日剩余（1）");
    const html = document.body.textContent || "";
    expect(html.indexOf("今日剩余")).toBeGreaterThan(-1);
    expect(html.indexOf("今日剩余")).toBeLessThan(html.indexOf("下一跑操日"));
    await waitFor(() => expect(screen.getByText(/夜曲/)).toBeTruthy());
  });

  it("学期已无后续跑操日时给出提示", async () => {
    mockBroadcast({ draws: [], next_day: null });
    render(<SongBroadcastPage />);
    await screen.findByText(/本学期已没有后续跑操日/);
  });
});
