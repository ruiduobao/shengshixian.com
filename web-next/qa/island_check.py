#!/usr/bin/env python3
"""Read-only comparison of island points in source GPKGs, catalog, and local API.

Original mode:
  python -B qa/island_check.py --years 1949-2026
  python -B qa/island_check.py --point inner=113.80236065,22.41332586 --expect 2020:county:inner:440402

Corrected mode (explicit directory; does not enable service configuration):
  python -B qa/island_check.py --mode corrected --corrected-dir PATH --years 2026 \\
    --expect 2026:county:inner:440402 \\
    --corrected-expect 2026:county:inner:440305 \\
    --expect-delta 2026:county:inner:DIFFERENT

  Add --applied once the local service actually serves corrected geometry:
    inner: API == corrected GPKG; raw == catalog; raw/catalog stays on --expect.
    outer: raw == catalog == corrected == API.
    --corrected-expect applies to both corrected GPKG and API.
    --expect-delta then asserts corrected-vs-original relation (raw and catalog).

Corrected mode resolves PATH/T<year>_NLD.gpkg for every requested year, compares the
corrected GPKG with the current API and the raw GPKG, and checks --expect against
the baseline expected side, --corrected-expect against the corrected side, and
--expect-delta against the relevant relations.  The catalog and feature API
responses must expose no outward-facing island revision identifiers (no
"revision" keys or island-name markers) while still serving the corrected
geometry.  Its default year range is
2011-2026, with built-in expectations for the inner/outer points in that batch
(overridable per key by explicit flags). Requires shapely and fiona. No service
or source files are modified.
"""
import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import urlopen

import fiona
from shapely.geometry import Point, shape

ROOT = Path(__file__).resolve().parents[1]
POINTS = {"inner": (113.80236065052452, 22.41332586299822),
          "outer": (114.036352, 22.101290)}
BATCH_YEARS = tuple(range(2011, 2027))
BATCH_ORIGINAL = {
    ('prefecture', 'inner'): '440400', ('prefecture', 'outer'): '440400',
    ('county', 'inner'): '440402', ('county', 'outer'): '440402',
}
BATCH_CORRECTED = {
    ('prefecture', 'inner'): '440300', ('prefecture', 'outer'): '440400',
    ('county', 'inner'): '440305', ('county', 'outer'): '440402',
}
EXTERNAL_IDENTIFIER_KEYS = ('revision', 'neilingding')
EXTERNAL_IDENTIFIER_VALUES = ('neilingding', '\u5185\u4f36\u4ed4', '\u4f36\u4ed4',
                              '\u5f52\u5c5e\u4fee\u6b63', '\u5c9b\u5c7f\u4fee\u6b63')


def parse_years(text):
    years = set()
    for item in text.split(','):
        parts = item.split('-')
        if len(parts) == 1:
            years.add(int(parts[0]))
        elif len(parts) == 2:
            start, end = map(int, parts)
            if start > end:
                raise ValueError('year range is reversed')
            years.update(range(start, end + 1))
        else:
            raise ValueError('invalid years')
    if not years or min(years) < 1949 or max(years) > 2026:
        raise ValueError('years must be between 1949 and 2026')
    return sorted(years)


def feature_hits(features, points):
    hits = {key: [] for key in points}
    for feature in features:
        if not feature.get('geometry'):
            continue
        geometry = shape(feature['geometry'])
        for key, pt in points.items():
            if geometry.covers(pt):
                props = feature['properties']
                hits[key].append({'code': str(props.get('code') or ''),
                                  'name': props.get('name'),
                                  'featureId': props.get('featureId')})
    return hits


def raw_hits(path, year, level, points):
    result = {key: [] for key in points}
    if not path.is_file():
        raise FileNotFoundError(path)
    layers = fiona.listlayers(str(path))
    wanted = f'T{year}_{level}'
    matches = [x for x in layers if x == wanted]
    if not matches:
        matches = [x for x in layers if x.lower().endswith('_' + level)]
    if len(matches) != 1:
        raise ValueError(f'{path}: cannot identify {level} layer: {layers}')
    with fiona.open(str(path), layer=matches[0]) as source:
        if source.crs and source.crs.to_epsg() != 4326:
            raise ValueError(f'unexpected CRS {source.crs} in {path}')
        for key, pt in points.items():
            for feature in source.filter(bbox=(pt.x, pt.y, pt.x, pt.y)):
                if feature['geometry'] and shape(feature['geometry']).covers(pt):
                    props = dict(feature['properties'])
                    result[key].append({'code': str(props.get('区划码') or props.get('code') or ''),
                                        'name': props.get('地名'),
                                        'prefecture': props.get('地级')})
    return result


def codes(items):
    return sorted(item['code'] for item in items)


def parse_code_expectations(items, years, points, flag, allow_none=True):
    expected = {}
    for item in items:
        parts = item.split(':')
        if len(parts) != 4 or parts[1] not in ('prefecture', 'county'):
            raise ValueError(f'invalid {flag}: {item}')
        year, level, name, code = parts
        year = int(year)
        if year not in years or name not in points:
            raise ValueError(f'{flag} outside requested years/points: {item}')
        if allow_none and code == 'NONE':
            wanted = []
        elif code.isdigit() and len(code) == 6:
            wanted = [code]
        else:
            raise ValueError(f'invalid code in {flag}: {item}')
        if (year, level, name) in expected:
            raise ValueError(f'duplicate {flag}: {item}')
        expected[(year, level, name)] = wanted
    return expected


def parse_delta_expectations(items, years, points):
    expected = {}
    for item in items:
        parts = item.split(':')
        if len(parts) != 4 or parts[1] not in ('prefecture', 'county'):
            raise ValueError(f'invalid --expect-delta: {item}')
        year, level, name, relation = parts
        year = int(year)
        relation = relation.lower()
        if year not in years or name not in points or relation not in ('same', 'different'):
            raise ValueError(f'invalid --expect-delta: {item}')
        key = (year, level, name)
        if key in expected:
            raise ValueError(f'duplicate --expect-delta: {item}')
        expected[key] = relation
    return expected


def relation(left, right):
    return 'same' if left == right else 'different'


def external_identifier_hits(value, path=''):
    hits = []
    if isinstance(value, dict):
        for key, item in value.items():
            key_text = str(key)
            if any(token in key_text.lower() for token in EXTERNAL_IDENTIFIER_KEYS):
                hits.append(f'{path}.{key_text}' if path else key_text)
            hits.extend(external_identifier_hits(item, f'{path}.{key_text}' if path else key_text))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            hits.extend(external_identifier_hits(item, f'{path}[{index}]'))
    elif isinstance(value, str):
        if any(token in value.lower() for token in EXTERNAL_IDENTIFIER_VALUES):
            hits.append(f'{path}={value[:80]!r}')
    return hits


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('original', 'corrected'), default='original',
                        help='original: baseline three-way check; corrected: compare NLD GPKGs')
    parser.add_argument('--corrected-dir', metavar='DIR',
                        help='corrected mode only: directory containing T<year>_NLD.gpkg')
    parser.add_argument('--applied', action='store_true',
                        help='corrected mode only: service already serves corrected geometry; '
                             'inner API==corrected, raw==catalog, outer all four equal')
    parser.add_argument('--years', default=None,
                        help='years and ranges (default: 2011-2026 in corrected mode, 2020,2026 in original mode)')
    parser.add_argument('--catalog', help='override CTAMAP_CATALOG SQLite')
    parser.add_argument('--api', default='http://127.0.0.1:8912', help='local API base URL')
    parser.add_argument('--province', default='440000')
    parser.add_argument('--point', action='append', default=[], metavar='NAME=LON,LAT')
    parser.add_argument('--expect', action='append', default=[], metavar='YEAR:LEVEL:POINT:CODE',
                        help='assert exactly this code, or NONE for no hit; repeatable; '
                             'original: catalog/API/raw; corrected: raw/API baseline; '
                             'corrected+--applied: raw/catalog baseline')
    parser.add_argument('--corrected-expect', action='append', default=[],
                        metavar='YEAR:LEVEL:POINT:CODE',
                        help='corrected mode only: assert corrected GPKG code, or NONE; repeatable; '
                             'with --applied also asserts API')
    parser.add_argument('--expect-delta', action='append', default=[],
                        metavar='YEAR:LEVEL:POINT:SAME|DIFFERENT',
                        help='corrected mode only: expected corrected-vs-API and corrected-vs-raw relation; '
                             'with --applied: corrected-vs-raw and corrected-vs-catalog')
    args = parser.parse_args()
    if args.mode == 'corrected' and not args.corrected_dir:
        parser.error('--mode corrected requires --corrected-dir')
    if args.mode == 'original' and (
            args.corrected_dir or args.applied or args.corrected_expect or args.expect_delta):
        parser.error('--corrected-dir/--applied/--corrected-expect/--expect-delta require --mode corrected')
    if args.applied and args.mode != 'corrected':
        parser.error('--applied requires --mode corrected')
    parsed = urlsplit(args.api)
    if parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost', '::1'):
        parser.error('API must be an HTTP loopback address')
    try:
        year_text = args.years or ('2011-2026' if args.mode == 'corrected' else '2020,2026')
        years = parse_years(year_text)
        coordinates = dict(POINTS)
        for item in args.point:
            name, xy = item.split('=', 1)
            lon, lat = map(float, xy.split(','))
            if not name or not (-180 <= lon <= 180 and -90 <= lat <= 90):
                raise ValueError('invalid point')
            coordinates[name] = (lon, lat)
        points = {name: Point(*xy) for name, xy in coordinates.items()}
        expected = parse_code_expectations(args.expect, years, points, '--expect')
        corrected_expected = parse_code_expectations(
            args.corrected_expect, years, points, '--corrected-expect')
        delta_expected = parse_delta_expectations(args.expect_delta, years, points)
        corrected_mode = args.mode == 'corrected'
        applied = args.applied
        if corrected_mode:
            for year in years:
                if year not in BATCH_YEARS:
                    continue
                for (level, name), original_code in BATCH_ORIGINAL.items():
                    if name not in points or coordinates[name] != POINTS[name]:
                        continue
                    key = (year, level, name)
                    corrected_code = BATCH_CORRECTED[(level, name)]
                    expected.setdefault(key, [original_code])
                    corrected_expected.setdefault(key, [corrected_code])
                    delta_expected.setdefault(
                        key, 'different' if original_code != corrected_code else 'same')
        corrected_dir = Path(args.corrected_dir).resolve() if corrected_mode else None
        corrected_files = {}
        if corrected_mode:
            if not corrected_dir.is_dir():
                raise NotADirectoryError(f'corrected directory not found: {corrected_dir}')
            corrected_files = {year: corrected_dir / f'T{year}_NLD.gpkg' for year in years}
            missing = [str(path) for path in corrected_files.values() if not path.is_file()]
            if missing:
                raise FileNotFoundError('missing corrected GPKG for requested year(s): ' + ', '.join(missing))
        config = json.loads((ROOT / 'runtime' / 'paths.json').read_text(encoding='utf-8'))
        catalog = Path(args.catalog or config['CTAMAP_CATALOG']).resolve()
        uri = catalog.as_uri() + '?mode=ro'
        failures = 0
        header = {'catalog': str(catalog), 'api': args.api, 'points': coordinates}
        if corrected_mode:
            header.update({'mode': 'corrected', 'applied': applied,
                           'corrected_dir': str(corrected_dir),
                           'overlay_configured': bool(
                               os.environ.get('CTAMAP_ISLAND_DIR')
                               or config.get('CTAMAP_ISLAND_DIR')),
                           'years': years})
        print(json.dumps(header, ensure_ascii=False))
        with sqlite3.connect(uri, uri=True) as db:
            for year in years:
                r2 = Path(config['CTAMAP_R2_GPKG_DIR']) / f'T{year}_R2.gpkg'
                r1 = Path(config['CTAMAP_R1_GPKG_DIR']) / f'T{year}.gpkg'
                raw = r2 if 1995 <= year <= 1999 and r2.is_file() else r1
                corrected_path = corrected_files.get(year)
                catalog_query = urlencode({'year': year})
                with urlopen(args.api.rstrip('/') + '/api/catalog?' + catalog_query, timeout=60) as response:
                    api_catalog = json.load(response)
                catalog_identifier_hits = external_identifier_hits(api_catalog)
                for level in ('prefecture', 'county'):
                    rows = db.execute('SELECT f.properties,g.body FROM feature f LEFT JOIN geometry g ON f.geometry_id=g.geometry_id WHERE f.year=? AND f.level=? AND f.province=?', (year, level, args.province))
                    catalog_features = [{'properties': json.loads(p), 'geometry': json.loads(g) if g else None} for p, g in rows]
                    query = urlencode({'year': year, 'level': level, 'province': args.province})
                    with urlopen(args.api.rstrip('/') + '/api/features?' + query, timeout=60) as response:
                        payload = json.load(response)
                    if payload.get('type') != 'FeatureCollection':
                        raise ValueError(f'invalid API response for {year} {level}')
                    feature_identifier_hits = external_identifier_hits(payload)
                    identifier_hits = list(dict.fromkeys(
                        catalog_identifier_hits + feature_identifier_hits))[:10]
                    identifiers_ok = not identifier_hits
                    api_features = payload['features']
                    cat = feature_hits(catalog_features, points)
                    api = feature_hits(api_features, points)
                    source = raw_hits(raw, year, level, points)
                    corrected = (raw_hits(corrected_path, year, level, points)
                                 if corrected_mode else None)
                    for name in points:
                        catalog_codes, api_codes, raw_codes = codes(cat[name]), codes(api[name]), codes(source[name])
                        key = (year, level, name)
                        want = expected.get(key)
                        if not corrected_mode:
                            mismatch = catalog_codes != api_codes or catalog_codes != raw_codes
                            expectation_failed = want is not None and (
                                catalog_codes != want or api_codes != want or raw_codes != want)
                            failures += bool(mismatch or expectation_failed or not identifiers_ok)
                            print(json.dumps({'year': year, 'level': level, 'point': name,
                                  'raw_file': str(raw), 'raw': source[name], 'catalog': cat[name],
                                  'api': api[name], 'mismatch': mismatch,
                                  'external_identifiers_clean': identifiers_ok,
                                  'external_identifier_hits': identifier_hits,
                                  'expected': want, 'expectation_failed': expectation_failed}, ensure_ascii=False))
                            continue

                        corrected_codes = codes(corrected[name])
                        corrected_want = corrected_expected.get(key)
                        delta_want = delta_expected.get(key)
                        corrected_vs_api = relation(corrected_codes, api_codes)
                        corrected_vs_raw = relation(corrected_codes, raw_codes)
                        corrected_vs_catalog = relation(corrected_codes, catalog_codes)
                        raw_vs_catalog = relation(raw_codes, catalog_codes)
                        original_mismatch = raw_codes != catalog_codes
                        api_matches_corrected = api_codes == corrected_codes
                        all_four_consistent = (
                            raw_codes == catalog_codes == corrected_codes == api_codes)
                        outer_mismatch = name == 'outer' and not all_four_consistent
                        if applied:
                            baseline_mismatch = original_mismatch
                            api_mismatch = not api_matches_corrected
                            baseline_failed = want is not None and (
                                raw_codes != want or catalog_codes != want)
                            api_failed = corrected_want is not None and (
                                api_codes != corrected_want)
                            delta_failed = delta_want is not None and (
                                corrected_vs_raw != delta_want
                                or corrected_vs_catalog != delta_want)
                        else:
                            baseline_mismatch = api_codes != raw_codes
                            api_mismatch = False
                            outer_mismatch = False
                            baseline_failed = want is not None and (
                                api_codes != want or raw_codes != want)
                            api_failed = False
                            delta_failed = delta_want is not None and (
                                corrected_vs_api != delta_want or corrected_vs_raw != delta_want)
                        corrected_failed = corrected_want is not None and corrected_codes != corrected_want
                        failed = (baseline_mismatch or baseline_failed or corrected_failed
                                  or delta_failed or api_mismatch or outer_mismatch
                                  or not identifiers_ok)
                        failures += bool(failed)
                        print(json.dumps({'mode': 'corrected', 'applied': applied,
                              'year': year, 'level': level, 'point': name,
                              'raw_file': str(raw), 'corrected_file': str(corrected_path),
                              'raw': source[name], 'catalog': cat[name], 'api': api[name],
                              'corrected': corrected[name],
                              'corrected_vs_api': corrected_vs_api,
                              'corrected_vs_raw': corrected_vs_raw,
                              'corrected_vs_catalog': corrected_vs_catalog,
                              'raw_vs_catalog': raw_vs_catalog,
                              'api_vs_raw': relation(api_codes, raw_codes),
                              'original_mismatch': original_mismatch,
                              'api_matches_raw': api_codes == raw_codes,
                              'api_matches_corrected': api_matches_corrected,
                              'outer_all_consistent': (all_four_consistent
                                                       if name == 'outer' else None),
                              'baseline_mismatch': baseline_mismatch,
                              'api_mismatch': api_mismatch,
                              'outer_mismatch': outer_mismatch,
                              'expected': want, 'corrected_expected': corrected_want,
                              'expected_delta': delta_want,
                              'expectation_failed': baseline_failed,
                              'corrected_expectation_failed': corrected_failed,
                              'api_expectation_failed': api_failed,
                              'delta_expectation_failed': delta_failed,
                              'external_identifiers_clean': identifiers_ok,
                              'external_identifier_hits': identifier_hits,
                              'failed': failed}, ensure_ascii=False))
        return 1 if failures else 0
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    sys.exit(main())
