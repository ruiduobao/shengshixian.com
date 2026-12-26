-- 009: isolated public-intake contribution queue (AI/agent submissions).
-- Additive and self-contained. Nothing here references web_proposals,
-- reviewed_attribute_patches, topology_features or any published/base table,
-- so applying this migration can never make a public submission effective.
-- Every accepted submission is status='pending' and stays inert until an
-- out-of-band human review moves it. Re-running this file is a no-op.
CREATE TABLE IF NOT EXISTS public_intake_proposals (
  id TEXT PRIMARY KEY CHECK(length(id) > 0 AND length(id) <= 64),
  dedupe_key TEXT NOT NULL CHECK(length(dedupe_key) = 64),
  idempotency_key TEXT CHECK(idempotency_key IS NULL OR (length(idempotency_key) > 0 AND length(idempotency_key) <= 128)),
  subject_hash TEXT NOT NULL CHECK(length(subject_hash) = 32),
  agent_label TEXT CHECK(agent_label IS NULL OR length(agent_label) <= 200),
  agent_ua TEXT CHECK(agent_ua IS NULL OR length(agent_ua) <= 512),
  year INTEGER NOT NULL CHECK(year BETWEEN 1949 AND 2026),
  level TEXT NOT NULL CHECK(level IN ('province', 'prefecture', 'county')),
  province TEXT NOT NULL CHECK(length(province) = 6),
  feature_id TEXT NOT NULL CHECK(length(feature_id) > 0 AND length(feature_id) <= 256),
  field TEXT NOT NULL CHECK(field IN ('name', 'code', 'note')),
  new_value TEXT NOT NULL CHECK(length(new_value) > 0 AND length(new_value) <= 500),
  reason TEXT NOT NULL CHECK(length(reason) > 0 AND length(reason) <= 2000),
  evidence_json TEXT NOT NULL CHECK(json_valid(evidence_json)),
  baseline_json TEXT CHECK(baseline_json IS NULL OR json_valid(baseline_json)),
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'triaged', 'adopted', 'rejected')),
  triage_note TEXT CHECK(triage_note IS NULL OR length(triage_note) <= 2000),
  created_at TEXT NOT NULL,
  updated_at TEXT
);

-- One live pending row per content summary: identical submissions dedupe to a
-- 409 instead of piling up. Non-pending rows are excluded so a rejected item
-- can be re-submitted after new evidence.
CREATE UNIQUE INDEX IF NOT EXISTS public_intake_proposals_pending_dedupe
  ON public_intake_proposals(dedupe_key) WHERE status = 'pending';

-- Idempotency-Key replays (optional header) resolve to one stored row.
CREATE UNIQUE INDEX IF NOT EXISTS public_intake_proposals_idempotency
  ON public_intake_proposals(idempotency_key) WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS public_intake_proposals_status
  ON public_intake_proposals(status, id DESC);

CREATE INDEX IF NOT EXISTS public_intake_proposals_subject
  ON public_intake_proposals(year, level, province, feature_id);
