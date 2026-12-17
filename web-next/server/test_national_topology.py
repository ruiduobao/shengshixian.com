"""全国视图拓扑叠加回归测试：简化底图可跳过基线校验，单省仍严格。"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SERVER_DIR)
for _path in (SERVER_DIR, PROJECT_ROOT):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import catalog  # noqa: E402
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


class NationalTopologyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db_path = self.root / "proposals.sqlite"
        env = patch.dict(
            os.environ,
            {
                "CTAMAP_ISLAND_DIR": str(self.root / "disabled"),
                "CTAMAP_PROPOSALS_DB": str(self.db_path),
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    @staticmethod
    def _marker_polygon():
        return {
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

    def _get(self, query):
        handler = _FakeHandler()
        handled = catalog.handle(handler, "/api/features", query)
        self.assertTrue(handled)
        payload = json.loads(handler.wfile.getvalue().decode("utf-8"))
        return handler.status, payload

    def _seed_mismatched_scope(self, level="county", province="530000"):
        baseline = catalog.load_features(2026, level, "all")
        group = [
            feature
            for feature in baseline
            if feature["properties"]["provinceCode"] == province
        ]
        self.assertTrue(group)
        original = group[0]
        fid = original["properties"]["featureId"]
        marker = self._marker_polygon()
        stored = {
            "type": "Feature",
            "properties": dict(original["properties"], version=99, ignored="drop"),
            "geometry": marker,
        }
        scope = (2026, level, province)
        with closing(topology._connect()) as db:
            # 模拟全国简化底图与单省 edit-layer 底图不同：写入不匹配的底图摘要。
            db.execute(
                "INSERT INTO local_topology_bases VALUES(?,?,?,?)",
                (*scope, topology._digest([])),
            )
            db.execute(
                "INSERT INTO local_topology_features VALUES(?,?,?,?,?,?,?)",
                (
                    *scope,
                    fid,
                    json.dumps(stored, ensure_ascii=False),
                    2,
                    "[]",
                ),
            )
            db.execute(
                "INSERT INTO local_topology_proposals"
                "(author,year,level,province,reason,source,status,changes,neighbors,old_neighbors,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "tester",
                    *scope,
                    "测试提案",
                    "test",
                    "accepted",
                    json.dumps(
                        [{"id": fid, "before": original, "after": stored, "version": 1}],
                        ensure_ascii=False,
                    ),
                    "{}",
                    "{}",
                    "2026-01-01T00:00:00Z",
                ),
            )
            db.commit()
        return baseline, group, original, fid, marker

    def test_national_overlay_skips_base_check_but_single_province_is_strict(self):
        baseline, group, original, fid, marker = self._seed_mismatched_scope()

        status, payload = self._get(
            {"year": "2026", "level": "county", "province": "all"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload.get("type"), "FeatureCollection")
        self.assertEqual(len(payload["features"]), len(baseline))
        by_id = {
            feature["properties"]["featureId"]: feature
            for feature in payload["features"]
        }
        self.assertEqual(by_id[fid]["geometry"], marker)
        self.assertEqual(by_id[fid]["properties"], original["properties"])
        self.assertEqual(set(by_id[fid]["properties"]), PROPERTY_FIELDS)
        self.assertNotIn("version", by_id[fid]["properties"])

        # 单省 overlay 默认仍校验底图摘要。
        with self.assertRaisesRegex(FileExistsError, "拓扑底图已变化"):
            topology.overlay_features(
                2026, "county", "530000", group, include_version=False
            )
        # 单省 API 对外表现为 503，不会静默忽略错误。
        single_status, single_payload = self._get(
            {"year": "2026", "level": "county", "province": "530000"}
        )
        self.assertEqual(single_status, 503)
        self.assertIn("error", single_payload)

    def test_validate_base_false_skips_legacy_base_requirement(self):
        baseline = catalog.load_features(2026, "county", "all")
        group = [
            feature
            for feature in baseline
            if feature["properties"]["provinceCode"] == "650000"
        ]
        self.assertTrue(group)
        original = group[0]
        fid = original["properties"]["featureId"]
        marker = self._marker_polygon()
        stored = {
            "type": "Feature",
            "properties": dict(original["properties"]),
            "geometry": marker,
        }
        scope = (2026, "county", "650000")
        with closing(topology._connect()) as db:
            # 没有底图摘要的旧拓扑行，默认应拒绝。
            db.execute(
                "INSERT INTO local_topology_features VALUES(?,?,?,?,?,?,?)",
                (
                    *scope,
                    fid,
                    json.dumps(stored, ensure_ascii=False),
                    1,
                    "[]",
                ),
            )
            db.commit()

        with self.assertRaisesRegex(FileExistsError, "缺少底图指纹"):
            topology.overlay_features(2026, "county", "650000", group, include_version=False)

        result = topology.overlay_features(
            2026,
            "county",
            "650000",
            group,
            include_version=False,
            validate_base=False,
        )
        by_id = {feature["properties"]["featureId"]: feature for feature in result}
        self.assertEqual(by_id[fid]["geometry"], marker)
        self.assertEqual(by_id[fid]["properties"], original["properties"])


if __name__ == "__main__":
    unittest.main()
