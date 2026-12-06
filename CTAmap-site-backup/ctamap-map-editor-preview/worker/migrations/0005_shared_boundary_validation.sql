CREATE VIEW geometry_bounding_boxes AS
SELECT g.sha256,
  min(json_extract(point.value, '$[0]')) AS west,
  min(json_extract(point.value, '$[1]')) AS south,
  max(json_extract(point.value, '$[0]')) AS east,
  max(json_extract(point.value, '$[1]')) AS north
FROM geometries g JOIN json_tree(g.body, '$.coordinates') point
WHERE point.type = 'array' AND json_type(point.value, '$[0]') IN ('real', 'integer')
GROUP BY g.sha256;

CREATE TABLE current_boundary_bounds (
  year INTEGER NOT NULL,
  feature_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  west REAL NOT NULL,
  south REAL NOT NULL,
  east REAL NOT NULL,
  north REAL NOT NULL,
  PRIMARY KEY (year, feature_id),
  FOREIGN KEY (year, feature_id, version) REFERENCES versions (year, feature_id, version)
) STRICT;

CREATE INDEX current_boundary_bounds_by_year_west ON current_boundary_bounds (year, west);

CREATE TABLE boundary_validation_years (
  year INTEGER PRIMARY KEY,
  revision INTEGER NOT NULL
) STRICT;

INSERT INTO current_boundary_bounds
SELECT v.year, v.feature_id, v.version, b.west, b.south, b.east, b.north
FROM versions v JOIN geometry_bounding_boxes b ON b.sha256 = v.geometry_sha256
WHERE v.version = (SELECT max(version) FROM versions WHERE year = v.year AND feature_id = v.feature_id);

INSERT INTO boundary_validation_years (year, revision)
SELECT DISTINCT year, 1 FROM versions;

CREATE TRIGGER versions_refresh_boundary_validation AFTER INSERT ON versions BEGIN
  INSERT INTO current_boundary_bounds (year, feature_id, version, west, south, east, north)
  SELECT NEW.year, NEW.feature_id, NEW.version, west, south, east, north
  FROM geometry_bounding_boxes WHERE sha256 = NEW.geometry_sha256
  ON CONFLICT (year, feature_id) DO UPDATE SET version = excluded.version, west = excluded.west,
    south = excluded.south, east = excluded.east, north = excluded.north
  WHERE current_boundary_bounds.version < excluded.version;

  INSERT INTO boundary_validation_years (year, revision) VALUES (NEW.year, 1)
  ON CONFLICT (year) DO UPDATE SET revision = boundary_validation_years.revision + 1;
END;
