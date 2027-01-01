// No storage state, traces, login submission, external origins or redirects.
const { readFileSync } = require("node:fs");
const { chromium, firefox, webkit } = require("@playwright/test");

async function main() {
  const [origin, engine, auth] = JSON.parse(readFileSync(0, "utf8"));
  const browser = await ({ chromium, firefox, webkit })[engine].launch({ timeout: 15000 });
  try {
    const context = await browser.newContext({ serviceWorkers: "block" });
    await context.routeWebSocket("**/*", socket => socket.close());
    await context.route("**/*", async route => {
      const request = route.request();
      const url = new URL(request.url());
      if (url.origin !== origin || !["GET", "HEAD"].includes(request.method()) ||
          !(/^\/static\//.test(url.pathname) ||
            ["/", "/site-policy/", "/version/", "/auth/me/", "/auth/csrf/"].includes(url.pathname))) {
        return route.abort();
      }
      try {
        const headers = auth ? { authorization: "Basic " + Buffer.from(auth).toString("base64") } : {};
        const response = await route.fetch({ headers, maxRedirects: 0, timeout: 8000 });
        if (response.status() >= 300 && response.status() < 400) return route.abort();
        await route.fulfill({ response });
      } catch {
        await route.abort().catch(() => {});
      }
    });
    const page = await context.newPage();
    let broken = false;
    page.on("pageerror", () => { broken = true; });
    page.setDefaultTimeout(10000);
    await page.goto(origin + "/#/login", { waitUntil: "domcontentloaded" });
    await page.getByRole("navigation", { name: "主导航" }).waitFor();
    const dialog = page.getByRole("dialog");
    await dialog.getByRole("heading", { name: "登录" }).waitFor();
    await dialog.locator('input[type="password"]').waitFor();
    if (broken || new URL(page.url()).hash !== "#/login") throw Error();
    process.stdout.write("PASS");
  } catch {
    process.exitCode = 1;
  } finally {
    await browser.close();
  }
}

main().catch(() => { process.exitCode = 2; });
