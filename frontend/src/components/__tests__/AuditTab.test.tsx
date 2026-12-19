import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import AuditTab from "../song/admin/AuditTab";
import { detailFields, fmtDateTime, prettyJson } from "../song/admin/pure";

vi.mock("../../api/song", () => ({
  songApi: { audit: vi.fn() },
}));

import { songApi } from "../../api/song";

const auditMock = vi.mocked(songApi.audit);

const ROWS = [
  {
    id: 1,
    action: "approve",
    action_label: "人工通过",
    actor: "王老师",
    target_type: "submission",
    target_id: 12,
    detail: { before: { submit_count: 2 }, reasons: ["理由一"] },
    created_at: "2026-12-19T15:04:05+08:00",
  },
  {
    id: 2,
    action: "reject",
    action_label: "人工驳回",
    actor: "李老师",
    target_type: "submission",
    target_id: 15,
    detail: { title: "歌曲", artist: "歌手", note: "旧记录截断" },
    submission: {
      id: 15,
      title: "歌曲",
      artist: "歌手",
      status: "rejected",
      status_label: "审核未通过",
      ai_comment: "完整 AI 审核意见：歌词涉及敏感内容，请人工复核",
      ai_reasons: ["理由一", "理由二"],
      review_note: "完整教师不通过原因：歌词与活动主题不符",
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
    detail: {},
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
  } as never);
});

describe("AuditTab 详情弹窗", () => {
  it("点击条目打开详情：基本信息 + 可读字段 + 完整 JSON", async () => {
    render(<AuditTab seasonId={1} onError={() => {}} />);
    await waitFor(() => expect(screen.getByText("王老师")).toBeInTheDocument());

    const label = screen.getAllByText("人工通过").find((el) => el.closest("tbody"))!;
    fireEvent.click(label);

    const dialog = screen.getByRole("dialog", { name: "审计详情" });
    expect(dialog).toBeInTheDocument();
    expect(within(dialog).getByText("submission #12")).toBeInTheDocument();
    expect(within(dialog).getByText("before.submit_count")).toBeInTheDocument();
    expect(within(dialog).getByText("reasons[0]")).toBeInTheDocument();
    expect(within(dialog).getAllByText("理由一").length).toBeGreaterThan(0);
    expect(dialog.querySelector("pre")?.textContent).toContain("\"submit_count\": 2");
  });

  it("人工驳回条目以可读文本展示完整 AI 审核意见与教师不通过原因", async () => {
    render(<AuditTab seasonId={1} onError={() => {}} />);
    await waitFor(() => expect(screen.getByText("李老师")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "查看「人工驳回」审计详情" }));

    const dialog = screen.getByRole("dialog", { name: "审计详情" });
    expect(within(dialog).getByText("AI 审核意见")).toBeInTheDocument();
    expect(within(dialog).getByText("完整 AI 审核意见：歌词涉及敏感内容，请人工复核")).toBeInTheDocument();
    expect(within(dialog).getByText("AI 审核理由")).toBeInTheDocument();
    expect(within(dialog).getByText("理由二")).toBeInTheDocument();
    expect(within(dialog).getByText("教师不通过原因")).toBeInTheDocument();
    expect(within(dialog).getByText("完整教师不通过原因：歌词与活动主题不符")).toBeInTheDocument();
  });

  it("「查看」按钮可打开；无 detail 的条目只显示基本信息", async () => {
    render(<AuditTab seasonId={1} onError={() => {}} />);
    await waitFor(() => expect(screen.getByText("王老师")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "查看「测试 AI 连接」审计详情" }));

    expect(screen.getByRole("dialog", { name: "审计详情" })).toBeInTheDocument();
    expect(screen.getByText("该操作没有附加详情。")).toBeInTheDocument();
  });

  it("Esc / 遮罩 / 关闭按钮都能关闭弹窗", async () => {
    render(<AuditTab seasonId={1} onError={() => {}} />);
    await waitFor(() => expect(screen.getByText("王老师")).toBeInTheDocument());

    const openRow = () => fireEvent.click(screen.getByRole("button", { name: "查看「人工通过」审计详情" }));

    openRow();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    openRow();
    fireEvent.click(screen.getByRole("dialog"));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    openRow();
    fireEvent.click(screen.getByRole("button", { name: "关闭详情弹窗" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
});

describe("审计详情纯函数", () => {
  it("detailFields 展平嵌套对象/数组并保留空值", () => {
    expect(detailFields({
      before: { submit_count: 2 },
      reasons: ["a", "b"],
      empty: {},
      list: [],
      ok: true,
      note: null,
      blank: "",
    })).toEqual([
      ["before.submit_count", "2"],
      ["reasons[0]", "a"],
      ["reasons[1]", "b"],
      ["empty", "{}"],
      ["list", "[]"],
      ["ok", "true"],
      ["note", "null"],
      ["blank", "（空字符串）"],
    ]);
  });

  it("fmtDateTime 带秒；prettyJson 缩进完整输出", () => {
    expect(fmtDateTime("2026-12-19T15:04:05+08:00")).toMatch(/^2026-12-19 \d{2}:\d{2}:05$/);
    expect(prettyJson({ a: 1 })).toBe("{\n  \"a\": 1\n}");
  });
});
