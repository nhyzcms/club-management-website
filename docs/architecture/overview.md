# 架构总览

> 前端内部结构见 [frontend.md](frontend.md)；环境搭建见 [快速开始](../getting-started.md)；生产部署见 [部署与运维](../operations/deployment.md)。

南汇一中传媒社的社团管理系统是一个**单体 Django 应用**：同一进程对外提供 REST API（Django REST Framework）、Django Admin、WebSocket 实时推送（Django Channels）以及 React SPA 的托管与静态资源。生产形态为 Nginx + Docker 容器（容器内 Gunicorn ASGI / UvicornWorker）：缺省单 worker + SQLite（[ADR-0015](../adr/0015-channels-without-redis.md)），可选 PostgreSQL + Redis 频道层并提高 worker 数（[ADR-0021](../adr/0021-postgresql-redis-and-multiworker.md)）。

## 技术栈

| 层 | 选型 |
|---|---|
| 语言 / 框架 | Python 3.14 · Django 6.0 |
| API | Django REST Framework（会话认证） |
| 实时 | Django Channels（缺省 InMemory 通道层；可选 Redis 频道层 + 多 worker） |
| 数据库 | SQLite 缺省（`db.sqlite3`）；可选 PostgreSQL |
| 前端 | React 19 · TypeScript · Webpack 5；产物 `frontend/dist/` 由 Django 托管 |
| 部署 | Nginx（一层反向代理）· Docker 容器（Gunicorn ASGI）· `club-deploy.timer` |
| 外部集成 | SurveyJS（问卷）· Cloudflare Turnstile（人机验证）· Tiptap（富文本）等 |
| 图像处理 | Pillow + Rust/PyO3 原生扩展 `native/club_native`（legacy 转码与全景切片加速；默认启用，缺失 / 异常自动回退 Pillow） |

## 请求生命周期

```
浏览器 ──Nginx──▶ Gunicorn(ASGI) ──▶ Django
   ├─ HTTP：中间件链 → URLconf → 视图（DRF ViewSet / 函数视图）
   │        → 权限与可见性判定 → ORM（SQLite / PostgreSQL）→ JSON 响应
   ├─ WebSocket：AuthMiddlewareStack → consumer（messaging / exam_board）
   └─ SPA：`/` 与 `/index(.html)` 直出入口页；站内一级前缀的干净链接 302 到 `/#/…`；其余路径 404
```

### 中间件链（顺序即行为）

1. `BasicAuthGateMiddleware`（仅 test 环境；`TEST_BASIC_AUTH_USER` / `TEST_BASIC_AUTH_PASSWORD` 都配置才启用，生产 no-op；`/healthz/` 豁免）
2. `AdminIPAllowlistMiddleware` —— `/admin/` 来源 IP 白名单（`ADMIN_ALLOWED_IPS` 为空时 no-op；配置后非白名单 404）
3. `ThrottleHTMLMiddleware` —— 浏览器导航的 429 换成 HTML 说明页；SPA / API 仍是 JSON
4. `LegacyOldBrowserRedirectMiddleware` —— IE1–4 访问 `/legacy` / `/legacy/**` 时 302 到 `/legacy-retro/` 对应路径（保留子路径与查询串，`Vary: User-Agent`）
5. Django 标准件：安全 → 会话 → CORS → Locale → Common → CSRF → 认证 → Messages → X-Frame-Options
6. `PasswordChangeRequiredMiddleware` —— 管理员重置密码后的强制改密闸门（只放行改密 / 自身状态 / 登出 / 静态资源）
7. `DeviceTokenMiddleware` —— 统一设备令牌：请求阶段挂 `request.device_token`，响应阶段种 HttpOnly Cookie（[ADR-0047](../adr/0047-unified-device-token.md)）
8. `RiskGuardMiddleware` —— 风控规则（R1 扫描路径 / R2 404 洪水 / R3 登录撞库 / R6 设备令牌 UA 不符，只记分不直接封禁）+ 风控评分层的分档处置（challenge → PoW 挑战页 / throttle → 每分钟额度 429 / ban → 写 `RiskBan`（`score_gate`）并 403；各档默认关、后台「风控系统」开关）；须在设备令牌之后、多端会话之前
9. `MultiDeviceSessionMiddleware` —— 多端登录：最多 3 台设备同时在线，第 4 台顶掉最久未活动的那台（[ADR-0028](../adr/0028-multi-device-login.md)）
10. `LoginThrottleMiddleware` —— 登录保护与节流
11. `ApiLoginRedirectMiddleware` —— 未登录 XHR 的 302 改写为 401 JSON（[issue #416](https://github.com/nhyzcms/club-management-website/issues/416)）
12. `TusMiddleware` —— TUS 可续传上传的请求头解析

`/legacy`、`/legacy-retro`、`/legacy-new` 及其子路径（`accounts/middleware.py:is_legacy_readonly_path()`，含无尾斜杠 301 的那一跳）整段跳过 `MultiDeviceSessionMiddleware`、`PasswordChangeRequiredMiddleware`、`ValidityEnforcementMiddleware`：旧浏览器只读版承诺「不读 Cookie、不写 Cookie、不碰 session」，响应不带 `Set-Cookie`，共享缓存才可能命中（见 [旧浏览器精简版](../guides/legacy-readonly.md)）。响应带 `Vary: User-Agent`（按 UA 分 IE3/IE4/其他三套字节），不带 `Vary: Cookie`。

（实现见 `accounts/middleware.py`、`common/middleware.py`。）

### URL 挂载点

| 挂载 | 内容 | 文档 |
|---|---|---|
| `/admin/` | Django Admin 管理后台 | [管理后台指南](../operations/admin-guide.md) |
| `/site-policy/` `/version/` `/changelog/` `/changelog/history/` `/healthz/` | 站点策略公开投影、运行版本与发行说明、进程探活 | [common](../api/common.md) |
| `/auth/` | 账号、登录、认证、资料 | [accounts](../api/accounts.md) |
| `/tasks/` `/messaging/` `/activities/` `/events/` `/exam_board/` `/news/` `/reviews/` `/about/` `/tutorials/` `/recruitment/` `/attachments/` | 各业务模块 API | 各模块文档 |
| `/uploads/` | TUS 断点续传端点 | [attachments](../api/attachments.md) |
| `/legacy/` · `/legacy-retro/` · `/legacy-new` | 旧浏览器只读版（服务端模板直出的纯 HTML，不经过 SPA；`/legacy-retro/` 为 IE1–4 的表格布局复古前端，`/legacy-new` 301 到 `/legacy-retro/`） | [旧浏览器精简版](../guides/legacy-readonly.md) |
| `/file/…` | 公开媒体文件服务 | — |
| 未匹配路径（除已知前缀） | 回落 SPA 入口 `index.html` | [frontend](frontend.md) |

### WebSocket 路由

`/ws/messaging/`（登录：评论 / 私信 / 通知）与 `/ws/exam-board/`（公开：误刊广播）经 `AuthMiddlewareStack` + Origin 校验接入（见 `config/asgi.py`）。缺省 InMemory 通道层意味着**实时推送只在本进程内有效**——提高 worker 数前必须先引入 Redis（[ADR-0021](../adr/0021-postgresql-redis-and-multiworker.md)）。

## 模块地图（Django Apps）

| App | 职责 | 关键概念 | 参考 |
|---|---|---|---|
| `accounts` | 账号、登录 / 会话、身份认证、社员身份编号、安全验证、账号安全中心、资料与头像 | 多端登录（3 台）、登录保护、陌生设备挑战、滚动密钥、登录事件、能力投影 `can_*` | [API](../api/accounts.md) · [访问控制](../guides/access-control.md) · [账号与安全](../guides/account-security.md) |
| `common` | 站点策略、版本信息、跨模块公共模型 | 四张领域策略表（认证 / 频控 / 上传 / 内容；第五张 `RiskPolicy` 在 `riskboard`）、`/version/`、`/changelog/` 与 `/changelog/history/`；`Tag`（表名沿用 `tasks_tag`）；`ContentTarget` 内容锚点（评论 / 审核 / 附件的宿主定位）；`common/native_image.py` 原生图像封装 | [API](../api/common.md) |
| `news` | 社团新闻 | 发布审核门控 | [API](../api/news.md) |
| `activities` | 活动（众议 / 征集 / 展示 / 调研） | 生命周期（`state.calc_state` 判定）、复审、问卷绑定 | [API](../api/activities.md) · [问卷指南](../guides/surveys.md) |
| `events` | 活动壳 / 重大活动宿主（明信片互寄、跑操点歌） | 惰性流转（`lifecycle.touch`）、到点自动关闭、形态模块 `module_key`；通用活动 CRUD 已下线 | [明信片 API](../api/postcard.md) · [点歌 API](../api/songrequest.md) |
| `tasks` | 任务 | 状态机（`lifecycle.py`） | [API](../api/tasks.md) |
| `tutorials` | 教程文章 | 收藏 | [API](../api/tutorials.md) |
| `messaging` | 评论、私信、通知、横幅、禁言 | 评论区三态、WebSocket 推送 | [API](../api/messaging.md) |
| `reviews` | 审核系统 | 发布审核 / 意见反馈（举报案模块 2026-12-25 移除） | [API](../api/reviews.md) · [审核指南](../guides/moderation.md) |
| `recruitment` | 招生与加入 | 公告、加入问卷 | [API](../api/recruitment.md) |
| `exam_board` | 考试看板 | 批次 / 科目、误刊广播 | [API](../api/exam-board.md) |
| `about` | 关于页 + 校园全景图库 | 区块内容；2026-12-25 起并入原 `panorama` app（表名与 `/panorama/` 路径不变，权限 `about.manage_panoramas`） | [API](../api/about.md) · [全景图 API](../api/panorama.md) · [ADR-0022](../adr/0022-campus-panorama-library.md) |
| `attachments` | 统一附件与上传 | TUS、私有媒体 | [API](../api/attachments.md) |
| `announcements` | 全站弹窗公告 | 原件保真渲染（PDF / .docx）、受众、已读台账 | [API](../api/announcements.md) · [ADR-0042](../adr/0042-site-wide-popup-announcement.md) |
| `legacy` | 旧浏览器只读版（`/legacy/` 与复古前端 `/legacy-retro/`） | 服务端模板直出（GET / HEAD）、无 Cookie、复用公开可见性、IE3/IE4 分支 | [指南](../guides/legacy-readonly.md) |
| `riskboard` | 风控系统后台 | 「风控系统」分栏四个条目：风控开关（只读总览 + 单例 `RiskPolicy`：评分与分档开关、限流每分钟额度、人机校验模式 / 难度、观察期情报 ipchaxun 开关 / Key / 每日上限 / 高分档概率）+ 评分状态（只读：当前小时桶每个 IP 前缀的分数 / 档位 / 信号 / 情报）+ 风控统计（只读：指标 + 4 张图表 + 全部历史被打分 IP 查询，`ScoreSnapshot`）+ IP 情报（只读：`ObservedIP` 落库的 ipchaxun 情报）；另有逐条加分记录 `ScoreEvent`（封禁详情里展示最近 30 条） | [管理后台指南](../operations/admin-guide.md) |

## 数据模型

68 张表里，有四组结构值得先知道，否则读代码时容易迷路。

### 账号：一张 `User` 拆成三张

`auth.User` 只管登录凭据。业务信息分三处：

| 表 | 装什么 | 谁维护 |
|---|---|---|
| `accounts.Profile` | 展示用：头像、昵称、简介 | 用户自己 |
| `accounts.AccountIdentity` | 名册身份：真实姓名（每自然年可自助改一次）、识别码、待绑定校牌号 | 名册导入 / 身份审核 / 资料页自助补录 |
| `accounts.AccountLifecycle` | 账号状态：注销、停用、有效期、公告确认 | 系统 / 管理员 |

**为什么拆**：`Profile` 原来四种职责混在一行，「改昵称」和「管理员停用」会互相覆盖，
而「这个用户能不能登录」要 JOIN 一张宽表、条件散落在 20 多个 queryset 里。

状态判定只有一处入口：`accounts/status.py:account_state(user)`，返回
`active` / `deleted` / `unverified_expired` / `admin_expired` 四态，
优先级「注销 > 管理员停用 > 超期停用 > 可用」。详见 [ADR-0044](../adr/0044-account-tables-split.md)。

### 内容锚点：`ContentTarget`

评论、审核、附件这三张表要挂到「任意一种内容」上。原来各写一套
「N 个可空外键 + 恰好一个非空的约束」，加一种宿主要改四张表。

现在统一成 `common.ContentTarget`：一个 `(kind, object_id)` 的唯一索引，
四张多态表各自持有一个 `target` 外键。

```python
ContentTarget(kind="news", object_id=42)   # 新闻 #42 的锚点
```

- `kind` 的取值登记在 `common/targets.py:KIND_TO_MODEL`（8 种）
- `object_id` **不加外键**——它指向 8 张不同的表，SQL 没有这种外键；
  孤儿由 `manage.py prune_orphan_targets` 兜底

详见 [ADR-0045](../adr/0045-content-target.md)。

### 站点策略：四张 singleton + 风控开关

`SiteSettings` 原来是一张 33 字段的单例表。现在拆成 `AuthPolicy` / `RateLimitPolicy` /
`UploadPolicy` / `ContentPolicy` 四张表（`UpdaterPolicy` 已随旧更新器于 2026-11-21 删除），
各管一域、各自 `pk=1`；2026-12-25 起另有 `riskboard.RiskPolicy`（第五张，后台「风控系统」）按同一套 `get_policy()` 快照机制读取。

**读取入口没变**：`common/policy.py:get_policy()` 仍然返回同一个 `SitePolicy` dataclass，
字段语义不变。改一处配置只写那一行，不再整行覆盖。
详见 [ADR-0046](../adr/0046-site-settings-split.md)。

### 命名约定：事件时间字段

**行创建本身就是业务事件时，字段用事件名而不是 `created_at`。**

| 表 | 字段 | 为什么不叫 `created_at` |
|---|---|---|
| `Attachment` / `IdentityProof` / `IdentityImportBatch` | `uploaded_at` | 上传即建行，但「上传」是用户动作 |
| `QuestionnaireResponse` | `submitted_at` | 提交即建行 |
| `NewsView` / `TutorialView` | `viewed_at` | 浏览即建行 |
| `AuthCodeRedemption` | `redeemed_at` | 兑换即建行 |
| `AnnouncementRead` / `MessageReadStatus` | `read_at` | 读即建行 |
| `AccountDevice` | `first_seen` | 首次见到这台设备 |
| `ValidityNotice` | `sent_at` | 发出通知 |

这**不是**命名不统一，而是刻意保留的语义：`viewed_at` 告诉你发生了什么，`created_at`
只说「这行存在」。如果以后要支持补录历史（比如导入旧的问卷作答），`submitted_at`
需要可写，而 `created_at` 应该保持入库时间——两者会分叉。

反过来，纯粹是「这行什么时候进库」的审计字段，统一叫 `created_at` / `updated_at`
（B2 已把六张表的 `reviewed_at` / `reviewed_by` / `review_comment` 归一）。

## 横切机制

### 访问控制：角色能力 = 权限

- 全部访问控制以 Django `Permission` + `has_perm` 为**唯一**判定轴；绝不检查分组名；`is_superuser` 是唯一应用访问逃生舱（`is_staff` 仅表示可登录 Admin）。
- 读默认走「身份 + 可见性」（`accounts/visibility.py`），敏感读才使用专门 `view_*` 权限。
- 前端消费服务端算好的语义化 `can_*` 布尔，不接触原始权限代号。
- 详见 [访问控制指南](../guides/access-control.md) 与 [ADR-0005](../adr/0005-access-control-principle.md)。

### 身份认证

- 登录后需通过身份认证（邮箱 / 人工审核 / 委任 / 认证码通道：见 [ADR-0006](../adr/0006-verification-model.md)、[ADR-0013](../adr/0013-appointment-verification-channel.md)、[ADR-0020](../adr/0020-authcode-verification-channel.md)）才计为正式「用户」；门禁分级：公开 → 登录 → 已认证 → 权限。
- 详见 [身份认证指南](../guides/certification.md)。

### 多端登录与登录保护（[ADR-0028](../adr/0028-multi-device-login.md)）

- 一个账号最多 **3 台设备同时保持登录态**（`UserSession.revoked_at IS NULL`）。名额满时新登录
  自动顶掉「最久未活动」的那台，被顶设备下次请求收到 `session_superseded` +
  `revoked_reason=limit`（见 [API 总览](../api/README.md#错误格式)）。
- 下线途径：本机主动退出（只下线本机）、个人中心「登录设备」手动下线单台 / 下线其他所有设备、
  安全事件（停用 / 重置密码 / 撤销认证 / 注销）一次性吊销全部设备。
- 登录保护改为**同账号 10 分钟内最多 5 次成功登录**（`login_protection`），三端依次登录不再互相阻塞。

### 账号安全中心（[ADR-0029](../adr/0029-account-security-center.md)）

- 页面 `/#/security`：登录方式（密码 / 邮箱 / 安全问题 / 通行密钥 / 滚动密钥 / 恢复代码）、设备列表、登录记录与城市地图。
- **设备信任只由二次验证写入**（`AccountDevice.trusted_at`）：陌生设备登录先返回 202 + 挑战（TOTP / 邮箱码 / 安全问题 / 恢复代码），通过后才建立会话；没有任何 2FA 的账号本次豁免（`must_bind_2fa`），设备保持陌生。`LOGIN_CHALLENGE=0` 可应急关闭挑战。
- 登录事件（`LoginEvent`）记录成功 / 失败 / 被限流 / 待验证；位置解析到**城市级**——2026-12-27 起优先用 ipchaxun 在线定位（后台「风控系统」配了 API Key 才生效），失败 / 未配 Key 回退离线 ip2region；结果按 IP 缓存 7 天（失败 10 分钟）。地图 key 走构建期 `AMAP_KEY`，无 key 时降级文字。
- 管理端三张只读表：登录事件、账号设备、风控封禁；账号设备支持「封禁该设备」（立即下线、禁止再登录），风控封禁支持解封 / 候选转正式。原「管理端访问记录」与「彻底删除审计」表已于 2026-12-04 移除。

### 风控封禁与评分（`accounts/risk.py` / `accounts/risk_score.py`）

- **规则类（2026-12-31 起）只判断并发评分信号，不直接封禁**：`accounts/risk_rules.py` 的 `RiskRule` 子类经显式注册表 `RULES` 按事件（`response` / `login_failure` / `device_flag`）分发，经 `RiskGuardMiddleware` 在设备令牌之后、多端会话之前运行。**R1** 扫描器路径（10 分钟 3 次）、**R2** 404 洪水（5 分钟 20 次 / 1 小时 60 次，且 404 占比 ≥80%、样本 ≥20）、**R3** 登录撞库（15 分钟内失败 ≥10 次且覆盖 ≥5 个不同用户名）、**R6** 设备令牌 UA 家族不符（同令牌的 UA 家族——抹去版本号后比较——与签发时不一致 → 吊销该令牌；同 IP 60 分钟内 5 枚不同令牌触发 → 发 `r6_ua_mismatch` 信号）；`r404_distinct` / `login_fail_multi_ip` / `write_burst` / `new_token_burst` / `ip_hop` 同样只记分。`RISK_BAN=0` 是唯一总闸；R2 可在「频控策略」里单独关。
- 规则元数据集中在 `accounts/risk_rules.py`：`RULES`（规则类注册表）决定怎么判、发什么信号；`BAN_RULES`（标识 / 后台显示名 / 作用范围 / 阶梯 / 可选政策开关）仅作历史 `RiskBan` 记录与后台 choices 的兼容元数据。新增规则 = 写一个 `RiskRule` 子类 + 加进 `RULES` + 在 `accounts/risk_score.py` 的 `SIGNALS` 登记 signal → category / points。设备令牌侧另有 R4（同令牌日跳 IP 超限 → 吊销令牌）、R5（同 IP 新令牌爆发 → 只统计，不封 IP）两个信号。
- **评分层（2026-12-25，影子先行、默认全关）**：`accounts/risk_score.py` 按 IP 前缀（IPv4 `/32`、IPv6 `/64`）在 1 小时滚动桶内累加信号分（类别内取最高 + 其余半分，截断 0–100）：`r1_scan` 50 / `r2_404_flood` 40 / `r404_distinct` 30 / `r3_login_spray` 50 / `login_fail_multi_ip` 25 / `new_token_burst` 20 / `ip_hop` 30 / `ua_mismatch` 60 / `r6_ua_mismatch` 40 / `write_burst` 25 / `ballot_abuse` 35。分档：0–29 放行 / 30–59 观察 / 60–79 challenge / 80–99 throttle / ≥100 ban。总开关与三个分档处置开关、人机校验模式都住在 `RiskPolicy`（后台「风控系统」，默认关）；开 `risk_score_enabled` 后先只计分并写分数直方图，再逐档开启处置。
- **challenge 档**：浏览器导航（`Accept: text/html` 的 GET/HEAD，非 API fetch）且无有效 `risk_pass` Cookie 时返回自研 PoW 挑战页（`accounts/challenge.py`，`/auth/risk-challenge/`；浏览器找 nonce 使 `sha256(salt:nonce)` 前 `difficulty` bit 为 0；通过后 30 分钟免挑战，7 天内通过 3 次升为 24 小时）。**throttle 档**：真正的每分钟限流 —— 每个 IP 前缀每 1 分钟（固定窗口）最多 `risk_throttle_rpm` 次匿名非豁免请求（默认 60，1–600，后台可配），未超限正常放行；超出回 429 + `Retry-After`（到下一分钟，≤60 秒；JSON `reason=risk_throttled` 或 HTML 说明页）。**ban 档**：中间件调用 `create_score_ban()` 写入 `RiskBan`（规则 `score_gate`，后台显示「评分阈值（中间件）」，阶梯 1h → 6h → 1d）并 403；封禁按台账 TTL 到期解除（**不随小时桶清零解除**），也可由后台动作 / `manage.py lift_ban` 人工解除。三者都豁免 `/auth/` `/admin/` `/static/` `/media/`，throttle / ban 仅作用于匿名请求（登录用户不计分）。旧浏览器只读版（`/legacy/`）不能运行 PoW：challenge 档不在那里发挑战页，改为共用同一份每分钟额度（`risk_throttle_rpm`），超出返回 legacy 自己的 429 提示页（`Retry-After` + `no-store`，模板与编码随 UA 走原有 retro / GBK 分支）。
- **站内直出门页（gate pages）**：PoW 挑战页 / 403 封禁页 / 风控 429 限流页 / 通用 429 限流页 / 401 被挤下线页 / 管理员登录 429 页全部是 Django 模板（`common/templates/common/gate/base.html` 共用壳 + `accounts/templates/accounts/gate/*.html`、`common/templates/common/gate/throttled.html`），前端逻辑与样式由独立 `webpack.gate.config.js` 打成单文件 `gate.<hash>.js`，模板标签 `{% gate_bundle %}` 内联进 `<head>`（页面仍自包含、无外部请求；缺构建产物时输出空）。视觉主题为「觉之瞳」（古明地觉二创插画 + 107 句人设台词池 `common/satori.py`）。门页不展示策略参数（难度 / 窗口时长）与内部规则名。
- **人机校验模式**：8 个原 Turnstile 入口（注册 / 找回密码 / 重置密码 / 重发认证邮件 / 游客投票 / 明信片登记 / 明信片建议 / 匿名反馈）统一走 `accounts.turnstile.passes_turnstile()`，按 `RiskPolicy.challenge_mode` 分派：`turnstile`（Cloudflare）/ `pow`（自研，前端向 `GET /auth/pow-challenge/` 取参数，凭据作为 `turnstile_token` 一次性校验）/ `off`（关闭放行）。
- 封禁粒度 IPv4 `/32`、IPv6 `/64`；`/auth/` `/admin/` `/static/` `/media/` 永远放行（`/legacy/`、`/legacy-retro/` 自 2026-12-21 起不再豁免——按匿名口径计分、不读 session，被封时由 legacy 自己的模板渲染提示页），登录用户不参与计分（误封自愈路径）；缓存故障一律放行。
- 台账 `RiskBan` 只回答「谁、什么时候、因为什么、封多久、谁解的」；生效状态在缓存里，解封必须走后台动作或 `manage.py lift_ban`（两者都会清缓存）。后台列表按「原始 `status` + `expires_at`」**派生显示与筛选**（到期未跑的条目不改写库里的 `status`，只在页面显示为已到期）；封禁详情展示该网段最近 30 条逐条加分记录（`riskboard.ScoreEvent`，每次信号实际入账写一条：信号 / 类别 / 加分 / 加分后分数与档位）。
- 浏览器导航的 429 由 `ThrottleHTMLMiddleware` 换成说明页；SPA / API 仍拿 JSON。
- 观测与调参：后台「风控系统」总览（`riskboard/overview.py`）与 `manage.py risk_report --days N` 展示今日 / 7 日计数、分数直方图、分位数定阈建议、挑战通过率与最近封禁；后台另有只读「评分状态」页（当前小时桶每个 IP 前缀的分数 / 档位 / 信号）。**风控统计**页（`RiskStats` 虚模型：指标卡片 + 4 张 Chart.js 图表 + 全部历史被打分 IP 的搜索 / 档位筛选 / 排序 / 分页）读 `riskboard.ScoreSnapshot`——每个 IP 前缀 × 1 小时桶一条快照，每次新信号计分后 upsert（缓存里的评分只保留 2 小时）；**IP 情报**页（`ObservedIP` 按 IP 去重）见下条。阈值常量仍在 `accounts/risk_score.py`，建议值需人工确认后再改。
- **观察档 IP 情报（`accounts/observe_intel.py`，2026-12-27）**：某 IP 前缀分数落入观察档（30–59）时，若开了 `RiskPolicy.observe_intel_enabled`，后台线程异步向 ipchaxun.com.cn 查一次 IP 情报（归属地 / ASN / 代理分 / hosting / 威胁等级 / `risk_factors`），缓存 24h、同前缀 24h 只查一次、每日预算封顶（`observe_intel_daily_limit`，默认 200；有 `ipchaxun_api_key` 走 Open API，否则公开接口）；**只读观察、不改分档、失败 fail-open**，在「评分状态」页展示。分数进入更高档位（≥60：challenge / throttle / ban）时另按 `RiskPolicy.observe_intel_high_band_probability`（0–100，默认 50）对每个 IP 前缀的每个小时桶抽一次（每桶最多一次，共用每日预算 / 24h 缓存 / 退避）。每次查到的情报都会落库到 `riskboard.ObservedIP`（按 IP 去重：来源统计——观察档 / 登录定位 / 缓存回填 `manage.py backfill_observed_ips`、观察次数、完整情报 JSON 与反规范化字段），供后台「IP 情报」页展示。

### 审核轴（正交）

- 发布审核与意见反馈构成统一的审核系统（举报案模块 2026-12-25 移除）：**只门控「公开展示」，不改变对象自身的业务状态**（正交轴设计，见 [ADR-0017](../adr/0017-unified-moderation-system.md) 与 [审核指南](../guides/moderation.md)）。

### 站点策略

- 注册开关、上传上限、节流速率等运行时可调策略拆在四张领域表（`AuthPolicy` / `RateLimitPolicy` / `UploadPolicy` / `ContentPolicy`，见 [ADR-0046](../adr/0046-site-settings-split.md)；运行机制见 [ADR-0010](../adr/0010-runtime-site-policy.md)），另有 `riskboard.RiskPolicy`（风控评分 / 分档处置 / 人机校验），经 `get_policy()` 快照供各视图读取；公开投影为 `/site-policy/`。运行版本与发行说明由 `/version/`、`/changelog/` 公开。

### 附件与文件存储

- 全站图片 / 文件引用统一走附件模型（[ADR-0001](../adr/0001-unified-attachment-nullable-fks.md)、[ADR-0002](../adr/0002-unified-attachment-endpoint-and-permission.md)）；大文件走 TUS（[ADR-0004](../adr/0004-feedback-media-tus-resumable-upload.md)）。
- 公开媒体在数据根的 `media/` 下（缺省即安装目录；统一数据根见 [data-root](../operations/data-root.md)）；**私有媒体**（身份证明等审计材料）在 `private_media/`，不经任何公开 URL 暴露。

### 图像处理与原生扩展

- 图像解码 / 缩放 / 编码的加速路径是 `native/club_native`（Rust PyO3 `abi3-py314` 扩展，纯内存进出）：`legacy_jpeg_bytes`（legacy 转码，强制 baseline JPEG）与 `panorama_jpegs_bytes`（全景切片，强制 progressive JPEG）。`common/native_image.py` 是薄封装：`NATIVE_IMAGE_ENABLED` 默认开启，设 `0` / `false` / `off` / `no` 回退 Pillow；无扩展、返回不合规或任何异常（含 Rust panic 被 `catch_unwind` 转成 `None`）都自动回退 Pillow，缓存键 / 签名 / 产物格式不变。
- 构建：镜像的 `rust-builder` 阶段（`rust:1.100.1-slim-trixie`）编译并拷入 `.venv` 的 `site-packages/club_native.abi3.so`，源码不进 runtime；CI 的 `backend` job 用 rustup 1.100.1 编译并设 `REQUIRE_NATIVE_IMAGE=1` 强制测试真实原生路径。本地不编译也能跑（自动 Pillow）。

## 数据与存储

- 数据库：缺省 SQLite（`db.sqlite3`），可切 PostgreSQL（`DB_ENGINE=postgresql`，[ADR-0021](../adr/0021-postgresql-redis-and-multiworker.md)）；业务数据与会话均存于此。
- 静态资源：`frontend/dist/`（webpack 产物，构建时生成）与 `static/`，经 `collectstatic` 汇总到 `staticfiles/`。

## 部署形态

Nginx（一层代理）→ Docker 容器内 Gunicorn ASGI（worker 数由 `GUNICORN_WORKERS` 控制，缺省 1）；部署与升级由 `club-deploy.timer` + `deploy.sh` 驱动，更新与备份流程见 [部署与运维](../operations/deployment.md)。

## 设计记录

- 全部架构决策记录见 [docs/adr/](../adr/)（0001–0029、0041–0047）。
- 领域术语与项目概览：仓库根目录 [CONTEXT.md](https://github.com/nhyzcms/club-management-website/blob/main/CONTEXT.md)。
