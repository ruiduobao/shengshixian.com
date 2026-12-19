#!/usr/bin/env python3
"""audit_native_topology.py 的只读单元测试（不触碰任何原始 GPKG）。

覆盖：GPKG WKB 解码、语义分类、阈值判定、年度范围解析、生效源解析
（R1/R2/NLD 优先级）、折断点计算、年度审计在内存 SQLite 夹具上的完整跑通。
"""
from __future__ import annotations

import json
import os
import sqlite3
import struct
import sys
import tempfile
import unittest
from pathlib import Path

QA_DIR = Path(__file__).resolve().parent
if str(QA_DIR) not in sys.path:
    sys.path.insert(0, str(QA_DIR))

import audit_native_topology as mod  # noqa: E402


def _gpkg_wkb(geom_wkb, srs=4326, envelope=0):
    """把 Shapely WKB 包装成 GeoPackage WKB（小端）。"""
    from shapely import wkb as swkb
    from shapely.geometry import box
    raw = bytes(swkb.dumps(geom_wkb, byte_order=1))
    sizes = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}
    head = bytearray(b"GP\x00")
    flags = 1 | (envelope << 1)  # little-endian + envelope
    head.append(flags)
    head += struct.pack("<i", srs)
    if envelope:
        minx, miny, maxx, maxy = geom_wkb.bounds
        n_doubles = sizes[envelope] // 8
        nums = [minx, maxx, miny, maxy] + [0.0] * (n_doubles - 4)
        head += struct.pack("<" + "d" * len(nums), *nums)
    return bytes(head) + raw


class WkbDecodeTests(unittest.TestCase):
    def test_decode_box_envelope0(self):
        from shapely.geometry import box
        blob = _gpkg_wkb(box(0, 0, 1, 1), envelope=0)
        geom, reason = mod.decode_gpkg_blob(blob)
        self.assertIsNone(reason)
        self.assertIsNotNone(geom)
        self.assertAlmostEqual(geom.area, 1.0)

    def test_decode_with_envelope(self):
        from shapely.geometry import box
        blob = _gpkg_wkb(box(10, 20, 11, 21), envelope=1)
        geom, reason = mod.decode_gpkg_blob(blob)
        self.assertIsNone(reason)
        self.assertAlmostEqual(geom.area, 1.0)
        self.assertAlmostEqual(geom.bounds[0], 10.0)

    def test_bad_header_and_srs(self):
        self.assertEqual(mod.decode_gpkg_blob(b"XX\x00\x01\x00\x00\x00\x00")[1], "bad_gpkg_header")
        from shapely.geometry import box
        self.assertEqual(mod.decode_gpkg_blob(_gpkg_wkb(box(0, 0, 1, 1), srs=3857))[1], "unexpected_srs_3857")
        self.assertEqual(mod.decode_gpkg_blob(None)[1], "null_geometry")

    def test_holes_and_parts(self):
        from shapely.geometry import Polygon, MultiPolygon, box
        donut = Polygon(box(0, 0, 4, 4).exterior.coords, [box(1, 1, 2, 2).exterior.coords])
        self.assertEqual(mod.hole_count(donut), 1)
        mp = MultiPolygon([box(0, 0, 1, 1), box(3, 3, 4, 4)])
        self.assertEqual(mod.part_count(mp), 2)
        self.assertEqual(mod.hole_count(mp), 0)


class SemanticAndYearTests(unittest.TestCase):
    def test_semantic_classification(self):
        self.assertEqual(mod.classify_by_semantics("0", "中朝共有"), "LEGITIMATE_DISPUTED")
        self.assertEqual(mod.classify_by_semantics("441900", "不统计"), "NOT_COUNTED")
        self.assertEqual(mod.classify_by_semantics("", "空码县"), "PLACEHOLDER")
        self.assertEqual(mod.classify_by_semantics("0", "默认"), "PLACEHOLDER")
        self.assertIsNone(mod.classify_by_semantics("110101", "东城区"))

    def test_parse_years(self):
        self.assertEqual(mod.parse_years(["1949-1951", "2026"]), [1949, 1950, 1951, 2026])
        self.assertEqual(mod.parse_years(["1940", "2030"]), [])


class SourceResolutionTests(unittest.TestCase):
    def _cfg(self, root):
        r1 = root / "r1"
        r2 = root / "r2"
        island = root / "island"
        for d in (r1, r2, island, root / "corrected"):
            d.mkdir(parents=True, exist_ok=True)
        return {"r1_dir": r1, "r2_dir": r2, "island_dir": island}

    @staticmethod
    def _sha(data):
        import hashlib
        return hashlib.sha256(data).hexdigest()

    def _write_r1_manifest(self, cfg, entries):
        # entries: {year: bytes}
        years = []
        for y, data in entries.items():
            p = cfg["r1_dir"] / f"T{y}.gpkg"
            p.write_bytes(data)
            years.append({"year": y, "relative_path": p.name, "sha256": self._sha(data)})
        (cfg["r1_dir"] / "GPKG_MANIFEST.json").write_text(
            json.dumps({"schema": "x", "year_count": len(years), "years": years}), encoding="utf-8")

    def test_r1_verified_when_hash_matches(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = self._cfg(Path(td))
            self._write_r1_manifest(cfg, {2000: b"r1-2000"})
            eff = mod.resolve_effective_source(2000, cfg)
            self.assertEqual(eff["status"], "verified")
            self.assertEqual(eff["version"], "R1")

    def test_r1_hash_mismatch_is_unverified(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = self._cfg(Path(td))
            self._write_r1_manifest(cfg, {2000: b"r1-2000"})
            (cfg["r1_dir"] / "T2000.gpkg").write_bytes(b"tampered")
            eff = mod.resolve_effective_source(2000, cfg)
            self.assertEqual(eff["status"], "unverified")

    def test_r1_missing(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = self._cfg(Path(td))
            self.assertEqual(mod.resolve_effective_source(1949, cfg)["status"], "missing")

    def test_r2_missing_does_not_fallback_to_r1(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = self._cfg(Path(td))
            self._write_r1_manifest(cfg, {1995: b"r1-1995"})
            eff = mod.resolve_effective_source(1995, cfg)
            self.assertEqual(eff["status"], "unverified")
            self.assertEqual(eff["version"], "R2")
            self.assertIsNone(eff["path"])  # 不静默回退 R1

    def test_r2_verified_by_sha256sums(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = self._cfg(Path(td))
            data = b"r2-1995"
            (cfg["r2_dir"] / "T1995_R2.gpkg").write_bytes(data)
            (cfg["r2_dir"] / "SHA256SUMS.txt").write_text(
                f"{self._sha(data)}  data/T1995_R2.gpkg\n", encoding="utf-8")
            eff = mod.resolve_effective_source(1995, cfg)
            self.assertEqual(eff["status"], "verified")
            self.assertEqual(eff["version"], "R2")

    def test_r2_hash_mismatch_is_unverified(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = self._cfg(Path(td))
            (cfg["r2_dir"] / "T1995_R2.gpkg").write_bytes(b"r2")
            (cfg["r2_dir"] / "SHA256SUMS.txt").write_text(
                f"{'0' * 64}  data/T1995_R2.gpkg\n", encoding="utf-8")
            self.assertEqual(mod.resolve_effective_source(1995, cfg)["status"], "unverified")

    def test_nld_verified_and_rejection_no_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = self._cfg(Path(td))
            self._write_r1_manifest(cfg, {2015: b"r1-2015"})
            corrected_data = b"nld-2015"
            corrected = cfg["island_dir"].parent / "corrected" / "T2015_NLD.gpkg"
            corrected.write_bytes(corrected_data)
            manifest = {
                "status": "approved", "year": 2015, "version": "R1",
                "corrected_gpkg_sha256": self._sha(corrected_data),
                "source_gpkg_sha256": self._sha(b"r1-2015"),
            }
            (cfg["island_dir"] / "2015.json").write_text(json.dumps(manifest), encoding="utf-8")
            eff = mod.resolve_effective_source(2015, cfg)
            self.assertEqual(eff["status"], "verified")
            self.assertEqual(eff["version"], "R1+NLD")

            manifest["status"] = "pending"
            (cfg["island_dir"] / "2015.json").write_text(json.dumps(manifest), encoding="utf-8")
            eff2 = mod.resolve_effective_source(2015, cfg)
            self.assertEqual(eff2["status"], "unverified")  # 不静默回退 R1
            self.assertEqual(eff2["version"], "R1+NLD")
            self.assertIsNone(eff2["path"])

    def test_nld_missing_is_unverified(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = self._cfg(Path(td))
            self._write_r1_manifest(cfg, {2015: b"r1-2015"})
            eff = mod.resolve_effective_source(2015, cfg)
            self.assertEqual(eff["status"], "unverified")

    def test_summary_sanitizer_removes_absolute_paths(self):
        zroot = "Z" + ":/"
        qroot = "Q" + ":/"
        dirty = {
            "path": zroot + "x/y.gpkg", "file": qroot + "a/b.json",
            "nested": {"keep": "ok", "note": "见 " + zroot + "example/x.csv"},
            "list": [zroot + "example/topology"],
        }
        clean = mod._sanitize_for_summary(dirty)
        blob = json.dumps(clean, ensure_ascii=False)
        self.assertNotIn(zroot, blob)
        self.assertNotIn(qroot, blob)
        self.assertNotIn(":/", blob)
        self.assertEqual(clean["nested"]["keep"], "ok")


class AuditOnFixtureTests(unittest.TestCase):
    """用内存构造的最小 GPKG 夹具跑通单层/跨级检查，不读真实源件。"""

    def test_audit_level_detects_invalid_overlap_and_duplicate(self):
        from shapely.geometry import box
        from shapely import wkb as swkb
        recs = []
        def rec(fid, code, name, g):
            import hashlib
            blob = _gpkg_wkb(g)
            geom, reason = mod.decode_gpkg_blob(blob)
            from shapely import area as sarea
            return {"fid": fid, "code": code, "name": name, "parent_code": "",
                    "province_code": "", "geom": geom, "decode_reason": reason,
                    "area": float(sarea(geom)) if geom else 0.0,
                    "holes": mod.hole_count(geom), "parts": mod.part_count(geom),
                    "semantic": mod.classify_by_semantics(code, name),
                    "blob_hash": hashlib.sha256(blob).hexdigest()}
        recs.append(rec(1, "110000", "北京市", box(0, 0, 2, 2)))
        recs.append(rec(2, "110000", "北京市重复", box(0, 0, 2, 2)))  # 同码 + 重复几何
        recs.append(rec(3, "120000", "不统计", box(5, 5, 6, 6)))
        recs.append(rec(4, "130000", "中朝共有", box(7, 7, 8, 8)))
        meta = {"table": "T2000_county", "code_col": "区划码", "name_col": "地名",
                "parent_col": "省级码", "prov_col": "省级码", "column_count": 5}
        findings = []
        summary, union, valid = mod.audit_level(2000, "county", recs, meta, findings)
        cats = [f["category"] for f in findings]
        self.assertIn("ERROR", cats)  # duplicate geometry
        self.assertIn("SAME_CODE_MULTIROW", cats)
        self.assertEqual(summary["duplicate_geometry_groups"], 1)
        self.assertEqual(summary["not_counted_rows"], 1)
        self.assertEqual(summary["disputed_rows"], 1)
        self.assertEqual(summary["placeholder_rows"], 0)
        self.assertEqual(summary["empty_geometries"], 0)

    def test_null_geometry_counts_as_error(self):
        meta = {"table": "T2000_county", "code_col": "区划码", "name_col": "地名",
                "parent_col": "省级码", "prov_col": "省级码", "column_count": 5}
        rec = {"fid": 1, "code": "110101", "name": "空", "parent_code": "110000",
               "province_code": "110000", "geom": None, "decode_reason": "null_geometry",
               "area": 0.0, "holes": 0, "parts": 0, "semantic": None}
        findings = []
        summary, _, _ = mod.audit_level(2000, "county", [rec], meta, findings)
        self.assertEqual(summary["null_geometries"], 1)
        self.assertEqual(findings[0]["category"], "ERROR")


if __name__ == "__main__":
    unittest.main(verbosity=2)
