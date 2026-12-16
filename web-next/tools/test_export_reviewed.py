"""Isolated tests for tools/export_reviewed.py.

Every database and output lives under a temporary directory.  The tests never
read or write runtime/proposals.sqlite, the configured CTAmap catalog, or git.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import export_reviewed  # noqa: E402

TOOL_PATH = TOOLS_DIR / "export_reviewed.py"
_SECRET_COUNTER = itertools.count(1)


def _next_secret():
    return next(_SECRET_COUNTER)


def create_catalog(path: Path, features):
    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        CREATE TABLE feature (
            year INTEGER NOT NULL,
            level TEXT NOT NULL,
            province TEXT NOT NULL,
            fid INTEGER NOT NULL,
            feature_id TEXT NOT NULL UNIQUE,
            geometry_id TEXT NOT NULL,
            properties TEXT NOT NULL,
            PRIMARY KEY (year, level, province, fid)
        ) WITHOUT ROWID
        """
    )
    for fid, feature in enumerate(features, start=1):
        properties = {
            "featureId": feature["featureId"],
            "year": feature["year"],
            "level": feature["level"],
            "provinceCode": feature["province"],
            "provinceName": feature.get("provinceName", "测试省"),
            "code": feature["code"],
            "name": feature["name"],
            "kind": feature.get("kind", "测试"),
        }
        if feature.get("note") is not None:
            properties["note"] = feature["note"]
        properties.update(feature.get("properties", {}))
        conn.execute(
            "INSERT INTO feature VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                feature["year"],
                feature["level"],
                feature["province"],
                fid,
                feature["featureId"],
                f"geometry-{fid}",
                json.dumps(properties, ensure_ascii=False),
            ),
        )
    conn.commit()
    conn.close()


def create_local_db(path: Path, with_review_tables=False):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE proposals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            year INTEGER NOT NULL,
            level TEXT NOT NULL,
            province TEXT NOT NULL,
            feature_id TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '',
            field TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT NOT NULL,
            reason TEXT NOT NULL,
            source TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            dedupe_key TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    if with_review_tables:
        conn.execute(
            """
            CREATE TABLE site_review_state (
                proposal_id INTEGER PRIMARY KEY,
                status TEXT NOT NULL,
                reason TEXT,
                reviewed_at TEXT,
                reviewer TEXT NOT NULL,
                content_hash TEXT,
                event_id INTEGER,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE site_review_event (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                proposal_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                prev_status TEXT NOT NULL,
                new_status TEXT NOT NULL,
                reason TEXT NOT NULL,
                reviewer TEXT NOT NULL,
                content_hash TEXT,
                request_id TEXT,
                request_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
    conn.commit()
    return conn


def add_local(
    conn,
    feature,
    field,
    old_value,
    new_value,
    status="accepted",
    year=None,
    level=None,
    province=None,
):
    counter = _next_secret()
    cursor = conn.execute(
        """
        INSERT INTO proposals (
            year, level, province, feature_id, name, field, old_value,
            new_value, reason, source, status, dedupe_key, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            feature["year"] if year is None else year,
            feature["level"] if level is None else level,
            feature["province"] if province is None else province,
            feature["featureId"],
            feature["name"],
            field,
            old_value,
            new_value,
            f"PRIVATE-REASON-{counter}",
            f"PRIVATE-SOURCE-{counter}",
            status,
            f"DEDUPE-SECRET-{counter}",
            "2026-01-01T00:00:00Z",
        ),
    )
    conn.commit()
    return cursor.lastrowid


def local_content_hash(conn, proposal_id):
    row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    material = [
        row["id"],
        row["year"],
        row["level"],
        row["province"],
        row["feature_id"],
        row["name"],
        row["field"],
        row["old_value"],
        row["new_value"],
        row["reason"],
        row["source"],
        row["dedupe_key"],
        row["created_at"],
    ]
    text = json.dumps(material, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def add_local_state(
    conn,
    proposal_id,
    status="accepted",
    content_hash=None,
    reviewed_at="2026-01-02T00:00:00Z",
):
    conn.execute(
        """
        INSERT INTO site_review_state (
            proposal_id, status, reason, reviewed_at, reviewer, content_hash,
            event_id, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            proposal_id,
            status,
            "PRIVATE-STATE-REASON",
            reviewed_at,
            "PRIVATE-REVIEWER",
            content_hash,
            None,
            reviewed_at,
        ),
    )
    conn.commit()


def add_local_event(
    conn,
    proposal_id,
    action,
    prev_status,
    new_status,
    created_at="2026-01-02T00:00:00Z",
):
    counter = _next_secret()
    conn.execute(
        """
        INSERT INTO site_review_event (
            proposal_id, action, prev_status, new_status, reason, reviewer,
            content_hash, request_id, request_hash, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            proposal_id,
            action,
            prev_status,
            new_status,
            f"PRIVATE-EVENT-REASON-{counter}",
            "PRIVATE-EVENT-REVIEWER",
            None,
            f"PRIVATE-REQUEST-{counter}",
            f"PRIVATE-REQUEST-HASH-{counter}",
            created_at,
        ),
    )
    conn.commit()


def create_d1_db(path: Path):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE web_proposals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner TEXT NOT NULL,
            year INTEGER NOT NULL,
            level TEXT NOT NULL,
            province TEXT NOT NULL,
            feature_id TEXT NOT NULL,
            name TEXT NOT NULL,
            field TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT NOT NULL,
            reason TEXT NOT NULL,
            source TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            version INTEGER NOT NULL DEFAULT 0,
            dedupe_key TEXT NOT NULL,
            created_at TEXT NOT NULL,
            review_reason TEXT,
            reviewed_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE web_review_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            proposal_id INTEGER NOT NULL,
            actor TEXT NOT NULL,
            request_id TEXT,
            request_hash TEXT NOT NULL,
            action TEXT NOT NULL,
            expected_version INTEGER NOT NULL,
            previous_status TEXT NOT NULL,
            new_status TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def add_d1(
    conn,
    feature,
    field,
    old_value,
    new_value,
    status="accepted",
    reviewed_at="2026-01-02T00:00:00Z",
):
    counter = _next_secret()
    cursor = conn.execute(
        """
        INSERT INTO web_proposals (
            owner, year, level, province, feature_id, name, field, old_value,
            new_value, reason, source, status, version, dedupe_key, created_at,
            review_reason, reviewed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            f"OWNER-SECRET-{counter}",
            feature["year"],
            feature["level"],
            feature["province"],
            feature["featureId"],
            feature["name"],
            field,
            old_value,
            new_value,
            f"REASON-SECRET-{counter}",
            f"SOURCE-SECRET-{counter}",
            status,
            1,
            f"D1-DEDUPE-SECRET-{counter}",
            "2026-01-01T00:00:00Z",
            f"REVIEW-SECRET-{counter}",
            reviewed_at,
        ),
    )
    conn.commit()
    return cursor.lastrowid


def add_d1_event(
    conn,
    proposal_id,
    action,
    previous_status,
    new_status,
    created_at="2026-01-02T00:00:00Z",
):
    counter = _next_secret()
    conn.execute(
        """
        INSERT INTO web_review_events (
            proposal_id, actor, request_id, request_hash, action,
            expected_version, previous_status, new_status, reason, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            proposal_id,
            f"ACTOR-SECRET-{counter}",
            f"REQUEST-ID-SECRET-{counter}",
            f"REQUEST-HASH-SECRET-{counter}",
            action,
            0,
            previous_status,
            new_status,
            f"EVENT-REASON-SECRET-{counter}",
            created_at,
        ),
    )
    conn.commit()


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def all_json_keys(value):
    keys = set()
    if isinstance(value, dict):
        keys.update(value)
        for item in value.values():
            keys.update(all_json_keys(item))
    elif isinstance(value, list):
        for item in value:
            keys.update(all_json_keys(item))
    return keys


class ExportReviewedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.catalog = self.root / "catalog.sqlite"
        self.db = self.root / "proposals.sqlite"
        self.out = self.root / "out"
        self.features = [
            {
                "featureId": "f1",
                "year": 2020,
                "level": "county",
                "province": "110000",
                "code": "110101",
                "name": "甲旧",
            },
            {
                "featureId": "f2",
                "year": 2020,
                "level": "county",
                "province": "110000",
                "code": "110102",
                "name": "乙旧",
            },
            {
                "featureId": "f3",
                "year": 2021,
                "level": "province",
                "province": "110000",
                "code": "110000",
                "name": "丙旧",
            },
            {
                "featureId": "f4",
                "year": 2020,
                "level": "county",
                "province": "110000",
                "code": "110103",
                "name": "丁旧",
            },
        ]
        create_catalog(self.catalog, self.features)

    def combined_output(self):
        data = b""
        for path in sorted(self.out.glob("*.json")):
            data += path.read_bytes()
        return data.decode("utf-8")

    def test_local_export_snapshot_index_verification_and_no_overwrite(self):
        before_catalog = self.catalog.read_bytes()
        conn = create_local_db(self.db)
        f1, f2, f3, f4 = self.features

        id_name = add_local(conn, f1, "name", "甲旧", "甲新")
        id_code = add_local(conn, f1, "code", "110101", "110199")
        id_note = add_local(conn, f1, "note", None, "新增备注")
        id_old = add_local(conn, f2, "name", "错误旧值", "乙新")
        id_missing = add_local(
            conn,
            {
                "featureId": "missing-feature",
                "year": 2020,
                "level": "county",
                "province": "110000",
                "name": "无基线",
            },
            "name",
            None,
            "无基线新值",
        )
        id_identity = add_local(
            conn, f3, "name", "丙旧", "丙新", year=2020, level="county"
        )
        geometry_new = (
            '{"type":"Polygon","coordinates":'
            "[[[123.456,45.678],[124.0,45.678],[124.0,46.0],[123.456,45.678]]]}"
        )
        id_geometry = add_local(conn, f1, "geometry", None, geometry_new)
        add_local(conn, f2, "name", "乙旧", "待审新", status="pending")
        id_conflict_a = add_local(conn, f4, "name", "丁旧", "冲突A")
        id_conflict_b = add_local(conn, f4, "name", "丁旧", "冲突B")
        id_second_code = add_local(conn, f2, "code", "110102", "110188")
        id_duplicate = add_local(conn, f1, "name", "甲旧", "甲新")
        conn.close()
        before_db = self.db.read_bytes()

        report = export_reviewed.export_reviewed(
            self.db, self.catalog, self.out, version="v1", source_format="local"
        )
        self.assertEqual(report["revision"], "v1")
        snapshot = load_json(self.out / report["snapshot"]["file"])
        index = load_json(self.out / report["index"]["file"])
        combined = self.combined_output()

        self.assertEqual(snapshot["kind"], "ctamap-attribute-revision-snapshot")
        self.assertEqual(index["kind"], "ctamap-attribute-revision-index")
        self.assertEqual(snapshot["provenance"]["format"], "local-sqlite")
        self.assertEqual(
            snapshot["baseline"], {"format": "ctamap-catalog-sqlite", "matchBy": "featureId"}
        )
        self.assertEqual(snapshot["geometry"]["published"], False)
        self.assertEqual(snapshot["summary"]["geometryPublished"], 0)
        self.assertEqual(snapshot["summary"]["acceptedCandidates"], 11)
        self.assertEqual(snapshot["summary"]["publishedChanges"], 4)
        self.assertEqual(snapshot["summary"]["changedFeatures"], 2)
        self.assertEqual(snapshot["summary"]["geometryWithheld"], 1)

        changes = {
            (change["featureId"], change["field"]): change
            for change in snapshot["changes"]
        }
        self.assertEqual(
            set(changes), {("f1", "name"), ("f1", "code"), ("f1", "note"), ("f2", "code")}
        )
        name_change = changes[("f1", "name")]
        self.assertEqual(name_change["oldValue"], "甲旧")
        self.assertEqual(name_change["newValue"], "甲新")
        self.assertEqual(name_change["proposalIds"], [id_name, id_duplicate])
        self.assertEqual(name_change["proposalId"], id_duplicate)
        self.assertEqual(changes[("f1", "code")]["proposalId"], id_code)
        self.assertEqual(changes[("f1", "note")]["oldValue"], None)
        self.assertEqual(changes[("f1", "note")]["newValue"], "新增备注")
        self.assertEqual(changes[("f2", "code")]["proposalId"], id_second_code)

        issues = {}
        for item in snapshot["conflicts"]:
            issues.setdefault(item["proposalId"], []).append(item["issue"])
        self.assertEqual(issues[id_old], ["old_value_mismatch"])
        self.assertEqual(issues[id_missing], ["missing_baseline_feature"])
        self.assertEqual(issues[id_identity], ["identity_mismatch"])
        self.assertEqual(issues[id_conflict_a], ["conflicting_accepted_proposals"])
        self.assertEqual(issues[id_conflict_b], ["conflicting_accepted_proposals"])
        self.assertEqual(
            {item["proposalId"] for item in snapshot["geometry"]["withheld"]},
            {id_geometry},
        )
        self.assertEqual(snapshot["withdrawn"], [])
        self.assertNotIn("123.456", combined)
        self.assertNotIn("geometry", json.dumps(snapshot["changes"]))
        self.assertNotIn("PRIVATE-REASON", combined)
        self.assertNotIn("PRIVATE-SOURCE", combined)
        self.assertNotIn("DEDUPE-SECRET", combined)

        self.assertEqual(
            set(index["byFeature"]), {"f1", "f2"}
        )
        self.assertEqual(
            [item["field"] for item in index["byFeature"]["f1"]["changes"]],
            ["code", "name", "note"],
        )
        self.assertEqual(
            index["snapshot"]["sha256"],
            hashlib.sha256((self.out / report["snapshot"]["file"]).read_bytes()).hexdigest(),
        )
        self.assertEqual(index["snapshot"]["file"], report["snapshot"]["file"])
        self.assertEqual(index["summary"], snapshot["summary"])

        self.assertEqual(self.catalog.read_bytes(), before_catalog)
        self.assertEqual(self.db.read_bytes(), before_db)

        version_one_snapshot = (self.out / report["snapshot"]["file"]).read_bytes()
        version_one_index = (self.out / report["index"]["file"]).read_bytes()
        with self.assertRaises(FileExistsError):
            export_reviewed.export_reviewed(
                self.db, self.catalog, self.out, version="v1"
            )
        self.assertEqual(
            (self.out / report["snapshot"]["file"]).read_bytes(), version_one_snapshot
        )
        self.assertEqual(
            (self.out / report["index"]["file"]).read_bytes(), version_one_index
        )

        report_two = export_reviewed.export_reviewed(
            self.db, self.catalog, self.out, version="v2"
        )
        self.assertNotEqual(report_two["snapshot"]["file"], report["snapshot"]["file"])
        self.assertEqual(
            (self.out / report["snapshot"]["file"]).read_bytes(), version_one_snapshot
        )

    def test_local_review_state_stale_withdrawn_and_history_conflict(self):
        conn = create_local_db(self.db, with_review_tables=True)
        f1, f2, f3, f4 = self.features
        id_valid = add_local(conn, f1, "name", "甲旧", "甲新")
        id_stale = add_local(conn, f2, "name", "乙旧", "乙新")
        id_state_pending = add_local(conn, f3, "name", "丙旧", "丙新")
        id_history = add_local(conn, f4, "name", "丁旧", "丁新")
        feature_e = {
            "featureId": "f5",
            "year": 2020,
            "level": "county",
            "province": "110000",
            "code": "110105",
            "name": "戊旧",
        }
        id_withdrawn = add_local(conn, feature_e, "name", "戊旧", "戊新", status="pending")
        id_valid_again = add_local(conn, f4, "code", "110103", "110177")

        add_local_state(conn, id_valid, content_hash=local_content_hash(conn, id_valid))
        add_local_state(conn, id_stale, content_hash="0" * 64)
        add_local_state(conn, id_state_pending, status="pending", content_hash=None)
        add_local_event(conn, id_history, "accept", "pending", "accepted")
        add_local_event(conn, id_history, "revert", "accepted", "pending")
        add_local_event(conn, id_withdrawn, "accept", "pending", "accepted")
        add_local_event(conn, id_withdrawn, "revert", "accepted", "pending")
        conn.close()

        report = export_reviewed.export_reviewed(
            self.db, self.catalog, self.out, version="review-v1"
        )
        snapshot = load_json(self.out / report["snapshot"]["file"])
        issues = {item["proposalId"]: item["issue"] for item in snapshot["conflicts"]}
        self.assertIn("stale_review", issues.values())
        self.assertIn("review_state_mismatch", issues.values())
        self.assertEqual(issues[id_history], "review_history_conflict")
        self.assertNotIn(id_state_pending, [item["proposalId"] for item in snapshot["changes"]])
        published = {(item["featureId"], item["field"]) for item in snapshot["changes"]}
        self.assertEqual(published, {("f1", "name"), ("f4", "code")})
        withdrawn_ids = {item["proposalId"] for item in snapshot["withdrawn"]}
        self.assertEqual(withdrawn_ids, {id_history, id_withdrawn})
        self.assertIn(id_valid_again, [item["proposalId"] for item in snapshot["changes"]])
        self.assertEqual(snapshot["summary"]["withdrawn"], 2)
        self.assertEqual(snapshot["summary"]["acceptedCandidates"], 5)

    def test_d1_export_redacts_private_fields_and_checks_review_history(self):
        before_catalog = self.catalog.read_bytes()
        conn = create_d1_db(self.db)
        f1, f2, f3, f4 = self.features
        id_name = add_d1(conn, f1, "name", "甲旧", "甲新")
        id_code = add_d1(conn, f2, "code", "110102", "110188")
        id_withdrawn = add_d1(conn, f3, "name", "丙旧", "丙新", status="pending")
        id_stale_accepted = add_d1(conn, f4, "name", "丁旧", "丁新")
        id_note = add_d1(conn, f1, "note", None, "D1备注")
        add_d1(conn, f2, "name", "乙旧", "从未审阅", status="pending")
        add_d1_event(conn, id_name, "accept", "pending", "accepted")
        add_d1_event(conn, id_withdrawn, "accept", "pending", "accepted")
        add_d1_event(conn, id_withdrawn, "revert", "accepted", "pending")
        add_d1_event(conn, id_stale_accepted, "accept", "pending", "accepted")
        add_d1_event(conn, id_stale_accepted, "revert", "accepted", "pending")
        conn.close()
        before_db = self.db.read_bytes()

        report = export_reviewed.export_reviewed(
            self.db, self.catalog, self.out, version="d1-v1", source_format="d1"
        )
        snapshot = load_json(self.out / report["snapshot"]["file"])
        index = load_json(self.out / report["index"]["file"])
        text = self.combined_output()

        self.assertEqual(snapshot["provenance"]["format"], "d1-export-sqlite")
        self.assertEqual(snapshot["summary"]["acceptedCandidates"], 4)
        changes = {(item["featureId"], item["field"]): item for item in snapshot["changes"]}
        self.assertEqual(set(changes), {("f1", "name"), ("f1", "note"), ("f2", "code")})
        self.assertEqual(changes[("f1", "name")]["proposalIds"], [id_name])
        self.assertEqual(changes[("f1", "note")]["newValue"], "D1备注")
        self.assertEqual(changes[("f2", "code")]["proposalId"], id_code)
        self.assertEqual(
            {item["proposalId"] for item in snapshot["withdrawn"]},
            {id_withdrawn, id_stale_accepted},
        )
        issues = {item["proposalId"]: item["issue"] for item in snapshot["conflicts"]}
        self.assertEqual(issues, {id_stale_accepted: "review_history_conflict"})
        self.assertEqual(snapshot["geometry"]["published"], False)
        self.assertEqual(self.db.read_bytes(), before_db)
        self.assertEqual(self.catalog.read_bytes(), before_catalog)

        for marker in (
            "OWNER-SECRET",
            "REASON-SECRET",
            "SOURCE-SECRET",
            "REVIEW-SECRET",
            "ACTOR-SECRET",
            "REQUEST-ID-SECRET",
            "REQUEST-HASH-SECRET",
            "EVENT-REASON-SECRET",
            "D1-DEDUPE-SECRET",
        ):
            self.assertNotIn(marker, text)
        forbidden_keys = {
            "owner",
            "actor",
            "reviewer",
            "reason",
            "source",
            "requestId",
            "request_id",
            "requestHash",
            "request_hash",
            "reviewReason",
            "review_reason",
            "dedupeKey",
            "dedupe_key",
            "createdAt",
            "created_at",
        }
        self.assertFalse(forbidden_keys & all_json_keys(snapshot))
        self.assertFalse(forbidden_keys & all_json_keys(index))
        self.assertEqual(
            index["snapshot"]["sha256"],
            hashlib.sha256((self.out / report["snapshot"]["file"]).read_bytes()).hexdigest(),
        )

    def test_cli_and_exclusive_output_rollback(self):
        conn = create_local_db(self.db)
        add_local(conn, self.features[0], "name", "甲旧", "甲新")
        conn.close()
        before = self.db.read_bytes()
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(TOOL_PATH),
                "--db",
                str(self.db),
                "--catalog",
                str(self.catalog),
                "--out-dir",
                str(self.out),
                "--version",
                "cli-v1",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            cwd=str(self.root),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        snapshot_path = self.out / report["snapshot"]["file"]
        index_path = self.out / report["index"]["file"]
        self.assertTrue(snapshot_path.is_file())
        self.assertTrue(index_path.is_file())
        self.assertEqual(self.db.read_bytes(), before)
        first_snapshot = snapshot_path.read_bytes()
        first_index = index_path.read_bytes()

        again = subprocess.run(
            [
                sys.executable,
                "-B",
                str(TOOL_PATH),
                "--db",
                str(self.db),
                "--catalog",
                str(self.catalog),
                "--out-dir",
                str(self.out),
                "--version",
                "cli-v1",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            cwd=str(self.root),
        )
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("已存在", again.stderr)
        self.assertEqual(snapshot_path.read_bytes(), first_snapshot)
        self.assertEqual(index_path.read_bytes(), first_index)

        blocked_version = "cli-v2"
        blocked_index = self.out / f"ctamap-attribute-revision-index-{blocked_version}.json"
        blocked_snapshot = self.out / f"ctamap-attribute-revisions-{blocked_version}.json"
        blocked_index.write_text("KEEP-ORIGINAL", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            export_reviewed.export_reviewed(
                self.db, self.catalog, self.out, version=blocked_version
            )
        self.assertEqual(blocked_index.read_text(encoding="utf-8"), "KEEP-ORIGINAL")
        self.assertFalse(blocked_snapshot.exists())
        self.assertEqual(self.db.read_bytes(), before)

    def test_invalid_baseline_and_bad_version_do_not_create_outputs(self):
        conn = create_local_db(self.db)
        add_local(conn, self.features[0], "name", "甲旧", "甲新")
        conn.close()
        invalid_catalog = self.root / "invalid-catalog.sqlite"
        invalid_conn = sqlite3.connect(str(invalid_catalog))
        try:
            invalid_conn.execute("CREATE TABLE manifest (body TEXT NOT NULL)")
            invalid_conn.commit()
        finally:
            invalid_conn.close()

        with self.assertRaises(export_reviewed.ExportError):
            export_reviewed.export_reviewed(
                self.db, invalid_catalog, self.out, version="bad-baseline"
            )
        self.assertFalse(self.out.exists())

        with self.assertRaises(export_reviewed.ExportError):
            export_reviewed.export_reviewed(
                self.db, self.catalog, self.out, version="bad/version"
            )
        self.assertFalse(self.out.exists())

        with self.assertRaises(export_reviewed.ExportError):
            export_reviewed.export_reviewed(
                self.catalog, self.catalog, self.out, version="same-path"
            )
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
