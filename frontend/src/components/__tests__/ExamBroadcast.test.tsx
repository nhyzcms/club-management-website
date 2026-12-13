/**
 * 播报状态机单测（2026-12 改版）。
 *
 * 只测纯函数：给定批次与「当前时刻」，推导出应当处于哪一态。
 * 时间一律用上海时区构造（看板按 Asia/Shanghai 判定，与浏览器本地时区无关）。
 */
import { describe, expect, it } from "vitest";

import { broadcastPhase } from "../ExamBroadcast";
import type { ExamBatch } from "../../api/exam";

function makeBatch(
  rows: Array<{ name: string; date: string; start: string; end: string }>,
): ExamBatch {
  return {
    id: 1,
    name: "第一次月考",
    sort_order: 0,
    subjects: rows.map((row, index) => ({
      id: index + 1,
      name: row.name,
      exam_date: row.date,
      start_time: row.start,
      end_time: row.end,
      sort_order: index,
    })),
  };
}

/** 上海时间 → 毫秒时间戳。 */
function at(iso: string): number {
  return new Date(iso).getTime();
}

const DAY = "2026-12-13";

describe("broadcastPhase", () => {
  const exam = makeBatch([
    { name: "语文", date: DAY, start: "08:00", end: "10:00" },
    { name: "数学", date: DAY, start: "15:00", end: "17:00" },
  ]);

  it("无数据 → empty", () => {
    expect(broadcastPhase(null, at(`${DAY}T09:00:00+08:00`)).kind).toBe("empty");
    expect(broadcastPhase(makeBatch([]), at(`${DAY}T09:00:00+08:00`)).kind).toBe("empty");
  });

  it("正在考 → active，进度按时间比例", () => {
    const phase = broadcastPhase(exam, at(`${DAY}T09:00:00+08:00`));
    expect(phase.kind).toBe("active");
    if (phase.kind !== "active") return;
    expect(phase.subject.name).toBe("语文");
    expect(phase.ratio).toBeCloseTo(0.5, 2);
    expect(phase.warn).toBe(false);
  });

  it("临近收卷（剩余 ≤15 分钟）→ warn", () => {
    const phase = broadcastPhase(exam, at(`${DAY}T09:50:00+08:00`));
    expect(phase.kind).toBe("active");
    if (phase.kind !== "active") return;
    expect(phase.warn).toBe(true);
  });

  it("距下一科 >15 分钟 → list，且只列还没考的", () => {
    const phase = broadcastPhase(exam, at(`${DAY}T11:00:00+08:00`));
    expect(phase.kind).toBe("list");
    if (phase.kind !== "list") return;
    // 语文已考完，不该出现
    expect(phase.left.map((s) => s.name)).toEqual(["数学"]);
  });

  it("距下一科 15 分钟内 → alert + 水波", () => {
    const phase = broadcastPhase(exam, at(`${DAY}T14:50:00+08:00`));
    expect(phase.kind).toBe("alert");
    if (phase.kind !== "alert") return;
    expect(phase.subject.name).toBe("数学");
    expect(phase.water).toBe(true);
  });

  it("距下一科 ≤1 分钟 → alert 但水波撤去", () => {
    const phase = broadcastPhase(exam, at(`${DAY}T14:59:30+08:00`));
    expect(phase.kind).toBe("alert");
    if (phase.kind !== "alert") return;
    expect(phase.water).toBe(false);
  });

  it("今天没科目但批次还有明天 → idle（不能判成 done）", () => {
    const tomorrow = makeBatch([
      { name: "英语", date: "2026-12-14", start: "09:00", end: "11:00" },
    ]);
    const phase = broadcastPhase(tomorrow, at(`${DAY}T20:00:00+08:00`));
    expect(phase.kind).toBe("idle");
    if (phase.kind !== "idle") return;
    expect(phase.nextDate).toBe("2026-12-14");
  });

  it("批次全部考完 → done", () => {
    const past = makeBatch([
      { name: "语文", date: "2026-12-10", start: "08:00", end: "10:00" },
    ]);
    expect(broadcastPhase(past, at(`${DAY}T09:00:00+08:00`)).kind).toBe("done");
  });
});
