#!/usr/bin/env python3
"""Offline, read-only R2 release inventory. Never uploads or reads credentials.

Run: python -B cloud/check_release.py [--root runtime/cloud-release] [--list]
Only fixed public keys and keys independently reconstructed from public catalogs
are considered. Exits nonzero on missing, inconsistent or unsafe inputs.
The JSON report is written to stdout; no release files are created or modified.
"""
import argparse
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
YEARS = tuple(range(1949, 2027))
FORMATS = ('geojson', 'kml', 'shp')
HASH = re.compile(r'^[0-9a-f]{64}$')
CODE = re.compile(r'^[0-9]{6}$')


def safe_file(root, key):
    parts = key.split('/')
    if any(not p or p in ('.', '..') or '\\' in p for p in parts):
        raise ValueError('unsafe object key')
    path = root
    for part in parts:
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode) or (hasattr(os.path, 'isjunction') and os.path.isjunction(path)):
            raise ValueError('link or junction in object path: ' + key)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('not a regular file: ' + key)
    return path


def digest(path):
    h = hashlib.sha256()
    size = 0
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            size += len(chunk)
            h.update(chunk)
    return size, h.hexdigest()


def read_json(root, key):
    path = safe_file(root, key)
    if path is None:
        raise ValueError('missing required index: ' + key)
    with path.open('r', encoding='utf-8') as stream:
        return json.load(stream)


def inspect(root, include_list=False):
    root = Path(root).absolute()
    if root.is_symlink() or (hasattr(os.path, 'isjunction') and os.path.isjunction(root)) or not root.is_dir():
        raise ValueError('release root must be a regular directory')
    manifest = read_json(root, 'manifest.json')
    if not isinstance(manifest, dict) or manifest.get('schemaVersion') != 1 or manifest.get('years') != list(YEARS):
        raise ValueError('public manifest must contain all 78 years in order')
    entries = manifest.get('files')
    if not isinstance(entries, list) or manifest.get('fileCount') != len(entries):
        raise ValueError('invalid public manifest file count')
    indexed = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError('invalid public manifest entry')
        key, size, sha = entry.get('key'), entry.get('bytes'), entry.get('sha256')
        if not isinstance(key, str) or key in indexed or type(size) is not int or size <= 0 or not isinstance(sha, str) or not HASH.fullmatch(sha):
            raise ValueError('invalid or duplicate public manifest entry')
        indexed[key] = (size, sha)
    if manifest.get('totalBytes') != sum(x[0] for x in indexed.values()):
        raise ValueError('public manifest total mismatch')
    expected = set()
    for year in YEARS:
        prefix = f'packages/{year}'
        expected.update((f'{prefix}/catalog.json', f'{prefix}/search.json', f'{prefix}/features/province/all.json'))
        catalog = read_json(root, f'{prefix}/catalog.json')
        levels = catalog.get('levels') if isinstance(catalog, dict) else None
        if not isinstance(catalog, dict) or catalog.get('year') != year or not isinstance(levels, dict) or set(levels) != {'province', 'prefecture', 'county'}:
            raise ValueError(f'invalid catalog: {year}')
        for level in ('province', 'prefecture', 'county'):
            items = levels[level]
            if not isinstance(items, list) or not items:
                raise ValueError(f'empty catalog level: {year}/{level}')
            seen = set()
            for item in items:
                code = item.get('code') if isinstance(item, dict) else None
                if not isinstance(code, str) or not CODE.fullmatch(code) or code in seen:
                    raise ValueError(f'invalid catalog code: {year}/{level}')
                seen.add(code)
                if level != 'province':
                    expected.add(f'{prefix}/features/{level}/{code}.json')
    if set(indexed) != expected:
        raise ValueError('public manifest keys do not match catalog-derived whitelist')
    downloads = read_json(root, 'downloads/index.json')
    files = downloads.get('files') if isinstance(downloads, dict) else None
    if not isinstance(files, list) or len(files) != len(YEARS):
        raise ValueError('download index must contain 78 years')
    download_index = {}
    for item in files:
        if not isinstance(item, dict):
            raise ValueError('invalid download index entry')
        year, size, sha = item.get('year'), item.get('bytes'), item.get('sha256')
        if (type(year) is not int or year not in YEARS or year in download_index or type(size) is not int or size <= 0
                or not isinstance(sha, str) or not HASH.fullmatch(sha) or item.get('version') != 'public-simplified'
                or item.get('url') != f'/api/download?year={year}'):
            raise ValueError('invalid public download entry')
        download_index[year] = (size, sha)
    if set(download_index) != set(YEARS):
        raise ValueError('missing download years')
    keys = {'manifest.json', 'downloads/index.json', 'annual-formats/sizes.json'} | expected
    keys.update(f'downloads/T{year}.gpkg' for year in YEARS)
    keys.update(f'annual-formats/{year}/{fmt}.zip' for year in YEARS for fmt in FORMATS)
    results, issues, actual_sizes = [], [], {}
    for key in sorted(keys):
        path = safe_file(root, key)
        if path is None:
            issues.append({'key': key, 'error': 'missing'})
            continue
        size, sha = digest(path)
        if size <= 0:
            issues.append({'key': key, 'error': 'empty'})
        reference = indexed.get(key)
        match = re.fullmatch(r'downloads/T([0-9]{4})\.gpkg', key)
        if match:
            reference = download_index[int(match.group(1))]
        if reference and (size, sha) != reference:
            issues.append({'key': key, 'error': 'size or SHA-256 mismatch'})
        actual_sizes[key] = size
        results.append({'key': key, 'bytes': size, 'sha256': sha})
    if 'annual-formats/sizes.json' in actual_sizes:
        sizes = read_json(root, 'annual-formats/sizes.json')
        if not isinstance(sizes, dict) or set(sizes) != {str(y) for y in YEARS}:
            issues.append({'key': 'annual-formats/sizes.json', 'error': 'invalid years'})
        else:
            for year in YEARS:
                row = sizes[str(year)]
                if not isinstance(row, dict) or set(row) != set(FORMATS) or any(type(row.get(fmt)) is not int or row[fmt] != actual_sizes.get(f'annual-formats/{year}/{fmt}.zip') for fmt in FORMATS):
                    issues.append({'key': 'annual-formats/sizes.json', 'error': f'size mismatch: {year}'})
    report = {'schemaVersion': 1, 'ready': not issues, 'expectedObjects': len(keys), 'presentObjects': len(results),
              'publicPackageObjects': len(expected), 'annualGpkg': len(YEARS), 'annualArchives': len(YEARS) * len(FORMATS),
              'bytesPresent': sum(item['bytes'] for item in results), 'issues': issues}
    if include_list:
        report['objects'] = results
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', default=str(ROOT / 'runtime' / 'cloud-release'))
    parser.add_argument('--list', action='store_true', help='include sorted object keys, sizes and SHA-256 hashes')
    args = parser.parse_args()
    try:
        report = inspect(args.root, args.list)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({'ready': False, 'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    return 0 if report['ready'] else 1


if __name__ == '__main__':
    sys.exit(main())
