"""Build the portable base database from the 06 reviewed snapshot index."""

import argparse
import csv
import hashlib
import json
import os
import sqlite3
import struct
import sys
import tempfile
import time
import zlib
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import asdict, dataclass
from itertools import zip_longest
from pathlib import Path, PurePosixPath

# The supported command uses -I, which excludes the script directory from sys.path.
SRC = Path(__file__).resolve().parent
sys.path.insert(0, str(SRC))
import store

NEW = SRC.parent
SOURCE_DIR = "06_output_gpkg_1949_1999"
INDEX_NAME = "CURRENT_REVIEWED_1990_2026_INDEX.json"
LEVELS = ("province", "prefecture", "county")
YEARS = range(1990, 2027)
EXPECTED_ROWS = 120483
TYPE_NAMES = {type(None): "null", int: "integer", float: "real", str: "text", bytes: "blob"}
APPLICATION_ID = 1129595213


def require(condition, message):
    if not condition:
        raise ValueError(message)


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def identifier(name):
    return '"' + name.replace('"', '""') + '"'


def source_open(path):
    for suffix in ("-wal", "-shm", "-journal"):
        require(not Path(str(path) + suffix).exists(), f"Source has an active sidecar: {path.name}")
    conn = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return closing(conn)


class Sources:
    def __init__(self, root, expected_index_sha256=None):
        self.root = Path(root).resolve(strict=True)
        self.directory = self.root / SOURCE_DIR
        self.index_path = self.directory / INDEX_NAME
        require(self.directory.resolve(strict=True) == self.directory
                and self.index_path.resolve(strict=True) == self.index_path,
                "Canonical 06 or its index is redirected")
        raw = self.index_path.read_bytes()
        self.index_sha256 = hashlib.sha256(raw).hexdigest()
        if expected_index_sha256 is not None:
            require(self.index_sha256 == expected_index_sha256.lower(), "Unified index SHA-256 mismatch")
        self.checked = {self.index_path: self.index_sha256}
        self.index = json.loads(raw)

    def verify(self, binding):
        parts = PurePosixPath(binding["path"].replace("\\", "/")).parts
        require(parts.count(SOURCE_DIR) == 1, f"No unique canonical 06 binding: {binding['path']}")
        relative = parts[parts.index(SOURCE_DIR):]
        require(len(relative) > 1 and all(p != ".." and ":" not in p for p in relative),
                f"Invalid canonical 06 binding: {binding['path']}")
        path = self.root.joinpath(*relative).resolve(strict=True)
        require(path.is_relative_to(self.directory), f"Outside canonical 06: {path}")
        expected_hash = binding["sha256"]
        actual = self.checked.get(path)
        if actual is None:
            actual = digest(path)
            self.checked[path] = actual
        require(actual == expected_hash, f"Source SHA-256 mismatch: {path.relative_to(self.root)}")
        return path

    def verify_preimages(self):
        for path, before in self.checked.items():
            require(digest(path) == before, f"Source changed during import: {path.relative_to(self.root)}")

    def layers(self):
        manifest = self.index
        require(manifest["schema"] == "CANONICAL_06_RESEARCH_MIRROR_INDEX_1990_2026_V1",
                "Unexpected unified index schema")
        require(manifest["year_count"] == len(YEARS) and manifest["layer_count"] == 111,
                "Unexpected unified index scope")
        require([entry["year"] for entry in manifest["years"]] == list(YEARS),
                "Snapshot years are missing, duplicate, or out of order")
        total = 0
        for entry in manifest["years"]:
            year = entry["year"]
            snapshot = entry["snapshot"]
            require(snapshot == f"{year}-01-01 00:00:00", f"Unexpected snapshot timing: {year}")
            self.verify(entry["annual_document_binding"])
            by_level = {row["level"]: row for row in entry["layers"]}
            require(len(entry["layers"]) == 3 and set(by_level) == set(LEVELS),
                    f"Unexpected layer set: {year}")
            for level in LEVELS:
                record = by_level[level]
                require(record["year"] == year, f"Layer year mismatch: {year}, {level}")
                binding = record["canonical_output_binding"]
                path = self.verify(binding)
                require(path.parent == self.directory / str(year) and path.name == f"T{year}_{level}.gpkg",
                        f"Unexpected layer bound to {year}/{level}: {path.name}")
                total += binding["stored_count"]
                yield year, level, snapshot, path, binding
        require(total == EXPECTED_ROWS, f"Unexpected index row count: {total}")


class Attributes:
    def __init__(self):
        self.values = {}
        self.value_rows = []
        self.vectors = {}
        self.types = Counter()
        self.literal_bytes = 0
        self.row_zlib_bytes = 0
        self.vector_bytes = 0
        self.dictionary_payload_bytes = 0

    def value_id(self, value):
        key = typed_key(value)
        value_id = self.values.get(key)
        if value_id is None:
            value_id = len(self.values) + 1
            self.values[key] = value_id
            self.value_rows.append((value_id, value))
            if isinstance(value, str):
                self.dictionary_payload_bytes += len(value.encode())
            elif isinstance(value, bytes):
                self.dictionary_payload_bytes += len(value)
            elif value is not None:
                self.dictionary_payload_bytes += 8
        return value_id

    def add(self, values, native_year, event_value):
        with_year = (*values, native_year)
        literal = json.dumps(with_year, ensure_ascii=False, separators=(",", ":"),
                             default=lambda value: {"hex": value.hex()}).encode()
        self.literal_bytes += len(literal)
        self.row_zlib_bytes += len(zlib.compress(literal, 1))
        self.types.update(TYPE_NAMES[type(value)] for value in with_year)
        vector = store._encode_vector(self.value_id(value) for value in values)
        vector_id = self.vectors.get(vector)
        if vector_id is None:
            vector_id = len(self.vectors) + 1
            self.vectors[vector] = vector_id
            self.vector_bytes += len(vector)
        event_id = self.value_id(event_value) if event_value else None
        return vector_id, self.value_id(native_year), event_id

    def write(self, conn):
        conn.executemany("INSERT INTO attribute_value VALUES (?, ?)", self.value_rows)
        conn.executemany("INSERT INTO attribute_vector VALUES (?, ?)",
                         ((i, vector) for vector, i in self.vectors.items()))


def typed_key(value):
    kind = type(value)
    return kind, struct.pack(">d", value) if kind is float else value


@dataclass(slots=True)
class StagedFeature:
    identity_row: dict
    layer_id: int
    geometry_id: str | None
    vector_id: int
    year_value_id: int
    event_value_id: int | None


@dataclass(slots=True)
class StagedLayer:
    layer_id: int
    year: int
    level: str
    snapshot: str
    path: Path
    binding: dict
    table_sql: str
    gpkg_contents: dict
    spatial_ref_sys: dict
    geometry_spec: dict
    columns: list
    fid_column: str
    year_column: str
    source_count: int = 0
    geometry_bytes: int = 0
    null_geometries: int = 0

    @property
    def relative_path(self):
        return f"{SOURCE_DIR}/{self.year}/{self.path.name}"


def inspect_layer(layer_id, year, level, snapshot, path, binding, conn):
    table = binding["layer"]
    contents_rows = conn.execute("SELECT * FROM gpkg_contents WHERE data_type = 'features'").fetchall()
    specs = conn.execute("SELECT * FROM gpkg_geometry_columns").fetchall()
    require([row["table_name"] for row in contents_rows] == [table]
            and [row["table_name"] for row in specs] == [table], f"Feature table mismatch: {path.name}")
    contents, spec = dict(contents_rows[0]), dict(specs[0])
    srs_id = spec["srs_id"]
    srs = conn.execute("SELECT * FROM gpkg_spatial_ref_sys WHERE srs_id = ?", (srs_id,)).fetchone()
    require(srs is not None and srs_id == contents["srs_id"] == 4326
            and srs["organization"].upper() == "EPSG" and srs["organization_coordsys_id"] == 4326
            and srs["definition"], f"SRS mismatch: {path.name}")
    require((spec["geometry_type_name"], spec["z"], spec["m"]) == ("MULTIPOLYGON", 0, 0),
            f"Unexpected geometry type or dimensions: {path.name}")
    table_sql = conn.execute("SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = ?",
                             (table,)).fetchone()[0]
    columns = []
    for row in conn.execute("SELECT * FROM pragma_table_xinfo(?) ORDER BY cid", (table,)):
        require(row["hidden"] == 0, f"Unsupported generated/hidden source column: {path.name}")
        columns.append({"ordinal": row["cid"], "name": row["name"], "declared_type": row["type"],
                        "notnull": row["notnull"], "default_value": row["dflt_value"], "pk": row["pk"],
                        "is_geometry": int(row["name"] == spec["column_name"])})
    pk = [row for row in columns if row["pk"]]
    names = {row["name"] for row in columns}
    require(len(pk) == 1 and pk[0]["declared_type"].upper() == "INTEGER"
            and {spec["column_name"], "year"} <= names, f"Missing geometry/FID/year: {path.name}")
    layer = StagedLayer(layer_id, year, level, snapshot, path, binding, table_sql, contents,
                        dict(srs), spec, columns, pk[0]["name"], "year")
    count = conn.execute(f"SELECT count(*) FROM {identifier(table)}").fetchone()[0]
    require(count == binding["stored_count"], f"Source row count mismatch: {path.name}")
    return layer


def source_rows(conn, layer):
    fields = ", ".join(identifier(row["name"]) for row in layer.columns)
    return conn.execute(f"SELECT {fields} FROM {identifier(layer.binding['layer'])} "
                        f"ORDER BY {identifier(layer.fid_column)}")


def write_layer(conn, layer):
    spec = layer.geometry_spec
    conn.execute("INSERT INTO layer VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (layer.layer_id, layer.year, layer.level, layer.binding["layer"], layer.relative_path,
                  layer.binding["sha256"], layer.binding["stored_count"], spec["column_name"],
                  spec["geometry_type_name"], spec["srs_id"], spec["z"], spec["m"], layer.table_sql,
                  compact_json(layer.gpkg_contents), compact_json(layer.spatial_ref_sys)))
    conn.executemany("INSERT INTO layer_column VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
        (layer.layer_id, col["ordinal"], col["name"], col["declared_type"], col["notnull"],
         col["default_value"], col["pk"], col["is_geometry"]) for col in layer.columns))


def identity_input(level, year, fid, row):
    if level == "province":
        code, name, kind = row.get("省级码"), row.get("省"), row.get("省类型")
        parent_code = None
    elif level == "prefecture":
        code, name, kind = row.get("区划码"), row.get("地名"), row.get("地级类")
        parent_code = row.get("省级码")
    else:
        code, name, kind = row.get("区划码"), row.get("地名"), row.get("县级类")
        parent_code = row.get("地级码")
    native_key = row.get("R6_PSEUDO_KEY") or row.get("pseudo_key") or row.get("rc_key")
    return {"year": year, "level": level, "fid": fid, "code": code, "name": name, "kind": kind,
            "parent_code": parent_code, "parent_fid": None, "province_code": row.get("省级码"),
            "parent_kind": row.get("地级类") if level == "county" else row.get("省级类"),
            "native_key": native_key}


def link_parents(staged, carrier_keys):
    """Index a parent FID only for an unambiguous declared code of an administrative unit."""
    matches = defaultdict(list)
    for item in staged:
        r = item.identity_row
        if r["level"] != "county" and r["code"]:
            matches[(r["year"], r["level"], r["code"])].append(r["fid"])
    for item in staged:
        r = item.identity_row
        parent_level = {"county": "prefecture", "prefecture": "province"}.get(r["level"])
        parents = matches.get((r["year"], parent_level, r["parent_code"]), ())
        if len(parents) == 1 and (r["year"], parent_level, parents[0]) not in carrier_keys:
            r["parent_fid"] = parents[0]


def save_geometry(conn, layer, geom_blob, known):
    if geom_blob is None:
        layer.null_geometries += 1
        return None
    require(type(geom_blob) is bytes and len(geom_blob) >= 13 and geom_blob[:3] == b"GP\0",
            f"Invalid native GPKG geometry BLOB: {layer.path.name}")
    byte_order = "little" if geom_blob[3] & 1 else "big"
    require(int.from_bytes(geom_blob[4:8], byte_order, signed=True) == layer.geometry_spec["srs_id"],
            f"Geometry BLOB header SRS mismatch: {layer.path.name}")
    layer.geometry_bytes += len(geom_blob)
    key = hashlib.sha256(geom_blob).hexdigest()
    if key not in known:
        conn.execute("INSERT INTO geometry VALUES (?, ?)", (key, geom_blob))
        known.add(key)
    return key


def import_layers(conn, sources):
    store_attributes = Attributes()
    known = set()
    layers, staged = [], []
    for layer_id, (year, level, snapshot, path, binding) in enumerate(sources.layers(), 1):
        if level == LEVELS[0]:
            conn.execute("INSERT INTO snapshot VALUES (?, ?)", (year, snapshot))
        with source_open(path) as source:
            layer = inspect_layer(layer_id, year, level, snapshot, path, binding, source)
            write_layer(conn, layer)
            geom_col = layer.geometry_spec["column_name"]
            vector_columns = [col["name"] for col in layer.columns
                              if col["name"] not in (layer.fid_column, geom_col, layer.year_column)]
            for row in source_rows(source, layer):
                source_row = dict(row)
                fid, native_year = row[layer.fid_column], row[layer.year_column]
                require(type(fid) is int and type(native_year) in (int, str)
                        and str(native_year) == str(year), f"Source FID/year mismatch: {path.name} FID {fid}")
                geometry_id = save_geometry(conn, layer, row[geom_col], known)
                vector, year_value, event = store_attributes.add(
                    tuple(row[name] for name in vector_columns), native_year, source_row.get("沿革事件JSON"))
                staged.append(StagedFeature(identity_input(level, year, fid, source_row), layer_id,
                                            geometry_id, vector, year_value, event))
                layer.source_count += 1
            require(layer.source_count == binding["stored_count"], f"Imported count mismatch: {path.name}")
        layers.append(layer)
        if level == LEVELS[-1]:
            print(f"T{year}: 3 layers, {len(staged)} rows total", flush=True)
    require(len(staged) == EXPECTED_ROWS, f"Unexpected imported row count: {len(staged)}")
    store_attributes.write(conn)
    return layers, staged, store_attributes


def read_identity_registry(conn):
    from identity import Identity, IdentityResult

    require(conn.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID,
            "Previous database is not a CTAmap catalog")
    identities, bindings = {}, {}
    for row in conn.execute(
        "SELECT o.year, o.level, o.source_fid, o.feature_id, o.entity_id, i.identity_binding "
        "FROM observation AS o JOIN feature_identity AS i USING (feature_id)"
    ):
        key = (row["year"], row["level"], row["source_fid"])
        identities[key] = Identity(entity_id=row["entity_id"], feature_id=row["feature_id"])
        if row["identity_binding"] is not None:
            bindings[key] = row["identity_binding"]
    require(identities and len(identities) == conn.execute("SELECT count(*) FROM feature").fetchone()[0],
            "Previous identity registry is incomplete")
    return IdentityResult(identities, (), (), {}, (), bindings)


def write_identity(conn, layers, staged, identity_sha, previous):
    from identity import build_identities

    result = build_identities((item.identity_row for item in staged), previous=previous)
    carriers = {item.to_key for item in result.candidates if item.reason == "coverage_carrier"}
    link_parents(staged, carriers)
    conn.execute("INSERT INTO metadata VALUES ('identity_source_sha256', ?)", (identity_sha,))
    identities = result.identities
    require(len(identities) == len(staged), "Identity result does not cover all annual observations")
    entities = sorted({item.entity_id for item in identities.values()})
    conn.executemany("INSERT INTO entity VALUES (?)", ((entity_id,) for entity_id in entities))
    layer_by_id = {layer.layer_id: layer for layer in layers}
    facts = []
    for item in staged:
        r = item.identity_row
        key = (r["year"], r["level"], r["fid"])
        identity = identities[key]
        conn.execute("INSERT INTO feature VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (identity.feature_id, item.layer_id, r["fid"], identity.entity_id,
                      item.geometry_id, item.vector_id, item.year_value_id))
        conn.execute("INSERT INTO feature_identity VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (identity.feature_id, r["code"], r["name"], r["kind"], r["parent_code"],
                      r["parent_fid"], r["native_key"], int(key in carriers), result.native_keys.get(key)))
        if item.event_value_id is not None:
            layer = layer_by_id[item.layer_id]
            facts.append((f"native:{identity.feature_id}", "snapshot_documentation", layer.relative_path,
                          layer.binding["sha256"], r["fid"], r["year"], identity.feature_id,
                          None, item.event_value_id))
    conn.executemany("INSERT INTO activity_fact VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", facts)
    conn.executemany(
        "INSERT INTO identity_relation(kind,from_feature_id,to_feature_id,from_entity_id,to_entity_id,"
        "source,detail,evidence_status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ((relation.kind, identities[relation.from_key].feature_id, identities[relation.to_key].feature_id,
          relation.from_entity_id, relation.to_entity_id, relation.source,
          relation.detail, relation.evidence_status) for relation in result.relations))
    conn.executemany("INSERT INTO identity_candidate(candidate_json) VALUES (?)",
                     ((compact_json(asdict(candidate)),) for candidate in result.candidates))
    conn.executemany("INSERT INTO identity_continuation VALUES (?, ?, ?, ?, ?)",
                     ((identities[key].feature_id, identities[edge.from_key].feature_id,
                       edge.reason, edge.detail, edge.evidence_status)
                      for key, edge in result.continuations.items()))
    conn.executemany("INSERT INTO identity_revision(feature_id,old_entity_id,entity_id,reason) VALUES (?, ?, ?, ?)",
                     ((identities[change.key].feature_id, change.old_entity_id, change.entity_id, change.reason)
                      for change in result.revisions))


def write_external_facts(conn, sources):
    corrected = sources.index["corrected_event_view"]
    fact_sources = (
        ("corrected_event", corrected["event_table_for_readers"], ",", "year"),
        ("calendar_event", corrected["calendar_table_for_consumer"], ",", "cal_year"),
        ("nonspatial_ledger", sources.index["beihai_nonspatial_ledger"], "\t", "snapshot"),
    )
    for kind, binding, delim, year_field in fact_sources:
        path = sources.verify(binding)
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, delimiter=delim)
            require(year_field in reader.fieldnames, f"No {year_field} in {path.name}")
            for ordinal, row in enumerate(reader, 1):
                year = int(row[year_field][:4])
                if year not in YEARS:
                    continue
                require(None not in row, f"Unexpected columns in {path.name} row {ordinal}")
                conn.execute("INSERT INTO activity_fact VALUES (?, ?, ?, ?, ?, ?, NULL, ?, NULL)",
                             (f"{kind}:{ordinal}", kind, path.relative_to(sources.root).as_posix(),
                              binding["sha256"], ordinal, year, compact_json(row)))


def verify_database(path, layers):
    with closing(store.open_db(path)) as conn:
        require(conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "SQLite integrity check failed")
        require(conn.execute("PRAGMA foreign_key_check").fetchone() is None, "SQLite foreign key check failed")
        totals = {name: conn.execute(f"SELECT count(*) FROM {identifier(name)}").fetchone()[0]
                  for name in ("snapshot", "layer", "feature", "geometry", "entity", "entity_period",
                               "entity_geometry_period", "identity_relation", "identity_candidate",
                               "identity_continuation", "identity_revision", "feature_identity",
                               "attribute_value", "attribute_vector", "revision")}
        require(totals["feature"] == totals["feature_identity"] == EXPECTED_ROWS
                and totals["snapshot"] == 37 and totals["layer"] == 111 and totals["revision"] == 1,
                "Database totals are inconsistent")
        facts = dict(conn.execute("SELECT source_kind, count(*) FROM activity_facts GROUP BY source_kind"))
        layer_receipts = []
        check_rows = 0
        cell_types = Counter()
        for layer in layers:
            columns, records = store.read_layer(conn, layer.year, layer.level, revision=1)
            require(columns == layer.columns, f"Column metadata changed: {layer.path.name}")
            with source_open(layer.path) as source, closing(records):
                for original, record in zip_longest(source_rows(source, layer), records):
                    require(original is not None and record is not None, f"Read-back count mismatch: {layer.path.name}")
                    native = tuple(original)
                    restored = record["values"]
                    if native != restored or any(typed_key(x) != typed_key(y) for x, y in zip(native, restored)
                                                if type(x) is float or type(x) is not type(y)):
                        raise ValueError(f"Native value mismatch: {layer.path.name} FID {record['fid']}")
                    require(len(native) == len(restored), f"Read-back width mismatch: {layer.path.name}")
                    geom = record["geom_blob"]
                    key = hashlib.sha256(geom).hexdigest() if geom is not None else None
                    require(record["geometry_id"] == key, f"Geometry hash mismatch: {layer.path.name}")
                    cell_types.update(TYPE_NAMES[type(value)] for value in restored)
                    check_rows += 1
            layer_receipts.append({"year": layer.year, "level": layer.level, "snapshot": layer.snapshot,
                                   "path": layer.relative_path, "sha256": layer.binding["sha256"],
                                   "layer": layer.binding["layer"], "srs_id": layer.geometry_spec["srs_id"],
                                   "source_rows": layer.source_count, "rows": layer.source_count,
                                   "geometry_bytes": layer.geometry_bytes, "null_geometry_rows": layer.null_geometries})
        require(check_rows == EXPECTED_ROWS, "Incomplete native read-back verification")
        geometry_bytes = conn.execute("SELECT sum(length(geom_blob)) FROM geometry").fetchone()[0]
        return totals, facts, layer_receipts, check_rows, geometry_bytes, dict(cell_types)


def publish_new(source, target):
    if os.name == "nt":
        # Windows rename fails if the target exists and is atomic on the same volume.
        os.rename(source, target)
    else:
        os.link(source, target)
        source.unlink()


def build(source_root, out, expected_index_sha256=None, expected_identity_sha256=None, previous=None):
    final_db = Path(out).resolve()
    default_db = NEW / "data" / "ctamap.sqlite"
    final_qa = NEW / "qa" / "IMPORT.json" if final_db == default_db else final_db.with_suffix(".IMPORT.json")
    require(not final_db.exists() and not final_qa.exists(), "Import targets already exist")
    work = NEW / "build" / "import_snapshots"
    require(all(path.resolve().is_relative_to(NEW) for path in (work, final_db, final_qa)),
            "Import outputs must stay within the new project")
    work.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    final_db.parent.mkdir(parents=True, exist_ok=True)
    final_qa.parent.mkdir(parents=True, exist_ok=True)
    sources = Sources(source_root, expected_index_sha256)
    relative_index = sources.index_path.relative_to(sources.root).as_posix()
    identity_sha = digest(SRC / "identity.py")
    if expected_identity_sha256 is not None:
        require(identity_sha == expected_identity_sha256.lower(), "Identity module SHA-256 mismatch")
    registry, previous_sha = None, None
    if previous is not None:
        previous = Path(previous).resolve(strict=True)
        previous_sha = digest(previous)
        with source_open(previous) as previous_conn:
            registry = read_identity_registry(previous_conn)
        require(digest(previous) == previous_sha, "Previous database changed while reading ID registry")
    with tempfile.TemporaryDirectory(prefix="staging-", dir=work) as scratch:
        draft_db = Path(scratch) / "ctamap.sqlite"
        with closing(sqlite3.connect(draft_db)) as conn:
            conn.execute("PRAGMA cache_size = -65536")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.executescript((SRC / "schema.sql").read_text(encoding="utf-8"))
            with conn:
                conn.executemany("INSERT INTO metadata VALUES (?, ?)", (
                    ("source_index_path", relative_index),
                    ("source_index_sha256", sources.index_sha256),
                    ("properties_codec", "sqlite-typed-value-dictionary/varint-v1"),
                    ("geometry_codec", "native-gpkg-sha256-v1"),
                ))
                if previous_sha is not None:
                    conn.execute("INSERT INTO metadata VALUES ('previous_database_sha256', ?)", (previous_sha,))
                layers, staged, attributes = import_layers(conn, sources)
                require(digest(SRC / "identity.py") == identity_sha, "Identity module changed before assignment")
                write_identity(conn, layers, staged, identity_sha, registry)
                write_external_facts(conn, sources)
            del staged
        print("Checking complete native read-back and SQLite integrity", flush=True)
        totals, facts, layers_report, readback, geometry_bytes, types = verify_database(draft_db, layers)
        sources.verify_preimages()
        require(digest(SRC / "identity.py") == identity_sha, "Identity module changed during import")
        source_bytes = sum(layer.path.stat().st_size for layer in layers)
        raw_geometry_bytes = sum(layer.geometry_bytes for layer in layers)
        result_bytes = draft_db.stat().st_size
        report = {
            "status": "PASS", "base_revision": 1, "elapsed_seconds": round(time.monotonic() - started, 2),
            "source_index": {"path": relative_index, "sha256": sources.index_sha256},
            "preimage_protection": {"open_mode": "read-only immutable", "verified_files": len(sources.checked),
                                    "all_source_sha256_unchanged": True},
            "verification": {"sqlite_integrity_check": "ok", "foreign_key_check": "ok",
                             "exact_source_rows_read_back": readback, "native_storage_classes": types},
            "counts": totals, "activity_facts": facts, "layers": layers_report,
            "identity_source_sha256": identity_sha, "previous_database_sha256": previous_sha,
            "geometry": {"unique": totals["geometry"], "raw_bytes": raw_geometry_bytes,
                         "unique_bytes": geometry_bytes, "saved_bytes": raw_geometry_bytes - geometry_bytes,
                         "saved_pct": round(100 * (1 - geometry_bytes / raw_geometry_bytes), 4)},
            "properties": {"dictionary_values": totals["attribute_value"],
                           "unique_vectors": totals["attribute_vector"], "cell_storage_classes": dict(attributes.types),
                           "dictionary_payload_bytes": attributes.dictionary_payload_bytes,
                           "vector_payload_bytes": attributes.vector_bytes,
                           "raw_json_comparison_bytes": attributes.literal_bytes,
                           "per_row_zlib_comparison_bytes": attributes.row_zlib_bytes},
            "storage": {"source_gpkg_bytes": source_bytes, "portable_sqlite_bytes": result_bytes,
                        "saved_bytes": source_bytes - result_bytes,
                        "saved_pct": round(100 * (1 - result_bytes / source_bytes), 4)},
            "rework": "Replaced independently compressed records with shared typed values and cross-year varint vectors. The native year cell remains separate to preserve storage classes and permit vector reuse.",
        }
        draft_qa = Path(scratch) / "IMPORT.json"
        with draft_qa.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        publish_new(draft_db, final_db)
        publish_new(draft_qa, final_qa)
        print(f"Published {final_db.name}, {result_bytes:,} bytes", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=NEW.parent,
                        help="Project root containing the canonical 06 directory")
    parser.add_argument("--out", type=Path, default=NEW / "data" / "ctamap.sqlite",
                        help="New SQLite file inside the temporal system directory")
    parser.add_argument("--expected-index-sha256", help="Expected SHA-256 of the canonical index")
    parser.add_argument("--expected-identity-sha256", help="Expected SHA-256 of the identity rules")
    parser.add_argument("--previous", type=Path, help="Published SQLite catalog to reuse its registered IDs")
    args = parser.parse_args()
    build(args.source_root, args.out, args.expected_index_sha256, args.expected_identity_sha256, args.previous)
