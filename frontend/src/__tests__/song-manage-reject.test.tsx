import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import { api } from "../api/client";
import {
  songApi,
  type SongConfig,
  type SongQueueState,
  type SongSeasonSummary,
  type SongSubmission,
} from "../api/song";

vi.mock("../components/AppShell", () => ({
  default: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}));

vi.mock("../api/client", () => ({
  api: { me: vi.fn() },
}));

import SongManagePage from "../pages/song/SongManagePage";

const seasonSummary: SongSeasonSummary = {
  id: 1,
  name: "2026-2027 第一学期",
  start_date: "2026-09-01",
  end_date: "2027-01-20",
  run_weekdays: [1, 2, 3, 4, 5],
  status: "active",
  status_label: "进行中",
  is_active: true,
  writable: true,
  counts: { students: 2, submissions: 2, played: 0, classes: 8, covered_classes: 1 },
};

const config: SongConfig = {
  season: seasonSummary,
  writable: true,
  announcement: null,
  grades: [{
    id: 11,
    key: "g1",
    label: "高一",
    sort: 0,
    round_no: 1,
    active: true,
    classes: [{ id: 1, name: "1班", sort: 1, active: true }],
  }],
  rule: null,
  ai: { configured: false, enabled: false, model: "" },
  inherited_from: null,
  previous_structure: null,
  can_undo: false,
};

const poolSubmission: SongSubmission = {
  id: 77,
  title: "晴天",
  artist: "周杰伦",
  platform: "netease",
  platform_label: "网易云音乐",
  url: "https://music.example/sunny",
  status: "approved",
  status_label: "已通过",
  ai_comment: "",
  review_note: "",
  created_at: "2026-12-28T10:00:00+08:00",
  played_at: null,
  can_withdraw: false,
  can_appeal: false,
  student: { id: 3, real_name: "张三", grade: "高一", grade_key: "g1", class_name: "1班" },
};

const queueState: SongQueueState = {
  season: seasonSummary,
  target_size: 2,
  queued_count: 1,
  queue: [{
    id: 41,
    position: 1,
    grade: "高一",
    class_name: "1班",
    status: "queued",
    status_label: "待播",
    note: "",
    replaces: null,
    created_at: "2026-12-28T10:00:00+08:00",
    played_at: null,
    decided_at: null,
    song: {
      id: 77,
      title: "晴天",
      artist: "周杰伦",
      platform: "netease",
      platform_label: "网易云音乐",
      url: "https://music.example/sunny",
      student_name: "张三",
    },
  }],
  recent: [],
  export_changed: false,
  last_export_at: null,
  last_queued_grade: "高一",
  pool_count: 1,
};

async function renderPage(permissions: Record<string, boolean> = { can_manage_songrequest: true }) {
  vi.spyOn(api, "me").mockResolvedValue({ user: { permissions } } as never);
  vi.spyOn(songApi, "adminSeasons").mockResolvedValue({ active_id: 1, seasons: [seasonSummary] });
  vi.spyOn(songApi, "adminConfig").mockResolvedValue(config);
  vi.spyOn(songApi, "reviewQueue").mockResolvedValue({
    season: seasonSummary, writable: true, count: 0, results: [],
  });
  render(<SongManagePage />);
  await screen.findAllByRole("button", { name: /待播队列|审核队列/ });
}

describe("点歌管理：待播池与待播队列的审核不通过", () => {
  afterEach(() => vi.restoreAllMocks());

  it("待播池驳回必须填写理由，成功后移除该投稿并提示学生将收到结果", async () => {
    const reject = vi.spyOn(songApi, "poolReject").mockResolvedValue({ submission: poolSubmission });
    vi.spyOn(songApi, "pool").mockResolvedValue({
      season: seasonSummary, total: 1, results: [poolSubmission],
    });
    await renderPage();

    fireEvent.click(screen.getByRole("button", { name: "待播池" }));
    await screen.findByText("待播池（1）");
    fireEvent.click(screen.getByRole("button", { name: "审核不通过" }));

    const dialog = screen.getByRole("alertdialog", { name: /审核不通过.*晴天/ });
    expect(within(dialog).getByText(/不会自动把其它候选排入待播队列/)).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "确认不通过" }));
    expect(within(dialog).getByRole("alert").textContent).toBe("不通过必须填写理由");
    expect(reject).not.toHaveBeenCalled();

    fireEvent.change(within(dialog).getByRole("textbox", { name: /不通过理由/ }), {
      target: { value: "  歌词不合适  " },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "确认不通过" }));

    await waitFor(() => expect(reject).toHaveBeenCalledWith(77, "歌词不合适"));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    expect(screen.getByText(/已将《晴天》标记为审核不通过/)).toBeTruthy();
    expect(screen.getByText("待播池（0）")).toBeTruthy();
  });

  it("待播队列驳回提交理由并直接使用返回的新队列", async () => {
    const rejected = {
      ...queueState.queue[0],
      status: "rejected",
      status_label: "审核不通过",
      note: "不适合校园播放",
    };
    const updated: SongQueueState = {
      ...queueState,
      queued_count: 0,
      queue: [],
      recent: [rejected],
      pool_count: 0,
    };
    vi.spyOn(songApi, "queue").mockResolvedValue(queueState);
    const reject = vi.spyOn(songApi, "queueReject").mockResolvedValue(updated);
    const redraw = vi.spyOn(songApi, "queueRedraw");
    await renderPage();

    fireEvent.click(screen.getByRole("button", { name: "待播队列" }));
    await screen.findByText("晴天");
    fireEvent.click(screen.getByRole("button", { name: "审核不通过" }));
    const dialog = screen.getByRole("alertdialog", { name: /审核不通过.*晴天/ });
    expect(within(dialog).getByText(/优先在原位置补入同年级候选/)).toBeTruthy();
    const note = within(dialog).getByRole("textbox", { name: /不通过理由/ }) as HTMLTextAreaElement;
    expect(note.maxLength).toBe(300);

    fireEvent.change(note, { target: { value: "  不适合校园播放  " } });
    fireEvent.click(within(dialog).getByRole("button", { name: "确认不通过" }));

    await waitFor(() => expect(reject).toHaveBeenCalledWith(41, "不适合校园播放"));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    expect(screen.getByText(/已将《晴天》移出待播队列并标记为审核不通过/)).toBeTruthy();
    expect(screen.getByText(/审核不通过 · 不适合校园播放/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "重抽" })).toBeNull();
    expect(redraw).not.toHaveBeenCalled();
  });

  it("仅有审核权限的教师也可以在待播池驳回", async () => {
    vi.spyOn(songApi, "pool").mockResolvedValue({
      season: seasonSummary, total: 1, results: [poolSubmission],
    });
    await renderPage({ can_review_songrequest: true });

    fireEvent.click(screen.getByRole("button", { name: "待播池" }));
    await screen.findByText("待播池（1）");
    expect(screen.getByRole("button", { name: "审核不通过" })).toBeTruthy();
  });
});
