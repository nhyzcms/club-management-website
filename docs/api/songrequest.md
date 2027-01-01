# 跑操点歌 API（`events/modules/songrequest`）

`events` 的第二个形态模块（`module_key="songrequest"`）：在校生与教师提交三平台单曲链接 → AI 文本初审 → 教师人工审核 → 每周每年级 1 个名额的班级轮换 → 广播台播放。

- 后端路由前缀 `/events/song/`（`events/urls.py` 以 `path("song/", include(...))` 挂载）；
- 点歌端 `/#/song`（学生 / 教师）、管理端 `/#/song/manage`、广播台 `/#/song/broadcast`；首页「重大活动」栏有「跑操点歌」入口；2026-12 起手机版首页同名入口也直接可达；
- 权限：`events.manage_songrequest`（配置 / 规则 / 排期）、`events.review_songrequest`（人工审核）、`events.broadcast_songrequest`（播放操作）、`events.unarchive_songrequest`（取消学期归档，默认只授给超管，可按需授予管理员）；能力投影 `can_manage_songrequest` / `can_review_songrequest` / `can_broadcast_songrequest` / `can_unarchive_songrequest`；
- **平台由链接自动识别**（网易云 / QQ 音乐 / 酷狗），学生不再手选平台；服务端按链接抓平台元数据做「学生填写 × 平台曲目页」交叉校验（酷狗接口需登录态，明确降级为只按学生填写）。开关 `SONGREQUEST_METADATA_FETCH`（默认开，`0` 紧急关闭；测试默认关）。
- **学期公告（2026-12）**：每学期绑定一份 PDF / Word 公告（≤20 MB），启用学期前必须先上传；投稿人点开阅读并「已确认」留痕，确认不阻断投稿。
- 表结构、轮换算法与 AI 初审边界见 [跑操点歌指南](../guides/song-request.md)；模块约定见 `events/modules/__init__.py`。

## 模块约定

- **认证**：公开端点匿名可用；点歌端点要求登录，且通过「点歌资格闸门」——账号已完成认证（`is_verified`）且身份为**在校生或教师**（`identity` ∈ `student` / `teacher`，2026-12 起教师也可参与；超管放行便于测试）。管理与广播端点按命名权限收口。
- **CSRF**：所有写请求带 `X-CSRFToken`；匿名读端点不要求。
- **节流**：投稿列表 / 提交视图（`/submissions/`、`/my/`，含 GET）按账号 30 次/时（`song_submit`）；链接元数据预览 60 次/时（`song_metadata`）；AI 测试连接 20 次/时（`song_ai_test`）；拉取模型清单 30 次/时（`song_ai_models`）；联网搜索测试 30 次/时（`song_ai_search_test`）——配额之外的第二道防线。
- **元数据抓取**：服务端只走标准库 `urllib`，单次 4 秒硬超时、成功结果缓存 24 小时；失败（超时 / 网络 / 响应形状变化 / 无此曲目）一律**不拦投稿**，按学生填写继续，仅在投稿上记 `metadata.status=unavailable`。抓到且归一化后不一致 → 落库前 400 打回，响应带 `code="metadata_mismatch"` 与 `fetched`，前端可一键回填。
- **归档学期只读**：已归档学期的配置、公告、审核、排期、广播等写操作一律 400 / 403；唯一出口是 `unarchive`（需 `events.unarchive_songrequest`）。
- **活动级中止（v1.8.0）**：`SongSeason.suspended / suspend_reason / suspended_at / suspended_by`。中止期间学生写端点返回 400 `{"detail": "点歌系统暂时中止服务，请等待系统恢复。", "suspended": true, "suspend_reason": "…"}`；管理端端点不受影响；`portal` 返回 `suspended` / `suspend_reason`，且 `grades` 为空数组、`rule` 为 `null`；学期 payload（`season`、`seasons[]`、`season` 写接口响应）含 `suspended` / `suspend_reason`。
- **配置快照**：每次保存配置 / AI 配置前留一份快照（学期配置留最近 20 份、AI 配置 10 份），可撤销**上一次**保存；撤销会消费掉那份快照，同一份不能重复撤销。

## 端点一览

| 方法 | 路径 | 认证 / 权限 | 说明 |
|---|---|---|---|
| GET | `/events/song/portal/` | 公开 | 点歌台首屏：学期 / 公告 / 年级班级 / 规则 / **待播队列**（`queue`）；登录时附本人配额 |
| GET | `/events/song/announcement/file/` | 公开（进行中学期）/ `manage_songrequest`（历史学期） | 学期公告原文件（内联预览 / 下载） |
| POST | `/events/song/announcement/ack/` | 登录 + 点歌资格（在校生 / 教师） | 确认已阅读本学期公告 |
| POST | `/events/song/profile/` | 登录 + 点歌资格（在校生 / 教师） | 首次登记年级 / 班级（姓名锁定账户实名，登记即锁定） |
| GET | `/events/song/submissions/`（别名 `/my/`） | 登录 | 我的投稿列表 |
| POST | `/events/song/submissions/` | 登录 + 点歌资格（在校生 / 教师） | 提交点歌（201）；平台从链接识别，先做元数据交叉校验 |
| POST | `/events/song/submissions/{id}/withdraw/` | 登录（本人） | 撤回未播放投稿 |
| POST | `/events/song/submissions/{id}/appeal/` | 登录（本人） | AI 初审未通过后申请人工复核 |
| GET | `/events/song/playlist/` | 公开 | 待播队列（`queue`，不显示学生姓名） |
| POST | `/events/song/metadata/` | 登录 + 点歌资格（在校生 / 教师） | 链接预览：识别平台并抓平台元数据（提交前核对） |
| GET | `/events/song/tracks/` | 登录 | 已知曲目索引（前端提交前查重，不含学生信息） |
| GET / PUT | `/events/song/admin/config/` | `manage_songrequest` | 学期 / 年级班级 / 准入规则配置（GET 附 `previous_structure`） |
| POST | `/events/song/admin/config/undo/` | `manage_songrequest` | 撤销当前学期上一次配置保存 |
| POST | `/events/song/admin/announcement/` | `manage_songrequest` | 上传 / 替换学期公告（multipart：`season` + `file`） |
| GET | `/events/song/admin/seasons/` | `manage_songrequest` | 全部学期一览（切换器 / 历史归档） |
| GET | `/events/song/admin/season/inheritance/` | `manage_songrequest` | 启用新学期前预览：上学期可继承的未播放歌曲与跳过原因（只读） |
| POST | `/events/song/admin/season/` | `manage_songrequest`；`unarchive` 另需 `unarchive_songrequest` | 激活 / 归档 / 取消归档 / 中止 / 恢复指定学期（`activate` / `archive` / `unarchive` / `suspend` / `resume`；`suspend` 必带 `reason`；`activate` 可带 `inherit_unplayed` / `use_previous_grade_class`） |
| GET / PUT | `/events/song/admin/ai/` | `manage_songrequest` | AI 审核配置（全局单例；`api_key` 写后不可读） |
| POST | `/events/song/admin/ai/undo/` | `manage_songrequest` | 撤销上一次 AI 配置保存 |
| POST | `/events/song/admin/ai/test/` | `manage_songrequest` | 用当前草稿参数发一次最小对话请求（20/时） |
| POST | `/events/song/admin/ai/search-test/` | `manage_songrequest` | 用当前草稿搜索参数发一次固定词真实搜索（不落库；30/时） |
| POST | `/events/song/admin/ai/models/` | `manage_songrequest` | 代理服务商 `/models` 的模型清单（30/时） |
| GET / POST | `/events/song/admin/ai/rereview/` | `manage_songrequest` | AI 重审所有歌曲：GET 进度 / 可重审数量，POST 发起异步重审 |
| POST | `/events/song/admin/ai/rereview/stop/` | `manage_songrequest` | 停止进行中的 AI 重审（当前歌曲跑完后停） |
| GET | `/events/song/admin/review/` | `review_songrequest` 或 `manage_songrequest` | 待人工审核队列 |
| POST | `/events/song/admin/review/{pk}/` | 同上 | 通过 / 不通过 |
| POST | `/events/song/admin/review/{pk}/change/` | 同上 | 审计页改判（`action` + `note` + `version`；复用审核 / 队列驳回流程） |
| POST | `/events/song/admin/review/{pk}/undo/` | 同上 | 撤销人工审核，回到待人工审核 |
| GET | `/events/song/admin/pool/` | 同上 | 已通过、待抽取的投稿池 |
| POST | `/events/song/admin/pool/{submission_id}/reject/` | `review_songrequest` 或 `manage_songrequest` | 待播池兜底驳回（`note` 必填）：`approved` → `rejected`，不回到审核队列 |
| GET | `/events/song/admin/week/` | `manage_songrequest` | 本周抽取与顺延（carry） |
| POST | `/events/song/admin/week/{draw_id}/redraw/` | `manage_songrequest` | 教师重抽 |
| POST | `/events/song/admin/week/{draw_id}/undo-redraw/` | `manage_songrequest` | 撤销重抽（新曲回池、原曲恢复） |
| GET | `/events/song/admin/stats/` | `manage_songrequest` | 投稿 / 播放 / 班级覆盖统计 |
| GET | `/events/song/admin/report/` | `manage_songrequest` | 周报：最近或指定 ISO 周的入选名单 |
| GET | `/events/song/admin/submissions/` | `manage_songrequest` | 投稿检索（状态 / 年级 / 班级 / 关键词 + 分页） |
| POST | `/events/song/admin/submissions/{pk}/ai-retry/` | `review_songrequest` 或 `manage_songrequest` | 重跑 AI 初审 |
| POST | `/events/song/admin/submissions/{pk}/restore/` | `manage_songrequest` | 恢复学生已撤回的投稿 |
| GET | `/events/song/admin/students/` | `manage_songrequest` | 学生名单：本学期已登记学生（含未投稿；年级 / 班级 / 关键词筛选 + 分页） |
| POST | `/events/song/admin/students/{pk}/profile/` | `manage_songrequest` | 更正点歌档案姓名 / 年级 / 班级（姓名同步写穿账户实名），可解锁重登记 |
| POST | `/events/song/admin/students/{pk}/refund/` | `manage_songrequest` | 退还 1 次提交次数 |
| GET | `/events/song/admin/audit/` | `manage_songrequest` | 审计日志（按动作筛选 + 分页） |
| GET | `/events/song/admin/export/submissions.xlsx` | `manage_songrequest` | 导出投稿 Excel（受当前筛选条件影响） |
| GET | `/events/song/admin/export/schedule.xlsx` | `manage_songrequest` | 导出某一周排期 Excel（默认最近一周） |
| POST | `/events/song/admin/next-week/generate/` | `manage_songrequest` | 提前生成下周排期（须本周跑操日结束） |
| GET | `/events/song/admin/export/next-week.xlsx` | `manage_songrequest` | 导出次周准备歌单（需先提前生成） |
| GET | `/events/song/broadcast/today/` | `broadcast_songrequest` 或 `manage_songrequest` | 广播台今日曲目 |
| POST | `/events/song/broadcast/draws/{draw_id}/` | 同上 | 标记已播放 / 链接失效 |
| POST | `/events/song/broadcast/draws/{draw_id}/undo/{action}/` | 同上 | 撤销误操作：`action` = `played` / `invalid` |
| POST | `/events/song/broadcast/stop/` | 同上 | 今日停跑（名额顺延） |
| POST | `/events/song/broadcast/resume/` | 同上 | 误点「今日停跑」后恢复本日播放 |
| GET | `/events/song/admin/queue/` | `manage_songrequest` | **待播队列**（新模型）：队列 / 最近处理 / 水位 / 导出变化提示；读时兜底补水 |
| POST | `/events/song/admin/queue/refill/` | `manage_songrequest` | 补满到水位 K |
| POST | `/events/song/admin/queue/enqueue/` | `manage_songrequest` | 手动再抽一首（队尾 +1，不受水位限制） |
| POST | `/events/song/admin/queue/{item_id}/redraw/` | `manage_songrequest` | 原位重抽（原条目 → replaced，同位置同年级另抽） |
| POST | `/events/song/admin/queue/{item_id}/undo-redraw/` | `manage_songrequest` | 撤销原位重抽（`item_id` 为补位条目） |
| POST | `/events/song/admin/queue/{item_id}/reject/` | `manage_songrequest` | 待播条目兜底驳回（`note` 必填）：条目与投稿 → `rejected`，原位补位（无候选则队尾补水） |
| GET | `/events/song/admin/queue/export.xlsx` | `manage_songrequest` | 导出待播歌单（xlsx）并记录导出快照 |
| GET | `/events/song/admin/queue/report/` | `manage_songrequest` | 周报（队列模型）：最近或指定 ISO 周的已播放名单 |
| GET | `/events/song/broadcast/queue/` | `broadcast_songrequest` 或 `manage_songrequest` | 广播台队列：队首 / 接下来 / 今日已播 / 最近失效 |
| POST | `/events/song/broadcast/queue/{item_id}/{action}/` | 同上 | 队首确认：`action` = `played`（只认队首）/ `invalid`（原位补位） |
| POST | `/events/song/broadcast/queue/{item_id}/undo/{action}/` | 同上 | 撤销误操作：`played`（只认最近一次）/ `invalid`（补位歌已播则拒绝） |

> **2026-12 起排期改为待播队列**（水位 K + 年级轮转 + 原位补位）。旧「按周切名额」接口中，**写入口已停用**（`admin/next-week/generate/`、`admin/week/<id>/redraw/`、`broadcast/draws/*`、`broadcast/stop` / `broadcast/resume` 等 POST 一律 `410`「旧周排期已停用，请使用待播队列」）；`admin/week/`、`admin/report/`、`broadcast/today/` 等旧查询只读历史数据。**前端已不再调用**。

## 待播队列（新模型）

- 队列条目字段：`id` / `position`（队列位置）/ `grade` / `class_name` / `status`（`queued` 待播 · `played` 已播放 · `invalid` 链接失效 · `withdrawn` 学生撤回 · `replaced` 已替换 · `rejected` 审核不通过）/ `status_label` / `replaces`（原位补位指向被替换条目）/ `played_at` / `decided_at` / `note` / `song`（`title` / `artist` / `platform` / `platform_label` / `url`；管理端与广播台带 `student_name`）/ `can_undo_redraw` / `can_undo_invalid`。
- `GET /events/song/admin/queue/` 返回 `{season, target_size, queued_count, queue[], recent[], export_changed, last_export_at, last_queued_grade, pool_count}`；`recent` 为已决定条目（按决定时间倒序，最近 30 条）。
- `GET /events/song/broadcast/queue/` 返回 `{season, date, running, queue[], played_today[], recent_invalid[], export_changed}`；`played_today[].can_undo_played` 只对最近一次播放为真。
- 周报（`admin/queue/report/`）返回 `{season, report: {week, rows[], counts{played, invalid, withdrawn, replaced, rejected}, reported_at, corrections[]}, weeks[]}`；`rows` 为该 ISO 周已播放条目，`corrections` 是周报发送后记录的撤销播放更正（`{item_id, title, at}`）。**名单在发送时冻结**（`SongWeekReport.snapshot`）：之后队列的变化不改写已发周报。
- 兜底驳回（v1.11.1）：`POST /events/song/admin/queue/{item_id}/reject/`（`manage_songrequest`，body `{"note": "…"}` **必填**，空 / 纯空白 400「审核不通过必须填写理由」，≤500 字；只接受 `queued` 条目，否则 400）：条目与投稿一起置 `rejected`（审核不通过）、写审计 `reject`、发 `rejected` 通知（带理由）；随后按同年级原位补位（补位条目 `replacement_reason=rejected`），该年级无候选则退回队尾补水。返回队列状态（同 `GET /admin/queue/` 的形状）。这类驳回记 `undo_state.action=late_reject`：**不能用 `review/{pk}/undo/` 撤销**（`can_undo_review` 为 false），`GET admin/review/` 也不会再把它收进待审队列。
- 管理命令 `songrequest_weekly`：补水 → 生成当周自动导出快照（`SongQueueExport.Kind.AUTOMATIC`，与人工导出快照分开——「待播歌单已变化」的提醒只看人工快照）→ 补发已结束周周报（幂等；`--dry-run` / `--skip-snapshot` / `--season-id`）。生产由宿主机 `club-songrequest-weekly.timer` 每 15 分钟调用（见[部署指南](../operations/deployment.md)）。

## 点歌端（学生 / 教师）

### `GET /events/song/portal/`

**认证**：公开。匿名也能看学期、公告、规则、歌单；登录时 `me` 为本人剩余配额，`profile` 为昵称 / 身份 / 部门 / 账户实名 / 是否已认证，`can_participate` 表示当前账号是否满足投稿资格（已认证 + 在校生 / 教师），`announcement.acknowledged` 表示本人是否已确认公告。

```json
{
  "authenticated": true,
  "is_admin": false,
  "can_broadcast": false,
  "can_participate": true,
  "ai_ready": true,
  "user_id": 42,
  "season": {"id": 2, "name": "2026 秋季", "start_date": "2026-09-01", "end_date": "2027-01-20",
             "run_weekdays": [1, 3, 5], "status": "active", "status_label": "进行中",
             "suspended": false, "suspend_reason": ""},
  "suspended": false,
  "suspend_reason": "",
  "announcement": {"id": 5, "file_name": "跑操点歌公告.pdf", "text": "……提取出的正文（前 1000 字预览）……",
                   "has_more_text": true, "extract_note": "", "uploaded_at": "2026-12-13T10:00:00+08:00",
                   "file_url": "/events/song/announcement/file/?season=2", "acknowledged": false},
  "grades": [{"id": 3, "key": "g1", "label": "高一", "sort": 2, "round_no": 1, "active": true,
              "classes": [{"id": 7, "name": "1班", "sort": 0, "active": true}]}],
  "rule": {"blocked_languages": ["ja", "ko"], "blocked_language_labels": ["日语", "韩语"],
           "blocked_language_other": "", "allow_instrumental": true,
           "banned_song_count": 120, "banned_ip_count": 38, "custom_prompt": ""},
  "me": {"registered": true, "submit_limit": 3, "submit_used": 1, "submit_remaining": 2,
         "daily_limit": 2, "daily_used": 0, "success_limit": 1, "success_used": 0,
         "active": false, "can_submit": true, "reason": ""},
  "profile": {"nickname": "张三", "identity": "student", "department": "", "real_name": "张三", "is_verified": true},
  "week": [{"id": 12, "week": {"iso_year": 2026, "iso_week": 49}, "slot_index": 1,
            "grade": "高一", "class_name": "1班", "scheduled_date": "2026-12-07",
            "status": "scheduled", "status_label": "已排期", "song": {"id": 9, "title": "…"}}],
  "today": []
}
```

首屏只读：会在学期日期范围内惰性补建周 / 日抽取（`ensure_week` / `ensure_day`），首屏异常不会白屏（`week` / `today` 退回空数组）。`rule` 是展示摘要，**不含内部 prompt**，也不回显完整黑名单；`banned_song_count` / `banned_ip_count` 只给数量。**学期中止期间** `suspended=true`、`suspend_reason` 为原因，`grades` 返回 `[]`、`rule` 返回 `null`，页面只显示中止提示（写入口一律 400）。`me.can_submit` 是能否提交的判据；`me.active` 只表示存在未结束投稿（待审可同时多首，不再阻断提交）。

### 学期公告

- `GET /events/song/announcement/file/?season=<id>`：返回原文件（`Content-Disposition: inline`）。缺省 = 进行中学期；**非进行中学期需要 `manage_songrequest`**。
- `GET /events/song/announcement/<pk>/text/`：公告全文（`{"text": "…"}`）。`portal` 首屏只回前 1000 字预览（`has_more_text` 表示还有更多），阅读页按需再请求本端点；非进行中学期需要 `manage_songrequest`，否则 403。
- `POST /events/song/announcement/ack/`：登录 + 点歌资格（在校生 / 教师）；幂等，返回 `{"acknowledged": true}`。确认只做留痕，**不拦截投稿**。
- 公告正文由**后台维护任务**提取（`maintain_domain_state`，每分钟；PDF 用 pypdf、`.docx` 用内置 XML 解析）；提取期间 `extract_note` 为「公告正文正在后台提取，可以先阅读原文件。」。旧版 `.doc` 与提取失败不拒绝上传，`extract_note` 写明原因，学生仍可下载原文件。

### `POST /events/song/profile/`

**认证**：登录 + 点歌资格（在校生 / 教师）。JSON：

```json
{"grade_key": "g1", "class_name": "1班"}
```

**姓名不在请求里**：`real_name` 一律取账户实名（`AccountIdentity.real_name`），服务端不接受客户端传入；账户没有真实姓名时返回 400「账户无对应真实姓名，请先在个人资料中补填」，不会回退成登录名。登记成功后该学期**班级锁定**（下学期自动解锁）；重复提交会返回 400「班级已在首次登记时锁定，下学期才会自动解锁」。响应含 `student`（含 `class_locked`）与最新 `me` 配额。

### `POST /events/song/submissions/`

**认证**：登录 + 点歌资格（在校生 / 教师）。JSON：

```json
{"title": "歌名", "artist": "演唱者", "url": "https://music.163.com/song?id=…"}
```

- `url` **必填**，只认主流平台的**单曲页**：歌单、排行榜、电台、MV / 短视频与 QQ 音乐短链会被拒绝；平台从链接自动识别，`platform` 字段仅为兼容旧客户端保留（传了也不作为判据）。
- 落库前先按链接抓平台元数据，把歌名 / 演唱者归一化后与 `title` / `artist` 比对：不一致返回 **400**，`{"detail": "链接里的歌曲是《…》— …，与填写的不一致；…", "code": "metadata_mismatch", "fetched": {"title": "…", "artist": "…"}}`。抓不到（酷狗 / 超时 / 接口变化）不拦投稿，按学生填写继续，并在 `metadata` 快照记 `unavailable` 与原因。
- VIP 专享 / 版权下架无法在提交时判断，播放当日确认（失效可换同班下一首）。服务端按「归一化歌名 + 演唱者」与平台单曲 ID（`url_key`）去重：已在待播池 / 审核队列，或近 30 天已播过，均返回 400。**去重只在同一学期内生效**（新学期可以重新点上学期播过的歌）。
- 准入规则命中（黑名单歌曲 / 歌手 / 歌名词 / 作品 IP / 禁用歌词语言）由硬规则直接打回；其余交给 AI 与人工。

**响应 `201 Created`**：`{"submission": {…}, "me": {…}}`。投稿对象含 `metadata_verified`（是否已与平台元数据核对一致）；教师端另含 `metadata` 快照（`status` = `matched` / `mismatch` / `unavailable`，以及平台返回的歌名 / 演唱者 / 专辑 / 时长 / 检查时间）。

**配额（同时生效，全部 400 拒绝）**：

- 待审阶段（`ai_pending` / `manual_pending`）可同时多首；**待播池 / 已排期**每人同时最多 1 首（`approved / scheduled`，DB 部分唯一索引兜底）；每学期成功播放 1 首后不能再通过新投稿；
- 每学期成功播放最多 1 首；
- 每学期提交 ≤ 3 次（含打回重投）；
- 单日 ≤ 2 次。

### 链接预览 `POST /events/song/metadata/`

**认证**：登录 + 点歌资格（在校生 / 教师）；60 次/时。请求 `{"url": "…"}`，返回：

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

**认证**：登录。返回 `{results: [{id, title, artist, platform, url_key, status, played_at}]}`，口径与后端去重一致：本学期待播 / 审核中的活跃投稿 + 近 30 天已播放。只有曲目元数据，不含学生信息；前端在提交前做归一化查重，后端仍会兜底复核。

### 撤回 / 申请复核

`POST /events/song/submissions/{id}/withdraw/`：只允许未播放的投稿；待审投稿可同时存在多首，撤回只撤当前这首。撤回进入待播池 / 已排期的投稿释放「每人 1 首」名额（管理端可恢复，见「管理端兜底」；恢复进待播池 / 已排期仍受待播池 1 首与已播放 1 首上限约束）。`POST /events/song/submissions/{id}/appeal/`：仅 `ai_rejected` 且尚未申请过；转人工后不占播放名额。

### `GET /events/song/playlist/`

**认证**：公开。返回本周与今日的抽取记录（`week` / `today`），只含年级 / 班级 / 歌名 / 平台 / 链接，**不含学生姓名**。

## 教师端

2026-12 起管理能力全部在网站前端 `/#/song/manage`：配置、公告、AI、审核、排期、周报、投稿检索、审计与导出。Django 后台只保留只读一览 + 超级管理员删除整学期（避免两处都能写、以哪边为准说不清）。

### 配置 `GET / PUT /events/song/admin/config/`

`GET` 可带 `?season=<id>` 切换历史学期（缺省 = 进行中 / 最近一个学期），响应含 `season` / `announcement` / `writable` / `grades`（**含已停用**，供恢复）/ `rule` / `can_undo` / `ai`（`configured` / `enabled` / `model`）。`GET ?template=1` 返回**新建学期模板**：`rule` 为最近一个学期已保存的准入规则、`inherited_from` 指明来源学期，`previous_structure` 给出上一个学期的年级班级结构，供「复制上学期年级班级」按钮使用（**只复制勾选范围**——名称与顺序来自该结构，不带投稿 / 播放记录 / 停用状态；纯前端填充表单，不另设接口）。

- 新建学期（`PUT` 创建）**自动继承上一学期的准入规则**，年级 / 班级不继承——需要沿用结构时用上面的复制按钮。

`PUT` 请求体（顶层三块）：

```json
{
  "season": {"id": 2, "name": "2026 秋季", "start_date": "2026-09-01",
             "end_date": "2027-01-20", "run_weekdays": [1, 3, 5], "status": "active"},
  "grades": [{"key": "g1", "label": "高一", "sort": 2, "classes": ["1班", "2班"]}],
  "rule": {"banned_ip_keywords": [], "banned_song_keys": [], "banned_artists": [],
           "banned_title_keywords": [], "blocked_languages": ["ja", "ko"],
           "blocked_language_other": "", "allow_instrumental": true, "custom_prompt": ""}
}
```

- `run_weekdays`：跑操日，ISO 1–7，不能重复；`status` 为 `active` 时会把其他 active 学期归档（唯一约束）。
- `grades` 至少一个；`key` 唯一；同年级班级名不能重复。`classes` 是字符串数组。年级 / 班级带 `active` 标记：停用的不再出现在点歌端，历史记录保留（可在管理端恢复）。管理页 2026-12 起用勾选矩阵（高中各 1～8 班、初中六～九年级各 1～9 班）生成这份配置，手工构造请求仍按本接口的旧形状提交。
- `blocked_languages`：禁用**歌词语言**（`ja` / `ko` / `en` / `other`）；选 `other` 时把具体语种写在 `blocked_language_other`（空格分隔，如「法语 德语」）。2026-12 起取代旧的「禁播地区」——限制的是歌词语言，不看歌手国籍。
- 保存前自动写快照；`POST /events/song/admin/config/undo/` 撤销**上一次**保存（学期信息、年级班级的启用状态、准入规则一起回滚；不删除现有年级 / 班级）。

### 学期公告 `POST /events/song/admin/announcement/`

`manage_songrequest`；multipart 表单：`season`（学期 ID）+ `file`（`.pdf` / `.docx` / `.doc`，≤20 MB）。每个学期只保留一份，**上传即替换**旧公告（旧文件删除，**已读确认记录一并清空**，学生需重新确认）。归档学期不可上传。启用学期（`activate`）前必须已有公告，否则 400「请先上传点歌公告，再启用学期」。

### 学期一览 / 切换 `GET /events/song/admin/seasons/`

返回 `{active_id, seasons: [...]}`；每个学期含 `id / name / start_date / end_date / run_weekdays / status / status_label / suspended / suspend_reason / is_active / writable / counts`（`students` / `submissions` / `played` / `classes` / `covered_classes`）。归档学期只读；`POST /events/song/admin/season/` 用 `{"action": "activate" | "archive" | "unarchive" | "suspend" | "resume", "season_id": 可选, "reason": 中止原因}` 切换。

- `activate`：要求该学期已有公告；会归档其他进行中学期（并清除它们的中止状态）。已归档学期激活前先 `unarchive`。
- `archive`：幂等（已归档直接返回现状）；归档时清空中止状态。
- `unarchive`：仅 `events.unarchive_songrequest`（默认超管）；把学期状态改回 `draft`，不自动激活。
- `suspend`（v1.8.0）：仅进行中学期可中止（否则 400「只有进行中的学期可以中止服务」）；`reason` **必填**（去空白后非空、≤200 字，缺则 400 `{"reason": ["请填写中止原因"]}`）。写入 `suspended / suspend_reason / suspended_at / suspended_by` 并记审计 `season_suspend`；学生写端点从此返回 400（见「活动级中止」）。
- `resume`（v1.8.0）：幂等恢复（未中止直接返回现状）；清空四个中止字段并记审计 `season_resume`。
- `activate` 继承参数（v1.9.1）：可带 `inherit_unplayed`（默认 `false`）与 `use_previous_grade_class`（默认 `true`）。仅当该学期原本不是 active、`inherit_unplayed=true` 且 `use_previous_grade_class=true` 时执行继承：把「上学期」（更早开始的最近学期）状态为 `approved / scheduled` 的投稿复制到新学期（`scheduled` 重置为 `approved`，旧学期记录与排期不变；按年级键 / 班级名匹配新学期启用的年级 / 班级，未启用、学生缺档案、该学生已有未播放投稿、同曲重复的跳过并回报原因）；为继承学生补建 / 补齐新学期档案（班级锁定，计入提交次数）；写审计 `season_activate` 的 `inheritance` 摘要。响应在 `{season}` 外可带 `inheritance`：`{previous_season, eligible_count, skipped_count, total_count, skipped_groups, inherited_count, student_profiles_created}`。
- `GET /events/song/admin/season/inheritance/?season=<id>`：只读预览 `{previous_season: {id, name} | null, eligible_count, skipped_count, total_count, skipped_groups: [{reason, count, titles}]}`；跳过原因如「学生档案缺年级或班级」「年级未在新学期启用」「班级未在新学期启用」「新学期该学生已有未播放投稿」「新学期已有同曲投稿」。
- 配置保存（`PUT /events/song/admin/config/`）把学期状态改为非 `active` 时同样清空中止状态。

### AI 配置 `GET / PUT /events/song/admin/ai/`

全局单例；`GET` 只回配置与 `api_key_set`，**`api_key` 永不回显**。`GET` 另含联网搜索与 Agent 字段：`search_provider` / `search_provider_label` / `search_api_key_set` / `search_base_url` / `search_max_results` / `agent_max_steps` / `search_ready`。`PUT` 字段：`enabled` / `base_url` / `api_key`（留空 = 保持原值）/ `model` / `extra_headers`（字符串键值对）/ `timeout_seconds`（5–120）/ `temperature`（0–2，步进 0.1）/ `prompt_prefix`（≤4000 字）/ `search_provider`（`bocha` 博查 / `deepseek` DeepSeek（联网搜索）/ `tavily` / `serper` / `searxng`，空 = 不挂载联网搜索）/ `search_api_key`（留空 = 保持原值，写后不可读）/ `search_base_url`（仅 SearXNG 必填）/ `search_max_results`（1–10，默认 5）/ `agent_max_steps`（2–12，默认 6）。管理页的模型 ID **从服务商 `/models` 列表下拉选择**（打开页面用已保存的连接参数自动拉一次；列表拉取失败才显示手填入口，保存时不允许空模型）；`enabled` 关闭或缺少 Base URL / 模型时，投稿直接转人工。AI 审核为 LangGraph agent：可调用 `web_search` / `fetch_page` 查证公开网页（受控抓取 + SSRF 防护），最终必须调用结构化工具 `SongVerdict` 提交判定；每次运行的模型轮数与工具调用轨迹落 `common.AIReviewTrace`（Django 后台「通用 → AI 审核轨迹」只读可查）；后台调度为固定 2 worker + 进程内有界队列（队列满立即转人工）。保存前自动写快照，`POST /events/song/admin/ai/undo/` 撤销上一次保存（快照不保存明文 Key，撤销不会还原 `api_key`）。`base_url` 必须解析到公网地址（拒绝本机 / 内网 / 保留地址），出站请求不跟随跳转（3xx 报「AI 服务返回跳转，请填写最终服务地址」）。

### AI 测试 `POST /events/song/admin/ai/test/` / 搜索测试 `…/search-test/` / 模型清单 `…/models/`

都接受与 `PUT` 同名的**草稿参数**（含联网搜索与 Agent 轮数；不落库），用于管理员填完还没保存时先验证：

- `test` 返回 `{ok, latency_ms, model, reply}` 或 `{ok: false, error}`（HTTP 200，按 `ok` 展示；不回显 API Key）。限 20 次/时。
- `search-test`：用当前草稿的搜索参数（`search_provider` / `search_api_key` / `search_base_url` / `search_max_results` / `timeout_seconds` 等）走真实搜索发一次固定词「上海天气」，返回 `{ok, latency_ms, count, sample_title}` 或 `{ok: false, error}`（未启用 / 缺 Key / 缺 Base URL 也以 `{ok: false, error}` 返回，不回显 Key）。限 30 次/时。
- `models` 代理服务商 `POST {base_url}/models`，只回 `{ok: true, models: ["…"]}` 或 `{ok: false, error}`；不内置写死清单，前端用它填下拉框（拉取失败才允许手填）。限 30 次/时。

### AI 重审所有歌曲 `GET / POST /events/song/admin/ai/rereview/`、`POST …/rereview/stop/`

- `GET`：返回 `{season_id, eligible_count, excluded_statuses, task, busy_other_season}`。`eligible_count` = 本学期可重审数（排除 `ai_rejected` 与 `rejected`）；`task` 仅当当前学期有任务记录时给出，含 `job_id / season_id / season_name / status（running / done / stopped / failed）/ total / done / succeeded / failed / skipped / rejected / started_at / updated_at / finished_at / actor_id / actor_name / last_error / stopping`；另一学期有运行中任务时 `busy_other_season=true`。
- `POST`：按**当前已保存的 AI 配置**发起异步逐首重审；`400` = AI 未启用 / 配置不完整，或没有可重审歌曲；`409` = 已有重审任务在运行（或未过期锁）。返回同 GET 状态。重审只覆盖投稿的 `ai_verdict / ai_comment / ai_confidence / ai_checked_at`，**不改状态 / 审核 / 排期**；逐首写审计 `ai_rereview`，起止写 `ai_rereview_start` / `ai_rereview_stop` / `ai_rereview_finish`。
- `stop`：请求停止当前重审（幂等；**当前歌曲跑完后停**），返回状态；`400` = 当前没有进行中的重审任务。
- 任务状态存缓存（24 小时 TTL）；同一时间只允许全局一个任务，约 30 分钟无进展视为已中断（`status=failed`，可重新发起）。

### 审核

- `GET /events/song/admin/review/`：待人工队列。超过 10 分钟仍停在 `ai_pending` 的投稿会在读取时自动转人工（防线程被杀后卡死）。
- `POST /events/song/admin/review/{pk}/`：`{"action": "approve" | "reject", "note": "…"}`；`note` 可选、≤500 字。通过进入待抽取池；不通过不占播放名额，学生可在限额内修改重投。
- `POST /events/song/admin/review/{pk}/change/`（v1.12.0，审计页改判）：`{"action": "approve" | "reject", "note": "…", "version": "<submission.updated_at ISO>"}`。`version` 取自审计行的 `review_change.version`，与当前投稿 `updated_at` 不一致时 400「投稿状态已变化，请刷新后再试」。只允许当前状态对应的改判（`lifecycle.review_change_action`）：待播池 / 队列中的已过审投稿 → `reject`（走原队列驳回流程、同年级原位补位），人工审核未通过（非待播阶段兜底驳回）的投稿 → `approve`；其余 400「该投稿当前不能改判」。写审计 `review_changed`（`before` / `after` / `source`）。
- `POST /events/song/admin/review/{pk}/undo/`：撤销人工审核，回到 `manual_pending`（已排期 / 已播放的不能撤销，先处理播放记录）。
- `POST /events/song/admin/submissions/{pk}/ai-retry/`：重跑 AI 初审（用于 AI 配置修好后补判）；AI 仍不可用则保持转人工。
- `GET /events/song/admin/pool/`：状态为 `approved` 的待抽取池。
- `POST /events/song/admin/pool/{submission_id}/reject/`（`review_songrequest` 或 `manage_songrequest`）：待播池兜底驳回，body `{"note": "…"}` **必填**（去空白后非空，否则 400「审核不通过必须填写理由」，≤500 字）。只接受 `approved`（否则 400「歌曲已不在待播池中，请刷新后再试」）→ 投稿置 `rejected`、`review_note` 记理由、写审计 `reject`、发 `rejected` 通知；返回 `{"submission": {...}}`。记 `undo_state.action=late_reject`，不能经 `review/{pk}/undo/` 撤销。

> **待播阶段兜底驳回（v1.11.1）**：审核通过后被排进待播池 / 待播队列的歌曲，管理员可填写理由驳回（`admin/pool/{id}/reject/` 或 `admin/queue/{id}/reject/`）。驳回后投稿与队列条目都记「审核不通过」，**不自动回到人工审核队列、也不可撤销审核**；队列侧会按同年级原位补位（无候选则队尾补水），学生收到带理由的 `rejected` 通知。

### 周计划与重抽

- `GET /events/song/admin/week/`：`{season, week: {iso_year, iso_week, grade_order}, draws, carry}`。`draws` 是本周抽取，`carry` 是顺延到本周的补抽。
- `POST /events/song/admin/week/{draw_id}/redraw/`：教师重抽（例如链接失效或人为调整）。重抽补位会排除原曲，不会抽回同一首歌。
- `POST /events/song/admin/week/{draw_id}/undo-redraw/`：撤销重抽——新曲回待播池、原班 / 原曲恢复；新曲已播放或原曲状态已变化时 400。
- `POST /events/song/admin/next-week/generate/`：提前生成下一周排期。仅允许在**本周全部跑操日结束后**调用，否则 400「本周还有跑操日没结束：结束后再提前生成下周排期」；下周无跑操日 400。返回 `{iso_year, iso_week, days, count}`；先把本周未处理的已排期结算为顺延，再按轮转规则排满下周每个跑操日；生成后下周的 `ensure_day` 沿用既有结果（不重抽）。写审计 `generate_next_week`。
- `GET /events/song/admin/export/next-week.xlsx`：导出次周准备歌单（尚未生成下周排期时 400）。列：日期 / 顺序 / 年级 / 班级 / 歌曲 / 演唱者 / 平台 / 链接 / 学生 / 原周次 / 顺延来源 / 当前状态，另附「说明」页（周次 / 导出时间 / 清单版本 / 行数）；记录导出版本（`SongNextWeekExport`），之后清单变化时 `next_week_changed=true` 提示重新导出。写审计 `export_next_week`。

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

- `GET /events/song/admin/submissions/`：查询参数 `status` / `grade`（年级键）/ `klass`（班级名）/ `q`（歌名 / 歌手 / 投稿人姓名 / 用户名）/ `page` / `page_size`（10–100，默认 30）。返回 `{season, total, page, page_size, results}`，每条含学生信息与 `metadata` 快照。`status` 另接受 **`manual_approved`**（人工通过：`reviewed_at` 非空且状态在待播池 / 已排期 / 已播放），投稿检索与 Excel 导出共用这一条件。
- `GET /events/song/admin/audit/`：查询参数 `action` / `page` / `page_size`（默认 50）。返回 `{season, total, page, page_size, results}`（`season=null` 时也带 `page` / `page_size`）；动作标签覆盖 AI 初审 / 转人工 / 人工通过 / 驳回 / 更改人工审核结果（`review_changed`）/ 复核 / 撤销审核 / 撤回 / 恢复撤回 / 播放 / 撤销播放 / 失效 / 撤销失效 / 额度失效退还 / 撤销失效恢复 / 停跑 / 恢复播放 / 重抽 / 撤销重抽 / 改班后补位 / 年级或班级调整后补位 / 提前生成下周排期 / 学期启停、中止 / 恢复服务与取消归档 / 公告上传 / 配置保存与撤销 / AI 测试 / 联网搜索测试 / AI 重审（含开始 / 停止 / 完成）/ 资料更正 / 退还次数 / 各导出（投稿 / 排期 / 次周）。每行含 `song`（歌曲 / 投稿人快照：`id / song_name / student_name / grade / class_name`；审计写入时随事件落 `song_snapshot`，旧记录读当前投稿补齐）、`decision`（如 `通过` / `不通过` / `通过 → 不通过`）、`summary`（来源 / 日期 / 条数 / 补位投稿）与 `review_change`（当前是否可改判：`{id, status_label, version, action}`，`action` 为 `approve` / `reject` 或 `null`）——旧版的 `submission` 字段已移除。

### 学生名单 `GET /events/song/admin/students/`

管理端学生名单：本学期全部已登记学生（**含未投稿**）。查询参数：`season`（缺省当前学期）/ `grade`（年级键）/ `klass`（班级名）/ `q`（姓名 / 用户名）/ `page` / `page_size`（10–100，默认 30）。返回 `{season, total, page, page_size, results}`；行含 `{id, real_name, grade, grade_key, class_name, class_locked, submit_count, success_count, submission_count}`。更正姓名 / 年级 / 班级与解锁仍走 `students/{pk}/profile/`。

### 管理端兜底（误操作补偿）

学生 / 老师的误操作不能只靠「重新来一次」，管理端为以下情形提供补偿入口（都写审计）：

| 接口 | 权限 | 行为 |
|---|---|---|
| `POST /events/song/admin/students/{pk}/profile/` | `manage_songrequest` | 更正点歌档案姓名 / 年级 / 班级（年级与班级须一起提交；**姓名同步写穿 `AccountIdentity.real_name`**，年级 / 班级只改点歌档案）；`{"unlock": true}` 解锁让本人重新登记 |
| `POST /events/song/admin/students/{pk}/refund/` | `manage_songrequest` | 退还 1 次提交次数：学期累计次数 -1；若最近一次提交就在今天，当日次数也 -1（均不低于 0）。学生收到站内通知 |
| `POST /events/song/admin/submissions/{pk}/restore/` | `manage_songrequest` | 恢复学生已撤回的投稿：回待播池 / 待人工审核，**不恢复原排期**；恢复进待播池 / 已排期时若该同学已有 1 首或本学期已播放 1 首则 400（待审可多首） |

### Excel 导出

- `GET /events/song/admin/export/submissions.xlsx`：沿用 `submissions` 的筛选条件；列含提交时间 / 年级 / 班级 / 学生 / 歌名 / 演唱者 / 平台 / 链接 / 状态 / AI 理由 / 审核理由 / 审核人 / 审核时间 / 播放时间 / 元数据核验。
- `GET /events/song/admin/export/schedule.xlsx`：可带 `?iso_year=&iso_week=`；缺省最近一周。列含周次 / 排期日期 / 年级 / 班级 / 歌曲 / 演唱者 / 平台 / 链接 / 学生 / 状态 / 顺延自 / 备注。
- `GET /events/song/admin/export/next-week.xlsx`：次周准备歌单（见「周计划与重抽」）。
- 导出都做公式注入防护（危险前缀前置单引号），并写审计（`export_submissions` / `export_schedule` / `export_next_week`）。导出里的时间（含文件名时间戳）统一用 Asia/Shanghai 本地时区。

## 广播室

- `GET /events/song/broadcast/today/`：`{season, date, running, stopped, draws, no_candidate, next_week_changed, next_day}`；`running=false` 表示今天不是跑操日；`no_candidate=true` = 今天已尝试抽取但确实没有可播歌曲（非跑操日 / 停跑 / 未尝试都不置位）；`next_week_changed=true` = 次周准备歌单导出过、且之后清单有变化；`next_day`（v1.9.0）= `{date, draws}` 或 `null`——today 之后的下一个跑操日（跳过非跑操日与 `SongDayStop` 停跑日），`draws` 只回**已落库**的该日排期（当天首次打开才惰性 `ensure_day`，所以通常为空），不触发抽取。
- `POST /events/song/broadcast/draws/{draw_id}/`：`{"action": "played"}` 标记已播放；`{"action": "invalid", "note": "链接失效"}` 作废本次并换同班下一首，同事务自动退还 1 次提交次数（累计 + 当日；次日才点只返累计），按 `SongQuotaAdjustment` 流水幂等。
- `POST /events/song/broadcast/draws/{draw_id}/undo/played/`：撤销「已播放」——歌曲回待播、学生成功次数 -1，并发更正通知。
- `POST /events/song/broadcast/draws/{draw_id}/undo/invalid/`：撤销「链接失效」——补位曲回待播池、原曲恢复已排期，并把失效时退还的提交次数反向补回（连续多次失效可逐次撤销）。
- `POST /events/song/broadcast/stop/`：今日停跑，**只顺延真有歌且未处理的 `scheduled` 排期**（空缺不再跟着顺延），仍记原周；响应 `{"count": N}`。
- `POST /events/song/broadcast/resume/`：误点停跑后恢复本日播放（删除停跑记录并重新排期）；响应 `{"count": N, "stopped": false}`。

## 状态机与通知

投稿状态：`ai_pending → ai_rejected / manual_pending → approved / rejected → scheduled → played / invalid / withdrawn`。待播阶段兜底驳回会把 `approved` / `scheduled` 直接置 `rejected`（`undo_state.action=late_reject`，不走撤销审核）。

- **跨日顺延与无候选**：`ensure_day` 先把更早日期仍为 `scheduled` 的排期改回 `deferred`（`deferred_from` 记原日期），次日优先接上；空班 / 空年级自动让位不占当天；所有可排名额都无候选时记 `SongDayAttempt`（当天不重抽，不再落占当天的 vacant 行）。点歌台各展示位实时读账户实名（仅账户实名为空时回退点歌档案快照）；审计日志与投稿导出的操作人姓名读账户实名、空时回退登录名。

- **AI 技术失败 / 未配置 / 超时一律转人工**，绝不自动打回；AI 打回保留一次人工复核入口。
- `note` / `review_note` 返回前会过滤失效的瞬时动作备注（撤销类备注、状态已恢复的「今日停跑顺延」、状态不是失效时的「播放当日链接失效」）；`can_undo_review` 按真实前置条件（学期未归档；已通过的不能已有排期 / 顺延 / 已播放记录）计算；待审可多首后不再因「同学已有其他待审投稿」阻止撤销。
- 站内通知源 `songrequest`，事件串 `submitted / ai_rejected / approved / rejected / played / invalid / correction / week_report`；撤销「已播放」、退还次数等误操作补偿会发 `correction`（状态更正）通知。
- 所有教师 / 广播写操作写 `SongAuditLog`（操作者 / 动作 / 目标 / 详情）；整学期删除只保留在 Django 后台（超级管理员，删除前有二次确认页），审计行在学期删除后保留（`season` 置空）。

## 错误

| 状态码 | 场景 |
|---|---|
| 400 | 业务拒绝（未开放 / 班级已锁定 / 配额用尽 / 重复歌曲 / 链接不合法 / 元数据与填写不一致 / 状态不允许 / 没有可撤销的操作 / 学期未上传公告 / 学期已中止服务） |
| 401 | 未登录 |
| 403 | 未完成认证 / 非在校生 / 无对应权限（含无 `unarchive_songrequest`） |
| 404 | 投稿 / 抽取记录 / 公告不存在（或不属于本人） |
| 429 | 投稿尝试超过 30 次/时（元数据预览 / AI 测试 / 模型清单另有各自额度） |
