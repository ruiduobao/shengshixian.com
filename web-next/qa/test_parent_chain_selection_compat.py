#!/usr/bin/env python3
"""Small synthetic regression tests for parent-chain source selection and
downstream annual templates.

Select implementation root with CTAMAP_TOOLS_DIR to compare baseline vs candidate.
No real GPKG or private paths; fixtures are tiny synthetic files only.
"""
from __future__ import annotations

import gc
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import geopandas as gpd
import pandas as pd
from shapely.geometry import box

TOOLS_DIR = Path(os.environ.get(
    "CTAMAP_TOOLS_DIR",
    str(Path(__file__).resolve().parents[1] / "tools")))
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import build_native_annual as builder  # noqa: E402
import build_native_annual_year as year_builder  # noqa: E402
import annual_formats  # noqa: E402

YEAR = 2006


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def write_json(path: Path, doc) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def make_year_gpkg(path: Path, year: int, remark="base", county_code="SYN002"):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = {
        "province": [dict(featureId="syn-prov-1", code="SYN000", name="合成省",
                          level="province", provinceCode="SYN000",
                          provinceName="合成省", year=year, kind="省",
                          内部备注=remark, geometry=box(10, 10, 11, 11))],
        "prefecture": [dict(featureId="syn-pref-1", code="SYN001", name="合成市",
                            level="prefecture", provinceCode="SYN000",
                            provinceName="合成省", year=year, kind="地级市",
                            内部备注=remark, geometry=box(11, 10, 12, 11))],
        "county": [dict(featureId="syn-county-1", code=county_code, name="合成县",
                        level="county", provinceCode="SYN000",
                        provinceName="合成省", year=year, kind="县",
                        内部备注=remark, geometry=box(11.2, 10.2, 11.4, 10.4))],
    }
    for level, records in rows.items():
        frame = gpd.GeoDataFrame(pd.DataFrame(records), geometry="geometry", crs="EPSG:4326")
        frame.to_file(path, layer=f"T{year}_{level}", driver="GPKG",
                      mode="w" if level == "province" else "a")


def make_local_year_gpkg(path: Path, year: int, remark="base", county_code="SYN002"):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = {
        "province": [{"省": "合成省", "省级码": "SYN000", "省类型": "省",
                      "省级": "合成省", "year": year, "内部备注": remark,
                      "geometry": box(10, 10, 11, 11)}],
        "prefecture": [{"地名": "合成市", "区划码": "SYN001", "地级类": "地级市",
                        "省级": "合成省", "省级码": "SYN000", "year": year,
                        "内部备注": remark, "geometry": box(11, 10, 12, 11)}],
        "county": [{"地名": "合成县", "区划码": county_code, "县级类": "县",
                    "省级": "合成省", "省级码": "SYN000", "year": year,
                    "内部备注": remark, "geometry": box(11.2, 10.2, 11.4, 10.4)}],
    }
    for level, records in rows.items():
        frame = gpd.GeoDataFrame(pd.DataFrame(records), geometry="geometry", crs="EPSG:4326")
        frame.to_file(path, layer=f"T{year}_{level}", driver="GPKG",
                      mode="w" if level == "province" else "a")


def make_transition_receipts(root: Path, pre_sha: str, post_sha: str, tag: str):
    apply = write_json(root / f"{tag}-apply.json", {
        "schema": "ctamap.synthetic-apply.v1", "status": "ok",
        "source": {"sha256": pre_sha}, "output": {"sha256": post_sha},
    })
    accept = write_json(root / f"{tag}-accept.json", {
        "schema": "ctamap.synthetic-acceptance.v1", "verdict": "PASS",
        "pins": {"derived_sha256": post_sha, "preimage_sha256": pre_sha},
        "public_8fields": {"unchanged": True},
    })
    return {
        "verification_receipt": {"path": str(apply), "sha256": sha256_file(apply)},
        "independent_acceptance": {"path": str(accept), "sha256": sha256_file(accept)},
    }


def make_manifest(path: Path, entries):
    return write_json(path, {
        "schema": "ctamap.native-annual.local-source-selection.v1",
        "selection_id": "synthetic-parent-chain-test",
        "scope": "local_candidate_source_selection_only",
        "status": "local_candidate_verified_not_nationally_activated",
        "entries": entries,
    })


def make_trusted(path: Path, raw: Path):
    return write_json(path, {"schemaVersion": 1, "years": {str(YEAR): {
        "path": str(raw), "bytes": raw.stat().st_size, "sha256": sha256_file(raw),
        "baseVersion": "R1", "sourceLabel": "R1",
        "license": "synthetic local preflight license text; no public authorization",
        "publicEligible": False,
    }}})


class FakeCatalog:
    def __init__(self, mapping):
        self.mapping = mapping
        self.ISLAND_DIR = None

    def _resolve_gpkg(self, year):
        return self.mapping.get(year, (None, None))

    def _load_island_overlay(self, year, path, version):
        raise AssertionError("island overlay must not load")


class ParentChainCompatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="parent-chain-compat-"))

    def tearDown(self):
        gc.collect()
        for _ in range(3):
            if not self.tmp.exists():
                break
            shutil.rmtree(self.tmp, ignore_errors=True)

    def _fixture(self):
        raw = self.tmp / f"T{YEAR}.raw.gpkg"
        parent = self.tmp / f"T{YEAR}.parent.gpkg"
        final = self.tmp / f"T{YEAR}.final.gpkg"
        make_year_gpkg(raw, YEAR, remark="raw")
        make_year_gpkg(parent, YEAR, remark="parent-internal")
        make_year_gpkg(final, YEAR, remark="final-internal-alias")
        raw_sha, parent_sha, final_sha = (sha256_file(p) for p in (raw, parent, final))
        parent_receipts = make_transition_receipts(self.tmp, raw_sha, parent_sha, "parent")
        final_receipts = make_transition_receipts(self.tmp, parent_sha, final_sha, "final")
        return {
            "raw": raw, "parent": parent, "final": final,
            "raw_sha": raw_sha, "parent_sha": parent_sha, "final_sha": final_sha,
            "parent_receipts": parent_receipts, "final_receipts": final_receipts,
        }

    def _entry(self, f, *, parent_chain=True):
        entry = {
            "year": YEAR,
            "source_path": str(f["final"]), "source_bytes": f["final"].stat().st_size,
            "source_sha256": f["final_sha"],
            "preimage_path": str(f["raw"]), "preimage_bytes": f["raw"].stat().st_size,
            "preimage_sha256": f["raw_sha"],
            "source_version": "R1", "source_label": "R1",
            "change_class": "metadata_only_public_8_fields_unchanged",
            "public_8_fields_unchanged": True, "geometry_blobs_unchanged": True,
            "changed_fields": ["内部备注"],
            "verification_receipt": f["final_receipts"]["verification_receipt"],
            "independent_acceptance": f["final_receipts"]["independent_acceptance"],
        }
        if parent_chain:
            entry["parentChain"] = [{
                "path": str(f["parent"]), "bytes": f["parent"].stat().st_size,
                "sha256": f["parent_sha"],
                "verification_receipt": f["parent_receipts"]["verification_receipt"],
                "independent_acceptance": f["parent_receipts"]["independent_acceptance"],
            }]
        return entry

    def test_parent_chain_candidate_builds_and_binds(self):
        f = self._fixture()
        manifest = make_manifest(self.tmp / "selection.json", [self._entry(f)])
        trusted = make_trusted(self.tmp / "trusted.json", f["raw"])
        # Baseline fails here because final receipts do not contain raw preimage sha.
        loaded = builder._load_source_selection(manifest, expected_sha256=sha256_file(manifest))
        self.assertEqual(loaded["entries"][YEAR]["parentChain"][0]["sha256"], f["parent_sha"])
        trusted_loaded = builder._load_trusted_source_manifest(trusted, expected_sha256=sha256_file(trusted))
        resolved = builder._resolve_effective_detail(
            YEAR, FakeCatalog({YEAR: (f["raw"], "R1")}), loaded,
            trusted_sources=trusted_loaded)
        self.assertEqual(Path(resolved[0]).resolve(), f["final"].resolve())
        self.assertEqual(resolved[1:], ("R1", "R1"))
        report = builder.preflight_source_selection(
            [YEAR], catalog_module=FakeCatalog({YEAR: (f["raw"], "R1")}),
            source_manifest=trusted, source_manifest_sha256=sha256_file(trusted),
            source_selection_manifest=manifest, source_selection_manifest_sha256=sha256_file(manifest),
            verify_files=False)
        self.assertTrue(report["ok"], report)
        builder.build(
            self.tmp / "out", self.tmp / "work", [YEAR],
            catalog_module=FakeCatalog({YEAR: (f["raw"], "R1")}),
            source_selection_manifest=manifest, source_selection_manifest_sha256=sha256_file(manifest),
            source_manifest=trusted, source_manifest_sha256=sha256_file(trusted))
        effective = json.loads((self.tmp / "work" / "effective-clean-source-manifest.json").read_text("utf-8"))
        rec = effective["years"][str(YEAR)]
        self.assertEqual(rec["selectionBinding"]["parentChain"][0]["sha256"], f["parent_sha"])
        normalized = year_builder._normalize_source_record(YEAR, rec)
        self.assertEqual(normalized["selectionBinding"]["parentChain"][0]["sha256"], f["parent_sha"])
        self.assertEqual(normalized["sha256"], f["final_sha"])

    def test_former_parent_cannot_be_final_source(self):
        f = self._fixture()
        bad = self._entry(f)
        bad["source_path"] = str(f["parent"])
        bad["source_bytes"] = f["parent"].stat().st_size
        bad["source_sha256"] = f["parent_sha"]
        bad["verification_receipt"] = f["parent_receipts"]["verification_receipt"]
        bad["independent_acceptance"] = f["parent_receipts"]["independent_acceptance"]
        bad["parentChain"][0]["path"] = str(f["parent"])
        manifest = make_manifest(self.tmp / "bad-former-parent.json", [bad])
        with self.assertRaisesRegex(ValueError, "parentChain|former parent|路径重复"):
            builder._load_source_selection(manifest)

    def test_chain_tamper_and_old_mode_compat(self):
        f = self._fixture()
        # Missing raw pin in parent step receipt must fail.
        step_bad = self._entry(f)
        wrong_parent_receipts = make_transition_receipts(self.tmp, "a" * 64, f["parent_sha"], "wrong-parent")
        step_bad["parentChain"][0]["verification_receipt"] = wrong_parent_receipts["verification_receipt"]
        step_bad["parentChain"][0]["independent_acceptance"] = wrong_parent_receipts["independent_acceptance"]
        manifest = make_manifest(self.tmp / "bad-step.json", [step_bad])
        with self.assertRaisesRegex(ValueError, "未绑定哈希"):
            builder._load_source_selection(manifest)
        # Old no-parentChain direct raw->final receipts still work unchanged.
        old_entry = self._entry(f, parent_chain=False)
        direct_receipts = make_transition_receipts(self.tmp, f["raw_sha"], f["final_sha"], "direct")
        old_entry["verification_receipt"] = direct_receipts["verification_receipt"]
        old_entry["independent_acceptance"] = direct_receipts["independent_acceptance"]
        old_manifest = make_manifest(self.tmp / "old.json", [old_entry])
        loaded_old = builder._load_source_selection(old_manifest)
        self.assertNotIn("parentChain", loaded_old["entries"][YEAR])
        # Year builder rejects tampered binding that makes effectiveSource a former parent step.
        manifest_ok = make_manifest(self.tmp / "ok.json", [self._entry(f)])
        loaded = builder._load_source_selection(manifest_ok)
        trusted = builder._load_trusted_source_manifest(make_trusted(self.tmp / "trusted2.json", f["raw"]))
        rec = builder._effective_clean_source_record(
            YEAR, trusted["entries"][YEAR], loaded["entries"][YEAR],
            trusted["manifest_sha256"], loaded["selection_id"], loaded["manifest_sha256"])
        tampered = json.loads(json.dumps(rec))
        tampered["path"] = str(f["parent"])
        tampered["bytes"] = f["parent"].stat().st_size
        tampered["sha256"] = f["parent_sha"]
        tampered["selectionBinding"]["effectiveSource"].update(
            {"path": str(f["parent"]), "bytes": f["parent"].stat().st_size, "sha256": f["parent_sha"]})
        tampered["selectionBinding"]["derived"].update(
            {"path": str(f["parent"]), "bytes": f["parent"].stat().st_size, "sha256": f["parent_sha"]})
        with self.assertRaises(year_builder.Refusal):
            year_builder._normalize_source_record(YEAR, tampered)

    def test_public_code_change_selection_route_rejected(self):
        f = self._fixture()
        entry = self._entry(f)
        entry["changed_fields"] = ["code", "区划码", "县级码", "地级", "地级码", "地级类"]
        manifest = make_manifest(self.tmp / "public-code.json", [entry])
        with self.assertRaisesRegex(ValueError, "公开模型|新 map version|增量发布"):
            builder._load_source_selection(manifest)

    def test_downstream_annual_formats_handle_public_code_and_alias_only(self):
        raw = self.tmp / "local-raw.gpkg"
        code_changed = self.tmp / "local-code.gpkg"
        alias_changed = self.tmp / "local-alias.gpkg"
        make_local_year_gpkg(raw, YEAR, remark="base", county_code="SYN002")
        make_local_year_gpkg(code_changed, YEAR, remark="base", county_code="SYN009")
        make_local_year_gpkg(alias_changed, YEAR, remark="alias-only", county_code="SYN002")
        rec_code, geom_code = annual_formats._read_layer(code_changed, YEAR, "county")
        rec_raw, _ = annual_formats._read_layer(raw, YEAR, "county")
        self.assertEqual(set(rec_code[0]), set(annual_formats.FIELDS))
        self.assertEqual(rec_code[0]["code"], "SYN009")
        self.assertEqual(rec_code[0]["name"], "合成县")
        self.assertEqual(rec_raw[0]["code"], "SYN002")
        rec_alias, _ = annual_formats._read_layer(alias_changed, YEAR, "county")
        self.assertEqual(rec_alias[0]["code"], "SYN002")
        self.assertEqual(rec_alias[0]["name"], "合成县")
        self.assertEqual(rec_alias[0]["featureId"], rec_raw[0]["featureId"])
        self.assertIsNotNone(geom_code[0])
        # metadata-only alias addition leaves public 8-field projection unchanged;
        # public code change is representable through the 8-field annual template.
        self.assertEqual({k: rec_code[0][k] for k in annual_formats.FIELDS if k not in ("code", "featureId")},
                         {k: rec_raw[0][k] for k in annual_formats.FIELDS if k not in ("code", "featureId")})
        self.assertNotEqual(rec_code[0]["featureId"], rec_raw[0]["featureId"])


if __name__ == "__main__":
    unittest.main()
