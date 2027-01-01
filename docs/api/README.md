# API 总览

本目录是南汇一中传媒社社团管理系统的 HTTP / WebSocket 接口参考，按模块分册。所有接口由 Django + Django REST Framework 提供，Web 端、移动版与嵌入页共用同一套。

> 推荐阅读顺序：本篇（全局约定）→ [访问控制指南](../guides/access-control.md) 与 [身份认证指南](../guides/certification.md)（权限体系）→ 各模块分册。

## 基本约定

### 认证

- 接口采用**浏览器会话认证**（DRF `SessionAuthentication`）：登录成功后以 `sessionid` cookie 维持会话，跨源调用需携带凭据（`credentials: include`）。
- 全局默认权限为「登录」；公开接口在各视图上显式放开（如新闻、教程、关于页的读取）。
- 部分能力额外要求「身份已认证」或持有具体权限（`has_perm`），各模块文档逐端点注明。
- **未登录的 XHR 统一 401 JSON**（issue #416）：`@login_required` 的 302 由 `accounts.middleware.ApiLoginRedirectMiddleware` 改写为 `{"error": "未登录。", "login_required": true}`；浏览器访问 `/login/?next=…` 仍 302 到 `/#/login?next=…`（登录是全局弹窗，没有独立页面）。

### CSRF

- 一切**非安全方法**（POST / PUT / PATCH / DELETE）必须携带 `X-CSRFToken` 请求头。
- 获取方式：`GET /auth/csrf/` 会下发 `csrftoken` cookie，前端从 cookie 读值回填请求头。
- **test 环境的 Cookie 名带 `test_` 前缀**（`SITE_ENV=test`）：`test_csrftoken` / `test_sessionid` / `test_device_token`。生产与 test 同主机名，同名 `Secure` Cookie 在非安全源（HTTP 的 test 入口）会被浏览器静默丢弃（Leave Secure Cookies Alone），因此按环境精确读取；前端 `getCSRFToken` 两个名字都认。

### 设备标识

- 设备标识由服务端签发的 `device_token` Cookie 承载（HttpOnly，随请求自动携带，ADR-0047）。匿名写端点要求**请求前已持有令牌**：先加载页面（响应种下 Cookie）再提交；直接 POST 会返回 400「请刷新页面后重试」。

### 分页

- 列表接口统一为**页码分页**（见 [ADR-0008](../adr/0008-list-pagination.md)）：默认每页 20 条，响应信封固定：

```json
{
  "count": 128,
  "next": "https://…/news/?page=3",
  "previous": "https://…/news/?page=1",
  "results": [ "…" ]
}
```

### 过滤与排序

- 支持 `?search=`（搜索）与 `?ordering=`（排序）的列表在各模块文档中注明；部分接口另有字段过滤参数。

### 错误格式

- DRF 视图错误：`{"detail": "…"}`；函数式视图错误：`{"error": "…"}`。业务拒绝类 400 可能另带 `code` 字段（如 `metadata_mismatch`）。
- 未捕获异常（`DEBUG=False`）统一回 `500` `{"detail": "服务器暂时无法处理请求，请稍后重试。", "code": "internal_error", "request_id": "<hex>"}`（`common/api_errors.py`；`request_id` 同时写服务端日志，便于按编号定位）。
- 常见状态码：

| 状态码 | 含义 |
|---|---|
| 400 | 参数错误（具体见各模块文档） |
| 401 | 未登录或会话失效 |
| 403 | 已登录但权限不足（或 CSRF 校验失败） |
| 404 | 资源不存在或不可见 |
| 409 | 状态冲突；登录保护期（`login_protection`，携带 `retry_after`，单位秒） |
| 429 | 限流：登录失败为 `login_throttled`（携带 `retry_after`，单位秒）；其他接口为 DRF 标准 `{"detail": …}`。**浏览器导航**（`Accept` 含 `text/html`）拿到 429 时返回一张 HTML 说明页（`ThrottleHTMLMiddleware`）；SPA / API 仍是 JSON |

- **公开读限流**：`/about/`、`/panorama/` 与 `/legacy/`、`/legacy-retro/` 的读方法（`GET` / `HEAD` / `OPTIONS`）共用一份按 IP 的兜底桶（默认 300 次/分）；写方法不占读额度。超出回 `429`（标准 `detail`，不带 `reason`）。
- **条件请求（公开 JSON 读）**：`/site-policy/`、`/about/overview/`、`/news/news/overview/` 与匿名 `/news/news/feed/` 返回 `ETag` + `Cache-Control: private, no-cache`；带 `If-None-Match` 且实际渲染内容未变时回 `304 Not Modified`（每次仍回源校验，设备令牌 / 风控 / 限流照常执行）。已登录的 `/news/news/feed/` 为 `private, no-store`、不带 ETag。
- **`/legacy/` 与 `/legacy-retro/` 不是 API**：它们是服务端直出的只读 HTML 页面（旧浏览器精简版及其复古前端），同样占上面那份公开读额度，超出时返回 legacy 自己的 429 提示页（带 `Retry-After`）。它们也纳入了风控（2026-12-21 起不再豁免），被封网段访问返回 legacy 自己的 403 提示页。见 [旧浏览器精简版](../guides/legacy-readonly.md)。
- **会话契约**：登录态相关的特殊结果通过响应体 `reason` 字段区分（前端按类型化错误分支处理，不匹配文案）：

| reason | 场景 | 载荷 |
|---|---|---|
| `session_superseded` | 账号在其它设备登录，本会话被接管下线 | `takeover: { device_name, device_type, ip, time }` |
| `login_protection` | 同一账号 10 分钟内成功登录已达 5 次，新登录被暂时挡住 | `retry_after` |
| `new_device` | 陌生设备登录，需先完成二次验证（HTTP **202**，不建会话） | `challenge` / `methods` / `questions` / `expires_in` |
| `login_throttled` | 登录尝试过于频繁 | `retry_after` |
| `risk_throttled` | 风控评分 throttle 档（80–99 分）每分钟额度限流：超出每分钟额度（`risk_throttle_rpm`，默认 60）后 429 + `Retry-After` 头（到下一分钟，≤60 秒） | `retry_after` |
| `account_disabled` | 账号已停用 | — |
| `account_expired_unverified` | 超期未认证被系统停用（登录被拒，携专属文案） | — |

### 实时通道（WebSocket）

| 路径 | 认证 | 用途 | 文档 |
|---|---|---|---|
| `/ws/messaging/` | 登录 | 评论 / 私信 / 通知的实时推送 | [messaging](messaging.md) |
| `/ws/exam-board/` | 公开 | 题目误刊广播 | [exam-board](exam-board.md) |

握手与 HTTP 共用会话 cookie，并校验 `Origin`（与 `ALLOWED_HOSTS` 一致）。

### 文件上传

- 普通上传：`multipart/form-data`，走附件模块接口（见 [attachments](attachments.md)）。
- 大文件**断点续传**：TUS 协议，挂载在 `/uploads/`；大小上限由站点策略控制（库级兜底 500 MB）。
- **全景图导入**是独立的同步上传通路（不受附件 / tus 体系管辖，服务端要做切片）：见 [panorama](panorama.md)。上限复用站点策略的「同步上传单文件上限」。

## 模块索引

| 模块 | 文档 | 说明 |
|---|---|---|
| 账号与认证 | [accounts](accounts.md) | 注册 / 登录 / 认证 / 资料 / 能力投影 |
| 新闻 | [news](news.md) | 社团新闻，发布审核门控 |
| 活动 | [activities](activities.md) | 众议 / 征集 / 展示 / 调研四类活动与问卷 |
| 明信片互寄 | [postcard](postcard.md) | `events` 形态模块：登记 / AI 审核 / 复核 / 条码 / 签收 / 多届 |
| 跑操点歌 | [songrequest](songrequest.md) | `events` 形态模块：投稿 / AI 初审 / 教师审核 / 班级轮换 / 广播台 |
| 活动壳（内部） | [events](events.md) | 仅形态模块宿主，无通用 CRUD |
| 任务 | [tasks](tasks.md) | 任务与标签，状态机流转 |
| 教程 | [tutorials](tutorials.md) | 教程文章与收藏 |
| 消息与评论 | [messaging](messaging.md) | 评论 / 私信 / 通知 / 横幅 |
| 审核系统 | [reviews](reviews.md) | 发布审核 / 意见反馈（举报案模块 2026-12-25 移除） |
| 招聘与加入 | [recruitment](recruitment.md) | 招生公告与加入流程 |
| 考试看板 | [exam-board](exam-board.md) | 批次 / 科目 / 误刊广播 |
| 关于页 | [about](about.md) | 关于页区块内容 |
| 校园全景图 | [panorama](panorama.md) | 全景图库、DJI 导入、分层取片 |
| 全站弹窗公告 | [announcements](announcements.md) | 后台发布的弹窗公告（只读）、原件、已读 |
| 附件与上传 | [attachments](attachments.md) | 统一附件模型 + TUS 断点续传 |
| 公共 | [common](common.md) | 站点策略、运行版本与发行说明等公共接口 |

> 各模块文档中「认证」列的取值：**公开**（匿名可用）／**登录**（已登录）／**已认证**（登录且通过身份认证）／**职员**（持有相应权限）。
