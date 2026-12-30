# 旧浏览器精简版（`/legacy/`）

> 代码在仓库根目录 `legacy/`（Django app，服务端模板直出）。本文描述它对外的行为与改动时必须守住的约束。

## 是什么

给不支持现代 JS / CSS 的浏览器留一个**只读**入口：首页、关于、新闻、活动、教程、更新日志。目标浏览器分档：现代浏览器观感优先；**IE8 是旧浏览器的设计基线**（CSS 2.1、媒体查询不可用）；**IE6 是实际验收下限**——2026-12 起按 XP/IE6 真机截图逐页修到可读，不再是「象征性兼容」。2026-12 中再向下补了一层 **IE 5.01（Win2000 真机）**：`base.html` 用 `<!--[if lt IE 6]>` 条件注释加 IE5 专属 CSS（IE5 不认 `zoom`、不画无固定宽度的 inline-block、不支持 `margin:0 auto` 居中），只作用于 IE6 以下，不改 IE6+ 与现代浏览器的渲染。**IE 1–4 另有一层「复古前端」`/legacy-retro/`**（表格布局、独立样式）：访问 `/legacy/...` 会被 302 到 `/legacy-retro/...`，见下文「IE1–4 与复古前端」；其中 IE1–2 只做象征式兼容（与 IE3 同一套 GBK 输出）。

- 主站 SPA 在旧浏览器上会落到「请更换浏览器」提示页，提示下方新增「仍然进入精简版（只读，排版从简）」链接（`frontend/template.html`）；也可以直接访问 `/legacy/`。
- **双入口（2026-12）**：HTTPS 保留给现代浏览器；IE6/7 走明文 HTTP——生产 `http://8.153.145.175/legacy/`。test 环境 HTTPS 为 52603（复用生产 IP 证书），明文 52604 供 IE6 手工直连（也是明文页脚上「测试环境」的落点）。**页脚按当前页面协议切换入口**：HTTPS 页给 `https://…:52603/legacy/`，明文页给 `http://…:52604/legacy/`（`LEGACY_HTTP_TEST_URL` 可覆盖）。生产 IP 带 HSTS，现代浏览器会把 `http://…:52604` 升级成 `https://…:52604`，而该 vhost 只监听明文 → 400；但能进入明文页的 IE6/7 不认 HSTS，明文入口对它们有效。HTTP 只给只读页，不是整站明文；nginx、HSTS 与防火墙细节见仓库 [`deploy/legacy-http.md`](https://github.com/nhyzcms/club-management-website/blob/main/deploy/legacy-http.md)。
- **复古前端 `/legacy-retro/`（2026-12）**：表格布局 + `static/legacy/legacy-retro.css` 的旧版页面，内容与 `/legacy/` 同一套视图与可见性规则（模板在 `legacy/templates/legacy_retro/`，URL 命名空间 `legacy_retro`）。IE1–4 访问 `/legacy/...` 会由 `legacy.middleware.LegacyOldBrowserRedirectMiddleware` 302 到对应 `/legacy-retro/...`（保留子路径与查询串，响应带 `Vary: User-Agent`）；旧预览地址 `/legacy-new/...` 301 到 `/legacy-retro/...`；无尾斜杠的 `/legacy-retro` 301 到 `/legacy-retro/`。
- 不是第二套前端：不复制数据、不建缓存表、不写库、不碰账号。每个请求直接查主站同一个数据库，内容永远是活的。
- `/legacy` 少尾斜杠会 **301** 到 `/legacy/`（少了这条会掉进 SPA 兜底变成白屏）；`/legacy/` 下未匹配的路径回 legacy 自己的中文 404 页。`/legacy-retro/` 同理有自己的 404 页。
- 只接受 `GET` / `HEAD`，其余方法 405；浏览器直接 POST 还会先被 CSRF 中间件挡成 403。`HEAD` 与 `GET` 返回同样的响应头（200 时同样带 `Content-Length`，供缓存 / 下载器判断资源长度）；兜底图端点也遵守这条。
- **环境标识**：`SITE_ENV=test` 时页面最顶部挂 TEST 横幅（含「返回生产」链），404 页也挂；生产页脚给「测试环境」入口，test 不显示。页脚每个环境都有版本 chip 与「更新日志」入口（数据源与主站同一个 `common.changelog.changelog_entry()`；无内容时给空状态，不是 404）。HTTP 页面会按 `request.is_secure()` 改用 `LEGACY_HTTP_*` 地址，避免从 HTTP 点「返回生产」又跳回 HTTPS。

## 页面

`/legacy/` 与 `/legacy-retro/` 提供同一组页面（复古前端路径前缀换成 `/legacy-retro/`）：

| 路径（`/legacy/` 下） | 内容 |
|---|---|
| `/legacy/` | 首页：侧栏「社团概览」（成立时间 / **成员数**，取社员名册行数）+「小工具」（教程集锦入口），主栏最新新闻 / 活动；顶栏不含「教程」（从侧栏进入） |
| `/legacy/about/` | 关于页五个区块；全景块以文字说明代替（WebGL 在旧浏览器无解） |
| `/legacy/news/` · `/legacy/news/<id>/` | 新闻列表（搜索 `?q=`、分页 `?page=`）与详情 |
| `/legacy/activities/` · `/legacy/activities/<id>/` | 活动列表（`?type=deliberation|exhibition|survey`）与详情（展示选项与作品，不提供投票 / 投稿） |
| `/legacy/tutorials/` · `/legacy/tutorials/<id>/` | 教程列表与详情（文档下载走同源链接，不做内嵌预览） |
| `/legacy/changelog/` | 更新日志：最近 5 个版本（与主站同一份发行说明；无内容时给空状态） |

## 硬约束（改这个 app 前先读）

1. **只读、无状态**：不读 session、不写 Cookie、不写任何表。`MultiDeviceSessionMiddleware`、`PasswordChangeRequiredMiddleware`、`ValidityEnforcementMiddleware` 对 `/legacy`、`/legacy-retro`、`/legacy-new` 及其子路径整段豁免（`accounts/middleware.py:is_legacy_readonly_path()`）；响应不带 `Set-Cookie`，`Vary` 里也不出现 Cookie——否则共享缓存无法命中。**无尾斜杠的 `/legacy`、`/legacy-retro` 与 `/legacy-new` 也算只读路径**：漏掉这一跳，301 响应会带上设备 Cookie 与 `Vary: Cookie`，共享缓存从此命中不了入口。`Vary: User-Agent` 则是**所有页面都带**的（响应按 UA 分 IE3 / IE4 / 其他三套字节，见下），共享缓存按 UA 分键。**风控不豁免**（2026-12-21 起）：`/legacy/`、`/legacy-retro/` 按匿名口径计分（`RiskGuardMiddleware` 不读 `request.user` / session），被封网段访问返回 legacy 自己的 403 提示页（`Retry-After` + `Cache-Control: no-store`），且不会给响应加上 `Vary: Cookie`。旧浏览器不能运行主站的 PoW 挑战：challenge 档在 legacy 侧**不发挑战页**，改为共用同一份每分钟限流额度（`RiskPolicy.risk_throttle_rpm`，默认 60 次/分）；throttle 档的 429 同样走 legacy 自己的提示页（`Retry-After` + `no-store`，模板与 GBK 编码按 UA 沿用原有 retro / IE3 分支）。
2. **可见性不自己发明**：一律复用 `reviews.visibility.public_q()`。活动另加 `audience="public"` 与类型白名单（`deliberation` / `exhibition` / `survey`）——**征集（collection）匿名永远不出现**。自己抄一份过滤条件，迟早把草稿 / 待审 / 仅成员内容漏给游客。
3. **不用前端那套东西**：零 `<script>`、无 CSS 变量 / flex / grid / 圆角 / 阴影 / 双冒号伪元素；HTML 4.01 Transitional、全 px。标准页面样式集中在 `static/legacy/legacy.css`；复古前端用表格布局 + `static/legacy/legacy-retro.css`；IE3/IE4 兜底降级另有 `legacy-ie3.css` / `legacy-ie4.css`。
4. **富文本走 `legacy/sanitize.py`**：不要换成主站的 `common.rich_text.sanitize_html()`——那个白名单放行 iframe / video / style，旧浏览器用不上还扩大攻击面。`style` / `script` / `iframe` / `object` / `embed` / `video` / `audio` / `canvas` / `svg` / `noscript` 整块删除。图片按四种情况处理（富文本正文见 `legacy/sanitize.py`；封面 / 展品 / 教程封面同样走 `legacy/queries.py:image_box()`，判断口径只有这一份）：
   - 同源（相对路径，或主机名属于 `_own_hosts()` 的绝对地址）→ 原样内嵌，绝对地址归一成路径，老浏览器少做一次 DNS / 连接；
   - 跨域 → 「未自动加载 + 新窗口打开」的占位块，服务端不代理，也不泄露访客 IP；
   - 同源 WebP / AVIF → `<picture><source>` + `/legacy/img/<token>.jpg` JPEG 兜底：现代浏览器看原图，IE 全系落到兜底图（`legacy/images.py`）；IE3 分支（`sanitize_legacy_html(..., ie3=True)`）额外把 PNG/BMP/TIFF 也转 JPEG 兜底；
   - 同源 SVG / HEIC 等连兜底都转不了的格式 → 文字说明，不输出破图标。
   **2026-12 起图片尺寸由服务端先定**：封面 / 列表缩略图走服务端居中裁切（`crop_url()`，如头条 960×480、列表 440×280），正文图 / 头图 / 教程封面只限宽不放大（`scaled_url()`，≤700 / ≤520）；每个 `<img>` 都写真实 `width` / `height`（IE6 只认属性像素），兜底格式统一基线 JPEG（`/legacy/img/<token>.jpg`），格式一律按文件头判断、不看扩展名。数据库有路径但磁盘原图已丢时，正文换「原图已丢失」文字、封面类换「暂无封面 / 暂无配图」，不把 404 地址交给 `<img>`。完整角色表与四条不变量见仓库 `legacy/README.md`。
5. **响应头固定**：CSP `default-src 'none'; style-src 'self'; img-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`，外加 `X-Robots-Tag: noindex, nofollow`、`X-Frame-Options: DENY`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`，以及 `Vary: User-Agent`（按 UA 分 IE3 / IE4 / 其他三套字节；永远不要加 `Vary: Cookie`）。`Cache-Control` **按状态给**：200 / 404 是 `public, max-age=60`；**400 / 403 / 429 必须 `no-store`**——否则限流页 / 风控封禁页 / 错误页会被缓存分发给别的访客。兜底图端点单独设头：200 是 `public, max-age=604800`（7 天），404 是 `no-store` + `noindex`。
6. **限流分两条额度**：所有页面先过 `common.throttles.PublicReadThrottle`，与 `/about/`、`/panorama/` **共用同一份按 IP 的读额度**（300 次/分）；`/legacy-retro/` 页面同样走这套额度。超出回 legacy 自己的 429 提示页并带 `Retry-After`。兜底图按 `LegacyImageThrottle` 独立计额度（1200 次/分）——一页可能十几张图，与页面共用 300 次/分会把正常浏览打成 429；但也不能不限（那是无上限的磁盘读 + 首次同步转码入口）。

## IE1–4 与复古前端（`/legacy-retro/`，2026-12）

- **导流**：`LegacyOldBrowserRedirectMiddleware`（`legacy/middleware.py`，挂在 `MIDDLEWARE` 最前段、安全中间件之前）匹配 UA 里的 `MSIE 1.`–`MSIE 4.`；命中且路径是 `/legacy` 或 `/legacy/**` 时 302 到 `/legacy-retro` 的对应子路径（保留查询串），并 `patch_vary_headers(..., "User-Agent")`。IE5/5.5/6/7/8 与现代浏览器保持 `/legacy/` 原样输出。
- **旧预览地址**：`/legacy-new` 及 `/legacy-new/...` 由 `config/urls.py:legacy_new_redirect` 301 到 `/legacy-retro/...`（保留子路径与查询串）；裸 `/legacy-retro` 301 到 `/legacy-retro/`。
- **渲染**：复古前端沿用同一批视图（`legacy/retro_urls.py` 给视图挂 `request.legacy_retro = True`，`_render` 据此切到 `legacy_retro/` 模板并选 `legacy-retro.css`）。页面用表格布局；**IE1–3 输出 GBK 字节**（`Content-Type: text/html; charset=gb2312`，`meta` 同声明；GBK 是 GB2312 超集）、**IE4 为 UTF-8**。IE1–3 还会把页面类名去连字符、换单类名、把数字字符引用归一成命名实体，正文 PNG/BMP/TIFF 走 JPEG 兜底。**Netscape 3.04（`Mozilla/3.04 (Win95; U)`）** 也算一档：复古前端按 UA 给它 GBK 字节（深色面板用 `<font color>` 前景色），页面可读、中文在表格里正常换行。
- **`/legacy/` 的 IE1–4 降级分支只作兜底**：`views._is_ie3()`（匹配 `MSIE 1.`–`MSIE 3.`）/ `_is_ie4()` 仍保留（直接命中 `/legacy/` 且没被中间件转走时使用）：IE4 走单类名 HTML + `legacy-ie4.css`（去掉 `<img>` 的 `height` 属性）；IE1–3 走 GBK + 单类无连字符 HTML + `legacy-ie3.css`（由 `_tools/mk_ie3_css.py` 从 `legacy-ie4.css` 生成，改 IE4 CSS 后要重新生成）。IE1–3 不解析 `<style>`、`border`、宽高属性，布局用表格属性与外部 CSS 文本属性。
- **缓存**：`_render` 对所有 legacy / retro 响应都设 `Vary: User-Agent`（三套字节 + 内容按 UA 分键），绝不设 `Vary: Cookie`；测试 `HeaderTest.test_ie_user_agent_gets_same_document` 同时守着「IE6/IE8 与现代拿到同一份字节」。
- **nginx**：生产 443 / 生产 80 / 测试 52604 都必须显式代理 `/legacy-retro/` 与 `/legacy-new`，否则会落到 `location / { return 404; }` 或 SPA 兜底；片段与自检命令见仓库 [`deploy/legacy-http.md`](https://github.com/nhyzcms/club-management-website/blob/main/deploy/legacy-http.md)。

## 2026-11 安全加固（改代码前先读）

线上 v1.2.1 经过两轮审计；下面的约定改动前先对照 `legacy/tests.py` 里的回归测试。

1. **`<img>` 必须按属性解析，不能按正则改字符串**：`legacy/sanitize.py` 用标准库 `html.parser` 取属性、只替换 `<img>` 自己的字节。旧实现用正则截整段再拼 `src`，属性值里出现 `src=` 会提前闭合属性，把 `onerror` 变成真事件属性——存进正文即可对匿名访客触发存储型 XSS。
2. **写回地址前先验原始值**（`_unsafe_url` / `_safe_path`）：反斜杠、控制字符、`//host`、userinfo、同源双斜杠一律不给链接，降级为占位块。只看 `urlsplit().netloc` 挡不住这些。
3. **搜索词含控制字符直接 400**：线上 PG 的文本字段不收 NUL，`?q=%00` 会在 `ILIKE` 处抛 `ValueError` → 匿名 500；视图层先拒，别指望数据库兜。
4. **正文清洗有 CPU 上限、结果复用**：入口按 `MAX_HTML_CHARS`（256KB）在标签边界截断并补一行说明；4KB 以上的结果按「正文 + 本站主机名」哈希缓存 7 天。**改清洗逻辑时把 `CACHE_TAG` 一起改**，否则旧结果还会被命中。整块删除（script / style / …）是线性扫描，不是可能超线性的正则。
5. **兜底图先判像素再解码**：`MAX_PIXELS`（40MP）在 `Image.open()` 之后、`load()` 之前判掉——12000×12000 的 WebP 只有几百 KB，解码却要 GB 级内存，而转码发生在请求线程；`MAX_SOURCE_BYTES`（24MB）只挡体积。临时文件用 `tempfile.mkstemp` 唯一名，多 worker 并发转码不会互相覆写。

缓存文件在 `CLUB_DATA_DIR/legacy-cache/`：token 含源图纳秒精度 mtime + size（源图换了 URL 就换；缓存 miss 时只有 token 与当前源版本一致才重建，旧 URL 不会把新图写进旧缓存键），按年龄保留 7 天 + 1 天余量（不按张数淘汰；页面命中与图片请求会刷新 mtime，仍被引用的图不会进删除窗口）。**它是可重建缓存，不是站点数据**——别挪进 `MEDIA_ROOT` 当内容发；生产用 Redis 时给缓存后端设 `allkeys-lru`，避免正文缓存把内存顶死。

## IE8 兼容性基线

- 服务端**不按 UA 分流**：IE8 与现代浏览器拿到同一份字节（只有 IE1–4 走降级分支（IE1–3 共用 IE3 分支、IE4 独立），且 IE1–4 还会被 302 到 `/legacy-retro/`）；兼容靠「CSS 2.1 + 未知元素降级」，不用 polyfill。
- 媒体查询只写在 `legacy.css` 末尾，且必须带 `only`（`@media only screen and (...)`）——IE8 不认识媒体查询，会把整块丢弃，桌面渲染因此不受影响。
- 列表末项用 `.last` 兜底类，且**不能与 `:last-child` 写在同一个选择器列表**：IE8 遇到不认识的选择器会丢弃整条规则，兜底类会一起失效（`legacy.css` 里已拆成两条）。
- `<picture>` 只是渐进增强：图片的兜底必须永远写在 `<img src>` 上（IE8 把 `picture` / `source` 当未知元素、忽略 `srcset`）。
- `<figure>` / `<figcaption>` 必须显式 `display: block`，否则图注会并到图片右边。

完整逐项核对表（含微软 CSS 兼容文档与 caniuse 出处）在仓库 `legacy/README.md` 的「IE8 兼容性核对」一节。

## 样式与缓存

- CSS 链接带内容指纹 `?v=<md5 前 8 位>`，由 `legacy/views.py:_asset_version()` 在进程启动时算一次（`legacy.css` / `legacy-retro.css` / `legacy-ie4.css` / `legacy-ie3.css` 各有指纹）。nginx 对 `/static/` 下非哈希文件给 7 天缓存，所以**改 CSS 要重启进程**（发版天然满足）才会换指纹；本地 `runserver` 也会缓存编译后的模板，看不到变化先重启。
- 手机窄屏适配只写在 CSS 末尾的 `@media only screen and (...)` 里。`only` 不能省：不认识媒体查询的旧浏览器会把整块丢掉，桌面 IE8 的渲染因此完全不受影响。这部分是**实验性**的，没有真机矩阵，别写成「已验证支持手机」。

## 测试与新增页面

```bash
uv run python manage.py test legacy
```

新增一个页面四步：

1. `legacy/queries.py` 加查询（复用 `public_*()` 的过滤链，别新写 `filter()`）。
2. `legacy/views.py` 加视图：`@readonly`（限流）+ `@require_http_methods(["GET", "HEAD"])` + `_render()`（用 `render_to_string`，不要用 `render(request, ...)`——后者会跑 context processors，可能给访客种下 session）。
3. 模板 `legacy/templates/legacy/<name>.html` + `legacy/urls.py` 加一行；导航在 `base.html`。复古前端同步：`legacy/templates/legacy_retro/<name>.html` + `legacy/retro_urls.py` 加一行。
4. `legacy/tests.py` 至少三条：公开内容出现 / 非公开内容不出现 / 响应头与无 Cookie。

`legacy` app 没有模型与迁移，注册只需 `INSTALLED_APPS` 加 `legacy` 与 `config/urls.py` 挂载（**必须排在 SPA 入口之前**；服务端只认白名单前缀，没有 catch-all 可吞）。仓库内的实现笔记见 [legacy/README.md](https://github.com/nhyzcms/club-management-website/blob/main/legacy/README.md)。
