import { useEffect, useState } from "react";
import type { SongAuditLog } from "../../../api/song";
import { detailFields, fmtDateTime, prettyJson } from "./pure";

function text(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function stringList(value: unknown): string[] {
  return Array.isArray(value)
    ? value.map((item) => String(item).trim()).filter(Boolean)
    : [];
}

/** 取更长的那份文本：旧审计 detail 的 note 曾截断到 200 字，投稿里的 review_note 是完整的。 */
function longerText(a: string, b: string): string {
  return b.length > a.length ? b : a;
}

/**
 * 点歌审计详情弹窗：基本信息 + 可读字段表 + 完整 JSON 兜底。
 * 点遮罩 / 按 Esc / 点关闭都关闭；全部颜色走设计令牌，深色模式自动适配。
 */
export default function AuditDetailModal({
  row,
  onClose,
}: {
  row: SongAuditLog;
  onClose: () => void;
}) {
  const [copied, setCopied] = useState(false);
  const fields = detailFields(row.detail);
  const rawJson = prettyJson(row.detail);
  const target = `${row.target_type || "—"}${row.target_id ? ` #${row.target_id}` : ""}`;

  // 审核意见：优先用本次审计当时的快照（新记录 detail.comment / detail.note），
  // 旧记录没有完整文本，则用后端补上的投稿当前 AI 意见 / 教师审核理由。
  const detail = row.detail || {};
  const sub = row.submission ?? null;
  const isAiAction = row.action.startsWith("ai_");
  const isReviewAction = row.action === "approve" || row.action === "reject" || row.action === "appeal";
  const detailComment = text(detail.comment);
  const detailReasons = stringList(detail.reasons);
  const aiComment = isAiAction || isReviewAction
    ? detailComment
      || (sub?.ai_comment || "").trim()
      || (row.action === "ai_fallback" ? text(detail.reason) : "")
    : "";
  const aiReasons = isAiAction || isReviewAction
    ? (detailReasons.length ? detailReasons : (sub?.ai_reasons ?? []).filter(Boolean))
    : [];
  const showReasonsList = aiReasons.length > 0 && aiReasons.join("；") !== aiComment;
  const teacherNote = isReviewAction
    ? longerText(text(detail.note), (sub?.review_note || "").trim())
    : "";
  const hasOpinions = Boolean(aiComment || showReasonsList || teacherNote);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  useEffect(() => {
    if (!copied) return;
    const timer = window.setTimeout(() => setCopied(false), 1800);
    return () => window.clearTimeout(timer);
  }, [copied]);

  async function copyJson() {
    try {
      await navigator.clipboard.writeText(rawJson);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  }

  return (
    <div
      className="song-audit-mask"
      role="dialog"
      aria-modal="true"
      aria-label="审计详情"
      onClick={onClose}
    >
      <div className="song-audit-modal" onClick={(event) => event.stopPropagation()}>
        <div className="song-audit-modal-head">
          <div>
            <h3>审计详情</h3>
            <p className="muted">{row.action_label}</p>
          </div>
          <button
            className="song-audit-close"
            type="button"
            aria-label="关闭详情弹窗"
            onClick={onClose}
          >
            ✕
          </button>
        </div>

        <dl className="song-audit-meta">
          <div><dt>时间</dt><dd>{fmtDateTime(row.created_at)}</dd></div>
          <div><dt>操作人</dt><dd>{row.actor}</dd></div>
          <div><dt>动作</dt><dd>{row.action_label}</dd></div>
          <div><dt>对象</dt><dd>{target}</dd></div>
        </dl>

        {hasOpinions && (
          <section className="song-audit-section song-audit-opinions">
            <h4>审核意见</h4>
            {aiComment && (
              <div className="song-audit-opinion">
                <span className="song-audit-opinion-label">
                  {row.action === "ai_fallback" ? "AI 转人工原因" : "AI 审核意见"}
                </span>
                <p className="song-audit-opinion-text">{aiComment}</p>
              </div>
            )}
            {showReasonsList && (
              <div className="song-audit-opinion">
                <span className="song-audit-opinion-label">AI 审核理由</span>
                <ul className="song-audit-opinion-list">
                  {aiReasons.map((reason, index) => (
                    <li key={`${index}-${reason}`}>{reason}</li>
                  ))}
                </ul>
              </div>
            )}
            {teacherNote && (
              <div className="song-audit-opinion">
                <span className="song-audit-opinion-label">
                  {row.action === "reject" ? "教师不通过原因" : "教师审核意见"}
                </span>
                <p className="song-audit-opinion-text">{teacherNote}</p>
              </div>
            )}
          </section>
        )}

        <section className="song-audit-section">
          <h4>详情</h4>
          {fields.length > 0 ? (
            <table className="table song-audit-detail-table">
              <thead>
                <tr><th>字段</th><th>值</th></tr>
              </thead>
              <tbody>
                {fields.map(([key, value], index) => (
                  <tr key={`${key}-${index}`}>
                    <td>{key}</td>
                    <td>{value}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : (
            <p className="muted">该操作没有附加详情。</p>
          )}
        </section>

        <details className="song-audit-json">
          <summary>原始 JSON（完整）</summary>
          <pre>{rawJson}</pre>
        </details>

        <div className="song-audit-modal-foot">
          <button className="btn btn-ghost btn-sm" type="button" onClick={() => void copyJson()}>
            {copied ? "已复制" : "复制 JSON"}
          </button>
          <button className="btn btn-primary btn-sm" type="button" onClick={onClose}>
            关闭
          </button>
        </div>
      </div>
    </div>
  );
}
