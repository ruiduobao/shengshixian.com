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
