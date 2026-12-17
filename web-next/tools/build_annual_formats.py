#!/usr/bin/env python3
"""Build the 1949–2026 public annual format archives, locally and sequentially.

Run from any directory: python -B tools/build_annual_formats.py
Sources are the indexed public-simplified downloads. Output and all temporary
files are kept on D:. Existing archives without a matching receipt are never
replaced. Interrupted staging files are deliberately retained.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RELEASE = ROOT / 'runtime' / 'cloud-release'
DOWNLOADS = RELEASE / 'downloads'
OUTPUT = RELEASE / 'annual-formats'
WORK = ROOT / 'runtime' / 'annual-formats-work'
YEARS = range(1949, 2027)
FORMATS = ('shp', 'kml', 'geojson')
RESERVE = 2 * 1024**3
HASH = re.compile(r'^[0-9a-f]{64}$')

# Set these before importing the converter or any native geospatial libraries.
os.environ['GDAL_NUM_THREADS'] = '1'
os.environ['OMP_NUM_THREADS'] = '1'
os.environ['OPENBLAS_NUM_THREADS'] = '1'
os.environ['MKL_NUM_THREADS'] = '1'


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def verify_zip(path):
    if not path.is_file() or not zipfile.is_zipfile(path):
        raise ValueError(f'invalid ZIP: {path}')
    with zipfile.ZipFile(path) as archive:
        if not archive.infolist() or not any(not x.is_dir() for x in archive.infolist()):
            raise ValueError(f'empty ZIP: {path}')
        bad = archive.testzip()
        if bad is not None:
            raise ValueError(f'ZIP CRC failure: {path}: {bad}')


def sources():
    index = json.loads((DOWNLOADS / 'index.json').read_text(encoding='utf-8'))
    files = index.get('files') if isinstance(index, dict) else None
    if not isinstance(files, list) or len(files) != len(YEARS):
        raise ValueError('download index must contain exactly 78 years')
    result = {}
    for item in files:
        if not isinstance(item, dict):
            raise ValueError('invalid download index entry')
        year = item.get('year')
        digest = item.get('sha256')
        size = item.get('bytes')
        if type(year) is not int or year not in YEARS or year in result:
            raise ValueError(f'invalid or duplicate year: {year}')
        if (item.get('version') != 'public-simplified' or
                item.get('url') != f'/api/download?year={year}' or
                not isinstance(digest, str) or not HASH.fullmatch(digest) or
                type(size) is not int or size <= 0):
            raise ValueError(f'invalid public download metadata: {year}')
        path = DOWNLOADS / f'T{year}.gpkg'
        if not path.is_file() or path.stat().st_size != size or sha256(path) != digest:
            raise ValueError(f'source size or SHA-256 mismatch: {path}')
        result[year] = (path, digest, size)
    if set(result) != set(YEARS):
        raise ValueError('download index has missing years')
    return result


def space_check(required):
    free = shutil.disk_usage(OUTPUT).free
    if free < RESERVE + required:
        raise OSError(f'insufficient D: free space: {free} bytes; need at least {RESERVE + required}')


class RetainedTemporaryDirectory:
    """TemporaryDirectory-compatible context that never removes its contents."""
    def __init__(self, suffix=None, prefix=None, dir=None, **kwargs):
        self.name = tempfile.mkdtemp(suffix=suffix, prefix=prefix, dir=dir)

    def __enter__(self):
        return self.name

    def __exit__(self, *args):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--formats', nargs='+', choices=FORMATS, default=list(FORMATS),
                        help='formats to build (default: all three)')
    parser.add_argument('--years', nargs='+', type=int, choices=YEARS,
                        help='specific years to build (default: all years)')
    parser.add_argument('--converter-sha256', help='require this exact converter SHA-256')
    parser.add_argument('--verify-shp', action='store_true',
                        help='compare each SHP ZIP and its small-parts attachments against the source')
    args = parser.parse_args()
    formats = tuple(fmt for fmt in FORMATS if fmt in args.formats)
    years = tuple(sorted(set(args.years))) if args.years else YEARS
    if ROOT.drive.upper() != 'D:':
        raise RuntimeError('project must be on D:')
    if not DOWNLOADS.is_dir():
        raise FileNotFoundError(DOWNLOADS)
    print('Checking all 78 public-simplified source hashes...', flush=True)
    source_map = sources()
    # Explicitly put the converter's tempfile operations on D: before import.
    OUTPUT.mkdir(parents=True, exist_ok=True)
    if OUTPUT.resolve().drive.upper() != 'D:':
        raise RuntimeError('output must resolve to D:')
    WORK.mkdir(parents=True, exist_ok=True)
    temp_root = WORK / 'staging'
    temp_root.mkdir(exist_ok=True)
    receipt_root = WORK / 'receipts'
    receipt_root.mkdir(exist_ok=True)
    if temp_root.resolve().drive.upper() != 'D:':
        raise RuntimeError('temporary directory must resolve to D:')
    os.environ.update(TEMP=str(temp_root), TMP=str(temp_root), TMPDIR=str(temp_root))
    tempfile.tempdir = str(temp_root)
    sys.path.insert(0, str(ROOT))
    original_module = ROOT / 'tools' / 'annual_formats.py'
    original_hash = sha256(original_module)
    if args.converter_sha256 and original_hash != args.converter_sha256:
        raise ValueError(f'converter SHA-256 mismatch: {original_hash}')
    snapshot_dir = Path(tempfile.mkdtemp(prefix='converter-', dir=temp_root))
    module_path = snapshot_dir / 'annual_formats.py'
    with original_module.open('rb') as source_file, module_path.open('xb') as snapshot:
        shutil.copyfileobj(source_file, snapshot)
    converter_hash = sha256(module_path)
    if converter_hash != original_hash or sha256(original_module) != original_hash:
        raise ValueError('converter changed while taking snapshot')
    spec = importlib.util.spec_from_file_location('tools.annual_formats_build_snapshot', module_path)
    if spec is None or spec.loader is None:
        raise ImportError('cannot load converter snapshot')
    converter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(converter)
    build_archive = getattr(converter, 'build_archive')
    if not callable(build_archive):
        raise TypeError('tools.annual_formats.build_archive is not callable')
    print(f'Converter snapshot SHA-256: {converter_hash}', flush=True)
    checker = None
    if args.verify_shp:
        spec = importlib.util.spec_from_file_location('annual_formats_qa', ROOT / 'qa' / 'check_annual_formats.py')
        if spec is None or spec.loader is None:
            raise ImportError('cannot load annual formats QA')
        checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checker)

    def verify_shp(path, source, year):
        if checker is not None:
            counts = checker.source_counts(source, year)
            expected = {level: checker.baseline(source, year, level) for level in checker.LEVELS}
            checker.check_zip(path, 'shp', expected, counts, year)
            print(f'PASS SHP year={year}', flush=True)

    built = skipped = 0
    for year in years:
        source, source_hash, source_size = source_map[year]
        year_dir = OUTPUT / str(year)
        year_dir.mkdir(exist_ok=True)
        receipt_dir = receipt_root / str(year)
        receipt_dir.mkdir(exist_ok=True)
        for fmt in formats:
            target = year_dir / f'{fmt}.zip'
            receipt = receipt_dir / f'{fmt}.receipt.json'
            expected = {'year': year, 'format': fmt, 'source_sha256': source_hash,
                        'converter_sha256': converter_hash}
            if target.exists() or receipt.exists():
                if not target.is_file() or not receipt.is_file():
                    raise FileExistsError(f'incomplete or untracked output, preserved: {target}')
                record = json.loads(receipt.read_text(encoding='utf-8'))
                if (not isinstance(record, dict) or
                        any(record.get(k) != v for k, v in expected.items()) or
                        record.get('zip_bytes') != target.stat().st_size or
                        record.get('zip_sha256') != sha256(target)):
                    raise FileExistsError(f'output receipt mismatch, preserved: {target}')
                verify_zip(target)
                if fmt == 'shp':
                    verify_shp(target, source, year)
                skipped += 1
                print(f'skip {year} {fmt}', flush=True)
                continue
            # Covers expansion, intermediate data and output; keep a fixed reserve.
            space_check(max(512 * 1024**2, source_size * 20))
            if sha256(source) != source_hash:
                raise ValueError(f'source changed before conversion: {source}')
            stage = Path(tempfile.mkdtemp(prefix=f'{year}-{fmt}-', dir=temp_root))
            temporary_zip = stage / f'{fmt}.zip'
            print(f'build {year} {fmt}', flush=True)
            original_tempdir = tempfile.TemporaryDirectory
            try:
                tempfile.TemporaryDirectory = RetainedTemporaryDirectory
                build_archive(source, year, fmt, temporary_zip)
            finally:
                tempfile.TemporaryDirectory = original_tempdir
            if sha256(source) != source_hash:
                raise ValueError(f'source changed during conversion: {source}')
            if sha256(module_path) != converter_hash:
                raise ValueError('converter changed during build')
            verify_zip(temporary_zip)
            if fmt == 'shp':
                verify_shp(temporary_zip, source, year)
                if sha256(source) != source_hash:
                    raise ValueError(f'source changed during verification: {source}')
            record = dict(expected, zip_bytes=temporary_zip.stat().st_size,
                          zip_sha256=sha256(temporary_zip))
            # Windows rename is atomic on this volume and refuses an existing target.
            temporary_zip.rename(target)
            with receipt.open('x', encoding='utf-8') as out:
                json.dump(record, out, ensure_ascii=False, sort_keys=True)
                out.write('\n')
            built += 1
    print(f'Complete: {built} built, {skipped} verified and skipped, total {built + skipped}.', flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(f'ERROR: {exc}', file=sys.stderr, flush=True)
        sys.exit(1)
