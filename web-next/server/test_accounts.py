"""accounts.py 的标准库 unittest 测试。

运行：在 server 目录执行 ``python test_accounts.py``，或在项目根目录执行
``python -m unittest discover -s server -p "test_accounts.py"``。

测试只使用隔离临时 SQLite（CTAMAP_PROPOSALS_DB）、本地假 Resend 捕获端点与
本地假 GitHub 授权端点；不发出真实邮件、不访问真实 GitHub、不读取真实
runtime/auth.env 或真实账号库。所有请求对象均为内存桩。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.parse
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import accounts  # noqa: E402
import proposals  # noqa: E402

HOST = "127.0.0.1:8912"
ORIGIN = "http://127.0.0.1:8912"
EMAIL = "alice@example.com"
EMAIL_FROM = "CTAmap <no-reply@example.test>"
EMAIL_KEY = "re_test_key_never_real"
GITHUB_ID = "gh_test_id"
GITHUB_SECRET = "gh_test_secret_never_real"
GITHUB_ORIGIN = "http://127.0.0.1:8912"


class FakeExternalState:
    def __init__(self):
        self.email_requests = []
        self.token_requests = []
        self.user_requests = []
        self.emails_requests = []
        self.email_fail = False
        self.token_fail = False
        self.user_fail = False
        self.emails_fail = False
        self.emails_fail_page = None
        self.emails_pages = None
        self.expected_challenge = None
        self.user_data = {
            "id": 987654,
            "login": "octocat",
            "name": "Octo Cat",
            "email": "private@example.com",
        }
        self.emails_data = [
            {
                "email": "octocat@example.com",
                "primary": True,
                "verified": True,
                "visibility": "private",
            },
            {
                "email": "unverified@example.com",
                "primary": False,
                "verified": False,
                "visibility": None,
            },
        ]


class FakeExternalHandler(BaseHTTPRequestHandler):
    server_version = "FakeExternal/1.0"

    def log_message(self, fmt, *args):  # noqa: A002
        return

    def _state(self):
        return self.server.fake_state

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        return self.rfile.read(length)

    def _json(self, status, payload, extra_headers=None):
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for key, value in (extra_headers or {}).items():
            self.send_header(str(key), str(value))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):  # noqa: N802
        state = self._state()
        raw = self._read_body()
        if self.path == "/emails":
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                payload = {}
            state.email_requests.append(
                {
                    "authorization": self.headers.get("Authorization", ""),
                    "content_type": self.headers.get("Content-Type", ""),
                    "payload": payload,
                }
            )
            if state.email_fail:
                self._json(500, {"message": "fake failure"})
            else:
                self._json(200, {"id": "fake-email-id"})
            return
        if self.path == "/login/oauth/access_token":
            form = urllib.parse.parse_qs(raw.decode("utf-8"), keep_blank_values=True)
            state.token_requests.append(
                {key: values[0] if values else "" for key, values in form.items()}
            )
            if state.token_fail:
                self._json(400, {"error": "invalid_grant"})
                return
            if state.expected_challenge:
                verifier = form.get("code_verifier", [""])[0]
                digest = hashlib.sha256(verifier.encode("ascii")).digest()
                challenge = (
                    base64.urlsafe_b64encode(digest)
                    .rstrip(b"=")
                    .decode("ascii")
                )
                if challenge != state.expected_challenge:
                    self._json(400, {"error": "invalid_grant"})
                    return
            self._json(
                200,
                {
                    "access_token": "fake-access-token",
                    "token_type": "bearer",
                    "scope": "read:user",
                },
            )
            return
        self._json(404, {"error": "not found"})

    def do_GET(self):  # noqa: N802
        state = self._state()
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if route == "/user":
            state.user_requests.append(
                {
                    "authorization": self.headers.get("Authorization", ""),
                    "accept": self.headers.get("Accept", ""),
                }
            )
            if state.user_fail:
                self._json(401, {"message": "bad credentials"})
            else:
                self._json(200, state.user_data)
            return
        if route == "/user/emails":
            try:
                page = int(query.get("page", ["1"])[0])
                if page < 1:
                    page = 1
            except (TypeError, ValueError):
                page = 1
            state.emails_requests.append(
                {
                    "authorization": self.headers.get("Authorization", ""),
                    "accept": self.headers.get("Accept", ""),
                    "page": page,
                    "path": self.path,
                }
            )
            if state.emails_fail or state.emails_fail_page == page:
                self._json(500, {"message": "fake emails failure"})
                return
            if state.emails_pages is not None:
                if page > len(state.emails_pages):
                    self._json(200, [])
                    return
                payload = state.emails_pages[page - 1]
                extra = {}
                if page < len(state.emails_pages):
                    extra["Link"] = (
                        '<http://fake-github.test/user/emails?page=%d>; rel="next"'
                        % (page + 1)
                    )
                self._json(200, payload, extra_headers=extra or None)
                return
            self._json(200, state.emails_data)
            return
        self._json(404, {"error": "not found"})


class Handler:
    """模拟 BaseHTTPRequestHandler 的内存桩。"""

    def __init__(
        self,
        command="GET",
        path="/",
        body=b"",
        headers=None,
        client=("127.0.0.1", 50000),
    ):
        self.command = command
        self.path = path
        self.wfile = io.BytesIO()
        self.rfile = io.BytesIO(body)
        self.client_address = client
        self.status = None
        self.response_headers = {}
        self.set_cookies = []
        self.headers = Message()
        provided = {
            str(key).lower(): value for key, value in (headers or {}).items()
        }
        if "host" not in provided:
            self.headers["Host"] = HOST
        if "origin" not in provided:
            self.headers["Origin"] = ORIGIN
        for key, value in (headers or {}).items():
            if value is None:
                try:
                    del self.headers[key]
                except KeyError:
                    pass
            else:
                self.headers[key] = value

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.response_headers[name] = value
        if name.lower() == "set-cookie":
            self.set_cookies.append(value)

    def end_headers(self):
        pass

    def body_json(self):
        raw = self.wfile.getvalue()
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))

    def body_text(self):
        return self.wfile.getvalue().decode("utf-8", errors="replace")


def cookie_token(set_cookies, name=accounts.SESSION_COOKIE):
    prefix = name + "="
    for cookie in set_cookies:
        if cookie.startswith(prefix):
            return cookie.split(";", 1)[0][len(prefix):]
    return None


def cookie_header_value(set_cookies, name=accounts.SESSION_COOKIE):
    prefix = name + "="
    for cookie in set_cookies:
        if cookie.startswith(prefix):
            return cookie
    return None


class AccountsTestBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_file = Path(self.temp.name) / "runtime" / "proposals.sqlite"

        self.db_env = patch.dict(
            os.environ,
            {
                proposals.DB_ENV_VAR: str(self.db_file),
                "NO_PROXY": "127.0.0.1,localhost",
                "no_proxy": "127.0.0.1,localhost",
            },
        )
        self.db_env.start()
        self.addCleanup(self.db_env.stop)

        self.now = 1_700_000_000
        self.clock_patch = patch.object(
            accounts, "_now", side_effect=lambda: self.now
        )
        self.clock_patch.start()
        self.addCleanup(self.clock_patch.stop)

        self.auth_cfg = {
            "RESEND_API_KEY": "",
            "AUTH_EMAIL_FROM": "",
            "GITHUB_CLIENT_ID": "",
            "GITHUB_CLIENT_SECRET": "",
            "AUTH_ORIGIN": "",
        }
        if accounts._account_config_module is not None:
            self.config_patch = patch.object(
                accounts._account_config_module,
                "auth_config",
                side_effect=lambda *args, **kwargs: dict(self.auth_cfg),
            )
        else:  # pragma: no cover
            self.config_patch = patch.object(
                accounts,
                "_load_config",
                side_effect=lambda: dict(self.auth_cfg),
            )
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)

        self.fake_state = FakeExternalState()
        self.fake_server = ThreadingHTTPServer(
            ("127.0.0.1", 0), FakeExternalHandler
        )
        self.fake_server.daemon_threads = True
        self.fake_server.fake_state = self.fake_state
        self.fake_thread = threading.Thread(
            target=self.fake_server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self.fake_thread.start()
        self.addCleanup(self._close_fake_server)
        self.base_url = "http://127.0.0.1:%d" % self.fake_server.server_address[1]

        for target, value in (
            ("RESEND_API_URL", self.base_url + "/emails"),
            ("GITHUB_TOKEN_URL", self.base_url + "/login/oauth/access_token"),
            ("GITHUB_USER_URL", self.base_url + "/user"),
            ("GITHUB_EMAILS_URL", self.base_url + "/user/emails"),
        ):
            patcher = patch.object(accounts, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _close_fake_server(self):
        self.fake_server.shutdown()
        self.fake_server.server_close()
        self.fake_thread.join(timeout=5)

    # -- helpers ---------------------------------------------------------

    def enable_email(self):
        self.auth_cfg.update(
            {
                "RESEND_API_KEY": EMAIL_KEY,
                "AUTH_EMAIL_FROM": EMAIL_FROM,
            }
        )

    def enable_github(self):
        self.auth_cfg.update(
            {
                "GITHUB_CLIENT_ID": GITHUB_ID,
                "GITHUB_CLIENT_SECRET": GITHUB_SECRET,
                "AUTH_ORIGIN": GITHUB_ORIGIN,
            }
        )

    def request(
        self,
        method,
        path,
        *,
        query=None,
        body=b"",
        headers=None,
        client=("127.0.0.1", 50000),
    ):
        handler = Handler(
            method, path=path, body=body, headers=headers, client=client
        )
        handled = accounts.handle(handler, query if query is not None else {})
        return handler, handled

    def post_json(
        self, path, payload, *, query=None, headers=None, client=("127.0.0.1", 50000)
    ):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        merged = {
            "Content-Type": "application/json",
            "Content-Length": str(len(raw)),
        }
        if headers:
            merged.update(headers)
        return self.request(
            "POST", path, query=query, body=raw, headers=merged, client=client
        )

    def post_empty(self, path, *, headers=None, client=("127.0.0.1", 50000)):
        merged = {"Content-Length": "0"}
        if headers:
            merged.update(headers)
        return self.request(
            "POST", path, body=b"", headers=merged, client=client
        )

    def start_email(self, email=EMAIL, *, headers=None, client=("127.0.0.1", 50000), **extra_headers):
        merged = dict(headers or {})
        merged.update(extra_headers)
        return self.post_json(
            "/api/auth/email/start",
            {"email": email},
            headers=merged or None,
            client=client,
        )

    def verify_email(self, email=EMAIL, code="000000", *, headers=None, client=("127.0.0.1", 50000), **extra_headers):
        merged = dict(headers or {})
        merged.update(extra_headers)
        return self.post_json(
            "/api/auth/email/verify",
            {"email": email, "code": code},
            headers=merged or None,
            client=client,
        )

    def captured_code(self, index=-1):
        request = self.fake_state.email_requests[index]
        text = request["payload"].get("text", "")
        match = re.search(r"(?<!\d)(\d{6})(?!\d)", text)
        self.assertIsNotNone(match, text)
        return match.group(1)

    def login_email(self, email=EMAIL):
        handler, _ = self.start_email(email)
        self.assertEqual(handler.status, 200, handler.body_json())
        code = self.captured_code()
        handler, _ = self.verify_email(email, code)
        self.assertEqual(handler.status, 200, handler.body_json())
        token = cookie_token(handler.set_cookies)
        self.assertIsNotNone(token)
        return handler.body_json()["user"], token, code

    def get_session(self, token=None):
        headers = {}
        if token:
            headers["Cookie"] = "%s=%s" % (accounts.SESSION_COOKIE, token)
        return self.request("GET", "/api/auth/session", headers=headers or None)

    def current_user(self, token=None):
        headers = {}
        if token:
            headers["Cookie"] = "%s=%s" % (accounts.SESSION_COOKIE, token)
        return accounts.current_user(Handler("GET", headers=headers or None))

    def sqlite_rows(self, sql, params=()):
        if not self.db_file.exists():
            return []
        connection = sqlite3.connect(self.db_file)
        connection.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in connection.execute(sql, params)]
        finally:
            connection.close()

    def db_bytes(self):
        if not self.db_file.exists():
            return b""
        return self.db_file.read_bytes()

    def assert_error(self, handler, status):
        self.assertEqual(handler.status, status, handler.body_json())
        body = handler.body_json()
        self.assertEqual(set(body), {"error"})
        self.assertIsInstance(body["error"], str)
        self.assertTrue(body["error"])
        return body["error"]

    def github_start(self, return_to=None, *, headers=None):
        query = {}
        path = "/api/auth/github"
        if return_to is not None:
            query["returnTo"] = return_to
        return self.request(
            "GET", path, query=query, headers=headers
        )

    def github_callback(self, code, state, binding, *, headers=None):
        merged = {
            "Sec-Fetch-Site": "cross-site",
            "Referer": "https://github.com/",
        }
        if binding is not None:
            merged["Cookie"] = "%s=%s" % (accounts.OAUTH_COOKIE, binding)
        if headers:
            merged.update(headers)
        return self.request(
            "GET",
            accounts.GITHUB_CALLBACK_PATH,
            query={"code": code, "state": state},
            headers=merged,
        )

    def begin_github(self, return_to="/edit/"):
        handler, handled = self.github_start(return_to)
        self.assertTrue(handled)
        self.assertEqual(handler.status, 302, handler.body_json())
        location = handler.response_headers["Location"]
        parsed = urllib.parse.urlsplit(location)
        params = urllib.parse.parse_qs(parsed.query)
        state = params["state"][0]
        binding = cookie_token(handler.set_cookies, accounts.OAUTH_COOKIE)
        self.assertIsNotNone(binding)
        return handler, location, params, state, binding


class DisabledAndConfigTests(AccountsTestBase):
    def test_no_config_disables_providers_and_endpoints(self):
        handler, handled = self.request("GET", "/api/auth/session")
        self.assertTrue(handled)
        self.assertEqual(handler.status, 200)
        self.assertEqual(
            handler.body_json(),
            {"user": None, "providers": {"email": False, "github": False}},
        )

        self.assertFalse(accounts.login_required())
        handler, _ = self.start_email()
        self.assert_error(handler, 503)
        handler, _ = self.github_start("/edit/")
        self.assert_error(handler, 503)
        handler, _ = self.github_callback("code", "s" * 43, None)
        self.assert_error(handler, 503)
        self.assertEqual(self.fake_state.email_requests, [])
        self.assertEqual(self.fake_state.token_requests, [])

    def test_origin_only_debug_is_not_login_required(self):
        self.auth_cfg["AUTH_ORIGIN"] = "https://debug.example"
        self.assertFalse(accounts.login_required())
        handler, _ = self.request("GET", "/api/auth/session")
        self.assertEqual(
            handler.body_json()["providers"],
            {"email": False, "github": False},
        )

    def test_partial_or_complete_config_login_required_and_503(self):
        self.auth_cfg["RESEND_API_KEY"] = "only-key"
        self.assertTrue(accounts.login_required())
        handler, _ = self.request("GET", "/api/auth/session")
        self.assertEqual(
            handler.body_json()["providers"],
            {"email": False, "github": False},
        )
        handler, _ = self.start_email()
        self.assert_error(handler, 503)

        self.auth_cfg = {
            "RESEND_API_KEY": EMAIL_KEY,
            "AUTH_EMAIL_FROM": EMAIL_FROM,
            "GITHUB_CLIENT_ID": GITHUB_ID,
            "GITHUB_CLIENT_SECRET": "",
            "AUTH_ORIGIN": "",
        }
        self.assertTrue(accounts.login_required())
        handler, _ = self.request("GET", "/api/auth/session")
        self.assertEqual(
            handler.body_json()["providers"],
            {"email": True, "github": False},
        )

    def test_github_complete_requires_origin(self):
        self.auth_cfg.update(
            {"GITHUB_CLIENT_ID": GITHUB_ID, "GITHUB_CLIENT_SECRET": GITHUB_SECRET}
        )
        self.assertTrue(accounts.login_required())
        handler, _ = self.request("GET", "/api/auth/session")
        self.assertEqual(
            handler.body_json()["providers"],
            {"email": False, "github": False},
        )
        handler, _ = self.github_start("/edit/")
        self.assert_error(handler, 503)

        self.auth_cfg["AUTH_ORIGIN"] = GITHUB_ORIGIN
        handler, _ = self.request("GET", "/api/auth/session")
        self.assertEqual(
            handler.body_json()["providers"],
            {"email": False, "github": True},
        )

    def test_config_loader_error_fails_closed(self):
        def boom(*args, **kwargs):
            raise RuntimeError("broken config contains secret")

        if accounts._account_config_module is not None:
            context = patch.object(
                accounts._account_config_module, "auth_config", side_effect=boom
            )
        else:  # pragma: no cover
            context = patch.object(accounts, "_load_config", side_effect=boom)

        with context:
            self.assertTrue(accounts.login_required())
            handler, _ = self.request("GET", "/api/auth/session")
            self.assertEqual(handler.status, 200)
            self.assertEqual(
                handler.body_json(),
                {"user": None, "providers": {"email": False, "github": False}},
            )
            self.assertNotIn("secret", handler.body_text())
            handler, _ = self.start_email()
            error = self.assert_error(handler, 503)
            self.assertNotIn("secret", error)


class RoutingAndSessionTests(AccountsTestBase):
    def test_routing_methods_and_path_from_handler(self):
        other = Handler("GET", path="/api/features")
        self.assertFalse(accounts.handle(other, {}))
        self.assertIsNone(other.status)
        self.assertEqual(other.wfile.getvalue(), b"")

        handler = Handler("GET", path="/api/auth/session?ignored=1")
        self.assertTrue(accounts.handle(handler, {}))
        self.assertEqual(handler.status, 200)
        self.assertEqual(
            set(handler.body_json()), {"user", "providers"}
        )

        handler, _ = self.request("POST", "/api/auth/session")
        error = self.assert_error(handler, 405)
        self.assertTrue(error)
        self.assertEqual(handler.response_headers["Allow"], "GET")

        handler, _ = self.request("GET", "/api/auth/email/start")
        self.assert_error(handler, 405)
        self.assertEqual(handler.response_headers["Allow"], "POST")

        handler, _ = self.request("POST", "/api/auth/github")
        self.assert_error(handler, 405)
        self.assertEqual(handler.response_headers["Allow"], "GET")

        handler, handled = self.request(
            "GET", "/api/auth/session/"
        )
        self.assertTrue(handled)
        self.assertEqual(handler.status, 200)

    def test_session_is_200_null_for_invalid_forged_and_expired(self):
        handler, _ = self.get_session("x" * 43)
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.body_json()["user"], None)

        handler, _ = self.get_session("not-a-token")
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.body_json()["user"], None)

        handler = Handler(
            "GET",
            headers={
                "Cookie": "%s=%s; %s=%s"
                % (
                    accounts.SESSION_COOKIE,
                    "a" * 43,
                    accounts.SESSION_COOKIE,
                    "b" * 43,
                )
            },
        )
        self.assertIsNone(accounts.current_user(handler))

    def test_current_user_and_session_do_not_create_readonly_db(self):
        handler = Handler(
            "GET",
            headers={"Cookie": "%s=%s" % (accounts.SESSION_COOKIE, "a" * 43)},
        )
        self.assertIsNone(accounts.current_user(handler))
        self.assertFalse(self.db_file.exists())

        handler, _ = self.request("GET", "/api/auth/session")
        self.assertEqual(handler.status, 200)
        self.assertFalse(self.db_file.exists())


class EmailLoginTests(AccountsTestBase):
    def test_full_email_login_session_logout_and_stability(self):
        self.enable_email()
        handler, _ = self.start_email(EMAIL)
        self.assertEqual(handler.status, 200, handler.body_json())
        self.assertEqual(handler.body_json(), {"ok": True})
        self.assertNotIn(EMAIL, handler.body_text())
        self.assertEqual(len(self.fake_state.email_requests), 1)
        sent = self.fake_state.email_requests[0]
        self.assertEqual(sent["authorization"], "Bearer " + EMAIL_KEY)
        self.assertEqual(sent["payload"]["from"], EMAIL_FROM)
        self.assertEqual(sent["payload"]["to"], [EMAIL])
        code = self.captured_code()
        self.assertIsNotNone(code)
        self.assertNotIn(code, handler.body_text())

        rows = self.sqlite_rows(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
        table_names = {
            row["name"]
            for row in rows
            if not row["name"].startswith("sqlite_")
        }
        self.assertTrue(table_names)
        self.assertTrue(
            all(name.startswith("auth_") for name in table_names),
            table_names,
        )
        self.assertNotIn("proposals", table_names)

        code_rows = self.sqlite_rows("SELECT * FROM auth_email_codes")
        self.assertEqual(len(code_rows), 1)
        row = code_rows[0]
        self.assertEqual(row["email"], EMAIL)
        self.assertEqual(row["attempts"], 0)
        self.assertEqual(row["max_attempts"], accounts.CODE_MAX_ATTEMPTS)
        self.assertEqual(
            row["expires_at"] - row["created_at"], accounts.CODE_TTL
        )
        self.assertNotEqual(row["code_hash"], code)
        self.assertNotIn(code.encode("utf-8"), self.db_bytes())
        self.assertEqual(self.sqlite_rows("SELECT * FROM auth_users"), [])

        handler, _ = self.verify_email(EMAIL, "999999" if code != "999999" else "111111")
        self.assert_error(handler, 400)
        self.assertEqual(self.sqlite_rows("SELECT * FROM auth_users"), [])
        self.assertEqual(
            self.sqlite_rows("SELECT attempts FROM auth_email_codes")[0][
                "attempts"
            ],
            1,
        )

        handler, _ = self.verify_email(EMAIL, code)
        self.assertEqual(handler.status, 200, handler.body_json())
        body = handler.body_json()
        self.assertEqual(set(body), {"user"})
        user = body["user"]
        self.assertEqual(set(user), {"id", "name"})
        self.assertTrue(user["id"].startswith("u_"))
        self.assertNotIn("alice", user["id"].lower())
        self.assertNotIn("@", user["id"])
        self.assertIn("***", user["name"])
        self.assertNotEqual(user["name"], EMAIL)
        self.assertNotIn(EMAIL, user["name"])
        self.assertNotIn(EMAIL, handler.body_text())
        self.assertNotIn(code, handler.body_text())

        session_cookie = cookie_header_value(handler.set_cookies)
        self.assertIsNotNone(session_cookie)
        for attribute in ("HttpOnly", "SameSite=Lax", "Path=/", "Max-Age="):
            self.assertIn(attribute, session_cookie)
        self.assertNotIn("Secure", session_cookie)
        token = cookie_token(handler.set_cookies)
        self.assertRegex(token, r"^[A-Za-z0-9_-]{43}$")

        sessions = self.sqlite_rows("SELECT * FROM auth_sessions")
        self.assertEqual(len(sessions), 1)
        self.assertNotEqual(sessions[0]["token_hash"], token)
        self.assertNotIn(token.encode("utf-8"), self.db_bytes())
        self.assertEqual(
            sessions[0]["expires_at"] - sessions[0]["created_at"],
            accounts.SESSION_TTL,
        )

        # 验证码单次使用。
        handler, _ = self.verify_email(EMAIL, code)
        self.assert_error(handler, 400)

        self.assertEqual(self.current_user(token), user)
        handler, _ = self.get_session(token)
        self.assertEqual(handler.status, 200)
        self.assertEqual(
            handler.body_json(),
            {
                "user": user,
                "providers": {"email": True, "github": False},
            },
        )

        handler, _ = self.post_empty(
            "/api/auth/logout",
            headers={"Cookie": "%s=%s" % (accounts.SESSION_COOKIE, token)},
        )
        self.assertEqual(handler.status, 200, handler.body_json())
        self.assertEqual(handler.body_json(), {"ok": True})
        clear_cookie = cookie_header_value(handler.set_cookies)
        self.assertIn("Max-Age=0", clear_cookie)
        self.assertIn("HttpOnly", clear_cookie)
        self.assertIn("SameSite=Lax", clear_cookie)
        self.assertIn("Expires=Thu, 01 Jan 1970 00:00:00 GMT", clear_cookie)
        self.assertIsNone(self.current_user(token))
        handler, _ = self.get_session(token)
        self.assertEqual(handler.status, 200)
        self.assertIsNone(handler.body_json()["user"])
        self.assertIsNotNone(
            self.sqlite_rows("SELECT revoked_at FROM auth_sessions")[0][
                "revoked_at"
            ]
        )

        # 同一邮箱再次首次登录（已是老用户）返回稳定 ID。
        user2, token2, _ = self.login_email(EMAIL)
        self.assertEqual(user2["id"], user["id"])
        self.assertEqual(user2["name"], user["name"])
        self.assertEqual(len(self.sqlite_rows("SELECT * FROM auth_users")), 1)
        self.assertIsNotNone(self.current_user(token2))

    def test_code_expiry_attempt_limit_and_resend_invalidation(self):
        self.enable_email()
        handler, _ = self.start_email(EMAIL)
        self.assertEqual(handler.status, 200)
        code1 = self.captured_code()

        self.now += accounts.CODE_TTL + 1
        handler, _ = self.verify_email(EMAIL, code1)
        self.assert_error(handler, 400)
        self.assertEqual(self.sqlite_rows("SELECT * FROM auth_users"), [])

        # 新的验证码会作废旧验证码。
        handler, _ = self.start_email(EMAIL)
        self.assertEqual(handler.status, 200)
        code2 = self.captured_code()
        self.assertNotEqual(code2, code1)

        handler, _ = self.verify_email(EMAIL, code1)
        self.assert_error(handler, 400)
        handler, _ = self.verify_email(EMAIL, code2)
        self.assertEqual(handler.status, 200, handler.body_json())

        # 尝试次数上限：4 次 400，第 5 次 429，之后正确验证码也拒绝。
        email2 = "bob@example.com"
        handler, _ = self.start_email(email2)
        self.assertEqual(handler.status, 200)
        code3 = self.captured_code()
        wrong = "000000" if code3 != "000000" else "111111"
        for _ in range(accounts.CODE_MAX_ATTEMPTS - 1):
            handler, _ = self.verify_email(email2, wrong)
            self.assert_error(handler, 400)
        handler, _ = self.verify_email(email2, wrong)
        self.assert_error(handler, 429)
        handler, _ = self.verify_email(email2, code3)
        self.assert_error(handler, 429)
        self.assertEqual(
            len(self.sqlite_rows("SELECT * FROM auth_users")), 1
        )
        self.assertEqual(
            self.sqlite_rows(
                "SELECT * FROM auth_identities WHERE subject = ?", (email2,)
            ),
            [],
        )
        handler, _ = self.start_email(email2)
        self.assertEqual(handler.status, 200)
        code4 = self.captured_code()
        handler, _ = self.verify_email(email2, code4)
        self.assertEqual(handler.status, 200, handler.body_json())

    def test_email_code_never_appears_in_logs_or_output(self):
        """验证码仅用于发信：不得出现在 stdout/stderr、logging 或任何响应头。"""
        self.enable_email()
        stdout, stderr = io.StringIO(), io.StringIO()
        log_stream = io.StringIO()
        handler_log = logging.StreamHandler(log_stream)
        root_logger = logging.getLogger()
        root_logger.addHandler(handler_log)
        try:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                start, _ = self.start_email(EMAIL)
                self.assertEqual(start.status, 200, start.body_json())
                code = self.captured_code()
                verify, _ = self.verify_email(EMAIL, code)
                self.assertEqual(verify.status, 200, verify.body_json())
        finally:
            root_logger.removeHandler(handler_log)

        captured = (
            stdout.getvalue()
            + stderr.getvalue()
            + log_stream.getvalue()
            + start.body_text()
            + verify.body_text()
            + "".join(verify.response_headers.get(k, "")
                      for k in verify.response_headers)
        )
        self.assertNotIn(code, captured)
        self.assertNotIn(EMAIL_KEY, captured)
        self.assertNotIn(EMAIL, captured)

    def test_email_send_failure_does_not_leave_valid_code(self):
        self.enable_email()
        self.fake_state.email_fail = True
        handler, _ = self.start_email(EMAIL)
        error = self.assert_error(handler, 503)
        self.assertNotIn("@", error)
        self.assertEqual(
            self.sqlite_rows("SELECT * FROM auth_email_codes"), []
        )
        handler, _ = self.verify_email(EMAIL, "123456")
        self.assert_error(handler, 400)
        self.assertEqual(self.sqlite_rows("SELECT * FROM auth_users"), [])

    def test_rate_limit_start_and_verify(self):
        self.enable_email()
        with patch.object(accounts, "EMAIL_START_PER_EMAIL", 2):
            self.assertEqual(self.start_email("rate1@example.com")[0].status, 200)
            self.assertEqual(self.start_email("rate1@example.com")[0].status, 200)
            handler, _ = self.start_email("rate1@example.com")
            self.assert_error(handler, 429)
            self.assertIn("Retry-After", handler.response_headers)
            self.assertTrue(
                int(handler.response_headers["Retry-After"]) >= 1
            )

        with patch.object(accounts, "EMAIL_START_PER_IP", 2):
            ip_client = ("10.0.0.9", 50000)
            self.assertEqual(
                self.start_email("ip1@example.com", client=ip_client)[0].status,
                200,
            )
            self.assertEqual(
                self.start_email("ip2@example.com", client=ip_client)[0].status,
                200,
            )
            handler, _ = self.start_email("ip3@example.com", client=ip_client)
            self.assert_error(handler, 429)

        with patch.object(accounts, "EMAIL_VERIFY_PER_EMAIL", 2):
            self.assertEqual(
                self.verify_email("v1@example.com", "000000")[0].status, 400
            )
            self.assertEqual(
                self.verify_email("v1@example.com", "000000")[0].status, 400
            )
            handler, _ = self.verify_email("v1@example.com", "000000")
            self.assert_error(handler, 429)

    def test_email_verify_creates_identity_only_after_valid_code(self):
        self.enable_email()
        handler, _ = self.start_email(EMAIL)
        self.assertEqual(handler.status, 200)
        self.assertEqual(self.sqlite_rows("SELECT * FROM auth_users"), [])
        self.assertEqual(self.sqlite_rows("SELECT * FROM auth_identities"), [])
        handler, _ = self.verify_email(EMAIL, "123")
        self.assert_error(handler, 400)
        self.assertEqual(self.sqlite_rows("SELECT * FROM auth_users"), [])
        self.assertEqual(self.sqlite_rows("SELECT * FROM auth_identities"), [])


class OriginAndRequestTests(AccountsTestBase):
    def test_post_origin_checks_and_payload_validation(self):
        self.enable_email()
        handler, _ = self.start_email(headers={"Origin": "https://evil.example"})
        self.assert_error(handler, 403)
        handler, _ = self.start_email(headers={"Origin": "null"})
        self.assert_error(handler, 403)
        handler, _ = self.start_email(
            headers={"Origin": None, "Referer": None}
        )
        self.assert_error(handler, 403)
        handler, _ = self.start_email(
            headers={"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"}
        )
        self.assert_error(handler, 403)
        handler, _ = self.start_email(
            headers={"Origin": "http://127.0.0.1:9999"}
        )
        self.assert_error(handler, 403)
        self.assertEqual(self.fake_state.email_requests, [])

        # 同源 Referer（无 Origin）可接受。
        handler, _ = self.start_email(
            headers={
                "Origin": None,
                "Referer": ORIGIN + "/edit/",
                "Sec-Fetch-Site": "same-origin",
            }
        )
        self.assertEqual(handler.status, 200, handler.body_json())

        # 配置的 AUTH_ORIGIN 也允许，并触发 Secure Cookie。
        self.auth_cfg["AUTH_ORIGIN"] = "https://ctamap.example"
        secure_headers = {
            "Origin": "https://ctamap.example",
            "Sec-Fetch-Site": "same-origin",
        }
        handler, _ = self.start_email(
            "secure@example.com", headers=secure_headers
        )
        self.assertEqual(handler.status, 200, handler.body_json())
        code = self.captured_code()
        handler, _ = self.verify_email(
            "secure@example.com", code, headers=secure_headers
        )
        self.assertEqual(handler.status, 200, handler.body_json())
        cookie = cookie_header_value(handler.set_cookies)
        self.assertIn("Secure", cookie)

    def test_payload_validation_errors(self):
        self.enable_email()
        handler, _ = self.post_json("/api/auth/email/start", {"email": "bad"})
        self.assert_error(handler, 400)
        handler, _ = self.post_json(
            "/api/auth/email/start", {"email": EMAIL, "extra": "x"}
        )
        self.assert_error(handler, 400)
        handler, _ = self.post_json("/api/auth/email/start", {})
        self.assert_error(handler, 400)
        handler, _ = self.start_email("a" * 300 + "@example.com")
        self.assert_error(handler, 400)

        raw = json.dumps({"email": EMAIL}).encode("utf-8")
        handler, _ = self.request(
            "POST",
            "/api/auth/email/start",
            body=raw,
            headers={
                "Content-Type": "text/plain",
                "Content-Length": str(len(raw)),
            },
        )
        self.assert_error(handler, 415)
        handler, _ = self.request(
            "POST",
            "/api/auth/email/start",
            body=b"{",
            headers={"Content-Type": "application/json", "Content-Length": "1"},
        )
        self.assert_error(handler, 400)
        handler, _ = self.request(
            "POST",
            "/api/auth/email/start",
            body=raw,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(accounts.MAX_JSON_BODY + 1),
            },
        )
        self.assert_error(handler, 413)

    def test_logout_cross_origin_does_not_revoke_session(self):
        self.enable_email()
        _user, token, _code = self.login_email()
        handler, _ = self.post_empty(
            "/api/auth/logout",
            headers={
                "Cookie": "%s=%s" % (accounts.SESSION_COOKIE, token),
                "Origin": "https://evil.example",
            },
        )
        self.assert_error(handler, 403)
        self.assertIsNotNone(self.current_user(token))
        self.assertIsNone(
            self.sqlite_rows("SELECT revoked_at FROM auth_sessions")[0][
                "revoked_at"
            ]
        )


class SessionSecurityTests(AccountsTestBase):
    def test_session_rotation_and_expiry(self):
        self.enable_email()
        user1, token1, _ = self.login_email()
        user2, token2, _ = self.login_email(EMAIL)
        self.assertEqual(user1["id"], user2["id"])
        self.assertNotEqual(token1, token2)
        self.assertIsNone(self.current_user(token1))
        self.assertEqual(self.current_user(token2), user2)
        rows = self.sqlite_rows(
            "SELECT token_hash, revoked_at FROM auth_sessions ORDER BY created_at, token_hash"
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(1 for row in rows if row["revoked_at"]), 1)

        self.now += accounts.SESSION_TTL + 1
        self.assertIsNone(self.current_user(token2))
        handler, _ = self.get_session(token2)
        self.assertEqual(handler.status, 200)
        self.assertIsNone(handler.body_json()["user"])

    def test_rotation_revokes_old_cookie_when_presented(self):
        self.enable_email()
        user, token1, _ = self.login_email()
        handler, _ = self.start_email(EMAIL)
        code = self.captured_code()
        handler, _ = self.verify_email(
            EMAIL,
            code,
            Cookie="%s=%s" % (accounts.SESSION_COOKIE, token1),
        )
        self.assertEqual(handler.status, 200)
        token2 = cookie_token(handler.set_cookies)
        self.assertNotEqual(token1, token2)
        self.assertIsNone(self.current_user(token1))
        self.assertEqual(self.current_user(token2)["id"], user["id"])


class GitHubOAuthTests(AccountsTestBase):
    def test_state_pkce_browser_binding_and_session(self):
        self.enable_github()
        self.fake_state.user_data = {
            "id": 424242,
            "login": "octocat",
            "name": "Octo Cat",
            "email": "alice@example.com",
        }
        handler, location, params, state, binding = self.begin_github("/edit/")
        self.assertTrue(handler.response_headers["Location"].startswith(accounts.GITHUB_AUTHORIZE_URL + "?"))
        self.assertEqual(params["client_id"], [GITHUB_ID])
        self.assertEqual(
            params["redirect_uri"],
            [GITHUB_ORIGIN + accounts.GITHUB_CALLBACK_PATH],
        )
        self.assertEqual(params["scope"], [accounts.GITHUB_SCOPE])
        self.assertIn("user:email", params["scope"][0])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(len(params["code_challenge"][0]), 43)
        self.assertRegex(state, r"^[A-Za-z0-9_-]{43}$")
        self.assertRegex(binding, r"^[A-Za-z0-9_-]{43}$")
        oauth_cookie = cookie_header_value(
            handler.set_cookies, accounts.OAUTH_COOKIE
        )
        for attribute in (
            "HttpOnly",
            "SameSite=Lax",
            "Path=/api/auth;",
            "Max-Age=",
        ):
            self.assertIn(attribute, oauth_cookie)
        self.assertNotIn(GITHUB_SECRET, handler.body_text())
        self.assertNotIn(GITHUB_SECRET, oauth_cookie)

        states = self.sqlite_rows("SELECT * FROM auth_oauth_states")
        self.assertEqual(len(states), 1)
        self.assertNotEqual(states[0]["state_hash"], state)
        self.assertEqual(states[0]["state_hash"], hashlib.sha256(state.encode()).hexdigest())
        self.assertEqual(states[0]["return_to"], "/edit/")
        self.assertEqual(
            states[0]["expires_at"] - states[0]["created_at"],
            accounts.OAUTH_STATE_TTL,
        )
        self.assertNotIn(state.encode("utf-8"), self.db_bytes())
        self.assertNotIn(
            params["code_challenge"][0].encode("utf-8"), self.db_bytes()
        )

        self.fake_state.expected_challenge = params["code_challenge"][0]
        # 缺少浏览器绑定 Cookie：即使 state 正确也失败，且 state 不被消费。
        handler, _ = self.github_callback("gh-code", state, None)
        self.assert_error(handler, 400)
        self.assertEqual(len(self.sqlite_rows("SELECT * FROM auth_oauth_states")), 1)
        self.assertEqual(self.fake_state.token_requests, [])

        # 有效回调（跨站导航头）成功。
        handler, _ = self.github_callback("gh-code", state, binding)
        self.assertEqual(handler.status, 302, handler.body_json())
        self.assertEqual(handler.response_headers["Location"], "/edit/")
        self.assertNotIn("gh-code", handler.response_headers["Location"])
        self.assertNotIn(GITHUB_SECRET, handler.body_text())
        self.assertNotIn("fake-access-token", handler.body_text())
        token = cookie_token(handler.set_cookies)
        self.assertRegex(token, r"^[A-Za-z0-9_-]{43}$")
        clear_oauth = cookie_header_value(
            handler.set_cookies, accounts.OAUTH_COOKIE
        )
        self.assertIn("Max-Age=0", clear_oauth)

        self.assertEqual(len(self.fake_state.token_requests), 1)
        token_req = self.fake_state.token_requests[0]
        self.assertEqual(token_req["client_id"], GITHUB_ID)
        self.assertEqual(token_req["client_secret"], GITHUB_SECRET)
        self.assertEqual(token_req["code"], "gh-code")
        self.assertEqual(
            token_req["redirect_uri"],
            GITHUB_ORIGIN + accounts.GITHUB_CALLBACK_PATH,
        )
        verifier = token_req["code_verifier"]
        self.assertTrue(20 <= len(verifier) <= 128)
        self.assertNotEqual(verifier, params["code_challenge"][0])
        self.assertEqual(len(self.fake_state.user_requests), 1)
        self.assertEqual(
            self.fake_state.user_requests[0]["authorization"],
            "Bearer fake-access-token",
        )
        self.assertNotIn(
            "fake-access-token", json.dumps(self.sqlite_rows("SELECT * FROM auth_sessions"))
        )
        self.assertEqual(self.sqlite_rows("SELECT * FROM auth_oauth_states"), [])

        user = self.current_user(token)
        self.assertIsNotNone(user)
        self.assertEqual(set(user), {"id", "name"})
        self.assertEqual(user["name"], "Octo Cat")
        self.assertNotIn("424242", user["id"])
        self.assertNotIn("@", user["id"])
        identities = self.sqlite_rows("SELECT * FROM auth_identities")
        self.assertEqual(len(identities), 1)
        self.assertEqual(identities[0]["provider"], "github")
        self.assertEqual(identities[0]["subject"], "424242")

        # state 一次性：重放失败。
        handler, _ = self.github_callback("gh-code", state, binding)
        self.assert_error(handler, 400)
        self.assertEqual(len(self.fake_state.token_requests), 1)

        # 同一 GitHub 账号再次登录返回稳定用户 ID。
        _h, _loc, params2, state2, binding2 = self.begin_github("/")
        self.fake_state.expected_challenge = params2["code_challenge"][0]
        handler, _ = self.github_callback("gh-code-2", state2, binding2)
        self.assertEqual(handler.status, 302)
        token2 = cookie_token(handler.set_cookies)
        user2 = self.current_user(token2)
        self.assertEqual(user2["id"], user["id"])
        self.assertEqual(len(self.sqlite_rows("SELECT * FROM auth_users")), 1)

    def test_return_to_validation_and_default(self):
        self.enable_github()
        for bad in (
            "https://evil.example/x",
            "//evil.example/x",
            "/\\evil",
            "/%2f%2fevil.example",
            "/path\r\nInjected: 1",
        ):
            with self.subTest(bad=bad):
                handler, _ = self.github_start(bad)
                self.assert_error(handler, 400)
        self.assertEqual(self.sqlite_rows("SELECT * FROM auth_oauth_states"), [])

        handler, location, params, state, binding = self.begin_github(None)
        states = self.sqlite_rows("SELECT return_to FROM auth_oauth_states")
        self.assertEqual(states[0]["return_to"], "/")
        self.fake_state.expected_challenge = params["code_challenge"][0]
        handler, _ = self.github_callback("gh-code", state, binding)
        self.assertEqual(handler.status, 302)
        self.assertEqual(handler.response_headers["Location"], "/")

        _h, _loc, params, state, binding = self.begin_github("/edit/?tab=1")
        self.assertEqual(
            self.sqlite_rows("SELECT return_to FROM auth_oauth_states")[0][
                "return_to"
            ],
            "/edit/?tab=1",
        )

    def test_pkce_token_failure_and_user_failure(self):
        self.enable_github()
        _h, _loc, params, state, binding = self.begin_github("/edit/")
        # 令假授权端拒绝错误的 code_verifier 校验。
        self.fake_state.expected_challenge = "A" * 43
        handler, _ = self.github_callback("gh-code", state, binding)
        error = self.assert_error(handler, 503)
        self.assertNotIn(GITHUB_SECRET, error)
        self.assertNotIn("fake", error.lower())
        self.assertEqual(
            self.sqlite_rows("SELECT * FROM auth_users"), []
        )
        # state 已被消费，重放仍是 400。
        handler, _ = self.github_callback("gh-code", state, binding)
        self.assert_error(handler, 400)

        _h, _loc, params, state, binding = self.begin_github("/edit/")
        self.fake_state.expected_challenge = params["code_challenge"][0]
        self.fake_state.token_fail = True
        handler, _ = self.github_callback("gh-code", state, binding)
        self.assert_error(handler, 503)
        self.fake_state.token_fail = False

        _h, _loc, params, state, binding = self.begin_github("/edit/")
        self.fake_state.expected_challenge = params["code_challenge"][0]
        self.fake_state.user_fail = True
        handler, _ = self.github_callback("gh-code", state, binding)
        self.assert_error(handler, 503)
        self.fake_state.user_fail = False

        _h, _loc, params, state, binding = self.begin_github("/edit/")
        self.fake_state.expected_challenge = params["code_challenge"][0]
        self.fake_state.user_data = {"login": "no-id"}
        handler, _ = self.github_callback("gh-code", state, binding)
        self.assert_error(handler, 503)
        self.assertEqual(self.sqlite_rows("SELECT * FROM auth_users"), [])

    def test_state_expiry_and_error_parameter(self):
        self.enable_github()
        _h, _loc, params, state, binding = self.begin_github("/edit/")
        self.now += accounts.OAUTH_STATE_TTL + 1
        self.fake_state.expected_challenge = params["code_challenge"][0]
        handler, _ = self.github_callback("gh-code", state, binding)
        self.assert_error(handler, 400)
        self.assertEqual(self.sqlite_rows("SELECT * FROM auth_oauth_states"), [])

        _h, _loc, params, state, binding = self.begin_github("/edit/")
        handler, _ = self.request(
            "GET",
            accounts.GITHUB_CALLBACK_PATH,
            query={"error": "access_denied", "state": state},
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        self.assert_error(handler, 400)
        self.assertEqual(self.fake_state.token_requests, [])

    def test_github_does_not_take_over_email_account(self):
        self.enable_email()
        email_user, _token, _code = self.login_email(EMAIL)
        self.enable_github()
        self.fake_state.user_data = {
            "id": 555555,
            "login": "attacker",
            "name": "Attacker",
            "email": EMAIL,
        }
        _h, _loc, params, state, binding = self.begin_github("/edit/")
        self.fake_state.expected_challenge = params["code_challenge"][0]
        handler, _ = self.github_callback("gh-code", state, binding)
        self.assertEqual(handler.status, 302)
        token = cookie_token(handler.set_cookies)
        gh_user = self.current_user(token)
        self.assertIsNotNone(gh_user)
        self.assertNotEqual(gh_user["id"], email_user["id"])
        self.assertEqual(len(self.sqlite_rows("SELECT * FROM auth_users")), 2)
        identities = self.sqlite_rows(
            "SELECT provider, subject, user_id FROM auth_identities ORDER BY provider"
        )
        self.assertEqual(
            [(row["provider"], row["subject"]) for row in identities],
            [("email", EMAIL), ("github", "555555")],
        )
        self.assertEqual(
            [row["user_id"] for row in identities if row["provider"] == "email"],
            [email_user["id"]],
        )


class IndependentReviewerTests(AccountsTestBase):
    def connect_like_review(self):
        conn = sqlite3.connect(str(self.db_file), timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def create_email_user(self, email):
        self.enable_email()
        user, _token, _code = self.login_email(email)
        return user

    def github_login(self, emails=None, user_id=987654):
        self.enable_github()
        self.fake_state.user_data = {
            "id": user_id,
            "login": "octocat",
            "name": "Octo Cat",
            "email": "private@example.com",
        }
        if emails is not None:
            self.fake_state.emails_data = emails
        _h, _loc, params, state, binding = self.begin_github("/edit/")
        self.fake_state.expected_challenge = params["code_challenge"][0]
        handler, _ = self.github_callback("gh-code", state, binding)
        self.assertEqual(handler.status, 302, handler.body_json())
        token = cookie_token(handler.set_cookies)
        user = self.current_user(token)
        self.assertIsNotNone(user)
        return user, token, handler

    def ensure(self, conn, author_id, actor_id):
        return accounts.ensure_independent_reviewer(conn, author_id, actor_id)

    def clear_login_config(self):
        for key in (
            "RESEND_API_KEY",
            "AUTH_EMAIL_FROM",
            "GITHUB_CLIENT_ID",
            "GITHUB_CLIENT_SECRET",
            "AUTH_ORIGIN",
        ):
            self.auth_cfg[key] = ""

    def test_signature_same_id_and_local_non_account_flows(self):
        self.assertTrue(
            accounts.ensure_independent_reviewer(
                conn=None, author_id=None, actor_id=None
            )
        )
        # 无账号库/无表：本机非账号流程与旧记录保持放行
        self.assertTrue(self.ensure(None, "alice", None))
        self.assertTrue(self.ensure(None, None, "bob"))
        self.assertTrue(self.ensure(None, "alice", "bob"))
        # 同原 ID 一律禁止（含非账号旧 ID 与 int/str 归一）
        self.assertFalse(self.ensure(None, "alice", "alice"))
        self.assertFalse(self.ensure(None, 7, "7"))
        # 无效 ID 类型 fail-closed
        self.assertFalse(self.ensure(None, {"id": "a"}, "b"))
        self.assertFalse(self.ensure(None, "a", ["b"]))

    def test_email_identity_canonical_and_accounts_not_merged(self):
        alice = self.create_email_user("Alice@Example.com")
        bob = self.create_email_user("bob@example.com")
        self.assertEqual(
            self.sqlite_rows(
                "SELECT subject FROM auth_identities WHERE user_id = ?",
                (alice["id"],),
            )[0]["subject"],
            "alice@example.com",
        )
        conn = self.connect_like_review()
        try:
            self.assertTrue(self.ensure(conn, alice["id"], bob["id"]))
            self.assertFalse(self.ensure(conn, alice["id"], alice["id"]))
            db = accounts._connect()
            try:
                db.execute(
                    "INSERT INTO auth_users (id, name, created_at) VALUES (?, ?, ?)",
                    ("u_dup_email", "Dup", self.now),
                )
                db.execute(
                    "INSERT INTO auth_identities "
                    "(user_id, provider, subject, verified, created_at) "
                    "VALUES (?, 'email', ?, 1, ?)",
                    ("u_dup_email", "ALICE@example.com", self.now),
                )
            finally:
                db.close()
            # 规范邮箱等价即同人自审；账户不合并
            self.assertFalse(self.ensure(conn, alice["id"], "u_dup_email"))
            self.assertEqual(len(self.sqlite_rows("SELECT * FROM auth_users")), 3)
        finally:
            conn.close()

    def test_cross_provider_same_verified_email_denied_without_merge(self):
        alice = self.create_email_user("alice@example.com")
        gh_user, _token, _handler = self.github_login(
            [
                {"email": "ALICE@Example.com", "verified": True, "primary": True},
                {"email": "unverified@example.com", "verified": False, "primary": False},
            ]
        )
        self.assertNotEqual(alice["id"], gh_user["id"])
        self.assertEqual(len(self.sqlite_rows("SELECT * FROM auth_users")), 2)
        identities = self.sqlite_rows(
            "SELECT provider, subject FROM auth_identities ORDER BY provider"
        )
        self.assertEqual(
            [(row["provider"], row["subject"]) for row in identities],
            [("email", "alice@example.com"), ("github", "987654")],
        )
        conn = self.connect_like_review()
        try:
            self.assertFalse(self.ensure(conn, alice["id"], gh_user["id"]))
            self.assertFalse(self.ensure(conn, gh_user["id"], alice["id"]))
        finally:
            conn.close()
        rows = self.sqlite_rows("SELECT email_digest FROM auth_email_digests")
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0]["email_digest"],
            accounts._review_email_digest("alice@example.com"),
        )
        self.assertNotIn("alice@example.com", rows[0]["email_digest"])

    def test_github_different_verified_allowed_and_unverified_ignored(self):
        alice = self.create_email_user("alice@example.com")
        gh_user, _token, _handler = self.github_login(
            [
                {"email": "other@example.com", "verified": True, "primary": True},
                {"email": "alice@example.com", "verified": False, "primary": False},
            ]
        )
        rows = self.sqlite_rows("SELECT email_digest FROM auth_email_digests")
        self.assertEqual(
            [row["email_digest"] for row in rows],
            [accounts._review_email_digest("other@example.com")],
        )
        conn = self.connect_like_review()
        try:
            self.assertTrue(self.ensure(conn, alice["id"], gh_user["id"]))
        finally:
            conn.close()

    def test_unknown_github_without_verified_email_evidence_denied(self):
        alice = self.create_email_user("alice@example.com")
        gh_user, _token, _handler = self.github_login([])
        self.assertEqual(self.sqlite_rows("SELECT * FROM auth_email_digests"), [])
        conn = self.connect_like_review()
        try:
            self.assertFalse(self.ensure(conn, alice["id"], gh_user["id"]))
            # 即使作者是旧记录/非账号，未知 GitHub 也不准审核相关条目
            self.assertFalse(self.ensure(conn, None, gh_user["id"]))
            self.assertFalse(self.ensure(conn, "legacy-author", gh_user["id"]))
            # 未知证据的 GitHub 作者 + 已核实邮箱审核者同样不可信
            self.assertFalse(self.ensure(conn, gh_user["id"], alice["id"]))
        finally:
            conn.close()

    def test_github_emails_failure_still_logs_in_without_evidence(self):
        alice = self.create_email_user("alice@example.com")
        self.enable_github()
        self.fake_state.emails_fail = True
        _h, _loc, params, state, binding = self.begin_github("/")
        self.fake_state.expected_challenge = params["code_challenge"][0]
        handler, _ = self.github_callback("gh-code", state, binding)
        self.assertEqual(handler.status, 302)
        gh_user = self.current_user(cookie_token(handler.set_cookies))
        self.assertIsNotNone(gh_user)
        self.assertEqual(self.sqlite_rows("SELECT * FROM auth_email_digests"), [])
        conn = self.connect_like_review()
        try:
            self.assertFalse(self.ensure(conn, alice["id"], gh_user["id"]))
        finally:
            conn.close()

    def test_historical_conflict_survives_email_change(self):
        alice = self.create_email_user("alice@example.com")
        new_user = self.create_email_user("new@example.com")
        bob = self.create_email_user("bob@example.com")
        gh_user, _token, _handler = self.github_login(
            [{"email": "alice@example.com", "verified": True, "primary": True}]
        )
        conn = self.connect_like_review()
        try:
            self.assertFalse(self.ensure(conn, alice["id"], gh_user["id"]))
        finally:
            conn.close()
        gh_user2, _token2, _handler2 = self.github_login(
            [{"email": "new@example.com", "verified": True, "primary": True}]
        )
        self.assertEqual(gh_user2["id"], gh_user["id"])
        digests = {
            row["email_digest"]
            for row in self.sqlite_rows(
                "SELECT email_digest FROM auth_email_digests WHERE user_id = ?",
                (gh_user["id"],),
            )
        }
        self.assertEqual(
            digests,
            {
                accounts._review_email_digest("alice@example.com"),
                accounts._review_email_digest("new@example.com"),
            },
        )
        conn = self.connect_like_review()
        try:
            # 换邮箱后历史冲突关联不丢失
            self.assertFalse(self.ensure(conn, alice["id"], gh_user["id"]))
            self.assertFalse(self.ensure(conn, new_user["id"], gh_user["id"]))
            self.assertTrue(self.ensure(conn, bob["id"], gh_user["id"]))
            self.assertEqual(len(self.sqlite_rows("SELECT * FROM auth_users")), 4)
        finally:
            conn.close()

    def test_unverified_email_and_missing_identity_fail_closed(self):
        alice = self.create_email_user("alice@example.com")
        db = accounts._connect()
        try:
            db.execute(
                "INSERT INTO auth_users (id, name, created_at) VALUES (?, ?, ?)",
                ("u_unverified_email", "U", self.now),
            )
            db.execute(
                "INSERT INTO auth_identities "
                "(user_id, provider, subject, verified, created_at) "
                "VALUES (?, 'email', ?, 0, ?)",
                ("u_unverified_email", "carol@example.com", self.now),
            )
            db.execute(
                "INSERT INTO auth_users (id, name, created_at) VALUES (?, ?, ?)",
                ("u_no_identity", "N", self.now),
            )
        finally:
            db.close()
        conn = self.connect_like_review()
        try:
            self.assertFalse(self.ensure(conn, alice["id"], "u_unverified_email"))
            self.assertFalse(self.ensure(conn, "u_unverified_email", alice["id"]))
            self.assertFalse(self.ensure(conn, alice["id"], "u_no_identity"))
            self.assertFalse(self.ensure(conn, "u_no_identity", alice["id"]))
        finally:
            conn.close()

    def test_old_records_and_local_maintainer_flow_preserved(self):
        alice = self.create_email_user("alice@example.com")
        conn = self.connect_like_review()
        try:
            # 已启用登录：真实旧非账户记录/无作者记录仍兼容
            self.assertTrue(self.ensure(conn, None, alice["id"]))
            self.assertTrue(self.ensure(conn, "legacy-author", alice["id"]))
            # 已启用登录：空/本机维护者不能被当作兼容流放过
            self.assertFalse(self.ensure(conn, alice["id"], None))
            self.assertFalse(
                self.ensure(conn, alice["id"], "local-maintainer")
            )
            # 未启用登录：明确的本机维护流保留兼容
            self.clear_login_config()
            self.assertTrue(self.ensure(conn, alice["id"], None))
            self.assertTrue(
                self.ensure(conn, alice["id"], "local-maintainer")
            )
            self.assertTrue(self.ensure(conn, None, None))
        finally:
            conn.close()

    def test_conn_reuse_readonly_fallback_and_transaction(self):
        alice = self.create_email_user("alice@example.com")
        bob = self.create_email_user("bob@example.com")
        db = accounts._connect()
        try:
            db.execute(
                "INSERT INTO auth_users (id, name, created_at) VALUES (?, ?, ?)",
                ("u_dup_email", "Dup", self.now),
            )
            db.execute(
                "INSERT INTO auth_identities "
                "(user_id, provider, subject, verified, created_at) "
                "VALUES (?, 'email', ?, 1, ?)",
                ("u_dup_email", "ALICE@example.com", self.now),
            )
        finally:
            db.close()

        # review/clues 风格连接：同库、BEGIN IMMEDIATE 事务内
        same = self.connect_like_review()
        same.execute("BEGIN IMMEDIATE")
        try:
            self.assertTrue(self.ensure(same, alice["id"], bob["id"]))
            self.assertFalse(self.ensure(same, alice["id"], "u_dup_email"))
        finally:
            same.execute("ROLLBACK")
            same.close()

        # 不同库连接 / None -> 内部自行只读解析账号库
        other = sqlite3.connect(":memory:")
        try:
            self.assertFalse(self.ensure(other, alice["id"], "u_dup_email"))
            self.assertTrue(self.ensure(other, alice["id"], bob["id"]))
        finally:
            other.close()
        self.assertFalse(self.ensure(None, alice["id"], "u_dup_email"))
        self.assertTrue(self.ensure(None, alice["id"], bob["id"]))

    def test_database_errors_fail_closed(self):
        alice = self.create_email_user("alice@example.com")
        bob = self.create_email_user("bob@example.com")
        conn = self.connect_like_review()
        try:
            with patch.object(
                accounts,
                "_resolve_reviewer_evidence",
                side_effect=sqlite3.OperationalError("locked"),
            ):
                self.assertFalse(self.ensure(conn, alice["id"], bob["id"]))
        finally:
            conn.close()
        with patch.object(
            accounts,
            "_open_account_lookup_connection",
            side_effect=sqlite3.OperationalError("boom"),
        ):
            self.assertFalse(self.ensure(None, alice["id"], bob["id"]))
        alice_id, bob_id = alice["id"], bob["id"]
        self.db_file.parent.mkdir(parents=True, exist_ok=True)
        self.db_file.write_bytes(b"not a sqlite database")
        self.assertFalse(self.ensure(None, alice_id, bob_id))

    def test_github_oauth_scope_and_digest_do_not_leak(self):
        self.enable_github()
        self.fake_state.user_data = {
            "id": 777777,
            "login": "octocat",
            "name": "Octo Cat",
            "email": "private@example.com",
        }
        self.fake_state.emails_data = [
            {"email": "verified.user@example.com", "primary": True, "verified": True},
            {"email": "unverified.user@example.com", "primary": False, "verified": False},
            {"email": "not-an-email", "primary": False, "verified": True},
        ]
        _h, _loc, params, state, binding = self.begin_github("/edit/")
        self.assertIn("user:email", params["scope"][0])
        self.fake_state.expected_challenge = params["code_challenge"][0]
        handler, _ = self.github_callback("gh-code", state, binding)
        self.assertEqual(handler.status, 302)
        self.assertEqual(len(self.fake_state.emails_requests), 1)
        self.assertEqual(
            self.fake_state.emails_requests[0]["authorization"],
            "Bearer fake-access-token",
        )
        rows = self.sqlite_rows(
            "SELECT provider, subject, email_digest FROM auth_email_digests"
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["provider"], "github")
        self.assertEqual(rows[0]["subject"], "777777")
        self.assertEqual(
            rows[0]["email_digest"],
            accounts._review_email_digest("verified.user@example.com"),
        )
        raw = self.db_bytes()
        for secret in (
            b"verified.user@example.com",
            b"unverified.user@example.com",
            b"private@example.com",
        ):
            self.assertNotIn(secret, raw)
        body = handler.body_text()
        for secret in (
            "verified.user@example.com",
            rows[0]["email_digest"],
            "fake-access-token",
        ):
            self.assertNotIn(secret, body)
            self.assertNotIn(
                secret, handler.response_headers.get("Location", "")
            )
        user = self.current_user(cookie_token(handler.set_cookies))
        self.assertEqual(set(user), {"id", "name"})
        self.assertNotIn("@", user["id"])


    def test_u_account_disappeared_and_non_account_actor_denied(self):
        alice = self.create_email_user("alice@example.com")
        bob = self.create_email_user("bob@example.com")
        conn = self.connect_like_review()
        try:
            self.assertFalse(self.ensure(conn, "u_dead_author", bob["id"]))
            self.assertFalse(self.ensure(conn, alice["id"], "u_dead_actor"))
            self.assertTrue(self.ensure(conn, "legacy-author", bob["id"]))
            self.assertFalse(self.ensure(conn, None, "legacy-actor"))
        finally:
            conn.close()
        # 删除用户后身份悬挂：关联不完整必须拒绝
        db = sqlite3.connect(str(self.db_file), timeout=10)
        try:
            db.execute("DELETE FROM auth_users WHERE id = ?", (alice["id"],))
            db.commit()
        finally:
            db.close()
        conn = self.connect_like_review()
        try:
            self.assertFalse(self.ensure(conn, alice["id"], bob["id"]))
            self.assertFalse(self.ensure(conn, bob["id"], alice["id"]))
        finally:
            conn.close()

    def test_missing_account_file_or_tables_fail_closed(self):
        alice = self.create_email_user("alice@example.com")
        bob = self.create_email_user("bob@example.com")
        # 已启用登录且账号文件缺失：不得降级为旧账号/本机维护者
        self.db_file.unlink()
        self.assertFalse(self.ensure(None, alice["id"], bob["id"]))
        self.assertFalse(self.ensure(None, "legacy-a", "legacy-b"))
        # 未启用登录：u_ 账号缺文件仍拒绝；非账号本机流保留
        self.clear_login_config()
        self.assertFalse(self.ensure(None, alice["id"], bob["id"]))
        self.assertTrue(self.ensure(None, "legacy-a", "legacy-b"))

        # 缺表（文件存在但无账号表）
        db = sqlite3.connect(str(self.db_file), timeout=10)
        try:
            db.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
            db.commit()
        finally:
            db.close()
        self.enable_email()
        conn = self.connect_like_review()
        try:
            self.assertFalse(self.ensure(conn, "u_dead", "u_other"))
            self.assertFalse(self.ensure(conn, "alice", "bob"))
            self.clear_login_config()
            self.assertTrue(self.ensure(conn, "alice", "bob"))
        finally:
            conn.close()

    def test_incomplete_association_fail_closed(self):
        alice = self.create_email_user("alice@example.com")
        # 绕过外键写入悬挂身份：user 记录不存在
        db = sqlite3.connect(str(self.db_file), timeout=10)
        try:
            db.execute(
                "INSERT INTO auth_identities "
                "(user_id, provider, subject, verified, created_at) "
                "VALUES (?, 'email', ?, 1, ?)",
                ("u_ghost_user", "ghost@example.com", self.now),
            )
            db.commit()
        finally:
            db.close()
        conn = self.connect_like_review()
        try:
            self.assertFalse(self.ensure(conn, "u_ghost_user", alice["id"]))
            self.assertFalse(self.ensure(conn, alice["id"], "u_ghost_user"))
        finally:
            conn.close()

    def test_github_pagination_fetches_all_verified_emails(self):
        alice = self.create_email_user("alice@example.com")
        self.fake_state.emails_pages = [
            [{"email": "other@example.com", "verified": True, "primary": False}],
            [
                {"email": "ALICE@Example.com", "verified": True, "primary": True},
                {"email": "unverified@example.com", "verified": False, "primary": False},
            ],
        ]
        gh_user, _token, _handler = self.github_login()
        self.assertEqual(
            [req["page"] for req in self.fake_state.emails_requests], [1, 2]
        )
        self.assertEqual(
            len(self.sqlite_rows("SELECT * FROM auth_email_digests")), 2
        )
        state_rows = self.sqlite_rows(
            "SELECT complete, subject FROM auth_github_email_state"
        )
        self.assertEqual(state_rows, [{"complete": 1, "subject": "987654"}])
        conn = self.connect_like_review()
        try:
            self.assertFalse(self.ensure(conn, alice["id"], gh_user["id"]))
        finally:
            conn.close()

    def test_github_pagination_incomplete_cannot_self_review(self):
        alice = self.create_email_user("alice@example.com")
        bob = self.create_email_user("bob@example.com")
        self.fake_state.emails_pages = [
            [{"email": "alice@example.com", "verified": True}],
            [{"email": "bob@example.com", "verified": True}],
        ]
        gh_user, _token, _handler = self.github_login()
        conn = self.connect_like_review()
        try:
            self.assertFalse(self.ensure(conn, alice["id"], gh_user["id"]))
            self.assertFalse(self.ensure(conn, bob["id"], gh_user["id"]))
            self.assertTrue(self.ensure(conn, "legacy-author", gh_user["id"]))
        finally:
            conn.close()
        # 第二页失败：分页不完整，不得保留部分证据，且无法核实必须拒绝
        self.fake_state.emails_pages = [
            [{"email": "newuser@example.com", "verified": True}],
            [{"email": "alice@example.com", "verified": True}],
        ]
        self.fake_state.emails_fail_page = 2
        gh_user2, _token2, handler2 = self.github_login()
        self.assertEqual(gh_user2["id"], gh_user["id"])
        self.assertEqual(handler2.status, 302)
        self.assertEqual(
            len(self.sqlite_rows("SELECT * FROM auth_email_digests")), 2
        )
        state_rows = self.sqlite_rows(
            "SELECT complete FROM auth_github_email_state WHERE user_id = ?",
            (gh_user["id"],),
        )
        self.assertEqual([row["complete"] for row in state_rows], [0])
        conn = self.connect_like_review()
        try:
            self.assertFalse(self.ensure(conn, alice["id"], gh_user["id"]))
            self.assertFalse(self.ensure(conn, "legacy-author", gh_user["id"]))
            self.assertFalse(self.ensure(conn, None, gh_user["id"]))
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
