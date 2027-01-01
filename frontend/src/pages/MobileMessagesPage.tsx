import { useCallback, useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { messagingApi } from "../api/messaging";
import { onMessagingEvent, onMessagingOpen } from "../api/messagingSocket";
import { api } from "../api/client";
import { useSitePolicy } from "../api/sitePolicy";
import type { Conversation } from "../types/messaging";
import type { TaskUser } from "../types/tasks";
import Avatar from "../components/Avatar";
import MobilePage from "../components/MobilePage";
import UserSearchSelect, { type SelectUser } from "../components/UserSearchSelect";
import "../styles/mobile-work.css";
import { errMessage } from "../utils/errors";

/**
 * 手机版私信列表（/#/m/messages）。
 *
 * 桌面是「左列表 + 右线程」两栏，手机上改成卡片列表 + 点进 /m/messages/:id；
 * 分页同样是「加载更多」追加。数据层与桌面一致（listConversations），
 * 实时刷新走同一套 messagingSocket 事件。
 */

function preview(conv: Conversation): string {
  const last = conv.last_message;
  if (!last) return "暂无消息";
  if (last.retracted_at) return "该消息已撤回";
  return last.content?.slice(0, 40) || "暂无消息";
}

export default function MobileMessagesPage() {
  const navigate = useNavigate();
  const policy = useSitePolicy();
  const [user, setUser] = useState<TaskUser | null>(null);
  const [verified, setVerified] = useState(false);
  const [items, setItems] = useState<Conversation[] | null>(null);
  const [page, setPage] = useState(1);
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [composing, setComposing] = useState(false);
  const [starting, setStarting] = useState(false);
  const [startError, setStartError] = useState("");

  useEffect(() => {
    document.title = "私信 · 南汇一中传媒社";
  }, []);

  useEffect(() => {
    api.me()
      .then((d) => {
        setUser({ ...d.user, avatar: d.profile.avatar, nickname: d.profile.nickname });
        setVerified(!!d.profile?.is_verified);
      })
      .catch(() => {});
  }, []);

  const load = useCallback(async (nextPage: number, replace: boolean) => {
    setLoading(true);
    try {
      const data = await messagingApi.listConversations({ page: String(nextPage) });
      setItems((prev) => (replace || !prev ? data.results : [...prev, ...data.results]));
      setHasMore(!!data.next);
      setPage(nextPage);
      setError("");
    } catch (e) {
      setError(errMessage(e, "加载失败"));
      if (replace) setItems([]);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load(1, true);
  }, [load]);

  useEffect(() => {
    const refresh = () => void load(1, true);
    const offOpen = onMessagingOpen(refresh);
    const offEv = onMessagingEvent((ev) => {
      if (ev.event === "dm" || ev.event === "unread") refresh();
    });
    return () => {
      offOpen();
      offEv();
    };
  }, [load]);

  const convTitle = (conv: Conversation): string => {
    const other = conv.participants.find((p) => p.id !== user?.id);
    return other?.nickname || other?.username || conv.title || "私人会话";
  };
  const convOther = (conv: Conversation) => conv.participants.find((p) => p.id !== user?.id) || null;

  const startWith = async (u: SelectUser) => {
    if (starting) return;
    setStarting(true);
    setStartError("");
    try {
      const conv = await messagingApi.startPrivate(u.id);
      setComposing(false);
      navigate(`/m/messages/${conv.id}`);
    } catch (e) {
      setStartError(errMessage(e, "无法发起私信"));
    } finally {
      setStarting(false);
    }
  };

  if (!policy.dms_enabled) {
    return (
      <MobilePage title="私信" back="/m/me">
        <div className="mw-section" style={{ marginTop: 0 }}>
          <p className="mw-hint" style={{ margin: 0 }}>私信功能已关闭。管理员已在站点策略中关闭私信功能。</p>
        </div>
      </MobilePage>
    );
  }

  return (
    <MobilePage
      title="私信"
      back="/m/me"
      actions={
        <button
          type="button"
          className="mw-link"
          onClick={() => {
            setComposing((v) => !v);
            setStartError("");
          }}
        >
          {composing ? "取消" : "写私信"}
        </button>
      }
    >
      {composing && (
        <div className="mw-section" style={{ marginTop: 0 }}>
          {verified ? (
            <UserSearchSelect
              selected={[]}
              single
              excludeIds={user ? [user.id] : []}
              placeholder={starting ? "正在打开…" : "搜索用户发起私信…"}
              onChange={(users) => {
                if (users[0]) void startWith(users[0]);
              }}
            />
          ) : (
            <p className="mw-hint" style={{ margin: 0 }}>认证后才能发私信</p>
          )}
          {startError && <p className="mw-alert" style={{ marginBottom: 0 }}>{startError}</p>}
        </div>
      )}

      {error && <div className="mw-alert">{error}</div>}

      {items !== null && items.length === 0 && !loading ? (
        <div className="mw-section" style={{ marginTop: 0 }}>
          <p className="mw-hint" style={{ margin: 0 }}>暂无私信。</p>
        </div>
      ) : (
        (items || []).map((conv) => {
          const other = convOther(conv);
          return (
            <button
              key={conv.id}
              type="button"
              className={"mw-card" + (conv.unread_count > 0 ? " is-unread" : "")}
              onClick={() => navigate(`/m/messages/${conv.id}`)}
            >
              <div className="m-msg-row">
                {other && <Avatar user={other} size="md" />}
                <span className="m-msg-row-main">
                  <span className="mw-card-title">{convTitle(conv)}</span>
                  <span className="m-msg-preview">{preview(conv)}</span>
                </span>
                {conv.unread_count > 0 && <span className="m-msg-badge">{conv.unread_count}</span>}
              </div>
            </button>
          );
        })
      )}

      {hasMore && (
        <button
          type="button"
          className="mw-more"
          disabled={loading}
          onClick={() => void load(page + 1, false)}
        >
          {loading ? "加载中…" : "加载更多"}
        </button>
      )}
    </MobilePage>
  );
}
