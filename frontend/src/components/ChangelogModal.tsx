import { useEffect, useRef } from "react";
import type { ChangelogEntry } from "../api/version";

/**
 * 「这次更新了什么」弹窗。
 *
 * 两个入口共用一个组件：
 * - 版本号按钮 → 「这次的更新」，只传当前一版；
 * - 页脚「更新日志」→ 「最近的更新」，传最近 5 版。
 *
 * 自包含 inline 样式，与 NoticeModal / SessionSupersedeModal 同风格（不引新 CSS 依赖）。
 * 关闭途径：底栏按钮 / 点遮罩 / Esc。
 */
export default function ChangelogModal({
  entries,
  history = false,
  onClose,
}: {
  entries: ChangelogEntry[];
  /** true = 最近几版；决定标题与是否逐版标注版本号。 */
  history?: boolean;
  onClose: () => void;
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const single = entries.length === 1;
  const subtitle = single ? versionLabel(entries[0]) : `最近 ${entries.length} 次发版`;
  // 一版就能占满整屏（每条都是 commit 原文），所以历史模式顶部给一排版本号：
  // 既说清「下面确实有 N 版」，也省得手动滚半天。
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const articleRefs = useRef<Array<HTMLElement | null>>([]);

  function jumpTo(index: number) {
    const node = articleRefs.current[index];
    const body = bodyRef.current;
    if (!node || !body) return;
    body.scrollTo({ top: node.offsetTop - body.offsetTop, behavior: "smooth" });
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="更新内容"
      onClick={onClose}
      style={{
        position: "fixed",
        inset: 0,
        zIndex: 9999,
        background: "rgba(0,0,0,0.5)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: 16,
      }}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        style={{
          background: "var(--bg)",
          borderRadius: 10,
          width: single ? 520 : 600,
          maxWidth: "100%",
          maxHeight: "80vh",
          display: "flex",
          flexDirection: "column",
          boxShadow: "0 12px 40px rgba(0,0,0,0.25)",
        }}
      >
        <div style={{ padding: "20px 24px 12px" }}>
          <h3 style={{ margin: 0, fontSize: 18 }}>{history ? "最近的更新" : "这次的更新"}</h3>
          {subtitle && (
            <p
              className="tnum"
              style={{ margin: "6px 0 0", color: "var(--muted)", fontSize: 13, fontFamily: "var(--font-mono)" }}
            >
              {subtitle}
            </p>
          )}
        </div>

        {!single && (
          <div style={{ display: "flex", flexWrap: "wrap", gap: 6, padding: "0 24px 10px" }}>
            {entries.map((entry, index) => (
              <button
                key={`${entry.version ?? "current"}-chip`}
                type="button"
                className="tnum"
                onClick={() => jumpTo(index)}
                style={{
                  padding: "3px 10px",
                  borderRadius: 999,
                  border: "1px solid rgba(127,127,127,0.35)",
                  background: "transparent",
                  color: "var(--muted)",
                  fontSize: 12,
                  fontFamily: "var(--font-mono)",
                  cursor: "pointer",
                }}
              >
                {entry.version ? `v${entry.version}` : "未命名"}
              </button>
            ))}
          </div>
        )}

        <div ref={bodyRef} style={{ padding: "0 24px", overflowY: "auto", flex: 1 }}>
          {entries.map((entry, index) => (
            <article
              key={`${entry.version ?? "current"}-${index}`}
              ref={(node) => {
                articleRefs.current[index] = node;
              }}
              style={{
                marginTop: index === 0 ? 4 : 18,
                paddingTop: index === 0 ? 0 : 18,
                borderTop: index === 0 ? undefined : "1px solid rgba(127,127,127,0.25)",
              }}
            >
              {!single && (
                <h4
                  className="tnum"
                  style={{
                    margin: "0 0 10px",
                    fontSize: 15,
                    color: "var(--fg)",
                    fontFamily: "var(--font-mono)",
                  }}
                >
                  {versionLabel(entry) || "未命名版本"}
                </h4>
              )}
              {entry.summary && (
                <p
                  style={{
                    margin: "4px 0 18px",
                    fontSize: 15,
                    lineHeight: 1.7,
                    color: "var(--fg)",
                  }}
                >
                  {entry.summary}
                </p>
              )}
              {entry.sections.map((section) => (
                <section key={section.title} style={{ marginBottom: 16 }}>
                  <h4
                    style={{
                      margin: "0 0 6px",
                      fontSize: 13,
                      letterSpacing: ".02em",
                      color: "var(--brand-600)",
                    }}
                  >
                    {section.title}
                  </h4>
                  <ul style={{ margin: 0, paddingLeft: 18, lineHeight: 1.7, fontSize: 14 }}>
                    {section.items.map((item, i) => (
                      <li key={`${section.title}-${i}`}>{item}</li>
                    ))}
                  </ul>
                </section>
              ))}
            </article>
          ))}
        </div>

        <div style={{ padding: 16, display: "flex", justifyContent: "flex-end" }}>
          <button
            type="button"
            onClick={onClose}
            style={{
              padding: "8px 18px",
              borderRadius: 6,
              border: "none",
              cursor: "pointer",
              background: "var(--brand-600)",
              color: "#fff",
              fontSize: 14,
            }}
          >
            知道了
          </button>
        </div>
      </div>
    </div>
  );
}

/** 版本号 + 日期；两者都没有时返回空串，由调用方决定怎么兜底。 */
function versionLabel(entry: ChangelogEntry): string {
  return [entry.version ? `v${entry.version}` : "", entry.released ?? ""]
    .filter(Boolean)
    .join(" · ");
}
