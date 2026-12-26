"""clues.py 本地公开留言投影与私有测试写入接口回归测试。

运行：在 server 目录执行 ``python -B -X utf8 test_clues.py``，或在项目根目录
执行 ``python -B -X utf8 -m unittest discover -s server -p "test_clues.py"``。
全部使用隔离临时 SQLite（CTAMAP_PROPOSALS_DB）与临时复核口令，不触碰真实
runtime 数据库、账号库、云配置或网络。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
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

import accounts  # noqa: E402
import clues  # noqa: E402
import proposals  # noqa: E402
import review  # noqa: E402
import serve  # noqa: E402

TEST_TOKEN = secrets.token_urlsafe(32)
SESSION_TOKEN = "s" * 43


class Handler:
    def __init__(self, command="GET", body=b"", headers=None, client=("127.0.0.1", 50123)):
        self.command = command
        self.client_address = client
        self.wfile = io.BytesIO()
        self.rfile = io.BytesIO(body)
        self.status = None
        self.response_headers = {}
        self.headers = {}
        self.headers["Host"] = "127.0.0.1:8912"
        for key, value in (headers or {}).items():
            if value is not None:
                self.headers[key] = value

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.response_headers[name] = value

    def end_headers(self):
        pass

    def body(self):
        raw = self.wfile.getvalue()
        return json.loads(raw.decode("utf-8")) if raw else None


class CluesTests(unittest.TestCase):
    def setUp(self):
        review._FAILURES = 0
        review._BLOCKED_UNTIL = 0.0
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "clues.sqlite"
        self.env = patch.dict(
            os.environ,
            {
                "CTAMAP_PROPOSALS_DB": str(self.db_path),
                "CTAMAP_REVIEW_TOKEN": TEST_TOKEN,
                "CTAMAP_REVIEW_SECRET_FILE": str(self.root / "review-secret"),
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop("CTAMAP_REVIEW_PASSWORD", None)

    # -- helpers -----------------------------------------------------------

    def seed_db(self, with_account=True):
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            clues._ensure_schema(conn)
            if with_account:
                for statement in accounts._SCHEMA_STATEMENTS:
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO auth_users (id, name, created_at) VALUES (?, ?, ?)",
                    ("u_local_test", "本机测试", 1),
                )
                conn.execute(
                    "INSERT INTO auth_sessions "
                    "(token_hash, user_id, created_at, expires_at, revoked_at) "
                    "VALUES (?, ?, ?, ?, NULL)",
                    (
                        hashlib.sha256(SESSION_TOKEN.encode("utf-8")).hexdigest(),
                        "u_local_test",
                        1,
                        4102444800,
                    ),
                )
            conn.commit()
        finally:
            conn.close()

    def rows(self, sql, params=()):
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def request(
        self,
        path,
        method="GET",
        query=None,
        payload=None,
        raw_body=None,
        token=None,
        cookie=None,
        headers=None,
        client=("127.0.0.1", 50123),
        content_type="application/json",
        include_length=True,
    ):
        merged = {}
        if token is not None:
            merged["X-Review-Token"] = token
        if cookie is not None:
            merged["Cookie"] = "ctamap_session=%s" % SESSION_TOKEN
        if raw_body is None and payload is not None:
            raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if raw_body is not None:
            if content_type is not None:
                merged["Content-Type"] = content_type
            if include_length:
                merged["Content-Length"] = str(len(raw_body))
        for key, value in (headers or {}).items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        handler = Handler(method, raw_body or b"", merged, client=client)
        handled = clues.handle(handler, path, query or {})
        self.assertTrue(handled)
        return handler

    def write(self, payload, **kwargs):
        kwargs.setdefault("token", TEST_TOKEN)
        return self.request(
            clues.TEST_WRITE_PATH, method="POST", payload=payload, **kwargs
        )

    def remove(self, payload, **kwargs):
        kwargs.setdefault("token", TEST_TOKEN)
        return self.request(
            clues.TEST_REMOVE_PATH, method="POST", payload=payload, **kwargs
        )

    def get(self, query=None, **kwargs):
        kwargs.setdefault("path", clues.API_PATH)
        path = kwargs.pop("path")
        return self.request(path, method="GET", query=query or {}, **kwargs)

    def assert_error(self, handler, status):
        body = handler.body()
        self.assertEqual(handler.status, status, body)
        self.assertEqual(set(body), {"error"})
        self.assertIsInstance(body["error"], str)
        self.assertTrue(body["error"])
        self.assertEqual(handler.response_headers.get("Cache-Control"), "no-store")
        return body["error"]

    # -- public GET parity ------------------------------------------------

    def test_missing_database_returns_empty_without_creating_file(self):
        handler = self.get()
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.body(), {"items": [], "nextOffset": None})
        self.assertEqual(handler.response_headers.get("Cache-Control"), "no-store")
        self.assertEqual(handler.response_headers.get("X-Content-Type-Options"), "nosniff")
        self.assertFalse(self.db_path.exists())
        self.assertEqual(self.request(clues.TEST_WRITE_PATH, method="GET").status, 405)

    def test_missing_public_table_in_existing_db_returns_empty_without_writes(self):
        sqlite3.connect(str(self.db_path)).close()
        handler = self.get()
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.body(), {"items": [], "nextOffset": None})
        self.assertEqual(self.rows("SELECT name FROM sqlite_master WHERE type='table'"), [])

    def test_public_projection_whitelist_source_url_hidden_and_private_isolated(self):
        self.seed_db()
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "CREATE TABLE web_clues (id INTEGER PRIMARY KEY, status TEXT, description TEXT)"
            )
            conn.execute(
                "INSERT INTO web_clues VALUES (1, 'accepted', '历史私有正文不应公开')"
            )
            conn.execute(
                "INSERT INTO public_clues(source_key,source_url,parent_source_key,clue_id,kind,"
                "body,author,public_time,source,status,created_at,published_at) "
                "VALUES(?,?,?,NULL,'legacy',?,?,?,?,'accepted',?,?)",
                (
                    "legacy:syn-good",
                    "https://example.invalid/private-source",
                    None,
                    "合成公开正文",
                    "合成署名",
                    "2026-01-01 10:00",
                    "合成公开来源",
                    "2026-01-01T00:00:00.000Z",
                    "2026-01-01T00:00:00.000Z",
                ),
            )
            conn.execute(
                "INSERT INTO public_clues(source_key,source_url,parent_source_key,clue_id,kind,"
                "body,author,public_time,source,status,created_at,published_at) "
                "VALUES(?,?,?,NULL,'legacy',?,?,?,?,'pending',?,NULL)",
                (
                    "legacy:syn-pending",
                    "https://example.invalid/pending",
                    None,
                    "待审公开正文",
                    "署名乙",
                    None,
                    None,
                    "2026-01-01T00:00:00.000Z",
                ),
            )
            conn.execute(
                "INSERT INTO public_clues(source_key,source_url,parent_source_key,clue_id,kind,"
                "body,author,public_time,source,status,created_at,published_at) "
                "VALUES(?,?,?,NULL,'legacy',?,?,?,?,'rejected',?,NULL)",
                (
                    "legacy:syn-rejected",
                    "https://example.invalid/rejected",
                    None,
                    "驳回正文",
                    "署名丙",
                    None,
                    None,
                    "2026-01-01T00:00:00.000Z",
                ),
            )
            conn.commit()
        finally:
            conn.close()

        handler = self.get()
        self.assertEqual(handler.status, 200)
        payload = handler.body()
        self.assertEqual(payload["nextOffset"], None)
        self.assertEqual(len(payload["items"]), 1)
        item = payload["items"][0]
        self.assertEqual(
            sorted(item.keys()),
            ["author", "body", "parentSourceKey", "source", "sourceKey", "sourceUrl", "time"],
        )
        self.assertEqual(
            item,
            {
                "sourceKey": "legacy:syn-good",
                "body": "合成公开正文",
                "author": "合成署名",
                "time": "2026-01-01 10:00",
                "source": "合成公开来源",
                "sourceUrl": None,
                "parentSourceKey": None,
            },
        )
        serialized = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("private-source", serialized)
        self.assertNotIn("历史私有正文不应公开", serialized)
        self.assertNotIn("待审公开正文", serialized)
        self.assertNotIn("驳回正文", serialized)

    def test_pagination_flat_and_query_validation_matches_worker(self):
        self.seed_db()
        for index in range(3):
            self.write(
                {
                    "sourceKey": "legacy:page-%d" % index,
                    "body": "合成正文 %d" % index,
                    "author": "署名%d" % index,
                    "time": "2026-01-0%d 10:00" % (index + 1),
                }
            )
        first = self.get({"limit": "1", "offset": "0"})
        self.assertEqual(first.status, 200)
        self.assertEqual([i["sourceKey"] for i in first.body()["items"]], ["legacy:page-2"])
        self.assertEqual(first.body()["nextOffset"], 1)
        second = self.get({"limit": "1", "offset": "1"})
        self.assertEqual([i["sourceKey"] for i in second.body()["items"]], ["legacy:page-1"])
        self.assertEqual(second.body()["nextOffset"], 2)
        third = self.get({"limit": "1", "offset": "2"})
        self.assertEqual([i["sourceKey"] for i in third.body()["items"]], ["legacy:page-0"])
        self.assertEqual(third.body()["nextOffset"], None)
        beyond = self.get({"limit": "1", "offset": "5"})
        self.assertEqual(beyond.body(), {"items": [], "nextOffset": None})

        bad_queries = (
            {"limit": "0"},
            {"limit": "101"},
            {"offset": "-1"},
            {"status": "accepted"},
            {"limit": ["1", "2"]},
            {"limit": ""},
            {"limit": "1", "offset": "0", "threads": "0"},
            {"threads": ["1", "1"]},
            {"limit": "01x"},
            {"offset": "+1"},
            {"offset": " 1"},
        )
        for query in bad_queries:
            with self.subTest(query=query):
                self.assert_error(self.get(query), 400)

        # threads=1 允许的相同合法查询仍使用默认 20 条/页。
        ok = self.get({"threads": "1"})
        self.assertEqual(ok.status, 200)
        self.assertEqual(len(ok.body()["items"]), 3)
        self.assertEqual(self.get({"limit": "01"}).status, 200)
        self.assertEqual(self.get({"offset": "0" + "0" * 18}).status, 200)
        self.assert_error(self.get({"limit": "9007199254740992"}), 400)

    def test_threads_mode_root_pagination_and_ordering_matches_worker(self):
        self.seed_db()
        rows = [
            (1, "legacy:syn-root-c", None, "2026-01-01 00:01", "合成根丙"),
            (2, "legacy:syn-root-b", None, "2026-01-01 00:02", "合成根乙"),
            (3, "legacy:syn-b1", "legacy:syn-root-b", "2026-01-01 00:03", "回复乙一"),
            (4, "legacy:syn-b1a", "legacy:syn-b1", "2026-01-01 00:04", "深回复乙二"),
            (5, "legacy:syn-b1a1", "legacy:syn-b1a", "2026-01-01 00:05", "深回复乙三"),
            (6, "legacy:syn-root-a", None, "2026-01-01 00:06", "合成根甲"),
            (7, "legacy:syn-a1", "legacy:syn-root-a", "2026-01-01 00:07", "回复甲一"),
            (8, "legacy:syn-a2", "legacy:syn-root-a", "2026-01-01 00:08", "回复甲二"),
            (9, "legacy:syn-a2a", "legacy:syn-a2", "2026-01-01 00:09", "深回复甲三"),
        ]
        conn = sqlite3.connect(str(self.db_path))
        try:
            for row_id, key, parent, time_text, body in rows:
                conn.execute(
                    "INSERT INTO public_clues(id,source_key,source_url,parent_source_key,clue_id,"
                    "kind,body,author,public_time,source,status,created_at,published_at) "
                    "VALUES(?,?,?,?,NULL,'legacy',?,?,?,?,'accepted',?,?)",
                    (
                        row_id,
                        key,
                        "https://example.invalid/private-thread/%d" % row_id,
                        parent,
                        body,
                        "署名",
                        time_text,
                        "合成来源",
                        "2026-01-01T00:00:00.000Z",
                        "2026-01-01T00:00:00.000Z",
                    ),
                )
            conn.commit()
        finally:
            conn.close()

        page1 = self.get({"threads": "1", "limit": "2", "offset": "0"})
        self.assertEqual(page1.status, 200)
        self.assertEqual(
            [item["sourceKey"] for item in page1.body()["items"]],
            [
                "legacy:syn-root-a",
                "legacy:syn-a2",
                "legacy:syn-a2a",
                "legacy:syn-a1",
                "legacy:syn-root-b",
                "legacy:syn-b1",
                "legacy:syn-b1a",
                "legacy:syn-b1a1",
            ],
        )
        self.assertEqual(page1.body()["nextOffset"], 2)
        self.assertTrue(
            all(item["sourceUrl"] is None for item in page1.body()["items"])
        )
        self.assertNotIn("example.invalid", json.dumps(page1.body(), ensure_ascii=False))
        page1_keys = {item["sourceKey"] for item in page1.body()["items"]}
        for item in page1.body()["items"]:
            if item["parentSourceKey"]:
                self.assertIn(item["parentSourceKey"], page1_keys)

        page2 = self.get({"threads": "1", "limit": "2", "offset": "2"})
        self.assertEqual(
            [item["sourceKey"] for item in page2.body()["items"]],
            ["legacy:syn-root-c"],
        )
        self.assertEqual(page2.body()["nextOffset"], None)
        all_items = page1.body()["items"] + page2.body()["items"]
        self.assertEqual(len(all_items), 9)
        self.assertEqual(len({item["sourceKey"] for item in all_items}), 9)
        # 数据库保留原始 source_url 溯源，仅匿名响应置 null。
        self.assertEqual(
            self.rows(
                "SELECT source_url FROM public_clues WHERE source_key=?",
                ("legacy:syn-root-a",),
            )[0]["source_url"],
            "https://example.invalid/private-thread/6",
        )

    def test_threads_same_time_tie_break_and_reply_order(self):
        self.seed_db()
        fixture = [
            ("legacy:syn-old-1", None, "2025-01-01T00:00:00Z", "2025-01-01 00:00"),
            ("legacy:syn-old-2", None, "2025-01-01T00:00:00Z", "2025-01-01 00:00"),
            ("legacy:syn-old-c1", "legacy:syn-old-1", "2025-01-01T00:05:00Z", "2025-01-01 00:05"),
            ("legacy:syn-old-c2", "legacy:syn-old-1", "2025-01-01T00:09:00Z", "2025-01-01 00:09"),
            ("legacy:syn-old-c3", "legacy:syn-old-1", "2025-01-01T00:05:00Z", "2025-01-01 00:05"),
            ("legacy:syn-new-root", None, "2026-01-01T00:00:00Z", "2026-01-01 00:00"),
        ]
        conn = sqlite3.connect(str(self.db_path))
        try:
            for key, parent, created, public_time in fixture:
                conn.execute(
                    "INSERT INTO public_clues(source_key,source_url,parent_source_key,clue_id,"
                    "kind,body,author,public_time,source,status,created_at,published_at) "
                    "VALUES(?,NULL,?,NULL,'legacy',?,NULL,?,NULL,'accepted',?,NULL)",
                    (key, parent, "正文-" + key, public_time, created),
                )
            conn.commit()
        finally:
            conn.close()
        first = self.get({"threads": "1", "limit": "10"})
        self.assertEqual(
            [item["sourceKey"] for item in first.body()["items"]],
            [
                "legacy:syn-new-root",
                "legacy:syn-old-2",
                "legacy:syn-old-1",
                "legacy:syn-old-c2",
                "legacy:syn-old-c3",
                "legacy:syn-old-c1",
            ],
        )
        again = self.get({"threads": "1", "limit": "10"})
        self.assertEqual(
            [item["sourceKey"] for item in again.body()["items"]],
            [item["sourceKey"] for item in first.body()["items"]],
        )

    def test_methods_and_local_access_boundary(self):
        self.seed_db()
        anon_post = self.request(clues.API_PATH, method="POST", payload={"body": "匿名"})
        self.assert_error(anon_post, 401)
        delete = self.request(clues.API_PATH, method="DELETE")
        self.assert_error(delete, 405)
        self.assertEqual(delete.response_headers.get("Allow"), "GET, POST")
        head = self.request(clues.API_PATH, method="HEAD")
        self.assertEqual(head.status, 405)
        self.assertEqual(head.wfile.getvalue(), b"")

        for client in (("192.168.1.10", 1234), ("10.0.0.2", 1234), ()):
            with self.subTest(client=client):
                handler = self.get(client=client)
                self.assert_error(handler, 403)
        handler = self.get(headers={"Host": "evil.example:8912"})
        self.assert_error(handler, 403)

    # -- private test write/remove -----------------------------------------

    def test_test_write_permissions_csrf_and_whitelist(self):
        self.seed_db()
        payload = {
            "sourceKey": "legacy:syn-secret",
            "body": "合成测试正文",
            "author": "合成测试署名",
            "time": "2026-01-01 00:00",
            "source": "合成来源",
            "sourceUrl": "https://example.invalid/private",
            "status": "accepted",
        }
        # 无口令 / 错误口令
        self.assert_error(self.write(payload, token=None), 401)
        review._FAILURES = 0
        review._BLOCKED_UNTIL = 0.0
        self.assert_error(self.write(payload, token="wrong-token"), 401)
        review._FAILURES = 0
        review._BLOCKED_UNTIL = 0.0
        # 非本机 / 跨站
        self.assert_error(self.write(payload, client=("192.168.1.20", 1)), 403)
        self.assert_error(self.write(payload, headers={"Host": "evil.example"}), 403)
        self.assert_error(self.write(payload, headers={"Origin": "http://evil.example"}), 403)
        self.assert_error(self.write(payload, headers={"Referer": "http://evil.example/x"}), 403)
        self.assert_error(self.write(payload, headers={"Sec-Fetch-Site": "cross-site"}), 403)
        # 非 POST
        self.assert_error(self.request(clues.TEST_WRITE_PATH, method="GET"), 405)

        # 字段白名单与边界
        for bad in (
            {},
            {"body": "   "},
            {"body": "x" * 5001},
            {"body": "ok", "unknown": 1},
            {"body": "ok", "status": "deleted"},
            {"body": "ok", "sourceKey": "bad key"},
            {"body": "ok", "parentSourceKey": "legacy:self", "sourceKey": "legacy:self"},
        ):
            with self.subTest(bad=bad):
                self.assert_error(self.write(bad), 400)
        duplicate_raw = (
            '{"body":"a","body":"b","sourceKey":"legacy:dup"}'
        ).encode("utf-8")
        self.assert_error(
            self.request(
                clues.TEST_WRITE_PATH, method="POST", raw_body=duplicate_raw, token=TEST_TOKEN
            ),
            400,
        )
        self.assert_error(
            self.request(
                clues.TEST_WRITE_PATH,
                method="POST",
                payload=payload,
                token=TEST_TOKEN,
                content_type="text/plain",
            ),
            415,
        )
        self.assertEqual(self.rows("SELECT count(*) AS n FROM public_clues")[0]["n"], 0)

        created = self.write(payload)
        self.assertEqual(created.status, 201)
        self.assertEqual(created.body(), {"sourceKey": "legacy:syn-secret"})
        duplicate = self.write(payload)
        self.assert_error(duplicate, 409)

        # 无 sourceKey 自动生成 message: 前缀；status=pending 不进入公开 GET。
        auto = self.write({"body": "自动键", "status": "pending"})
        self.assertEqual(auto.status, 201)
        self.assertTrue(auto.body()["sourceKey"].startswith("message:"))
        listed = self.get()
        self.assertEqual([item["sourceKey"] for item in listed.body()["items"]], ["legacy:syn-secret"])
        self.assertIsNone(listed.body()["items"][0]["sourceUrl"])
        self.assertNotIn("example.invalid", json.dumps(listed.body(), ensure_ascii=False))

    def test_test_write_only_creates_local_public_tables_and_preserves_other_tables(self):
        self.seed_db(with_account=False)
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "CREATE TABLE proposals (id INTEGER PRIMARY KEY AUTOINCREMENT, note TEXT)"
            )
            conn.execute("INSERT INTO proposals(note) VALUES ('keep')")
            conn.commit()
        finally:
            conn.close()
        created = self.write({"sourceKey": "clue:99", "body": "公开线索投影"})
        self.assertEqual(created.status, 201)
        tables = {
            row["name"]
            for row in self.rows("SELECT name FROM sqlite_master WHERE type='table'")
        }
        self.assertEqual(tables, {"public_clues", "clue_rate_limits", "proposals", "sqlite_sequence"})
        self.assertEqual(self.rows("SELECT note FROM proposals"), [{"note": "keep"}])
        item = self.get().body()["items"][0]
        self.assertEqual(item["sourceKey"], "clue:99")
        self.assertEqual(item["parentSourceKey"], None)

    def test_private_remove_by_source_key_or_id_and_permissions(self):
        self.seed_db()
        self.write({"sourceKey": "legacy:remove-key", "body": "待撤下甲"})
        self.write({"sourceKey": "legacy:remove-id", "body": "待撤下乙"})
        self.write({"sourceKey": "legacy:keep", "body": "保留丙"})
        id_row = self.rows(
            "SELECT id FROM public_clues WHERE source_key=?", ("legacy:remove-id",)
        )[0]
        row_id = id_row["id"]

        self.assert_error(self.remove({"sourceKey": "legacy:remove-key"}, token=None), 401)
        review._FAILURES = 0
        review._BLOCKED_UNTIL = 0.0
        self.assert_error(self.remove({"sourceKey": "legacy:remove-key"}, token="bad"), 401)
        review._FAILURES = 0
        review._BLOCKED_UNTIL = 0.0
        self.assert_error(
            self.remove({"sourceKey": "legacy:remove-key"}, headers={"Origin": "http://evil.example"}),
            403,
        )
        self.assert_error(self.remove({"sourceKey": "legacy:missing"}), 404)
        self.assert_error(
            self.remove({"sourceKey": "legacy:remove-key", "id": row_id}), 400
        )
        self.assert_error(self.remove({"sourceKey": "legacy:remove-key", "extra": 1}), 400)
        self.assert_error(self.remove({}), 400)
        self.assert_error(self.remove({"id": True}), 400)
        self.assert_error(self.remove({"id": "abc"}), 400)

        removed = self.remove({"sourceKey": "legacy:remove-key"})
        self.assertEqual(removed.status, 200)
        self.assertEqual(
            removed.body(), {"removed": True, "sourceKey": "legacy:remove-key"}
        )
        self.assert_error(self.remove({"sourceKey": "legacy:remove-key"}), 404)
        removed_id = self.remove({"id": row_id})
        self.assertEqual(removed_id.status, 200)
        self.assertEqual(removed_id.body()["sourceKey"], "legacy:remove-id")
        self.assertEqual(
            [item["sourceKey"] for item in self.get().body()["items"]], ["legacy:keep"]
        )
        statuses = {
            row["source_key"]: row["status"]
            for row in self.rows("SELECT source_key,status FROM public_clues")
        }
        self.assertEqual(statuses["legacy:remove-key"], "rejected")
        self.assertEqual(statuses["legacy:remove-id"], "rejected")
        self.assertEqual(statuses["legacy:keep"], "accepted")

    # -- logged-in public message write (local account session) -----------

    def test_logged_in_public_message_json_and_multipart(self):
        self.seed_db()
        self.assert_error(
            self.request(
                clues.API_PATH,
                method="POST",
                payload={"body": "未登录直出", "author": "甲"},
            ),
            401,
        )
        # 复核口令不等于账号登录会话。
        self.assert_error(
            self.request(
                clues.API_PATH,
                method="POST",
                payload={"body": "口令直出"},
                token=TEST_TOKEN,
            ),
            401,
        )
        # 有登录但跨站写入拒绝。
        self.assert_error(
            self.request(
                clues.API_PATH,
                method="POST",
                payload={"body": "跨站"},
                cookie=True,
                headers={"Origin": "http://evil.example"},
            ),
            403,
        )

        created = self.request(
            clues.API_PATH,
            method="POST",
            payload={"body": "合成公开留言正文", "author": "合成公开昵称"},
            cookie=True,
        )
        self.assertEqual(created.status, 201)
        self.assertEqual(sorted(created.body().keys()), ["sourceKey"])
        self.assertTrue(created.body()["sourceKey"].startswith("message:"))
        row = self.rows(
            "SELECT kind,status,clue_id,body,author,source_key,published_at,created_at "
            "FROM public_clues WHERE source_key=?",
            (created.body()["sourceKey"],),
        )[0]
        self.assertEqual(row["kind"], "clue")
        self.assertEqual(row["status"], "accepted")
        self.assertEqual(row["clue_id"], None)
        self.assertEqual(row["body"], "合成公开留言正文")
        self.assertEqual(row["author"], "合成公开昵称")
        self.assertTrue(row["published_at"])
        # 不创建/写入私有审核队列表。
        self.assertEqual(
            self.rows(
                "SELECT count(*) AS n FROM sqlite_master "
                "WHERE type='table' AND name='web_clues'"
            )[0]["n"],
            0,
        )

        listed = self.get()
        self.assertEqual(len(listed.body()["items"]), 1)
        self.assertEqual(
            listed.body()["items"][0]["sourceKey"], created.body()["sourceKey"]
        )

        # 构造标准 multipart 请求体（表单字段 + nickname 别名）。
        boundary = "----CTAmapLocalBoundary"
        body = (
            (
                "--%s\r\nContent-Disposition: form-data; name=\"body\"\r\n\r\n"
                "合成表单留言\r\n"
                "--%s\r\nContent-Disposition: form-data; name=\"nickname\"\r\n\r\n"
                "合成表单昵称\r\n"
                "--%s--\r\n"
            )
            % (boundary, boundary, boundary)
        ).encode("utf-8")
        via_form = self.request(
            clues.API_PATH,
            method="POST",
            cookie=True,
            raw_body=body,
            content_type="multipart/form-data; boundary=" + boundary,
        )
        self.assertEqual(via_form.status, 201, via_form.body())
        listed = self.get()
        self.assertEqual(len(listed.body()["items"]), 2)
        newest = listed.body()["items"][0]
        self.assertEqual(newest["body"], "合成表单留言")
        self.assertEqual(newest["author"], "合成表单昵称")
        self.assertIsNone(newest["sourceUrl"])

        # 校验错误与附件拒绝。
        for bad_payload in (
            {},
            {"body": "   "},
            {"body": "x" * 5001},
            {"body": "合法", "author": "y" * 121},
            {"body": "合法", "author": "甲", "nickname": "乙"},
            {"body": "合法", "owner": "u_local_test"},
            {"body": "合法", "status": "accepted"},
            {"body": "合法", "sourceUrl": "a\nb"},
        ):
            with self.subTest(bad=bad_payload):
                self.assert_error(
                    self.request(
                        clues.API_PATH,
                        method="POST",
                        payload=bad_payload,
                        cookie=True,
                    ),
                    400,
                )
        file_form = (
            "--%s\r\nContent-Disposition: form-data; name=\"body\"\r\n\r\n"
            "合成公开留言\r\n"
            "--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.png\"\r\n"
            "Content-Type: image/png\r\n\r\nPNG\r\n--%s--\r\n"
            % (boundary, boundary, boundary)
        ).encode("utf-8")
        self.assert_error(
            self.request(
                clues.API_PATH,
                method="POST",
                cookie=True,
                raw_body=file_form,
                content_type="multipart/form-data; boundary=" + boundary,
            ),
            400,
        )
        self.assert_error(
            self.request(
                clues.API_PATH,
                method="POST",
                cookie=True,
                payload={"body": "格式"},
                content_type="text/plain",
            ),
            415,
        )
        self.assertEqual(self.rows("SELECT count(*) AS n FROM public_clues")[0]["n"], 2)

        # 限流：同一账号当前小时窗口计数已达 20 -> 429，且不写入。
        import time

        window = int(time.time() // 3600)
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT INTO clue_rate_limits(subject, window, count) VALUES(?, ?, 20) "
                "ON CONFLICT(subject, window) DO UPDATE SET count=20",
                ("clue:public:u_local_test", window),
            )
            conn.commit()
        finally:
            conn.close()
        self.assert_error(
            self.request(
                clues.API_PATH,
                method="POST",
                payload={"body": "限流后不应写入"},
                cookie=True,
            ),
            429,
        )
        self.assertEqual(self.rows("SELECT count(*) AS n FROM public_clues")[0]["n"], 2)

    def test_serve_retires_public_clues_before_dispatch_or_database_access(self):
        from contextlib import closing
        from http.client import HTTPConnection
        from threading import Thread

        self.seed_db()
        marker = "合成旧库留言不得泄漏"
        self.assertEqual(self.write({"sourceKey": "legacy:registry", "body": marker}).status, 201)
        before = self.db_path.read_bytes()
        legacy = self.root / "legacy"
        fallback = legacy / clues.API_PATH.lstrip("/")
        fallback.parent.mkdir(parents=True)
        fallback.write_text("legacy fallback must not be served", encoding="utf-8")
        log = serve.LogSink(None, quiet=True)
        registry = serve.ModuleRegistry(SERVER_DIR, log, reload_enabled=False, disabled=False)

        with (
            patch.object(serve.importlib, "import_module", wraps=serve.importlib.import_module) as load,
            patch.object(clues, "handle", wraps=clues.handle) as old_handler,
            patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect,
        ):
            registry.refresh()
            self.assertNotIn("clues", registry.status())
            handler = Handler("GET")
            self.assertIsNone(registry.dispatch(handler, clues.API_PATH, {}))
            self.assertIsNone(handler.status)
            self.assertEqual(handler.wfile.getvalue(), b"")

            with serve.PreviewServer(
                ("127.0.0.1", 0),
                site_root=self.root,
                dist_root=self.root / "dist",
                legacy_root=legacy,
                modules=registry,
                log=log,
                max_body=serve.DEFAULT_MAX_BODY,
            ) as server, patch.object(registry, "dispatch", wraps=registry.dispatch) as dispatch:
                thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
                thread.start()
                try:
                    for suffix in ("", "?limit=1&limit=2"):
                        with self.subTest(suffix=suffix), closing(
                            HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                        ) as connection:
                            connection.request("GET", clues.API_PATH + suffix)
                            response = connection.getresponse()
                            body = response.read().decode("utf-8")
                            self.assertEqual(response.status, 404)
                            self.assertEqual(response.getheader("Cache-Control"), "no-store")
                            self.assertIsNone(response.getheader("Set-Cookie"))
                            self.assertNotIn(marker, body)
                            self.assertNotIn("legacy fallback must not be served", body)
                            payload = json.loads(body)
                            self.assertEqual(payload["error"], "接口不存在")
                            self.assertNotIn("items", payload)
                finally:
                    server.shutdown()
                    thread.join(timeout=5)
                dispatch.assert_not_called()

            self.assertNotIn("clues", [call.args[0] for call in load.call_args_list])
            old_handler.assert_not_called()
            connect.assert_not_called()
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_serve_uses_normal_query_parser_and_legacy_clues_rejects_duplicates(self):
        parsed = serve.PreviewHandler._parse_query(
            None, "limit=1&limit=2", clues.API_PATH
        )
        self.assertEqual(parsed, {"limit": "1"})
        # 普通路由仍取首值。
        self.assertEqual(
            serve.PreviewHandler._parse_query(None, "x=1&x=2", "/api/catalog")["x"],
            "1",
        )
        # 单独调用旧模块时，重复参数仍在连接数据库前被拒绝。
        with patch.object(clues, "_connect_read", wraps=clues._connect_read) as connect:
            self.assert_error(self.get({"limit": ["1", "2"]}), 400)
            connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
