CREATE TABLE geometries (
  sha256 TEXT PRIMARY KEY CHECK (length(sha256) = 64),
  body TEXT NOT NULL CHECK (length(CAST(body AS BLOB)) <= 65536 AND json_valid(body))
) STRICT;

CREATE TABLE features (
  year INTEGER NOT NULL CHECK (year BETWEEN 1 AND 9999),
  id TEXT NOT NULL CHECK (length(id) = 36),
  province_code TEXT NOT NULL,
  properties TEXT NOT NULL CHECK (json_valid(properties) AND length(CAST(properties AS BLOB)) <= 16384),
  dataset TEXT NOT NULL,
  source_sha256 TEXT NOT NULL CHECK (length(source_sha256) = 64),
  baseline_sha256 TEXT NOT NULL CHECK (length(baseline_sha256) = 64),
  geometry_sha256 TEXT NOT NULL REFERENCES geometries(sha256),
  PRIMARY KEY (year, id)
) STRICT;
CREATE INDEX features_province ON features (year, province_code, id);

CREATE TABLE proposals (
  id TEXT PRIMARY KEY,
  year INTEGER NOT NULL,
  feature_id TEXT NOT NULL,
  author_hash TEXT NOT NULL CHECK (length(author_hash) = 64),
  base_version INTEGER NOT NULL,
  geometry_sha256 TEXT NOT NULL REFERENCES geometries(sha256),
  title TEXT NOT NULL,
  note TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('draft', 'pending', 'rejected', 'accepted')),
  revision INTEGER NOT NULL CHECK (revision BETWEEN 1 AND 1000),
  accepted_version INTEGER,
  rejection_reason TEXT,
  last_action TEXT NOT NULL CHECK (last_action IN ('created', 'updated', 'submitted', 'rejected', 'accepted')),
  last_actor TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  CHECK ((status = 'accepted') = (accepted_version IS NOT NULL)),
  CHECK ((status = 'rejected') = (rejection_reason IS NOT NULL)),
  FOREIGN KEY (year, feature_id, base_version) REFERENCES versions(year, feature_id, version)
) STRICT;
CREATE INDEX proposals_year ON proposals (year);
CREATE INDEX proposals_feature ON proposals (year, feature_id);

CREATE TABLE versions (
  year INTEGER NOT NULL,
  feature_id TEXT NOT NULL,
  version INTEGER NOT NULL CHECK (version >= 1),
  geometry_sha256 TEXT NOT NULL REFERENCES geometries(sha256),
  proposal_id TEXT UNIQUE REFERENCES proposals(id),
  note TEXT,
  actor TEXT,
  created_at TEXT NOT NULL,
  CHECK ((version = 1) = (proposal_id IS NULL)),
  PRIMARY KEY (year, feature_id, version),
  FOREIGN KEY (year, feature_id) REFERENCES features(year, id)
) STRICT;

CREATE TABLE proposal_events (
  proposal_id TEXT NOT NULL REFERENCES proposals(id),
  revision INTEGER NOT NULL,
  action TEXT NOT NULL,
  status TEXT NOT NULL,
  base_version INTEGER NOT NULL,
  geometry_sha256 TEXT NOT NULL REFERENCES geometries(sha256),
  title TEXT NOT NULL,
  note TEXT NOT NULL,
  reason TEXT,
  accepted_version INTEGER,
  actor TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (proposal_id, revision)
) STRICT;
CREATE INDEX versions_geometry ON versions(geometry_sha256);
CREATE INDEX events_geometry ON proposal_events(geometry_sha256);

CREATE TABLE rate_limits (
  scope TEXT NOT NULL,
  subject TEXT NOT NULL,
  window INTEGER NOT NULL,
  count INTEGER NOT NULL CHECK (count > 0),
  PRIMARY KEY (scope, subject, window)
) STRICT;
CREATE INDEX rate_limits_window ON rate_limits(window);

CREATE TRIGGER features_seed_version AFTER INSERT ON features BEGIN
  INSERT INTO versions (year, feature_id, version, geometry_sha256, created_at)
  VALUES (NEW.year, NEW.id, 1, NEW.geometry_sha256, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'));
END;

CREATE TRIGGER proposals_created AFTER INSERT ON proposals BEGIN
  SELECT RAISE(ABORT, 'invalid initial proposal') WHERE NEW.status <> 'draft' OR NEW.revision <> 1
    OR NEW.last_action <> 'created' OR NEW.last_actor <> 'author';
  INSERT INTO proposal_events VALUES (NEW.id, NEW.revision, NEW.last_action, NEW.status, NEW.base_version,
    NEW.geometry_sha256, NEW.title, NEW.note, NEW.rejection_reason, NEW.accepted_version, NEW.last_actor, NEW.updated_at);
END;

CREATE TRIGGER proposals_transition BEFORE UPDATE ON proposals BEGIN
  SELECT RAISE(ABORT, 'invalid proposal revision') WHERE NEW.revision <> OLD.revision + 1
    OR NEW.id <> OLD.id OR NEW.year <> OLD.year OR NEW.feature_id <> OLD.feature_id
    OR NEW.author_hash <> OLD.author_hash OR NEW.created_at <> OLD.created_at;
  SELECT RAISE(ABORT, 'invalid proposal transition') WHERE NOT (
    (NEW.last_action = 'updated' AND OLD.status IN ('draft', 'pending', 'rejected') AND NEW.status = OLD.status AND NEW.last_actor = 'author') OR
    (NEW.last_action = 'submitted' AND OLD.status IN ('draft', 'rejected') AND NEW.status = 'pending' AND NEW.last_actor = 'author') OR
    (NEW.last_action = 'rejected' AND OLD.status = 'pending' AND NEW.status = 'rejected' AND NEW.last_actor LIKE 'maintainer:%') OR
    (NEW.last_action = 'accepted' AND OLD.status = 'pending' AND NEW.status = 'accepted' AND NEW.last_actor LIKE 'maintainer:%')
  );
  SELECT RAISE(ABORT, 'reviewed proposal content changed') WHERE NEW.last_action <> 'updated' AND (
    NEW.base_version <> OLD.base_version OR NEW.geometry_sha256 <> OLD.geometry_sha256 OR
    NEW.title <> OLD.title OR NEW.note <> OLD.note
  );
  SELECT RAISE(ABORT, 'stale or unchanged proposal') WHERE NEW.last_action IN ('submitted', 'accepted') AND (
    NEW.base_version <> (SELECT max(version) FROM versions WHERE year = NEW.year AND feature_id = NEW.feature_id) OR
    NEW.geometry_sha256 = (SELECT geometry_sha256 FROM versions WHERE year = NEW.year AND feature_id = NEW.feature_id AND version = NEW.base_version) OR
    (NEW.last_action = 'accepted' AND NEW.accepted_version <> NEW.base_version + 1)
  );
END;

CREATE TRIGGER proposals_changed AFTER UPDATE ON proposals BEGIN
  INSERT INTO versions (year, feature_id, version, geometry_sha256, proposal_id, note, actor, created_at)
  SELECT NEW.year, NEW.feature_id, NEW.accepted_version, NEW.geometry_sha256, NEW.id, NEW.note, NEW.last_actor, NEW.updated_at
  WHERE NEW.last_action = 'accepted';
  INSERT INTO proposal_events VALUES (NEW.id, NEW.revision, NEW.last_action, NEW.status, NEW.base_version,
    NEW.geometry_sha256, NEW.title, NEW.note, NEW.rejection_reason, NEW.accepted_version, NEW.last_actor, NEW.updated_at);
END;

CREATE TRIGGER features_no_update BEFORE UPDATE ON features BEGIN SELECT RAISE(ABORT, 'immutable baseline'); END;
CREATE TRIGGER features_no_delete BEFORE DELETE ON features BEGIN SELECT RAISE(ABORT, 'immutable baseline'); END;
CREATE TRIGGER versions_no_update BEFORE UPDATE ON versions BEGIN SELECT RAISE(ABORT, 'immutable version'); END;
CREATE TRIGGER versions_no_delete BEFORE DELETE ON versions BEGIN SELECT RAISE(ABORT, 'immutable version'); END;
CREATE TRIGGER events_no_update BEFORE UPDATE ON proposal_events BEGIN SELECT RAISE(ABORT, 'immutable event'); END;
CREATE TRIGGER events_no_delete BEFORE DELETE ON proposal_events BEGIN SELECT RAISE(ABORT, 'immutable event'); END;
CREATE TRIGGER geometries_no_update BEFORE UPDATE ON geometries BEGIN SELECT RAISE(ABORT, 'immutable geometry'); END;
