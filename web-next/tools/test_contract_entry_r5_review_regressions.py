#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Exact red/green regressions for the 8cf r4 narrow review (10 false passes).

Closed in r5:
  * shrink mandatoryGateSummary to one key (old and new fixtures)
  * unknown paired receipt schema v999
  * unknown acceptance schema / missing acceptance schema
  * unknown contract schema
  * shortened map years 2024-2025 / single 1999 aligned
  * empty download contract aligned with disabled or enabled flag

Green: base r3 fixture, new-site 19 detail/20 figures, dynamic 21 figures,
and real multi-year availability [1999, 1960] retaining 1999.
"""
from __future__ import annotations

import copy
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import production_release_record_entry as entry  # noqa: E402
import test_production_release_record_entry as base  # noqa: E402
import test_contract_driven_new_site as newbase  # noqa: E402


class ReviewRegressionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="r5_review_test_")
        self.addCleanup(self._tmp.cleanup)
        self.td = Path(self._tmp.name)
        self.receipt, self.acceptance, self.contract, self.record = base.make_fixtures()
        self.receipt_bytes = base.dump(self.receipt).encode("utf-8")
        self.receipt_sha = hashlib.sha256(self.receipt_bytes).hexdigest()

    def _new_site(self):
        receipt, acceptance, contract, record = newbase.make_new_site_fixtures()
        receipt_bytes = base.dump(receipt).encode("utf-8")
        return receipt, acceptance, contract, record, hashlib.sha256(receipt_bytes).hexdigest()

    def _validate(self, receipt, acceptance, contract, record, receipt_sha):
        # Keep receipt sha binding aligned for mutated receipt fixtures when needed.
        acceptance = copy.deepcopy(acceptance)
        acceptance.setdefault("productionReceipt", {})["sha256"] = receipt_sha
        record = copy.deepcopy(record)
        record["components"]["website_release"]["production"]["promotion_receipt_sha256"] = receipt_sha
        record["verification_summary"]["author_production_receipt_sha256"] = receipt_sha
        return entry.validate_record(record, receipt, acceptance, contract, receipt_sha=receipt_sha)

    def _emit_red(self, name, receipt, acceptance, contract, record):
        rp, ap, cp, dp = (self.td / f"{name}_{x}" for x in ("receipt.json", "acceptance.json", "contract.json", "draft.json"))
        rp.write_bytes(base.dump(receipt).encode("utf-8"))
        ap.write_text(base.dump(acceptance), encoding="utf-8")
        cp.write_text(base.dump(contract), encoding="utf-8")
        dp.write_text(base.dump(record), encoding="utf-8")
        out = self.td / f"{name}_out"
        with self.assertRaises(entry.ReleaseRecordError):
            entry.emit(dp, rp, ap, cp, out, record_name="public-release-record.r4.json", now=base.ISSUED_AT)
        self.assertFalse(out.exists())

    def _red(self, name, expected_code, receipt, acceptance, contract, record, sha=None):
        if sha is None:
            sha = hashlib.sha256(base.dump(receipt).encode("utf-8")).hexdigest()
        errors = self._validate(receipt, acceptance, contract, record, sha)
        self.assertTrue(errors, name)
        self.assertIn(expected_code, errors, (name, errors))
        self._emit_red(name, receipt, acceptance, contract, record)

    def test_green_base_r3_fixture(self):
        self.assertEqual(self._validate(
            self.receipt, self.acceptance, self.contract, self.record, self.receipt_sha,
        ), [])

    def test_green_new_site_19_detail_20_figures(self):
        r, a, c, d, sha = self._new_site()
        self.assertEqual(self._validate(r, a, c, d, sha), [])

    def test_green_dynamic_figure_count_21(self):
        r, a, c, d, _ = self._new_site()
        for check in r["author_checks"].values():
            check["figures_passed"] = 21
            check["figures_total"] = 21
        r["counts"]["figure_pins"] = 21
        a["counts"]["figure_pins"] = 21
        for pins in (
            d["components"]["website_release"]["public_pages_and_assets"]["author_page_figure_pins"]["canonical_and_both_public_domains"],
            d["verification_summary"]["author_pins"]["canonical_and_both_public_domains"],
        ):
            pins["figures_passed"] = 21
            pins["figures_total"] = 21
        sha = hashlib.sha256(base.dump(r).encode("utf-8")).hexdigest()
        self.assertEqual(self._validate(r, a, c, d, sha), [])

    def test_green_new_multi_year_files_1999_1960(self):
        r, a, c, d, _ = self._new_site()
        c["files"]["availableYears"] = [1999, 1960]
        c["files"]["downloadsEnabled"] = True
        for section in (
            d["components"]["website_release"]["availability_scope"],
            d["verification_summary"]["national_data_binding"],
        ):
            section["files_available_years"] = [1999, 1960]
            section["downloads_enabled"] = True
            section["year_1960_download_available"] = True
        sha = hashlib.sha256(base.dump(r).encode("utf-8")).hexdigest()
        self.assertEqual(self._validate(r, a, c, d, sha), [])

    # --- 10 substantive r4 false-pass probes now RED ---------------------
    def test_red_shrink_mandatory_gate_summary_old_one_key(self):
        a = copy.deepcopy(self.acceptance)
        a["mandatoryGateSummary"] = {"finalInScopePass": True}
        self._red("shrink_old", "acceptance_mandatory_gate_incomplete",
                  self.receipt, a, self.contract, self.record, self.receipt_sha)

    def test_red_shrink_mandatory_gate_summary_new_one_key(self):
        r, a, c, d, sha = self._new_site()
        a["mandatoryGateSummary"] = {"finalInScopePass": True}
        self._red("shrink_new", "acceptance_mandatory_gate_incomplete",
                  r, a, c, d, sha)

    def test_red_unknown_receipt_schema_v999_paired(self):
        r, a, c, d, _ = self._new_site()
        r["schema"] = "ctamap.national_successor.production_promotion_receipt.v999"
        a["productionReceipt"]["schema"] = r["schema"]
        sha = hashlib.sha256(base.dump(r).encode("utf-8")).hexdigest()
        self._red("receipt_v999", "raw_receipt_schema_unsupported", r, a, c, d, sha)

    def test_red_unknown_acceptance_schema(self):
        r, a, c, d, sha = self._new_site()
        a["schema"] = "ctamap.national_formal_production_dual_domain.acceptance_status.v999"
        self._red("acceptance_unknown_schema", "acceptance_schema_unsupported", r, a, c, d, sha)

    def test_red_missing_acceptance_schema(self):
        r, a, c, d, sha = self._new_site()
        a.pop("schema", None)
        self._red("acceptance_missing_schema", "acceptance_schema_missing", r, a, c, d, sha)

    def test_red_unknown_contract_schema(self):
        r, a, c, d, sha = self._new_site()
        c["schema"] = "ctamap.public-availability-contract.v999"
        self._red("contract_unknown_schema", "contract_schema_unsupported", r, a, c, d, sha)

    def test_red_short_map_years_2024_2025_aligned(self):
        r, a, c, d, _ = self._new_site()
        c["map"]["years"] = [2024, 2025]
        c["map"].pop("detailYears", None)
        c.pop("protectedYears", None)
        r["counts"]["map_years"] = 2
        for section in (
            d["components"]["website_release"]["availability_scope"],
            d["verification_summary"]["national_data_binding"],
        ):
            section["maps_continuous_year_range"] = [2024, 2025]
            section["maps_continuous"] = True
            section["maps_year_count"] = 2
        sha = hashlib.sha256(base.dump(r).encode("utf-8")).hexdigest()
        self._red("short_map_years", "contract_maps_years_invalid", r, a, c, d, sha)

    def test_red_single_map_year_1999_aligned(self):
        r, a, c, d, _ = self._new_site()
        c["map"]["years"] = [1999]
        c["map"].pop("detailYears", None)
        c.pop("protectedYears", None)
        r["counts"]["map_years"] = 1
        for section in (
            d["components"]["website_release"]["availability_scope"],
            d["verification_summary"]["national_data_binding"],
        ):
            section["maps_continuous_year_range"] = [1999, 1999]
            section["maps_continuous"] = True
            section["maps_year_count"] = 1
        sha = hashlib.sha256(base.dump(r).encode("utf-8")).hexdigest()
        self._red("single_map_year", "contract_maps_years_invalid", r, a, c, d, sha)

    def test_red_empty_download_contract_disabled_aligned(self):
        r, a, c, d, _ = self._new_site()
        c["files"]["availableYears"] = []
        c["files"]["downloadsEnabled"] = False
        for section in (
            d["components"]["website_release"]["availability_scope"],
            d["verification_summary"]["national_data_binding"],
        ):
            section["files_available_years"] = []
            section["downloads_enabled"] = False
            section["year_1960_download_available"] = False
        sha = hashlib.sha256(base.dump(r).encode("utf-8")).hexdigest()
        self._red("empty_download_disabled", "contract_downloads_empty", r, a, c, d, sha)

    def test_red_empty_download_contract_enabled_aligned(self):
        r, a, c, d, _ = self._new_site()
        c["files"]["availableYears"] = []
        c["files"]["downloadsEnabled"] = True
        for section in (
            d["components"]["website_release"]["availability_scope"],
            d["verification_summary"]["national_data_binding"],
        ):
            section["files_available_years"] = []
            section["downloads_enabled"] = True
            section["year_1960_download_available"] = False
        sha = hashlib.sha256(base.dump(r).encode("utf-8")).hexdigest()
        self._red("empty_download_enabled", "contract_downloads_empty", r, a, c, d, sha)


if __name__ == "__main__":
    unittest.main(verbosity=2)
