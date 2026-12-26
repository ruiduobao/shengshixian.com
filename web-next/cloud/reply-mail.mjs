// Guest reply mail delivery and durable outbox for CTAmap.
//
// Worker-only pure ESM + WebCrypto (TC3-HMAC-SHA256). No Node builtins, no npm
// SDK, never imported by the browser. It reuses the fixed Tencent Cloud SES
// protocol constants from ./mail-tencent-ses.mjs (API 2020-10-02 SendEmail on
// ses.tencentcloudapi.com, service "ses") and the same security contract:
//
//   * The provider must be explicitly enabled with
//       GUEST_REPLY_EMAIL_PROVIDER=tencent-ses
//     It is NEVER implied by AUTH_EMAIL_PROVIDER (login OTP). Any other value,
//     including unset, leaves delivery disabled.
//   * Credentials/sender/region/templates come only from validated Worker
//     secrets/env: AUTH_EMAIL_FROM (existing verified sender), TENCENT_SES_SECRET_ID,
//     TENCENT_SES_SECRET_KEY, TENCENT_SES_REGION (ap-guangzhou|ap-hongkong),
//     TENCENT_SES_GUEST_REPLY_TEMPLATE_ID (public reply notice template,
//     single variable {{record}}), TENCENT_SES_PRIVATE_REPLY_TEMPLATE_ID
//     (private clue reply template, single variable {{reply}}), optional
//     TENCENT_SES_ALLOWED_RECIPIENTS exact-address allowlist.
//   * Partial/malformed configuration fails closed: no network access, no
//     fetch, no error detail beyond a safe code. Replies are still stored and
//     queued (status=pending) so an operator can enable the provider later.
//   * The destination is resolved at send time from guest_message_contacts for
//     the replied target; it is never accepted from a request, never stored in
//     the outbox, never logged and never placed in a template variable.
//   * Public reply notices carry only {{record}} = "新回复 reply:<uuid>".
//     Private clue replies carry only {{reply}} = the bounded admin reply text
//     (1-2000 chars, control characters rejected) so the guest receives the
//     private reply directly without any public site link or login.
//   * Redirects rejected, 5s timeout, bounded response read. HTTP 200 with a
//     formal MessageId is the only accepted outcome; 202, 5xx, timeouts,
//     network errors and malformed bodies become terminal `unknown` and are
//     never blind-resent. Only explicit rate-limit rejections are retryable
//     (bounded attempt count with backoff).
//   * Provider response bodies, raw messages, addresses, secrets and
//     signatures are never logged or returned.

import {
  TENCENT_SES_REGIONS,
  TENCENT_SES_TIMEOUT_MS,
  signTencentSesRequest,
} from './mail-tencent-ses.mjs';

const enc = new TextEncoder();

export const GUEST_REPLY_PROVIDER = 'tencent-ses';
export const GUEST_REPLY_PROVIDER_ENV = 'GUEST_REPLY_EMAIL_PROVIDER';
export const GUEST_REPLY_PUBLIC_TEMPLATE_ENV = 'TENCENT_SES_GUEST_REPLY_TEMPLATE_ID';
export const GUEST_REPLY_PRIVATE_TEMPLATE_ENV = 'TENCENT_SES_PRIVATE_REPLY_TEMPLATE_ID';
export const GUEST_REPLY_PUBLIC_SUBJECT = 'CTAmap 留言回复通知';
export const GUEST_REPLY_PRIVATE_SUBJECT = 'CTAmap 线索回复通知';

export const GUEST_REPLY_KINDS = Object.freeze(['public_message', 'private_clue']);
const KIND_SET = new Set(GUEST_REPLY_KINDS);

const MAX_ATTEMPTS = 5;
const DEFAULT_TIMEOUT_MS = 6000;
const DEFAULT_LEASE_MS = 30_000;
const BACKOFF_MS = [60_000, 300_000, 1_800_000, 7_200_000];
const MAX_RESPONSE_BYTES = 65536;
const MAX_REPLY_TEXT = 2000;

const EMAIL_RE = /^[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/;
const TEMPLATE_ID_RE = /^[1-9][0-9]{0,14}$/;
const SAFE_CODE_RE = /^[A-Za-z0-9_.:-]{1,100}$/;
const SAFE_PROVIDER_CODE_RE = /^[A-Za-z0-9_.-]{1,128}$/;
const SAFE_ID_RE = /^[A-Za-z0-9._:-]{1,128}$/;
const PUBLIC_REF_RE = /^reply:[0-9a-f-]{36}$/;
const PUBLIC_TARGET_RE = /^message:[0-9a-f-]{36}$/;
const PRIVATE_REF_RE = /^private-reply:[0-9a-f-]{36}$/;
const PRIVATE_TARGET_RE = /^[1-9][0-9]{0,15}$/;
const PUBLIC_RECORD_RE = /^新回复 reply:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
// Multi-line admin reply text: allow newline/tab, reject every other control.
const REPLY_CTRL_RE = /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/;

const RATE_LIMIT_CODES = new Set([
  'RequestLimitExceeded',
  'FailedOperation.FrequencyLimit',
  'FailedOperation.ExceedSendLimit',
  'FailedOperation.TemporaryBlocked',
]);

let lastDrainNow = 0;

function logServerEvent(event) {
  try { console.error(JSON.stringify(event)); } catch { /* logging must not hide failures */ }
}

function safeErrorName(error) {
  const value = error && typeof error.name === 'string' ? error.name : 'Error';
  return SAFE_CODE_RE.test(value) ? value.slice(0, 100) : 'Error';
}

function safeCode(value, fallback) {
  if (typeof value !== 'string') return fallback;
  const trimmed = value.trim();
  return SAFE_CODE_RE.test(trimmed) ? trimmed.slice(0, 100) : fallback;
}

function safeProviderCode(value, fallback) {
  if (typeof value !== 'string') return fallback;
  const trimmed = value.trim();
  if (!trimmed || trimmed.length > 128 || !SAFE_PROVIDER_CODE_RE.test(trimmed)) return fallback;
  return trimmed;
}

function safeMessageId(value) {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  return trimmed && trimmed.length <= 128 && SAFE_ID_RE.test(trimmed) ? trimmed : null;
}

function safeIdentifier(value) {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  return trimmed && trimmed.length <= 128 && SAFE_ID_RE.test(trimmed) ? trimmed : null;
}

function normalizeEmail(value) {
  if (typeof value !== 'string') return null;
  if (/[\x00-\x1f\x7f]/.test(value)) return null;
  const email = value.trim().toLowerCase();
  if (!email || email.length > 254 || /\s/.test(email)) return null;
  if (!EMAIL_RE.test(email)) return null;
  return email;
}

function readSecretText(value, max) {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  if (!trimmed || trimmed.length > max || /[\x00-\x1f\x7f]/.test(trimmed)) return null;
  return trimmed;
}

function readTemplateId(value) {
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!TEMPLATE_ID_RE.test(trimmed)) return null;
    const numeric = Number(trimmed);
    return Number.isSafeInteger(numeric) && numeric > 0 ? numeric : null;
  }
  if (typeof value === 'number' && Number.isSafeInteger(value) && value > 0) {
    return String(value).length <= 15 ? value : null;
  }
  return null;
}

function readSender(env) {
  if (!env || typeof env !== 'object') return null;
  // Reuse the existing verified sender; guest replies do not add a second one.
  const raw = env.AUTH_EMAIL_FROM;
  if (typeof raw !== 'string') return null;
  const value = raw.trim();
  if (!value || value.length > 512 || /[\x00-\x1f\x7f]/.test(value)) return null;
  const bracketed = /^(.*)<([^<>]+)>\s*$/.exec(value);
  if (bracketed) {
    const display = bracketed[1].trim();
    if (display && /[<>:]/.test(display)) return null;
    const address = normalizeEmail(bracketed[2]);
    if (!address) return null;
    return display ? `${display} <${address}>` : `<${address}>`;
  }
  return normalizeEmail(value);
}

function readRegion(env) {
  if (!env || typeof env !== 'object') return null;
  const raw = env.TENCENT_SES_REGION;
  if (typeof raw !== 'string' || /[\x00-\x1f\x7f]/.test(raw)) return null;
  const region = raw.trim().toLowerCase();
  return TENCENT_SES_REGIONS.includes(region) ? region : null;
}

function readAllowedRecipients(env) {
  if (!env || typeof env !== 'object') return { ok: false, set: null };
  const raw = env.TENCENT_SES_ALLOWED_RECIPIENTS;
  if (raw === undefined || raw === null) return { ok: true, set: null };
  if (typeof raw !== 'string' || /[\x00-\x1f\x7f]/.test(raw)) return { ok: false, set: null };
  const trimmed = raw.trim();
  if (!trimmed) return { ok: true, set: null };
  const parts = trimmed.split(',');
  if (parts.length > 100) return { ok: false, set: null };
  const set = new Set();
  for (const part of parts) {
    const email = normalizeEmail(part);
    if (!email) return { ok: false, set: null };
    set.add(email);
  }
  return { ok: true, set };
}

export function guestReplyProviderSelected(env) {
  if (!env || typeof env !== 'object') return false;
  const raw = env[GUEST_REPLY_PROVIDER_ENV];
  if (typeof raw !== 'string') return false;
  // Explicit switch only: AUTH_EMAIL_PROVIDER never enables guest replies.
  return raw.trim().toLowerCase() === GUEST_REPLY_PROVIDER;
}

function readConfig(env) {
  if (!guestReplyProviderSelected(env)) return null;
  const sender = readSender(env);
  if (!sender) return null;
  const secretId = readSecretText(env.TENCENT_SES_SECRET_ID, 256);
  const secretKey = readSecretText(env.TENCENT_SES_SECRET_KEY, 512);
  if (!secretId || !secretKey) return null;
  const region = readRegion(env);
  if (!region) return null;
  const allowed = readAllowedRecipients(env);
  if (!allowed.ok) return null;
  const publicTemplate = readTemplateId(env[GUEST_REPLY_PUBLIC_TEMPLATE_ENV]);
  const privateTemplate = readTemplateId(env[GUEST_REPLY_PRIVATE_TEMPLATE_ENV]);
  let transport = null;
  const injected = env.GUEST_REPLY_MAIL_TRANSPORT;
  if (injected && typeof injected === 'object' && typeof injected.send === 'function') {
    transport = injected;
  }
  return {
    sender,
    secretId,
    secretKey,
    region,
    allowedRecipients: allowed.set,
    templates: {
      public_message: publicTemplate,
      private_clue: privateTemplate,
    },
    transport,
  };
}

export function guestReplyMailConfigured(env, kind = null) {
  let config;
  try { config = readConfig(env); } catch { config = null; }
  if (!config) return false;
  if (kind === null || kind === undefined) {
    return Boolean(config.templates.public_message || config.templates.private_clue);
  }
  if (!KIND_SET.has(kind)) return false;
  return Boolean(config.templates[kind]);
}

function normalizeReplyText(value) {
  if (typeof value !== 'string') return null;
  const normalized = value.replace(/\r\n?/g, '\n').trim();
  if (!normalized) return null;
  if (normalized.length > MAX_REPLY_TEXT) return null;
  if (REPLY_CTRL_RE.test(normalized)) return null;
  return normalized;
}

// TC3-HMAC-SHA256 signing is imported from ./mail-tencent-ses.mjs
// (signTencentSesRequest): one shared implementation, fixed SES endpoint and
// signed headers, no network access. Tests drive it through a stubbed fetch.

function baseResult(kind) {
  return {
    ok: false,
    provider: GUEST_REPLY_PROVIDER,
    kind,
    outcome: 'rejected',
    accepted: false,
    deliveryVerified: false,
    httpStatus: 0,
    providerCode: 'InvalidInput',
    rateLimited: false,
    retryable: false,
    messageId: null,
    requestId: null,
  };
}

function rejectedResult(kind, providerCode, httpStatus = 0, extra = {}) {
  return { ...baseResult(kind), providerCode, httpStatus, ...extra };
}

function unknownResult(kind, providerCode, httpStatus = 0, extra = {}) {
  return { ...baseResult(kind), outcome: 'unknown', providerCode, httpStatus, ...extra };
}

function acceptedResult(kind, messageId, requestId, httpStatus) {
  return {
    ...baseResult(kind),
    ok: true,
    outcome: 'accepted',
    accepted: true,
    providerCode: 'OK',
    httpStatus,
    messageId,
    requestId,
  };
}

function buildPayload(config, kind, to, variables) {
  const templateId = config.templates[kind];
  if (!templateId) return { error: 'TemplateNotConfigured' };
  if (config.allowedRecipients && !config.allowedRecipients.has(to)) {
    return { error: 'TargetNotConfigured' };
  }
  if (!variables || typeof variables !== 'object' || Array.isArray(variables)) {
    return { error: 'InvalidInput' };
  }
  const keys = Object.keys(variables);
  let templateData;
  let subject;
  if (kind === 'public_message') {
    if (keys.length !== 1 || keys[0] !== 'record') return { error: 'InvalidInput' };
    const record = typeof variables.record === 'string' ? variables.record.trim() : '';
    if (!record || record.length > 80 || !PUBLIC_RECORD_RE.test(record)) return { error: 'InvalidInput' };
    templateData = JSON.stringify({ record });
    subject = GUEST_REPLY_PUBLIC_SUBJECT;
  } else if (kind === 'private_clue') {
    if (keys.length !== 1 || keys[0] !== 'reply') return { error: 'InvalidInput' };
    const reply = normalizeReplyText(variables.reply);
    if (!reply) return { error: 'InvalidInput' };
    templateData = JSON.stringify({ reply });
    subject = GUEST_REPLY_PRIVATE_SUBJECT;
  } else {
    return { error: 'InvalidInput' };
  }
  return {
    payload: {
      FromEmailAddress: config.sender,
      Destination: [to],
      Subject: subject,
      TriggerType: 0,
      Template: { TemplateID: templateId, TemplateData: templateData },
    },
  };
}

function isTimeoutError(error, signal) {
  if (signal && signal.aborted) return true;
  const name = error && typeof error === 'object' ? error.name : '';
  return name === 'TimeoutError' || name === 'AbortError';
}

async function readBoundedText(response, limit) {
  const headers = response && typeof response === 'object' ? response.headers : null;
  if (headers && typeof headers.get === 'function') {
    const rawLength = headers.get('content-length');
    if (rawLength !== null && rawLength !== undefined) {
      const length = Number(rawLength);
      if (Number.isFinite(length) && length > limit) {
        if (response.body && typeof response.body.cancel === 'function') {
          await response.body.cancel().catch(() => {});
        }
        throw new Error('response too large');
      }
    }
  }
  if (response.body && typeof response.body.getReader === 'function') {
    const reader = response.body.getReader();
    const chunks = [];
    let total = 0;
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        const chunk = value instanceof Uint8Array ? value : new Uint8Array(value);
        total += chunk.byteLength;
        if (total > limit) {
          await reader.cancel().catch(() => {});
          throw new Error('response too large');
        }
        chunks.push(chunk);
      }
    } finally {
      try { reader.releaseLock(); } catch { /* already released */ }
    }
    const merged = new Uint8Array(total);
    let offset = 0;
    for (const chunk of chunks) {
      merged.set(chunk, offset);
      offset += chunk.byteLength;
    }
    return new TextDecoder().decode(merged);
  }
  if (typeof response.text === 'function') {
    const text = await response.text();
    if (typeof text !== 'string' || text.length > limit) throw new Error('response too large');
    return text;
  }
  throw new Error('response body unavailable');
}

function parseProviderResponse(status, text, kind) {
  let data = null;
  try { data = JSON.parse(text); } catch { data = null; }
  const envelope = data && typeof data === 'object' && !Array.isArray(data)
    && data.Response && typeof data.Response === 'object' && !Array.isArray(data.Response)
    ? data.Response
    : null;
  const requestId = safeIdentifier(envelope?.RequestId);
  const rawError = envelope && Object.prototype.hasOwnProperty.call(envelope, 'Error')
    ? envelope.Error
    : null;
  const hasError = rawError !== null && rawError !== undefined;
  const errorCode = hasError && rawError && typeof rawError === 'object' && !Array.isArray(rawError)
    ? safeProviderCode(rawError.Code, null)
    : null;

  if (hasError) {
    const fallbackCode = status === 200
      ? 'ProviderError'
      : (status === 429 ? 'RequestLimitExceeded' : `HTTP_${status || 0}`);
    const code = errorCode || fallbackCode;
    const rateLimited = status === 429 || RATE_LIMIT_CODES.has(code);
    if (status >= 500) {
      return unknownResult(kind, code, status, { requestId });
    }
    return rejectedResult(kind, code, status, { requestId, rateLimited, retryable: rateLimited });
  }
  if (status === 429) {
    return rejectedResult(kind, 'RequestLimitExceeded', status, {
      requestId, rateLimited: true, retryable: true,
    });
  }
  if (status >= 400 && status <= 499) {
    return rejectedResult(kind, `HTTP_${status}`, status, { requestId });
  }
  if (status >= 500) {
    return unknownResult(kind, `HTTP_${status}`, status, { requestId });
  }
  if (status !== 200) {
    return unknownResult(kind, `HTTP_${status || 0}`, status, { requestId });
  }
  if (!envelope) return unknownResult(kind, 'InvalidResponse', status);
  const messageId = safeIdentifier(envelope.MessageId);
  if (!messageId) return unknownResult(kind, 'InvalidResponse', status, { requestId });
  return acceptedResult(kind, messageId, requestId, status);
}

async function sendWithConfig(config, { kind, to, variables }) {
  if (!KIND_SET.has(kind)) return rejectedResult(kind, 'InvalidInput');
  const recipient = normalizeEmail(to);
  if (!recipient) return rejectedResult(kind, 'InvalidInput');
  const built = buildPayload(config, kind, recipient, variables);
  if (!built || built.error) return rejectedResult(kind, built?.error || 'InvalidInput');

  const timestamp = Math.floor(Date.now() / 1000);
  let signed;
  try {
    signed = await signTencentSesRequest({
      secretId: config.secretId,
      secretKey: config.secretKey,
      region: config.region,
      payload: built.payload,
      timestamp,
    });
  } catch {
    return rejectedResult(kind, 'SignError');
  }

  const fetchImpl = globalThis.fetch;
  if (typeof fetchImpl !== 'function') return unknownResult(kind, 'NetworkError', 0);

  let response;
  try {
    response = await fetchImpl(signed.url, {
      method: 'POST',
      headers: signed.headers,
      body: signed.body,
      redirect: 'error',
      signal: AbortSignal.timeout(TENCENT_SES_TIMEOUT_MS),
    });
  } catch (error) {
    return unknownResult(kind, isTimeoutError(error, null) ? 'Timeout' : 'NetworkError', 0);
  }
  if (!response || typeof response !== 'object') {
    return unknownResult(kind, 'InvalidResponse', 0);
  }
  const status = Number.isInteger(response.status) ? response.status : 0;
  let text;
  try {
    text = await readBoundedText(response, MAX_RESPONSE_BYTES);
  } catch (error) {
    return unknownResult(kind, isTimeoutError(error, null) ? 'Timeout' : 'InvalidResponse', status);
  }
  return parseProviderResponse(status, text, kind);
}

// Low-level send used by the drain and direct tests. No network happens when
// configuration is incomplete (returns NotConfigured without touching fetch).
export async function sendGuestReplyMail(env, { kind, to, variables } = {}) {
  try {
    const config = readConfig(env);
    if (!config) return rejectedResult(kind, 'NotConfigured');
    if (config.transport) {
      const recipient = normalizeEmail(to);
      if (!recipient) return rejectedResult(kind, 'InvalidInput');
      const built = buildPayload(config, kind, recipient, variables);
      if (!built || built.error) return rejectedResult(kind, built?.error || 'InvalidInput');
      const raw = await sendWithTimeout(
        () => config.transport.send({
          kind,
          to: recipient,
          variables: { ...variables },
          templateId: config.templates[kind],
          payload: built.payload,
        }),
        DEFAULT_TIMEOUT_MS,
        null,
      );
      return raw;
    }
    return await sendWithConfig(config, { kind, to, variables });
  } catch {
    return unknownResult(kind, 'ProviderError', 0);
  }
}

// ---- Outbox ---------------------------------------------------------------

function eventKeyFor(ref) {
  return `v1:guest_reply:${ref}`;
}

function validRefTarget(kind, ref, targetId) {
  if (!KIND_SET.has(kind)) return false;
  if (typeof ref !== 'string' || typeof targetId !== 'string') return false;
  if (!SAFE_ID_RE.test(ref) || !SAFE_ID_RE.test(targetId)) return false;
  if (kind === 'public_message') {
    return PUBLIC_REF_RE.test(ref) && PUBLIC_TARGET_RE.test(targetId);
  }
  return PRIVATE_REF_RE.test(ref) && PRIVATE_TARGET_RE.test(targetId);
}

// Prepare the idempotent outbox INSERT. Always queues (even when delivery is
// unconfigured) so the reply is durable and can be delivered once the provider
// is enabled. Never throws.
export async function prepareGuestReplyMail(env, detail = {}) {
  const { kind, ref, targetId } = detail;
  const createdAt = typeof detail.createdAt === 'string' && detail.createdAt.trim()
    ? detail.createdAt.trim()
    : new Date().toISOString();
  if (!validRefTarget(kind, ref, targetId)) {
    return { queued: false, reason: 'invalid_event', kind: kind || null, ref: null, eventKey: null };
  }
  const eventKey = eventKeyFor(ref);
  const base = { kind, ref, targetId, eventKey, createdAt, queued: false };
  const db = env && env.DB;
  if (!db || typeof db.prepare !== 'function') return { ...base, reason: 'outbox_unavailable' };
  try {
    const statement = db.prepare(`INSERT INTO guest_reply_mail_outbox(
        event_key, ref, target_kind, target_id, status, attempt_count, max_attempts,
        next_attempt_at, lease_until, provider_message_id, last_error_code,
        created_at, updated_at, sent_at
      ) VALUES(?,?,?,?,'pending',0,?,NULL,NULL,NULL,NULL,?,?,NULL)
      ON CONFLICT(event_key) DO NOTHING`)
      .bind(eventKey, ref, kind, targetId, MAX_ATTEMPTS, createdAt, createdAt);
    return { ...base, queued: true, reason: null, statement };
  } catch {
    return { ...base, reason: 'outbox_unavailable' };
  }
}

// Run the prepared INSERT (if it wasn't part of an atomic batch) and attempt a
// bounded drain. Never throws; failures never affect the reply response.
export async function completeGuestReplyMail(env, prepared, options = {}) {
  try {
    if (!prepared || typeof prepared !== 'object') return;
    if (!prepared.queued) {
      logServerEvent({
        event: 'ctamap.guest_reply_mail_skipped.v1',
        kind: prepared.kind || null,
        state: 'not_queued',
        reason: prepared.reason || 'unknown',
      });
      return;
    }
    let queued = Boolean(options.inTransaction);
    if (!queued) {
      try {
        await prepared.statement.run();
        queued = true;
      } catch (error) {
        logServerEvent({
          event: 'ctamap.guest_reply_mail_enqueue_failed.v1',
          kind: prepared.kind || null,
          state: 'not_queued',
          cause: safeErrorName(error),
        });
        return;
      }
    }
    if (!queued) return;
    const task = drainGuestReplyMailSafely(env, { max: 1 });
    const ctx = options.ctx;
    if (ctx && typeof ctx.waitUntil === 'function') {
      try {
        ctx.waitUntil(task.catch(() => {}));
        return;
      } catch { /* fall through to inline await */ }
    }
    await task;
  } catch {
    /* reply mail must never break the reply response */
  }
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

async function markRowFailed(db, row, nowIso, code) {
  await db.prepare(`UPDATE guest_reply_mail_outbox
      SET status='failed', lease_until=NULL, next_attempt_at=NULL, last_error_code=?, updated_at=?
      WHERE id=? AND status='sending'`)
    .bind(code, nowIso, row.id).run();
  return 'failed';
}

function replyRecordFor(row) {
  if (row.target_kind === 'public_message') {
    const record = `新回复 ${row.ref}`;
    if (!PUBLIC_RECORD_RE.test(record)) return null;
    return { record };
  }
  return null;
}

// Bounded single-step drain: claims at most one due row for an enabled kind,
// resolves the recipient and template variables from the database only, and
// never blind-resends an ambiguous outcome.
export async function drainGuestReplyMail(env, options = {}) {
  const nowMs = Number.isFinite(options.now) ? options.now : Date.now();
  const nowIso = new Date(nowMs).toISOString();
  const db = env && env.DB;
  if (!db || typeof db.prepare !== 'function') return { attempted: false, reason: 'db_unavailable' };

  let config;
  try { config = readConfig(env); } catch { config = null; }
  if (!config) return { attempted: false, reason: 'transport_unconfigured' };
  const kinds = GUEST_REPLY_KINDS.filter((kind) => Boolean(config.templates[kind]));
  if (kinds.length === 0) return { attempted: false, reason: 'template_unconfigured' };

  const timeoutMs = Number.isFinite(options.timeoutMs) ? options.timeoutMs : DEFAULT_TIMEOUT_MS;
  const leaseMs = Number.isFinite(options.leaseMs) ? options.leaseMs : DEFAULT_LEASE_MS;

  let row = null;
  try {
    // An expired `sending` lease has an unknown upstream outcome: terminal
    // unknown, never retried.
    await db.prepare(`UPDATE guest_reply_mail_outbox
        SET status='unknown', lease_until=NULL, last_error_code='lease_expired_unknown', updated_at=?
        WHERE status='sending' AND lease_until IS NOT NULL AND lease_until <= ?`)
      .bind(nowIso, nowIso).run();

    const leaseUntil = new Date(nowMs + leaseMs).toISOString();
    const placeholders = kinds.map(() => '?').join(',');
    row = await db.prepare(`UPDATE guest_reply_mail_outbox
        SET status='sending', lease_until=?, updated_at=?, attempt_count=attempt_count+1
        WHERE id = (
          SELECT id FROM guest_reply_mail_outbox
          WHERE target_kind IN (${placeholders})
            AND status IN ('pending','retryable')
            AND attempt_count < max_attempts
            AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
          ORDER BY id ASC LIMIT 1
        ) AND status IN ('pending','retryable')
        RETURNING *`).bind(leaseUntil, nowIso, ...kinds, nowIso).first();
  } catch {
    return { attempted: false, reason: 'outbox_unavailable' };
  }
  if (!row) return { attempted: false, reason: 'empty' };

  const attempt = Number(row.attempt_count) || 1;
  const maxAttempts = Number(row.max_attempts) > 0 ? Number(row.max_attempts) : MAX_ATTEMPTS;
  let status;
  let errorCode = null;

  // Resolve recipient + template variables strictly from server-side storage.
  let recipient = null;
  let variables = null;
  let invalidCode = null;
  try {
    const contact = await db.prepare(`SELECT email FROM guest_message_contacts
        WHERE target_kind=? AND target_id=?`).bind(row.target_kind, row.target_id).first();
    if (!contact || typeof contact.email !== 'string') {
      invalidCode = 'recipient_missing';
    } else {
      recipient = normalizeEmail(contact.email);
      if (!recipient) invalidCode = 'recipient_invalid';
    }
  } catch (error) {
    // Could not read the contact: nothing was sent, safe to retry later.
    try {
      const backoff = BACKOFF_MS[Math.min(Math.max(attempt - 1, 0), BACKOFF_MS.length - 1)];
      const nextAttemptAt = new Date(nowMs + backoff).toISOString();
      if (attempt < maxAttempts) {
        await db.prepare(`UPDATE guest_reply_mail_outbox
            SET status='retryable', lease_until=NULL, next_attempt_at=?, last_error_code=?, updated_at=?
            WHERE id=? AND status='sending'`)
          .bind(nextAttemptAt, 'contact_lookup_failed', nowIso, row.id).run();
        status = 'retryable';
      } else {
        status = await markRowFailed(db, row, nowIso, 'contact_lookup_failed');
      }
    } catch {
      return { attempted: true, targetKind: row.target_kind, status: 'sending', attempt };
    }
    logServerEvent({
      event: 'ctamap.guest_reply_mail_delivery.v1',
      targetKind: row.target_kind,
      state: status,
      attempt,
      errorCode: safeErrorName(error),
    });
    return { attempted: true, targetKind: row.target_kind, status, attempt, errorCode: 'contact_lookup_failed' };
  }

  if (!invalidCode) {
    if (row.target_kind === 'public_message') {
      variables = replyRecordFor(row);
      if (!variables) invalidCode = 'InvalidEventRow';
    } else {
      try {
        const replyRow = await db.prepare(`SELECT body FROM guest_clue_replies WHERE reply_id=?`)
          .bind(row.ref).first();
        const text = replyRow && typeof replyRow.body === 'string' ? normalizeReplyText(replyRow.body) : null;
        if (!text) invalidCode = 'reply_missing';
        else variables = { reply: text };
      } catch {
        try {
          const backoff = BACKOFF_MS[Math.min(Math.max(attempt - 1, 0), BACKOFF_MS.length - 1)];
          const nextAttemptAt = new Date(nowMs + backoff).toISOString();
          if (attempt < maxAttempts) {
            await db.prepare(`UPDATE guest_reply_mail_outbox
                SET status='retryable', lease_until=NULL, next_attempt_at=?, last_error_code=?, updated_at=?
                WHERE id=? AND status='sending'`)
              .bind(nextAttemptAt, 'reply_lookup_failed', nowIso, row.id).run();
            status = 'retryable';
          } else {
            status = await markRowFailed(db, row, nowIso, 'reply_lookup_failed');
          }
        } catch {
          return { attempted: true, targetKind: row.target_kind, status: 'sending', attempt };
        }
        logServerEvent({
          event: 'ctamap.guest_reply_mail_delivery.v1',
          targetKind: row.target_kind,
          state: status,
          attempt,
          errorCode: 'reply_lookup_failed',
        });
        return { attempted: true, targetKind: row.target_kind, status, attempt, errorCode: 'reply_lookup_failed' };
      }
    }
  }

  if (invalidCode) {
    try {
      status = await markRowFailed(db, row, nowIso, invalidCode);
    } catch {
      return { attempted: true, targetKind: row.target_kind, status: 'sending', attempt };
    }
    logServerEvent({
      event: 'ctamap.guest_reply_mail_delivery.v1',
      targetKind: row.target_kind,
      state: status,
      attempt,
      errorCode: invalidCode,
    });
    return { attempted: true, targetKind: row.target_kind, status, attempt, errorCode: invalidCode };
  }

  let outcome;
  try {
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    let raw;
    if (config.transport) {
      const built = buildPayload(config, row.target_kind, recipient, variables);
      if (!built || built.error) {
        raw = {
          outcome: 'rejected', accepted: false, retryable: false,
          providerCode: built?.error || 'InvalidInput',
        };
      } else {
        raw = await sendWithTimeout(
          () => config.transport.send({
            kind: row.target_kind,
            to: recipient,
            variables: { ...variables },
            templateId: config.templates[row.target_kind],
            payload: built.payload,
          }),
          timeoutMs,
          controller,
        );
      }
    } else {
      raw = await sendWithTimeout(
        () => sendWithConfig(config, { kind: row.target_kind, to: recipient, variables }),
        timeoutMs,
        controller,
      );
    }
    outcome = normalizeSendOutcome(raw);
  } catch (error) {
    outcome = normalizeThrownSendError(error);
  }

  errorCode = outcome.kind === 'accepted' ? null : (outcome.code || 'Error');
  try {
    if (outcome.kind === 'accepted') {
      status = 'sent';
      await db.prepare(`UPDATE guest_reply_mail_outbox
          SET status='sent', lease_until=NULL, provider_message_id=?, last_error_code=NULL,
              sent_at=?, updated_at=?
          WHERE id=? AND status='sending'`)
        .bind(outcome.messageId || null, nowIso, nowIso, row.id).run();
    } else if (outcome.kind === 'rejected' && outcome.retryable === true && attempt < maxAttempts) {
      status = 'retryable';
      const backoff = BACKOFF_MS[Math.min(Math.max(attempt - 1, 0), BACKOFF_MS.length - 1)];
      const nextAttemptAt = new Date(nowMs + backoff).toISOString();
      await db.prepare(`UPDATE guest_reply_mail_outbox
          SET status='retryable', lease_until=NULL, next_attempt_at=?, last_error_code=?, updated_at=?
          WHERE id=? AND status='sending'`)
        .bind(nextAttemptAt, errorCode, nowIso, row.id).run();
    } else if (outcome.kind === 'rejected') {
      status = 'failed';
      await db.prepare(`UPDATE guest_reply_mail_outbox
          SET status='failed', lease_until=NULL, next_attempt_at=NULL, last_error_code=?, updated_at=?
          WHERE id=? AND status='sending'`)
        .bind(errorCode, nowIso, row.id).run();
    } else {
      status = 'unknown';
      await db.prepare(`UPDATE guest_reply_mail_outbox
          SET status='unknown', lease_until=NULL, next_attempt_at=NULL, last_error_code=?, updated_at=?
          WHERE id=? AND status='sending'`)
        .bind(errorCode || 'Unknown', nowIso, row.id).run();
    }
  } catch (error) {
    logServerEvent({
      event: 'ctamap.guest_reply_mail_state_update_failed.v1',
      targetKind: row.target_kind,
      state: 'state_update_failed',
      cause: safeErrorName(error),
    });
    return { attempted: true, targetKind: row.target_kind, status: 'sending', attempt };
  }

  logServerEvent({
    event: 'ctamap.guest_reply_mail_delivery.v1',
    targetKind: row.target_kind,
    state: status,
    attempt,
    errorCode,
  });
  return {
    attempted: true,
    targetKind: row.target_kind,
    status,
    attempt,
    errorCode,
  };
}

export async function drainGuestReplyMailSafely(env, options = {}) {
  try {
    return await drainGuestReplyMail(env, options);
  } catch (error) {
    logServerEvent({
      event: 'ctamap.guest_reply_mail_drain_failed.v1',
      cause: safeErrorName(error),
    });
    return { attempted: false, reason: 'internal_error' };
  }
}

export const GUEST_REPLY_MAIL = Object.freeze({
  PROVIDER: GUEST_REPLY_PROVIDER,
  PROVIDER_ENV: GUEST_REPLY_PROVIDER_ENV,
  PUBLIC_TEMPLATE_ENV: GUEST_REPLY_PUBLIC_TEMPLATE_ENV,
  PRIVATE_TEMPLATE_ENV: GUEST_REPLY_PRIVATE_TEMPLATE_ENV,
  KINDS: GUEST_REPLY_KINDS,
  MAX_ATTEMPTS,
  MAX_REPLY_TEXT,
  PUBLIC_RECORD_PREFIX: '新回复',
});
