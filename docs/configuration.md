# 配置参考

本项目的配置分三层，改任何一项前先确认它属于哪一层：

| 层 | 位置 | 生效方式 | 典型内容 |
|---|---|---|---|
| 进程环境变量 | `.env`（模板 `.env.example`，`.env` 已 gitignore） | 进程启动时读取，**改完必须重启** | 密钥、SMTP 授权码、Turnstile secret、域名、部署窗口与镜像保留策略 |
| Django settings | `config/settings.py` | 代码内，含从环境变量派生的默认值 | 数据库、静态文件、CORS/CSRF、中间件、DRF 全局配置 |
| 运行时站点策略 | 五张单例领域表 `AuthPolicy` / `RateLimitPolicy` / `UploadPolicy` / `ContentPolicy` / `RiskPolicy`（Django admin 编辑；`RiskPolicy` 在「风控系统」分栏），经 `GET /site-policy/` 下发 | 存 DB，改完即时生效（`save()` 失效缓存） | 限流额度、上传上限、评论/私信开关、内容审核、风控评分与人机校验 |

第三层**不**是环境变量：运营旋钮走 DB，密钥与基础设施走 `.env`（设计记录 `docs/adr/0010-runtime-site-policy.md`）。下文按层展开。

## 一、环境变量（`.env.example` 全部条目）

复制模板开始：`cp .env.example .env`。生产环境按 `.env.example` 填好后交给 `scripts/install-docker-host.sh`（它要求 `/opt/club/.env` 已存在，把属主设为 `root:clubdeploy`）；`start.sh` 不再自动复制模板——`.env` 缺失时直接报错退出，避免把开发默认值带进生产。

| 变量 | 用途 | 必填 | 默认 / 示例 |
|---|---|---|---|
| `SECRET_KEY` | Django 签名密钥（session cookie、密码重置 token 等） | 生产必填 | 空。留空且 `DEBUG` 开时回退 `settings.py` 里的公开占位；`DJANGO_DEBUG=0` 且留空则 **拒绝启动**（`ImproperlyConfigured`） |
| `DEVICE_TOKEN_SIGNING_KEY` | 统一设备令牌（`device_token`）的 HMAC 签名密钥（[ADR-0047](adr/0047-unified-device-token.md)） | 生产建议显式配置 | 空 = 从 `SECRET_KEY` 派生（仅作回退）。与 `SECRET_KEY` 分开轮换，不会让所有设备令牌失效 |
| `DJANGO_DEBUG` | 调试模式开关 | 否 | `0`（关）。只有显式写 `1/true/yes/on`（不区分大小写）才开；留空 / 无法识别一律按关。本地开发在 `.env` 里改 `1` |
| `ALLOWED_HOSTS` | 允许的 Host 头，逗号分隔 | 生产必填 | 空 → `[]`（本地由 DEBUG 兜底）。示例：`media-club.example.com,api.example.com` |
| `FRONTEND_URL` | 前端来源，用于拼接发给用户的邮件链接（邮箱认证、密码重置） | 生产建议填 | `http://localhost:3000`。示例：`https://media-club.example.com` |
| `EMAIL_HOST_USER` | 163 邮箱账号；**配了就切到 SMTP 后端** | 否 | 空。留空 → dev 用 console 后端（邮件打印到终端） |
| `EMAIL_HOST_PASSWORD` | 163 邮箱的「SMTP 授权码」（不是登录密码） | 配了 `EMAIL_HOST_USER` 就必填 | 空 |
| `TURNSTILE_SITE_KEY` | Cloudflare Turnstile 站点公钥；经 `GET /site-policy/` 下发给前端 | 否 | 空。两项都空 = 关闭人机校验；**都填了才启用**（只填一半视为关闭） |
| `TURNSTILE_SECRET_KEY` | Turnstile 服务端密钥（保密，永不下发） | 否 | 空 |
| `UPDATE_GITHUB_TOKEN` | 旧更新器凭据（更新器已删除）；仅 `scripts/install.sh` 的独立安装（拉 Release）沿用 | 否 | 空；容器部署不需要。ghcr 拉取凭据见部署指南 §6.5 |
| `UPDATE_GITHUB_REPO` | 同上，`install.sh` 拉取仓库，`owner/repo` | 否 | `nhyzcms/club-management-website`（留空也回退到该值） |
| `DB_ENGINE` 等 `DB_*` | 数据库切换与连接项：`DB_ENGINE=postgresql` 时用 PostgreSQL（`DB_NAME` / `DB_USER` / `DB_PASSWORD` / `DB_HOST` / `DB_PORT`）；`DB_PORT` 可指向 pgbouncer 等连接池 | 否 | 全部留空 = SQLite（缺省）；示例 `DB_ENGINE=postgresql`、`DB_NAME=club` |
| `REDIS_URL` | 缓存 + Channels 频道层一并切到 Redis；多 worker 的前置条件 | 否 | 留空 = v1 行为（内存通道层、本地缓存、单 worker） |
| `GUNICORN_WORKERS` | ASGI worker 进程数 | 否 | `1`；必须是正整数；**只有配了 `REDIS_URL` 才允许 >1**（`start.sh` 会校验并拒绝启动） |
| `GUNICORN_GRACEFUL_TIMEOUT` | Gunicorn 优雅退出等待秒数（`--graceful-timeout`） | 否 | `20` |
| `GUNICORN_MAX_REQUESTS` / `GUNICORN_MAX_REQUESTS_JITTER` | 每个 worker 处理若干请求后重启（`--max-requests` / jitter，防内存膨胀） | 否 | `1000` / `100` |
| `NOTIFICATIONS_DELIVERY_ASYNC` | 通知外发投递模式：默认异步（进程内队列 + 守护线程；失败退避自动重试）；`=0` 回退旧同步投递 | 否 | 留空 = 异步（默认）。示例 `NOTIFICATIONS_DELIVERY_ASYNC=0` |
| `RISK_BAN` | 风控封禁总开关（ADR-0053）：默认 `1` 即拦；`0` 应急一键停用（中间件整体跳过，一个请求都不判） | 否 | `1`。线上异常时临时置 `0`，需重建容器生效 |
| `ADMIN_ALLOWED_IPS` | `/admin/` 的 IP 白名单（issue #382）：逗号分隔；非白名单来源一律 404 | 否 | 空 = 不限制（行为零变化）。示例 `8.153.145.175,10.0.0.8` |
| `CLUB_DATA_DIR` | 统一数据根：媒体等持久数据的存放位置（`MEDIA_ROOT` / `PRIVATE_MEDIA_ROOT` 由它派生） | 否 | 空 = 安装目录（历史布局，行为不变）；示例 `<安装目录>/data`。见[统一数据根](operations/data-root.md) |
| `ATTACHMENT_X_ACCEL` | 附件发文件方式（#437）：`1` = 只回 `X-Accel-Redirect`，字节与 Range 交给 nginx 的 internal location；`0` = Django `FileResponse`（仅无 nginx 的开发环境） | 生产填 `1` | 模板默认 `1`；代码默认 `0`。依赖 nginx 里 `/media/attachments/` 为 `internal`（`scripts/install.sh` 模板已含） |

注意事项：

- `.env` 不入库（`.gitignore` 已忽略），生产需 `chmod 600`。
- `SECRET_KEY` 生成：`python -c "import secrets;print(secrets.token_urlsafe()"`（模板注释给的命令；`scripts/install.sh` 用 `secrets.token_urlsafe(48)`）。
- 模板里 `SECRET_KEY=` 是**空字符串**，而 `os.environ.get` 会把「键存在但为空」当成已设置——`config/settings.py::_secret_key()` 专门处理这种情况：空 / 纯空白视为未设置，DEBUG 下回退占位、生产直接报错。`config/tests.py::SettingsHygieneTest` 有对应断言。
- `UPDATE_GITHUB_TOKEN` / `UPDATE_GITHUB_REPO` 也支持 `GITHUB_TOKEN` / `GITHUB_REPO` 作为 `install.sh` 的入参别名；它们只用于裸机安装拉取 Release，容器部署不读。
- 新增的 `DB_*` / `REDIS_URL` / `GUNICORN_WORKERS` 遵守「缺省中性」：全部留空时行为与 v1 完全一致，开与关只动 `.env`（见 [ADR-0021](adr/0021-postgresql-redis-and-multiworker.md)）。
- **PostgreSQL 连接池**：支持 pgbouncer 的 transaction pooling 模式——`DB_HOST` / `DB_PORT` 指向池端口即可（如 6432）。`settings.py` 已固定 `DISABLE_SERVER_SIDE_CURSORS=True` 且关闭 psycopg3 自动 prepared statements（`prepare_threshold=None`），无需额外配置。
- `CLUB_DATA_DIR` 同样「缺省中性」：缺省 = 安装目录 → 历史布局；媒体路径全部由它派生，启用统一数据根（或换盘 / 换位置）只需改这一个键。

### 其他环境变量（不在 `.env.example`，代码中真实读取）

| 变量 | 读取位置 | 用途 |
|---|---|---|
| `DJANGO_TESTING` | `config/settings.py` | 置 `1` 时等价于「正在跑测试」，启用测试期提速设置（见下文 §2.8） |
| `DJANGO_DB_FILE` | `config/settings.py` | 数据库文件路径覆盖；E2E 经 `scripts/e2e-server.sh` 置为独立库 `run/e2e.sqlite3`（每次重建），缺省 `db.sqlite3` |
| `SERVICE_NAME` | `scripts/install.sh` | 裸机安装的服务名 / systemd unit 名，默认 `club`；容器部署不需要 |
| `LOGIN_CHALLENGE` | `config/settings.py` | 陌生设备二次验证开关；`=0` 关闭挑战（设备与登录事件照常记录，应急回滚用）。默认开启；`manage.py test` 下自动关闭 |
| `IP2REGION_DB` | `config/settings.py` | 离线 IP 库路径；默认 `<数据根>/data/ip2region_v4.xdb`（未设 `CLUB_DATA_DIR` 时即 `<项目>/data/…`）。文件缺失 / 损坏 / 依赖缺失时静默降级为只记 IP。2026-12-27 起登录定位**优先走 ipchaxun**（仅在后台「风控系统」配置了 API Key 时生效），失败 / 未配 Key 时回退本库 |
| `CLUB_DOMAIN_MAINTENANCE_SCHEDULED` | `config/settings.py` | 置 `1` 时读接口不再顺带推进活动到期 / 点歌队列补位 / 审核超时回收，交给宿主机 `club-domain-maintenance.timer`（每分钟 `manage.py maintain_domain_state`）。生产 compose 已置 `1`；未设 = 旧行为（读接口惰性推进） |
| `AMAP_KEY` | `frontend/webpack.config.js`（**构建期**） | 高德地图 JS API key；`AMAP_KEY=… npm run build` 经 `DefinePlugin` 注入。未设置时登录记录页降级为城市文字 |
| `SITE_ENV` | `config/settings.py` | 环境标识，`production`（缺省）/ `test`；`test` 时前端顶部显示 **TEST 横幅**，并经 `GET /version/` 的 `environment` 字段下发，同时把 CSRF / session / device_token 三个 Cookie 名加上 `test_` 前缀（与同主机名下的生产隔离，issue #415）。不要写进构建期常量——生产与 test 跑同一镜像 |
| `TEST_BASIC_AUTH_USER` / `TEST_BASIC_AUTH_PASSWORD` | `common/middleware.py: BasicAuthGateMiddleware` | test 环境整站 HTTP Basic 凭据；**两项都配置才启用**，生产不配即 no-op（只配一半也按未启用）。`/healthz/` 豁免。凭据只放服务器 `/opt/club-test/.env` |
| `SURVEY_UPLOAD_DEVICE_DAILY_BYTES` | `config/settings.py` | 问卷附件上传的**单设备**滚动 24h 字节配额，默认 `20971520`（20MB）；与全局 `survey_upload_daily_bytes`、IP 配额同时生效（issue #381） |
| `SURVEY_UPLOAD_IP_DAILY_BYTES` | `config/settings.py` | 问卷附件上传的**单 IP** 滚动 24h 字节配额，默认 `104857600`（100MB） |
| `SONGREQUEST_METADATA_FETCH` | `config/settings.py` | 跑操点歌投稿时是否抓平台元数据做交叉校验；默认 `1`（测试环境默认 `0`）。置 `0` 紧急关闭：投稿只按学生填写的信息校验，不拦投稿 |
| `LEGACY_HTTP_PRODUCTION_URL` | `config/settings.py` | 旧浏览器只读版的**明文**生产入口，默认 `http://8.153.145.175/legacy/`；只在 `request.is_secure()` 为 False 时使用（HTTPS 页面继续用固定 HTTPS 地址） |
| `LEGACY_HTTP_TEST_URL` | `config/settings.py` | 旧浏览器只读版的**明文**测试入口（52604），默认 `http://8.153.145.175:52604/legacy/`；只在 `request.is_secure()` 为 False 时替代 HTTPS 测试入口（HTTPS 页继续给 52603 的 `/legacy/`） |
| `NATIVE_IMAGE_ENABLED` | `common/native_image.py` | 原生图像内核（Rust PyO3 扩展 `club_native`）开关：默认开启；设 `0` / `false` / `off` / `no` 立即回退纯 Pillow 路径。无扩展（未编译 / 加载失败）时也自动回退，无需配置 |

## 二、Django settings（`config/settings.py`）

### 2.1 核心与安全

| 设置 | 值 / 逻辑 | 说明 |
|---|---|---|
| `TESTING` | `"test" in sys.argv or DJANGO_TESTING == "1"` | 仅据此切换「测试期才该变」的设置，绝不影响 runserver / 生产 |
| `DEBUG` | `DJANGO_DEBUG` 默认 `0`（关） | 见环境变量表 |
| `SECRET_KEY` | `_secret_key(env, debug=DEBUG)` | 空值处理见上；DEBUG 回退 `_DEV_SECRET_KEY` |
| `ALLOWED_HOSTS` | `_parse_allowed_hosts(env)` | 逗号分隔 → list，逐项 strip，空项丢弃 |
| `SECURE_PROXY_SSL_HEADER` | `("HTTP_X_FORWARDED_PROTO", "https")` | nginx 写 `X-Forwarded-Proto`；HSTS 与 `is_secure()` 靠这一条认出 HTTPS。客户端自带的该头由 nginx `proxy_set_header` 覆盖 |
| `SECURE_HSTS_SECONDS` | `_https_security(DEBUG)`：debug 时 `0`，生产 `31536000` | 生产开 HSTS 1 年；不含 `includeSubDomains` / `preload`。`SecurityMiddleware` 只在 `is_secure()` 时下发，本地 HTTP 不受影响 |
| `SESSION_COOKIE_SECURE` / `CSRF_COOKIE_SECURE` | 同上：debug `False`，生产 `True` | 值在 import 时钉死（Django 测试 runner 会把 `DEBUG` 改成 `False`，但不会重算这些） |
| `X_FRAME_OPTIONS` | `"SAMEORIGIN"` | Django 默认 `DENY` 会让 Chrome 把同源 admin 预览 iframe 渲染成「拒绝连接」；`SAMEORIGIN` 仍挡第三方点击劫持，只允许本站嵌入自己的页面（审核对象界面） |
| `LOGIN_URL` | `"/login/"` | |
| `FRONTEND_URL` | 环境变量，默认 `http://localhost:3000` | 拼邮件链接用 |
| `REMEMBER_LOGIN_SECONDS` | `30 * 24 * 3600` | 勾选「记住登录」时的会话有效期；不勾由登录视图 `set_expiry(0)` 转为浏览器会话 cookie |
| `LOGIN_CHALLENGE_ENABLED` | `LOGIN_CHALLENGE != "0"` 且非 `manage.py test` | 陌生设备二次验证挑战总开关 |
| `RISK_BAN_ENABLED` | `RISK_BAN != "0"` 且非 `manage.py test` | 风控封禁总开关；默认开启，`0` 应急停用（ADR-0053） |
| `ADMIN_ALLOWED_IPS` | 逗号分隔的 IP 列表，空 = 不限制 | `/admin/` 来源白名单；非白名单一律 404（issue #382） |
| `IP2REGION_DB` | 环境变量，默认 `BASE_DIR / "data" / "ip2region_v4.xdb"` | 离线 IP 库（约 11 MB，不入 git）；缺失时只记 IP |
| `LANGUAGE_CODE` / `TIME_ZONE` | `zh-hans` / `UTC` | `USE_I18N = True`，`USE_TZ = True` |

### 2.2 应用与中间件

`INSTALLED_APPS` 顺序（`daphne` 置首以接管 `runserver`）：

```text
daphne, django.contrib.{admin,auth,contenttypes,sessions,messages,staticfiles},
corsheaders, rest_framework, django_filters, channels,
common, accounts, about, announcements, tasks, messaging, activities, events, exam_board,
news, reviews, tutorials, recruitment, attachments, legacy, riskboard, rest_framework_tus
```

`MIDDLEWARE`（自上而下，顺序有意义）：

| 中间件 | 说明 |
|---|---|
| `common.middleware.BasicAuthGateMiddleware` | test 环境整站 HTTP Basic 闸门；只在 `TEST_BASIC_AUTH_USER` / `TEST_BASIC_AUTH_PASSWORD` 都配置时启用，生产 no-op；`/healthz/` 豁免。放在最前，连静态 / 媒体一起挡 |
| `common.middleware.AdminIPAllowlistMiddleware` | `/admin/` 的 IP 白名单（`ADMIN_ALLOWED_IPS`，issue #382）：留空 no-op；配置后非白名单来源一律 404；只拦 `/admin`，SPA / API / 静态不受影响 |
| `common.middleware.ThrottleHTMLMiddleware` | 浏览器导航（`Accept: text/html`）拿到 429 时换成一张说明页；SPA / API 仍是 JSON 契约 |
| `legacy.middleware.LegacyOldBrowserRedirectMiddleware` | IE1–4（UA `MSIE 1.`–`MSIE 4.`）访问 `/legacy` 或 `/legacy/**` 时 302 到 `/legacy-retro/` 对应路径（保留子路径与查询串，`Vary: User-Agent`）；放在路由前、安全中间件之前 |
| `django.middleware.security.SecurityMiddleware` | HSTS 等安全头 |
| `django.contrib.sessions.middleware.SessionMiddleware` | Session 认证基础 |
| `corsheaders.middleware.CorsMiddleware` | 见 2.4 |
| `django.middleware.locale.LocaleMiddleware` | |
| `django.middleware.common.CommonMiddleware` | |
| `django.middleware.csrf.CsrfViewMiddleware` | |
| `django.contrib.auth.middleware.AuthenticationMiddleware` | |
| `accounts.middleware.PasswordChangeRequiredMiddleware` | 管理员手动重置密码后（`AccountLifecycle.must_change_password`）只放行改密 / 读自身状态 / 登出 / 静态资源，其余 API 返回 403 `password_change_required`；须在 AuthenticationMiddleware 之后 |
| `accounts.middleware.ValidityEnforcementMiddleware` | 身份有效期惰性执行（响应后、按会话节流 300 秒；须在 AuthenticationMiddleware 之后） |
| `django.contrib.messages.middleware.MessageMiddleware` | |
| `django.middleware.clickjacking.XFrameOptionsMiddleware` | |
| `accounts.middleware.DeviceTokenMiddleware` | 统一设备令牌（`device_token`，ADR-0047）：请求阶段挂 `request.device_token`、响应阶段种 HttpOnly Cookie；须早于 `MultiDeviceSessionMiddleware`（后者读它） |
| `accounts.middleware.RiskGuardMiddleware` | 风控规则 + 评分分档（ADR-0053）：在设备令牌之后、多端会话之前。2026-12-31 起 R1/R2/R3/R6 等规则类只发评分信号、不再直接封禁；评分 ≥100 的 ban 档由中间件写 `RiskBan`（规则 `score_gate`，1h → 6h → 1d）并 403。`/auth/` `/admin/` `/static/` `/media/` 豁免（`/legacy/` 不再豁免，2026-12-21 起照常计分 / 封禁），登录用户不计分（legacy 路径按匿名口径计分、不读 session）。challenge → PoW 挑战页 / throttle → 每分钟额度 429 + Retry-After；各档由后台「风控系统」开关控制、默认全关 |
| `accounts.middleware.MultiDeviceSessionMiddleware` | 多端登录（最多 3 台设备，ADR-0028）；内容协商：浏览器导航给 HTML 下线页，SPA/API 给 JSON 契约 |
| `accounts.middleware.LoginThrottleMiddleware` | 登录失败限流（额度来自站点策略） |
| `accounts.middleware.ApiLoginRedirectMiddleware` | 只把「Location 指向 `LOGIN_URL`」的 302 改写为 401 JSON `{"error":"未登录。","login_required":true}`；其余重定向保持原样（issue #416） |
| `attachments.middleware.TusHeaderValidationMiddleware` | tus 数字头格式闸门：`Upload-Length` / `Upload-Offset` 必须是非负十进制整数（≤20 位），畸形值直接 400；**必须早于 `TusMiddleware`**（后者裸 `int()`，畸形值即 500，审计 #273） |
| `rest_framework_tus.middleware.TusMiddleware` | 解析 `Tus-*` / `Upload-*` 请求头到 `request` 属性 |

`ROOT_URLCONF = "config.urls"`；`WSGI_APPLICATION = "config.wsgi.application"`；`ASGI_APPLICATION = "config.asgi.application"`。

### 2.3 模板、ASGI 与 Channels

| 设置 | 值 | 说明 |
|---|---|---|
| `TEMPLATES[0]["DIRS"]` | `[BASE_DIR / "frontend" / "dist"]` | 直接渲染 webpack 产物 `index.html` |
| `CHANNEL_LAYERS` | 缺省 `InMemoryChannelLayer`；配 `REDIS_URL` 后为 `channels_redis`（前缀 `club`） | 未配 Redis 时保持单进程（ADR 0015）；配好 Redis 频道层后可用 `GUNICORN_WORKERS` 提高（ADR 0021） |
| `CACHES` | 配 `REDIS_URL` 时为 `RedisCache`（前缀 `club`）；否则 Django 默认本地内存缓存 | 站点策略 / 限流缓存跨 worker 一致性的前置条件 |

`config/asgi.py` 用 `ProtocolTypeRouter` 分派：`http` / `lifespan` → Django ASGI 应用，`websocket` → `AllowedHostsOriginValidator(AuthMiddlewareStack(URLRouter(...)))`。WebSocket 路由为 `messaging` + `exam_board` 两组拼接（`/ws/messaging/` 需登录，`/ws/exam-board/` 匿名可连）。

### 2.4 数据库 / 静态 / 媒体

| 设置 | 值 | 说明 |
|---|---|---|
| `DATABASES` | 缺省 SQLite（`NAME` 取 `DJANGO_DB_FILE`，缺省 `BASE_DIR / "db.sqlite3"`）；`DB_ENGINE=postgresql` 时切 PostgreSQL（`DB_*` 连接项、`CONN_MAX_AGE=60` + 健康检查） | 缺省单文件已 gitignore；PG 为生产可选升级（ADR 0021），迁移见 deployment.md §7 |
| `STATIC_URL` | `static/` | |
| `STATIC_ROOT` | `BASE_DIR / "staticfiles"` | `collectstatic` 输出（生产由 nginx 服务） |
| `STATICFILES_DIRS` | `[frontend/dist, static]` 中**存在**的目录 | `frontend/dist` 是 webpack 产物（gitignored）；目录缺失时自动跳过，保证全新 clone 跑测试不触发 `staticfiles.W004` |
| `DATA_DIR` | `CLUB_DATA_DIR` 环境变量；缺省 `BASE_DIR`，相对值按 `BASE_DIR` 锚定 | 统一数据根（见[统一数据根](operations/data-root.md)）；下列媒体路径全部由它派生 |
| `MEDIA_URL` / `MEDIA_ROOT` | `/media/` / `DATA_DIR / "media"` | 公开用户上传（头像等）。注意 DEBUG 下 `config/urls.py` 会用 `static(MEDIA_URL)` 公开服务整个 `MEDIA_ROOT` |
| `PRIVATE_MEDIA_ROOT` | `DATA_DIR / "private_media"` | 私有媒体（身份证明等审计留底），**必须落在 `MEDIA_ROOT` 之外**，由带鉴权的视图服务；有测试断言其隔离性 |

### 2.5 CORS / CSRF

| 设置 | 值 | 说明 |
|---|---|---|
| `CORS_ALLOWED_ORIGINS` | `http://localhost:3000`、`http://127.0.0.1:3000` | 硬编码的开发态来源；生产为同源部署（Django 直接托管前端），不需要额外来源 |
| `CORS_ALLOW_CREDENTIALS` | `True` | 允许携带 Cookie（session 认证依赖） |
| `CORS_ALLOW_HEADERS` | `corsheaders.defaults.default_headers` | 设备标识改由 `device_token` Cookie 承载（ADR-0047），不再有自定义设备头 |
| CSRF | Django 默认 `CsrfViewMiddleware` + `csrftoken` Cookie | 前端启动时显式 `GET /auth/csrf/`（`@ensure_csrf_cookie`）拉取 Cookie——dev 态 webpack 直接服务模板、不经 Django 渲染，无法依赖 `{% csrf_token %}` 下发 |

### 2.6 邮件 / Turnstile / 旧更新器凭据

| 设置 | 逻辑 |
|---|---|
| `EMAIL_HOST_USER` / `EMAIL_HOST_PASSWORD` | 直接来自环境变量 |
| `EMAIL_BACKEND` | `_email_backend_for(EMAIL_HOST_USER)`：非空 → `smtp.EmailBackend`，空 → `console.EmailBackend` |
| `EMAIL_HOST` / `EMAIL_PORT` / `EMAIL_USE_SSL` | 配了 `EMAIL_HOST_USER` 才设：`smtp.163.com` / `465` / `True` |
| `DEFAULT_FROM_EMAIL` | 配了 SMTP 时为 `EMAIL_HOST_USER` |
| `NOTIFICATIONS_DELIVERY_ASYNC` | 环境变量；默认开。异步 = 进程内队列 + 守护线程消费（`messaging/notifications/queue.py`，失败退避重试，见 [ADR-0024](adr/0024-async-notification-delivery.md)）；`=0` 回退旧同步投递。测试期默认同步（用例可 `override_settings` 开启） |
| `TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET_KEY` | 环境变量，默认空。两项都非空才启用（`accounts/turnstile.py::is_turnstile_enabled()`）；启用后 sitekey 经 `GET /site-policy/` 下发，secret 只留进程内 |
| `UPDATE_GITHUB_TOKEN` / `UPDATE_GITHUB_REPO` | 环境变量；repo 默认 `nhyzcms/club-management-website`（空串也回退）。仅 `scripts/install.sh` 的独立安装沿用；旧更新器（含 `UpdaterPolicy`）已删除 |

### 2.7 DRF 与 tus

| 设置 | 值 |
|---|---|
| `DEFAULT_AUTHENTICATION_CLASSES` | `rest_framework.authentication.SessionAuthentication`（无 JWT） |
| `DEFAULT_PERMISSION_CLASSES` | `rest_framework.permissions.IsAuthenticated` |
| `NUM_PROXIES` | `1` —— 一层 nginx，取 `X-Forwarded-For` 最右（真实客户端），忽略客户端伪造的前缀 |
| `DEFAULT_THROTTLE_RATES` | `{}` —— 运营限流额度住在 `RateLimitPolicy`（`get_policy()`），各限流类覆写 `get_rate()` 直接读快照，**不读**这个 map。限流类：`accounts/throttles.py` 的 `RegisterThrottle` / `ResendVerificationThrottle` / `LoginIpThrottle` / `LoginUsernameThrottle` / `PasswordResetEmailThrottle`（5/IP/时） / `PasswordResetTargetThrottle`（3/邮箱/时），`reviews/throttles.py` 的 `FeedbackAnonThrottle` / `FeedbackUserThrottle`（10/用户/时） / `ReportDailyThrottle`，`messaging/throttles.py` 的评论 / 私信 / 发起私信限额，`recruitment/throttles.py` 的加入问卷限额（10/IP/时） |
| `DEFAULT_PAGINATION_CLASS` / `PAGE_SIZE` | `PageNumberPagination` / `20` |
| `DEFAULT_FILTER_BACKENDS` | `DjangoFilterBackend` + `SearchFilter` + `OrderingFilter` |
| `REST_FRAMEWORK_TUS["MAX_FILE_SIZE"]` | `500 * 1024 * 1024`（库级兜底；实际上限读 `get_policy().tus_media_max_bytes`） |
| `REST_FRAMEWORK_TUS["TUS_UPLOAD_DESTINATION"]` | `tus_uploaded`（相对 `MEDIA_ROOT`） |
| `REST_FRAMEWORK_TUS["UPLOAD_MODEL"]` | `attachments.TusUpload`（自定义模型，补 `user` 外键） |
| 其他 tus 默认 | 临时分片 `BASE_DIR/tmp/uploads`，`UPLOAD_EXPIRES` 1 天 |

### 2.8 测试期提速（仅 `TESTING=True` 生效）

| 设置 | 值 | 原因 |
|---|---|---|
| `PASSWORD_HASHERS` | `["django.contrib.auth.hashers.MD5PasswordHasher"]` | 默认 PBKDF2 约 374ms/次；测试库每次清空、绝不进生产 |
| `EMAIL_BACKEND` | `django.core.mail.backends.locmem.EmailBackend` | 注册 / 认证 / 重置路径发信不触网、不阻塞，可断言 `mail.outbox`（防御性：本地 `.env` 若配了 SMTP 也会被切回内存后端） |

## 三、运行时站点策略（五张领域表）

B5 起 `common/models.py` 里是四张 pk 恒为 1 的单例表——`AuthPolicy`（认证策略）/ `RateLimitPolicy`（频控策略）/ `UploadPolicy`（上传策略）/ `ContentPolicy`（内容策略），各自在 Django admin 有独立页面（[ADR-0046](adr/0046-site-settings-split.md)）；2026-12-25 起在 `riskboard` 另有第五张 `RiskPolicy`（后台「风控系统」，含评分与人机校验开关，读路径同走 `get_policy()`）；任一表 `save()` 都会失效缓存键 `common.site_policy`。`UpdaterPolicy` 已于 2026-11-21 随更新器删除（迁移 `common/0023`）。调用方一律经 `common/policy.py::get_policy()` 读同一个快照（字段语义不变），**不查模型**；无行 / DB 不可用时回退代码内默认值。**快照缓存 30 秒 TTL**（2026-12-31 起，`common/policy.py: CACHE_TTL_SECONDS`）：写路径经 `transaction.on_commit` 失效缓存（事务提交后才失效，回滚不会误清）；缓存里字段集与当前 `SitePolicy` 不一致（发版增删字段后）仍会自动重建；Redis 读 / 写异常按无缓存处理（回退查库、不写缓存）。`GET /site-policy/` 只下发**显式 allowlist 的公开子集** + Turnstile 公开字段（审计 #274：不再是 `asdict` 全量导出，运维参数与各条限流阈值不匿名公开）。

| 字段 | 默认值 | 作用 |
|---|---|---|
| `verification_enabled` | `True` | 认证通道总开关 |
| `verification_valid_days` | `365` | 认证有效期（天）：认证通过后的有效期，过期需重新认证 |
| `admin_valid_days` | `730` | 管理员身份有效期（天）：过期自动撤销 `is_staff`；超管不受限 |
| `registration_verify_days` | `60` | 注册后认证宽限（天）：超期未认证自动停用 |
| `content_review_enabled` | `True` | 内容审核；关闭后新建内容直接通过 |
| `registration_enabled` | `True` | 自助注册；关闭后接口 403 |
| `register_per_ip_per_day` | `5` | 每 IP 每日注册次数 |
| `resend_verification_per_ip_per_hour` | `5` | 每 IP 每小时重发认证邮件次数 |
| `login_per_ip_per_hour` | `30` | 每 IP 每小时登录**失败**次数（门户与 admin 共用，只计失败） |
| `login_per_username_per_hour` | `10` | 每用户名 / 邮箱每小时登录失败次数 |
| `feedback_anon_per_ip_per_day` | `10` | 每 IP 每日匿名反馈次数 |
| `reports_per_user_per_day` | `10` | ~~已废弃~~：2026-12-25 举报模块移除后无消费方（字段暂留 `RateLimitPolicy` 表中，后台仍可见） |
| `public_vote_per_ip_per_hour` | `120` | 公开受众投票：每 IP 每活动每小时游客票上限（只计未登录请求；NAT 出口共用 IP 时调高） |
| `authcode_redeem_per_user_per_hour` | `10` | 每账号每小时认证码兑换**失败**次数（只计失败） |
| `member_claim_enabled` | `True` | 开放社员身份自助认领；关闭后认领接口 403、注册后认领阶段不展示（已绑定不受影响） |
| `member_claim_per_user_per_hour` | `5` | 每账号每小时认领**失败**次数（只计失败） |
| `member_claim_per_ip_per_day` | `20` | 每 IP 每日认领**失败**次数 |
| `member_check_per_ip_per_hour` | `60` | 每 IP 每小时扫码校验次数（公开端点，计全部请求） |
| `member_lookup_per_ip_per_hour` | `300` | 每 IP 每小时 12 位条码载荷查询次数（`/#/v` 摄像头扫码 / 扫码枪；计全部请求，不占按身份的 24 小时额度） |
| `stepup_email_per_user_per_hour` | `5` | 安全验证邮箱验证码每小时上限（按账号） |
| `stepup_email_per_ip_per_hour` | `10` | 安全验证邮箱验证码每小时上限（按 IP） |
| `survey_upload_per_ip_per_hour` | `20` | 问卷文件题上传：每 IP 每小时次数（匿名端点，登录用户也计数） |
| `survey_upload_per_device_per_hour` | `20` | 问卷文件题上传：每设备（`device_token`）每小时次数 |
| `survey_respond_per_ip_per_hour` | `60` | 调研作答：每 IP 每小时次数（登录用户也计数；学校 NAT 整班同填时需调高） |
| `survey_respond_per_device_per_hour` | `20` | 调研作答：每设备（`device_token`）每小时次数（防换设备轮询不同问卷） |
| `device_token_issue_per_ip_per_day` | `10` | 设备令牌：每 IP 每日新签发上限；超限仍签发但标 `over_limit` |
| `new_token_burst_per_ip_per_hour` | `5` | 风控：同 IP 每小时新令牌数达到该值即标 `new_token_burst` |
| `device_ip_hop_per_day` | `15` | 风控：同令牌每天 IP 跳变数超过该值即标 `ip_hop` |
| `device_risk_enforce_enabled` | ~~已删除~~ | 2026-12-04 取消影子期后删除；风控总开关改为环境变量 `RISK_BAN`（设备风险标记仍记录，仅不再是独立拦截开关） |
| `risk_ban_r2_enabled` | `True` | R2（404 洪水）单独开关；四条规则里只有它可单独关（也最容易误伤真人），关掉后只留 R1/R3/R6 |
| `crawler_exempt_enabled` | `False` | 已验证搜索引擎爬虫（FCrDNS）的有限豁免开关；默认关 = 只记「已验证爬虫」计数观察（`accounts/crawler.py`） |
| `risk_score_enabled` | `False` | 风控评分系统总开关（`RiskPolicy`）：开启后按 IP 前缀 1 小时窗口累加信号分并记分数直方图；默认关 = 影子观察（不计分） |
| `risk_challenge_enabled` | `False` | 评分到 challenge 档（60–79）时对浏览器导航返回自研 PoW 挑战页；需先开评分总开关 |
| `risk_throttle_enabled` | `False` | 评分到 throttle 档（80–99）时开启**每分钟额度限流**：每个 IP 前缀每分钟最多 `risk_throttle_rpm` 次匿名非豁免请求，未超限放行，超出 429 + Retry-After（到下一分钟，≤60s）；豁免 `/auth/` `/admin/` `/static/` `/media/` 与登录用户；需先开评分总开关 |
| `risk_throttle_rpm` | `60` | throttle 档每分钟允许的匿名非豁免请求数（1–600） |
| `risk_score_ban_enabled` | `False` | 评分到 ban 档（≥100）时写 `RiskBan`（规则 `score_gate`，阶梯 1h → 6h → 1d；按台账 TTL 到期解除，不随小时桶清零解除）并返回 403（仅匿名）；需先开评分总开关 |
| `challenge_mode` | `"turnstile"` | 8 个人机校验入口的模式：`turnstile`（Cloudflare，默认）/ `pow`（自研 PoW）/ `off`（关闭） |
| `challenge_difficulty` | `16` | PoW 难度（bit，8–24）：浏览器找 nonce 使 `sha256(salt:nonce)` 前 N bit 为 0；仅 `pow` 模式使用 |
| `observe_intel_enabled` | `False` | 观察档（30–59 分）IP 情报查询开关：命中时异步向 ipchaxun.com.cn 查一次（归属地 / ASN / 代理分 / hosting / 威胁情报），缓存 24h，在后台「评分状态」页展示；**只读观察，不改分档、不拦截**，失败 fail-open |
| `ipchaxun_api_key` | `""` | ipchaxun Open API Key（`ipk_live_…`）；留空走免 Key 公开接口（匿名限流 60 次/分）。**不公开**（不在 `/site-policy/` 的 allowlist 里）；配了 Key 时安全中心设备 IP 定位也改用它（失败回退 ip2region） |
| `observe_intel_daily_limit` | `200` | 观察情报每日查询上限（1–5000，按自然日计；与设备定位共用同一天的预算计数） |
| `observe_intel_high_band_probability` | `50` | 高分档（≥60 分：challenge / throttle / ban）情报查询概率（0–100）：每个 IP 前缀每个小时桶至多抽一次；仍受每日上限 / 24h 缓存 / 退避约束；需先开 `observe_intel_enabled` |
| `sync_upload_max_bytes` | `52428800`（50MB） | 同步上传单文件上限 |
| `tus_media_max_bytes` | `524288000`（500MB） | tus 图 / 视频上限 |
| `survey_upload_daily_bytes` | `209715200`（200MB） | 问卷文件题上传的全局每日字节配额（24h 内台账求和；防匿名端点写满磁盘） |
| `comments_enabled` / `comment_max_depth` | `True` / `8` | 评论区开关与最大嵌套深度（1 = 仅根评论） |
| `dms_enabled` | `True` | 私信开关 |

字段归属：认证开关 / 有效期 / 注册宽限 / 自助注册与认领 → `AuthPolicy`；各类额度 → `RateLimitPolicy`；上传上限 → `UploadPolicy`；内容审核 / 评论 / 私信 → `ContentPolicy`；风控评分与人机校验开关 → `RiskPolicy`（`riskboard`，后台「风控系统」）。部署窗口与保留份数不在策略表里，读 `.env` 的 `CLUB_DEPLOY_*`。


## 四、前端构建配置

### 4.1 脚本（`frontend/package.json`）

| 脚本 | 内容 |
|---|---|
| `dev` | `node scripts/copy-surveyjs.js && webpack serve` |
| `build` | `webpack --mode production && webpack --config webpack.gate.config.js --mode production && node scripts/gzip-live2d.js && node scripts/copy-surveyjs.js && node scripts/assert-live2d-dist.js && node scripts/assert-surveyjs-dist.js && node scripts/assert-gate-dist.js` |
| `build:gate` | `webpack --config webpack.gate.config.js --mode production && node scripts/assert-gate-dist.js` |
| `copy-surveyjs` | `node scripts/copy-surveyjs.js` |

`copy-surveyjs.js` 把 SurveyJS 未哈希 min 文件（survey-core / creator / analytics / chart.js / 中文 i18n 共 11 个）同时拷入仓库根 `static/surveyjs/`（本地 runserver 供 admin 模板 `{% static 'surveyjs/...' %}` 引用）与 `frontend/dist/surveyjs/`（镜像内 collectstatic）。升级 `survey-*` / Chart.js 后必须重跑。

### 4.2 webpack（`frontend/webpack.config.js`）

| 配置 | 值 | 说明 |
|---|---|---|
| `mode` | 配置文件写 `development` | 构建时由 CLI `--mode production` 覆盖 |
| `entry` | `./src/index.tsx` | 前端唯一入口 |
| `output.path` | `frontend/dist/` | |
| `output.filename` | `[name].[contenthash].js` | chunk 同理 `[name].[contenthash].chunk.js` |
| `output.publicPath` | `/static/` | 与 Django `STATIC_URL` 对齐 |
| `output.clean` | `true` | 每次构建清空 dist |
| `resolve.extensions` | `.ts .tsx .js .jsx` | |
| loader | `ts-loader`（`onlyCompileBundledFiles`）、`css-loader` + `style-loader` | TypeScript 由 webpack 编译，`frontend/tsconfig.json`：`target ES2020`、`strict: true`、`jsx: react-jsx` |
| `HtmlWebpackPlugin` | 模板 `./template.html`，favicon `./public/favicon.ico` | 生成 `dist/index.html` |
| `CopyWebpackPlugin` | `vendor/live2d/` → `dist/live2d`（`scripts/version-live2d.js`） | 看板娘静态资源；每个模型目录按内容哈希改名 `models/<id>.<20 位哈希>.assets/`，`catalog.json` 的 `entry` 与 `waifu-tips.json` 路径同步改写 |
| `optimization.splitChunks` | 三层 cacheGroups：`vendor`（同步首屏库，排除 `l2d`）、`asyncVendor`（异步共享库 ≥2 页）、`default`（应用代码 ≥2 次复用）；`defaultVendors` 关闭、`minSize` 20KB | 重库不进首屏、随页面按需加载；看板娘运行时单独成块 |
| `devServer.port` / `hot` | `3000` / `true` | HMR |
| `devServer.historyApiFallback.index` | `/static/index.html` | SPA 兜底 |
| `devServer.proxy` | 两条规则 | WebSocket：`/ws/messaging`、`/ws/exam-board`（`ws: true`）；HTTP：`/auth`、`/admin`、`/media`、`/tasks`、`/messaging`、`/news`、`/attachments`、`/uploads`、`/activities`、`/reviews`、`/about`、`/exam_board`、`/tutorials`、`/recruitment`、`/site-policy` —— 目标均为 `http://localhost:8000` |

**门页单文件包（gate bundle）**：`webpack.gate.config.js` 是独立的第二份配置——入口 `src/gate/index.ts` → `dist/gate/gate.<contenthash>.js` 单文件（样式由 style-loader 注入、插画 `asset/inline`、关闭 `splitChunks` / `runtimeChunk`）；Django 模板标签 `{% gate_bundle %}`（`common/templatetags/gate_assets.py`）把整份产物内联进门页 `<head>`，页面仍自包含、无外部请求（无产物时输出空）。

**环境差异如何抹平**：webpack 配置里**没有** `DefinePlugin`，`frontend/src/` 里也**没有**任何 `process.env` 读取。开发态与生产态的差异全部靠两点消化：① 所有请求走相对路径 + `/static/`、`/media/` 前缀；② 开发态由 `devServer.proxy` 把后端前缀转发到 `:8000`，生产态由 nginx / Django 直接服务同一批路径。因此新增后端 API 前缀时要在 `devServer.proxy` 登记；`config/urls.py` 已**没有** catch-all，API 前缀不会被 SPA 吞掉（站内一级页面另见 `SPA_PATH_PREFIXES` 白名单）。

### 4.3 构建产物与断言

`frontend/dist/`（gitignored，由 Django 的 `TEMPLATES["DIRS"]` 与 `STATICFILES_DIRS` 引用）大致含：`index.html`、入口与懒加载 `*.chunk.js`、`vendor.*.js`、`live2d/`、`surveyjs/`、`gate/`、`favicon.ico`。

`gzip-live2d.js`（紧跟 webpack 之后）给 `dist/live2d/**/*.moc3` 生成 `.gz` 兄弟文件（试做 2.39 MB → 488 KB）；`.moc3` 是 `application/octet-stream`，不在 nginx `gzip_types` 里，靠 `/static/` location 的 `gzip_static on;` 直接发预压缩文件。

`npm run build` 末尾的三个断言脚本是前端唯一的自动质量关口（缺文件即构建失败）：

| 脚本 | 断言内容 |
|---|---|
| `assert-live2d-dist.js` | `dist/live2d/` 下 runtime / widget / `catalog.json` 共 8 项齐全；`catalog.json` 为合法 JSON、`version === 1`、`models` 非空；每个模型 `entry` 必须带对应的内容哈希目录（`models/<id>.<20 位指纹>.assets/`）且与 `waifu-tips.json` 的路径一致；`tipsVersion` 合法、`entry` 指向文件存在、每个 `.moc3` 都有 `.gz`；至少拷入一份 LICENSE 文本 |
| `assert-surveyjs-dist.js` | `dist/surveyjs/` 下 11 个未哈希 min 文件齐全 |
| `assert-gate-dist.js` | `dist/gate/gate.<hash>.js` 存在且体积合理、含 `crypto.subtle.digest`（PoW）且不含 `challenges.cloudflare.com` |

CI 另外断言 `frontend/dist/surveyjs/survey.core.min.js` 存在（`.github/workflows/ci.yml` 的 `frontend` job）。

## 五、改配置的常见路径

| 想改什么 | 改哪里 | 生效方式 |
|---|---|---|
| 密钥 / 域名 / SMTP / Turnstile / 更新 token | `.env` | 重建容器（`deploy.sh now <当前 tag>`；`docker restart` 不够） |
| 数据库 / Redis / worker 数 | `.env`（`DB_*` / `REDIS_URL` / `GUNICORN_WORKERS`） | 重建容器；数据迁移与回滚见 deployment.md |
| 限流额度、上传上限、评论 / 私信开关、认证有效期 | Django admin「认证策略 / 频控策略 / 上传策略 / 内容策略」 | 即时（`save()` 失效缓存） |
| 部署窗口 / 保留份数 | `.env`（`CLUB_DEPLOY_WINDOW_START/END` / `CLUB_DEPLOY_TZ` / `CLUB_DEPLOY_KEEP_IMAGES` / `CLUB_DEPLOY_KEEP_DUMPS`） | 下一次 `deploy.sh tick` 生效（`.env` 由脚本读取） |
| CORS 来源、DRF 全局配置、中间件、分页大小 | `config/settings.py` | 改代码 + 重启 |
| 前端构建行为 | `frontend/webpack.config.js` / `package.json` / `tsconfig.json` | 重新 `npm run build` |

`config/tests.py::SettingsHygieneTest` 钉住了若干结构不变量：限流额度不得回到 `REST_FRAMEWORK`、`NUM_PROXIES == 1`、私有媒体与公开 `MEDIA_ROOT` 隔离、媒体路径统一派生自 `DATA_DIR`、邮件后端选择函数的分支、`.env.example` 必须入库且含全部必要键。改动上述配置时这些测试会给出反馈。
