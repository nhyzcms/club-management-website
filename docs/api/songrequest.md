# 跑操点歌 API（`events/modules/songrequest`）

`events` 的第二个形态模块（`module_key="songrequest"`）：在校生提交三平台单曲链接 → AI 文本初审 → 教师人工审核 → 每周每年级 1 个名额的班级轮换 → 广播台播放。

- 后端路由前缀 `/events/song/`（`events/urls.py` 以 `path("song/", include(...))` 挂载）；
- 学生端 `/#/song`、教师端 `/#/song/manage`、广播台 `/#/song/broadcast`；首页「重大活动」栏有「跑操点歌」入口；
- 权限：`events.manage_songrequest`（配置 / 规则 / 排期）、`events.review_songrequest`（人工审核）、`events.broadcast_songrequest`（播放操作）；能力投影 `can_manage_songrequest` / `can_review_songrequest` / `can_broadcast_songrequest`；
- 表结构、轮换算法与 AI 初审边界见 [跑操点歌指南](../guides/song-request.md)；模块约定见 `events/modules/__init__.py`。

## 模块约定

- **认证**：公开端点匿名可用；学生端点要求登录，且通过「点歌学生闸门」——账号已完成认证（`is_verified`）且身份为在校生（`identity=student`；超管放行便于测试）。教师 / 广播端点按命名权限收口。
- **CSRF**：所有写请求带 `X-CSRFToken`；匿名读端点不要求。
- **节流**：投稿列表 / 提交视图（`/submissions/`、`/my/`，含 GET）额外按账号 30 次/时（`song_submit`），配额之外的第二道防线。

## 端点一览

| 方法 | 路径 | 认证 / 权限 | 说明 |
|---|---|---|---|
| GET | `/events/song/portal/` | 公开 | 学生点歌台首屏：学期 / 年级班级 / 规则 / 本周与今日歌单；登录时附本人配额 |
| POST | `/events/song/profile/` | 登录 + 点歌学生 | 首次登记姓名 / 年级 / 班级（登记即锁定） |
| GET | `/events/song/submissions/`（别名 `/my/`） | 登录 | 我的投稿列表 |
| POST | `/events/song/submissions/` | 登录 + 点歌学生 | 提交点歌（201） |
| POST | `/events/song/submissions/{id}/withdraw/` | 登录（本人） | 撤回未播放投稿 |
| POST | `/events/song/submissions/{id}/appeal/` | 登录（本人） | AI 初审未通过后申请人工复核 |
| GET | `/events/song/playlist/` | 公开 | 本周 / 今日歌单（不显示学生姓名） |
| GET / PUT | `/events/song/admin/config/` | `manage_songrequest` | 学期 / 年级班级 / 准入规则配置 |
| POST | `/events/song/admin/season/` | `manage_songrequest` | 激活 / 归档当前学期 |
| GET | `/events/song/admin/review/` | `review_songrequest` 或 `manage_songrequest` | 待人工审核队列 |
| POST | `/events/song/admin/review/{pk}/` | 同上 | 通过 / 不通过 |
| GET | `/events/song/admin/pool/` | 同上 | 已通过、待抽取的投稿池 |
| GET | `/events/song/admin/week/` | `manage_songrequest` | 本周抽取与顺延（carry） |
| POST | `/events/song/admin/week/{draw_id}/redraw/` | `manage_songrequest` | 教师重抽 |
| GET | `/events/song/admin/stats/` | `manage_songrequest` | 投稿 / 播放 / 班级覆盖统计 |
| GET | `/events/song/broadcast/today/` | `broadcast_songrequest` 或 `manage_songrequest` | 广播台今日曲目 |
| POST | `/events/song/broadcast/draws/{draw_id}/` | 同上 | 标记已播放 / 链接失效 |
| POST | `/events/song/broadcast/stop/` | 同上 | 今日停跑（名额顺延） |

## 学生端

### `GET /events/song/portal/`

**认证**：公开。匿名也能看学期、规则、歌单；登录时 `me` 为本人剩余配额，`profile` 为昵称 / 身份 / 是否已认证。

```json
{
  "authenticated": true,
  "season": {"id": 2, "name": "2026 秋季", "start_date": "2026-09-01", "end_date": "2027-01-20",
             "run_weekdays": [1, 3, 5], "status": "active", "status_label": "进行中"},
  "grades": [{"key": "g1", "label": "高一", "sort": 2, "round_no": 1,
              "classes": [{"name": "1班", "sort": 0}]}],
  "rule": {"blocked_regions": ["kr"], "blocked_region_labels": ["韩国"],
           "allow_instrumental": true, "banned_song_count": 0, "banned_ip_count": 0},
  "me": {"registered": true, "submit_limit": 3, "submit_used": 1, "submit_remaining": 2,
         "daily_limit": 2, "daily_used": 0, "success_limit": 1, "success_used": 0,
         "active": false, "can_submit": true, "reason": ""},
  "profile": {"nickname": "张三", "identity": "student", "is_verified": true},
  "week": [{"id": 12, "week": {"iso_year": 2026, "iso_week": 49}, "slot_index": 1,
            "grade": "高一", "class_name": "1班", "scheduled_date": "2026-12-07",
            "status": "scheduled", "status_label": "已排期", "song": {"id": 9, "title": "…"}}],
  "today": []
}
```

首屏只读：会在学期日期范围内惰性补建周 / 日抽取（`ensure_week` / `ensure_day`），首屏异常不会白屏（`week` / `today` 退回空数组）。

### `POST /events/song/profile/`

**认证**：登录 + 点歌学生。JSON：

```json
{"real_name": "张三", "grade_key": "g1", "class_name": "1班"}
```

登记成功后该学期**班级锁定**（下学期自动解锁）；重复提交会返回 400「班级已在首次登记时锁定，下学期才会自动解锁」。响应含 `student`（含 `class_locked`）与最新 `me` 配额。

### `POST /events/song/submissions/`

**认证**：登录 + 点歌学生。JSON：

```json
{"title": "歌名", "artist": "演唱者", "platform": "netease", "url": "https://music.163.com/song?id=…"}
```

`platform ∈ netease / qq / kugou / other`（以模型 choices 为准）。链接只认主流平台的**单曲页**：歌单、排行榜、电台、MV / 短视频与 QQ 音乐短链会被拒绝；VIP 专享 / 版权下架无法在提交时判断，播放当日确认（失效可换同班下一首）。服务端按「归一化歌名 + 演唱者」与平台单曲 ID 去重：已在待播池 / 审核队列，或近 30 天已播过，均返回 400。

**响应 `201 Created`**：`{"submission": {…}, "me": {…}}`。

**配额（同时生效，全部 400 拒绝）**：

- 同一学生同时最多 1 首处于 `ai_pending / manual_pending / approved / scheduled`；
- 每学期成功播放最多 1 首；
- 每学期提交 ≤ 3 次（含打回重投）；
- 单日 ≤ 2 次。

### 撤回 / 申请复核

`POST /events/song/submissions/{id}/withdraw/`：只允许未播放的投稿；撤回释放「同时 1 首」名额。`POST /events/song/submissions/{id}/appeal/`：仅 `ai_rejected` 且尚未申请过；转人工后不占播放名额。

### `GET /events/song/playlist/`

**认证**：公开。返回本周与今日的抽取记录（`week` / `today`），只含年级 / 班级 / 歌名 / 平台 / 链接，**不含学生姓名**。

## 教师端

### 配置 `GET / PUT /events/song/admin/config/`

`PUT` 请求体（顶层三块）：

```json
{
  "season": {"id": 2, "name": "2026 秋季", "start_date": "2026-09-01",
             "end_date": "2027-01-20", "run_weekdays": [1, 3, 5], "status": "active"},
  "grades": [{"key": "g1", "label": "高一", "sort": 2, "classes": ["1班", "2班"]}],
  "rule": {"banned_ip_keywords": [], "banned_song_keys": [], "banned_artists": [],
           "banned_title_keywords": [], "blocked_regions": [], "allow_instrumental": true,
           "custom_prompt": ""}
}
```

- `run_weekdays`：跑操日，ISO 1–7，不能重复；`status` 为 `active` 时会把其他 active 学期归档（唯一约束）。
- `grades` 至少一个；`key` 唯一；同年级班级名不能重复。`classes` 是字符串数组。
- 识别码 / AI 配置不在这里：AI 配置在 Django 后台 `活动 → 跑操点歌 AI 审核配置`（Base URL / 模型 / API Key / 自定义请求头 / 超时 / 温度 / 前置提示词 / **启用 AI 审核**；key 写后不可读）。`enabled` 关闭或缺少 Base URL / 模型时，投稿直接转人工。

### 审核

- `GET /events/song/admin/review/`：待人工队列。超过 10 分钟仍停在 `ai_pending` 的投稿会在读取时自动转人工（防线程被杀后卡死）。
- `POST /events/song/admin/review/{pk}/`：`{"action": "approve" | "reject", "note": "…"}`；`note` 可选、≤500 字。通过进入待抽取池；不通过不占播放名额，学生可在限额内修改重投。
- `GET /events/song/admin/pool/`：状态为 `approved` 的待抽取池。

### 周计划与重抽

- `GET /events/song/admin/week/`：`{season, week: {iso_year, iso_week, grade_order}, draws, carry}`。`draws` 是本周抽取，`carry` 是顺延到本周的补抽。
- `POST /events/song/admin/week/{draw_id}/redraw/`：教师重抽（例如链接失效或人为调整）。

### `GET /events/song/admin/stats/`

返回学期、投稿数、学生档案数、已播放数、班级总数、已覆盖班级数，以及按状态的计数 `by_status`。

## 广播室

- `GET /events/song/broadcast/today/`：`{season, date, running, draws}`；`running=false` 表示今天不是跑操日。
- `POST /events/song/broadcast/draws/{draw_id}/`：`{"action": "played"}` 标记已播放；`{"action": "invalid", "note": "链接失效"}` 作废本次并换同班下一首。
- `POST /events/song/broadcast/stop/`：今日停跑，名额顺延（仍记原周）；响应 `{"count": N}`。

## 状态机与通知

投稿状态：`ai_pending → ai_rejected / manual_pending → approved / rejected → scheduled → played / invalid / withdrawn`。

- **AI 技术失败 / 未配置 / 超时一律转人工**，绝不自动打回；AI 打回保留一次人工复核入口。
- 站内通知源 `songrequest`，事件串 `submitted / ai_rejected / approved / rejected / played / invalid`。
- 所有教师 / 广播写操作写 `SongAuditLog`（操作者 / 动作 / 目标 / 详情）。

## 错误

| 状态码 | 场景 |
|---|---|
| 400 | 业务拒绝（未开放 / 班级已锁定 / 配额用尽 / 重复歌曲 / 链接不合法 / 状态不允许） |
| 401 | 未登录 |
| 403 | 未完成认证 / 非在校生 / 无对应权限 |
| 404 | 投稿或抽取记录不存在（或不属于本人） |
| 429 | 投稿尝试超过 30 次/时 |
