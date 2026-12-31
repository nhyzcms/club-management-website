# legacy — 旧浏览器只读精简版

> **状态：维护模式（冻结）。** 不再加新功能、不再改版式（主站样式更新也不跟随）；只做基本维护——修 bug、安全、依赖/框架升级适配。
>
> 本文只写「现在是什么、改哪里、怎么验」。带日期的设计经过、真机核对与安全审计记录在 [README.pre-rewrite.md](README.pre-rewrite.md)（旧版 README 的原文备份，只作史料；与本文冲突时以本文为准）。

`/legacy/` 是 Django 服务端直出的只读 HTML 前端，给跑不了现代 JS/CSS 的浏览器读站内的公开内容（首页、新闻、活动、教程、关于、更新日志）。它不是第二套独立前端：与主站共用数据库和可见性规则，**只读、零 `<script>`、不碰账号**。

## 现状：谁在什么时候拿到哪套页面

| 访问者 / 入口 | 发生什么 | 渲染者 |
| --- | --- | --- |
| 现代浏览器 | 直接进主站 `/`，不经过 legacy | React 主站 |
| 主站提示了的旧浏览器（IE9–11、老 Firefox 等） | `frontend/template.html` 的 `#legacy-notice` 给出「进入只读精简版」→ `/legacy/` | legacy |
| 访问 `http://<站点>/` 的旧 UA（nginx 80 分流） | `MSIE [1-8]`、`Trident/[4-7]`、`Opera/[89]`、`Firefox/3` → 302 `/old-browser/` 落地页（`static/legacy/old-browser.html`），点「进入只读精简版」→ `/legacy/`；其余 UA 一律 301 到 HTTPS | nginx → legacy |
| 任意浏览器直接访问 `/legacy/` | 走 `legacy.urls` | legacy：`legacy/templates/legacy/` + `legacy.css` |
| IE 1–4 到达 `/legacy/…`（含从落地页点进来） | `LegacyOldBrowserRedirectMiddleware` 302 到 `/legacy-retro/…`，保留子路径与查询串 | retro：`legacy/templates/legacy_retro/` + `legacy-retro.css` |
| 任意浏览器直接访问 `/legacy-retro/` | 隐藏入口：不设访问限制，只是不在导航里露出 | retro |
| `/legacy-new/…` | 旧预览地址，301 到 `/legacy-retro/…` | 重定向 |

- nginx 80 的分流里，`/legacy/`、`/static/legacy/` 用 `^~` 前缀先命中，老浏览器去 legacy 的路上不会再被 302/301 拦走。nginx 片段、测试端口 52604、HSTS 说明见 [`deploy/legacy-http.md`](../deploy/legacy-http.md)。
- HTTPS 下 `/legacy/` 与 `/legacy-retro/` 一直可用（现代浏览器也可直接打开）；生产 443 与明文 80 双入口并存。
- **保留但不生效**：`legacy-ie3.css`、`legacy-ie4.css` 和 `views._degrade_ie3_html()` / `_degrade_ie4_html()` 等旧 IE 降级渲染分支已不在生产路径上（IE1–4 在中间件就被送去了 retro），属于准死代码。按「以防万一」的决定**不删**，相关单元测试也保留。注意 `_is_ie3()` 仍被 `_render()` 用于给 retro 的 IE3 输出选 GBK 编码，不能当成死代码一并删掉。

## 两套渲染共用同一批视图

| | legacy（`/legacy/`） | retro（`/legacy-retro/`） |
| --- | --- | --- |
| 路由 | `legacy/urls.py` | `legacy/retro_urls.py`（同一批 `views` 函数 + `_retro` 装饰器） |
| 模板 | `legacy/templates/legacy/` | `legacy/templates/legacy_retro/` |
| 样式 | `static/legacy/legacy.css`（ie3/ie4 两份仅留档） | `static/legacy/legacy-retro.css`（表格布局） |
| 角色 | 现行精简版：IE5+ 及其它到达 `/legacy/` 的浏览器 | IE1–4 的真实落点；任意浏览器的隐藏入口；legacy 的备用前端 |

- 两套共用 `legacy/views.py`、`legacy/queries.py`、`legacy/images.py`、`legacy/sanitize.py`、`legacy/tests.py`；`_render()` 按 `request.legacy_retro` 切换模板目录与样式版本号。
- 图片转码 `images._convert` 优先调用原生扩展 `club_native`（经 `common/native_image.py` 校验为 SOF0 baseline JPEG 后才落盘），未安装扩展、AVIF 等不支持格式或设 `NATIVE_IMAGE_ENABLED=0` 时自动回退 Pillow；token、缓存文件名与签名完全一致，切换实现无需清缓存。
- retro 走同一套只读/限流/缓存/安全响应头。IE1–3 和实测 Netscape `Mozilla/3.04 (Win95; U)` 默认使用 GBK 字节并声明 `charset=gb2312`，其他 UA 默认 UTF-8。页首 ASCII 链接以 `?charset=gbk` / `?charset=utf-8` 覆盖默认值，站内导航、筛选、分页和搜索随请求携带该参数。共享缓存须保留原查询串并尊重 `Vary: User-Agent`。
- Netscape 3.04 的探针显示 `gb2312` 声明下 GBK 扩展字「镕」可读，单栏和图文并排的中文均能自动换行。声明 `gbk` 时中文字可读，但长中文会撑宽表格。深色面板和其中的链接使用 `<font color>` 提供 HTML 前景色，保留原 CSS 类。

## 代码地图

| 文件 | 负责 |
| --- | --- |
| `legacy/urls.py`、`legacy/retro_urls.py` | 两套路由；末尾都有兜底路由 → `views.not_found`（legacy 自己的中文 404 页） |
| `legacy/views.py` | 全部页面视图；`readonly`（页面限流）、`require_http_methods`；`_render()`（选模板/样式、编码、安全头、缓存头）；`_site_meta()`（环境/版本）；`image()` 兜底图端点 |
| `legacy/queries.py` | 只读查询与可见性过滤；封面/图片框尺寸决策（`public_news()`、`public_activities()`、`image_box()`、`news_card()`、`_display_cover()`、`exhibit_cards()`、`tutorial_card()`）。`public_news()` 自带 `select_related("author", "author__profile")`：列表每张卡片都要作者名，不 joined 一页 20 条要多 40 次查询 |
| `legacy/sanitize.py` | 正文富文本清洗、`<img>` 重写、文字截断与结果缓存 |
| `legacy/images.py` | 格式嗅探、裁切/缩放/转码、兜底图缓存、签名 URL 重生成 |
| `legacy/middleware.py` | IE1–4 的 `/legacy/…` → `/legacy-retro/…` 302 |
| `legacy/templates/legacy*/`、`static/legacy/legacy*.css`、`static/legacy/blank.gif` | 两套模板与样式；`static/legacy/old-browser.html` 是 80 落地页，`static/legacy/blank.gif` 是 retro 模板在用的小图（单文件，没有 `retro/` 子目录） |
| `legacy/tests.py` | 全量测试（含已不命中的 IE3/IE4 旧分支单元测试） |
| `deploy/legacy-http.md` | 明文入口的运维 runbook：生产 80 分流、测试 52604、nginx、自检 |
| `deploy/legacy-http.pre-rewrite.md`、`legacy/README.pre-rewrite.md` | 重写前的旧文档原文，只作史料 |

## 红线（改之前先读）

1. **只读**：页面视图同时挂 `@readonly`（限流）与 `@require_http_methods(["GET", "HEAD"])`；视图本身不写业务数据、不写 Cookie、不读登录态。新增视图照此办理（`views.image()` 只挂 `require_http_methods`，它有自己的图片限流）。
   - **风控不豁免 legacy**（2026-12-21 起）：`accounts.middleware.RiskGuardMiddleware` 对 `/legacy/`、`/legacy-retro/` 同样检查封禁并按匿名口径计分（R1 扫描路径 / R2 404 洪水）——不读 `request.user` / session（`risk._should_score()` 对 legacy 路径直接返回 True），所以响应仍是 `Vary: User-Agent` 而不含 `Cookie`，共享缓存不受影响；计分只写缓存桶，命中时才写 `RiskBan`（全站同一套风控台账，不是业务数据）。
   - **评分处置**：评分总开关关闭时跳过只读版的评分查询，已有封禁仍然生效。开启时，各档按各自开关独立处置。挑战档开启后，只读版不执行 PoW、不读通行 Cookie，改用与限流档相同的每分钟前缀额度（`risk_throttle_rpm`），即使限流档开关关闭也适用。这只限制频率，不能验证客户端完成了计算。限流档与主站共用计数；封禁档由中间件写入 `score_gate` 台账（1h→6h→1d）并返回旧版 403，不随小时桶清空解除。
   - **风险额度覆盖页面与兜底图**，先于下文的普通读取额度检查。超额时页面返回旧版 429，图片返回 200 占位图，两者均保留 `Retry-After` 和 `no-store`。已生效的封禁优先。IE 1–4 入口跳转仍先于风控执行，目标页面按同一策略检查。
   - 被封时中间件返回 `views.banned_response()` 渲染的 403：仍走 `_render`（retro 模板表 / IE3 GBK / IE4 降级 / CSP），带 `Retry-After`、`Cache-Control: no-store`——封禁按 IP，代理层不能缓存这个 403 给别人。`accounts/tests_risk_ban.py::LegacyReadonlyPathTests` 钉着这些约定。
2. **可见性只有一份**：查询一律走 `legacy/queries.py` 的 `public_news()` / `public_activities()`，它们内部用 `reviews.visibility.public_q()`；活动另加 `audience="public"` 与 `PUBLIC_ACTIVITY_TYPES`（`deliberation` / `exhibition` / `survey`）白名单。不要另写过滤条件。
3. **不引入现代前端技术**：零 `<script>`；HTML 4.01 Transitional；`legacy.css` 只用 CSS 2.1 + IE8 能识别的部分（无变量 / flex / grid / 圆角 / 阴影 / 双冒号伪元素，尺寸用 px）。IE5.5/6 的补丁集中在 `legacy.css` 末尾「IE6 象征性兼容」一节，用 `* html` 前缀隔离，别往基础层加。retro 用表格布局。
4. **富文本只走 `legacy/sanitize.py`** 的 `sanitize_legacy_html(html, own_hosts, ie3=...)`，不要用 `common/rich_text.sanitize_html()`（白名单放行 iframe/video/style）。`<img>` 用 `HTMLParser` 按属性改写，不要退回正则。改清洗逻辑时同步改 `sanitize.CACHE_TAG` 作废旧缓存结果（纯性能改写、输出逐字节不变时不改 `CACHE_TAG`，避免上线瞬间全量冷重算）；正文上限 `MAX_HTML_CHARS = 256KB`；正文结果缓存阈值 `CACHE_MIN_CHARS = 1024`（字符数），缓存键含 `ie3` / `retro` 标志互不污染。
5. **图片**：格式按文件头 `images.detect_format()` 判断（不看扩展名）。同源图内嵌；跨域图换「未自动加载 + 新窗口打开」的占位（服务端不代理）；同源但旧 IE 解不了的 WebP/AVIF 输出 `<picture><source 原图><img src=/legacy/img/<token>.jpg 兜底></picture>`；SVG/HEIC 等连兜底都转不了的才换文字占位；原图文件已丢则文字占位，不把 404 地址交给 `<img>`。所有 `<img>` 写真实 `width`/`height` 属性（IE6 只认属性像素），服务端只缩不放。
6. **图片位速查**（`images.py` 常量 / `queries.py` 决定用哪张）：

   | 位置 | 服务端动作 | 输出像素 | 页面框 |
   | --- | --- | --- | --- |
   | 新闻头条 | `crop_url(FEATURE_CROP)` 居中裁切 | 960×480 | 480×240 |
   | 列表缩略图 | `crop_url(THUMB_CROP)` 居中裁切 | 440×280 | 220×140 |
   | 新闻详情头图 | `scaled_url()` 只限宽 | ≤700，保比例 | 满宽画框 |
   | 正文图 | `scaled_url()` 只限宽 | ≤700，保比例 | 跟随文字流 |
   | 教程 / 展品封面 | `scaled_url()` 只限宽 | ≤520，保比例 | 固定封面框；教程列表复用新闻行 440×280 |

   `images.crop_url()` / `scaled_url()` / `scaled_fallback()` / `fallback_url()` 是唯一写尺寸、转码、缓存的地方；模板不临时算尺寸，CSS 只画框和对齐。新增图片位先定角色（固定框裁切还是限宽跟随）、复用现有函数、留「有图 / 有 JPEG 兜底 / 无图文字占位」三个分支。
7. **兜底图是缓存，不是站点数据**：在 `DATA_DIR/legacy-cache/`，文件名 `<token>.jpg`（40 位十六进制内容哈希，带源图 mtime+size）。按年龄清理（`CACHE_TTL_SECONDS = 7 天` + `PRUNE_GRACE_SECONDS = 1 天` 余量，`_prune()`；升级过渡期后的全目录扫描按 `PRUNE_SWEEP_INTERVAL_SECONDS = 60` 秒在进程内节流，marker 写入与过渡期判断不节流），渲染命中与 `/legacy/img/` 请求都会刷新 mtime（最多每小时一次）；不要挪进 MEDIA_ROOT。新生成的 URL 带 `?src=<b64url(rel)>&w=&h=&sig=`（HMAC-SHA256 截断，密钥 `LEGACY_IMAGE_SIGNING_KEY`，未配回退 `SECRET_KEY`）；缓存被清后 `views.image()` 验签并调 `images.regenerate_variant()` 重转；旧的无参数 URL 只查缓存，miss 即 404。改转码/缩放参数要 bump `images.ENCODER_VERSION`（缓存键含它）。
8. **状态码与缓存头**：200/404 → `public, max-age=60`；400/403/429 → `no-store`。页面限流复用主站 `common.throttles.PublicReadThrottle`（300/min，共用额度）；兜底图独立 `LegacyImageThrottle`（1200/min），额度用尽回 200 + 固定灰底 JPEG + `X-Legacy-Throttled: 1` + `no-store`，**不回空 body 的 429**。`_render()` 产出的响应都带 `Vary: User-Agent`（中间件 302 也补这个头；风控 403 同样经 `_render`）。`/legacy/` 下的 404 走 `views.not_found`，状态码 404，进 R2 计数。
9. **环境与页脚**：`SITE_ENV=test`（大小写不敏感）时页面顶部（含 404）挂 `.test-banner`；生产页脚有测试环境入口；HTTPS/明文入口按 `request.is_secure()` 切换（`settings.LEGACY_HTTP_PRODUCTION_URL` / `LEGACY_HTTP_TEST_URL`，可被同名环境变量覆盖）。页脚版本 chip +「更新日志」→ `/legacy/changelog/`（`common.changelog.changelog_history()`，最近 5 次发版，无内容给空状态）。`views.PRODUCTION_URL` / `TEST_ENV_URL` 与 `frontend/src/constants.ts` 是同一对值，`SiteEnvironmentTest` 会读那个文件比对字面值。横幅只能用 class：CSP 是 `style-src 'self'`。

## 自测

```bash
uv run python manage.py test legacy            # 整个 legacy app
uv run python manage.py test legacy.tests.LegacyCssCompatTest   # 只跑某个类
```

CI 的 backend 作业跑的是全量 `uv run python manage.py test`（`.github/workflows/ci.yml`）。

这些测试钉的是 HTML / CSS 的边界（`* html` 前缀、CSS3 禁用、尺寸属性、可见性、缓存头、清洗安全、IE1–4 导流）；Playwright 没有 IE 引擎，IE6/IE8 的真机观感只能在 XP 虚拟机上人工看。IE3/IE4 的旧降级分支虽已不生效，其单元测试仍保留、应继续通过。

## 常见坑（维护备忘）

- **`/legacy` 少了尾斜杠**：`config/urls.py` 的 `RedirectView` 301 到 `/legacy/`；`/legacy-retro`、`/legacy-new` 同理。`accounts/middleware.py` 的 `is_legacy_readonly_path()` 认 `/legacy`、`/legacy-retro`、`/legacy-new` 及子路径——加减入口名要同步这两处，否则 301 响应会带上设备 Cookie，共享缓存失效。
- **CSS 改了没生效**：样式链接带 `?v=<md5 前 8 位>`，`views._asset_version()` 在进程启动时算一次；改 CSS 要重启进程才换指纹（发版天然满足）。
- **兜底被写成了唯一路径**：改图片逻辑后 modern 浏览器也看不到图，检查模板是否还用 `<picture>`、`cover_mime` 是否为空（空 `type` 会让浏览器跳过 `<source>`）。
- **图片被压扁**：没有裁过的图（`article-hero` / `prose`）服务端已按原图比例写死宽高，CSS 里不能再只改宽度。
- **把站内图判成外链**：`views._own_hosts()` 由请求 Host、`ALLOWED_HOSTS`、`FRONTEND_URL` 组成；换域名或 IP 访问时要有其一覆盖新主机名。
- **手机窄屏样式**：只写在 `legacy.css` 末尾的 `@media only screen and (...)` 里，必须带 `only`（`MobileLayoutTest` 守着）；窄屏适配是实验性的，没有真机矩阵，别当「已验证支持手机」。
- **改完模板看不到变化**：本地 `runserver` 会缓存编译后的模板，重启服务再试。
- **`/legacy/` 下未匹配的路径**：走 `legacy/urls.py` 末尾的兜底路由，回 legacy 自己的中文 404 页，不会掉进 SPA 兜底。

## 文档

- 本文：legacy 的现状、红线与改动入口。
- [`deploy/legacy-http.md`](../deploy/legacy-http.md)：明文入口 / 生产 80 UA 分流 / 测试 52604 / HSTS 的运维 runbook。
- [`README.pre-rewrite.md`](README.pre-rewrite.md)、[`deploy/legacy-http.pre-rewrite.md`](../deploy/legacy-http.pre-rewrite.md)：2026-12-21 重写前的旧文档原文（带日期的工作日志、IE6/IE8 核对证据、安全审计经过），只作史料。
- 仓库的 `docs/`（ADR、指南）受 `docs-guard` 保护，只在 `documentation` 分支维护，不在代码分支里；`legacy/`、`deploy/` 下的 README 属于代码树，随代码走。
