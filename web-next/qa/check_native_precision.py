#!/usr/bin/env python3
"""Read-only, standard-library spot check of API geometry precision and identity.

Formal effective-source matrix (F rules, applied by year; never by case overlay flag):
  - R1:  1949-1994 and 2000-2010 (--r1-dir / CTAMAP_R1_GPKG_DIR)
  - R2:  1995-1999 (--r2-dir / CTAMAP_R2_GPKG_DIR)
  - NLD: 2011-2026, including ordinary non-island provinces
         (--nld-dir, or default CTAMAP_ISLAND_DIR/../corrected/T{year}_NLD.gpkg)
Missing NLD for 2011-2026 is fail-closed; R1 fallback is never accepted.

Compares the local CTAmap API (including an optional future
/api/native-features endpoint) against the formal native GPKG source
(R1/R2/NLD T{year}_NLD.gpkg), and public cloud package shards.  It checks exact
coordinates, multipart polygons and holes, public attributes / featureId
identity, empty geometries, and reports precision deltas separately from
identity or attribute mismatches.  It never writes source files or starts a
service.  HTTP requests are loopback-only and redirects are rejected, not followed.

Examples:
  python -B qa/check_native_precision.py --api http://127.0.0.1:8913
  python -B qa/check_native_precision.py --api http://127.0.0.1:8913 \\
      --by-feature-id --check-abnormal --strict
  python -B qa/check_native_precision.py --api http://127.0.0.1:8913 \\
      --nld-dir /path/to/corrected --cases gd2026-island-prefecture
  python -B qa/check_native_precision.py --list-cases
"""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import math
import sqlite3
import struct
import sys
import urllib.parse
from pathlib import Path

SITE_ROOT = Path(__file__).resolve().parent.parent
if str(SITE_ROOT) not in sys.path:
    sys.path.insert(0, str(SITE_ROOT))
try:
    import local_paths
except ImportError:
    local_paths = None

LEVELS = ("province", "prefecture", "county")
PUBLIC_FIELDS = (
    "featureId",
    "code",
    "name",
    "level",
    "provinceCode",
    "provinceName",
    "year",
    "kind",
)

# Light, targeted samples: 1949/50, 1954 empty faces, 1958 Dongsi,
# 1955 Beijing/Hebei, 1995-99 R2, 2011/2025/2026 Guangdong island correction,
# and ordinary provinces.
DEFAULT_CASES = (
    {"name": "bj1949-province", "year": 1949, "level": "province", "province": "110000",
     "codes": ["110000"], "tag": "1949北京"},
    {"name": "bj1950-province", "year": 1950, "level": "province", "province": "110000",
     "codes": ["110000"], "tag": "1950北京"},
    {"name": "bj1949-county", "year": 1949, "level": "county", "province": "110000",
     "codes": ["110102"], "tag": "1949北京县级"},
    {"name": "suiyuan1949-prefecture", "year": 1949, "level": "prefecture", "province": "180000",
     "codes": ["189021"], "tag": "1949绥远地级"},
    {"name": "bj1955-province", "year": 1955, "level": "province", "province": "110000",
     "codes": ["110000"], "tag": "北京1950年代"},
    {"name": "bj1955-county", "year": 1955, "level": "county", "province": "110000",
     "codes": ["110102", "110103"], "tag": "北京1950年代"},
    {"name": "hb1955-province", "year": 1955, "level": "province", "province": "130000",
     "codes": ["130000"], "tag": "普通省份·多部件孔洞"},
    {"name": "js1954-empty-county", "year": 1954, "level": "county", "province": "320000",
     "codes": ["320115", "320116"], "tag": "1954空面"},
    {"name": "bj1958-dongsi-county", "year": 1958, "level": "county", "province": "110000",
     "codes": ["110117"], "tag": "1958东四126顶点"},
    {"name": "bj1995-county", "year": 1995, "level": "county", "province": "110000",
     "codes": ["110101", "110102"], "tag": "1995-99 R2"},
    {"name": "gd1999-county", "year": 1999, "level": "county", "province": "440000",
     "codes": ["440303", "440305"], "tag": "1995-99 R2"},
    {"name": "gd2011-island-prefecture", "year": 2011, "level": "prefecture", "province": "440000",
     "codes": ["440400"], "overlay": True, "tag": "2011广东海岛"},
    {"name": "gd2011-island-county", "year": 2011, "level": "county", "province": "440000",
     "codes": ["440402"], "overlay": True, "tag": "2011广东海岛"},
    {"name": "gd2025-island-prefecture", "year": 2025, "level": "prefecture", "province": "440000",
     "codes": ["440400"], "overlay": True, "tag": "2025广东海岛"},
    {"name": "gd2025-island-county", "year": 2025, "level": "county", "province": "440000",
     "codes": ["440402"], "overlay": True, "tag": "2025广东海岛"},
    {"name": "gd2026-island-prefecture", "year": 2026, "level": "prefecture", "province": "440000",
     "codes": ["440300", "440400"], "overlay": True, "tag": "2026广东海岛"},
    {"name": "gd2026-island-county", "year": 2026, "level": "county", "province": "440000",
     "codes": ["440305", "440402"], "overlay": True, "tag": "2026广东海岛"},
    {"name": "zj2026-prefecture", "year": 2026, "level": "prefecture", "province": "330000",
     "codes": ["330100", "330200"], "tag": "普通省份"},
)


# ---------------------------------------------------------------------------
# Geometry codecs (GeoPackage WKB and GeoJSON -> immutable coordinate tuples)


def decode_gpkg_geometry(blob):
    """Return (multipolygon_tuple_or_None, empty_reason)."""
    if blob is None:
        return None, "null_gpkg_geometry"
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        raise ValueError("GPKG geometry is not binary")
    data = bytes(blob)
    if not data:
        return None, "empty_gpkg_blob"
    if len(data) < 8 or data[:2] != b"GP" or data[2] != 0:
        raise ValueError("invalid GPKG geometry header")
    flags = data[3]
    if flags & 0x20:
        raise ValueError("extended GPKG geometry unsupported")
    if flags & 0xC0:
        raise ValueError("reserved GPKG flag bits set")
    if flags & 0x10:
        return None, "empty_gpkg_flag"
    envelope = (flags >> 1) & 7
    sizes = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}
    if envelope not in sizes:
        raise ValueError("invalid GPKG envelope type")
    endian = "<" if flags & 1 else ">"
    srs_id = struct.unpack_from(endian + "i", data, 4)[0]
    if srs_id != 4326:
        raise ValueError(f"unexpected GPKG SRS: {srs_id}")
    offset = 8 + sizes[envelope]
    if offset >= len(data):
        raise ValueError("truncated GPKG geometry")

    def read_polygon(pos, byte_order):
        if pos + 4 > len(data):
            raise ValueError("truncated WKB ring count")
        count = struct.unpack_from(byte_order + "I", data, pos)[0]
        if count == 0 or count > 100000:
            raise ValueError("invalid WKB ring count")
        pos += 4
        rings = []
        for _ in range(count):
            if pos + 4 > len(data):
                raise ValueError("truncated WKB ring")
            n = struct.unpack_from(byte_order + "I", data, pos)[0]
            pos += 4
            if n < 4 or n > 50000000 or pos + n * 16 > len(data):
                raise ValueError("invalid WKB point count")
            vals = struct.unpack_from(byte_order + str(n * 2) + "d", data, pos)
            pos += n * 16
            pts = []
            for i in range(0, len(vals), 2):
                x, y = float(vals[i]), float(vals[i + 1])
                if not (math.isfinite(x) and math.isfinite(y)):
                    raise ValueError("non-finite coordinate")
                if not (-180.0 <= x <= 180.0 and -90.0 <= y <= 90.0):
                    raise ValueError("coordinate out of range")
                pts.append((x, y))
            if pts[0] != pts[-1]:
                raise ValueError("unclosed WKB ring")
            rings.append(tuple(pts))
        return tuple(rings), pos

    def read_wkb(pos):
        if pos + 5 > len(data):
            raise ValueError("truncated WKB header")
        order = data[pos]
        if order == 1:
            bo = "<"
        elif order == 0:
            bo = ">"
        else:
            raise ValueError("invalid WKB byte order")
        gtype = struct.unpack_from(bo + "I", data, pos + 1)[0]
        pos += 5
        if gtype == 3:
            rings, pos = read_polygon(pos, bo)
            return 3, rings, pos
        if gtype == 6:
            if pos + 4 > len(data):
                raise ValueError("truncated WKB multipolygon")
            count = struct.unpack_from(bo + "I", data, pos)[0]
            pos += 4
            if count == 0 or count > 100000:
                raise ValueError("invalid WKB polygon count")
            polys = []
            for _ in range(count):
                child, rings, pos = read_wkb(pos)
                if child != 3:
                    raise ValueError("multipolygon child is not a polygon")
                polys.append(rings)
            return 6, tuple(polys), pos
        raise ValueError(f"unsupported WKB geometry type: {gtype}")

    kind, coords, end = read_wkb(offset)
    if end != len(data):
        raise ValueError("trailing bytes in GPKG geometry")
    result = (coords,) if kind == 3 else coords
    if not result:
        return None, "empty_wkb_multipolygon"
    return result, None


def decode_geojson_geometry(geometry):
    """Return (multipolygon_tuple_or_None, empty_reason)."""
    if geometry is None:
        return None, "null_geometry"
    if not isinstance(geometry, dict):
        raise ValueError("geometry is not an object")
    if set(geometry) != {"type", "coordinates"}:
        raise ValueError("unexpected geometry keys")
    kind = geometry.get("type")
    coords = geometry.get("coordinates")
    if kind == "Polygon":
        polys = [coords]
    elif kind == "MultiPolygon":
        polys = coords
    else:
        raise ValueError(f"unsupported geometry type: {kind!r}")
    if not isinstance(polys, list) or not polys:
        return None, "empty_coordinates"
    result = []
    for poly in polys:
        if not isinstance(poly, list) or not poly:
            return None, "empty_polygon"
        rings = []
        for ring in poly:
            if not isinstance(ring, list) or len(ring) < 4:
                raise ValueError("invalid linear ring")
            pts = []
            for pt in ring:
                if not isinstance(pt, list) or len(pt) != 2:
                    raise ValueError("invalid point")
                x, y = pt
                if (not isinstance(x, (int, float)) or isinstance(x, bool)
                        or not isinstance(y, (int, float)) or isinstance(y, bool)
                        or not math.isfinite(x) or not math.isfinite(y)):
                    raise ValueError("invalid coordinate")
                x, y = float(x), float(y)
                if not (-180.0 <= x <= 180.0 and -90.0 <= y <= 90.0):
                    raise ValueError("coordinate out of range")
                pts.append((x, y))
            if pts[0] != pts[-1]:
                raise ValueError("unclosed linear ring")
            rings.append(tuple(pts))
        result.append(tuple(rings))
    return tuple(result), None


def geom_stats(geom):
    if geom is None:
        return {"parts": 0, "rings": 0, "holes": 0, "points": 0, "bbox": None}
    points = [pt for poly in geom for ring in poly for pt in ring]
    return {
        "parts": len(geom),
        "rings": sum(len(poly) for poly in geom),
        "holes": sum(len(poly) - 1 for poly in geom),
        "points": len(points),
        "bbox": [min(p[0] for p in points), min(p[1] for p in points),
                 max(p[0] for p in points), max(p[1] for p in points)] if points else None,
    }


def _seg_dist(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    den = dx * dx + dy * dy
    if den == 0.0:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / den
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def max_boundary_deviation(src, cand, max_ops=600_000):
    """Max distance of source vertices to candidate boundary (degrees)."""
    if src is None or cand is None:
        return None
    segs = [(ring[i], ring[i + 1]) for poly in cand for ring in poly
            for i in range(len(ring) - 1)]
    if not segs:
        return None
    pts = [pt for poly in src for ring in poly for pt in ring[:-1]]
    if not pts:
        return None
    step = max(1, (len(pts) * len(segs)) // max_ops)
    worst = 0.0
    for px, py in pts[::step]:
        best = min(_seg_dist(px, py, a[0], a[1], b[0], b[1]) for a, b in segs)
        if best > worst:
            worst = best
    return worst


# ---------------------------------------------------------------------------
# Source, public package and API readers


def _connect_ro(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _row_meta(row, level):
    def pick(*keys):
        for key in keys:
            if key in row.keys() and row[key] is not None:
                return row[key]
        return None

    if level == "province":
        code = pick("省级码", "code")
        name = pick("省", "name")
        kind = pick("省类型", "kind")
        pcode = code
        pname = pick("省级", "省", "name")
    elif level == "prefecture":
        # 原图 1949-1979 部分行的“地级/地级码”是上级/类别占位；接口取
        # “地名/区划码”为名称与代码，验收侧须用同一原始列。
        code = pick("区划码", "县级码", "地级码", "code")
        name = pick("地名", "县级", "地级", "name")
        kind = pick("地级类", "kind")
        pcode = pick("省级码", "code_1")
        pname = pick("省级", "name_1")
    else:
        code = pick("区划码", "县级码", "地级码", "code")
        name = pick("地名", "县级", "地级", "name")
        kind = pick("县级类", "kind")
        pcode = pick("省级码", "code_1")
        pname = pick("省级", "name_1")
    return {
        "code": str(code) if code is not None else "",
        "name": str(name) if name is not None else "",
        "level": level,
        "provinceCode": str(pcode) if pcode is not None else "",
        "provinceName": str(pname) if pname is not None else "",
        "kind": str(kind) if kind is not None else "",
    }


def _geometry_column(conn, layer, columns):
    """返回该图层的几何列名（优先 gpkg_geometry_columns，回退 geom）。"""
    try:
        row = conn.execute(
            "SELECT column_name FROM gpkg_geometry_columns WHERE table_name=?",
            (layer,),
        ).fetchone()
        if row is not None and row[0] in columns:
            return row[0]
    except sqlite3.Error:
        pass
    if "geom" in columns:
        return "geom"
    return None


def load_gpkg_rows(path, year, level, province):
    """Load attribute metadata only; GPKG geometry blobs are decoded lazily."""
    if not Path(path).is_file():
        raise FileNotFoundError(path)
    conn = _connect_ro(path)
    try:
        layer = f"T{year}_{level}"
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (layer,)
        ).fetchone()
        if not exists:
            raise ValueError(f"missing layer {layer} in {path}")
        columns = [r[1] for r in conn.execute(f'PRAGMA table_info("{layer}")')]
        geom_col = _geometry_column(conn, layer, columns)
        selected = [c for c in columns if c != geom_col]
        sql = "SELECT " + ", ".join(f'"{c}"' for c in selected) + f' FROM "{layer}"'
        params = ()
        if province != "all" and "省级码" in columns:
            sql += ' WHERE "省级码" = ?'
            params = (province,)
        rows = []
        for row in conn.execute(sql, params):
            meta = _row_meta(row, level)
            if province != "all" and meta["provinceCode"] != province:
                continue
            rows.append({
                "fid": row["fid"],
                "meta": meta,
                "_path": str(path),
                "_layer": layer,
                "_geom_col": geom_col,
            })
        return rows
    finally:
        conn.close()


def load_public_features(public_root, year, level, province):
    if level == "province":
        path = Path(public_root) / "packages" / str(year) / "features" / level / "all.json"
    else:
        path = Path(public_root) / "packages" / str(year) / "features" / level / f"{province}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    features = data.get("features") if isinstance(data, dict) else None
    if not isinstance(features, list):
        raise ValueError(f"invalid public FeatureCollection: {path}")
    return [f for f in features
            if isinstance(f.get("properties"), dict)
            and (province == "all" or str(f["properties"].get("provinceCode")) == province)]


def _http_request(base_url, endpoint, params, timeout, method="GET", body=None):
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"invalid API base URL: {base_url}")
    host = parsed.hostname
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if not loopback:
        raise ValueError(f"API base URL must be loopback-only: {base_url}")
    path = endpoint if endpoint.startswith("/") else "/" + endpoint
    query = urllib.parse.urlencode(params)
    if query:
        path += ("&" if "?" in path else "?") + query
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), timeout=timeout)
    try:
        conn.request(method, path, body=body,
                     headers={"Accept": "application/json", "User-Agent": "ctamap-native-precision/1"})
        resp = conn.getresponse()
        raw = resp.read()
        if 300 <= resp.status < 400:
            location = resp.getheader("Location", "")
            raise ValueError(
                f"HTTP redirect rejected (not followed): status={resp.status} location={location!r}"
            )
        return {
            "status": resp.status,
            "headers": {k.lower(): v for k, v in resp.getheaders()},
            "body": raw,
        }
    finally:
        conn.close()


def _header_errors(headers, body, require_content=True):
    errors = []
    ctype = headers.get("content-type", "")
    if not ctype.startswith("application/json"):
        errors.append(f"content-type={ctype!r}")
    if headers.get("x-content-type-options", "").lower() != "nosniff":
        errors.append("x-content-type-options")
    if not headers.get("x-request-id"):
        errors.append("x-request-id")
    if require_content:
        if headers.get("cache-control") != "no-store":
            errors.append(f"cache-control={headers.get('cache-control')!r}")
        declared = headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) != len(body):
                    errors.append(f"content-length {declared}!={len(body)}")
            except ValueError:
                errors.append(f"content-length={declared!r}")
    return errors


def _http_get_json(base_url, endpoint, params, timeout):
    raw = _http_request(base_url, endpoint, params, timeout)
    if raw["status"] != 200:
        raise ValueError(f"HTTP {raw['status']}: {raw['body'][:300].decode('utf-8', 'replace')}")
    header_errors = _header_errors(raw["headers"], raw["body"])
    if header_errors:
        raise ValueError("response headers: " + ", ".join(header_errors))
    try:
        payload = json.loads(raw["body"].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid JSON body: {exc}") from None
    is_native = "native-features" in endpoint
    if isinstance(payload, dict) and payload.get("type") == "Feature":
        features = [payload]
    elif (isinstance(payload, dict) and payload.get("type") == "FeatureCollection"
          and isinstance(payload.get("features"), list)):
        features = payload["features"]
    else:
        raise ValueError("response is not a FeatureCollection")
    if is_native:
        if payload.get("precision") != "native":
            raise ValueError(f"precision={payload.get('precision')!r} != 'native'")
        if payload.get("type") != "FeatureCollection":
            raise ValueError("native payload type is not FeatureCollection")
    return features


def _overlay_spec(guangdong_dir, year, level):
    if not guangdong_dir:
        return None
    base = Path(guangdong_dir)
    # Current F: --guangdong-dir is CTAMAP_ISLAND_DIR (overlay dir), with
    # parent/corrected/T{year}_NLD.gpkg. Keep legacy parent/overlay layout too.
    candidates = (
        (base / f"{year}.json", base.parent / "corrected"),
        (base / "overlay" / f"{year}.json", base / "corrected"),
    )
    manifest = None
    corrected_dir = None
    for manifest_candidate, corrected_candidate in candidates:
        if manifest_candidate.is_file():
            manifest = manifest_candidate
            corrected_dir = corrected_candidate
            break
    if manifest is None:
        return None
    data = json.loads(manifest.read_text(encoding="utf-8"))
    levels = data.get("levels") if isinstance(data, dict) else None
    if not isinstance(levels, dict) or level not in levels:
        return None
    item = levels[level]
    return {
        "manifest": str(manifest),
        "ids": {str(item.get("source_feature_id")), str(item.get("target_feature_id"))},
        "gpkg": corrected_dir / f"T{year}_NLD.gpkg",
    }


def _graded_catalog_only_fids(graded_dir, year):
    """1949-1979 分级参考 catalog_only.source_fid 集合；无参考时返回 None。"""
    if graded_dir is None:
        return None
    path = Path(graded_dir) / str(year) / f"T{year}_reference.gpkg"
    if not path.is_file():
        return None
    conn = _connect_ro(path)
    try:
        cols = {row[1] for row in conn.execute('PRAGMA table_info("catalog_only")')}
        if "source_fid" not in cols:
            return None
        out = set()
        for row in conn.execute('SELECT source_fid FROM "catalog_only"'):
            if row[0] is None:
                continue
            try:
                out.add(int(row[0]))
            except (TypeError, ValueError):
                continue
        return out
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _graded_public_absent(year, level, row, graded_fids):
    """1949-1979 县级“仅名录”成员按既有口径不进入公开地图集包。"""
    if not (1949 <= year <= 1979 and level == "county"):
        return False
    if graded_fids is None:
        return True
    return row["fid"] in graded_fids


# ---------------------------------------------------------------------------
# Verification


class Totals:
    def __init__(self):
        self.cases = 0
        self.sampled = 0
        self.exact = 0
        self.precision_diff = 0
        self.shape_diff = 0
        self.mismatch = 0
        self.empty = 0
        self.public_exact = 0
        self.public_precision_diff = 0
        self.public_shape_diff = 0
        self.public_mismatch = 0
        self.public_diff = 0
        self.public_graded_absent = 0
        self.feature_id_filter = 0
        self.failures = 0

    def fail(self, case, message):
        self.failures += 1
        print(f"  FAIL [{case['name']}] {message}")


def _feature_id_map(features):
    result = {}
    duplicates = []
    for feature in features:
        props = feature.get("properties") if isinstance(feature, dict) else None
        fid = props.get("featureId") if isinstance(props, dict) else None
        if not isinstance(fid, str) or not fid:
            duplicates.append(repr(fid))
            continue
        if fid in result:
            duplicates.append(fid)
        result[fid] = feature
    return result, duplicates


def _ensure_geom(row):
    """Decode a GPKG geometry lazily so untouched features cost no I/O."""
    if "geom" not in row:
        geom_col = row.get("_geom_col") or "geom"
        conn = _connect_ro(row["_path"])
        try:
            found = conn.execute(
                f'SELECT "{geom_col}" AS geom FROM "{row["_layer"]}" WHERE fid = ?',
                (row["fid"],),
            ).fetchone()
        finally:
            conn.close()
        blob = found["geom"] if found is not None else None
        geom, empty = decode_gpkg_geometry(blob)
        row["geom"] = geom
        row["empty"] = empty
    return row["geom"], row.get("empty")


def _expected_row(pool_by_key, props):
    key = (str(props.get("code")), str(props.get("name")), str(props.get("provinceCode")))
    rows = pool_by_key.get(key, [])
    if len(rows) == 1:
        return rows[0], None
    if not rows:
        return None, f"no native row for {key}"
    return rows[0], f"ambiguous native key {key} ({len(rows)} rows)"


def _compare_props(api_props, meta, year, level):
    expected = {
        "code": meta["code"],
        "name": meta["name"],
        "level": level,
        "provinceCode": meta["provinceCode"],
        "provinceName": meta["provinceName"],
        "year": year,
        "kind": meta["kind"],
    }
    diffs = []
    for key, wanted in expected.items():
        got = api_props.get(key)
        if key == "year":
            if not isinstance(got, int) or isinstance(got, bool) or got != wanted:
                diffs.append(f"{key}:{got!r}!={wanted!r}")
        elif str(got) != str(wanted):
            diffs.append(f"{key}:{got!r}!={wanted!r}")
    extra = set(api_props) - set(PUBLIC_FIELDS)
    if extra:
        diffs.append(f"extra:{sorted(extra)}")
    return diffs


def _expected_source_label(year):
    if 1995 <= year <= 1999:
        return "R2"
    if 2011 <= year <= 2026:
        return "NLD"
    return "R1"


def _nld_dir_for(args):
    explicit = getattr(args, "nld_dir", None)
    if explicit:
        return Path(explicit)
    base = getattr(args, "guangdong_dir", None)
    if not base:
        return None
    base_path = Path(base)
    if (base_path / "overlay").is_dir():
        return base_path / "corrected"
    return base_path.parent / "corrected"


def verify_case(case, args, totals):
    totals.cases += 1
    year, level, province = case["year"], case["level"], case["province"]
    print(f"\n== {case['name']} ({case.get('tag', '')}) {year} {level} {province} ==")

    # Formal effective source: R1 1949-1994/2000-2010; R2 1995-1999;
    # NLD 2011-2026 for every case (ordinary provinces included; overlay flag is not source selection).
    if 1995 <= year <= 1999:
        source_path = Path(args.r2_dir) / f"T{year}_R2.gpkg"
        source_label = "R2"
    elif 2011 <= year <= 2026:
        nld_dir = _nld_dir_for(args)
        if nld_dir is None:
            totals.fail(
                case,
                f"NLD source required for {year}: pass --nld-dir or configure "
                f"CTAMAP_ISLAND_DIR with ../corrected/T{year}_NLD.gpkg",
            )
            return
        source_path = nld_dir / f"T{year}_NLD.gpkg"
        source_label = "NLD"
        if not source_path.is_file():
            totals.fail(
                case,
                f"NLD source missing for {year}: {source_path} (fail closed; R1 fallback not allowed)",
            )
            return
    else:
        source_path = Path(args.r1_dir) / f"T{year}.gpkg"
        source_label = "R1"
    try:
        source_rows = load_gpkg_rows(source_path, year, level, province)
    except Exception as exc:
        totals.fail(case, f"source {source_path}: {exc}")
        return

    try:
        api_features = _http_get_json(
            args.api, args.endpoint,
            {"year": year, "level": level, "province": province}, args.timeout)
    except Exception as exc:
        totals.fail(case, f"API {args.endpoint}: {exc}")
        return
    try:
        public_features = load_public_features(args.public_root, year, level, province)
    except Exception as exc:
        totals.fail(case, f"public package: {exc}")
        return

    print(f"  counts: API={len(api_features)} {source_label}={len(source_rows)} "
          f"PUBLIC={len(public_features)} source={source_path.name}")

    graded_county = 1949 <= year <= 1979 and level == "county"
    graded_fids = _graded_catalog_only_fids(getattr(args, "graded_dir", None), year) if graded_county else None
    api_map, api_dups = _feature_id_map(api_features)
    pub_map, pub_dups = _feature_id_map(public_features)
    if api_dups:
        totals.fail(case, f"duplicate/invalid API featureId: {api_dups[:3]}")
    if pub_dups:
        totals.fail(case, f"duplicate/invalid public featureId: {pub_dups[:3]}")
    if len(api_features) != len(source_rows):
        totals.fail(case, f"feature count API={len(api_features)} != {source_label}={len(source_rows)}")
    if len(public_features) != len(api_features):
        if graded_county and len(public_features) <= len(api_features):
            print(f"  note: graded county PUBLIC={len(public_features)} < API={len(api_features)} "
                  f"(catalog-only members are not in the public atlas package)")
        else:
            totals.fail(case, f"feature count PUBLIC={len(public_features)} != API={len(api_features)}")
    api_codes = {str(f["properties"].get("code")) for f in api_features}
    src_codes = {row["meta"]["code"] for row in source_rows}
    pub_codes = {str(f["properties"].get("code")) for f in public_features}
    if api_codes != src_codes:
        totals.fail(case, f"code set differs API-vs-{source_label}: "
                          f"onlyAPI={sorted(api_codes - src_codes)[:5]} onlySRC={sorted(src_codes - api_codes)[:5]}")
    if graded_county:
        # 公开地图集包是原生记录的子集（缺早期仅名录成员）；反向缺失仍须报错。
        if pub_codes - api_codes:
            totals.fail(case, f"public code set differs API-vs-public: onlyPUB={sorted(pub_codes - api_codes)[:5]}")
    elif api_codes != pub_codes:
        totals.fail(case, f"code set differs API-vs-public: "
                          f"onlyAPI={sorted(api_codes - pub_codes)[:5]} onlyPUB={sorted(pub_codes - api_codes)[:5]}")

    def by_key(rows):
        out = {}
        for row in rows:
            key = (row["meta"]["code"], row["meta"]["name"], row["meta"]["provinceCode"])
            out.setdefault(key, []).append(row)
        return out

    base_by_key = by_key(source_rows)
    overlay_base = args.guangdong_dir
    if not overlay_base and getattr(args, "nld_dir", None):
        overlay_base = str(Path(args.nld_dir).parent)
    overlay = _overlay_spec(overlay_base, year, level) if case.get("overlay") else None
    if case.get("overlay") and overlay is None:
        totals.fail(case, f"overlay manifest missing for {year} {level}")
        return
    nld_by_key = None
    overlay_ids = set()
    if overlay:
        overlay_ids = overlay["ids"]
        try:
            nld_rows = load_gpkg_rows(overlay["gpkg"], year, level, province)
            nld_by_key = by_key(nld_rows)
        except Exception as exc:
            totals.fail(case, f"Guangdong corrected GPKG {overlay['gpkg']}: {exc}")
            return
        print(f"  overlay: {Path(overlay['manifest']).name} ids={len(overlay_ids)} "
              f"gpkg={overlay['gpkg'].name} rows={len(nld_rows)}")

    selected = []
    if overlay:
        for feature in api_features:
            fid = str(feature.get("properties", {}).get("featureId"))
            if fid in overlay_ids:
                selected.append(feature)
        missing_ids = overlay_ids - {str(f["properties"].get("featureId")) for f in selected}
        if missing_ids:
            totals.fail(case, f"overlay featureIds missing from API: {sorted(missing_ids)}")
    for code in case.get("codes", []):
        matches = [f for f in api_features if str(f["properties"].get("code")) == str(code)]
        if not matches:
            totals.fail(case, f"sample code {code} missing from API")
        selected.extend(matches)
    # de-duplicate while preserving deterministic order
    seen_ids = set()
    ordered = []
    for feature in selected:
        fid = feature.get("properties", {}).get("featureId")
        if fid in seen_ids:
            continue
        seen_ids.add(fid)
        ordered.append(feature)
    selected = ordered[:args.max_sample]

    for index, feature in enumerate(selected):
        totals.sampled += 1
        props = feature.get("properties") or {}
        fid = str(props.get("featureId"))
        use_overlay = bool(overlay and fid in overlay_ids)
        pool = nld_by_key if use_overlay else base_by_key
        row, row_error = _expected_row(pool, props)
        label = f"{props.get('code')} {props.get('name')} ({fid[:10]}…)"
        if row_error:
            totals.mismatch += 1
            totals.fail(case, f"{label}: {row_error}")
            continue

        # Empty geometry detection (source vs API).
        api_geom, api_empty_reason = decode_geojson_geometry(feature.get("geometry"))
        src_geom, src_empty_reason = _ensure_geom(row)
        both_empty = src_geom is None and api_geom is None
        empty_mismatch = (src_geom is None) != (api_geom is None)
        if both_empty or empty_mismatch:
            totals.empty += 1
            reason = f"src={src_empty_reason or 'ok'} api={api_empty_reason or 'ok'}"
            if empty_mismatch:
                totals.mismatch += 1
                totals.fail(case, f"{label}: empty geometry mismatch ({reason})")
            else:
                print(f"  note: {label}: both geometries empty ({reason})")

        prop_diffs = _compare_props(props, row["meta"], year, level)
        if prop_diffs:
            totals.mismatch += 1
            totals.fail(case, f"{label}: attribute/identity mismatch {prop_diffs}")

        if both_empty or empty_mismatch:
            src_stats = geom_stats(None)
            api_stats = geom_stats(None)
            exact = False
            kind = "empty" if both_empty else "empty_mismatch"
            max_dev = None
        else:
            src_stats = geom_stats(src_geom)
            api_stats = geom_stats(api_geom)
            exact = api_geom == src_geom
            if exact:
                totals.exact += 1
                kind = "exact"
            elif (src_stats["parts"] == api_stats["parts"]
                  and src_stats["rings"] == api_stats["rings"]
                  and src_stats["holes"] == api_stats["holes"]):
                totals.precision_diff += 1
                kind = "precision_diff"
            else:
                totals.shape_diff += 1
                kind = "shape_diff"
            max_dev = None
            if not exact and (index == 0 or args.all_dev):
                max_dev = max_boundary_deviation(src_geom, api_geom, args.max_dev_ops)

        # Public package: attributes and featureId must agree exactly; geometry
        # differences are counted separately as precision or shape differences.
        pub_feature = pub_map.get(fid)
        pub_status = "missing"
        if pub_feature is None:
            if _graded_public_absent(year, level, row, graded_fids):
                totals.public_graded_absent += 1
                pub_status = "graded-absent"
            else:
                totals.public_diff += 1
                totals.public_mismatch += 1
                totals.fail(case, f"{label}: featureId missing from public package")
        else:
            pub_props = pub_feature.get("properties")
            pub_geom, pub_empty = decode_geojson_geometry(pub_feature.get("geometry"))
            props_equal = pub_props == props and set(props) == set(PUBLIC_FIELDS)
            geom_equal = pub_geom == api_geom and pub_empty == api_empty_reason
            if props_equal and geom_equal:
                totals.public_exact += 1
                pub_status = "exact"
            elif props_equal and pub_geom is not None and api_geom is not None:
                p_stats = geom_stats(pub_geom)
                if (p_stats["parts"] == api_stats["parts"]
                        and p_stats["rings"] == api_stats["rings"]
                        and p_stats["holes"] == api_stats["holes"]):
                    totals.public_precision_diff += 1
                    pub_status = f"precision_diff(pts {api_stats['points']}->{p_stats['points']})"
                else:
                    totals.public_diff += 1
                    totals.public_shape_diff += 1
                    totals.fail(case, f"{label}: public geometry shape differs from API "
                                      f"(parts/rings/holes {api_stats['parts']}/{api_stats['rings']}/{api_stats['holes']}"
                                      f"->{p_stats['parts']}/{p_stats['rings']}/{p_stats['holes']})")
                    pub_status = "shape_diff"
            else:
                totals.public_diff += 1
                totals.public_mismatch += 1
                if not props_equal:
                    totals.fail(case, f"{label}: public properties differ from API")
                else:
                    totals.fail(case, f"{label}: public geometry empty/type differs from API")
                pub_status = "mismatch"

        # Identity cross-check against public featureId -> code/name mapping.
        if pub_feature is not None:
            pp = pub_feature.get("properties", {})
            if any(str(pp.get(k)) != str(props.get(k)) for k in
                   ("featureId", "code", "name", "level", "year", "provinceCode")):
                totals.fail(case, f"{label}: featureId identity differs between API and public")

        source_note = "NLD" if 2011 <= year <= 2026 else source_label
        dev_text = f" max_dev={max_dev:.6g}deg" if max_dev is not None else ""
        print(f"  feature {label}: {kind} vs {source_note}; "
              f"pts {src_stats['points']}->{api_stats['points']}; "
              f"parts/rings/holes {src_stats['parts']}/{src_stats['rings']}/{src_stats['holes']}->"
              f"{api_stats['parts']}/{api_stats['rings']}/{api_stats['holes']}{dev_text}; "
              f"props_ok={not prop_diffs}; public={pub_status}")

    # Optional future endpoint filter check: GET ...&featureId=<id> per sample.
    if args.by_feature_id and selected:
        for feature in selected:
            target = feature.get("properties", {})
            fid = target.get("featureId")
            try:
                filtered = _http_get_json(
                    args.api, args.endpoint,
                    {"year": year, "level": level, "province": province, "featureId": fid},
                    args.timeout)
            except Exception as exc:
                totals.fail(case, f"featureId={fid}: {exc}")
                continue
            if len(filtered) != 1 or filtered[0].get("properties") != target \
                    or filtered[0].get("geometry") != feature.get("geometry"):
                totals.fail(case, f"featureId={fid}: filter response mismatch "
                                  f"(n={len(filtered)})")
            else:
                totals.feature_id_filter += 1
        print(f"  featureId filter: {totals.feature_id_filter} ok so far")


def check_abnormal_parameters(args, totals):
    """Probe invalid parameters/methods and verify explicit JSON error contract."""
    case = {"name": "abnormal-parameters"}

    def run(label, params, method, want, expect_empty=None):
        try:
            raw = _http_request(args.api, args.endpoint, params, args.timeout, method=method)
        except Exception as exc:
            totals.fail(case, f"{label}: {exc}")
            return
        if raw["status"] != want:
            totals.fail(case, f"{label}: status {raw['status']} != {want} "
                              f"body={raw['body'][:120].decode('utf-8', 'replace')}")
            return
        header_errors = _header_errors(raw["headers"], raw["body"],
                                       require_content=(method != "HEAD"))
        if header_errors:
            totals.fail(case, f"{label}: headers {header_errors}")
            return
        if expect_empty is not None:
            try:
                payload = json.loads(raw["body"].decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                totals.fail(case, f"{label}: invalid JSON {exc}")
                return
            if expect_empty and payload.get("features") != []:
                totals.fail(case, f"{label}: expected empty features, got "
                                  f"{len(payload.get('features', []))}")

    base = {"year": 2026, "level": "province", "province": "440000"}
    probes = [
        ("missing-year", {"level": "province", "province": "all"}, 400, None),
        ("bad-year", {"year": "abcd", "level": "province", "province": "all"}, 400, None),
        ("year-1948", {"year": 1948, "level": "province", "province": "all"}, 400, None),
        ("year-2027", {"year": 2027, "level": "province", "province": "all"}, 400, None),
        ("bad-level", {"year": 2026, "level": "town", "province": "440000"}, 400, None),
        ("missing-level", {"year": 2026, "province": "440000"}, 400, None),
        ("no-province", {"year": 2026, "level": "province"}, 400, None),
        ("empty-province", {"year": 2026, "level": "province", "province": ""}, 400, None),
        ("bad-province", {"year": 2026, "level": "province", "province": "44000"}, 400, None),
        ("county-all", {"year": 2026, "level": "county", "province": "all"}, 400, None),
        ("prefecture-all", {"year": 2026, "level": "prefecture", "province": "all"}, 400, None),
        ("bad-featureId", {"year": 2026, "level": "province", "province": "all",
                           "featureId": "\x01"}, 400, None),
        ("nonexistent-featureId", {"year": 2026, "level": "province", "province": "all",
                                   "featureId": "no-such-id"}, 200, True),
    ]
    for label, params, want, expect_empty in probes:
        run(label, params, "GET", want, expect_empty)
    # POST/OPTIONS 仅允许 GET 的原始精度接口应显式 405，仍返回 JSON。
    run("method-post", base, "POST", 405, None)
    run("method-options", base, "OPTIONS", 405, None)


def _resolve_configured_dir(override, env_name, required=True):
    if override:
        return Path(override)
    detail = ""
    if local_paths is not None:
        try:
            return Path(local_paths.get_path(env_name))
        except (RuntimeError, OSError, ValueError) as exc:
            detail = str(exc)
    else:
        detail = "local_paths helper unavailable in this extraction"
    if required:
        raise SystemExit(f"missing path config {env_name}: {detail}; pass explicit CLI directory")
    return None


def main(argv=None):
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api", default="http://127.0.0.1:8912")
    parser.add_argument("--endpoint", default="/api/native-features",
                        help="default /api/native-features (raw native geometry)")
    parser.add_argument("--by-feature-id", action="store_true",
                        help="also test GET ...&featureId=<id> per sampled feature")
    parser.add_argument("--check-abnormal", action="store_true",
                        help="also probe invalid parameters/methods and response headers")
    parser.add_argument("--strict", action="store_true",
                        help="fail unless API geometry exactly equals native geometry")
    parser.add_argument("--cases", default="", help="comma-separated case names (default: all)")
    parser.add_argument("--max-sample", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--max-dev-ops", type=int, default=120000,
                        help="cap for max boundary deviation sampling per feature (default 120000)")
    parser.add_argument("--all-dev", action="store_true",
                        help="compute boundary deviation for every sampled feature, not just the first")
    parser.add_argument("--r1-dir", default=None, help="default: CTAMAP_R1_GPKG_DIR (env or runtime/paths.json)")
    parser.add_argument("--r2-dir", default=None, help="default: CTAMAP_R2_GPKG_DIR (env or runtime/paths.json)")
    parser.add_argument("--guangdong-dir", default=None, help="default: CTAMAP_ISLAND_DIR (overlay manifest dir; legacy parent dir accepted)")
    parser.add_argument("--nld-dir", default=None, help="default: CTAMAP_ISLAND_DIR/../corrected (T{year}_NLD.gpkg; required for 2011-2026, no R1 fallback)")
    parser.add_argument("--graded-dir", default=None, help="default: CTAMAP_GRADED_DIR (env or runtime/paths.json)")
    parser.add_argument("--public-root", default=str(root / "runtime" / "cloud-release"))
    parser.add_argument("--list-cases", action="store_true")
    args = parser.parse_args(argv)

    if args.list_cases:
        for case in DEFAULT_CASES:
            print(f"{case['name']}: {case['year']} {case['level']} {case['province']} "
                  f"source={_expected_source_label(case['year'])} "
                  f"codes={case.get('codes')} overlay={bool(case.get('overlay'))}")
        return 0
    wanted = {x.strip() for x in args.cases.split(",") if x.strip()}
    cases = [c for c in DEFAULT_CASES if not wanted or c["name"] in wanted]
    if wanted and {c["name"] for c in cases} != wanted:
        print(f"unknown cases: {sorted(wanted - {c['name'] for c in cases})}", file=sys.stderr)
        return 2
    args.r1_dir = str(_resolve_configured_dir(args.r1_dir, "CTAMAP_R1_GPKG_DIR"))
    args.r2_dir = str(_resolve_configured_dir(args.r2_dir, "CTAMAP_R2_GPKG_DIR"))
    args.graded_dir = str(_resolve_configured_dir(args.graded_dir, "CTAMAP_GRADED_DIR"))
    island_dir = _resolve_configured_dir(args.guangdong_dir, "CTAMAP_ISLAND_DIR", required=False)
    args.guangdong_dir = str(island_dir) if island_dir is not None else None

    totals = Totals()
    if args.check_abnormal:
        check_abnormal_parameters(args, totals)
    for case in cases:
        try:
            verify_case(case, args, totals)
        except Exception as exc:
            totals.fail(case, f"unexpected error: {exc}")

    print("\n== SUMMARY ==")
    print(f"cases={totals.cases} sampled={totals.sampled} "
          f"exact_vs_source={totals.exact} precision_diff={totals.precision_diff} "
          f"shape_diff={totals.shape_diff} mismatch={totals.mismatch} "
          f"empty={totals.empty} public_exact={totals.public_exact} "
          f"public_precision_diff={totals.public_precision_diff} "
          f"public_shape_diff={totals.public_shape_diff} "
          f"public_mismatch={totals.public_mismatch} "
          f"public_graded_absent={totals.public_graded_absent} "
          f"featureId_filter_ok={totals.feature_id_filter} "
          f"failures={totals.failures}")
    if args.strict and (totals.precision_diff or totals.shape_diff):
        print("STRICT: native geometry differs from source", file=sys.stderr)
        return 1
    return 1 if totals.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
