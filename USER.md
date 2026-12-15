# 使用文档

面向第一次部署的人：从零到「每天自动保活 + 失败知道」，约 10 分钟。
设计原理见 [DESIGN.md](DESIGN.md)。

---

## 1. 前置条件

| 需要 | 说明 |
|---|---|
| 1 个 GitHub 账号 | 有 Actions 配额即可（免费版 2000 分钟/月，本任务每天约 1 分钟） |
| 1 个 InfiniCLOUD 账号 | 要保活的账号 |
| （可选）WebDAV 凭据 | 想要额外的存储使用痕迹才需要，见 §4 |

## 2. 部署到 GitHub Actions

**① 建仓推代码**

```bash
cd infinicloud-keepalive
git remote add origin git@github.com:<你的用户名>/infinicloud-keepalive.git
git push -u origin main
```

仓库 public/private 都行——密码只存在 GitHub Secrets（加密存储），仓库里没有。

**② 配置 Secrets**

仓库页 → **Settings → Secrets and variables → Actions → New repository secret**：

| Name | 示例值 | 必填 |
|---|---|:--:|
| `INFINICLOUD_ACCOUNTS` | `zhangsan:pass1234`（多账号逗号分隔：`a:1, b:2`） | ✅ |
| `INFINICLOUD_WEBDAV_URL` | `https://xxx.infini-cloud.net/xxx/`（Apps Connection 页面给的 WebDAV 根地址） | 可选 |
| `INFINICLOUD_WEBDAV_USER` | WebDAV 用户名 | 可选 |
| `INFINICLOUD_WEBDAV_PASS` | WebDAV 密码（可能与账号密码不同） | 可选 |

所有 Secrets 统一带 `INFINICLOUD_` 前缀，方便这个仓库将来再放别的服务的
Secrets 时按前缀分区。只填 `INFINICLOUD_ACCOUNTS` 也能用：那时只做登录保活，
自动跳过 WebDAV 探活。

**多个账号**：全部写进同一个 `INFINICLOUD_ACCOUNTS`，逗号分隔。每个账号用
独立 Session、独立 cookie 池，一个账号失败不影响其他账号；WebDAV 探活是全局
一次（一个 WebDAV 凭据），对应主账号即可。

**③ 手动验证一次**

仓库页 → **Actions** 标签 → 选 *InfiniCLOUD Keep Alive* → **Run workflow**。
成功的日志结尾是：

```
[你的账号] ✓ 登录成功，账号已保活
全部完成
```

**④ 配置失败通知（一次性，30 秒）**

- **手机 App / 通知收件箱**：默认就生效，失败 run 会进 GitHub 通知
- **邮件**：仓库页右上角铃铛图标 → **Customize** → Email 区把 **Builds** 设为 *All activity*

之后什么都不用管：cron 每天北京时间 02:00 自动执行；失败时 GHA 标红，通知自动来。

## 3. 本地运行（调试用）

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
  "webdav": {"url": "https://...", "user": "a", "password": "1"}
}
```

单元测试（离线，不碰网络）：

```bash
python3 -m unittest discover -s tests -v
```

## 4. 可选：WebDAV 探活

**为什么**：官方 2026-05 公告会处理「长期不活跃」账号，但没说"活跃"按什么算。
登录只是"进门"，真正访问存储才算"使用"。脚本在登录成功后对 WebDAV 根目录发一次
`PROPFIND`（只读，207 即通过），不创建、不修改任何文件。

**凭据在哪拿**：登录官网 → My Page → **Apps Connection** 页面，会列出
WebDAV 的 URL / 用户名 / 密码（密码可能与账号密码不同，也可以自己改）。

## 5. 排障

### 5.1 按退出码

| 退出码 | 含义 | 首先检查 |
|:--:|---|---|
| 1 | 有账号登录失败 | 日志里的「第 N 步失败」（下表）；先在手机浏览器手动登录一次官网确认流程是否变化 |
| 2 | 登录成功但 WebDAV 探活失败 | 401 → `INFINICLOUD_WEBDAV_PASS` 填错；5xx/超时 → 服务端或网络 |
| 3 | 配置错误 | `INFINICLOUD_ACCOUNTS` Secret 没配或格式不对（必须是 `id:password`） |

### 5.2 按失败步骤（日志会打印 `第 N 步`，当前 4 步）

| 步骤 | 现象 | 可能原因 |
|:--:|---|---|
| 1 | SSO 入口没落到登录表单页 | SSO 入口地址变了；或登录页改版到没有 password 表单（看 HTML） |
| 2 | POST 表单后没拿到 302 | 密码错；或表单加了新字段/人机验证（日志会列出当前表单字段名，对着加） |
| 3 | 302 跳转链异常 | 跳转中断（非 200/30x）、超过 8 跳、或又落回登录表单 |
| 4 | 被弹回登录页 | 凭据错误或登录态没建立 |
| 0 | 网络异常 | 偶发网络问题（重试后仍失败）；GHA runner 出口 IP 被限流 |

登录表单是**运行时泛化解析**的（2026-12 SSO 迁到 Keycloak 后字段名从
`id` 变成 `username`，脚本无需改代码即跟随）。任何一步持续失败时，修复点
集中在 `keep_alive.py` 顶部的 **SVC 事实表**（端点）和 `oauth_login` 的标记
判断，见 [DESIGN.md §5](DESIGN.md)。

### 5.3 常见疑问

- **GHA 显示红色是不是脚本坏了？** 是设计如此：任何失败都返回非零退出码，
  红色 = 该去看通知/日志了；绿色 = 一切正常。
- **cron 没在精确 02:00 触发？** 免费 GHA 的 schedule 有延迟（可能晚几分钟到半小时），
  对保活场景无所谓。
- **会限流/被封吗？** 官方对「不活跃」有处理，对保活频率没有文档承诺；
  每天 1 次是温和的。多账号之间脚本自动间隔 2 秒。
- **密码安全？** 密码只存在于 GitHub Secrets（加密）和本地 gitignore 的
  config.json 里，仓库文件本身可以完全公开。
- **官方 2026-07-07 换过认证系统**（强制重置密码），**2026-12 SSO 又迁到了
  Keycloak**（`sso.infinicloud.com`）。如果某天突然全挂，优先怀疑服务端流程又变了；
  好在登录表单是运行时解析的，字段名变化（如 `id`→`username`）脚本会自动跟随。

## 6. 日常运维节奏

| 频率 | 动作 |
|---|---|
| 每天 | 什么都不用做（cron） |
| 收到失败通知 | 看 GHA 日志的失败步骤 → 按 §5.2 表处理 |
| 每季度 | 手动 Run 一次确认流程还活着；顺便看看官网有没有改版 |
| 网站大改版后 | 更新 `SVC` 表 + 步骤标记 → 跑单测 → 手动 Run 验证 |
