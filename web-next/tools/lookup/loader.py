#!/usr/bin/env python -I -B -X utf8
"""loader-r3 : INDEPENDENT, READ-ONLY revisions loader (audited rebuild; r3).

All paths relative / caller-supplied (no absolute / no K: hard-code).
Fixes over r2:
  * selftest negatives use TemporaryDirectory real wrong bytes + rewritten
    sidecar (no host path dependency; works cross-machine).
  * selftest asserts v_resolved_feature labels 1971-79: 9 Heihe, 9 Yichun,
    1 Chizhou (G13); and R2 20 parents + 76 registry have NO fake catalog id.
  * v_resolved_feature JOINs also require feature_id equality (49 / 2371 consistent).
  * v_r2_registry_76 dropped the wrong `OR b.fid=r.r2_fid`.

Differences from the earlier loader (which the independent audit found could not
tell a re-signed/foreign lookup apart):
  * HARD-BINDS the official lookup DB by SHA-256
      371817fcb7067148f0391d8903f591baf23f6a8af0932e84ab9c421344b37d6b
    in addition to checking its `.sha256` sidecar. If either disagrees, or the
    sidecar is missing, or the DB was re-signed/foreign -> CLEAN REFUSAL.
  * NO cross-call hash cache: the SHA is recomputed every process; we never reuse
    a value keyed by path/mtime (a re-signed file with same mtime still fails).
  * Does NOT modify the old loader, the lookup DB, or any signed data.
  * feature_id 补足: tables in the lookup that lack a feature_id (r2_carrier_parent,
    r2_registry_76) are JOINed to the signed catalog by (year, level, nativeFid)
    to surface the catalog feature_id in the views (R2-only rows correctly NULL).
  * G12 label is keyed by the 9 EXACT Heihe feature_ids (never by code 232800),
    so Yichun (same 232800 code) is explicitly NOT labelled as a Heihe correction.
  * Self-test: `--selftest` runs positive + negative cases (wrong SHA, missing
    sidecar, foreign lookup, G12/Yichun separation) and prints PASS/FAIL.

Usage (portable):
  python -I -B -X utf8 loader.py --catalog <signed 8ccc> \
      [--lookup <lookup.sqlite>] --q "SELECT ... " [--limit N --offset N] [--out new.json]
  python -I -B -X utf8 loader.py --catalog <signed 8ccc> --demo
  python -I -B -X utf8 loader.py --catalog <signed 8ccc> --selftest

Only SELECT/WITH is allowed; TEMP views are created first, PRAGMA query_only last;
no arbitrary write / attach surface; `--out` is exclusive-create ('x').
"""
import argparse
import hashlib
import io
import json
import os
import sqlite3
import sys
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

# ---- signed / official constraints (hard-coded) ----
SHA8 = "8cccfb22df666ce3e15642d91e447171b1c7d65a5074af50018785e9d12ad739"
LOOKUP_SHA = "371817fcb7067148f0391d8903f591baf23f6a8af0932e84ab9c421344b37d6b"
# the 9 EXACT Heihe 1971-79 prefecture feature_ids (from the corrections overlay);
# Yichun shares code 232800 but is NOT in this set.
HEIHE_G12_FEATURE_IDS = {
    "733a60b8d434e598337f6952313bd486ce15bd6006442d125fe7d0b358f16327",  # 1971 fid87
    "194b018a40bef24ad7dee14c1e46e8553fc601a022b0f3e5752f9aa410f5da3f",  # 1972 fid86
    "e03ab32fb6284ec5453dbaefc73c4a28e38ead855f09a09e3289b1e4d302e4db",  # 1973 fid75
    "fb11ed89b960cee836f2a50608e59fa34287297f74400d42919e95a76a229a0e",  # 1974 fid76
    "e8fea1938ad241ba712cb5248cd7e96c0e190f697d4858b903f7fa40a28b42eb",  # 1975 fid76
    "ee5769ab1efdb73fa4f0554e6620c0d5ccb8ea94edfc74df7509c26d9f68ad1b",  # 1976 fid77
    "b492a942d6b218d8d81be231a512df33612e7c04344738c79acb39c4c29c20fa",  # 1977 fid77
    "b47b08f38d4d04f638a7785e29dbfe7323fb7c5cc42d367f8c05ca908a8c9006",  # 1978 fid76
    "734413a41020b4ddf9a7cca67bc6ee6bfdf00d8fac3deba7672f075e355b9062",  # 1979 fid74
}
G13_FEATURE_ID = "abf330a3114eb190ef0ff14f494219c48e6e965f4f9eaa8ace6854742f374e38"  # 1973 fid109

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LOOKUP = os.path.normpath(os.path.join(HERE, "..", "overlay", "cta-overlay-lookup.sqlite"))
SIDE_SUFFIXES = ("-wal", "-shm", "-journal")


class Refused(Exception):
    pass


def refuse(msg):
    raise Refused(msg)


# NO module-level SHA cache. Every call recomputes from bytes.
def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for ch in iter(lambda: f.read(1 << 20), b""):
            h.update(ch)
    return h.hexdigest()


def sidecar_sha(db):
    sc = db + ".sha256"
    if not os.path.exists(sc):
        return None
    with open(sc, encoding="utf-8") as f:
        tok = f.read().split()
    return tok[0].strip() if tok else None


def assert_stable(p, label):
    if not os.path.exists(p):
        refuse(label + " not found: " + p)
    for suf in SIDE_SUFFIXES:
        if os.path.exists(p + suf):
            refuse(label + " has live side file %s (unstable source)" % (p + suf))


def verify_inputs(catalog, lookup):
    """Strict, per-call verification. Any mismatch => Refused (clean exit 2)."""
    assert_stable(catalog, "catalog"); assert_stable(lookup, "lookup DB")
    if sha256_file(catalog) != SHA8:
        refuse("catalog SHA != signed 8ccc baseline (wrong / re-signed baseline)")
    sc = sidecar_sha(lookup)
    if sc is None:
        refuse("lookup sidecar .sha256 MISSING (strict binding required)")
    if sc != LOOKUP_SHA:
        refuse("lookup sidecar does not equal the official 371817fc... binding")
    if sha256_file(lookup) != LOOKUP_SHA:
        refuse("lookup DB bytes != official 371817fc... (foreign/re-signed lookup rejected)")


def attach_ro(con, alias, path):
    con.execute("ATTACH DATABASE ? AS " + alias,
                (Path(path).resolve().as_uri() + "?mode=ro&immutable=1",))


def make_views(c):
    v = []
    g12list = ",".join("'" + x + "'" for x in sorted(HEIHE_G12_FEATURE_IDS))
    v.append("""CREATE TEMP VIEW v_same_code_groups AS
        SELECT year,code,n_native_children,n_catalog_linked_children FROM lookup.same_code_group""")
    v.append("""CREATE TEMP VIEW v_same_code_children AS
        SELECT year,group_code,child_native_code,child_name,child_feature_id,
               parent_native_fid,parent_feature_id,parent_name,coverage_by_parent
        FROM lookup.same_code_child_object""")
    v.append("""CREATE TEMP VIEW v_r2_carrier_parents AS
        SELECT p.year,p.native_fid,p.code,p.name,p.province_code,p.r2_change_marker,p.rc_key,
               (SELECT b.feature_id FROM base_.feature b
                  WHERE b.year=p.year AND b.level='prefecture'
                    AND json_extract(b.properties,'$.identity.nativeFid')=p.native_fid
                  LIMIT 1) AS catalog_feature_id
        FROM lookup.r2_carrier_parent p""")
    v.append("""CREATE TEMP VIEW v_r2_carrier_children AS
        SELECT year,parent_code,child_native_fid,child_code,child_name,child_feature_id
        FROM lookup.r2_carrier_child""")
    v.append("""CREATE TEMP VIEW v_r2_registry_76 AS
        SELECT r.year,r.level,r.r2_fid,r.code,r.name,r.province_code,r.status,r.rc_key,r.note,
               (SELECT b.feature_id FROM base_.feature b
                  WHERE b.year=r.year AND b.level=r.level
                    AND json_extract(b.properties,'$.identity.nativeFid')=r.r2_fid
                  LIMIT 1) AS catalog_feature_id
        FROM lookup.r2_registry_76 r""")
    v.append("""CREATE TEMP VIEW v_blank_parent_1996 AS
        SELECT catalog_fid,feature_id,code,name,provinceCode,note FROM lookup.blank_parent_1996""")
    v.append("""CREATE TEMP VIEW v_artifact_1980_340000 AS
        SELECT native_fid,name,native_parent_code,native_original_code,native_doc_ref,resolved,note,
               (SELECT b.feature_id FROM base_.feature b
                  WHERE b.year=1980 AND b.level='county'
                    AND json_extract(b.properties,'$.identity.nativeFid')=artifact_1980_340000.native_fid
                  LIMIT 1) AS catalog_feature_id
        FROM lookup.artifact_1980_340000""")
    v.append("""CREATE TEMP VIEW v_lookup_parent_49 AS
        SELECT year,level,fid,feature_id,county_code,county_name,source_parent_code_kept,
               resolution,resolved_parent_fid,resolved_parent_feature_id,lookup_parent_code,
               lookup_parent_name,coverage_fraction,inference_flag FROM lookup.lookup_parent_49""")
    v.append("""CREATE TEMP VIEW v_carrier_2371_280 AS
        SELECT year,level,fid,feature_id,
               source_native_code, source_native_province,
               signed_catalog_code, signed_catalog_province,
               code_derivation_differs, prov_derivation_differs,
               original_blank_code, original_blank_prov,
               province_fix_280, carrier_class
        FROM lookup.carrier_provenance""")
    v.append("""CREATE TEMP VIEW v_signed_feature AS
        SELECT b.year,b.level,b.province,b.fid,b.feature_id,b.geometry_id,
               json_extract(b.properties,'$.code') code,
               json_extract(b.properties,'$.name') name,
               json_extract(b.properties,'$.identity.parentCode') parent_code,
               json_extract(b.properties,'$.identity.isCarrier') is_carrier
        FROM base_.feature b""")
    # v_resolved_feature: G12/G13 labels keyed by EXACT feature_id (not code).
    v.append(f"""CREATE TEMP VIEW v_resolved_feature AS
        SELECT
          s.year,s.level,s.province,s.fid,s.feature_id,s.geometry_id,
          json_extract(s.properties,'$.code') signed_code,
          json_extract(s.properties,'$.name') signed_name,
          json_extract(s.properties,'$.identity.parentCode') source_parent_code,
          CASE WHEN l.fid IS NOT NULL THEN 'HAS_LOOKUP' ELSE NULL END lookup_status,
          l.lookup_parent_code, l.resolved_parent_feature_id,
          l.coverage_fraction lookup_coverage,
          sc.parent_feature_id same_code_resolved_parent_feature_id,
          sc.coverage_by_parent same_code_coverage,
          cp.signed_catalog_code catalog_derived_code,
          cp.code_derivation_differs,
          cp.province_fix_280,
          CASE
            WHEN json_extract(s.properties,'$.identity.isCarrier')=1 THEN 'carrier_masked'
            WHEN l.fid IS NOT NULL THEN 'lookup_parent'
            WHEN sc.child_feature_id IS NOT NULL THEN 'same_code_bound'
            ELSE 'normal_unit'
          END AS bucket,
          CASE
            WHEN s.feature_id = '{G13_FEATURE_ID}' THEN 'G13_restored'
            WHEN s.feature_id IN ({g12list}) THEN 'G12_original_heihe'
            WHEN s.year BETWEEN 1971 AND 1979 AND s.level='prefecture' AND s.province='230000'
                 AND json_extract(s.properties,'$.code')='232800' THEN 'NOT_heihe_correction'
            ELSE 'NONE' END AS historical_correction
        FROM base_.feature s
        LEFT JOIN lookup.lookup_parent_49 l ON (l.year=s.year AND l.level=s.level AND l.fid=s.fid
                                                AND l.feature_id=s.feature_id)
        LEFT JOIN (SELECT year,child_feature_id,parent_feature_id,coverage_by_parent
                   FROM lookup.same_code_child_object WHERE child_feature_id IS NOT NULL) sc
              ON (sc.year=s.year AND sc.child_feature_id=s.feature_id)
        LEFT JOIN lookup.carrier_provenance cp ON (cp.year=s.year AND cp.level=s.level AND cp.fid=s.fid
                                                   AND cp.feature_id=s.feature_id)""")
    v.append("""CREATE TEMP VIEW v_count_dedup AS
        SELECT year,level,'normal_unit' bucket,COUNT(*) n FROM base_.feature
          WHERE json_extract(properties,'$.identity.isCarrier') IS NOT 1 GROUP BY year,level
        UNION ALL
        SELECT year,level,'carrier_masked' bucket,COUNT(*) n FROM base_.feature
          WHERE json_extract(properties,'$.identity.isCarrier')=1 GROUP BY year,level""")
    for ddl in v:
        c.execute(ddl)


def open_validated(catalog, lookup):
    verify_inputs(catalog, lookup)
    con = sqlite3.connect(":memory:", uri=True)
    attach_ro(con, "base_", catalog)
    attach_ro(con, "lookup", lookup)
    make_views(con)                       # TEMP views FIRST
    con.execute("PRAGMA query_only=ON")   # THEN lock down
    return con


def run_query(con, query, limit, offset):
    cur = con.execute(query)
    cols = [d[0] for d in cur.description] if cur.description else []
    if limit is None and offset == 0:
        rows = cur.fetchall()
        return cols, [dict(zip(cols, r)) for r in rows], len(rows), False
    # robust: never fetchmany(0); manual skip + bounded collect
    page = []; more = False; skipped = 0
    want = None if limit is None else limit
    for row in cur:
        if skipped < offset:
            skipped += 1; continue
        if want is not None and len(page) >= want:
            more = True; break
        page.append(dict(zip(cols, row)))
    return cols, page, len(page), more


def write_out_x(out, obj):
    try:
        with open(out, "x", encoding="utf-8", newline="\n") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=1, default=str)
    except FileExistsError:
        refuse("--out target already exists (exclusive create only): " + out)


DEMO = [
    ("same_code_27_groups", "SELECT COUNT(*) n FROM v_same_code_groups"),
    ("same_code_320_fid280", "SELECT COUNT(*) n, SUM(CASE WHEN child_feature_id IS NOT NULL THEN 1 ELSE 0 END) with_fid FROM v_same_code_children"),
    ("r2_20_parents_fid", "SELECT COUNT(*) n, SUM(CASE WHEN catalog_feature_id IS NOT NULL THEN 1 ELSE 0 END) with_catalog_fid FROM v_r2_carrier_parents"),
    ("r2_208_children_fid", "SELECT COUNT(*) n, SUM(CASE WHEN child_feature_id IS NOT NULL THEN 1 ELSE 0 END) with_fid FROM v_r2_carrier_children"),
    ("r2_registry_76_fid", "SELECT COUNT(*) n, SUM(CASE WHEN catalog_feature_id IS NOT NULL THEN 1 ELSE 0 END) with_catalog_fid FROM v_r2_registry_76"),
    ("blank_1996_56", "SELECT COUNT(*) n FROM v_blank_parent_1996"),
    ("artifact_1980_9", "SELECT COUNT(*) n, SUM(resolved) resolved FROM v_artifact_1980_340000"),
    ("lookup_49", "SELECT COUNT(*) n FROM v_lookup_parent_49"),
    ("carrier_2371", "SELECT COUNT(*) n FROM v_carrier_2371_280"),
    ("carrier_280_provfix", "SELECT COUNT(*) n FROM v_carrier_2371_280 WHERE province_fix_280=1"),
    ("carrier_orig_blank_code", "SELECT SUM(original_blank_code) blank, SUM(code_derivation_differs) diff FROM v_carrier_2371_280"),
    ("g12_heihe_9_vs_yichun", "SELECT historical_correction, COUNT(*) n FROM v_resolved_feature WHERE year=1971 AND level='prefecture' AND province='230000' AND signed_code='232800' AND (historical_correction='G12_original_heihe' OR historical_correction='NOT_heihe_correction') GROUP BY historical_correction"),
    ("resolved_1980_buckets", "SELECT bucket,COUNT(*) n FROM v_resolved_feature WHERE year=1980 GROUP BY bucket ORDER BY n DESC"),
    ("count_dedup_1980", "SELECT bucket,SUM(n) n FROM v_count_dedup WHERE year=1980 GROUP BY bucket ORDER BY bucket"),
]


def selftest(catalog, lookup):
    """Positive + negative assertions. Returns 0 on all PASS, 1 otherwise."""
    results = []
    def ok(name, cond):
        results.append((name, bool(cond)))

    # positive
    con = open_validated(catalog, lookup)
    cols, rows, n, more = run_query(con, "SELECT COUNT(*) n FROM v_carrier_2371_280", None, 0)
    ok("carrier_2371", rows and rows[0]["n"] == 2371)
    cols, rows, n, more = run_query(con, "SELECT COUNT(*) n FROM v_same_code_children", None, 0)
    ok("same_code_320", rows and rows[0]["n"] == 320)
    # G12/G13 keyed by feature_id, tested over 1971-79 via v_resolved_feature:
    # expect exactly 9 Heihe (G12), 9 Yichun (NOT_heihe), 1 Chizhou (G13).
    _, rr, _, _ = run_query(con, "SELECT COUNT(*) n FROM v_resolved_feature WHERE year BETWEEN 1971 AND 1979 AND level='prefecture' AND province='230000' AND historical_correction='G12_original_heihe'", None, 0)
    ok("g12_heihe_9", rr and rr[0]["n"] == 9)
    _, rr, _, _ = run_query(con, "SELECT COUNT(*) n FROM v_resolved_feature WHERE year BETWEEN 1971 AND 1979 AND level='prefecture' AND province='230000' AND historical_correction='NOT_heihe_correction'", None, 0)
    ok("g12_yichun_9_not_labelled", rr and rr[0]["n"] == 9)
    _, rr, _, _ = run_query(con, "SELECT COUNT(*) n FROM v_resolved_feature WHERE year=1973 AND level='prefecture' AND province='340000' AND historical_correction='G13_restored'", None, 0)
    ok("g13_chizhou_1", rr and rr[0]["n"] == 1)
    # paging: limit2 offset0 -> 2 rows; offset2 -> next, no repeat
    _, r0, n0, m0 = run_query(con, "SELECT fid FROM v_signed_feature ORDER BY year,level,fid", 2, 0)
    _, r1, n1, m1 = run_query(con, "SELECT fid FROM v_signed_feature ORDER BY year,level,fid", 2, 2)
    ok("paging_limit2", n0 == 2 and m0 is True)
    ok("paging_next_no_repeat", r0[0]["fid"] != r1[0]["fid"])
    # feature_id 补足: all R2 children + same-code objects resolve to catalog rows
    _, rr, _, _ = run_query(con, "SELECT COUNT(*) n, SUM(CASE WHEN child_feature_id IS NOT NULL THEN 1 ELSE 0 END) w FROM v_r2_carrier_children", None, 0)
    ok("r2_children_have_fid", rr and rr[0]["n"] == 208 and rr[0]["w"] == 208)
    _, rr, _, _ = run_query(con, "SELECT COUNT(*) n, SUM(CASE WHEN child_feature_id IS NOT NULL THEN 1 ELSE 0 END) w FROM v_same_code_children", None, 0)
    ok("same_code_children_fid_280", rr and rr[0]["w"] == 280)
    # R2 parents + registry: R2-only, NO real catalog id -> w MUST be 0 (not a defect)
    _, rr, _, _ = run_query(con, "SELECT COUNT(*) n, SUM(CASE WHEN catalog_feature_id IS NOT NULL THEN 1 ELSE 0 END) w FROM v_r2_carrier_parents", None, 0)
    ok("r2_parents_20_no_fake_fid", rr and rr[0]["n"] == 20 and (rr[0]["w"] or 0) == 0)
    _, rr, _, _ = run_query(con, "SELECT COUNT(*) n, SUM(CASE WHEN catalog_feature_id IS NOT NULL THEN 1 ELSE 0 END) w FROM v_r2_registry_76", None, 0)
    ok("r2_registry_76_no_fake_fid", rr and rr[0]["n"] == 76 and (rr[0]["w"] or 0) == 0)
    con.close()

    # negatives: each must Refuse. No K: hard-code; use temp dirs with real bytes.
    def expect_refuse(name, fn):
        try:
            fn(); ok(name, False)
        except Refused:
            ok(name, True)

    import tempfile, shutil, hashlib

    def _rehash_sidecar(p):
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for ch in iter(lambda: f.read(1 << 20), b""):
                h.update(ch)
        with open(p + ".sha256", "w", encoding="utf-8") as f:
            f.write(h.hexdigest() + "  " + os.path.basename(p) + "\n")

    def wrong_baseline():
        # temp dir with REAL wrong bytes (tiny file); SHA mismatch must refuse
        with tempfile.TemporaryDirectory() as td:
            dst = os.path.join(td, "catalog.sqlite")
            with open(dst, "wb") as f:
                f.write(b"NOT-THE-SIGNED-8CCC-CATALOG\n" * 4)
            verify_inputs(dst, lookup)
    expect_refuse("refuse_wrong_baseline", wrong_baseline)

    def foreign_lookup():
        # tamper the lookup bytes in a temp dir, re-sign its OWN sidecar (foreign/re-signed)
        with tempfile.TemporaryDirectory() as td:
            dst = os.path.join(td, "lookup.sqlite")
            shutil.copyfile(lookup, dst)
            with open(dst, "rb+") as f:
                b = f.read(1); f.seek(0); f.write(bytes([b[0] ^ 0xFF]))
            _rehash_sidecar(dst)   # sidecar matches the tampered file, still != official
            verify_inputs(catalog, dst)
    expect_refuse("refuse_foreign_lookup", foreign_lookup)

    def no_sidecar():
        with tempfile.TemporaryDirectory() as td:
            dst = os.path.join(td, "lookup.sqlite")
            shutil.copyfile(lookup, dst)   # bytes right, sidecar absent -> must refuse
            verify_inputs(catalog, dst)
    expect_refuse("refuse_missing_sidecar", no_sidecar)

    for name, good in results:
        print(("PASS" if good else "FAIL"), name)
    return 0 if all(g for _, g in results) else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--catalog", required=True)
    ap.add_argument("--lookup", default=DEFAULT_LOOKUP)
    ap.add_argument("--q")
    ap.add_argument("--out")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    try:
        if a.out and os.path.exists(a.out):
            refuse("--out target already exists (exclusive create only): " + a.out)
        if a.offset is not None and a.offset < 0:
            refuse("--offset must be >= 0")
        if a.limit is not None and a.limit <= 0:
            refuse("--limit must be a positive integer")

        if a.selftest:
            sys.exit(selftest(a.catalog, a.lookup))

        con = open_validated(a.catalog, a.lookup)   # single validated connection
        try:
            if a.demo:
                agg = {}
                for name, q in DEMO:
                    cols, rows, n, more = run_query(con, q, None, 0)
                    agg[name] = rows
                    print(name, "=>", rows)
                if a.out:
                    write_out_x(a.out, {"schema": "ctamap.corrections.loader_r2.demo.v1",
                                        "catalog_sha256": SHA8, "lookup_sha256": LOOKUP_SHA,
                                        "results": agg})
                return
            if not a.q:
                raise SystemExit("provide --q / --demo / --selftest")
            head = a.q.lstrip().split(None, 1)[0].upper() if a.q.strip() else ""
            if head not in ("SELECT", "WITH"):
                refuse("only read-only SELECT/WITH queries are allowed")
            cols, rows, n, more = run_query(con, a.q, a.limit, a.offset)
            res = {"schema": "ctamap.corrections.loader_r2.v1",
                   "catalog_sha256": SHA8, "lookup_sha256": LOOKUP_SHA,
                   "query": a.q, "columns": cols, "row_count": n,
                   "offset": a.offset, "limit": a.limit, "has_more": more, "rows": rows}
            if a.out:
                write_out_x(a.out, res)
            else:
                print(json.dumps({"columns": cols, "row_count": n, "has_more": more,
                                  "rows": rows}, ensure_ascii=False, indent=1, default=str))
        finally:
            con.close()
    except Refused as e:
        sys.stderr.write("REFUSED: " + str(e) + "\n")
        sys.exit(2)


if __name__ == "__main__":
    main()
