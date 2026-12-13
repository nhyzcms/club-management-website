# test 环境（测试服务器）

一条独立的长期分支 `test-env` 维护的测试栈：**应用 + PostgreSQL 在容器里**，Redis 复用
宿主机实例（DB 1，与生产的 DB 0 隔离），Django 以 `DEBUG=1` 运行，整站套一层 HTTP Basic 登录。
容器只绑 `127.0.0.1:18003`；公网入口是**宿主 nginx** 在 `52603` 上做的 TLS 终结
（复用生产那张 IP 证书，配置见 `deploy/test/nginx.conf`）。

用于在合并进 `main` 之前点真实页面、看真实报错。`develop` 每次前进，CI 会自动把
`test-env` 更新并部署到这套环境（`.github/workflows/test-env.yml`）。

## 访问

- 地址：<https://8.153.145.175:52603/>
- 账号密码：服务器 `/opt/club-test/.env` 里的 `TEST_BASIC_AUTH_USER` / `TEST_BASIC_AUTH_PASSWORD`
- 探活：<https://8.153.145.175:52603/healthz/>（豁免 Basic，只回 `{"status": "ok"}`；
  部署脚本探的是宿主 `http://127.0.0.1:18003/healthz/`，不经过 nginx）
- 环境提示：页面顶部常驻 **TEST 横幅**（compose 里 `SITE_ENV=test`，由 `/version/`
  的 `environment` 字段驱动）；生产站页脚有「测试环境」入口

> `DEBUG=1` 的错误页会带 traceback、局部变量与 settings 片段。Basic 认证只负责
> 「谁能看」；传输层由 nginx 的 TLS 保护（与生产同一张 IP 证书），但页面里仍是测试数据，
> 别填真实敏感数据，凭据也要定期换。
>
> 52603 上不再有明文 HTTP：老的 `http://…:52603` 书签会直接连不上，入口一律用 https。

## 结构

```
develop ──push──► Actions「Test Env」
                   │ 1. merge develop → test-env（长期分支）并 push
                   │ 2. 构建镜像 :test-<sha12> + :test
                   │ 3. ssh sync  ← deploy/test/docker-compose.yml + scripts/
                   │ 4. ssh deploy test-<sha12>
                   ▼
             /opt/club-test（服务器）
               ├── docker-compose.yml   ← CI 覆盖
               ├── .env                 ← 服务器上生成，唯一真源
               ├── data/                ← media / private_media
               ├── staticfiles/         ← collectstatic 输出
               ├── pgdata/              ← PostgreSQL 数据
               └── scripts/{deploy.sh,deploy-wrapper.sh,sync.sh}
```

`deploy/test/nginx.conf` **不在**同步包里（`sync.sh` 的白名单只收 compose 与脚本）：它要落到
`/etc/nginx/conf.d/club-test.conf`，属于 root 的手工步，见下面「nginx（52603 TLS）」。改它时要
「改仓库 + 服务器上重新 install + reload」两件事一起做，否则线上会悄悄漂移。

`test-env` 分支只放这套环境的东西（`deploy/test/`），业务代码一律从 `develop` 合并进来。
**不要直接往 `test-env` 提交功能代码**；改了 `deploy/test/` 以外的文件，下次同步会与 develop 冲突。

## 与生产的隔离面

| 资源 | 生产 | test |
|---|---|---|
| compose project | `club` | `club-test` |
| 应用 | `club-app`（host 网络，nginx 反代 unix socket） | `club-test-web`（bridge，绑 `127.0.0.1:18003`） |
| 数据库 | 宿主机 PG `club`（经 pgbouncer 6432） | 容器内 PG `club_test`（直连 5432） |
| Redis | 宿主机 `127.0.0.1:6379/0` | 宿主机同一实例 `host.docker.internal:6379/1`（DB 1） |
| 媒体 / 静态 | `/opt/club/*` | `/opt/club-test/*` |
| nginx | 有（443，unix socket） | 有（52603 TLS → `127.0.0.1:18003`，复用生产证书；静态仍由 Django 在 DEBUG 下自己服务） |
| 访问控制 | 无（公网站点） | HTTP Basic（应用层中间件） |

停掉、重建、删掉 `/opt/club-test` 都不会碰到生产。

## 服务器运维

```bash
# 状态（当前 last-good / 容器 / 探活）
sudo -u clubdeploy /opt/club-test/scripts/deploy.sh status

# 跟日志
sudo -u clubdeploy /opt/club-test/scripts/deploy.sh logs

# 手动部署某个 tag（通常只有排查时用）
sudo -u clubdeploy /opt/club-test/scripts/deploy.sh deploy test-<sha12>

# 停栈（数据保留）
sudo -u clubdeploy /opt/club-test/scripts/deploy.sh down
```

部署失败会自动回滚到 `/opt/club-test/.last-good` 里的上一版，并把 web 日志尾部打到输出。

## nginx（52603 TLS）

52603 上的 TLS 由宿主 nginx 终结，server 块的真源是 `deploy/test/nginx.conf`。它不随 CI 同步，
改完要在服务器上手工落一次（root）：

```bash
# 安装 / 更新（先备份旧文件，nginx -t 不过就别 reload）
sudo cp /etc/nginx/conf.d/club-test.conf /etc/nginx/conf.d/club-test.conf.bak.$(date +%Y%m%d-%H%M%S) 2>/dev/null || true
sudo install -m 644 nginx.conf /etc/nginx/conf.d/club-test.conf
sudo ./check-nginx.sh /etc/nginx/conf.d/club-test.conf   # 静态校验：Host 带端口等
sudo nginx -t && sudo systemctl reload nginx

# 看 52603 实际在说什么协议、证书是哪张
curl -sI https://127.0.0.1:52603/healthz/ -k | head -3
echo | openssl s_client -connect 127.0.0.1:52603 2>/dev/null | openssl x509 -noout -dates -ext subjectAltName
```

**顺序有讲究**：52603 同一时刻只能有一个监听者。容器还在占 52603 时 reload 会报
`address already in use`，所以要先让新 compose（绑 `127.0.0.1:18003`）部署上去，再 reload。

**Host 必须带端口**（2026-12-13 事故）：server 块里必须是
`proxy_set_header Host $http_host;`，不能是 `$host`。`$host` 会丢掉 `:52603`，而 Django 4+ 的
CSRF Origin 校验拿浏览器 `Origin` 和「scheme + `request.get_host()`」做**精确字符串比对**，
少一个端口就是 403。生产在 443 默认端口，所以同一行在生产看不出问题、在 test 全站写操作瘫痪。

| 现象 | 真因 |
|---|---|
| 登录提示失败 / 一直登录不上 | POST 被 CSRF 403 |
| 点「退出登录」毫无反应（刷新后仍是登录态） | 退出是 POST，403 被前端吞掉 |
| 保存活动配置、AI 配置报「您没有权限执行此操作」 | 403 被前端统一映射成权限文案，超管也会中招 |
| 服务端日志 `Origin checking failed - https://…:52603 does not match any trusted origins` | 就是这一行 |

自检：`sudo ./check-nginx.sh /etc/nginx/conf.d/club-test.conf`；线上复验（应返回 401 而不是 403）：

```bash
curl -sk -o /dev/null -w '%{http_code}\n' -H 'Origin: https://8.153.145.175:52603' \
  -H 'Content-Type: application/json' -d '{}' https://8.153.145.175:52603/auth/login/
```

**回滚**：`sudo rm /etc/nginx/conf.d/club-test.conf && sudo nginx -t && sudo systemctl reload nginx`，
再把 compose 的 `ports` 改回 `0.0.0.0:52603:8000` 重新 deploy；没有任何数据动作。

## 首次搭建（已经做过一次，重建时照此执行）

1. **建长期分支**（从 develop 切，只加 `deploy/test/`）：

   ```bash
   git fetch origin develop
   git checkout -b test-env origin/develop
   mkdir -p deploy/test/scripts
   # 放入本目录的 docker-compose.yml / docker-compose.debug.yml / .env.example /
   # README.md 与 scripts/*.sh
   git add deploy/test && git commit -m "chore(test): test 环境容器化与自动部署" && git push -u origin test-env
   ```

2. **服务器目录与配置**：

   ```bash
   sudo mkdir -p /opt/club-test/{data,staticfiles,pgdata,scripts}
   sudo chown -R clubdeploy:clubdeploy /opt/club-test
   # CI 的 sync 会覆盖 compose 与 scripts/，所以这两个位置必须让 clubdeploy 可写；
   # data / staticfiles / pgdata 保持 root（应用容器以 root 写，pgdata 归 uid 70）。
   sudo chown root:root /opt/club-test/data /opt/club-test/staticfiles /opt/club-test/pgdata
   sudo chown -R 70:70 /opt/club-test/pgdata
   # .env 由 clubdeploy 持有，600；模板见 deploy/test/.env.example
   sudo -u clubdeploy install -m 600 /dev/null /opt/club-test/.env
   sudo -u clubdeploy vim /opt/club-test/.env      # 填 SECRET_KEY / DB_PASSWORD / Basic 凭据
   sudo install -m 755 deploy/test/scripts/*.sh /opt/club-test/scripts/
   sudo chown clubdeploy:clubdeploy /opt/club-test/scripts/*.sh
   # 52603 的 TLS 终结（root 手工；真源是 deploy/test/nginx.conf，不随 CI 同步）
   sudo install -m 644 deploy/test/nginx.conf /etc/nginx/conf.d/club-test.conf
   sudo nginx -t && sudo systemctl reload nginx
   ```

3. **受限 SSH key**（CI 用，与生产 key 分开）：

   ```bash
   ssh-keygen -t ed25519 -N '' -C 'gha-test-env' -f ~/.ssh/club_test_env
   # 公钥写进 clubdeploy 的 authorized_keys，强制走 wrapper：
   echo 'restrict,command="/opt/club-test/scripts/deploy-wrapper.sh" '"$(cat ~/.ssh/club_test_env.pub)" \
     | sudo tee -a /home/clubdeploy/.ssh/authorized_keys
   ```

4. **仓库 secrets / 变量**：

   ```bash
   gh secret set TEST_SSH_KEY        < ~/.ssh/club_test_env
   gh secret set TEST_SSH_HOST       --body 8.153.145.175
   gh secret set TEST_SSH_PORT       --body 22
   gh secret set TEST_SSH_USER       --body clubdeploy
   gh secret set TEST_SSH_KNOWN_HOSTS --body "$(ssh-keyscan -p 22 8.153.145.175 2>/dev/null)"
   gh variable set TEST_ENV_ENABLED --body true    # 最后一步：打开自动部署
   ```

5. **停掉旧的 nginx 测试站点**（旧配置监听 127.0.0.1:8080 并反代到 18080，已废弃；
   新版不经过 nginx，摘掉它避免端口与维护状态混淆）：

   ```bash
   sudo rm /etc/nginx/conf.d/club-test.conf
   sudo nginx -t && sudo systemctl reload nginx
   ```

6. **确认安全组放行 52603**（阿里云控制台；已放行则跳过）。

## 冲突处理

自动合并失败时 job 会红，并自动开一个「test-env 同步 develop 冲突」issue。本地解决：

```bash
git fetch origin
git checkout -B test-env origin/test-env
git merge origin/develop
# deploy/test/ 的冲突以 test-env 侧为准；其他路径按正常 Git Flow 解决
git push origin test-env
```

推完到 Actions 手动跑一次 `Test Env`，或等下一次 `develop` 推送。

## 调试包

`Release` workflow 会把「源码 + 便携 compose」打成 `club-<version>-debug.tar.gz`
挂到对应 Release。解压后：

```bash
cp deploy/test/.env.example .env    # 改 SECRET_KEY / DB_PASSWORD / Basic 凭据
# --env-file 不能省：compose 默认只在 deploy/test/ 找 .env，变量插值会失败（实测）。
docker compose --env-file .env -f deploy/test/docker-compose.debug.yml run --rm web migrate
docker compose --env-file .env -f deploy/test/docker-compose.debug.yml run --rm web collectstatic
docker compose --env-file .env -f deploy/test/docker-compose.debug.yml up -d --build
# http://127.0.0.1:52603/
```

数据落在解压目录的 `data/`、`staticfiles/`、`pgdata/`。`docker-compose.yml`（不带 `.debug`）
是服务器用的：镜像走 GHCR、路径固定在 `/opt/club-test`，不要拿它在本机跑。

## 已知取舍

- **PG / web 在容器里，Redis 用宿主机那一份**：省掉一份常驻 redis 容器内存。
  两边 `REDIS_URL` 只靠 DB 号分开（生产 DB 0 / test DB 1）：settings 里 cache 的
  `KEY_PREFIX` 与 channels 的 `prefix` 都是写死的 `club`，共用 DB 会互相覆盖。
  宿主机 `/etc/redis.conf` 必须 `bind 127.0.0.1 172.17.0.1`——容器经
  `host.docker.internal`（docker0 网关）访问；只 bind `127.0.0.1` 时容器连不上。
  测试负载不大（web 450m + PG 320m，Redis 与生产共用 128m maxmemory），不会把生产挤到 OOM；
  真压测请另找机器。
- **镜像来自 Docker Hub 的 DaoCloud 镜像站**（`docker.m.daocloud.io/library/...`）：
  本机到 Docker Hub 直连 12s 超时，实测该镜像站可拉。镜像站失效时改 compose 里的两行即可。
- **`restart: unless-stopped`**：机器重启后 test 环境会自己起来。它现在跟的是 develop，
  不再是「一份旧提交」，所以自动拉起是合理的。
- **SQLite 不再是选项**：`.env` 里 `DB_ENGINE=postgresql` 指向容器内 PG；本地想用 SQLite
  就直接跑 `manage.py runserver`，不要用这套 compose。
