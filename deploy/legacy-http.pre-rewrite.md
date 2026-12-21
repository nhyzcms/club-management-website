> **存档 · 不要当现状读。** 这是 2026-12-21 重写前的旧版运维文档，已被 [legacy-http.md](legacy-http.md) 取代；以下正文为原文，未作改动。

# legacy 只读入口（生产 80/443 / 测试 52603/52604）

旧浏览器只读版保留原有 `/legacy/` 入口，同时增加明文入口。IE1–4 访问 `/legacy/...`
会由应用中间件 302 到 `/legacy-retro/...`（表格布局的新前端，IE1–3 仍走 GBK）；
旧预览地址 `/legacy-new/...` 301 到 `/legacy-retro/...`。因此 nginx 除了既有
`/legacy/`，还必须代理 `/legacy-retro/` 与 `/legacy-new`，否则会落到末尾的
`location / { return 404; }` 或 SPA 兜底。

| 环境 | HTTPS（保留，页脚用这个） | HTTP（新增） |
| --- | --- | --- |
| 生产 | `https://8.153.145.175/legacy/` | `http://8.153.145.175/legacy/` |
| 测试 | `https://8.153.145.175:52603/legacy/` | `http://8.153.145.175:52604/legacy/`（仅手工/IE6 直连） |
| 新前端 | `https://8.153.145.175/legacy-retro/`（测试 `:52603`） | `http://8.153.145.175/legacy-retro/`（测试 `:52604`） |

主站不变：生产 `https://8.153.145.175/`，测试 `https://8.153.145.175:52603/`。
HTTP 只给 legacy 只读页，不是整站明文。测试的明文入口**不再出现在页面上**：生产 IP 带
HSTS，页脚挂 `http://…:52604/` 会被浏览器升级成 `https://…:52604/`，而 52604 只监听
明文 → 400（2026-12 线上实测）。

## 生产 nginx:80

80 现在承担两件事：给旧浏览器一个能打开的落地页，给现代浏览器 301 到 HTTPS。
**80 与 443 都要补 `/legacy-retro/`、`/legacy-new` 的代理；443 的 `/legacy/` 不要改成
301 到 HTTP（见下文）。**

先在 `http` 上下文（`conf.d/*.conf` 顶部即可）定义老浏览器判定。只认确定的旧 UA，
其余一律默认 0——现代浏览器、机器人、App 壳都必须继续走 HTTPS 301：

```nginx
map $http_user_agent $club_old_browser {
    default 0;
    "~*MSIE [1-8]\."    1;   # IE1–8
    "~*Trident/[4-7]\." 1;   # IE9/10/11 的兼容模式（能握手，但跑不了 ES2020）
    "~*Opera/[89]\."    1;
    "~*Firefox/3\."     1;
}
```

server 里 `/` 按 UA 分流；`/legacy/` 与 `/static/legacy/` 用 `^~` 前缀先命中，
老浏览器在去 legacy 的路上不会被这个 302 拦回来：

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

    # IE1–4 从 /legacy/ 302 到 /legacy-retro/，新前端必须能被代理到；
    # 用 ^~ 先于 location / 命中，老浏览器不会被 UA 分流拦到落地页。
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
    # 纯 HTML 属性/表格布局，不含 <style>）。
    # alias 指单个文件，gunicorn 挂了也能回；页面零外部请求，断网也能显示。
    # 不要继承上面的 charset utf-8；IE3 不认 UTF-8，必须让响应头/meta 用 GB2312。
    location = /old-browser/ {
        alias /opt/club/staticfiles/legacy/old-browser.html;
        default_type text/html;
        charset gb2312;
    }
    # 若 /old-browser/ 用 rewrite 落到静态路径，这个精确匹配也要保留 GB2312，
    # 否则会继承 server 级的 charset utf-8，IE3 仍会乱码。
    location = /static/legacy/old-browser.html {
        alias /opt/club/staticfiles/legacy/old-browser.html;
        default_type text/html;
        charset gb2312;
    }

    # 这两段照抄现有 443 server 的静态/媒体配置（生产是 nginx alias，
    # 不能 proxy 给 gunicorn，DEBUG=0 时应用不代静态文件）。
    location ^~ /static/legacy/ { alias /opt/club/staticfiles/legacy/; }
    location ^~ /media/         { alias /opt/club/data/media/; }

    location / {
        # 同一 URL 按 UA 给不同状态码，必须声明变体头：少了它，301 可能被
        # 缓存给所有 UA，现代浏览器也会被拖进落地页。
        add_header Vary User-Agent always;
        add_header Cache-Control "no-store" always;

        # if 里只放 return（nginx 官方认可的唯一安全用法），别写 proxy_pass。
        if ($club_old_browser) { return 302 /old-browser/; }
        return 301 https://$host$request_uri;
    }
}
```

为什么必须在 80 分流：IE6/7 连 TLS 1.2 都开不了——2026-12 实测 443 只收 TLS 1.2+
（强制 TLS 1.0/1.1 直接 `tlsv1 alert protocol version`），而 XP 最高只到 TLS 1.0，
握手阶段就被拒，服务器一个字节的 HTTP 都发不出去。所以「在 HTTPS 页面里给旧浏览器
提示再跳 legacy」对它们等于不存在。IE6 唯一能到的是明文 80（地址栏默认补 `http://`）。

IE6 的实际路径：输入 `8.153.145.175` → 80 → `302 /old-browser/` → 看说明 →
点「进入精简版」→ `/legacy/`，全程不碰 TLS。

生产 443 的 `location /legacy/` **不要**改成 301 到 HTTP：生产 IP 有 HSTS，
现代浏览器会 HTTP→HTTPS→301→HTTP 循环。HTTPS legacy 保留给现代浏览器，
IE6 直接走 80。

## 生产 nginx:443（现有 server 内补）

443 的 `/legacy/` 保持原样（不 301 到 HTTP），但 `/legacy-retro/`、`/legacy-new`
也要交给 gunicorn；否则 HTTPS 上的新前端和旧预览跳转会 404。在现有 443 server 中
补齐（proxy 头照抄相邻 `/legacy/` location）：

```nginx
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

52603 的 `location /` 已全量反代到 `127.0.0.1:18003`，不需要为新路径单独改；
52604 是独立明文端口，且末尾 `location / { return 404; }`，所以下面每个路径都必须
显式列出来：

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

测试的 Basic **保留**：52604 和应用层 `BasicAuthGateMiddleware` 共用同一组
`TEST_BASIC_AUTH_USER/PASSWORD`，legacy 页面、CSS、图片都会要求认证。
Basic 在 HTTP 下是明文凭据，只用于测试，验完轮换密码。

如果 52603 的 Basic 是 **nginx** 层而不是应用层，52604 的 server 里要写同一段
`auth_basic`；不要在本仓库中间件之外再叠一层。

## 防火墙

52604/TCP 要同时开：

- 阿里云安全组入方向；
- 主机 firewalld/ufw/iptables。

只开 52603 不够。学校网络如果只放行 80/443，52604 会被挡。

## 应用配置

`config/settings.py` 默认：

```python
LEGACY_HTTP_PRODUCTION_URL = "http://8.153.145.175/legacy/"
LEGACY_HTTP_TEST_URL = "http://8.153.145.175:52604/legacy/"
```

也可以用同名环境变量覆盖。legacy 只在 `request.is_secure()` 为 False 时用它替换
「返回生产」和页脚测试入口；HTTPS 页面继续用 `PRODUCTION_URL` 与 `TEST_ENV_URL`。

测试页脚按当前请求协议切换：HTTPS 页面给 `https://8.153.145.175:52603/legacy/`，
明文页面给 `http://8.153.145.175:52604/legacy/`（可用 `LEGACY_HTTP_TEST_URL` 覆盖）。
原因见下面 HSTS 第三条。`ALLOWED_HOSTS` 不用加新域名，Host 仍是 `8.153.145.175`。

## HSTS

生产 443 仍然发 `Strict-Transport-Security: max-age=31536000`。后果：

- IE6 不支持 HSTS，访问 `http://8.153.145.175/legacy/` 真的走 80。
- 访问过生产 HTTPS 的现代浏览器会把 `http://8.153.145.175/legacy/`
  升级到 HTTPS；因为 HTTPS legacy 保留，页面仍能打开。
- 同一 IP 的 `http://8.153.145.175:52604/legacy/` 带同样的 HSTS，现代浏览器会把它
  升级成 `https://…:52604`，而那个 vhost 只监听明文 → **400**。所以 HTTPS 页面的
  页脚给 52603，明文页面才给 52604；IE6/7 不认 HSTS，明文入口对它们有效。

## 自检

```bash
curl -I http://8.153.145.175/legacy/          # 200
curl -I http://8.153.145.175:52604/legacy/    # 401（Basic），仅手工/IE6 入口
curl -I https://8.153.145.175/legacy/         # 200
curl -I https://8.153.145.175:52603/legacy/   # 200，无 401
curl -I http://8.153.145.175:52604/admin/     # 404
curl -I http://8.153.145.175/legacy-retro/     # 200
curl -I http://8.153.145.175/legacy-new/       # 301 → /legacy-retro/
curl -I http://8.153.145.175/legacy-retro      # 301 → /legacy-retro/
curl -I -A "Mozilla/4.0 (compatible; MSIE 4.01; Windows 95)" http://8.153.145.175/legacy/  # 302 → /legacy-retro/

# 80 的 UA 分流（2026-12）
curl -I http://8.153.145.175/                 # 301 → https，且带 Vary: User-Agent
curl -I -A "Mozilla/2.0 (compatible; MSIE 1.0; Windows 95)" http://8.153.145.175/   # 302 → /old-browser/
curl -I -A "Mozilla/4.0 (compatible; MSIE 6.0; Windows NT 5.1)" http://8.153.145.175/   # 302 → /old-browser/
curl -I http://8.153.145.175/old-browser/     # 200 text/html
curl -I -A "Mozilla/4.0 (compatible; MSIE 6.0; Windows NT 5.1)" http://8.153.145.175/legacy/  # 200（不在 302 名单里）
```

生产 80 的静态/媒体路径按现有 443 配置为准；上面两个 alias 是占位注释，部署时不要
直接照抄未经核对的路径。
