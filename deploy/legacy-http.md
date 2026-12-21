# legacy 明文入口运维（生产 80 / 测试 52604）

> 状态：线上在跑。本文写「现在怎么配、为什么这么配、怎么验」。带日期的排查经过在 [legacy-http.pre-rewrite.md](legacy-http.pre-rewrite.md)（旧文备份，只作史料）。
>
> 线上实际配置以服务器上的 nginx 为准；下面的片段是当前生效的结构，部署或迁移时逐段对照，不要凭空重写。

## 入口对照

| 环境 | HTTPS（保留，HTTPS 页脚用） | HTTP |
| --- | --- | --- |
| 生产 legacy | `https://8.153.145.175/legacy/` | `http://8.153.145.175/legacy/` |
| 测试 legacy | `https://8.153.145.175:52603/legacy/` | `http://8.153.145.175:52604/legacy/` |
| 生产 retro | `https://8.153.145.175/legacy-retro/` | `http://8.153.145.175/legacy-retro/` |
| 测试 retro | `https://8.153.145.175:52603/legacy-retro/` | `http://8.153.145.175:52604/legacy-retro/` |

- 主站不变：生产 `https://8.153.145.175/`，测试 `https://8.153.145.175:52603/`。
- HTTPS 443 与明文 80 双入口并存；**HTTP 只给 legacy 只读页（含 retro 前端）**，不是整站明文。`/legacy-retro/` 是任意浏览器可访问的隐藏入口，不设访问限制。
- **IE1–4 访问 `/legacy/…` 会被应用中间件 302 到 `/legacy-retro/…`（保留子路径与查询串）；`/legacy-new/…` 是旧预览地址，301 到 `/legacy-retro/…`。** nginx 不能只代理 `/legacy/`：**80 和 443 都要把 `/legacy-retro/` 与 `/legacy-new` 代理给应用**，否则会落进 `location /` 的 404 或 SPA 兜底。
- 80 按 UA 分流到 `/old-browser/` 落地页的规则（MSIE 1–8、Trident 4–7、Opera 8–9、Firefox 3）见 `legacy/README.md`；`/legacy/`、`/legacy-retro/`、`/legacy-new`、`/static/legacy/` 等路径在 80 上直接用 `^~` 前缀命中，不再被 `/` 的 302 拦走。
- 测试的明文入口不出现在页面上：生产 IP 带 HSTS，页脚若挂 `http://…:52604/` 会被现代浏览器升级到 `https://…:52604/`，而 52604 只监听明文 → 400。

## 生产 nginx:80

80 承担两件事：给旧浏览器一个能打开的落地页（`/old-browser/`），其余走 HTTPS。**80 与 443 都要补 `/legacy-retro/`、`/legacy-new` 的代理**（见本节 `location` 与「生产 nginx:443」）；443 的 `/legacy/` 保持原样，不要改成 301 到 HTTP（原因见下）。

先在 `http` 上下文（`conf.d/*.conf` 顶部即可）定义老浏览器判定。只认确定的旧 UA，其余默认 0——现代浏览器、机器人、App 壳都继续走 HTTPS 301：

```nginx
map $http_user_agent $club_old_browser {
    default 0;
    "~*MSIE [1-8]\."    1;   # IE1–8
    "~*Trident/[4-7]\." 1;   # IE9/10/11 的兼容模式（能握手，但跑不了 ES2020）
    "~*Opera/[89]\."    1;
    "~*Firefox/3\."     1;
}
```

```nginx
server {
    listen 80 default_server;
    server_name 8.153.145.175;
    charset utf-8;

    # 少了斜杠也要进 legacy，否则会落进 SPA 兜底。
    location = /legacy { return 301 /legacy/; }

    location ^~ /legacy/ {
        proxy_pass http://unix:/opt/club/run/gunicorn.sock;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }

    # IE1–4 从 /legacy/ 302 到 /legacy-retro/，新前端必须也能被代理到。
    # ^~ 先于 location / 命中，老浏览器不会被 UA 分流拦到落地页。
    location = /legacy-retro { return 301 /legacy-retro/; }
    location ^~ /legacy-retro/ {
        proxy_pass http://unix:/opt/club/run/gunicorn.sock;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
    # /legacy-new 与 /legacy-new/... 由应用 301 到 /legacy-retro/，保留子路径与查询串。
    location ^~ /legacy-new {
        proxy_pass http://unix:/opt/club/run/gunicorn.sock;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }

    # 老浏览器落地页：static/legacy/old-browser.html 的 collectstatic 产物（GBK/GB2312，
    # 纯 HTML 属性/表格布局，不含 <style>）。alias 指单个文件，gunicorn 挂了也能回；
    # 不要继承 server 级的 charset utf-8；IE3 不认 UTF-8，响应头/meta 都要 GB2312。
    location = /old-browser/ {
        alias /opt/club/staticfiles/legacy/old-browser.html;
        default_type text/html;
        charset gb2312;
    }
    # 若 /old-browser/ 用 rewrite 落到静态路径，这个精确匹配也要保留 GB2312。
    location = /static/legacy/old-browser.html {
        alias /opt/club/staticfiles/legacy/old-browser.html;
        default_type text/html;
        charset gb2312;
    }

    # 与现有 443 server 的静态/媒体配置一致（nginx alias；DEBUG=0 时应用不代静态文件）。
    location ^~ /static/legacy/ { alias /opt/club/staticfiles/legacy/; }
    location ^~ /media/         { alias /opt/club/data/media/; }

    location / {
        # 同一 URL 按 UA 给不同状态码，必须声明变体头：少了它，301 可能被缓存给
        # 所有 UA，现代浏览器也会被拖进落地页。
        add_header Vary User-Agent always;
        add_header Cache-Control "no-store" always;

        # if 里只放 return（nginx 官方认可的唯一安全用法），别写 proxy_pass。
        if ($club_old_browser) { return 302 /old-browser/; }
        return 301 https://$host$request_uri;
    }
}
```

**为什么必须在 80 分流**：443 只收 TLS 1.2+（强制 TLS 1.0/1.1 会 `tlsv1 alert protocol version`），而 XP 上的 IE6/7 最高只到 TLS 1.0，握手阶段就被拒，服务器一个字节的 HTTP 都发不出去。所以「在 HTTPS 页面里提示旧浏览器再跳 legacy」对它们等于不存在——它们只能走明文 80。

IE6 的实际路径：输入 `8.153.145.175` → 80 → `302 /old-browser/` → 看说明 → 点「进入精简版」→ `/legacy/`，全程不碰 TLS。IE1–4 到 `/legacy/…` 后由应用中间件 302 去 `/legacy-retro/…`。

**不要**把生产 443 的 `location /legacy/` 改成 301 到 HTTP：生产 IP 有 HSTS，现代浏览器会 HTTP→HTTPS→301→HTTP 循环。HTTPS legacy 保留给现代浏览器，IE6 直接走 80。

## 生产 nginx:443（现有 server 内补）

443 的 `/legacy/` 保持原样，但现有 443 server 里也要补 retro 与新前端地址的代理（同样 `^~` 先于 SPA 的 `location /`）：

```nginx
    # /legacy-retro/ 是 IE1–4 被中间件 302 之后的真实落点，必须走应用。
    location = /legacy-retro { return 301 /legacy-retro/; }
    location ^~ /legacy-retro/ {
        proxy_pass http://unix:/opt/club/run/gunicorn.sock;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
    location ^~ /legacy-new {
        proxy_pass http://unix:/opt/club/run/gunicorn.sock;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
```

## 测试 nginx:52604

52603 的 `location /` 已全量反代到 `127.0.0.1:18003`，不需要为新路径单独改。52604 是独立明文端口，且末尾 `location / { return 404; }`，所以下面每个路径都必须显式列出来——包括 retro 与 `/legacy-new` 的代理（不能只代理 `/legacy/`）：

```nginx
server {
    listen 52604;
    server_name _;

    location = /legacy { return 301 /legacy/; }

    location ^~ /legacy/ {
        proxy_pass http://127.0.0.1:18003;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }

    location = /legacy-retro { return 301 /legacy-retro/; }

    location ^~ /legacy-retro/ {
        proxy_pass http://127.0.0.1:18003;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }

    location ^~ /legacy-new {
        proxy_pass http://127.0.0.1:18003;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }

    # 测试是 DEBUG=1，Django 自己服务静态/媒体。
    location ^~ /static/legacy/ { proxy_pass http://127.0.0.1:18003; }
    location ^~ /media/         { proxy_pass http://127.0.0.1:18003; }

    location / { return 404; }
}
```

测试的 Basic 认证保留：52604 和应用层 `BasicAuthGateMiddleware` 共用同一组 `TEST_BASIC_AUTH_USER/PASSWORD`，legacy 页面、CSS、图片都会要求认证。Basic 在 HTTP 下是明文凭据，只用于测试，验完轮换密码。若 52603 的 Basic 是在 nginx 层而不是应用层，52604 的 server 里要补同一段 `auth_basic`。

防火墙：52604/TCP 要同时放行阿里云安全组入方向与主机 firewalld/ufw/iptables；只开 52603 不够。学校网络如果只放行 80/443，52604 会被挡。

## 应用配置

`config/settings.py` 默认：

```python
LEGACY_HTTP_PRODUCTION_URL = "http://8.153.145.175/legacy/"
LEGACY_HTTP_TEST_URL = "http://8.153.145.175:52604/legacy/"
```

可用同名环境变量覆盖。legacy 只在 `request.is_secure()` 为 False 时用它替换「返回生产」和页脚测试入口；HTTPS 页面继续用 `PRODUCTION_URL` 与 `TEST_ENV_URL`。测试页脚按请求协议切换：HTTPS 页给 `https://8.153.145.175:52603/legacy/`，明文页给 `http://8.153.145.175:52604/legacy/`。`ALLOWED_HOSTS` 不用加新域名，Host 仍是 `8.153.145.175`。

## HSTS 的三个后果

生产 443 发 `Strict-Transport-Security: max-age=31536000`。

- IE6 不支持 HSTS，访问 `http://8.153.145.175/legacy/` 真的走 80。
- 访问过生产 HTTPS 的现代浏览器会把 `http://8.153.145.175/legacy/` 升级到 HTTPS；因为 HTTPS legacy 保留，页面仍能打开。
- 同一 IP 的 `http://8.153.145.175:52604/legacy/` 同样被升级成 `https://…:52604/`，而那个 vhost 只监听明文 → **400**。所以 HTTPS 页面的页脚给 52603，明文页面才给 52604；IE6/7 不认 HSTS，明文入口对它们有效。

## 自检

```bash
curl -I http://8.153.145.175/legacy/          # 200
curl -I http://8.153.145.175:52604/legacy/    # 401（Basic），仅手工/IE6 入口
curl -I http://8.153.145.175:52604/legacy-retro/  # 401（Basic）
curl -I https://8.153.145.175/legacy/         # 200
curl -I https://8.153.145.175:52603/legacy/   # 200，无 401
curl -I https://8.153.145.175/legacy-retro/   # 200
curl -I https://8.153.145.175:52603/legacy-retro/  # 200
curl -I http://8.153.145.175:52604/admin/     # 404

# 80 的 UA 分流
curl -I http://8.153.145.175/                 # 301 → https，且带 Vary: User-Agent
curl -I -A "Mozilla/2.0 (compatible; MSIE 1.0; Windows 95)" http://8.153.145.175/   # 302 → /old-browser/
curl -I -A "Mozilla/4.0 (compatible; MSIE 6.0; Windows NT 5.1)" http://8.153.145.175/   # 302 → /old-browser/
curl -I http://8.153.145.175/old-browser/     # 200 text/html
curl -I -A "Mozilla/4.0 (compatible; MSIE 6.0; Windows NT 5.1)" http://8.153.145.175/legacy/  # 200（不在 302 名单里）

# retro / 旧预览地址（HTTPS 与明文 80 都要通）
curl -I http://8.153.145.175/legacy-retro/    # 200
curl -I http://8.153.145.175/legacy-retro     # 301 → /legacy-retro/
curl -I http://8.153.145.175/legacy-new/      # 301 → /legacy-retro/
curl -I https://8.153.145.175/legacy-new/     # 301 → /legacy-retro/
curl -I -A "Mozilla/4.0 (compatible; MSIE 4.01; Windows 95)" http://8.153.145.175/legacy/  # 302 → /legacy-retro/
```

## 改配置时别踩的坑

- `/legacy`（无尾斜杠）在 80 与 52604 上都单独 301 到 `/legacy/`；缺这条会落进 `location /` 的 SPA/404 分支。应用侧 `config/urls.py` 也有同名 301，`accounts/middleware.py` 的 `is_legacy_readonly_path()` 认 `/legacy`、`/legacy-retro`、`/legacy-new` 及子路径，加减入口名要同步。
- 生产 80 的静态/媒体 alias 要与现有 443 配置一致，部署前对照线上 443 的 `location` 段，不要硬编码未经核对的路径。
- 52604 的 `location /` 一律 404，只有 `/legacy/…`、`/legacy-retro/…`、`/legacy-new`、`/static/legacy/…`、`/media/…` 可达；不要把整站反代过去。**漏了 `/legacy-retro/` 或 `/legacy-new` 的代理，IE1–4 从 `/legacy/` 被 302 过去就是 404。**
- 改了 `LEGACY_HTTP_*` 或 nginx 的 `Vary` 头后，用上表的 `curl -I` 逐条复验（尤其 301 的 `Vary: User-Agent`）。
