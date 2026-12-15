"""keep_alive.py 的离线单元测试：所有网络交互都用 mock，不访问真实服务。

运行（在仓库根目录）:
    python3 -m unittest discover -s tests -v
"""

import json
import os
import ssl
import sys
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


class FakeResp:
    """最小化的 requests.Response 替身。"""

    def __init__(self, status_code=200, headers=None, text="", url=""):
        self.status_code = status_code
        self.headers = headers or {}
        self.text = text
        self.url = url


def success_session(page_url="https://login.infini-cloud.net/oauth2/authorize"):
    """五步全通过的 mock session。

    返回 (sess, responses)：responses 是 get 调用的响应表（按调用顺序），
    失败用例取子表改第 N 项即可（mock 消费 side_effect 后不能再下标访问）。
    get 共 4 次：[1] SSO 入口、[2] 登录页、[4] 授权跳转、[5] My Page。
    """
    responses = [
        FakeResp(302, headers={"Location": page_url}),       # [1]
        FakeResp(200, url=f"{page_url}?state=state-1"),      # [2]
        FakeResp(302),                                       # [4]
        FakeResp(200, text="<html>My Page / Logout</html>"),  # [5]
    ]
    sess = mock.Mock()
    sess.get.side_effect = list(responses)
    sess.post.return_value = FakeResp(302, headers={"Location": "https://auth/ok"})
    return sess, responses


# ---------------------------------------------------------------- 登录流程
class TestOauthLogin(unittest.TestCase):
    def setUp(self):
        self.acct = Account("user@example.com", "hunter2")

    def test_success_posts_expected_form_fields(self):
        sess, _ = success_session()
        keep_alive.oauth_login(sess, self.acct)  # 不应抛异常

        args, kw = sess.post.call_args
        self.assertEqual(args[0], SVC["oauth_post"])
        data = kw["data"]
        self.assertEqual(data["id"], "user@example.com")
        self.assertEqual(data["password"], "hunter2")
        self.assertEqual(data["client_id"], SVC["client_id"])
        self.assertEqual(data["state"], "state-1")
        self.assertEqual(data["response_type"], "code")
        self.assertEqual(data["scope"], "all")
        self.assertEqual(data["redirect_uri"], SVC["redirect_uri"])
        self.assertEqual(kw["allow_redirects"], False)
        self.assertEqual(kw["timeout"], TIMEOUT)

    def test_success_first_request_hits_sso_entry(self):
        sess, _ = success_session()
        keep_alive.oauth_login(sess, self.acct)
        args, kw = sess.get.call_args_list[0]
        self.assertEqual(args[0], SVC["sso_entry"])
        self.assertEqual(kw["allow_redirects"], False)

    def test_step1_non_302_fails(self):
        sess, r = success_session()
        sess.get.side_effect = [FakeResp(200)] + r[1:]
        with self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct)
        self.assertEqual(cm.exception.step, 1)

    def test_step1_missing_location_fails(self):
        sess, r = success_session()
        sess.get.side_effect = [FakeResp(302)] + r[1:]
        with self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct)
        self.assertEqual(cm.exception.step, 1)

    def test_step2_non_200_fails(self):
        sess, r = success_session()
        sess.get.side_effect = [r[0], FakeResp(500)]
        with self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct)
        self.assertEqual(cm.exception.step, 2)

    def test_step2_no_state_fails(self):
        sess, r = success_session()
        sess.get.side_effect = [r[0], FakeResp(200, url="https://x/")]
        with self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct)
        self.assertEqual(cm.exception.step, 2)
        self.assertIn("state", str(cm.exception))

    def test_step3_non_302_fails(self):
        sess, _ = success_session()
        sess.post.return_value = FakeResp(200, text="<form>")
        with self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct)
        self.assertEqual(cm.exception.step, 3)

    def test_step4_non_302_fails(self):
        sess, r = success_session()
        sess.get.side_effect = [r[0], r[1], FakeResp(200), r[3]]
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

    def test_network_error_maps_to_step0(self):
        sess = mock.Mock()
        sess.get.side_effect = requests.exceptions.ConnectionError("boom")
        with self.assertRaises(LoginFailed) as cm:
            keep_alive.oauth_login(sess, self.acct)
        self.assertEqual(cm.exception.step, 0)
        self.assertIn("boom", str(cm.exception))


class TestPullState(unittest.TestCase):
    def test_url_query_wins(self):
        r = FakeResp(200, url="https://x/?state=abc",
                     text='<input name="state" value="from-form">')
        self.assertEqual(keep_alive._pull_state(r), "abc")

    def test_html_form_fallback(self):
        r = FakeResp(200, url="https://x/",
                     text='<input type="hidden" name="state" value="xyz">')
        self.assertEqual(keep_alive._pull_state(r), "xyz")

    def test_absent_returns_none(self):
        self.assertIsNone(keep_alive._pull_state(FakeResp(200, url="https://x/")))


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
