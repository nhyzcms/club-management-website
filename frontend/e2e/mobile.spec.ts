import { test, expect } from "@playwright/test";

const MOBILE = {
  userAgent:
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
  viewport: { width: 390, height: 844 },
  hasTouch: true,
  isMobile: true,
} as const;

test.describe("移动版（匿名）", () => {
  test.use({ ...MOBILE, storageState: { cookies: [], origins: [] } });

  test("访问首页自动跳转手机版并渲染", async ({ page }) => {
    await page.goto("/");
    await expect(page).toHaveURL(/#\/m$/);
    await expect(page.locator(".m-app")).toBeVisible();
  });

  test("列表页不出现发布入口（未登录）", async ({ page }) => {
    await page.goto("/#/m/news");
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.locator(".m-topbar-action")).toHaveCount(0);
    await page.goto("/#/m/activity");
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.locator(".m-topbar-action")).toHaveCount(0);
  });
});

test.describe("移动版（登录）", () => {
  test.use({ ...MOBILE });

  test("四个页面渲染；我的页显示身份与后台入口", async ({ page }) => {
    await page.goto("/#/m");
    await expect(page.locator(".m-app")).toBeVisible();

    await page.goto("/#/m/news");
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.getByText("E2E 种子新闻").first()).toBeVisible({ timeout: 10_000 });

    await page.goto("/#/m/activity");
    await expect(page.locator(".m-app")).toBeVisible();

    await page.goto("/#/m/me");
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.getByText("E2E 信息员")).toBeVisible({ timeout: 10_000 });
    await expect(page.getByText("@e2e_info")).toBeVisible();
    await expect(page.getByText("进入后台管理")).toBeVisible();
  });

  test("详情页：从列表进入新闻 / 活动详情", async ({ page }) => {    await page.goto("/#/m/news");
    await page.getByText("E2E 种子新闻").first().click();
    await expect(page).toHaveURL(/#\/m\/news\/\d+$/);
    await expect(page.locator(".m-detail-title")).toContainText("E2E 种子新闻");
    await expect(page.getByText("E2E 种子新闻正文，用于列表与详情页断言。")).toBeVisible();

    await page.locator(".m-back").click();
    await expect(page).toHaveURL(/#\/m\/news$/);

    await page.goto("/#/m/activity");
    await page.getByText("E2E 投票活动").first().click();
    await expect(page).toHaveURL(/#\/m\/activity\/\d+$/);
    await expect(page.locator(".m-detail-title")).toContainText("E2E 投票活动");
    // 投票区兼容两态：套件里 activities.spec 先投过票且「全员投完即提前结算」，
    // 此时本页是「已投/已结算」的结果态；单跑本文件时则是未投的选项态。
    await expect(page.locator(".m-detail-sec h3").filter({ hasText: "投票" })).toBeVisible();
    await expect(page.locator(".m-vote-opt, .m-vote-result").first()).toBeVisible();
  });

  test("发布入口：新闻写稿与活动发起直达手机版表单", async ({ page }) => {
    await page.goto("/#/m/news");
    const write = page.getByRole("link", { name: "写新闻" });
    await expect(write).toBeVisible({ timeout: 10_000 });
    await write.click();
    await expect(page).toHaveURL(/#\/m\/news\/new$/);
    await expect(page.locator(".m-page-title")).toHaveText("写新闻");
    await expect(page.locator(".compose-title")).toBeVisible();

    await page.goto("/#/m/activity");
    const create = page.getByRole("link", { name: "发起活动" });
    await expect(create).toBeVisible({ timeout: 10_000 });
    await create.click();
    await expect(page).toHaveURL(/#\/m\/activity\/new$/);
    await expect(page.locator(".m-page-title")).toHaveText("发起活动");
    await expect(page.locator(".m-app form")).toBeVisible();
  });

  test("新闻详情：有权限时可直接进手机版编辑", async ({ page }) => {
    await page.goto("/#/m/news");
    await page.getByText("E2E 种子新闻").first().click();
    await expect(page).toHaveURL(/#\/m\/news\/\d+$/);
    const edit = page.getByRole("link", { name: "编辑" });
    await expect(edit).toBeVisible({ timeout: 10_000 });
    await edit.click();
    await expect(page).toHaveURL(/#\/m\/news\/\d+\/edit$/);
    await expect(page.locator(".m-page-title")).toHaveText("编辑新闻");
    await expect(page.locator(".compose-title")).toHaveValue(/E2E 种子新闻/);
  });

  test("工作台：桌面路径自动改道到手机版，审核台与任务可直达", async ({ page }) => {
    // 桌面专属页面在手机 UA 下应改道（避免看到未适配宽屏的布局）
    await page.goto("/#/reviews");
    await expect(page).toHaveURL(/#\/m\/review$/);
    await expect(page.getByRole("heading", { name: "审核台" })).toBeVisible();

    const desks = page.getByRole("tablist", { name: "审核类型" });
    await expect(desks.getByRole("button", { name: "身份" })).toBeVisible();
    await expect(desks.getByRole("button", { name: "新闻" })).toBeVisible();
    await expect(desks.getByRole("button", { name: "意见反馈" })).toBeVisible();
    await expect(desks.getByRole("button", { name: "举报案" })).toHaveCount(0);

    // 任务列表 → 详情（均走手机版路由）
    await page.goto("/#/tasks");
    await expect(page).toHaveURL(/#\/m\/tasks$/);
    const task = page.getByText("E2E 任务：整理素材库").first();
    await expect(task).toBeVisible({ timeout: 10_000 });
    await task.click();
    await expect(page).toHaveURL(/#\/m\/tasks\/\d+$/);
    await expect(page.locator(".mw-detail-title")).toContainText("E2E 任务：整理素材库");

    // 通知：桌面路径同样改道
    await page.goto("/#/notifications");
    await expect(page).toHaveURL(/#\/m\/notifications$/);
    await expect(page.getByRole("heading", { name: "通知" })).toBeVisible();
  });

  test("反馈详情与社员校验：手机外壳 + 内容可读", async ({ page }) => {
    const resp = await page.request.get("/reviews/feedbacks/");
    const body = await resp.json();
    const list = body.results ?? body;
    const item = list.find((x: { title: string }) => x.title === "E2E 反馈条目");
    expect(item).toBeTruthy();
    await page.goto(`/#/feedback/${item.id}`);
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.locator(".m-page-title")).toHaveText("反馈详情");
    await expect(page.locator(".mw-detail-title")).toHaveText("E2E 反馈条目");
    await expect(page.getByText("E2E 反馈描述：建议增加暗色模式。")).toBeVisible();
    await expect(page.locator(".m-tabbar")).toBeVisible();

    await page.goto("/#/v/no-such-code?s=bad");
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.locator(".m-page-title")).toHaveText("社员身份校验");
    await expect(page.getByText("未找到匹配的社员身份——二维码无效、已失效或不属于本站。")).toBeVisible();
  });

  test("私信：/messages 改道手机版，列表 → 会话 → 输入框", async ({ page }) => {
    await page.goto("/#/messages");
    await expect(page).toHaveURL(/#\/m\/messages$/);
    await expect(page.locator(".m-page-title")).toHaveText("私信");
    // 桌面端发送用例可能已更新最后一条预览，按对方身份进入，再校验历史消息。
    const conversation = page.locator(".m-msg-row").filter({ hasText: /E2E 普通成员|e2e_plain|E2E 会话/ }).first();
    await expect(conversation.locator(".m-msg-preview")).not.toHaveText("暂无消息");
    await conversation.click();
    await expect(page).toHaveURL(/#\/m\/messages\/\d+$/);
    await expect(page.locator(".m-msg-chat .msg-bubbles")).toContainText("E2E 私信：你好，这是种子消息。");
    await expect(page.locator(".m-msg-chat .msg-input input")).toBeVisible();
    await expect(page.getByRole("button", { name: "发送" })).toBeDisabled();
  });

  test("认证页：注册 / 找回密码 / 重发认证 / 强制改密走手机外壳", async ({ page }) => {
    await page.goto("/#/register");
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.locator(".m-page-title")).toHaveText("注册");
    await expect(page.locator(".m-auth")).toContainText("注册账号");
    await expect(page.locator(".m-auth #reg-username")).toBeVisible();

    await page.goto("/#/forgot-password");
    await expect(page.locator(".m-page-title")).toHaveText("忘记密码");
    await expect(page.locator(".m-auth")).toContainText("邮箱找回");

    await page.goto("/#/verify-email-pending");
    await expect(page.locator(".m-page-title")).toHaveText("重发认证邮件");
    await expect(page.locator(".m-auth #ve-email")).toBeVisible();

    await page.goto("/#/change-password-required");
    await expect(page.locator(".m-page-title")).toHaveText("修改密码");
    await expect(page.locator(".m-auth #force-pw")).toBeVisible();
  });

  test("账号与安全：手机外壳 + 面板可展开", async ({ page }) => {
    await page.goto("/#/security");
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.locator(".m-page-title")).toHaveText("账号与安全");
    await expect(page.locator(".m-sec .sec-hero")).toBeVisible();
    await page.locator(".m-sec .sec-method").first().click();
    await expect(page.locator(".m-sec .sec-method-body")).toBeVisible();
  });

  test("用户主页：/u/:id 手机版（自己的资料 + 分区切换）", async ({ page }) => {
    const me = await (await page.request.get("/auth/me/")).json();
    await page.goto(`/#/u/${me.user.id}`);
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.locator(".m-prof-head")).toBeVisible();
    await page.locator(".m-prof-tabs .mw-chip", { hasText: "账号认证" }).click();
    await expect(page).toHaveURL(/tab=verification/);
    await expect(page.locator('.m-prof-tabs .mw-chip[aria-selected="true"]')).toHaveText("账号认证");
    await page.locator(".m-prof-tabs .mw-chip", { hasText: "账号与安全" }).click();
    await expect(page).toHaveURL(/#\/security$/);
    await expect(page.locator(".m-page-title")).toHaveText("账号与安全");

    const convs = await (await page.request.get("/messaging/conversations/")).json();
    const list = convs.results ?? convs;
    const other = list[0]?.participants?.find((p: { id: number }) => p.id !== me.user.id);
    expect(other).toBeTruthy();
    await page.goto(`/#/u/${other.id}`);
    await expect(page.locator(".m-prof-head")).toBeVisible();
    await expect(page.getByRole("button", { name: "发私信" })).toBeVisible();

    await page.goto("/#/u/999999");
    await expect(page.locator(".m-page-title")).toHaveText("用户主页");
    await expect(page.locator(".mw-hint")).toHaveText("用户不存在。");
  });

  test("课表下载与安全验证：手机外壳", async ({ page }) => {
    await page.goto("/#/schedule");
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.locator(".m-page-title")).toHaveText("课表下载");
    await expect(page.locator(".m-dl-row")).toHaveCount(26);
    await expect(page.locator('a.m-dl-row[href="/file/高一1.yml"]')).toBeVisible();

    await page.goto("/#/verify");
    await expect(page.locator(".m-page-title")).toHaveText("安全验证");
    await expect(page.locator(".m-auth")).toContainText("安全验证");
  });

  test("关于我们：手机外壳 + 目录 chips + 区块点开", async ({ page }) => {
    await page.goto("/#/about");
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.locator(".m-page-title")).toHaveText("关于我们");
    await expect(page.locator(".m-about .about-toc a").first()).toBeVisible();
    await expect(page.locator("section.about-block#block-intro")).toContainText("社团简介");
    const other = page.locator("section.about-block").last();
    await other.locator(".about-block-toggle").click();
    await expect(other).toHaveClass(/is-open/);
  });

  test("校园全景：手机外壳（空态）", async ({ page }) => {
    await page.goto("/#/panorama");
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.locator(".m-page-title")).toHaveText("校园全景");
    await expect(page.locator(".m-pano .mw-hint")).toContainText("拖动或滑动即可环视校园。");
  });

  test("上传教程表单 + 问卷编辑器：手机外壳", async ({ page }) => {
    await page.goto("/#/tutorials/new");
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.locator(".m-page-title")).toHaveText("上传教程");
    await expect(page.locator(".m-auth")).toContainText("视频或文档");

    const resp = await page.request.get("/activities/activities/");
    const body = await resp.json();
    const list = body.results ?? body;
    const survey = list.find((a: { title?: string }) => a.title === "E2E 调研活动");
    expect(survey).toBeTruthy();
    await page.goto(`/#/activity/${survey.id}/survey-edit`);
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.locator(".m-page-title")).toHaveText("编辑问卷");
    await expect(page.locator(".m-survey-creator")).toBeVisible({ timeout: 20_000 });

    await page.goto(`/#/activity/${survey.id}/survey-responses`);
    await expect(page.locator(".m-page-title")).toHaveText("问卷结果");
    await expect(page.locator(".m-app")).toContainText("暂无作答。");

    await page.goto(`/#/activity/${survey.id}/survey-stats`);
    await expect(page.locator(".m-page-title")).toHaveText("问卷统计");
    await expect(page.locator(".m-app")).toContainText("暂无作答，统计图将在有人作答后展示。");
  });

  test("任务表单：/tasks/new 手机外壳", async ({ page }) => {
    await page.goto("/#/tasks/new");
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.locator(".m-page-title")).toHaveText("新建任务");
    await expect(page.locator(".m-task-form")).toContainText("标题 *");
    await expect(page.getByPlaceholder("输入任务标题")).toBeVisible();
  });

  test("全景图管理：手机外壳", async ({ page }) => {
    await page.goto("/#/panorama/manage");
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.locator(".m-page-title")).toHaveText("管理校园全景图");
    await expect(page.locator(".m-pano-manage")).toContainText("导入全景图");
  });

  test("点歌管理端：手机外壳", async ({ page }) => {
    await page.goto("/#/song/manage");
    await expect(page.locator(".m-app")).toBeVisible();
    await expect(page.locator(".m-page-title")).toHaveText("点歌管理");
    await expect(page.locator(".m-song-manage .song-tabs")).toBeVisible({ timeout: 10_000 });
  });

  test("教程与加入：列表 → 详情 / 公告确认 → 问卷", async ({ page }) => {
    await page.goto("/#/m/tutorials");
    await page.getByText("E2E 教程：投稿指南").first().click();
    await expect(page).toHaveURL(/#\/m\/tutorials\/\d+$/);
    await expect(page.locator(".m-detail-title")).toContainText("E2E 教程：投稿指南");

    await page.goto("/#/m/join");
    await page.getByText("我已阅读并知晓公告内容").click();
    await page.getByRole("button", { name: "立即加入" }).click();
    await expect(page).toHaveURL(/#\/m\/join\/form$/);
    await expect(page.locator(".m-detail-sec .survey-card")).toBeVisible({ timeout: 15_000 });
  });
});
