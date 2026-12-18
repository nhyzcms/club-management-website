import { test, expect, type Page } from "@playwright/test";
import { uniqueTitle } from "./utils";

/** 打开种子会话并等输入框出现。 */
async function openSeedConversation(page: Page) {
  await page.goto("/#/messages");
  const conv = page.getByText(/E2E 会话|E2E 普通成员/).first();
  // Firefox 下整套跑时列表接口偶发慢（实测一次 8s+），放宽等待。
  await expect(conv).toBeVisible({ timeout: 25_000 });

  const input = page.getByPlaceholder(/输入消息/);
  // 点开会话。WebSocket open / 新消息会触发列表 refetch（usePagedList 刷新时先显示
  // 「加载中…」，整列按钮重绘），点的那一下偶发落空（Firefox 实测）——没出现输入框
  // 就再点一次。
  await expect(async () => {
    if (!(await input.isVisible())) {
      await conv.click({ timeout: 5_000 });
    }
    await expect(input).toBeVisible({ timeout: 3_000 });
  }).toPass({ timeout: 25_000 });
}

test("私信：会话列表与种子消息", async ({ page }) => {
  await openSeedConversation(page);

  // 同一文案出现在两处：列表预览（div.ml-preview）+ 会话气泡（span），分别断言
  await expect(page.locator(".ml-preview")).toContainText("E2E 私信：你好，这是种子消息。");
  await expect(
    page.locator("span", { hasText: "E2E 私信：你好，这是种子消息。" }).first(),
  ).toBeVisible({ timeout: 10_000 });
});

test("私信：发送消息", async ({ page }) => {
  await openSeedConversation(page);

  const text = uniqueTitle("E2E 发送");
  await page.getByPlaceholder(/输入消息/).fill(text);
  await page.getByRole("button", { name: "发送" }).click();
  await expect(page.locator("span", { hasText: text }).first()).toBeVisible({ timeout: 10_000 });
});
