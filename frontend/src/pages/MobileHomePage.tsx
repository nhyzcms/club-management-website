import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { newsApi } from "../api/news";
import { activityApi } from "../api/activities";
import type { NewsListItem } from "../types/news";
import type { ActivityListItem } from "../types/activities";
import { ACTIVITY_TYPE_META, ACTIVITY_STATUS_LABELS } from "../types/activities";
import MobileTabBar from "../components/MobileTabBar";
import ThemeToggle from "../components/ThemeToggle";
import { isAppShell } from "../utils/device";
import { formatUnreadCount, useUnreadCounts } from "../api/unreadBadges";
import "../styles/mobile.css";

const stroke = { fill: "none", stroke: "currentColor", strokeWidth: 2, strokeLinecap: "round" as const, strokeLinejoin: "round" as const };

function fmtDate(iso: string | null): string {
  if (!iso) return "";
  const d = new Date(iso);
  return `${d.getMonth() + 1}月${d.getDate()}日`;
}

/** 手机版首页（/m）：移动优先布局——顶栏 + hero + 快捷入口 + 动态卡片流 + 底部 tab。 */
export default function MobileHomePage() {
  const [news, setNews] = useState<NewsListItem[]>([]);
  const [activities, setActivities] = useState<ActivityListItem[]>([]);
  // 未读角标（2026-10-17）：手机版没有桌面顶栏的徽标，首页必须自己给出「去消息」的引导。
  const counts = useUnreadCounts();
  const total = counts.signedIn ? counts.dm + counts.notif : 0;
  const unreadTarget = counts.dm > 0 ? "/messages" : "/notifications";

  useEffect(() => {
    document.title = "南汇一中 · 传媒社";
    newsApi.list().then((d) => setNews(d.results.slice(0, 3))).catch(() => {});
    activityApi.list().then((d) => setActivities(d.results.slice(0, 3))).catch(() => {});
  }, []);

  return (
    <div className="m-app">
      <header className="m-topbar">
        <div className="m-brand">
          <img src="/static/favicon.ico" alt="" width={26} height={26} />
          南汇一中 · 传媒社
        </div>
        <div className="m-topbar-actions">
          <ThemeToggle />
          {counts.signedIn && (
            <Link
              className="m-topbar-bell"
              to={unreadTarget}
              aria-label={total > 0 ? `消息，${total} 条未读` : "消息"}
            >
              <svg viewBox="0 0 24 24" {...stroke}>
                <path d="M18 8a6 6 0 1 0-12 0c0 7-3 9-3 9h18s-3-2-3-9" />
                <path d="M13.7 21a2 2 0 0 1-3.4 0" />
              </svg>
              {total > 0 && <span className="m-dot tnum">{formatUnreadCount(total)}</span>}
            </Link>
          )}
          <Link className="m-topbar-user" to="/m/me">我的</Link>
        </div>
      </header>

      <section className="m-hero">
        <h1>
          用镜头记录青春<br />
          <span className="accent">以创新展望未来</span>
        </h1>
        <p>校园影像与新媒体作品的策展窗口</p>
      </section>

      {total > 0 && (
        <Link className="m-notice-strip" to={unreadTarget}>
          <span className="m-notice-strip-text">
            {counts.dm > 0 && <>{counts.dm} 条未读私信</>}
            {counts.dm > 0 && counts.notif > 0 && " · "}
            {counts.notif > 0 && <>{counts.notif} 条未读通知</>}
          </span>
          <span className="m-notice-strip-go">去看看</span>
        </Link>
      )}

      <div className="m-grid">
        {/* 活动（activities app）：众议 / 征集 / 展示 / 调研。 */}
        <Link to="/m/activity" className="m-grid-item">
          <svg viewBox="0 0 24 24" {...stroke}><rect x="3" y="5" width="18" height="16" rx="2" /><path d="M8 3v4M16 3v4M3 10h18" /></svg>
          <span>活动</span>
        </Link>
        <Link to="/m/news" className="m-grid-item">
          <svg viewBox="0 0 24 24" {...stroke}><path d="M4 5h13v14H4z" /><path d="M17 8h3v9a2 2 0 0 1-2 2H4" /><path d="M7 9h7M7 12h7M7 15h4" /></svg>
          <span>新闻</span>
        </Link>
        <Link to="/m/tutorials" className="m-grid-item">
          <svg viewBox="0 0 24 24" {...stroke}><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20" /><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z" /></svg>
          <span>教程</span>
        </Link>
        <Link to="/m/join" className="m-grid-item">
          <svg viewBox="0 0 24 24" {...stroke}><circle cx="9" cy="8" r="4" /><path d="M2 21c0-4 3.1-6 7-6s7 2 7 6" /><path d="M19 8v6M16 11h6" /></svg>
          <span>加入</span>
        </Link>
        {/* 社员查询 / 扫码核验（/v）：无需登录也能用，额度按身份分档（服务端判定）。 */}
        <Link to="/v" className="m-grid-item">
          <svg viewBox="0 0 24 24" {...stroke}><circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" /></svg>
          <span>查询</span>
        </Link>
        {/* 明信片互寄：重大活动，放到下方「重大活动」分组。 */}
        {/* 工作入口（2026-10-18）：登录后直达任务与待办；未登录不显示，避免点了弹登录 */}
        {counts.signedIn && (
          <Link to="/m/tasks" className="m-grid-item">
            <svg viewBox="0 0 24 24" {...stroke}><path d="M9 5h10M9 12h10M9 19h10" /><path d="M4 5h.01M4 12h.01M4 19h.01" /></svg>
            <span>任务</span>
          </Link>
        )}
        {counts.signedIn && (
          <Link to="/m/inbox" className="m-grid-item">
            <svg viewBox="0 0 24 24" {...stroke}><path d="M4 4h16v16H4z" /><path d="m8 12 3 3 5-6" /></svg>
            <span>待办</span>
          </Link>
        )}
      </div>

      <div className="m-section-h">
        <h2>重大活动</h2>
      </div>
      <div className="m-grid">
        {/* 明信片互寄（/#/postcard 独立页）：浏览器新标签页打开；
            App 壳没有标签页，交回 Link 走同窗口路由跳转。 */}
        <Link
          to="/postcard"
          className="m-grid-item"
          onClick={(e) => {
            if (isAppShell()) return;
            e.preventDefault();
            window.open("/#/postcard", "_blank", "noopener");
          }}
        >
          <svg viewBox="0 0 24 24" {...stroke}><path d="M3 9l9-6 9 6v11a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z" /><path d="m3 9 9 6 9-6" /></svg>
          <span>明信片</span>
        </Link>
        {/* 跑操点歌（/#/song）：SongPage 自带手机壳（返回 /m），同窗口进入即可。 */}
        <Link to="/song" className="m-grid-item">
          <svg viewBox="0 0 24 24" {...stroke}><path d="M9 18V5l12-2v13" /><circle cx="6" cy="18" r="3" /><circle cx="18" cy="16" r="3" /></svg>
          <span>跑操点歌</span>
        </Link>
      </div>

      <div className="m-section-h">
        <h2>最新动态</h2>
        <Link to="/m/news">更多</Link>
      </div>
      <div className="m-cards">
        {news.map((n) => (
          <Link key={`n${n.id}`} to={`/m/news/${n.id}`} className="m-card">
            {n.cover_image_url && (
              <img
                className="m-card-cover"
                src={n.cover_thumbnail_url || n.cover_image_url}
                alt=""
                width={800}
                height={500}
                loading="lazy"
              />
            )}
            <div className="m-card-title">{n.title}</div>
            <div className="m-card-meta">
              <span>{n.author?.nickname || n.author?.username || "传媒社"}</span>
              <span>·</span>
              <span>{fmtDate(n.published_at || n.created_at)}</span>
            </div>
          </Link>
        ))}
        {activities.map((a) => (
          <Link key={`a${a.id}`} to={`/m/activity/${a.id}`} className="m-card">
            <div className="m-card-title">{a.title}</div>
            <div className="m-card-meta">
              <span className="m-badge">{ACTIVITY_TYPE_META[a.type]?.emoji} {ACTIVITY_TYPE_META[a.type]?.label}</span>
              <span>{ACTIVITY_STATUS_LABELS[a.status]}</span>
            </div>
          </Link>
        ))}
        {news.length === 0 && activities.length === 0 && (
          <p className="m-empty">暂无动态</p>
        )}
      </div>

      <MobileTabBar />
    </div>
  );
}
