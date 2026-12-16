#!/usr/bin/env python3
"""Offline, read-only acceptance of the local catalog and annual GPKG selection.

Run: python -B qa/catalog_matrix.py [--api-base http://127.0.0.1:8912]
Exit 1 on an acceptance failure, 2 for inaccessible/invalid inputs. No reports written.
The catalog describes R1; R2 is used only for 1995–1999 downloads.
When CTAMAP_ISLAND_DIR points at a verified overlay directory, years with an
approved overlay use parent/corrected/T{year}_NLD.gpkg for delivery while the
version stays unchanged; the revision marker is internal and must not appear in the API.
"""
import argparse
import json
import math
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

SITE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SITE))
from local_paths import get_path
YEARS = range(1949, 2027)
LEVELS = ('province', 'prefecture', 'county')
ISLAND_REVISION = 'neilingding-island'


def open_ro(path):
    path = path.resolve(strict=True)
    # immutable avoids SQLite creating a journal/shm; do not silently ignore a live WAL.
    if Path(str(path) + '-wal').exists():
        raise RuntimeError(f'WAL exists; cannot safely use an immutable snapshot: {path}')
    con = sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)
    con.execute('PRAGMA query_only=ON')
    return con


def qident(value):
    return '"' + value.replace('"', '""') + '"'


def optional_path(name):
    try:
        return get_path(name)
    except (RuntimeError, OSError, ValueError):
        return None


def load_island_module():
    server_dir = str(SITE / 'server')
    if server_dir not in sys.path:
        sys.path.insert(0, server_dir)
    import island_overlay
    return island_overlay


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--api-base', help='optional loopback service origin, e.g. http://127.0.0.1:8912')
    args = parser.parse_args()
    catalog = get_path('CTAMAP_CATALOG')
    r1_dir = get_path('CTAMAP_R1_GPKG_DIR')
    r2_dir = get_path('CTAMAP_R2_GPKG_DIR')
    graded_dir = get_path('CTAMAP_GRADED_DIR')
    island_dir = optional_path('CTAMAP_ISLAND_DIR')
    if island_dir is not None and not island_dir.is_dir():
        island_dir = None
    island_overlay = load_island_module() if island_dir is not None else None
    errors = []
    def check(ok, message):
        if not ok:
            errors.append(message)
            print('FAIL', message)

    with open_ro(catalog) as db:
        rows = db.execute('SELECT body FROM manifest').fetchall()
        if len(rows) != 1:
            raise ValueError(f'Expected one manifest, found {len(rows)}')
        manifest = json.loads(rows[0][0])
        items = manifest['years']
        years = {x['year']: x for x in items}
        check(len(items) == 78 and set(years) == set(YEARS), 'manifest must contain each year 1949–2026 exactly once')
        check(manifest.get('source', {}).get('name') == 'CTAmap 研究数据 R1' and manifest.get('source', {}).get('snapshotRange') == [1949, 2026], 'unexpected catalog source or snapshot range')
        print('CATALOG', catalog, 'source=', json.dumps(manifest.get('source'), ensure_ascii=False), 'revision=', manifest.get('revision'))
        print('DOWNLOAD: R2 for 1995–1999; R1 for all other years. Catalog source is independently recorded above.')
        counts = {(y, level, str(province)): n for y, level, province, n in db.execute(
            'SELECT year,level,province,count(*) FROM feature GROUP BY year,level,province')}
        shards = {(y, level, str(province)): bbox for y, level, province, bbox in db.execute(
            'SELECT year,level,province,bbox FROM shard')}
        check(set(counts) == set(shards), f'feature/shard keys differ: features-only={len(set(counts)-set(shards))}, shards-only={len(set(shards)-set(counts))}')
        seen = set()
        matrix = 0
        sample_count = 0
        differences = []
        expected_differences = []
        selection_count = 0
        selected = {}
        for year in YEARS:
            item = years.get(year)
            if item is None:
                continue
            source_year = item.get('sourceYear')
            check(isinstance(source_year, int) and 1949 <= source_year <= 2026, f'{year} invalid sourceYear {source_year}')
            check(item.get('inherited') is (source_year != year), f'{year} inherited/sourceYear inconsistent')
            r2 = 1995 <= year <= 1999
            path = (r2_dir if r2 else r1_dir) / (f'T{year}_R2.gpkg' if r2 else f'T{year}.gpkg')
            if not path.is_file():
                check(False, f'{year} selected GPKG missing: {path}')
                continue
            selection_count += 1
            version = 'R2' if r2 else 'R1'
            delivery_path = path
            revision = None
            overlay = None
            if island_dir is not None and (island_dir / f'{year}.json').is_file():
                corrected = island_dir.parent / 'corrected' / f'T{year}_NLD.gpkg'
                try:
                    overlay = island_overlay.load_overlay(
                        island_dir, year, catalog, path, corrected, version
                    )
                    if overlay is None:
                        raise ValueError('manifest present but overlay not loaded')
                    delivery_path = overlay.corrected_path
                    revision = ISLAND_REVISION
                except Exception as exc:
                    check(False, f'{year} island overlay invalid: {exc}')
                    delivery_path = corrected
                    revision = ISLAND_REVISION
            selected[year] = (delivery_path, version, revision)
            source_counts = {}
            with open_ro(path) as gpkg:
                feature_tables = {r[0] for r in gpkg.execute("SELECT table_name FROM gpkg_contents WHERE data_type='features'")}
                for level in LEVELS:
                    table = f'T{year}_{level}'
                    check(table in feature_tables, f'{year}/{level} missing GPKG layer {table}')
                    if table not in feature_tables:
                        continue
                    raw_count = gpkg.execute('SELECT count(*) FROM ' + qident(table)).fetchone()[0]
                    source_counts[level] = raw_count
                    entries = item.get('levels', {}).get(level, [])
                    check(bool(entries), f'{year}/{level} empty manifest level')
                    total = 0
                    for entry in entries:
                        matrix += 1
                        code = str(entry.get('code', ''))
                        key = (year, level, code)
                        check(key not in seen, f'{key} duplicate manifest entry')
                        seen.add(key)
                        check(bool(re.fullmatch(r'\d{6}', code)), f'{key} invalid province code')
                        check(bool(entry.get('name')), f'{key} missing name')
                        count = entry.get('count')
                        check(isinstance(count, int) and count > 0, f'{key} invalid count {count}')
                        if isinstance(count, int):
                            total += count
                        check(counts.get(key) == count, f'{key} manifest count={count}, feature count={counts.get(key)}')
                        bbox = entry.get('bbox')
                        valid_bbox = isinstance(bbox, list) and len(bbox) == 4 and all(isinstance(v, (int, float)) and math.isfinite(v) for v in bbox) and bbox[0] <= bbox[2] and bbox[1] <= bbox[3]
                        check(valid_bbox, f'{key} invalid bbox {bbox}')
                        if key in shards:
                            check(json.loads(shards[key]) == bbox, f'{key} manifest/shard bbox mismatch')
                    actual = sum(n for (y, lev, _), n in counts.items() if y == year and lev == level)
                    check(total == actual, f'{year}/{level} manifest total={total}, index total={actual}')
                    expected_count = raw_count
                    reason = 'selected GPKG'
                    if 1949 <= year <= 1979 and level == 'county':
                        ref = graded_dir / str(year) / f'T{year}_reference.gpkg'
                        with open_ro(ref) as ref_db:
                            expected_count = sum(ref_db.execute('SELECT count(*) FROM ' + qident(t)).fetchone()[0] for t in ('county_main', 'county_limited'))
                        reason = 'R1 county reference (main+limited)'
                    elif r2:
                        r1 = r1_dir / f'T{year}.gpkg'
                        with open_ro(r1) as r1_db:
                            expected_count = r1_db.execute('SELECT count(*) FROM ' + qident(table)).fetchone()[0]
                        reason = 'R1 catalog; R2 selected download'
                    if total != raw_count:
                        difference = (year, level, total, raw_count, reason)
                        if total == expected_count and (r2 or (year <= 1979 and level == 'county')):
                            expected_differences.append(difference)
                            print('EXPECTED_DIFFERENCE', *difference)
                        else:
                            differences.append(difference)
                    check(total == expected_count, f'{year}/{level} catalog={total}, {reason} expected={expected_count}, selected GPKG={raw_count}')
                    # One deterministic province sample for each year and level; no GEOS.
                    if entries:
                        entry = sorted(entries, key=lambda x: str(x.get('code', '')))[0]
                        code = str(entry.get('code', ''))
                        row = db.execute('SELECT f.feature_id,f.geometry_id,f.properties,g.body FROM feature f LEFT JOIN geometry g ON f.geometry_id=g.geometry_id WHERE f.year=? AND f.level=? AND f.province=? ORDER BY f.fid LIMIT 1', (year, level, code)).fetchone()
                        check(row is not None, f'{year}/{level}/{code} sample missing')
                        if row:
                            fid, gid, properties, geometry = row
                            props = json.loads(properties)
                            check(bool(fid and gid and geometry), f'{year}/{level}/{code} missing sample identity/geometry')
                            check(props.get('featureId') == fid and props.get('year') == year and props.get('level') == level and props.get('provinceCode') == code, f'{year}/{level}/{code} sample identity mismatch')
                            check(props.get('sourceYear') == source_year and props.get('inherited') == item.get('inherited'), f'{year}/{level}/{code} sample source mismatch')
                            if geometry:
                                geom = json.loads(geometry)
                                check(isinstance(geom, dict) and geom.get('type') in ('Polygon', 'MultiPolygon') and bool(geom.get('coordinates')), f'{year}/{level}/{code} invalid sample geometry')
                            sample_count += 1
                    print(f'MATRIX {year} {level} provinces={len(entries)} index={actual} gpkg={raw_count} version={"R2" if r2 else "R1"} sourceYear={source_year}')
            if overlay is not None:
                check(delivery_path.is_file(), f'{year} corrected package missing: {delivery_path.name}')
                if delivery_path.is_file():
                    with open_ro(delivery_path) as corrected_db:
                        corrected_tables = {r[0] for r in corrected_db.execute("SELECT table_name FROM gpkg_contents WHERE data_type='features'")}
                        check(corrected_tables == feature_tables, f'{year} corrected GPKG feature tables differ from source')
                        for level in LEVELS:
                            table = f'T{year}_{level}'
                            if table in corrected_tables:
                                count = corrected_db.execute('SELECT count(*) FROM ' + qident(table)).fetchone()[0]
                                check(count == source_counts.get(level), f'{year}/{level} corrected layer count={count}, source={source_counts.get(level)}')
                print(f'ISLAND {year} revision={revision} version={version} delivery={delivery_path.name}')
        check(seen == set(counts), f'manifest/feature keys differ: manifest-only={len(seen-set(counts))}, features-only={len(set(counts)-seen)}')
        check(selection_count == 78, f'expected 78 selected GPKGs, found {selection_count}')
        if args.api_base:
            origin = urlsplit(args.api_base)
            if origin.scheme != 'http' or origin.hostname != '127.0.0.1' or origin.path not in ('', '/') or origin.query or origin.fragment or origin.username:
                raise ValueError('--api-base must be a plain 127.0.0.1 HTTP origin')
            with urlopen(args.api_base.rstrip('/') + '/api/files', timeout=10) as response:
                files_payload = json.load(response)
            file_items = files_payload['files']
            api_files = {x['year']: x for x in file_items}
            check(len(file_items) == 78 and set(api_files) == set(YEARS), '/api/files must contain each year exactly once')
            check('neilingding' not in json.dumps(files_payload, ensure_ascii=False).lower(), '/api/files exposes island revision metadata')
            for year, (path, version, revision) in selected.items():
                item = api_files.get(year, {})
                check(item.get('version') == version, f'/api/files {year} version={item.get("version")}, expected={version}')
                check('revision' not in item, f'/api/files {year} exposes revision field')
                check(item.get('bytes') == path.stat().st_size, f'/api/files {year} byte count does not match selected {version} file')
                check(isinstance(item.get('url'), str) and bool(item['url']), f'/api/files {year} missing URL')
            print('API_FILES checked', len(file_items))
        else:
            print('API_FILES not checked; supply --api-base when the loopback service is ready')
        delta = Counter()
        for year, level, catalog_count, gpkg_count, reason in expected_differences:
            delta['reference_county' if year <= 1979 else 'r2_' + level] += gpkg_count - catalog_count
        check(delta['reference_county'] == 6916, f'1949–1979 county reference delta {delta["reference_county"]}, expected 6916')
        check(delta['r2_province'] == 12 and delta['r2_prefecture'] == 64 and delta['r2_county'] == 0, f'1995–1999 R2 deltas {dict(delta)}, expected province=12 prefecture=64 county=0')
        print('EXPECTED_DELTAS', dict(delta))
        missing_geometry = db.execute('SELECT count(*) FROM feature f LEFT JOIN geometry g ON g.geometry_id=f.geometry_id WHERE g.geometry_id IS NULL').fetchone()[0]
        check(missing_geometry == 0, f'{missing_geometry} feature geometry references missing')
        invalid_json = db.execute('SELECT count(*) FROM feature WHERE NOT json_valid(properties)').fetchone()[0]
        check(invalid_json == 0, f'{invalid_json} feature properties are invalid JSON')
        # These use exact names, codes and parent provinces, including ambiguous 南山区.
        cases = []
        for year in (2014, 2015, 2016, 2017):
            cases.append((year, 'county', '210000', '210112', '东陵区' if year == 2014 else '浑南区'))
        cases.extend([(2018, 'prefecture', '370000', '371200', '莱芜市'),
                      (2018, 'county', '370000', '371202', '莱城区'),
                      (2018, 'county', '370000', '371203', '钢城区'),
                      (2021, 'county', '230000', '230404', '南山区'),
                      (2021, 'county', '440000', '440305', '南山区')])
        for year in (2024, 2025, 2026):
            cases.extend([(year, 'county', '540000', '540481', '米林市'), (year, 'county', '540000', '540581', '错那市')])
        for year, level, province, code, name in cases:
            hits = []
            for (properties,) in db.execute('SELECT properties FROM feature WHERE year=? AND level=? AND province=?', (year, level, province)):
                props = json.loads(properties)
                if props.get('code') == code:
                    hits.append((props.get('name'), props.get('provinceCode')))
            check(hits == [(name, province)], f'regression {year}/{level}/{code}: expected {(name, province)}, got {hits}')
        print(f'REGRESSION {len(cases)} exact records in four requested groups')
        print(f'SUMMARY years={len(years)} cells={matrix} samples={sample_count}/234 selection_files={selection_count} expected_difference_year_levels={len(expected_differences)} unexpected_difference_year_levels={len(differences)} failures={len(errors)}')
        print('MISMATCH_BY_LEVEL', dict(Counter(level for _, level, _, _, _ in differences)))
        return 1 if errors else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RuntimeError) as exc:
        print('ERROR', exc, file=sys.stderr)
        sys.exit(2)
