#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Synthetic tests for berkeley_name_compat (v2), no restricted inputs."""

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.dirname(HERE)
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

import berkeley_name_compat as B  # noqa: E402


def make_xml(tmpdir, name, features, ns="UCB"):
    """features: list of dict tag->value (plus fid automatic)."""
    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<wfs:FeatureCollection xmlns="http://www.opengis.net/wfs" xmlns:wfs="http://www.opengis.net/wfs" '
             'xmlns:UCB="http://UCB" xmlns:gml="http://www.opengis.net/gml">']
    for i, feat in enumerate(features, 1):
        parts.append('<gml:featureMember><UCB:synthetic fid="synthetic.%d">' % i)
        for k, v in feat.items():
            parts.append('<UCB:%s>%s</UCB:%s>' % (k, v, k))
        parts.append('</UCB:synthetic></gml:featureMember>')
    parts.append('</wfs:FeatureCollection>')
    p = os.path.join(tmpdir, name)
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("".join(parts))
    return p


class TestNameCompat(unittest.TestCase):
    def test_county_ch_preferred(self):
        vals = {"COUNTY_CH": "甲县", "CODE1992": "110101"}
        chosen, res = B.choose_name(vals, 1992, "County")
        self.assertEqual(chosen, "甲县")
        self.assertEqual(res, "SINGLE_SOURCE")

    def test_county_cn_1990_1991(self):
        for yr in (1990, 1991):
            vals = {"COUNTY_CN": "东城区", "CODE%d" % yr: "110101"}
            chosen, res = B.choose_name(vals, yr, "County")
            self.assertEqual(chosen, "东城区")
            self.assertEqual(res, "SINGLE_SOURCE")

    def test_both_agree_not_conflict(self):
        vals = {"COUNTY_CH": "甲县", "COUNTY_CN": "甲县", "CODE1990": "110101"}
        chosen, res = B.choose_name(vals, 1990, "County")
        self.assertEqual(chosen, "甲县")
        self.assertEqual(res, "BOTH_AGREE")

    def test_both_conflict_needs_review(self):
        vals = {"COUNTY_CH": "甲县", "COUNTY_CN": "乙县", "CODE1990": "110101"}
        chosen, res = B.choose_name(vals, 1990, "County")
        self.assertEqual(chosen, "")
        self.assertEqual(res, "CONFLICT_NEEDS_REVIEW")

    def test_no_name_field(self):
        vals = {"CITY_CH": "北京市", "CODE1994": "110101"}
        chosen, res = B.choose_name(vals, 1994, "County")
        self.assertEqual(chosen, "")
        self.assertEqual(res, "NO_NAME_FIELD")

    def test_province_pname_2014(self):
        vals = {"PNAME": "北京市", "SNAME": "Beijing", "CODE2014": "110000"}
        chosen, res = B.choose_name(vals, 2014, "Province")
        self.assertEqual(chosen, "北京市")
        self.assertEqual(res, "SINGLE_SOURCE")

    def test_scan_small_xml_counts_and_no_names(self):
        feats = [
            {"CODE1990": "110101", "COUNTY_CN": "东城区", "CITY_CN": "北京市辖区", "PROV_CH": "北京市"},
            {"CODE1990": "110102", "COUNTY_CN": "西城区", "CITY_CN": "北京市辖区", "PROV_CH": "北京市"},
            {"CODE1990": "110105", "COUNTY_CN": "", "CITY_CH": "北京市辖区", "PROV_CH": "北京市"},
        ]
        with tempfile.TemporaryDirectory() as td:
            p = make_xml(td, "CODE1990.xml", feats)
            rep = B.scan_small_xml(p, "County", 1990)
        self.assertEqual(rep["feature_count"], 3)
        self.assertEqual(rep["code_nonempty"], 3)
        self.assertEqual(rep["name_field_nonempty"].get("COUNTY_CN"), 2)
        self.assertEqual(rep["name_resolution"].get("SINGLE_SOURCE"), 2)
        self.assertEqual(rep["name_resolution"].get("NO_NAME_FIELD"), 1)
        self.assertEqual(rep["conflict_needs_review_count"], 0)
        self.assertEqual(rep["layer_shape"], "county_like")
        self.assertNotIn("东城区", str(rep))
        self.assertNotIn("110101", str(rep))

    def test_scan_conflict_count(self):
        feats = [
            {"CODE1991": "110101", "COUNTY_CN": "东城区", "COUNTY_CH": "东城"},
            {"CODE1991": "110102", "COUNTY_CN": "西城区", "COUNTY_CH": "西城区"},
        ]
        with tempfile.TemporaryDirectory() as td:
            p = make_xml(td, "CODE1991.xml", feats)
            rep = B.scan_small_xml(p, "County", 1991)
        self.assertEqual(rep["conflict_needs_review_count"], 1)
        self.assertEqual(rep["name_resolution"].get("CONFLICT_NEEDS_REVIEW"), 1)
        self.assertEqual(rep["name_resolution"].get("BOTH_AGREE"), 1)

    def test_scan_detects_city_layer_as_county(self):
        feats = [
            {"CITY_CH": "北京市", "CITY_EN": "Beijing", "DCODE": "1101", "PCODE": "11", "PROV_CH": "北京市"},
        ]
        with tempfile.TemporaryDirectory() as td:
            p = make_xml(td, "CODE1994.xml", feats)
            rep = B.scan_small_xml(p, "County", 1994)
        self.assertEqual(rep["layer_shape"], "city_or_province_like")
        self.assertEqual(rep["code_nonempty"], 0)
        self.assertEqual(rep["name_resolution"].get("NO_NAME_FIELD"), 1)

    def test_scan_detects_city_cn_1991_city(self):
        feats = [{"CITY_CN": "北京市辖区", "DCODE": "1101", "PCODE": "11", "PROV_CN": "北京市"}]
        with tempfile.TemporaryDirectory() as td:
            p = make_xml(td, "city1991.xml", feats)
            rep = B.scan_small_xml(p, "City", 1991)
        self.assertEqual(rep["name_field_nonempty"].get("CITY_CN"), 1)
        self.assertEqual(rep["layer_shape"], "city_or_province_like")

    def test_scan_parse_error_handled(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "bad.xml")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("<not-xml")
            rep = B.scan_small_xml(p, "County", 1990)
        self.assertEqual(rep.get("error"), "xml_parse_error")

    def test_masked_sample_row_has_no_values(self):
        row = B.masked_sample_row({"COUNTY_CN": "东城区", "CODE1990": "110101"}, 1990, "County")
        self.assertEqual(row["name_resolution"], "SINGLE_SOURCE")
        self.assertFalse(row["needs_review"])
        self.assertNotIn("东城区", str(row))
        self.assertNotIn("110101", str(row))


if __name__ == "__main__":
    unittest.main()
