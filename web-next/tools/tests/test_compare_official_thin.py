#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Short fixture tests for compare_official_thin.py (standard library only)."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOL = HERE.parent / "compare_official_thin.py"
FIX = HERE / "fixtures"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_tool(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(TOOL), *args],
        capture_output=True, text=True, encoding="utf-8",
    )


class OfficialThinCompareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="official_thin_test_")
        self.out = Path(self.tmp.name) / "out.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_html_format_and_non_error_carriers(self):
        r = run_tool(
            "--year", "2020",
            "--official", str(FIX / "official_html.html"),
            "--thin", str(FIX / "thin_html.json"),
            "--output", str(self.out),
            "--expected-official-sha256", sha(FIX / "official_html.html"),
            "--expected-thin-sha256", sha(FIX / "thin_html.json"),
        )
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        d = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(d["anchor"]["cutoff"], "2019-12-31")
        self.assertEqual(d["formal_diff_counts"], {
            "province_missing": 0, "province_extra_review": 0, "province_name_diff": 0,
            "prefecture_missing": 0, "prefecture_extra_review": 0, "prefecture_name_diff": 0,
            "county_missing_review": 0, "county_extra_review": 0, "county_name_diff_review": 0,
        })
        self.assertEqual(d["official"]["by_level"], {"province": 3, "prefecture": 1, "county": 2})
        self.assertEqual(len(d["layers"]["prefecture"]["extra_carriers"]), 1)
        self.assertEqual(len(d["layers"]["county"]["special_00_carriers"]), 1)
        self.assertEqual(len(d["layers"]["county"]["placeholders"]), 1)
        self.assertEqual(d["confirmed_candidates"], [])

    def test_text_format_review_classes_not_confirmed(self):
        r = run_tool(
            "--year", "1994",
            "--official", str(FIX / "official_text.txt"),
            "--thin", str(FIX / "thin_text.json"),
            "--output", str(self.out),
        )
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        d = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(d["anchor"]["cutoff"], "1993-12-31")
        self.assertEqual(d["formal_diff_counts"]["county_missing_review"], 2)
        self.assertEqual(d["formal_diff_counts"]["county_extra_review"], 2)
        self.assertEqual(d["formal_diff_counts"]["county_name_diff_review"], 1)
        classes = {x["class"] for x in d["review_items"]}
        self.assertIn("same_name_other_cta_code_position_review", classes)
        self.assertIn("same_name_other_official_code_position_review", classes)
        self.assertIn("county_missing_name_absent_review", classes)
        self.assertIn("county_extra_name_absent_review", classes)
        self.assertIn("same_code_name_text_diff_review", classes)
        self.assertTrue(all(x["status"] == "needs_evidence_not_confirmed_error" for x in d["review_items"]))
        self.assertEqual(d["confirmed_candidates"], [])
        self.assertEqual(len(d["code_position_groups"]), 1)

    def test_spaced_excel_html_cutoff_anchor_true(self):
        r = run_tool(
            "--year", "1990",
            "--official", str(FIX / "official_spaced_cutoff.html"),
            "--thin", str(FIX / "thin_spaced_cutoff.json"),
            "--output", str(self.out),
        )
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        d = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(d["anchor"]["cutoff"], "1989-12-31")
        self.assertTrue(d["anchor"]["official_plain_text_mentions_cutoff_year"])
        self.assertEqual(d["formal_diff_counts"]["county_missing_review"], 0)
        self.assertEqual(d["confirmed_candidates"], [])

    def test_cjk_internal_space_matches_and_raw_display_preserved(self):
        r = run_tool(
            "--year", "2015",
            "--official", str(FIX / "official_cjk_space.html"),
            "--thin", str(FIX / "thin_cjk_space.json"),
            "--output", str(self.out),
        )
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        d = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(d["formal_diff_counts"], {
            "province_missing": 0, "province_extra_review": 0, "province_name_diff": 0,
            "prefecture_missing": 0, "prefecture_extra_review": 0, "prefecture_name_diff": 0,
            "county_missing_review": 0, "county_extra_review": 0, "county_name_diff_review": 0,
        })
        self.assertEqual(len(d["normalized_cjk_space_matches"]), 1)
        m = d["normalized_cjk_space_matches"][0]
        self.assertEqual(m["code"], "440117")
        self.assertEqual(m["official_raw"], "从化 区")
        self.assertEqual(m["cta_raw"], "从化区")
        self.assertEqual(m["match_key"], "从化区")
        self.assertEqual(d["confirmed_candidates"], [])

    def test_quoted_printable_and_sha_mismatch(self):
        r = run_tool(
            "--year", "2016",
            "--official", str(FIX / "official_qp.mhtml"),
            "--thin", str(FIX / "thin_qp.json"),
            "--output", str(self.out),
        )
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        d = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertTrue(d["pins"]["official"]["format"]["quoted_printable_decoded"])
        self.assertEqual(d["formal_diff_counts"]["county_missing_review"], 0)
        self.assertEqual(d["official"]["by_level"], {"province": 1, "prefecture": 0, "county": 1})

        bad = run_tool(
            "--year", "2016",
            "--official", str(FIX / "official_qp.mhtml"),
            "--thin", str(FIX / "thin_qp.json"),
            "--output", str(self.out),
            "--expected-official-sha256", "0" * 64,
        )
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("sha256 mismatch", bad.stderr + bad.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
