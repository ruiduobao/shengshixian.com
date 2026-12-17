"""serve.py 新站 /changes/ 路由与静态事件文件回归测试。"""

from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

import serve  # noqa: E402

NEW_HOME = '<!doctype html><div id="app">NEW HOME APP</div>'
DIST_CHANGES = '<!doctype html><div id="app">DIST CHANGES ROUTE</div>'
EVENT_JSON = '{"changes":[{"id":"new-event"}],"years":[1980,2026]}'
LEGACY_HTML = "<!doctype html><div>LEGACY CHANGES HTML</div>"
LEGACY_JSON = '{"changes":[{"id":"legacy-event"}]}'
LEGACY_DIFF_JSON = '{"year":1950,"changes":[{"id":"legacy-diff"}]}'


class ServeChangesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.dist = self.root / "dist"
        self.legacy = self.root / "legacy"

        self._write(self.dist / "index.html", NEW_HOME)
        self._write(self.dist / "changes" / "index.json", EVENT_JSON)

        # 同名旧站路径用于验证新路由优先，且事件文件不会回退到旧站。
        self._write(self.legacy / "index.html", "<!doctype html>LEGACY HOME</div>")
        self._write(self.legacy / "changes" / "index.html", LEGACY_HTML)
        self._write(self.legacy / "changes" / "index.json", LEGACY_JSON)
        self._write(
            self.legacy / "changes" / "diffs" / "1950.json", LEGACY_DIFF_JSON
        )
        self._write(self.legacy / "changes.html", "<!doctype html>LEGACY CHANGES HTML PAGE")
        self._write(self.legacy / "old" / "index.html", "<!doctype html>LEGACY OLD PAGE")
        self._write(self.legacy / "old-article.html", "<!doctype html>LEGACY OLD ARTICLE")

        log = serve.LogSink(None, quiet=True)
        modules = serve.ModuleRegistry(
            self.root / "server", log, reload_enabled=False, disabled=True
        )
        self.server = serve.PreviewServer(
            ("127.0.0.1", 0),
            site_root=self.root,
            dist_root=self.dist,
            legacy_root=self.legacy,
            modules=modules,
            log=log,
            max_body=serve.DEFAULT_MAX_BODY,
        )
        self.addCleanup(self._close_server)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self.thread.start()

    @staticmethod
    def _write(path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def _close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, path: str, method: str = "GET", headers: dict | None = None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, headers=headers or {})
            response = connection.getresponse()
            body = response.read()
            return response.status, response.headers, body
        finally:
            connection.close()

    def test_download_rejects_duplicate_year_and_format(self):
        import catalog

        source = self.root / "source.gpkg"
        source.write_bytes(b"gpkg fixture")
        seen = []

        def dispatch(handler, path, query):
            seen.append((path, query.copy()))
            return "catalog" if catalog.handle(handler, path, query) else None

        cases = (
            ("year=2000&year=2000", "year"),
            ("year=2000&year=2001", "year"),
            ("%79ear=2000&year=", "year"),
            ("year=2000&format=gpkg&format=gpkg", "format"),
            ("year=2000&format=shp&format=gpkg", "format"),
            ("year=2000&%66ormat=&format=gpkg", "format"),
            ("year=2000&year=2001&format=shp&format=kml", "year"),
        )
        with patch.object(self.server.modules, "dispatch", side_effect=dispatch), \
             patch.object(catalog, "_delivery", return_value=(source, "R1", None)) as delivery:
            for query, field in cases:
                for method in ("GET", "HEAD"):
                    with self.subTest(query=query, method=method):
                        status, headers, body = self.request("/api/download/?" + query, method)
                        self.assertEqual(status, 400)
                        if method == "GET":
                            self.assertTrue(json.loads(body)["error"].startswith(field))
                        else:
                            self.assertEqual(body, b"")
            delivery.assert_not_called()
            status, _, body = self.request("/api/download?year=2000&format=gpkg&x=1&x=2")
            self.assertEqual((status, body), (200, b"gpkg fixture"))
            self.assertEqual(seen[-1][1]["x"], "1")
            self.request("/api/catalog?year=2000&year=2001")
            self.assertEqual(seen[-1][1]["year"], "2000")

    def test_features_route_forwards_nationwide_and_invalid_parameters(self):
        import catalog
        import topology

        seen = []
        fake_feature = {
            "type": "Feature",
            "properties": {
                "featureId": "fixture-feature",
                "code": "110101",
                "name": "测试区",
                "level": "county",
                "provinceCode": "110000",
                "provinceName": "北京市",
                "year": 2026,
                "kind": "市辖区",
            },
            "geometry": None,
        }

        def dispatch(handler, path, query):
            seen.append((path, query.copy()))
            return "catalog" if catalog.handle(handler, path, query) else None

        def identity(year, level, province, features, include_version=True, validate_base=True):
            return features

        with patch.object(self.server.modules, "dispatch", side_effect=dispatch), \
             patch.object(catalog, "load_features", return_value=[fake_feature]) as load_features, \
             patch.object(topology, "overlay_features", side_effect=identity) as overlay:
            status, _headers, body = self.request(
                "/api/features?year=2026&level=county&province=all"
            )
            self.assertEqual(status, 200)
            self.assertEqual(
                json.loads(body),
                {"type": "FeatureCollection", "features": [fake_feature]},
            )
            self.assertEqual(seen[-1][0], "/api/features")
            self.assertEqual(
                seen[-1][1],
                {"year": "2026", "level": "county", "province": "all"},
            )
            load_features.assert_called_once_with(2026, "county", "all")
            overlay.assert_called_once_with(
                2026, "county", "110000", [fake_feature],
                include_version=False, validate_base=False,
            )

            # 非下载路由保留重复参数的首值约定，并与全国范围一起转发。
            seen.clear()
            load_features.reset_mock()
            overlay.reset_mock()
            status, _headers, body = self.request(
                "/api/features?year=2025&year=2026&level=prefecture"
                "&province=all&province=110000"
            )
            self.assertEqual(status, 200)
            self.assertEqual(seen[-1][1]["year"], "2025")
            self.assertEqual(seen[-1][1]["province"], "all")
            load_features.assert_called_once_with(2025, "prefecture", "all")
            overlay.assert_called_once_with(
                2025, "prefecture", "110000", [fake_feature],
                include_version=False, validate_base=False,
            )

            # 非法参数在进入数据加载和拓扑叠加前即被拒绝。
            load_features.reset_mock()
            overlay.reset_mock()
            cases = (
                ("year=2026&level=county&province=", "province"),
                ("year=2026&level=county&province=11000", "province"),
                ("year=2026&level=county&province=ALL", "province"),
                ("year=2026&level=town&province=all", "level"),
                ("year=1899&level=county&province=all", "year"),
            )
            for query, field in cases:
                with self.subTest(query=query):
                    status, _headers, body = self.request("/api/features?" + query)
                    self.assertEqual(status, 400)
                    self.assertEqual(set(json.loads(body)), {"error"})
                    self.assertIn(field, json.loads(body)["error"])
            load_features.assert_not_called()
            overlay.assert_not_called()

    def test_changes_is_a_new_vue_route(self):
        for path in (
            "/changes",
            "/changes/",
            "/changes/?q=%E5%8C%97%E4%BA%AC%E5%B8%82",
        ):
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 200)
                self.assertEqual(headers.get("X-CTAmap-Site"), "next")
                self.assertIsNone(headers.get("X-CTAmap-Legacy"))
                self.assertIn(b'id="app"', body)
                self.assertIn(b"NEW HOME APP", body)
                self.assertNotIn(b"LEGACY CHANGES", body)

    def test_dist_route_index_is_preferred_over_spa_fallback(self):
        self._write(self.dist / "changes" / "index.html", DIST_CHANGES)
        status, headers, body = self.request("/changes/")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-CTAmap-Site"), "next")
        self.assertIn(b"DIST CHANGES ROUTE", body)
        self.assertNotIn(b"NEW HOME APP", body)

    def test_changes_index_html_redirects_to_directory(self):
        status, headers, _body = self.request("/changes/index.html?x=1")
        self.assertEqual(status, 308)
        self.assertEqual(headers.get("Location"), "/changes/?x=1")

        # 与现有新站路由一致：index.htm 作为别名直接返回 200，不做规范化跳转。
        status, headers, body = self.request("/changes/index.htm?x=1")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-CTAmap-Site"), "next")
        self.assertIsNone(headers.get("Location"))
        self.assertIn(b"NEW HOME APP", body)

    def test_changes_event_json_is_static_and_not_redirected(self):
        status, headers, body = self.request("/changes/index.json")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/json; charset=utf-8")
        self.assertEqual(headers.get("X-CTAmap-Site"), "next")
        self.assertIsNone(headers.get("Location"))
        self.assertIsNone(headers.get("X-CTAmap-Legacy"))
        self.assertEqual(body.decode("utf-8"), EVENT_JSON)
        self.assertNotEqual(body.decode("utf-8"), LEGACY_JSON)

        # 查询串不影响静态文件身份，仍直接 200。
        status, _headers, body = self.request("/changes/index.json?x=1")
        self.assertEqual(status, 200)
        self.assertEqual(body.decode("utf-8"), EVENT_JSON)

        status, headers, body = self.request("/changes/index.json", method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/json; charset=utf-8")
        self.assertEqual(int(headers.get("Content-Length")), len(EVENT_JSON.encode("utf-8")))
        self.assertEqual(body, b"")

    def test_every_changes_diff_manifest_1950_to_2026_is_accessible(self):
        for year in range(1950, 2027):
            self._write(
                self.dist / "changes" / "diffs" / f"{year}.json",
                f'{{"year":{year},"changes":[]}}',
            )
        for year in range(1950, 2027):
            with self.subTest(year=year):
                status, headers, body = self.request(
                    f"/changes/diffs/{year}.json"
                )
                self.assertEqual(status, 200)
                self.assertEqual(
                    headers.get("Content-Type"),
                    "application/json; charset=utf-8",
                )
                self.assertEqual(headers.get("X-CTAmap-Site"), "next")
                self.assertIsNone(headers.get("Location"))
                self.assertIsNone(headers.get("X-CTAmap-Legacy"))
                self.assertEqual(
                    body.decode("utf-8"),
                    f'{{"year":{year},"changes":[]}}',
                )

        # 1950 年同时存在旧站同名文件，必须仍返回 dist 新站差异清单。
        status, _headers, body = self.request("/changes/diffs/1950.json")
        self.assertEqual(status, 200)
        self.assertEqual(body.decode("utf-8"), '{"year":1950,"changes":[]}')
        self.assertNotIn(b"legacy-diff", body)

        status, _headers, body = self.request("/changes/diffs/2026.json?x=1")
        self.assertEqual(status, 200)
        self.assertEqual(body.decode("utf-8"), '{"year":2026,"changes":[]}')

        status, headers, body = self.request(
            "/changes/diffs/1950.json", method="HEAD"
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/json; charset=utf-8")
        self.assertEqual(body, b"")

    def test_invalid_or_missing_changes_diff_does_not_redirect_or_fallback(self):
        # 即使 dist 存在范围外文件也不应提供；也不能落到旧站或首页。
        for year in (1949, 2027):
            self._write(
                self.dist / "changes" / "diffs" / f"{year}.json",
                f'{{"year":{year}}}',
            )
        for path in (
            "/changes/diffs/1949.json",
            "/changes/diffs/2027.json",
            "/changes/diffs/195.json",
            "/changes/diffs/19500.json",
            "/changes/diffs/1950.json/",
            "/changes/diffs/1950.JSON",
            "/changes/diffs/1950.json/extra",
            # 旧站存在 1950 文件，但 dist 未提供时仍须 404。
            "/changes/diffs/1950.json",
        ):
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 404)
                self.assertIsNone(headers.get("Location"))
                self.assertNotIn(b"NEW HOME APP", body)
                self.assertNotIn(b"legacy-diff", body)

    def test_missing_changes_json_does_not_fallback_or_redirect(self):
        (self.dist / "changes" / "index.json").unlink()
        status, headers, body = self.request("/changes/index.json")
        self.assertEqual(status, 404)
        self.assertIsNone(headers.get("Location"))
        self.assertNotIn(b"NEW HOME APP", body)
        self.assertNotIn(b"new-event", body)
        self.assertNotIn(b"legacy-event", body)

    def test_new_and_legacy_urls_stay_isolated(self):
        # 旧站 /changes.html 仍按旧站镜像提供，不进入新站 Vue 路由。
        status, headers, body = self.request("/changes.html")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-CTAmap-Legacy"), "1")
        self.assertIsNone(headers.get("X-CTAmap-Site"))
        self.assertIn(b"LEGACY CHANGES HTML PAGE", body)
        self.assertNotIn(b'id="app"', body)

        # /changes/ 命名空间中的未知路径不回退到新站首页，也不落入旧站镜像。
        self._write(
            self.legacy / "changes" / "not-a-route",
            "<!doctype html>LEGACY UNKNOWN CHANGES SUBPATH",
        )
        status, headers, body = self.request("/changes/not-a-route")
        self.assertEqual(status, 404)
        self.assertNotIn(b"NEW HOME APP", body)
        self.assertNotIn(b"LEGACY UNKNOWN CHANGES SUBPATH", body)

        # 普通旧站目录/文章仍按原行为提供。
        status, headers, _body = self.request("/old?x=1")
        self.assertEqual(status, 308)
        self.assertEqual(headers.get("Location"), "/old/?x=1")
        status, headers, body = self.request("/old/")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-CTAmap-Legacy"), "1")
        self.assertIn(b"LEGACY OLD PAGE", body)
        status, headers, body = self.request("/old-article.html")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-CTAmap-Legacy"), "1")
        self.assertIn(b"LEGACY OLD ARTICLE", body)


if __name__ == "__main__":
    unittest.main()
