#!/usr/bin/env python3
"""Offline tests for check_environment.py; no network or real credentials."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_environment as ce

ACCOUNT = "a" * 28 + "40c9"
TOKEN = "secret-token-must-not-leak"
D1_ID = "d1-full-id-must-not-leak"
BUCKET = "ctamap-public"
DOMAIN = "www.shengshixian.com"


class FakeAPI:
    def __init__(self, pages=True, domains=True, d1=True, r2=True, access=True,
                 bindings=True):
        self.calls = []
        self.pages = pages
        self.domains = domains
        self.d1 = d1
        self.r2 = r2
        self.access = access
        self.bindings = bindings

    @staticmethod
    def _ok(result):
        return 200, {"success": True, "result": result}

    @staticmethod
    def _fail():
        return 403, {"success": False, "errors": [{"code": 10000, "message": "denied"}]}

    def __call__(self, url, token):
        self.calls.append(url)
        assert token == TOKEN
        assert url.startswith("https://api.cloudflare.com/client/v4/accounts/")
        if url.endswith("/pages/projects/shengshixian"):
            if not self.pages:
                return self._fail()
            project = {"name": "shengshixian", "deployment_configs": {"production": {}}}
            if self.bindings:
                project["deployment_configs"]["production"].update({
                    "d1_databases": [{"binding": "DB", "database_id": D1_ID}],
                    "r2_buckets": [{"binding": "DATA", "bucket_name": BUCKET}],
                })
            return self._ok(project)
        if url.endswith("/pages/projects/shengshixian/domains"):
            if not self.domains:
                return self._fail()
            return self._ok([{"name": DOMAIN, "status": "active"}])
        if url.endswith("/d1/database"):
            if not self.d1:
                return self._fail()
            return self._ok([{"uuid": D1_ID, "name": "ctamap-review"}])
        if url.endswith("/r2/buckets"):
            if not self.r2:
                return self._fail()
            return self._ok({"buckets": [{"name": BUCKET}]})
        if url.endswith("/access/apps"):
            if not self.access:
                return self._fail()
            return self._ok([])
        raise AssertionError("unexpected URL: " + url)


class FakeResponse:
    def __init__(self, status=200, body=None):
        self.status = status
        self._body = json.dumps(body if body is not None else {"success": True}).encode()

    def read(self, _limit):
        return self._body


class FakeConnection:
    def __init__(self, response):
        self.response = response
        self.requested = None
        self.closed = False

    def request(self, method, target, headers=None):
        assert method == "GET"
        self.requested = (target, headers)

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


class CheckEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env_path = Path(self.tmp.name) / "missing.env"

    def test_missing_credentials_exits_without_network(self):
        api = FakeAPI()
        out = io.StringIO()
        code = ce.run(env_file=self.env_path, environ={}, get=api, out=out)
        self.assertEqual(code, 2)
        self.assertEqual(api.calls, [])
        self.assertIn("缺失", out.getvalue())
        self.assertIn("未执行预检", out.getvalue())

    def test_account_suffix_mismatch_exits_without_network(self):
        api = FakeAPI()
        out = io.StringIO()
        code = ce.run(
            env_file=self.env_path,
            environ={"CLOUDFLARE_ACCOUNT_ID": "b" * 32, "CLOUDFLARE_API_TOKEN": TOKEN},
            get=api, out=out,
        )
        self.assertEqual(code, 1)
        self.assertEqual(api.calls, [])
        self.assertNotIn("b" * 32, out.getvalue())

    def test_env_file_success_and_no_secret_leak(self):
        self.env_path.write_text(
            f"CLOUDFLARE_ACCOUNT_ID={ACCOUNT}\nCLOUDFLARE_API_TOKEN={TOKEN}\n",
            encoding="utf-8",
        )
        api = FakeAPI()
        out = io.StringIO()
        code = ce.run(env_file=self.env_path, environ={}, get=api, out=out)
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("缺项: 无", text)
        self.assertIn("自定义域www.shengshixian.com: 具备", text)
        self.assertIn("Pages绑定D1 DB: 具备", text)
        self.assertIn("Pages绑定R2 DATA: 具备", text)
        self.assertIn("写权限: 未验证", text)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(ACCOUNT, text)
        self.assertNotIn(D1_ID, text)
        self.assertTrue(all(
            url.startswith("https://api.cloudflare.com/client/v4/") for url in api.calls
        ))

    def test_env_var_fallback_and_missing_items(self):
        api = FakeAPI(pages=False, domains=False, d1=False, r2=False, access=False,
                      bindings=False)
        out = io.StringIO()
        code = ce.run(
            env_file=self.env_path,
            environ={"CLOUDFLARE_ACCOUNT_ID": ACCOUNT, "CLOUDFLARE_API_TOKEN": TOKEN},
            get=api, out=out,
        )
        self.assertEqual(code, 1)
        text = out.getvalue()
        self.assertIn("缺项:", text)
        self.assertIn("D1读取权限", text)
        self.assertIn("Access读取权限", text)
        self.assertNotIn("可写", text)
        self.assertNotIn(TOKEN, text)

    def test_url_policy_blocks_non_official_and_http(self):
        bad = [
            "http://api.cloudflare.com/client/v4/accounts/x/pages/projects/shengshixian",
            "https://assumed.cloudflare.com/client/v4/accounts/x/pages/projects/shengshixian",
            "https://evil.example/client/v4/accounts/x/pages/projects/shengshixian",
            "https://user:pass@api.cloudflare.com/client/v4/accounts/x/pages/projects/shengshixian",
        ]
        for url in bad:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    ce.validate_url(url)

    def test_redirect_is_refused(self):
        conn = FakeConnection(FakeResponse(302))
        url = "https://api.cloudflare.com/client/v4/accounts/x/pages/projects/shengshixian"
        with self.assertRaises(ce.RedirectRefused):
            ce._http_get(url, TOKEN, lambda: conn)
        self.assertTrue(conn.closed)
        self.assertEqual(
            conn.requested[0], "/client/v4/accounts/x/pages/projects/shengshixian"
        )


class MailOwnerAcceptanceTests(unittest.TestCase):
    def test_self_test_cli_is_offline_and_synthetic(self):
        out = io.StringIO()
        with mock.patch.object(ce, "default_get", side_effect=AssertionError("network used")):
            with contextlib.redirect_stdout(out):
                code = ce.main(["--mail-owner-self-test"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["self_test"], "PASS")
        self.assertTrue(data["synthetic_only"])
        self.assertFalse(data["values_emitted"])

    def test_cli_accepts_explicit_synthetic_inputs(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            config = td / "config.env"
            config.write_text(
                "\n".join(
                    f"{key}=synthetic-{index}"
                    for index, key in enumerate(ce.MAIL_OWNER_CONFIG_KEYS)
                ) + "\n",
                encoding="utf-8",
            )
            probe = td / "probe.json"
            probe.write_text(json.dumps({
                "status": 200,
                "user": None,
                "providers": {"email": True, "github": True},
                "set_cookie_present": False,
            }), encoding="utf-8")
            events = ce.MAIL_OWNER_EVENT_TYPES
            channels = ce.MAIL_OWNER_EVENT_CHANNELS
            evidence = td / "evidence.json"
            evidence.write_text(json.dumps({
                "channels": {"otp_observable": True, "owner_notify_observable": True},
                "synthetic": {},
                "real": {
                    "sends": [
                        {
                            "send_id": f"synthetic-send-{event}",
                            "event_type": event,
                            "accepted": True,
                            "message_id_present": True,
                        }
                        for event in events
                    ],
                    "inbox_confirmations": [
                        {
                            "send_id": f"synthetic-send-{event}",
                            "event_type": event,
                            "received": True,
                            "source": "controlled_mailbox_probe",
                            "source_id": f"synthetic-receipt-{event}",
                            "channel": channels[event],
                        }
                        for event in events
                    ],
                },
            }), encoding="utf-8")
            out = io.StringIO()
            with mock.patch.object(ce, "default_get", side_effect=AssertionError("network used")):
                with contextlib.redirect_stdout(out):
                    code = ce.main([
                        "--mail-owner-config", str(config),
                        "--mail-owner-public-probe", str(probe),
                        "--mail-owner-evidence", str(evidence),
                    ])
            self.assertEqual(code, 0)
            result = json.loads(out.getvalue())
            self.assertTrue(result["owner_fields_ready"])
            self.assertTrue(result["notification_available"])
            self.assertTrue(result["otp_registration_verified"])
            self.assertTrue(result["otp_relogin_verified"])
            self.assertTrue(result["public_message_notification_verified"])
            self.assertTrue(result["private_clue_notification_verified"])
            self.assertFalse(result["values_emitted"])


if __name__ == "__main__":
    unittest.main()
