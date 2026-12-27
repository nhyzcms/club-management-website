import "./gate.css";
import { formatRemaining } from "./format";

type SatoriPools = Record<string, string[]>;

/** 读取当前页面由模板标签注入的古明地觉台词池。 */
function satoriPools(): SatoriPools {
  const line = document.getElementById("satori-line");
  if (!line) return {};
  try {
    const parsed = JSON.parse(line.dataset.satoriPools || "{}") as unknown;
    if (parsed && typeof parsed === "object") return parsed as SatoriPools;
  } catch {
    /* 台词池损坏时退回调用方提供的兜底台词 */
  }
  return {};
}

/** 从某个状态池里随机挑一句，尽量不重复当前这一句。 */
function pickSatoriLine(state: string, fallback = ""): string {
  const pools = satoriPools();
  const pool = Array.isArray(pools[state]) ? pools[state].filter((x) => typeof x === "string") : [];
  if (!pool.length) return fallback;
  const line = document.getElementById("satori-line");
  const current = line?.textContent || "";
  const choices = pool.length > 1 ? pool.filter((text) => text !== current) : pool;
  return choices[Math.floor(Math.random() * choices.length)] || fallback;
}

/** 更新气泡台词，附带一次轻微的淡入。 */
function applySatoriLine(text: string, ready = false): void {
  const line = document.getElementById("satori-line");
  if (!line || !text) return;
  line.textContent = text;
  line.classList.toggle("is-ready", ready);
  line.classList.remove("is-changing");
  // 强制重排以重启动画
  void line.offsetWidth;
  line.classList.add("is-changing");
}

/** 按状态切到对应台词池（读心、半程、成功、失败……）。 */
function setSatoriState(state: string, fallback = "", ready = false): void {
  applySatoriLine(pickSatoriLine(state, fallback), ready);
}

/** 读心进行中：让气泡声波、立绘与徽记同步「听」。 */
function setSatoriThinking(on: boolean): void {
  document.querySelector(".gate-oracle")?.classList.toggle("is-thinking", on);
  document.body.classList.toggle("is-reading", on);
}

interface ChallengeConfig {
  salt: string;
  difficulty: number;
  expires: number;
  sig: string;
  verify: string;
}

/** 跟随主题偏好：觉之瞳优先读 satori:theme，再回退站点 cobalt:theme / 系统；系统主题切换时同步。 */
function initThemeSync(): void {
  const media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  if (!media) return;
  const apply = () => {
    let pref = "system";
    try {
      pref = window.localStorage.getItem("satori:theme") || window.localStorage.getItem("cobalt:theme") || "system";
    } catch {
      pref = "system";
    }
    if (pref !== "light" && pref !== "dark") pref = "system";
    const resolved = pref === "system" ? (media.matches ? "dark" : "light") : pref;
    document.documentElement.dataset.theme = resolved;
    document.documentElement.style.colorScheme = resolved;
  };
  apply();
  if (media.addEventListener) media.addEventListener("change", apply);
}

/** 倒计时：按 data-* 模板更新文案 + 收缩进度条 + 结束时的觉之瞳台词。 */
function initCountdowns(): void {
  const nodes = Array.from(document.querySelectorAll<HTMLElement>("[data-countdown-seconds]"));
  const bars = Array.from(document.querySelectorAll<HTMLElement>("[data-countdown-bar]"));
  if (!nodes.length && !bars.length) return;

  const now = Date.now();
  const entries = nodes.map((node) => {
    const seconds = Math.max(0, Number(node.dataset.countdownSeconds || "0"));
    return { node, deadline: now + seconds * 1000 };
  });
  const barEntries = bars.map((bar) => {
    const total = Math.max(1, Number(bar.dataset.total || "1"));
    return { bar, deadline: now + total * 1000, total };
  });

  // 倒计时未走完之前，先让「刷新重试」按钮保持等待态；归零后再亮起
  const reloadButtons = Array.from(document.querySelectorAll<HTMLButtonElement>("[data-reload]"));
  const setReloadWaiting = (waiting: boolean) => {
    for (const btn of reloadButtons) {
      btn.disabled = waiting;
      btn.classList.toggle("is-waiting", waiting);
      btn.setAttribute("aria-disabled", waiting ? "true" : "false");
      if (waiting) btn.title = "倒计时结束后可刷新重试";
      else btn.removeAttribute("title");
    }
  };
  if (entries.length) setReloadWaiting(true);

  let readyNotified = false;
  const render = () => {
    const current = Date.now();
    let pending = false;
    for (const { node, deadline } of entries) {
      const remainMs = deadline - current;
      if (remainMs > 0) {
        pending = true;
        const prefix = node.dataset.countdownPrefix || "";
        const suffix = node.dataset.countdownSuffix || "";
        node.textContent = `${prefix}${formatRemaining(Math.ceil(remainMs / 1000))}${suffix}`;
        node.classList.remove("is-ready");
      } else {
        node.textContent = node.dataset.countdownReady || "现在可以重试";
        node.classList.add("is-ready");
      }
    }
    for (const { bar, deadline, total } of barEntries) {
      const remainMs = Math.max(0, deadline - current);
      if (remainMs > 0) pending = true;
      const pct = Math.max(0, Math.min(100, (remainMs / (total * 1000)) * 100));
      bar.style.width = `${pct.toFixed(2)}%`;
    }
    if (!pending && !readyNotified) {
      readyNotified = true;
      setReloadWaiting(false);
      // 倒计时归零：觉之瞳换一句「门开了」的心声，随机避开当前台词
      const readyLine = pickSatoriLine("ready");
      if (readyLine) applySatoriLine(readyLine, true);
    }
    if (pending) window.setTimeout(render, 250);
  };
  render();
}

function initReloadButtons(): void {
  document.querySelectorAll<HTMLElement>("[data-reload]").forEach((btn) => {
    btn.addEventListener("click", () => window.location.reload());
  });
}

/** 前 n bit 是否全为 0（与后端 _pow_ok 同口径）。 */
function leadingBitsZero(bytes: Uint8Array, bits: number): boolean {
  const fullBytes = Math.floor(bits / 8);
  const remBits = bits % 8;
  for (let i = 0; i < fullBytes; i += 1) {
    if (bytes[i] !== 0) return false;
  }
  if (remBits) {
    const mask = (0xff << (8 - remBits)) & 0xff;
    if ((bytes[fullBytes] & mask) !== 0) return false;
  }
  return true;
}

function initChallenge(): void {
  const configEl = document.getElementById("challenge-config");
  const startBtn = document.getElementById("challenge-start") as HTMLButtonElement | null;
  if (!configEl || !startBtn) return;

  let cfg: ChallengeConfig;
  try {
    cfg = JSON.parse(configEl.textContent || "{}") as ChallengeConfig;
  } catch {
    return;
  }
  if (!cfg || typeof cfg.salt !== "string" || typeof cfg.difficulty !== "number" || !cfg.verify) return;

  const statusEl = document.getElementById("challenge-status");
  const progressEl = document.getElementById("challenge-progress");
  const barEl = document.getElementById("challenge-progress-bar");
  const continueLink = document.getElementById("challenge-continue");

  const setStatus = (text: string) => {
    if (statusEl) statusEl.textContent = text;
  };
  const setProgress = (value: number) => {
    if (barEl) barEl.style.width = `${value}%`;
    if (progressEl) progressEl.setAttribute("aria-valuenow", String(Math.round(value)));
  };

  const solve = async (): Promise<number> => {
    const encoder = new TextEncoder();
    const prefix = `${cfg.salt}:`;
    const maxNonce = 100_000_000;
    let halfNotified = false;
    for (let nonce = 0; nonce < maxNonce; nonce += 1) {
      const digest = await crypto.subtle.digest("SHA-256", encoder.encode(prefix + String(nonce)));
      if (leadingBitsZero(new Uint8Array(digest), cfg.difficulty)) return nonce;
      if ((nonce & 1023) === 1023) {
        setStatus("正在读心… 请稍等片刻");
        if (!halfNotified && nonce + 1 >= 4096) {
          halfNotified = true;
          setSatoriState("half", "已经读到一半了。你的心声很干净。");
        }
        await new Promise<void>((resolve) => window.setTimeout(resolve, 0));
      }
    }
    throw new Error("too_many_attempts");
  };

  const run = async () => {
    if (!(window.crypto && crypto.subtle && crypto.subtle.digest)) {
      setStatus("当前浏览器不支持安全验证，请更换现代浏览器后重试。");
      setSatoriState("unsupported", "你的浏览器把心门关得太紧，我读不到呢。换一个现代浏览器试试吧。");
      return;
    }
    if (cfg.expires * 1000 <= Date.now()) {
      setStatus("这次验证已过期，请刷新页面后重试。");
      setSatoriState("expired", "这份证明放得太久了……刷新一下页面，我重新听。");
      return;
    }
    startBtn.disabled = true;
    startBtn.textContent = "正在读心…";
    progressEl?.classList.add("is-indeterminate");
    setStatus("正在读心并计算证明…");
    setSatoriThinking(true);
    setSatoriState("reading", "正在听……你的心跳很平稳，不像在打什么坏主意。");
    try {
      const nonce = await solve();
      setStatus("计算完成，正在确认…");
      setSatoriState("confirm", "嗯，读到了。让我把结果递上去。");
      const res = await fetch(cfg.verify, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({
          salt: cfg.salt,
          nonce: String(nonce),
          difficulty: cfg.difficulty,
          expires: cfg.expires,
          sig: cfg.sig,
        }),
      });
      if (!res.ok) throw new Error("verify_failed");
      progressEl?.classList.remove("is-indeterminate");
      if (progressEl) progressEl.setAttribute("aria-valuenow", "100");
      if (barEl) barEl.style.width = "100%";
      setSatoriThinking(false);
      setStatus("验证通过，正在继续…");
      setSatoriState("success", "看吧，是正常来访的人类。进去吧。", true);
      // Django renders the same-site destination on the continue link.
      if (continueLink instanceof HTMLAnchorElement) {
        continueLink.classList.remove("gate-hidden");
        continueLink.click();
      } else {
        window.location.assign("/");
      }
    } catch {
      setSatoriThinking(false);
      progressEl?.classList.remove("is-indeterminate");
      setProgress(0);
      startBtn.disabled = false;
      startBtn.textContent = "重新验证";
      setStatus("验证未通过，请稍后再试一次。");
      setSatoriState("failure", "唔……刚才的心声有点乱。再试一次吧。");
    }
  };

  startBtn.addEventListener("click", run);
}

function boot(): void {
  initThemeSync();
  initCountdowns();
  initReloadButtons();
  initChallenge();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", boot, { once: true });
} else {
  boot();
}
