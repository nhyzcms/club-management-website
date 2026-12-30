import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import AuditTab from "../song/admin/AuditTab";
import { fmtDateTime } from "../song/admin/pure";

vi.mock("../../api/song", () => ({
  songApi: { audit: vi.fn() },
}));

import { songApi, type SongAuditLog } from "../../api/song";

const auditMock = vi.mocked(songApi.audit);

const ROWS: SongAuditLog[] = [
  {
    id: 1,
    action: "approve",
    action_label: "人工通过",
    actor: "王老师",
    target_type: "submission",
    target_id: 12,
    song: { song_name: "晴天", student_name: "小明", grade: "高一", class_name: "1班" },
    decision: "通过",
    summary: {},
    review_change: null,
    created_at: "2026-12-19T15:04:05+08:00",
  },
  {
    id: 2,
    action: "reject",
    action_label: "人工驳回",
    actor: "李老师",
    target_type: "submission",
    target_id: 15,
    song: { song_name: "歌曲", student_name: "小红" },
    decision: "不通过",
    summary: { 来源: "待播队列" },
    review_change: {
      id: 15, status_label: "审核未通过", version: "2026-12-19T15:05:00+08:00", action: null,
    },
    created_at: "2026-12-19T15:05:00+08:00",
  },
  {
    id: 3,
    action: "ai_test",
    action_label: "测试 AI 连接",
    actor: "系统",
    target_type: "",
    target_id: null,
    song: null,
    decision: "",
    summary: {},
    review_change: null,
    created_at: "2026-12-19T15:06:00+08:00",
  },
];

beforeEach(() => {
  auditMock.mockReset();
  auditMock.mockResolvedValue({
    season: null,
    total: ROWS.length,
    page: 1,
    page_size: 50,
    results: ROWS,
  });
});

describe("AuditTab 详情弹窗", () => {
  it("点击条目打开详情，展示歌曲名、投稿人和当时的审核结果", async () => {
    render(<AuditTab seasonId={1} onError={vi.fn()} />);
    const label = await screen.findByText("王老师");
    fireEvent.click(label);
    const dialog = screen.getByRole("dialog", { name: "审计详情" });
    expect(within(dialog).getByText("投稿 #12")).toBeInTheDocument();
    expect(within(dialog).getByText("晴天")).toBeInTheDocument();
    expect(within(dialog).getByText("小明 · 高一 · 1班")).toBeInTheDocument();
    expect(within(dialog).getByText("通过")).toBeInTheDocument();
    expect(dialog.querySelector("pre")).toBeNull();
    expect(within(dialog).queryByText(/原始 JSON|复制 JSON/)).toBeNull();
  });

  it("待播后被驳回的记录显示来源，隐藏改判入口", async () => {
    render(<AuditTab seasonId={1} onError={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "查看「人工驳回」审计详情" }));
    const dialog = screen.getByRole("dialog", { name: "审计详情" });
    expect(within(dialog).getByText("待播队列")).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: /改为/ })).toBeNull();
  });

  it("非单曲记录可打开详情，只显示基本信息", async () => {
    render(<AuditTab seasonId={1} onError={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "查看「测试 AI 连接」审计详情" }));
    const dialog = screen.getByRole("dialog", { name: "审计详情" });
    expect(within(dialog).getByText("系统")).toBeInTheDocument();
    expect(within(dialog).queryByText("投稿人")).toBeNull();
  });

  it("Esc / 遮罩 / 关闭按钮都能关闭弹窗", async () => {
    render(<AuditTab seasonId={1} onError={() => {}} />);
    await waitFor(() => expect(screen.getByText("王老师")).toBeInTheDocument());

    const openRow = () => fireEvent.click(screen.getByRole("button", { name: "查看「人工通过」审计详情" }));

    openRow();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    openRow();
    fireEvent.click(screen.getByRole("dialog").parentElement!);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    openRow();
    fireEvent.click(screen.getByRole("button", { name: "关闭详情弹窗" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
});

it("审计详情时间保留秒", () => {
  expect(fmtDateTime("2026-12-19T15:04:05+08:00")).toMatch(/^2026-12-19 \d{2}:\d{2}:05$/);
});
