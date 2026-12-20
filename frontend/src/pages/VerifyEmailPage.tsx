import { useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api/client";
import AppShell from "../components/AppShell";
import MobilePage from "../components/MobilePage";
import { isMobileDevice } from "../utils/device";
import { useLoginModal } from "../components/LoginModalProvider";
import { VALIDITY_CHANGED_EVENT } from "../utils/validity";

/**
 * 邮箱认证页（#29）：点邮件链接落地（#/verify-email?uid=&token=）。
 * 镜像 ResetPasswordPage：挂载即调 verify 接口，显成功 / 失败，失败可去重发。
 */
export default function VerifyEmailPage() {
  const [searchParams] = useSearchParams();
  const uid = searchParams.get("uid") || "";
  const token = searchParams.get("token") || "";

  // 认证 token 只用于本次请求；立刻从地址栏与历史记录抹掉（审计 L-1）。
  useEffect(() => {
    if (window.location.hash.includes("token=")) {
      const clean = window.location.hash.split("?")[0];
      window.history.replaceState(null, "", `${window.location.pathname}${clean}`);
    }
  }, []);
  const [status, setStatus] = useState<"loading" | "success" | "error">("loading");
  const navigate = useNavigate();
  const { openLogin } = useLoginModal();

  useEffect(() => {
    if (!uid || !token) {
      setStatus("error");
      return;
    }
    let cancelled = false;
    api
      .verifyEmail(uid, token)
      .then(() => {
        if (!cancelled) {
          setStatus("success");
          // 已登录的浏览器（同标签点开邮件链接）立即弹「账号有效期」；未登录时宿主的请求
          // 会被 302 掉，静默忽略，登录后 authNonce 变化会再拉一次。
          window.dispatchEvent(new Event(VALIDITY_CHANGED_EVENT));
        }
      })
      .catch(() => {
        if (!cancelled) setStatus("error");
      });
    return () => {
      cancelled = true;
    };
  }, [uid, token]);

  const goLogin = () => {
    navigate("/");
    openLogin();
  };

  const content = (
    <>
              {status === "loading" && (
                <>
                  <h2 style={{ marginBottom: "var(--s-4)" }}>正在认证邮箱…</h2>
                  <p className="muted">请稍候。</p>
                </>
              )}
              {status === "success" && (
                <>
                  <h2 style={{ marginBottom: "var(--s-4)" }}>邮箱认证成功</h2>
                  <p className="muted" style={{ marginBottom: "var(--s-5)" }}>
                    你的邮箱已认证，现在可以登录了。
                  </p>
                  <button className="btn btn-primary btn-block" type="button" onClick={goLogin}>
                    去登录
                  </button>
                </>
              )}
              {status === "error" && (
                <>
                  <h2 style={{ marginBottom: "var(--s-4)" }}>认证失败</h2>
                  <p className="muted" style={{ marginBottom: "var(--s-5)" }}>
                    该认证链接无效或已过期。可以重新发送一封认证邮件。
                  </p>
                  <button
                    className="btn btn-primary btn-block"
                    type="button"
                    onClick={() => navigate("/verify-email-pending")}
                  >
                    重新发送认证邮件
                  </button>
                  <div className="hint center" style={{ marginTop: "var(--s-4)" }}>
                    <a href="#" onClick={(e) => { e.preventDefault(); goLogin(); }}>返回登录</a>
                  </div>
                </>
              )}
    </>
  );

  if (isMobileDevice()) {
    return (
      <MobilePage title="邮箱认证" back="/m">
        <div className="mw-section m-auth" style={{ marginTop: 0 }}>{content}</div>
      </MobilePage>
    );
  }

  return (
    <AppShell>
      <div className="page">
        <div className="container" style={{ maxWidth: 440 }}>
          <div style={{ paddingTop: "var(--s-16)", paddingBottom: "var(--s-16)" }}>
            <div className="card card-pad">{content}</div>
          </div>
        </div>
      </div>
    </AppShell>
  );
}
