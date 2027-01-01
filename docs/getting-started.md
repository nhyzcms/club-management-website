# 快速开始

面向第一次接手本仓库的开发者：把项目跑起来、跑测试、找到要改的文件。
逐项配置说明见 [配置参考](configuration.md)。

## 项目是什么

南汇一中传媒社的内部协作平台。它是一个 **Django 单体应用**：DRF 提供 JSON API，Django admin 提供后台管理，前端是一个 **React 单页应用（SPA）**，构建产物由 Django 直接托管（不需要单独部署前端服务）。功能覆盖账号与认证、任务协作、活动（众议 / 征集 / 展示 / 调研）、明信片互寄、新闻与教程发布、发布审核与意见反馈、评论与私信、通知与横幅公告、考试看板等社团日常运营场景。完整清单见 [功能总览](features.md)。

## 技术栈

| 层 | 选型 | 位置 |
|---|---|---|
| 后端 | Python 3.14 + Django 6.0 + Django REST Framework | 仓库根目录 |
| 依赖管理（后端） | uv（`pyproject.toml` + `uv.lock`） | 仓库根目录 |
| 前端 | React 19 + TypeScript + Webpack 5 | `frontend/` |
| 依赖管理（前端） | npm（`frontend/package-lock.json`） | `frontend/` |
| 数据库 | SQLite 缺省（`db.sqlite3`）；可选 PostgreSQL（`DB_ENGINE=postgresql`） | `config/settings.py` |
| 实时推送 | Django Channels（缺省 `InMemoryChannelLayer`；配 `REDIS_URL` 用 Redis 频道层） | `config/asgi.py` |
| 前端路由 | hash 路由（应用内 URL 形如 `/#/route`） | `frontend/src/App.tsx` |
| 生产运行 | Nginx + Docker 容器 `club-app`（容器内 Gunicorn `UvicornWorker`，worker 数由 `GUNICORN_WORKERS` 控制，默认 1；未配 `REDIS_URL` 时不得 >1，`start.sh` 会拒绝启动） | `Dockerfile` / `scripts/entrypoint.sh` / `start.sh` |

后端运行时依赖（`pyproject.toml`）：`django`、`djangorestframework`、`django-cors-headers`、`django-filter`、`channels[daphne]`、`drf-tus`、`bleach`、`pillow`、`python-dotenv`、`gunicorn`、`uvicorn[standard]`。另有**可选** Rust 原生扩展 `native/club_native`（PyO3，源码在仓库内、不进 `pyproject.toml` / `uv.lock`）：加速 legacy 转码与全景切片，未编译或异常时自动回退 Pillow。
前端运行时依赖（`frontend/package.json`）：`react` 19、`react-router-dom` 7、Tiptap 3、SurveyJS 3（`survey-core` / `survey-react-ui` / `survey-creator-*` / `survey-analytics`）、`chart.js`、`frappe-gantt`、`docx-preview`、`mammoth`、`lowlight`、`tus-js-client`、`l2d`。

## 前置要求

| 依赖 | 版本 | 说明 |
|---|---|---|
| Python | 3.14 | `pyproject.toml` 声明 `requires-python = ">=3.14"`；`.python-version` 写死 `3.14`，`uv sync` 会自动准备解释器 |
| uv | 0.11 及以上 | 后端唯一的依赖管理工具；仓库内没有 `uv.toml`，索引配置随环境 |
| Node.js | 22（CI 固定值） | `.github/workflows/ci.yml` 用 `actions/setup-node` 固定 `node-version: "22"`；`frontend/package.json` 未声明 `engines`，本地比 22 略新/略旧通常也可用 |
| npm | 随 Node 附带 | 前端依赖用 `npm ci` 按 lockfile 安装 |
| Rust（可选） | 1.100.1（CI 固定） | 仅本地编译原生图像扩展 `native/club_native` 时需要（Rust ≥ 1.88）；不编译照样能跑（自动回退 Pillow）。见 `native/club_native/README.md` |

需要准备 `.env`：`cp .env.example .env`，把 `DJANGO_DEBUG` 改成 `1`（默认是生产安全的 `0`）。`SECRET_KEY` 留空时测试 / 本地调试可用公开占位；生产（`DJANGO_DEBUG=0`）必须显式填写，否则拒绝启动。邮件默认走 console 后端。生产必填项见 [配置参考](configuration.md)。

## 快速开始

### 后端

```bash
# 1. 安装 Python 依赖（uv 会自行准备 Python 3.14）
uv sync

# 2. 创建本地数据库（SQLite 文件 db.sqlite3，已 gitignore）
uv run python manage.py migrate

# 3. 可选：创建超级管理员（用于登录 Django admin）
uv run python manage.py createsuperuser

# 4. 启动开发服务器 → http://localhost:8000
uv run python manage.py runserver
```

### 前端

```bash
cd frontend

# 1. 按 lockfile 安装依赖
npm ci

# 2. 启动开发服务器 → http://localhost:3000
npm run dev
```

`npm run dev` 等价于 `node scripts/copy-surveyjs.js && webpack serve`：先把 SurveyJS 的未哈希 min 文件拷进 `static/surveyjs/`（供 Django admin 模板引用），再起 webpack-dev-server（HMR）。

生产构建：

```bash
cd frontend
npm run build
```

`npm run build` 依次执行 `webpack --mode production`（产物写入 `frontend/dist/`）→ `node scripts/gzip-live2d.js`（为 `.moc3` 生成 `.gz` 预压缩文件）→ `node scripts/copy-surveyjs.js`（拷 SurveyJS 未哈希 min 文件）→ `node scripts/assert-live2d-dist.js` → `node scripts/assert-surveyjs-dist.js`（两个产物断言，缺文件即失败）。

### 端口约定

| 服务 | 地址 | 说明 |
|---|---|---|
| 后端（`manage.py runserver`） | `http://localhost:8000` | DRF API、Django admin（`/admin/`） |
| 前端（`npm run dev`） | `http://localhost:3000` | webpack-dev-server，热更新 |
| 生产（Nginx + Gunicorn） | `https://<域名>` | Gunicorn 只监听 unix socket `run/gunicorn.sock`，对外由 Nginx 反代 |

开发态跨端口访问不需要额外配置：`frontend/webpack.config.js` 的 `devServer.proxy` 把 `/auth`、`/admin`、`/media`、`/tasks`、`/messaging`、`/news`、`/attachments`、`/uploads`、`/activities`、`/reviews`、`/about`、`/exam_board`、`/tutorials`、`/recruitment`、`/site-policy` 与 WebSocket `/ws/messaging`、`/ws/exam-board` 全部代理到 `http://localhost:8000`。

### 第一次跑起来后的检查

| 检查 | 预期 |
|---|---|
| 浏览器打开 `http://localhost:8000/` | 返回 SPA 入口页（Django 渲染 `frontend/dist/index.html`）；未构建前端时该模板不存在，需先 `npm run build` |
| 打开 `http://localhost:8000/admin/` | Django admin 登录页（用 `createsuperuser` 建的账号） |
| `curl http://localhost:8000/site-policy/` | 返回站点策略 JSON 快照（含 `turnstile_enabled` 等字段） |
| `uv run python manage.py check` | 无错误输出 |
| `uv run python manage.py test` | 全套通过（Django runner 打印 `Ran N tests ... OK`） |

## 协作流程（分支与 PR）

- **`main`**：生产分支。只接受 `release/*` / `hotfix/*` 来源的 PR，要求五道必需检查（`source-guard` / `backend` / `frontend` / `frontend-test` / `e2e`）全绿 + 1 人 review；不能直推，也不能自己批准自己的 PR。功能改动先合 `develop`，发布时从 `develop` 切 `release/*`。
- **`develop`**：集成分支。`feat/*` / `fix/*` 从 `develop` 拉出，合入 `develop` 只要求 CI 绿、不要求 review；真正的评审发生在发布 PR（`release/*` → `main`），一次审完全部。`main` 合完由 `release.yml` 的 back-merge job 自动开 `main → develop` 回流 PR。
- **`hotfix/*` 急修**可从 `main` 拉出、直接对 `main` 开 PR——仍要过完整 CI + review（目标为 `main` 的 PR 必跑 e2e，不因「急」跳过）；合完必须回流 `develop`（`release.yml` 的 back-merge job 自动开 PR）。
- **测试代码不单独开分支**：测试文件跟功能代码一起进 `main`——只活在分支上的测试会让 `main` 的 CI 跑空集并报绿。**`test-env` 是部署分支**（只放 `deploy/test/` 的 compose / 脚本，不承载业务代码）：push `develop` 后由 `test-env.yml` 自动合并并部署预演环境，详见[部署指南 §6.7](operations/deployment.md#67-预演环境test)。
- 文档改动提交到 `documentation` 分支（`main` 上出现 `docs/` 会被 `docs-guard` 拦下）；PR 预览图放 `assets/pr-previews`。
- 合并用 merge commit（不用 squash），合并后短命分支自动删除；发版后由 `release.yml` 的 back-merge 自动开 `main → develop` 回流 PR。

## 运行测试

```bash
uv run python manage.py test                            # 全套
uv run python manage.py test accounts                   # 单个 app
uv run python manage.py test accounts.tests_site_policy # 单个测试模块
uv run python manage.py check                           # 项目配置自检
```

测试期有两项专门的提速设置（仅 `TESTING=True` 生效，零生产影响）：密码哈希切 MD5、邮件走内存后端。详见 [配置参考 §2.8](configuration.md)。

浏览器 E2E（Playwright，chromium · firefox · webkit 三内核）是「真实浏览器里的整栈冒烟」，现已覆盖前端全部模块与关键路由：登录 / 注册与社员认领 / 安全验证 / 账号有效期 / 新闻（含封面上传、编辑器插图）/ 活动（含发起时设计问卷）/ 明信片互寄 / 考试看板 / 问卷 / 审核台 / 消息 / 反馈 / 个人中心 / 移动版 / 未知路由重定向等。

```bash
cd frontend
npm run build                                    # 首次需要：Django 直接托管 frontend/dist
npx playwright install chromium firefox webkit --with-deps   # 首次需要：三个内核（国内网络可加 PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright 走镜像）
npx playwright test --project=chromium                       # 本地快跑（自动：独立库 run/e2e.sqlite3 → migrate → seed_e2e → 起服务（:8010）→ 跑用例）
npx playwright test                                          # 全量三内核（chromium / firefox / webkit，共用一次 webServer）
```

测试数据由 `uv run python manage.py seed_e2e` 生成（幂等；账号 `e2e_info`（管理权限）、`e2e_plain`（普通），密码 `e2e-pass-123`）。失败产物在 `frontend/playwright-report/`（`npx playwright show-report` 查看，含 trace 回放）。

前端单元 / 组件测试（Vitest + React Testing Library + jsdom，测试文件在 `src/**/__tests__/*.test.ts(x)`）：

```bash
cd frontend
npm test            # 一次性运行（vitest run）
npm run test:watch  # 监视模式
```
CI 配置见 `.github/workflows/`：`ci.yml`（测试）、`image.yml`（镜像）、`deploy.yml`（登记部署）、`test-env.yml`（预演环境）、`release.yml`（SemVer 发布）、`codeql.yml`（CodeQL 静态扫描，push / PR 到 `main` 与 `develop`）。`ci.yml` 在 push 到 `main` / `develop`、以及目标为这两个分支的 PR 上运行：

| Job | 触发 | 步骤 |
|---|---|---|
| `source-guard` | 目标为 `main` 的 PR | 只放行 `release/*` / `hotfix/*` 来源；其余分支直接 fail（功能改动先合 `develop`） |
| `docs-guard` | push 到 `main` / 目标为 `main` 的 PR | 断言 `main` 不含 `docs/`——文档在独立的 `documentation` 分支维护 |
| `backend` | push main / develop、任意 PR | `astral-sh/setup-uv`（python 3.14）→ `uv sync --frozen` → rustup 1.100.1 编译 `native/club_native` 并把 `club_native.abi3.so` 放进 venv → `uv run python manage.py test`（`REQUIRE_NATIVE_IMAGE=1`，强制测真实原生路径） |
| `frontend` | 同上 | Node 22 → `npm ci && npm run build`（工作目录 `frontend`）→ 断言 `frontend/dist/surveyjs/survey.core.min.js` 存在 → 上传 `frontend-dist` artifact（保留 1 天） |
| `frontend-test` | 同上 | Node 22 → `npm ci` → `npm test`（Vitest 单元 / 组件测试，工作目录 `frontend`） |
| `e2e` | 见下 | 复用 `frontend-dist` artifact + `uv sync` → 安装 chromium / firefox / webkit → 按 `--project` 逐个 `npx playwright test --project=<name>`（每个内核独立起库与服务、互不污染；三内核约 12–15 分钟）；上传 `playwright-report`（含 trace 回放，保留 7 天） |
| `release` | push 到 `main` | 打包 `club-<sha>.tar.gz` + `.sha256`；仅当该提交带 `v*` tag 时作为资产挂到对应 Release（每个版本一份），否则只留 90 天 workflow artifact |

`e2e` 的闸门在 **step 层**（job 总会启动并报 success，避免必需检查停在 skipped）：**只有 PR→`main` 与 push `main` 真跑**。其余（PR→`develop`、push `develop`、`ci:full` 标签）一律 no-op（约 8 秒仍报 success）——develop 的集成验证交给预演环境（`test-env.yml`），不再每次推 develop 都烧一遍浏览器全量。**必需检查 + 条件闸门 = 假保护**：改闸门后先列清「哪些 PR 目标 / 分支会落到 else」，再对照 ruleset 的必需检查清单，差额就是空闸门。

镜像与部署是独立工作流：`image.yml` 在 push `main` / `develop` 或手动 dispatch 时构建镜像并推 `ghcr.io`（develop 的镜像供预演环境拉取；dispatch 也推，供发布收尾补镜像）；冒烟含 `/site-policy/`、`/changelog/`、`/changelog/history/` 与 SPA 入口断言；`deploy.yml` 只在 `main` 的 Image 成功后执行 `deploy.sh stage` 登记，真正的切换在夜间窗口内；`test-env.yml` 在 push `develop` 时自动更新 `test-env` 分支、构建 `:test-<sha12>` 并部署预演环境（默认关闭，仓库变量 `TEST_ENV_ENABLED=true` 才跑）；版本与发行说明走 `release.yml`（`GET /version/` / `GET /changelog/` / `GET /changelog/history/`，合并后没触发 workflow 时用 `-f finish=1` 补收尾，见 `RELEASING.md`），版本 Release 另附 `club-<version>-debug.tar.gz` 调试包（源码 + 便携 test 编排）。

各 job 会把关键结果（测试统计、构建摘要等）写入运行页的 Step Summary，便于快速浏览。

本地跑 CI 的等价命令：

```bash
uv sync --frozen && uv run python manage.py test          # backend job
cd frontend && npm ci && npm run build                    # frontend job
cd frontend && npm test                                   # frontend-test job
cd frontend && npx playwright test                        # e2e job（需已装浏览器与前端产物，见上）
```

前端单元测试用 Vitest（`src/**/__tests__/*.test.ts(x)`，`cd frontend && npm test`）；浏览器 E2E 用 Playwright（`frontend/e2e/`，chromium · firefox · webkit 三内核，CI job `e2e`）；自动质量关口另有构建断言脚本（`assert-live2d-dist.js` / `assert-surveyjs-dist.js`）与 TypeScript 编译，页面质量仍依赖人工验收。

## 常用命令速查

| 命令 | 作用 |
|---|---|
| `uv sync` | 安装 / 同步 Python 依赖 |
| `uv add <package>` | 新增 Python 依赖 |
| `uv run python manage.py runserver` | 启动后端开发服务器（:8000） |
| `uv run python manage.py migrate` | 应用数据库迁移 |
| `uv run python manage.py makemigrations [app]` | 生成迁移文件 |
| `uv run python manage.py test [app \| 模块]` | 运行测试 |
| `uv run python manage.py check` | 校验项目配置 |
| `uv run python manage.py createsuperuser` | 创建超级管理员 |
| `uv run python manage.py startapp <name>` | 新建 Django app（之后要注册进 `INSTALLED_APPS`） |
| `uv run python manage.py collectstatic --noinput` | 收集静态文件（生产） |
| `cd frontend && npm ci` | 按 lockfile 安装前端依赖 |
| `cd frontend && npm run dev` | 前端开发服务器（:3000，HMR） |
| `cd frontend && npm run build` | 生产构建 → `frontend/dist/` |
| `cd frontend && npm test` | 前端单元测试（Vitest，一次性运行） |
| `cd frontend && npx playwright test` | 浏览器 E2E（自动起独立库与服务；详见「运行测试」） |
| `uv run python manage.py seed_e2e` | 生成 E2E 种子数据（幂等；仅测试环境） |
| `cd frontend && npm run copy-surveyjs` | 单独重跑 SurveyJS 静态文件拷贝（升级 survey-* / Chart.js 后需要） |
| `./start.sh` | 前台启动 ASGI（Gunicorn + `UvicornWorker`）；生产由容器 entrypoint 调用 |

## 目录结构速览

```text
club-management-website/
├── config/            # Django 项目配置：settings.py / urls.py / asgi.py / wsgi.py
├── accounts/          # 账号、登录、邮箱认证、身份审核、会话、能力投影
├── about/             # 关于页内容 + 校园全景图（panorama 已并入）
├── activities/        # 活动（众议 / 征集 / 展示 / 调研）与问卷
├── events/            # 活动壳 + 形态模块（明信片互寄）
├── attachments/       # 统一附件与 tus 可续传上传
├── common/            # 站点策略、富文本清洗、公开策略视图
├── exam_board/        # 考试看板（批次课表 + 题目误刊广播）
├── legacy/            # 旧浏览器只读版（服务端直出 HTML，`/legacy/` 与复古前端 `/legacy-retro/`，不依赖前端产物）
├── native/club_native/# Rust 原生图像扩展（PyO3 abi3：legacy baseline JPEG / 全景 progressive JPEG）
├── messaging/         # 评论区 / 私信 / 通知 / 横幅公告
├── news/              # 新闻
├── recruitment/       # 招聘（自我介绍问卷）
├── reviews/           # 发布审核 / 意见反馈
├── riskboard/         # 风控系统后台（总览 + RiskPolicy 开关 + 评分状态 / 风控统计 / IP 情报页）
├── tasks/             # 任务与标签
├── tutorials/         # 教程
├── frontend/          # React SPA：src/ 源码、scripts/ 构建钩子、e2e/ 浏览器 E2E、dist/ 产物（gitignore）
├── scripts/           # 运维脚本：install.sh / install-docker-host.sh / deploy.sh / pack-release.sh / pack-debug.sh / release_notes.py
├── deploy/            # 生产容器 compose 与部署说明（预演环境编排在 test-env 分支的 deploy/test/）
├── static/            # 静态资源（surveyjs/ 未哈希 min 文件、maintenance.html 等）
├── docs/              # 项目文档（在 documentation 分支维护，main 上不存在）
├── manage.py          # Django 入口
├── Dockerfile         # 生产镜像（多阶段构建）
├── start.sh           # 容器内启动脚本（Gunicorn ASGI）
├── pyproject.toml     # Python 依赖与项目元数据
├── uv.lock            # uv 锁文件
├── .env.example       # 环境变量模板（复制为 .env）
├── CLAUDE.md          # 协作约定（命令节、访问控制原则）
├── CONTEXT.md         # 领域术语表
└── README.md
```

后端 URL 前缀（`config/urls.py`）：`/admin/`、`/site-policy/`、`/auth/`、`/tasks/`、`/messaging/`、`/activities/`、`/events/`、`/exam_board/`、`/news/`、`/reviews/`、`/about/`、`/tutorials/`、`/recruitment/`、`/attachments/`、`/uploads/`、`/announcements/`、`/panorama/`；`/legacy/` 与 `/legacy-retro/` 由 Django 模板直出旧浏览器只读版 HTML（`/legacy-new` 301 到 `/legacy-retro/`，见 [旧浏览器精简版](guides/legacy-readonly.md)），其余路径统一回落到 SPA 入口 `index.html`。

## 常见改动怎么做

| 任务 | 步骤 |
|---|---|
| 新增 Django app | `uv run python manage.py startapp <name>` → 注册进 `config/settings.py` 的 `INSTALLED_APPS` → 在 `config/urls.py` 挂载前缀（放在 SPA 入口之前）；站内一级页面前缀另需加入 `SPA_PATH_PREFIXES` 白名单（干净链接 302 到 `/#/…`） |
| 新增前端可访问的 API 前缀 | 在 `config/urls.py` 挂载（SPA 入口之前），并在 `frontend/webpack.config.js` 的 `devServer.proxy` 登记（漏后者，开发态请求会被 dev server 吞掉；生产不再有 catch-all，不会被 SPA 截走） |
| 新增前端页面 | 在 `frontend/src/App.tsx` 声明路由并 `React.lazy` 懒加载；需登录的包 `ProtectedRoute`；随后 `npm run build` 验证 |
| 新增后端配置项 | 密钥 / 基础设施 → `.env` + `.env.example` + `config/settings.py`；运营旋钮 → 对应领域策略表（`common/models.py` 的 `AuthPolicy` / `RateLimitPolicy` / `UploadPolicy` / `ContentPolicy`，或风控开关 `riskboard/models.py: RiskPolicy`）+ 迁移 + `common/policy.py` 快照 + 该表 admin |
| 改模型字段 | `uv run python manage.py makemigrations <app>` → `uv run python manage.py migrate` |
| 改接口 | 保持 DRF API 与前端能力一致：后端改字段名时同步 `frontend/src/api/` 与 `frontend/src/types/` |

## 注意事项

- `uv` 的任意命令都可能重写 `uv.lock`（镜像 URL 噪音）；提交前用 `git checkout uv.lock` 还原，别把锁文件噪音混进改动。
- 构建前端时若 webpack 报内存不足（`ERR_WORKER_OUT_OF_MEMORY`），用 `NODE_OPTIONS="--max-old-space-size=4096" npm run build` 重试——这是机器内存压力，不是代码问题。
- **未配 Redis 时不要把生产 ASGI worker 调到 1 以上**：内存 channel layer 无法跨进程扇出（`docs/adr/0015-channels-without-redis.md`）；配置 `REDIS_URL` 后由 `GUNICORN_WORKERS` 控制（`docs/adr/0021-postgresql-redis-and-multiworker.md`）。
- **生产升级走容器 CD**：CI 构建镜像 → `deploy.sh stage` 登记 → 夜间窗口内切换容器。不要在服务器上 `git pull` 或手工构建。旧的「GitHub Release + 更新守护进程」已于 2026-11-20 弃用。
- `frontend/dist/`、`media/`、`private_media/`、`data/`、`db.sqlite3`、`.env` 均不入库，全新 clone 缺这些是正常的。

## 进一步阅读（仓库内已有文档）

| 文档 | 内容 |
|---|---|
| `CONTEXT.md` | 领域术语表（任务、活动、众议、征集、展示、调研、作品……） |
| `CLAUDE.md` | 命令速查与访问控制原则（权限词汇、能力投影） |
| `CONTRIBUTING.md` | 协作约定：分支模型、PR、CI、预演环境 |
| `RELEASING.md` | SemVer 版本规则与一次发布怎么做 |
| `deploy/README.md` | 容器化部署与预演环境（test）手册 |
| `docs/architecture/frontend.md` | SPA 的路由表、API 客户端约定、构建与产物细节 |
| `docs/api/` | 各 app 的接口文档 |
| `docs/operations/admin-guide.md` | 后台使用手册 |
| `docs/operations/deployment.md` | 运维与部署指南 |
| `docs/adr/` | 架构决策记录 |

## 下一步

- [架构总览](architecture/overview.md) —— 后端分层、请求链路、关键设计决策
- [API 总览](api/README.md) —— 各 app 的端点、认证与错误契约
- [部署](operations/deployment.md) —— 生产安装、升级、备份与回滚
- [配置参考](configuration.md) —— 环境变量、Django settings、站点策略、前端构建配置
