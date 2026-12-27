# ADR-0047：统一设备令牌（device_token）与发号风控

- **状态**：已采纳（2026-11-29）
- **取代**：`X-Device-Id`（前端 UUID）与 `club_device`（服务端 Cookie）两套并行标识
- **相关**：ADR-0014（问卷独立）、ADR-0019（公开受众投票）、ADR-0028（多端登录）、ADR-0029（账号安全中心）
- **实现**：PR #405

## 背景

同一件事（「这台设备是谁」）此前有两套互不兼容的实现：

| | `X-Device-Id` | `club_device` |
|---|---|---|
| 生成方 | 浏览器 JS | 服务端 |
| 存储 | `localStorage` | Cookie（HttpOnly） |
| 格式 | UUID（36 字符，带连字符） | 32 位小写 hex |
| 校验 | `activities/device.py` UUID 正则 | `accounts/devices.py` `^[0-9a-f]{32}$` |
| 用途 | 匿名问卷去重 / 投票判重 / 报名次数 | 多端登录名额 / `AccountDevice` / 陌生设备挑战 |

后果：

1. **两边的正则互不兼容**——同一个值无法在两侧通用，历史数据也无法映射。
2. **`X-Device-Id` 由客户端任意构造**：脚本每次换一个 UUID 就能绕开「一人一份」，XSS 也能读走。
3. **限流没有统一的设备维度**：`RateLimitPolicy` 里多数键是 `per_ip` / `per_user`，只有问卷上传一处按 `X-Device-Id` 计数。
4. 新增一个需要「设备身份」的功能时，作者必须二选一，选错就会在另一侧失效。

## 决策

1. **全站只保留一个设备标识 `device_token`**，由服务端签发、HMAC 签名、HttpOnly Cookie 承载。
2. **`X-Device-Id` 与 `club_device` 全部弃用**：前端不再生成、不再发送设备头；服务端不再读取旧 Cookie（仅在响应阶段主动删除）。
3. **接受一次性的「全部设备变陌生」**：旧设备记录标 `retired_at` 退出信任判定，用户下次登录按陌生设备处理（有二次验证方式的会挑战一次；没有的豁免放行并保持陌生）。
4. **发号本身纳入风控**：每 IP 每日新签发数量有上限，超限仍签发但标记 `over_limit`，交业务层加严。
5. **风控先观察后拦截**：上线首周只记录风险标记，不改变响应。

### 令牌形状

```
device_token = <id>.<sig>
id  : 32 位小写 hex（secrets.token_hex(16)，128 bit）
sig : 16 位小写 hex（HMAC-SHA256(key, "device-token:v1:" + id) 的前 8 字节）
cookie 总长 49 字符
```

- DB 只存 **id 部分**：`UserSession.device_id` / `AccountDevice.device_id` 均已有 64 字符容量，签名不落库。
- 不用 `django.core.signing.dumps()`：它把时间戳编进值里，同一设备每次重签都不同，设备身份会漂移。分段拼接在 id 不变时签名稳定。
- 签名密钥独立于 `SECRET_KEY`（`DEVICE_TOKEN_SIGNING_KEY`）；缺失时从 `SECRET_KEY` 派生作回退，避免「升级忘了加 env」直接变成整站不可用。

### 中间件

`accounts.middleware.DeviceTokenMiddleware`，位置在 `MultiDeviceSessionMiddleware` 之前：

- 读 Cookie → 验签 → `request.device_token`（**请求阶段**赋值，首访即提交也能拿到）
- 无 / 非法 → 生成 + 写台账 + 发号计数 → 响应阶段 `Set-Cookie`
- 删除旧 `club_device` Cookie
- 挂 `request.device_token_issued` / `device_token_over_limit` / `device_token_revoked` / `device_risk_flags`

**限流不放在中间件**：DRF throttle 有 per-view 粒度、动态配额与统一 429 形状；中间件只负责「让每个请求都有一个可信的设备号」。

### 匿名写端点的稳定性检查

`request.device_token_issued` 为真（本次请求刚签发）时，匿名写端点返回 400「请刷新页面后重试」。

这是旧行为「缺 `X-Device-Id` → 400」的等价替代：正常用户先加载页面（响应种下 Cookie）再提交；脚本直接 POST 拿不到稳定令牌。没有这条，每次换一个新令牌就能绕过「一人一份 / 最多 5 次」。

覆盖的端点：`activities` 的 `respond` / `vote` / `survey_upload`，`recruitment` 的提交。

### 数据模型

新表 `accounts.DeviceToken`：`token_id` / `issued_at` / `issued_ip` / `issued_ua_hash`（2026-12-25 起改为 `issued_ua_family`，见文末） / `over_limit` / `risk_flags` / `revoked_at`。

只记**签发**，不记每次请求（活跃度走缓存）。台账写入有硬上限（`2 × 日配额`），防止爬虫每次清 Cookie 把表灌满。

### 风控信号

| 规则 | 判据 | 标记 |
|---|---|---|
| R1 同 IP 新令牌爆发 | 同 IP 每小时签发数 ≥ 阈值 | `new_token_burst` |
| R2 同令牌 IP 跳变 | 同令牌每天出现的 IP 数 > 阈值 | `ip_hop` |
| R3 同 IP + 同令牌高频 | 由 throttle 层计数 | 直接 429 |

阈值在 `RateLimitPolicy`：`device_token_issue_per_ip_per_day`（默认 10）、`new_token_burst_per_ip_per_hour`（5）、`device_ip_hop_per_day`（15）。`device_risk_enforce_enabled` 已于 2026-12-04 取消影子期时删除——设备风险标记仍记录，封禁由 `RiskGuardMiddleware` 的 R6 规则统一执行（总闸 `RISK_BAN=0`）。

## 后果

### 正面

- 前端不再有设备标识代码（删 `deviceId.ts` 与请求头注入），CORS 白名单少一项。
- HttpOnly：XSS 读不到、也伪造不了稳定令牌。
- Safari ITP 的 7 天清理只针对 script-writable storage（`localStorage` / `document.cookie`），服务端 `Set-Cookie` 不受影响——匿名额度在 iOS 上更稳。
- 设备维度限流自动统一：所有消费点都调 `device_id_from_request()`，改一处实现即可。
- 发号台账让「批量获取身份」第一次变得可观测。

### 负面 / 已接受

- **一次性的全校设备重验**：有 2FA 的用户下次登录要挑战一次；没有的豁免放行但设备保持陌生。
- **匿名额度重置一次**：历史 `Ballot.device_id` / `QuestionnaireResponse.dedupe_key` 是 UUID 格式，无法映射到新 id。
- **`AccountDevice` 旧行退役**：保留审计，但不再出现在设备列表与信任判定里。
- **iOS「阻止所有 Cookie」/ 部分隐私模式**下令牌不可用，只能靠 IP 维度。

### 不做的事（硬边界）

- 不绑定 IP：校园网是单一 NAT 出口、手机切网即换 IP，绑定等于误伤全部正常用户。
- 不把签名当作防刷银弹：令牌可丢弃，只有发号限流能抬高成本，而它也能被代理池绕过。
- 不替代 Turnstile / 业务硬约束 / 人工审核。

## 替代方案

**A. 换名不换值（沿用 `club_device` 的值）**——零打扰，但匿名侧 UUID 与账号侧 hex 格式不兼容，本来就要断一次；留着旧值会让两套语义继续纠缠。

**B. 只统一载体、保留两个 cookie**——隐私分层更干净（匿名行为与账号身份不共享标识），但用户明确要求「全部弃用、重新设计」，且两个标识仍要在每个消费点二选一。

**C. 用 `django.core.signing.dumps()`**——时间戳进值，设备身份漂移，「同设备重登不占名额」会失效。

## 迁移

`accounts/migrations/0041` 的 `RunPython`：

1. `UserSession.device_id` 清空（下次请求由中间件回填，否则「同设备重登不占名额」失效）
2. 未消费的 `LoginChallenge` 删除（绑定的是旧值，TTL 仅 10 分钟）
3. `AccountDevice` 全量标 `retired_at`

回滚：代码回滚 + 数据库备份恢复。已签发的令牌在新密钥下全部失效，用户重验一次。

## 验证

- `accounts/tests_device_token.py`：格式 / 验签 / 篡改 / 密钥轮换 / 台账 / 配额 / 硬上限
- 反证：删掉 `DeviceTokenMiddleware` 的 `request.device_token` 赋值 → 匿名写端点的稳定性检查与设备判重用例变红
- 全量：`manage.py test`（2331 条）

## 补充（2026-12-25）：「激活」与未激活令牌回收

**问题**：发号台账里绝大多数是一次性垃圾——扫描器 / 不留 Cookie 的爬虫每个请求都被发一个新令牌、每个都落一行台账。2026-12-25 生产实测：自 11-29 起 6415 行，只有 125 个 token_id 在 `UserSession` / `AccountDevice` 里出现过（下限），98% 从未被用过；`last_seen_at` 字段从建成起没人写（全 NULL）。

**决策**：

1. **激活**：`DeviceTokenMiddleware` 在 Cookie 验签通过（且不是本次新签发）时调 `device_token.note_used(token_id)` → 把 `last_seen_at` 写为当前时间（`last_seen_at IS NULL` 才写，只记首次）。用 `cache.add("devtok:used:<id>")`（30 天）做一次性闸门，避免每请求 UPDATE。
2. **回收**：`device_token.purge_unactivated()` 删除 `last_seen_at IS NULL AND revoked_at IS NULL AND issued_at < now - 1h` 的行，单批 500 行（`GC_BATCH`）。**惰性触发**：挂在 `record_issue()` 上（发号正是表增长的那条路径），`cache.add("devtok:unact:gc")` 每小时最多扫一轮，不新增 cron。
3. 封禁台账行（`revoked_at` 非空）不删；`over_limit` 行照删。1 小时窗口：正常浏览器拿到 Cookie 后同页 XHR 秒级回访，激活无延迟；落在窗口外的「只抓一页不跑 JS」本来也是机器。
4. 管理命令 `manage.py device_token_gc [--all] [--dry-run] [--backfill-used]`：上线一次性清存量 / 手动补跑；`--backfill-used` 先把被 `UserSession` / `AccountDevice` 引用过的令牌回填 `last_seen_at` 再清。
5. Admin 的 `DeviceToken` 列表加 `last_seen_at` 列与「空 / 非空」过滤。

**边界**：删台账行不影响验签（HMAC 自洽）、不影响 `AccountDevice` 信任判定（独立行）、`ua_family` 缺失时 R6 只是不报；丢的只是一条签发审计。**不做**：不按 UA 豁免扫描器（会漏），不删除封禁行。

## 补充（2026-12-25）：UA 家族独立成列

`DeviceToken.issued_ua_hash`（整串 UA 的 sha256）改为 `issued_ua_family`（抹去版本号后的 UA 家族）：R6 比对的本来就是「同令牌的 UA 家族是否变化」，哈希列没有消费方、也无法在后台看懂。迁移 `accounts/0052_device_token_ua_family.py` 从旧哈希回填不了家族、旧行置空（缺失时 R6 不报，符合「缺数据不误杀」）。**同一批**新增已验证搜索引擎爬虫的有限豁免（`accounts/crawler.py` + `crawler_exempt_enabled` 开关，默认只观察）：FCrDNS 验证通过的爬虫只在开关打开后免发设备令牌、免 R2 404 洪水计分。
