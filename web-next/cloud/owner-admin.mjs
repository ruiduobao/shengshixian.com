// Owner-only private-revision admin authentication for CTAmap.
//
// This module is additive and self-contained: it does not modify the frozen
// accounts.mjs / session.mjs / review-identity.mjs objects (their hashes are
// pinned by package_auth_overlay.py). It builds on accounts.mjs account
// sessions and the existing D1 account_* tables.
//
// Trust model:
//   * Identity is the immutable GitHub provider user ID stored in
//     account_identities(provider='github', subject=<numeric id>) and mapped
//     to accounts.mjs' deterministic account id github:<sha256("github\0"+id)>.
//     Mutable display names (account_users.name) are never consulted, so a
//     user naming themselves the owner cannot pass.
//   * The owner must also pass an independent backend password
//     check. The expected password comes only from the Cloudflare
//     secret/env OWNER_ADMIN_PASSWORD; the submitted value is compared in
//     constant time (SHA-256 digests, fixed-length XOR). Success issues a
//     short-lived HttpOnly/Secure/SameSite=Strict cookie bound to the current
//     account session token hash; no secret is logged or returned.
//
// Environment (all required for owner admin; missing/invalid fails closed):
//   OWNER_ADMIN_GITHUB_ID   immutable numeric GitHub provider user ID, e.g.
//                           the value returned by GET https://api.github.com/users/<login>
//   OWNER_ADMIN_PASSWORD    backend password secret, Cloudflare secret only
//   PUBLIC_ORIGIN/AUTH_ORIGIN  exact trusted same origin (same rules as accounts.mjs)
//   DB                      D1 binding with accounts.sql applied
//
// Routes handled by handleOwnerAdminAuth():
//   GET  /api/owner-admin/session  -> { ok, owner, elevated, expiresAt }
//   POST /api/owner-admin/verify   -> JSON { "password": "..." }; sets elevation cookie
//   POST /api/owner-admin/logout   -> clears elevation cookie
//
// Reusable guards for the admin page / admin APIs:
//   authenticateOwnerSession(request, env, db)  owner GitHub session only
//   authenticateOwnerAdmin(request, env, db)    owner GitHub session + valid elevation cookie
//   guardOwnerAdminPage(request, env, db)       returns denied Response or null
//   guardOwnerAdmin(request, env, db)           returns denied Response or null
// All success objects: { ok: true, accountId, provider: 'github', providerUserId, method: 'account', expiresAt? }
// All failure objects: { ok: false, status, code } (fail closed, never throws for auth outcomes).

import { authenticateAccount } from './accounts.mjs';

const enc = new TextEncoder();
const OWNER_COOKIE = 'ctamap_owner_admin';
const ACCOUNT_COOKIE = 'ctamap_auth';
const SESSION_TOKEN_RE = /^[A-Za-z0-9_-]{43}$/;
const GITHUB_USER_ID_RE = /^[1-9][0-9]{0,20}$/;
const OWNER_COOKIE_RE = /^v1\.([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+)$/;
const MAX_OWNER_COOKIE_LENGTH = 2048;
const MAX_SECRET_LENGTH = 1024;
const MIN_SECRET_LENGTH = 8;
const MAX_BODY_BYTES = 2048;
const MAX_COOKIE_HEADER = 8192;
const OWNER_SECRET_FIELD = 'password';

const ELEVATION_TTL_MS = 15 * 60 * 1000;
const ELEVATION_TTL_SECONDS = Math.floor(ELEVATION_TTL_MS / 1000);
const CLOCK_SKEW_SECONDS = 60;
const RATE_WINDOW_MS = 10 * 60 * 1000;
const VERIFY_ACCOUNT_LIMIT = 10;
const VERIFY_IP_LIMIT = 30;

const CLEAR_OWNER_COOKIE = `${OWNER_COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT`;

class OwnerAdminHttpError extends Error {
  constructor(status, code, message, headers = {}) {
    super(message);
    this.status = status;
    this.code = code;
    this.headers = headers;
  }
}

function jsonResponse(data, status = 200, headers = {}) {
  return Response.json(data, {
    status,
    headers: {
      'Cache-Control': 'no-store',
      'X-Content-Type-Options': 'nosniff',
      'Referrer-Policy': 'no-referrer',
      ...headers,
    },
  });
}

function errorResponse(status, code, message, headers = {}) {
  return jsonResponse({ error: message, code }, status, headers);
}

function deniedJson(result) {
  const status = result?.status || 503;
  const code = result?.code || 'owner_admin_unavailable';
  let message = '无权访问';
  if (status === 503) message = '认证服务暂不可用';
  else if (status === 401) message = '需要管理员登录';
  else if (code === 'owner_admin_elevation_required') message = '需要后台密码验证';
  else if (code === 'owner_admin_verify_failed') message = '验证失败';
  else if (status === 429) message = '请求过于频繁，请稍后再试';
  return errorResponse(status, code, message);
}

function deniedPage(result) {
  const status = result?.status || 503;
  let text = '无权限';
  if (status === 503) text = '认证服务暂不可用';
  else if (status === 401) text = '需要管理员登录';
  else if (status === 429) text = '请求过于频繁，请稍后再试';
  return new Response(`<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex,nofollow"><title>${status} · CTAmap</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;background:#faf9f5;color:#142f40;font:16px/1.7 "Noto Sans SC","Microsoft YaHei",sans-serif}main{width:min(560px,100%);padding:32px;border:1px solid #e3ded2;border-radius:12px;background:#fff}h1{margin:0 0 8px;font-size:1.6rem}p{margin:0 0 14px;color:#3c5766}a{color:#05635e}</style></head><body><main><p>访问受限</p><h1>${text}</h1><p>此页面仅对授权的管理员账号开放。</p><p><a href="/">返回首页</a></p></main></body></html>`, {
    status,
    headers: {
      'Content-Type': 'text/html; charset=utf-8',
      'Cache-Control': 'no-store',
      'X-Content-Type-Options': 'nosniff',
      'X-Robots-Tag': 'noindex, nofollow',
      'Referrer-Policy': 'no-referrer',
    },
  });
}

function dbReady(env) {
  return Boolean(env && env.DB && typeof env.DB.prepare === 'function');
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

function trustedOrigin(env) {
  if (!env || typeof env !== 'object') return null;
  if (env.AUTH_ORIGIN !== undefined && env.AUTH_ORIGIN !== null && String(env.AUTH_ORIGIN).trim() !== '') {
    return parseOrigin(env.AUTH_ORIGIN);
  }
  return parseOrigin(env.PUBLIC_ORIGIN);
}

function ownerConfig(env) {
  if (!env || typeof env !== 'object') return null;
  const rawId = env.OWNER_ADMIN_GITHUB_ID;
  if (typeof rawId !== 'string') return null;
  const githubId = rawId.trim();
  if (!GITHUB_USER_ID_RE.test(githubId)) return null;
  const backendSecret = env.OWNER_ADMIN_PASSWORD;
  if (typeof backendSecret !== 'string'
    || backendSecret.length < MIN_SECRET_LENGTH
    || backendSecret.length > MAX_SECRET_LENGTH
    || backendSecret.trim().length === 0
    || /[\r\n]/.test(backendSecret)) return null;
  const origin = trustedOrigin(env);
  if (!origin) return null;
  return { githubId, backendSecret, origin };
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

function decodeBase64url(value) {
  if (typeof value !== 'string' || !/^[A-Za-z0-9_-]+$/.test(value)) return null;
  try {
    const padded = value.replaceAll('-', '+').replaceAll('_', '/') + '='.repeat((4 - value.length % 4) % 4);
    const binary = atob(padded);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
    return bytes;
  } catch {
    return null;
  }
}

function cookieValue(request, name) {
  const raw = request.headers.get('Cookie');
  if (typeof raw !== 'string' || raw.length > MAX_COOKIE_HEADER) return null;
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

function requireTrustedOrigin(request, origin) {
  let requestOrigin;
  try {
    requestOrigin = new URL(request.url).origin;
  } catch {
    throw new OwnerAdminHttpError(400, 'invalid_request', '请求无效');
  }
  if (requestOrigin !== origin) throw new OwnerAdminHttpError(403, 'invalid_origin', '请求来源无效');
  const headerOrigin = request.headers.get('Origin');
  if (headerOrigin !== origin) throw new OwnerAdminHttpError(403, 'invalid_origin', '请求来源无效');
  const referer = request.headers.get('Referer');
  if (referer) {
    try {
      if (new URL(referer).origin !== origin) throw new OwnerAdminHttpError(403, 'invalid_origin', '请求来源无效');
    } catch (e) {
      if (e instanceof OwnerAdminHttpError) throw e;
      throw new OwnerAdminHttpError(403, 'invalid_origin', '请求来源无效');
    }
  }
  const site = (request.headers.get('Sec-Fetch-Site') || '').toLowerCase();
  if (site === 'cross-site' || site === 'same-site') {
    throw new OwnerAdminHttpError(403, 'invalid_origin', '请求来源无效');
  }
}

function exactKeys(data, expected) {
  const keys = Object.keys(data);
  if (keys.length !== expected.length || expected.some((key) => !Object.prototype.hasOwnProperty.call(data, key))) {
    throw new OwnerAdminHttpError(400, 'invalid_body', '请求字段不完整或包含不支持的字段');
  }
}

async function readJsonBody(request, maxBytes) {
  const type = (request.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase();
  if (type !== 'application/json') {
    throw new OwnerAdminHttpError(415, 'invalid_content_type', '仅接受 application/json');
  }
  const length = request.headers.get('Content-Length');
  if (length !== null && (!/^\d+$/.test(length) || Number(length) > maxBytes)) {
    throw new OwnerAdminHttpError(413, 'invalid_body', '请求体过大或长度无效');
  }
  if (!request.body) throw new OwnerAdminHttpError(400, 'invalid_body', '请求体不能为空');
  const reader = request.body.getReader();
  let size = 0;
  const chunks = [];
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    size += value.length;
    if (size > maxBytes) {
      await reader.cancel();
      throw new OwnerAdminHttpError(413, 'invalid_body', '请求体过大');
    }
    chunks.push(value);
  }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.length;
  }
  let data;
  try {
    data = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes));
  } catch {
    throw new OwnerAdminHttpError(400, 'invalid_body', '请求体不是有效的 JSON');
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new OwnerAdminHttpError(400, 'invalid_body', '请求体必须为 JSON 对象');
  }
  return data;
}

// Fixed-length constant-time comparison over SHA-256 digests. The expected
// backend secret length is not leaked through the comparison itself.
async function passwordMatches(provided, expected) {
  if (typeof provided !== 'string' || provided.length === 0 || provided.length > MAX_SECRET_LENGTH) return false;
  if (typeof expected !== 'string') return false;
  let left;
  let right;
  try {
    [left, right] = await Promise.all([
      crypto.subtle.digest('SHA-256', enc.encode(provided)),
      crypto.subtle.digest('SHA-256', enc.encode(expected)),
    ]);
  } catch {
    return false;
  }
  const a = new Uint8Array(left);
  const b = new Uint8Array(right);
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) diff |= a[i] ^ b[i];
  return diff === 0;
}

// Derive a purpose-separated HMAC key for the elevation cookie so the backend
// password secret itself is never used directly as a signing key.
async function elevationSigningKey(config) {
  const base = await crypto.subtle.importKey(
    'raw',
    enc.encode(config.backendSecret),
    'HKDF',
    false,
    ['deriveKey'],
  );
  return await crypto.subtle.deriveKey(
    {
      name: 'HKDF',
      hash: 'SHA-256',
      salt: enc.encode('ctamap-owner-admin-v1'),
      info: enc.encode('owner-admin-elevation-cookie'),
    },
    base,
    { name: 'HMAC', hash: 'SHA-256', length: 256 },
    false,
    ['sign', 'verify'],
  );
}

async function issueElevationToken(config, accountId, sessionTokenHash, nowMs) {
  const iat = Math.floor(nowMs / 1000);
  const exp = iat + ELEVATION_TTL_SECONDS;
  const payload = { v: 1, sub: accountId, sid: sessionTokenHash, iat, exp };
  const body = base64url(enc.encode(JSON.stringify(payload)));
  const key = await elevationSigningKey(config);
  const signature = new Uint8Array(await crypto.subtle.sign('HMAC', key, enc.encode(`v1.${body}`)));
  return {
    token: `v1.${body}.${base64url(signature)}`,
    expiresAt: new Date(exp * 1000).toISOString(),
  };
}

async function verifyElevationToken(config, token, accountId, sessionTokenHash, nowMs) {
  if (typeof token !== 'string' || token.length === 0 || token.length > MAX_OWNER_COOKIE_LENGTH) return null;
  const match = OWNER_COOKIE_RE.exec(token);
  if (!match) return null;
  const [, body, sigText] = match;
  const bodyBytes = decodeBase64url(body);
  const sigBytes = decodeBase64url(sigText);
  if (!bodyBytes || !sigBytes) return null;
  let payload;
  try {
    payload = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bodyBytes));
  } catch {
    return null;
  }
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) return null;
  if (payload.v !== 1 || payload.sub !== accountId || payload.sid !== sessionTokenHash) return null;
  if (!Number.isSafeInteger(payload.iat) || !Number.isSafeInteger(payload.exp)) return null;
  const seconds = Math.floor(nowMs / 1000);
  if (payload.exp <= seconds || payload.iat > seconds + CLOCK_SKEW_SECONDS) return null;
  if (payload.exp - payload.iat > ELEVATION_TTL_SECONDS) return null;
  let key;
  try {
    key = await elevationSigningKey(config);
    const ok = await crypto.subtle.verify('HMAC', key, sigBytes, enc.encode(`v1.${body}`));
    if (!ok) return null;
  } catch {
    return null;
  }
  return { expiresAt: new Date(payload.exp * 1000).toISOString() };
}

function forbidden(code = 'owner_admin_forbidden') {
  return { ok: false, status: 403, code };
}

async function loadOwnerSession(request, env, db) {
  const config = ownerConfig(env);
  if (!config || !db || typeof db.prepare !== 'function') {
    return { ok: false, status: 503, code: 'owner_admin_unavailable' };
  }
  let account;
  try {
    account = await authenticateAccount(request, env, db);
  } catch {
    return { ok: false, status: 503, code: 'owner_admin_unavailable' };
  }
  if (!account) return { ok: false, status: 401, code: 'owner_admin_login_required' };
  // Only a real account session can elevate. Access/legacy sessions, email
  // accounts and any other provider fail closed.
  if (account.method !== 'account' || typeof account.id !== 'string' || !account.id.startsWith('github:')) {
    return forbidden();
  }
  const expectedId = `github:${await sha256Hex(`github\x00${config.githubId}`)}`;
  if (account.id !== expectedId) return forbidden();
  let row;
  try {
    row = await db.prepare('SELECT user_id FROM account_identities WHERE provider=? AND subject=?')
      .bind('github', config.githubId).first();
  } catch {
    return { ok: false, status: 503, code: 'owner_admin_unavailable' };
  }
  if (!row || row.user_id !== account.id) return forbidden();
  return {
    ok: true,
    accountId: account.id,
    provider: 'github',
    providerUserId: config.githubId,
    method: 'account',
  };
}

export async function authenticateOwnerSession(request, env = {}, db = env?.DB) {
  try {
    return await loadOwnerSession(request, env, db);
  } catch {
    return { ok: false, status: 503, code: 'owner_admin_unavailable' };
  }
}

async function elevationForRequest(request, env, accountId) {
  const config = ownerConfig(env);
  if (!config) return null;
  const elevationToken = cookieValue(request, OWNER_COOKIE);
  if (!elevationToken) return null;
  const sessionToken = cookieValue(request, ACCOUNT_COOKIE);
  if (!sessionToken || !SESSION_TOKEN_RE.test(sessionToken)) return null;
  const sid = await sha256Hex(sessionToken);
  try {
    return await verifyElevationToken(config, elevationToken, accountId, sid, Date.now());
  } catch {
    return null;
  }
}

export async function authenticateOwnerAdmin(request, env = {}, db = env?.DB) {
  try {
    const session = await loadOwnerSession(request, env, db);
    if (!session.ok) return session;
    const elevation = await elevationForRequest(request, env, session.accountId);
    if (!elevation) return forbidden('owner_admin_elevation_required');
    return {
      ok: true,
      accountId: session.accountId,
      provider: 'github',
      providerUserId: session.providerUserId,
      method: 'account',
      expiresAt: elevation.expiresAt,
    };
  } catch {
    return { ok: false, status: 503, code: 'owner_admin_unavailable' };
  }
}

export async function guardOwnerAdmin(request, env = {}, db = env?.DB) {
  const result = await authenticateOwnerAdmin(request, env, db);
  return result.ok ? null : deniedJson(result);
}

export async function guardOwnerAdminPage(request, env = {}, db = env?.DB) {
  const result = await authenticateOwnerSession(request, env, db);
  return result.ok ? null : deniedPage(result);
}

export function isOwnerAdminPagePath(path) {
  if (typeof path !== 'string') return false;
  const normalized = path.replace(/\/+$/, '') || '/';
  return normalized === '/admin' || normalized.startsWith('/admin/');
}

export function isOwnerAdminApiPath(path) {
  if (typeof path !== 'string') return false;
  const normalized = path.replace(/\/+$/, '') || '/';
  return normalized === '/api/admin' || normalized.startsWith('/api/admin/')
    || normalized === '/api/owner-admin' || normalized.startsWith('/api/owner-admin/');
}

async function failedCount(db, subject, window) {
  const row = await db.prepare('SELECT count FROM account_rate_limits WHERE subject=? AND window_start=?')
    .bind(subject, window).first();
  if (!row) return 0;
  const count = Number(row.count);
  return Number.isFinite(count) && count > 0 ? count : 0;
}

async function addFailure(db, subject, window) {
  await db.prepare('INSERT OR IGNORE INTO account_rate_limits(subject,window_start,count) VALUES(?,?,0)')
    .bind(subject, window).run();
  await db.prepare('UPDATE account_rate_limits SET count=count+1 WHERE subject=? AND window_start=?')
    .bind(subject, window).run();
}

async function checkVerifyRate(request, db, accountId) {
  const nowMs = Date.now();
  const window = Math.floor(nowMs / RATE_WINDOW_MS);
  const accountSubject = `owner-admin-verify-account:${await sha256Hex(accountId)}`;
  const ipSubject = `owner-admin-verify-ip:${await sha256Hex(clientIp(request) || 'unknown')}`;
  let accountFailures;
  let ipFailures;
  try {
    accountFailures = await failedCount(db, accountSubject, window);
    ipFailures = await failedCount(db, ipSubject, window);
  } catch {
    throw new OwnerAdminHttpError(503, 'owner_admin_unavailable', '认证服务暂不可用');
  }
  if (accountFailures >= VERIFY_ACCOUNT_LIMIT || ipFailures >= VERIFY_IP_LIMIT) {
    const retryAfter = Math.max(1, Math.ceil(((window + 1) * RATE_WINDOW_MS - nowMs) / 1000));
    throw new OwnerAdminHttpError(429, 'rate_limited', '请求过于频繁，请稍后再试', { 'Retry-After': String(retryAfter) });
  }
  return { nowMs, window, accountSubject, ipSubject };
}

async function recordVerifyFailure(db, state) {
  try {
    await addFailure(db, state.accountSubject, state.window);
    await addFailure(db, state.ipSubject, state.window);
  } catch {
    // The request is still denied; a failed audit counter must not turn a
    // wrong password into success.
  }
}

function ownerCookie(token) {
  return `${OWNER_COOKIE}=${token}; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=${ELEVATION_TTL_SECONDS}`;
}

async function handleStatus(request, env) {
  const session = await authenticateOwnerSession(request, env, env?.DB);
  if (!session.ok) return deniedJson(session);
  const elevation = await elevationForRequest(request, env, session.accountId);
  return jsonResponse({
    ok: true,
    owner: true,
    provider: 'github',
    elevated: Boolean(elevation),
    expiresAt: elevation ? elevation.expiresAt : null,
  });
}

async function handleVerify(request, env) {
  const config = ownerConfig(env);
  if (!config || !dbReady(env)) {
    throw new OwnerAdminHttpError(503, 'owner_admin_unavailable', '认证服务暂不可用');
  }
  requireTrustedOrigin(request, config.origin);
  const session = await authenticateOwnerSession(request, env, env.DB);
  if (!session.ok) return deniedJson(session);
  const body = await readJsonBody(request, MAX_BODY_BYTES);
  exactKeys(body, [OWNER_SECRET_FIELD]);
  const rate = await checkVerifyRate(request, env.DB, session.accountId);
  const matched = await passwordMatches(body[OWNER_SECRET_FIELD], config.backendSecret);
  if (!matched) {
    await recordVerifyFailure(env.DB, rate);
    return deniedJson({ ok: false, status: 403, code: 'owner_admin_verify_failed' });
  }
  const sessionToken = cookieValue(request, ACCOUNT_COOKIE);
  if (!sessionToken || !SESSION_TOKEN_RE.test(sessionToken)) {
    return deniedJson({ ok: false, status: 401, code: 'owner_admin_login_required' });
  }
  const issued = await issueElevationToken(config, session.accountId, await sha256Hex(sessionToken), rate.nowMs);
  return jsonResponse(
    { ok: true, owner: true, elevated: true, expiresAt: issued.expiresAt },
    200,
    { 'Set-Cookie': ownerCookie(issued.token) },
  );
}

async function handleLogout(request, env) {
  const config = ownerConfig(env);
  if (!config) throw new OwnerAdminHttpError(503, 'owner_admin_unavailable', '认证服务暂不可用');
  requireTrustedOrigin(request, config.origin);
  return jsonResponse({ ok: true }, 200, { 'Set-Cookie': CLEAR_OWNER_COOKIE });
}

export async function handleOwnerAdminAuth(request, env = {}) {
  let url;
  try {
    url = new URL(request.url);
  } catch {
    return errorResponse(400, 'invalid_request', '请求无效');
  }
  const path = url.pathname.replace(/\/+$/, '') || '/';
  if (path !== '/api/owner-admin/session' && path !== '/api/owner-admin/verify' && path !== '/api/owner-admin/logout') {
    return null;
  }
  const method = (request.method || 'GET').toUpperCase();
  const allowed = path === '/api/owner-admin/session' ? 'GET' : 'POST';
  if (method !== allowed) {
    return errorResponse(405, 'method_not_allowed', '不支持的请求方法', { Allow: allowed });
  }
  try {
    if (path === '/api/owner-admin/session') return await handleStatus(request, env);
    if (path === '/api/owner-admin/verify') return await handleVerify(request, env);
    return await handleLogout(request, env);
  } catch (error) {
    if (error instanceof OwnerAdminHttpError) {
      return errorResponse(error.status, error.code, error.message, error.headers);
    }
    return errorResponse(503, 'owner_admin_unavailable', '认证服务暂不可用');
  }
}

export const OWNER_ADMIN_COOKIE_NAME = OWNER_COOKIE;
export const OWNER_ADMIN_ELEVATION_TTL_SECONDS = ELEVATION_TTL_SECONDS;
