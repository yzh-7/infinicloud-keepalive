# 设计文档：InfiniCLOUD OAuth2 登录保活

> 本文说明这套保活脚本的设计取舍：为什么是这种流程、哪些部分是"服务端事实"
> （会随官方改版而变）、哪些是稳定设计（不随官方改版而变），以及每个异常路径
> 对应什么运维动作。使用见 [USER.md](USER.md)。

---

## 1. 目标与非目标

**目标**

1. 让被保活账号**永远有成功的登录会话**（session cookie 不过期）；
2. 让"活跃"有证据：每天一次**真实访问存储服务端**（WebDAV 根目录 PROPFIND），
   而不只是"开门"；
3. **零常驻成本**：没有本机 cron、没有 Docker、没有自建服务器，跑在
   GitHub Actions 上；
4. **失败必须可见**：任何一步失败 → 非零退出码 → GHA run 标红 + 通知。

**非目标**

- 不做文件同步/挂载（那是 rclone 的领域，本仓库只管"保活"）；
- 不做推送通知服务（邮件/微信等走 GHA 自带通知，脚本保持纯净）；
- 不存用户文件，不产生任何写入操作（PROPFIND 是只读的）。

## 2. 为什么是 OAuth2 登录而不是 WebDAV-only

**核心问题**：InfiniCLOUD 的 WebDAV 服务端**不校验密码**（它信任已存在的
session 凭据），所以"定期 WebDAV 探活"不能替代"定期登录"——session 过期后
WebDAV 探活只会 401，而 401 不会刷新 session。

**结论**：保活的原子动作是**一次完整的 OAuth2 登录流程**（产生新 session
cookie），WebDAV PROPFIND 是附加的"存储使用痕迹"，两者都做了才算完整保活。

登录流程（基于公开逆向资料整理的**服务端事实**，代码里的 `SVC` 表即来源）：

```
①  GET  https://login.infini-cloud.net/en/modules/teracloudsso/   → 302（拿 SSO 上下文）
②  GET  Location（/oauth2/authorize?client_id=...）                → 200 登录页（拿 state）
③  POST /oauth2/login/  {client_id, state, user_name, password,
                         response_type=code, scope=all,
                         redirect_uri=https://infini-cloud.net}    → 302 授权跳转
④  GET  Location                                                 → 302 跳 My Page
⑤  GET  https://infini-cloud.net/en/modules/mypage/usage/        → 200 + HTML 含
      "My Page / Logout / user_id / usage" 中任一标记（确认登录态真成立）
```

**第 ⑤ 步是关键设计点**：前三步成功只证明"流程走通了"，被弹回登录页也算
302 链路完整。只有请求一个**受保护的 My Page 页面**并验证返回 HTML 特征，
才能证明 session 真的建立了。这一步就是"验证第 ③ 步是否被官方改了"的安全网。

## 3. 异常路径矩阵

每一步失败 → `LoginFailed(step, reason)` 或 `ProbeFailed` → 带退出码的 `main`
返回 → GHA run 标红。

| 失败点 | 异常 | 退出码 | 典型原因 | 修复点 |
|:--:|---|:--:|---|---|
| 网络 | `LoginFailed(0)` | 1 | runner 出口 IP 被限流、DNS 抖动 | 直接重跑；持续则检查 GHA 出口 IP |
| ① | `LoginFailed(1)` | 1 | 官方 SSO 入口变更 | `SVC["sso_entry"]` |
| ② | `LoginFailed(2)` | 1 | 登录页 HTML 结构变更（拿不到 state） | `_pull_state` |
| ③ | `LoginFailed(3)` | 1 | 凭据错；或官方加了验证码/新表单字段 | `oauth_login` 的 post_form |
| ④ | `LoginFailed(4)` | 1 | OAuth 授权端点变更 | `SVC["authorize_url"]` |
| ⑤ | `LoginFailed(5)` | 1 | 被弹回登录页（凭据错/登录态失效） | `oauth_login` 步骤 5 的 marker 列表 |
| WebDAV | `ProbeFailed` | 2 | 401 = 凭据错；5xx = 服务端 | `INFINICLOUD_WEBDAV_PASS` Secret / 服务端状态 |
| 配置 | `SystemExit` | 3 | `INFINICLOUD_ACCOUNTS` 没配或格式错 | GitHub Secrets |

**设计取舍**：

- **单账号失败不中断**：多账号时某账号失败 → 记入 `failed`，继续下一个，
  全部跑完再整体退出（方便一次日志看清全貌）。
- **退出码三档**而不是全 1：区分"登录挂了"和"WebDAV 挂了"，运维时
  先看退出码就知道不用翻全部日志。
- **第 ⑤ 步 unknown markers 不报错**：HTML 特征列表会过时，宁可打 WARNING
  人工确认，也不误杀（假阴性比假阳性代价高）。

## 4. 部署形态

### 为什么 GitHub Actions 而不是本机 cron

| 维度 | GHA | 本机 cron / Docker |
|---|---|---|
| 无常驻成本 | ✅ 2000 免费分钟/月，本任务 ~1 分钟/天 | ❌ 机器要 24h 在线 |
| 多设备可用 | ✅ 仓库放哪都行，手机也能看 run 状态 | ❌ 绑死一台机器 |
| 失败可见性 | ✅ run 标红 + 通知收件箱/邮件 | 要自己接通知 |
| 密码安全 | ✅ 存在 Secrets（加密） | 明文在 crontab/Dockerfile 里 |
| 时区 | 可写 cron 表达式（`0 18 * * *` UTC = 北京 02:00） | 同 |

**唯一代价**：依赖 GHA runner 出口 IP 不被官方限流（目前未观察到）。

### 网络栈的两个针对性设计

1. **`LegacyTLSAdapter`**：InfiniCLOUD 的 CDN 节点 OpenSSL 配置较严，
   默认 Python `ssl` 上下文 SECLEVEL≥1 会握手失败（上游同样处理过）。
   方案：给 `HTTPSAdapter` 注入自定义 SSL 上下文
   （SECLEVEL=1、禁 SSLv2/v3、最小 TLSv1.2），**只改 TLS 参数，不关证书校验**。
2. **每账号独立 `Session` + 独立 cookies**：账号间互不干扰；一个账号
   401/异常不会污染下一个账号的连接池。

**重试**：`urllib3.Retry(3, backoff 1, 429/500/502/503/504)`，只对幂等的
GET 生效；POST（登录）不自动重试——登录成功是**恰好一次**语义，重试可能
重复创建 session。

## 5. 会随官方改版而变的部分（维护清单）

按"改动成本"从高到低：

| 会变的东西 | 在代码里的位置 | 怎么发现它变了 |
|---|---|---|
| SSO 入口 / authorize URL / client_id | `SVC` 表（文件顶部，集中） | 步骤 1/2/4 失败 |
| 登录表单字段名 | `oauth_login` 的 `post_form` | 步骤 3 失败 + 弹回登录页 |
| My Page 成功标记 | `oauth_login` 步骤 5 的 `markers` 列表 | 第 5 步打 WARNING |
| WebDAV 凭据 | `INFINICLOUD_WEBDAV_*` Secrets | 步骤 0 返回 401 |
| 新增验证码/2FA | 步骤 3 后弹回登录页或返回 200 表单 | 先手动登录一次对比 |

**官方 2026-07-07 换过认证系统**（强制重置密码），所以这个维护清单要
当作常态而非一次性。

## 6. 测试策略

| 层 | 工具 | 覆盖 | 成本 |
|---|---|---|---|
| 离线单测 | `unittest` + `unittest.mock` | 40 用例：每一步的 200/302 分支、state 提取、PROPFIND 状态码映射、`ACCOUNTS` 解析边界、退出码、TLS 参数 | 0（不碰网络） |
| 冒烟 | GHA manual trigger | 真实网络 + 真实账号 | 每天自动 |

**单测里 mock 的是 `requests.Session`，不是 `requests` 本身**：
这样 `new_session()` / `Retry` / `LegacyTLSAdapter` 的真实构造逻辑也走一遍，
只有"HTTP 发生"这一步被截断。

## 7. 安全模型

- 密码**只存在于** GitHub Secrets（平台加密）和本地 gitignore 的
  `config.json`；仓库代码可完全公开。
- 脚本**不持久化**任何密码（GHA runner 是无状态的，每 run 全新容器）。
- WebDAV PROPFIND 是**只读**操作，不产生文件、不产生费用。
- 多账号场景下**一个账号的密码泄露不影响其他账号**（每账号独立 Secrets
  条目 + 独立 Session）。
