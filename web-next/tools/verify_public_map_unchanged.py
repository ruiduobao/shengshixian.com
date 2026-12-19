#!/usr/bin/env python3
"""Independent public-map 8-field + geometry unchanged condition for a year GPKG pair.

Condition (metadata-only annual source selection):
  1. same feature layer set: exactly T{year}_province/prefecture/county;
  2. same schema columns per layer, same row count and exactly same ordered fid list;
  3. public-model projection unchanged for every row:
     - public-mode GPKG (has featureId): all 8 public fields equal;
     - local-mode GPKG: the 5 mapped public source columns and year equal, and
       fid/order + catalog identity inputs are unchanged (featureId is derived
       from these, unchanged catalog);
  4. geometry column blob bytes are byte-identical for every row;
  5. any changed column is internal/non-public only.

Any public 8-field, code, row or geometry change means FAIL and requires a new
map version via the existing incremental release path, not metadata-only source
selection.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from annual_formats import FIELDS, LOCAL_FIELDS, LEVELS  # noqa: E402


def _connect(path):
    path = Path(path).resolve()
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def _feature_tables(connection):
    return {row[0] for row in connection.execute(
        "SELECT table_name FROM gpkg_contents WHERE data_type='features'")}


def _columns(connection, table):
    return [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')]


def _geometry_column(connection, table, columns):
    try:
        row = connection.execute(
            "SELECT column_name FROM gpkg_geometry_columns WHERE table_name=?",
            (table,)).fetchone()
        if row and row[0] in columns:
            return row[0]
    except sqlite3.Error:
        pass
    for name in ("geom", "geometry"):
        if name in columns:
            return name
    raise ValueError(f"{table} 缺少几何列")


def _text(value):
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _public_columns(columns, level):
    if "featureId" in columns:
        return {field: field for field in FIELDS if field in columns}
    mapping = LOCAL_FIELDS[level]
    result = {}
    for field, candidates in mapping.items():
        if field in ("name", "code", "kind", "provinceName", "provinceCode"):
            for name in candidates:
                if name in columns:
                    result[field] = name
                    break
    return result


def _blob_bytes(value):
    if value is None:
        return None
    if isinstance(value, memoryview):
        return value.tobytes()
    if isinstance(value, bytes):
        return value
    return bytes(value)


def verify(preimage, derived, year):
    layers = {f"T{year}_{level}": level for level in LEVELS}
    result = {
        "schema": "ctamap.public-map-8field-unchanged-check.v1",
        "year": year,
        "condition": "public 8-field projection + geometry blob bytes + ordered fids unchanged",
        "download_visible_fields": list(FIELDS),
        "visible_semantics": "annual download exports only the 8 public fields; internal research fields are not download-visible",
    }
    with closing(_connect(preimage)) as before, closing(_connect(derived)) as after:
        before_tables = _feature_tables(before)
        after_tables = _feature_tables(after)
        if before_tables != set(layers) or after_tables != set(layers):
            result.update(ok=False, verdict="FAIL", requires_new_map_version=True,
                          reason="layer_set_changed",
                          layers_before=sorted(before_tables),
                          layers_after=sorted(after_tables))
            return result
        public_changes = []
        geometry_changes = []
        rows_added = 0
        rows_removed = 0
        internal_changes = []
        layer_details = {}
        for table, level in layers.items():
            before_columns = _columns(before, table)
            after_columns = _columns(after, table)
            if before_columns != after_columns:
                public_changes.append(f"{table}:schema")
                layer_details[table] = {"schema_identical": False}
                continue
            geom = _geometry_column(before, table, before_columns)
            after_geom = _geometry_column(after, table, after_columns)
            if geom != after_geom:
                geometry_changes.append(f"{table}:geometry_column")
                layer_details[table] = {"geometry_column_identical": False}
                continue
            public_map = _public_columns(before_columns, level)
            select_columns = ["fid", geom] + before_columns
            sql = (f'SELECT {", ".join(chr(34) + name + chr(34) for name in select_columns)} '
                   f'FROM "{table}" ORDER BY fid')
            before_rows = before.execute(sql).fetchall()
            after_rows = after.execute(sql).fetchall()
            before_fids = [row[0] for row in before_rows]
            after_fids = [row[0] for row in after_rows]
            if before_fids != after_fids:
                rows_added += max(0, len(after_fids) - len(before_fids))
                rows_removed += max(0, len(before_fids) - len(after_fids))
                public_changes.append(f"{table}:fid_order_or_set")
            size = min(len(before_rows), len(after_rows))
            changed_columns = set()
            for index in range(size):
                b_row = before_rows[index]
                a_row = after_rows[index]
                b_geom = _blob_bytes(b_row[1])
                a_geom = _blob_bytes(a_row[1])
                if b_geom != a_geom:
                    geometry_changes.append(f"{table}:fid={before_fids[index]}")
                b_values = dict(zip(before_columns, b_row[2:]))
                a_values = dict(zip(after_columns, a_row[2:]))
                for column in before_columns:
                    if column == geom:
                        continue
                    if b_values.get(column) != a_values.get(column):
                        changed_columns.add(column)
                for field, column in public_map.items():
                    if _text(b_values.get(column)) != _text(a_values.get(column)):
                        public_changes.append(
                            f"{table}:fid={before_fids[index]}:field={field}:column={column}")
            public_columns = set(public_map.values()) | {"featureId"}
            for column in sorted(changed_columns):
                if column in public_columns or column == geom:
                    continue
                internal_changes.append(f"{table}:{column}")
            layer_details[table] = {
                "rows_before": len(before_rows),
                "rows_after": len(after_rows),
                "schema_identical": True,
                "public_model_mode": "public" if "featureId" in before_columns else "local",
                "public_mapped_columns": public_map,
                "changed_columns": sorted(changed_columns),
                "geometry_blobs_identical": not any(
                    item.startswith(f"{table}:") for item in geometry_changes),
            }
    ok = not public_changes and not geometry_changes and rows_added == 0 and rows_removed == 0
    result.update(
        ok=ok,
        verdict="PASS" if ok else "FAIL",
        public_8field_changed_count=len(public_changes),
        geometry_blob_changed_count=len(geometry_changes),
        internal_changes_not_download_visible=ok,
        rows_added=rows_added,
        rows_removed=rows_removed,
        public_model_changes=public_changes[:50],
        geometry_changes=geometry_changes[:50],
        changed_internal_columns=internal_changes,
        layers=layer_details,
        requires_new_map_version=not ok,
    )
    if not ok:
        result["reason"] = ("public_8field_or_geometry_or_row_change_requires_new_map_version: "
                            "use existing incremental release path; metadata-only local source "
                            "selection must reject")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--year", type=int, required=True)
    parser.add_argument("--preimage", required=True)
    parser.add_argument("--derived", required=True)
    parser.add_argument("--output")
    args = parser.parse_args(argv)
    result = verify(Path(args.preimage), Path(args.derived), args.year)
    payload = json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2,
                         allow_nan=False) + "\n"
    if args.output:
        Path(args.output).write_text(payload, encoding="utf-8")
    print(payload, end="")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
