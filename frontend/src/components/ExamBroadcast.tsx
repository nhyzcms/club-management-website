/**
 * 考试看板 · 动态播报舞台（2026-12-23，time.is 风格改版）
 *
 * 取代旧的「右侧时间表 + 底部开始/结束/下场信息条」：整块看板按时间自动切换
 * 五种形态，过渡交给 CSS，JS 只负责推导当前处于哪一态。
 *
 * 视觉参考 time.is：极简居中单栏 —— 小标签 + 超大等宽数字时钟 + 日期，
 * 一根细线，下面才是状态内容（细分割线列表 / 大字聚焦 / 细进度条），
 * 无卡片、无阴影、无背景块，只用留白、字重与一条强调色做层级。
 *
 * 状态（设计稿 2026-12-13；布局 2026-12-23）：
 *   empty  无数据
 *   idle   今天没科目，但批次还有未来的（跨天等待）
 *   list   距下一科 > 15 分钟 —— 时钟缩到左上，列表逐行浮现
 *   alert  距下一科 ≤ 15 分钟 —— 时钟回中，只留一科 + 水波；≤1 分钟时水波停
 *   active 正在考 —— 科目名 + 起止 + 细进度条 + 剩余时间；剩余 ≤15 分钟转红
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

const WEEKDAYS = ["星期日", "星期一", "星期二", "星期三", "星期四", "星期五", "星期六"];

export type BroadcastPhase =
  | { kind: "empty" }
  | { kind: "idle"; nextDate: string }
  | { kind: "list"; left: ExamSubject[] }
  | { kind: "alert"; subject: ExamSubject; water: boolean; remainSec: number }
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

/** 上海时区的「日期 + HH:MM + 当日分钟数 + 当日秒数」。 */
export function shanghaiNow(ms: number): {
  date: string;
  hm: string;
  minute: number;
  second: number;
  secondOfDay: number;
} {
  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZone: SHANGHAI,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  }).formatToParts(new Date(ms));
  const get = (type: string) => parts.find((p) => p.type === type)?.value ?? "00";
  const year = get("year");
  const month = get("month");
  const day = get("day");
  const hour = Number(get("hour")) % 24;
  const minute = Number(get("minute"));
  const second = Number(get("second"));
  const hh = String(hour).padStart(2, "0");
  const mm = String(minute).padStart(2, "0");
  return {
    date: `${year}-${month}-${day}`,
    hm: `${hh}:${mm}`,
    minute: hour * 60 + minute,
    second,
    secondOfDay: (hour * 60 + minute) * 60 + second,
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

/** 剩余秒数 → 「X 分 Y 秒」/「X 秒」/「X 小时 Y 分」。 */
export function formatRemain(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return `${h} 小时 ${m} 分`;
  if (m > 0) return `${m} 分 ${s} 秒`;
  return `${s} 秒`;
}

/** "YYYY-MM-DD" → "2026年12月23日 星期三"。 */
export function formatDateLine(date: string): string {
  const [year, month, day] = date.split("-").map(Number);
  if (!year || !month || !day) return date;
  const weekday = WEEKDAYS[new Date(Date.UTC(year, month - 1, day)).getUTCDay()];
  return `${year}年${month}月${day}日 ${weekday}`;
}

function sortKey(subject: ExamSubject): string {
  return `${subject.exam_date}${shortTime(subject.start_time)}`;
}

/**
 * 推导当前播报态。
 *
 * 「今天有科目」与「未来最近」的口径与默认批次选择保持同一套语义：
 * 一切按上海时区的当日秒数比较，不依赖浏览器本地时区。
 */
export function broadcastPhase(
  batch: ExamBatch | null,
  nowMs: number,
): BroadcastPhase {
  if (!batch) return { kind: "empty" };
  const subjects = (batch.subjects ?? []).slice().sort((a, b) => sortKey(a).localeCompare(sortKey(b)));
  if (!subjects.length) return { kind: "empty" };

  const { date, hm, minute, secondOfDay } = shanghaiNow(nowMs);

  // ── 正在考 ──
  const active = subjects.find(
    (s) => s.exam_date === date
      && minute >= toMinute(shortTime(s.start_time))
      && minute < toMinute(shortTime(s.end_time)),
  );
  if (active) {
    const startSec = toMinute(shortTime(active.start_time)) * 60;
    const endSec = toMinute(shortTime(active.end_time)) * 60;
    const span = Math.max(1, endSec - startSec);
    const ratio = Math.max(0, Math.min(1, (secondOfDay - startSec) / span));
    const remainSec = Math.max(0, endSec - secondOfDay);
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
  const untilSec = Math.max(0, toMinute(shortTime(next.start_time)) * 60 - secondOfDay);

  if (untilSec <= QUIET_SECONDS) {
    return { kind: "alert", subject: next, water: false, remainSec: untilSec };
  }
  if (untilSec <= ALERT_SECONDS) {
    return { kind: "alert", subject: next, water: true, remainSec: untilSec };
  }
  return { kind: "list", left: leftToday };
}

/** 各态语录（底部小字，安静的一句）。 */
export function phaseQuote(phase: BroadcastPhase): string {
  switch (phase.kind) {
    case "list":
      return "今天要考的，都在这里";
    case "alert":
      return "";
    case "active":
      return phase.warn ? "最后十五分钟" : "";
    case "idle":
      return "歇一会儿";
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
  const now = shanghaiNow(nowMs);

  // list 态：距下一场开考还有多久（小字提示）
  let listNote = "";
  if (phase.kind === "list" && phase.left.length > 0) {
    const nextStart = toMinute(shortTime(phase.left[0].start_time)) * 60;
    listNote = `距下一场开考还有 ${formatRemain(Math.max(0, nextStart - now.secondOfDay))}`;
  }

  return (
    <div className={`bc-stage is-${phase.kind}`}>
      <div className="bc-clock-wrap">
        <span className="bc-kicker">上海时间</span>
        <span className="bc-clock-box">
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
        </span>
        <span className="bc-date">{formatDateLine(now.date)}</span>
      </div>

      <hr className="bc-rule" aria-hidden="true" />

      <div className="bc-body">
        {phase.kind === "list" && (
          <>
            <p className="bc-body-label">今日待考 · {phase.left.length} 科</p>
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
            {listNote && <p className="bc-note">{listNote}</p>}
          </>
        )}

        {phase.kind === "alert" && (
          <div className="bc-focus">
            <span className="bc-focus-name">{phase.subject.name}</span>
            <span className="bc-focus-time">
              {shortTime(phase.subject.start_time)} – {shortTime(phase.subject.end_time)}
            </span>
            <span className="bc-focus-remain">还有 {formatRemain(phase.remainSec)}</span>
          </div>
        )}

        {phase.kind === "active" && (
          <div className={`bc-progress${phase.warn ? " is-warn" : ""}`}>
            <div className="bc-progress-head">
              <span className="bc-progress-name">{phase.subject.name}</span>
              <span className="bc-progress-time">
                {phase.start} – {phase.end}
              </span>
            </div>
            <span className="bc-progress-track">
              <span
                className="bc-progress-fill"
                style={{ transform: `scaleX(${phase.ratio})` }}
              />
            </span>
            <div className="bc-progress-foot">
              <span>已考 {Math.round(phase.ratio * 100)}%</span>
              <span>还剩 {formatRemain(phase.remainSec)}</span>
            </div>
          </div>
        )}

        {phase.kind === "idle" && (
          <p className="bc-idle-hint">下一场 {phase.nextDate}</p>
        )}
      </div>

      {quote && <p className="bc-quote">{quote}</p>}
    </div>
  );
}
