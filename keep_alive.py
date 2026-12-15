#!/usr/bin/env python3
"""
infinicloud-keepalive — InfiniCLOUD 自动保活（独立实现）

背景：服务方会处理「长期不活跃」的账号（官方 2026-05 公告），本脚本每天
模拟一次浏览器登录，制造真实的登录活动；可选再发一次 WebDAV 只读探活
（PROPFIND），作为额外的存储使用痕迹。

流程说明：登录流程的端点与表单字段是服务端的客观行为。2026-12 起官方 SSO
已迁移到 Keycloak（sso.infinicloud.com/realms/one），登录表单的 action、
隐藏字段、用户名字段名均在运行时从登录页解析，不再硬编码——官方再改版时
通常零改动，只有 SSO 入口 / My Page 地址变化才需要改 SVC 表。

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
from urllib.parse import urljoin, parse_qs, urlparse

import requests
from requests.adapters import HTTPAdapter
from requests.packages.urllib3.util.retry import Retry

LOG = logging.getLogger("keepalive")

# --------------------------------------------------------------------------
# 服务端事实表：官方改版时只需要改这里（登录表单细节已改为运行时解析）
# --------------------------------------------------------------------------
SVC = {
    "sso_entry": "https://infini-cloud.net/en/modules/teracloudsso/",
    "mypage": "https://infini-cloud.net/en/modules/mypage/usage/",
}

# 旧版 TeraCloud SSO 登录 POST 到 /oauth2/auth 时需要 redirect_uri 字段，
# 新 Keycloak 表单自带（或不需要）。仅在表单没解析到它时兜底。
LEGACY_REDIRECT_URI = (
    "https://infini-cloud.net/en/modules/teracloudsso/authorize"
    "?return=https://infini-cloud.net/en/modules/mypage/usage/"
)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36"
)
TIMEOUT = 30          # 单请求超时（秒）
INTER_ACCOUNT = 2    # 多账号间隔（秒）
MAX_REDIRECTS = 8    # 302 链最大跳数（超过说明流程变了）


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


def _expect(resp, expected, step: int, what: str):
    """断言状态码；不符则上抛带步骤号的 LoginFailed。"""
    if resp.status_code not in expected:
        raise LoginFailed(step, f"{what} 期望 {sorted(expected)}，实际 {resp.status_code}")


# 用户名候选字段名（按新→旧顺序）
USERNAME_FIELDS = ("username", "id", "user_name", "user", "login")


def _find_login_form(html: str, base_url: str) -> dict | None:
    """在页面里找含密码输入框的表单。

    返回 {"action": 绝对 URL, "data": {隐藏/复选框字段: 值},
          "username": 字段名, "password": 字段名}；找不到返回 None。
    """
    for fm in re.finditer(r"<form\b([^>]*)>(.*?)</form>", html, re.S | re.I):
        form_tag, body = fm.group(1), fm.group(2)
        if not re.search(r'<input\b[^>]*type="password"', body, re.I):
            continue
        act = re.search(r'\saction="([^"]*)"', form_tag, re.I)
        action = urljoin(base_url, act.group(1)) if act and act.group(1) else base_url
        data: dict[str, str] = {}
        uname: str | None = None
        for im in re.finditer(r"<input\b[^>]*>", body, re.I):
            tag = im.group(0)
            nm = re.search(r'name="([^"]+)"', tag)
            if not nm:
                continue
            name = nm.group(1)
            tm = re.search(r'type="([^"]+)"', tag, re.I)
            typ = (tm.group(1) if tm else "text").lower()
            if typ == "password":
                data[name] = ""
            elif typ in ("hidden", "checkbox", "radio", "submit", "button"):
                vm = re.search(r'value="([^"]*)"', tag)
                data[name] = vm.group(1) if vm else ""
            elif uname is None and name.lower() in USERNAME_FIELDS:
                uname = name
        if uname:
            return {"action": action, "data": data, "username": uname,
                    "password": next(k for k in data if k.lower() in ("password", "pwd"))}
    return None


def _diagnose_relogin(resp, acct: Account) -> None:
    """POST 后又被弹回登录表单时，打印字段名与错误块，便于定位新挑战。"""
    names = re.findall(r'<input\b[^>]*name="([^"]+)"', resp.text)
    errs = re.findall(
        r'<div[^>]*class="[^"]*(?:error|alert|danger)[^"]*"[^>]*>\s*([^<]{1,120})',
        resp.text, re.I)
    LOG.error("[%s] 重新弹出的登录表单字段: %s", acct.id, names or "(无)")
    if errs:
        LOG.error("[%s] 页面错误块: %s",
                  acct.id, " / ".join(e.strip() for e in errs[:3]))


def oauth_login(sess: requests.Session, acct: Account) -> None:
    """执行登录（4 步）；成功静默返回，失败抛 LoginFailed(step, reason)。

    步骤：[1] SSO 入口跟随 302 到登录表单页并解析表单
          [2] POST 表单提交凭据（302 = 通过）
          [3] 跟随 302 链（Keycloak → 门户 code 交换 → My Page）
          [4] My Page 页面确认登录态成立
    """
    try:
        # [1] SSO 入口 → 跟随 302 直到登录表单页（旧 TeraCloud / 新 Keycloak 通用）
        r = sess.get(SVC["sso_entry"], timeout=TIMEOUT)
        _expect(r, (200,), 1, "SSO 入口 → 登录页")
        form = _find_login_form(r.text, r.url)
        if not form:
            raise LoginFailed(1, "登录页未找到含密码框的表单（页面结构可能已变）")
        LOG.info("[%s] 登录表单 action=%s user=%s",
                 acct.id, form["action"][:80], form["username"])

        # [2] 提交凭据 → 302
        payload = {**form["data"], form["username"]: acct.id,
                   form["password"]: acct.password}
        if "redirect_uri" not in payload and "oauth2/auth" in form["action"]:
            payload["redirect_uri"] = LEGACY_REDIRECT_URI  # 旧端点兜底
        r = sess.post(form["action"], data=payload,
                      allow_redirects=False, timeout=TIMEOUT)
        if r.status_code in (301, 302):
            loc = r.headers.get("Location")
            if not loc:
                raise LoginFailed(2, "302 缺少 Location 头")
        else:
            _diagnose_relogin(r, acct)
            raise LoginFailed(2, f"提交登录表单期望 [302]，实际 {r.status_code}"
                                 f"（凭据被拒或官方加了新环节）")

        # [3] 跟随 302 链直到最终 200
        for _ in range(MAX_REDIRECTS):
            r = sess.get(loc, allow_redirects=False, timeout=TIMEOUT)
            if r.status_code in (301, 302):
                loc = r.headers.get("Location")
                if not loc:
                    raise LoginFailed(3, "重定向缺少 Location 头")
                continue
            if r.status_code == 200:
                if _find_login_form(r.text, r.url):
                    _diagnose_relogin(r, acct)
                    raise LoginFailed(3, "302 链终点仍是登录表单（新挑战/凭据问题）")
                break
            raise LoginFailed(3, f"302 链返回 {r.status_code}")
        else:
            raise LoginFailed(3, f"302 超过 {MAX_REDIRECTS} 跳（登录流程可能已变）")

        # [4] My Page 确认登录态
        r = sess.get(SVC["mypage"], timeout=TIMEOUT)
        _expect(r, (200,), 4, "My Page")
        body = r.text
        if "Logout" in body or "My Page" in body:
            return
        if "Login" in body and "User ID" in body:
            raise LoginFailed(4, "被弹回登录页（凭据错误或登录态失效）")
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
