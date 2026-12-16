# InfiniCLOUD Keep Alive（自维护版）

[English](README.md) | 中文

在部署到 GitHub Actions 之前阅读本文。假定你会用 git 与 GitHub 网页界面；设计取舍与异常矩阵见[设计文档](DESIGN.zh.md)，日常运维见[使用文档](USER.zh.md)。

InfiniCLOUD 账号自动保活：每天模拟一次浏览器登录，防止账号因「长期不活跃」被官方处理
（官方 2026-05 发布公告），并可选做一次 **WebDAV 只读探活**（PROPFIND）作为额外的使用痕迹。

> 登录流程是服务端 5 步 OAuth2 网页行为（第 3 步邮箱 Passcode 仅当服务端要求时发生，
> 脚本经 IMAP 自动取码；2026-12 起 SSO 后端为
> Keycloak：`sso.infinicloud.com/realms/one`）——端点、表单字段属于服务端事实
>（可参考公开逆向资料，如 [ikun5200/infini-cloud](https://github.com/ikun5200/infini-cloud)）。
> 本仓库代码为**独立重写**，登录表单在运行时泛化解析（字段名/隐藏项自动跟随
> SSO 实现），官方再改版大概率不用改代码；极端情况只需改 `keep_alive.py`
> 顶部的 `SVC` 事实表。

## 文档

- [使用文档](USER.zh.md) / [user guide](USER.md) — 从零部署到日常排障
- [设计文档](DESIGN.zh.md) / [design doc](DESIGN.md) — 流程取舍、异常矩阵、维护清单
- 本文件 — 快速上手

## 文件

| 文件 | 说明 |
|---|---|
| `keep_alive.py` | 全部逻辑：5 步 OAuth2 登录（运行时泛化解析表单 + 邮箱 Passcode IMAP 取码）+ 可选 WebDAV PROPFIND + 多账号 |
| `.github/workflows/keep_alive.yml` | 每天北京时间 02:00（`CRON_TZ: Asia/Shanghai` 直接写 `0 2 * * *`）自动跑 + 可手动触发 |
| `tests/test_keep_alive.py` | 离线单元测试（74 用例，mock 掉网络，可本地直接跑） |
| `requirements.txt` | requests / certifi / urllib3 |
| `.gitignore` | 排除本地 `config.json`（含密码，永不入库） |

## 部署（三步）

1. 在 GitHub 新建仓库（public/private 均可，敏感信息只存在 Secrets 里），把这些文件推上去。
   注意：免费计划下私库的 `on: schedule` **不会触发**（GitHub 官方规则：cron
   只对公库或付费计划生效，这不是延迟问题）——私库每天手动 **Run workflow** 一次；
   公库则全自动。
2. 仓库 **Settings → Secrets and variables → Actions**，添加：

   | Name | Value | 必填 |
   |------|-------|:---:|
   | `INFINICLOUD_ACCOUNTS` | `你的账号:密码`；多账号逗号分隔 `a:1, b:2` | 必填 |
   | `INFINICLOUD_WEBDAV_URL` | My Page → Apps Connection 里记录的 WebDAV 根地址 | 可选 |
   | `INFINICLOUD_WEBDAV_USER` | WebDAV 用户名 | 可选 |
   | `INFINICLOUD_WEBDAV_PASS` | WebDAV 密码（**可能与账号密码不同**） | 可选 |
   | `INFINICLOUD_IMAP_AUTH` | QQ 邮箱授权码（16 位，**不是邮箱登录密码**；生成方法见[邮件 Passcode](USER.zh.md#邮件-passcode)） | 服务端要求 Passcode 时必填 |
   | `INFINICLOUD_IMAP_USER` | 收码的邮箱地址（完整地址，= 账号邮箱） | 配了 AUTH 就必填（缺了启动即报错） |
   | `INFINICLOUD_IMAP_HOST` | 默认 `imap.qq.com:993` | 可选 |

   统一带 `INFINICLOUD_` 前缀，便于同一仓库将来放其他服务的 Secrets 分区。
   只配 `INFINICLOUD_ACCOUNTS` 也能跑（跳过 WebDAV 探活）；若服务端在登录中弹出邮箱 Passcode 环节（2026-12 起），则必须补齐 `INFINICLOUD_IMAP_AUTH` + `INFINICLOUD_IMAP_USER`，否则第 3 步报明确错误。
   **多账号**：全写在 `INFINICLOUD_ACCOUNTS` 里逗号分隔即可，每个账号独立
   Session、独立失败，互不影响。
3. **Actions 页 → 手动 Run workflow 一次**，确认日志以 `全部完成`（exit 0）结尾。
   通过后即可放手，cron 每天 02:00 自动执行。

## 失败通知（零代码档）

脚本在任何失败时返回非零退出码，workflow 标红，然后：

- **GitHub 通知收件箱 / 手机 App**：默认就生效，失败 run 会进通知
- **邮件**（勾选一次即可）：仓库页 → 右上角铃铛图标 → **Customize** →
  Email 区把 **Builds** 改成 *All activity*，之后每次失败 GitHub 会发邮件
- 要「微信推失败原因」需扩展脚本（WxPusher / Bark / 钉钉，任选）

## 退出码

| 码 | 含义 |
|---|---|
| 0 | 全部账号登录成功，且 WebDAV 探活通过（或未配置） |
| 1 | 有账号登录失败 |
| 2 | 登录全部成功，但 WebDAV 探活失败 |
| 3 | 配置错误（一个账号都没配） |

## 排障（日志会打印失败在哪一步）

- **Step 1**（SSO 入口没落到登录表单页）→ SSO 入口地址变了
- **Step 2**（POST 表单后既没拿到 302 也没进 Passcode 页）→ 密码错，或登录表单加了新字段/人机验证
  （日志会列出当前表单字段名，对着加）
- **Step 3**（邮箱 Passcode 环节）→ 没配 IMAP 授权码；或 600 秒内没收到/没解析到验证码
- **Step 4**（302 跳转链异常）→ 跳转链中途中断/超限/又落回登录页
- **Step 5**（被弹回登录页）→ 凭据错误或登录态没建立
- **exit 2** → WebDAV 凭据错或端点挂

注意：官方 2026-07-07 上过一次新认证系统（强制重置密码），2026-12 SSO 又迁到
Keycloak，并加入了邮箱 Passcode 环节（见[邮件 Passcode](USER.zh.md#邮件-passcode)授权码生成方法）。如果某天突然失败，先用手机浏览器打开官网手动登录一次，看页面变化。

## 本地调试

```bash
pip install -r requirements.txt
# 方式一：环境变量
ACCOUNTS="id:pass" WEBDAV_URL="https://..." WEBDAV_USER="..." WEBDAV_PASS="..." python3 keep_alive.py
# 方式二：config.json（已 gitignore），然后
python3 keep_alive.py --list               # 列出账号
python3 keep_alive.py --accounts id1       # 只保活 id1
python3 keep_alive.py --no-probe          # 跳过 WebDAV 探活
```

## 测试

```bash
python3 -m unittest discover -s tests -v    # 74 用例，离线，不碰网络
```

设计取舍与每类测试的对应关系见[测试策略](DESIGN.zh.md#测试策略)。

## 注意事项

- 非官方脚本，模拟网页登录；官方随时可能改流程或拦截数据中心 IP
- 密码存 GitHub Secrets（加密）；仓库可以公开，但密码**不要**写进任何被提交的文件
- 多账号之间自动间隔 2 秒（`INTER_ACCOUNT = 2`），避免请求过快
