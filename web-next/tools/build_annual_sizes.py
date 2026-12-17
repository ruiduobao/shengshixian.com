#!/usr/bin/env python3
"""Build the public size index after verifying all annual ZIP receipts."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ARCHIVES = ROOT / 'runtime' / 'cloud-release' / 'annual-formats'
RECEIPTS = ROOT / 'runtime' / 'annual-formats-work' / 'receipts'
FORMATS = ('kml', 'shp', 'geojson')


def build_index(archives, receipts):
    result = {}
    for year in range(1949, 2027):
        sizes = {}
        for fmt in FORMATS:
            path = archives / str(year) / f'{fmt}.zip'
            receipt = json.loads((receipts / str(year) / f'{fmt}.receipt.json').read_text(encoding='utf-8'))
            digest = hashlib.sha256()
            count = 0
            with path.open('rb') as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b''):
                    count += len(chunk)
                    digest.update(chunk)
            if (not isinstance(receipt, dict) or receipt.get('year') != year
                    or receipt.get('format') != fmt or type(receipt.get('zip_bytes')) is not int
                    or receipt['zip_bytes'] != count or count <= 0
                    or receipt.get('zip_sha256') != digest.hexdigest()):
                raise ValueError(f'ZIP receipt mismatch: {path}')
            sizes[fmt] = count
        result[str(year)] = sizes
    return result


def main():
    index = build_index(ARCHIVES, RECEIPTS)
    output = ARCHIVES / 'sizes.json'
    content = json.dumps(index, ensure_ascii=False, separators=(',', ':')) + '\n'
    try:
        with output.open('x', encoding='utf-8', newline='\n') as target:
            target.write(content)
    except FileExistsError:
        if output.read_bytes() != content.encode('utf-8'):
            raise FileExistsError(f'Existing index differs, preserved: {output}')
    print('Verified 78 years and 234 ZIP receipts; wrote annual-formats/sizes.json')


if __name__ == '__main__':
    main()
