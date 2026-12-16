"""keep_alive.py 的离线单元测试：所有网络交互都用 mock，不访问真实服务。

运行（在仓库根目录）:
    python3 -m unittest discover -s tests -v
"""

import json
import os
import ssl
import sys
import imaplib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

import keep_alive  # noqa: E402
from keep_alive import (  # noqa: E402
    SVC,
    TIMEOUT,
    USER_AGENT,
    Account,
    LegacyTLSAdapter,
    LoginFailed,
    ProbeFailed,
)


def self_acct():
    return Account("user@example.com", "hunter2")


class FakeResp:
    """最小化的 requests.Response 替身。"""

    def __init__(self, status_code=200, headers=None, text="", url=""):
        self.status_code = status_code
        self.headers = headers or {}
        self.text = text
        self.url = url


# 登录表单页（Keycloak 风格，与 2026-12 线上实测一致）
FORM_HTML = """<html><body>
<form id="kc-form-login" action="https://sso.infinicloud.com/realms/one/login-actions/authenticate?session_code=abc123">
<input type="text" name="username" value="...">
<input type="password" name="password">
<input type="checkbox" name="rememberMe" value="">
<input type="hidden" name="credentialId" value="">
</form></body></html>"""

FORM_PAGE_URL = "https://sso.infinicloud.com/realms/one/protocol/openid-connect/auth?state=s1"
CHAIN_302 = "https://infini-cloud.net/en/modules/teracloudsso/authorize?code=c1&state=s1"
FINAL_200 = "https://infini-cloud.net/en/modules/mypage/usage/"

OTP_FORM_HTML = """<html><head><title>Enter Passcode | InfiniCLOUD</title></head>
<body><form id="kc-otp-login-form" method="post"
  action="/realms/one/login-actions/authenticate?session_code=X&amp;execution=EF&amp;client_id=2C">
  <input type="hidden" name="tab_id" value="T1"/>
  <input type="hidden" name="client_data" value="eyJzZWNyZXQiOjE="/>
  <input type="text" name="emailCode" autocomplete="off"/>
  <button type="submit" name="login">Login</button>
</form></body></html>"""


def form_page(url=FORM_PAGE_URL):
    return FakeResp(200, url=url, text=FORM_HTML)


def success_session():
    """新流程全通过的 mock session。

    返回 (sess, responses)：responses 是 get 调用的响应表（按调用顺序）。
    get 共 4 次：[0] SSO 入口→登录表单页、[1] 302 链第一跳、
                 [2] 302 链终点（无表单的 200）、[3] 第 4 步 My Page。
    post 1 次：提交登录表单 → 302 到 302 链起点。
    """
    responses = [
        form_page(),
        FakeResp(302, headers={"Location": CHAIN_302}),
        FakeResp(200, url=FINAL_200, text="<html>ok</html>"),
        FakeResp(200, text="<html>My Page / Logout</html>"),
    ]
    sess = mock.Mock()
    sess.get.side_effect = list(responses)
    sess.post.return_value = FakeResp(302, headers={"Location": CHAIN_302})
    return sess, responses


# ---------------------------------------------------------------- 登录流程
class TestOauthLogin(unittest.TestCase):
    def setUp(self):
        self.acct = Account("user@example.com", "hunter2")

    def test_success_posts_expected_payload(self):
        sess, _ = success_session()
        keep_alive.oauth_login(sess, self.acct)  # 不应抛异常

        args, kw = sess.post.call_args
        self.assertEqual(args[0],
                         "https://sso.infinicloud.com/realms/one/"
                         "login-actions/authenticate?session_code=abc123")
        data = kw["data"]
        self.assertEqual(data["username"], "user@example.com")
        self.assertEqual(data["password"], "hunter2")
        # 隐藏/复选框字段原样保留（session_code 在 action 里，不在 payload）
        self.assertEqual(data["rememberMe"], "")
        self.assertEqual(data["credentialId"], "")
        self.assertEqual(kw["allow_redirects"], False)
        self.assertEqual(kw["timeout"], TIMEOUT)
        # 第 5 步请求了 My Page（get 调用序 [3]）
        self.assertEqual(sess.get.call_args_list[3][0][0], SVC["mypage"])

    def test_success_first_request_hits_sso_entry(self):
        sess, _ = success_session()
        keep_alive.oauth_login(sess, self.acct)
        args, kw = sess.get.call_args_list[0]
        self.assertEqual(args[0], SVC["sso_entry"])
        self.assertNotIn("allow_redirects", kw)  # 跟随 302 到登录表单页

    def test_step1_non_200_fails(self):
        sess, _ = success_session()
        sess.get.side_effect = [FakeResp(500)]
        with self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct)
        self.assertEqual(cm.exception.step, 1)

    def test_step1_no_form_fails(self):
        sess, _ = success_session()
        sess.get.side_effect = [FakeResp(200, url=FORM_PAGE_URL,
                                         text="<html>没有表单</html>")]
        with self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct)
        self.assertEqual(cm.exception.step, 1)
        self.assertIn("表单", str(cm.exception))

    def test_step2_post_200_relogin_fails(self):
        sess, _ = success_session()
        sess.post.return_value = FakeResp(200, text=FORM_HTML)
        with self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct)
        self.assertEqual(cm.exception.step, 2)

    def test_step2_post_missing_location_fails(self):
        sess, _ = success_session()
        sess.post.return_value = FakeResp(302)
        with self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct)
        self.assertEqual(cm.exception.step, 2)

    def test_step4_chain_lands_on_login_form_fails(self):
        sess, r = success_session()
        sess.get.side_effect = [r[0], r[1], form_page(), r[3]]
        with self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct)
        self.assertEqual(cm.exception.step, 4)

    def test_step4_chain_404_fails(self):
        sess, r = success_session()
        sess.get.side_effect = [r[0], r[1], FakeResp(404), r[3]]
        with self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct)
        self.assertEqual(cm.exception.step, 4)

    def test_step4_too_many_redirects_fails(self):
        sess, r = success_session()
        loop = [FakeResp(302, headers={"Location": "https://x/"})
                for _ in range(keep_alive.MAX_REDIRECTS + 1)]
        sess.get.side_effect = [r[0]] + loop
        with self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct)
        self.assertEqual(cm.exception.step, 4)

    def test_step5_bounced_to_login_page_fails(self):
        sess, r = success_session()
        sess.get.side_effect = [
            r[0], r[1], r[2],
            FakeResp(200, text="<html>Login · User ID</html>"),
        ]
        with self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct)
        self.assertEqual(cm.exception.step, 5)

    def test_step5_unknown_markers_passes_with_warning(self):
        """HTML 未命中任何预期标记时：不抛异常（宁可信后人工确认）。"""
        sess, r = success_session()
        sess.get.side_effect = [
            r[0], r[1], r[2], FakeResp(200, text="<html>??? </html>"),
        ]
        keep_alive.oauth_login(sess, self.acct)  # 不应抛异常

    def test_step3_otp_success(self):
        sess, r = success_session()
        otp_resp = FakeResp(200, url="https://sso.x/realms/one/otp?session_code=X",
                            text=OTP_FORM_HTML)
        sess.post.side_effect = [otp_resp, FakeResp(302, headers={"Location": CHAIN_302})]
        mail = keep_alive.MailConfig("imap.qq.com:993", "u@qq.com", "auth")
        with mock.patch.object(keep_alive, "fetch_otp_code", return_value="482913") as fc:
            with mock.patch.object(keep_alive, "time"):
                keep_alive.oauth_login(sess, self.acct, mail)
        self.assertEqual("auth", fc.call_args[0][0].auth)
        otp_call = sess.post.call_args_list[1]  # [0]=凭据 POST，[1]=Passcode POST
        self.assertEqual("482913", otp_call.kwargs["data"]["emailCode"])

    def test_step3_otp_missing_mail(self):
        sess, _ = success_session()
        sess.post.return_value = FakeResp(200, url="https://sso.x/otp?session_code=X",
                                          text=OTP_FORM_HTML)
        with self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct, None)
        self.assertEqual(cm.exception.step, 3)
        self.assertIn("IMAP", str(cm.exception))

    def test_step3_otp_fetch_failed(self):
        sess, _ = success_session()
        sess.post.return_value = FakeResp(200, url="https://sso.x/otp?session_code=X",
                                          text=OTP_FORM_HTML)
        mail = keep_alive.MailConfig("imap.qq.com:993", "u@qq.com", "auth")
        with mock.patch.object(keep_alive, "fetch_otp_code",
                              side_effect=keep_alive.OtpFetchFailed("超时未收到")), \
             self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct, mail)
        self.assertEqual(cm.exception.step, 3)

    def test_step3_otp_submit_denied(self):
        sess, _ = success_session()
        denied = FakeResp(200, url="https://sso.x/otp?sc=X", text=OTP_FORM_HTML)
        sess.post.side_effect = [denied] * (keep_alive.OTP_MAX_ATTEMPTS * 2)
        mail = keep_alive.MailConfig("imap.qq.com:993", "u@qq.com", "auth")
        codes = iter(["111222", "222333", "333444"])
        with mock.patch.object(keep_alive, "fetch_otp_code",
                              side_effect=lambda m, since, **k: next(codes)):
            with mock.patch.object(keep_alive, "time"):
                with self.assertRaises(LoginFailed) as cm:
                    keep_alive.oauth_login(sess, self.acct, mail)
        self.assertEqual(cm.exception.step, 3)
        self.assertIn("3 次", str(cm.exception))

    def test_network_error_maps_to_step0(self):
        sess = mock.Mock()
        sess.get.side_effect = requests.exceptions.ConnectionError("boom")
        with self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct)
        self.assertEqual(cm.exception.step, 0)
        self.assertIn("boom", str(cm.exception))


class TestOtpRetry(unittest.TestCase):
    """第 3 步重试：被拒后取新邮件的新码再提交。"""

    def _sess_with_rejections(self, posts):
        sess, r = success_session()
        sess.post.side_effect = posts
        return sess

    def test_reject_then_fresh_code_succeeds(self):
        """第一次码被拒 → 冷却后重新 POST 凭据 → 等新邮件新码 → 通过。"""
        sess, r = success_session()
        sess.post.side_effect = [
            FakeResp(200, url="https://sso.x/otp?sc=X", text=OTP_FORM_HTML),  # 凭据 POST → Passcode 页
            FakeResp(200, url="https://sso.x/otp?sc=X", text=OTP_FORM_HTML),  # 码 c1 被拒 → 重出表单
            FakeResp(200, url="https://sso.x/otp?sc=Y", text=OTP_FORM_HTML),  # 重新 POST 凭据
            FakeResp(302, headers={"Location": CHAIN_302}),                   # 新码 c2 通过
        ]
        mail = keep_alive.MailConfig("imap.qq.com:993", "u@qq.com", "auth")
        fetched = []
        codes = iter(["111222", "222333"])
        def fake_fetch(m, since, wait=90, interval=10):
            fetched.append(since)
            return next(codes)
        with mock.patch.object(keep_alive, "fetch_otp_code", side_effect=fake_fetch):
            with mock.patch.object(keep_alive, "time") as tm:
                keep_alive.oauth_login(sess, self_acct(), mail)
        self.assertEqual(2, len(fetched))  # 两次取码（每次重新 POST 后等新邮件）
        tm.sleep.assert_called_with(keep_alive.OTP_POST_COOLDOWN)
        self.assertEqual("222333",
                         sess.post.call_args_list[3].kwargs["data"]["emailCode"])

    def test_all_attempts_rejected_fails_step3(self):
        sess, r = success_session()
        denied = FakeResp(200, url="https://sso.x/otp?sc=X", text=OTP_FORM_HTML)
        sess.post.side_effect = [denied] * (keep_alive.OTP_MAX_ATTEMPTS * 2)
        mail = keep_alive.MailConfig("imap.qq.com:993", "u@qq.com", "auth")
        codes = iter(["111222", "222333", "333444"])
        with mock.patch.object(keep_alive, "fetch_otp_code",
                              side_effect=lambda m, since, **k: next(codes)), \
             mock.patch.object(keep_alive, "time"):
            with self.assertRaises(LoginFailed) as cm:
                keep_alive.oauth_login(sess, self_acct(), mail)
        self.assertEqual(cm.exception.step, 3)
        self.assertIn("3 次", str(cm.exception))

    def test_since_filters_old_code_email(self):
        """旧流程的码邮件（Date < since）不参与取码——码与 flow 绑定。"""
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        old = _otp_mail("111222", (now - dt.timedelta(minutes=30)).strftime("%a, %d %b %Y %H:%M:%S +0000"))
        new = _otp_mail("222333", now.strftime("%a, %d %b %Y %H:%M:%S +0000"))
        conn = FakeImap("imap.qq.com", 993, [[new, old]])
        FakeImap.instances.clear()
        with mock.patch.object(keep_alive.imaplib, "IMAP4_SSL", return_value=conn), \
             mock.patch.object(keep_alive, "time"):
            got = keep_alive.fetch_otp_code(
                keep_alive.MailConfig("imap.qq.com:993", "u", "auth"),
                since=now - dt.timedelta(minutes=5), wait=0)
        self.assertEqual("222333", got)

    def test_stale_email_skipped(self):
        """超过 12 小时的邮件不参与取码（since 门禁之外的年龄保险丝）。"""
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        raw = _otp_mail("999000", (now - dt.timedelta(hours=48)).strftime("%a, %d %b %Y %H:%M:%S +0000"))
        conn = FakeImap("imap.qq.com", 993, [[raw]])
        FakeImap.instances.clear()
        with mock.patch.object(keep_alive.imaplib, "IMAP4_SSL", return_value=conn), \
             mock.patch.object(keep_alive, "time"):
            with self.assertRaises(keep_alive.OtpFetchFailed):
                keep_alive.fetch_otp_code(
                    keep_alive.MailConfig("imap.qq.com:993", "u", "auth"),
                    since=now - dt.timedelta(hours=1), wait=0)


class TestFindOtpForm(unittest.TestCase):
    """_find_otp_form：Passcode 表单识别。"""

    def test_otp_form_parsed(self):
        f = keep_alive._find_otp_form(OTP_FORM_HTML, "https://sso.x/realms/one/")
        self.assertIsNotNone(f)
        self.assertEqual("emailCode", f["code_field"])
        self.assertEqual("https://sso.x/realms/one/login-actions/authenticate?session_code=X&execution=EF&client_id=2C",
                         f["action"])  # &amp; 已反转义
        self.assertEqual("T1", f["data"]["tab_id"])
        self.assertEqual("eyJzZWNyZXQiOjE=", f["data"]["client_data"])
        self.assertEqual("", f["data"]["emailCode"])

    def test_plain_login_form_not_otp(self):
        self.assertIsNone(keep_alive._find_otp_form(FORM_HTML, FORM_PAGE_URL))

    def test_no_form(self):
        self.assertIsNone(keep_alive._find_otp_form("<html>hi</html>", "https://x"))


class TestExtractOtpCode(unittest.TestCase):
    """_extract_otp_code：正文解析（输入是完整 MIME 邮件字节）。"""

    @staticmethod
    def _mail(text: str, ct: str = "text/plain") -> bytes:
        return (f"Subject: InfiniCLOUD Passcode\r\nContent-Type: {ct}\r\n"
                f"\r\n{text}").encode()

    def test_plain_keyword(self):
        raw = self._mail("Your InfiniCLOUD passcode is 482913. Do not share it.")
        self.assertEqual("482913", keep_alive._extract_otp_code(raw))

    def test_html_stripped(self):
        raw = self._mail("<p>Your verification <b>code</b> is: 987654</p>",
                         ct="text/html")
        self.assertEqual("987654", keep_alive._extract_otp_code(raw))

    def test_unique_six_digit(self):
        raw = self._mail("Use code 135792 to sign in. Expires in 10 minutes.")
        self.assertEqual("135792", keep_alive._extract_otp_code(raw))

    def test_no_code(self):
        self.assertIsNone(keep_alive._extract_otp_code(
            self._mail("This is an unrelated email.")))

    def test_multipart_bytes(self):
        msg_bytes = (
            b"Subject: Your InfiniCLOUD passcode\r\n"
            b"Content-Type: multipart/alternative; boundary=b\r\n\r\n"
            b"--b\r\nContent-Type: text/plain\r\n\r\n"
            b"Your passcode is 556677\r\n--b--\r\n"
        )
        self.assertEqual("556677", keep_alive._extract_otp_code(msg_bytes))

    def test_keyword_window_only_six_digit(self):
        # 8 位数字紧邻关键词不算码（收紧为 6 位，审计 2026-12-16）
        raw = self._mail("Order 12345678 confirmed. No passcode here.")
        self.assertIsNone(keep_alive._extract_otp_code(raw))
        # 多 6 位码时优先取关键词附近那个（远端码必须离关键词 >80 字符窗口）
        raw = self._mail("Your passcode is 333444. " + "y" * 120 + " Tracking 111222.")
        self.assertEqual("333444", keep_alive._extract_otp_code(raw))


class TestLoadMail(unittest.TestCase):
    """load_mail：IMAP 取码配置。"""

    def test_env_full(self):
        with mock.patch.dict(os.environ,
                             {"INFINICLOUD_IMAP_AUTH": "IMAPPASS",
                              "INFINICLOUD_IMAP_USER": "user@example.com"},
                             clear=True):
            m = keep_alive.load_mail()
        self.assertIsInstance(m, keep_alive.MailConfig)
        self.assertEqual("imap.qq.com:993", m.host)
        self.assertEqual("user@example.com", m.user)
        self.assertEqual("IMAPPASS", m.auth)

    def test_env_custom_host(self):
        with mock.patch.dict(os.environ,
                             {"INFINICLOUD_IMAP_AUTH": "A",
                              "INFINICLOUD_IMAP_USER": "u",
                              "INFINICLOUD_IMAP_HOST": "mail.example.com:993"},
                             clear=True):
            m = keep_alive.load_mail()
        self.assertEqual("mail.example.com:993", m.host)

    def test_env_no_auth_returns_none(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(keep_alive.load_mail("/nonexistent.json"))

    def test_config_json(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.json"
            cfg.write_text(json.dumps({"mail": {"host": "imap.example:993",
                                                "user": "a@qq.com", "auth": "AUTH"}}))
            with mock.patch.dict(os.environ, {}, clear=True):
                m = keep_alive.load_mail(str(cfg))
        self.assertEqual(("imap.example:993", "a@qq.com", "AUTH"),
                         (m.host, m.user, m.auth))


class TestFindLoginForm(unittest.TestCase):
    def test_keycloak_form_parsed(self):
        f = keep_alive._find_login_form(FORM_HTML, FORM_PAGE_URL)
        self.assertIsNotNone(f)
        self.assertTrue(f["action"].endswith("session_code=abc123"))
        self.assertEqual(f["username"], "username")
        self.assertEqual(f["password"], "password")
        self.assertEqual(f["data"]["rememberMe"], "")
        self.assertEqual(f["data"]["credentialId"], "")

    def test_legacy_form_parsed(self):
        html = """<form action="/oauth2/auth" method="post">
            <input type="text" name="id" value="">
            <input type="password" name="password">
            <input type="hidden" name="state" value="st-9">
            <input type="hidden" name="client_id" value="cid">
            </form>"""
        f = keep_alive._find_login_form(html, "https://login.x/oauth2/authorize")
        self.assertIsNotNone(f)
        self.assertEqual(f["username"], "id")
        self.assertEqual(f["action"], "https://login.x/oauth2/auth")
        self.assertEqual(f["data"]["state"], "st-9")
        self.assertEqual(f["data"]["client_id"], "cid")

    def test_no_password_form_returns_none(self):
        html = '<form action="/a"><input type="text" name="q"></form>'
        self.assertIsNone(keep_alive._find_login_form(html, "https://x/"))

    def test_no_form_returns_none(self):
        self.assertIsNone(keep_alive._find_login_form("<html>hi</html>", "https://x/"))

    def test_relative_action_resolved(self):
        html = ('<form action="login-actions/authenticate?session_code=zz"><input '
                'type="text" name="username"><input type="password" name="password"></form>')
        f = keep_alive._find_login_form(html, "https://sso.x/realms/one/")
        self.assertEqual(f["action"],
                         "https://sso.x/realms/one/login-actions/authenticate?session_code=zz")


# ---------------------------------------------------------------- WebDAV 探活
class TestProbeWebdav(unittest.TestCase):
    def _sess(self, resp_or_exc):
        sess = mock.Mock()
        if isinstance(resp_or_exc, Exception):
            sess.request.side_effect = resp_or_exc
        else:
            sess.request.return_value = resp_or_exc
        return sess

    def test_207_ok(self):
        sess = self._sess(FakeResp(207))
        keep_alive.probe_webdav(sess, "https://wd/", "u", "p")  # 不抛
        args, kw = sess.request.call_args
        self.assertEqual(args, ("PROPFIND", "https://wd/"))
        self.assertEqual(kw["auth"], ("u", "p"))
        self.assertEqual(kw["headers"]["Depth"], "0")

    def test_200_ok(self):
        keep_alive.probe_webdav(self._sess(FakeResp(200)), "https://wd/", "u", "p")

    def test_401_reports_credentials(self):
        with self.assertRaises(ProbeFailed) as cm:
            keep_alive.probe_webdav(self._sess(FakeResp(401)), "https://wd/", "u", "p")
        self.assertIn("401", str(cm.exception))

    def test_other_status_reports_code(self):
        with self.assertRaises(ProbeFailed) as cm:
            keep_alive.probe_webdav(self._sess(FakeResp(502)), "https://wd/", "u", "p")
        self.assertIn("502", str(cm.exception))

    def test_network_error(self):
        with self.assertRaises(ProbeFailed) as cm:
            keep_alive.probe_webdav(
                self._sess(requests.exceptions.Timeout("slow")), "https://wd/", "u", "p")
        self.assertIn("网络异常", str(cm.exception))

    def test_http_url_rejected(self):
        # 审计 2026-12-16：Basic 凭据不能走明文 http，非 https 直接拒绝
        sess = self._sess(FakeResp(207))
        with self.assertRaises(ProbeFailed) as cm:
            keep_alive.probe_webdav(sess, "http://wd/", "u", "p")
        self.assertIn("https", str(cm.exception))
        sess.request.assert_not_called()


# ---------------------------------------------------------------- 配置加载
class TestLoadAccounts(unittest.TestCase):
    def test_env_var_parsed(self):
        with mock.patch.dict(os.environ, {"ACCOUNTS": "a@x.com:1, b@x.com:2"}, clear=True):
            got = keep_alive.load_accounts("unused.json")
        self.assertEqual([a.id for a in got], ["a@x.com", "b@x.com"])
        self.assertEqual(got[0].password, "1")

    def test_prefixed_env_var_wins_over_plain(self):
        with mock.patch.dict(os.environ,
                             {"INFINICLOUD_ACCOUNTS": "p:9", "ACCOUNTS": "plain:1"},
                             clear=True):
            got = keep_alive.load_accounts("unused.json")
        self.assertEqual([a.id for a in got], ["p"])
        self.assertEqual(got[0].password, "9")

    def test_env_var_malformed_entries_skipped(self):
        with mock.patch.dict(os.environ, {"ACCOUNTS": "no-colon, x: , :y, ok:z"}, clear=True):
            got = keep_alive.load_accounts("unused.json")
        self.assertEqual([a.id for a in got], ["ok"])

    def test_config_json(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            p.write_text(json.dumps({"accounts": [
                {"id": "a", "password": "1"}, {"id": "b", "password": "2"}]}))
            with mock.patch.dict(os.environ, {}, clear=True):
                got = keep_alive.load_accounts(str(p))
        self.assertEqual([a.id for a in got], ["a", "b"])

    def test_missing_config_exits_3(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SystemExit) as cm:
                keep_alive.load_accounts("/nonexistent/config.json")
        self.assertEqual(cm.exception.code, 3)

    def test_bad_json_exits_3(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            p.write_text("{not json")
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(SystemExit) as cm:
                    keep_alive.load_accounts(str(p))
        self.assertEqual(cm.exception.code, 3)

    def test_only_filter(self):
        with mock.patch.dict(os.environ, {"ACCOUNTS": "a:1,b:2"}, clear=True):
            self.assertEqual([x.id for x in keep_alive.load_accounts("x", ["a"])], ["a"])
            self.assertEqual(keep_alive.load_accounts("x", ["ghost"]), [])


class TestLoadWebdav(unittest.TestCase):
    def test_env_full(self):
        env = {"WEBDAV_URL": "https://wd/", "WEBDAV_USER": "u", "WEBDAV_PASS": "p"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(keep_alive.load_webdav("x"), ("https://wd/", "u", "p"))

    def test_prefixed_env_var_wins_over_plain(self):
        env = {
            "INFINICLOUD_WEBDAV_URL": "https://prefixed/",
            "INFINICLOUD_WEBDAV_USER": "pu",
            "INFINICLOUD_WEBDAV_PASS": "pp",
            "WEBDAV_URL": "https://plain/",
            "WEBDAV_USER": "u",
            "WEBDAV_PASS": "p",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(keep_alive.load_webdav("x"),
                             ("https://prefixed/", "pu", "pp"))

    def test_env_partial_returns_none(self):
        with mock.patch.dict(os.environ, {"WEBDAV_URL": "https://wd/"}, clear=True):
            self.assertIsNone(keep_alive.load_webdav("x"))

    def test_config_json(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            p.write_text(json.dumps({"webdav": {
                "url": "https://wd/", "user": "u", "password": "p"}}))
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(keep_alive.load_webdav(str(p)),
                                 ("https://wd/", "u", "p"))

    def test_nothing_configured_returns_none(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(keep_alive.load_webdav("/nonexistent.json"))


# ---------------------------------------------------------------- 入口
class TestMain(unittest.TestCase):
    def _run(self, argv, accounts, webdav=None, login_exc=None, probe_exc=None):
        with mock.patch.object(keep_alive, "load_accounts", return_value=accounts) as la, \
             mock.patch.object(keep_alive, "load_webdav", return_value=webdav) as lw, \
             mock.patch.object(keep_alive, "oauth_login",
                               side_effect=login_exc) as ol, \
             mock.patch.object(keep_alive, "probe_webdav",
                               side_effect=probe_exc) as pw, \
             mock.patch.object(keep_alive, "new_session", return_value=mock.Mock()), \
             mock.patch.object(keep_alive, "time", mock.Mock()):
            rc = keep_alive.main(argv)
        return rc, la, lw, ol, pw

    def test_success_no_webdav_configured(self):
        rc, _, lw, _, _ = self._run(
            ["--config", "c.json"], [Account("a", "1")])
        self.assertEqual(rc, 0)

    def test_login_failed_exit1(self):
        rc, *_ = self._run(["--config", "c.json"], [Account("a", "1")],
                            login_exc=LoginFailed(3, "x"))
        self.assertEqual(rc, 1)

    def test_probe_failed_exit2(self):
        rc, *_ = self._run(["--config", "c.json"], [Account("a", "1")],
                            webdav=("https://wd/", "u", "p"),
                            probe_exc=ProbeFailed("401"))
        self.assertEqual(rc, 2)

    def test_probe_success_exit0(self):
        rc, *_ = self._run(["--config", "c.json"], [Account("a", "1")],
                            webdav=("https://wd/", "u", "p"))
        self.assertEqual(rc, 0)

    def test_no_probe_flag_skips_probe(self):
        rc, _, _, _, probe = self._run(
            ["--config", "c.json", "--no-probe"], [Account("a", "1")],
            webdav=("https://wd/", "u", "p"))
        self.assertEqual(rc, 0)
        probe.assert_not_called()

    def test_no_accounts_exit3(self):
        rc, *_ = self._run(["--config", "c.json"], [])
        self.assertEqual(rc, 3)

    def test_list_returns_0(self):
        rc, *_ = self._run(["--list"], [Account("a", "1")])
        self.assertEqual(rc, 0)


# ---------------------------------------------------------------- 会话工厂
class TestSessions(unittest.TestCase):
    def test_new_session_user_agent_and_retry(self):
        s = keep_alive.new_session()
        self.assertEqual(s.headers["User-Agent"], USER_AGENT)
        for prefix in ("https://", "http://"):
            adapter = s.adapters[prefix]
            self.assertIsInstance(adapter, LegacyTLSAdapter)
            self.assertEqual(adapter.max_retries.total, 3)

    def test_tls_adapter_relaxes_seclevel(self):
        """init_poolmanager 给连接池注入了 SECLEVEL=1 的 SSL 上下文。"""
        adapter = LegacyTLSAdapter()
        with mock.patch("requests.adapters.HTTPAdapter.init_poolmanager",
                        return_value=None) as super_init:
            adapter.init_poolmanager(10, 10, block=False)
        ctx = super_init.call_args.kwargs["ssl_context"]
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)
        self.assertTrue(ctx.options & ssl.OP_NO_SSLv3)  # OP_NO_SSLv2 恒为 0，无法断言


if __name__ == "__main__":
    unittest.main(verbosity=2)


# ================================================================ 审查补强
# 以下用例先于实现编写（测试先行）：目标行为
#  1. fetch_otp_code 整个窗口复用一条 IMAP 连接（login 只发生一次）
#  2. 轮询期间新到的邮件能被同一连接看到
#  3. 连接中途断开时自动重连一次
#  4. 邮件 Date 头无时区（naive）按 UTC 处理，不与 aware since 比较崩溃
#  5. load_mail：配了 AUTH 没配 USER → 前置报错，不拖到 IMAP 登录
#  6. 搜索不再依赖 QQ 不可靠的 SINCE（改取最新 10 封）
class FakeImap:
    """脚本化的 imaplib.IMAP4_SSL 替身：inbox 可按轮次“来新邮件”。"""

    instances: list = []

    def __init__(self, host, port, inbox):
        self.inbox = inbox            # list[list[bytes]]：每轮可见的邮件（新→旧）
        self.round = 0
        self.logins = 0
        self.search_args = []
        self.fetch_calls = []
        self.drop_calls = 0           # 接下来的 N 次 fetch 模拟断线
        self.dropped_after = None     # 第 N 轮后连接断开（旧语义，保留兼容）
        FakeImap.instances.append(self)

    def login(self, user, pwd):
        self.logins += 1
        return ("OK", b"")

    def select(self, box):
        return ("OK", [b"1"])

    def search(self, charset, criteria):
        self.search_args.append((charset, criteria))
        n = len(self.inbox[self.round])
        return ("OK", [b" ".join(str(i + 1).encode() for i in range(n))])

    def fetch(self, uid, what):
        if self.drop_calls > 0:
            self.drop_calls -= 1
            raise imaplib.IMAP4.error(b"connection lost")
        if self.dropped_after is not None and self.round > self.dropped_after:
            raise imaplib.IMAP4.error(b"connection lost")
        self.fetch_calls.append(uid)
        idx = int(uid) - 1
        return ("OK", [(uid, self.inbox[self.round][idx])])

    def next_round(self):
        self.round += 1

    def logout(self):
        pass


def _otp_mail(code: str, when: str = "") -> bytes:
    hdr = "From: no-reply@sso.infinicloud.com\r\n" \
          "Subject: InfiniCloud: Your Verification Code\r\n"
    if when:
        hdr += f"Date: {when}\r\n"
    return hdr.encode() + b"\r\nVerification Code: " + code.encode() + b"\r\n"


class TestOtpFetchConnection(unittest.TestCase):
    """P1：整个取码窗口复用一条 IMAP 连接（不再每轮重新登录）。"""

    def _run_fetch(self, inbox, since=None, wait=0, drop=None):
        import datetime as dt
        FakeImap.instances.clear()
        mail = keep_alive.MailConfig("imap.qq.com:993", "u@qq.com", "AUTH")
        since = since or (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=30))
        with mock.patch.object(keep_alive.imaplib, "IMAP4_SSL",
                               side_effect=lambda h, p: FakeImap(h, p, inbox)), \
             mock.patch.object(keep_alive, "time"):
            code = keep_alive.fetch_otp_code(mail, since=since, wait=wait)
        return code

    def test_finds_email_that_arrives_later(self):
        """第 1 轮收件箱为空，第 2 轮新邮件到 → 同一连接取到（模拟 SMTP 延迟送达）。"""
        inbox = [
            [_otp_mail("111222", "Fri, 18 Dec 2026 01:00:00 +0000")],  # 旧邮件（< since）
            [_otp_mail("222333", "Fri, 18 Dec 2026 02:00:00 +0000"),
             _otp_mail("111222", "Fri, 18 Dec 2026 01:00:00 +0000")],
        ]
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        since = now - dt.timedelta(minutes=5)
        # 让两封的 Date 都落在 since 前后：旧=30 分钟前，新=刚
        inbox[0] = [_otp_mail("111222",
                    (now - dt.timedelta(minutes=30)).strftime("%a, %d %b %Y %H:%M:%S +0000"))]
        inbox[1] = [_otp_mail("222333",
                    now.strftime("%a, %d %b %Y %H:%M:%S +0000")), *inbox[0]]
        with mock.patch.object(keep_alive.imaplib, "IMAP4_SSL",
                               side_effect=lambda h, p: FakeImap(h, p, inbox)), \
             mock.patch.object(keep_alive, "time") as tm:
            # 每轮之间推进 FakeImap 的轮次
            orig_sleep = tm.sleep
            def advance(*_a, **_k):
                for f in FakeImap.instances:
                    f.next_round()
            tm.sleep.side_effect = advance
            code = keep_alive.fetch_otp_code(
                keep_alive.MailConfig("imap.qq.com:993", "u", "AUTH"),
                since=since, wait=20, interval=10)
        self.assertEqual("222333", code)
        self.assertEqual(1, len(FakeImap.instances))          # 只开过一条连接
        self.assertEqual(1, FakeImap.instances[0].logins)     # 只登录过一次

    def test_reconnects_once_if_dropped(self):
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        since = now - dt.timedelta(minutes=5)
        fresh = now.strftime("%a, %d %b %Y %H:%M:%S +0000")
        inbox = [[], [_otp_mail("444555", fresh)]]
        FakeImap.instances.clear()
        conn = FakeImap("imap.qq.com", 993, inbox)
        conn.drop_calls = 1       # 第 2 轮第一次取信时断线，实现应重连后立即重试
        with mock.patch.object(keep_alive.imaplib, "IMAP4_SSL", return_value=conn), \
             mock.patch.object(keep_alive, "time") as tm:
            def advance(*_a, **_k):
                conn.next_round()
            tm.sleep.side_effect = advance
            code = keep_alive.fetch_otp_code(
                keep_alive.MailConfig("imap.qq.com:993", "u", "AUTH"),
                since=since, wait=20, interval=10)
        self.assertEqual("444555", code)
        self.assertGreaterEqual(conn.logins, 2)   # 断开后重新登录过

    def test_search_does_not_depend_on_since_filter(self):
        """QQ 的 SINCE 不可靠 + GHA 是 UTC 时区：搜索改全量取最新 N 封。"""
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        since = now - dt.timedelta(minutes=5)
        inbox = [[_otp_mail("666777", now.strftime("%a, %d %b %Y %H:%M:%S +0000"))]]
        conn = FakeImap("imap.qq.com", 993, inbox)
        FakeImap.instances.clear()
        with mock.patch.object(keep_alive.imaplib, "IMAP4_SSL", return_value=conn), \
             mock.patch.object(keep_alive, "time"):
            keep_alive.fetch_otp_code(
                keep_alive.MailConfig("imap.qq.com:993", "u", "AUTH"),
                since=since, wait=0)
        for charset, criteria in conn.search_args:
            self.assertNotIn("SINCE", criteria.upper())

    def test_naive_date_header_treated_as_utc(self):
        """P1：Date 头解析成 naive datetime 时按 UTC 解释，不与 aware since 比较崩溃。"""
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        naive_str = now.strftime("%a, %d %b %Y %H:%M:%S -0000")  # parsedate → naive
        inbox = [[_otp_mail("777888", naive_str)]]
        conn = FakeImap("imap.qq.com", 993, inbox)
        FakeImap.instances.clear()
        with mock.patch.object(keep_alive.imaplib, "IMAP4_SSL", return_value=conn), \
             mock.patch.object(keep_alive, "time"):
            code = keep_alive.fetch_otp_code(
                keep_alive.MailConfig("imap.qq.com:993", "u", "AUTH"),
                since=now - dt.timedelta(minutes=5), wait=0)
        self.assertEqual("777888", code)

    def test_gate_tolerance_accepts_email_30s_before_since(self):
        """门禁容差：邮件 Date 头只有秒精度，而 since（t0）在发码 POST 之后才取，
        新邮件会早于 since 零点几秒——30 秒内的"旧邮件"必须放行（P1 2026-12-15：
        13:23 的 run 被 05:23:02.000 的 Date 头误杀，白等满 600s 超时）。"""
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        near = _otp_mail("333444",
                         (now - dt.timedelta(seconds=30)).strftime("%a, %d %b %Y %H:%M:%S +0000"))
        inbox = [[near]]
        conn = FakeImap("imap.qq.com", 993, inbox)
        FakeImap.instances.clear()
        with mock.patch.object(keep_alive.imaplib, "IMAP4_SSL", return_value=conn), \
             mock.patch.object(keep_alive, "time"):
            code = keep_alive.fetch_otp_code(
                keep_alive.MailConfig("imap.qq.com:993", "u", "AUTH"),
                since=now, wait=0)
        self.assertEqual("333444", code)

    def test_gate_still_rejects_email_far_before_since(self):
        """120 秒前的邮件（超出 90 秒容差）依旧排除——容差不吞旧 flow 的码。"""
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        far = _otp_mail("555666",
                        (now - dt.timedelta(seconds=120)).strftime("%a, %d %b %Y %H:%M:%S +0000"))
        inbox = [[far]]
        conn = FakeImap("imap.qq.com", 993, inbox)
        FakeImap.instances.clear()
        with mock.patch.object(keep_alive.imaplib, "IMAP4_SSL", return_value=conn), \
             mock.patch.object(keep_alive, "time"):
            with self.assertRaises(keep_alive.OtpFetchFailed) as cm:
                keep_alive.fetch_otp_code(
                    keep_alive.MailConfig("imap.qq.com:993", "u", "AUTH"),
                    since=now, wait=0)
        self.assertIn("未取到", str(cm.exception))

    def test_failed_message_since_in_local_time(self):
        """OtpFetchFailed 的 since 显示为本地时间（workflow 设了 TZ=Asia/Shanghai，
        用户不再对着 +00:00 换算 8 小时）。"""
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        conn = FakeImap("imap.qq.com", 993, [[]])
        FakeImap.instances.clear()
        with mock.patch.object(keep_alive.imaplib, "IMAP4_SSL", return_value=conn), \
             mock.patch.object(keep_alive, "time"):
            with self.assertRaises(keep_alive.OtpFetchFailed) as cm:
                keep_alive.fetch_otp_code(
                    keep_alive.MailConfig("imap.qq.com", "u", "AUTH"),
                    since=now, wait=0)
        msg = str(cm.exception)
        expected = now.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        self.assertIn(expected, msg)
        self.assertNotIn(now.isoformat(), msg)  # 不再是 UTC isoformat


class TestLoadMailStrict(unittest.TestCase):
    """P2：配了授权码没配邮箱地址 → 加载时即报错（不拖到 IMAP 登录的 AUTHFAILED）。"""

    def test_auth_without_user_raises(self):
        with mock.patch.dict(os.environ,
                             {"INFINICLOUD_IMAP_AUTH": "AUTH",
                              "INFINICLOUD_IMAP_USER": ""}, clear=True):
            with self.assertRaises(ValueError) as cm:
                keep_alive.load_mail()
        self.assertIn("IMAP_USER", str(cm.exception))


class TestImapLatestCount(unittest.TestCase):
    """P2：收件箱取最新 10 封（垃圾邮件多时不漏 OTP 邮件）。"""

    def test_fetches_ten_newest(self):
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        fresh = now.strftime("%a, %d %b %Y %H:%M:%S +0000")
        ten = [_otp_mail("123456" if i == 0 else str(100000 + i), fresh)
               for i in range(10)]
        conn = FakeImap("imap.qq.com", 993, [ten])
        FakeImap.instances.clear()
        with mock.patch.object(keep_alive.imaplib, "IMAP4_SSL", return_value=conn), \
             mock.patch.object(keep_alive, "time"):
            keep_alive.fetch_otp_code(
                keep_alive.MailConfig("imap.qq.com:993", "u", "AUTH"),
                since=now - dt.timedelta(minutes=5), wait=0)
        # 10 封全部被取回（搜索后取最新 N；旧实现是 6 → 红灯）
        self.assertEqual(len(conn.fetch_calls), 10)
