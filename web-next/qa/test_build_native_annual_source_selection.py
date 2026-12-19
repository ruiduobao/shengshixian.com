#!/usr/bin/env python3
"""Synthetic tests for explicit local candidate annual source selection.

All fixtures are small synthetic GPKGs with synthetic names/codes/featureIds;
no real annual GPKG, real fid, or private receipt path is referenced.
"""
from __future__ import annotations

import gc
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import geopandas as gpd
import pandas as pd
import sqlite3
from shapely.geometry import box

WEB_ROOT = Path(__file__).resolve().parent.parent
TOOLS = WEB_ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import build_native_annual as builder  # noqa: E402
import build_native_annual_year as year_builder  # noqa: E402
import verify_public_map_unchanged as verifier  # noqa: E402

YEAR = 2006
R2_YEAR = 1998
PUBLIC_FIELDS = ("featureId", "code", "name", "level", "provinceCode",
                 "provinceName", "year", "kind")
INTERNAL_FIELD = "内部备注"


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def sqlite_tables_equal(left, right):
    with closing(sqlite3.connect(str(left))) as a, closing(sqlite3.connect(str(right))) as b:
        tables_a = [row[0] for row in a.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        tables_b = [row[0] for row in b.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        if tables_a != tables_b:
            return False
        for table in tables_a:
            rows_a = a.execute(f'SELECT * FROM "{table}"').fetchall()
            rows_b = b.execute(f'SELECT * FROM "{table}"').fetchall()
            if rows_a != rows_b:
                return False
    return True


def table_columns(path, table):
    with closing(sqlite3.connect(str(path))) as connection:
        return [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')]


class FakeCatalog:
    CATALOG_PATH = None
    GRADED_DIR = None

    def __init__(self, mapping, island_dir=None, fail_if_loaded=False):
        self.mapping = mapping
        self.ISLAND_DIR = island_dir
        self.fail_if_loaded = fail_if_loaded
        self.island_loaded = False

    def _resolve_gpkg(self, year):
        return self.mapping.get(year, (None, None))

    def _load_island_overlay(self, year, path, version):
        self.island_loaded = True
        if self.fail_if_loaded:
            raise AssertionError("island loader must not be called for selected year")
        return None


def make_year_gpkg(path, year, remark="base", county_code="SYN002",
                   county_name="合成县"):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = {
        "province": [dict(featureId="syn-prov-1", code="SYN000", name="合成省",
                          level="province", provinceCode="SYN000",
                          provinceName="合成省", year=year, kind="省",
                          **{INTERNAL_FIELD: remark},
                          geometry=box(10, 10, 11, 11))],
        "prefecture": [dict(featureId="syn-pref-1", code="SYN001", name="合成市",
                            level="prefecture", provinceCode="SYN000",
                            provinceName="合成省", year=year, kind="地级市",
                            **{INTERNAL_FIELD: remark},
                            geometry=box(11, 10, 12, 11))],
        "county": [dict(featureId="syn-county-1", code=county_code, name=county_name,
                        level="county", provinceCode="SYN000",
                        provinceName="合成省", year=year, kind="县",
                        **{INTERNAL_FIELD: remark},
                        geometry=box(11.2, 10.2, 11.4, 10.4))],
    }
    for level, records in rows.items():
        frame = gpd.GeoDataFrame(pd.DataFrame(records), geometry="geometry",
                                 crs="EPSG:4326")
        frame.to_file(path, layer=f"T{year}_{level}", driver="GPKG",
                      mode="w" if level == "province" else "a")


def make_local_year_gpkg(path, year, remark="base"):
    """Local research-GPKG shaped fixture (Chinese core columns, no featureId)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = {
        "province": [{"省": "合成省", "省级码": "SYN000", "省类型": "省",
                      "省级": "合成省", "year": year, INTERNAL_FIELD: remark,
                      "geometry": box(10, 10, 11, 11)}],
        "prefecture": [{"地名": "合成市", "区划码": "SYN001", "地级类": "地级市",
                        "省级": "合成省", "省级码": "SYN000", "year": year,
                        INTERNAL_FIELD: remark,
                        "geometry": box(11, 10, 12, 11)}],
        "county": [{"地名": "合成县", "区划码": "SYN002", "县级类": "县",
                    "省级": "合成省", "省级码": "SYN000", "year": year,
                    INTERNAL_FIELD: remark,
                    "geometry": box(11.2, 10.2, 11.4, 10.4)}],
    }
    for level, records in rows.items():
        frame = gpd.GeoDataFrame(pd.DataFrame(records), geometry="geometry",
                                 crs="EPSG:4326")
        frame.to_file(path, layer=f"T{year}_{level}", driver="GPKG",
                      mode="w" if level == "province" else "a")


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return path


def make_receipts(root, derived_sha, preimage_sha):
    apply_path = write_json(Path(root) / "apply.json", {
        "schema": "ctamap.synthetic-local-apply.v1",
        "status": "ok",
        "source": {"sha256": preimage_sha},
        "output": {"sha256": derived_sha},
    })
    acceptance_path = write_json(Path(root) / "acceptance.json", {
        "schema": "ctamap.synthetic-independent-acceptance.v1",
        "verdict": "PASS",
        "pins": {"derived_sha256": derived_sha, "preimage_sha256": preimage_sha},
        "public_8fields": {"unchanged": True},
    })
    return {
        "verification_receipt": {"path": str(apply_path), "sha256": sha256_file(apply_path)},
        "independent_acceptance": {"path": str(acceptance_path),
                                   "sha256": sha256_file(acceptance_path)},
    }


def make_manifest(path, entries=None, status="local_candidate_verified_not_nationally_activated"):
    return write_json(path, {
        "schema": "ctamap.native-annual.local-source-selection.v1",
        "selection_id": "synthetic-test-selection",
        "scope": "local_candidate_source_selection_only",
        "status": status,
        "entries": entries or [],
    })


def make_entry(preimage, derived, year=YEAR, changed_fields=None,
               change_class=None, source_version="R1"):
    changed_fields = changed_fields or [INTERNAL_FIELD]
    preimage_sha = sha256_file(preimage)
    derived_sha = sha256_file(derived)
    receipts = make_receipts(Path(preimage).parent, derived_sha, preimage_sha)
    return {
        "year": year,
        "source_path": str(derived),
        "source_bytes": Path(derived).stat().st_size,
        "source_sha256": derived_sha,
        "preimage_path": str(preimage),
        "preimage_bytes": Path(preimage).stat().st_size,
        "preimage_sha256": preimage_sha,
        "source_version": source_version,
        "source_label": source_version,
        "change_class": change_class or "metadata_only_public_8_fields_unchanged",
        "public_8_fields_unchanged": True,
        "geometry_blobs_unchanged": True,
        "changed_fields": changed_fields,
        "verification_receipt": receipts["verification_receipt"],
        "independent_acceptance": receipts["independent_acceptance"],
    }


def make_trusted_manifest(path, records):
    years = {}
    for year, record in records.items():
        years[str(year)] = {
            "path": str(record["path"]),
            "bytes": int(record["bytes"]),
            "sha256": record["sha256"],
            "baseVersion": record.get("baseVersion"),
            "sourceLabel": record.get("sourceLabel"),
            "license": record.get("license", "synthetic local preflight license text; no public authorization"),
            "publicEligible": record.get("publicEligible", False),
        }
    return write_json(path, {"schemaVersion": 1, "years": years})


def trusted_record(path, base_version="R1", source_label=None):
    return {
        "path": path,
        "bytes": Path(path).stat().st_size,
        "sha256": sha256_file(path),
        "baseVersion": base_version,
        "sourceLabel": source_label or base_version,
        "license": "synthetic local preflight license text; no public authorization",
        "publicEligible": False,
    }


def trust_record_with(record, **updates):
    result = dict(record)
    result.update(updates)
    return result


class SourceSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="native-annual-selection-test-"))
        self.base = self.tmp / f"T{YEAR}.base.gpkg"
        self.meta = self.tmp / f"T{YEAR}.meta.gpkg"
        self.code = self.tmp / f"T{YEAR}.code.gpkg"
        make_year_gpkg(self.base, YEAR, remark="base")
        make_year_gpkg(self.meta, YEAR, remark="internal-only-change")
        make_year_gpkg(self.code, YEAR, remark="internal-only-change",
                       county_code="SYN003")
        self.base_sha = sha256_file(self.base)
        self.meta_sha = sha256_file(self.meta)

    def tearDown(self):
        gc.collect()
        for _ in range(3):
            if not self.tmp.exists():
                break
            shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_cli_tree(self):
        root = self.tmp / "cli-tree"
        web = root / "web-next"
        (web / "tools").mkdir(parents=True, exist_ok=True)
        (web / "qa").mkdir(parents=True, exist_ok=True)
        (web / "server").mkdir(parents=True, exist_ok=True)
        for rel in ("tools/build_native_annual.py", "tools/annual_formats.py",
                    "qa/check_annual_formats.py"):
            shutil.copyfile(WEB_ROOT / rel, web / rel)
        (web / "server" / "catalog.py").write_text(
            "import json, os\n"
            "from pathlib import Path\n"
            "_MAP = json.loads(Path(os.environ['SYNTH_CATALOG_MAP']).read_text('utf-8'))\n"
            "CATALOG_PATH = None\n"
            "GRADED_DIR = None\n"
            "def _resolve_gpkg(year):\n"
            "    item = _MAP.get(str(year))\n"
            "    return (Path(item['path']), item['version']) if item else (None, None)\n"
            "def _load_island_overlay(year, path, version):\n"
            "    return None\n",
            encoding="utf-8")
        map_path = root / "stub-catalog-map.json"
        return web / "tools" / "build_native_annual.py", map_path

    def _run_cli(self, script, map_path, args):
        env = os.environ.copy()
        env["SYNTH_CATALOG_MAP"] = str(map_path)
        return subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(script)] + [str(a) for a in args],
            capture_output=True, text=True, encoding="utf-8", timeout=180, env=env)

    def _run_year_cli(self, args):
        return subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8",
             str(TOOLS / "build_native_annual_year.py")] + [str(a) for a in args],
            capture_output=True, text=True, encoding="utf-8", timeout=180)

    def _run_stitch_cli(self, args):
        return self._run_year_cli(list(args))

    def _make_stitch_export(self, root, year, record):
        fixture = year_builder.create_synthetic_export(root, year)
        license_text = record["license"]
        for sub in ("derived-admin-out", "four-layer-out"):
            manifest_path = Path(fixture["exportRoot"]) / sub / "public-manifest.json"
            doc = json.loads(manifest_path.read_text("utf-8"))
            doc["syntheticFixture"] = False
            doc["previewOnly"] = False
            doc["license"] = license_text
            prov = doc["sourceProvenance"]
            prov.update({
                "kind": "real-effective-source", "year": year,
                "sourceVersion": record["sourceLabel"],
                "baseVersion": record["baseVersion"],
                "sourceLabel": record["sourceLabel"],
                "effectiveSourceSha256": record["sha256"],
                "effectiveSourceBytes": record["bytes"],
                "license": license_text, "publicEligible": True, "verified": True,
                "authorization": {"authorized": True, "publicEligible": True},
            })
            for layer_name, layer in doc["layers"].items():
                if layer_name == "maritime":
                    continue
                layer["sourceSha256"] = record["sha256"]
                layer["sourceVersion"] = record["sourceLabel"]
                layer["license"] = license_text
            manifest_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                                     encoding="utf-8")
        return fixture

    def test_public_map_condition_and_visible_semantics(self):
        positive = verifier.verify(self.base, self.meta, YEAR)
        self.assertTrue(positive["ok"], positive)
        self.assertEqual(positive["verdict"], "PASS")
        self.assertEqual(positive["public_8field_changed_count"], 0)
        self.assertEqual(positive["geometry_blob_changed_count"], 0)
        self.assertEqual(tuple(positive["download_visible_fields"]), PUBLIC_FIELDS)
        self.assertFalse(positive["requires_new_map_version"])
        self.assertIn(f"T{YEAR}_county:{INTERNAL_FIELD}",
                      positive["changed_internal_columns"])

        negative = verifier.verify(self.base, self.code, YEAR)
        self.assertFalse(negative["ok"], negative)
        self.assertEqual(negative["verdict"], "FAIL")
        self.assertGreater(negative["public_8field_changed_count"], 0)
        self.assertTrue(negative["requires_new_map_version"])
        self.assertIn("new_map_version", negative["reason"])
        self.assertIn("incremental release", negative["reason"])

    def test_metadata_only_selected_source_is_consumed_but_not_download_visible(self):
        manifest = make_manifest(self.tmp / "selection.json", [
            make_entry(self.base, self.meta)])
        trusted = make_trusted_manifest(self.tmp / "trusted.json", {
            YEAR: trusted_record(self.base)})
        catalog = FakeCatalog({YEAR: (self.base, "R1")})
        out = self.tmp / "out-selected"
        work = self.tmp / "work-selected"
        result = builder.build(
            out, work, [YEAR], catalog_module=catalog, verify=True,
            source_selection_manifest=manifest,
            source_selection_manifest_sha256=sha256_file(manifest),
            source_manifest=trusted, source_manifest_sha256=sha256_file(trusted))
        self.assertEqual(result["built"], [YEAR])
        receipt = json.loads((work / "receipts" / f"{YEAR}.receipt.json").read_text("utf-8"))
        self.assertEqual(receipt["source_sha256"], self.meta_sha)
        self.assertEqual(receipt["source_version"], "R1")
        self.assertEqual(receipt["source"], "R1")
        sidecar = json.loads(
            (work / "receipts" / f"{YEAR}.source-selection.json").read_text("utf-8"))
        self.assertEqual(sidecar["source_sha256"], self.meta_sha)
        self.assertEqual(sidecar["preimage_sha256"], self.base_sha)
        self.assertEqual(sidecar["manifest_sha256"], sha256_file(manifest))
        self.assertEqual(tuple(sidecar["public_download_visible_fields"]), PUBLIC_FIELDS)
        self.assertFalse(sidecar["public_download_visible_change"])
        self.assertEqual(sidecar["visible_semantics"],
                         "metadata_only_internal_fields_not_exported_by_annual_download")
        self.assertEqual(sha256_file(self.base), self.base_sha)
        self.assertEqual(sha256_file(self.meta), self.meta_sha)
        effective = json.loads(
            (work / "effective-clean-source-manifest.json").read_text("utf-8"))
        record = effective["years"][str(YEAR)]
        self.assertEqual(record["path"], str(self.meta.resolve()))
        self.assertEqual(record["sha256"], self.meta_sha)
        self.assertEqual(record["selectionSha256"], sha256_file(manifest))
        binding = record["selectionBinding"]
        self.assertEqual(binding["rawPreimage"]["sha256"], self.base_sha)
        self.assertEqual(binding["effectiveSource"]["sha256"], self.meta_sha)
        self.assertEqual(binding["derived"]["sha256"], self.meta_sha)
        self.assertEqual(binding["selection"]["manifestSha256"], sha256_file(manifest))
        self.assertEqual(binding["approval"]["verificationReceipt"]["sha256"],
                         sha256_file(Path(
                             json.loads(manifest.read_text("utf-8"))["entries"][0]
                             ["verification_receipt"]["path"])))
        normalized = year_builder._normalize_source_record(YEAR, record)
        self.assertEqual(normalized["selectionSha256"], sha256_file(manifest))
        self.assertTrue(normalized["bindingRequired"])
        self.assertEqual(normalized["selectionBinding"]["rawPreimage"]["sha256"], self.base_sha)

        county_columns = table_columns(out / "downloads" / f"T{YEAR}.gpkg",
                                       f"T{YEAR}_county")
        self.assertNotIn(INTERNAL_FIELD, county_columns)
        self.assertEqual({field for field in PUBLIC_FIELDS if field in county_columns},
                         set(PUBLIC_FIELDS))

        baseline_out = self.tmp / "out-baseline"
        baseline_work = self.tmp / "work-baseline"
        builder.build(baseline_out, baseline_work, [YEAR], catalog_module=catalog,
                      verify=True)
        self.assertTrue(sqlite_tables_equal(
            out / "downloads" / f"T{YEAR}.gpkg",
            baseline_out / "downloads" / f"T{YEAR}.gpkg"))
        for fmt in builder.FORMATS:
            self.assertEqual(
                sha256_file(out / "annual-formats" / str(YEAR) / f"{fmt}.zip"),
                sha256_file(baseline_out / "annual-formats" / str(YEAR) / f"{fmt}.zip"))

    def test_local_research_gpkg_shape_exports_only_public_8_fields(self):
        local_base = self.tmp / f"T{YEAR}.local.base.gpkg"
        local_meta = self.tmp / f"T{YEAR}.local.meta.gpkg"
        make_local_year_gpkg(local_base, YEAR, remark="base")
        make_local_year_gpkg(local_meta, YEAR, remark="internal-only-change")
        manifest = make_manifest(self.tmp / "local-selection.json", [
            make_entry(local_base, local_meta)])
        trusted = make_trusted_manifest(self.tmp / "local-trusted.json", {
            YEAR: trusted_record(local_base)})
        catalog = FakeCatalog({YEAR: (local_base, "R1")})
        out = self.tmp / "local-out"
        work = self.tmp / "local-work"
        result = builder.build(
            out, work, [YEAR], catalog_module=catalog, verify=True,
            source_selection_manifest=manifest,
            source_selection_manifest_sha256=sha256_file(manifest),
            source_manifest=trusted, source_manifest_sha256=sha256_file(trusted))
        self.assertEqual(result["built"], [YEAR])
        receipt = json.loads((work / "receipts" / f"{YEAR}.receipt.json").read_text("utf-8"))
        self.assertEqual(receipt["source_sha256"], sha256_file(local_meta))
        for level in builder.LEVELS:
            table = f"T{YEAR}_{level}"
            columns = table_columns(out / "downloads" / f"T{YEAR}.gpkg", table)
            self.assertNotIn(INTERNAL_FIELD, columns)
            for field in PUBLIC_FIELDS:
                self.assertIn(field, columns)
        sidecar = json.loads(
            (work / "receipts" / f"{YEAR}.source-selection.json").read_text("utf-8"))
        self.assertFalse(sidecar["public_download_visible_change"])
        self.assertIn("not_exported_by_annual_download", sidecar["visible_semantics"])

    def test_rollback_removing_selection_restores_preimage(self):
        manifest = make_manifest(self.tmp / "selection.json", [
            make_entry(self.base, self.meta)])
        trusted = make_trusted_manifest(self.tmp / "trusted.json", {
            YEAR: trusted_record(self.base)})
        catalog = FakeCatalog({YEAR: (self.base, "R1")})
        out = self.tmp / "out"
        work = self.tmp / "work"
        builder.build(out, work, [YEAR], catalog_module=catalog,
                      source_selection_manifest=manifest,
                      source_selection_manifest_sha256=sha256_file(manifest),
                      source_manifest=trusted, source_manifest_sha256=sha256_file(trusted))
        receipt = json.loads((work / "receipts" / f"{YEAR}.receipt.json").read_text("utf-8"))
        self.assertEqual(receipt["source_sha256"], self.meta_sha)
        self.assertTrue((work / "receipts" / f"{YEAR}.source-selection.json").exists())

        result = builder.build(out, work, [YEAR], catalog_module=catalog)
        self.assertEqual(result["built"], [YEAR])
        receipt = json.loads((work / "receipts" / f"{YEAR}.receipt.json").read_text("utf-8"))
        self.assertEqual(receipt["source_sha256"], self.base_sha)
        self.assertFalse((work / "receipts" / f"{YEAR}.source-selection.json").exists())
        self.assertTrue(list((work / "retained").rglob(f"T{YEAR}.gpkg")))
        self.assertEqual(sha256_file(self.base), self.base_sha)
        self.assertEqual(sha256_file(self.meta), self.meta_sha)

    def test_manifest_sha_pin_rejects_unexpected_manifest(self):
        manifest = make_manifest(self.tmp / "selection.json", [
            make_entry(self.base, self.meta)])
        selection = builder._load_source_selection(
            manifest, expected_sha256=sha256_file(manifest))
        self.assertIn(YEAR, selection["entries"])
        with self.assertRaisesRegex(ValueError, "SHA-256 不匹配"):
            builder._load_source_selection(manifest, expected_sha256="0" * 64)
        with self.assertRaisesRegex(ValueError, "必须同时提供 source/selection manifest"):
            builder.build(self.tmp / "o", self.tmp / "w", [YEAR],
                          catalog_module=FakeCatalog({YEAR: (self.base, "R1")}),
                          source_selection_manifest_sha256="0" * 64)

    def test_rejects_code_change_and_public_field_manifest(self):
        bad_class = make_entry(
            self.base, self.code, changed_fields=["code"],
            change_class="public_code_change_requires_new_map_version")
        manifest = make_manifest(self.tmp / "bad-class.json", [bad_class])
        with self.assertRaisesRegex(ValueError, "新 map version|增量发布"):
            builder._load_source_selection(manifest)
        bad_field = make_entry(self.base, self.code, changed_fields=["区划码"])
        manifest = make_manifest(self.tmp / "bad-field.json", [bad_field])
        with self.assertRaisesRegex(ValueError, "公开模型|新 map version|增量发布"):
            builder._load_source_selection(manifest)

    def test_rejects_duplicate_year_and_sha_or_path_mismatch(self):
        entry = make_entry(self.base, self.meta)
        manifest = make_manifest(self.tmp / "duplicate.json", [entry, dict(entry)])
        with self.assertRaisesRegex(ValueError, "多个本地源选择条目"):
            builder._load_source_selection(manifest)
        manifest = make_manifest(self.tmp / "selection.json", [entry])
        selection = builder._load_source_selection(manifest)
        catalog = FakeCatalog({YEAR: (self.base, "R1")})
        self.assertEqual(builder._resolve_effective_detail(YEAR, catalog, selection),
                         (self.meta, "R1", "R1"))
        with self.assertRaisesRegex(ValueError, "前像路径必须等于当前基准"):
            builder._resolve_effective_detail(
                YEAR, FakeCatalog({YEAR: (self.meta, "R1")}), selection)
        entry_same = make_entry(self.base, self.meta)
        entry_same["source_path"] = str(self.base)
        with self.assertRaisesRegex(ValueError, "同一路径"):
            builder._load_source_selection(
                make_manifest(self.tmp / "same.json", [entry_same]))
        entry_bad = make_entry(self.base, self.meta)
        entry_bad["source_sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "未绑定哈希"):
            builder._load_source_selection(
                make_manifest(self.tmp / "badsha.json", [entry_bad]))
        with self.meta.open("r+b") as stream:
            original = stream.read(1)
            stream.seek(0)
            stream.write(bytes([original[0] ^ 0xff]))
        with self.assertRaisesRegex(ValueError, "派生候选源 SHA-256 不匹配"):
            builder._resolve_effective_detail(YEAR, catalog, selection)

    def test_island_overlay_manifest_conflict_without_loading_big_files(self):
        entry = make_entry(self.base, self.meta)
        selection = builder._load_source_selection(
            make_manifest(self.tmp / "island.json", [entry]))
        island_dir = self.tmp / "island"
        island_dir.mkdir()
        write_json(island_dir / f"{YEAR}.json", {"year": YEAR, "status": "approved"})
        catalog = FakeCatalog({YEAR: (self.base, "R1")},
                              island_dir=island_dir, fail_if_loaded=True)
        with self.assertRaisesRegex(ValueError, "岛屿修正清单|NLD"):
            builder._resolve_effective_detail(YEAR, catalog, selection)
        self.assertFalse(catalog.island_loaded)

    def test_r2_year_requires_r2_base_and_label(self):
        r2_base = self.tmp / f"T{R2_YEAR}.R2.base.gpkg"
        r2_meta = self.tmp / f"T{R2_YEAR}.R2.meta.gpkg"
        make_year_gpkg(r2_base, R2_YEAR, remark="base")
        make_year_gpkg(r2_meta, R2_YEAR, remark="internal-only-change")
        entry_r1 = make_entry(r2_base, r2_meta, year=R2_YEAR, source_version="R1")
        selection = builder._load_source_selection(
            make_manifest(self.tmp / "r2r1.json", [entry_r1]))
        with self.assertRaisesRegex(ValueError, "版本 R1 与当前基准 R2 不一致"):
            builder._resolve_effective_detail(
                R2_YEAR, FakeCatalog({R2_YEAR: (r2_base, "R2")}), selection)
        entry_r2 = make_entry(r2_base, r2_meta, year=R2_YEAR, source_version="R2")
        selection_r2 = builder._load_source_selection(
            make_manifest(self.tmp / "r2.json", [entry_r2]))
        self.assertEqual(builder._resolve_effective_detail(
            R2_YEAR, FakeCatalog({R2_YEAR: (r2_base, "R2")}), selection_r2),
            (r2_meta, "R2", "R2"))

    def test_hash_reads_no_duplicate_large_file_pass(self):
        manifest = make_manifest(self.tmp / "selection.json", [
            make_entry(self.base, self.meta)])
        trusted = make_trusted_manifest(self.tmp / "trusted.json", {
            YEAR: trusted_record(self.base)})
        catalog = FakeCatalog({YEAR: (self.base, "R1")})
        counts = {}
        original = builder.sha256_file
        watched = {self.base.resolve(), self.meta.resolve()}

        def counting(path):
            resolved = Path(path).resolve()
            if resolved in watched:
                counts[resolved] = counts.get(resolved, 0) + 1
            return original(path)

        builder.sha256_file = counting
        try:
            builder.build(self.tmp / "out", self.tmp / "work", [YEAR],
                          catalog_module=catalog,
                          source_selection_manifest=manifest,
                          source_selection_manifest_sha256=sha256_file(manifest),
                          source_manifest=trusted,
                          source_manifest_sha256=sha256_file(trusted))
        finally:
            builder.sha256_file = original
        self.assertEqual(counts.get(self.base.resolve()), 1)
        self.assertEqual(counts.get(self.meta.resolve()), 2)

    def test_acceptance_receipt_schema_variants(self):
        derived = "a" * 64
        preimage = "b" * 64
        variants = [
            {"verdict": "PASS", "pins": [derived, preimage]},
            {"status": "ok", "pins": {"d": derived, "p": preimage}},
            {"status": "REAL_T1997_INDEPENDENT_ACCEPTANCE_PASS", "verdict": "PASS",
             "pins": {"d": derived, "p": preimage},
             "public_8fields": {"unchanged": True}},
            {"verdict": "PASS", "pins": {"d": derived, "p": preimage},
             "public_registrable_facts": {"protected_fields": {"unchanged": True}}},
            {"ok": True, "pins": {"d": derived, "p": preimage}},
        ]
        for index, document in enumerate(variants):
            path = write_json(self.tmp / f"var-{index}.json", document)
            builder._validate_selection_evidence(
                {"path": str(path), "sha256": sha256_file(path)},
                self.tmp, f"variant-{index}", [derived, preimage])
        bad = write_json(self.tmp / "bad.json", {
            "verdict": "PASS", "pins": {"d": derived, "p": preimage},
            "public_8fields": {"unchanged": False},
        })
        with self.assertRaisesRegex(ValueError, "unchanged 不为 true"):
            builder._validate_selection_evidence(
                {"path": str(bad), "sha256": sha256_file(bad)},
                self.tmp, "bad-flag", [derived, preimage])
        pending = write_json(self.tmp / "pending.json", {
            "status": "candidate_pending_review", "pins": [derived, preimage],
        })
        with self.assertRaises(ValueError):
            builder._validate_selection_evidence(
                {"path": str(pending), "sha256": sha256_file(pending)},
                self.tmp, "pending", [derived, preimage])
        no_pre = write_json(self.tmp / "no-pre.json", {
            "verdict": "PASS", "pins": {"d": derived},
        })
        with self.assertRaisesRegex(ValueError, "未绑定哈希"):
            builder._validate_selection_evidence(
                {"path": str(no_pre), "sha256": sha256_file(no_pre)},
                self.tmp, "no-pre", [derived, preimage])

    def test_trusted_source_manifest_schema_and_sha_pin(self):
        manifest = make_trusted_manifest(self.tmp / "trusted.json", {
            YEAR: trusted_record(self.base)})
        loaded = builder._load_trusted_source_manifest(
            manifest, expected_sha256=sha256_file(manifest))
        self.assertEqual(loaded["entries"][YEAR]["sha256"], sha256_file(self.base))
        self.assertEqual(loaded["entries"][YEAR]["sourceLabel"], "R1")
        with self.assertRaisesRegex(ValueError, "SHA-256 不匹配"):
            builder._load_trusted_source_manifest(manifest, expected_sha256="0" * 64)
        bad_cases = [
            {YEAR: trust_record_with(trusted_record(self.base), baseVersion="R2", sourceLabel="R2")},
            {YEAR: trust_record_with(trusted_record(self.base), baseVersion="R1", sourceLabel="R1+NLD")},
            {YEAR: trust_record_with(trusted_record(self.base), baseVersion="R1", sourceLabel="R9")},
            {YEAR: trust_record_with(trusted_record(self.base), license="")},
            {YEAR: trust_record_with(trusted_record(self.base), publicEligible="yes")},
        ]
        for index, records in enumerate(bad_cases):
            bad = make_trusted_manifest(self.tmp / f"bad-trusted-{index}.json", records)
            with self.assertRaises(ValueError):
                builder._load_trusted_source_manifest(bad)
        team = make_trusted_manifest(self.tmp / "team-1999.json", {
            1999: trust_record_with(trusted_record(self.base),
                                   baseVersion="full-1949-2026-macau-composed-v1",
                                   sourceLabel="full-1949-2026-macau-composed-v1")})
        team_loaded = builder._load_trusted_source_manifest(team)
        self.assertEqual(team_loaded["entries"][1999]["sourceLabel"],
                         "full-1949-2026-macau-composed-v1")
        with self.assertRaisesRegex(ValueError, "legacy 年度 builder|r11"):
            builder._resolve_effective_detail(
                1999, FakeCatalog({1999: (self.base, "R1")}),
                trusted_sources=team_loaded)

    def test_trusted_source_ignores_path_priority_and_nld_manifest_presence(self):
        year = 2012
        base = self.tmp / f"T{year}.base.gpkg"
        meta = self.tmp / f"T{year}.meta.gpkg"
        make_year_gpkg(base, year, remark="base")
        make_year_gpkg(meta, year, remark="internal-only-change")
        trusted_path = make_trusted_manifest(self.tmp / "trusted-2012.json", {
            year: trusted_record(base)})
        selection_path = make_manifest(self.tmp / "selection-2012.json", [
            make_entry(base, meta, year=year)])
        trusted = builder._load_trusted_source_manifest(trusted_path)
        selection = builder._load_source_selection(selection_path)
        island_dir = self.tmp / "island-2012"
        island_dir.mkdir()
        write_json(island_dir / f"{year}.json", {"year": year, "status": "approved"})
        catalog = FakeCatalog({year: (base, "R1")}, island_dir=island_dir,
                              fail_if_loaded=True)
        resolved = builder._resolve_effective_detail(
            year, catalog, selection, trusted_sources=trusted)
        self.assertEqual(resolved, (meta, "R1", "R1"))
        self.assertFalse(catalog.island_loaded)
        report = builder.preflight_source_selection(
            [year], catalog_module=catalog,
            source_manifest=self.tmp / "trusted-2012.json",
            source_manifest_sha256=sha256_file(self.tmp / "trusted-2012.json"),
            source_selection_manifest=self.tmp / "selection-2012.json",
            source_selection_manifest_sha256=sha256_file(self.tmp / "selection-2012.json"))
        self.assertTrue(report["ok"], report)
        item = report["years"][0]
        self.assertTrue(item["path_priority_differs_from_trusted"])
        self.assertEqual(item["catalog_path_priority"]["expected_label_if_overlay_loaded"],
                         "R1+NLD")
        self.assertEqual(item["effective_source"]["sourceLabel"], "R1")
        self.assertEqual(item["effective_source"]["origin"],
                         "trusted-source-manifest+metadata-selection")
        result = builder.build(
            self.tmp / "out-2012", self.tmp / "work-2012", [year],
            catalog_module=catalog, source_selection_manifest=selection_path,
            source_selection_manifest_sha256=sha256_file(selection_path),
            source_manifest=trusted_path, source_manifest_sha256=sha256_file(trusted_path))
        self.assertEqual(result["built"], [year])
        self.assertFalse(catalog.island_loaded)
        receipt = json.loads(
            (self.tmp / "work-2012" / "receipts" / f"{year}.receipt.json")
            .read_text("utf-8"))
        self.assertEqual(receipt["source_sha256"], sha256_file(meta))
        self.assertEqual(receipt["source"], "R1")

    def test_trusted_r2_mismatch_is_explicit_and_r2_selection_passes(self):
        year = 1998
        r1_base = self.tmp / f"T{year}.r1.gpkg"
        r1_meta = self.tmp / f"T{year}.r1.meta.gpkg"
        r2_base = self.tmp / f"T{year}.r2.gpkg"
        r2_meta = self.tmp / f"T{year}.r2.meta.gpkg"
        make_year_gpkg(r1_base, year, remark="r1-base")
        make_year_gpkg(r1_meta, year, remark="r1-meta")
        make_year_gpkg(r2_base, year, remark="r2-base")
        make_year_gpkg(r2_meta, year, remark="r2-meta")
        trusted_path = make_trusted_manifest(self.tmp / "trusted-1998.json", {
            year: trusted_record(r2_base, "R2", "R2")})
        trusted = builder._load_trusted_source_manifest(trusted_path)
        selection_r1_path = make_manifest(self.tmp / "selection-r1-1998.json", [
            make_entry(r1_base, r1_meta, year=year, source_version="R1")])
        catalog = FakeCatalog({year: (r1_base, "R1")})
        with self.assertRaisesRegex(ValueError, "R2|真实选源|不一致"):
            builder._resolve_effective_detail(
                year, catalog, builder._load_source_selection(selection_r1_path),
                trusted_sources=trusted)
        report = builder.preflight_source_selection(
            [year], catalog_module=catalog, source_manifest=trusted_path,
            source_manifest_sha256=sha256_file(trusted_path),
            source_selection_manifest=selection_r1_path,
            source_selection_manifest_sha256=sha256_file(selection_r1_path))
        self.assertFalse(report["ok"])
        item = report["years"][0]
        self.assertEqual(item["status"], "blocked")
        self.assertFalse(item["selection"]["matches_trusted_version"])
        self.assertTrue(item["path_priority_differs_from_trusted"])
        self.assertIn("R2", item["error"])
        selection_r2_path = make_manifest(self.tmp / "selection-r2-1998.json", [
            make_entry(r2_base, r2_meta, year=year, source_version="R2")])
        self.assertEqual(
            builder._resolve_effective_detail(
                year, FakeCatalog({year: (r2_base, "R2")}),
                builder._load_source_selection(selection_r2_path),
                trusted_sources=trusted),
            (r2_meta, "R2", "R2"))
        good_report = builder.preflight_source_selection(
            [year], catalog_module=FakeCatalog({year: (r2_base, "R2")}),
            source_manifest=trusted_path,
            source_manifest_sha256=sha256_file(trusted_path),
            source_selection_manifest=selection_r2_path,
            source_selection_manifest_sha256=sha256_file(selection_r2_path))
        self.assertTrue(good_report["ok"], good_report)

    def test_trusted_manifest_missing_year_does_not_fallback(self):
        trusted = builder._load_trusted_source_manifest(
            make_trusted_manifest(self.tmp / "trusted-2006-only.json", {
                YEAR: trusted_record(self.base)}))
        with self.assertRaisesRegex(ValueError, "缺少逐年 source pin|拒绝回退"):
            builder._resolve_effective_detail(
                2007, FakeCatalog({2007: (self.base, "R1")}),
                trusted_sources=trusted)

    def test_effective_clean_source_binding_generated_and_stitch_rejects_tamper(self):
        admission_path = write_json(self.tmp / "admission.json", {
            "candidateOnly": True, "year": YEAR})
        entry = make_entry(self.base, self.meta)
        entry["admission"] = {"path": str(admission_path),
                              "sha256": sha256_file(admission_path)}
        manifest = make_manifest(self.tmp / "selection-bind.json", [entry])
        trusted = make_trusted_manifest(self.tmp / "trusted-bind.json", {
            YEAR: trusted_record(self.base)})
        builder.build(
            self.tmp / "out-bind", self.tmp / "work-bind", [YEAR],
            catalog_module=FakeCatalog({YEAR: (self.base, "R1")}),
            source_selection_manifest=manifest,
            source_selection_manifest_sha256=sha256_file(manifest),
            source_manifest=trusted, source_manifest_sha256=sha256_file(trusted))
        effective = json.loads(
            (self.tmp / "work-bind" / "effective-clean-source-manifest.json")
            .read_text("utf-8"))
        record = effective["years"][str(YEAR)]
        self.assertEqual(record["selectionBinding"]["admission"]["sha256"],
                         sha256_file(admission_path))
        normalized = year_builder._normalize_source_record(YEAR, record)
        self.assertEqual(normalized["selectionBinding"]["rawPreimage"]["sha256"],
                         self.base_sha)
        self.assertIn("selectionBinding", normalized)
        # Old clean-source record without selection markers remains unchanged.
        old_record = {
            "path": str(self.base), "bytes": self.base.stat().st_size,
            "sha256": self.base_sha, "baseVersion": "R1", "sourceLabel": "R1",
            "license": "synthetic-fixture-only", "publicEligible": False,
        }
        old_normalized = year_builder._normalize_source_record(YEAR, old_record)
        self.assertNotIn("selectionBinding", old_normalized)
        self.assertNotIn("bindingRequired", old_normalized)
        tamper_cases = []
        missing_binding = dict(record)
        missing_binding["selectionBinding"] = None
        tamper_cases.append(missing_binding)
        missing_binding_flag = dict(record)
        missing_binding_flag.pop("selectionBinding")
        tamper_cases.append(missing_binding_flag)
        wrong_effective = json.loads(json.dumps(record))
        wrong_effective["selectionBinding"]["effectiveSource"]["sha256"] = "0" * 64
        tamper_cases.append(wrong_effective)
        raw_equals_eff = json.loads(json.dumps(record))
        raw_equals_eff["selectionBinding"]["rawPreimage"] = {
            "path": record["path"], "bytes": record["bytes"],
            "sha256": record["sha256"], "baseVersion": "R1", "sourceLabel": "R1"}
        tamper_cases.append(raw_equals_eff)
        wrong_sel_sha = json.loads(json.dumps(record))
        wrong_sel_sha["selectionSha256"] = "0" * 64
        tamper_cases.append(wrong_sel_sha)
        missing_approval = json.loads(json.dumps(record))
        missing_approval["selectionBinding"]["approval"].pop("independentAcceptance")
        tamper_cases.append(missing_approval)
        for bad in tamper_cases:
            with self.assertRaises(year_builder.Refusal):
                year_builder._normalize_source_record(YEAR, bad)

    def test_cli_ordinary_serial_success_new_selection_two_years(self):
        script, map_path = self._make_cli_tree()
        map_doc = {}
        entries = []
        trusted_records = {}
        years = (2006, 2007)
        for year in years:
            d = self.tmp / f"cli-fixture-{year}"
            d.mkdir(parents=True, exist_ok=True)
            base = d / f"T{year}.base.gpkg"
            meta = d / f"T{year}.meta.gpkg"
            make_year_gpkg(base, year, remark="base")
            make_year_gpkg(meta, year, remark="internal-only-change")
            map_doc[str(year)] = {"path": str(base), "version": "R1"}
            entries.append(make_entry(base, meta, year=year))
            trusted_records[year] = trusted_record(base)
        write_json(map_path, map_doc)
        trusted = make_trusted_manifest(self.tmp / "cli-trusted.json", trusted_records)
        selection = make_manifest(self.tmp / "cli-selection.json", entries)
        out = self.tmp / "cli-out"
        work = self.tmp / "cli-work"
        for year in years:
            proc = self._run_cli(script, map_path, [
                "--years", year, "--output", out, "--work-dir", work,
                "--source-manifest", trusted,
                "--source-manifest-sha256", sha256_file(trusted),
                "--source-selection-manifest", selection,
                "--source-selection-manifest-sha256", sha256_file(selection)])
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        index = json.loads((out / "index.json").read_text("utf-8"))
        self.assertEqual([x["year"] for x in index["years"]], list(years))
        effective = json.loads(
            (work / "effective-clean-source-manifest.json").read_text("utf-8"))
        self.assertEqual(sorted(int(y) for y in effective["years"]), list(years))

    def test_cli_ordinary_serial_success_legacy_no_manifest(self):
        script, map_path = self._make_cli_tree()
        map_doc = {}
        years = (2006, 2007)
        for year in years:
            d = self.tmp / f"legacy-cli-{year}"
            d.mkdir(parents=True, exist_ok=True)
            base = d / f"T{year}.base.gpkg"
            make_year_gpkg(base, year, remark="base")
            map_doc[str(year)] = {"path": str(base), "version": "R1"}
        write_json(map_path, map_doc)
        out = self.tmp / "legacy-out"
        work = self.tmp / "legacy-work"
        for year in years:
            proc = self._run_cli(script, map_path, [
                "--years", year, "--output", out, "--work-dir", work])
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        index = json.loads((out / "index.json").read_text("utf-8"))
        self.assertEqual([x["year"] for x in index["years"]], list(years))
        self.assertFalse((work / "effective-clean-source-manifest.json").exists())

    def test_cli_zero_write_missing_later_year_or_missing_pins(self):
        script, map_path = self._make_cli_tree()
        map_doc = {}
        entries = []
        years = (2006, 2007)
        for year in years:
            d = self.tmp / f"zero-fixture-{year}"
            d.mkdir(parents=True, exist_ok=True)
            base = d / f"T{year}.base.gpkg"
            meta = d / f"T{year}.meta.gpkg"
            make_year_gpkg(base, year, remark="base")
            make_year_gpkg(meta, year, remark="internal-only-change")
            map_doc[str(year)] = {"path": str(base), "version": "R1"}
            entries.append(make_entry(base, meta, year=year))
        write_json(map_path, map_doc)
        trusted_partial = make_trusted_manifest(self.tmp / "zero-trusted-2006.json", {
            2006: trusted_record(Path(entries[0]["preimage_path"]))})
        trusted_both = make_trusted_manifest(self.tmp / "zero-trusted-both.json", {
            e["year"]: trusted_record(Path(e["preimage_path"])) for e in entries})
        selection = make_manifest(self.tmp / "zero-selection.json", entries)
        scenarios = [
            ("missing_later_year_root", [
                "--years", "2006", "2007",
                "--source-manifest", trusted_partial,
                "--source-manifest-sha256", sha256_file(trusted_partial),
                "--source-selection-manifest", selection,
                "--source-selection-manifest-sha256", sha256_file(selection)]),
            ("missing_source_sha", [
                "--years", "2006",
                "--source-manifest", trusted_both,
                "--source-selection-manifest", selection,
                "--source-selection-manifest-sha256", sha256_file(selection)]),
            ("missing_selection_sha", [
                "--years", "2006",
                "--source-manifest", trusted_both,
                "--source-manifest-sha256", sha256_file(trusted_both),
                "--source-selection-manifest", selection]),
            ("missing_source_manifest", [
                "--years", "2006",
                "--source-selection-manifest", selection,
                "--source-selection-manifest-sha256", sha256_file(selection)]),
        ]
        for label, args in scenarios:
            out = self.tmp / f"zero-out-{label}"
            work = self.tmp / f"zero-work-{label}"
            proc = self._run_cli(script, map_path,
                                 args + ["--output", out, "--work-dir", work])
            self.assertNotEqual(proc.returncode, 0, label + proc.stdout)
            self.assertFalse(out.exists(), f"{label}: output must not be created")
            self.assertFalse(work.exists(), f"{label}: work must not be created")

    def test_stitch_cli_selection_pin_probes_zero_write(self):
        license_text = "synthetic-contract-probe-license-not-for-release"
        record = trusted_record(self.base)
        record["license"] = license_text
        record["publicEligible"] = True
        selection_entry = make_entry(self.base, self.meta)
        selection_path = make_manifest(self.tmp / "stitch-selection.json", [selection_entry])
        trusted_path = make_trusted_manifest(self.tmp / "stitch-trusted.json", {
            YEAR: record})
        work_path = self.tmp / "stitch-builder-work"
        builder.build(
            self.tmp / "stitch-builder-out", work_path, [YEAR],
            catalog_module=FakeCatalog({YEAR: (self.base, "R1")}),
            source_selection_manifest=selection_path,
            source_selection_manifest_sha256=sha256_file(selection_path),
            source_manifest=trusted_path,
            source_manifest_sha256=sha256_file(trusted_path))
        effective_path = work_path / "effective-clean-source-manifest.json"
        effective_doc = json.loads(effective_path.read_text("utf-8"))
        effective_record = effective_doc["years"][str(YEAR)]
        fixture = self._make_stitch_export(self.tmp / "stitch-export", YEAR, effective_record)
        common = [
            "stitch", "--year", YEAR,
            "--derived-root", fixture["derivedRoot"],
            "--whole-root", fixture["wholeRoot"],
            "--shared-root", fixture["sharedRoot"],
            "--receipt", self.tmp / "stitch-receipt.json",
        ]

        # 1) Formal selection mode with external raw manifest pin and selection pin succeeds.
        bound_out = self.tmp / "stitch-out-bound"
        proc = self._run_stitch_cli(
            common + ["--source-manifest", effective_path,
                      "--selection-mode",
                      "--source-manifest-sha256", sha256_file(effective_path),
                      "--selection-manifest-sha256", sha256_file(selection_path),
                      "--output", bound_out])
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertTrue((bound_out / "index.json").is_file())

        # 2) Old clean-source record without selection markers still passes.
        old_record = {key: effective_record[key] for key in (
            "path", "bytes", "sha256", "baseVersion", "sourceLabel",
            "license", "publicEligible")}
        old_manifest = write_json(self.tmp / "stitch-old.json",
                                  {"schemaVersion": 1, "years": {str(YEAR): old_record}})
        old_out = self.tmp / "stitch-out-old"
        proc = self._run_stitch_cli(
            common + ["--source-manifest", old_manifest, "--output", old_out])
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertTrue((old_out / "index.json").is_file())

        def assert_stitch_rejected(label, manifest_doc, extra_args=None):
            manifest = write_json(self.tmp / f"stitch-bad-{label}.json", manifest_doc)
            out = self.tmp / f"stitch-out-{label}"
            receipt = self.tmp / f"stitch-receipt-{label}.json"
            args = [
                "stitch", "--year", YEAR,
                "--derived-root", fixture["derivedRoot"],
                "--whole-root", fixture["wholeRoot"],
                "--shared-root", fixture["sharedRoot"],
                "--source-manifest", manifest,
                "--receipt", receipt,
                "--output", out,
            ]
            if extra_args is not None:
                args += extra_args(manifest)
            proc = self._run_stitch_cli(args)
            self.assertNotEqual(proc.returncode, 0, label + proc.stdout + proc.stderr)
            self.assertFalse(out.exists(), f"{label}: output must not be created")
            self.assertFalse(receipt.exists(), f"{label}: receipt must not be created")

        # 3) Selection manifest markers clearly present but no selection-mode/pins -> reject zero write.
        assert_stitch_rejected("selection-no-flags", effective_doc)

        # 4) All three binding markers removed while top-level selection state remains -> reject
        # even when explicit selection-mode and external pins are supplied.
        markers_missing = json.loads(json.dumps(effective_doc))
        for key in ("bindingRequired", "selectionSha256", "selectionBinding"):
            markers_missing["years"][str(YEAR)].pop(key, None)
        assert_stitch_rejected(
            "three-markers-missing", markers_missing,
            lambda manifest: ["--selection-mode",
                              "--source-manifest-sha256", sha256_file(manifest),
                              "--selection-manifest-sha256", sha256_file(selection_path)])

        # 5) Top-level selection pins tampered -> reject (even with external pins supplied).
        top_tampered = json.loads(json.dumps(effective_doc))
        top_tampered["selectionManifestSha256"] = "0" * 64
        top_tampered["sourceManifestSha256"] = "1" * 64
        assert_stitch_rejected(
            "top-pins-tampered", top_tampered,
            lambda manifest: ["--selection-mode",
                              "--source-manifest-sha256", sha256_file(manifest),
                              "--selection-manifest-sha256", sha256_file(selection_path)])

        # 6) Old clean-source manifest with no markers must reject injected selection-mode/pins.
        assert_stitch_rejected(
            "old-with-selection-flags", {"schemaVersion": 1, "years": {str(YEAR): old_record}},
            lambda manifest: ["--selection-mode",
                              "--source-manifest-sha256", sha256_file(manifest),
                              "--selection-manifest-sha256", sha256_file(selection_path)])

        # 5) Nonexistent/wrong rawPreimage actual evidence -> reject (file verification).
        wrong_raw = json.loads(json.dumps(effective_doc))
        wrong_raw["years"][str(YEAR)]["selectionBinding"]["rawPreimage"] = {
            "path": str(self.tmp / "does-not-exist.raw.gpkg"),
            "bytes": 12345, "sha256": "ab" * 32,
            "baseVersion": "R1", "sourceLabel": "R1"}
        assert_stitch_rejected(
            "wrong-raw-pin", wrong_raw,
            lambda manifest: ["--selection-mode",
                              "--source-manifest-sha256", sha256_file(manifest),
                              "--selection-manifest-sha256", sha256_file(selection_path)])

        # 6) External pin mismatch / missing selection-mode pins -> reject zero write.
        assert_stitch_rejected(
            "wrong-external-pin", effective_doc,
            lambda manifest: ["--selection-mode",
                              "--source-manifest-sha256", "f" * 64,
                              "--selection-manifest-sha256", sha256_file(selection_path)])
        assert_stitch_rejected(
            "missing-external-pins", effective_doc,
            lambda manifest: ["--selection-mode"])

    def test_plan_cli_selection_pins_echo_and_zero_write(self):
        license_text = "synthetic-contract-probe-license-not-for-release"
        record = trusted_record(self.base)
        record["license"] = license_text
        record["publicEligible"] = True
        selection_path = make_manifest(self.tmp / "plan-selection.json", [
            make_entry(self.base, self.meta)])
        trusted_path = make_trusted_manifest(self.tmp / "plan-trusted.json", {
            YEAR: record})
        work_path = self.tmp / "plan-builder-work"
        builder.build(
            self.tmp / "plan-builder-out", work_path, [YEAR],
            catalog_module=FakeCatalog({YEAR: (self.base, "R1")}),
            source_selection_manifest=selection_path,
            source_selection_manifest_sha256=sha256_file(selection_path),
            source_manifest=trusted_path,
            source_manifest_sha256=sha256_file(trusted_path))
        effective_path = work_path / "effective-clean-source-manifest.json"
        selection_sha = sha256_file(selection_path)
        manifest_sha = sha256_file(effective_path)
        # Selection manifest detected without flags -> plan must reject (exit non-zero).
        proc_no_flags = self._run_year_cli([
            "plan", "--year", YEAR, "--source-manifest", effective_path])
        self.assertNotEqual(proc_no_flags.returncode, 0)
        # With externally injected pins, plan echoes those pins in canonical_stitch.
        proc = self._run_year_cli([
            "plan", "--year", YEAR, "--source-manifest", effective_path,
            "--selection-mode",
            "--source-manifest-sha256", manifest_sha,
            "--selection-manifest-sha256", selection_sha])
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        result = json.loads(proc.stdout)
        stitch_cmd = result["upstreamCommandsNotExecuted"]["canonical_stitch"]
        self.assertIn("--selection-mode", stitch_cmd)
        self.assertIn(f"--source-manifest-sha256 {manifest_sha}", stitch_cmd)
        self.assertIn(f"--selection-manifest-sha256 {selection_sha}", stitch_cmd)
        # Wrong external selection pin -> zero plan output / non-zero.
        proc_bad = self._run_year_cli([
            "plan", "--year", YEAR, "--source-manifest", effective_path,
            "--selection-mode",
            "--source-manifest-sha256", manifest_sha,
            "--selection-manifest-sha256", "f" * 64])
        self.assertNotEqual(proc_bad.returncode, 0)

    def test_cli_exposes_selection_manifest_and_sha_pin(self):
        proc = subprocess.run(
            [sys.executable, "-I", "-B",
             str(TOOLS / "build_native_annual.py"), "--help"],
            capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--source-selection-manifest", proc.stdout)
        self.assertIn("--source-selection-manifest-sha256", proc.stdout)
        self.assertIn("--source-manifest", proc.stdout)
        self.assertIn("--source-manifest-sha256", proc.stdout)
        self.assertIn("--source-preflight-only", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
