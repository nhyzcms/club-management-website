import { useCallback, useEffect, useState } from "react";
import AppShell from "../../components/AppShell";
import { api } from "../../api/client";
import { songApi, type SongBroadcastQueue, type SongQueueItem } from "../../api/song";
import "../../styles/song.css";
import { errMessage } from "../../utils/errors";

function QueueMeta({ row }: { row: SongQueueItem }) {
  return (
    <div className="song-broadcast-when">
      <span className="badge badge-brand">#{row.position}</span>
      <span className="badge badge-brand">{row.grade}</span>
      <span className="muted">{row.class_name || "—"}</span>
    </div>
  );
}

function UpcomingCard({ row }: { row: SongQueueItem }) {
  return (
    <article className="card card-pad song-broadcast-card song-upcoming-card">
      <div className="song-broadcast-main">
        <QueueMeta row={row} />
        <h2>{row.song ? row.song.title : "无歌曲"}</h2>
        <p className="muted">{row.song ? row.song.artist : "—"}</p>
        <p className="muted">
          {row.status_label}
          {row.song?.platform_label ? ` · ${row.song.platform_label}` : ""}
          {row.note ? ` · ${row.note}` : ""}
        </p>
      </div>
      {row.song && (
        <div className="song-broadcast-buttons">
          <a className="btn btn-primary" href={row.song.url}
            target="_blank" rel="noopener noreferrer">打开链接播放</a>
        </div>
      )}
    </article>
  );
}

export default function SongBroadcastPage() {
  const [allowed, setAllowed] = useState<boolean | null>(null);
  const [state, setState] = useState<SongBroadcastQueue | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      setState(await songApi.broadcastQueue());
    } catch (err) {
      setError(errMessage(err, "加载失败"));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    api.me().then((me: any) => {
      const perms = me?.user?.permissions || me?.permissions || {};
      setAllowed(Boolean(perms.can_broadcast_songrequest || perms.can_manage_songrequest));
    }).catch(() => setAllowed(false));
  }, []);

  useEffect(() => { if (allowed) void load(); }, [allowed, load]);

  async function act(row: SongQueueItem, action: "played" | "invalid") {
    const message = action === "played"
      ? "确认这首已经播放？确认后会记入本周周报。"
      : "确认链接失效？系统会作废这首，并在同位置同年级补位一首。";
    if (!window.confirm(message)) return;
    setLoading(true);
    setError("");
    try {
      await songApi.broadcastQueueAction(row.id, action);
      setNotice(action === "played" ? "已标记为已播放。" : "已作废，已尝试原位补位。");
      await load();
    } catch (err) {
      setError(errMessage(err, "操作失败"));
    } finally {
      setLoading(false);
    }
  }

  async function undo(row: SongQueueItem, action: "played" | "invalid") {
    const message = action === "played"
      ? "撤销播放标记？成功次数会退回，学生会收到更正通知。"
      : "撤销链接失效？补位歌曲会回到待播池，原曲恢复待播。";
    if (!window.confirm(message)) return;
    setLoading(true);
    setError("");
    try {
      await songApi.broadcastQueueUndo(row.id, action);
      setNotice(action === "played" ? "已撤销播放标记。" : "已撤销链接失效。");
      await load();
    } catch (err) {
      setError(errMessage(err, "操作失败"));
    } finally {
      setLoading(false);
    }
  }

  if (allowed === null) {
    return <AppShell><div className="container song-loading">正在检查权限…</div></AppShell>;
  }
  if (!allowed) {
    return (
      <AppShell>
        <div className="container song-container">
          <div className="card card-pad song-empty">
            <h2>没有广播台权限</h2>
            <p className="muted">请联系网站管理组，把你的账号加入「点歌广播室」组。</p>
          </div>
        </div>
      </AppShell>
    );
  }

  const queue = state?.queue ?? [];
  const head = queue[0] ?? null;
  const rest = queue.slice(1);
  const playedToday = state?.played_today ?? [];
  const recentInvalid = state?.recent_invalid ?? [];

  return (
    <AppShell>
      <div className="page">
        <div className="page-head">
          <div className="container">
            <div className="page-head-row">
              <div>
                <h1>跑操点歌 · 广播台</h1>
                <p className="section-sub">
                  {state?.date || ""} · 打开链接播放队首歌曲，播完点「已播放」。
                </p>
              </div>
              <div className="song-broadcast-actions">
                <button className="btn btn-secondary" type="button" onClick={() => void load()} disabled={loading}>
                  刷新
                </button>
              </div>
            </div>
          </div>
        </div>
        <div className="container song-container">
          {error && <div className="song-alert song-alert-error">{error}</div>}
          {notice && <div className="song-alert song-alert-ok">{notice}</div>}
          {state && !state.running && (
            <div className="song-alert song-alert-warn">今天不是跑操日，或当前学期未开启。</div>
          )}
          {state?.export_changed && (
            <div className="song-alert song-alert-warn">
              待播歌单已变化：请到管理台重新导出，并补齐离线文件。
            </div>
          )}

          {head === null ? (
            <div className="card card-pad muted">
              待播队列为空。请到管理台「待播队列」补满，或等待新的投稿通过审核。
            </div>
          ) : (
            <article className="card card-pad song-broadcast-card" key={head.id}>
              <div className="song-broadcast-main">
                <QueueMeta row={head} />
                <h2>{head.song ? head.song.title : "无歌曲"}</h2>
                <p className="muted">
                  {head.song ? head.song.artist : ""}
                  {head.song?.student_name ? ` · ${head.song.student_name}` : ""}
                </p>
                <p className="muted">{head.status_label}</p>
              </div>
              <div className="song-broadcast-buttons">
                {head.song && (
                  <a className="btn btn-primary btn-lg" href={head.song.url}
                    target="_blank" rel="noopener noreferrer">打开链接播放</a>
                )}
                <button className="btn btn-secondary" type="button" disabled={loading || !head.song}
                  onClick={() => act(head, "played")}>已播放</button>
                <button className="btn btn-ghost" type="button" disabled={loading || !head.song}
                  onClick={() => act(head, "invalid")}>链接失效，换下一首</button>
              </div>
            </article>
          )}

          {rest.length > 0 && (
            <section className="song-upcoming">
              <h3 className="song-upcoming-heading">接下来（{rest.length}）</h3>
              <div className="song-broadcast-list">
                {rest.map((row) => (
                  <UpcomingCard row={row} key={row.id} />
                ))}
              </div>
            </section>
          )}

          {playedToday.length > 0 && (
            <section className="song-upcoming">
              <h3 className="song-upcoming-heading">今日已播（{playedToday.length}）</h3>
              <div className="song-broadcast-list">
                {playedToday.map((row) => (
                  <article className="card card-pad song-broadcast-card" key={`played-${row.id}`}>
                    <div className="song-broadcast-main">
                      <QueueMeta row={row} />
                      <h2>{row.song ? row.song.title : "无歌曲"}</h2>
                      <p className="muted">
                        {row.song ? row.song.artist : ""}
                        {row.song?.student_name ? ` · ${row.song.student_name}` : ""}
                      </p>
                      <p className="muted">
                        {row.status_label}
                        {row.played_at ? ` · ${new Date(row.played_at).toLocaleTimeString("zh-CN")}` : ""}
                      </p>
                    </div>
                    <div className="song-broadcast-buttons">
                      {row.can_undo_played && (
                        <button className="btn btn-ghost" type="button" disabled={loading}
                          onClick={() => void undo(row, "played")}>撤销播放</button>
                      )}
                    </div>
                  </article>
                ))}
              </div>
            </section>
          )}

          {recentInvalid.length > 0 && (
            <section className="song-upcoming">
              <h3 className="song-upcoming-heading">最近链接失效</h3>
              <div className="song-broadcast-list">
                {recentInvalid.map((row) => (
                  <article className="card card-pad song-broadcast-card" key={`invalid-${row.id}`}>
                    <div className="song-broadcast-main">
                      <QueueMeta row={row} />
                      <h2>{row.song ? row.song.title : "无歌曲"}</h2>
                      <p className="muted">
                        {row.status_label}
                        {row.note ? ` · ${row.note}` : ""}
                      </p>
                    </div>
                    <div className="song-broadcast-buttons">
                      {row.can_undo_invalid && (
                        <button className="btn btn-ghost" type="button" disabled={loading}
                          onClick={() => void undo(row, "invalid")}>撤销失效</button>
                      )}
                    </div>
                  </article>
                ))}
              </div>
            </section>
          )}
        </div>
      </div>
    </AppShell>
  );
}
