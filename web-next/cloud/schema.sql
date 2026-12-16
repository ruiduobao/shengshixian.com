-- Apply to the same D1 database as the editor's account migration (0006).
-- These names deliberately do not collide with the editor's proposal tables.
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
  SELECT CASE WHEN NOT EXISTS (
    SELECT 1 FROM web_proposals WHERE id=NEW.proposal_id AND version=NEW.expected_version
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
