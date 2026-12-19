#!/usr/bin/env python3
"""Export yearly public search indexes from a sealed native-features root.

Public contract (Worker / QuickSearch):
  packages/YYYY/search.json contains {"results": [
      {featureId, code, name, level, provinceCode, provinceName, year, kind}, ...
  ]}
Rows are sorted deterministically and de-duplicated by featureId.

Inputs are explicit CLI paths; this file contains no machine path or user data.
For each requested year the tool:
  - reads root index + year index + that year's pinned leaf/manifest objects only
  - verifies every object's byte length and SHA-256 against its pin
  - extracts only the eight public properties; geometry is never written or kept
  - verifies per-scope/per-level counts and duplicate-ID attribute equality
  - atomically writes packages/YYYY/search.json under --out
  - updates OUT/search-index-manifest.json after each year so --resume can skip
    completed years after interruption; --expected FILE can pin SHA/counts.

Multi-year invocation is sequential and resumable:
  python export_native_search_index.py --root ROOT --year 1999 --out OUT
  python export_native_search_index.py --root ROOT --year 1999 --year 2000 --out OUT --resume
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
from pathlib import Path

LEVELS = ("province", "prefecture", "county")
LEVEL_ORDER = {name: idx for idx, name in enumerate(LEVELS)}
FIELDS = ("featureId", "code", "name", "level", "provinceCode", "provinceName", "year", "kind")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
MANIFEST_NAME = "search-index-manifest.json"
MANIFEST_SCHEMA = "ctamap.native-search-index-manifest.v1"


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def safe_rel(root: Path, rel: str, label: str) -> Path:
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel or ":" in rel:
        raise ValueError(f"{label} is not a safe relative key: {rel!r}")
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"{label} contains an unsafe segment: {rel!r}")
    path = (root / rel).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError(f"{label} escapes root: {rel!r}") from exc
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} is not a regular file: {rel!r}")
    return path


def read_pinned(root: Path, rel: str, pin: dict, label: str) -> bytes:
    if not isinstance(pin, dict) or not isinstance(pin.get("sha256"), str) \
            or not HEX64.fullmatch(pin["sha256"]) or type(pin.get("bytes")) is not int or pin["bytes"] < 1:
        raise ValueError(f"{label} pin invalid: {rel!r}")
    path = safe_rel(root, rel, label)
    raw = path.read_bytes()
    if len(raw) != pin["bytes"] or sha256_bytes(raw) != pin["sha256"]:
        raise ValueError(f"{label} pin mismatch: {rel}")
    return raw


def validate_header(doc, label: str) -> None:
    if not isinstance(doc, dict) or doc.get("schemaVersion") != 1 \
            or doc.get("format") != "ctamap-native-features" \
            or doc.get("precision") != "native" or doc.get("simplified") is not False:
        raise ValueError(f"{label} header invalid")


def validate_props(props, year: int, level: str, scope_province: str | None) -> dict:
    if not isinstance(props, dict) or tuple(props.keys()) != FIELDS:
        raise ValueError(f"native properties keys mismatch: {list(props or {})}")
    row = {}
    for field in FIELDS:
        value = props[field]
        if field == "year":
            if type(value) is not int or value != year:
                raise ValueError(f"native year mismatch: {value!r}")
            row[field] = value
        else:
            if not isinstance(value, str):
                raise ValueError(f"native field {field} is not a string: {value!r}")
            if len(value) > 256 or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                raise ValueError(f"native field {field} unsafe: {value!r}")
            if field == "featureId" and not value:
                raise ValueError("native featureId is empty")
            row[field] = value
    if row["level"] != level:
        raise ValueError(f"native level mismatch: {row['level']} != {level}")
    if scope_province is not None and row["provinceCode"] != scope_province:
        raise ValueError(f"native province scope mismatch: {row['provinceCode']} != {scope_province}")
    return row


def expected_entry(expected_data, year: int):
    if not expected_data:
        return None
    entry = None
    if isinstance(expected_data, dict):
        years = expected_data.get("years")
        if isinstance(years, dict):
            entry = years.get(str(year)) or years.get(year)
        if entry is None:
            entry = expected_data.get(str(year)) or expected_data.get(year)
    if isinstance(entry, dict) and isinstance(entry.get("expected"), dict):
        entry = entry["expected"]
    return entry


def check_expected(summary: dict, expected: dict | None) -> None:
    if not expected:
        return
    if not isinstance(expected, dict):
        raise ValueError("expected entry must be an object")
    for key in ("bytes", "rows"):
        if expected.get(key) is not None and expected[key] != summary[key]:
            raise ValueError(f"expected {key} mismatch: {expected[key]} != {summary[key]}")
    if expected.get("levels") is not None and expected["levels"] != summary["levels"]:
        raise ValueError(f"expected levels mismatch: {expected['levels']} != {summary['levels']}")
    if expected.get("sha256") is not None and expected["sha256"] != summary["sha256"]:
        raise ValueError(f"expected sha256 mismatch: {expected['sha256']} != {summary['sha256']}")


def load_manifest(out_dir: Path, root_index_sha: str) -> dict:
    path = out_dir / MANIFEST_NAME
    if not path.is_file():
        return {"schema": MANIFEST_SCHEMA, "rootIndexSha256": root_index_sha, "years": {}}
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema") != MANIFEST_SCHEMA \
            or not isinstance(manifest.get("years"), dict):
        raise ValueError(f"existing manifest invalid: {path}")
    prior_root = manifest.get("rootIndexSha256")
    if prior_root and prior_root != root_index_sha:
        raise ValueError("output directory belongs to a different root index; use a new --out")
    manifest["rootIndexSha256"] = root_index_sha
    return manifest


def write_atomic(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{time.time_ns()}")
    try:
        with tmp.open("wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def resume_complete(out_dir: Path, year: int, root_index_sha: str, year_pin: dict,
                    expected: dict | None) -> dict | None:
    manifest_path = out_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if manifest.get("rootIndexSha256") != root_index_sha:
        return None
    entry = (manifest.get("years") or {}).get(str(year))
    if not isinstance(entry, dict):
        return None
    if entry.get("yearIndex", {}).get("sha256") != year_pin.get("sha256") \
            or entry.get("key") != f"packages/{year}/search.json":
        return None
    target = out_dir / entry["key"]
    if not target.is_file():
        return None
    raw = target.read_bytes()
    summary = {
        "bytes": len(raw),
        "sha256": sha256_bytes(raw),
        "rows": entry.get("rows"),
        "levels": entry.get("levels"),
    }
    if summary["sha256"] != entry.get("sha256") or summary["bytes"] != entry.get("bytes"):
        return None
    try:
        check_expected(summary, expected)
    except ValueError:
        return None
    return summary


def export_year(root: Path, year: int, out_dir: Path, expected: dict | None) -> dict:
    t0 = time.time()
    root_index_raw = (root / "native-features" / "index.json").read_bytes()
    root_index = json.loads(root_index_raw.decode("utf-8"))
    validate_header(root_index, "root index")
    if not isinstance(root_index.get("years"), dict) or str(year) not in root_index["years"]:
        raise ValueError(f"year not present in root index: {year}")
    year_pin = root_index["years"][str(year)]
    expected_key = f"native-features/index/{year}.json"
    if not isinstance(year_pin, dict) or year_pin.get("key") != expected_key:
        raise ValueError(f"year index key invalid: {year}")
    year_raw = read_pinned(root, expected_key, year_pin, "year index")
    year_index = json.loads(year_raw.decode("utf-8"))
    validate_header(year_index, "year index")
    if year_index.get("year") != year or not isinstance(year_index.get("levels"), dict):
        raise ValueError(f"year index identity invalid: {year}")

    by_id: dict[str, dict] = {}
    duplicate_ids = 0
    read_bytes = 0
    leaf_count = 0
    manifest_count = 0
    feature_total_read = 0
    per_level_unique = {level: 0 for level in LEVELS}
    per_scope_read = {level: {} for level in LEVELS}
    per_scope_declared = {level: {} for level in LEVELS}

    for level in LEVELS:
        entries = year_index["levels"].get(level)
        if not isinstance(entries, dict):
            raise ValueError(f"year index missing level: {year}/{level}")
        for scope in sorted(entries):
            entry = entries[scope]
            declared = entry.get("features")
            if type(declared) is not int or declared < 0:
                raise ValueError(f"scope features count invalid: {year}/{level}/{scope}")
            scope_check = scope if scope != "all" else None
            specs = []
            if "manifest" in entry or "key" not in entry:
                manifest_pin = entry.get("manifest")
                if not isinstance(manifest_pin, dict):
                    raise ValueError(f"scope manifest pin missing: {year}/{level}/{scope}")
                manifest_raw = read_pinned(root, manifest_pin.get("key"), manifest_pin,
                                           f"scope manifest {year}/{level}/{scope}")
                manifest = json.loads(manifest_raw.decode("utf-8"))
                validate_header(manifest, "scope manifest")
                if manifest.get("year") != year or manifest.get("level") != level \
                        or manifest.get("province") != scope:
                    raise ValueError(f"scope manifest identity mismatch: {year}/{level}/{scope}")
                chunks = manifest.get("chunks")
                if not isinstance(chunks, list) or len(chunks) != entry.get("chunks"):
                    raise ValueError(f"scope manifest chunks mismatch: {year}/{level}/{scope}")
                if sum(c.get("bytes", 0) for c in chunks) != entry.get("bytes"):
                    raise ValueError(f"scope manifest bytes mismatch: {year}/{level}/{scope}")
                if sum(c.get("features", 0) for c in chunks) != declared:
                    raise ValueError(f"scope manifest feature count mismatch: {year}/{level}/{scope}")
                manifest_count += 1
                specs = chunks
            else:
                specs = [entry]
            scope_read = 0
            for spec in specs:
                if not isinstance(spec, dict) or not isinstance(spec.get("key"), str):
                    raise ValueError(f"leaf pin invalid: {year}/{level}/{scope}")
                raw = read_pinned(root, spec["key"], spec, f"leaf {year}/{level}/{scope}")
                leaf_count += 1
                read_bytes += len(raw)
                doc = json.loads(raw.decode("utf-8"))
                if not isinstance(doc, dict) or doc.get("type") != "FeatureCollection" \
                        or not isinstance(doc.get("features"), list):
                    raise ValueError(f"leaf is not a FeatureCollection: {spec['key']}")
                if spec.get("features") is not None and len(doc["features"]) != spec["features"]:
                    raise ValueError(f"leaf feature count mismatch: {spec['key']}")
                for feature in doc["features"]:
                    if not isinstance(feature, dict) or feature.get("type") != "Feature":
                        raise ValueError(f"invalid feature in leaf: {spec['key']}")
                    row = validate_props(feature.get("properties"), year, level, scope_check)
                    feature_total_read += 1
                    scope_read += 1
                    fid = row["featureId"]
                    existing = by_id.get(fid)
                    if existing is None:
                        by_id[fid] = row
                        per_level_unique[level] += 1
                    else:
                        duplicate_ids += 1
                        if existing != row:
                            raise ValueError(f"duplicate featureId has conflicting attributes: {fid}")
                del raw, doc
            if scope_read != declared:
                raise ValueError(f"scope feature count mismatch: {year}/{level}/{scope} "
                                 f"read {scope_read} != {declared}")
            per_scope_declared[level][scope] = declared
            per_scope_read[level][scope] = scope_read

    for level in LEVELS:
        entries = year_index["levels"][level]
        if level == "province":
            if "all" in entries and entries["all"].get("features") != per_level_unique["province"]:
                raise ValueError(f"province all count mismatch: {year}")
            single_sum = sum(entries[s].get("features", 0) for s in entries if s != "all")
            if single_sum != per_level_unique["province"]:
                raise ValueError(f"province single scope sum mismatch: {year}")
        else:
            scope_sum = sum(entries[s].get("features", 0) for s in entries)
            if scope_sum != per_level_unique[level]:
                raise ValueError(f"{level} scope sum mismatch: {year}")

    results = sorted(by_id.values(), key=lambda row: (
        LEVEL_ORDER[row["level"]], row["code"], row["name"], row["provinceCode"], row["featureId"]
    ))
    raw_out = json.dumps({"results": results}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    summary = {
        "bytes": len(raw_out),
        "sha256": sha256_bytes(raw_out),
        "rows": len(results),
        "levels": per_level_unique,
    }
    check_expected(summary, expected)
    target = out_dir / "packages" / str(year) / "search.json"
    write_atomic(target, raw_out)
    summary.update({
        "year": year,
        "key": f"packages/{year}/search.json",
        "path": str(target),
        "yearIndex": {"key": expected_key, "bytes": year_pin["bytes"], "sha256": year_pin["sha256"]},
        "duplicateIds": duplicate_ids,
        "featuresRead": feature_total_read,
        "leafCount": leaf_count,
        "scopeManifestCount": manifest_count,
        "readBytes": read_bytes,
        "scopeCounts": {
            level: {"scopes": len(per_scope_read[level]),
                    "declared": per_scope_declared[level],
                    "read": per_scope_read[level]}
            for level in LEVELS
        },
        "elapsedSeconds": round(time.time() - t0, 3),
    })
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, help="sealed native root directory")
    parser.add_argument("--year", type=int, nargs="+", action="extend", required=True,
                        help="year(s) to export; repeat or list multiple values")
    parser.add_argument("--out", required=True, help="output directory root")
    parser.add_argument("--resume", action="store_true",
                        help="skip years already complete in OUT search-index-manifest.json")
    parser.add_argument("--expected", default=None,
                        help="optional JSON file mapping years to expected sha256/bytes/rows/levels")
    args = parser.parse_args()

    root = Path(args.root).expanduser().resolve()
    out_dir = Path(args.out).expanduser().resolve()
    if not root.is_dir():
        raise SystemExit(f"root not found: {root}")
    years = sorted(set(args.year))
    if not years:
        raise SystemExit("no years requested")
    expected_data = None
    if args.expected:
        expected_data = json.loads(Path(args.expected).expanduser().read_text(encoding="utf-8"))

    root_index_raw = (root / "native-features" / "index.json").read_bytes()
    root_index = json.loads(root_index_raw.decode("utf-8"))
    validate_header(root_index, "root index")
    root_index_sha = sha256_bytes(root_index_raw)
    manifest = load_manifest(out_dir, root_index_sha)

    results = []
    failed = False
    for year in years:
        try:
            expected = expected_entry(expected_data, year)
            skipped = None
            if args.resume:
                year_pin = (root_index.get("years") or {}).get(str(year))
                if isinstance(year_pin, dict):
                    skipped = resume_complete(out_dir, year, root_index_sha, year_pin, expected)
            if skipped is not None:
                results.append({"year": year, "status": "skipped_complete", **skipped})
                continue
            summary = export_year(root, year, out_dir, expected)
            manifest["years"][str(year)] = {
                "key": summary["key"],
                "bytes": summary["bytes"],
                "sha256": summary["sha256"],
                "rows": summary["rows"],
                "levels": summary["levels"],
                "yearIndex": summary["yearIndex"],
                "rootIndexSha256": root_index_sha,
                "duplicateIds": summary["duplicateIds"],
                "leafCount": summary["leafCount"],
                "scopeManifestCount": summary["scopeManifestCount"],
                "readBytes": summary["readBytes"],
            }
            manifest["updatedYears"] = sorted(manifest["years"], key=int)
            write_atomic(
                out_dir / MANIFEST_NAME,
                (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            )
            results.append({"year": year, "status": "generated", **summary})
        except Exception as exc:
            failed = True
            results.append({"year": year, "status": "error", "error": str(exc)})
    print(json.dumps({"root": str(root), "out": str(out_dir), "results": results}, ensure_ascii=False, indent=2))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
