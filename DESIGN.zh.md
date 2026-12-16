# 设计文档：InfiniCLOUD OAuth2 登录保活

[English](DESIGN.md) | 中文

在改动登录流程之前读本文。假定你熟悉 OAuth2 网页流程与 GitHub Actions；日常使用见[使用文档](USER.zh.md)。

本文说明这套保活脚本的设计取舍：哪些是「服务端事实」（会随官方改版而变）、哪些是稳定设计
（不随官方改版而变），以及每个异常路径对应什么运维动作。使用见[使用文档](USER.zh.md)。

## 目标与非目标

**目标**

1. 让被保活账号**永远有成功的登录会话**（session cookie 不过期）；
2. 让「活跃」有证据：每天一次**真实访问存储服务端**（WebDAV 根目录 PROPFIND），而不只是「开门」；
3. **零常驻成本**：没有本机 cron、没有 Docker、没有自建服务器，跑在 GitHub Actions 上；
4. **失败必须可见**：任何一步失败 → 非零退出码 → GHA run 标红 + 通知。

**非目标**

- 不做文件同步/挂载（那是 rclone 的领域，本仓库只管「保活」）；
- 不做推送通知服务（邮件/微信等走 GHA 自带通知，脚本保持纯净）；
- 不存用户文件，不产生任何写入操作（PROPFIND 是只读的）。

## 为什么是 OAuth2 登录而不是 WebDAV-only

**核心问题**：InfiniCLOUD 的 WebDAV 服务端**不校验密码**（它信任已存在的 session 凭据），
所以「定期 WebDAV 探活」不能替代「定期登录」——session 过期后 WebDAV 探活只会 401，而 401 不会刷新 session。

**结论**：保活的原子动作是**一次完整的 OAuth2 登录流程**（产生新 session cookie），
WebDAV PROPFIND 是附加的「存储使用痕迹」，两者都做了才算完整保活。

登录流程（**服务端事实**；`SVC` 表只集中存放「入口」级端点，表单细节运行时解析）：

1. `GET https://infini-cloud.net/en/modules/teracloudsso/`（跟随 302）→ 200 登录表单页
   （2026-12 起 SSO 后端为 Keycloak：`sso.infinicloud.com/realms/one`；表单字段
   `username`/`password` + 隐藏项 `rememberMe`/`credentialId`，action 带 `session_code`；
   旧版表单字段是 `id`/`password`，两者都能解析）
2. `POST` 解析出的 form action `{username: 账号, password: 密码, 隐藏/复选字段原样保留}`
   → 302 进入授权跳转链（旧行为）→ 或 200 + 邮箱 Passcode 表单（`kc-otp-login-form`，2026-12 新增）
3. 【仅当 2 落到 Passcode 表单】IMAP 收取账号邮箱里的验证码并回填提交
   （IMAP 授权码 `INFINICLOUD_IMAP_AUTH`；10 秒轮询、最长 600 秒、扫 INBOX 最新 10 封，只读不删）
4. 跟随 302 跳转链（≤ `MAX_REDIRECTS = 8` 跳；链中 200 若含 password 表单 = 被踢回登录页；
   非 200/30x = 断链）
5. `GET https://infini-cloud.net/en/modules/mypage/usage/`
   → 200 + HTML 含 "My Page / Logout / user_id / usage" 中任一标记

**第 5 步是关键设计点**：前 4 步成功只证明「流程走通了」，被弹回登录页也算 302 链路完整。
只有请求一个**受保护的 My Page 页面**并验证返回 HTML 特征，才能证明 session 真的建立了。
这一步就是「验证第 2 步是否被官方改了」的安全网。

**Passcode 泛化解析**（`_find_otp_form` + `_extract_otp_code`）：第 3 步的表单定位与取码都按结构
而非文案——表单里出现 `name="emailCode"` 的 input 即识别为 Passcode 表单；验证码优先取紧邻
passcode/verification/otp 关键词的 6 位码，否则取全文唯一的 6 位数字（2026-12 审计收紧为 6 位：
同窗的 4/5/7/8 位数字更可能是订单号/追踪号，误提交会触发服务端冷却）。邮件标题/正文改版
只影响「关键词表」，不影响流程。

**表单泛化解析**（`_find_login_form`）：不写死字段名。找第一个含 `type=password` 的 `<form>`，
隐藏/复选/单选/提交字段的值原样进 payload；用户名/密码字段名在候选表
（`USERNAME_FIELDS`、`password`）里匹配，匹配不到就报「表单改版」并列出当前输入框名——
适配时只看日志，不用翻代码。2026-12 的 Keycloak 迁移（`id`→`username`、新 SSO 域、
新隐藏字段）就是靠这个机制**零代码**跟上的。

## 异常路径矩阵

每一步失败 → `LoginFailed(step, reason)` 或 `ProbeFailed` → 带退出码的 `main` 返回 → GHA run 标红。

| 失败点 | 异常 | 退出码 | 典型原因 | 修复点 |
|:--:|---|:--:|---|---|
| 网络 | `LoginFailed(0)` | 1 | runner 出口 IP 被限流、DNS 抖动 | 直接重跑；持续则检查 GHA 出口 IP |
| 步骤 1 | `LoginFailed(1)` | 1 | SSO 入口变更；或登录页改版到没有 password 表单 | `SVC["sso_entry"]`；看 HTML 找新表单 |
| 步骤 2 | `LoginFailed(2)` | 1 | 凭据错；或表单加了新字段/人机验证（日志列出当前表单字段名） | 密码核对；新字段加进 payload |
| 步骤 3 | `LoginFailed(3)` | 1 | 没配 IMAP 授权码；或 600 秒内没收到/没解析到验证码（邮件格式变、IMAP 凭据错） | 按[邮件 Passcode](USER.zh.md#邮件-passcode)生成授权码；看日志里列出的今日邮件主题 |
| 步骤 4 | `LoginFailed(4)` | 1 | 跳转链断（非 200/30x）、超 8 跳、或落回登录表单 | 对照官方当前流程调整 |
| 步骤 5 | `LoginFailed(5)` | 1 | 被弹回登录页（凭据错/登录态失效） | `oauth_login` 第 5 步 marker 列表 |
| WebDAV | `ProbeFailed` | 2 | 401 = 凭据错；5xx = 服务端 | `INFINICLOUD_WEBDAV_PASS` Secret / 服务端状态 |
| 配置 | `SystemExit` | 3 | `INFINICLOUD_ACCOUNTS` 没配或格式错 | GitHub Secrets |

**设计取舍**：

- **单账号失败不中断**：多账号时某账号失败 → 记入 `failed`，继续下一个，
  全部跑完再整体退出（方便一次日志看清全貌）。
- **退出码三档**而不是全 1：区分「登录挂了」和「WebDAV 挂了」，运维时先看退出码就知道不用翻全部日志。
- **第 5 步 unknown markers 不报错**：HTML 特征列表会过时，宁可打 WARNING 人工确认，也不误杀（假阴性比假阳性代价高）。
- **Passcode 是条件步骤**：服务端没要求时第 3 步直接跳过，IMAP 凭据可以不配；
  要求了但没配则报明确错误（不会静默失败到第 4/5 步）。

## 部署形态

### 为什么 GitHub Actions 而不是本机 cron

| 维度 | GHA | 本机 cron / Docker |
|---|---|---|
| 无常驻成本 | 是——私库 2000 免费分钟/月（公库不限量），本工作流正常 ~3–4 分钟/天（最坏 ~40） | 否——机器要 24h 在线 |
| 多设备可用 | 是——仓库放哪都行，手机也能看 run 状态 | 否——绑死一台机器 |
| 失败可见性 | 是——run 标红 + 通知收件箱/邮件 | 要自己接通知 |
| 密码安全 | 是——存在 Secrets（加密） | 明文在 crontab/Dockerfile 里 |
| 时区 | `CRON_TZ: Asia/Shanghai` + `0 2 * * *`，直接按北京时间写 | 同 |

**唯一代价**：依赖 GHA runner 出口 IP 不被官方限流（目前未观察到）。

## 网络栈

1. **`LegacyTLSAdapter`**：InfiniCLOUD 的 CDN 节点 OpenSSL 配置较严，
   默认 Python `ssl` 上下文握手失败（上游同样处理过）。
   方案：给 `HTTPSAdapter` 注入自定义 SSL 上下文（SECLEVEL=1、禁 SSLv2/v3、最小 TLSv1.2），
   **只改 TLS 参数，不关证书校验**（macOS 缺系统根证书时走 certifi 兜底）。
2. **每账号独立 `Session` + 独立 cookies**：账号间互不干扰；一个账号
   401/异常不会污染下一个账号的连接池。

**重试**：`urllib3.Retry(total=3, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504))`，
只对幂等的 GET 生效；POST（登录）不自动重试——登录成功是**恰好一次**语义，重试可能重复创建 session。

## 维护清单

按「改动成本」从高到低：

| 会变的东西 | 在代码里的位置 | 怎么发现它变了 |
|---|---|---|
| SSO 入口 / My Page 地址 | `SVC` 表（文件顶部，集中，只有 2 项） | 步骤 1/4 失败 |
| 登录表单字段（`_find_login_form` 泛化解析，通常**不用改**） | `USERNAME_FIELDS` 候选表 + 解析器 | 步骤 2 失败且日志列出了表单字段名 |
| 邮箱 Passcode 邮件格式 | `_extract_otp_code` 关键词表 + `OTP_SUBJECT_RE`/`OTP_SENDER_RE` | 第 3 步超时报错并列出今日邮件主题 |
| IMAP 端点/凭据 | `INFINICLOUD_IMAP_HOST/USER/AUTH` Secrets | 第 3 步取码失败 |
| My Page 成功标记 | `oauth_login` 第 5 步的 marker 列表 | 第 5 步打 WARNING |
| WebDAV 凭据 | `INFINICLOUD_WEBDAV_*` Secrets | 探活返回 401 |

官方 **2026-07-07 换过认证系统**（强制重置密码），**2026-12 又迁了 SSO 后端（Keycloak）**，
**2026-12 又加入了邮箱 Passcode 环节**，所以这个维护清单要当作日常维护项；
泛化解析把大部分改版成本降到了「看日志」级别。

## 测试策略

| 层 | 工具 | 覆盖 | 成本 |
|---|---|---|---|
| 离线单测 | `unittest` + `unittest.mock` | 74 用例：每步 200/302 分支、登录表单解析（Keycloak 版/旧版/无密码表单/相对 action）、Passcode 表单解析/取码正文解析/IMAP 配置、跳转链异常、PROPFIND 状态码映射、`ACCOUNTS` 解析边界、退出码、TLS 参数 | 0（不碰网络） |
| 冒烟 | GHA manual trigger | 真实网络 + 真实账号 | 每天自动 |

**单测里 mock 的是 `requests.Session`，不是 `requests` 本身**：
这样 `new_session()` / `Retry` / `LegacyTLSAdapter` 的真实构造逻辑也走一遍，
只有「HTTP 发生」这一步被截断。

## 安全模型

- 密码**只存在于** GitHub Secrets（平台加密）和本地 gitignore 的 `config.json`；仓库代码可完全公开。
- 脚本**不持久化**任何密码（GHA runner 是无状态的，每 run 全新容器）。
- WebDAV PROPFIND 是**只读**操作，不产生文件、不产生费用。
- **多账号隔离在代码层**：每账号独立 Session/cookie 池，一个账号失败不影响其他账号；
  但多账号通常共享同一条 `INFINICLOUD_ACCOUNTS` Secret，**该 Secret 泄露的影响面是里面的全部账号**
  ——需要更强隔离就按账号拆分 Secrets、分仓部署，配 `--accounts` 各跑各的。
- **WebDAV 探活仅 https**：`probe_webdav` 发请求前校验 scheme，非 `https://` 的 URL
  直接 `ProbeFailed`——Basic 凭据不会走明文（2026-12 审计加固）。
- **取码关键词窗口只认 6 位**：订单号/追踪号等其它位数的数字不进候选，
  防误提交触发服务端冷却（2026-12 审计加固）。
