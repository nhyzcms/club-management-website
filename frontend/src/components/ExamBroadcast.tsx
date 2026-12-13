/**
 * 考试看板 · 动态播报舞台（2026-12 改版）
 *
 * 取代旧的「右侧时间表 + 底部开始/结束/下场信息条」：整块看板按时间自动切换
 * 五种形态，过渡交给 CSS，JS 只负责推导当前处于哪一态。
 *
 * 状态（详见 docs 设计稿 2026-12-13）：
 *   empty  无数据
 *   idle   今天没科目，但批次还有未来的（跨天等待）
 *   list   距下一科 > 15 分钟 —— 时钟缩到左上，列表逐行浮现
 *   alert  距下一科 ≤ 15 分钟 —— 时钟回中，只留一科 + 水波；≤1 分钟时水波停
 *   active 正在考 —— 「开始 — 进度条 — 结束」；剩余 ≤15 分钟进度条变红
 *   done   本批次全部考完
 *
 * 只呈现「还没考的」科目：考过的一律不出现，列表只会越来越短。
 */
import "../styles/exam-broadcast.css";
import type { ExamBatch, ExamSubject } from "../api/exam";

const SHANGHAI = "Asia/Shanghai";
/** 考前多久开始进入「提醒」态（秒）。 */
export const ALERT_SECONDS = 15 * 60;
/** 进入「安静」态的阈值（秒）：水波撤去。 */
export const QUIET_SECONDS = 60;
/** 结束前多久进度条变红（秒）。 */
export const WARN_SECONDS = 15 * 60;

export type BroadcastPhase =
  | { kind: "empty" }
  | { kind: "idle"; nextDate: string }
  | { kind: "list"; left: ExamSubject[] }
  | { kind: "alert"; subject: ExamSubject; water: boolean }
  | {
      kind: "active";
      subject: ExamSubject;
      start: string;
      end: string;
      ratio: number;
      remainSec: number;
      warn: boolean;
    }
  | { kind: "done" };

/** 上海时区的「日期 + HH:MM + 当日分钟数」。 */
export function shanghaiNow(ms: number): { date: string; hm: string; minute: number } {
  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZone: SHANGHAI,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).formatToParts(new Date(ms));
  const get = (type: string) => parts.find((p) => p.type === type)?.value ?? "00";
  const year = get("year");
  const month = get("month");
  const day = get("day");
  const hour = get("hour");
  const minute = get("minute");
  return {
    date: `${year}-${month}-${day}`,
    hm: `${hour}:${minute}`,
    minute: Number(hour) * 60 + Number(minute),
  };
}

/** "HH:MM" → 当日分钟数。 */
export function toMinute(hm: string): number {
  const [h, m] = hm.split(":").map(Number);
  return (h || 0) * 60 + (m || 0);
}

/** 只保留 HH:MM（后端可能给 "HH:MM:SS"）。 */
export function shortTime(value: string): string {
  return value.slice(0, 5);
}

function sortKey(subject: ExamSubject): string {
  return `${subject.exam_date}${shortTime(subject.start_time)}`;
}

/**
 * 推导当前播报态。
 *
 * 「今天有科目」与「未来最近」的口径与默认批次选择保持同一套语义：
 * 一切按上海时区的当日分钟数比较，不依赖浏览器本地时区。
 */
export function broadcastPhase(
  batch: ExamBatch | null,
  nowMs: number,
): BroadcastPhase {
  if (!batch) return { kind: "empty" };
  const subjects = (batch.subjects ?? []).slice().sort((a, b) => sortKey(a).localeCompare(sortKey(b)));
  if (!subjects.length) return { kind: "empty" };

  const { date, hm, minute } = shanghaiNow(nowMs);

  // ── 正在考 ──
  const active = subjects.find(
    (s) => s.exam_date === date
      && minute >= toMinute(shortTime(s.start_time))
      && minute < toMinute(shortTime(s.end_time)),
  );
  if (active) {
    const start = toMinute(shortTime(active.start_time));
    const end = toMinute(shortTime(active.end_time));
    const span = Math.max(1, end - start);
    const ratio = Math.max(0, Math.min(1, (minute - start) / span));
    const remainSec = Math.max(0, (end - minute) * 60);
    return {
      kind: "active",
      subject: active,
      start: shortTime(active.start_time),
      end: shortTime(active.end_time),
      ratio,
      remainSec,
      warn: remainSec > 0 && remainSec <= WARN_SECONDS,
    };
  }

  // ── 找下一科（今天或未来的第一场）──
  const upcoming = subjects.filter((s) => sortKey(s) > `${date}${hm}`);
  if (!upcoming.length) return { kind: "done" };
  const next = upcoming[0];

  // 下一场不在今天 → 跨天等待（不能判成 done）
  if (next.exam_date !== date) return { kind: "idle", nextDate: next.exam_date };

  const leftToday = subjects.filter(
    (s) => s.exam_date === date && toMinute(shortTime(s.end_time)) > minute,
  );
  const untilSec = Math.max(0, (toMinute(shortTime(next.start_time)) - minute) * 60);

  if (untilSec <= QUIET_SECONDS) return { kind: "alert", subject: next, water: false };
  if (untilSec <= ALERT_SECONDS) return { kind: "alert", subject: next, water: true };
  return { kind: "list", left: leftToday };
}

/** 各态语录。休息/等待不单独造动画，靠这句承载。 */
export function phaseQuote(phase: BroadcastPhase): string {
  switch (phase.kind) {
    case "list":
      return "今天要考的，都在这里";
    case "alert":
      return phase.water ? "准备入场" : "准备入场";
    case "active":
      return phase.warn ? "最后十五分钟" : "";
    case "idle":
      return `歇一会儿，下一场 ${phase.nextDate.slice(5).replace("-", "月")}日`;
    case "done":
      return "都考完了，辛苦了";
    case "empty":
      return "暂无考试安排";
    default:
      return "";
  }
}

export interface ExamBroadcastProps {
  batch: ExamBatch | null;
  nowMs: number;
  currentTime: string;
  clockUrgent: boolean;
}

/**
 * 播报舞台。时钟位置/大小、列表入场、水波、进度条全部由 `is-<phase>` + CSS 驱动；
 * 组件本身不做定时器，时间推进由父组件的 tick 提供。
 */
export function ExamBroadcast({ batch, nowMs, currentTime, clockUrgent }: ExamBroadcastProps) {
  const phase = broadcastPhase(batch, nowMs);
  const quote = phaseQuote(phase);

  return (
    <div className={`bc-stage is-${phase.kind}`}>
      <div className="bc-clock-wrap">
        <span
          id="current-time"
          className={`bc-clock${clockUrgent ? " clock-urgent" : ""}`}
        >
          {currentTime}
        </span>
        {phase.kind === "alert" && phase.water && (
          <>
            <span className="bc-ripple" aria-hidden="true" />
            <span className="bc-ripple bc-ripple-2" aria-hidden="true" />
            <span className="bc-ripple bc-ripple-3" aria-hidden="true" />
          </>
        )}
      </div>

      <div className="bc-body">
        {phase.kind === "list" && (
          <ul className="bc-list">
            {phase.left.map((subject, index) => (
              <li
                key={subject.id}
                className={`bc-row${index === 0 ? " is-next" : ""}`}
                style={{ animationDelay: `${index * 90}ms` }}
              >
                <span className="bc-row-name">{subject.name}</span>
                <span className="bc-row-time">
                  {shortTime(subject.start_time)} – {shortTime(subject.end_time)}
                </span>
              </li>
            ))}
          </ul>
        )}

        {phase.kind === "alert" && (
          <div className="bc-focus">
            <span className="bc-focus-name">{phase.subject.name}</span>
            <span className="bc-focus-time">
              {shortTime(phase.subject.start_time)} – {shortTime(phase.subject.end_time)}
            </span>
          </div>
        )}

        {phase.kind === "active" && (
          <div className={`bc-progress${phase.warn ? " is-warn" : ""}`}>
            <span className="bc-progress-time">{phase.start}</span>
            <span className="bc-progress-track">
              <span
                className="bc-progress-fill"
                style={{ transform: `scaleX(${phase.ratio})` }}
              />
            </span>
            <span className="bc-progress-time">{phase.end}</span>
          </div>
        )}

        {phase.kind === "idle" && (
          <p className="bc-idle-hint">下一场 {phase.nextDate}，记得回来看时间</p>
        )}
      </div>

      {quote && <p className="bc-quote">{quote}</p>}
    </div>
  );
}
