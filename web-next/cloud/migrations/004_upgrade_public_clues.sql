-- Incremental upgrade for existing D1 databases initialized from schema.sql
-- and already upgraded with 001, 002 and 003. Adds the public clues projection
-- table and the review-sync trigger. Existing web_clues rows, private routes,
-- attachments, review triggers and account/proposal/topology objects are
-- preserved unchanged. Historical private clues have no public_clues row and
-- therefore remain unpublished even if their status is already accepted.
-- Re-running is a no-op.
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

-- Publish opt-in public rows atomically only after the independent review
-- trigger has accepted the parent private clue. Rejection keeps the public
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
