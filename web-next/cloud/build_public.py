#!/usr/bin/env python3
"""Build offline public API objects from a national snapshot, one year at a time.

Example (small historical verification):
  python -B cloud/build_public.py --source <national-dir> --years 1949

For 2011–2026, approved Neilingding Island overlay validation is mandatory.
Use an explicit --output under runtime/cloud-public or runtime/cloud-release.
This script never publishes objects or produces downloadable native databases.
"""
import argparse
import hashlib
import importlib.util
import json
import math
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / 'runtime' / 'cloud-public'
RELEASE = ROOT / 'runtime' / 'cloud-release'
ALLOWED_OUTPUTS = (OUTPUT.resolve(), RELEASE.resolve())
LEVELS = ('province', 'prefecture', 'county')
FIELDS = ('featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind')
CODE = re.compile(r'^[0-9]{6}$')
HASH = re.compile(r'^[0-9a-f]{64}$')
ISLAND_REVISION = 'neilingding-island'
ISLAND_PROVINCE = '440000'
ISLAND_LEVELS = ('prefecture', 'county')
MANDATORY_ISLAND_YEARS = frozenset(range(2011, 2027))


def encoded(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def bbox(value):
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 4 or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in value):
        raise ValueError('invalid bbox')
    return value


def clean_geometry(geometry):
    if geometry is None:
        return None
    if not isinstance(geometry, dict) or geometry.get('type') not in ('Polygon', 'MultiPolygon'):
        raise ValueError('unsupported geometry')
    def check(item):
        if not isinstance(item, list) or not item:
            raise ValueError('invalid coordinates')
        for value in item:
            if isinstance(value, list):
                check(value)
            elif isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError('invalid coordinates')
    coordinates = geometry.get('coordinates')
    check(coordinates)
    return {'type': geometry['type'], 'coordinates': coordinates}


def clean_feature(raw, year, level, code):
    if not isinstance(raw, dict) or raw.get('type') != 'Feature' or not isinstance(raw.get('properties'), dict):
        raise ValueError('invalid feature')
    p = raw['properties']
    out = {field: p.get(field) for field in FIELDS}
    if out['year'] != year or out['level'] != level or out['provinceCode'] != code:
        raise ValueError('feature partition mismatch')
    for field in FIELDS:
        value = out[field]
        if field == 'year':
            continue
        if value is not None and (not isinstance(value, str) or len(value) > 256 or re.search(r'[\x00-\x1f\x7f/\\]', value)):
            raise ValueError('unsafe or invalid field: ' + field)
    if not out['featureId'] or not out['name']:
        raise ValueError('missing feature identity')
    return {'type': 'Feature', 'properties': out, 'geometry': clean_geometry(raw.get('geometry'))}


def island_module():
    """Load the server overlay validator without writing bytecode into server/."""
    sys.dont_write_bytecode = True
    path = ROOT / 'server' / 'island_overlay.py'
    spec = importlib.util.spec_from_file_location('ctamap_cloud_island_overlay', path)
    if spec is None or spec.loader is None:
        raise ValueError('无法加载 server/island_overlay.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def source_gpkg(year, r1_dir, r2_dir):
    """Resolve the untouched source GPKG used by overlay validation."""
    if 1995 <= year <= 1999 and r2_dir:
        candidate = Path(r2_dir) / f'T{year}_R2.gpkg'
        if candidate.is_file():
            return candidate.resolve(), 'R2'
    if not r1_dir:
        raise ValueError(f'--r1-dir is required to validate island overlay for {year}')
    candidate = Path(r1_dir) / f'T{year}.gpkg'
    if not candidate.is_file():
        raise ValueError(f'missing source GPKG for {year}: {candidate.name}')
    return candidate.resolve(), 'R1'


def prepare_overlays(years, overlay_dir=None, catalog=None, r1_dir=None, r2_dir=None):
    """Validate all applicable approved overlays before writing any output."""
    selected = set(years)
    mandatory = selected & MANDATORY_ISLAND_YEARS
    if not overlay_dir:
        if mandatory:
            raise ValueError(
                '2011–2026 年必须使用已审岛屿 overlay：请提供 --island-overlay、--catalog 和 --r1-dir'
            )
        return {}
    overlay_root = Path(overlay_dir)
    if not overlay_root.is_dir():
        raise ValueError('island overlay directory does not exist')
    overlay_root = overlay_root.resolve()
    manifests = {year: overlay_root / f'{year}.json' for year in selected if (overlay_root / f'{year}.json').is_file()}
    missing = sorted(mandatory - set(manifests))
    if missing:
        raise ValueError('缺少已审岛屿 overlay 清单：' + ', '.join(map(str, missing)))
    if not manifests:
        return {}
    if not catalog:
        raise ValueError('--catalog is required to validate island overlay')
    catalog_path = Path(catalog).resolve()
    if not catalog_path.is_file():
        raise ValueError('--catalog must point to the read-only catalog SQLite file')
    module = island_module()
    overlays = {}
    for year in sorted(manifests):
        source_path, version = source_gpkg(year, r1_dir, r2_dir)
        corrected_path = (overlay_root.parent / 'corrected' / f'T{year}_NLD.gpkg').resolve()
        if not corrected_path.is_file():
            raise ValueError(f'missing reviewed corrected GPKG for {year}')
        try:
            overlay = module.load_overlay(
                overlay_root, year, catalog_path, source_path, corrected_path, version
            )
            if overlay is None or overlay.year != year:
                raise ValueError('approved overlay manifest is missing')
            if module.resolve_download(overlay, year, source_path, version) != (corrected_path, version):
                raise ValueError('corrected GPKG resolution mismatch')
        except (ValueError, OSError) as exc:
            raise ValueError(f'岛屿 overlay {year} 校验失败：{exc}') from exc
        overlays[year] = overlay
    if mandatory - set(overlays):
        raise ValueError('missing mandatory island overlays')
    return overlays


def apply_overlay(module, overlay, year, level, code, features):
    """Apply reviewed prefecture/county geometry migration without changing properties."""
    if level not in ISLAND_LEVELS or code != ISLAND_PROVINCE:
        return features
    corrected = module.apply_features(overlay, year, level, code, features)
    if len(corrected) != len(features):
        raise ValueError('island overlay changed feature count')
    original_properties = {f['properties']['featureId']: f['properties'] for f in features}
    cleaned = []
    for feature in corrected:
        item = clean_feature(feature, year, level, code)
        if original_properties.get(item['properties']['featureId']) != item['properties']:
            raise ValueError('island overlay changed public feature properties')
        cleaned.append(item)
    return cleaned


def build(source, output, years, island_overlay=None, catalog=None, r1_dir=None, r2_dir=None):
    source = Path(source).resolve(strict=True)
    output = Path(output).resolve()
    if not any(output == root or root in output.parents for root in ALLOWED_OUTPUTS):
        raise ValueError('output must be inside runtime/cloud-public or runtime/cloud-release')
    if source == output or source in output.parents or output in source.parents:
        raise ValueError('source and output must be separate')
    years = sorted(set(years))
    if not years or any(not 1949 <= y <= 2026 for y in years):
        raise ValueError('years must be within 1949–2026')
    if output.exists() and any(output.iterdir()):
        raise ValueError('output directory must be empty')
    overlays = prepare_overlays(years, island_overlay, catalog, r1_dir, r2_dir)
    module = island_module() if overlays else None
    index = json.loads((source / 'index.json').read_text(encoding='utf-8'))
    entries = {e['year']: e for e in index['years']}
    if any(y not in entries for y in years):
        raise ValueError('missing year in source index')
    output.mkdir(parents=True, exist_ok=True)
    files = []
    def write(key, obj):
        data = encoded(obj)
        target = output / key
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        files.append({'key': key, 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()})
    for year in years:
        entry = entries[year]
        source_year = entry.get('sourceYear', year)
        if isinstance(source_year, bool) or not isinstance(source_year, int) or not 1949 <= source_year <= 2026:
            raise ValueError('invalid source year')
        overlay = overlays.get(year)
        applied_levels = set()
        catalog_data = {'year': year, 'sourceYear': source_year, 'inherited': bool(entry.get('inherited', False)), 'levels': {}}
        search = []
        province_features = []
        seen = set()
        for level in LEVELS:
            items = entry['levels'][level]
            catalog_data['levels'][level] = []
            used_codes = set()
            for item in sorted(items, key=lambda v: v['code']):
                code, digest = item['code'], item['sha256']
                if not isinstance(code, str) or not CODE.fullmatch(code) or code in used_codes or not isinstance(digest, str) or not HASH.fullmatch(digest):
                    raise ValueError('invalid shard metadata')
                used_codes.add(code)
                expected = f'shards/{year}/{level}/{code}.{digest}.geojson'
                if item.get('url') != expected:
                    raise ValueError('invalid shard path')
                path = (source / expected).resolve(strict=True)
                if source not in path.parents:
                    raise ValueError('shard escapes source')
                data = path.read_bytes()
                if len(data) != item['bytes'] or hashlib.sha256(data).hexdigest() != digest:
                    raise ValueError('source shard integrity mismatch')
                shard = json.loads(data)
                if shard.get('type') != 'FeatureCollection' or shard.get('year') != year or shard.get('level') != level or shard.get('provinceCode') != code:
                    raise ValueError('invalid shard identity')
                features = [clean_feature(f, year, level, code) for f in shard['features']]
                if overlay is not None and level in ISLAND_LEVELS and code == ISLAND_PROVINCE:
                    features = apply_overlay(module, overlay, year, level, code, features)
                    applied_levels.add(level)
                if len(features) != item['count']:
                    raise ValueError('feature count mismatch')
                for feature in features:
                    p = feature['properties']
                    if p['featureId'] in seen:
                        raise ValueError('duplicate featureId')
                    seen.add(p['featureId'])
                    search.append(dict(p))
                name = item.get('name')
                if not isinstance(name, str) or len(name) > 256 or re.search(r'[\x00-\x1f\x7f/\\]', name):
                    raise ValueError('unsafe catalogue name')
                catalog_data['levels'][level].append({'code': code, 'name': name, 'count': len(features), 'bbox': bbox(shard.get('bbox'))})
                if level == 'province':
                    province_features.extend(features)
                else:
                    write(f'packages/{year}/features/{level}/{code}.json', {'type': 'FeatureCollection', 'features': features})
            if not items:
                raise ValueError('empty level')
        if overlay is not None:
            if applied_levels != set(ISLAND_LEVELS):
                raise ValueError(f'island overlay not applied to both levels for {year}')
            catalog_data['revision'] = ISLAND_REVISION
        write(f'packages/{year}/features/province/all.json', {'type': 'FeatureCollection', 'features': province_features})
        write(f'packages/{year}/catalog.json', catalog_data)
        write(f'packages/{year}/search.json', {'results': search})
        print(f'{year}: {len(search)} features' + (f' [{ISLAND_REVISION}]' if overlay is not None else ''), flush=True)
    manifest = {'schemaVersion': 1, 'years': years, 'fileCount': len(files), 'totalBytes': sum(f['bytes'] for f in files), 'files': files}
    (output / 'manifest.json').write_bytes(encoded(manifest))
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, help='read-only national snapshot directory')
    parser.add_argument('--years', type=int, nargs='+', required=True, help='explicit years; list 1949 through 2026 for full build')
    parser.add_argument('--output', default=str(OUTPUT), help='empty output dir under runtime/cloud-public or runtime/cloud-release')
    parser.add_argument('--island-overlay', help='approved overlay directory containing YYYY.json manifests and receipts')
    parser.add_argument('--catalog', help='read-only catalog SQLite used to validate overlay manifests and geometry')
    parser.add_argument('--r1-dir', help='R1 GPKG directory used for overlay hash validation')
    parser.add_argument('--r2-dir', help='R2 GPKG directory used for 1995–1999 overlay hash validation')
    args = parser.parse_args()
    manifest = build(args.source, args.output, args.years, args.island_overlay, args.catalog, args.r1_dir, args.r2_dir)
    print(f"{manifest['fileCount']} data files, {manifest['totalBytes']} bytes; manifest excluded")


if __name__ == '__main__':
    main()
