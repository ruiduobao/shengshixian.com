"""qa/audit_feature_identity.py 单元测试：纯逻辑，不触碰真实大库。"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

QA_DIR = Path(__file__).resolve().parent
ROOT = QA_DIR.parent
for _p in (str(QA_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import audit_feature_identity as audit  # noqa: E402


class ClassifyPcodeTests(unittest.TestCase):
    def test_no_diff(self):
        self.assertIsNone(audit.classify_pcode(2000, "county", "110000", "110000", "北京"))
        self.assertIsNone(audit.classify_pcode(2000, "county", "", "110000", "北京"))

    def test_format_zero(self):
        self.assertEqual(
            audit.classify_pcode(1990, "county", "000000", "0", "中朝共有")[0],
            "PCODE_FORMAT_ZERO",
        )

    def test_special_carrier(self):
        self.assertEqual(
            audit.classify_pcode(1995, "county", "000000", "820000", "澳门地区")[0],
            "PCODE_SPECIAL_CARRIER",
        )

    def test_true_mislabel(self):
        # 目录中朝共有被标到海南省，原图为 0 —— 不可解释，应判为高优先级错标。
        result = audit.classify_pcode(1995, "county", "460000", "0", "中朝共有")
        self.assertIsNotNone(result)
        self.assertEqual(result[0], "PCODE_MISLABEL")
        self.assertEqual(result[1], "HIGH")

    def test_ordinary_mislabel(self):
        result = audit.classify_pcode(2020, "county", "110000", "310000", "某县")
        self.assertEqual(result[0], "PCODE_MISLABEL")


class CompareFieldTests(unittest.TestCase):
    def test_both_nonempty_differ(self):
        self.assertEqual(audit.compare_field("甲", "乙"), "DIFF")

    def test_empty_side_ignored(self):
        self.assertIsNone(audit.compare_field("", "乙"))
        self.assertIsNone(audit.compare_field("甲", ""))

    def test_equal(self):
        self.assertIsNone(audit.compare_field("甲", "甲"))


class FallbackIdTests(unittest.TestCase):
    def test_deterministic(self):
        a = audit.fallback_feature_id(2020, "county", "110101", "东城区", 0)
        b = audit.fallback_feature_id(2020, "county", "110101", "东城区", 0)
        self.assertEqual(a, b)
        self.assertEqual(len(a), 64)

    def test_prior_changes_id(self):
        a = audit.fallback_feature_id(2020, "county", "110101", "东城区", 0)
        b = audit.fallback_feature_id(2020, "county", "110101", "东城区", 1)
        self.assertNotEqual(a, b)

    def test_matches_expected_hash(self):
        import hashlib
        expected = hashlib.sha256("ctamap|2020|county|110101|东城区".encode("utf-8")).hexdigest()
        self.assertEqual(
            audit.fallback_feature_id(2020, "county", "110101", "东城区", 0),
            expected,
        )


class ResolveIdentitiesTests(unittest.TestCase):
    def _row(self, fid, code, name, pcode=""):
        return {
            "fid": fid, "code": code, "name": name, "kind": "", "pcode": pcode, "pname": "",
            "_code_raw": code, "_name_raw": name,
        }

    def test_catalog_binding_wins(self):
        raw = [self._row(1, "110101", "东城区", "110000")]
        cat = {1: {"feature_id": "cat-id", "props": {"featureId": "cat-id", "code": "110101", "name": "东城区"},
                   "identity": {}, "row_province": "110000", "invalid": False}}
        out = audit.resolve_identities(raw, cat, {}, 2020, "county")
        self.assertEqual(out[1]["featureId"], "cat-id")
        self.assertEqual(out[1]["source"], "catalog")

    def test_reference_binding(self):
        raw = [self._row(5, "110109", "第八区", "110000")]
        ref = {5: {"featureId": "ref-id", "code": "110109", "name": "第八区"}}
        out = audit.resolve_identities(raw, {}, ref, 1950, "county")
        self.assertEqual(out[5]["featureId"], "ref-id")
        self.assertEqual(out[5]["source"], "reference")

    def test_reference_failed_check_falls_back(self):
        raw = [self._row(5, "110109", "第八区")]
        # 参考名称与原图不符 -> 校验失败，回退。
        ref = {5: {"featureId": "ref-id", "code": "110109", "name": "别的名字"}}
        out = audit.resolve_identities(raw, {}, ref, 1950, "county")
        self.assertEqual(out[5]["source"], "fallback")
        self.assertNotEqual(out[5]["featureId"], "ref-id")

    def test_duplicate_rows_get_distinct_fallback_ids(self):
        raw = [self._row(10, "000000", "同名"), self._row(11, "000000", "同名")]
        out = audit.resolve_identities(raw, {}, {}, 2020, "county")
        self.assertNotEqual(out[10]["featureId"], out[11]["featureId"])
        self.assertEqual(out[10]["featureId"], audit.fallback_feature_id(2020, "county", "000000", "同名", 0))
        self.assertEqual(out[11]["featureId"], audit.fallback_feature_id(2020, "county", "000000", "同名", 1))

    def test_catalog_invalid_goes_fallback(self):
        raw = [self._row(1, "110101", "东城区")]
        cat = {1: {"feature_id": "bad", "props": {}, "identity": {}, "invalid": True}}
        out = audit.resolve_identities(raw, cat, {}, 2020, "county")
        self.assertEqual(out[1]["source"], "fallback")


class ParseYearsTests(unittest.TestCase):
    def test_full(self):
        years = audit.parse_years("")
        self.assertEqual(years[0], audit.FIRST_YEAR)
        self.assertEqual(years[-1], audit.LAST_YEAR)

    def test_ranges(self):
        self.assertEqual(audit.parse_years("1949,1950,1995-1997"), [1949, 1950, 1995, 1996, 1997])

    def test_out_of_range_dropped(self):
        self.assertEqual(audit.parse_years("1948,1949,2027"), [1949])


class HelpersTests(unittest.TestCase):
    def test_carrier_like(self):
        self.assertTrue(audit.carrier_like("中朝共有"))
        self.assertTrue(audit.carrier_like("某地", "0"))
        self.assertFalse(audit.carrier_like("北京市", "110000"))

    def test_finding_shape(self):
        f = audit.finding(2020, "county", "X", "HIGH", 1,
                          {"featureId": "a", "code": "1", "name": "n"},
                          {"code": "2", "name": "m"}, "note")
        self.assertEqual(f["year"], 2020)
        self.assertEqual(f["catalog_code"], "1")
        self.assertEqual(f["raw_code"], "2")
        self.assertEqual(f["note"], "note")


if __name__ == "__main__":
    unittest.main(verbosity=2)
