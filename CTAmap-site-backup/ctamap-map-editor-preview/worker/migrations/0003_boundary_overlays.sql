CREATE TABLE boundary_scopes (
  year INTEGER NOT NULL,
  province_code TEXT NOT NULL,
  shard_sha256 TEXT,
  feature_count INTEGER NOT NULL CHECK (feature_count > 0),
  revision TEXT NOT NULL,
  PRIMARY KEY (year, province_code)
) STRICT;

CREATE TABLE accepted_boundaries (
  year INTEGER NOT NULL,
  province_code TEXT NOT NULL,
  feature_id TEXT NOT NULL,
  version INTEGER NOT NULL CHECK (version > 1),
  PRIMARY KEY (year, province_code, feature_id),
  FOREIGN KEY (year, province_code) REFERENCES boundary_scopes (year, province_code),
  FOREIGN KEY (year, feature_id, version) REFERENCES versions (year, feature_id, version)
) STRICT;

INSERT INTO boundary_scopes (year, province_code, shard_sha256, feature_count, revision)
SELECT year, province_code,
  CASE WHEN min(source_sha256) = max(source_sha256) THEN min(source_sha256) END,
  count(*), lower(hex(randomblob(16)))
FROM features GROUP BY year, province_code;

INSERT INTO accepted_boundaries (year, province_code, feature_id, version)
SELECT v.year, f.province_code, v.feature_id, max(v.version)
FROM versions v JOIN features f ON f.year = v.year AND f.id = v.feature_id
WHERE v.proposal_id IS NOT NULL GROUP BY v.year, f.province_code, v.feature_id;

CREATE TRIGGER features_track_boundary_scope AFTER INSERT ON features BEGIN
  INSERT INTO boundary_scopes (year, province_code, shard_sha256, feature_count, revision)
  VALUES (NEW.year, NEW.province_code, NEW.source_sha256, 1, lower(hex(randomblob(16))))
  ON CONFLICT (year, province_code) DO UPDATE SET
    shard_sha256 = CASE WHEN boundary_scopes.shard_sha256 = excluded.shard_sha256 THEN excluded.shard_sha256 END,
    feature_count = boundary_scopes.feature_count + 1,
    revision = excluded.revision;
END;

CREATE TRIGGER versions_track_accepted_boundary AFTER INSERT ON versions WHEN NEW.proposal_id IS NOT NULL BEGIN
  INSERT INTO accepted_boundaries (year, province_code, feature_id, version)
  SELECT NEW.year, province_code, NEW.feature_id, NEW.version
  FROM features WHERE year = NEW.year AND id = NEW.feature_id
  ON CONFLICT (year, province_code, feature_id) DO UPDATE SET version = excluded.version
  WHERE accepted_boundaries.version < excluded.version;

  UPDATE boundary_scopes SET revision = lower(hex(randomblob(16)))
  WHERE year = NEW.year AND province_code = (
    SELECT province_code FROM features WHERE year = NEW.year AND id = NEW.feature_id
  );
END;
