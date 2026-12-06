"""Build and verify an offline CTAmap ZIP from a frozen, exact file list."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import sys
import tempfile
import zipfile


ROOT = Path(__file__).resolve().parent.parent
MANIFEST_NAME = "RELEASE_MANIFEST.json"
MANIFEST_SCHEMA = "ctamap-release-v1"
BLOCK_SIZE = 4 * 1024 * 1024
EDITIONS = ("research", "code", "candidate")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.-]{0,63}\Z")
LOCAL_PATH = re.compile(
    r"(?<![\w/:])(?:[a-z]:[\\/]+[^\s\"'<>|]|"
    r"\\{2,4}[a-z0-9_.$-]+[\\/]+[a-z0-9_.-]|file:(?://|\\)|"
    r"/(?:[a-z]|home|Users|mnt|Volumes|media|root|private|workspace|tmp|data|var|opt|srv|etc)/[^\s\"'<>|])",
    re.IGNORECASE,
)
SECRET = re.compile(
    r"\{\{\s*SECRET_[^}\r\n]+\}\}|-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----|"
    r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|AKIA[A-Z0-9]{16})\b"
)
RIGHTS = re.compile(
    r"版权|著作权|许可协议|授权|研究用途|限定研究|限于研究|仅供研究|分发|转授|禁止转载|"
    r"商用|copyright|all rights reserved|redistribut|licen[cs][eéi]|"
    r"research[_ -]only|restricted[_ -]research|non[- ]commercial|"
    r"source_ready|production_assembly_authorized|cc[- ](?:by|zero)",
    re.IGNORECASE,
)
RIGHTS_FIELD = re.compile(r"licen[cs]|copyright|rights|授权|版权|许可|source_ready|production_assembly_authorized", re.IGNORECASE)
EXCLUDED_PARTS = {
    ".git", ".svn", ".hg", ".env", ".venv", "__pycache__", ".pytest_cache",
    "node_modules", "build", "dist", "cache", "credentials", "secrets",
}
PORTABLE_QA = "qa/identity_check.py"
EXCLUDED_SUFFIXES = {".7z", ".zip", ".rar", ".tar", ".gz", ".pyc", ".pyo", ".pem", ".key", ".p12", ".pfx"}
WINDOWS_DEVICES = {"CON", "NUL", "PRN", "AUX", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def member_name(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("file names must be strings")
    path = PurePosixPath(value)
    if (not path.parts or path.is_absolute() or str(path) != value
            or any(part == ".." or part.endswith((".", " ")) for part in path.parts)
            or re.search(r'[\\:\x00-\x1f<>"|?*]', value)):
        raise ValueError("use normalized, portable project-relative file names")
    if any(
        part.casefold() in EXCLUDED_PARTS or part.casefold().startswith(".env.")
        or part.split(".", 1)[0].upper() in WINDOWS_DEVICES
        for part in path.parts
    ) or path.suffix.casefold() in EXCLUDED_SUFFIXES or value.casefold() == MANIFEST_NAME.casefold():
        raise ValueError(f"excluded member: {value}")
    if any(part.casefold() == "qa" for part in path.parts) and value != PORTABLE_QA:
        raise ValueError(f"excluded QA artifact: {value}")
    return value


def source_file(name: str) -> Path:
    member_name(name)
    path = ROOT / name
    resolved = path.resolve(strict=True)
    if resolved != path or not resolved.is_file():
        raise ValueError(f"expected a regular file without linked directories: {name}")
    return path


def sha256_stream(stream, copy_to=None) -> tuple[int, str]:
    size = 0
    digest = hashlib.sha256()
    while block := stream.read(BLOCK_SIZE):
        size += len(block)
        digest.update(block)
        if copy_to is not None:
            copy_to.write(block)
    return size, digest.hexdigest()


def file_digest(path: Path) -> tuple[int, str]:
    with path.open("rb") as stream:
        return sha256_stream(stream)


def json_bytes(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def validate_manifest(manifest: dict) -> None:
    if not isinstance(manifest, dict) or set(manifest) != {"schema", "version", "edition", "database", "files"}:
        raise ValueError("invalid manifest fields")
    if manifest["schema"] != MANIFEST_SCHEMA or manifest["edition"] not in EDITIONS:
        raise ValueError("unknown manifest schema or edition")
    version = manifest["version"]
    if not isinstance(version, str) or not VERSION.fullmatch(version) or version.endswith("."):
        raise ValueError("invalid version")
    files = manifest["files"]
    if not isinstance(files, list) or not files:
        raise ValueError("empty file whitelist")
    names = set()
    for entry in files:
        if not isinstance(entry, dict) or set(entry) != {"path", "bytes", "sha256"}:
            raise ValueError("invalid whitelist entry")
        name = member_name(entry["path"])
        if name.casefold() in names:
            raise ValueError(f"duplicate member: {name}")
        names.add(name.casefold())
        if type(entry["bytes"]) is not int or entry["bytes"] < 0:
            raise ValueError(f"invalid byte count: {name}")
        if not isinstance(entry["sha256"], str) or not SHA256.fullmatch(entry["sha256"]):
            raise ValueError(f"invalid SHA-256: {name}")
    if "readme.md" not in names:
        raise ValueError("the bundle requires a root README.md")
    database = manifest["database"]
    if manifest["edition"] == "code":
        if database is not None:
            raise ValueError("a code edition cannot name a database")
    elif not isinstance(database, str) or database not in {entry["path"] for entry in files}:
        raise ValueError("the named database must appear in the exact whitelist")
    database_suffixes = {".sqlite", ".sqlite3", ".db", ".gpkg"}
    for entry in files:
        name = entry["path"]
        if name != database and (PurePosixPath(name).suffix.casefold() in database_suffixes
                                 or name.casefold().endswith(("-wal", "-shm", "-journal"))):
            raise ValueError(f"unlisted database or SQLite sidecar: {name}")


def assert_standalone_database(database: Path) -> None:
    for suffix in ("-wal", "-journal"):
        sidecar = database.with_name(database.name + suffix)
        if sidecar.is_file() and sidecar.stat().st_size:
            raise ValueError("database still has a nonempty journal or WAL; close writers and checkpoint it")


def freeze(args) -> dict:
    paths = list(args.file)
    if args.database is not None:
        paths.append(args.database)
        assert_standalone_database(source_file(args.database))
    files = []
    for name in sorted(paths):
        size, digest = file_digest(source_file(name))
        files.append({"path": name, "bytes": size, "sha256": digest})
    manifest = {
        "schema": MANIFEST_SCHEMA, "version": args.version, "edition": args.edition,
        "database": args.database, "files": files,
    }
    validate_manifest(manifest)
    with args.output.open("xb") as stream:
        stream.write(json_bytes(manifest))
    return {"manifest": args.output.name, "files": len(files)}


def identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def report_name(value: str) -> str:
    return "[redacted]" if LOCAL_PATH.search(value) or SECRET.search(value) else value


def audit_text(value: str, findings: Counter, rights_field: bool = False) -> None:
    # Counts are per value, so repeated paths in a single JSON cell count once.
    if LOCAL_PATH.search(value):
        findings["local_path_values"] += 1
    if SECRET.search(value):
        findings["credential_or_placeholder_values"] += 1
    if rights_field or RIGHTS.search(value):
        findings["rights_reference_values"] += 1


def external_value(value: object) -> str | None:
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, bytes):
        # The expressions find cleartext signatures in otherwise opaque BLOBs.
        return value.decode("utf-8", errors="replace")
    return None


def audit_native_attributes(conn, values: dict) -> dict:
    # As with the main CTAmap CLI, support invocation with Python's -I flag.
    source_dir = str(Path(__file__).resolve().parent)
    if source_dir not in sys.path:
        sys.path.insert(0, source_dir)
    from store import _decode_vector

    columns = {}
    year_columns = set()
    for layer_id, name in conn.execute(
        "SELECT layer_id, name FROM layer_column WHERE is_geometry=0 AND pk=0 ORDER BY layer_id, ordinal"
    ):
        if name == "year":
            year_columns.add(layer_id)
        else:
            columns.setdefault(layer_id, []).append((name, bool(RIGHTS_FIELD.search(name))))
    findings = {}
    features_with_paths = 0
    for layer_id, vector, year_value_id in conn.execute(
        "SELECT f.layer_id, v.cell_ids, f.year_value_id FROM feature AS f "
        "JOIN attribute_vector AS v USING (vector_id)"
    ):
        decoded = _decode_vector(vector, values)
        cells = zip(columns.get(layer_id, []), decoded, strict=True)
        feature_has_paths = False
        for (name, is_rights_field), (counts, has_value) in cells:
            if counts or (is_rights_field and has_value):
                target = findings.setdefault(report_name(name), Counter())
                target.update(counts)
                if is_rights_field and has_value and not counts.get("rights_reference_values"):
                    target["rights_reference_values"] += 1
            feature_has_paths |= bool(counts.get("local_path_values"))
        if layer_id in year_columns:
            counts, _ = values[year_value_id]
            if counts:
                findings.setdefault("year", Counter()).update(counts)
                feature_has_paths |= bool(counts.get("local_path_values"))
        features_with_paths += feature_has_paths
    return {"findings_by_native_column": {name: dict(counts) for name, counts in findings.items()},
            "features_with_local_paths": features_with_paths}


def audit_database(database: Path) -> dict:
    assert_standalone_database(database)
    database_size, database_sha = file_digest(database)
    totals = Counter()
    table_reports = []
    native_values = {}
    native_findings = None
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        application_id = conn.execute("PRAGMA application_id").fetchone()[0]
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        conn.text_factory = lambda value: value.decode("utf-8", errors="replace")
        check = [row[0] for row in conn.execute("PRAGMA quick_check")]
        if check != ["ok"]:
            raise ValueError(f"SQLite quick_check failed with {len(check)} diagnostic rows")
        schemas = list(conn.execute("SELECT name, sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name"))
        schema_findings = {}
        for name, statement in schemas:
            counts = Counter()
            audit_text(statement, counts)
            if counts:
                schema_findings[report_name(name)] = dict(counts)
                totals.update(counts)
        # Ignore only the contents of R-tree index nodes, which duplicate numeric spatial indexing data.
        rtrees = {name for name, sql in schemas if re.search(r"\bUSING\s+rtree(?:_i32)?\s*\(", sql, re.IGNORECASE)}
        index_tables = {f"{name}_{suffix}" for name in rtrees for suffix in ("node", "rowid", "parent")}
        tables = conn.execute("SELECT name FROM pragma_table_list WHERE schema='main' AND type IN ('table','shadow') ORDER BY name")
        for (table,) in tables:
            if table in index_tables:
                continue
            fields = list(conn.execute(f"PRAGMA table_xinfo({identifier(table)})"))
            columns = [name for _, name, _, _, _, _, hidden in fields if hidden != 1]
            rights_columns = {name: bool(RIGHTS_FIELD.search(name)) for name in columns}
            counts_by_column = {name: Counter() for name in columns}
            selectors = []
            for name in columns:
                column = identifier(name)
                # Typed geometry can be large. Scan any TEXT in that column, even if a BLOB was expected.
                if name.casefold() in {"geom", "geometry", "geom_wkb", "wkb", "geom_blob", "geometry_wkb"}:
                    column = f"CASE WHEN typeof({column}) = 'blob' THEN length({column}) ELSE {column} END"
                selectors.append(column)
            native_column = table == "attribute_value" and columns == ["value_id", "value"]
            rows = 0
            for row in conn.execute(f"SELECT {', '.join(selectors)} FROM {identifier(table)}"):
                rows += 1
                for name, value in zip(columns, row):
                    text = external_value(value)
                    if native_column and name == "value":
                        counts = Counter()
                        if text is not None:
                            audit_text(text, counts)
                        native_values[row[0]] = (counts, text is not None or (value is not None and not isinstance(value, str)))
                        counts_by_column[name].update(counts)
                    elif text is not None:
                        audit_text(text, counts_by_column[name], rights_columns[name])
                    elif value is not None and rights_columns[name]:
                        counts_by_column[name]["rights_reference_values"] += 1
            for counts in counts_by_column.values():
                totals.update(counts)
            table_reports.append({"table": report_name(table), "rows": rows, "columns": len(columns),
                                  "findings": {report_name(name): dict(counts)
                                               for name, counts in counts_by_column.items() if counts}})
        observed_tables = {entry["table"] for entry in table_reports}
        if native_values and {"attribute_vector", "feature", "layer_column"} <= observed_tables:
            native_findings = audit_native_attributes(conn, native_values)
    return {
        "database": database.name, "bytes": database_size, "sha256": database_sha,
        "application_id": application_id, "user_version": user_version,
        "quick_check": "ok", "native_attributes": native_findings,
        "counts": {name: totals[name] for name in (
            "local_path_values", "credential_or_placeholder_values", "rights_reference_values")},
        "tables": table_reports, "schema_findings": schema_findings,
        "skipped_spatial_index_tables": sorted(report_name(name) for name in index_tables),
        "screening_scope": "Schema SQL and logical row values; cleartext in nongeometry BLOBs only. Geometry BLOBs, opaque encodings and SQLite freed pages are not scanned.",
    }


def check_member_content(path: Path, name: str) -> None:
    # The release contains source and documentation, so their complete text fits in memory.
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError:
        # Binary content in the whitelist still gets SHA-256 checked as exact bytes.
        return
    if LOCAL_PATH.search(text):
        raise ValueError(f"possible local path in release text: {name}")
    if SECRET.search(text):
        raise ValueError(f"possible credential or secret placeholder in release text: {name}")


def zip_member(name: str) -> zipfile.ZipInfo:
    # Stable metadata omits source-machine paths and preserves ordinary file permissions.
    info = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    if hasattr(info, "compress_level"):
        info.compress_level = 3
    else:
        info._compresslevel = 3  # Python 3.12 and earlier have no public per-member setting.
    info.external_attr = 0o100644 << 16
    info.create_system = 3
    return info


def check_digest(actual: tuple[int, str], entry: dict, stage: str) -> None:
    if actual != (entry["bytes"], entry["sha256"]):
        raise ValueError(f"{stage} changed bytes or SHA-256: {entry['path']}")


def sidecar_path(archive: Path) -> Path:
    return archive.with_suffix(".SHA256SUMS.txt")


def verify_archive(archive: Path, checksum: Path, expected_manifest: bytes | None = None) -> dict:
    line = checksum.read_text(encoding="utf-8").removesuffix("\n")
    match = re.fullmatch(r"([0-9a-f]{64})  ([^\r\n]+)", line)
    if not match or match[2] != archive.name:
        raise ValueError("invalid checksum file or archive name")
    archive_size, archive_sha = file_digest(archive)
    if archive_sha != match[1]:
        raise ValueError("archive SHA-256 does not match the checksum file")
    with zipfile.ZipFile(archive) as bundle:
        embedded = bundle.read(MANIFEST_NAME)
        if expected_manifest is not None and embedded != expected_manifest:
            raise ValueError("archive manifest differs from the frozen whitelist")
        manifest = json.loads(embedded)
        validate_manifest(manifest)
        expected_names = {MANIFEST_NAME, *(entry["path"] for entry in manifest["files"])}
        actual_names = bundle.namelist()
        if set(actual_names) != expected_names or len(actual_names) != len(expected_names):
            raise ValueError("ZIP member list differs from the frozen whitelist")
        for entry in manifest["files"]:
            with bundle.open(entry["path"]) as stream:
                check_digest(sha256_stream(stream), entry, "archive")
    return {"archive": archive.name, "bytes": archive_size, "sha256": archive_sha,
            "edition": manifest["edition"], "version": manifest["version"], "verified_files": len(manifest["files"])}


def build(args) -> dict:
    manifest_bytes = args.manifest.read_bytes()
    manifest = json.loads(manifest_bytes)
    validate_manifest(manifest)
    database_name = manifest["database"]
    if database_name is not None:
        database = source_file(database_name)
        assert_standalone_database(database)
        audit = (json.loads(args.database_audit.read_bytes())
                 if args.database_audit else audit_database(database))
        frozen = next(entry for entry in manifest["files"] if entry["path"] == database_name)
        if (audit["bytes"], audit["sha256"], audit["quick_check"]) != (frozen["bytes"], frozen["sha256"], "ok"):
            raise ValueError("database audit does not match the frozen database")
        findings = audit["counts"]
        if findings["credential_or_placeholder_values"]:
            raise ValueError("database contains possible credentials or secret placeholders")
        if manifest["edition"] == "candidate" and findings["local_path_values"]:
            raise ValueError("database contains possible local paths; the complete database is eligible for the local research edition")
    sources = [(source_file(entry["path"]), entry) for entry in manifest["files"]]
    for source, entry in sources:
        if entry["path"] != database_name:
            check_member_content(source, entry["path"])
    archive_name = f"CTAmap-{manifest['version']}-{manifest['edition']}.zip"
    archive = ROOT / "dist" / archive_name
    checksum = sidecar_path(archive)
    if archive.exists() or checksum.exists():
        raise ValueError("release already exists; use a fresh version for a changed release")
    archive.parent.mkdir(exist_ok=True)
    # A temporary directory on the same volume keeps partial output out of final release names.
    with tempfile.TemporaryDirectory(prefix=".pack-", dir=archive.parent) as temp:
        staged_archive = Path(temp) / archive.name
        staged_checksum = Path(temp) / checksum.name
        with zipfile.ZipFile(staged_archive, "x", compression=zipfile.ZIP_DEFLATED, allowZip64=True, compresslevel=3) as bundle:
            bundle.writestr(zip_member(MANIFEST_NAME), manifest_bytes)
            for source, entry in sources:
                info = zip_member(entry["path"])
                info.file_size = entry["bytes"]
                with source.open("rb") as stream, bundle.open(info, "w", force_zip64=info.file_size >= zipfile.ZIP64_LIMIT) as target:
                    check_digest(sha256_stream(stream, target), entry, "source")
        _, digest = file_digest(staged_archive)
        staged_checksum.write_text(f"{digest}  {archive.name}\n", encoding="utf-8", newline="\n")
        report = verify_archive(staged_archive, staged_checksum, manifest_bytes)
        if archive.exists() or checksum.exists():
            raise ValueError("release appeared while packaging")
        os.rename(staged_archive, archive)
        try:
            os.rename(staged_checksum, checksum)
        except OSError:
            archive.unlink()
            raise
    return report


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    screen = commands.add_parser("audit-db", help="scan the actual SQLite without changing it")
    screen.add_argument("database", help="project-relative database path")
    screen.add_argument("--output", type=Path, help="write JSON to a new QA file")
    lock = commands.add_parser("freeze", help="lock the reviewed file list by SHA-256")
    lock.add_argument("--version", required=True)
    lock.add_argument("--edition", choices=EDITIONS, required=True)
    lock.add_argument("--database", help="project-relative database path; included automatically")
    lock.add_argument("--file", action="append", required=True, help="one reviewed project-relative file per flag")
    lock.add_argument("--output", required=True, type=Path)
    pack = commands.add_parser("build", help="build and reopen the ZIP for full verification")
    pack.add_argument("manifest", type=Path)
    pack.add_argument("--database-audit", type=Path, help="reuse a QA report for the exact frozen database SHA-256")
    check = commands.add_parser("verify", help="verify the sidecar and every ZIP member")
    check.add_argument("archive", type=Path)
    check.add_argument("--checksum", type=Path, help="defaults to the matching SHA256SUMS file")
    args = cli.parse_args()
    try:
        if args.command == "audit-db":
            result = audit_database(source_file(args.database))
            if args.output:
                with args.output.open("xb") as stream:
                    stream.write(json_bytes(result))
        elif args.command == "freeze":
            result = freeze(args)
        elif args.command == "build":
            result = build(args)
        else:
            result = verify_archive(args.archive, args.checksum or sidecar_path(args.archive))
        sys.stdout.write(json.dumps(result, ensure_ascii=True, indent=2, sort_keys=True) + "\n")
    except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error, zipfile.BadZipFile) as exc:
        cli.exit(1, f"package_release: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
