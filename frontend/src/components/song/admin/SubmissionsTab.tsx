import { useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import {
  songApi,
  songDownload,
  type SongGradeOption,
  type SongSubmission,
  type SongSubmissionPage,
} from "../../../api/song";
import ConfirmModal from "../../ConfirmModal";
import { errMessage, fmtTime } from "./pure";

const STATUS_OPTIONS = [
  ["", "全部状态"],
  ["ai_pending", "AI 初审中"],
  ["manual_pending", "待人工审核"],
  ["approved", "待播放"],
  ["manual_approved", "人工审核通过"],
  ["scheduled", "已排期"],
  ["played", "已播放"],
  ["ai_rejected", "初审未通过"],
  ["rejected", "审核未通过"],
  ["withdrawn", "已撤回"],
  ["invalid", "链接失效"],
] as const;

const PAGE_SIZE = 30;

interface Filters {
  status: string;
  grade: string;
  klass: string;
  q: string;
}

const EMPTY_FILTERS: Filters = { status: "", grade: "", klass: "", q: "" };

export default function SubmissionsTab({
  seasonId,
  grades,
  onError,
  onNotice,
}: {
  seasonId: number | null;
  grades: SongGradeOption[];
  onError: (message: string) => void;
  onNotice: (message: string) => void;
}) {
  const [filters, setFilters] = useState<Filters>(EMPTY_FILTERS);
  const [applied, setApplied] = useState<Filters>(EMPTY_FILTERS);
  const [data, setData] = useState<SongSubmissionPage | null>(null);
  const [loading, setLoading] = useState(false);
  const [editing, setEditing] = useState<SongSubmission | null>(null);
  const [undoingId, setUndoingId] = useState<number | null>(null);
  const [profileForm, setProfileForm] = useState({
    real_name: "", grade_key: "", class_name: "", unlock: false,
  });
  const [savingProfile, setSavingProfile] = useState(false);

  const activeGrades = useMemo(
    () => grades.filter((grade) => grade.active !== false),
    [grades],
  );
  const profileClasses = useMemo(() => {
    const grade = grades.find((item) => item.key === profileForm.grade_key);
    return grade?.classes.filter((item) => item.active !== false).map((item) => item.name) || [];
  }, [grades, profileForm.grade_key]);

  const classes = useMemo(() => {
    const grade = grades.find((item) => item.key === filters.grade);
    return grade?.classes.map((item) => item.name) || [];
  }, [grades, filters.grade]);

  const load = useCallback(
    async (targetPage: number, next: Filters = applied) => {
      setLoading(true);
      onError("");
      try {
        const result = await songApi.submissions({
          season: seasonId,
          status: next.status,
          grade: next.grade,
          klass: next.klass,
          q: next.q,
          page: targetPage,
          page_size: PAGE_SIZE,
        });
        setData(result);
      } catch (err) {
        onError(errMessage(err));
      } finally {
        setLoading(false);
      }
    },
    [applied, onError, seasonId],
  );

  useEffect(() => {
    // 切换学期时回到第一页，并清掉上一学期的年级 / 班级筛选。
    setFilters(EMPTY_FILTERS);
    setApplied(EMPTY_FILTERS);
    void load(1, EMPTY_FILTERS);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [seasonId]);

  function search(event: FormEvent) {
    event.preventDefault();
    const next = { ...filters };
    setApplied(next);
    void load(1, next);
  }

  function reset() {
    setFilters(EMPTY_FILTERS);
    setApplied(EMPTY_FILTERS);
    void load(1, EMPTY_FILTERS);
  }

  function openProfile(sub: SongSubmission) {
    if (!sub.student) return;
    const gradeKey = sub.student.grade_key
      || grades.find((grade) => grade.label === sub.student?.grade)?.key
      || "";
    const grade = grades.find((item) => item.key === gradeKey);
    const firstClass = grade?.classes.find((item) => item.active !== false)?.name || "";
    setProfileForm({
      real_name: sub.student.real_name,
      grade_key: gradeKey,
      class_name: sub.student.class_name || firstClass,
      unlock: false,
    });
    setEditing(sub);
  }

  async function saveProfile() {
    if (!editing?.student) return;
    setSavingProfile(true);
    onError("");
    try {
      await songApi.studentProfile(editing.student.id, {
        real_name: profileForm.real_name.trim(),
        ...(profileForm.grade_key ? {
          grade_key: profileForm.grade_key,
          class_name: profileForm.class_name,
        } : {}),
        unlock: profileForm.unlock,
      });
      setEditing(null);
      onNotice("学生资料已更正。");
      await load(data?.page || 1);
    } catch (err) {
      onError(errMessage(err));
    } finally {
      setSavingProfile(false);
    }
  }

  async function refundQuota() {
    if (!editing?.student) return;
    setSavingProfile(true);
    onError("");
    try {
      await songApi.studentRefund(editing.student.id);
      setEditing(null);
      onNotice("已退还 1 次提交次数。");
      await load(data?.page || 1);
    } catch (err) {
      onError(errMessage(err));
    } finally {
      setSavingProfile(false);
    }
  }

  async function restoreSubmission(sub: SongSubmission) {
    if (!window.confirm("恢复这篇已撤回的投稿？会回到待播池 / 待人工审核，不会回到原排期。")) return;
    onError("");
    try {
      await songApi.restoreSubmission(sub.id);
      onNotice("已恢复投稿。");
      await load(data?.page || 1);
    } catch (err) {
      onError(errMessage(err));
    }
  }

  async function undoReview(sub: SongSubmission) {
    if (!window.confirm("撤销这次审核？投稿会回到待人工审核。")) return;
    setUndoingId(sub.id);
    onError("");
    onNotice("");
    try {
      await songApi.undoReview(sub.id);
      onNotice("已撤销审核，投稿回到待人工审核。");
      await load(data?.page || 1);
    } catch (err) {
      onError(errMessage(err));
    } finally {
      setUndoingId(null);
    }
  }

  async function exportExcel() {
    onError("");
    onNotice("");
    try {
      const url = songApi.exportSubmissionsUrl({
        season: seasonId,
        status: applied.status,
        grade: applied.grade,
        klass: applied.klass,
        q: applied.q,
      });
      await songDownload(url, `跑操点歌-投稿-${new Date().toISOString().slice(0, 10)}.xlsx`);
      onNotice("投稿 Excel 已开始下载。");
    } catch (err) {
      onError(errMessage(err));
    }
  }

  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1;

  return (
    <div className="card card-pad">
      <div className="song-form-foot">
        <h3>全部投稿检索</h3>
        <button className="btn btn-secondary btn-sm" type="button" onClick={exportExcel}>
          导出 Excel
        </button>
      </div>
      <form className="song-filter-bar" onSubmit={search}>
        <label className="field">
          <span>状态</span>
          <select
            className="select"
            value={filters.status}
            onChange={(e) => setFilters({ ...filters, status: e.target.value })}
          >
            {STATUS_OPTIONS.map(([value, label]) => (
              <option key={value} value={value}>{label}</option>
            ))}
          </select>
        </label>
        <label className="field">
          <span>年级</span>
          <select
            className="select"
            value={filters.grade}
            onChange={(e) => setFilters({ ...filters, grade: e.target.value, klass: "" })}
          >
            <option value="">全部年级</option>
            {grades.map((grade) => (
              <option key={grade.key} value={grade.key}>
                {grade.label}{grade.active === false ? "（已停用）" : ""}
              </option>
            ))}
          </select>
        </label>
        <label className="field">
          <span>班级</span>
          <select
            className="select"
            value={filters.klass}
            onChange={(e) => setFilters({ ...filters, klass: e.target.value })}
            disabled={!filters.grade}
          >
            <option value="">全部班级</option>
            {classes.map((name) => (
              <option key={name} value={name}>{name}</option>
            ))}
          </select>
        </label>
        <label className="field song-filter-q">
          <span>关键词</span>
          <input
            className="input"
            placeholder="歌名 / 歌手 / 学生姓名"
            value={filters.q}
            onChange={(e) => setFilters({ ...filters, q: e.target.value })}
          />
        </label>
        <div className="song-filter-actions">
          <button className="btn btn-primary btn-sm" type="submit" disabled={loading}>
            查询
          </button>
          <button className="btn btn-ghost btn-sm" type="button" onClick={reset} disabled={loading}>
            重置
          </button>
        </div>
      </form>

      {loading && <p className="muted">加载中…</p>}
      {!loading && data && (
        <>
          <p className="muted">
            共 {data.total} 条 · 第 {data.page} / {totalPages} 页
          </p>
          <div className="song-table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th>提交时间</th><th>年级 / 班级</th><th>学生</th>
                  <th>歌曲</th><th>平台</th><th>状态</th><th>AI 审核</th><th>链接</th>
                </tr>
              </thead>
              <tbody>
                {data.results.map((sub) => (
                  <tr key={sub.id}>
                    <td className="muted">{fmtTime(sub.created_at)}</td>
                    <td>{sub.student?.grade} {sub.student?.class_name}</td>
                    <td>
                      <span className="song-student-cell">
                        {sub.student?.real_name}
                        {sub.student && (
                          <button className="btn btn-ghost btn-sm" type="button"
                            onClick={() => openProfile(sub)}>编辑</button>
                        )}
                      </span>
                    </td>
                    <td>
                      <b>{sub.title}</b>
                      <span className="muted"> — {sub.artist}</span>
                    </td>
                    <td>{sub.platform_label}</td>
                    <td>
                      {sub.status_label}
                      {sub.can_restore && (
                        <button className="btn btn-ghost btn-sm" type="button"
                          onClick={() => void restoreSubmission(sub)}>恢复投稿</button>
                      )}
                      {sub.can_undo_review && (
                        <button className="btn btn-ghost btn-sm" type="button"
                          disabled={undoingId === sub.id}
                          onClick={() => void undoReview(sub)}>
                          {undoingId === sub.id ? "撤销中…" : "撤销审核"}
                        </button>
                      )}
                    </td>
                    <td className="song-cell-clip" title={sub.ai_comment}>
                      {sub.ai_comment || "—"}
                    </td>
                    <td>
                      <a href={sub.url} target="_blank" rel="noopener noreferrer">打开</a>
                    </td>
                  </tr>
                ))}
                {data.results.length === 0 && (
                  <tr><td colSpan={8} className="muted">没有符合条件的投稿。</td></tr>
                )}
              </tbody>
            </table>
          </div>
          <div className="song-pager">
            <button
              className="btn btn-ghost btn-sm"
              type="button"
              disabled={loading || data.page <= 1}
              onClick={() => void load(data.page - 1)}
            >
              上一页
            </button>
            <span className="muted">{data.page} / {totalPages}</span>
            <button
              className="btn btn-ghost btn-sm"
              type="button"
              disabled={loading || data.page >= totalPages}
              onClick={() => void load(data.page + 1)}
            >
              下一页
            </button>
          </div>
        </>
      )}
      {editing?.student && (
        <ConfirmModal
          title="更正学生点歌资料"
          confirmLabel="保存"
          busy={savingProfile}
          onConfirm={() => void saveProfile()}
          onCancel={() => setEditing(null)}
        >
          <div className="song-profile-form">
            <label className="field">
              <span>姓名</span>
              <input className="input" value={profileForm.real_name}
                onChange={(e) => setProfileForm({ ...profileForm, real_name: e.target.value })} />
            </label>
            <label className="field">
              <span>年级</span>
              <select className="select" value={profileForm.grade_key}
                onChange={(e) => {
                  const grade = activeGrades.find((item) => item.key === e.target.value);
                  setProfileForm({
                    ...profileForm,
                    grade_key: e.target.value,
                    class_name: grade?.classes.find((item) => item.active !== false)?.name || "",
                  });
                }}>
                <option value="">只改姓名（不动年级 / 班级）</option>
                {activeGrades.map((grade) => (
                  <option key={grade.key} value={grade.key}>{grade.label}</option>
                ))}
              </select>
            </label>
            <label className="field">
              <span>班级</span>
              <select className="select" value={profileForm.class_name}
                disabled={!profileForm.grade_key}
                onChange={(e) => setProfileForm({ ...profileForm, class_name: e.target.value })}>
                {profileClasses.map((name) => <option key={name} value={name}>{name}</option>)}
              </select>
            </label>
            <label className="song-check">
              <input type="checkbox" checked={profileForm.unlock}
                onChange={(e) => setProfileForm({ ...profileForm, unlock: e.target.checked })} />
              解锁班级（允许学生重新登记）
            </label>
            <button className="btn btn-secondary btn-sm" type="button" disabled={savingProfile}
              onClick={() => void refundQuota()}>退还 1 次提交次数</button>
            <p className="muted">
              更正会写审计并通知学生；撤回投稿恢复后不回到原排期。
            </p>
          </div>
        </ConfirmModal>
      )}
    </div>
  );
}
