#!/usr/bin/env python3
"""Formal portable producer for the CTAmap bounded full-history search index.

Reads the pinned 78-year public thin-search source set exactly once, sequentially,
with shallow memory (only latest-year representative rows per identity are kept).
Verifies explicit version / source-manifest SHA / root SHA pins before writing.
Outputs content-addressed directory + shards + deterministic manifest + receipt.

No network, no Git, no machine-path defaults.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from search_history_core import (
    FIELDS, FIRST_YEAR, INDEX_MANIFEST_SCHEMA, INDEX_SCHEMA, LAST_YEAR, LEVEL_IDX,
    LEVELS, OVERLAY_SCHEMA, ToolError, YEARS, build_groups_from_years, canonical_json_bytes,
    encode_feature_id, encode_years_mask, identity_key, load_and_verify_source_manifest,
    sha256_bytes, sort_rep_records, strict_json_file, utf16_sort_key,
)


def build_index_objects(groups, shard_count: int):
    """Build deterministic directory/shard bytes from identity groups."""
    records = sort_rep_records(groups)
    if not records:
        raise ToolError("empty_index", "source produced no representative records")

    # string/id tables
    names = sorted({rec["row"]["name"] for rec in records}, key=utf16_sort_key)
    name_id = {name: i for i, name in enumerate(names)}
    provinces = sorted({(rec["row"]["provinceCode"], rec["row"]["provinceName"]) for rec in records},
                       key=lambda p: (utf16_sort_key(p[0]), utf16_sort_key(p[1])))
    prov_id = {p: i for i, p in enumerate(provinces)}
    kinds = sorted({rec["row"]["kind"] for rec in records}, key=utf16_sort_key)
    kind_id = {k: i for i, k in enumerate(kinds)}

    # directory name ranges (records sorted by name first)
    name_start = []
    name_count = []
    i = 0
    while i < len(records):
        name = records[i]["row"]["name"]
        j = i
        while j < len(records) and records[j]["row"]["name"] == name:
            j += 1
        name_start.append(i)
        name_count.append(j - i)
        i = j

    # codes map code -> record ordinals (sorted)
    codes_map = {}
    for idx, rec in enumerate(records):
        code = rec["row"]["code"]
        if code:
            codes_map.setdefault(code, []).append(idx)
    codes = {code: codes_map[code] for code in sorted(codes_map.keys(), key=utf16_sort_key)}

    shard_count = max(1, min(shard_count, len(records)))
    chunk = (len(records) + shard_count - 1) // shard_count
    shard_docs = []
    shard_meta = []
    objects = []
    for s in range(shard_count):
        start = s * chunk
        end = min(len(records), start + chunk)
        if start >= end:
            continue
        rows = []
        for rec in records[start:end]:
            row = rec["row"]
            rows.append([
                name_id[row["name"]],
                row["code"],
                LEVEL_IDX[row["level"]],
                prov_id[(row["provinceCode"], row["provinceName"])],
                kind_id[row["kind"]],
                row["year"],
                encode_feature_id(row["featureId"]),
                encode_years_mask(rec["mask"]),
            ])
        raw = canonical_json_bytes({"rows": rows})
        sha = sha256_bytes(raw)
        key = f"objects/{sha}.json"
        shard_docs.append((key, raw, sha))
        shard_meta.append({
            "index": s, "start": start, "end": end, "count": len(rows),
            "sha256": sha, "bytes": len(raw), "key": key,
        })
        objects.append({"role": "shard", "index": s, "key": key, "sha256": sha, "bytes": len(raw)})

    directory = {
        "schema": INDEX_SCHEMA,
        "format": "flat-names-codes-v1",
        "firstYear": FIRST_YEAR,
        "lastYear": LAST_YEAR,
        "years": list(YEARS),
        "names": names,
        "nameStart": name_start,
        "nameCount": name_count,
        "codes": codes,
        "provinces": [list(p) for p in provinces],
        "kinds": kinds,
        "shards": shard_meta,
        "recordCount": len(records),
        "identityGroupCount": len(groups),
        "sameYearRepresentativeRecords": sum(len(g["reps"]) - 1 for g in groups.values() if len(g["reps"]) > 1),
    }
    directory_raw = canonical_json_bytes(directory)
    directory_sha = sha256_bytes(directory_raw)
    directory_key = f"objects/{directory_sha}.json"
    objects.insert(0, {"role": "directory", "key": directory_key, "sha256": directory_sha,
                       "bytes": len(directory_raw)})
    return {
        "records": records,
        "directory": directory,
        "directory_raw": directory_raw,
        "directory_sha": directory_sha,
        "directory_key": directory_key,
        "shards": shard_docs,
        "objects": objects,
        "name_count": len(names),
        "code_count": len(codes),
    }


def write_object(out_dir: Path, key: str, raw: bytes):
    path = out_dir / key
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_bytes(raw)
    os.replace(tmp, path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source-root", required=True, help="directory containing packages/YYYY/search.json")
    ap.add_argument("--source-manifest", required=True, help="pinned native-search-index-manifest.json path")
    ap.add_argument("--source-manifest-sha256", required=True, help="pinned SHA-256 of source manifest file")
    ap.add_argument("--root-index-sha256", required=True, help="pinned base root index SHA-256")
    ap.add_argument("--version", required=True, help="explicit pinned data version, e.g. full-1949-2026-macau-composed-v1")
    ap.add_argument("--out", required=True, help="new/empty output directory")
    ap.add_argument("--shards", type=int, default=8, help="number of content-addressed shards (default 8)")
    ap.add_argument("--expect-first-year-row", default=None, help="optional verification query: term present in 1949")
    ap.add_argument("--expect-last-year-row", default=None, help="optional verification query: term present in 2026")
    ap.add_argument("--expect-historical-term", default=None, help="optional verification query: historical-only term")
    args = ap.parse_args(argv)

    try:
        if not args.version or not args.version.strip():
            raise ToolError("version_required", "--version must be non-empty")
        if not args.source_manifest_sha256 or not args.root_index_sha256:
            raise ToolError("pin_required", "source manifest SHA and root SHA pins are required")
        if args.shards < 1 or args.shards > 64:
            raise ToolError("shards_invalid", "--shards must be 1..64")
        source_root = Path(args.source_root).expanduser().resolve()
        source_manifest_path = Path(args.source_manifest).expanduser().resolve()
        out_dir = Path(args.out).expanduser().resolve()
        if out_dir.exists() and any(out_dir.iterdir()):
            raise ToolError("out_not_empty", "output directory must be new or empty")
        if not source_root.is_dir():
            raise ToolError("source_root_missing", "source root is not a directory")

        t0 = time.time()
        _raw, manifest_sha, manifest = load_and_verify_source_manifest(
            source_manifest_path, args.source_manifest_sha256, args.root_index_sha256)
        groups, stats = build_groups_from_years(source_root, manifest)
        built = build_index_objects(groups, args.shards)

        out_dir.mkdir(parents=True, exist_ok=True)
        for key, raw, _sha in built["shards"]:
            write_object(out_dir, key, raw)
        write_object(out_dir, built["directory_key"], built["directory_raw"])

        # deterministic manifest: no timestamps, no machine paths
        manifest_doc = {
            "schema": INDEX_MANIFEST_SCHEMA,
            "indexVersion": "v1",
            "version": args.version,
            "pins": {
                "version": args.version,
                "sourceManifestSha256": manifest_sha,
                "rootIndexSha256": args.root_index_sha256,
            },
            "source": {
                "kind": "native-search-index-package-set",
                "schema": "ctamap.native-search-index-manifest.v1",
                "rootIndexSha256": args.root_index_sha256,
                "manifestSha256": manifest_sha,
                "yearRange": {"first": FIRST_YEAR, "last": LAST_YEAR, "count": len(YEARS)},
                "totalBytes": stats["totalBytes"],
                "totalRows": stats["totalRows"],
                "totalSourceRows": stats["totalSourceRows"],
                "sameYearDuplicateRowsCollapsed": stats["sameYearDuplicateRowsCollapsed"],
            },
            "counts": {
                "identityGroups": len(groups),
                "representativeRecords": len(built["records"]),
                "sameYearDuplicateRepresentativeRecords": built["directory"]["sameYearRepresentativeRecords"],
                "names": built["name_count"],
                "codes": built["code_count"],
                "shards": len(built["shards"]),
            },
            "layout": {
                "contentAddressed": True,
                "directory": {
                    "key": built["directory_key"],
                    "sha256": built["directory_sha"],
                    "bytes": len(built["directory_raw"]),
                },
                "shards": [
                    {"index": m["index"], "start": m["start"], "end": m["end"], "count": m["count"],
                     "key": m["key"], "sha256": m["sha256"], "bytes": m["bytes"]}
                    for m in built["directory"]["shards"]
                ],
                "overlaySchema": OVERLAY_SCHEMA,
                "overlayKeyPattern": "overlays/{activeVersion}.json",
            },
            "objects": built["objects"],
            "answerContract": {
                "explicitYearApi": "unchanged; packages/YYYY/search.json path",
                "phaseOmittedYear": "unchanged; auto single available phase year (1999)",
                "fullOmittedYear": "read manifest -> directory -> needed shards -> optional activeVersion overlay; return real year/featureId; merge identical identity across years to latest real year",
                "publicFields": list(FIELDS),
                "geometry": False,
            },
        }
        manifest_raw = canonical_json_bytes(manifest_doc)
        manifest_sha_out = sha256_bytes(manifest_raw)
        (out_dir / "manifest.json").write_bytes(manifest_raw)

        # Readback all objects by pin (bounded local verification).
        for obj in built["objects"]:
            path = out_dir / obj["key"]
            raw = path.read_bytes()
            if len(raw) != obj["bytes"] or sha256_bytes(raw) != obj["sha256"]:
                raise ToolError("output_readback_mismatch", f"output object mismatch: {obj['key']}")
        reread = (out_dir / "manifest.json").read_bytes()
        if sha256_bytes(reread) != manifest_sha_out:
            raise ToolError("output_readback_mismatch", "manifest readback mismatch")

        receipt = {
            "schema": "ctamap.search-history-index-build-receipt.v1",
            "ok": True,
            "version": args.version,
            "pins": manifest_doc["pins"],
            "manifest": {"key": "manifest.json", "sha256": manifest_sha_out, "bytes": len(manifest_raw)},
            "directory": manifest_doc["layout"]["directory"],
            "counts": manifest_doc["counts"],
            "sourceRead": {
                "mode": "single_sequential_shallow_pass",
                "filesRead": len(YEARS),
                "bytesRead": stats["totalBytes"],
                "rowsRead": stats["totalRows"],
                "sourceRows": stats["totalSourceRows"],
                "sameYearDuplicateRowsCollapsed": stats["sameYearDuplicateRowsCollapsed"],
                "maxIdentityGroupsInMemory": stats["maxGroups"],
            },
            "objects": built["objects"],
            "elapsedSeconds": round(time.time() - t0, 3),
            "verification": {
                "buildOnly": True,
                "note": "query verification is performed separately by query_history_index.py / verify_real_index.py",
            },
        }
        receipt_raw = canonical_json_bytes(receipt)
        (out_dir / "build-receipt.json").write_bytes(receipt_raw)
        print(json.dumps({
            "ok": True,
            "manifestSha256": manifest_sha_out,
            "manifestBytes": len(manifest_raw),
            "counts": manifest_doc["counts"],
            "directoryBytes": manifest_doc["layout"]["directory"]["bytes"],
            "totalObjectBytes": sum(o["bytes"] for o in built["objects"]),
            "elapsedSeconds": receipt["elapsedSeconds"],
        }, ensure_ascii=False))
        return 0
    except ToolError as exc:
        print(json.dumps({"ok": False, "error": {"code": exc.code, "message": exc.message, "details": exc.details}},
                         ensure_ascii=False))
        return 2


if __name__ == "__main__":
    sys.exit(main())
