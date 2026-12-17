"""topology 拓扑叠加回归测试：范围校验、版本、新增/删除、底图指纹与分省隔离。"""

from __future__ import annotations

import json
import os
import sqlite3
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


class TopologyOverlayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "proposals.sqlite"
        self.env = patch.dict(
            os.environ,
            {
                "CTAMAP_PROPOSALS_DB": str(self.db_path),
                "CTAMAP_REVIEW_SECRET_FILE": str(self.root / "review_secret.txt"),
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    @staticmethod
    def _polygon(marker):
        x = float(marker)
        return {
            "type": "Polygon",
            "coordinates": [
                [
                    [x, 0.0],
                    [x + 1.0, 0.0],
                    [x + 1.0, 1.0],
                    [x, 1.0],
                    [x, 0.0],
                ]
            ],
        }

    def _feature(self, fid, province="110000", marker=0, level="county"):
        return {
            "type": "Feature",
            "properties": {
                "featureId": fid,
                "code": "110101",
                "name": f"要素{fid}",
                "level": level,
                "provinceCode": province,
                "provinceName": "测试省",
                "year": 2026,
                "kind": "市辖区",
            },
            "geometry": self._polygon(marker),
        }

    def _init_db(self):
        with closing(topology._connect()) as db:
            db.commit()

    def _insert_base(self, db, scope, features):
        db.execute(
            "INSERT INTO local_topology_bases VALUES(?,?,?,?)",
            (*scope, topology._digest(features)),
        )

    @staticmethod
    def _insert_feature(db, scope, fid, item, version=0, neighbors="[]"):
        db.execute(
            "INSERT INTO local_topology_features VALUES(?,?,?,?,?,?,?)",
            (
                *scope,
                fid,
                json.dumps(item, ensure_ascii=False) if item is not None else None,
                version,
                neighbors,
            ),
        )

    def test_missing_database_or_table_returns_input_unchanged(self):
        features = [self._feature("f0")]
        result = topology.overlay_features(
            2026, "county", "110000", features, include_version=False
        )
        self.assertEqual(result, features)
        # 只读查询不得顺手创建数据库。
        self.assertFalse(self.db_path.exists())

        versioned = topology.overlay_features(2026, "county", "110000", features)
        self.assertEqual(versioned[0]["properties"]["version"], 0)
        self.assertEqual(
            set(versioned[0]["properties"]), PROPERTY_FIELDS | {"version"}
        )

        with closing(sqlite3.connect(str(self.db_path))) as db:
            db.execute("CREATE TABLE unrelated(id INTEGER)")
            db.commit()
        result = topology.overlay_features(
            2026, "county", "110000", features, include_version=False
        )
        self.assertEqual(result, features)

    def test_overlay_applies_modified_deleted_added_and_versions(self):
        self._init_db()
        base0 = self._feature("f0", marker=0)
        base1 = self._feature("f1", marker=1)
        base2 = self._feature("f2", marker=2)
        base = [base0, base1, base2]
        modified_geometry = self._polygon(90)
        modified_item = {
            "type": "Feature",
            "properties": dict(base1["properties"], extra="drop"),
            "geometry": modified_geometry,
        }
        added = self._feature("f4", marker=4)
        added_item = {
            "type": "Feature",
            "properties": dict(added["properties"], version=99, extra="drop"),
            "geometry": added["geometry"],
        }
        scope = (2026, "county", "110000")
        with closing(topology._connect()) as db:
            self._insert_base(db, scope, base)
            # f1 修改，f2 删除，f4 为拓扑层新增要素。
            self._insert_feature(db, scope, "f1", modified_item, version=2)
            self._insert_feature(db, scope, "f2", None, version=1)
            self._insert_feature(db, scope, "f4", added_item, version=0)
            db.commit()

        plain = topology.overlay_features(
            2026, "county", "110000", base, include_version=False
        )
        self.assertEqual(
            [feature["properties"]["featureId"] for feature in plain],
            ["f0", "f1", "f4"],
        )
        self.assertEqual(plain[0], base0)
        self.assertEqual(plain[1]["properties"], base1["properties"])
        self.assertEqual(set(plain[1]["properties"]), PROPERTY_FIELDS)
        self.assertEqual(plain[1]["geometry"], modified_geometry)
        self.assertEqual(plain[2]["properties"], added["properties"])
        self.assertEqual(set(plain[2]["properties"]), PROPERTY_FIELDS)
        self.assertEqual(plain[2]["geometry"], added["geometry"])
        self.assertNotIn("version", plain[1]["properties"])
        self.assertNotIn("version", plain[2]["properties"])

        versioned = topology.overlay_features(2026, "county", "110000", base)
        self.assertEqual(
            [feature["properties"]["featureId"] for feature in versioned],
            ["f0", "f1", "f4"],
        )
        self.assertEqual(
            {
                feature["properties"]["featureId"]: feature["properties"]["version"]
                for feature in versioned
            },
            {"f0": 0, "f1": 2, "f4": 0},
        )
        for feature in versioned:
            self.assertEqual(
                set(feature["properties"]), PROPERTY_FIELDS | {"version"}
            )
            self.assertNotIn("extra", feature["properties"])

    def test_overlay_is_scoped_per_province_and_wrong_grouping_is_rejected(self):
        self._init_db()
        fa = self._feature("fa", province="110000", marker=0)
        fb = self._feature("fb", province="120000", marker=20)
        marker_a = self._polygon(90)
        marker_b = self._polygon(95)
        with closing(topology._connect()) as db:
            for province, base, marker in (
                ("110000", fa, marker_a),
                ("120000", fb, marker_b),
            ):
                scope = (2026, "county", province)
                self._insert_base(db, scope, [base])
                stored = {
                    "type": "Feature",
                    "properties": dict(base["properties"]),
                    "geometry": marker,
                }
                self._insert_feature(db, scope, base["properties"]["featureId"], stored, version=1)
            db.commit()

        out_a = topology.overlay_features(
            2026, "county", "110000", [fa], include_version=False
        )
        out_b = topology.overlay_features(
            2026, "county", "120000", [fb], include_version=False
        )
        self.assertEqual(len(out_a), 1)
        self.assertEqual(len(out_b), 1)
        self.assertEqual(out_a[0]["geometry"], marker_a)
        self.assertEqual(out_a[0]["properties"], fa["properties"])
        self.assertEqual(out_b[0]["geometry"], marker_b)
        self.assertEqual(out_b[0]["properties"], fb["properties"])

        # 全国视图必须自己先分省；把跨省要素整体交给单省 scope 会触发底图指纹保护。
        with self.assertRaisesRegex(FileExistsError, "拓扑底图已变化"):
            topology.overlay_features(
                2026, "county", "110000", [fa, fb], include_version=False
            )

    def test_base_fingerprint_mismatch_and_legacy_rows_without_base_are_rejected(self):
        self._init_db()
        fa = self._feature("fa")
        scope = (2026, "county", "110000")
        with closing(topology._connect()) as db:
            self._insert_base(db, scope, [self._feature("different")])
            db.commit()
        with self.assertRaisesRegex(FileExistsError, "拓扑底图已变化"):
            topology.overlay_features(2026, "county", "110000", [fa])

        with closing(topology._connect()) as db:
            db.execute(
                "DELETE FROM local_topology_bases WHERE year=? AND level=? AND province=?",
                scope,
            )
            self._insert_feature(db, scope, "fa", fa, version=0)
            db.commit()
        with self.assertRaisesRegex(FileExistsError, "既有拓扑记录缺少底图指纹"):
            topology.overlay_features(2026, "county", "110000", [fa])

    def test_province_scope_requires_all_and_scope_validation(self):
        feature = self._feature("p", level="province")
        with self.assertRaisesRegex(ValueError, "省级拓扑范围必须为 all"):
            topology.overlay_features(2026, "province", "110000", [feature])
        result = topology.overlay_features(2026, "province", "all", [feature])
        self.assertEqual(result[0]["properties"]["version"], 0)

        self.assertEqual(
            topology._scope(
                {"year": "2026", "level": "province", "province": "110000"}
            ),
            (2026, "province", "all"),
        )
        self.assertEqual(
            topology._scope({"year": 2026, "level": "county", "province": "440000"}),
            (2026, "county", "440000"),
        )
        for data in (
            {"year": "2027", "level": "county", "province": "440000"},
            {"year": True, "level": "county", "province": "440000"},
            {"year": "2026", "level": "town", "province": "440000"},
            {"year": "2026", "level": "county", "province": "all"},
            {"year": "2026", "level": "county", "province": "12345"},
            {"year": "2026", "level": "county", "province": None},
            {"year": "2026", "level": "prefecture", "province": ""},
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                topology._scope(data)


if __name__ == "__main__":
    unittest.main()
