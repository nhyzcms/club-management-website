import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import AppShell from "../components/AppShell";
import MobilePage from "../components/MobilePage";
import { isMobileDevice } from "../utils/device";
import RichTextEditor from "../components/RichTextEditor";
import DocxPreview from "../components/DocxPreview";
import ArticleToc from "../components/ArticleToc";
import { api } from "../api/client";
import { aboutApi, type AboutBlock, type AboutPageData } from "../api/about";
import { newsApi } from "../api/news";
import { PANORAMA_PAGE_URL } from "../constants";
import "../styles/detail.css";
import "../styles/about.css";
import { errMessage } from "../utils/errors";

function isDocx(name: string, url: string | null) {
  const s = `${name} ${url || ""}`.toLowerCase();
  return s.includes(".docx");
}

const OPEN_DWELL_MS = 280;
const CLOSE_LINGER_MS = 520;

function finePointer() {
  return window.matchMedia("(hover: hover) and (pointer: fine)").matches;
}

export default function AboutPage() {
  const navigate = useNavigate();
  const [page, setPage] = useState<AboutPageData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [canEdit, setCanEdit] = useState(false);
  const [editingKey, setEditingKey] = useState<string | null>(null);
  const [draftTitle, setDraftTitle] = useState("");
  const [draftContent, setDraftContent] = useState("");
  const [draftPanorama, setDraftPanorama] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState("");
  const [pinnedKey, setPinnedKey] = useState<string | null>(null);
  const [hoveredKey, setHoveredKey] = useState<string | null>(null);
  // 悬停用两个互不干扰的计时器：
  //  openTimer 属于「即将展开的块」，closeTimer 属于「已经展开的块」。
  // 早先两者共用一个 ref，指针从一个块掠过另一个块时会顺手清掉上一块的收起倒计时，
  // 导致上一个块永远停在展开状态（失去「鼠标焦点」（指针）也不收起）。
  const hoveredRef = useRef<string | null>(null);
  const openTimer = useRef<{ key: string; id: ReturnType<typeof setTimeout> } | null>(null);
  const closeTimer = useRef<{ key: string; id: ReturnType<typeof setTimeout> } | null>(null);
  const pinnedInit = useRef(false);

  const load = () => aboutApi.get().then(setPage);

  const cancelOpenTimer = () => {
    if (openTimer.current) {
      clearTimeout(openTimer.current.id);
      openTimer.current = null;
    }
  };

  const cancelCloseTimer = (key?: string) => {
    if (closeTimer.current && (key === undefined || closeTimer.current.key === key)) {
      clearTimeout(closeTimer.current.id);
      closeTimer.current = null;
    }
  };

  const applyHover = (key: string | null) => {
    hoveredRef.current = key;
    setHoveredKey(key);
  };

  // 一次性收起所有悬停展开：用于指针移出窗口、窗口失焦、切到别的标签页等
  // 浏览器不会派发 mouseleave 的场景。
  const clearHover = () => {
    cancelOpenTimer();
    cancelCloseTimer();
    if (hoveredRef.current !== null) applyHover(null);
  };

  const onBlockEnter = (key: string) => {
    if (!finePointer()) return;
    // 回到刚刚离开的块：撤销它的收起倒计时，保持展开
    cancelCloseTimer(key);
    if (hoveredRef.current === key) return;
    cancelOpenTimer();
    openTimer.current = {
      key,
      id: setTimeout(() => {
        openTimer.current = null;
        applyHover(key);
      }, OPEN_DWELL_MS),
    };
  };

  const onBlockLeave = (key: string) => {
    if (!finePointer()) return;
    // 只撤销「本块自己」还没生效的展开请求，不能碰别的块已经排上的收起倒计时
    if (openTimer.current?.key === key) cancelOpenTimer();
    if (hoveredRef.current !== key) return;
    cancelCloseTimer();
    closeTimer.current = {
      key,
      id: setTimeout(() => {
        closeTimer.current = null;
        if (hoveredRef.current === key) applyHover(null);
      }, CLOSE_LINGER_MS),
    };
  };

  // 兜底：指针移出窗口 / 窗口失焦 / 标签页隐藏时没有 mouseleave，主动收起。
  useEffect(() => {
    const onPointerGone = (e: MouseEvent) => {
      // relatedTarget 为空 = 指针离开了文档（移出浏览器窗口）
      if (!e.relatedTarget) clearHover();
    };
    const onVisibilityChange = () => {
      if (document.visibilityState === "hidden") clearHover();
    };
    document.addEventListener("mouseout", onPointerGone);
    document.addEventListener("visibilitychange", onVisibilityChange);
    window.addEventListener("blur", clearHover);
    return () => {
      document.removeEventListener("mouseout", onPointerGone);
      document.removeEventListener("visibilitychange", onVisibilityChange);
      window.removeEventListener("blur", clearHover);
      cancelOpenTimer();
      cancelCloseTimer();
    };
    // clearHover 只读写 ref 与 setState，首帧闭包即可长期使用
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 首次加载完成后默认展开第一块（访客第一眼即可看到正文）
  useEffect(() => {
    if (page && !pinnedInit.current) {
      pinnedInit.current = true;
      setPinnedKey((prev) => prev ?? page.blocks[0]?.key ?? null);
    }
  }, [page]);

  useEffect(() => {
    document.title = "关于我们 · 南汇一中传媒社";
    load().catch((e) => setError(errMessage(e, "加载失败"))).finally(() => setLoading(false));
    api.me()
      .then((d: any) => setCanEdit(!!d.user?.permissions?.can_edit_about))
      .catch(() => setCanEdit(false));
    const hash = window.location.hash;
    if (hash.startsWith("#block-")) setPinnedKey(hash.slice("#block-".length));
  }, []);

  const startEdit = (block: AboutBlock) => {
    setDraftTitle(block.title);
    setDraftContent(block.content);
    setDraftPanorama(block.panorama_url || "");
    setSaveError("");
    setEditingKey(block.key);
    setPinnedKey(block.key);
  };

  const showBlock = (key: string) => {
    setPinnedKey(key);
    document.getElementById(`block-${key}`)?.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  const handleSave = async (block: AboutBlock) => {
    setSaving(true);
    setSaveError("");
    try {
      await aboutApi.updateBlock(block.key, {
        title: draftTitle.trim() || block.title,
        content: draftContent,
        panorama_url: block.key === "campus-overview" ? draftPanorama.trim() : block.panorama_url,
      });
      await load();
      setEditingKey(null);
    } catch (e) {
      setSaveError(errMessage(e, "保存失败"));
    } finally {
      setSaving(false);
    }
  };

  const uploadDoc = async (block: AboutBlock, file: File) => {
    const fd = new FormData();
    fd.append("document", file);
    try {
      await aboutApi.updateBlock(block.key, fd);
      await load();
    } catch (e) {
      setSaveError(errMessage(e, "上传失败"));
    }
  };

  const clearDoc = async (block: AboutBlock) => {
    const fd = new FormData();
    fd.append("clear_document", "true");
    await aboutApi.updateBlock(block.key, fd);
    await load();
  };

  if (loading) {
    if (isMobileDevice()) {
      return <MobilePage title="关于我们" back="/m/me"><p className="mw-hint">加载中…</p></MobilePage>;
    }
    return <AppShell><div className="container detail-container"><p className="empty-text">加载中…</p></div></AppShell>;
  }
  if (error && !page) {
    if (isMobileDevice()) {
      return <MobilePage title="关于我们" back="/m/me"><div className="mw-alert">{error}</div></MobilePage>;
    }
    return <AppShell><div className="container detail-container"><div className="alert alert-danger">{error}</div></div></AppShell>;
  }

  const blocks = page?.blocks || [];

  const body = (
    <>
      <div className="page-head about-head">
        <div className="container detail-container">
          <nav className="breadcrumb">
            <a href="#" onClick={(e) => { e.preventDefault(); navigate("/"); }}>主页</a>
            <span className="sep">/</span>
            <span>关于我们</span>
          </nav>
          <h1 className="detail-title">关于我们</h1>
          <p className="section-sub">了解传媒社、南汇一中，以及这个网站本身。</p>
        </div>
      </div>

      <div className="container detail-container about-layout">
        <nav className="about-toc" aria-label="关于区块">
          {blocks.map((b) => (
            <a key={b.key} href={`#block-${b.key}`} onClick={(e) => {
              e.preventDefault();
              showBlock(b.key);
            }}>{b.title}</a>
          ))}
        </nav>

        <div className="about-blocks">
          {blocks.map((block) => {
            const editing = editingKey === block.key;
            const pinned = pinnedKey === block.key;
            const hovering = hoveredKey === block.key;
            return (
              <section
                key={block.key}
                id={`block-${block.key}`}
                className={"card about-block" + (pinned ? " is-open" : "") + (editing ? " is-editing" : "") + (hovering ? " is-hover" : "")}
                onMouseEnter={() => onBlockEnter(block.key)}
                onMouseLeave={() => onBlockLeave(block.key)}
              >
                <div className="about-block-head">
                  <h2 className="about-block-title">
                    <button
                      type="button"
                      className="about-block-toggle"
                      aria-expanded={pinned || editing || hovering}
                      onClick={() => setPinnedKey(pinned ? null : block.key)}
                    >
                      <span className="section-h">{block.title}</span>
                      <svg className="chev" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M6 9l6 6 6-6" /></svg>
                    </button>
                  </h2>
                  {canEdit && !editing && (
                    <button className="btn btn-ghost btn-sm" onClick={() => startEdit(block)}>编辑</button>
                  )}
                </div>

                <div className="about-block-body">
                  <div className="about-block-inner detail-section">
                    {!editing ? (
                      <>
                        {block.content ? (
                          <>
                            <ArticleToc html={block.content} />
                            <RichTextEditor key={`read-${block.key}`} content={block.content} editable={false} />
                          </>
                        ) : (
                          <p className="empty-text">{canEdit ? "尚未填写内容，点击「编辑」开始。" : "内容即将上线。"}</p>
                        )}
                        {block.key === "campus-overview" && (
                          <p style={{ marginTop: "var(--s-4)" }}>
                            <a className="btn btn-primary" href={PANORAMA_PAGE_URL} target="_blank" rel="noopener noreferrer">
                              校园全景图
                            </a>
                          </p>
                        )}
                        {block.document_url && (
                          <div className="about-doc" style={{ marginTop: "var(--s-4)" }}>
                            {isDocx(block.document_name, block.document_url) ? (
                              <DocxPreview url={block.document_url} />
                            ) : (
                              <iframe className="about-pdf" title={block.document_name} src={block.document_url} />
                            )}
                            <p className="detail-sub">
                              <a href={block.document_url} download={block.document_name}>下载原件（{block.document_name}）</a>
                            </p>
                          </div>
                        )}
                      </>
                    ) : (
                      <>
                        <h3 className="section-h">标题</h3>
                        <input className="input" value={draftTitle} onChange={(e) => setDraftTitle(e.target.value)} style={{ width: "100%" }} />
                        <h3 className="section-h" style={{ marginTop: "var(--s-5)" }}>正文</h3>
                        <RichTextEditor
                          key={`edit-${block.key}`}
                          content={draftContent}
                          onChange={setDraftContent}
                          imageUpload={(f: File) => newsApi.uploadImage(f).then((d) => d.url)}
                          iframeEmbed
                          minHeight={320}
                        />
                        {block.key === "campus-overview" && (
                          <>
                            <h3 className="section-h" style={{ marginTop: "var(--s-5)" }}>校园全景图外链</h3>
                            <input className="input" value={draftPanorama} onChange={(e) => setDraftPanorama(e.target.value)} placeholder="https://…" style={{ width: "100%" }} />
                          </>
                        )}
                        <h3 className="section-h" style={{ marginTop: "var(--s-5)" }}>文档保真导入（PDF / .docx）</h3>
                        <input type="file" accept=".pdf,.docx,application/pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                               onChange={(e) => { const f = e.target.files?.[0]; if (f) uploadDoc(block, f); }} />
                        {block.document_url && (
                          <button className="btn btn-ghost btn-sm" type="button" onClick={() => clearDoc(block)}>移除文档</button>
                        )}
                        {saveError && <div className="alert alert-danger" style={{ marginTop: "var(--s-3)" }}>{saveError}</div>}
                        <div className="detail-row" style={{ marginTop: "var(--s-4)" }}>
                          <button className="btn btn-primary" onClick={() => handleSave(block)} disabled={saving}>{saving ? "保存中…" : "保存"}</button>
                          <button className="btn btn-ghost" onClick={() => setEditingKey(null)} disabled={saving}>取消</button>
                        </div>
                      </>
                    )}
                  </div>
                </div>
              </section>
            );
          })}
        </div>
      </div>
    </>
  );

  if (isMobileDevice()) {
    return (
      <MobilePage title="关于我们" back="/m/me">
        <div className="m-about">{body}</div>
      </MobilePage>
    );
  }

  return <AppShell>{body}</AppShell>;
}
