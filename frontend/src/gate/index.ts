import "./gate.css";
import { formatRemaining } from "./format";

interface ChallengeConfig {
  salt: string;
  difficulty: number;
  expires: number;
  sig: string;
  next: string;
  verify: string;
}

/** 跟随站点主题偏好（cobalt:theme），系统主题切换时同步。 */
function initThemeSync(): void {
  const media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  if (!media) return;
  const apply = () => {
    let pref = "system";
    try {
      pref = window.localStorage.getItem("cobalt:theme") || "system";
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

/** 倒计时：按 data-* 模板更新文案 + 收缩进度条。 */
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
      const pct = Math.max(0, Math.min(100, (remainMs / (total * 1000)) * 100));
      bar.style.width = `${pct.toFixed(2)}%`;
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
    for (let nonce = 0; nonce < maxNonce; nonce += 1) {
      const digest = await crypto.subtle.digest("SHA-256", encoder.encode(prefix + String(nonce)));
      if (leadingBitsZero(new Uint8Array(digest), cfg.difficulty)) return nonce;
      if ((nonce & 1023) === 1023) {
        setStatus(`正在计算安全证明… 已尝试 ${(nonce + 1).toLocaleString()} 次`);
        await new Promise<void>((resolve) => window.setTimeout(resolve, 0));
      }
    }
    throw new Error("too_many_attempts");
  };

  const run = async () => {
    if (!(window.crypto && crypto.subtle && crypto.subtle.digest)) {
      setStatus("当前浏览器不支持安全验证，请更换现代浏览器后重试。");
      return;
    }
    if (cfg.expires * 1000 <= Date.now()) {
      setStatus("这次验证已过期，请刷新页面后重试。");
      return;
    }
    startBtn.disabled = true;
    startBtn.textContent = "正在验证…";
    progressEl?.classList.add("is-indeterminate");
    setStatus("正在计算安全证明…");
    try {
      const nonce = await solve();
      setStatus("计算完成，正在确认…");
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
          next: cfg.next,
        }),
      });
      if (!res.ok) throw new Error("verify_failed");
      progressEl?.classList.remove("is-indeterminate");
      if (progressEl) progressEl.setAttribute("aria-valuenow", "100");
      if (barEl) barEl.style.width = "100%";
      setStatus("验证通过，正在继续…");
      if (continueLink) continueLink.classList.remove("gate-hidden");
      window.location.href = cfg.next || "/";
    } catch {
      progressEl?.classList.remove("is-indeterminate");
      setProgress(0);
      startBtn.disabled = false;
      startBtn.textContent = "重新验证";
      setStatus("验证未通过，请稍后再试一次。");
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
