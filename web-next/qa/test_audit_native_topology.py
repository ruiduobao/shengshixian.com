#!/usr/bin/env python3
"""audit_native_topology.py 的只读单元测试（不触碰任何原始 GPKG）。

覆盖：GPKG WKB 解码、语义分类、阈值判定、年度范围解析、生效源解析
（R1/R2/NLD 优先级）、折断点计算、年度审计在内存 SQLite 夹具上的完整跑通。
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import struct
import subprocess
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




R1_GROUP_YEARS = sorted(list(range(1949, 1995)) + list(range(2000, 2011)))
R2_GROUP_YEARS = list(range(1995, 2000))
NLD_GROUP_YEARS = list(range(2011, 2027))


def _write_baseline_layout(root):
    """合成签发基线 + R1/R2/NLD 清单/锁，用于验证备份扁平布局兼容性。"""
    import hashlib
    root = Path(root)
    r1_dir = root / "R1_GPKG"
    r2_dir = root / "R2_1995_1999"
    nld_dir = root / "NLD_2011_2026"
    manifests = root / "_manifests"
    locks = manifests / "nld-locks"
    for d in (r1_dir, r2_dir, nld_dir, manifests, locks):
        d.mkdir(parents=True, exist_ok=True)

    def sha(data):
        return hashlib.sha256(data).hexdigest()

    annual = []
    r1_manifest_years = []
    for year in range(1949, 2027):
        if year in R2_GROUP_YEARS:
            data = f"r2-{year}".encode()
            p = r2_dir / f"T{year}_R2.gpkg"
            p.write_bytes(data)
            annual.append({"year": year, "group": "R2", "path": str(p),
                           "bytes": len(data), "sha256": sha(data)})
            # R1 manifest仍需记录替代前的 R1 底座哈希（用于 NLD 锁交叉核对）
            r1_manifest_years.append({"year": year, "relative_path": f"T{year}.gpkg",
                                      "bytes": len(data), "sha256": sha(f"r1base-{year}".encode())})
        elif year in NLD_GROUP_YEARS:
            data = f"nld-{year}".encode()
            p = nld_dir / f"T{year}_NLD.gpkg"
            p.write_bytes(data)
            base_sha = sha(f"r1base-{year}".encode())
            annual.append({"year": year, "group": "NLD", "path": str(p),
                           "bytes": len(data), "sha256": sha(data)})
            r1_manifest_years.append({"year": year, "relative_path": f"T{year}.gpkg",
                                      "bytes": 16, "sha256": base_sha})
            lock = {
                "year": year, "source_sha256": base_sha,
                "output_sha256": sha(data), "island_sha256": "a" * 64,
                "verification": {
                    "unaffected_rows_identical": True,
                    "affected_attributes_identical": True,
                    "unselected_components_unchanged": True,
                    "three_layer_unions_unchanged": True,
                    "geometry_valid": True,
                    "rtree_envelopes_checked_if_present": True,
                    "sqlite_integrity": "ok",
                },
            }
            (locks / f"T{year}_NLD.json").write_text(json.dumps(lock), encoding="utf-8")
        else:
            data = f"r1-{year}".encode()
            p = r1_dir / f"T{year}.gpkg"
            p.write_bytes(data)
            annual.append({"year": year, "group": "R1", "path": str(p),
                           "bytes": len(data), "sha256": sha(data)})
            r1_manifest_years.append({"year": year, "relative_path": f"T{year}.gpkg",
                                      "bytes": len(data), "sha256": sha(data)})
    baseline_path = root / "baseline.json"
    baseline_path.write_text(json.dumps({"annual": annual}, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    (manifests / "R1-GPKG_MANIFEST.json").write_text(json.dumps({
        "schema": "synthetic", "year_count": len(r1_manifest_years),
        "years": r1_manifest_years,
    }), encoding="utf-8")
    r2_files = []
    r2_sha_lines = []
    for year in R2_GROUP_YEARS:
        p = r2_dir / f"T{year}_R2.gpkg"
        if p.is_file():
            data = p.read_bytes()
        else:
            data = f"r2-{year}".encode()
            p.write_bytes(data)
        r2_files.append({"path": f"data/T{year}_R2.gpkg", "bytes": len(data),
                         "sha256": sha(data)})
        r2_sha_lines.append(f"{sha(data)}  data/T{year}_R2.gpkg")
    (manifests / "R2-manifest.json").write_text(json.dumps({
        "schema": "synthetic", "file_count": len(r2_files), "files": r2_files,
    }), encoding="utf-8")
    (manifests / "R2-SHA256SUMS.txt").write_text(
        "\n".join(r2_sha_lines) + "\n", encoding="utf-8")
    return {
        "root": root,
        "baseline": baseline_path,
        "baseline_sha256": sha(baseline_path.read_bytes()),
        "r1_dir": r1_dir, "r2_dir": r2_dir, "island_dir": nld_dir,
        "manifests": manifests,
    }


def _baseline_cfg(layout):
    return {
        "r1_dir": layout["r1_dir"], "r2_dir": layout["r2_dir"],
        "island_dir": layout["island_dir"],
        "effective_baseline": layout["baseline"],
        "effective_baseline_sha256": layout["baseline_sha256"],
    }


class EffectiveBaselineCompatTests(unittest.TestCase):
    """备份扁平布局：按 baseline.json 固定年度 SHA/bytes 与签发清单核验。"""

    def test_real_baseline_sha_constant_is_64hex(self):
        self.assertTrue(mod._is_sha256(mod.EFFECTIVE_BASELINE_SHA256))
        self.assertEqual(len(mod.EFFECTIVE_BASELINE_SHA256), 64)

    def test_baseline_resolves_r1_r2_nld_and_verifies_hash(self):
        with tempfile.TemporaryDirectory() as td:
            layout = _write_baseline_layout(Path(td))
            cfg = _baseline_cfg(layout)
            index = mod.load_source_index(cfg)
            self.assertIsNone(index.get("baseline_error"))
            self.assertTrue(index.get("baseline"))
            self.assertIn("有效年度基线已核验并与签发清单一致", index["notes"])
            r1 = mod.resolve_effective_source(1990, cfg, index=index, verify_hash=True)
            r2 = mod.resolve_effective_source(1995, cfg, index=index, verify_hash=True)
            nld = mod.resolve_effective_source(2011, cfg, index=index, verify_hash=True)
            self.assertEqual((r1["status"], r1["version"]), ("verified", "R1"))
            self.assertEqual((r2["status"], r2["version"]), ("verified", "R2"))
            self.assertEqual((nld["status"], nld["version"]), ("verified", "R1+NLD"))
            self.assertIn("baseline.json", r1["basis"])
            self.assertIn("baseline.json", r2["basis"])
            self.assertIn("baseline.json", nld["basis"])
            self.assertEqual(Path(r1["path"]).name, "T1990.gpkg")
            self.assertEqual(Path(r2["path"]).name, "T1995_R2.gpkg")
            self.assertEqual(Path(nld["path"]).name, "T2011_NLD.gpkg")

    def test_baseline_tampered_file_is_unverified_no_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            layout = _write_baseline_layout(Path(td))
            cfg = _baseline_cfg(layout)
            # R1 文件被改：必须 unverified，且不能回退其它源
            (layout["r1_dir"] / "T1990.gpkg").write_bytes(b"tampered")
            eff = mod.resolve_effective_source(1990, cfg, verify_hash=True)
            self.assertEqual(eff["status"], "unverified")
            self.assertEqual(eff["version"], "R1")
            # R2 文件被改
            (layout["r2_dir"] / "T1995_R2.gpkg").write_bytes(b"tampered")
            eff2 = mod.resolve_effective_source(1995, cfg, verify_hash=True)
            self.assertEqual(eff2["status"], "unverified")
            self.assertEqual(eff2["version"], "R2")
            # NLD 文件被改
            (layout["island_dir"] / "T2011_NLD.gpkg").write_bytes(b"tampered")
            eff3 = mod.resolve_effective_source(2011, cfg, verify_hash=True)
            self.assertEqual(eff3["status"], "unverified")
            self.assertEqual(eff3["version"], "R1+NLD")

    def test_baseline_sha_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            layout = _write_baseline_layout(Path(td))
            cfg = _baseline_cfg(layout)
            cfg["effective_baseline_sha256"] = "0" * 64
            index = mod.load_source_index(cfg)
            self.assertIn("baseline_error", index)
            self.assertIn("SHA 不符", index["baseline_error"])
            for year in (1990, 1995, 2011):
                eff = mod.resolve_effective_source(year, cfg, index=index, verify_hash=True)
                self.assertEqual(eff["status"], "unverified")
                self.assertIsNone(eff["path"])

    def test_issued_manifest_tamper_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            layout = _write_baseline_layout(Path(td))
            # 篡改 R1 签发清单中 1990 的 sha（baseline 文件 SHA 保持正确）
            mp = layout["manifests"] / "R1-GPKG_MANIFEST.json"
            md = json.loads(mp.read_text(encoding="utf-8"))
            for e in md["years"]:
                if e["year"] == 1990:
                    e["sha256"] = "f" * 64
            mp.write_text(json.dumps(md), encoding="utf-8")
            cfg = _baseline_cfg(layout)
            index = mod.load_source_index(cfg)
            self.assertIn("baseline_error", index)
            self.assertIn("R1 签发清单与 baseline 不一致", index["baseline_error"])
            eff = mod.resolve_effective_source(1990, cfg, index=index, verify_hash=True)
            self.assertEqual(eff["status"], "unverified")

    def test_group_mismatch_does_not_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            layout = _write_baseline_layout(Path(td))
            cfg = _baseline_cfg(layout)
            index = mod.load_source_index(cfg)
            # 将 1995 从 R2 改成 R1 分组（R1 集合/年份会被 loader 拒绝，验证 fail-closed）
            base_doc = json.loads(layout["baseline"].read_text(encoding="utf-8"))
            for e in base_doc["annual"]:
                if e["year"] == 1995:
                    e["group"] = "R1"
            layout["baseline"].write_text(json.dumps(base_doc, ensure_ascii=False), encoding="utf-8")
            cfg2 = _baseline_cfg(layout)
            cfg2["effective_baseline_sha256"] = mod.sha256_file(layout["baseline"])
            index2 = mod.load_source_index(cfg2)
            self.assertIn("baseline_error", index2)
            eff = mod.resolve_effective_source(1995, cfg2, index=index2, verify_hash=True)
            self.assertEqual(eff["status"], "unverified")

    def test_nld_missing_verification_field_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            layout = _write_baseline_layout(Path(td))
            lp = layout["manifests"] / "nld-locks" / "T2011_NLD.json"
            md = json.loads(lp.read_text(encoding="utf-8"))
            del md["verification"]["geometry_valid"]
            lp.write_text(json.dumps(md), encoding="utf-8")
            cfg = _baseline_cfg(layout)
            index = mod.load_source_index(cfg)
            self.assertIn("baseline_error", index)
            self.assertIn("缺字段 geometry_valid", index["baseline_error"])
            eff = mod.resolve_effective_source(2011, cfg, index=index, verify_hash=True)
            self.assertEqual(eff["status"], "unverified")

    def test_nld_false_verification_field_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            layout = _write_baseline_layout(Path(td))
            lp = layout["manifests"] / "nld-locks" / "T2012_NLD.json"
            md = json.loads(lp.read_text(encoding="utf-8"))
            md["verification"]["unselected_components_unchanged"] = False
            lp.write_text(json.dumps(md), encoding="utf-8")
            cfg = _baseline_cfg(layout)
            index = mod.load_source_index(cfg)
            self.assertIn("baseline_error", index)
            self.assertIn("未通过 unselected_components_unchanged", index["baseline_error"])

    def test_2026_missing_field_with_unpinned_sha_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            layout = _write_baseline_layout(Path(td))
            lp = layout["manifests"] / "nld-locks" / "T2026_NLD.json"
            md = json.loads(lp.read_text(encoding="utf-8"))
            del md["verification"]["unselected_components_unchanged"]
            lp.write_text(json.dumps(md), encoding="utf-8")
            cfg = _baseline_cfg(layout)
            index = mod.load_source_index(cfg)
            self.assertIn("baseline_error", index)
            self.assertIn("缺字段 unselected_components_unchanged", index["baseline_error"])
            eff = mod.resolve_effective_source(2026, cfg, index=index, verify_hash=True)
            self.assertEqual(eff["status"], "unverified")

    def test_docstring_no_silent_fallback_wording(self):
        head = (Path(__file__).resolve().parent / "audit_native_topology.py").read_text(encoding="utf-8")[:4200]
        self.assertNotIn("缺失才回退 R1", head)
        self.assertNotIn("否则 R1", head)
        self.assertIn("绝不静默回退 R1", head)

    def test_old_layout_r2_duplicate_conflict_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r1 = root / "r1"; r2 = root / "r2"; island = root / "island"; corr = root / "corrected"
            for d in (r1, r2, island, corr): d.mkdir(parents=True)
            data = b"r2-1995"
            (r2 / "T1995_R2.gpkg").write_bytes(data)
            h = mod.sha256_file(r2 / "T1995_R2.gpkg")
            (r2 / "manifest.json").write_text(json.dumps({"files": [
                {"path": "data/T1995_R2.gpkg", "bytes": len(data), "sha256": h},
                {"path": "data/T1995_R2.gpkg", "bytes": len(data), "sha256": "f" * 64},
            ]}), encoding="utf-8")
            (r2 / "SHA256SUMS.txt").write_text(f"{h}  data/T1995_R2.gpkg" + "\n", encoding="utf-8")
            cfg = {"r1_dir": r1, "r2_dir": r2, "island_dir": island}
            index = mod.load_source_index(cfg)
            self.assertIn("r2_error", index)
            eff = mod.resolve_effective_source(1995, cfg, index=index, verify_hash=True)
            self.assertEqual(eff["status"], "unverified")

    def test_old_layout_r2_shasums_duplicate_conflict_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r1 = root / "r1"; r2 = root / "r2"; island = root / "island"; corr = root / "corrected"
            for d in (r1, r2, island, corr): d.mkdir(parents=True)
            data = b"r2-1995"
            (r2 / "T1995_R2.gpkg").write_bytes(data)
            h = mod.sha256_file(r2 / "T1995_R2.gpkg")
            (r2 / "manifest.json").write_text(json.dumps({"files": [
                {"path": "data/T1995_R2.gpkg", "bytes": len(data), "sha256": h},
            ]}), encoding="utf-8")
            (r2 / "SHA256SUMS.txt").write_text(
                f"{h}  data/T1995_R2.gpkg" + "\n" + ("f" * 64) + "  data/T1995_R2.gpkg\n", encoding="utf-8")
            cfg = {"r1_dir": r1, "r2_dir": r2, "island_dir": island}
            index = mod.load_source_index(cfg)
            self.assertIn("r2_sha_error", index)
            eff = mod.resolve_effective_source(1995, cfg, index=index, verify_hash=True)
            self.assertEqual(eff["status"], "unverified")

    def test_cli_exposes_effective_baseline_flags(self):
        script = Path(__file__).resolve().parent / "audit_native_topology.py"
        proc = subprocess.run(
            [sys.executable, "-I", "-X", "utf8", "-B", str(script), "--help"],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--effective-baseline", proc.stdout)
        self.assertIn("--effective-baseline-sha256", proc.stdout)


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


# ---------------------------------------------------------------------------
# 直线边界异常只读检测测试（合成正/反例，不改原始 GPKG）
# ---------------------------------------------------------------------------


def _natural_straight_polygon():
    """合法自然直线边：前半段缓直（多点共线但整体占比低），后半段自然弯曲。"""
    from shapely.geometry import Polygon
    return Polygon([
        (100.0, 30.0), (100.5, 30.0), (101.0, 30.0), (101.5, 30.0), (102.0, 30.0),
        (102.2, 29.88), (102.35, 29.7), (102.4, 29.5), (102.35, 29.3),
        (102.2, 29.12), (102.0, 29.0), (101.7, 29.05), (101.4, 29.01),
        (101.1, 29.08), (100.8, 29.02), (100.5, 29.1), (100.25, 29.05),
        (100.1, 29.25), (100.0, 29.5), (100.02, 29.75),
    ])


def _anomalous_straight_polygon():
    """异常长直线候选：顶部 4°×10 段共线 + 右侧 1°×5 段共线，左下为不规则折线。"""
    from shapely.geometry import Polygon
    pts = [(100.0 + i * 0.4, 31.0) for i in range(11)]
    pts += [(104.0, 31.0 - i * 0.2) for i in range(1, 6)]
    pts += [
        (103.6, 30.05), (103.1, 30.18), (102.7, 30.02), (102.3, 30.14),
        (101.9, 30.03), (101.4, 30.16), (101.0, 30.04), (100.55, 30.15),
        (100.2, 30.05), (100.0, 30.3), (100.05, 30.62),
    ]
    return Polygon(pts)


def _tiny_anomalous_polygon(x0=80.0, y0=10.0, scale=0.02):
    """缩放后的异常长直线候选多边形（用于 501 条不截断回归测试，彼此不重叠）。"""
    from shapely.geometry import Polygon
    pts = [(100.0 + i * 0.4, 31.0) for i in range(11)]
    pts += [(104.0, 31.0 - i * 0.2) for i in range(1, 6)]
    pts += [
        (103.6, 30.05), (103.1, 30.18), (102.7, 30.02), (102.3, 30.14),
        (101.9, 30.03), (101.4, 30.16), (101.0, 30.04), (100.55, 30.15),
        (100.2, 30.05), (100.0, 30.3), (100.05, 30.62),
    ]
    return Polygon([
        (x0 + (x - 100.0) * scale, y0 + (y - 29.0) * scale)
        for x, y in pts
    ])


def _review_required_straight_polygon():
    """更强异常：10° 直线边由 20 段共线组成，占比超过复核倍率阈值。"""
    from shapely.geometry import Polygon
    pts = [(100.0 + i * 0.5, 30.0) for i in range(21)]
    pts += [(110.0, 30.0 - i * 0.125) for i in range(1, 9)]
    pts += [
        (109.8, 29.0), (109.4, 28.9), (109.0, 29.02), (108.5, 28.95),
        (108.0, 29.0), (107.5, 28.9), (107.0, 29.0), (106.5, 29.05),
        (106.0, 28.98), (105.5, 29.0), (105.0, 28.95), (104.5, 29.0),
        (104.0, 29.03), (103.5, 29.0), (103.0, 28.97), (102.5, 29.0),
        (102.0, 29.01), (101.5, 29.0), (101.0, 28.99), (100.5, 29.0),
        (100.0, 29.0),
    ]
    return Polygon(pts)


def _curved_boundary_polygon():
    """曲线边界：近似圆的 24 边折线，无共线长链。"""
    from shapely.geometry import Polygon
    return Polygon([
        (100.0 + math.cos(i / 24 * 2 * math.pi), 30.0 + math.sin(i / 24 * 2 * math.pi))
        for i in range(24)
    ])


def _county_rec(fid, code, name, geom, parent="110000"):
    import hashlib
    from shapely import area as sarea
    blob = _gpkg_wkb(geom)
    decoded, reason = mod.decode_gpkg_blob(blob)
    return {
        "fid": fid, "code": code, "name": name, "parent_code": parent,
        "province_code": "110000", "geom": decoded, "decode_reason": reason,
        "area": float(sarea(decoded)) if decoded is not None else 0.0,
        "holes": mod.hole_count(decoded), "parts": mod.part_count(decoded),
        "semantic": mod.classify_by_semantics(code, name),
        "blob_hash": hashlib.sha256(blob).hexdigest(),
    }


def _county_meta():
    return {"table": "T2000_county", "code_col": "区划码", "name_col": "地名",
            "parent_col": "地级码", "prov_col": "省级码", "column_count": 6}


class StraightBoundaryDetectorTests(unittest.TestCase):
    """只读检测器：合成正反例，不触碰真实数据。"""

    def test_threshold_schema_defaults_present(self):
        schema = mod.straight_boundary_threshold_schema()
        self.assertEqual(schema["schema"], mod.STRAIGHT_BOUNDARY_SCHEMA + ".thresholds")
        defaults = schema["defaults"]
        for key in ("min_collinear_ratio", "min_longest_ratio", "min_segments",
                    "angle_tolerance_deg", "review_multiplier", "min_perimeter_deg"):
            self.assertIn(key, defaults)
        self.assertEqual(defaults["min_segments"], 6)
        self.assertEqual(defaults["min_collinear_ratio"], 0.45)
        self.assertEqual(defaults["min_longest_ratio"], 0.35)
        self.assertIn("不自动修改几何", schema["semantics"])
        self.assertIn("不直接判为错误", schema["review_note"])

    def test_threshold_overrides_and_validation(self):
        th = mod.straight_boundary_thresholds({"min_collinear_ratio": 0.5,
                                               "min_segments": 8})
        self.assertEqual(th["min_collinear_ratio"], 0.5)
        self.assertEqual(th["min_segments"], 8)
        self.assertEqual(th["min_longest_ratio"], 0.35)  # 未覆盖项保持默认

    def test_legitimate_natural_straight_edge_is_normal(self):
        det = mod.detect_straight_boundary(_natural_straight_polygon())
        self.assertTrue(det["available"])
        self.assertGreater(det["segment_count"], 0)
        self.assertLess(det["collinear_ratio"], mod.STRAIGHT_BOUNDARY_MIN_COLLINEAR_RATIO)
        self.assertLess(det["longest_chain_ratio"], mod.STRAIGHT_BOUNDARY_MIN_LONGEST_RATIO)
        self.assertEqual(det["status"], "normal")
        self.assertEqual(det["categories"], [])
        self.assertFalse(det["needs_source_and_visual_review"])

    def test_anomalous_long_straight_is_candidate_not_error(self):
        det = mod.detect_straight_boundary(_anomalous_straight_polygon())
        self.assertEqual(det["status"], "candidate")
        self.assertIn(mod.STRAIGHT_BOUNDARY_CANDIDATE, det["categories"])
        self.assertNotIn(mod.STRAIGHT_BOUNDARY_REVIEW_REQUIRED, det["categories"])
        self.assertGreaterEqual(det["collinear_ratio"], mod.STRAIGHT_BOUNDARY_MIN_COLLINEAR_RATIO)
        self.assertGreaterEqual(det["longest_chain_ratio"], mod.STRAIGHT_BOUNDARY_MIN_LONGEST_RATIO)
        self.assertTrue(det["needs_source_and_visual_review"])
        self.assertIn("不自动修改几何", det["review_note"])
        self.assertNotIn("ERROR", det["categories"])

    def test_review_required_candidate(self):
        det = mod.detect_straight_boundary(_review_required_straight_polygon())
        self.assertEqual(det["status"], "review_required")
        self.assertIn(mod.STRAIGHT_BOUNDARY_CANDIDATE, det["categories"])
        self.assertIn(mod.STRAIGHT_BOUNDARY_REVIEW_REQUIRED, det["categories"])
        self.assertTrue(det["needs_source_and_visual_review"])

    def test_curve_boundary_is_normal(self):
        det = mod.detect_straight_boundary(_curved_boundary_polygon())
        self.assertTrue(det["available"])
        self.assertEqual(det["status"], "normal")
        self.assertLess(det["collinear_ratio"], 0.1)
        self.assertLess(det["longest_chain_ratio"], 0.1)

    def test_empty_and_null_geometry_safe(self):
        from shapely.geometry import Polygon, Point
        empty = mod.detect_straight_boundary(Polygon())
        self.assertFalse(empty["available"])
        self.assertEqual(empty["reason"], "empty_geometry")
        self.assertEqual(empty["status"], "not_evaluated")
        self.assertFalse(empty["needs_source_and_visual_review"])
        null = mod.detect_straight_boundary(None)
        self.assertFalse(null["available"])
        self.assertEqual(null["reason"], "null_geometry")
        non_poly = mod.detect_straight_boundary(Point(100, 30))
        self.assertFalse(non_poly["available"])
        self.assertEqual(non_poly["reason"], "non_polygon_geometry")

    def test_multipart_and_hole_rings(self):
        from shapely.geometry import MultiPolygon, Polygon
        mp = MultiPolygon([_anomalous_straight_polygon(),
                           _curved_boundary_polygon()])
        det = mod.detect_straight_boundary(mp)
        self.assertTrue(det["available"])
        self.assertEqual(det["part_count"], 2)
        self.assertEqual(det["ring_count"], 2)
        self.assertEqual(det["status"], "candidate")
        self.assertEqual(det["dominant_ring"]["part"], 0)
        donut = Polygon(_review_required_straight_polygon().exterior.coords,
                        [_curved_boundary_polygon().exterior.coords])
        det2 = mod.detect_straight_boundary(donut)
        self.assertTrue(det2["available"])
        self.assertEqual(det2["ring_count"], 2)
        self.assertEqual(det2["status"], "review_required")

    def test_min_segments_skips_simple_rectangles(self):
        from shapely.geometry import box
        det = mod.detect_straight_boundary(box(100, 30, 104, 31))
        self.assertEqual(det["reason"], "below_min_segments")
        self.assertEqual(det["status"], "not_evaluated")

    def test_audit_level_sidecar_keeps_old_findings_semantics(self):
        recs = [
            _county_rec(101, "110101", "异常长直线", _anomalous_straight_polygon()),
            _county_rec(102, "110102", "自然直边", _natural_straight_polygon()),
            _county_rec(103, "110103", "曲线", _curved_boundary_polygon()),
        ]
        meta = _county_meta()
        old_findings = []
        old_summary, _, _ = mod.audit_level(2000, "county", recs, meta, old_findings)
        findings = []
        sbs = []
        summary, union_geom, valid = mod.audit_level(
            2000, "county", recs, meta, findings,
            straight_boundary_candidates=sbs)
        self.assertEqual(findings, old_findings)
        self.assertTrue(all(f["check"] != "straight_boundary_candidate"
                            for f in findings))
        for f in findings:
            self.assertEqual(tuple(f.keys()), mod.FINDING_FIELDS)
        for k in ("features", "overlap_pairs", "overlap_area_deg2", "net_overlap_deg2",
                  "sum_area_deg2", "union_area_deg2", "empty_geometries",
                  "null_geometries", "invalid_geometries", "same_code_groups"):
            self.assertEqual(summary[k], old_summary[k])
        self.assertEqual(summary["straight_boundary_evaluated"], 3)
        self.assertEqual(summary["straight_boundary_candidate_count"], 1)
        self.assertEqual(summary["straight_boundary_normal_count"], 2)
        self.assertEqual(len(sbs), 1)
        rec = sbs[0]
        for key in ("year", "level", "source_fid", "code", "name", "parent_code",
                    "segment_count", "longest_straight_chain_deg", "collinear_ratio",
                    "longest_chain_ratio", "thresholds", "value", "threshold",
                    "needs_source_and_visual_review", "review_note"):
            self.assertIn(key, rec)
        self.assertEqual(rec["year"], 2000)
        self.assertEqual(rec["level"], "county")
        self.assertEqual(rec["source_fid"], 101)
        self.assertEqual(rec["code"], "110101")
        self.assertEqual(rec["check"], "straight_boundary_candidate")
        self.assertNotEqual(rec["category"], "ERROR")
        self.assertTrue(rec["needs_source_and_visual_review"])
        self.assertIn("视觉复核", rec["review_note"])
        self.assertIn("来源", rec["detail"])
        self.assertIn("不直接判为错误", rec["detail"])

    def test_old_11_column_findings_csv_and_sidecar_outputs(self):
        recs = [
            _county_rec(101, "110101", "异常长直线", _anomalous_straight_polygon()),
            _county_rec(102, "110102", "自然直边", _natural_straight_polygon()),
        ]
        findings = []
        sbs = []
        summary, union_geom, valid = mod.audit_level(
            2000, "county", recs, _county_meta(), findings,
            straight_boundary_candidates=sbs)
        res = {"year": 2000, "group": "main", "status": "verified",
               "levels": {"county": summary}, "cross_level": {},
               "findings": findings,
               "straight_boundary_candidates": sbs,
               "straight_boundary_candidate_counts": {"straight_boundary_candidate": 1},
               "straight_boundary_thresholds": summary["straight_boundary_thresholds"]}
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            mod.commit_summary_outputs(out, [res], {"ok": True})
            lines = (out / "findings.csv").read_text(encoding="utf-8-sig").splitlines()
            self.assertEqual(lines[0].split(","), list(mod.FINDING_FIELDS))
            self.assertEqual(tuple(mod.FINDING_FIELDS),
                             ("year", "level", "category", "check", "fid", "code", "name",
                              "parent_code", "detail", "value", "threshold"))
            payload = json.loads((out / "straight_boundary_candidates.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], mod.STRAIGHT_BOUNDARY_SCHEMA)
            self.assertEqual(payload["status"], "candidate_only_not_error_not_auto_fixed")
            self.assertEqual(payload["candidate_count"], 1)
            self.assertEqual(payload["records"][0]["check"], "straight_boundary_candidate")
            self.assertIn("threshold_schema", payload)
            csv_text = (out / "straight_boundary_candidates.csv").read_text(encoding="utf-8-sig")
            header = csv_text.splitlines()[0].split(",")
            self.assertEqual(tuple(header), mod.STRAIGHT_BOUNDARY_RECORD_FIELDS)
            self.assertIn("collinear_ratio", header)
            self.assertIn("segment_count", header)
            self.assertIn("longest_straight_segment_deg", header)
            summ = json.loads((out / "summary.json").read_text(encoding="utf-8"))
            self.assertIn("straight_boundary_detector", summ)
            self.assertFalse(summ["straight_boundary_detector"]["auto_fix_geometry"])
            self.assertTrue(summ["straight_boundary_detector"]["requires_source_and_visual_review"])
            self.assertIn("straight_boundary", summ["thresholds"])

    def test_cli_help_exposes_straight_boundary_threshold_flags(self):
        script = QA_DIR / "audit_native_topology.py"
        proc = subprocess.run(
            [sys.executable, "-B", str(script), "--help"],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for flag in ("--straight-boundary-min-collinear-ratio",
                     "--straight-boundary-min-longest-ratio",
                     "--straight-boundary-min-segments",
                     "--straight-boundary-angle-tol-deg",
                     "--straight-boundary-review-multiplier",
                     "--straight-boundary-min-perimeter-deg"):
            self.assertIn(flag, proc.stdout)
        for legacy in ("--out", "--years", "--province", "--tag", "--verify-evidence",
                       "--plan", "--publish-summary", "--alignment", "--no-csv"):
            self.assertIn(legacy, proc.stdout)

    def test_angle_tolerance_deg_is_angle_not_length(self):
        """1° 是相邻边方向夹角容差（度），不是长度阈值。"""
        schema = mod.straight_boundary_threshold_schema()
        self.assertEqual(schema["defaults"]["angle_tolerance_deg"], 1.0)
        self.assertEqual(mod.straight_boundary_thresholds()["angle_tolerance_deg"], 1.0)
        desc = schema["fields"]["angle_tolerance_deg"]
        self.assertIn("角度容差", desc)
        self.assertNotIn("长度", desc)
        self.assertIn("threshold_angle_tolerance_deg", mod.STRAIGHT_BOUNDARY_RECORD_FIELDS)
        self.assertNotIn("threshold_angle_tolerance_len", mod.STRAIGHT_BOUNDARY_RECORD_FIELDS)
        # 构造每段偏折 0.5° 的折线链：角容差 0° 不合并，1° 合并；周长（长度）不变。
        pts = [(100.0, 30.0)]
        x, y = 100.0, 30.0
        for i in range(10):
            ang = math.radians(0.5 * i)
            x += math.cos(ang) * 0.4
            y += math.sin(ang) * 0.4
            pts.append((x, y))
        pts += [(x + 0.2, y - 0.5), (x - 0.5, y - 1.0), (x - 1.5, y - 0.8),
                (x - 2.5, y - 0.9), (x - 3.5, y - 0.7), (x - 4.0, y - 0.2),
                (x - 3.8, y + 0.3), (x - 3.0, y + 0.5), (x - 2.0, y + 0.7),
                (x - 1.0, y + 0.4), (x - 0.3, y + 0.2)]
        r0 = mod.straight_boundary_scan_ring(pts, angle_tolerance_deg=0.0)
        r1 = mod.straight_boundary_scan_ring(pts, angle_tolerance_deg=1.0)
        self.assertEqual(r0["collinear_ratio"], 0.0)
        self.assertGreater(r1["collinear_ratio"], 0.0)
        self.assertAlmostEqual(r0["perimeter_deg"], r1["perimeter_deg"])

    def test_sidecar_over_500_candidates_not_truncated(self):
        """回归：>500 条候选时完整 sidecar JSON/CSV 不截断；旧 findings.csv 仍 11 列。"""
        count = 501
        recs = []
        for i in range(count):
            gx, gy = i % 23, i // 23
            recs.append(_county_rec(
                1000 + i, str(110000 + i), f"候选{i}",
                _tiny_anomalous_polygon(80.0 + gx * 0.16, 10.0 + gy * 0.16)))
        findings = []
        sbs = []
        summary, _, valid = mod.audit_level(
            2000, "county", recs, _county_meta(), findings,
            straight_boundary_candidates=sbs)
        self.assertEqual(len(valid), count)
        self.assertEqual(summary["straight_boundary_candidate_count"], count)
        self.assertEqual(len(sbs), count)
        self.assertEqual(sbs[0]["source_fid"], 1000)
        self.assertEqual(sbs[-1]["source_fid"], 1500)
        self.assertTrue(all(f["check"] not in (
            "straight_boundary_candidate", "straight_boundary_review_required")
            for f in findings))
        res = {
            "year": 2000, "group": "main", "status": "verified",
            "levels": {"county": summary}, "cross_level": {},
            "findings": findings,
            "straight_boundary_candidates": sbs,
            "straight_boundary_candidates_summary": sbs[:mod.STRAIGHT_BOUNDARY_SUMMARY_ITEM_LIMIT],
            "straight_boundary_candidates_summary_truncated": (
                len(sbs) > mod.STRAIGHT_BOUNDARY_SUMMARY_ITEM_LIMIT),
            "straight_boundary_candidate_counts": {
                "straight_boundary_candidate": count},
            "straight_boundary_thresholds": summary["straight_boundary_thresholds"],
        }
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            mod.commit_summary_outputs(out, [res], {"ok": True})
            payload = json.loads(
                (out / "straight_boundary_candidates.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["candidate_count"], count)
            self.assertEqual(len(payload["records"]), count)
            csv_lines = (out / "straight_boundary_candidates.csv").read_text(
                encoding="utf-8-sig").splitlines()
            self.assertEqual(len(csv_lines), count + 1)
            self.assertEqual(tuple(csv_lines[0].split(",")),
                             mod.STRAIGHT_BOUNDARY_RECORD_FIELDS)
            f_lines = (out / "findings.csv").read_text(
                encoding="utf-8-sig").splitlines()
            f_header = f_lines[0].split(",")
            self.assertEqual(tuple(f_header), mod.FINDING_FIELDS)
            self.assertEqual(len(f_header), 11)
            self.assertEqual(tuple(mod.FINDING_FIELDS), (
                "year", "level", "category", "check", "fid", "code", "name",
                "parent_code", "detail", "value", "threshold"))

    def test_audit_year_sidecar_over_500_full_and_summary_capped(self):
        """端到端：audit_year 完整保留 501 条候选，摘要预览最多 500 条。"""
        count = 501

        def write_gpkg(path):
            con = sqlite3.connect(str(path))
            try:
                con.execute(
                    'CREATE TABLE "T2000_province" (fid INTEGER PRIMARY KEY, geom BLOB, '
                    '"省级码" TEXT, "省" TEXT)')
                con.execute(
                    'CREATE TABLE "T2000_prefecture" (fid INTEGER PRIMARY KEY, geom BLOB, '
                    '"区划码" TEXT, "地名" TEXT, "省级码" TEXT)')
                con.execute(
                    'CREATE TABLE "T2000_county" (fid INTEGER PRIMARY KEY, geom BLOB, '
                    '"区划码" TEXT, "地名" TEXT, "省级码" TEXT, "地级码" TEXT)')
                from shapely.geometry import box
                cover = box(79, 9, 86, 15)
                con.execute('INSERT INTO "T2000_province" VALUES (?,?,?,?)',
                            (1, _gpkg_wkb(cover), "110000", "北京市"))
                con.execute('INSERT INTO "T2000_prefecture" VALUES (?,?,?,?,?)',
                            (1, _gpkg_wkb(cover), "110100", "市辖区", "110000"))
                rows = []
                for i in range(count):
                    gx, gy = i % 23, i // 23
                    geom = _tiny_anomalous_polygon(
                        80.0 + gx * 0.16, 10.0 + gy * 0.16)
                    rows.append((
                        1000 + i, _gpkg_wkb(geom), str(110000 + i),
                        f"候选{i}", "110000", "110100"))
                con.executemany(
                    'INSERT INTO "T2000_county" VALUES (?,?,?,?,?,?)', rows)
                con.commit()
            finally:
                con.close()

        def sha(data):
            import hashlib
            return hashlib.sha256(data).hexdigest()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r1, r2, island = root / "r1", root / "r2", root / "island"
            for d in (r1, r2, island):
                d.mkdir(parents=True, exist_ok=True)
            gpkg = r1 / "T2000.gpkg"
            write_gpkg(gpkg)
            manifest = {"schema": "x", "year_count": 1, "years": [
                {"year": 2000, "relative_path": gpkg.name,
                 "sha256": sha(gpkg.read_bytes())}]}
            (r1 / "GPKG_MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
            cfg = {"r1_dir": r1, "r2_dir": r2, "island_dir": island}
            eff = mod.resolve_effective_source(2000, cfg, verify_hash=True)
            res = mod.audit_year(2000, cfg, tag="synthetic", source=eff)
            self.assertEqual(len(res["straight_boundary_candidates"]), count)
            self.assertEqual(len(res["straight_boundary_candidates_summary"]),
                             mod.STRAIGHT_BOUNDARY_SUMMARY_ITEM_LIMIT)
            self.assertTrue(res["straight_boundary_candidates_summary_truncated"])
            self.assertEqual(
                res["levels"]["county"]["straight_boundary_candidate_count"], count)
            out = root / "out"
            out.mkdir(parents=True, exist_ok=True)
            mod.commit_summary_outputs(out, [res], {"ok": True})
            payload = json.loads(
                (out / "straight_boundary_candidates.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["candidate_count"], count)
            self.assertEqual(len(payload["records"]), count)
            csv_lines = (out / "straight_boundary_candidates.csv").read_text(
                encoding="utf-8-sig").splitlines()
            self.assertEqual(len(csv_lines), count + 1)
            self.assertEqual(tuple(csv_lines[0].split(",")),
                             mod.STRAIGHT_BOUNDARY_RECORD_FIELDS)
            findings_csv = (out / "findings.csv").read_text(
                encoding="utf-8-sig").splitlines()[0].split(",")
            self.assertEqual(tuple(findings_csv), mod.FINDING_FIELDS)
            self.assertEqual(len(findings_csv), 11)

    def test_audit_year_end_to_end_synthetic_gpkg(self):
        """合成 GPKG：验证年结果/汇总/CSV 中直线边界候选独立落盘且旧字段兼容。"""
        from shapely import wkb as swkb
        from shapely.geometry import box

        def write_gpkg(path):
            con = sqlite3.connect(str(path))
            try:
                for level, cols in (
                    ("province", ("省级码", "省")),
                    ("prefecture", ("区划码", "地名", "省级码")),
                    ("county", ("区划码", "地名", "省级码", "地级码")),
                ):
                    table = f"T2000_{level}"
                    con.execute(
                        f'CREATE TABLE "{table}" (fid INTEGER PRIMARY KEY, geom BLOB, '
                        + ", ".join(f'"{c}" TEXT' for c in cols) + ")")
                    if level == "province":
                        rows = [(1, _gpkg_wkb(box(100, 29, 111, 32)), "110000", "北京市")]
                    elif level == "prefecture":
                        rows = [(1, _gpkg_wkb(box(100, 29, 111, 32)), "110100", "市辖区", "110000")]
                    else:
                        rows = [
                            (101, _gpkg_wkb(_anomalous_straight_polygon()), "110101", "异常长直线", "110000", "110100"),
                            (102, _gpkg_wkb(_natural_straight_polygon()), "110102", "自然直边", "110000", "110100"),
                            (103, _gpkg_wkb(_curved_boundary_polygon()), "110103", "曲线", "110000", "110100"),
                        ]
                    placeholders = ",".join("?" for _ in range(2 + len(cols)))
                    con.executemany(f'INSERT INTO "{table}" VALUES ({placeholders})', rows)
                con.commit()
            finally:
                con.close()

        def sha(data):
            import hashlib
            return hashlib.sha256(data).hexdigest()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r1 = root / "r1"
            r2 = root / "r2"
            island = root / "island"
            for d in (r1, r2, island):
                d.mkdir(parents=True, exist_ok=True)
            gpkg = r1 / "T2000.gpkg"
            write_gpkg(gpkg)
            data = gpkg.read_bytes()
            manifest = {"schema": "x", "year_count": 1, "years": [
                {"year": 2000, "relative_path": gpkg.name, "sha256": sha(data)}]}
            (r1 / "GPKG_MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
            cfg = {"r1_dir": r1, "r2_dir": r2, "island_dir": island}
            out = root / "out"
            out.mkdir(parents=True, exist_ok=True)
            eff = mod.resolve_effective_source(2000, cfg, verify_hash=True)
            self.assertEqual(eff["status"], "verified")
            res = mod.audit_year(2000, cfg, tag="synthetic", source=eff)
            self.assertTrue(all(f["check"] not in (
                "straight_boundary_candidate", "straight_boundary_review_required")
                for f in res["findings"]))
            self.assertEqual(res["straight_boundary_schema"], mod.STRAIGHT_BOUNDARY_SCHEMA)
            self.assertEqual(len(res["straight_boundary_candidates"]), 1)
            cand = res["straight_boundary_candidates"][0]
            self.assertEqual(cand["source_fid"], 101)
            self.assertEqual(cand["code"], "110101")
            self.assertEqual(cand["level"], "county")
            self.assertEqual(cand["year"], 2000)
            self.assertEqual(cand["check"], "straight_boundary_candidate")
            mod.commit_summary_outputs(out, [res], {"ok": True})
            for name in ("summary.json", "findings.csv",
                         "child_outside_evidence.csv",
                         "straight_boundary_candidates.json",
                         "straight_boundary_candidates.csv"):
                self.assertTrue((out / name).is_file(), name)
            payload = json.loads((out / "straight_boundary_candidates.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["candidate_count"], 1)
            self.assertEqual(payload["records"][0]["source_fid"], 101)
            from shapely.geometry import MultiPolygon
            mp = MultiPolygon([_anomalous_straight_polygon(), _curved_boundary_polygon()])
            det = mod.detect_straight_boundary(mp)
            self.assertEqual(det["part_count"], 2)
            self.assertIn(mod.STRAIGHT_BOUNDARY_CANDIDATE, det["categories"])




# ---------------------------------------------------------------------------
# S18 regression tests: parent dual-key/multirow, invalid geometry completion,
# and level-cache cleanup on hit.
# ---------------------------------------------------------------------------

def _s18_gpkg_wkb(geom_wkb, srs=4326, envelope=0):
    from shapely import wkb as swkb
    raw = bytes(swkb.dumps(geom_wkb, byte_order=1))
    sizes = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}
    head = bytearray(b"GP\x00")
    head.append(1 | (envelope << 1))
    head += struct.pack("<i", srs)
    if envelope:
        minx, miny, maxx, maxy = geom_wkb.bounds
        n_doubles = sizes[envelope] // 8
        nums = [minx, maxx, miny, maxy] + [0.0] * (n_doubles - 4)
        head += struct.pack("<" + "d" * len(nums), *nums)
    return bytes(head) + raw


def _s18_write_gpkg(path, year, provinces, prefectures, counties):
    con = sqlite3.connect(str(path))
    try:
        con.execute(
            f'CREATE TABLE "T{year}_province" (fid INTEGER PRIMARY KEY, geom BLOB, '
            '"省级码" TEXT, "省" TEXT)')
        con.execute(
            f'CREATE TABLE "T{year}_prefecture" (fid INTEGER PRIMARY KEY, geom BLOB, '
            '"区划码" TEXT, "地名" TEXT, "省级码" TEXT, "地级码" TEXT)')
        con.execute(
            f'CREATE TABLE "T{year}_county" (fid INTEGER PRIMARY KEY, geom BLOB, '
            '"区划码" TEXT, "地名" TEXT, "省级码" TEXT, "地级码" TEXT)')
        for i, (code, name, geom) in enumerate(provinces, 1):
            con.execute(f'INSERT INTO "T{year}_province" VALUES (?,?,?,?)',
                        (i, _s18_gpkg_wkb(geom), code, name))
        for i, (code, name, geom, pcode, dcode) in enumerate(prefectures, 1):
            con.execute(f'INSERT INTO "T{year}_prefecture" VALUES (?,?,?,?,?,?)',
                        (i, _s18_gpkg_wkb(geom), code, name, pcode, dcode))
        for i, (code, name, geom, pcode, dcode) in enumerate(counties, 1):
            con.execute(f'INSERT INTO "T{year}_county" VALUES (?,?,?,?,?,?)',
                        (i, _s18_gpkg_wkb(geom), code, name, pcode, dcode))
        con.commit()
    finally:
        con.close()


def _s18_cfg(root, year, gpkg):
    import hashlib
    for d in ("r1", "r2", "island"):
        (root / d).mkdir(parents=True, exist_ok=True)
    target = root / "r1" / f"T{year}.gpkg"
    if gpkg is not None:
        import shutil
        shutil.copy(gpkg, target)
        manifest = {"schema": "x", "year_count": 1, "years": [{
            "year": year, "relative_path": target.name,
            "sha256": hashlib.sha256(target.read_bytes()).hexdigest()}]}
        (root / "r1" / "GPKG_MANIFEST.json").write_text(
            json.dumps(manifest), encoding="utf-8")
    return {"r1_dir": root / "r1", "r2_dir": root / "r2", "island_dir": root / "island"}



class ParentResolutionRegressionTests(unittest.TestCase):
    def test_county_parent_matches_prefecture_diji_code(self):
        """父级行区划码=县级码、地级码=上级码时，县级地级码应按双键命中。"""
        from shapely.geometry import box
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = root / "raw.gpkg"
            _s18_write_gpkg(
                raw, 2000,
                [("110000", "省", box(100, 30, 110, 40))],
                [("119001", "某县", box(100, 30, 110, 40), "110000", "119000")],
                [("110101", "某区", box(101, 31, 102, 32), "110000", "119000")])
            cfg = _s18_cfg(root, 2000, raw)
            eff = mod.resolve_effective_source(2000, cfg, verify_hash=True)
            res = mod.audit_year(2000, cfg, tag="s18", source=eff)
            pc = res["cross_level"]["county_parent_codes"]
            self.assertEqual(pc["no_parent_count"], 0)
            self.assertEqual(pc["outside_count"], 0)
            self.assertEqual(pc["outside_evidence"]["items"], [])

    def test_carrier_rows_do_not_create_separate_parent_groups(self):
        """县级载体行（区划码 != 地级码）应归入地级码组，不产生零子级假缺口。"""
        from shapely.geometry import box
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = root / "raw.gpkg"
            _s18_write_gpkg(
                raw, 2000,
                [("320000", "省", box(100, 30, 110, 40))],
                [("329001", "泰州市", box(100, 30, 105, 40), "320000", "329000"),
                 ("329002", "仪征市", box(105, 30, 110, 40), "320000", "329000")],
                [("329001", "泰州市", box(100, 30, 105, 40), "320000", "329000"),
                 ("329002", "仪征市", box(105, 30, 110, 40), "320000", "329000")])
            cfg = _s18_cfg(root, 2000, raw)
            eff = mod.resolve_effective_source(2000, cfg, verify_hash=True)
            res = mod.audit_year(2000, cfg, tag="s18", source=eff)
            pc = res["cross_level"]["county_parent_codes"]
            self.assertEqual(pc["no_parent_count"], 0)
            bad = [f for f in res["findings"]
                   if f["check"] == "parent_aggregation_gap"
                   and f.get("code") in ("329001", "329002")]
            self.assertEqual(bad, [])

    def test_same_code_multirow_parent_is_flagged_not_silently_unioned(self):
        """同码多行父级必须显式标记（同码多行不折叠、不取首行）。"""
        from shapely.geometry import box
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = root / "raw.gpkg"
            _s18_write_gpkg(
                raw, 2000,
                [("230000", "省", box(100, 30, 110, 40))],
                [("232800", "伊春地区", box(100, 30, 105, 40), "230000", "232800"),
                 ("232800", "黑河地区", box(105, 30, 110, 40), "230000", "232800")],
                [("232801", "某县", box(100, 30, 105, 40), "230000", "232800")])
            cfg = _s18_cfg(root, 2000, raw)
            eff = mod.resolve_effective_source(2000, cfg, verify_hash=True)
            res = mod.audit_year(2000, cfg, tag="s18", source=eff)
            pc = res["cross_level"]["county_parent_codes"]
            groups = pc.get("parent_code_multirow_groups") or {}
            self.assertIn("232800", groups)
            self.assertEqual(set(groups["232800"]["names"]), {"伊春地区", "黑河地区"})
            flagged = [f for f in res["findings"]
                       if f["check"] == "parent_code_multirow"
                       and f.get("code") == "232800"]
            self.assertEqual(len(flagged), 1)


class InvalidGeometryCompletionTests(unittest.TestCase):
    def test_audit_level_completes_with_invalid_geometries(self):
        """无效几何不能使整年 union 抛 GEOSException；仍应计数并标注 ERROR。"""
        from shapely.geometry import Polygon
        bow1 = Polygon([(100, 30), (102, 32), (100, 32), (102, 30), (100, 30)])
        bow2 = Polygon([(104, 30), (106, 32), (104, 32), (106, 30), (104, 30)])
        recs = [_s18_county_rec(1, "110101", "坏1", bow1),
                _s18_county_rec(2, "110102", "坏2", bow2)]
        findings = []
        summary, union_geom, valid = mod.audit_level(
            2000, "county", recs, _s18_county_meta(), findings)
        self.assertEqual(len(valid), 2)
        self.assertEqual(summary["invalid_geometries"], 2)
        self.assertTrue(summary.get("union_fallback_used"))
        self.assertIsNotNone(union_geom)
        self.assertEqual(sum(1 for f in findings
                             if f["check"] == "invalid_geometry"), 2)

    def test_audit_year_completes_with_invalid_geometry(self):
        from shapely.geometry import Polygon, box
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = root / "raw.gpkg"
            bow = Polygon([(100, 30), (102, 32), (100, 32), (102, 30), (100, 30)])
            _s18_write_gpkg(
                raw, 2000,
                [("110000", "省", box(100, 30, 110, 40))],
                [("110100", "市", box(100, 30, 110, 40), "110000", "110100")],
                [("110101", "坏", bow, "110000", "110100")])
            cfg = _s18_cfg(root, 2000, raw)
            eff = mod.resolve_effective_source(2000, cfg, verify_hash=True)
            res = mod.audit_year(2000, cfg, tag="s18", source=eff)
            self.assertEqual(res["levels"]["county"]["invalid_geometries"], 1)
            self.assertTrue(any(f["check"] == "invalid_geometry"
                                for f in res["findings"]))


class LevelCacheCleanupTests(unittest.TestCase):
    def test_successful_year_removes_cache_files_even_on_hit(self):
        from shapely.geometry import box
        from shapely import wkb as swkb
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = root / "raw.gpkg"
            _s18_write_gpkg(
                raw, 2000,
                [("110000", "省", box(100, 30, 110, 40))],
                [("110100", "市", box(100, 30, 110, 40), "110000", "110100")],
                [("110101", "区", box(101, 31, 102, 32), "110000", "110100")])
            cfg = _s18_cfg(root, 2000, raw)
            eff = mod.resolve_effective_source(2000, cfg, verify_hash=True)
            cache_dir = root / "cache"
            cache_dir.mkdir()
            con = mod._open_ro(cfg["r1_dir"] / "T2000.gpkg")
            try:
                cur = con.cursor()
                for level in mod.LEVELS:
                    records, meta = mod._load_level(cur, 2000, level)
                    findings = []
                    summary, union_geom, valid = mod.audit_level(
                        2000, level, records, meta, findings)
                    key = mod._level_cache_key(
                        2000, level, None, eff["actual_sha256"])
                    cjson = cache_dir / f"T2000_{level}_{key}.json"
                    cwkb = cache_dir / f"T2000_{level}_{key}.union.wkb"
                    cjson.write_text(json.dumps({
                        "year": 2000, "level": level, "summary": summary,
                        "findings": findings,
                        "straight_boundary_candidates": [],
                    }, ensure_ascii=False, default=str), encoding="utf-8")
                    if union_geom is not None:
                        cwkb.write_bytes(swkb.dumps(union_geom))
            finally:
                con.close()
            before = sorted(p.name for p in cache_dir.iterdir())
            self.assertTrue(before)
            res = mod.audit_year(2000, cfg, tag="s18", source=eff,
                                 cache_dir=cache_dir, force_cache=False)
            self.assertEqual(res["levels"]["county"]["features"], 1)
            after = sorted(p.name for p in cache_dir.iterdir())
            self.assertEqual(after, [], f"cache hit files left behind: {after}")


def _s18_county_rec(fid, code, name, geom, parent="110000"):
    import hashlib
    from shapely import area as sarea
    blob = _s18_gpkg_wkb(geom)
    decoded, reason = mod.decode_gpkg_blob(blob)
    return {
        "fid": fid, "code": code, "name": name, "parent_code": parent,
        "province_code": "110000", "geom": decoded, "decode_reason": reason,
        "area": float(sarea(decoded)) if decoded is not None else 0.0,
        "holes": mod.hole_count(decoded), "parts": mod.part_count(decoded),
        "semantic": mod.classify_by_semantics(code, name),
        "blob_hash": hashlib.sha256(blob).hexdigest(),
    }


def _s18_county_meta():
    return {"table": "T2000_county", "code_col": "区划码", "name_col": "地名",
            "parent_col": "地级码", "prov_col": "省级码", "column_count": 6}




class CacheCorruptionRegressionTests(unittest.TestCase):
    def test_truncated_cache_union_wkb_falls_back_and_cleans_up(self):
        """缓存 WKB 截断/损坏时不能中断整年，应回退重算并清理坏缓存文件。"""
        from shapely.geometry import box
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = root / "raw.gpkg"
            _s18_write_gpkg(
                raw, 2000,
                [("110000", "省", box(100, 30, 110, 40))],
                [("110100", "市", box(100, 30, 110, 40), "110000", "110100")],
                [("110101", "区", box(101, 31, 102, 32), "110000", "110100")])
            cfg = _s18_cfg(root, 2000, raw)
            eff = mod.resolve_effective_source(2000, cfg, verify_hash=True)
            cache_dir = root / "cache"
            cache_dir.mkdir()
            key = mod._level_cache_key(2000, "county", None, eff["actual_sha256"])
            cjson = cache_dir / f"T2000_county_{key}.json"
            cwkb = cache_dir / f"T2000_county_{key}.union.wkb"
            cjson.write_text(json.dumps({"year": 2000, "level": "county",
                                         "summary": {}, "findings": [],
                                         "straight_boundary_candidates": []}),
                             encoding="utf-8")
            cwkb.write_bytes(b"truncated")
            res = mod.audit_year(2000, cfg, tag="s18", source=eff,
                                 cache_dir=cache_dir, force_cache=False)
            self.assertEqual(res["levels"]["county"]["features"], 1)
            self.assertEqual(sorted(p.name for p in cache_dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
