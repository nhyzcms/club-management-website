/**
 * PDF 文字导入：把有文字层的 PDF 转成段落 HTML（供新闻富文本编辑器「导入 PDF」）。
 *
 * PDF 只记录「在某坐标画某串字符」，没有段落 / 标题语义。这里做最小可用还原：
 * 同基线聚成行 → 按行距分段 → 转义成 `<p>`。不处理图片、OCR（扫描件没有文字层），
 * 也不做版面绝对定位（导入的是可编辑正文，不是保真预览；保真预览走 PdfPreview）。
 */
import { PDFJS_CMAP_URL, loadPdfjs } from "../components/pdfjsLoader";

export interface PdfTextItemLike {
  str?: string;
  transform?: number[];
  width?: number;
  height?: number;
  hasEOL?: boolean;
}

interface TextLine {
  text: string;
  x: number;
  y: number;
  size: number;
}

const MAX_IMPORT_PAGES = 120;

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function itemSize(item: PdfTextItemLike): number {
  const t = item.transform || [0, 0, 0, 0, 0, 0];
  const fromMatrix = Math.hypot(t[2] || 0, t[3] || 0);
  const size = fromMatrix || item.height || 12;
  return Number.isFinite(size) && size > 0 ? size : 12;
}

/** 单页文本项 → 行（同基线合并、行内按 x 排序）。 */
export function pdfItemsToLines(items: PdfTextItemLike[]): TextLine[] {
  const fragments = items
    .filter((item) => typeof item.str === "string" && item.str.trim() !== "")
    .map((item) => {
      const t = item.transform || [0, 0, 0, 0, 0, 0];
      return {
        str: (item.str || "").replace(/\s+/g, " ").trim(),
        x: Number.isFinite(t[4]) ? t[4] : 0,
        y: Number.isFinite(t[5]) ? t[5] : 0,
        size: itemSize(item),
      };
    })
    .filter((frag) => frag.str !== "");

  if (fragments.length === 0) return [];

  // 自上而下、同行从左到右。
  fragments.sort((a, b) => (Math.abs(b.y - a.y) > 1 ? b.y - a.y : a.x - b.x));

  const lines: TextLine[] = [];
  for (const frag of fragments) {
    const last = lines[lines.length - 1];
    const tolerance = last ? Math.max(last.size, frag.size) * 0.5 : 0;
    if (last && Math.abs(last.y - frag.y) <= tolerance) {
      last.text = `${last.text} ${frag.str}`.replace(/\s+/g, " ").trim();
      last.x = Math.min(last.x, frag.x);
      last.size = Math.max(last.size, frag.size);
    } else {
      lines.push({ text: frag.str, x: frag.x, y: frag.y, size: frag.size });
    }
  }
  return lines
    .map((line) => ({ ...line, text: line.text.trim() }))
    .filter((line) => line.text !== "");
}

/**
 * 多页文本项 → 段落 HTML。
 *
 * 行距阈值取 1.8 倍字号：PDF 正文行距常见 1.2–1.5 倍，段落间距通常 ≥1.8 倍。
 * 每页之间强制分段（避免上一页末行与下一页首行粘连）。
 */
export function pdfTextItemsToHtml(pages: PdfTextItemLike[][]): string {
  const paragraphs: string[] = [];
  for (const page of pages || []) {
    const lines = pdfItemsToLines(page || []);
    let current = "";
    let prev: TextLine | null = null;
    for (const line of lines) {
      const newParagraph = !prev || prev.y - line.y > Math.max(prev.size, line.size) * 1.8;
      if (newParagraph) {
        if (current) paragraphs.push(current);
        current = line.text;
      } else {
        const prevText = current || prev?.text || "";
        const needsSpace = /[A-Za-z0-9.,;:!?)]$/.test(prevText) && /^[A-Za-z0-9(]/.test(line.text);
        current = `${current}${needsSpace ? " " : ""}${line.text}`;
      }
      prev = line;
    }
    if (current) paragraphs.push(current);
  }
  return paragraphs
    .map((text) => text.trim())
    .filter(Boolean)
    .map((text) => `<p>${escapeHtml(text)}</p>`)
    .join("");
}

/** 读取 PDF 文件并转成段落 HTML；扫描件 / 无文字层抛友好错误。 */
export async function extractPdfHtml(file: File): Promise<string> {
  const pdfjs = await loadPdfjs();
  const data = await file.arrayBuffer();
  const task = pdfjs.getDocument({
    data,
    cMapUrl: PDFJS_CMAP_URL,
    cMapPacked: true,
    isEvalSupported: false,
  });
  let doc: any = null;
  try {
    doc = await task.promise;
    if (doc.numPages > MAX_IMPORT_PAGES) {
      throw new Error(`PDF 共 ${doc.numPages} 页，超过导入上限 ${MAX_IMPORT_PAGES} 页`);
    }
    const pages: PdfTextItemLike[][] = [];
    for (let pageNumber = 1; pageNumber <= doc.numPages; pageNumber += 1) {
      const page = await doc.getPage(pageNumber);
      const content = await page.getTextContent();
      pages.push(content.items as PdfTextItemLike[]);
      try {
        page.cleanup?.();
      } catch {
        /* 清理失败不影响结果 */
      }
    }
    const html = pdfTextItemsToHtml(pages);
    if (!html) {
      throw new Error("未能从该 PDF 提取到文字（可能是扫描件图片），暂不支持 OCR 识别");
    }
    return html;
  } finally {
    try {
      doc?.destroy?.();
    } catch {
      /* 忽略销毁异常 */
    }
    try {
      task?.destroy?.();
    } catch {
      /* 同上 */
    }
  }
}
