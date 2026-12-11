/**
 * 跑操点歌 API（后端 events/modules/songrequest/urls.py，挂在 /events/song/）。
 *
 * 学生端点要求登录 + 认证 + identity=student；教师 / 广播端点由服务端命名权限
 * 收口，前端只做展示。
 */
import { createRequest } from "./shared";

const request = createRequest("/events/song");

export interface SongSeasonInfo {
  id: number;
  name: string;
  start_date: string;
  end_date: string;
  run_weekdays: number[];
  status: string;
  status_label: string;
}

export interface SongClassOption {
  name: string;
  sort: number;
}

export interface SongGradeOption {
  key: string;
  label: string;
  sort: number;
  round_no: number;
  classes: SongClassOption[];
}

export interface SongRuleInfo {
  blocked_regions: string[];
  blocked_region_labels: string[];
  allow_instrumental: boolean;
  banned_song_count: number;
  banned_ip_count: number;
  custom_prompt: string;
}

export interface SongQuotas {
  registered: boolean;
  submit_limit: number;
  submit_used: number;
  submit_remaining: number;
  daily_limit: number;
  daily_used: number;
  success_limit: number;
  success_used: number;
  active: boolean;
  can_submit: boolean;
  reason: string;
  grade: string;
  class_name: string;
  real_name: string;
  class_locked: boolean;
}

export interface SongSubmission {
  id: number;
  title: string;
  artist: string;
  platform: string;
  platform_label: string;
  url: string;
  status: string;
  status_label: string;
  ai_comment: string;
  review_note: string;
  created_at: string;
  played_at: string | null;
  can_withdraw: boolean;
  can_appeal: boolean;
  /** 平台元数据与学生填写是否一致（交叉验证通过）。 */
  metadata_verified?: boolean;
  /** 教师端可见的平台元数据快照。 */
  metadata?: {
    status?: string;
    title?: string;
    artist?: string;
    album?: string;
    reason?: string;
  };
  student?: {
    id: number;
    real_name: string;
    grade: string;
    class_name: string;
  };
  ai_verdict?: Record<string, unknown>;
  ai_confidence?: number | null;
  appeal_requested?: boolean;
}

export interface SongDraw {
  id: number;
  week: { iso_year: number; iso_week: number };
  slot_index: number;
  grade: string;
  class_name: string;
  scheduled_date: string | null;
  status: string;
  status_label: string;
  deferred_from: string | null;
  note: string;
  song: {
    id: number;
    title: string;
    artist: string;
    platform: string;
    platform_label: string;
    url: string;
    student_name?: string;
  } | null;
}

export interface SongPortal {
  authenticated: boolean;
  season: SongSeasonInfo | null;
  grades: SongGradeOption[];
  rule: SongRuleInfo | null;
  me: SongQuotas | null;
  week: SongDraw[];
  today: SongDraw[];
  profile?: {
    nickname: string;
    identity: string;
    is_verified: boolean;
  };
}

export interface SongConfig {
  season: SongSeasonInfo | null;
  grades: SongGradeOption[];
  rule: {
    banned_ip_keywords: string[];
    banned_song_keys: string[];
    banned_artists: string[];
    banned_title_keywords: string[];
    blocked_regions: string[];
    allow_instrumental: boolean;
    custom_prompt: string;
  } | null;
  ai: { configured: boolean; enabled: boolean; model: string };
}

export interface SongStats {
  season: SongSeasonInfo | null;
  submissions?: number;
  students?: number;
  played?: number;
  classes?: number;
  covered_classes?: number;
  by_status?: { status: string; count: number }[];
}

export interface SongMetadataValues {
  title: string;
  artist: string;
  album: string;
  duration_ms: number | null;
}

/** 链接预览：平台 + 平台元数据（抓不到时 metadata 为 null，reason 说明原因）。 */
export interface SongLinkInfo {
  platform: string;
  platform_label: string;
  track_id: string;
  url_key: string;
  canonical_url: string;
  metadata: SongMetadataValues | null;
  reason: string;
}

/** 已知曲目索引（前端查重用；不含学生信息）。 */
export interface SongTrackRow {
  id: number;
  title: string;
  artist: string;
  platform: string;
  url_key: string;
  status: string;
  played_at: string | null;
}

export interface SongWeekReportRow {
  draw_id: number;
  slot_index: number;
  grade: string;
  class_name: string;
  student_name: string;
  title: string;
  artist: string;
  platform: string;
  platform_label: string;
  url: string;
  status: string;
  status_label: string;
  scheduled_date: string | null;
  deferred_from: string | null;
  note: string;
}

export interface SongWeekReport {
  week: {
    iso_year: number;
    iso_week: number;
    label: string;
    start_date: string;
    end_date: string;
  };
  rows: SongWeekReportRow[];
  counts: {
    slots: number;
    selected: number;
    played: number;
    scheduled: number;
    deferred: number;
    invalid: number;
    vacant: number;
  };
  reported_at: string | null;
}

export interface SongWeekReportResponse {
  report: SongWeekReport | null;
  weeks: { iso_year: number; iso_week: number; label: string; reported: boolean }[];
}

export const songApi = {
  portal: (): Promise<SongPortal> => request("/portal/"),
  playlist: (): Promise<{ week: SongDraw[]; today: SongDraw[] }> => request("/playlist/"),
  metadata: (url: string): Promise<SongLinkInfo> =>
    request("/metadata/", { method: "POST", body: JSON.stringify({ url }) }),
  tracks: (): Promise<{ results: SongTrackRow[] }> => request("/tracks/"),
  saveProfile: (data: { real_name: string; grade_key: string; class_name: string }) =>
    request("/profile/", { method: "POST", body: JSON.stringify(data) }),
  my: (): Promise<{ results: SongSubmission[] }> => request("/submissions/"),
  create: (data: { title: string; artist: string; url: string }) =>
    request("/submissions/", { method: "POST", body: JSON.stringify(data) }),
  action: (id: number, action: "withdraw" | "appeal") =>
    request(`/submissions/${id}/${action}/`, { method: "POST" }),

  adminConfig: (): Promise<SongConfig> => request("/admin/config/"),
  saveConfig: (data: unknown): Promise<SongConfig> =>
    request("/admin/config/", { method: "PUT", body: JSON.stringify(data) }),
  adminSeason: (action: "activate" | "archive") =>
    request("/admin/season/", { method: "POST", body: JSON.stringify({ action }) }),
  reviewQueue: (): Promise<{ count: number; results: SongSubmission[] }> =>
    request("/admin/review/"),
  review: (id: number, action: "approve" | "reject", note: string) =>
    request(`/admin/review/${id}/`, { method: "POST", body: JSON.stringify({ action, note }) }),
  pool: (): Promise<{ total: number; results: SongSubmission[] }> => request("/admin/pool/"),
  week: (): Promise<{ season: SongSeasonInfo | null; draws: SongDraw[]; carry: SongDraw[] }> =>
    request("/admin/week/"),
  redraw: (drawId: number) => request(`/admin/week/${drawId}/redraw/`, { method: "POST" }),
  stats: (): Promise<SongStats> => request("/admin/stats/"),
  weekReport: (isoYear?: number, isoWeek?: number): Promise<SongWeekReportResponse> => {
    const query = isoYear && isoWeek ? `?iso_year=${isoYear}&iso_week=${isoWeek}` : "";
    return request(`/admin/report/${query}`);
  },

  broadcastToday: (): Promise<{
    season: SongSeasonInfo | null;
    date: string;
    running: boolean;
    draws: SongDraw[];
  }> => request("/broadcast/today/"),
  broadcastAction: (drawId: number, action: "played" | "invalid", note = "") =>
    request(`/broadcast/draws/${drawId}/`, { method: "POST", body: JSON.stringify({ action, note }) }),
  broadcastStop: (): Promise<{ count: number }> =>
    request("/broadcast/stop/", { method: "POST" }),
};
