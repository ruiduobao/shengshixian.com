CREATE INDEX features_by_province ON features (province_code, year, id);

CREATE TABLE baseline_sources (
  dataset TEXT NOT NULL,
  source_sha256 TEXT NOT NULL CHECK (length(source_sha256) = 64),
  metadata TEXT NOT NULL CHECK (json_valid(metadata) AND length(CAST(metadata AS BLOB)) <= 16384),
  PRIMARY KEY (dataset, source_sha256)
) STRICT;

CREATE TRIGGER baseline_sources_no_update BEFORE UPDATE ON baseline_sources BEGIN SELECT RAISE(ABORT, 'immutable source metadata'); END;
CREATE TRIGGER baseline_sources_no_delete BEFORE DELETE ON baseline_sources BEGIN SELECT RAISE(ABORT, 'immutable source metadata'); END;
