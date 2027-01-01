import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api } from "../api/client";
import { messagingApi } from "../api/messaging";
import type { Conversation } from "../types/messaging";
import type { TaskUser } from "../types/tasks";
import MessageThread from "../components/MessageThread";
import MobilePage from "../components/MobilePage";
import "../styles/messages.css";
import "../styles/mobile-work.css";
import { errMessage } from "../utils/errors";

/**
 * 手机版私信会话（/#/m/messages/:id）。
 *
 * 消息线程直接复用桌面 `MessageThread`（发送 / 撤回 / 倒序分页 / WS 推送），
 * 只把外壳换成 MobilePage 并隐藏底部 tab 栏 —— 输入框贴在视口底部，
 * 滚动区是 .msg-bubbles（见 mobile-work.css 的 .m-msg-chat 段）。
 */
export default function MobileMessageThreadPage() {
  const { id } = useParams<{ id: string }>();
  const [conv, setConv] = useState<Conversation | null>(null);
  const [user, setUser] = useState<TaskUser | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    api.me()
      .then((d) => setUser({ ...d.user, avatar: d.profile.avatar, nickname: d.profile.nickname }))
      .catch(() => {});
  }, []);

  useEffect(() => {
    if (!id) return;
    setError("");
    messagingApi.getConversation(Number(id))
      .then(setConv)
      .catch((e) => setError(errMessage(e, "加载失败")));
  }, [id]);

  const other = conv?.participants.find((p) => p.id !== user?.id) || null;
  const title = other?.nickname || other?.username || conv?.title || "私信";
  const peerDeleted = !!other?.is_deleted;

  return (
    <MobilePage
      title={title}
      back="/m/messages"
      tabBar={false}
      className="m-msg-chat"
      actions={other ? <Link className="mw-link" to={`/u/${other.id}`}>资料</Link> : undefined}
    >
      {error && <div className="mw-alert">{error}</div>}
      {!conv || !user ? (
        <p className="mw-hint">加载中…</p>
      ) : (
        <MessageThread conversationId={conv.id} currentUser={user} peerDeleted={peerDeleted} />
      )}
    </MobilePage>
  );
}
