import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { api } from "../api/client";
import { songApi, type SongSubmission } from "../api/song";
import SongManagePage from "../pages/song/SongManagePage";

vi.mock("../components/AppShell", () => ({
  default: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}));
vi.mock("../api/client", () => ({ api: { me: vi.fn() } }));

const row: SongSubmission = {
  id: 77, title: "晴天", artist: "周杰伦", status: "manual_pending", status_label: "待人工审核",
  platform: "netease", platform_label: "网易云音乐", url: "https://music.example/song",
  ai_comment: "原审核意见", review_note: "", created_at: "", played_at: null,
  can_withdraw: false, can_appeal: false, appeal_requested: true,
};
const job = { submission_id: 77, job_id: "a", status: "running", detail: "" } as const;

async function open(first = row, writable = true) {
  vi.mocked(api.me).mockResolvedValue({ user: { permissions: { can_review_songrequest: true } } } as never);
  vi.spyOn(songApi, "reviewQueue").mockResolvedValue({
    season: null, writable, count: 2,
    results: [first, { ...row, id: 78, title: "另一首", ai_retryable: true }],
  });
  vi.useFakeTimers();
  await act(async () => { render(<SongManagePage />); });
  return screen.getAllByRole("article").map((el) => within(el));
}

describe("审核队列单曲 AI 重审", () => {
  afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

  it("取消不发起，确认后只更新目标卡片并保留人工输入", async () => {
    const start = vi.spyOn(songApi, "startSubmissionRereview").mockResolvedValue(job);
    const poll = vi.spyOn(songApi, "getSubmissionRereview").mockResolvedValue({
      ...job, status: "succeeded", detail: "已更新", result: { ...row, ai_comment: "新意见", ai_confidence: 0.93 },
    });
    const [first, second] = await open();
    const input = first.getByRole("textbox") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "保留草稿" } });
    fireEvent.click(first.getByText("AI 重审"));
    expect(screen.getByRole("alertdialog", { name: /晴天/ })).toBeTruthy();
    fireEvent.click(screen.getByText("取消"));
    expect(start).not.toHaveBeenCalled();
    fireEvent.click(first.getByText("AI 重审"));
    await act(async () => { fireEvent.click(screen.getByText("确认重审")); });
    expect(start).toHaveBeenCalledWith(77);
    expect((first.getByText("AI 重审中…") as HTMLButtonElement).disabled).toBe(true);
    expect((second.getByText("AI 重审") as HTMLButtonElement).disabled).toBe(false);
    expect(second.getByText("重试 AI 初审")).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(poll).toHaveBeenCalledWith(77, "a");
    expect(first.getByText(/新意见/)).toBeTruthy();
    expect(first.getByText(/0.93/)).toBeTruthy();
    expect(input.value).toBe("保留草稿");
    expect(songApi.reviewQueue).toHaveBeenCalledTimes(1);
  });

  it("恢复任务，网络异常退避，重审失败保留意见并停止轮询", async () => {
    const poll = vi.spyOn(songApi, "getSubmissionRereview").mockRejectedValueOnce(new Error())
      .mockResolvedValue({ ...job, status: "failed", detail: "重审失败" });
    const [first] = await open({ ...row, ai_rereview: job });
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(first.getByText(/稍后自动重试/)).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(poll).toHaveBeenCalledTimes(2);
    expect(first.getByText("重审失败")).toBeTruthy();
    expect(first.getByText(/原审核意见/)).toBeTruthy();
    expect(first.getByText("AI 重审")).toBeTruthy();
  });

  it("只读学期不提供重审操作", async () => {
    await open(row, false);
    expect(screen.queryByText("AI 重审")).toBeNull();
  });
});
