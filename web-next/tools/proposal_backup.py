"""Local SQLite snapshots. All paths must be provided explicitly.

Reports contain schema table names, row counts, and a file hash, never row data.
Snapshots contain the entire database; they are not a data-redaction mechanism.
"""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys


def _path(value):
    return Path(os.path.abspath(os.fspath(value)))


def _readonly(path, immutable=False):
    uri = path.as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")
    return sqlite3.connect(uri, uri=True)


def _sidecars(path):
    return [Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")]


def _standalone(path):
    if any(p.exists() for p in _sidecars(path)):
        raise ValueError("Standalone database required: SQLite sidecar exists")


def _hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _new_file(path):
    # Exclusive creation also rejects an existing source, symlink, or hard link.
    if any(p.exists() for p in _sidecars(path)):
        raise FileExistsError("Destination has SQLite sidecar files")
    return path.open("xb")


def inspect_snapshot(snapshot, expected_sha256=None):
    """Check a standalone snapshot without modifying it; return its metadata."""
    path = _path(snapshot)
    _standalone(path)
    before = _hash(path)
    if expected_sha256 is not None and before.lower() != expected_sha256.lower():
        raise ValueError("SHA-256 mismatch")
    with closing(_readonly(path, immutable=True)) as db:
        checks = [row[0] for row in db.execute("PRAGMA integrity_check")]
        if checks != ["ok"]:
            raise ValueError("SQLite integrity check failed")
        names = [row[0] for row in db.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        counts = {}
        for name in names:
            quoted = '"' + name.replace('"', '""') + '"'
            counts[name] = db.execute("SELECT count(*) FROM " + quoted).fetchone()[0]
    _standalone(path)
    if _hash(path) != before:
        raise ValueError("Snapshot changed during verification")
    return {"sha256": before, "size_bytes": path.stat().st_size, "row_counts": counts}


def create_snapshot(source, destination):
    """Use SQLite's online backup API to produce a consistent standalone file."""
    source, destination = _path(source), _path(destination)
    if source == destination:
        raise ValueError("Source and destination must differ")
    # Opening source first ensures a missing source is never silently created.
    with closing(_readonly(source)) as src:
        with _new_file(destination):
            pass
        try:
            with closing(sqlite3.connect(str(destination))) as dst:
                src.backup(dst)
                # A copied WAL-mode header must not leave the artifact WAL-dependent.
                dst.execute("PRAGMA journal_mode=DELETE").fetchone()
            return inspect_snapshot(destination)
        except BaseException:
            destination.unlink(missing_ok=True)
            raise


def restore_snapshot(snapshot, destination, expected_sha256):
    """Restore a verified snapshot to a new file, never replacing an existing file."""
    snapshot, destination = _path(snapshot), _path(destination)
    if snapshot == destination:
        raise ValueError("Snapshot and destination must differ")
    if not expected_sha256:
        raise ValueError("Expected SHA-256 is required for restoration")
    inspect_snapshot(snapshot, expected_sha256)
    with _new_file(destination) as out:
        try:
            with snapshot.open("rb") as src:
                shutil.copyfileobj(src, out, length=1024 * 1024)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            destination.unlink(missing_ok=True)
            raise
    try:
        return inspect_snapshot(destination, expected_sha256)
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description="Local SQLite snapshot and read-only verification")
    commands = parser.add_subparsers(dest="command", required=True)
    backup = commands.add_parser("backup", help="Create a consistent snapshot at a new path")
    backup.add_argument("source")
    backup.add_argument("destination")
    verify = commands.add_parser("verify", help="Read-only verification of a standalone snapshot")
    verify.add_argument("snapshot")
    verify.add_argument("--sha256", help="Expected SHA-256 from an earlier report")
    restore = commands.add_parser("restore", help="Restore to a new path")
    restore.add_argument("snapshot")
    restore.add_argument("destination")
    restore.add_argument("--sha256", required=True, help="Expected SHA-256 from an earlier report")
    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            result = create_snapshot(args.source, args.destination)
        elif args.command == "verify":
            result = inspect_snapshot(args.snapshot, args.sha256)
        else:
            result = restore_snapshot(args.snapshot, args.destination, args.sha256)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print("Error: " + str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
