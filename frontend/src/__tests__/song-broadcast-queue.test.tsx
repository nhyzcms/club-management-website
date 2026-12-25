import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

import { api } from "../api/client";
import { songApi, type SongBroadcastQueue, type SongQueueItem } from "../api/song";

vi.mock("../components/AppShell", () => ({
  default: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}));

vi.mock("../api/client", () => ({
  api: { me: vi.fn() },
}));

import SongBroadcastPage from "../pages/song/SongBroadcastPage";

function makeItem(overrides: Partial<SongQueueItem> = {}): SongQueueItem {
  return {
    id: 1,
    position: 1,
    grade: "高一",
    class_name: "3班",
    status: "queued",
    status_label: "待播",
    note: "",
    replaces: null,
    created_at: "2026-12-20T10:00:00Z",
    played_at: null,
    decided_at: null,
    song: {
      id: 11, title: "晴天", artist: "周杰伦", platform: "netease",
      platform_label: "网易云音乐", url: "https://music.163.com/song?id=1", student_name: "张三",
    },
    ...overrides,
  };
}

function mockQueue(payload: Partial<SongBroadcastQueue>) {
  vi.spyOn(api, "me").mockResolvedValue({
    user: { permissions: { can_broadcast_songrequest: true } },
  } as never);
  vi.spyOn(songApi, "broadcastQueue").mockResolvedValue({
    season: {
      id: 1, name: "2026-2027 第一学期", start_date: "2026-09-01",
      end_date: "2027-01-20", run_weekdays: [1, 2, 3, 4, 5],
      status: "active", status_label: "进行中",
    },
    date: "2026-12-21",
    running: true,
    queue: [],
    played_today: [],
    recent_invalid: [],
    export_changed: false,
    ...payload,
  });
}

describe("广播台：待播队列", () => {
  afterEach(() => vi.restoreAllMocks());

  it("队首卡片展示歌曲并支持确认已播放", async () => {
    const head = makeItem();
    mockQueue({ queue: [head] });
    const action = vi.spyOn(songApi, "broadcastQueueAction").mockResolvedValue({} as never);
    vi.spyOn(window, "confirm").mockReturnValue(true);
    render(<SongBroadcastPage />);
    await screen.findByText("晴天");
    const link = screen.getByRole("link", { name: "打开链接播放" }) as HTMLAnchorElement;
    expect(link.href).toBe("https://music.163.com/song?id=1");
    fireEvent.click(screen.getByRole("button", { name: "已播放" }));
    await waitFor(() => expect(action).toHaveBeenCalledWith(1, "played"));
  });

  it("队列其余条目显示在「接下来」里", async () => {
    const first = makeItem();
    const second = makeItem({
      id: 2, position: 2, grade: "高二", class_name: "5班",
      song: {
        id: 12, title: "稻香", artist: "周杰伦", platform: "qq", platform_label: "QQ音乐",
        url: "https://y.qq.com/n/ryqq/songDetail/1", student_name: "李四",
      },
    });
    mockQueue({ queue: [first, second] });
    render(<SongBroadcastPage />);
    await screen.findByText("接下来（1）");
    expect(screen.getByText("稻香")).toBeTruthy();
    expect(screen.getByText("高二")).toBeTruthy();
  });

  it("今日已播可撤销最近一次播放", async () => {
    const played = makeItem({
      id: 3, position: 0, status: "played", status_label: "已播放",
      played_at: "2026-12-21T00:30:00Z", can_undo_played: true,
    });
    mockQueue({ played_today: [played] });
    const undo = vi.spyOn(songApi, "broadcastQueueUndo").mockResolvedValue({} as never);
    vi.spyOn(window, "confirm").mockReturnValue(true);
    render(<SongBroadcastPage />);
    await screen.findByText("今日已播（1）");
    fireEvent.click(screen.getByRole("button", { name: "撤销播放" }));
    await waitFor(() => expect(undo).toHaveBeenCalledWith(3, "played"));
  });

  it("链接失效条目可撤销失效", async () => {
    const invalid = makeItem({
      id: 4, status: "invalid", status_label: "链接失效", note: "播放当日链接失效",
      can_undo_invalid: true,
    });
    mockQueue({ recent_invalid: [invalid] });
    render(<SongBroadcastPage />);
    await screen.findByText("最近链接失效");
    expect(screen.getByRole("button", { name: "撤销失效" })).toBeTruthy();
  });

  it("队列为空时给出提示", async () => {
    mockQueue({ queue: [] });
    render(<SongBroadcastPage />);
    await screen.findByText(/待播队列为空/);
  });

  it("导出后变化时提示重新导出", async () => {
    mockQueue({ export_changed: true });
    render(<SongBroadcastPage />);
    await screen.findByText(/待播歌单已变化/);
  });
});
