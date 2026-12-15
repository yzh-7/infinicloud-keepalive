#!/usr/bin/env python3
"""
infinicloud-keepalive — InfiniCLOUD 自动保活（独立实现）

背景：服务方会处理「长期不活跃」的账号（官方 2026-05 公告），本脚本每天
模拟一次浏览器登录，制造真实的登录活动；可选再发一次 WebDAV 只读探活
（PROPFIND），作为额外的存储使用痕迹。

流程说明：登录是 5 步 OAuth2 网页流程。端点与表单字段是服务端的客观行为
（参考过公开逆向资料），本文件的代码结构与实现为独立重写，不复用原
仓库的任何代码片段。

用法:
  INFINICLOUD_ACCOUNTS="id:pass,id2:pass2" python3 keep_alive.py
  python3 keep_alive.py --config config.json
  python3 keep_alive.py --list              # 查看当前加载的账号
  python3 keep_alive.py --accounts id1 id2  # 只跑部分账号
  python3 keep_alive.py --no-probe          # 跳过 WebDAV 探活

配置来源优先级：INFINICLOUD_<名称> 命名空间环境变量 > 无前缀同名环境变量
（本地裸跑兼容） > 本地 config.json。多账号写在同一个变量里逗号分隔：
  INFINICLOUD_ACCOUNTS="a@x.com:1, b@x.com:2"

WebDAV 探活凭据（均可选，缺省跳过；三个必须同时提供）:
  INFINICLOUD_WEBDAV_URL / INFINICLOUD_WEBDAV_USER / INFINICLOUD_WEBDAV_PASS

退出码:
  0  全部账号登录成功，且 WebDAV 探活通过（或未配置）
  1  至少一个账号登录失败
  2  登录全部成功，但 WebDAV 探活失败
  3  配置错误（一个账号都没读到）
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import ssl
import sys
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

LOG = logging.getLogger("keepalive")

# --------------------------------------------------------------------------
# 服务端事实表：官方改版时只需要改这里
# --------------------------------------------------------------------------
SVC = {
    "sso_entry": "https://infini-cloud.net/en/modules/teracloudsso/",
    "oauth_post": "https://login.infini-cloud.net/oauth2/auth",
    "mypage": "https://infini-cloud.net/en/modules/mypage/usage/",
    "client_id": "2c72d12dd58e4b4fb546589bc7003d93",
    "redirect_uri": (
        "https://infini-cloud.net/en/modules/teracloudsso/authorize"
        "?return=https://infini-cloud.net/en/modules/mypage/usage/"
    ),
}

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36"
)
TIMEOUT = 30          # 单请求超时（秒）
INTER_ACCOUNT = 2    # 多账号间隔（秒）


class LegacyTLSAdapter(HTTPAdapter):
    """InfiniCLOUD 的 TLS 握手需要放宽到 SECLEVEL=1，默认 requests 连不上。"""

    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        ctx.set_ciphers("DEFAULT@SECLEVEL=1")
        ctx.options |= ssl.OP_NO_SSLv2 | ssl.OP_NO_SSLv3
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        kwargs["ssl_context"] = ctx
        return super().init_poolmanager(*args, **kwargs)


def new_session() -> requests.Session:
    """每个账号一个独立 session（cookie 不串号），带重试与宽松 TLS。"""
    sess = requests.Session()
    retry = Retry(total=3, backoff_factor=1,
                  status_forcelist=(429, 500, 502, 503, 504))
    for scheme in ("https://", "http://"):
        sess.mount(scheme, LegacyTLSAdapter(max_retries=retry))
    try:
        import certifi  # macOS 自带 OpenSSL 缺系统根证书时的兜底
        sess.verify = certifi.where()
    except ImportError:
        pass
    sess.headers["User-Agent"] = USER_AGENT
    return sess


# --------------------------------------------------------------------------
# 登录流程（异常驱动：任何一步不符预期就带步骤号上抛）
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Account:
    id: str
    password: str


class LoginFailed(Exception):
    def __init__(self, step: int, reason: str):
        super().__init__(f"step {step}: {reason}")
        self.step = step


def _expect(resp, expected, step, what):
    """断言状态码；不符则上抛带步骤号的 LoginFailed。"""
    if resp.status_code not in expected:
        raise LoginFailed(step, f"{what} 期望 {sorted(expected)}，实际 {resp.status_code}")


def _pull_state(resp) -> str | None:
    """登录页的 state：优先在最终 URL query，其次藏在 HTML 表单里。"""
    qs = parse_qs(urlparse(resp.url).query)
    state = qs.get("state", [None])[0]
    if state:
        return state
    m = re.search(r'name="state"\s+value="([^"]+)"', resp.text)
    return m.group(1) if m else None


def oauth_login(sess: requests.Session, acct: Account) -> None:
    """执行 5 步登录；成功静默返回，失败抛 LoginFailed(step, reason)。"""
    try:
        # [1] SSO 入口 → 302 指向登录服务器
        r = sess.get(SVC["sso_entry"], allow_redirects=False, timeout=TIMEOUT)
        _expect(r, (302,), 1, "SSO 入口")
        page = r.headers.get("Location")
        if not page:
            raise LoginFailed(1, "302 缺少 Location 头")

        # [2] 登录页 → 解析 state
        r = sess.get(page, timeout=TIMEOUT)
        _expect(r, (200,), 2, "登录页")
        state = _pull_state(r)
        if not state:
            raise LoginFailed(2, "未取到 state（登录页结构可能已变）")

        # [3] 提交凭据 → 302 授权跳转
        r = sess.post(SVC["oauth_post"], data={
            "id": acct.id,
            "password": acct.password,
            "ui_locale": "",
            "response_type": "code",
            "client_id": SVC["client_id"],
            "state": state,
            "redirect_uri": SVC["redirect_uri"],
            "scope": "all",
        }, allow_redirects=False, timeout=TIMEOUT)
        if r.status_code != 302:
            # 诊断：200 时正文往往写明真实原因（凭据被拒 / 弹回登录表单 / 验证码）
            excerpt = " ".join(r.text[:400].split())
            LOG.error("[%s] step3 正文片段: %s", acct.id, excerpt[:300] or "(空)")
            raise LoginFailed(3, f"POST /oauth2/auth 期望 [302]，实际 {r.status_code}")
        authorize = r.headers.get("Location")
        if not authorize:
            raise LoginFailed(3, "302 缺少 Location 头")

        # [4] 跟随授权跳转
        r = sess.get(authorize, allow_redirects=False, timeout=TIMEOUT)
        _expect(r, (302,), 4, "OAuth 授权跳转")

        # [5] My Page 确认登录态
        r = sess.get(SVC["mypage"], timeout=TIMEOUT)
        _expect(r, (200,), 5, "My Page")
        body = r.text
        if "Logout" in body or "My Page" in body:
            return
        if "Login" in body and "User ID" in body:
            raise LoginFailed(5, "被弹回登录页（凭据错误或登录态失效）")
        LOG.warning("[%s] My Page HTML 未命中预期标记，建议人工确认", acct.id)
    except requests.exceptions.RequestException as exc:
        raise LoginFailed(0, f"网络异常: {exc}") from exc


# --------------------------------------------------------------------------
# WebDAV 探活（只读 PROPFIND，不产生任何文件变更）
# --------------------------------------------------------------------------
class ProbeFailed(Exception):
    pass


def probe_webdav(sess: requests.Session, url: str, user: str, pwd: str) -> None:
    try:
        r = sess.request("PROPFIND", url, auth=(user, pwd),
                         headers={"Depth": "0"}, timeout=TIMEOUT)
    except requests.exceptions.RequestException as exc:
        raise ProbeFailed(f"网络异常: {exc}") from exc
    if r.status_code in (200, 207):
        return
    if r.status_code == 401:
        raise ProbeFailed("401 未通过认证（WebDAV 密码可能与账号密码不同）")
    raise ProbeFailed(f"PROPFIND 返回 {r.status_code}")


# --------------------------------------------------------------------------
# 配置加载
# --------------------------------------------------------------------------
def _env(name: str) -> str:
    """INFINICLOUD_<name>（命名空间，GHA 推荐）优先，无前缀 <name>（本地裸跑）兜底。"""
    return (os.environ.get(f"INFINICLOUD_{name}", "").strip()
            or os.environ.get(name, "").strip())


def load_accounts(path: str, only: list[str] | None = None) -> list[Account]:
    """环境变量 INFINICLOUD_ACCOUNTS（或无前缀 ACCOUNTS）优先；否则读本地 JSON。"""
    raw = _env("ACCOUNTS")
    if raw:
        accounts: list[Account] = []
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            uid, sep, pwd = part.partition(":")
            if sep and uid.strip() and pwd:
                accounts.append(Account(uid.strip(), pwd))
            else:
                LOG.warning("ACCOUNTS 条目格式错误，忽略: %r", part)
    else:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            LOG.error("未设置 ACCOUNTS 环境变量且找不到 %s", path)
            sys.exit(3)
        except json.JSONDecodeError as exc:
            LOG.error("%s 不是合法 JSON: %s", path, exc)
            sys.exit(3)
        accounts = [Account(str(a.get("id", "")), str(a.get("password", "")))
                    for a in data.get("accounts", [])]

    if only:
        keep = set(only)
        dropped = sorted(keep - {a.id for a in accounts})
        if dropped:
            LOG.warning("以下账号未在配置中找到: %s", ", ".join(dropped))
        accounts = [a for a in accounts if a.id in keep]

    accounts = [a for a in accounts if a.id and a.password]
    return accounts


def load_webdav(path: str) -> tuple[str, str, str] | None:
    """WEBDAV_* 三件套（INFINICLOUD_WEBDAV_* 优先，缺省读 config.json）；不齐则 None。"""
    url = _env("WEBDAV_URL")
    user = _env("WEBDAV_USER")
    pwd = _env("WEBDAV_PASS")
    if url or user or pwd:
        if not (url and user and pwd):
            LOG.warning("WEBDAV_URL/WEBDAV_USER/WEBDAV_PASS 未配齐，跳过探活")
        return (url, user, pwd) if (url and user and pwd) else None
    try:
        with open(path, encoding="utf-8") as fh:
            wd = json.load(fh).get("webdav") or {}
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    if wd.get("url") and wd.get("user") and wd.get("password"):
        return str(wd["url"]), str(wd["user"]), str(wd["password"])
    return None


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")

    ap = argparse.ArgumentParser(description="InfiniCLOUD 自动保活")
    ap.add_argument("--config", default="config.json", help="本地配置文件")
    ap.add_argument("--list", action="store_true", help="列出已加载账号后退出")
    ap.add_argument("--accounts", nargs="*", metavar="ID",
                    help="只保活这些账号")
    ap.add_argument("--no-probe", action="store_true", help="跳过 WebDAV 探活")
    args = ap.parse_args(argv)

    accounts = load_accounts(args.config, args.accounts)

    if args.list:
        if not accounts:
            print("（无账号）")
        for i, a in enumerate(accounts, 1):
            print(f"  {i}. {a.id}")
        return 0

    if not accounts:
        LOG.error("没有可用账号，按配置错误处理")
        return 3

    LOG.info("开始保活：%d 个账号", len(accounts))
    failed: list[str] = []
    for i, acct in enumerate(accounts):
        LOG.info("[%s] 登录保活（%d/%d）", acct.id, i + 1, len(accounts))
        try:
            oauth_login(new_session(), acct)
            LOG.info("[%s] ✓ 登录成功，账号已保活", acct.id)
        except LoginFailed as exc:
            LOG.error("[%s] ✗ 第 %d 步失败: %s", acct.id, exc.step, exc)
            failed.append(acct.id)
        if i < len(accounts) - 1:
            time.sleep(INTER_ACCOUNT)

    if failed:
        LOG.error("保活结束：失败 %s（exit 1）", ", ".join(failed))
        return 1

    if not args.no_probe:
        target = load_webdav(args.config)
        if target:
            url, user, pwd = target
            LOG.info("WebDAV 探活: %s", url)
            try:
                probe_webdav(new_session(), url, user, pwd)
                LOG.info("WebDAV ✓ 可达（exit 0）")
            except ProbeFailed as exc:
                LOG.error("WebDAV ✗ %s（exit 2）", exc)
                return 2
        else:
            LOG.info("未配置 WebDAV 凭据，跳过探活（exit 0）")

    LOG.info("全部完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
