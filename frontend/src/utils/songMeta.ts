/**
 * 跑操点歌 · 客户端元数据处理（链接识别 / 归一化 / 查重）。
 *
 * 与后端 `events/modules/songrequest/links.py` 的归一化规则逐条对齐：
 * 平台从链接识别；歌名去掉 (Live)/(Remix) 等版本后缀与标点；演唱者按分隔符
 * 拆开、去重、排序。后端仍会兜底复核，这里只负责「提交前就知道结果」。
 *
 * 平台元数据（歌名/歌手）抓取在后端做：网易云 / QQ 的网页端接口没有 CORS 头，
 * 浏览器直连必被拦；前端拿到快照后只做展示、比对与一键回填。
 */

export type SongPlatform = "netease" | "qq" | "kugou";

export interface ParsedSongLink {
  platform: SongPlatform;
  platformLabel: string;
  trackId: string;
  urlKey: string;
  canonicalUrl: string;
}

export type SongLinkResult =
  | { ok: true; link: ParsedSongLink }
  | { ok: false; error: string };

export interface KnownTrack {
  title: string;
  artist: string;
  url_key: string;
  status: string;
  played_at: string | null;
}

const PLATFORM_LABELS: Record<SongPlatform, string> = {
  netease: "网易云音乐",
  qq: "QQ 音乐",
  kugou: "酷狗音乐",
};

const PLATFORM_HOSTS: Record<SongPlatform, string[]> = {
  netease: ["music.163.com", "y.music.163.com", "m.music.163.com"],
  qq: ["y.qq.com", "i.y.qq.com"],
  kugou: ["www.kugou.com", "m.kugou.com", "kugou.com"],
};

const BAD_PATH_WORDS = [
  "playlist", "toplist", "discover", "rank", "radio", "dj", "video", "mv",
  "album", "artist", "search", "user", "download", "live",
];

const BAD_HOSTS = [
  "douyin.com", "iesdouyin.com", "kuaishou.com", "bilibili.com", "b23.tv",
  "weibo.com", "xiaohongshu.com", "youtube.com", "youtu.be",
];

const NETEASE_ID_RE = /^\d{1,20}$/;
const QQ_MID_RE = /^[0-9A-Za-z]{8,24}$/;
const KUGOU_HASH_RE = /^[0-9A-Fa-f]{16,64}$/;
const KUGOU_MIX_RE = /^\d{1,20}$/;

function hostOk(host: string, platform: SongPlatform): boolean {
  const clean = (host || "").toLowerCase().split(":")[0];
  return PLATFORM_HOSTS[platform].some(
    (item) => clean === item || clean.endsWith(`.${item}`),
  );
}

function pathOk(path: string): boolean {
  const low = (path || "").toLowerCase();
  return !BAD_PATH_WORDS.some((word) => low.includes(`/${word}`) || low.startsWith(word));
}

function parseNetease(url: URL): ParsedSongLink | "" {
  if (!hostOk(url.hostname, "netease")) return "";
  const fragment = url.hash || "";
  const [fragPath, fragQuery] = fragment.replace(/^#/, "").split("?");
  const combinedPath = `${url.pathname} ${fragPath}`.toLowerCase();
  if (!combinedPath.includes("/song")) {
    return "";
  }
  const candidates: string[] = [];
  url.searchParams.getAll("id").forEach((value) => candidates.push(value));
  if (fragQuery) {
    new URLSearchParams(fragQuery).getAll("id").forEach((value) => candidates.push(value));
  }
  if (candidates.length === 0) {
    const match = combinedPath.match(/\/song\/(\d{1,20})/);
    if (match) candidates.push(match[1]);
  }
  const trackId = candidates.find((value) => NETEASE_ID_RE.test(value || "")) || "";
  if (!trackId) return "";
  return {
    platform: "netease",
    platformLabel: PLATFORM_LABELS.netease,
    trackId,
    urlKey: `netease:${trackId}`,
    canonicalUrl: `https://music.163.com/song?id=${trackId}`,
  };
}

function parseQq(url: URL): ParsedSongLink | "" {
  if (!hostOk(url.hostname, "qq")) return "";
  let trackId = "";
  const detail = url.pathname.match(/\/songDetail\/([0-9A-Za-z]{8,24})/);
  if (detail) trackId = detail[1];
  if (!trackId) {
    const song = url.pathname.match(/\/song\/([0-9A-Za-z]{8,24})(?:\.html)?/);
    if (song) trackId = song[1];
  }
  if (!trackId) {
    const candidates = [
      ...url.searchParams.getAll("songmid"),
      ...url.searchParams.getAll("songMid"),
    ];
    trackId = candidates.find((value) => QQ_MID_RE.test(value || "")) || "";
  }
  if (!trackId) return "";
  return {
    platform: "qq",
    platformLabel: PLATFORM_LABELS.qq,
    trackId,
    urlKey: `qq:${trackId}`,
    canonicalUrl: `https://y.qq.com/n/ryqq/songDetail/${trackId}`,
  };
}

function parseKugou(url: URL): ParsedSongLink | "" {
  if (!hostOk(url.hostname, "kugou")) return "";
  let trackId = "";
  const mixsong = url.pathname.match(/\/mixsong\/([0-9A-Fa-f]{16,64})\.html/);
  if (mixsong) trackId = mixsong[1];
  if (!trackId) {
    trackId = url.searchParams.getAll("hash").find((value) => KUGOU_HASH_RE.test(value || "")) || "";
  }
  if (!trackId) {
    trackId = url.searchParams.getAll("mixsongid").find((value) => KUGOU_MIX_RE.test(value || "")) || "";
  }
  if (!trackId) {
    const match = url.pathname.match(/\/mixsong\/(\d{1,20})/);
    if (match) trackId = match[1];
  }
  if (!trackId) return "";
  return {
    platform: "kugou",
    platformLabel: PLATFORM_LABELS.kugou,
    trackId,
    urlKey: `kugou:${trackId}`,
    canonicalUrl: `https://www.kugou.com/mixsong/${trackId}.html`,
  };
}

/** 识别单曲链接；不合格时返回可直接展示的中文原因（与后端文案一致）。 */
export function detectSongLink(raw: string): SongLinkResult {
  const text = (raw || "").trim();
  if (!text) return { ok: false, error: "请填写单曲链接" };
  if (text.length > 500) return { ok: false, error: "链接过长（最多 500 字符）" };

  let url: URL;
  try {
    url = new URL(text);
  } catch {
    return { ok: false, error: "链接必须以 http:// 或 https:// 开头" };
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    return { ok: false, error: "链接必须以 http:// 或 https:// 开头" };
  }
  const host = (url.hostname || "").toLowerCase();
  if (BAD_HOSTS.some((bad) => host === bad || host.endsWith(`.${bad}`))) {
    return { ok: false, error: "不接受短视频 / 社交平台链接，请使用音乐平台的单曲页" };
  }
  if (!pathOk(url.pathname || "")) {
    return { ok: false, error: "这是歌单 / 榜单 / 视频页，请粘贴「单曲」页面链接" };
  }
  if (url.pathname.includes("fcgi-bin") || url.searchParams.has("__")) {
    return { ok: false, error: "QQ 音乐短链无法识别曲目，请打开歌曲页后复制浏览器地址栏的完整链接" };
  }

  const parsed = parseNetease(url) || parseQq(url) || parseKugou(url);
  if (!parsed) {
    return {
      ok: false,
      error: "只接受网易云音乐、QQ 音乐、酷狗音乐的单曲链接",
    };
  }
  return { ok: true, link: parsed };
}

function baseText(text: string): string {
  return (text || "").normalize("NFKC").trim().toLowerCase();
}

const SUFFIX_RE =
  /\s*[\(（\[【]\s*(live|remix|伴奏|纯音乐|cover|翻唱|dj版?|现场版?|instrumental)\s*[\)）\]】]\s*$/i;
const PUNCT_RE = /[\s\-_·•・,，.。!！?？:：;；'"“”‘’()（）\[\]【】<>《》/\\|+&＆]+/g;

/** 歌名归一化：用于同曲去重（不是展示）。 */
export function normalizeTitle(title: string): string {
  let text = baseText(title);
  for (let index = 0; index < 3; index += 1) {
    const next = text.replace(SUFFIX_RE, "");
    if (next === text) break;
    text = next;
  }
  return text.replace(PUNCT_RE, "").slice(0, 120);
}

/** 演唱者归一化：多歌手拆分排序后拼接，消除「A/B」与「B、A」的差异。 */
export function normalizeArtist(artist: string): string {
  const text = baseText(artist).replace(/\b(feat|ft)\.?\b/g, "/");
  const parts = text
    .split(/[/、,，&＆;；]+/)
    .map((part) => part.replace(PUNCT_RE, ""))
    .filter(Boolean);
  const unique = Array.from(new Set(parts)).sort();
  return unique.join("/").slice(0, 120);
}

const ACTIVE_STATUSES = new Set(["ai_pending", "manual_pending", "approved", "scheduled"]);
const RECENT_DAYS = 30;

/**
 * 提交前查重：与后端 `services._duplicate_reason` 同口径。
 * 返回空串表示没有重复；非空是可直接展示的中文原因。
 */
export function duplicateReason(
  title: string,
  artist: string,
  urlKey: string,
  known: KnownTrack[],
  now = Date.now(),
): string {
  const titleNorm = normalizeTitle(title);
  const artistNorm = normalizeArtist(artist);
  if (!titleNorm || !artistNorm) return "";

  const sameMetadata = (track: KnownTrack) =>
    normalizeTitle(track.title) === titleNorm
    && normalizeArtist(track.artist) === artistNorm;

  const active = known.filter((track) => ACTIVE_STATUSES.has(track.status));
  if (urlKey && active.some((track) => track.url_key === urlKey)) {
    return "这首歌已经在待播池 / 审核队列里了";
  }
  if (active.some(sameMetadata)) {
    return "同一首歌（歌名 + 演唱者）已经在待播池 / 审核队列里了";
  }

  const cutoff = now - RECENT_DAYS * 24 * 60 * 60 * 1000;
  const recent = known.filter((track) => {
    if (track.status !== "played" || !track.played_at) return false;
    const playedAt = new Date(track.played_at).getTime();
    return Number.isFinite(playedAt) && playedAt >= cutoff;
  });
  if (urlKey && recent.some((track) => track.url_key === urlKey)) {
    return "这首歌近 30 天内在全校播放过";
  }
  if (recent.some(sameMetadata)) {
    return "同一首歌近 30 天内在全校播放过";
  }
  return "";
}

/** 平台元数据与学生填写是否一致（归一化后比较）。 */
export function metadataMatches(
  title: string,
  artist: string,
  metaTitle: string,
  metaArtist: string,
): boolean {
  return normalizeTitle(title) === normalizeTitle(metaTitle)
    && normalizeArtist(artist) === normalizeArtist(metaArtist);
}
