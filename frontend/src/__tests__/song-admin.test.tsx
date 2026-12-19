import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { songApi, type SongAIConfig, type SongSubmission } from "../api/song";
import AITab from "../components/song/admin/AITab";
import SubmissionsTab from "../components/song/admin/SubmissionsTab";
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

  it("打开页面自动拉模型列表，成功后模型只能下拉选", async () => {
    vi.spyOn(songApi, "aiConfig").mockResolvedValue(aiConfig());
    const models = vi.spyOn(songApi, "aiModels").mockResolvedValue({
      ok: true,
      models: ["deepseek-v4.1-flash", "deepseek-v4-pro"],
    });
    render(<AITab onError={vi.fn()} onNotice={vi.fn()} />);
    await waitFor(() => expect(models).toHaveBeenCalledTimes(1));
    expect(models.mock.calls[0][0]).toMatchObject({ base_url: "https://opencode.ai/zen/go/v1" });

    const select = (await screen.findByRole("combobox", { name: /模型 ID/ })) as HTMLSelectElement;
    await waitFor(() => expect(select.value).toBe("deepseek-v4.1-flash"));
    // 拉到列表后不再有可自由输入的模型框
    expect(screen.queryByRole("textbox", { name: /模型 ID/ })).toBeNull();
    expect(Array.from(select.options).map((item) => item.value)).toEqual([
      "deepseek-v4.1-flash",
      "deepseek-v4-pro",
    ]);
  });

  it("模型列表拉取失败时退回手填", async () => {
    vi.spyOn(songApi, "aiConfig").mockResolvedValue(aiConfig());
    vi.spyOn(songApi, "aiModels").mockResolvedValue({
      ok: false,
      error: "该服务没有 /models 接口（HTTP 404）：请手动填写模型 ID",
    });
    render(<AITab onError={vi.fn()} onNotice={vi.fn()} />);
    const input = (await screen.findByRole("textbox", { name: /模型 ID/ })) as HTMLInputElement;
    expect(input.value).toBe("deepseek-v4.1-flash");
    expect(screen.getByText(/模型列表获取失败/)).toBeTruthy();
    fireEvent.change(input, { target: { value: "my-custom-model" } });
    expect(input.value).toBe("my-custom-model");
  });

  it("OpenCode-GO 预设自动填入 session 请求头并重新拉模型", async () => {
    vi.spyOn(songApi, "aiConfig").mockResolvedValue(aiConfig());
    const models = vi.spyOn(songApi, "aiModels").mockResolvedValue({
      ok: true,
      models: ["deepseek-v4.1-flash", "deepseek-v4-pro"],
    });
    render(<AITab onError={vi.fn()} onNotice={vi.fn()} />);
    // 等自动拉取结束（fieldset 在 loading 期间是 disabled 的）。
    const preset = await screen.findByRole("combobox", { name: "服务商预设" });
    await screen.findByRole("combobox", { name: /模型 ID/ });
    fireEvent.change(preset, { target: { value: "opencode-go" } });

    await waitFor(() => expect(models.mock.calls.length).toBeGreaterThanOrEqual(2));
    await waitFor(() =>
      expect(
        (screen.getByRole("combobox", { name: /模型 ID/ }) as HTMLSelectElement).value,
      ).toBe("deepseek-v4.1-flash"),
    );
    fireEvent.click(screen.getByRole("button", { name: "展开高级选项" }));
    const headers = screen.getByRole("textbox", { name: /自定义请求头/ }) as HTMLTextAreaElement;
    expect(headers.value).toContain("x-opencode-session");
    expect(headers.value).toContain("x-opencode-client");
    expect(JSON.stringify(models.mock.calls[models.mock.calls.length - 1][0])).toContain(
      "x-opencode-session",
    );
  });

  it("联网搜索配置可保存，搜索 Key 留空不提交", async () => {
    vi.spyOn(songApi, "aiConfig").mockResolvedValue(
      aiConfig({ search_provider: "tavily", search_api_key_set: true }),
    );
    vi.spyOn(songApi, "aiModels").mockResolvedValue({ ok: true, models: ["deepseek-v4.1-flash"] });
    const save = vi.spyOn(songApi, "saveAIConfig").mockResolvedValue(aiConfig());
    render(<AITab onError={vi.fn()} onNotice={vi.fn()} />);
    const provider = await screen.findByLabelText(/搜索服务预设/);
    fireEvent.change(provider, { target: { value: "bocha" } });
    const keyInput = screen.getByLabelText(/搜索 API Key/);
    fireEvent.change(keyInput, { target: { value: "bk-new" } });
    const steps = screen.getByLabelText(/Agent 最大轮数/);
    fireEvent.change(steps, { target: { value: "8" } });
    fireEvent.click(screen.getByRole("button", { name: "保存 AI 配置" }));
    await waitFor(() => expect(save).toHaveBeenCalled());
    expect(save.mock.calls[0][0]).toMatchObject({
      search_provider: "bocha",
      search_api_key: "bk-new",
      search_max_results: 5,
      agent_max_steps: 8,
    });
  });

  it("联网搜索未启用时体检显示可选且不影响就绪，测试搜索用草稿参数", async () => {
    vi.spyOn(songApi, "aiConfig").mockResolvedValue(
      aiConfig({ base_url: "https://api.deepseek.com/v1", model: "deepseek-flash", extra_headers: {} }),
    );
    vi.spyOn(songApi, "aiModels").mockResolvedValue({ ok: true, models: ["deepseek-flash"] });
    const search = vi.spyOn(songApi, "testAISearch").mockResolvedValue({
      ok: true,
      latency_ms: 18,
      count: 3,
      sample_title: "上海天气",
    });
    const onNotice = vi.fn();
    const onError = vi.fn();
    render(<AITab onError={onError} onNotice={onNotice} />);
    await waitFor(() => expect(screen.getByText("全部就绪")).toBeTruthy());
    expect(screen.getByText(/联网搜索（未启用，可选）/)).toBeTruthy();

    fireEvent.change(screen.getByLabelText(/搜索服务预设/), { target: { value: "tavily" } });
    fireEvent.change(screen.getByLabelText(/搜索 API Key/), { target: { value: "tv-key" } });
    fireEvent.click(screen.getByRole("button", { name: "测试搜索" }));
    await waitFor(() => expect(search).toHaveBeenCalled());
    expect(search.mock.calls[0][0]).toMatchObject({
      search_provider: "tavily",
      search_api_key: "tv-key",
    });
    await waitFor(() =>
      expect(onNotice).toHaveBeenCalledWith(expect.stringContaining("联网搜索联通正常")),
    );
  });

  it("联网搜索启用但缺 Key 时体检报缺项", async () => {
    vi.spyOn(songApi, "aiConfig").mockResolvedValue(
      aiConfig({
        base_url: "https://api.deepseek.com/v1",
        model: "deepseek-flash",
        extra_headers: {},
        search_provider: "tavily",
        search_api_key_set: false,
      }),
    );
    vi.spyOn(songApi, "aiModels").mockResolvedValue({ ok: true, models: ["deepseek-flash"] });
    render(<AITab onError={vi.fn()} onNotice={vi.fn()} />);
    expect(await screen.findByText(/联网搜索（Tavily）：缺搜索 API Key/)).toBeTruthy();
    expect(screen.getByText("有缺项")).toBeTruthy();
  });

  it("已存 OpenCode 配置缺请求头时，体检可一键补全", async () => {
    vi.spyOn(songApi, "aiConfig").mockResolvedValue(aiConfig());
    vi.spyOn(songApi, "aiModels").mockResolvedValue({ ok: true, models: ["deepseek-v4.1-flash"] });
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

describe("投稿检索撤销审核", () => {
  afterEach(() => vi.restoreAllMocks());

  it("仅在 can_undo_review 的投稿上显示撤销审核并调用接口", async () => {
    vi.spyOn(songApi, "submissions").mockResolvedValue({
      season: null,
      total: 2,
      page: 1,
      page_size: 30,
      results: [
        submission({
          id: 11, status: "approved", status_label: "待播放", can_undo_review: true,
        }),
        submission({
          id: 12, status: "scheduled", status_label: "已排期", can_undo_review: false,
        }),
      ],
    });
    const undo = vi.spyOn(songApi, "undoReview").mockResolvedValue({} as never);
    vi.spyOn(window, "confirm").mockReturnValue(true);
    const onError = vi.fn();
    const onNotice = vi.fn();
    render(
      <SubmissionsTab
        seasonId={1}
        grades={[]}
        onError={onError}
        onNotice={onNotice}
      />,
    );

    const buttons = await screen.findAllByRole("button", { name: "撤销审核" });
    expect(buttons).toHaveLength(1);
    onError.mockClear();
    fireEvent.click(buttons[0]);
    await waitFor(() => expect(undo).toHaveBeenCalledWith(11));
    expect(onNotice).toHaveBeenCalledWith("已撤销审核，投稿回到待人工审核。");
    expect(onError.mock.calls.every(([message]) => message === "")).toBe(true);
  });
});
