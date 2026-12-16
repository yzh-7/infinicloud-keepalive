# 使用文档

[English](USER.md) | 中文

首次部署前读本文：从零到「每天自动保活 + 失败知道」，约 10 分钟。设计原理见[设计文档](DESIGN.zh.md)。

## 前置条件

| 需要 | 说明 |
|---|---|
| 1 个 GitHub 账号 | 免费版私库 2000 分钟/月 ubuntu runner（公库不限量）。本工作流 2 个作业：正常每天 3–4 分钟（≈100–120 分钟/月），最坏（Passcode 三轮重试）每天 ~40 分钟（≈1200 分钟/月）——都在额度内 |
| 1 个 InfiniCLOUD 账号 | 要保活的账号 |
| （可选）WebDAV 凭据 | 想要额外的存储使用痕迹才需要，见 [WebDAV 探活](#webdav-探活) |

## 部署到 GitHub Actions

### 建仓推代码

```bash
cd infinicloud-keepalive
git remote add origin git@github.com:<你的用户名>/infinicloud-keepalive.git
git push -u origin main
```

仓库 public/private 都行——密码只存在 GitHub Secrets（加密存储），仓库里没有。
注意：免费计划下私库的 `on: schedule` **不会触发**（GitHub 官方规则：cron 只对
公库或付费计划生效，不是延迟问题）——私库就每天手动 **Run workflow** 一次；公库则全自动。

### 配置 Secrets

仓库页 → **Settings → Secrets and variables → Actions → New repository secret**：

| Name | 示例值 | 必填 |
|---|---|:--:|
| `INFINICLOUD_ACCOUNTS` | `zhangsan:pass1234`（多账号逗号分隔：`a:1, b:2`） | 必填 |
| `INFINICLOUD_WEBDAV_URL` | `https://xxx.infini-cloud.net/xxx/`（Apps Connection 页面给的 WebDAV 根地址） | 可选 |
| `INFINICLOUD_WEBDAV_USER` | WebDAV 用户名 | 可选 |
| `INFINICLOUD_WEBDAV_PASS` | WebDAV 密码（可能与账号密码不同） | 可选 |
| `INFINICLOUD_IMAP_AUTH` | QQ 邮箱授权码（16 位，不是邮箱登录密码，生成方法见 [邮件 Passcode](#邮件-passcode)） | 服务端触发邮箱 Passcode 时必填 |
| `INFINICLOUD_IMAP_USER` | 收码的邮箱地址（= 账号邮箱，完整地址） | 配了 AUTH 就必填（缺了启动即报错） |
| `INFINICLOUD_IMAP_HOST` | 默认 `imap.qq.com:993`，非 QQ 邮箱才填 | 可选 |

所有 Secrets 统一带 `INFINICLOUD_` 前缀，方便这个仓库将来再放别的服务的
Secrets 时按前缀分区。只填 `INFINICLOUD_ACCOUNTS` 也能用：那时只做登录保活，
自动跳过 WebDAV 探活。

**多个账号**：全部写进同一个 `INFINICLOUD_ACCOUNTS`，逗号分隔。每个账号用
独立 Session、独立 cookie 池，一个账号失败不影响其他账号；WebDAV 探活是全局
一次（一个 WebDAV 凭据），对应主账号即可。

### 手动验证一次

仓库页 → **Actions** 标签 → 选 *InfiniCLOUD Keep Alive* → **Run workflow**。
成功的日志结尾是：

```text
[你的账号] ✓ 登录成功，账号已保活
全部完成
```

### 配置失败通知（一次性）

- **手机 App / 通知收件箱**：默认就生效，失败 run 会进 GitHub 通知
- **邮件**：仓库页右上角铃铛图标 → **Customize** → Email 区把 **Builds** 设为 *All activity*

之后什么都不用做：cron 每天北京时间 02:00 自动执行；失败时 GHA 标红，通知自动来。

## 本地运行（调试用）

```bash
pip install -r requirements.txt

# 环境变量方式（INFINICLOUD_ 前缀优先；无前缀同名变量本地裸跑也认）
INFINICLOUD_ACCOUNTS="a:1" python3 keep_alive.py

# 本地配置文件方式（config.json 已 gitignore，密码不会入库）
python3 keep_alive.py --list                 # 只列出账号
python3 keep_alive.py --accounts a          # 只跑指定账号
python3 keep_alive.py --no-probe           # 跳过 WebDAV 探活
```

config.json 格式：

```json
{
  "accounts": [{"id": "a@x.com", "password": "1"}],
  "webdav": {"url": "https://...", "user": "a", "password": "1"},
  "mail": {"host": "imap.qq.com:993", "user": "a@x.com", "auth": "16 位授权码"}
}
```

单元测试（离线，不碰网络）：

```bash
python3 -m unittest discover -s tests -v
```

## WebDAV 探活

**为什么**：官方 2026-05 公告会处理「长期不活跃」账号，但没说「活跃」按什么算。
登录只是「进门」，真正访问存储才算「使用」。脚本在登录成功后对 WebDAV 根目录发一次
`PROPFIND`（只读，207 即通过），不创建、不修改任何文件。

**凭据在哪拿**：登录官网 → My Page → **Apps Connection** 页面，会列出
WebDAV 的 URL / 用户名 / 密码（密码可能与账号密码不同，也可以自己改）。

## 邮件 Passcode

**2026-12 起**，InfiniCLOUD 登录在提交账号密码后可能弹出**邮箱 Passcode** 环节
（Keycloak OTP，验证码发到账号邮箱）。脚本通过 IMAP 自动收取这封邮件并回填：

1. 登录 QQ 邮箱（mail.qq.com）
2. **设置 → 账户 → POP3/IMAP/SMTP 服务 → 开启 IMAP 服务**（需短信验证）
3. 点击「生成授权码」，得到一个 **16 位授权码**（不是 QQ 密码，也不是邮箱登录密码）
4. 把它填进 `INFINICLOUD_IMAP_AUTH`（本地则写 config.json 的 `mail.auth`）

取码行为：登录脚本每 10 秒扫一次 INBOX 最新 10 封邮件（全量搜索取最新、按发件人/主题匹配
InfiniCLOUD；不依赖 QQ 不可靠的 SINCE 过滤），最长等 600 秒；**整个窗口复用一条 IMAP 连接**
（每 10 秒只重新搜索取信、不重新登录——QQ 对 IMAP 登录有频控，每轮都登录会把自己限死）；
只读 INBOX，不删邮件。未配置授权码时，若服务端要求 Passcode，脚本会在第 3 步报明确错误并退出 1。

## 排障

### 按退出码

| 退出码 | 含义 | 首先检查 |
|:--:|---|---|
| 1 | 有账号登录失败 | 日志里的「第 N 步失败」（下表）；先在手机浏览器手动登录一次官网确认流程是否变化 |
| 2 | 登录成功但 WebDAV 探活失败 | 401 → `INFINICLOUD_WEBDAV_PASS` 填错；5xx/超时 → 服务端或网络 |
| 3 | 配置错误 | `INFINICLOUD_ACCOUNTS` Secret 没配或格式不对（必须是 `id:password`） |

### 按失败步骤

日志会打印 `第 N 步`，当前 5 步，第 3 步仅在服务端要求邮箱 Passcode 时发生。

| 步骤 | 现象 | 可能原因 |
|:--:|---|---|
| 1 | SSO 入口没落到登录表单页 | SSO 入口地址变了；或登录页改版到没有 password 表单（看 HTML） |
| 2 | POST 表单后既没拿到 302 也没进 Passcode 页 | 密码错；或表单加了新字段/人机验证（日志会列出当前表单字段名，对着加） |
| 3 | 邮箱 Passcode 环节失败 | 1) 没配 `INFINICLOUD_IMAP_AUTH`（或配了 AUTH 没配 USER——启动时即报「配了取码授权码…但没配邮箱地址」）；2) 600 秒内没等到**新**验证码邮件——发码邮件的 SMTP 送达可能滞后 5 分钟以上（码本身 15 分钟有效，窗口已预留）；若此前短时间反复请求过码，服务端也可能暂时不新发，冷却一段时间再重跑；3) 邮件格式变了、或 IMAP 凭据错（日志会列出收件箱主题） |
| 4 | 302 跳转链异常 | 跳转中断（非 200/30x）、超过 8 跳、或又落回登录表单 |
| 5 | 被弹回登录页 | 凭据错误或登录态没建立 |
| 0 | 网络异常 | 偶发网络问题（重试后仍失败）；GHA runner 出口 IP 被限流 |

### 常见疑问

- **GHA 显示红色是不是脚本坏了？** 是设计如此：任何失败都返回非零退出码，红色 = 该去看通知/日志了；绿色 = 一切正常。
- **cron 没在精确 02:00 触发？** 公库：免费 GHA 的 schedule 有延迟（可能晚几分钟到半小时），对保活场景无所谓。**私库 + 免费计划：不会触发**（GitHub 官方规则，`on: schedule` 只对公库或付费计划生效）——每天手动 **Run workflow**，或把仓库转 public。
- **配额够吗？** 私库免费版 2000 分钟/月；本工作流正常 ~120 分钟/月（2 个作业、每天 3–4 分钟），最坏 ~1200 分钟/月，都在额度内。公库不限量。额度 1 号重置。
- **仓库长期没 push 时 cron 可能不触发？** GitHub 已知行为：长期无活动的仓库，schedule 任务可能被跳过。平时每月手动 Run 一次（或 push 一下）即可保持活性。
- **会限流/被封吗？** 官方对「不活跃」有处理，对保活频率没有文档承诺；每天 1 次是温和的。多账号之间脚本自动间隔 2 秒。
- **密码安全？** 密码只存在于 GitHub Secrets（加密）和本地 gitignore 的 config.json 里，仓库文件本身可以完全公开。
- **官方 2026-07-07 换过认证系统**（强制重置密码），**2026-12 SSO 迁到了 Keycloak**，并在 2026-12 加入了**邮箱 Passcode** 环节（见 [邮件 Passcode](#邮件-passcode)）（`sso.infinicloud.com`）。如果某天突然全挂，优先怀疑服务端流程又变了；登录表单是运行时解析的，字段名变化（如 `id`→`username`）脚本会自动跟随。

## 日常运维节奏

| 频率 | 动作 |
|---|---|
| 每天 | 什么都不用做（cron） |
| 收到失败通知 | 看 GHA 日志的失败步骤 → 按[按失败步骤](#按失败步骤)表处理 |
| 每季度 | 手动 Run 一次确认流程还活着；顺便看看官网有没有改版 |
| 网站大改版后 | 更新 `SVC` 表 + 步骤标记 → 跑单测 → 手动 Run 验证 |
