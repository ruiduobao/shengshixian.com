#!/usr/bin/env python3
"""Unit tests for review_cycle.py (local SOP review cadence + append ledger).

Run isolated from any cwd:

  python -I -B -m unittest discover -s <tools/sop_guard>/tests -p "test_review_cycle.py" -v

All fixtures are synthetic under temporary directories (TEMP/TMP/TMPDIR);
tests never write inside the source tree.  Real historical evidence is kept
separate (see the local-only protocol/evidence directories); one test reproduces
the archival shape (null entity_id/round/first_pass/submitted_at) and checks
that nothing is fabricated.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

import review_cycle as rc  # noqa: E402
from sop_guard.issue_board import compute_dedupe_key  # noqa: E402
from sop_guard.system import CandidateSystem  # noqa: E402
from sop_guard.util import canonical_sha256, sha256_bytes, sha256_file  # noqa: E402


def h(tag: str) -> str:
    return sha256_bytes(tag.encode("utf-8"))


def make_member(root, *, year=1998, level="county", feature=None, **ov):
    feature = feature or f"F-{root}-{year}-{level}"
    m = {
        "year": year,
        "level": level,
        "feature_id": feature,
        "entity_id": "E-1",
        "modification_class": "internal_attribute",
        "evidence_class": "source_attribute_error",
        "evidence_strength": "E4_independent_reverification",
        "verdict": "PASS",
        "round": 1,
        "independently_verified": True,
        "review_id": f"IRV-{root}-{year}-{feature}",
        "verified_by": "independent-reviewer",
        "independent_workstation": "WS-independent",
        "verified_at": "2026-12-20T02:51:00+08:00",
        "submitted_at": "2026-12-20T01:51:00+08:00",
        "before_sha": h(f"before|{root}|{year}|{feature}"),
        "after_sha": h(f"after|{root}|{year}|{feature}"),
        "nontarget_sha": h(f"nontarget|{root}|{year}|{feature}"),
        "source_pin_ids": [f"pin:{root}"],
        "application_status": "applied_to_verified_derivative",
        "applied_ref": f"apply/{root}",
        "actual_change_count": 1,
        "review_attempts": 1,
        "review_fail_count": 0,
        "first_pass": True,
    }
    m.update(ov)
    return m


def root_row(root, members, **extra):
    row = {
        "schema": rc.ROOT_SCHEMA,
        "type": "revision_root",
        "revision_root": root,
        "declared_member_count": len(members),
        "members": members,
    }
    row.update(extra)
    return row


def write_history(path, rows):
    p = Path(path)
    data = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows)
    p.write_text(data, encoding="utf-8")
    return sha256_file(p)


def close_artifacts(base, cycle_id, coverage_root_keys, coverage_snapshot_sha256,
                    improvements, *, sop_before="SOP version 1\n", sop_after="SOP version 2\n",
                    tests_run=7, tests_failed=0, test_ok=True,
                    receipt_overrides=None, receipt_id="REV-CLOSE-001"):
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    bf = base / f"sop-before-{cycle_id}.md"
    af = base / f"sop-after-{cycle_id}.md"
    bf.write_text(sop_before, encoding="utf-8")
    af.write_text(sop_after, encoding="utf-8")
    before_sha = sha256_file(bf)
    after_sha = sha256_file(af)
    tf = base / f"test-results-{cycle_id}.json"
    test_obj = {
        "schema": rc.TEST_EVIDENCE_SCHEMA,
        "ok": test_ok,
        "result": "OK" if test_ok else "FAILED",
        "tests_run": tests_run,
        "tests_passed": max(0, tests_run - tests_failed),
        "tests_failed": tests_failed,
        "sop_before_sha256": before_sha,
        "sop_after_sha256": after_sha,
        "command": "python -I -B -m unittest discover -s tests -v",
    }
    tf.write_text(json.dumps(test_obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    test_sha = sha256_file(tf)
    app_file = base / f"sop-application-receipt-{cycle_id}.json"
    app = {
        "schema": rc.SOP_APPLICATION_RECEIPT_SCHEMA,
        "receipt_id": f"APP-{cycle_id}",
        "application_status": "applied_to_verified_derivative",
        "application_ref": f"local-archive://synthetic/{cycle_id}",
        "applied_by": "synthetic-author",
        "applied_at": "2026-01-03T11:00:00+08:00",
        "sop_version": "synthetic-v2",
        "sop_sections": ["2.1"],
        "sop_before_sha256": before_sha, "sop_after_sha256": after_sha,
        "improvements": list(improvements), "test_evidence_sha256": [test_sha],
        "test_improvement_ref": "synthetic-tests/change-1",
    }
    app_file.write_text(json.dumps(app, ensure_ascii=False, indent=2, sort_keys=True) + chr(10), encoding="utf-8")
    app_sha = sha256_file(app_file)
    receipt = {
        "schema": rc.CLOSE_RECEIPT_SCHEMA,
        "receipt_id": receipt_id,
        "verdict": "PASS",
        "independent_review": True,
        "review_method": "independent_review",
        "cycle_id": cycle_id,
        "coverage_root_keys": list(coverage_root_keys),
        "coverage_count": len(coverage_root_keys),
        "coverage_snapshot_sha256": coverage_snapshot_sha256,
        "sop_before_sha256": before_sha,
        "sop_after_sha256": after_sha,
        "improvements": list(improvements),
        "test_evidence_sha256": [test_sha],
        "sop_application_receipt_sha256": app_sha,
        "reviewed_by": "reviewer-a",
        "reviewer_role": "independent-reviewer",
        "reviewer_workstation": "WS-review",
        "author_workstation": "WS-author",
        "reviewed_at": "2026-12-21T04:00:00+08:00",
    }
    if receipt_overrides:
        receipt.update(receipt_overrides)
    rf = base / f"review-receipt-{cycle_id}.json"
    rf.write_text(json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    receipt_sha = sha256_file(rf)
    return {
        "sop_before_file": str(bf), "sop_after_file": str(af),
        "sop_before_sha256": before_sha, "sop_after_sha256": after_sha,
        "test_file": str(tf), "test_sha": test_sha,
        "app_file": str(app_file), "app_sha": app_sha,
        "receipt_file": str(rf), "receipt_sha": receipt_sha,
        "improvements": list(improvements),
        "receipt": receipt, "test_obj": test_obj, "app_obj": app,
    }


def close_kwargs(art, *, test_files=None, test_shas=None, extra=None):
    kw = dict(
        sop_before_file=art["sop_before_file"], sop_after_file=art["sop_after_file"],
        improvements=art["improvements"],
        test_evidence_files=test_files if test_files is not None else [art["test_file"]],
        test_evidence_sha256=test_shas if test_shas is not None else [art["test_sha"]],
        review_receipt_file=art["receipt_file"],
        review_receipt_sha256=art["receipt_sha"],
        sop_application_receipt_file=art["app_file"],
        sop_application_receipt_sha256=art["app_sha"],
    )
    if extra:
        kw.update(extra)
    return kw


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="sopcadence-test-")
        self.base = Path(self._tmp)

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    def hist(self, rows, name="history.jsonl"):
        p = self.base / name
        sha = write_history(p, rows)
        return p, sha

    def status(self, hp, hsha, ledger=None, *, history_pin=None, ledger_pin=None,
               require=("history",), **kw):
        lpin = (sha256_file(ledger) if (ledger is not None and Path(ledger).exists()) else None)
        if ledger_pin is not None:
            lpin = ledger_pin
        return rc.compute_status(
            history=str(hp), history_sha256=hsha if history_pin is None else history_pin,
            ledger=str(ledger) if ledger is not None else None,
            ledger_sha256=lpin, require=require, **kw,
        )

    def roots(self, start, end, prefix="R"):
        rows = []
        for i in range(start, end):
            root = f"{prefix}-{i:03d}"
            rows.append(root_row(root, [make_member(root)]))
        return rows


class TestBoundariesAndKeys(Base):
    def test_29_30_31_60_61_boundaries_real_files(self):
        hp = self.base / "history.jsonl"
        ledger = self.base / "ledger.jsonl"
        rows = self.roots(1, 30)  # 29 roots
        hsha = write_history(hp, rows)
        st = self.status(hp, hsha, ledger)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["verified_root_count"], 29)
        self.assertEqual(st["cycles"]["cycles_due"], 0)
        self.assertEqual(st["cycles"]["boundaries_reached"], 0)
        self.assertEqual(st["cycles"]["next_boundary_at_verified_count"], 30)
        self.assertEqual(st["pending_review_root_count"], 29)

        rows += self.roots(30, 31)  # 30 roots
        hsha = write_history(hp, rows)
        st = self.status(hp, hsha, ledger)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["cycles"]["cycles_due"], 1)
        self.assertEqual(st["cycles"]["boundaries_reached"], 1)
        self.assertEqual(st["pending_review_root_count"], 30)
        self.assertEqual(st["cycles"]["carry_over_from_previous_boundary"], 0)

        opened = rc.open_cycle(str(ledger), history=str(hp), history_sha256=hsha,
                               ledger_sha256=None, require=("history",), cadence=30,
                               cycle_id="CYCLE-TEST-001")
        self.assertEqual(opened["coverage_count"], 30)
        lsha = sha256_file(ledger)
        self.assertEqual(opened["ledger_sha256_after"], lsha)
        st = self.status(hp, hsha, ledger)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["cycles"]["open_cycles"], ["CYCLE-TEST-001"])
        self.assertEqual(st["reviewed_coverage"]["covered_count"], 0)

        # closing with fake self-reported strings and no files must fail
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger), cycle_id="CYCLE-TEST-001",
                           sop_before_file=str(self.base / "missing-before.md"),
                           sop_after_file=str(self.base / "missing-after.md"),
                           improvements=["x"], test_evidence_files=[],
                           review_receipt_file=str(self.base / "missing.json"),
                           review_receipt_sha256=h("fake-receipt"),
                           history=str(hp), history_sha256=hsha, ledger_sha256=lsha,
                           require=("history",))
        self.assertEqual(cm.exception.code, "SOP_BEFORE_FILE_MISSING")
        self.assertEqual(sha256_file(ledger), lsha)

        art = close_artifacts(self.base / "close-1", "CYCLE-TEST-001",
                              opened["coverage_root_keys"], opened["coverage_snapshot_sha256"],
                              ["add concrete checklist item X to SOP 2.1"])
        closed = rc.close_cycle(
            str(ledger), cycle_id="CYCLE-TEST-001", history=str(hp), history_sha256=hsha,
            ledger_sha256=lsha, require=("history",), **close_kwargs(art))
        lsha = closed["ledger_sha256_after"]
        self.assertEqual(lsha, sha256_file(ledger))
        st = self.status(hp, hsha, ledger)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["reviewed_coverage"]["covered_count"], 30)
        self.assertEqual(st["verified_root_count"], 30)
        self.assertEqual(st["pending_review_root_count"], 0)
        self.assertEqual(st["cycles"]["cycles_completed"], 1)
        self.assertEqual(st["cycles"]["next_boundary_at_verified_count"], 60)

        # append 31st root: old coverage must remain valid, no reset
        rows += self.roots(31, 32)
        hsha = write_history(hp, rows)
        st = self.status(hp, hsha, ledger)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["reviewed_coverage"]["covered_count"], 30)
        self.assertTrue(st["reviewed_coverage"]["valid"])
        self.assertFalse(st["reviewed_coverage"]["stale_cycles"])
        self.assertEqual(st["verified_root_count"], 31)
        self.assertEqual(st["pending_review_root_count"], 1)
        self.assertEqual(st["cycles"]["carry_over_from_previous_boundary"], 1)
        self.assertEqual(st["cycles"]["cycles_due"], 0)
        self.assertEqual(st["cycles"]["next_boundary_at_verified_count"], 60)

        # grow to 60 -> second group of 30 due
        rows += self.roots(32, 61)
        hsha = write_history(hp, rows)
        st = self.status(hp, hsha, ledger)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["verified_root_count"], 60)
        self.assertEqual(st["pending_review_root_count"], 30)
        self.assertEqual(st["cycles"]["cycles_due"], 1)
        self.assertEqual(st["cycles"]["boundaries_reached"], 2)

        opened2 = rc.open_cycle(str(ledger), history=str(hp), history_sha256=hsha,
                                ledger_sha256=lsha, require=("history",), cadence=30,
                                cycle_id="CYCLE-TEST-002")
        self.assertEqual(opened2["coverage_count"], 30)
        self.assertFalse(set(opened2["coverage_root_keys"]) & set(opened["coverage_root_keys"]))
        lsha = sha256_file(ledger)
        art2 = close_artifacts(self.base / "close-2", "CYCLE-TEST-002",
                               opened2["coverage_root_keys"], opened2["coverage_snapshot_sha256"],
                               ["add second concrete checklist item Y to SOP 2.2"],
                               sop_before="SOP version 2\n", sop_after="SOP version 3\n")
        closed2 = rc.close_cycle(
            str(ledger), cycle_id="CYCLE-TEST-002", history=str(hp), history_sha256=hsha,
            ledger_sha256=lsha, require=("history",), **close_kwargs(art2))
        lsha = closed2["ledger_sha256_after"]
        st = self.status(hp, hsha, ledger)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["reviewed_coverage"]["covered_count"], 60)
        self.assertEqual(st["pending_review_root_count"], 0)
        self.assertEqual(st["cycles"]["cycles_completed"], 2)
        self.assertEqual(st["cycles"]["next_boundary_at_verified_count"], 90)

        # append 61st root -> carry-over 1, old two cycles still valid
        rows += self.roots(61, 62)
        hsha = write_history(hp, rows)
        st = self.status(hp, hsha, ledger)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["verified_root_count"], 61)
        self.assertEqual(st["reviewed_coverage"]["covered_count"], 60)
        self.assertEqual(st["pending_review_root_count"], 1)
        self.assertEqual(st["cycles"]["carry_over_from_previous_boundary"], 1)
        self.assertEqual(st["cycles"]["cycles_due"], 0)
        self.assertEqual(st["cycles"]["boundaries_reached"], 2)
        self.assertEqual(st["cycles"]["next_boundary_at_verified_count"], 90)
        self.assertEqual(len(st["ledger_cycles"]), 2)
        self.assertTrue(all(c["coverage_valid"] for c in st["ledger_cycles"]))

    def test_single_root_multi_target_counts_one(self):
        root = "R-multi-target"
        members = [
            make_member(root, year=1998, level="county", feature="F-1", review_id="IRV-M1"),
            make_member(root, year=1999, level="prefecture", feature="F-2", review_id="IRV-M2"),
            make_member(root, year=1998, level="county", feature="F-3", review_id="IRV-M3"),
        ]
        hp, hsha = self.hist([root_row(root, members)])
        st = self.status(hp, hsha)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["verified_root_count"], 1)
        self.assertEqual(st["actual_change_scale"]["verified_member_count"], 3)
        self.assertEqual(st["actual_change_scale"]["target_count"], 3)
        self.assertEqual(st["actual_change_scale"]["multi_target_roots"], 1)
        ev = st["root_events"][0]
        self.assertEqual(ev["state"], "verified")
        self.assertEqual(ev["member_count"], 3)
        self.assertEqual(ev["actual_change_count"], 3)
        self.assertEqual(ev["batch_count"], 3)

    def test_incomplete_group_and_expected_members_count_zero(self):
        root = "R-incomplete"
        m1 = make_member(root, feature="F-1", review_id="IRV-I1")
        hp, hsha = self.hist([root_row(root, [m1], declared_member_count=2)])
        st = self.status(hp, hsha)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["verified_root_count"], 0)
        self.assertEqual(st["root_events"][0]["excluded_reason"], "MEMBERS_INCOMPLETE")
        exp = [
            {"year": m1["year"], "level": m1["level"], "feature_id": m1["feature_id"],
             "modification_class": m1["modification_class"]},
            {"year": 1999, "level": "county", "feature_id": "F-2",
             "modification_class": "internal_attribute"},
        ]
        hp, hsha = self.hist([root_row(root, [m1], declared_member_count=2, expected_members=exp)], "h2.jsonl")
        st = self.status(hp, hsha)
        self.assertEqual(st["verified_root_count"], 0)
        self.assertEqual(st["root_events"][0]["excluded_reason"], "MEMBERS_INCOMPLETE")

    def test_dual_root_keys_normalize_and_mismatch_rejected(self):
        root = "R-key-unify"
        raw_sha = sha256_bytes(root.encode("utf-8"))
        m1 = make_member(root, feature="F-1", review_id="IRV-K1")
        m2 = make_member(root, feature="F-1", review_id="IRV-K1")
        row1 = root_row(root, [m1])
        row2 = {
            "schema": rc.MEMBER_SCHEMA, "revision_root_sha256": raw_sha,
            "declared_member_count": 1,
        }
        row2.update({k: m2[k] for k in m2})
        row3 = dict(root_row(root, [m2]))
        row3["revision_root_sha256"] = raw_sha
        hp, hsha = self.hist([row1, row2])
        st = self.status(hp, hsha)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["verified_root_count"], 1)
        hp, hsha = self.hist([row1, row2, row3], "h2.jsonl")
        st = self.status(hp, hsha)
        self.assertEqual(st["verified_root_count"], 1)
        bad = dict(root_row("R-other", [make_member("R-key-unify", feature="F-1", review_id="IRV-K1")]))
        bad["revision_root"] = "R-key-unify"
        bad["revision_root_sha256"] = sha256_bytes(b"different-root")
        hp, hsha = self.hist([bad], "h3.jsonl")
        st = self.status(hp, hsha)
        self.assertFalse(st["ok"])
        self.assertEqual(st["verified_root_count"], 0)
        self.assertIn("REVISION_ROOT_KEY_INCONSISTENT", [e["code"] for e in st["errors"]])

    def test_archive_null_fields_not_fabricated_and_metrics_unavailable(self):
        root = "R-archive-null"
        m = make_member(root, feature="annual-stable-feature-id")
        m["entity_id"] = None
        m["round"] = None
        m["first_pass"] = None
        m["submitted_at"] = None
        for k in ("review_attempts", "review_fail_count", "first_pass"):
            m.pop(k, None)
        hp, hsha = self.hist([root_row(root, [m])])
        st = self.status(hp, hsha)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["verified_root_count"], 1)
        ev = st["root_events"][0]
        self.assertIsNone(ev["first_pass"])
        self.assertIsNone(ev["duration_seconds"])
        self.assertIsNone(ev["submitted_at"])
        tr = ev["trace"][0]
        self.assertIsNone(tr["entity_id"])
        self.assertIsNone(tr["round"])
        self.assertEqual(st["metrics"]["first_pass_rate"]["rate"], None)
        self.assertEqual(st["metrics"]["first_pass_rate"]["status"], "unavailable")
        self.assertEqual(st["metrics"]["first_pass_rate"]["samples"], 0)
        self.assertEqual(st["metrics"]["first_pass_rate"]["roots_without_first_pass"], 1)
        self.assertEqual(st["metrics"]["first_pass_rate"]["total_verified_roots"], 1)
        self.assertEqual(st["metrics"]["root_durations_seconds"]["median"], None)
        self.assertEqual(st["metrics"]["root_durations_seconds"]["status"], "unavailable")
        self.assertEqual(st["metrics"]["root_durations_seconds"]["roots_without_duration"], 1)
        self.assertEqual(st["metrics"]["rework_reasons"]["status"], "unavailable")
        self.assertEqual(st["metrics"]["missed_check_reasons"]["status"], "unavailable")
        bad = make_member("R-bad-id", feature="F-x")
        bad["feature_id"] = None
        hp, hsha = self.hist([root_row("R-bad-id", [bad])], "h2.jsonl")
        st = self.status(hp, hsha)
        self.assertEqual(st["verified_root_count"], 0)

    def test_metrics_available_when_real_data_present(self):
        root = "R-metrics"
        m = make_member(root, actual_change_count=4,
                        submitted_at="2026-12-20T01:00:00+08:00",
                        verified_at="2026-12-20T03:00:00+08:00",
                        first_pass=False, review_attempts=2, review_fail_count=1,
                        rework_reasons=["evidence not reproducible"],
                        missed_check_reasons=["nontarget not checked"])
        # explicit recorded first result (counts alone do not reveal order)
        hp, hsha = self.hist([root_row(root, [m])], "hm.jsonl")
        st = self.status(hp, hsha)
        self.assertTrue(st["ok"], st["errors"])
        ev = st["root_events"][0]
        self.assertEqual(ev["duration_seconds"], 7200.0)
        self.assertIs(ev["first_pass"], False)
        self.assertEqual(st["metrics"]["root_durations_seconds"]["median"], 7200.0)
        self.assertEqual(st["metrics"]["root_durations_seconds"]["p90"], 7200.0)
        self.assertEqual(st["metrics"]["first_pass_rate"]["samples"], 1)
        self.assertEqual(st["metrics"]["first_pass_rate"]["passed"], 0)
        self.assertEqual(st["metrics"]["first_pass_rate"]["rate"], 0.0)
        self.assertEqual(st["metrics"]["rework_reasons"]["items"],
                         [{"reason": "evidence not reproducible", "count": 1}])
        self.assertEqual(st["metrics"]["missed_check_reasons"]["items"],
                         [{"reason": "nontarget not checked", "count": 1}])
        self.assertEqual(st["metrics"]["affected_scope"]["actual_change_count_total"], 4)


class TestExclusionsAndTamper(Base):
    def test_exclusion_reasons_and_alerts(self):
        rows = [
            root_row("R-good", [make_member("R-good")]),
            root_row("R-demo", [make_member("R-demo", origin="demo")]),
            root_row("R-sim", [make_member("R-sim", simulated=True)]),
            root_row("R-obs", [make_member("R-obs", origin="observation")]),
            root_row("R-unverified", [make_member("R-unverified", independently_verified=False)]),
            root_row("R-stale", [make_member("R-stale", stale=True)]),
            root_row("R-rollback", [make_member("R-rollback", rolled_back=True, rollback_ref="RB-1")]),
            root_row("R-fail", [make_member("R-fail", verdict="FAIL", review_fail_count=1)]),
            root_row("R-candidate", [make_member("R-candidate", application_status="candidate",
                                                 applied_ref=None, actual_change_count=0)]),
            root_row("R-e2", [make_member("R-e2", evidence_strength="E2_single_authoritative_source")]),
            root_row("R-nondata", [make_member("R-nondata", data_task=False)]),
            root_row("R-observation-class", [make_member("R-observation-class", evidence_class="display_only")]),
        ]
        hp, hsha = self.hist(rows, "he.jsonl")
        st = self.status(hp, hsha)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["verified_root_count"], 1)
        reasons = {e["revision_root_alias"]: e["excluded_reason"]
                   for e in st["root_events"] if e["state"] == "excluded"}
        self.assertEqual(reasons["R-demo"], "DEMO_OR_SIMULATED")
        self.assertEqual(reasons["R-sim"], "DEMO_OR_SIMULATED")
        self.assertEqual(reasons["R-obs"], "OBSERVATION_OR_DISPLAY_ONLY")
        self.assertEqual(reasons["R-unverified"], "MEMBER_NOT_VERIFIED")
        self.assertEqual(reasons["R-stale"], "STALE_PASS")
        self.assertEqual(reasons["R-rollback"], "ROLLED_BACK")
        self.assertEqual(reasons["R-fail"], "LATER_FAIL")
        self.assertEqual(reasons["R-candidate"], "NOT_APPLIED_OR_CANDIDATE_ONLY")
        self.assertEqual(reasons["R-e2"], "EVIDENCE_STRENGTH_NOT_INDEPENDENT")
        self.assertEqual(reasons["R-nondata"], "NON_DATA_TASK")
        self.assertEqual(reasons["R-observation-class"], "OBSERVATION_OR_DISPLAY_ONLY")
        alert_kinds = {(a.get("kind"), a.get("revision_root")) for a in st["alerts"]}
        self.assertIn(("rollback", "sha256:" + sha256_bytes(b"R-rollback")), alert_kinds)
        self.assertIn(("later_fail", "sha256:" + sha256_bytes(b"R-fail")), alert_kinds)

    def test_forged_status_and_tampered_ledger_rejected(self):
        hp, hsha = self.hist(self.roots(1, 31))
        ledger = self.base / "ledger.jsonl"
        rc.open_cycle(str(ledger), history=str(hp), history_sha256=hsha,
                      require=("history",), cycle_id="CYCLE-TAMPER-1")
        lsha = sha256_file(ledger)
        st = rc.compute_status(history=str(hp), history_sha256=hsha, ledger=str(ledger),
                               ledger_sha256=None, require=("history",))
        self.assertFalse(st["ok"])
        self.assertIn("LEDGER_UNPINNED", [e["code"] for e in st["errors"]])
        self.assertEqual(st["reviewed_coverage"]["covered_count"], 0)
        raw = ledger.read_bytes()
        ledger.write_bytes(raw.replace(b"CYCLE-TAMPER-1", b"CYCLE-TAMPER-X", 1))
        st = rc.compute_status(history=str(hp), history_sha256=hsha, ledger=str(ledger),
                               ledger_sha256=lsha, require=("history",))
        self.assertFalse(st["ok"])
        self.assertIn("LEDGER_SHA256_MISMATCH", [e["code"] for e in st["errors"]])
        self.assertEqual(st["reviewed_coverage"]["covered_count"], 0)
        ledger.write_bytes(raw)
        hp.write_text(hp.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        st = self.status(hp, hsha, ledger)
        self.assertFalse(st["ok"])
        self.assertIn("HISTORY_SHA256_MISMATCH", [e["code"] for e in st["errors"]])
        forged = self.base / "forged-status.jsonl"
        forged.write_text(json.dumps({"ok": True, "verified_root_count": 999}) + "\n", encoding="utf-8")
        st = rc.compute_status(history=str(forged), history_sha256=sha256_file(forged),
                               require=("history",))
        self.assertFalse(st["ok"])
        self.assertEqual(st["verified_root_count"], 0)

    def test_missing_inputs_not_complete(self):
        st = rc.compute_status(history=str(self.base / "nope.jsonl"),
                               history_sha256=h("x"), require=("history", "evidence"))
        self.assertFalse(st["ok"])
        self.assertFalse(st["complete"])
        self.assertIn("history:missing", st["missing_inputs"])
        hp, hsha = self.hist(self.roots(1, 2))
        st = rc.compute_status(history=str(hp), history_sha256=None, require=("history",))
        self.assertFalse(st["ok"])
        self.assertIn("HISTORY_UNPINNED", [e["code"] for e in st["errors"]])


class TestCoverageCrossBatch(Base):
    def _two_closed_cycles(self):
        hp = self.base / "history.jsonl"
        ledger = self.base / "ledger.jsonl"
        rows = self.roots(1, 61)
        hsha = write_history(hp, rows)
        op1 = rc.open_cycle(str(ledger), history=str(hp), history_sha256=hsha,
                            require=("history",), cycle_id="CYCLE-C01")
        lsha = sha256_file(ledger)
        art1 = close_artifacts(self.base / "c1", "CYCLE-C01", op1["coverage_root_keys"],
                               op1["coverage_snapshot_sha256"], ["improve SOP A"])
        rc.close_cycle(str(ledger), cycle_id="CYCLE-C01", history=str(hp), history_sha256=hsha,
                       ledger_sha256=lsha, require=("history",), **close_kwargs(art1))
        lsha = sha256_file(ledger)
        op2 = rc.open_cycle(str(ledger), history=str(hp), history_sha256=hsha,
                            ledger_sha256=lsha, require=("history",), cycle_id="CYCLE-C02")
        lsha = sha256_file(ledger)
        art2 = close_artifacts(self.base / "c2", "CYCLE-C02", op2["coverage_root_keys"],
                               op2["coverage_snapshot_sha256"], ["improve SOP B"],
                               sop_before="SOP version 2\n", sop_after="SOP version 3\n")
        rc.close_cycle(str(ledger), cycle_id="CYCLE-C02", history=str(hp), history_sha256=hsha,
                       ledger_sha256=lsha, require=("history",), **close_kwargs(art2))
        return hp, rows, ledger, hsha, op1, op2

    def test_replay_identical_rows_keeps_coverage_valid(self):
        hp, rows, ledger, hsha, op1, op2 = self._two_closed_cycles()
        rows2 = rows + [json.loads(json.dumps(rows[0]))]
        hsha2 = write_history(hp, rows2)
        st = self.status(hp, hsha2, ledger)
        self.assertTrue(st["ok"], st["errors"])
        self.assertTrue(st["reviewed_coverage"]["valid"])
        self.assertEqual(st["reviewed_coverage"]["covered_count"], 60)
        self.assertFalse(st["reviewed_coverage"]["stale_cycles"])
        self.assertEqual(st["verified_root_count"], 60)

    def test_rollback_inside_one_cycle_alerts_and_other_cycle_not_zeroed(self):
        hp, rows, ledger, hsha, op1, op2 = self._two_closed_cycles()
        c1_first = op1["coverage_root_keys"][0]
        c2_roots = set(op2["coverage_root_keys"])
        c1_roots = set(op1["coverage_root_keys"])
        new_rows = []
        changed_idx = None
        for i, r in enumerate(rows):
            if "sha256:" + sha256_bytes(r["revision_root"].encode("utf-8")) == c1_first:
                changed_idx = i
                rr = json.loads(json.dumps(r))
                rr["rolled_back"] = True
                rr["rollback_ref"] = "RB-REAL-1"
                new_rows.append(rr)
            else:
                new_rows.append(r)
        self.assertIsNotNone(changed_idx)
        hsha2 = write_history(hp, new_rows)
        st = self.status(hp, hsha2, ledger)
        self.assertFalse(st["ok"])
        self.assertFalse(st["complete"])
        self.assertFalse(st["reviewed_coverage"]["valid"])
        self.assertIn("CYCLE-C01", st["reviewed_coverage"]["stale_cycles"])
        self.assertNotIn("CYCLE-C02", st["reviewed_coverage"]["stale_cycles"])
        self.assertEqual(set(st["reviewed_coverage"]["covered_root_keys"]), c2_roots)
        self.assertFalse(c2_roots & c1_roots)
        self.assertEqual(st["reviewed_coverage"]["covered_count"], 30)
        codes = [e["code"] for e in st["errors"]]
        self.assertIn("LEDGER_COVERAGE_ROOT_CHANGED", codes)
        alert_codes = [a["code"] for a in st["alerts"]]
        self.assertIn("COVERAGE_INVALIDATED_OR_ROLLED_BACK", alert_codes)
        self.assertIn("SEVERE_REWORK_OR_ROLLBACK", alert_codes)

    def test_member_evidence_change_and_deletion_inside_coverage_detected(self):
        hp, rows, ledger, hsha, op1, op2 = self._two_closed_cycles()
        c1_first = op1["coverage_root_keys"][0]
        new_rows = []
        for r in rows:
            if "sha256:" + sha256_bytes(r["revision_root"].encode("utf-8")) == c1_first:
                rr = json.loads(json.dumps(r))
                rr["members"][0]["before_sha"] = h("tampered-before")
                new_rows.append(rr)
            else:
                new_rows.append(r)
        hsha2 = write_history(hp, new_rows)
        st = self.status(hp, hsha2, ledger)
        self.assertFalse(st["ok"])
        self.assertEqual(st["reviewed_coverage"]["stale_cycles"], ["CYCLE-C01"])
        self.assertEqual(set(st["reviewed_coverage"]["covered_root_keys"]),
                         set(op2["coverage_root_keys"]))
        del_target = op2["coverage_root_keys"][0]
        rows3 = [r for r in rows
                 if "sha256:" + sha256_bytes(r["revision_root"].encode("utf-8")) != del_target]
        hsha3 = write_history(hp, rows3)
        st = self.status(hp, hsha3, ledger)
        self.assertFalse(st["ok"])
        self.assertEqual(st["reviewed_coverage"]["stale_cycles"], ["CYCLE-C02"])
        self.assertEqual(set(st["reviewed_coverage"]["covered_root_keys"]),
                         set(op1["coverage_root_keys"]))

    def test_close_after_unrelated_append_not_blocked_by_full_input_digest(self):
        hp = self.base / "h.jsonl"
        ledger = self.base / "l.jsonl"
        rows = self.roots(1, 31)
        hsha = write_history(hp, rows)
        op = rc.open_cycle(str(ledger), history=str(hp), history_sha256=hsha,
                           require=("history",), cycle_id="CYCLE-APPEND-1")
        lsha = sha256_file(ledger)
        rows += self.roots(31, 32)
        hsha2 = write_history(hp, rows)
        art = close_artifacts(self.base / "ca", "CYCLE-APPEND-1", op["coverage_root_keys"],
                              op["coverage_snapshot_sha256"], ["improve SOP append test"])
        rc.close_cycle(str(ledger), cycle_id="CYCLE-APPEND-1", history=str(hp),
                       history_sha256=hsha2, ledger_sha256=lsha,
                       require=("history",), **close_kwargs(art))
        st = self.status(hp, hsha2, ledger)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["reviewed_coverage"]["covered_count"], 30)
        self.assertEqual(st["pending_review_root_count"], 1)
        self.assertEqual(st["verified_root_count"], 31)


class TestCloseVerification(Base):
    def _open30(self):
        hp = self.base / "h.jsonl"
        ledger = self.base / "l.jsonl"
        hsha = write_history(hp, self.roots(1, 31))
        op = rc.open_cycle(str(ledger), history=str(hp), history_sha256=hsha,
                           require=("history",), cycle_id="CYCLE-CLOSE-1")
        lsha = sha256_file(ledger)
        return hp, hsha, ledger, lsha, op

    def test_close_requires_real_files_receipt_bindings_and_test_results(self):
        hp, hsha, ledger, lsha, op = self._open30()
        imps = ["add concrete check to SOP 2.1"]
        art = close_artifacts(self.base / "ok", "CYCLE-CLOSE-1", op["coverage_root_keys"],
                              op["coverage_snapshot_sha256"], imps)
        base_kw = dict(history=str(hp), history_sha256=hsha, ledger_sha256=lsha,
                       require=("history",))
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger), cycle_id="CYCLE-CLOSE-1",
                           **close_kwargs(art, extra={"sop_before_file": str(self.base / "nope.md")}),
                           **base_kw)
        self.assertEqual(cm.exception.code, "SOP_BEFORE_FILE_MISSING")
        self.assertEqual(sha256_file(ledger), lsha)
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger), cycle_id="CYCLE-CLOSE-1",
                           **close_kwargs(art, extra={"sop_before_sha256": h("wrong")}), **base_kw)
        self.assertEqual(cm.exception.code, "SOP_BEFORE_SHA256_MISMATCH")
        same = self.base / "same.md"
        same.write_text("identical\n", encoding="utf-8")
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger), cycle_id="CYCLE-CLOSE-1",
                           **close_kwargs(art, extra={"sop_before_file": str(same),
                                                      "sop_after_file": str(same)}), **base_kw)
        self.assertEqual(cm.exception.code, "SOP_VERSION_UNCHANGED")
        art_fail = close_artifacts(self.base / "failtests", "CYCLE-CLOSE-1",
                                   op["coverage_root_keys"], op["coverage_snapshot_sha256"], imps,
                                   tests_run=7, tests_failed=1, test_ok=False)
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger), cycle_id="CYCLE-CLOSE-1", **close_kwargs(art_fail), **base_kw)
        self.assertEqual(cm.exception.code, "TEST_EVIDENCE_NOT_PASSING")
        tbad = json.loads(Path(art["test_file"]).read_text(encoding="utf-8"))
        tbad["sop_after_sha256"] = h("old-sop")
        tbad_path = self.base / "tbad.json"
        tbad_path.write_text(json.dumps(tbad), encoding="utf-8")
        bad_sha = sha256_file(tbad_path)
        rec = dict(art["receipt"])
        rec["test_evidence_sha256"] = [bad_sha]
        recpath = self.base / "r-tbad.json"
        recpath.write_text(json.dumps(rec), encoding="utf-8")
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger), cycle_id="CYCLE-CLOSE-1",
                           **close_kwargs(art, test_files=[str(tbad_path)], test_shas=[bad_sha],
                                          extra={"review_receipt_file": str(recpath),
                                                 "review_receipt_sha256": sha256_file(recpath)}),
                           **base_kw)
        self.assertEqual(cm.exception.code, "TEST_EVIDENCE_SOP_MISMATCH")
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger), cycle_id="CYCLE-CLOSE-1",
                           **close_kwargs(art, extra={"review_receipt_sha256": None}), **base_kw)
        self.assertEqual(cm.exception.code, "REVIEW_RECEIPT_UNPINNED")
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger), cycle_id="CYCLE-CLOSE-1",
                           **close_kwargs(art, extra={"review_receipt_sha256": h("bad-pin")}), **base_kw)
        self.assertEqual(cm.exception.code, "REVIEW_RECEIPT_SHA256_MISMATCH")
        art_cov = close_artifacts(self.base / "cov", "CYCLE-CLOSE-1",
                                  ["sha256:" + h("other-root")], op["coverage_snapshot_sha256"], imps,
                                  receipt_overrides={"coverage_count": 1})
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger), cycle_id="CYCLE-CLOSE-1", **close_kwargs(art_cov), **base_kw)
        self.assertEqual(cm.exception.code, "REVIEW_RECEIPT_COVERAGE_MISMATCH")
        art_imp = close_artifacts(self.base / "imp", "CYCLE-CLOSE-1", op["coverage_root_keys"],
                                  op["coverage_snapshot_sha256"], ["different improvement"])
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger), cycle_id="CYCLE-CLOSE-1",
                           **close_kwargs(art_imp, extra={"improvements": imps}), **base_kw)
        self.assertEqual(cm.exception.code, "SOP_APPLICATION_RECEIPT_IMPROVEMENTS_MISMATCH")
        art_self = close_artifacts(self.base / "self", "CYCLE-CLOSE-1", op["coverage_root_keys"],
                                   op["coverage_snapshot_sha256"], imps,
                                   receipt_overrides={"reviewer_workstation": "WS-author"})
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger), cycle_id="CYCLE-CLOSE-1", **close_kwargs(art_self), **base_kw)
        self.assertEqual(cm.exception.code, "REVIEW_RECEIPT_NOT_INDEPENDENT")
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger), cycle_id="CYCLE-CLOSE-1",
                           **close_kwargs(art, extra={"reviewed_by": "someone-else"}), **base_kw)
        self.assertEqual(cm.exception.code, "REVIEWED_BY_MISMATCH")
        self.assertEqual(sha256_file(ledger), lsha)
        before_bytes = Path(art["sop_before_file"]).read_bytes()
        after_bytes = Path(art["sop_after_file"]).read_bytes()
        res = rc.close_cycle(str(ledger), cycle_id="CYCLE-CLOSE-1", **close_kwargs(art), **base_kw)
        self.assertTrue(res["ok"])
        self.assertEqual(res["sop_before_sha256"], art["sop_before_sha256"])
        self.assertEqual(res["sop_after_sha256"], art["sop_after_sha256"])
        self.assertEqual(res["review_receipt_sha256"], art["receipt_sha"])
        self.assertEqual(res["test_evidence_sha256"], [art["test_sha"]])
        self.assertEqual(Path(art["sop_before_file"]).read_bytes(), before_bytes)
        self.assertEqual(Path(art["sop_after_file"]).read_bytes(), after_bytes)
        st = self.status(hp, hsha, ledger)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["reviewed_coverage"]["covered_count"], 30)
        c = st["ledger_cycles"][0]
        self.assertEqual(c["status"], "closed")
        self.assertEqual(c["sop_before_sha256"], art["sop_before_sha256"])
        self.assertEqual(c["sop_after_sha256"], art["sop_after_sha256"])
        self.assertEqual(c["review_receipt_sha256"], art["receipt_sha"])
        self.assertEqual(c["reviewed_by"], "reviewer-a")

    def test_close_rejects_wrong_cycle_receipt_and_unknown_cycle(self):
        hp, hsha, ledger, lsha, op = self._open30()
        art = close_artifacts(self.base / "wc", "CYCLE-OTHER", op["coverage_root_keys"],
                              op["coverage_snapshot_sha256"], ["improve SOP X"])
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger), cycle_id="CYCLE-CLOSE-1", **close_kwargs(art),
                           history=str(hp), history_sha256=hsha, ledger_sha256=lsha,
                           require=("history",))
        self.assertEqual(cm.exception.code, "REVIEW_RECEIPT_CYCLE_MISMATCH")
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger), cycle_id="CYCLE-NOPE-1", **close_kwargs(art),
                           history=str(hp), history_sha256=hsha, ledger_sha256=lsha,
                           require=("history",))
        self.assertEqual(cm.exception.code, "UNKNOWN_CYCLE")


class TestAnchor(Base):
    def test_anchor_precheck_before_append_and_success_writes_anchor(self):
        hp, hsha = self.hist(self.roots(1, 31))
        ledger = self.base / "ledger.jsonl"
        existing = self.base / "anchor-existing.json"
        existing.write_text("occupied\n", encoding="utf-8")
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.open_cycle(str(ledger), history=str(hp), history_sha256=hsha,
                          require=("history",), cycle_id="CYCLE-ANCHOR-1",
                          anchor_out=str(existing))
        self.assertEqual(cm.exception.code, "ANCHOR_EXISTS")
        self.assertFalse(ledger.exists())
        self.assertEqual(existing.read_text(encoding="utf-8"), "occupied\n")
        anchor = self.base / "anchor-1.json"
        res = rc.open_cycle(str(ledger), history=str(hp), history_sha256=hsha,
                            require=("history",), cycle_id="CYCLE-ANCHOR-1",
                            anchor_out=str(anchor))
        self.assertTrue(anchor.is_file())
        self.assertEqual(res["anchor"]["path"], anchor.name)
        self.assertEqual(res["anchor"]["ledger_sha256"], sha256_file(ledger))
        ad = json.loads(anchor.read_text(encoding="utf-8"))
        self.assertEqual(ad["ledger_sha256"], sha256_file(ledger))
        st = rc.compute_status(history=str(hp), history_sha256=hsha, ledger=str(ledger),
                               ledger_anchor=str(anchor), require=("history",))
        self.assertTrue(st["ok"], st["errors"])
        existing2 = self.base / "anchor-existing2.json"
        existing2.write_text("x\n", encoding="utf-8")
        ls_before = sha256_file(ledger)
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.open_cycle(str(ledger), history=str(hp), history_sha256=hsha,
                          ledger_anchor=str(anchor), require=("history",),
                          cycle_id="CYCLE-ANCHOR-2", anchor_out=str(existing2))
        self.assertEqual(cm.exception.code, "ANCHOR_EXISTS")
        self.assertEqual(sha256_file(ledger), ls_before)

    def test_anchor_failure_after_append_returns_explicit_recoverable_result(self):
        hp, hsha = self.hist(self.roots(1, 31))
        ledger = self.base / "ledger.jsonl"
        anchor = self.base / "anchor-race.json"

        def flaky(root, rel, data):
            raise FileExistsError("simulated race creating anchor")

        with mock.patch.object(rc, "write_new_file", side_effect=flaky):
            res = rc.open_cycle(str(ledger), history=str(hp), history_sha256=hsha,
                                require=("history",), cycle_id="CYCLE-ANCHOR-3",
                                anchor_out=str(anchor))
        self.assertTrue(ledger.is_file())
        self.assertIsNone(res["anchor"])
        self.assertEqual(res["anchor_error"]["code"], "ANCHOR_WRITE_FAILED_AFTER_APPEND")
        self.assertTrue(res["recoverable"])
        self.assertFalse(res["anchor_ok"])
        self.assertEqual(res["recovery"]["appended"], True)
        self.assertEqual(res["recovery"]["ledger_sha256_after"], sha256_file(ledger))
        self.assertEqual(res["recovery"]["entry_seq"], 1)
        st = rc.compute_status(history=str(hp), history_sha256=hsha, ledger=str(ledger),
                               ledger_sha256=res["recovery"]["ledger_sha256_after"],
                               require=("history",))
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["cycles"]["open_cycles"], ["CYCLE-ANCHOR-3"])


# ---------------------------------------------------------------- r4 evidence
def _r4_h(tag):
    return sha256_bytes(tag.encode("utf-8"))


def _r4_before():
    return {"geometry": _r4_h("geom-b"), "attributes": _r4_h("attr-b"),
            "parent": _r4_h("parent-b"), "source": _r4_h("source-b")}


def _r4_after():
    return {"geometry": _r4_h("geom-b"), "attributes": _r4_h("attr-a"),
            "parent": _r4_h("parent-b"), "source": _r4_h("source-b")}


def _r4_nt():
    checks = {
        "nonselectedUnchanged": True, "outerBoundaryUnchanged": True,
        "maritimeUnchanged": True, "publicFieldsUnchanged": True,
    }
    return {"before": _r4_h("nt"), "after": _r4_h("nt"), "checks": checks}


def build_r4_evidence(base, duplicate_pass=False):
    """Build a sealed, non-demo r4 evidence root with real lifecycle states.

    duplicate_pass=True adds a second PASS review to 001 before merge (used to
    ensure first-pass is derived from the first review event).
    """
    base = Path(base)
    root = base / "evidence"
    root.mkdir(parents=True, exist_ok=True)
    files_dir = root / "files"
    files_dir.mkdir(exist_ok=True)
    src_bytes = b"r4-local-source-bytes"
    (files_dir / "source.bin").write_bytes(src_bytes)
    shot_bytes = b"\x89PNG\r\n\x1a\nr4-evidence-shot"
    (files_dir / "shot.png").write_bytes(shot_bytes)
    cs = CandidateSystem(root)
    cs.pins.register(
        source_id="SRC-R4-001", path_logical="source://r4/source.bin",
        sha256=sha256_bytes(src_bytes), bytes_=len(src_bytes), version="v1",
        layer="county", fields=["code", "name"], crs="EPSG:4326",
        same_source_group="grp-r4", license="local-test", applicability="test",
        pin_file_under_root="files/source.bin",
    )
    cs.screenshots.register(
        issue_id="ISS-20261221-001", round_=1,
        source_file=root / "files" / "shot.png",
        page_route="/year/1998", viewport="desktop", locale="zh-CN",
        timezone="Asia/Shanghai", locator="#row-1", expected_match="name=a",
        actual_observed="name=b", console_errors=[], network_errors=[],
    )

    def mk(iid, feature, entity, locator, symptom, **extra):
        target = {"year": 1998, "level": "county", "feature_id": feature, "entity_id": entity}
        kw = dict(
            issue_id=iid, reporter_role="qa-slot", round_=1, page_route="/year/1998",
            viewport="desktop", locale="zh-CN", timezone="Asia/Shanghai",
            locator=locator, expected_match="name=a", actual_observed="name=b",
            symptom=symptom, severity_initial="SEV-3",
            evidence_class="source_attribute_error",
            evidence_strength="E3_cross_source_or_official_chain",
            target=target, modification_class="internal_attribute",
            source_pin_ids=["SRC-R4-001"],
        )
        kw.update(extra)
        return cs.issues.create_issue(**kw)

    def review_to_merged(iid, review_id, merge):
        cs.issues.transition(issue_id=iid, round_=1, to_status="candidate")
        v = cs.issues.record_verification(
            issue_id=iid, round_=1, before=_r4_before(), after=_r4_after(), nontarget=_r4_nt())
        cs.issues.transition(issue_id=iid, round_=1, to_status="local_verified")
        refs = {"before_sha": v["before_sha"], "after_sha": v["after_sha"],
                "nontarget_sha": v["nontarget_sha"]}
        cs.issues.record_independent_review(
            issue_id=iid, round_=1, review_id=review_id,
            reviewer_role="independent-reviewer", reviewer_workstation="WS-independent",
            reviewer_slot="slot-independent", verdict="PASS",
            evidence_strength="E4_independent_reverification",
            independent_groups_count=1, same_source_crosscheck=False,
            source_pin_ids=["SRC-R4-001"], before_after_refs=refs,
            non_target_protection=_r4_nt()["checks"], decision="PASS", failures=[],
            input_manifest_sha256=_r4_h("input-" + review_id),
        )
        cs.issues.transition(issue_id=iid, round_=1, to_status="independent_pass")
        if merge and duplicate_pass:
            cs.issues.record_independent_review(
                issue_id=iid, round_=1, review_id=review_id + "-repeat",
                reviewer_role="independent-reviewer", reviewer_workstation="WS-independent",
                reviewer_slot="slot-independent", verdict="PASS",
                evidence_strength="E4_independent_reverification",
                independent_groups_count=1, same_source_crosscheck=False,
                source_pin_ids=["SRC-R4-001"], before_after_refs=refs,
                non_target_protection=_r4_nt()["checks"], decision="PASS", failures=[],
                input_manifest_sha256=_r4_h("input-" + review_id + "-repeat"),
            )
        if merge:
            cs.issues.transition(issue_id=iid, round_=1, to_status="merged", merge_commit="a" * 40)

    mk("ISS-20261221-001", "420000", "entity-r4-001", "#row-1", "attr mismatch one")
    review_to_merged("ISS-20261221-001", "IRV-001", True)
    mk("ISS-20261221-002", "420001", "entity-r4-002", "#row-2", "attr mismatch two")
    mk("ISS-20261221-003", "420003", "entity-r4-003", "#row-3", "attr mismatch three")
    review_to_merged("ISS-20261221-003", "IRV-003", False)
    mk("ISS-20261221-004", "420000", "entity-r4-001", "#row-1", "attr mismatch one",
       duplicate_of="ISS-20261221-001", relation_note="same phenomenon")
    mk("ISS-20261221-005", "420005", "entity-r4-005", "#row-5", "observation only",
       modification_class="none", evidence_class="unknown")
    cs.register_receipt(
        receipt_type="receipt", receipt_id="RCPT-EV-20261221-001",
        issue_id="ISS-20261221-001", round_=1,
        payload={"schema": "r4-local-evidence", "status": "recorded"},
        file_logical="receipts/RCPT-EV-20261221-001.json",
    )
    inv = cs.seal_inventory()
    return {
        "root": str(root),
        "manifest_path": str(root / inv["manifest_path"]),
        "manifest_sha": inv["manifest_sha256"],
        "issues": {
            "001": "ISS-20261221-001", "002": "ISS-20261221-002",
            "003": "ISS-20261221-003", "004": "ISS-20261221-004",
            "005": "ISS-20261221-005",
        },
    }


def write_map(base, entries, name="revision-map.json"):
    p = Path(base) / name
    p.parent.mkdir(parents=True, exist_ok=True)
    obj = {"schema": rc.REVISION_MAP_SCHEMA, "entries": entries}
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return str(p), sha256_file(p)


class TestR4EvidenceSemantics(Base):
    def setUp(self):
        super().setUp()
        self.ev = build_r4_evidence(self.base)
        self.hp = self.base / "empty-history.jsonl"
        self.hp.write_text("", encoding="utf-8")
        self.hsha = sha256_file(self.hp)

    def _status(self, map_path=None, map_sha=None):
        return rc.compute_status(
            evidence_root=self.ev["root"], evidence_manifest=self.ev["manifest_path"],
            evidence_manifest_sha256=self.ev["manifest_sha"],
            history=str(self.hp), history_sha256=self.hsha,
            revision_map=map_path, revision_map_sha256=map_sha,
            require=("history", "evidence"),
        )

    def test_unmapped_issues_never_use_evidence_issue_root(self):
        st = self._status()
        self.assertFalse(st["ok"])
        self.assertFalse(st["complete"])
        self.assertIn("EVIDENCE_ISSUE_UNMAPPED_REVISION_ROOT", [e["code"] for e in st["errors"]])
        self.assertIn("evidence:unmapped_reviewed_issue", st["missing_inputs"])
        self.assertEqual(st["inputs"]["evidence"]["origin"], "evidence")
        self.assertEqual(st["verified_root_count"], 0)
        self.assertEqual(st["root_events"], [])
        recs = st["excluded"]["issues"]
        by_id = {r["issue_id"]: r for r in recs}
        for key in ("001", "002", "003", "005"):
            self.assertEqual(by_id[self.ev["issues"][key]]["reason"], "UNMAPPED_REVISION_ROOT")
        self.assertEqual(by_id[self.ev["issues"]["004"]]["reason"], "DUPLICATE_NOT_A_DATA_TASK")
        self.assertFalse(by_id[self.ev["issues"]["004"]]["data_task"])
        self.assertFalse(by_id[self.ev["issues"]["005"]]["data_task"])
        self.assertGreaterEqual(st["excluded"]["data_task_false_excluded_count"], 2)

    def test_mapped_applied_independent_counts_candidate_does_not(self):
        entries = [
            {"issue_id": self.ev["issues"]["001"], "revision_root": "R4-ROOT-A",
             "declared_member_count": 1},
            {"issue_id": self.ev["issues"]["003"], "revision_root": "R4-ROOT-B",
             "declared_member_count": 1},
        ]
        mp, msha = write_map(self.base, entries)
        st = self._status(mp, msha)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["verified_root_count"], 1)
        verified = [e for e in st["root_events"] if e["state"] == "verified"]
        self.assertEqual(len(verified), 1)
        ev = verified[0]
        self.assertEqual(ev["revision_root_alias"], "R4-ROOT-A")
        self.assertEqual(ev["actual_change_count"], 1)
        self.assertEqual(ev["batch_count"], 1)
        self.assertEqual(ev["member_count"], 1)
        self.assertIsNone(ev["duration_seconds"])
        tr = ev["trace"][0]
        self.assertEqual(tr["year"], 1998)
        self.assertEqual(tr["level"], "county")
        self.assertEqual(tr["feature_id"], "420000")
        self.assertEqual(tr["entity_id"], "entity-r4-001")
        self.assertEqual(tr["application_status"], "merged")
        self.assertEqual(tr["applied_ref"], "a" * 40)
        excluded = {e["revision_root_alias"]: e["excluded_reason"]
                    for e in st["root_events"] if e["state"] == "excluded"}
        self.assertEqual(excluded["R4-ROOT-B"], "NOT_APPLIED_OR_CANDIDATE_ONLY")
        self.assertEqual(st["metrics"]["first_pass_rate"]["status"], "available")
        self.assertEqual(st["metrics"]["first_pass_rate"]["samples"], 1)
        self.assertEqual(st["metrics"]["first_pass_rate"]["rate"], 1.0)
        self.assertEqual(st["metrics"]["root_durations_seconds"]["status"], "unavailable")
        self.assertEqual(st["metrics"]["root_durations_seconds"]["samples"], 0)
        self.assertEqual(st["metrics"]["root_durations_seconds"]["roots_without_duration"], 1)
        self.assertEqual(st["excluded"]["unmapped_evidence_issue_count"], 2)
        self.assertGreaterEqual(st["excluded"]["data_task_false_excluded_count"], 2)

    def test_unreviewed_group_member_blocks_root(self):
        entries = [
            {"issue_id": self.ev["issues"]["001"], "revision_root": "R4-ROOT-G",
             "declared_member_count": 2},
            {"issue_id": self.ev["issues"]["002"], "revision_root": "R4-ROOT-G",
             "declared_member_count": 2},
            {"issue_id": self.ev["issues"]["003"], "revision_root": "R4-ROOT-B",
             "declared_member_count": 1},
        ]
        mp, msha = write_map(self.base, entries)
        st = self._status(mp, msha)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["verified_root_count"], 0)
        ev = [e for e in st["root_events"] if e["revision_root_alias"] == "R4-ROOT-G"][0]
        self.assertEqual(ev["state"], "excluded")
        self.assertEqual(ev["excluded_reason"], "MEMBERS_INCOMPLETE")
        self.assertEqual(ev["declared_member_count"], 2)
        self.assertEqual(ev["expected_member_count"], 2)
        self.assertEqual(ev["member_count"], 1)
        self.assertEqual(st["inputs"]["evidence"]["issues_without_review"], 2)

    def test_revision_map_and_pin_trust(self):
        entries = [
            {"issue_id": self.ev["issues"]["001"], "revision_root": "R4-ROOT-A",
             "declared_member_count": 1},
            {"issue_id": self.ev["issues"]["003"], "revision_root": "R4-ROOT-B",
             "declared_member_count": 1},
        ]
        mp, msha = write_map(self.base, entries)
        st = self._status(mp, None)
        self.assertFalse(st["ok"])
        self.assertIn("REVISION_MAP_UNPINNED", [e["code"] for e in st["errors"]])
        st = self._status(mp, h("wrong-map-pin"))
        self.assertFalse(st["ok"])
        self.assertIn("REVISION_MAP_SHA256_MISMATCH", [e["code"] for e in st["errors"]])
        self.assertEqual(st["verified_root_count"], 0)
        dk_entries = [{
            "issue_id": self.ev["issues"]["001"],
            "revision_root_sha256": sha256_bytes(b"R4-ROOT-BY-SHA"),
            "declared_member_count": 1,
        }, {
            "issue_id": self.ev["issues"]["003"],
            "revision_root": "R4-ROOT-B",
            "declared_member_count": 1,
        }]
        mp2, msha2 = write_map(self.base, dk_entries, "map-sha.json")
        st = self._status(mp2, msha2)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["verified_root_count"], 1)
        self.assertEqual(st["root_events"][0]["revision_root"],
                         "sha256:" + sha256_bytes(b"R4-ROOT-BY-SHA"))


if __name__ == "__main__":
    unittest.main()
