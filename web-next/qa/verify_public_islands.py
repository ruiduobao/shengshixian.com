#!/usr/bin/env python3
"""Independent read-only verification of a public CTAmap release root.

Expected layout::

    <root>/packages/YYYY/features/{province,prefecture,county}/...
    <root>/downloads/TYYYY.gpkg

For every selected year (default 1949-2026):
  * public cloud package shards and the yearly public GPKG are checked to
    contain exactly the same features, in the same FID/featureId order, with
    identical public attributes and geometry, and no private fields;
  * for 2011-2026, both the Guangdong cloud shards and the yearly GPKG are
    checked for the two island points:
      - inner 113.8, 22.4133      -> uniquely Shenzhen Nanshan
      - outer 114.036352, 22.101290 -> uniquely Zhuhai Xiangzhou
    (at both county and prefecture levels).

The script uses only the Python standard library, opens everything read-only,
and processes one year/layer at a time so the full 78-year release stays low
in memory.  It never modifies the release root or writes reports.

Exit codes: 0 pass, 1 verification failure, 2 setup/usage error.

Examples:
  python -B qa/verify_public_islands.py --root runtime/cloud-release
  python -B qa/verify_public_islands.py --root runtime/cloud-public \
      --years 2026 --packages-only
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import struct
import sys
from pathlib import Path

LEVELS = ("province", "prefecture", "county")
FIELDS = (
    "featureId",
    "code",
    "name",
    "level",
    "provinceCode",
    "provinceName",
    "year",
    "kind",
)
ALL_YEARS = tuple(range(1949, 2027))
ISLAND_YEARS = frozenset(range(2011, 2027))
ISLAND_PROVINCE = "440000"
POINTS = {
    "inner": (113.8, 22.4133),
    "outer": (114.036352, 22.101290),
}
ISLAND_EXPECT = {
    "inner": {
        "county": ("440305", "南山区"),
        "prefecture": ("440300", "深圳市"),
    },
    "outer": {
        "county": ("440402", "香洲区"),
        "prefecture": ("440400", "珠海市"),
    },
}
CODE_RE = re.compile(r"^[0-9]{6}$")
UNSAFE_RE = re.compile(r"[\x00-\x1f\x7f/\\]")
MAX_ERRORS = 400


class Report:
    def __init__(self):
        self.messages = []
        self.total = 0

    def fail(self, message):
        self.total += 1
        if len(self.messages) < MAX_ERRORS:
            self.messages.append(message)

    def add(self, message):
        self.fail(message)


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def is_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise ValueError(f"cannot read {path.name}: {exc}") from exc


def safe_text(value, allow_none=False, allow_empty=False):
    if value is None:
        return allow_none
    return (
        isinstance(value, str)
        and (allow_empty or len(value) > 0)
        and len(value) <= 256
        and UNSAFE_RE.search(value) is None
    )


def parse_years(text):
    years = set()
    for item in text.split(","):
        item = item.strip()
        if not item:
            raise ValueError("empty year item")
        parts = item.split("-")
        if len(parts) == 1:
            years.add(int(parts[0]))
        elif len(parts) == 2:
            start, end = int(parts[0]), int(parts[1])
            if start > end:
                raise ValueError("year range is reversed")
            years.update(range(start, end + 1))
        else:
            raise ValueError("invalid year range")
    if not years or min(years) < 1949 or max(years) > 2026:
        raise ValueError("years must be between 1949 and 2026")
    return sorted(years)


# ---------------------------------------------------------------------------
# Geometry handling (standard library only)


def canonical_geojson_geometry(geometry):
    """Return multipolygon coordinates as nested tuples, or None."""
    if geometry is None:
        return None
    if not isinstance(geometry, dict) or set(geometry) != {"type", "coordinates"}:
        raise ValueError("invalid geometry object")
    kind = geometry.get("type")
    coordinates = geometry.get("coordinates")
    if kind == "Polygon":
        polygons = [coordinates]
    elif kind == "MultiPolygon":
        polygons = coordinates
    else:
        raise ValueError(f"unsupported geometry type: {kind!r}")
    if not isinstance(polygons, list) or not polygons:
        raise ValueError("empty geometry")
    result = []
    for polygon in polygons:
        if not isinstance(polygon, list) or not polygon:
            raise ValueError("empty polygon")
        rings = []
        for ring in polygon:
            if not isinstance(ring, list) or len(ring) < 4:
                raise ValueError("invalid linear ring")
            points = []
            for point in ring:
                if not isinstance(point, list) or len(point) != 2:
                    raise ValueError("invalid point")
                x, y = point
                if not is_number(x) or not is_number(y):
                    raise ValueError("invalid coordinate")
                x, y = float(x), float(y)
                if not (-180.0 <= x <= 180.0 and -90.0 <= y <= 90.0):
                    raise ValueError("coordinate out of range")
                points.append((x, y))
            if points[0] != points[-1]:
                raise ValueError("unclosed linear ring")
            rings.append(tuple(points))
        result.append(tuple(rings))
    return tuple(result)


def _read_wkb_polygon(endian, data, pos):
    if pos + 4 > len(data):
        raise ValueError("truncated WKB polygon")
    ring_count = struct.unpack_from(endian + "I", data, pos)[0]
    pos += 4
    if ring_count == 0 or ring_count > 10000:
        raise ValueError("invalid WKB ring count")
    rings = []
    for _ in range(ring_count):
        if pos + 4 > len(data):
            raise ValueError("truncated WKB ring")
        point_count = struct.unpack_from(endian + "I", data, pos)[0]
        pos += 4
        if point_count < 4 or point_count > 50_000_000:
            raise ValueError("invalid WKB point count")
        size = point_count * 16
        if pos + size > len(data):
            raise ValueError("truncated WKB coordinates")
        values = struct.unpack_from(endian + str(point_count * 2) + "d", data, pos)
        pos += size
        points = []
        for index in range(0, len(values), 2):
            x = float(values[index])
            y = float(values[index + 1])
            if not (math.isfinite(x) and math.isfinite(y)):
                raise ValueError("non-finite coordinate")
            if not (-180.0 <= x <= 180.0 and -90.0 <= y <= 90.0):
                raise ValueError("coordinate out of range")
            points.append((x, y))
        if points[0] != points[-1]:
            raise ValueError("unclosed WKB ring")
        rings.append(tuple(points))
    return tuple(rings), pos


def _read_wkb_geometry(data, pos):
    if pos + 5 > len(data):
        raise ValueError("truncated WKB header")
    order = data[pos]
    if order == 1:
        endian = "<"
    elif order == 0:
        endian = ">"
    else:
        raise ValueError("invalid WKB byte order")
    pos += 1
    gtype = struct.unpack_from(endian + "I", data, pos)[0]
    pos += 4
    if gtype == 3:
        rings, pos = _read_wkb_polygon(endian, data, pos)
        return 3, rings, pos
    if gtype == 6:
        if pos + 4 > len(data):
            raise ValueError("truncated WKB multipolygon")
        count = struct.unpack_from(endian + "I", data, pos)[0]
        pos += 4
        if count == 0 or count > 100000:
            raise ValueError("invalid WKB polygon count")
        polygons = []
        for _ in range(count):
            child_type, rings, pos = _read_wkb_geometry(data, pos)
            if child_type != 3:
                raise ValueError("multipolygon child is not a polygon")
            polygons.append(rings)
        return 6, tuple(polygons), pos
    raise ValueError(f"unsupported WKB geometry type: {gtype}")


def canonical_gpkg_geometry(blob):
    """Decode a GeoPackage geometry blob to multipolygon coordinate tuples."""
    if blob is None:
        return None
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        raise ValueError("GPKG geometry is not binary")
    data = bytes(blob)
    if len(data) < 8 or data[:2] != b"GP" or data[2] != 0:
        raise ValueError("invalid GPKG geometry header")
    flags = data[3]
    if flags & 0xE0 or flags & 0x10:
        raise ValueError("unsupported or empty GPKG geometry flags")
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
    kind, coordinates, end = _read_wkb_geometry(data, offset)
    if end != len(data):
        raise ValueError("trailing bytes in GPKG geometry")
    return (coordinates,) if kind == 3 else coordinates


def _point_on_segment(point, a, b):
    x, y = point
    ax, ay = a
    bx, by = b
    cross = (x - ax) * (by - ay) - (y - ay) * (bx - ax)
    if abs(cross) > 1e-12:
        return False
    return (
        min(ax, bx) - 1e-12 <= x <= max(ax, bx) + 1e-12
        and min(ay, by) - 1e-12 <= y <= max(ay, by) + 1e-12
    )


def _point_in_ring(point, ring):
    x, y = point
    inside = False
    for a, b in zip(ring, ring[1:]):
        if _point_on_segment(point, a, b):
            return True
        ax, ay = a
        bx, by = b
        if (ay > y) != (by > y):
            cross_x = (bx - ax) * (y - ay) / (by - ay) + ax
            if x < cross_x:
                inside = not inside
    return inside


def geometry_covers_point(canonical, point):
    if canonical is None:
        return False
    for polygon in canonical:
        if _point_in_ring(point, polygon[0]):
            if not any(_point_in_ring(point, hole) for hole in polygon[1:]):
                return True
    return False


# ---------------------------------------------------------------------------
# Package validation


def validate_catalog(package, year):
    path = package / "catalog.json"
    if not path.is_file():
        raise ValueError("missing catalog.json")
    catalog = read_json(path)
    if not isinstance(catalog, dict):
        raise ValueError("catalog is not an object")
    if catalog.get("year") != year or isinstance(catalog.get("year"), bool):
        raise ValueError("catalog year mismatch")
    allowed_top = {"year", "sourceYear", "inherited", "levels", "revision"}
    extra_top = set(catalog) - allowed_top
    if extra_top:
        raise ValueError("catalog has unexpected fields: " + ", ".join(sorted(extra_top)))
    levels = catalog.get("levels")
    if not isinstance(levels, dict) or set(levels) != set(LEVELS):
        raise ValueError("catalog levels do not match province/prefecture/county")
    parsed = {}
    for level in LEVELS:
        items = levels[level]
        if not isinstance(items, list) or not items:
            raise ValueError(f"catalog {level} level is empty")
        used = set()
        clean_items = []
        for item in items:
            if not isinstance(item, dict) or set(item) != {"code", "name", "count", "bbox"}:
                raise ValueError(f"invalid catalog {level} item fields")
            code = item.get("code")
            name = item.get("name")
            count = item.get("count")
            bbox = item.get("bbox")
            if not isinstance(code, str) or not CODE_RE.fullmatch(code) or code in used:
                raise ValueError(f"invalid or duplicate catalog {level} code")
            used.add(code)
            if not safe_text(name):
                raise ValueError(f"invalid catalog {level} name for {code}")
            if not is_int(count) or count < 0:
                raise ValueError(f"invalid catalog {level} count for {code}")
            if bbox is not None:
                if (
                    not isinstance(bbox, list)
                    or len(bbox) != 4
                    or any(not is_number(v) for v in bbox)
                    or bbox[0] > bbox[2]
                    or bbox[1] > bbox[3]
                ):
                    raise ValueError(f"invalid catalog {level} bbox for {code}")
            clean_items.append({"code": code, "name": name, "count": count, "bbox": bbox})
        parsed[level] = clean_items
    return parsed


def validate_feature(raw, year, level, expected_province):
    if not isinstance(raw, dict) or set(raw) != {"type", "properties", "geometry"}:
        raise ValueError("invalid feature object fields")
    if raw.get("type") != "Feature":
        raise ValueError("feature type is not Feature")
    props = raw.get("properties")
    if not isinstance(props, dict):
        raise ValueError("feature properties is not an object")
    if set(props) != set(FIELDS):
        extras = sorted(set(props) - set(FIELDS))
        missing = sorted(set(FIELDS) - set(props))
        detail = []
        if extras:
            detail.append("unexpected=" + ",".join(extras))
        if missing:
            detail.append("missing=" + ",".join(missing))
        raise ValueError("feature properties mismatch (" + "; ".join(detail) + ")")
    feature_id = props.get("featureId")
    code = props.get("code")
    name = props.get("name")
    feature_level = props.get("level")
    province_code = props.get("provinceCode")
    province_name = props.get("provinceName")
    feature_year = props.get("year")
    kind = props.get("kind")
    if not safe_text(feature_id):
        raise ValueError("invalid featureId")
    # Original public shard fields may be empty (for example kind or code for
    # non-administrative aggregate features); only identity fields must be
    # non-empty.  Values must still be short printable strings or null.
    for field in ("code", "provinceName", "kind"):
        if not safe_text(props.get(field), allow_none=True, allow_empty=True):
            raise ValueError(f"invalid {field}: {props.get(field)!r}")
    if not safe_text(name):
        raise ValueError(f"invalid name for {code}")
    if feature_level != level:
        raise ValueError(f"level mismatch: {feature_level!r} != {level!r}")
    if not isinstance(province_code, str) or not CODE_RE.fullmatch(province_code):
        raise ValueError(f"invalid provinceCode: {province_code!r}")
    if expected_province is not None and province_code != expected_province:
        raise ValueError(
            f"provinceCode {province_code} does not match shard {expected_province}"
        )
    if not is_int(feature_year) or feature_year != year:
        raise ValueError(f"year mismatch: {feature_year!r} != {year}")
    geometry = canonical_geojson_geometry(raw.get("geometry"))
    return props, geometry


def check_feature(context, raw, year, level, expected_province):
    props, geometry = validate_feature(raw, year, level, expected_province)
    return props, geometry


def load_fc(path):
    if not path.is_file():
        raise ValueError(f"missing file {path.name}")
    fc = read_json(path)
    if not isinstance(fc, dict) or set(fc) != {"type", "features"}:
        raise ValueError(f"{path.name}: invalid FeatureCollection fields")
    if fc.get("type") != "FeatureCollection":
        raise ValueError(f"{path.name}: type is not FeatureCollection")
    features = fc.get("features")
    if not isinstance(features, list):
        raise ValueError(f"{path.name}: features is not a list")
    return features


def verify_level(
    package,
    year,
    level,
    items,
    gpkg_con,
    gpkg_count,
    report,
):
    table = f"T{year}_{level}"
    cursor = None
    row_iter = None
    if gpkg_con is not None and gpkg_count is not None:
        try:
            cursor = gpkg_con.execute(
                f'SELECT fid, "featureId", "code", "name", "level", '
                f'"provinceCode", "provinceName", "year", "kind", geom '
                f'FROM "{table}" ORDER BY fid'
            )
            row_iter = iter(cursor)
        except sqlite3.Error as exc:
            report.fail(f"{year} {level}: cannot read GPKG table {table}: {exc}")
            cursor = None
            row_iter = None
    expected_row = 0
    actual_counts = {}

    def process(features, expected_province, scope):
        nonlocal expected_row, row_iter
        for raw in features:
            expected_row += 1
            context = f"{year} {level} {scope} row={expected_row}"
            props = None
            pgeom = None
            try:
                props, pgeom = validate_feature(raw, year, level, expected_province)
                if props is not None:
                    actual_counts[props["provinceCode"]] = (
                        actual_counts.get(props["provinceCode"], 0) + 1
                    )
            except ValueError as exc:
                report.fail(f"{context}: invalid feature: {exc}")
            if row_iter is None:
                continue
            try:
                row = next(row_iter)
            except StopIteration:
                report.fail(f"{context}: GPKG has fewer rows than package")
                row_iter = None
                continue
            if props is None:
                continue
            if row[0] != expected_row:
                report.fail(f"{context}: FID mismatch: GPKG fid={row[0]}")
            row_values = row[1:9]
            for field, expected, actual in zip(FIELDS, (props[k] for k in FIELDS), row_values):
                if field == "year":
                    if not is_int(actual) or actual != expected:
                        report.fail(
                            f"{context}: GPKG attribute mismatch {field}: "
                            f"package={expected!r} gpkg={actual!r}"
                        )
                elif actual != expected:
                    report.fail(
                        f"{context}: GPKG attribute mismatch {field}: "
                        f"package={expected!r} gpkg={actual!r}"
                    )
            geom_error = False
            try:
                ggeom = canonical_gpkg_geometry(row[9])
            except ValueError as exc:
                report.fail(f"{context}: invalid GPKG geometry: {exc}")
                geom_error = True
            if not geom_error and ggeom != pgeom:
                report.fail(f"{context}: GPKG geometry differs from package")

    try:
        if level == "province":
            path = package / "features" / "province" / "all.json"
            features = load_fc(path)
            process(features, None, "all")
            expected_counts = {item["code"]: item["count"] for item in items if item["count"]}
            actual = {code: count for code, count in actual_counts.items() if count}
            if actual != expected_counts:
                report.fail(
                    f"{year} province: catalog counts {expected_counts} != package counts {actual}"
                )
        else:
            for item in sorted(items, key=lambda entry: entry["code"]):
                code = item["code"]
                path = package / "features" / level / (code + ".json")
                try:
                    features = load_fc(path)
                except ValueError as exc:
                    report.fail(f"{year} {level}/{code}: {exc}")
                    continue
                if len(features) != item["count"]:
                    report.fail(
                        f"{year} {level}/{code}: catalog count {item['count']} "
                        f"!= shard feature count {len(features)}"
                    )
                process(features, code, code)
            expected_counts = {item["code"]: item["count"] for item in items if item["count"]}
            actual = {code: count for code, count in actual_counts.items() if count}
            if actual != expected_counts:
                report.fail(
                    f"{year} {level}: catalog counts {expected_counts} != package counts {actual}"
                )
        if row_iter is not None:
            try:
                extra = next(row_iter)
                report.fail(
                    f"{year} {level}: GPKG has extra rows beyond package "
                    f"(next fid={extra[0]})"
                )
            except StopIteration:
                pass
        if gpkg_con is not None and gpkg_count is not None:
            if expected_row != gpkg_count:
                report.fail(
                    f"{year} {level}: package rows {expected_row} != GPKG rows {gpkg_count}"
                )
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except sqlite3.Error:
                pass


# ---------------------------------------------------------------------------
# GPKG schema


def open_gpkg(path):
    resolved = path.resolve(strict=True)
    if Path(str(resolved) + "-wal").exists():
        raise RuntimeError(f"WAL file exists for {path.name}; refusing immutable open")
    con = sqlite3.connect(resolved.as_uri() + "?mode=ro&immutable=1", uri=True)
    con.execute("PRAGMA query_only=ON")
    return con


def validate_gpkg_schema(con, year, report):
    expected_tables = {f"T{year}_{level}" for level in LEVELS}
    try:
        tables = {
            row[0]
            for row in con.execute(
                "SELECT table_name FROM gpkg_contents WHERE data_type='features'"
            )
        }
    except sqlite3.Error as exc:
        report.fail(f"{year}: cannot read GPKG gpkg_contents: {exc}")
        return None
    if tables != expected_tables:
        report.fail(
            f"{year}: GPKG layers {sorted(tables)} != expected {sorted(expected_tables)}"
        )
        return None
    counts = {}
    schema_ok = True
    for level in LEVELS:
        table = f"T{year}_{level}"
        try:
            geometry = con.execute(
                "SELECT column_name, geometry_type_name, srs_id, z, m "
                "FROM gpkg_geometry_columns WHERE table_name=?",
                (table,),
            ).fetchall()
            if geometry != [("geom", "MULTIPOLYGON", 4326, 0, 0)]:
                report.fail(f"{year} {level}: unexpected GPKG geometry column: {geometry!r}")
                schema_ok = False
                continue
            columns = con.execute(f'PRAGMA table_info("{table}")').fetchall()
            names = [row[1] for row in columns]
            expected_names = ["fid", "geom", *FIELDS]
            if names != expected_names:
                extras = sorted(set(names) - set(expected_names))
                missing = sorted(set(expected_names) - set(names))
                detail = []
                if extras:
                    detail.append("unexpected=" + ",".join(extras))
                if missing:
                    detail.append("missing=" + ",".join(missing))
                report.fail(
                    f"{year} {level}: GPKG columns mismatch (" + "; ".join(detail) + ")"
                )
                schema_ok = False
                continue
            types = {row[1]: (row[2] or "").upper() for row in columns}
            if types.get("year") != "INTEGER":
                report.fail(f"{year} {level}: GPKG year column is not INTEGER")
                schema_ok = False
            for field in FIELDS:
                if field != "year" and types.get(field) != "TEXT":
                    report.fail(f"{year} {level}: GPKG {field} column is not TEXT")
                    schema_ok = False
            counts[level] = con.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
        except sqlite3.Error as exc:
            report.fail(f"{year} {level}: cannot inspect GPKG schema: {exc}")
            schema_ok = False
    return counts if schema_ok else None


# ---------------------------------------------------------------------------
# Islands


def package_island_hits(package, year, level, report):
    path = package / "features" / level / (ISLAND_PROVINCE + ".json")
    try:
        features = load_fc(path)
    except ValueError as exc:
        report.fail(f"{year} {level}/{ISLAND_PROVINCE} island check: {exc}")
        return None
    hits = {name: [] for name in POINTS}
    for raw in features:
        try:
            if not isinstance(raw, dict):
                continue
            props = raw.get("properties")
            if not isinstance(props, dict) or props.get("provinceCode") != ISLAND_PROVINCE:
                continue
            geom = canonical_geojson_geometry(raw.get("geometry"))
            for name, point in POINTS.items():
                if geometry_covers_point(geom, point):
                    hits[name].append(
                        {
                            "featureId": props.get("featureId"),
                            "code": props.get("code"),
                            "name": props.get("name"),
                        }
                    )
        except ValueError:
            continue
    return hits


def gpkg_island_hits(con, year, level, report):
    table = f"T{year}_{level}"
    hits = {name: [] for name in POINTS}
    try:
        cursor = con.execute(
            f'SELECT fid, "featureId", "code", "name", geom FROM "{table}"'
        )
    except sqlite3.Error as exc:
        report.fail(f"{year} {level} GPKG island check: cannot read table: {exc}")
        return None
    try:
        for row in cursor:
            try:
                geom = canonical_gpkg_geometry(row[4])
            except ValueError as exc:
                report.fail(f"{year} {level} GPKG island check: invalid geometry: {exc}")
                continue
            for name, point in POINTS.items():
                if geometry_covers_point(geom, point):
                    hits[name].append(
                        {
                            "fid": row[0],
                            "featureId": row[1],
                            "code": row[2],
                            "name": row[3],
                        }
                    )
    finally:
        cursor.close()
    return hits


def check_island_result(source, year, level, hits, report):
    if hits is None:
        return
    for point_name in POINTS:
        expected_code, expected_name = ISLAND_EXPECT[point_name][level]
        point = POINTS[point_name]
        matches = hits.get(point_name, [])
        if len(matches) != 1:
            summary = [
                f"{item.get('code')} {item.get('name')}" for item in matches[:5]
            ]
            report.fail(
                f"{year} {level} {source} {point_name} {point[0]},{point[1]}: "
                f"expected unique {expected_code} {expected_name}, "
                f"got {len(matches)} hit(s) {summary}"
            )
            continue
        actual = matches[0]
        if actual.get("code") != expected_code or actual.get("name") != expected_name:
            report.fail(
                f"{year} {level} {source} {point_name} {point[0]},{point[1]}: "
                f"expected {expected_code} {expected_name}, "
                f"got {actual.get('code')} {actual.get('name')} "
                f"(featureId={actual.get('featureId')})"
            )


# ---------------------------------------------------------------------------
# Year verification


def verify_year(root, year, packages_only, report):
    package = root / "packages" / str(year)
    catalog = None
    package_exists = package.is_dir()
    if not package_exists:
        report.fail(f"{year}: missing package directory packages/{year}")
    else:
        try:
            catalog = validate_catalog(package, year)
        except ValueError as exc:
            report.fail(f"{year}: invalid catalog: {exc}")

    gpkg_con = None
    gpkg_counts = None
    if not packages_only:
        download = root / "downloads" / f"T{year}.gpkg"
        if not download.is_file():
            report.fail(f"{year}: missing downloads/T{year}.gpkg")
        else:
            try:
                gpkg_con = open_gpkg(download)
                gpkg_counts = validate_gpkg_schema(gpkg_con, year, report)
            except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
                report.fail(f"{year}: cannot open GPKG: {exc}")
                if gpkg_con is not None:
                    gpkg_con.close()
                    gpkg_con = None

    try:
        if package_exists and catalog is not None:
            for level in LEVELS:
                verify_level(
                    package,
                    year,
                    level,
                    catalog[level],
                    gpkg_con if gpkg_counts is not None else None,
                    gpkg_counts.get(level) if gpkg_counts is not None else None,
                    report,
                )
        if year in ISLAND_YEARS:
            if package_exists:
                for level in ("prefecture", "county"):
                    hits = package_island_hits(package, year, level, report)
                    check_island_result("package", year, level, hits, report)
            if gpkg_con is not None:
                for level in ("prefecture", "county"):
                    hits = gpkg_island_hits(gpkg_con, year, level, report)
                    check_island_result("gpkg", year, level, hits, report)
    finally:
        if gpkg_con is not None:
            gpkg_con.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        required=True,
        help="release root containing packages/ and downloads/",
    )
    parser.add_argument(
        "--years",
        default="1949-2026",
        help="comma/range list of years to check (default: 1949-2026)",
    )
    parser.add_argument(
        "--packages-only",
        action="store_true",
        help="skip downloads/TYYYY.gpkg checks (useful for an old package-only root)",
    )
    args = parser.parse_args()
    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"ERROR: release root not found: {root}", file=sys.stderr)
        return 2
    try:
        years = parse_years(args.years)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    report = Report()
    for year in years:
        try:
            verify_year(root, year, args.packages_only, report)
        except Exception as exc:  # keep checking other years but surface the failure
            report.fail(f"{year}: unexpected verification error: {exc}")
    for message in report.messages:
        print("FAIL " + message)
    if report.total > len(report.messages):
        print(f"FAIL ... {report.total - len(report.messages)} more failure(s) omitted")
    if report.total:
        print(
            f"FAIL: {report.total} failure(s) across {len(years)} year(s) "
            f"under {root}"
        )
        return 1
    mode = "packages only" if args.packages_only else "packages and downloads"
    print(
        f"PASS: {len(years)} year(s) verified ({mode}) under {root}"
    )
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
