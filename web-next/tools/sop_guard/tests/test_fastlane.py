"""Synthetic unit tests for SOP v5 fast-lane (stdlib unittest, no real data).

Run from any working directory in isolated mode:
  python -I -B -m unittest discover -s <tools/sop_guard>/tests -v

All slot records, issues, screenshots and manifests here are synthetic and
live in temporary directories.  Synthetic test fixtures must never be counted
as real coverage.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SRC = PACKAGE_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from sop_guard import fastlane as fl  # noqa: E402
from sop_guard.jsonl_store import ChainedJsonl  # noqa: E402
from sop_guard.util import (  # noqa: E402
    GENESIS,
    ValidationError,
    canonical_json,
    canonical_sha256,
    sha256_bytes,
)


def h(tag: str) -> str:
    return sha256_bytes(tag.encode("utf-8"))


def write_chain(path: Path, payloads) -> str:
    prev = GENESIS
    lines = []
    head = GENESIS
    for seq, payload in enumerate(payloads, start=1):
        digest = sha256_bytes(canonical_json({"seq": seq, "prev": prev, "payload": payload}).encode("utf-8"))
        env = {"seq": seq, "prev": prev, "payload": payload, "sha256": digest}
        lines.append(json.dumps(env, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
        prev = digest
        head = digest
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(lines), encoding="utf-8")
    return head


def make_slot(year: int, level: str, *, order: int, synth: bool = True) -> dict:
    sk = f"ylslot:{year}:{level}"
    layer_sha = h(f"layer-{year}-{level}")
    return {
        "schema": "ctamap.review-slot-ledger.slot.v1",
        "slot_key": sk,
        "year": year,
        "level": level,
        "level_rank": fl.LEVEL_RANK[level],
        "slot_order": order,
        "status": "skeleton_pending_review",
        "batch_id": "batch-20261221-001",
        "created_at": "2026-12-21T00:00:00+08:00",
        "synthetic_test": synth,
        "source_basis": {
            "atlas_receipts": [],
            "gpkg_manifest": {
                "layer_sha_matches_gpkg_manifest": True,
                "layer_source_pin_sha256": layer_sha,
                "layer_srs_id": 4326,
                "path": "source://synthetic/manifest.json",
                "sha256": h("manifest"),
            },
            "layer_audit": {
                "checked_at": "2026-12-21T00:00:00Z",
                "edition": "synthetic",
                "edition_key": "ed_synth",
                "expected_rows": 1,
                "fid_set_mismatches": 0,
                "file_sha_match": 1,
                "geometry_mismatches": 0,
                "attribute_mismatches": 0,
                "layer_id": 1,
                "observed_rows": 1,
                "snapshot_id": 1,
                "source_path": "source://synthetic/layer.gpkg",
                "source_sha256": layer_sha,
                "verification_status": "verified",
            },
            "legacy_db": {"mode": "ro", "path": "source://synthetic/legacy.sqlite", "sha256": h("legacy"), "sha256_source": "synthetic"},
            "review_db": {"mode": "ro", "path": "source://synthetic/review.sqlite", "sha256": h("review"), "sha256_source": "synthetic"},
            "selected_edition": {"edition_key": "ed_synth", "expected_rows": 1, "source_note": "synthetic"},
        },
        "feature_id": {"contract": "synthetic", "count": 1, "nonnull": 1, "null_count": 0, "unique_count": 1, "source_column": "synthetic", "values_namespace": "v2_feature_id"},
        "source_fid": {"contract": "synthetic", "count": 1, "unique_count": 1, "min": 1, "max": 1, "matches_layer_audit_rows": True, "source_column": "synthetic"},
        "admin_code": {"contract": "synthetic", "duplicate_code_groups": 0, "duplicate_code_rows": 0, "empty": 0, "missing_null": 0, "multi_row_same_code_present": False, "nonnull": 1, "source_column": "synthetic", "zero_placeholder": 0},
        "entity_id": {"contract": "synthetic", "known_entity_ids": [], "known_feature_count": 0, "source_column": "synthetic", "status": "unknown_not_provided", "unknown_feature_count": 1},
        "crs": {"declared_epsg": 4326, "manifest_ref": "source://synthetic/manifest.json", "manifest_sha256": h("manifest"), "render_crs": None, "render_crs_ref": None, "srs_id": 4326, "status": "synthetic_declared", "transform_verified": False},
        "geometry_sha": {"absent_count": 0, "feature_count": 1, "geometry_read": False, "mismatch_with_v2_geometry_id_count": 0, "present_sha_count": 1, "slot_aggregate_sha256": h(f"geom-{year}-{level}"), "source_column": "synthetic", "source_layer_sha256": layer_sha, "status": "synthetic"},
        "attribute_sha": {"geometry_read": False, "slot_aggregate_sha256": h(f"attr-{year}-{level}"), "source_columns": ["source_fid", "code"], "status": "synthetic"},
        "empty_geometry": {"count": 0, "features": [], "status": "none"},
        "topology": {"checks": {"cross_province_intersection": 0, "gap": 0, "overlap": 0, "province_union": "passed", "validity": True}, "evidence_refs": [], "real_gis_executed": True, "reason": "synthetic verified fixture", "render_analysis": [], "status": "verified"},
        "parent_child": {"checks": {"children_union": "passed", "cross_level_chain": "passed", "parent_code_consistency": "passed", "parent_covers_child": "passed"}, "flag_parent_count": 0, "note": "synthetic verified fixture", "parent_applicable": level != "province", "r1_parent_null_count": 0, "real_gis_executed": True, "status": "verified", "v2_parent_null_count": 0},
        "adjacency": {"checks": {"cross_province_neighbors": "passed", "same_year_same_level_rtree": "passed"}, "real_gis_executed": True, "reason": "synthetic verified fixture", "status": "verified"},
        "screenshot_index": {"coverage_class": "none", "coverage_status": "missing", "gap": "missing_real_year_level_screenshot", "note": "synthetic", "overview_only_present": False, "per_level_map_present": False, "real_bound_count": 0, "real_overview_ids": [], "real_per_level_map_ids": [], "screenshot_ids": [], "synthetic_counted": 0},
        "issues": {"by_origin": {"hainan_exact_slot": 0, "triage_cluster_exact": 0, "triage_raw_linked": 0}, "count": 0, "note": "synthetic", "ref_ids": [], "static_counts": {"geometry_review_by_case": {}, "geometry_review_rows": 0, "triage_raw_linked": 0}},
        "revision_root": None,
        "revision_root_status": "none_recorded",
        "independent_verdict": "not_run",
        "independent_review": {"receipt_ref": None, "receipt_sha256": None, "review_id": None, "verdict": "not_run"},
        "publication_status": "not_published",
        "limitations": ["synthetic test slot"],
    }


def make_register_entry(year: int, level: str, kind: str, *, real: bool = True, synthetic: bool = False, idx: int = 1) -> dict:
    sk = f"ylslot:{year}:{level}"
    if synthetic:
        prov = "synthetic_mockup"
    elif kind == "overview":
        prov = "real_annual_overview_province_base"
    else:
        prov = "real_per_level_map"
    return {
        "schema": "ctamap.review-slot-ledger.screenshot.v1",
        "screenshot_id": f"SYNTH-{year}-{level}-{kind}-{idx:04d}",
        "slot_key": sk,
        "year": year,
        "level": "province-base" if kind == "overview" else level,
        "provenance_class": prov,
        "counts_as_real_coverage": bool(real),
        "diagnostic_baseline": True,
        "origin": "synthetic" if synthetic else "unit-test-fixture",
        "path": f"source://synthetic/{year}/{level}-{kind}-{idx}.png",
        "sha256": h(f"shot-{year}-{level}-{kind}-{idx}"),
        "bytes": 123,
        "width": 10,
        "height": 10,
        "registered_at": "2026-12-21T00:00:00+08:00",
    }


def make_ledger(root: Path, *, register_entries=None, update_slots=None) -> Path:
    """Write a synthetic 234-slot ledger leaf (hash-chained, no real data)."""
    leaf = root / "ledger-leaf"
    (leaf / "ledger").mkdir(parents=True)
    (leaf / "evidence").mkdir(parents=True)
    payloads = []
    order = 0
    for year in range(fl.YEAR_MIN, fl.YEAR_MAX + 1):
        for level in ("province", "prefecture", "county"):
            order += 1
            payloads.append(make_slot(year, level, order=order))
    write_chain(leaf / "ledger" / "slot-ledger.jsonl", payloads)

    if update_slots:
        cur = {p["slot_key"]: p for p in payloads}
        update_payloads = []
        for i, (sk, patch) in enumerate(update_slots.items(), start=1):
            new_slot = json.loads(json.dumps(cur[sk]))
            new_slot.update(patch)
            update_payloads.append({
                "schema": "ctamap.review-slot-ledger.slot-update.v1",
                "slot_key": sk,
                "batch_id": f"batch-20261221-{i + 1:03d}",
                "batch_seq": i + 1,
                "update_reason": "synthetic",
                "base_record_sha256": canonical_sha256(cur[sk]),
                "updated_slot": new_slot,
            })
            cur[sk] = new_slot
        write_chain(leaf / "ledger" / "slot-updates.jsonl", update_payloads)
    else:
        (leaf / "ledger" / "slot-updates.jsonl").write_bytes(b"")

    write_chain(leaf / "evidence" / "screenshot-register.jsonl", register_entries or [])
    return leaf


def make_atlas_leaf(root: Path, *, issues=None, years=(1960, 1961, 1962)) -> Path:
    leaf = root / "atlas-leaf"
    (leaf / "registers").mkdir(parents=True)
    receipt = {
        "schema": "ctamap.review-atlas-r5-real-p0.batch-receipt.v1",
        "batch_id": "atlas-synthetic-p0",
        "status": "complete",
        "counts": {"issues_total": len(issues or [])},
        "years": [{"year": y, "status": "ok"} for y in years],
    }
    (leaf / "batch-receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    (leaf / "registers" / "issue-board.json").write_text(
        json.dumps({"schema": "synthetic", "board_id": "synthetic-board", "issues": issues or []}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    shots = []
    for y in years:
        for lv in ("province", "prefecture", "county"):
            shots.append({
                "screenshot_id": f"SYNTH-P0-T{y}-{lv}",
                "year": y,
                "level": lv,
                "primary_png": f"source://synthetic/{y}/{lv}.png",
            })
    (leaf / "registers" / "screenshot-register.json").write_text(
        json.dumps({"schema": "synthetic", "screenshots": shots}, indent=2), encoding="utf-8"
    )
    layers = {}
    for y in years:
        layers[str(y)] = {}
        for lv in ("province", "prefecture", "county"):
            layers[str(y)][lv] = {
                "table": f"T{y}_{lv}",
                "feature_count": 1,
                "srs_id": 4326,
                "source_gpkg_sha256": h(f"atlas-layer-{y}-{lv}"),
            }
    (leaf / "registers" / "source-pin-register.json").write_text(
        json.dumps({"schema": "synthetic", "leaf": str(leaf), "layers": layers}, indent=2),
        encoding="utf-8",
    )
    return leaf


class TestTempMixin:
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="fastlane-test-")
        self.root = Path(self._tmp)

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)


class TestScan234(TestTempMixin, unittest.TestCase):
    def test_234_slots_initialized_and_scanned(self):
        leaf = make_ledger(self.root)
        res = fl.scan_ledger(leaf)
        self.assertEqual(len(res["records"]), 234)
        self.assertEqual(res["summary"]["counts"]["slots"], 234)
        keys = [r["slot_key"] for r in res["records"]]
        self.assertEqual(len(set(keys)), 234)
        self.assertEqual(keys[0], "ylslot:1949:province")
        self.assertEqual(keys[-1], "ylslot:2026:county")
        for r in res["records"]:
            for field in fl.SCAN_REQUIRED_FIELDS:
                self.assertIn(field, r, field)
            self.assertEqual(r["gap_state"], "missing_real_year_level_screenshot")
            self.assertEqual(r["template_status"], "complete")
            self.assertEqual(r["acceptance_status"], "not_accepted")

    def test_scan_is_read_only(self):
        leaf = make_ledger(self.root)
        before = {
            "base": (leaf / "ledger" / "slot-ledger.jsonl").read_bytes(),
            "updates": (leaf / "ledger" / "slot-updates.jsonl").read_bytes(),
            "register": (leaf / "evidence" / "screenshot-register.jsonl").read_bytes(),
        }
        fl.scan_ledger(leaf)
        self.assertEqual(before["base"], (leaf / "ledger" / "slot-ledger.jsonl").read_bytes())
        self.assertEqual(before["updates"], (leaf / "ledger" / "slot-updates.jsonl").read_bytes())
        self.assertEqual(before["register"], (leaf / "evidence" / "screenshot-register.jsonl").read_bytes())

    def test_write_outputs_refuses_existing_dir(self):
        leaf = make_ledger(self.root)
        res = fl.scan_ledger(leaf)
        out = self.root / "out"
        summary = fl.write_scan_outputs(out, res)
        self.assertTrue((out / "scan-234.jsonl").is_file())
        self.assertTrue((out / "priority-queue.jsonl").is_file())
        self.assertTrue((out / "slot-template-state.json").is_file())
        self.assertEqual(summary["outputs"]["scan_234"]["records"], 234)
        with self.assertRaises(ValidationError) as cm:
            fl.write_scan_outputs(out, res)
        self.assertEqual(cm.exception.code, "OUTPUT_ROOT_EXISTS")

    def test_ledger_wrong_count_fails_closed(self):
        leaf = self.root / "bad-leaf"
        (leaf / "ledger").mkdir(parents=True)
        base = ChainedJsonl(leaf / "ledger" / "slot-ledger.jsonl")
        base.append(make_slot(1949, "province", order=1))
        with self.assertRaises(ValidationError) as cm:
            fl.scan_ledger(leaf)
        self.assertEqual(cm.exception.code, "LEDGER_BASE_SLOT_COUNT")

    def test_empty_geometry_raises_score_band(self):
        leaf = make_ledger(self.root)
        res = fl.scan_ledger(leaf)
        rec = [r for r in res["records"] if r["slot_key"] == "ylslot:1949:province"][0]
        base_score = rec["score"]
        slot = dict(fl.load_slot_ledger(leaf)["slots_by_key"]["ylslot:1949:province"])
        slot["empty_geometry"] = {"count": 2, "features": [1, 2], "status": "present"}
        rec2 = fl.scan_record(slot, fl.load_atlas_context(None), [])
        self.assertGreater(rec2["score"], base_score)
        self.assertIn("empty_geometry", rec2["score_components"])
        self.assertIn("bounded_geometry_verification_required", rec2["blocked_by"])
        self.assertEqual(rec2["lane"], "B")

    def test_scan_with_atlas_p0_raises_priority_and_blocked(self):
        leaf = make_ledger(self.root)
        issues = [
            {"issue_id": "ISS-P0-001", "year": 1960, "level": "prefecture", "category": "duplicate_code", "severity": "candidate", "status": "open", "manual_gate": True, "title": "synthetic dup", "pending": ["attribute_review_pending"]},
            {"issue_id": "ISS-P0-012", "year": 1960, "level": "all", "category": "human_visual_review_gate", "severity": "review_gate", "status": "open", "manual_gate": True, "title": "synthetic gate", "pending": ["human_visual_review_pending"]},
        ]
        atlas = make_atlas_leaf(self.root, issues=issues)
        res = fl.scan_ledger(leaf, atlas)
        by_key = {r["slot_key"]: r for r in res["records"]}
        pref = by_key["ylslot:1960:prefecture"]
        self.assertIn("atlas_p0_open_issues", pref["blocked_by"])
        self.assertGreater(pref["score"], 60)
        self.assertEqual(pref["priority_band"], "P0")
        # issue-board level=all applies to all three levels of that year
        for lv in ("province", "prefecture", "county"):
            self.assertTrue(by_key[f"ylslot:1960:{lv}"]["atlas_p0"]["present"])
        # untouched year stays without atlas issue
        self.assertFalse(by_key["ylslot:1949:province"]["atlas_p0"]["present"])


class TestScreenshotAndGapState(TestTempMixin, unittest.TestCase):
    def test_missing_overview_only_and_per_level(self):
        entries = [
            # 1950 province: overview only -> overview_only gap
            make_register_entry(1950, "province", "overview"),
            # 1950 prefecture/county missing
            # 1951 province/prefecture/county: per-level maps
            make_register_entry(1951, "province", "map"),
            make_register_entry(1951, "prefecture", "map"),
            make_register_entry(1951, "county", "map"),
        ]
        leaf = make_ledger(self.root, register_entries=entries)
        res = fl.scan_ledger(leaf)
        by_key = {r["slot_key"]: r for r in res["records"]}
        self.assertEqual(by_key["ylslot:1950:province"]["gap_state"], "overview_only_missing_per_level_map")
        self.assertEqual(by_key["ylslot:1950:prefecture"]["gap_state"], "missing_real_year_level_screenshot")
        self.assertEqual(by_key["ylslot:1951:county"]["gap_state"], "screenshot_present_pending_review")
        # overview only scores lower than missing, both raise priority vs no-gap
        self.assertGreater(
            by_key["ylslot:1950:prefecture"]["score"],
            by_key["ylslot:1950:province"]["score"],
        )
        self.assertGreater(
            by_key["ylslot:1950:province"]["score"],
            by_key["ylslot:1951:province"]["score"],
        )

    def test_synthetic_screenshots_never_count_as_coverage(self):
        entries = [
            make_register_entry(1952, "province", "map", real=False, synthetic=True),
            make_register_entry(1952, "prefecture", "map", real=False, synthetic=True),
        ]
        leaf = make_ledger(self.root, register_entries=entries)
        res = fl.scan_ledger(leaf)
        by_key = {r["slot_key"]: r for r in res["records"]}
        for lv in ("province", "prefecture", "county"):
            rec = by_key[f"ylslot:1952:{lv}"]
            self.assertEqual(rec["gap_state"], "missing_real_year_level_screenshot")
            self.assertEqual(rec["screenshot_refs"], [])
            self.assertIn("missing_real_year_level_screenshot", rec["blocked_by"])

    def test_template_complete_is_not_accepted(self):
        slot = make_slot(1955, "province", order=1)
        rec = fl.scan_record(slot, fl.load_atlas_context(None), [])
        self.assertEqual(rec["template_status"], "complete")
        self.assertEqual(rec["acceptance_status"], "not_accepted")
        self.assertIn("independent_verdict_not_run", rec["acceptance_blocking_reasons"])

    def test_template_incomplete_blocks_acceptance(self):
        slot = make_slot(1955, "province", order=1)
        slot["geometry_sha"] = {}
        rec = fl.scan_record(slot, fl.load_atlas_context(None), [])
        self.assertEqual(rec["template_status"], "incomplete")
        self.assertIn("geometry_sha.slot_aggregate_sha256", rec["template_missing_fields"])
        self.assertIn("template_incomplete", rec["blocked_by"])
        self.assertEqual(rec["acceptance_status"], "not_accepted")


class TestLaneRules(unittest.TestCase):
    def test_lane_a_default(self):
        slot = make_slot(1949, "province", order=1)
        res = fl.classify_lane(slot)
        self.assertEqual(res["lane"], "A")

    def test_lane_b_bounded_geometry(self):
        slot = make_slot(1949, "province", order=1)
        slot["empty_geometry"] = {"count": 1, "status": "present"}
        res = fl.classify_lane(slot)
        self.assertEqual(res["lane"], "B")
        self.assertIn("bounded_geometry", res["triggered_by"])
        self.assertEqual(res["signals"]["bounded_geometry"], True)

    def test_lane_b_parent_flag_and_topology_fail(self):
        slot = make_slot(1949, "prefecture", order=1)
        slot["parent_child"]["flag_parent_count"] = 2
        self.assertEqual(fl.classify_lane(slot)["lane"], "B")
        slot2 = make_slot(1949, "prefecture", order=1)
        slot2["topology"]["checks"]["gap"] = 3
        self.assertEqual(fl.classify_lane(slot2)["lane"], "B")

    def test_lane_c_cross_province_maritime_border_identity_research(self):
        for flag in fl.LANE_C_SIGNALS:
            slot = make_slot(1949, "county", order=1)
            slot["fastlane_signals"] = {flag: True}
            res = fl.classify_lane(slot)
            self.assertEqual(res["lane"], "C", flag)
            self.assertIn(flag, res["triggered_by"])

    def test_lane_c_from_atlas_issue_text(self):
        slot = make_slot(1960, "county", order=1)
        issues = [{"issue_id": "ISS-1", "category": "cross_province_misattachment", "title": "跨省错挂", "manual_gate": True}]
        res = fl.classify_lane(slot, issues)
        self.assertEqual(res["lane"], "C")

    def test_lane_c_from_identity_uncertain(self):
        slot = make_slot(1949, "county", order=1)
        slot["admin_code"]["duplicate_code_rows"] = 2
        res = fl.classify_lane(slot)
        self.assertEqual(res["lane"], "C")
        self.assertTrue(res["signals"]["identity_uncertain"])

    def test_lane_rules_only_upgrade_never_downgrade(self):
        self.assertEqual(fl.upgrade_lane("B", "A"), "B")
        self.assertEqual(fl.upgrade_lane("C", "A"), "C")
        self.assertEqual(fl.upgrade_lane("C", "B"), "C")
        self.assertEqual(fl.upgrade_lane("A", "C"), "C")
        # requested lane A can never downgrade a bounded geometry slot
        slot = make_slot(1949, "province", order=1)
        slot["empty_geometry"] = {"count": 1, "status": "present"}
        slot["fastlane_signals"] = {"requested_lane": "A"}
        self.assertEqual(fl.classify_lane(slot)["lane"], "B")
        # requested lane B on cross-province stays C
        slot2 = make_slot(1949, "county", order=1)
        slot2["fastlane_signals"] = {"cross_province": True, "requested_lane": "B"}
        self.assertEqual(fl.classify_lane(slot2)["lane"], "C")
        with self.assertRaises(ValidationError):
            fl.upgrade_lane("D", "A")


class TestQueueDedupe(TestTempMixin, unittest.TestCase):
    def _item(self, sk, *, cid=None, claim=None, band="P1", score=40, lane="A"):
        return {
            "schema": fl.QUEUE_SCHEMA,
            "slot_key": sk,
            "year": 1949,
            "level": "province",
            "lane": lane,
            "priority_band": band,
            "score": score,
            "gap_state": "missing_real_year_level_screenshot",
            "closure_id": cid or f"closure:{sk}",
            "claim_slot_id": claim or f"claim:{sk}",
            "blocked_by": ["x"],
            "next_action": "n",
        }

    def test_queue_item_fields(self):
        res = fl.scan_ledger(make_ledger(self.root))
        item = res["queue"]["items"][0]
        for f in ("closure_id", "blocked_by", "next_action", "claim_slot_id", "lane", "priority_band", "score"):
            self.assertIn(f, item)
        self.assertEqual(len(res["queue"]["items"]), 234)

    def test_exact_duplicate_collapsed(self):
        a = self._item("ylslot:1949:province")
        res = fl.dedupe_queue_items([a, dict(a)])
        self.assertEqual(len(res["items"]), 1)
        self.assertEqual(res["duplicates_skipped"], 1)

    def test_duplicate_slot_conflict(self):
        a = self._item("ylslot:1949:province", cid="closure:1", claim="claim:1")
        b = self._item("ylslot:1949:province", cid="closure:2", claim="claim:2", score=50)
        with self.assertRaises(ValidationError) as cm:
            fl.dedupe_queue_items([a, b])
        self.assertEqual(cm.exception.code, "DUPLICATE_SLOT_CONFLICT")

    def test_duplicate_closure_conflict(self):
        a = self._item("ylslot:1949:province", cid="closure:1", claim="claim:1")
        b = self._item("ylslot:1949:prefecture", cid="closure:1", claim="claim:2", score=50)
        with self.assertRaises(ValidationError) as cm:
            fl.dedupe_queue_items([a, b])
        self.assertEqual(cm.exception.code, "DUPLICATE_CLOSURE_CONFLICT")

    def test_duplicate_claim_conflict(self):
        a = self._item("ylslot:1949:province", cid="closure:1", claim="claim:x")
        b = self._item("ylslot:1949:prefecture", cid="closure:2", claim="claim:x")
        with self.assertRaises(ValidationError) as cm:
            fl.dedupe_queue_items([a, b])
        self.assertEqual(cm.exception.code, "DUPLICATE_CLAIM_CONFLICT")

    def test_queue_sorted_by_band_then_score(self):
        a = self._item("ylslot:1949:province", band="P3", score=10)
        b = self._item("ylslot:1949:prefecture", band="P0", score=70)
        c = self._item("ylslot:1949:county", band="P0", score=90)
        res = fl.dedupe_queue_items([a, b, c])
        self.assertEqual([x["slot_key"] for x in res["items"]], [
            "ylslot:1949:county", "ylslot:1949:prefecture", "ylslot:1949:province",
        ])


class TestLaneASample(unittest.TestCase):
    def _items(self, n, lane="A"):
        return [{"slot_key": f"ylslot:{1949 + (i % 78)}:county", "lane": lane, "i": i} for i in range(n)]

    def test_seed_fixed_and_deterministic(self):
        seed = h("batch-manifest")
        items = self._items(40)
        a = fl.lane_a_sample(items, seed)
        b = fl.lane_a_sample(items, seed)
        self.assertEqual(a["selected_slot_keys"], b["selected_slot_keys"])
        self.assertEqual(a["sample_size"], 2)  # ceil(40*0.05)
        other = fl.lane_a_sample(items, h("other-batch"))
        self.assertEqual(other["seed_batch_manifest_sha256"], h("other-batch"))

    def test_minimum_one_when_pool_nonempty(self):
        res = fl.lane_a_sample(self._items(3), h("seed"))
        self.assertEqual(res["pool_size"], 3)
        self.assertEqual(res["sample_size"], 1)
        self.assertEqual(len(res["selected_slot_keys"]), 1)

    def test_empty_pool_returns_zero(self):
        res = fl.lane_a_sample([], h("seed"))
        self.assertEqual(res["sample_size"], 0)

    def test_only_lane_a_sampled(self):
        items = self._items(10, "A") + [{"slot_key": f"ylslot:1949:province", "lane": "B"}]
        res = fl.lane_a_sample(items, h("seed"))
        self.assertEqual(res["pool_size"], 10)
        self.assertTrue(all(x["lane"] == "A" for x in res["items"]))

    def test_invalid_seed_rejected(self):
        with self.assertRaises(ValidationError):
            fl.lane_a_sample(self._items(1), "not-a-sha")


class TestLaneGates(unittest.TestCase):
    def _batch(self):
        base_pins = [{"pin_id": "base-1", "path": "source://base/T1960.gpkg", "sha256": h("base1")}]
        deltas = [
            {"object_id": "obj-1", "path": "delta/1960/county/a.json", "sha256": h("obj1"), "change": "replace"},
            {"object_id": "obj-2", "path": "delta/1960/county/b.json", "sha256": h("obj2"), "change": "replace"},
        ]
        return fl.build_batch_manifest(
            delta_manifest=fl.build_delta_manifest(
                batch_id="batch-20261221-001",
                batch_seq=1,
                base_pins=base_pins,
                delta_objects=deltas,
                reused_objects=[],
                unchanged_scopes=["1960:province"],
                result_root="/tmp/synthetic-result-root",
            ),
            delta_manifest_path="batches/batch-20261221-001.delta.json",
            delta_manifest_sha256=h("delta"),
            prev_batch_chain_head=GENESIS,
        )

    def _items(self, lane="B"):
        return [
            {"slot_key": "ylslot:1960:county", "closure_id": "c1", "claim_slot_id": "k1", "lane": lane},
            {"slot_key": "ylslot:1960:prefecture", "closure_id": "c2", "claim_slot_id": "k2", "lane": lane},
        ]

    def _results(self, status="pass"):
        return [
            {"object_id": "obj-1", "status": status, "checks": {"sha_match": True}},
            {"object_id": "obj-2", "status": status, "checks": {"sha_match": True}},
        ]

    def test_lane_b_batch_accepts_all_green(self):
        res = fl.lane_b_batch_acceptance(
            batch_manifest=self._batch(),
            items=self._items("B"),
            object_results=self._results(),
        )
        self.assertTrue(res["batch_accepted"])
        self.assertTrue(res["auto_apply_allowed"])
        self.assertEqual(res["verification_scope"], "delta+chain")
        self.assertFalse(res["manual_gate_required"])

    def test_lane_b_rejects_missing_or_failed_object(self):
        res = fl.lane_b_batch_acceptance(
            batch_manifest=self._batch(),
            items=self._items("B"),
            object_results=[self._results()[0]],
        )
        self.assertFalse(res["batch_accepted"])
        self.assertIn("object_result_missing:obj-2", res["reasons"])
        res2 = fl.lane_b_batch_acceptance(
            batch_manifest=self._batch(),
            items=self._items("B"),
            object_results=self._results(status="fail"),
        )
        self.assertFalse(res2["batch_accepted"])
        self.assertIn("object_not_pass:obj-1", res2["reasons"])

    def test_lane_b_rejects_failed_subcheck_and_wrong_scope(self):
        results = self._results()
        results[0]["checks"]["sha_match"] = False
        res = fl.lane_b_batch_acceptance(
            batch_manifest=self._batch(),
            items=self._items("B"),
            object_results=results,
        )
        self.assertIn("object_check_not_pass:obj-1:sha_match", res["reasons"])
        with self.assertRaises(ValidationError) as cm:
            fl.lane_b_batch_acceptance(
                batch_manifest=self._batch(),
                items=self._items("B"),
                object_results=self._results(),
                verification_scope="delta-only",
            )
        self.assertEqual(cm.exception.code, "VERIFICATION_SCOPE_INVALID")

    def test_lane_c_forced_manual_gate_not_auto_apply(self):
        res = fl.lane_b_batch_acceptance(
            batch_manifest=self._batch(),
            items=self._items("C") + self._items("B"),
            object_results=self._results(),
        )
        self.assertFalse(res["batch_accepted"])
        self.assertFalse(res["auto_apply_allowed"])
        self.assertTrue(res["manual_gate_required"])
        self.assertIn("lane_c_manual_gate_required", res["reasons"])
        c_results = [r for r in res["item_results"] if r["lane"] == "C"]
        self.assertTrue(c_results)
        for c in c_results:
            self.assertTrue(c["manual_gate"])
            self.assertTrue(c["review_required"])
            self.assertTrue(c["notForAutoApply"])

    def test_lane_c_gate_helper(self):
        g = fl.lane_c_gate({"slot_key": "ylslot:1949:county", "lane": "A"})
        self.assertEqual(g["lane"], "C")
        self.assertTrue(g["manual_gate"] and g["review_required"] and g["notForAutoApply"])
        self.assertFalse(g["auto_apply_allowed"])
        self.assertFalse(g["accepted"])

    def test_lane_a_items_rejected_in_lane_b_batch(self):
        res = fl.lane_b_batch_acceptance(
            batch_manifest=self._batch(),
            items=self._items("A"),
            object_results=self._results(),
        )
        self.assertFalse(res["batch_accepted"])
        self.assertTrue(any(r.startswith("lane_a_item_in_lane_b_batch") for r in res["reasons"]))


class TestDeltaAndBatchChain(TestTempMixin, unittest.TestCase):
    def _spec(self, tag: str):
        return dict(
            base_pins=[{"pin_id": "base-1", "path": "source://base/T1960.gpkg", "sha256": h("base1")}],
            delta_objects=[{"object_id": f"obj-{tag}", "path": f"delta/{tag}.json", "sha256": h(tag), "change": "replace"}],
            reused_objects=[{"object_id": "reuse-1", "path": "reused/static.json", "sha256": h("reuse")}],
            unchanged_scopes=[{"scope": "1960:province", "base_sha256": h("unchanged")}],
            result_root=f"/tmp/synthetic-{tag}",
        )

    def test_manifest_validation_and_no_overwrite_history(self):
        root = self.root / "batches-root"
        root.mkdir()
        r1 = fl.create_batch(root, batch_id="batch-20261221-001", created_at="2026-12-21T00:00:00+08:00", **self._spec("a"))
        self.assertEqual(r1["batch_seq"], 1)
        self.assertEqual(r1["prev_chain_head"], GENESIS)
        self.assertEqual(r1["verification_scope"], "delta+chain")
        delta1 = json.loads(Path(r1["delta_manifest_path"]).read_text(encoding="utf-8"))
        self.assertEqual(delta1["verification_scope"], "delta+chain")
        self.assertEqual(delta1["base_pins"][0]["pin_id"], "base-1")
        self.assertEqual(delta1["reused_objects"][0]["object_id"], "reuse-1")
        self.assertEqual(delta1["unchanged_scopes"][0]["scope"], "1960:province")
        self.assertEqual(delta1["result_root"], "/tmp/synthetic-a")
        before_delta = Path(r1["delta_manifest_path"]).read_bytes()
        before_batch = Path(r1["batch_manifest_path"]).read_bytes()

        # Re-using the same batch id must fail and must not touch old history
        with self.assertRaises(ValidationError) as cm:
            fl.create_batch(root, batch_id="batch-20261221-001", **self._spec("z"))
        self.assertEqual(cm.exception.code, "BATCH_ALREADY_EXISTS")
        self.assertEqual(before_delta, Path(r1["delta_manifest_path"]).read_bytes())
        self.assertEqual(before_batch, Path(r1["batch_manifest_path"]).read_bytes())

        # Second batch appends with prev head linked to first
        r2 = fl.create_batch(root, batch_id="batch-20261221-002", **self._spec("b"))
        self.assertEqual(r2["batch_seq"], 2)
        self.assertEqual(r2["prev_chain_head"], r1["chain_head"])
        delta2 = json.loads(Path(r2["delta_manifest_path"]).read_text(encoding="utf-8"))
        self.assertEqual(delta2["prev_chain_head"], r1["chain_head"])

        verify = fl.verify_batch_chain(root)
        self.assertTrue(verify["ok"])
        self.assertEqual(verify["entries"], 2)
        self.assertEqual(verify["chain_head"], r2["chain_head"])
        self.assertEqual([b["batch_id"] for b in verify["batches"]], ["batch-20261221-001", "batch-20261221-002"])
        # first batch bytes unchanged after second append
        self.assertEqual(before_delta, Path(r1["delta_manifest_path"]).read_bytes())
        self.assertEqual(before_batch, Path(r1["batch_manifest_path"]).read_bytes())

    def test_tampered_or_unregistered_history_fails_closed(self):
        root = self.root / "tamper-root"
        root.mkdir()
        r1 = fl.create_batch(root, batch_id="batch-20261221-001", **self._spec("a"))
        delta_path = Path(r1["delta_manifest_path"])
        original = delta_path.read_bytes()
        delta_path.write_bytes(original.replace(b"synthetic-a", b"synthetic-x"))
        with self.assertRaises(ValidationError) as cm:
            fl.verify_batch_chain(root)
        self.assertEqual(cm.exception.code, "DELTA_MANIFEST_TAMPERED")
        delta_path.write_bytes(original)
        # unregistered extra file is rejected
        (root / "batches" / "batch-20261221-999.delta.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(ValidationError) as cm:
            fl.verify_batch_chain(root)
        self.assertEqual(cm.exception.code, "UNREGISTERED_BATCH_FILES")

    def test_delta_manifest_requires_delta_plus_chain_and_pins(self):
        bad = self._spec("a")
        bad["base_pins"] = []
        with self.assertRaises(ValidationError) as cm:
            fl.build_delta_manifest(
                batch_id="batch-20261221-001",
                batch_seq=1,
                base_pins=bad["base_pins"],
                delta_objects=bad["delta_objects"],
                reused_objects=[],
                unchanged_scopes=[],
                result_root="/tmp/synthetic",
            )
        self.assertEqual(cm.exception.code, "BASE_PINS_REQUIRED")

    def test_duplicate_delta_object_and_path_rejected(self):
        base_pins = [{"pin_id": "base-1", "path": "source://base/T1960.gpkg", "sha256": h("base1")}]
        with self.assertRaises(ValidationError) as cm:
            fl.build_delta_manifest(
                batch_id="batch-20261221-001", batch_seq=1, base_pins=base_pins,
                delta_objects=[
                    {"object_id": "obj-1", "path": "delta/a.json", "sha256": h("a")},
                    {"object_id": "obj-1", "path": "delta/b.json", "sha256": h("b")},
                ],
                reused_objects=[], unchanged_scopes=[], result_root="/tmp/x",
            )
        self.assertEqual(cm.exception.code, "DUPLICATE_DELTA_OBJECT")
        with self.assertRaises(ValidationError) as cm:
            fl.build_delta_manifest(
                batch_id="batch-20261221-001", batch_seq=1, base_pins=base_pins,
                delta_objects=[
                    {"object_id": "obj-1", "path": "delta/a.json", "sha256": h("a")},
                    {"object_id": "obj-2", "path": "delta/a.json", "sha256": h("b")},
                ],
                reused_objects=[], unchanged_scopes=[], result_root="/tmp/x",
            )
        self.assertEqual(cm.exception.code, "DUPLICATE_DELTA_PATH")


class TestR2FixRegressions(TestTempMixin, unittest.TestCase):
    """Regression tests for independent-review R2 fixes (synthetic only)."""

    def _accepted_province_slot(self, entries):
        leaf = make_ledger(self.root / "accepted-leaf", register_entries=entries)
        base = fl.load_slot_ledger(leaf)["slots_by_key"]["ylslot:1955:province"]
        slot = json.loads(json.dumps(base))
        slot["independent_verdict"] = "pass"
        rec = fl.scan_record(slot, fl.load_atlas_context(None), entries)
        return slot, rec

    def test_verified_fixture_pass_is_accepted(self):
        entries = [make_register_entry(1955, "province", "map")]
        slot, rec = self._accepted_province_slot(entries)
        self.assertEqual(rec["blocked_by"], [])
        self.assertEqual(rec["acceptance_status"], "accepted")
        self.assertEqual(rec["acceptance_blocking_reasons"], [])

    def test_unknown_topology_check_blocks_acceptance(self):
        entries = [make_register_entry(1955, "province", "map")]
        leaf = make_ledger(self.root / "topo-unknown", register_entries=entries)
        slot = json.loads(json.dumps(fl.load_slot_ledger(leaf)["slots_by_key"]["ylslot:1955:province"]))
        slot["independent_verdict"] = "pass"
        slot["topology"]["checks"]["gap"] = "unknown"
        rec = fl.scan_record(slot, fl.load_atlas_context(None), entries)
        self.assertEqual(rec["acceptance_status"], "not_accepted")
        self.assertIn("topology_check_unknown:gap", rec["blocked_by"])
        self.assertIn("topology_check_unknown:gap", rec["acceptance_blocking_reasons"])

    def test_missing_or_unknown_topology_fields_fail_closed(self):
        entries = [make_register_entry(1955, "province", "map")]
        leaf = make_ledger(self.root / "topo-missing", register_entries=entries)
        base = fl.load_slot_ledger(leaf)["slots_by_key"]["ylslot:1955:province"]
        variants = []
        s1 = json.loads(json.dumps(base))
        del s1["topology"]["checks"]["gap"]
        variants.append(("missing_check", s1))
        s2 = json.loads(json.dumps(base))
        s2["topology"]["status"] = "not_run"
        variants.append(("status_not_run", s2))
        s3 = json.loads(json.dumps(base))
        s3["topology"]["real_gis_executed"] = False
        variants.append(("not_executed", s3))
        s4 = json.loads(json.dumps(base))
        s4["topology"]["checks"] = None
        variants.append(("checks_missing", s4))
        s5 = json.loads(json.dumps(base))
        del s5["topology"]
        variants.append(("topology_missing", s5))
        for name, slot in variants:
            slot["independent_verdict"] = "pass"
            rec = fl.scan_record(slot, fl.load_atlas_context(None), entries)
            self.assertEqual(rec["acceptance_status"], "not_accepted", name)
            self.assertTrue(rec["blocked_by"], name)

    def test_top_level_province_parent_not_applicable_not_blocked(self):
        entries = [make_register_entry(1955, "province", "map")]
        leaf = make_ledger(self.root / "prov-parent", register_entries=entries)
        slot = json.loads(json.dumps(fl.load_slot_ledger(leaf)["slots_by_key"]["ylslot:1955:province"]))
        slot["independent_verdict"] = "pass"
        slot["parent_child"] = {
            "checks": {"children_union": None, "cross_level_chain": None, "parent_code_consistency": None, "parent_covers_child": None},
            "flag_parent_count": 0, "note": "not applicable top-level", "parent_applicable": False,
            "real_gis_executed": False, "status": "not_run",
        }
        rec = fl.scan_record(slot, fl.load_atlas_context(None), entries)
        self.assertEqual(rec["acceptance_status"], "accepted")
        self.assertEqual(rec["blocked_by"], [])

    def test_non_province_parent_unknown_blocks_acceptance(self):
        entries = [make_register_entry(1955, "prefecture", "map")]
        leaf = make_ledger(self.root / "parent-unknown", register_entries=entries)
        slot = json.loads(json.dumps(fl.load_slot_ledger(leaf)["slots_by_key"]["ylslot:1955:prefecture"]))
        slot["independent_verdict"] = "pass"
        slot["parent_child"]["checks"]["children_union"] = "unknown"
        rec = fl.scan_record(slot, fl.load_atlas_context(None), entries)
        self.assertEqual(rec["acceptance_status"], "not_accepted")
        self.assertIn("parent_child_check_unknown:children_union", rec["blocked_by"])

    def test_nonempty_blocked_by_blocks_acceptance(self):
        entries = [make_register_entry(1955, "province", "map")]
        leaf = make_ledger(self.root / "blocked-signal", register_entries=entries)
        slot = json.loads(json.dumps(fl.load_slot_ledger(leaf)["slots_by_key"]["ylslot:1955:province"]))
        slot["independent_verdict"] = "pass"
        slot["fastlane_signals"] = {"bounded_geometry": True}
        rec = fl.scan_record(slot, fl.load_atlas_context(None), entries)
        self.assertEqual(rec["lane"], "B")
        self.assertIn("bounded_geometry_verification_required", rec["blocked_by"])
        self.assertEqual(rec["acceptance_status"], "not_accepted")

    def _batch(self):
        base_pins = [{"pin_id": "base-1", "path": "source://base/T1960.gpkg", "sha256": h("base1")}]
        deltas = [
            {"object_id": "obj-1", "path": "delta/a.json", "sha256": h("o1"), "change": "replace"},
            {"object_id": "obj-2", "path": "delta/b.json", "sha256": h("o2"), "change": "replace"},
        ]
        return fl.build_batch_manifest(
            delta_manifest=fl.build_delta_manifest(
                batch_id="batch-20261221-001", batch_seq=1, base_pins=base_pins,
                delta_objects=deltas, reused_objects=[], unchanged_scopes=[],
                result_root="/tmp/synthetic",
            ),
            delta_manifest_path="batches/batch-20261221-001.delta.json",
            delta_manifest_sha256=h("delta"), prev_batch_chain_head=GENESIS,
        )

    def _results(self):
        return [
            {"object_id": "obj-1", "status": "pass", "checks": {"sha_match": True}},
            {"object_id": "obj-2", "status": "pass", "checks": {"sha_match": True}},
        ]

    def _bitems(self, **extra):
        a = {"slot_key": "ylslot:1960:county", "closure_id": "c1", "claim_slot_id": "k1", "lane": "B"}
        b = {"slot_key": "ylslot:1960:prefecture", "closure_id": "c2", "claim_slot_id": "k2", "lane": "B"}
        a.update(extra)
        return [a, b]

    def test_lane_b_rejects_duplicate_and_invalid_identities(self):
        cases = [
            ("dup_all", [
                {"slot_key": "ylslot:1960:county", "closure_id": "c1", "claim_slot_id": "k1", "lane": "B"},
                {"slot_key": "ylslot:1960:county", "closure_id": "c1", "claim_slot_id": "k1", "lane": "B"},
            ]),
            ("bare", [{"lane": "B"}]),
            ("bad_slot", [{"slot_key": "bad", "closure_id": "c1", "claim_slot_id": "k1", "lane": "B"}]),
            ("empty_closure", [{"slot_key": "ylslot:1960:county", "closure_id": " ", "claim_slot_id": "k1", "lane": "B"}]),
            ("dup_claim", [
                {"slot_key": "ylslot:1960:county", "closure_id": "c1", "claim_slot_id": "k1", "lane": "B"},
                {"slot_key": "ylslot:1960:prefecture", "closure_id": "c2", "claim_slot_id": "k1", "lane": "B"},
            ]),
        ]
        for name, items in cases:
            res = fl.lane_b_batch_acceptance(
                batch_manifest=self._batch(), items=items, object_results=self._results()
            )
            self.assertFalse(res["batch_accepted"], name)
            self.assertTrue(res["reasons"], name)

    def test_lane_b_identity_cardinality_and_binding(self):
        batch = self._batch()
        results = self._results()
        # cardinality mismatch (old invalid 1 item vs 2 objects) rejected
        res = fl.lane_b_batch_acceptance(
            batch_manifest=batch, items=[self._bitems()[0]], object_results=results
        )
        self.assertFalse(res["batch_accepted"])
        self.assertTrue(any(r.startswith("item_result_identity_count_mismatch") for r in res["reasons"]))

        # explicit object_id binding accepted
        bound = [
            {"slot_key": "ylslot:1960:county", "closure_id": "c1", "claim_slot_id": "k1", "lane": "B", "object_id": "obj-1"},
            {"slot_key": "ylslot:1960:prefecture", "closure_id": "c2", "claim_slot_id": "k2", "lane": "B", "object_id": "obj-2"},
        ]
        res = fl.lane_b_batch_acceptance(batch_manifest=batch, items=bound, object_results=results)
        self.assertTrue(res["batch_accepted"])
        # missing binding on one item rejected
        partial = [
            {"slot_key": "ylslot:1960:county", "closure_id": "c1", "claim_slot_id": "k1", "lane": "B", "object_id": "obj-1"},
            {"slot_key": "ylslot:1960:prefecture", "closure_id": "c2", "claim_slot_id": "k2", "lane": "B"},
        ]
        res = fl.lane_b_batch_acceptance(batch_manifest=batch, items=partial, object_results=results)
        self.assertFalse(res["batch_accepted"])
        # extra/unknown bound object rejected
        extra = [dict(x) for x in bound]
        extra[1]["object_id"] = "obj-extra"
        res = fl.lane_b_batch_acceptance(batch_manifest=batch, items=extra, object_results=results)
        self.assertFalse(res["batch_accepted"])
        self.assertIn("item_object_binding_unknown:obj-extra", res["reasons"])
        # duplicate bound object rejected
        dup = [dict(x) for x in bound]
        dup[1]["object_id"] = "obj-1"
        res = fl.lane_b_batch_acceptance(batch_manifest=batch, items=dup, object_results=results)
        self.assertFalse(res["batch_accepted"])
        self.assertIn("item_object_binding_duplicate:obj-1", res["reasons"])

        # result identity binding: matching triples accepted
        results_with_ident = [
            {"object_id": "obj-1", "status": "pass", "checks": {"sha_match": True},
             "identity": {"slot_key": "ylslot:1960:county", "closure_id": "c1", "claim_slot_id": "k1"}},
            {"object_id": "obj-2", "status": "pass", "checks": {"sha_match": True},
             "identity": {"slot_key": "ylslot:1960:prefecture", "closure_id": "c2", "claim_slot_id": "k2"}},
        ]
        res = fl.lane_b_batch_acceptance(
            batch_manifest=batch, items=self._bitems(), object_results=results_with_ident
        )
        self.assertTrue(res["batch_accepted"])
        # missing identity on one result rejected
        missing_ident = [results_with_ident[0], dict(results[1])]
        res = fl.lane_b_batch_acceptance(
            batch_manifest=batch, items=self._bitems(), object_results=missing_ident
        )
        self.assertFalse(res["batch_accepted"])
        # unknown result identity rejected
        unknown_ident = [
            results_with_ident[0],
            {"object_id": "obj-2", "status": "pass", "checks": {"sha_match": True},
             "identity": {"slot_key": "ylslot:1960:province", "closure_id": "c9", "claim_slot_id": "k9"}},
        ]
        res = fl.lane_b_batch_acceptance(
            batch_manifest=batch, items=self._bitems(), object_results=unknown_ident
        )
        self.assertFalse(res["batch_accepted"])
        # item binding object_id conflicts with result identity triple rejected
        conflict_items = [dict(x) for x in bound]
        conflict_items[0]["slot_key"] = "ylslot:1960:county"
        conflict_results = [
            {"object_id": "obj-1", "status": "pass", "checks": {"sha_match": True},
             "slot_key": "ylslot:1960:prefecture", "closure_id": "c2", "claim_slot_id": "k2"},
            results_with_ident[1],
        ]
        res = fl.lane_b_batch_acceptance(
            batch_manifest=batch, items=conflict_items, object_results=conflict_results
        )
        self.assertFalse(res["batch_accepted"])

    def test_lane_b_unknown_lane_rejected(self):
        res = fl.lane_b_batch_acceptance(
            batch_manifest=self._batch(),
            items=[{"slot_key": "ylslot:1960:county", "closure_id": "c1", "claim_slot_id": "k1", "lane": "D"}],
            object_results=self._results(),
        )
        self.assertFalse(res["batch_accepted"])
        self.assertTrue(any(r.startswith("lane_invalid") for r in res["reasons"]))

    def test_lane_a_sample_does_not_echo_forged_pass_info(self):
        forged = {
            "slot_key": "ylslot:1955:province",
            "lane": "A",
            "accepted": True,
            "passed": True,
            "verdict": "pass",
            "manual_gate": False,
            "notForAutoApply": False,
            "auto_apply_allowed": True,
            "review_required": False,
            "forged": "pass",
        }
        res = fl.lane_a_sample([forged], h("batch-manifest"))
        self.assertEqual(res["sample_size"], 1)
        out = res["items"][0]
        self.assertEqual(out["slot_key"], "ylslot:1955:province")
        self.assertEqual(out["lane"], "A")
        self.assertFalse(out["accepted"])
        self.assertFalse(out["auto_apply_allowed"])
        for key in ("passed", "verdict", "manual_gate", "notForAutoApply", "forged"):
            self.assertNotIn(key, out)

    def test_lane_a_sample_rejects_unknown_lane(self):
        with self.assertRaises(ValidationError) as cm:
            fl.lane_a_sample([{"slot_key": "ylslot:1955:province", "lane": "D"}], h("seed"))
        self.assertEqual(cm.exception.code, "LANE_INVALID")
        with self.assertRaises(ValidationError) as cm:
            fl.lane_a_sample([{"slot_key": "ylslot:1955:province"}], h("seed"))
        self.assertEqual(cm.exception.code, "LANE_INVALID")


if __name__ == "__main__":
    unittest.main()
