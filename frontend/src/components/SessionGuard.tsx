import { useEffect, useState, ReactNode } from "react";

import { setSupersedeHandler, SupersedeTakeover } from "../api/shared";
import { startMessagingSocket, stopMessagingSocket } from "../api/messagingSocket";
import SessionSupersedeModal from "./SessionSupersedeModal";
import { useLoginModal } from "./LoginModalProvider";

// 前台保留 15s 心跳，返回前台时立即检查会话。
const POLL_INTERVAL_MS = 15000;

export default function SessionGuard({ children }: { children: ReactNode }) {
  const [takeover, setTakeover] = useState<SupersedeTakeover | null>(null);
  const [revokedReason, setRevokedReason] = useState<string | undefined>(undefined);
  const { openLogin, loadSession } = useLoginModal();

  useEffect(() => {
    let stopped = false;
    let timer: number | undefined;

    function pause() {
      window.clearInterval(timer);
      timer = undefined;
    }

    function stop() {
      stopped = true;
      pause();
      stopMessagingSocket();
    }

    function check() {
      if (stopped || document.hidden) return;
      loadSession({ refresh: true }).then((session) => {
        if (!stopped && session.user?.id) startMessagingSocket();
      }).catch((error) => {
        if (error?.status === 401) stop();
      });
    }

    function resume() {
      if (stopped || document.hidden || timer !== undefined) return;
      timer = window.setInterval(check, POLL_INTERVAL_MS);
    }

    function onVisibilityChange() {
      if (document.hidden) {
        pause();
      } else {
        check();
        resume();
      }
    }

    setSupersedeHandler((result) => {
      stop();
      setTakeover((prev) => prev ?? result.takeover);
      setRevokedReason((prev) => prev ?? result.revokedReason);
    });
    document.addEventListener("visibilitychange", onVisibilityChange);
    // loadSession 随登录态变化重建，只合并同一会话版本内的并发请求。
    check();
    resume();

    return () => {
      stop();
      document.removeEventListener("visibilitychange", onVisibilityChange);
      setSupersedeHandler(null);
    };
  }, [loadSession]);

  function handleConfirm() {
    setTakeover(null);
    setRevokedReason(undefined);
    openLogin();
  }

  return (
    <>
      {children}
      <SessionSupersedeModal
        takeover={takeover}
        revokedReason={revokedReason}
        onConfirm={handleConfirm}
      />
    </>
  );
}
