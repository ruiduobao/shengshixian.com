-- Additive admin approval -> pending publish job contract (006).
-- Preserves 004/005 objects and does not touch reviewed_attribute_patches,
-- reviewed_overlay_clock, topology_features, R2 current.json or sealed GPKG.
-- Approval is recorded as an immutable approval row plus one job row plus an
-- immutable job event in the same D1 batch/transaction; the underlying
-- proposal stays pending so legacy triggers cannot make an overlay effective.
-- Re-running is a no-op.
CREATE TABLE IF NOT EXISTS admin_publish_approvals (
  job_id TEXT PRIMARY KEY CHECK(length(job_id) > 0 AND length(job_id) <= 128),
  proposal_id INTEGER NOT NULL,
  proposal_version INTEGER NOT NULL CHECK(proposal_version >= 0),
  proposal_kind TEXT NOT NULL DEFAULT 'web_proposal' CHECK(proposal_kind IN ('web_proposal', 'topology_proposal')),
  decision TEXT NOT NULL CHECK(decision = 'approved'),
  approved_by TEXT NOT NULL CHECK(length(approved_by) > 0 AND length(approved_by) <= 512),
  approved_at TEXT NOT NULL,
  scope_year INTEGER NOT NULL,
  scope_level TEXT NOT NULL,
  scope_province TEXT NOT NULL,
  field TEXT NOT NULL,
  feature_id TEXT NOT NULL,
  base_ref TEXT NOT NULL CHECK(length(base_ref) > 0),
  base_identity_ref TEXT NOT NULL CHECK(length(base_identity_ref) > 0),
  base_source TEXT NOT NULL DEFAULT 'direct',
  base_precision TEXT NOT NULL DEFAULT 'unknown',
  base_root_version TEXT,
  base_active_version TEXT,
  topology_base_hash TEXT,
  base_features_json TEXT CHECK(base_features_json IS NULL OR json_valid(base_features_json)),
  UNIQUE(proposal_kind, proposal_id)
);
CREATE INDEX IF NOT EXISTS admin_publish_approvals_proposal
  ON admin_publish_approvals(proposal_id);
CREATE TRIGGER IF NOT EXISTS admin_publish_approvals_no_update
BEFORE UPDATE ON admin_publish_approvals
BEGIN SELECT RAISE(ABORT, 'immutable approval record'); END;
CREATE TRIGGER IF NOT EXISTS admin_publish_approvals_no_delete
BEFORE DELETE ON admin_publish_approvals
BEGIN SELECT RAISE(ABORT, 'immutable approval record'); END;

CREATE TABLE IF NOT EXISTS admin_publish_jobs (
  job_id TEXT PRIMARY KEY REFERENCES admin_publish_approvals(job_id),
  proposal_id INTEGER NOT NULL,
  proposal_kind TEXT NOT NULL DEFAULT 'web_proposal' CHECK(proposal_kind IN ('web_proposal', 'topology_proposal')),
  status TEXT NOT NULL CHECK(status IN ('approved_pending_publish', 'published', 'failed')),
  version INTEGER NOT NULL CHECK(version >= 1),
  command_text TEXT NOT NULL CHECK(length(command_text) > 0 AND length(command_text) <= 512),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  published_at TEXT,
  failed_at TEXT,
  failure_code TEXT,
  verification_json TEXT CHECK(verification_json IS NULL OR json_valid(verification_json)),
  UNIQUE(proposal_kind, proposal_id),
  CHECK (
    (status = 'approved_pending_publish' AND published_at IS NULL AND failed_at IS NULL AND failure_code IS NULL)
    OR (status = 'published' AND published_at IS NOT NULL AND failed_at IS NULL AND failure_code IS NULL)
    OR (status = 'failed' AND published_at IS NULL AND failed_at IS NOT NULL AND failure_code IS NOT NULL)
  )
);
CREATE INDEX IF NOT EXISTS admin_publish_jobs_status
  ON admin_publish_jobs(status, updated_at DESC, job_id);
CREATE TRIGGER IF NOT EXISTS admin_publish_jobs_no_delete
BEFORE DELETE ON admin_publish_jobs
BEGIN SELECT RAISE(ABORT, 'immutable publish job'); END;
CREATE TRIGGER IF NOT EXISTS admin_publish_jobs_version_guard
BEFORE UPDATE ON admin_publish_jobs
WHEN NEW.version <= OLD.version
BEGIN SELECT RAISE(ABORT, 'publish job version must increase'); END;
CREATE TRIGGER IF NOT EXISTS admin_publish_jobs_status_guard
BEFORE UPDATE OF status ON admin_publish_jobs
WHEN NEW.status <> OLD.status
  AND NOT (
    (OLD.status = 'approved_pending_publish' AND NEW.status IN ('published', 'failed'))
    OR (OLD.status = 'failed' AND NEW.status = 'approved_pending_publish')
  )
BEGIN SELECT RAISE(ABORT, 'invalid publish job transition'); END;
CREATE TRIGGER IF NOT EXISTS admin_publish_jobs_identity_guard
BEFORE UPDATE OF job_id, proposal_id, proposal_kind, created_at ON admin_publish_jobs
BEGIN SELECT RAISE(ABORT, 'immutable publish job identity'); END;

CREATE TABLE IF NOT EXISTS admin_publish_job_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL REFERENCES admin_publish_approvals(job_id),
  proposal_id INTEGER NOT NULL,
  version INTEGER NOT NULL CHECK(version >= 1),
  from_status TEXT,
  to_status TEXT NOT NULL CHECK(to_status IN ('approved_pending_publish', 'published', 'failed')),
  actor TEXT NOT NULL CHECK(length(actor) > 0 AND length(actor) <= 512),
  created_at TEXT NOT NULL,
  failure_code TEXT,
  verification_json TEXT CHECK(verification_json IS NULL OR json_valid(verification_json)),
  UNIQUE(job_id, version)
);
CREATE INDEX IF NOT EXISTS admin_publish_job_events_job
  ON admin_publish_job_events(job_id, version);
CREATE TRIGGER IF NOT EXISTS admin_publish_job_events_no_update
BEFORE UPDATE ON admin_publish_job_events
BEGIN SELECT RAISE(ABORT, 'immutable publish job event'); END;
CREATE TRIGGER IF NOT EXISTS admin_publish_job_events_no_delete
BEFORE DELETE ON admin_publish_job_events
BEGIN SELECT RAISE(ABORT, 'immutable publish job event'); END;


-- Immutable publication proof / acceptance receipt. Binds job/version and
-- export digest + expected base/active versions to the actual 8-field + geometry
-- + search readback persisted in the same transaction as the job transition.
-- UNIQUE constraints are the final concurrency guard against two jobs proving
-- the same published active version/generation.
CREATE TABLE IF NOT EXISTS admin_publish_publications (
  job_id TEXT PRIMARY KEY REFERENCES admin_publish_jobs(job_id),
  proposal_id INTEGER NOT NULL,
  proposal_kind TEXT NOT NULL CHECK(proposal_kind IN ('web_proposal', 'topology_proposal')),
  job_version INTEGER NOT NULL CHECK(job_version >= 1),
  export_digest_sha256 TEXT NOT NULL CHECK(length(export_digest_sha256) = 64),
  expected_base_root_version TEXT NOT NULL CHECK(length(expected_base_root_version) = 64),
  expected_base_active_version TEXT NOT NULL CHECK(length(expected_base_active_version) = 64),
  root_version TEXT NOT NULL CHECK(length(root_version) = 64),
  active_version TEXT NOT NULL CHECK(length(active_version) = 64),
  generation INTEGER NOT NULL CHECK(generation >= 1),
  search_row_hash TEXT NOT NULL CHECK(length(search_row_hash) = 64),
  feature_hash TEXT NOT NULL CHECK(length(feature_hash) = 64),
  geometry_sha256 TEXT NOT NULL CHECK(length(geometry_sha256) = 64),
  update_manifest_sha256 TEXT NOT NULL CHECK(length(update_manifest_sha256) = 64),
  parent_version TEXT CHECK(parent_version IS NULL OR length(parent_version) = 64),
  scope_key TEXT NOT NULL CHECK(length(scope_key) > 0 AND length(scope_key) <= 32),
  patch_collection_sha256 TEXT NOT NULL CHECK(length(patch_collection_sha256) = 64),
  version_publication_json TEXT NOT NULL CHECK(json_valid(version_publication_json)),
  fields_json TEXT NOT NULL CHECK(json_valid(fields_json)),
  search_json TEXT NOT NULL CHECK(json_valid(search_json)),
  readback_sha256 TEXT NOT NULL CHECK(length(readback_sha256) = 64),
  created_at TEXT NOT NULL,
  UNIQUE(root_version, generation),
  UNIQUE(active_version),
  UNIQUE(proposal_kind, proposal_id)
);
CREATE INDEX IF NOT EXISTS admin_publish_publications_proposal
  ON admin_publish_publications(proposal_kind, proposal_id);
CREATE TRIGGER IF NOT EXISTS admin_publish_publications_no_update
BEFORE UPDATE ON admin_publish_publications
BEGIN SELECT RAISE(ABORT, 'immutable publication proof'); END;
CREATE TRIGGER IF NOT EXISTS admin_publish_publications_no_delete
BEFORE DELETE ON admin_publish_publications
BEGIN SELECT RAISE(ABORT, 'immutable publication proof'); END;

-- Short-lived job/version-bound local publish credential. Only token hash is
-- stored; the plaintext token is returned once to the authorized owner UI and
-- used as a Bearer credential by the local CLI (never a personal cookie jar).
CREATE TABLE IF NOT EXISTS admin_publish_credentials (
  credential_id TEXT PRIMARY KEY CHECK(length(credential_id) > 0 AND length(credential_id) <= 128),
  job_id TEXT NOT NULL REFERENCES admin_publish_jobs(job_id),
  proposal_id INTEGER NOT NULL,
  proposal_kind TEXT NOT NULL CHECK(proposal_kind IN ('web_proposal', 'topology_proposal')),
  job_version INTEGER NOT NULL CHECK(job_version >= 1),
  token_hash TEXT NOT NULL UNIQUE CHECK(length(token_hash) = 64),
  issued_to TEXT NOT NULL CHECK(length(issued_to) > 0 AND length(issued_to) <= 512),
  origin TEXT NOT NULL CHECK(length(origin) > 0 AND length(origin) <= 512),
  issued_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  revoked_at TEXT,
  use_count INTEGER NOT NULL DEFAULT 0 CHECK(use_count >= 0)
);
CREATE INDEX IF NOT EXISTS admin_publish_credentials_job
  ON admin_publish_credentials(job_id, job_version, credential_id);
CREATE TRIGGER IF NOT EXISTS admin_publish_credentials_no_delete
BEFORE DELETE ON admin_publish_credentials
BEGIN SELECT RAISE(ABORT, 'admin publish credential is append-only'); END;
CREATE TRIGGER IF NOT EXISTS admin_publish_credentials_identity_guard
BEFORE UPDATE OF credential_id, job_id, proposal_id, proposal_kind, job_version, token_hash, issued_to, origin, issued_at, expires_at ON admin_publish_credentials
BEGIN SELECT RAISE(ABORT, 'immutable admin publish credential identity'); END;
