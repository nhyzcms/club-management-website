import { useCallback, useEffect, useState } from "react";
import AppShell from "../../components/AppShell";
import { api } from "../../api/client";
import { songApi, type SongDraw } from "../../api/song";
import "../../styles/song.css";

const UNDO_ACTION_NOTES = new Set(["撤销播放", "撤销链接失效", "撤销重抽"]);

/** 今日尚未播完：已播放 / 链接失效之外的状态都仍待处理（含无候选）。 */
function isTodayPending(row: SongDraw): boolean {
  return row.status !== "played" && row.status !== "invalid";
}

/** 只展示与当前状态相关的排期备注；历史撤销 / 停跑已恢复的备注不显示。 */
function visibleDrawNote(row: SongDraw): string {
  const note = (row.note || "").trim();
  if (!note) return "";
  if (UNDO_ACTION_NOTES.has(note)) return "";
  if (note === "今日停跑顺延" && row.status !== "deferred") return "";
  return note;
}

function UpcomingCard({ row }: { row: SongDraw }) {
  return (
    <article className="card card-pad song-broadcast-card song-upcoming-card">
      <div className="song-broadcast-main">
        <div className="song-broadcast-when">
          <span className="badge badge-brand">{row.grade}</span>
          <span className="muted">{row.class_name || "—"}</span>
        </div>
        <h2>{row.song ? row.song.title : "无候选歌曲"}</h2>
        <p className="muted">{row.song ? row.song.artist : "—"}</p>
        <p className="muted">
          {row.status_label}
          {row.song?.platform_label ? ` · ${row.song.platform_label}` : ""}
          {visibleDrawNote(row) ? ` · ${visibleDrawNote(row)}` : ""}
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
  const [draws, setDraws] = useState<SongDraw[]>([]);
  const [nextDay, setNextDay] = useState<{ date: string; draws: SongDraw[] } | null>(null);
  const [hasSeason, setHasSeason] = useState(false);
  const [date, setDate] = useState("");
  const [running, setRunning] = useState(false);
  const [stopped, setStopped] = useState(false);
  const [noCandidate, setNoCandidate] = useState(false);
  const [nextWeekChanged, setNextWeekChanged] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const data = await songApi.broadcastToday();
      setDraws(data.draws);
      setNextDay(data.next_day ?? null);
      setHasSeason(Boolean(data.season));
      setDate(data.date);
      setRunning(data.running);
      setStopped(Boolean(data.stopped));
      setNoCandidate(Boolean(data.no_candidate));
      setNextWeekChanged(Boolean(data.next_week_changed));
    } catch (err: any) {
      setError(err?.message || "加载失败");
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

  async function act(draw: SongDraw, action: "played" | "invalid") {
    const message = action === "played"
      ? "确认这首已经播放？确认后计为该班本轮完成。"
      : "确认链接失效？系统会作废这首，并尝试同班 / 同年级补位。";
    if (!window.confirm(message)) return;
    setLoading(true);
    setError("");
    try {
      await songApi.broadcastAction(draw.id, action);
      setNotice(action === "played" ? "已标记为已播放。" : "已作废，正在补位。");
      await load();
    } catch (err: any) {
      setError(err?.message || "操作失败");
    } finally {
      setLoading(false);
    }
  }

  async function undo(draw: SongDraw, action: "played" | "invalid") {
    const message = action === "played"
      ? "撤销播放标记？成功次数会退回，学生会收到更正通知。"
      : "撤销链接失效？当前补位歌曲会回到待播池，原曲恢复待播。";
    if (!window.confirm(message)) return;
    setLoading(true);
    setError("");
    try {
      if (action === "played") await songApi.undoPlayed(draw.id);
      else await songApi.undoInvalid(draw.id);
      setNotice(action === "played" ? "已撤销播放标记。" : "已撤销链接失效。");
      await load();
    } catch (err: any) {
      setError(err?.message || "操作失败");
    } finally {
      setLoading(false);
    }
  }

  async function stopToday() {
    if (!window.confirm("确认今日停跑？今天所有未播放的歌曲会顺延到下一个跑操日。")) return;
    setLoading(true);
    setError("");
    try {
      const result = await songApi.broadcastStop();
      setNotice(`已停跑，顺延 ${result.count} 首。若是误操作，点「本日继续播放」恢复。`);
      await load();
    } catch (err: any) {
      setError(err?.message || "操作失败");
    } finally {
      setLoading(false);
    }
  }

  async function resumeToday() {
    if (!window.confirm("确认恢复今日播放？会删除停跑记录并重新为今天排一首歌。")) return;
    setLoading(true);
    setError("");
    try {
      const result = await songApi.broadcastResume();
      setNotice(result.count > 0 ? "已恢复今日播放，并重新排期。" : "已恢复今日播放；今天暂时没有可排的歌曲。");
      await load();
    } catch (err: any) {
      setError(err?.message || "操作失败");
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

  return (
    <AppShell>
      <div className="page">
        <div className="page-head">
          <div className="container">
            <div className="page-head-row">
              <div>
                <h1>跑操点歌 · 广播台</h1>
                <p className="section-sub">{date} · 打开链接播放，播完点「已播放」。</p>
              </div>
              <div className="song-broadcast-actions">
                <button className="btn btn-secondary" type="button" onClick={() => void load()} disabled={loading}>
                  刷新
                </button>
                <button className="btn btn-secondary" type="button" onClick={resumeToday} disabled={loading || !stopped}>
                  本日继续播放
                </button>
                <button className="btn btn-danger" type="button" onClick={stopToday} disabled={loading || !running || stopped}>
                  今日停跑，全部顺延
                </button>
              </div>
            </div>
          </div>
        </div>
        <div className="container song-container">
          {error && <div className="song-alert song-alert-error">{error}</div>}
          {notice && <div className="song-alert song-alert-ok">{notice}</div>}
          {!running && <div className="song-alert song-alert-warn">今天不是跑操日，或当前学期未开启。</div>}
          {stopped && (
            <div className="song-alert song-alert-warn">
              今日已停跑。若是误操作，点右上角「本日继续播放」恢复。
            </div>
          )}
          {nextWeekChanged && (
            <div className="song-alert song-alert-warn">
              次周准备歌单已变化：请到管理台重新导出，并补齐离线文件。
            </div>
          )}
          {draws.length === 0 && !stopped && (
            <div className="card card-pad muted">
              {noCandidate
                ? "今天已尝试抽取，确实没有可播歌曲（无候选）。下一次排期再重新判断。"
                : "今天没有排期。"}
            </div>
          )}
          <div className="song-broadcast-list">
            {draws.map((row) => (
              <article className="card card-pad song-broadcast-card" key={row.id}>
                <div className="song-broadcast-main">
                  <div className="song-broadcast-when">
                    <span className="badge badge-brand">{row.grade}</span>
                    <span className="muted">{row.class_name || "—"}</span>
                  </div>
                  <h2>{row.song ? row.song.title : "今天没有可播歌曲"}</h2>
                  <p className="muted">
                    {row.song ? row.song.artist : "无候选歌曲（当天的名额已顺延到下一个有歌的年级）"}
                    {row.song?.student_name ? ` · ${row.song.student_name}` : ""}
                  </p>
                  <p className="muted">
                    {row.status_label}{visibleDrawNote(row) ? ` · ${visibleDrawNote(row)}` : ""}
                  </p>
                </div>
                <div className="song-broadcast-buttons">
                  {row.song && (
                    <a className="btn btn-primary btn-lg" href={row.song.url}
                      target="_blank" rel="noopener noreferrer">打开链接播放</a>
                  )}
                  <button className="btn btn-secondary" type="button" disabled={loading || !row.song || row.status === "played"}
                    onClick={() => act(row, "played")}>已播放</button>
                  <button className="btn btn-ghost" type="button" disabled={loading || !row.song || row.status === "played"}
                    onClick={() => act(row, "invalid")}>链接失效，换下一首</button>
                  {row.can_undo_played && (
                    <button className="btn btn-ghost" type="button" disabled={loading}
                      onClick={() => void undo(row, "played")}>撤销播放</button>
                  )}
                  {row.undo_action === "invalid" && (
                    <button className="btn btn-ghost" type="button" disabled={loading}
                      onClick={() => void undo(row, "invalid")}>撤销失效</button>
                  )}
                </div>
              </article>
            ))}
          </div>

          {(hasSeason || nextDay || draws.some(isTodayPending)) && (
            <section className="song-upcoming">
              <h3 className="song-upcoming-heading">待播放曲目</h3>
              {draws.some(isTodayPending) && (
                <div className="song-upcoming-group">
                  <h4 className="song-upcoming-sub">今日剩余（{draws.filter(isTodayPending).length}）</h4>
                  <div className="song-broadcast-list">
                    {draws.filter(isTodayPending).map((row) => (
                      <UpcomingCard row={row} key={`today-${row.id}`} />
                    ))}
                  </div>
                </div>
              )}
              <div className="song-upcoming-group">
                <h4 className="song-upcoming-sub">
                  下一跑操日
                  {nextDay && <span className="song-upcoming-date">{nextDay.date}</span>}
                </h4>
                {nextDay === null ? (
                  <div className="card card-pad muted">本学期已没有后续跑操日。</div>
                ) : nextDay.draws.length === 0 ? (
                  <div className="card card-pad muted">待抽取：当天首次打开时才生成排期。</div>
                ) : (
                  <div className="song-broadcast-list">
                    {nextDay.draws.map((row) => (
                      <UpcomingCard row={row} key={`next-${row.id}`} />
                    ))}
                  </div>
                )}
              </div>
            </section>
          )}
        </div>
      </div>
    </AppShell>
  );
}
