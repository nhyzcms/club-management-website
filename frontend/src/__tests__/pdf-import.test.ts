import { describe, expect, it } from "vitest";
import { pdfItemsToLines, pdfTextItemsToHtml, type PdfTextItemLike } from "../utils/pdfImport";

function item(str: string, x: number, y: number, size = 12): PdfTextItemLike {
  return { str, transform: [size, 0, 0, size, x, y], width: str.length * size, height: size };
}

describe("PDF 文字导入转换", () => {
  it("同基线片段合并为一行，行内按 x 排序", () => {
    const lines = pdfItemsToLines([
      item("世界", 60, 700),
      item("你好", 10, 700),
      item("第二行", 10, 680),
    ]);
    expect(lines.map((line) => line.text)).toEqual(["你好 世界", "第二行"]);
  });

  it("按行距分段并转义 HTML", () => {
    const html = pdfTextItemsToHtml([[
      item("标题 <b>", 10, 760, 18),
      item("第一段第一行", 10, 720),
      item("第一段第二行", 10, 704),
      item("第二段", 10, 660),
    ]]);
    expect(html).toBe(
      "<p>标题 &lt;b&gt;</p><p>第一段第一行第一段第二行</p><p>第二段</p>",
    );
  });

  it("英文换行按需补空格，中文不加空格", () => {
    const html = pdfTextItemsToHtml([[
      item("Hello", 10, 720),
      item("world", 10, 705),
      item("中文", 10, 690),
      item("续行", 10, 675),
    ]]);
    expect(html).toBe("<p>Hello world中文续行</p>");
    const punctuated = pdfTextItemsToHtml([[
      item("Sentence one.", 10, 720),
      item("Sentence two", 10, 705),
    ]]);
    expect(punctuated).toBe("<p>Sentence one. Sentence two</p>");
  });

  it("分页之间强制分段", () => {
    const html = pdfTextItemsToHtml([
      [item("第一页", 10, 700)],
      [item("第二页", 10, 700)],
    ]);
    expect(html).toBe("<p>第一页</p><p>第二页</p>");
  });

  it("无文字层（扫描件）返回空串", () => {
    expect(pdfTextItemsToHtml([[item("   ", 10, 700)]])).toBe("");
    expect(pdfTextItemsToHtml([])).toBe("");
  });
});
