# 账号与认证 API

账号体系：注册 / 登录 / 登出 / 会话记录、认证通道（邮箱、实名认证、后台委任、认证码）、密码重置、资料与头像、能力投影（`can_*`）、用户检索，以及实名认证审核队列与待办收件箱；2026-10 起新增**账号安全中心**（登录方式 / 设备 / 登录记录 / 滚动密钥 / 恢复代码）与**陌生设备登录挑战**。端点全部由 `accounts/urls.py` 暴露（前缀 `/auth/`，其中 `identity-reviews`、`password-reset-requests` 由 `DefaultRouter` 注册）。

> 全局约定（认证 / 错误 / 分页 / CSRF）见 [API 总览](README.md)。相关设计记录：[ADR-0005](../adr/0005-access-control-principle.md)、[ADR-0006](../adr/0006-verification-model.md)、[ADR-0008](../adr/0008-list-pagination.md)、[ADR-0010](../adr/0010-runtime-site-policy.md)、[ADR-0013](../adr/0013-appointment-verification-channel.md)、[ADR-0023](../adr/0023-email-domain-allowlist.md)、[ADR-0025](../adr/0025-member-identity.md)、[ADR-0026](../adr/0026-stepup-verification.md)、[ADR-0028](../adr/0028-multi-device-login.md)、[ADR-0029](../adr/0029-account-security-center.md)

## 模块约定

- **路径前缀**：`config/urls.py` 把本 app 挂在 `/auth/`，故端点形如 `/auth/login/`。
- **认证口径**（本文件「认证」列）：公开 = 匿名可用；登录 = 仅要求已登录；已认证 = 登录且 `is_verified`（任一认证通道 `approved` 且未过期，[ADR-0006](../adr/0006-verification-model.md)）。
- **未登录行为分两类**：`@login_required` 的函数视图未登录时 302 重定向到 `/login/`；DRF 端点（`identity-reviews`、`inbox`）会话认证无跳转，未登录 / 无权限均返回 403 JSON（`{"detail": …}`）。
- **错误体形状**：函数视图为 `{"error": "…"}`（多条校验错误时 `error` 为字符串数组）；DRF 端点为 `{"detail": "…"}`。部分错误带 `reason` 供前端分支：`account_disabled` / `login_protection` / `login_throttled` / `registration_closed` / `verification_closed` / `email_domain_not_allowed` / `account_expired_unverified` / `step_up_required` / `account_exists` / `account_deleted` / `password_change_required` / `request_pending` / `account_not_found` / `account_ambiguous`。
- **Session + CSRF**：登录态走 Django Session cookie；非 GET 请求须带 `X-CSRFToken`（可先 `GET /auth/csrf/` 取 cookie）。
- **多端登录与下线**（`accounts.middleware.MultiDeviceSessionMiddleware`，[ADR-0028](../adr/0028-multi-device-login.md)）：同一账号最多 **3 台设备**同时保持登录态（全局名额，网页 / 手机浏览器 / App 各一台）。名额满时新登录自动顶掉「最久未活动」的那台；被下线设备的下一次请求返回 401 `{"detail": …, "reason": "session_superseded", "revoked_reason": "limit|manual|replaced|security", "takeover": {"device_name": …, "device_type": …, "ip": …, "time": …}}`（浏览器导航 Accept 含 `text/html` 时改返 401 HTML 下线页）。下线 / 踢出途径见「登录设备」。
- **登录保护与限流**：10 分钟窗口内同一账号最多 5 次成功登录（三端依次登录不受影响），超出 → 409 `login_protection` + `retry_after`；登录失败按 IP（`login_per_ip_per_hour`）与按用户名 / 邮箱（`login_per_username_per_hour`）双维度计数（只计失败），命中返回 429 `login_throttled` + `Retry-After` 头。
- **站点策略门禁**：`verification_enabled=false` 时新开 / 完成通道的端点返回 403 `verification_closed`（已通过者仍算已认证）；`registration_enabled=false` 时注册 403 `registration_closed`。旋钮见[公共 API](common.md)。
- **邮箱后缀白名单**（[ADR-0023](../adr/0023-email-domain-allowlist.md)）：仅注册带邮箱与邮箱绑定 / 换绑判定；不在白名单（`accounts/email_domains.py`）→ 400 `{"error": "该邮箱后缀暂不可用，请换用其他邮箱。详询社长或服务器管理员", "reason": "email_domain_not_allowed", "domain": "<命中的域名>"}`。不回溯既有地址、重发与认证链接落地。

## 端点一览

| 方法 | 路径 | 认证 | 权限 | 说明 |
|---|---|---|---|---|
| POST | `/auth/login/` | 公开 | — | 登录（用户名或绑定邮箱 + 密码 + `remember`；陌生设备回 202 挑战） |
| POST | `/auth/login/challenge/` | 公开（持挑战令牌） | — | 陌生设备：发送邮箱验证码 |
| POST | `/auth/login/challenge/verify/` | 公开（持挑战令牌） | — | 陌生设备：提交二次验证并建立会话 |
| GET | `/auth/login/challenge/status/` | 登录 | — | 当前账号可用的二次验证方式 |
| POST | `/auth/logout/` | 登录 | — | 退出当前设备（其余设备保持登录态） |
| GET | `/auth/risk-challenge/` | 公开 | — | 风控 PoW 挑战页（HTML；challenge 档的导航请求由中间件自动返回） |
| GET | `/auth/pow-challenge/` | 公开 | — | 签发 PoW 参数（JSON；`challenge_mode=pow` 的 8 个人机校验入口共用） |
| POST | `/auth/risk-challenge/verify/` | 公开 | — | 提交 PoW 解，通过后签发 `risk_pass` Cookie |
| GET | `/auth/csrf/` | 公开 | — | 下发 `csrftoken` cookie |
| POST | `/auth/register/` | 公开 | — | 自助注册（multipart） |
| GET | `/auth/verify-email/` | 公开 | — | 邮箱认证链接落地 |
| POST | `/auth/resend-verification/` | 公开 | — | 重发认证邮件 |
| GET | `/auth/me/` | 登录 | — | 当前用户（资料 + 能力投影） |
| GET | `/auth/profile/` | 登录 | — | 同上（同一响应，历史别名） |
| POST | `/auth/profile/update/` | 登录 | — | 更新资料 / 头像（multipart） |
| POST | `/auth/profile/change-password/` | 登录 | — | 修改密码（需 Step-up） |
| POST | `/auth/account/delete/` | 登录 | — | 注销账号（软删除 + 敏感信息清除，[ADR-0027](../adr/0027-account-deletion.md)） |
| GET | `/auth/sessions/` | 登录 | — | 登录设备与名额（在线 + 历史） |
| POST | `/auth/sessions/<id>/revoke/` | 登录 | Step-up `manage_devices` | 下线指定设备（仅本人记录） |
| POST | `/auth/sessions/revoke-others/` | 登录 | Step-up `manage_devices` | 下线其他所有设备 |
| GET | `/auth/security/overview/` | 登录 | — | 安全中心总览（各登录方式状态） |
| GET | `/auth/devices/` | 登录 | — | 设备列表 + 在线会话名额 |
| DELETE | `/auth/devices/<id>/` | 登录 | Step-up `manage_devices` | 撤销设备并吊销其全部会话 |
| GET | `/auth/login-events/` | 登录 | — | 本人登录记录（20 条/页） |
| GET | `/auth/totp/` | 登录 | — | 已确认的滚动密钥列表 |
| POST | `/auth/totp/setup/` | 登录 | Step-up `manage_totp` 或重输登录密码 | 新建一条未确认的 TOTP（secret / otpauth / 二维码） |
| POST | `/auth/totp/confirm/` | 登录 | Step-up `manage_totp` 或重输登录密码 | 用 6 位码确认；首次生成恢复代码 |
| DELETE | `/auth/totp/<id>/` | 登录 | Step-up `manage_totp` | 解绑一条滚动密钥 |
| POST | `/auth/recovery-codes/` | 登录 | Step-up `manage_totp` | 重新生成恢复代码（作废旧码） |
| POST | `/auth/password-reset/` | 公开 | — | 邮箱链接自助重置（发起） |
| POST | `/auth/password-reset/confirm/` | 公开 | — | 邮箱链接自助重置（确认新密码） |
| POST | `/auth/password-reset/request/` | 公开 | — | 向管理员申请手动重置（multipart：账号 + 身份证明） |
| GET | `/auth/password-reset-requests/` | 登录 | `accounts.review_password_reset` | 密码重置申请队列（`?status=`） |
| POST | `/auth/password-reset-requests/{pk}/approve/` | 登录 | `accounts.review_password_reset` | 批准：重置为**一次性随机临时密码**（响应回显）+ 强制改密 + 吊销会话 |
| POST | `/auth/password-reset-requests/{pk}/reject/` | 登录 | `accounts.review_password_reset` | 驳回申请（不动密码） |
| GET | `/auth/password-reset-requests/{pk}/proof/` | 登录 | 本人或 `accounts.review_password_reset` | 身份证明文件（私有存储鉴权下载） |
| POST | `/auth/password/force-change/` | 登录 | — | 管理员重置后的首次登录强制改密（不要求原密码） |
| GET | `/auth/verification/` | 登录 | — | 账号认证状态总览 |
| GET | `/auth/validity/` | 登录 | — | 账号有效期快照（状态 / 到期时间 / 剩余天数 / 提示键） |
| POST | `/auth/validity/ack/` | 登录 | — | 标记「账号有效期」弹窗已读（写回快照键） |
| POST | `/auth/verification/email/bind/` | 登录 | — | 安全中心：绑定 / 换绑邮箱（发确认链接；换绑需 Step-up `change_email`） |
| GET | `/auth/email-bind/confirm/` | 公开 | — | 邮箱绑定确认链接落地（写 `User.email`） |
| POST | `/auth/verification/email/send/` | 登录 | — | 向已绑定邮箱发送认证邮件（邮箱认证通道） |
| POST | `/auth/verification/manual/submit/` | 登录 | — | 提交实名认证材料（multipart） |
| POST | `/auth/verification/authcode/redeem/` | 登录 | — | 兑换认证码（即时通过） |
| GET | `/auth/member/` | 登录 | — | 本人社员身份 + 可认领候选（[ADR-0025](../adr/0025-member-identity.md)） |
| POST | `/auth/member/claim/` | 登录 | — | 自助认领（身份 + 手机号后四位） |
| GET | `/auth/member/check/` | 公开 | — | 扫码校验（签名；最小公开字段） |
| GET/POST | `/auth/member/lookup/` | 公开 | — | 社员查询（真实姓名 / 8 位编号 / 12 位条码载荷；GET 只读额度，POST 计次） |
| GET/POST | `/auth/member/equipment/` | 登录 | 已绑定社员 | 我的设备：列表 / 新增（只存物品名） |
| PATCH/DELETE | `/auth/member/equipment/{id}/` | 登录 | 本人且已绑定社员 | 改名 / 删除自己的设备条目 |
| GET | `/auth/stepup/` | 登录 | — | 安全验证方式总览（[ADR-0026](../adr/0026-stepup-verification.md)） |
| POST | `/auth/stepup/email/send/` | 登录 | — | 发送邮箱验证码（60s 冷却 / 小时限） |
| POST | `/auth/stepup/verify/` | 登录 | — | 验证并签发 grant（10 分钟） |
| GET/POST | `/auth/stepup/questions/` | 登录 | — | 题库 / 设置与更换安全问题 |
| GET | `/auth/stepup/events/` | 登录 | — | 本人最近验证记录 |
| GET | `/auth/identity-proof/{pk}/` | 登录 | 本人或 `accounts.can_review_identity` | 身份证明文件（鉴权下载） |
| GET | `/auth/identity-reviews/` | 登录 | `accounts.can_review_identity` | 实名认证审核队列 |
| GET | `/auth/identity-reviews/{pk}/` | 登录 | `accounts.can_review_identity` | 单条审核记录 |
| POST | `/auth/identity-reviews/{pk}/approve/` | 登录 | `accounts.can_review_identity` | 通过身份审核 |
| POST | `/auth/identity-reviews/{pk}/reject/` | 登录 | `accounts.can_review_identity` | 驳回身份审核 |
| POST | `/auth/identity-reviews/{pk}/disable/` | 登录 | `accounts.can_review_identity` | 停用账号 |
| GET | `/auth/inbox/` | 已认证 | — | 待办收件箱（活动债 + 任务债） |
| GET | `/auth/users/` | 登录 | — | 用户列表（`?search=` 搜人） |
| GET | `/auth/users/{id}/profile/` | 登录 | — | 他人主页资料（按查看者身份裁剪） |
| GET | `/auth/users/{id}/content/` | 登录 | — | 用户内容 tab（按查看者身份裁剪） |
| GET | `/auth/` | 登录 | — | DRF 路由根（仅罗列 identity-reviews 链接，无业务语义） |

## 端点详情

### 登录

`POST /auth/login/`

**认证**：公开；**权限**：—。请求体 JSON：`username` / `email`（二选一；`email` 仅匹配**已绑定**邮箱 `User.email`，待认证邮箱登不进）、`password`（必填）、`remember`（可选布尔：勾选 → 30 天持久会话；不勾 → 浏览器会话 cookie，关浏览器失效）。

**响应 `200 OK`**

```json
{
  "user": {"id": 7, "username": "zhangsan", "email": "zs@example.com"},
  "must_change_password": false
}
```

`email` 未绑定时为空字符串。`must_change_password=true` 表示管理员刚手动重置过密码：前端应跳
`/#/change-password-required`；后端 `PasswordChangeRequiredMiddleware` 也会拦下除「读取自身状态 /
改密 / 退出」外的请求（403 `{"reason": "password_change_required", "url": "/change-password-required"}`）。
未认证账号照常登录（登录与认证解耦）；停用账号被拒，普通停用与「超期未认证被系统停用」返回不同的错误提示（见下表）。

**陌生设备挑战 `202 Accepted`**（`settings.LOGIN_CHALLENGE_ENABLED` 开启时；设备未验证且账号有可用二次验证方式）。**客户端未带 `device_token` Cookie 视同「设备未验证」**——不能因为拿不到设备号就跳过挑战。

```json
{
  "challenge": "<一次性令牌>",
  "methods": ["totp", "email", "question", "recovery"],
  "questions": [{"id": 1, "text": "你小学的名称是？"}],
  "reason": "new_device",
  "expires_in": 600
}
```

202 不建立 session；客户端需用 `challenge` 令牌完成二次验证（见「账号安全中心」）。账号**没有任何二次验证方式**时本次豁免放行，仍返回 200，并带 `"must_bind_2fa": true`——设备保持陌生，前端跳 `/#/security?bind=1` 引导绑定。

**错误**

| 状态码 | 场景 |
|---|---|
| 400 | JSON 非法；`username` / `email` 均缺；`password` 缺失 |
| 401 | 账号不存在或密码错误（统一 `{"error": "Invalid credentials"}`，不泄露账号是否存在） |
| 403 | 账号已停用：`{"error": "账号已停用，请联系信息组。", "reason": "account_disabled"}` |
| 403 | 超期未认证被系统停用：`{"error": "本账户超过 60 日未认证，已被系统停用。请联系社长或服务器管理员处理。", "reason": "account_expired_unverified"}` |
| 409 | 登录保护窗口：`{"reason": "login_protection", "retry_after": <秒>}` |
| 429 | 失败次数超限：`{"reason": "login_throttled", "retry_after": <秒>}` |

### 登出 / CSRF / 路由根

`POST /auth/logout/`：**认证**登录；**权限**—。注销当前 Session，并把本人 `UserSession` 的当前会话标记为已下线（`revoked_at` + `revoked_reason=logout`）；其余设备保持登录态。响应 `200`：`{"message": "Logged out"}`。

`GET /auth/csrf/`：**认证**公开；**权限**—。`@ensure_csrf_cookie` 下发 `csrftoken` cookie（与 HTML 渲染解耦，SPA 启动时请求一次）；视图不限方法（实际按 GET 调用）。响应 `200`：`{"detail": "CSRF cookie set"}`。

`GET /auth/`：**认证**登录（`DefaultRouter` 的 API 根视图继承全局 `IsAuthenticated`，匿名 403）；**权限**—。仅罗列 `identity-reviews` 链接，无业务语义。

### 注册

`POST /auth/register/`

**认证**：公开；**权限**：—。请求体 `multipart/form-data`（视图读 `request.POST`）；启用 Turnstile 时须带 token。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| username | string | 是 | 站点内唯一（大小写不敏感） |
| password / password2 | string | 是 | 密码（走 Django 密码校验器）与确认密码，须一致 |
| email | string | 否 | 提供则建 `email` 通道 `pending`（`identifier`=待认证地址，归一化小写）并发认证信；**后缀须在白名单内**（[ADR-0023](../adr/0023-email-domain-allowlist.md)） |
| real_name | string | 是 | 真实姓名，写入 `AccountIdentity.real_name`（不公开展示） |
| identity | string | 是 | 身份，写入 `AccountIdentity.identity`；∈ `student` / `external` / `graduate` / `parent` / `teacher` |
| card_no | string | 否 | **校牌号**（≤20 字符）。仅 `student` / `graduate` 登记，其余身份传了也忽略；先存 `AccountIdentity.pending_card_no`（待绑定暂存；绑定后以名册行 `MemberIdentity.card_no` 为准）。见下方「校牌号」 |
| department | string | 否 | **教师部门**（`moral` 德育处 / `sports` 体育组）。仅 `teacher` 登记，其余身份传了也忽略；写入 `AccountIdentity.department`。可选，非法值 400「请选择有效部门」 |
| turnstile_token | string | 条件 | Turnstile 启用时必填 |

**响应 `201 Created`**

```json
{"message": "注册成功。请查收邮件完成邮箱认证。", "user": {"id": 8, "username": "newuser"}}
```

`User.email` 保持空（待认证邮箱住通道 `identifier`，认证通过才晋升）；未提供邮箱或认证通道关闭时 `message` 为 `"注册成功。"` 且不建通道。**注册成功即建立登录会话（自动登录）**；若名册存在姓名匹配的未绑定行，前端随后进入社员身份认领阶段（可跳过，见 `/auth/member/`）。

**校牌号（2026-12 起不再自动绑定）**：带 `card_no` 注册时只做两件事：① 参与注册查重（姓名 + 校牌号同时一致视为同一账号，见下）；② 存入 `AccountIdentity.pending_card_no` 等待后续处理。**不会**再按「姓名 + 校牌号」自动绑定社员名册（issue #378，防止同名同姓或校牌号填错时冒领他人身份）。绑定名册只有两条路：注册后的**自助认领**（手机号后四位，见 `/auth/member/`）或管理员在后台手动绑定；名册导入时的姓名匹配与写回 `sync_card_numbers` 仍保留，名册始终是唯一权威。

**注册查重（2026-10，2026-10-24 调整）**：以下任一命中即视为同一账号，返回 `409`：

- **用户名**（大小写不敏感）；
- **邮箱**（`User.email` 或他人 email 通道 identifier，含 pending）；
- **姓名 + 校牌号同时一致**：姓名做 NFKC + 忽略空白比较，校牌号去空白、转大写比较。
  校牌号选填；**没填校牌号时不做姓名判重**——校内同名同姓很常见，只按姓名拦会误伤真实的新成员。
  除 `AccountIdentity.pending_card_no` 外也查已绑定名册行 `MemberIdentity.card_no`（覆盖历史账号尚未回写资料的情况）。

```json
{"error": "该用户名已注册，请登录原账户。", "reason": "account_exists", "field": "username"}
```

`field` ∈ `username` / `email` / `real_name_card_no`；命中的是已注销账号时 `reason=account_deleted`（文案改为联系信息组）。产品意图是引导忘了原账号的人去登录，而不是开第二个号。

**错误**：400 字段校验（两次密码不一致、密码强度、用户名不能使用手机号（`用户名不能使用手机号，请改用姓名或昵称`，issue #539）、真实姓名缺失、身份缺失或枚举非法、部门枚举非法、邮箱格式，单条或数组）、邮箱后缀不在白名单 `{"error": "该邮箱后缀暂不可用，请换用其他邮箱。详询社长或服务器管理员", "reason": "email_domain_not_allowed", "domain": "gmail.com"}`，或 Turnstile 未通过 `{"error": "人机校验失败，请刷新后重试。"}`；409 注册查重（见上）；403 `{"error": "当前未开放注册。", "reason": "registration_closed"}`；429 每 IP 每日注册次数超限；500 `{"error": "注册失败，请稍后重试。"}`。

### 邮箱认证与重发

`GET /auth/verify-email/?uid=<uid>&token=<token>`

**认证**：公开；**权限**：—。`uid` 为 urlsafe base64 的用户 pk；`token` 绑 email 通道 `identifier` + `status`（改待认证邮箱或认证通过后旧令牌立即失效，不可重放）。不校验后缀白名单（令牌已限定既有待认证地址）。

**响应 `200 OK`**：`{"message": "邮箱认证成功。"}`。通过后：email 通道置 `approved` 并记 `verified_at`（`verified_by` 空），`identifier` 晋升写入 `User.email`——绑定邮箱生效，可用于邮箱登录与密码重置。

**错误**：400 `{"error": "认证链接无效或已过期。", "reason": "invalid"}`；403 `{"error": "认证通道已关闭", "reason": "verification_closed"}`。

`POST /auth/resend-verification/`

**认证**：公开；**权限**：—。请求体 JSON：`email`（是）、`turnstile_token`（条件）。**响应 `200 OK`**：`{"message": "如果该邮箱正在认证中，认证邮件已重发。"}`。

不泄露邮箱是否存在 / 是否在验；仅「存在 `email` 通道 `pending` 且账号启用」的账号真正发信（发往待验 `identifier`）；不校验后缀白名单（只重发既有地址）。**错误**：403 `verification_closed`；429 每 IP 每小时重发次数超限；400 邮箱缺失（`{"error": "请输入邮箱。"}`）/ JSON 非法 / Turnstile 失败。

### 当前用户（`/auth/me/` 与 `/auth/profile/`）

`GET /auth/me/`、`GET /auth/profile/`

**认证**：登录；**权限**：—。两视图输出完全一致（同一 `_profile_response`）；均未限制方法（实际按 GET 调用）。

**响应 `200 OK`**

```json
{
  "user": {"id": 7, "username": "zhangsan", "email": "zs@example.com",
    "permissions": {
      "can_manage_news": false, "can_manage_tasks": false, "can_assign_task": false, "can_manage_tags": false,
      "can_change_activity": false, "can_view_feedback": false, "can_review_collections": false,
      "can_edit_about": false, "can_manage_panoramas": false, "can_manage_exam": false, "can_review_content": false,
      "can_review_identity": false, "can_force_publish": false, "can_manage_comment_thread": false, "can_mute_user": false,
      "can_manage_announcement": false, "can_manage_announcements": false, "can_review_password_reset": false,
      "can_manage_events": false, "can_manage_postcard": false, "can_review_postcard": false,
      "can_manage_songrequest": false, "can_review_songrequest": false, "can_broadcast_songrequest": false,
      "can_unarchive_songrequest": false
    }},
  "must_change_password": false,
  "role": {"label": "用户", "variant": "user"},
  "profile": {"avatar": "/media/avatars/user_7.png", "nickname": "张三", "birthday": "2007-05-01",
    "gender": "M", "bio": "摄影部部长", "real_name": "张三", "real_name_editable": true,
    "real_name_locked_until": null, "real_name_locked_reason": "", "identity": "student", "card_no": "20260101",
    "card_no_editable": false, "card_no_locked_reason": "member", "is_verified": true}
}
```

`avatar` 无头像时为 `null`；`birthday` 未填为 `null`；`gender` 可为 `""` / `M` / `F` / `O`（男 / 女 / 其他）。`profile.is_verified` 为账号总认证态（任一通道 `approved` 且未过期）。`role` 四档：`superadmin` 超级管理员（`is_superuser`）＞ `admin` 管理员（`is_staff`，仅徽章展示）＞ `user` 用户（`is_verified`，后台委任通道计入）＞ `visitor` 访客（匿名或已登录未认证）。

**实名资料字段（2026-11；2026-12-18 实名认证锁定）**：`real_name` / `identity` / `card_no` 只经本人接口返回，**不进入他人主页**序列化。`real_name_editable` 表示本人现在能否自助修改姓名：**每个自然年一次**（按 `Asia/Shanghai` 划年，改后锁定到次年 1 月 1 日）；注册时填的姓名不占当年机会，可改时 `real_name_locked_until` 为 `null`。**已通过实名认证（`manual` 通道存在 `approved` 记录，含已过期）后本人侧姓名 / 身份 / 校牌号全部只读**：`real_name_editable=false`、`real_name_locked_until=null`、`real_name_locked_reason="verified"`（其余：`""`=可改 / `"yearly"`=本年度已改过）。`card_no` 已绑定名册时取 `MemberIdentity.card_no`，否则取待绑的 `AccountIdentity.pending_card_no`。`card_no_editable` 仅在「校牌号为空 + 身份为在校生 / 毕业生」时为 true（只能从空补录一次），实名认证通过后也为 false；`card_no_locked_reason` ∈ `""` / `filled`（已登记）/ `member`（已绑定名册，以名册为准）/ `verified`（已通过实名认证）。管理员在后台更正姓名不受自然年限制。**身份（`identity`）自助不可改**：持 `accounts.manage_identity` 的管理员可在 Django 后台「实名资料」更正（仅下位账号、原因必填、通知本人；超管不受层级限制），没有对应 API；后台更正入口不受实名认证锁定限制。

### 能力投影（`permissions.can_*`）

由 `has_perm` 派生的语义化布尔（[ADR-0005](../adr/0005-access-control-principle.md) 决策 3/4）：前端不接触权限代号；键集恒为全量（true / false 都在，与前端契约测试对齐）。超管 `has_perm` 恒真，故全部为 true。

| 字段 | 源权限代号 | 字段 | 源权限代号 |
|---|---|---|---|
| can_manage_news | `news.manage_news` | can_manage_tasks | `tasks.manage_tasks` |
| can_assign_task | `tasks.assign_task` | can_manage_tags | `common.manage_tags` |
| can_change_activity | `activities.manage_activity` | can_view_feedback | `reviews.read_feedback` |
| can_review_collections | `activities.review_collection` | can_edit_about | `about.manage_aboutpage` |
| can_manage_panoramas | `about.manage_panoramas` | can_manage_exam | `exam_board.manage_exams` |
| can_review_content | `reviews.moderate` | can_review_identity | `accounts.can_review_identity` |
| can_force_publish | `reviews.force_publish` | can_manage_comment_thread | `messaging.manage_comment_thread` |
| can_mute_user | `reviews.mute_user` | can_manage_announcement | `messaging.manage_announcement` |
| can_manage_announcements | `announcements.manage_announcements` | can_review_password_reset | `accounts.review_password_reset` |
| can_manage_events | `events.manage_events`（通用模块已下线） | can_manage_postcard | `events.manage_postcard` |
| can_review_postcard | `events.review_postcard` 或 `events.manage_postcard` 或超管 | can_manage_songrequest | `events.manage_songrequest` |
| can_review_songrequest | `events.review_songrequest` 或 `events.manage_songrequest` 或超管 | can_broadcast_songrequest | `events.broadcast_songrequest` 或 `events.manage_songrequest` 或超管 |
| can_unarchive_songrequest | `events.unarchive_songrequest` 或超管 | | |

### 更新资料 / 修改密码

`POST /auth/profile/update/`

**认证**：登录；**权限**：—。请求体 `multipart/form-data`；成功返回与 `/auth/me/` 相同的完整对象。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| avatar | file | 否 | ≤2MB；仅 JPG / PNG / GIF / WebP |
| nickname / bio | string | 否 | 昵称 ≤50 字符；简介 ≤500 字符 |
| birthday / gender | string | 否 | 生日 `YYYY-MM-DD`；性别 `""` / `M` / `F` / `O` |
| real_name | string | 否 | 真实姓名（≤100 字符）。空值可补录；已有值时**每个自然年**只能自助改一次（按 `Asia/Shanghai` 划年；注册时填的不占当年机会）。锁定期间提交新值 → 400。**已通过实名认证后拒绝修改** |
| card_no | string | 否 | **校牌号**（≤20 字符）。仅在校生 / 毕业生、且当前为空时可从空补录一次；已绑定名册时以名册为准（`card_no_locked_reason=member`），要更正联系管理员。**已通过实名认证后拒绝修改** |

姓名或校牌号有变化时只更新本人资料（校牌号存待绑暂存），**不会**按「姓名 + 校牌号」自动绑定名册（2026-12 起，issue #378）；绑定走自助认领或管理员手动。**错误**：400 `{"error": "真实姓名不能为空"}` / `{"error": "真实姓名每个自然年只能修改一次，YYYY-MM-DD 后可再次修改"}` / `{"error": "已通过实名认证，实名资料不可自行修改；如需更正请联系管理员"}` / `{"error": "校牌号已登记，如需更正请联系管理员"}` / `{"error": "校牌号以社员名册为准，如需更正请联系管理员"}` / `{"error": "当前身份无需登记校牌号"}`。

通知订阅（站内 / 邮件等通道开关）已迁至通知框架：见 `/messaging/notification-preferences/`（详见 messaging.md）。**错误**：400 `{"error": "头像文件不能超过 2MB"}`、`{"error": "仅支持 JPG、PNG、GIF、WebP 格式"}` 或表单校验消息。

`POST /auth/profile/change-password/`

**认证**：登录；**权限**：—。请求体 JSON：`old_password`（是）、`new_password`（是，≥8 字符）。**响应 `200 OK`**：`{"message": "密码修改成功"}`；**错误**：400 `{"error": "原密码不正确"}` 或表单校验消息。

### 注销账号

`POST /auth/account/delete/`

**认证**：登录；**权限**：—。请求体 JSON：`password`（是）、`confirm`（是，必须逐字等于 `注销账号`）。账号配置了可用安全验证方式（认证邮箱 / 安全问题）时另需 `X-StepUp-Grant` 头（scope `delete_account`），缺 grant → 403 `{"error": "需要先完成安全验证。", "reason": "step_up_required", "scope": "delete_account"}`；两种方式都没有的账号退回「密码 + 逐字确认」。

**响应 `200 OK`**：`{"message": "账号已注销"}`，同时当前会话被清空（需重新登录，但账号已停用）。

**错误**：

- 400 `confirmation_required` / `password_required` / `password_incorrect`；
- 403 `account_deletion_protected`（管理员 / 超管账号不允许自助注销）；
- 409 `account_already_deleted`（重复注销）。

注销语义见 [ADR-0027](../adr/0027-account-deletion.md)：`User` / `Profile` 行保留（`AccountLifecycle.deleted_at` 标记），邮箱、头像、身份证明材料、验证通道、登录设备、通知与安全验证残留删除；真实姓名、账号唯一编码与社员编号（`MemberIdentity`）保留。

> 管理员另有**强制彻底删除**（物理删除 `User` 行，可选保留内容匿名化 / 连内容一起删，并写结构化日志 `hard_delete`，不再落审计表）——那是 Django 后台动作与管理命令，不是本端点：见[管理后台指南](../operations/admin-guide.md)与[部署与运维](../operations/deployment.md)。

> 前端（`AccountDeletionPanel`）在表单填对后**不会直接调本端点**：先弹一次二次确认弹窗，点「确认注销」才发请求；取消 / Esc / 点遮罩都不发。这是纯前端防误触，后端的三重校验不变。

### 登录设备（多端登录，[ADR-0028](../adr/0028-multi-device-login.md)）

`GET /auth/sessions/`

**认证**：登录；**权限**：—。按 `-created_at` 倒序；存储层按 `SESSION_HISTORY_LIMIT = 20` 裁剪
（在线的设备一定保留），分页按同上限做单页，返回完整 DRF 信封 + 名额字段。

**响应 `200 OK`**

```json
{
  "count": 2, "next": null, "previous": null,
  "max_active": 3, "active_count": 1,
  "results": [
    {"id": 5, "device_name": "Chrome · Windows", "device_type": "Desktop", "client_kind": "web",
     "ip_address": "127.0.0.1", "created_at": "2026-09-19T02:00:00+00:00",
     "last_seen_at": "2026-09-19T02:05:00+00:00", "is_active": true, "is_this_device": true,
     "revoked_at": null, "revoked_reason": ""}
  ]
}
```

- `device_type` ∈ `Desktop` / `Mobile` / `Tablet` / `Bot` / `Unknown`（UA 解析）；`client_kind` ∈
  `web` / `mobile` / `app`（`app` = App 壳 UA 含 `NhyzClubApp/`）；`device_name` 可为空串；`ip_address` 可为 `null`。
- `is_active` = 仍保持登录态（`revoked_at IS NULL`）；`is_this_device` = 当前请求所在设备（服务端比对 session key）。
- `revoked_reason` ∈ `limit`（名额已满被替换）/ `manual`（个人中心手动下线）/ `logout`（主动退出）/
  `replaced`（同一设备重登或改密轮换）/ `security`（停用 / 重置密码 / 撤销认证 / 注销）。

`POST /auth/sessions/<id>/revoke/`

**认证**：登录；**权限**：仅本人记录（他人记录 404）。**需 Step-up grant `manage_devices`**（缺 → `403 {"error": "需要先完成安全验证。", "reason": "step_up_required", "scope": "manage_devices"}`）——会话被盗时攻击者不能仅凭会话把受害者其他设备踢下线。只写 `revoked_at` / `revoked_reason=manual`，
**不删 Django Session**：被下线设备的下一次请求会收到 401 `session_superseded`
（`revoked_reason=manual`），从而看到「该设备已被下线」。下线本机等价于退出登录。
响应 `200`：`{"revoked": true, "was_current": false, "active_count": 2, "max_active": 3}`。

`POST /auth/sessions/revoke-others/`

**认证**：登录；**权限**：—。同样**需 Step-up grant `manage_devices`**。下线其他所有设备、保留本机。
响应 `200`：`{"revoked": 2, "active_count": 1, "max_active": 3}`。

### 陌生设备登录挑战（[ADR-0029](../adr/0029-account-security-center.md)）

设备是否「已知」只由「该设备上完成过一次二次验证」决定；指纹、IP、位置都不参与。清 Cookie = 设备回到陌生。

**登录时**：`POST /auth/login/` 返回 202 + `challenge` 令牌（见「登录」）。可选方式由账号实际绑定情况决定：

| `method` | 载荷 | 说明 |
|---|---|---|
| `totp` | `code`（6 位） | 任一已确认的滚动密钥通过即可；带重放保护 |
| `email` | `code`（6 位） | 先调 `POST /auth/login/challenge/` 发信（60 秒冷却，只发已绑定邮箱 `User.email`）；旧挑战记录可能仍为 `email_code`，两值等价 |
| `question` | `question_id` + `answer` | 从账号已设安全问题中选一题 |
| `recovery` | `code` | 一次性恢复代码，用后作废 |

`POST /auth/login/challenge/`：**认证**公开（持 `token`）。请求体 `{"token": "…"}`；成功 `200 {"message": "验证码已发送，请查收邮件。"}`；`410` 挑战过期、`400` 该账号无可用邮箱、`429` 冷却中（带 `retry_after`）。

`POST /auth/login/challenge/verify/`：**认证**公开（持 `token`）。请求体 `{"token", "method", …}`；成功建立会话并返回：

```json
{"user": {"id": 7, "username": "zhangsan", "email": "zs@example.com"},
 "must_change_password": false, "device_trusted": true}
```

失败 `400`（带 `remaining` 剩余次数，5 次用尽需重新登录）、`410` 挑战过期。成功后设备 `trusted_at` 写入，下次该设备登录直接放行。

`GET /auth/login/challenge/status/`：**认证**登录。返回 `{"methods": ["totp", "email", "question", "recovery"]}`，供前端提示「你还可以用哪些方式」。

### 账号安全中心（`/#/security`）

页面与设计说明见 [账号与安全指南](../guides/account-security.md)。接口分为总览、设备、登录记录、滚动密钥、恢复代码五组；除标注外均要求登录。

**`GET /auth/security/overview/`** — 各登录方式状态汇总：

```json
{
  "password": {"enabled": true},
  "email": {"bound": true, "verified": true, "address": "z****@qq.com"},
  "questions": {"count": 2},
  "passkeys": {"count": 0, "max": 5},
  "totp": {"count": 1, "pending": 0, "max": 5},
  "recovery": {"remaining": 10, "total": 10},
  "devices": {"count": 3, "trusted": 2, "current": 1},
  "stepup": {"available": true, "email": true, "questions": true, "totp": true},
  "profile": {"must_change_password": false}
}
```

邮箱地址打码；`passkeys` 当前恒为 0（P5 待域名 + HTTPS）；`stepup` 汇总安全验证可用性：`available` 供「无验证方式时退回密码确认」的端点判断（只计已绑定邮箱 / 安全问题），`totp` 表示是否已绑定可用的滚动密钥。

**设备**

- `GET /auth/devices/`：`{"results": [...], "active_sessions": 1, "limit": 3}`。每行含 `id` / `label` / `browser` / `platform` / `brand` / `model` / `city` / `country` / `last_seen` / `first_seen` / `trusted` / `is_current`。会话数可能多于设备数（同一设备多浏览器）。
- `DELETE /auth/devices/<id>/`：撤销设备，置 `revoked_at` 并删除该设备上的全部 Django Session（`UserSession.revoked_reason=manual`）。**需要 Step-up grant `manage_devices`**（缺 → `403 {"error": "需要先完成安全验证。", "reason": "step_up_required", "scope": "manage_devices"}`）。响应 `200 {"message": "已退出该设备"}`。

**登录记录** `GET /auth/login-events/`：分页 20 条，字段 `created_at` / `device_label` / `city` / `region` / `country` / `latitude` / `longitude` / `method` / `status` / `second_factor` / `is_new_device` / `ip`（脱敏）。`status` ∈ `success` / `failed` / `blocked` / `challenge`；位置只到城市，坐标是城市中心点。

**滚动密钥（TOTP）**

- `GET /auth/totp/`：`{"max": 5, "results": [{"id", "label", "created_at"}]}`，只列已确认的。
- `POST /auth/totp/setup/`：`{"label"?, "password"?}` → `{"id", "secret", "otpauth", "qr", "label"}`；`qr` 是 `data:` URI。**新增因子必须验人**：已有 `manage_totp` 的 Step-up grant，或重输登录密码（首次绑定无因子可验的引导出口）；两者都没有 → `400 {"error": "请重新输入登录密码以确认身份。", "reason": "password_required"}`。未确认记录最多 3 条：超过时先清创建超过 10 分钟的陈旧记录，仍超则删最旧的，**刚返回给前端的二维码始终有效**；已确认满 5 条 → `400`。
- `POST /auth/totp/confirm/`：`{"id", "code", "password"?}` → `{"message": "滚动密钥已启用。", "recovery_codes": ["…"]}`。**与 setup 同样过验人闸**（只拦 setup 会被 confirm 绕过）。恢复代码只在「账号当前没有未使用的恢复代码」时返回；否则为 `null`。
- `DELETE /auth/totp/<id>/`：解绑，**需 Step-up grant `manage_totp`**（验证方式不能用动态口令本身）；响应 `{"message": "已解绑。", "remaining": N}`。
- `POST /auth/recovery-codes/`：重新生成一组 10 个，**需 Step-up grant `manage_totp`**（同上，不能只用动态口令验证）；旧码全部作废；明文只返回这一次。

### 密码重置（发起 / 确认）

`POST /auth/password-reset/`

**认证**：公开；**权限**：—。请求体 JSON：`email`（是，格式校验）、`turnstile_token`（条件）。对每个 `User.email` 匹配的账号（不假设唯一）发送重置链接 `{FRONTEND_URL}/#/reset-password?uid=<uid>&token=<token>`（Django `default_token_generator`，默认 7 天有效）；**无论邮箱是否存在都返回同一提示**（防账号探测）。响应 `200`：`{"message": "If an account with that email exists, a reset link has been sent."}`；错误：400 邮箱缺失 / 格式非法 / JSON 非法 / Turnstile 失败。

`POST /auth/password-reset/confirm/`

**认证**：公开；**权限**：—。请求体 JSON：`uid`（string，是）、`token`（string，是）、`new_password`（string，是）。校验 `default_token_generator.check_token`；`new_password` 走与注册 / 改密相同的 `validate_password` 强度校验（含 `set_password` 后的常规规则），不通过返回 400。响应 `200`：`{"message": "Password has been reset successfully."}`；错误：400 `{"error": "Invalid reset link"}`（`uid` 无法解出用户）或 `{"error": "Invalid or expired token"}`。

### 手动重置密码（申请 / 审核 / 强制改密，2026-10）

适用于邮箱已失效 / 未绑定邮箱的社员。与上面的邮箱链接是**并列的两条通道**。

**申请** `POST /auth/password-reset/request/`（公开，`multipart/form-data`，每 IP 每日 5 次）

| 字段 | 必填 | 说明 |
|---|---|---|
| account | 是 | 用户名 / 邮箱 / **恰好唯一的**真实姓名（用于定位账号） |
| contact | 否 | 联系方式（手机 / QQ / 微信），供管理员核对 |
| note | 否 | 申请说明 |
| proof | 是 | 身份证明 **1 张**（请上传**学生证/校牌**，**不要提交身份证照片**），≤5MB，JPG / PNG / WebP；落私有存储 `PRIVATE_MEDIA_ROOT/password_reset_proofs/` |
| turnstile_token | 条件 | Turnstile 启用时必填 |

成功 `201 {"message": "若账号存在，申请已提交。管理员核对身份证明后会重置密码，请留意站内通知。"}`，并给持
`accounts.review_password_reset` 的管理员发站内通知（源 `review` / 事件 `password_reset_requested`）。

> **响应不区分账号状态**（审计 #276）：账号不存在 / 已注销 / 已停用 / 已有待处理申请，全部回**同一个 201 + 同一段文案**，也不建申请单。响应里的差异本身就是枚举信号（本站用户名多为真实姓名与拼音），而 5 次/日 的 IP 配额只能拖慢、不能消除枚举。

错误：`400` 缺字段 / 文件超限 / 格式不支持 / `account_ambiguous`（真实姓名对应多个账号——姓名唯一性本就公开在 `/about/` 名册，且不提示用户无法自救，故保留）；`429 request_throttled`。仅 `account_ambiguous` 一个分支会透露「这个姓名是否唯一」，它不回答「某用户名是否注册过」。

**队列** `GET /auth/password-reset-requests/?status=pending|approved|rejected`（登录 + `accounts.review_password_reset`）。
一行含 `username` / `real_name` / `identifier` / `contact` / `note` / `status` / `proof_url` / 处理人与处理说明。
`proof_url` 指向鉴权下载端点（本人或审批人可读，绝不走 `/media/` 直链）。

**批准** `POST /auth/password-reset-requests/{pk}/approve/`（body 可带 `note`）

- 密码重置为 **一次性随机临时密码**（14 位，`secrets` 生成，塞在批准响应的 `temp_password`
  字段里只出现一次；目标有已绑定邮箱时同时发信）；`AccountLifecycle.must_change_password=true`；
- **吊销该账号全部会话**（Django Session + `UserSession.revoked_at` / `revoked_reason=security`），旧设备立即下线；
- 申请转 `approved`、记录处理人 / 时间 / 说明；站内通知当事人（可选补邮件）；
- 幂等：仅 `pending` 可处理，重复批准 `409 already_reviewed`；**不能审批自己的申请**（`403 cannot_review_self`）；
- **审批人不得重置权限高于自己的账号**：目标是 `is_superuser` 而审批人不是、
  或目标是 `is_staff` 而审批人不是 → `403 target_outranks_reviewer`。

**驳回** `POST /auth/password-reset-requests/{pk}/reject/`（body 可带 `note`）：只改申请状态，不动密码与会话。

**强制改密** `POST /auth/password/force-change/`（登录；body `new_password` / `new_password2`）

仅当 `AccountLifecycle.must_change_password=true` 时可调用（否则 `400 not_required`）；不要求原密码（用户刚用管理员给的一次性临时密码登录，可能已经忘掉），
但拒绝与原密码相同，并走 Django 密码校验器。成功后清零标记、保持当前会话。

**请求闸门**：`AccountLifecycle.must_change_password=true` 期间，`accounts.middleware.PasswordChangeRequiredMiddleware`
只放行 `/auth/me/`、`/auth/password/force-change/`、`/auth/logout/`、`/auth/csrf/`、`/auth/login/`、静态资源与
后台改密页；其余 API 返回 `403 {"error": "管理员已重置你的密码，请先修改密码后再继续使用。", "reason": "password_change_required", "url": "/change-password-required"}`，
浏览器访问 `/admin/` 则重定向到 `/admin/password_change/`。

**前端入口**：`/#/forgot-password` 的「联系管理员」页签（申请人）；`/#/reviews` 与 `/#/m/review` 的
「密码重置」桌（审批人，证明图可点开大图）；`/#/change-password-required`（被重置者）。
权限代号 `accounts.review_password_reset`，默认授予「社长」「信息组」（迁移 `accounts/0026`）。

### 认证状态

`GET /auth/verification/`

**认证**：登录；**权限**：—。总认证态 + 各通道当前状态（数据驱动面板铺卡），每通道一卡、按 `CHANNELS` 序（`appointment` 后台委任 → `email` 邮箱 → `manual` 实名认证 → `authcode` 认证码），无记录行的通道 `status="none"`。

**响应 `200 OK`**

```json
{
  "is_verified": true,
  "channels": [
    {"channel": "appointment", "status": "approved", "identifier": "staff", "verified_at": "2026-09-19T02:00:00+00:00"},
    {"channel": "email", "status": "not_required", "identifier": "zs@example.com", "verified_at": null},
    {"channel": "manual", "status": "not_required", "identifier": "", "verified_at": null},
    {"channel": "authcode", "status": "not_required", "identifier": "", "verified_at": null}
  ]
}
```

`status` ∈ `none` / `pending` / `approved` / `rejected` / `not_required`；`identifier`：email = 待认证地址（认证通过后即提升为 `User.email`）、manual = 空、appointment = `staff` / `superuser`、authcode = 码原文（后台可读，供追溯）。

`not_required`（「无需再次认证」）是**派生态**，不落库：账号已认证（存在未过期 `approved` 通道）时，除该通道外的其余通道一律返回 `not_required`，前端据此收起表单；认证过期后自动消失、恢复真实状态。响应示例里若 `is_verified=true`，`status` 为 `pending`/`none`/`rejected` 的通道会显示成 `not_required`。

### 账号有效期（快照 / 弹窗已读）

`GET /auth/validity/`

**认证**：登录；**权限**：—。只读快照，口径见 `accounts/validity_summary.py`（与执行模块 `accounts/validity.py`、到期前提醒 `accounts/validity_notices.py` 分工不同）。前端用它渲染「账号有效期」弹窗（注册成功 / 认证通过后各弹一次）与认证面板上的到期提示；字段与 `frontend/src/utils/validity.ts` 一一对应。**匿名访问返回 401 JSON**（`{"error": "未登录。"}`，不跳转），便于匿名页面静默处理。

```json
{
  "status": "verified",
  "status_label": "已认证用户",
  "expires_at": "2027-10-18T20:00:00+08:00",
  "remaining_days": 365,
  "registration_deadline": null,
  "channels": [
    {"channel": "email", "label": "邮箱认证", "expires_at": "2027-10-18T20:00:00+08:00", "remaining_days": 365}
  ],
  "policy": {"verification_valid_days": 365, "admin_valid_days": 730, "registration_verify_days": 60},
  "key": "verified:2027-10-18T20:00:00+08:00",
  "notice_pending": true
}
```

- `status`：`permanent`（超级管理员） / `admin`（委任管理员，取委任到期） / `verified`（取仍在有效期内、到期最晚的通道；任一通道永久则 `expires_at=null`） / `expired`（曾认证但已全部到期，需重新认证） / `unverified`（从未认证，取注册宽限截止）。
- `expires_at` / `remaining_days`：`null` = 永久；`remaining_days` 向下取整，`0` = 不足 24 小时，负数 = 已到期。
- `key`：状态快照键（`<status>:<到期时间>`），状态或到期时间变化即换键；`notice_pending` = 该键 ≠ `AccountLifecycle.validity_notice_ack`。
- `channels`：未过期的 approved 通道（含通道短名与各自到期），供多通道并列展示。

`POST /auth/validity/ack/`

**认证**：登录；**权限**：—。请求体 JSON：`key`（是，取自上面响应的 `key`）。仅当 `key` 等于**当前**快照键时才写回（防止用旧键吞掉新状态）；响应 `200`：`{"acknowledged": true}`，键已过期 / 不匹配返回 `{"acknowledged": false}`；缺 `key` → 400。已读标记存服务端（跨设备一致），续期 / 重新认证后键变化，弹窗会再次出现。

### 邮箱绑定与邮箱认证（2026-12-25 解构）

绑定 / 改绑邮箱归**安全中心**；认证通道只用**已绑定邮箱**（`User.email`）。两者不再共用一条流程：

`POST /auth/verification/email/bind/`

**认证**：登录；**权限**：—（换绑需要 Step-up `change_email`，首次绑定 / 同址重发不拦）。请求体 JSON：`email`（是）。**只给新地址发一封确认链接**（不写 `User.email`、不动 `Verification`）：链接形如 `/#/verify-email?uid=&token=&email=&action=bind`，令牌绑 `user.pk + 当前 User.email + 新邮箱`（改绑成功后旧链接自动失效，不可重放）。校验：格式、后缀白名单（ADR-0023，只拦新地址）、唯一性（不可占他人有效 / pending 邮箱）。**响应 `200 OK`**：`{"message": "确认邮件已发送到新邮箱，请查收。"}`；**错误**：400 邮箱缺失 / 格式非法 / 后缀不在白名单（`{"error": "该邮箱后缀暂不可用，请换用其他邮箱。详询社长或服务器管理员", "reason": "email_domain_not_allowed", "domain": "gmail.com"}`）/ 已被占用（`{"error": "该邮箱已被占用"}`）/ JSON 非法；403 `step_up_required`；429 每 IP 每小时重发次数超限。

`GET /auth/email-bind/confirm/?uid=&token=&email=`

**认证**：公开（凭邮件链接里的签名令牌）；**权限**：—。校验令牌后写 `User.email = 新邮箱`；若地址确实变了且 email 通道已是 `approved`，则把它退回 `pending`（`verified_at` / `verified_by` / `expires_at` 清零、`identifier` 改为新地址）——新地址需重新认证。**响应 `200 OK`**：`{"message": "邮箱绑定成功。"}`；**错误**：400 `{"error": "链接无效或已过期。", "reason": "invalid"}` / `{"error": "该邮箱已被占用"}`。

`POST /auth/verification/email/send/`

**认证**：登录；**权限**：—。向**已绑定邮箱**（`User.email`）发认证邮件（链接仍走 `/auth/verify-email/?uid=&token=`，落地即 email 通道 `approved` + 有效期）。未绑定邮箱 → 400 `{"error": "请先在安全中心绑定邮箱。"}`；已认证且未过期 → `{"message": "该邮箱已认证。"}`；成功：`{"message": "认证邮件已发送，请查收。"}`。受站点策略 `verification_enabled` 约束（关闭时 403 `verification_closed`）；429 每 IP 每小时重发次数超限。

### 实名认证通道：提交身份证明

`POST /auth/verification/manual/submit/`

**认证**：登录；**权限**：—。请求体 `multipart/form-data`；把 `manual` 通道置 `pending`，并把证明照片累加进 `IdentityProof`（**永久留底**，审核通过后也不删）。仅当前 `none` / `rejected` 可提交（`pending` 审核中、已通过不可重复；已通过过且已过期可重新提交证明）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| real_name | string | 是 | 写入 `AccountIdentity.real_name` |
| identity | string | 是 | `student` / `external` / `graduate` / `parent` / `teacher` |
| card_no | string | 条件 | 校牌号：**在校生 / 毕业生必填**（≤20 字符）；其余身份不读（传了忽略）。写入 `AccountIdentity.pending_card_no`（已绑定名册时以名册为准，不动暂存） |
| proof_files | file[] | 是 | 1–3 张；单张 ≤5MB；仅 `image/jpeg` / `image/png` / `image/webp` |

**通过后实名资料锁定**：`manual` 通道已有 `approved` 记录（含已过期）时，重新提交不得修改 `real_name` / `identity` / `card_no`（任一不一致返回 400 `{"error": "已通过实名认证，实名资料不可修改；如需更正请联系管理员"}`）；三项一致时可重交证明。管理员后台更正入口不受此限。

**响应 `200 OK`**：`{"message": "身份证明已提交，等待管理员审核。"}`；**错误**：403 `verification_closed`；400 校验消息（可数组，如 `请填写校牌号`）或 `{"error": "当前不可提交（审核中或已通过）"}`。

### 认证码通道：兑换

`POST /auth/verification/authcode/redeem/`

**认证**：登录；**权限**：—。请求体 JSON：`code`（是）。码经归一化（去空格 / 连字符、转大写）后按序校验：无效 / 已吊销 / 已过期 / 已用尽 / 同一码每账号至多兑一次；通过即写 `authcode` 通道 `approved`（`identifier` = 码原文，`verified_by` = 发码人）、`used_count + 1` 并落兑换记录（审计留底），认证有效期 = 兑换日 + `verification_valid_days`（默认 365 天）。**已通过且未过期**（任一通道）的账号再兑换 → 400 `{"error": "账号已完成认证，无需使用认证码。"}` 且不消耗任何码；认证过期后可用新码重新兑换。

**响应 `200 OK`**：`{"message": "认证码认证通过，账号已完成认证。"}`；**错误**：403 `verification_closed`；429 `{"error": "请求过于频繁，请稍后再试。"}`（每账号每小时失败次数超限，**只计失败**、成功不占额度）；400 `{"error": "…"}`（无效 / 已吊销 / 已过期 / 已用尽 / 账号已完成认证 / 空码 / JSON 非法）。

码的生成与吊销**只在 Django 后台**（`账户 → 认证码`），前端无生成入口；过期 / 吊销只停后续兑换，不回溯已通过者。

### 实名认证审核（证明下载 / 队列 / 动作）

`GET /auth/identity-proof/{pk}/`

**认证**：登录；**权限**：本人或 `accounts.can_review_identity`。文件存 `PRIVATE_MEDIA_ROOT` 私有存储，不经公开 `MEDIA_URL` 暴露，仅经本端点鉴权下载。**响应 `200 OK`**：二进制图片流（`FileResponse`，`Content-Type` 按文件后缀推断，默认 `image/jpeg`）；**错误**：403 非本人且无审核权限；404 记录或磁盘文件不存在。

`GET /auth/identity-reviews/`、`GET /auth/identity-reviews/{pk}/`

**认证**：登录；**权限**：`accounts.can_review_identity`。`pk` 是实名认证通道（`manual`）`Verification` 行的 id（非 `user.id`）。DRF `ReadOnlyModelViewSet`，列表分页（默认页大小 20）；查询参数（仅列表）：`status`（否，`pending` 默认 / `approved` / `rejected`；传空串返回全部）、`ordering`（否，`-moderated_at` = 按最近审核处理时间倒序（无时间的旧驳回行排末尾），已通过 / 已驳回历史用；其余 / 缺省按 `pk` 正序，待审队列用）、`page`（否）。

**响应 `200 OK`**

```json
{
  "count": 1, "next": null, "previous": null,
  "results": [
    {"id": 9, "user_id": 42, "username": "lisi", "real_name": "李四", "identity": "student", "department": "",
     "status": "pending", "verified_at": null, "moderated_at": null, "verified_by": null,
     "proofs": [{"id": 3, "uploaded_at": "2026-09-19T03:00:00+00:00", "url": "/auth/identity-proof/3/"}]}
  ]
}
```

`verified_by` 为 `{"id", "username"}` 或 `null`；`real_name` / `identity` / `department` 取自该用户 `AccountIdentity`（缺行时为空串；`department` 仅教师身份有值：`moral` 德育处 / `sports` 体育组）；`proofs` 为该用户全部证明材料（倒序）。`moderated_at` 为人工通道最近一次审核（通过 / 驳回）的处理时间（旧记录可能为 `null`；`verified_at` 仍只表示通过时间，驳回会清空）。

`POST /auth/identity-reviews/{pk}/approve/`、`POST …/reject/`、`POST …/disable/`

**权限**同队列；请求体可为空（`{}`）；成功返回刷新后的审核记录对象（结构同上）。

| 动作 | 效果 |
|---|---|
| approve | `manual` 通道置 `approved`（记 `verified_at` / `verified_by`），向用户邮箱发通过邮件；通过后本人侧实名资料锁定只读（含之后过期） |
| reject | `manual` 通道置 `rejected`，清 `verified_at`，向用户邮箱发驳回邮件（可在面板重交） |
| disable | 停用账号：`is_active = False` + 立即吊销既有会话（删 Django `Session` 行 + 写 `UserSession.revoked_at` / `revoked_reason=security`），发通知邮件 |

`approve` / `reject` 在 `verification_enabled=false` 时返回 403 `verification_closed`；`disable` 是账号级动作，通道关闭时仍可执行。

### 待办收件箱

`GET /auth/inbox/`

**认证**：已认证（DRF `IsVerified`，未登录 / 未认证 403）；**权限**：—。混合时间线：48 小时内截止的活动债置顶（`end_at` 升序），其余按 `updated_at` 降序；不分页（直接返回全量信封）。私信未读不进待办。

**响应 `200 OK`**

```json
{
  "count": 1, "next": null, "previous": null,
  "results": [
    {"kind": "activity", "reason": "vote", "pinned": true,
     "updated_at": "2026-09-19T02:00:00+00:00", "end_at": "2026-09-20T12:00:00+00:00",
     "activity": {"id": 12, "type": "deliberation", "status": "open", "title": "运动会口号征集"},
     "task": null, "conversation": null}
  ]
}
```

`kind` ∈ `activity` / `task`；`reason` ∈ `vote`（待投票）/ `submit`（待投稿）/ `complete`（待完成）/ `approve_completion`（待验收）/ `approve_claim`（待批认领），判定见 `activities/debt.py` 与 `tasks/debt.py`。`activity` / `task` 为对应模块列表序列化器的完整对象（此处摘录关键字段）：见[活动 API](activities.md)、[任务 API](tasks.md)；`conversation` 恒为 `null`（预留形状）。

### 用户列表

`GET /auth/users/`

**认证**：登录；**权限**：—。供任务表单选人：DRF 分页（页大小 20）+ 可选搜索。查询参数：`search`（否，对 `username` / `profile.nickname` 模糊匹配；空则返回全部激活用户第一页）、`page`（否，越界返回空 `results` 的完整信封）。

**响应 `200 OK`**

```json
{
  "count": 2, "next": null, "previous": null,
  "results": [
    {"id": 7, "username": "zhangsan", "nickname": "张三", "avatar": "/media/avatars/user_7.png"},
    {"id": 8, "username": "lisi", "nickname": "", "avatar": null}
  ]
}
```

仅 `is_active=True` 用户；按 `username, id` 排序。**用户名脱敏（issue #379）**：用户名常形如「学号 + 姓名」，非管理员视角会去掉开头的 4–12 位学号段（如 `20260123 张三` → `张三`），管理员仍看完整用户名（后台处置需要）。**号码型用户名（issue #539，2026-12）**：整串只有数字与 `+ 空格 - ( ) .` 的用户名（如 `+86 138****0081`）对非管理员整串打码、只留末 4 位（`***0081`）；剥学号段后为空的纯数字用户名同样打码，不回退原文。`?search=` 对非管理员**不匹配号码型用户名的原始串**（防数字片段 oracle），昵称匹配不受影响；管理员不受限。

### 他人主页资料

`GET /auth/users/{id}/profile/`

**认证**：登录；**权限**：—（按查看者身份裁剪字段）。`id` 不存在或账号停用 → 404 `{"error": "用户不存在"}`。

已注销账号（`AccountLifecycle.deleted_at` 非空）例外返回**墓碑响应**：`{"deleted": true, "user": {"id", "username": ""}, "profile": {"avatar": null, "nickname": "", "bio": ""}, "role": {"label": "已注销"}, "viewer": {...}}`，不含权限 / 组 / 私密字段（[ADR-0027](../adr/0027-account-deletion.md)）。

**响应 `200 OK`**（本人查看自己的示例；他人查看时省略 ★ 字段）

```json
{
  "user": {"id": 7, "username": "zhangsan", "date_joined": "2026-09-01T01:00:00+00:00", "email": "zs@example.com"},
  "profile": {"avatar": "/media/avatars/user_7.png", "nickname": "张三", "bio": "摄影部部长",
              "birthday": "2007-05-01", "gender": "M"},
  "role": {"label": "用户", "variant": "user"},
  "viewer": {"is_owner": true, "is_admin": false, "is_member": false},
  "permissions": {"can_manage_news": false, "can_manage_tasks": false, "can_assign_task": false, "can_manage_tags": false,
                  "can_change_activity": false, "can_view_feedback": false, "can_review_collections": false,
                  "can_edit_about": false, "can_manage_panoramas": false, "can_manage_exam": false, "can_review_content": false,
                  "can_review_identity": false, "can_force_publish": false, "can_manage_comment_thread": false, "can_mute_user": false,
                  "can_manage_announcement": false, "can_manage_announcements": false,
                  "can_review_password_reset": false, "can_manage_postcard": false, "can_review_postcard": false,
                  "can_manage_songrequest": false, "can_review_songrequest": false, "can_broadcast_songrequest": false,
                  "can_unarchive_songrequest": false},
  "groups": ["信息组"]
}
```

字段可见性（`accounts/visibility.py`）：

- 公开（始终输出）：`user.id` / `username` / `date_joined`、`profile.avatar` / `nickname` / `bio`、`role`、`viewer`。非本人且非管理员视角下 `username` 经 `public_username()` 脱敏（剥学号前缀 / 号码型整串打码，issue #379 / #539）。`viewer.is_member` 表示**被查看者**是否绑定社员名册（所有查看者可见，前端据此显示社员徽标）。**对外徽章（issue #379）**：非本人且非管理员视角下，`admin` / `superadmin` 一律回落为「用户」；只有管理员视角（超管或持 `news.manage_news`）才看到超级管理员显示为「管理员」（ADR-0042）。
- ★ 私密（仅本人，`can_see_private`）：`user.email`、`profile.birthday`、`profile.gender`。
- ★ 敏感（本人或管理员视角，`can_see_sensitive`）：`permissions`、`groups`（组名列表）。管理员视角 = 超管或持 `news.manage_news`。

### 用户内容 tab

`GET /auth/users/{id}/content/`

**认证**：登录；**权限**：—（按查看者身份裁剪可见性）。`id` 不存在或停用 → 404；`type` 非法 → 400 `{"error": "无效的 type"}`。查询参数：`type`（是，`news` / `feedback` / `tasks` / `activities` / `tutorials`）、`page`（否，页大小 15（`CONTENT_LIMIT`）；越界返回空 `results` 的完整信封）。

**响应 `200 OK`**：`{"count": …, "next": …, "previous": …, "results": [ … ]}`（倒序，按类字段如下）

| type | results 单项字段 |
|---|---|
| news | `id` / `title` / `cover_image` / `is_published` / `review_status` / `published_at` |
| feedback | `id` / `title` / `category` / `status` / `created_at` |
| activities | `id` / `title` / `type` / `status` / `review_status` / `created_at` |
| tutorials | `id` / `title` / `review_status` / `created_at` |
| tasks | `id` / `title` / `status` / `priority` / `created_at` |

可见范围：本人全部；他人仅公开项（`news` 还需 `is_published=true`；`feedback` 恒为空；`activities` / `tutorials` 按审核轴公开）。**查看他人任务返回 403** `{"error": "无权查看他人任务"}`。`review_status` 可为 `null`（尚无审核行）。

### 风控挑战（PoW，`/auth/risk-challenge/`）

新风控评分层（`accounts/risk_score.py`，ADR-0053）的 challenge 档（60–79 分）浏览器导航请求会收到挑战页；三个端点均 `AllowAny`：

- `GET /auth/risk-challenge/`：HTML 挑战页（Django 模板 + 内联单文件 gate bundle，无外部请求；「觉之瞳」视觉主题）。页面找 nonce 使 `sha256("<salt>:<nonce>")` 前 `difficulty` bit 为 0，提交到 verify；`difficulty` 取站点策略 `challenge_difficulty`（默认 16，8–24）。页面不展示策略参数（难度 / 通过时长）与内部规则名。
- `POST /auth/risk-challenge/verify/`：JSON `{salt, nonce, difficulty, expires, sig}` → 校验签名、PoW 与防重放（同 salt 只认一次）→ `200 {"ok": true}` 并种 `risk_pass` Cookie（30 分钟；7 天内通过 3 次升级为 24 小时），同一 IP 前缀免挑战。
- `GET /auth/pow-challenge/`：给 `challenge_mode=pow` 的 8 个人机校验入口（注册 / 找回密码 / 重置密码 / 重发认证邮件 / 游客投票 / 明信片登记 / 明信片建议 / 匿名反馈）的前端小部件签发参数 JSON `{salt, difficulty, expires, sig}`（不种 Cookie）；提交凭据时把整段 JSON 作为 `turnstile_token` 传入（一次性）。

挑战页只拦浏览器导航（`Accept: text/html` 的 GET / HEAD，且 `/auth/` `/admin/` `/static/` `/media/` `/api/` 前缀豁免），API fetch 不拦；**throttle 档（80–99）是每分钟额度限流**（每个 IP 前缀每分钟最多 `risk_throttle_rpm` 次匿名非豁免请求，默认 60，超出 429 + `Retry-After` 到下一分钟）；throttle / ban 档只作用于匿名请求（登录用户不计分）。

### 社员身份（[ADR-0025](../adr/0025-member-identity.md)）

`GET /auth/member/`：**认证**登录。本人绑定状态 + 可认领候选。未绑定且认领开关开启时，候选 = 「未绑定且姓名（归一化）与本人 `real_name` 一致」的名册行，仅含 `id` / `name` / `cohort`（**电话、校牌号绝不下发**）；绑定后 `bound` 含 `code`（识别码）/ `card_no`（校牌号，仅本人可见）/ `status`（`active` / `graduated` / `left`）。

**响应 `200 OK`**

```json
{"enabled": true, "bound": null, "candidates": [{"id": 3, "name": "张三", "cohort": 2}]}
```

`POST /auth/member/claim/`：**认证**登录。JSON `{"identity_id": <候选 id>, "phone_last4": "9198"}`。服务端强制「账号 `real_name` == 名册行姓名（归一）」并以**手机号后四位**校验；成功 `200`：`{"message": "认领成功。", "member": {…}}`。

| 状态码 | 场景 |
|---|---|
| 400 | 后四位不匹配 / 姓名不匹配 / 名册行或账号已在别处绑定 / 名册行无电话 |
| 403 | 认领开关关闭：`{"reason": "claim_closed"}` |
| 429 | 失败超限（账号 5 次/时、IP 20 次/天，**只计失败**） |

`GET /auth/member/check/`：**认证**公开。`?c=<识别码>&s=<签名>`。签名不符或码不存在一律 `404 {"found": false}`（语义不可区分，防枚举）；命中返回：

```json
{"found": true, "name": "张三", "cohort": 2, "code": "26020542", "status": "active", "avatar": null}
```

**绝不含**电话 / 学号 / 邮箱；按 IP 限流（60 次/时，计全部请求）→ `429`。签名 = HMAC-SHA256（密钥默认由 `SECRET_KEY` 派生，`MEMBER_QR_SECRET` 可覆盖）截断 16 位 hex——二维码内容如 `https://<站点>/#/v/26020542?s=b7951a1f144d7be0`。

#### 社员查询（首页社团概览）

扫码页靠签名挡枚举，手输查询没有签名串，于是改用**身份分档 + 滚动 24 小时额度**：

| 查询者 | 每 24 小时上限 |
|---|---|
| 未登录（按 IP） | 3 |
| 已登录未认证 | 10 |
| 已认证的非社员 | 20 |
| 社员（已绑定名册行）/ 认证教师 / 管理员 / 超级管理员 | 不限 |

- `GET /auth/member/lookup/`：只读额度，不计次。`{"quota": {"limit": 3, "used": 1, "remaining": 2, "reset_at": "2026-10-29T02:00:00+00:00", "window_hours": 24}}`；`limit=null` 表示不限。
- `POST /auth/member/lookup/`：JSON `{"q": "张三"}`（完整真实姓名）或 `{"q": "26010201"}`（8 位社员编号）。**先扣额度再查**，未命中同样计数（防遍历）；结果与扫码页同源同形。**识别码分级（issue #379）**：姓名 / 裸码查询只有**已认证**查询者拿到完整 `code`，匿名 / 未认证一律脱敏为 `"******01"`（只留末 2 位）；12 位签名载荷本身即持码人出示，仍返回完整码。

```json
{"found": true, "results": [{"name": "张三", "cohort": 1, "code": "26010201", "status": "active", "avatar": null}], "quota": {"limit": 3, "used": 1, "remaining": 2, "reset_at": "2026-10-29T02:00:00+00:00", "window_hours": 24}}
```

姓名必须**完全一致**（不做前缀 / 模糊匹配，否则等于交出整本名册）；同名多行全部返回（上限 20 条）。`found=false` 时 `results` 为空数组。

**12 位条码载荷（免额度通道）**：`{"q": "260205002357"}` —— 工牌条形码内容 = `6 位唯一键 + 6 位十进制短签名`（见 [ADR-0025](../adr/0025-member-identity.md) 文末增补）。签名即证明，所以这条路**不消耗 24 小时额度**：现场一个人要连扫几十上百张工牌，按额度走三步就卡住了。防枚举改由端点级 IP 频控兜底（`member_lookup_per_ip_per_hour`，默认 300/时）——签名空间 10⁶，配上它没有可行的遍历路径。响应形状与上面相同（`results` 命中 0 或 1 条）；签名不符与唯一键无对应行**同为 `found=false`**（语义不可区分）。

| 状态码 | 场景 |
|---|---|
| 400 | 空查询：`{"error": "请输入真实姓名或社员编号。"}` |
| 429 | 额度用尽：`{"error": "查询次数已达上限（每 24 小时最多 N 次），请稍后再试。", "quota": {…}, "retry_after": 3600}` |
| 429 | 12 位条码载荷频控超限：`{"error": "请求过于频繁，请稍后再试。"}`（`member_lookup_per_ip_per_hour`，计全部载荷查询） |

#### 我的设备（社员）

`GET /auth/member/equipment/` / `POST /auth/member/equipment/` / `PATCH`、`DELETE /auth/member/equipment/{id}/`

**认证**：登录；**权限**：账号已绑定社员名册（在册 / 已毕业 / 已退社均可）。非社员 403 `{"error": "仅社员可以登记设备。", "reason": "members_only"}`。

- `GET` → `{"limit": 30, "items": [{"id", "name", "created_at", "updated_at"}]}`（按添加时间倒序）。
- `POST` JSON `{"name": "相机"}`：物品名去首尾空白后 1–100 字；每人最多 30 项，超限 400。
- `PATCH /auth/member/equipment/{id}/`：改名（同样 1–100 字）；`DELETE`：删除自己的条目（`{"ok": true}`）。别人的条目按不存在处理（404），不泄露是否存在。

只存**物品名**（供社团活动调配参考），不收集型号 / 数量 / 照片。与账号安全中心的「登录设备」（`AccountDevice`）是两回事；数据仅本人与管理员可见。


### 安全验证（Step-up，[ADR-0026](../adr/0026-stepup-verification.md) · [ADR-0043](../adr/0043-stepup-factor-registry.md)）

`GET /auth/stepup/`：**认证**登录。可选 `?scope=<scope>` 按操作过滤（如 `?scope=manage_totp`）。返回：

```json
{
  "scopes": {"change_password": "修改密码", "manage_questions": "管理安全问题", "change_email": "换绑邮箱", "delete_account": "注销账号", "manage_devices": "管理登录设备", "manage_totp": "管理动态口令"},
  "factors": [
    {"key": "totp", "label": "动态口令", "hint": "6 位动态码", "sends_code": false},
    {"key": "email", "label": "邮箱验证码", "hint": "6 位邮箱验证码", "sends_code": true},
    {"key": "question", "label": "安全问题", "hint": "答案", "sends_code": false},
    {"key": "recovery", "label": "恢复代码", "hint": "10 位恢复代码", "sends_code": false}
  ],
  "email": {"available": true, "address": "z****@qq.com", "cooldown_remaining": 0},
  "questions": {"configured": true, "count": 2},
  "grant_ttl": 600
}
```

`factors` 只含该账号当前**可用且未被该 scope 排除**的方式，顺序即展示顺序：动态口令 → 邮箱验证码 → 安全问题 → 恢复代码（「管理动态口令」时不含动态口令）。新增方式由后端注册表下发，前端不写死选项。

`POST /auth/stepup/email/send/`：**认证**登录。发 6 位验证码到**已绑定邮箱**（`User.email`，2026-12-25 解构后不再要求邮箱认证通道通过）。`400 email_unavailable`（未绑定邮箱）；`429`：60 秒冷却（`reason: cooldown` + `retry_after`）或账号 / IP 小时上限；成功 `{"message": "验证码已发送，请查收邮件。"}`。

`POST /auth/stepup/verify/`：**认证**登录。`{"method": "totp"|"email"|"question"|"recovery", "scope", …}`——`totp` / `email` / `recovery` 传 `code`，`question` 传 `question_id` + `answer` → `{"grant", "expires_in": 600, "message"}`。错误统一 `400`，文案分四类：未知方式「未知的验证方式。」、该操作不允许「「X」不能用于当前操作，请换一种方式。」、账号不具备「「X」当前不可用。」、校验失败（「验证码错误或已过期。」/「答案不正确。」等）。grant 是签名令牌（账号 + scope + 时间戳、10 分钟）；**受保护端点**凭请求头 `X-StepUp-Grant` 复用。

`GET/POST /auth/stepup/questions/`：**认证**登录。GET 返回 `{bank, mine}`（题库 + 本人已设，只出题干）；POST `{"items": [{"key","answer"}], "password"?}`：**首次设置需 `password`（登录密码）**，之后更换 / 清除（`items: []`）需 grant（缺 → `403 step_up_required`）。

`GET /auth/stepup/events/`：**认证**登录。本人最近 20 条验证记录（`scope` / `scope_label` / `method` / `result` / `ip` / `created_at`）；`method` ∈ `totp` / `email` / `question` / `recovery`（`email` 的旧记录可能为 `email_code`）。

**受保护端点契约**：`POST /auth/profile/change-password/`（原密码 ＋ grant `change_password`）、`POST /auth/verification/email/bind/`（换绑 grant `change_email`；**首次绑定不拦**）、`DELETE /auth/devices/<id>/`（grant `manage_devices`）、`DELETE /auth/totp/<id>/` 与 `POST /auth/recovery-codes/`（grant `manage_totp`，**验证方式不能用动态口令本身**）缺令牌时返回 `403 {"error": "需要先完成安全验证。", "reason": "step_up_required", "scope": …}`——前端按 reason 跳 `/#/verify?action=<scope>&next=…`，完成后回跳重试。
