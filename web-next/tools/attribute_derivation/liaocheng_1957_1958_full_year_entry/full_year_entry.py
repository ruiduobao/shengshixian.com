#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generic two-year attribute derivation entry (research candidate only).

Full-year mode is implemented but NOT authorized here. It requires:
  --config <full-year config> --source-root <sealed clone root>
  --release-root <exclusive new release root> --version <version>
  --authorize-full-year

Guarantees:
  * source-root files and any shared/authoritative pointer are never written;
  * config fixes exact years, scope, 14 target rows, two fields and old/new values;
  * source SHA locks and streamed target preconditions must all pass before writes;
  * each year is a distinct physical copy under one staging dir; all tables, rows,
    columns, schema, row counts and geom BLOBs are streamed and compared BEFORE commit;
  * only after both copies commit and pass verification is one candidate_manifest.json
    written and the complete version directory atomically renamed into place;
  * exceptions remove the stage, leaving prior versions and source files untouched.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import uuid
from contextlib import closing
from pathlib import Path

sys.dont_write_bytecode = True
CHUNK = 512
TARGET_FIELDS = ["地级码", "code_2"]


class DeriveError(RuntimeError):
    pass


def sha_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def sha_bytes(b):
    return hashlib.sha256(bytes(b)).hexdigest() if b is not None else None


def norm(v):
    if isinstance(v, (bytes, bytearray, memoryview)):
        return ("blob", hashlib.sha256(bytes(v)).hexdigest())
    if isinstance(v, (str, int, float, bool)) or v is None:
        return (type(v).__name__, v)
    return (type(v).__name__, str(v))


def ro(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def tables(con):
    return [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def schema_snapshot(con):
    return [tuple(r) for r in con.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]


def stream_rows(con, table, chunk=CHUNK):
    """Memory-bounded row stream over a rowid table; yields (rowid, values, columns)."""
    q = 'SELECT rowid AS "__rid__", * FROM "' + table.replace('"', '""') + '" ORDER BY rowid'
    cur = con.execute(q)
    names = [d[0] for d in cur.description][1:]
    while True:
        batch = cur.fetchmany(chunk)
        if not batch:
            break
        for row in batch:
            yield row[0], row[1:], names


def load_config(config_path):
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    required = {"schemaVersion", "kind", "scope", "years", "level", "fields", "old_value", "new_value",
                "source_files", "source_sha256", "targets", "expected", "parent_rows", "geometry_note"}
    missing = required - set(cfg)
    if missing:
        raise DeriveError("config_missing:" + ",".join(sorted(missing)))
    if cfg.get("schemaVersion") != 1 or cfg.get("kind") != "ctamap-attribute-derivation-config":
        raise DeriveError("config_kind")
    if cfg.get("scope") not in ("fixture", "full_year"):
        raise DeriveError("config_scope")
    if cfg.get("years") != [1957, 1958] or cfg.get("level") != "county":
        raise DeriveError("config_year_scope")
    if cfg.get("fields") != TARGET_FIELDS:
        raise DeriveError("config_fields")
    old, new = cfg.get("old_value"), cfg.get("new_value")
    if not isinstance(old, str) or not isinstance(new, str) or old == new:
        raise DeriveError("config_values")
    exp = cfg.get("expected") or {}
    targets = cfg.get("targets")
    if not isinstance(targets, list) or len(targets) != 14 or exp.get("target_rows") != 14 or exp.get("cells") != 28:
        raise DeriveError("config_target_count")
    seen_keys = set()
    per_year = {1957: 0, 1958: 0}
    for t in targets:
        y = t.get("year")
        if y not in (1957, 1958) or t.get("table") != f"T{y}_county" or not isinstance(t.get("fid"), int):
            raise DeriveError("config_target_row")
        key = (y, t["fid"])
        if key in seen_keys:
            raise DeriveError("config_duplicate_target")
        seen_keys.add(key)
        per_year[y] += 1
        for k in ("name", "qcode", "geom_blob_sha256"):
            if not isinstance(t.get(k), str) or not t[k]:
                raise DeriveError("config_target_attr")
    if per_year != {1957: 7, 1958: 7}:
        raise DeriveError("config_target_split")
    for y in (1957, 1958):
        sf = cfg["source_files"].get(str(y))
        ss = cfg["source_sha256"].get(str(y))
        if not isinstance(sf, str) or not sf or os.path.isabs(sf) or ".." in Path(sf).parts or "/" in sf or "\\" in sf:
            raise DeriveError("config_source_file_relative:" + str(y))
        if not isinstance(ss, str) or len(ss) != 64 or any(c not in "0123456789abcdef" for c in ss):
            raise DeriveError("config_source_sha:" + str(y))
        pr = cfg["parent_rows"].get(str(y)) or {}
        if not all(k in pr for k in ("fid", "name", "code")):
            raise DeriveError("config_parent_row:" + str(y))
    return cfg


def resolve_source(source_root, relative_name):
    raw_root = Path(source_root)
    if raw_root.is_symlink():
        raise DeriveError("source_root_symlink")
    root = raw_root.resolve()
    rel = Path(relative_name)
    if rel.is_absolute() or ".." in rel.parts:
        raise DeriveError("source_path_escape")
    raw = raw_root / rel
    # Check the un-resolved path: Path.resolve() follows symlinks and would hide this.
    if raw.is_symlink():
        raise DeriveError("source_symlink:" + str(raw))
    p = raw.resolve()
    if root != p and root not in p.parents:
        raise DeriveError("source_path_escape")
    if not p.is_file():
        raise DeriveError("source_not_regular_file:" + str(p))
    return p


def verify_original_preflight(path, year, cfg):
    table = f"T{year}_county"
    targets = {t["fid"]: t for t in cfg["targets"] if t["year"] == year}
    fields = cfg["fields"]
    old, new = cfg["old_value"], cfg["new_value"]
    seen = set()
    old_code_rows = 0
    rows_scanned = 0
    with closing(ro(path)) as c:
        if table not in tables(c):
            raise DeriveError("target_table_missing:" + table)
        cols = [r[1] for r in c.execute(f'PRAGMA table_info("{table}")')]
        for col in ("fid", *fields, "地名", "区划码", "县级码", "code", "code_3", "地级", "NAME_2", "地级类", "TYPE_2", "省级码"):
            if col not in cols:
                raise DeriveError("target_column_missing:" + col)
        idx = {cname: i for i, cname in enumerate(cols)}
        for _rid, vals, names in stream_rows(c, table):
            rows_scanned += 1
            d = {n: vals[i] for i, n in enumerate(names)}
            if str(d.get("地级码")) == old and str(d.get("code_2")) == old:
                old_code_rows += 1
            raw_fid = d.get("fid")
            if isinstance(raw_fid, bool) or not isinstance(raw_fid, int):
                raise DeriveError(f"malformed_fid:{year}:{raw_fid!r}")
            fid = raw_fid
            if fid not in targets:
                if str(d.get("地级码")) == old or str(d.get("code_2")) == old:
                    raise DeriveError("unexpected_old_code_non_target:" + str(fid))
                continue
            if fid in seen:
                raise DeriveError("duplicate_target:" + str(fid))
            t = targets[fid]
            ident = {"year": year, "地名": t["name"], "区划码": t["qcode"], "县级码": t["qcode"], "code": t["qcode"],
                     "code_3": t["qcode"], "地级": "聊城专区", "NAME_2": "Liaocheng", "地级类": "地区",
                     "TYPE_2": "Prefecture", "省级码": "370000"}
            for k, v in ident.items():
                if str(d.get(k)) != str(v):
                    raise DeriveError(f"identity_mismatch:{year}:{fid}:{k}")
            for f in fields:
                if str(d.get(f)) != old:
                    raise DeriveError(f"old_value_mismatch:{year}:{fid}:{f}")
            g = d.get("geom")
            if sha_bytes(g) != t["geom_blob_sha256"]:
                raise DeriveError(f"blob_mismatch:{year}:{fid}")
            seen.add(fid)
        if seen != set(targets):
            raise DeriveError("target_missing:" + str(year) + ":" + ",".join(map(str, sorted(set(targets) - seen))))
        if old_code_rows != len(targets):
            raise DeriveError("old_code_row_count:" + str(year) + ":" + str(old_code_rows))
        # parent row and absence of old parent code in ALL parent code columns present
        pt = f"T{year}_prefecture"
        p = cfg["parent_rows"][str(year)]
        pcols = [r[1] for r in c.execute(f'PRAGMA table_info("{pt}")')]
        code_cols = [col for col in ("区划码", "地级码", "code_2", "code") if col in pcols]
        if not code_cols:
            raise DeriveError(f"parent_code_columns_missing:{year}")
        sel_cols = ["fid", "地名"] + code_cols
        prow = c.execute(f'SELECT {",".join(sel_cols)} FROM "{pt}" WHERE fid=?', (p["fid"],)).fetchone()
        if prow is None or str(prow[1]) != p["name"] or any(str(x) != str(p["code"]) for x in prow[2:]):
            raise DeriveError(f"parent_mismatch:{year}")
        old_where = " OR ".join(f'"{col}"=?' for col in code_cols)
        if c.execute(f'SELECT count(*) FROM "{pt}" WHERE {old_where}', tuple([old] * len(code_cols))).fetchone()[0] != 0:
            raise DeriveError(f"old_parent_present:{year}")
    return {"rows_scanned": rows_scanned, "target_rows": len(seen), "old_code_rows": old_code_rows,
            "parent_fid": p["fid"]}


def copy_physical(src, dst):
    src, dst = Path(src), Path(dst)
    if src.is_symlink() or dst.is_symlink() or dst.exists():
        raise DeriveError("copy_path_invalid")
    with src.open("rb") as a, dst.open("xb") as b:
        for chunk in iter(lambda: a.read(1 << 20), b""):
            b.write(chunk)
    if dst.is_symlink() or os.path.samefile(src, dst):
        raise DeriveError("not_distinct_physical_copy")
    if sha_file(src) != sha_file(dst) or src.stat().st_size != dst.stat().st_size:
        raise DeriveError("copy_sha_mismatch")
    return {"bytes": dst.stat().st_size, "sha256": sha_file(dst)}


def compare_all_streaming(orig_con, cand_con, year, cfg):
    """Full-table streaming verification; called BEFORE candidate commit."""
    table_target = f"T{year}_county"
    fields = set(cfg["fields"])
    old, new = cfg["old_value"], cfg["new_value"]
    targets = {t["fid"]: t for t in cfg["targets"] if t["year"] == year}
    if schema_snapshot(orig_con) != schema_snapshot(cand_con):
        raise DeriveError("schema_changed:" + str(year))
    ta, tb = tables(orig_con), tables(cand_con)
    if ta != tb:
        raise DeriveError("table_set_changed:" + str(year))
    if table_target not in ta:
        raise DeriveError("target_table_missing:" + str(year))
    total_rows = 0
    seen = set()
    table_stats = {}
    for table in ta:
        count = 0
        it_a = stream_rows(orig_con, table)
        it_b = stream_rows(cand_con, table)
        while True:
            ra = next(it_a, None)
            rb = next(it_b, None)
            if ra is None and rb is None:
                break
            if ra is None or rb is None:
                raise DeriveError("row_count_changed:" + str(year) + ":" + table)
            rid_a, va, names = ra
            rid_b, vb, names_b = rb
            if names != names_b or rid_a != rid_b:
                raise DeriveError("row_order_or_columns_changed:" + str(year) + ":" + table)
            count += 1
            total_rows += 1
            if table == table_target:
                raw_fid = va[names.index("fid")]
                if isinstance(raw_fid, bool) or not isinstance(raw_fid, int):
                    raise DeriveError(f"malformed_fid_stream:{year}:{raw_fid!r}")
                fid = raw_fid
                if fid in targets:
                    t = targets[fid]
                    if "year" in names and str(va[names.index("year")]) != str(year):
                        raise DeriveError(f"target_row_year_mismatch:{year}:{fid}")
                    for i, name in enumerate(names):
                        if name in fields:
                            if str(va[i]) != old or str(vb[i]) != new:
                                raise DeriveError(f"target_value_mismatch:{year}:{fid}:{name}")
                        else:
                            if norm(va[i]) != norm(vb[i]):
                                raise DeriveError(f"non_target_changed:{year}:{fid}:{name}")
                    if fid in seen:
                        raise DeriveError("target_duplicate:" + str(year) + ":" + str(fid))
                    seen.add(fid)
                else:
                    if [norm(x) for x in va] != [norm(x) for x in vb]:
                        raise DeriveError(f"non_target_row_changed:{year}:{fid}")
            else:
                if [norm(x) for x in va] != [norm(x) for x in vb]:
                    raise DeriveError(f"non_target_table_changed:{year}:{table}:fid_or_rowid_{rid_a}")
        table_stats[table] = count
    if seen != set(targets):
        raise DeriveError("target_rows_not_exactly_verified:" + str(year))
    return {"schema_equal": True, "table_count": len(ta), "tables": table_stats,
            "rows_streamed": total_rows, "target_rows_verified": len(seen), "all_tables_equal_except_target_cells": True}


def apply_year(cand_path, source_path, year, cfg, fail_hook=None):
    table = f"T{year}_county"
    fields = cfg["fields"]
    old, new = cfg["old_value"], cfg["new_value"]
    targets = [t for t in cfg["targets"] if t["year"] == year]
    with closing(ro(source_path)) as orig_con, closing(sqlite3.connect(cand_path)) as cand_con:
        cand_con.execute("BEGIN IMMEDIATE")
        try:
            for t in targets:
                row = cand_con.execute(f'SELECT * FROM "{table}" WHERE fid=?', (t["fid"],)).fetchone()
                if row is None:
                    raise DeriveError("apply_row_missing:" + str(t["fid"]))
                names = [r[1] for r in cand_con.execute(f'PRAGMA table_info("{table}")')]
                d = dict(zip(names, row))
                if (str(d.get("地名")) != t["name"] or str(d.get("区划码")) != t["qcode"]
                        or str(d.get("NAME_2")) != "Liaocheng" or str(d.get("year")) != str(year)):
                    raise DeriveError("apply_identity_mismatch:" + str(t["fid"]))
                if any(str(d.get(f)) != old for f in fields):
                    raise DeriveError("apply_old_value_mismatch:" + str(t["fid"]))
                if sha_bytes(d.get("geom")) != t["geom_blob_sha256"]:
                    raise DeriveError("apply_blob_mismatch:" + str(t["fid"]))
                cur = cand_con.execute(
                    f'UPDATE "{table}" SET 地级码=?, code_2=? WHERE fid=? AND 地名=? AND 区划码=? AND NAME_2=? '
                    'AND 地级=? AND 省级码=? AND year=? AND 地级码=? AND code_2=? AND geom=?',
                    (new, new, t["fid"], t["name"], t["qcode"], "Liaocheng", "聊城专区", "370000",
                     str(year), old, old, bytes(d["geom"])),
                )
                if cur.rowcount != 1:
                    raise DeriveError("update_rowcount_not_1:" + str(t["fid"]))
            if fail_hook:
                fail_hook(year, "after_apply", cand_con)
            ver = compare_all_streaming(orig_con, cand_con, year, cfg)
            if fail_hook:
                fail_hook(year, "before_commit", cand_con)
            cand_con.commit()
        except Exception as orig_exc:
            try:
                cand_con.rollback()
            except Exception as rb_exc:
                raise DeriveError(
                    f"original_error={type(orig_exc).__name__}:{orig_exc}; "
                    f"rollback_failed={type(rb_exc).__name__}:{rb_exc}"
                ) from orig_exc
            try:
                setattr(orig_exc, "_rollback_result", "ok")
            except Exception:
                pass
            raise
        check = cand_con.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise DeriveError("integrity_check:" + str(year))
    return ver


def derive_full_year(config_path, source_root, release_root, version, authorize_full_year=False, fail_hook=None):
    cfg = load_config(config_path)
    if cfg["scope"] == "full_year" and not authorize_full_year:
        raise DeriveError("full_year_requires_explicit_authorization")
    if not isinstance(version, str) or not version or not all(c.isalnum() or c in "-_." for c in version) or version.startswith("."):
        raise DeriveError("invalid_version")
    release_root = Path(release_root).resolve()
    if release_root.exists() and not release_root.is_dir():
        raise DeriveError("release_root_not_directory")
    dest = release_root / version
    if dest.exists():
        raise DeriveError("version_exists:" + version)
    sources = {}
    source_hashes = {}
    for y in (1957, 1958):
        p = resolve_source(source_root, cfg["source_files"][str(y)])
        h = sha_file(p)
        if h != cfg["source_sha256"][str(y)]:
            raise DeriveError(f"source_sha_mismatch:{y}")
        sources[y] = p
        source_hashes[y] = h
    # Read-only originals preflight BEFORE creating any stage.
    pre = {str(y): verify_original_preflight(sources[y], y, cfg) for y in (1957, 1958)}
    if not release_root.exists():
        release_root.mkdir(parents=True, exist_ok=False)
    stage = Path(tempfile.mkdtemp(prefix=f".stage-{version}-", dir=release_root))
    try:
        copies = {}
        for y in (1957, 1958):
            dst = stage / f"T{y}.gpkg"
            copies[str(y)] = copy_physical(sources[y], dst)
        results = {}
        for y in (1957, 1958):
            cand_path = stage / f"T{y}.gpkg"
            ver = apply_year(cand_path, sources[y], y, cfg, fail_hook=fail_hook)
            results[str(y)] = {"source_file": cfg["source_files"][str(y)], "source_sha256": source_hashes[y],
                               "candidate_file": f"T{y}.gpkg", "candidate_sha256": sha_file(cand_path),
                               "copy_before_patch": copies[str(y)], "preflight": pre[str(y)],
                               "stream_verification": ver, "target_rows": 7, "cells": 14,
                               "geometry_unchanged": True}
        # Recheck originals read-only and both distinct candidate files before one manifest.
        for y in (1957, 1958):
            if sha_file(sources[y]) != source_hashes[y]:
                raise DeriveError(f"original_changed:{y}")
            if not (stage / f"T{y}.gpkg").is_file():
                raise DeriveError(f"candidate_copy_missing:{y}")
            if os.path.samefile(stage / f"T{y}.gpkg", sources[y]):
                raise DeriveError(f"candidate_is_source:{y}")
        if os.path.samefile(stage / "T1957.gpkg", stage / "T1958.gpkg"):
            raise DeriveError("candidate_copies_not_distinct")
        manifest = {
            "schema": "ctamap-two-year-attribute-derivation-candidate-v1",
            "version": version, "scope": cfg["scope"], "sample_only": cfg["scope"] == "fixture",
            "publication": False, "authoritative_pointer_touched": False,
            "fields": cfg["fields"], "old_value": cfg["old_value"], "new_value": cfg["new_value"],
            "project_parent_code_only": True, "legal_original_code_proven": False,
            "roster_limit": "七行名册自身父码373500，仅证父名，不证明372500法定原码；372500为项目父行码。",
            "geometry_note": cfg["geometry_note"],
            "geometry_policy": cfg.get("geometry_policy", "不改变几何；1958混合时点为待证保留几何。"),
            "source_files_relative": cfg["source_files"], "source_sha256": {str(k): v for k, v in source_hashes.items()},
            "total_target_rows": 14, "total_cells": 28,
            "both_physical_copies_verified": True,
            "pre_commit_stream_guards": "schema + all tables/rows/columns compared before each year commit",
            "years": results,
        }
        (stage / "candidate_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if dest.exists():
            raise DeriveError("version_exists_race:" + version)
        os.replace(stage, dest)
        return dest, manifest
    except BaseException as orig_exc:
        rollback_result = getattr(orig_exc, "_rollback_result", "not_applicable_or_not_started")
        cleanup = "stage_removed"
        cleanup_detail = ""
        try:
            shutil.rmtree(stage)
        except OSError as clean_exc:
            cleanup = f"failed:{type(clean_exc).__name__}:{clean_exc}"
            cleanup_detail = f"; stage_path={stage}"
        # Keep the original exception/message first even if cleanup itself fails.
        msg = ("original_error=%s:%s; rollback=%s; cleanup=%s%s; prior_versions_unchanged=true"
               % (type(orig_exc).__name__, orig_exc, rollback_result, cleanup, cleanup_detail))
        raise DeriveError(msg) from orig_exc


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--source-root", required=True)
    ap.add_argument("--release-root", required=True)
    ap.add_argument("--version", required=True)
    ap.add_argument("--authorize-full-year", action="store_true")
    args = ap.parse_args(argv)
    try:
        dest, _ = derive_full_year(args.config, args.source_root, args.release_root, args.version,
                                   authorize_full_year=args.authorize_full_year)
        print(str(dest))
        return 0
    except DeriveError as exc:
        print("ABORT: " + str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"ABORT: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
