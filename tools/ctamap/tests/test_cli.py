"""Test the isolated CLI, optionally against the packaged research database."""

import csv
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATABASE = ROOT / "data" / "ctamap.sqlite"
SCRATCH = ROOT / "build" / "cli"


class CliTest(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        scratch = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(scratch.cleanup)
        self.cwd = Path(scratch.name)

    def cli(self, *args, succeeds=True):
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(ROOT / "ctamap.py"), *map(str, args)],
            cwd=self.cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if succeeds:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertEqual(result.returncode, 2, result.stderr)
        return result

    def read_json(self, *args):
        return json.loads(self.cli(*args).stdout)

    def test_help_and_validation(self):
        self.assertIn("compare", self.cli("--help").stdout)
        self.assertIn("--stable-ids", self.cli("export", "--help").stdout)
        self.assertIn("--reason", self.cli("contribute", "create", "--help").stdout)
        missing = self.cwd / "missing.sqlite"
        self.cli("--db", missing, "status", succeeds=False)
        self.assertFalse(missing.exists())

    def test_compare_accepted_revision_and_revert(self):
        db = self.cwd / "base.sqlite"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.executescript((ROOT / "src" / "schema.sql").read_text(encoding="utf-8"))
            conn.execute("INSERT INTO snapshot VALUES (1998, '1998-01-01')")
            conn.execute(
                "INSERT INTO layer VALUES (1,1998,'county','T1998_county','fixture.gpkg',?,1,"
                "'geom','MULTIPOLYGON',4326,0,0,'','{}','[]')", ("0" * 64,),
            )
            conn.executemany("INSERT INTO layer_column VALUES (1,?,?,?,0,NULL,?,?)", (
                (0, "fid", "INTEGER", 1, 0),
                (1, "geom", "MULTIPOLYGON", 0, 1),
                (2, "地名", "TEXT", 0, 0),
                (3, "区划码", "TEXT", 0, 0),
                (4, "备注", "TEXT", 0, 0),
                (5, "year", "INTEGER", 0, 0),
            ))
            conn.executemany("INSERT INTO attribute_value VALUES (?,?)", (
                (1, "枝城市"), (2, "420581"), (3, None), (4, 1998),
            ))
            conn.execute("INSERT INTO attribute_vector VALUES (1,?)", (bytes((1, 2, 3)),))
            conn.execute("INSERT INTO entity VALUES ('test-entity')")
            conn.execute("INSERT INTO feature VALUES ('test-feature',1,10,'test-entity',NULL,1,4)")
        invalid = self.cli("--db", db, "query", "--feature-id", " ", succeeds=False)
        self.assertIn("年度要素 ID 不能为空", invalid.stderr)
        (self.cwd / "evidence.json").write_text(json.dumps([{
            "title": "宜昌政府官方沿革", "url": "https://www.yichang.gov.cn/content-4281-1004064-1.html",
            "locator": "1998 年 6 月 11 日更名批复",
        }], ensure_ascii=False), encoding="utf-8")
        self.read_json("contribute", "export", "base.sqlite", "snapshot.json", "test-feature", "--revision", 1)
        self.read_json("contribute", "create", "snapshot.json", "evidence.json", "proposal.json",
                       "--all", "备注", "1998 年 6 月 11 日获批更名，元旦观测仍为枝城市。", "--reason", "补注出处")
        self.read_json("contribute", "prepare", "base.sqlite", "review.sqlite")
        queued = self.read_json("contribute", "import", "review.sqlite", "proposal.json")
        self.read_json("contribute", "diff", "review.sqlite", queued["proposal_id"])
        self.assertEqual(self.read_json("--db", "review.sqlite", "status")["latest_accepted_revision"], 1)
        self.read_json("contribute", "review", "review.sqlite", queued["proposal_id"], "accept", "--note", "测试审查")
        compared = self.read_json("--db", "review.sqlite", "compare", 1998, "--from-revision", 1, "--to-revision", 2)
        self.assertEqual(compared["counts"], {"added": 0, "removed": 0, "modified": 1})
        row = compared["results"][0]
        self.assertEqual(row["fields_changed"], ["备注"])
        self.assertEqual(row["feature_id_before"], row["feature_id_after"])
        self.assertEqual(row["year_before"], row["year_after"])
        self.cli("--db", "base.sqlite", "compare", 1998, "--from-revision", 1, "--to-revision", 2, succeeds=False)
        self.read_json("contribute", "revert", "review.sqlite", 2, "--note", "测试撤回")
        reverted = self.read_json("--db", "review.sqlite", "compare", 1998, "--from-revision", 1, "--to-revision", 3)
        self.assertEqual(reverted["counts"]["modified"], 0)
        self.assertEqual(self.read_json("--db", "base.sqlite", "status")["latest_accepted_revision"], 1)

    @unittest.skipUnless(DATABASE.is_file(), "实际研究数据库尚未解压或迁移")
    def test_research_database_rename_and_export(self):
        status = self.read_json("status", "--sources")
        self.assertEqual(status["observation_years"], list(range(1990, 2027)))
        self.assertEqual(status["layers"], 111)
        self.assertEqual(len(status["sources"]), 111)
        self.assertGreater(status["geometry_deduplication"]["base_repeated_references"], 0)
        old = self.read_json("query", "--code", "420581", "--year", 1998, "--revision", 1)["results"][0]
        new = self.read_json("query", "--name", "宜都市", "--year", 1999, "--revision", 1)["results"][0]
        self.assertEqual((old["name"], new["name"]), ("枝城市", "宜都市"))
        self.assertEqual(old["code"], new["code"])
        self.assertEqual(old["entity_id"], new["entity_id"])
        self.assertNotEqual(old["feature_id"], new["feature_id"])
        detail = self.read_json("query", "--feature-id", old["feature_id"], "--revision", 1)
        self.assertEqual(detail["results"], [old])
        history = self.read_json("entity", old["entity_id"], "--revision", 1)
        relation = next(row for row in history["evidenced_relations"] if row["kind"] == "RENAME")
        self.assertEqual((relation["from_year"], relation["to_year"]), (1998, 1999))
        self.assertIn("民行批〔1998〕21号", relation["source"])
        self.assertEqual(relation["evidence_status"], "verified")
        self.read_json("compare", 1998, "--entity-id", old["entity_id"], "--csv", "changes.csv")
        with (self.cwd / "changes.csv").open(encoding="utf-8-sig", newline="") as stream:
            changes = list(csv.DictReader(stream))
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["change"], "modified")
        self.assertEqual((changes[0]["name_before"], changes[0]["name_after"]), ("枝城市", "宜都市"))
        self.assertIn("地名", json.loads(changes[0]["fields_changed"]))
        self.assertNotIn("fid", json.loads(changes[0]["fields_changed"]))
        self.cli("export", "--year", 1998, "--level", "province", "--revision", 1, "--out", "T1998_province")
        gpkg = self.cwd / "T1998_province" / "T1998_province.gpkg"
        with closing(sqlite3.connect(gpkg.as_uri() + "?mode=ro", uri=True)) as conn:
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
            table, = conn.execute("SELECT table_name FROM gpkg_contents WHERE data_type = 'features'").fetchone()
            self.assertEqual(table, "province_admin")
            count, ids = conn.execute("SELECT count(*), count(cta_feature_id) FROM province_admin").fetchone()
            self.assertEqual((count, ids), (34, 34))


if __name__ == "__main__":
    unittest.main()
