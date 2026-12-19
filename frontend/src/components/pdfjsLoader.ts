/**
 * PDF.js 懒加载（与「PDF 原件预览」共用）。
 *
 * 不用 npm 包：pdf.js 的 worker 必须是独立可 URL 访问的文件（`new Worker(url)`），
 * cmaps 也要能被内部按需 fetch——都和「打进 bundle」冲突。构建产物放在
 * `frontend/vendor/pdfjs/`，构建时整目录拷到 `/static/pdfjs/`，这里运行期懒加载。
 */
declare global {
  interface Window {
    pdfjsLib?: any;
  }
}

export const PDFJS_BASE = "/static/pdfjs";
export const PDFJS_SCRIPT_URL = `${PDFJS_BASE}/pdf.min.js`;
export const PDFJS_WORKER_URL = `${PDFJS_BASE}/pdf.worker.min.js`;
export const PDFJS_CMAP_URL = `${PDFJS_BASE}/cmaps/`;

let pdfjsPromise: Promise<any> | null = null;

export function loadPdfjs(): Promise<any> {
  if (window.pdfjsLib) {
    pdfjsPromise = Promise.resolve(window.pdfjsLib);
    return pdfjsPromise;
  }
  if (pdfjsPromise) return pdfjsPromise;

  pdfjsPromise = new Promise((resolve, reject) => {
    const fail = () => {
      pdfjsPromise = null; // 允许下次重试（网络抖动）
      reject(new Error("pdf.js 加载失败"));
    };
    const existing = document.querySelector<HTMLScriptElement>("script[data-pdfjs]");
    const script = existing ?? document.createElement("script");
    script.addEventListener("load", () => {
      const lib = window.pdfjsLib;
      if (!lib) {
        fail();
        return;
      }
      lib.GlobalWorkerOptions.workerSrc = PDFJS_WORKER_URL;
      resolve(lib);
    }, { once: true });
    script.addEventListener("error", fail, { once: true });
    if (!existing) {
      script.src = PDFJS_SCRIPT_URL;
      script.async = true;
      script.dataset.pdfjs = "1";
      document.head.appendChild(script);
    }
  });
  return pdfjsPromise;
}
