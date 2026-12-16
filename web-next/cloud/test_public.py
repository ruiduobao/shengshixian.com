#!/usr/bin/env python3
"""Offline verification of generated packages, mandatory overlay validation and islands."""
import argparse
import hashlib
import json
import sqlite3
import tempfile
from pathlib import Path
import build_public as build

INNER = (113.80236065052452, 22.41332586299822)
OUTER = (114.036352, 22.101290)
EXPECTED_HITS = {
    'prefecture': {'inner': {'440300'}, 'outer': {'440400'}},
    'county': {'inner': {'440305'}, 'outer': {'440402'}},
}


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify(root):
    manifest = read(root / 'manifest.json')
    assert set(manifest) == {'schemaVersion', 'years', 'fileCount', 'totalBytes', 'files'}
    assert manifest['schemaVersion'] == 1
    files = manifest['files']
    assert len(files) == manifest['fileCount'] == len({x['key'] for x in files})
    assert sum(x['bytes'] for x in files) == manifest['totalBytes']
    assert {p.relative_to(root).as_posix() for p in (root / 'packages').rglob('*.json')} == {x['key'] for x in files}
    for item in files:
        assert set(item) == {'key', 'bytes', 'sha256'}
        path = (root / item['key']).resolve()
        assert root.resolve() in path.parents
        raw = path.read_bytes()
        assert len(raw) == item['bytes'] and hashlib.sha256(raw).hexdigest() == item['sha256']
    for year in manifest['years']:
        package = root / 'packages' / str(year)
        catalog = read(package / 'catalog.json')
        expected_keys = {'year', 'sourceYear', 'inherited', 'levels'}
        if 'revision' in catalog:
            assert catalog['revision'] == build.ISLAND_REVISION
            expected_keys.add('revision')
        assert set(catalog) == expected_keys
        assert catalog['year'] == year and set(catalog['levels']) == set(build.LEVELS)
        props = []
        for level in build.LEVELS:
            items = catalog['levels'][level]
            for item in items:
                assert set(item) == {'code', 'name', 'count', 'bbox'}
                assert build.CODE.fullmatch(item['code'])
                build.bbox(item['bbox'])
            paths = [package / 'features' / 'province' / 'all.json'] if level == 'province' else [package / 'features' / level / (x['code'] + '.json') for x in items]
            actual_counts = {}
            for path in paths:
                fc = read(path)
                assert set(fc) == {'type', 'features'} and fc['type'] == 'FeatureCollection'
                for feature in fc['features']:
                    assert set(feature) == {'type', 'properties', 'geometry'}
                    p = feature['properties']
                    assert set(p) == set(build.FIELDS)
                    assert feature == build.clean_feature(feature, year, level, p['provinceCode'])
                    assert level == 'province' or path.stem == p['provinceCode']
                    if feature['geometry'] is not None:
                        assert set(feature['geometry']) == {'type', 'coordinates'}
                    actual_counts[p['provinceCode']] = actual_counts.get(p['provinceCode'], 0) + 1
                    props.append(p)
            assert actual_counts == {x['code']: x['count'] for x in items if x['count']}
        search = read(package / 'search.json')
        assert set(search) == {'results'} and search['results'] == props
        assert len({p['featureId'] for p in props}) == len(props)
        assert all(set(p) == set(build.FIELDS) for p in props)
    return manifest


def point_hits(module, features, points):
    result = {name: set() for name in points}
    for feature in features:
        if not feature.get('geometry'):
            continue
        polygons = module._polygons(feature['geometry'])
        for name, point in points.items():
            if any(module._contains(poly, point) for poly in polygons):
                result[name].add(feature['properties']['code'])
    return result


def verify_island(root, year, module=None):
    """Check inner island moved to Shenzhen/Nanshan and outer island remains Zhuhai/Xiangzhou."""
    module = module or build.island_module()
    package = root / 'packages' / str(year)
    catalog = read(package / 'catalog.json')
    assert catalog.get('revision') == build.ISLAND_REVISION, f'{year} catalog missing island revision'
    for level in ('prefecture', 'county'):
        fc = read(package / 'features' / level / '440000.json')
        hits = point_hits(module, fc['features'], {'inner': INNER, 'outer': OUTER})
        assert hits == EXPECTED_HITS[level], f'{year} {level} island hits: {hits}'
    all_props = read(package / 'search.json')['results']
    assert all(set(p) == set(build.FIELDS) for p in all_props)


def make_synthetic_overlay(tmp, source, module):
    """Create a disposable approved overlay fixture from snapshot 2026 Guangdong features."""
    tmp = Path(tmp)
    source = Path(source)
    year = 2026
    index = read(source / 'index.json')
    entry = next(e for e in index['years'] if e['year'] == year)
    overlay_dir = tmp / 'overlay'
    corrected_dir = tmp / 'corrected'
    r1_dir = tmp / 'r1'
    overlay_dir.mkdir()
    corrected_dir.mkdir()
    r1_dir.mkdir()
    source_gpkg = r1_dir / f'T{year}.gpkg'
    corrected_gpkg = corrected_dir / f'T{year}_NLD.gpkg'
    source_gpkg.write_bytes(b'fixture-source')
    corrected_gpkg.write_bytes(b'fixture-corrected')
    (overlay_dir / 'receipt.txt').write_text('fixture approved review', encoding='utf-8')
    db = tmp / 'catalog.sqlite'
    levels_manifest = {}
    with sqlite3.connect(db) as conn:
        conn.executescript(
            'CREATE TABLE feature (year INTEGER, level TEXT, province TEXT, feature_id TEXT, properties TEXT, geometry_id INTEGER); '
            'CREATE TABLE geometry (geometry_id INTEGER, body TEXT);'
        )
        gid = 0
        for level, source_code, target_code in (('prefecture', '440400', '440300'), ('county', '440402', '440305')):
            shard = read(source / next(x['url'] for x in entry['levels'][level] if x['code'] == '440000'))
            source_feature = next(f for f in shard['features'] if f['properties']['code'] == source_code)
            target_feature = next(f for f in shard['features'] if f['properties']['code'] == target_code)
            src_polys = module._polygons(source_feature['geometry'])
            matches = [i for i, poly in enumerate(src_polys) if module._contains(poly, INNER)]
            assert len(matches) == 1
            island = src_polys[matches[0]]
            assert not any(module._contains(poly, INNER) for poly in module._polygons(target_feature['geometry']))
            for feature in (source_feature, target_feature):
                props = dict(feature['properties'])
                props['privateNative'] = 'never publish'
                gid += 1
                conn.execute('INSERT INTO geometry VALUES (?,?)', (gid, json.dumps(feature['geometry'], ensure_ascii=False, separators=(',', ':'))))
                conn.execute(
                    'INSERT INTO feature VALUES (?,?,?,?,?,?)',
                    (year, level, '440000', props['featureId'], json.dumps(props, ensure_ascii=False), gid),
                )
            levels_manifest[level] = {
                'source_feature_id': source_feature['properties']['featureId'],
                'target_feature_id': target_feature['properties']['featureId'],
                'source_geometry_sha256': module.geometry_hash(source_feature['geometry']),
                'target_geometry_sha256': module.geometry_hash(target_feature['geometry']),
                'polygon_sha256': module.geometry_hash(island),
                'point': list(INNER),
                'bbox': module._bbox(island),
            }
        conn.commit()
    manifest = {
        'schema': 1,
        'year': year,
        'status': 'approved',
        'version': 'R1',
        'catalog_sha256': sha(db),
        'source_gpkg_sha256': sha(source_gpkg),
        'corrected_gpkg_sha256': sha(corrected_gpkg),
        'receipts': [{'path': 'receipt.txt', 'sha256': sha(overlay_dir / 'receipt.txt')}],
        'levels': levels_manifest,
    }
    (overlay_dir / f'{year}.json').write_text(json.dumps(manifest, ensure_ascii=False), encoding='utf-8')
    return overlay_dir, db, r1_dir


def test_synthetic_overlay(source):
    module = build.island_module()
    with tempfile.TemporaryDirectory(prefix='island-fixture-', dir=build.OUTPUT) as tmp:
        tmp = Path(tmp)
        overlay_dir, db, r1_dir = make_synthetic_overlay(tmp, source, module)
        out = tmp / 'built'
        build.build(source, out, [2026], island_overlay=overlay_dir, catalog=db, r1_dir=r1_dir)
        verify(out)
        verify_island(out, 2026, module)
        built_catalog = read(out / 'packages' / '2026' / 'catalog.json')
        assert built_catalog['revision'] == build.ISLAND_REVISION
        missing_out = tmp / 'missing'
        try:
            build.build(source, missing_out, [2026])
        except ValueError as exc:
            assert '2011' in str(exc) or 'overlay' in str(exc)
        else:
            raise AssertionError('mandatory island overlay was not enforced')
        assert not missing_out.exists()
        partial_overlay = tmp / 'partial-overlay'
        partial_overlay.mkdir()
        try:
            build.build(source, tmp / 'partial-out', [2025], island_overlay=partial_overlay, catalog=db, r1_dir=r1_dir)
        except ValueError as exc:
            assert '2025' in str(exc)
        else:
            raise AssertionError('missing mandatory year manifest was not rejected')
        print('synthetic overlay fixture verified: inner island moved, outer island preserved, missing overlay rejected')


def test_actual_overlay(source, overlay_dir, catalog, r1_dir, years):
    module = build.island_module()
    with tempfile.TemporaryDirectory(prefix='island-actual-', dir=build.OUTPUT) as tmp:
        out = Path(tmp) / 'built'
        build.build(source, out, years, island_overlay=overlay_dir, catalog=catalog, r1_dir=r1_dir)
        verify(out)
        for year in years:
            assert read(out / 'packages' / str(year) / 'catalog.json')['revision'] == build.ISLAND_REVISION
            verify_island(out, year, module)
        print(f'actual approved overlay verified for years: {years}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True)
    parser.add_argument('--output', default=str(build.OUTPUT), help='existing build to verify')
    parser.add_argument('--island-overlay', help='actual approved overlay directory; enables actual overlay test')
    parser.add_argument('--catalog', help='read-only catalog SQLite for actual overlay test')
    parser.add_argument('--r1-dir', help='R1 GPKG directory for actual overlay test')
    parser.add_argument('--r2-dir', help='R2 GPKG directory for actual overlay test')
    parser.add_argument('--island-years', type=int, nargs='+', default=[2011, 2026])
    args = parser.parse_args()
    existing = verify(Path(args.output))
    print(f"verified {existing['fileCount']} files, {existing['totalBytes']} bytes", flush=True)
    test_synthetic_overlay(args.source)
    with tempfile.TemporaryDirectory(prefix='verification-', dir=build.OUTPUT) as tmp:
        root = Path(tmp)
        a, b = root / 'first', root / 'second'
        build.build(args.source, a, [1949])
        first = verify(a)
        build.build(args.source, b, [1949])
        second = verify(b)
        assert first == second
        assert (a / 'manifest.json').read_bytes() == (b / 'manifest.json').read_bytes()
        for item in first['files']:
            assert (a / item['key']).read_bytes() == (b / item['key']).read_bytes()
        print(f"1949 verified twice: {first['fileCount']} files, {first['totalBytes']} bytes; identical", flush=True)
    if args.island_overlay:
        if not args.catalog or not args.r1_dir:
            parser.error('--catalog and --r1-dir are required with --island-overlay')
        test_actual_overlay(args.source, args.island_overlay, args.catalog, args.r1_dir, args.island_years)


if __name__ == '__main__':
    main()
