"""proposals.py 的标准库 unittest 测试。

运行：在 server 目录执行 ``python test_proposals.py``，或在项目根目录执行
``python -m unittest discover -s server -p "test_proposals.py"``。
测试全部使用隔离临时数据库，不触碰默认 runtime/proposals.sqlite 与原始数据。
"""

import copy
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import proposals  # noqa: E402


def make_feature(feature_id, name, code, note="", year=2026):
    return {
        "type": "Feature",
        "properties": {
            "featureId": feature_id,
            "code": code,
            "name": name,
            "level": "county",
            "provinceCode": "110000",
            "provinceName": "北京市",
            "year": year,
            "kind": "市辖区",
            "note": note,
        },
        "geometry": {
            "type": "Polygon",
            "coordinates": [
                [
                    [116.0, 39.9],
                    [116.2, 39.9],
                    [116.2, 40.1],
                    [116.0, 39.9],
                ]
            ],
        },
    }


class Handler:
    """模拟 BaseHTTPRequestHandler 的最小接口。"""

    def __init__(self, command="GET", body=b"", headers=None,
                 client=("127.0.0.1", 50123)):
        self.command = command
        self.wfile = io.BytesIO()
        self.status = None
        self.response_headers = {}
        self.rfile = io.BytesIO(body)
        self.client_address = client
        self.headers = Message()
        for key, value in (headers or {}).items():
            self.headers[key] = value

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.response_headers[name] = value

    def end_headers(self):
        pass

    def body(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))


class ProposalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_file = Path(self.temp.name) / "runtime" / "proposals.sqlite"
        self.env_patch = patch.dict(
            os.environ, {proposals.DB_ENV_VAR: str(self.db_file)}
        )
        self.env_patch.start()

        self.lookup_calls = []
        self.lookup_error = None
        self.features = {
            (2026, "county", "110000", "110108"): make_feature(
                "110108", "海淀区", "110108", "原始备注", 2026
            ),
            (2026, "county", "110000", "110109"): make_feature(
                "110109", "朝阳区", "110109", "", 2026
            ),
            (2025, "county", "110000", "110108"): make_feature(
                "110108", "海淀区", "110108", "2025 备注", 2025
            ),
        }
        self.lookup_patch = patch.object(
            proposals, "_load_lookup", return_value=self.lookup
        )
        self.lookup_patch.start()

    def tearDown(self):
        self.lookup_patch.stop()
        self.env_patch.stop()
        self.temp.cleanup()

    # -- helpers ---------------------------------------------------------

    def lookup(self, year, level, province, feature_id):
        self.lookup_calls.append((year, level, province, feature_id))
        if self.lookup_error is not None:
            raise self.lookup_error
        return self.features.get((year, level, province, feature_id))

    def payload(self, **overrides):
        data = {
            "year": 2026,
            "level": "county",
            "province": "110000",
            "featureId": "110108",
            "field": "name",
            "newValue": "海淀新区",
            "reason": "依据 2026 年年鉴校订",
            "source": "CTAmap 2026 年鉴",
        }
        data.update(overrides)
        return data

    def submit(self, data=None, *, raw=None, headers=None,
               client=("127.0.0.1", 50123), content_type="application/json",
               include_length=True):
        if raw is None:
            raw = json.dumps(
                self.payload() if data is None else data,
                ensure_ascii=False,
            )
        body = raw if isinstance(raw, bytes) else raw.encode("utf-8")
        hdrs = {}
        if content_type is not None:
            hdrs["Content-Type"] = content_type
        if include_length:
            hdrs["Content-Length"] = str(len(body))
        if headers:
            hdrs.update(headers)
        handler = Handler("POST", body=body, headers=hdrs, client=client)
        handled = proposals.handle(handler, "/api/proposals", {})
        self.assertTrue(handled)
        return handler

    def get(self, query=None, *, headers=None, client=("127.0.0.1", 50123),
            path="/api/proposals"):
        handler = Handler("GET", headers=headers, client=client)
        handled = proposals.handle(handler, path, query or {})
        self.assertTrue(handled)
        return handler

    def rows(self):
        if not self.db_file.exists():
            return []
        connection = sqlite3.connect(self.db_file)
        connection.row_factory = sqlite3.Row
        try:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM proposals ORDER BY id"
                )
            ]
        finally:
            connection.close()

    def set_status(self, proposal_id, status):
        connection = sqlite3.connect(self.db_file)
        try:
            connection.execute(
                "UPDATE proposals SET status = ? WHERE id = ?",
                (status, proposal_id),
            )
            connection.commit()
        finally:
            connection.close()

    def assert_error(self, handler, status):
        body = handler.body()
        self.assertEqual(handler.status, status, body)
        self.assertEqual(set(body), {"error"})
        self.assertIsInstance(body["error"], str)
        self.assertTrue(body["error"])
        self.assertTrue(
            any("\u4e00" <= ch <= "\u9fff" for ch in body["error"]),
            body["error"],
        )
        return body["error"]

    # -- GET / routing ---------------------------------------------------

    def test_get_empty_shape_headers_and_routing(self):
        handler = self.get()
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.body(), {"proposals": []})
        self.assertEqual(
            handler.response_headers["Content-Type"],
            "application/json; charset=utf-8",
        )
        self.assertEqual(handler.response_headers["Cache-Control"], "no-store")
        self.assertEqual(
            handler.response_headers["X-Content-Type-Options"], "nosniff"
        )
        self.assertEqual(
            handler.response_headers["Content-Length"],
            str(len(handler.wfile.getvalue())),
        )

        other = Handler("GET")
        self.assertFalse(proposals.handle(other, "/api/features", {}))
        self.assertIsNone(other.status)
        self.assertEqual(other.wfile.getvalue(), b"")

        other = Handler("POST", body=b"{}")
        self.assertFalse(proposals.handle(other, "/api/proposals/extra", {}))
        self.assertIsNone(other.status)

        trailing = Handler("GET")
        self.assertTrue(proposals.handle(trailing, "/api/proposals/", {}))
        self.assertEqual(trailing.status, 200)

        embedded = Handler("GET")
        self.assertTrue(
            proposals.handle(embedded, "/api/proposals?year=2026", {})
        )
        self.assertEqual(embedded.status, 200)

    # -- POST 创建与持久化 -----------------------------------------------

    def test_post_creates_pending_proposal_and_persists(self):
        handler = self.submit()
        self.assertEqual(handler.status, 201)
        body = handler.body()
        self.assertEqual(set(body), {"proposal"})
        proposal = body["proposal"]
        self.assertEqual(
            set(proposal),
            {
                "id", "year", "level", "province", "featureId", "name",
                "field", "oldValue", "newValue", "reason", "source",
                "status", "createdAt",
            },
        )
        self.assertIsInstance(proposal["id"], int)
        self.assertEqual(proposal["year"], 2026)
        self.assertEqual(proposal["level"], "county")
        self.assertEqual(proposal["province"], "110000")
        self.assertEqual(proposal["featureId"], "110108")
        self.assertEqual(proposal["name"], "海淀区")
        self.assertEqual(proposal["field"], "name")
        self.assertEqual(proposal["oldValue"], "海淀区")
        self.assertEqual(proposal["newValue"], "海淀新区")
        self.assertEqual(proposal["reason"], "依据 2026 年年鉴校订")
        self.assertEqual(proposal["source"], "CTAmap 2026 年鉴")
        self.assertEqual(proposal["status"], "pending")
        self.assertTrue(proposal["createdAt"].endswith("Z"))
        self.assertEqual(
            self.lookup_calls, [(2026, "county", "110000", "110108")]
        )
        self.assertTrue(self.db_file.is_file())

        # 新请求新连接读取，验证已持久化
        listed = self.get({"year": "2026", "featureId": "110108"})
        self.assertEqual(listed.status, 200)
        self.assertEqual(listed.body(), {"proposals": [proposal]})

        stored = self.rows()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["status"], "pending")
        self.assertEqual(stored[0]["new_value"], "海淀新区")
        self.assertEqual(stored[0]["old_value"], "海淀区")

        self.assertEqual(
            self.get({"year": "2025"}).body(), {"proposals": []}
        )
        self.assertEqual(
            self.get({"featureId": "110109"}).body(), {"proposals": []}
        )

    def test_default_db_path_is_absolute_project_runtime(self):
        expected = (
            Path(proposals.__file__).resolve().parent.parent
            / "runtime"
            / "proposals.sqlite"
        )
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(proposals.DB_ENV_VAR, None)
            resolved = proposals.db_path()
        self.assertTrue(resolved.is_absolute())
        self.assertEqual(resolved, expected)

    def test_year_accepts_int_or_four_digit_string(self):
        handler = self.submit(self.payload(year="2026", newValue="海淀一"))
        self.assertEqual(handler.status, 201)
        self.assertEqual(handler.body()["proposal"]["year"], 2026)

    def test_old_values_by_field(self):
        polygon = json.dumps(
            {
                "type": "Polygon",
                "coordinates": [
                    [
                        [116.0, 39.9],
                        [116.2, 39.9],
                        [116.2, 40.1],
                        [116.0, 39.9],
                    ]
                ],
            },
            ensure_ascii=False,
        )
        cases = [
            ("name", "海淀新区", "海淀区"),
            ("code", "110109", "110108"),
            ("note", "新备注", "原始备注"),
            ("geometry", polygon, None),
        ]
        for field, new_value, expected_old in cases:
            with self.subTest(field=field):
                handler = self.submit(
                    self.payload(field=field, newValue=new_value)
                )
                self.assertEqual(handler.status, 201, handler.body())
                proposal = handler.body()["proposal"]
                self.assertEqual(proposal["oldValue"], expected_old)
                self.assertEqual(proposal["field"], field)
                self.assertEqual(proposal["name"], "海淀区")

    def test_geometry_valid_multi_polygon_canonicalized(self):
        geometry = {
            "type": "MultiPolygon",
            "coordinates": [
                [[[116.0, 39.9], [116.2, 39.9], [116.2, 40.1], [116.0, 39.9]]],
                [
                    [
                        [116.3, 39.9, 10.0],
                        [116.4, 39.9, 10.0],
                        [116.4, 40.0, 10.0],
                        [116.3, 39.9, 10.0],
                    ]
                ],
            ],
        }
        raw = json.dumps(geometry, indent=2)
        handler = self.submit(
            self.payload(field="geometry", newValue=raw)
        )
        self.assertEqual(handler.status, 201, handler.body())
        proposal = handler.body()["proposal"]
        self.assertEqual(
            proposal["newValue"],
            json.dumps(geometry, ensure_ascii=False, separators=(",", ":")),
        )
        self.assertIsNone(proposal["oldValue"])

        # 几何不是 Feature 包装，不带 properties，也不改变源要素
        source = self.features[(2026, "county", "110000", "110108")]
        self.assertEqual(source["geometry"]["type"], "Polygon")

    def test_geometry_invalid_cases(self):
        cases = {
            "not-json": "not json",
            "array": "[]",
            "feature-type": json.dumps(
                {"type": "Feature", "coordinates": []}
            ),
            "point": json.dumps(
                {"type": "Point", "coordinates": [116.0, 39.9]}
            ),
            "empty-polygon": json.dumps(
                {"type": "Polygon", "coordinates": []}
            ),
            "empty-ring": json.dumps(
                {"type": "Polygon", "coordinates": [[]]}
            ),
            "short-ring": json.dumps(
                {
                    "type": "Polygon",
                    "coordinates": [
                        [[116.0, 39.9], [116.2, 39.9], [116.0, 39.9]]
                    ],
                }
            ),
            "open-ring": json.dumps(
                {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [116.0, 39.9],
                            [116.2, 39.9],
                            [116.2, 40.1],
                            [116.1, 40.0],
                        ]
                    ],
                }
            ),
            "lon-out-of-range": json.dumps(
                {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [181.0, 39.9],
                            [116.2, 39.9],
                            [116.2, 40.1],
                            [181.0, 39.9],
                        ]
                    ],
                }
            ),
            "lat-out-of-range": json.dumps(
                {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [116.0, -91.0],
                            [116.2, 39.9],
                            [116.2, 40.1],
                            [116.0, -91.0],
                        ]
                    ],
                }
            ),
            "string-coordinate": json.dumps(
                {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            ["116.0", 39.9],
                            [116.2, 39.9],
                            [116.2, 40.1],
                            ["116.0", 39.9],
                        ]
                    ],
                }
            ),
            "bool-coordinate": json.dumps(
                {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [True, 39.9],
                            [116.2, 39.9],
                            [116.2, 40.1],
                            [True, 39.9],
                        ]
                    ],
                }
            ),
            "nan-coordinate": '{"type":"Polygon","coordinates":[[[NaN,0],[1,0],[1,1],[NaN,0]]]}',
            "empty-multipolygon": json.dumps(
                {"type": "MultiPolygon", "coordinates": []}
            ),
            "too-large": " " * (proposals.MAX_GEOMETRY_BYTES + 1),
        }
        for name, value in cases.items():
            with self.subTest(case=name):
                handler = self.submit(
                    self.payload(field="geometry", newValue=value)
                )
                error = self.assert_error(handler, 400)
                if name == "too-large":
                    self.assertIn("过大", error)
        # 非字符串 newValue
        handler = self.submit(
            self.payload(field="geometry", newValue={"type": "Polygon"})
        )
        self.assert_error(handler, 400)
        self.assertEqual(self.rows(), [])

    # -- 输入校验 --------------------------------------------------------

    def test_invalid_field_values(self):
        cases = [
            {"year": 1948},
            {"year": 2027},
            {"year": "2026年"},
            {"year": "26"},
            {"year": 2026.0},
            {"year": True},
            {"year": None},
            {"level": "city"},
            {"level": "PROVINCE"},
            {"level": ""},
            {"level": None},
            {"province": "北京市"},
            {"province": "11000"},
            {"province": "1100000"},
            {"province": "11000a"},
            {"province": ""},
            {"province": None},
            {"province": 110000},
            {"featureId": ""},
            {"featureId": "a b"},
            {"featureId": "a\nb"},
            {"featureId": "x" * 65},
            {"featureId": 1.5},
            {"featureId": True},
            {"featureId": None},
            {"featureId": "海淀"},
            {"field": "population"},
            {"field": "NAME"},
            {"field": ""},
            {"field": None},
            {"newValue": 123},
            {"newValue": None},
            {"newValue": ["x"]},
            {"field": "name", "newValue": " "},
            {"field": "name", "newValue": ""},
            {"field": "name", "newValue": "x" * 121},
            {"field": "name", "newValue": "海\n淀"},
            {"field": "code", "newValue": ""},
            {"field": "code", "newValue": "12 34"},
            {"field": "code", "newValue": "12/34"},
            {"field": "code", "newValue": "x" * 65},
            {"field": "code", "newValue": "代码"},
            {"field": "note", "newValue": ""},
            {"field": "note", "newValue": " "},
            {"field": "note", "newValue": "x" * 2001},
            {"reason": ""},
            {"reason": " "},
            {"reason": "x" * 1001},
            {"reason": 123},
            {"source": ""},
            {"source": " "},
            {"source": "x" * 201},
            {"source": 123},
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                handler = self.submit(self.payload(**overrides))
                self.assert_error(handler, 400)
        self.assertEqual(self.rows(), [])

    def test_unknown_and_missing_fields(self):
        handler = self.submit(
            self.payload(password="secret", token="abc")
        )
        error = self.assert_error(handler, 400)
        self.assertIn("password", error)
        self.assertNotIn("secret", error)
        self.assertNotIn("abc", error)

        for key in proposals.REQUIRED_KEYS:
            with self.subTest(missing=key):
                data = self.payload()
                del data[key]
                self.assert_error(self.submit(data), 400)
        self.assertEqual(self.rows(), [])

    def test_bad_request_framing(self):
        self.assert_error(self.submit(raw="{bad"), 400)
        self.assert_error(self.submit(raw="[]"), 400)
        self.assert_error(self.submit(raw='"text"'), 400)
        self.assert_error(self.submit(raw=b"\xff\xfe"), 400)
        self.assert_error(self.submit(content_type="text/plain"), 415)
        self.assert_error(self.submit(content_type=None), 415)
        self.assert_error(self.submit(include_length=False), 411)
        self.assert_error(
            self.submit(headers={"Content-Length": "abc"}), 400
        )
        self.assert_error(
            self.submit(headers={"Content-Length": "-1"}), 400
        )
        self.assert_error(
            self.submit(headers={"Content-Length": "0"}), 400
        )
        self.assert_error(
            self.submit(
                headers={
                    "Content-Length": str(proposals.MAX_BODY_BYTES + 1)
                }
            ),
            413,
        )
        body = json.dumps(self.payload(), ensure_ascii=False).encode("utf-8")
        self.assert_error(
            self.submit(
                raw=body,
                headers={"Content-Length": str(len(body) + 5)},
            ),
            400,
        )
        self.assertEqual(self.rows(), [])

        # 带 charset 参数仍被接受
        handler = self.submit(
            content_type="application/json; charset=UTF-8",
            data=self.payload(newValue="带字符集"),
        )
        self.assertEqual(handler.status, 201)

    # -- 重复与幂等 ------------------------------------------------------

    def test_duplicate_pending_rejected(self):
        first = self.submit()
        self.assertEqual(first.status, 201)
        proposal_id = first.body()["proposal"]["id"]

        duplicate = self.submit()
        error = self.assert_error(duplicate, 409)
        self.assertIn("重复", error)
        self.assertEqual(len(self.rows()), 1)

        # 理由/来源不同但目标、字段、新值相同，仍视为重复
        self.assert_error(
            self.submit(
                self.payload(reason="另一个理由", source="另一个来源")
            ),
            409,
        )
        self.assertEqual(len(self.rows()), 1)

        # 不同字段或不同新值不算重复
        self.assertEqual(
            self.submit(
                self.payload(field="code", newValue="110109")
            ).status,
            201,
        )
        self.assertEqual(
            self.submit(self.payload(newValue="海淀二区")).status, 201
        )
        self.assertEqual(len(self.rows()), 3)

        # 非 pending 状态不占用唯一索引，可重新提交
        self.set_status(proposal_id, "rejected")
        again = self.submit()
        self.assertEqual(again.status, 201)
        self.assertNotEqual(again.body()["proposal"]["id"], proposal_id)
        self.assertEqual(len(self.rows()), 4)
        self.assertEqual(
            [row["status"] for row in self.rows()].count("pending"), 3
        )
        # 复核侧主动更新 proposals.status 后，GET 直接反映最新状态
        self.set_status(proposal_id, "accepted")
        items = {
            item["id"]: item
            for item in self.get({"featureId": "110108"}).body()["proposals"]
        }
        self.assertEqual(items[proposal_id]["status"], "accepted")

    def test_geometry_duplicate_ignores_whitespace(self):
        geometry = {
            "type": "Polygon",
            "coordinates": [
                [[116.0, 39.9], [116.2, 39.9], [116.2, 40.1], [116.0, 39.9]]
            ],
        }
        first = self.submit(
            self.payload(
                field="geometry",
                newValue=json.dumps(geometry, indent=4),
            )
        )
        self.assertEqual(first.status, 201)
        second = self.submit(
            self.payload(
                field="geometry",
                newValue=json.dumps(geometry, separators=(",", ":")),
            )
        )
        self.assert_error(second, 409)
        self.assertEqual(len(self.rows()), 1)

    # -- 目标核验异常 ----------------------------------------------------

    def test_target_missing_and_catalog_failures(self):
        self.assert_error(
            self.submit(self.payload(featureId="999999")), 404
        )
        self.assert_error(
            self.submit(self.payload(year=2024)), 404
        )
        self.assert_error(
            self.submit(self.payload(level="province")), 404
        )
        self.assertEqual(self.rows(), [])

        self.lookup_error = RuntimeError("boom")
        error = self.assert_error(self.submit(), 503)
        self.assertNotIn("boom", error)
        self.lookup_error = None

        with patch.object(
            proposals,
            "_load_lookup",
            side_effect=ImportError("No module named 'catalog'"),
        ):
            self.assert_error(self.submit(), 503)

        with patch.object(
            proposals, "_load_lookup", return_value=lambda *a: "oops"
        ):
            self.assert_error(self.submit(), 502)

        self.assertEqual(self.rows(), [])

    # -- 安全：本机与跨站 -------------------------------------------------

    def test_non_local_and_cross_site_writes_rejected(self):
        denied = [
            {"headers": {"Origin": "http://evil.example"}},
            {"headers": {"Origin": "https://evil.example:443"}},
            {"headers": {"Origin": "http://localhost.evil.example"}},
            {"headers": {"Origin": "http://127.0.0.1.evil.example"}},
            {"headers": {"Origin": "null"}},
            {"headers": {"Origin": "ftp://localhost"}},
            {"headers": {"Referer": "http://evil.example/page"}},
            {"headers": {"Sec-Fetch-Site": "cross-site"}},
            {"headers": {"Host": "evil.example"}},
            {"headers": {"Host": "127.0.0.1.evil.example"}},
            {"client": ("192.168.1.20", 1234)},
            {"client": ("10.0.0.5", 1234)},
            {"client": ("127.0.0.1.evil.example", 1234)},
            {"client": ()},
        ]
        for kwargs in denied:
            with self.subTest(kwargs=kwargs):
                handler = self.submit(**kwargs)
                self.assert_error(handler, 403)
        self.assertEqual(self.rows(), [])

        allowed = [
            (
                {"headers": {"Origin": "http://localhost:5173",
                             "Host": "localhost:8000"}},
                "允许一",
            ),
            (
                {"headers": {"Origin": "http://127.0.0.1:5173",
                             "Host": "127.0.0.1:8000"}},
                "允许二",
            ),
            (
                {"headers": {"Referer": "http://localhost:5173/"}},
                "允许三",
            ),
            (
                {"headers": {"Sec-Fetch-Site": "same-origin"}},
                "允许四",
            ),
            (
                {"client": ("::1", 1234)},
                "允许五",
            ),
            (
                {"headers": {"Host": "localhost:8000"}},
                "允许六",
            ),
        ]
        for kwargs, new_value in allowed:
            with self.subTest(kwargs=kwargs):
                handler = self.submit(
                    self.payload(newValue=new_value), **kwargs
                )
                self.assertEqual(handler.status, 201, handler.body())
        self.assertEqual(len(self.rows()), 6)

    def test_unsupported_methods(self):
        for method in ("PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
            with self.subTest(method=method):
                handler = Handler(method)
                handled = proposals.handle(handler, "/api/proposals", {})
                self.assertTrue(handled)
                self.assert_error(handler, 405)
                self.assertEqual(
                    handler.response_headers.get("Allow"), "GET, POST"
                )
        self.assertEqual(self.rows(), [])

    # -- 只读语义与查询 --------------------------------------------------

    def test_source_feature_is_not_mutated(self):
        snapshot = copy.deepcopy(self.features)
        polygon = json.dumps(
            {
                "type": "Polygon",
                "coordinates": [
                    [
                        [116.0, 39.9],
                        [116.2, 39.9],
                        [116.2, 40.1],
                        [116.0, 39.9],
                    ]
                ],
            }
        )
        for field, value in (
            ("name", "新名"),
            ("code", "110109"),
            ("note", "新备注"),
            ("geometry", polygon),
        ):
            self.assertEqual(
                self.submit(
                    self.payload(field=field, newValue=value)
                ).status,
                201,
            )
        self.assertEqual(self.features, snapshot)
        self.assertTrue(all(row["status"] == "pending" for row in self.rows()))

    def test_get_filters_and_order(self):
        self.assertEqual(self.submit().status, 201)
        self.assertEqual(
            self.submit(
                self.payload(featureId="110109", newValue="朝阳新区")
            ).status,
            201,
        )
        self.assertEqual(
            self.submit(self.payload(year=2025, newValue="2025 新区")).status,
            201,
        )

        all_items = self.get().body()["proposals"]
        self.assertEqual([item["id"] for item in all_items], [3, 2, 1])

        year_2026 = self.get({"year": "2026"}).body()["proposals"]
        self.assertEqual([item["id"] for item in year_2026], [2, 1])

        feature_items = self.get({"featureId": "110108"}).body()["proposals"]
        self.assertEqual([item["id"] for item in feature_items], [3, 1])

        both = self.get(
            {"year": "2026", "featureId": "110108"}
        ).body()["proposals"]
        self.assertEqual([item["id"] for item in both], [1])

        self.assertEqual(
            self.get({"year": "2024"}).body()["proposals"], []
        )
        self.assertEqual(
            self.get({"featureId": "unknown"}).body()["proposals"], []
        )
        self.assertEqual(
            len(self.get({"ignored": "x"}).body()["proposals"]), 3
        )

        for query in (
            {"year": "2027"},
            {"year": "abcd"},
            {"year": ""},
            {"year": ["2026", "2025"]},
            {"featureId": ""},
            {"featureId": "a b"},
            {"featureId": "x" * 65},
        ):
            with self.subTest(query=query):
                self.assert_error(self.get(query), 400)

    def test_review_status_sync_integration(self):
        """联调：复核侧更新 proposals.status 后 GET 立即同步。"""
        try:
            import review
        except ImportError:
            self.skipTest("review 模块不存在")

        token_name = review.TOKEN_ENV_VARS[0]
        token = "proposal-integration-token"
        with patch.dict(os.environ, {token_name: token}):
            created = self.submit()
            self.assertEqual(created.status, 201)
            proposal_id = created.body()["proposal"]["id"]

            def review_post(decision, reason):
                body = json.dumps(
                    {
                        "id": proposal_id,
                        "decision": decision,
                        "reason": reason,
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                handler = Handler(
                    "POST",
                    body=body,
                    headers={
                        "Content-Type": "application/json",
                        "Content-Length": str(len(body)),
                        "X-Review-Token": token,
                    },
                )
                self.assertTrue(review.handle(handler, "/api/reviews", {}))
                return handler

            accepted = review_post("accept", "联调采纳")
            self.assertEqual(accepted.status, 200, accepted.body())
            items = self.get().body()["proposals"]
            self.assertEqual(items[0]["status"], "accepted")

            # 已非 pending，相同内容可重新提交为新的待审提案
            again = self.submit()
            self.assertEqual(again.status, 201)
            second_id = again.body()["proposal"]["id"]
            proposal_id = second_id
            rejected = review_post("reject", "联调驳回")
            self.assertEqual(rejected.status, 200, rejected.body())
            statuses = {
                item["id"]: item["status"]
                for item in self.get().body()["proposals"]
            }
            self.assertEqual(statuses[1], "accepted")
            self.assertEqual(statuses[second_id], "rejected")

    def test_handle_outer_exception_returns_500(self):
        with patch.object(
            proposals, "_handle_get", side_effect=RuntimeError("boom")
        ):
            handler = self.get()
        error = self.assert_error(handler, 500)
        self.assertNotIn("boom", error)


if __name__ == "__main__":
    unittest.main()
