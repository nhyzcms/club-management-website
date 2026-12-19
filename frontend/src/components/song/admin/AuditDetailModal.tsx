import { useEffect, useState } from "react";
import type { SongAuditLog } from "../../../api/song";
import { detailFields, fmtDateTime, prettyJson } from "./pure";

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
