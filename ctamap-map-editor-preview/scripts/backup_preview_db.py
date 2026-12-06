"""Create and verify a point-in-time backup of the local preview D1 database."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import sqlite3


def backup(state, output):
    folder = state / 'v3' / 'd1' / 'miniflare-D1DatabaseObject'
    sources = [p for p in folder.glob('*.sqlite') if p.stem != 'metadata']
    if len(sources) != 1:
        raise ValueError('Expected exactly one application database in this preview state')
    output.mkdir(exist_ok=True, parents=True)
    target = output / f"review-{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}.sqlite"
    target.touch(exist_ok=False)
    with closing(sqlite3.connect(sources[0].resolve().as_uri() + '?mode=ro', uri=True)) as current:
        with closing(sqlite3.connect(target)) as archive:
            current.backup(archive, pages=128)
    with closing(sqlite3.connect(target.resolve().as_uri() + '?mode=ro', uri=True)) as restored:
        if restored.execute('PRAGMA integrity_check').fetchone() != ('ok',):
            raise ValueError('Backup integrity check failed')
        if restored.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('Backup has broken references')
        counts = {table: restored.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                  for table in ('features', 'versions', 'proposals', 'proposal_events', 'geometries')}
        for digest, body in restored.execute('SELECT sha256, body FROM geometries'):
            if hashlib.sha256(body.encode('utf-8')).hexdigest() != digest:
                raise ValueError('Backup geometry does not match its digest')
    with target.open('rb') as stream:
        checksum = hashlib.file_digest(stream, 'sha256').hexdigest()
    print(target, checksum, counts, sep='\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('state', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    backup(args.state, args.output)
