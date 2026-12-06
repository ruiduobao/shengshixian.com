"""Build a versioned local preview catalog from the formal CTAmap database."""

import argparse
from collections import defaultdict
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile


PREVIEW = Path(__file__).resolve().parents[1]
SYSTEM = PREVIEW.parent / 'CTAmap_时态区划系统_v1'
PRIVATE = PREVIEW / '.catalog-local'
V2_POOL = PRIVATE / 'catalog-1949-2026-v2.sqlite'
YEARS = range(1990, 2027)
LEVELS = ('province', 'prefecture', 'county')
TOLERANCE = 0.002
GRID = 0.00001


SCHEMA = '''
CREATE TABLE manifest (body TEXT NOT NULL);
CREATE TABLE shard (
    year INTEGER NOT NULL,
    level TEXT NOT NULL,
    province TEXT NOT NULL,
    bbox TEXT NOT NULL,
    PRIMARY KEY (year, level, province)
) WITHOUT ROWID;
CREATE TABLE geometry (
    geometry_id TEXT PRIMARY KEY,
    body TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE feature (
    year INTEGER NOT NULL,
    level TEXT NOT NULL,
    province TEXT NOT NULL,
    fid INTEGER NOT NULL,
    feature_id TEXT NOT NULL UNIQUE,
    geometry_id TEXT NOT NULL REFERENCES geometry,
    properties TEXT NOT NULL,
    PRIMARY KEY (year, level, province, fid),
    FOREIGN KEY (year, level, province) REFERENCES shard
) WITHOUT ROWID;
'''


IDENTITIES = '''
SELECT o.feature_id, i.code, i.name, i.kind, i.parent_code, i.parent_fid,
       i.identity_binding, i.is_carrier, c.evidence_status, c.reason
FROM observation AS o
JOIN feature_identity AS i USING (feature_id)
LEFT JOIN identity_continuation AS c ON c.to_feature_id = o.feature_id
WHERE o.year = ? AND o.level = ?
'''


def pin_to_one_cpu():
    for name in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
        os.environ[name] = '1'
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.GetProcessAffinityMask.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(ctypes.c_size_t)
        ]
        kernel.SetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
        process = kernel.GetCurrentProcess()
        available, system = ctypes.c_size_t(), ctypes.c_size_t()
        if not kernel.GetProcessAffinityMask(process, ctypes.byref(available), ctypes.byref(system)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not kernel.SetProcessAffinityMask(process, available.value & -available.value):
            raise ctypes.WinError(ctypes.get_last_error())
    elif hasattr(os, 'sched_getaffinity'):
        os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def add_bounds(current, bounds):
    if current is None:
        return bounds
    return (min(current[0], bounds[0]), min(current[1], bounds[1]),
            max(current[2], bounds[2]), max(current[3], bounds[3]))


def polygonal(geom, shapely):
    if geom.geom_type in ('Polygon', 'MultiPolygon'):
        return geom
    if geom.geom_type == 'GeometryCollection':
        parts = [part for part in geom.geoms if part.geom_type in ('Polygon', 'MultiPolygon')]
        return shapely.union_all(parts)
    return geom


def simplify_blob(blob, decode, shapely):
    srs, native = decode(blob)
    if srs != 4326:
        raise ValueError(f'Unexpected GeoPackage SRS {srs}')
    repaired = not native.is_valid
    if repaired:
        native = polygonal(shapely.make_valid(native), shapely)
    simple = native
    # Nearby multipolygon parts can overlap after simplification despite GEOS's topology option.
    for divisor in (1, 2, 4, 8):
        candidate = native.simplify(TOLERANCE / divisor, preserve_topology=True)
        if candidate.is_valid and not candidate.is_empty:
            simple = candidate
            break
    # Round GeoJSON coordinates while preserving valid surfaces and tiny polygons.
    rounded = shapely.set_precision(simple, GRID, mode='pointwise')
    if rounded.is_valid and not rounded.is_empty and rounded.area > 0:
        simple = rounded
    if simple.geom_type not in ('Polygon', 'MultiPolygon') or not simple.is_valid or simple.is_empty:
        raise ValueError('Preview geometry must be a nonempty valid Polygon or MultiPolygon')
    xmin, ymin, xmax, ymax = simple.bounds
    if not (-180 <= xmin <= xmax <= 180 and -90 <= ymin <= ymax <= 90):
        raise ValueError('Preview geometry is outside the EPSG:4326 coordinate range')
    simple = shapely.orient_polygons(simple)
    return shapely.to_geojson(simple), (xmin, ymin, xmax, ymax), repaired


def build(source, output, store, decode, shapely):
    geometry_bounds = {}
    years = []
    observations = 0
    repair_count = 0
    with closing(store.open_db(source)) as formal, closing(sqlite3.connect(output)) as catalog:
        formal.execute('PRAGMA query_only = ON')
        formal.execute('BEGIN')
        if formal.execute('PRAGMA application_id').fetchone()[0] != 1129595213:
            raise ValueError('The input must be the formal CTAmap temporal database')
        revision = store.latest_accepted_revision(formal)
        if revision is None:
            raise ValueError('The formal database has no accepted revision')
        catalog.execute('PRAGMA foreign_keys = ON')
        catalog.executescript(SCHEMA)
        with catalog:
            for year in YEARS:
                provinces = {}
                levels = {}
                for level in LEVELS:
                    identities = {row['feature_id']: row for row in formal.execute(IDENTITIES, (year, level))}
                    shard_rows = defaultdict(list)
                    shard_bounds = {}
                    for record in store.read_layer(formal, year, level, revision, include_geometry=False)[1]:
                        props = record['properties']
                        feature_id = record['feature_id']
                        identity = identities.pop(feature_id)
                        province = str(props['省级码']).strip()
                        province_name = props.get('省' if level == 'province' else '省级')
                        if province in ('0', '000000') and identity['is_carrier']:
                            province = '000000'
                            province_name = '无省级归属（覆盖载体）'
                        if province not in provinces:
                            if len(province) != 6 or not province.isascii() or not province.isdecimal() or not province_name:
                                raise ValueError(f'{year}: unresolvable native province for {feature_id}')
                            provinces[province] = province_name
                        key = record['geometry_id']
                        if key not in geometry_bounds:
                            blob = formal.execute('SELECT geom_blob FROM geometry WHERE geometry_id = ?', (key,)).fetchone()
                            if blob is None:
                                raise ValueError(f'{year}: missing {level} geometry for {feature_id}')
                            try:
                                body, bounds, repaired = simplify_blob(blob[0], decode, shapely)
                            except (ValueError, shapely.errors.ShapelyError) as error:
                                raise ValueError(f'{year}: {level} {feature_id}: {error}') from error
                            catalog.execute('INSERT INTO geometry VALUES (?, ?)', (key, body))
                            geometry_bounds[key] = bounds
                            repair_count += repaired
                        shard_bounds[province] = add_bounds(shard_bounds.get(province), geometry_bounds[key])
                        properties = {
                            'featureId': feature_id, 'entityId': record['entity_id'],
                            'year': year, 'sourceYear': year, 'inherited': False,
                            'provinceCode': province, 'provinceName': provinces[province],
                            'code': identity['code'], 'name': identity['name'], 'kind': identity['kind'],
                            'level': level, 'identity': {
                                'status': 'registered', 'kind': identity['kind'],
                                'nativeFid': record['source_fid'], 'binding': identity['identity_binding'],
                                'parentCode': identity['parent_code'], 'parentFid': identity['parent_fid'],
                                'isCarrier': bool(identity['is_carrier']), 'evidenceStatus': identity['evidence_status'],
                                'continuationReason': identity['reason'],
                            },
                        }
                        shard_rows[province].append((year, level, province, record['source_fid'], feature_id, key, compact(properties)))
                    if identities:
                        raise ValueError(f'{year}: {level} identities without paired source records')
                    entries = []
                    for code in sorted(shard_rows, key=lambda code: (code == '000000', code)):
                        rows = shard_rows[code]
                        bbox = shard_bounds[code]
                        catalog.execute('INSERT INTO shard VALUES (?, ?, ?, ?)', (year, level, code, compact(bbox)))
                        catalog.executemany('INSERT INTO feature VALUES (?, ?, ?, ?, ?, ?, ?)', rows)
                        entries.append({'code': code, 'name': provinces[code], 'count': len(rows),
                                        'bbox': bbox, 'url': f'shards/{year}/{level}/{code}.geojson'})
                        observations += len(rows)
                    levels[level] = entries
                years.append({'year': year, 'sourceYear': year, 'inherited': False,
                              'date': f'{year}-01-01', 'levels': levels})
                counts = ', '.join(f'{level}={sum(entry["count"] for entry in levels[level])}' for level in LEVELS)
                print(f'T{year}: {counts}', flush=True)
            inherited_years = [
                {'year': year, 'sourceYear': YEARS.start, 'inherited': True,
                 'levels': {level: [{**entry, 'url': f'shards/{year}/{level}/{entry["code"]}.geojson'}
                                    for entry in years[0]['levels'][level]] for level in LEVELS}}
                for year in range(1949, YEARS.start)
            ]
            manifest = {'schemaVersion': 2, 'mode': 'local', 'distribution': 'restricted-local',
                        'label': 'CTAmap 限定研究目录 · 1949–2026', 'revision': revision,
                        'source': {'name': 'CTAmap 时态区划系统', 'snapshotRange': [YEARS.start, YEARS.stop - 1]},
                        'simplification': {'toleranceDegrees': TOLERANCE, 'precisionGridDegrees': GRID,
                                           'sharedTopology': False, 'repairedGeometryCount': repair_count},
                        'years': inherited_years + years}
            catalog.execute('INSERT INTO manifest VALUES (?)', (compact(manifest),))
        if catalog.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('Generated pool failed SQLite quick_check')
    return observations, len(geometry_bounds), sum(len(entries) for year in years for entries in year['levels'].values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=SYSTEM / 'data' / 'ctamap.sqlite')
    args = parser.parse_args()
    pin_to_one_cpu()
    sys.path.insert(0, str(SYSTEM / 'src'))
    import shapely
    import store
    from contribute import _gpkg_geometry

    if not hasattr(shapely, 'orient_polygons'):
        parser.error('Shapely >= 2.1 is required')
    PRIVATE.mkdir(exist_ok=True)
    if PRIVATE.resolve() != PRIVATE:
        parser.error('Restricted data directory must be a real directory in the preview project')
    with tempfile.NamedTemporaryFile(dir=PRIVATE, suffix='.sqlite', delete=False) as scratch:
        staged = Path(scratch.name)
    try:
        observations, unique_geometries, shards = build(args.db, staged, store, _gpkg_geometry, shapely)
        staged.replace(V2_POOL)
    finally:
        staged.unlink(missing_ok=True)
    print(f'{observations} observations, {unique_geometries} pooled geometries, {shards} local shards.')


if __name__ == '__main__':
    main()
