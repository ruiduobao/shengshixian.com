-- Incremental additive migration for owner notification outbox (M4).
--
-- Independently applicable as a standalone additive SQL script: it creates
-- only owner_notification_outbox and its indexes. It does not touch, require
-- or alter web_clues, public_clues, legacy 308 imports, accounts, review,
-- topology or any 005/006 object. Re-running is a no-op.
--
-- It deliberately performs NO historical backfill: rows created before the
-- notification hook/migration existed (including imported 308 guestbook rows)
-- never become pending outbound events.
CREATE TABLE IF NOT EXISTS owner_notification_outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_key TEXT NOT NULL UNIQUE,
  event_type TEXT NOT NULL CHECK(event_type IN ('public_message_created','private_clue_created')),
  record_id TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN (
    'pending','sending','sent','retryable','unknown','failed','suppressed'
  )),
  attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
  max_attempts INTEGER NOT NULL DEFAULT 5 CHECK(max_attempts > 0),
  next_attempt_at TEXT,
  lease_until TEXT,
  provider_message_id TEXT,
  last_error_code TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  sent_at TEXT,
  CHECK(event_key = 'v1:' || event_type || ':' || record_id),
  CHECK(length(trim(record_id)) > 0)
);
CREATE INDEX IF NOT EXISTS owner_notification_outbox_status
  ON owner_notification_outbox(status, next_attempt_at, id);
CREATE INDEX IF NOT EXISTS owner_notification_outbox_updated
  ON owner_notification_outbox(updated_at);
