#!/usr/bin/env python3
"""Independently compare annual SHP, KML and GeoJSON ZIPs with their source GPKG.

Example: python -B qa/check_annual_formats.py --year 2020 --source T2020.gpkg --shp a.zip --kml b.zip --geojson c.zip
No files are extracted or written. Exit 0 on success, 1 on failure.
"""
from __future__ import annotations

import argparse
import hashlib
import os
for _thread_var in ('GDAL_NUM_THREADS', 'OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[_thread_var] = '1'
import json
import math
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path, PurePosixPath

import pyogrio
import pyproj
import shapely
from shapely.geometry import MultiPolygon, Polygon, shape

LEVELS = ('province', 'prefecture', 'county')
FIELDS = ('featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind')
ALIASES = {'featureId': ('featureId', 'featureid'), 'provinceCode': ('provinceCode', 'provinceCd', 'provincecd'),
           'provinceName': ('provinceName', 'provinceNm', 'provincenm')}
FORBIDDEN_KEYS = ('revision', 'neilingding')
FORBIDDEN_VALUES = ('neilingding', 'revision', '内伶仃', '伶仃', '归属修正', '岛屿修正')
NS = {'k': 'http://www.opengis.net/kml/2.2'}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def no_special(value, where=''):
    if isinstance(value, dict):
        for key, item in value.items():
            require(not any(x in str(key).lower() for x in FORBIDDEN_KEYS), f'{where}: forbidden key {key}')
            no_special(item, f'{where}/{key}')
    elif isinstance(value, (list, tuple)):
        for item in value:
            no_special(item, where)
    elif isinstance(value, str):
        require(not any(x in value.lower() for x in FORBIDDEN_VALUES), f'{where}: forbidden identifier {value[:100]!r}')
        require('\ufffd' not in value, f'{where}: replacement character in text')


def text(value):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ''
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def canonical(properties):
    result = {}
    for key in FIELDS:
        names = ALIASES.get(key, (key,))
        found = [properties[n] for n in names if n in properties]
        require(len(found) == 1, f'missing or ambiguous field {key}; fields={list(properties)}')
        result[key] = text(found[0])
    return result


def geometry_check(geometry, label):
    require(geometry is not None and not geometry.is_empty, f'{label}: empty geometry')
    require(geometry.geom_type in ('Polygon', 'MultiPolygon'), f'{label}: unsupported geometry {geometry.geom_type}')
    coords = shapely.get_coordinates(geometry)
    require(len(coords) > 0 and bool(shapely.is_valid_input(geometry)), f'{label}: unreadable coordinates')
    require(bool(((coords[:, 0] >= -180) & (coords[:, 0] <= 180) &
                  (coords[:, 1] >= -90) & (coords[:, 1] <= 90)).all()), f'{label}: invalid coordinates')
    return geometry


def source_counts(path, year):
    path = path.resolve(strict=True)
    require(not Path(str(path) + '-wal').exists(), f'{path}: WAL present; refusing immutable read')
    with sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True) as con:
        con.execute('PRAGMA query_only=ON')
        require(con.execute('PRAGMA quick_check').fetchone() == ('ok',), 'GPKG quick_check failed')
        return {level: con.execute(f'SELECT count(*) FROM "T{year}_{level}"').fetchone()[0] for level in LEVELS}


def baseline(source, year, level):
    frame = pyogrio.read_dataframe(source, layer=f'T{year}_{level}', on_invalid='raise')
    require(frame.crs is not None, f'{level}: source CRS missing')
    if not pyproj.CRS.from_user_input(frame.crs).equals(pyproj.CRS.from_epsg(4326), ignore_axis_order=True):
        frame = frame.to_crs('EPSG:4326')
    public = 'featureId' in frame.columns
    mapping = {
        'province': {'name': '省', 'code': '省级码', 'kind': '省类型', 'provinceName': '省', 'provinceCode': '省级码'},
        'prefecture': {'name': '地名', 'code': '区划码', 'kind': '地级类', 'provinceName': '省级', 'provinceCode': '省级码'},
        'county': {'name': '地名', 'code': '区划码', 'kind': '县级类', 'provinceName': '省级', 'provinceCode': '省级码'},
    }[level]
    if level == 'province' and '省级' in frame.columns:
        mapping['provinceName'] = '省级'
    records, occurrences = {}, {}
    for _, row in frame.iterrows():
        if public:
            props = canonical(row.to_dict())
        else:
            props = {key: text(row[column]) if column in frame.columns else '' for key, column in mapping.items()}
            props.update(level=level, year=str(year))
            base = f'ctamap|{year}|{level}|{props["code"]}|{props["name"]}'
            ordinal = occurrences.get(base, 0)
            occurrences[base] = ordinal + 1
            token = base if ordinal == 0 else f'{base}|{ordinal}'
            props['featureId'] = hashlib.sha256(token.encode('utf-8')).hexdigest()
        identity = props['featureId']
        require(identity and identity not in records, f'{level}: duplicate or missing source featureId {identity!r}')
        require(props['level'] == level and props['year'] == str(year) and props['name'], f'{identity}: invalid source identity')
        geometry = row[frame.geometry.name]
        if geometry is not None:
            geometry = shapely.force_2d(geometry)
            if not geometry.is_empty:
                geometry_check(geometry, identity)
        records[identity] = (props, geometry)
    return records


def normalize_geometry(geometry):
    if geometry is None or geometry.is_empty:
        return None
    geometry = shapely.normalize(shapely.force_2d(geometry))
    if geometry.geom_type == 'MultiPolygon' and len(geometry.geoms) == 1:
        geometry = geometry.geoms[0]
    return geometry


def archive_members(archive):
    names = archive.namelist()
    require(len(names) == len(set(names)), 'duplicate ZIP entries')
    require(archive.testzip() is None, 'ZIP CRC error')
    for name in names:
        p = PurePosixPath(name)
        require('\\' not in name and not p.is_absolute() and '..' not in p.parts, f'unsafe ZIP entry {name!r}')
        no_special(name, 'ZIP entry')
    return [n for n in names if not n.endswith('/')]


def member_level(name):
    words = re.split(r'[^a-z]+', name.lower())
    hits = [level for level in LEVELS if level in words]
    require(len(hits) == 1, f'cannot identify one level in {name!r}')
    return hits[0]


def check_geojson_geometry(geometry, label):
    require(isinstance(geometry, dict) and geometry.get('type') in ('Polygon', 'MultiPolygon'),
            f'{label}: unsupported GeoJSON geometry')
    coordinates = geometry.get('coordinates')
    require(isinstance(coordinates, list), f'{label}: missing coordinates')
    if not coordinates:
        return
    polygons = [coordinates] if geometry['type'] == 'Polygon' else coordinates
    for polygon in polygons:
        require(isinstance(polygon, list) and polygon, f'{label}: empty polygon')
        for ring in polygon:
            require(isinstance(ring, list) and len(ring) >= 4 and ring[0] == ring[-1],
                    f'{label}: unclosed or short ring')
            for point in ring:
                require(isinstance(point, list) and len(point) >= 2 and
                        all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                            for v in point), f'{label}: invalid position')


def geojson_records(archive, name):
    obj = json.loads(archive.read(name).decode('utf-8-sig'))
    require(obj.get('type') == 'FeatureCollection' and isinstance(obj.get('features'), list), f'{name}: not a FeatureCollection')
    no_special(obj, name)
    for feature in obj['features']:
        require(feature.get('type') == 'Feature', f'{name}: invalid feature')
        geometry = feature.get('geometry')
        if geometry is not None:
            check_geojson_geometry(geometry, name)
        yield feature['properties'], None if geometry is None else shape(geometry)


def kml_records(archive, name):
    raw = archive.read(name)
    raw.decode('utf-8-sig')
    root = ET.fromstring(raw)
    require(root.tag == '{%s}kml' % NS['k'], f'{name}: not KML 2.2')
    for element in root.iter():
        no_special(element.attrib, name)
        if not element.tag.endswith('}coordinates'):
            no_special(element.text or '', name)
    for placemark in root.findall('.//k:Placemark', NS):
        props = {}
        for data in placemark.findall('./k:ExtendedData/k:Data', NS):
            key = data.get('name')
            require(key and key not in props, f'{name}: duplicate/missing Data name')
            props[key] = data.findtext('k:value', default='', namespaces=NS)
        for data in placemark.findall('./k:ExtendedData/k:SchemaData/k:SimpleData', NS):
            key = data.get('name')
            require(key and key not in props, f'{name}: duplicate/missing SimpleData name')
            props[key] = data.text or ''
        no_special(props, name)
        if placemark.find('k:name', NS) is not None:
            require(placemark.findtext('k:name', namespaces=NS) == props.get('name'), f'{name}: Placemark name mismatch')
        polygons = []
        for polygon in placemark.findall('.//k:Polygon', NS):
            rings = []
            boundaries = polygon.findall('k:outerBoundaryIs', NS) + polygon.findall('k:innerBoundaryIs', NS)
            require(boundaries and boundaries[0].tag.endswith('outerBoundaryIs'), f'{name}: polygon has no outer ring')
            for boundary in boundaries:
                coords = boundary.findtext('k:LinearRing/k:coordinates', namespaces=NS)
                require(coords, f'{name}: missing coordinates')
                positions = []
                for token in coords.split():
                    components = token.split(',')
                    require(len(components) in (2, 3), f'{name}: invalid coordinate')
                    positions.append((float(components[0]), float(components[1])))
                require(len(positions) >= 4 and positions[0] == positions[-1], f'{name}: unclosed ring')
                rings.append(positions)
            polygons.append(Polygon(rings[0], rings[1:]))
        require(not placemark.findall('.//k:Point', NS) and not placemark.findall('.//k:LineString', NS), f'{name}: unexpected geometry')
        yield props, None if not polygons else (polygons[0] if len(polygons) == 1 else MultiPolygon(polygons))


def shp_records(archive, name, zip_path):
    stem = name[:-4]
    members = set(archive.namelist())
    for extension in ('.shx', '.dbf', '.prj', '.cpg'):
        require(stem + extension in members, f'{name}: missing {extension}')
    cpg = archive.read(stem + '.cpg').decode('ascii').strip().upper()
    require(cpg in ('UTF-8', 'UTF8', '65001'), f'{name}: CPG is not UTF-8')
    crs = pyproj.CRS.from_wkt(archive.read(stem + '.prj').decode('utf-8-sig'))
    require(crs.equals(pyproj.CRS.from_epsg(4326), ignore_axis_order=True), f'{name}: CRS is not WGS84')
    uri = '/vsizip/' + zip_path.resolve().as_posix() + '/' + name
    frame = pyogrio.read_dataframe(uri, encoding='UTF-8', on_invalid='raise')
    for _, row in frame.iterrows():
        props = {k: v for k, v in row.items() if k != frame.geometry.name}
        no_special(props, name)
        yield props, row[frame.geometry.name]


def check_zip(path, kind, expected, counts, year):
    suffix = {'shp': '.shp', 'kml': '.kml', 'geojson': '.geojson'}[kind]
    identities = {}
    no_special(path.name, 'ZIP filename')
    with zipfile.ZipFile(path) as archive:
        names = archive_members(archive)
        for member in names:
            if member.lower().endswith('.txt'):
                no_special(archive.read(member).decode('utf-8-sig'), member)
        datasets = [n for n in names if n.lower().endswith(suffix)]
        if kind == 'geojson' and not datasets:
            datasets = [n for n in names if n.lower().endswith('.json')]
        require(len(datasets) == 3, f'{path.name}: expected three {kind} datasets, got {datasets}')
        seen_levels = set()
        for name in datasets:
            level = member_level(name)
            require(level not in seen_levels, f'{path.name}: duplicate level {level}')
            seen_levels.add(level)
            if kind == 'shp':
                records = shp_records(archive, name, path)
            elif kind == 'kml':
                records = kml_records(archive, name)
            else:
                records = geojson_records(archive, name)
            residual_by_id = {}
            residual_name = name[:-4] + '_small_parts.json'
            if kind == 'shp' and residual_name in names:
                payload = json.loads(archive.read(residual_name).decode('utf-8'))
                no_special(payload, residual_name)
                require(payload.get('year') == year and payload.get('level') == level and isinstance(payload.get('parts'), list) and payload['parts'], f'{name}: invalid small parts manifest')
                for part in payload['parts']:
                    require(set(part) == {'featureId', 'geometry', 'removed'} and isinstance(part['featureId'], str) and part['featureId'] not in residual_by_id, f'{name}: invalid residual record')
                    require(isinstance(part['removed'], list) and part['removed'] and all(x in ('exterior', 'hole') for x in part['removed']), f'{name}: invalid removed ring list')
                    check_geojson_geometry(part['geometry'], residual_name)
                    residual_by_id[part['featureId']] = (shape(part['geometry']), part['removed'])
            seen = set()
            for raw_props, actual in records:
                allowed = (set(FIELDS) - {'provinceCode', 'provinceName'} | {'provinceCd', 'provinceNm'}) if kind == 'shp' else set(FIELDS)
                require(set(raw_props) == allowed, f'{name}: unexpected or missing fields {set(raw_props) ^ allowed}')
                props = canonical(raw_props)
                identity = props['featureId']
                require(identity and identity not in seen, f'{name}: duplicate/missing featureId {identity!r}')
                seen.add(identity)
                identities[(level, identity)] = props
                require(props['level'] == level and props['name'] and props['year'] == str(year),
                        f'{name}: invalid level, name or year for {identity}')
                require(identity in expected[level], f'{name}: identity not in source: {identity}')
                reference, reference_geometry = expected[level][identity]
                require(props == reference, f'{name}: identity/Chinese attributes differ for {identity}: {props} != {reference}')
                if reference_geometry is None or reference_geometry.is_empty:
                    if kind == 'shp':
                        require(actual is None, f'{name}: expected physical null shape for {identity}')
                    elif kind == 'kml':
                        require(actual is None or actual.is_empty,
                                f'{name}: source has no or empty geometry for {identity}')
                    elif reference_geometry is None:
                        require(actual is None, f'{name}: source has NULL geometry for {identity}')
                    else:
                        require(actual is not None and actual.is_empty,
                                f'{name}: source has EMPTY geometry for {identity}')
                else:
                    geometry_check(actual, f'{name}/{identity}')
                    residual = residual_by_id.pop(identity, None)
                    if residual:
                        restored, declared = residual
                        require(shapely.equals_exact(normalize_geometry(restored), normalize_geometry(reference_geometry), 0.0), f'{name}: stored full geometry differs from source for {identity}')
                        original_parts = [reference_geometry] if reference_geometry.geom_type == 'Polygon' else list(reference_geometry.geoms)
                        actual_parts = [actual] if actual.geom_type == 'Polygon' else list(actual.geoms)
                        def same_ring(a, b):
                            return bool(shapely.equals_exact(shapely.normalize(a), shapely.normalize(b), 0.0))
                        unused = list(actual_parts)
                        removed = []
                        for polygon in original_parts:
                            match = next((i for i, candidate in enumerate(unused) if same_ring(polygon.exterior, candidate.exterior)), None)
                            if match is None:
                                require(Polygon(polygon.exterior).area < 1e-14, f'{name}: removed normal exterior for {identity}')
                                removed.append('exterior')
                                continue
                            candidate = unused.pop(match)
                            holes = list(candidate.interiors)
                            for ring in polygon.interiors:
                                hit = next((i for i, h in enumerate(holes) if same_ring(ring, h)), None)
                                if hit is None:
                                    require(Polygon(ring).area < 1e-14, f'{name}: removed normal hole for {identity}')
                                    removed.append('hole')
                                else:
                                    holes.pop(hit)
                            require(not holes, f'{name}: added or changed holes for {identity}')
                        require(not unused and sorted(removed) == sorted(declared) and removed, f'{name}: compatibility difference mismatch for {identity}')
                        actual = restored
                    require(shapely.equals_exact(normalize_geometry(actual), normalize_geometry(reference_geometry), 0.0),
                            f'{name}: geometry differs from source for {identity}')
            require(not residual_by_id, f'{name}: residuals reference missing features: {list(residual_by_id)[:5]}')
            missing = expected[level].keys() - seen
            require(len(seen) == counts[level] and not missing,
                    f'{name}: identities/count mismatch, exported={len(seen)} source={counts[level]} missing={len(missing)}')
            missing_geometries = [p for p, g in expected[level].values() if g is None]
            lists = [n for n in names if n.endswith('_缺失几何清单.txt') and member_level(n) == level]
            require(len(lists) == (1 if missing_geometries else 0), f'{name}: missing geometry list mismatch')
            if lists:
                lines = archive.read(lists[0]).decode('utf-8-sig').splitlines()
                from collections import Counter
                require(Counter(lines[1:]) == Counter(f'{p["code"]}\t{p["name"]}' for p in missing_geometries),
                        f'{name}: missing geometry list differs from source')
            print(f'PASS {kind} {level}: {len(seen)}, missing geometry={len(missing_geometries)}', flush=True)
        require(seen_levels == set(LEVELS), f'{path.name}: incomplete levels')
    return identities


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--year', required=True, type=int)
    parser.add_argument('--shp', required=True, type=Path)
    parser.add_argument('--kml', required=True, type=Path)
    parser.add_argument('--geojson', required=True, type=Path)
    parser.add_argument('--source', type=Path, required=True, help='the exact GPKG passed to the generator')
    args = parser.parse_args()
    try:
        source = args.source
        counts = source_counts(source, args.year)
        expected = {level: baseline(source, args.year, level) for level in LEVELS}
        for level in LEVELS:
            require(len(expected[level]) == counts[level], f'{level}: source count differs from SQLite')
            print(f'BASELINE {level}: source={counts[level]}, missing geometry={sum(g is None for _, g in expected[level].values())}', flush=True)
        identities = None
        failures = 0
        for kind in ('shp', 'kml', 'geojson'):
            try:
                actual = check_zip(getattr(args, kind), kind, expected, counts, args.year)
                if identities is not None:
                    require(actual == identities, f'{kind}: identity/attributes differ between formats')
                identities = actual
            except Exception as exc:
                failures += 1
                print(f'FAIL {kind}: {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
        if failures:
            print(f'FAIL year={args.year}: {failures} format(s) failed', file=sys.stderr)
            return 1
        print(f'PASS year={args.year} source={source} counts={counts}')
        return 0
    except Exception as exc:
        print(f'FAIL {type(exc).__name__}: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
