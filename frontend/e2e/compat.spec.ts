import { test, expect } from "@playwright/test";

/**
 * Firefox / Safari（WebKit）兼容性回归（2026-12-18 排查结论）。
 *
 * 1. 页面不得请求 Google Fonts：fonts.googleapis.com 在国内被墙，而 CSS `@import`
 *    会阻塞渲染 —— 实测 WebKit 首屏被拖到 9.7s、Firefox 出现 30s 页面加载超时。
 *    Sora 已自托管（cobalt.css @font-face），中文走系统字体。
 * 2. 看板娘 `#live2d` canvas 固定 300×300：WebKit 下 replaceLive2dCanvas 读
 *    clientWidth 时 waifu.css 尚未生效，读到模板初始属性 800×800，把 canvas 设成
 *    800px 铺满大半页并拦截指针事件（点了没反应）。
 */

test("外链字体：不再请求 Google Fonts（被墙会阻塞首屏渲染）", async ({ page }) => {
  const external: string[] = [];
  page.on("request", (r) => {
    let host = "";
    try {
      host = new URL(r.url()).host;
    } catch {
      return;
    }
    if (/(^|\.)(googleapis\.com|gstatic\.com)$/.test(host)) external.push(r.url());
  });
  await page.goto("/");
  await expect(page.getByRole("heading", { name: /用镜头记录青春/ })).toBeVisible();
  await page.waitForTimeout(600);
  expect(external).toEqual([]);
});

test("看板娘 canvas 固定 300×300，不铺满页面拦截交互", async ({ page }) => {
  await page.goto("/");
  const canvas = page.locator("#live2d");
  await expect(canvas).toBeAttached({ timeout: 15_000 });
  const box = await canvas.boundingBox();
  expect(box).not.toBeNull();
  expect(box!.width).toBeLessThanOrEqual(300);
  expect(box!.height).toBeLessThanOrEqual(300);
});
