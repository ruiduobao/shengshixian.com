#!/usr/bin/env python3
"""Shared, portable helpers for the CTAmap full-history search index tools.

No machine paths, no network, stdlib only.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from pathlib import Path

FIRST_YEAR = 1949
LAST_YEAR = 2026
YEARS = tuple(range(FIRST_YEAR, LAST_YEAR + 1))
LEVELS = ("province", "prefecture", "county")
LEVEL_IDX = {v: i for i, v in enumerate(LEVELS)}
FIELDS = ("featureId", "code", "name", "level", "provinceCode", "provinceName", "year", "kind")
IDENTITY_FIELDS = ("name", "level", "provinceCode", "code", "provinceName", "kind")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
YEAR_RE = re.compile(r"^[0-9]{4}$")
SEARCH_MANIFEST_SCHEMA = "ctamap.native-search-index-manifest.v1"
INDEX_SCHEMA = "ctamap.search-history-index.v1"
INDEX_MANIFEST_SCHEMA = "ctamap.search-history-index-manifest.v1"
OVERLAY_SCHEMA = "ctamap.search-history-overlay.v1"
OVERLAY_MANIFEST_SCHEMA = "ctamap.search-history-overlay-manifest.v1"
MAX_FIELD_LEN = 256


class ToolError(Exception):
    """Fail-closed tool error with a stable code."""

    def __init__(self, code: str, message: str, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def __str__(self):
        return f"{self.code}: {self.message}"


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def strict_json_bytes(raw: bytes, label: str):
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ToolError("invalid_utf8", f"{label} is not valid UTF-8", {"label": label}) from exc
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ToolError("invalid_json", f"{label} is not valid JSON: {exc}", {"label": label}) from exc
    return value


def strict_json_file(path: Path, label: str):
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ToolError("read_failed", f"cannot read {label}: {path}", {"label": label}) from exc
    return raw, strict_json_bytes(raw, label)


def canonical_json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def safe_rel_path(root: Path, rel: str, label: str) -> Path:
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel or ":" in rel:
        raise ToolError("unsafe_path", f"{label} is not a safe relative path", {"label": label, "value": rel})
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ToolError("unsafe_path", f"{label} has unsafe path segment", {"label": label, "value": rel})
    root_resolved = root.resolve()
    path = (root / rel).resolve()
    try:
        path.relative_to(root_resolved)
    except ValueError as exc:
        raise ToolError("unsafe_path", f"{label} escapes source root", {"label": label}) from exc
    if path.is_symlink() or not path.is_file():
        raise ToolError("missing_file", f"{label} is not a regular file", {"label": label, "value": rel})
    return path


def utf16_sort_key(value: str) -> bytes:
    return (value or "").encode("utf-16-be")


def compare_js_strings(a, b) -> int:
    """Compare like JavaScript a < b (UTF-16 code units)."""
    left = a if isinstance(a, str) else ""
    right = b if isinstance(b, str) else ""
    lk = utf16_sort_key(left)
    rk = utf16_sort_key(right)
    return (lk > rk) - (lk < rk)


def validate_public_row(row, year: int, label: str) -> dict:
    if not isinstance(row, dict):
        raise ToolError("invalid_row", f"{label} is not an object", {"label": label})
    if set(row.keys()) != set(FIELDS):
        raise ToolError("invalid_row_keys", f"{label} keys must be exactly {list(FIELDS)}",
                        {"label": label, "keys": list(row.keys())})
    out = {}
    for field in FIELDS:
        value = row[field]
        if field == "year":
            if type(value) is not int or value != year:
                raise ToolError("invalid_year", f"{label} year mismatch", {"label": label, "value": value})
            out[field] = value
        else:
            if not isinstance(value, str):
                raise ToolError("invalid_field", f"{label} field {field} is not a string", {"label": label, "field": field})
            if len(value) > MAX_FIELD_LEN or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                raise ToolError("invalid_field", f"{label} field {field} is unsafe", {"label": label, "field": field})
            out[field] = value
    if not out["featureId"]:
        raise ToolError("invalid_feature_id", f"{label} has empty featureId", {"label": label})
    if out["level"] not in LEVELS:
        raise ToolError("invalid_level", f"{label} has invalid level", {"label": label, "level": out["level"]})
    return out


def identity_key(row) -> tuple:
    return tuple(row.get(field, "") for field in IDENTITY_FIELDS)


def identity_key_list(row) -> list:
    return [row.get(field, "") for field in IDENTITY_FIELDS]


def all_years_present(mapping) -> bool:
    if not isinstance(mapping, dict):
        return False
    if len(mapping) != len(YEARS):
        return False
    return sorted(mapping.keys()) == [str(y) for y in YEARS]


def load_and_verify_source_manifest(source_manifest: Path, expected_manifest_sha256: str,
                                    expected_root_sha256: str):
    raw, manifest = strict_json_file(source_manifest, "source search manifest")
    actual_sha = sha256_bytes(raw)
    if actual_sha != expected_manifest_sha256:
        raise ToolError("source_manifest_sha_mismatch", "source search manifest sha256 does not match pin",
                        {"expected": expected_manifest_sha256, "actual": actual_sha})
    if not isinstance(manifest, dict) or manifest.get("schema") != SEARCH_MANIFEST_SCHEMA:
        raise ToolError("source_manifest_invalid", "source search manifest schema invalid")
    if manifest.get("rootIndexSha256") != expected_root_sha256:
        raise ToolError("root_index_sha_mismatch", "source search manifest rootIndexSha256 does not match pin",
                        {"expected": expected_root_sha256, "actual": manifest.get("rootIndexSha256")})
    years = manifest.get("years")
    if not all_years_present(years):
        raise ToolError("source_years_invalid", "source search manifest must contain exact 1949-2026 years")
    updated = manifest.get("updatedYears")
    if not isinstance(updated, list) or sorted(str(x) for x in updated) != [str(y) for y in YEARS]:
        raise ToolError("source_years_invalid", "source search manifest updatedYears must be exact 1949-2026")
    for y in YEARS:
        entry = years[str(y)]
        if not isinstance(entry, dict):
            raise ToolError("source_manifest_invalid", f"manifest entry invalid for {y}")
        expected_key = f"packages/{y}/search.json"
        if entry.get("key") != expected_key:
            raise ToolError("source_key_invalid", f"manifest key invalid for {y}", {"year": y})
        for field in ("bytes", "rows", "sha256"):
            if field not in entry:
                raise ToolError("source_manifest_invalid", f"manifest entry missing {field} for {y}")
        if type(entry["bytes"]) is not int or entry["bytes"] < 0:
            raise ToolError("source_manifest_invalid", f"manifest bytes invalid for {y}")
        if type(entry["rows"]) is not int or entry["rows"] < 0:
            raise ToolError("source_manifest_invalid", f"manifest rows invalid for {y}")
        if not isinstance(entry["sha256"], str) or not HEX64.fullmatch(entry["sha256"]):
            raise ToolError("source_manifest_invalid", f"manifest sha256 invalid for {y}")
        levels = entry.get("levels")
        if not isinstance(levels, dict) or set(levels.keys()) != set(LEVELS):
            raise ToolError("source_manifest_invalid", f"manifest levels invalid for {y}")
        for level in LEVELS:
            if type(levels[level]) is not int or levels[level] < 0:
                raise ToolError("source_manifest_invalid", f"manifest level count invalid for {y}/{level}")
    return raw, actual_sha, manifest


def load_year_file(source_root: Path, entry: dict, year: int):
    """Read one pinned year search file once; return (rows, stats). Never caches raw bytes."""
    rel = entry["key"]
    path = safe_rel_path(source_root, rel, f"search file {year}")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ToolError("read_failed", f"cannot read search file {year}") from exc
    if len(raw) != entry["bytes"]:
        raise ToolError("source_bytes_mismatch", f"bytes mismatch for {year}",
                        {"year": year, "expected": entry["bytes"], "actual": len(raw)})
    actual_sha = sha256_bytes(raw)
    if actual_sha != entry["sha256"]:
        raise ToolError("source_sha_mismatch", f"sha256 mismatch for {year}",
                        {"year": year, "expected": entry["sha256"], "actual": actual_sha})
    doc = strict_json_bytes(raw, f"search file {year}")
    if not isinstance(doc, dict) or set(doc.keys()) != {"results"} or not isinstance(doc["results"], list):
        raise ToolError("source_content_invalid", f"search file {year} must be only {{results:[...]}}")
    rows = doc["results"]
    # Validate rows, same-year duplicate featureId handling, per-level counts.
    # Manifest rows/levels follow the deduplicated public-row contract; an input
    # file may still carry exact same-year duplicate featureId rows defensively.
    seen_ids = {}
    validated = []
    collapsed = 0
    level_counts = {level: 0 for level in LEVELS}
    for index, raw_row in enumerate(rows):
        row = validate_public_row(raw_row, year, f"search {year}[{index}]")
        fid = row["featureId"]
        prior = seen_ids.get(fid)
        if prior is not None:
            if prior != row:
                raise ToolError("same_year_feature_id_conflict",
                                f"duplicate featureId in year {year} has conflicting fields",
                                {"year": year, "featureId": fid})
            collapsed += 1
            continue
        seen_ids[fid] = row
        validated.append(row)
        level_counts[row["level"]] += 1
    if len(validated) != entry["rows"]:
        raise ToolError("source_rows_mismatch", f"rows mismatch for {year}",
                        {"year": year, "expected": entry["rows"], "actual": len(validated),
                         "sourceRows": len(rows), "duplicateRowsCollapsed": collapsed})
    expected_counts = entry["levels"]
    for level in LEVELS:
        if level_counts[level] != expected_counts[level]:
            raise ToolError("source_levels_mismatch", f"level count mismatch for {year}/{level}",
                            {"year": year, "level": level, "expected": expected_counts[level],
                             "actual": level_counts[level]})
    return validated, {
        "bytes": len(raw), "rows": len(validated), "sourceRows": len(rows),
        "duplicateRowsCollapsed": collapsed,
    }


def encode_years_mask(mask: int) -> str:
    return base64.b64encode(int(mask).to_bytes(10, "little")).decode("ascii")


def encode_feature_id(fid: str):
    if isinstance(fid, str) and HEX64.fullmatch(fid):
        return base64.b64encode(bytes.fromhex(fid)).decode("ascii")
    return fid


def decode_feature_id(value) -> str:
    if not isinstance(value, str):
        raise ToolError("index_corrupt", "featureId record is not a string")
    if len(value) == 44:
        try:
            raw = base64.b64decode(value, validate=True)
        except Exception:
            return value
        if len(raw) == 32:
            return raw.hex()
    return value


def build_groups_from_years(source_root: Path, manifest: dict, on_year=None):
    """One sequential shallow pass over 78 pinned year files.

    Returns identity groups: key -> {mask, latest, reps, first}.
    Same-year distinct featureIds for one identity are preserved in reps.
    """
    groups = {}
    year_stats = {}
    total_raw_rows = 0
    total_rows = 0
    collapsed = 0
    for year in YEARS:
        entry = manifest["years"][str(year)]
        rows, stats = load_year_file(source_root, entry, year)
        year_stats[year] = stats
        total_raw_rows += stats["sourceRows"]
        total_rows += stats["rows"]
        collapsed += stats["duplicateRowsCollapsed"]
        bit = 1 << (year - FIRST_YEAR)
        for row in rows:
            key = identity_key(row)
            group = groups.get(key)
            if group is None:
                groups[key] = {"mask": bit, "latest": year, "first": year, "reps": [row]}
            else:
                group["mask"] |= bit
                if year > group["latest"]:
                    group["latest"] = year
                    group["reps"] = [row]
                elif year == group["latest"]:
                    # Same identity and same year but distinct featureIds:
                    # preserve them (already unique by featureId within year).
                    if all(rep["featureId"] != row["featureId"] for rep in group["reps"]):
                        group["reps"].append(row)
                if year < group["first"]:
                    group["first"] = year
        if on_year is not None:
            on_year(year, stats, len(groups))
    return groups, {
        "totalSourceRows": total_raw_rows, "totalRows": total_rows,
        "sameYearDuplicateRowsCollapsed": collapsed,
        "totalBytes": sum(s["bytes"] for s in year_stats.values()),
        "maxGroups": len(groups),
        "yearStats": year_stats,
    }


def sort_rep_records(groups) -> list:
    """Flatten groups into deterministic representative records.

    Each record: {row, mask, first, latest}. Same identity can have multiple
    records (same latest year, distinct featureIds); never collapsed.
    """
    records = []
    for key, group in groups.items():
        for row in group["reps"]:
            records.append({"row": row, "mask": group["mask"], "first": group["first"],
                            "latest": group["latest"]})
    records.sort(key=lambda rec: (
        utf16_sort_key(rec["row"]["name"]),
        utf16_sort_key(rec["row"]["provinceCode"]),
        utf16_sort_key(rec["row"]["level"]),
        utf16_sort_key(rec["row"]["code"]),
        utf16_sort_key(rec["row"]["featureId"]),
        rec["row"]["year"],
    ))
    return records
