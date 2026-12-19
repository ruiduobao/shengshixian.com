#!/usr/bin/env python3
"""Synthetic static checks for the Compare R2 E2E extraction candidate.

No browser is launched here.  Run directly or via unittest:
    python -B qa/e2e/test_compare_r2_regression.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import compare_r2_regression as cr  # noqa: E402
import unit_export as ue  # noqa: E402


def synthetic_feature():
    properties = {
        "featureId": "synthetic-feature-1",
        "code": "999900",
        "name": "合成区",
        "level": "prefecture",
        "provinceCode": "990000",
        "provinceName": "合成省",
        "year": 2024,
        "kind": "地级市",
    }
    geometry = {
        "type": "Polygon",
        "coordinates": [[[100.0, 30.0], [101.0, 30.0], [101.0, 31.0], [100.0, 31.0], [100.0, 30.0]]],
    }
    return {"type": "Feature", "properties": properties, "geometry": geometry}


class CompareR2StaticChecks(unittest.TestCase):
    def test_default_fixture_exact_values_and_current_hint(self):
        fixture = cr.load_fixture()
        self.assertEqual(fixture["schema"], cr.SCHEMA)
        self.assertEqual(fixture["years"], {"left": 2018, "right": 2019, "late_switch_left": 2019})
        self.assertEqual(fixture["counts_by_year"], {"2018": 17, "2019": 16})
        self.assertEqual(fixture["labels"]["precision"], "局部原始精度")
        self.assertEqual(fixture["labels"]["focus_failed"], "请重试，底图与十段线仍可查看")
        self.assertEqual(fixture["target"]["name"], "潍坊市")
        self.assertEqual(fixture["target"]["code"], "370700")
        self.assertEqual(list(fixture["export_formats"]), list(ue.FORMAT_ORDER))
        for year in ("2018", "2019"):
            spec = fixture["target"]["by_year"][year]
            self.assertEqual(spec["point_count"], 3608)
            self.assertEqual(
                spec["geometry_sha256"],
                "428836fc3ff0a7556842cc3f601e12e76dead04afa4ca4ef0d5b4b0a0f08e0ab",
            )
            self.assertEqual(spec["properties"]["name"], "潍坊市")
            self.assertEqual(spec["properties"]["code"], "370700")
        self.assertEqual(
            fixture["synthetic_fixture"]["root_version"],
            "607edb86a23be7a2097958dec4cb9a993cdfc461ec49fea3b037d5ac86a1baab",
        )
        self.assertEqual(
            fixture["synthetic_fixture"]["root_index_sha256"],
            "bd7fa7ec307252ee2c5ba6853a5acb233a618e4d8a07a55df08224c69ee451a8",
        )

    def test_custom_fixture_path_and_env_override(self):
        fixture = cr.load_fixture()
        fixture["target"]["name"] = "合成区"
        fixture["target"]["code"] = "999900"
        with tempfile.TemporaryDirectory() as temp_dir:
            fixture_path = Path(temp_dir) / "synthetic-fixture.json"
            fixture_path.write_text(json.dumps(fixture, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(cr.load_fixture(fixture_path)["target"]["name"], "合成区")
            previous = os.environ.get(cr.FIXTURE_ENV)
            os.environ[cr.FIXTURE_ENV] = str(fixture_path)
            try:
                self.assertEqual(cr.load_fixture()["target"]["code"], "999900")
            finally:
                if previous is None:
                    os.environ.pop(cr.FIXTURE_ENV, None)
                else:
                    os.environ[cr.FIXTURE_ENV] = previous

    def test_synthetic_source_and_unit_export_reuse(self):
        feature = synthetic_feature()
        geometry = feature["geometry"]
        fixture = cr.load_fixture()
        fixture["scope"] = {"province": "990000", "dense_province": "all", "level": "prefecture"}
        fixture["target"] = {
            "name": "合成区",
            "code": "999900",
            "by_year": {
                "2024": {
                    "feature_id": "synthetic-feature-1",
                    "point_count": 5,
                    "geometry_sha256": cr.geometry_sha256(geometry),
                    "properties": dict(feature["properties"]),
                }
            },
        }
        info = cr.validate_source_feature(feature, fixture, 2024)
        self.assertEqual(info["point_count"], 5)
        self.assertEqual(info["geometry_sha256"], cr.geometry_sha256(geometry))
        scenario = ue.Scenario("synthetic", "合成区", "999900", "prefecture", "990000", 2024)
        self.assertEqual(ue.expected_filename(scenario, feature, "geojson"), "CTAmap_合成区_2024_999900.geojson")
        layout = ue.build_projected_layout(feature)
        self.assertGreater(layout["px_w"], 0)
        with tempfile.TemporaryDirectory() as temp_dir:
            geojson_path = Path(temp_dir) / "synthetic.geojson"
            geojson_path.write_text(
                json.dumps({"type": "FeatureCollection", "features": [feature]}, ensure_ascii=False),
                encoding="utf-8",
            )
            self.assertEqual(ue.validate_geojson(geojson_path, feature, scenario), [])

    def test_candidate_has_no_old_local_paths_or_retired_copy(self):
        candidate_text = Path(cr.__file__).read_text(encoding="utf-8")
        fixture_text = cr.DEFAULT_FIXTURE.read_text(encoding="utf-8")
        forbidden_tokens = ("D" + ":/", "Y" + ":/", "wb12" + "-", "node" + "_modules", "原始精度请求" + "失败")
        for forbidden in forbidden_tokens:
            self.assertNotIn(forbidden, candidate_text)
        for forbidden in forbidden_tokens:
            self.assertNotIn(forbidden, fixture_text)

    def test_optional_scenarios_gated_by_only_or_explicit_fixture_env(self):
        class Args:
            def __init__(self, only):
                self.only = only

        previous = os.environ.pop(cr.FIXTURE_ENV, None)
        try:
            self.assertEqual(cr.selected_scenarios(Args([])), [])
            self.assertEqual(cr.selected_scenarios(Args(["compare_desktop"])), [])
            self.assertEqual(
                [name for name, _ in cr.selected_scenarios(Args(["compare_r2_focus_failure"]))],
                ["compare_r2_focus_failure"],
            )
            self.assertEqual(
                [name for name, _ in cr.selected_scenarios(Args(["compare_r2_focus_failure", "compare_r2_two_year_export"]))],
                ["compare_r2_focus_failure", "compare_r2_two_year_export"],
            )
            os.environ[cr.FIXTURE_ENV] = str(cr.DEFAULT_FIXTURE)
            self.assertEqual(
                [name for name, _ in cr.selected_scenarios(Args([]))],
                [
                    "compare_r2_focus_failure",
                    "compare_r2_real_cancel",
                    "compare_r2_late_answer",
                    "compare_r2_two_year_export",
                ],
            )
        finally:
            if previous is None:
                os.environ.pop(cr.FIXTURE_ENV, None)
            else:
                os.environ[cr.FIXTURE_ENV] = previous

    def test_pinned_preflight_meta_and_loopback_refusal(self):
        fixture = cr.load_fixture()
        fixture_info = cr.validate_fixture_pin(fixture)
        self.assertEqual(fixture_info["root_version"], cr.EXPECTED_SYNTHETIC_ROOT_VERSION)
        payload = {
            "ok": True,
            "rootVersion": cr.EXPECTED_SYNTHETIC_ROOT_VERSION,
            "rootIndexSha256": cr.EXPECTED_SYNTHETIC_ROOT_INDEX_SHA256,
            "fullCoverage": False,
            "partial": True,
            "previewOnly": True,
            "coverage": {
                "mode": "narrow-preview-only",
                "complete": False,
                "fullCoverage": False,
                "notNationwide": True,
                "years": [2018, 2019],
                "levels": ["prefecture"],
                "provinces": ["370000"],
                "scopeIds": ["2018/prefecture/370000", "2019/prefecture/370000"],
            },
        }

        class Site:
            def __init__(self, base_url, response):
                self.base_url = base_url
                self._response = response

            def request(self, method, path, timeout=20):
                return self._response

        details = cr.preflight(Site("http://127.0.0.1:18912", (200, payload)))
        self.assertEqual(details["root_version"], cr.EXPECTED_SYNTHETIC_ROOT_VERSION)
        self.assertEqual(details["coverage_mode"], "narrow-preview-only")
        with self.assertRaises(RuntimeError):
            cr.preflight(Site("https://example.invalid", (200, payload)))
        with self.assertRaises(RuntimeError):
            cr.validate_meta_payload(fixture, 503, {"error": "down"})
        bad_root = json.loads(json.dumps(payload))
        bad_root["rootVersion"] = "0" * 64
        with self.assertRaises(RuntimeError):
            cr.validate_meta_payload(fixture, 200, bad_root)
        bad_coverage = json.loads(json.dumps(payload))
        bad_coverage["coverage"]["scopeIds"] = []
        with self.assertRaises(RuntimeError):
            cr.validate_meta_payload(fixture, 200, bad_coverage)
        bad_fixture = json.loads(json.dumps(fixture))
        bad_fixture["synthetic_fixture"]["root_version"] = "0" * 64
        with self.assertRaises(RuntimeError):
            cr.validate_fixture_pin(bad_fixture)

    def test_portable_synthetic_fixture_rebuilds_existing_pin(self):
        generator = HERE / "fixtures" / "build_compare_r2_synthetic_fixture.py"
        if not generator.is_file():
            self.skipTest("portable synthetic fixture builder not present in this layout")
        with tempfile.TemporaryDirectory() as temp_dir:
            out = Path(temp_dir) / "rebuilt"
            result = subprocess.run(
                [sys.executable, "-B", str(generator), "--out", str(out)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data["status"], "REBUILT_PIN_MATCH")
            self.assertEqual(data["root_version"], cr.EXPECTED_SYNTHETIC_ROOT_VERSION)
            self.assertEqual(data["root_index_sha256"], cr.EXPECTED_SYNTHETIC_ROOT_INDEX_SHA256)
            self.assertEqual(data["geometry_sha256"], cr.EXPECTED_TARGET_GEOMETRY_SHA256)
            self.assertEqual(data["fixture_sha256"], "08337b7a459e5c623b109321874f2864384e79eeb59c5740f7feb8d5af37c2df")
            self.assertTrue((out / "native-root/native-features/index.json").is_file())
            self.assertTrue((out / "paths.json").is_file())

    def test_current_compare_markers_when_inside_repo(self):
        compare = HERE.parent.parent / "src" / "views" / "Compare.vue"
        if not compare.is_file():
            self.skipTest("Compare.vue not present in this static-check layout")
        text = compare.read_text(encoding="utf-8")
        self.assertIn("const COMPARE_LOAD_FAILED_HINT = '请重试，底图与十段线仍可查看'", text)
        self.assertIn("function setFocusFailureState", text)
        self.assertIn("let requestNumber = 0", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
