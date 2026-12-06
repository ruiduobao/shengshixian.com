"""Export a consistent CTAmap revision to standalone GeoPackages."""

from __future__ import annotations

import argparse
from contextlib import closing
import ctypes
import errno
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
import sys
from tempfile import TemporaryDirectory

if __package__:
    from . import store
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import store


LEVELS = ("county", "prefecture", "province")
TYPE_DECLARATION = re.compile(
    r"(?:BOOLEAN|TINYINT|SMALLINT|MEDIUMINT|INT|INTEGER|FLOAT|DOUBLE|REAL|"
    r"TEXT(?:\([1-9][0-9]*\))?|BLOB(?:\([1-9][0-9]*\))?|DATE|DATETIME|"
    r"GEOMETRY|POINT|LINESTRING|POLYGON|MULTIPOINT|MULTILINESTRING|MULTIPOLYGON|"
    r"GEOMETRYCOLLECTION)", re.IGNORECASE,
)
WKB_TYPES = ("GEOMETRY", "POINT", "LINESTRING", "POLYGON", "MULTIPOINT",
             "MULTILINESTRING", "MULTIPOLYGON", "GEOMETRYCOLLECTION")
SRS_FIELDS = ("srs_name", "srs_id", "organization", "organization_coordsys_id", "definition", "description")
GPKG_SCHEMA = """
PRAGMA application_id = 1196444487;
PRAGMA user_version = 10200;
PRAGMA foreign_keys = ON;
CREATE TABLE gpkg_spatial_ref_sys (
    srs_name TEXT NOT NULL, srs_id INTEGER NOT NULL PRIMARY KEY,
    organization TEXT NOT NULL, organization_coordsys_id INTEGER NOT NULL,
    definition TEXT NOT NULL, description TEXT
);
CREATE TABLE gpkg_contents (
    table_name TEXT NOT NULL PRIMARY KEY, data_type TEXT NOT NULL,
    identifier TEXT UNIQUE, description TEXT DEFAULT '',
    last_change DATETIME NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    min_x DOUBLE, min_y DOUBLE, max_x DOUBLE, max_y DOUBLE, srs_id INTEGER,
    FOREIGN KEY (srs_id) REFERENCES gpkg_spatial_ref_sys(srs_id)
);
CREATE TABLE gpkg_geometry_columns (
    table_name TEXT NOT NULL UNIQUE, column_name TEXT NOT NULL,
    geometry_type_name TEXT NOT NULL, srs_id INTEGER NOT NULL,
    z TINYINT NOT NULL, m TINYINT NOT NULL,
    PRIMARY KEY (table_name, column_name),
    FOREIGN KEY (table_name) REFERENCES gpkg_contents(table_name),
    FOREIGN KEY (srs_id) REFERENCES gpkg_spatial_ref_sys(srs_id)
);
CREATE TABLE gpkg_extensions (
    table_name TEXT, column_name TEXT, extension_name TEXT NOT NULL,
    definition TEXT NOT NULL, scope TEXT NOT NULL,
    UNIQUE (table_name, column_name, extension_name)
);
"""


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def available_name(preferred, used):
    name = preferred
    suffix = 2
    while name.casefold() in used:
        name = f"{preferred}_{suffix}"
        suffix += 1
    used.add(name.casefold())
    return name


def native_column_sql(column):
    declaration = column["declared_type"]
    if not TYPE_DECLARATION.fullmatch(declaration):
        raise ValueError(f"Invalid GeoPackage field type {declaration!r} for {column['name']!r}")
    parts = [quote(column["name"]), declaration]
    if column["pk"]:
        parts.append("PRIMARY KEY AUTOINCREMENT")
    if column["notnull"]:
        parts.append("NOT NULL")
    if column["default_value"] is not None:
        parts.append(f"DEFAULT {column['default_value']}")
    return " ".join(parts)


def combined_bounds(first, second):
    if first is None or second is None:
        return second if first is None else first
    return (min(first[0], second[0]), min(first[1], second[1]),
            max(first[2], second[2]), max(first[3], second[3]))


def wkb_header(blob, offset):
    if len(blob) < offset + 5 or blob[offset] not in (0, 1):
        raise ValueError("Invalid WKB header")
    order = "<" if blob[offset] else ">"
    kind, = struct.unpack_from(order + "I", blob, offset + 1)
    if not 1 <= kind < len(WKB_TYPES):
        raise ValueError(f"Unsupported 2D WKB geometry type {kind}")
    return order, kind


def wkb_bounds(blob, offset, depth=0):
    """Read bounds and end offset for a 2D WKB geometry with no cached envelope."""
    if depth >= 64:
        raise ValueError("WKB geometry is nested too deeply")
    order, kind = wkb_header(blob, offset)
    offset += 5

    def read_count():
        nonlocal offset
        count, = struct.unpack_from(order + "I", blob, offset)
        offset += 4
        return count

    def read_positions(count):
        nonlocal offset
        end = offset + 16 * count
        if end > len(blob):
            raise ValueError("Truncated WKB positions")
        bounds = None
        for x, y in struct.iter_unpack(order + "dd", memoryview(blob)[offset:end]):
            if kind == 1 and math.isnan(x) and math.isnan(y):
                continue
            if not math.isfinite(x) or not math.isfinite(y):
                raise ValueError("WKB positions must be finite")
            bounds = combined_bounds(bounds, (x, y, x, y))
        offset = end
        return bounds

    if kind == 1:
        bounds = read_positions(1)
    elif kind == 2:
        bounds = read_positions(read_count())
    elif kind == 3:
        bounds = None
        for _ in range(read_count()):
            bounds = combined_bounds(bounds, read_positions(read_count()))
    else:
        bounds = None
        for _ in range(read_count()):
            if kind != 7 and wkb_header(blob, offset)[1] != kind - 3:
                raise ValueError("Unexpected WKB component type")
            component, offset = wkb_bounds(blob, offset, depth + 1)
            bounds = combined_bounds(bounds, component)
    return bounds, offset


def geometry_bounds(blob, geometry_type):
    """Read an EPSG:4326 envelope while leaving the stored geometry bytes intact."""
    if blob is None:
        return None
    if len(blob) < 13 or blob[:3] != b"GP\0" or blob[3] & 0xE0:
        raise ValueError("Invalid standard GeoPackage geometry header")
    flags = blob[3]
    byte_order = "<" if flags & 1 else ">"
    if struct.unpack_from(byte_order + "i", blob, 4)[0] != 4326:
        raise ValueError("Geometry header must declare EPSG:4326")
    empty = bool(flags & 0x10)
    envelope = (flags >> 1) & 7
    if envelope > 1 or (empty and envelope):
        raise ValueError("Invalid 2D GeoPackage geometry envelope")
    offset = 40 if envelope else 8
    _, kind = wkb_header(blob, offset)
    if geometry_type not in ("GEOMETRY", WKB_TYPES[kind]):
        raise ValueError(f"Expected {geometry_type}, found {WKB_TYPES[kind]}")
    if envelope:
        min_x, max_x, min_y, max_y = struct.unpack_from(byte_order + "4d", blob, 8)
        bounds = (min_x, min_y, max_x, max_y)
        if not all(map(math.isfinite, bounds)) or min_x > max_x or min_y > max_y:
            raise ValueError("Invalid GeoPackage geometry bounds")
        return bounds
    try:
        bounds, end = wkb_bounds(blob, offset)
    except struct.error as error:
        raise ValueError("Truncated WKB geometry") from error
    if end != len(blob) or (empty and bounds is not None):
        raise ValueError("WKB geometry body does not match its header")
    return bounds


def create_spatial_index_triggers(connection, table, fid, geom, index_name):
    index = quote(index_name)
    target = quote(table)
    new_fid, old_fid = f"NEW.{quote(fid)}", f"OLD.{quote(fid)}"
    new_geom = f"NEW.{quote(geom)}"
    has_geom = f"{new_geom} IS NOT NULL AND NOT ST_IsEmpty({new_geom})"
    no_geom = f"{new_geom} IS NULL OR ST_IsEmpty({new_geom})"
    put = (
        f"INSERT OR REPLACE INTO {index} VALUES ({new_fid}, "
        f"ST_MinX({new_geom}), ST_MaxX({new_geom}), ST_MinY({new_geom}), ST_MaxY({new_geom}));"
    )
    delete = f"DELETE FROM {index} WHERE id = {old_fid};"
    same_fid = f"{new_fid} = {old_fid}"
    changed_fid = f"{new_fid} != {old_fid}"
    update_geom = f"UPDATE OF {quote(geom)}"
    triggers = (
        ("insert", "INSERT", has_geom, put),
        ("update1", update_geom, f"{same_fid} AND ({has_geom})", put),
        ("update2", update_geom, f"{same_fid} AND ({no_geom})", delete),
        ("update3", "UPDATE", f"{changed_fid} AND ({has_geom})", delete + put),
        ("update4", "UPDATE", f"{changed_fid} AND ({no_geom})",
         f"DELETE FROM {index} WHERE id IN ({old_fid}, {new_fid});"),
        ("delete", "DELETE", f"OLD.{quote(geom)} IS NOT NULL", delete),
    )
    for suffix, event, condition, body in triggers:
        trigger = quote(f"{index_name}_{suffix}")
        connection.execute(
            f"CREATE TRIGGER {trigger} AFTER {event} ON {target} "
            f"WHEN {condition} BEGIN {body} END"
        )


def write_gpkg(path, metadata, columns, rows, stable_ids):
    table = metadata["layer_name"]
    geom = metadata["geometry_column"]
    geometry_type = metadata["geometry_type"]
    srs = metadata["spatial_ref_sys"]
    if ((metadata["srs_id"], metadata["z"], metadata["m"]) != (4326, 0, 0)
            or (srs["srs_id"], srs["organization"], srs["organization_coordsys_id"]) != (4326, "EPSG", 4326)
            or geometry_type not in WKB_TYPES):
        raise ValueError(f"{table}: expected standard 2D EPSG:4326 layer metadata")
    contents = metadata["gpkg_contents"]
    identifier = contents["identifier"] or table
    fid_columns = [column for column in columns if column["pk"]]
    if len(fid_columns) != 1 or fid_columns[0]["declared_type"].upper() != "INTEGER":
        raise ValueError(f"{table}: expected one INTEGER FID column")
    fid = fid_columns[0]["name"]
    names = [column["name"] for column in columns]
    fid_index, geom_index = names.index(fid), names.index(geom)
    if not columns[geom_index]["is_geometry"]:
        raise ValueError(f"{table}: geometry metadata does not match its schema")
    native_count = len(names)
    declarations = [native_column_sql(column) for column in columns]
    index_name = f"rtree_{table}_{geom}"
    mapping_table = None
    feature_id_column = None
    entity_id_column = None
    if stable_ids == "columns":
        used = {name.casefold() for name in names}
        feature_id_column = available_name("cta_feature_id", used)
        entity_id_column = available_name("cta_entity_id", used)
        names.extend((feature_id_column, entity_id_column))
        declarations.extend((f"{quote(feature_id_column)} TEXT NOT NULL",
                             f"{quote(entity_id_column)} TEXT NOT NULL"))
    elif stable_ids == "mapping":
        mapping_table = available_name("cta_id_map", {table.casefold(), identifier.casefold()})

    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(GPKG_SCHEMA)
        with connection:
            connection.executemany("INSERT INTO gpkg_spatial_ref_sys VALUES (?,?,?,?,?,?)", (
                ("Undefined Cartesian SRS", -1, "NONE", -1, "undefined", "undefined Cartesian coordinate reference system"),
                ("Undefined geographic SRS", 0, "NONE", 0, "undefined", "undefined geographic coordinate reference system"),
                tuple(srs[field] for field in SRS_FIELDS),
            ))
            connection.execute(f"CREATE TABLE {quote(table)} ({', '.join(declarations)})")
            connection.execute(
                "INSERT INTO gpkg_contents (table_name,data_type,identifier,description,srs_id) "
                "VALUES (?, 'features', ?, ?, 4326)",
                (table, identifier, contents["description"]),
            )
            connection.execute("INSERT INTO gpkg_geometry_columns VALUES (?,?,?,4326,0,0)", (table, geom, geometry_type))
            connection.execute(f"CREATE VIRTUAL TABLE {quote(index_name)} USING rtree(id, minx, maxx, miny, maxy)")
            connection.execute("INSERT INTO gpkg_extensions VALUES (?,?,?,?,'write-only')", (
                table, geom, "gpkg_rtree_index", "http://www.geopackage.org/spec120/#extension_rtree",
            ))
            if mapping_table:
                connection.execute(
                    f"CREATE TABLE {quote(mapping_table)} (fid INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "source_fid INTEGER NOT NULL UNIQUE, feature_id TEXT NOT NULL UNIQUE, entity_id TEXT NOT NULL, "
                    f"FOREIGN KEY (source_fid) REFERENCES {quote(table)}({quote(fid)}) "
                    "ON UPDATE CASCADE ON DELETE CASCADE)"
                )
                connection.execute(
                    "INSERT INTO gpkg_contents (table_name,data_type,identifier,description) "
                    "VALUES (?, 'attributes', ?, ?)",
                    (mapping_table, mapping_table, f"Stable identifiers for {table} joined by source_fid"),
                )

            field_list = ",".join(map(quote, names))
            marks = ",".join("?" for _ in names)
            write_feature = f"INSERT INTO {quote(table)} ({field_list}) VALUES ({marks})"
            write_index = f"INSERT INTO {quote(index_name)} VALUES (?,?,?,?,?)"
            features = indexed = 0
            extent = None
            for row in rows:
                values = row["values"]
                source_fid = row["source_fid"]
                if (type(source_fid) is not int or len(values) != native_count
                        or values[fid_index] != source_fid):
                    raise ValueError(f"{table}: inconsistent row for FID {source_fid}")
                try:
                    bounds = geometry_bounds(values[geom_index], geometry_type)
                except ValueError as error:
                    raise ValueError(f"{table}, FID {source_fid}: {error}") from error
                ids = (row["feature_id"], row["entity_id"])
                if stable_ids != "none" and not all(isinstance(value, str) and value for value in ids):
                    raise ValueError(f"{table}: missing stable identifier for FID {source_fid}")
                connection.execute(write_feature, values + ids if stable_ids == "columns" else values)
                features += 1
                if mapping_table:
                    connection.execute(
                        f"INSERT INTO {quote(mapping_table)} (source_fid, feature_id, entity_id) VALUES (?,?,?)",
                        (source_fid, *ids),
                    )
                if bounds is not None:
                    min_x, min_y, max_x, max_y = bounds
                    connection.execute(write_index, (source_fid, min_x, max_x, min_y, max_y))
                    indexed += 1
                    extent = combined_bounds(extent, bounds)

            if extent is not None:
                connection.execute("UPDATE gpkg_contents SET min_x=?,min_y=?,max_x=?,max_y=? WHERE table_name=?", (*extent, table))
            create_spatial_index_triggers(connection, table, fid, geom, index_name)
        if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise sqlite3.DatabaseError(f"Invalid output GeoPackage {path}")

    return {
        "file": path.name, "layer": table, "features": features, "indexed": indexed,
        "native_fields": native_count, "bounds": extent, "mapping_table": mapping_table,
        "feature_id_column": feature_id_column, "entity_id_column": entity_id_column,
        "bytes": path.stat().st_size,
    }


def publish_directory(source, target):
    """Atomically publish a directory and refuse any existing destination."""
    if os.name == "nt":
        source.rename(target)
        return
    # POSIX rename can replace an existing empty directory. Linux provides
    # a no-replace variant so concurrent publishers cannot claim that name.
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, os.fsencode(source), -100, os.fsencode(target), 1)
    elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        result = libc.renamex_np(os.fsencode(source), os.fsencode(target), 4)
    else:
        raise NotImplementedError("Atomic no-replace directory rename is unavailable on this platform")
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(target))


def export_year(database, year, output, *, level=None, revision=None, stable_ids="columns"):
    """Publish annual output once all requested layers have been written."""
    if level not in (None, *LEVELS) or stable_ids not in ("columns", "mapping", "none"):
        raise ValueError("Invalid level or stable identifier mode")
    target = Path(output).absolute()
    if os.path.lexists(target):
        raise FileExistsError(errno.EEXIST, "Output directory already exists", str(target))
    result = {"year": year, "output": str(target), "stable_ids": stable_ids, "layers": []}
    with TemporaryDirectory(prefix=".cta-export-", dir=target.parent) as root:
        staging = Path(root) / "output"
        staging.mkdir()
        with closing(store.open_db(database, readonly=True)) as source:
            source.execute("BEGIN")
            revision = store.latest_accepted_revision(source) if revision is None else revision
            if type(revision) is not int or not 1 <= revision < 2**63:
                raise ValueError(f"Invalid revision: {revision!r}")
            result["revision"] = revision
            for selected in LEVELS if level is None else (level,):
                metadata = store.layer_metadata(source, year, selected)
                columns, rows = store.read_layer(source, year, selected, revision=revision)
                path = staging / f"T{year}_{selected}.gpkg"
                with closing(rows):
                    stats = write_gpkg(path, metadata, columns, rows, stable_ids)
                stats["level"] = selected
                result["layers"].append(stats)
        publish_directory(staging, target)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="CTAmap temporal SQLite database")
    parser.add_argument("--year", required=True, type=int)
    parser.add_argument("--level", choices=LEVELS)
    parser.add_argument("--revision", type=int, help="Accepted revision ID (default: latest accepted)")
    parser.add_argument("--out", required=True, type=Path, help="New output directory with an existing parent")
    parser.add_argument("--stable-ids", choices=("columns", "mapping", "none"), default="columns",
                        help="Append GIS attributes (default), create an attribute mapping table, or use only native fields")
    args = parser.parse_args(argv)
    try:
        result = export_year(args.db, args.year, args.out, level=args.level, revision=args.revision,
                             stable_ids=args.stable_ids)
    except (OSError, sqlite3.Error, ValueError, KeyError, NotImplementedError) as error:
        parser.exit(1, f"export_year: {error}\n")
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
