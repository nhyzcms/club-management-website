# 审核系统 API

审核系统（`/reviews/`）是职员侧的统一审核入口，台面上两张桌子：**发布审核**（新闻 / 活动 / 教程共用一条审核轴：通过 / 驳回 / 下架）与**意见反馈**（无对象投递箱：匿名 / 署名提交、了结）。统一审核台还挂着身份、密码重置与明信片复核三张桌，但它们的端点分别属于 accounts 与 events 形态模块，不在本模块——身份审核见 [accounts.md](accounts.md)，密码重置见 accounts，明信片见 [postcard.md](postcard.md)。

> 2026-12-25 起**举报案模块已整体移除**：`ReportCase` / `ReportFiling` 模型、`/reviews/reports/*` 端点、`reviews.handle_report` 权限与前端举报入口均已删除，旧数据随迁移 `reviews/0015` 清除。

> 全局约定（认证 / 错误 / 分页 / CSRF）见 [API 总览](README.md)。相关设计记录：[ADR-0017：统一审核系统](../adr/0017-unified-moderation-system.md)、[ADR-0003：不抽共享生命周期基类](../adr/0003-no-shared-task-proposal-lifecycle-base.md)、[ADR-0004：署名反馈媒体上传](../adr/0004-feedback-media-tus-resumable-upload.md)、[ADR-0005：访问控制原则](../adr/0005-access-control-principle.md)

## 概念与约定

- 两个资源挂载于同一前缀（`reviews/urls.py`，DRF Router）：`/reviews/reviews/` 发布审核、`/reviews/feedbacks/` 意见反馈。`GET /reviews/` 为 Router 根视图，仅列出子资源，不是业务端点。
- 权限代号（`Meta.permissions`，ADR-0017）：`reviews.moderate`（发布审核）、`reviews.read_feedback`（查看并了结意见反馈）。`reviews.force_publish`（免审发布）作用于内容的创建路径，不经过本模块端点。`reviews.handle_report` 已随举报模块移除。
- **审核（Review）**状态机（`reviews/lifecycle.py`）：`pending` 待审 →`approved` 通过 / `rejected` 驳回；`approved` →`removed` 下架；`removed` 可再 `approve` 重新上架。**驳回评语必填**，通过 / 下架评语选填。审核行恰好挂一个父级（新闻 / 活动 / 教程），只门控「公开展示」，不改对象自身生命周期。
- 免审直通：持 `reviews.force_publish` 或站点策略 `content_review_enabled` 关闭时，新对象创建即 `approved`，不出现在待审队列。
- **不能自己批准自己创建的内容**（`403 不能审核自己创建的内容`）：`approve` 动作校验宿主创建者，持 `reviews.force_publish` 者除外（他们本就走免审直通）。否则「创建权 + `reviews.moderate`」就能绕过审核轴；驳回 / 下架不在此限。
- 审核动作写**通知**（category=`review`）：`approved` / `rejected` / `removed` 通知宿主主人（新闻作者 / 活动发起人 / 教程上传者）；反馈了结通知署名提交者。前端能力布尔见 [accounts.md](accounts.md)（`can_review_content` / `can_view_feedback`）。
- 对象侧的审核投影（`review_status` / `review_comment`、作者预览）见 [news.md](news.md)、[activities.md](activities.md)、[tutorials.md](tutorials.md)。征集作品的**复审**（录用 / 退稿）不是本模块的「审核」，见 [activities.md](activities.md)。
- 列表端点统一走全局分页（`page` 参数，每页 20；响应为 `count` / `next` / `previous` / `results` 信封）。

## 端点一览

| 方法 | 路径 | 认证 | 权限 | 说明 |
|---|---|---|---|---|
| GET | `/reviews/reviews/` | 登录 | `reviews.moderate` | 发布审核队列（三类统一轴，可按状态过滤） |
| GET | `/reviews/reviews/{id}/` | 登录 | `reviews.moderate` | 单条审核条目 |
| POST | `/reviews/reviews/{id}/approve/` | 登录 | `reviews.moderate` | 通过（待审 / 已下架 → 通过） |
| POST | `/reviews/reviews/{id}/reject/` | 登录 | `reviews.moderate` | 驳回（评语必填） |
| POST | `/reviews/reviews/{id}/remove/` | 登录 | `reviews.moderate` | 下架（已通过 → 下架） |
| POST | `/reviews/feedbacks/submit/` | 公开 | — | 提交意见反馈（匿名 / 署名） |
| GET | `/reviews/feedbacks/` | 登录 | `reviews.read_feedback` | 意见反馈列表 |
| GET | `/reviews/feedbacks/{id}/` | 登录 | 署名创建人本人或 `reviews.read_feedback` | 反馈详情 |
| POST | `/reviews/feedbacks/{id}/close/` | 登录 | `reviews.read_feedback` | 了结反馈 |

## 端点详情

### 发布审核队列

`GET /reviews/reviews/`

**认证**：登录；**权限**：`reviews.moderate`

**查询参数**

| 名称 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `status` | string | 否 | 按审核状态过滤：`pending` / `approved` / `rejected` / `removed`；省略返回全部 |
| `ordering` | string | 否 | 排序字段：`created_at` / `reviewed_at`，前缀 `-` 为降序；默认 `-created_at` |
| `page` | integer | 否 | 页码（全局分页，每页 20） |

**响应 `200 OK`**

```json
{
  "count": 1,
  "next": null,
  "previous": null,
  "results": [
    {
      "id": 12,
      "status": "pending",
      "comment": "",
      "reviewer": null,
      "reviewed_at": null,
      "target_type": "news",
      "target_id": 34,
      "title": "秋季运动会摄影记录",
      "created_at": "2026-09-18T09:12:30Z",
      "updated_at": "2026-09-18T09:12:30Z"
    }
  ]
}
```

`target_type` 取值 `news` / `activity` / `tutorial`（无父级的坏数据时为 `null`）；`target_id` 为对应对象主键，`title` 取对象标题。已审条目会带上 `comment` 与 `reviewer`（轻量用户引用：`id` / `username` / `nickname` / `avatar`）、`reviewed_at`。

**错误**：403 未登录或未持 `reviews.moderate`。

### 审核条目详情

`GET /reviews/reviews/{id}/`

**认证**：登录；**权限**：`reviews.moderate`

返回队列中单条同形对象（200）。403 同上；404 条目不存在。

### 通过

`POST /reviews/reviews/{id}/approve/`

**认证**：登录；**权限**：`reviews.moderate`

**请求体**：`comment`（string，选填）— 审核评语。

**响应 `200 OK`**：单条审核条目，`status` 变为 `approved`，`reviewer` / `reviewed_at` 记为操作者与当前时间；通知宿主主人（事件 `approved`）。对象随即对公众可见。

**错误**：400 当前状态非 `pending` / `removed`（`{"detail": "当前状态不可执行该审核动作"}`）；403；404。

### 驳回

`POST /reviews/reviews/{id}/reject/`

**认证**：登录；**权限**：`reviews.moderate`

**请求体**：`comment`（string，**必填**，去空白后非空）— 驳回评语，作者可在自己的预览中看到。

```json
{ "comment": "标题与正文不符，请修改后重新提交" }
```

**响应 `200 OK`**：单条审核条目，`status` 变为 `rejected`；通知宿主主人（事件 `rejected`）。对象保持不公开。

**错误**：400 评语为空（`{"detail": "请填写驳回评语"}`）；400 当前状态非 `pending`（`{"detail": "当前状态不可执行该审核动作"}`）；403；404。

### 下架

`POST /reviews/reviews/{id}/remove/`

**认证**：登录；**权限**：`reviews.moderate`

**请求体**：`comment`（string，选填）— 下架原因。

**响应 `200 OK`**：单条审核条目，`status` 变为 `removed`，对象从公开列表 / 详情消失；通知宿主主人（事件 `removed`）。

**错误**：400 当前状态非 `approved`（`{"detail": "当前状态不可执行该审核动作"}`）；403；404。

### 提交意见反馈

`POST /reviews/feedbacks/submit/`

**认证**：公开；**权限**：—

两种提交方式：**匿名**（默认；未登录只能走这条，仅纯文字）不记录提交者身份；**署名**须登录并显式声明 `disclose_identity=true`，身份对处理人可见，且可附媒体证据——附件经 attachments 接口上传，要求署名创建者本人、了结前（见 [attachments.md](attachments.md)）。站点启用 Turnstile 时，**匿名**请求须带人机校验 token；已登录请求跳过。

**请求体**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `title` | string | 是 | 标题（≤200 字符） |
| `description` | string | 否 | 详细说明，缺省为空串 |
| `category` | string | 是 | 类别：`suggestion` 建议 / `complaint` 投诉 / `other` 其他 |
| `contact` | string | 否 | 联系方式（≤100 字符），缺省为空串 |
| `disclose_identity` | boolean | 否 | 默认 `false`（匿名）；`true` 时须登录，反馈记入 `creator` |
| `turnstile_token` | string | 否 | 仅匿名且站点启用 Turnstile 时必带；已登录忽略 |

```json
{
  "title": "希望延长广播站开放时间",
  "description": "下午放学后 18:00 前能进录音间更好。",
  "category": "suggestion",
  "disclose_identity": true
}
```

**响应 `201 Created`**

```json
{
  "id": 21,
  "status": "pending",
  "title": "希望延长广播站开放时间",
  "description": "下午放学后 18:00 前能进录音间更好。",
  "category": "suggestion",
  "contact": "",
  "creator": { "id": 7, "username": "member", "nickname": "小李", "avatar": null },
  "closed_by": null,
  "closed_at": null,
  "close_note": "",
  "attachments": [],
  "created_at": "2026-09-18T09:30:00Z",
  "updated_at": "2026-09-18T09:30:00Z"
}
```

匿名提交时 `creator` 为 `null`。`attachments` 为附件对象数组（`id` / `file_url` / `file_type` / `file_name` / `file_size` / `uploaded_by` / `uploaded_at`）。

**错误**

| 状态码 | 场景 |
|---|---|
| 400 | `category` 非法（`{"category": ["类别须为建议、投诉或其他"]}`）；必填字段缺失或格式错误（DRF 字段级报错） |
| 400 | 未登录却声明署名（`{"detail": "署名提交需要登录"}`） |
| 400 | 匿名提交未过人机校验（`{"detail": "人机校验失败，请刷新后重试。"}`，仅站点启用 Turnstile 时） |
| 429 | 匿名节流：每 IP 每天 N 条（N 由站点策略 `feedback_anon_per_ip_per_day` 决定，默认 10；已登录请求不计入） |

### 意见反馈列表

`GET /reviews/feedbacks/`

**认证**：登录；**权限**：`reviews.read_feedback`（非持有人 403；本人署名反馈请走详情）

**查询参数**

| 名称 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `status` | string | 否 | `pending` 待处理 / `closed` 已了结 |
| `category` | string | 否 | `suggestion` / `complaint` / `other` |
| `search` | string | 否 | 在 `title`、`description` 中查找 |
| `ordering` | string | 否 | `created_at` / `updated_at`，默认 `-created_at` |
| `page` | integer | 否 | 页码（全局分页，每页 20） |

**响应 `200 OK`**

```json
{
  "count": 1,
  "next": null,
  "previous": null,
  "results": [
    {
      "id": 21,
      "status": "pending",
      "title": "希望延长广播站开放时间",
      "category": "suggestion",
      "contact": "",
      "creator": { "id": 7, "username": "member", "nickname": "小李", "avatar": null },
      "close_note": "",
      "attachment_count": 0,
      "created_at": "2026-09-18T09:30:00Z",
      "updated_at": "2026-09-18T09:30:00Z"
    }
  ]
}
```

匿名反馈的 `creator` 为 `null`。列表不含 `description` / `attachments`，详情才返回。

**错误**：403 未登录或未持 `reviews.read_feedback`。

### 意见反馈详情

`GET /reviews/feedbacks/{id}/`

**认证**：登录；**权限**：署名创建人本人，或 `reviews.read_feedback`

**响应 `200 OK`**：与提交反馈响应同形的详情对象（含 `description` 与 `attachments`）。

**错误**：403 未登录；404 反馈不存在或不在可查范围（非持有人查询他人反馈按 404 处理）。

### 了结意见反馈

`POST /reviews/feedbacks/{id}/close/`

**认证**：登录；**权限**：`reviews.read_feedback`

**请求体**：`note`（string，选填）— 了结说明。

```json
{ "note": "已线下跟进，调整后的开放时间下周生效" }
```

**响应 `200 OK`**：详情对象，`status` 变为 `closed`，`closed_by` / `closed_at` / `close_note` 落库。**署名**反馈会通知提交者（事件 `closed`）；匿名反馈无提交者，不通知。

**错误**：400 已了结（`{"detail": "当前状态不可了结"}`）；403；404。
