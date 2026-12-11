import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import { newsApi } from "../api/news";
import type { NewsListItem } from "../types/news";
import MobileTabBar from "../components/MobileTabBar";
import "../styles/mobile.css";

const plusIcon = (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2.4} strokeLinecap="round" aria-hidden="true">
    <path d="M12 5v14M5 12h14" />
  </svg>
);

function fmtDate(iso: string | null): string {
  if (!iso) return "";
  const d = new Date(iso);
  return `${d.getMonth() + 1}月${d.getDate()}日`;
}

export default function MobileNewsPage() {
  const [items, setItems] = useState<NewsListItem[]>([]);
  const [loaded, setLoaded] = useState(false);
  // 写新闻入口按能力投影出现（news.manage_news），匿名 / 无权限不渲染空按钮。
  const [canPublish, setCanPublish] = useState(false);

  useEffect(() => {
    document.title = "新闻 · 南汇一中传媒社";
    api.me()
      .then((d: any) => setCanPublish(!!d.user?.permissions?.can_manage_news))
      .catch(() => {});
    newsApi
      .list()
      .then((d) => setItems(d.results))
      .catch(() => {})
      .finally(() => setLoaded(true));
  }, []);

  return (
    <div className="m-app">
      <header className="m-topbar">
        <div className="m-brand">新闻</div>
        {canPublish && (
          <Link className="m-topbar-action" to="/m/news/new">
            {plusIcon}
            写新闻
          </Link>
        )}
      </header>

      <div className="m-cards" style={{ marginTop: 14 }}>
        {items.map((n) => (
          <Link key={n.id} to={`/m/news/${n.id}`} className="m-card">
            {n.cover_image_url && (
              <img className="m-card-cover" src={n.cover_thumbnail_url || n.cover_image_url} alt="" width={800} height={500} loading="lazy" />
            )}
            <div className="m-card-title">{n.title}</div>
            {n.summary && <p className="m-card-summary">{n.summary}</p>}
            <div className="m-card-meta">
              <span>{n.author?.nickname || n.author?.username || "—"}</span>
              <span>·</span>
              <span>{fmtDate(n.published_at || n.created_at)}</span>
              <span>·</span>
              <span>{n.views} 阅读</span>
            </div>
          </Link>
        ))}
        {loaded && items.length === 0 && <p className="m-empty">暂无新闻</p>}
      </div>

      <MobileTabBar />
    </div>
  );
}
