#!/usr/bin/env python3
"""Offline companion tests for qa/check_native_precision.py.

These tests do not touch the network or real data; they lock the acceptance
code's codec, attribute-column mapping, ambiguity handling, empty-geometry
matching, graded public-subset rule, and response header validation.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import struct
import unittest
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parent / "check_native_precision.py"
spec = importlib.util.spec_from_file_location("check_native_precision", MODULE_PATH)
cnp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cnp)


def _wkb_polygon(ring, little=True):
    bo = "<" if little else ">"
    data = bytearray()
    data.append(1 if little else 0)
    data += struct.pack(bo + "I", 3)  # Polygon
    data += struct.pack(bo + "I", 1)  # one ring
    data += struct.pack(bo + "I", len(ring))
    for x, y in ring:
        data += struct.pack(bo + "dd", x, y)
    return bytes(data)


def _gpkg(blob, flags=0x01):
    # flags=0x01: little-endian, no envelope; srs 4326
    return b"GP\x00" + bytes([flags]) + struct.pack("<i", 4326) + blob


class Row(dict):
    def keys(self):
        return super().keys()


class CodecTests(unittest.TestCase):
    def test_decode_polygon_exact(self):
        ring = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 0.0)]
        geom, reason = cnp.decode_gpkg_geometry(_gpkg(_wkb_polygon(ring)))
        self.assertIsNone(reason)
        self.assertEqual(geom, ((((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 0.0)),),))

    def test_decode_multipolygon(self):
        ring = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 0.0)]
        child = _wkb_polygon(ring)
        mp = bytearray([1]) + struct.pack("<I", 6) + struct.pack("<I", 1) + child
        geom, reason = cnp.decode_gpkg_geometry(_gpkg(bytes(mp)))
        self.assertIsNone(reason)
        self.assertEqual(len(geom), 1)
        self.assertEqual(cnp.geom_stats(geom)["parts"], 1)

    def test_empty_flag_and_zero_blob(self):
        self.assertEqual(cnp.decode_gpkg_geometry(_gpkg(b"", flags=0x11)), (None, "empty_gpkg_flag"))
        self.assertEqual(cnp.decode_gpkg_geometry(b""), (None, "empty_gpkg_blob"))
        self.assertEqual(cnp.decode_gpkg_geometry(None), (None, "null_gpkg_geometry"))

    def test_rejects_extended_and_trailing(self):
        ring = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 0.0)]
        with self.assertRaises(ValueError):
            cnp.decode_gpkg_geometry(_gpkg(_wkb_polygon(ring), flags=0x21))
        with self.assertRaises(ValueError):
            cnp.decode_gpkg_geometry(_gpkg(_wkb_polygon(ring)) + b"\x00")

    def test_decode_geojson(self):
        g = {"type": "Polygon",
             "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]}
        geom, reason = cnp.decode_geojson_geometry(g)
        self.assertIsNone(reason)
        self.assertEqual(cnp.geom_stats(geom)["points"], 4)
        self.assertEqual(cnp.decode_geojson_geometry(None), (None, "null_geometry"))
        self.assertEqual(cnp.decode_geojson_geometry({"type": "MultiPolygon", "coordinates": []}),
                         (None, "empty_coordinates"))


class AttributeMappingTests(unittest.TestCase):
    def test_prefecture_uses_place_and_code_not_parent_columns(self):
        row = Row({"地名": "土默特旗", "地级": "省直辖行政单位", "区划码": "189021",
                   "地级码": "189000", "地级类": "地区", "省级": "绥远省", "省级码": "180000"})
        meta = cnp._row_meta(row, "prefecture")
        self.assertEqual(meta["code"], "189021")
        self.assertEqual(meta["name"], "土默特旗")
        self.assertEqual(meta["kind"], "地区")
        self.assertEqual(meta["provinceCode"], "180000")
        self.assertEqual(meta["provinceName"], "绥远省")

    def test_expected_row_reports_ambiguity(self):
        rows = [{"meta": {"code": "1", "name": "a", "provinceCode": "2"}},
                {"meta": {"code": "1", "name": "a", "provinceCode": "2"}}]
        pool = {(r["meta"]["code"], r["meta"]["name"], r["meta"]["provinceCode"]): [r] for r in rows}
        # build_collection equivalent used by verify_case
        out = {}
        for r in rows:
            out.setdefault((r["meta"]["code"], r["meta"]["name"], r["meta"]["provinceCode"]), []).append(r)
        row, error = cnp._expected_row(out, {"code": "1", "name": "a", "provinceCode": "2"})
        self.assertIsNotNone(row)
        self.assertIn("ambiguous", error)

    def test_graded_public_absent_only_for_reference_members(self):
        row = {"fid": 2110}
        self.assertTrue(cnp._graded_public_absent(1954, "county", row, {2110}))
        self.assertFalse(cnp._graded_public_absent(1954, "county", {"fid": 1}, {2110}))
        self.assertFalse(cnp._graded_public_absent(1995, "county", row, {2110}))


class ResponseValidationTests(unittest.TestCase):
    def test_header_errors_detect_missing_and_mismatch(self):
        body = b'{"type":"FeatureCollection","precision":"native","features":[]}'
        good = {"content-type": "application/json; charset=utf-8", "cache-control": "no-store",
                "x-content-type-options": "nosniff", "x-request-id": "abc",
                "content-length": str(len(body))}
        self.assertEqual(cnp._header_errors(good, body), [])
        bad = dict(good, **{"content-length": "1", "cache-control": "max-age=60"})
        errors = cnp._header_errors(bad, body)
        self.assertTrue(any("content-length" in e for e in errors))
        self.assertTrue(any("cache-control" in e for e in errors))

    def test_http_get_json_validates_headers_and_precision(self):
        body = json.dumps({"type": "FeatureCollection", "precision": "native",
                           "features": []}).encode()
        headers = {"content-type": "application/json; charset=utf-8",
                   "cache-control": "no-store", "x-content-type-options": "nosniff",
                   "x-request-id": "r", "content-length": str(len(body))}
        with mock.patch.object(cnp, "_http_request",
                               return_value={"status": 200, "headers": headers, "body": body}):
            self.assertEqual(cnp._http_get_json("http://x", "/api/native-features", {}, 1), [])
        wrong = json.dumps({"type": "FeatureCollection", "precision": "simplified",
                            "features": []}).encode()
        headers2 = dict(headers, **{"content-length": str(len(wrong))})
        with mock.patch.object(cnp, "_http_request",
                               return_value={"status": 200, "headers": headers2, "body": wrong}):
            with self.assertRaises(ValueError):
                cnp._http_get_json("http://x", "/api/native-features", {}, 1)


class EmptyGeometryAcceptanceTests(unittest.TestCase):
    def test_both_empty_is_match_not_failure(self):
        source_row = {"fid": 2110, "meta": {"code": "320115", "name": "第十区", "level": "county",
                                            "provinceCode": "320000", "provinceName": "江苏省",
                                            "kind": "县级类"},
                      "_path": "x", "_layer": "T1954_county"}
        feature = {"type": "Feature",
                   "properties": {"featureId": "f1", "code": "320115", "name": "第十区",
                                  "level": "county", "provinceCode": "320000",
                                  "provinceName": "江苏省", "year": 1954, "kind": "县级类"},
                   "geometry": None}
        args = argparse.Namespace(
            api="http://x", endpoint="/api/native-features", by_feature_id=False,
            strict=False, cases="", max_sample=4, timeout=1.0, max_dev_ops=100,
            all_dev=False, r1_dir=".", r2_dir=".", guangdong_dir=".",
            graded_dir=".", public_root=".", list_cases=False)
        case = {"name": "js1954-empty-county", "year": 1954, "level": "county",
                "province": "320000", "codes": ["320115"]}
        totals = cnp.Totals()
        with mock.patch.object(cnp, "load_gpkg_rows", return_value=[source_row]), \
                mock.patch.object(cnp, "_http_get_json", return_value=[feature]), \
                mock.patch.object(cnp, "load_public_features", return_value=[]), \
                mock.patch.object(cnp, "_ensure_geom", return_value=(None, "empty_gpkg_blob")), \
                mock.patch.object(cnp, "_graded_catalog_only_fids", return_value={2110}):
            cnp.verify_case(case, args, totals)
        self.assertEqual(totals.failures, 0)
        self.assertEqual(totals.empty, 1)
        self.assertEqual(totals.public_graded_absent, 1)


if __name__ == "__main__":
    unittest.main()
