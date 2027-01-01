import { useRef, useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import AppShell from "../../components/AppShell";
import MobilePage from "../../components/MobilePage";
import { isMobileDevice } from "../../utils/device";
import { api } from "../../api/client";
import {
  songApi,
  songDownload,
  type SongConfig,
  type SongInheritancePreview,
  type SongQueueItem,
  type SongQueueReport,
  type SongQueueState,
  type SongSeasonSummary,
  type SongStats,
  type SongSubmission,
} from "../../api/song";
import ConfirmModal from "../../components/ConfirmModal";
import SongAdminRejectDialog, {
  type SongAdminRejectTarget,
} from "../../components/song/SongAdminRejectDialog";
import AITab from "../../components/song/admin/AITab";
import SubmissionsTab from "../../components/song/admin/SubmissionsTab";
import StudentsTab from "../../components/song/admin/StudentsTab";
import AuditTab from "../../components/song/admin/AuditTab";
import ReviewActions from "../../components/song/admin/ReviewActions";
import { errMessage, fmtTime } from "../../components/song/admin/pure";
import "../../styles/song.css";

type TabKey =
  | "config"
  | "ai"
  | "review"
  | "pool"
  | "queue"
  | "report"
  | "submissions"
  | "students"
  | "audit"
  | "stats";

const TABS: { key: TabKey; label: string }[] = [
  { key: "config", label: "学期配置" },
  { key: "ai", label: "AI 审核" },
  { key: "review", label: "审核队列" },
  { key: "pool", label: "待播池" },
  { key: "queue", label: "待播队列" },
  { key: "report", label: "周报" },
  { key: "submissions", label: "投稿检索" },
  { key: "students", label: "学生名单" },
  { key: "audit", label: "审计日志" },
  { key: "stats", label: "统计" },
];

/** 标准开班组：高中三个年级各 1～8 班，初中六～九年级各 1～9 班。 */
const STANDARD_GRADES = [
  { key: "g1", label: "高一", group: "高中", classCount: 8 },
  { key: "g2", label: "高二", group: "高中", classCount: 8 },
  { key: "g3", label: "高三", group: "高中", classCount: 8 },
  { key: "g6", label: "六年级", group: "初中", classCount: 9 },
  { key: "g7", label: "七年级", group: "初中", classCount: 9 },
  { key: "g8", label: "八年级", group: "初中", classCount: 9 },
  { key: "g9", label: "九年级", group: "初中", classCount: 9 },
];

const STANDARD_GRADE_KEYS = new Set(STANDARD_GRADES.map((grade) => grade.key));

/** 班级名自然排序：1班 < 2班 < 10班。 */
function classSort(a: string, b: string): number {
  return a.localeCompare(b, "zh-Hans-CN", { numeric: true });
}

const WEEKDAYS = [
  { value: 1, label: "周一" }, { value: 2, label: "周二" }, { value: 3, label: "周三" },
  { value: 4, label: "周四" }, { value: 5, label: "周五" }, { value: 6, label: "周六" },
  { value: 7, label: "周日" },
];

interface ClassDraft {
  id?: number;
  name: string;
}

interface GradeDraft {
  id?: number;
  key: string;
  label: string;
  classes: ClassDraft[];
  inactiveClasses: ClassDraft[];
}

interface InactiveGrade {
  id?: number;
  key: string;
  label: string;
  classes: ClassDraft[];
  inactiveClasses: ClassDraft[];
}

interface SeasonDraft {
  id: number;
  name: string;
  start_date: string;
  end_date: string;
  run_weekdays: number[];
  status: string;
  queue_target_size: number;
}

const EMPTY_SEASON: SeasonDraft = {
  id: 0,
  name: "",
  start_date: "",
  end_date: "",
  run_weekdays: [1, 2, 3, 4, 5],
  status: "draft",
  queue_target_size: 8,
};

const EMPTY_RULE = {
  banned_ip_keywords: "",
  banned_song_keys: "",
  banned_artists: "",
  banned_title_keywords: "",
  blocked_languages: [] as string[],
  blocked_language_other: "",
  allow_instrumental: true,
  custom_prompt: "",
};

function lines(value: string): string[] {
  return value.split("\n").map((item) => item.trim()).filter(Boolean);
}

function csvCell(value: string | number | null | undefined): string {
  const text = String(value ?? "");
  return /[",\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

/** 周报导出：带 BOM，Excel 直接打开不乱码。 */
function downloadReportCsv(report: SongQueueReport): void {
  const header = ["周次", "年级", "班级", "学生", "歌名", "演唱者", "平台", "链接", "播放时间"];
  const rows = report.rows.map((row) => [
    report.week.label,
    row.grade,
    row.class_name,
    row.student_name,
    row.title,
    row.artist,
    row.platform_label,
    row.url,
    row.played_at ? new Date(row.played_at).toLocaleString("zh-CN") : "",
  ]);
  const body = [header, ...rows].map((row) => row.map(csvCell).join(",")).join("\r\n");
  const blob = new Blob([`\ufeff${body}`], { type: "text/csv;charset=utf-8" });
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = `跑操点歌-${report.week.label}-周报.csv`;
  link.click();
  URL.revokeObjectURL(link.href);
}

export default function SongManagePage() {
  const [allowed, setAllowed] = useState<boolean | null>(null);
  const [canManage, setCanManage] = useState(false);
  const [tab, setTab] = useState<TabKey>("config");

  const [seasons, setSeasons] = useState<SongSeasonSummary[]>([]);
  const [seasonId, setSeasonId] = useState<number | null>(null);
  const selectedSeason = seasons.find((item) => item.id === seasonId) || null;
  const writable = !selectedSeason || selectedSeason.writable;

  const [config, setConfig] = useState<SongConfig | null>(null);
  const [announcementFile, setAnnouncementFile] = useState<File | null>(null);
  const [uploadingAnnouncement, setUploadingAnnouncement] = useState(false);
  const [queue, setQueue] = useState<SongSubmission[]>([]);
  const [recentDecisions, setRecentDecisions] = useState<
    { id: number; title: string; artist: string; action: "approve" | "reject" }[]
  >([]);
  const [reviewWritable, setReviewWritable] = useState(true);
  const [pool, setPool] = useState<SongSubmission[]>([]);
  const [queueState, setQueueState] = useState<SongQueueState | null>(null);
  const [stats, setStats] = useState<SongStats | null>(null);
  const [report, setReport] = useState<SongQueueReport | null>(null);
  const [reportWeeks, setReportWeeks] = useState<
    { iso_year: number; iso_week: number; label: string; reported: boolean }[]
  >([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const [season, setSeason] = useState<SeasonDraft>(EMPTY_SEASON);
  const [grades, setGrades] = useState<GradeDraft[]>([]);
  const [inactiveGrades, setInactiveGrades] = useState<InactiveGrade[]>([]);
  /** 本次编辑中刚取消勾选的年级草稿：重新勾选时按当前勾选状态恢复（不复活停用班级）。 */
  const [closedGrades, setClosedGrades] = useState<Record<string, GradeDraft>>({});
  /** 本学期已知年级（含已停用）：用于勾选恢复时取回原 id，并区分启用 / 停用班级。 */
  const knownGrades = useMemo(() => {
    const map = new Map<string, {
      label: string;
      classes: ClassDraft[];
      inactiveClasses: ClassDraft[];
    }>();
    (config?.grades || []).forEach((grade) => {
      map.set(grade.key, {
        label: grade.label,
        classes: grade.classes
          .filter((klass) => klass.active !== false)
          .map((klass) => ({ id: klass.id, name: klass.name })),
        inactiveClasses: grade.classes
          .filter((klass) => klass.active === false)
          .map((klass) => ({ id: klass.id, name: klass.name })),
      });
    });
    inactiveGrades.forEach((grade) => {
      if (!map.has(grade.key)) {
        map.set(grade.key, {
          label: grade.label,
          classes: grade.classes,
          inactiveClasses: grade.inactiveClasses,
        });
      }
    });
    return map;
  }, [config, inactiveGrades]);

  const standardGradeRows = STANDARD_GRADES;

  /** 非标准年级（历史遗留键）：仍然保留可勾选，不因改版而被静默停用。 */
  const extraGrades = useMemo(() => {
    const keys = new Set<string>();
    (config?.grades || []).forEach((grade) => {
      if (!STANDARD_GRADE_KEYS.has(grade.key)) keys.add(grade.key);
    });
    inactiveGrades.forEach((grade) => {
      if (!STANDARD_GRADE_KEYS.has(grade.key)) keys.add(grade.key);
    });
    grades.forEach((grade) => {
      if (!STANDARD_GRADE_KEYS.has(grade.key)) keys.add(grade.key);
    });
    return [...keys].sort().map((key) => ({
      key,
      label: grades.find((grade) => grade.key === key)?.label
        || knownGrades.get(key)?.label || key,
    }));
  }, [grades, inactiveGrades, config, knownGrades]);

  function classNamesFor(key: string, standardCount: number): string[] {
    const names = new Set<string>();
    for (let index = 1; index <= standardCount; index += 1) names.add(`${index}班`);
    grades.find((grade) => grade.key === key)?.classes.forEach((klass) => names.add(klass.name));
    const known = knownGrades.get(key);
    known?.classes.forEach((klass) => names.add(klass.name));
    known?.inactiveClasses.forEach((klass) => names.add(klass.name));
    return [...names].sort(classSort);
  }

  function existingClassId(gradeKey: string, name: string): number | undefined {
    return (config?.grades || []).find((grade) => grade.key === gradeKey)
      ?.classes.find((klass) => klass.name === name)?.id
      ?? inactiveGrades.find((grade) => grade.key === gradeKey)
        ?.classes.find((klass) => klass.name === name)?.id;
  }

  function toggleGrade(key: string, label: string, enabled: boolean) {
    if (!enabled) {
      // 取消勾选 = 停用（保存时后端置 active=False，历史投稿与排期保留）。
      // 记住当前勾选结果，重新勾选时按它恢复，避免把已单独停用的班级重新启用。
      const current = grades.find((grade) => grade.key === key);
      if (current) {
        setClosedGrades((prev) => ({
          ...prev,
          [key]: {
            ...current,
            classes: current.classes.map((klass) => ({ ...klass })),
            inactiveClasses: current.inactiveClasses.map((klass) => ({ ...klass })),
          },
        }));
      }
      setGrades((prev) => prev.filter((grade) => grade.key !== key));
      return;
    }
    const closed = closedGrades[key];
    if (closed) {
      setClosedGrades((prev) => {
        const next = { ...prev };
        delete next[key];
        return next;
      });
      setGrades((prev) => (prev.some((grade) => grade.key === key) ? prev : [
        ...prev,
        {
          ...closed,
          label,
          classes: closed.classes.map((klass) => ({ ...klass })),
          inactiveClasses: closed.inactiveClasses.map((klass) => ({ ...klass })),
        },
      ]));
      return;
    }
    const known = knownGrades.get(key);
    setGrades((prev) => (prev.some((grade) => grade.key === key) ? prev : [
      ...prev,
      // 重新勾选只恢复此前处于启用状态的班级；单独停用的班级保持停用。
      {
        key,
        label,
        classes: (known?.classes || []).map((klass) => ({ ...klass })),
        inactiveClasses: (known?.inactiveClasses || []).map((klass) => ({ ...klass })),
      },
    ]));
  }

  function toggleClass(gradeKey: string, name: string, enabled: boolean) {
    setGrades((prev) => prev.map((grade) => {
      if (grade.key !== gradeKey) return grade;
      if (!enabled) {
        return { ...grade, classes: grade.classes.filter((klass) => klass.name !== name) };
      }
      if (grade.classes.some((klass) => klass.name === name)) return grade;
      const id = existingClassId(gradeKey, name);
      return { ...grade, classes: [...grade.classes, id ? { id, name } : { name }] };
    }));
  }
  const [inheritedFrom, setInheritedFrom] = useState<{ id: number; name: string } | null>(null);
  const [canUnarchive, setCanUnarchive] = useState(false);
  const [suspendOpen, setSuspendOpen] = useState(false);
  const [suspendReason, setSuspendReason] = useState("");
  const [suspendError, setSuspendError] = useState("");
  const [activateOpen, setActivateOpen] = useState(false);
  const [activatePreview, setActivatePreview] = useState<SongInheritancePreview | null>(null);
  const [activatePreviewLoading, setActivatePreviewLoading] = useState(false);
  const [activateError, setActivateError] = useState("");
  const [inheritUnplayed, setInheritUnplayed] = useState(false);
  const [usePreviousGradeClass, setUsePreviousGradeClass] = useState(true);
  const [activating, setActivating] = useState(false);
  const [rule, setRule] = useState({ ...EMPTY_RULE });
  const [rejectNotes, setRejectNotes] = useState<Record<number, string>>({});
  const [adminRejectTarget, setAdminRejectTarget] = useState<SongAdminRejectTarget | null>(null);

  const showError = useCallback((message: string) => {
    setError(message);
    setNotice("");
  }, []);
  const showNotice = useCallback((message: string) => {
    setNotice(message);
    setError("");
  }, []);

  const applyConfig = useCallback((data: SongConfig) => {
    setConfig(data);
    setClosedGrades({});
    if (data.season) {
      setSeason({
        id: data.season.id, name: data.season.name, start_date: data.season.start_date,
        end_date: data.season.end_date, run_weekdays: data.season.run_weekdays,
        status: data.season.status,
        queue_target_size: data.queue_target_size ?? 8,
      });
    } else {
      setSeason(EMPTY_SEASON);
    }
    const allGrades = data.grades || [];
    setGrades(allGrades.filter((g) => g.active !== false).map((g) => ({
      id: g.id,
      key: g.key,
      label: g.label,
      classes: g.classes
        .filter((c) => c.active !== false)
        .map((c) => ({ id: c.id, name: c.name })),
      inactiveClasses: g.classes
        .filter((c) => c.active === false)
        .map((c) => ({ id: c.id, name: c.name })),
    })));
    setInactiveGrades(allGrades.filter((g) => g.active === false).map((g) => ({
      id: g.id,
      key: g.key,
      label: g.label,
      classes: g.classes
        .filter((c) => c.active !== false)
        .map((c) => ({ id: c.id, name: c.name })),
      inactiveClasses: g.classes
        .filter((c) => c.active === false)
        .map((c) => ({ id: c.id, name: c.name })),
    })));
    setInheritedFrom(data.inherited_from ?? null);
    if (data.rule) {
      setRule({
        banned_ip_keywords: data.rule.banned_ip_keywords.join("\n"),
        banned_song_keys: data.rule.banned_song_keys.join("\n"),
        banned_artists: data.rule.banned_artists.join("\n"),
        banned_title_keywords: data.rule.banned_title_keywords.join("\n"),
        blocked_languages: data.rule.blocked_languages,
        blocked_language_other: data.rule.blocked_language_other,
        allow_instrumental: data.rule.allow_instrumental,
        custom_prompt: data.rule.custom_prompt,
      });
    } else {
      setRule({ ...EMPTY_RULE });
    }
  }, []);

  const loadSeasons = useCallback(async (preferred?: number | null) => {
    const data = await songApi.adminSeasons();
    setSeasons(data.seasons);
    setSeasonId((current) => {
      const candidate = preferred ?? current;
      if (candidate && data.seasons.some((item) => item.id === candidate)) return candidate;
      return data.active_id ?? data.seasons[0]?.id ?? 0;
    });
  }, []);

  useEffect(() => {
    api.me().then((me: any) => {
      const perms = me?.user?.permissions || me?.permissions || {};
      const manage = Boolean(perms.can_manage_songrequest);
      const review = Boolean(perms.can_review_songrequest);
      setCanUnarchive(Boolean(perms.can_unarchive_songrequest));
      setCanManage(manage);
      setAllowed(Boolean(manage || review));
      if (review && !manage) setTab("review");
      if (manage) {
        void loadSeasons().catch((err) => showError(errMessage(err)));
      }
    }).catch(() => setAllowed(false));
  }, [loadSeasons, showError]);

  const loadConfig = useCallback(async (id: number | null) => {
    setLoading(true);
    try {
      if (!id || id <= 0) {
        // 新建学期：继承最近一个学期已保存的准入规则（可修改）。
        applyConfig(await songApi.adminConfigTemplate());
      } else {
        applyConfig(await songApi.adminConfig(id));
      }
    } catch (err) {
      showError(errMessage(err));
    } finally {
      setLoading(false);
    }
  }, [applyConfig, showError]);

  useEffect(() => {
    if (!canManage) return;
    void loadConfig(seasonId);
  }, [canManage, seasonId, loadConfig]);

  const reviewRequest = useRef(0);
  const updateSubmission = useCallback((row: SongSubmission) => {
    setQueue((rows) => rows.map((item) => item.id === row.id ? row : item));
  }, []);

  const loadTab = useCallback(async (key: TabKey, sid: number | null) => {
    if (!allowed) return;
    if (key === "config" || key === "ai" || key === "submissions" || key === "audit") return;
    setLoading(true);
    setError("");
    try {
      if (key === "review") {
        const request = ++reviewRequest.current;
        const data = await songApi.reviewQueue(sid);
        if (request !== reviewRequest.current) return;
        setQueue(data.results);
        setReviewWritable(data.writable !== false);
      } else if (key === "pool") {
        const data = await songApi.pool(sid);
        setPool(data.results);
      } else if (key === "queue") {
        setQueueState(await songApi.queue(sid));
      } else if (key === "stats") {
        setStats(await songApi.stats(sid));
      } else if (key === "report") {
        const data = await songApi.queueReport(sid);
        setReport(data.report);
        setReportWeeks(data.weeks);
      }
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setLoading(false);
    }
  }, [allowed]);

  useEffect(() => {
    void loadTab(tab, seasonId);
    return () => {
      if (tab === "review") {
        ++reviewRequest.current;
        setQueue([]);
      }
    };
  }, [tab, seasonId, loadTab]);

  const reloadReview = useCallback(() => {
    void loadTab("review", seasonId);
  }, [loadTab, seasonId]);

  async function loadReport(isoYear?: number, isoWeek?: number) {
    setLoading(true);
    setError("");
    try {
      const data = await songApi.queueReport(seasonId, isoYear, isoWeek);
      setReport(data.report);
      setReportWeeks(data.weeks);
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setLoading(false);
    }
  }

  async function uploadAnnouncement() {
    if (!seasonId || !announcementFile) return;
    setUploadingAnnouncement(true);
    setError("");
    setNotice("");
    try {
      await songApi.uploadAnnouncement(seasonId, announcementFile);
      setAnnouncementFile(null);
      await loadConfig(seasonId);
      setNotice("公告已上传；学生需要重新阅读并确认。");
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setUploadingAnnouncement(false);
    }
  }

  async function saveConfig(e: FormEvent) {
    e.preventDefault();
    const otherActive = seasons.find((item) => item.is_active && item.id !== seasonId);
    if (
      season.status === "active"
      && otherActive
      && !window.confirm(`保存后《${otherActive.name}》会自动归档，确定？`)
    ) {
      return;
    }
    // 勾选矩阵按标准顺序落库（高中 → 初中 → 历史年级），班级按 1班、2班… 排。
    const gradeOrder = (key: string) => {
      const index = STANDARD_GRADES.findIndex((grade) => grade.key === key);
      return index === -1 ? STANDARD_GRADES.length : index;
    };
    const activePayload = [...grades]
      .filter((g) => g.key.trim() && g.label.trim())
      .sort((a, b) => gradeOrder(a.key) - gradeOrder(b.key))
      .map((g, index) => ({
        ...(g.id ? { id: g.id } : {}),
        key: g.key.trim(),
        label: g.label.trim(),
        sort: index,
        classes: [...g.classes]
          .filter((klass) => klass.name.trim())
          .sort((a, b) => classSort(a.name, b.name))
          .map((klass) => ({
            ...(klass.id ? { id: klass.id } : {}),
            name: klass.name.trim(),
          })),
      }));
    const payloadKeys = new Set(activePayload.map((g) => g.key));
    const payloadIds = new Set(activePayload.map((g) => g.id).filter(Boolean));
    const originalGrades = config?.grades || [];
    const removedGrades = originalGrades.filter(
      (g) => g.active !== false && !payloadKeys.has(g.key) && !payloadIds.has(g.id),
    );
    let removedClasses = 0;
    originalGrades.forEach((g) => {
      if (g.active === false) return;
      const draft = activePayload.find(
        (item) => (item.id && item.id === g.id) || item.key === g.key,
      );
      if (!draft) return;
      const names = new Set(draft.classes.map((klass) => klass.name));
      g.classes.forEach((klass) => {
        if (klass.active !== false && !names.has(klass.name)) removedClasses += 1;
      });
    });
    if (
      (removedGrades.length > 0 || removedClasses > 0)
      && !window.confirm(
        `保存后 ${removedGrades.length} 个年级、${removedClasses} 个班级将停用（历史投稿与排期保留）。确定？`,
      )
    ) {
      return;
    }
    setLoading(true);
    setError("");
    setNotice("");
    try {
      const data = await songApi.saveConfig({
        season: {
          ...(seasonId && seasonId > 0 ? { id: seasonId } : {}),
          name: season.name,
          start_date: season.start_date,
          end_date: season.end_date,
          run_weekdays: season.run_weekdays,
          status: season.status,
          queue_target_size: season.queue_target_size,
        },
        grades: activePayload,
        rule: {
          banned_ip_keywords: lines(rule.banned_ip_keywords),
          banned_song_keys: lines(rule.banned_song_keys),
          banned_artists: lines(rule.banned_artists),
          banned_title_keywords: lines(rule.banned_title_keywords),
          blocked_languages: rule.blocked_languages,
          blocked_language_other: rule.blocked_language_other,
          allow_instrumental: rule.allow_instrumental,
          custom_prompt: rule.custom_prompt,
        },
      });
      applyConfig(data);
      if (data.season) {
        setSeasonId(data.season.id);
        await loadSeasons(data.season.id);
      }
      setNotice("配置已保存。");
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setLoading(false);
    }
  }

  async function undoConfig() {
    if (!seasonId) return;
    if (!window.confirm("撤销上一次配置保存？会恢复保存前的年级 / 班级启用状态和准入规则。")) return;
    setLoading(true);
    setError("");
    setNotice("");
    try {
      await songApi.undoConfig(seasonId);
      await loadConfig(seasonId);
      await loadSeasons(seasonId);
      setNotice("已撤销上一次配置保存。");
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setLoading(false);
    }
  }

  async function changeSeason(action: "archive" | "unarchive") {
    if (!seasonId) return;
    const message = action === "archive"
      ? "归档后该学期只能查看、不能再修改，确定归档？"
      : "取消归档后该学期回到草稿，可重新编辑，确定？";
    if (!window.confirm(message)) return;
    setLoading(true);
    setError("");
    try {
      await songApi.adminSeason(action, seasonId);
      await loadSeasons(seasonId);
      await loadConfig(seasonId);
      setNotice(action === "archive" ? "学期已归档。" : "已取消归档，学期回到草稿。");
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setLoading(false);
    }
  }

  async function openActivate() {
    if (!seasonId) return;
    setActivateOpen(true);
    setActivatePreview(null);
    setActivatePreviewLoading(true);
    setActivateError("");
    setInheritUnplayed(false);
    setUsePreviousGradeClass(true);
    try {
      setActivatePreview(await songApi.seasonInheritancePreview(seasonId));
    } catch (err) {
      setActivateError(errMessage(err));
    } finally {
      setActivatePreviewLoading(false);
    }
  }

  async function confirmActivate() {
    if (!seasonId || activating) return;
    setActivating(true);
    setActivateError("");
    try {
      const inherit = inheritUnplayed && usePreviousGradeClass;
      const data = await songApi.adminSeason("activate", seasonId, undefined, {
        inherit_unplayed: inherit,
        use_previous_grade_class: usePreviousGradeClass,
      });
      setActivateOpen(false);
      await loadSeasons(seasonId);
      await loadConfig(seasonId);
      const result = data.inheritance;
      if (inherit && result) {
        setNotice(
          result.inherited_count > 0
            ? `学期已启用，已继承 ${result.inherited_count} 首上学期未播放歌曲${
              result.skipped_count > 0 ? `（跳过 ${result.skipped_count} 首）` : ""
            }。`
            : `学期已启用，没有可继承歌曲${
              result.skipped_count > 0 ? `（跳过 ${result.skipped_count} 首）` : ""
            }。`,
        );
      } else {
        setNotice("学期已启用。");
      }
    } catch (err) {
      setActivateError(errMessage(err));
    } finally {
      setActivating(false);
    }
  }

  async function submitSuspend() {
    if (!seasonId) return;
    const reason = suspendReason.trim();
    if (!reason) {
      setSuspendError("请填写中止原因");
      return;
    }
    setLoading(true);
    setSuspendError("");
    setError("");
    try {
      await songApi.adminSeason("suspend", seasonId, reason);
      setSuspendOpen(false);
      setSuspendReason("");
      await loadSeasons(seasonId);
      await loadConfig(seasonId);
      setNotice("点歌服务已中止，学生页会显示中止提示与原因。");
    } catch (err) {
      setSuspendError(errMessage(err));
    } finally {
      setLoading(false);
    }
  }

  async function resumeService() {
    if (!seasonId) return;
    if (!window.confirm("恢复服务后学生可正常进入点歌页面，确定恢复？")) return;
    setLoading(true);
    setError("");
    setNotice("");
    try {
      await songApi.adminSeason("resume", seasonId);
      await loadSeasons(seasonId);
      await loadConfig(seasonId);
      setNotice("点歌服务已恢复。");
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setLoading(false);
    }
  }

  function copyStructure() {
    const structure = config?.previous_structure;
    if (!structure) return;
    if (
      grades.length > 0
      && !window.confirm(`将用《${structure.season.name}》的年级班级替换当前列表，确定？`)
    ) {
      return;
    }
    setGrades(structure.grades.map((grade) => ({
      key: grade.key,
      label: grade.label,
      classes: grade.classes.map((name) => ({ name })),
      inactiveClasses: [],
    })));
    setInactiveGrades([]);
    setClosedGrades({});
    setNotice(`已复制《${structure.season.name}》的年级班级结构。`);
  }

  async function decide(id: number, action: "approve" | "reject") {
    const note = (rejectNotes[id] || "").trim();
    if (action === "reject" && !note) {
      setError("不通过必须填写理由");
      return;
    }
    setLoading(true);
    setError("");
    try {
      await songApi.review(id, action, note);
      const target = queue.find((item) => item.id === id);
      if (target) {
        setRecentDecisions((prev) => [
          { id, title: target.title, artist: target.artist, action },
          ...prev.filter((item) => item.id !== id),
        ].slice(0, 3));
      }
      setRejectNotes((prev) => ({ ...prev, [id]: "" }));
      await loadTab("review", seasonId);
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setLoading(false);
    }
  }

  async function retryAI(id: number) {
    setLoading(true);
    setError("");
    setNotice("");
    try {
      await songApi.aiRetry(id);
      setNotice("已重新提交 AI 初审，结果会回到审核队列。");
      await loadTab("review", seasonId);
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setLoading(false);
    }
  }

  async function undoDecision(id: number) {
    if (!window.confirm("撤销这次审核？投稿会回到待人工审核。")) return;
    setLoading(true);
    setError("");
    setNotice("");
    try {
      await songApi.undoReview(id);
      setRecentDecisions((prev) => prev.filter((item) => item.id !== id));
      setNotice("已撤销审核，投稿回到待人工审核。");
      await loadTab("review", seasonId);
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setLoading(false);
    }
  }

  async function confirmAdminReject(reason: string) {
    const target = adminRejectTarget;
    if (!target) return;
    setLoading(true);
    setError("");
    setNotice("");
    try {
      if (target.source === "queue") {
        setQueueState(await songApi.queueReject(target.id, reason));
        setNotice(`已将《${target.title}》移出待播队列并标记为审核不通过。`);
      } else {
        await songApi.poolReject(target.id, reason);
        setPool((prev) => prev.filter((item) => item.id !== target.id));
        setNotice(`已将《${target.title}》标记为审核不通过。`);
      }
      setAdminRejectTarget(null);
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setLoading(false);
    }
  }

  async function undoQueueRedraw(itemId: number) {
    if (!window.confirm("撤销重抽？新曲会回到待播池，原曲恢复待播。")) return;
    setLoading(true);
    setError("");
    setNotice("");
    try {
      setQueueState(await songApi.queueUndoRedraw(itemId));
      setNotice("已撤销重抽。");
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setLoading(false);
    }
  }

  async function redrawQueueItem(itemId: number) {
    if (!window.confirm("确认重抽这一条？原曲会回到待播池，同位置同年级另抽一首。")) return;
    setLoading(true);
    setError("");
    try {
      setQueueState(await songApi.queueRedraw(itemId));
      setNotice("已重抽。");
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setLoading(false);
    }
  }

  async function refillQueue() {
    setLoading(true);
    setError("");
    try {
      const data = await songApi.queueRefill(seasonId);
      setQueueState(data);
      setNotice(`已补到水位：当前 ${data.queued_count} / ${data.target_size} 首。`);
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setLoading(false);
    }
  }

  async function enqueueOne() {
    setLoading(true);
    setError("");
    try {
      const data = await songApi.queueEnqueue(seasonId);
      setQueueState(data);
      setNotice("已追加一首到队尾。");
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setLoading(false);
    }
  }

  async function exportQueue() {
    setError("");
    try {
      await songDownload(songApi.queueExportUrl(seasonId), "跑操点歌-待播歌单.xlsx");
      setNotice("待播歌单已开始下载（并记录导出快照）。");
      await loadTab("queue", seasonId);
    } catch (err) {
      setError(errMessage(err));
    }
  }

  if (allowed === null) return <AppShell><div className="container song-loading">正在检查权限…</div></AppShell>;
  if (!allowed) {
    return (
      <AppShell>
        <div className="container song-container">
          <div className="card card-pad song-empty">
            <h2>没有访问权限</h2>
            <p className="muted">点歌管理端只对持「管理跑操点歌 / 审核跑操点歌」权限的账号开放。</p>
          </div>
        </div>
      </AppShell>
    );
  }

  const visibleTabs = canManage
    ? TABS
    : TABS.filter((item) => item.key === "review" || item.key === "pool");

  const pageBody = (
      <div className="page">
        <div className="page-head">
          <div className="container">
            <div className="page-head-row">
              <div>
                <h1>跑操点歌 · 管理端</h1>
                <p className="section-sub">配置学期、AI 审核、人工复核、排期与导出都在这里。</p>
              </div>
              <div className="song-head-side">
                {config?.ai && (
                  <span className={`badge ${config.ai.enabled ? "badge-success" : "badge-neutral"}`}>
                    AI {config.ai.enabled ? `已启用（${config.ai.model}）` : "未启用（全部转人工）"}
                  </span>
                )}
                <a className="song-inline-link" href="#/song">学生页面</a>
                <a className="song-inline-link" href="#/song/broadcast">广播台</a>
              </div>
            </div>
          </div>
        </div>

        <div className="container song-container">
          {error && <div className="song-alert song-alert-error">{error}</div>}
          {notice && <div className="song-alert song-alert-ok">{notice}</div>}

          {canManage && (
            <div className="song-season-bar">
              <label className="field">
                <span>当前学期</span>
                <select
                  className="select"
                  value={seasonId ?? ""}
                  onChange={(e) => setSeasonId(Number(e.target.value))}
                >
                  {seasons.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.name}（{item.status_label}）
                    </option>
                  ))}
                  <option value={0}>＋ 新建学期</option>
                </select>
              </label>
              <button className="btn btn-secondary btn-sm" type="button" onClick={() => setSeasonId(0)}>
                新建学期
              </button>
              {selectedSeason && (
                <div className="song-season-meta">
                  <span className={`badge ${selectedSeason.writable ? "badge-brand" : "badge-neutral"}`}>
                    {selectedSeason.status_label}
                  </span>
                  {selectedSeason.suspended && (
                    <span className="badge badge-warning">已中止服务</span>
                  )}
                  <span className="muted">
                    投稿 {selectedSeason.counts.submissions} · 班级覆盖{" "}
                    {selectedSeason.counts.covered_classes}/{selectedSeason.counts.classes}
                  </span>
                </div>
              )}
              {!writable && (
                <span className="song-readonly-hint">历史学期只读</span>
              )}
            </div>
          )}

          {selectedSeason?.suspended && (
            <div className="song-alert song-alert-warn song-suspend-banner">
              <div className="song-suspend-banner-text">
                <strong>点歌服务已中止</strong>
                <span>学生页现在只显示「点歌系统暂时中止服务，请等待系统恢复。」及下方原因。</span>
                <span>原因：{selectedSeason.suspend_reason}</span>
              </div>
              {canManage && selectedSeason.writable && (
                <button className="btn btn-primary btn-sm" type="button" disabled={loading}
                  onClick={() => void resumeService()}>恢复服务</button>
              )}
            </div>
          )}

          <div className="song-tabs">
            {visibleTabs.map((item) => (
              <button key={item.key} type="button"
                className={`song-tab ${tab === item.key ? "active" : ""}`}
                onClick={() => setTab(item.key)}>
                {item.label}
              </button>
            ))}
            {loading && <span className="muted">加载中…</span>}
          </div>

          {tab === "config" && canManage && (
            <form className="card card-pad song-form" onSubmit={saveConfig}>
              <div className="song-form-foot">
                <h3>{seasonId ? "学期配置" : "新建学期"}</h3>
                {!!seasonId && seasonId > 0 && selectedSeason && (
                  <div className="song-inline-buttons">
                    {selectedSeason.status === "draft" && (
                      <button className="btn btn-primary btn-sm" type="button"
                        onClick={() => void openActivate()}>启用学期</button>
                    )}
                    {selectedSeason.status === "active" && (
                      <>
                        {selectedSeason.suspended ? (
                          <button className="btn btn-primary btn-sm" type="button"
                            onClick={() => void resumeService()}>恢复服务</button>
                        ) : (
                          <button className="btn btn-danger btn-sm" type="button"
                            onClick={() => {
                              setSuspendReason("");
                              setSuspendError("");
                              setSuspendOpen(true);
                            }}>中止服务</button>
                        )}
                        <button className="btn btn-ghost btn-sm" type="button"
                          onClick={() => void changeSeason("archive")}>归档学期</button>
                      </>
                    )}
                    {selectedSeason.status === "archived" && canUnarchive && (
                      <button className="btn btn-secondary btn-sm" type="button"
                        onClick={() => void changeSeason("unarchive")}>取消归档</button>
                    )}
                    {config?.can_undo && (
                      <button className="btn btn-ghost btn-sm" type="button" disabled={loading}
                        onClick={() => void undoConfig()}>撤销上次保存</button>
                    )}
                  </div>
                )}
              </div>
              {!seasonId && inheritedFrom && (
                <p className="song-alert song-alert-ok">
                  已从《{inheritedFrom.name}》继承准入规则，可修改；年级 / 班级不会自动继承，可用下方「复制上学期年级班级」按需复制。
                </p>
              )}
              {!writable && (
                <p className="song-alert song-alert-warn">
                  该学期已归档，只能查看；如需修改请先在顶部切换到草稿 / 进行中的学期。
                </p>
              )}
              <fieldset className="song-fieldset" disabled={!writable || loading}>
                <div className="song-form-grid">
                  <label className="field">
                    <span>名称</span>
                    <input className="input" value={season.name} required
                      placeholder="2026-2027 第一学期"
                      onChange={(e) => setSeason({ ...season, name: e.target.value })} />
                  </label>
                  <label className="field">
                    <span>开始日期</span>
                    <input className="input" type="date" value={season.start_date} required
                      onChange={(e) => setSeason({ ...season, start_date: e.target.value })} />
                  </label>
                  <label className="field">
                    <span>结束日期</span>
                    <input className="input" type="date" value={season.end_date} required
                      onChange={(e) => setSeason({ ...season, end_date: e.target.value })} />
                  </label>
                  <label className="field">
                    <span>状态</span>
                    <select className="select" value={season.status}
                      onChange={(e) => setSeason({ ...season, status: e.target.value })}>
                      <option value="draft">草稿</option>
                      <option value="active">进行中</option>
                      <option value="archived">已归档</option>
                    </select>
                  </label>
                  <label className="field">
                    <span>待播水位 K（1~30）</span>
                    <input className="input" type="number" min={1} max={30}
                      value={season.queue_target_size}
                      onChange={(e) => setSeason({
                        ...season,
                        queue_target_size: Math.max(1, Math.min(30, Number(e.target.value) || 8)),
                      })} />
                  </label>
                </div>
                <div className="field">
                  <span>跑操日</span>
                  <div className="song-checks">
                    {WEEKDAYS.map((day) => (
                      <label key={day.value} className="song-check">
                        <input type="checkbox" checked={season.run_weekdays.includes(day.value)}
                          onChange={(e) => setSeason({
                            ...season,
                            run_weekdays: e.target.checked
                              ? [...season.run_weekdays, day.value].sort((a, b) => a - b)
                              : season.run_weekdays.filter((x) => x !== day.value),
                          })} />
                        {day.label}
                      </label>
                    ))}
                  </div>
                </div>

                <h3>点歌公告</h3>
                <div className="song-announcement-admin">
                  {config?.announcement ? (
                    <p className="muted">
                      已上传：<a href={config.announcement.file_url} target="_blank" rel="noreferrer">
                        {config.announcement.file_name}
                      </a>
                      {" · "}
                      {config.announcement.uploaded_at.slice(0, 16).replace("T", " ")}
                      {config.announcement.extract_note && (
                        <span className="song-hint-error"> · {config.announcement.extract_note}</span>
                      )}
                    </p>
                  ) : (
                    <p className="muted">尚未上传公告。启用学期前必须上传 PDF / Word 公告。</p>
                  )}
                  <div className="song-announcement-upload">
                    <input
                      type="file"
                      className="input"
                      accept=".pdf,.docx,.doc,application/pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document,application/msword"
                      disabled={!seasonId || uploadingAnnouncement}
                      onChange={(event) => setAnnouncementFile(event.target.files?.[0] || null)}
                    />
                    <button
                      className="btn btn-secondary btn-sm"
                      type="button"
                      disabled={!seasonId || !announcementFile || uploadingAnnouncement}
                      onClick={() => void uploadAnnouncement()}
                    >
                      {uploadingAnnouncement ? "上传中…" : config?.announcement ? "替换公告" : "上传公告"}
                    </button>
                  </div>
                  <p className="muted">
                    {!seasonId
                      ? "先保存草稿，拿到学期 ID 后即可上传公告。"
                      : "支持 PDF / Word；替换后学生需要重新阅读并确认。"}
                  </p>
                </div>

                <h3>年级与班级</h3>
                <p className="muted">
                  按学校实际开班勾选即可：高中三个年级各 1～8 班，初中六～九年级各 1～9 班。
                  取消勾选 = 停用（历史投稿与排期保留，重新勾选即恢复）。
                </p>
                {!seasonId && config?.previous_structure && (
                  <div className="song-copy-structure">
                    <button className="btn btn-secondary btn-sm" type="button" onClick={copyStructure}>
                      复制上学期年级班级（{config.previous_structure.season.name}）
                    </button>
                    <span className="muted">只复制勾选范围，不带投稿、播放记录或停用状态。</span>
                  </div>
                )}
                {["高中", "初中"].map((group) => (
                  <div className="song-grade-group" key={group}>
                    <h4 className="song-grade-group-title">{group}</h4>
                    {standardGradeRows.filter((row) => row.group === group).map((row) => {
                      const draft = grades.find((g) => g.key === row.key);
                      return (
                        <div className="song-grade-block" key={row.key}>
                          <label className="song-check song-grade-check">
                            <input type="checkbox" checked={Boolean(draft)}
                              onChange={(e) => toggleGrade(row.key, row.label, e.target.checked)} />
                            <b>{row.label}</b>
                            <span className="muted">
                              {draft ? `已勾选 ${draft.classes.length} 个班` : "未启用"}
                            </span>
                          </label>
                          <div className="song-class-grid">
                            {classNamesFor(row.key, row.classCount).map((name) => (
                              <label key={name} className="song-check song-class-check">
                                <input type="checkbox" disabled={!draft}
                                  checked={Boolean(draft?.classes.some((klass) => klass.name === name))}
                                  onChange={(e) => toggleClass(row.key, name, e.target.checked)} />
                                {name}
                              </label>
                            ))}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                ))}
                {extraGrades.length > 0 && (
                  <div className="song-grade-group">
                    <h4 className="song-grade-group-title">其他年级（已存在）</h4>
                    <p className="muted">非标准年级保留在这里，勾选状态与上面一致；停用不删除历史。</p>
                    {extraGrades.map((row) => {
                      const draft = grades.find((g) => g.key === row.key);
                      return (
                        <div className="song-grade-block" key={row.key}>
                          <label className="song-check song-grade-check">
                            <input type="checkbox" checked={Boolean(draft)}
                              onChange={(e) => toggleGrade(row.key, row.label, e.target.checked)} />
                            <b>{row.label}</b>
                            <span className="muted">{row.key}</span>
                          </label>
                          <div className="song-class-grid">
                            {classNamesFor(row.key, 0).map((name) => (
                              <label key={name} className="song-check song-class-check">
                                <input type="checkbox" disabled={!draft}
                                  checked={Boolean(draft?.classes.some((klass) => klass.name === name))}
                                  onChange={(e) => toggleClass(row.key, name, e.target.checked)} />
                                {name}
                              </label>
                            ))}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}

                <h3>准入规则</h3>
                <div className="song-form-grid">
                  <div className="field">
                    <span>禁用歌词语言</span>
                    <div className="song-checks">
                      {[["ja", "日语"], ["ko", "韩语"], ["en", "英语"], ["other", "其他"]].map(([value, label]) => (
                        <label key={value} className="song-check">
                          <input type="checkbox" checked={rule.blocked_languages.includes(value)}
                            onChange={(e) => setRule({
                              ...rule,
                              blocked_languages: e.target.checked
                                ? [...rule.blocked_languages, value]
                                : rule.blocked_languages.filter((x) => x !== value),
                            })} />
                          {label}
                        </label>
                      ))}
                    </div>
                    {rule.blocked_languages.includes("other") && (
                      <label className="field song-language-other">
                        <span>其他禁用语言（多个语种用空格分隔，如：法语 德语）</span>
                        <input className="input" value={rule.blocked_language_other}
                          placeholder="法语 德语"
                          onChange={(e) => setRule({ ...rule, blocked_language_other: e.target.value })} />
                      </label>
                    )}
                  </div>
                  <label className="field song-check-line">
                    <span>纯音乐</span>
                    <label className="song-check">
                      <input type="checkbox" checked={rule.allow_instrumental}
                        onChange={(e) => setRule({ ...rule, allow_instrumental: e.target.checked })} />
                      允许
                    </label>
                  </label>
                </div>
                <div className="song-form-grid">
                  <label className="field">
                    <span>黑名单作品 IP（每行一条）</span>
                    <textarea className="textarea" rows={5} value={rule.banned_ip_keywords}
                      onChange={(e) => setRule({ ...rule, banned_ip_keywords: e.target.value })} />
                  </label>
                  <label className="field">
                    <span>黑名单歌曲（每行「歌名（歌手）」）</span>
                    <textarea className="textarea" rows={5} value={rule.banned_song_keys}
                      onChange={(e) => setRule({ ...rule, banned_song_keys: e.target.value })} />
                  </label>
                  <label className="field">
                    <span>禁用歌手（每行一条）</span>
                    <textarea className="textarea" rows={4} value={rule.banned_artists}
                      onChange={(e) => setRule({ ...rule, banned_artists: e.target.value })} />
                  </label>
                  <label className="field">
                    <span>禁用歌名词（每行一条）</span>
                    <textarea className="textarea" rows={4} value={rule.banned_title_keywords}
                      onChange={(e) => setRule({ ...rule, banned_title_keywords: e.target.value })} />
                  </label>
                </div>
                <label className="field">
                  <span>教师补充规则（拼进 AI prompt）</span>
                  <textarea className="textarea" rows={3} value={rule.custom_prompt}
                    onChange={(e) => setRule({ ...rule, custom_prompt: e.target.value })} />
                </label>
                <button className="btn btn-primary song-form-submit" type="submit" disabled={loading}>保存配置</button>
              </fieldset>
            </form>
          )}

          {tab === "ai" && canManage && (
            <AITab
              seasonId={seasonId && seasonId > 0 ? seasonId : null}
              writable={writable}
              onError={showError}
              onNotice={showNotice}
            />
          )}

          {tab === "review" && (
            <div className="song-review-list">
              {recentDecisions.length > 0 && (
                <div className="card card-pad song-review-recent">
                  <div className="song-review-recent-head">
                    <b>最近审核</b>
                    <span className="muted">误点可在这里撤销</span>
                  </div>
                  {recentDecisions.map((item) => (
                    <div className="song-review-recent-row" key={item.id}>
                      <span>
                        {item.title} — {item.artist} · {item.action === "approve" ? "已通过" : "已驳回"}
                      </span>
                      <button className="btn btn-ghost btn-sm" type="button" disabled={loading}
                        onClick={() => void undoDecision(item.id)}>撤销审核</button>
                    </div>
                  ))}
                </div>
              )}
              {!reviewWritable && (
                <div className="song-alert song-alert-warn">该学期已归档，审核结果只读。</div>
              )}
              {queue.length === 0 && <div className="card card-pad muted">人工审核队列是空的。</div>}
              {queue.map((sub) => (
                <article className="card card-pad song-review" key={sub.id}>
                  <div className="song-review-head">
                    <div>
                      <h3>{sub.title} <span className="muted">— {sub.artist}</span></h3>
                      <p className="muted">
                        {sub.student?.grade} {sub.student?.class_name} · {sub.student?.real_name}
                        {" · "}{sub.platform_label}
                      </p>
                    </div>
                    <span className="badge badge-warning">{sub.status_label}</span>
                  </div>
                  <p className="song-review-ai">
                    <b>AI：</b>{sub.ai_comment || "（无）"}
                    {sub.ai_confidence != null && <span className="muted"> · 置信度 {sub.ai_confidence}</span>}
                    {sub.ai_checked_at && <span className="muted"> · {fmtTime(sub.ai_checked_at)}</span>}
                  </p>
                  <p className="song-review-ai">
                    <b>元数据：</b>
                    {sub.metadata?.status === "matched"
                      ? `平台已校验（${sub.metadata.title} — ${sub.metadata.artist}）`
                      : (sub.metadata?.reason || "未做平台校验")}
                  </p>
                  <div className="song-review-links">
                    <a href={sub.url} target="_blank" rel="noopener noreferrer">打开单曲页</a>
                  </div>
                  {reviewWritable && (
                    <>
                      <input className="input" placeholder="不通过理由（通过可留空）"
                        value={rejectNotes[sub.id] || ""}
                        onChange={(e) => setRejectNotes({ ...rejectNotes, [sub.id]: e.target.value })} />
                      <ReviewActions sub={sub} loading={loading} decide={decide} retry={retryAI}
                        update={updateSubmission} reload={reloadReview} />
                    </>
                  )}
                </article>
              ))}
            </div>
          )}

          {tab === "pool" && (
            <div className="card card-pad">
              <h3>待播池（{pool.length}）</h3>
              {pool.length === 0 && <p className="muted">还没有通过审核的歌曲。</p>}
              <div className="song-table-wrap">
                <table className="table">
                  <thead><tr><th>年级</th><th>班级</th><th>学生</th><th>歌名</th><th>演唱者</th><th>链接</th><th>操作</th></tr></thead>
                  <tbody>
                    {pool.map((sub) => (
                      <tr key={sub.id}>
                        <td>{sub.student?.grade}</td>
                        <td>{sub.student?.class_name}</td>
                        <td>{sub.student?.real_name}</td>
                        <td>{sub.title}</td>
                        <td>{sub.artist}</td>
                        <td><a href={sub.url} target="_blank" rel="noopener noreferrer">打开</a></td>
                        <td>
                          {writable ? (
                            <button className="btn btn-danger btn-sm" type="button" disabled={loading}
                              onClick={() => setAdminRejectTarget({
                                source: "pool", id: sub.id, title: sub.title, artist: sub.artist,
                              })}>
                              审核不通过
                            </button>
                          ) : <span className="muted">—</span>}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {tab === "queue" && (
            <div className="card card-pad">
              <div className="song-form-foot">
                <h3>
                  待播队列
                  {queueState ? ` · ${queueState.queued_count} / ${queueState.target_size} 首` : ""}
                </h3>
                <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                  <button className="btn btn-secondary btn-sm" type="button" disabled={loading || !writable}
                    onClick={() => void refillQueue()}>
                    补满到水位
                  </button>
                  <button className="btn btn-secondary btn-sm" type="button" disabled={loading || !writable}
                    onClick={() => void enqueueOne()}>
                    手动再抽一首
                  </button>
                  <button className="btn btn-secondary btn-sm" type="button" onClick={() => void exportQueue()}>
                    导出待播歌单 Excel
                  </button>
                </div>
              </div>
              {queueState?.export_changed && (
                <p className="song-alert song-alert-warn">
                  导出后队列里还没播的部分已变化（补位 / 撤回 / 失效），请重新导出并补齐离线文件。
                </p>
              )}
              {queueState && (
                <p className="muted">
                  上次入列年级：{queueState.last_queued_grade || "—"} · 待播池候选 {queueState.pool_count} 首
                  {queueState.last_export_at
                    ? ` · 上次导出 ${queueState.last_export_at.slice(0, 16).replace("T", " ")}`
                    : " · 尚未导出"}
                </p>
              )}
              {!queueState || queueState.queue.length === 0 ? (
                <p className="muted">待播队列为空。点「补满到水位」从待播池抽歌。</p>
              ) : (
                <div className="song-draw-list">
                  {queueState.queue.map((row) => (
                    <div className="song-draw" key={row.id}>
                      <div className="song-draw-when">
                        <span>#{row.position}</span>
                        <span>{row.grade}</span>
                        <span className="muted">{row.class_name || "—"}</span>
                      </div>
                      <div className="song-draw-song">
                        {row.song ? (
                          <>
                            <b>{row.song.title}</b>
                            <span className="muted"> — {row.song.artist}</span>
                            {row.song.student_name ? (
                              <span className="muted"> · {row.song.student_name}</span>
                            ) : null}
                          </>
                        ) : (
                          <span className="muted">无歌曲</span>
                        )}
                        <span className="muted"> · {row.status_label}</span>
                      </div>
                      {canManage && writable && (
                        <>
                          <button className="btn btn-danger btn-sm" type="button" disabled={loading}
                            onClick={() => setAdminRejectTarget({
                              source: "queue",
                              id: row.id,
                              title: row.song?.title || "未知歌曲",
                              artist: row.song?.artist || "未知演唱者",
                            })}>
                            审核不通过
                          </button>
                          <button className="btn btn-ghost btn-sm" type="button" disabled={loading}
                            onClick={() => void redrawQueueItem(row.id)}>重抽</button>
                        </>
                      )}
                      {canManage && writable && row.can_undo_redraw && (
                        <button className="btn btn-ghost btn-sm" type="button" disabled={loading}
                          onClick={() => void undoQueueRedraw(row.id)}>撤销重抽</button>
                      )}
                    </div>
                  ))}
                </div>
              )}
              {queueState && queueState.recent.length > 0 && (
                <>
                  <h4>最近处理</h4>
                  <div className="song-draw-list">
                    {queueState.recent.map((row) => (
                      <div className="song-draw" key={`recent-${row.id}`}>
                        <div className="song-draw-when">
                          <span>#{row.position}</span>
                          <span>{row.grade}</span>
                          <span className="muted">{row.class_name || "—"}</span>
                        </div>
                        <div className="song-draw-song">
                          {row.song ? (
                            <>
                              <b>{row.song.title}</b>
                              <span className="muted"> — {row.song.artist}</span>
                            </>
                          ) : (
                            <span className="muted">—</span>
                          )}
                          <span className="muted">
                            {" · "}{row.status_label}
                            {row.note ? ` · ${row.note}` : ""}
                          </span>
                        </div>
                      </div>
                    ))}
                  </div>
                </>
              )}
            </div>
          )}

          {tab === "report" && canManage && (
            <div className="card card-pad">
              <div className="song-form-foot">
                <h3>周报{report ? ` · ${report.week.label}` : ""}</h3>
                <div className="song-report-tools">
                  {reportWeeks.length > 0 && (
                    <select
                      className="select"
                      value={report ? `${report.week.iso_year}-${report.week.iso_week}` : ""}
                      onChange={(e) => {
                        const [year, week] = e.target.value.split("-").map(Number);
                        if (year && week) void loadReport(year, week);
                      }}
                    >
                      {!report && <option value="">选择周次</option>}
                      {reportWeeks.map((item) => (
                        <option key={item.label} value={`${item.iso_year}-${item.iso_week}`}>
                          {item.label}{item.reported ? "" : "（未发）"}
                        </option>
                      ))}
                    </select>
                  )}
                  {report && (
                    <button className="btn btn-secondary btn-sm" type="button"
                      onClick={() => downloadReportCsv(report)}>导出 CSV</button>
                  )}
                </div>
              </div>
              {!report && (
                <p className="muted">
                  还没有已结束的周。周结束后会自动生成周报，并发站内通知给管理员。
                </p>
              )}
              {report && (
                <>
                  <p className="muted">
                    {report.week.start_date} — {report.week.end_date}
                    {" · "}已播放 {report.counts.played}
                    {report.counts.invalid > 0 && ` · 失效 ${report.counts.invalid}`}
                    {report.counts.withdrawn > 0 && ` · 撤回 ${report.counts.withdrawn}`}
                    {report.counts.replaced > 0 && ` · 替换 ${report.counts.replaced}`}
                    {report.counts.rejected > 0 && ` · 审核不通过 ${report.counts.rejected}`}
                    {report.reported_at ? " · 通知已发送" : " · 通知待发送"}
                  </p>
                  {report.corrections?.map((entry) => (
                    <p className="muted" key={entry.item_id + "-" + entry.at}>
                      播放更正 · 已撤销《{entry.title}》的播放记录
                    </p>
                  ))}
                  {report.rows.length === 0 ? (
                    <p className="muted">这一周没有播放记录。</p>
                  ) : (
                    <div className="song-table-wrap">
                      <table className="table">
                        <thead>
                          <tr>
                            <th>年级</th><th>班级</th><th>学生</th><th>歌名</th>
                            <th>演唱者</th><th>平台</th><th>播放时间</th><th>链接</th>
                          </tr>
                        </thead>
                        <tbody>
                          {report.rows.map((row) => (
                            <tr key={row.item_id}>
                              <td>{row.grade}</td>
                              <td>{row.class_name || "—"}</td>
                              <td>{row.student_name || "—"}</td>
                              <td>{row.title || "—"}</td>
                              <td>{row.artist || "—"}</td>
                              <td>{row.platform_label || "—"}</td>
                              <td>
                                {row.played_at
                                  ? new Date(row.played_at).toLocaleString("zh-CN")
                                  : "—"}
                              </td>
                              <td>
                                {row.url
                                  ? <a href={row.url} target="_blank" rel="noopener noreferrer">打开</a>
                                  : "—"}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </>
              )}
            </div>
          )}

          {tab === "submissions" && canManage && (
            <SubmissionsTab
              seasonId={seasonId}
              grades={config?.grades || []}
              onError={showError}
              onNotice={showNotice}
            />
          )}

          {tab === "students" && canManage && (
            <StudentsTab
              seasonId={seasonId}
              grades={config?.grades || []}
              onError={showError}
              onNotice={showNotice}
            />
          )}

          {tab === "audit" && canManage && (
            <AuditTab seasonId={seasonId} onError={showError} />
          )}

          {tab === "stats" && stats && (
            <div className="song-stats">
              <div className="card card-pad"><b className="tnum">{stats.submissions ?? 0}</b><span>投稿</span></div>
              <div className="card card-pad"><b className="tnum">{stats.students ?? 0}</b><span>登记学生</span></div>
              <div className="card card-pad"><b className="tnum">{stats.played ?? 0}</b><span>已播放</span></div>
              <div className="card card-pad"><b className="tnum">{stats.covered_classes ?? 0} / {stats.classes ?? 0}</b><span>班级覆盖</span></div>
            </div>
          )}
        </div>
      </div>
  );

  const modals = (
    <>
      {adminRejectTarget && (
        <SongAdminRejectDialog
          key={`${adminRejectTarget.source}-${adminRejectTarget.id}`}
          target={adminRejectTarget}
          busy={loading}
          onCancel={() => { if (!loading) setAdminRejectTarget(null); }}
          onConfirm={confirmAdminReject}
        />
      )}

      {activateOpen && canManage && (
        <ConfirmModal
          title="启用新学期"
          confirmLabel="确认启用"
          busy={activating || activatePreviewLoading}
          onCancel={() => {
            if (activating) return;
            setActivateOpen(false);
          }}
          onConfirm={() => void confirmActivate()}
        >
          <div className="song-inherit-dialog">
            {seasons.some((item) => item.is_active && item.id !== seasonId) && (
              <p>
                启用后《{seasons.find((item) => item.is_active && item.id !== seasonId)?.name}》
                会自动归档。
              </p>
            )}
            {activatePreviewLoading && <p>正在检查上学期未播放歌曲…</p>}
            {activatePreview && (
              <>
                {activatePreview.previous_season ? (
                  <>
                    <p>
                      上学期《{activatePreview.previous_season.name}》有
                      <b> {activatePreview.eligible_count} </b>
                      首已审核通过但未播放的歌曲可继承。
                    </p>
                    {activatePreview.eligible_count > 0 ? (
                      <>
                        <label className="song-inherit-option">
                          <input
                            type="checkbox"
                            checked={inheritUnplayed}
                            onChange={(e) => setInheritUnplayed(e.target.checked)}
                          />
                          <span>
                            继承上学期未播放歌曲（{activatePreview.eligible_count} 首）
                          </span>
                        </label>
                        {inheritUnplayed && (
                          <label className="song-inherit-option">
                            <input
                              type="checkbox"
                              checked={usePreviousGradeClass}
                              onChange={(e) => setUsePreviousGradeClass(e.target.checked)}
                            />
                            <span>沿用上学期年级 / 班级，生成新学期学生档案</span>
                          </label>
                        )}
                        {inheritUnplayed && !usePreviousGradeClass && (
                          <p className="song-hint-error">
                            未勾选沿用上学期年级 / 班级，本次不会继承歌曲。
                          </p>
                        )}
                        {inheritUnplayed && usePreviousGradeClass && (
                          <p>
                            继承的歌曲会重置为「待播放」，计入学生新学期提交次数；
                            播放后计入成功次数、不能再投稿。
                          </p>
                        )}
                      </>
                    ) : (
                      <p>上学期没有可继承的已通过未播放歌曲。</p>
                    )}
                    {activatePreview.skipped_count > 0 && (
                      <div className="song-inherit-skip">
                        <p>另有 {activatePreview.skipped_count} 首将跳过：</p>
                        <ul>
                          {activatePreview.skipped_groups.map((group) => (
                            <li key={group.reason}>
                              <b>{group.reason}</b>（{group.count} 首）
                              {group.titles.length > 0 && (
                                <span>
                                  ：{group.titles.slice(0, 5).join("、")}
                                  {group.titles.length > 5 ? " 等" : ""}
                                </span>
                              )}
                            </li>
                          ))}
                        </ul>
                        {activatePreview.skipped_groups.some(
                          (group) => group.reason.includes("年级") || group.reason.includes("班级"),
                        ) && (
                          <p className="song-inherit-tip">
                            如需继承对应歌曲，请先在新学期配置中启用相应年级 / 班级。
                          </p>
                        )}
                      </div>
                    )}
                  </>
                ) : (
                  <p>没有上学期记录，本次启用不涉及继承。</p>
                )}
              </>
            )}
            {activateError && <p className="song-hint-error">{activateError}</p>}
          </div>
        </ConfirmModal>
      )}

      {suspendOpen && canManage && (
        <ConfirmModal
          title="中止点歌服务"
          confirmLabel="确认中止"
          danger
          busy={loading}
          onCancel={() => {
            if (loading) return;
            setSuspendOpen(false);
            setSuspendError("");
          }}
          onConfirm={() => void submitSuspend()}
        >
          <p>
            中止后，学生页只显示「点歌系统暂时中止服务，请等待系统恢复。」以及下方原因；
            学生无法投稿、登记或撤回，管理员可随时恢复服务。
          </p>
          <label className="field">
            <span>中止原因（必填，最多 200 字）</span>
            <textarea
              className="input song-suspend-input"
              value={suspendReason}
              maxLength={200}
              rows={3}
              autoFocus
              placeholder="例如：操场施工，本周跑操暂停"
              onChange={(e) => {
                setSuspendReason(e.target.value);
                if (suspendError) setSuspendError("");
              }}
            />
          </label>
          <div className="song-suspend-count">{suspendReason.length} / 200</div>
          {suspendError && <p className="song-hint-error">{suspendError}</p>}
        </ConfirmModal>
      )}
    </>
  );

  if (isMobileDevice()) {
    return (
      <MobilePage title="点歌管理" back="/m/me">
        <div className="m-song-manage">
          {pageBody}
          {modals}
        </div>
      </MobilePage>
    );
  }

  return (
    <AppShell>
      {pageBody}
      {modals}
    </AppShell>
  );
}