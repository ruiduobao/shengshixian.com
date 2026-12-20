-- Optional account login migration for Cloudflare D1 (email code + GitHub OAuth).
-- Standalone and idempotent: apply this file independently from schema.sql, in
-- any order on the same D1 database. It only creates account_* objects and does
-- not create, alter, or depend on the editor users/sessions tables or any
-- web_*/topology_* collaboration tables from schema.sql. Repeated application
-- is a no-op; existing account rows and sessions are preserved.
CREATE TABLE IF NOT EXISTS account_users (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  disabled INTEGER NOT NULL DEFAULT 0 CHECK(disabled IN (0,1))
);
CREATE TABLE IF NOT EXISTS account_identities (
  provider TEXT NOT NULL CHECK(provider IN ('email','github')),
  subject TEXT NOT NULL,
  user_id TEXT NOT NULL REFERENCES account_users(id),
  created_at TEXT NOT NULL,
  PRIMARY KEY(provider, subject)
);
CREATE INDEX IF NOT EXISTS account_identities_user ON account_identities(user_id);
CREATE TABLE IF NOT EXISTS account_email_codes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  email TEXT NOT NULL,
  code_hash TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  consumed_at TEXT,
  attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
  created_at TEXT NOT NULL,
  provider_message_id TEXT,
  sent_at TEXT
);
CREATE INDEX IF NOT EXISTS account_email_codes_email ON account_email_codes(email, id DESC);
CREATE TABLE IF NOT EXISTS account_sessions (
  hash TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES account_users(id),
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS account_sessions_user ON account_sessions(user_id);
CREATE INDEX IF NOT EXISTS account_sessions_expiry ON account_sessions(expires_at);
CREATE TABLE IF NOT EXISTS account_oauth_states (
  state_hash TEXT PRIMARY KEY,
  binding_hash TEXT NOT NULL,
  code_verifier TEXT NOT NULL,
  return_to TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  used_at TEXT
);
CREATE INDEX IF NOT EXISTS account_oauth_states_expiry ON account_oauth_states(expires_at);
CREATE TABLE IF NOT EXISTS account_rate_limits (
  subject TEXT NOT NULL,
  window_start INTEGER NOT NULL,
  count INTEGER NOT NULL DEFAULT 0 CHECK(count >= 0),
  PRIMARY KEY(subject, window_start)
);
