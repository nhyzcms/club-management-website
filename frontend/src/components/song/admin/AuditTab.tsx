import { useCallback, useEffect, useRef, useState } from "react";
import { songApi, type SongAuditLog, type SongAuditPage } from "../../../api/song";
import AuditDetailModal from "./AuditDetailModal";
import { errMessage, fmtTime } from "./pure";

const ACTIONS = [
  ["", "全部动作"],
  ["ai_review", "AI 初审"],
  ["ai_fallback", "AI 转人工"],
  ["ai_retry", "重试 AI 初审"],
  ["ai_rereview", "AI 重审"],
  ["ai_rereview_single", "单曲重审任务"],
  ["ai_rereview_start", "开始 AI 重审"],
  ["ai_rereview_stop", "停止 AI 重审"],
  ["ai_rereview_finish", "AI 重审完成"],
  ["approve", "人工通过"],
  ["reject", "人工驳回"],
  ["review_changed", "更改人工审核结果"],
  ["appeal", "申请复核"],
  ["withdraw", "学生撤回"],
  ["played", "标记已播放"],
  ["invalid", "标记链接失效"],
  ["stop", "当日停跑"],
  ["resume", "恢复今日播放"],
  ["undo_played", "撤销播放"],
  ["undo_invalid", "撤销链接失效"],
  ["undo_redraw", "撤销重抽"],
  ["undo_review", "撤销审核"],
  ["student_profile", "更正学生资料"],
  ["quota_refund", "退还提交次数"],
  ["restore_withdrawn", "恢复撤回投稿"],
  ["config_restore", "恢复配置快照"],
  ["redraw", "重抽"],
  ["season_activate", "启用学期"],
  ["season_archive", "归档学期"],
  ["season_unarchive", "取消归档"],
  ["season_config_update", "保存学期配置"],
  ["ai_config_update", "保存 AI 配置"],
  ["ai_test", "测试 AI 连接"],
  ["ai_search_test", "测试联网搜索"],
  ["export_submissions", "导出投稿"],
  ["export_schedule", "导出排期"],
] as const;

const PAGE_SIZE = 50;

export default function AuditTab({
  seasonId,
  onError,
}: {
  seasonId: number | null;
  onError: (message: string) => void;
}) {
  const [action, setAction] = useState("");
  const [data, setData] = useState<SongAuditPage | null>(null);
  const [loading, setLoading] = useState(false);
  const [selected, setSelected] = useState<SongAuditLog | null>(null);

  const loadVersion = useRef(0);

  const load = useCallback(
    async (page: number) => {
      const version = ++loadVersion.current;
      setLoading(true);
      onError("");
      try {
        const result = await songApi.audit({
          season: seasonId,
          action,
          page,
          page_size: PAGE_SIZE,
        });
        if (version === loadVersion.current) setData(result);
      } catch (err) {
        if (version === loadVersion.current) onError(errMessage(err));
      } finally {
        if (version === loadVersion.current) setLoading(false);
      }
    },
    [action, onError, seasonId],
  );

  useEffect(() => {
    setSelected(null);
    setData(null);
    void load(1);
    return () => { loadVersion.current += 1; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [seasonId, action]);

  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1;

  return (
    <div className="card card-pad">
      <div className="song-form-foot">
        <h3>审计日志</h3>
        <select
          className="select song-audit-filter"
          value={action}
          onChange={(e) => setAction(e.target.value)}
        >
          {ACTIONS.map(([value, label]) => (
            <option key={value} value={value}>{label}</option>
          ))}
        </select>
      </div>
      <p className="muted">
        审核、重抽、广播、配置与导出都会留痕；日志只增不改。选择「查看」可查看操作详情或更改当前审核结果。
      </p>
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
                  <th>时间</th><th>操作人</th><th>动作</th><th>对象</th><th>详情</th><th>操作</th>
                </tr>
              </thead>
              <tbody>
                {data.results.map((row) => (
                  <tr
                    key={row.id}
                    className="song-audit-row"
                    onClick={() => setSelected(row)}
                  >
                    <td className="muted">{fmtTime(row.created_at)}</td>
                    <td>{row.actor}</td>
                    <td>{row.action_label}</td>
                    <td>
                      {row.target_type || "—"}
                      {row.target_id ? ` #${row.target_id}` : ""}
                    </td>
                    <td>
                      {[row.song?.song_name, row.song?.student_name, row.decision,
                        ...Object.values(row.summary)].filter(Boolean).join(" · ") || "—"}
                    </td>
                    <td>
                      <button
                        className="btn btn-ghost btn-sm"
                        type="button"
                        aria-label={`查看「${row.action_label}」审计详情`}
                        onClick={(event) => {
                          event.stopPropagation();
                          setSelected(row);
                        }}
                      >
                        查看
                      </button>
                    </td>
                  </tr>
                ))}
                {data.results.length === 0 && (
                  <tr><td colSpan={6} className="muted">还没有审计记录。</td></tr>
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
      {selected && (
        <AuditDetailModal
          key={selected.id}
          row={selected}
          seasonId={seasonId}
          onClose={() => setSelected(null)}
          onChanged={() => {
            setSelected(null);
            setAction("");
            if (!action) void load(1);
          }}
        />
      )}
    </div>
  );
}
