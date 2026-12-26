"""V4 本机路由退役与只读数据面回归（server/serve.py + 真实 Worker）。

覆盖：
1. serve.py / cloud/worker.mjs / src/App.vue 的新站路由契约一致（含 ``ai``，
   无公开 ``login``）；
2. 公开 ``/login/``、``/api/auth/*``、普通账号会话（``/api/session``）、旧
   ``/api/proposals``、``/api/reviews``、``/api/clues*``（含旧测试写入）与
   ``/api/admin*``/``/api/v1/contributions`` 在 Python 数据服务上全部返回 404，
   不回落 legacy 镜像且不写任何本地 SQLite/秘密文件；
3. 只读地图数据面（``/api/years``、``/api/files``、``/api/features``、
   ``/api/topology`` 等）继续可达；``GET /api/topology`` 免登录/免 Cookie/
   免口令，不创建秘密或会话文件；拓扑写入路由已退役；
4. 真实新版 Worker（``tools/preview-worker.mjs`` + ``cloud/worker.mjs``，
   临时端口/临时内存库）上免登录访客凭 username+email 可提交留言与编辑，
   受权审核/管理接口在无令牌时被拒，且 Python 侧提案库不被写入。
"""

from __future__ import annotations

import http.client
import io
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = ROOT / "server"
for _p in (str(SERVER_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import serve  # noqa: E402

NEW_HOME = '<!doctype html><div id="app">NEW HOME APP</div>'


class Handler:
    def __init__(self, command="GET", headers=None, client=("127.0.0.1", 51234)):
        self.command = command
        self.client_address = client
        self.headers = {"Host": "127.0.0.1:8912"}
        if headers:
            self.headers.update(headers)
        self.status = None
        self.out_headers = []
        self.wfile = _BytesIO()

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.out_headers.append((name, value))

    def end_headers(self):
        pass


class _BytesIO:
    def __init__(self):
        self._chunks = []

    def write(self, data):
        self._chunks.append(bytes(data))

    def getvalue(self):
        return b"".join(self._chunks)


class LocalServerCase(unittest.TestCase):
    """直接起真实 serve.PreviewServer（临时端口 + 临时 dist/legacy）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.dist = self.root / "dist"
        self.legacy = self.root / "legacy"
        self.proposals_db = self.root / "proposals.sqlite"
        self.secret_file = self.root / "review_secret.txt"
        self._write(self.dist / "index.html", NEW_HOME)
        self._write(self.dist / "login" / "index.html", "DIST LOGIN MUST NOT BE SERVED")
        self._write(self.legacy / "login" / "index.html", "LEGACY LOGIN MUST NOT BE SERVED")
        self._write(self.legacy / "old" / "index.html", "LEGACY OLD PAGE")
        self._env = patch.dict(
            os.environ,
            {
                "CTAMAP_PROPOSALS_DB": str(self.proposals_db),
                "CTAMAP_REVIEW_SECRET_FILE": str(self.secret_file),
            },
            clear=False,
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        log = serve.LogSink(None, quiet=True)
        modules = serve.ModuleRegistry(
            self.root / "server", log, reload_enabled=False, disabled=True
        )
        self.server = serve.PreviewServer(
            ("127.0.0.1", 0),
            site_root=self.root,
            dist_root=self.dist,
            legacy_root=self.legacy,
            modules=modules,
            log=log,
            max_body=serve.DEFAULT_MAX_BODY,
        )
        self.addCleanup(self._close)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self.thread.start()

    @staticmethod
    def _write(path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def _close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, path, method="GET", headers=None, body=None):
        headers = dict(headers or {})
        if body is not None:
            if isinstance(body, (dict, list)):
                body = json.dumps(body).encode("utf-8")
                headers.setdefault("Content-Type", "application/json")
            elif isinstance(body, str):
                body = body.encode("utf-8")
            headers.setdefault("Content-Length", str(len(body)))
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            data = response.read()
            return response.status, response.headers, data
        finally:
            connection.close()


class RouteContractTests(unittest.TestCase):
    def test_new_page_route_contract_matches_worker_and_app(self):
        worker_src = (ROOT / "cloud" / "worker.mjs").read_text(encoding="utf-8")
        new_pages = re.search(r"const NEW_PAGES = new Set\(\[([^\]]*)\]\)", worker_src)
        private_pages = re.search(
            r"const PRIVATE_NEW_PAGES = new Set\(\[([^\]]*)\]\)", worker_src
        )
        self.assertIsNotNone(new_pages)
        self.assertIsNotNone(private_pages)
        worker_public = set(re.findall(r"'([^']+)'", new_pages.group(1)))
        worker_private = set(re.findall(r"'([^']+)'", private_pages.group(1)))
        self.assertEqual(set(serve.NEW_PAGE_NAMES), worker_public)
        self.assertEqual(set(serve.PRIVATE_NEW_PAGE_NAMES), worker_private)
        self.assertIn("ai", serve.NEW_PAGE_NAMES)
        self.assertNotIn("login", serve.NEW_PAGE_NAMES)
        self.assertNotIn("login", serve.PRIVATE_NEW_PAGE_NAMES)
        app_src = (ROOT / "src" / "App.vue").read_text(encoding="utf-8")
        self.assertRegex(app_src, r"'/ai'\s*:\s*'Ai'")
        self.assertNotRegex(app_src, r"'/login'\s*:")

    def test_module_registry_is_read_only(self):
        self.assertEqual(
            set(serve.MODULE_IMPORT_ORDER),
            {"catalog", "search", "topology", "native_features"},
        )
        self.assertEqual(set(serve.MODULE_CALL_ORDER), set(serve.MODULE_IMPORT_ORDER))
        retired = {"accounts", "clues", "proposals", "review"}
        self.assertFalse(retired & set(serve.MODULE_IMPORT_ORDER))
        self.assertFalse(retired & set(serve.MODULE_CALL_ORDER))

    def test_retired_api_paths_and_public_reads(self):
        for path in (
            "/api/auth",
            "/api/auth/session",
            "/api/auth/email/start",
            "/api/session",
            "/api/proposals",
            "/api/reviews",
            "/api/clues",
            "/api/clues/public",
            "/api/topology/reviews",
            "/api/admin/messages",
            "/api/admin/contributions",
            "/api/admin/publish",
            "/api/owner-admin/session",
            "/api/v1/contributions",
            "/api/v1/contributions/q-abc",
            "/api/v1/review-queue",
            "/__ctamap/clues/public/test-write",
        ):
            with self.subTest(path=path):
                self.assertTrue(serve._is_retired_api_path(path), path)
        for path in (
            "/api/years",
            "/api/catalog",
            "/api/search",
            "/api/features",
            "/api/files",
            "/api/download",
            "/api/native-features",
            "/api/native-features-meta",
            "/api/topology",
            "/api/v1/regions",
            "/api/v1/events",
        ):
            with self.subTest(path=path):
                self.assertFalse(serve._is_retired_api_path(path), path)


class RetiredRoutesHttpTests(LocalServerCase):
    def test_login_page_is_retired_without_spa_or_legacy_fallback(self):
        for path in ("/login", "/login/", "/login/index.html", "/login/anything"):
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 404)
                self.assertEqual(headers.get("X-Robots-Tag"), "noindex, nofollow")
                self.assertNotIn(b"NEW HOME APP", body)
                self.assertNotIn(b"LOGIN MUST NOT BE SERVED", body)
                self.assertNotIn(b'id="app"', body)

    def test_ai_page_served_and_private_pages_keep_noindex_no_store(self):
        for path in ("/ai", "/ai/"):
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 200)
                self.assertEqual(headers.get("X-CTAmap-Site"), "next")
                self.assertIsNone(headers.get("X-Robots-Tag"))
                self.assertIn(b"NEW HOME APP", body)
        status, headers, _body = self.request("/ai/index.html")
        self.assertEqual(status, 308)
        self.assertEqual(headers.get("Location"), "/ai/")
        for name in ("edit", "review", "admin", "clues"):
            with self.subTest(page=name):
                status, headers, body = self.request(f"/{name}/")
                self.assertEqual(status, 200)
                self.assertEqual(headers.get("X-CTAmap-Site"), "next")
                self.assertEqual(headers.get("X-Robots-Tag"), "noindex, nofollow")
                self.assertEqual(headers.get("Cache-Control"), "no-store")
                self.assertIn(b'id="app"', body)
        status, headers, _body = self.request("/atlas/")
        self.assertEqual(status, 200)
        self.assertIsNone(headers.get("X-Robots-Tag"))

    def test_auth_session_and_legacy_write_endpoints_are_404_and_write_nothing(self):
        cases = [
            ("GET", "/api/auth/session", None),
            ("POST", "/api/auth/email/start", {"email": "a@example.com"}),
            ("POST", "/api/auth/email/verify", {"email": "a@example.com", "code": "123456"}),
            ("POST", "/api/auth/logout", {}),
            ("GET", "/api/auth/github", None),
            ("GET", "/api/session", None),
            ("GET", "/api/proposals?year=2026&featureId=x", None),
            ("POST", "/api/proposals", {"username": "甲", "email": "a@example.com"}),
            ("GET", "/api/reviews?status=accepted", None),
            ("POST", "/api/reviews", {"id": 1, "decision": "accept", "reason": "x"}),
            ("GET", "/api/clues/public", None),
            ("POST", "/api/clues/public", {"username": "甲", "email": "a@example.com", "body": "hi"}),
            ("POST", "/api/clues", {"username": "甲", "email": "a@example.com", "description": "x"}),
            ("GET", "/api/topology/reviews?status=pending", None),
            ("POST", "/api/admin/messages/private/1/reply", {"body": "x"}),
            ("POST", "/api/admin/contributions/1/decision", {"decision": "approve"}),
            ("POST", "/api/v1/contributions", {"username": "甲", "email": "a@example.com"}),
            ("GET", "/api/v1/review-queue", None),
            ("POST", "/__ctamap/clues/public/test-write", {"body": "x"}),
        ]
        for method, path, body in cases:
            with self.subTest(method=method, path=path):
                status, headers, data = self.request(path, method=method, body=body)
                self.assertEqual(status, 404)
                self.assertEqual(headers.get("Content-Type"), "application/json; charset=utf-8")
                self.assertEqual(json.loads(data)["error"], "接口不存在")
                self.assertIsNone(headers.get("Set-Cookie"))
        self.assertFalse(self.proposals_db.exists())
        self.assertFalse(self.secret_file.exists())

    def _raw_retired_post(self, path, declared_length, chunks, timeout=6.0, accept=None):
        head = (
            f"POST {path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            "Content-Type: application/json\r\n"
            + (f"Accept: {accept}\r\n" if accept else "")
            + f"Content-Length: {declared_length}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        started = time.monotonic()
        with socket.create_connection(("127.0.0.1", self.port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(head)
            for delay, chunk in chunks:
                if delay:
                    time.sleep(delay)
                if chunk:
                    sock.sendall(chunk)
            data = b""
            while True:
                part = sock.recv(4096)
                if not part:
                    break
                data += part
        return data, time.monotonic() - started

    def _assert_retired_404_response(self, data):
        head, separator, body = data.partition(b"\r\n\r\n")
        self.assertEqual(separator, b"\r\n\r\n")
        lines = head.decode("iso-8859-1").split("\r\n")
        self.assertEqual(lines[0].split(" ", 2)[:2], ["HTTP/1.1", "404"])
        headers = {}
        for line in lines[1:]:
            key, _, value = line.partition(":")
            headers[key.strip().lower()] = value.strip()
        self.assertEqual(headers.get("content-type"), "application/json; charset=utf-8")
        self.assertNotIn("set-cookie", headers)
        self.assertEqual(json.loads(body)["error"], "接口不存在")

    def test_retired_post_split_and_bounded_body_returns_404_without_reset(self):
        # 合法客户端把请求头和定长正文分开发送：不得在未消费正文时复位连接。
        split_body = b'{"body":"split-delivery"}'
        split_data, _ = self._raw_retired_post(
            "/api/clues/public",
            len(split_body),
            [(0.08, split_body[:7]), (0.08, split_body[7:])],
        )
        self._assert_retired_404_response(split_data)

        # 客户端声明正文却一直不发送：有严格超时，仍能读到 404。
        stalled_data, stalled_elapsed = self._raw_retired_post(
            "/api/auth/email/start", 64, []
        )
        self._assert_retired_404_response(stalled_data)
        self.assertLess(stalled_elapsed, 4.0)

        # 大正文不读完：只丢弃小上限后即返回，不等待剩余 1 MiB。
        large_started = time.monotonic()
        large_data, large_elapsed = self._raw_retired_post(
            "/api/v1/contributions", 1024 * 1024, [(0.0, b"x" * (64 * 1024))]
        )
        self._assert_retired_404_response(large_data)
        self.assertLess(time.monotonic() - large_started, 3.0)
        self.assertLess(large_elapsed, 3.0)
        self.assertFalse(self.proposals_db.exists())
        self.assertFalse(self.secret_file.exists())

    def test_public_read_routes_still_reach_read_modules(self):
        seen = []

        def dispatch(handler, path, query):
            seen.append((path, dict(query)))
            body = b'{"ok":true}'
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json; charset=utf-8")
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            if handler.command != "HEAD":
                handler.wfile.write(body)
            return "stub"

        read_paths = (
            "/api/years",
            "/api/catalog?year=2026",
            "/api/search?year=2026&q=test",
            "/api/features?year=2026&level=county&province=all",
            "/api/files",
            "/api/download?year=2026",
            "/api/native-features?year=2026&level=county&province=110000",
            "/api/native-features-meta?year=2026&level=county",
            "/api/topology?year=2026&level=province&province=all",
        )
        with patch.object(self.server.modules, "dispatch", side_effect=dispatch):
            for path in read_paths:
                with self.subTest(path=path):
                    status, headers, body = self.request(path)
                    self.assertEqual(status, 200)
                    self.assertEqual(json.loads(body), {"ok": True})
                    self.assertEqual(seen[-1][0], path.split("?", 1)[0])
                    self.assertIsNone(headers.get("Set-Cookie"))

    def test_post_topology_without_modules_is_rejected_and_writes_nothing(self):
        status, headers, body = self.request(
            "/api/topology",
            method="POST",
            body={"year": 2026, "level": "county", "province": "110000"},
        )
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["error"], "接口不存在")
        self.assertFalse(self.proposals_db.exists())

    def test_oversized_body_413_contract_unchanged(self):
        old_limit = self.server.max_body
        self.server.max_body = 128
        try:
            payload = b"x" * 512
            data, elapsed = self._raw_retired_post(
                "/api/auth/email/start",
                len(payload),
                [(0.05, payload)],
                accept="application/json",
            )
        finally:
            self.server.max_body = old_limit
        head, separator, body = data.partition(b"\r\n\r\n")
        self.assertEqual(separator, b"\r\n\r\n")
        self.assertEqual(
            head.decode("iso-8859-1").split("\r\n")[0].split(" ", 2)[:2],
            ["HTTP/1.1", "413"],
        )
        self.assertEqual(json.loads(body)["error"], "请求体过大")
        self.assertLess(elapsed, 4.0)


class _FakeClock:
    def __init__(self, start=100.0, step=0.5):
        self.now = start
        self.step = step

    def monotonic(self):
        return self.now


class _FakeTimeoutConnection:
    def __init__(self, clock=None):
        self.clock = clock
        self.timeout = "initial"
        self.timeouts = []

    def gettimeout(self):
        return self.timeout

    def settimeout(self, value):
        self.timeout = value
        self.timeouts.append(value)


class _SteppingReader:
    def __init__(self, clock, available=1024 * 1024):
        self.clock = clock
        self.remaining = available
        self.reads = 0

    def read1(self, size):
        self.reads += 1
        self.clock.now += self.clock.step
        take = min(size, self.remaining)
        self.remaining -= take
        return b"x" * take

    def read(self, size):
        raise AssertionError("must use a single read1 per loop")


class _CountingReader:
    def __init__(self, available):
        self.remaining = available
        self.consumed = 0

    def read1(self, size):
        take = min(size, self.remaining)
        self.remaining -= take
        self.consumed += take
        return b"x" * take


class _ForbiddenReader:
    def read1(self, size):
        raise AssertionError("unbounded read must not be attempted")

    def read(self, size):
        raise AssertionError("unbounded read must not be attempted")


class BodyDrainBudgetTests(unittest.TestCase):
    def test_fake_clock_total_deadline_with_single_read1_per_step(self):
        clock = _FakeClock(step=0.5)
        connection = _FakeTimeoutConnection(clock)
        reader = _SteppingReader(clock)
        handler = object.__new__(serve.PreviewHandler)
        handler.rfile = reader
        handler.connection = connection
        with patch.object(serve.time, "monotonic", side_effect=clock.monotonic):
            handler._discard_declared_body(1024 * 1024, 64 * 1024, 1.0)
        # 1.0 秒预算、0.5 秒/次：最多两次读取，第三次前截止。
        self.assertEqual(reader.reads, 2)
        self.assertAlmostEqual(connection.timeouts[0], 1.0, places=6)
        self.assertAlmostEqual(connection.timeouts[1], 0.5, places=6)
        self.assertEqual(connection.timeouts[-1], "initial")

    def test_bytesio_compatibility_and_no_unbounded_read_without_timeout(self):
        handler = object.__new__(serve.PreviewHandler)
        handler.connection = object()  # 无 settimeout/gettimeout
        handler.rfile = io.BytesIO(b"x" * 100)
        handler._discard_declared_body(100, 64, 1.0)
        self.assertEqual(handler.rfile.tell(), 64)

        forbidden = object.__new__(serve.PreviewHandler)
        forbidden.connection = object()
        forbidden.rfile = _ForbiddenReader()
        forbidden._discard_declared_body(64, 64, 1.0)

        failing = object.__new__(serve.PreviewHandler)

        class _RaisesOnSetTimeout:
            def gettimeout(self):
                return None

            def settimeout(self, value):
                raise OSError("timeout unsupported")

        failing.connection = _RaisesOnSetTimeout()
        failing.rfile = _ForbiddenReader()
        failing._discard_declared_body(64, 64, 1.0)

    def test_drain_body_keeps_16mib_cap_for_413_contract(self):
        reader = _CountingReader(20 * 1024 * 1024)
        handler = object.__new__(serve.PreviewHandler)
        handler.rfile = reader
        handler.connection = _FakeTimeoutConnection()
        handler._drain_body(20 * 1024 * 1024)
        self.assertEqual(reader.consumed, 16 * 1024 * 1024)
        self.assertEqual(reader.remaining, 4 * 1024 * 1024)


class TopologyReadOnlyTests(unittest.TestCase):
    """GET /api/topology 公开只读：免凭据、无 Cookie、无秘密/会话文件写入。"""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls._env = patch.dict(
            os.environ,
            {
                "CTAMAP_CATALOG": str(cls.root / "catalog.sqlite"),
                "CTAMAP_R1_GPKG_DIR": str(cls.root / "gpkg_r1"),
                "CTAMAP_R2_GPKG_DIR": str(cls.root / "gpkg_r2"),
                "CTAMAP_GRADED_DIR": str(cls.root / "graded"),
                "CTAMAP_PROPOSALS_DB": str(cls.root / "proposals.sqlite"),
                "CTAMAP_REVIEW_SECRET_FILE": str(cls.root / "review_secret.txt"),
            },
            clear=False,
        )
        cls._env.start()

    @classmethod
    def tearDownClass(cls):
        cls._env.stop()
        cls._tmp.cleanup()

    def _feature(self):
        return {
            "type": "Feature",
            "properties": {
                "featureId": "f0",
                "code": "110101",
                "name": "测试区",
                "level": "county",
                "provinceCode": "110000",
                "provinceName": "北京市",
                "year": 2026,
                "kind": "市辖区",
            },
            "geometry": {
                "type": "Polygon",
                "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
            },
        }

    def test_get_topology_is_credential_free_and_side_effect_free(self):
        import catalog
        import topology

        db_file = self.root / "proposals.sqlite"
        secret = self.root / "review_secret.txt"
        for path in (db_file, secret):
            if path.exists():
                path.unlink()
        handler = Handler("GET")
        with patch.object(catalog, "load_features", return_value=[self._feature()]):
            handled = topology.handle(
                handler,
                "/api/topology",
                {"year": "2026", "level": "county", "province": "110000"},
            )
        self.assertTrue(handled)
        self.assertEqual(handler.status, 200)
        payload = json.loads(handler.wfile.getvalue())
        self.assertEqual(payload["type"], "FeatureCollection")
        self.assertEqual(payload["features"][0]["properties"]["featureId"], "f0")
        self.assertEqual(payload["features"][0]["properties"]["version"], 0)
        names = [name.lower() for name, _ in handler.out_headers]
        self.assertNotIn("set-cookie", names)
        self.assertFalse(db_file.exists())
        self.assertFalse(secret.exists())

    def test_topology_write_routes_are_retired(self):
        import topology

        post = Handler("POST")
        self.assertTrue(topology.handle(post, "/api/topology", {}))
        self.assertEqual(post.status, 405)
        self.assertIn(("Allow", "GET, HEAD"), post.out_headers)
        self.assertFalse(hasattr(topology, "_submit"))
        self.assertFalse(hasattr(topology, "_review"))
        self.assertFalse(hasattr(topology, "_session"))
        self.assertFalse(topology.handle(Handler("GET"), "/api/topology/reviews", {}))

    def test_topology_validation_and_head(self):
        import catalog
        import topology

        with patch.object(catalog, "load_features", return_value=[self._feature()]):
            bad = Handler("GET")
            self.assertTrue(
                topology.handle(bad, "/api/topology", {"year": "2027", "level": "county", "province": "110000"})
            )
            self.assertEqual(bad.status, 400)
            head = Handler("HEAD")
            self.assertTrue(
                topology.handle(head, "/api/topology", {"year": "2026", "level": "county", "province": "110000"})
            )
            self.assertEqual(head.status, 200)
            self.assertEqual(head.wfile.getvalue(), b"")


class WorkerGuestSubmissionTests(unittest.TestCase):
    """真实新版 Worker（preview-worker + cloud/worker.mjs）免登录提交冒烟。"""

    @classmethod
    def setUpClass(cls):
        cls.node = shutil.which("node")
        if not cls.node:
            raise unittest.SkipTest("node 不可用")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.dist = cls.root / "dist"
        cls.dist.mkdir()
        (cls.dist / "index.html").write_text(NEW_HOME, encoding="utf-8")
        cls.db = cls.root / "worker.sqlite"
        cls.python_db = cls.root / "python-proposals.sqlite"
        # 本机只读数据服务（Python serve.py，禁用模块时读路由返回 404，
        # 用于证明 Node 预览代理只把白名单 GET/HEAD 转发到它）。
        py_log = serve.LogSink(None, quiet=True)
        cls.py_modules = serve.ModuleRegistry(
            cls.root / "server", py_log, reload_enabled=False, disabled=True
        )
        cls.py_server = serve.PreviewServer(
            ("127.0.0.1", 0),
            site_root=cls.root,
            dist_root=cls.dist,
            legacy_root=cls.root / "legacy",
            modules=cls.py_modules,
            log=py_log,
            max_body=serve.DEFAULT_MAX_BODY,
        )
        cls.py_port = cls.py_server.server_address[1]
        cls.py_thread = threading.Thread(
            target=cls.py_server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        cls.py_thread.start()
        cls.proc = subprocess.Popen(
            [
                cls.node,
                str(ROOT / "tools" / "preview-worker.mjs"),
                "--dist", str(cls.dist),
                "--db", str(cls.db),
                "--port", "0",
                "--proxy-origin", f"http://127.0.0.1:{cls.py_port}",
            ],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        cls._lines = queue.Queue()
        cls._stderr_lines = []

        def read_stdout():
            for line in cls.proc.stdout:
                cls._lines.put(line)

        def read_stderr():
            for line in cls.proc.stderr:
                cls._stderr_lines.append(line)

        threading.Thread(target=read_stdout, daemon=True).start()
        threading.Thread(target=read_stderr, daemon=True).start()
        cls.port = None
        deadline = time.time() + 30
        buffered = []
        while time.time() < deadline:
            try:
                line = cls._lines.get(timeout=0.5)
            except queue.Empty:
                if cls.proc.poll() is not None:
                    break
                continue
            buffered.append(line)
            match = re.search(r"http://127\.0\.0\.1:(\d+)/", line)
            if match:
                cls.port = int(match.group(1))
                break
        if cls.port is None:
            cls._stop()
            raise AssertionError(
                "preview-worker 未就绪: " + "".join(buffered) + "".join(cls._stderr_lines[-10:])
            )

    @classmethod
    def _stop(cls):
        proc = getattr(cls, "proc", None)
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        finally:
            for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                try:
                    if stream is not None:
                        stream.close()
                except OSError:
                    pass
            cls.proc = None

    @classmethod
    def tearDownClass(cls):
        cls._stop()
        py_server = getattr(cls, "py_server", None)
        if py_server is not None:
            py_server.shutdown()
            py_server.server_close()
            cls.py_server = None
        cls._tmp.cleanup()

    def request(self, path, method="GET", body=None, headers=None):
        headers = dict(headers or {})
        if body is not None:
            body = json.dumps(body).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
            headers.setdefault("Content-Length", str(len(body)))
            headers.setdefault("Origin", f"http://127.0.0.1:{self.port}")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            data = response.read()
            return response.status, response.headers, data
        finally:
            connection.close()

    def test_worker_retires_login_and_serves_read_only_public_views(self):
        for path in ("/login/", "/api/auth/session", "/api/auth/email/start"):
            with self.subTest(path=path):
                status, headers, _body = self.request(path)
                self.assertEqual(status, 404)
                self.assertIsNone(headers.get("Set-Cookie"))
        status, headers, body = self.request("/api/clues/public")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertIn("items", payload)
        self.assertIn("nextOffset", payload)

    def test_preview_proxy_forwards_only_whitelisted_reads_to_python_service(self):
        # GET /api/years 命中只读白名单 → 转发到本机 Python 数据服务。
        status, headers, _body = self.request("/api/years")
        self.assertEqual(headers.get("X-CTAmap-Preview-Proxy"), "read-whitelist")
        self.assertEqual(status, 404)
        # 登录/认证与写入路径绝不转发给 Python。
        status, headers, _body = self.request("/api/auth/session")
        self.assertEqual(status, 404)
        self.assertIsNone(headers.get("X-CTAmap-Preview-Proxy"))
        status, headers, _body = self.request(
            "/api/clues/public",
            method="POST",
            body={"username": "代理检查", "email": "proxy@example.com", "body": "仅Worker"},
        )
        self.assertEqual(status, 201)
        self.assertIsNone(headers.get("X-CTAmap-Preview-Proxy"))

    def test_worker_accepts_guest_public_message_with_username_email(self):
        payload = {
            "username": "访客测试",
            "email": "guest@example.com",
            "body": "本机免登录留言",
        }
        status, _headers, body = self.request("/api/clues/public", method="POST", body=payload)
        self.assertEqual(status, 201, body)
        source_key = json.loads(body)["sourceKey"]
        self.assertTrue(source_key.startswith("message:"))
        status, _headers, body = self.request("/api/clues/public?limit=10")
        self.assertEqual(status, 200)
        items = json.loads(body)["items"]
        item = next(row for row in items if row["sourceKey"] == source_key)
        self.assertEqual(item["author"], "访客测试")
        self.assertEqual(item["body"], "本机免登录留言")
        self.assertIsNone(item["sourceUrl"])
        self.assertNotIn("guest@example.com", json.dumps(items, ensure_ascii=False))

    def test_worker_accepts_guest_contribution_pending_only(self):
        payload = {
            "schema": "ctamap.contribution.v1",
            "username": "地理爱好者",
            "email": "reader@example.com",
            "target": {"year": 2024, "level": "county", "province": "110000", "featureId": "EX_ID"},
            "field": "name",
            "newValue": "新名称",
            "reason": "依据 2024 年民政部公告（正文第 3 条）。",
            "evidence": [{"title": "民政部公告", "url": "https://www.mca.gov.cn/", "locator": "正文"}],
        }
        status, _headers, body = self.request(
            "/api/v1/contributions", method="POST", body=payload,
            headers={"Idempotency-Key": "qa-local-guest-1"},
        )
        self.assertEqual(status, 201, body)
        receipt = json.loads(body)
        self.assertEqual(receipt["status"], "pending")
        self.assertNotIn("email", receipt)
        self.assertEqual(receipt["field"], "name")
        status, _headers, body = self.request(f"/api/v1/contributions/{receipt['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "pending")

    def test_worker_review_and_admin_routes_require_authorization(self):
        for method, path, body in (
            ("GET", "/api/v1/review-queue", None),
            ("GET", "/api/admin/contributions", None),
            ("GET", "/api/admin/messages", None),
            ("POST", "/api/admin/contributions/1/decision", {"decision": "approve"}),
        ):
            with self.subTest(method=method, path=path):
                status, headers, _body = self.request(path, method=method, body=body)
                self.assertIn(status, (401, 403, 503))
                self.assertIsNone(headers.get("Set-Cookie"))
        self.assertFalse(self.python_db.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
