import { defineConfig, devices } from "@playwright/test";

/**
 * 浏览器 E2E（Playwright / chromium · firefox · webkit）配置。
 *
 * 运行前提：
 *  1. 前端产物已构建：cd frontend && npm run build（Django 直接托管 frontend/dist）；
 *  2. 浏览器已安装：npx playwright install chromium firefox webkit --with-deps（首次）。
 *
 * 三个浏览器项目（chromium / firefox / webkit=Safari 内核）在 CI 里逐个用
 * `--project=<name>` 跑：每次调用都会重启 webServer（e2e-server.sh 重建数据库 +
 * seed），所以三个内核各自从干净库开始、互不污染。本地快跑可只跑
 * `--project=chromium`。
 *
 * webServer 调用 scripts/e2e-server.sh：独立数据库 → migrate → seed_e2e → Django runserver。
 * 直接运行默认使用 SQLite 和 8010，动态回归由执行器分配端口及独立登录态。
 */
const port = Number(process.env.CLUB_E2E_PORT || "8010");
if (!Number.isInteger(port) || port < 1024 || port > 65535) throw new Error("Invalid E2E port");
const baseURL = `http://127.0.0.1:${port}`;
const storageState = process.env.CLUB_E2E_AUTH || "e2e/.auth/info.json";

export default defineConfig({
  testDir: "./e2e",
  timeout: 30_000,
  expect: { timeout: 8_000 },
  // 单进程 Django + SQLite：串行执行，避免写锁与状态竞争
  workers: 1,
  retries: 0,
  reporter: [["list"], ["html", { open: "never" }]],
  use: {
    baseURL,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [
    // 登录一次并保存会话（storageState），供 chromium 项目的用例复用
    { name: "setup", testMatch: /auth\.setup\.ts/ },
    {
      name: "chromium",
      testMatch: /.*\.spec\.ts/,
      use: { ...devices["Desktop Chrome"], storageState },
      dependencies: ["setup"],
    },
    // Firefox / WebKit（Safari 内核）兼容性回归：2026-12-18 起的 e2e 兼容修复
    // （Google Fonts @import 阻塞渲染、看板娘 canvas 800×800 拦截点击）之后常驻 CI。
    // 这两个内核比 chromium 慢不少（整套 ~9 分钟 vs ~3 分钟），单测 30s 的默认
    // 总超时不够用（Firefox 实测有被测流程本身没错、单纯跑满 30s 的），放宽到 60s。
    {
      name: "firefox",
      timeout: 60_000,
      testMatch: /.*\.spec\.ts/,
      use: { ...devices["Desktop Firefox"], storageState },
      dependencies: ["setup"],
    },
    {
      name: "webkit",
      timeout: 60_000,
      testMatch: /.*\.spec\.ts/,
      use: { ...devices["Desktop Safari"], storageState },
      dependencies: ["setup"],
    },
  ],
  webServer: {
    command: "bash ../scripts/e2e-server.sh",
    url: baseURL + "/",
    reuseExistingServer: false,
    timeout: 120_000,
    stdout: "pipe",
    stderr: "pipe",
  },
});
