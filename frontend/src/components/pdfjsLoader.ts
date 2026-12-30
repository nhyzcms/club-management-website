/**
 * PDF.js 懒加载（与「PDF 原件预览」共用）。
 *
 * 不用 npm 包：pdf.js 的 worker 必须是独立可 URL 访问的文件（`new Worker(url)`），
 * cmaps 也要能被内部按需 fetch——都和「打进 bundle」冲突。构建产物放在
 * `frontend/vendor/pdfjs/`，构建时整目录拷到 `/static/pdfjs/`，这里运行期懒加载。
 */
import { loadExternalScript } from "../utils/loadExternalScript";

declare global {
  interface Window {
    pdfjsLib?: any;
  }
}

export const PDFJS_BASE = "/static/pdfjs";
export const PDFJS_SCRIPT_URL = `${PDFJS_BASE}/pdf.min.js`;
export const PDFJS_WORKER_URL = `${PDFJS_BASE}/pdf.worker.min.js`;
export const PDFJS_CMAP_URL = `${PDFJS_BASE}/cmaps/`;

const loadApi = loadExternalScript("pdfjs-api", PDFJS_SCRIPT_URL, () => window.pdfjsLib);

export async function loadPdfjs(): Promise<any> {
  const lib = await loadApi();
  lib.GlobalWorkerOptions.workerSrc = PDFJS_WORKER_URL;
  return lib;
}
