import { useEffect, useRef, useState, type FormEvent } from "react";

export interface SongAdminRejectTarget {
  source: "pool" | "queue";
  id: number;
  title: string;
  artist: string;
}

/**
 * 教师在待播池 / 待播队列中直接审核不通过。
 *
 * 理由会原样通知学生，因此必须在弹窗内填写并二次确认。待播队列条目不可撤销；
 * 待播池投稿也不会因为一次驳回而自动把其它候选排入队列。
 */
export default function SongAdminRejectDialog({
  target,
  busy = false,
  onCancel,
  onConfirm,
}: {
  target: SongAdminRejectTarget;
  busy?: boolean;
  onCancel: () => void;
  onConfirm: (note: string) => Promise<void> | void;
}) {
  const limit = target.source === "queue" ? 300 : 500;
  const [note, setNote] = useState("");
  const [validation, setValidation] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const pending = busy || submitting;

  useEffect(() => {
    inputRef.current?.focus();
  }, []);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !pending) onCancel();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [pending, onCancel]);

  async function submit(event: FormEvent) {
    event.preventDefault();
    const reason = note.trim();
    if (!reason) {
      setValidation("不通过必须填写理由");
      inputRef.current?.focus();
      return;
    }
    setValidation("");
    setSubmitting(true);
    try {
      await onConfirm(reason);
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div
      className="song-reject-mask"
      role="alertdialog"
      aria-modal="true"
      aria-labelledby="song-admin-reject-title"
      onClick={() => { if (!pending) onCancel(); }}
    >
      <form
        className="song-reject-card song-admin-reject-dialog"
        onClick={(event) => event.stopPropagation()}
        onSubmit={(event) => void submit(event)}
      >
        <h3 id="song-admin-reject-title">审核不通过 · {target.title}</h3>
        <p className="muted">演唱者：{target.artist}</p>
        <p className="song-admin-reject-hint">
          {target.source === "queue"
            ? "该歌曲会离开待播队列并通知投稿学生。系统会优先在原位置补入同年级候选；没有候选时按轮转补到队尾。此操作不可撤销。"
            : "该投稿会从待播池移入审核不通过并通知投稿学生。不会自动把其它候选排入待播队列。此操作不可撤销。"}
        </p>
        <label htmlFor="song-admin-reject-note">不通过理由（必填，学生可见）</label>
        <textarea
          id="song-admin-reject-note"
          ref={inputRef}
          className="input song-admin-reject-note"
          value={note}
          maxLength={limit}
          rows={4}
          placeholder="请填写具体、可理解的审核理由"
          disabled={pending}
          aria-invalid={Boolean(validation)}
          onChange={(event) => {
            setNote(event.target.value);
            if (validation) setValidation("");
          }}
        />
        <div className="song-admin-reject-meta">
          {validation
            ? <span className="song-admin-reject-error" role="alert">{validation}</span>
            : <span className="muted">理由会展示在学生端审核结果中</span>}
          <span className="muted">{note.length}/{limit}</span>
        </div>
        <div className="song-reject-actions">
          <button className="btn btn-ghost" type="button" disabled={pending} onClick={onCancel}>
            取消
          </button>
          <button className="btn btn-danger" type="submit" disabled={pending}>
            {pending ? "处理中…" : "确认不通过"}
          </button>
        </div>
      </form>
    </div>
  );
}
