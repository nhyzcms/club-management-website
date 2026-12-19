import { describe, expect, it } from "vitest";
import { deskOrdering, deskTabs, identityDeskOrdering } from "../reviewDesk";

/**
 * 审核台的「桌」清单是桌面 / 手机两套 UI 的共同契约：
 * 顺序与可见性一旦漂移，手机版就会出现「桌面能审、手机看不到」的分裂。
 */
describe("reviewDesk.deskTabs", () => {
  it("没有任何审核能力时返回空数组", () => {
    expect(deskTabs({})).toEqual([]);
    expect(
      deskTabs({
        canContent: false,
        canIdentity: false,
        canFeedback: false,
        canReports: false,
      }),
    ).toEqual([]);
  });

  it("身份权限只放出身份桌", () => {
    expect(deskTabs({ canIdentity: true })).toEqual([{ kind: "identity", label: "身份" }]);
  });

  it("内容审核权限展开成新闻 / 活动 / 教程三桌", () => {
    expect(deskTabs({ canContent: true }).map((t) => t.kind)).toEqual([
      "news",
      "activity",
      "tutorial",
    ]);
  });

  it("密码重置权限只放出密码重置桌", () => {
    expect(deskTabs({ canPasswordReset: true })).toEqual([
      { kind: "passwordReset", label: "密码重置" },
    ]);
  });

  it("全部权限时顺序固定：身份 → 密码重置 → 内容三桌 → 意见反馈 → 举报案", () => {
    const tabs = deskTabs({
      canContent: true,
      canIdentity: true,
      canFeedback: true,
      canReports: true,
      canPasswordReset: true,
    });
    expect(tabs).toEqual([
      { kind: "identity", label: "身份" },
      { kind: "passwordReset", label: "密码重置" },
      { kind: "news", label: "新闻" },
      { kind: "activity", label: "活动" },
      { kind: "tutorial", label: "教程" },
      { kind: "feedback", label: "意见反馈" },
      { kind: "reports", label: "举报案" },
    ]);
  });

  it("只给反馈权限时不出现内容桌", () => {
    expect(deskTabs({ canFeedback: true })).toEqual([
      { kind: "feedback", label: "意见反馈" },
    ]);
  });
});

/**
 * 排序契约：未处理队列先到先处理（正序），历史记录最新在前（倒序）。
 */
describe("reviewDesk.deskOrdering", () => {
  it("待处理队列按时间正序", () => {
    expect(deskOrdering("pending", "pending")).toBe("created_at");
    expect(deskOrdering("open", "open")).toBe("created_at");
  });

  it("历史状态与「全部」按时间倒序", () => {
    for (const status of ["approved", "rejected", "removed", ""]) {
      expect(deskOrdering("pending", status)).toBe("-created_at");
    }
    for (const status of ["dismissed", "upheld", ""]) {
      expect(deskOrdering("open", status)).toBe("-created_at");
    }
  });
});


/**
 * 身份审核桌的历史（已通过 / 已驳回）按审核处理时间倒序；待审仍先到先审。
 */
describe("reviewDesk.identityDeskOrdering", () => {
  it("待审队列保持提交先后（pk 正序）", () => {
    expect(identityDeskOrdering("pending")).toBe("pk");
  });

  it("已通过与已驳回按审核时间倒序", () => {
    expect(identityDeskOrdering("approved")).toBe("-moderated_at");
    expect(identityDeskOrdering("rejected")).toBe("-moderated_at");
  });
});
