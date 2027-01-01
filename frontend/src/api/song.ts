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
  /** 活动级中止：学生页只显示提示与原因，管理员可随时恢复。 */
  suspended?: boolean;
  suspend_reason?: string;
}

export interface SongClassOption {
  id?: number;
  name: string;
  sort: number;
  active?: boolean;
}

export interface SongGradeOption {
  /** 后端行 id；周排期用它与 grade_order 对齐。 */
  id?: number;
  key: string;
  label: string;
  sort: number;
  round_no: number;
  active?: boolean;
  classes: SongClassOption[];
}

export interface SongRuleInfo {
  blocked_languages: string[];
  blocked_language_labels: string[];
  blocked_language_other: string;
  allow_instrumental: boolean;
  banned_song_count: number;
  banned_ip_count: number;
  custom_prompt: string;
}

export interface SongAnnouncement {
  id: number;
  file_name: string;
  text: string;
  has_more_text?: boolean;
  extract_note: string;
  extraction_pending?: boolean;
  uploaded_at: string;
  file_url: string;
  acknowledged: boolean;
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

export interface SongRereviewJob {
  submission_id: number;
  job_id: string;
  status: "running" | "succeeded" | "failed" | "skipped";
  detail: string;
  result?: SongSubmission;
}

export interface SongSubmission {
  ai_checked_at?: string | null;
  ai_rereview?: SongRereviewJob | null;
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
  updated_at?: string;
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
    grade_key?: string;
    class_name: string;
  };
  ai_verdict?: Record<string, unknown>;
  ai_confidence?: number | null;
  ai_retryable?: boolean;
  can_undo_review?: boolean;
  can_restore?: boolean;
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
  /** 最近一次可撤销动作：invalid / redraw；空串表示没有。 */
  undo_action?: string;
  can_undo_played?: boolean;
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

/** 待播队列条目（新模型：水位 K + 年级轮转 + 原位补位）。 */
export interface SongQueueItem {
  id: number;
  position: number;
  grade: string;
  class_name: string;
  status: string;
  status_label: string;
  note: string;
  replaces: number | null;
  created_at: string | null;
  played_at: string | null;
  decided_at: string | null;
  can_undo_redraw?: boolean;
  can_undo_invalid?: boolean;
  can_undo_played?: boolean;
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

export interface SongQueueState {
  season: SongSeasonInfo | null;
  target_size: number;
  queued_count: number;
  queue: SongQueueItem[];
  recent: SongQueueItem[];
  export_changed: boolean;
  last_export_at: string | null;
  last_queued_grade: string;
  pool_count: number;
}

export interface SongBroadcastQueue {
  season: SongSeasonInfo | null;
  date: string;
  running: boolean;
  queue: SongQueueItem[];
  played_today: SongQueueItem[];
  recent_invalid: SongQueueItem[];
  export_changed: boolean;
}

export interface SongQueueReportRow {
  item_id: number;
  position: number;
  grade: string;
  class_name: string;
  student_name: string;
  title: string;
  artist: string;
  platform: string;
  platform_label: string;
  url: string;
  played_at: string | null;
}

export interface SongQueueReport {
  week: { iso_year: number; iso_week: number; label: string; start_date: string; end_date: string };
  rows: SongQueueReportRow[];
  counts: { played: number; invalid: number; withdrawn: number; replaced: number; rejected: number };
  corrections?: { item_id: number; title: string; at: string }[];
  reported_at: string | null;
}

export interface SongQueueReportResponse {
  season: SongSeasonInfo | null;
  report: SongQueueReport | null;
  weeks: { iso_year: number; iso_week: number; label: string; reported: boolean }[];
}

export interface SongPortal {
  authenticated: boolean;
  /** 当前登录用户 id；用于按用户记住「已读的驳回弹窗」。 */
  user_id?: number | null;
  /** 管理员（管理 / 审核点歌）可见前端管理台入口。 */
  is_admin?: boolean;
  /** 可操作广播台（广播 / 管理点歌）。 */
  can_broadcast?: boolean;
  /** AI 初审是否已启用且配置完整。 */
  ai_ready?: boolean;
  /** 当前进行中学期是否已中止服务；原因在 suspend_reason。 */
  suspended?: boolean;
  suspend_reason?: string;
  season: SongSeasonInfo | null;
  announcement?: SongAnnouncement | null;
  grades: SongGradeOption[];
  rule: SongRuleInfo | null;
  me: SongQuotas | null;
  /** 待播队列（新模型；学生页展示用）。 */
  queue?: SongQueueItem[];
  week: SongDraw[];
  today: SongDraw[];
  /** 服务端判定的参与资格：已认证 + 身份为在校生 / 教师（超管放行）。 */
  can_participate?: boolean;
  profile?: {
    nickname: string;
    identity: string;
    department?: string;
    /** 账户实名：点歌档案姓名锁定用（只读展示）。 */
    real_name?: string;
    is_verified: boolean;
  };
}

export interface SongConfig {
  season: SongSeasonInfo | null;
  writable?: boolean;
  /** 待播队列水位 K（默认 8）。 */
  queue_target_size?: number;
  announcement?: SongAnnouncement | null;
  grades: SongGradeOption[];
  rule: {
    banned_ip_keywords: string[];
    banned_song_keys: string[];
    banned_artists: string[];
    banned_title_keywords: string[];
    blocked_languages: string[];
    blocked_language_other: string;
    allow_instrumental: boolean;
    custom_prompt: string;
  } | null;
  ai: { configured: boolean; enabled: boolean; model: string };
  inherited_from?: { id: number; name: string } | null;
  can_undo?: boolean;
  previous_structure?: {
    season: { id: number; name: string };
    grades: { key: string; label: string; sort: number; classes: string[] }[];
  } | null;
}

export interface SongInheritanceSkippedGroup {
  reason: string;
  count: number;
  titles: string[];
}

/** 启用新学期前预览：上学期已通过未播放歌曲的可继承数量与跳过原因。 */
export interface SongInheritancePreview {
  previous_season: { id: number; name: string } | null;
  eligible_count: number;
  skipped_count: number;
  total_count: number;
  skipped_groups: SongInheritanceSkippedGroup[];
}

export interface SongInheritanceResult extends SongInheritancePreview {
  inherited_count: number;
  student_profiles_created: number;
}

export interface SongSeasonActionResult {
  season: SongSeasonInfo;
  inheritance?: SongInheritanceResult;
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

/** 管理端学期一览：顶部切换器 + 历史归档查看。 */
export interface SongSeasonSummary extends SongSeasonInfo {
  is_active: boolean;
  writable: boolean;
  counts: {
    students: number;
    submissions: number;
    played: number;
    classes: number;
    covered_classes: number;
  };
}

export interface SongSeasonsResponse {
  active_id: number | null;
  seasons: SongSeasonSummary[];
}

/** AI 配置：api_key 永远不回显，只有 api_key_set 布尔。 */
export interface SongAIConfig {
  configured: boolean;
  enabled: boolean;
  ready: boolean;
  base_url: string;
  model: string;
  extra_headers: Record<string, string>;
  timeout_seconds: number;
  temperature: number;
  prompt_prefix: string;
  api_key_set: boolean;
  search_provider?: string;
  search_provider_label?: string;
  search_api_key_set?: boolean;
  search_base_url?: string;
  search_max_results?: number;
  agent_max_steps?: number;
  search_ready?: boolean;
  warnings?: string[];
  can_undo?: boolean;
}

export interface SongAIConfigInput {
  enabled?: boolean;
  base_url?: string;
  api_key?: string;
  model?: string;
  extra_headers?: Record<string, string>;
  timeout_seconds?: number;
  temperature?: number;
  prompt_prefix?: string;
  search_provider?: string;
  search_api_key?: string;
  search_base_url?: string;
  search_max_results?: number;
  agent_max_steps?: number;
}

export interface SongAITestResult {
  ok: boolean;
  latency_ms?: number;
  model?: string;
  reply?: string;
  error?: string;
}

export interface SongAISearchTestResult {
  ok: boolean;
  latency_ms?: number;
  count?: number;
  sample_title?: string;
  error?: string;
}

export interface SongAIRereviewTask {
  job_id: string;
  season_id: number;
  season_name: string;
  status: "running" | "done" | "stopped" | "failed";
  total: number;
  done: number;
  succeeded: number;
  failed: number;
  skipped: number;
  rejected: number;
  started_at: string;
  updated_at: string;
  finished_at: string | null;
  actor_id: number | null;
  actor_name: string;
  last_error: string;
  stopping: boolean;
}

export interface SongAIRereviewStatus {
  season_id: number | null;
  eligible_count: number;
  excluded_statuses: string[];
  task: SongAIRereviewTask | null;
  busy_other_season: boolean;
}

export interface SongAuditLog {
  id: number;
  action: string;
  action_label: string;
  actor: string;
  target_type: string;
  target_id: number | null;
  song: {
    song_name: string;
    student_name?: string;
    grade?: string;
    class_name?: string;
  } | null;
  decision: string;
  summary: Record<string, string>;
  review_change: {
    id: number;
    status_label: string;
    version: string;
    action: "approve" | "reject" | null;
  } | null;
  created_at: string;
}

export interface SongSubmissionPage {
  season: SongSeasonInfo | null;
  total: number;
  page: number;
  page_size: number;
  results: SongSubmission[];
}

/** 管理端学生名单行（含未投稿学生）。 */
export interface SongStudentRow {
  id: number;
  real_name: string;
  grade: string;
  grade_key: string;
  class_name: string;
  class_locked: boolean;
  submit_count: number;
  success_count: number;
  submission_count: number;
}

export interface SongStudentPage {
  season: SongSeasonInfo | null;
  total: number;
  page: number;
  page_size: number;
  results: SongStudentRow[];
}

export interface SongAuditPage {
  season: SongSeasonInfo | null;
  total: number;
  page: number;
  page_size: number;
  results: SongAuditLog[];
}

function withQuery(path: string, params: Record<string, unknown>): string {
  const search = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value === undefined || value === null || value === "") return;
    search.set(key, String(value));
  });
  const query = search.toString();
  return query ? `${path}?${query}` : path;
}

/** 带会话下载（Excel 导出）：fetch → blob → <a download>，403/400 能拿到 detail。 */
export async function songDownload(url: string, filename: string): Promise<void> {
  const res = await fetch(url, { credentials: "include" });
  if (!res.ok) {
    let detail = `下载失败（${res.status}）`;
    try {
      const data = await res.json();
      if (typeof data?.detail === "string") detail = data.detail;
    } catch {
      /* 非 JSON 响应：沿用状态码文案 */
    }
    throw new Error(detail);
  }
  const blob = await res.blob();
  const href = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = href;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(href), 10_000);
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
  saveProfile: (data: { grade_key: string; class_name: string }) =>
    request("/profile/", { method: "POST", body: JSON.stringify(data) }),
  my: (): Promise<{ results: SongSubmission[] }> => request("/submissions/"),
  create: (data: { title: string; artist: string; url: string }) =>
    request("/submissions/", { method: "POST", body: JSON.stringify(data) }),
  action: (id: number, action: "withdraw" | "appeal") =>
    request(`/submissions/${id}/${action}/`, { method: "POST" }),
  acknowledgeAnnouncement: (): Promise<{ acknowledged: boolean }> =>
    request("/announcement/ack/", { method: "POST" }),
  announcementText: (
    id: number, signal: AbortSignal,
  ): Promise<{ text: string; extract_note: string; extraction_pending: boolean }> =>
    request(`/announcement/${id}/text/`, { signal }),

  adminSeasons: (): Promise<SongSeasonsResponse> => request("/admin/seasons/"),
  adminConfig: (seasonId?: number | null): Promise<SongConfig> =>
    request(withQuery("/admin/config/", { season: seasonId })),
  adminConfigTemplate: (): Promise<SongConfig> =>
    request("/admin/config/?template=1"),
  uploadAnnouncement: (seasonId: number, file: File): Promise<{ announcement: SongAnnouncement }> => {
    const form = new FormData();
    form.append("season", String(seasonId));
    form.append("file", file);
    return request("/admin/announcement/", { method: "POST", body: form });
  },
  undoConfig: (seasonId: number) =>
    request(withQuery("/admin/config/undo/", { season: seasonId }), { method: "POST" }),
  undoAIConfig: (): Promise<SongAIConfig> =>
    request("/admin/ai/undo/", { method: "POST" }),
  saveConfig: (data: unknown): Promise<SongConfig> =>
    request("/admin/config/", { method: "PUT", body: JSON.stringify(data) }),
  seasonInheritancePreview: (seasonId?: number | null): Promise<SongInheritancePreview> =>
    request(withQuery("/admin/season/inheritance/", { season: seasonId })),
  adminSeason: (
    action: "activate" | "archive" | "unarchive" | "suspend" | "resume",
    seasonId?: number,
    reason?: string,
    options?: { inherit_unplayed?: boolean; use_previous_grade_class?: boolean },
  ): Promise<SongSeasonActionResult> =>
    request("/admin/season/", {
      method: "POST",
      body: JSON.stringify({ action, season_id: seasonId, reason, ...options }),
    }),
  aiConfig: (): Promise<SongAIConfig> => request("/admin/ai/"),
  saveAIConfig: (data: SongAIConfigInput): Promise<SongAIConfig> =>
    request("/admin/ai/", { method: "PUT", body: JSON.stringify(data) }),
  testAIConfig: (data: SongAIConfigInput & { dry_run?: boolean }): Promise<SongAITestResult> =>
    request("/admin/ai/test/", { method: "POST", body: JSON.stringify(data) }),
  testAISearch: (data: SongAIConfigInput): Promise<SongAISearchTestResult> =>
    request("/admin/ai/search-test/", { method: "POST", body: JSON.stringify(data) }),
  aiModels: (data: SongAIConfigInput): Promise<{ ok: boolean; models?: string[]; error?: string }> =>
    request("/admin/ai/models/", { method: "POST", body: JSON.stringify(data) }),
  aiRereviewStatus: (seasonId?: number | null): Promise<SongAIRereviewStatus> =>
    request(withQuery("/admin/ai/rereview/", { season: seasonId })),
  startAIRereview: (seasonId: number): Promise<SongAIRereviewStatus> =>
    request(withQuery("/admin/ai/rereview/", { season: seasonId }), { method: "POST" }),
  stopAIRereview: (seasonId: number): Promise<SongAIRereviewStatus> =>
    request(withQuery("/admin/ai/rereview/stop/", { season: seasonId }), { method: "POST" }),
  reviewQueue: (seasonId?: number | null): Promise<{
    season: SongSeasonInfo | null;
    writable: boolean;
    count: number;
    results: SongSubmission[];
  }> => request(withQuery("/admin/review/", { season: seasonId })),
  review: (id: number, action: "approve" | "reject", note: string) =>
    request(`/admin/review/${id}/`, { method: "POST", body: JSON.stringify({ action, note }) }),
  changeReview: (season: number, id: number, version: string, action: "approve" | "reject", note: string) =>
    request(withQuery(`/admin/review/${id}/change/`, { season }), {
      method: "POST",
      body: JSON.stringify({ action, version, note }),
    }),
  startSubmissionRereview: (id: number): Promise<SongRereviewJob> =>
    request(`/admin/submissions/${id}/ai-rereview/`, { method: "POST" }),
  getSubmissionRereview: (id: number, job_id: string): Promise<SongRereviewJob> =>
    request(withQuery(`/admin/submissions/${id}/ai-rereview/`, { job_id })),
  aiRetry: (id: number) =>
    request(`/admin/submissions/${id}/ai-retry/`, { method: "POST" }),
  pool: (seasonId?: number | null): Promise<{
    season: SongSeasonInfo | null;
    total: number;
    results: SongSubmission[];
  }> => request(withQuery("/admin/pool/", { season: seasonId })),
  poolReject: (submissionId: number, note: string): Promise<{ submission: SongSubmission }> =>
    request(`/admin/pool/${submissionId}/reject/`, {
      method: "POST",
      body: JSON.stringify({ note }),
    }),
  week: (seasonId?: number | null): Promise<{
    season: SongSeasonInfo | null;
    week: { iso_year: number; iso_week: number; grade_order: number[] } | null;
    draws: SongDraw[];
    carry: SongDraw[];
  }> => request(withQuery("/admin/week/", { season: seasonId })),
  redraw: (drawId: number) => request(`/admin/week/${drawId}/redraw/`, { method: "POST" }),
  stats: (seasonId?: number | null): Promise<SongStats> =>
    request(withQuery("/admin/stats/", { season: seasonId })),
  submissions: (params: {
    season?: number | null;
    status?: string;
    grade?: string;
    klass?: string;
    q?: string;
    page?: number;
    page_size?: number;
  }): Promise<SongSubmissionPage> => request(withQuery("/admin/submissions/", params)),
  students: (params: {
    season?: number | null;
    grade?: string;
    klass?: string;
    q?: string;
    page?: number;
    page_size?: number;
  }): Promise<SongStudentPage> => request(withQuery("/admin/students/", params)),
  audit: (params: { season?: number | null; action?: string; page?: number; page_size?: number }): Promise<SongAuditPage> =>
    request(withQuery("/admin/audit/", params)),
  weekReport: (
    seasonId?: number | null,
    isoYear?: number,
    isoWeek?: number,
  ): Promise<SongWeekReportResponse> => {
    const params: Record<string, unknown> = { season: seasonId };
    if (isoYear && isoWeek) {
      params.iso_year = isoYear;
      params.iso_week = isoWeek;
    }
    return request(withQuery("/admin/report/", params));
  },
  exportSubmissionsUrl: (params: {
    season?: number | null;
    status?: string;
    grade?: string;
    klass?: string;
    q?: string;
  }): string => `/events/song${withQuery("/admin/export/submissions.xlsx", params)}`,
  exportScheduleUrl: (params: {
    season?: number | null;
    iso_year?: number;
    iso_week?: number;
  }): string => `/events/song${withQuery("/admin/export/schedule.xlsx", params)}`,
  exportNextWeekUrl: (params: { season?: number | null }): string =>
    `/events/song${withQuery("/admin/export/next-week.xlsx", params)}`,
  generateNextWeek: (params: { season?: number | null }): Promise<{
    iso_year: number;
    iso_week: number;
    days: string[];
    count: number;
  }> => request(withQuery("/admin/next-week/generate/", params), { method: "POST" }),

  broadcastToday: (): Promise<{
    season: SongSeasonInfo | null;
    date: string;
    running: boolean;
    stopped: boolean;
    draws: SongDraw[];
    no_candidate?: boolean;
    next_week_changed?: boolean;
    /** 下一跑操日已落库排期（通常为空，当天首次访问才惰性抽取）。 */
    next_day: { date: string; draws: SongDraw[] } | null;
  }> => request("/broadcast/today/"),
  broadcastAction: (drawId: number, action: "played" | "invalid", note = "") =>
    request(`/broadcast/draws/${drawId}/`, { method: "POST", body: JSON.stringify({ action, note }) }),
  undoPlayed: (drawId: number) =>
    request(`/broadcast/draws/${drawId}/undo/played/`, { method: "POST" }),
  undoInvalid: (drawId: number) =>
    request(`/broadcast/draws/${drawId}/undo/invalid/`, { method: "POST" }),
  undoRedraw: (drawId: number) =>
    request(`/admin/week/${drawId}/undo-redraw/`, { method: "POST" }),
  undoReview: (id: number) =>
    request(`/admin/review/${id}/undo/`, { method: "POST" }),
  studentProfile: (id: number, data: {
    real_name?: string; grade_key?: string; class_name?: string; unlock?: boolean;
  }) => request(`/admin/students/${id}/profile/`, { method: "POST", body: JSON.stringify(data) }),
  studentRefund: (id: number) =>
    request(`/admin/students/${id}/refund/`, { method: "POST" }),
  restoreSubmission: (id: number) =>
    request(`/admin/submissions/${id}/restore/`, { method: "POST" }),
  broadcastStop: (): Promise<{ count: number; stopped: boolean }> =>
    request("/broadcast/stop/", { method: "POST" }),
  broadcastResume: (): Promise<{ count: number; stopped: boolean }> =>
    request("/broadcast/resume/", { method: "POST" }),

  // —— 待播队列（新模型） ——
  queue: (seasonId?: number | null): Promise<SongQueueState> =>
    request(withQuery("/admin/queue/", { season: seasonId })),
  queueRefill: (seasonId?: number | null): Promise<SongQueueState> =>
    request(withQuery("/admin/queue/refill/", { season: seasonId }), { method: "POST" }),
  queueEnqueue: (seasonId?: number | null): Promise<SongQueueState> =>
    request(withQuery("/admin/queue/enqueue/", { season: seasonId }), { method: "POST" }),
  queueRedraw: (itemId: number): Promise<SongQueueState> =>
    request(`/admin/queue/${itemId}/redraw/`, { method: "POST" }),
  queueReject: (itemId: number, note: string): Promise<SongQueueState> =>
    request(`/admin/queue/${itemId}/reject/`, {
      method: "POST",
      body: JSON.stringify({ note }),
    }),
  queueUndoRedraw: (itemId: number): Promise<SongQueueState> =>
    request(`/admin/queue/${itemId}/undo-redraw/`, { method: "POST" }),
  queueExportUrl: (seasonId?: number | null): string =>
    `/events/song${withQuery("/admin/queue/export.xlsx", { season: seasonId })}`,
  queueReport: (
    seasonId?: number | null,
    isoYear?: number,
    isoWeek?: number,
  ): Promise<SongQueueReportResponse> => {
    const params: Record<string, unknown> = { season: seasonId };
    if (isoYear && isoWeek) {
      params.iso_year = isoYear;
      params.iso_week = isoWeek;
    }
    return request(withQuery("/admin/queue/report/", params));
  },
  broadcastQueue: (): Promise<SongBroadcastQueue> => request("/broadcast/queue/"),
  broadcastQueueAction: (itemId: number, action: "played" | "invalid", note = "") =>
    request(`/broadcast/queue/${itemId}/${action}/`, {
      method: "POST",
      body: JSON.stringify({ note }),
    }),
  broadcastQueueUndo: (itemId: number, action: "played" | "invalid") =>
    request(`/broadcast/queue/${itemId}/undo/${action}/`, { method: "POST" }),
};
