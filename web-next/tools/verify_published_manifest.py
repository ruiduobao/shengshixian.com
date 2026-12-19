#!/usr/bin/env python3
"""Check the published-layer manifest against a saved Zenodo API record.

Usage: python -I tools/verify_published_manifest.py --record /path/to/record.json
To refresh metadata only: pass --live (no data files are downloaded).
"""
import argparse
import json
import re
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / 'src' / 'published' / 'published-zenodo-22179207.json'
API = 'https://zenodo.org/api/records/22179207'


def verify(manifest, record):
    errors = []
    if record.get('id') != 22179207 or record.get('doi') != '10.5281/zenodo.22179207':
        errors.append('record identity mismatch')
    if record.get('metadata', {}).get('license', {}).get('id') != 'cc-by-4.0':
        errors.append('record license metadata mismatch')
    if manifest.get('record_id') != 22179207 or manifest.get('doi') != 'https://doi.org/10.5281/zenodo.22179207':
        errors.append('manifest identity mismatch')
    files = {f.get('key'): f for f in record.get('files', [])}
    layers = manifest.get('layers', [])
    expected = {(year, level) for year in range(2000, 2027) for level in ('province', 'prefecture', 'county')}
    actual = [(row.get('year'), row.get('level')) for row in layers]
    if len(actual) != 81 or set(actual) != expected:
        errors.append('year/level coverage is not exactly 27 x 3')
    for row in layers:
        name, year, level = row.get('filename', ''), row.get('year'), row.get('level')
        if name != f'T{year}_{level}.gpkg' or row.get('format') != 'gpkg':
            errors.append(f'filename/format mismatch for {year}/{level}')
        source = files.get(name)
        if not source:
            errors.append(f'absent from record: {name}')
            continue
        url = row.get('url', '')
        parsed = urlparse(url)
        if (url != source.get('links', {}).get('self') or parsed.scheme != 'https'
                or parsed.netloc != 'zenodo.org' or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            errors.append(f'official URL mismatch: {name}')
        if row.get('bytes') != source.get('size') or source.get('checksum') != 'md5:' + str(row.get('record_md5')):
            errors.append(f'size/MD5 metadata mismatch: {name}')
        if not re.fullmatch(r'[0-9a-f]{32}', str(row.get('record_md5', ''))):
            errors.append(f'invalid MD5 metadata: {name}')
    return errors


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--record', type=Path, help='saved Zenodo record JSON')
    group.add_argument('--live', action='store_true', help='retrieve current record metadata only')
    args = parser.parse_args()
    manifest = json.loads(MANIFEST.read_text(encoding='utf-8'))
    if args.live:
        req = urllib.request.Request(API, headers={'Accept': 'application/json', 'User-Agent': 'CTAmap-published-index-verifier/1'})
        with urllib.request.urlopen(req, timeout=30) as response:
            record = json.load(response)
    else:
        record = json.loads(args.record.read_text(encoding='utf-8'))
    errors = verify(manifest, record)
    if errors:
        for error in errors:
            print('FAIL:', error, file=sys.stderr)
        return 1
    print('PASS: 81 unique year/layer GPKG entries match fixed record URLs, sizes and MD5 metadata')
    print('This checks metadata; it does not re-hash file bodies or verify third-party rights.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
