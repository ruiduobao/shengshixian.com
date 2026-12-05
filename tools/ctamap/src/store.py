"""Read native CTAmap rows and accepted revision overlays."""

import json
import sqlite3
from pathlib import Path


class _Connection(sqlite3.Connection):
    _attribute_values = None


def open_db(path, readonly=True):
    """Open an existing portable database with named rows and foreign keys enabled."""
    mode = "ro" if readonly else "rw"
    uri = Path(path).resolve().as_uri() + f"?mode={mode}"
    conn = sqlite3.connect(uri, uri=True, factory=_Connection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def latest_accepted_revision(conn):
    return conn.execute("SELECT max(revision_id) FROM revision").fetchone()[0]


def _layer(conn, year, level):
    row = conn.execute(
        "SELECT l.*, s.snapshot FROM layer AS l JOIN snapshot AS s USING (year) "
        "WHERE l.year = ? AND l.level = ?", (year, level)
    ).fetchone()
    if row is None:
        raise KeyError((year, level))
    return dict(row)


def _columns(conn, layer_id):
    return [dict(row) for row in conn.execute(
        'SELECT ordinal, name, declared_type, "notnull", default_value, pk, is_geometry '
        'FROM layer_column WHERE layer_id = ? ORDER BY ordinal', (layer_id,)
    )]


def layer_metadata(conn, year, level):
    """Return source GPKG metadata, including ordered columns and the native SRS."""
    layer = _layer(conn, year, level)
    layer["gpkg_contents"] = json.loads(layer.pop("gpkg_contents_json"))
    layer["spatial_ref_sys"] = json.loads(layer.pop("spatial_ref_sys_json"))
    layer["columns"] = _columns(conn, layer["layer_id"])
    return layer


def _revision_chain(conn, revision):
    if type(revision) is not int or revision < 1:
        raise ValueError(f"Invalid revision: {revision!r}")
    if revision == 1:
        return ()
    chain = []
    while revision != 1:
        row = conn.execute(
            "SELECT parent_revision FROM revision WHERE revision_id = ?", (revision,)
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown revision: {revision}")
        if row[0] is None or row[0] >= revision:
            raise ValueError(f"Invalid revision ancestry at {revision}")
        chain.append(revision)
        revision = row[0]
    return reversed(chain)


def _overlays(conn, revision, *, feature_id=None, layer_id=None):
    overlays = {}
    for ancestor in _revision_chain(conn, revision):
        if feature_id is not None:
            rows = conn.execute(
                "SELECT feature_id, properties_json, geometry_id FROM feature_override "
                "WHERE revision_id = ? AND feature_id = ?", (ancestor, feature_id)
            )
        else:
            rows = conn.execute(
                "SELECT o.feature_id, o.properties_json, o.geometry_id "
                "FROM feature_override AS o JOIN feature AS f USING (feature_id) "
                "WHERE o.revision_id = ? AND f.layer_id = ?", (ancestor, layer_id)
            )
        for row in rows:
            overlay = overlays.setdefault(row["feature_id"], {})
            if row["properties_json"] is not None:
                patch = json.loads(row["properties_json"])
                if not isinstance(patch, dict):
                    raise ValueError(f"Revision {ancestor} patch must be a JSON object")
                overlay.setdefault("properties", {}).update(patch)
            if row["geometry_id"] is not None:
                overlay["geometry_id"] = row["geometry_id"]
    return overlays


def effective_overlay(conn, feature_id, revision=1):
    """Return the merged property patch and last geometry replacement along the ancestry."""
    return _overlays(conn, revision, feature_id=feature_id).get(feature_id, {})


def _encode_vector(cell_ids):
    encoded = bytearray()
    for cell_id in cell_ids:
        while cell_id > 127:
            encoded.append((cell_id & 127) | 128)
            cell_id >>= 7
        encoded.append(cell_id)
    return bytes(encoded)


def _decode_vector(encoded, dictionary):
    cell_id = bits = 0
    for byte in encoded:
        cell_id |= (byte & 127) << bits
        if byte & 128:
            bits += 7
        else:
            yield dictionary[cell_id]
            cell_id = bits = 0
    if bits:
        raise ValueError("Truncated attribute vector")


def _dictionary(conn):
    values = getattr(conn, "_attribute_values", None)
    if values is None:
        values = dict(conn.execute("SELECT value_id, value FROM attribute_value"))
        if isinstance(conn, _Connection):
            conn._attribute_values = values
    return values


_FEATURE_SQL = """
    SELECT f.feature_id, f.entity_id, f.source_fid, f.geometry_id, f.layer_id,
           {geometry} AS geom_blob, v.cell_ids, a.value AS native_year
    FROM feature AS f
    JOIN attribute_vector AS v USING (vector_id)
    JOIN attribute_value AS a ON a.value_id = f.year_value_id
    {join}
"""
_FEATURE_WITH_GEOMETRY = _FEATURE_SQL.format(
    geometry="g.geom_blob", join="LEFT JOIN geometry AS g USING (geometry_id)"
)
_FEATURE_WITHOUT_GEOMETRY = _FEATURE_SQL.format(geometry="NULL", join="")


def _feature(conn, row, layer, columns, dictionary, overlay, include_geometry):
    geometry_id = overlay.get("geometry_id", row["geometry_id"])
    geom_blob = row["geom_blob"]
    if include_geometry and geometry_id != row["geometry_id"]:
        geom_blob = conn.execute(
            "SELECT geom_blob FROM geometry WHERE geometry_id = ?", (geometry_id,)
        ).fetchone()[0]

    patch = overlay.get("properties", {})
    remaining = set(patch)
    attributes = iter(_decode_vector(row["cell_ids"], dictionary))
    values = []
    properties = {}
    for col in columns:
        name = col["name"]
        if col["is_geometry"]:
            values.append(geom_blob)
            continue
        if col["pk"]:
            value = row["source_fid"]
        elif name == "year":
            value = row["native_year"]
        else:
            value = next(attributes)
        if name in patch and not col["pk"] and name != "year":
            value = patch[name]
            remaining.discard(name)
        properties[name] = value
        values.append(value)
    if remaining:
        raise ValueError(f"Unrecognized or immutable override columns: {sorted(remaining)}")
    return {
        "year": layer["year"], "level": layer["level"],
        "source_fid": row["source_fid"], "fid": row["source_fid"],
        "feature_id": row["feature_id"], "entity_id": row["entity_id"],
        "geometry_id": geometry_id, "geom_blob": geom_blob,
        "values": tuple(values), "properties": properties,
    }


def read_layer(conn, year, level, revision=1, *, include_geometry=True):
    """Return (columns, row iterator), ordered by the original column order and FID."""
    layer = _layer(conn, year, level)
    columns = _columns(conn, layer["layer_id"])
    overlays = _overlays(conn, revision, layer_id=layer["layer_id"])
    sql = _FEATURE_WITH_GEOMETRY if include_geometry else _FEATURE_WITHOUT_GEOMETRY

    def rows():
        dictionary = _dictionary(conn)
        cursor = conn.execute(sql + " WHERE f.layer_id = ? ORDER BY f.source_fid",
                              (layer["layer_id"],))
        try:
            for row in cursor:
                yield _feature(conn, row, layer, columns, dictionary,
                               overlays.get(row["feature_id"], {}), include_geometry)
        finally:
            cursor.close()

    return columns, rows()


def get_feature(conn, feature_id, revision=1, *, include_geometry=True):
    """Return a single effective feature with its ordered columns, or None."""
    overlay = effective_overlay(conn, feature_id, revision)
    sql = _FEATURE_WITH_GEOMETRY if include_geometry else _FEATURE_WITHOUT_GEOMETRY
    row = conn.execute(sql + " WHERE f.feature_id = ?", (feature_id,)).fetchone()
    if row is None:
        return None
    layer = conn.execute("SELECT year, level FROM layer WHERE layer_id = ?",
                         (row["layer_id"],)).fetchone()
    columns = _columns(conn, row["layer_id"])
    feature = _feature(conn, row, layer, columns, _dictionary(conn), overlay, include_geometry)
    feature["columns"] = columns
    return feature
