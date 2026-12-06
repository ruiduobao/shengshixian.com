CREATE TABLE proposal_dispositions (
  proposal_id TEXT PRIMARY KEY,
  from_revision INTEGER NOT NULL,
  action TEXT NOT NULL CHECK (action IN ('voided', 'withdrawn')),
  created_at TEXT NOT NULL,
  FOREIGN KEY (proposal_id, from_revision) REFERENCES proposal_events(proposal_id, revision)
) STRICT;

CREATE TRIGGER proposal_dispositions_validate BEFORE INSERT ON proposal_dispositions BEGIN
  SELECT RAISE(ABORT, 'invalid author disposition') WHERE NOT EXISTS (
    SELECT 1 FROM proposals WHERE id = NEW.proposal_id AND revision = NEW.from_revision
      AND ((status = 'draft' AND NEW.action = 'voided') OR (status = 'pending' AND NEW.action = 'withdrawn'))
  );
END;

CREATE TRIGGER proposal_dispositions_no_update BEFORE UPDATE ON proposal_dispositions BEGIN
  SELECT RAISE(ABORT, 'immutable author disposition');
END;

CREATE TRIGGER proposal_dispositions_no_delete BEFORE DELETE ON proposal_dispositions BEGIN
  SELECT RAISE(ABORT, 'immutable author disposition');
END;

CREATE TRIGGER proposals_no_update_after_disposition BEFORE UPDATE ON proposals
  WHEN EXISTS (SELECT 1 FROM proposal_dispositions WHERE proposal_id = OLD.id) BEGIN
  SELECT RAISE(ABORT, 'proposal closed by author');
END;
