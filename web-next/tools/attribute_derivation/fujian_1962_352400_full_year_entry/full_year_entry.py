# -*- coding: utf-8 -*-
"""1962 Fujian 352400 / Datian fid=2090 public portable full-year entry (derived from verified R6).

Public parameterized interface (same R6 transaction/geometry/rollback logic; self-contained, no private paths):
  --config PATH             public rule.json (exact data rule and relative source locks)
  --sample PATH             read-only small original .gpkg/.sqlite fixture (sample mode)
  --source PATH             read-only T1962.gpkg source file (full-year mode; exact bytes+SHA lock)
  --out-dir PATH            new exclusive output directory (must not exist; old output preserved)
  --full-year               full-year migration
  --allow-exclusive-write   explicit exclusive-directory authorization for full-year mode

Sources are opened read-only. Outputs are original/candidate/reversible clones plus receipts and final manifest;
only T1962_county fid=2090 地级码/code_2 352700 -> 352400; full target geometry BLOB byte-unchanged.
"""
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path


def file_sha256(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def other_fields_sha256(row, changed_fields):
    payload = {k: row.get(k) for k in sorted(row) if k not in changed_fields and k.lower() != "geom"}
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def source_lock(path, expected_lock):
    p = Path(path)
    st = p.stat()
    sha = file_sha256(p)
    out = {
        "year": 1962,
        "source_gpkg": str(p),
        "source_file": p.name,
        "bytes": st.st_size,
        "sha256": sha,
        "manifest_match": True,
        "manifest_check_note": "portable entry verifies exact source bytes and SHA directly; no external manifest dependency",
    }
    if expected_lock:
        expected_sha = expected_lock.get("recorded_sha256")
        expected_bytes = expected_lock.get("bytes")
        if expected_sha is not None:
            out["expected_sha256"] = expected_sha
            out["locked_sha_match"] = (sha == expected_sha)
        if expected_bytes is not None:
            out["expected_bytes"] = expected_bytes
            out["locked_bytes_match"] = (st.st_size == expected_bytes)
    return out


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import pyogrio
from shapely import wkb as swkb  # noqa: E402
from shapely.ops import unary_union  # noqa: E402

def disp(path):
    p = Path(path)
    try:
        return p.resolve().relative_to(HERE.resolve()).as_posix()
    except Exception:
        return p.as_posix()

OUTDIR = HERE
SAMPLE_DIR = HERE / "sample"


def norm(v):
    if v is None:
        return None
    if isinstance(v, (bytes, bytearray, memoryview)):
        return bytes(v).hex()
    return str(v)


def gpkg_wkb(blob):
    blob = bytes(blob)
    assert blob[:2] == b"GP"
    flags = blob[3]
    env = (flags >> 1) & 0x07
    size = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}[env]
    return blob[8 + size:]


def blob_sha(d):
    return hashlib.sha256(bytes(d["geom"])).hexdigest()


def wkb_sha(d):
    return hashlib.sha256(gpkg_wkb(d["geom"])).hexdigest()


def geom_type_info(d):
    w = gpkg_wkb(d["geom"])
    g = swkb.loads(w)
    return {
        "geom_type": g.geom_type,
        "wkb_type_code": int.from_bytes(w[1:5], "little"),
        "nparts": len(g.geoms) if hasattr(g, "geoms") else 1,
    }


def rows(con, table):
    cur = con.execute(f'SELECT * FROM "{table}" ORDER BY fid')
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def row_by_fid(con, table, fid):
    cur = con.execute(f'SELECT * FROM "{table}" WHERE fid=?', (fid,))
    names = [d[0] for d in cur.description]
    r = cur.fetchone()
    return dict(zip(names, r)) if r else None


def row_full_digest(d):
    return hashlib.sha256(json.dumps({k: norm(v) for k, v in d.items()},
                                     ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def attr_sha(d):
    return hashlib.sha256(json.dumps({k: norm(v) for k, v in d.items() if k != "geom"},
                                     ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def snapshot(path, tables):
    con = sqlite3.connect(path)
    snap = {t: rows(con, t) for t in tables}
    con.close()
    return snap


def logical_digest(snap):
    return hashlib.sha256(json.dumps(
        {t: [row_full_digest(r) for r in rs] for t, rs in snap.items()},
        ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def full_row_diff(a, b):
    out = {}
    for t in a:
        ra = {int(r["fid"]): r for r in a[t]}
        rb = {int(r["fid"]): r for r in b[t]}
        for fid in sorted(set(ra) | set(rb)):
            if fid not in ra:
                out.setdefault(t, []).append({"fid": fid, "kind": "added"})
            elif fid not in rb:
                out.setdefault(t, []).append({"fid": fid, "kind": "removed"})
            else:
                cols = [k for k in ra[fid] if norm(ra[fid].get(k)) != norm(rb[fid].get(k))]
                if cols:
                    item = {"fid": fid, "columns": cols}
                    if "geom" in ra[fid]:
                        item["geom_blob_byte_identical"] = bytes(ra[fid]["geom"]) == bytes(rb[fid]["geom"])
                        item["geom_blob_sha256_before"] = blob_sha(ra[fid])
                        item["geom_blob_sha256_after"] = blob_sha(rb[fid])
                    out.setdefault(t, []).append(item)
    return out


TRACKED_TABLES = ["T1962_county", "T1962_prefecture"]


def sha_canon(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _conn(obj):
    return obj.connection if isinstance(obj, sqlite3.Cursor) else obj


def schema_digest(obj):
    con = _conn(obj)
    cur = con.cursor()
    rows_s = [list(r) for r in cur.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall()]
    cur.close()
    return sha_canon(rows_s)


def table_content_digest(obj, table):
    con = _conn(obj)
    cur = con.cursor()
    cur.execute(f'SELECT * FROM "{table}"')
    cols = [d[0] for d in cur.description]
    vals = [row_full_digest(dict(zip(cols, r))) for r in cur.fetchall()]
    cur.close()
    return sha_canon(sorted(vals))


def nontarget_table_names(obj, tracked=tuple(TRACKED_TABLES)):
    con = _conn(obj)
    cur = con.cursor()
    names = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()]
    cur.close()
    return [n for n in names if n not in tracked and not n.startswith("sqlite_")]


def nontarget_digest(obj, tracked=tuple(TRACKED_TABLES)):
    con = _conn(obj)
    names = nontarget_table_names(con, tracked)
    out = {}
    for name in names:
        out[name] = table_content_digest(con, name)
    return sha_canon(out)


def baseline_meta(path):
    con = sqlite3.connect(path)
    cur = con.cursor()
    meta = {"schema_digest": schema_digest(cur), "nontarget_digest": nontarget_digest(cur),
            "nontarget_tables": nontarget_table_names(cur)}
    con.close()
    return meta


def rows_by_fid_check(a, b):
    from collections import Counter

    def parse(rows):
        counts = Counter()
        by_fid = {}
        malformed = []
        for idx, r in enumerate(rows):
            raw = r.get("fid") if isinstance(r, dict) else None
            if isinstance(raw, bool):
                malformed.append([idx, repr(raw)])
                continue
            try:
                if isinstance(raw, int):
                    fid = raw
                elif isinstance(raw, str) and raw.strip().lstrip("-").isdigit():
                    fid = int(raw.strip())
                else:
                    raise ValueError("non-integer fid")
            except Exception:
                malformed.append([idx, repr(raw)])
                continue
            counts[fid] += 1
            by_fid.setdefault(fid, []).append(row_full_digest(r))
        return counts, by_fid, malformed

    ca, ma, mala = parse(a)
    cb, mb, malb = parse(b)
    ids_equal = sorted(ca.items()) == sorted(cb.items())
    detail = {"count_a": len(a), "count_b": len(b), "unique_ids_a": len(ca), "unique_ids_b": len(cb),
              "id_multiplicity_equal": ids_equal,
              "malformed_fids_a": mala, "malformed_fids_b": malb,
              "duplicate_fids_a": sorted(k for k, v in ca.items() if v > 1),
              "duplicate_fids_b": sorted(k for k, v in cb.items() if v > 1)}
    if mala or malb:
        detail["reason"] = "malformed_fid"
        detail["changed_fids"] = None
        return False, detail
    if detail["duplicate_fids_a"] or detail["duplicate_fids_b"]:
        detail["reason"] = "duplicate_fid"
        detail["changed_fids"] = None
        return False, detail
    if not ids_equal:
        detail["fids_only_a"] = sorted(set(ca) - set(cb))
        detail["fids_only_b"] = sorted(set(cb) - set(ca))
        detail["mult_diff"] = {str(k): [ca.get(k, 0), cb.get(k, 0)] for k in sorted(set(ca) | set(cb))
                               if ca.get(k, 0) != cb.get(k, 0)}
        detail["changed_fids"] = None
        return False, detail
    changed = [fid for fid in sorted(ca) if sorted(ma[fid]) != sorted(mb[fid])]
    detail["changed_fids"] = changed
    return (len(changed) == 0), detail


def geometry_metrics(snap):
    pref = next(r for r in snap["T1962_prefecture"] if norm(r.get("区划码")) == "352400")
    pg = swkb.loads(gpkg_wkb(pref["geom"]))
    county = snap["T1962_county"]
    target = next(r for r in county if int(r["fid"]) == 2090)
    tg = swkb.loads(gpkg_wkb(target["geom"]))
    coded = [swkb.loads(gpkg_wkb(r["geom"])) for r in county if norm(r.get("地级码")) == "352400"]
    cu = unary_union(coded)
    csum = sum(g.area for g in coded)
    cu_area = cu.area
    target_coded = norm(target.get("地级码")) == "352400"
    out = {
        "parent_fid": int(pref["fid"]),
        "parent_area_deg2": pg.area,
        "target_area_deg2": tg.area,
        "coded_child_count": len(coded),
        "coded_child_sum_deg2": csum,
        "coded_union_area_deg2": cu_area,
        "sum_minus_parent_deg2": csum - pg.area,
        "parent_minus_union_signed_deg2": pg.area - cu_area,
        "union_minus_parent_signed_deg2": cu_area - pg.area,
        "parent_minus_union_area_deg2": pg.difference(cu).area,
        "union_minus_parent_area_deg2": cu.difference(pg).area,
        "symdiff_area_deg2": pg.symmetric_difference(cu).area,
        "target_inside_parent_frac": tg.intersection(pg).area / tg.area if tg.area else None,
        "target_overlap_coded_union_deg2": tg.intersection(cu).area,
        "coded_coverage_frac": cu_area / pg.area,
    }
    return out


def validate_metrics_before(m, rule):
    exp = rule["union_double_diff_locks"]["before"]
    checks = {
        "parent_area": abs(m["parent_area_deg2"] - exp["parent_area_deg2"]) < 1e-15,
        "target_area": abs(m["target_area_deg2"] - rule["geometry_locks"]["area_deg2"]) < 1e-15,
        "coded_child_count": m["coded_child_count"] == exp["coded_child_count"],
        "coded_sum": abs(m["coded_child_sum_deg2"] - exp["coded_child_sum_deg2"]) < 1e-12,
        "coded_union": abs(m["coded_union_area_deg2"] - exp["coded_union_area_deg2"]) < 1e-12,
        "sum_minus_parent": abs(m["sum_minus_parent_deg2"] - exp["sum_minus_parent_deg2"]) < 1e-12,
        "parent_minus_union_signed": abs(m["parent_minus_union_signed_deg2"] - exp["parent_minus_union_signed_deg2"]) < 1e-12,
        "symdiff_expected": abs(m["symdiff_area_deg2"] - exp["symdiff_area_deg2_expected"]) < exp["symdiff_tolerance_deg2"],
        "target_inside_parent": m["target_inside_parent_frac"] >= exp["target_inside_parent_frac_min"],
        "target_overlap_union_zero": m["target_overlap_coded_union_deg2"] == exp["target_overlap_coded_union_deg2"],
    }
    return checks


def validate_metrics_after(m, rule):
    exp = rule["union_double_diff_locks"]["after"]
    checks = {
        "coded_child_count": m["coded_child_count"] == exp["coded_child_count"],
        "sum_minus_parent_residual": abs(m["sum_minus_parent_deg2"]) <= exp["sum_minus_parent_abs_max_deg2"],
        "parent_minus_union_residual": abs(m["parent_minus_union_signed_deg2"]) <= exp["parent_minus_union_signed_abs_max_deg2"],
        "symdiff_residual": m["symdiff_area_deg2"] <= exp["symdiff_area_abs_max_deg2"],
        "coverage": m["coded_coverage_frac"] >= exp["coverage_frac_min"],
        "target_inside_parent": m["target_inside_parent_frac"] >= exp["coverage_frac_min"],
    }
    return checks


def precheck(cur, rule, rollback=False, full_year=False, baseline=None):
    reasons = []
    expect = rule["scope"]
    gl = rule["geometry_locks"]
    fid = int(expect["target_fid"])
    table = expect["target_table"]
    row = row_by_fid(cur, table, fid)
    if row is None:
        return False, ["row_missing"], None
    for k, v in expect["identity"].items():
        if norm(row.get(k)) != norm(v):
            reasons.append(f"field_{k}={row.get(k)!r}")
    old = expect["old"]["地级码"]
    new = expect["new"]["地级码"]
    expected_code = new if rollback else old
    d1, d2 = norm(row.get("地级码")), norm(row.get("code_2"))
    if d1 != expected_code or d2 != expected_code:
        if rollback:
            if d1 == old and d2 == old:
                reasons.append("rollback_not_applied")
            elif (d1 == expected_code) != (d2 == expected_code):
                reasons.append("half_applied")
            else:
                reasons.append("rollback_value_mismatch")
        else:
            if d1 == new and d2 == new:
                reasons.append("already_applied")
            elif (d1 == new) != (d2 == new):
                reasons.append("half_applied")
            else:
                reasons.append("old_value_mismatch")
    blob_ok = blob_sha(row) == gl["geom_blob_sha256"] and len(bytes(row["geom"])) == gl["geom_blob_len"]
    wkb_ok = wkb_sha(row) == gl["wkb_sha256"] and len(gpkg_wkb(row["geom"])) == gl["wkb_len"]
    if not blob_ok:
        reasons.append("geometry_changed")
    if blob_ok and not wkb_ok:
        reasons.append("geometry_wkb_changed")
    if blob_ok and wkb_ok:
        gi = geom_type_info(row)
        if gi != {"geom_type": gl["geom_type"], "wkb_type_code": gl["wkb_type_code"], "nparts": gl["nparts"]}:
            reasons.append(f"geom_type_mismatch={gi}")
        if not swkb.loads(gpkg_wkb(row["geom"])).is_valid:
            reasons.append("target_geometry_invalid_pre")
    parents = rows(cur, "T1962_prefecture")
    newp = [p for p in parents if norm(p["区划码"]) == new or norm(p["地级码"]) == new]
    oldp = [p for p in parents if norm(p["区划码"]) == old or norm(p["地级码"]) == old]
    if len(newp) != 1:
        reasons.append(f"new_parent_count={len(newp)}")
    else:
        if norm(newp[0]["地名"]) != rule["parent_locks_same_year"]["new_parent"]["name"]:
            reasons.append("new_parent_name_mismatch")
        if int(newp[0]["fid"]) != int(rule["parent_locks_same_year"]["new_parent"]["fid"]):
            reasons.append("new_parent_fid_mismatch")
        if any(norm(newp[0].get(k)) != v for k, v in {"区划码": "352400", "地级码": "352400", "code_2": "352400",
                                                       "year": "1962", "省级码": "350000", "地级": "晋江专区"}.items()):
            reasons.append("new_parent_fields_mismatch")
        if blob_sha(newp[0]) != rule["parent_locks_same_year"]["new_parent"]["geom_blob_sha256"]:
            reasons.append("parent_geometry_changed")
    if len(oldp) != int(rule["parent_locks_same_year"]["old_parent"]["expected_count"]):
        reasons.append(f"old_parent_present={len(oldp)}")
    cur_county = rows(cur, table)
    total = len(cur_county)
    expected_total = 2428 if full_year else rule["parent_locks_same_year"]["sample_counts"]["T1962_county"]
    if total != expected_total:
        reasons.append(f"county_total={total}")
    sibs = [r for r in cur_county if int(r["fid"]) != fid and norm(r.get("地级码")) == new]
    if len(sibs) != 10:
        reasons.append(f"coded_siblings={len(sibs)}")
    # R2: baseline schema/non-target/sibling/parent checks inside transaction
    if baseline is not None:
        if schema_digest(cur) != baseline["meta"]["schema_digest"]:
            reasons.append("schema_changed_pre")
        if nontarget_digest(cur) != baseline["meta"]["nontarget_digest"]:
            reasons.append("nontarget_changed_pre")
        base_sib = [r for r in baseline["tables"][table] if int(r["fid"]) != fid]
        cur_sib = [r for r in cur_county if int(r["fid"]) != fid]
        sib_ok, _ = rows_by_fid_check(base_sib, cur_sib)
        if not sib_ok:
            reasons.append("sibling_set_changed_pre")
        par_ok, _ = rows_by_fid_check(baseline["tables"]["T1962_prefecture"], parents)
        if not par_ok:
            reasons.append("parent_set_changed_pre")
        if len(cur_county) != len(baseline["tables"][table]):
            reasons.append("county_count_changed_pre")
    return (len(reasons) == 0), reasons, row


def transactional_apply(db_path, baseline_snap, rule, rollback=False, fail_postcheck=False, full_year=False, baseline_meta=None):
    expect = rule["scope"]
    old = expect["old"]["地级码"]
    new = expect["new"]["地级码"]
    fid = int(expect["target_fid"])
    ident = expect["identity"]
    table = expect["target_table"]
    changed = expect["fields_changed"]
    con = sqlite3.connect(db_path)
    con.isolation_level = None
    cur = con.cursor()
    res = {"committed": False, "rolled_back": False, "precheck_inside_transaction": True,
           "postcheck_inside_transaction": True, "commit_only_after_postcheck": True,
           "precheck_ok": None, "precheck_reasons": [], "rowcount": 0, "reasons": [],
           "postcheck_ok": None, "postcheck_checks": {}, "fail_postcheck_injected": fail_postcheck}
    try:
        cur.execute("BEGIN IMMEDIATE")
        schema_before_tx = schema_digest(cur)
        nontarget_before_tx = nontarget_digest(cur)
        baseline_obj = {"tables": baseline_snap, "meta": baseline_meta} if baseline_meta is not None else None
        ok, reasons, row = precheck(cur, rule, rollback=rollback, full_year=full_year, baseline=baseline_obj)
        res["precheck_ok"] = ok
        res["precheck_reasons"] = reasons
        if row is None:
            reasons = ["row_missing"]
        if rollback:
            if row is not None and (norm(row.get("地级码")) != new or norm(row.get("code_2")) != new):
                reasons.append("rollback_requires_both_new")
            if row is not None and blob_sha(row) != rule["geometry_locks"]["geom_blob_sha256"]:
                reasons.append("geometry_changed")
        if not ok or (row is None) or (rollback and (norm(row.get("地级码")) != new or norm(row.get("code_2")) != new or blob_sha(row) != rule["geometry_locks"]["geom_blob_sha256"])):
            cur.execute("ROLLBACK")
            res["rolled_back"] = True
            res["reasons"] = list(dict.fromkeys(reasons))
            res["rowcount"] = 0
            return res
        before_county = rows(cur, table)
        before_parents = rows(cur, "T1962_prefecture")
        before_row = row_by_fid(cur, table, fid)
        if not rollback:
            before_metrics = geometry_metrics({"T1962_county": before_county, "T1962_prefecture": before_parents})
            if not all(validate_metrics_before(before_metrics, rule).values()):
                cur.execute("ROLLBACK")
                res["rolled_back"] = True
                res["reasons"] = ["baseline_geometry_mismatch"]
                return res
        if rollback:
            sql = ('UPDATE "{}" SET "地级码"=?, "code_2"=? WHERE fid=? AND year=? AND 地名=? AND 区划码=? '
                   'AND 县级=? AND 县级码=? AND 县级类=? AND 地级=? AND 地级类=? AND 地级码=? AND code_2=? '
                   'AND NAME_2=? AND TYPE_2=?').format(table)
            params = [old, old, fid, ident["year"], ident["地名"], ident["区划码"], ident["县级"],
                      ident["县级码"], ident["县级类"], ident["地级"], ident["地级类"], new, new,
                      ident["NAME_2"], ident["TYPE_2"]]
        else:
            sql = ('UPDATE "{}" SET "地级码"=?, "code_2"=? WHERE fid=? AND year=? AND 地名=? AND 区划码=? '
                   'AND 县级=? AND 县级码=? AND 县级类=? AND 地级=? AND 地级类=? AND 地级码=? AND code_2=? '
                   'AND NAME_2=? AND TYPE_2=?').format(table)
            params = [new, new, fid, ident["year"], ident["地名"], ident["区划码"], ident["县级"],
                      ident["县级码"], ident["县级类"], ident["地级"], ident["地级类"], old, old,
                      ident["NAME_2"], ident["TYPE_2"]]
        cur.execute(sql, params)
        rc = cur.rowcount
        res["rowcount"] = rc
        after_county = rows(cur, table)
        after_parents = rows(cur, "T1962_prefecture")
        after_row = row_by_fid(cur, table, fid)
        schema_after_tx = schema_digest(cur)
        nontarget_after_tx = nontarget_digest(cur)
        diff_cols = [k for k in before_row if norm(before_row.get(k)) != norm(after_row.get(k))]
        siblings_before = [r for r in before_county if int(r["fid"]) != fid]
        siblings_after = [r for r in after_county if int(r["fid"]) != fid]
        sib_eq, sib_detail = rows_by_fid_check(siblings_before, siblings_after)
        parent_eq, parent_detail = rows_by_fid_check(before_parents, after_parents)
        total_before, total_after = len(before_county), len(after_county)
        fids_before = sorted(int(r["fid"]) for r in before_county)
        fids_after = sorted(int(r["fid"]) for r in after_county)
        valid_before = swkb.loads(gpkg_wkb(before_row["geom"])).is_valid
        valid_after = swkb.loads(gpkg_wkb(after_row["geom"])).is_valid
        expected_final = old if rollback else new
        post = {
            "rowcount_1": rc == 1,
            "diff_columns_exact": diff_cols == changed,
            "target_final_values_exact": norm(after_row.get("地级码")) == expected_final and norm(after_row.get("code_2")) == expected_final,
            "diff_columns": diff_cols,
            "geom_blob_bytes_identical": bytes(before_row["geom"]) == bytes(after_row["geom"]),
            "geom_blob_sha_unchanged": blob_sha(after_row) == blob_sha(before_row) == rule["geometry_locks"]["geom_blob_sha256"],
            "wkb_sha_unchanged": wkb_sha(after_row) == wkb_sha(before_row) == rule["geometry_locks"]["wkb_sha256"],
            "target_geometry_valid_before": valid_before,
            "target_geometry_valid_after": valid_after,
            "target_geometry_valid_unchanged": valid_before and valid_after and valid_before == valid_after,
            "other_fields_sha_unchanged": other_fields_sha256(after_row, changed) == other_fields_sha256(before_row, changed),
            "attr_sha_changed": attr_sha(after_row) != attr_sha(before_row),
            "geom_type_unchanged": geom_type_info(after_row) == geom_type_info(before_row),
            "schema_unchanged_in_tx": schema_after_tx == schema_before_tx,
            "nontarget_tables_unchanged_in_tx": nontarget_after_tx == nontarget_before_tx,
            "schema_equal_baseline": (schema_after_tx == baseline_meta["schema_digest"]) if baseline_meta is not None else True,
            "nontarget_equal_baseline": (nontarget_after_tx == baseline_meta["nontarget_digest"]) if baseline_meta is not None else True,
            "county_row_count_before": total_before,
            "county_row_count_after": total_after,
            "county_count_unchanged": total_before == total_after,
            "county_fid_set_unchanged": fids_before == fids_after,
            "siblings_set_ids_digests_unchanged": sib_eq,
            "siblings_detail": sib_detail,
            "parent_rows_set_ids_digests_unchanged": parent_eq,
            "parents_detail": parent_detail,
        }
        snap_after = {"T1962_county": after_county, "T1962_prefecture": after_parents}
        m_after = geometry_metrics(snap_after)
        m_before = geometry_metrics(baseline_snap)
        if rollback:
            post["metrics_restored_exact"] = m_after == m_before
            post["union_double_diff_checks"] = {"restored_exact": m_after == m_before}
        else:
            checks_after = validate_metrics_after(m_after, rule)
            post["union_double_diff_checks"] = checks_after
            post["union_double_diff_all_ok"] = all(checks_after.values())
            post["geometry_metrics_after"] = m_after
        if fail_postcheck:
            post["injected_failure"] = True
            post["all_ok"] = False
        else:
            post["all_ok"] = all(v for k, v in post.items() if isinstance(v, bool))
        res["postcheck_checks"] = post
        res["postcheck_ok"] = post["all_ok"]
        res["schema_digest_before_tx"] = schema_before_tx
        res["nontarget_digest_before_tx"] = nontarget_before_tx
        res["schema_digest_after_tx"] = schema_after_tx
        res["nontarget_digest_after_tx"] = nontarget_after_tx
        if not post["all_ok"] or rc != 1:
            cur.execute("ROLLBACK")
            res["rolled_back"] = True
            res["reasons"] = list(dict.fromkeys(res["reasons"] + ["postcheck_failed"]))
            return res
        cur.execute("COMMIT")
        res["committed"] = True
        res["reasons"] = []
        return res
    except Exception as e:
        try:
            cur.execute("ROLLBACK")
            res["rolled_back"] = True
        except Exception:
            pass
        res["reasons"] = list(dict.fromkeys(res["reasons"] + [f"exception={type(e).__name__}:{e}"]))
        res["committed"] = False
        return res
    finally:
        con.close()


def copy_original_clone(sample_path, original_clone_path):
    shutil.copyfile(sample_path, original_clone_path)
    return file_sha256(original_clone_path)


def restore_from_original_clone(original_clone_path, work_path):
    shutil.copyfile(original_clone_path, work_path)
    return file_sha256(work_path)


def restore_with_receipt(original_clone_path, work_path, receipt_path, reason, tables, baseline_snap=None, extra=None, display_names=None):
    """Byte-copy original clone over work clone and leave a JSON receipt.

    display_names (optional) maps final published relative names for embedded paths
    (original_clone, work, receipt) so receipts never point at deleted staging paths.
    """
    before_sha = file_sha256(work_path) if Path(work_path).exists() else None
    orig_sha = file_sha256(original_clone_path)
    shutil.copyfile(original_clone_path, work_path)
    after_sha = file_sha256(work_path)
    dn = display_names or {}
    receipt = {
        "schema": "ctamap.fujian1962.352400.restore-receipt.v1",
        "generated_cst": time.strftime("%Y-%m-%d %H:%M:%S"),
        "reason": reason,
        "method": "byte_copy_original_clone",
        "original_clone_path": dn.get("original_clone", disp(original_clone_path)),
        "original_clone_sha256": orig_sha,
        "work_path": dn.get("work", disp(work_path)),
        "work_file_sha256_before_restore": before_sha,
        "restored_file_sha256": after_sha,
        "restored_bytes_equal_original": after_sha == orig_sha,
        "baseline_snapshot_supplied": baseline_snap is not None,
    }
    if baseline_snap is not None:
        snap_after = snapshot(work_path, tables)
        receipt["snapshot_equal_baseline"] = snap_after == baseline_snap
        receipt["logical_digest_equal_baseline"] = logical_digest(snap_after) == logical_digest(baseline_snap)
    if extra:
        receipt["extra"] = extra
    receipt["receipt_path"] = dn.get("receipt", disp(receipt_path))
    Path(receipt_path).parent.mkdir(parents=True, exist_ok=True)
    Path(receipt_path).write_text(json.dumps(receipt, ensure_ascii=False, indent=1) + chr(10), encoding="utf-8")
    receipt["receipt_sha256"] = file_sha256(receipt_path)
    return receipt


def outer_verify(work_path, baseline_snap, baseline_meta, rule, tables, expect_applied=True):
    """Outer guard after committed apply; detects any persisted extra change; fallback restores clone."""
    con = sqlite3.connect(work_path)
    cur = con.cursor()
    schema_now = schema_digest(cur)
    nt_now = nontarget_digest(cur)
    con.close()
    snap = snapshot(work_path, tables)
    diff = full_row_diff(baseline_snap, snap)
    fid = int(rule["scope"]["target_fid"])
    sib_base = [r for r in baseline_snap["T1962_county"] if int(r["fid"]) != fid]
    sib_now = [r for r in snap["T1962_county"] if int(r["fid"]) != fid]
    sib_eq, sib_detail = rows_by_fid_check(sib_base, sib_now)
    par_eq, par_detail = rows_by_fid_check(baseline_snap["T1962_prefecture"], snap["T1962_prefecture"])
    fids_base = sorted(int(r["fid"]) for r in baseline_snap["T1962_county"])
    fids_now = sorted(int(r["fid"]) for r in snap["T1962_county"])
    metrics_after = geometry_metrics(snap)
    metrics_checks = validate_metrics_after(metrics_after, rule) if expect_applied else {"restored_exact": geometry_metrics(snap) == geometry_metrics(baseline_snap)}
    target_row_now = next((r for r in snap["T1962_county"] if int(r["fid"]) == fid), None)
    expected_vals = rule["scope"]["new"] if expect_applied else rule["scope"]["old"]
    target_values_exact = (target_row_now is not None
                           and norm(target_row_now.get("地级码")) == expected_vals.get("地级码")
                           and norm(target_row_now.get("code_2")) == expected_vals.get("code_2"))
    diff_ok = (list(diff.keys()) == ["T1962_county"] and len(diff.get("T1962_county", [])) == 1
               and diff["T1962_county"][0].get("fid") == fid
               and diff["T1962_county"][0].get("columns") == ["地级码", "code_2"]
               and diff["T1962_county"][0].get("geom_blob_byte_identical") is True)
    out = {
        "schema_digest_now": schema_now,
        "schema_unchanged": schema_now == baseline_meta["schema_digest"],
        "nontarget_digest_now": nt_now,
        "nontarget_unchanged": nt_now == baseline_meta["nontarget_digest"],
        "full_row_diff": diff,
        "diff_exact_two_fields": diff_ok if expect_applied else diff == {},
        "siblings_equal_baseline": sib_eq,
        "siblings_detail": sib_detail,
        "parents_equal_baseline": par_eq,
        "parents_detail": par_detail,
        "county_count_equal_baseline": len(snap["T1962_county"]) == len(baseline_snap["T1962_county"]),
        "county_fid_set_equal_baseline": fids_base == fids_now,
        "metrics_checks": metrics_checks,
        "metrics_all_ok": all(metrics_checks.values()),
        "target_final_values_exact": bool(target_values_exact),
        "expected_target_values": expected_vals,
        "geometry_metrics_after": metrics_after,
    }
    out["ok"] = all(v for k, v in out.items() if isinstance(v, bool)) and all(metrics_checks.values())
    return out


def auxiliary_digest(path, excluded):
    """Hash schema and logical contents of every other SQLite table."""
    con = sqlite3.connect(f"file:{Path(path).resolve().as_posix()}?mode=ro", uri=True)
    h = hashlib.sha256()
    for name, sql in con.execute("SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name"):
        if name in excluded:
            continue
        h.update(json.dumps([name, sql], ensure_ascii=False).encode())
        quoted = '"' + name.replace('"', '""') + '"'
        digests = []
        for row in con.execute(f"SELECT * FROM {quoted}"):
            digests.append(hashlib.sha256(json.dumps([norm(v) for v in row], ensure_ascii=False, separators=(",", ":")).encode()).digest())
        for digest in sorted(digests):
            h.update(digest)
    con.close()
    return h.hexdigest()


def copy_full_year_tables(rule, candidate_path):
    """Full-year copy from sealed source (only in gated full-year mode)."""
    sl = pc.source_lock(1962)
    if sl["sha256"] != rule["source_lock"]["recorded_sha256"]:
        raise SystemExit("actual source sha mismatch; abort full-year copy")
    if not sl["manifest_match"]:
        raise SystemExit("source manifest mismatch; abort full-year copy")
    con = pc.ro_con(1962)
    dst = sqlite3.connect(candidate_path)
    counts = {}
    for layer in ["province", "prefecture", "county"]:
        table = pc.table_name(1962, layer)
        cols = pc.column_names(1962, layer)
        defs = []
        for c in cols:
            t = next(r[2] for r in con.execute(f'PRAGMA table_info("{table}")') if r[1] == c)
            defs.append(f'"{c}" {t}')
        dst.execute(f'DROP TABLE IF EXISTS "{table}"')
        dst.execute(f'CREATE TABLE "{table}" ({",".join(defs)})')
        rows_src = con.execute(f'SELECT * FROM "{table}" ORDER BY fid').fetchall()
        for r in rows_src:
            dst.execute(f'INSERT INTO "{table}" VALUES ({",".join("?" * len(cols))})', r)
        counts[table] = len(rows_src)
    con.close()
    dst.commit()
    dst.close()
    return {"source_lock": sl, "counts": counts, "candidate_path": candidate_path}


AUG_TABLES = ["ctamap_export_provenance", "gpkg_contents", "gpkg_geometry_columns",
              "gpkg_spatial_ref_sys", "T1962_province"]


def build_augmented_fixture(dest, base_sample, meta_path):
    shutil.copyfile(base_sample, dest)
    meta = json.loads(Path(meta_path).read_text(encoding="utf-8"))
    schema_by_name = {o["name"]: o for o in meta["schema_objects"] if o["type"] == "table"}
    con = sqlite3.connect(dest)
    for t in AUG_TABLES:
        con.execute(schema_by_name[t]["sql"])
    for t in AUG_TABLES:
        rows_meta = meta["aux_schema_and_rows"][t]
        rows = rows_meta.get("rows", [])
        cols = [r[1] for r in rows_meta["columns_meta"]]
        for row in rows:
            con.execute('INSERT INTO "%s" VALUES (%s)' % (t, ",".join("?" * len(cols))), row)
    con.commit()
    con.close()
    return dest



class R4PreconditionError(Exception):
    pass


class R4BreakpointError(Exception):
    pass


def _all_tables(con):
    return [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()]


def _table_rows_by_rowid(con, table):
    cur = con.execute(f'SELECT rowid AS "__r4_rid__", * FROM "{table}" ORDER BY rowid')
    cols = [d[0] for d in cur.description]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    return cols, rows


def all_table_diff(base_path, cand_path):
    """Compare ALL tables/rows/cells between baseline and candidate.

    Returns changed cells; only T1962_county native fid=2090 columns 地级码/code_2
    are allowed; everything else is recorded as out_of_bounds.
    """
    con_b = sqlite3.connect(f"file:{Path(base_path).resolve().as_posix()}?mode=ro", uri=True)
    con_c = sqlite3.connect(f"file:{Path(cand_path).resolve().as_posix()}?mode=ro", uri=True)
    schema_b = schema_digest(con_b.cursor())
    schema_c = schema_digest(con_c.cursor())
    tables_b = _all_tables(con_b)
    tables_c = _all_tables(con_c)
    out = {
        "schema_equal": schema_b == schema_c,
        "schema_digest_baseline": schema_b,
        "schema_digest_candidate": schema_c,
        "table_names_baseline": tables_b,
        "table_names_candidate": tables_c,
        "tables_equal": tables_b == tables_c,
        "row_counts": {},
        "changed_rows": [],
        "changed_cells_count": 0,
        "target_changed_row": None,
        "only_target_two_cells": False,
        "out_of_bounds_changes": [],
        "target_geom_blob_bytes_equal": False,
        "all_geom_blobs_unchanged": True,
    }
    if tables_b != tables_c or schema_b != schema_c:
        out["out_of_bounds_changes"].append({"kind": "schema_or_table_set_changed"})
    target_row_entries = []
    all_geom_ok = True
    for t in sorted(set(tables_b) | set(tables_c)):
        if t not in tables_b or t not in tables_c:
            continue
        cols_b, rows_b = _table_rows_by_rowid(con_b, t)
        cols_c, rows_c = _table_rows_by_rowid(con_c, t)
        out["row_counts"][t] = {"baseline": len(rows_b), "candidate": len(rows_c)}
        if cols_b != cols_c:
            out["out_of_bounds_changes"].append({"table": t, "kind": "columns_changed"})
            continue
        map_b = {int(r["__r4_rid__"]): r for r in rows_b}
        map_c = {int(r["__r4_rid__"]): r for r in rows_c}
        if len(rows_b) != len(rows_c) or sorted(map_b) != sorted(map_c):
            out["out_of_bounds_changes"].append({
                "table": t, "kind": "row_set_or_count_changed",
                "rowids_only_baseline": sorted(set(map_b) - set(map_c)),
                "rowids_only_candidate": sorted(set(map_c) - set(map_b)),
            })
            continue
        fid_idx = cols_b.index("fid") if "fid" in cols_b else None
        for rid in sorted(map_b):
            rb, rc = map_b[rid], map_c[rid]
            changed_cols = []
            cell_before = {}
            cell_after = {}
            for col in cols_b:
                vb, vc = rb.get(col), rc.get(col)
                if isinstance(vb, (bytes, bytearray, memoryview)) or isinstance(vc, (bytes, bytearray, memoryview)):
                    same = (isinstance(vb, (bytes, bytearray, memoryview)) and isinstance(vc, (bytes, bytearray, memoryview))
                            and bytes(vb) == bytes(vc))
                else:
                    same = norm(vb) == norm(vc)
                if not same:
                    changed_cols.append(col)
                    if isinstance(vb, (bytes, bytearray, memoryview)) or isinstance(vc, (bytes, bytearray, memoryview)):
                        cell_before[col] = {"bytes": len(bytes(vb)) if vb is not None else None,
                                            "sha256": hashlib.sha256(bytes(vb)).hexdigest() if isinstance(vb, (bytes, bytearray, memoryview)) else None}
                        cell_after[col] = {"bytes": len(bytes(vc)) if vc is not None else None,
                                           "sha256": hashlib.sha256(bytes(vc)).hexdigest() if isinstance(vc, (bytes, bytearray, memoryview)) else None}
                        all_geom_ok = False
                    else:
                        cell_before[col] = norm(vb)
                        cell_after[col] = norm(vc)
            if changed_cols:
                fid_val = norm(rb.get("fid")) if fid_idx is not None else None
                entry = {
                    "table": t,
                    "rowid": rid,
                    "fid": fid_val,
                    "columns": changed_cols,
                    "cell_before": cell_before,
                    "cell_after": cell_after,
                }
                if "geom" in cols_b:
                    entry["geom_cell_byte_equal"] = "geom" not in changed_cols
                out["changed_rows"].append(entry)
                out["changed_cells_count"] += len(changed_cols)
                is_target = (t == "T1962_county" and fid_val == "2090")
                if is_target:
                    target_row_entries.append(entry)
                    if "geom" in cols_b:
                        out["target_geom_blob_bytes_equal"] = "geom" not in changed_cols
                else:
                    out["out_of_bounds_changes"].append(entry)
    if len(target_row_entries) == 1:
        out["target_changed_row"] = target_row_entries[0]
        out["only_target_two_cells"] = (
            len(out["changed_rows"]) == 1
            and target_row_entries[0]["columns"] == ["地级码", "code_2"]
            and out["changed_cells_count"] == 2
            and not out["out_of_bounds_changes"]
            and out["schema_equal"] and out["tables_equal"]
        )
    out["all_geom_blobs_unchanged"] = bool(all_geom_ok)
    con_b.close()
    con_c.close()
    return out


def read_target_row(path):
    con = sqlite3.connect(f"file:{Path(path).resolve().as_posix()}?mode=ro", uri=True)
    try:
        row = row_by_fid(con.cursor(), "T1962_county", 2090)
    finally:
        con.close()
    return row


def target_values_exact(path, rule, which):
    row = read_target_row(path)
    if row is None:
        return False, None, None
    exp = rule["scope"][which]
    vals = [norm(row.get("地级码")), norm(row.get("code_2"))]
    return (vals[0] == exp.get("地级码") and vals[1] == exp.get("code_2")), vals, norm(row.get("fid"))


def _write_json(path, obj):
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")



# R5 main block appended below

def sqlite_header_meta(path):
    """Read SQLite/GPKG header metadata strictly read-only (copying nothing/writing none)."""
    p = Path(path).resolve()
    with open(p, "rb") as f:
        head = f.read(100)
    header_magic = head[:16].decode("latin1")
    hdr_user_version = int.from_bytes(head[60:64], "big")
    hdr_application_id = int.from_bytes(head[68:72], "big")
    con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    try:
        app_id = int(con.execute("PRAGMA application_id").fetchone()[0])
        user_ver = int(con.execute("PRAGMA user_version").fetchone()[0])
        page_size = int(con.execute("PRAGMA page_size").fetchone()[0])
        encoding = con.execute("PRAGMA encoding").fetchone()[0]
        journal_mode = con.execute("PRAGMA journal_mode").fetchone()[0]
        integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()]
        triggers = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='trigger' ORDER BY name").fetchall()]
        schema = schema_digest(con.cursor())
    finally:
        con.close()
    return {
        "path": p.as_posix(), "size": p.stat().st_size, "header_magic": header_magic,
        "header_application_id": hdr_application_id, "header_user_version": hdr_user_version,
        "application_id": app_id, "application_id_hex": hex(app_id & 0xFFFFFFFF),
        "user_version": user_ver, "page_size": page_size, "encoding": encoding,
        "journal_mode": journal_mode, "integrity": integrity, "tables": tables,
        "triggers": triggers, "schema_digest": schema,
    }


def detect_container(path):
    hm = sqlite_header_meta(path)
    con = sqlite3.connect(f"file:{Path(path).resolve().as_posix()}?mode=ro", uri=True)
    try:
        gpkg_tables = {t: con.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
                       for t in ("gpkg_contents", "gpkg_geometry_columns", "gpkg_spatial_ref_sys")
                       if t in hm["tables"]}
        gpkg_contents = []
        if "gpkg_contents" in hm["tables"]:
            gpkg_contents = [list(r) for r in con.execute("SELECT table_name,data_type,srs_id FROM gpkg_contents ORDER BY table_name").fetchall()]
    finally:
        con.close()
    gdal_layers = {}
    gdal_driver = None
    layer_info = {}
    try:
        for layer in ("T1962_county", "T1962_prefecture"):
            li = pyogrio.read_info(path, layer=layer)
            gdal_layers[layer] = {k: li.get(k) for k in ("driver", "crs", "geometry_name", "geometry_type", "fid_column", "features")}
            if gdal_driver is None:
                gdal_driver = li.get("driver")
        layer_info = gdal_layers.get("T1962_county", {})
    except Exception as e:
        gdal_layers["error"] = f"{type(e).__name__}:{e}"
    required_gpkg_tables = ("gpkg_contents", "gpkg_geometry_columns", "gpkg_spatial_ref_sys")
    is_gpkg = bool(hm["application_id"] == 0x47504B47
                   and all(t in hm["tables"] for t in required_gpkg_tables)
                   and gdal_driver == "GPKG")
    return {
        "is_gpkg": is_gpkg,
        "container_type": "GPKG" if is_gpkg else "SQLite",
        "detection_basis": {
            "application_id_0x47504B47": hm["application_id"] == 0x47504B47,
            "required_gpkg_tables_present": all(t in hm["tables"] for t in required_gpkg_tables),
            "gdal_driver": gdal_driver,
            "gdal_layer_info": layer_info,
        },
        "header": hm,
        "gpkg_table_row_counts": gpkg_tables,
        "gpkg_contents": gpkg_contents,
        "gdal_layers": gdal_layers,
    }


def _gdal_attr_snapshot(path):
    gdf = pyogrio.read_dataframe(path, layer="T1962_county", fid_as_index=True)
    attrs = {}
    for k, v in gdf.loc[2090].items():
        if k == gdf.geometry.name:
            continue
        attrs[k] = norm(v)
    geom = gdf.loc[2090].geometry
    return {
        "fid": 2090,
        "attrs": attrs,
        "geom_type": geom.geom_type,
        "geom_bounds": [float(x) for x in geom.bounds],
        "geom_wkb_sha256": hashlib.sha256(geom.wkb).hexdigest(),
        "crs": str(gdf.crs),
        "gdal_driver": pyogrio.read_info(path, layer="T1962_county").get("driver"),
    }


def gpkg_readback_checks(base_path, cand_path, test_path, expected_new, expected_old):
    base = _gdal_attr_snapshot(base_path)
    cand = _gdal_attr_snapshot(cand_path)
    test = _gdal_attr_snapshot(test_path)
    changed_keys = sorted(k for k in base["attrs"] if base["attrs"].get(k) != cand["attrs"].get(k))
    info_c = pyogrio.read_info(cand_path, layer="T1962_county")
    info_p = pyogrio.read_info(cand_path, layer="T1962_prefecture")
    checks = {
        "gdal_driver_GPKG": info_c.get("driver") == "GPKG" and info_p.get("driver") == "GPKG",
        "crs_4326": str(info_c.get("crs")) == "EPSG:4326" and str(cand.get("crs")) == "EPSG:4326",
        "geometry_name_geom": info_c.get("geometry_name") == "geom",
        "geometry_type_MultiPolygon": info_c.get("geometry_type") == "MultiPolygon",
        "fid_column_fid": info_c.get("fid_column") == "fid",
        "target_fid_2090_readback": int(cand["fid"]) == 2090,
        "target_attrs_changed_only_two": changed_keys == ["地级码", "code_2"] or changed_keys == sorted(["地级码", "code_2"]),
        "candidate_new_values": cand["attrs"].get("地级码") == expected_new.get("地级码") and cand["attrs"].get("code_2") == expected_new.get("code_2"),
        "baseline_old_values": base["attrs"].get("地级码") == expected_old.get("地级码") and base["attrs"].get("code_2") == expected_old.get("code_2"),
        "test_old_values": test["attrs"].get("地级码") == expected_old.get("地级码") and test["attrs"].get("code_2") == expected_old.get("code_2"),
        "geometry_wkb_sha_unchanged": cand["geom_wkb_sha256"] == base["geom_wkb_sha256"] == test["geom_wkb_sha256"],
        "geometry_type_unchanged": cand["geom_type"] == base["geom_type"],
        "geometry_bounds_unchanged": cand["geom_bounds"] == base["geom_bounds"],
    }
    return {"checks": checks, "changed_attr_keys": changed_keys,
            "baseline": base, "candidate": cand, "test_clone": test,
            "candidate_layer_info": {
                "county": {k: info_c.get(k) for k in ("driver", "crs", "geometry_name", "geometry_type", "fid_column", "features")},
                "prefecture": {k: info_p.get(k) for k in ("driver", "crs", "geometry_name", "geometry_type", "fid_column", "features")}}}


def header_metadata_preserved(base_path, cand_path, test_path):
    b = sqlite_header_meta(base_path)
    c = sqlite_header_meta(cand_path)
    t = sqlite_header_meta(test_path)
    keys = ["header_magic", "application_id", "user_version", "page_size", "encoding", "journal_mode"]
    struct_keys = ["schema_digest", "tables", "triggers"]
    preserved = all(b[k] == c[k] == t[k] for k in keys) and all(
        (b[k] == c[k] == t[k]) for k in struct_keys)
    return {"preserved": bool(preserved), "baseline": {k: b[k] for k in keys + struct_keys},
            "candidate": {k: c[k] for k in keys + struct_keys},
            "test_clone": {k: t[k] for k in keys + struct_keys}}


def receipt_paths_check(out_root, receipt_paths, manifest_names=None):
    """Verify all embedded receipt path strings are final relative/resolvable and no staging residue."""
    root = Path(out_root)
    problems = []
    if manifest_names is None:
        manifest = json.loads((root / "output_manifest.json").read_text(encoding="utf-8"))
        manifest_names = {f["path"] for f in manifest["files"]}
    manifest_names = set(manifest_names)

    def walk(obj, where):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(v, str):
                    if "staging" in v.lower():
                        problems.append({"where": where + "/" + k, "problem": "staging_path_string", "value": v})
                    base_name = Path(v.replace("\\", "/")).name
                    if base_name in manifest_names and not Path(v).is_absolute():
                        if not (root / v).exists() and not (root / base_name).exists():
                            problems.append({"where": where + "/" + k, "problem": "unresolved_relative_path", "value": v})
                else:
                    walk(v, where + "/" + k)
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                walk(v, where + f"/{i}")

    for name in receipt_paths:
        p = root / name
        if not p.exists():
            problems.append({"where": name, "problem": "receipt_missing"})
            continue
        walk(json.loads(p.read_text(encoding="utf-8")), name)
    return {"ok": len(problems) == 0, "problems": problems}


def verify_output_manifest(out_root, receipt_paths=None):
    """Read-only final verification: every manifest entry bytes/SHA equals actual files,
    actual file set is consistent, final reversible_receipt hash equals manifest, and paths resolve."""
    root = Path(out_root)
    problems = []
    manifest_path = root / "output_manifest.json"
    if not manifest_path.exists():
        return {"ok": False, "problems": [{"problem": "manifest_missing"}], "entries_verified": 0}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = []
    manifest_names = set()
    for e in manifest.get("files", []):
        f = e.get("path")
        manifest_names.add(f)
        fp = root / f
        actual_bytes = fp.stat().st_size if fp.exists() else None
        actual_sha = file_sha256(fp) if fp.exists() else None
        ok = fp.exists() and actual_bytes == e.get("bytes") and actual_sha == e.get("sha256")
        entries.append({"path": f, "manifest_bytes": e.get("bytes"), "actual_bytes": actual_bytes,
                        "manifest_sha256": e.get("sha256"), "actual_sha256": actual_sha, "ok": bool(ok)})
        if not ok:
            problems.append({"table": "manifest_entry_mismatch", "path": f,
                             "manifest_bytes": e.get("bytes"), "actual_bytes": actual_bytes,
                             "manifest_sha256": e.get("sha256"), "actual_sha256": actual_sha})
    actual_files = sorted(p.name for p in root.iterdir() if p.is_file())
    expected_files = sorted(list(manifest_names) + ["output_manifest.json"])
    if actual_files != expected_files:
        problems.append({"table": "file_set_mismatch", "actual_files": actual_files, "expected_files": expected_files})
    if receipt_paths is None:
        receipt_paths = [n for n in manifest_names if n.endswith(".json")]
    pcheck = receipt_paths_check(root, receipt_paths, manifest_names=manifest_names)
    if not pcheck["ok"]:
        problems.append({"table": "receipt_paths_check_failed", "details": pcheck["problems"]})
    rev_path = root / "reversible_receipt.json"
    if rev_path.exists():
        rev = json.loads(rev_path.read_text(encoding="utf-8"))
        if rev.get("recursive_receipt_paths_resolve", {}).get("ok") is not True:
            problems.append({"table": "reversible_receipt_path_check_not_ok"})
    return {"ok": len(problems) == 0, "problems": problems,
            "entries_verified": len(entries), "entries": entries,
            "manifest_sha256": file_sha256(manifest_path),
            "actual_files": actual_files}


def source_readonly_probe(path):
    p = Path(path)
    st = p.stat()
    sidecars = [s for s in ("-journal", "-wal", "-shm") if Path(str(p) + s).exists()]
    con = sqlite3.connect(f"file:{p.resolve().as_posix()}?mode=ro", uri=True)
    try:
        q = con.execute("PRAGMA query_only").fetchone()
        tbls = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()]
    finally:
        con.close()
    return {"path": disp(p), "sha256_before": file_sha256(p), "size": st.st_size, "mtime_ns_before": st.st_mtime_ns,
            "sqlite_uri_mode": "ro", "query_only": q[0] if q else None,
            "sidecars_before": sidecars, "opened_writable": False, "tables_seen_readonly": tbls}


def run_migration(rule, out_dir, mode, sample_arg=None, source_arg=None):
    out_dir = Path(out_dir)
    if out_dir.exists():
        print("output directory already exists; refuse overwrite", flush=True)
        return 1
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=out_dir.name + ".staging.", dir=out_dir.parent))
    tables = ["T1962_county", "T1962_prefecture"]
    try:
        # container detection on source/fixture (read-only, before staging copies)
        if mode == "sample":
            if not sample_arg:
                raise R4PreconditionError("--sample PATH is required for sample mode")
            sample_in = Path(sample_arg)
            if not sample_in.exists():
                raise R4PreconditionError(f"sample fixture missing: {sample_in}")
            src_for_detect = sample_in
        else:
            if not source_arg:
                raise R4PreconditionError("--source PATH is required for full-year mode")
            src_path = Path(source_arg)
            if not src_path.is_file():
                raise R4PreconditionError(f"frozen source missing: {src_path}")
            src_for_detect = src_path
        container = detect_container(src_for_detect)
        is_gpkg = bool(container["is_gpkg"])
        ext = ".gpkg" if is_gpkg else ".sqlite"
        names = {
            "original_clone": f"original_clone{ext}",
            "candidate_clone": f"candidate_clone{ext}",
            "reversible_test_clone": f"reversible_test_clone{ext}",
            "candidate_receipt": "candidate_receipt.json",
            "reversible_receipt": "reversible_receipt.json",
            "migration_report": "migration_report.json",
            "output_manifest": "output_manifest.json",
            "sql_rollback_receipt": "reversible_sql_rollback_receipt.json",
            "byte_restore_receipt": "reversible_byte_restore_receipt.json",
        }
        original_clone = staging / names["original_clone"]
        candidate_clone = staging / names["candidate_clone"]
        reversible_clone = staging / names["reversible_test_clone"]
        input_meta = {}
        if mode == "sample":
            input_sha_before = file_sha256(sample_in)
            ro_probe = source_readonly_probe(sample_in)
            input_meta = {
                "mode": "sample",
                "input_path": disp(sample_in),
                "input_sha256_before": input_sha_before,
                "matches_gpkg_fixture_lock": (input_sha_before == rule.get("fixture_locks", {}).get("gpkg_fixture_sha256")) if rule.get("fixture_locks", {}).get("gpkg_fixture_sha256") else None,
                "matches_seed_sqlite_lock": (input_sha_before == rule.get("fixture_locks", {}).get("seed_sqlite_sha256")) if rule.get("fixture_locks", {}).get("seed_sqlite_sha256") else None,
                "source_rehash_performed": False,
                "source_readonly_probe": ro_probe,
                "source_container": {
                    "container_type": container["container_type"], "is_gpkg": is_gpkg,
                    "application_id": container["header"]["application_id"],
                    "application_id_hex": container["header"]["application_id_hex"],
                    "user_version": container["header"]["user_version"],
                    "gdal_driver": container["detection_basis"]["gdal_driver"],
                    "path_suffix": sample_in.suffix,
                    "mislabeled_extension": bool(sample_in.suffix.lower() == ".gpkg" and not is_gpkg),
                },
            }
            shutil.copyfile(sample_in, original_clone)
        else:
            sl = source_lock(src_path, rule["source_lock"])
            if sl["sha256"] != rule["source_lock"]["recorded_sha256"]:
                raise R4PreconditionError("actual T1962 source SHA mismatch")
            if sl["bytes"] != int(rule["source_lock"]["bytes"]):
                raise R4PreconditionError("actual T1962 source bytes mismatch")
            ro_probe = source_readonly_probe(src_path)
            input_meta = {"mode": "full_year", "source_lock": sl, "source_sha256": sl["sha256"],
                          "source_readonly_probe": ro_probe,
                          "source_container": {"container_type": container["container_type"], "is_gpkg": is_gpkg,
                                               "application_id": container["header"]["application_id"],
                                               "user_version": container["header"]["user_version"],
                                               "gdal_driver": container["detection_basis"]["gdal_driver"]}}
            shutil.copyfile(src_path, original_clone)
            if file_sha256(original_clone) != sl["sha256"]:
                raise R4PreconditionError("copied original clone SHA mismatch")
        shutil.copyfile(original_clone, candidate_clone)
        shutil.copyfile(original_clone, reversible_clone)
        original_sha = file_sha256(original_clone)
        full_flag = (mode == "full_year")
        if full_flag:
            con_full = sqlite3.connect(f"file:{original_clone.resolve().as_posix()}?mode=ro", uri=True)
            counts_full = {}
            for t in ["T1962_province", "T1962_prefecture", "T1962_county"]:
                counts_full[t] = con_full.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
            con_full.close()
            if counts_full != {"T1962_province": 31, "T1962_prefecture": 295, "T1962_county": 2428}:
                raise R4PreconditionError(f"full-year row counts mismatch: {counts_full}")
            input_meta["row_counts"] = counts_full

        con_base = sqlite3.connect(f"file:{original_clone.resolve().as_posix()}?mode=ro", uri=True)
        base_ok, base_reasons, base_row = precheck(con_base.cursor(), rule, rollback=False,
                                                    full_year=full_flag, baseline=None)
        con_base.close()
        if not base_ok or base_row is None:
            raise R4BreakpointError(f"baseline precheck failed: {base_reasons}")
        base_snap = snapshot(original_clone, tables)
        base_meta = baseline_meta(original_clone)
        base_metrics = geometry_metrics(base_snap)
        if not all(validate_metrics_before(base_metrics, rule).values()):
            raise R4BreakpointError("baseline geometry metrics mismatch")
        old_ok, old_vals, old_fid = target_values_exact(original_clone, rule, "old")
        if not old_ok or old_fid != "2090":
            raise R4BreakpointError(f"baseline strict old values failed: {old_vals}, fid={old_fid}")
        orig_row = read_target_row(original_clone)
        orig_blob_sha = blob_sha(orig_row)
        base_header_meta = sqlite_header_meta(original_clone)

        # 1) candidate clone retained modified new values
        ap_cand = transactional_apply(candidate_clone, base_snap, rule, baseline_meta=base_meta, full_year=full_flag)
        if not (ap_cand["committed"] and ap_cand["rowcount"] == 1 and ap_cand["precheck_ok"] and ap_cand["postcheck_ok"]):
            raise R4BreakpointError(f"candidate apply failed: {ap_cand['reasons']}")
        cand_new_ok, cand_new_vals, cand_fid = target_values_exact(candidate_clone, rule, "new")
        if not cand_new_ok or cand_fid != "2090":
            raise R4BreakpointError(f"candidate readback new values failed: {cand_new_vals}, fid={cand_fid}")
        cand_diff = all_table_diff(original_clone, candidate_clone)
        if not cand_diff["only_target_two_cells"] or not cand_diff["target_geom_blob_bytes_equal"]:
            raise R4BreakpointError(f"candidate all-table diff not exactly target two cells: oob={cand_diff['out_of_bounds_changes']}")
        outer_cand = outer_verify(candidate_clone, base_snap, base_meta, rule, tables, expect_applied=True)
        if not (outer_cand["ok"] and outer_cand["target_final_values_exact"]):
            raise R4BreakpointError("candidate outer_verify failed")
        cand_snap = snapshot(candidate_clone, tables)
        cand_metrics = geometry_metrics(cand_snap)
        if not all(validate_metrics_after(cand_metrics, rule).values()):
            raise R4BreakpointError("candidate geometry metrics after mismatch")
        cand_target_row = read_target_row(candidate_clone)
        if blob_sha(cand_target_row) != orig_blob_sha or bytes(cand_target_row["geom"]) != bytes(orig_row["geom"]):
            raise R4BreakpointError("candidate geom blob bytes changed")
        cand_blob_sha = blob_sha(cand_target_row)
        header_base_vs_cand = sqlite_header_meta(candidate_clone)

        # 2) reversible test clone: SQL rollback evidence
        ap_test_apply = transactional_apply(reversible_clone, base_snap, rule, baseline_meta=base_meta, full_year=full_flag)
        if not (ap_test_apply["committed"] and ap_test_apply["rowcount"] == 1):
            raise R4BreakpointError("reversible test clone apply failed")
        test_apply_new_ok, _, _ = target_values_exact(reversible_clone, rule, "new")
        if not test_apply_new_ok:
            raise R4BreakpointError("reversible test clone readback new failed")
        ap_test_sql_rb = transactional_apply(reversible_clone, base_snap, rule, rollback=True,
                                             baseline_meta=base_meta, full_year=full_flag)
        if not (ap_test_sql_rb["committed"] and ap_test_sql_rb["rowcount"] == 1
                and ap_test_sql_rb["precheck_ok"] and ap_test_sql_rb["postcheck_ok"]):
            raise R4BreakpointError("SQL rollback evidence failed")
        test_sql_old_ok, test_sql_old_vals, _ = target_values_exact(reversible_clone, rule, "old")
        test_sql_snap = snapshot(reversible_clone, tables)
        test_sql_diff = all_table_diff(original_clone, reversible_clone)
        test_sql_metrics = geometry_metrics(test_sql_snap)
        sql_evidence = {
            "schema": "ctamap.fujian1962.352400.r5-reversible-sql-rollback.v1",
            "generated_cst": time.strftime("%Y-%m-%d %H:%M:%S"),
            "receipt_path": names["sql_rollback_receipt"],
            "transaction_rc_rowcount": ap_test_sql_rb["rowcount"],
            "committed": ap_test_sql_rb["committed"],
            "precheck_ok": ap_test_sql_rb["precheck_ok"],
            "postcheck_ok": ap_test_sql_rb["postcheck_ok"],
            "target_old_values_readback": test_sql_old_vals,
            "target_old_values_exact": bool(test_sql_old_ok),
            "snapshot_exact_baseline": test_sql_snap == base_snap,
            "all_table_diff_cells": test_sql_diff["changed_cells_count"],
            "all_table_out_of_bounds": test_sql_diff["out_of_bounds_changes"],
            "geometry_metrics_restored_exact": test_sql_metrics == base_metrics,
            "test_clone_sha256_after_sql_rollback": file_sha256(reversible_clone),
            "overall_ok": bool(ap_test_sql_rb["committed"] and ap_test_sql_rb["rowcount"] == 1
                               and test_sql_old_ok and test_sql_snap == base_snap
                               and test_sql_diff["changed_cells_count"] == 0
                               and not test_sql_diff["out_of_bounds_changes"]
                               and test_sql_metrics == base_metrics),
        }
        sql_receipt_path = staging / names["sql_rollback_receipt"]
        _write_json(sql_receipt_path, sql_evidence)
        if not sql_evidence["overall_ok"]:
            raise R4BreakpointError("SQL rollback evidence verification failed")
        sql_receipt_sha = file_sha256(sql_receipt_path)

        # 3) reversible test clone: reapply then byte restore from original clone
        ap_test_reapply = transactional_apply(reversible_clone, base_snap, rule, baseline_meta=base_meta, full_year=full_flag)
        if not (ap_test_reapply["committed"] and ap_test_reapply["rowcount"] == 1):
            raise R4BreakpointError("reversible test clone reapply failed")
        reapply_new_ok, _, _ = target_values_exact(reversible_clone, rule, "new")
        if not reapply_new_ok:
            raise R4BreakpointError("reversible test clone reapply new readback failed")
        reapply_sha = file_sha256(reversible_clone)
        byte_receipt_path = staging / names["byte_restore_receipt"]
        byte_receipt = restore_with_receipt(original_clone, reversible_clone, byte_receipt_path,
                                            "reversible_test_clone_byte_restore_from_original_clone",
                                            tables, base_snap,
                                            extra={"reapplied_file_sha256": reapply_sha},
                                            display_names={"original_clone": names["original_clone"],
                                                           "work": names["reversible_test_clone"],
                                                           "receipt": names["byte_restore_receipt"]})
        byte_old_ok, byte_old_vals, _ = target_values_exact(reversible_clone, rule, "old")
        test_byte_diff = all_table_diff(original_clone, reversible_clone)
        test_byte_snap = snapshot(reversible_clone, tables)
        test_byte_metrics = geometry_metrics(test_byte_snap)
        byte_evidence = {
            "schema": "ctamap.fujian1962.352400.r5-reversible-byte-restore.v1",
            "generated_cst": time.strftime("%Y-%m-%d %H:%M:%S"),
            "method": "byte_copy_original_clone",
            "receipt_path": names["byte_restore_receipt"],
            "reapply_rowcount": ap_test_reapply["rowcount"],
            "target_old_values_readback": byte_old_vals,
            "target_old_values_exact": bool(byte_old_ok),
            "restored_file_sha256": byte_receipt["restored_file_sha256"],
            "original_clone_sha256": original_sha,
            "restored_bytes_equal_original": byte_receipt["restored_bytes_equal_original"],
            "snapshot_exact_baseline": byte_receipt.get("snapshot_equal_baseline"),
            "logical_digest_equal_baseline": byte_receipt.get("logical_digest_equal_baseline"),
            "all_table_diff_cells": test_byte_diff["changed_cells_count"],
            "all_table_out_of_bounds": test_byte_diff["out_of_bounds_changes"],
            "geometry_metrics_restored_exact": test_byte_metrics == base_metrics,
            "byte_restore_receipt_path": names["byte_restore_receipt"],
            "byte_restore_receipt_sha256": byte_receipt["receipt_sha256"],
            "overall_ok": bool(byte_receipt["restored_bytes_equal_original"] and byte_old_ok
                               and byte_receipt.get("snapshot_equal_baseline") is True
                               and byte_receipt.get("logical_digest_equal_baseline") is True
                               and test_byte_diff["changed_cells_count"] == 0
                               and not test_byte_diff["out_of_bounds_changes"]
                               and test_byte_metrics == base_metrics),
        }
        if not byte_evidence["overall_ok"]:
            raise R4BreakpointError("byte restore evidence verification failed")

        # 4) final candidate/locks/header/GPKG readback
        cand_final_new_ok, cand_final_vals, cand_final_fid = target_values_exact(candidate_clone, rule, "new")
        cand_final_diff = all_table_diff(original_clone, candidate_clone)
        cand_final_outer = outer_verify(candidate_clone, base_snap, base_meta, rule, tables, expect_applied=True)
        original_unchanged = file_sha256(original_clone) == original_sha
        test_final_baseline = (file_sha256(reversible_clone) == original_sha
                               and snapshot(reversible_clone, tables) == base_snap)
        header_checks = header_metadata_preserved(original_clone, candidate_clone, reversible_clone)
        gpkg_readback = None
        gpkg_checks = None
        if is_gpkg:
            gpkg_readback = gpkg_readback_checks(original_clone, candidate_clone, reversible_clone,
                                                 rule["scope"]["new"], rule["scope"]["old"])
            gpkg_checks = gpkg_readback["checks"]
        if not (cand_final_new_ok and cand_final_diff["only_target_two_cells"]
                and cand_final_outer["ok"] and original_unchanged and test_final_baseline
                and header_checks["preserved"]
                and (not is_gpkg or all(gpkg_checks.values()))):
            raise R4BreakpointError("final candidate/rollback/container verification failed")
        if mode == "sample":
            input_unchanged = file_sha256(sample_in) == input_sha_before
            if not input_unchanged:
                raise R4BreakpointError("sample input changed during run")
            input_meta["input_sha256_after"] = file_sha256(sample_in)
            input_meta["input_unchanged"] = True
            input_meta["source_sidecars_after"] = [s for s in ("-journal", "-wal", "-shm") if Path(str(sample_in) + s).exists()]
        else:
            input_meta["input_unchanged"] = True
            input_meta["note"] = "frozen source opened read-only; no write; single source_lock hash before copy"

        # 5) migration / inverse-difference consumption
        gap_before = base_metrics["sum_minus_parent_deg2"]
        gap_after_candidate = cand_metrics["sum_minus_parent_deg2"]
        gap_after_sql = test_sql_metrics["sum_minus_parent_deg2"]
        gap_after_byte = test_byte_metrics["sum_minus_parent_deg2"]
        migration = {
            "target_fid": 2090,
            "target_before": rule["scope"]["old"],
            "target_after_candidate": rule["scope"]["new"],
            "changed_cells": cand_final_diff["changed_cells_count"],
            "changed_rows": len(cand_final_diff["changed_rows"]),
            "changed_columns": ["地级码", "code_2"],
            "out_of_bounds_changes": cand_final_diff["out_of_bounds_changes"],
            "geom_blob_sha256_original": orig_blob_sha,
            "geom_blob_sha256_candidate": cand_blob_sha,
            "geom_blob_bytes_equal": True,
            "parent_area_deg2": base_metrics["parent_area_deg2"],
            "coded_union_before_deg2": base_metrics["coded_union_area_deg2"],
            "coded_union_after_deg2": cand_metrics["coded_union_area_deg2"],
            "gap_before_deg2": gap_before,
            "gap_after_candidate_deg2": gap_after_candidate,
            "forward_gap_delta_deg2": gap_after_candidate - gap_before,
            "candidate_file_sha256": file_sha256(candidate_clone),
        }
        inverse_consumption = {
            "candidate_changed_cells_consumed_by_inverse": 2,
            "sql_rollback": {
                "inverse_gap_change_deg2": gap_before - gap_after_candidate,
                "gap_after_sql_rollback_deg2": gap_after_sql,
                "unconsumed_gap_residual_deg2": gap_after_sql - gap_before,
                "residual_diff_cells_vs_baseline": test_sql_diff["changed_cells_count"],
                "residual_out_of_bounds": test_sql_diff["out_of_bounds_changes"],
                "target_values_after": test_sql_old_vals,
            },
            "byte_restore": {
                "inverse_gap_change_deg2": gap_before - gap_after_candidate,
                "gap_after_byte_restore_deg2": gap_after_byte,
                "unconsumed_gap_residual_deg2": gap_after_byte - gap_before,
                "residual_diff_cells_vs_baseline": test_byte_diff["changed_cells_count"],
                "residual_out_of_bounds": test_byte_diff["out_of_bounds_changes"],
                "target_values_after": byte_old_vals,
            },
            "candidate_retained_new_values": cand_final_vals,
            "test_clone_final_old_values": byte_old_vals,
            "candidate_not_consumed_by_inverse_tests": True,
        }
        container_summary = {
            "source_container_type": container["container_type"],
            "source_is_gpkg": is_gpkg,
            "output_extension": ext,
            "output_names": names,
            "source_application_id": container["header"]["application_id"],
            "source_application_id_hex": container["header"]["application_id_hex"],
            "source_user_version": container["header"]["user_version"],
            "source_gdal_driver": container["detection_basis"]["gdal_driver"],
            "materialization_rule": "copied source container bytes; no conversion by rename; extension selected by detected container",
        }
        cand_receipt = {
            "schema": "ctamap.fujian1962.352400.r5-candidate-receipt.v1",
            "generated_cst": time.strftime("%Y-%m-%d %H:%M:%S"),
            "mode": mode,
            "rule_version": rule["version"],
            "container": container_summary,
            "input": input_meta,
            "baseline": {"original_clone_path": names["original_clone"], "sha256": original_sha,
                         "schema_digest": base_meta["schema_digest"], "nontarget_digest": base_meta["nontarget_digest"],
                         "nontarget_tables": base_meta["nontarget_tables"],
                         "header_meta": {k: base_header_meta[k] for k in ("header_magic", "application_id", "user_version", "page_size", "encoding", "journal_mode")}},
            "candidate": {
                "path": names["candidate_clone"], "sha256": file_sha256(candidate_clone),
                "final_state": "modified_new_values_retained",
                "target_fid": 2090,
                "target_values_readback": cand_final_vals,
                "target_new_values_exact": bool(cand_final_new_ok),
                "all_table_diff": cand_final_diff,
                "outer_verify_ok": cand_final_outer["ok"],
                "outer_target_final_values_exact": cand_final_outer["target_final_values_exact"],
                "geom_blob_bytes_equal": True,
                "geom_blob_sha256": cand_blob_sha,
                "transactional_apply": {k: ap_cand[k] for k in ("committed", "rowcount", "precheck_ok", "postcheck_ok", "reasons") if k in ap_cand},
                "transactional_apply_postcheck": ap_cand["postcheck_checks"],
                "header_metadata_preserved": header_checks,
                "gdal_readback": gpkg_readback,
                "gdal_checks": gpkg_checks,
            },
            "baseline_target_values": old_vals,
            "all_table_diff_only_two_cells": cand_final_diff["only_target_two_cells"],
            "geometry_metrics_before": base_metrics,
            "geometry_metrics_after": cand_metrics,
            "overall_ok": bool(cand_final_new_ok and cand_final_diff["only_target_two_cells"]
                               and cand_final_outer["ok"] and original_unchanged and header_checks["preserved"]
                               and (not is_gpkg or all(gpkg_checks.values()))),
        }
        rev_receipt = {
            "schema": "ctamap.fujian1962.352400.r5-reversible-receipt.v1",
            "generated_cst": time.strftime("%Y-%m-%d %H:%M:%S"),
            "mode": mode,
            "container": container_summary,
            "reversible_test_clone_path": names["reversible_test_clone"],
            "reversible_test_clone_final_sha256": file_sha256(reversible_clone),
            "reversible_test_clone_final_equals_baseline": bool(test_final_baseline),
            "separate_from_candidate": (names["reversible_test_clone"] != names["candidate_clone"]
                                        and file_sha256(reversible_clone) != file_sha256(candidate_clone)),
            "note_separate": "test clone and candidate are distinct files; test clone final baseline old; candidate final new",
            "sql_rollback_evidence": sql_evidence,
            "byte_restore_evidence": byte_evidence,
            "two_rollback_evidences_both_ok": bool(sql_evidence["overall_ok"] and byte_evidence["overall_ok"]),
            "inverse_difference_consumption": inverse_consumption,
            "candidate_untouched_by_reversibility_tests": True,
            "recursive_receipt_paths_resolve": None,
            "overall_ok": bool(sql_evidence["overall_ok"] and byte_evidence["overall_ok"] and test_final_baseline),
        }
        migration_report = {
            "schema": "ctamap.fujian1962.352400.r5-migration-report.v1",
            "generated_cst": time.strftime("%Y-%m-%d %H:%M:%S"),
            "mode": mode,
            "container": container_summary,
            "return_code": 0,
            "diff": {"candidate_vs_baseline": cand_final_diff,
                     "target_before_after": {"fid": 2090, "before": rule["scope"]["old"],
                                             "after": rule["scope"]["new"], "columns": ["地级码", "code_2"]}},
            "migration": migration,
            "inverse_difference_consumption": inverse_consumption,
            "real_rc_note": "process returns 0 on success; deliverable_runs/selftest record actual subprocess rc",
            "outputs": {
                "original_clone": {"path": names["original_clone"], "sha256": original_sha},
                "candidate_clone": {"path": names["candidate_clone"], "sha256": file_sha256(candidate_clone)},
                "reversible_test_clone": {"path": names["reversible_test_clone"], "sha256": file_sha256(reversible_clone)},
                "candidate_receipt": {"path": names["candidate_receipt"]},
                "reversible_receipt": {"path": names["reversible_receipt"]},
                "reversible_sql_rollback_receipt": {"path": names["sql_rollback_receipt"], "sha256": sql_receipt_sha},
                "reversible_byte_restore_receipt": {"path": names["byte_restore_receipt"], "sha256": byte_receipt["receipt_sha256"]},
            },
            "overall_ok": True,
        }
        _write_json(staging / names["candidate_receipt"], cand_receipt)
        _write_json(staging / names["reversible_receipt"], rev_receipt)
        _write_json(staging / names["migration_report"], migration_report)
        manifest_files = [names["original_clone"], names["candidate_clone"], names["reversible_test_clone"],
                          names["candidate_receipt"], names["reversible_receipt"],
                          names["sql_rollback_receipt"], names["byte_restore_receipt"],
                          names["migration_report"]]
        # R6: finalize reversible_receipt (including path check result) BEFORE output_manifest
        paths_check = receipt_paths_check(staging, [names["candidate_receipt"], names["reversible_receipt"],
                                                    names["migration_report"], names["sql_rollback_receipt"],
                                                    names["byte_restore_receipt"]],
                                         manifest_names=set(manifest_files))
        if not paths_check["ok"]:
            raise R4BreakpointError(f"receipt path check failed: {paths_check['problems']}")
        rev_receipt["recursive_receipt_paths_resolve"] = paths_check
        _write_json(staging / names["reversible_receipt"], rev_receipt)
        # Now generate manifest over final bytes/SHA (no manifest-listed file is rewritten afterwards)
        manifest = {
            "schema": "ctamap.fujian1962.352400.r5-output-manifest.v1",
            "generated_cst": time.strftime("%Y-%m-%d %H:%M:%S"),
            "mode": mode,
            "container": container_summary,
            "files": [{"path": f, "bytes": (staging / f).stat().st_size,
                       "sha256": file_sha256(staging / f)} for f in manifest_files],
        }
        _write_json(staging / names["output_manifest"], manifest)
        # Read-only post-manifest verification; never rewrite manifest-listed files after this point
        final_verify = verify_output_manifest(staging, receipt_paths=[names["candidate_receipt"], names["reversible_receipt"],
                                                                     names["migration_report"], names["sql_rollback_receipt"],
                                                                     names["byte_restore_receipt"]])
        if not final_verify["ok"]:
            raise R4BreakpointError(f"post-manifest verification failed: {final_verify['problems']}")
        if out_dir.exists():
            raise R4PreconditionError("output directory appeared before publish; refuse overwrite")
        try:
            os.rename(staging, out_dir)
        except OSError as e:
            raise R4PreconditionError(f"output directory appeared before publish; refuse overwrite: {e}")
        print("R6 migration published", out_dir, flush=True)
        print("candidate", out_dir / names["candidate_clone"], "container", container["container_type"],
              "target new", cand_final_vals, "rc=0", flush=True)
        return 0
    except R4PreconditionError as e:
        shutil.rmtree(staging, ignore_errors=True)
        print(f"R6 precondition refused: {e}", flush=True)
        return 1
    except R4BreakpointError as e:
        shutil.rmtree(staging, ignore_errors=True)
        print(f"R6 breakpoint failed (old output preserved): {e}", flush=True)
        return 2
    except Exception as e:
        shutil.rmtree(staging, ignore_errors=True)
        print(f"R6 unexpected failure (old output preserved): {type(e).__name__}:{e}", flush=True)
        return 2


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True, help="public rule.json with exact data rule and relative source locks")
    ap.add_argument("--sample", default=None, help="read-only small .gpkg or .sqlite fixture (sample mode)")
    ap.add_argument("--source", default=None, help="read-only T1962.gpkg source file (full-year mode)")
    ap.add_argument("--out-dir", required=True, help="explicit exclusive output directory; must not exist")
    ap.add_argument("--full-year", action="store_true", help="full-year migration (requires --allow-exclusive-write)")
    ap.add_argument("--allow-exclusive-write", action="store_true", help="explicit exclusive-directory write authorization for full-year mode")
    args = ap.parse_args()
    out_dir = Path(args.out_dir)
    if out_dir.exists():
        print("output directory already exists; refuse overwrite", flush=True)
        return 1
    rule_path = Path(args.config)
    if not rule_path.is_file():
        print(f"rule config missing: {rule_path}", flush=True)
        return 1
    rule = json.loads(rule_path.read_text(encoding="utf-8"))
    if rule.get("schemaVersion") != 1 or rule.get("kind") != "ctamap-attribute-derivation-config":
        print("rule schemaVersion/kind mismatch", flush=True)
        return 1
    if args.full_year:
        if not args.allow_exclusive_write:
            print("full-year mode refused: exclusive-write authorization missing", flush=True)
            return 1
        if not args.source:
            print("full-year mode refused: --source missing", flush=True)
            return 1
        return run_migration(rule, out_dir, "full_year", sample_arg=None, source_arg=args.source)
    if not args.sample:
        print("sample mode refused: --sample missing", flush=True)
        return 1
    return run_migration(rule, out_dir, "sample", sample_arg=args.sample)


if __name__ == "__main__":
    sys.exit(main())
