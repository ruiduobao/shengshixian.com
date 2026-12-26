#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Synthetic regression tests for historical_layer_precheck v2 (no restricted inputs)."""

import copy
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.dirname(HERE)
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

import historical_layer_precheck as H  # noqa: E402


def base_rows():
    return [
        {"inventory_id": "berkeley-s7cx05", "inventory_title": "County Boundaries, China, 1949",
         "level": "County Boundaries, China", "year": "1949", "typeName": "s7cx05",
         "field_tags": "OBJECTID|CODE1949|COUNTY_CH|COUNTY_EN|DCODE|CITY_CH|PCODE|PROV_CH"},
        {"inventory_id": "berkeley-s70q3t", "inventory_title": "County Boundaries, China, 1950",
         "level": "County Boundaries, China", "year": "1950", "typeName": "s70q3t",
         "field_tags": "OBJECTID|CODE1950|CODE1949|COUNTY_CH|DCODE|CITY_CH|PCODE|PROV_CH"},
        {"inventory_id": "berkeley-s7n69t", "inventory_title": "City Boundaries, China, 1959",
         "level": "City Boundaries, China", "year": "1959", "typeName": "s7n69t",
         "field_tags": "DCODE|CITY_CH|CITY_EN|PCODE|PROV_CH|PROV_EN"},
        {"inventory_id": "berkeley-s7hh55", "inventory_title": "County Boundaries, China, 1959",
         "level": "County Boundaries, China", "year": "1959", "typeName": "s7hh55",
         "field_tags": "OBJECTID|CODE1959|COUNTY_CH|DCODE|CITY_CH|PCODE|PROV_CH"},
        {"inventory_id": "berkeley-s7040t", "inventory_title": "County Boundaries, China, 1990",
         "level": "County Boundaries, China", "year": "1990", "typeName": "s7040t",
         "field_tags": "CODE1990|COUNTY_CN|COUNTY_EN|DCODE|CITY_CN|PCODE|PROV_CH"},
        {"inventory_id": "berkeley-s7kt2r", "inventory_title": "County Boundaries, China, 1991",
         "level": "County Boundaries, China", "year": "1991", "typeName": "s7kt2r",
         "field_tags": "OBJECTID|CODE1991|COUNTY_CN|DCODE|CITY_CN|PCODE|PROV_CN|YEAR"},
        {"inventory_id": "berkeley-s7f39x", "inventory_title": "County Boundaries, China, 1994",
         "level": "County Boundaries, China", "year": "1994", "typeName": "s7f39x",
         "field_tags": "OBJECTID|CODE1994|COUNTY_CH|DCODE|CITY_CH|PCODE|PROV_CH"},
        {"inventory_id": "berkeley-s7jx13", "inventory_title": "City Boundaries, China, 1994",
         "level": "City Boundaries, China", "year": "1994", "typeName": "s7jx13",
         "field_tags": "DCODE|CITY_CH|PCODE|PROV_CN|PROV_EN"},
        {"inventory_id": "berkeley-s7qm52", "inventory_title": "City Boundaries, China, 1991",
         "level": "City Boundaries, China", "year": "1991", "typeName": "s7qm52",
         "field_tags": "DCODE|CITY_CN|PCODE|PROV_CN|CITY_EN"},
        {"inventory_id": "berkeley-s7b98p", "inventory_title": "City Boundaries, China, 1992",
         "level": "City Boundaries, China", "year": "1992", "typeName": "s7b98p",
         "field_tags": "DCODE|CITY_CN|PCODE|PROV_CN|CITY_EN"},
        {"inventory_id": "berkeley-s7ph5q", "inventory_title": "City1 Boundaries, China, 2004",
         "level": "City1 Boundaries, China", "year": "2004", "typeName": "s7ph5q",
         "field_tags": "DCODE|CITY_CH|PCODE|PROV_CH|CITY_EN"},
        {"inventory_id": "berkeley-s7939p", "inventory_title": "Province Boundaries, China, 2014",
         "level": "Province Boundaries, China", "year": "2014", "typeName": "s7939p",
         "field_tags": "PCODE|PNAME|SNAME"},
    ]


def req_from(row, overrides=None):
    r = {"inventory_id": row["inventory_id"], "level": row["level"], "year": int(row["year"]),
         "first_feature_typeName": row["typeName"], "field_tags": row["field_tags"]}
    r.update(overrides or {})
    return r


class TestJointValidation(unittest.TestCase):
    def setUp(self):
        self.rows = base_rows()

    def test_all_base_rows_pass_full(self):
        rep = H.run(self.rows, [req_from(r) for r in self.rows])
        self.assertEqual(rep["summary"]["overall_status"], "PASS")
        self.assertEqual(rep["summary"]["ok"], len(self.rows))

    def test_county_name_with_wrong_year_code_fails(self):
        # name present but CODE1958 instead of CODE1949
        req = {"inventory_id": "berkeley-s7cx05", "level": "County Boundaries, China", "year": 1949,
               "first_feature_typeName": "s7cx05",
               "field_tags": "CODE1958|COUNTY_CH|DCODE|CITY_CH|PCODE|PROV_CH"}
        rep = H.run(self.rows, [req])
        r = rep["results"][0]
        self.assertEqual(r["status"], "fail")
        self.assertIn("missing_code_for_year", r["problems"])
        self.assertIn("code_year_mismatch", r["problems"])

    def test_county_only_code_without_name_fails(self):
        req = {"inventory_id": "berkeley-s7cx05", "level": "County Boundaries, China", "year": 1949,
               "first_feature_typeName": "s7cx05",
               "field_tags": "CODE1949|DCODE|CITY_CH|PCODE|PROV_CH"}
        rep = H.run(self.rows, [req])
        r = rep["results"][0]
        self.assertEqual(r["status"], "fail")
        self.assertIn("missing_county_name", r["problems"])

    def test_county_city_copy_fails(self):
        req = {"inventory_id": "berkeley-s7hh55", "level": "County Boundaries, China", "year": 1959,
               "first_feature_typeName": "s7n69t",
               "field_tags": "DCODE|CITY_CH|CITY_EN|PCODE|PROV_CH|PROV_EN"}
        rep = H.run(self.rows, [req])
        r = rep["results"][0]
        self.assertEqual(r["status"], "fail")
        self.assertIn("typeName_mismatch_inventory", r["problems"])
        self.assertIn("missing_county_name", r["problems"])
        self.assertIn("missing_code_for_year", r["problems"])

    def test_1994_county_city_copy_fails(self):
        req = {"inventory_id": "berkeley-s7f39x", "level": "County Boundaries, China", "year": 1994,
               "first_feature_typeName": "s7jx13",
               "field_tags": "DCODE|CITY_CH|CITY_EN|PCODE|PROV_CN|PROV_EN"}
        rep = H.run(self.rows, [req])
        self.assertEqual(rep["results"][0]["status"], "fail")

    def test_1950_legacy_CODE1949_exception_allowed(self):
        rep = H.run(self.rows, [req_from(self.rows[1])])
        r = rep["results"][0]
        self.assertEqual(r["status"], "ok")
        self.assertIn("source_year_schema_exception", r["signals"])
        self.assertTrue(any("CODE1949" in n for n in r["notes"]))

    def test_1950_unknown_extra_code_still_fails(self):
        req = req_from(self.rows[1], {"field_tags": "CODE1950|CODE1948|COUNTY_CH|DCODE|CITY_CH|PCODE|PROV_CH"})
        rep = H.run(self.rows, [req])
        self.assertEqual(rep["results"][0]["status"], "fail")
        self.assertIn("unexpected_extra_code_tags", rep["results"][0]["problems"])

    def test_1990_1991_county_cn_exception_passes(self):
        for row in (self.rows[4], self.rows[5]):
            rep = H.run(self.rows, [req_from(row)])
            r = rep["results"][0]
            self.assertEqual(r["status"], "ok", r)
            self.assertIn("source_year_schema_exception", r["signals"])
            self.assertIn("county_name_field=COUNTY_CN", r["signals"])

    def test_county_cn_without_exception_year_fails(self):
        req = {"inventory_id": "berkeley-s7cx05", "level": "County Boundaries, China", "year": 1949,
               "first_feature_typeName": "s7cx05",
               "field_tags": "CODE1949|COUNTY_CN|DCODE|CITY_CH|PCODE|PROV_CH"}
        rep = H.run(self.rows, [req])
        self.assertEqual(rep["results"][0]["status"], "fail")
        self.assertIn("missing_county_name", rep["results"][0]["problems"])

    def test_same_year_code_and_both_name_fields_signal(self):
        req = req_from(self.rows[0], {"field_tags": "CODE1949|COUNTY_CH|COUNTY_CN|DCODE|PCODE|PROV_CH"})
        rep = H.run(self.rows, [req])
        self.assertEqual(rep["results"][0]["status"], "ok")
        self.assertIn("has_both_county_name_fields", rep["results"][0]["signals"])

    def test_1991_city_cn_exception_passes(self):
        rep = H.run(self.rows, [req_from(self.rows[8])])
        self.assertEqual(rep["results"][0]["status"], "ok")

    def test_1994_city_prov_cn_exception_passes(self):
        rep = H.run(self.rows, [req_from(self.rows[7])])
        self.assertEqual(rep["results"][0]["status"], "ok")

    def test_2014_province_pname_exception_passes(self):
        rep = H.run(self.rows, [req_from(self.rows[11])])
        r = rep["results"][0]
        self.assertEqual(r["status"], "ok")
        self.assertIn("province_name_field=PNAME", r["signals"])


class TestConflictsDuplicatesCoverage(unittest.TestCase):
    def setUp(self):
        self.rows = base_rows()

    def test_duplicate_inventory_id_rows_not_first_wins(self):
        rows = self.rows + [dict(self.rows[0])]
        rep = H.run(rows, [req_from(self.rows[0])])
        r = rep["results"][0]
        self.assertEqual(r["status"], "fail")
        self.assertIn("duplicate_inventory_id_rows", r["problems"])
        self.assertIn("ambiguous_inventory_id", r["problems"])

    def test_conflicting_inventory_id_rows(self):
        rows = self.rows + [dict(self.rows[0], typeName="s7different")]
        rep = H.run(rows, [req_from(self.rows[0])])
        self.assertEqual(rep["results"][0]["status"], "fail")
        self.assertIn("conflicting_inventory_id_rows", rep["results"][0]["problems"])

    def test_duplicate_level_year_in_inventory(self):
        rows = self.rows + [{"inventory_id": "berkeley-s99zzz", "inventory_title": "County Boundaries, China, 1949",
                             "level": "County Boundaries, China", "year": "1949", "typeName": "s99zzz",
                             "field_tags": "CODE1949|COUNTY_CH|DCODE|PCODE|PROV_CH"}]
        rep = H.run(rows, [req_from(self.rows[0])])
        self.assertEqual(rep["results"][0]["status"], "fail")
        self.assertIn("duplicate_level_year_inventory_index", rep["results"][0]["problems"])

    def test_duplicate_identical_requests_fail(self):
        req = req_from(self.rows[0])
        rep = H.run(self.rows, [req, dict(req)])
        self.assertEqual(rep["summary"]["duplicate_request_groups"], 1)
        self.assertTrue(all(r["status"] == "fail" for r in rep["results"]))
        self.assertEqual(rep["summary"]["overall_status"], "FAIL")

    def test_conflicting_duplicate_requests_fail(self):
        a = req_from(self.rows[0])
        b = req_from(self.rows[0], {"field_tags": "CODE1949|COUNTY_CH|DCODE|PCODE|PROV_CH"})
        rep = H.run(self.rows, [a, b])
        self.assertEqual(rep["summary"]["conflicting_request_groups"], 1)
        self.assertEqual(rep["results"][1]["status"], "fail")
        self.assertIn("conflicting_duplicate_requests", rep["results"][1]["problems"])

    def test_empty_batch_not_pass(self):
        rep = H.run(self.rows, [])
        self.assertEqual(rep["summary"]["overall_status"], "EMPTY")
        self.assertFalse(rep["summary"]["full_pass"])
        self.assertEqual(rep["summary"]["ok"], 0)

    def test_partial_batch_incomplete_not_full_pass(self):
        rep = H.run(self.rows, [req_from(self.rows[0])])
        self.assertEqual(rep["summary"]["overall_status"], "INCOMPLETE")
        self.assertFalse(rep["summary"]["full_pass"])
        self.assertEqual(rep["summary"]["unchecked_inventory_ids"], len(self.rows) - 1)

    def test_unknown_level_and_missing_key_fail(self):
        rep = H.run(self.rows, [{"inventory_id": "berkeley-s7cx05", "level": "Town", "year": 1949,
                                 "first_feature_typeName": "s7cx05", "field_tags": "CODE1949|COUNTY_CH"}])
        self.assertEqual(rep["results"][0]["status"], "fail")
        rep2 = H.run(self.rows, [{"inventory_id": "", "level": "", "year": 0}])
        self.assertTrue(rep2["results"][0]["status"] == "fail")


class TestSamples(unittest.TestCase):
    def setUp(self):
        self.rows = base_rows()

    def test_sample_cannot_override_identity(self):
        req = {"inventory_id": "berkeley-s7cx05", "level": "County Boundaries, China", "year": 1949}
        samples = {"berkeley-s7cx05": {"inventory_id": "berkeley-other", "year": 2000,
                                       "first_feature_typeName": "s7cx05",
                                       "field_tags": "CODE1949|COUNTY_CH|DCODE|PCODE|PROV_CH"}}
        rep = H.run(self.rows, [req], samples)
        r = rep["results"][0]
        self.assertEqual(r["status"], "fail")
        self.assertIn("sample_identity_conflict:inventory_id", r["problems"])
        self.assertIn("sample_identity_conflict:year", r["problems"])
        # identity unchanged from the request
        self.assertEqual(r["inventory_id"], "berkeley-s7cx05")
        self.assertEqual(r["year"], 1949)

    def test_sample_fills_missing_observed_fields(self):
        req = {"inventory_id": "berkeley-s7cx05", "level": "County Boundaries, China", "year": 1949}
        samples = {"berkeley-s7cx05": {"first_feature_typeName": "s7cx05",
                                       "field_tags": "CODE1949|COUNTY_CH|DCODE|PCODE|PROV_CH"}}
        rep = H.run(self.rows, [req], samples)
        r = rep["results"][0]
        self.assertEqual(r["status"], "ok")
        self.assertIn("sample_filled:first_feature_typeName", r["signals"])
        self.assertIn("sample_filled:field_tags", r["signals"])

    def test_sample_cannot_overwrite_existing_observed(self):
        req = req_from(self.rows[0])
        samples = {"berkeley-s7cx05": {"first_feature_typeName": "s7other",
                                       "field_tags": "CODE1949|COUNTY_CH|DCODE|PCODE|PROV_CH"}}
        rep = H.run(self.rows, [req], samples)
        r = rep["results"][0]
        self.assertEqual(r["status"], "fail")
        self.assertIn("sample_observed_conflict:first_feature_typeName", r["problems"])

    def test_sample_identity_echo_is_noted_not_problem(self):
        req = req_from(self.rows[0])
        samples = {"berkeley-s7cx05": {"inventory_id": "berkeley-s7cx05", "year": 1949,
                                       "first_feature_typeName": "s7cx05"}}
        rep = H.run(self.rows, [req], samples)
        self.assertEqual(rep["results"][0]["status"], "ok")
        self.assertTrue(any("sample_identity_echo_ignored" in s for s in rep["results"][0]["signals"]))

    def test_filename_only_claim_rejected(self):
        rep = H.run(self.rows, [{"inventory_id": "berkeley-s7cx05", "level": "County Boundaries, China", "year": 1949}])
        self.assertEqual(rep["results"][0]["status"], "fail")
        self.assertIn("no_field_signature", rep["results"][0]["problems"])

    def test_city1_title_exception_note(self):
        rep = H.run(self.rows, [req_from(self.rows[10])])
        r = rep["results"][0]
        self.assertEqual(r["status"], "ok")
        self.assertTrue(any("City1" in n for n in r["notes"]))

    def test_type_duplicate_year_report(self):
        # 1992 City shares s7qm52 with 1991 City -> wrong-layer fail
        rows = [r for r in self.rows if r["inventory_id"] != "berkeley-s7b98p"] + [
            {"inventory_id": "berkeley-s7b98p", "inventory_title": "City Boundaries, China, 1992",
             "level": "City Boundaries, China", "year": "1992", "typeName": "s7qm52",
             "field_tags": "DCODE|CITY_CN|PCODE|PROV_CN|CITY_EN"}]
        idx = [r for r in rows if r["inventory_id"] == "berkeley-s7b98p"][0]
        req = {"inventory_id": "berkeley-s7b98p", "level": "City Boundaries, China", "year": 1992,
               "first_feature_typeName": "s7qm52", "field_tags": idx["field_tags"]}
        rep = H.run(rows, [req])
        r = rep["results"][0]
        self.assertEqual(r["status"], "fail")
        self.assertIn("typeName_mismatch_inventory", r["problems"])
        self.assertIn("duplicate_typeName_across_layers", r["problems"])
        self.assertGreaterEqual(rep["summary"]["duplicate_typeName_groups"], 1)


class TestCli(unittest.TestCase):
    def test_cli_creates_new_only_and_no_force(self):
        rows = base_rows()
        with tempfile.TemporaryDirectory() as td:
            idx = os.path.join(td, "idx.csv")
            import csv as _csv
            with open(idx, "w", encoding="utf-8-sig", newline="") as fh:
                w = _csv.writer(fh)
                w.writerow(["inventory_id", "inventory_title", "level", "year", "typeName", "field_tags"])
                for r in rows:
                    w.writerow([r["inventory_id"], r["inventory_title"], r["level"], r["year"], r["typeName"], r["field_tags"]])
            req = os.path.join(td, "req.json")
            with open(req, "w", encoding="utf-8") as fh:
                json.dump([req_from(r) for r in rows], fh)
            out = os.path.join(td, "out.json")
            self.assertEqual(H.main(["--header-index", idx, "--requests", req, "--json-out", out]), 0)
            self.assertTrue(os.path.exists(out))
            self.assertEqual(H.main(["--header-index", idx, "--requests", req, "--json-out", out]), 2)
            with self.assertRaises(SystemExit) as cm:
                H.main(["--header-index", idx, "--requests", req,
                        "--json-out", os.path.join(td, "out2.json"), "--force"])
            self.assertEqual(cm.exception.code, 2)
            # output pointed at an input path is refused
            self.assertEqual(H.main(["--header-index", idx, "--requests", req, "--json-out", req]), 2)

    def test_cli_empty_batch_is_not_success(self):
        rows = base_rows()
        with tempfile.TemporaryDirectory() as td:
            idx = os.path.join(td, "idx.csv")
            import csv as _csv
            with open(idx, "w", encoding="utf-8-sig", newline="") as fh:
                w = _csv.writer(fh)
                w.writerow(["inventory_id", "inventory_title", "level", "year", "typeName", "field_tags"])
                for r in rows:
                    w.writerow([r["inventory_id"], r["inventory_title"], r["level"], r["year"], r["typeName"], r["field_tags"]])
            req = os.path.join(td, "req.json")
            with open(req, "w", encoding="utf-8") as fh:
                json.dump([], fh)
            out = os.path.join(td, "out.json")
            self.assertEqual(H.main(["--header-index", idx, "--requests", req, "--json-out", out]), 3)
            with open(out, "r", encoding="utf-8") as fh:
                rep = json.load(fh)
            self.assertEqual(rep["summary"]["overall_status"], "EMPTY")


if __name__ == "__main__":
    unittest.main()
