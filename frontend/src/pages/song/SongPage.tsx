import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import AppShell from "../../components/AppShell";
import MobilePage from "../../components/MobilePage";
import { useLoginModal } from "../../components/LoginModalProvider";
import {
  songApi,
  type SongAnnouncement,
  type SongQueueItem,
  type SongLinkInfo,
  type SongPortal,
  type SongSubmission,
  type SongTrackRow,
} from "../../api/song";
import { detectSongLink, duplicateReason, metadataMatches } from "../../utils/songMeta";
import SongRejectModal from "../../components/song/SongRejectModal";
import ConfirmModal from "../../components/ConfirmModal";
import { isMobileDevice } from "../../utils/device";
import "../../styles/song.css";
import { errMessage } from "../../utils/errors";

const STATUS_BADGE: Record<string, string> = {
  ai_pending: "badge-warning",
  manual_pending: "badge-warning",
  approved: "badge-brand",
  scheduled: "badge-brand",
  played: "badge-success",
  ai_rejected: "badge-danger",
  rejected: "badge-danger",
  withdrawn: "badge-neutral",
  invalid: "badge-danger",
};

const REJECTED_STATUSES = new Set(["ai_rejected", "rejected"]);
const ACTIVE_SUBMISSION_STATUSES = new Set([
  "ai_pending", "manual_pending", "approved", "scheduled",
]);
const REJECT_ACK_PREFIX = "song:rejected-ack:";

function readAck(key: string): Record<string, string> {
  try {
    const raw = window.localStorage.getItem(key);
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

function writeAck(key: string, value: Record<string, string>): void {
  try {
    window.localStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* 隐私模式 / 配额满：弹窗仍会显示，只是不能记住已读。 */
  }
}

const WEEKDAY_LABELS: Record<number, string> = {
  1: "周一", 2: "周二", 3: "周三", 4: "周四", 5: "周五", 6: "周六", 7: "周日",
};

function fmt(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return `${d.getMonth() + 1} 月 ${d.getDate()} 日`;
}

const TRANSIENT_REVIEW_NOTES = new Set([
  "播放当日链接失效", "今日停跑顺延", "撤销播放", "撤销链接失效", "撤销重抽", "链接失效",
]);

/** 只展示与当前状态相关的审核备注，历史瞬时动作备注不当作当前提示。 */
function visibleReviewNote(sub: SongSubmission): string {
  const note = (sub.review_note || "").trim();
  if (!note) return "";
  if (sub.status === "rejected" || sub.status === "invalid" || sub.status === "withdrawn") {
    return note;
  }
  return TRANSIENT_REVIEW_NOTES.has(note) ? "" : note;
}

function SongPage() {
  const isMobile = isMobileDevice();
  const body = <SongContent />;
  if (isMobile) {
    return <MobilePage title="跑操点歌" back="/m">{body}</MobilePage>;
  }
  return (
    <AppShell>
      <div className="page">
        <div className="page-head">
          <div className="container">
            <div className="page-head-row">
              <div>
                <h1>跑操点歌</h1>
                <p className="section-sub">每个年级每周一首，轮到你的班级，就让操场听见你的歌。</p>
              </div>
            </div>
          </div>
        </div>
        <div className="container song-container">{body}</div>
      </div>
    </AppShell>
  );
}

function SongContent() {
  const { openLogin, authNonce } = useLoginModal();
  const [portal, setPortal] = useState<SongPortal | null>(null);
  const [mine, setMine] = useState<SongSubmission[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [profileForm, setProfileForm] = useState({ grade_key: "", class_name: "" });
  // 账户没填真实姓名时弹窗提示去补填；关掉后本次停留在页面内，不再反复弹。
  const [namePromptDismissed, setNamePromptDismissed] = useState(false);
  const [form, setForm] = useState({ title: "", artist: "", url: "" });
  const [tracks, setTracks] = useState<SongTrackRow[]>([]);
  const [linkInfo, setLinkInfo] = useState<SongLinkInfo | null>(null);
  const [linkError, setLinkError] = useState("");
  const [linkBusy, setLinkBusy] = useState(false);
  const [busy, setBusy] = useState(false);
  const [ackedAnnouncementId, setAckedAnnouncementId] = useState<number | null>(null);
  const [ackVersion, setAckVersion] = useState(0);
  const mineRef = useRef<HTMLElement | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const data = await songApi.portal();
      setPortal(data);
      if (data.authenticated) {
        const rows = await songApi.my().catch(() => ({ results: [] }));
        setMine(rows.results);
        const trackRows = await songApi.tracks().catch(() => ({ results: [] as SongTrackRow[] }));
        setTracks(trackRows.results);
        setProfileForm((prev) => ({
          grade_key: prev.grade_key || data.grades[0]?.key || "",
          class_name: prev.class_name || data.grades[0]?.classes[0]?.name || "",
        }));
      } else {
        setMine([]);
        setTracks([]);
      }
    } catch (err) {
      setError(errMessage(err, "加载失败，请刷新重试"));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { void load(); }, [load, authNonce]);

  const refreshMine = useCallback(async () => {
    try {
      const rows = await songApi.my();
      setMine(rows.results);
    } catch {
      /* 轮询失败不打扰学生；下次进页或手动操作会刷新。 */
    }
  }, []);

  const hasActiveSubmission = mine.some((sub) => ACTIVE_SUBMISSION_STATUSES.has(sub.status));
  useEffect(() => {
    if (!hasActiveSubmission) return;
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") void refreshMine();
    }, 30000);
    return () => window.clearInterval(timer);
  }, [hasActiveSubmission, refreshMine]);

  const ackKey = `${REJECT_ACK_PREFIX}${portal?.user_id ?? "anon"}`;
  const pendingRejections = useMemo(() => {
    if (!portal?.user_id) return [];
    const ack = readAck(ackKey);
    return mine.filter((sub) => (
      REJECTED_STATUSES.has(sub.status)
      && ack[String(sub.id)] !== (sub.updated_at || sub.created_at)
    ));
    // ackVersion 让「知道了」之后重新计算。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mine, portal?.user_id, ackKey, ackVersion]);

  const ackRejections = useCallback(() => {
    if (!portal?.user_id) return;
    const ack = readAck(ackKey);
    pendingRejections.forEach((sub) => {
      ack[String(sub.id)] = sub.updated_at || sub.created_at;
    });
    writeAck(ackKey, ack);
    setAckVersion((value) => value + 1);
  }, [ackKey, pendingRejections, portal?.user_id]);

  const viewMine = useCallback(() => {
    ackRejections();
    window.setTimeout(() => {
      mineRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    }, 0);
  }, [ackRejections]);

  const selectedGrade = useMemo(
    () => portal?.grades.find((g) => g.key === profileForm.grade_key),
    [portal, profileForm.grade_key],
  );

  // 在校生 / 教师都可参与；服务端已给出 can_participate，前端不再自己判身份。
  const studentReady = Boolean(
    portal?.authenticated
    && (portal.can_participate
      ?? (portal.profile?.is_verified
        && ["student", "teacher"].includes(portal.profile?.identity || ""))),
  );
  const isTeacher = portal?.profile?.identity === "teacher";
  const accountRealName = (portal?.profile?.real_name || "").trim();
  const hasAccountRealName = Boolean(accountRealName);
  const registered = Boolean(portal?.me?.registered);
  const showNamePrompt = Boolean(
    studentReady && !registered
    && !hasAccountRealName && !namePromptDismissed,
  );
  const canSubmit = Boolean(portal?.me?.can_submit);
  const blockedLanguageLabels = portal?.rule
    ? [
      ...portal.rule.blocked_language_labels,
      ...(portal.rule.blocked_languages.includes("other")
        ? portal.rule.blocked_language_other.split(/\s+/).filter(Boolean)
        : []),
    ]
    : [];
  const announcement = portal?.announcement || null;
  const announcementAcknowledged = Boolean(
    announcement?.acknowledged
    || (announcement && ackedAnnouncementId === announcement.id),
  );

  async function acknowledgeAnnouncement() {
    if (!announcement) return;
    setBusy(true);
    setError("");
    try {
      await songApi.acknowledgeAnnouncement();
      setAckedAnnouncementId(announcement.id);
      setNotice("已记录公告阅读确认。");
    } catch (err) {
      setError(errMessage(err, "确认失败，请重试"));
    } finally {
      setBusy(false);
    }
  }

  const parsedLink = useMemo(
    () => (form.url.trim() ? detectSongLink(form.url) : null),
    [form.url],
  );

  useEffect(() => {
    setLinkError("");
    setLinkInfo(null);
    setLinkBusy(false);
    if (!parsedLink?.ok) return;
    let alive = true;
    const timer = window.setTimeout(() => {
      setLinkBusy(true);
      songApi.metadata(parsedLink.link.canonicalUrl)
        .then((info) => {
          if (!alive) return;
          setLinkInfo(info);
          if (info.metadata) {
            const meta = info.metadata;
            setForm((prev) => ({
              ...prev,
              title: prev.title.trim() || meta.title,
              artist: prev.artist.trim() || meta.artist,
            }));
          }
        })
        .catch((err) => {
          if (alive) setLinkError(errMessage(err, "平台元数据读取失败，按你填写的信息校验"));
        })
        .finally(() => {
          if (alive) setLinkBusy(false);
        });
    }, 400);
    return () => {
      alive = false;
      window.clearTimeout(timer);
    };
  }, [parsedLink]);

  const duplicate = useMemo(
    () => duplicateReason(
      form.title,
      form.artist,
      linkInfo?.url_key || (parsedLink?.ok ? parsedLink.link.urlKey : ""),
      tracks,
    ),
    [form.title, form.artist, linkInfo, parsedLink, tracks],
  );

  const mismatch = Boolean(
    linkInfo?.metadata
    && form.title.trim()
    && form.artist.trim()
    && !metadataMatches(
      form.title, form.artist, linkInfo.metadata.title, linkInfo.metadata.artist,
    ),
  );

  const songReady = Boolean(
    parsedLink?.ok && form.title.trim() && form.artist.trim() && !duplicate && !mismatch,
  );

  function applyPlatformMetadata() {
    const meta = linkInfo?.metadata;
    if (!meta) return;
    setForm((prev) => ({ ...prev, title: meta.title, artist: meta.artist }));
  }

  async function submitProfile(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      await songApi.saveProfile(profileForm);
      setNotice("登记完成，班级已锁定到本学期末。");
      await load();
    } catch (err) {
      setError(errMessage(err, "登记失败"));
    } finally {
      setBusy(false);
    }
  }

  async function submitSong(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await songApi.create({
        title: form.title.trim(),
        artist: form.artist.trim(),
        url: form.url.trim(),
      });
      setForm({ title: "", artist: "", url: "" });
      setLinkInfo(null);
      setNotice("投稿已提交，AI / 教师审核结果会在「我的投稿」里更新。");
      await load();
    } catch (err) {
      setError(errMessage(err, "提交失败"));
    } finally {
      setBusy(false);
    }
  }

  async function act(id: number, action: "withdraw" | "appeal") {
    if (action === "withdraw" && !window.confirm("确认撤回这首投稿？撤回后本次提交次数不退还。")) return;
    setBusy(true);
    setError("");
    try {
      await songApi.action(id, action);
      setNotice(action === "withdraw" ? "已撤回。" : "已申请人工复核。");
      await load();
    } catch (err) {
      setError(errMessage(err, "操作失败"));
    } finally {
      setBusy(false);
    }
  }

  async function appealFromModal(id: number) {
    await act(id, "appeal");
  }

  if (loading) {
    return <div className="song-loading">正在加载点歌台…</div>;
  }

  const suspended = Boolean(portal?.suspended ?? portal?.season?.suspended);
  const suspendReason = (portal?.suspend_reason ?? portal?.season?.suspend_reason ?? "").trim();
  if (suspended) {
    return (
      <div className="song-page">
        <div className="card card-pad song-suspended" role="status">
          <h2>点歌系统暂时中止服务，请等待系统恢复。</h2>
          {suspendReason && <p className="song-suspended-reason">{suspendReason}</p>}
        </div>
        {portal?.is_admin && (
          <div className="song-admin-bar">
            <span>管理员可见</span>
            <a href="#/song/manage">管理端</a>
            {portal.can_broadcast && <a href="#/song/broadcast">广播台</a>}
          </div>
        )}
      </div>
    );
  }

  if (studentReady && announcement && !announcementAcknowledged) {
    return (
      <div className="song-page">
        {error && <div className="song-alert song-alert-error">{error}</div>}
        <SongAnnouncementGate
          announcement={announcement}
          busy={busy}
          onAck={() => void acknowledgeAnnouncement()}
        />
      </div>
    );
  }

  return (
    <div className="song-page">
      {showNamePrompt && (
        <ConfirmModal
          title="账户无对应真实姓名"
          confirmLabel="立即填写"
          cancelLabel="取消"
          onCancel={() => setNamePromptDismissed(true)}
          onConfirm={() => {
            setNamePromptDismissed(true);
            window.location.hash = "#/profile";
          }}
        >
          点歌档案的姓名直接取自账户实名，当前账户还没有登记真实姓名。
          请先在「个人资料」补填，再回到点歌台登记年级 / 班级。
        </ConfirmModal>
      )}
      {pendingRejections.length > 0 && (
        <SongRejectModal
          items={pendingRejections.slice(0, 3)}
          total={pendingRejections.length}
          busy={busy}
          onAck={ackRejections}
          onAppeal={(id) => void appealFromModal(id)}
          onViewMine={viewMine}
        />
      )}
      {error && <div className="song-alert song-alert-error">{error}</div>}
      {notice && <div className="song-alert song-alert-ok">{notice}</div>}

      {/* 管理入口：照明信片互寄的管理员条，避免只能手输 /#/song/manage。 */}
      {portal?.season && portal.is_admin && (
        <div className="song-admin-bar">
          <span>管理员可见</span>
          <a href="#/song/manage">管理端</a>
          {portal.can_broadcast && <a href="#/song/broadcast">广播台</a>}
        </div>
      )}

      {!portal?.season && (
        <div className="card card-pad song-empty">
          <h2>本学期点歌还没开始</h2>
          <p className="muted">等老师在管理端开启学期后，这里会出现点歌入口。</p>
          {portal?.is_admin && (
            <p className="song-admin-hint">
              管理员可见：当前还没有进行中的学期，可以先去
              <a href="#/song/manage">管理端</a>
              新建学期、配置年级班级与审核规则。
            </p>
          )}
        </div>
      )}

      {portal?.season && (
        <>
          <div className="song-hero card card-pad">
            <div>
              <span className="badge badge-brand">{portal.season.status_label}</span>
              <h2>{portal.season.name}</h2>
              <p className="muted">
                {fmt(portal.season.start_date)} — {fmt(portal.season.end_date)}
                {" · "}
                跑操日：{portal.season.run_weekdays.map((d) => WEEKDAY_LABELS[d] || d).join("、")}
              </p>
            </div>
            <div className="song-quota">
              <div><b className="tnum">{portal.me?.submit_remaining ?? 3}</b><span>剩余提交</span></div>
              <div><b className="tnum">{portal.me?.daily_limit ? Math.max(0, portal.me.daily_limit - portal.me.daily_used) : 2}</b><span>今日剩余</span></div>
              <div><b className="tnum">{portal.me?.success_used ?? 0}</b><span>已播放</span></div>
            </div>
          </div>

          {!portal.authenticated && (
            <div className="card card-pad song-callout">
              <h3>登录后点歌</h3>
              <p className="muted">点歌需要先登录，并完成账号认证。认证通过后，第一次登记年级 / 班级，之后本学期锁定；姓名取自账户实名，不能在这里改。</p>
              <button className="btn btn-primary" type="button" onClick={() => openLogin()}>登录 / 注册</button>
            </div>
          )}

          {portal.authenticated && !studentReady && (
            <div className="card card-pad song-callout">
              <h3>还不是点歌身份</h3>
              <p className="muted">
                点歌平台仅限已认证的在校生 / 教师使用。当前账号
                {portal.profile?.is_verified ? "身份不是「在校生」或「教师」" : "还没有完成认证"}，
                请先到个人资料页完成认证 / 修改身份。
              </p>
              <a className="btn btn-secondary" href="#/profile">去个人资料</a>
            </div>
          )}

          {studentReady && !registered && (
            <form className="card card-pad song-form" onSubmit={submitProfile}>
              <h3>首次登记</h3>
              <p className="muted">
                {isTeacher
                  ? "姓名取自账户实名；任教年级和班级提交后本学期锁定，下学期自动解锁。"
                  : "姓名取自账户实名；年级和班级提交后本学期锁定，下学期自动解锁。"}
              </p>
              {!hasAccountRealName && (
                <div className="song-alert song-alert-warn">
                  账户无对应真实姓名，无法登记点歌档案。
                  <a className="song-inline-link" href="#/profile">去个人资料补填</a>
                </div>
              )}
              <div className="song-form-grid">
                <label className="field">
                  <span>点歌人姓名</span>
                  <input className="input" value={accountRealName || "（账户未填写真实姓名）"}
                    readOnly disabled aria-readonly="true" />
                  <span className="song-field-hint">姓名锁定账户实名，不可在此修改</span>
                </label>
                <label className="field">
                  <span>{isTeacher ? "任教年级" : "年级"}</span>
                  <select className="select" value={profileForm.grade_key}
                    onChange={(e) => {
                      const grade = portal.grades.find((g) => g.key === e.target.value);
                      setProfileForm({
                        ...profileForm,
                        grade_key: e.target.value,
                        class_name: grade?.classes[0]?.name || "",
                      });
                    }}>
                    {portal.grades.map((g) => <option key={g.key} value={g.key}>{g.label}</option>)}
                  </select>
                </label>
                <label className="field">
                  <span>{isTeacher ? "任教班级" : "班级"}</span>
                  <select className="select" value={profileForm.class_name}
                    onChange={(e) => setProfileForm({ ...profileForm, class_name: e.target.value })}>
                    {(selectedGrade?.classes || []).map((c) => (
                      <option key={c.name} value={c.name}>{c.name}</option>
                    ))}
                  </select>
                </label>
              </div>
              <button className="btn btn-primary" type="submit" disabled={busy || !hasAccountRealName}>
                登记并锁定
              </button>
            </form>
          )}

          {studentReady && registered && (
            <div className="card card-pad song-profile-line">
              <span className="badge badge-neutral">
                {isTeacher ? "任教 " : ""}{portal.me?.grade} {portal.me?.class_name}
              </span>
              <span>{portal.me?.real_name}</span>
              <span className="muted">班级已锁定，下学期自动解锁</span>
            </div>
          )}

          {studentReady && registered && (
            <form className="card card-pad song-form" onSubmit={submitSong}>
              <h3>点一首歌</h3>
              {!canSubmit && portal.me?.reason && (
                <div className="song-alert song-alert-warn">{portal.me.reason}</div>
              )}
              <div className="song-form-grid">
                <label className="field song-url-field">
                  <span>单曲链接（必填）</span>
                  <input className="input" value={form.url} maxLength={500} required
                    placeholder="粘贴网易云 / QQ 音乐 / 酷狗的单曲页链接，平台自动识别"
                    onChange={(e) => setForm({ ...form, url: e.target.value })} />
                </label>
                <label className="field">
                  <span>歌名</span>
                  <input className="input" value={form.title} maxLength={120} required
                    onChange={(e) => setForm({ ...form, title: e.target.value })} />
                </label>
                <label className="field">
                  <span>演唱者</span>
                  <input className="input" value={form.artist} maxLength={120} required
                    onChange={(e) => setForm({ ...form, artist: e.target.value })} />
                </label>
              </div>
              <div className="song-link-state">
                {parsedLink && !parsedLink.ok && (
                  <span className="song-hint-error">{parsedLink.error}</span>
                )}
                {parsedLink?.ok && (
                  <span className="badge badge-brand">{parsedLink.link.platformLabel}</span>
                )}
                {linkBusy && <span className="muted">正在读取平台曲目信息…</span>}
                {linkInfo?.metadata && (
                  <span className="muted">
                    链接中的歌曲：<b>{linkInfo.metadata.title}</b> — {linkInfo.metadata.artist}
                  </span>
                )}
                {linkInfo && !linkInfo.metadata && (
                  <span className="muted">{linkInfo.reason || "平台元数据不可用，按你填写的信息校验"}</span>
                )}
                {linkError && <span className="song-hint-error">{linkError}</span>}
                {mismatch && (
                  <button type="button" className="btn btn-ghost btn-sm" onClick={applyPlatformMetadata}>
                    用平台信息填写
                  </button>
                )}
              </div>
              {duplicate && <div className="song-alert song-alert-warn">{duplicate}</div>}
              {mismatch && (
                <div className="song-alert song-alert-warn">
                  歌名 / 演唱者与链接中的歌曲不一致，请核对或点「用平台信息填写」。
                </div>
              )}
              <div className="song-form-foot">
                <button className="btn btn-primary" type="submit" disabled={busy || !canSubmit || !songReady}>
                  提交点歌
                </button>
                <span className="muted">
                  链接自动识别平台，平台元数据与学生填写交叉校验；
                  {portal.ai_ready ? "AI 初审 → 教师审核 → 进入播放池。" : "教师审核 → 进入播放池。"}
                </span>
              </div>
            </form>
          )}

          <div className="song-columns">
            <section className="card card-pad" ref={mineRef}>
              <h3>我的投稿</h3>
              {mine.length === 0 && <p className="muted">还没有投稿。</p>}
              <div className="song-sub-list">
                {mine.map((sub) => (
                  <article className="song-sub" key={sub.id}>
                    <div className="song-sub-head">
                      <div>
                        <b>{sub.title}</b>
                        <span className="muted"> — {sub.artist}</span>
                      </div>
                      <span className={`badge ${STATUS_BADGE[sub.status] || "badge-neutral"}`}>
                        {sub.status_label}
                      </span>
                    </div>
                    <div className="song-sub-meta">
                      <span>{sub.platform_label}</span>
                      {sub.metadata_verified && <span>平台已校验</span>}
                      <span>{fmt(sub.created_at)}</span>
                      <a href={sub.url} target="_blank" rel="noopener noreferrer">打开单曲页</a>
                    </div>
                    {sub.ai_comment && <p className="song-sub-note">AI：{sub.ai_comment}</p>}
                    {visibleReviewNote(sub) && (
                      <p className="song-sub-note">教师：{visibleReviewNote(sub)}</p>
                    )}
                    <div className="song-sub-actions">
                      {sub.can_withdraw && (
                        <button className="btn btn-ghost btn-sm" type="button" disabled={busy}
                          onClick={() => act(sub.id, "withdraw")}>撤回</button>
                      )}
                      {sub.can_appeal && (
                        <button className="btn btn-secondary btn-sm" type="button" disabled={busy}
                          onClick={() => act(sub.id, "appeal")}>申请人工复核</button>
                      )}
                    </div>
                  </article>
                ))}
              </div>
            </section>

            <section className="card card-pad">
              <h3>待播队列</h3>
              <QueueList rows={portal.queue || []} />
              {portal.rule && (
                <div className="song-rules">
                  <h4>准入规则</h4>
                  <p className="muted">
                    禁用歌词语言：{blockedLanguageLabels.length
                      ? blockedLanguageLabels.join("、")
                      : "无"}
                    {" · "}
                    黑名单歌曲 {portal.rule.banned_song_count} 首 / 作品 {portal.rule.banned_ip_count} 部
                  </p>
                  {portal.rule.custom_prompt && <p className="muted">{portal.rule.custom_prompt}</p>}
                </div>
              )}
            </section>
          </div>
        </>
      )}
    </div>
  );
}

export function QueueList({ rows }: { rows: SongQueueItem[] }) {
  if (!rows.length) return <p className="muted">待播队列还是空的。</p>;
  return (
    <div className="song-draw-list">
      {rows.map((row) => (
        <div className="song-draw" key={row.id}>
          <div className="song-draw-when">
            <span>#{row.position}</span>
            <span>{row.grade}</span>
            <span className="muted">{row.class_name || "—"}</span>
          </div>
          <div className="song-draw-song">
            {row.song ? (
              <>
                <b>{row.song.title}</b>
                <span className="muted"> — {row.song.artist}</span>
                <a href={row.song.url} target="_blank" rel="noopener noreferrer">播放页</a>
              </>
            ) : (
              <span className="muted">—</span>
            )}
          </div>
          <span className="badge badge-brand">{row.status_label}</span>
        </div>
      ))}
    </div>
  );
}

function SongAnnouncementGate({
  announcement,
  busy,
  onAck,
}: {
  announcement: SongAnnouncement;
  busy: boolean;
  onAck: () => void;
}) {
  const [remaining, setRemaining] = useState(10);
  const [fullText, setFullText] = useState<{ id: number; text: string; note: string }>();
  useEffect(() => {
    if (!announcement.has_more_text && !announcement.extraction_pending) return;
    const controller = new AbortController();
    let timer: number | undefined;
    const loadText = () => {
      songApi.announcementText(announcement.id, controller.signal).then((result) => {
        if (controller.signal.aborted) return;
        if (result.extraction_pending) {
          timer = window.setTimeout(loadText, 15_000);
          return;
        }
        setFullText({ id: announcement.id, text: result.text, note: result.extract_note });
      }).catch(() => {});
    };
    loadText();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [announcement.id, announcement.has_more_text, announcement.extraction_pending]);
  useEffect(() => {
    const startedAt = Date.now();
    const tick = () => {
      setRemaining(Math.max(0, 10 - Math.floor((Date.now() - startedAt) / 1000)));
    };
    tick();
    const timer = window.setInterval(tick, 250);
    return () => window.clearInterval(timer);
  }, [announcement.id]);

  const disabled = remaining > 0 || busy;
  const currentText = fullText?.id === announcement.id ? fullText : undefined;
  const text = currentText?.text ?? announcement.text;
  const note = currentText?.note ?? announcement.extract_note;
  return (
    <section className="card card-pad song-announcement-gate">
      <div className="song-announcement-head">
        <span className="badge badge-brand">点歌公告</span>
        <h2>请先阅读本学期点歌公告</h2>
        <p className="muted">
          {announcement.file_name} · 上传于 {fmt(announcement.uploaded_at)}
        </p>
      </div>
      {text ? (
        <div className="song-announcement-text">{text}</div>
      ) : (
        <p className="song-alert song-alert-warn">
          {note || "公告正文未能提取，请打开原文件阅读。"}
        </p>
      )}
      <p>
        <a className="btn btn-secondary btn-sm" href={announcement.file_url}
          target="_blank" rel="noopener noreferrer">查看公告原文件</a>
      </p>
      <div className="song-announcement-ack">
        <button className="btn btn-primary" type="button" disabled={disabled} onClick={onAck}>
          {busy ? "确认中…" : remaining > 0 ? `我已认真阅读公告（${remaining}s）` : "我已认真阅读公告"}
        </button>
        <span className="muted">
          请在公告页停留 10 秒后再确认；确认后本学期不再重复弹出。
        </span>
      </div>
    </section>
  );
}

export default SongPage;
