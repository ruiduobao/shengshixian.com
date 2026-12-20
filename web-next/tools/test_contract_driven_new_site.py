#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Small red/green regression for contract/acceptance-driven new-site records.

Covers the next site generation with 19 detail years and preserved 1999:
counts come from the real contract and current acceptance checklist, not old
6aa fixed values (old fixture had 15 figures; new generation uses 20 figures /
19 detail years).  Also proves different contract availability and changed
mandatory checklist keys are accepted when consistent and rejected when
partial or conflicting.

Run: python -B test_contract_driven_new_site.py
"""
from __future__ import annotations

import copy
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import production_release_record_entry as entry  # noqa: E402
import test_production_release_record_entry as base  # noqa: E402


def make_new_site_fixtures():
    receipt, acceptance, contract, record = base.make_fixtures()
    # New generation: 19 detail years, 20 figure checks (not old 15), 1999 preserved.
    receipt["counts"]["detail_years"] = 19
    receipt["counts"]["figure_pins"] = 20
    for check in receipt["author_checks"].values():
        check["figures_passed"] = 20
        check["figures_total"] = 20
    contract["map"]["detailYears"] = [
        1949, 1960, 1961, 1962, 1990, 1994, 1995, 1997, 1998, 2006,
        2007, 2010, 2012, 2014, 2016, 2018, 2021, 2022, 2026,
    ]
    contract["protectedYears"] = [1999]
    # Current-generation checklist replaces old 6aa-specific names.
    acceptance["mandatoryGateSummary"] = {
        "productionReceiptAndPins": True,
        "sameDeploymentExactApexWww": True,
        "authorPageFigurePinsAllOrigins": True,
        "rollbackAndPreviewPreservation": True,
        "protected1999Preservation": True,
        "newDetailYearsApproved": True,
        "e9FormalBrowserRaw": True,
        "allMandatoryComplete": True,
        "finalInScopePass": True,
    }
    acceptance["items"] = [
        {"id": "P0_production_promotion_receipt", "status": "PASS_ACTUAL"},
        {"id": "P1_new_detail_years_19_and_1999_preservation", "status": "PASS_ACTUAL"},
        {"id": "P2_e9_formal_production_browser_dual_domain", "status": "PASS_ACTUAL"},
    ]
    acceptance["counts"] = {"page_pins": 78, "figure_pins": 20, "detail_years": 19}
    acceptance["e9FormalProductionBrowser"].pop("supplement", None)
    w = record["components"]["website_release"]
    for pins in (
        w["public_pages_and_assets"]["author_page_figure_pins"]["canonical_and_both_public_domains"],
        record["verification_summary"]["author_pins"]["canonical_and_both_public_domains"],
    ):
        pins["figures_passed"] = 20
        pins["figures_total"] = 20
    record["verification_summary"].pop("disclosed_national_fetch_observation", None)
    for section in (w["production"], record["verification_summary"]):
        section.pop("e9_production_browser_supplement_raw_sha256", None)
        section.pop("e9_supplement_signal_sha256", None)
    return receipt, acceptance, contract, record


class ContractDrivenNewSiteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="new_site_entry_test_")
        self.addCleanup(self._tmp.cleanup)
        self.td = Path(self._tmp.name)
        self.receipt, self.acceptance, self.contract, self.record = make_new_site_fixtures()
        import hashlib
        self.receipt_bytes = base.dump(self.receipt).encode("utf-8")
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
        rp.write_bytes(base.dump(r).encode("utf-8"))
        ap.write_text(base.dump(a), encoding="utf-8")
        cp.write_text(base.dump(c), encoding="utf-8")
        dp.write_text(base.dump(d), encoding="utf-8")
        return rp, ap, cp, dp

    def _emit(self, out_name, receipt=None, acceptance=None, contract=None, record=None):
        rp, ap, cp, dp = self._write_inputs(receipt, acceptance, contract, record)
        out = self.td / out_name
        return entry.emit(dp, rp, ap, cp, out, record_name="public-release-record.r4.json", now=base.ISSUED_AT), out

    def _assert_red(self, code, out_name, **kwargs):
        with self.assertRaises(entry.ReleaseRecordError) as ctx:
            self._emit(out_name, **kwargs)
        self.assertIn(code, ctx.exception.errors)
        self.assertFalse((self.td / out_name).exists())

    def test_green_new_generation_counts_19_detail_20_figures_no_old_15(self):
        self.assertNotEqual(
            self.acceptance["mandatoryGateSummary"].get("disclosedNationalFetchObservation"),
            True,
        )
        errors = entry.validate_record(
            self.record, self.receipt, self.acceptance, self.contract,
            receipt_sha=self.receipt_sha,
        )
        self.assertEqual(errors, [])
        result, out = self._emit("new_green")
        self.assertTrue(result["ok"])
        emitted = json.loads((out / "public-release-record.r4.json").read_text(encoding="utf-8"))
        pins = emitted["components"]["website_release"]["public_pages_and_assets"]["author_page_figure_pins"]["canonical_and_both_public_domains"]
        self.assertEqual(pins["figures_passed"], 20)
        self.assertEqual(pins["figures_total"], 20)
        self.assertEqual(emitted["components"]["website_release"]["version"], "6aa8308")

    def test_green_contract_driven_availability_not_hardcoded_1999(self):
        contract = copy.deepcopy(self.contract)
        contract["files"]["availableYears"] = [1999, 1960]
        contract["files"]["downloadsEnabled"] = True
        record = copy.deepcopy(self.record)
        w = record["components"]["website_release"]
        for section in (w["availability_scope"], record["verification_summary"]["national_data_binding"]):
            section["files_available_years"] = [1999, 1960]
            section["downloads_enabled"] = True
            section["year_1960_download_available"] = True
        acceptance = copy.deepcopy(self.acceptance)
        errors = entry.validate_record(record, self.receipt, acceptance, contract,
                                       receipt_sha=self.receipt_sha)
        self.assertEqual(errors, [])
        result, _ = self._emit("contract_green", contract=contract, record=record, acceptance=acceptance)
        self.assertTrue(result["ok"])

    def test_red_new_checklist_false_key_rejected(self):
        acceptance = copy.deepcopy(self.acceptance)
        acceptance["mandatoryGateSummary"]["protected1999Preservation"] = False
        self._assert_red("acceptance_mandatory_gate_failed:protected1999Preservation",
                         "new_red_checklist", acceptance=acceptance)

    def test_red_new_generation_detail_item_partial(self):
        acceptance = copy.deepcopy(self.acceptance)
        acceptance["items"][1]["status"] = "PARTIAL_PASS"
        self._assert_red("acceptance_item_partial_or_failed", "new_red_item", acceptance=acceptance)

    def test_red_acceptance_counts_conflict_raw(self):
        acceptance = copy.deepcopy(self.acceptance)
        acceptance["counts"]["figure_pins"] = 21
        self._assert_red("acceptance_counts_mismatch:figure_pins", "new_red_counts", acceptance=acceptance)
        acceptance2 = copy.deepcopy(self.acceptance)
        acceptance2["counts"]["detail_years"] = 18
        self._assert_red("acceptance_counts_mismatch:detail_years", "new_red_detail_counts", acceptance=acceptance2)

    def test_red_contract_detail_years_conflict_counts(self):
        contract = copy.deepcopy(self.contract)
        contract["map"]["detailYears"] = contract["map"]["detailYears"][:-1]
        self._assert_red("raw_counts_detail_years_mismatch", "new_red_contract_detail", contract=contract)

    def test_red_contract_malformed_and_overclaim_still_block(self):
        contract = copy.deepcopy(self.contract)
        contract["files"]["availableYears"] = ["1999"]
        self._assert_red("contract_files_scope_invalid", "new_red_contract", contract=contract)
        contract2 = copy.deepcopy(self.contract)
        contract2["files"]["availableYears"] = [1999]
        record = copy.deepcopy(self.record)
        record["components"]["website_release"]["availability_scope"]["files_available_years"] = [1999, 1960]
        self._assert_red("availability_claim_exceeds_contract", "new_red_overclaim",
                         contract=contract2, record=record)

    def test_optional_before_delivery_module_rejects_new_generation_red(self):
        before_path = os.environ.get("CTAMAP_BEFORE_ENTRY")
        if not before_path:
            self.skipTest("CTAMAP_BEFORE_ENTRY not set")
        spec = importlib.util.spec_from_file_location("before_entry_module", before_path)
        before = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(before)
        errors = before.validate_record(
            self.record, self.receipt, self.acceptance, self.contract,
            receipt_sha=self.receipt_sha,
        )
        self.assertTrue(errors)
        self.assertIn("acceptance_mandatory_gate_incomplete", errors)
        contract_errors = before.validate_record(
            self.record, self.receipt, self.acceptance,
            {**self.contract, "files": {"availableYears": [1999, 1960], "downloadsEnabled": True}},
            receipt_sha=self.receipt_sha,
        )
        self.assertIn("contract_files_scope_invalid", contract_errors)


if __name__ == "__main__":
    unittest.main(verbosity=2)
