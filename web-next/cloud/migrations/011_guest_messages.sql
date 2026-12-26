-- 011: login-free guest message contacts, admin replies and reliable mail outbox.
--
-- Additive, standalone and idempotent. Re-running is a no-op. It never alters
-- web_clues, public_clues, owner_notification_outbox or any account/review
-- table. Private clue replies are stored ONLY in guest_clue_replies and are
-- never projected into public_clues.
--
-- Contact details (username/email) live only in guest_message_contacts and are
-- read solely by the authenticated admin list/reply endpoints and the mail
-- drain. Recipients are never copied into the outbox: the drain resolves the
-- destination from the contact row of the replied target at send time.

CREATE TABLE IF NOT EXISTS guest_message_contacts (
  target_kind TEXT NOT NULL CHECK(target_kind IN ('public_message','private_clue')),
  target_id TEXT NOT NULL CHECK(length(target_id) > 0 AND length(target_id) <= 128),
  username TEXT NOT NULL CHECK(length(username) >= 1 AND length(username) <= 60),
  email TEXT NOT NULL CHECK(length(email) >= 3 AND length(email) <= 254),
  created_at TEXT NOT NULL,
  PRIMARY KEY(target_kind, target_id)
);

CREATE TRIGGER IF NOT EXISTS guest_message_contacts_no_update
BEFORE UPDATE ON guest_message_contacts
BEGIN SELECT RAISE(ABORT, 'immutable guest contact'); END;

CREATE TRIGGER IF NOT EXISTS guest_message_contacts_no_delete
BEFORE DELETE ON guest_message_contacts
BEGIN SELECT RAISE(ABORT, 'immutable guest contact'); END;

-- One row per admin reply to a public message. The reply text itself lives in
-- the public_clues projection row (source_key = reply_source_key); this table
-- records ownership/idempotency so replays never create a second reply.
CREATE TABLE IF NOT EXISTS guest_public_replies (
  reply_source_key TEXT PRIMARY KEY CHECK(length(reply_source_key) > 0 AND length(reply_source_key) <= 128),
  target_source_key TEXT NOT NULL CHECK(length(target_source_key) > 0 AND length(target_source_key) <= 128),
  idempotency_key TEXT NOT NULL CHECK(length(idempotency_key) > 0 AND length(idempotency_key) <= 128),
  body_sha256 TEXT NOT NULL CHECK(length(body_sha256) = 64),
  created_at TEXT NOT NULL,
  UNIQUE(target_source_key, idempotency_key)
);

CREATE INDEX IF NOT EXISTS guest_public_replies_target
  ON guest_public_replies(target_source_key, created_at);

CREATE TRIGGER IF NOT EXISTS guest_public_replies_no_update
BEFORE UPDATE ON guest_public_replies
BEGIN SELECT RAISE(ABORT, 'immutable guest reply'); END;

CREATE TRIGGER IF NOT EXISTS guest_public_replies_no_delete
BEFORE DELETE ON guest_public_replies
BEGIN SELECT RAISE(ABORT, 'immutable guest reply'); END;

-- Private admin replies to a login-free private clue. Never written to
-- public_clues and never copied onto the public projection.
CREATE TABLE IF NOT EXISTS guest_clue_replies (
  reply_id TEXT PRIMARY KEY CHECK(length(reply_id) > 0 AND length(reply_id) <= 128),
  clue_id INTEGER NOT NULL CHECK(clue_id > 0),
  idempotency_key TEXT NOT NULL CHECK(length(idempotency_key) > 0 AND length(idempotency_key) <= 128),
  body TEXT NOT NULL CHECK(length(trim(body)) > 0 AND length(body) <= 2000),
  created_at TEXT NOT NULL,
  UNIQUE(clue_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS guest_clue_replies_clue
  ON guest_clue_replies(clue_id, created_at);

CREATE TRIGGER IF NOT EXISTS guest_clue_replies_no_update
BEFORE UPDATE ON guest_clue_replies
BEGIN SELECT RAISE(ABORT, 'immutable guest clue reply'); END;

CREATE TRIGGER IF NOT EXISTS guest_clue_replies_no_delete
BEFORE DELETE ON guest_clue_replies
BEGIN SELECT RAISE(ABORT, 'immutable guest clue reply'); END;

-- Durable reply-mail outbox. No recipient address is stored: target_kind +
-- target_id resolve the contact row when the drain attempts delivery.
-- States:
--   pending -> sending -> sent | retryable -> sending | failed | unknown
-- Ambiguous outcomes (timeout/5xx/202/unparseable 200/expired lease) become
-- terminal `unknown` and are never blind-resent.
CREATE TABLE IF NOT EXISTS guest_reply_mail_outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_key TEXT NOT NULL UNIQUE,
  ref TEXT NOT NULL UNIQUE CHECK(length(ref) > 0 AND length(ref) <= 128),
  target_kind TEXT NOT NULL CHECK(target_kind IN ('public_message','private_clue')),
  target_id TEXT NOT NULL CHECK(length(target_id) > 0 AND length(target_id) <= 128),
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN (
    'pending','sending','sent','retryable','unknown','failed'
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
  CHECK(event_key = 'v1:guest_reply:' || ref),
  CHECK(
    (status IN ('pending','retryable') AND lease_until IS NULL)
    OR (status = 'sending' AND lease_until IS NOT NULL)
    OR status IN ('sent','unknown','failed')
  ),
  CHECK(status <> 'sent' OR sent_at IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS guest_reply_mail_outbox_status
  ON guest_reply_mail_outbox(status, next_attempt_at, id);

CREATE INDEX IF NOT EXISTS guest_reply_mail_outbox_updated
  ON guest_reply_mail_outbox(updated_at);
