import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import { identityReviewsApi } from "../api/identityReviews";
import { passwordResetApi } from "../api/passwordReset";
import { reviewsApi } from "../api/reviews";
import { feedbackApi } from "../api/feedback";
import MobilePage from "../components/MobilePage";
import ReviewPreview from "./review/ReviewPreview";
import PostcardReviewPane from "./review/PostcardReviewPane";
import { postcardAdminApi, type ReviewRow } from "../api/postcardAdmin";
import PasswordResetPane from "./review/PasswordResetPane";
import {
  CONTENT_KINDS,
  deskTabs,
  firstContent,
  firstFeedback,
  firstIdentity,
  firstPasswordReset,
  firstPostcard,
  type DeskKind,
} from "../utils/reviewDesk";
import type {
  PasswordResetRequestItem,
  PasswordResetStatus,
} from "../types/passwordReset";
import {
  IDENTITY_STATUS_BADGE,
  IDENTITY_STATUS_LABELS,
  identityWithDepartment,
  type IdentityReviewItem,
  type IdentityReviewStatus,
} from "../types/identityReviews";
import type { ReviewItem, ReviewStatus } from "../types/reviews";
import {
  FEEDBACK_CATEGORY_LABELS,
  FEEDBACK_STATUS_BADGE,
  FEEDBACK_STATUS_LABELS,
  type FeedbackDetail,
  type FeedbackStatus,
} from "../types/feedback";
import "../styles/list.css";
import "../styles/detail.css";
import "../styles/form.css";
import "../styles/mobile-work.css";
import { errMessage } from "../utils/errors";

/**
 * 手机版审核台（/#/m/review）。
 *
 * 与桌面 /#/reviews 共享同一套取数规则（utils/reviewDesk.ts）与内容预览组件
 * （ReviewPreview），保证两边看到的队列与判定完全一致；差异只在布局：
 * 竖屏单列、筛选 chip 横向滑动、操作按钮通栏，处理后自动进入下一条。
 */

const ADVANCE_MS = 900;

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

export default function MobileReviewPage() {
  const gen = useRef(0);
  // 本轮已浏览 / 已处理的条目： 「下一条」与处理动作后前进都跳过它们
  const visitedRef = useRef<Set<number>>(new Set());

  const [canContent, setCanContent] = useState(false);
  const [canIdentity, setCanIdentity] = useState(false);
  const [canFeedback, setCanFeedback] = useState(false);
  const [canPasswordReset, setCanPasswordReset] = useState(false);
  const [canPostcard, setCanPostcard] = useState(false);
  const [denied, setDenied] = useState(false);
  const [booting, setBooting] = useState(true);

  const [kind, setKind] = useState<DeskKind | null>(null);
  const [identityStatus, setIdentityStatus] = useState<IdentityReviewStatus>("pending");
  const [contentStatus, setContentStatus] = useState<ReviewStatus | "">("pending");
  const [feedbackStatus, setFeedbackStatus] = useState<FeedbackStatus | "">("pending");
  const [passwordResetStatus, setPasswordResetStatus] = useState<PasswordResetStatus>("pending");
  const [postcardStatus, setPostcardStatus] = useState<string>("manual_pending");

  const [identityItem, setIdentityItem] = useState<IdentityReviewItem | null>(null);
  const [contentRow, setContentRow] = useState<ReviewItem | null>(null);
  const [feedbackItem, setFeedbackItem] = useState<FeedbackDetail | null>(null);
  const [passwordResetItem, setPasswordResetItem] = useState<PasswordResetRequestItem | null>(null);
  const [postcardItem, setPostcardItem] = useState<ReviewRow | null>(null);

  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [lightboxUrl, setLightboxUrl] = useState("");
  const [flash, setFlash] = useState("");
  const [closeNote, setCloseNote] = useState("");

  const loadPane = useCallback(
    async (
      nextKind: DeskKind,
      idStatus: IdentityReviewStatus,
      cStatus: ReviewStatus | "",
      fStatus: FeedbackStatus | "",
      prStatus: PasswordResetStatus,
      pcStatus: string,
      excludeId?: number,
      token?: number,
    ): Promise<"ok" | "empty" | "error"> => {
      setLoading(true);
      setError("");
      setLightboxUrl("");
      const skip = visitedRef.current;
      try {
        if (nextKind === "identity") {
          const item = await firstIdentity(idStatus, excludeId, skip);
          if (token != null && token !== gen.current) return "ok";
          setIdentityItem(item);
          setContentRow(null);
          setFeedbackItem(null);
          setPasswordResetItem(null);
          setPostcardItem(null);
          return item ? "ok" : "empty";
        }
        if (nextKind === "postcard") {
          const item = await firstPostcard(pcStatus, excludeId, skip);
          if (token != null && token !== gen.current) return "ok";
          setIdentityItem(null);
          setContentRow(null);
          setFeedbackItem(null);
          setPasswordResetItem(null);
          setPostcardItem(item);
          return item ? "ok" : "empty";
        }
        if (nextKind === "passwordReset") {
          const item = await firstPasswordReset(prStatus, excludeId, skip);
          if (token != null && token !== gen.current) return "ok";
          setIdentityItem(null);
          setContentRow(null);
          setFeedbackItem(null);
          setPasswordResetItem(item);
          setPostcardItem(null);
          return item ? "ok" : "empty";
        }
        if (nextKind === "feedback") {
          const row = await firstFeedback(fStatus, excludeId, skip);
          const detail = row ? await feedbackApi.get(row.id) : null;
          if (token != null && token !== gen.current) return "ok";
          setIdentityItem(null);
          setContentRow(null);
          setFeedbackItem(detail);
          setPasswordResetItem(null);
          setPostcardItem(null);
          return row ? "ok" : "empty";
        }
        const row = await firstContent(nextKind, cStatus, excludeId, skip);
        if (token != null && token !== gen.current) return "ok";
        setIdentityItem(null);
        setContentRow(row);
        setFeedbackItem(null);
        setPasswordResetItem(null);
        setPostcardItem(null);
        return row ? "ok" : "empty";
      } catch (e) {
        if (token != null && token !== gen.current) return "ok";
        setError(errMessage(e, "加载失败"));
        setIdentityItem(null);
        setContentRow(null);
        setFeedbackItem(null);
        setPasswordResetItem(null);
        setPostcardItem(null);
        return "error";
      } finally {
        if (token == null || token === gen.current) setLoading(false);
      }
    },
    [],
  );

  useEffect(() => {
    let cancelled = false;
    api
      .me()
      .then(async (d: any) => {
        const content = !!d.user?.permissions?.can_review_content;
        const identity = !!d.user?.permissions?.can_review_identity;
        const feedback = !!d.user?.permissions?.can_view_feedback;
        const passwordReset = !!d.user?.permissions?.can_review_password_reset;
        const postcard = !!d.user?.permissions?.can_review_postcard;
        if (cancelled) return;
        setCanContent(content);
        setCanIdentity(identity);
        setCanFeedback(feedback);
        setCanPasswordReset(passwordReset);
        setCanPostcard(postcard);
        if (!content && !identity && !feedback && !passwordReset && !postcard) {
          setDenied(true);
          setBooting(false);
          return;
        }
        const order: DeskKind[] = [];
        if (identity) order.push("identity");
        if (passwordReset) order.push("passwordReset");
        if (postcard) order.push("postcard");
        if (content) order.push(...CONTENT_KINDS);
        if (feedback) order.push("feedback");
        // 打开页面时落到「第一个有活」的桌，而不是固定身份桌
        const probes = await Promise.all(
          order.map(async (k) => {
            try {
              if (k === "identity") return { k, hit: await firstIdentity("pending") };
              if (k === "passwordReset") return { k, hit: await firstPasswordReset("pending") };
              if (k === "postcard") return { k, hit: await firstPostcard("manual_pending") };
              if (k === "feedback") return { k, hit: await firstFeedback("pending") };
              return { k, hit: await firstContent(k, "pending") };
            } catch {
              return { k, hit: null };
            }
          }),
        );
        if (cancelled) return;
        setKind(probes.find((p) => p.hit)?.k ?? order[0]);
        setBooting(false);
      })
      .catch(() => {
        if (!cancelled) {
          setDenied(true);
          setBooting(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (booting || !kind) return;
    const token = ++gen.current;
    visitedRef.current = new Set();
    setFlash("");
    loadPane(
      kind, identityStatus, contentStatus, feedbackStatus,
      passwordResetStatus, postcardStatus, undefined, token,
    );
  }, [
    booting, kind, identityStatus, contentStatus, feedbackStatus,
    passwordResetStatus, postcardStatus, loadPane,
  ]);

  useEffect(() => {
    if (!lightboxUrl) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setLightboxUrl("");
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [lightboxUrl]);

  const pickKind = (next: DeskKind) => {
    setKind(next);
    setIdentityStatus("pending");
    setContentStatus("pending");
    setFeedbackStatus("pending");
    setPasswordResetStatus("pending");
    setPostcardStatus("manual_pending");
    setFlash("");
    setCloseNote("");
  };

  const afterAction = async (excludeId: number, notice: string) => {
    setFlash(notice);
    visitedRef.current.add(excludeId);
    const token = ++gen.current;
    await sleep(ADVANCE_MS);
    if (token !== gen.current || !kind) return;
    setFlash("");
    await loadPane(
      kind, identityStatus, contentStatus, feedbackStatus,
      passwordResetStatus, postcardStatus, excludeId, token,
    );
  };

  const skipNext = async () => {
    if (!kind) return;
    const currentId =
      kind === "identity"
        ? identityItem?.id
        : kind === "passwordReset"
          ? passwordResetItem?.id
          : kind === "feedback"
            ? feedbackItem?.id
              : kind === "postcard"
                ? postcardItem?.id
                : contentRow?.id;
    if (currentId == null) return;
    const prev = {
      identity: identityItem,
      passwordReset: passwordResetItem,
      content: contentRow,
      feedback: feedbackItem,
      postcard: postcardItem,
    };
    visitedRef.current.add(currentId);
    const token = ++gen.current;
    setFlash("");
    const result = await loadPane(
      kind,
      identityStatus,
      contentStatus,
      feedbackStatus,
      passwordResetStatus,
      postcardStatus,
      currentId,
      token,
    );
    if (token !== gen.current) return;
    if (result === "empty") {
      // 本轮浏览完时恢复当前显示，避免误显示「本队列已空」
      setIdentityItem(prev.identity);
      setPasswordResetItem(prev.passwordReset);
      setContentRow(prev.content);
      setFeedbackItem(prev.feedback);
      setPostcardItem(prev.postcard);
      setFlash("已是最后一条");
    }
  };

  const runPostcardDecision = async (decision: "pass" | "fail", note: string) => {
    if (!postcardItem) return;
    setBusy(true);
    setError("");
    try {
      const r = await postcardAdminApi.reviewDecision(postcardItem.id, decision, note);
      setFlash(r.review_label);
      await afterAction(postcardItem.id, r.review_label);
    } catch (e) {
      setError(errMessage(e, "操作失败"));
    } finally {
      setBusy(false);
    }
  };

  const runIdentity = async (
    fn: () => Promise<IdentityReviewItem>,
    notice: string,
    confirmMsg?: string,
  ) => {
    if (!identityItem) return;
    if (confirmMsg && !window.confirm(confirmMsg)) return;
    setBusy(true);
    setError("");
    try {
      const updated = await fn();
      setIdentityItem(updated);
      await afterAction(updated.id, notice);
    } catch (e) {
      setError(errMessage(e, "操作失败"));
    } finally {
      setBusy(false);
    }
  };

  const runPasswordReset = async (
    fn: () => Promise<PasswordResetRequestItem>,
    notice: string,
    confirmMsg?: string,
  ) => {
    if (!passwordResetItem) return;
    if (confirmMsg && !window.confirm(confirmMsg)) return;
    setBusy(true);
    setError("");
    try {
      const updated = await fn();
      setPasswordResetItem(updated);
      await afterAction(updated.id, notice);
    } catch (e) {
      setError(errMessage(e, "操作失败"));
    } finally {
      setBusy(false);
    }
  };

  const runFeedbackClose = async () => {
    if (!feedbackItem) return;
    setBusy(true);
    setError("");
    try {
      const updated = await feedbackApi.close(feedbackItem.id, closeNote);
      setFeedbackItem(updated);
      setCloseNote("");
      await afterAction(updated.id, "已了结");
    } catch (e) {
      setError(errMessage(e, "操作失败"));
    } finally {
      setBusy(false);
    }
  };

  const tabs = deskTabs({
    canContent, canIdentity, canFeedback, canPasswordReset, canPostcard,
  });
  const empty =
    kind === "identity"
      ? !identityItem
      : kind === "passwordReset"
        ? !passwordResetItem
        : kind === "feedback"
          ? !feedbackItem
            : kind === "postcard"
              ? !postcardItem
              : !contentRow;
  const identityLabel = identityItem ? identityWithDepartment(identityItem) : "";

  return (
    <MobilePage title="审核台" back="/m/me" className="m-review">
      {denied ? (
        <p className="mw-hint">你没有审核权限。</p>
      ) : booting ? (
        <p className="mw-hint">加载中…</p>
      ) : (
        <>
          <div className="mw-chips" role="tablist" aria-label="审核类型">
            {tabs.map((t) => (
              <button
                key={t.kind}
                type="button"
                className="mw-chip"
                aria-pressed={kind === t.kind}
                onClick={() => pickKind(t.kind)}
              >
                {t.label}
              </button>
            ))}
          </div>

          {kind === "identity" ? (
            <div className="mw-chips" role="tablist" aria-label="身份审核状态">
              {(["pending", "approved", "rejected"] as IdentityReviewStatus[]).map((s) => (
                <button
                  key={s}
                  type="button"
                  className="mw-chip"
                  aria-pressed={identityStatus === s}
                  onClick={() => setIdentityStatus(s)}
                >
                  {IDENTITY_STATUS_LABELS[s]}
                </button>
              ))}
            </div>
          ) : kind === "passwordReset" ? (
            <div className="mw-chips" role="tablist" aria-label="密码重置状态">
              {(
                [
                  ["pending", "待处理"],
                  ["approved", "已批准"],
                  ["rejected", "已驳回"],
                ] as [PasswordResetStatus, string][]
              ).map(([s, label]) => (
                <button
                  key={s}
                  type="button"
                  className="mw-chip"
                  aria-pressed={passwordResetStatus === s}
                  onClick={() => setPasswordResetStatus(s)}
                >
                  {label}
                </button>
              ))}
            </div>
          ) : kind === "postcard" ? (
            <div className="mw-chips" role="tablist" aria-label="明信片复核状态">
              {([
                ["manual_pending", "待人工"],
                ["ai_failed", "AI 不匹配"],
                ["", "全部"],
              ] as [string, string][]).map(([st, label]) => (
                <button
                  key={label}
                  type="button"
                  className="mw-chip"
                  aria-pressed={postcardStatus === st}
                  onClick={() => setPostcardStatus(st)}
                >
                  {label}
                </button>
              ))}
            </div>
          ) : kind === "feedback" ? (
            <div className="mw-chips" role="tablist" aria-label="反馈状态">
              {(
                [
                  ["pending", "待处理"],
                  ["closed", "已了结"],
                  ["", "全部"],
                ] as [FeedbackStatus | "", string][]
              ).map(([s, label]) => (
                <button
                  key={label}
                  type="button"
                  className="mw-chip"
                  aria-pressed={feedbackStatus === s}
                  onClick={() => setFeedbackStatus(s)}
                >
                  {label}
                </button>
              ))}
            </div>
          ) : (
            <div className="mw-chips" role="tablist" aria-label="内容审核状态">
              {(
                [
                  ["pending", "待审"],
                  ["approved", "已通过"],
                  ["rejected", "已驳回"],
                  ["removed", "已下架"],
                  ["", "全部"],
                ] as [ReviewStatus | "", string][]
              ).map(([s, label]) => (
                <button
                  key={label}
                  type="button"
                  className="mw-chip"
                  aria-pressed={contentStatus === s}
                  onClick={() => setContentStatus(s)}
                >
                  {label}
                </button>
              ))}
            </div>
          )}

          {error && <div className="mw-alert">{error}</div>}

          {loading ? (
            <p className="mw-hint">加载中…</p>
          ) : empty ? (
            <p className="mw-hint">本队列已空</p>
          ) : kind === "identity" && identityItem ? (
            <div className="desk-pane">
              <div className="desk-meta">
                <span className={"badge " + IDENTITY_STATUS_BADGE[identityItem.status]}>
                  {IDENTITY_STATUS_LABELS[identityItem.status]}
                </span>
                {flash && <span className="badge badge-brand">{flash}</span>}
              </div>
              <h2 className="desk-title">{identityItem.real_name || identityItem.username}</h2>
              <div className="desk-sub">
                <span>用户名 {identityItem.username}</span>
                <span className="sep">·</span>
                <span>{identityLabel}</span>
                {identityItem.verified_by && (
                  <>
                    <span className="sep">·</span>
                    <span>审核人 @{identityItem.verified_by.username}</span>
                  </>
                )}
              </div>
              {identityItem.proofs.length === 0 ? (
                <p className="mw-hint">没有证明材料。</p>
              ) : (
                <div className="desk-proofs">
                  {identityItem.proofs.map((p) => (
                    <button
                      key={p.id}
                      type="button"
                      className="desk-proof"
                      onClick={() => setLightboxUrl(p.url)}
                      aria-label="查看完整证明图"
                    >
                      <img src={p.url} alt="身份证明" width={1200} height={1600} loading="lazy" />
                      <span className="desk-proof-time">
                        {new Date(p.uploaded_at).toLocaleString("zh-CN", {
                          month: "2-digit",
                          day: "2-digit",
                          hour: "2-digit",
                          minute: "2-digit",
                        })}{" "}
                        上传
                      </span>
                    </button>
                  ))}
                </div>
              )}
              <div className="desk-actions">
                {identityItem.status === "pending" && (
                  <>
                    <button
                      className="btn btn-primary"
                      disabled={busy}
                      onClick={() =>
                        runIdentity(() => identityReviewsApi.approve(identityItem.id), "已通过")
                      }
                    >
                      通过
                    </button>
                    <button
                      className="btn btn-ghost"
                      disabled={busy}
                      onClick={() =>
                        runIdentity(() => identityReviewsApi.reject(identityItem.id), "已驳回")
                      }
                    >
                      驳回
                    </button>
                  </>
                )}
                <button className="btn btn-ghost" disabled={busy || loading} onClick={skipNext}>
                  下一条
                </button>
                <button
                  className="btn btn-danger"
                  disabled={busy}
                  onClick={() =>
                    runIdentity(
                      () => identityReviewsApi.disable(identityItem.id),
                      "账号已停用",
                      "确定停用该账号？对方将立即无法登录。",
                    )
                  }
                >
                  停用账号
                </button>
              </div>
            </div>
          ) : kind === "passwordReset" && passwordResetItem ? (
            <PasswordResetPane
              item={passwordResetItem}
              busy={busy}
              loading={loading}
              flash={flash}
              onApprove={() =>
                runPasswordReset(
                  () => passwordResetApi.approve(passwordResetItem.id),
                  "已批准并重置密码",
                  "确定批准？对方密码将重置为 123456，且首次登录必须修改。",
                )
              }
              onReject={() =>
                runPasswordReset(
                  () => passwordResetApi.reject(passwordResetItem.id),
                  "已驳回",
                )
              }
              onNext={skipNext}
              onLightbox={setLightboxUrl}
            />
          ) : kind === "feedback" && feedbackItem ? (
            <div className="desk-pane">
              <div className="desk-meta">
                <span className={"badge " + FEEDBACK_STATUS_BADGE[feedbackItem.status]}>
                  {FEEDBACK_STATUS_LABELS[feedbackItem.status]}
                </span>
                <span className="type-tag fb">{FEEDBACK_CATEGORY_LABELS[feedbackItem.category]}</span>
                {flash && <span className="badge badge-brand">{flash}</span>}
              </div>
              <h2 className="desk-title">{feedbackItem.title}</h2>
              <div className="desk-sub">
                <span>
                  提交人{" "}
                  {feedbackItem.creator
                    ? feedbackItem.creator.nickname || feedbackItem.creator.username
                    : "匿名"}
                </span>
                <span className="sep">·</span>
                <span>{new Date(feedbackItem.created_at).toLocaleString("zh-CN")}</span>
                {feedbackItem.contact && (
                  <>
                    <span className="sep">·</span>
                    <span>联系 {feedbackItem.contact}</span>
                  </>
                )}
              </div>
              <div className="plain-text" style={{ margin: "12px 0" }}>
                {feedbackItem.description || "（无正文）"}
              </div>
              {feedbackItem.attachments.length > 0 && (
                <div>
                  {feedbackItem.attachments.map((att) => (
                    <div key={att.id} className="mw-att">
                      <a
                        href={att.file_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="mw-att-name"
                      >
                        {att.file_name}
                      </a>
                    </div>
                  ))}
                </div>
              )}
              {feedbackItem.status === "pending" && (
                <div className="mw-section">
                  <label className="mw-label">了结说明</label>
                  <textarea
                    className="mw-textarea"
                    rows={3}
                    value={closeNote}
                    onChange={(e) => setCloseNote(e.target.value)}
                    placeholder="可选，署名提交者会收到通知"
                  />
                  <div className="mw-actions">
                    <button className="mw-btn mw-btn-primary" disabled={busy} onClick={runFeedbackClose}>
                      了结
                    </button>
                  </div>
                </div>
              )}
              {feedbackItem.status === "closed" && feedbackItem.close_note && (
                <p className="mw-hint">了结说明：{feedbackItem.close_note}</p>
              )}
              <div className="desk-actions">
                <button className="btn btn-ghost" disabled={busy || loading} onClick={skipNext}>
                  下一条
                </button>
              </div>
            </div>
          ) : kind === "postcard" && postcardItem ? (
            <PostcardReviewPane
              item={postcardItem}
              busy={busy}
              flash={flash}
              onDecision={(decision, note) => void runPostcardDecision(decision, note)}
              onNext={skipNext}
              onLightbox={setLightboxUrl}
            />
          ) : contentRow ? (
            <ReviewPreview
              key={`${contentRow.target_type}-${contentRow.target_id}`}
              review={contentRow}
              flash={flash}
              onModerated={async (updated, notice) => {
                setContentRow(updated);
                await afterAction(updated.id, notice);
              }}
              onSkip={skipNext}
            />
          ) : null}
        </>
      )}

      {lightboxUrl && (
        <div
          className="desk-lightbox"
          role="dialog"
          aria-label="身份证明大图"
          onClick={() => setLightboxUrl("")}
        >
          <img src={lightboxUrl} alt="身份证明" onClick={(e) => e.stopPropagation()} />
        </div>
      )}
    </MobilePage>
  );
}
