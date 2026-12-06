PRAGMA application_id = 1129595213;
PRAGMA user_version = 1;
PRAGMA foreign_keys = ON;

CREATE TABLE metadata (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE snapshot (
    year INTEGER PRIMARY KEY,
    snapshot TEXT NOT NULL UNIQUE
);

CREATE TABLE layer (
    layer_id INTEGER PRIMARY KEY,
    year INTEGER NOT NULL REFERENCES snapshot(year),
    level TEXT NOT NULL CHECK (level IN ('province', 'prefecture', 'county')),
    layer_name TEXT NOT NULL,
    source_path TEXT NOT NULL,
    source_sha256 TEXT NOT NULL CHECK (length(source_sha256) = 64),
    row_count INTEGER NOT NULL CHECK (row_count >= 0),
    geometry_column TEXT NOT NULL,
    geometry_type TEXT NOT NULL,
    srs_id INTEGER NOT NULL,
    z INTEGER NOT NULL,
    m INTEGER NOT NULL,
    create_sql TEXT NOT NULL,
    gpkg_contents_json TEXT NOT NULL,
    spatial_ref_sys_json TEXT NOT NULL,
    UNIQUE (year, level)
);

CREATE TABLE layer_column (
    layer_id INTEGER NOT NULL REFERENCES layer(layer_id),
    ordinal INTEGER NOT NULL,
    name TEXT NOT NULL,
    declared_type TEXT NOT NULL,
    "notnull" INTEGER NOT NULL,
    default_value TEXT,
    pk INTEGER NOT NULL,
    is_geometry INTEGER NOT NULL CHECK (is_geometry IN (0, 1)),
    PRIMARY KEY (layer_id, ordinal),
    UNIQUE (layer_id, name)
) WITHOUT ROWID;

CREATE TABLE geometry (
    geometry_id TEXT PRIMARY KEY CHECK (length(geometry_id) = 64),
    geom_blob BLOB NOT NULL CHECK (typeof(geom_blob) = 'blob')
);

-- No declared affinity. Each cell retains its SQLite storage class.
CREATE TABLE attribute_value (
    value_id INTEGER PRIMARY KEY,
    value
);

-- Ordered unsigned varints into attribute_value. Per-layer column order supplies the names.
CREATE TABLE attribute_vector (
    vector_id INTEGER PRIMARY KEY,
    cell_ids BLOB NOT NULL
);

CREATE TABLE entity (
    entity_id TEXT PRIMARY KEY
) WITHOUT ROWID;

CREATE TABLE feature (
    feature_id TEXT PRIMARY KEY,
    layer_id INTEGER NOT NULL REFERENCES layer(layer_id),
    source_fid INTEGER NOT NULL,
    entity_id TEXT NOT NULL REFERENCES entity(entity_id),
    geometry_id TEXT REFERENCES geometry(geometry_id),
    vector_id INTEGER NOT NULL REFERENCES attribute_vector(vector_id),
    year_value_id INTEGER NOT NULL REFERENCES attribute_value(value_id),
    UNIQUE (layer_id, source_fid),
    UNIQUE (layer_id, entity_id)
);
CREATE INDEX feature_by_entity ON feature(entity_id, layer_id);

CREATE TABLE feature_identity (
    feature_id TEXT PRIMARY KEY REFERENCES feature(feature_id),
    code TEXT,
    name TEXT,
    kind TEXT,
    parent_code TEXT,
    parent_fid INTEGER,
    native_key TEXT,
    is_carrier INTEGER NOT NULL CHECK (is_carrier IN (0, 1)),
    identity_binding TEXT
) WITHOUT ROWID;
CREATE INDEX feature_identity_by_code ON feature_identity(code);
CREATE INDEX feature_identity_by_name ON feature_identity(name);

CREATE VIEW observation AS
SELECT f.feature_id, f.entity_id, l.year, l.level, s.snapshot,
       f.source_fid, f.geometry_id, f.layer_id
FROM feature AS f JOIN layer AS l USING (layer_id) JOIN snapshot AS s USING (year);

CREATE VIEW entity_period AS
WITH numbered AS (
    SELECT *, year - row_number() OVER (PARTITION BY entity_id, level ORDER BY year) AS period
    FROM observation
)
SELECT entity_id, level, min(year) AS start_year, max(year) AS end_year,
       min(snapshot) AS first_snapshot, max(snapshot) AS last_snapshot, count(*) AS observations
FROM numbered GROUP BY entity_id, level, period;

CREATE VIEW entity_geometry_period AS
WITH numbered AS (
    SELECT *, year - row_number() OVER (
        PARTITION BY entity_id, level, geometry_id ORDER BY year
    ) AS period
    FROM observation
)
SELECT entity_id, level, geometry_id, min(year) AS start_year, max(year) AS end_year,
       min(snapshot) AS first_snapshot, max(snapshot) AS last_snapshot, count(*) AS observations
FROM numbered GROUP BY entity_id, level, geometry_id, period;

CREATE TABLE identity_relation (
    relation_id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    from_feature_id TEXT REFERENCES feature(feature_id),
    to_feature_id TEXT REFERENCES feature(feature_id),
    from_entity_id TEXT REFERENCES entity(entity_id),
    to_entity_id TEXT REFERENCES entity(entity_id),
    source TEXT NOT NULL,
    detail TEXT NOT NULL,
    evidence_status TEXT NOT NULL
);
CREATE INDEX identity_relation_from ON identity_relation(from_entity_id);
CREATE INDEX identity_relation_to ON identity_relation(to_entity_id);

CREATE TABLE identity_candidate (
    candidate_id INTEGER PRIMARY KEY,
    candidate_json TEXT NOT NULL
);

CREATE TABLE identity_continuation (
    to_feature_id TEXT PRIMARY KEY REFERENCES feature(feature_id),
    from_feature_id TEXT NOT NULL REFERENCES feature(feature_id),
    reason TEXT NOT NULL,
    detail TEXT NOT NULL,
    evidence_status TEXT NOT NULL
) WITHOUT ROWID;
CREATE INDEX identity_continuation_from ON identity_continuation(from_feature_id);

CREATE TABLE identity_revision (
    identity_revision_id INTEGER PRIMARY KEY,
    feature_id TEXT NOT NULL REFERENCES feature(feature_id),
    old_entity_id TEXT NOT NULL,
    entity_id TEXT NOT NULL REFERENCES entity(entity_id),
    reason TEXT NOT NULL
);

CREATE TABLE activity_fact (
    fact_id TEXT PRIMARY KEY,
    source_kind TEXT NOT NULL,
    source_path TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    source_ordinal INTEGER NOT NULL,
    fact_year INTEGER NOT NULL,
    feature_id TEXT REFERENCES feature(feature_id),
    payload_json TEXT,
    payload_value_id INTEGER REFERENCES attribute_value(value_id),
    CHECK ((payload_json IS NOT NULL) <> (payload_value_id IS NOT NULL))
) WITHOUT ROWID;
CREATE INDEX activity_fact_by_feature ON activity_fact(feature_id);
CREATE INDEX activity_fact_by_year ON activity_fact(fact_year, source_kind);

CREATE VIEW activity_facts AS
SELECT f.fact_id, f.source_kind, f.source_path, f.source_sha256, f.source_ordinal,
       f.fact_year, f.feature_id, coalesce(f.payload_json, a.value) AS payload_json
FROM activity_fact AS f LEFT JOIN attribute_value AS a ON a.value_id = f.payload_value_id;

CREATE TABLE revision (
    revision_id INTEGER PRIMARY KEY,
    parent_revision INTEGER REFERENCES revision(revision_id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    message TEXT,
    CHECK ((revision_id = 1 AND parent_revision IS NULL)
        OR (revision_id > 1 AND parent_revision IS NOT NULL AND parent_revision < revision_id))
);

CREATE TABLE feature_override (
    revision_id INTEGER NOT NULL REFERENCES revision(revision_id) CHECK (revision_id > 1),
    feature_id TEXT NOT NULL REFERENCES feature(feature_id),
    properties_json TEXT CHECK (properties_json IS NULL OR json_valid(properties_json)),
    geometry_id TEXT REFERENCES geometry(geometry_id),
    PRIMARY KEY (revision_id, feature_id),
    CHECK (properties_json IS NOT NULL OR geometry_id IS NOT NULL)
) WITHOUT ROWID;
CREATE INDEX feature_override_by_feature ON feature_override(feature_id, revision_id);

INSERT INTO revision(revision_id, message) VALUES (1, 'T1990–T2026 canonical 06 snapshots');
