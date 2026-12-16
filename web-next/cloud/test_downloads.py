#!/usr/bin/env python3
"""Offline verification of public-simplified GPKG downloads."""
import hashlib
import json
import math
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

import pyogrio
import shapely
from shapely.geometry import MultiPolygon, Polygon, shape

import build_downloads as build


def read(path):
    return json.loads(Path(path).read_bytes())


def write(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(build.encoded(obj))


def normalized(geom):
    if geom is None:
        return None
    if geom.geom_type == 'Polygon':
        geom = MultiPolygon([geom])
    return shapely.to_wkb(shapely.normalize(geom), byte_order=1, output_dimension=2)


def expected_features(source, year):
    package = Path(source) / 'packages' / str(year)
    catalog = read(package / 'catalog.json')
    expected = {}
    for level in build.LEVELS:
        items = catalog['levels'][level]
        rows = []
        if level == 'province':
            paths = [package / 'features' / 'province' / 'all.json']
        else:
            paths = [package / 'features' / level / (item['code'] + '.json') for item in sorted(items, key=lambda x: x['code'])]
        for path in paths:
            for feature in read(path)['features']:
                props = {field: feature['properties'].get(field) for field in build.FIELDS}
                geom = shape(feature['geometry']) if feature.get('geometry') is not None else None
                rows.append((props, normalized(geom)))
        expected[level] = rows
    return catalog, expected


def verify(root, source, years):
    root = Path(root)
    index = read(root / 'index.json')
    assert set(index) == {'files'}
    files = index['files']
    assert [item['year'] for item in files] == sorted(years)
    assert len({item['year'] for item in files}) == len(files)
    expected_names = {f'T{year}.gpkg' for year in years} | {'index.json'}
    assert {path.name for path in root.iterdir()} == expected_names

    for item in files:
        year = item['year']
        base = {'year', 'bytes', 'version', 'url', 'sha256'}
        assert set(item) in (base, base | {'revision'})
        assert item['version'] == build.VERSION
        assert item['url'] == f'/api/download?year={year}'
        assert isinstance(item['bytes'], int) and item['bytes'] > 0
        assert build.HASH.fullmatch(item['sha256'])
        if 'revision' in item:
            assert item['revision'] == build.REVISION

        path = root / f'T{year}.gpkg'
        raw = path.read_bytes()
        assert len(raw) == item['bytes']
        assert hashlib.sha256(raw).hexdigest() == item['sha256']

        catalog, expected = expected_features(source, year)
        if catalog.get('revision') == build.REVISION:
            assert item.get('revision') == build.REVISION
        else:
            assert 'revision' not in item

        with closing(sqlite3.connect(path)) as con:
            assert con.execute('PRAGMA quick_check').fetchall() == [('ok',)]
            tables = {row[0] for row in con.execute("SELECT table_name FROM gpkg_contents WHERE data_type='features'")}
            assert tables == {f'T{year}_{level}' for level in build.LEVELS}
            for level in build.LEVELS:
                table = f'T{year}_{level}'
                geometry = con.execute(
                    'SELECT column_name, geometry_type_name, srs_id, z, m FROM gpkg_geometry_columns WHERE table_name=?',
                    (table,),
                ).fetchall()
                assert geometry == [('geom', 'MULTIPOLYGON', 4326, 0, 0)]
                columns = con.execute(f'PRAGMA table_info("{table}")').fetchall()
                assert [row[1] for row in columns] == ['fid', 'geom', *build.FIELDS]
                types = {row[1]: row[2] for row in columns}
                assert types['year'] == 'INTEGER'
                assert all(types[field] == 'TEXT' for field in build.FIELDS if field != 'year')
                count = con.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                assert count == len(expected[level])

                frame = pyogrio.read_dataframe(path, layer=table, columns=list(build.FIELDS), read_geometry=True)
                assert frame.crs.to_epsg() == 4326
                assert len(frame) == len(expected[level])
                for i, (props, geom) in enumerate(expected[level]):
                    row = frame.iloc[i]
                    for field in build.FIELDS:
                        value = row[field]
                        expected_value = props[field]
                        if field == 'year':
                            assert int(value) == expected_value == year
                        elif expected_value is None:
                            assert value is None or (isinstance(value, float) and math.isnan(value))
                        else:
                            assert value == expected_value
                    actual_geom = row.geometry if row.geometry is not None else None
                    if hasattr(actual_geom, 'is_empty') and actual_geom.is_empty:
                        actual_geom = None
                    assert normalized(actual_geom) == geom
    return index


def synthetic_package(root, revision='neilingding-island'):
    year = 2026
    package = Path(root) / 'packages' / str(year)
    polygon = {'type': 'Polygon', 'coordinates': [[[116.0, 40.0], [116.1, 40.0], [116.1, 40.1], [116.0, 40.0]]]}
    multi = {'type': 'MultiPolygon', 'coordinates': [[[[116.2, 40.2], [116.3, 40.2], [116.3, 40.3], [116.2, 40.2]]]]}
    catalog = {
        'year': year,
        'sourceYear': year,
        'inherited': False,
        'levels': {
            'province': [{'code': '110000', 'name': '北京市', 'count': 1, 'bbox': [116.0, 40.0, 116.1, 40.1]}],
            'prefecture': [{'code': '110000', 'name': '北京市', 'count': 1, 'bbox': [116.2, 40.2, 116.3, 40.3]}],
            'county': [{'code': '110000', 'name': '北京市', 'count': 2, 'bbox': [116.0, 40.0, 116.1, 40.1]}],
        },
    }
    if revision is not None:
        catalog['revision'] = revision
    write(package / 'catalog.json', catalog)
    base = {'level': 'province', 'provinceCode': '110000', 'provinceName': '北京市', 'year': year, 'kind': '直辖市', 'secret': 'drop-me'}
    province = {'type': 'Feature', 'properties': {**base, 'featureId': 'p1', 'code': '', 'name': '北京市'}, 'geometry': polygon}
    prefecture = {'type': 'Feature', 'properties': {**base, 'featureId': 's1', 'code': '110100', 'name': '北京市', 'level': 'prefecture'}, 'geometry': multi}
    county = {'type': 'Feature', 'properties': {**base, 'featureId': 'c1', 'code': '', 'name': '东城区', 'level': 'county'}, 'geometry': None}
    county_null = {'type': 'Feature', 'properties': {**base, 'featureId': 'c2', 'code': None, 'name': '西城区', 'level': 'county'}, 'geometry': None}
    write(package / 'features' / 'province' / 'all.json', {'type': 'FeatureCollection', 'features': [province]})
    write(package / 'features' / 'prefecture' / '110000.json', {'type': 'FeatureCollection', 'features': [prefecture]})
    write(package / 'features' / 'county' / '110000.json', {'type': 'FeatureCollection', 'features': [county, county_null]})
    return year


def test_synthetic():
    with tempfile.TemporaryDirectory(prefix='downloads-synthetic-', dir=build.PUBLIC) as tmp:
        root = Path(tmp)
        year = synthetic_package(root / 'source')
        result = build.build(root / 'source', root / 'downloads', [year])
        verify(root / 'downloads', root / 'source', [year])
        assert result['files'][0]['revision'] == build.REVISION

        bad = root / 'bad'
        synthetic_package(bad, revision='other-revision')
        try:
            build.build(bad, root / 'bad-downloads', [year])
        except ValueError as exc:
            assert 'revision' in str(exc)
        else:
            raise AssertionError('unsupported revision accepted')

        try:
            build.build(root / 'source', build.ROOT / 'logs' / 'outside-downloads-test', [year])
        except ValueError as exc:
            assert 'output must be inside' in str(exc)
        else:
            raise AssertionError('output guard failed')


def test_release_root():
    old = build.RELEASE
    try:
        with tempfile.TemporaryDirectory(prefix='cloud-release-', dir=build.ROOT / 'runtime') as tmp:
            release = Path(tmp)
            build.RELEASE = release
            year = synthetic_package(release)
            result = build.build(release, release / 'downloads', [year])
            assert result['files'][0]['year'] == year
            assert (release / 'downloads' / f'T{year}.gpkg').is_file()
    finally:
        build.RELEASE = old


def main():
    start = time.time()
    with tempfile.TemporaryDirectory(prefix='downloads-test-', dir=build.PUBLIC) as tmp:
        root = Path(tmp)
        first = root / 'first'
        second = root / 'second'
        index = build.build(build.PUBLIC, first, [2026])
        verification = verify(first, build.PUBLIC, [2026])
        assert verification == index
        counts = {}
        with closing(sqlite3.connect(first / 'T2026.gpkg')) as con:
            for level in build.LEVELS:
                counts[level] = con.execute(f'SELECT count(*) FROM "T2026_{level}"').fetchone()[0]
        assert counts == {'province': 34, 'prefecture': 345, 'county': 2853}
        time.sleep(1.1)
        again = build.build(build.PUBLIC, second, [2026])
        verify(second, build.PUBLIC, [2026])
        assert index == again
        assert (first / 'index.json').read_bytes() == (second / 'index.json').read_bytes()
        assert (first / 'T2026.gpkg').read_bytes() == (second / 'T2026.gpkg').read_bytes()
        print(f'2026 verified twice: {counts}, {index["files"][0]["bytes"]} bytes; identical')

    test_synthetic()
    print('synthetic revision/whitelist/guard verified')
    test_release_root()
    print('cloud-release output root verified')
    print(f'all download checks passed in {time.time() - start:.1f}s')


if __name__ == '__main__':
    main()
