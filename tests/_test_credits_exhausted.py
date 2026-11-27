"""14018 额度耗尽要按余额保护处理，不能再当 60 秒频率限流。

真实 429 正文：
  {"error":{"data":{"code":14018,"msg":"额度已用尽..."}}}
它没有重置墙钟，旧路径会挂一个 60 秒的模型冷却，随后又把空账号派出去。
本套件钉住两条：

  1. 14018（含嵌套 error.data）被识别为额度耗尽；6004 / 裸频率限制不算。
  2. 控制台单账号/一键测试也走同一个长停放，并标记为额度耗尽。
"""
import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wb_accounts as A
import wb_proxy as P

MODEL = "deepseek-v4.1-flash"
EXHAUSTED = json.dumps({
    "error": {"data": {
        "code": 14018,
        "msg": "额度已用尽，请访问以下链接，购买加量包以获取更多额度",
        "requestId": "test-14018",
    }}}, ensure_ascii=False)


def make_account(uid="u-14018"):
    return A.Account({
        "uid": uid,
        "realm": "cn",
        "domain": "www.codebuddy.cn",
        "accessToken": "x.y.z",
        "nickname": uid,
        "enabled": True,
        "credits": {"remain": 5},
    })


class CreditsExhaustedClassifierTests(unittest.TestCase):
    def test_14018_in_error_data_is_balance_exhausted(self):
        self.assertTrue(A.credits_exhausted(429, EXHAUSTED))

    def test_other_429_shapes_are_not_balance_exhausted(self):
        self.assertFalse(A.credits_exhausted(
            429, '{"code":6004,"msg":"使用量已超出频率限制"}'))
        self.assertFalse(A.credits_exhausted(
            429, "usage exceeds frequency limit"))

    def test_402_keeps_the_same_long_park_semantics(self):
        self.assertTrue(A.credits_exhausted(402, "insufficient credits"))


class RequestPathTests(unittest.TestCase):
    def setUp(self):
        self.old_pool = P.POOL
        self.addCleanup(setattr, P, "POOL", self.old_pool)
        directory = tempfile.mkdtemp(prefix="wb-14018-request-")
        self.account = make_account()
        path = os.path.join(directory, self.account.uid + ".json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({
                "uid": self.account.uid,
                "realm": self.account.realm,
                "domain": self.account.domain,
                "accessToken": self.account.access_token,
                "nickname": self.account.nickname,
                "credits": {"remain": 5},
            }, fh, ensure_ascii=False)
        self.pool = A.AccountPool(directory)
        self.pool.load()
        self.account = self.pool.get(self.account.uid)
        P.POOL = self.pool

    def _always_429(self, *_args, **_kwargs):
        raise urllib.error.HTTPError(
            "https://up/v2/chat/completions", 429, "rate limited", {},
            io.BytesIO(EXHAUSTED.encode("utf-8")))

    def test_14018_parks_the_account_for_balance_not_model_cooldown(self):
        before = time.time()
        with mock.patch.object(A, "urlopen", self._always_429):
            with self.assertRaises(P.RateLimited):
                P.open_upstream(
                    {"model": MODEL,
                     "messages": [{"role": "user", "content": "hi"}]},
                    target_realm="cn")
        self.assertGreater(self.account.balance_until, before + 3600)
        self.assertNotIn(MODEL, self.account.model_cooldowns)


class PanelProbeTests(unittest.TestCase):
    class Route(object):
        def __init__(self, account):
            self.account = account

        def _json(self, code, obj):
            return code, obj

        def _error(self, code, msg, kind=None):
            return code, {"error": msg}

    def setUp(self):
        self.old_pool = P.POOL
        self.account = make_account("u-probe-14018")
        self.addCleanup(setattr, P, "POOL", self.old_pool)
        P.POOL = mock.Mock()
        P.POOL.get.return_value = self.account
        self.old_texts = P._ensure_pools
        P._ensure_pools = lambda: (None, None)
        self.addCleanup(setattr, P, "_ensure_pools", self.old_texts)

    def _always_429(self, *_args, **_kwargs):
        raise urllib.error.HTTPError(
            "https://up/v2/chat/completions", 429, "rate limited", {},
            io.BytesIO(EXHAUSTED.encode("utf-8")))

    def test_panel_test_reports_balance_and_parks_the_account(self):
        route = self.Route(self.account)
        with mock.patch.object(A, "urlopen", self._always_429):
            code, body = P.Handler._route_accounts_test(
                route, {"uid": self.account.uid, "model": MODEL})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertIn("额度已用尽", body["error"])
        self.assertIn("不是频率限流", body["error"])
        self.assertGreater(self.account.throttle_wait(), 3600)


if __name__ == "__main__":
    unittest.main(verbosity=2)
