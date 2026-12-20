import { useEffect, useLayoutEffect, useState } from "react";
import { applyExamBoardMascotClass, loadExamBoardPrefs, saveExamBoardPrefs } from "../../examBoard/prefs";
import "./mascot.css";

const STORAGE_KEY = "mascot.enabled";
const NARROW_MAX = 1024;
const REDUCE_MOTION_QUERY = "(prefers-reduced-motion: reduce)";
const IDLE_TIMEOUT_MS = 2000;
const LOAD_FALLBACK_MS = 8000;

type Presentation = "none" | "chip" | "widget";

/**
 * 等首屏资源加载完（`window load`）再挑空闲时机动。看板娘是装饰件，一张模型
 * ~1MB（moc3 + WebP 贴图）—— 不能和首屏的 JS / CSS / 缩略图抢 3Mbps 出网带宽
 * （2026-12 性能排查）。`load` 太久不触发（有图挂住）时最多等 8s 就挂上。
 */
function afterLoadIdle(run: () => void): () => void {
  let cancelled = false;
  let armed = false;
  let idleId: number | undefined;
  let fallbackId: number | undefined;
  let timer: number | undefined;

  const arm = () => {
    if (cancelled || armed) return;
    armed = true;
    if (fallbackId !== undefined) window.clearTimeout(fallbackId);
    if (typeof window.requestIdleCallback === "function") {
      idleId = window.requestIdleCallback(
        () => {
          if (!cancelled) run();
        },
        { timeout: IDLE_TIMEOUT_MS },
      );
      return;
    }
    timer = window.setTimeout(() => {
      if (!cancelled) run();
    }, 300);
  };

  if (document.readyState === "complete") {
    arm();
  } else {
    window.addEventListener("load", arm, { once: true });
    fallbackId = window.setTimeout(arm, LOAD_FALLBACK_MS);
  }

  return () => {
    cancelled = true;
    window.removeEventListener("load", arm);
    if (fallbackId !== undefined) window.clearTimeout(fallbackId);
    if (idleId !== undefined) window.cancelIdleCallback?.(idleId);
    if (timer !== undefined) window.clearTimeout(timer);
  };
}

function readEnabled(): boolean {
  return localStorage.getItem(STORAGE_KEY) !== "off";
}

function writeEnabled(on: boolean): void {
  localStorage.setItem(STORAGE_KEY, on ? "on" : "off");
}

function onExamBoard(): boolean {
  return document.body.classList.contains("exam-board-on");
}

function computePresentation(): Presentation {
  if (onExamBoard()) {
    return loadExamBoardPrefs().mascot ? "widget" : "none";
  }
  if (window.innerWidth <= NARROW_MAX) return "none";
  if (window.matchMedia(REDUCE_MOTION_QUERY).matches) return "none";
  return readEnabled() ? "widget" : "chip";
}

/**
 * Site-wide 看板娘 host. App.tsx learns only `<MascotHost />`.
 * Three presentations (widget / chip / none); Cubism is lazy and never
 * remounts on hash changes because this host sits outside <Routes>.
 * On 考试看板 the page's own 「显示看板娘」 pref mounts/unmounts the widget.
 */
export default function MascotHost() {
  const [presentation, setPresentation] = useState<Presentation>(computePresentation);

  useLayoutEffect(() => {
    const motionMq = window.matchMedia(REDUCE_MOTION_QUERY);
    const narrowMq = window.matchMedia(`(max-width: ${NARROW_MAX}px)`);
    const sync = () => setPresentation(computePresentation());
    window.addEventListener("resize", sync);
    window.addEventListener("exam-board-prefs", sync);
    motionMq.addEventListener("change", sync);
    narrowMq.addEventListener("change", sync);
    window.visualViewport?.addEventListener("resize", sync);
    const obs = new MutationObserver(sync);
    obs.observe(document.body, { attributes: true, attributeFilter: ["class"] });
    sync();
    return () => {
      window.removeEventListener("resize", sync);
      window.removeEventListener("exam-board-prefs", sync);
      motionMq.removeEventListener("change", sync);
      narrowMq.removeEventListener("change", sync);
      window.visualViewport?.removeEventListener("resize", sync);
      obs.disconnect();
    };
  }, []);

  useEffect(() => {
    if (presentation !== "widget") return;
    let cancelled = false;
    let unmount: (() => void) | undefined;

    const mount = () => {
      import(/* webpackChunkName: "mascot-widget" */ "./loadWidget")
        .then((mod) => {
          if (cancelled) return undefined;
          return mod.mountMascotWidget({
            onClose: () => {
              writeEnabled(false);
              if (onExamBoard()) {
                saveExamBoardPrefs({ ...loadExamBoardPrefs(), mascot: false });
                applyExamBoardMascotClass(false);
                setPresentation("none");
                return;
              }
              setPresentation("chip");
            },
          });
        })
        .then((handle) => {
          if (!handle) return;
          if (cancelled) {
            handle.unmount();
            return;
          }
          unmount = handle.unmount;
        })
        .catch(() => undefined);
    };

    // 首屏还没 load 完（首次进站）→ 等 load + 空闲再挂；已经 load 完（用户点
    // 「看板娘」按钮 / 考试看板切换开关）→ 立即挂载。
    let cancelSchedule: (() => void) | undefined;
    if (document.readyState === "complete") {
      mount();
    } else {
      cancelSchedule = afterLoadIdle(mount);
    }

    return () => {
      cancelled = true;
      cancelSchedule?.();
      unmount?.();
    };
  }, [presentation]);

  if (presentation !== "chip") return null;

  return (
    <button
      type="button"
      className="mascot-chip"
      aria-label="看板娘"
      onClick={() => {
        writeEnabled(true);
        setPresentation("widget");
      }}
    >
      看板娘
    </button>
  );
}
