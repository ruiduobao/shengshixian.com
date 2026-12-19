#!/usr/bin/env python3
"""Generate reproducible, atomic D1 seed SQL for the published map catalog.

Reads web-next/src/published/published-zenodo-22179207.json (the published
Zenodo record 22179207 layer manifest), validates source identity, exact
81-layer coverage, layer fields, duplicates, scale and pinned manifest
SHA-256, then writes:

  * D1 batch-form seed SQL (statements only; execute ALL statements via
    Worker binding D1Database.batch() or a single documented D1 REST batch
    request; see the two evidence notes below),
  * a deployable single-batch JSON request body for the official D1 query
    endpoint (POST /accounts/{account_id}/d1/database/{database_id}/query):
    {"batch": [{"sql": ...}, ...]}, with no transaction control statements.
    The official REST Query API supports this batch array request shape, but
    that reference page does not explicitly promise a single transaction. The
    explicit single-transaction/rollback guarantee is documented for Worker
    binding D1Database.batch(): all statements run in one SQLite transaction
    and the entire batch rolls back if a statement fails,
  * local SQLite transaction-form seed SQL (BEGIN IMMEDIATE ... COMMIT),
  * a deterministic, verifiable JSON summary (source/rows/SQL digests),
  * optionally applies the shared map-catalog.sql schema (idempotently, so an
    empty database gets the map schema first) plus the local transaction-form
    seed to an isolated SQLite database and verifies complete readback.

The pinned manifest is the locked LF blob from baseline e5b35bff (SHA-256
9db83d2829367b656d0588a1c4e327d43bb83fffbcef2ef7b1bb57233255937a). A normal
Windows working-tree checkout with strict whole-file CRLF line endings is
accepted only when normalizing CRLF->LF yields that exact pinned blob; the
summary records the original input byte SHA-256 and line endings separately.
Mixed line endings, extra bytes, or any other variant are rejected. To get the
canonical LF archive blob on Windows:
  python -I -c "import subprocess; f=open('manifest.lf.json','wb'); \
    subprocess.run(['git','-C',r'<repo>','show', \
    'e5b35bff:web-next/src/published/published-zenodo-22179207.json'], \
    stdout=f, check=True); f.close()"
  then verify sha256sum manifest.lf.json equals the pinned SHA above.

No network or cloud service is accessed. No production database is touched.
The seeded catalog stores only externally published Zenodo layer links; it
does not assert native availability, original-precision suitability, or
third-party rights. Years 1949-1999 have no published rows and are valid empty
catalog hits when map_catalog_state is present.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
DEFAULT_SOURCE = ROOT / "src" / "published" / "published-zenodo-22179207.json"
DEFAULT_SCHEMA = SCRIPT_DIR / "map-catalog.sql"

# Fixed baseline e5b35bff published 81-layer manifest (24601 bytes).
EXPECTED_SOURCE_SHA256 = "9db83d2829367b656d0588a1c4e327d43bb83fffbcef2ef7b1bb57233255937a"
EXPECTED_SOURCE_BYTES = 24601
EXPECTED_TOTAL_BYTES = 2769149952
RECORD_ID = 22179207
DOI = "https://doi.org/10.5281/zenodo.22179207"
RECORD_URL = "https://zenodo.org/records/22179207"
RECORD_API_URL = "https://zenodo.org/api/records/22179207"
SOURCE_SCHEMA = "ctamap.published-zenodo-layers.v1"
RECORD_LICENSE = "CC BY 4.0"

FIRST_YEAR = 2000
LAST_YEAR = 2026
LEVELS = ("province", "prefecture", "county")
LAYER_FIELDS = ("year", "level", "format", "filename", "url", "bytes", "record_md5")
STATE_FIELDS = ("singleton", "record_id", "source_sha256")
TOP_FIELDS = (
    "schema",
    "record_id",
    "record_url",
    "record_api_url",
    "doi",
    "record_license",
    "version_label",
    "version_note",
    "snapshot_date",
    "precision_note",
    "rights_note",
    "layers",
)
EXPECTED_LAYER_COUNT = 81
LEVEL_ORDER_SQL = "CASE level WHEN 'province' THEN 1 WHEN 'prefecture' THEN 2 ELSE 3 END"

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MD5_RE = re.compile(r"^[0-9a-f]{32}$")
DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

SCOPE_NOTE = (
    "Seeds only externally published Zenodo record 22179207 layer metadata and "
    "official content URLs. It does not mark native layers available, does not "
    "treat an existing external link as an original-precision usable boundary, "
    "and does not certify third-party rights or research data. Years 1949-1999 "
    "have no rows; with map_catalog_state present they are valid empty hits."
)
EARLY_YEAR_POLICY = (
    "map_catalog_state is seeded independently of layer rows. Years 1949-1999 "
    "have no published rows and return 200 with layers=[] (not 503) while the "
    "singleton state and record identity are valid."
)
SOURCE_HINT = (
    "Materialize the locked LF blob from Git baseline e5b35bff with: "
    "git -C <repo> show e5b35bff:web-next/src/published/published-zenodo-22179207.json "
    "> manifest.lf.json (or git -c core.autocrlf=false checkout), verify SHA-256 "
    f"{EXPECTED_SOURCE_SHA256}, then rerun. A Windows working-tree file is accepted "
    "only as an exact whole-file LF<->CRLF equivalent of that blob; mixed endings "
    "or extra bytes are not accepted as the same attestation."
)
D1_BATCH_ENDPOINT = "POST /accounts/{account_id}/d1/database/{database_id}/query"
REST_BATCH_API_EVIDENCE = (
    "Cloudflare D1 REST Query API supports POST "
    "/accounts/{account_id}/d1/database/{database_id}/query with the documented "
    "batch array request body; that API reference page does not explicitly "
    "promise a single transaction."
)
WORKER_BATCH_ATOMICITY_EVIDENCE = (
    "Cloudflare D1 Worker binding D1Database.batch() explicitly runs the "
    "statements in one SQLite transaction and rolls back the entire batch on "
    "failure; do not include SQL transaction control statements in a batch."
)


class SeedError(Exception):
    """Validation or seed failure with one or more human-readable messages."""

    def __init__(self, errors):
        if isinstance(errors, str):
            errors = [errors]
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


class _DuplicateJSONKey(ValueError):
    pass


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_nonempty_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _reject_duplicate_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise _DuplicateJSONKey(key)
        obj[key] = value
    return obj


def expected_filename(year: int, level: str) -> str:
    return f"T{year}_{level}.gpkg"


def expected_url(filename: str) -> str:
    return f"https://zenodo.org/api/records/{RECORD_ID}/files/{filename}/content"


def _display_source(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT.parent.resolve()).as_posix()
    except (OSError, ValueError):
        try:
            return path.resolve().relative_to(ROOT.resolve()).as_posix()
        except (OSError, ValueError):
            return path.name


def _strict_crlf_lf_equivalent(raw: bytes):
    """Return LF bytes iff raw is exactly LF bytes with every LF changed to CRLF."""
    if b"\r\n" not in raw:
        return None
    lf_raw = raw.replace(b"\r\n", b"\n")
    if b"\r" in lf_raw:
        return None
    if raw != lf_raw.replace(b"\n", b"\r\n"):
        return None
    return lf_raw


def load_source(source, expected_sha256=EXPECTED_SOURCE_SHA256):
    """Read the manifest bytes, enforce the pinned SHA-256, and parse JSON.

    Returns (manifest, canonical_lf_raw, source_info). The pinned SHA always
    refers to the canonical locked LF archive blob. A whole-file CRLF variant
    produced by a normal Windows checkout is accepted only when strict
    CRLF->LF normalization yields that exact pinned LF blob; the original raw
    bytes SHA-256/line endings are recorded separately.
    """
    path = Path(source)
    if not path.is_file():
        raise SeedError(f"source manifest not found: {_display_source(path)}")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SeedError(f"cannot read source manifest: {exc}") from exc
    original_sha = hashlib.sha256(raw).hexdigest()
    original_bytes = len(raw)
    canonical_raw = raw
    crlf_normalized = False
    if expected_sha256 is not None:
        expected = str(expected_sha256).strip().lower()
        if not SHA256_RE.fullmatch(expected):
            raise SeedError("expected source SHA-256 must be 64 lowercase hex characters")
        if original_sha == expected:
            canonical_sha = original_sha
            lf_equiv = _strict_crlf_lf_equivalent(raw)
            if lf_equiv is not None:
                line_endings = "crlf"
            elif b"\r" in raw:
                line_endings = "other"
            else:
                line_endings = "lf"
        else:
            lf_equiv = _strict_crlf_lf_equivalent(raw)
            if lf_equiv is not None and hashlib.sha256(lf_equiv).hexdigest() == expected:
                canonical_raw = lf_equiv
                canonical_sha = expected
                crlf_normalized = True
                line_endings = "crlf"
            else:
                if b"\r\n" in raw:
                    detail = (
                        "CRLF input is not a strict whole-file LF<->CRLF equivalent "
                        "of the pinned manifest"
                    )
                else:
                    detail = "source bytes do not match the pinned LF blob"
                raise SeedError(
                    f"source SHA-256 mismatch: expected {expected}, got {original_sha}; "
                    f"{detail}. {SOURCE_HINT}"
                )
    else:
        canonical_sha = original_sha
        if _strict_crlf_lf_equivalent(raw) is not None:
            line_endings = "crlf"
        elif b"\r" in raw:
            line_endings = "other"
        else:
            line_endings = "lf"
    try:
        text = canonical_raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SeedError(f"source manifest is not valid UTF-8: {exc}") from exc
    try:
        manifest = json.loads(text, object_pairs_hook=_reject_duplicate_keys)
    except _DuplicateJSONKey as exc:
        raise SeedError(f"duplicate JSON key in source manifest: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise SeedError(f"invalid JSON in source manifest: {exc}") from exc
    source_info = {
        "source_sha256": canonical_sha,
        "canonical_sha256": canonical_sha,
        "canonical_bytes": len(canonical_raw),
        "original_sha256": original_sha,
        "original_bytes": original_bytes,
        "line_endings": line_endings,
        "crlf_normalized": crlf_normalized,
    }
    return manifest, canonical_raw, source_info


def validate_manifest(manifest):
    """Validate source metadata, layer fields, duplicates, coverage and scale.

    Returns a list of error strings (empty means valid).
    """
    errors: list[str] = []
    if not isinstance(manifest, dict):
        return ["manifest root must be a JSON object"]

    missing_top = sorted(set(TOP_FIELDS) - set(manifest))
    extra_top = sorted(set(manifest) - set(TOP_FIELDS))
    if missing_top:
        errors.append(f"manifest missing top-level fields: {', '.join(missing_top)}")
    if extra_top:
        errors.append(f"manifest has unexpected top-level fields: {', '.join(extra_top)}")

    if "schema" in manifest and manifest["schema"] != SOURCE_SCHEMA:
        errors.append(f"manifest schema must be {SOURCE_SCHEMA}")
    if "record_id" in manifest and (
        not _is_int(manifest["record_id"]) or manifest["record_id"] != RECORD_ID
    ):
        errors.append(f"manifest record_id must be {RECORD_ID}")
    if "record_url" in manifest and manifest["record_url"] != RECORD_URL:
        errors.append(f"manifest record_url must be {RECORD_URL}")
    if "record_api_url" in manifest and manifest["record_api_url"] != RECORD_API_URL:
        errors.append(f"manifest record_api_url must be {RECORD_API_URL}")
    if "doi" in manifest and manifest["doi"] != DOI:
        errors.append(f"manifest doi must be {DOI}")
    if "record_license" in manifest and manifest["record_license"] != RECORD_LICENSE:
        errors.append(f"manifest record_license must be {RECORD_LICENSE}")
    for field in ("version_label", "version_note", "precision_note", "rights_note"):
        if field in manifest and not _is_nonempty_text(manifest[field]):
            errors.append(f"manifest {field} must be a non-empty string")
    if "snapshot_date" in manifest and (
        not isinstance(manifest["snapshot_date"], str)
        or not DATE_RE.fullmatch(manifest["snapshot_date"])
    ):
        errors.append("manifest snapshot_date must be YYYY-MM-DD")

    layers = manifest.get("layers")
    if not isinstance(layers, list):
        errors.append("manifest layers must be a list")
        return errors
    if len(layers) != EXPECTED_LAYER_COUNT:
        errors.append(
            f"layer scale mismatch: expected {EXPECTED_LAYER_COUNT}, got {len(layers)}"
        )

    seen_pairs: set[tuple[int, str]] = set()
    seen_filenames: dict[str, int] = {}
    seen_urls: dict[str, int] = {}

    for index, row in enumerate(layers):
        prefix = f"layer[{index}]"
        if not isinstance(row, dict):
            errors.append(f"{prefix}: must be a JSON object")
            continue
        keys = set(row)
        missing = sorted(set(LAYER_FIELDS) - keys)
        extra = sorted(keys - set(LAYER_FIELDS))
        if missing:
            errors.append(f"{prefix}: missing fields: {', '.join(missing)}")
            continue
        if extra:
            errors.append(f"{prefix}: unexpected fields: {', '.join(extra)}")

        year = row.get("year")
        level = row.get("level")
        year_ok = _is_int(year) and FIRST_YEAR <= year <= LAST_YEAR
        level_ok = isinstance(level, str) and level in LEVELS
        if not year_ok:
            errors.append(
                f"{prefix}: invalid year {year!r}; expected integer {FIRST_YEAR}-{LAST_YEAR}"
            )
        if not level_ok:
            errors.append(f"{prefix}: invalid level {level!r}; expected one of {LEVELS}")
        if year_ok and level_ok:
            pair = (year, level)
            if pair in seen_pairs:
                errors.append(f"{prefix}: duplicate year/level {year}/{level}")
            seen_pairs.add(pair)

        if row.get("format") != "gpkg":
            errors.append(f"{prefix}: format must be 'gpkg'")

        filename = row.get("filename")
        filename_ok = False
        if not isinstance(filename, str) or not FILENAME_RE.fullmatch(filename):
            errors.append(f"{prefix}: filename must be a safe non-empty ASCII name")
        else:
            filename_ok = True
            if filename in seen_filenames:
                errors.append(
                    f"{prefix}: duplicate filename also at layer[{seen_filenames[filename]}]"
                )
            else:
                seen_filenames[filename] = index
            if year_ok and level_ok and filename != expected_filename(year, level):
                errors.append(f"{prefix}: filename mismatch for {year}/{level}")

        url = row.get("url")
        if not isinstance(url, str):
            errors.append(f"{prefix}: url must be a string")
        else:
            if url in seen_urls:
                errors.append(
                    f"{prefix}: duplicate url also at layer[{seen_urls[url]}]"
                )
            else:
                seen_urls[url] = index
            if filename_ok and url != expected_url(filename):
                errors.append(
                    f"{prefix}: URL is not the fixed official Zenodo record content URL"
                )
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https"
                or parsed.hostname != "zenodo.org"
                or parsed.port not in (None, 443)
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or not parsed.path.startswith(f"/api/records/{RECORD_ID}/files/")
            ):
                errors.append(f"{prefix}: URL must be an official fixed zenodo.org record URL")

        size = row.get("bytes")
        if not _is_int(size) or size <= 0 or size > 2**63 - 1:
            errors.append(f"{prefix}: bytes must be a positive SQLite INTEGER")

        md5 = row.get("record_md5")
        if not isinstance(md5, str) or not MD5_RE.fullmatch(md5):
            errors.append(f"{prefix}: record_md5 must be 32 lowercase hex characters")

    expected_pairs = {
        (year, level)
        for year in range(FIRST_YEAR, LAST_YEAR + 1)
        for level in LEVELS
    }
    missing_pairs = expected_pairs - seen_pairs
    extra_pairs = seen_pairs - expected_pairs
    if missing_pairs:
        sample = ", ".join(f"{y}/{l}" for y, l in sorted(missing_pairs)[:3])
        errors.append(
            f"year/level coverage missing {len(missing_pairs)} pairs (e.g. {sample})"
        )
    if extra_pairs:
        sample = ", ".join(f"{y}/{l}" for y, l in sorted(extra_pairs)[:3])
        errors.append(
            f"year/level coverage has {len(extra_pairs)} unexpected pairs (e.g. {sample})"
        )
    return errors


def canonical_rows(manifest):
    """Return the 81 layer rows in deterministic year/level order."""
    rows = [
        {field: row[field] for field in LAYER_FIELDS}
        for row in manifest["layers"]
    ]
    rows.sort(key=lambda row: (row["year"], LEVELS.index(row["level"])))
    return rows


def rows_sha256(rows) -> str:
    payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _sql_text(value: str) -> str:
    if "\x00" in value:
        raise SeedError("NUL byte is not allowed in SQL text values")
    return "'" + value.replace("'", "''") + "'"


def _terminate(statement: str) -> str:
    return statement.rstrip(";") + ";"


def seed_statements(manifest, source_sha256: str):
    """Build the idempotent DML statements shared by both atomic forms."""
    if not isinstance(source_sha256, str) or not SHA256_RE.fullmatch(source_sha256):
        raise SeedError("source SHA-256 must be 64 lowercase hex characters")
    rows = canonical_rows(manifest)
    values = []
    for row in rows:
        values.append(
            "  ("
            + ", ".join(
                (
                    str(row["year"]),
                    _sql_text(row["level"]),
                    _sql_text(row["format"]),
                    _sql_text(row["filename"]),
                    _sql_text(row["url"]),
                    str(row["bytes"]),
                    _sql_text(row["record_md5"]),
                )
            )
            + ")"
        )
    insert_layers = (
        "INSERT INTO map_published_layers "
        "(year, level, format, filename, url, bytes, record_md5) VALUES\n"
        + ",\n".join(values)
    )
    return [
        "DELETE FROM map_published_layers",
        "DELETE FROM map_catalog_state",
        "INSERT INTO map_catalog_state "
        f"(singleton, record_id, source_sha256) VALUES "
        f"(1, {RECORD_ID}, {_sql_text(source_sha256)})",
        insert_layers,
    ]


def build_seed_sql(manifest, source_sha256: str, source_label: str, *, sqlite: bool) -> str:
    """Render D1 batch-form SQL or local SQLite transaction-form SQL."""
    rows = canonical_rows(manifest)
    statements = seed_statements(manifest, source_sha256)
    header = [
        "-- Generated by web-next/cloud/seed_map_catalog.py; do not edit by hand.",
        f"-- Source: {source_label}",
        f"-- Source SHA-256: {source_sha256}",
        f"-- Layers: {len(rows)}; total bytes: {sum(r['bytes'] for r in rows)}; "
        f"record_id: {RECORD_ID}",
        "-- Prerequisite: apply the shared web-next/cloud/map-catalog.sql schema "
        "(idempotent) before seeding; an empty database gets the map schema first.",
    ]
    if sqlite:
        header.extend(
            (
                "-- Form: local SQLite explicit transaction (BEGIN IMMEDIATE ... COMMIT).",
                "-- Re-running replaces every catalog row and the singleton state atomically;",
                "-- any statement failure rolls back to the previous catalog state.",
            )
        )
        body = ["BEGIN IMMEDIATE;", *(_terminate(stmt) for stmt in statements), "COMMIT;"]
    else:
        header.extend(
            (
                "-- Form: D1 batch seed statements (no explicit transaction statements).",
                "-- Execute ALL statements in this file inside ONE atomic D1 batch call:",
                "--   Worker binding: env.MAP_CATALOG.batch(statements.map(s => db.prepare(s)))",
                "--   or a single D1 REST batch request. Do not split across requests.",
                "-- Re-running the whole batch is idempotent.",
            )
        )
        body = [_terminate(stmt) for stmt in statements]
    return "\n".join(header + [""] + body) + "\n"


def build_d1_batch_payload(manifest, source_sha256: str) -> dict:
    """Build the deployable D1 REST batch request body (four statements).

    Official REST Query API body form:
      POST /accounts/{account_id}/d1/database/{database_id}/query
      {"batch": [{"sql": "..."}, ...]}
    The REST reference supports this batch array shape but does not explicitly
    promise a single transaction. The explicit single-transaction/rollback
    guarantee is documented for Worker binding D1Database.batch().
    """
    return {
        "batch": [{"sql": statement} for statement in seed_statements(manifest, source_sha256)]
    }


def build_summary(manifest, source_info: dict, source_label: str,
                  d1_sql: str, d1_batch_bytes: bytes, local_sql: str) -> dict:
    rows = canonical_rows(manifest)
    source_sha256 = source_info["source_sha256"]
    level_counts = {level: sum(1 for row in rows if row["level"] == level) for level in LEVELS}
    format_counts: dict[str, int] = {}
    for row in rows:
        format_counts[row["format"]] = format_counts.get(row["format"], 0) + 1
    d1_bytes = d1_sql.encode("utf-8")
    local_bytes = local_sql.encode("utf-8")
    return {
        "schema": "ctamap.map-catalog-seed-summary.v1",
        "record_id": RECORD_ID,
        "doi": DOI,
        "source": {
            "path": source_label,
            "bytes": source_info["original_bytes"],
            "sha256": source_sha256,
            "canonical_sha256": source_info["canonical_sha256"],
            "canonical_bytes": source_info["canonical_bytes"],
            "original_sha256": source_info["original_sha256"],
            "original_bytes": source_info["original_bytes"],
            "line_endings": source_info["line_endings"],
            "crlf_normalized": source_info["crlf_normalized"],
            "schema": manifest.get("schema"),
            "record_license": manifest.get("record_license"),
            "snapshot_date": manifest.get("snapshot_date"),
            "precision_note": manifest.get("precision_note"),
            "rights_note": manifest.get("rights_note"),
        },
        "source_sha256": source_sha256,
        "layer_count": len(rows),
        "coverage": {
            "year_min": min(row["year"] for row in rows),
            "year_max": max(row["year"] for row in rows),
            "years_with_rows": len({row["year"] for row in rows}),
            "level_counts": level_counts,
            "format_counts": format_counts,
        },
        "total_bytes": sum(row["bytes"] for row in rows),
        "state": {
            "singleton": 1,
            "record_id": RECORD_ID,
            "source_sha256": source_sha256,
        },
        "rows_sha256": rows_sha256(rows),
        "seed_sql": {
            "d1": {
                "form": "d1-batch-statements",
                "atomicity": "single D1 batch call; statements file has no transaction statements",
                "bytes": len(d1_bytes),
                "sha256": hashlib.sha256(d1_bytes).hexdigest(),
            },
            "d1_batch": {
                "form": "d1-query-endpoint-batch-body",
                "endpoint": D1_BATCH_ENDPOINT,
                "atomicity": (
                    "Worker binding D1Database.batch() explicitly guarantees one "
                    "SQLite transaction and rollback on failure; the REST batch "
                    "request shape is supported, but the REST reference page does "
                    "not explicitly promise a single transaction."
                ),
                "statements": 4,
                "bytes": len(d1_batch_bytes),
                "sha256": hashlib.sha256(d1_batch_bytes).hexdigest(),
                "evidence": {
                    "rest_batch_api": REST_BATCH_API_EVIDENCE,
                    "worker_batch_atomicity": WORKER_BATCH_ATOMICITY_EVIDENCE,
                },
            },
            "local_sqlite": {
                "form": "sqlite-transaction",
                "atomicity": "BEGIN IMMEDIATE ... COMMIT single transaction",
                "bytes": len(local_bytes),
                "sha256": hashlib.sha256(local_bytes).hexdigest(),
            },
        },
        "early_year_policy": EARLY_YEAR_POLICY,
        "scope_note": SCOPE_NOTE,
    }


def _check_schema_columns(conn):
    errors = []
    layer_info = conn.execute("PRAGMA table_info(map_published_layers)").fetchall()
    expected_layer = [
        ("year", "INTEGER", 1, 1),
        ("level", "TEXT", 1, 2),
        ("format", "TEXT", 1, 0),
        ("filename", "TEXT", 1, 0),
        ("url", "TEXT", 1, 0),
        ("bytes", "INTEGER", 1, 0),
        ("record_md5", "TEXT", 1, 0),
    ]
    actual_layer = [(row[1], row[2], row[3], row[5]) for row in layer_info]
    if actual_layer != expected_layer:
        errors.append(
            f"map_published_layers schema mismatch: expected {expected_layer}, got {actual_layer}"
        )
    state_info = conn.execute("PRAGMA table_info(map_catalog_state)").fetchall()
    expected_state = [
        ("singleton", "INTEGER", 1, 1),
        ("record_id", "INTEGER", 1, 0),
        ("source_sha256", "TEXT", 1, 0),
    ]
    actual_state = [(row[1], row[2], row[3], row[5]) for row in state_info]
    if actual_state != expected_state:
        errors.append(
            f"map_catalog_state schema mismatch: expected {expected_state}, got {actual_state}"
        )
    return errors


def read_sqlite_seed(conn):
    """Read and validate catalog rows/state from a SQLite connection."""
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchall()
        if integrity != [("ok",)]:
            raise SeedError(f"SQLite integrity_check failed: {integrity}")
        errors = _check_schema_columns(conn)
        if errors:
            raise SeedError(errors)
        rows = conn.execute(
            "SELECT year, level, format, filename, url, bytes, record_md5 "
            "FROM map_published_layers "
            f"ORDER BY year ASC, {LEVEL_ORDER_SQL} ASC"
        ).fetchall()
        states = conn.execute(
            "SELECT singleton, record_id, source_sha256 FROM map_catalog_state"
        ).fetchall()
    except sqlite3.Error as exc:
        raise SeedError(f"SQLite readback failed: {exc}") from exc
    return (
        [dict(zip(LAYER_FIELDS, row)) for row in rows],
        [dict(zip(STATE_FIELDS, row)) for row in states],
    )


def verify_sqlite_seed(conn, manifest, source_sha256: str):
    rows, states = read_sqlite_seed(conn)
    expected_rows = canonical_rows(manifest)
    errors = []
    if rows != expected_rows:
        mismatch = next(
            (i for i, (a, b) in enumerate(zip(rows, expected_rows)) if a != b),
            min(len(rows), len(expected_rows)),
        )
        errors.append(
            f"readback layer mismatch at index {mismatch}: "
            f"rows={len(rows)}, expected={len(expected_rows)}"
        )
    expected_state = [{
        "singleton": 1,
        "record_id": RECORD_ID,
        "source_sha256": source_sha256,
    }]
    if states != expected_state:
        errors.append(f"readback map_catalog_state mismatch: got {states}")
    try:
        early = conn.execute(
            "SELECT count(*) FROM map_published_layers WHERE year < ? OR year > ?",
            (FIRST_YEAR, LAST_YEAR),
        ).fetchone()[0]
    except sqlite3.Error as exc:
        raise SeedError(f"SQLite early-year check failed: {exc}") from exc
    if early != 0:
        errors.append(f"unexpected out-of-range layer rows: {early}")
    if errors:
        raise SeedError(errors)
    return rows, states


def apply_local_sql(conn, local_sql: str):
    """Apply local transaction-form SQL, rolling back on any failure."""
    try:
        conn.executescript(local_sql)
    except BaseException:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def seed_sqlite_database(db_path, schema_path, manifest, source_sha256: str, local_sql: str):
    """Apply shared map schema first (idempotent) then seed to isolated SQLite."""
    db = Path(db_path)
    schema = Path(schema_path)
    if db.exists() and db.is_dir():
        raise SeedError("SQLite database path is a directory")
    if not schema.is_file():
        raise SeedError(
            f"shared map schema not found: {_display_source(schema)}; "
            "apply web-next/cloud/map-catalog.sql first"
        )
    try:
        schema_sql = schema.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SeedError(f"cannot read shared map schema: {exc}") from exc
    try:
        db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db), isolation_level=None)
    except (OSError, sqlite3.Error) as exc:
        raise SeedError(f"cannot open SQLite database: {exc}") from exc
    try:
        try:
            conn.executescript(schema_sql)
        except sqlite3.Error as exc:
            raise SeedError(f"failed to apply shared map schema: {exc}") from exc
        try:
            apply_local_sql(conn, local_sql)
        except sqlite3.Error as exc:
            raise SeedError(f"SQLite seed batch failed and rolled back: {exc}") from exc
        verify_sqlite_seed(conn, manifest, source_sha256)
    finally:
        conn.close()


def _path_key(target):
    if target is None or target in ("-", "@stderr"):
        return None
    return str(Path(target).resolve())


def _write_outputs(outputs):
    """Atomically write files via temp+replace, then emit stream outputs."""
    staged = []
    try:
        for target, data in outputs:
            if target in ("-", "@stderr"):
                continue
            path = Path(target)
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".tmp-", dir=str(path.parent))
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            staged.append((tmp, path))
        for tmp, path in staged:
            os.replace(tmp, path)
    except BaseException:
        for tmp, _ in staged:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise
    for target, data in outputs:
        if target == "-":
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
        elif target == "@stderr":
            sys.stderr.write(data.decode("utf-8"))
            sys.stderr.flush()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--source",
        default=str(DEFAULT_SOURCE),
        help="published manifest JSON (default: web-next/src/published/published-zenodo-22179207.json)",
    )
    parser.add_argument(
        "--schema",
        default=str(DEFAULT_SCHEMA),
        help="shared map catalog schema SQL applied first on empty --db (default: cloud/map-catalog.sql)",
    )
    parser.add_argument(
        "--sql",
        default=None,
        help="write D1 batch-form seed SQL to PATH (use '-' for stdout; default no-args: stdout)",
    )
    parser.add_argument(
        "--sqlite-sql",
        dest="sqlite_sql",
        default=None,
        help="write local SQLite transaction-form seed SQL to PATH (use '-' for stdout)",
    )
    parser.add_argument(
        "--d1-batch-json",
        dest="d1_batch_json",
        default=None,
        help=(
            "write deployable single-batch request body JSON for the official D1 query endpoint "
            "(POST .../query; REST reference supports the batch array but does not explicitly "
            "promise one transaction; Worker D1Database.batch() has the explicit transaction/"
            "rollback guarantee; never split statements)"
        ),
    )
    parser.add_argument(
        "--summary",
        default=None,
        help="write deterministic JSON digest summary to PATH (use '-' for stdout)",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="isolated SQLite database path: apply shared schema first, seed locally, verify full readback",
    )
    parser.add_argument(
        "--expect-sha256",
        default=EXPECTED_SOURCE_SHA256,
        help="pinned manifest SHA-256 (default: baseline 81-layer manifest SHA-256)",
    )
    return parser


def run(args) -> int:
    source_path = Path(args.source)
    manifest, canonical_raw, source_info = load_source(source_path, args.expect_sha256)
    source_sha = source_info["source_sha256"]
    errors = validate_manifest(manifest)
    if not errors:
        rows = canonical_rows(manifest)
        if source_info["canonical_bytes"] != EXPECTED_SOURCE_BYTES:
            errors.append(
                f"canonical source byte size mismatch: expected {EXPECTED_SOURCE_BYTES}, "
                f"got {source_info['canonical_bytes']}"
            )
        total_bytes = sum(row["bytes"] for row in rows)
        if total_bytes != EXPECTED_TOTAL_BYTES:
            errors.append(
                f"layer total bytes mismatch: expected {EXPECTED_TOTAL_BYTES}, got {total_bytes}"
            )
    if errors:
        raise SeedError(errors)

    source_label = _display_source(source_path)
    d1_sql = build_seed_sql(manifest, source_sha, source_label, sqlite=False)
    local_sql = build_seed_sql(manifest, source_sha, source_label, sqlite=True)
    d1_batch_payload = build_d1_batch_payload(manifest, source_sha)
    d1_batch_bytes = (
        json.dumps(d1_batch_payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    summary = build_summary(
        manifest, source_info, source_label, d1_sql, d1_batch_bytes, local_sql
    )
    summary_bytes = (
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")

    sql_target = args.sql
    sqlite_target = args.sqlite_sql
    batch_target = args.d1_batch_json
    summary_target = args.summary
    if (
        sql_target is None
        and sqlite_target is None
        and batch_target is None
        and summary_target is None
        and args.db is None
    ):
        sql_target = "-"
        summary_target = "@stderr"
    elif (
        args.db is not None
        and sql_target is None
        and sqlite_target is None
        and batch_target is None
        and summary_target is None
    ):
        summary_target = "-"

    for target in (sql_target, sqlite_target, batch_target, summary_target):
        if target is not None and target not in ("-", "@stderr") and not target.strip():
            raise SeedError("output path must not be empty")
    stream_targets = [
        t for t in (sql_target, sqlite_target, batch_target, summary_target) if t == "-"
    ]
    if len(stream_targets) > 1:
        raise SeedError("only one output may use stdout ('-')")

    path_keys = {}
    for label, target in (
        ("--sql", sql_target),
        ("--sqlite-sql", sqlite_target),
        ("--d1-batch-json", batch_target),
        ("--summary", summary_target),
        ("--db", args.db),
    ):
        key = _path_key(target)
        if key is None:
            continue
        if key in path_keys:
            raise SeedError(f"output paths must be distinct: {path_keys[key]} and {label}")
        path_keys[key] = label
    for target, label in (
        (sql_target, "--sql"),
        (sqlite_target, "--sqlite-sql"),
        (batch_target, "--d1-batch-json"),
        (summary_target, "--summary"),
        (args.db, "--db"),
    ):
        key = _path_key(target)
        if key is None:
            continue
        if key in (str(source_path.resolve()),):
            raise SeedError(f"{label} must not overwrite the source manifest")
        if str(Path(args.schema).resolve()) == key:
            raise SeedError(f"{label} must not overwrite the shared map schema")

    if args.db is not None:
        seed_sqlite_database(
            args.db, Path(args.schema), manifest, source_sha, local_sql
        )

    outputs = []
    if sql_target is not None:
        outputs.append((sql_target, d1_sql.encode("utf-8")))
    if sqlite_target is not None:
        outputs.append((sqlite_target, local_sql.encode("utf-8")))
    if batch_target is not None:
        outputs.append((batch_target, d1_batch_bytes))
    if summary_target is not None:
        outputs.append((summary_target, summary_bytes))
    if outputs:
        _write_outputs(outputs)
    return 0


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return run(args)
    except SeedError as exc:
        for message in exc.errors:
            print(f"ERROR: {message}", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
