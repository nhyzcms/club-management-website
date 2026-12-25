> **存档 · 不要当现状读。** 这是 2026-12-21 重写前的旧 README，已被 [README.md](README.md) 取代；以下标题和正文为原文，未作改动。文中「现状 / 目前 / 新增」均指当时，带日期的小节只作史料（真机核对表、安全审计经过、旧版浏览器分支的来龙去脉）。

# legacy — 旧浏览器只读版

服务端直出的纯 HTML 页面（`/legacy/`），给不支持现代 JS/CSS 的浏览器看
"新闻 / 活动 / 教程 / 关于"。不是第二套前端，**不复制数据、不写库、不碰账号**。

目标浏览器分四档（2026-12 起）：**现代浏览器观感优先**；**IE8 是旧浏览器的设计基线**
（CSS 2.1、无媒体查询）；**IE6 是实际验收下限**——只在测试环境的明文 http 可达，
但已按 XP/IE6 真机截图逐页修到可读，不再是"象征性兼容"；**IE5/IE4/IE3**
另有服务端降级分支（见下文「旧版浏览器分支」），按各自真机探针实测结果单独生成；
**IE1/IE2** 只做象征式兼容，走 `/legacy-retro/` 并与 IE3 一样使用 GBK 字节输出。

## 红线（改这个 app 前先读）

1. **只读**：视图只接 `GET`/`HEAD`，不读 session、不写 Cookie、不写任何表。
   新增视图必须套 `@readonly`（限流）+ `@require_http_methods(["GET", "HEAD"])`。
2. **可见性不自己发明**：一律复用 `reviews.visibility.public_q()`，
   活动再加 `audience="public"` 与类型白名单（征集不出现）。
   抄别的条件 = 迟早把草稿/待审/仅成员内容漏给游客。
3. **不用前端那套东西**：零 `<script>`，CSS 不用变量 / flex / grid / 圆角 / 阴影 /
   双冒号伪元素，HTML 4.01 Transitional，全 px。改样式先看 `static/legacy/legacy.css` 头注释。
4. **富文本走 `legacy/sanitize.py`**，不要用 `common/rich_text.sanitize_html()`
   （那个白名单放行 iframe/video/style，旧浏览器用不上还扩大攻击面）。
5. **图片按四种情况处理**（见 `legacy/sanitize.py`）：同源（含写成
   `http://<本站>/media/…` 的绝对地址，会改写成路径）原样内嵌；跨域换成
   "未自动加载 + 新窗口打开"的占位块，服务端不代理；同源但 IE 全系解不了的
   格式（WebP/AVIF）包成 `<picture><source type=…><img 兜底>` —— 能解的浏览器
   看原图，解不了的看 `/legacy/img/<token>.jpg` 兜底（见 `legacy/images.py`），
    **不要一刀切成文字说明**，那会把现代浏览器也一起降级；连兜底都转不了的
   （SVG/HEIC）才换成文字说明。IE3 分支额外把 PNG/BMP/TIFF 也按「转 JPEG 兜底」
   处理（`sanitize_legacy_html(..., ie3=True)`，服务端转码、不要求现代浏览器降级）。
   封面/展品/教程封面同样走 `queries.image_box()`，判断口径只有这一份。
   **格式按文件头判断，不看扩展名**（上传图常被改名：`.jpg` 里可能是 WebP，
   反过来也有）；只有文件读不到时才退回扩展名，见 `images.detect_format()`。
   数据库里还留着路径、磁盘原图却已被删：`queries._file_url(..., require_exists=True)`
   直接返回空，正文图换成「原图已丢失」文字占位（不把 404 地址交给 `<img>`），
   封面/展品/教程退回「暂无封面 / 暂无配图」占位。
6. **兜底图是缓存文件，不是站点数据**：存在 `CLUB_DATA_DIR/legacy-cache/`，
   token 带源图 mtime+size，源图换了 URL 就换；别把它挪进 MEDIA_ROOT 当内容发。
   寿命与引用它的 HTML 对齐：按年龄保留 `images.CACHE_TTL_SECONDS`（7 天）+ 1 天余量，
   **不按张数淘汰**；页面渲染命中与 `/legacy/img/` 请求都会刷新 mtime（最多每小时一次），
   仍被引用的图不会进删除窗口。升级后的第一轮只写 `.age-prune-v1` 标记、不删旧文件，
   给存量 HTML 留一个 TTL 的过渡期。
   路线 B：新页面生成的兜底图 URL 自带 `src/w/h/sig`（HMAC，见 `images.variant_url()`），
   缓存文件被清理后图片端点验证签名并按需重转；旧的无参数 URL 只查缓存，交给 7 天过渡期。

## 图片处理总框架（2026-12）

一句话：**服务端先定像素，模板给两套标签，CSS 只画框和对齐。**
模板里不临时算尺寸，CSS 不负责老浏览器的兼容，二者只消费服务端已经算好的结果。

### 三条线

```text
FileField / Attachment
  → 角色（头图 / 列表缩略图 / 正文图 / 教程或展品封面）
  → 格式（detect_format 按文件头判断）
  → 加工（crop_url / scaled_url / scaled_fallback）
  → 缓存（DATA_DIR/legacy-cache/<token>.jpg）
  → 模板（picture / img / 文字占位）
  → CSS（定框 + 对齐）
```

- `images.py`：唯一写尺寸、转码、缓存的地方，提供 `detect_format()`、`crop_url()`、
  `scaled_url()`、`scaled_fallback()`、`fallback_url()`。
- `queries.py`：封面链路，`image_box()` 判格式，`news_card()` / `_display_cover()` /
  `exhibit_cards()` / `tutorial_card()` 决定每个位置的尺寸。
- `sanitize.py`：正文链路，只改写 `<img>`，不负责页面版式。
- `views.py`：新闻详情头图在视图层组合「格式兜底 + 限宽」。
- `legacy.css`：图片框和对齐；IE6 只消费 `<img>` 的属性像素。

### 角色表

| 位置 | 服务端动作 | 输出像素 | 页面版式 |
| --- | --- | --- | --- |
| 新闻头条 | `crop_url(FEATURE_CROP)` 居中裁切 | 960×480 | `.feature-media` 480×240 |
| 列表缩略图 | `crop_url(THUMB_CROP)` 居中裁切 | 440×280 | `.thumb` 220×140 |
| 新闻详情头图 | `scaled_url()` 只限宽 | ≤700，保持比例 | `.article-hero` 满宽画框、居中 |
| 正文图 | `scaled_url()` 只限宽 | ≤700，保持比例 | `.prose img` 跟随文字流、左对齐 |
| 教程 / 展品封面 | `scaled_url()` 只限宽 | ≤520，保持比例 | 固定封面框；教程列表复用新闻行 440×280 |

> 头图是「文章封面」，需要满宽画框；正文图是「内容的一部分」，跟着文字流走。
> 二者观感不同是角色差异，不是两套缩放逻辑。

### 四条不变量

1. **旧浏览器只认属性像素**：每个 `<img>` 都写真实 `width` / `height`，IE6 靠它排版；
   现代浏览器再用 CSS 覆盖，不反过来依赖 CSS 给 IE6 算尺寸。
2. **现代浏览器多拿一张原图**：只有实际格式是 WebP / AVIF 才输出
    `<picture><source type=… srcset=原图><img src=/legacy/img/<token>.jpg …></picture>`；
    IE1–4 由 `LegacyOldBrowserRedirectMiddleware` 统一 302 到 `/legacy-retro/...`
    （新表格前端；IE1–3 用 GBK，IE4 用 UTF-8）；`/legacy-new/...` 旧预览地址 301 到
    `/legacy-retro/...`。旧 `/legacy/` 的 IE4/IE3 降级输出与 `legacy-ie4.css` /
    `legacy-ie3.css` 仍保留作单元测试和兜底；其余浏览器仍拿到同一份 HTML。
3. **服务端只缩不放**：正文图和头图不放大，小图保持原始像素；只有固定框裁切会先等比盖满。
4. **失败必须有可见出口**：缺原图、SVG/HEIC 转不了、转换失败、图片额度用尽，
   都要落到文字或占位 JPEG，不能把 404 地址或空 body 交给 `<img>`。

### 浏览器分档

| 浏览器 | 实际拿到 | CSS 行为 |
| --- | --- | --- |
| 现代浏览器 | `<picture>` 的 `<source>` 原图 | `max-width:100%` 正常缩放 |
| IE9–11 | 忽略 `<picture>`，只显示 `<img>` JPEG | 认 `max-width` |
| IE7/8 | 同上，JPEG | 基础层 `html>body` 的 `max-width`（不认媒体查询） |
| IE6 | 同上，JPEG | 不认 `max-width`，只按属性像素 + `* html` 补丁 |
| IE5/IE5.5 | 同上，JPEG | 只有 `base.html` 的内联补丁；不认媒体查询 |
| IE1–4 | `/legacy/...` 302 到 `/legacy-retro/...`；IE1–3 为 GBK，IE4 为 UTF-8 | 表格布局 + `legacy-retro.css` |
| IE4（旧 `/legacy/` 降级，仅兜底） | 单类名 HTML（多类名会被 IE4 忽略）+ `legacy-ie4.css` | 无 `float`/定位/inline-block/@media，图片高度属性会被去掉 |
| IE1–3（旧 `/legacy/` 降级，仅兜底） | GBK 字节 + 单类无连字符 HTML + `legacy-ie3.css` | 不认 `<style>`、`border`、宽高、PNG/BMP；用表格与外部 CSS 文本属性 |

## 旧版浏览器分支（2026-12 增补）

- **IE1–4 / retro**：`LegacyOldBrowserRedirectMiddleware` 把 `/legacy`、`/legacy/...`
  302 到 `/legacy-retro` 对应子路径（保留查询串）；`/legacy-new` 及其子路径 301
  到 `/legacy-retro/...`。`/legacy-retro/` 页面用表格布局和 `legacy-retro.css`，
  IE1–3 走 GBK，IE4 走 UTF-8。nginx 必须同时代理 `/legacy-retro/` 与 `/legacy-new`。
- **IE5/IE5.5**：仍使用标准 HTML + `legacy.css`，由 `base.html` 的
  `<!--[if lt IE 6]><style>` 内联补丁覆盖宽度/浮动问题；IE6 走标准 HTML 加
  `legacy.css` 末尾的 `* html` 补丁。两者共享标准页面的 HTML，因此不需要 UA 分支。
- **IE4**：`views._is_ie4()` 只匹配 UA 里的 `MSIE 4.`；页面带单类名 class、去掉
  `<img>` 的 `height` 属性、链接 `legacy-ie4.css`。IE4 不认多类名、`inline-block`、
  `position`、`@media`，所以降级样式只用 CSS1 单类/标签选择器。
- **IE1–3**：`views._is_ie3()` 匹配 `MSIE 1.` / `MSIE 2.` / `MSIE 3.`；响应以 GBK
  字节写出（页面 `meta`/响应头声明 gb2312，GBK 是超集），旧 `/legacy/` 降级页链接
  `legacy-ie3.css`。降级 HTML 会把
  类名去连字符、换成单类、把数字字符引用归一成命名实体/字符、用 `<hr>` 补分隔线；
  正文里 PNG/BMP/TIFF 走 JPEG 兜底（`sanitize_legacy_html(..., ie3=True)`）。
  IE3 不解析 `<style>` 和 `border`/`width`/`height`，布局用表格属性（`bgcolor`、
  `width`、`cellpadding`）和外部 CSS 文本属性完成。`legacy-ie3.css` 由
  `_tools/mk_ie3_css.py` 从 `legacy-ie4.css` 生成，改 IE4 CSS 后要重新生成。
- **缓存**：`_render` 对 IE4/IE3 分支的输出加 `Vary: User-Agent`，避免公共缓存把
  降级页发给现代浏览器（或反过来）；IE6/IE8 和现代浏览器仍拿到相同 HTML，
  内容测试会验证这一点。

### 新增一个图片位的检查顺序

1. 先定角色：固定框裁切，还是限宽跟随内容？
2. 再定像素：框多大、2 倍图多大、移动端上限多少？
3. 复用现有函数，不新写缩放/裁切逻辑；格式判断一律交给 `images.detect_format()`。
4. 模板必须留三个分支：有图 / 有 JPEG 兜底 / 无图文字占位。
5. 测试三个边界：原图文件缺失、WebP（或改名成 jpg 的 WebP）、IE6 属性尺寸。
6. 缓存键要能失效：尺寸或编码参数变了，旧缓存必须换掉。

### 缓存 miss：签名 URL 重转（路线 B）

缓存文件被清理（迁移、磁盘清理、手工删除）后，新页面里的兜底图 URL 仍然可用：

```text
/legacy/img/<token>.jpg?src=<b64url(rel)>&w=700&h=0&sig=<hmac>
```

- `rel` 是 MEDIA_ROOT 下的相对路径，`w/h` 是生成参数，`sig` 是 HMAC-SHA256 截断值，
  密钥优先取 `LEGACY_IMAGE_SIGNING_KEY`，未配置回退 `SECRET_KEY`。
- `views.image()` 先查缓存；miss 时校验签名，通过后调用
  `images.regenerate_variant()` 按源文件重转，再按正常缓存文件返回。
- 旧的无参数 `/legacy/img/<token>.jpg` 仍然只查缓存；miss 就是 404，
  给部署前的存量 HTML 留 7 天过渡期。
- 签名不通过、源文件丢失、尺寸越界一律 404 `no-store`，不会因为参数去读任意文件。

## 环境标识：同一个镜像跑生产与 test

`deploy/test/` 那套 compose 与生产用同一个镜像，只靠环境变量 `SITE_ENV=test` 区分。
legacy 因此要在页面上把「你在哪」说清楚，否则读者分不清自己看到的是不是真站：

- **test 环境**（`SITE_ENV` 大小写不敏感，见 `views._site_env()`）在页面最顶部挂
  `.test-banner`：`TEST` 徽标 +「测试环境 · 数据与生产隔离 · 请勿录入真实数据」+
  「返回生产 →」。404 页也挂——测试环境里最容易撞见的就是 404。
- **生产**页脚给一个 `.footer-test-env` 链接，指向 test 环境的 `/legacy/`（`TEST_ENV_URL`，
  HTTPS `52603`）；test 环境不显示它。
- 页脚每个环境都有版本 chip（发布版 `v1.4.1`，开发版 `v1.4.1+3`，规则与主站
  `formatVersion()` 一致）和「更新日志」入口，链到 `/legacy/changelog/`：**最近 5 次发版**
  （`common.changelog.changelog_history()`，与主站「更新日志」同一个数据源）；老镜像里
  还没有 `changelog_history.json` 时自动退回当前一版。没有内容时给空状态而不是 404
  （「这一版没写说明」不该看起来像页面挂了）。

两个 HTTPS 地址写在 `views.py` 顶部（`PRODUCTION_URL` / `TEST_ENV_URL`），与
`frontend/src/constants.ts` 是同一对值；`SiteEnvironmentTest` 会读那个文件比对字面值，
改一边忘了另一边会当场失败。HTTP 页面在 `_site_meta(request)` 里按协议切换入口：
「返回生产」用 `settings.LEGACY_HTTP_PRODUCTION_URL`（明文 80），「测试环境」用
`settings.LEGACY_HTTP_TEST_URL`（明文 52604 的 `/legacy/`）；HTTPS 页面则指向
`TEST_ENV_URL` 对应测试站的 `/legacy/`。这样 IE6/7 从 HTTP 页面点两个入口都不会
跳回 TLS；HSTS 只影响现代浏览器，它们不会进入明文页。
横幅只能用 class——CSP 是 `style-src 'self'`，内联样式会被拦。

## 首页侧栏小工具（2026-12）

首页侧栏新增「小工具」卡，放 `教程集锦` 入口（整行可点，与主站侧栏同一观感）。

## 2026-11 安全审计后的约定

审计报告打的是线上 1.2.1。下面每一条都配了回归测试，改这些代码前先看测试名。

1. **`<img>` 必须按属性解析，不能按正则改字符串**（`sanitize.py`）。
   旧实现用 `<img[^>]*>` 切出整段、再用第一个 `src=` 拼回去：属性值里出现
   `src=`（例如 title/alt 里）就会提前闭合属性，`onerror` 变成真事件属性 ——
   存进正文即可对全部匿名访客触发（CSP 在 IE9/10/11 也不强制 `script-src`，而
   legacy 的读者正是这批浏览器）。现在用 `html.parser.HTMLParser` 取属性，
   只替换 `<img>` 自己那一段字节，属性值一律转义后重写。
2. **写回地址前先验原始值**（`_unsafe_url` / `_safe_path`）：反斜杠、制表符/回车、
   `//host` 这几种在浏览器里都会被解释成「去别的站取图」，只看 `urlsplit` 的
   netloc 会漏。任何含控制字符、引号、尖括号或反斜杠的地址一律不给链接。
3. **搜索词里的控制字符直接 400**：线上 PG 的文本字段不收 NUL，`?q=%00`
   会在 `ILIKE` 处抛 `ValueError` → 匿名 500。视图层先拒（`_CONTROL_CHARS`），
   别指望数据库兜。
4. **缓存头按状态给**：页面只有 200/404 用 `public, max-age=60`；429/400 是
   「本次请求」的结果，必须 `no-store`，否则限流页会被缓存分发给别的访客。
   图片端点额度用尽时**不回 429**，改回 200 + 固定灰底 JPEG +
   `X-Legacy-Throttled: 1` + `no-store`：`<img>` 拿到空 body 的 429 只会破图。
   兜底图端点（`/legacy/img/<token>.jpg`）单独计额度（`LegacyImageThrottle`，
   1200/min）：一页十几张图，跟页面共用 300/min 会把正常浏览打成 429，
   但也不能完全不限流（那是无上限的磁盘读 + 首次同步转码入口）。

5. **清洗是纯 CPU，正文必须有上限、结果必须复用**（`sanitize.py`）。
   2026-11 二审（artex 复测）指出：含表格/列表的真实排版清洗耗时超线性
   （256KB 0.5s、512KB 1.8s、1MB 8s），而每个请求都要重跑一遍 bleach + 属性改写；
   仓库默认单 worker 且 ASGI 下同步视图串行，一篇长稿被几个读者同时打开就能顶死整站。
   现在入口先按 `MAX_HTML_CHARS = 256KB` 在标签边界截断（末尾补
   `.legacy-truncated` 说明），4KB 以上的结果按「正文 + 本站主机名」的哈希
   存进 Django cache（7 天）。**改清洗逻辑时把 `CACHE_TAG` 一起改**，否则旧结果还会被命中。
   生产用 Redis 时给 `maxmemory-policy` 设 `allkeys-lru`：缓存键是正文哈希，理论上
   有发稿权的人可以塞很多长文把内存顶起来，TTL + LRU 是兜底。
6. **清洗前的整块删除要线性扫描**（`_strip_blocks` / `_strip_comments`）。
   原来的 `<(script|style|…).*?</\1>` 正则遇到成堆未闭合的开始标签是
   O(N × 文长)（275KB 实测 21 秒）。现在找开始标签 → 找对应结束标签，一次扫完。
   写入侧 bleach 本来就会把 `<script` 转义，这道闸是防历史脏数据与其它写入路径。
7. **兜底图先看像素再看字节**（`legacy/images.py`）。`MAX_SOURCE_BYTES` 只挡体积：
   12000×12000 的 WebP 只有几百 KB，解码要 ~2.3GB（实测），而转码发生在请求线程。
   现在 `MAX_PIXELS = 40MP`（与 `news.thumbnails.MAX_COVER_PIXELS` 对齐），
   `Image.open()` 之后、`load()` 之前就判掉。临时文件用 `tempfile.mkstemp`
   生成唯一名字：多 worker 会对同一张源图同时首次转码，固定 `<token>.tmp` 会互相覆写。

## IE8 兼容性核对（2026-11，按官方文档逐项对过）

基线不是"看着能跑"：下面每行都有出处，改样式/模板前对照着看。出处只有两份——
微软官方的 CSS 兼容表（MSDN *CSS Compatibility and Internet Explorer*，`cc351024`，
IE8 时代原文，现站已下架，存档：
`https://web.archive.org/web/20120101000000id_/http://msdn.microsoft.com/en-us/library/cc351024(v=vs.85).aspx`）
和 caniuse 的 `css-sel3` / `css-mediaqueries` / `html5semantic` / `picture` 数据集。

| 我们用到的 | IE8 | 依据 | 本仓库的处理 |
| --- | --- | --- | --- |
| CSS 2.1 全部（float / inline-block / position / line-height / 表格 / `zoom:1`） | 支持 | 官方表开头：IE8 "fully compliant with the CSS 2.1 specification" | 样式基本只用这一层 |
| `display: inline-block` | 支持 | 官方表 `display` 行：IE8 = Yes（IE7 及以下 Partial） | 分页、徽标、chip 都用它 |
| `min/max-width`、`min/max-height`、`overflow-x` | 支持 | 官方表：IE7 起 Yes | 图片缩放全靠 `max-width/max-height + width/height:auto`（没有 `object-fit`） |
| `inherit` 关键字 | 支持（IE8 起） | 官方表：IE5–7 = No，IE8 = Yes | `.btn-mini` 的 `font-family: inherit` |
| 媒体查询 `@media screen and (max-width:…)` | **不支持** | 官方表 "Media Queries … supported in Internet Explorer 9"；caniuse `css-mediaqueries` IF8 = partial | 窄屏样式写在文件末尾两个 `@media only screen and (…)` 里，带 `only` 让 IE8 整块丢弃 |
| `:last-child` / `:nth-child` / `:not()` 等 CSS3 选择器 | **不支持** | 官方表：IE5–8 全 No，IE9 起 Yes；caniuse `css-sel3`：IE7/8 只有 `~` 和 `[attr^=]` 系 | 列表末项一律有 `.last` 兜底类；**兜底类不能和 `:last-child` 写在同一个选择器列表里**——IE8 遇到不合法选择器会丢弃整条规则，`.last` 会跟着失效（`legacy.css` 里已拆成两条） |
| `border-radius` / `box-shadow` / `text-shadow` / `opacity` / `rgba()` / `transform` / flex / grid / `rem` / `calc` / `::before` | 不支持 | 官方表对应行 IE8 = No（CSS3 部分才支持） | 一条都没用；圆角/阴影一律用边框和底色代替 |
| `<picture>` + `<source srcset>` | **全系 IE 不支持** | caniuse `picture`：IE6–11 全部 `n`；caniuse `html5semantic`：IE8 把新元素当 unknown element（partial，缺默认样式） | 只当"能解的浏览器多拿一张原图"的渐进增强：IE8 把 `picture`/`source` 当未知元素、忽略 `srcset`，内层 `<img>` 照常显示 → 图的兜底必须永远写在 `<img src>` 上 |
| `<figure>` / `<figcaption>` | 未知元素，无默认 display | caniuse `html5semantic` note：partial 指缺默认样式，"manually setting the default `display` value" 即可 | `.prose figure`/`.prose figcaption` 显式写 `display: block`，否则图注会并到图片右边 |
| `placeholder` / `required` / `type=search` 等 HTML5 表单 | 不支持 | caniuse `forms` | 一个没用；搜索框靠 `.search-input` 的 `padding` |
| 文档模式 | — | IE8 按 doctype 选模式 | `base.html` 用 HTML 4.01 Transitional **带 system identifier**（进标准模式），另加 `X-UA-Compatible: IE=edge`（在 IE8 上等价于 IE8 标准模式） |

结论：`/legacy/` 在 IE8 上是"CSS 2.1 + 未知元素降级"，不会白屏，也不用 polyfill；
真正的红线只有两条 —— **别用 CSS3 选择器兜底列表**、**别把图片的兜底从 `<img>` 挪走**。

## IE6/7：双入口（2026-12）

legacy 同时保留 HTTPS 和 HTTP 两条入口：

| 环境 | HTTPS（现代浏览器） | HTTP（IE6/7） |
| --- | --- | --- |
| 生产 | `https://8.153.145.175/legacy/` | `http://8.153.145.175/legacy/` |
| 测试 | `https://8.153.145.175:52603/legacy/` | `http://8.153.145.175:52604/legacy/` |

**页脚按当前页面协议链接对应列**：HTTPS 页链 HTTPS 列，HTTP 页链 HTTP 列
（`LEGACY_HTTP_TEST_URL` 指向 52604 的 `/legacy/`）。生产 IP 的 HSTS 会把现代浏览器的
明文入口升级成 `https://…:52604/`，但能进入明文页面的 IE6/7 不认 HSTS，明文入口对它们有效。

HTTP 只给 legacy 只读页，不是整站明文；测试的 `/legacy/` 仍走 Basic（页面、
legacy CSS、图片都要求同一组测试账号），只是传输换成明文。nginx、防火墙和
HSTS 注意事项见 [`deploy/legacy-http.md`](../deploy/legacy-http.md)。

**80 上按 UA 分流（2026-12）**：IE6/7 连 TLS 1.2 都开不了（443 实测只收 TLS 1.2+，XP 最高
TLS 1.0），所以「在 HTTPS 页面里给旧浏览器提示再跳 legacy」对它们等于不存在——
`frontend/template.html` 里那段 `#legacy-notice` 只服务 IE9–11 / 老 Firefox。IE6 能到的只有
明文 80，因此 80 上：老 UA（`MSIE [1-8]`、`Trident/[4-7]`、`Opera/[89]`、`Firefox/3`）
`302 /old-browser/`，落地页 `static/legacy/old-browser.html`（HTML 4.01、GB2312/GBK
编码、纯 HTML 属性与表格布局、零外部请求、不含 `<style>`）给说明和「进入精简版」按钮；
IE1–3 不认 UTF-8，统一用 GBK 输出；IE3 不认 `<table align="center">`、IE4/IE5 不认 `margin:auto`，用外层 100% 表格 + `<td align="center">` 包住 620px 内层表格居中；
IE3 解析 `<style>` 不完整，不能依赖无单位 `line-height`；其余 UA 保持 301 到 HTTPS；`/legacy/` 与
`/static/legacy/` 用 `^~` 先命中，老浏览器不会在去 legacy 的路上被拦回来。分流响应带
`Vary: User-Agent`，否则 301 会被缓存给所有 UA。nginx 片段见
[`deploy/legacy-http.md`](../deploy/legacy-http.md)。

本节下面的 XP/IE6 截图和 CSS 结论仍是验收依据：图片比例、两栏起点、封面裁切都按
IE6 的结果定 API（服务端预缩/裁切、`<img>` 写死像素）。IE7/8 认基础层的
`html>body` 缩放规则，IE6 不认、仍按 `<img>` 属性排版。

它在开发流程里曾是**实际验收下限**：测试环境里逐页对过 XP/IE6 截图，图片比例、
两栏起点、封面裁切都按 IE6 的结果定 API（服务端预缩/裁切、`<img>` 写死像素）。
理由很实际——IE6 一旦能打开，观感问题最刺眼，也最能暴露「靠 CSS 缩放」这类不可移植的做法。

IE7/8 的缩放通道（2026-12 已补）：**它们既不认媒体查询、也不认 IE6 的 `* html`**，所以
`.article-hero` / `.prose` / `.exhibit-media` / `.media-box` 的缩放规则同时写在基础层，
选择器统一以 `html>body` 开头——IE7/8 认 CSS 2.1 子选择器，IE6 不认、整条丢弃，仍按
`<img>` 属性排版。展品封面不再被 `overflow: hidden` 裁掉右边，正文图在 1000 窗下
也不会穿出栏框。

依据仍是官方表（`cc351024`，列依次为 IE5 / 5.5 / IE6 / IE7 / IE8 / IE9）：

| 我们用到的 | IE6 | 依据 | 本仓库的处理 |
| --- | --- | --- | --- |
| `max-width` / `min-width` / `max-height` / `min-height` | **不支持** | 官方表四行都是 No,No,No,Yes,Yes,Yes → IE7 起才有 | 封面不再靠 CSS 缩放：头条与列表缩略图由**服务端按框裁好**（`ImageOps.fit`，居中裁）；展品封面由服务端预缩到 520、IE6 里卡片退成 520px 单列；教程列表直接复用新闻行（缩略图服务端裁成 440×280）；正文图/头图在 IE6 里只靠服务端写好的属性，现代与 IE7/8 走基础层 `html>body … { max-width: 100%; height: auto }`（见第 7 条）；`.feature-body` 用 `height` 顶替 `min-height`（IE6 把 height 当最小值） |
| `overflow-x` / `overflow-y` | Partial | 只认 `overflow` 简写 | 只写 `overflow: hidden`，没分开写过。注意它**不触发 IE6 的 hasLayout**（IE7 才进触发清单），所以清浮动要另配 `height: 1%`，见下第 4 条 |
| `position` | Partial | 没有 `fixed` | 全站没用 `fixed` |
| `display` | Partial | `inline-block` 只对原生 inline 元素生效 | 徽标/chip/分页都挂在 `a`/`span` 上，恰好是原生 inline |
| `word-wrap` | **支持** | 官方表：IE5 起全 Yes | `body { word-wrap: break-word }`，长 URL 不会撑破版心；现代浏览器同样受益，因此不需要 hack |
| `float` / `clear` / `line-height` / 背景图 | 支持 | 官方表全 Yes | 版式主力 |
| `.a.b` 复合类选择器 | 只按 `.b` 匹配 | 官方表 `css-sel2` IE6 = Partial | `.type-tab.active`、各种 `.xxx.last` 在 IE6 会命中页面上所有 `.active`/`.last`；**已知降级，不拆** |
| `@media` / `:last-child` / `rgba()` / 圆角 / 阴影 | 不支持 | 与 IE8 同一批证据，见上一节 | IE6 补丁里一条都不写（`LegacyCssCompatTest` 会拦） |

落地的只有 `static/legacy/legacy.css` 末尾的「IE6 象征性兼容」一节，全部用 `* html` 前缀
（IE6/5.5 认、IE7 起忽略），外加一条对全站生效的 `body { word-wrap: break-word }`：

1. **头条与列表缩略图改由服务端裁切**（`legacy/images.py` 的 `crop_url()` + `ImageOps.fit(centering=(0.5, 0.5))`）：
   头条框 `480×240`（`FEATURE_CROP = (960, 480)`，二倍图）、列表缩略图 `220×140`（`THUMB_CROP = (440, 280)`）。
   页面只写死框宽高；现代浏览器用 `width: 100%; height: auto`，IE6 这两处额外把宽高都钉死
   （`220×140` / `480×240`）——图已经是裁好的 2 倍图，宽高定死不会变形，还能绕开 IE6
   「图片解码前先按容器高摆、解码后不重排」的老毛病（表现为首次进入封面是扁的、点进详情再回来才对）。
   IE6–8 既没有 `object-fit` 也没有 `background-size`、还不许挂脚本，浏览器端无解，只能服务端先裁。
   裁切尺寸进缓存键（`_token_for` 带 `WxH`），同一张原图的不同框各占一份缓存文件。
2. 展品图（现代 `180px` 定高）在现代浏览器里靠 `max-height` 居中留白；IE6 没有
   `max-width/max-height`，封面改由服务端按 `CARD_MAX_WIDTH = 520` 预缩
   （`queries._display_cover`），真实像素写进属性。
   同时 IE6 里 `.exhibit-card` 不再浮动，退成 `520px` 定宽单列，图一条 CSS 尺寸
   都不给。教程列表已改成新闻行，缩略图走第 1 条的 `THUMB_CROP`。正文图与文章
   头图见第 7 条。
3. `.feature-body` 补 `height: 240px`：IE6 把 height 当 min-height 用，等价于把 `min-height`
   补回来，否则右栏塌到内容高度、绝对定位的作者行会压住正文。
4. `.btn-mini` 补 `margin-left: 4px` 和显式字体栈：IE6 的 float + margin-left 会翻倍，
   且不认 `font-family: inherit`（会退回 Times）。
5. 全站清浮动的容器（`.news-item`、`.feature`、`.news-layout`、`.stat-row` 等，
   共 20 个选择器）补 `height: 1%`。`overflow: hidden` 在 IE6 里不触发 hasLayout，float
   会直接逃出父框、在行内横向累积：新闻列表一条比一条右移成阶梯状，首页「社团概览」的
   键值行塌成 0 高、把下面的链接顶进行里。IE6 把 `height` 兼作 min-height，父高 auto 时
   按 auto 解析，所以不会压扁内容。
6. 头条卡不再双浮动：左右各 50% 的 `float` 在 IE6 里取整后超出 100%，右栏被挤到图片下方。
   现在两种内核走同一条路径——图 `float: left` 定宽 `480px`，正文用 `margin-left: 480px`
   的普通块（窄屏媒体查询里 `margin-left: 0`），不再依赖 IE6 的浮动取整行为。
7. 正文图与文章头图在 IE6 里**不在浏览器里缩放**：服务端先把超过栏宽的图等比缩到
   `CONTENT_MAX_WIDTH = 700`（`images.scaled_url`；1920 窗下正文栏约 798px，700 放得下），
   再把缩放后的真实像素写进 `<img>` 的 `width`/`height` 属性；IE6 一节对这两处
   **一条 CSS 尺寸都不给**（`* html` 里没有 `.article-hero img`；`.prose img` 只有
   `display: block; margin`——内联图会被挤到行尾、看起来歪到右边，但与尺寸无关）。
   IE6 只要看到百分比宽度或 `height: auto` 就自己去算高，算错的方向是纵向拉长，
   而且解码完不重排——限速 40 KB/s 的对照页（`slow/prose-fill.html`）里带
   `height: auto` 的两组一律变形，只给属性、CSS 不碰尺寸的那组永远正确
   （本地 `file://` 看不到，图几毫秒就解码完）。
   已知下限：窗口窄到约 1108px 以下时 IE6 的正文栏不足 700px（1000 窗约 627px），
   图会探出右边约 58px——IE6 没有 `max-width`，只能靠窗口宽度兜住；IE7/8 与现代
   浏览器有下面的 `html>body` 规则，不受影响。
   现代浏览器与 IE7/8 走基础层那条 `html>body .prose img / .article-hero img`
   （`max-width: 100%; height: auto`；IE6 不认子选择器，整条丢弃）；图被缩过时
   `srcset` 指回原图（`sizes="(min-width: 1250px) 864px, 70vw"`），宽屏不会糊。
   缩放图的缓存键含 `images.ENCODER_VERSION`，改缩放参数即刻换文件。
   IE8 另有两处补丁，放在 `@media \0screen`（只有 IE8 解析；IE6/7 不认媒体查询，
   IE9+ 也丢弃）：`width: auto` 防止 `max-width` 缩宽后高度仍按 `height` 属性走
   （真机：800×600 被排成 322×525，横向压扁）；展品框里补一个 180px 高的零宽
   `:before` 行盒，让单独一张小图能按 `vertical-align: middle` 垂直居中。
8. 浮动元素的水平 margin 在 IE6 上翻倍。IE6 里展品卡片直接 `float: none;
   width: 520px`、单列排列，不再依赖 IE6 的浮动取整；教程列表已经没有浮动卡片。
9. 无封面时的占位文字一律**由父框定位**，不写死「上内边距 = 半个框高」：
   `.ph-img { position: absolute; left: 0; width: 100%; top: 50%; height: 1.6em; margin-top: -0.8em }`，
   父框给 `position: relative` + 一个确定的高度即可。以前是三处硬编码（`.ph-img` 56px、
   列表缩略图 84px、图集 78px），框一改尺寸文字就偏，现在换框尺寸不用重算数字。

10. 正文 `<img>` 一律补上**显示像素**的 `width`/`height`（`sanitize.py` 的
    `_display_image`：先 `images.scaled_url()` 把超宽图缩到 700，再写属性）。
    WebP/AVIF 头图（旧 IE 解不了）走 `images.scaled_fallback()`：`<source>` 指原图，
    `<img>` 指 JPEG 兜底并带兜底图的真实像素——**小图也必须换兜底**，否则 IE6 一片空白。IE6 拿不到宽高比时，**首帧**会把高度
    算错——真机表现为「第一次点开某篇新闻，正文图被纵向拉长，改窗口大小或重新进入就
    正常」。属性把比例提前交给排版引擎，首帧即正确；顺带在图片下载前占住位置，页面不跳。
    作者自己写了 `width`/`height` 的一律保留（也保留作者想要的缩放）。

    列表缩略图、头条的封面同样补属性（`queries.box_size`：裁过的图直接用
    `THUMB_CROP`/`FEATURE_CROP` 的像素，退回原图时读文件头）。IE6 里
    这几处曾出现「首帧被拉长、重排后回正」，根因与正文图相同。

    转码前先 `ImageOps.exif_transpose` 按 EXIF Orientation 摆正，再缩放/裁切：
    手机竖拍的照片像素是横的、靠 EXIF 标方向，而重编码不写回 EXIF；不先摆正，
    浏览器拿到的就是一张躺倒的图。`intrinsic_size` 也按 Orientation 5–8 交换宽高，
    否则模板里的 `width`/`height` 属性会写反。

    裁切图一律存**基线** JPEG（`images._convert` 不写 `progressive=True`）：IE6 解渐进式
    图片时先按第一遍扫描的不完整尺寸排版，解码完又不重排，配 CSS 百分比宽度就是
    「首帧被拉长、拖一下窗口才回正」。编码参数进缓存键（`images.ENCODER_VERSION`），
    改参数即刻换文件，不会继续发旧缓存。

**为什么不用区分 quirks 模式**：`legacy/base.html` 用的是带 system id 的 HTML 4.01
Transitional DOCTYPE，IE6/7/8 一律按 standards 解析（真机截图也印证了盒模型正常：`.thumb` 的
220px 是内容宽，不是含边框宽）。而本节修的是 hasLayout——IE6 的引擎级概念，quirks 下同样存在，
`height: 1%` 两种模式行为一致；即使哪天 DOCTYPE 被弄丢、页面掉进 quirks，这 21 条规则照样生效
（顺带：真掉进 quirks 时 `width` 会含边框，缩略图的 `220px` 只剩 218 的内容宽，钉死的
`220×140` 会被 `overflow: hidden` 裁掉右边和下边各 2px——可见范围内不变形，可以接受）。`* html` 前缀是 IE6/5.5 专属——IE7 修好了选择器引擎，
`* html` 在 IE7/8（含兼容性视图）里永远匹配不到，所以对 IE8 零影响；
`LegacyCssCompatTest.test_block_is_ie6_only` 会盯住这条边界。

明确**不做**的一件事，是取舍而不是遗漏：

- **复合类选择器不拆**（`.prop-card.last`、`.type-tab.active` 等）。拆成单类要同时改模板和
  测试，收益只是几根分隔线；IE6 上多出来的边框/少掉的分隔线属于可接受降级。

验收限制：Playwright 没有 IE 引擎，测试客户端只验 HTML 不验 CSS 引擎，所以
`LegacyCssCompatTest` 钉的是**边界**（`* html` 前缀、属性白名单、禁止 CSS3、四个图框都有宽度），
真正的观感只能在装了 IE6 的 XP 虚拟机里看。

## 新增一个页面（4 步）

1. `legacy/queries.py` 加查询（复用 `public_*()` 的过滤链，别新写 `filter()`）。
2. `legacy/views.py` 加视图（`@readonly` + `@require_http_methods` + `_render()`）。
3. `legacy/templates/legacy/<name>.html` + `legacy/urls.py` 加一行；导航在 `base.html`。
4. `legacy/tests.py` 至少三条：公开内容出现 / 非公开内容不出现 / 响应头与无 Cookie。

## 自测

```
SECRET_KEY=dev DJANGO_DEBUG=1 python manage.py test legacy
```

页面之外的验证（真机/生产形态）看仓库根目录的 `legacy-精简版-PR说明.md`。

## 常见坑

- **改了模板看不到变化**：本地 `runserver` 会缓存编译后的模板，重启服务再试。
- **`/legacy` 少了尾斜杠**：`config/urls.py` 里有一条显式 301；删了它就会掉进 SPA 兜底变白屏。
- **CSS 改了没生效**：链接带内容指纹 `?v=<md5 前 8 位>`（nginx 对 `/static/` 给 7 天缓存）；
  指纹由 `views._asset_version()` 在进程启动时算一次 —— 改了 CSS 要**重启进程**才换指纹（发版天然满足）。
- **`/legacy` 这一跳也要算只读路径**：`accounts/middleware.py` 的
  `is_legacy_readonly_path()` 同时认 `/legacy`、`/legacy-retro`、`/legacy-new`
  及其带尾斜杠/子路径前缀；只写前缀会让 301 响应带上设备 Cookie 与 `Vary: Cookie`，
  共享缓存再也命中不了这一跳。新增只读入口时这三处（路径、nginx 代理、只读豁免）
  必须一起补。
- **`/legacy/` 下任何没匹配上的路径**：走 `urls.py` 末尾的兜底路由，回 legacy 自己的中文 404 页。
- **新入口 404**：`/legacy-retro/` 或 `/legacy-new` 在线上打到 `location /` 的
  `return 404` / SPA 兜底，通常是 nginx 没补对应 location；见 `deploy/legacy-http.md`。
- **改了 WebP 处理逻辑后现代浏览器也看不到图**：说明兜底被写成了唯一路径。检查模板是否
  还在用 `<picture>`、`cover_mime` 是否为空（空 `type` 会让浏览器跳过 `<source>`）。
- **图片被压扁**：封面走服务端裁切（`crop_url()`），裁切比例与框完全一致，所以 IE6 里同时
  钉死宽高也不会变形。反过来，**没有裁过的图**（`article-hero` / `prose`）服务端已按原图
  比例写死宽高，CSS 里绝不能再改宽度——只改宽不改高就是压扁/拉长。
- **把站内图判成外链**：`_own_hosts()` 决定哪些主机名算自己（请求 Host / ALLOWED_HOSTS /
  FRONTEND_URL）；换域名或改用 IP 访问时，新主机名要能被这三处之一覆盖，否则正文里的绝对地址会被拦。
- **手机窄屏样式**：只写在 `legacy.css` 末尾的 `@media only screen and (...)` 里。必须带 `only`：
  不认识媒体查询的老浏览器会把整块丢掉，桌面 IE8 的渲染因此完全不受影响（`MobileLayoutTest` 守着这条）。
  窄屏适配是实验性的，没有真机矩阵，别把它当"已验证支持手机"。
