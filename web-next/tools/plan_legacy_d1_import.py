#!/usr/bin/env python3
"""Offline D1 parameterized batch-plan tool for reviewed legacy public clues.

Successor helper for the sole cloud workstation: it reuses the existing
reviewed whitelist manifest validator from import_legacy_clues.py (sourceKey
must start with legacy:, sourceUrl required, parent/source/self checks, no raw
Twikoo identity or attachment fields) and emits a JSON plan of parameterized
D1 batch statements aligned with migration 004.

Safety boundary:
  * Offline only. It never opens the network, probes the live service, reads
    secrets, or sends requests.
  * Only a reviewed manifest (reviewed=true) is accepted as confirmation that
    legacy records were verified as previously public. Remote real import
    readiness is separate from current remote service reachability.
  * stdout prints counts / hashes / summary only, never body text or params.
  * The plan JSON carries the bind params needed by the cloud workstation
    (including public body); do not print or log the plan file.
  * Two balanced D1 batches are emitted (parent-first ordering), with every
    statement parameterized by positional ``?`` placeholders. Apply each batch
    with one D1 ``db.batch([prepared.bind(...params), ...])`` call, or over the
    public HTTP API with one POST to
    ``/accounts/{account_id}/d1/database/{database_id}/query`` whose JSON body
    is ``{"batch": [{"sql": ..., "params": [...]}, ...]}``. A conflict fails the
    batch transaction and rolls that whole batch back.
  * The public HTTP API documents ``params`` as an array of strings. Optional
    fields are therefore sent as empty strings and converted back to NULL in
    SQL with NULLIF; no JSON null or non-string value appears in bind params.
  * Existing exact legacy rows are left untouched (idempotent); existing
    same-content rows with status='rejected' remain rejected (withdrawn rows
    are never resurrected); same-key different-content rows fail the batch.
  * Migration 004 is DDL-only schema upgrade, not a parameterized data import;
    never send 004 as a data batch (it has no bind placeholders).

Usage:
    python tools/plan_legacy_d1_import.py plan --manifest reviewed.json --out plan.json
    python tools/plan_legacy_d1_import.py simulate-sqlite --manifest reviewed.json --db local.sqlite
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from import_legacy_clues import ManifestError, MANIFEST_SCHEMA, validate_manifest

PLAN_SCHEMA = "ctamap.legacy-public-d1-batch-plan.v1"
PLAN_SUMMARY_SCHEMA = "ctamap.legacy-public-d1-plan-summary.v1"
SIM_SCHEMA = "ctamap.legacy-public-d1-sim-summary.v1"
DEFAULT_SCHEMA_PATH = Path(__file__).resolve().parent.parent / "cloud" / "schema.sql"
D1_HTTP_QUERY_PATH = "/accounts/{account_id}/d1/database/{database_id}/query"

# Each legacy item is written with two statements in the same D1 batch:
#   1. conflict_guard: if a row with this source_key exists but its whitelisted
#      content differs, attempt a duplicate-source_key INSERT so the UNIQUE
#      constraint aborts and rolls back the whole batch.
#   2. insert_if_absent: insert only when no row with this source_key exists.
#      Existing exact rows and historical withdrawn (status='rejected') rows
#      are therefore left unchanged.
# Optional wire values are empty strings on the public HTTP string[] contract
# and restored to NULL by NULLIF(?, '') in SQL.
_CONFLICT_GUARD_SQL = """INSERT INTO public_clues(
  source_key,source_url,parent_source_key,clue_id,kind,body,author,public_time,
  source,status,created_at,published_at
) SELECT ?, ?, NULLIF(?, ''), NULL, 'legacy', ?, NULLIF(?, ''), NULLIF(?, ''), NULLIF(?, ''), 'accepted', ?, ?
WHERE EXISTS (
  SELECT 1 FROM public_clues
  WHERE source_key = ?
    AND NOT (
      kind = 'legacy'
      AND source_url IS ?
      AND parent_source_key IS NULLIF(?, '')
      AND body IS ?
      AND author IS NULLIF(?, '')
      AND public_time IS NULLIF(?, '')
      AND source IS NULLIF(?, '')
    )
)"""

_INSERT_IF_ABSENT_SQL = """INSERT INTO public_clues(
  source_key,source_url,parent_source_key,clue_id,kind,body,author,public_time,
  source,status,created_at,published_at
) SELECT ?, ?, NULLIF(?, ''), NULL, 'legacy', ?, NULLIF(?, ''), NULLIF(?, ''), NULLIF(?, ''), 'accepted', ?, ?
WHERE NOT EXISTS (SELECT 1 FROM public_clues WHERE source_key = ?)"""


def _parent_first_order(items):
    by_key = {item["source_key"]: item for item in items}
    remaining = list(items)
    ordered = []
    placed = set()
    while remaining:
        progressed = False
        for item in list(remaining):
            parent = item["parent_source_key"]
            if parent is None or parent not in by_key or parent in placed:
                ordered.append(item)
                placed.add(item["source_key"])
                remaining.remove(item)
                progressed = True
        if not progressed:
            raise ManifestError("parentSourceKey cycle within manifest")
    return ordered


def _split_batches(items):
    if not items:
        return []
    if len(items) == 1:
        return [items]
    split = (len(items) + 1) // 2
    return [items[:split], items[split:]]


def _wire_text(value):
    """Public D1 HTTP query documents params as an array of strings."""
    return "" if value is None else value


def _base_params(item, created_at):
    return [
        item["source_key"],
        item["source_url"],
        _wire_text(item["parent_source_key"]),
        item["body"],
        _wire_text(item["author"]),
        _wire_text(item["public_time"]),
        _wire_text(item["source"]),
        created_at,
        created_at,
    ]


def _conflict_params(item, created_at):
    return _base_params(item, created_at) + [
        item["source_key"],
        item["source_url"],
        _wire_text(item["parent_source_key"]),
        item["body"],
        _wire_text(item["author"]),
        _wire_text(item["public_time"]),
        _wire_text(item["source"]),
    ]


def _insert_params(item, created_at):
    return _base_params(item, created_at) + [item["source_key"]]


def build_plan(items, manifest_sha256, created_at=None):
    ordered = _parent_first_order(items)
    split = _split_batches(ordered)
    timestamp = created_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    batches = []
    for batch_number, batch_items in enumerate(split, start=1):
        statements = []
        for item in batch_items:
            statements.append({
                "kind": "conflict_guard",
                "sourceKey": item["source_key"],
                "sql": _CONFLICT_GUARD_SQL,
                "params": _conflict_params(item, timestamp),
            })
            statements.append({
                "kind": "insert_if_absent",
                "sourceKey": item["source_key"],
                "sql": _INSERT_IF_ABSENT_SQL,
                "params": _insert_params(item, timestamp),
            })
        batches.append({"batch": batch_number, "statements": statements})
    return {
        "schema": PLAN_SCHEMA,
        "manifestSchema": MANIFEST_SCHEMA,
        "manifestSha256": manifest_sha256,
        "generatedAt": timestamp,
        "statementForm": "sqlite-positional-?-bind-params",
        "requiredMigration": "cloud/migrations/004_upgrade_public_clues.sql",
        "applyContract": {
            "kind": "d1-parameterized-batch",
            "atomicity": "one db.batch() call or one HTTP /query batch request per emitted batch; any statement failure rolls back that whole batch. Earlier committed batches are not rolled back; re-running is idempotent.",
            "httpQuery": {
                "method": "POST",
                "path": D1_HTTP_QUERY_PATH,
                "bodyShape": {"batch": [{"sql": "statement.sql", "params": "statement.params"}]},
                "paramsEncoding": "all-string array; optional NULLs are sent as empty strings and restored with NULLIF(?, '')",
                "oneRequestPerBatch": True,
                "migration004Separate": "004 is DDL-only schema upgrade, never a parameterized data batch",
            },
            "noSqlInterpolation": True,
            "legacyPublicOnly": True,
            "existingExactRows": "unchanged",
            "historicalWithdrawnRows": "same-content status='rejected' rows remain rejected",
            "sameKeyDifferentContent": "batch fails on UNIQUE conflict and rolls back",
            "crossBatchParentChild": "parent-first ordering; child may reference an earlier batch or existing row",
            "remoteImport": "not_performed_offline",
            "serviceReachability": "not_checked_offline",
        },
        "counts": {
            "items": len(ordered),
            "batches": len(batches),
            "statements": sum(len(batch["statements"]) for batch in batches),
        },
        "batches": batches,
    }


def http_batch_bodies(plan):
    """Build public D1 HTTP /query request bodies, one batch request each."""
    return [
        {
            "batch": [
                {"sql": statement["sql"], "params": list(statement["params"])}
                for statement in batch["statements"]
            ]
        }
        for batch in plan["batches"]
    ]


def load_reviewed_manifest(path):
    raw = Path(path).read_bytes()
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"cannot read manifest: {type(exc).__name__}") from exc
    items = validate_manifest(data)
    return items, hashlib.sha256(raw).hexdigest()


def _content_matches(row, item):
    return (
        row["kind"] == "legacy"
        and row["source_url"] == item["source_url"]
        and row["parent_source_key"] == item["parent_source_key"]
        and row["body"] == item["body"]
        and row["author"] == item["author"]
        and row["public_time"] == item["public_time"]
        and row["source"] == item["source"]
    )


def _snapshot(conn, items):
    out = {}
    for item in items:
        row = conn.execute(
            """SELECT source_key,source_url,parent_source_key,kind,body,author,
                      public_time,source,status,created_at,published_at
               FROM public_clues WHERE source_key=?""",
            (item["source_key"],),
        ).fetchone()
        out[item["source_key"]] = dict(row) if row is not None else None
    return out


def simulate_sqlite(db_path, items, plan, schema_path=None):
    schema = Path(schema_path) if schema_path is not None else DEFAULT_SCHEMA_PATH
    ddl = schema.read_text(encoding="utf-8") if schema and schema.exists() else ""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        if ddl:
            conn.executescript(ddl)
        before = _snapshot(conn, items)
        conn.isolation_level = None
        committed_batches = 0
        failed_batch = None
        error_type = None
        for batch in plan["batches"]:
            conn.execute("BEGIN")
            try:
                for statement in batch["statements"]:
                    conn.execute(statement["sql"], tuple(statement["params"]))
                conn.execute("COMMIT")
                committed_batches += 1
            except Exception as exc:  # all failures are summarized without body/params
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                failed_batch = batch["batch"]
                error_type = type(exc).__name__
                break
        after = _snapshot(conn, items)
    finally:
        conn.close()

    inserted = 0
    unchanged = 0
    withdrawn_kept = 0
    conflicts = 0
    for item in items:
        key = item["source_key"]
        prior = before.get(key)
        current = after.get(key)
        if prior is not None and not _content_matches(prior, item):
            conflicts += 1
        if prior is None and current is not None and _content_matches(current, item):
            inserted += 1
        elif prior is not None and _content_matches(prior, item):
            if current is not None and current["status"] == "rejected":
                withdrawn_kept += 1
            else:
                unchanged += 1
    return {
        "schema": SIM_SCHEMA,
        "manifestSha256": plan["manifestSha256"],
        "items": len(items),
        "batches": len(plan["batches"]),
        "committed_batches": committed_batches,
        "inserted": inserted,
        "unchanged": unchanged,
        "withdrawn_kept": withdrawn_kept,
        "conflicts": conflicts,
        "rejected": failed_batch is not None,
        "failed_batch": failed_batch,
        "errorType": error_type,
        "remoteImport": "not_performed",
        "serviceCheck": "not_attempted_offline",
    }


def _print_json(value):
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    plan_cmd = sub.add_parser("plan", help="write a D1 parameterized batch plan JSON")
    plan_cmd.add_argument("--manifest", required=True, type=Path)
    plan_cmd.add_argument("--out", required=True, type=Path)

    sim_cmd = sub.add_parser("simulate-sqlite", help="apply the plan to local SQLite offline")
    sim_cmd.add_argument("--manifest", required=True, type=Path)
    sim_cmd.add_argument("--db", required=True, type=Path)
    sim_cmd.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA_PATH)

    args = parser.parse_args(argv)
    try:
        items, manifest_sha = load_reviewed_manifest(args.manifest)
    except ManifestError as exc:
        _print_json({"error": str(exc), "remoteImport": "not_performed"})
        return 2
    except OSError as exc:
        _print_json({"error": f"cannot read manifest: {type(exc).__name__}", "remoteImport": "not_performed"})
        return 1

    try:
        plan = build_plan(items, manifest_sha)
    except ManifestError as exc:
        _print_json({"error": str(exc), "remoteImport": "not_performed"})
        return 2
    if args.command == "plan":
        try:
            payload = json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
            args.out.write_bytes(payload + b"\n")
        except OSError as exc:
            _print_json({"error": f"cannot write plan: {type(exc).__name__}", "remoteImport": "not_performed"})
            return 1
        _print_json({
            "schema": PLAN_SUMMARY_SCHEMA,
            "manifestSha256": manifest_sha,
            "planSha256": hashlib.sha256(payload + b"\n").hexdigest(),
            "items": plan["counts"]["items"],
            "batches": plan["counts"]["batches"],
            "statements": plan["counts"]["statements"],
            "remoteImport": "not_performed",
            "serviceCheck": "not_attempted_offline",
        })
        return 0

    try:
        summary = simulate_sqlite(args.db, items, plan, args.schema)
    except OSError as exc:
        _print_json({"error": f"cannot simulate: {type(exc).__name__}", "remoteImport": "not_performed"})
        return 1
    _print_json(summary)
    return 0 if not summary["rejected"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
