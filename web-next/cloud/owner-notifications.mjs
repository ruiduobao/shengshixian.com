// Owner notification event ingress and reliable outbound state (M4).
//
// This module is intentionally independent of the clue/public-message write
// logic and of the Tencent SES transport implementation. It is called only
// from the two new-create hooks in clues.mjs:
//   * public_message_created  (createPublicMessage persisted a new message)
//   * private_clue_created    (createClue persisted a new clue)
//
// Guarantees:
// - Only minimal machine-generated metadata is queued or mailed: validated
//   event type and traceable record id.
// - The approved Tencent SES notice template carries the fixed subject, the
//   fixed same-site management entry (/review/) and the fixed Agent handling
//   instruction. Code passes only the single whitelisted template variable
//   {record} built from the validated event type label plus record id; no
//   user text, private content, contact details, attachments, URLs, cookies
//   or free text is sent.
// - The sole recipient address comes from server env OWNER_NOTIFY_EMAIL; it
//   is never accepted from request fields, user records or free text.
// - Delivery is through the independent M2 Tencent transport module
//   ./mail-tencent-ses.mjs (tencentSesConfigured / sendTencentSesOwnerNotice).
// - Durable D1 outbox with a UNIQUE idempotent event key. Definitive
//   not-accepted failures keep a bounded retryable state; timeout/ambiguous
//   outcomes become terminal `unknown` and are never blind-resent.
// - Every public helper used by request hooks swallows notification errors;
//   notification faults must never prevent saving a real message or clue.

const EVENT_TYPES = Object.freeze({
  PUBLIC_MESSAGE_CREATED: 'public_message_created',
  PRIVATE_CLUE_CREATED: 'private_clue_created',
});
const EVENT_TYPE_SET = new Set(Object.values(EVENT_TYPES));
const MAX_ATTEMPTS = 5;
const DEFAULT_TIMEOUT_MS = 6000;
const DEFAULT_MIN_INTERVAL_MS = 60_000;
const DEFAULT_LEASE_MS = 30_000;
const BACKOFF_MS = [60_000, 300_000, 1_800_000, 7_200_000];
const OWNER_EMAIL_ENV = 'OWNER_NOTIFY_EMAIL';
const ENTRY_PATH = '/review/';
const FIXED_INSTRUCTION = '请在 CTAmap 管理入口核对这条记录的编号，按既有审核流程处理，向管理员汇报。';
// Must match M2's single {{record}} notice template variable validation.
const NOTICE_RECORD_RE = /^(新评论|新线索)[ #]?[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$/;
const EVENT_RECORD_LABELS = Object.freeze({
  public_message_created: '新评论',
  private_clue_created: '新线索',
});
const PUBLIC_MESSAGE_ID_RE = /^message:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const PRIVATE_CLUE_ID_RE = /^[1-9]\d{0,15}$/;
const EMAIL_RE = /^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$/;
const SAFE_CODE_RE = /^[A-Za-z0-9_.:-]{1,100}$/;

let tencentSesModulePromise = null;

function logServerEvent(event) {
  try { console.error(JSON.stringify(event)); } catch { /* logging must not hide failures */ }
}

function safeErrorName(error) {
  const value = error && typeof error.name === 'string' ? error.name : 'Error';
  return SAFE_CODE_RE.test(value) ? value.slice(0, 100) : 'Error';
}

function normalizeIso(value) {
  if (typeof value === 'string' && value.trim()) {
    const ms = Date.parse(value);
    if (Number.isFinite(ms)) return new Date(ms).toISOString();
  }
  return new Date().toISOString();
}

function normalizeRecordId(eventType, raw) {
  const value = raw === null || raw === undefined ? '' : String(raw);
  if (eventType === EVENT_TYPES.PUBLIC_MESSAGE_CREATED) {
    return PUBLIC_MESSAGE_ID_RE.test(value) ? value : null;
  }
  if (eventType === EVENT_TYPES.PRIVATE_CLUE_CREATED) {
    if (!PRIVATE_CLUE_ID_RE.test(value)) return null;
    const id = Number(value);
    return Number.isSafeInteger(id) && id > 0 ? String(id) : null;
  }
  return null;
}

function isSingleEmail(value) {
  if (typeof value !== 'string' || !value || value.length > 254) return false;
  if (/[\x00-\x1f\x7f\s,;<>]/.test(value)) return false;
  if (!EMAIL_RE.test(value)) return false;
  const local = value.slice(0, value.lastIndexOf('@'));
  if (local.length > 64 || local.startsWith('.') || local.endsWith('.') || local.includes('..')) return false;
  return true;
}

async function loadTencentSesModule() {
  if (!tencentSesModulePromise) {
    tencentSesModulePromise = import('./mail-tencent-ses.mjs').catch(() => {
      tencentSesModulePromise = null;
      return null;
    });
  }
  return tencentSesModulePromise;
}

// Resolve all notification configuration strictly from server env/bindings.
// Never accepts recipient, origin or transport details from request data.
async function resolveOwnerNotificationConfig(env) {
  const raw = env && typeof env[OWNER_EMAIL_ENV] === 'string' ? env[OWNER_EMAIL_ENV].trim() : '';
  if (!raw) return { ready: false, reason: 'disabled' };
  if (!isSingleEmail(raw)) return { ready: false, reason: 'invalid_recipient' };
  const recipient = raw;

  const injected = env && env.OWNER_NOTIFICATION_TRANSPORT;
  if (injected && typeof injected === 'object' && typeof injected.send === 'function') {
    return {
      ready: true,
      recipient,
      transport: {
        kind: 'injected',
        send: (payload, meta) => injected.send({ record: payload.record }, meta),
      },
    };
  }

  const mod = await loadTencentSesModule();
  if (!mod || typeof mod.tencentSesConfigured !== 'function'
    || typeof mod.sendTencentSesOwnerNotice !== 'function') {
    return { ready: false, reason: 'transport_unavailable' };
  }
  // The transport owns sender/secret/template config and reads the same
  // single OWNER_NOTIFY_EMAIL server env destination internally.
  let configured = false;
  try { configured = mod.tencentSesConfigured(env, 'owner-notice') === true; } catch { configured = false; }
  if (!configured) return { ready: false, reason: 'transport_unconfigured' };
  return {
    ready: true,
    recipient,
    transport: {
      kind: 'tencent-ses',
      send: (payload) => mod.sendTencentSesOwnerNotice(env, { record: payload.record }),
    },
  };
}

export async function ownerNotificationReady(env) {
  try {
    if (!env || !env.DB || typeof env.DB.prepare !== 'function') return false;
    const config = await resolveOwnerNotificationConfig(env);
    return config.ready === true;
  } catch {
    return false;
  }
}

function invalidEventPrepared(createdAt) {
  return {
    queued: false,
    eventType: null,
    recordId: '',
    eventKey: null,
    createdAt,
    reason: 'invalid_event',
  };
}

// Prepare the idempotent outbox INSERT statement for use inside the same D1
// batch() transaction as the new message/clue row. Never throws.
export async function prepareOwnerNotification(env, detail = {}) {
  const createdAt = normalizeIso(detail.createdAt);
  const eventType = typeof detail.eventType === 'string' ? detail.eventType : '';
  if (!EVENT_TYPE_SET.has(eventType)) return invalidEventPrepared(createdAt);
  const recordId = normalizeRecordId(eventType, detail.recordId);
  if (!recordId) return invalidEventPrepared(createdAt);
  const eventKey = `v1:${eventType}:${recordId}`;
  const base = { queued: false, eventType, recordId, eventKey, createdAt, reason: 'invalid_event' };

  let config;
  try { config = await resolveOwnerNotificationConfig(env); } catch { config = { ready: false, reason: 'config_error' }; }
  if (!config.ready) return { ...base, reason: config.reason };
  const db = env && env.DB;
  if (!db || typeof db.prepare !== 'function') return { ...base, reason: 'outbox_unavailable' };
  try {
    const statement = db.prepare(`INSERT INTO owner_notification_outbox(
        event_key,event_type,record_id,status,attempt_count,max_attempts,next_attempt_at,
        lease_until,provider_message_id,last_error_code,created_at,updated_at,sent_at
      ) VALUES(?,?,?,'pending',0,?,?,NULL,NULL,NULL,?,?,NULL)
      ON CONFLICT(event_key) DO NOTHING`)
      .bind(eventKey, eventType, recordId, MAX_ATTEMPTS, createdAt, createdAt, createdAt);
    return { ...base, queued: true, reason: null, statement, config };
  } catch {
    return { ...base, reason: 'outbox_unavailable' };
  }
}

function isMisconfigReason(reason) {
  return reason === 'invalid_recipient'
    || reason === 'transport_unconfigured' || reason === 'transport_unavailable'
    || reason === 'config_error';
}

// Terminal, non-sendable record useful for operators when owner notification
// is misconfigured. Never becomes pending later.
async function recordSuppressedOwnerNotification(env, prepared) {
  if (!prepared || !prepared.eventKey || !prepared.eventType || !prepared.recordId) return;
  const db = env && env.DB;
  if (!db || typeof db.prepare !== 'function') return;
  try {
    await db.prepare(`INSERT INTO owner_notification_outbox(
        event_key,event_type,record_id,status,attempt_count,max_attempts,next_attempt_at,
        lease_until,provider_message_id,last_error_code,created_at,updated_at,sent_at
      ) VALUES(?,?,?,'suppressed',0,?,NULL,NULL,NULL,?,?,?,NULL)
      ON CONFLICT(event_key) DO NOTHING`)
      .bind(prepared.eventKey, prepared.eventType, prepared.recordId, MAX_ATTEMPTS,
        prepared.reason || 'suppressed', prepared.createdAt, prepared.createdAt)
      .run();
  } catch { /* best effort, never affects submission */ }
}

async function noteNotQueued(env, prepared) {
  // Production logs intentionally omit private clue ids, event keys, record
  // ids and recipient data; internal outbox rows keep them in private D1.
  logServerEvent({
    event: 'ctamap.owner_notification_skipped.v1',
    eventType: prepared && prepared.eventType ? prepared.eventType : null,
    state: 'not_queued',
    reason: prepared && prepared.reason ? prepared.reason : 'unknown',
  });
  if (prepared && prepared.eventKey && isMisconfigReason(prepared.reason)) {
    await recordSuppressedOwnerNotification(env, prepared);
  }
}

function logEnqueueFailure(prepared, error) {
  logServerEvent({
    event: 'ctamap.owner_notification_enqueue_failed.v1',
    eventType: prepared && prepared.eventType ? prepared.eventType : null,
    state: 'not_queued',
    cause: safeErrorName(error),
  });
}

// Called after the main message/clue row is persisted. `inTransaction: true`
// means the outbox INSERT already ran in the same successful D1 batch.
// `ctx.waitUntil` (Cloudflare Worker request lifecycle) lets the submission
// response return promptly; direct handler callers/tests await the drain.
export async function completeOwnerNotification(env, prepared, options = {}) {
  try {
    if (!prepared || typeof prepared !== 'object') return;
    if (!prepared.queued) {
      await noteNotQueued(env, prepared);
      return;
    }
    let queued = Boolean(options.inTransaction);
    if (!queued) {
      try {
        await prepared.statement.run();
        queued = true;
      } catch (error) {
        logEnqueueFailure(prepared, error);
        return;
      }
    }
    if (!queued) return;
    const task = drainOwnerNotificationsSafely(env, { max: 1 });
    const ctx = options.ctx;
    if (ctx && typeof ctx.waitUntil === 'function') {
      try {
        ctx.waitUntil(task.catch(() => {}));
        return;
      } catch { /* fall through to inline await */ }
    }
    await task;
  } catch {
    /* notification failures must never affect the submission response */
  }
}

// Build the single whitelisted template variable consumed by the approved
// Tencent SES notice template. The template itself carries the fixed subject,
// same-site management entry (/review/) and Agent instruction; this variable
// holds only machine-trusted event label + record id (no free user text).
function buildOwnerNotificationPayload(row) {
  const recordId = normalizeRecordId(row.event_type, row.record_id);
  if (!recordId) throw Object.assign(new Error('invalid event row'), { code: 'InvalidEventRow' });
  const label = EVENT_RECORD_LABELS[row.event_type];
  if (!label) throw Object.assign(new Error('invalid event row'), { code: 'InvalidEventRow' });
  const record = `${label} ${recordId}`;
  if (!NOTICE_RECORD_RE.test(record)) {
    throw Object.assign(new Error('invalid event row'), { code: 'InvalidEventRow' });
  }
  return { record };
}

function safeCode(value, fallback) {
  if (typeof value !== 'string') return fallback;
  const trimmed = value.trim();
  return SAFE_CODE_RE.test(trimmed) ? trimmed.slice(0, 100) : fallback;
}

function safeMessageId(value) {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  return SAFE_CODE_RE.test(trimmed) ? trimmed.slice(0, 128) : null;
}

function normalizeSendOutcome(value) {
  if (!value || typeof value !== 'object') {
    return { kind: 'unknown', code: 'InvalidResponse' };
  }
  const code = safeCode(value.providerCode ?? value.code, '');
  if (value.outcome === 'unknown') {
    return { kind: 'unknown', code: code || 'Unknown' };
  }
  if (value.outcome === 'accepted' || (value.ok === true && value.accepted !== false)) {
    return { kind: 'accepted', messageId: safeMessageId(value.messageId), code: code || 'OK' };
  }
  if (value.outcome === 'rejected' || value.accepted === false || value.ok === false) {
    return {
      kind: 'rejected',
      retryable: value.retryable === true,
      code: code || 'Rejected',
    };
  }
  return { kind: 'unknown', code: code || 'Unknown' };
}

function normalizeThrownSendError(error) {
  if (error && (error.outcome === 'rejected' || error.accepted === false
    || error.definitiveNotAccepted === true)) {
    return {
      kind: 'rejected',
      retryable: error.retryable === true,
      code: safeCode(error.providerCode ?? error.code, 'Rejected'),
    };
  }
  const code = safeCode(error && error.code, '') || safeCode(error && error.name, 'TransportUnknown');
  return { kind: 'unknown', code };
}

async function sendWithTimeout(send, timeoutMs, controller) {
  let timer = null;
  const timeoutPromise = new Promise((_, reject) => {
    timer = setTimeout(() => {
      try { if (controller) controller.abort(); } catch { /* ignore */ }
      reject(Object.assign(new Error('delivery timeout'), { code: 'TimeoutUnknown', unknown: true }));
    }, timeoutMs);
  });
  try {
    return await Promise.race([Promise.resolve().then(send), timeoutPromise]);
  } finally {
    if (timer !== null) clearTimeout(timer);
  }
}

// Bounded single-step drain. Executes at most one event per call, enforces a
// global minimum interval between attempts, claims via conditional UPDATE +
// lease, and never retries ambiguous/timeout deliveries.
export async function drainOwnerNotifications(env, options = {}) {
  const nowMs = Number.isFinite(options.now) ? options.now : Date.now();
  const nowIso = new Date(nowMs).toISOString();
  const db = env && env.DB;
  if (!db || typeof db.prepare !== 'function') return { attempted: false, reason: 'db_unavailable' };

  let config;
  try { config = await resolveOwnerNotificationConfig(env); } catch { config = { ready: false, reason: 'config_error' }; }
  if (!config.ready) return { attempted: false, reason: config.reason };

  const minIntervalMs = Number.isFinite(options.minIntervalMs) ? options.minIntervalMs : DEFAULT_MIN_INTERVAL_MS;
  const timeoutMs = Number.isFinite(options.timeoutMs) ? options.timeoutMs : DEFAULT_TIMEOUT_MS;
  const leaseMs = Number.isFinite(options.leaseMs) ? options.leaseMs : DEFAULT_LEASE_MS;

  let row = null;
  try {
    // A lease left in `sending` cannot be safely resent: the upstream outcome
    // is unknown, so it becomes terminal unknown rather than retryable.
    await db.prepare(`UPDATE owner_notification_outbox
        SET status='unknown', lease_until=NULL, last_error_code='lease_expired_unknown', updated_at=?
        WHERE status='sending' AND lease_until IS NOT NULL AND lease_until <= ?`)
      .bind(nowIso, nowIso).run();

    const latest = await db.prepare(`SELECT updated_at FROM owner_notification_outbox
        WHERE attempt_count > 0 ORDER BY updated_at DESC LIMIT 1`).first();
    if (latest && typeof latest.updated_at === 'string') {
      const lastMs = Date.parse(latest.updated_at);
      if (Number.isFinite(lastMs) && nowMs - lastMs < minIntervalMs) {
        return { attempted: false, reason: 'cooldown' };
      }
    }

    const leaseUntil = new Date(nowMs + leaseMs).toISOString();
    row = await db.prepare(`UPDATE owner_notification_outbox
        SET status='sending', lease_until=?, updated_at=?, attempt_count=attempt_count+1
        WHERE id = (
          SELECT id FROM owner_notification_outbox
          WHERE status IN ('pending','retryable')
            AND attempt_count < max_attempts
            AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
          ORDER BY id ASC LIMIT 1
        ) AND status IN ('pending','retryable')
        RETURNING *`).bind(leaseUntil, nowIso, nowIso).first();
  } catch {
    return { attempted: false, reason: 'outbox_unavailable' };
  }
  if (!row) return { attempted: false, reason: 'empty' };

  const attempt = Number(row.attempt_count) || 1;
  const maxAttempts = Number(row.max_attempts) > 0 ? Number(row.max_attempts) : MAX_ATTEMPTS;
  let outcome;
  try {
    const payload = buildOwnerNotificationPayload(row);
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    const raw = await sendWithTimeout(
      () => config.transport.send(payload, {
        to: config.recipient,
        eventKey: row.event_key,
        eventType: row.event_type,
        recordId: row.record_id,
        signal: controller ? controller.signal : undefined,
      }),
      timeoutMs,
      controller,
    );
    outcome = normalizeSendOutcome(raw);
  } catch (error) {
    outcome = normalizeThrownSendError(error);
  }

  const errorCode = outcome.kind === 'accepted' ? null : (outcome.code || 'Error');
  let status;
  try {
    if (outcome.kind === 'accepted') {
      status = 'sent';
      await db.prepare(`UPDATE owner_notification_outbox
          SET status='sent', lease_until=NULL, provider_message_id=?, last_error_code=NULL,
              sent_at=?, updated_at=?
          WHERE id=? AND status='sending'`)
        .bind(outcome.messageId || null, nowIso, nowIso, row.id).run();
    } else if (outcome.kind === 'rejected' && outcome.retryable === true && attempt < maxAttempts) {
      status = 'retryable';
      const backoff = BACKOFF_MS[Math.min(Math.max(attempt - 1, 0), BACKOFF_MS.length - 1)];
      const nextAttemptAt = new Date(nowMs + backoff).toISOString();
      await db.prepare(`UPDATE owner_notification_outbox
          SET status='retryable', lease_until=NULL, next_attempt_at=?, last_error_code=?, updated_at=?
          WHERE id=? AND status='sending'`)
        .bind(nextAttemptAt, errorCode, nowIso, row.id).run();
    } else if (outcome.kind === 'rejected') {
      status = 'failed';
      await db.prepare(`UPDATE owner_notification_outbox
          SET status='failed', lease_until=NULL, next_attempt_at=NULL, last_error_code=?, updated_at=?
          WHERE id=? AND status='sending'`)
        .bind(errorCode, nowIso, row.id).run();
    } else {
      status = 'unknown';
      await db.prepare(`UPDATE owner_notification_outbox
          SET status='unknown', lease_until=NULL, next_attempt_at=NULL, last_error_code=?, updated_at=?
          WHERE id=? AND status='sending'`)
        .bind(errorCode || 'Unknown', nowIso, row.id).run();
    }
  } catch (error) {
    // The row remains `sending`; a later drain will convert an expired lease
    // to terminal unknown, never resend blindly.
    logServerEvent({
      event: 'ctamap.owner_notification_state_update_failed.v1',
      eventType: row.event_type,
      state: 'state_update_failed',
      cause: safeErrorName(error),
    });
    return { attempted: true, eventType: row.event_type, status: 'sending', attempt };
  }

  logServerEvent({
    event: 'ctamap.owner_notification_delivery.v1',
    eventType: row.event_type,
    state: status,
    attempt,
    errorCode,
  });
  return {
    attempted: true,
    eventType: row.event_type,
    status,
    attempt,
    errorCode,
  };
}

export async function drainOwnerNotificationsSafely(env, options = {}) {
  try {
    return await drainOwnerNotifications(env, options);
  } catch (error) {
    logServerEvent({
      event: 'ctamap.owner_notification_drain_failed.v1',
      cause: safeErrorName(error),
    });
    return { attempted: false, reason: 'internal_error' };
  }
}

export const OWNER_NOTIFICATION = Object.freeze({
  EVENTS: EVENT_TYPES,
  OWNER_EMAIL_ENV,
  TEMPLATE_VARIABLE: 'record',
  TEMPLATE_RECORD_PREFIXES: Object.freeze({ ...EVENT_RECORD_LABELS }),
  ENTRY_PATH,
  FIXED_INSTRUCTION,
  MAX_ATTEMPTS,
});
