#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Portable generic single-copy transaction entry candidate.

Reuses the verified c3/2012 runner patterns (copy_stream_with_sha,
full_table_compare, build_guard_where, canonical_digest) in one generic
year-bundle implementation. No local absolute paths and no hardcoded real fids.

A year bundle contains one or more non-overlapping rules; one source copy and
one SQLite transaction apply all targets in that year. Every target pins its
full non-geometry preimage and full non-geometry postimage, plus explicit field
edits (including JSON-subfield edits with full-JSON-object protection).

Caller boundary: this tool is only for a controlled local scheduler that itself
generates receipts and independently keeps trusted raw SHA pins outside the
target output directory. It is not a web/user receipt-upload interface;
accepting an arbitrary caller-supplied receipt file and SHA pin is not
authentication.
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import os
import shutil
import sqlite3
import stat
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

SCHEMA_BUNDLE = "ctamap.generic-single-copy.year-bundle.v1"
SCHEMA_PREFLIGHT = "ctamap.generic-single-copy.preflight.v1"
SCHEMA_INSPECT = "ctamap.generic-single-copy.inspect.v1"
SCHEMA_APPLY = "ctamap.generic-single-copy.apply-receipt.v1"
SCHEMA_FAILURE = "ctamap.generic-single-copy.failure-receipt.v1"
SCHEMA_REVERIFY = "ctamap.generic-single-copy.reverify-receipt.v1"
SCHEMA_ROLLBACK = "ctamap.generic-single-copy.rollback-receipt.v1"


class EntryError(RuntimeError):
    def __init__(self, code: str, message: str, detail: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


# ---------------- reused c3/2012 single-copy primitives ----------------

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def copy_stream_with_sha(src: Path, dst: Path) -> tuple[str, int]:
    """Reused from verified c3/2012 single-copy runner; exclusive create, fsync."""
    h = hashlib.sha256()
    total = 0
    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as fin, dst.open("xb") as fout:
        while True:
            chunk = fin.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            fout.write(chunk)
            total += len(chunk)
        fout.flush()
        os.fsync(fout.fileno())
    return h.hexdigest(), total


def same_value(a, b) -> bool:
    if isinstance(a, memoryview) or isinstance(b, memoryview):
        return bytes(a) == bytes(b)
    if isinstance(a, (bytes, bytearray)) or isinstance(b, (bytes, bytearray)):
        return bytes(a) == bytes(b)
    return type(a) is type(b) and a == b


def connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect("file:" + Path(path).resolve().as_posix() + "?mode=ro&immutable=1", uri=True)


def table_names(con: sqlite3.Connection) -> set[str]:
    return {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )}


def table_columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]


def non_geom_columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [c for c in table_columns(con, table) if c.lower() != "geom"]


def canonical_digest(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def build_guard_where(cols: list[str], row_values: dict[str, Any]) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    for c in cols:
        v = row_values[c]
        if v is None:
            clauses.append(f'"{c}" IS NULL')
        else:
            clauses.append(f'"{c}"=?')
            params.append(v)
    return " AND ".join(clauses), params


# ---------------- portable path / work-root / output-name guards ----------------

FORBIDDEN_PATH_FRAGMENTS = (
    "ctamap_1949_2026_r1", "ctamap_1949_2026_r1_gpkg", "r1_gpkg",
    "full-1949-2026-macau-composed-v1", "release-", "frozen", "enabled", "git-work",
)
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *{f"COM{i}" for i in range(1, 10)},
    *{f"LPT{i}" for i in range(1, 10)},
}


def check_path_policy(path: Path, label: str) -> None:
    s = Path(path).as_posix().lower()
    for frag in FORBIDDEN_PATH_FRAGMENTS:
        if frag in s:
            raise EntryError("forbidden_output", f"{label} contains forbidden path fragment {frag!r}: {path}")


def validate_absolute_path_text(path_value: Any, label: str) -> Path:
    """Validate explicit absolute path semantics without falling back to cwd/current drive."""
    if not isinstance(path_value, (str, os.PathLike)):
        raise EntryError("path_type", f"{label} must be a path string")
    s = os.fspath(path_value)
    if not s or "\x00" in s:
        raise EntryError("path_empty", f"{label} empty or contains NUL")
    parts = Path(s).parts
    if ".." in parts:
        raise EntryError("path_parent_traversal", f"{label} must not contain '..': {s!r}")
    if os.name == "nt":
        drive, rest = os.path.splitdrive(s)
        if drive and (not rest or rest[0] not in "\\/"):
            raise EntryError("drive_relative_path", f"{label} is drive-relative without root separator: {s!r}")
        if not drive or not rest or rest[0] not in "\\/":
            raise EntryError("path_must_be_absolute", f"{label} must be a rooted absolute path: {s!r}")
        drive_root = drive + os.sep
        if not os.path.exists(drive_root):
            raise EntryError("drive_missing", f"{label} drive is unavailable: {drive}")
    else:
        if not os.path.isabs(s):
            raise EntryError("path_must_be_absolute", f"{label} must be absolute: {s!r}")
    return Path(s)


def validate_safe_filename(name: Any, label: str = "output-name") -> str:
    if not isinstance(name, str) or not name:
        raise EntryError("output_name_bad", f"{label} must be a non-empty string")
    if name in (".", "..") or name != name.strip() or name.endswith("."):
        raise EntryError("output_name_bad", f"{label} is not a single safe filename: {name!r}")
    if name.endswith(" ") or any(ch in name for ch in ("/", "\\", ":", "\x00")):
        raise EntryError("output_name_bad", f"{label} must be one safe filename: {name!r}")
    if any(ord(ch) < 32 for ch in name) or len(name) > 255:
        raise EntryError("output_name_bad", f"{label} contains control char or is too long: {name!r}")
    if os.path.basename(name) != name or Path(name).name != name:
        raise EntryError("output_name_bad", f"{label} must not contain path components: {name!r}")
    if os.name == "nt":
        from pathlib import PureWindowsPath
        if PureWindowsPath(name).name != name or PureWindowsPath(name).drive:
            raise EntryError("output_name_bad", f"{label} must be a Windows single filename: {name!r}")
    if name.split(".", 1)[0].upper() in WINDOWS_RESERVED_NAMES:
        raise EntryError("output_name_reserved", f"{label} uses reserved device name: {name!r}")
    return name


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise EntryError("lstat_failed", f"lstat failed for {path}: {type(exc).__name__}") from exc
    if stat.S_ISLNK(st.st_mode):
        return True
    if os.name == "nt" and (getattr(st, "st_file_attributes", 0) & 0x400):
        return True
    return False


def _ensure_within(child: Path, root: Path, label: str) -> Path:
    try:
        return child.relative_to(root)
    except ValueError as exc:
        raise EntryError("path_outside_work_root", f"{label} {child} is outside work-root {root}") from exc


def _check_chain_no_reparse(root: Path, path: Path) -> None:
    if _is_reparse_or_symlink(root):
        raise EntryError("work_root_reparse_rejected", f"work-root is symlink/reparse: {root}")
    cur = root
    rel = path.relative_to(root) if path != root else Path()
    for part in rel.parts:
        cur = cur / part
        if _is_reparse_or_symlink(cur):
            raise EntryError("reparse_path_rejected", f"symlink/reparse component rejected: {cur}")


def resolve_work_root(work_root_path: Any) -> Path:
    p = validate_absolute_path_text(work_root_path, "work-root")
    if not os.path.lexists(p):
        raise EntryError("work_root_missing", f"work-root does not exist: {p}")
    if _is_reparse_or_symlink(p):
        raise EntryError("work_root_reparse_rejected", f"work-root is symlink/reparse: {p}")
    if not p.is_dir():
        raise EntryError("work_root_not_dir", f"work-root is not a directory: {p}")
    rp = p.resolve(strict=True)
    check_path_policy(rp, "work-root")
    stat_object_identity(rp, "work-root", "dir")
    return rp


def prepare_new_output(work_root_path: Any, output_dir_path: Any, bundle: dict[str, Any],
                       output_name: str | None) -> tuple[Path, Path, Path, str]:
    root = resolve_work_root(work_root_path)
    out_raw = validate_absolute_path_text(output_dir_path, "output-dir")
    parent_raw = out_raw.parent
    if not os.path.lexists(parent_raw):
        raise EntryError("output_parent_missing", f"output parent does not exist: {parent_raw}")
    if _is_reparse_or_symlink(parent_raw):
        raise EntryError("output_parent_reparse_rejected", f"output parent is symlink/reparse: {parent_raw}")
    if not parent_raw.is_dir():
        raise EntryError("output_parent_not_dir", f"output parent is not a directory: {parent_raw}")
    parent_res = parent_raw.resolve(strict=True)
    _ensure_within(parent_res, root, "output-parent")
    _check_chain_no_reparse(root, parent_res)
    validate_safe_filename(out_raw.name, "output-dir-name")
    if os.path.lexists(out_raw):
        raise EntryError("output_exists", f"output dir already exists: {out_raw}")
    out_res = parent_res / out_raw.name
    _ensure_within(out_res, root, "output-dir")
    if out_res == root:
        raise EntryError("output_equals_work_root", "output dir must be a new child/descendant of work-root")
    check_path_policy(out_res, "output-dir")
    name = output_name or bundle.get("output_target_name") or f"T{bundle['year']}.gpkg"
    validate_safe_filename(name, "output-name")
    target = out_res / name
    _ensure_within(target, root, "output-target")
    check_path_policy(target, "output-target")
    return root, out_res, target, name


def prepare_existing_output(work_root_path: Any, output_dir_path: Any, bundle: dict[str, Any],
                            output_name: str | None) -> tuple[Path, Path, Path, str]:
    root = resolve_work_root(work_root_path)
    out_raw = validate_absolute_path_text(output_dir_path, "output-dir")
    if not os.path.lexists(out_raw):
        raise EntryError("output_dir_missing", f"existing output dir required: {out_raw}")
    if _is_reparse_or_symlink(out_raw):
        raise EntryError("output_dir_reparse_rejected", f"output dir is symlink/reparse: {out_raw}")
    if not out_raw.is_dir():
        raise EntryError("output_dir_not_dir", f"output dir is not a directory: {out_raw}")
    out = out_raw.resolve(strict=True)
    _ensure_within(out, root, "output-dir")
    if out == root:
        raise EntryError("output_equals_work_root", "output dir must not equal work-root")
    _check_chain_no_reparse(root, out)
    check_path_policy(out, "output-dir")
    name = output_name or bundle.get("output_target_name") or f"T{bundle['year']}.gpkg"
    validate_safe_filename(name, "output-name")
    target = out / name
    if not os.path.lexists(target):
        raise EntryError("existing_output_missing", f"existing output object missing: {target}")
    if _is_reparse_or_symlink(target):
        raise EntryError("output_reparse_rejected", f"output object is symlink/reparse: {target}")
    if not target.is_file():
        raise EntryError("existing_output_not_file", f"existing output object is not a regular file: {target}")
    target_res = target.resolve(strict=True)
    if target_res.parent != out:
        raise EntryError("output_path_escaped", f"resolved output path left output dir: {target_res}")
    _ensure_within(target_res, root, "output-target")
    check_path_policy(target_res, "output-target")
    st = os.stat(target_res)
    if st.st_nlink != 1:
        raise EntryError("shared_hardlink_rejected", f"output object link count {st.st_nlink} != 1: {target_res}")
    stat_object_identity(root, "work-root", "dir")
    stat_object_identity(out, "output-dir", "dir")
    stat_object_identity(target_res, "output-file", "file", require_single_link=True)
    return root, out, target_res, name


def mkdir_exclusive_bounded(out_dir: Path, root: Path) -> Path:
    """Create exactly one new output directory; on failure give bounded error and no side writes."""
    try:
        out_dir.mkdir(exist_ok=False)
    except FileExistsError as exc:
        raise EntryError("output_exists", f"output dir already exists: {out_dir}") from exc
    except OSError as exc:
        raise EntryError(
            "mkdir_failed",
            f"exclusive output mkdir failed: {type(exc).__name__} errno={getattr(exc, 'errno', None)}",
        ) from exc
    created = out_dir.resolve(strict=True)
    _ensure_within(created, root, "output-dir")
    if created != out_dir:
        raise EntryError("mkdir_resolved_changed", f"created output dir resolved unexpectedly: {created}")
    _check_chain_no_reparse(root, created)
    stat_object_identity(created, "output-dir", "dir")
    return created


def stat_object_identity(path: Any, label: str, kind: str = "file",
                         require_single_link: bool = False) -> dict[str, Any]:
    """Reliable local object identity from os.stat st_dev (volume/device) + st_ino (file ID)."""
    p = Path(path)
    try:
        st = os.stat(p)
    except OSError as exc:
        raise EntryError("object_identity_unavailable", f"{label} stat unavailable: {type(exc).__name__}") from exc
    dev = getattr(st, "st_dev", None)
    ino = getattr(st, "st_ino", None)
    if not isinstance(dev, int) or not isinstance(ino, int) or dev == 0 or ino == 0:
        raise EntryError("object_identity_unavailable", f"{label} st_dev/st_ino unavailable; fail closed")
    if kind == "file" and not stat.S_ISREG(st.st_mode):
        raise EntryError("object_identity_unavailable", f"{label} is not a regular file")
    if kind == "dir" and not stat.S_ISDIR(st.st_mode):
        raise EntryError("object_identity_unavailable", f"{label} is not a directory")
    nlink = int(getattr(st, "st_nlink", 0))
    if require_single_link and nlink != 1:
        raise EntryError("shared_hardlink_rejected", f"{label} link count {nlink} != 1")
    return {
        "path": p.as_posix(),
        "st_dev": int(dev),
        "st_ino": int(ino),
        "st_nlink": nlink,
        "st_size": int(st.st_size),
    }


def object_identity_dict(work_root: Path, output_dir: Path, target: Path) -> dict[str, Any]:
    return {
        "scheme": "os.stat.st_dev+st_ino",
        "work_root": stat_object_identity(work_root, "work-root", "dir"),
        "output_dir": stat_object_identity(output_dir, "output-dir", "dir"),
        "output_file": stat_object_identity(target, "output-file", "file", require_single_link=True),
    }


def output_binding_dict(work_root: Path, output_dir: Path, target: Path, raw_sha: str, raw_bytes: int) -> dict[str, Any]:
    return {
        "work_root": work_root.as_posix(),
        "output_dir": output_dir.as_posix(),
        "output_path": target.as_posix(),
        "output_name": target.name,
        "output_bytes": raw_bytes,
        "output_sha256": raw_sha,
        "object_identity": object_identity_dict(work_root, output_dir, target),
    }


def _norm_path(p: Any) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def _path_within(child: Any, parent: Any) -> bool:
    c, p = _norm_path(child), _norm_path(parent)
    try:
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def _compare_identity(expected: Any, actual: dict[str, Any], label: str) -> None:
    if not isinstance(expected, dict):
        raise EntryError("object_identity_unavailable", f"missing recorded identity for {label}")
    if "st_dev" not in expected or "st_ino" not in expected:
        raise EntryError("object_identity_unavailable", f"incomplete recorded identity for {label}")
    if expected.get("st_dev") != actual.get("st_dev") or expected.get("st_ino") != actual.get("st_ino"):
        raise EntryError(
            "object_identity_mismatch",
            f"{label} identity changed: dev/ino {expected.get('st_dev')}/{expected.get('st_ino')} "
            f"!= {actual.get('st_dev')}/{actual.get('st_ino')}",
        )


def verify_live_object(root: Path, out: Path, target: Path, binding: dict[str, Any],
                       expected_sha: str, expected_bytes: int, label: str) -> dict[str, Any]:
    """Re-verify same object identity, current path and raw bytes immediately before a write."""
    if not isinstance(binding, dict):
        raise EntryError("object_identity_unavailable", f"{label} binding missing")
    if not _validate_binding_fields(binding, root, out, target, expected_sha, expected_bytes):
        raise EntryError("authorized_receipt_binding_mismatch", f"{label} binding path/pin mismatch")
    if _is_reparse_or_symlink(target) or not target.is_file():
        raise EntryError("object_identity_mismatch", f"{label} output object missing/symlink/reparse")
    target_res = target.resolve(strict=True)
    if not _path_within(target_res, out) or _norm_path(target_res.parent) != _norm_path(out):
        raise EntryError("object_identity_mismatch", f"{label} current output path escaped output dir")
    if _norm_path(target_res) != _norm_path(binding.get("output_path")):
        raise EntryError("object_identity_mismatch", f"{label} current resolved path != bound path")
    cur_identity = stat_object_identity(target_res, "output-file", "file", require_single_link=True)
    objid = binding.get("object_identity")
    if not isinstance(objid, dict):
        raise EntryError("object_identity_unavailable", f"{label} binding missing object_identity")
    _compare_identity(objid.get("work_root"), stat_object_identity(root, "work-root", "dir"), "work_root")
    _compare_identity(objid.get("output_dir"), stat_object_identity(out, "output-dir", "dir"), "output_dir")
    _compare_identity(objid.get("output_file"), cur_identity, "output_file")
    cur_bytes = int(target_res.stat().st_size)
    if cur_bytes != int(expected_bytes) or int(objid.get("output_file", {}).get("st_size", -1)) != cur_bytes:
        raise EntryError("object_raw_pin_mismatch", f"{label} raw bytes changed")
    cur_sha = sha256_file(target_res)
    if cur_sha != expected_sha:
        raise EntryError("object_raw_pin_mismatch", f"{label} raw sha changed")
    return {"identity": cur_identity, "sha256": cur_sha, "bytes": cur_bytes,
            "current_path": target_res.as_posix(), "checked": True}


def resolve_trusted_receipt_path(path_value: Any, out: Path, label: str) -> Path:
    """Trusted receipt must be supplied from outside the writable target output directory."""
    p = validate_absolute_path_text(path_value, label)
    if not os.path.lexists(p):
        raise EntryError("trusted_receipt_missing", f"{label} missing: {p}")
    if _is_reparse_or_symlink(p):
        raise EntryError("trusted_receipt_reparse_rejected", f"{label} is symlink/reparse: {p}")
    if not p.is_file():
        raise EntryError("trusted_receipt_not_file", f"{label} is not a regular file: {p}")
    rp = p.resolve(strict=True)
    if _path_within(rp, out):
        raise EntryError("trusted_receipt_inside_target_dir", f"{label} must be outside target output dir {out}")
    if os.stat(rp).st_nlink != 1:
        raise EntryError("trusted_receipt_hardlink_rejected", f"{label} is shared/hardlinked")
    return rp


# ---------------- JSON full-image / subfield guards ----------------

MISSING = object()


def json_get(obj: Any, path: list[Any]) -> Any:
    cur = obj
    for part in path:
        if isinstance(cur, dict) and isinstance(part, str) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and isinstance(part, int) and 0 <= part < len(cur):
            cur = cur[part]
        else:
            return MISSING
    return cur


def json_diff_paths(old: Any, new: Any, prefix: tuple[Any, ...] = ()) -> list[tuple[tuple[Any, ...], Any, Any]]:
    """Strict recursive diff; structural changes (keys/list length) reject."""
    if isinstance(old, dict) and isinstance(new, dict):
        if set(old) != set(new):
            raise EntryError("json_keys_changed", f"JSON keys changed at {prefix}: {sorted(set(old) ^ set(new))}")
        diffs: list[tuple[tuple[Any, ...], Any, Any]] = []
        for k in sorted(old, key=str):
            diffs.extend(json_diff_paths(old[k], new[k], prefix + (k,)))
        return diffs
    if isinstance(old, list) and isinstance(new, list):
        if len(old) != len(new):
            raise EntryError("json_list_length_changed", f"JSON list length changed at {prefix}")
        diffs = []
        for i, (a, b) in enumerate(zip(old, new)):
            diffs.extend(json_diff_paths(a, b, prefix + (i,)))
        return diffs
    if type(old) is not type(new) or old != new:
        return [(prefix, old, new)]
    return []


def parse_json_object_text(text: Any, column: str) -> dict[str, Any]:
    if not isinstance(text, str):
        raise EntryError("json_not_string", f"{column} must be a JSON string")
    try:
        obj = json.loads(text)
    except Exception as exc:
        raise EntryError("json_invalid", f"{column} invalid JSON: {exc}") from exc
    if not isinstance(obj, dict):
        raise EntryError("json_root_not_object", f"{column} JSON root must be object")
    return obj


def validate_json_column_edits(column: str, pre_text: Any, post_text: Any, edits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Full-object protection for JSON-column subfield edits.

    Never compares the whole JSON column text against a candidate token. Parses
    pre/post full objects, requires structural equality everywhere except the
    explicitly declared json_path edits, and verifies old/new leaf values.
    """
    pre_obj = parse_json_object_text(pre_text, column)
    post_obj = parse_json_object_text(post_text, column)
    diffs = json_diff_paths(pre_obj, post_obj)
    diff_map = {tuple(d[0]): (d[1], d[2]) for d in diffs}
    declared: dict[tuple[Any, ...], tuple[Any, Any]] = {}
    for e in edits:
        path = e.get("json_path")
        if not isinstance(path, list) or not path:
            raise EntryError("json_path_required", f"{column} json_path required")
        key = tuple(path)
        if key in declared:
            raise EntryError("duplicate_field_edit", f"{column} json_path duplicated: {path}")
        old_val, new_val = json_get(pre_obj, path), json_get(post_obj, path)
        if old_val is MISSING or new_val is MISSING:
            raise EntryError("json_path_missing", f"{column} path {path} missing")
        if not same_value(old_val, e.get("old")) or not same_value(new_val, e.get("new")):
            raise EntryError("json_edit_value_mismatch", f"{column} path {path} old/new mismatch")
        declared[key] = (e.get("old"), e.get("new"))
    if set(diff_map) != set(declared):
        raise EntryError(
            "json_subfield_diff_mismatch",
            f"{column} changed paths {sorted(diff_map)} != declared {sorted(declared)}",
        )
    for path, (old_v, new_v) in diff_map.items():
        if not same_value(old_v, declared[path][0]) or not same_value(new_v, declared[path][1]):
            raise EntryError("json_diff_value_mismatch", f"{column} path {list(path)} value mismatch")
    return [{"column": column, "json_path": list(p), "old": declared[p][0], "new": declared[p][1]}
            for p in sorted(declared, key=lambda x: tuple(map(str, x)))]


def validate_target_definition(target: dict[str, Any], table: str) -> dict[str, Any]:
    required = ["fid", "table", "preimage_full", "postimage_full", "preimage_digest_sha256",
                "postimage_digest_sha256", "field_edits"]
    for k in required:
        if k not in target:
            raise EntryError("target_missing_key", f"target missing {k}")
    if target["table"] != table or not isinstance(target["table"], str):
        raise EntryError("target_table_mismatch", f"target table {target['table']} != bundle table {table}")
    fid = target["fid"]
    if not isinstance(fid, int) or isinstance(fid, bool):
        raise EntryError("target_fid_type", f"target fid must be int: {fid!r}")
    pre, post = target["preimage_full"], target["postimage_full"]
    if not isinstance(pre, dict) or not isinstance(post, dict):
        raise EntryError("target_image_type", "preimage_full/postimage_full must be objects")
    if set(pre) != set(post):
        raise EntryError("target_image_keys", "preimage_full/postimage_full key sets differ")
    if canonical_digest(pre) != target["preimage_digest_sha256"]:
        raise EntryError("target_pre_digest", f"fid {fid} preimage digest mismatch")
    if canonical_digest(post) != target["postimage_digest_sha256"]:
        raise EntryError("target_post_digest", f"fid {fid} postimage digest mismatch")
    edits = target["field_edits"]
    if not isinstance(edits, list) or not edits:
        raise EntryError("target_no_edits", f"fid {fid} field_edits required")
    by_col: dict[str, list[dict[str, Any]]] = {}
    seen_paths: set[tuple[str, tuple[Any, ...]]] = set()
    for e in edits:
        col = e.get("column")
        if not col or col not in pre:
            raise EntryError("edit_column_missing", f"fid {fid} edit column {col!r} missing")
        path = tuple(e.get("json_path") or [])
        key = (col, path)
        if key in seen_paths:
            raise EntryError("duplicate_field_edit", f"fid {fid} duplicate edit {col}/{list(path)}")
        seen_paths.add(key)
        by_col.setdefault(col, []).append(e)
    changed_cols = {col for col in pre if not same_value(pre[col], post[col])}
    if changed_cols != set(by_col):
        raise EntryError(
            "changed_columns_mismatch",
            f"fid {fid} changed columns {sorted(changed_cols)} != declared {sorted(by_col)}",
        )
    normalized_edits: list[dict[str, Any]] = []
    for col, col_edits in by_col.items():
        if any(e.get("json_path") for e in col_edits):
            if any(not e.get("json_path") for e in col_edits):
                raise EntryError("mixed_json_scalar_edits", f"fid {fid} {col} mixes JSON and scalar edits")
            normalized_edits.extend(validate_json_column_edits(col, pre[col], post[col], col_edits))
        else:
            if len(col_edits) != 1:
                raise EntryError("duplicate_scalar_edit", f"fid {fid} {col}")
            e = col_edits[0]
            if not same_value(pre[col], e.get("old")) or not same_value(post[col], e.get("new")):
                raise EntryError("scalar_edit_mismatch", f"fid {fid} {col} old/new mismatch")
            if same_value(pre[col], post[col]):
                raise EntryError("noop_edit", f"fid {fid} {col} old == new")
            normalized_edits.append({"column": col, "old": pre[col], "new": post[col]})
    changed_columns = sorted(changed_cols)
    return {"normalized_edits": normalized_edits, "changed_columns": changed_columns}


# ---------------- bundle loading and validation ----------------

def load_bundle(rule_bundle_path: Path, rule_sha_pin: str) -> dict[str, Any]:
    if not rule_bundle_path.is_file():
        raise EntryError("rule_missing", f"rule bundle missing: {rule_bundle_path}")
    actual = sha256_file(rule_bundle_path)
    if actual != rule_sha_pin:
        raise EntryError("rule_pin_mismatch", f"rule bundle sha {actual} != CLI pin {rule_sha_pin}")
    bundle = json.loads(rule_bundle_path.read_text(encoding="utf-8"))
    if bundle.get("schema") != SCHEMA_BUNDLE:
        raise EntryError("rule_schema", f"unexpected bundle schema {bundle.get('schema')}")
    year = bundle.get("year")
    if not isinstance(year, int) or not 1900 <= year <= 2200:
        raise EntryError("bundle_year", f"bad year {year!r}")
    table = bundle.get("table")
    if table != f"T{year}_county":
        raise EntryError("bundle_table", f"table {table} must be T{year}_county")
    src_pin = bundle.get("source_pin")
    if not isinstance(src_pin, dict) or not isinstance(src_pin.get("bytes"), int) or not isinstance(src_pin.get("sha256"), str):
        raise EntryError("source_pin_missing", "source_pin bytes/sha256 required")
    rules = bundle.get("rules")
    if not isinstance(rules, list) or not rules:
        raise EntryError("rules_missing", "at least one rule required")
    targets_seen: dict[tuple[str, int], str] = {}
    all_targets = []
    for ri, rule in enumerate(rules):
        rid = rule.get("rule_id")
        if not isinstance(rid, str) or not rid:
            raise EntryError("rule_id_missing", f"rule[{ri}] rule_id required")
        targets = rule.get("targets")
        if not isinstance(targets, list) or not targets:
            raise EntryError("rule_targets_missing", f"rule {rid} targets required")
        for t in targets:
            validate_target_definition(t, table)
            key = (t["table"], t["fid"])
            if key in targets_seen:
                raise EntryError("overlapping_targets", f"target {key} appears in {targets_seen[key]} and {rid}")
            targets_seen[key] = rid
            all_targets.append((rule, t))
    protected = bundle.get("protected_rows", [])
    if not isinstance(protected, list):
        raise EntryError("protected_rows_type", "protected_rows must be list")
    protected_fids: set[int] = set()
    for pr in protected:
        if pr.get("table") != table or not isinstance(pr.get("fid"), int):
            raise EntryError("protected_row_bad", f"bad protected row {pr!r}")
        if pr["fid"] in protected_fids:
            raise EntryError("protected_duplicate", f"duplicate protected fid {pr['fid']}")
        if (table, pr["fid"]) in targets_seen:
            raise EntryError("protected_is_target", f"protected fid {pr['fid']} is also target")
        if not isinstance(pr.get("row_digest_sha256"), str):
            raise EntryError("protected_no_digest", f"protected fid {pr['fid']} missing digest")
        protected_fids.add(pr["fid"])
    return bundle


def verify_independent_verification(bundle: dict[str, Any], profile: str) -> dict[str, Any]:
    iv = bundle.get("independent_verification")
    if not isinstance(iv, dict):
        raise EntryError("independent_verification_missing", "independent_verification required")
    if profile == "sample":
        if iv.get("synthetic_test_only") is True or str(iv.get("verdict", "")).startswith("SYNTHETIC"):
            return {"ok": True, "mode": "synthetic_test_only", "verdict": iv.get("verdict")}
        # sample bundles may also carry a real-style record; validate if present
    if iv.get("verdict") != "PASS":
        raise EntryError("independent_verification_not_pass", f"independent verdict {iv.get('verdict')!r}")
    p = iv.get("path")
    sha = iv.get("sha256")
    if not p or not sha:
        raise EntryError("independent_verification_artifact", "independent_verification path/sha256 required for real profile")
    ap = Path(p)
    if not ap.is_file() or sha256_file(ap) != sha:
        raise EntryError("independent_verification_sha", "independent verification artifact missing or sha mismatch")
    try:
        art = json.loads(ap.read_text(encoding="utf-8"))
        verdict = art.get("verdict", art.get("status"))
        if verdict is not None and str(verdict).upper() != "PASS" and not str(verdict).upper().startswith("PASS"):
            raise EntryError("independent_artifact_verdict", f"artifact verdict {verdict!r}")
    except EntryError:
        raise
    except Exception:
        pass
    return {"ok": True, "mode": "real_artifact", "verdict": "PASS", "path": p, "sha256": sha}


def verify_window_proof(profile: str, window_path: Path | None, rule_sha_pin: str) -> dict[str, Any] | None:
    if profile != "real":
        return None
    if window_path is None or not Path(window_path).is_file():
        raise EntryError("window_proof_required", "--window-proof file is required for real profile")
    doc = json.loads(Path(window_path).read_text(encoding="utf-8"))
    granted = doc.get("window_granted") is True or doc.get("clear_for_real_copy") is True
    if not granted:
        raise EntryError("window_not_granted", "window proof does not grant real copy")
    if doc.get("rule_sha256") is not None and doc.get("rule_sha256") != rule_sha_pin:
        raise EntryError("window_rule_pin", "window proof rule_sha256 mismatch")
    return {"ok": True, "path": Path(window_path).as_posix(), "rule_sha256": doc.get("rule_sha256")}


def fetch_row(db_path: Path, table: str, fid: int, cols: list[str]) -> dict[str, Any]:
    with closing(connect_ro(db_path)) as con:
        if table not in table_names(con):
            raise EntryError("missing_table", f"table {table} missing")
        feature_cols = non_geom_columns(con, table)
        if feature_cols != cols:
            raise EntryError("schema_columns_changed", f"{table} non-geom columns changed")
        all_cols = table_columns(con, table)
        select_cols = [c for c in all_cols if c.lower() != "geom"]
        rows = con.execute(
            "SELECT " + ",".join(f'"{c}"' for c in select_cols) + f' FROM "{table}" WHERE "fid"=?',
            (fid,),
        ).fetchall()
        if len(rows) != 1:
            raise EntryError("target_row_count", f"{table} fid {fid} resolved {len(rows)} rows")
        return dict(zip(select_cols, rows[0]))


def verify_protected_rows(db_path: Path, bundle: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    table = bundle["table"]
    with closing(connect_ro(db_path)) as con:
        if table not in table_names(con):
            raise EntryError("missing_table", f"table {table} missing")
        cols = non_geom_columns(con, table)
        for pr in bundle.get("protected_rows", []):
            rows = con.execute(
                "SELECT " + ",".join(f'"{c}"' for c in cols) + f' FROM "{table}" WHERE "fid"=?',
                (pr["fid"],),
            ).fetchall()
            if len(rows) != 1:
                raise EntryError("protected_row_count", f"protected fid {pr['fid']} resolved {len(rows)} rows")
            row = dict(zip(cols, rows[0]))
            digest = canonical_digest(row)
            if digest != pr["row_digest_sha256"]:
                raise EntryError("protected_row_changed", f"protected fid {pr['fid']} digest {digest} != {pr['row_digest_sha256']}")
            out.append({"table": table, "fid": pr["fid"], "row_digest_sha256": digest, "unchanged": True})
    return out


def plan_bundle(bundle: dict[str, Any], source_path: Path, profile: str) -> dict[str, Any]:
    src = Path(source_path).resolve()
    if not src.is_file():
        raise EntryError("source_missing", f"source missing: {src}")
    if profile == "sample" and src.stat().st_size > 1024 * 1024:
        raise EntryError("sample_source_too_large", "sample profile only accepts tiny synthetic fixture <= 1 MiB")
    pin = bundle["source_pin"]
    if src.stat().st_size != pin["bytes"]:
        raise EntryError("source_bytes_pin", f"source bytes {src.stat().st_size} != pin {pin['bytes']}")
    actual_sha = sha256_file(src)
    if actual_sha != pin["sha256"]:
        raise EntryError("source_sha_pin", f"source sha {actual_sha} != pin {pin['sha256']}")
    table = bundle["table"]
    with closing(connect_ro(src)) as con:
        if table not in table_names(con):
            raise EntryError("missing_table", f"table {table} missing")
        cols = non_geom_columns(con, table)
    changes: dict[tuple[str, int, str], tuple[Any, Any]] = {}
    target_plans: list[dict[str, Any]] = []
    changed_row_keys: set[tuple[str, int]] = set()
    for rule in bundle["rules"]:
        for target in rule["targets"]:
            fid = target["fid"]
            row = fetch_row(src, table, fid, cols)
            pre, post = target["preimage_full"], target["postimage_full"]
            if set(pre) != set(cols):
                raise EntryError("preimage_columns_mismatch", f"fid {fid} preimage keys != table non-geom columns")
            for col in cols:
                if not same_value(row[col], pre[col]):
                    raise EntryError("preimage_value_mismatch", f"fid {fid} {col}: {row[col]!r} != locked preimage")
            if target.get("code") is not None and str(row.get("区划码")) != str(target["code"]):
                raise EntryError("target_code_mismatch", f"fid {fid} code mismatch")
            if target.get("name") is not None and row.get("地名") != target["name"]:
                raise EntryError("target_name_mismatch", f"fid {fid} name mismatch")
            if canonical_digest(row) != target["preimage_digest_sha256"]:
                raise EntryError("preimage_digest_mismatch", f"fid {fid} row digest mismatch")
            norm = validate_target_definition(target, table)
            for col in norm["changed_columns"]:
                key = (table, fid, col)
                if key in changes:
                    raise EntryError("overlapping_changed_cells", f"cell {key} edited by multiple rules")
                changes[key] = (pre[col], post[col])
            for e in norm["normalized_edits"]:
                if "json_path" in e:
                    # store JSON edit metadata for receipts; full column text change is in changes
                    pass
            changed_row_keys.add((table, fid))
            target_plans.append({
                "rule_id": rule["rule_id"], "table": table, "fid": fid, "code": target.get("code"),
                "name": target.get("name"), "columns": norm["changed_columns"],
                "normalized_edits": norm["normalized_edits"],
                "preimage_digest_sha256": target["preimage_digest_sha256"],
                "postimage_digest_sha256": target["postimage_digest_sha256"],
                "preimage_full": pre, "postimage_full": post,
            })
    if not changes:
        raise EntryError("no_expected_changes", "bundle has no changed cells")
    effect = bundle.get("expected_effect")
    if isinstance(effect, dict):
        if effect.get("changed_rows") is not None and effect["changed_rows"] != len(changed_row_keys):
            raise EntryError("expected_effect_rows", f"changed rows {len(changed_row_keys)} != {effect['changed_rows']}")
        if effect.get("changed_cells") is not None and effect["changed_cells"] != len(changes):
            raise EntryError("expected_effect_cells", f"changed cells {len(changes)} != {effect['changed_cells']}")
        if effect.get("changed_columns") is not None:
            got = sorted({k[2] for k in changes})
            if sorted(effect["changed_columns"]) != got:
                raise EntryError("expected_effect_cols", f"changed columns {got} != {sorted(effect['changed_columns'])}")
    protected_state = verify_protected_rows(src, bundle)
    iv_state = verify_independent_verification(bundle, profile)
    return {
        "source": src.as_posix(), "source_bytes": src.stat().st_size, "source_sha256": actual_sha,
        "year": bundle["year"], "table": table, "profile": profile,
        "targets": target_plans, "expected_changes": changes,
        "changed_rows": len(changed_row_keys), "changed_cells": len(changes),
        "changed_columns": sorted({k[2] for k in changes}),
        "protected_rows": protected_state, "independent_verification": iv_state,
    }


def validate_bundle_and_plan(rule_path: Path, rule_sha_pin: str, source_path: Path, profile: str) -> tuple[dict, dict]:
    bundle = load_bundle(rule_path, rule_sha_pin)
    plan = plan_bundle(bundle, source_path, profile)
    return bundle, plan


# ---------------- full stream compare / target verify ----------------

def _table_rows_stream(con: sqlite3.Connection, table: str):
    try:
        cur = con.execute(f'SELECT * FROM "{table}" ORDER BY rowid')
    except sqlite3.OperationalError:
        cur = con.execute(f'SELECT * FROM "{table}"')
    for row in cur:
        yield row


def full_table_compare(before_path: Path, after_path: Path, expected_changes: dict[tuple[str, int, str], tuple[Any, Any]],
                       expect_changes: bool) -> dict[str, Any]:
    """Reused c3/2012 full-stream compare generalized to multi-row cell map."""
    with closing(connect_ro(before_path)) as bcon, closing(connect_ro(after_path)) as acon:
        def schema_rows(con):
            return list(con.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY type,name,tbl_name"
            ))
        if [tuple(r) for r in schema_rows(bcon)] != [tuple(r) for r in schema_rows(acon)]:
            raise EntryError("schema_changed", "sqlite_master schema/objects changed")
        btables, atables = table_names(bcon), table_names(acon)
        if btables != atables:
            raise EntryError("table_set_changed", f"table sets differ: {btables} vs {atables}")
        rows_compared = geom_blobs = changed_cells = 0
        changed_rows: set[tuple[str, int]] = set()
        changed_details: list[dict[str, Any]] = []
        for table in sorted(btables):
            bcols, acols = table_columns(bcon, table), table_columns(acon, table)
            if bcols != acols:
                raise EntryError("schema_changed", f"{table} columns differ")
            for brow, arow in itertools.zip_longest(_table_rows_stream(bcon, table), _table_rows_stream(acon, table), fillvalue=None):
                if brow is None or arow is None:
                    raise EntryError("row_set_changed", f"{table} row count/order differs")
                rows_compared += 1
                row_fid = brow[bcols.index("fid")] if "fid" in bcols else None
                for idx, col in enumerate(bcols):
                    bv, av = brow[idx], arow[idx]
                    if col.lower() == "geom":
                        if bv is not None or av is not None:
                            geom_blobs += 1
                        if not same_value(bv, av):
                            raise EntryError("geometry_blob_changed", f"geometry changed at {table} fid={row_fid}")
                        continue
                    if same_value(bv, av):
                        continue
                    if not expect_changes:
                        raise EntryError("unexpected_change_after_rollback", f"unexpected change {table} fid={row_fid} col={col}")
                    key = (table, int(row_fid), col)
                    if key not in expected_changes:
                        raise EntryError("unexpected_change", f"unexpected change {key}")
                    old_v, new_v = expected_changes[key]
                    if not same_value(bv, old_v) or not same_value(av, new_v):
                        raise EntryError("wrong_change_values", f"{table} fid={row_fid} {col}: {bv!r} -> {av!r}")
                    changed_cells += 1
                    changed_rows.add((table, int(row_fid)))
                    changed_details.append({
                        "table": table, "fid": int(row_fid), "column": col,
                        "old_sha256": canonical_digest(bv), "new_sha256": canonical_digest(av),
                    })
        if expect_changes:
            if set(expected_changes) != {(d["table"], d["fid"], d["column"]) for d in changed_details}:
                raise EntryError("changed_fields_mismatch", "changed fields mismatch expected set")
            if changed_cells != len(expected_changes):
                raise EntryError("changed_count_mismatch", f"changed cells {changed_cells} != {len(expected_changes)}")
        elif changed_cells != 0 or changed_details:
            raise EntryError("unexpected_changes", "rollback compare found changes")
    return {
        "ok": True,
        "mode": "full_stream_compare_all_tables_including_geometry_blobs_and_gpkg_metadata",
        "tables_checked": sorted(btables),
        "rows_compared": rows_compared,
        "geometry_blobs_compared": geom_blobs,
        "geometry_blobs_identical": True,
        "schema_identical": True,
        "changed_rows_count": len(changed_rows),
        "changed_rows": sorted(int(x[1]) for x in changed_rows),
        "changed_cells": changed_cells,
        "changed_details": changed_details,
        "all_other_rows_columns_byte_identical": True,
    }


def verify_targets_state(db_path: Path, plan: dict[str, Any], state: str) -> list[dict[str, Any]]:
    out = []
    for t in plan["targets"]:
        row = fetch_row(db_path, t["table"], t["fid"], list(t["preimage_full"].keys()))
        expected = t["postimage_full"] if state == "post" else t["preimage_full"]
        for col, val in expected.items():
            if not same_value(row[col], val):
                raise EntryError("state_value_mismatch", f"{state} fid {t['fid']} {col}: {row[col]!r} != {val!r}")
        digest = canonical_digest(row)
        exp = t["postimage_digest_sha256"] if state == "post" else t["preimage_digest_sha256"]
        if digest != exp:
            raise EntryError("state_digest_mismatch", f"{state} fid {t['fid']} digest {digest} != {exp}")
        out.append({"table": t["table"], "fid": t["fid"], "state": state, "row_digest_sha256": digest})
    return out


# ---------------- output / preflight / window ----------------

def check_headroom(bundle: dict[str, Any], profile: str, min_headroom_bytes: int | None, output_dir: Path) -> dict[str, Any]:
    need = int(min_headroom_bytes if min_headroom_bytes is not None else bundle.get("min_headroom_bytes", 0))
    if need < 0:
        raise EntryError("headroom_negative", "min headroom must be >= 0")
    probe = output_dir if output_dir.exists() else output_dir.parent
    if not probe.exists():
        raise EntryError("headroom_probe_missing", f"headroom probe parent missing: {probe}")
    usage = shutil.disk_usage(str(probe))
    if profile == "sample":
        need = min(need, 64 * 1024 * 1024)
    if usage.free < need:
        raise EntryError("headroom", f"free {usage.free} < required {need}")
    return {"free_bytes": usage.free, "required_bytes": need, "total_bytes": usage.total}


def _same_resolved_path(a: Any, b: Path) -> bool:
    try:
        pa = validate_absolute_path_text(a, "receipt-path")
        if not pa.exists():
            return False
        return os.path.normcase(str(pa.resolve(strict=True))) == os.path.normcase(str(b.resolve(strict=True)))
    except Exception:
        return False


def preflight_common(bundle: dict[str, Any], plan: dict[str, Any], profile: str, work_root: Any,
                     output_dir: Path, output_name: str | None, window_path: Path | None,
                     rule_sha_pin: str, min_headroom_bytes: int | None, need_output: bool) -> dict[str, Any]:
    root, out, target, name = prepare_new_output(work_root, output_dir, bundle, output_name)
    if Path(plan["source"]).resolve() == target.resolve():
        raise EntryError("output_equals_source", "output target resolves to source path")
    window = verify_window_proof(profile, window_path, rule_sha_pin)
    headroom = check_headroom(bundle, profile, min_headroom_bytes, out)
    return {
        "schema": SCHEMA_PREFLIGHT, "profile": profile, "year": bundle["year"], "table": bundle["table"],
        "ok": True, "rule_sha256": rule_sha_pin, "source": plan["source"], "source_bytes": plan["source_bytes"],
        "source_sha256": plan["source_sha256"], "work_root": root.as_posix(),
        "output_dir": out.as_posix(), "output_target_name": name,
        "output_target": target.as_posix(), "targets": [
            {"table": t["table"], "fid": t["fid"], "code": t["code"], "name": t["name"],
             "columns": t["columns"], "preimage_digest_sha256": t["preimage_digest_sha256"],
             "postimage_digest_sha256": t["postimage_digest_sha256"]}
            for t in plan["targets"]
        ],
        "changed_rows": plan["changed_rows"], "changed_cells": plan["changed_cells"],
        "changed_columns": plan["changed_columns"], "protected_rows": plan["protected_rows"],
        "independent_verification": plan["independent_verification"], "window_proof": window,
        "headroom": headroom, "real_apply_executed": False,
    }


# ---------------- apply / failure / reverify / rollback ----------------

def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def apply_transaction(db_path: Path, plan: dict[str, Any], bundle: dict[str, Any],
                      fault_after_update: bool = False) -> None:
    table = bundle["table"]
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("BEGIN IMMEDIATE")
        for t in sorted(plan["targets"], key=lambda x: x["fid"]):
            cols = list(t["preimage_full"].keys())
            pre = t["preimage_full"]
            post = t["postimage_full"]
            changed = t["columns"]
            set_clause = ", ".join(f'"{c}"=?' for c in changed)
            where_clause, where_params = build_guard_where(cols, pre)
            before_total = con.total_changes
            cur = con.execute(
                f'UPDATE "{t["table"]}" SET {set_clause} WHERE {where_clause}',
                [post[c] for c in changed] + where_params,
            )
            if cur.rowcount != 1:
                raise EntryError("update_rowcount", f"fid {t['fid']} UPDATE rowcount {cur.rowcount} != 1")
            if con.total_changes - before_total != 1:
                raise EntryError("changes_count", f"fid {t['fid']} changes() != 1")
        if fault_after_update:
            raise EntryError("sample_fault_injected_after_update", "fault injected after UPDATE before commit")
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _binding_path_matches(value: Any, expected: Path) -> bool:
    if not isinstance(value, (str, os.PathLike)):
        return False
    try:
        p = validate_absolute_path_text(value, "binding-path")
        return os.path.normcase(str(p)) == os.path.normcase(str(expected))
    except Exception:
        return False


def _validate_binding_fields(binding: dict[str, Any], root: Path, out: Path, target: Path,
                             raw_sha: str, raw_bytes: int) -> bool:
    return (
        isinstance(binding, dict)
        and _binding_path_matches(binding.get("work_root"), root)
        and _binding_path_matches(binding.get("output_dir"), out)
        and _binding_path_matches(binding.get("output_path"), target)
        and binding.get("output_name") == target.name
        and binding.get("output_bytes") == raw_bytes
        and binding.get("output_sha256") == raw_sha
    )


def validate_trusted_failure_receipt(trusted_path: Any, trusted_sha_pin: Any, root: Path, out: Path,
                                     target: Path, plan: dict[str, Any], bundle: dict[str, Any],
                                     rule_sha_pin: str, profile: str) -> dict[str, Any]:
    tp = resolve_trusted_receipt_path(trusted_path, out, "trusted-failure-receipt")
    actual_sha = sha256_file(tp)
    if not isinstance(trusted_sha_pin, str) or actual_sha != trusted_sha_pin:
        raise EntryError("trusted_receipt_sha_mismatch", "trusted failure receipt raw SHA mismatch")
    try:
        fr = json.loads(tp.read_text(encoding="utf-8"))
    except Exception as exc:
        raise EntryError("trusted_receipt_unreadable", f"trusted failure receipt unreadable: {type(exc).__name__}") from exc
    checks = [
        (fr.get("schema") == SCHEMA_FAILURE, "schema"),
        (fr.get("status") == "failed", "status"),
        (fr.get("profile") == profile, "profile"),
        (fr.get("year") == bundle["year"], "year"),
        (fr.get("table") == bundle["table"], "table"),
        (fr.get("rule_sha256") == rule_sha_pin, "rule_sha256"),
        (fr.get("source") == plan["source"], "source"),
        (fr.get("source_sha256") == plan["source_sha256"], "source_sha256"),
        (fr.get("transaction_committed") is True, "transaction_committed"),
    ]
    failed = [name for ok, name in checks if not ok]
    if failed:
        raise EntryError("finalize_requires_real_failure_state", f"trusted failure receipt binding mismatch: {failed}")
    binding = fr.get("output_binding")
    if not isinstance(binding, dict):
        raise EntryError("finalize_requires_real_failure_state", "trusted failure receipt missing output_binding")
    if not _validate_binding_fields(binding, root, out, target, binding.get("output_sha256"), binding.get("output_bytes")):
        raise EntryError("finalize_requires_real_failure_state", "trusted failure receipt binding mismatch")
    live = verify_live_object(
        root, out, target, binding, expected_sha=binding["output_sha256"],
        expected_bytes=binding["output_bytes"], label="finalize-trusted-failure",
    )
    for field, expected in (("work_root", root), ("output_dir", out), ("output_target", target)):
        if not _binding_path_matches(fr.get(field), expected):
            raise EntryError("finalize_requires_real_failure_state", f"trusted failure receipt {field} mismatch")
    if fr.get("output_sha256") != live["sha256"]:
        raise EntryError("finalize_requires_real_failure_state", "trusted failure receipt output raw pin mismatch")
    if fr.get("object_identity") != binding.get("object_identity"):
        raise EntryError("finalize_requires_real_failure_state", "trusted failure receipt object identity mismatch")
    return {"path": tp.as_posix(), "sha256": actual_sha, "live": live, "binding": binding}


def validate_trusted_apply_receipt(trusted_path: Any, trusted_sha_pin: Any, root: Path, out: Path,
                                   target: Path, plan: dict[str, Any], bundle: dict[str, Any],
                                   rule_sha_pin: str, profile: str) -> dict[str, Any]:
    tp = resolve_trusted_receipt_path(trusted_path, out, "trusted-receipt")
    actual_sha = sha256_file(tp)
    if not isinstance(trusted_sha_pin, str) or actual_sha != trusted_sha_pin:
        raise EntryError("trusted_receipt_sha_mismatch", "trusted apply receipt raw SHA mismatch")
    try:
        rec = json.loads(tp.read_text(encoding="utf-8"))
    except Exception as exc:
        raise EntryError("trusted_receipt_unreadable", f"trusted apply receipt unreadable: {type(exc).__name__}") from exc
    checks = [
        (rec.get("schema") == SCHEMA_APPLY, "schema"),
        (rec.get("status") == "ok", "status"),
        (rec.get("profile") == profile, "profile"),
        (rec.get("year") == bundle["year"], "year"),
        (rec.get("table") == bundle["table"], "table"),
        (rec.get("rule_sha256") == rule_sha_pin, "rule_sha256"),
        (rec.get("source") == plan["source"], "source"),
        (rec.get("source_sha256_verified_streamed") == plan["source_sha256"], "source_pin"),
        (rec.get("authorization_origin") in ("apply", "reverify_finalize"), "authorization_origin"),
    ]
    failed = [name for ok, name in checks if not ok]
    if failed:
        raise EntryError("trusted_receipt_binding_mismatch", f"trusted receipt binding mismatch: {failed}")
    origin = rec.get("authorization_origin")
    if origin == "apply":
        if rec.get("single_copy_performed") != 1:
            raise EntryError("trusted_receipt_binding_mismatch", "apply receipt single_copy_performed != 1")
    else:
        if rec.get("finalized_by_reverify") is not True or rec.get("finalize_failure_state_verified") is not True:
            raise EntryError("trusted_receipt_binding_mismatch", "reverify-finalize marker missing")
        if not isinstance(rec.get("authorization_failure_receipt_sha256"), str) or not rec.get("authorization_failure_receipt_sha256"):
            raise EntryError("trusted_receipt_binding_mismatch", "finalize trusted failure pin missing")
    binding = rec.get("output_binding")
    if not isinstance(binding, dict) or not _validate_binding_fields(
        binding, root, out, target, binding.get("output_sha256"), binding.get("output_bytes")
    ):
        raise EntryError("trusted_receipt_binding_mismatch", "output_binding fields mismatch")
    live = verify_live_object(
        root, out, target, binding, expected_sha=binding["output_sha256"],
        expected_bytes=binding["output_bytes"], label="rollback-trusted-receipt",
    )
    output = rec.get("output") or {}
    if output.get("sha256") != live["sha256"] or output.get("bytes") != live["bytes"] or \
            not _binding_path_matches(output.get("path"), target):
        raise EntryError("trusted_receipt_binding_mismatch", "receipt output fields mismatch")
    if rec.get("object_identity") != binding.get("object_identity"):
        raise EntryError("trusted_receipt_binding_mismatch", "receipt object identity mismatch")
    return {"path": tp.as_posix(), "sha256": actual_sha, "live": live, "binding": binding,
            "authorization_origin": origin}


def apply_bundle(rule_path: Path, rule_sha_pin: str, profile: str, source_path: Path, work_root: Any,
                 output_dir: Path, output_name: str | None, window_path: Path | None,
                 min_headroom_bytes: int | None, fault_after_update: bool = False,
                 fault_after_commit: bool = False) -> dict[str, Any]:
    if profile == "real" and (fault_after_update or fault_after_commit):
        raise EntryError("fault_flag_real", "sample fault flags are forbidden in real profile")
    bundle, plan = validate_bundle_and_plan(rule_path, rule_sha_pin, source_path, profile)
    pre = preflight_common(bundle, plan, profile, work_root, output_dir, output_name, window_path,
                           rule_sha_pin, min_headroom_bytes, True)
    src = Path(plan["source"])
    root, out, target, name = prepare_new_output(work_root, output_dir, bundle, output_name)
    src_stat_before = src.stat()
    out = mkdir_exclusive_bounded(out, root)
    committed = False
    try:
        copied_sha, copied_bytes = copy_stream_with_sha(src, target)
        if copied_bytes != plan["source_bytes"] or copied_sha != plan["source_sha256"]:
            raise EntryError("source_sha_mismatch", f"copied {copied_bytes}/{copied_sha} != lock")
        verify_targets_state(target, plan, "pre")
        verify_protected_rows(target, bundle)
        pre_binding = output_binding_dict(root, out, target, copied_sha, copied_bytes)
        pre_live = verify_live_object(
            root, out, target, pre_binding, expected_sha=copied_sha, expected_bytes=copied_bytes,
            label="apply-prewrite",
        )
        apply_transaction(target, plan, bundle, fault_after_update=fault_after_update)
        committed = True
        if fault_after_commit:
            raise EntryError("sample_fault_injected_after_commit", "fault injected after commit before post-verify")
        post_state = verify_targets_state(target, plan, "post")
        protected_state = verify_protected_rows(target, bundle)
        cmp = full_table_compare(src, target, plan["expected_changes"], expect_changes=True)
        if src.stat().st_size != src_stat_before.st_size or src.stat().st_mtime_ns != src_stat_before.st_mtime_ns:
            raise EntryError("source_stat_changed", "source stat changed across copy/apply")
        out_sha = sha256_file(target)
        binding = output_binding_dict(root, out, target, out_sha, target.stat().st_size)
        post_ident = binding["object_identity"]["output_file"]
        if post_ident["st_dev"] != pre_live["identity"]["st_dev"] or post_ident["st_ino"] != pre_live["identity"]["st_ino"]:
            raise EntryError("object_identity_mismatch", "output object identity changed during apply")
        post_live = verify_live_object(
            root, out, target, binding, expected_sha=out_sha, expected_bytes=target.stat().st_size,
            label="apply-postcommit",
        )
        receipt = {
            "schema": SCHEMA_APPLY, "status": "ok", "profile": profile, "year": bundle["year"], "table": bundle["table"],
            "rule_sha256": rule_sha_pin, "single_copy_performed": 1,
            "authorization_origin": "apply",
            "work_root": root.as_posix(), "output_binding": binding,
            "object_identity": binding["object_identity"],
            "pre_write_object_identity": pre_live["identity"],
            "identity_rechecked_before_write": True,
            "source": plan["source"], "source_bytes": plan["source_bytes"],
            "source_sha256_verified_streamed": copied_sha, "source_stat_unchanged": True, "source_modified": False,
            "preflight": pre,
            "output": {"dir": out.as_posix(), "path": target.as_posix(), "bytes": target.stat().st_size,
                       "sha256": out_sha, "copy_sha256_before_update": copied_sha},
            "effect": {"changed_rows": plan["changed_rows"], "changed_cells": plan["changed_cells"],
                       "changed_columns": plan["changed_columns"],
                       "targets": [{"table": t["table"], "fid": t["fid"], "columns": t["columns"],
                                    "normalized_edits": t["normalized_edits"]} for t in plan["targets"]]},
            "postimage": post_state, "protected_rows": protected_state,
            "full_table_compare": cmp, "real_apply_executed": profile == "real",
            "derived_copy_created": True, "writes_only_new_exclusive_output_dir": True,
            "rollback_command": "generic rollback with scheduler-trusted receipt raw SHA + object identity",
        }
        write_json(out / "apply-receipt.json", receipt)
        return receipt
    except Exception as exc:
        exists = target.is_file() and not _is_reparse_or_symlink(target)
        out_sha = sha256_file(target) if exists else None
        out_bytes = target.stat().st_size if exists else None
        binding = None
        identity_error = None
        if exists and out_sha is not None:
            try:
                binding = output_binding_dict(root, out, target, out_sha, out_bytes)
            except EntryError as id_exc:
                identity_error = getattr(id_exc, "code", type(id_exc).__name__)
        failure = {
            "schema": SCHEMA_FAILURE, "status": "failed", "profile": profile,
            "year": bundle["year"], "table": bundle["table"], "rule_sha256": rule_sha_pin,
            "error_code": getattr(exc, "code", type(exc).__name__), "message": str(exc),
            "source": plan["source"], "source_bytes": plan["source_bytes"],
            "source_sha256": plan["source_sha256"], "source_modified": False,
            "work_root": root.as_posix(), "output_dir": out.as_posix(), "output_target": target.as_posix(),
            "output_binding": binding,
            "object_identity": binding.get("object_identity") if binding else None,
            "identity_error": identity_error,
            "output_exists": target.exists(),
            "output_sha256": out_sha,
            "transaction_committed": committed,
            "single_copy_created": exists,
            "no_second_copy_note": "Do not recopy; use reverify on the same output object (and rollback if postimage)."
                                    if committed else "Transaction rolled back before commit; output object remains preimage-compatible copy if present.",
            "real_apply_executed": profile == "real",
        }
        try:
            if out.is_dir():
                write_json(out / "failure-receipt.json", failure)
        except OSError:
            pass
        raise


def reverify_bundle(rule_path: Path, rule_sha_pin: str, profile: str, source_path: Path,
                    work_root: Any, output_dir: Path, output_name: str | None,
                    window_path: Path | None, finalize: bool,
                    trusted_failure_receipt: Any = None,
                    trusted_failure_receipt_sha256: Any = None) -> dict[str, Any]:
    bundle, plan = validate_bundle_and_plan(rule_path, rule_sha_pin, source_path, profile)
    root, out, target, name = prepare_existing_output(work_root, output_dir, bundle, output_name)
    src = Path(plan["source"])
    src_stat_before = src.stat()
    sha_before = sha256_file(target)
    state = None
    reason = None
    cmp = None
    post_state = protected_state = None
    try:
        post_state = verify_targets_state(target, plan, "post")
        protected_state = verify_protected_rows(target, bundle)
        cmp = full_table_compare(src, target, plan["expected_changes"], expect_changes=True)
        state = "postimage_ok"
    except Exception as exc1:
        reason = f"post: {getattr(exc1, 'code', type(exc1).__name__)}: {exc1}"
        try:
            verify_targets_state(target, plan, "pre")
            verify_protected_rows(target, bundle)
            cmp = full_table_compare(src, target, {}, expect_changes=False)
            state = "preimage_intact_not_applied"
        except Exception as exc2:
            reason += f" | pre: {getattr(exc2, 'code', type(exc2).__name__)}: {exc2}"
            state = "mismatch_fail_closed"
    sha_after = sha256_file(target)
    if sha_after != sha_before:
        raise EntryError("reverify_modified_object", "reverify must not modify output object")
    if src.stat().st_size != src_stat_before.st_size or src.stat().st_mtime_ns != src_stat_before.st_mtime_ns:
        raise EntryError("source_stat_changed", "source stat changed across reverify")
    if state == "mismatch_fail_closed":
        raise EntryError("reverify_mismatch_fail_closed", reason)
    binding = output_binding_dict(root, out, target, sha_after, target.stat().st_size)
    receipt: dict[str, Any] = {
        "schema": SCHEMA_REVERIFY, "status": "ok",
        "profile": profile, "year": bundle["year"], "table": bundle["table"], "rule_sha256": rule_sha_pin,
        "state": state, "reason": reason, "work_root": root.as_posix(), "output_binding": binding,
        "object_identity": binding["object_identity"],
        "output": {"path": target.as_posix(), "sha256": sha_after, "sha256_before_reverify": sha_before},
        "output_object_unmodified": True, "copy_performed": False, "no_second_copy": True,
        "reverify_pure_read_stdout_only": True, "writes_performed": [],
        "full_table_compare": cmp, "postimage": post_state, "protected_rows": protected_state,
        "finalize_authorization_issued": False,
    }
    if finalize:
        if state != "postimage_ok":
            raise EntryError("finalize_requires_postimage_state", "finalize requires verified postimage state")
        if not trusted_failure_receipt or not trusted_failure_receipt_sha256:
            raise EntryError(
                "trusted_failure_receipt_required",
                "--finalize requires scheduler-held --trusted-failure-receipt outside target dir and raw SHA pin",
            )
        failure_state = validate_trusted_failure_receipt(
            trusted_failure_receipt, trusted_failure_receipt_sha256,
            root, out, target, plan, bundle, rule_sha_pin, profile,
        )
        if failure_state["live"]["sha256"] != sha_after:
            raise EntryError("finalize_requires_real_failure_state", "trusted failure raw pin != current postimage raw pin")
        authorization = {
            "schema": SCHEMA_APPLY, "status": "ok", "profile": profile, "year": bundle["year"], "table": bundle["table"],
            "rule_sha256": rule_sha_pin, "single_copy_performed": 0,
            "authorization_origin": "reverify_finalize",
            "authorization_failure_receipt_sha256": failure_state["sha256"],
            "finalized_by_reverify": True, "finalize_failure_state_verified": True,
            "finalize_note": "Re-verified the existing same output object after trusted external post-commit failure receipt; no second copy or output-dir write.",
            "work_root": root.as_posix(), "output_binding": binding,
            "object_identity": binding["object_identity"],
            "source": plan["source"], "source_bytes": plan["source_bytes"],
            "source_sha256_verified_streamed": plan["source_sha256"], "source_modified": False,
            "output": {"dir": out.as_posix(), "path": target.as_posix(), "bytes": target.stat().st_size,
                       "sha256": sha_after},
            "effect": {"changed_rows": plan["changed_rows"], "changed_cells": plan["changed_cells"],
                       "changed_columns": plan["changed_columns"]},
            "protected_rows": protected_state, "full_table_compare": cmp,
            "real_apply_executed": profile == "real",
            "derived_copy_created": False, "writes_only_new_exclusive_output_dir": False,
            "failure_state": {"trusted_failure_receipt_sha256": failure_state["sha256"],
                              "trusted_failure_receipt_path": failure_state["path"]},
        }
        receipt["finalize_authorization_issued"] = True
        receipt["finalize_authorization"] = authorization
        receipt["failure_state"] = {"trusted_failure_receipt_sha256": failure_state["sha256"],
                                    "trusted_failure_receipt_path": failure_state["path"]}
    return receipt


def rollback_bundle(rule_path: Path, rule_sha_pin: str, profile: str, source_path: Path,
                    work_root: Any, output_dir: Path, output_name: str | None,
                    trusted_receipt_path: Any, trusted_receipt_sha256: Any) -> dict[str, Any]:
    bundle, plan = validate_bundle_and_plan(rule_path, rule_sha_pin, source_path, profile)
    root, out, target, name = prepare_existing_output(work_root, output_dir, bundle, output_name)
    receipt_info = validate_trusted_apply_receipt(
        trusted_receipt_path, trusted_receipt_sha256, root, out, target, plan, bundle, rule_sha_pin, profile
    )
    binding = receipt_info["binding"]
    before_post = verify_targets_state(target, plan, "post")
    verify_protected_rows(target, bundle)
    cmp_before = full_table_compare(Path(plan["source"]), target, plan["expected_changes"], expect_changes=True)
    # Re-check same object identity/current path/raw bytes immediately before any write.
    pre_write_live = verify_live_object(
        root, out, target, binding, expected_sha=binding["output_sha256"],
        expected_bytes=binding["output_bytes"], label="rollback-prewrite",
    )
    con = sqlite3.connect(str(target))
    try:
        con.execute("BEGIN IMMEDIATE")
        verify_live_object(
            root, out, target, binding, expected_sha=binding["output_sha256"],
            expected_bytes=binding["output_bytes"], label="rollback-before-update",
        )
        for t in sorted(plan["targets"], key=lambda x: x["fid"]):
            cols = list(t["preimage_full"].keys())
            pre = t["preimage_full"]
            post = t["postimage_full"]
            changed = t["columns"]
            set_clause = ", ".join(f'"{c}"=?' for c in changed)
            where_clause, where_params = build_guard_where(cols, post)
            cur = con.execute(
                f'UPDATE "{t["table"]}" SET {set_clause} WHERE {where_clause}',
                [pre[c] for c in changed] + where_params,
            )
            if cur.rowcount != 1:
                raise EntryError("rollback_rowcount", f"fid {t['fid']} rollback rowcount {cur.rowcount} != 1")
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    verify_targets_state(target, plan, "pre")
    verify_protected_rows(target, bundle)
    cmp_after = full_table_compare(Path(plan["source"]), target, {}, expect_changes=False)
    out_sha = sha256_file(target)
    binding_after = output_binding_dict(root, out, target, out_sha, target.stat().st_size)
    post_ident = binding_after["object_identity"]["output_file"]
    if post_ident["st_dev"] != pre_write_live["identity"]["st_dev"] or post_ident["st_ino"] != pre_write_live["identity"]["st_ino"]:
        raise EntryError("object_identity_mismatch", "output object identity changed during rollback")
    receipt = {
        "schema": SCHEMA_ROLLBACK, "status": "ok", "profile": profile, "year": bundle["year"], "table": bundle["table"],
        "rule_sha256": rule_sha_pin, "work_root": root.as_posix(), "output_binding": binding_after,
        "object_identity": binding_after["object_identity"],
        "trusted_receipt_sha256": receipt_info["sha256"],
        "trusted_receipt_path": receipt_info["path"],
        "authorization_origin": receipt_info["authorization_origin"],
        "identity_rechecked_before_write": True,
        "output": {"path": target.as_posix(), "sha256": out_sha, "sha256_before_rollback": binding["output_sha256"]},
        "before_rollback": before_post, "after_rollback": verify_targets_state(target, plan, "pre"),
        "full_table_compare": cmp_after, "source_modified": False, "no_second_copy": True,
    }
    write_json(out / "rollback-receipt.json", receipt)
    return receipt


# ---------------- CLI ----------------

def dump_stdout(obj: dict[str, Any]) -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p, need_output: bool):
        p.add_argument("--rule-bundle", required=True, type=Path)
        p.add_argument("--rule-sha256", required=True)
        p.add_argument("--source", "--input", dest="source", required=True, type=Path)
        p.add_argument("--profile", required=True, choices=["sample", "real"])
        if need_output:
            p.add_argument("--work-root", required=True)
            p.add_argument("--output-dir", required=True, type=Path)
            p.add_argument("--output-name", default=None)
        p.add_argument("--window-proof", type=Path)
        p.add_argument("--min-headroom-bytes", type=int, default=None)

    p_ins = sub.add_parser("inspect")
    add_common(p_ins, False)
    p_pre = sub.add_parser("preflight")
    add_common(p_pre, True)
    p_app = sub.add_parser("apply")
    add_common(p_app, True)
    p_app.add_argument("--sample-fault-after-update", action="store_true")
    p_app.add_argument("--sample-fault-after-commit", action="store_true")
    p_rev = sub.add_parser("reverify")
    add_common(p_rev, True)
    p_rev.add_argument("--finalize", action="store_true")
    p_rev.add_argument("--trusted-failure-receipt", type=Path)
    p_rev.add_argument("--trusted-failure-receipt-sha256", default=None)
    p_rb = sub.add_parser("rollback")
    add_common(p_rb, True)
    p_rb.add_argument("--trusted-receipt", required=True)
    p_rb.add_argument("--trusted-receipt-sha256", required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "inspect":
            bundle, plan = validate_bundle_and_plan(args.rule_bundle, args.rule_sha256, args.source, args.profile)
            result = {
                "schema": SCHEMA_INSPECT, "ok": True, "profile": args.profile, "year": bundle["year"],
                "table": bundle["table"], "rule_sha256": args.rule_sha256, "source": plan["source"],
                "source_bytes": plan["source_bytes"], "source_sha256": plan["source_sha256"],
                "targets": [{"table": t["table"], "fid": t["fid"], "code": t["code"], "name": t["name"],
                             "columns": t["columns"], "normalized_edits": t["normalized_edits"],
                             "preimage_digest_sha256": t["preimage_digest_sha256"],
                             "postimage_digest_sha256": t["postimage_digest_sha256"]} for t in plan["targets"]],
                "changed_rows": plan["changed_rows"], "changed_cells": plan["changed_cells"],
                "changed_columns": plan["changed_columns"], "protected_rows": plan["protected_rows"],
                "independent_verification": plan["independent_verification"], "real_apply_executed": False,
            }
        elif args.command == "preflight":
            bundle, plan = validate_bundle_and_plan(args.rule_bundle, args.rule_sha256, args.source, args.profile)
            result = preflight_common(bundle, plan, args.profile, args.work_root, args.output_dir, args.output_name,
                                      args.window_proof, args.rule_sha256, args.min_headroom_bytes, True)
        elif args.command == "apply":
            result = apply_bundle(args.rule_bundle, args.rule_sha256, args.profile, args.source, args.work_root,
                                  args.output_dir, args.output_name, args.window_proof, args.min_headroom_bytes,
                                  args.sample_fault_after_update, args.sample_fault_after_commit)
        elif args.command == "reverify":
            result = reverify_bundle(args.rule_bundle, args.rule_sha256, args.profile, args.source, args.work_root,
                                     args.output_dir, args.output_name, args.window_proof, args.finalize,
                                     args.trusted_failure_receipt, args.trusted_failure_receipt_sha256)
        elif args.command == "rollback":
            result = rollback_bundle(args.rule_bundle, args.rule_sha256, args.profile, args.source, args.work_root,
                                     args.output_dir, args.output_name, args.trusted_receipt,
                                     args.trusted_receipt_sha256)
        else:
            raise EntryError("bad_command", f"unknown command {args.command}")
        dump_stdout(result)
        return 0
    except Exception as exc:
        err = {
            "ok": False, "command": getattr(args, "command", None), "profile": getattr(args, "profile", None),
            "error_code": getattr(exc, "code", type(exc).__name__), "message": str(exc),
        }
        dump_stdout(err)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
