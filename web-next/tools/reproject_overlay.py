#!/usr/bin/env python3
"""Pre-generate an immutable search overlay by re-projecting the real prior image.

Given pinned 78-year base search packages and a same-version change set
(native update chain + reviewed attribute deltas from 126), this tool scans the
base packages once sequentially and emits a bounded overlay:

  suppressIdentities: base identity tuples whose merged row must be removed
  rows: complete effective representative public rows (latest real year per
        effective identity) computed from the real prior image + changes

This is how a deleted/changed representative year recovers the next real
year/featureId for an identity that still exists in other years: the value is
computed at production time from real prior-image rows, never by request-time
per-year fanout.

No network, no Git, no machine-path defaults, stdlib only.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from search_history_core import (
    FIELDS, IDENTITY_FIELDS, OVERLAY_MANIFEST_SCHEMA, OVERLAY_SCHEMA, ToolError,
    YEARS, canonical_json_bytes, identity_key, load_and_verify_source_manifest,
    load_year_file, sha256_bytes, sort_rep_records, utf16_sort_key, validate_public_row,
)


def validate_change(item, index: int):
    label = f"change[{index}]"
    if not isinstance(item, dict):
        raise ToolError("invalid_change", f"{label} must be an object")
    allowed = {"year", "featureId", "delete", "from", "fields", "op"}
    extra = set(item.keys()) - allowed
    if extra:
        raise ToolError("invalid_change", f"{label} has unexpected keys", {"keys": sorted(extra)})
    year = item.get("year")
    if type(year) is not int or year < 1949 or year > 2026:
        raise ToolError("invalid_change", f"{label} year invalid")
    fid = item.get("featureId")
    if not isinstance(fid, str) or not fid or len(fid) > 256:
        raise ToolError("invalid_change", f"{label} featureId invalid")
    delete = item.get("delete", False)
    if not isinstance(delete, bool):
        raise ToolError("invalid_change", f"{label} delete must be boolean")
    op = item.get("op")
    if op is not None and op not in ("add", "update", "delete"):
        raise ToolError("invalid_change", f"{label} op invalid")
    if op == "delete":
        if "delete" in item and delete is not True:
            raise ToolError("invalid_change", f"{label} op/delete conflict")
        delete = True
    if op == "add" and item.get("from") is not None:
        raise ToolError("invalid_change", f"{label} add must not have from")
    from_identity = item.get("from")
    if from_identity is not None:
        if not isinstance(from_identity, dict) or set(from_identity.keys()) != set(IDENTITY_FIELDS):
            raise ToolError("invalid_change", f"{label} from must have exact identity fields {list(IDENTITY_FIELDS)}")
        if not all(isinstance(from_identity[k], str) for k in IDENTITY_FIELDS):
            raise ToolError("invalid_change", f"{label} from fields must be strings")
    fields = item.get("fields")
    if delete:
        if fields is not None:
            raise ToolError("invalid_change", f"{label} delete must not carry fields")
        if op == "add":
            raise ToolError("invalid_change", f"{label} add cannot be delete")
        if from_identity is None:
            raise ToolError("invalid_change", f"{label} delete requires from identity")
        return {"year": year, "featureId": fid, "delete": True,
                "from": tuple(from_identity[k] for k in IDENTITY_FIELDS), "fields": None,
                "isAdd": False}
    if fields is None:
        raise ToolError("invalid_change", f"{label} upsert requires complete fields")
    row = validate_public_row(fields, year, f"{label}.fields")
    if row["featureId"] != fid:
        raise ToolError("invalid_change", f"{label} fields.featureId mismatch")
    if op == "add" or from_identity is None:
        return {"year": year, "featureId": fid, "delete": False, "from": None,
                "fields": row, "isAdd": True}
    return {"year": year, "featureId": fid, "delete": False,
            "from": tuple(from_identity[k] for k in IDENTITY_FIELDS), "fields": row,
            "isAdd": False}


def load_changes(path: Path):
    raw = path.read_bytes()
    doc = json.loads(raw.decode("utf-8")) if raw else None
    if isinstance(doc, dict):
        items = doc.get("changes")
    elif isinstance(doc, list):
        items = doc
    else:
        raise ToolError("invalid_changes", "changes file must be a list or {changes:[...]}")
    if not isinstance(items, list):
        raise ToolError("invalid_changes", "changes list missing")
    changes = []
    seen = set()
    for idx, item in enumerate(items):
        change = validate_change(item, idx)
        pair = (change["year"], change["featureId"])
        if pair in seen:
            raise ToolError("duplicate_change_target", "duplicate (year, featureId) change",
                            {"year": pair[0], "featureId": pair[1]})
        seen.add(pair)
        changes.append(change)
    return changes, raw


def add_effective_row(groups, row, year):
    key = identity_key(row)
    bit = 1 << (year - 1949)
    group = groups.get(key)
    if group is None:
        groups[key] = {"mask": bit, "latest": year, "first": year, "reps": [row]}
        return
    group["mask"] |= bit
    if year > group["latest"]:
        group["latest"] = year
        group["reps"] = [row]
    elif year == group["latest"]:
        if all(rep["featureId"] != row["featureId"] for rep in group["reps"]):
            group["reps"].append(row)
    if year < group["first"]:
        group["first"] = year


def build_overlay(source_root: Path, manifest: dict, changes, pins: dict):
    by_year = {}
    for change in changes:
        by_year.setdefault(change["year"], {})[change["featureId"]] = change
    affected = set()
    for change in changes:
        if change["from"] is not None:
            affected.add(change["from"])
        if change["fields"] is not None:
            affected.add(identity_key(change["fields"]))
    groups = {}
    base_identity_keys = set()
    total_bytes = 0
    total_rows = 0
    total_source_rows = 0
    collapsed = 0
    targets_seen = set()
    add_seen = set()
    for year in YEARS:
        entry = manifest["years"][str(year)]
        rows, stats = load_year_file(source_root, entry, year)
        total_bytes += stats["bytes"]
        total_rows += stats["rows"]
        total_source_rows += stats["sourceRows"]
        collapsed += stats["duplicateRowsCollapsed"]
        year_changes = by_year.get(year, {})
        base_by_fid = {row["featureId"]: row for row in rows}
        # Validate every change for this year against the real prior image.
        for fid, change in year_changes.items():
            if fid in base_by_fid:
                base_row = base_by_fid[fid]
                if change["isAdd"]:
                    raise ToolError("add_feature_id_conflict",
                                    "add change targets an existing prior-image featureId",
                                    {"year": year, "featureId": fid})
                if change["from"] is not None:
                    if identity_key(base_row) != change["from"]:
                        raise ToolError("change_from_mismatch",
                                        "change.from identity does not match prior-image row",
                                        {"year": year, "featureId": fid})
                targets_seen.add((year, fid))
                base_identity_keys.add(identity_key(base_row))
            else:
                if not change["isAdd"]:
                    raise ToolError("change_target_missing",
                                    "change targets a featureId absent from prior image",
                                    {"year": year, "featureId": fid})
                add_seen.add((year, fid))
        # Apply effective rows for affected identities only.
        for base_row in rows:
            fid = base_row["featureId"]
            change = year_changes.get(fid)
            if change is not None:
                if change["delete"]:
                    continue
                effective = change["fields"]
            else:
                effective = base_row
            if identity_key(effective) in affected:
                add_effective_row(groups, effective, year)
        for fid, change in year_changes.items():
            if change["isAdd"]:
                add_effective_row(groups, change["fields"], year)
    # Suppression is needed only for base identities that exist in the prior image.
    suppress = sorted((key for key in base_identity_keys), key=lambda k: tuple(utf16_sort_key(x) for x in k))
    records = sort_rep_records(groups)
    overlay_rows = [{field: rec["row"][field] for field in FIELDS} for rec in records]
    doc = {
        "schema": OVERLAY_SCHEMA,
        "format": "reprojected-from-prior-image-v1",
        "version": pins["version"],
        "sourceManifestSha256": pins["sourceManifestSha256"],
        "baseRootIndexSha256": pins["rootIndexSha256"],
        "baseVersion": pins["baseVersion"],
        "activeVersion": pins["activeVersion"],
        "changesSha256": pins["changesSha256"],
        "suppressIdentities": [list(key) for key in suppress],
        "rows": overlay_rows,
        "counts": {
            "changes": len(changes),
            "affectedIdentities": len(affected),
            "suppressedBaseIdentities": len(suppress),
            "rows": len(overlay_rows),
        },
    }
    stats = {
        "filesRead": len(YEARS),
        "bytesRead": total_bytes,
        "rowsRead": total_rows,
        "sourceRows": total_source_rows,
        "sameYearDuplicateRowsCollapsed": collapsed,
        "changesTargetsSeen": len(targets_seen),
        "changesAddsSeen": len(add_seen),
    }
    return doc, stats


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source-root", required=True)
    ap.add_argument("--source-manifest", required=True)
    ap.add_argument("--source-manifest-sha256", required=True)
    ap.add_argument("--root-index-sha256", required=True)
    ap.add_argument("--version", required=True)
    ap.add_argument("--base-version", required=True)
    ap.add_argument("--active-version", required=True)
    ap.add_argument("--changes", required=True, help="JSON list or {changes:[...]} from 126/upstream")
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    try:
        source_root = Path(args.source_root).expanduser().resolve()
        manifest_path = Path(args.source_manifest).expanduser().resolve()
        changes_path = Path(args.changes).expanduser().resolve()
        out_dir = Path(args.out).expanduser().resolve()
        if out_dir.exists() and any(out_dir.iterdir()):
            raise ToolError("out_not_empty", "output directory must be new or empty")
        t0 = time.time()
        _raw, manifest_sha, manifest = load_and_verify_source_manifest(
            manifest_path, args.source_manifest_sha256, args.root_index_sha256)
        changes, changes_raw = load_changes(changes_path)
        pins = {
            "version": args.version,
            "sourceManifestSha256": manifest_sha,
            "rootIndexSha256": args.root_index_sha256,
            "baseVersion": args.base_version,
            "activeVersion": args.active_version,
            "changesSha256": sha256_bytes(changes_raw),
        }
        doc, stats = build_overlay(source_root, manifest, changes, pins)
        doc_raw = canonical_json_bytes(doc)
        overlay_sha = sha256_bytes(doc_raw)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "overlay.json").write_bytes(doc_raw)
        content_key = f"objects/{overlay_sha}.json"
        (out_dir / "objects").mkdir(exist_ok=True)
        (out_dir / "objects" / f"{overlay_sha}.json").write_bytes(doc_raw)
        manifest_doc = {
            "schema": OVERLAY_MANIFEST_SCHEMA,
            "overlaySha256": overlay_sha,
            "overlayBytes": len(doc_raw),
            "contentAddressedKey": content_key,
            "suggestedActiveKey": f"overlays/{args.active_version}.json",
            "pins": pins,
            "counts": doc["counts"],
            "overlay": {"key": "overlay.json", "sha256": overlay_sha, "bytes": len(doc_raw)},
        }
        manifest_raw = canonical_json_bytes(manifest_doc)
        (out_dir / "overlay-manifest.json").write_bytes(manifest_raw)
        receipt = {
            "schema": "ctamap.search-history-overlay-build-receipt.v1",
            "ok": True,
            "overlayManifestSha256": sha256_bytes(manifest_raw),
            "overlay": manifest_doc["overlay"],
            "pins": pins,
            "counts": doc["counts"],
            "sourceRead": {"mode": "single_sequential_prior_image_pass", **stats},
            "elapsedSeconds": round(time.time() - t0, 3),
        }
        (out_dir / "build-receipt.json").write_bytes(canonical_json_bytes(receipt))
        print(json.dumps({
            "ok": True,
            "overlaySha256": overlay_sha,
            "overlayBytes": len(doc_raw),
            "overlayManifestSha256": receipt["overlayManifestSha256"],
            "counts": doc["counts"],
            "countsRows": len(doc["rows"]),
            "elapsedSeconds": receipt["elapsedSeconds"],
        }, ensure_ascii=False))
        return 0
    except ToolError as exc:
        print(json.dumps({"ok": False, "error": {"code": exc.code, "message": exc.message,
                                                 "details": exc.details}}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    sys.exit(main())
