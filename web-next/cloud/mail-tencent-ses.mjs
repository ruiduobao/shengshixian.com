// CTAmap Tencent Cloud SES Worker mail provider adapter.
//
// Worker-only, pure ESM + WebCrypto (TC3-HMAC-SHA256). It has no Node builtins,
// no npm SDK and is never imported by the browser client, so the same module
// runs in Cloudflare Pages Advanced Mode both bundled and No bundle.
//
// Existing public provider API compatibility:
//   AUTH_EMAIL_PROVIDER=tencent-ses   explicit selection (unset stays legacy
//                                     Resend in accounts.mjs; unknown fails
//                                     closed in caller config checks)
//   AUTH_EMAIL_FROM                   existing sender, bare address or
//                                     "Display Name <address>"
// Additional Worker Secret/config for this provider only:
//   TENCENT_SES_SECRET_ID,            Worker Secrets only; never files/code/logs
//   TENCENT_SES_SECRET_KEY
//   TENCENT_SES_REGION                ap-guangzhou | ap-hongkong (explicit)
//   TENCENT_SES_OTP_TEMPLATE_ID       approved OTP template, variables {{code}}
//   TENCENT_SES_OWNER_NOTICE_TEMPLATE_ID
//                                     approved notice template, single variable
//                                     {{record}}; subject fixed, site-safe URL
//                                     and Agent handling instructions live in
//                                     the approved template body
//   OWNER_NOTIFY_EMAIL                single configured owner destination for
//                                     owner notice; callers cannot override it
//   TENCENT_SES_ALLOWED_RECIPIENTS    optional comma-separated exact lowercase
//                                     emails; when set every destination for
//                                     both purposes must be in the list
//
// Tencent Cloud SES SendEmail (API version 2020-10-02) official requirements:
//   POST https://ses.tencentcloudapi.com/  Host: ses.tencentcloudapi.com
//   X-TC-Action: SendEmail, X-TC-Version: 2020-10-02, X-TC-Region required,
//   X-TC-Timestamp: Unix seconds. TC3 credential date must be the UTC date of
//   that timestamp. Service is "ses"; signed headers include content-type and
//   host. TemplateData is a JSON object serialized as a string. OTP uses
//   TriggerType 1 (trigger/verification channel); transactional owner notice
//   uses TriggerType 0 (non-trigger channel).
//   A formal MessageId means the provider accepted the request; inbox delivery
//   is not verified here.
//
// Security contract:
//   * Host, URL, HTTP action, API version, service and signed headers are fixed.
//   * Region and template IDs come only from validated env configuration.
//   * Partial, malformed or unselected configuration fails closed without
//     network access.
//   * Owner notice destination is strictly OWNER_NOTIFY_EMAIL; notice accepts
//     only {record}, where record is a caller-generated fixed form
//     "新评论"/"新线索" + record id. No user URL, body text, title or link is
//     accepted or forwarded; fixed safe URL/instructions belong in the
//     approved template body.
//   * Response body, raw provider messages, addresses, codes, secrets and
//     signatures are never logged or returned. Only safe result metadata and
//     a bounded provider error code are exposed.
//   * Redirects are rejected; timeout is short and bounded; HTTP 202, timeout,
//     network errors, 5xx and malformed success bodies are "unknown" outcomes.

const enc = new TextEncoder();

export const TENCENT_SES_PROVIDER = 'tencent-ses';
export const TENCENT_SES_HOST = 'ses.tencentcloudapi.com';
export const TENCENT_SES_URL = 'https://ses.tencentcloudapi.com/';
export const TENCENT_SES_ACTION = 'SendEmail';
export const TENCENT_SES_VERSION = '2020-10-02';
export const TENCENT_SES_SERVICE = 'ses';
export const TENCENT_SES_REGIONS = Object.freeze(['ap-guangzhou', 'ap-hongkong']);
export const TENCENT_SES_TIMEOUT_MS = 5000;
export const TENCENT_SES_OTP_SUBJECT = 'CTAmap 登录验证码';
export const TENCENT_SES_NOTICE_SUBJECT = 'CTAmap 站点通知';

const MAX_RESPONSE_BYTES = 65536;
const EMAIL_RE = /^[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/;
const CODE_RE = /^\d{6}$/;
const TEMPLATE_ID_RE = /^[1-9][0-9]{0,14}$/;
const SAFE_PROVIDER_CODE_RE = /^[A-Za-z0-9_.-]{1,128}$/;
const SAFE_ID_RE = /^[A-Za-z0-9._:-]{1,128}$/;
const RATE_LIMIT_CODES = new Set([
  'RequestLimitExceeded',
  'FailedOperation.FrequencyLimit',
  'FailedOperation.ExceedSendLimit',
  'FailedOperation.TemporaryBlocked',
]);
const NOTICE_RECORD_RE = /^(新评论|新线索)[ #]?[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$/;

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

function normalizePurpose(value) {
  if (value === 'otp') return 'otp';
  if (value === 'owner-notice') return 'owner-notice';
  return null;
}

export function tencentSesProviderSelected(env) {
  if (!env || typeof env !== 'object') return false;
  const raw = env.AUTH_EMAIL_PROVIDER;
  if (typeof raw !== 'string') return false;
  return raw.trim().toLowerCase() === TENCENT_SES_PROVIDER;
}

function readConfig(env, purpose) {
  if (!normalizePurpose(purpose)) return null;
  if (!tencentSesProviderSelected(env)) return null;
  const sender = readSender(env);
  if (!sender) return null;
  const secretId = readSecretText(env.TENCENT_SES_SECRET_ID, 256);
  const secretKey = readSecretText(env.TENCENT_SES_SECRET_KEY, 512);
  if (!secretId || !secretKey) return null;
  const region = readRegion(env);
  if (!region) return null;
  const allowed = readAllowedRecipients(env);
  if (!allowed.ok) return null;
  let templateId;
  let ownerTo = null;
  if (purpose === 'otp') {
    templateId = readTemplateId(env.TENCENT_SES_OTP_TEMPLATE_ID);
  } else {
    templateId = readTemplateId(env.TENCENT_SES_OWNER_NOTICE_TEMPLATE_ID);
    ownerTo = normalizeEmail(env.OWNER_NOTIFY_EMAIL);
    if (!ownerTo) return null;
  }
  if (!templateId) return null;
  return {
    sender,
    secretId,
    secretKey,
    region,
    templateId,
    ownerTo,
    allowedRecipients: allowed.set,
  };
}

export function tencentSesConfigured(env, purpose = 'otp') {
  const normalized = normalizePurpose(purpose);
  if (!normalized) return false;
  try {
    return readConfig(env, normalized) !== null;
  } catch {
    return false;
  }
}

function buildOtpPayload(config, email, code) {
  const to = normalizeEmail(email);
  if (!to) return { error: 'InvalidInput' };
  if (typeof code !== 'string' || !CODE_RE.test(code)) return { error: 'InvalidInput' };
  if (config.allowedRecipients && !config.allowedRecipients.has(to)) {
    return { error: 'TargetNotConfigured' };
  }
  return {
    payload: {
      FromEmailAddress: config.sender,
      Destination: [to],
      Subject: TENCENT_SES_OTP_SUBJECT,
      TriggerType: 1,
      Template: {
        TemplateID: config.templateId,
        TemplateData: JSON.stringify({ code }),
      },
    },
  };
}

function buildNoticePayload(config, notice) {
  if (!notice || typeof notice !== 'object' || Array.isArray(notice)) return { error: 'InvalidInput' };
  const keys = Object.keys(notice);
  if (keys.length !== 1 || !Object.prototype.hasOwnProperty.call(notice, 'record')) {
    return { error: 'InvalidInput' };
  }
  if (typeof notice.record !== 'string') return { error: 'InvalidInput' };
  const record = notice.record.trim();
  if (!record || record.length > 80 || /[\x00-\x1f\x7f]/.test(record) || !NOTICE_RECORD_RE.test(record)) {
    return { error: 'InvalidInput' };
  }
  if (config.allowedRecipients && !config.allowedRecipients.has(config.ownerTo)) {
    return { error: 'TargetNotConfigured' };
  }
  return {
    payload: {
      FromEmailAddress: config.sender,
      Destination: [config.ownerTo],
      Subject: TENCENT_SES_NOTICE_SUBJECT,
      TriggerType: 0,
      Template: {
        TemplateID: config.templateId,
        TemplateData: JSON.stringify({ record }),
      },
    },
  };
}

function toHex(bytes) {
  let out = '';
  for (let i = 0; i < bytes.length; i += 1) out += bytes[i].toString(16).padStart(2, '0');
  return out;
}

async function sha256Hex(value) {
  const digest = await crypto.subtle.digest('SHA-256', enc.encode(value));
  return toHex(new Uint8Array(digest));
}

async function hmacSha256(keyBytes, value) {
  const key = await crypto.subtle.importKey(
    'raw',
    keyBytes,
    { name: 'HMAC', hash: 'SHA-256' },
    false,
    ['sign'],
  );
  const signature = await crypto.subtle.sign('HMAC', key, enc.encode(value));
  return new Uint8Array(signature);
}

function utcDateFromTimestamp(timestamp) {
  if (!Number.isSafeInteger(timestamp) || timestamp <= 0) return null;
  const date = new Date(timestamp * 1000);
  if (Number.isNaN(date.getTime())) return null;
  return date.toISOString().slice(0, 10);
}

// Low-level TC3 request signing. Exported so other Worker-only mail flows
// (guest reply notices in ./reply-mail.mjs) reuse exactly one implementation.
// Callers must pass validated config (secretId, secretKey, region) and a
// positive integer timestamp in Unix seconds; the returned request is fixed to
// the SES SendEmail endpoint and signed headers above. This function performs
// no network access and never logs or returns the secret material.
export async function signTencentSesRequest({ secretId, secretKey, region, payload, timestamp }) {
  const body = typeof payload === 'string' ? payload : JSON.stringify(payload);
  if (typeof body !== 'string' || !body) throw new Error('invalid payload');
  const date = utcDateFromTimestamp(timestamp);
  if (!date) throw new Error('invalid timestamp');
  const contentType = 'application/json; charset=utf-8';
  const signedHeaders = 'content-type;host';
  const credentialScope = `${date}/${TENCENT_SES_SERVICE}/tc3_request`;
  const canonicalHeaders = `content-type:${contentType}\nhost:${TENCENT_SES_HOST}\n`;
  const hashedPayload = await sha256Hex(body);
  const canonicalRequest = [
    'POST',
    '/',
    '',
    canonicalHeaders,
    signedHeaders,
    hashedPayload,
  ].join('\n');
  const hashedCanonicalRequest = await sha256Hex(canonicalRequest);
  const stringToSign = [
    'TC3-HMAC-SHA256',
    String(timestamp),
    credentialScope,
    hashedCanonicalRequest,
  ].join('\n');
  const secretDate = await hmacSha256(enc.encode(`TC3${secretKey}`), date);
  const secretService = await hmacSha256(secretDate, TENCENT_SES_SERVICE);
  const secretSigning = await hmacSha256(secretService, 'tc3_request');
  const signature = toHex(await hmacSha256(secretSigning, stringToSign));
  const authorization = `TC3-HMAC-SHA256 Credential=${secretId}/${credentialScope}, SignedHeaders=${signedHeaders}, Signature=${signature}`;
  // Host is derived from the fixed HTTPS URL (ses.tencentcloudapi.com) and is
  // covered as host in the TC3 signed headers.
  return {
    url: TENCENT_SES_URL,
    headers: {
      'Content-Type': contentType,
      'X-TC-Action': TENCENT_SES_ACTION,
      'X-TC-Version': TENCENT_SES_VERSION,
      'X-TC-Timestamp': String(timestamp),
      'X-TC-Region': region,
      Authorization: authorization,
      Accept: 'application/json',
      'User-Agent': 'CTAmap',
    },
    body,
  };
}

function baseResult(purpose) {
  return {
    ok: false,
    provider: TENCENT_SES_PROVIDER,
    purpose,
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

function rejectedResult(purpose, providerCode, httpStatus = 0, extra = {}) {
  return {
    ...baseResult(purpose),
    providerCode,
    httpStatus,
    ...extra,
  };
}

function unknownResult(purpose, providerCode, httpStatus = 0, extra = {}) {
  return {
    ...baseResult(purpose),
    outcome: 'unknown',
    providerCode,
    httpStatus,
    ...extra,
  };
}

function acceptedResult(purpose, messageId, requestId, httpStatus) {
  return {
    ...baseResult(purpose),
    ok: true,
    outcome: 'accepted',
    accepted: true,
    providerCode: 'OK',
    httpStatus,
    messageId,
    requestId,
  };
}

function safeCode(value, fallback) {
  if (typeof value !== 'string') return fallback;
  const trimmed = value.trim();
  if (!trimmed || trimmed.length > 128 || !SAFE_PROVIDER_CODE_RE.test(trimmed)) return fallback;
  return trimmed;
}

function safeIdentifier(value) {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  if (!trimmed || trimmed.length > 128 || !SAFE_ID_RE.test(trimmed)) return null;
  return trimmed;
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

async function executeSend(env, purpose, buildPayload) {
  let config;
  try {
    config = readConfig(env, purpose);
  } catch {
    config = null;
  }
  if (!config) return rejectedResult(purpose, 'NotConfigured');

  let built;
  try {
    built = buildPayload(config);
  } catch {
    return rejectedResult(purpose, 'InvalidInput');
  }
  if (!built || built.error) {
    return rejectedResult(purpose, built?.error || 'InvalidInput');
  }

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
    return rejectedResult(purpose, 'SignError');
  }

  const signal = AbortSignal.timeout(TENCENT_SES_TIMEOUT_MS);
  const fetchImpl = globalThis.fetch;
  if (typeof fetchImpl !== 'function') return unknownResult(purpose, 'NetworkError', 0);

  let response;
  try {
    response = await fetchImpl(signed.url, {
      method: 'POST',
      headers: signed.headers,
      body: signed.body,
      redirect: 'error',
      signal,
    });
  } catch (error) {
    return unknownResult(purpose, isTimeoutError(error, signal) ? 'Timeout' : 'NetworkError', 0);
  }
  if (!response || typeof response !== 'object') {
    return unknownResult(purpose, 'InvalidResponse', 0);
  }

  const status = Number.isInteger(response.status) ? response.status : 0;
  let text;
  try {
    text = await readBoundedText(response, MAX_RESPONSE_BYTES);
  } catch (error) {
    return unknownResult(
      purpose,
      isTimeoutError(error, signal) ? 'Timeout' : 'InvalidResponse',
      status,
    );
  }

  let data = null;
  try {
    data = JSON.parse(text);
  } catch {
    data = null;
  }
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
    ? safeCode(rawError.Code, null)
    : null;

  if (hasError) {
    const fallbackCode = status === 200
      ? 'ProviderError'
      : (status === 429 ? 'RequestLimitExceeded' : `HTTP_${status || 0}`);
    const code = errorCode || fallbackCode;
    const rateLimited = status === 429 || RATE_LIMIT_CODES.has(code);
    if (status >= 500) {
      return unknownResult(purpose, code, status, { requestId });
    }
    return rejectedResult(purpose, code, status, {
      requestId,
      rateLimited,
      retryable: rateLimited,
    });
  }
  if (status === 429) {
    return rejectedResult(purpose, 'RequestLimitExceeded', status, {
      requestId,
      rateLimited: true,
      retryable: true,
    });
  }
  if (status >= 400 && status <= 499) {
    return rejectedResult(purpose, `HTTP_${status}`, status, { requestId });
  }
  if (status >= 500) {
    return unknownResult(purpose, `HTTP_${status}`, status, { requestId });
  }
  if (status !== 200) {
    // HTTP 201/202/204 (and any other non-200 2xx) do not carry the formal
    // Tencent SendEmail 200+MessageId acceptance contract: outcome is unknown.
    return unknownResult(purpose, `HTTP_${status || 0}`, status, { requestId });
  }
  if (!envelope) return unknownResult(purpose, 'InvalidResponse', status);
  const messageId = safeIdentifier(envelope.MessageId);
  if (!messageId) return unknownResult(purpose, 'InvalidResponse', status, { requestId });
  return acceptedResult(purpose, messageId, requestId, status);
}

export async function sendTencentSesOtp(env, email, code) {
  try {
    return await executeSend(env, 'otp', (config) => buildOtpPayload(config, email, code));
  } catch {
    return unknownResult('otp', 'ProviderError', 0);
  }
}

export async function sendTencentSesOwnerNotice(env, notice) {
  try {
    return await executeSend(env, 'owner-notice', (config) => buildNoticePayload(config, notice));
  } catch {
    return unknownResult('owner-notice', 'ProviderError', 0);
  }
}
