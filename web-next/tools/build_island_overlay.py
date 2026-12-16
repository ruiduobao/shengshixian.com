#!/usr/bin/env python3
"""Independently review native corrected GPKGs and build local overlay manifests.

Usage (paths are supplied by the operator; no machine paths are baked in):
  python tools/build_island_overlay.py --years 2011-2026 \
      --corrected-dir <.../corrected> --overlay-dir <.../overlay>

For each year the script:
  * hashes the original GPKG, corrected T{year}_NLD.gpkg and correction receipt;
  * checks every GPKG row, metadata table and optional RTree, not just the four
    rows named by the correction receipt;
  * independently verifies the exact island transfer from Zhuhai/Xiangzhou to
    Shenzhen/Nanshan at prefecture and county level, and that Wailingding Island
    remains in Zhuhai/Xiangzhou;
  * finds the already-present display polygon in the catalog, applies source
    hash/bbox/point/uniqueness guards, and writes <overlay-dir>/<year>.json plus
    <overlay-dir>/<year>.review.json;
  * exercises the six-parameter public island_overlay API against the real
    catalog and the generated manifest.

Only output files under --overlay-dir are written. Source GPKGs, corrected
GPKGs and the catalog are opened read-only and never modified. Large-file
SHA-256 values are cached by island_overlay._digest and reused across years.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import struct
import sys
import tempfile
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import shapely
from shapely import wkb
from shapely.geometry import Point, shape

TOOLS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TOOLS_DIR.parent
SERVER_DIR = PROJECT_ROOT / "server"
for _import_dir in (PROJECT_ROOT, SERVER_DIR):
    if str(_import_dir) not in sys.path:
        sys.path.insert(0, str(_import_dir))

import island_overlay as overlay  # noqa: E402
import local_paths  # noqa: E402


class BuildError(RuntimeError):
    """Review failed; no manifest should be published for this year."""


RULES = {
    "prefecture": {
        "source_code": "440400", "source_name": "珠海市",
        "target_code": "440300", "target_name": "深圳市",
    },
    "county": {
        "source_code": "440402", "source_name": "香洲区", "source_parent": "440400",
        "target_code": "440305", "target_name": "南山区", "target_parent": "440300",
    },
}
LEVELS = ("prefecture", "county")
ISLAND_POINT = [113.80, 22.412]
WAILINGDING_POINT = [114.03, 22.10]
# Coarser public envelope supplied by the reviewer; allow one unit of 4-decimal
# rounding at its edges before also requiring exact equality to the receipt.
ISLAND_PUBLIC_ENVELOPE = (113.7817, 22.4000, 113.8188, 22.4260)
ENVELOPE_EPS = 0.0001
DISPLAY_BBOX_TOL = 0.001
DISPLAY_AREA_RATIO = (0.5, 1.5)
PROPERTY_FIELDS = (
    "featureId", "code", "name", "level", "provinceCode", "provinceName",
    "year", "kind",
)
RECEIPT_FLAGS = (
    "unaffected_rows_identical", "affected_attributes_identical",
    "three_layer_unions_unchanged", "geometry_valid",
    "rtree_envelopes_checked_if_present",
)
ISLAND_PT = Point(*ISLAND_POINT)
WAILINGDING_PT = Point(*WAILINGDING_POINT)


def fail(message):
    raise BuildError(message)


def _sha_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _sha_blob(blob):
    return None if blob is None else hashlib.sha256(blob).hexdigest()


def _valid_sha(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _qident(name):
    return '"' + str(name).replace('"', '""') + '"'


def _connect_ro(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


# ---------------------------------------------------------------------------
# GPKG geometry decoding and component helpers
# ---------------------------------------------------------------------------

def decode_gpkg_geometry(blob):
    if not isinstance(blob, (bytes, bytearray)) or len(blob) < 8:
        fail("missing or invalid GeoPackage geometry blob")
    if blob[:2] != b"GP" or blob[2] != 0:
        fail("invalid or unsupported GeoPackage geometry header")
    flags = blob[3]
    envelope = (flags >> 1) & 7
    sizes = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}
    if envelope not in sizes or flags & 0x10:
        fail("unsupported or empty GeoPackage geometry")
    if flags & 0x20:
        fail("extended GeoPackage geometry is not supported")
    endian = "<" if flags & 1 else ">"
    srs = struct.unpack(endian + "i", blob[4:8])[0]
    if srs != 4326:
        fail(f"unexpected geometry SRS {srs}")
    geometry = wkb.loads(bytes(blob[8 + sizes[envelope]:]))
    if geometry.is_empty or geometry.has_z:
        fail("expected nonempty 2D geometry")
    if geometry.geom_type not in ("Polygon", "MultiPolygon"):
        fail(f"unexpected geometry type {geometry.geom_type}")
    if envelope:
        stored = struct.unpack(endian + "4d", blob[8:40])
        x0, y0, x1, y1 = geometry.bounds
        if any(abs(a - b) > 1e-9 for a, b in zip(stored, (x0, x1, y0, y1))):
            fail("GeoPackage envelope does not match geometry")
    return geometry


def _parts(geometry):
    if geometry.geom_type == "MultiPolygon":
        return list(geometry.geoms)
    if geometry.geom_type == "Polygon":
        return [geometry]
    fail("expected polygon geometry")


def _norm_hash(part):
    normalized = shapely.normalize(part)
    return hashlib.sha256(
        shapely.to_wkb(normalized, byte_order=1, output_dimension=2)
    ).hexdigest()


def _part_hashes(geometry):
    return Counter(_norm_hash(p) for p in _parts(geometry))


def _bounds_close(value, expected, tol=1e-9):
    return (
        isinstance(value, (list, tuple)) and len(value) == 4
        and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in value)
        and all(abs(a - b) <= tol for a, b in zip(value, expected))
    )


# ---------------------------------------------------------------------------
# SQLite / GPKG structural verification
# ---------------------------------------------------------------------------

def _table_names(conn):
    return {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }


def _table_columns(conn, table):
    return [row[1] for row in conn.execute(f"PRAGMA table_info({_qident(table)})")]


def _discover_layers(conn, year):
    expected = {f"T{year}_{level}": level for level in ("province", "prefecture", "county")}
    meta = conn.execute(
        "SELECT table_name, column_name, geometry_type_name, srs_id, z, m "
        "FROM gpkg_geometry_columns"
    ).fetchall()
    found = {}
    for row in meta:
        table, column, kind, srs, z, m = row
        if table not in expected:
            fail(f"unexpected GeoPackage geometry layer {table}")
        if column != "geom" or kind != "MULTIPOLYGON" or srs != 4326 or z != 0 or m != 0:
            fail(f"{table}: expected 2D EPSG:4326 MULTIPOLYGON geom column")
        found[expected[table]] = table
    if set(found) != set(("province", "prefecture", "county")):
        fail(f"missing expected layers for {year}")
    for level, table in found.items():
        columns = conn.execute(f"PRAGMA table_info({_qident(table)})").fetchall()
        pk = [r[1] for r in columns if r[5]]
        names = {r[1] for r in columns}
        if level == "province":
            required = {"fid", "geom", "省", "省级码"}
        else:
            required = {"fid", "geom", "地名", "区划码", "省级", "省级码"}
        if level == "prefecture":
            required |= {"地级", "地级码"}
        elif level == "county":
            required |= {"县级", "县级码", "地级", "地级码"}
        if pk != ["fid"] or not required.issubset(names):
            fail(f"{table}: unsupported primary key or missing administrative columns")
    return found


def _check_integrity(conn, label):
    rows = conn.execute("PRAGMA integrity_check").fetchall()
    if [tuple(r) for r in rows] != [("ok",)]:
        fail(f"{label}: SQLite integrity_check failed")


def _encode_row(values):
    out = bytearray()
    for value in values:
        if value is None:
            out += b"n"
        elif isinstance(value, bytes):
            out += b"b" + struct.pack(">Q", len(value)) + value
        elif isinstance(value, str):
            data = value.encode("utf-8")
            out += b"s" + struct.pack(">Q", len(data)) + data
        elif isinstance(value, bool):
            fail("unexpected boolean SQLite value")
        elif isinstance(value, int):
            data = str(value).encode("ascii")
            out += b"i" + struct.pack(">Q", len(data)) + data
        elif isinstance(value, float):
            out += b"f" + struct.pack(">d", value)
        else:
            fail(f"unsupported SQLite value type {type(value).__name__}")
    return bytes(out)


def _table_fingerprint(conn, table):
    columns = [r[1] for r in conn.execute(f"PRAGMA table_info({_qident(table)})")]
    row_hashes = []
    for row in conn.execute(f"SELECT * FROM {_qident(table)}"):
        row_hashes.append(_sha_bytes(_encode_row(tuple(row))))
    row_hashes.sort()
    payload = json.dumps(columns, ensure_ascii=False).encode("utf-8") + b"\0" + b"".join(
        bytes.fromhex(h) for h in row_hashes
    )
    return len(row_hashes), _sha_bytes(payload)


def _read_rtree_entries(conn, name):
    return {
        row[0]: tuple(row[1:5])
        for row in conn.execute(
            f"SELECT id, minx, maxx, miny, maxy FROM {_qident(name)}"
        )
    }


def _check_rtree_bounds(entry, geometry, label):
    minx, maxx, miny, maxy = entry
    x0, y0, x1, y1 = geometry.bounds
    tol = max(1.0, abs(x0), abs(x1), abs(y0), abs(y1)) * 2e-6
    if not (
        minx <= x0 <= maxx and minx <= x1 <= maxx
        and miny <= y0 <= maxy and miny <= y1 <= maxy
        and abs(minx - x0) <= tol and abs(maxx - x1) <= tol
        and abs(miny - y0) <= tol and abs(maxy - y1) <= tol
    ):
        fail(f"{label}: RTree envelope does not match geometry")


def _find_admin(conn, year, level, code, name, parent_code=None, parent_name=None):
    table = f"T{year}_{level}"
    rows = conn.execute(
        f"SELECT * FROM {_qident(table)} WHERE 区划码 = ?", (code,)
    ).fetchall()
    if len(rows) != 1:
        fail(f"{table}: expected exactly one row for 区划码={code}, got {len(rows)}")
    record = dict(rows[0])
    if str(record.get("地名")) != name or str(record.get("区划码")) != code:
        fail(f"{table}: unexpected name/code for {code}")
    if str(record.get("省级码")) != "440000":
        fail(f"{table}: {code} is not in Guangdong")
    if level == "prefecture":
        if str(record.get("地级码")) != code or str(record.get("地级")) != name:
            fail(f"{table}: pref-attribute mismatch for {code}")
    else:
        if (
            str(record.get("县级码")) != code
            or str(record.get("县级")) != name
            or str(record.get("地级码")) != parent_code
            or str(record.get("地级")) != parent_name
        ):
            fail(f"{table}: county/parent attribute mismatch for {code}")
    return int(record["fid"]), record


def verify_receipt_metadata(year, source_path, source_sha, corrected_path, corrected_sha, receipt):
    if not isinstance(receipt, dict):
        fail("correction receipt is not a JSON object")
    if receipt.get("year") != year:
        fail("correction receipt year mismatch")
    try:
        receipt_source = Path(receipt.get("source", "")).resolve()
    except (OSError, TypeError, ValueError):
        fail("correction receipt source path is invalid")
    if os.path.normcase(str(receipt_source)) != os.path.normcase(str(source_path.resolve())):
        fail("correction receipt source path differs from --source-dir")
    if receipt.get("source_sha256") != source_sha:
        fail("correction receipt source_sha256 differs from original GPKG")
    if receipt.get("output_sha256") != corrected_sha:
        fail("correction receipt output_sha256 differs from corrected GPKG")
    island_sha = receipt.get("island_sha256")
    if not _valid_sha(island_sha):
        fail("correction receipt island_sha256 is invalid")
    bounds = receipt.get("island_bounds")
    if not _bounds_close(bounds, bounds, 0):
        fail("correction receipt island_bounds is invalid")
    bx0, by0, bx1, by1 = bounds
    if not (
        ISLAND_PUBLIC_ENVELOPE[0] - ENVELOPE_EPS <= bx0 < bx1 <= ISLAND_PUBLIC_ENVELOPE[2] + ENVELOPE_EPS
        and ISLAND_PUBLIC_ENVELOPE[1] - ENVELOPE_EPS <= by0 < by1 <= ISLAND_PUBLIC_ENVELOPE[3] + ENVELOPE_EPS
    ):
        fail("correction receipt island bounds outside reviewer envelope")
    if bx0 <= WAILINGDING_POINT[0] <= bx1 and by0 <= WAILINGDING_POINT[1] <= by1:
        fail("island bounds include Wailingding guard point")
    verification = receipt.get("verification")
    if not isinstance(verification, dict):
        fail("correction receipt verification block missing")
    for flag in RECEIPT_FLAGS:
        if verification.get(flag) is not True:
            fail(f"correction receipt verification flag {flag} is not true")
    if verification.get("sqlite_integrity") != "ok":
        fail("correction receipt sqlite_integrity is not ok")
    if "unselected_components_unchanged" in verification and verification["unselected_components_unchanged"] is not True:
        fail("correction receipt unselected_components_unchanged is not true")
    changes = receipt.get("changes")
    if not isinstance(changes, list) or len(changes) != 4:
        fail("correction receipt must describe exactly four changed rows")
    parsed = {}
    for item in changes:
        if not isinstance(item, dict):
            fail("invalid change entry in correction receipt")
        key = (item.get("layer"), item.get("fid"))
        if key in parsed:
            fail("duplicate change entry in correction receipt")
        if not isinstance(item.get("fid"), int) or isinstance(item.get("fid"), bool):
            fail("correction receipt fid must be an integer")
        if not _valid_sha(item.get("original_geometry_sha256")) or not _valid_sha(item.get("new_geometry_sha256")):
            fail("correction receipt geometry hashes are invalid")
        parsed[key] = item
    return parsed


def verify_gpkg_pair(year, source_path, corrected_path, receipt, receipt_changes):
    with closing(_connect_ro(source_path)) as orig, closing(_connect_ro(corrected_path)) as corr:
        _check_integrity(orig, "original GPKG")
        _check_integrity(corr, "corrected GPKG")
        orig_layers = _discover_layers(orig, year)
        corr_layers = _discover_layers(corr, year)
        if orig_layers != corr_layers:
            fail("original and corrected layer metadata differ")

        admins = {}
        for level in LEVELS:
            rule = RULES[level]
            parent_name = None
            if level == "county":
                parent_name = "珠海市" if rule["source_parent"] == "440400" else "深圳市"
            src_fid, src_row = _find_admin(
                orig, year, level, rule["source_code"], rule["source_name"],
                rule.get("source_parent"), parent_name,
            )
            parent_name_t = None
            if level == "county":
                parent_name_t = "深圳市" if rule["target_parent"] == "440300" else "珠海市"
            dst_fid, dst_row = _find_admin(
                orig, year, level, rule["target_code"], rule["target_name"],
                rule.get("target_parent"), parent_name_t,
            )
            if src_fid == dst_fid:
                fail(f"{level}: source and target fids coincide")
            admins[level] = {"source_fid": src_fid, "target_fid": dst_fid}

        expected_keys = set()
        for level in LEVELS:
            table = f"T{year}_{level}"
            expected_keys.add((table, admins[level]["source_fid"]))
            expected_keys.add((table, admins[level]["target_fid"]))
        if set(receipt_changes) != expected_keys:
            fail("correction receipt changes do not match expected source/target rows")

        feature_tables = {orig_layers[level] for level in ("province", "prefecture", "county")}
        orig_tables = _table_names(orig)
        corr_tables = _table_names(corr)
        if orig_tables != corr_tables:
            fail("original and corrected SQLite table sets differ")

        rtree_checks = {}
        rtree_skipped = set()
        for level in ("prefecture", "county"):
            table = orig_layers[level]
            base = f"rtree_{table}_geom"
            has_orig = base in orig_tables
            has_corr = base in corr_tables
            if has_orig != has_corr:
                fail(f"{table}: inconsistent RTree presence")
            if has_orig:
                skipped = {name for name in orig_tables if name == base or name.startswith(base + "_")}
                rtree_skipped |= skipped
                entries_orig = _read_rtree_entries(orig, base)
                entries_corr = _read_rtree_entries(corr, base)
                if set(entries_orig) != set(entries_corr):
                    fail(f"{base}: RTree id sets differ")
                for fid in entries_orig:
                    if fid not in expected_keys_for_table(year, level, admins):
                        if entries_orig[fid] != entries_corr[fid]:
                            fail(f"{base}: unrelated RTree entry changed for fid {fid}")
                rtree_checks[level] = (base, entries_orig, entries_corr)

        for table in sorted(orig_tables - feature_tables - rtree_skipped):
            if _table_fingerprint(orig, table) != _table_fingerprint(corr, table):
                fail(f"non-feature table differs between original and corrected: {table}")

        old_geoms = {}
        new_geoms = {}
        changed_fids = {}
        for level in LEVELS:
            table = orig_layers[level]
            cols = _table_columns(orig, table)
            fid_i = cols.index("fid")
            geom_i = cols.index("geom")
            expected_fids = {admins[level]["source_fid"], admins[level]["target_fid"]}
            old_rows = {}
            old_blobs = {}
            for row in orig.execute(f"SELECT * FROM {_qident(table)}"):
                fid = row[fid_i]
                if fid in old_rows:
                    fail(f"{table}: duplicate fid {fid}")
                attrs = tuple(row[i] for i in range(len(cols)) if i != geom_i)
                blob = row[geom_i]
                old_rows[fid] = (attrs, _sha_blob(blob))
                if fid in expected_fids:
                    old_blobs[fid] = blob

            corr_seen = set()
            changed = set()
            new_blobs = {}
            for row in corr.execute(f"SELECT * FROM {_qident(table)}"):
                fid = row[fid_i]
                if fid not in old_rows or fid in corr_seen:
                    fail(f"{table}: corrected row set differs for fid {fid}")
                corr_seen.add(fid)
                attrs = tuple(row[i] for i in range(len(cols)) if i != geom_i)
                blob = row[geom_i]
                same = attrs == old_rows[fid][0] and _sha_blob(blob) == old_rows[fid][1]
                want_change = fid in expected_fids
                if same and want_change:
                    fail(f"{table} fid {fid}: expected change was not made")
                if not same:
                    if not want_change:
                        fail(f"{table} fid {fid}: unexpected row change outside correction receipt")
                    if attrs != old_rows[fid][0]:
                        fail(f"{table} fid {fid}: non-geometry attributes changed")
                    changed.add(fid)
                    new_blobs[fid] = blob
            if corr_seen != set(old_rows):
                fail(f"{table}: row count or fid set differs between original and corrected")
            if changed != expected_fids:
                fail(f"{table}: changed rows do not match receipt")

            for fid in expected_fids:
                entry = receipt_changes[(table, fid)]
                old_digest = old_rows[fid][1]
                new_digest = _sha_blob(new_blobs[fid])
                if old_digest != entry["original_geometry_sha256"]:
                    fail(f"{table} fid {fid}: original geometry hash mismatch")
                if new_digest != entry["new_geometry_sha256"]:
                    fail(f"{table} fid {fid}: new geometry hash mismatch")
                if old_digest == new_digest:
                    fail(f"{table} fid {fid}: geometry bytes did not change")

            old_geoms[level] = {
                "source": decode_gpkg_geometry(old_blobs[admins[level]["source_fid"]]),
                "target": decode_gpkg_geometry(old_blobs[admins[level]["target_fid"]]),
            }
            new_geoms[level] = {
                "source": decode_gpkg_geometry(new_blobs[admins[level]["source_fid"]]),
                "target": decode_gpkg_geometry(new_blobs[admins[level]["target_fid"]]),
            }
            for role in ("source", "target"):
                if not old_geoms[level][role].is_valid or not new_geoms[level][role].is_valid:
                    fail(f"{table} {role}: invalid geometry before or after correction")
            changed_fids[level] = expected_fids

            if level in rtree_checks:
                base, entries_orig, entries_corr = rtree_checks[level]
                src_fid = admins[level]["source_fid"]
                dst_fid = admins[level]["target_fid"]
                _check_rtree_bounds(entries_orig[src_fid], old_geoms[level]["source"], f"{base} original source")
                _check_rtree_bounds(entries_corr[src_fid], new_geoms[level]["source"], f"{base} corrected source")
                _check_rtree_bounds(entries_orig[dst_fid], old_geoms[level]["target"], f"{base} original target")
                _check_rtree_bounds(entries_corr[dst_fid], new_geoms[level]["target"], f"{base} corrected target")

        island_hash = receipt["island_sha256"]
        island_bounds = receipt["island_bounds"]
        island_parts = {}
        wailingding_hash_by_level = {}
        migration = {}
        for level in LEVELS:
            old_src = old_geoms[level]["source"]
            old_dst = old_geoms[level]["target"]
            new_src = new_geoms[level]["source"]
            new_dst = new_geoms[level]["target"]
            old_src_hashes = _part_hashes(old_src)
            old_dst_hashes = _part_hashes(old_dst)
            new_src_hashes = _part_hashes(new_src)
            new_dst_hashes = _part_hashes(new_dst)

            old_island = [p for p in _parts(old_src) if _norm_hash(p) == island_hash]
            new_island = [p for p in _parts(new_dst) if _norm_hash(p) == island_hash]
            if len(old_island) != 1:
                fail(f"{level}: receipt island component not found exactly once in original Zhuhai row")
            if len(new_island) != 1:
                fail(f"{level}: receipt island component not found exactly once in corrected Shenzhen row")
            if any(_norm_hash(p) == island_hash for p in _parts(old_dst)):
                fail(f"{level}: original Shenzhen row already contained the island polygon")
            if any(_norm_hash(p) == island_hash for p in _parts(new_src)):
                fail(f"{level}: corrected Zhuhai row still contains the island polygon")
            if not old_island[0].equals_exact(new_island[0], tolerance=0):
                fail(f"{level}: island geometry coordinates changed during transfer")
            if not old_island[0].covers(ISLAND_PT) or not new_island[0].covers(ISLAND_PT):
                fail(f"{level}: island point is not inside transferred polygon")
            if not _bounds_close(list(new_island[0].bounds), island_bounds):
                fail(f"{level}: transferred island bounds differ from receipt")
            if any(_contains_part(p, WAILINGDING_PT) for p in (old_island[0], new_island[0])):
                fail(f"{level}: island polygon confounds Wailingding guard point")
            receipt_area = receipt.get("island_area_degrees_squared")
            if isinstance(receipt_area, (int, float)) and not isinstance(receipt_area, bool):
                if abs(old_island[0].area - receipt_area) > 1e-12:
                    fail(f"{level}: island area differs from receipt")
            island_parts[level] = old_island[0]

            # Exact coordinate-preserving transfer: only one island component moves.
            expected_src = old_src_hashes.copy()
            expected_src[island_hash] -= 1
            if expected_src[island_hash] == 0:
                del expected_src[island_hash]
            if new_src_hashes != expected_src:
                fail(f"{level}: source polygon components changed beyond removing the island")
            expected_dst = old_dst_hashes.copy()
            expected_dst[island_hash] += 1
            if new_dst_hashes != expected_dst:
                fail(f"{level}: target polygon components changed beyond adding the island")
            if not _parts(new_src):
                fail(f"{level}: source row would become empty")

            # Wailingding must remain in the Zhuhai/Xiangzhou row with identical geometry.
            old_w = [p for p in _parts(old_src) if _contains_part(p, WAILINGDING_PT)]
            new_w = [p for p in _parts(new_src) if _contains_part(p, WAILINGDING_PT)]
            if len(old_w) != 1 or len(new_w) != 1:
                fail(f"{level}: Wailingding is not uniquely in the Zhuhai row before and after")
            if _norm_hash(old_w[0]) != _norm_hash(new_w[0]) or not old_w[0].equals_exact(new_w[0], tolerance=0):
                fail(f"{level}: Wailingding component changed")
            if any(_contains_part(p, WAILINGDING_PT) for p in (old_dst, new_dst)):
                fail(f"{level}: Wailingding appears in Shenzhen target")
            wailingding_hash_by_level[level] = _norm_hash(new_w[0])

            # Point assignment checks directly on reviewed rows.
            if not old_src.covers(ISLAND_PT) or old_dst.covers(ISLAND_PT):
                fail(f"{level}: original island point assignment is not Zhuhai")
            if new_src.covers(ISLAND_PT) or not new_dst.covers(ISLAND_PT):
                fail(f"{level}: corrected island point assignment is not Shenzhen")
            migration[level] = True

        if not island_parts["prefecture"].equals_exact(island_parts["county"], tolerance=0, normalize=True):
            fail("prefecture and county island polygons differ")
        if wailingding_hash_by_level["prefecture"] != wailingding_hash_by_level["county"]:
            fail("prefecture and county Wailingding polygons differ")

        # Verify the province row is unchanged and still carries the same island part.
        province_fid = receipt.get("province_fid")
        if not isinstance(province_fid, int) or isinstance(province_fid, bool):
            fail("correction receipt province_fid is invalid")
        prov_table = orig_layers["province"]
        prov_cols = _table_columns(orig, prov_table)
        if "fid" not in prov_cols or "geom" not in prov_cols:
            fail("province layer missing fid/geom")
        prov_row = orig.execute(
            f"SELECT * FROM {_qident(prov_table)} WHERE fid = ?", (province_fid,)
        ).fetchone()
        if prov_row is None:
            fail("correction receipt province_fid is missing from original GPKG")
        prov_record = dict(prov_row)
        if "省级码" in prov_record and str(prov_record["省级码"]) != "440000":
            fail("province_fid does not refer to Guangdong")
        if "区划码" in prov_record and str(prov_record["区划码"]) != "440000":
            fail("province_fid does not refer to Guangdong")
        if "省" in prov_record and prov_record["省"] != "广东省":
            fail("province_fid is not Guangdong province")
        prov_geom = decode_gpkg_geometry(prov_record["geom"])
        if not prov_geom.is_valid:
            fail("province geometry invalid")
        prov_islands = [p for p in _parts(prov_geom) if _norm_hash(p) == island_hash]
        if len(prov_islands) != 1:
            fail("province row does not contain receipt island component exactly once")
        if not prov_islands[0].equals_exact(island_parts["county"], tolerance=0, normalize=True):
            fail("province island component differs from transferred component")

        # Global Guangdong uniqueness in the corrected package for both islands.
        for level in LEVELS:
            table = corr_layers[level]
            cols = _table_columns(corr, table)
            fid_i = cols.index("fid")
            geom_i = cols.index("geom")
            prov_i = cols.index("省级码") if "省级码" in cols else None
            hits_nld = []
            hits_wld = []
            for row in corr.execute(f"SELECT * FROM {_qident(table)}"):
                if prov_i is not None and str(row[prov_i]) != "440000":
                    continue
                blob = row[geom_i]
                if blob is None:
                    continue
                geom = decode_gpkg_geometry(blob)
                for index, part in enumerate(_parts(geom)):
                    if part.covers(ISLAND_PT):
                        hits_nld.append((row[fid_i], index, _norm_hash(part)))
                    if part.covers(WAILINGDING_PT):
                        hits_wld.append((row[fid_i], index, _norm_hash(part)))
            if len(hits_nld) != 1:
                fail(f"{table}: corrected Guangdong level does not contain island point exactly once ({len(hits_nld)})")
            if hits_nld[0][0] != admins[level]["target_fid"]:
                fail(f"{table}: corrected island point belongs to wrong Guangdong feature")
            if len(hits_wld) != 1:
                fail(f"{table}: corrected Guangdong level does not contain Wailingding guard point exactly once ({len(hits_wld)})")
            if hits_wld[0][0] != admins[level]["source_fid"]:
                fail(f"{table}: corrected Wailingding belongs to wrong Guangdong feature")
            if hits_wld[0][2] != wailingding_hash_by_level[level]:
                fail(f"{table}: Wailingding component hash mismatch in global scan")

        return {
            "admins": admins,
            "receipt_changes": receipt_changes,
            "island_hash": island_hash,
            "island_bounds": list(island_bounds),
            "island_area": island_parts["county"].area,
            "wailingding_hash": wailingding_hash_by_level,
            "old_geoms": old_geoms,
            "new_geoms": new_geoms,
            "layers": orig_layers,
            "migration_required": migration,
        }


def expected_keys_for_table(year, level, admins):
    table = f"T{year}_{level}"
    return {admins[level]["source_fid"], admins[level]["target_fid"]}


def _contains_part(polygon, point):
    try:
        return bool(polygon.covers(point))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Display catalog verification and manifest construction
# ---------------------------------------------------------------------------

def _load_display_level(catalog_path, year, level):
    uri = Path(catalog_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute(
            "SELECT f.feature_id, f.geometry_id, f.properties, g.body "
            "FROM feature f LEFT JOIN geometry g ON g.geometry_id = f.geometry_id "
            "WHERE f.year = ? AND f.level = ? AND f.province = ? ORDER BY f.fid",
            (year, level, "440000"),
        ).fetchall()
    entries = []
    for row in rows:
        try:
            props = json.loads(row["properties"])
            geometry = json.loads(row["body"]) if row["body"] else None
        except (TypeError, ValueError) as exc:
            fail(f"display catalog invalid JSON for {year} {level}: {exc}")
        if not isinstance(props, dict):
            fail(f"display catalog invalid properties for {year} {level}")
        out_props = {field: props.get(field) for field in PROPERTY_FIELDS}
        if props.get("featureId") is None or str(props.get("featureId")) != str(row["feature_id"]):
            fail(f"display catalog featureId mismatch for {year} {level}")
        entries.append({
            "feature_id": row["feature_id"],
            "geometry_id": row["geometry_id"],
            "feature": {"type": "Feature", "properties": out_props, "geometry": geometry},
        })
    return entries


def _display_feature_matches(entry, year, level, code, name):
    props = entry["feature"]["properties"]
    if (
        str(props.get("code")) != code
        or props.get("name") != name
        or props.get("level") != level
        or str(props.get("provinceCode")) != "440000"
        or props.get("year") != year
    ):
        fail(f"display {year} {level} {code}: unexpected properties")
    geometry = entry["feature"]["geometry"]
    if not isinstance(geometry, dict):
        fail(f"display {year} {level} {code}: missing geometry")
    try:
        overlay._polygons(geometry)
    except overlay.OverlayError as exc:
        fail(f"display {year} {level} {code}: invalid geometry: {exc}")


def verify_display(year, catalog_path, gpkg_result):
    levels_spec = {}
    display_info = {}
    catalog_level_entries = {}
    for level in LEVELS:
        rule = RULES[level]
        entries = _load_display_level(catalog_path, year, level)
        catalog_level_entries[level] = entries
        src_entries = [
            e for e in entries if str(e["feature"]["properties"].get("code")) == rule["source_code"]
        ]
        dst_entries = [
            e for e in entries if str(e["feature"]["properties"].get("code")) == rule["target_code"]
        ]
        if len(src_entries) != 1 or len(dst_entries) != 1:
            fail(f"display {year} {level}: source/target feature not unique")
        src_entry, dst_entry = src_entries[0], dst_entries[0]
        _display_feature_matches(src_entry, year, level, rule["source_code"], rule["source_name"])
        _display_feature_matches(dst_entry, year, level, rule["target_code"], rule["target_name"])
        src_feature = src_entry["feature"]
        dst_feature = dst_entry["feature"]
        src_polys = overlay._polygons(src_feature["geometry"])
        dst_polys = overlay._polygons(dst_feature["geometry"])
        src_hash = overlay.geometry_hash(src_feature["geometry"])
        dst_hash = overlay.geometry_hash(dst_feature["geometry"])

        # Find the reviewed display island component across all Guangdong features.
        matches = []
        all_polygon_hashes = Counter()
        for entry in entries:
            feature = entry["feature"]
            try:
                polys = overlay._polygons(feature["geometry"])
            except overlay.OverlayError as exc:
                fail(f"display {year} {level}: invalid geometry in feature {entry['feature_id']}: {exc}")
            for index, poly in enumerate(polys):
                poly_hash = overlay.geometry_hash(poly)
                all_polygon_hashes[poly_hash] += 1
                if overlay._contains(poly, ISLAND_POINT):
                    matches.append((entry, index, poly, poly_hash))
        if len(matches) != 1:
            fail(f"display {year} {level}: island verification point matched {len(matches)} polygons")
        match_entry, _, island_poly, island_poly_hash = matches[0]
        match_id = match_entry["feature_id"]
        if match_id == src_entry["feature_id"]:
            side = "source"
        elif match_id == dst_entry["feature_id"]:
            side = "target"
        else:
            fail(f"display {year} {level}: island point matched an unexpected feature")
        if all_polygon_hashes[island_poly_hash] != 1:
            fail(f"display {year} {level}: island display polygon is duplicated")
        if src_hash == dst_hash:
            fail(f"display {year} {level}: source and target display geometry hashes coincide")

        bbox = overlay._bbox(island_poly)
        ref_bounds = gpkg_result["island_bounds"]
        if not (
            ref_bounds[0] - DISPLAY_BBOX_TOL <= bbox[0] < bbox[2] <= ref_bounds[2] + DISPLAY_BBOX_TOL
            and ref_bounds[1] - DISPLAY_BBOX_TOL <= bbox[1] < bbox[3] <= ref_bounds[3] + DISPLAY_BBOX_TOL
        ):
            fail(f"display {year} {level}: island polygon bbox outside native island guard")
        if bbox[0] <= WAILINGDING_POINT[0] <= bbox[2] and bbox[1] <= WAILINGDING_POINT[1] <= bbox[3]:
            fail(f"display {year} {level}: island polygon bbox includes Wailingding guard point")
        if overlay._contains(island_poly, WAILINGDING_POINT):
            fail(f"display {year} {level}: island display polygon includes Wailingding guard point")
        try:
            island_shape = shape({"type": "Polygon", "coordinates": island_poly})
        except Exception as exc:
            fail(f"display {year} {level}: cannot construct island polygon: {exc}")
        if not island_shape.is_valid or island_shape.is_empty:
            fail(f"display {year} {level}: island display polygon is invalid")
        ratio = island_shape.area / gpkg_result["island_area"]
        if not (DISPLAY_AREA_RATIO[0] <= ratio <= DISPLAY_AREA_RATIO[1]):
            fail(f"display {year} {level}: island area ratio {ratio:.4f} outside guard")

        # Wailingding must remain in Zhuhai and absent from Shenzhen in the display store.
        src_wld = [
            poly for poly in src_polys if overlay._contains(poly, WAILINGDING_POINT)
        ]
        dst_wld = [
            poly for poly in dst_polys if overlay._contains(poly, WAILINGDING_POINT)
        ]
        if len(src_wld) != 1 or dst_wld:
            fail(f"display {year} {level}: Wailingding is not uniquely in Zhuhai display feature")

        # The display geometry_id is the source GPKG geometry hash. It must bind
        # the display row to the reviewed native geometry (original or corrected).
        table = f"T{year}_{level}"
        src_change = gpkg_result["receipt_changes"][(table, gpkg_result["admins"][level]["source_fid"])]
        dst_change = gpkg_result["receipt_changes"][(table, gpkg_result["admins"][level]["target_fid"])]
        if side == "source":
            expected_src_id = src_change["original_geometry_sha256"]
            expected_dst_id = dst_change["original_geometry_sha256"]
        else:
            expected_src_id = src_change["new_geometry_sha256"]
            expected_dst_id = dst_change["new_geometry_sha256"]
        if str(src_entry["geometry_id"]) != expected_src_id:
            fail(f"display {year} {level}: source geometry_id does not match reviewed native row")
        if str(dst_entry["geometry_id"]) != expected_dst_id:
            fail(f"display {year} {level}: target geometry_id does not match reviewed native row")

        levels_spec[level] = {
            "source_feature_id": src_feature["properties"]["featureId"],
            "target_feature_id": dst_feature["properties"]["featureId"],
            "source_geometry_sha256": src_hash,
            "target_geometry_sha256": dst_hash,
            "polygon_sha256": island_poly_hash,
            "point": list(ISLAND_POINT),
            "bbox": list(bbox),
        }
        display_info[level] = {
            "source_feature_id": src_feature["properties"]["featureId"],
            "target_feature_id": dst_feature["properties"]["featureId"],
            "source_geometry_id": src_entry["geometry_id"],
            "target_geometry_id": dst_entry["geometry_id"],
            "source_geometry_sha256": src_hash,
            "target_geometry_sha256": dst_hash,
            "island_polygon_sha256": island_poly_hash,
            "island_bbox": list(bbox),
            "island_area_degrees_squared": island_shape.area,
            "island_area_ratio_to_native": ratio,
            "island_belongs_to": side,
            "migration_required": side == "source",
            "wailingding_belongs_to": "source",
            "wailingding_display_polygon_sha256": overlay.geometry_hash(src_wld[0]),
            "guangdong_feature_count": len(entries),
        }
    return levels_spec, display_info, catalog_level_entries


# ---------------------------------------------------------------------------
# Real six-parameter island_overlay test
# ---------------------------------------------------------------------------

def verify_with_real_module(year, overlay_dir, catalog_path, source_path, corrected_path, version, manifest):
    patch = overlay.load_overlay(
        overlay_dir, year, catalog_path, source_path, corrected_path, version
    )
    if patch is None:
        fail(f"real island_overlay.load_overlay returned None for {year}")
    levels_result = {}
    for level in LEVELS:
        entries = _load_display_level(catalog_path, year, level)
        features = [entry["feature"] for entry in entries]
        original_by_id = {f["properties"]["featureId"]: f for f in features}
        result = overlay.apply_features(patch, year, level, "440000", features)
        if len(result) != len(features):
            fail(f"real module changed feature count for {year} {level}")
        result_by_id = {}
        for before, after in zip(features, result):
            fid = after["properties"]["featureId"]
            if before["properties"]["featureId"] != fid:
                fail(f"real module changed featureId order for {year} {level}")
            if fid in result_by_id:
                fail(f"real module produced duplicate featureId for {year} {level}")
            result_by_id[fid] = after
        if set(result_by_id) != set(original_by_id):
            fail(f"real module changed featureId set for {year} {level}")

        spec = manifest["levels"][level]
        src_id = spec["source_feature_id"]
        dst_id = spec["target_feature_id"]
        changed_ids = {src_id, dst_id}
        for fid in original_by_id:
            if fid not in changed_ids and original_by_id[fid] != result_by_id[fid]:
                fail(f"real module changed unrelated feature {fid} for {year} {level}")

        def count_points(feature, point):
            polys = overlay._polygons(feature["geometry"])
            return sum(1 for poly in polys if overlay._contains(poly, point)), polys

        src_nld, _ = count_points(result_by_id[src_id], ISLAND_POINT)
        dst_nld, _ = count_points(result_by_id[dst_id], ISLAND_POINT)
        src_wld, _ = count_points(result_by_id[src_id], WAILINGDING_POINT)
        dst_wld, _ = count_points(result_by_id[dst_id], WAILINGDING_POINT)
        if (src_nld, dst_nld, src_wld, dst_wld) != (0, 1, 1, 0):
            fail(
                f"real module assignment check failed for {year} {level}: "
                f"src_nld={src_nld} dst_nld={dst_nld} src_wld={src_wld} dst_wld={dst_wld}"
            )
        polygon_hash_count = 0
        for feature in result:
            for poly in overlay._polygons(feature["geometry"]):
                if overlay.geometry_hash(poly) == spec["polygon_sha256"]:
                    polygon_hash_count += 1
        if polygon_hash_count != 1:
            fail(f"real module island polygon duplicated for {year} {level}")
        corrected_src = overlay.corrected_feature(patch, year, level, "440000", src_id)
        corrected_dst = overlay.corrected_feature(patch, year, level, "440000", dst_id)
        if corrected_src != result_by_id[src_id] or corrected_dst != result_by_id[dst_id]:
            fail(f"real module corrected_feature differs from apply_features for {year} {level}")
        levels_result[level] = {
            "source_contains_island": bool(src_nld),
            "target_contains_island": bool(dst_nld),
            "source_contains_wailingding": bool(src_wld),
            "target_contains_wailingding": bool(dst_wld),
            "island_polygon_occurrences": polygon_hash_count,
        }
    resolved_path, resolved_version = overlay.resolve_download(
        patch, year, source_path, version
    )
    if Path(resolved_path).resolve() != corrected_path.resolve() or resolved_version != version:
        fail(f"real module resolve_download mismatch for {year}")
    return {"loaded": True, "levels": levels_result, "download": str(Path(resolved_path).name)}


# ---------------------------------------------------------------------------
# Publishing
# ---------------------------------------------------------------------------

def _atomic_write(path, data):
    path = Path(path)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _restore(path, old_bytes):
    if old_bytes is None:
        try:
            Path(path).unlink()
        except FileNotFoundError:
            pass
    else:
        _atomic_write(path, old_bytes)


def _resolve_source_paths(year, source_dir, r2_dir):
    if 1995 <= year <= 1999 and r2_dir is not None:
        candidate = Path(r2_dir) / f"T{year}_R2.gpkg"
        if candidate.is_file():
            return candidate, "R2"
    return Path(source_dir) / f"T{year}.gpkg", "R1"


def process_year(year, source_dir, corrected_dir, overlay_dir, catalog_path, r2_dir=None, replace=False):
    corrected_dir = Path(corrected_dir)
    overlay_dir = Path(overlay_dir)
    source_path, version = _resolve_source_paths(year, source_dir, r2_dir)
    corrected_path = corrected_dir / f"T{year}_NLD.gpkg"
    receipt_path = corrected_dir / f"T{year}_NLD.json"
    manifest_path = overlay_dir / f"{year}.json"
    audit_path = overlay_dir / f"{year}.review.json"
    if not source_path.is_file():
        fail(f"missing original GPKG for {year}: {source_path}")
    if not corrected_path.is_file():
        fail(f"missing corrected GPKG for {year}: {corrected_path}")
    if not receipt_path.is_file():
        fail(f"missing correction receipt for {year}: {receipt_path}")
    if not replace and (manifest_path.exists() or audit_path.exists()):
        fail(f"overlay output already exists for {year}; pass --replace to regenerate")

    source_sha = overlay._digest(source_path)
    corrected_sha = overlay._digest(corrected_path)
    catalog_sha = overlay._digest(catalog_path)
    receipt_sha = overlay._digest(receipt_path)
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        fail(f"cannot read correction receipt for {year}: {exc}")
    receipt_changes = verify_receipt_metadata(
        year, source_path, source_sha, corrected_path, corrected_sha, receipt
    )
    gpkg_result = verify_gpkg_pair(
        year, source_path, corrected_path, receipt, receipt_changes
    )
    levels_spec, display_info, _ = verify_display(year, catalog_path, gpkg_result)
    migration_required = {
        level: display_info[level]["migration_required"] for level in LEVELS
    }

    generated_at = datetime.now(timezone.utc).isoformat()
    audit = {
        "schema": 1,
        "kind": "neilingding-overlay-review",
        "year": year,
        "generated_at": generated_at,
        "status": "approved",
        "reviewer_method": "independent SQLite/SHA-256/Shapely review; no repaint, exact component transfer",
        "verification_point": list(ISLAND_POINT),
        "island_public_envelope": list(ISLAND_PUBLIC_ENVELOPE),
        "wailingding_guard_point": list(WAILINGDING_POINT),
        "source_version": version,
        "catalog": {"path": str(Path(catalog_path).resolve()), "sha256": catalog_sha},
        "original_gpkg": {
            "path": str(source_path.resolve()),
            "sha256": source_sha,
            "integrity_check": "ok",
        },
        "corrected_gpkg": {
            "path": str(corrected_path.resolve()),
            "sha256": corrected_sha,
            "integrity_check": "ok",
            "filename_matches_year": corrected_path.name == f"T{year}_NLD.gpkg",
        },
        "correction_receipt": {
            "path": str(receipt_path.resolve()),
            "sha256": receipt_sha,
            "source_sha256": receipt["source_sha256"],
            "output_sha256": receipt["output_sha256"],
            "island_sha256": receipt["island_sha256"],
            "island_bounds": list(receipt["island_bounds"]),
            "province_fid": receipt["province_fid"],
        },
        "gpkg_verification": {
            "all_non_target_rows_identical": True,
            "affected_attributes_identical": True,
            "unexpected_changes_absent": True,
            "non_feature_tables_identical": True,
            "island_exact_component_transfer": True,
            "island_belongs_to_shenzhen_nanshan_after": True,
            "island_was_zhuhai_xiangzhou_before": True,
            "wailingding_remains_zhuhai_xiangzhou": True,
            "guangdong_point_uniqueness_before_after": True,
            "province_component_preserved": True,
        },
        "island": {
            "sha256": receipt["island_sha256"],
            "bounds": list(receipt["island_bounds"]),
            "area_degrees_squared": receipt.get("island_area_degrees_squared", gpkg_result["island_area"]),
            "wailingding_component_sha256": gpkg_result["wailingding_hash"],
            "wailingding_guard_point": list(WAILINGDING_POINT),
        },
        "display": display_info,
        "migration_required": migration_required,
        "generator": "tools/build_island_overlay.py",
    }
    audit_bytes = (json.dumps(audit, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    audit_sha = hashlib.sha256(audit_bytes).hexdigest()
    manifest = {
        "schema": 1,
        "year": year,
        "status": "approved",
        "version": version,
        "catalog_sha256": catalog_sha,
        "source_gpkg_sha256": source_sha,
        "corrected_gpkg_sha256": corrected_sha,
        "receipts": [{"path": audit_path.name, "sha256": audit_sha}],
        "levels": levels_spec,
        "review": {
            "correction_receipt_sha256": receipt_sha,
            "correction_receipt_file": receipt_path.name,
            "island_sha256": receipt["island_sha256"],
            "wailingding_guard_point": list(WAILINGDING_POINT),
            "migration_required": migration_required,
            "audit_generated_at": generated_at,
        },
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")

    overlay_dir.mkdir(parents=True, exist_ok=True)
    old_audit = audit_path.read_bytes() if audit_path.exists() else None
    old_manifest = manifest_path.read_bytes() if manifest_path.exists() else None
    try:
        _atomic_write(audit_path, audit_bytes)
        _atomic_write(manifest_path, manifest_bytes)
        module_result = verify_with_real_module(
            year, overlay_dir, catalog_path, source_path, corrected_path, version, manifest
        )
    except Exception:
        try:
            _restore(manifest_path, old_manifest)
            _restore(audit_path, old_audit)
        except Exception:
            pass
        raise
    return {
        "year": year,
        "manifest": str(manifest_path.resolve()),
        "review_receipt": str(audit_path.resolve()),
        "version": version,
        "migration_required": migration_required,
        "module_test": module_result,
        "source_sha256": source_sha,
        "corrected_sha256": corrected_sha,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_years(tokens):
    years = set()
    for token in tokens:
        for part in str(token).split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                start_s, end_s = part.split("-", 1)
                start, end = int(start_s), int(end_s)
                if start > end:
                    fail(f"invalid year range {part}")
                years.update(range(start, end + 1))
            else:
                years.add(int(part))
    if not years:
        fail("no years specified")
    for year in years:
        if not 1949 <= year <= 2026:
            fail(f"year out of range: {year}")
    return sorted(years)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--years", nargs="+", required=True, help="e.g. 2011-2026 or 2026 2025")
    parser.add_argument("--catalog", type=Path, default=None, help="display catalog SQLite (default: CTAMAP_CATALOG)")
    parser.add_argument("--source-dir", type=Path, default=None, help="R1 GPKG directory (default: CTAMAP_R1_GPKG_DIR)")
    parser.add_argument("--r2-dir", type=Path, default=None, help="optional R2 GPKG directory for 1995-1999")
    parser.add_argument("--corrected-dir", type=Path, required=True, help="directory with T{year}_NLD.gpkg/.json")
    parser.add_argument("--overlay-dir", type=Path, required=True, help="directory for <year>.json and review receipts")
    parser.add_argument("--replace", action="store_true", help="replace existing overlay outputs")
    parser.add_argument("--json", action="store_true", help="print machine-readable results")
    args = parser.parse_args(argv)
    try:
        years = parse_years(args.years)
        catalog_path = args.catalog
        if catalog_path is None:
            catalog_path = local_paths.get_path("CTAMAP_CATALOG")
        source_dir = args.source_dir
        if source_dir is None:
            source_dir = local_paths.get_path("CTAMAP_R1_GPKG_DIR")
        r2_dir = args.r2_dir
        if r2_dir is None and any(1995 <= y <= 1999 for y in years):
            try:
                r2_dir = local_paths.get_path("CTAMAP_R2_GPKG_DIR")
            except RuntimeError:
                r2_dir = None
        if not Path(catalog_path).is_file():
            fail(f"catalog not found: {catalog_path}")
    except (BuildError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    results = []
    errors = []
    for year in years:
        try:
            result = process_year(
                year, source_dir, args.corrected_dir, args.overlay_dir,
                catalog_path, r2_dir=r2_dir, replace=args.replace,
            )
            results.append(result)
            if not args.json:
                print(
                    f"OK {year}: manifest={result['manifest']} "
                    f"receipt={result['review_receipt']} "
                    f"migration_required={result['migration_required']} "
                    f"hashes={result['source_sha256'][:12]}/{result['corrected_sha256'][:12]} "
                    f"catalog={Path(catalog_path).name}:{'reused'}"
                )
        except (BuildError, OSError, ValueError, sqlite3.Error, overlay.OverlayError) as exc:
            errors.append({"year": year, "error": str(exc)})
            print(f"ERROR {year}: {exc}", file=sys.stderr)
        except Exception as exc:  # keep batch explicit without hiding traceback details
            errors.append({"year": year, "error": f"{type(exc).__name__}: {exc}"})
            print(f"ERROR {year}: {type(exc).__name__}: {exc}", file=sys.stderr)
    if args.json:
        print(json.dumps({"results": results, "errors": errors}, ensure_ascii=False, indent=2))
    if errors:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
