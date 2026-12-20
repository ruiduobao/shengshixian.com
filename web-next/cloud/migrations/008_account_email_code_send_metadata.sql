-- Additive nullable OTP accepted-send metadata for an existing pre-008 DB.
-- Apply once to an existing account_email_codes table for optional metadata.
-- Fresh databases from updated accounts.sql already contain these columns.
-- No rows are backfilled: old rows keep NULL and make no accepted-send claim.
ALTER TABLE account_email_codes ADD COLUMN provider_message_id TEXT;
ALTER TABLE account_email_codes ADD COLUMN sent_at TEXT;
