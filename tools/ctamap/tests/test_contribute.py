import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import contribute as crowd
import store

EVIDENCE = [{"title": "Fixture map", "url": "https://example.org/map", "locator": "sheet 1"}]
ZIGONG_EVIDENCE = [{
    "title": "国务院关于同意四川省调整自贡市部分行政区划的批复",
    "url": "https://www.gov.cn/zhengce/pdfFile/2005_PDF.pdf#page=50",
    "locator": "2005年政府信息公开目录，自贡市部分行政区划，国函〔2005〕52号",
}, {
    "title": "公开转载的国函〔2005〕52号批复正文",
    "url": "https://www.055110.com/law/1/27636.html",
    "locator": "落款2005-06-15；第一条，自流井区与七乡镇",
}]


def polygon(points):
    return {"type": "Polygon", "coordinates": [[list(point) for point in points]]}


def box(x1, y1, x2, y2):
    return polygon([(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)])


def blob(geojson):
    geom = crowd._geometry(geojson)
    x1, y1, x2, y2 = geom.bounds
    # Use an actual envelope so that geometry revert tests identical bytes too.
    return b"GP\0\x03" + struct.pack("<i4d", 4326, x1, x2, y1, y2) + crowd._geometry_engine().to_wkb(geom)


def add_layer(conn, year, rows, geometry_type="POLYGON"):
    conn.execute("INSERT INTO snapshot VALUES (?, ?)", (year, f"T{year}"))
    conn.execute("INSERT INTO layer VALUES (?,?, 'county', 'fixture', 'fixture', ?, ?, 'geom',"
                 " ?, 4326, 0, 0, '', '{}', '{}')", (year, year, "0" * 64, len(rows), geometry_type))
    properties = ["地名", "地级码", "区划码", "DOC_REF", "关联文号", "沿革摘要", "备注"]
    columns = ["fid", "geom", "year", *properties]
    conn.executemany("INSERT INTO layer_column VALUES (?,?,?,?,?,NULL,?,?)", (
        (year, i, column, "INTEGER" if i == 0 else "TEXT", int(i in (0, 3)), int(i == 0), int(i == 1))
        for i, column in enumerate(columns)))
    native_year = conn.execute("INSERT INTO attribute_value(value) VALUES (?)", (str(year),)).lastrowid
    for index, (feature_id, entity_id, geometry, human_values, parent_fid) in enumerate(rows, 1):
        fid = human_values.get("fid", index)
        geometry_id = hashlib.sha256(geometry).hexdigest()
        conn.execute("INSERT OR IGNORE INTO geometry VALUES (?,?)", (geometry_id, geometry))
        values = [conn.execute("INSERT INTO attribute_value(value) VALUES (?)", (human_values[key],)).lastrowid
                  for key in properties]
        vector = conn.execute("INSERT INTO attribute_vector(cell_ids) VALUES (?)", (store._encode_vector(values),)).lastrowid
        conn.execute("INSERT OR IGNORE INTO entity VALUES (?)", (entity_id,))
        conn.execute("INSERT INTO feature VALUES (?,?,?,?,?,?,?)",
                     (feature_id, year, fid, entity_id, geometry_id, vector, native_year))
        conn.execute("""INSERT INTO feature_identity(feature_id,code,name,kind,parent_code,
                         parent_fid,native_key,is_carrier,identity_binding) VALUES (?,?,?,?,?,?,?,0,?)""",
                     (feature_id, human_values["区划码"], human_values["地名"], "市辖区", human_values["地级码"],
                      parent_fid, None, feature_id))


def init_source(path):
    conn = sqlite3.connect(path)
    conn.executescript((ROOT / "src" / "schema.sql").read_text(encoding="utf-8"))
    return conn


def attrs(name, code):
    return {"地名": name, "地级码": "510300", "区划码": code, "DOC_REF": "旧文号", "关联文号": None,
            "沿革摘要": "旧摘要", "备注": None}


def demo_zigong(source_root, directory):
    """Read one real county feature from each GeoPackage and review only a tiny copy."""
    source = directory / "zigong-source.sqlite"
    dest = directory / "zigong-review.sqlite"
    evidence = directory / "evidence.json"
    changes_file = directory / "changes.json"
    snapshot_file = directory / "snapshot.json"
    proposal_file = directory / "proposal.json"
    fields = ["地名", "地级码", "区划码", "DOC_REF", "关联文号", "沿革摘要", "备注"]
    ids = {}
    fingerprints = {}
    with closing(init_source(source)) as fixture:
        for year in (2005, 2006):
            file = source_root / str(year) / f"T{year}_county.gpkg"
            table = f"T{year}_county"
            query = 'SELECT fid, geom, ' + ', '.join(f'"{key}"' for key in fields) + f' FROM "{table}" WHERE "区划码"=?'
            with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)) as gis:
                fid, geometry, *values = gis.execute(query, ("510302",)).fetchone()
            ids[year] = f"fixture:T{year}:county:{fid}"
            fingerprints[year] = hashlib.sha256(geometry).hexdigest()
            properties = dict(zip(fields, values), fid=fid)
            add_layer(fixture, year, [(ids[year], "fixture-ziliujing", geometry, properties, None)], "MULTIPOLYGON")
        fixture.commit()
    with closing(store.open_db(source)) as conn:
        snapshot = crowd.export_snapshot(conn, [ids[2006]], revision=1)
        old = snapshot["features"][0]["values"]
        assert old["DOC_REF"] == old["关联文号"] == "国函〔2005〕41号"
        assert old["沿革摘要"].count("国函〔2005〕41号") == 2
    changes = {ids[2006]: {"properties": {
        "DOC_REF": "国函〔2005〕52号", "关联文号": "国函〔2005〕52号",
        "沿革摘要": old["沿革摘要"].replace("国函〔2005〕41号", "国函〔2005〕52号"),
    }}}
    for file, value in ((evidence, ZIGONG_EVIDENCE), (changes_file, changes), (snapshot_file, snapshot)):
        crowd._write_json(file, value)
    proposal = crowd.make_proposal(snapshot, changes, "仅订正 T2006 自流井区自贡划转批复文号，实施日另核。",
                                   ZIGONG_EVIDENCE)
    crowd._write_json(proposal_file, proposal)
    crowd.prepare_workspace(source, dest)
    with closing(store.open_db(dest, readonly=False)) as review_db:
        proposal_id = crowd.import_proposal(review_db, proposal)["proposal_id"]
        crowd._write_json(directory / "diff.json", crowd.diff(review_db, proposal_id))
        crowd.review(review_db, proposal_id, "accept", "试件核对国函〔2005〕52号目录和第一条，限 T2006 引用。")
        reverted = crowd.revert(review_db, 2, "演示撤销重建历史，发布库未参与。")
        results = {}
        for revision in (1, 2, reverted["revision"]):
            results[str(revision)] = {}
            for year in (2005, 2006):
                _, rows = store.read_layer(review_db, year, "county", revision=revision)
                row, = rows
                results[str(revision)][str(year)] = {
                    "feature_id": row["feature_id"], "DOC_REF": row["properties"]["DOC_REF"],
                    "关联文号": row["properties"]["关联文号"], "沿革摘要": row["properties"]["沿革摘要"],
                    "geometry_sha256": row["geometry_id"],
                }
                assert row["geometry_id"] == fingerprints[year]
        crowd._write_json(directory / "history.json", crowd.history(review_db))
        crowd._write_json(directory / "versions.json", results)
    return results


class Contributions(unittest.TestCase):
    def setUp(self):
        self.workspace = TemporaryDirectory(prefix="contribution-test-", dir=ROOT / "build")
        self.addCleanup(self.workspace.cleanup)
        self.directory = Path(self.workspace.name)
        self.published = self.directory / "published.sqlite"
        self.review_db = self.directory / "review.sqlite"
        a, b = blob(box(100, 30, 102, 32)), blob(box(102, 30, 104, 32))
        with closing(init_source(self.published)) as conn:
            add_layer(conn, 2005, [("a05", "a", a, attrs("甲县旧名", "510301"), 1)])
            add_layer(conn, 2006, [("a06", "a", a, attrs("甲县旧名", "510301"), 1),
                                   ("b06", "b", b, attrs("乙县", "510302"), 1),
                                   ("c06", "c", blob(box(104, 30, 106, 32)), attrs("丙县", "510303"), 2)])
            conn.commit()
        self.original = self.published.read_bytes()
        crowd.prepare_workspace(self.published, self.review_db)
        self.conn = store.open_db(self.review_db, readonly=False)
        self.addCleanup(self.conn.close)

    def proposal(self, edits, revision=1):
        snapshot = crowd.export_snapshot(self.conn, list(edits), revision)
        changes = {key: {"properties": values} for key, values in edits.items()}
        return crowd.make_proposal(snapshot, changes, "Correct against evidence", EVIDENCE)

    def queue(self, proposal):
        return crowd.import_proposal(self.conn, proposal)["proposal_id"]

    def geometry_proposal(self, parcel=None):
        parcel = crowd._geometry(parcel or box(101.5, 30.5, 102, 31.5))
        new_a = crowd._geometry(box(100, 30, 102, 32)).difference(parcel)
        new_b = crowd._geometry(box(102, 30, 104, 32)).union(parcel)
        snapshot = crowd.export_snapshot(self.conn, ["a06", "b06"], 1, include_geometry=True)
        return crowd.make_proposal(snapshot, {"a06": {"geometry": crowd._geojson(new_a)},
                                              "b06": {"geometry": crowd._geojson(new_b)}},
                                   "Move an interior parcel against sheet 1", EVIDENCE, donor="a06")

    def test_single_accept_reject_idempotent_history_and_revert(self):
        p = self.proposal({"a06": {"地名": "甲县新名", "关联文号": "例文号"}})
        proposal_id = self.queue(p)
        self.assertFalse(crowd.import_proposal(self.conn, json.loads(json.dumps(p, sort_keys=True)))["imported"])
        self.assertEqual(crowd.diff(self.conn, proposal_id)["proposal"]["targets"][0]["old_values"]["地名"], "甲县旧名")
        rejected = self.queue(self.proposal({"b06": {"地名": "误写"}}))
        self.assertIsNone(crowd.review(self.conn, rejected, "reject", "地图未证实")['revision'])
        self.assertEqual(crowd.review(self.conn, proposal_id, "accept", "按表复核")['revision'], 2)
        self.assertFalse(crowd.import_proposal(self.conn, p)["imported"])
        with self.assertRaisesRegex(crowd.ContributionError, "already accepted"):
            crowd.review(self.conn, proposal_id, "accept", "试重复审")
        self.assertEqual(crowd.revert(self.conn, 2, "复原试件")['revision'], 3)
        for rev, name, reference in ((1, "甲县旧名", None), (2, "甲县新名", "例文号"), (3, "甲县旧名", None)):
            row = store.get_feature(self.conn, "a06", rev)
            self.assertEqual((row["properties"]["地名"], row["properties"]["关联文号"]), (name, reference))
        self.assertEqual([(r["decision"], r["reverts_revision"]) for r in crowd.history(self.conn)],
                         [("accepted", None), ("rejected", None), ("accepted", 2)])
        self.assertEqual(self.published.read_bytes(), self.original)

    def test_batch_conflict_has_no_partial_effect(self):
        batch = self.queue(self.proposal({"a05": {"备注": "同一勘误"}, "a06": {"备注": "同一勘误"}}))
        one = self.queue(self.proposal({"a06": {"地名": "已有改动"}}))
        crowd.review(self.conn, one, "accept", "独立修订")
        with self.assertRaisesRegex(crowd.ContributionError, "Stale.*a06"):
            crowd.review(self.conn, batch, "accept", "试审")
        self.assertEqual(store.latest_accepted_revision(self.conn), 2)
        self.assertIsNone(store.get_feature(self.conn, "a05", 2)["properties"]["备注"])
        self.assertEqual(crowd.history(self.conn, batch)[0]["decision"], "pending")
        self.assertEqual(crowd.diff(self.conn, batch)["changed_targets"], [{"feature_id": "a06", "revision": 2}])

    def test_batch_accept_and_revert_and_disjoint_baseline(self):
        batch = self.queue(self.proposal({"a05": {"备注": "同一勘误"}, "a06": {"备注": "同一勘误"}}))
        other = self.queue(self.proposal({"b06": {"备注": "独立条目"}}))
        crowd.review(self.conn, other, "accept", "独立修订")
        self.assertEqual(crowd.review(self.conn, batch, "accept", "核对两个年份")["revision"], 3)
        crowd.revert(self.conn, 3, "跨年逆向复原")
        for feature in ("a05", "a06"):
            self.assertEqual([store.get_feature(self.conn, feature, rev)["properties"]["备注"] for rev in (1, 3, 4)],
                             [None, "同一勘误", None])
        self.assertEqual(store.get_feature(self.conn, "b06", 4)["properties"]["备注"], "独立条目")

    def test_midwrite_sql_failure_rolls_back_both_counties(self):
        proposal_id = self.queue(self.geometry_proposal())
        before = self.conn.execute("SELECT COUNT(*) FROM geometry").fetchone()[0]
        self.conn.execute("""CREATE TRIGGER fail_second BEFORE INSERT ON feature_override
            WHEN NEW.feature_id = 'b06' BEGIN SELECT RAISE(ABORT, 'fixture failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture failure"):
            crowd.review(self.conn, proposal_id, "accept", "触发故障")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM geometry").fetchone()[0], before)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM feature_override").fetchone()[0], 0)
        self.assertEqual(store.latest_accepted_revision(self.conn), 1)
        self.assertEqual(crowd.history(self.conn, proposal_id)[0]["decision"], "pending")
        self.conn.execute("DROP TRIGGER fail_second")
        self.assertEqual(crowd.review(self.conn, proposal_id, "accept", "修复故障后重试")["revision"], 2)

    def test_geometry_transfer_then_byte_identical_revert(self):
        proposal = self.geometry_proposal()
        proposal_id = self.queue(proposal)
        self.assertIn("a06", crowd.diff(self.conn, proposal_id)["old_geometries"])
        crowd.review(self.conn, proposal_id, "accept", "查阅划转附件和坐标")
        crowd.revert(self.conn, 2, "复原界线")
        layer = {revision: list(store.read_layer(self.conn, 2006, "county", revision)[1]) for revision in (1, 2, 3)}
        self.assertEqual([row["geom_blob"] for row in layer[1]], [row["geom_blob"] for row in layer[3]])
        for i, target in enumerate(proposal["targets"]):
            self.assertNotEqual(layer[1][i]["geometry_id"], layer[2][i]["geometry_id"])
            srs, geom = crowd._gpkg_geometry(layer[2][i]["geom_blob"])
            self.assertEqual(srs, 4326)
            self.assertTrue(geom.equals(crowd._geometry(target["new_geometry"])))

    def test_geometry_protection_and_invalid_input(self):
        touching = self.queue(self.geometry_proposal(parcel=box(101.5, 30, 102, 31)))
        with self.assertRaisesRegex(crowd.ContributionError, "clear of the combined exterior"):
            crowd.review(self.conn, touching, "accept", "试审")
        proposal = self.geometry_proposal()
        overlap = copy.deepcopy(proposal)
        overlap["targets"][0]["new_geometry"] = box(100, 30, 102, 32)
        with self.assertRaisesRegex(crowd.ContributionError, "without overlaps or gaps"):
            crowd.review(self.conn, self.queue(overlap), "accept", "试审")
        invalid = copy.deepcopy(proposal)
        invalid["targets"][0]["new_geometry"] = polygon([(100, 30), (102, 32), (102, 30), (100, 32), (100, 30)])
        with self.assertRaisesRegex(crowd.ContributionError, "Invalid polygon"):
            self.queue(invalid)
        self.conn.execute("UPDATE feature_identity SET parent_fid=2 WHERE feature_id='b06'")
        self.conn.commit()
        with self.assertRaisesRegex(crowd.ContributionError, "same resolved parent"):
            crowd.review(self.conn, self.queue(proposal), "accept", "试审")
        self.assertEqual(store.latest_accepted_revision(self.conn), 1)

    def test_identity_tampering_and_unprepared_source(self):
        proposal = self.proposal({"a06": {"地名": "修订"}})
        wrong_year = copy.deepcopy(proposal)
        wrong_year["targets"][0]["year"] = 2005
        with self.assertRaisesRegex(crowd.ContributionError, "year do not match"):
            crowd.review(self.conn, self.queue(wrong_year), "accept", "试审")
        wrong_hash = copy.deepcopy(proposal)
        wrong_hash["targets"][0]["old_geometry_sha256"] = "0" * 64
        with self.assertRaisesRegex(crowd.ContributionError, "SHA-256 mismatch"):
            crowd.review(self.conn, self.queue(wrong_hash), "accept", "试审")
        protected = copy.deepcopy(proposal)
        protected["targets"][0].update(old_values={"区划码": "510301"}, new_values={"区划码": "999999"})
        with self.assertRaisesRegex(crowd.ContributionError, "not editable"):
            self.queue(protected)
        with self.assertRaises(FileExistsError):
            crowd.prepare_workspace(self.published, self.review_db)
        with closing(store.open_db(self.published, readonly=False)) as published:
            with self.assertRaisesRegex(crowd.ContributionError, "separate review"):
                crowd.import_proposal(published, proposal)
        self.assertEqual(self.published.read_bytes(), self.original)

    def test_third_county_overlap_is_blocked(self):
        geom = blob(box(101.75, 30.75, 101.875, 31))
        sha = hashlib.sha256(geom).hexdigest()
        self.conn.execute("INSERT INTO geometry VALUES (?,?)", (sha, geom))
        self.conn.execute("UPDATE feature SET geometry_id=? WHERE feature_id='c06'", (sha,))
        self.conn.commit()
        proposal_id = self.queue(self.geometry_proposal())
        with self.assertRaisesRegex(crowd.ContributionError, "contacts another county.*c06"):
            crowd.review(self.conn, proposal_id, "accept", "第三方边界校验")
        self.assertEqual(store.latest_accepted_revision(self.conn), 1)

    def test_cli_offline_uniform_batch(self):
        script = ROOT / "ctamap.py"
        snapshot = self.directory / "snapshot.json"
        evidence = self.directory / "evidence.json"
        proposal = self.directory / "proposal.json"
        crowd._write_json(evidence, EVIDENCE)

        def run(*args):
            command = [sys.executable, "-I", "-B", "-X", "utf8", str(script), "contribute", *map(str, args)]
            completed = subprocess.run(command,
                                       check=True, capture_output=True, encoding="utf-8")
            return json.loads(completed.stdout)

        run("export", self.published, snapshot, "a05", "a06", "--revision", 1)
        created = run("create", snapshot, evidence, proposal, "--all", "备注", "批量勘误", "--reason", "核对两年")
        imported = run("import", self.review_db, proposal)
        self.assertEqual(imported["proposal_id"], created["proposal_id"])
        preview = run("diff", self.review_db, imported["proposal_id"])
        self.assertEqual(preview["baseline_matches"], {"a05": True, "a06": True})
        self.assertEqual(run("review", self.review_db, imported["proposal_id"], "accept", "--note", "核对年表")["revision"], 2)
        self.assertEqual(run("history", self.review_db)[0]["decision"], "accepted")

    def test_concurrent_writers_on_same_target(self):
        ids = [self.queue(self.proposal({"a06": {"备注": value}})) for value in ("改动一", "改动二")]
        start = Barrier(2)

        def decide(proposal_id):
            with closing(store.open_db(self.review_db, readonly=False)) as connection:
                start.wait(timeout=10)
                try:
                    return crowd.review(connection, proposal_id, "accept", "并发验证")["decision"]
                except crowd.ContributionError as error:
                    self.assertIn("Stale base revision", str(error))
                    return "stale"

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(decide, ids), ["accepted", "stale"])
        self.assertEqual(store.latest_accepted_revision(self.conn), 2)


@unittest.skipUnless(os.environ.get("CTAMAP_CONTRIBUTION_GPKG_ROOT"), "Canonical source root not supplied")
class RealSourceTrial(unittest.TestCase):
    def test_zigong_2006_evidence_and_history(self):
        with TemporaryDirectory(prefix="contribution-real-", dir=ROOT / "build") as directory:
            results = demo_zigong(Path(os.environ["CTAMAP_CONTRIBUTION_GPKG_ROOT"]), Path(directory))
        self.assertEqual(results['1']['2006']['DOC_REF'], '国函〔2005〕41号')
        self.assertEqual(results['2']['2006']['DOC_REF'], '国函〔2005〕52号')
        self.assertEqual(results['1']['2005'], results['2']['2005'])
        self.assertEqual(results['1'], results['3'])


if __name__ == "__main__":
    unittest.main()
