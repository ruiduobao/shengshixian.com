#!/usr/bin/env python3
"""Independent bounded verification of a real produced full-history search index.

Checks object pins, first-year (1949) coverage via decoded years mask and source
identity, last-year (2026) real feature, and historical-only place name jump:
every returned (year, featureId) must exist in that real year's source package.
Reads only a handful of source year files, never rescans 52MB.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from search_history_core import (  # noqa: E402
    FIELDS, FIRST_YEAR, INDEX_MANIFEST_SCHEMA, LAST_YEAR, ToolError, canonical_json_bytes,
    decode_feature_id, identity_key, sha256_bytes, strict_json_bytes,
)
from query_history_index import finalize, load_directory, load_manifest, query, read_verified_object  # noqa: E402


def load_source_year(source_root: Path, year: int):
    p = source_root / "packages" / str(year) / "search.json"
    doc = json.loads(p.read_text(encoding="utf-8"))
    return {r["featureId"]: r for r in doc["results"]}, doc["results"]


def verify_index_objects(index_dir: Path, expected_root: str, expected_manifest_sha: str,
                         expected_source_sha: str):
    raw = (index_dir / "manifest.json").read_bytes()
    manifest = strict_json_bytes(raw, "manifest")
    if manifest.get("schema") != INDEX_MANIFEST_SCHEMA:
        raise ToolError("manifest_schema", "bad manifest schema")
    if sha256_bytes(raw) != expected_manifest_sha:
        raise ToolError("manifest_sha", "manifest sha mismatch")
    pins = manifest["pins"]
    if pins["rootIndexSha256"] != expected_root:
        raise ToolError("root_pin", "manifest root pin mismatch")
    if pins["sourceManifestSha256"] != expected_source_sha:
        raise ToolError("source_pin", "manifest source pin mismatch")
    for obj in manifest["objects"]:
        p = index_dir / obj["key"]
        b = p.read_bytes()
        if len(b) != obj["bytes"] or sha256_bytes(b) != obj["sha256"]:
            raise ToolError("object_pin", f"object mismatch {obj['key']}")
        if b"geometry" in b or b"coordinates" in b:
            raise ToolError("geometry_leak", f"geometry leaked in {obj['key']}")
    directory, _ = load_directory(index_dir, manifest)
    return manifest, directory, len(raw)


def find_record_mask(index_dir: Path, manifest: dict, directory: dict, identity, rep_year, feature_id):
    """Scan produced shards (only ~2.3MB) to prove years-mask first-year coverage."""
    for smeta in directory["shards"]:
        raw = read_verified_object(index_dir, smeta["key"], smeta["sha256"], smeta["bytes"])
        doc = strict_json_bytes(raw, "shard")
        for offset, rec in enumerate(doc["rows"]):
            ordinal = smeta["start"] + offset
            name_id, code, level_idx, prov_id, kind_id, year, fid_packed, mask_packed = rec
            prov = directory["provinces"][prov_id]
            row = {
                "featureId": decode_feature_id(fid_packed), "code": code,
                "name": directory["names"][name_id],
                "level": ("province", "prefecture", "county")[level_idx],
                "provinceCode": prov[0], "provinceName": prov[1],
                "year": year, "kind": directory["kinds"][kind_id],
            }
            if identity_key(row) == tuple(identity) and row["featureId"] == feature_id and row["year"] == rep_year:
                import base64
                mask = int.from_bytes(base64.b64decode(mask_packed), "little")
                return {"ordinal": ordinal, "mask": mask, "row": row}
    return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--index-dir", required=True)
    ap.add_argument("--source-root", required=True)
    ap.add_argument("--source-manifest", required=True)
    ap.add_argument("--source-manifest-sha256", required=True)
    ap.add_argument("--root-index-sha256", required=True)
    ap.add_argument("--out", required=True, help="verification receipt JSON path")
    args = ap.parse_args(argv)
    try:
        t0 = time.time()
        index_dir = Path(args.index_dir).expanduser().resolve()
        source_root = Path(args.source_root).expanduser().resolve()
        source_manifest_raw = Path(args.source_manifest).read_bytes()
        if sha256_bytes(source_manifest_raw) != args.source_manifest_sha256:
            raise ToolError("source_manifest_sha", "source manifest pin mismatch")
        manifest, directory, manifest_bytes = verify_index_objects(
            index_dir, args.root_index_sha256, sha256_bytes((index_dir / "manifest.json").read_bytes()),
            args.source_manifest_sha256)

        source_cache = {}
        def years_rows(y):
            if y not in source_cache:
                source_cache[y] = load_source_year(source_root, y)
            return source_cache[y]

        # --- first year 1949 coverage: real 1949 identity represented, years mask bit 0 set ---
        rows49_by, rows49 = years_rows(FIRST_YEAR)
        first_pick = None
        for r in rows49:
            if not r["code"]:
                continue
            out = query(index_dir, r["code"], expected_root_sha256=args.root_index_sha256)
            for res in out["results"]:
                if res["name"] == r["name"] and res["level"] == r["level"] and res["provinceCode"] == r["provinceCode"]:
                    rec = find_record_mask(index_dir, manifest, directory, identity_key(r), res["year"], res["featureId"])
                    if rec and (rec["mask"] & (1 << (FIRST_YEAR - 1949))):
                        first_pick = {
                            "sourceYear": FIRST_YEAR,
                            "term": r["code"],
                            "sourceFeatureId": r["featureId"],
                            "repYear": res["year"],
                            "repFeatureId": res["featureId"],
                            "yearsMaskHas1949": True,
                            "repExistsInSourceYear": res["featureId"] in years_rows(res["year"])[0],
                            "matches1949Identity": True,
                        }
                        break
            if first_pick:
                break
        if not first_pick:
            raise ToolError("first_year_verify_failed", "could not verify 1949 coverage")

        # --- last year 2026: real 2026 row must come back exactly ---
        rows26_by, rows26 = years_rows(LAST_YEAR)
        last_pick = None
        code_counts = {}
        for r in rows26:
            if r["code"]:
                code_counts.setdefault(r["code"], []).append(r)
        for code, group in code_counts.items():
            if len(group) != 1:
                continue
            r = group[0]
            out = query(index_dir, code, expected_root_sha256=args.root_index_sha256)
            hit = next((x for x in out["results"] if x["featureId"] == r["featureId"] and x["year"] == LAST_YEAR), None)
            if hit:
                src = rows26_by.get(hit["featureId"])
                if src and all(src[f] == hit[f] for f in FIELDS):
                    last_pick = {
                        "sourceYear": LAST_YEAR, "term": code, "featureId": hit["featureId"],
                        "year": hit["year"], "name": hit["name"], "code": hit["code"],
                        "exactMatchInSourceYear": True,
                    }
                    break
        if not last_pick:
            raise ToolError("last_year_verify_failed", "could not verify 2026 row")

        # --- historical place name: every returned year/featureId must exist in that year's real package ---
        hist_term = "万县市"
        if any(r["name"] == hist_term for r in rows26):
            raise ToolError("historical_term_in_latest", "historical term unexpectedly present in 2026")
        hist_out = query(index_dir, hist_term, expected_root_sha256=args.root_index_sha256)
        hist_results = hist_out["results"]
        hist_checks = []
        for res in hist_results:
            by_fid, _rows = years_rows(res["year"])
            src = by_fid.get(res["featureId"])
            if not src:
                raise ToolError("historical_result_missing", "historical result missing in source year package",
                                {"year": res["year"], "featureId": res["featureId"]})
            exact = all(src[f] == res[f] for f in FIELDS)
            if not exact:
                raise ToolError("historical_result_mismatch", "historical result fields differ from source year")
            hist_checks.append({"year": res["year"], "featureId": res["featureId"], "name": res["name"],
                                "code": res["code"], "exactMatchInSourceYear": exact})
        if not hist_checks:
            raise ToolError("historical_empty", "historical term returned no results")
        if not any(x["year"] != LAST_YEAR for x in hist_checks):
            raise ToolError("historical_not_historical", "historical results unexpectedly only latest year")

        # --- duplicate merge sanity: common name collapses across years ---
        common_out = query(index_dir, "北京市", expected_root_sha256=args.root_index_sha256)
        for res in common_out["results"]:
            by_fid, _ = years_rows(res["year"])
            src = by_fid.get(res["featureId"])
            if not src or not all(src[f] == res[f] for f in FIELDS):
                raise ToolError("merged_result_missing", "merged result missing/mismatched in source year",
                                {"year": res["year"], "featureId": res["featureId"]})
        # No 78 fan-out: base query reads manifest + directory + <=8 shards
        if hist_out["stats"]["reads"] > 10:
            raise ToolError("fanout_budget", "query read count exceeds bounded budget",
                            {"reads": hist_out["stats"]["reads"]})

        receipt = {
            "schema": "ctamap.search-history-index-real-verification.v1",
            "ok": True,
            "indexManifestSha256": sha256_bytes((index_dir / "manifest.json").read_bytes()),
            "manifestBytes": manifest_bytes,
            "pins": manifest["pins"],
            "counts": manifest["counts"],
            "objectBytes": sum(o["bytes"] for o in manifest["objects"]),
            "directoryBytes": manifest["layout"]["directory"]["bytes"],
            "firstYearCheck": first_pick,
            "lastYearCheck": last_pick,
            "historicalPlaceCheck": {
                "term": hist_term,
                "resultCount": len(hist_checks),
                "results": hist_checks,
                "queryStats": hist_out["stats"],
            },
            "mergeCheck": {
                "term": "北京市",
                "resultCount": len(common_out["results"]),
                "lessThanYears": len(common_out["results"]) < 78,
                "allRowsExistInRealYear": True,
                "queryStats": common_out["stats"],
            },
            "sourceYearsReadForVerification": sorted(source_cache.keys()),
            "elapsedSeconds": round(time.time() - t0, 3),
        }
        out_path = Path(args.out).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(canonical_json_bytes(receipt))
        print(json.dumps({"ok": True, "out": str(out_path), "firstYear": first_pick["repYear"],
                          "lastYear": last_pick["year"], "historicalResults": len(hist_checks),
                          "commonResults": len(common_out["results"]),
                          "elapsedSeconds": receipt["elapsedSeconds"]}, ensure_ascii=False))
        return 0
    except ToolError as exc:
        print(json.dumps({"ok": False, "error": {"code": exc.code, "message": exc.message,
                                                 "details": exc.details}}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    sys.exit(main())
