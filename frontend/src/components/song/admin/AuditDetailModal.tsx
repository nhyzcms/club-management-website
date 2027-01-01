import { useEffect, useRef, useState, type FormEvent } from "react";
import { songApi, type SongAuditLog } from "../../../api/song";
import { errMessage, fmtDateTime } from "./pure";

export default function AuditDetailModal({
  row,
  seasonId,
  onClose,
  onChanged,
}: {
  row: SongAuditLog;
  seasonId: number | null;
  onClose: () => void;
  onChanged: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  const [note, setNote] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const closeButton = useRef<HTMLButtonElement>(null);
  const current = row.review_change;
  const action = current?.action;
  const label = action === "approve" ? "改为通过" : "改为不通过";

  useEffect(() => {
    closeButton.current?.focus();
  }, []);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busy, onClose]);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!current || !action || seasonId == null || busy) return;
    if (action === "reject" && !note.trim()) {
      setError("请填写不通过理由。");
      return;
    }
    setBusy(true);
    setError("");
    try {
      await songApi.changeReview(seasonId, current.id, current.version, action, note.trim());
      onChanged();
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setBusy(false);
    }
  }

  const targetLabels: Record<string, string> = {
    submission: "投稿", queue: "待播条目", draw: "排期", day: "播放日", student: "学生", season: "学期",
  };
  const target = targetLabels[row.target_type] ?? row.target_type;

  const student = [row.song?.student_name, row.song?.grade, row.song?.class_name]
    .filter(Boolean).join(" · ");

  return (
    <div className="song-audit-mask" onClick={() => { if (!busy) onClose(); }}>
      <div
        className="song-audit-modal"
        role="dialog"
        aria-modal="true"
        aria-label="审计详情"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="song-audit-modal-head">
          <h3>审计详情</h3>
          <button
            className="song-audit-close"
            type="button"
            ref={closeButton}
            aria-label="关闭详情弹窗"
            disabled={busy}
            onClick={onClose}
          >
            ✕
          </button>
        </div>

        <dl className="song-audit-meta">
          <div><dt>时间</dt><dd>{fmtDateTime(row.created_at)}</dd></div>
          <div><dt>操作人</dt><dd>{row.actor}</dd></div>
          <div><dt>动作</dt><dd>{row.action_label}</dd></div>
          <div><dt>对象</dt><dd>{target || "—"}{row.target_id ? ` #${row.target_id}` : ""}</dd></div>
          {row.song && <>
            <div><dt>歌曲名</dt><dd>{row.song.song_name || "—"}</dd></div>
            <div><dt>投稿人</dt><dd>{student || "—"}</dd></div>
          </>}
          {row.decision && <div><dt>当时的审核结果</dt><dd>{row.decision}</dd></div>}
          {Object.entries(row.summary).map(([name, value]) => (
            <div key={name}><dt>{name}</dt><dd>{value}</dd></div>
          ))}
        </dl>

        {current && <p>当前投稿状态为「{current.status_label}」。</p>}
        {action && seasonId != null && (
          <div className="song-audit-modal-foot">
            {confirming ? (
              <form className="song-profile-form" onSubmit={submit}>
                {action === "reject" && (
                  <label className="field">
                    <span>不通过理由</span>
                    <textarea className="input" value={note} maxLength={500} required
                      disabled={busy} onChange={(event) => setNote(event.target.value)} />
                  </label>
                )}
                {error && <p role="alert">{error}</p>}
                <button className="btn btn-primary btn-sm" type="submit" disabled={busy}>
                  {busy ? "提交中…" : `确认${label}`}
                </button>
                <button className="btn btn-ghost btn-sm" type="button" disabled={busy}
                  onClick={() => { setConfirming(false); setError(""); }}>
                  取消
                </button>
              </form>
            ) : (
              <button className="btn btn-secondary btn-sm" type="button" onClick={() => setConfirming(true)}>
                {label}
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
