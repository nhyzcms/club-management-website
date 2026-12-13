import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { songApi, type SongAIConfig, type SongSubmission } from "../api/song";
import AITab from "../components/song/admin/AITab";
import SongRejectModal from "../components/song/SongRejectModal";

function aiConfig(overrides: Partial<SongAIConfig> = {}): SongAIConfig {
  return {
    configured: true,
    enabled: true,
    ready: true,
    base_url: "https://opencode.ai/zen/go/v1",
    model: "deepseek-v4.1-flash",
    extra_headers: {},
    timeout_seconds: 60,
    temperature: 0,
    prompt_prefix: "",
    api_key_set: true,
    warnings: [],
    ...overrides,
  };
}

function submission(overrides: Partial<SongSubmission> = {}): SongSubmission {
  return {
    id: 1,
    title: "晴天",
    artist: "周杰伦",
    platform: "netease",
    platform_label: "网易云音乐",
    url: "https://music.163.com/song?id=1",
    status: "ai_rejected",
    status_label: "初审未通过",
    ai_comment: "歌曲节奏偏慢，不适合跑操",
    review_note: "",
    created_at: "2026-12-13T00:00:00+08:00",
    updated_at: "2026-12-13T00:01:00+08:00",
    played_at: null,
    can_withdraw: false,
    can_appeal: true,
    ...overrides,
  };
}

describe("点歌 AI 配置", () => {
  afterEach(() => vi.restoreAllMocks());

  it("OpenCode-GO 预设自动填入 session 请求头并拉模型", async () => {
    vi.spyOn(songApi, "aiConfig").mockResolvedValue(aiConfig());
    const models = vi.spyOn(songApi, "aiModels").mockResolvedValue({
      ok: true,
      models: ["deepseek-v4.1-flash", "deepseek-v4-pro"],
    });
    render(<AITab onError={vi.fn()} onNotice={vi.fn()} />);
    await screen.findByDisplayValue("deepseek-v4.1-flash");
    const select = screen.getByRole("combobox", { name: "服务商预设" });
    fireEvent.change(select, { target: { value: "opencode-go" } });

    expect((screen.getByRole("combobox", { name: /模型 ID/ }) as HTMLInputElement).value).toBe(
      "deepseek-v4.1-flash",
    );
    fireEvent.click(screen.getByRole("button", { name: "展开高级选项" }));
    const headers = screen.getByRole("textbox", { name: /自定义请求头/ }) as HTMLTextAreaElement;
    expect(headers.value).toContain("x-opencode-session");
    expect(headers.value).toContain("x-opencode-client");
    await waitFor(() => expect(models).toHaveBeenCalledTimes(1));
    expect(models.mock.calls[0][0]).toMatchObject({
      base_url: "https://opencode.ai/zen/go/v1",
    });
    expect(JSON.stringify(models.mock.calls[0][0])).toContain("x-opencode-session");
  });

  it("已存 OpenCode 配置缺请求头时，体检可一键补全", async () => {
    vi.spyOn(songApi, "aiConfig").mockResolvedValue(aiConfig());
    render(<AITab onError={vi.fn()} onNotice={vi.fn()} />);
    const fix = await screen.findByRole("button", { name: /补全 OpenCode 请求头/ });
    fireEvent.click(fix);
    fireEvent.click(screen.getByRole("button", { name: "展开高级选项" }));
    const headers = screen.getByRole("textbox", { name: /自定义请求头/ }) as HTMLTextAreaElement;
    expect(headers.value).toContain("x-opencode-session");
    expect(headers.value).toContain("User-Agent");
  });
});

describe("审核不通过弹窗", () => {
  it("展示 AI 理由并支持申请复核 / 关闭", () => {
    const onAck = vi.fn();
    const onAppeal = vi.fn();
    const onViewMine = vi.fn();
    render(
      <SongRejectModal
        items={[submission()]}
        total={1}
        onAck={onAck}
        onAppeal={onAppeal}
        onViewMine={onViewMine}
      />,
    );
    expect(screen.getByText(/AI 初审：歌曲节奏偏慢/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "申请人工复核" }));
    expect(onAppeal).toHaveBeenCalledWith(1);
    fireEvent.click(screen.getByRole("button", { name: "查看我的投稿" }));
    expect(onViewMine).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "知道了" }));
    expect(onAck).toHaveBeenCalledTimes(1);
  });

  it("教师驳回展示教师理由，且没有可申请复核的按钮", () => {
    render(
      <SongRejectModal
        items={[submission({ status: "rejected", status_label: "审核未通过", review_note: "不适合校园播放", can_appeal: false })]}
        total={1}
        onAck={vi.fn()}
        onAppeal={vi.fn()}
        onViewMine={vi.fn()}
      />,
    );
    expect(screen.getByText(/教师审核：不适合校园播放/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "申请人工复核" })).toBeNull();
  });
});
