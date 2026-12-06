"""Offline proposals and explicit review against a CTAmap SQLite copy."""

import argparse
from contextlib import closing, contextmanager
import hashlib
import ipaddress
import json
import math
from pathlib import Path
import re
import sqlite3
import struct
import sys
from urllib.parse import urlsplit

if __package__:
    from . import store
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import store


SCHEMA_VERSION = 1
BASE_REVISION = 1
MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_COORDINATES = 100_000
MAX_TARGETS = 78
# Allow display and evidence fields only. Apply edits using the exact stored column name.
EDITABLE_FIELDS = frozenset({"name", "name_zh", "name_en", "地名", "名称", "县名", "区县名称",
                             "常用名", "已核历史别名", "曾用名", "备注", "沿革摘要", "关联文号", "doc_ref"})
COUNTY_LEVEL = "county"
PROTECTED_EDGE_CLEARANCE_DEGREES = 1e-7


class ContributionError(ValueError):
    """An invalid request or a proposal that cannot be applied."""


def _require(condition, message):
    if not condition:
        raise ContributionError(message)


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _read_json(path):
    with Path(path).open("rb") as stream:
        data = stream.read(MAX_JSON_BYTES + 1)
    _require(len(data) <= MAX_JSON_BYTES, "JSON exceeds 8 MiB")
    return json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_object)


def _write_json(path, value):
    output = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
    if len(output.encode("utf-8")) + 1 > MAX_JSON_BYTES:
        output = _canonical(value)
    _require(len(output.encode("utf-8")) + 1 <= MAX_JSON_BYTES, "JSON exceeds 8 MiB")
    with Path(path).open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(output + "\n")


def _keys(value, names, label):
    _require(isinstance(value, dict) and set(value) == set(names), f"Unexpected {label} fields")


def _text(value, limit, label):
    _require(isinstance(value, str) and 0 < len(value.strip()) <= len(value) <= limit
             and all(character.isprintable() or character in "\n\t" for character in value),
             f"Invalid {label}")


def _revision_number(value):
    _require(type(value) is int and BASE_REVISION <= value <= 2**63 - 1, "Invalid revision number")


def _evidence(items):
    _require(isinstance(items, list) and 1 <= len(items) <= 10, "Provide 1 to 10 public evidence entries")
    for item in items:
        _keys(item, ("title", "url", "locator"), "evidence")
        _text(item["title"], 300, "evidence title")
        _text(item["locator"], 300, "evidence locator")
        _text(item["url"], 2048, "evidence URL")
        _require(not any(c.isspace() for c in item["url"]), "Evidence URL contains whitespace")
        url = urlsplit(item["url"])
        host = url.hostname or ""
        _require(url.scheme in ("http", "https") and "." in host and not url.username
                 and not url.password and not host.endswith((".local", ".localhost", ".internal")),
                 "Evidence needs a public HTTP(S) URL without credentials")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            _require(address.is_global, "Evidence URL uses a private address")


def _geometry_engine():
    try:
        import shapely
    except ImportError as error:
        raise ContributionError("Geometry review needs Shapely 2.x") from error
    _require(hasattr(shapely, "from_wkb"), "Geometry review needs Shapely 2.x")
    return shapely


def _geometry(value):
    _keys(value, ("type", "coordinates"), "GeoJSON geometry")
    kind, coordinates = value["type"], value["coordinates"]
    _require(kind in ("Polygon", "MultiPolygon"), "Only Polygon and MultiPolygon GeoJSON are supported")
    polygons = [coordinates] if kind == "Polygon" else coordinates
    total = 0
    _require(isinstance(polygons, list) and polygons, "Empty polygon geometry")
    for polygon in polygons:
        _require(isinstance(polygon, list) and polygon, "Empty polygon component")
        for ring in polygon:
            _require(isinstance(ring, list) and len(ring) >= 4 and ring[0] == ring[-1],
                     "GeoJSON rings need at least four positions and must close")
            total += len(ring)
            _require(total <= MAX_COORDINATES, "Too many geometry positions")
            for position in ring:
                _require(isinstance(position, list) and len(position) == 2
                         and all(type(v) in (int, float) and -180 <= v <= 180 for v in position)
                         and abs(position[1]) <= 90, "Expected finite EPSG:4326 longitude/latitude pairs")
    shapely = _geometry_engine()
    geom = shapely.from_geojson(_canonical(value))
    _require(geom.is_valid and not geom.is_empty and geom.area > 0,
             f"Invalid polygon: {shapely.is_valid_reason(geom)}")
    return geom


def _gpkg_geometry(blob):
    _require(isinstance(blob, bytes) and len(blob) >= 13 and blob[:3] == b"GP\0",
             "Expected a GeoPackage geometry blob")
    flags = blob[3]
    envelope = (flags >> 1) & 7
    _require(flags & 0xf0 == 0 and envelope < 5, "Unsupported GeoPackage geometry flags")
    offset = 8 + (0, 32, 48, 48, 64)[envelope]
    _require(len(blob) >= offset + 5, "Truncated GeoPackage geometry")
    srs = int.from_bytes(blob[4:8], "little" if flags & 1 else "big", signed=True)
    shapely = _geometry_engine()
    try:
        geom = shapely.from_wkb(blob[offset:])
    except shapely.errors.ShapelyError as error:
        raise ContributionError(f"GeoPackage geometry cannot be decoded: {error}") from error
    _require(geom.geom_type in ("Polygon", "MultiPolygon") and not geom.has_z
             and not getattr(geom, "has_m", False) and not geom.is_empty,
             "Expected a nonempty two-dimensional polygon")
    return srs, geom


def _gpkg_blob(geom, srs):
    return b"GP\0\x01" + struct.pack("<i", srs) + _geometry_engine().to_wkb(geom, byte_order=1)


def _geojson(geom):
    return json.loads(_geometry_engine().to_geojson(geom))


def _geometry_sha(row):
    blob = row["geom_blob"]
    sha = _digest(blob) if blob is not None else None
    _require(sha == row["geometry_id"], "Stored geometry SHA-256 does not match its bytes")
    return sha


def _validate(proposal, *, restoring=False):
    _keys(proposal, ("schema_version", "base_revision", "kind", "targets", "reason", "evidence"), "proposal")
    _require(type(proposal["schema_version"]) is int and proposal["schema_version"] == SCHEMA_VERSION,
             "Unsupported proposal schema version")
    _revision_number(proposal["base_revision"])
    _text(proposal["reason"], 4000, "proposal reason")
    _evidence(proposal["evidence"])
    kind, targets = proposal["kind"], proposal["targets"]
    _require(kind in ("attributes", "boundary_transfer"), "Unsupported proposal kind")
    _require(isinstance(targets, list) and 1 <= len(targets) <= MAX_TARGETS,
             f"Proposal needs 1 to {MAX_TARGETS} targets")
    _require(kind != "boundary_transfer" or len(targets) == 2,
             "Boundary transfers need donor then recipient")
    for item in targets:
        fields = ("year", "feature_id", "old_geometry_sha256", "old_values", "new_values")
        _keys(item, fields if kind == "attributes" else (*fields, "new_geometry"), "target")
        _require(type(item["year"]) is int and 1949 <= item["year"] <= 2026, "Invalid year")
        _text(item["feature_id"], 250, "feature ID")
        sha = item["old_geometry_sha256"]
        _require(sha is None or isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha),
                 "Invalid old geometry SHA-256")
        old, new = item["old_values"], item["new_values"]
        _require(isinstance(old, dict) and isinstance(new, dict) and old.keys() == new.keys(),
                 "Old and new attribute fields must match")
        if kind == "attributes":
            _require(bool(old) and all(old[key] != new[key] for key in old), "Each field must change")
            for field, value in new.items():
                _require(field.casefold() in EDITABLE_FIELDS, f"Attribute is not editable: {field}")
                _require(old[field] is None or isinstance(old[field], str) and len(old[field]) <= 4000,
                         "Old attribute value must be text or null")
                if value is not None:
                    if restoring:
                        _require(isinstance(value, str) and len(value) <= 4000, "Invalid restored attribute")
                    else:
                        _text(value, 4000, "new attribute value")
                        _require(value == value.strip(), "New attribute value has surrounding whitespace")
        else:
            _require(not old and sha is not None, "Boundary transfers require both geometry hashes only")
            _geometry(item["new_geometry"])
    _require(len({item["feature_id"] for item in targets}) == len(targets), "Duplicate target feature")
    years = {item["year"] for item in targets}
    if kind == "boundary_transfer":
        _require(len(years) == 1, "A boundary transfer must stay in one year")
    else:
        _require(len(years) == len(targets), "Only one observation per year in an attribute batch")
    _require(len(_canonical(proposal).encode("utf-8")) < MAX_JSON_BYTES, "Proposal exceeds 8 MiB")


def _feature(conn, feature_id, revision):
    row = store.get_feature(conn, feature_id, revision=revision)
    _require(row is not None, f"Unknown feature: {feature_id}")
    return row


def _head(conn):
    head = conn.execute("SELECT MAX(revision_id) FROM revision").fetchone()[0]
    _revision_number(head)
    return head


def _revision_exists(conn, revision):
    _revision_number(revision)
    _require(conn.execute("SELECT 1 FROM revision WHERE revision_id = ?", (revision,)).fetchone(),
             f"Unknown revision: {revision}")


def export_snapshot(conn, feature_ids, revision=None, include_geometry=False):
    revision = _head(conn) if revision is None else revision
    _revision_exists(conn, revision)
    limit = 2 if include_geometry else MAX_TARGETS
    _require(1 <= len(feature_ids) <= limit and len(set(feature_ids)) == len(feature_ids),
             f"Export needs 1 to {limit} distinct feature IDs")
    features = []
    for feature_id in feature_ids:
        row = _feature(conn, feature_id, revision)
        feature = {
            "year": row["year"],
            "feature_id": row["feature_id"],
            "entity_id": row["entity_id"],
            "old_geometry_sha256": _geometry_sha(row),
            "values": {k: v for k, v in row["properties"].items() if k.casefold() in EDITABLE_FIELDS},
        }
        if include_geometry:
            srs, geom = _gpkg_geometry(row["geom_blob"])
            _require(srs == 4326, "GeoJSON export for review needs EPSG:4326")
            feature["geometry"] = _geojson(geom)
        features.append(feature)
    return {"schema_version": SCHEMA_VERSION, "base_revision": revision, "features": features}


def make_proposal(snapshot, changes, reason, evidence, donor=None, *, restoring=False):
    _keys(snapshot, ("schema_version", "base_revision", "features"), "snapshot")
    _require(snapshot["schema_version"] == SCHEMA_VERSION, "Unsupported snapshot version")
    _require(isinstance(snapshot["features"], list) and snapshot["features"], "Snapshot needs features")
    features = {feature["feature_id"]: feature for feature in snapshot["features"]}
    _require(len(features) == len(snapshot["features"]), "Duplicate snapshot feature")
    _require(isinstance(changes, dict) and changes and changes.keys() <= features.keys(),
             "Changes need feature IDs from the snapshot")
    ids = sorted(changes)
    if donor is not None:
        _require(donor in changes, "Donor must be a changed feature")
        ids.remove(donor)
        ids.insert(0, donor)
    elif len(ids) > 1:
        entities = {features[feature_id]["entity_id"] for feature_id in ids}
        _require(len(entities) == 1 and all(entities), "Attribute batches need one catalog entity")
    targets = []
    for feature_id in ids:
        feature, change = features[feature_id], changes[feature_id]
        target = {"year": feature["year"], "feature_id": feature_id,
                  "old_geometry_sha256": feature["old_geometry_sha256"], "old_values": {}, "new_values": {}}
        if donor is None:
            _keys(change, ("properties",), "attribute change")
            values = change["properties"]
            _require(isinstance(values, dict) and values.keys() <= feature["values"].keys(),
                     "Properties must be editable fields present in the snapshot")
            target.update(old_values={key: feature["values"][key] for key in values}, new_values=values)
        else:
            _keys(change, ("geometry",), "boundary change")
            target["new_geometry"] = change["geometry"]
        targets.append(target)
    proposal = {"schema_version": SCHEMA_VERSION, "base_revision": snapshot["base_revision"],
                "kind": "attributes" if donor is None else "boundary_transfer",
                "targets": targets, "reason": reason, "evidence": evidence}
    _validate(proposal, restoring=restoring)
    return proposal


@contextmanager
def _write_transaction(conn):
    _require(not conn.in_transaction, "Review needs its own transaction")
    _require(conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1, "Review requires foreign keys")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _open_writer(path):
    return store.open_db(path, readonly=False)


def _require_workspace(conn):
    marker = conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='review_proposal'")
    _require(marker.fetchone(), "Use prepare to create a separate review database first")


def prepare_workspace(source, dest):
    """Create an exclusive review copy. The source is opened SQLite read-only."""
    dest = Path(dest)
    if dest.resolve() == Path(source).resolve():
        raise ContributionError("Review copy must be a different file")
    with closing(store.open_db(source, readonly=True)) as base:
        _revision_exists(base, BASE_REVISION)
        with dest.open("xb"):
            pass
        try:
            with closing(_open_writer(dest)) as conn:
                base.backup(conn)
                _require(not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='review_proposal'").fetchone(),
                         "Source is already a review database")
                conn.executescript(Path(__file__).with_name("review_schema.sql").read_text(encoding="utf-8"))
        except BaseException:
            dest.unlink()
            raise
    return {"review_database": str(dest.resolve())}


def _insert_proposal(conn, proposal):
    payload = _canonical(proposal)
    proposal_id = _digest(payload.encode("utf-8"))
    cursor = conn.execute(
        "INSERT INTO review_proposal(proposal_id,payload_json) VALUES (?,?) ON CONFLICT DO NOTHING",
        (proposal_id, payload),
    )
    return proposal_id, cursor.rowcount == 1


def import_proposal(conn, proposal):
    _require_workspace(conn)
    _validate(proposal)
    with _write_transaction(conn):
        proposal_id, imported = _insert_proposal(conn, proposal)
    return {"proposal_id": proposal_id, "imported": imported}


def _pending(conn, proposal_id):
    row = conn.execute("""SELECT p.payload_json, d.decision FROM review_proposal AS p
                          LEFT JOIN review_decision AS d USING(proposal_id) WHERE p.proposal_id = ?""",
                       (proposal_id,)).fetchone()
    _require(row is not None, "Unknown proposal ID")
    _require(row["decision"] is None, f"Proposal already {row['decision']}")
    return json.loads(row["payload_json"])


def _conflicts(conn, proposal, head):
    base = proposal["base_revision"]
    ids = [target["feature_id"] for target in proposal["targets"]]
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(f"""WITH RECURSIVE ancestry(id) AS (
        SELECT ? UNION SELECT parent_revision FROM revision JOIN ancestry ON revision_id=id
        WHERE parent_revision IS NOT NULL
    )
    SELECT id, NULL AS feature_id FROM ancestry WHERE id=?
    UNION ALL
    SELECT o.revision_id, o.feature_id FROM feature_override AS o JOIN ancestry ON o.revision_id=id
    WHERE o.revision_id>? AND o.feature_id IN ({marks}) ORDER BY 1,2""", (head, base, base, *ids)).fetchall()
    _require(rows and rows[0][1] is None, f"Base revision {base} is not an ancestor of revision {head}")
    return [{"revision": revision, "feature_id": feature_id} for revision, feature_id in rows[1:]]


def _topology_signature(geom):
    polygons = list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]
    return (geom.geom_type, len(polygons), sum(len(polygon.interiors) for polygon in polygons))


def _boundary_transfer(conn, proposal, rows, revision):
    donor, recipient = rows
    ids = (donor["feature_id"], recipient["feature_id"])
    parents = conn.execute("""SELECT parent_code, parent_fid, is_carrier FROM feature_identity
                              WHERE feature_id IN (?, ?)""", ids).fetchall()
    _require(donor["level"] == recipient["level"] == COUNTY_LEVEL and len(parents) == 2
             and parents[0] == parents[1] and parents[0][0] and parents[0][1] is not None
             and parents[0][2] == 0, "Boundary transfers need two counties with the same resolved parent")
    decoded = [_gpkg_geometry(row["geom_blob"]) for row in rows]
    _require(all(srs == 4326 and geom.is_valid for srs, geom in decoded),
             "Both base polygons must be valid EPSG:4326")
    old_donor, old_recipient = [geom for _, geom in decoded]
    new_donor, new_recipient = [_geometry(target["new_geometry"]) for target in proposal["targets"]]
    _require(_topology_signature(old_donor) == _topology_signature(new_donor)
             and _topology_signature(old_recipient) == _topology_signature(new_recipient),
             "Transfer must preserve each geometry type, component count and hole count")
    shared = old_donor.boundary.intersection(old_recipient.boundary)
    _require(shared.length > 0 and old_donor.intersection(old_recipient).area == 0,
             "Base counties must share a border and have disjoint interiors")
    domain = old_donor.union(old_recipient)
    _require(new_donor.intersection(new_recipient).area == 0 and new_donor.union(new_recipient).equals(domain),
             "Transfer must conserve the exact combined domain without overlaps or gaps")
    _require(old_donor.covers(new_donor) and new_recipient.covers(old_recipient),
             "Geometry changes must move land only from the designated donor to recipient")
    parcel = old_donor.difference(new_donor)
    _require(parcel.geom_type == "Polygon" and parcel.area > 0 and not parcel.interiors,
             "Transfer needs one contiguous nonempty parcel without holes")
    _require(parcel.intersection(shared).length > 0
             and parcel.distance(domain.boundary) > PROTECTED_EDGE_CLEARANCE_DEGREES,
             "Parcel must adjoin the shared border and stay clear of the combined exterior and holes")
    _, neighbors = store.read_layer(conn, donor["year"], COUNTY_LEVEL, revision=revision)
    feature_ids = {row["feature_id"] for row in rows}
    try:
        for neighbor in neighbors:
            if neighbor["feature_id"] in feature_ids or neighbor["geom_blob"] is None:
                continue
            srs, geom = _gpkg_geometry(neighbor["geom_blob"])
            _require(srs == 4326 and parcel.disjoint(geom),
                     f"Parcel contacts another county or its CRS is unknown: {neighbor['feature_id']}")
    finally:
        close = getattr(neighbors, "close", None)
        if close is not None:
            close()
    return [_gpkg_blob(geom, 4326) for geom in (new_donor, new_recipient)]


def _checked_changes(conn, proposal, head, *, restoring=False):
    _validate(proposal, restoring=restoring)
    conflicts = _conflicts(conn, proposal, head)
    _require(not conflicts, f"Stale base revision. Changed targets: {_canonical(conflicts)}")
    rows = []
    for target in proposal["targets"]:
        row = _feature(conn, target["feature_id"], head)
        _require(row["year"] == target["year"], "Feature ID and year do not match")
        _require(_geometry_sha(row) == target["old_geometry_sha256"], "Old geometry SHA-256 mismatch")
        columns = {column["name"]: column for column in row["columns"]}
        for field, value in target["old_values"].items():
            column = columns.get(field)
            _require(column and not column["pk"] and not column["is_geometry"]
                     and field in row["properties"] and row["properties"][field] == value,
                     f"Old value or editable field mismatch: {field}")
            _require(target["new_values"][field] is not None or not column["notnull"],
                     f"Field cannot be cleared: {field}")
        rows.append(row)
    if proposal["kind"] == "boundary_transfer":
        try:
            return _boundary_transfer(conn, proposal, rows, head)
        except _geometry_engine().errors.ShapelyError as error:
            raise ContributionError(f"Geometry engine could not verify the transfer: {error}") from error
    entities = {(row["entity_id"], row["level"]) for row in rows}
    _require(len(entities) == 1 and rows[0]["entity_id"], "Attribute batches need one catalog entity and level")
    return [None] * len(rows)


def _accept(conn, proposal_id, proposal, note, reverts_revision=None, restore_from=None):
    head = _head(conn)
    blobs = _checked_changes(conn, proposal, head, restoring=reverts_revision is not None)
    if restore_from is not None and proposal["kind"] == "boundary_transfer":
        # The checked GeoJSON inverse may encode the same shape with a different GPKG header.
        # Reuse the actual historical bytes for a byte-identical restoration.
        blobs = [_feature(conn, target["feature_id"], restore_from)["geom_blob"]
                 for target in proposal["targets"]]
    conn.execute("INSERT INTO revision(revision_id,parent_revision,message) VALUES (?,?,?)",
                 (head + 1, head, f"Crowd review {proposal_id}"))
    for target, blob in zip(proposal["targets"], blobs, strict=True):
        geometry_id = None
        if blob is not None:
            geometry_id = _digest(blob)
            conn.execute("INSERT INTO geometry(geometry_id,geom_blob) VALUES (?,?) ON CONFLICT DO NOTHING",
                         (geometry_id, blob))
        conn.execute("INSERT INTO feature_override(revision_id,feature_id,properties_json,geometry_id) "
                     "VALUES (?,?,?,?)", (head + 1, target["feature_id"],
                                          _canonical(target["new_values"]), geometry_id))
    conn.execute("INSERT INTO review_decision(proposal_id,decision,note,revision_id,reverts_revision) "
                 "VALUES (?,'accepted',?,?,?)", (proposal_id, note, head + 1, reverts_revision))
    return {"proposal_id": proposal_id, "decision": "accepted", "revision": head + 1}


def review(conn, proposal_id, decision, note):
    _require_workspace(conn)
    _require(decision in ("accept", "reject"), "Review must explicitly accept or reject")
    _text(note, 4000, "review note")
    with _write_transaction(conn):
        proposal = _pending(conn, proposal_id)
        if decision == "accept":
            return _accept(conn, proposal_id, proposal, note)
        conn.execute("INSERT INTO review_decision(proposal_id,decision,note) VALUES (?,'rejected',?)",
                     (proposal_id, note))
    return {"proposal_id": proposal_id, "decision": "rejected", "revision": None}


def revert(conn, revision, note):
    """Apply the inverse as a new reviewed revision, subject to the same checks."""
    _require_workspace(conn)
    _revision_number(revision)
    _text(note, 4000, "revert note")
    with _write_transaction(conn):
        row = conn.execute("""SELECT p.payload_json, r.parent_revision FROM review_decision AS d
            JOIN review_proposal AS p USING(proposal_id) JOIN revision AS r USING(revision_id)
            WHERE d.revision_id = ?""", (revision,)).fetchone()
        _require(row is not None, "Revision was not created by this review system")
        _require(not conn.execute("SELECT 1 FROM review_decision WHERE reverts_revision=?", (revision,)).fetchone(),
                 "Revision was already reverted")
        original = json.loads(row["payload_json"])
        targets = original["targets"]
        ids = [target["feature_id"] for target in targets]
        is_transfer = original["kind"] == "boundary_transfer"
        snapshot = export_snapshot(conn, ids, revision=revision)
        if is_transfer:
            before = export_snapshot(conn, ids, revision=row["parent_revision"], include_geometry=True)
            changes = {item["feature_id"]: {"geometry": item["geometry"]} for item in before["features"]}
        else:
            changes = {item["feature_id"]: {"properties": item["old_values"]} for item in targets}
        inverse = make_proposal(snapshot, changes, f"Revert revision {revision}", original["evidence"],
                                donor=ids[1] if is_transfer else None, restoring=True)
        proposal_id, _ = _insert_proposal(conn, inverse)
        return _accept(conn, proposal_id, _pending(conn, proposal_id), note,
                       reverts_revision=revision, restore_from=row["parent_revision"])


def history(conn, proposal_id=None):
    _require_workspace(conn)
    query = """SELECT p.proposal_id, p.imported_at, COALESCE(d.decision,'pending') AS decision,
               d.note, d.revision_id, d.reverts_revision, d.decided_at FROM review_proposal AS p
               LEFT JOIN review_decision AS d USING(proposal_id)"""
    if proposal_id is not None:
        return [dict(row) for row in conn.execute(query + " WHERE p.proposal_id=?", (proposal_id,))]
    return [dict(row) for row in conn.execute(query + " ORDER BY p.rowid")]


def diff(conn, proposal_id):
    events = history(conn, proposal_id)
    _require(bool(events), "Unknown proposal ID")
    data = conn.execute("SELECT payload_json FROM review_proposal WHERE proposal_id=?", (proposal_id,)).fetchone()
    proposal = json.loads(data[0])
    head = _head(conn)
    result = {"review": events[0], "head_revision": head, "proposal": proposal}
    try:
        result["changed_targets"] = _conflicts(conn, proposal, head)
        targets = proposal["targets"]
        snapshot = export_snapshot(conn, [target["feature_id"] for target in targets],
                                   revision=proposal["base_revision"],
                                   include_geometry=proposal["kind"] == "boundary_transfer")
        result["baseline_matches"] = {}
        for target, old in zip(targets, snapshot["features"], strict=True):
            result["baseline_matches"][target["feature_id"]] = (
                target["year"] == old["year"] and target["old_geometry_sha256"] == old["old_geometry_sha256"]
                and all(field in old["values"] and old["values"][field] == value
                        for field, value in target["old_values"].items())
            )
        if proposal["kind"] == "boundary_transfer":
            result["old_geometries"] = {item["feature_id"]: item["geometry"] for item in snapshot["features"]}
    except ContributionError as error:
        result["baseline_error"] = str(error)
    return result


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help="export an offline snapshot from a read-only database")
    export.add_argument("database")
    export.add_argument("output")
    export.add_argument("feature_ids", nargs="+")
    export.add_argument("--revision", type=int)
    export.add_argument("--geometry", action="store_true")
    create = commands.add_parser("create", help="create a proposal JSON without opening a database")
    create.add_argument("snapshot")
    create.add_argument("changes", nargs="?")
    create.add_argument("evidence")
    create.add_argument("output")
    create.add_argument("--all", nargs=2, metavar=("FIELD", "VALUE"), dest="all_targets")
    create.add_argument("--reason", required=True)
    create.add_argument("--donor")
    prepare = commands.add_parser("prepare", help="create a new, separate writable review copy")
    prepare.add_argument("database")
    prepare.add_argument("destination")
    ingest = commands.add_parser("import", help="queue a proposal without applying it")
    ingest.add_argument("database")
    ingest.add_argument("proposal")
    decide = commands.add_parser("review", help="record an explicit decision")
    decide.add_argument("database")
    decide.add_argument("proposal_id")
    decide.add_argument("decision", choices=("accept", "reject"))
    decide.add_argument("--note", required=True)
    undo = commands.add_parser("revert", help="apply the inverse as a new revision")
    undo.add_argument("database")
    undo.add_argument("revision", type=int)
    undo.add_argument("--note", required=True)
    show = commands.add_parser("diff", help="display an imported proposal and its baseline")
    show.add_argument("database")
    show.add_argument("proposal_id")
    log = commands.add_parser("history", help="display the proposal and decision log")
    log.add_argument("database")
    return parser


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    command = args.command
    try:
        if command == "create":
            snapshot = _read_json(args.snapshot)
            _require((args.changes is None) != (args.all_targets is None),
                     "Supply a changes file or --all FIELD VALUE")
            if args.all_targets is not None:
                _require(args.donor is None, "--all applies only to attributes")
                field, value = args.all_targets
                changes = {item["feature_id"]: {"properties": {field: value}} for item in snapshot["features"]}
            else:
                changes = _read_json(args.changes)
            proposal = make_proposal(snapshot, changes, args.reason, _read_json(args.evidence), args.donor)
            _write_json(args.output, proposal)
            result = {"proposal": args.output, "proposal_id": _digest(_canonical(proposal).encode("utf-8"))}
        elif command == "prepare":
            result = prepare_workspace(args.database, args.destination)
        elif command in ("export", "diff", "history"):
            with closing(store.open_db(args.database, readonly=True)) as conn:
                if command == "export":
                    snapshot = export_snapshot(conn, args.feature_ids, args.revision, args.geometry)
                    _write_json(args.output, snapshot)
                    result = {"snapshot": args.output, "base_revision": snapshot["base_revision"]}
                elif command == "diff":
                    result = diff(conn, args.proposal_id)
                else:
                    result = history(conn)
        else:
            with closing(_open_writer(args.database)) as conn:
                if command == "import":
                    result = import_proposal(conn, _read_json(args.proposal))
                elif command == "review":
                    result = review(conn, args.proposal_id, args.decision, args.note)
                else:
                    result = revert(conn, args.revision, args.note)
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, RecursionError) as error:
        print(f"contribute: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
