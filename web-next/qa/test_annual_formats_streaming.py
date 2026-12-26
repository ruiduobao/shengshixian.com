#!/usr/bin/env python3
"""Small regression tests for the layer/feature streaming annual converter.

Run: python -B -X utf8 -m pytest -q qa/test_annual_formats_streaming.py

The fixture is a tiny synthetic three-layer GPKG written in a temporary
directory; no real data, service, network or project tree is touched.
"""
from __future__ import annotations

import hashlib
import io
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import geopandas as gpd
import pandas as pd
from shapely.geometry import box

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))
if str(ROOT / "qa") not in sys.path:
    sys.path.insert(0, str(ROOT / "qa"))

import annual_formats as annual  # noqa: E402
import check_annual_formats as checker  # noqa: E402

YEAR = 2006


def sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha_file(path: Path) -> str:
    return sha_bytes(Path(path).read_bytes())


def make_fixture(path: Path, *, bad_year: bool = False) -> Path:
    """Write a tiny three-layer public-style GPKG with special text and one NULL geometry."""
    path = Path(path)
    rows = {
        "province": [
            {"featureId": "syn-prov-1", "code": "110000", "name": "合成<省>&\"甲\"",
             "level": "province", "provinceCode": "110000", "provinceName": "合成省",
             "year": YEAR, "kind": "省", "internal": "never", "geometry": box(110, 30, 111, 31)},
            {"featureId": "syn-prov-2", "code": "120000", "name": "合成省乙",
             "level": "province", "provinceCode": "120000", "provinceName": "合成省乙",
             "year": YEAR, "kind": "直辖市", "internal": "never", "geometry": box(111, 30, 112, 31)},
        ],
        "prefecture": [
            {"featureId": "syn-pref-1", "code": "110100", "name": "合成市",
             "level": "prefecture", "provinceCode": "110000", "provinceName": "合成省",
             "year": YEAR, "kind": "地级市", "internal": "never", "geometry": box(110, 30, 110.5, 30.5)},
        ],
        "county": [
            {"featureId": "syn-county-1", "code": "110101", "name": "合成县",
             "level": "county", "provinceCode": "110000", "provinceName": "合成省",
             "year": YEAR, "kind": "县", "internal": "never", "geometry": box(110.1, 30.1, 110.3, 30.3)},
            {"featureId": "syn-county-2", "code": "", "name": "缺几何县",
             "level": "county", "provinceCode": "110000", "provinceName": "合成省",
             "year": YEAR, "kind": "县", "internal": "never", "geometry": None},
        ],
    }
    if bad_year:
        rows["county"][0]["year"] = YEAR - 1
    for level, records in rows.items():
        frame = gpd.GeoDataFrame(pd.DataFrame(records), geometry="geometry", crs="EPSG:4326")
        frame.to_file(path, layer=f"T{YEAR}_{level}", driver="GPKG",
                      mode="w" if level == "province" else "a")
    return path


def legacy_zip_bytes(source: Path, fmt: str, staging: Path) -> bytes:
    """Reproduce the pre-change in-memory assembly using retained legacy helpers."""
    layers = {level: annual._read_layer(source, YEAR, level) for level in annual.LEVELS}
    entries = annual._zip_entries(YEAR, fmt, layers, staging)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for name, payload in entries:
            info = zipfile.ZipInfo(name, date_time=annual._ZIP_EPOCH)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, payload)
    return buffer.getvalue()


class AnnualFormatsStreamingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="annual-stream-", ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.source = make_fixture(self.root / "T2006.gpkg")
        self.source_sha = sha_file(self.source)

    def test_all_formats_byte_identical_to_legacy_zip_builder(self):
        for fmt in annual.FORMATS:
            with self.subTest(fmt=fmt):
                target = self.root / "out" / f"{fmt}.zip"
                with tempfile.TemporaryDirectory(prefix=f"legacy-{fmt}-") as staging:
                    expected = legacy_zip_bytes(self.source, fmt, Path(staging))
                annual.build_archive(self.source, YEAR, fmt, target)
                actual = target.read_bytes()
                self.assertEqual(actual, expected, f"{fmt}: ZIP bytes differ from legacy builder")
                self.assertEqual(sha_file(self.source), self.source_sha)
                names = zipfile.ZipFile(io.BytesIO(actual)).namelist()
                self.assertEqual(names[0], "README.txt")
                if fmt == "shp":
                    self.assertEqual(names[-1], f"CTAmap_{YEAR}_county.cpg")
                else:
                    self.assertEqual(names[-1], f"CTAmap_{YEAR}_county.{fmt}")
                if fmt != "shp":
                    self.assertIn(f"CTAmap_{YEAR}_county_缺失几何清单.txt", names)
                    self.assertLess(
                        names.index(f"CTAmap_{YEAR}_county_缺失几何清单.txt"),
                        names.index(f"CTAmap_{YEAR}_county.{fmt}"),
                    )

    def test_geo_and_kml_use_streaming_chunks_not_legacy_full_materializers(self):
        def forbidden(*args, **kwargs):
            raise AssertionError("full-materializer must not be called")

        with mock.patch.object(annual, "_geojson_bytes", side_effect=forbidden), \
                mock.patch.object(annual, "_kml_bytes", side_effect=forbidden), \
                mock.patch.object(annual, "_zip_entries", side_effect=forbidden):
            for fmt in ("geojson", "kml"):
                target = self.root / f"stream-{fmt}.zip"
                annual.build_archive(self.source, YEAR, fmt, target)
                self.assertTrue(zipfile.is_zipfile(target))

    def test_generated_zips_pass_existing_contract_checker(self):
        counts = checker.source_counts(self.source, YEAR)
        expected = {level: checker.baseline(self.source, YEAR, level) for level in checker.LEVELS}
        for fmt in annual.FORMATS:
            target = self.root / f"checked-{fmt}.zip"
            annual.build_archive(self.source, YEAR, fmt, target)
            checker.check_zip(target, fmt, expected, counts, YEAR)

    def test_failure_mid_stream_preserves_old_target_source_and_cleanup(self):
        target = self.root / "keep.zip"
        target.write_bytes(b"old-target-sentinel")
        with mock.patch.object(annual, "_geojson_geometry", side_effect=RuntimeError("injected-mid-stream")):
            with self.assertRaisesRegex(RuntimeError, "injected-mid-stream"):
                annual.build_archive(self.source, YEAR, "geojson", target)
        self.assertEqual(target.read_bytes(), b"old-target-sentinel")
        self.assertFalse(target.with_name(target.name + ".part").exists())
        self.assertEqual(list(self.root.glob("ctamap-2006-geojson-*")), [])
        self.assertEqual(sha_file(self.source), self.source_sha)

    def test_validation_failure_preserves_old_target_and_cleans_part(self):
        target = self.root / "keep-invalid.zip"
        target.write_bytes(b"old-target-sentinel")
        with tempfile.TemporaryDirectory(prefix="bad-src-") as td:
            bad = make_fixture(Path(td) / "T2006.gpkg", bad_year=True)
            bad_sha = sha_file(bad)
            with self.assertRaisesRegex(ValueError, "year"):
                annual.build_archive(bad, YEAR, "kml", target)
            self.assertEqual(sha_file(bad), bad_sha)
        self.assertEqual(target.read_bytes(), b"old-target-sentinel")
        self.assertFalse(target.with_name(target.name + ".part").exists())
        self.assertEqual(list(self.root.glob("ctamap-2006-kml-*")), [])
        self.assertEqual(sha_file(self.source), self.source_sha)


if __name__ == "__main__":
    unittest.main(verbosity=2)
