import { useEffect, useState } from "react";
import { api } from "../../api/client";
import { useSitePolicy } from "../../api/sitePolicy";
import { CARD_NO_IDENTITIES, IDENTITY_OPTIONS } from "../../types/profile";
import { formatExpiry, formatRemaining, VALIDITY_CHANGED_EVENT, type ValiditySummary } from "../../utils/validity";
import "../../styles/profile.css";
import { errMessage } from "../../utils/errors";

// 前后端契约（#36）：通道集 + 通道对象键集，与后端 /auth/verification/ 对齐
// （accounts.tests_verification.VerificationPanelContractTest 钉死，防漂移）。
export const VERIFICATION_CHANNELS = ["appointment", "email", "manual", "authcode"];
export const VERIFICATION_CARD_FIELDS = ["channel", "status", "identifier", "verified_at"];

type ChannelStatus = "none" | "pending" | "approved" | "rejected" | "not_required";

interface ChannelCard {
  channel: string;
  status: ChannelStatus;
  identifier: string;
  verified_at: string | null;
}

interface VerificationStatus {
  is_verified: boolean;
  channels: ChannelCard[];
}

// 后台委任对普通人不可申请：status=none 不铺卡，避免空通道占位。委任通过后才显示。
// not_required 同理：账号已用其他通道认证时，委任卡对本人没有意义。
function visibleChannel(card: ChannelCard) {
  return !(card.channel === "appointment" && (card.status === "none" || card.status === "not_required"));
}

const CHANNEL_META: Record<string, { label: string; desc: string }> = {
  appointment: {
    label: "后台委任",
    desc: "后台将账号委任为管理员或超级管理员时，身份即视为已认证，无需再走邮箱或人工通道。",
  },
  email: { label: "邮箱认证", desc: "绑定并认证一个邮箱即可成为已认证用户。" },
  manual: { label: "实名认证", desc: "提交身份证明，由管理员审核通过；用于需要实名认证的场景。" },
  authcode: { label: "认证码", desc: "持有管理员发放的认证码时，输入码即可完成认证。" },
};

// 各通道各状态 → 展示文案 + 徽章 + 提示（数据驱动：加状态只改此处）。
const STATE: Record<string, Record<ChannelStatus, { label: string; badge: string; hint: string }>> = {
  appointment: {
    none: { label: "未委任", badge: "badge-ghost", hint: "此通道由后台委任，无法自行申请。" },
    pending: { label: "待委任", badge: "badge-warning", hint: "" },
    approved: { label: "已委任", badge: "badge-success", hint: "身份已由后台委任确认，无需再认证。" },
    rejected: { label: "已撤销", badge: "badge-danger", hint: "" },
    not_required: { label: "无需再次认证", badge: "badge-ghost", hint: "" },
  },
  email: {
    none: { label: "未绑定", badge: "badge-ghost", hint: "绑定邮箱后可用邮箱登录、找回密码。" },
    pending: { label: "待认证", badge: "badge-warning", hint: "认证邮件已发送，请查收并点击认证链接。" },
    approved: { label: "已通过", badge: "badge-success", hint: "邮箱已认证。" },
    rejected: { label: "已驳回", badge: "badge-danger", hint: "" }, // email 通道无驳回，保留数据驱动完备性
    not_required: {
      label: "无需再次认证",
      badge: "badge-ghost",
      hint: "账号已通过其他方式完成认证，无需再走邮箱认证；绑定邮箱仅用于登录与找回密码。",
    },
  },
  manual: {
    none: { label: "未提交", badge: "badge-ghost", hint: "提交身份证明（学生证照片等），由管理员审核。" },
    pending: { label: "审核中", badge: "badge-warning", hint: "身份证明已提交，等待管理员审核。" },
    approved: { label: "已通过", badge: "badge-success", hint: "身份审核已通过。" },
    rejected: { label: "已驳回", badge: "badge-danger", hint: "身份证明被驳回，可重新提交。" },
    not_required: {
      label: "无需再次认证",
      badge: "badge-ghost",
      hint: "账号已通过其他方式完成认证，无需再提交身份证明。",
    },
  },
  authcode: {
    none: { label: "未使用", badge: "badge-ghost", hint: "输入收到的认证码即可完成认证。" },
    pending: { label: "待兑换", badge: "badge-warning", hint: "" }, // 该通道无 pending，保留数据驱动完备性
    approved: { label: "已通过", badge: "badge-success", hint: "认证码已认证。" },
    rejected: { label: "已撤销", badge: "badge-danger", hint: "" }, // 该通道无 rejected，保留数据驱动完备性
    not_required: {
      label: "无需再次认证",
      badge: "badge-ghost",
      hint: "账号已通过其他方式完成认证，无需再使用认证码。",
    },
  },
};

function CardShell({ card, children }: { card: ChannelCard; children?: React.ReactNode }) {
  const meta = CHANNEL_META[card.channel] ?? { label: card.channel, desc: "" };
  const st = (STATE[card.channel] ?? STATE.manual)[card.status];
  const showPendingId = card.channel === "email" && card.status === "pending" && card.identifier;
  const showBoundId = card.channel === "email" && card.status === "approved" && card.identifier;
  const showQuietId = card.channel === "email" && card.status === "not_required" && card.identifier;
  const appointmentLabel = card.identifier === "superuser" ? "超级管理员" : "管理员";
  const showAppointmentId = card.channel === "appointment" && card.status === "approved" && card.identifier;
  return (
    <div className={"verify-card verify-card-" + card.status}>
      <div className="verify-card-head">
        <span className="verify-card-label">{meta.label}</span>
        <span className={"badge " + st.badge}>{st.label}</span>
      </div>
      {meta.desc && <p className="muted verify-card-desc">{meta.desc}</p>}
      {showPendingId && <p className="muted verify-card-id">待认证邮箱：{card.identifier}</p>}
      {showBoundId && <p className="muted verify-card-id">已绑定：{card.identifier}</p>}
      {showQuietId && <p className="muted verify-card-id">邮箱：{card.identifier}</p>}
      {showAppointmentId && <p className="muted verify-card-id">委任身份：{appointmentLabel}</p>}
      {st.hint && <p className="muted verify-card-hint">{st.hint}</p>}
      {children}
    </div>
  );
}

function EmailCard({ card, onChanged, closed }: { card: ChannelCard; onChanged: () => void; closed: boolean }) {
  const [submitting, setSubmitting] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");

  if (closed) return <CardShell card={card} />;

  const send = () => {
    setSubmitting(true);
    setErr("");
    setMsg("");
    api
      .verificationEmailSend()
      .then((r: any) => {
        setMsg(r?.message || "认证邮件已发送，请查收。");
        onChanged();
      })
      .catch((e) => setErr(errMessage(e, "发送失败")))
      .finally(() => setSubmitting(false));
  };

  return (
    <CardShell card={card}>
      {card.status === "pending" && (
        <>
          <p className="muted verify-card-hint">确认邮件已发到你在安全中心绑定的邮箱，请点开邮件里的认证链接。</p>
          <div className="verify-card-actions">
            <button className="btn btn-sm" type="button" disabled={submitting} onClick={send}>
              {submitting ? "发送中…" : "重发认证邮件"}
            </button>
            <a className="btn btn-sm btn-ghost" href="#/security">去安全中心</a>
          </div>
        </>
      )}
      {card.status === "approved" && (
        <p className="muted verify-card-hint">邮箱已认证。换绑邮箱请到「账号与安全」。</p>
      )}
      {(card.status === "none" || card.status === "not_required") && (
        <>
          <p className="muted verify-card-hint">请先到「账号与安全」绑定邮箱，再回来发起认证。</p>
          <div className="verify-card-actions">
            <a className="btn btn-sm" href="#/security">去安全中心绑定邮箱</a>
          </div>
        </>
      )}
      {msg && <p className="muted verify-card-msg" role="status">{msg}</p>}
      {err && <p className="verify-card-err" role="alert">{err}</p>}
    </CardShell>
  );
}

function ManualCard({ card, onChanged, closed }: { card: ChannelCard; onChanged: () => void; closed: boolean }) {
  const [realName, setRealName] = useState("");
  const [identity, setIdentity] = useState("");
  const [cardNo, setCardNo] = useState("");
  const [files, setFiles] = useState<FileList | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");

  const canSubmit = !closed && (card.status === "none" || card.status === "rejected");
  if (!canSubmit) return <CardShell card={card} />;

  // 校牌号：在校生 / 毕业生实名认证时必填（与身份一起提交审核，不再事后单独补填）。
  const needsCardNo = CARD_NO_IDENTITIES.includes(identity);

  const submit = () => {
    if (!realName || !identity || (needsCardNo && !cardNo.trim()) || !files || files.length === 0) return;
    const fd = new FormData();
    fd.append("real_name", realName);
    fd.append("identity", identity);
    if (needsCardNo) fd.append("card_no", cardNo.trim());
    Array.from(files).forEach((f) => fd.append("proof_files", f));
    setSubmitting(true);
    setErr("");
    setMsg("");
    api.verificationManualSubmit(fd)
      .then(() => {
        setMsg("身份证明已提交，等待管理员审核。");
        setRealName("");
        setIdentity("");
        setCardNo("");
        setFiles(null);
        onChanged();
      })
      .catch((e) => setErr(errMessage(e, "提交失败")))
      .finally(() => setSubmitting(false));
  };

  const label = card.status === "rejected" ? "重新提交" : "提交身份证明";
  return (
    <CardShell card={card}>
      <div className="verify-manual-form">
        <input type="text" placeholder="真实姓名" aria-label="真实姓名" autoComplete="name" name="name" value={realName} disabled={submitting}
               onChange={(e) => setRealName(e.target.value)} />
        <select className="verify-manual-identity" aria-label="身份" name="identity" value={identity} disabled={submitting}
                onChange={(e) => setIdentity(e.target.value)}>
          <option value="" disabled>请选择身份</option>
          {IDENTITY_OPTIONS.map((o) => (
            <option key={o.value} value={o.value}>{o.label}</option>
          ))}
        </select>
        {needsCardNo && (
          <input type="text" placeholder="校牌号（必填）" aria-label="校牌号" autoComplete="off" name="card_no"
                 value={cardNo} disabled={submitting} maxLength={20}
                 onChange={(e) => setCardNo(e.target.value)} />
        )}
        <div className="verify-manual-upload">
          <label className="verify-manual-upload-label">学生证或其他证明材料（敏感信息可打码）</label>
          <input type="file" accept="image/jpeg,image/png,image/webp" multiple disabled={submitting}
                 onChange={(e) => setFiles(e.target.files)} />
          <p className="muted verify-manual-privacy">
            我们重视你的信息安全：证明材料存于私有存储，仅本人与审核员可见，仅用于身份核验。
          </p>
        </div>
        <button className="btn btn-sm btn-primary" type="button"
                disabled={submitting || !realName || !identity || (needsCardNo && !cardNo.trim()) || !files || files.length === 0}
                onClick={submit}>{submitting ? "提交中…" : label}</button>
      </div>
      {msg && <p className="muted verify-card-msg" role="status">{msg}</p>}
      {err && <p className="verify-card-err" role="alert">{err}</p>}
    </CardShell>
  );
}

function CodeCard({ card, onChanged, closed }: { card: ChannelCard; onChanged: () => void; closed: boolean }) {
  const [codeInput, setCodeInput] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");

  // 只能兑换、不能生成：码由管理员在 Django 后台生成并线下分发（ADR-0020）。
  const canRedeem = !closed && card.status === "none";
  if (!canRedeem) return <CardShell card={card} />;

  const redeem = () => {
    if (!codeInput.trim()) return;
    setSubmitting(true);
    setErr("");
    setMsg("");
    api.verificationAuthcodeRedeem(codeInput)
      .then(() => {
        setMsg("认证码认证通过，账号已完成认证。");
        setCodeInput("");
        onChanged();
      })
      .catch((e) => setErr(errMessage(e, "兑换失败")))
      .finally(() => setSubmitting(false));
  };

  return (
    <CardShell card={card}>
      <div className="verify-card-actions">
        <div className="verify-email-form">
          <input type="text" placeholder="输入认证码" aria-label="认证码" name="code" value={codeInput} disabled={submitting}
                 autoComplete="off" spellCheck={false}
                 onChange={(e) => setCodeInput(e.target.value)}
                 onKeyDown={(e) => { if (e.key === "Enter") redeem(); }} />
          <button className="btn btn-sm btn-primary" type="button"
                  disabled={submitting || !codeInput.trim()}
                  onClick={redeem}>{submitting ? "兑换中…" : "兑换"}</button>
        </div>
      </div>
      {msg && <p className="muted verify-card-msg" role="status">{msg}</p>}
      {err && <p className="verify-card-err" role="alert">{err}</p>}
    </CardShell>
  );
}

export default function VerificationPanel() {
  const [data, setData] = useState<VerificationStatus | null>(null);
  const [validity, setValidity] = useState<ValiditySummary | null>(null);
  const [err, setErr] = useState("");
  const policy = useSitePolicy();

  const load = () => {
    api.verificationStatus()
      .then((d: any) => setData(d as VerificationStatus))
      .catch((e) => setErr(errMessage(e, "加载失败")));
    // 有效期口径与弹窗同源（ADR-0041），面板上直接给出「到期时间 / 剩余天数」。
    api.accountValidity()
      .then((d: any) => setValidity(d as ValiditySummary))
      .catch(() => setValidity(null));
  };
  // 认证动作成功后：刷新面板 + 通知全局宿主复核有效期（通过认证会弹一次说明）。
  const onChanged = () => {
    load();
    window.dispatchEvent(new Event(VALIDITY_CHANGED_EVENT));
  };
  useEffect(load, []);

  if (err) {
    return (
      <div className="card card-pad">
        <h2 className="profile-panel-title">账号认证</h2>
        <p className="muted">{err}</p>
      </div>
    );
  }
  if (!data) {
    return (
      <div className="card card-pad">
        <h2 className="profile-panel-title">账号认证</h2>
        <p className="muted">加载中…</p>
      </div>
    );
  }

  const approved = data.channels.find((c) => c.status === "approved");
  const approvedLabel = approved
    ? (CHANNEL_META[approved.channel]?.label ?? approved.channel)
    : "";
  const manual = data.channels.find((c) => c.channel === "manual");
  const canSupplementRealName =
    !!approved && approved.channel !== "manual" && !!manual
    && (manual.status === "none" || manual.status === "rejected");

  return (
    <div className="card card-pad">
      <h2 className="profile-panel-title">账号认证</h2>
      <p className="muted verify-overview">
        {data.is_verified
          ? `你的账号已通过${approvedLabel ? `「${approvedLabel}」` : "认证通道"}完成认证，其余认证方式已自动标记为「无需再次认证」，无需重复操作${canSupplementRealName ? "；实名认证仍可继续提交，用于需要实名认证的场景" : ""}。`
          : "你的账号尚未认证（访客）——完成下列任一通道即成为已认证用户，解锁发帖 / 发消息 / 建申报等。"}
      </p>
      {validity && (
        <p className="muted verify-overview" role="status">
          {validity.status === "unverified"
            ? `认证截止时间：${formatExpiry(validity.registration_deadline)}（剩余 ${formatRemaining(
                validity.remaining_days,
                validity.expires_at,
              )}）。逾期未认证的账号将被停用。`
            : `账号有效期至：${formatExpiry(validity.expires_at)}（剩余 ${formatRemaining(
                validity.remaining_days,
                validity.expires_at,
              )}）。到期后完成认证即可恢复。`}
        </p>
      )}
      {!policy.verification_enabled && (
        <p className="muted verify-overview">认证通道已关闭</p>
      )}
      <div className="verify-cards">
        {data.channels.filter(visibleChannel).map((c) => {
          if (c.channel === "email") {
            return <EmailCard key={c.channel} card={c} onChanged={onChanged} closed={!policy.verification_enabled} />;
          }
          if (c.channel === "manual") {
            return <ManualCard key={c.channel} card={c} onChanged={onChanged} closed={!policy.verification_enabled} />;
          }
          if (c.channel === "authcode") {
            return <CodeCard key={c.channel} card={c} onChanged={onChanged} closed={!policy.verification_enabled} />;
          }
          return <CardShell key={c.channel} card={c} />;
        })}
      </div>
    </div>
  );
}
