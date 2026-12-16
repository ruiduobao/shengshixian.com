#!/usr/bin/env python3
"""Build experimental province edit layers from native county or prefecture coverage.

Requires Shapely >= 2.1 and GEOS >= 3.12. The tolerance is in EPSG:4326
coordinate degrees. Inputs are read only; existing output is never replaced.
"""

import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import shapely
from shapely.geometry import Point, Polygon, mapping


ROOT = Path(__file__).resolve().parent.parent
LEVELS = ("county", "prefecture")
PUBLIC_FIELDS = {
    "featureId", "code", "name", "level", "provinceCode", "provinceName",
    "year", "kind",
}


def config_path(name):
    value = os.environ.get(name)
    if not value:
        config_file = Path(os.environ.get("CTAMAP_PATHS_FILE", ROOT / "runtime" / "paths.json"))
        if not config_file.is_absolute():
            config_file = ROOT / config_file
        with config_file.open(encoding="utf-8") as file:
            value = json.load(file)[name]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing path configuration: {name}")
    path = Path(value.strip()).expanduser()
    return path if path.is_absolute() else ROOT / path


def verified_guangdong_source(year, source):
    # Use the same approved manifest, receipt, catalog and file hash checks as
    # the server. Missing overlays must be fatal for these years.
    sys.path.insert(0, str(ROOT / "server"))
    import island_overlay

    overlay_dir = config_path("CTAMAP_ISLAND_DIR")
    corrected = overlay_dir.parent / "corrected" / f"T{year}_NLD.gpkg"
    overlay = island_overlay.load_overlay(
        overlay_dir, year, config_path("CTAMAP_CATALOG"), source, corrected, "R1"
    )
    if overlay is None:
        raise ValueError(f"Approved island correction is missing for {year}")
    path, version = island_overlay.resolve_download(overlay, year, source, "R1")
    if version != "R1" or Path(path).resolve() != corrected.resolve():
        raise ValueError("Unexpected corrected source")
    return Path(path)


def read_gpkg_geometry(blob):
    if not blob or blob[:2] != b"GP" or blob[2] != 0:
        raise ValueError("Invalid GeoPackage geometry header")
    flags = blob[3]
    envelope_type = (flags >> 1) & 7
    if envelope_type > 4 or flags & 0x10:
        raise ValueError("Unsupported or empty GeoPackage geometry")
    srs = int.from_bytes(blob[4:8], "little" if flags & 1 else "big", signed=True)
    if srs != 4326:
        raise ValueError(f"Expected EPSG:4326, got {srs}")
    return shapely.from_wkb(blob[8 + (0, 32, 48, 48, 64)[envelope_type]:])


def ring_counts(geom):
    polygons = geom.geoms if geom.geom_type == "MultiPolygon" else (geom,)
    polygons = list(polygons)
    return len(polygons), sum(len(p.interiors) for p in polygons)


def verify_correspondence(before, after):
    def polygons(geom):
        return list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]

    def match(left, right):
        if len(left) != len(right):
            return False
        if not left:
            return True
        tree = shapely.STRtree(right)
        used = set()
        for item in left:
            candidates = [int(i) for i in tree.query(item, predicate="intersects")
                          if item.intersection(right[int(i)]).area > 0]
            if len(candidates) != 1 or candidates[0] in used:
                return False
            used.add(candidates[0])
        return len(used) == len(right)

    old, new = polygons(before), polygons(after)
    return match(old, new) and match(
        [Polygon(ring) for polygon in old for ring in polygon.interiors],
        [Polygon(ring) for polygon in new for ring in polygon.interiors],
    )


def verify_island_ownership(level, keys, geometries):
    # Checked both before and after simplification; any ambiguity is fatal.
    expected = {"county": ("440305", "440402"),
                "prefecture": ("440300", "440400")}[level]
    for point, code in ((Point(113.8, 22.412), expected[0]),
                        (Point(114.03, 22.1), expected[1])):
        owners = [key[0] for key, geom in zip(keys, geometries) if geom.covers(point)]
        if owners != [code]:
            raise ValueError(f"Island guard point {point.wkt} has unexpected owners {owners}; expected {code}")


def build_one(db, year, level, province, tolerance, output_root):
    public = ROOT / "runtime" / "cloud-release" / "packages" / str(year) / "features" / level / f"{province}.json"
    output = output_root / str(year) / "features" / level / f"{province}.json"
    with public.open(encoding="utf-8") as file:
        collection = json.load(file)
    if collection.get("type") != "FeatureCollection" or not isinstance(collection.get("features"), list):
        raise ValueError("Invalid public FeatureCollection")

    layer = f"T{year}_{level}"
    columns = db.execute("SELECT srs_id FROM gpkg_geometry_columns WHERE table_name=? AND column_name='geom'", (layer,)).fetchall()
    if columns != [(4326,)]:
        raise ValueError("Expected a single EPSG:4326 geometry column")
    rows = db.execute(f'SELECT "区划码", "地名", "geom" FROM "{layer}" WHERE "省级码"=?', (province,)).fetchall()

    native = {}
    for code, name, blob in rows:
        key = (code, name)
        if not code or not name or key in native:
            raise ValueError(f"Missing or duplicate native key: {key}")
        geom = read_gpkg_geometry(blob)
        if geom.geom_type not in ("Polygon", "MultiPolygon") or geom.is_empty or not geom.is_valid:
            raise ValueError(f"Invalid native geometry: {key}")
        native[key] = geom

    features = collection["features"]
    keys, ids = [], set()
    for feature in features:
        props = feature.get("properties", {})
        if feature.get("type") != "Feature" or set(props) != PUBLIC_FIELDS:
            raise ValueError("Unexpected public feature schema")
        key = (props["code"], props["name"])
        fid = props["featureId"]
        if (not fid or fid in ids or key in keys or props["level"] != level
                or props["provinceCode"] != province or props["year"] != year):
            raise ValueError(f"Invalid or duplicate public identity: {key}")
        keys.append(key)
        ids.add(fid)
    if not keys or set(keys) != set(native):
        raise ValueError(f"Native/public keys differ: missing={set(keys) - set(native)}, extra={set(native) - set(keys)}")

    geometries = [native[key] for key in keys]
    if province == "440000" and year >= 2011:
        verify_island_ownership(level, keys, geometries)
    if not shapely.coverage_is_valid(geometries):
        raise ValueError(f"Native {level} coverage is invalid; refusing to simplify")
    simplified = shapely.coverage_simplify(geometries, tolerance)
    if not shapely.coverage_is_valid(simplified):
        raise ValueError("Simplified coverage is invalid")
    for key, before, after in zip(keys, geometries, simplified):
        if after.is_empty or not after.is_valid or after.geom_type not in ("Polygon", "MultiPolygon"):
            raise ValueError(f"Invalid simplified geometry: {key}")
        if ring_counts(before) != ring_counts(after) or not verify_correspondence(before, after):
            raise ValueError(f"Island or hole correspondence failed for {key}")

    if province == "440000" and year >= 2011:
        verify_island_ownership(level, keys, simplified)

    result = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": feature["properties"], "geometry": mapping(geom)}
        for feature, geom in zip(features, simplified)
    ]}
    text = json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if output.exists():
        if output.read_text(encoding="utf-8") != text:
            raise ValueError("Output already exists with different content; refusing to overwrite")
        status = "verified existing"
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        try:
            with output.open("x", encoding="utf-8", newline="\n") as file:
                try:
                    file.write(text)
                except BaseException:
                    file.close()
                    output.unlink(missing_ok=True)
                    raise
        except FileExistsError:
            raise ValueError("Output appeared concurrently; refusing to overwrite") from None
        status = "written"
    return status, len(features), len(text.encode("utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--year", type=int, default=2026)
    parser.add_argument("--level", choices=(*LEVELS, "all"), default="all")
    parser.add_argument("--province", default="all", help="six-digit province code, or all")
    parser.add_argument("--output-root", type=Path, default=ROOT / "runtime" / "edit-layers",
                        help="output root inside runtime/edit-layers or runtime/edit-layers-validation")
    parser.add_argument("--tolerance", type=float, default=0.0001,
                        help="coverage simplification tolerance in degrees (default: 0.0001)")
    args = parser.parse_args()
    if not 1949 <= args.year <= 2026:
        parser.error("year must be between 1949 and 2026")
    if not 0 < args.tolerance < 1:
        parser.error("tolerance must be positive and less than one degree")
    if args.province != "all" and (len(args.province) != 6 or not args.province.isascii() or not args.province.isdigit()):
        parser.error("province must be a six-digit code or all")
    if not hasattr(shapely, "coverage_simplify") or shapely.geos_version < (3, 12, 0):
        raise RuntimeError("Shapely >= 2.1 and GEOS >= 3.12 are required")

    output_root = args.output_root.expanduser().resolve()
    allowed_roots = [(ROOT / "runtime" / name).resolve() for name in ("edit-layers", "edit-layers-validation")]
    if not any(output_root.is_relative_to(root) for root in allowed_roots):
        parser.error("output root must be inside runtime/edit-layers or runtime/edit-layers-validation")
    source = config_path("CTAMAP_R1_GPKG_DIR") / f"T{args.year}.gpkg"
    corrected = None
    levels = LEVELS if args.level == "all" else (args.level,)
    success = failed = total_features = total_bytes = 0
    with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as db:
        for level in levels:
            layer = f"T{args.year}_{level}"
            native_codes = {row[0] for row in db.execute(f'SELECT DISTINCT "省级码" FROM "{layer}"')
                            if isinstance(row[0], str) and len(row[0]) == 6 and row[0].isascii() and row[0].isdigit()}
            directory = ROOT / "runtime" / "cloud-release" / "packages" / str(args.year) / "features" / level
            public_codes = {p.stem for p in directory.glob("*.json") if len(p.stem) == 6 and p.stem.isascii() and p.stem.isdigit()}
            provinces = sorted(native_codes | public_codes) if args.province == "all" else [args.province]
            for province in provinces:
                try:
                    if province == "440000" and args.year >= 2011:
                        if corrected is None:
                            corrected = verified_guangdong_source(args.year, source)
                        with closing(sqlite3.connect(corrected.resolve().as_uri() + "?mode=ro", uri=True)) as corrected_db:
                            status, count, size = build_one(corrected_db, args.year, level, province, args.tolerance, output_root)
                    else:
                        status, count, size = build_one(db, args.year, level, province, args.tolerance, output_root)
                    success += 1
                    total_features += count
                    total_bytes += size
                    print(f"OK {level} {province}: {status}; {count} features; {size} bytes", flush=True)
                except Exception as exc:
                    failed += 1
                    print(f"REJECT {level} {province}: {type(exc).__name__}: {exc}", flush=True)
    print(f"TOTAL: {success} passed, {failed} rejected, {total_features} features, {total_bytes} bytes", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
