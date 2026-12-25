import { describe, expect, it } from "vitest";
import {
  hostQuery,
  NOTIFICATION_CATEGORY_LABELS,
  notificationDetails,
  notificationHref,
  notificationSummary,
  notificationTitle,
  withinRetractWindow,
} from "../messaging";

describe("withinRetractWindow", () => {
  it("3 分钟内可撤回，超时不可", () => {
    const now = Date.now();
    expect(withinRetractWindow(new Date(now - 60_000).toISOString(), now)).toBe(true);
    expect(withinRetractWindow(new Date(now - 4 * 60_000).toISOString(), now)).toBe(false);
  });

  it("非法时间 → false", () => {
    expect(withinRetractWindow("not-a-date")).toBe(false);
  });
});

describe("hostQuery", () => {
  it("按宿主类型产出查询参数", () => {
    expect(hostQuery({ news: 3 })).toEqual({ news: "3" });
    expect(hostQuery({ activity: 5 })).toEqual({ activity: "5" });
    expect(hostQuery({ task: 9 })).toEqual({ task: "9" });
  });
});

describe("notificationHref / notificationTitle", () => {
  it("href：url 优先（相对补 /），回退各实体 id，缺省 null", () => {
    expect(notificationHref({ payload: { url: "/news/1" } } as any)).toBe("/news/1");
    expect(notificationHref({ payload: { url: "news/1" } } as any)).toBe("/news/1");
    expect(notificationHref({ payload: { news_id: 2 } } as any)).toBe("/news/2");
    expect(notificationHref({ payload: { activity_id: 3 } } as any)).toBe("/activity/3");
    expect(notificationHref({ payload: {} } as any)).toBe(null);
  });

  it("title：事件文案 → 分类文案 → 兜底", () => {
    expect(notificationTitle({ event: "approved", category: "review" } as any)).toBe("内容已通过审核");
    expect(notificationTitle({ event: "unknown_x", category: "review" } as any)).toBe("审核");
    expect(notificationTitle({ event: "unknown_x", category: "weird" } as any)).toBe("通知");
  });

  it("title：聚合后的私信通知报累计条数", () => {
    expect(
      notificationTitle({ event: "new_message", category: "dm", payload: { count: 3 } } as any),
    ).toBe("你收到 3 条新私信");
    expect(
      notificationTitle({ event: "new_message", category: "dm", payload: {} } as any),
    ).toBe("你收到一条新私信");
  });

  it("title：身份到期提醒带通道与到期日", () => {
    expect(
      notificationTitle({
        event: "expiring_1m",
        category: "validity",
        payload: { channel_label: "管理员身份", expires_on: "2026-12-11" },
      } as any),
    ).toBe("身份有效期还剩一个月（管理员身份 · 2026-12-11 到期）");
    expect(
      notificationTitle({ event: "expiring_2m", category: "validity", payload: {} } as any),
    ).toBe("身份有效期还剩两个月");
  });

  it("分类文案：私信与身份有效期有徽标文案", () => {
    expect(NOTIFICATION_CATEGORY_LABELS.dm).toBe("私信");
    expect(NOTIFICATION_CATEGORY_LABELS.validity).toBe("身份有效期");
  });
});

describe("notificationSummary / notificationDetails", () => {
  const n = (payload: Record<string, unknown>, rest: Record<string, unknown> = {}) =>
    ({ event: "approved", category: "review", payload, ...rest }) as any;

  it("摘要优先 note / reason / comment，再 title / username", () => {
    expect(notificationSummary(n({ note: "请补充材料" }))).toBe("请补充材料");
    expect(notificationSummary(n({ reason: "内容违规" }))).toBe("内容违规");
    expect(notificationSummary(n({ title: "活动名" }))).toBe("活动名");
    expect(notificationSummary(n({ username: "student1" }))).toBe("student1");
    expect(notificationSummary(n({}))).toBe("");
  });

  it("摘要处理 counts / count / old→new", () => {
    expect(notificationSummary(n({ counts: { played: 3, selected: 2 } }))).toBe("played 3，selected 2");
    expect(notificationSummary(n({ count: 4 }))).toBe("共 4 条");
    expect(notificationSummary(n({ old: "在校生", new: "毕业生" }))).toBe("在校生 → 毕业生");
  });

  it("详情跳过内部字段并按已知顺序排列", () => {
    const rows = notificationDetails(
      n({ type: "identity", id: 3, url: "/profile", result: "approved", username: "e2e" }),
    );
    expect(rows).toEqual([
      { label: "用户", value: "e2e" },
      { label: "结果", value: "通过" },
    ]);
  });

  it("详情里对象值可读、空值不出现", () => {
    const rows = notificationDetails(n({ counts: { played: 3 }, note: "", empty: null }));
    expect(rows).toEqual([{ label: "统计", value: "played: 3" }]);
  });
});
