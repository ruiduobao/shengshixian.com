"""native_features.py local-gpkg response contract regression tests.

Covers the local annual-GPKG fallback mode (no immutable native root env):
  * meta 200 without/with scope query publishes the versioned contract
  * FeatureCollection 200 (normal and empty scope) carries the same contract
  * 503 error responses keep the contract fields and headers
No real GPKG/catalog data is read; loaders are replaced with synthetic
fixtures and paths are pointed at temporary directories when needed.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = Path(SERVER_DIR).parent
for _path in (SERVER_DIR, str(PROJECT_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)


def _ensure_import_paths() -> None:
    """Provide an isolated temp paths config if the checkout has none."""
    example = PROJECT_ROOT / "runtime" / "paths.example.json"
    keys = list(json.loads(example.read_text(encoding="utf-8")).keys()) if example.is_file() else []
    if keys and all(os.environ.get(key) for key in keys):
        return
    if os.environ.get("CTAMAP_PATHS_FILE") and Path(os.environ["CTAMAP_PATHS_FILE"]).is_file():
        return
    if (PROJECT_ROOT / "runtime" / "paths.json").is_file():
        return
    tmp = Path(tempfile.mkdtemp(prefix="ctamap-local-gpkg-test-"))
    paths = {}
    for key in keys:
        target = tmp / key.lower()
        target.mkdir(parents=True, exist_ok=True)
        paths[key] = str(target)
    config = tmp / "paths.json"
    config.write_text(json.dumps(paths, ensure_ascii=False), encoding="utf-8")
    os.environ["CTAMAP_PATHS_FILE"] = str(config)


_ensure_import_paths()

import native_features  # noqa: E402


class _FakeHandler:
    def __init__(self, command: str = "GET", host: str = "127.0.0.1"):
        self.command = command
        self.client_address = (host, 54321)
        self.status = None
        self.headers: list[tuple[str, str]] = []
        self.wfile = io.BytesIO()

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.headers.append((name, value))

    def end_headers(self):
        pass

    def header(self, name):
        lowered = name.lower()
        for key, value in self.headers:
            if key.lower() == lowered:
                return value
        return None

    def json(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))


def _feature(year=2026, level="province", code="110000"):
    return {
        "type": "Feature",
        "properties": {
            "featureId": f"local-{year}-{level}-{code}",
            "code": code,
            "name": "合成测试单元",
            "level": level,
            "provinceCode": "110000" if code != "all" else code,
            "provinceName": "合成省",
            "year": year,
            "kind": "省",
        },
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[115.0, 39.0], [117.0, 39.0], [117.0, 41.0], [115.0, 41.0], [115.0, 39.0]]],
        },
    }


def _info():
    return {"version": "R1", "fallback": 0, "reference": 0, "missingGeometry": 0}


def _overlay_ok(year, level, province, feature_id, features):
    return features, {"applied": False, "status": "none", "count": 0}


class LocalGpkgContractTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(
            os.environ,
            {
                native_features.ROOT_ENV: "",
                native_features.ROOT_PREVIEW_ENV: "",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def _request(self, path, query=None, handler=None):
        handler = handler or _FakeHandler()
        result = native_features.handle(handler, path, query or {})
        self.assertTrue(result)
        return handler

    def _assert_contract_payload(self, payload, *, requested_year=2026):
        self.assertEqual(payload.get("rootVersion"), "local-gpkg")
        self.assertEqual(payload.get("scope"), "local-gpkg")
        self.assertIs(payload.get("fullCoverage"), False)
        self.assertIs(payload.get("partial"), True)
        self.assertIs(payload.get("previewOnly"), False)
        self.assertIs(payload.get("nationwideForYear"), False)
        coverage = payload.get("coverage")
        self.assertIsInstance(coverage, dict)
        self.assertEqual(coverage.get("mode"), "local-gpkg-source")
        self.assertIs(coverage.get("complete"), False)
        self.assertIs(coverage.get("fullCoverage"), False)
        self.assertIs(coverage.get("notNationwide"), True)
        complete = coverage.get("completeScopeIds")
        self.assertIsInstance(complete, list)
        # Province-level nationwide scope is declared complete for every year;
        # fail closed if the requested year is not attested.
        self.assertIn(f"{requested_year}/province/all", complete)
        self.assertIn(f"{native_features.FIRST_YEAR}/province/all", complete)
        self.assertIn(f"{native_features.LAST_YEAR}/province/all", complete)
        self.assertEqual(
            len(complete),
            native_features.LAST_YEAR - native_features.FIRST_YEAR + 1,
        )
        # Dedicated local contract must never claim cloud full-root semantics.
        self.assertIsNot(payload.get("fullCoverage"), True)

    def _assert_contract_headers(self, handler):
        self.assertEqual(handler.header("X-CTAmap-Root-Version"), "local-gpkg")
        self.assertEqual(handler.header("X-CTAmap-Data-Scope"), "local-gpkg")
        self.assertEqual(handler.header("X-CTAmap-Full-Coverage"), "false")
        self.assertEqual(handler.header("X-CTAmap-Partial-Coverage"), "true")
        self.assertEqual(handler.header("X-CTAmap-Nationwide-For-Year"), "false")

    def test_local_gpkg_meta_200_contract_includes_complete_scope_ids(self):
        handler = self._request("/api/native-features-meta")
        self.assertEqual(handler.status, 200)
        payload = handler.json()
        self.assertIs(payload.get("ok"), True)
        self.assertEqual(payload.get("precision"), "native")
        self._assert_contract_payload(payload)
        self._assert_contract_headers(handler)

    def test_local_gpkg_meta_empty_scope_query_keeps_contract(self):
        handler = self._request(
            "/api/native-features-meta",
            {"year": "2026", "level": "province"},
        )
        self.assertEqual(handler.status, 200)
        payload = handler.json()
        self.assertIs(payload.get("ok"), True)
        self._assert_contract_payload(payload, requested_year=2026)
        self.assertEqual(
            payload.get("bboxScopes"),
            {"year": 2026, "level": "province", "state": "no-bbox", "provinces": []},
        )
        self._assert_contract_headers(handler)

    def test_local_gpkg_features_200_contract_and_province_all_complete_scope(self):
        features = [_feature()]
        with patch.multiple(
            native_features,
            _load_native=lambda *args, **kwargs: (features, _info()),
            _overlay_reviewed=_overlay_ok,
            catalogue_only_feature_ids=lambda *args, **kwargs: [],
        ):
            handler = self._request(
                "/api/native-features",
                {"year": "2026", "level": "province", "province": "all"},
            )
        self.assertEqual(handler.status, 200)
        payload = handler.json()
        self.assertEqual(payload.get("type"), "FeatureCollection")
        self.assertEqual(payload.get("precision"), "native")
        self.assertEqual(payload.get("year"), 2026)
        self.assertEqual(payload.get("level"), "province")
        self.assertEqual(payload.get("province"), "all")
        self.assertEqual(payload.get("features"), features)
        self.assertEqual(payload.get("catalogueOnlyIds"), [])
        self._assert_contract_payload(payload, requested_year=2026)
        self._assert_contract_headers(handler)

    def test_local_gpkg_empty_scope_200_keeps_contract(self):
        with patch.multiple(
            native_features,
            _load_native=lambda *args, **kwargs: ([], _info()),
            _overlay_reviewed=_overlay_ok,
            catalogue_only_feature_ids=lambda *args, **kwargs: [],
        ):
            handler = self._request(
                "/api/native-features",
                {"year": "2026", "level": "county", "province": "110000"},
            )
        self.assertEqual(handler.status, 200)
        payload = handler.json()
        self.assertEqual(payload.get("type"), "FeatureCollection")
        self.assertEqual(payload.get("precision"), "native")
        self.assertEqual(payload.get("features"), [])
        self.assertEqual(payload.get("catalogueOnlyIds"), [])
        self._assert_contract_payload(payload, requested_year=2026)
        self._assert_contract_headers(handler)

    def test_local_gpkg_503_keeps_contract(self):
        def boom(*args, **kwargs):
            raise sqlite3.OperationalError("synthetic corrupt gpkg")

        with patch.object(native_features, "_load_native", side_effect=boom):
            handler = self._request(
                "/api/native-features",
                {"year": "2026", "level": "province", "province": "all"},
            )
        self.assertEqual(handler.status, 503)
        payload = handler.json()
        self.assertEqual(payload.get("error"), "原始年度数据暂不可用")
        self.assertEqual(payload.get("code"), "unavailable")
        self.assertEqual(payload.get("precision"), "native")
        self._assert_contract_payload(payload, requested_year=2026)
        self._assert_contract_headers(handler)

    def test_local_gpkg_overlay_503_keeps_contract(self):
        def boom(*args, **kwargs):
            raise OSError("synthetic overlay failure")

        with patch.multiple(
            native_features,
            _load_native=lambda *args, **kwargs: ([_feature()], _info()),
            _overlay_reviewed=boom,
        ):
            handler = self._request(
                "/api/native-features",
                {"year": "2026", "level": "province", "province": "110000"},
            )
        self.assertEqual(handler.status, 503)
        payload = handler.json()
        self.assertEqual(payload.get("error"), "已审核修订暂不可用")
        self.assertEqual(payload.get("code"), "unavailable")
        self._assert_contract_payload(payload, requested_year=2026)
        self._assert_contract_headers(handler)

    def test_local_gpkg_missing_gpkg_404_keeps_contract(self):
        def boom(*args, **kwargs):
            raise FileNotFoundError("synthetic missing gpkg")

        with patch.object(native_features, "_load_native", side_effect=boom):
            handler = self._request(
                "/api/native-features",
                {"year": "2026", "level": "province", "province": "all"},
            )
        self.assertEqual(handler.status, 404)
        payload = handler.json()
        self.assertEqual(payload.get("error"), "未找到 2026 年的 GPKG 文件")
        self.assertEqual(payload.get("code"), "not_found")
        self._assert_contract_payload(payload, requested_year=2026)
        self._assert_contract_headers(handler)

    def test_root_public_coverage_preserves_complete_scope_ids(self):
        coverage = native_features._root_public_coverage({
            "mode": "phase",
            "complete": False,
            "fullCoverage": False,
            "notNationwide": True,
            "completeScopeIds": ["2026/province/all", "2025/province/all", "not-a-scope"],
        })
        self.assertEqual(
            coverage.get("completeScopeIds"),
            ["2026/province/all", "2025/province/all"],
        )


class RootContractPayloadTests(unittest.TestCase):
    def test_public_contract_omits_internal_pins(self):
        contract = {
            "versionId": "a" * 64,
            "scope": "native-1999-preview",
            "fullCoverage": False,
            "partial": True,
            "mode": "preview",
            "nationwideForYear": False,
            "coverage": {"mode": "native-1999-preview", "years": [1999]},
            "overlay": None,
            "baselineDependency": {"stateSha256": "b" * 64, "journalSha256": "c" * 64},
            "rootIndexSha256": "d" * 64,
            "manifestSha256": "e" * 64,
            "fullScopeRegistrySha256": "f" * 64,
        }
        payload = native_features._root_contract_payload(contract)
        self.assertEqual(payload["rootVersion"], "a" * 64)
        for key in (
            "baselineDependency",
            "rootIndexSha256",
            "manifestSha256",
            "fullScopeRegistrySha256",
        ):
            self.assertNotIn(key, payload)

    def test_empty_contract_stays_empty(self):
        self.assertEqual(native_features._root_contract_payload(None), {})


class ServerUpdateV2GateTests(unittest.TestCase):
    def test_v2_schema_is_rejected_by_default(self):
        expected = {
            "year": 2026,
            "level": "province",
            "featureId": "f1",
            "sourceTable": "T2026_province",
        }
        raw = {
            "schema": native_features.ROOT_PATCH_SCHEMA_V2,
            "sourceTable": "T2026_province",
            "year": 2026,
            "level": "province",
            "featureId": "f1",
            "baseVersion": "a" * 64,
            "sourceFid": {"base": 1, "next": 2},
            "baseFeatureSha256": "b" * 64,
            "from": {},
            "to": {},
        }
        self.assertFalse(native_features.ROOT_UPDATE_ALLOW_PATCH_V2)
        with self.assertRaises(native_features.RootContractError) as ctx:
            native_features._ru_validate_patch(raw, expected)
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(ctx.exception.code, "corrupt")

    def test_v1_patch_still_validates_without_v2(self):
        expected = {
            "year": 2026,
            "level": "province",
            "featureId": "f1",
            "sourceTable": "T2026_province",
        }
        raw = {
            "schema": native_features.ROOT_PATCH_SCHEMA,
            "sourceTable": "T2026_province",
            "year": 2026,
            "level": "province",
            "featureId": "f1",
            "sourceFid": {"base": 1, "next": None},
            "baseFeatureSha256": "b" * 64,
            "from": {"provinceCode": "110000", "bbox": [0, 0, 1, 1], "featureSha256": "b" * 64},
            "to": None,
        }
        parsed = native_features._ru_validate_patch(raw, expected)
        self.assertEqual(parsed["schema"], native_features.ROOT_PATCH_SCHEMA)
        self.assertIsNone(parsed["to"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
