-- Standalone collaboration schema. Cloudflare Access identities do not require
-- account tables. Legacy editor sessions are optional and require the existing
-- editor-managed users(id, role, disabled) and sessions(hash, user_id,
-- expires_at) columns in this same database; this file does not create or
-- migrate those tables. No editor account migration is bundled here.
-- Existing same-named collaboration objects must already have compatible
-- definitions: IF NOT EXISTS preserves them and is not a schema upgrade.
-- Apply cloud/migrations/001_upgrade_review_triggers.sql,
-- cloud/migrations/002_upgrade_review_identity.sql,
-- cloud/migrations/003_upgrade_clues.sql and
-- cloud/migrations/004_upgrade_public_clues.sql to upgrade an existing D1
-- database in place without losing rows.
-- These names deliberately do not collide with the editor's proposal tables.
-- Append-only mapping from provider-scoped account IDs (github:<sha256>) to
-- verified email identity keys (email:<sha256>) for independent review.
CREATE TABLE IF NOT EXISTS review_identity_keys (
  account_id TEXT NOT NULL, identity_key TEXT NOT NULL,
  PRIMARY KEY(account_id, identity_key)
);
CREATE TRIGGER IF NOT EXISTS review_identity_keys_no_update BEFORE UPDATE ON review_identity_keys BEGIN SELECT RAISE(ABORT,'immutable identity key'); END;
CREATE TRIGGER IF NOT EXISTS review_identity_keys_no_delete BEFORE DELETE ON review_identity_keys BEGIN SELECT RAISE(ABORT,'immutable identity key'); END;
CREATE TABLE IF NOT EXISTS web_proposals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner TEXT NOT NULL, year INTEGER NOT NULL, level TEXT NOT NULL,
  province TEXT NOT NULL, feature_id TEXT NOT NULL, name TEXT NOT NULL,
  field TEXT NOT NULL, old_value TEXT, new_value TEXT NOT NULL,
  reason TEXT NOT NULL, source TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','accepted','rejected')),
  version INTEGER NOT NULL DEFAULT 0, dedupe_key TEXT NOT NULL,
  created_at TEXT NOT NULL, review_reason TEXT, reviewed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS web_pending_unique ON web_proposals(owner,dedupe_key) WHERE status='pending';
CREATE INDEX IF NOT EXISTS web_proposals_owner ON web_proposals(owner,id DESC);
CREATE INDEX IF NOT EXISTS web_proposals_status ON web_proposals(status,id DESC);
CREATE TABLE IF NOT EXISTS web_review_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  proposal_id INTEGER NOT NULL REFERENCES web_proposals(id), actor TEXT NOT NULL,
  request_id TEXT, request_hash TEXT NOT NULL,
  action TEXT NOT NULL CHECK(action IN ('accept','reject','revert')),
  expected_version INTEGER NOT NULL, previous_status TEXT NOT NULL,
  new_status TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL,
  UNIQUE(actor,request_id)
);
CREATE TRIGGER IF NOT EXISTS web_review_check BEFORE INSERT ON web_review_events BEGIN
  SELECT CASE WHEN EXISTS (
    SELECT 1 FROM web_proposals p WHERE p.id=NEW.proposal_id AND (
      p.owner=NEW.actor
      OR (p.owner LIKE 'github:%' AND NOT EXISTS (SELECT 1 FROM review_identity_keys k WHERE k.account_id=p.owner))
      OR (NEW.actor LIKE 'github:%' AND NOT EXISTS (SELECT 1 FROM review_identity_keys k WHERE k.account_id=NEW.actor))
      OR EXISTS (SELECT 1 FROM review_identity_keys a JOIN review_identity_keys b ON b.identity_key=a.identity_key
                 WHERE a.account_id=p.owner AND b.account_id=NEW.actor)
      OR (p.owner LIKE 'email:%' AND EXISTS (SELECT 1 FROM review_identity_keys b WHERE b.account_id=NEW.actor AND b.identity_key=p.owner))
      OR (NEW.actor LIKE 'email:%' AND EXISTS (SELECT 1 FROM review_identity_keys a WHERE a.account_id=p.owner AND a.identity_key=NEW.actor))
    )
  ) THEN RAISE(ABORT,'review conflict') END;
  SELECT CASE WHEN NOT EXISTS (
    SELECT 1 FROM web_proposals WHERE id=NEW.proposal_id AND owner<>NEW.actor AND version=NEW.expected_version
      AND status=NEW.previous_status AND
      ((NEW.action='accept' AND status='pending' AND NEW.new_status='accepted') OR
       (NEW.action='reject' AND status='pending' AND NEW.new_status='rejected') OR
       (NEW.action='revert' AND status IN ('accepted','rejected') AND NEW.new_status='pending'))
  ) THEN RAISE(ABORT,'review conflict') END;
END;
CREATE TRIGGER IF NOT EXISTS web_review_apply AFTER INSERT ON web_review_events BEGIN
  UPDATE web_proposals SET status=NEW.new_status, version=version+1,
    review_reason=CASE WHEN NEW.new_status='pending' THEN NULL ELSE NEW.reason END,
    reviewed_at=CASE WHEN NEW.new_status='pending' THEN NULL ELSE NEW.created_at END
    WHERE id=NEW.proposal_id;
END;
CREATE TRIGGER IF NOT EXISTS web_review_no_update BEFORE UPDATE ON web_review_events BEGIN SELECT RAISE(ABORT,'immutable event'); END;
CREATE TRIGGER IF NOT EXISTS web_review_no_delete BEFORE DELETE ON web_review_events BEGIN SELECT RAISE(ABORT,'immutable event'); END;
CREATE TRIGGER IF NOT EXISTS web_proposal_immutable BEFORE UPDATE OF owner,year,level,province,feature_id,name,field,old_value,new_value,reason,source,dedupe_key,created_at ON web_proposals BEGIN SELECT RAISE(ABORT,'immutable content'); END;
CREATE TABLE IF NOT EXISTS web_rate_limits (
  subject TEXT NOT NULL, window INTEGER NOT NULL, count INTEGER NOT NULL,
  PRIMARY KEY(subject,window)
);

-- Lock each edited scope to the exact trusted base used for its proposals.
CREATE TABLE IF NOT EXISTS topology_base_locks (
  year INTEGER NOT NULL, level TEXT NOT NULL, province TEXT NOT NULL,
  base_hash TEXT NOT NULL, PRIMARY KEY(year,level,province)
);
-- One row per changed feature and directed adjacency within a published scope.
CREATE TABLE IF NOT EXISTS topology_features (
  year INTEGER NOT NULL, level TEXT NOT NULL, province TEXT NOT NULL,
  feature_id TEXT NOT NULL, feature TEXT CHECK(feature IS NULL OR json_valid(feature)),
  version INTEGER NOT NULL CHECK(version > 0),
  PRIMARY KEY(year,level,province,feature_id)
);
CREATE TABLE IF NOT EXISTS topology_neighbors (
  year INTEGER NOT NULL, level TEXT NOT NULL, province TEXT NOT NULL,
  feature_id TEXT NOT NULL, neighbor_id TEXT NOT NULL,
  PRIMARY KEY(year,level,province,feature_id,neighbor_id)
);
CREATE TABLE IF NOT EXISTS topology_proposals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL,
  year INTEGER NOT NULL, level TEXT NOT NULL, province TEXT NOT NULL,
  reason TEXT NOT NULL, source TEXT NOT NULL, changes TEXT NOT NULL CHECK(json_valid(changes)),
  neighbors TEXT NOT NULL CHECK(json_valid(neighbors)), old_neighbors TEXT NOT NULL CHECK(json_valid(old_neighbors)),
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','accepted','rejected')),
  version INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS topology_proposals_status ON topology_proposals(status,id DESC);
CREATE TABLE IF NOT EXISTS topology_review_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, proposal_id INTEGER NOT NULL REFERENCES topology_proposals(id),
  actor TEXT NOT NULL, action TEXT NOT NULL CHECK(action IN ('accept','reject','revert')),
  expected_version INTEGER NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS topology_review_check BEFORE INSERT ON topology_review_events BEGIN
  SELECT CASE WHEN EXISTS (
    SELECT 1 FROM topology_proposals p WHERE p.id=NEW.proposal_id AND (
      p.owner=NEW.actor
      OR (p.owner LIKE 'github:%' AND NOT EXISTS (SELECT 1 FROM review_identity_keys k WHERE k.account_id=p.owner))
      OR (NEW.actor LIKE 'github:%' AND NOT EXISTS (SELECT 1 FROM review_identity_keys k WHERE k.account_id=NEW.actor))
      OR EXISTS (SELECT 1 FROM review_identity_keys a JOIN review_identity_keys b ON b.identity_key=a.identity_key
                 WHERE a.account_id=p.owner AND b.account_id=NEW.actor)
      OR (p.owner LIKE 'email:%' AND EXISTS (SELECT 1 FROM review_identity_keys b WHERE b.account_id=NEW.actor AND b.identity_key=p.owner))
      OR (NEW.actor LIKE 'email:%' AND EXISTS (SELECT 1 FROM review_identity_keys a WHERE a.account_id=p.owner AND a.identity_key=NEW.actor))
    )
  ) THEN RAISE(ABORT,'review conflict') END;
  SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM topology_proposals p WHERE p.id=NEW.proposal_id
    AND p.owner<>NEW.actor AND p.version=NEW.expected_version AND
    ((NEW.action IN ('accept','reject') AND p.status='pending') OR
     (NEW.action='revert' AND p.status IN ('accepted','rejected'))))
    THEN RAISE(ABORT,'review conflict') END;
  SELECT CASE WHEN EXISTS (
    SELECT 1 FROM topology_proposals p, json_each(p.changes) c
    LEFT JOIN topology_features f ON f.year=p.year AND f.level=p.level AND f.province=p.province
      AND f.feature_id=json_extract(c.value,'$.id')
    WHERE p.id=NEW.proposal_id AND (NEW.action='accept' OR (NEW.action='revert' AND p.status='accepted'))
      AND coalesce(f.version,0) <> json_extract(c.value,'$.version') + CASE WHEN NEW.action='revert' THEN 1 ELSE 0 END
  ) THEN RAISE(ABORT,'version conflict') END;
END;
CREATE TRIGGER IF NOT EXISTS topology_review_apply AFTER INSERT ON topology_review_events BEGIN
  DELETE FROM topology_features
    WHERE NEW.action='revert' AND EXISTS (
      SELECT 1 FROM topology_proposals p, json_each(p.changes) c
      WHERE p.id=NEW.proposal_id AND p.status='accepted'
        AND topology_features.year=p.year AND topology_features.level=p.level
        AND topology_features.province=p.province AND topology_features.feature_id=json_extract(c.value,'$.id')
        AND json_extract(c.value,'$.version')=0
    );
  INSERT INTO topology_features(year,level,province,feature_id,feature,version)
    SELECT p.year,p.level,p.province,json_extract(c.value,'$.id'),
      json_extract(c.value,CASE WHEN NEW.action='accept' THEN '$.after' ELSE '$.before' END),
      json_extract(c.value,'$.version') + CASE WHEN NEW.action='accept' THEN 1 ELSE 0 END
    FROM topology_proposals p, json_each(p.changes) c WHERE p.id=NEW.proposal_id
      AND (NEW.action='accept' OR (NEW.action='revert' AND p.status='accepted' AND json_extract(c.value,'$.version')>0))
    ON CONFLICT(year,level,province,feature_id) DO UPDATE SET feature=excluded.feature,version=excluded.version;
  DELETE FROM topology_neighbors WHERE (year,level,province) IN
    (SELECT year,level,province FROM topology_proposals WHERE id=NEW.proposal_id AND
      (NEW.action='accept' OR (NEW.action='revert' AND status='accepted')))
    AND feature_id IN (SELECT n.key FROM topology_proposals p, json_each(p.neighbors) n WHERE p.id=NEW.proposal_id);
  INSERT INTO topology_neighbors(year,level,province,feature_id,neighbor_id)
    SELECT p.year,p.level,p.province,n.key,v.value FROM topology_proposals p,
      json_each(CASE WHEN NEW.action='accept' THEN p.neighbors ELSE p.old_neighbors END) n, json_each(n.value) v
    WHERE p.id=NEW.proposal_id AND (NEW.action='accept' OR (NEW.action='revert' AND p.status='accepted'));
  UPDATE topology_proposals SET status=CASE NEW.action WHEN 'accept' THEN 'accepted' WHEN 'reject' THEN 'rejected' ELSE 'pending' END,
    version=version+1 WHERE id=NEW.proposal_id;
END;
CREATE TRIGGER IF NOT EXISTS topology_event_no_update BEFORE UPDATE ON topology_review_events BEGIN SELECT RAISE(ABORT,'immutable event'); END;
CREATE TRIGGER IF NOT EXISTS topology_event_no_delete BEFORE DELETE ON topology_review_events BEGIN SELECT RAISE(ABORT,'immutable event'); END;
CREATE TRIGGER IF NOT EXISTS topology_content_no_update BEFORE UPDATE OF owner,year,level,province,reason,source,changes,neighbors,old_neighbors,created_at ON topology_proposals BEGIN SELECT RAISE(ABORT,'immutable content'); END;

-- Private clues schema (same DDL as cloud/clues.sql standalone and
-- cloud/migrations/003_upgrade_clues.sql; public_clues mirrors
-- cloud/migrations/004_upgrade_public_clues.sql; existing collaboration/account
-- tables and triggers above are preserved unchanged).
CREATE TABLE IF NOT EXISTS web_clues (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner TEXT NOT NULL,
  description TEXT NOT NULL,
  source TEXT,
  year INTEGER,
  level TEXT,
  province TEXT,
  feature_id TEXT,
  name TEXT,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','accepted','rejected')),
  review_reason TEXT,
  reviewed_by TEXT,
  reviewed_at TEXT,
  created_at TEXT NOT NULL,
  file_key TEXT,
  file_name TEXT,
  file_size INTEGER,
  file_type TEXT,
  CHECK (
    (file_key IS NULL AND file_name IS NULL AND file_size IS NULL AND file_type IS NULL)
    OR (file_key IS NOT NULL AND file_name IS NOT NULL AND file_size IS NOT NULL AND file_type IS NOT NULL)
  ),
  CHECK (file_size IS NULL OR file_size >= 0)
);

CREATE INDEX IF NOT EXISTS web_clues_owner ON web_clues(owner, id DESC);
CREATE INDEX IF NOT EXISTS web_clues_status ON web_clues(status, id DESC);

CREATE TABLE IF NOT EXISTS clue_rate_limits (
  subject TEXT NOT NULL,
  window INTEGER NOT NULL,
  count INTEGER NOT NULL,
  PRIMARY KEY(subject, window)
);

-- Public projection table. It intentionally has no owner, contact, review
-- reason, private attachment or raw legacy identity columns. Rows exist only
-- for explicit public opt-in submissions (clue_id) or reviewed legacy public
-- messages (source_key). Historical private web_clues rows have no row here,
-- so they can never be published even when status='accepted'.
CREATE TABLE IF NOT EXISTS public_clues (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_key TEXT NOT NULL UNIQUE,
  source_url TEXT,
  parent_source_key TEXT,
  clue_id INTEGER UNIQUE,
  kind TEXT NOT NULL DEFAULT 'clue' CHECK(kind IN ('clue','legacy')),
  body TEXT NOT NULL,
  author TEXT,
  public_time TEXT,
  source TEXT,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','accepted','rejected')),
  created_at TEXT NOT NULL,
  published_at TEXT,
  CHECK (length(trim(body)) > 0),
  CHECK (parent_source_key IS NULL OR parent_source_key <> source_key)
);
CREATE INDEX IF NOT EXISTS public_clues_status ON public_clues(status, id DESC);
CREATE INDEX IF NOT EXISTS public_clues_parent ON public_clues(parent_source_key);

CREATE TRIGGER IF NOT EXISTS web_clues_review_check BEFORE UPDATE ON web_clues BEGIN
  SELECT CASE WHEN NEW.status<>OLD.status AND NOT (OLD.status='pending' AND NEW.status IN ('accepted','rejected'))
    THEN RAISE(ABORT,'review conflict') END;
  SELECT CASE WHEN OLD.status='pending' AND NEW.status IN ('accepted','rejected') AND (
    NEW.reviewed_by IS NULL
    OR OLD.owner=NEW.reviewed_by
    OR (OLD.owner LIKE 'github:%' AND NOT EXISTS (SELECT 1 FROM review_identity_keys k WHERE k.account_id=OLD.owner))
    OR (NEW.reviewed_by LIKE 'github:%' AND NOT EXISTS (SELECT 1 FROM review_identity_keys k WHERE k.account_id=NEW.reviewed_by))
    OR EXISTS (SELECT 1 FROM review_identity_keys a JOIN review_identity_keys b ON b.identity_key=a.identity_key
               WHERE a.account_id=OLD.owner AND b.account_id=NEW.reviewed_by)
    OR (OLD.owner LIKE 'email:%' AND EXISTS (SELECT 1 FROM review_identity_keys b WHERE b.account_id=NEW.reviewed_by AND b.identity_key=OLD.owner))
    OR (NEW.reviewed_by LIKE 'email:%' AND EXISTS (SELECT 1 FROM review_identity_keys a WHERE a.account_id=OLD.owner AND a.identity_key=NEW.reviewed_by))
  ) THEN RAISE(ABORT,'review conflict') END;
END;

-- Publish opt-in public rows atomically only after the independent review
-- trigger above accepts the parent private clue. Rejection keeps the public
-- row unpublished; historical rows without a public_clues row are untouched.
CREATE TRIGGER IF NOT EXISTS web_clues_public_review_sync AFTER UPDATE OF status ON web_clues
WHEN OLD.status='pending' AND NEW.status IN ('accepted','rejected')
BEGIN
  UPDATE public_clues
  SET status=NEW.status,
      published_at=CASE WHEN NEW.status='accepted'
        THEN COALESCE(published_at, NEW.reviewed_at, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        ELSE published_at END
  WHERE clue_id=NEW.id AND status='pending';
END;
