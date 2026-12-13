import { useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import {
  songApi,
  songDownload,
  type SongGradeOption,
  type SongSubmissionPage,
} from "../../../api/song";
import { errMessage, fmtTime } from "./pure";

const STATUS_OPTIONS = [
  ["", "全部状态"],
  ["ai_pending", "AI 初审中"],
  ["manual_pending", "待人工审核"],
  ["approved", "待播放"],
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
                    <td>{sub.student?.real_name}</td>
                    <td>
                      <b>{sub.title}</b>
                      <span className="muted"> — {sub.artist}</span>
                    </td>
                    <td>{sub.platform_label}</td>
                    <td>{sub.status_label}</td>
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
    </div>
  );
}
