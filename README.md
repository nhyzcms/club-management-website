# 南汇一中传媒社 · 社团管理系统

校内社团的**自托管运营平台**：入社与身份、活动与内容发布、审核、通知与私信、考试看板，一套 Django 单体 + React SPA 全包。

- 线上：<https://8.153.145.175/>
- 形态：Django 6（DRF + Channels）后端 + React 19 SPA 前端，前端产物由 Django 直接托管
- 客户端：桌面网页 · 独立手机版 `/#/m` · Android 系统 WebView 壳
- 许可：BSD 3-Clause

## 亮点

- **社员身份有「证」**：名册导入 → 自助认领 → 唯一识别码 → 工牌二维码 / 条形码，扫码即可校验；公开查询按查询者身份分档限次。
- **扫码不是「碰运气」**：摄像头取景按视频真实宽高比完整显示（不裁切、不一进来就放大），拿到设备能力就开连续对焦与连续曝光，支持轻点画面手动对焦；全画面解不出时只对解码器做中心放大重试——明信片登记/签收与工牌校验共用同一套实现。
- **活动是星形收集，重大活动单开入口**：活动（`activities`）含众议投选票 / 征集收作品 / 展示布展点赞 / 调研收问卷；**重大活动**放独立入口，首个形态是**明信片互寄**（Code128 条码登记 + AI 审图 + 签收 + 全量审计；寄达校清单可上传活动海报由 AI 识别导入，登记时按区内编号排序与检索）。
- **账号安全按「丢了手机」的真实场景设计**：3 设备并发登录、陌生设备二次验证（TOTP / 邮箱码 / 安全问题 / 恢复码）、账号与安全中心、有效期与软删除注销；管理员可**强制彻底删除**账号（内容保留并匿名化 / 连内容一起删，两种模式都留最小审计）。
- **审核是一条流水线，不是一个弹窗**：身份、密码重置、内容、意见反馈、举报、明信片复核统一进「审核台」，桌面与手机版各有工作台。
- **改完先在 test 环境点一遍**：整套栈（应用 + PostgreSQL + Redis）独立容器运行，数据与生产隔离，`develop` 合并后自动跟版；页面常驻 TEST 横幅，页脚一键在生产与 test 之间切换，不用拿正式数据冒险。
- **三端一套代码、一套数据**：UA 自动改道到对应版式，深色模式覆盖（OLED 纯黑），App 壳有最低版本闸门。
- **2 核 2 GB 的小机器就能跑**：单 ASGI worker、PG / Redis 全部可选，一键安装脚本 + GitHub Release 自动更新与回滚。

## 功能一览

| 业务域 | 主要能力 |
|---|---|
| 账号与安全 | 多渠道认证、注册查重、多端登录、陌生设备验证、安全中心、记住登录、有效期、注销、管理员强制彻底删除（内容保留匿名化 / 全删 + 审计）；注册成功后引导直达「账号认证」，手机版「我的」为未认证用户提供认证入口（复用个人中心认证面板并适配窄屏与深色）；资料页可补录真实姓名 / 校牌号（姓名每自然年自助改一次，管理员可后台更正）；登录后若真实姓名 / 校牌号还缺，弹窗提醒补齐（「下次一定」只跳过本次，下次登录仍提醒）；管理员可更正用户身份（在校生 / 外校生 / 毕业生 / 家长 / 教师）：需持命名权限 `accounts.manage_identity` 且目标账号层级更低（超管豁免，可改自己），必填变更原因（记入后台历史），离开「教师」自动清空所属部门，站内信 + 邮件通知本人 |
| 社员身份 | 名册导入、自助认领、识别码、工牌导出、扫码校验、社员查询、我的设备（活动器材登记，管理员后台查看） |
| 活动 | 众议 / 征集 / 展示 / 调研、排期与期限、三档受众（公开 / 仅成员 / 仅社员）、秘密投票、展品与点赞、征集复审；管理员看作答时可见作答者的社员身份（姓名 / 班级 / 识别码 / 状态）；手机版 `/#/m/activity` 顶栏可直接发起 |
| 重大活动 | 明信片互寄（条码增量/覆盖生成、AI 审图与样例解读、**DeepSeek / OpenCode-GO 预设 + 从服务商 /models 实时取模型清单**、**高级选项（Base URL / 模型 ID / 超时 / 温度 / 自定义请求头）**、**全局前置提示词 + 38 条动漫黑名单默认值**、海报导入寄达校、复核台、签收、多届；开新一届继承 AI 配置但不继承 API Key，Django 后台可按年度整批删除）；跑操点歌（学期 / 年级 / 班级（管理端按 7 个年级 60 个班勾选：高中 3×8、初中 4×9）、**点歌人姓名锁定账户实名**、**在校生与教师均可参与（教师登记任教年级班级）**、**默认 39 部动漫 IP / 9 位艺人 / 118 首禁曲（可改）**、**禁用歌词语言（日语/韩语/英语/其他）**、**学期公告 PDF/Word 导入 + 学生 10 秒阅读确认**、AI 文本初审（模型 ID 只能从服务商 /models 列表下拉选、拉取失败才允许手填；OpenCode-GO 预设自动带 session 请求头）、**AI 重审所有歌曲（按最新已保存配置后台逐首重审、显示进度、可停止；排除初审未通过/审核未通过，只覆盖 AI 审查意见不改状态与排期）**、**同一人可同时多首待在审列表（待播池 / 已排期仍限 1 首）**、人工复核、周轮换排期与重抽、周报、投稿检索、**学生名单（含未投稿学生，可更正年级 / 班级 / 姓名）**、审计日志、Excel 导出，管理台在 `/#/song/manage`；Django 后台只留只读一览与整学期删除；审核不通过在学生页弹窗说明理由；新学期继承上一学期准入规则（启用新学期时可选择继承上学期已审核通过但未播放的歌曲，默认不继承；沿用上学期年级 / 班级生成新学期学生档案，未在新学期启用的年级 / 班级对应歌曲跳过并提示），年级 / 班级停用可恢复，超管可取消归档；**活动级中止服务（管理员必填原因，学生页只显示提示 + 原因，可随时恢复）**、**广播台显示今日剩余与下一跑操日待播放曲目（只读预览已落库排期，可打开链接播放）**）；两个模块的 AI 审核配置均有**配置体检（含联网搜索是否启用）**与**联网搜索一键测试** |
| 问卷 | SurveyJS 设计、作答、检索、统计与导出（含 panel 与子题） |
| 内容 | 新闻、教程、关于页、校园全景图（瓦片化）、站点政策；新闻富文本支持导入 Word（.docx）与 PDF（提取文字层为段落，扫描件提示不支持）；手机版 `/#/m/news` 顶栏可直接写新闻（有 `news.manage_news` 权限时出现） |
| 协作 | 任务与标签、评论区（三态 / 撤回 / 墓碑）、私信、意见反馈 |
| 通知与运营 | 站内通知、横幅、全站禁言、全站弹窗公告（PDF / Word 原版渲染 + 已读台账；可定向全站 / 注册用户 / 认证用户 / 认证社员 / 管理员） |
| 考试看板 | 批次课表、题目误刊 WebSocket 广播、大屏授时 |
| 后台与运维 | Django Admin、一键部署、Release 自动更新与回滚、维护模式、运行时策略旋钮 |

每项的规则细节、代码落点与入口见 **[功能总览](https://github.com/nhyzcms/club-management-website/blob/documentation/docs/features.md)**。

## 技术栈

| 层 | 选型 |
|---|---|
| 后端 | Python 3.14 · Django 6 · Django REST Framework · Channels（ASGI） |
| 前端 | React 19 · TypeScript · Webpack 5，hash 路由 SPA（`/#/route`） |
| 数据 | SQLite（缺省，开发 / 裸机开箱可用）或 PostgreSQL（`DB_ENGINE=postgresql`）；Redis 可选，配 `REDIS_URL` 后兼任缓存与 Channels 频道层 |
| 依赖管理 | uv（Python） · npm（前端） |
| 生产运行 | Nginx + Gunicorn `UvicornWorker`；worker 数由 `GUNICORN_WORKERS` 控制（默认 1，未配 Redis 时不得 >1） |

## 快速开始

```bash
# 后端 → http://localhost:8000
uv sync
uv run python manage.py migrate
uv run python manage.py runserver

# 前端开发服务器 → http://localhost:3000（HMR）
cd frontend && npm ci && npm run dev
```

生产构建：`cd frontend && npm run build` → 产物在 `frontend/dist/`，由 Django 直接托管，不需要单独部署前端服务。
完整环境要求、测试与 CI、目录结构见 [快速开始文档](https://github.com/nhyzcms/club-management-website/blob/documentation/docs/getting-started.md)。

## 文档

代码在 `main`（每次推送都会触发一次 release），**文档在 [`documentation` 分支](https://github.com/nhyzcms/club-management-website/tree/documentation/docs)**，不占用发布通道。

| 我想…… | 读这里 |
|---|---|
| 知道每个功能到底怎么用 | [功能总览](https://github.com/nhyzcms/club-management-website/blob/documentation/docs/features.md) |
| 把项目跑起来 | [快速开始](https://github.com/nhyzcms/club-management-website/blob/documentation/docs/getting-started.md) · [配置参考](https://github.com/nhyzcms/club-management-website/blob/documentation/docs/configuration.md) |
| 了解架构与前端结构 | [架构总览](https://github.com/nhyzcms/club-management-website/blob/documentation/docs/architecture/overview.md) · [前端架构](https://github.com/nhyzcms/club-management-website/blob/documentation/docs/architecture/frontend.md) |
| 调接口 | [API 总览](https://github.com/nhyzcms/club-management-website/blob/documentation/docs/api/README.md) |
| 部署 / 备份 / 排障 | [部署与运维](https://github.com/nhyzcms/club-management-website/blob/documentation/docs/operations/deployment.md) · [统一数据根](https://github.com/nhyzcms/club-management-website/blob/documentation/docs/operations/data-root.md) |
| 在后台发布与审核 | [管理后台指南](https://github.com/nhyzcms/club-management-website/blob/documentation/docs/operations/admin-guide.md) · [审核系统](https://github.com/nhyzcms/club-management-website/blob/documentation/docs/guides/moderation.md) |
| 弄清权限模型 | [访问控制](https://github.com/nhyzcms/club-management-website/blob/documentation/docs/guides/access-control.md) |
| 看当初为什么这么设计 | [ADR](https://github.com/nhyzcms/club-management-website/tree/documentation/docs/adr) · [领域术语](CONTEXT.md) |
| 参与开发 / 让 AI 接手 | [CLAUDE.md](CLAUDE.md)（分支 + PR、CI 四作业、生产机不跑测试） |

对外入口另有 [GitHub Wiki](https://github.com/nhyzcms/club-management-website/wiki)。

## 开发约定

- **分支用 Git Flow**：`feature/*` → `develop` → `release/*` → `main`；`main` 只接受 `release/*` 与 `hotfix/*`。详见 [CONTRIBUTING.md](CONTRIBUTING.md)。
- **测试与构建一律交 CI**（`backend` / `frontend` / `frontend-test` / `e2e`）：生产机只有 2 核 2 GB / 3 MB 带宽，跑测试会拖垮线上。
- **升级不要在服务器上 `git pull`**：合并 `main` 后由 CI 构建镜像、`club-deploy.timer` 在维护窗口内切容器，失败可用 `deploy.sh rollback` 回退。旧更新守护进程已于 2026-11-21 移除。
- 更多协作细节见 [CLAUDE.md](CLAUDE.md)。

## 许可证

代码采用 **BSD 3-Clause License**，全文见 [LICENSE](LICENSE)：可自由使用、修改、再分发（含商用），但须保留版权声明与免责声明，且不得用本社团或贡献者名义为衍生品背书。软件按「现状」提供，不附带担保。

第三方素材各自保留原许可：Live2D 运行时与模型（`frontend/vendor/live2d/`）、Noto Sans SC 字体（`activities/fonts/OFL.txt`，SIL OFL 1.1）。站内内容（新闻、作品、照片、全景图、社徽等）著作权归原作者或社团，不在代码许可范围内。

---

维护：**Echo**
