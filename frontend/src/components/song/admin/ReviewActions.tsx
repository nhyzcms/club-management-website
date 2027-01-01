import { useState } from "react";
import type { SongSubmission } from "../../../api/song";
import { useSongRereview } from "../../../hooks/useSongRereview";
import ConfirmModal from "../../ConfirmModal";

export default function ReviewActions({ sub, loading, decide, retry, update, reload }: {
  sub: SongSubmission;
  loading: boolean;
  decide: (id: number, action: "approve" | "reject") => void;
  retry: (id: number) => void;
  update: (row: SongSubmission) => void;
  reload: () => void;
}) {
  const [confirm, setConfirm] = useState(false);
  const { busy, message, start } = useSongRereview(sub, update, reload);
  return (
    <>
      <div className="song-review-actions">
        <button className="btn btn-primary" type="button" disabled={loading}
          onClick={() => decide(sub.id, "approve")}>通过</button>
        <button className="btn btn-danger" type="button" disabled={loading}
          onClick={() => decide(sub.id, "reject")}>不通过</button>
        <button className="btn btn-secondary" type="button" disabled={loading || busy}
          onClick={() => setConfirm(true)}>{busy ? "AI 重审中…" : "AI 重审"}</button>
        {sub.ai_retryable && (
          <button className="btn btn-ghost" type="button" disabled={loading || busy}
            title="重新进入自动初审，可能自动驳回投稿"
            onClick={() => retry(sub.id)}>重试 AI 初审</button>
        )}
      </div>
      {message && <p className="song-review-ai" role="status">{message}</p>}
      {confirm && (
        <ConfirmModal title={`确定重新审核《${sub.title}》吗？`} confirmLabel="确认重审"
          onCancel={() => setConfirm(false)}
          onConfirm={() => { setConfirm(false); void start(); }}>
          将使用最新保存的 AI 配置和规则，可能产生调用费用。成功后只更新 AI 意见，仍由人工决定是否通过。
        </ConfirmModal>
      )}
    </>
  );
}
