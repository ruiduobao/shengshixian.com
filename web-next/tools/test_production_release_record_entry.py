#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Portable red/green tests for production_release_record_entry.py.

No local paths or private receipts are embedded: synthetic fixtures are tiny
public-shaped JSON objects created in temporary directories.  Optional local
checks against the real r3/raw originals run only when CTAMAP_REAL_RELEASE_* env
vars are provided (they are read-only and never copied into the repo).

Run: python -B test_production_release_record_entry.py
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import production_release_record_entry as entry  # noqa: E402

APEX = "https://shengshixian.com"
WWW = "https://www.shengshixian.com"
DEPLOY_ID = "be1a17f5-ecdc-4f38-a567-91ba95340b1b"
PREVIEW_ID = "d1933f37-2c0a-4665-a8c1-fe8b12f926f5"
DIRECT_ID = "06b9e4ad-4701-477f-b98f-4858098ba2ae"
SECONDARY_ID = "da69aaf5-257c-4876-bd51-f2ef04afafcc"
COMMIT = "6aa83087" + "a" * 32
TREE = "1bf5312b" + "b" * 32
DIRECT_COMMIT = "dd62631a" + "c" * 32
SECONDARY_COMMIT = "3b9f9154" + "d" * 32
MANIFEST_SHA = "1" * 64
WORKER_SHA = "2" * 64
BUILD_SHA = "3" * 64
ADMISSION_SHA = "4" * 64
BASE_VERSION = "5" * 64
E9_RAW = "6" * 64
E9_SIG = "7" * 64
E9_SUP_RAW = "8" * 64
E9_SUP_SIG = "9" * 64
DEPLOY_URL = "https://be1a17f5.exampleproj.pages.dev"
STARTED = "2026-12-20T03:57:23.582406+00:00"
CREATED = "2026-12-20T03:57:55.7709Z"
STAGE_FINISHED = "2026-12-20T03:57:55.360117+00:00"
PROMOTION_FINISHED = "2026-12-20T04:01:13.016307+00:00"
BROWSER_FIRST = "2026-12-20T04:17:58.676188Z"
BROWSER_LAST = "2026-12-20T04:27:06.507835Z"
BROWSER_FINISHED = "2026-12-20T04:28:04Z"
ISSUED_AT = datetime.fromisoformat("2026-12-20T13:00:00+08:00")


def dump(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def make_author_check(origin, pages=78, figures=15):
    return {
        "origin": origin,
        "ok": True,
        "pages_passed": pages,
        "pages_total": 78,
        "pages_failed": [],
        "figures_passed": figures,
        "figures_total": 15,
        "figures_failed": [],
    }


def make_fixtures():
    receipt = {
        "schema": entry.NEW_RECEIPT_SCHEMA,
        "mode": "execute_production_config_if_needed_plus_single_promotion",
        "ok": True,
        "failures": [],
        "started_utc": STARTED,
        "finished_utc": PROMOTION_FINISHED,
        "target": {
            "commit": COMMIT, "tree": TREE, "short": "6aa8308", "branch": "master",
            "manifest_sha256": MANIFEST_SHA, "worker_sha256": WORKER_SHA,
            "build_receipt_sha256": BUILD_SHA,
        },
        "counts": {
            "page_pins": 78, "figure_pins": 15, "map_years": 78,
            "package_files": 1101, "package_bytes": 324882470, "detail_years": 14,
        },
        "deploy": {
            "deployment_id": DEPLOY_ID, "deployment_short_id": "be1a17f5",
            "stage_status": "success", "wrangler_rc": 0, "timed_out": False,
            "attempt_count": 1, "commit_hash": COMMIT, "branch": "master",
            "aliases": [APEX, WWW], "deployment_url": DEPLOY_URL,
            "created_on": CREATED, "finished_utc": STAGE_FINISHED,
            "command_sanitized": [
                "wrangler", "pages", "deploy", "<FROZEN_PACKAGE>",
                "--project-name", "exampleproj", "--branch", "master",
                "--commit-hash", COMMIT, "--no-bundle",
            ],
        },
        "post_state": {
            "checks": {k: True for k in entry.REQUIRED_POST_CHECKS},
            "state_after": {
                "canonical_id": DEPLOY_ID, "canonical_commit": COMMIT,
                "canonical_aliases": [APEX, WWW],
                "domains": ["exampleproj.pages.dev", "shengshixian.com", "www.shengshixian.com"],
            },
        },
        "direct_rollback": {
            "previous_canonical_id": DIRECT_ID,
            "target_id": SECONDARY_ID,
            "previous_canonical_retained_production_success": True,
            "retained_live_production_success": True,
        },
        "production_predecessor": {
            "canonical_id": DIRECT_ID,
            "canonical_commit": DIRECT_COMMIT,
            "direct_rollback_id": SECONDARY_ID,
        },
        "handshake": {
            "independent_pass": {"actual_sha256": ADMISSION_SHA},
            "independent_pass_validation": {"preview_deployment_id": PREVIEW_ID},
        },
        "author_checks": {
            DEPLOY_URL: make_author_check(DEPLOY_URL),
            APEX: make_author_check(APEX),
            WWW: make_author_check(WWW),
        },
    }
    acceptance = {
        "schema": "ctamap.national_formal_production_dual_domain.acceptance_status.v1",
        "status": "PASS_FINAL_IN_SCOPE_PRODUCTION_DUAL_DOMAIN_ACCEPTANCE",
        "productionReceipt": {
            "schema": entry.NEW_RECEIPT_SCHEMA, "mode": receipt["mode"],
            "ok": True, "failures": [], "sha256": "pending",
        },
        "deployment": {
            "deployment_id": DEPLOY_ID, "deployment_short_id": "be1a17f5",
            "exact_url": DEPLOY_URL, "aliases": [APEX, WWW],
            "dual_domain_apex": APEX, "dual_domain_www": WWW,
            "same_deployment_record_only": True, "stage_status": "success",
            "wrangler_rc": 0, "attempt_count": 1,
        },
        "sameTargetPackage": {
            "commit": COMMIT, "tree": TREE, "short": "6aa8308",
            "manifest_sha256": MANIFEST_SHA, "worker_sha256": WORKER_SHA,
            "build_receipt_sha256": BUILD_SHA, "package_files": 1101,
            "package_bytes": 324882470,
        },
        "mandatoryGateSummary": {k: True for k in entry.REQUIRED_MANDATORY_TRUE},
        "items": [
            {"id": "P0_production_promotion_receipt", "status": "PASS_ACTUAL"},
            {"id": "P2_e9_formal_production_browser_dual_domain", "status": "PASS_ACTUAL"},
        ],
        "e9FormalProductionBrowser": {
            "checks_all_true": True,
            "target": {"commit": COMMIT, "tree": TREE, "deployment_id": DEPLOY_ID},
            "observed_window_utc": {
                "first": BROWSER_FIRST, "last": BROWSER_LAST, "finished": BROWSER_FINISHED,
            },
            "raw": {"sha256": E9_RAW}, "signal": {"sha256": E9_SIG},
            "supplement": {
                "ok": True, "raw": {"sha256": E9_SUP_RAW},
                "signal": {"sha256": E9_SUP_SIG},
            },
        },
    }
    contract = {
        "schema": "ctamap.public-availability-contract.v1",
        "map": {"years": list(range(1949, 2027))},
        "files": {"availableYears": [1999], "downloadsEnabled": True},
    }
    record = {
        "schema": entry.RECORD_SCHEMA,
        "record_id": "ctamap-release-be1a17f5-20261220",
        "record_version": "2026-12-20-be1a17f5-r4",
        "revision": 4,
        "generated_at": "2026-12-20T12:30:00+08:00",
        "draft_status": entry.FINAL_STATUS,
        "website_activation_status": "production_deployed_verified",
        "deployment_status": "production_live",
        "record_scope_note": "Public-safe synthetic test record.",
        "contains_local_absolute_paths": False,
        "contains_personal_data_or_credentials": False,
        "limitations": {"scope": "synthetic fixture only"},
        "components": {"website_release": {
            "version": "6aa8308", "commit": COMMIT, "tree": TREE,
            "sha256": {"manifest": MANIFEST_SHA, "worker": WORKER_SHA, "build_receipt": BUILD_SHA},
            "package": {
                "files": 1101, "total_bytes": 324882470,
                "build_receipt_sha256": BUILD_SHA, "frozen_unchanged": True,
            },
            "window_utc": {
                "production_started": STARTED, "production_created": CREATED,
                "production_deploy_stage_finished": STAGE_FINISHED,
                "production_finished": PROMOTION_FINISHED,
                "e9_core_first_capture": BROWSER_FIRST,
                "e9_core_last_capture": BROWSER_LAST,
                "e9_core_finished": BROWSER_FINISHED,
            },
            "preview": {
                "deployment_id": PREVIEW_ID, "environment": "preview",
                "manifest_sha256": MANIFEST_SHA, "worker_sha256": WORKER_SHA,
                "build_receipt_sha256": BUILD_SHA,
                "final_admission_pointer_sha256": ADMISSION_SHA,
                "same_package_as_production": True,
            },
            "production": {
                "deployment_id": DEPLOY_ID, "short_id": "be1a17f5",
                "environment": "production", "url": APEX, "aliases": [APEX, WWW],
                "branch": "master", "stage_status": "success", "created_on": CREATED,
                "canonical": True, "upload_attempt_count": 1,
                "no_retry_no_redeploy": True,
                "promotion_started_utc": STARTED,
                "deploy_stage_finished_utc": STAGE_FINISHED,
                "promotion_finished_utc": PROMOTION_FINISHED,
                "promotion_receipt_sha256": "pending",
                "promotion_receipt_ok": True, "promotion_receipt_failures": [],
                "e9_production_browser_raw_sha256": E9_RAW,
                "e9_production_browser_signal_sha256": E9_SIG,
                "e9_production_browser_supplement_raw_sha256": E9_SUP_RAW,
                "e9_supplement_signal_sha256": E9_SUP_SIG,
            },
            "direct_rollback": {
                "deployment_id": DIRECT_ID, "short_id": "06b9e4ad",
                "environment": "production", "version": "dd62631", "commit": DIRECT_COMMIT,
                "retained": True, "retained_live_production_success": True,
                "role": "direct_production_rollback_target",
            },
            "predecessor_rollback": {
                "deployment_id": SECONDARY_ID, "short_id": "da69aaf5",
                "environment": "production", "version": "3b9f915", "commit": SECONDARY_COMMIT,
                "retained": True, "retained_live_production_success": True,
                "role": "predecessor_rollback_retained_second_level",
            },
            "rollback_retention": {
                "policy": "two_level_retention",
                "direct_rollback_for_current_production": DIRECT_ID,
                "predecessor_rollback_retained": SECONDARY_ID,
                "production_rollback_rehearsal_performed": False,
            },
            "availability_scope": {
                "baseVersion": BASE_VERSION, "national_data_base_version": BASE_VERSION,
                "same_package_same_national_data": True,
                "maps_continuous_year_range": [1949, 2026], "maps_continuous": True,
                "maps_year_count": 78, "files_available_years": [1999],
                "downloads_enabled": True, "year_1960_download_available": False,
                "approval_email_delivery_claimed": False,
            },
            "public_pages_and_assets": {
                "author_page_figure_pins": {"canonical_and_both_public_domains": {
                    "pages_passed": 78, "pages_total": 78,
                    "figures_passed": 15, "figures_total": 15, "ok": True,
                }},
            },
            "observation_time_only": {"e9_core_observed_window_utc": {
                "first_capture": BROWSER_FIRST, "last_capture": BROWSER_LAST,
                "finished": BROWSER_FINISHED,
            }},
        }},
        "verification_summary": {
            "result": "PASS_IN_SCOPE_PRODUCTION_ACCEPTANCE",
            "author_production_receipt_sha256": "pending",
            "author_pins": {"canonical_and_both_public_domains": {
                "pages_passed": 78, "pages_total": 78,
                "figures_passed": 15, "figures_total": 15, "ok": True,
            }},
            "national_data_binding": {
                "baseVersion": BASE_VERSION,
                "maps_continuous_year_range": [1949, 2026], "maps_continuous": True,
                "maps_year_count": 78, "files_available_years": [1999],
                "downloads_enabled": True, "year_1960_download_available": False,
                "approval_email_delivery_claimed": False,
            },
            "disclosed_national_fetch_observation": {"occurred": True},
            "e9_production_browser_raw_sha256": E9_RAW,
            "e9_production_browser_signal_sha256": E9_SIG,
            "e9_production_browser_supplement_raw_sha256": E9_SUP_RAW,
            "e9_supplement_signal_sha256": E9_SUP_SIG,
        },
        "deployment_status_observed_window": {
            "production_promotion_started_utc": STARTED,
            "production_deployment_created_utc": CREATED,
            "production_deploy_stage_finished_utc": STAGE_FINISHED,
            "production_promotion_finished_utc": PROMOTION_FINISHED,
            "browser_first_capture_utc": BROWSER_FIRST,
            "browser_last_capture_utc": BROWSER_LAST,
            "browser_finished_utc": BROWSER_FINISHED,
        },
    }
    return receipt, acceptance, contract, record


class EntryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="release_record_entry_test_")
        self.addCleanup(self._tmp.cleanup)
        self.td = Path(self._tmp.name)
        self.receipt, self.acceptance, self.contract, self.record = make_fixtures()
        self.receipt_bytes = dump(self.receipt).encode("utf-8")
        self.receipt_sha = hashlib.sha256(self.receipt_bytes).hexdigest()
        self.acceptance["productionReceipt"]["sha256"] = self.receipt_sha
        self.record["components"]["website_release"]["production"]["promotion_receipt_sha256"] = self.receipt_sha
        self.record["verification_summary"]["author_production_receipt_sha256"] = self.receipt_sha

    def _write_inputs(self, receipt=None, acceptance=None, contract=None, record=None):
        r, a, c, d = (
            receipt if receipt is not None else self.receipt,
            acceptance if acceptance is not None else self.acceptance,
            contract if contract is not None else self.contract,
            record if record is not None else self.record,
        )
        rp, ap, cp, dp = (self.td / name for name in ("receipt.json", "acceptance.json", "contract.json", "draft.json"))
        rp.write_bytes(dump(r).encode("utf-8"))
        ap.write_text(dump(a), encoding="utf-8")
        cp.write_text(dump(c), encoding="utf-8")
        dp.write_text(dump(d), encoding="utf-8")
        return rp, ap, cp, dp

    def _emit(self, out_name, receipt=None, acceptance=None, contract=None, record=None, now=ISSUED_AT):
        rp, ap, cp, dp = self._write_inputs(receipt, acceptance, contract, record)
        out = self.td / out_name
        return entry.emit(dp, rp, ap, cp, out, record_name="public-release-record.r4.json", now=now), out

    def _assert_red(self, code, out_name, **kwargs):
        with self.assertRaises(entry.ReleaseRecordError) as ctx:
            self._emit(out_name, **kwargs)
        self.assertIn(code, ctx.exception.errors)
        out = self.td / out_name
        self.assertFalse(out.exists())

    # ---- green -----------------------------------------------------------
    def test_green_valid_fixture_validates_and_emits(self):
        errors = entry.validate_record(
            self.record, self.receipt, self.acceptance, self.contract,
            receipt_sha=self.receipt_sha,
        )
        self.assertEqual(errors, [])
        result, out = self._emit("green")
        self.assertTrue(result["ok"])
        record_bytes = (out / "public-release-record.r4.json").read_bytes()
        self.assertEqual(hashlib.sha256(record_bytes).hexdigest(), result["record_sha256"])
        emitted = json.loads(record_bytes)
        self.assertEqual(emitted["generated_at"], "2026-12-20T13:00:00+08:00")
        pin = json.loads((out / "public-release-record.r4.pin.json").read_text(encoding="utf-8"))
        self.assertEqual(pin["record_sha256"], result["record_sha256"])
        self.assertEqual(pin["generated_at"], emitted["generated_at"])
        self.assertEqual(entry.validate_record(
            emitted, self.receipt, self.acceptance, self.contract,
            receipt_sha=self.receipt_sha, expected_generated_at=emitted["generated_at"],
            now=ISSUED_AT,
        ), [])

    def test_green_generated_at_is_issuance_not_activation_or_draft(self):
        result, out = self._emit("green_time")
        self.assertEqual(result["generated_at"], ISSUED_AT.isoformat(timespec="seconds"))
        self.assertNotEqual(result["generated_at"], PROMOTION_FINISHED)
        self.assertNotEqual(result["generated_at"], self.record["generated_at"])

    # ---- red: direct/secondary rollback confusion ------------------------
    def test_red_rollback_layers_swapped_like_old_entry(self):
        bad = copy.deepcopy(self.record)
        w = bad["components"]["website_release"]
        w["direct_rollback"]["deployment_id"] = SECONDARY_ID
        w["direct_rollback"]["short_id"] = "da69aaf5"
        w["predecessor_rollback"]["deployment_id"] = DIRECT_ID
        w["predecessor_rollback"]["short_id"] = "06b9e4ad"
        self._assert_red("rollback_layers_confused", "red_rollback_swap", record=bad)

    def test_red_legacy_components_deployment_block_rejected(self):
        bad = copy.deepcopy(self.record)
        bad["components"]["deployment"] = {
            "predecessor_deployment_id": DIRECT_ID,
            "direct_rollback_deployment_id": SECONDARY_ID,
        }
        self._assert_red("legacy_rollback_semantics_confusion", "red_legacy_block", record=bad)

    def test_red_raw_receipt_rollback_mismatch_rejected(self):
        bad = copy.deepcopy(self.receipt)
        bad["production_predecessor"]["canonical_id"] = SECONDARY_ID
        self._assert_red("rollback_receipt_direct_layers_disagree", "red_raw_rollback", receipt=bad)

    # ---- red: timestamp mis-fill -----------------------------------------
    def test_red_promotion_finished_filled_with_deploy_stage(self):
        bad = copy.deepcopy(self.record)
        w = bad["components"]["website_release"]
        w["window_utc"]["production_finished"] = STAGE_FINISHED
        w["production"]["promotion_finished_utc"] = STAGE_FINISHED
        bad["deployment_status_observed_window"]["production_promotion_finished_utc"] = STAGE_FINISHED
        self._assert_red("time_promotion_finished_misassigned_deploy_stage", "red_time_stage", record=bad)

    def test_red_generated_at_before_promotion_finished(self):
        early = datetime.fromisoformat("2026-12-20T03:58:00+00:00")
        self._assert_red("generated_at_before_promotion_finished", "red_time_early", now=early)

    def test_red_browser_window_misfilled(self):
        bad = copy.deepcopy(self.record)
        bad["components"]["website_release"]["window_utc"]["e9_core_finished"] = "2026-12-20T04:27:06.507835Z"
        self._assert_red("browser_time_mismatch:finished", "red_browser_time", record=bad)

    # ---- red: old docs auto deploy masquerading as formal site -----------
    def test_red_docs_public_url_in_record(self):
        bad = copy.deepcopy(self.record)
        prod = bad["components"]["website_release"]["production"]
        prod["url"] = "https://ruiduobao.github.io/shengshixian.com/"
        prod["aliases"] = ["https://ruiduobao.github.io/shengshixian.com/"]
        self._assert_red("production_docs_or_preview_target", "red_docs_url", record=bad)

    def test_red_docs_or_old_build_commit_mismatch_in_raw_deploy(self):
        bad = copy.deepcopy(self.receipt)
        bad["deploy"]["commit_hash"] = "e" * 40  # docs auto-build commit, not target
        self._assert_red("raw_deploy_commit_mismatch_docs_or_old_build", "red_docs_commit", receipt=bad)

    def test_red_docs_deployment_aliases_missing_public_domains(self):
        bad = copy.deepcopy(self.receipt)
        bad["deploy"]["aliases"] = ["https://docs-preview.pages.dev"]
        self._assert_red("raw_deploy_aliases_not_exact_public_dual_domain", "red_docs_alias", receipt=bad)

    def test_red_deployment_id_mismatch_docs_or_preview(self):
        bad = copy.deepcopy(self.receipt)
        bad["deploy"]["deployment_id"] = "11111111-2222-3333-4444-555555555555"
        bad["deploy"]["deployment_short_id"] = "11111111"
        self._assert_red("production_deployment_mismatch_docs_or_preview", "red_deploy_id", receipt=bad)

    # ---- red: partial acceptance treated as whole ------------------------
    def test_red_partial_author_pages_one_origin(self):
        bad = copy.deepcopy(self.receipt)
        bad["author_checks"][WWW]["pages_passed"] = 77
        self._assert_red("acceptance_author_pins_partial", "red_partial_pages", receipt=bad)

    def test_red_missing_author_origin(self):
        bad = copy.deepcopy(self.receipt)
        del bad["author_checks"][WWW]
        self._assert_red("acceptance_author_origins_missing", "red_missing_origin", receipt=bad)

    def test_red_mandatory_gate_false(self):
        bad = copy.deepcopy(self.acceptance)
        bad["mandatoryGateSummary"]["finalInScopePass"] = False
        self._assert_red("acceptance_mandatory_gate_incomplete", "red_gate_false", acceptance=bad)

    def test_red_partial_acceptance_status(self):
        bad = copy.deepcopy(self.acceptance)
        bad["status"] = "PASS_PARTIAL_DUAL_DOMAIN"
        self._assert_red("acceptance_not_full_in_scope_pass", "red_partial_status", acceptance=bad)

    def test_red_p0_item_not_actual_pass(self):
        bad = copy.deepcopy(self.acceptance)
        bad["items"][0]["status"] = "PENDING_RELAY"
        self._assert_red("acceptance_p0_item_not_actual_pass", "red_p0_item", acceptance=bad)

    def test_red_availability_claim_exceeds_contract(self):
        bad = copy.deepcopy(self.contract)
        bad["files"]["availableYears"] = [1999, 1999]
        self._assert_red("contract_files_scope_invalid", "red_contract_files", contract=bad)

    def test_red_record_claims_extra_available_year(self):
        bad = copy.deepcopy(self.record)
        bad["components"]["website_release"]["availability_scope"]["files_available_years"] = [1999, 1960]
        self._assert_red("availability_scope_mismatch:files_available_years", "red_claim_extra_year", record=bad)

    def test_red_local_path_leak_in_record(self):
        bad = copy.deepcopy(self.record)
        bad["record_scope_note"] = "leak D:/secret/file"
        self._assert_red("record_not_public_safe:local_path", "red_leak_path", record=bad)

    def test_red_create_only_no_overwrite(self):
        out = self.td / "existing_out"
        (out).mkdir()
        rp, ap, cp, dp = self._write_inputs()
        (out / "public-release-record.r4.json").write_text("old", encoding="utf-8")
        with self.assertRaises(entry.ReleaseRecordError) as ctx:
            entry.emit(dp, rp, ap, cp, out, record_name="public-release-record.r4.json", now=ISSUED_AT)
        self.assertIn("output_already_exists_create_only", ctx.exception.errors)
        self.assertEqual((out / "public-release-record.r4.json").read_text(encoding="utf-8"), "old")

    # ---- optional real evidence (read-only, not copied into repo) --------
    def test_real_evidence_optional_green_and_history_red(self):
        real_dir = os.environ.get("CTAMAP_REAL_RELEASE_EVIDENCE")
        if not real_dir:
            self.skipTest("CTAMAP_REAL_RELEASE_EVIDENCE not set")
        base = Path(real_dir)
        r3_path = Path(os.environ.get("CTAMAP_R3_RECORD", base / "production-formal-be1a17f5-public-release-record-20261220.r3.json"))
        raw_path = Path(os.environ.get("CTAMAP_R3_RECEIPT", base / "production-promotion-6aa8308-receipt.json"))
        acc_path = Path(os.environ.get("CTAMAP_R3_ACCEPTANCE", base / "production-formal-be1a17f5-dual-domain-acceptance-status-20261220.json"))
        con_path = Path(os.environ.get("CTAMAP_R3_CONTRACT", base / "actual-build-contract-maps78-files1999-20261220T015918Z.json"))
        if not all(p.exists() for p in (r3_path, raw_path, acc_path, con_path)):
            self.skipTest("real evidence files not present")
        receipt_bytes = raw_path.read_bytes()
        raw = json.loads(receipt_bytes.decode("utf-8"))
        acc = json.loads(acc_path.read_text(encoding="utf-8"))
        con = json.loads(con_path.read_text(encoding="utf-8"))
        r3 = json.loads(r3_path.read_text(encoding="utf-8"))
        sha = hashlib.sha256(receipt_bytes).hexdigest()
        self.assertEqual(entry.validate_record(r3, raw, acc, con, receipt_sha=sha), [])
        # Old local outputs r1/r2 are rejected (historical rollback/time bugs).
        for env_key in ("CTAMAP_R1_RECORD", "CTAMAP_R2_RECORD"):
            value = os.environ.get(env_key)
            if value and Path(value).exists():
                old = json.loads(Path(value).read_text(encoding="utf-8"))
                old_errors = entry.validate_record(old, raw, acc, con, receipt_sha=sha)
                self.assertTrue(old_errors)
                self.assertIn("legacy_rollback_semantics_confusion", old_errors)
                self.assertTrue(any(e.startswith("time_promotion_finished") or e.startswith("time_window") for e in old_errors))
        # Normal entry accepts real r3 draft and stamps a new issuance time.
        rp, ap, cp, dp = self._write_inputs(raw, acc, con, r3)
        out = self.td / "real_emit"
        result = entry.emit(dp, rp, ap, cp, out, record_version="2026-12-20-be1a17f5-r4",
                            revision=4, record_name="real-r4.json", now=ISSUED_AT)
        emitted = json.loads((out / "real-r4.json").read_text(encoding="utf-8"))
        self.assertEqual(emitted["generated_at"], "2026-12-20T13:00:00+08:00")
        self.assertEqual(entry.validate_record(
            emitted, raw, acc, con, receipt_sha=sha,
            expected_generated_at=emitted["generated_at"], now=ISSUED_AT,
        ), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
