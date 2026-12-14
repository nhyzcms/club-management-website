import { test, expect } from "@playwright/test";

// 播报式看板（#479）取代了旧的「右侧时间表 + 底部信息条」，
// 所以这里只断言页面与播报舞台本身；具体播报内容随当前时间变化，不做固定断言。
test("考试看板：页面加载与播报舞台", async ({ page }) => {
  await page.goto("/#/exam");
  await expect(page).toHaveTitle(/考试看板/);

  // 首次进入显示监考指南浮层：等待渲染后关闭（否则会拦截后续点击）
  const guideOk = page.getByRole("button", { name: "知道了" });
  await guideOk.waitFor({ state: "visible", timeout: 8_000 }).catch(() => {});
  if (await guideOk.isVisible().catch(() => false)) {
    await guideOk.click();
    await expect(page.locator(".board-guide")).toBeHidden();
  }

  // 标题与时钟：看板主体渲染出来的最稳的两个锚点
  await expect(page.locator("#exam-title")).toBeVisible({ timeout: 10_000 });
  await expect(page.locator(".bc-stage #current-time")).toBeVisible();

  // 播报区按时间落在列表 / 聚焦 / 进度 / 休息 / 结束之一，至少出现一块内容
  await expect(
    page.locator(".bc-list, .bc-focus, .bc-progress, .bc-idle-hint, .bc-quote").first(),
  ).toBeVisible({ timeout: 10_000 });
});
