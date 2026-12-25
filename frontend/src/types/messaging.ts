import type { TaskUser } from "./tasks";

export type ThreadStatus = "open" | "muted" | "closed";

export type CommentHost =
  | { news: number }
  | { activity: number }
  | { task: number };

export interface CommentThread {
  id: number;
  status: ThreadStatus;
  news: number | null;
  activity: number | null;
  task: number | null;
  can_manage: boolean;
}

export interface Comment {
  id: number;
  thread: number;
  author: TaskUser;
  parent: number | null;
  content: string;
  retracted_at: string | null;
  deleted_at: string | null;
  created_at: string;
  updated_at: string;
  replies: Comment[];
}

export interface Conversation {
  id: number;
  title: string;
  participants: TaskUser[];
  last_message: DirectMessage | null;
  unread_count: number;
  created_at: string;
  updated_at: string;
}

export interface DirectMessage {
  id: number;
  conversation: number;
  sender: TaskUser;
  content: string;
  mentions: TaskUser[];
  is_read: boolean;
  retracted_at: string | null;
  created_at: string;
  updated_at: string;
}

export type NotificationCategory =
  | "comment"
  | "review"
  | "discipline"
  | "dm"
  | "activity"
  | "announcement"
  | "validity";

export interface Notification {
  id: number;
  category: NotificationCategory;
  event: string;
  payload: Record<string, unknown>;
  read_at: string | null;
  created_at: string;
}

export interface Banner {
  id: number;
  body: string;
  link: string;
  starts_at: string;
  ends_at: string;
  priority: number;
}

export interface UserMute {
  id: number;
  user: number;
  muted_by: number;
  reason: string;
  starts_at: string;
  ends_at: string | null;
  lifted_at: string | null;
}

export interface MuteStatus {
  muted: boolean;
  mute: UserMute | null;
}

export const THREAD_STATUS_LABELS: Record<ThreadStatus, string> = {
  open: "开放",
  muted: "评论区禁言",
  closed: "彻底关闭",
};

export const NOTIFICATION_CATEGORY_LABELS: Record<NotificationCategory, string> = {
  comment: "评论",
  review: "审核",
  discipline: "纪律",
  dm: "私信",
  activity: "活动",
  announcement: "全站公告",
  validity: "身份有效期",
};

export const NOTIFICATION_EVENT_LABELS: Record<string, string> = {
  comment_replied: "有人回复了你的评论",
  comment_mentioned: "有人在评论中提到了你",
  comment_posted: "有新的评论",
  muted: "你已被全站禁言",
  mute_lifted: "全站禁言已解除",
  mute_expired: "全站禁言已到期",
  approved: "内容已通过审核",
  rejected: "内容未通过审核",
  removed: "内容已下架",
  new_message: "你收到一条新私信",
  expiring_2m: "身份有效期还剩两个月",
  expiring_1m: "身份有效期还剩一个月",
  week_report: "本周入选名单已生成",
};

export const RETRACT_WINDOW_MS = 3 * 60 * 1000;

export function withinRetractWindow(createdAt: string, now = Date.now()): boolean {
  const t = new Date(createdAt).getTime();
  return Number.isFinite(t) && now - t < RETRACT_WINDOW_MS;
}

export function hostQuery(host: CommentHost): Record<string, string> {
  if ("news" in host) return { news: String(host.news) };
  if ("activity" in host) return { activity: String(host.activity) };
  return { task: String(host.task) };
}

export function notificationHref(n: Notification): string | null {
  const p = n.payload || {};
  const url = p.url;
  if (typeof url === "string" && url) {
    if (url.startsWith("http://") || url.startsWith("https://")) return url;
    return url.startsWith("/") ? url : `/${url}`;
  }
  if (typeof p.news_id === "number") return `/news/${p.news_id}`;
  if (typeof p.activity_id === "number") return `/activity/${p.activity_id}`;
  if (typeof p.task_id === "number") return `/tasks/${p.task_id}`;
  return null;
}

/**
 * 通知标题：事件文案 → 分类文案 → 兜底。
 *
 * - 私信是**按会话聚合**的未读通知（连发多条只提示一次），载荷里的 `count` 是累计
 *   条数，>1 时直接报条数，比「你收到一条新私信」准确。
 * - 身份到期提醒带上通道与到期日（如「身份有效期还剩一个月（管理员身份 · 2026-12-11 到期）」）。
 */
export function notificationTitle(n: Notification): string {
  const payload = n.payload || {};
  // 全站公告直接用公告标题（比「全站公告已发布」有用得多）。
  if (n.category === "announcement") {
    const title = payload.title;
    return typeof title === "string" && title ? title : "全站公告";
  }
  const count = payload.count;
  if (n.event === "new_message" && typeof count === "number" && count > 1) {
    return `你收到 ${count} 条新私信`;
  }
  const base = NOTIFICATION_EVENT_LABELS[n.event]
    || NOTIFICATION_CATEGORY_LABELS[n.category]
    || "通知";
  const expiresOn = payload.expires_on;
  if (typeof expiresOn === "string" && expiresOn) {
    const who = payload.channel_label;
    const whoText = typeof who === "string" && who ? `${who} · ` : "";
    return `${base}（${whoText}${expiresOn} 到期）`;
  }
  return base;
}
/** 通知载荷里的常见字段 → 中文标签（详情面板用）。 */
const NOTIFICATION_FIELD_LABELS: Record<string, string> = {
  title: "标题",
  username: "用户",
  result: "结果",
  reason: "理由",
  note: "备注",
  comment: "评语",
  channel_label: "通道",
  expires_on: "到期日",
  days_left: "剩余天数",
  count: "条数",
  week: "周期",
  old: "原值",
  new: "新值",
  counts: "统计",
};

/** 载荷里 result 字段的取值 → 中文。 */
const NOTIFICATION_RESULT_LABELS: Record<string, string> = {
  approved: "通过",
  rejected: "驳回",
  changed: "已变更",
  dismissed: "不成立",
  upheld: "成立",
};

/** 详情面板里不展示的内部字段。 */
const NOTIFICATION_HIDDEN_FIELDS = new Set([
  "url", "type", "group", "id", "level", "channel",
]);

function notificationValueText(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "string") {
    return NOTIFICATION_RESULT_LABELS[value] || value;
  }
  if (typeof value === "number" || typeof value === "bigint") return String(value);
  if (typeof value === "boolean") return value ? "是" : "否";
  if (Array.isArray(value)) {
    return value.map((v) => notificationValueText(v)).filter(Boolean).join("、");
  }
  if (typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>);
    if (entries.every(([, v]) => typeof v === "number" || typeof v === "string")) {
      return entries.map(([k, v]) => `${k}: ${notificationValueText(v)}`).join("，");
    }
    try {
      return JSON.stringify(value);
    } catch {
      return "";
    }
  }
  return "";
}

/** 通知详情：载荷里的字段逐项转成可读的 {标签, 值} 列表（所有通知类型通用）。 */
export function notificationDetails(n: Notification): { label: string; value: string }[] {
  const payload = n.payload || {};
  const order = Object.keys(NOTIFICATION_FIELD_LABELS);
  const rows: { label: string; value: string }[] = [];
  const entries = Object.entries(payload)
    .filter(([key, value]) => !NOTIFICATION_HIDDEN_FIELDS.has(key) && notificationValueText(value) !== "")
    .sort((a, b) => {
      const ia = order.indexOf(a[0]);
      const ib = order.indexOf(b[0]);
      return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
    });
  for (const [key, value] of entries) {
    const text = notificationValueText(value);
    if (!text) continue;
    rows.push({ label: NOTIFICATION_FIELD_LABELS[key] || key, value: text });
  }
  return rows;
}

/** 通知摘要：一行短文字（列表里就能看到，不必展开）。 */
export function notificationSummary(n: Notification): string {
  const payload = n.payload || {};
  const candidates = [payload.note, payload.reason, payload.comment];
  for (const c of candidates) {
    if (typeof c === "string" && c.trim()) {
      const line = c.trim().replace(/\s+/g, " ").slice(0, 80);
      return c.trim().length > 80 ? `${line}…` : line;
    }
  }
  if (typeof payload.title === "string" && payload.title.trim()) {
    return payload.title.trim();
  }
  if (typeof payload.username === "string" && payload.username.trim()) {
    return payload.username.trim();
  }
  const counts = payload.counts;
  if (counts && typeof counts === "object" && !Array.isArray(counts)) {
    const parts = Object.entries(counts as Record<string, unknown>)
      .filter(([, v]) => typeof v === "number" || typeof v === "string")
      .map(([k, v]) => `${k} ${v}`);
    if (parts.length) return parts.join("，");
  }
  if (typeof payload.count === "number" && payload.count > 1) {
    return `共 ${payload.count} 条`;
  }
  if (typeof payload.old === "string" && typeof payload.new === "string") {
    return `${payload.old} → ${payload.new}`;
  }
  return "";
}


// ---- 订阅偏好（源 × 通道） ----
export interface NotificationSourcePref {
  key: string;
  name: string;
  description: string;
  events: { key: string; name: string }[];
  channels: Record<string, boolean>;
}

export interface NotificationChannelInfo {
  key: string;
  name: string;
  description: string;
  available: boolean;
}

export interface NotificationPreferences {
  sources: NotificationSourcePref[];
  channels: NotificationChannelInfo[];
}

export interface SubscriptionUpdate {
  source: string;
  channel: string;
  enabled: boolean;
}
