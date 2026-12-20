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

HISTORY_KEY_PREFIX = "search-history/v1/"
OVERLAY_META_SCHEMA = "ctamap.search-history-overlay-meta.v1"
OVERLAY_META_FORMAT = "overlay-binding-v1"
UPDATE_VERSION_SCHEMA = "ctamap-native-feature-updates-v1"
UPDATE_MANIFEST_SCHEMA = "ctamap-native-feature-update-manifest-v1"
NATIVE_PATCH_SCHEMA = "ctamap-native-feature-patch-v1"
SHA64_RE = __import__("re").compile(r"^[0-9a-f]{64}$")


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


def normalize_changes(items):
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
    return changes


def load_changes(path: Path):
    raw = path.read_bytes()
    doc = json.loads(raw.decode("utf-8")) if raw else None
    if isinstance(doc, dict):
        items = doc.get("changes")
    elif isinstance(doc, list):
        items = doc
    else:
        raise ToolError("invalid_changes", "changes file must be a list or {changes:[...]}")
    return normalize_changes(items), raw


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


def overlay_content_sha256(doc: dict) -> str:
    """Canonical digest of overlay content excluding activeVersion (no cycle)."""
    body = {key: value for key, value in doc.items() if key != "activeVersion"}
    return sha256_bytes(canonical_json_bytes(body))


def _identity_dict(values):
    return {field: values[i] for i, field in enumerate(IDENTITY_FIELDS)}


def _read_json_file(path: Path, label: str):
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ToolError("read_failed", f"cannot read {label}: {path}") from exc
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ToolError("invalid_json", f"{label} is not valid UTF-8 JSON") from exc
    if not isinstance(doc, dict):
        raise ToolError("invalid_json", f"{label} top-level must be an object")
    return doc, raw


def _parse_parent_meta(meta: dict, *, parent_version: str, root_index_sha256: str,
                       source_manifest_sha256: str, history_version: str, base_version: str):
    if not isinstance(meta, dict) or meta.get("schema") != OVERLAY_META_SCHEMA:
        raise ToolError("parent_meta_schema", "parent overlay meta schema unsupported")
    if meta.get("activeVersion") != parent_version:
        raise ToolError("parent_meta_version_mismatch", "parent overlay meta activeVersion != version.parentVersion")
    for key, expected in (
        ("baseRootIndexSha256", root_index_sha256),
        ("sourceManifestSha256", source_manifest_sha256),
        ("version", history_version),
        ("baseVersion", base_version),
    ):
        if meta.get(key) != expected:
            raise ToolError("parent_meta_pin_mismatch", f"parent overlay meta {key} mismatch")
    raw_changes = meta.get("cumulativeChanges")
    if not isinstance(raw_changes, list):
        raise ToolError("parent_meta_invalid", "parent overlay meta cumulativeChanges missing")
    normalized = normalize_changes(raw_changes)
    state = {}
    for change in normalized:
        key = (change["year"], change["featureId"])
        if change["fields"] is None:
            state[key] = {"year": change["year"], "featureId": change["featureId"],
                          "op": "delete", "from": change["from"], "fields": None}
        elif change["from"] is None:
            state[key] = {"year": change["year"], "featureId": change["featureId"],
                          "op": "add", "from": None, "fields": change["fields"]}
        else:
            state[key] = {"year": change["year"], "featureId": change["featureId"],
                          "op": "update", "from": change["from"], "fields": change["fields"]}
    handled = set(state)
    handled_list = meta.get("handledTargets")
    if handled_list is not None:
        if not isinstance(handled_list, list):
            raise ToolError("parent_meta_invalid", "parent overlay meta handledTargets must be list")
        for item in handled_list:
            if not isinstance(item, dict) or type(item.get("year")) is not int or not isinstance(item.get("featureId"), str):
                raise ToolError("parent_meta_invalid", "parent overlay meta handledTargets item invalid")
            handled.add((item["year"], item["featureId"]))
    return state, handled


def build_overlay_for_package(package_dir: Path, version_sha: str, source_root: Path,
                              source_manifest: Path, source_manifest_sha256: str,
                              root_index_sha256: str, history_version: str,
                              base_version: str, base_manifest_sha256: str,
                              parent_meta: dict | None = None):
    """Build a cumulative base->activeVersion overlay from a normal update package.

    Reads the pinned 78-year thin search packages plus the package's cumulative
    manifests/patches (reused parent patches are represented by parent_meta's
    retained cumulativeChanges/handledTargets). No geometry is read.
    """
    if not isinstance(version_sha, str) or not SHA64_RE.fullmatch(version_sha):
        raise ToolError("invalid_version_sha", "version_sha must be 64 lowercase hex")
    package_dir = Path(package_dir).resolve()
    version_path = package_dir / "native-features" / "updates" / "versions" / f"{version_sha}.json"
    version, version_raw = _read_json_file(version_path, "update version")
    if sha256_bytes(version_raw) != version_sha:
        raise ToolError("version_sha_mismatch", "update version raw sha mismatch")
    if version.get("schema") != UPDATE_VERSION_SCHEMA:
        raise ToolError("version_schema", "update version schema unsupported")
    if version.get("baseVersion") != base_version:
        raise ToolError("version_base_mismatch", "update version baseVersion mismatch")
    parent_version = version.get("parentVersion")
    if parent_version is not None and (not isinstance(parent_version, str) or not SHA64_RE.fullmatch(parent_version)):
        raise ToolError("version_parent_invalid", "update version parentVersion invalid")
    scopes = version.get("scopes")
    if not isinstance(scopes, dict):
        raise ToolError("version_scopes_invalid", "update version scopes invalid")
    _raw, manifest_sha, manifest = load_and_verify_source_manifest(
        source_manifest, source_manifest_sha256, root_index_sha256)
    if manifest_sha != source_manifest_sha256:
        raise ToolError("source_manifest_sha_mismatch", "source manifest sha mismatch")

    parent_state = {}
    parent_handled = set()
    parent_meta_used = False
    if parent_meta is not None:
        if parent_version is None:
            raise ToolError("parent_meta_unexpected", "parent meta supplied for first version (parentVersion null)")
        parent_state, parent_handled = _parse_parent_meta(
            parent_meta, parent_version=parent_version, root_index_sha256=root_index_sha256,
            source_manifest_sha256=source_manifest_sha256, history_version=history_version,
            base_version=base_version)
        parent_meta_used = True

    state = {k: dict(v) for k, v in parent_state.items()}
    handled = set(parent_handled)
    new_targets = []
    seen_targets = set()
    missing_patch_targets = []
    for scope_key, scope_ref in scopes.items():
        if not isinstance(scope_key, str) or "/" not in scope_key:
            raise ToolError("version_scopes_invalid", "invalid scope key")
        year_text, level = scope_key.split("/", 1)
        if not year_text.isdigit() or len(year_text) != 4 or level not in ("province", "prefecture", "county"):
            raise ToolError("version_scopes_invalid", "unsupported scope key")
        year = int(year_text)
        if not isinstance(scope_ref, dict) or set(scope_ref.keys()) != {"key", "bytes", "sha256"}:
            raise ToolError("version_scopes_invalid", f"invalid scope ref for {scope_key}")
        key = scope_ref["key"]
        if not isinstance(key, str) or "\\" in key or key.startswith("/") or ".." in key.split("/"):
            raise ToolError("version_scopes_invalid", f"invalid manifest key for {scope_key}")
        manifest_path = package_dir / key
        manifest_doc, manifest_raw = _read_json_file(manifest_path, f"update manifest {scope_key}")
        if len(manifest_raw) != scope_ref["bytes"] or sha256_bytes(manifest_raw) != scope_ref["sha256"]:
            raise ToolError("manifest_pin_mismatch", f"manifest bytes/sha mismatch for {scope_key}")
        if manifest_doc.get("schema") != UPDATE_MANIFEST_SCHEMA:
            raise ToolError("manifest_schema", f"manifest schema unsupported for {scope_key}")
        if manifest_doc.get("year") != year or manifest_doc.get("level") != level:
            raise ToolError("manifest_scope_mismatch", f"manifest year/level mismatch for {scope_key}")
        base = manifest_doc.get("base")
        if not isinstance(base, dict):
            raise ToolError("manifest_base_invalid", f"manifest base missing for {scope_key}")
        if base.get("baseVersion") != base_version or base.get("rootIndexSha256") != root_index_sha256:
            raise ToolError("manifest_base_mismatch", f"manifest base pins mismatch for {scope_key}")
        if base.get("manifestSha256") != base_manifest_sha256:
            raise ToolError("manifest_base_mismatch", f"manifest base manifestSha256 mismatch for {scope_key}")
        patches = manifest_doc.get("patches")
        if not isinstance(patches, list):
            raise ToolError("manifest_patches_invalid", f"manifest patches missing for {scope_key}")
        for item in patches:
            if not isinstance(item, dict):
                raise ToolError("manifest_patches_invalid", f"manifest patch item invalid for {scope_key}")
            pkey = item.get("key")
            if not isinstance(pkey, str) or "\\" in pkey or pkey.startswith("/") or ".." in pkey.split("/"):
                raise ToolError("manifest_patches_invalid", f"invalid patch key for {scope_key}")
            patch_path = package_dir / pkey
            fid = item.get("featureId")
            if not isinstance(fid, str) or not fid:
                raise ToolError("manifest_patches_invalid", f"patch featureId missing for {scope_key}")
            target_key = (year, fid)
            if target_key in seen_targets:
                raise ToolError("duplicate_patch_target", f"duplicate patch target {year}/{fid}")
            seen_targets.add(target_key)
            if not patch_path.is_file():
                if parent_version is None:
                    raise ToolError("patch_file_missing", f"patch file missing in package: {pkey}")
                if target_key not in parent_handled:
                    raise ToolError("parent_patch_state_missing",
                                    f"reused patch target {year}/{fid} absent from parent overlay meta")
                missing_patch_targets.append({"year": year, "featureId": fid, "key": pkey})
                continue
            patch_doc, patch_raw = _read_json_file(patch_path, f"patch {pkey}")
            if len(patch_raw) != item.get("bytes") or sha256_bytes(patch_raw) != item.get("sha256"):
                raise ToolError("patch_pin_mismatch", f"patch bytes/sha mismatch: {pkey}")
            if patch_doc.get("schema") != NATIVE_PATCH_SCHEMA:
                raise ToolError("patch_schema", f"patch schema unsupported: {pkey}")
            if patch_doc.get("featureId") != fid or patch_doc.get("year") != year or patch_doc.get("level") != level:
                raise ToolError("patch_scope_mismatch", f"patch identity mismatch: {pkey}")
            to = patch_doc.get("to")
            fields = None
            if to is not None:
                if not isinstance(to, dict):
                    raise ToolError("patch_to_invalid", f"patch to invalid: {pkey}")
                feature = to.get("feature")
                if not isinstance(feature, dict) or not isinstance(feature.get("properties"), dict):
                    raise ToolError("patch_to_invalid", f"patch to.feature.properties missing: {pkey}")
                fields = validate_public_row(feature["properties"], year, f"patch {pkey} to.feature.properties")
                if fields["featureId"] != fid or fields["level"] != level:
                    raise ToolError("patch_to_invalid", f"patch to.feature identity mismatch: {pkey}")
            new_targets.append({"year": year, "level": level, "featureId": fid, "fields": fields})

    # Read only the prior-image search years touched by new local patches; no geometry.
    base_rows_by_year = {}
    for year in sorted({t["year"] for t in new_targets}):
        rows, _stats = load_year_file(source_root, manifest["years"][str(year)], year)
        base_rows_by_year[year] = {row["featureId"]: row for row in rows}

    for target in new_targets:
        year = target["year"]
        fid = target["featureId"]
        key = (year, fid)
        fields = target["fields"]
        base_row = base_rows_by_year[year].get(fid)
        if fields is None:
            prev = state.get(key)
            if prev is not None and prev.get("from") is None:
                state.pop(key, None)
            elif base_row is not None:
                state[key] = {"year": year, "featureId": fid, "op": "delete",
                              "from": tuple(base_row[k] for k in IDENTITY_FIELDS), "fields": None}
            else:
                state.pop(key, None)
        elif base_row is not None and all(fields[k] == base_row[k] for k in FIELDS):
            # Geometry-only / no public search delta relative to base: omit change.
            state.pop(key, None)
        elif base_row is not None:
            state[key] = {"year": year, "featureId": fid, "op": "update",
                          "from": tuple(base_row[k] for k in IDENTITY_FIELDS), "fields": fields}
        else:
            state[key] = {"year": year, "featureId": fid, "op": "add", "from": None, "fields": fields}
        handled.add(key)

    raw_changes = []
    for year, fid in sorted(state):
        item = state[(year, fid)]
        if item["op"] == "delete":
            raw_changes.append({"year": year, "featureId": fid, "op": "delete",
                                "from": _identity_dict(item["from"])})
        elif item["op"] == "add":
            raw_changes.append({"year": year, "featureId": fid, "op": "add", "fields": item["fields"]})
        else:
            raw_changes.append({"year": year, "featureId": fid, "op": "update",
                                "from": _identity_dict(item["from"]), "fields": item["fields"]})
    normalized = normalize_changes(raw_changes)
    changes_sha = sha256_bytes(canonical_json_bytes(raw_changes))
    pins = {
        "version": history_version,
        "sourceManifestSha256": manifest_sha,
        "rootIndexSha256": root_index_sha256,
        "baseVersion": base_version,
        "activeVersion": version_sha,
        "parentVersion": parent_version,
        "changesSha256": changes_sha,
    }
    if normalized:
        doc, stats = build_overlay(source_root, manifest, normalized, pins)
    else:
        # Explicit empty-equivalent projection for geometry-only/no-search deltas.
        doc = {
            "schema": OVERLAY_SCHEMA,
            "format": "reprojected-from-prior-image-v1",
            "version": pins["version"],
            "sourceManifestSha256": pins["sourceManifestSha256"],
            "baseRootIndexSha256": pins["rootIndexSha256"],
            "baseVersion": pins["baseVersion"],
            "activeVersion": pins["activeVersion"],
            "changesSha256": pins["changesSha256"],
            "suppressIdentities": [],
            "rows": [],
            "counts": {
                "changes": 0,
                "affectedIdentities": 0,
                "suppressedBaseIdentities": 0,
                "rows": 0,
            },
        }
        stats = {
            "filesRead": 0, "bytesRead": 0, "rowsRead": 0, "sourceRows": 0,
            "sameYearDuplicateRowsCollapsed": 0, "changesTargetsSeen": 0, "changesAddsSeen": 0,
        }
    doc_raw = canonical_json_bytes(doc)
    overlay_sha = sha256_bytes(doc_raw)
    meta_doc = {
        "schema": OVERLAY_META_SCHEMA,
        "format": OVERLAY_META_FORMAT,
        "version": history_version,
        "sourceManifestSha256": manifest_sha,
        "baseRootIndexSha256": root_index_sha256,
        "baseVersion": base_version,
        "activeVersion": version_sha,
        "parentVersion": parent_version,
        "overlayKey": f"{HISTORY_KEY_PREFIX}{root_index_sha256}/overlays/{version_sha}.json",
        "metaKey": f"{HISTORY_KEY_PREFIX}{root_index_sha256}/overlays/{version_sha}.meta.json",
        "overlayBytes": len(doc_raw),
        "overlayRawSha256": overlay_sha,
        "overlayContentSha256": overlay_content_sha256(doc),
        "changesSha256": changes_sha,
        "cumulativeChanges": raw_changes,
        "handledTargets": [{"year": y, "featureId": f} for y, f in sorted(handled)],
        "counts": doc["counts"],
        "parentMetaUsed": parent_meta_used,
        "parentMetaAbsentAssumedEmpty": parent_version is not None and not parent_meta_used,
        "missingReusedPatchTargets": missing_patch_targets,
    }
    meta_raw = canonical_json_bytes(meta_doc)
    manifest_doc = {
        "schema": OVERLAY_MANIFEST_SCHEMA,
        "overlaySha256": overlay_sha,
        "overlayBytes": len(doc_raw),
        "contentAddressedKey": f"objects/{overlay_sha}.json",
        "suggestedActiveKey": f"overlays/{version_sha}.json",
        "pins": {k: pins[k] for k in ("version", "sourceManifestSha256", "rootIndexSha256",
                                      "baseVersion", "activeVersion", "changesSha256")},
        "counts": doc["counts"],
        "overlay": {"key": "overlay.json", "sha256": overlay_sha, "bytes": len(doc_raw)},
        "overlayMeta": {"key": "overlay-meta.json", "sha256": sha256_bytes(meta_raw), "bytes": len(meta_raw)},
        "parentVersion": parent_version,
    }
    manifest_raw = canonical_json_bytes(manifest_doc)
    receipt = {
        "schema": "ctamap.search-history-overlay-build-receipt.v1",
        "ok": True,
        "mode": "update-package-cumulative",
        "overlayManifestSha256": sha256_bytes(manifest_raw),
        "overlay": manifest_doc["overlay"],
        "overlayMeta": manifest_doc["overlayMeta"],
        "pins": pins,
        "counts": doc["counts"],
        "sourceRead": {"mode": "sequential_prior_image_pass_plus_target_year_lookup", **stats},
        "modeStats": {
            "packagePatchFilesRead": len(new_targets),
            "reusedPatchTargets": len(missing_patch_targets),
            "parentMetaUsed": parent_meta_used,
            "parentMetaAbsentAssumedEmpty": parent_version is not None and not parent_meta_used,
            "cumulativeChanges": len(raw_changes),
        },
    }
    receipt_raw = canonical_json_bytes(receipt)
    return {
        "doc": doc, "overlayBytes": doc_raw, "overlaySha256": overlay_sha,
        "overlayContentSha256": meta_doc["overlayContentSha256"],
        "metaDoc": meta_doc, "metaBytes": meta_raw, "metaSha256": sha256_bytes(meta_raw),
        "overlayManifestDoc": manifest_doc, "overlayManifestBytes": manifest_raw,
        "overlayManifestSha256": sha256_bytes(manifest_raw),
        "buildReceipt": receipt, "buildReceiptBytes": receipt_raw,
        "pins": pins, "counts": doc["counts"], "stats": stats,
        "cumulativeChanges": raw_changes, "handledTargets": meta_doc["handledTargets"],
        "parentMetaUsed": parent_meta_used,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source-root", required=True)
    ap.add_argument("--source-manifest", required=True)
    ap.add_argument("--source-manifest-sha256", required=True)
    ap.add_argument("--root-index-sha256", required=True)
    ap.add_argument("--version", required=True)
    ap.add_argument("--base-version", required=True)
    ap.add_argument("--active-version", required=True)
    ap.add_argument("--changes", help="JSON list or {changes:[...]} from 126/upstream")
    ap.add_argument("--update-package-dir", help="normal update package directory (cumulative manifests/patches)")
    ap.add_argument("--version-sha", help="target active version raw SHA (with --update-package-dir)")
    ap.add_argument("--base-manifest-sha256", help="base native manifest sha256 (with --update-package-dir)")
    ap.add_argument("--parent-meta", help="retained parent overlay-meta.json (optional for first/base snapshot)")
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    try:
        source_root = Path(args.source_root).expanduser().resolve()
        manifest_path = Path(args.source_manifest).expanduser().resolve()
        out_dir = Path(args.out).expanduser().resolve()
        if out_dir.exists() and any(out_dir.iterdir()):
            raise ToolError("out_not_empty", "output directory must be new or empty")
        t0 = time.time()
        if bool(args.changes) == bool(args.update_package_dir):
            raise ToolError("args_invalid", "exactly one of --changes or --update-package-dir is required")
        if args.update_package_dir:
            if not args.version_sha or not args.base_manifest_sha256:
                raise ToolError("args_invalid", "--version-sha and --base-manifest-sha256 are required with --update-package-dir")
            if args.version_sha != args.active_version:
                raise ToolError("args_invalid", "--version-sha must equal --active-version")
            parent_meta = None
            if args.parent_meta:
                parent_meta, _pm_raw = _read_json_file(Path(args.parent_meta).expanduser().resolve(), "parent overlay meta")
            built = build_overlay_for_package(
                Path(args.update_package_dir), args.version_sha, source_root, manifest_path,
                args.source_manifest_sha256, args.root_index_sha256, args.version,
                args.base_version, args.base_manifest_sha256, parent_meta)
            doc = built["doc"]
            doc_raw = built["overlayBytes"]
            overlay_sha = built["overlaySha256"]
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "overlay.json").write_bytes(doc_raw)
            (out_dir / "objects").mkdir(exist_ok=True)
            (out_dir / "objects" / f"{overlay_sha}.json").write_bytes(doc_raw)
            (out_dir / "overlay-manifest.json").write_bytes(built["overlayManifestBytes"])
            (out_dir / "overlay-meta.json").write_bytes(built["metaBytes"])
            receipt = dict(built["buildReceipt"])
            receipt["elapsedSeconds"] = round(time.time() - t0, 3)
            (out_dir / "build-receipt.json").write_bytes(canonical_json_bytes(receipt))
            print(json.dumps({
                "ok": True,
                "mode": "update-package-cumulative",
                "overlaySha256": overlay_sha,
                "overlayBytes": len(doc_raw),
                "overlayManifestSha256": built["overlayManifestSha256"],
                "overlayMetaSha256": built["metaSha256"],
                "overlayContentSha256": built["overlayContentSha256"],
                "counts": doc["counts"],
                "countsRows": len(doc["rows"]),
                "cumulativeChanges": len(built["cumulativeChanges"]),
                "elapsedSeconds": receipt["elapsedSeconds"],
            }, ensure_ascii=False))
            return 0
        changes_path = Path(args.changes).expanduser().resolve()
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
