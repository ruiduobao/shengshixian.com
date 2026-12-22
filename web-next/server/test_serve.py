"""serve.py 新站 /changes/ 路由与静态事件文件回归测试。"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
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
ANNUAL_1949_REL = "img/years/1949/fig-1949-partition-timeline.png"
ANNUAL_1999_REL = "img/years/1999/annual-1999-macau-820000-prefecture.png"
ANNUAL_2010_REL = "img/years/2010/annual-2010-luxi-mangshi-533103-timeline.png"
PUBLIC_IMG_ROOT = Path(__file__).resolve().parents[1] / "public"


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

    @staticmethod
    def _write_bytes(path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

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

    def test_new_page_route_contract_matches_app_and_worker(self):
        self.assertEqual(
            set(serve.NEW_PAGE_NAMES),
            {
                "atlas", "download", "edit", "guide", "review", "admin",
                "compare", "changes", "login", "clues",
            },
        )
        self.assertEqual(
            set(serve.PRIVATE_NEW_PAGE_NAMES),
            {"review", "admin", "login", "clues"},
        )

        web_next = Path(__file__).resolve().parents[1]
        worker_src = (web_next / "cloud" / "worker.mjs").read_text(encoding="utf-8")
        new_pages = re.search(r"const NEW_PAGES = new Set\(\[([^\]]*)\]\)", worker_src)
        private_pages = re.search(
            r"const PRIVATE_NEW_PAGES = new Set\(\[([^\]]*)\]\)", worker_src
        )
        self.assertIsNotNone(new_pages)
        self.assertIsNotNone(private_pages)
        self.assertEqual(
            set(serve.NEW_PAGE_NAMES),
            set(re.findall(r"'([^']+)'", new_pages.group(1))),
        )
        self.assertEqual(
            set(serve.PRIVATE_NEW_PAGE_NAMES),
            set(re.findall(r"'([^']+)'", private_pages.group(1))),
        )
        app_src = (web_next / "src" / "App.vue").read_text(encoding="utf-8")
        self.assertRegex(app_src, r"'/admin'\s*:\s*'AdminPublish'")

    def test_admin_route_is_private_noindex_and_no_store(self):
        # 旧站同名路径不得抢占新站 /admin/ 路由。
        self._write(
            self.legacy / "admin" / "index.html",
            "<!doctype html>LEGACY ADMIN SHOULD NOT BE SERVED</div>",
        )
        for path in ("/admin", "/admin/", "/admin?x=1", "/admin/index.htm"):
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 200)
                self.assertEqual(headers.get("X-CTAmap-Site"), "next")
                self.assertEqual(headers.get("X-Robots-Tag"), "noindex, nofollow")
                self.assertEqual(headers.get("Cache-Control"), "no-store")
                self.assertIsNone(headers.get("X-CTAmap-Legacy"))
                self.assertIn(b"NEW HOME APP", body)
                self.assertNotIn(b"LEGACY ADMIN", body)

        status, headers, _body = self.request("/admin/index.html?x=1")
        self.assertEqual(status, 308)
        self.assertEqual(headers.get("Location"), "/admin/?x=1")

        self._write(
            self.dist / "admin" / "index.html",
            '<!doctype html><div id="app">DIST ADMIN ROUTE</div>',
        )
        status, headers, body = self.request("/admin/")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Robots-Tag"), "noindex, nofollow")
        self.assertIn(b"DIST ADMIN ROUTE", body)
        self.assertNotIn(b"NEW HOME APP", body)

        for name in sorted(serve.PRIVATE_NEW_PAGE_NAMES):
            with self.subTest(private_page=name):
                status, headers, body = self.request(f"/{name}/")
                self.assertEqual(status, 200)
                self.assertEqual(headers.get("X-CTAmap-Site"), "next")
                self.assertEqual(headers.get("X-Robots-Tag"), "noindex, nofollow")
                self.assertEqual(headers.get("Cache-Control"), "no-store")
                self.assertIn(b'id="app"', body)

        status, headers, body = self.request("/atlas/")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-CTAmap-Site"), "next")
        self.assertIsNone(headers.get("X-Robots-Tag"))
        self.assertIn(b"NEW HOME APP", body)

    def test_unknown_routes_return_noindex_404_without_spa_or_legacy_fallback(self):
        # 已知新站路由命名空间下的未知子路径不得落到旧站镜像。
        for path in ("/admin/unknown", "/atlas/unknown", "/changes/unknown"):
            with self.subTest(path=path):
                self._write(
                    self.legacy / path.lstrip("/"),
                    "<!doctype html>LEGACY UNKNOWN SHOULD NOT BE SERVED",
                )
                status, headers, body = self.request(path)
                self.assertEqual(status, 404)
                self.assertEqual(headers.get("X-Robots-Tag"), "noindex, nofollow")
                self.assertIn(b'<meta name="robots" content="noindex,nofollow">', body)
                self.assertNotIn(b"NEW HOME APP", body)
                self.assertNotIn(b"LEGACY UNKNOWN", body)
                self.assertNotIn(b'id="app"', body)

        for path in ("/nope", "/some/deep/path"):
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 404)
                self.assertEqual(headers.get("X-Robots-Tag"), "noindex, nofollow")
                self.assertIn(b'<meta name="robots" content="noindex,nofollow">', body)
                self.assertNotIn(b"NEW HOME APP", body)
                self.assertNotIn(b'id="app"', body)

        status, headers, body = self.request("/api/admin/publish")
        self.assertEqual(status, 404)
        self.assertEqual(headers.get("Content-Type"), "application/json; charset=utf-8")
        self.assertEqual(json.loads(body)["error"], "接口不存在")

    def test_forbidden_requests_return_403_without_noindex_leak(self):
        status, headers, body = self.request("/%2e%2e/server/serve.py")
        self.assertEqual(status, 403)
        self.assertEqual(headers.get("X-Robots-Tag"), "noindex, nofollow")
        self.assertIn(b'<meta name="robots" content="noindex,nofollow">', body)
        self.assertNotIn(b"NEW HOME APP", body)

        status, headers, body = self.request("/", headers={"Host": "evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["error"], "仅允许本机访问")

        status, _headers, body = self.request(
            "/admin/", headers={"Sec-Fetch-Site": "cross-site"}
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["error"], "拒绝跨站请求")

        status, _headers, body = self.request(
            "/admin/", headers={"Origin": "https://evil.example"}
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["error"], "拒绝跨站请求")

    def test_compat_route_map_aliases_survive_and_preserve_query(self):
        # C17: admin/namespace additions must not disturb the existing compat alias table.
        self._write(
            self.root / "compat" / "legacy-route-map.json",
            json.dumps({
                "version": 1,
                "aliases": [
                    {"from": "/blog/index.html", "to": "/blog/", "status": 308},
                    {"from": "/01.CTAmap/7.数据下载.html", "to": "/pages/d35ae5/", "status": 301},
                ],
            }, ensure_ascii=False),
        )
        status, headers, body = self.request("/blog/index.html?x=1")
        self.assertEqual(status, 308)
        self.assertEqual(headers.get("Location"), "/blog/?x=1")
        self.assertNotIn(b"NEW HOME APP", body)
        status, headers, body = self.request(
            "/01.CTAmap/7.%E6%95%B0%E6%8D%AE%E4%B8%8B%E8%BD%BD.html?y=2"
        )
        self.assertEqual(status, 301)
        self.assertEqual(headers.get("Location"), "/pages/d35ae5/?y=2")
        self.assertNotIn(b"NEW HOME APP", body)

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

    def test_relations_static_files_come_only_from_explicit_external_root(self):
        source_version = "a" * 64
        shard_rel = "by-year/2026/110000.json"
        shard_json = json.dumps({
            "schema": "ctamap.public-parent-relation.compact.v1",
            "year": 2026,
            "provinceFeatureId": "prov-2026",
            "sourceVersionId": source_version,
            "prefectures": {},
            "counties": {},
        }, separators=(",", ":"))
        shard_raw = shard_json.encode("utf-8")
        index_json = json.dumps({
            "schema": "ctamap.public-parent-relation-index.v2",
            "sourceVersionId": source_version,
            "years": {
                "2026": {
                    "110000": {
                        "key": shard_rel,
                        "bytes": len(shard_raw),
                        "sha256": hashlib.sha256(shard_raw).hexdigest(),
                        "provinceFeatureId": "prov-2026",
                    }
                }
            },
        }, separators=(",", ":"))
        relations = self.root / "external-relations"
        self._write(relations / "index.json", index_json)
        self._write(relations / shard_rel, shard_json)
        # dist/legacy 同名副本不得被隐式挂接。
        self._write(self.dist / "relations" / "index.json", LEGACY_JSON)
        self._write(self.legacy / "relations" / "index.json", LEGACY_JSON)

        index_sha = hashlib.sha256(index_json.encode("utf-8")).hexdigest()
        with patch.dict(os.environ, {
            "CTAMAP_RELATIONS_ROOT": "",
            "CTAMAP_RELATIONS_SOURCE_VERSION_ID": "",
            "CTAMAP_RELATIONS_INDEX_SHA256": "",
        }, clear=False):
            self.server.relations_root = None
            self.server.relations_source_version = source_version
            status, headers, body = self.request("/relations/index.json")
            self.assertEqual(status, 404)
            self.assertIsNone(headers.get("Location"))
            self.assertNotIn(b"NEW HOME APP", body)
            self.assertNotIn(b"legacy-event", body)

            # 配置根但缺少 sourceVersionId pin 时必须失败关闭（真实反例）。
            self.server.relations_root = relations
            self.server.relations_source_version = None
            status, headers, body = self.request("/relations/index.json")
            self.assertEqual(status, 404)
            self.assertNotIn(b"NEW HOME APP", body)
            self.assertNotIn(str(relations).encode("utf-8"), body)

            # pin 不匹配或非法时同样 404。
            for bad_version in ("b" * 64, "not-a-sha"):
                with self.subTest(bad_version=bad_version):
                    self.server.relations_source_version = bad_version
                    status, _headers, body = self.request("/relations/" + shard_rel)
                    self.assertEqual(status, 404)
                    self.assertNotIn(b"NEW HOME APP", body)

            self.server.relations_source_version = source_version
            # 可选 index.json sha pin 不匹配时 404，匹配时恢复 200。
            self.server.relations_index_sha256 = "0" * 64
            status, _headers, body = self.request("/relations/index.json")
            self.assertEqual(status, 404)
            self.assertNotIn(b"NEW HOME APP", body)
            self.server.relations_index_sha256 = index_sha

            status, headers, body = self.request("/relations/index.json")
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("Content-Type"), "application/json; charset=utf-8")
            self.assertEqual(headers.get("X-CTAmap-Site"), "next")
            self.assertIsNone(headers.get("X-CTAmap-Legacy"))
            self.assertIsNone(headers.get("Location"))
            self.assertEqual(body.decode("utf-8"), index_json)

            status, headers, body = self.request("/relations/" + shard_rel)
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("X-CTAmap-Site"), "next")
            self.assertEqual(body.decode("utf-8"), shard_json)

            status, headers, body = self.request("/relations/" + shard_rel, method="HEAD")
            self.assertEqual(status, 200)
            self.assertEqual(int(headers.get("Content-Length")), len(shard_raw))
            self.assertEqual(body, b"")

            for path in (
                "/relations",
                "/relations/",
                "/relations/index.json/",
                "/relations//index.json",
                "/relations/by-year/2026/999999.json",
            ):
                with self.subTest(path=path):
                    status, headers, body = self.request(path)
                    self.assertEqual(status, 404)
                    self.assertIsNone(headers.get("Location"))
                    self.assertNotIn(b"NEW HOME APP", body)
                    self.assertNotIn(b"legacy-event", body)

            status, headers, _body = self.request("/relations/index.json", method="POST")
            self.assertEqual(status, 404)
            self.assertIsNone(headers.get("Location"))

            # 环境变量根 + pin 也能明确配置并工作。
            self.server.relations_root = None
            self.server.relations_source_version = None
            self.server.relations_index_sha256 = None
            with patch.dict(os.environ, {
                "CTAMAP_RELATIONS_ROOT": str(relations),
                "CTAMAP_RELATIONS_SOURCE_VERSION_ID": source_version,
                "CTAMAP_RELATIONS_INDEX_SHA256": index_sha,
            }, clear=False):
                status, _headers, body = self.request("/relations/index.json")
                self.assertEqual(status, 200)
                self.assertEqual(body.decode("utf-8"), index_json)

            # 分片缺失或 pin 不符时失败关闭。
            self.server.relations_root = relations
            self.server.relations_source_version = source_version
            self.server.relations_index_sha256 = index_sha
            (relations / shard_rel).write_text(shard_json + " ", encoding="utf-8")
            status, headers, body = self.request("/relations/" + shard_rel)
            self.assertEqual(status, 404)
            self.assertNotIn(b"NEW HOME APP", body)
            self.assertNotIn(str(relations).encode("utf-8"), body)

    def test_annual_referenced_images_served_from_dist_pin_and_no_legacy_masking(self):
        macau = (PUBLIC_IMG_ROOT / ANNUAL_1999_REL).read_bytes()
        fig1949 = (PUBLIC_IMG_ROOT / ANNUAL_1949_REL).read_bytes()
        self.assertEqual(len(macau), 320145)
        self.assertEqual(
            hashlib.sha256(macau).hexdigest(),
            "1b9ad3c411187dbbdf657d5bceb93d6c19656bea11c412037ebe4ad9f1389e33",
        )
        self._write(
            self.dist / "years" / "1999" / "index.html",
            f'<a href="/{ANNUAL_1999_REL}"><img src="/{ANNUAL_1999_REL}"></a>',
        )
        self._write(
            self.dist / "years" / "1949" / "index.html",
            f'<img src="/{ANNUAL_1949_REL}">',
        )
        for rel, data in ((ANNUAL_1999_REL, macau), (ANNUAL_1949_REL, fig1949)):
            self._write_bytes(self.dist / rel, data)
            self._write_bytes(self.legacy / rel, b"STALE LEGACY SAME NAME")
        self._write_bytes(self.legacy / "img" / "PICS" / "old.png", b"LEGACY PICS")

        for rel, data in ((ANNUAL_1999_REL, macau), (ANNUAL_1949_REL, fig1949)):
            for method in ("GET", "HEAD"):
                with self.subTest(rel=rel, method=method):
                    status, headers, body = self.request("/" + rel, method)
                    self.assertEqual(status, 200)
                    self.assertEqual(headers.get("Content-Type"), "image/png")
                    self.assertEqual(int(headers.get("Content-Length")), len(data))
                    self.assertEqual(headers.get("X-CTAmap-Site"), "next")
                    self.assertIsNone(headers.get("X-CTAmap-Legacy"))
                    if method == "GET":
                        self.assertEqual(body, data)
                    else:
                        self.assertEqual(body, b"")

        # 非年度图的旧站 img 路径仍按原 legacy 行为提供。
        status, headers, body = self.request("/img/PICS/old.png")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-CTAmap-Legacy"), "1")
        self.assertEqual(body, b"LEGACY PICS")

    def test_macau_annual_image_missing_or_tampered_does_not_fall_back_to_legacy(self):
        macau = (PUBLIC_IMG_ROOT / ANNUAL_1999_REL).read_bytes()
        self._write(
            self.dist / "years" / "1999" / "index.html",
            f'<img src="/{ANNUAL_1999_REL}">',
        )
        self._write_bytes(self.legacy / ANNUAL_1999_REL, b"STALE LEGACY MACAU")
        asset = self.dist / ANNUAL_1999_REL

        for method in ("GET", "HEAD"):
            with self.subTest(case="missing", method=method):
                status, headers, body = self.request("/" + ANNUAL_1999_REL, method)
                self.assertEqual(status, 404)
                self.assertIsNone(headers.get("X-CTAmap-Legacy"))
                self.assertNotIn(b"STALE LEGACY", body)

        for label, bad_bytes in (
            ("wrong-size", b"WRONG"),
            ("wrong-sha-same-size", b"\x00" * 320145),
        ):
            self._write_bytes(asset, bad_bytes)
            for method in ("GET", "HEAD"):
                with self.subTest(case=label, method=method):
                    status, headers, body = self.request("/" + ANNUAL_1999_REL, method)
                    self.assertEqual(status, 404)
                    self.assertIsNone(headers.get("X-CTAmap-Legacy"))
                    self.assertNotIn(b"STALE LEGACY", body)
                    self.assertNotEqual(body, bad_bytes)

        self._write_bytes(asset, macau)
        status, headers, body = self.request("/" + ANNUAL_1999_REL)
        self.assertEqual(status, 200)
        self.assertEqual(body, macau)

    def test_annual_image_namespace_rejects_unreferenced_adjacent_and_traversal(self):
        self._write(
            self.dist / "years" / "2010" / "index.html",
            "<!doctype html><p>2010 page has no annual figure</p>",
        )
        self._write_bytes(self.dist / ANNUAL_2010_REL, b"UNREFERENCED 2010")
        self._write_bytes(self.legacy / ANNUAL_2010_REL, b"STALE LEGACY 2010")

        self._write_bytes(self.dist / "img" / "years" / "1999" / "another.png", b"DIST ADJACENT")
        self._write_bytes(self.legacy / "img" / "years" / "1999" / "another.png", b"LEGACY ADJACENT")
        self._write_bytes(self.legacy / "img" / "years" / "1999" / "missing.png", b"LEGACY MISSING")

        # 只有文本或 data-src 提及、没有真实 href/src 引用时仍拒绝。
        self._write(
            self.dist / "years" / "2021" / "index.html",
            '<p>/img/years/2021/not-ref.png</p>'
            '<img data-src="/img/years/2021/not-ref.png">',
        )
        self._write_bytes(self.dist / "img" / "years" / "2021" / "not-ref.png", b"DIST NOT REF")
        self._write_bytes(self.legacy / "img" / "years" / "2021" / "not-ref.png", b"LEGACY NOT REF")

        cases = (
            ("/img/years", 404),
            ("/img/years/", 404),
            ("/img/years/1999/", 404),
            ("/img/years/1800/foo.png", 404),
            ("/img/years/2010/annual-2010-luxi-mangshi-533103-timeline.png", 404),
            ("/img/years/1999/another.png", 404),
            ("/img/years/1999/missing.png", 404),
            ("/img/years/2021/not-ref.png", 404),
            (f"/{ANNUAL_1999_REL}/extra", 404),
            ("/img/years/1999/%2e%2e/%2e%2e/server/serve.py", 403),
        )
        for path, expected in cases:
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, expected)
                self.assertIsNone(headers.get("X-CTAmap-Legacy"))
                for forbidden in (
                    b"LEGACY ADJACENT",
                    b"LEGACY MISSING",
                    b"LEGACY NOT REF",
                    b"STALE LEGACY 2010",
                    b"UNREFERENCED 2010",
                ):
                    self.assertNotIn(forbidden, body)

    def test_annual_image_requires_real_img_src_or_a_href_not_comment_script(self):
        refs = (
            ("img/years/2022/real.png", b"DIST REAL IMG"),
            ("img/years/2022/real-link.png", b"DIST REAL LINK"),
        )
        rejected = (
            ("img/years/2022/comment.png", b"DIST COMMENT"),
            ("img/years/2022/script.png", b"DIST SCRIPT"),
            ("img/years/2022/style.png", b"DIST STYLE"),
        )
        self._write(
            self.dist / "years" / "2022" / "index.html",
            '<!-- <img src="/img/years/2022/comment.png"> -->\n'
            '<script>const x = \'<img src="/img/years/2022/script.png">\';</script>\n'
            '<style>/* <a href="/img/years/2022/style.png"> */</style>\n'
            '<img src="/img/years/2022/real.png">\n'
            '<a href="/img/years/2022/real-link.png">x</a>\n',
        )
        for rel, data in refs + rejected:
            self._write_bytes(self.dist / rel, data)
            self._write_bytes(self.legacy / rel, b"LEGACY " + data)

        for rel, _data in rejected:
            with self.subTest(rejected=rel):
                status, headers, body = self.request("/" + rel)
                self.assertEqual(status, 404)
                self.assertIsNone(headers.get("X-CTAmap-Legacy"))
                self.assertNotIn(b"LEGACY", body)
        for rel, data in refs:
            with self.subTest(accepted=rel):
                status, headers, body = self.request("/" + rel)
                self.assertEqual(status, 200)
                self.assertEqual(headers.get("Content-Type"), "image/png")
                self.assertEqual(body, data)

    def test_annual_image_rejects_unicode_year_digits_and_requires_fullmatch(self):
        self._write(self.dist / "years" / "2022" / "index.html", "<p>no figure</p>")
        for value in ("٢٠٢٢", "２０２２"):
            self.assertIsNone(
                serve._ANNUAL_IMAGE_PATH_RE.fullmatch(f"/img/years/{value}/foo.png")
            )
        self.assertIsNone(
            serve._ANNUAL_IMAGE_PATH_RE.fullmatch("/img/years/2022/foo.png\n")
        )
        self.assertIsNotNone(
            serve._ANNUAL_IMAGE_PATH_RE.fullmatch("/img/years/2022/foo.png")
        )
        for path in (
            "/img/years/%D9%A2%D9%A0%D9%A2%D9%A2/foo.png",
            "/img/years/%EF%BC%92%EF%BC%90%EF%BC%92%EF%BC%92/foo.png",
        ):
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 404)
                self.assertIsNone(headers.get("X-CTAmap-Legacy"))
                self.assertNotIn(b"UnicodeEncodeError", body)

    def test_annual_image_rejects_symlink_outside_dist(self):
        rel = "img/years/2020/escape.png"
        self._write(
            self.dist / "years" / "2020" / "index.html",
            f'<img src="/{rel}">',
        )
        outside = self.root / "outside-annual.png"
        outside.write_bytes(b"OUTSIDE SECRET")
        link = self.dist / rel
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        status, headers, body = self.request("/" + rel)
        self.assertEqual(status, 403)
        self.assertIsNone(headers.get("X-CTAmap-Legacy"))
        self.assertNotIn(b"OUTSIDE SECRET", body)


if __name__ == "__main__":
    unittest.main()
