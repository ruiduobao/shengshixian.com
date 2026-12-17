import io
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TEST_TOKEN = secrets.token_urlsafe(32)
# review 导入时会准备口令；测试进程先设置临时口令，避免触碰项目 runtime。
os.environ["CTAMAP_REVIEW_TOKEN"] = TEST_TOKEN

import review


class Handler:
    command = "GET"
    client_address = ("127.0.0.1", 51234)

    def __init__(self, headers=None, body=b""):
        self.headers = {"Host": "127.0.0.1:8912"}
        if headers:
            self.headers.update(headers)
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status = None
        self.out_headers = {}

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.out_headers[name] = value

    def end_headers(self):
        pass

    def body(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))


class ReviewTests(unittest.TestCase):
    def setUp(self):
        review._FAILURES = 0
        review._BLOCKED_UNTIL = 0.0
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "proposals.sqlite"
        self.db = sqlite3.connect(str(self.db_path))
        self.addCleanup(self.db.close)
        self.db.executescript(
            """
            CREATE TABLE proposals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                year INTEGER NOT NULL,
                level TEXT NOT NULL,
                province TEXT NOT NULL,
                feature_id TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                field TEXT NOT NULL,
                old_value TEXT,
                new_value TEXT NOT NULL,
                reason TEXT NOT NULL,
                source TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                dedupe_key TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX ux_proposals_pending_dedupe
                ON proposals(dedupe_key) WHERE status = 'pending';
            """
        )
        self.env = patch.dict(
            os.environ,
            {
                "CTAMAP_PROPOSALS_DB": str(self.db_path),
                "CTAMAP_REVIEW_TOKEN": TEST_TOKEN,
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop("CTAMAP_REVIEW_PASSWORD", None)
        os.environ.pop("CTAMAP_REVIEW_SECRET_FILE", None)

    # -- helpers -----------------------------------------------------------

    def add_proposal(
        self,
        year=2024,
        level="county",
        province="北京市",
        feature_id="110108",
        name="海淀区",
        field="note",
        old_value="旧备注",
        new_value="新备注",
        reason="依据公报修正",
        source="民政部公报",
        status="pending",
        dedupe_key=None,
    ):
        cursor = self.db.execute(
            """
            INSERT INTO proposals (
                year, level, province, feature_id, name, field, old_value,
                new_value, reason, source, status, dedupe_key, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                year,
                level,
                province,
                feature_id,
                name,
                field,
                old_value,
                new_value,
                reason,
                source,
                status,
                dedupe_key or ("dedupe-%s-%s" % (feature_id, field)),
                "2026-12-17T00:00:00Z",
            ),
        )
        self.db.commit()
        return cursor.lastrowid

    def request(
        self,
        method="GET",
        path="/api/reviews",
        query=None,
        payload=None,
        raw_body=None,
        token=TEST_TOKEN,
        headers=None,
        client_address=None,
        content_type="application/json",
    ):
        merged = {}
        if token is not None:
            merged["X-Review-Token"] = token
        if method == "POST":
            merged.setdefault("Origin", "http://127.0.0.1:8910")
        if raw_body is None and payload is not None:
            raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if raw_body is not None:
            merged.setdefault("Content-Type", content_type)
            merged.setdefault("Content-Length", str(len(raw_body)))
        if headers:
            for key, value in headers.items():
                if value is None:
                    merged.pop(key, None)
                else:
                    merged[key] = value
        handler = Handler(merged, raw_body or b"")
        handler.command = method
        if client_address is not None:
            handler.client_address = client_address
        handled = review.handle(handler, path, query or {})
        return handled, handler

    def post_review(self, proposal_id, decision, reason, **kwargs):
        return self.request(
            "POST",
            payload={"id": proposal_id, "decision": decision, "reason": reason},
            **kwargs,
        )

    def get_reviews(self, status="pending", **kwargs):
        query = {"status": status}
        return self.request("GET", query=query, **kwargs)

    def get_history(self, token=None, **query):
        params = {"status": "accepted", "history": "1"}
        params.update(query)
        return self.request("GET", query=params, token=token)

    def accept(self, proposal_id):
        _, handler = self.post_review(proposal_id, "accept", "核验通过")
        self.assertEqual(handler.status, 200)
        return handler

    # -- routing and auth --------------------------------------------------

    def test_routing_and_methods(self):
        handled, handler = self.request("GET", path="/api/proposals", query={"status": "accepted"})
        self.assertFalse(handled)
        self.assertIsNone(handler.status)

        handled, handler = self.request("GET", path="/api/reviews/", query={"status": "accepted"}, token=None)
        self.assertTrue(handled)
        self.assertEqual(handler.status, 200)

        handled, handler = self.request(
            "GET", path="/api/reviews?status=accepted", query={"status": "accepted"}, token=None
        )
        self.assertEqual(handler.status, 200)

        handled, handler = self.request("PUT")
        self.assertEqual(handler.status, 405)
        self.assertIn("error", handler.body())

    def test_auth_for_get_and_post(self):
        pid = self.add_proposal()

        _, handler = self.get_reviews("pending", token=None)
        self.assertEqual(handler.status, 401)
        self.assertIn("口令", handler.body()["error"])

        _, handler = self.get_reviews("pending", token="wrong-token")
        self.assertEqual(handler.status, 401)
        self.assertIn("口令", handler.body()["error"])

        _, handler = self.get_reviews("accepted", token=None)
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.body(), {"proposals": []})

        _, handler = self.get_reviews("accepted", token="wrong-token")
        self.assertEqual(handler.status, 401)

        _, handler = self.post_review(pid, "accept", "同意", token=None)
        self.assertEqual(handler.status, 401)
        self.assertEqual(self.db.execute("SELECT status FROM proposals WHERE id=?", (pid,)).fetchone()[0], "pending")

        _, handler = self.post_review(pid, "accept", "同意", token="wrong-token")
        self.assertEqual(handler.status, 401)

    def test_public_accepted_is_sanitized_and_has_contract_fields(self):
        pid = self.add_proposal(feature_id="110108", field="note")
        _, handler = self.post_review(pid, "accept", "核验通过")
        self.assertEqual(handler.status, 200)

        _, handler = self.get_reviews("accepted", token=None)
        self.assertEqual(handler.status, 200)
        proposals = handler.body()["proposals"]
        self.assertEqual(len(proposals), 1)
        item = proposals[0]
        self.assertEqual(item["status"], "accepted")
        self.assertEqual(item["featureId"], "110108")
        self.assertEqual(item["reviewReason"], "核验通过")
        self.assertTrue(item["reviewedAt"])
        self.assertEqual(item["oldValue"], "旧备注")
        self.assertEqual(item["newValue"], "新备注")
        # 公开响应不含来源/作者/内部哈希等字段
        for key in ("source", "reason", "dedupe_key", "dedupeKey", "content_hash", "reviewer"):
            self.assertNotIn(key, item)
        self.assertNotIn("geometryWarning", item)

        _, handler = self.get_reviews("accepted")
        item = handler.body()["proposals"][0]
        self.assertEqual(item["source"], "民政部公报")
        self.assertEqual(item["reason"], "依据公报修正")
        self.assertEqual(item["status"], "accepted")

    def test_accept_reject_revert_flow_and_status_sync(self):
        pid = self.add_proposal()
        self.add_proposal(feature_id="110105", name="朝阳区", dedupe_key="other")

        _, handler = self.get_reviews("pending")
        self.assertEqual(handler.status, 200)
        self.assertEqual(len(handler.body()["proposals"]), 2)

        _, handler = self.post_review(pid, "accept", "材料充分")
        self.assertEqual(handler.status, 200)
        proposal = handler.body()["proposal"]
        self.assertEqual(proposal["id"], pid)
        self.assertEqual(proposal["status"], "accepted")
        self.assertEqual(proposal["reviewReason"], "材料充分")
        self.assertRegex(proposal["reviewedAt"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertEqual(
            self.db.execute("SELECT status FROM proposals WHERE id=?", (pid,)).fetchone()[0],
            "accepted",
        )

        _, handler = self.get_reviews("pending")
        self.assertEqual([p["id"] for p in handler.body()["proposals"]], [pid + 1])
        _, handler = self.get_reviews("accepted")
        self.assertEqual([p["id"] for p in handler.body()["proposals"]], [pid])

        # 已采纳不能直接驳回
        _, handler = self.post_review(pid, "reject", "改主意")
        self.assertEqual(handler.status, 409)
        self.assertIn("回退", handler.body()["error"])

        # 回退到待审
        _, handler = self.post_review(pid, "revert", "发现新证据")
        self.assertEqual(handler.status, 200)
        proposal = handler.body()["proposal"]
        self.assertEqual(proposal["status"], "pending")
        self.assertNotIn("reviewReason", proposal)
        self.assertNotIn("reviewedAt", proposal)
        self.assertEqual(
            self.db.execute("SELECT status FROM proposals WHERE id=?", (pid,)).fetchone()[0],
            "pending",
        )

        # 待审状态再次回退为冲突
        _, handler = self.post_review(pid, "revert", "误操作")
        self.assertEqual(handler.status, 409)

        # 驳回并再次回退
        _, handler = self.post_review(pid, "reject", "证据不足")
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.body()["proposal"]["status"], "rejected")
        self.assertEqual(
            self.db.execute("SELECT status FROM proposals WHERE id=?", (pid,)).fetchone()[0],
            "rejected",
        )
        _, handler = self.get_reviews("rejected")
        self.assertEqual([p["id"] for p in handler.body()["proposals"]], [pid])
        _, handler = self.post_review(pid, "revert", "补充材料")
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.body()["proposal"]["status"], "pending")

        events = self.db.execute(
            "SELECT action, prev_status, new_status, reason FROM site_review_event "
            "WHERE proposal_id=? ORDER BY event_id",
            (pid,),
        ).fetchall()
        self.assertEqual(
            events,
            [
                ("accept", "pending", "accepted", "材料充分"),
                ("revert", "accepted", "pending", "发现新证据"),
                ("reject", "pending", "rejected", "证据不足"),
                ("revert", "rejected", "pending", "补充材料"),
            ],
        )

    def test_duplicate_requests_are_idempotent_and_conflicts_detected(self):
        pid = self.add_proposal()
        _, handler = self.post_review(pid, "accept", "同意采纳")
        self.assertEqual(handler.status, 200)
        first_time = handler.body()["proposal"]["reviewedAt"]

        # 相同因子请求重复提交：200、不新增审计、不改 reviewedAt
        _, handler = self.post_review(pid, "accept", "同意采纳")
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.body()["proposal"]["reviewedAt"], first_time)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM site_review_event WHERE proposal_id=?", (pid,)).fetchone()[0],
            1,
        )

        # 不同理由再次采纳：409
        _, handler = self.post_review(pid, "accept", "换个理由")
        self.assertEqual(handler.status, 409)
        self.assertIn("回退", handler.body()["error"])

        # X-Request-Id 相同且负载相同：幂等
        first = self.post_review(
            pid,
            "revert",
            "回退重审",
            headers={"X-Request-Id": "req-001"},
        )[1]
        self.assertEqual(first.status, 200)
        second = self.post_review(
            pid,
            "revert",
            "回退重审",
            headers={"X-Request-Id": "req-001"},
        )[1]
        self.assertEqual(second.status, 200)
        self.assertEqual(second.body()["proposal"]["status"], "pending")
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM site_review_event WHERE proposal_id=?", (pid,)).fetchone()[0],
            2,
        )

        # 同一 X-Request-Id 不同负载：409
        conflict = self.post_review(
            pid,
            "accept",
            "回退重审",
            headers={"X-Request-Id": "req-001"},
        )[1]
        self.assertEqual(conflict.status, 409)
        self.assertIn("重复请求", conflict.body()["error"])

        bad = self.post_review(
            pid,
            "accept",
            "ok",
            headers={"X-Request-Id": "has space"},
        )[1]
        self.assertEqual(bad.status, 400)

    def test_revert_dedupe_conflict_rolls_back(self):
        key = "same-dedupe-key"
        p1 = self.add_proposal(feature_id="110108", dedupe_key=key)
        _, handler = self.post_review(p1, "accept", "先采纳")
        self.assertEqual(handler.status, 200)

        # 采纳后 pending 唯一索引释放，可新增同内容待审提案
        p2 = self.add_proposal(feature_id="110108", dedupe_key=key)
        self.assertNotEqual(p1, p2)

        _, handler = self.post_review(p1, "revert", "尝试回退")
        self.assertEqual(handler.status, 409)
        self.assertIn("回退冲突", handler.body()["error"])
        self.assertEqual(
            self.db.execute("SELECT status FROM proposals WHERE id=?", (p1,)).fetchone()[0],
            "accepted",
        )
        # 事务回滚：未追加 revert 事件
        actions = [
            row[0]
            for row in self.db.execute(
                "SELECT action FROM site_review_event WHERE proposal_id=? ORDER BY event_id",
                (p1,),
            )
        ]
        self.assertEqual(actions, ["accept"])

    def test_content_change_invalidates_prior_review(self):
        pid = self.add_proposal()
        _, handler = self.post_review(pid, "accept", "初次采纳")
        self.assertEqual(handler.status, 200)

        # 模拟提案内容被外部修改
        self.db.execute("UPDATE proposals SET new_value=? WHERE id=?", ("被篡改的新值", pid))
        self.db.commit()

        _, handler = self.get_reviews("accepted", token=None)
        self.assertEqual(handler.body()["proposals"], [])

        _, handler = self.get_reviews("pending")
        item = handler.body()["proposals"][0]
        self.assertEqual(item["id"], pid)
        self.assertTrue(item.get("reviewStale"))
        self.assertNotIn("reviewReason", item)

        _, handler = self.post_review(pid, "accept", "再次采纳")
        self.assertEqual(handler.status, 409)
        self.assertIn("内容已发生变化", handler.body()["error"])

        # 允许回退以清除失效审阅
        _, handler = self.post_review(pid, "revert", "清理失效结果")
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.body()["proposal"]["status"], "pending")
        self.assertEqual(
            self.db.execute("SELECT status FROM proposals WHERE id=?", (pid,)).fetchone()[0],
            "pending",
        )

    def test_accept_and_revert_allow_empty_reason_like_ui(self):
        pid = self.add_proposal()
        _, handler = self.post_review(pid, "accept", "")
        self.assertEqual(handler.status, 200)
        proposal = handler.body()["proposal"]
        self.assertEqual(proposal["status"], "accepted")
        self.assertNotIn("reviewReason", proposal)
        self.assertTrue(proposal["reviewedAt"])

        # 重复空理由采纳仍幂等
        _, handler = self.post_review(pid, "accept", "   ")
        self.assertEqual(handler.status, 200)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM site_review_event WHERE proposal_id=?", (pid,)).fetchone()[0],
            1,
        )

        # 空理由撤回允许且幂等
        _, handler = self.post_review(pid, "revert", "")
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.body()["proposal"]["status"], "pending")
        _, handler = self.post_review(pid, "revert", "")
        self.assertEqual(handler.status, 200)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM site_review_event WHERE proposal_id=?", (pid,)).fetchone()[0],
            2,
        )

        # 驳回仍必须填写理由
        pid2 = self.add_proposal(feature_id="110105", name="朝阳区", dedupe_key="r2")
        _, handler = self.post_review(pid2, "reject", "")
        self.assertEqual(handler.status, 400)
        self.assertIn("不能为空", handler.body()["error"])
        self.assertEqual(
            self.db.execute("SELECT status FROM proposals WHERE id=?", (pid2,)).fetchone()[0],
            "pending",
        )

    def test_geometry_warning_is_explicit_in_overlay(self):
        geometry = json.dumps(
            {
                "type": "Polygon",
                "coordinates": [[[116.0, 39.9], [116.1, 39.9], [116.1, 40.0], [116.0, 39.9]]],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        pid = self.add_proposal(
            field="geometry",
            old_value=None,
            new_value=geometry,
            reason="边界修正",
            source="内部核查",
        )
        _, handler = self.post_review(pid, "accept", "同意叠加显示")
        self.assertEqual(handler.status, 200)
        proposal = handler.body()["proposal"]
        self.assertFalse(proposal["geometryVerified"])
        self.assertIn("拓扑", proposal["geometryWarning"])
        self.assertEqual(proposal["newValue"], geometry)

        _, handler = self.get_reviews("accepted", token=None)
        item = handler.body()["proposals"][0]
        self.assertEqual(item["field"], "geometry")
        self.assertFalse(item["geometryVerified"])
        self.assertIn("拓扑", item["geometryWarning"])
        self.assertEqual(item["newValue"], geometry)

    def test_public_history_filters_sanitizes_geometry_and_revert(self):
        code_id = self.add_proposal(
            feature_id="110101",
            name="东城区",
            field="code",
            old_value="old_code",
            new_value="abc_123",
            source="secret@example.com?token=secret",
            dedupe_key="history-code",
        )
        name_id = self.add_proposal(
            year=2023,
            feature_id="110102",
            name="西城区",
            field="name",
            old_value="原名称",
            new_value="新城区",
            source="民发〔2024〕1号",
            dedupe_key="history-name",
        )
        note_id = self.add_proposal(
            feature_id="110105",
            name="朝阳区",
            field="note",
            old_value="旧备注",
            new_value="新备注",
            source="内部资料",
            dedupe_key="history-note",
        )
        geometry = json.dumps(
            {
                "type": "Polygon",
                "coordinates": [[[116.0, 39.9], [116.1, 39.9], [116.1, 40.0], [116.0, 39.9]]],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        geometry_id = self.add_proposal(
            feature_id="110108",
            name="海淀区",
            field="geometry",
            old_value=None,
            new_value=geometry,
            source="https://www.gov.cn/zhengce/2024",
            dedupe_key="history-geometry",
        )
        pending_id = self.add_proposal(
            feature_id="110106", name="丰台区", dedupe_key="history-pending"
        )
        rejected_id = self.add_proposal(
            feature_id="110107", name="石景山区", dedupe_key="history-rejected"
        )
        stale_id = self.add_proposal(
            feature_id="110109", name="门头沟区", dedupe_key="history-stale"
        )

        for proposal_id in (code_id, name_id, note_id, geometry_id, stale_id):
            self.accept(proposal_id)
        self.assertEqual(self.post_review(rejected_id, "reject", "证据不足")[1].status, 200)
        self.db.execute(
            "UPDATE proposals SET new_value=? WHERE id=?", ("被外部修改", stale_id)
        )
        self.db.commit()

        proposals_before = self.db.execute(
            "SELECT id, status, new_value FROM proposals ORDER BY id"
        ).fetchall()
        events_before = self.db.execute(
            "SELECT event_id, proposal_id, action, prev_status, new_status, reason "
            "FROM site_review_event ORDER BY event_id"
        ).fetchall()

        _, handler = self.get_history()
        self.assertEqual(handler.status, 200)
        body = handler.body()
        self.assertEqual(set(body), {"history", "nextCursor"})
        self.assertIsNone(body["nextCursor"])
        history = body["history"]
        self.assertEqual(
            [item["id"] for item in history],
            [geometry_id, note_id, name_id, code_id],
        )
        self.assertNotIn(pending_id, [item["id"] for item in history])
        self.assertNotIn(rejected_id, [item["id"] for item in history])
        self.assertNotIn(stale_id, [item["id"] for item in history])

        expected_keys = [
            "id",
            "year",
            "level",
            "province",
            "featureId",
            "name",
            "field",
            "oldValue",
            "newValue",
            "source",
            "createdAt",
            "reviewedAt",
        ]
        by_id = {item["id"]: item for item in history}
        code = by_id[code_id]
        self.assertEqual(list(code), expected_keys)
        self.assertEqual(code["oldValue"], "old_code")
        self.assertEqual(code["newValue"], "abc_123")
        self.assertEqual(code["name"], "东城区")
        self.assertIsNone(code["source"])
        self.assertRegex(code["reviewedAt"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

        name = by_id[name_id]
        self.assertEqual(name["oldValue"], "原名称")
        self.assertEqual(name["newValue"], "新城区")
        self.assertEqual(name["source"], "民发〔2024〕1号")

        note = by_id[note_id]
        self.assertIsNone(note["oldValue"])
        self.assertIsNone(note["newValue"])
        self.assertIsNone(note["source"])

        geometry_item = by_id[geometry_id]
        self.assertEqual(geometry_item["field"], "geometry")
        self.assertIsNone(geometry_item["oldValue"])
        self.assertIsNone(geometry_item["newValue"])
        self.assertEqual(geometry_item["status"], "accepted")
        self.assertFalse(geometry_item["geometryVerified"])
        self.assertEqual(
            geometry_item["source"], "https://www.gov.cn/zhengce/2024"
        )

        raw = json.dumps(body, ensure_ascii=False)
        for secret in ("secret@example.com", "内部资料", "旧备注", "新备注",
                       "coordinates", "116.0", TEST_TOKEN):
            self.assertNotIn(secret, raw)

        # 历史读取不修改提案与审核事件。
        proposals_after = self.db.execute(
            "SELECT id, status, new_value FROM proposals ORDER BY id"
        ).fetchall()
        events_after = self.db.execute(
            "SELECT event_id, proposal_id, action, prev_status, new_status, reason "
            "FROM site_review_event ORDER BY event_id"
        ).fetchall()
        self.assertEqual(proposals_after, proposals_before)
        self.assertEqual(events_after, events_before)

        _, handler = self.get_history(year="2023")
        self.assertEqual([item["id"] for item in handler.body()["history"]], [name_id])
        _, handler = self.get_history(featureId="110108")
        self.assertEqual(
            [item["id"] for item in handler.body()["history"]], [geometry_id]
        )
        _, handler = self.get_history(year="2024", featureId="110105")
        self.assertEqual([item["id"] for item in handler.body()["history"]], [note_id])
        _, handler = self.get_history(year="1999")
        self.assertEqual(handler.body(), {"history": [], "nextCursor": None})

        # 撤销后不再公开，但原审核事件保留并追加撤销事件。
        _, handler = self.post_review(code_id, "revert", "撤下历史")
        self.assertEqual(handler.status, 200)
        _, handler = self.get_history(featureId="110101")
        self.assertEqual(handler.body(), {"history": [], "nextCursor": None})
        events = self.db.execute(
            "SELECT event_id, proposal_id, action FROM site_review_event "
            "WHERE proposal_id=? ORDER BY event_id",
            (code_id,),
        ).fetchall()
        self.assertEqual([row[2] for row in events], ["accept", "revert"])
        self.assertEqual(
            [row for row in events_before if row[1] != code_id],
            self.db.execute(
                "SELECT event_id, proposal_id, action, prev_status, new_status, reason "
                "FROM site_review_event WHERE proposal_id<>? ORDER BY event_id",
                (code_id,),
            ).fetchall(),
        )

    def test_history_query_validation_and_auth(self):
        pid = self.add_proposal()
        self.accept(pid)
        leak_id = self.add_proposal(
            feature_id="110111",
            name=TEST_TOKEN,
            field="code",
            old_value=TEST_TOKEN,
            new_value=TEST_TOKEN,
            source=TEST_TOKEN,
            dedupe_key="history-token-leak",
        )
        self.accept(leak_id)

        cases = [
            {"history": "1"},
            {"status": "pending", "history": "1"},
            {"status": "accepted", "history": "0"},
            {"status": "accepted", "history": ["1", "1"]},
            {"status": "accepted", "history": "1", "cursor": "0"},
            {"status": "accepted", "history": "1", "cursor": "01"},
            {"status": "accepted", "history": "1", "cursor": "-1"},
            {"status": "accepted", "history": "1", "cursor": "abc"},
            {"status": "accepted", "history": "1", "cursor": "9007199254740992"},
            {"status": "accepted", "history": "1", "cursor": ["4", "3"]},
            {"status": "accepted", "cursor": "4"},
            {"status": "accepted", "history": "1", "extra": "x"},
        ]
        for query in cases:
            with self.subTest(query=query):
                _, handler = self.request("GET", query=query, token=None)
                self.assertEqual(handler.status, 400)
                self.assertIn("error", handler.body())

        _, handler = self.get_history()
        self.assertEqual(handler.status, 200)
        self.assertNotIn(TEST_TOKEN, json.dumps(handler.body(), ensure_ascii=False))
        _, handler = self.get_history(token=TEST_TOKEN)
        self.assertEqual(handler.status, 200)
        self.assertNotIn(TEST_TOKEN, json.dumps(handler.body(), ensure_ascii=False))
        _, handler = self.get_history(token="wrong-token")
        self.assertEqual(handler.status, 401)
        self.assertNotIn("wrong-token", handler.wfile.getvalue().decode("utf-8"))

        _, handler = self.get_history(cursor=str(pid))
        self.assertEqual(handler.body(), {"history": [], "nextCursor": None})
        self.assertEqual(
            self.db.execute("SELECT status FROM proposals WHERE id=?", (pid,)).fetchone()[0],
            "accepted",
        )

    def test_history_cursor_pagination(self):
        ids = []
        for index in range(5):
            ids.append(
                self.add_proposal(
                    feature_id="11010%d" % index,
                    name="区%d" % index,
                    field="code",
                    old_value="old%d" % index,
                    new_value="new%d" % index,
                    dedupe_key="history-page-%d" % index,
                )
            )
        for proposal_id in ids:
            self.accept(proposal_id)
        pending = self.add_proposal(
            feature_id="110109", name="门头沟区", dedupe_key="history-page-pending"
        )

        with patch.object(review, "HISTORY_PAGE_SIZE", 2):
            _, handler = self.get_history()
            first = handler.body()
            self.assertEqual([item["id"] for item in first["history"]], [ids[4], ids[3]])
            self.assertEqual(first["nextCursor"], ids[3])

            _, handler = self.get_history(cursor=str(first["nextCursor"]))
            second = handler.body()
            self.assertEqual([item["id"] for item in second["history"]], [ids[2], ids[1]])
            self.assertEqual(second["nextCursor"], ids[1])

            _, handler = self.get_history(cursor=str(second["nextCursor"]))
            third = handler.body()
            self.assertEqual([item["id"] for item in third["history"]], [ids[0]])
            self.assertIsNone(third["nextCursor"])

            _, handler = self.get_history(cursor=str(ids[0]))
            self.assertEqual(handler.body(), {"history": [], "nextCursor": None})

            _, handler = self.get_history(cursor=str(pending + 10))
            self.assertEqual(handler.body()["nextCursor"], ids[3])


        missing = self.root / "missing" / "proposals.sqlite"
        with patch.dict(os.environ, {"CTAMAP_PROPOSALS_DB": str(missing)}):
            _, handler = self.get_reviews("accepted", token=None)
            self.assertEqual(handler.status, 200)
            self.assertEqual(handler.body(), {"proposals": []})

            _, handler = self.get_reviews("pending")
            self.assertEqual(handler.status, 200)
            self.assertEqual(handler.body(), {"proposals": []})

            _, handler = self.get_history()
            self.assertEqual(handler.status, 200)
            self.assertEqual(handler.body(), {"history": [], "nextCursor": None})

            _, handler = self.post_review(1, "accept", "同意")
            self.assertEqual(handler.status, 404)
            self.assertIn("提案不存在", handler.body()["error"])
            self.assertFalse(missing.exists())

        empty = self.root / "empty.sqlite"
        sqlite3.connect(str(empty)).close()
        with patch.dict(os.environ, {"CTAMAP_PROPOSALS_DB": str(empty)}):
            _, handler = self.get_reviews("pending")
            self.assertEqual(handler.status, 200)
            self.assertEqual(handler.body(), {"proposals": []})

    def test_filters_and_ordering(self):
        p_old = self.add_proposal(year=2023, feature_id="110108", dedupe_key="a")
        p_new = self.add_proposal(year=2024, feature_id="110105", name="朝阳区", dedupe_key="b")
        p_other = self.add_proposal(year=2024, feature_id="120101", name="和平区", dedupe_key="c")
        self.post_review(p_old, "accept", "通过")
        self.post_review(p_new, "reject", "退回")

        _, handler = self.get_reviews("accepted")
        self.assertEqual([p["id"] for p in handler.body()["proposals"]], [p_old])

        _, handler = self.request(
            "GET", query={"status": "all", "year": ["2024"]}, token=None
        )
        # status=all 非公开，需要口令
        self.assertEqual(handler.status, 401)

        _, handler = self.request("GET", query={"status": "all", "year": "2024"})
        self.assertEqual(handler.status, 200)
        self.assertEqual(
            [p["id"] for p in handler.body()["proposals"]], [p_other, p_new]
        )

        _, handler = self.request(
            "GET", query={"status": "accepted", "year": "2023"}, token=None
        )
        self.assertEqual([p["id"] for p in handler.body()["proposals"]], [p_old])

        _, handler = self.request(
            "GET", query={"status": "accepted", "featureId": "999999"}, token=None
        )
        self.assertEqual(handler.body()["proposals"], [])

        _, handler = self.get_reviews("approved")
        self.assertEqual(handler.status, 400)
        _, handler = self.request("GET", query={"status": ["pending", "accepted"]})
        self.assertEqual(handler.status, 400)
        _, handler = self.request("GET", query={"status": "all", "year": "1800"})
        self.assertEqual(handler.status, 400)
        _, handler = self.request("GET", query={"status": "all", "featureId": "a b"})
        self.assertEqual(handler.status, 400)

    def test_local_and_csrf_guards(self):
        pid = self.add_proposal()
        # 非本机客户端
        _, handler = self.get_reviews("accepted", token=None, client_address=("192.168.1.8", 1234))
        self.assertEqual(handler.status, 403)
        _, handler = self.post_review(pid, "accept", "同意", client_address=("10.0.0.2", 1234))
        self.assertEqual(handler.status, 403)
        # DNS rebinding Host
        _, handler = self.post_review(pid, "accept", "同意", headers={"Host": "evil.example:8912"})
        self.assertEqual(handler.status, 403)
        # 跨站 Origin / Referer / Sec-Fetch-Site
        _, handler = self.post_review(pid, "accept", "同意", headers={"Origin": "http://evil.example"})
        self.assertEqual(handler.status, 403)
        _, handler = self.post_review(pid, "accept", "同意", headers={"Origin": "null"})
        self.assertEqual(handler.status, 403)
        _, handler = self.post_review(pid, "accept", "同意", headers={"Referer": "http://evil.example/x"})
        self.assertEqual(handler.status, 403)
        _, handler = self.post_review(pid, "accept", "同意", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(handler.status, 403)
        self.assertEqual(
            self.db.execute("SELECT status FROM proposals WHERE id=?", (pid,)).fetchone()[0],
            "pending",
        )

        # 同源/无 Origin 的本机请求允许
        _, handler = self.post_review(
            pid,
            "accept",
            "同意",
            headers={"Origin": "http://localhost:8910", "Referer": "http://127.0.0.1:8912/review/"},
        )
        self.assertEqual(handler.status, 200)

    def test_post_body_validation(self):
        pid = self.add_proposal()
        cases = [
            ({"id": pid, "decision": "approve", "reason": "x"}, 400),
            ({"id": pid, "decision": "reject", "reason": ""}, 400),
            ({"id": pid, "decision": "reject", "reason": "   "}, 400),
            ({"id": pid, "decision": "accept", "reason": None}, 400),
            ({"id": pid, "decision": "accept", "reason": "x" * 1001}, 400),
            ({"id": pid, "decision": "accept", "reason": "bad\x01"}, 400),
            ({"id": pid, "decision": "accept"}, 400),
            ({"id": pid, "decision": "accept", "reason": "ok", "extra": 1}, 400),
            ({"id": True, "decision": "accept", "reason": "ok"}, 400),
            ({"id": 0, "decision": "accept", "reason": "ok"}, 400),
            ({"id": "abc", "decision": "accept", "reason": "ok"}, 400),
            ({"id": 999999, "decision": "accept", "reason": "ok"}, 404),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload):
                _, handler = self.request("POST", payload=payload)
                self.assertEqual(handler.status, expected)
                self.assertIn("error", handler.body())

        # 重复 JSON 键必须拒绝
        duplicate_raw = (
            '{"id": %d, "decision": "accept", "reason": "ok", "id": %d}'
            % (pid, pid + 1)
        ).encode("utf-8")
        _, handler = self.request("POST", raw_body=duplicate_raw)
        self.assertEqual(handler.status, 400)
        self.assertIn("error", handler.body())

        _, handler = self.request("POST", raw_body=b"not-json")
        self.assertEqual(handler.status, 400)
        _, handler = self.request("POST", raw_body=b"[]")
        self.assertEqual(handler.status, 400)

        _, handler = self.request(
            "POST",
            payload={"id": pid, "decision": "accept", "reason": "ok"},
            content_type="text/plain",
        )
        self.assertEqual(handler.status, 415)

        raw = json.dumps({"id": pid, "decision": "accept", "reason": "ok"}).encode()
        handler = Handler({"Host": "127.0.0.1:8912", "X-Review-Token": TEST_TOKEN,
                           "Content-Type": "application/json",
                           "Content-Length": str(len(raw))}, raw)
        # 缺少 Content-Length
        handler.headers.pop("Content-Length")
        handler.command = "POST"
        review.handle(handler, "/api/reviews", {})
        self.assertEqual(handler.status, 411)

        # 过大请求体
        _, handler = self.request(
            "POST",
            payload={"id": pid, "decision": "accept", "reason": "x"},
            raw_body=b"x" * (review.MAX_BODY_BYTES + 1),
        )
        self.assertEqual(handler.status, 413)

        self.assertEqual(
            self.db.execute("SELECT status FROM proposals WHERE id=?", (pid,)).fetchone()[0],
            "pending",
        )

    def test_legacy_secret_migrates_and_authenticates(self):
        secret_file = self.root / "review_secret.txt"
        token = secrets.token_urlsafe(32)
        secret_file.write_text(token + "\n", encoding="utf-8")
        env = {key: value for key, value in os.environ.items()
               if key not in review.TOKEN_ENV_VARS}
        env["CTAMAP_REVIEW_SECRET_FILE"] = str(secret_file)
        with patch.dict(os.environ, env, clear=True):
            _, handler = self.get_reviews("pending", token=token)
            self.assertEqual(handler.status, 200)
            record = secret_file.read_text(encoding="utf-8")
            self.assertTrue(record.startswith(review.HASH_PREFIX + "$"))
            self.assertNotIn(token, record)
            self.assertNotIn(token, handler.wfile.getvalue().decode("utf-8"))
            self.assertEqual(review._verify_token({"X-Review-Token": secrets.token_urlsafe(32)})[0], 401)

    def test_hash_mode_history_restores_fields_and_filters_credential_patterns(self):
        token = str(secrets.randbelow(800000) + 200000)
        path = self.root / "history-verifier.txt"
        review._write_password_hash(path, token)
        record = path.read_text(encoding="utf-8").strip()
        normal = self.add_proposal(field="name", old_value="旧城区", new_value="新城区",
                                   source="https://www.gov.cn/example", dedupe_key="normal")
        sensitive = self.add_proposal(name="前缀" + token + "后缀", field="name",
                                      old_value="前缀" + token, new_value="普通名称",
                                      source="https://www.gov.cn/" + token,
                                      province=record, dedupe_key="sensitive")
        code = self.add_proposal(field="code", old_value="110101", new_value="110102",
                                 dedupe_key="code")
        env = {key: value for key, value in os.environ.items() if key not in review.TOKEN_ENV_VARS}
        env["CTAMAP_REVIEW_SECRET_FILE"] = str(path)
        with patch.dict(os.environ, env, clear=True):
            for proposal_id in (normal, sensitive, code):
                _, handler = self.post_review(proposal_id, "accept", "", token=token)
                self.assertEqual(handler.status, 200)
            _, handler = self.get_history()
            body = handler.body()
            self.assertNotIn(token, json.dumps(body, ensure_ascii=False))
            self.assertNotIn(record, json.dumps(body, ensure_ascii=False))
            items = {item["id"]: item for item in body["history"]}
            self.assertEqual(items[normal]["name"], "海淀区")
            self.assertEqual(items[normal]["oldValue"], "旧城区")
            self.assertEqual(items[normal]["newValue"], "新城区")
            self.assertEqual(items[normal]["source"], "https://www.gov.cn/example")
            self.assertIsNone(items[sensitive]["name"])
            self.assertIsNone(items[sensitive]["oldValue"])
            self.assertIsNone(items[sensitive]["source"])
            self.assertIsNone(items[sensitive]["province"])
            self.assertEqual(items[code]["oldValue"], "110101")
            self.assertEqual(items[code]["newValue"], "110102")
            self.assertEqual(items[code]["featureId"], "110108")

    def test_setting_tool_reads_stdin_without_echo(self):
        token = secrets.token_urlsafe(32)
        path = self.root / "configured.txt"
        env = {key: value for key, value in os.environ.items() if key not in review.TOKEN_ENV_VARS}
        env["CTAMAP_REVIEW_SECRET_FILE"] = str(path)
        script = Path(__file__).resolve().parent.parent / "tools" / "set_review_password.py"
        result = subprocess.run([sys.executable, "-B", str(script)], input=token + "\n" + token + "\n",
                                text=True, capture_output=True, env=env, timeout=30)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn(token, result.stdout + result.stderr)
        self.assertTrue(review._matches_hash(token, path.read_text(encoding="utf-8").strip()))

    def test_topology_session_survives_recreation_and_blocks_author(self):
        import topology
        secret_file = self.root / "review_secret.txt"
        with patch.dict(os.environ, {"CTAMAP_REVIEW_SECRET_FILE": str(secret_file)}):
            author, cookie = topology._session(Handler())
            same, replacement = topology._session(Handler({"Cookie": cookie.split(";", 1)[0]}))
            other, _ = topology._session(Handler())
            self.assertEqual(author, same)
            self.assertIsNone(replacement)
            self.assertNotEqual(author, other)
            with patch.object(topology, "_connect") as connect:
                db = connect.return_value
                db.execute.return_value.fetchone.return_value = {"author": author}
                with self.assertRaises(PermissionError):
                    topology._review({"id": 1, "decision": "reject", "reason": "x"}, same)

    def test_throttle_and_salted_hash(self):
        token = secrets.token_urlsafe(32)
        first = review.make_password_hash(token)
        second = review.make_password_hash(token)
        self.assertNotEqual(first, second)
        self.assertTrue(review._matches_hash(token, first))
        for _ in range(5):
            self.assertEqual(review._verify_token({"X-Review-Token": secrets.token_urlsafe(32)})[0], 401)
        self.assertEqual(review._verify_token({"X-Review-Token": TEST_TOKEN})[0], 429)


if __name__ == "__main__":
    unittest.main()
