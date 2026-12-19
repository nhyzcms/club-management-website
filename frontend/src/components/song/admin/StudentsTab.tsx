import { useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import {
  songApi,
  type SongGradeOption,
  type SongStudentPage,
  type SongStudentRow,
} from "../../../api/song";
import ConfirmModal from "../../ConfirmModal";
import { errMessage } from "./pure";

const PAGE_SIZE = 30;

interface Filters {
  grade: string;
  klass: string;
  q: string;
}

const EMPTY_FILTERS: Filters = { grade: "", klass: "", q: "" };

export default function StudentsTab({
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
  const [data, setData] = useState<SongStudentPage | null>(null);
  const [loading, setLoading] = useState(false);
  const [editing, setEditing] = useState<SongStudentRow | null>(null);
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
        const result = await songApi.students({
          season: seasonId,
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

  function openProfile(row: SongStudentRow) {
    const gradeKey = row.grade_key
      || grades.find((grade) => grade.label === row.grade)?.key
      || "";
    const grade = grades.find((item) => item.key === gradeKey);
    const firstClass = grade?.classes.find((item) => item.active !== false)?.name || "";
    setProfileForm({
      real_name: row.real_name,
      grade_key: gradeKey,
      class_name: row.class_name || firstClass,
      unlock: false,
    });
    setEditing(row);
  }

  async function saveProfile() {
    if (!editing) return;
    setSavingProfile(true);
    onError("");
    try {
      await songApi.studentProfile(editing.id, {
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
    if (!editing) return;
    setSavingProfile(true);
    onError("");
    try {
      await songApi.studentRefund(editing.id);
      setEditing(null);
      onNotice("已退还 1 次提交次数。");
      await load(data?.page || 1);
    } catch (err) {
      onError(errMessage(err));
    } finally {
      setSavingProfile(false);
    }
  }

  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1;

  return (
    <div className="card card-pad">
      <div className="song-form-foot">
        <h3>学生名单</h3>
        <span className="muted">未投稿的已登记学生也可在此更正姓名 / 年级 / 班级</span>
      </div>
      <form className="song-filter-bar" onSubmit={search}>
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
            placeholder="学生姓名 / 账号"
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
            共 {data.total} 人 · 第 {data.page} / {totalPages} 页
          </p>
          <div className="song-table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th>学生</th><th>年级 / 班级</th><th>班级状态</th>
                  <th>投稿记录</th><th>提交次数</th><th>成功播放</th><th>操作</th>
                </tr>
              </thead>
              <tbody>
                {data.results.map((row) => (
                  <tr key={row.id}>
                    <td>{row.real_name || "—"}</td>
                    <td>{row.grade || "—"} {row.class_name}</td>
                    <td>
                      <span className={`badge ${row.class_locked ? "badge-brand" : "badge-neutral"}`}>
                        {row.class_locked ? "已锁定" : "未锁定"}
                      </span>
                    </td>
                    <td className="tnum">{row.submission_count}</td>
                    <td className="tnum">{row.submit_count}</td>
                    <td className="tnum">{row.success_count}</td>
                    <td>
                      <button className="btn btn-ghost btn-sm" type="button"
                        onClick={() => openProfile(row)}>更正资料</button>
                    </td>
                  </tr>
                ))}
                {data.results.length === 0 && (
                  <tr><td colSpan={7} className="muted">没有符合条件的学生。</td></tr>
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

      {editing && (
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
              更正会写审计并通知学生；未投稿学生也可更正年级 / 班级。
            </p>
          </div>
        </ConfirmModal>
      )}
    </div>
  );
}
