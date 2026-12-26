#!/usr/bin/env python3
"""Portable backend counterexample tests for full-preview whole listing.

Run from anywhere:
    python -B qa/test_whole_listing_fallback.py

The test uses only stdlib + temporary fixtures and relative discovery of the
backend module (sibling catalog.py or ../postimage/web-next/server/catalog.py).
No local absolute paths and no network access; do not run against production.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
YEAR = 1999
LAYER_CODES = ("province", "prefecture", "county", "maritime")
FORMATS = ("gpkg", "shp", "kml", "geojson")
ADMIN_MATERIAL = "admin-layer-v1-test-fixture"
MARITIME_MATERIAL = "maritime-v1-df79084baadc"


def find_server_dir() -> Path:
    candidates = [
        HERE,
        HERE.parent,
        HERE.parent / "postimage" / "web-next" / "server",
        HERE.parent / "web-next" / "server",
        HERE.parent / "server",
        HERE.parent.parent / "web-next" / "server",
    ]
    for candidate in candidates:
        if (candidate / "catalog.py").is_file():
            return candidate
    raise RuntimeError("cannot locate catalog.py relative to test file")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ext(fmt: str) -> str:
    return "gpkg" if fmt == "gpkg" else f"{fmt}.zip"


def write_file(path: Path, data: bytes) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {"bytes": len(data), "sha256": sha(data)}


def canonical_digest(entries: dict) -> str:
    canonical = {}
    for code in sorted(LAYER_CODES):
        entry = entries[code]
        canonical[code] = {
            "objects": {
                fmt: {
                    "key": entry["objects"][fmt]["key"],
                    "bytes": entry["objects"][fmt]["bytes"],
                    "sha256": entry["objects"][fmt]["sha256"],
                }
                for fmt in FORMATS
            },
            "sourceSha256": entry["sourceSha256"],
            "sourceVersion": entry.get("sourceVersion"),
            "materialVersion": entry["materialVersion"],
        }
    payload = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha(payload)


def build_fixture(tmp: Path):
    objects = tmp / "objects"
    entries = {}
    for code in LAYER_CODES:
        material = MARITIME_MATERIAL if code == "maritime" else ADMIN_MATERIAL
        objects_map = {}
        for fmt in FORMATS:
            if code == "maritime":
                key = f"layers/maritime/{material}/{fmt}/maritime.{ext(fmt)}"
            else:
                key = f"layers/{code}/{YEAR}/{fmt}/T{YEAR}.{ext(fmt)}"
            data = f"fixture:{code}:{fmt}:layer".encode("utf-8")
            meta = write_file(objects / key, data)
            objects_map[fmt] = {"key": key, **meta}
        entry = {
            "objects": objects_map,
            "sourceSha256": sha(f"fixture:{code}:source".encode("utf-8")),
            "materialVersion": material,
        }
        if code == "maritime":
            entry.update({
                "shared": True,
                "historicalUse": False,
                "temporal": "shared-modern-reference",
                "geometryType": "LineString",
            })
        else:
            entry.update({
                "sourceVersion": "R1",
                "shared": False,
                "historicalUse": False,
                "temporal": "annual-snapshot",
                "geometryType": "MultiPolygon",
            })
        entries[code] = entry

    whole_formats = {}
    for fmt in FORMATS:
        key = f"whole/{YEAR}/{fmt}/T{YEAR}.{ext(fmt)}"
        data = f"fixture:whole:{fmt}".encode("utf-8")
        meta = write_file(objects / key, data)
        whole_formats[fmt] = {"key": key, **meta}

    manifest = {
        "schemaVersion": 2,
        "version": "layer-native-v1",
        "years": {
            str(YEAR): {
                "layers": entries,
                "whole": {
                    "version": "layer-native-v1",
                    "layers": list(LAYER_CODES),
                    "indexSha256": canonical_digest(entries),
                    "formats": whole_formats,
                },
            }
        },
    }
    manifest_path = tmp / "layers-manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    return objects, manifest_path, manifest


def identity_of_handle(path: Path) -> dict:
    with path.open("rb") as handle:
        st = os.fstat(handle.fileno())
    return {
        "dev": int(st.st_dev),
        "ino": int(st.st_ino),
        "size": int(st.st_size),
        "mtime_ns": int(st.st_mtime_ns),
        "ctime_ns": int(st.st_ctime_ns),
    }


class WholeListingFallbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server_dir = find_server_dir()
        cls.orig_env = {}
        cls.tmp_root = Path(tempfile.mkdtemp(prefix="whole-listing-r2-"))
        env = {
            "CTAMAP_CATALOG": str(cls.tmp_root / "unused-catalog.sqlite"),
            "CTAMAP_R1_GPKG_DIR": str(cls.tmp_root / "empty"),
            "CTAMAP_R2_GPKG_DIR": str(cls.tmp_root / "empty"),
            "CTAMAP_GRADED_DIR": str(cls.tmp_root / "empty"),
            "CTAMAP_ISLAND_DIR": str(cls.tmp_root / "empty"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for key, value in env.items():
            cls.orig_env[key] = os.environ.get(key)
            os.environ[key] = value
        sys.path.insert(0, str(cls.server_dir))
        cls.catalog = importlib.import_module("catalog")

    @classmethod
    def tearDownClass(cls):
        sys.path.remove(str(cls.server_dir)) if str(cls.server_dir) in sys.path else None
        for key, value in cls.orig_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(cls.tmp_root, ignore_errors=True)

    def setUp(self):
        self.case_dir = Path(tempfile.mkdtemp(prefix="case-", dir=str(self.tmp_root)))
        self.objects, self.manifest_path, self.manifest = build_fixture(self.case_dir)
        self.catalog.LAYERS_MANIFEST_PATH = str(self.manifest_path)
        self.catalog.LAYERS_OBJECTS_ROOT = str(self.objects)
        self.catalog.LAYERS_VERIFICATION_RECORD_PATH = ""
        self._reset_caches()

    def _reset_caches(self):
        self.catalog._PREVIEW_HASH_CACHE.clear()
        self.catalog._VERIFICATION_RECORD_CACHE["stamp"] = None
        self.catalog._VERIFICATION_RECORD_CACHE["data"] = None

    def _count_hashes(self):
        original = self.catalog._hash_stream_sha256
        calls = []

        def wrapped(handle):
            calls.append(1)
            return original(handle)

        self.catalog._hash_stream_sha256 = wrapped
        self.addCleanup(lambda: setattr(self.catalog, "_hash_stream_sha256", original))
        return calls

    def test_unconfigured_record_hashes_once_and_lists_all_four_formats(self):
        check_catalog = self.catalog
        self.assertFalse(str(check_catalog.LAYERS_VERIFICATION_RECORD_PATH or "").strip())
        calls = self._count_hashes()
        whole = check_catalog._whole_public_entry(YEAR)
        self.assertIsNotNone(whole, "valid v2 manifest without record env must not hide the whole year")
        self.assertEqual(sorted(whole["formats"].keys()), sorted(FORMATS))
        self.assertEqual(len(calls), len(FORMATS), "cold listing verifies each whole object once")
        self.assertEqual(whole["indexSha256"], self.manifest["years"][str(YEAR)]["whole"]["indexSha256"])
        second = check_catalog._whole_public_entry(YEAR)
        self.assertIsNotNone(second)
        self.assertEqual(sorted(second["formats"].keys()), sorted(FORMATS))
        self.assertEqual(len(calls), len(FORMATS), "warm cache must not re-hash")

    def test_configured_record_missing_proof_hides_without_hashing(self):
        record = {
            "schemaVersion": 2,
            "kind": "ctamap-layer-object-verification-record",
            "objects": {},
        }
        record_path = self.case_dir / "verification-record.json"
        record_path.write_text(json.dumps(record), encoding="utf-8")
        self.catalog.LAYERS_VERIFICATION_RECORD_PATH = str(record_path)
        self._reset_caches()
        calls = self._count_hashes()
        hidden = self.catalog._whole_public_entry(YEAR)
        self.assertIsNone(hidden, "configured record without proof must keep whole hidden")
        self.assertEqual(len(calls), 0, "configured record listing must not hash the whole library")

        # Register only gpkg; only gpkg is listed, still without hashing others.
        whole_meta = self.manifest["years"][str(YEAR)]["whole"]["formats"]["gpkg"]
        gpkg_path = self.objects / whole_meta["key"]
        record["objects"][whole_meta["key"]] = {
            "bytes": whole_meta["bytes"],
            "sha256": whole_meta["sha256"],
            "identity": identity_of_handle(gpkg_path),
            "verification": "same-fd-full-byte-sha256",
        }
        record_path.write_text(json.dumps(record), encoding="utf-8")
        self._reset_caches()
        partial = self.catalog._whole_public_entry(YEAR)
        self.assertIsNotNone(partial)
        self.assertEqual(sorted(partial["formats"].keys()), ["gpkg"])
        self.assertEqual(len(calls), 0, "registered proof must not hash unproven formats")

    def test_bad_size_and_same_size_replacement_rejected(self):
        whole_meta = dict(self.manifest["years"][str(YEAR)]["whole"]["formats"])
        # same-size replacement under unconfigured record -> real hash mismatch
        target_key = whole_meta["shp"]["key"]
        target = self.objects / target_key
        original = target.read_bytes()
        tampered = original[:-1] + bytes([original[-1] ^ 0xFF])
        self.assertEqual(len(tampered), len(original))
        target.write_bytes(tampered)
        self._reset_caches()
        with self.assertRaises(ValueError):
            self.catalog._whole_public_entry(YEAR)
        target.write_bytes(original)
        self._reset_caches()

        # bad size replacement -> size lock rejects
        target.write_bytes(original + b"X")
        with self.assertRaises(ValueError):
            self.catalog._whole_public_entry(YEAR)
        target.write_bytes(original)
        self._reset_caches()

        # configured record with gpkg proof: same-size replacement hides item,
        # and direct real download handle verification rejects the tampered bytes.
        record_path = self.case_dir / "verification-record.json"
        gpkg_key = whole_meta["gpkg"]["key"]
        gpkg_path = self.objects / gpkg_key
        record = {
            "schemaVersion": 2,
            "kind": "ctamap-layer-object-verification-record",
            "objects": {
                gpkg_key: {
                    "bytes": whole_meta["gpkg"]["bytes"],
                    "sha256": whole_meta["gpkg"]["sha256"],
                    "identity": identity_of_handle(gpkg_path),
                    "verification": "same-fd-full-byte-sha256",
                }
            },
        }
        record_path.write_text(json.dumps(record), encoding="utf-8")
        self.catalog.LAYERS_VERIFICATION_RECORD_PATH = str(record_path)
        self._reset_caches()
        original_gpkg = gpkg_path.read_bytes()
        tampered_gpkg = original_gpkg[:-1] + bytes([original_gpkg[-1] ^ 0xFF])
        gpkg_path.write_bytes(tampered_gpkg)
        self._reset_caches()
        self.assertIsNone(self.catalog._whole_public_entry(YEAR))
        with self.assertRaises(ValueError):
            with gpkg_path.open("rb") as handle:
                self.catalog._verify_preview_handle(
                    handle, gpkg_path, whole_meta["gpkg"]["sha256"],
                    whole_meta["gpkg"]["bytes"], registry_key=gpkg_key,
                )
        gpkg_path.write_bytes(original_gpkg)
        self._reset_caches()


if __name__ == "__main__":
    unittest.main(verbosity=2)
