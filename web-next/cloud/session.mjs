// Standalone Cloudflare Access authentication for the proposals/review API.
//
// Configure the Access application with:
//   ACCESS_ISSUER            https://<team-name>.cloudflareaccess.com
//   ACCESS_AUD               Access application Audience (AUD) tag
//   ACCESS_REVIEWER_EMAILS   comma-separated reviewer emails (case-insensitive)
//   ACCESS_ADMIN_EMAILS      optional comma-separated admin emails
//
// Users sign in through Access by visiting /edit/ or /review/. Access injects
// Cf-Access-Jwt-Assertion on protected requests; unprotected paths such as
// /api/session receive the same signed JWT in the CF_Authorization cookie.
// This module verifies either RS256 token against the team JWKS and enforces
// issuer, audience, expiry, and nbf claims. No users or sessions table is
// needed for Access identities. If no Access JWT is present, optional email/
// GitHub account sessions from accounts.mjs are checked next (always role
// 'user'), followed by a legacy editor ctamap_session cookie verified against
// the optional DB binding's users/sessions tables. Reviewer/admin roles still
// come only from the Access claims above.

import { handleAuth, authenticateAccount } from './accounts.mjs';

const enc = new TextEncoder();
const TEAM = /^https:\/\/[a-z0-9-]+\.cloudflareaccess\.com$/;
const JWT_SEGMENT = /^[A-Za-z0-9_-]+$/;
const EMAIL = /^[^\s@\x00-\x1f\x7f]+@[^\s@\x00-\x1f\x7f]+$/;
const SESSION_COOKIE = 'ctamap_session';
const SESSION_TOKEN = /^[A-Za-z0-9_-]{43}$/;
const ACCESS_HEADER = 'Cf-Access-Jwt-Assertion';
const ACCESS_COOKIE = 'CF_Authorization';
const MAX_JWT_LENGTH = 12000;
const MAX_JWKS_BYTES = 512 * 1024;
const KEY_TTL_MS = 5 * 60 * 1000;
const RETRY_TTL_MS = 30 * 1000;
const ROLES = new Set(['user', 'reviewer', 'admin']);
const ACCESS_ENV_KEYS = ['ACCESS_ISSUER', 'ACCESS_AUD', 'ACCESS_REVIEWER_EMAILS', 'ACCESS_ADMIN_EMAILS'];
const jwksCache = new Map();

class SessionUnavailable extends Error {
  constructor(message = '登录服务暂不可用') {
    super(message);
    this.status = 503;
  }
}

const json = (data, status = 200, headers = {}) => Response.json(data, {
  status,
  headers: { 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', ...headers },
});

const sha256 = async (value) => Array.from(
  new Uint8Array(await crypto.subtle.digest('SHA-256', enc.encode(value))),
  (byte) => byte.toString(16).padStart(2, '0'),
).join('');

function emailSet(raw) {
  if (raw === undefined || raw === null || raw === '') return new Set();
  if (typeof raw !== 'string') throw new SessionUnavailable('登录服务未正确配置');
  const values = raw.split(',').map((item) => item.trim().toLowerCase()).filter(Boolean);
  if (values.some((email) => email.length > 254 || !EMAIL.test(email))) {
    throw new SessionUnavailable('登录服务未正确配置');
  }
  return new Set(values);
}

function accessConfigured(env) {
  return ACCESS_ENV_KEYS.some((key) => env[key] !== undefined && env[key] !== null && String(env[key]).trim() !== '');
}

// Public deployments enable Access and/or ordinary account login. In that
// mode a legacy editor session may still authenticate, but it must not carry
// reviewer/admin rights: independent review authority comes only from Access.
function publicDeployment(env) {
  if (!env || typeof env !== 'object') return false;
  if (accessConfigured(env)) return true;
  for (const key of ['GITHUB_CLIENT_ID', 'GITHUB_CLIENT_SECRET', 'RESEND_API_KEY', 'AUTH_EMAIL_FROM']) {
    const value = env[key];
    if (value !== undefined && value !== null && String(value).trim() !== '') return true;
  }
  return false;
}

function accessConfig(env) {
  if (!accessConfigured(env)) return null;
  const issuer = typeof env.ACCESS_ISSUER === 'string' ? env.ACCESS_ISSUER.trim() : '';
  const aud = typeof env.ACCESS_AUD === 'string' ? env.ACCESS_AUD.trim() : '';
  if (!TEAM.test(issuer) || !aud || aud.length > 512) throw new SessionUnavailable('登录服务未正确配置');
  return {
    issuer,
    aud,
    reviewers: emailSet(env.ACCESS_REVIEWER_EMAILS),
    admins: emailSet(env.ACCESS_ADMIN_EMAILS),
  };
}

function decodeBytes(segment) {
  const padded = segment.replaceAll('-', '+').replaceAll('_', '/') + '='.repeat((4 - segment.length % 4) % 4);
  const binary = atob(padded);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

function decodeText(segment) {
  return new TextDecoder('utf-8', { fatal: true }).decode(decodeBytes(segment));
}

function parseObject(text) {
  const value = JSON.parse(text);
  return value && typeof value === 'object' && !Array.isArray(value) ? value : null;
}

async function accessKeys(issuer, kid, now) {
  const cached = jwksCache.get(issuer);
  if (cached && cached.expires > now && (cached.keys.has(kid) || cached.retryAfter > now)) return cached.keys;

  let body;
  try {
    const response = await fetch(`${issuer}/cdn-cgi/access/certs`, {
      headers: { Accept: 'application/json' },
      redirect: 'error',
      signal: AbortSignal.timeout(5000),
    });
    if (!response.ok) throw new Error('status');
    const text = await response.text();
    if (enc.encode(text).length > MAX_JWKS_BYTES) throw new Error('size');
    body = JSON.parse(text);
  } catch {
    throw new SessionUnavailable('登录验证服务暂不可用');
  }
  if (!body || !Array.isArray(body.keys)) throw new SessionUnavailable('登录验证服务暂不可用');

  const keys = new Map();
  for (const key of body.keys) {
    if (key && key.kty === 'RSA' && key.alg === 'RS256' && typeof key.kid === 'string'
      && key.kid.length > 0 && key.kid.length <= 256 && (!key.use || key.use === 'sig')) {
      keys.set(key.kid, key);
    }
  }
  jwksCache.set(issuer, { keys, expires: now + KEY_TTL_MS, retryAfter: now + RETRY_TTL_MS });
  return keys;
}

// Invalid tokens return null; unavailable configuration/JWKS throws 503.
async function verifyAccessJwt(jwt, config, now) {
  if (typeof jwt !== 'string' || jwt.length === 0 || jwt.length > MAX_JWT_LENGTH) return null;
  let header, claims, signature, input;
  try {
    const parts = jwt.split('.');
    if (parts.length !== 3 || parts.some((part) => !JWT_SEGMENT.test(part))) return null;
    header = parseObject(decodeText(parts[0]));
    claims = parseObject(decodeText(parts[1]));
    if (!header || !claims) return null;
    signature = decodeBytes(parts[2]);
    input = enc.encode(`${parts[0]}.${parts[1]}`);
  } catch {
    return null;
  }

  if (header.alg !== 'RS256' || header.crit !== undefined || typeof header.kid !== 'string'
    || header.kid.length === 0 || header.kid.length > 256) return null;

  const seconds = Math.floor(now / 1000);
  const audienceOk = typeof claims.aud === 'string'
    ? claims.aud === config.aud
    : Array.isArray(claims.aud) && claims.aud.some((item) => typeof item === 'string' && item === config.aud);
  if (claims.iss !== config.issuer || !audienceOk
    || !Number.isSafeInteger(claims.exp) || claims.exp <= seconds
    || (claims.nbf !== undefined && (!Number.isSafeInteger(claims.nbf) || claims.nbf > seconds))
    || (claims.iat !== undefined && !Number.isSafeInteger(claims.iat))
    || typeof claims.sub !== 'string' || claims.sub.length === 0 || claims.sub.length > 255
    || typeof claims.email !== 'string' || claims.email.length > 254) return null;

  const email = claims.email.trim().toLowerCase();
  if (!email || !EMAIL.test(email)) return null;

  const keys = await accessKeys(config.issuer, header.kid, now);
  const jwk = keys.get(header.kid);
  if (!jwk) return null;
  try {
    const key = await crypto.subtle.importKey('jwk', jwk, { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' }, false, ['verify']);
    if (!await crypto.subtle.verify('RSASSA-PKCS1-v1_5', key, signature, input)) return null;
  } catch {
    return null;
  }

  const role = config.admins.has(email) ? 'admin' : config.reviewers.has(email) ? 'reviewer' : 'user';
  // Verified email is the canonical account identity across Access, email-code
  // and (when separately verified) account logins. This keeps independent
  // review checks meaningful when the same person switches login method,
  // while remaining stable and non-reversible.
  const id = `email:${await sha256(`email\x00${email}`)}`;
  const name = (email.split('@')[0] || '').trim().slice(0, 80) || '用户';
  return Object.defineProperty({ id, role, method: 'access' }, 'name', {
    value: name, enumerable: false, configurable: true,
  });
}

function accessCookie(request) {
  const values = (request.headers.get('Cookie') || '').split(';')
    .map((item) => item.trim())
    .filter((item) => item.startsWith(`${ACCESS_COOKIE}=`))
    .map((item) => item.slice(ACCESS_COOKIE.length + 1));
  if (values.length === 0) return null;
  // Multiple cookies are ambiguous and must not authenticate.
  return values.length === 1 ? values[0] : '';
}

async function legacyIdentity(request, db, env) {
  if (!db || typeof db.prepare !== 'function') return null;
  const cookies = (request.headers.get('Cookie') || '').split(';')
    .map((item) => item.trim()).filter((item) => item.startsWith(`${SESSION_COOKIE}=`));
  if (cookies.length !== 1) return null;
  const token = cookies[0].slice(SESSION_COOKIE.length + 1);
  if (!SESSION_TOKEN.test(token)) return null;
  try {
    const row = await db.prepare(`SELECT u.id,u.role FROM sessions s JOIN users u ON u.id=s.user_id
      WHERE s.hash=? AND s.expires_at>? AND u.disabled=0`)
      .bind(await sha256(token), new Date().toISOString()).first();
    if (!row || typeof row.id !== 'string' || !ROLES.has(row.role)) return null;
    // In public mode legacy sessions keep authenticating but lose elevated
    // reviewer/admin roles so they cannot supply independent review permission.
    const role = publicDeployment(env) && row.role !== 'user' ? 'user' : row.role;
    return Object.defineProperty({ id: row.id, role, method: 'legacy' }, 'name', {
      value: row.id, enumerable: false, configurable: true,
    });
  } catch {
    // A standalone deployment has no legacy users/sessions tables; that is not an error.
    return null;
  }
}

// Returns { id, role, method } or null. Throws a 503 error on Access misconfiguration
// or an unavailable JWKS endpoint. Access JWT takes precedence over the legacy cookie.
export async function authenticate(request, env = {}, db = undefined) {
  const config = accessConfig(env);
  const headerJwt = request.headers.get(ACCESS_HEADER);
  const accessJwt = headerJwt !== null ? headerJwt : accessCookie(request);
  if (accessJwt !== null) {
    if (!config) return null;
    return await verifyAccessJwt(accessJwt, config, Date.now());
  }
  const store = db ?? env?.DB;
  const account = await authenticateAccount(request, env, store);
  if (account) return account;
  return await legacyIdentity(request, store, env);
}

export async function handleSession(request, env = {}) {
  let path = '';
  try {
    path = new URL(request.url).pathname.replace(/\/+$/, '') || '/';
    if (path === '/api/auth' || path.startsWith('/api/auth/')) {
      if (path === '/api/auth/session' && (request.method || 'GET').toUpperCase() === 'GET') {
        let identity = null;
        try {
          identity = await authenticate(request, env, env?.DB);
        } catch {
          // The auth-session probe still reports provider availability; invalid
          // or unavailable Access credentials cannot authenticate the user.
          identity = null;
        }
        return await handleAuth(request, env, { identity });
      }
      return await handleAuth(request, env);
    }
    if (path !== '/api/session') return null;
    if (request.method !== 'GET') return json({ error: '不支持的请求方法' }, 405, { Allow: 'GET' });
    const account = await authenticate(request, env, env.DB);
    return json(account
      ? { authenticated: true, role: account.role }
      : { authenticated: false, role: null });
  } catch (error) {
    if (path === '/api/auth' || path.startsWith('/api/auth/')) {
      if (error instanceof SessionUnavailable) return json({ error: error.message }, 503);
      return json({ error: '认证服务暂不可用' }, 503);
    }
    if (error instanceof SessionUnavailable) return json({ error: error.message }, 503);
    return json({ error: '会话服务暂不可用' }, 503);
  }
}
