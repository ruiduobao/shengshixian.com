import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import catalog
import search


class Handler:
    command = "GET"

    def __init__(self):
        self.wfile = io.BytesIO()
        self.status = None
        self.headers = {}

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.headers[name] = value

    def end_headers(self):
        pass

    def body(self):
        return json.loads(self.wfile.getvalue())


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "catalog.sqlite"
        self.db = sqlite3.connect(self.path)
        self.db.execute("CREATE TABLE feature (year INTEGER, level TEXT, feature_id TEXT, properties TEXT)")
        self.add(2026, "a", "110108", "海淀区", "11", "北京市")
        self.add(2026, "b", "123456", "海淀", "12", "天津市")
        self.add(2026, "c", "654321", "海淀区", "13", "河北省")
        self.add(2025, "d", "110108", "旧海淀", "11", "北京市")
        self.db.commit()
        self.config = patch.object(catalog, "CATALOG_PATH", self.path)
        self.config.start()

    def tearDown(self):
        self.config.stop()
        self.db.close()
        self.temp.cleanup()

    def add(self, year, fid, code, name, province, province_name):
        properties = json.dumps(dict(code=code, name=name, provinceCode=province,
                                     provinceName=province_name, kind="行政区"), ensure_ascii=False)
        self.db.execute("INSERT INTO feature VALUES (?, ?, ?, ?)", (year, "county", fid, properties))

    def request(self, year="2026", q="海淀"):
        handler = Handler()
        self.assertTrue(search.handle(handler, "/api/search", {"year": [year], "q": [q]}))
        return handler

    def test_name_order_same_name_and_year(self):
        handler = self.request()
        self.assertEqual(handler.status, 200)
        results = handler.body()["results"]
        self.assertEqual([r["featureId"] for r in results], ["b", "a", "c"])
        self.assertEqual([r["provinceName"] for r in results], ["天津市", "北京市", "河北省"])
        self.assertEqual(set(results[0]), {"featureId", "code", "name", "level", "provinceCode", "provinceName", "year", "kind"})
        self.assertEqual(self.request(year="2025").body()["results"][0]["featureId"], "d")

    def test_code_exact_and_special_characters_literal(self):
        self.assertEqual([x["featureId"] for x in self.request(q="110108").body()["results"]], ["a"])
        self.assertEqual(self.request(q="110").body()["results"], [])
        self.assertEqual(self.request(q="%").body()["results"], [])
        self.assertEqual(self.request(q="' OR 1=1 --").body()["results"], [])

    def test_code_precedes_exact_name(self):
        self.add(2026, "e", "999", "110108", "14", "山西省")
        self.db.commit()
        self.assertEqual([r["featureId"] for r in self.request(q="110108").body()["results"]], ["a", "e"])

    def test_limit(self):
        for i in range(70):
            self.add(2026, "extra%03d" % i, str(i), "海淀新城", "11", "北京市")
        self.db.commit()
        self.assertEqual(len(self.request().body()["results"]), search.MAX_RESULTS)

    def test_invalid_inputs_and_methods(self):
        for year, term in [("1948", "海淀"), ("2027", "海淀"), ("２０２６", "海淀"),
                           ("2026", " "), ("2026", "x" * 65), ("2026", "x\n")]:
            with self.subTest(year=year, term=term):
                self.assertEqual(self.request(year, term).status, 400)
        h = Handler()
        search.handle(h, "/api/search", {"year": ["2026", "2025"], "q": ["海淀"]})
        self.assertEqual(h.status, 400)
        h = Handler()
        h.command = "POST"
        search.handle(h, "/api/search", {})
        self.assertEqual(h.status, 405)
        h = Handler()
        self.assertFalse(search.handle(h, "/other", {}))
        self.assertIsNone(h.status)

    def test_missing_database_does_not_create_it(self):
        missing = self.path.parent / "missing.sqlite"
        with patch.object(catalog, "CATALOG_PATH", missing):
            handler = self.request()
        self.assertEqual(handler.status, 503)
        self.assertFalse(missing.exists())
        self.assertIn("error", handler.body())


if __name__ == "__main__":
    unittest.main()
