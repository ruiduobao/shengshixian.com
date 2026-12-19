#!/usr/bin/env python3
"""Import a reviewed whitelist manifest of legacy public clues into SQLite/D1 schema.

This is an offline, reusable migration entry for legacy public messages (for
example previously public Twikoo comments). It never contacts external services
and never reads raw Twikoo identity/attachment data. The only accepted input is
a reviewed JSON manifest whose fields are strictly whitelisted:

    {
      "schema": "ctamap.public-clue-manifest.v1",
      "reviewed": true,
      "items": [
        {
          "sourceKey": "legacy:...",          # required, must start with legacy:
          "body": "...",                      # required, public text
          "author": "...",                    # optional, public signature
          "time": "...",                      # optional, public display time
          "source": "...",                    # optional, public source info
          "sourceUrl": "/pages/.../",         # required, original public URL/path
          "parentSourceKey": "legacy:..."     # optional, must start with legacy:
        }
      ]
    }

Unknown keys at top level or item level are rejected, so raw Twikoo metadata
(mail, ip, ua, avatar, pid, rid, comment objects, attachments, ...) cannot
enter the candidate database. Repeating the same manifest is idempotent:
matching rows count as unchanged; changed rows with the same sourceKey are
reported as conflicts and nothing is written. Parent references are preserved
and may point to an earlier item in the manifest or an existing row.

Usage:
    python tools/import_legacy_clues.py --manifest reviewed.json --db local.sqlite
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

MANIFEST_SCHEMA = "ctamap.public-clue-manifest.v1"
TOP_LEVEL_KEYS = frozenset({"schema", "reviewed", "items"})
ITEM_KEYS = frozenset({
    "sourceKey", "sourceUrl", "parentSourceKey", "body", "author", "time", "source",
})
REQUIRED_ITEM_KEYS = ("sourceKey", "body", "sourceUrl")

LEGACY_KEY_PREFIX = "legacy:"
MAX_SOURCE_KEY = 200
MAX_SOURCE_URL = 2000
MAX_PARENT_KEY = 200
MAX_BODY = 5000
MAX_AUTHOR = 120
MAX_TIME = 120
MAX_SOURCE = 1000

SINGLE_LINE_CTRL = re.compile(r"[\x00-\x1f\x7f]")
MULTILINE_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_SCHEMA_PATH = Path(__file__).resolve().parent.parent / "cloud" / "clues.sql"


class ManifestError(ValueError):
    """The manifest is not a reviewed, strictly whitelisted public clue list."""


def _clean_text(value, label, max_length, *, required=False, multiline=False):
    if value is None:
        if required:
            raise ManifestError(f"{label} is required")
        return None
    if not isinstance(value, str):
        raise ManifestError(f"{label} must be a string")
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    text = text.strip()
    if not text:
        if required:
            raise ManifestError(f"{label} is required")
        return None
    pattern = MULTILINE_CTRL if multiline else SINGLE_LINE_CTRL
    if pattern.search(text):
        raise ManifestError(f"{label} contains control characters")
    if len(text) > max_length:
        raise ManifestError(f"{label} exceeds {max_length} characters")
    return text


def validate_manifest(data):
    """Validate a reviewed manifest and return normalized DB field dictionaries."""
    if not isinstance(data, dict):
        raise ManifestError("manifest must be a JSON object")
    unknown_top = set(data) - TOP_LEVEL_KEYS
    if unknown_top:
        raise ManifestError("manifest contains unsupported fields")
    missing_top = TOP_LEVEL_KEYS - set(data)
    if missing_top:
        raise ManifestError("manifest is missing required fields")
    if data.get("schema") != MANIFEST_SCHEMA:
        raise ManifestError(f"schema must be {MANIFEST_SCHEMA}")
    if data.get("reviewed") is not True:
        raise ManifestError("manifest must be explicitly reviewed=true")
    items = data.get("items")
    if not isinstance(items, list):
        raise ManifestError("items must be a list")

    normalized = []
    seen = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ManifestError(f"item {index} must be an object")
        unknown = set(item) - ITEM_KEYS
        if unknown:
            raise ManifestError(f"item {index} contains unsupported fields")
        for key in REQUIRED_ITEM_KEYS:
            if key not in item:
                raise ManifestError(f"item {index} is missing {key}")
        source_key = _clean_text(item.get("sourceKey"), "sourceKey", MAX_SOURCE_KEY, required=True)
        if not source_key.startswith(LEGACY_KEY_PREFIX) or len(source_key) == len(LEGACY_KEY_PREFIX):
            raise ManifestError("sourceKey must start with legacy: and include a suffix")
        if source_key in seen:
            raise ManifestError("duplicate sourceKey within manifest")
        seen.add(source_key)
        body = _clean_text(item.get("body"), "body", MAX_BODY, required=True, multiline=True)
        parent_source_key = _clean_text(
            item.get("parentSourceKey"), "parentSourceKey", MAX_PARENT_KEY,
        )
        if parent_source_key is not None:
            if (not parent_source_key.startswith(LEGACY_KEY_PREFIX)
                    or len(parent_source_key) == len(LEGACY_KEY_PREFIX)):
                raise ManifestError("parentSourceKey must start with legacy: and include a suffix")
            if parent_source_key == source_key:
                raise ManifestError("parentSourceKey cannot equal sourceKey")
        normalized.append({
            "source_key": source_key,
            "source_url": _clean_text(
                item.get("sourceUrl"), "sourceUrl", MAX_SOURCE_URL, required=True,
            ),
            "parent_source_key": parent_source_key,
            "body": body,
            "author": _clean_text(item.get("author"), "author", MAX_AUTHOR),
            "public_time": _clean_text(item.get("time"), "time", MAX_TIME),
            "source": _clean_text(item.get("source"), "source", MAX_SOURCE),
        })
    return normalized


def _row_matches(row, item):
    return (
        row["kind"] == "legacy"
        and row["status"] == "accepted"
        and row["source_url"] == item["source_url"]
        and row["parent_source_key"] == item["parent_source_key"]
        and row["body"] == item["body"]
        and row["author"] == item["author"]
        and row["public_time"] == item["public_time"]
        and row["source"] == item["source"]
    )


def apply_manifest(db_path, items, schema_path=None):
    """Apply normalized items idempotently. Conflicts abort without writes."""
    schema = Path(schema_path) if schema_path is not None else _SCHEMA_PATH
    ddl = schema.read_text(encoding="utf-8")
    conn = sqlite3.connect(str(db_path))
    try:
        conn.row_factory = sqlite3.Row
        conn.executescript(ddl)
        existing = {}
        for item in items:
            row = conn.execute(
                """SELECT source_key,source_url,parent_source_key,kind,body,author,
                          public_time,source,status
                   FROM public_clues WHERE source_key=?""",
                (item["source_key"],),
            ).fetchone()
            if row is not None:
                existing[item["source_key"]] = row

        conflicts = []
        new_items = []
        unchanged = 0
        for item in items:
            row = existing.get(item["source_key"])
            if row is None:
                new_items.append(item)
            elif _row_matches(row, item):
                unchanged += 1
            else:
                conflicts.append(item["source_key"])
        if conflicts:
            return {
                "schema": "ctamap.public-clue-import-result.v1",
                "inserted": 0,
                "unchanged": unchanged,
                "conflicts": conflicts,
                "total": len(items),
            }

        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with conn:
            for item in new_items:
                conn.execute(
                    """INSERT INTO public_clues(
                           source_key,source_url,parent_source_key,clue_id,kind,body,
                           author,public_time,source,status,created_at,published_at
                       ) VALUES(?,?,?,NULL,'legacy',?,?,?,?,'accepted',?,?)""",
                    (
                        item["source_key"],
                        item["source_url"],
                        item["parent_source_key"],
                        item["body"],
                        item["author"],
                        item["public_time"],
                        item["source"],
                        now,
                        now,
                    ),
                )
        return {
            "schema": "ctamap.public-clue-import-result.v1",
            "inserted": len(new_items),
            "unchanged": unchanged,
            "conflicts": [],
            "total": len(items),
        }
    finally:
        conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path, help="reviewed JSON manifest")
    parser.add_argument("--db", required=True, type=Path, help="SQLite database path")
    parser.add_argument(
        "--schema", type=Path, default=_SCHEMA_PATH,
        help="idempotent clues schema SQL (default: cloud/clues.sql)",
    )
    args = parser.parse_args(argv)
    try:
        raw = args.manifest.read_text(encoding="utf-8-sig")
        data = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": f"cannot read manifest: {type(exc).__name__}"}), file=sys.stderr)
        return 2
    try:
        items = validate_manifest(data)
        result = apply_manifest(args.db, items, args.schema)
    except ManifestError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": f"import failed: {type(exc).__name__}"}), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if not result["conflicts"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
