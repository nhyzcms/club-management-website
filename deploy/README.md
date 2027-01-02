# 容器化部署（生产）

从「GitHub Release + 更新守护进程」改为「CI 构建镜像 → 推 ghcr.io → 服务器拉取容器运行」。

## 为什么换

旧的更新器有两个硬伤：

1. **下载慢且脆**：每次 113 MB 的 tar.gz 走 GitHub → 阿里云的直连，实测 12–24 KB/s，
   要靠隧道代理才勉强到 300 KB/s；中途断一次就得续传。
2. **不是原子的**：解包到 staging 后按目录镜像替换站点文件，回滚依赖备份的数据库快照。

换成镜像后：拉取 7.7 MB/s（实测），版本以镜像 tag 标识，回滚就是 `docker run` 另一个 tag。

## 结构

```
push main ──► CI（backend/frontend/frontend-test/e2e）
                 │
                 ▼
            Image workflow
            多阶段构建 → 冒烟测试 → 核对同一 SHA 的 main CI → 推 ghcr.io:sha-<sha> + :latest
                 │
                 ▼
            Deploy workflow
            自动和手动登记均复核目标 SHA 的 main CI，再由 SSH 执行 `stage sha-<sha>`（只登记，不切换）
                 │
                 ▼
            生产机 club-deploy.timer（每 5 分钟）
            在窗口 [01:00, 03:00) Asia/Shanghai 内 apply：
            pg_dump → migrate → collectstatic → 重建容器 → 健康检查
```

只容器化 Django 应用。nginx、PostgreSQL、pgbouncer、Redis 仍在宿主机上，
容器用 `network_mode: host`，所以 `.env` 里的 `127.0.0.1:6432` / `127.0.0.1:6379` 一个字节都不用改。

挂载点与宿主机同名（`/opt/club/data`），因为 `.env` 里 `CLUB_DATA_DIR=/opt/club/data` 是绝对路径——
同名挂载才能让同一份 `.env` 在容器内外都成立。

## 首次搭建

### 1. 生成部署密钥（本地）

```bash
ssh-keygen -t ed25519 -N '' -C 'gha-deploy' -f ~/.ssh/club_deploy
```

### 2. 服务器初始化

把仓库的 `scripts/` 与 `deploy/` 传到服务器（或先 `git clone` 一份到 `/tmp`），然后：

```bash
sudo ./scripts/install-docker-host.sh --check          # 先体检，不改任何东西
sudo ./scripts/install-docker-host.sh --yes --deploy-key-file /root/club_deploy.pub
```

它会：装 Docker Engine（走阿里云镜像源，Alinux3 自带仓库里只有 podman）、
创建 `clubdeploy` 用户、装 compose 文件与 deploy 脚本、起 `club-deploy.timer`、
把公钥写进 `clubdeploy` 的 `authorized_keys`（`restrict` + 强制命令）。

### 3. GitHub Secrets

| Secret | 值 |
|---|---|
| `DEPLOY_HOST` | `8.153.145.175` |
| `DEPLOY_PORT` | `22`（可省略，默认 22） |
| `DEPLOY_USER` | `clubdeploy`（可省略） |
| `DEPLOY_SSH_KEY` | `~/.ssh/club_deploy` 的**私钥**全文 |
| `DEPLOY_KNOWN_HOSTS` | `ssh-keyscan -p 22 8.153.145.175` 的输出 |

`DEPLOY_KNOWN_HOSTS` 必须是真的扫出来的值，不要用 `StrictHostKeyChecking=no` 绕。

### 4. 切流

```bash
sudo ./scripts/install-docker-host.sh --yes --cutover sha-<要上线的 sha>
```

这一步会 `systemctl stop club.service && systemctl disable club.service`——
旧 unit 和容器会抢同一个 `/opt/club/run/gunicorn.sock`，必须先停。

nginx **不需要改**：`location /` 依然反代那个 socket。

## 日常

合并 PR → CI 绿 → 镜像构建成功 → Deploy workflow 自动登记 → 当夜窗口内切换。

想立刻上线：

```bash
sudo -u clubdeploy /opt/club/scripts/deploy.sh now sha-<sha>
```

查看状态：

```bash
sudo -u clubdeploy /opt/club/scripts/deploy.sh status
```

确认线上到底是哪一版（不登录服务器也能看）：

```bash
curl -s https://<站点>/version/ | python3 -m json.tool
# 或
sudo docker exec club-app .venv/bin/python manage.py version
```

`channel=release` + 干净的三段版本号（如 `1.0.1`）表示这是打 tag 的发布提交；
`channel=dev` 是分支构建，版本号带 `-dev.<距上个 tag 的提交数>.g<sha7>`。

## test 环境

在合并进 `main` 之前点一遍真实页面。它**自动跟 `develop`**，整套栈（应用 + PostgreSQL +
Redis）独立在容器里；容器只绑 `127.0.0.1:18003`，由**宿主 nginx** 在 52603 上做 TLS 终结
（复用生产那张 IP 证书）再反代过去：<https://8.153.145.175:52603/>，外层仍是 HTTP Basic 登录。

```bash
# 看状态 / 跟日志（服务器上）
sudo -u clubdeploy /opt/club-test/scripts/deploy.sh status
sudo -u clubdeploy /opt/club-test/scripts/deploy.sh logs
```

`develop` 合并后，Actions「Test Env」会自动更新 `test-env` 分支、构建镜像并部署；
不需要手动起停，也不需要 SSH 隧道。结构、隔离面、冲突处理与首次搭建步骤见
[deploy/test/README.md](https://github.com/nhyzcms/club-management-website/blob/test-env/deploy/test/README.md)（文件由 `test-env` 分支维护）。

> 这是 `DEBUG=1` 的环境：错误页会带 traceback 与 settings 片段。Basic 登录只决定
> 「谁能看」；传输层由 nginx 的 TLS 保护（与生产同一张 IP 证书），但页面里仍是测试数据，
> 别放真实敏感数据。

## legacy 明文入口

legacy 保留 HTTPS，同时为 IE6/7 增加 HTTP 入口。IE1–4 访问 `/legacy/` 会被应用
302 到新表格前端 `/legacy-retro/`；旧预览地址 `/legacy-new/` 301 到 `/legacy-retro/`：

- 生产：`https://8.153.145.175/legacy/` + `http://8.153.145.175/legacy/`；
  新前端 `https://8.153.145.175/legacy-retro/` + `http://8.153.145.175/legacy-retro/`
- 测试：`https://8.153.145.175:52603/legacy/` + `http://8.153.145.175:52604/legacy/`；
  新前端 `https://8.153.145.175:52603/legacy-retro/` + `http://8.153.145.175:52604/legacy-retro/`

52604 需要安全组/防火墙放行；生产 80 要放行 `/legacy/`、`/legacy-retro/`、
`/legacy-new`、`/static/legacy/`、`/media/`，其余路径仍 301 到 HTTPS。
生产 443 和测试 52604 都必须显式代理 `/legacy-retro/` 与 `/legacy-new`，
否则会落到末尾 `location / { return 404; }` 或 SPA 兜底。完整 nginx、HSTS 和自检见
[legacy-http.md](legacy-http.md)。

## 回滚

```bash
sudo -u clubdeploy /opt/club/scripts/deploy.sh rollback
```

只回退**代码**。数据库迁移是单向的——如果新版本跑了破坏性迁移，
需要用 `--restore-db=` 指定 `backups/db/` 里的快照：

```bash
sudo -u clubdeploy /opt/club/scripts/deploy.sh rollback sha-<旧sha> --restore-db=/opt/club/backups/db/club-20261120-020001.sql.gz
```

数据库恢复要求目标是仅使用 `public` schema 的项目专用 PostgreSQL 数据库。
脚本会在恢复前保存一份 `pre-restore-*.sql.gz`，清理旧 schema 和导入快照在同一个事务内完成。
如果导入失败，事务会回滚，脚本会尝试启动停机前的应用容器。

每次 apply 之前都会自动 `pg_dump` 一份（保留最近 5 份）。
如果切换失败或中断，`backups/db/pre-sha-*.sql.gz` 保留该目标首次尝试前的副本。
部署状态会记录未完成版本，定时器不会重复应用该次尝试。维护者核实运行版本与数据库状态后，再决定是否重试和何时清理保留备份。

`club-db-backup.timer` 每天上海时间 04:15 做独立 PostgreSQL 备份，保留最近 14 份本机日备份。
配置 `CLUB_DEPLOY_OFFSITE_DIR` 可将日备份写到维护者提供的异机挂载点，目的地未挂载时保留本机副本并记录失败。
异机保留策略由存储端管理。定期将副本恢复到隔离数据库并记录最近可恢复时间与恢复用时。

## 旧镜像自动回收（`club-image-prune.timer`）

生产机每天上海时间 **04:40** 执行 `/opt/club/scripts/prune-images.sh`，只处理
`ghcr.io/nhyzcms/club-management-website` 的 `sha-*` / `test-*` 标签：

- **永远保留**：任意容器（运行中或已退出）正在使用的镜像；
  `/opt/club/run` 与 `/opt/club-test/run` 里 `applied-release` / `pending-release` /
  `failed-release` 记录指向的 tag（当前、上一版、待发布、失败待排查）。
- **其余按创建时间保留**：`sha-*` 最近 3 个、`test-*` 最近 2 个（可用环境变量
  `CLUB_IMAGE_PRUNE_KEEP_SHA` / `CLUB_IMAGE_PRUNE_KEEP_TEST` 调整），其余删除。
- 其它仓库、`:latest`、无标签镜像不碰。

查看预览（不删除）：

```bash
sudo /opt/club/scripts/prune-images.sh --dry-run --verbose
```

手工立即执行 / 查看定时器：

```bash
sudo /opt/club/scripts/prune-images.sh
systemctl list-timers club-image-prune.timer
journalctl -u club-image-prune.service -n 50
```

> 为什么脚本要调用 `ctr -n moby images ls`：生产 Docker 26 使用 containerd image store，
> ``docker image ls`` 列不出 OCI index 镜像（但 `docker image inspect <tag>` 可用），
> 只靠 `docker image ls` 的清理会误以为没有旧镜像。脚本以 root 运行并合并 `ctr` 的标签清单；
> containerd 里的镜像用 `ctr -n moby images rm` 删除（`docker rmi` 会残留 ctr refs / snapshots），
> 普通 Docker 存储才回退到 `docker image rm`。

已部署主机补装/更新：

```bash
sudo install -m 755 scripts/prune-images.sh /opt/club/scripts/prune-images.sh
sudo install -m 644 deploy/systemd/club-image-prune.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now club-image-prune.timer
```

## 已知取舍

- **容器内以 root 运行**。与旧 systemd unit（`User=root`）一致，不是本次放宽；
  改成非 root 需要先统一 `data/`、`staticfiles/`、`run/` 的 uid，属于单独迁移。
- **切换有 5–15 秒不可用**。重建容器期间 nginx 会拿到 502。没有做蓝绿双容器，
  因为 1.87 GB 内存同时跑两份 Django 不划算。
- **`clubdeploy` 在 docker 组里，等价 root**。真正的约束是那条密钥被强制到
  `deploy-wrapper.sh`，只能执行 `stage` / `tick` / `status`。
- **旧的 `/opt/club` 源码树没删**。回滚要它。确认容器稳定运行一段时间后再单独清理。

## 点歌周报调度

镜像更新并完成迁移后，由维护者在部署机安装仓库中的周报单元。

```sh
sudo install -m 0644 deploy/systemd/club-songrequest-weekly.service /etc/systemd/system/
sudo install -m 0644 deploy/systemd/club-songrequest-weekly.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now club-songrequest-weekly.timer
sudo systemctl list-timers club-songrequest-weekly.timer
```

上海时间周一零点结束上一 ISO 周。调度每 15 分钟扫描积压周报，首次计划结算时间为周一 00:05。
站内通知与周报结算标记同事务提交；外发失败由消息队列按退避规则重试。
可用 `journalctl -u club-songrequest-weekly.service` 查看调度结果，用
`docker exec club-app /app/.venv/bin/python /app/manage.py songrequest_weekly --dry-run` 查看积压。
回滚到旧应用镜像前先执行 `sudo systemctl disable --now club-songrequest-weekly.timer`。

## 明信片照片清理调度

容器宿主安装脚本会安装照片清理单元。已有容器主机可在测试环境确认照片状态与留存策略后单独更新该单元。

```sh
sudo install -m 0644 deploy/systemd/club-postcard-gc.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now club-postcard-gc.timer
sudo systemctl list-timers club-postcard-gc.timer
```

使用 `journalctl -u club-postcard-gc.service` 查看清理结果。已有旧裸机版单元的主机会将其替换为容器版。

## 活动和点歌维护调度

容器配置启用 `CLUB_DOMAIN_MAINTENANCE_SCHEDULED` 时，读接口将到期状态推进、队列补充和审核超时回收交给 `club-domain-maintenance.timer`。更新宿主机 compose 文件时同时安装该单元，使用 `systemctl list-timers club-domain-maintenance.timer` 核对下次运行时间。
