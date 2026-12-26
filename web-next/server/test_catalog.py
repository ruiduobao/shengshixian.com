"""catalog 模块回归测试：全 78 年结构 + 代表性记录 + 下载版本 + 边界校验。"""

from __future__ import annotations

import hashlib
import http.client
import http.server
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import urlopen

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SERVER_DIR)
for _path in (SERVER_DIR, PROJECT_ROOT):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import catalog  # noqa: E402
import island_overlay  # noqa: E402
import local_paths  # noqa: E402
import topology  # noqa: E402

PROPERTY_FIELDS = {
    "featureId",
    "code",
    "name",
    "level",
    "provinceCode",
    "provinceName",
    "year",
    "kind",
}


class _ApiAdapter(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlsplit(self.path)
        query = {
            key: values[-1]
            for key, values in parse_qs(parsed.query, keep_blank_values=True).items()
            if len(values) == 1
        }
        if not catalog.handle(self, unquote(parsed.path), query):
            self.send_error(404)

    def log_message(self, *args):
        pass


class _FakeHandler:
    def __init__(self, command="GET", host="127.0.0.1"):
        self.command = command
        self.client_address = (host, 54321)
        self.status = None
        self.headers = []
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


class CatalogTestCase(unittest.TestCase):
    def setUp(self):
        # 无论本机 paths.json 是否启用修正，原始数据回归都使用不存在的目录。
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(
            os.environ,
            {
                "CTAMAP_ISLAND_DIR": str(Path(temp.name) / "disabled"),
                "CTAMAP_PROPOSALS_DB": str(Path(temp.name) / "proposals.sqlite"),
            },
        )
        env.start()
        self.addCleanup(env.stop)

    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ApiAdapter)
        cls.server.daemon_threads = True
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

        # 直接从只读目录库取真值，用于核对 manifest 目录完整性。
        uri = Path(catalog.CATALOG_PATH).resolve().as_uri() + "?mode=ro"
        cls.actual_counts = {}
        cls.actual_shards = {}
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            for year, level, province, count in connection.execute(
                "SELECT year, level, province, COUNT(*) FROM feature "
                "GROUP BY year, level, province"
            ):
                cls.actual_counts[(year, level, province)] = count
                cls.actual_shards.setdefault((year, level), set()).add(province)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=10)

    def get_json(self, path):
        try:
            with urlopen(self.base + path, timeout=30) as response:
                return response.status, dict(response.headers), json.loads(
                    response.read().decode("utf-8")
                )
        except HTTPError as error:
            return error.code, dict(error.headers), json.loads(
                error.read().decode("utf-8")
            )

    def assert_no_cors(self, headers):
        keys = headers.keys() if isinstance(headers, dict) else [key for key, _ in headers]
        for key in keys:
            self.assertNotEqual(key.lower(), "access-control-allow-origin")
            self.assertNotEqual(key.lower(), "access-control-allow-credentials")

    def test_exports_and_module_contract(self):
        self.assertIsInstance(catalog.CATALOG_PATH, str)
        self.assertTrue(os.path.isabs(catalog.CATALOG_PATH))
        self.assertTrue(os.path.isfile(catalog.CATALOG_PATH))
        self.assertIsInstance(catalog.R1_GPKG_DIR, Path)
        self.assertTrue(catalog.R1_GPKG_DIR.is_absolute())
        self.assertIsInstance(catalog.R2_GPKG_DIR, Path)
        self.assertTrue(catalog.R2_GPKG_DIR.is_absolute())
        self.assertIsInstance(catalog.GRADED_DIR, Path)
        self.assertTrue(catalog.GRADED_DIR.is_absolute())

        env = dict(os.environ)
        env["CTAMAP_CATALOG"] = "demo/catalog.sqlite"
        env["CTAMAP_R1_GPKG_DIR"] = "demo/gpkg_r1"
        env["CTAMAP_R2_GPKG_DIR"] = "demo/gpkg_r2/data"
        env["CTAMAP_GRADED_DIR"] = "demo/graded"
        env["CTAMAP_PATHS_FILE"] = "runtime/__missing_for_test__.json"
        result = subprocess.run(
            [sys.executable, "-c", "import catalog; print(catalog.CATALOG_PATH)"],
            cwd=SERVER_DIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = str((local_paths.PROJECT_ROOT / "demo/catalog.sqlite").resolve())
        self.assertEqual(result.stdout.strip(), expected)

    def test_local_paths_env_config_and_errors(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "paths.json"
            config_path.write_text(
                json.dumps(
                    {
                        "CTAMAP_CATALOG": "rel/catalog.sqlite",
                        "CTAMAP_R1_GPKG_DIR": "rel/gpkg_r1",
                        "CTAMAP_R2_GPKG_DIR": "rel/gpkg_r2/data",
                        "CTAMAP_GRADED_DIR": "rel/graded",
                    }
                ),
                encoding="utf-8",
            )
            base_env = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith("CTAMAP_")
            }
            base_env["CTAMAP_PATHS_FILE"] = str(config_path)

            # 配置文件回退，相对路径按项目根解析
            with patch.dict(os.environ, base_env, clear=True):
                resolved = local_paths.get_path("CTAMAP_CATALOG")
                self.assertIsInstance(resolved, Path)
                self.assertTrue(resolved.is_absolute())
                self.assertEqual(
                    resolved, (local_paths.PROJECT_ROOT / "rel/catalog.sqlite").resolve()
                )
                self.assertEqual(
                    local_paths.get_path("CTAMAP_GRADED_DIR"),
                    (local_paths.PROJECT_ROOT / "rel/graded").resolve(),
                )

            # 环境变量优先于配置文件
            env_override = dict(base_env)
            env_override["CTAMAP_CATALOG"] = "env/catalog.sqlite"
            with patch.dict(os.environ, env_override, clear=True):
                self.assertEqual(
                    local_paths.get_path("CTAMAP_CATALOG"),
                    (local_paths.PROJECT_ROOT / "env/catalog.sqlite").resolve(),
                )

            # 空白环境变量视为未设置，回退配置文件
            env_blank = dict(base_env)
            env_blank["CTAMAP_CATALOG"] = "   "
            with patch.dict(os.environ, env_blank, clear=True):
                self.assertEqual(
                    local_paths.get_path("CTAMAP_CATALOG"),
                    (local_paths.PROJECT_ROOT / "rel/catalog.sqlite").resolve(),
                )

            # 缺少同名键 -> 明确报错
            with patch.dict(
                os.environ,
                {k: v for k, v in base_env.items() if k != "CTAMAP_PATHS_FILE"}
                | {"CTAMAP_PATHS_FILE": str(Path(temp_dir) / "partial.json")},
                clear=True,
            ):
                partial = Path(temp_dir) / "partial.json"
                partial.write_text("{}", encoding="utf-8")
                with self.assertRaises(RuntimeError) as ctx:
                    local_paths.get_path("CTAMAP_R2_GPKG_DIR")
                self.assertIn("CTAMAP_R2_GPKG_DIR", str(ctx.exception))

            # 配置文件不存在 -> 明确报错
            missing_config = Path(temp_dir) / "missing.json"
            with patch.dict(
                os.environ,
                {k: v for k, v in base_env.items() if k != "CTAMAP_PATHS_FILE"}
                | {"CTAMAP_PATHS_FILE": str(missing_config)},
                clear=True,
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    local_paths.get_path("CTAMAP_CATALOG")
                message = str(ctx.exception)
                self.assertIn("CTAMAP_CATALOG", message)
                self.assertIn(str(missing_config.resolve()), message)

            # 非法 JSON -> 明确报错
            bad_config = Path(temp_dir) / "bad.json"
            bad_config.write_text("{not json", encoding="utf-8")
            with patch.dict(
                os.environ,
                {k: v for k, v in base_env.items() if k != "CTAMAP_PATHS_FILE"}
                | {"CTAMAP_PATHS_FILE": str(bad_config)},
                clear=True,
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    local_paths.get_path("CTAMAP_CATALOG")
                self.assertIn("JSON", str(ctx.exception))

    def test_handle_unmatched_and_local_only(self):
        fake = _FakeHandler()
        self.assertFalse(catalog.handle(fake, "/api/unknown", {}))
        self.assertIsNone(fake.status)

        fake = _FakeHandler(host="10.1.2.3")
        self.assertTrue(catalog.handle(fake, "/api/years", {}))
        self.assertEqual(fake.status, 403)
        payload = json.loads(fake.wfile.getvalue().decode("utf-8"))
        self.assertEqual(set(payload), {"error"})
        self.assertIsInstance(payload["error"], str)
        self.assert_no_cors(fake.headers)

        fake = _FakeHandler(command="POST")
        self.assertTrue(catalog.handle(fake, "/api/years", {}))
        self.assertEqual(fake.status, 405)
        payload = json.loads(fake.wfile.getvalue().decode("utf-8"))
        self.assertEqual(set(payload), {"error"})
        self.assert_no_cors(fake.headers)

    def test_years_endpoint(self):
        status, headers, payload = self.get_json("/api/years")
        self.assertEqual(status, 200)
        self.assert_no_cors(headers)
        self.assertEqual(payload, {"years": list(range(1949, 2027))})
        self.assertEqual(len(payload["years"]), 78)

    def test_all_78_years_catalog_structure_and_completeness(self):
        for year in range(1949, 2027):
            with self.subTest(year=year):
                status, headers, payload = self.get_json(f"/api/catalog?year={year}")
                self.assertEqual(status, 200)
                self.assert_no_cors(headers)
                self.assertEqual(set(payload), {"year", "sourceYear", "inherited", "levels"})
                self.assertEqual(payload["year"], year)
                self.assertIn(payload["sourceYear"], range(1949, 2027))
                self.assertIsInstance(payload["inherited"], bool)
                self.assertEqual(
                    set(payload["levels"]), {"province", "prefecture", "county"}
                )
                for level in ("province", "prefecture", "county"):
                    items = payload["levels"][level]
                    self.assertIsInstance(items, list)
                    self.assertGreater(len(items), 0)
                    codes = set()
                    total = 0
                    for item in items:
                        self.assertEqual(set(item), {"code", "name", "count", "bbox"})
                        self.assertRegex(item["code"], r"^[0-9]{6}$")
                        self.assertNotIn(item["code"], codes)
                        codes.add(item["code"])
                        self.assertIsInstance(item["name"], str)
                        self.assertTrue(item["name"])
                        self.assertIsInstance(item["count"], int)
                        self.assertGreater(item["count"], 0)
                        self.assertIsInstance(item["bbox"], list)
                        self.assertEqual(len(item["bbox"]), 4)
                        self.assertTrue(all(isinstance(v, (int, float)) for v in item["bbox"]))
                        self.assertLessEqual(item["bbox"][0], item["bbox"][2])
                        self.assertLessEqual(item["bbox"][1], item["bbox"][3])
                        total += item["count"]
                    self.assertEqual(codes, self.actual_shards[(year, level)])
                    self.assertEqual(
                        total,
                        sum(
                            count
                            for (y, lv, _pv), count in self.actual_counts.items()
                            if y == year and lv == level
                        ),
                    )

    def test_representative_feature_collections(self):
        # 1949 历史省级（含平原省），province=all 返回全国省级
        status, headers, payload = self.get_json(
            "/api/features?year=1949&level=province&province=all"
        )
        self.assertEqual(status, 200)
        self.assert_no_cors(headers)
        self.assertEqual(payload["type"], "FeatureCollection")
        self.assertEqual(len(payload["features"]), 51)
        by_code = {
            feature["properties"]["code"]: feature for feature in payload["features"]
        }
        self.assertIn("160000", by_code)
        self.assertEqual(by_code["160000"]["properties"]["name"], "平原省")
        for feature in payload["features"][:5]:
            self.assertEqual(set(feature["properties"]), PROPERTY_FIELDS)
            self.assertEqual(feature["properties"]["level"], "province")
            self.assertEqual(feature["properties"]["year"], 1949)
            self.assertIn(feature["geometry"]["type"], ("Polygon", "MultiPolygon"))

        # 1995 省级（30 省），并核对真实省码 lookup
        status, _, payload = self.get_json(
            "/api/features?year=1995&level=province&province=all"
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["features"]), 30)
        sample = next(
            feature
            for feature in payload["features"]
            if feature["properties"]["code"] == "110000"
        )
        props = sample["properties"]
        self.assertEqual(props["provinceCode"], "110000")
        self.assertEqual(props["provinceName"], "北京市")
        found = catalog.lookup_feature(
            1995, "province", props["provinceCode"], props["featureId"]
        )
        self.assertIsNotNone(found)
        self.assertEqual(found["properties"], props)
        self.assertEqual(found["geometry"], sample["geometry"])
        # 错配省码/未知 feature 返回 None
        self.assertIsNone(
            catalog.lookup_feature(1995, "province", "120000", props["featureId"])
        )
        self.assertIsNone(
            catalog.lookup_feature(1995, "province", "110000", "not-a-feature")
        )

        # 2026 地级（110000）与 1995 县级（130000）
        for year, level, province in (
            (2026, "prefecture", "110000"),
            (1995, "county", "130000"),
            (1949, "county", "000000"),
        ):
            with self.subTest(year=year, level=level, province=province):
                status, _, payload = self.get_json(
                    f"/api/features?year={year}&level={level}&province={province}"
                )
                self.assertEqual(status, 200)
                self.assertEqual(payload["type"], "FeatureCollection")
                expected = sum(
                    count
                    for (y, lv, pv), count in self.actual_counts.items()
                    if (y, lv, pv) == (year, level, province)
                )
                self.assertEqual(len(payload["features"]), expected)
                self.assertGreater(expected, 0)
                first = payload["features"][0]
                self.assertEqual(set(first["properties"]), PROPERTY_FIELDS)
                self.assertEqual(first["properties"]["level"], level)
                self.assertEqual(first["properties"]["year"], year)
                self.assertEqual(first["properties"]["provinceCode"], province)
                looked = catalog.lookup_feature(
                    year, level, province, first["properties"]["featureId"]
                )
                self.assertEqual(looked, first)

    def test_province_all_features_findable_by_real_province_code(self):
        for year in (1949, 1995, 2026):
            status, _, payload = self.get_json(
                f"/api/features?year={year}&level=province&province=all"
            )
            self.assertEqual(status, 200)
            self.assertGreater(len(payload["features"]), 0)
            for feature in payload["features"][:: max(1, len(payload["features"]) // 5)]:
                props = feature["properties"]
                real_code = props["provinceCode"]
                self.assertRegex(real_code, r"^[0-9]{6}$")
                found = catalog.lookup_feature(
                    str(year), "province", real_code, props["featureId"]
                )
                self.assertIsNotNone(found, (year, real_code, props["featureId"]))
                self.assertEqual(found["properties"]["featureId"], props["featureId"])
                self.assertEqual(found["properties"]["provinceCode"], real_code)

    def test_files_and_download_versions(self):
        status, headers, payload = self.get_json("/api/files")
        self.assertEqual(status, 200)
        self.assert_no_cors(headers)
        files = payload["files"]
        self.assertEqual(len(files), 78)
        self.assertEqual([item["year"] for item in files], list(range(1949, 2027)))
        for item in files:
            self.assertEqual(
                set(item),
                {"year", "bytes", "version", "url", "formats", "source", "precision"},
            )
            self.assertEqual(item["precision"], "native")
            year = item["year"]
            if 1995 <= year <= 1999:
                self.assertEqual(item["version"], "R2")
                expected_path = catalog.R2_GPKG_DIR / f"T{year}_R2.gpkg"
            else:
                self.assertEqual(item["version"], "R1")
                expected_path = catalog.R1_GPKG_DIR / f"T{year}.gpkg"
            self.assertEqual(item["source"], item["version"])
            self.assertEqual(item["bytes"], expected_path.stat().st_size)
            self.assertEqual(item["url"], f"/api/download?year={year}")

        for year, expected_version in ((1994, "R1"), (1995, "R2"), (1999, "R2"), (2000, "R1")):
            with self.subTest(year=year):
                connection = http.client.HTTPConnection(
                    "127.0.0.1", self.port, timeout=30
                )
                try:
                    connection.request("GET", f"/api/download?year={year}")
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.getheader("X-CTAmap-Version"), expected_version)
                    self.assertEqual(response.getheader("X-CTAmap-Year"), str(year))
                    disposition = response.getheader("Content-Disposition") or ""
                    self.assertIn(f"CTAmap_{year}_{expected_version}.gpkg", disposition)
                    expected_size = int(response.getheader("Content-Length"))
                    if expected_version == "R2":
                        expected_file = catalog.R2_GPKG_DIR / f"T{year}_R2.gpkg"
                    else:
                        expected_file = catalog.R1_GPKG_DIR / f"T{year}.gpkg"
                    self.assertEqual(expected_size, expected_file.stat().st_size)
                    self.assertEqual(response.read(16), b"SQLite format 3\x00")
                finally:
                    connection.close()

    def test_optional_island_overlay_consistency(self):
        year = 1995
        raw = _FakeHandler()
        catalog.handle(raw, "/api/features", {"year": str(year), "level": "province", "province": "110000"})
        feature = json.loads(raw.wfile.getvalue())["features"][0]
        feature_id = feature["properties"]["featureId"]
        changed_geometry = {"type": "Point", "coordinates": [113.8, 22.4]}
        marker = object()
        calls = []
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            overlay_dir = root / "overlay"
            corrected_dir = root / "corrected"
            overlay_dir.mkdir()
            corrected_dir.mkdir()
            (overlay_dir / f"{year}.json").write_text("{}", encoding="utf-8")
            corrected = corrected_dir / f"T{year}_NLD.gpkg"
            corrected.write_bytes(b"corrected content")

            def load(directory, requested_year, catalog_path, source_path, corrected_path, version):
                calls.append(
                    (
                        Path(directory),
                        requested_year,
                        Path(catalog_path),
                        Path(source_path),
                        Path(corrected_path),
                        version,
                    )
                )
                return marker if requested_year == year else None

            def apply_features(overlay, requested_year, level, province, features):
                self.assertIs(overlay, marker)
                return [dict(f, geometry=changed_geometry) if f["properties"]["featureId"] == feature_id else f for f in features]

            def apply_catalog(overlay, requested_year, entry):
                entry["levels"]["province"][0]["count"] = 999
                return entry

            def resolve_download(overlay, requested_year, original_path, original_version):
                self.assertIs(overlay, marker)
                self.assertEqual(original_version, "R2")
                return corrected, original_version

            fake_module = types.SimpleNamespace(
                load_overlay=load,
                apply_features=apply_features,
                apply_catalog=apply_catalog,
                resolve_download=resolve_download,
            )
            with patch.dict(os.environ, {"CTAMAP_ISLAND_DIR": str(overlay_dir)}), patch.dict(
                sys.modules, {"island_overlay": fake_module}
            ):
                for province in ("110000", "all"):
                    h = _FakeHandler()
                    catalog.handle(h, "/api/features", {"year": str(year), "level": "province", "province": province})
                    found = next(f for f in json.loads(h.wfile.getvalue())["features"] if f["properties"]["featureId"] == feature_id)
                    self.assertEqual(found["geometry"], changed_geometry)
                found = catalog.lookup_feature(year, "province", "110000", feature_id)
                self.assertEqual(found["geometry"], changed_geometry)
                h = _FakeHandler()
                catalog.handle(h, "/api/catalog", {"year": str(year)})
                data = json.loads(h.wfile.getvalue())
                self.assertNotIn("revision", data)
                self.assertNotIn(b"neilingding", h.wfile.getvalue().lower())
                self.assertEqual(data["levels"]["province"][0]["count"], 999)
                h = _FakeHandler()
                catalog.handle(h, "/api/files", {})
                files_payload = json.loads(h.wfile.getvalue())
                file_item = next(x for x in files_payload["files"] if x["year"] == year)
                self.assertNotIn(b"neilingding", h.wfile.getvalue().lower())
                self.assertEqual(
                    (file_item["version"], file_item["bytes"]),
                    ("R2", corrected.stat().st_size),
                )
                self.assertEqual(
                    set(file_item),
                    {"year", "bytes", "version", "url", "formats", "source", "precision"},
                )
                self.assertEqual(file_item["precision"], "native")
                self.assertEqual(file_item["source"], "R2-corrected")
                h = _FakeHandler()
                catalog.handle(h, "/api/download", {"year": str(year)})
                self.assertEqual(h.wfile.getvalue(), corrected.read_bytes())
                self.assertEqual(h.header("X-CTAmap-Version"), "R2")
                self.assertIsNone(h.header("X-CTAmap-Revision"))
                self.assertIn(
                    f"CTAmap_{year}_R2.gpkg", h.header("Content-Disposition")
                )
                self.assertNotIn("neilingding", h.header("Content-Disposition").lower())
                # 六参数契约：目录指向 overlay，修正版指向父目录 corrected/T{year}_NLD.gpkg。
                self.assertEqual(len(calls), 1)
                directory, requested_year, catalog_path, source_path, corrected_path, version = calls[0]
                self.assertEqual(directory, overlay_dir)
                self.assertEqual(requested_year, year)
                self.assertEqual(catalog_path, Path(catalog.CATALOG_PATH))
                self.assertEqual(source_path, catalog.R2_GPKG_DIR / f"T{year}_R2.gpkg")
                self.assertEqual(corrected_path, corrected)
                self.assertEqual(version, "R2")
            # 修正目录不能修改缓存的原始清单。
            h = _FakeHandler()
            catalog.handle(h, "/api/catalog", {"year": str(year)})
            data = json.loads(h.wfile.getvalue())
            self.assertNotIn("revision", data)
            self.assertNotEqual(data["levels"]["province"][0]["count"], 999)

    def test_overlay_versions_cache_and_invalidation(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            overlay_dir = root / "overlay"
            corrected_dir = root / "corrected"
            overlay_dir.mkdir()
            corrected_dir.mkdir()
            for year in (1994, 1995):
                (overlay_dir / f"{year}.json").write_text(json.dumps({"receipts": []}), encoding="utf-8")
                (corrected_dir / f"T{year}_NLD.gpkg").write_bytes(f"fixed-{year}".encode())
            marker = object()
            calls = []

            def load(directory, requested_year, catalog_path, source_path, corrected_path, version):
                calls.append((requested_year, Path(source_path), Path(corrected_path), version))
                return marker

            def apply_catalog(overlay, requested_year, entry):
                self.assertIs(overlay, marker)
                return entry

            def apply_features(overlay, requested_year, level, province, features):
                return features

            def resolve_download(overlay, requested_year, original_path, original_version):
                return original_path, original_version

            fake = types.SimpleNamespace(
                load_overlay=load,
                apply_catalog=apply_catalog,
                apply_features=apply_features,
                resolve_download=resolve_download,
            )
            with patch.dict(os.environ, {"CTAMAP_ISLAND_DIR": str(overlay_dir)}), patch.dict(
                sys.modules, {"island_overlay": fake}
            ):
                for year, expected_version, expected_source in (
                    (1994, "R1", catalog.R1_GPKG_DIR / "T1994.gpkg"),
                    (1995, "R2", catalog.R2_GPKG_DIR / "T1995_R2.gpkg"),
                ):
                    h = _FakeHandler()
                    catalog.handle(h, "/api/catalog", {"year": str(year)})
                    self.assertEqual(h.status, 200)
                    data = json.loads(h.wfile.getvalue())
                    self.assertNotIn("revision", data)
                    self.assertNotIn(b"neilingding", h.wfile.getvalue().lower())
                    self.assertEqual(
                        calls[-1],
                        (
                            year,
                            expected_source,
                            corrected_dir / f"T{year}_NLD.gpkg",
                            expected_version,
                        ),
                    )
                self.assertEqual(len(calls), 2)

                # 相同输入命中缓存，不重复校验/哈希。
                h = _FakeHandler()
                catalog.handle(h, "/api/catalog", {"year": "1994"})
                self.assertEqual(len(calls), 2)

                # 清单变化失效。
                manifest = overlay_dir / "1994.json"
                manifest.write_text(json.dumps({"receipts": [], "changed": 1}), encoding="utf-8")
                h = _FakeHandler()
                catalog.handle(h, "/api/catalog", {"year": "1994"})
                self.assertEqual(len(calls), 3)

                # 回执变化失效（清单需引用该回执）。
                receipt = overlay_dir / "receipt.txt"
                receipt.write_text("a", encoding="utf-8")
                manifest.write_text(
                    json.dumps({"receipts": [{"path": "receipt.txt"}]}), encoding="utf-8"
                )
                h = _FakeHandler()
                catalog.handle(h, "/api/catalog", {"year": "1994"})
                self.assertEqual(len(calls), 4)
                receipt.write_text("ab", encoding="utf-8")
                h = _FakeHandler()
                catalog.handle(h, "/api/catalog", {"year": "1994"})
                self.assertEqual(len(calls), 5)

                # 修正版 GPKG 变化失效。
                (corrected_dir / "T1994_NLD.gpkg").write_bytes(b"fixed-1994-longer")
                h = _FakeHandler()
                catalog.handle(h, "/api/catalog", {"year": "1994"})
                self.assertEqual(len(calls), 6)

                # 源 GPKG 变化失效（用临时源文件验证 stat 指纹）。
                source = root / "source.gpkg"
                source.write_bytes(b"a")
                with patch.object(catalog, "_resolve_gpkg", return_value=(source, "R1")):
                    h = _FakeHandler()
                    catalog.handle(h, "/api/catalog", {"year": "1994"})
                    self.assertEqual(len(calls), 7)
                    source.write_bytes(b"ab")
                    h = _FakeHandler()
                    catalog.handle(h, "/api/catalog", {"year": "1994"})
                    self.assertEqual(len(calls), 8)

    def test_overlay_validation_error_cached_until_inputs_change(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            overlay_dir = root / "overlay"
            corrected_dir = root / "corrected"
            overlay_dir.mkdir()
            corrected_dir.mkdir()
            manifest = overlay_dir / "1995.json"
            manifest.write_text("{}", encoding="utf-8")
            (corrected_dir / "T1995_NLD.gpkg").write_bytes(b"fixed")
            state = {"fail": True, "calls": 0}

            def load(*args):
                state["calls"] += 1
                if state["fail"]:
                    raise ValueError("bad overlay")
                return object()

            fake = types.SimpleNamespace(
                load_overlay=load,
                apply_catalog=lambda overlay, year, entry: entry,
                apply_features=lambda overlay, year, level, province, features: features,
                resolve_download=lambda overlay, year, path, version: (path, version),
            )
            with patch.dict(os.environ, {"CTAMAP_ISLAND_DIR": str(overlay_dir)}), patch.dict(
                sys.modules, {"island_overlay": fake}
            ):
                for _ in range(2):
                    h = _FakeHandler()
                    catalog.handle(h, "/api/catalog", {"year": "1995"})
                    self.assertEqual(h.status, 503)
                    self.assertIn("error", json.loads(h.wfile.getvalue()))
                self.assertEqual(state["calls"], 1)

                state["fail"] = False
                manifest.write_text("{} ", encoding="utf-8")
                h = _FakeHandler()
                catalog.handle(h, "/api/catalog", {"year": "1995"})
                self.assertEqual(h.status, 200)
                self.assertEqual(state["calls"], 2)

    def test_island_overlay_digest_cache_invalidates_on_stat_change(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "sample.bin"
            path.write_bytes(b"abc")
            real_sha256 = hashlib.sha256
            hashes = []

            def counting_sha256(*args, **kwargs):
                hashes.append(1)
                return real_sha256(*args, **kwargs)

            with patch.object(
                island_overlay, "hashlib", types.SimpleNamespace(sha256=counting_sha256)
            ):
                first = island_overlay._digest(path)
                second = island_overlay._digest(path)
                self.assertEqual(first, second)
                self.assertEqual(len(hashes), 1)
                path.write_bytes(b"abcd")
                third = island_overlay._digest(path)
                self.assertNotEqual(third, first)
                self.assertEqual(len(hashes), 2)

    def test_invalid_parameters(self):
        cases = [
            ("/api/catalog", "缺少 year"),
            ("/api/catalog?year=1948", "越界年份"),
            ("/api/catalog?year=2027", "越界年份"),
            ("/api/catalog?year=abcd", "非数字年份"),
            ("/api/features?level=county&province=all", "缺少 year"),
            ("/api/features?year=2026&province=all", "缺少 level"),
            ("/api/features?year=2026&level=&province=all", "空 level"),
            ("/api/features?year=2026&level=town&province=all", "非法 level"),
            ("/api/features?year=2026&level=County&province=all", "大小写 level"),
            ("/api/features?year=2026&level=prefecture", "缺少 province"),
            ("/api/features?year=2026&level=prefecture&province=", "空 province"),
            ("/api/features?year=2026&level=province&province=12345", "省码长度错误"),
            ("/api/features?year=2026&level=county&province=1100000", "省码过长"),
            ("/api/features?year=2026&level=county&province=11000a", "省码非数字"),
            ("/api/features?year=2026&level=county&province=ALL", "省码 all 大小写"),
            ("/api/features?year=2026&level=county&province=all%20", "省码 all 带空格"),
            ("/api/features?year=1899&level=province&province=all", "越界年份"),
            ("/api/features?year=02026&level=county&province=all", "五位年份"),
            ("/api/download?year=1900", "下载越界年份"),
        ]
        for path, label in cases:
            with self.subTest(label=label, path=path):
                status, headers, payload = self.get_json(path)
                self.assertEqual(status, 400)
                self.assert_no_cors(headers)
                self.assertEqual(set(payload), {"error"})
                self.assertIsInstance(payload["error"], str)
                self.assertTrue(payload["error"].strip())
        with patch.object(catalog, "load_features") as load_features:
            status, _, payload = self.get_json(
                "/api/features?year=2026&level=county&province=ALL"
            )
            self.assertEqual(status, 400)
            self.assertEqual(set(payload), {"error"})
            load_features.assert_not_called()


    def test_nationwide_feature_collections_union_counts_and_schema(self):
        status, headers, payload = self.get_json(
            "/api/features?year=2026&level=province&province=all"
        )
        self.assertEqual(status, 200)
        self.assert_no_cors(headers)
        self.assertEqual(payload["type"], "FeatureCollection")
        self.assertEqual(len(payload["features"]), 34)

        for level, expected_total in (("prefecture", 345), ("county", 2854)):
            with self.subTest(level=level):
                status, headers, payload = self.get_json(
                    f"/api/features?year=2026&level={level}&province=all"
                )
                self.assertEqual(status, 200)
                self.assert_no_cors(headers)
                self.assertEqual(set(payload), {"type", "features"})
                self.assertEqual(payload["type"], "FeatureCollection")
                features = payload["features"]
                self.assertEqual(len(features), expected_total)

                expected_counts = {
                    province: count
                    for (year, lv, province), count in self.actual_counts.items()
                    if year == 2026 and lv == level
                }
                self.assertEqual(sum(expected_counts.values()), expected_total)

                nationwide_ids = set()
                nationwide_props = {}
                nationwide_counts = {}
                for feature in features:
                    self.assertEqual(feature.get("type"), "Feature")
                    props = feature.get("properties")
                    self.assertIsInstance(props, dict)
                    self.assertEqual(set(props), PROPERTY_FIELDS)
                    self.assertRegex(str(props.get("provinceCode")), r"^[0-9]{6}$")
                    self.assertEqual(props.get("level"), level)
                    self.assertEqual(props.get("year"), 2026)
                    fid = props.get("featureId")
                    self.assertIsInstance(fid, str)
                    self.assertTrue(fid)
                    self.assertNotIn(fid, nationwide_ids)
                    nationwide_ids.add(fid)
                    nationwide_props[fid] = props
                    province = props["provinceCode"]
                    nationwide_counts[province] = nationwide_counts.get(province, 0) + 1
                self.assertEqual(nationwide_counts, expected_counts)

                union_ids = set()
                union_props = {}
                for province in sorted(expected_counts):
                    with self.subTest(level=level, province=province):
                        status, headers, single = self.get_json(
                            f"/api/features?year=2026&level={level}&province={province}"
                        )
                        self.assertEqual(status, 200)
                        self.assert_no_cors(headers)
                        self.assertEqual(single.get("type"), "FeatureCollection")
                        single_features = single.get("features", [])
                        self.assertEqual(len(single_features), expected_counts[province])
                        single_ids = set()
                        for feature in single_features:
                            props = feature.get("properties")
                            self.assertEqual(set(props), PROPERTY_FIELDS)
                            self.assertEqual(props.get("provinceCode"), province)
                            self.assertEqual(props.get("level"), level)
                            self.assertEqual(props.get("year"), 2026)
                            fid = props.get("featureId")
                            self.assertNotIn(fid, single_ids)
                            single_ids.add(fid)
                            union_ids.add(fid)
                            previous = union_props.setdefault(fid, props)
                            self.assertEqual(previous, props)
                        self.assertTrue(single_ids <= nationwide_ids)
                self.assertEqual(union_ids, nationwide_ids)
                self.assertEqual(union_props, nationwide_props)

    def test_nationwide_skips_edit_layers_while_single_province_uses_them(self):
        raw = catalog.load_features(2026, "county", "all")
        expected = {
            feature["properties"]["featureId"]: feature
            for feature in raw
            if feature["properties"]["provinceCode"] == "110000"
        }
        self.assertTrue(expected)
        marker_geometry = {
            "type": "Polygon",
            "coordinates": [
                [[116.0, 39.9], [116.1, 39.9], [116.1, 40.0], [116.0, 39.9]]
            ],
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            layer_path = (
                root
                / "runtime"
                / "edit-layers"
                / "2026"
                / "features"
                / "county"
                / "110000.json"
            )
            layer_path.parent.mkdir(parents=True)
            layer_path.write_text(
                json.dumps(
                    {
                        "type": "FeatureCollection",
                        "features": [
                            {
                                "type": "Feature",
                                "properties": dict(feature["properties"]),
                                "geometry": marker_geometry,
                            }
                            for feature in expected.values()
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            with patch.object(catalog, "_PROJECT_ROOT", root):
                status, _, nationwide = self.get_json(
                    "/api/features?year=2026&level=county&province=all"
                )
                self.assertEqual(status, 200)
                single_status, _, single = self.get_json(
                    "/api/features?year=2026&level=county&province=110000"
                )
                self.assertEqual(single_status, 200)

        nationwide_by_id = {
            feature["properties"]["featureId"]: feature
            for feature in nationwide["features"]
            if feature["properties"]["provinceCode"] == "110000"
        }
        single_by_id = {
            feature["properties"]["featureId"]: feature
            for feature in single["features"]
        }
        self.assertEqual(set(nationwide_by_id), set(expected))
        self.assertEqual(set(single_by_id), set(expected))
        for fid, original in expected.items():
            self.assertEqual(nationwide_by_id[fid]["geometry"], original["geometry"])
            self.assertNotEqual(nationwide_by_id[fid]["geometry"], marker_geometry)
            self.assertEqual(single_by_id[fid]["geometry"], marker_geometry)

    def test_nationwide_topology_overlay_is_grouped_by_province(self):
        # 选取 2026 年无省级编辑层的两个省级单元，确保单省与全国分组底图一致。
        provinces = ("530000", "650000")
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "proposals.sqlite"
            with patch.dict(os.environ, {"CTAMAP_PROPOSALS_DB": str(db_path)}):
                with closing(topology._connect()) as db:
                    db.commit()
                for level in ("prefecture", "county"):
                    with self.subTest(level=level):
                        baseline = catalog.load_features(2026, level, "all")
                        groups = {}
                        for feature in baseline:
                            code = feature["properties"]["provinceCode"]
                            groups.setdefault(code, []).append(feature)
                        expected_changes = []
                        with closing(topology._connect()) as db:
                            for province in provinces:
                                group = groups[province]
                                self.assertTrue(group)
                                original = group[0]
                                fid = original["properties"]["featureId"]
                                marker = {
                                    "type": "Polygon",
                                    "coordinates": [
                                        [
                                            [100.0, 30.0],
                                            [100.1, 30.0],
                                            [100.1, 30.1],
                                            [100.0, 30.1],
                                            [100.0, 30.0],
                                        ]
                                    ],
                                }
                                stored = {
                                    "type": "Feature",
                                    "properties": dict(
                                        original["properties"], ignored="drop"
                                    ),
                                    "geometry": marker,
                                }
                                db.execute(
                                    "INSERT INTO local_topology_bases VALUES(?,?,?,?)",
                                    (
                                        2026,
                                        level,
                                        province,
                                        topology._digest(group),
                                    ),
                                )
                                db.execute(
                                    "INSERT INTO local_topology_features VALUES(?,?,?,?,?,?,?)",
                                    (
                                        2026,
                                        level,
                                        province,
                                        fid,
                                        json.dumps(stored, ensure_ascii=False),
                                        1,
                                        "[]",
                                    ),
                                )
                                expected_changes.append(
                                    (province, fid, original, marker)
                                )
                            db.commit()

                        status, _, payload = self.get_json(
                            f"/api/features?year=2026&level={level}&province=all"
                        )
                        self.assertEqual(status, 200)
                        self.assertEqual(payload.get("type"), "FeatureCollection")
                        features = payload["features"]
                        self.assertEqual(len(features), len(baseline))
                        by_id = {}
                        for feature in features:
                            props = feature["properties"]
                            self.assertEqual(set(props), PROPERTY_FIELDS)
                            self.assertNotIn("version", props)
                            fid = props["featureId"]
                            self.assertNotIn(fid, by_id)
                            by_id[fid] = feature
                        for province, fid, original, marker in expected_changes:
                            self.assertEqual(by_id[fid]["properties"], original["properties"])
                            self.assertEqual(by_id[fid]["properties"]["provinceCode"], province)
                            self.assertEqual(by_id[fid]["geometry"], marker)

                        status, _, single = self.get_json(
                            "/api/features?year=2026&level="
                            f"{level}&province={provinces[0]}"
                        )
                        self.assertEqual(status, 200)
                        single_by_id = {
                            feature["properties"]["featureId"]: feature
                            for feature in single["features"]
                        }
                        province, fid, original, marker = expected_changes[0]
                        self.assertEqual(single_by_id[fid]["properties"], original["properties"])
                        self.assertEqual(single_by_id[fid]["geometry"], marker)


class ConfiguredIslandIntegrationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(
            os.environ,
            {"CTAMAP_PROPOSALS_DB": str(Path(temp.name) / "proposals.sqlite")},
        )
        env.start()
        self.addCleanup(env.stop)

    def test_real_configured_overlay(self):
        # 使用实际配置；只有没有配置时跳过，已配置但数据损坏必须失败。
        if not os.environ.get("CTAMAP_ISLAND_DIR", "").strip():
            config = local_paths._config_path()
            if not config.exists():
                self.skipTest("未配置 CTAMAP_ISLAND_DIR")
            settings = json.loads(config.read_text(encoding="utf-8"))
            if not settings.get("CTAMAP_ISLAND_DIR"):
                self.skipTest("未配置 CTAMAP_ISLAND_DIR")
        directory = local_paths.get_path("CTAMAP_ISLAND_DIR")
        self.assertTrue(directory.is_dir(), "已配置的岛屿修正目录不存在")
        years = sorted(int(p.stem) for p in directory.glob("[0-9][0-9][0-9][0-9].json")
                       if 1949 <= int(p.stem) <= 2026)
        self.assertTrue(years, "已配置的岛屿修正目录没有年度清单")
        year = years[-1]
        manifest = json.loads((directory / f"{year}.json").read_text(encoding="utf-8"))
        original_path, version = catalog._resolve_gpkg(year)
        corrected = directory.parent / "corrected" / f"T{year}_NLD.gpkg"
        self.assertTrue(corrected.is_file())
        self.assertEqual(manifest["version"], version)

        h = _FakeHandler()
        catalog.handle(h, "/api/catalog", {"year": str(year)})
        self.assertEqual(h.status, 200, h.wfile.getvalue()[:500])
        catalog_payload = json.loads(h.wfile.getvalue())
        self.assertNotIn("revision", catalog_payload)
        self.assertNotIn(b"neilingding", h.wfile.getvalue().lower())

        for level in ("prefecture", "county"):
            h = _FakeHandler()
            catalog.handle(h, "/api/features", {"year": str(year), "level": level, "province": "440000"})
            self.assertEqual(h.status, 200, h.wfile.getvalue()[:500])
            features = json.loads(h.wfile.getvalue())["features"]
            by_id = {f["properties"]["featureId"]: f for f in features}
            spec = manifest["levels"][level]
            for role in ("source", "target"):
                fid = spec[f"{role}_feature_id"]
                self.assertIn(fid, by_id)
                self.assertEqual(catalog.lookup_feature(year, level, "440000", fid), by_id[fid])
            point = spec["point"]
            source = by_id[spec["source_feature_id"]]["geometry"]
            target = by_id[spec["target_feature_id"]]["geometry"]
            self.assertFalse(any(island_overlay._contains(p, point) for p in island_overlay._polygons(source)))
            self.assertTrue(any(island_overlay._contains(p, point) for p in island_overlay._polygons(target)))

        for level in ("prefecture", "county"):
            h = _FakeHandler()
            catalog.handle(
                h,
                "/api/features",
                {"year": str(year), "level": level, "province": "all"},
            )
            self.assertEqual(h.status, 200, h.wfile.getvalue()[:500])
            features = json.loads(h.wfile.getvalue())["features"]
            by_id = {f["properties"]["featureId"]: f for f in features}
            spec = manifest["levels"][level]
            point = spec["point"]
            source = by_id[spec["source_feature_id"]]["geometry"]
            target = by_id[spec["target_feature_id"]]["geometry"]
            self.assertFalse(any(island_overlay._contains(p, point) for p in island_overlay._polygons(source)))
            self.assertTrue(any(island_overlay._contains(p, point) for p in island_overlay._polygons(target)))
            self.assertGreater(len({f["properties"]["provinceCode"] for f in features}), 1)
            self.assertTrue(all(set(f["properties"]) == PROPERTY_FIELDS for f in features))

        h = _FakeHandler()
        catalog.handle(h, "/api/files", {})
        self.assertEqual(h.status, 200, h.wfile.getvalue()[:500])
        files_payload = json.loads(h.wfile.getvalue())
        self.assertNotIn(b"neilingding", h.wfile.getvalue().lower())
        files = {item["year"]: item for item in files_payload["files"]}
        item = files[year]
        self.assertEqual(item["version"], version)
        self.assertEqual(
            set(item),
            {"year", "bytes", "version", "url", "formats", "source", "precision"},
        )
        self.assertEqual(item["precision"], "native")
        self.assertEqual(item["source"], f"{version}-corrected")
        self.assertEqual(item["bytes"], corrected.stat().st_size)
        self.assertEqual(item["url"], f"/api/download?year={year}")
        other = next((y for y in files if y not in years), None)
        if other is not None:
            self.assertNotIn("revision", files[other])
            self.assertNotIn(b"neilingding", json.dumps(files[other]).encode("utf-8"))

        class DigestSink:
            def __init__(self):
                self.hash = hashlib.sha256()
                self.size = 0
            def write(self, data):
                self.hash.update(data)
                self.size += len(data)
                return len(data)

        h = _FakeHandler()
        h.wfile = DigestSink()
        catalog.handle(h, "/api/download", {"year": str(year)})
        self.assertEqual(h.status, 200)
        self.assertEqual(h.header("X-CTAmap-Version"), version)
        self.assertIsNone(h.header("X-CTAmap-Revision"))
        disposition = h.header("Content-Disposition")
        self.assertIn(f"CTAmap_{year}_{version}.gpkg", disposition)
        self.assertNotIn("neilingding", disposition.lower())
        self.assertNotIn("_neilingding-island", disposition)
        self.assertEqual(int(h.header("Content-Length")), item["bytes"])
        self.assertEqual(h.wfile.size, item["bytes"])
        self.assertEqual(h.wfile.hash.hexdigest(), manifest["corrected_gpkg_sha256"])
        self.assertEqual(
            h.wfile.hash.hexdigest(),
            hashlib.sha256(corrected.read_bytes()).hexdigest(),
        )
        self.assertIsNotNone(original_path)


class AnnualArchiveTests(unittest.TestCase):
    def test_files_metadata_does_not_bypass_download_crc(self):
        import zipfile

        root = Path(tempfile.mkdtemp(prefix="metadata-crc-test-", dir=Path(PROJECT_ROOT) / "runtime"))
        source, converter = root / "source.gpkg", root / "converter.py"
        source.write_bytes(b"source")
        converter.write_bytes(b"converter")
        with patch.object(catalog, "_ARCHIVE_ROOT", root / "cache"), \
             patch.object(catalog, "_CONVERTER_PATH", converter), \
             patch.object(catalog, "YEARS", (2026,)), \
             patch.object(catalog, "_delivery", return_value=(source, "R1", None)):
            cache = root / "cache"
            cache.mkdir()
            archive = cache / (catalog._archive_key(source, 2026, "kml") + ".zip")
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as zipped:
                zipped.writestr("data", b"payload")
            content = archive.read_bytes().replace(b"payload", b"corrupt", 1)
            archive.write_bytes(content)
            index = cache / "size-index" / (catalog._size_index_key(source, 2026, "kml") + ".json")
            index.parent.mkdir()
            index.write_text(json.dumps({"size": len(content)}), encoding="utf-8")
            with patch.object(zipfile.ZipFile, "testzip", side_effect=AssertionError("metadata ran CRC")):
                with patch.object(zipfile, "ZipFile", side_effect=AssertionError("index not preferred")):
                    self.assertEqual(catalog._files_archive_size(source, 2026, "kml"), len(content))
                index.unlink()
                handler = _FakeHandler()
                catalog.handle(handler, "/api/files", {})
                self.assertEqual(json.loads(handler.wfile.getvalue())["files"][0]["formats"]["kml"]["size"], len(content))
            self.assertNotIn(str(archive), catalog._VALID_ARCHIVES)
            for method in ("HEAD", "GET"):
                handler = _FakeHandler(method)
                catalog.handle(handler, "/api/download", {"year": "2026", "format": "kml"})
                self.assertEqual(handler.status, 503)
            self.assertNotIn(str(archive), catalog._VALID_ARCHIVES)

    def test_known_sizes_index_and_uncached_head(self):
        import zipfile

        root = Path(tempfile.mkdtemp(prefix="size-test-", dir=Path(PROJECT_ROOT) / "runtime"))
        source = root / "source.gpkg"
        source.write_bytes(b"source")
        converter = root / "converter.py"
        converter.write_bytes(b"converter")
        calls = []

        def build(path, year, fmt, target):
            calls.append(fmt)
            with zipfile.ZipFile(target, "w") as archive:
                archive.writestr("data", path.read_bytes() + fmt.encode())

        with patch.object(catalog, "_ARCHIVE_ROOT", root / "cache"), \
             patch.object(catalog, "_CONVERTER_PATH", converter), \
             patch.object(catalog, "YEARS", (1954, 2026)), \
             patch.object(catalog, "_delivery", return_value=(source, "R1", None)), \
             patch.object(catalog, "_build_annual_archive", side_effect=build):
            first = _FakeHandler()
            catalog.handle(first, "/api/files", {})
            self.assertEqual([item["formats"] for item in json.loads(first.wfile.getvalue())["files"]], [{}, {}])
            self.assertEqual(calls, [])
            year, fmt, size = catalog._index_next()
            self.assertEqual((year, fmt), (2026, "kml"))
            self.assertEqual(calls, ["kml"])
            self.assertFalse(list((root / "cache").glob("*.zip")))
            first = _FakeHandler()
            catalog.handle(first, "/api/files", {})
            self.assertEqual(json.loads(first.wfile.getvalue())["files"][1]["formats"], {"kml": {"size": size}})
            head = _FakeHandler("HEAD")
            catalog.handle(head, "/api/download", {"year": "2026", "format": "kml"})
            self.assertEqual(head.status, 200)
            self.assertEqual(int(head.header("Content-Length")), size)
            self.assertEqual(head.wfile.getvalue(), b"")
            response = _FakeHandler()
            catalog.handle(response, "/api/download", {"year": "2026", "format": "kml"})
            self.assertEqual(len(response.wfile.getvalue()), size)
            self.assertEqual(catalog._index_next()[:2], (1954, "kml"))
            source.write_bytes(b"changed source")
            self.assertIsNone(catalog._known_archive_size(source, 2026, "kml"))

    def test_index_mismatch_rejects_first_head_and_uses_actual_cache(self):
        import zipfile

        root = Path(tempfile.mkdtemp(prefix="size-mismatch-", dir=Path(PROJECT_ROOT) / "runtime"))
        source, converter = root / "source.gpkg", root / "converter.py"
        source.write_bytes(b"source")
        converter.write_bytes(b"converter")
        def build(path, year, fmt, target):
            with zipfile.ZipFile(target, "w") as archive:
                archive.writestr("data", b"actual")
        with patch.object(catalog, "_ARCHIVE_ROOT", root / "cache"), \
             patch.object(catalog, "_CONVERTER_PATH", converter), \
             patch.object(catalog, "_delivery", return_value=(source, "R1", None)), \
             patch.object(catalog, "_build_annual_archive", side_effect=build):
            key = catalog._size_index_key(source, 2026, "kml")
            index = root / "cache" / "size-index" / (key + ".json")
            index.parent.mkdir(parents=True)
            index.write_text('{"size": 1}', encoding="utf-8")
            head = _FakeHandler("HEAD")
            catalog.handle(head, "/api/download", {"year": "2026", "format": "kml"})
            self.assertEqual(head.status, 503)
            self.assertNotEqual(catalog._known_archive_size(source, 2026, "kml"), 1)
            head = _FakeHandler("HEAD")
            catalog.handle(head, "/api/download", {"year": "2026", "format": "kml"})
            self.assertEqual(head.status, 200)
            self.assertEqual(int(head.header("Content-Length")), catalog._known_archive_size(source, 2026, "kml"))

    def test_formats_cache_head_and_concurrency(self):
        import concurrent.futures
        import zipfile

        runtime = Path(PROJECT_ROOT) / "runtime"
        runtime.mkdir(exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix="archive-test-", dir=runtime))
        source = root / "source.gpkg"
        source.write_bytes(b"reviewed source")
        converter = root / "annual_formats.py"
        converter.write_bytes(b"version 1")
        calls = []

        def build(path, year, fmt, target):
            calls.append((path, year, fmt, target))
            with zipfile.ZipFile(target, "w") as archive:
                archive.writestr(f"{year}.{fmt}", path.read_bytes())

        with patch.object(catalog, "_ARCHIVE_ROOT", root / "cache"), \
             patch.object(catalog, "_CONVERTER_PATH", converter), \
             patch.object(catalog, "_delivery", return_value=(source, "R2", object())), \
             patch.object(catalog, "_build_annual_archive", side_effect=build):
            def request(fmt=None, method="GET"):
                handler = _FakeHandler(method)
                query = {"year": "1995"}
                if fmt is not None:
                    query["format"] = fmt
                catalog.handle(handler, "/api/download", query)
                return handler

            for fmt in (None, "gpkg"):
                first = request(fmt)
                self.assertEqual(first.status, 200)
                self.assertEqual(first.header("Content-Type"), "application/geopackage+sqlite3")
                self.assertEqual(first.header("X-CTAmap-Version"), "R2")
                self.assertIn("CTAmap_1995_R2.gpkg", first.header("Content-Disposition"))
                self.assertEqual(first.wfile.getvalue(), source.read_bytes())
                head = request(fmt, "HEAD")
                self.assertEqual(head.header("Content-Length"), str(len(first.wfile.getvalue())))
                self.assertEqual(head.wfile.getvalue(), b"")
            self.assertEqual(len(calls), 0)
            for fmt in ("shp", "kml", "geojson"):
                response = request(fmt)
                self.assertEqual(response.status, 200)
                self.assertIn(f"CTAmap_1995_{fmt.upper()}.zip", response.header("Content-Disposition"))
                head = request(fmt, "HEAD")
                self.assertEqual(head.header("Content-Length"), str(len(response.wfile.getvalue())))
                self.assertEqual(head.wfile.getvalue(), b"")
                with zipfile.ZipFile(io.BytesIO(response.wfile.getvalue())) as archive:
                    self.assertEqual(archive.read(f"1995.{fmt}"), b"reviewed source")
            self.assertTrue(all(call[0] == source and call[1] == 1995 for call in calls))
            self.assertEqual(request("bad").status, 400)
            error = request("bad", "HEAD")
            self.assertEqual(error.status, 400)
            self.assertEqual(error.wfile.getvalue(), b"")
            source.write_bytes(b"new reviewed source")
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
                responses = list(executor.map(lambda _: request("shp"), range(8)))
            self.assertTrue(all(response.status == 200 for response in responses))
            self.assertEqual(sum(call[2] == "shp" for call in calls), 2)
            old_stat = converter.stat()
            converter.write_bytes(b"version 2")
            os.utime(converter, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
            self.assertEqual(request("shp").status, 200)
            self.assertEqual(request("shp").status, 200)
            self.assertEqual(sum(call[2] == "shp" for call in calls), 3)

    def test_converter_change_during_build_is_not_cached(self):
        import zipfile

        root = Path(tempfile.mkdtemp(prefix="converter-test-", dir=Path(PROJECT_ROOT) / "runtime"))
        source, converter = root / "source.gpkg", root / "annual_formats.py"
        source.write_bytes(b"source")
        converter.write_bytes(b"version 1")

        def build(path, year, fmt, target):
            with zipfile.ZipFile(target, "w") as archive:
                archive.writestr("data.shp", b"data")
            converter.write_bytes(b"version 2")

        with patch.object(catalog, "_ARCHIVE_ROOT", root / "cache"), \
             patch.object(catalog, "_CONVERTER_PATH", converter), \
             patch.object(catalog, "_build_annual_archive", side_effect=build):
            with self.assertRaises(OSError):
                catalog._annual_archive(source, 1995, "shp")
            self.assertFalse(list((root / "cache").glob("[0-9a-f]" * 64 + ".zip")))

    def test_subprocess_ignores_stale_converter_bytecode(self):
        import py_compile
        import zipfile

        root = Path(tempfile.mkdtemp(prefix="converter-process-test-", dir=Path(PROJECT_ROOT) / "runtime"))
        tools = root / "tools"
        tools.mkdir()
        converter = tools / "annual_formats.py"
        source = root / "source.gpkg"
        source.write_bytes(b"source")
        code = ("import zipfile\n"
                "def build_archive(source, year, fmt, target):\n"
                "    with zipfile.ZipFile(target, 'w') as archive:\n"
                "        archive.writestr('data.shp', b'VERSION')\n")
        converter.write_text(code.replace("VERSION", "oldcode"), encoding="utf-8")
        old_stat = converter.stat()
        py_compile.compile(str(converter), doraise=True)
        converter.write_text(code.replace("VERSION", "newcode"), encoding="utf-8")
        os.utime(converter, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        with patch.object(catalog, "_PROJECT_ROOT", root), \
             patch.object(catalog, "_CONVERTER_PATH", converter), \
             patch.object(catalog, "_ARCHIVE_ROOT", root / "cache"):
            result = catalog._annual_archive(source, 1995, "shp")
            with zipfile.ZipFile(result) as archive:
                self.assertEqual(archive.read("data.shp"), b"newcode")

    def test_missing_builder_returns_503(self):
        handler = _FakeHandler()
        with patch.object(catalog, "_delivery", return_value=(Path("source.gpkg"), "R1", None)), \
             patch.object(catalog, "_annual_archive", side_effect=ImportError("missing builder")):
            catalog.handle(handler, "/api/download", {"year": "2000", "format": "shp"})
        self.assertEqual(handler.status, 503)


class FilesManifestCacheTests(unittest.TestCase):
    def test_files_entry_cache_preserves_response_bytes_and_invalidates(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source.gpkg"
            source.write_bytes(b"source-v1")
            converter = root / "annual_formats.py"
            converter.write_bytes(b"converter")

            original_build = catalog._build_files_entry
            calls = {"build": 0}

            def counted_build(*args, **kwargs):
                calls["build"] += 1
                return original_build(*args, **kwargs)

            env = {"CTAMAP_ISLAND_DIR": str(root / "disabled-overlay")}
            with patch.dict(os.environ, env), \
                 patch.object(catalog, "YEARS", (2026,)), \
                 patch.object(catalog, "_delivery", return_value=(source, "R1", None)), \
                 patch.object(catalog, "_ARCHIVE_ROOT", root / "cache"), \
                 patch.object(catalog, "_CONVERTER_PATH", converter), \
                 patch.object(catalog, "LAYERS_MANIFEST_PATH", str(root / "missing-layers.json")), \
                 patch.object(catalog, "LAYERS_OBJECTS_ROOT", str(root / "objects")), \
                 patch.object(catalog, "LAYERS_VERIFICATION_RECORD_PATH", ""), \
                 patch.object(catalog, "_build_files_entry", side_effect=counted_build):
                first = _FakeHandler()
                catalog.handle(first, "/api/files", {})
                self.assertEqual(first.status, 200)
                self.assertEqual(calls["build"], 1)
                self.assertEqual(
                    json.loads(first.wfile.getvalue()),
                    {
                        "precision": "native",
                        "files": [{
                            "year": 2026,
                            "bytes": len(b"source-v1"),
                            "version": "R1",
                            "source": "R1",
                            "precision": "native",
                            "url": "/api/download?year=2026",
                            "formats": {},
                        }],
                    },
                )
                first_bytes = first.wfile.getvalue()

                second = _FakeHandler()
                catalog.handle(second, "/api/files", {})
                self.assertEqual(second.status, 200)
                self.assertEqual(second.wfile.getvalue(), first_bytes)
                self.assertEqual(calls["build"], 1)

                # 单年入口命中同一条目，响应字节与全清单一致。
                one = _FakeHandler()
                catalog.handle(one, "/api/files", {"year": "2026"})
                self.assertEqual(one.status, 200)
                self.assertEqual(one.wfile.getvalue(), first_bytes)
                self.assertEqual(calls["build"], 1)

                # 源件替换后失效并生成新字节/大小，不返回旧条目。
                source.write_bytes(b"source-v2-longer")
                changed = _FakeHandler()
                catalog.handle(changed, "/api/files", {})
                self.assertEqual(changed.status, 200)
                self.assertEqual(calls["build"], 2)
                self.assertNotEqual(changed.wfile.getvalue(), first_bytes)
                self.assertEqual(
                    json.loads(changed.wfile.getvalue())["files"][0]["bytes"],
                    len(b"source-v2-longer"),
                )

                # 新出现的离线大小索引必须立即可见，随后变更也会失效。
                index = root / "cache" / "size-index" / (
                    catalog._size_index_key(source, 2026, "kml") + ".json"
                )
                index.parent.mkdir(parents=True)
                index.write_text('{"size": 123}', encoding="utf-8")
                indexed = _FakeHandler()
                catalog.handle(indexed, "/api/files", {})
                self.assertEqual(indexed.status, 200)
                self.assertEqual(calls["build"], 3)
                self.assertEqual(
                    json.loads(indexed.wfile.getvalue())["files"][0]["formats"],
                    {"kml": {"size": 123}},
                )

                index.write_text('{"size": 4567}', encoding="utf-8")
                reindexed = _FakeHandler()
                catalog.handle(reindexed, "/api/files", {})
                self.assertEqual(reindexed.status, 200)
                self.assertEqual(calls["build"], 4)
                self.assertEqual(
                    json.loads(reindexed.wfile.getvalue())["files"][0]["formats"],
                    {"kml": {"size": 4567}},
                )

    def test_files_entry_cache_tracks_layer_manifest_and_objects(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source.gpkg"
            source.write_bytes(b"source")
            converter = root / "annual_formats.py"
            converter.write_bytes(b"converter")
            objects_root = root / "objects"
            payloads = {
                "gpkg": b"layer-gpkg",
                "shp": b"layer-shp",
                "kml": b"layer-kml",
                "geojson": b"layer-geojson",
            }
            objects = {}
            for fmt, data in payloads.items():
                key = catalog._expected_layer_object_key("province", 2026, fmt, "province-v1")
                path = objects_root / key
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                objects[fmt] = {"key": key, "bytes": len(data), "sha256": "a" * 64}
            manifest_path = root / "layers-manifest.json"

            def write_manifest(version):
                manifest_path.write_text(
                    json.dumps(
                        {
                            "schemaVersion": 2,
                            "version": version,
                            "years": {
                                "2026": {
                                    "layers": {
                                        "province": {
                                            "objects": objects,
                                            "sourceSha256": "b" * 64,
                                            "materialVersion": "province-v1",
                                            "label": "省级",
                                            "geometryType": "MultiPolygon",
                                            "sourceVersion": "R1",
                                        }
                                    }
                                }
                            },
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )

            write_manifest("layer-native-v1")
            original_build = catalog._build_files_entry
            calls = {"build": 0}

            def counted_build(*args, **kwargs):
                calls["build"] += 1
                return original_build(*args, **kwargs)

            env = {"CTAMAP_ISLAND_DIR": str(root / "disabled-overlay")}
            with patch.dict(os.environ, env), \
                 patch.object(catalog, "YEARS", (2026,)), \
                 patch.object(catalog, "_delivery", return_value=(source, "R1", None)), \
                 patch.object(catalog, "_ARCHIVE_ROOT", root / "cache"), \
                 patch.object(catalog, "_CONVERTER_PATH", converter), \
                 patch.object(catalog, "LAYERS_MANIFEST_PATH", str(manifest_path)), \
                 patch.object(catalog, "LAYERS_OBJECTS_ROOT", str(objects_root)), \
                 patch.object(catalog, "LAYERS_VERIFICATION_RECORD_PATH", ""), \
                 patch.object(catalog, "_build_files_entry", side_effect=counted_build):
                first = _FakeHandler()
                catalog.handle(first, "/api/files", {})
                self.assertEqual(first.status, 200)
                self.assertEqual(calls["build"], 1)
                first_bytes = first.wfile.getvalue()
                layer = json.loads(first_bytes)["files"][0]["layers"]["province"]
                self.assertEqual(layer["version"], "layer-native-v1")
                self.assertEqual(layer["bytes"], len(payloads["gpkg"]))
                self.assertEqual(
                    {fmt: meta["size"] for fmt, meta in layer["formats"].items()},
                    {fmt: len(data) for fmt, data in payloads.items()},
                )

                second = _FakeHandler()
                catalog.handle(second, "/api/files", {})
                self.assertEqual(second.status, 200)
                self.assertEqual(second.wfile.getvalue(), first_bytes)
                self.assertEqual(calls["build"], 1)

                # 图层清单内容变化 -> 旧条目失效，新版本号出现在响应中。
                write_manifest("layer-native-v2-changed")
                manifest_changed = _FakeHandler()
                catalog.handle(manifest_changed, "/api/files", {})
                self.assertEqual(manifest_changed.status, 200)
                self.assertEqual(calls["build"], 2)
                layer = json.loads(manifest_changed.wfile.getvalue())["files"][0]["layers"]["province"]
                self.assertEqual(layer["version"], "layer-native-v2-changed")

                # 图层对象大小变化（与清单不一致）必须重建并 503，不得命中旧 200。
                kml_key = objects["kml"]["key"]
                (objects_root / kml_key).write_bytes(b"layer-kml-more-bytes")
                broken = _FakeHandler()
                catalog.handle(broken, "/api/files", {})
                self.assertEqual(broken.status, 503)
                self.assertEqual(calls["build"], 3)

    def test_layers_manifest_cache_returns_cached_object_and_invalidates(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "layers-manifest.json"
            path.write_text('{"schemaVersion":2,"years":{}}', encoding="utf-8")
            with patch.object(catalog, "LAYERS_MANIFEST_PATH", str(path)):
                first = catalog._layers_manifest()
                second = catalog._layers_manifest()
                self.assertIs(first, second)
                path.write_text('{"schemaVersion":2,"years":{},"extra":1}', encoding="utf-8")
                third = catalog._layers_manifest()
                self.assertIsNot(first, third)
                self.assertEqual(third.get("extra"), 1)


if __name__ == "__main__":
    unittest.main()
