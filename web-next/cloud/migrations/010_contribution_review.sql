-- 010: unified guest contribution queue + private contacts + AI advice + human
-- final decision, built strictly ON TOP of the published 009 table.
--
-- Contract:
--   * Additive only. Nothing here alters or drops public_intake_proposals,
--     web_proposals, topology_proposals, reviewed_attribute_patches,
--     topology_features or any published/base object, and 009 is not edited.
--   * Approving/dismissing a contribution NEVER touches published data, R2,
--     current.json, reviewed_attribute_patches or topology_features. An
--     'approved' row only means "handed to the existing admin publish
--     pipeline"; approved != published. Adoption stays out of band.
--   * Contacts are private: only contribution_contacts holds username/email.
--     contribution_items has no author/contact/IP/UA column at all, so it can
--     never leak identity into lists, receipts, advices, decisions or logs.
--   * History is append-only where it matters: item content columns are frozen
--     by BEFORE UPDATE triggers, deletes are rejected, advice/decision rows are
--     immutable. The only mutable state is the item's status/version pair,
--     moved exclusively by the decision trigger with an optimistic
--     expected_version check.
--   * Applying this file twice is a no-op (CREATE ... IF NOT EXISTS).

-- Private contact store: ONE immutable snapshot per submission.
-- subject_id is sha256("ctamap-contact" + separator(0x1f) + username + separator + normalized email),
-- it binds the exact username AND the email together, so the same email used
-- with a different display name gets a distinct subject and can never rewrite a
-- previous submission's author. Rows are insert-only: no UPDATE and no DELETE,
-- so every proposal keeps a provable contact snapshot. email_domain is kept only
-- for coarse abuse triage; username/email are returned exclusively by the
-- audited admin contact endpoint.
CREATE TABLE IF NOT EXISTS contribution_contacts (
  subject_id TEXT PRIMARY KEY CHECK(length(subject_id) = 32),
  username TEXT NOT NULL CHECK(length(username) BETWEEN 1 AND 60),
  email TEXT NOT NULL CHECK(length(email) BETWEEN 3 AND 254),
  email_domain TEXT NOT NULL CHECK(length(email_domain) BETWEEN 1 AND 254),
  created_at TEXT NOT NULL,
  CHECK(length(trim(username)) > 0),
  CHECK(length(trim(email)) > 0),
  CHECK(length(trim(email_domain)) > 0)
);

-- Append-only audit trail for the only endpoint that may read an email after
-- submission. Records who/when by role label, never the value itself.
CREATE TABLE IF NOT EXISTS contribution_contact_access (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  subject_id TEXT NOT NULL CHECK(length(subject_id) = 32),
  actor_role TEXT NOT NULL CHECK(actor_role = 'admin'),
  reason_code TEXT NOT NULL CHECK(reason_code IN ('admin_contact_read')),
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS contribution_contact_access_subject
  ON contribution_contact_access(subject_id, id DESC);
CREATE TRIGGER IF NOT EXISTS contribution_contact_access_no_update
BEFORE UPDATE ON contribution_contact_access
BEGIN SELECT RAISE(ABORT, 'immutable contact access'); END;
CREATE TRIGGER IF NOT EXISTS contribution_contact_access_no_delete
BEFORE DELETE ON contribution_contact_access
BEGIN SELECT RAISE(ABORT, 'immutable contact access'); END;

CREATE TRIGGER IF NOT EXISTS contribution_contacts_no_delete
BEFORE DELETE ON contribution_contacts
BEGIN SELECT RAISE(ABORT, 'immutable contact'); END;
-- Fully immutable: a later submission can never overwrite an earlier
-- submission's recorded username or email.
CREATE TRIGGER IF NOT EXISTS contribution_contacts_no_update
BEFORE UPDATE ON contribution_contacts
BEGIN SELECT RAISE(ABORT, 'immutable contact'); END;

-- Unified queue for attribute / geometry / topology / message contributions
-- from every source (anonymous intake, editor, API). 009 history can be linked
-- through legacy_intake_id (unique, nullable) without rewriting 009 rows.
CREATE TABLE IF NOT EXISTS contribution_items (
  id TEXT PRIMARY KEY CHECK(length(id) BETWEEN 1 AND 64),
  kind TEXT NOT NULL CHECK(kind IN ('attribute', 'geometry', 'topology', 'message')),
  origin TEXT NOT NULL CHECK(origin IN ('public-intake', 'editor', 'api')),
  subject_id TEXT NOT NULL CHECK(length(subject_id) = 32),
  legacy_intake_id TEXT UNIQUE,
  target_json TEXT NOT NULL CHECK(json_valid(target_json)),
  field TEXT,
  new_value_json TEXT NOT NULL CHECK(json_valid(new_value_json)),
  reason TEXT NOT NULL CHECK(length(reason) > 0 AND length(reason) <= 2000),
  evidence_json TEXT NOT NULL CHECK(json_valid(evidence_json)),
  baseline_json TEXT CHECK(baseline_json IS NULL OR json_valid(baseline_json)),
  dedupe_key TEXT NOT NULL CHECK(length(dedupe_key) = 64),
  idempotency_key TEXT CHECK(idempotency_key IS NULL OR length(idempotency_key) BETWEEN 1 AND 128),
  content_hash TEXT NOT NULL CHECK(length(content_hash) = 64),
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending', 'advised', 'approved', 'rejected')),
  version INTEGER NOT NULL DEFAULT 0 CHECK(version >= 0),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  CHECK(
    (kind = 'attribute' AND field IN ('name', 'code', 'note'))
    OR (kind = 'message' AND field IS NULL)
    OR (kind IN ('geometry', 'topology') AND field IS NULL)
  )
);
-- One live row per logical content. Rejected/approved history never blocks a
-- fresh re-submission after new evidence.
CREATE UNIQUE INDEX IF NOT EXISTS contribution_items_live_dedupe
  ON contribution_items(dedupe_key) WHERE status IN ('pending', 'advised');
CREATE UNIQUE INDEX IF NOT EXISTS contribution_items_idempotency
  ON contribution_items(idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS contribution_items_status
  ON contribution_items(status, id DESC);
CREATE INDEX IF NOT EXISTS contribution_items_kind_status
  ON contribution_items(kind, status, id DESC);
CREATE INDEX IF NOT EXISTS contribution_items_subject
  ON contribution_items(subject_id, id DESC);

-- Submission content is immutable: the queue must never erase what was
-- submitted, even after a final decision.
CREATE TRIGGER IF NOT EXISTS contribution_items_content_immutable
BEFORE UPDATE OF id, kind, origin, subject_id, legacy_intake_id, target_json,
  field, new_value_json, reason, evidence_json, baseline_json, dedupe_key,
  idempotency_key, content_hash, created_at ON contribution_items
BEGIN SELECT RAISE(ABORT, 'immutable contribution content'); END;
CREATE TRIGGER IF NOT EXISTS contribution_items_no_delete
BEFORE DELETE ON contribution_items
BEGIN SELECT RAISE(ABORT, 'immutable contribution'); END;

-- The status/version pair can only move when the move is backed by a recorded
-- decision (or the single pending -> advised move caused by a recorded advice).
-- Direct UPDATEs cannot bypass the optimistic lock or invent a final decision.
CREATE TRIGGER IF NOT EXISTS contribution_items_status_guard
BEFORE UPDATE OF status, version ON contribution_items
WHEN NEW.status <> OLD.status OR NEW.version <> OLD.version
BEGIN
  SELECT CASE WHEN (
    EXISTS (
      SELECT 1 FROM contribution_decisions d
      WHERE d.item_id = OLD.id
        AND d.new_status = NEW.status
        AND d.expected_version = OLD.version
        AND NEW.version = OLD.version + 1
    )
    OR (
      OLD.status = 'pending' AND NEW.status = 'advised' AND NEW.version = OLD.version
      AND EXISTS (SELECT 1 FROM contribution_advices a WHERE a.item_id = OLD.id)
    )
  ) THEN NULL ELSE RAISE(ABORT, 'decision required') END;
END;

-- AI advice: append-only; NEVER changes item status/version and can never
-- approve/reject. An agent may add more than one advice row for one item.
CREATE TABLE IF NOT EXISTS contribution_advices (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id TEXT NOT NULL REFERENCES contribution_items(id),
  advice TEXT NOT NULL CHECK(advice IN ('support', 'oppose', 'insufficient')),
  confidence REAL NOT NULL CHECK(confidence >= 0 AND confidence <= 1),
  rationale TEXT NOT NULL CHECK(length(rationale) > 0 AND length(rationale) <= 4000),
  evidence_json TEXT NOT NULL CHECK(json_valid(evidence_json)),
  agent_label TEXT CHECK(agent_label IS NULL OR length(agent_label) <= 200),
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS contribution_advices_item
  ON contribution_advices(item_id, id DESC);
CREATE TRIGGER IF NOT EXISTS contribution_advices_no_update
BEFORE UPDATE ON contribution_advices
BEGIN SELECT RAISE(ABORT, 'immutable advice'); END;
CREATE TRIGGER IF NOT EXISTS contribution_advices_no_delete
BEFORE DELETE ON contribution_advices
BEGIN SELECT RAISE(ABORT, 'immutable advice'); END;

-- Adding advice only moves a still-pending item into 'advised'; it never
-- writes a decision and never bumps version (advice is not a decision).
CREATE TRIGGER IF NOT EXISTS contribution_advices_apply
AFTER INSERT ON contribution_advices
BEGIN
  UPDATE contribution_items
  SET status = 'advised', updated_at = NEW.created_at
  WHERE id = NEW.item_id AND status = 'pending';
END;

-- Human final decision: append-only, optimistic version lock, one legal
-- transition per row. approval is a review state only (approved != published).
CREATE TABLE IF NOT EXISTS contribution_decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id TEXT NOT NULL REFERENCES contribution_items(id),
  actor_role TEXT NOT NULL CHECK(actor_role = 'admin'),
  actor_self INTEGER NOT NULL CHECK(actor_self IN (0, 1)),
  decision TEXT NOT NULL CHECK(decision IN ('approve', 'reject', 'revert')),
  expected_version INTEGER NOT NULL CHECK(expected_version >= 0),
  previous_status TEXT NOT NULL CHECK(previous_status IN ('pending', 'advised', 'approved', 'rejected')),
  new_status TEXT NOT NULL CHECK(new_status IN ('pending', 'approved', 'rejected')),
  reason TEXT NOT NULL CHECK(length(reason) > 0 AND length(reason) <= 1000),
  created_at TEXT NOT NULL,
  -- A submission's own author can never be accepted as a reviewer of itself.
  CHECK(actor_self = 0),
  CHECK(
    (decision = 'approve' AND previous_status IN ('pending', 'advised') AND new_status = 'approved')
    OR (decision = 'reject' AND previous_status IN ('pending', 'advised') AND new_status = 'rejected')
    OR (decision = 'revert' AND previous_status IN ('approved', 'rejected') AND new_status = 'pending')
  )
);
CREATE INDEX IF NOT EXISTS contribution_decisions_item
  ON contribution_decisions(item_id, id DESC);
CREATE TRIGGER IF NOT EXISTS contribution_decisions_no_update
BEFORE UPDATE ON contribution_decisions
BEGIN SELECT RAISE(ABORT, 'immutable decision'); END;
CREATE TRIGGER IF NOT EXISTS contribution_decisions_no_delete
BEFORE DELETE ON contribution_decisions
BEGIN SELECT RAISE(ABORT, 'immutable decision'); END;

-- Single writer of the mutable status/version pair. Rejects stale versions
-- (optimistic lock), illegal transitions (concurrent approve vs reject) and
-- self-review, so a lost race can never double-apply.
CREATE TRIGGER IF NOT EXISTS contribution_decisions_check
BEFORE INSERT ON contribution_decisions
BEGIN
  SELECT CASE WHEN NEW.actor_self <> 0
    THEN RAISE(ABORT, 'self review conflict') END;
  SELECT CASE WHEN NOT EXISTS (
    SELECT 1 FROM contribution_items i
    WHERE i.id = NEW.item_id
      AND i.version = NEW.expected_version
      AND i.status = NEW.previous_status
      AND ((NEW.decision = 'approve' AND i.status IN ('pending', 'advised'))
        OR (NEW.decision = 'reject' AND i.status IN ('pending', 'advised'))
        OR (NEW.decision = 'revert' AND i.status IN ('approved', 'rejected')))
  ) THEN RAISE(ABORT, 'version conflict') END;
END;

CREATE TRIGGER IF NOT EXISTS contribution_decisions_apply
AFTER INSERT ON contribution_decisions
BEGIN
  UPDATE contribution_items
  SET status = NEW.new_status,
      version = version + 1,
      updated_at = NEW.created_at
  WHERE id = NEW.item_id AND version = NEW.expected_version;
  SELECT CASE WHEN (SELECT changes()) <> 1
    THEN RAISE(ABORT, 'version conflict') END;
END;
