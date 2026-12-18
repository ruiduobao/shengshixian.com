-- Private clues API schema (standalone and idempotent).
-- Account tables are not created here: authentication uses Cloudflare Access
-- identities through cloud/session.mjs, or optional pre-existing legacy
-- editor users/sessions tables in the same D1 database.
-- Existing same-named objects must already be compatible; IF NOT EXISTS is not
-- a schema migration. Clue deployments are standalone: this file also defines
-- the shared append-only identity-key table used by its review trigger.
CREATE TABLE IF NOT EXISTS review_identity_keys (
  account_id TEXT NOT NULL, identity_key TEXT NOT NULL,
  PRIMARY KEY(account_id, identity_key)
);
CREATE TRIGGER IF NOT EXISTS review_identity_keys_no_update BEFORE UPDATE ON review_identity_keys BEGIN SELECT RAISE(ABORT,'immutable identity key'); END;
CREATE TRIGGER IF NOT EXISTS review_identity_keys_no_delete BEFORE DELETE ON review_identity_keys BEGIN SELECT RAISE(ABORT,'immutable identity key'); END;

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
