CREATE TABLE review_proposal (
    proposal_id TEXT PRIMARY KEY CHECK (length(proposal_id) = 64),
    payload_json TEXT NOT NULL,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE review_decision (
    proposal_id TEXT PRIMARY KEY REFERENCES review_proposal(proposal_id),
    decision TEXT NOT NULL CHECK (decision IN ('accepted', 'rejected')),
    note TEXT NOT NULL CHECK (length(trim(note)) > 0),
    revision_id INTEGER UNIQUE REFERENCES revision(revision_id),
    reverts_revision INTEGER UNIQUE REFERENCES revision(revision_id),
    decided_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((decision = 'accepted' AND revision_id IS NOT NULL)
        OR (decision = 'rejected' AND revision_id IS NULL AND reverts_revision IS NULL))
);
