#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Portable stdlib regression tests for generic_single_copy_entry.py.

No local absolute paths and no real fids/admin rows: all fixtures are tiny
synthetic SQLite files created in temporary directories.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for _import_path in (HERE, ROOT):
    if str(_import_path) not in sys.path:
        sys.path.insert(0, str(_import_path))
import generic_single_copy_entry as g  # noqa: E402

YEAR = 2099
TABLE = f"T{YEAR}_county"
JSON_OLD = json.dumps({
    "approval_doc": "old-doc",
    "snapshot_relation": "research_state_at_snapshot",
    "implementation_date": None,
    "nested": {"keep": 1},
}, ensure_ascii=False)
JSON_NEW = json.dumps({
    "approval_doc": "new-doc",
    "snapshot_relation": "research_state_at_snapshot",
    "implementation_date": None,
    "nested": {"keep": 1},
}, ensure_ascii=False)

BASE_ROWS = [
    {"fid": 101, "地名": "Alpha", "区划码": "900101", "year": str(YEAR), "DOC_REF": "ref-a",
     "曾用名": "Old Alpha", "沿革事件JSON": JSON_OLD, "沿革摘要": "summary-a", "geom": b"GEOM-A"},
    {"fid": 102, "地名": "Beta", "区划码": "900102", "year": str(YEAR), "DOC_REF": "old-ref",
     "曾用名": "Old Beta", "沿革事件JSON": None, "沿革摘要": "summary-b", "geom": b"GEOM-B"},
    {"fid": 103, "地名": "Gamma", "区划码": "900103", "year": str(YEAR), "DOC_REF": "ref-c",
     "曾用名": None, "沿革事件JSON": None, "沿革摘要": "summary-c", "geom": b"GEOM-C"},
    {"fid": 104, "地名": "Protected", "区划码": "900104", "year": str(YEAR), "DOC_REF": "ref-p",
     "曾用名": None, "沿革事件JSON": None, "沿革摘要": "summary-p", "geom": b"GEOM-P"},
]
NON_GEOM = ["fid", "地名", "区划码", "year", "DOC_REF", "曾用名", "沿革事件JSON", "沿革摘要"]


def sha(path: Path) -> str:
    return g.sha256_file(path)


def make_fixture(path: Path) -> None:
    con = sqlite3.connect(str(path))
    con.execute(f'CREATE TABLE "{TABLE}" (fid INTEGER PRIMARY KEY, 地名 TEXT, 区划码 TEXT, year TEXT, '
                'DOC_REF TEXT, 曾用名 TEXT, 沿革事件JSON TEXT, 沿革摘要 TEXT, geom BLOB)')
    con.execute(f'CREATE TABLE "T{YEAR}_prefecture" (fid INTEGER PRIMARY KEY, 地名 TEXT, geom BLOB)')
    con.execute(f'INSERT INTO "T{YEAR}_prefecture" VALUES (?,?,?)', (1, "Synthetic Prefecture", b"PREF-GEOM"))
    for row in BASE_ROWS:
        con.execute(
            f'INSERT INTO "{TABLE}" (' + ",".join(f'"{c}"' for c in NON_GEOM) + ") VALUES (" +
            ",".join("?" for _ in NON_GEOM) + ")",
            [row[c] for c in NON_GEOM],
        )
    con.commit()
    con.close()


def row_non_geom(row: dict) -> dict:
    return {c: row[c] for c in NON_GEOM}


def target(fid: int, new_changes: dict, field_edits: list[dict]) -> dict:
    base = next(r for r in BASE_ROWS if r["fid"] == fid)
    pre = row_non_geom(base)
    post = dict(pre)
    post.update(new_changes)
    return {
        "table": TABLE, "fid": fid, "code": base["区划码"], "name": base["地名"],
        "preimage_full": pre, "postimage_full": post,
        "preimage_digest_sha256": g.canonical_digest(pre),
        "postimage_digest_sha256": g.canonical_digest(post),
        "field_edits": field_edits,
    }


def make_bundle(fixture: Path) -> dict:
    t101 = target(
        101, {"曾用名": None, "沿革事件JSON": JSON_NEW},
        [{"column": "曾用名", "old": "Old Alpha", "new": None},
         {"column": "沿革事件JSON", "json_path": ["approval_doc"], "old": "old-doc", "new": "new-doc"}],
    )
    t102 = target(
        102, {"DOC_REF": "new-ref"},
        [{"column": "DOC_REF", "old": "old-ref", "new": "new-ref"}],
    )
    protected_row = row_non_geom(next(r for r in BASE_ROWS if r["fid"] == 104))
    return {
        "schema": g.SCHEMA_BUNDLE, "year": YEAR, "table": TABLE,
        "profile_scope": "sample",
        "source_pin": {"bytes": fixture.stat().st_size, "sha256": sha(fixture)},
        "independent_verification": {"verdict": "SYNTHETIC_TEST_ONLY", "synthetic_test_only": True},
        "expected_effect": {"changed_rows": 2, "changed_cells": 3, "changed_columns": ["DOC_REF", "曾用名", "沿革事件JSON"]},
        "rules": [
            {"rule_id": "synthetic-rule-a", "targets": [t101]},
            {"rule_id": "synthetic-rule-b", "targets": [t102]},
        ],
        "protected_rows": [{"table": TABLE, "fid": 104, "row_digest_sha256": g.canonical_digest(protected_row)}],
    }


def write_bundle(path: Path, bundle: dict) -> str:
    path.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return sha(path)


def run_cli(args: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        rc = g.main(args)
    text = buf.getvalue().strip()
    try:
        data = json.loads(text) if text else {}
    except Exception:
        data = {"raw": text}
    return rc, data


class GenericEntryTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.work_root = self.td / "work"
        self.work_root.mkdir()
        self.trusted_dir = self.td / "trusted_scheduler"
        self.trusted_dir.mkdir()
        self.fixture = self.td / "fixture.sqlite"
        make_fixture(self.fixture)
        self.bundle = make_bundle(self.fixture)
        self.bundle_path = self.td / "bundle.json"
        self.bundle_sha = write_bundle(self.bundle_path, self.bundle)

    def tearDown(self):
        self._td.cleanup()

    def args(self, cmd: str, output_dir: Path, fixture: Path | None = None, bundle_path: Path | None = None,
             bundle_sha: str | None = None, work_root: Path | None = None, output_name: str = "T2099.sample.sqlite",
             trusted_receipt: Path | None = None, trusted_receipt_sha256: str | None = None,
             trusted_failure_receipt: Path | None = None, trusted_failure_receipt_sha256: str | None = None) -> list[str]:
        fixture = fixture or self.fixture
        bundle_path = bundle_path or self.bundle_path
        bundle_sha = bundle_sha or self.bundle_sha
        work_root = work_root or self.work_root
        a = [cmd, "--rule-bundle", str(bundle_path), "--rule-sha256", bundle_sha,
             "--source", str(fixture), "--profile", "sample"]
        if cmd != "inspect":
            a += ["--work-root", str(work_root), "--output-dir", str(output_dir), "--output-name", output_name]
        if trusted_receipt is not None:
            a += ["--trusted-receipt", str(trusted_receipt), "--trusted-receipt-sha256", trusted_receipt_sha256]
        if trusted_failure_receipt is not None:
            a += ["--trusted-failure-receipt", str(trusted_failure_receipt),
                  "--trusted-failure-receipt-sha256", trusted_failure_receipt_sha256]
        return a

    def apply_ok(self, name: str = "run-ok") -> tuple[Path, dict]:
        out = self.work_root / name
        rc, res = run_cli(self.args("apply", out))
        self.assertEqual(rc, 0, res)
        return out, res

    def trusted_copy(self, src: Path, name: str = "trusted-receipt.json") -> tuple[Path, str]:
        dst = self.trusted_dir / name
        shutil.copy2(src, dst)
        return dst, sha(dst)

    def test_multi_rule_apply_single_copy_json_full_image(self):
        out, res = self.apply_ok()
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["effect"]["changed_rows"], 2)
        self.assertEqual(res["effect"]["changed_cells"], 3)
        self.assertEqual(res["single_copy_performed"], 1)
        self.assertEqual(res["authorization_origin"], "apply")
        self.assertTrue(res["identity_rechecked_before_write"])
        objid = res["object_identity"]
        self.assertGreater(objid["work_root"]["st_dev"], 0)
        self.assertGreater(objid["work_root"]["st_ino"], 0)
        self.assertGreater(objid["output_dir"]["st_ino"], 0)
        self.assertGreater(objid["output_file"]["st_ino"], 0)
        st_now = os.stat(out / "T2099.sample.sqlite")
        self.assertEqual(objid["output_file"]["st_dev"], st_now.st_dev)
        self.assertEqual(objid["output_file"]["st_ino"], st_now.st_ino)
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["T2099.sample.sqlite", "apply-receipt.json"])
        self.assertEqual(sha(self.fixture), self.bundle["source_pin"]["sha256"])
        con = sqlite3.connect(str(out / "T2099.sample.sqlite"))
        r101 = con.execute(f'SELECT "曾用名","沿革事件JSON" FROM "{TABLE}" WHERE fid=101').fetchone()
        r102 = con.execute(f'SELECT "DOC_REF" FROM "{TABLE}" WHERE fid=102').fetchone()
        r104 = con.execute(f'SELECT "DOC_REF","曾用名" FROM "{TABLE}" WHERE fid=104').fetchone()
        con.close()
        self.assertIsNone(r101[0])
        parsed = json.loads(r101[1])
        self.assertEqual(parsed["approval_doc"], "new-doc")
        self.assertEqual(parsed["snapshot_relation"], "research_state_at_snapshot")
        self.assertEqual(parsed["nested"], {"keep": 1})
        self.assertEqual(r102[0], "new-ref")
        self.assertEqual(r104, ("ref-p", None))
        self.assertNotEqual(JSON_NEW, "new-doc")

    def test_json_sibling_tamper_rejected_and_no_output(self):
        bad = json.loads(json.dumps(self.bundle))
        t = bad["rules"][0]["targets"][0]
        obj = json.loads(t["postimage_full"]["沿革事件JSON"])
        obj["nested"]["keep"] = 999
        t["postimage_full"]["沿革事件JSON"] = json.dumps(obj, ensure_ascii=False)
        t["postimage_digest_sha256"] = g.canonical_digest(t["postimage_full"])
        bad_path = self.td / "bad-json.json"
        bad_sha = write_bundle(bad_path, bad)
        out = self.work_root / "run-bad-json"
        rc, res = run_cli(self.args("inspect", out, bundle_path=bad_path, bundle_sha=bad_sha))
        self.assertEqual(rc, 1)
        self.assertEqual(res.get("error_code"), "json_subfield_diff_mismatch", res)
        self.assertFalse(out.exists())

    def test_overlapping_rules_rejected(self):
        bad = json.loads(json.dumps(self.bundle))
        bad["rules"].append({"rule_id": "dup-rule", "targets": json.loads(json.dumps(bad["rules"][0]["targets"]))})
        bad_path = self.td / "overlap.json"
        bad_sha = write_bundle(bad_path, bad)
        out = self.work_root / "run-overlap"
        rc, res = run_cli(self.args("preflight", out, bundle_path=bad_path, bundle_sha=bad_sha))
        self.assertEqual(rc, 1)
        self.assertEqual(res.get("error_code"), "overlapping_targets", res)
        self.assertFalse(out.exists())

    def test_source_pin_and_protected_guard_fail_closed(self):
        bad = json.loads(json.dumps(self.bundle))
        bad["source_pin"]["sha256"] = "0" * 64
        p = self.td / "bad-pin.json"
        s = write_bundle(p, bad)
        rc, res = run_cli(self.args("inspect", self.work_root / "x1", bundle_path=p, bundle_sha=s))
        self.assertEqual(rc, 1)
        self.assertEqual(res.get("error_code"), "source_sha_pin", res)
        bad2 = json.loads(json.dumps(self.bundle))
        bad2["protected_rows"][0]["row_digest_sha256"] = "0" * 64
        p2 = self.td / "bad-protected.json"
        s2 = write_bundle(p2, bad2)
        rc, res = run_cli(self.args("inspect", self.work_root / "x2", bundle_path=p2, bundle_sha=s2))
        self.assertEqual(rc, 1)
        self.assertEqual(res.get("error_code"), "protected_row_changed", res)

    def test_object_identity_unavailable_fail_closed(self):
        fake_st = SimpleNamespace(st_dev=0, st_ino=0, st_mode=stat.S_IFREG | 0o644, st_nlink=1, st_size=1)
        with mock.patch.object(g.os, "stat", return_value=fake_st):
            with self.assertRaises(g.EntryError) as ctx:
                g.stat_object_identity(self.fixture, "output-file", "file")
            self.assertEqual(ctx.exception.code, "object_identity_unavailable")

    def test_output_name_work_root_parent_and_missing_drive_guards(self):
        out = self.work_root / "run-bad-name"
        for bad_name in ("../evil", "sub/name", "Q:evil", "..", "CON.txt", "trail."):
            rc, res = run_cli(self.args("preflight", out, output_name=bad_name))
            self.assertEqual(rc, 1, (bad_name, res))
            self.assertIn(res.get("error_code"), ("output_name_bad", "output_name_reserved"), (bad_name, res))
            self.assertFalse(out.exists())
        rc, res = run_cli(self.args("preflight", out, work_root=Path("relative-work-root")))
        self.assertEqual(rc, 1)
        self.assertEqual(res.get("error_code"), "path_must_be_absolute", res)
        self.assertFalse(out.exists())
        rc, res = run_cli(self.args("preflight", self.work_root / "no-such-parent" / "run"))
        self.assertEqual(rc, 1)
        self.assertEqual(res.get("error_code"), "output_parent_missing", res)
        for good in ("T2099.sample.sqlite", "a_b-c.json"):
            self.assertEqual(g.validate_safe_filename(good), good)
        if os.name == "nt":
            for bad_name in ("Q:evil", "..\\evil", "NUL", "COM1.x", "name "):
                with self.assertRaises(g.EntryError):
                    g.validate_safe_filename(bad_name)
            with self.assertRaises(g.EntryError) as ctx:
                g.validate_absolute_path_text("Q:relative", "work-root")
            self.assertEqual(ctx.exception.code, "drive_relative_path")
            real_exists = os.path.exists
            absolute_probe = str((self.td / "probe").resolve())

            def fake_exists(p):
                drive, _ = os.path.splitdrive(str(p))
                if drive and str(p) == drive + os.sep:
                    return False
                return real_exists(p)

            with mock.patch.object(g.os.path, "exists", side_effect=fake_exists):
                with self.assertRaises(g.EntryError) as ctx2:
                    g.validate_absolute_path_text(absolute_probe, "work-root")
                self.assertEqual(ctx2.exception.code, "drive_missing")

    def test_normal_apply_then_isolated_rollback_positive(self):
        out, res = self.apply_ok("run-normal-rb")
        target_path = out / "T2099.sample.sqlite"
        old_st = os.stat(target_path)
        trusted, trusted_sha = self.trusted_copy(out / "apply-receipt.json")
        rc, rb = run_cli(self.args("rollback", out, trusted_receipt=trusted, trusted_receipt_sha256=trusted_sha))
        self.assertEqual(rc, 0, rb)
        self.assertEqual(rb["status"], "ok")
        self.assertEqual(rb["full_table_compare"]["changed_cells"], 0)
        self.assertEqual(rb["trusted_receipt_sha256"], trusted_sha)
        self.assertTrue((out / "rollback-receipt.json").is_file())
        new_st = os.stat(target_path)
        self.assertEqual((new_st.st_dev, new_st.st_ino), (old_st.st_dev, old_st.st_ino))
        self.assertEqual(sha(self.fixture), self.bundle["source_pin"]["sha256"])
        self.assertNotEqual(res["output"]["sha256"], sha(target_path))
        con = sqlite3.connect(str(target_path))
        r101 = con.execute(f'SELECT "曾用名","沿革事件JSON" FROM "{TABLE}" WHERE fid=101').fetchone()
        con.close()
        self.assertEqual(r101[0], "Old Alpha")
        self.assertEqual(r101[1], JSON_OLD)

    def test_rollback_rejects_untrusted_receipt_and_zero_writes(self):
        out, _ = self.apply_ok("run-rb-untrusted")
        trusted, trusted_sha = self.trusted_copy(out / "apply-receipt.json")
        target = out / "T2099.sample.sqlite"
        orig_sha = sha(target)
        orig_list = sorted(p.name for p in out.iterdir())
        # receipt inside target dir is never trust anchor even with matching raw sha
        rc, res = run_cli(self.args("rollback", out, trusted_receipt=out / "apply-receipt.json",
                                    trusted_receipt_sha256=sha(out / "apply-receipt.json")))
        self.assertEqual(rc, 1)
        self.assertEqual(res.get("error_code"), "trusted_receipt_inside_target_dir", res)
        self.assertEqual(sha(target), orig_sha)
        self.assertEqual(sorted(p.name for p in out.iterdir()), orig_list)
        # trusted path outside but wrong raw pin
        rc, res = run_cli(self.args("rollback", out, trusted_receipt=trusted, trusted_receipt_sha256="0" * 64))
        self.assertEqual(rc, 1)
        self.assertEqual(res.get("error_code"), "trusted_receipt_sha_mismatch", res)
        self.assertEqual(sha(target), orig_sha)
        self.assertEqual(sorted(p.name for p in out.iterdir()), orig_list)
        # trusted file with tampered binding content and recomputed sha
        forged = json.loads(trusted.read_text(encoding="utf-8"))
        forged["output_binding"]["output_sha256"] = "0" * 64
        fp = self.trusted_dir / "forged-receipt.json"
        fp.write_text(json.dumps(forged, ensure_ascii=False), encoding="utf-8")
        rc, res = run_cli(self.args("rollback", out, trusted_receipt=fp, trusted_receipt_sha256=sha(fp)))
        self.assertEqual(rc, 1)
        self.assertIn(res.get("error_code"), ("trusted_receipt_binding_mismatch", "object_raw_pin_mismatch"), res)
        self.assertEqual(sha(target), orig_sha)
        self.assertEqual(sorted(p.name for p in out.iterdir()), orig_list)

    def test_rollback_rejects_replaced_same_path_target_and_hardlink_zero_writes(self):
        out, _ = self.apply_ok("run-rb-replaced")
        target = out / "T2099.sample.sqlite"
        orig_sha = sha(target)
        old_ino = os.stat(target).st_ino
        trusted, trusted_sha = self.trusted_copy(out / "apply-receipt.json")
        # replace target at same path with new file object, identical bytes/sha
        repl = self.td / "replacement.sqlite"
        shutil.copy2(target, repl)
        os.replace(repl, target)
        new_ino = os.stat(target).st_ino
        self.assertNotEqual(new_ino, old_ino)
        self.assertEqual(sha(target), orig_sha)
        before = sorted(p.name for p in out.iterdir())
        rc, res = run_cli(self.args("rollback", out, trusted_receipt=trusted, trusted_receipt_sha256=trusted_sha))
        self.assertEqual(rc, 1)
        self.assertEqual(res.get("error_code"), "object_identity_mismatch", res)
        self.assertEqual(sha(target), orig_sha)
        self.assertEqual(sorted(p.name for p in out.iterdir()), before)
        # fresh apply for hardlink negative
        out2, _ = self.apply_ok("run-rb-hardlink")
        target2 = out2 / "T2099.sample.sqlite"
        trusted2, trusted2_sha = self.trusted_copy(out2 / "apply-receipt.json", "trusted2.json")
        hard = self.td / "shared-hardlink.sqlite"
        os.link(target2, hard)
        before2 = sorted(p.name for p in out2.iterdir())
        rc, res = run_cli(self.args("rollback", out2, trusted_receipt=trusted2, trusted_receipt_sha256=trusted2_sha))
        self.assertEqual(rc, 1)
        self.assertEqual(res.get("error_code"), "shared_hardlink_rejected", res)
        self.assertEqual(sorted(p.name for p in out2.iterdir()), before2)
        os.unlink(hard)

    def test_reverify_finalize_rejects_arbitrary_same_bytes_without_failure_and_zero_writes(self):
        out, _ = self.apply_ok("run-finalize-forged")
        target = out / "T2099.sample.sqlite"
        arbitrary = self.work_root / "arbitrary-postimages"
        arbitrary.mkdir()
        shutil.copy2(target, arbitrary / "T2099.sample.sqlite")
        src_sha = sha(self.fixture)
        before = sorted(p.name for p in arbitrary.iterdir())
        # untrusted "failure" candidate outside target dir (actually an apply receipt, wrong schema)
        trusted_wrong, trusted_wrong_sha = self.trusted_copy(out / "apply-receipt.json", "wrong-failure.json")
        rc, res = run_cli(self.args("reverify", arbitrary, trusted_failure_receipt=trusted_wrong,
                                    trusted_failure_receipt_sha256=trusted_wrong_sha) + ["--finalize"])
        self.assertEqual(rc, 1)
        self.assertEqual(res.get("error_code"), "finalize_requires_real_failure_state", res)
        self.assertEqual(sorted(p.name for p in arbitrary.iterdir()), before)
        self.assertEqual(sha(self.fixture), src_sha)
        self.assertFalse((arbitrary / "apply-receipt.json").exists())

    def test_fault_after_update_rolls_back_and_reverify_pure_read_stdout(self):
        out = self.work_root / "run-fault-update"
        args = self.args("apply", out) + ["--sample-fault-after-update"]
        rc, res = run_cli(args)
        self.assertEqual(rc, 1)
        self.assertEqual(res.get("error_code"), "sample_fault_injected_after_update")
        self.assertTrue((out / "T2099.sample.sqlite").is_file())
        self.assertTrue((out / "failure-receipt.json").is_file())
        self.assertFalse((out / "apply-receipt.json").is_file())
        fr = json.loads((out / "failure-receipt.json").read_text(encoding="utf-8"))
        self.assertFalse(fr["transaction_committed"])
        self.assertIn("object_identity", fr)
        output_sha = sha(out / "T2099.sample.sqlite")
        before = sorted(p.name for p in out.iterdir())
        rc2, rv = run_cli(self.args("reverify", out))
        self.assertEqual(rc2, 0, rv)
        self.assertEqual(rv["state"], "preimage_intact_not_applied")
        self.assertTrue(rv["output_object_unmodified"])
        self.assertFalse(rv["copy_performed"])
        self.assertTrue(rv["reverify_pure_read_stdout_only"])
        self.assertEqual(rv["writes_performed"], [])
        self.assertEqual(sha(out / "T2099.sample.sqlite"), output_sha)
        self.assertEqual(sorted(p.name for p in out.iterdir()), before)

    def test_fault_after_commit_trusted_failure_reverify_finalize_and_rollback(self):
        out = self.work_root / "run-fault-commit"
        args = self.args("apply", out) + ["--sample-fault-after-commit"]
        rc, res = run_cli(args)
        self.assertEqual(rc, 1)
        self.assertEqual(res.get("error_code"), "sample_fault_injected_after_commit")
        self.assertTrue((out / "failure-receipt.json").is_file())
        fr = json.loads((out / "failure-receipt.json").read_text(encoding="utf-8"))
        self.assertTrue(fr["transaction_committed"])
        self.assertIn("object_identity", fr)
        self.assertFalse((out / "apply-receipt.json").is_file())
        output_sha = sha(out / "T2099.sample.sqlite")
        out_before = sorted(p.name for p in out.iterdir())
        # target-dir failure receipt cannot be self-trusted
        rc_bad, res_bad = run_cli(self.args(
            "reverify", out, trusted_failure_receipt=out / "failure-receipt.json",
            trusted_failure_receipt_sha256=sha(out / "failure-receipt.json")) + ["--finalize"])
        self.assertEqual(rc_bad, 1)
        self.assertEqual(res_bad.get("error_code"), "trusted_receipt_inside_target_dir", res_bad)
        self.assertEqual(sorted(p.name for p in out.iterdir()), out_before)
        # scheduler keeps trusted failure receipt outside target dir and pins its raw sha
        trusted_failure, trusted_failure_sha = self.trusted_copy(out / "failure-receipt.json", "failure.json")
        rc2, rv = run_cli(self.args(
            "reverify", out, trusted_failure_receipt=trusted_failure,
            trusted_failure_receipt_sha256=trusted_failure_sha) + ["--finalize"])
        self.assertEqual(rc2, 0, rv)
        self.assertEqual(rv["state"], "postimage_ok")
        self.assertTrue(rv["finalize_authorization_issued"])
        self.assertTrue(rv["reverify_pure_read_stdout_only"])
        self.assertEqual(rv["writes_performed"], [])
        self.assertIn("finalize_authorization", rv)
        auth = rv["finalize_authorization"]
        self.assertEqual(auth["authorization_origin"], "reverify_finalize")
        self.assertTrue(auth["finalize_failure_state_verified"])
        self.assertEqual(auth["authorization_failure_receipt_sha256"], trusted_failure_sha)
        self.assertEqual(auth["object_identity"], fr["object_identity"])
        # reverify/finalize are pure read/stdout only: no new files in target dir
        self.assertEqual(sorted(p.name for p in out.iterdir()), out_before)
        self.assertEqual(sha(out / "T2099.sample.sqlite"), output_sha)
        # scheduler stores finalize authorization outside target dir, pins raw sha for rollback
        finalize_receipt = self.trusted_dir / "finalize-receipt.json"
        finalize_receipt.write_text(json.dumps(auth, ensure_ascii=False), encoding="utf-8")
        finalize_sha = sha(finalize_receipt)
        rc3, rb = run_cli(self.args("rollback", out, trusted_receipt=finalize_receipt,
                                    trusted_receipt_sha256=finalize_sha))
        self.assertEqual(rc3, 0, rb)
        self.assertEqual(rb["status"], "ok")
        self.assertEqual(rb["full_table_compare"]["changed_cells"], 0)
        self.assertEqual(rb["authorization_origin"], "reverify_finalize")
        self.assertEqual(rb["trusted_receipt_sha256"], finalize_sha)
        self.assertTrue((out / "rollback-receipt.json").is_file())
        self.assertEqual(sha(self.fixture), self.bundle["source_pin"]["sha256"])
        con = sqlite3.connect(str(out / "T2099.sample.sqlite"))
        r101 = con.execute(f'SELECT "曾用名","沿革事件JSON" FROM "{TABLE}" WHERE fid=101').fetchone()
        con.close()
        self.assertEqual(r101[0], "Old Alpha")
        self.assertEqual(r101[1], JSON_OLD)

    def test_real_profile_requires_pass_independent_and_window(self):
        out = self.work_root / "run-real-refused"
        args = ["apply", "--rule-bundle", str(self.bundle_path), "--rule-sha256", self.bundle_sha,
                "--source", str(self.fixture), "--profile", "real", "--work-root", str(self.work_root),
                "--output-dir", str(out), "--output-name", "T2099.gpkg"]
        rc, res = run_cli(args)
        self.assertEqual(rc, 1)
        self.assertEqual(res.get("error_code"), "independent_verification_not_pass", res)
        self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
