#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Synthetic positive/negative tests for export_approved.py (QA handoff candidate).

Real migrations are applied from --migrations-dir (default: sibling cloud dir
when this QA file is placed in the repo).  All databases/candidates are created
inside a temporary directory and removed after each test; no real database,
network, or publication path is touched.

Run:
  python -I -B test_export_approved.py --migrations-dir PATH/TO/cloud
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_PARSER = argparse.ArgumentParser(add_help=False)
_PARSER.add_argument(
    "--migrations-dir",
    default=str(Path(__file__).resolve().parents[1] / "cloud"),
)
_KNOWN, _REST = _PARSER.parse_known_args()
MIGRATIONS_DIR = Path(_KNOWN.migrations_dir).resolve()
TOOL_PATH = Path(__file__).resolve().with_name("export_approved.py")

_SPEC = importlib.util.spec_from_file_location("export_approved_under_test", TOOL_PATH)
export_approved = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(export_approved)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_isolated_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    for rel in ("schema.sql", "migrations/009_public_intake.sql",
                "migrations/010_contribution_review.sql"):
        sql_path = MIGRATIONS_DIR / rel
        if not sql_path.is_file():
            con.close()
            raise AssertionError(f"real migration missing: {rel}")
        con.executescript(sql_path.read_text(encoding="utf-8"))
    return con


TARGET = {"year": 1950, "level": "county", "province": "110000", "featureId": "a"}
TOPO_VALUE = {
    "ops": [{"type": "move", "from": [1, 0.5], "to": [1.1, 0.5]}],
    "changes": [{"id": "a", "version": 0, "after": {"type": "Feature", "properties": {"featureId": "a"}}}],
    "neighbors": {"a": ["b"]},
    "versions": {"a": 0, "b": 0},
}
TOPO_BASELINE = {
    "selectedId": "a", "versions": {"a": 0, "b": 0}, "oldVersions": {"a": 0, "b": 0},
    "oldNeighbors": {"a": []}, "baseHash": "1" * 64, "baseSource": "native",
}
ATTR_BASELINE = {
    "oldValue": "旧名", "baseRef": "2" * 64, "identityRef": "3" * 64,
    "baseSource": "native", "basePrecision": "native",
    "baseRootVersion": "4" * 64, "baseActiveVersion": "5" * 64,
}
WIN_PREFIX = "D" + ":" + "\\"
WIN_PATH = WIN_PREFIX + "secret_dir" + "\\" + "note.txt"
WIN_LOCATOR = WIN_PREFIX + "secret_dir" + "\\" + "loc.txt"
SENSITIVE_REASON = (
    f"联系人 person@example.test 电话 13800138000 手机 139-1234-5678 "
    f"username=private_user 路径 {WIN_PATH} token=abc123"
)
SENSITIVE_EVIDENCE = [
    {"title": "公告 person@example.test", "url": "https://example.test/doc?token=abc123#frag",
     "locator": WIN_LOCATOR},
    {"title": "仅标题"},
]


def insert_item(con, item_id, *, kind, field, target, new_value, baseline,
                reason="测试理由", evidence=None, status="pending", version=0,
                origin="editor", new_value_json_raw=None):
    created = "2026-01-01T00:00:00.000Z"
    dedupe = hashlib.sha256(("dedupe:" + item_id).encode()).hexdigest()
    content = hashlib.sha256(("content:" + item_id).encode()).hexdigest()
    new_value_json = (new_value_json_raw if new_value_json_raw is not None
                      else json.dumps(new_value, ensure_ascii=False))
    con.execute(
        """INSERT INTO contribution_items(
            id, kind, origin, subject_id, legacy_intake_id, target_json, field,
            new_value_json, reason, evidence_json, baseline_json, dedupe_key,
            idempotency_key, content_hash, status, version, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (item_id, kind, origin, "a" * 32, None,
         json.dumps(target, ensure_ascii=False), field,
         new_value_json, reason,
         json.dumps(evidence if evidence is not None else [{"title": "测试资料"}], ensure_ascii=False),
         None if baseline is None else json.dumps(baseline, ensure_ascii=False),
         dedupe, None, content, status, version, created, created))


def insert_decision(con, item_id, decision, expected_version, previous, new_status, reason):
    con.execute(
        """INSERT INTO contribution_decisions(
            item_id, actor_role, actor_self, decision, expected_version,
            previous_status, new_status, reason, created_at
        ) VALUES(?,?,?,?,?,?,?,?,?)""",
        (item_id, "admin", 0, decision, expected_version, previous, new_status, reason,
         "2026-01-02T00:00:00.000Z"))


def seed_synthetic(con: sqlite3.Connection) -> None:
    con.execute(
        "INSERT INTO contribution_contacts(subject_id,username,email,email_domain,created_at) "
        "VALUES(?,?,?,?,?)",
        ("a" * 32, "private_user", "person@example.test", "example.test",
         "2026-01-01T00:00:00.000Z"))

    # 1) Valid approved topology item, reviewed once.
    topo_id = "q-11111111-1111-4111-8111-111111111111"
    insert_item(con, topo_id, kind="topology", field=None, target=TARGET,
                new_value=TOPO_VALUE, baseline=TOPO_BASELINE)
    insert_decision(con, topo_id, "approve", 0, "pending", "approved", "审核通过")

    # 2) Valid approved attribute item with redaction probes + query-string URL.
    attr_id = "q-22222222-2222-4222-8222-222222222222"
    insert_item(con, attr_id, kind="attribute", field="name",
                target={**TARGET, "featureId": "b"}, new_value="新名称",
                baseline=ATTR_BASELINE, reason=SENSITIVE_REASON,
                evidence=SENSITIVE_EVIDENCE)
    insert_decision(con, attr_id, "approve", 0, "pending", "approved",
                    "审核人 reviewer@example.test 同意")

    # 3) Valid approved geometry item from real Worker path (kind=geometry, field NULL).
    geo_id = "q-88888888-8888-4888-8888-888888888888"
    insert_item(con, geo_id, kind="geometry", field=None,
                target={**TARGET, "featureId": "geo"},
                new_value={"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]},
                baseline=ATTR_BASELINE)
    insert_decision(con, geo_id, "approve", 0, "pending", "approved", "几何通过")

    # 4) Approved message item (real Worker kind=message, field NULL) -> HOLD.
    msg_id = "q-99999999-9999-4999-8999-999999999999"
    insert_item(con, msg_id, kind="message", field=None,
                target={**TARGET, "featureId": "msg"}, new_value="留言内容",
                baseline=ATTR_BASELINE)
    insert_decision(con, msg_id, "approve", 0, "pending", "approved", "留言通过")

    # 5) Approved item with missing baseline -> HOLD.
    nobase_id = "q-33333333-3333-4333-8333-333333333333"
    insert_item(con, nobase_id, kind="topology", field=None,
                target={**TARGET, "featureId": "c"}, new_value=TOPO_VALUE,
                baseline=None)
    insert_decision(con, nobase_id, "approve", 0, "pending", "approved", "通过")

    # 6) Approved but contested history (approve -> revert -> approve) -> HOLD.
    dispute_id = "q-44444444-4444-4444-8444-444444444444"
    insert_item(con, dispute_id, kind="attribute", field="code",
                target={**TARGET, "featureId": "d"}, new_value="110102",
                baseline=ATTR_BASELINE)
    insert_decision(con, dispute_id, "approve", 0, "pending", "approved", "初审通过")
    insert_decision(con, dispute_id, "revert", 1, "approved", "pending",
                    "复核人 dispute@example.test 退回")
    insert_decision(con, dispute_id, "approve", 2, "pending", "approved", "二次通过")

    # 7) Approved row directly inserted without any matching decision -> HOLD.
    nodec_id = "q-55555555-5555-4555-8555-555555555555"
    insert_item(con, nodec_id, kind="attribute", field="note",
                target={**TARGET, "featureId": "e"}, new_value="新备注",
                baseline=ATTR_BASELINE, status="approved", version=1)

    # 8) Pending and rejected rows must never appear in output.
    insert_item(con, "q-66666666-6666-4666-8666-666666666666", kind="attribute",
                field="name", target={**TARGET, "featureId": "f"},
                new_value="待审不导出", baseline=ATTR_BASELINE)
    insert_item(con, "q-77777777-7777-4777-8777-777777777777", kind="attribute",
                field="name", target={**TARGET, "featureId": "g"},
                new_value="已驳回不导出", baseline=ATTR_BASELINE,
                status="rejected", version=1)
    con.commit()


def run_cli(source: Path, out: Path):
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(TOOL_PATH), "--source", str(source),
         "--out", str(out)],
        capture_output=True, timeout=60)
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    return proc.returncode, stdout, stderr


class ExportApprovedTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="export-approved-test-")
        self.tmp = Path(self._tmp.name)
        self.source = self.tmp / "isolated_source.sqlite"
        con = build_isolated_db(self.source)
        try:
            seed_synthetic(con)
        finally:
            con.close()
        self.source_sha_before = sha256_file(self.source)

    def tearDown(self):
        self._tmp.cleanup()

    def test_preserve_verified_digest_and_redact_free_text(self):
        number = "13800000000"
        digest = "a" + number + "b" * 52
        clean = export_approved._sanitize_value({"baseHash": digest, "note": number})
        self.assertEqual(clean, {"baseHash": digest, "note": "[phone-redacted]"})

    def test_real_migrations_and_positive_negative_export(self):
        # Confirm the real 009 + 010 contracts/triggers exist.
        con = sqlite3.connect(self.source)
        try:
            tables = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("public_intake_proposals", tables)
            cols = {r[1] for r in con.execute("PRAGMA table_info('contribution_items')")}
            self.assertTrue({"status", "version", "baseline_json", "content_hash"} <= cols)
            triggers = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'")}
            self.assertTrue({"contribution_items_status_guard",
                             "contribution_decisions_apply"} <= triggers)
            self.assertEqual(con.execute(
                "SELECT status, version FROM contribution_items WHERE id=?",
                ("q-44444444-4444-4444-8444-444444444444",)).fetchone(), ("approved", 3))
        finally:
            con.close()

        out1 = self.tmp / "candidate-one.json"
        rc, stdout, stderr = run_cli(self.source, out1)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(stderr, "")
        summary = json.loads(stdout.strip())
        self.assertEqual(summary["status"], "exported")
        self.assertFalse(summary["publishable"])
        self.assertFalse(summary["auto_apply"])
        self.assertEqual(summary["approved_items"], 7)
        self.assertEqual(summary["held_items"], 4)
        self.assertTrue({"non_mutation_kind", "missing_baseline", "disputed_history",
                         "decision_missing"} <= set(summary["hold_codes"]))
        self.assertEqual(summary["source_sqlite_sha256"], self.source_sha_before)
        self.assertEqual(summary["candidate_sha256"], sha256_file(out1))

        raw = out1.read_bytes()
        self.assertTrue(raw.endswith(b"\n"))
        self.assertNotIn(b"\r", raw)
        text = raw.decode("utf-8")
        data = json.loads(text)

        # Top-level cannot-be-published / must-be-rechecked contract.
        self.assertEqual(data["schema"], "ctamap.offline-approved-contribution-candidate.v1")
        self.assertEqual(data["purpose"], "OFFLINE_QA_HANDOFF_ONLY")
        self.assertEqual(data["state"], "PENDING_HUMAN_RECHECK")
        self.assertIs(data["publishable"], False)
        self.assertIs(data["auto_apply"], False)
        self.assertIn("不可直接发布", data["warning"])
        self.assertIn("不可自动应用", data["warning"])
        self.assertIs(data["source"]["contact_table_read"], False)
        self.assertEqual(data["source"]["sqlite_sha256"], self.source_sha_before)
        self.assertIn("prelimits", data["source"])

        # Integrity: embedded SHA covers canonical body without integrity block.
        integrity = data.pop("integrity")
        canonical = json.dumps(data, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":")).encode("utf-8")
        self.assertEqual(integrity["payload_sha256"],
                         hashlib.sha256(canonical).hexdigest())
        self.assertEqual(integrity["algorithm"], "sha256")

        items = {item["item_id"]: item for item in data["items"]}
        self.assertEqual(set(items), {
            "q-11111111-1111-4111-8111-111111111111",
            "q-22222222-2222-4222-8222-222222222222",
            "q-88888888-8888-4888-8888-888888888888",
            "q-99999999-9999-4999-8999-999999999999",
            "q-33333333-3333-4333-8333-333333333333",
            "q-44444444-4444-4444-8444-444444444444",
            "q-55555555-5555-4555-8555-555555555555",
        })
        self.assertNotIn("q-66666666-6666-4666-8666-666666666666", text)
        self.assertNotIn("q-77777777-7777-4777-8777-777777777777", text)
        self.assertNotIn("待审不导出", text)
        self.assertNotIn("已驳回不导出", text)

        topo = items["q-11111111-1111-4111-8111-111111111111"]
        self.assertEqual(topo["holds"], [])
        self.assertTrue(topo["decision_matches_source_version"])
        self.assertEqual(topo["source_version"], 1)
        self.assertEqual(len(topo["decisions"]), 1)
        self.assertEqual(topo["baseline"]["baseHash"], "1" * 64)
        self.assertEqual(topo["new_value"]["neighbors"], {"a": ["b"]})
        self.assertTrue(topo["requires_human_recheck"])
        self.assertFalse(topo["publishable"])
        self.assertFalse(topo["auto_apply"])

        attr = items["q-22222222-2222-4222-8222-222222222222"]
        self.assertEqual(attr["holds"], [])
        self.assertEqual(attr["baseline"]["baseRef"], "2" * 64)
        self.assertEqual(attr["evidence"][0]["url"], "https://example.test/doc")
        self.assertIn("[email-redacted]", attr["reason"])
        self.assertIn("[phone-redacted]", attr["reason"])
        self.assertIn("[path-redacted]", attr["reason"])
        self.assertIn("[redacted]", attr["reason"])

        geo = items["q-88888888-8888-4888-8888-888888888888"]
        self.assertEqual(geo["kind"], "geometry")
        self.assertIsNone(geo["field"])
        self.assertEqual(geo["holds"], [])
        msg = items["q-99999999-9999-4999-8999-999999999999"]
        self.assertEqual(msg["kind"], "message")
        self.assertIsNone(msg["field"])
        self.assertIn("non_mutation_kind", msg["holds"])

        missing = items["q-33333333-3333-4333-8333-333333333333"]
        self.assertIn("missing_baseline", missing["holds"])
        self.assertIsNone(missing["baseline"])
        dispute = items["q-44444444-4444-4444-8444-444444444444"]
        self.assertIn("disputed_history", dispute["holds"])
        self.assertEqual(dispute["source_version"], 3)
        self.assertEqual(len(dispute["decisions"]), 3)
        self.assertEqual([d["decision"] for d in dispute["decisions"]],
                         ["approve", "revert", "approve"])
        nodec = items["q-55555555-5555-4555-8555-555555555555"]
        self.assertIn("decision_missing", nodec["holds"])
        self.assertEqual(nodec["decisions"], [])
        self.assertIsNone(nodec["latest_decision_id"])
        self.assertFalse(nodec["decision_matches_source_version"])

        # Strict contact/sensitive/path removal and no absolute path leakage.
        for needle in ("person@example.test", "private_user", "reviewer@example.test",
                       "dispute@example.test", "13800138000", "139-1234-5678",
                       "secret_dir", "token=abc123", "abc123", WIN_PREFIX,
                       "F" + ":" + "/", "C" + ":" + "\\",
                       "isolated_source.sqlite"):
            self.assertNotIn(needle, text)
        self.assertNotIn(str(self.tmp).replace("\\", "/"), text)
        self.assertNotIn(str(self.tmp), text)
        self.assertIn("[email-redacted]", text)
        self.assertIn("[phone-redacted]", text)

        # Source must remain byte-identical after read-only export.
        self.assertEqual(sha256_file(self.source), self.source_sha_before)

        # Deterministic export: same isolated source -> identical candidate bytes.
        out2 = self.tmp / "candidate-two.json"
        rc2, stdout2, stderr2 = run_cli(self.source, out2)
        self.assertEqual(rc2, 0, stderr2)
        self.assertEqual(out2.read_bytes(), raw)
        self.assertEqual(json.loads(stdout2.strip())["candidate_sha256"],
                         summary["candidate_sha256"])

    def test_refuses_overwrite_sidecar_missing_schema_and_parent(self):
        # Existing output is never overwritten.
        existing = self.tmp / "existing.json"
        existing.write_bytes(b"keep-existing")
        rc, stdout, stderr = run_cli(self.source, existing)
        self.assertEqual(rc, 2)
        self.assertEqual(existing.read_bytes(), b"keep-existing")
        self.assertEqual(stdout, "")
        self.assertEqual(json.loads(stderr.strip())["status"], "error")
        self.assertEqual(json.loads(stderr.strip())["code"], "output_exists")

        # A sidecar means the SQLite source is not a standalone isolated file.
        sidecar = Path(str(self.source) + "-wal")
        sidecar.write_bytes(b"")
        try:
            out = self.tmp / "with-sidecar.json"
            rc, stdout, stderr = run_cli(self.source, out)
            self.assertEqual(rc, 2)
            self.assertFalse(out.exists())
            self.assertEqual(json.loads(stderr.strip())["code"], "source_sidecar_present")
        finally:
            sidecar.unlink(missing_ok=True)

        # Missing real schema tables fails closed without creating output.
        bare = self.tmp / "bare.sqlite"
        con = sqlite3.connect(bare)
        con.execute("CREATE TABLE unrelated(x)")
        con.commit()
        con.close()
        out2 = self.tmp / "bare-candidate.json"
        rc, stdout, stderr = run_cli(bare, out2)
        self.assertEqual(rc, 2)
        self.assertFalse(out2.exists())
        self.assertEqual(json.loads(stderr.strip())["code"], "missing_table")

        # Missing output parent fails closed and never creates directories.
        out3 = self.tmp / "no-such-dir" / "candidate.json"
        rc, stdout, stderr = run_cli(self.source, out3)
        self.assertEqual(rc, 2)
        self.assertFalse(out3.exists())
        self.assertEqual(json.loads(stderr.strip())["code"], "output_parent_missing")

        # Internal helper refuses source == output even if output absent.
        with self.assertRaises(export_approved.ExportError) as ctx:
            export_approved.export_candidate(self.source, self.source)
        self.assertIn(ctx.exception.code, {"output_exists", "source_equals_output"})

    def test_conflicting_approved_items_for_same_target_are_held(self):
        db_path = self.tmp / "conflict.sqlite"
        con = build_isolated_db(db_path)
        try:
            target = {**TARGET, "featureId": "z"}
            for item_id, value in (("q-aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "候选甲"),
                                   ("q-bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "候选乙")):
                insert_item(con, item_id, kind="attribute", field="name",
                            target=target, new_value=value, baseline=ATTR_BASELINE)
                insert_decision(con, item_id, "approve", 0, "pending", "approved", "通过")
            con.commit()
        finally:
            con.close()
        out = self.tmp / "conflict-candidate.json"
        rc, stdout, stderr = run_cli(db_path, out)
        self.assertEqual(rc, 0, stderr)
        candidate = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(candidate["summary"]["approved_items"], 2)
        self.assertEqual(candidate["summary"]["held_items"], 2)
        for item in candidate["items"]:
            self.assertIn("multiple_approved_items_for_target", item["holds"])
            self.assertFalse(item["publishable"])
            self.assertFalse(item["auto_apply"])

    def test_rejects_non_finite_oversized_and_too_many_decisions(self):
        # Non-finite JSON number (1e999 -> inf in Python) is rejected.
        bad = self.tmp / "nonfinite.sqlite"
        con = build_isolated_db(bad)
        try:
            insert_item(con, "q-c0c0c0c0-c0c0-4c0c-8c0c-c0c0c0c0c0c0",
                        kind="attribute", field="name",
                        target={**TARGET, "featureId": "nf"},
                        new_value="valid", baseline=ATTR_BASELINE, status="approved", version=1,
                        new_value_json_raw='{"x": 1e999}')
            con.commit()
        finally:
            con.close()
        out = self.tmp / "nonfinite.json"
        rc, stdout, stderr = run_cli(bad, out)
        self.assertEqual(rc, 2)
        self.assertEqual(stdout, "")
        self.assertIn(json.loads(stderr.strip())["code"], {"invalid_json"})
        self.assertFalse(out.exists())

        # Oversized input row is rejected in SQLite before content is selected.
        huge = self.tmp / "huge.sqlite"
        con = build_isolated_db(huge)
        try:
            big_value = "x" * (export_approved.MAX_ITEM_INPUT_BYTES + 100)
            insert_item(con, "q-d0d0d0d0-d0d0-4d0d-8d0d-d0d0d0d0d0d0",
                        kind="attribute", field="name",
                        target={**TARGET, "featureId": "big"},
                        new_value="small", baseline=ATTR_BASELINE, status="approved", version=1,
                        new_value_json_raw=json.dumps(big_value))
            con.commit()
        finally:
            con.close()
        out2 = self.tmp / "huge.json"
        rc, stdout, stderr = run_cli(huge, out2)
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(stderr.strip())["code"], "input_row_too_large")
        self.assertFalse(out2.exists())

        # Decision count limit stops unbounded per-item history.
        many = self.tmp / "manydec.sqlite"
        con = build_isolated_db(many)
        try:
            item_id = "q-e0e0e0e0-e0e0-4e0e-8e0e-e0e0e0e0e0e0"
            insert_item(con, item_id, kind="attribute", field="name",
                        target={**TARGET, "featureId": "many"},
                        new_value="多决策", baseline=ATTR_BASELINE)
            status, version = "pending", 0
            for index in range(export_approved.MAX_DECISIONS_PER_ITEM + 1):
                if index % 2 == 0:
                    insert_decision(con, item_id, "approve", version, status, "approved", "多次")
                    status, version = "approved", version + 1
                else:
                    insert_decision(con, item_id, "revert", version, status, "pending", "多次")
                    status, version = "pending", version + 1
            con.commit()
        finally:
            con.close()
        out3 = self.tmp / "manydec.json"
        rc, stdout, stderr = run_cli(many, out3)
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(stderr.strip())["code"], "too_many_decisions")
        self.assertFalse(out3.exists())

    def test_rejects_symbolic_link_source_and_output(self):
        link = self.tmp / "source-link.sqlite"
        try:
            link.symlink_to(self.source)
        except (OSError, NotImplementedError):
            link = None
        if link is not None:
            out = self.tmp / "link-out.json"
            rc, stdout, stderr = run_cli(link, out)
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(stderr.strip())["code"], "source_symlink")
            self.assertFalse(out.exists())

        out_link = self.tmp / "output-link.json"
        dummy = self.tmp / "dummy-target.json"
        try:
            out_link.symlink_to(dummy)
        except (OSError, NotImplementedError):
            out_link = None
        if out_link is not None:
            rc, stdout, stderr = run_cli(self.source, out_link)
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(stderr.strip())["code"], "output_exists")
            self.assertFalse(dummy.exists())


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]] + _REST, verbosity=2)
