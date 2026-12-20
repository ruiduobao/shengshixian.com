// Optional account login for CTAmap: email one-time codes via Resend (default),
// Cloudflare Email Sending (explicit AUTH_EMAIL_PROVIDER=cloudflare) or
// Tencent Cloud SES (explicit AUTH_EMAIL_PROVIDER=tencent-ses), plus
// GitHub OAuth with PKCE/state. It integrates with session.mjs as a normal
// cloud identity, but accounts always have role 'user'; reviewer/admin roles
// are still granted only by the existing Cloudflare Access verification.
//
// D1 migration lives in accounts.sql (standalone and idempotent, account_*
// tables only). This module never touches the legacy users/sessions tables or
// the proposal/review rows from schema.sql; the GitHub callback only appends
// verified-email hashes to review_identity_keys for the independent-review
// gate (no account merge, role grant, or attachment access).
//
// Environment:
//   RESEND_API_KEY, AUTH_EMAIL_FROM       Resend email login (default;
//                                         disabled unless all set)
//   AUTH_EMAIL_PROVIDER=cloudflare        switch email delivery to Cloudflare
//                                         Email Sending REST API; still requires
//                                         AUTH_EMAIL_FROM, DB and trusted origin
//   CLOUDFLARE_EMAIL_ACCOUNT_ID,          Cloudflare Email Sending REST
//   CLOUDFLARE_EMAIL_API_TOKEN            credentials (Bearer token needs
//                                         Email Sending: Edit); Free plan only
//                                         delivers to verified destination
//                                         addresses, arbitrary recipients require
//                                         a paid plan
//   AUTH_EMAIL_PROVIDER=tencent-ses          switch email delivery to Tencent
//                                           Cloud SES OTP template; requires
//                                           AUTH_EMAIL_FROM,
//                                           TENCENT_SES_SECRET_ID,
//                                           TENCENT_SES_SECRET_KEY,
//                                           TENCENT_SES_REGION and
//                                           TENCENT_SES_OTP_TEMPLATE_ID
//   GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET GitHub OAuth (disabled unless all set)
//   AUTH_ORIGIN or PUBLIC_ORIGIN          exact trusted origin; callback is
//                                         <origin>/api/auth/callback/github
//                                         (legacy /api/auth/github/callback is
//                                         kept as an alias, never generated).
//                                         For the production apex/www pair all
//                                         OAuth state, PKCE and host-only cookies
//                                         stay on https://shengshixian.com.
//   DB                                    D1 binding with accounts.sql applied

import { sendTencentSesOtp, tencentSesConfigured } from './mail-tencent-ses.mjs';
import { appendReviewIdentityKeys, emailIdentityKey } from './review-identity.mjs';

const enc = new TextEncoder();
const COOKIE = 'ctamap_auth';
const OAUTH_COOKIE = 'ctamap_oauth_state';
const SESSION_TOKEN = /^[A-Za-z0-9_-]{43}$/;
const STATE_TOKEN = /^[A-Za-z0-9_-]{43}$/;
const EMAIL_RE = /^[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/;
const CODE_RE = /^\d{6}$/;

const CODE_TTL_MS = 10 * 60 * 1000;
const SESSION_TTL_MS = 30 * 24 * 60 * 60 * 1000;
const STATE_TTL_MS = 10 * 60 * 1000;
const MAX_CODE_ATTEMPTS = 5;
const MAX_BODY_BYTES = 4096;
const RATE_WINDOW_MS = 10 * 60 * 1000;
const EMAIL_START_LIMIT = 5;
const EMAIL_VERIFY_LIMIT = 10;
const SESSION_CREATE_LIMIT = 20;
const IP_LIMIT = 30;
const MAX_FETCH_JSON_BYTES = 65536;

const RESEND_URL = 'https://api.resend.com/emails';
const GITHUB_AUTHORIZE_URL = 'https://github.com/login/oauth/authorize';
const GITHUB_TOKEN_URL = 'https://github.com/login/oauth/access_token';
const GITHUB_USER_URL = 'https://api.github.com/user';
const GITHUB_EMAILS_URL = 'https://api.github.com/user/emails';
const GITHUB_CALLBACK_PATH = '/api/auth/callback/github';
const PRODUCTION_CANONICAL_ORIGIN = 'https://shengshixian.com';
const PRODUCTION_WWW_ORIGIN = 'https://www.shengshixian.com';

class HttpError extends Error {
  constructor(status, message, headers = {}) {
    super(message);
    this.status = status;
    this.headers = headers;
  }
}

const json = (data, status = 200, headers = {}) => Response.json(data, {
  status,
  headers: { 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', ...headers },
});
const error = (status, message, headers = {}) => json({ error: message }, status, headers);

function redirect(location, status = 302, headers = {}, cookies = []) {
  const resultHeaders = new Headers({
    Location: location,
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
  });
  for (const [name, value] of Object.entries(headers)) resultHeaders.set(name, value);
  for (const cookie of cookies) resultHeaders.append('Set-Cookie', cookie);
  return new Response(null, { status, headers: resultHeaders });
}

async function sha256Hex(value) {
  return Array.from(
    new Uint8Array(await crypto.subtle.digest('SHA-256', enc.encode(value))),
    (byte) => byte.toString(16).padStart(2, '0'),
  ).join('');
}

function base64url(bytes) {
  let binary = '';
  for (let i = 0; i < bytes.length; i += 1) binary += String.fromCharCode(bytes[i]);
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/g, '');
}

function randomToken(bytes = 32) {
  const value = new Uint8Array(bytes);
  crypto.getRandomValues(value);
  return base64url(value);
}

function sixDigitCode() {
  const bytes = new Uint8Array(4);
  crypto.getRandomValues(bytes);
  const value = (((bytes[0] << 24) | (bytes[1] << 16) | (bytes[2] << 8) | bytes[3]) >>> 0) % 1000000;
  return String(value).padStart(6, '0');
}

function safeEqual(left, right) {
  if (typeof left !== 'string' || typeof right !== 'string' || left.length !== right.length) return false;
  let diff = 0;
  for (let i = 0; i < left.length; i += 1) diff |= left.charCodeAt(i) ^ right.charCodeAt(i);
  return diff === 0;
}

function changesOf(result) {
  if (!result) return 0;
  return Number(result.meta?.changes ?? result.changes ?? 0);
}

function dbReady(env) {
  return Boolean(env && env.DB && typeof env.DB.prepare === 'function');
}

function secretOk(value, max = 1024) {
  return typeof value === 'string'
    && value.trim().length > 0
    && value.length <= max
    && !/[\r\n]/.test(value);
}

function parseOrigin(raw) {
  if (typeof raw !== 'string') return null;
  const value = raw.trim();
  if (!value || value.length > 256) return null;
  let url;
  try {
    url = new URL(value);
  } catch {
    return null;
  }
  if (url.username || url.password || url.search || url.hash) return null;
  if (url.pathname !== '/' && url.pathname !== '') return null;
  const host = url.hostname.toLowerCase();
  const local = host === 'localhost' || host === '127.0.0.1' || host === '[::1]';
  if (url.protocol !== 'https:' && !(url.protocol === 'http:' && local)) return null;
  return url.origin;
}

function authOrigin(env) {
  if (!env || typeof env !== 'object') return null;
  if (env.AUTH_ORIGIN !== undefined && env.AUTH_ORIGIN !== null && String(env.AUTH_ORIGIN).trim() !== '') {
    return parseOrigin(env.AUTH_ORIGIN);
  }
  return parseOrigin(env.PUBLIC_ORIGIN);
}

// The production app is served on both apex and www, but a single OAuth
// transaction must remain on the bare apex so its host-only cookies are never
// shared across hosts. Local/isolated deployments keep their exact configured
// origin unchanged.
function oauthOrigin(env) {
  const origin = authOrigin(env);
  if (origin === PRODUCTION_CANONICAL_ORIGIN || origin === PRODUCTION_WWW_ORIGIN) {
    return PRODUCTION_CANONICAL_ORIGIN;
  }
  return origin;
}

function cloudflareAccountIdOk(value) {
  if (typeof value !== 'string') return false;
  const accountId = value.trim();
  return accountId.length > 0 && accountId.length <= 128 && /^[A-Za-z0-9_-]+$/.test(accountId);
}

function emailProvider(env) {
  if (!dbReady(env) || !secretOk(env.AUTH_EMAIL_FROM, 512) || !Boolean(authOrigin(env))) return null;
  const raw = env.AUTH_EMAIL_PROVIDER;
  let provider = 'resend';
  if (raw !== undefined && raw !== null && String(raw).trim() !== '') {
    if (typeof raw !== 'string') return null;
    provider = raw.trim().toLowerCase();
  }
  if (provider === 'resend') {
    return secretOk(env.RESEND_API_KEY, 512) ? 'resend' : null;
  }
  if (provider === 'cloudflare') {
    return cloudflareAccountIdOk(env.CLOUDFLARE_EMAIL_ACCOUNT_ID)
      && secretOk(env.CLOUDFLARE_EMAIL_API_TOKEN)
      ? 'cloudflare'
      : null;
  }
  if (provider === 'tencent-ses') {
    return tencentSesConfigured(env, 'otp') ? 'tencent-ses' : null;
  }
  return null;
}

function emailConfigured(env) {
  return emailProvider(env) !== null;
}

function githubConfigured(env) {
  return dbReady(env)
    && secretOk(env.GITHUB_CLIENT_ID, 256)
    && secretOk(env.GITHUB_CLIENT_SECRET, 512)
    && Boolean(authOrigin(env));
}

function normalizeEmail(value) {
  if (typeof value !== 'string') return null;
  if (/[\x00-\x1f\x7f]/.test(value)) return null;
  const email = value.trim().toLowerCase();
  if (!email || email.length > 254 || /\s/.test(email)) return null;
  if (!EMAIL_RE.test(email)) return null;
  return email;
}

function displayName(raw, fallback) {
  if (typeof raw !== 'string') return fallback;
  let value = raw.trim();
  if (!value) return fallback;
  // Never echo a full email address as a display name.
  const at = value.indexOf('@');
  if (at !== -1) value = value.slice(0, at).trim();
  value = value.replace(/[\x00-\x1f\x7f]/g, '').trim();
  if (!value) return fallback;
  return value.slice(0, 80);
}

function emailDisplayName(email) {
  const at = email.indexOf('@');
  return displayName(at > 0 ? email.slice(0, at) : email, '邮件用户');
}

function cookieValue(request, name) {
  const raw = request.headers.get('Cookie');
  if (typeof raw !== 'string' || raw.length > 8192) return null;
  const values = [];
  for (const part of raw.split(';')) {
    const trimmed = part.trim();
    if (!trimmed) continue;
    const index = trimmed.indexOf('=');
    if (index < 0) continue;
    if (trimmed.slice(0, index).trim() !== name) continue;
    values.push(trimmed.slice(index + 1).trim());
  }
  return values.length === 1 ? values[0] : null;
}

function requireTrustedOrigin(request, env) {
  const origin = authOrigin(env);
  if (!origin) throw new HttpError(503, '认证服务未配置');
  let requestOrigin;
  try {
    requestOrigin = new URL(request.url).origin;
  } catch {
    throw new HttpError(400, '请求无效');
  }
  if (requestOrigin !== origin) throw new HttpError(403, '请求来源无效');
  const headerOrigin = request.headers.get('Origin');
  if (headerOrigin !== origin) throw new HttpError(403, '请求来源无效');
  const referer = request.headers.get('Referer');
  if (referer) {
    try {
      if (new URL(referer).origin !== origin) throw new HttpError(403, '请求来源无效');
    } catch (e) {
      if (e instanceof HttpError) throw e;
      throw new HttpError(403, '请求来源无效');
    }
  }
  const site = (request.headers.get('Sec-Fetch-Site') || '').toLowerCase();
  if (site === 'cross-site' || site === 'same-site') throw new HttpError(403, '请求来源无效');
}

function clientIp(request) {
  const cf = request.headers.get('CF-Connecting-IP');
  if (typeof cf === 'string' && /^[0-9a-fA-F:.]{3,64}$/.test(cf.trim())) return cf.trim();
  const xff = request.headers.get('X-Forwarded-For');
  if (typeof xff === 'string') {
    const first = xff.split(',')[0].trim();
    if (/^[0-9a-fA-F:.]{3,64}$/.test(first)) return first;
  }
  return null;
}

async function enforceRateLimit(db, subject, limit, nowMs) {
  const window = Math.floor(nowMs / RATE_WINDOW_MS);
  await db.prepare('INSERT OR IGNORE INTO account_rate_limits(subject,window_start,count) VALUES(?,?,0)')
    .bind(subject, window).run();
  const result = await db.prepare('UPDATE account_rate_limits SET count=count+1 WHERE subject=? AND window_start=? AND count < ?')
    .bind(subject, window, limit).run();
  if (changesOf(result) !== 1) throw new HttpError(429, '请求过于频繁，请稍后再试');
}

async function enforceIpLimit(request, db, category, nowMs) {
  const ip = clientIp(request) || 'unknown';
  await enforceRateLimit(db, `${category}:${await sha256Hex(ip)}`, IP_LIMIT, nowMs);
}

async function readJsonBody(request, maxBytes) {
  const type = (request.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase();
  if (type !== 'application/json') throw new HttpError(415, '仅接受 application/json');
  const length = request.headers.get('Content-Length');
  if (length !== null && (!/^\d+$/.test(length) || Number(length) > maxBytes)) {
    throw new HttpError(413, '请求体过大或长度无效');
  }
  if (!request.body) throw new HttpError(400, '请求体不能为空');
  const reader = request.body.getReader();
  let size = 0;
  const chunks = [];
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    size += value.length;
    if (size > maxBytes) {
      await reader.cancel();
      throw new HttpError(413, '请求体过大');
    }
    chunks.push(value);
  }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.length;
  }
  let text;
  let data;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
    data = JSON.parse(text);
  } catch {
    throw new HttpError(400, '请求体不是有效的 JSON');
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new HttpError(400, '请求体必须为 JSON 对象');
  }
  // Reject duplicate top-level keys (including escaped spellings).
  try {
    let i = 0;
    const ws = () => { while (i < text.length && /\s/.test(text[i] || '')) i += 1; };
    const string = () => {
      const start = i;
      i += 1;
      while (i < text.length) {
        if (text[i] === '\\') { i += 2; continue; }
        if (text[i] === '"') { i += 1; break; }
        i += 1;
      }
      return JSON.parse(text.slice(start, i));
    };
    const skip = () => {
      ws();
      if (text[i] === '"') { string(); return; }
      if (text[i] === '{' || text[i] === '[') {
        const open = text[i];
        const close = open === '{' ? '}' : ']';
        i += 1;
        while (true) {
          ws();
          if (text[i] === close) { i += 1; return; }
          if (text[i] === ',' || text[i] === ':') { i += 1; continue; }
          skip();
        }
      } else {
        while (i < text.length && !/[\s,}\]]/.test(text[i])) i += 1;
      }
    };
    const seen = new Set();
    i = 1;
    while (true) {
      ws();
      if (text[i] === '}') break;
      const key = string();
      if (seen.has(key)) throw new HttpError(400, '请求体包含重复字段');
      seen.add(key);
      ws();
      i += 1; // colon
      skip();
      ws();
      if (text[i] === ',') i += 1;
      else break;
    }
  } catch (e) {
    if (e instanceof HttpError) throw e;
    throw new HttpError(400, '请求体格式无效');
  }
  return data;
}

function exactKeys(data, expected) {
  const keys = Object.keys(data);
  if (keys.length !== expected.length || expected.some((key) => !Object.prototype.hasOwnProperty.call(data, key))) {
    throw new HttpError(400, '请求字段不完整或包含不支持的字段');
  }
}

function emailMessage(code) {
  return {
    subject: 'CTAmap 登录验证码',
    text: `你的 CTAmap 登录验证码是 ${code}，10 分钟内有效。请勿向他人泄露；如非本人操作，请忽略本邮件。`,
    html: `<p>你的 CTAmap 登录验证码是：</p><p style="font-size:24px;letter-spacing:4px"><strong>${code}</strong></p><p>验证码 10 分钟内有效。请勿向他人泄露；如非本人操作，请忽略本邮件。</p>`,
  };
}

function safeProviderMessageId(value) {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  if (!trimmed || trimmed.length > 128 || !/^[A-Za-z0-9_.:-]+$/.test(trimmed)) return null;
  return trimmed;
}

async function sendResendEmail(env, email, message) {
  let response;
  try {
    response = await fetch(RESEND_URL, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${env.RESEND_API_KEY.trim()}`,
        'Content-Type': 'application/json',
        Accept: 'application/json',
        'User-Agent': 'CTAmap',
      },
      body: JSON.stringify({
        from: env.AUTH_EMAIL_FROM.trim(),
        to: [email],
        subject: message.subject,
        text: message.text,
        html: message.html,
      }),
      redirect: 'error',
      signal: AbortSignal.timeout(8000),
    });
  } catch {
    throw new HttpError(502, '验证码发送失败，请稍后再试');
  }
  if (!response || !response.ok) throw new HttpError(502, '验证码发送失败，请稍后再试');
  let data = null;
  try {
    data = await readProviderJson(response, '验证码发送失败，请稍后再试');
  } catch {
    data = null;
  }
  return safeProviderMessageId(data && data.id);
}

async function sendCloudflareEmail(env, email, message) {
  let response;
  try {
    response = await fetch(
      `https://api.cloudflare.com/client/v4/accounts/${encodeURIComponent(env.CLOUDFLARE_EMAIL_ACCOUNT_ID.trim())}/email/sending/send`,
      {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${env.CLOUDFLARE_EMAIL_API_TOKEN.trim()}`,
          'Content-Type': 'application/json',
          Accept: 'application/json',
          'User-Agent': 'CTAmap',
        },
        body: JSON.stringify({
          from: env.AUTH_EMAIL_FROM.trim(),
          to: email,
          subject: message.subject,
          text: message.text,
          html: message.html,
        }),
        redirect: 'error',
        signal: AbortSignal.timeout(8000),
      },
    );
  } catch {
    throw new HttpError(502, '验证码发送失败，请稍后再试');
  }
  if (!response || !response.ok) throw new HttpError(502, '验证码发送失败，请稍后再试');
  let text;
  try {
    text = await response.text();
  } catch {
    throw new HttpError(502, '验证码发送失败，请稍后再试');
  }
  if (typeof text !== 'string' || text.length > MAX_FETCH_JSON_BYTES) {
    throw new HttpError(502, '验证码发送失败，请稍后再试');
  }
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    throw new HttpError(502, '验证码发送失败，请稍后再试');
  }
  if (!data || typeof data !== 'object' || Array.isArray(data) || data.success !== true) {
    throw new HttpError(502, '验证码发送失败，请稍后再试');
  }
  return safeProviderMessageId(data.result && data.result.message_id);
}

async function sendTencentSesEmail(env, email, code) {
  let result;
  try {
    result = await sendTencentSesOtp(env, email, code);
  } catch {
    const error = new HttpError(502, '验证码发送失败，请稍后再试');
    error.preserveCode = true;
    throw error;
  }
  if (!result || result.ok !== true || result.outcome !== 'accepted') {
    const error = new HttpError(502, '验证码发送失败，请稍后再试');
    if (!result || result.outcome === 'unknown') error.preserveCode = true;
    throw error;
  }
  return safeProviderMessageId(result.messageId);
}

async function sendEmailCode(env, email, code) {
  const provider = emailProvider(env);
  if (provider === 'tencent-ses') return await sendTencentSesEmail(env, email, code);
  const message = emailMessage(code);
  if (provider === 'cloudflare') return await sendCloudflareEmail(env, email, message);
  if (provider === 'resend') return await sendResendEmail(env, email, message);
  throw new HttpError(503, '邮箱登录未启用');
}

async function readProviderJson(response, message) {
  if (!response || !response.ok) throw new HttpError(502, message);
  let text;
  try {
    text = await response.text();
  } catch {
    throw new HttpError(502, message);
  }
  if (typeof text !== 'string' || text.length > MAX_FETCH_JSON_BYTES) throw new HttpError(502, message);
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    throw new HttpError(502, message);
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) throw new HttpError(502, message);
  return data;
}

async function readProviderJsonArray(response, message) {
  if (!response || !response.ok) throw new HttpError(502, message);
  let text;
  try {
    text = await response.text();
  } catch {
    throw new HttpError(502, message);
  }
  if (typeof text !== 'string' || text.length > MAX_FETCH_JSON_BYTES) throw new HttpError(502, message);
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    throw new HttpError(502, message);
  }
  if (!Array.isArray(data)) throw new HttpError(502, message);
  return data;
}

function safeReturnTo(value) {
  if (value === undefined) return '/';
  if (typeof value !== 'string' || value.length === 0 || value.length > 512) return null;
  if (!value.startsWith('/') || value.startsWith('//')) return null;
  if (value.includes('\\') || /[\x00-\x1f\x7f]/.test(value)) return null;
  try {
    const parsed = new URL(value, 'https://ctamap.invalid');
    if (parsed.origin !== 'https://ctamap.invalid') return null;
    // Reject a protocol-relative pathname produced by URL dot-segment
    // normalization (e.g. '/.//evil' -> '//evil'), because the result is later
    // emitted directly as a relative Location header.
    if (parsed.pathname.startsWith('//') || parsed.pathname.includes('\\')
      || /[\x00-\x1f\x7f]/.test(parsed.pathname)) return null;
    // Serialize once from the parsed relative URL. Keeping pathname+search+hash
    // preserves the in-site target and existing percent-encoding without
    // re-encoding a '%' into '%25' on the redirect response.
    return `${parsed.pathname}${parsed.search}${parsed.hash}`;
  } catch {
    return null;
  }
}

async function upsertUser(db, id, name, now, updateName = false) {
  await db.prepare('INSERT OR IGNORE INTO account_users(id,name,created_at,updated_at,disabled) VALUES(?,?,?,?,0)')
    .bind(id, name, now, now).run();
  const row = await db.prepare('SELECT id,name,disabled FROM account_users WHERE id=?').bind(id).first();
  if (!row || typeof row.id !== 'string') throw new Error('account user unavailable');
  if (Number(row.disabled) !== 0) throw new HttpError(403, '账户已停用');
  let finalName = typeof row.name === 'string' && row.name ? row.name : name;
  if (updateName && finalName !== name) {
    await db.prepare('UPDATE account_users SET name=?,updated_at=? WHERE id=? AND disabled=0').bind(name, now, id).run();
    finalName = name;
  }
  return { id: row.id, name: finalName };
}

async function ensureIdentity(db, provider, subject, userId, now) {
  await db.prepare('INSERT OR IGNORE INTO account_identities(provider,subject,user_id,created_at) VALUES(?,?,?,?)')
    .bind(provider, subject, userId, now).run();
  const row = await db.prepare('SELECT user_id FROM account_identities WHERE provider=? AND subject=?')
    .bind(provider, subject).first();
  if (!row || row.user_id !== userId) throw new Error('account identity conflict');
}

async function createSession(db, userId, nowMs) {
  await enforceRateLimit(db, `session-create:${await sha256Hex(userId)}`, SESSION_CREATE_LIMIT, nowMs);
  const token = randomToken(32);
  const tokenHash = await sha256Hex(token);
  const now = new Date(nowMs).toISOString();
  const expiresAt = new Date(nowMs + SESSION_TTL_MS).toISOString();
  await db.prepare('INSERT INTO account_sessions(hash,user_id,created_at,expires_at,revoked_at) VALUES(?,?,?,?,NULL)')
    .bind(tokenHash, userId, now, expiresAt).run();
  return token;
}

function sessionCookie(token) {
  return `${COOKIE}=${token}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=${Math.floor(SESSION_TTL_MS / 1000)}`;
}

function oauthStateCookie(token) {
  return `${OAUTH_COOKIE}=${token}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=${Math.floor(STATE_TTL_MS / 1000)}`;
}

const CLEAR_COOKIE = `${COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT`;
const CLEAR_OAUTH_COOKIE = `${OAUTH_COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT`;

function attachName(identity, name) {
  if (!identity || typeof identity !== 'object') return identity;
  Object.defineProperty(identity, 'name', { value: name, enumerable: false, configurable: true });
  return identity;
}

// Used by session.mjs as an authentication fallback. Invalid/expired/revoked
// sessions fail closed as unauthenticated (null), never as an anonymous user.
export async function authenticateAccount(request, env = {}, db = env?.DB) {
  try {
    if (!db || typeof db.prepare !== 'function') return null;
    const token = cookieValue(request, COOKIE);
    if (!token || !SESSION_TOKEN.test(token)) return null;
    const tokenHash = await sha256Hex(token);
    const now = new Date().toISOString();
    const row = await db.prepare(`SELECT u.id,u.name,u.disabled FROM account_sessions s
      JOIN account_users u ON u.id=s.user_id
      WHERE s.hash=? AND s.revoked_at IS NULL AND s.expires_at>?`).bind(tokenHash, now).first();
    if (!row || typeof row.id !== 'string' || typeof row.name !== 'string' || Number(row.disabled) !== 0) return null;
    return attachName({ id: row.id, role: 'user', method: 'account' }, row.name);
  } catch {
    return null;
  }
}

let sessionModulePromise = null;
async function resolveIdentity(request, env) {
  try {
    if (!sessionModulePromise) {
      sessionModulePromise = import('./session.mjs').catch((error) => {
        sessionModulePromise = null;
        throw error;
      });
    }
    const mod = await sessionModulePromise;
    if (mod && typeof mod.authenticate === 'function') {
      return await mod.authenticate(request, env, env?.DB);
    }
  } catch {
    // Without session.mjs, fall back to account sessions only.
  }
  return await authenticateAccount(request, env, env?.DB);
}

async function handleSession(request, env, options) {
  const method = (request.method || 'GET').toUpperCase();
  if (method !== 'GET') return error(405, '不支持的请求方法', { Allow: 'GET' });
  let identity;
  if (options && Object.prototype.hasOwnProperty.call(options, 'identity')) {
    identity = options.identity;
  } else {
    identity = await resolveIdentity(request, env);
  }
  let user = null;
  if (identity && typeof identity.id === 'string' && identity.id.length > 0) {
    user = { id: identity.id, name: displayName(identity.name, '用户') };
  }
  return json({
    user,
    providers: {
      email: emailConfigured(env),
      github: githubConfigured(env),
    },
  });
}

async function handleEmailStart(request, env) {
  if ((request.method || 'GET').toUpperCase() !== 'POST') {
    return error(405, '不支持的请求方法', { Allow: 'POST' });
  }
  if (!emailConfigured(env)) return error(503, '邮箱登录未启用');
  requireTrustedOrigin(request, env);
  const data = await readJsonBody(request, MAX_BODY_BYTES);
  exactKeys(data, ['email']);
  const email = normalizeEmail(data.email);
  if (!email) throw new HttpError(400, '邮箱地址无效');

  const db = env.DB;
  const nowMs = Date.now();
  const now = new Date(nowMs).toISOString();
  await enforceRateLimit(db, `email-start:${await sha256Hex(email)}`, EMAIL_START_LIMIT, nowMs);
  await enforceIpLimit(request, db, 'email-start-ip', nowMs);

  const code = sixDigitCode();
  const codeHash = await sha256Hex(`code\x00${email}\x00${code}`);
  const expiresAt = new Date(nowMs + CODE_TTL_MS).toISOString();

  await db.prepare('UPDATE account_email_codes SET consumed_at=? WHERE email=? AND consumed_at IS NULL')
    .bind(now, email).run();
  await db.prepare('INSERT INTO account_email_codes(email,code_hash,expires_at,attempts,created_at) VALUES(?,?,?,0,?)')
    .bind(email, codeHash, expiresAt, now).run();

  try {
    const messageId = await sendEmailCode(env, email, code);
    try {
      await db.prepare('UPDATE account_email_codes SET provider_message_id=?, sent_at=? WHERE email=? AND code_hash=? AND consumed_at IS NULL')
        .bind(messageId, new Date().toISOString(), email, codeHash).run();
    } catch {
      // Unmigrated pre-008 schema (or transient metadata write failure) must
      // not consume a code for an OTP the provider already accepted; skip
      // auxiliary accepted-send metadata without changing the public success.
    }
  } catch (e) {
    if (!(e && e.preserveCode)) {
      await db.prepare('UPDATE account_email_codes SET consumed_at=? WHERE email=? AND code_hash=? AND consumed_at IS NULL')
        .bind(now, email, codeHash).run().catch(() => {});
    }
    throw e;
  }
  return json({ ok: true });
}

async function handleEmailVerify(request, env) {
  if ((request.method || 'GET').toUpperCase() !== 'POST') {
    return error(405, '不支持的请求方法', { Allow: 'POST' });
  }
  if (!emailConfigured(env)) return error(503, '邮箱登录未启用');
  requireTrustedOrigin(request, env);
  const data = await readJsonBody(request, MAX_BODY_BYTES);
  exactKeys(data, ['email', 'code']);
  const email = normalizeEmail(data.email);
  if (!email || typeof data.code !== 'string') throw new HttpError(400, '验证码无效或已过期');
  const code = data.code.trim();
  if (!CODE_RE.test(code)) throw new HttpError(400, '验证码无效或已过期');

  const db = env.DB;
  const nowMs = Date.now();
  const now = new Date(nowMs).toISOString();
  await enforceRateLimit(db, `email-verify:${await sha256Hex(email)}`, EMAIL_VERIFY_LIMIT, nowMs);
  await enforceIpLimit(request, db, 'email-verify-ip', nowMs);

  const row = await db.prepare(`SELECT id,code_hash,expires_at,attempts FROM account_email_codes
    WHERE email=? AND consumed_at IS NULL ORDER BY id DESC LIMIT 1`).bind(email).first();
  if (!row || typeof row.id !== 'number' || typeof row.code_hash !== 'string') {
    throw new HttpError(400, '验证码无效或已过期');
  }
  const attempts = Number(row.attempts);
  if (typeof row.expires_at !== 'string' || row.expires_at <= now) {
    await db.prepare('UPDATE account_email_codes SET consumed_at=? WHERE id=? AND consumed_at IS NULL').bind(now, row.id).run();
    throw new HttpError(400, '验证码无效或已过期');
  }
  if (!Number.isFinite(attempts) || attempts >= MAX_CODE_ATTEMPTS) {
    await db.prepare('UPDATE account_email_codes SET consumed_at=? WHERE id=? AND consumed_at IS NULL').bind(now, row.id).run();
    throw new HttpError(429, '验证码尝试次数过多，请重新获取');
  }

  const suppliedHash = await sha256Hex(`code\x00${email}\x00${code}`);
  if (!safeEqual(suppliedHash, row.code_hash)) {
    const nextAttempts = attempts + 1;
    const consumeAt = nextAttempts >= MAX_CODE_ATTEMPTS ? now : null;
    await db.prepare('UPDATE account_email_codes SET attempts=?,consumed_at=? WHERE id=? AND consumed_at IS NULL')
      .bind(nextAttempts, consumeAt, row.id).run();
    if (nextAttempts >= MAX_CODE_ATTEMPTS) throw new HttpError(429, '验证码尝试次数过多，请重新获取');
    throw new HttpError(400, '验证码无效或已过期');
  }

  const consumed = await db.prepare(`UPDATE account_email_codes SET consumed_at=?
    WHERE id=? AND consumed_at IS NULL AND expires_at>? AND attempts<?`)
    .bind(now, row.id, now, MAX_CODE_ATTEMPTS).run();
  if (changesOf(consumed) !== 1) throw new HttpError(400, '验证码无效或已过期');

  const userId = `email:${await sha256Hex(`email\x00${email}`)}`;
  const user = await upsertUser(db, userId, emailDisplayName(email), now, false);
  await ensureIdentity(db, 'email', email, userId, now);
  const token = await createSession(db, userId, nowMs);
  return json(
    { user: { id: user.id, name: user.name } },
    200,
    { 'Set-Cookie': sessionCookie(token) },
  );
}

async function handleLogout(request, env) {
  const method = (request.method || 'GET').toUpperCase();
  if (method !== 'POST') return error(405, '不支持的请求方法', { Allow: 'POST' });
  requireTrustedOrigin(request, env);
  const db = env?.DB;
  const token = cookieValue(request, COOKIE);
  if (db && typeof db.prepare === 'function' && token && SESSION_TOKEN.test(token)) {
    const tokenHash = await sha256Hex(token);
    try {
      await db.prepare('UPDATE account_sessions SET revoked_at=? WHERE hash=? AND revoked_at IS NULL')
        .bind(new Date().toISOString(), tokenHash).run();
    } catch {
      return error(503, '认证服务暂不可用');
    }
  }
  // Only the new account cookie is cleared; legacy ctamap_session and
  // CF_Authorization cookies are never modified.
  return json({ ok: true }, 200, { 'Set-Cookie': CLEAR_COOKIE });
}

async function handleGithubStart(request, env, url) {
  if ((request.method || 'GET').toUpperCase() !== 'GET') {
    return error(405, '不支持的请求方法', { Allow: 'GET' });
  }
  if (!githubConfigured(env)) return error(503, 'GitHub 登录未启用');
  const origin = oauthOrigin(env);
  if (!origin) return error(503, 'GitHub 登录未启用');
  const returnValues = url.searchParams.getAll('returnTo');
  if (returnValues.length > 1) throw new HttpError(400, 'returnTo 参数无效');
  const rawReturnTo = returnValues.length === 1 ? returnValues[0] : undefined;
  const returnTo = safeReturnTo(rawReturnTo);
  if (returnTo === null) throw new HttpError(400, 'returnTo 参数无效');

  // Production OAuth stays on apex. A login started at www is normalized
  // before state/PKCE are created, preserving only the validated returnTo.
  if (origin === PRODUCTION_CANONICAL_ORIGIN) {
    if (url.origin === PRODUCTION_WWW_ORIGIN) {
      const target = new URL('/api/auth/github', origin);
      if (rawReturnTo !== undefined) target.searchParams.set('returnTo', returnTo);
      return redirect(target.toString(), 302);
    }
    if (url.origin !== origin) throw new HttpError(403, '请求来源无效');
  } else if (url.origin !== origin) {
    throw new HttpError(403, '请求来源无效');
  }

  const db = env.DB;
  const nowMs = Date.now();
  await enforceIpLimit(request, db, 'github-start-ip', nowMs);

  const state = randomToken(32);
  const stateHash = await sha256Hex(state);
  const binding = randomToken(32);
  const bindingHash = await sha256Hex(binding);
  const codeVerifier = randomToken(32);
  const challengeBytes = new Uint8Array(
    await crypto.subtle.digest('SHA-256', enc.encode(codeVerifier)),
  );
  const codeChallenge = base64url(challengeBytes);
  const now = new Date(nowMs).toISOString();
  const expiresAt = new Date(nowMs + STATE_TTL_MS).toISOString();
  await db.prepare(`INSERT INTO account_oauth_states(state_hash,binding_hash,code_verifier,return_to,created_at,expires_at,used_at)
    VALUES(?,?,?,?,?,?,NULL)`).bind(stateHash, bindingHash, codeVerifier, returnTo, now, expiresAt).run();

  const params = new URLSearchParams({
    client_id: env.GITHUB_CLIENT_ID.trim(),
    redirect_uri: `${origin}${GITHUB_CALLBACK_PATH}`,
    scope: 'user:email',
    state,
    code_challenge: codeChallenge,
    code_challenge_method: 'S256',
  });
  return redirect(`${GITHUB_AUTHORIZE_URL}?${params.toString()}`, 302, {}, [oauthStateCookie(binding)]);
}

// A verified, one-time GitHub callback transaction can still fail because the
// provider rejected/abandoned it or an upstream call timed out. Send the browser
// back to the in-site login page with a fixed error code instead of stranding a
// top-level GET navigation on a bare JSON 502. The state is already consumed;
// retrying requires a fresh /api/auth/github start (new state/PKCE/cookie), and
// the code is never re-exchanged.
function githubLoginFailureRedirect(row, reason) {
  const params = new URLSearchParams({
    authError: reason,
    returnTo: safeReturnTo(row?.return_to) ?? '/',
  });
  return redirect(`/login/?${params.toString()}`, 302);
}

// Secret-free, fixed-shape observation for upstream fetch exceptions: only the
// callback stage (token/user/emails) and an explicit built-in error class name
// are emitted. Unknown names collapse to Error. No request URL/query/code/state/
// headers/token/provider body is logged.
const GITHUB_FETCH_ERROR_NAMES = new Set([
  'Error', 'TimeoutError', 'AbortError', 'TypeError', 'RangeError', 'NetworkError', 'DOMException',
]);
function noteGithubCallbackFetchFailure(stage, cause) {
  const safeStage = stage === 'token' || stage === 'user' || stage === 'emails' ? stage : 'unknown';
  const rawName = cause && typeof cause.name === 'string' ? cause.name : '';
  const safeName = GITHUB_FETCH_ERROR_NAMES.has(rawName) ? rawName : 'Error';
  try {
    console.warn(`ctamap.auth.github_callback_fetch_failed stage=${safeStage} error=${safeName}`);
  } catch {
    // Observation must never mask or alter the auth failure path.
  }
}

async function handleGithubCallback(request, env, url) {
  if ((request.method || 'GET').toUpperCase() !== 'GET') {
    return error(405, '不支持的请求方法', { Allow: 'GET' });
  }
  if (!githubConfigured(env)) return error(503, 'GitHub 登录未启用');
  // Both the canonical callback and the legacy alias must arrive at the
  // configured OAuth origin (apex for the production dual-host app). A callback
  // on www cannot see the apex host-only binding cookie and is rejected
  // explicitly instead of masking a misconfigured callback URL.
  const origin = oauthOrigin(env);
  if (!origin) return error(503, 'GitHub 登录未启用');
  if (url.origin !== origin) throw new HttpError(403, '请求来源无效');
  const errorValues = url.searchParams.getAll('error');
  const codes = url.searchParams.getAll('code');
  const states = url.searchParams.getAll('state');
  if (errorValues.length > 1) throw new HttpError(400, '授权参数无效');
  const hasError = errorValues.length === 1;
  const cancelled = hasError && typeof errorValues[0] === 'string' && errorValues[0].trim().length > 0;
  if (hasError) {
    // Provider error callback: exactly one non-empty error, one state, zero code.
    if (!cancelled || states.length !== 1 || codes.length !== 0) {
      throw new HttpError(400, '授权参数无效');
    }
  } else if (codes.length !== 1 || states.length !== 1) {
    // Normal callback: zero error, one code, one state.
    throw new HttpError(400, '授权参数无效');
  }
  let code = null;
  if (!cancelled) {
    code = codes[0];
    if (typeof code !== 'string' || code.length === 0 || code.length > 512 || /[\x00-\x1f\x7f\s]/.test(code)) {
      throw new HttpError(400, '授权参数无效');
    }
  }
  const state = states[0];
  if (typeof state !== 'string' || !STATE_TOKEN.test(state)) throw new HttpError(400, '登录状态无效或已过期');

  const db = env.DB;
  const nowMs = Date.now();
  const now = new Date(nowMs).toISOString();
  await enforceIpLimit(request, db, 'github-callback-ip', nowMs);
  const binding = cookieValue(request, OAUTH_COOKIE);
  if (!binding || !STATE_TOKEN.test(binding)) throw new HttpError(400, '登录状态无效或已过期');
  const bindingHash = await sha256Hex(binding);
  const stateHash = await sha256Hex(state);
  const row = await db.prepare(`SELECT state_hash,binding_hash,code_verifier,return_to,expires_at,used_at
    FROM account_oauth_states WHERE state_hash=?`).bind(stateHash).first();
  if (!row || row.used_at != null || typeof row.expires_at !== 'string' || row.expires_at <= now
    || typeof row.binding_hash !== 'string' || !safeEqual(bindingHash, row.binding_hash)
    || typeof row.code_verifier !== 'string' || !row.code_verifier
    || typeof row.return_to !== 'string') {
    throw new HttpError(400, '登录状态无效或已过期');
  }
  const consumed = await db.prepare(`UPDATE account_oauth_states SET used_at=?
    WHERE state_hash=? AND used_at IS NULL AND expires_at>?`).bind(now, stateHash, now).run();
  if (changesOf(consumed) !== 1) throw new HttpError(400, '登录状态无效或已过期');

  // Cancellation is only surfaced in-site after the same state/binding check
  // and single-use consumption; unverified callbacks remain JSON 400/403.
  if (cancelled) return githubLoginFailureRedirect(row, 'github_cancelled');

  const tokenParams = new URLSearchParams({
    client_id: env.GITHUB_CLIENT_ID.trim(),
    client_secret: env.GITHUB_CLIENT_SECRET.trim(),
    code,
    redirect_uri: `${origin}${GITHUB_CALLBACK_PATH}`,
    code_verifier: row.code_verifier,
  });
  let tokenResponse;
  try {
    tokenResponse = await fetch(GITHUB_TOKEN_URL, {
      method: 'POST',
      headers: {
        Accept: 'application/json',
        'Content-Type': 'application/x-www-form-urlencoded',
        'User-Agent': 'CTAmap',
      },
      body: tokenParams.toString(),
      redirect: 'error',
      signal: AbortSignal.timeout(8000),
    });
  } catch (e) {
    noteGithubCallbackFetchFailure('token', e);
    return githubLoginFailureRedirect(row, 'github_unavailable');
  }
  let tokenData;
  try {
    tokenData = await readProviderJson(tokenResponse, 'GitHub 登录失败，请稍后再试');
  } catch (e) {
    if (e instanceof HttpError && e.status === 502) return githubLoginFailureRedirect(row, 'github_unavailable');
    throw e;
  }
  if (tokenData.error || typeof tokenData.access_token !== 'string'
    || !tokenData.access_token || tokenData.access_token.length > 1024
    || /[\s\x00-\x1f\x7f]/.test(tokenData.access_token)) {
    return githubLoginFailureRedirect(row, 'github_unavailable');
  }
  if (tokenData.token_type !== undefined && String(tokenData.token_type).toLowerCase() !== 'bearer') {
    return githubLoginFailureRedirect(row, 'github_unavailable');
  }

  let userResponse;
  try {
    userResponse = await fetch(GITHUB_USER_URL, {
      headers: {
        Accept: 'application/vnd.github+json',
        Authorization: `Bearer ${tokenData.access_token}`,
        'User-Agent': 'CTAmap',
        'X-GitHub-Api-Version': '2022-11-28',
      },
      redirect: 'error',
      signal: AbortSignal.timeout(8000),
    });
  } catch (e) {
    noteGithubCallbackFetchFailure('user', e);
    return githubLoginFailureRedirect(row, 'github_unavailable');
  }
  let profile;
  try {
    profile = await readProviderJson(userResponse, 'GitHub 登录失败，请稍后再试');
  } catch (e) {
    if (e instanceof HttpError && e.status === 502) return githubLoginFailureRedirect(row, 'github_unavailable');
    throw e;
  }
  let githubId;
  if (typeof profile.id === 'number' && Number.isSafeInteger(profile.id) && profile.id > 0) {
    githubId = String(profile.id);
  } else if (typeof profile.id === 'string' && /^[1-9]\d{0,20}$/.test(profile.id)) {
    githubId = profile.id;
  } else {
    return githubLoginFailureRedirect(row, 'github_unavailable');
  }
  const login = typeof profile.login === 'string' ? profile.login : '';
  const rawName = typeof profile.name === 'string' && profile.name.trim() ? profile.name : login;
  const name = displayName(rawName, 'GitHub 用户');

  // Request user:email scope and read /user/emails. Only verified addresses
  // are normalized to the existing canonical email hash; they are recorded in
  // review_identity_keys so the same person cannot review across providers.
  // This never merges accounts, changes roles, or touches attachments.
  let emailsResponse;
  try {
    emailsResponse = await fetch(GITHUB_EMAILS_URL, {
      headers: {
        Accept: 'application/vnd.github+json',
        Authorization: `Bearer ${tokenData.access_token}`,
        'User-Agent': 'CTAmap',
        'X-GitHub-Api-Version': '2022-11-28',
      },
      redirect: 'error',
      signal: AbortSignal.timeout(8000),
    });
  } catch (e) {
    noteGithubCallbackFetchFailure('emails', e);
    return githubLoginFailureRedirect(row, 'github_unavailable');
  }
  let emailEntries;
  try {
    emailEntries = await readProviderJsonArray(emailsResponse, 'GitHub 登录失败，请稍后再试');
  } catch (e) {
    if (e instanceof HttpError && e.status === 502) return githubLoginFailureRedirect(row, 'github_unavailable');
    throw e;
  }
  const verifiedIdentityKeys = new Set();
  for (const entry of emailEntries) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) continue;
    if (entry.verified !== true) continue;
    const email = normalizeEmail(entry.email);
    if (!email) continue;
    verifiedIdentityKeys.add(await emailIdentityKey(email));
  }

  // GitHub identities are provider-scoped and never auto-linked to email or
  // Access identities, even if the profile happens to expose an email.
  const userId = `github:${await sha256Hex(`github\x00${githubId}`)}`;
  const user = await upsertUser(db, userId, name, now, true);
  await ensureIdentity(db, 'github', githubId, userId, now);
  try {
    await appendReviewIdentityKeys(db, userId, [...verifiedIdentityKeys]);
  } catch (cause) {
    // A deployment that has not applied the review_identity_keys migration yet
    // keeps login working, but the GitHub account then has no trusted keys and
    // the independent-review gate still rejects it. Any other write failure
    // propagates as a normal auth failure.
    if (!/no such table: review_identity_keys/i.test(String(cause?.message || cause))) throw cause;
  }
  const token = await createSession(db, userId, nowMs);
  const returnTo = safeReturnTo(row.return_to) ?? '/';
  return redirect(returnTo, 302, {}, [sessionCookie(token), CLEAR_OAUTH_COOKIE]);
}

export async function handleAuth(request, env = {}, options = {}) {
  try {
    let url;
    try {
      url = new URL(request.url);
    } catch {
      return error(400, '请求无效');
    }
    const path = url.pathname.replace(/\/+$/, '') || '/';
    if (!(path === '/api/auth' || path.startsWith('/api/auth/'))) return null;

    if (path === '/api/auth/session') return await handleSession(request, env, options);
    if (path === '/api/auth/email/start') return await handleEmailStart(request, env);
    if (path === '/api/auth/email/verify') return await handleEmailVerify(request, env);
    if (path === '/api/auth/logout') return await handleLogout(request, env);
    if (path === '/api/auth/github') return await handleGithubStart(request, env, url);
    if (path === GITHUB_CALLBACK_PATH || path === '/api/auth/github/callback') {
      return await handleGithubCallback(request, env, url);
    }
    return error(404, '接口不存在');
  } catch (e) {
    if (e instanceof HttpError) return error(e.status, e.message, e.headers);
    return error(503, '认证服务暂不可用');
  }
}
