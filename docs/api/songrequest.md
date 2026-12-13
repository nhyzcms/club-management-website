# 跑操点歌 API（`events/modules/songrequest`）

`events` 的第二个形态模块（`module_key="songrequest"`）：在校生提交三平台单曲链接 → AI 文本初审 → 教师人工审核 → 每周每年级 1 个名额的班级轮换 → 广播台播放。

- 后端路由前缀 `/events/song/`（`events/urls.py` 以 `path("song/", include(...))` 挂载）；
- 学生端 `/#/song`、教师端 `/#/song/manage`、广播台 `/#/song/broadcast`；首页「重大活动」栏有「跑操点歌」入口；2026-12 起手机版首页同名入口也直接可达；
- 权限：`events.manage_songrequest`（配置 / 规则 / 排期）、`events.review_songrequest`（人工审核）、`events.broadcast_songrequest`（播放操作）；能力投影 `can_manage_songrequest` / `can_review_songrequest` / `can_broadcast_songrequest`；
- **平台由链接自动识别**（网易云 / QQ 音乐 / 酷狗），学生不再手选平台；服务端按链接抓平台元数据做「学生填写 × 平台曲目页」交叉校验（酷狗接口需登录态，明确降级为只按学生填写）。开关 `SONGREQUEST_METADATA_FETCH`（默认开，`0` 紧急关闭；测试默认关）。
- 表结构、轮换算法与 AI 初审边界见 [跑操点歌指南](../guides/song-request.md)；模块约定见 `events/modules/__init__.py`。

## 模块约定

- **认证**：公开端点匿名可用；学生端点要求登录，且通过「点歌学生闸门」——账号已完成认证（`is_verified`）且身份为在校生（`identity=student`；超管放行便于测试）。教师 / 广播端点按命名权限收口。
- **CSRF**：所有写请求带 `X-CSRFToken`；匿名读端点不要求。
- **节流**：投稿列表 / 提交视图（`/submissions/`、`/my/`，含 GET）按账号 30 次/时（`song_submit`）；链接元数据预览 60 次/时（`song_metadata`）；AI 测试连接 20 次/时（`song_ai_test`）；拉取模型清单 30 次/时（`song_ai_models`）——配额之外的第二道防线。
- **元数据抓取**：服务端只走标准库 `urllib`，单次 4 秒硬超时、成功结果缓存 24 小时；失败（超时 / 网络 / 响应形状变化 / 无此曲目）一律**不拦投稿**，按学生填写继续，仅在投稿上记 `metadata.status=unavailable`。抓到且归一化后不一致 → 落库前 400 打回，响应带 `code="metadata_mismatch"` 与 `fetched`，前端可一键回填。

## 端点一览

| 方法 | 路径 | 认证 / 权限 | 说明 |
|---|---|---|---|
| GET | `/events/song/portal/` | 公开 | 学生点歌台首屏：学期 / 年级班级 / 规则 / 本周与今日歌单；登录时附本人配额 |
| POST | `/events/song/profile/` | 登录 + 点歌学生 | 首次登记姓名 / 年级 / 班级（登记即锁定） |
| GET | `/events/song/submissions/`（别名 `/my/`） | 登录 | 我的投稿列表 |
| POST | `/events/song/submissions/` | 登录 + 点歌学生 | 提交点歌（201）；平台从链接识别，先做元数据交叉校验 |
| POST | `/events/song/submissions/{id}/withdraw/` | 登录（本人） | 撤回未播放投稿 |
| POST | `/events/song/submissions/{id}/appeal/` | 登录（本人） | AI 初审未通过后申请人工复核 |
| GET | `/events/song/playlist/` | 公开 | 本周 / 今日歌单（不显示学生姓名） |
| POST | `/events/song/metadata/` | 登录 + 点歌学生 | 链接预览：识别平台并抓平台元数据（提交前核对） |
| GET | `/events/song/tracks/` | 登录 | 已知曲目索引（前端提交前查重，不含学生信息） |
| GET / PUT | `/events/song/admin/config/` | `manage_songrequest` | 学期 / 年级班级 / 准入规则配置 |
| GET | `/events/song/admin/seasons/` | `manage_songrequest` | 全部学期一览（切换器 / 历史归档） |
| POST | `/events/song/admin/season/` | `manage_songrequest` | 激活 / 归档指定学期 |
| GET / PUT | `/events/song/admin/ai/` | `manage_songrequest` | AI 审核配置（全局单例；`api_key` 写后不可读） |
| POST | `/events/song/admin/ai/test/` | `manage_songrequest` | 用当前草稿参数发一次最小对话请求（20/时） |
| POST | `/events/song/admin/ai/models/` | `manage_songrequest` | 代理服务商 `/models` 的模型清单（30/时） |
| GET | `/events/song/admin/review/` | `review_songrequest` 或 `manage_songrequest` | 待人工审核队列 |
| POST | `/events/song/admin/review/{pk}/` | 同上 | 通过 / 不通过 |
| GET | `/events/song/admin/pool/` | 同上 | 已通过、待抽取的投稿池 |
| GET | `/events/song/admin/week/` | `manage_songrequest` | 本周抽取与顺延（carry） |
| POST | `/events/song/admin/week/{draw_id}/redraw/` | `manage_songrequest` | 教师重抽 |
| GET | `/events/song/admin/stats/` | `manage_songrequest` | 投稿 / 播放 / 班级覆盖统计 |
| GET | `/events/song/admin/report/` | `manage_songrequest` | 周报：最近或指定 ISO 周的入选名单 |
| GET | `/events/song/admin/submissions/` | `manage_songrequest` | 投稿检索（状态 / 年级 / 班级 / 关键词 + 分页） |
| GET | `/events/song/admin/audit/` | `manage_songrequest` | 审计日志（按动作筛选 + 分页） |
| GET | `/events/song/admin/export/submissions.xlsx` | `manage_songrequest` | 导出投稿 Excel（受当前筛选条件影响） |
| GET | `/events/song/admin/export/schedule.xlsx` | `manage_songrequest` | 导出某一周排期 Excel（默认最近一周） |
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
{"title": "歌名", "artist": "演唱者", "url": "https://music.163.com/song?id=…"}
```

- `url` **必填**，只认主流平台的**单曲页**：歌单、排行榜、电台、MV / 短视频与 QQ 音乐短链会被拒绝；平台从链接自动识别，`platform` 字段仅为兼容旧客户端保留（传了也不作为判据）。
- 落库前先按链接抓平台元数据，把歌名 / 演唱者归一化后与 `title` / `artist` 比对：不一致返回 **400**，`{"detail": "链接里的歌曲是《…》— …，与填写的不一致；…", "code": "metadata_mismatch", "fetched": {"title": "…", "artist": "…"}}`。抓不到（酷狗 / 超时 / 接口变化）不拦投稿，按学生填写继续，并在 `metadata` 快照记 `unavailable` 与原因。
- VIP 专享 / 版权下架无法在提交时判断，播放当日确认（失效可换同班下一首）。服务端按「归一化歌名 + 演唱者」与平台单曲 ID（`url_key`）去重：已在待播池 / 审核队列，或近 30 天已播过，均返回 400。

**响应 `201 Created`**：`{"submission": {…}, "me": {…}}`。投稿对象含 `metadata_verified`（是否已与平台元数据核对一致）；教师端另含 `metadata` 快照（`status` = `matched` / `mismatch` / `unavailable`，以及平台返回的歌名 / 演唱者 / 专辑 / 时长 / 检查时间）。

**配额（同时生效，全部 400 拒绝）**：

- 同一学生同时最多 1 首处于 `ai_pending / manual_pending / approved / scheduled`；
- 每学期成功播放最多 1 首；
- 每学期提交 ≤ 3 次（含打回重投）；
- 单日 ≤ 2 次。

### 链接预览 `POST /events/song/metadata/`

**认证**：登录 + 点歌学生；60 次/时。请求 `{"url": "…"}`，返回：

```json
{
  "platform": "netease",
  "platform_label": "网易云音乐",
  "track_id": "123456",
  "url_key": "netease:123456",
  "canonical_url": "https://music.163.com/song?id=123456",
  "metadata": {"title": "…", "artist": "…", "album": "…", "duration_ms": 215000},
  "reason": ""
}
```

`metadata=null` 时 `reason` 是可直接展示的中文降级说明（酷狗需登录态 / 抓取失败 / 不是单曲页）。前端用它做「一键回填」与提交前核对；真正的拦截仍在提交接口，预览本身不改数据。

### 已知曲目索引 `GET /events/song/tracks/`

**认证**：登录。返回 `{results: [{id, title, artist, platform, url_key, status, played_at}]}`，口径与后端去重一致：本赛季待播 / 审核中的活跃投稿 + 近 30 天已播放。只有曲目元数据，不含学生信息；前端在提交前做归一化查重，后端仍会兜底复核。

### 撤回 / 申请复核

`POST /events/song/submissions/{id}/withdraw/`：只允许未播放的投稿；撤回释放「同时 1 首」名额。`POST /events/song/submissions/{id}/appeal/`：仅 `ai_rejected` 且尚未申请过；转人工后不占播放名额。

### `GET /events/song/playlist/`

**认证**：公开。返回本周与今日的抽取记录（`week` / `today`），只含年级 / 班级 / 歌名 / 平台 / 链接，**不含学生姓名**。

## 教师端

2026-12 起管理能力全部在网站前端 `/#/song/manage`：配置、AI、审核、排期、周报、投稿检索、审计与导出。Django 后台只保留只读一览 + 超级管理员删除整学期（避免两处都能写、以哪边为准说不清）。

### 配置 `GET / PUT /events/song/admin/config/`

`GET` 可带 `?season=<id>` 切换历史学期（缺省 = 进行中 / 最近一个学期）。`PUT` 请求体（顶层三块）：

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
- 响应含 `writable`（已归档学期只读）与 `ai` 摘要（`configured` / `enabled` / `model`）。AI 配置不在这里，见下节。

### 学期一览 / 切换 `GET /events/song/admin/seasons/`

返回 `{active_id, seasons: [...]}`；每个学期含 `id / name / start_date / end_date / run_weekdays / status / status_label / is_active / writable / counts`（`students` / `submissions` / `played` / `classes` / `covered_classes`）。归档学期只读；`POST /events/song/admin/season/` 用 `{"action": "activate" | "archive", "season_id": 可选}` 切换。

### AI 配置 `GET / PUT /events/song/admin/ai/`

全局单例；`GET` 只回配置与 `api_key_set`，**`api_key` 永不回显**。`PUT` 字段：`enabled` / `base_url` / `api_key`（留空 = 保持原值）/ `model` / `extra_headers`（字符串键值对）/ `timeout_seconds`（5–120）/ `temperature`（0–2，步进 0.1）/ `prompt_prefix`（≤4000 字）。`enabled` 关闭或缺少 Base URL / 模型时，投稿直接转人工。

### AI 测试 `POST /events/song/admin/ai/test/` / 模型清单 `POST /events/song/admin/ai/models/`

两者都接受与 `PUT` 同名的**草稿参数**（不落库），用于管理员填完还没保存时先验证：

- `test` 返回 `{ok, latency_ms, model, reply}` 或 `{ok: false, error}`（HTTP 200，按 `ok` 展示；不回显 API Key）。限 20 次/时。
- `models` 代理服务商 `POST {base_url}/models`，只回 `{ok: true, models: ["…"]}` 或 `{ok: false, error}`；不内置写死清单。限 30 次/时。

### 审核

- `GET /events/song/admin/review/`：待人工队列。超过 10 分钟仍停在 `ai_pending` 的投稿会在读取时自动转人工（防线程被杀后卡死）。
- `POST /events/song/admin/review/{pk}/`：`{"action": "approve" | "reject", "note": "…"}`；`note` 可选、≤500 字。通过进入待抽取池；不通过不占播放名额，学生可在限额内修改重投。
- `GET /events/song/admin/pool/`：状态为 `approved` 的待抽取池。

### 周计划与重抽

- `GET /events/song/admin/week/`：`{season, week: {iso_year, iso_week, grade_order}, draws, carry}`。`draws` 是本周抽取，`carry` 是顺延到本周的补抽。
- `POST /events/song/admin/week/{draw_id}/redraw/`：教师重抽（例如链接失效或人为调整）。

### `GET /events/song/admin/stats/`

返回学期、投稿数、学生档案数、已播放数、班级总数、已覆盖班级数，以及按状态的计数 `by_status`。

### 周报 `GET /events/song/admin/report/`

返回 `{report, weeks}`：

- `report`：`{week: {iso_year, iso_week, label, start_date, end_date}, rows: [...], counts: {slots, selected, played, scheduled, deferred, invalid, vacant}, reported_at}`；`rows` 逐条列出年级 / 班级 / 学生 / 歌曲 / 平台 / 链接 / 状态 / 排期日期 / 顺延来源 / 备注，已播放、顺延、失效、空缺都如实列出。
- `weeks`：最近 26 个周次及是否已发（`reported`）。
- 可带 `?iso_year=&iso_week=` 查看指定周；缺省 = 最近一个已发送的周报（没有则 `report=null`）。
- **每个 ISO 周结束（进入下一周）后只发一次**：`SongWeek.report_sent_at` 幂等；触发点有三条（学生首屏 / 管理页惰性补发、管理命令 `songrequest_week_report`、管理员打开本接口），互为兜底。名单通知走 `notify_perm`，收件人是持 `events.manage_songrequest` 的人。
- **CSV 导出由前端生成**（管理页「导出 CSV」）：只导出真的抽到歌的条目（`selected`），空缺 / 无候选留在页面表格里做审计。Excel 导出见下节。

### 投稿检索与审计

- `GET /events/song/admin/submissions/`：查询参数 `status` / `grade`（年级键）/ `klass`（班级名）/ `q`（歌名 / 歌手 / 学生姓名 / 用户名）/ `page` / `page_size`（10–100，默认 30）。返回 `{season, total, page, page_size, results}`，每条含学生信息与 `metadata` 快照。
- `GET /events/song/admin/audit/`：查询参数 `action` / `page` / `page_size`（默认 50）。返回 `{season, total, page, page_size, results}`；动作标签覆盖 AI 初审 / 转人工 / 人工通过 / 驳回 / 复核 / 撤回 / 播放 / 失效 / 停跑 / 重抽 / 学期启停 / 配置保存 / AI 测试 / 两种导出。

### Excel 导出

- `GET /events/song/admin/export/submissions.xlsx`：沿用 `submissions` 的筛选条件；列含提交时间 / 年级 / 班级 / 学生 / 歌名 / 演唱者 / 平台 / 链接 / 状态 / AI 理由 / 审核理由 / 审核人 / 审核时间 / 播放时间 / 元数据核验。
- `GET /events/song/admin/export/schedule.xlsx`：可带 `?iso_year=&iso_week=`；缺省最近一周。列含周次 / 排期日期 / 年级 / 班级 / 歌曲 / 演唱者 / 平台 / 链接 / 学生 / 状态 / 顺延自 / 备注。
- 两条都做公式注入防护（危险前缀前置单引号），并写审计（`export_submissions` / `export_schedule`）。

## 广播室

- `GET /events/song/broadcast/today/`：`{season, date, running, draws}`；`running=false` 表示今天不是跑操日。
- `POST /events/song/broadcast/draws/{draw_id}/`：`{"action": "played"}` 标记已播放；`{"action": "invalid", "note": "链接失效"}` 作废本次并换同班下一首。
- `POST /events/song/broadcast/stop/`：今日停跑，名额顺延（仍记原周）；响应 `{"count": N}`。

## 状态机与通知

投稿状态：`ai_pending → ai_rejected / manual_pending → approved / rejected → scheduled → played / invalid / withdrawn`。

- **AI 技术失败 / 未配置 / 超时一律转人工**，绝不自动打回；AI 打回保留一次人工复核入口。
- 站内通知源 `songrequest`，事件串 `submitted / ai_rejected / approved / rejected / played / invalid / week_report`。
- 所有教师 / 广播写操作写 `SongAuditLog`（操作者 / 动作 / 目标 / 详情）；整学期删除只保留在 Django 后台（超级管理员），审计行在学期删除后保留（`season` 置空）。

## 错误

| 状态码 | 场景 |
|---|---|
| 400 | 业务拒绝（未开放 / 班级已锁定 / 配额用尽 / 重复歌曲 / 链接不合法 / 元数据与填写不一致 / 状态不允许） |
| 401 | 未登录 |
| 403 | 未完成认证 / 非在校生 / 无对应权限 |
| 404 | 投稿或抽取记录不存在（或不属于本人） |
| 429 | 投稿尝试超过 30 次/时（元数据预览 / AI 测试 / 模型清单另有各自额度） |
