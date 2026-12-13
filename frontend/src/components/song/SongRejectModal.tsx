import { useEffect } from "react";
import type { SongSubmission } from "../../api/song";

/**
 * 审核不通过弹窗：把 AI / 教师给出的理由直接展示给学生。
 *
 * 学生可能在投稿后离开页面；下次进点歌台时由 SongPage 根据「未确认的驳回」
 * 拉起本弹窗。确认后写入 localStorage，避免每次进页都弹。
 */
export default function SongRejectModal({
  items,
  total,
  busy,
  onAck,
  onAppeal,
  onViewMine,
}: {
  items: SongSubmission[];
  total: number;
  busy?: boolean;
  onAck: () => void;
  onAppeal: (id: number) => void;
  onViewMine: () => void;
}) {
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) onAck();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busy, onAck]);

  return (
    <div className="song-reject-mask" role="alertdialog" aria-modal="true" aria-label="点歌审核结果"
      onClick={() => { if (!busy) onAck(); }}>
      <div className="song-reject-card" onClick={(event) => event.stopPropagation()}>
        <h3>点歌审核结果</h3>
        <p className="muted">
          以下投稿未通过审核{total > items.length ? `（还有 ${total - items.length} 条，确认后一并收起）` : ""}。
        </p>
        <div className="song-reject-list">
          {items.map((sub) => (
            <article className="song-reject-item" key={sub.id}>
              <div className="song-reject-title">
                <b>{sub.title}</b>
                <span className="muted"> — {sub.artist}</span>
                <span className={`badge ${sub.status === "ai_rejected" ? "badge-warning" : "badge-danger"}`}>
                  {sub.status_label}
                </span>
              </div>
              <p className="song-reject-reason">
                {sub.status === "ai_rejected" ? "AI 初审：" : "教师审核："}
                {sub.review_note || sub.ai_comment || "未填写理由"}
              </p>
              {sub.can_appeal && (
                <button className="btn btn-secondary btn-sm" type="button" disabled={busy}
                  onClick={() => onAppeal(sub.id)}>
                  申请人工复核
                </button>
              )}
            </article>
          ))}
        </div>
        <div className="song-reject-actions">
          <button className="btn btn-ghost" type="button" disabled={busy} onClick={onViewMine}>
            查看我的投稿
          </button>
          <button className="btn btn-primary" type="button" disabled={busy} onClick={onAck}>
            知道了
          </button>
        </div>
      </div>
    </div>
  );
}
