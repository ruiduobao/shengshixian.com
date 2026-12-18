#!/usr/bin/env python3
"""Offline tests for seed_map_catalog.py.

Exercises only the isolated workspace: no network, no cloud/D1 service, no
production database. Checks deterministic generation, pinned manifest SHA,
validation failures, full batch atomicity/rollback, second-run idempotence,
failure leaving existing outputs/database untouched, and early-year empty
state through the real map-catalog.mjs handler when Node is available.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLOUD = Path(__file__).resolve().parent
sys.path.insert(0, str(CLOUD))
import seed_map_catalog as seed  # noqa: E402

SCRIPT = CLOUD / "seed_map_catalog.py"
SOURCE = CLOUD.parent / "src" / "published" / "published-zenodo-22179207.json"
SCHEMA = CLOUD / "map-catalog.sql"
WORKER = CLOUD / "map-catalog.mjs"
EXPECTED_SHA = "9db83d2829367b656d0588a1c4e327d43bb83fffbcef2ef7b1bb57233255937a"
LEVEL_ORDER = {"province": 0, "prefecture": 1, "county": 2}
LAYER_FIELDS = ("year", "level", "format", "filename", "url", "bytes", "record_md5")


def file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def run_cli(*args, cwd=None):
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *[str(arg) for arg in args]],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(cwd) if cwd else tempfile.gettempdir(),
        timeout=60,
    )


def canonical_rows_from_source():
    manifest = read_json(SOURCE)
    rows = [{field: row[field] for field in LAYER_FIELDS} for row in manifest["layers"]]
    rows.sort(key=lambda row: (row["year"], LEVEL_ORDER[row["level"]]))
    return rows


def rows_digest(rows) -> str:
    payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def db_snapshot(path: Path):
    con = sqlite3.connect(str(path))
    try:
        rows = con.execute(
            "SELECT year, level, format, filename, url, bytes, record_md5 "
            "FROM map_published_layers "
            "ORDER BY year ASC, CASE level WHEN 'province' THEN 1 "
            "WHEN 'prefecture' THEN 2 ELSE 3 END ASC"
        ).fetchall()
        states = con.execute(
            "SELECT singleton, record_id, source_sha256 FROM map_catalog_state"
        ).fetchall()
        integrity = con.execute("PRAGMA integrity_check").fetchall()
        early = con.execute(
            "SELECT count(*) FROM map_published_layers WHERE year BETWEEN 1949 AND 1999"
        ).fetchone()[0]
        foreign = con.execute(
            "SELECT count(*) FROM map_published_layers WHERE year NOT BETWEEN 2000 AND 2026"
        ).fetchone()[0]
        return rows, states, integrity, early, foreign
    finally:
        con.close()


def write_json(path: Path, obj):
    path.write_text(
        json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return hashlib.sha256(path.read_bytes()).hexdigest()


class SeedMapCatalogTests(unittest.TestCase):
    def test_generation_summary_readback_and_sql_forms(self):
        with tempfile.TemporaryDirectory(prefix="map-catalog-seed-") as tmp:
            tmp = Path(tmp)
            d1_sql = tmp / "d1.sql"
            local_sql = tmp / "local.sql"
            batch_path = tmp / "batch.json"
            summary_path = tmp / "summary.json"
            db_path = tmp / "seed.sqlite"
            result = run_cli(
                "--sql",
                d1_sql,
                "--sqlite-sql",
                local_sql,
                "--d1-batch-json",
                batch_path,
                "--summary",
                summary_path,
                "--db",
                db_path,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr, "")

            summary = read_json(summary_path)
            expected_rows = canonical_rows_from_source()
            self.assertEqual(summary["schema"], "ctamap.map-catalog-seed-summary.v1")
            self.assertEqual(summary["record_id"], 22179207)
            self.assertEqual(summary["doi"], "https://doi.org/10.5281/zenodo.22179207")
            self.assertEqual(summary["source_sha256"], EXPECTED_SHA)
            self.assertEqual(summary["source"]["sha256"], EXPECTED_SHA)
            self.assertEqual(summary["source"]["canonical_sha256"], EXPECTED_SHA)
            self.assertEqual(summary["source"]["canonical_bytes"], 24601)
            # Separate the raw checkout metadata (LF archive or strict Windows
            # core.autocrlf=true CRLF) from the canonical pinned LF digest.
            checkout = SOURCE.read_bytes()
            checkout_lf = checkout.replace(b"\r\n", b"\n")
            checkout_is_crlf = (
                b"\r\n" in checkout
                and b"\r" not in checkout_lf
                and checkout == checkout_lf.replace(b"\n", b"\r\n")
            )
            self.assertEqual(hashlib.sha256(checkout_lf).hexdigest(), EXPECTED_SHA)
            self.assertEqual(len(checkout_lf), 24601)
            self.assertEqual(
                summary["source"]["line_endings"],
                "crlf" if checkout_is_crlf else "lf",
            )
            self.assertEqual(summary["source"]["crlf_normalized"], checkout_is_crlf)
            self.assertEqual(
                summary["source"]["original_sha256"],
                hashlib.sha256(checkout).hexdigest(),
            )
            self.assertEqual(summary["source"]["original_bytes"], len(checkout))
            self.assertEqual(summary["source"]["bytes"], len(checkout))
            if checkout_is_crlf:
                self.assertEqual(
                    summary["source"]["original_sha256"],
                    "e1628af8acb58731e2cfe43f73c9d3a002d82e608a53fb22e174841d401dc90b",
                )
                self.assertEqual(summary["source"]["bytes"], 25345)
            else:
                self.assertEqual(summary["source"]["original_sha256"], EXPECTED_SHA)
                self.assertEqual(summary["source"]["bytes"], 24601)
            self.assertEqual(summary["source"]["schema"], "ctamap.published-zenodo-layers.v1")
            self.assertEqual(summary["layer_count"], 81)
            self.assertEqual(summary["total_bytes"], 2769149952)
            self.assertEqual(
                summary["coverage"],
                {
                    "year_min": 2000,
                    "year_max": 2026,
                    "years_with_rows": 27,
                    "level_counts": {"province": 27, "prefecture": 27, "county": 27},
                    "format_counts": {"gpkg": 81},
                },
            )
            self.assertEqual(
                summary["state"],
                {"singleton": 1, "record_id": 22179207, "source_sha256": EXPECTED_SHA},
            )
            self.assertEqual(summary["rows_sha256"], rows_digest(expected_rows))
            self.assertIn("original-precision", summary["scope_note"])
            self.assertIn("1949-1999", summary["scope_note"])
            self.assertIn("layers=[]", summary["early_year_policy"])

            d1_bytes = d1_sql.read_bytes()
            local_bytes = local_sql.read_bytes()
            batch_bytes = batch_path.read_bytes()
            self.assertEqual(
                hashlib.sha256(d1_bytes).hexdigest(),
                "85adc5868ca7c321505eb7c529fd6669169b134d19c015330ccad7fca52ad0a8",
            )
            self.assertEqual(summary["seed_sql"]["d1"]["bytes"], len(d1_bytes))
            self.assertEqual(
                summary["seed_sql"]["d1"]["sha256"],
                hashlib.sha256(d1_bytes).hexdigest(),
            )
            self.assertEqual(summary["seed_sql"]["d1_batch"]["bytes"], len(batch_bytes))
            self.assertEqual(
                summary["seed_sql"]["d1_batch"]["sha256"],
                hashlib.sha256(batch_bytes).hexdigest(),
            )
            self.assertEqual(
                hashlib.sha256(batch_bytes).hexdigest(),
                "fbb6686d93e0ebb500250323cd68d9a47e96b6eb84beec409288278e23a90dd5",
            )
            batch_info = summary["seed_sql"]["d1_batch"]
            self.assertEqual(batch_info["statements"], 4)
            self.assertEqual(batch_info["endpoint"], seed.D1_BATCH_ENDPOINT)
            self.assertIn("does not explicitly promise a single transaction", batch_info["atomicity"])
            self.assertIn("D1Database.batch()", batch_info["atomicity"])
            self.assertIn("batch array request body", batch_info["evidence"]["rest_batch_api"])
            self.assertIn("does not explicitly", batch_info["evidence"]["rest_batch_api"])
            self.assertIn("D1Database.batch()", batch_info["evidence"]["worker_batch_atomicity"])
            self.assertIn("one SQLite transaction", batch_info["evidence"]["worker_batch_atomicity"])
            self.assertIn("rolls back", batch_info["evidence"]["worker_batch_atomicity"])
            payload = json.loads(batch_bytes.decode("utf-8"))
            self.assertEqual(set(payload), {"batch"})
            self.assertIsInstance(payload["batch"], list)
            self.assertEqual(len(payload["batch"]), 4)
            for item in payload["batch"]:
                self.assertEqual(set(item), {"sql"})
                lowered = item["sql"].strip().upper()
                self.assertFalse(lowered.startswith(("BEGIN", "COMMIT")))
            headers_removed = "\n".join(
                line for line in d1_bytes.decode("utf-8").splitlines()
                if not line.lstrip().startswith("--")
            )
            d1_body_statements = [
                part.strip() for part in headers_removed.split(";") if part.strip()
            ]
            self.assertEqual(len(d1_body_statements), 4)
            self.assertEqual(
                [item["sql"].strip() for item in payload["batch"]],
                d1_body_statements,
            )
            self.assertEqual(summary["seed_sql"]["local_sqlite"]["bytes"], len(local_bytes))
            self.assertEqual(
                summary["seed_sql"]["local_sqlite"]["sha256"],
                hashlib.sha256(local_bytes).hexdigest(),
            )

            d1_text = d1_sql.read_text(encoding="utf-8")
            local_text = local_sql.read_text(encoding="utf-8")
            d1_statement_lines = [
                line.strip()
                for line in d1_text.splitlines()
                if line.strip() and not line.lstrip().startswith("--")
            ]
            self.assertFalse(
                any(
                    line.upper().startswith(("BEGIN", "COMMIT"))
                    for line in d1_statement_lines
                )
            )
            body = "\n".join(d1_statement_lines)
            self.assertIn("DELETE FROM map_published_layers;", body)
            self.assertIn("DELETE FROM map_catalog_state;", body)
            self.assertIn("INSERT INTO map_catalog_state", body)
            self.assertIn("INSERT INTO map_published_layers", body)
            self.assertEqual(body.count("INSERT INTO map_published_layers"), 1)
            self.assertEqual(body.count("INSERT INTO map_catalog_state"), 1)
            local_statement_lines = [
                line.strip()
                for line in local_text.splitlines()
                if line.strip() and not line.lstrip().startswith("--")
            ]
            self.assertEqual(local_statement_lines[0], "BEGIN IMMEDIATE;")
            self.assertEqual(local_statement_lines[-1], "COMMIT;")

            rows, states, integrity, early, foreign = db_snapshot(db_path)
            self.assertEqual(rows, [tuple(row[field] for field in LAYER_FIELDS) for row in expected_rows])
            self.assertEqual(states, [(1, 22179207, EXPECTED_SHA)])
            self.assertEqual(integrity, [("ok",)])
            self.assertEqual(early, 0)
            self.assertEqual(foreign, 0)

            # D1 batch-form statements are valid SQLite SQL and re-runnable as a whole.
            d1_db = tmp / "d1.sqlite"
            con = sqlite3.connect(str(d1_db))
            try:
                con.executescript(SCHEMA.read_text(encoding="utf-8"))
                con.executescript(d1_text)
                con.executescript(d1_text)
            finally:
                con.close()
            rows2, states2, integrity2, early2, foreign2 = db_snapshot(d1_db)
            self.assertEqual(rows2, rows)
            self.assertEqual(states2, states)
            self.assertEqual(integrity2, [("ok",)])
            self.assertEqual((early2, foreign2), (0, 0))

    def test_second_run_reproducible_and_replaces_stale_rows(self):
        with tempfile.TemporaryDirectory(prefix="map-catalog-rerun-") as tmp:
            tmp = Path(tmp)
            db_path = tmp / "seed.sqlite"
            first = tmp / "first"
            second = tmp / "second"
            first.mkdir()
            second.mkdir()
            for directory in (first, second):
                result = run_cli(
                    "--sql", directory / "d1.sql",
                    "--sqlite-sql", directory / "local.sql",
                    "--d1-batch-json", directory / "batch.json",
                    "--summary", directory / "summary.json",
                    "--db", db_path,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
            for name in ("d1.sql", "local.sql", "batch.json", "summary.json"):
                self.assertEqual((first / name).read_bytes(), (second / name).read_bytes())
            original = db_snapshot(db_path)

            # Corrupt state and add a stale out-of-range row; second run replaces the whole set.
            con = sqlite3.connect(str(db_path))
            try:
                con.execute(
                    "INSERT INTO map_published_layers "
                    "(year, level, format, filename, url, bytes, record_md5) "
                    "VALUES (1999, 'province', 'gpkg', 'stale.gpkg', "
                    "'https://example.test/stale', 1, '00000000000000000000000000000000')"
                )
                con.execute("UPDATE map_catalog_state SET record_id=999, source_sha256='bad'")
                con.commit()
            finally:
                con.close()
            self.assertNotEqual(db_snapshot(db_path), original)

            result = run_cli("--db", db_path, "--summary", tmp / "third.json")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(db_snapshot(db_path), original)
            self.assertEqual(read_json(tmp / "third.json")["state"]["record_id"], 22179207)

    def test_default_no_args_outputs_sql_and_summary(self):
        with tempfile.TemporaryDirectory(prefix="map-catalog-default-") as tmp:
            result = run_cli(cwd=tmp)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("-- Generated by web-next/cloud/seed_map_catalog.py", result.stdout)
            self.assertIn("DELETE FROM map_published_layers;", result.stdout)
            summary = json.loads(result.stderr)
            self.assertEqual(summary["source_sha256"], EXPECTED_SHA)
            self.assertEqual(summary["layer_count"], 81)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_failure_preserves_existing_outputs_and_database_state(self):
        with tempfile.TemporaryDirectory(prefix="map-catalog-fail-") as tmp:
            tmp = Path(tmp)
            db_path = tmp / "seed.sqlite"
            d1_sql = tmp / "d1.sql"
            local_sql = tmp / "local.sql"
            batch_path = tmp / "batch.json"
            summary_path = tmp / "summary.json"
            result = run_cli(
                "--sql", d1_sql,
                "--sqlite-sql", local_sql,
                "--d1-batch-json", batch_path,
                "--summary", summary_path,
                "--db", db_path,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            before_files = {
                d1_sql: d1_sql.read_bytes(),
                local_sql: local_sql.read_bytes(),
                batch_path: batch_path.read_bytes(),
                summary_path: summary_path.read_bytes(),
            }
            before_db = db_snapshot(db_path)
            manifest = read_json(SOURCE)

            # Default pin catches whitespace-only source change before touching outputs/db.
            whitespace_source = tmp / "whitespace.json"
            whitespace_source.write_bytes(SOURCE.read_bytes() + b"\n")
            result = run_cli(
                "--source", whitespace_source,
                "--sql", d1_sql,
                "--sqlite-sql", local_sql,
                "--d1-batch-json", batch_path,
                "--summary", summary_path,
                "--db", db_path,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("SHA-256 mismatch", result.stderr)
            for path, content in before_files.items():
                self.assertEqual(path.read_bytes(), content)
            self.assertEqual(db_snapshot(db_path), before_db)

            # Validation error with a recomputed expected SHA still leaves everything untouched.
            bad = copy.deepcopy(manifest)
            bad["layers"][0]["url"] = "https://example.test/not-zenodo.gpkg"
            bad_source = tmp / "bad-url.json"
            bad_sha = write_json(bad_source, bad)
            result = run_cli(
                "--source", bad_source,
                "--expect-sha256", bad_sha,
                "--sql", d1_sql,
                "--sqlite-sql", local_sql,
                "--d1-batch-json", batch_path,
                "--summary", summary_path,
                "--db", db_path,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("URL", result.stderr)
            for path, content in before_files.items():
                self.assertEqual(path.read_bytes(), content)
            self.assertEqual(db_snapshot(db_path), before_db)

            # Local transaction rollback: failure after DELETEs must restore previous rows/state.
            local_text = local_sql.read_text(encoding="utf-8")
            broken_text = local_text.replace(
                f"INSERT INTO map_catalog_state (singleton, record_id, source_sha256) "
                f"VALUES (1, 22179207, '{EXPECTED_SHA}');",
                "INSERT INTO map_catalog_state (singleton, record_id, source_sha256) "
                "VALUES (1, 22179207, NULL);",
                1,
            )
            self.assertNotEqual(broken_text, local_text)
            con = sqlite3.connect(str(db_path), isolation_level=None)
            with self.assertRaises(sqlite3.IntegrityError):
                seed.apply_local_sql(con, broken_text)
            con.close()
            self.assertEqual(db_snapshot(db_path), before_db)

    def test_validation_rejects_tampering(self):
        manifest = read_json(SOURCE)

        def mutate(name, fn):
            obj = copy.deepcopy(manifest)
            fn(obj)
            return name, obj, None

        cases = [
            mutate("schema", lambda o: o.__setitem__("schema", "other.schema")),
            mutate("record_id", lambda o: o.__setitem__("record_id", 22179208)),
            mutate("doi", lambda o: o.__setitem__("doi", "https://doi.org/10.1/0")),
            mutate("license", lambda o: o.__setitem__("record_license", "MIT")),
            mutate("missing_top", lambda o: o.pop("precision_note")),
            mutate("extra_top", lambda o: o.__setitem__("unexpected", True)),
            mutate("bad_date", lambda o: o.__setitem__("snapshot_date", "2026/12/18")),
            mutate("empty_note", lambda o: o.__setitem__("precision_note", " ")),
            mutate("scale_80", lambda o: o["layers"].pop()),
            mutate("scale_82", lambda o: o["layers"].append(copy.deepcopy(o["layers"][0]))),
            mutate(
                "duplicate_pair",
                lambda o: o["layers"].__setitem__(80, copy.deepcopy(o["layers"][0])),
            ),
            mutate("missing_field", lambda o: o["layers"][0].pop("record_md5")),
            mutate("extra_field", lambda o: o["layers"][0].__setitem__("extra", 1)),
            mutate("year", lambda o: o["layers"][0].__setitem__("year", 1999)),
            mutate("level", lambda o: o["layers"][0].__setitem__("level", "city")),
            mutate("format", lambda o: o["layers"][0].__setitem__("format", "zip")),
            mutate("filename", lambda o: o["layers"][0].__setitem__("filename", "wrong.gpkg")),
            mutate(
                "filename_unsafe",
                lambda o: o["layers"][0].__setitem__(
                    "filename", "../" + o["layers"][0]["filename"]
                ),
            ),
            mutate(
                "url_host",
                lambda o: o["layers"][0].__setitem__(
                    "url",
                    "https://example.test/api/records/22179207/files/"
                    + o["layers"][0]["filename"]
                    + "/content",
                ),
            ),
            mutate(
                "url_http",
                lambda o: o["layers"][0].__setitem__(
                    "url", o["layers"][0]["url"].replace("https://", "http://", 1)
                ),
            ),
            mutate(
                "url_query",
                lambda o: o["layers"][0].__setitem__(
                    "url",
                    o["layers"][0]["url"] + "?download=1",
                ),
            ),
            mutate("bytes_zero", lambda o: o["layers"][0].__setitem__("bytes", 0)),
            mutate("bytes_bool", lambda o: o["layers"][0].__setitem__("bytes", True)),
            mutate("bytes_str", lambda o: o["layers"][0].__setitem__("bytes", "123")),
            mutate(
                "md5_upper",
                lambda o: o["layers"][0].__setitem__(
                    "record_md5", o["layers"][0]["record_md5"].upper()
                ),
            ),
            mutate("md5_short", lambda o: o["layers"][0].__setitem__("record_md5", "abcd")),
        ]
        expected_markers = {
            "schema": "manifest schema",
            "record_id": "record_id",
            "doi": "manifest doi",
            "license": "record_license",
            "missing_top": "missing top-level",
            "extra_top": "unexpected top-level",
            "bad_date": "snapshot_date",
            "empty_note": "precision_note",
            "scale_80": "layer scale mismatch",
            "scale_82": "layer scale mismatch",
            "duplicate_pair": "duplicate year/level",
            "missing_field": "missing fields",
            "extra_field": "unexpected fields",
            "year": "invalid year",
            "level": "invalid level",
            "format": "format must",
            "filename": "filename",
            "filename_unsafe": "filename",
            "url_host": "URL",
            "url_http": "URL",
            "url_query": "URL",
            "bytes_zero": "bytes",
            "bytes_bool": "bytes",
            "bytes_str": "bytes",
            "md5_upper": "record_md5",
            "md5_short": "record_md5",
        }
        with tempfile.TemporaryDirectory(prefix="map-catalog-invalid-") as tmp:
            tmp = Path(tmp)
            for name, obj, _ in cases:
                source = tmp / f"{name}.json"
                source_sha = write_json(source, obj)
                d1_sql = tmp / f"{name}.sql"
                summary_path = tmp / f"{name}.summary.json"
                result = run_cli(
                    "--source", source,
                    "--expect-sha256", source_sha,
                    "--sql", d1_sql,
                    "--summary", summary_path,
                )
                self.assertNotEqual(result.returncode, 0, name)
                self.assertIn(expected_markers[name], result.stderr, f"{name}: {result.stderr}")
                self.assertFalse(d1_sql.exists(), name)
                self.assertFalse(summary_path.exists(), name)

            # Missing file, invalid JSON, duplicate JSON key, and default SHA pin failure.
            result = run_cli("--source", tmp / "absent.json")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("not found", result.stderr)

            invalid_json = tmp / "invalid.json"
            invalid_json.write_text("{not json", encoding="utf-8")
            invalid_sha = file_sha(invalid_json)
            result = run_cli(
                "--source", invalid_json,
                "--expect-sha256", invalid_sha,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("invalid JSON", result.stderr)

            duplicate_text = SOURCE.read_text(encoding="utf-8").replace(
                '"record_id": 22179207,',
                '"record_id": 22179207,\n  "record_id": 22179207,',
                1,
            )
            duplicate_json = tmp / "duplicate-key.json"
            duplicate_json.write_text(duplicate_text, encoding="utf-8")
            duplicate_sha = file_sha(duplicate_json)
            result = run_cli(
                "--source", duplicate_json,
                "--expect-sha256", duplicate_sha,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("duplicate JSON key", result.stderr)

            pinned_fail = tmp / "pinned.json"
            pinned_fail.write_bytes(SOURCE.read_bytes() + b" ")
            result = run_cli("--source", pinned_fail)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("SHA-256 mismatch", result.stderr)

            result = run_cli("--sql", "-", "--summary", "-")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("only one output", result.stderr)

    def test_lf_and_strict_crlf_inputs_keep_seed_sql_and_record_original_sha(self):
        # Normalize whatever line endings this checkout has to the canonical LF
        # control, then rebuild strict CRLF from it as the positive control.
        checkout = SOURCE.read_bytes()
        canonical = checkout.replace(b"\r\n", b"\n")
        crlf = canonical.replace(b"\n", b"\r\n")
        self.assertIn(checkout, (canonical, crlf))
        self.assertEqual(hashlib.sha256(canonical).hexdigest(), EXPECTED_SHA)
        self.assertEqual(len(canonical), 24601)
        self.assertEqual(
            hashlib.sha256(crlf).hexdigest(),
            "e1628af8acb58731e2cfe43f73c9d3a002d82e608a53fb22e174841d401dc90b",
        )
        self.assertEqual(len(crlf), 25345)
        self.assertEqual(crlf.replace(b"\r\n", b"\n"), canonical)
        with tempfile.TemporaryDirectory(prefix="map-catalog-lines-") as tmp:
            tmp = Path(tmp)
            lf_dir = tmp / "lf"
            crlf_dir = tmp / "crlf"
            lf_dir.mkdir()
            crlf_dir.mkdir()
            lf_source = lf_dir / "published-zenodo-22179207.json"
            crlf_source = crlf_dir / "published-zenodo-22179207.json"
            lf_source.write_bytes(canonical)
            crlf_source.write_bytes(crlf)
            results = {}
            for name, source in (("lf", lf_source), ("crlf", crlf_source)):
                out = tmp / f"out-{name}"
                out.mkdir()
                result = run_cli(
                    "--source", source,
                    "--sql", out / "d1.sql",
                    "--sqlite-sql", out / "local.sql",
                    "--d1-batch-json", out / "batch.json",
                    "--summary", out / "summary.json",
                )
                self.assertEqual(result.returncode, 0, f"{name}: {result.stderr}")
                results[name] = {
                    "dir": out,
                    "summary": read_json(out / "summary.json"),
                }

            lf_summary = results["lf"]["summary"]
            crlf_summary = results["crlf"]["summary"]
            for summary in (lf_summary, crlf_summary):
                self.assertEqual(summary["source_sha256"], EXPECTED_SHA)
                self.assertEqual(summary["state"]["source_sha256"], EXPECTED_SHA)
                self.assertEqual(summary["source"]["sha256"], EXPECTED_SHA)
                self.assertEqual(summary["source"]["canonical_sha256"], EXPECTED_SHA)
                self.assertEqual(summary["source"]["canonical_bytes"], 24601)
                self.assertEqual(summary["rows_sha256"], lf_summary["rows_sha256"])
            self.assertEqual(lf_summary["source"]["line_endings"], "lf")
            self.assertEqual(lf_summary["source"]["original_sha256"], EXPECTED_SHA)
            self.assertEqual(lf_summary["source"]["original_bytes"], 24601)
            self.assertFalse(lf_summary["source"]["crlf_normalized"])
            self.assertEqual(crlf_summary["source"]["line_endings"], "crlf")
            self.assertEqual(
                crlf_summary["source"]["original_sha256"],
                "e1628af8acb58731e2cfe43f73c9d3a002d82e608a53fb22e174841d401dc90b",
            )
            self.assertEqual(crlf_summary["source"]["original_bytes"], 25345)
            self.assertEqual(crlf_summary["source"]["bytes"], 25345)
            self.assertTrue(crlf_summary["source"]["crlf_normalized"])
            self.assertEqual(crlf_summary["seed_sql"], lf_summary["seed_sql"])

            for name in ("d1.sql", "local.sql", "batch.json"):
                self.assertEqual(
                    (results["lf"]["dir"] / name).read_bytes(),
                    (results["crlf"]["dir"] / name).read_bytes(),
                    name,
                )

            # Arbitrary variants are not treated as the same pinned attestation.
            variants = {
                "mixed": crlf.replace(b"\r\n", b"\n", 1),
                "crlf_extra_newline": crlf + b"\r\n",
            }
            for variant_name, data in variants.items():
                source = tmp / f"{variant_name}.json"
                source.write_bytes(data)
                d1_out = tmp / f"{variant_name}.sql"
                summary_out = tmp / f"{variant_name}.summary.json"
                result = run_cli(
                    "--source", source,
                    "--sql", d1_out,
                    "--summary", summary_out,
                )
                self.assertNotEqual(result.returncode, 0, variant_name)
                self.assertIn("SHA-256 mismatch", result.stderr, variant_name)
                self.assertIn("strict whole-file LF<->CRLF equivalent", result.stderr, variant_name)
                self.assertFalse(d1_out.exists(), variant_name)
                self.assertFalse(summary_out.exists(), variant_name)

    @unittest.skipUnless(
        WORKER.is_file() and SCHEMA.is_file() and shutil.which("node"),
        "requires sibling map-catalog.mjs, map-catalog.sql and node",
    )
    def test_real_map_catalog_handler_readback_and_early_year_empty_state(self):
        with tempfile.TemporaryDirectory(prefix="map-catalog-worker-") as tmp:
            tmp = Path(tmp)
            db_path = tmp / "seed.sqlite"
            result = run_cli("--db", db_path, "--summary", tmp / "summary.json")
            self.assertEqual(result.returncode, 0, result.stderr)

            js = f"""
import {{ DatabaseSync }} from 'node:sqlite';
import {{ pathToFileURL }} from 'node:url';
const {{ handleMapCatalog }} = await import(pathToFileURL({json.dumps(str(WORKER))}).href);
const sql = new DatabaseSync({json.dumps(str(db_path))});
function binding(db) {{
  return {{ prepare(query) {{ return {{ bind(...params) {{ return {{
    async first() {{ return db.prepare(query).get(...params) ?? null; }},
    async all() {{ return {{ results: db.prepare(query).all(...params) }}; }},
    async run() {{ return db.prepare(query).run(...params); }},
  }}; }} }}; }} }}; }}
const env = {{ MAP_CATALOG: binding(sql) }};
async function call(path) {{
  const response = await handleMapCatalog(new Request('https://example.test' + path), env);
  const text = await response.text();
  return {{ status: response.status, data: text ? JSON.parse(text) : null }};
}}
const out = {{
  all: await call('/api/map-catalog'),
  early1955: await call('/api/map-catalog?year=1955'),
  early1949: await call('/api/map-catalog?year=1949&level=province'),
  county2000: await call('/api/map-catalog?year=2000&level=county'),
}};
sql.close();
console.log(JSON.stringify(out));
"""
            proc = subprocess.run(
                ["node", "--input-type=module", "-e", js],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            expected_rows = canonical_rows_from_source()

            all_resp = payload["all"]
            self.assertEqual(all_resp["status"], 200)
            self.assertEqual(all_resp["data"]["schema"], "ctamap.map-catalog.v1")
            self.assertEqual(all_resp["data"]["record_id"], 22179207)
            self.assertEqual(all_resp["data"]["doi"], "https://doi.org/10.5281/zenodo.22179207")
            self.assertEqual(all_resp["data"]["source_sha256"], EXPECTED_SHA)
            self.assertEqual(all_resp["data"]["layers"], expected_rows)
            for layer in all_resp["data"]["layers"]:
                self.assertEqual(set(layer), set(LAYER_FIELDS))

            for key in ("early1955", "early1949"):
                resp = payload[key]
                self.assertEqual(resp["status"], 200, key)
                self.assertEqual(resp["data"]["layers"], [], key)
                self.assertEqual(resp["data"]["record_id"], 22179207, key)
                self.assertEqual(resp["data"]["doi"], "https://doi.org/10.5281/zenodo.22179207", key)
                self.assertEqual(resp["data"]["source_sha256"], EXPECTED_SHA, key)

            county2000 = payload["county2000"]
            self.assertEqual(county2000["status"], 200)
            expected_county = [
                row for row in expected_rows
                if row["year"] == 2000 and row["level"] == "county"
            ]
            self.assertEqual(county2000["data"]["layers"], expected_county)


if __name__ == "__main__":
    unittest.main(verbosity=2)
