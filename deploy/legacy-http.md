# legacy 明文入口（生产 80 / 测试 52604）

旧浏览器只读版（`/legacy/`）保留原有 HTTPS 地址，同时增加明文入口：

| 环境 | HTTPS（保留） | HTTP（新增） |
| --- | --- | --- |
| 生产 | `https://8.153.145.175/legacy/` | `http://8.153.145.175/legacy/` |
| 测试 | `https://8.153.145.175:52603/legacy/` | `http://8.153.145.175:52604/legacy/` |

主站不变：生产 `https://8.153.145.175/`，测试 `https://8.153.145.175:52603/`。
HTTP 只给 legacy 只读页，不是整站明文。

## 生产 nginx:80

现有 80 的默认 server 通常是 `return 301 https://...`。要把这个 301 收进
`location /`，否则 server 级 return 会抢在 location 之前，`/legacy/` 到不了应用。

```nginx
server {
    listen 80 default_server;
    server_name 8.153.145.175;

    # 少了斜杠也要进 legacy，否则会落进 SPA 兜底。
    location = /legacy { return 301 /legacy/; }

    location ^~ /legacy/ {
        proxy_pass http://unix:/opt/club/run/gunicorn.sock;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }

    # 这两段照抄现有 443 server 的静态/媒体配置（生产是 nginx alias，
    # 不能 proxy 给 gunicorn，DEBUG=0 时应用不代静态文件）。
    # location ^~ /static/legacy/ { alias /opt/club/staticfiles/legacy/; }
    # location ^~ /media/         { alias /opt/club/data/media/; }

    location / { return 301 https://$host$request_uri; }
}
```

生产 443 的 `location /legacy/` **不要**改成 301 到 HTTP：生产 IP 有 HSTS，
现代浏览器会 HTTP→HTTPS→301→HTTP 循环。HTTPS legacy 保留给现代浏览器，
IE6 直接走 80。

## 测试 nginx:52604

52603 的 TLS 配置不动；52604 是独立明文端口：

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

也可以用同名环境变量覆盖。legacy 只在 `request.is_secure()` 为 False 时使用这两个
HTTP 地址；HTTPS 页面继续用 `PRODUCTION_URL` / `TEST_ENV_URL`。
`ALLOWED_HOSTS` 不用加新域名，Host 仍是 `8.153.145.175`。

## HSTS

生产 443 仍然发 `Strict-Transport-Security: max-age=31536000`。后果：

- IE6 不支持 HSTS，访问 `http://8.153.145.175/legacy/` 真的走 80。
- 访问过生产 HTTPS 的现代浏览器会把 `http://8.153.145.175/legacy/`
  升级到 HTTPS；因为 HTTPS legacy 保留，页面仍能打开。
- 同一 IP 的 `http://8.153.145.175:52604/legacy/` 也带这个 Host 的 HSTS，
  现代浏览器可能升级成 `https://...:52604` 而失败；现代用户用 52603，IE6 用 52604。

## 自检

```bash
curl -I http://8.153.145.175/legacy/          # 200
curl -I http://8.153.145.175:52604/legacy/    # 200，无 401
curl -I https://8.153.145.175/legacy/         # 200
curl -I https://8.153.145.175:52603/legacy/   # 200，无 401
curl -I http://8.153.145.175:52604/admin/     # 404
```

生产 80 的静态/媒体路径按现有 443 配置为准；上面两个 alias 是占位注释，部署时不要
直接照抄未经核对的路径。
