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

    def test_star_footnote_note_code90_single_trailing_star_controls_only(self):
        note = ("注：1.台湾省、香港特别行政区和澳门特别行政区暂缺地市和区县信息。 "
                "2.标记“*”的行政区划代码第三、四位90表示省（自治区）直辖县级行政区划汇总码。")
        province = {"level": "province", "code": "410000", "name": "河南省",
                    "kind": "省", "provinceCode": "410000"}

        def make_official(rows, footer=note):
            body = "".join(f"<tr><td>{c}</td><td>{n}</td></tr>" for c, n in rows)
            foot = f"<tr><td>{footer}</td><td></td></tr>" if footer else ""
            return f"<html><body><table>\n{body}\n{foot}\n</table></body></html>\n"

        def run_case(name, official_html, thin_rows):
            official = Path(self.tmp.name) / f"{name}.html"
            thin = Path(self.tmp.name) / f"{name}.json"
            official.write_text(official_html, encoding="utf-8")
            thin.write_text(json.dumps({"results": thin_rows}, ensure_ascii=False), encoding="utf-8")
            r = run_tool("--year", "2023", "--official", str(official),
                         "--thin", str(thin), "--output", str(self.out))
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            return json.loads(self.out.read_text(encoding="utf-8"))

        county = lambda code, name, kind="省直辖县级行政区划": {
            "level": "county", "code": code, "name": name, "kind": kind, "provinceCode": "410000"}

        # Positive: same-table explicit note + code positions 3-4=90 + single trailing star.
        d = run_case("star_positive",
                     make_official([("410000", "河南省"), ("419001", "济源市*")]),
                     [province, county("419001", "济源市")])
        self.assertEqual(d["formal_diff_counts"]["county_name_diff_review"], 0)
        fn = d["footnote_normalization"]
        self.assertTrue(fn["enabled"])
        self.assertEqual(fn["normalized_count"], 1)
        self.assertEqual(fn["normalized_rows"][0]["official_display_raw"], "济源市*")
        self.assertEqual(fn["normalized_rows"][0]["official_comparison_name"], "济源市")
        self.assertTrue(fn["raw_display_preserved"])
        self.assertFalse(fn["generic_strip"])

        # Negative: star on a code whose positions 3-4 are not 90 stays reported.
        d = run_case("star_code_mismatch",
                     make_official([("410000", "河南省"), ("410105", "金水区*")]),
                     [province, county("410105", "金水区", "市辖区")])
        self.assertEqual(d["formal_diff_counts"]["county_name_diff_review"], 1)
        fn = d["footnote_normalization"]
        self.assertFalse(fn["enabled"])
        self.assertEqual(fn["normalized_count"], 0)
        self.assertEqual([x["code"] for x in fn["untouched_star_rows"]], ["410105"])
        self.assertEqual(d["review_items"][0]["official"], "金水区*")

        # Negative: multiple stars or a star inside the name are not stripped.
        d = run_case("star_bad_shape",
                     make_official([("410000", "河南省"), ("419001", "济源市**"), ("419002", "济*源市")]),
                     [province, county("419001", "济源市"), county("419002", "济源市")])
        self.assertEqual(d["formal_diff_counts"]["county_name_diff_review"], 2)
        fn = d["footnote_normalization"]
        self.assertFalse(fn["enabled"])
        self.assertEqual(fn["normalized_count"], 0)
        self.assertEqual(sorted(x["official_display_raw"] for x in fn["untouched_star_rows"]),
                         ["济*源市", "济源市**"])

        # Negative: no note, note without explicit star-marker sentence, or note with wrong 90 rule.
        bad_footers = [
            None,
            "注：1.台湾省、香港特别行政区和澳门特别行政区暂缺地市和区县信息。 "
            "2.行政区划代码第三、四位90表示省（自治区）直辖县级行政区划汇总码。",
            "注：1.台湾省、香港特别行政区和澳门特别行政区暂缺地市和区县信息。 "
            "2.标记“*”的行政区划代码第三、四位80表示省（自治区）直辖县级行政区划汇总码。",
        ]
        for i, footer in enumerate(bad_footers):
            d = run_case(f"star_bad_note_{i}",
                         make_official([("410000", "河南省"), ("419001", "济源市*")], footer),
                         [province, county("419001", "济源市")])
            self.assertEqual(d["formal_diff_counts"]["county_name_diff_review"], 1)
            self.assertNotIn("footnote_normalization", d)
            self.assertEqual(d["review_items"][0]["official"], "济源市*")



if __name__ == "__main__":
    unittest.main(verbosity=2)
