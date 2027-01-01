import { useState, type FormEvent } from "react";
import { api } from "../../api/client";
import { redirectToStepUp, stepupHeaders } from "../../api/stepup";
import { EMAIL_DOMAIN_BLOCKED_MESSAGE } from "../../api/shared";
import NoticeModal from "../NoticeModal";
import { errMessage, errKind, errStatus } from "../../utils/errors";

/**
 * 安全中心 · 邮箱绑定 / 改绑（2026-12-25 解构：邮箱绑定与认证分开）。
 *
 * 提交新邮箱 → 后端发确认链接到新邮箱（换绑需 step-up change_email）→
 * 点邮件链接（#/verify-email?action=bind）后才写 User.email。
 * 换绑成功后原邮箱认证作废，需要重新走「认证通道 → 邮箱认证」。
 */
export default function EmailPanel() {
  const [email, setEmail] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");
  const [domainBlocked, setDomainBlocked] = useState(false);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    const value = email.trim();
    if (!value) return;
    setBusy(true);
    setErr("");
    setMsg("");
    try {
      const res: any = await api.verificationEmailBind(value, stepupHeaders("change_email"));
      setMsg(res?.message || "确认邮件已发送，请查收。");
      setEmail("");
    } catch (e) {
      if (errStatus(e) === 403) {
        redirectToStepUp("change_email", "/security");
        return;
      }
      if (errKind(e) === "email_domain_not_allowed") {
        setDomainBlocked(true);
        return;
      }
      setErr(errMessage(e, "发送失败"));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div>
      <p className="muted">
        邮箱用于登录、找回密码与安全验证。提交新邮箱后，需要点开邮件里的确认链接才算绑定成功；
        换绑后原来的邮箱认证会失效，需要用新邮箱重新认证。
      </p>
      <form className="verify-email-form" onSubmit={submit}>
        <input
          type="email"
          inputMode="email"
          autoComplete="email"
          placeholder="email@example.com"
          aria-label="新邮箱"
          value={email}
          onChange={(e) => setEmail(e.target.value)}
          disabled={busy}
        />
        <button className="btn btn-primary btn-sm" type="submit" disabled={busy || !email.trim()}>
          {busy ? "发送中…" : "发送确认邮件"}
        </button>
      </form>
      {msg && (
        <p className="muted" role="status" style={{ marginTop: 8 }}>{msg}</p>
      )}
      {err && (
        <p role="alert" style={{ marginTop: 8, color: "var(--danger)" }}>{err}</p>
      )}
      {domainBlocked && (
        <NoticeModal message={EMAIL_DOMAIN_BLOCKED_MESSAGE} onClose={() => setDomainBlocked(false)} />
      )}
    </div>
  );
}
