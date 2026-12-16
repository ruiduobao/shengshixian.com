#!/usr/bin/env python3
"""Build public-simplified yearly GPKG downloads from offline public packages.

Reads packages/YYYY/features/*.json produced by build_public.py and writes
downloads/TYYYY.gpkg (three layers: TYYYY_province, TYYYY_prefecture,
TYYYY_county; only the public property whitelist; EPSG:4326) plus
downloads/index.json.

Example:
  python -B cloud/build_downloads.py --years 2026
  python -B cloud/build_downloads.py --source runtime/cloud-release --years 1949 2026
Source packages are only read; nothing is uploaded or published.
"""
import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

import geopandas as gpd
import pyogrio
from shapely.geometry import MultiPolygon, shape

ROOT = Path(__file__).resolve().parent.parent
PUBLIC = ROOT / 'runtime' / 'cloud-public'
RELEASE = ROOT / 'runtime' / 'cloud-release'
OUTPUT = PUBLIC / 'downloads'
LEVELS = ('province', 'prefecture', 'county')
FIELDS = ('featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind')
VERSION = 'public-simplified'
REVISION = 'neilingding-island'
CODE = re.compile(r'^[0-9]{6}$')
HASH = re.compile(r'^[0-9a-f]{64}$')
UNSAFE = re.compile(r'[\x00-\x1f\x7f/\\]')


def encoded(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError(f'cannot read {path}: {exc}') from exc


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def clean_geometry(geometry):
    if geometry is None:
        return None
    if not isinstance(geometry, dict) or set(geometry) != {'type', 'coordinates'}:
        raise ValueError('invalid geometry object')
    kind = geometry.get('type')
    if kind not in ('Polygon', 'MultiPolygon'):
        raise ValueError('unsupported geometry type')
    coordinates = geometry.get('coordinates')

    def check_polygon(polygon):
        if not isinstance(polygon, list) or not polygon:
            raise ValueError('invalid polygon coordinates')
        for ring in polygon:
            if not isinstance(ring, list) or len(ring) < 4:
                raise ValueError('invalid linear ring')
            for point in ring:
                if not isinstance(point, list) or len(point) != 2:
                    raise ValueError('invalid point')
                for value in point:
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                        raise ValueError('invalid coordinate')
                if not -180 <= point[0] <= 180 or not -90 <= point[1] <= 90:
                    raise ValueError('coordinate out of range')
            if ring[0] != ring[-1]:
                raise ValueError('unclosed linear ring')

    if kind == 'Polygon':
        check_polygon(coordinates)
    else:
        if not isinstance(coordinates, list) or not coordinates:
            raise ValueError('invalid multipolygon coordinates')
        for polygon in coordinates:
            check_polygon(polygon)
    geom = shape(geometry)
    if geom.is_empty:
        raise ValueError('empty geometry')
    if geom.geom_type == 'Polygon':
        geom = MultiPolygon([geom])
    if geom.geom_type != 'MultiPolygon' or geom.has_z:
        raise ValueError('invalid geometry')
    return geom


def clean_feature(raw, year, level, province_code=None):
    if not isinstance(raw, dict) or raw.get('type') != 'Feature' or not isinstance(raw.get('properties'), dict):
        raise ValueError('invalid feature')
    props = raw['properties']
    out = {field: props.get(field) for field in FIELDS}
    if isinstance(out['year'], bool) or out['year'] != year:
        raise ValueError('year mismatch')
    if out['level'] != level:
        raise ValueError('level mismatch')
    for field in FIELDS:
        value = out[field]
        if field == 'year':
            continue
        if value is not None and (not isinstance(value, str) or len(value) > 256 or UNSAFE.search(value)):
            raise ValueError('unsafe or invalid field: ' + field)
    if not out['featureId'] or not out['name']:
        raise ValueError('missing feature identity')
    if not isinstance(out['provinceCode'], str) or not CODE.fullmatch(out['provinceCode']):
        raise ValueError('invalid provinceCode')
    if province_code is not None:
        if out['provinceCode'] != province_code:
            raise ValueError('province partition mismatch')
    return out, clean_geometry(raw.get('geometry'))


def load_year(source, year):
    package = source / 'packages' / str(year)
    catalog = read_json(package / 'catalog.json')
    if not isinstance(catalog, dict) or catalog.get('year') != year or isinstance(catalog.get('year'), bool):
        raise ValueError('invalid catalog year')
    revision = catalog.get('revision')
    if revision is not None and revision != REVISION:
        raise ValueError('unsupported catalog revision')
    levels = catalog.get('levels')
    if not isinstance(levels, dict) or any(level not in levels for level in LEVELS):
        raise ValueError('invalid catalog levels')

    layers = {}
    seen = set()
    for level in LEVELS:
        items = levels[level]
        if not isinstance(items, list) or not items:
            raise ValueError('empty catalog level')
        used = set()
        for item in items:
            if not isinstance(item, dict):
                raise ValueError('invalid catalog item')
            code = item.get('code')
            count = item.get('count')
            if not isinstance(code, str) or not CODE.fullmatch(code) or code in used:
                raise ValueError('invalid catalog code')
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError('invalid catalog count')
            used.add(code)

        records = []
        geometries = []
        if level == 'province':
            fc = read_json(package / 'features' / 'province' / 'all.json')
            if not isinstance(fc, dict) or fc.get('type') != 'FeatureCollection' or not isinstance(fc.get('features'), list):
                raise ValueError('invalid province feature collection')
            grouped = {}
            for raw in fc['features']:
                props, geom = clean_feature(raw, year, level)
                if props['featureId'] in seen:
                    raise ValueError('duplicate featureId')
                seen.add(props['featureId'])
                grouped[props['provinceCode']] = grouped.get(props['provinceCode'], 0) + 1
                records.append(props)
                geometries.append(geom)
            expected_counts = {item['code']: item['count'] for item in items}
            actual_counts = {code: n for code, n in grouped.items() if n}
            if actual_counts != expected_counts:
                raise ValueError('province feature counts mismatch')
        else:
            for item in sorted(items, key=lambda value: value['code']):
                code = item['code']
                fc = read_json(package / 'features' / level / (code + '.json'))
                if not isinstance(fc, dict) or fc.get('type') != 'FeatureCollection' or not isinstance(fc.get('features'), list):
                    raise ValueError('invalid feature collection')
                if len(fc['features']) != item['count']:
                    raise ValueError('feature count mismatch')
                for raw in fc['features']:
                    props, geom = clean_feature(raw, year, level, code)
                    if props['featureId'] in seen:
                        raise ValueError('duplicate featureId')
                    seen.add(props['featureId'])
                    records.append(props)
                    geometries.append(geom)
        layers[level] = (records, geometries)
    return revision, layers


def validate_gpkg(path, year, counts):
    expected_tables = {f'T{year}_{level}' for level in LEVELS}
    with closing(sqlite3.connect(path)) as con:
        if con.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise ValueError('sqlite quick_check failed')
        tables = {
            row[0]
            for row in con.execute("SELECT table_name FROM gpkg_contents WHERE data_type='features'")
        }
        if tables != expected_tables:
            raise ValueError('unexpected GPKG layers')
        for level in LEVELS:
            table = f'T{year}_{level}'
            geometry = con.execute(
                'SELECT column_name, geometry_type_name, srs_id, z, m FROM gpkg_geometry_columns WHERE table_name=?',
                (table,),
            ).fetchall()
            if geometry != [('geom', 'MULTIPOLYGON', 4326, 0, 0)]:
                raise ValueError(f'invalid geometry column for {table}: {geometry!r}')
            columns = con.execute(f'PRAGMA table_info("{table}")').fetchall()
            names = [row[1] for row in columns]
            if names != ['fid', 'geom', *FIELDS]:
                raise ValueError(f'unexpected columns for {table}: {names!r}')
            types = {row[1]: row[2] for row in columns}
            if types.get('year', '').upper() != 'INTEGER':
                raise ValueError('year column must be INTEGER')
            for field in FIELDS:
                if field != 'year' and types.get(field, '').upper() != 'TEXT':
                    raise ValueError(f'{field} column must be TEXT')
            actual = con.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            if actual != counts[level]:
                raise ValueError('GPKG feature count mismatch')


def write_gpkg(output, year, layers):
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f'.{year}.', suffix='.gpkg', dir=output)
    os.close(tmp_fd)
    os.unlink(tmp_name)
    tmp_path = Path(tmp_name)
    try:
        for index, level in enumerate(LEVELS):
            records, geometries = layers[level]
            data = {field: [record[field] for record in records] for field in FIELDS}
            frame = gpd.GeoDataFrame(data, geometry=geometries, crs='EPSG:4326')
            pyogrio.write_dataframe(
                frame,
                tmp_path,
                layer=f'T{year}_{level}',
                driver='GPKG',
                geometry_type='MultiPolygon',
                append=index > 0,
                encoding='UTF-8',
            )
        # Make repeated builds byte-identical (GDAL otherwise stamps wall-clock time).
        with closing(sqlite3.connect(tmp_path)) as con:
            con.execute('UPDATE gpkg_contents SET last_change=?', (f'{year}-01-01T00:00:00.000Z',))
            con.commit()
        validate_gpkg(tmp_path, year, {level: len(layers[level][0]) for level in LEVELS})
        target = output / f'T{year}.gpkg'
        os.replace(tmp_path, target)
        return target
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def build(source, output, years):
    source = Path(source).resolve(strict=True)
    output = Path(output).resolve()
    allowed_roots = (PUBLIC.resolve(), RELEASE.resolve())
    if not any(root in output.parents for root in allowed_roots):
        raise ValueError('output must be inside runtime/cloud-public or runtime/cloud-release')
    if source == output:
        raise ValueError('source and output must be separate')
    if not source.is_dir() or not (source / 'packages').is_dir():
        raise ValueError('source is not a public package directory')
    years = sorted(set(years))
    if not years or any(isinstance(year, bool) or not isinstance(year, int) or not 1949 <= year <= 2026 for year in years):
        raise ValueError('years must be within 1949–2026')
    for year in years:
        if not (source / 'packages' / str(year) / 'catalog.json').is_file():
            raise ValueError(f'missing package for {year}')
    output.mkdir(parents=True, exist_ok=True)
    files = []
    for year in years:
        revision, layers = load_year(source, year)
        target = write_gpkg(output, year, layers)
        size = target.stat().st_size
        item = {
            'year': year,
            'bytes': size,
            'version': VERSION,
            'url': f'/api/download?year={year}',
            'sha256': file_sha256(target),
        }
        if revision == REVISION:
            item['revision'] = revision
        files.append(item)
        counts = {level: len(layers[level][0]) for level in LEVELS}
        print(f"{year}: {counts['province']}/{counts['prefecture']}/{counts['county']} features, {size} bytes", flush=True)
    data = encoded({'files': files})
    index_fd, index_tmp = tempfile.mkstemp(prefix='.index.', suffix='.json', dir=output)
    try:
        with os.fdopen(index_fd, 'wb') as stream:
            stream.write(data)
        os.replace(index_tmp, output / 'index.json')
    except BaseException:
        try:
            os.unlink(index_tmp)
        except OSError:
            pass
        raise
    return {'files': files}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', default=str(PUBLIC), help='offline public package directory (runtime/cloud-public or runtime/cloud-release)')
    parser.add_argument('--output', default=None, help='output downloads directory (default: <source>/downloads)')
    parser.add_argument('--years', type=int, nargs='+', required=True, help='explicit years; list 1949 through 2026 for full build')
    args = parser.parse_args()
    source = Path(args.source).resolve()
    output = Path(args.output).resolve() if args.output else source / 'downloads'
    result = build(source, output, args.years)
    total = sum(item['bytes'] for item in result['files'])
    print(f"{len(result['files'])} GPKG files, {total} bytes; index.json written", flush=True)


if __name__ == '__main__':
    main()
