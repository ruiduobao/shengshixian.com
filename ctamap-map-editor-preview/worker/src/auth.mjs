import { ApiError, bad, base64url, constantEqual, encoder, sha256 } from './protocol.mjs';

const TOKEN = /^[A-Za-z0-9_-]{43}$/;
const JWT_PART = /^[A-Za-z0-9_-]+$/;
const TEAM = /^https:\/\/[a-z0-9-]+\.cloudflareaccess\.com$/;
const ACCESS_ACTION = 'ctamap_proposal';
const HOUR = 3600;
const siteverify = 'https://challenges.cloudflare.com/turnstile/v0/siteverify';

export function values(value) {
  return typeof value === 'string' ? value.split(',').map((item) => item.trim()).filter(Boolean) : [];
}

function unavailable() {
  return new ApiError(503, 'service_unavailable', 'Authentication or posting is unavailable.');
}

function forbidden() {
  return new ApiError(403, 'maintainer_required', 'Maintainer authentication is required.');
}

export function bearer(request) {
  return /^Bearer ([A-Za-z0-9_-]{43})$/.exec(request.headers.get('Authorization') || '')?.[1];
}

export function local(request, env) {
  return env.POSTING_MODE === 'local' && ['localhost', '127.0.0.1', '[::1]'].includes(new URL(request.url).hostname);
}

export function serviceConfig(request, env) {
  return {
    postingMode: local(request, env) ? 'local' : env.POSTING_MODE === 'local' ? 'disabled' : env.POSTING_MODE || 'turnstile',
    turnstileSiteKey: (env.POSTING_MODE || 'turnstile') === 'turnstile' ? env.TURNSTILE_SITE_KEY || null : null,
    turnstileAction: ACCESS_ACTION,
    reviewMode: local(request, env) && TOKEN.test(env.REVIEW_LOCAL_SECRET || '') ? 'local-bearer' : 'cloudflare-access',
  };
}

export function newEditToken() {
  return base64url(crypto.getRandomValues(new Uint8Array(32)));
}

export async function authorDigest(request, id) {
  const token = bearer(request);
  return token ? sha256(`${id}:${token}`) : null;
}

function connectingAddress(request) {
  const address = request.headers.get('CF-Connecting-IP');
  if (!request.cf || !address) throw unavailable();
  if (/^\d{1,3}(?:\.\d{1,3}){3}$/.test(address)) {
    const octets = address.split('.').map(Number);
    if (octets.every((octet) => octet <= 255)) return { address, bucket: octets.join('.') };
  }
  if (/^[\da-f:]+$/i.test(address) && address.includes(':')) {
    try {
      const normalized = new URL(`http://[${address}]/`).hostname.slice(1, -1);
      const [first, last] = normalized.split('::');
      const prefix = first ? first.split(':') : [];
      if (last !== undefined) {
        const suffix = last ? last.split(':') : [];
        prefix.push(...Array(8 - prefix.length - suffix.length).fill('0'), ...suffix);
      }
      return { address, bucket: `${prefix.slice(0, 4).join(':')}/64` };
    } catch {
      throw unavailable();
    }
  }
  throw unavailable();
}

async function ipSubject(request, env) {
  if (local(request, env)) return { subject: 'loopback' };
  if (!['turnstile', 'ip-quota'].includes(env.POSTING_MODE || 'turnstile') || !TOKEN.test(env.RATE_LIMIT_SECRET || '')) {
    throw unavailable();
  }
  const { address, bucket } = connectingAddress(request);
  const key = await crypto.subtle.importKey('raw', encoder.encode(env.RATE_LIMIT_SECRET), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  return { address, subject: base64url(new Uint8Array(await crypto.subtle.sign('HMAC', key, encoder.encode(bucket)))) };
}

export async function limit(db, scope, subject, maximum, now) {
  const time = Math.floor(now / 1000);
  const window = Math.floor(time / HOUR);
  const row = await db.prepare(`INSERT INTO rate_limits (scope, subject, window, count) VALUES (?, ?, ?, 1)
    ON CONFLICT (scope, subject, window) DO UPDATE SET count = count + 1 WHERE count < ? RETURNING count`)
    .bind(scope, subject, window, maximum).first();
  if (!row) {
    throw new ApiError(429, 'rate_limited', 'Too many requests. Try again in the next quota window.', undefined,
      { 'Retry-After': String(HOUR - time % HOUR) });
  }
  if (row.count === 1) await db.prepare('DELETE FROM rate_limits WHERE window < ?').bind(window - 1).run();
}

export async function checkPosting(request, env, db, token, now, fetchUpstream) {
  const mode = env.POSTING_MODE || 'turnstile';
  if (mode === 'turnstile' && (!env.TURNSTILE_SECRET || values(env.TURNSTILE_HOSTNAMES).length === 0)) throw unavailable();
  const { address, subject } = await ipSubject(request, env);
  await limit(db, 'create', subject, mode === 'ip-quota' ? 4 : 8, now);
  if (mode !== 'turnstile') {
    if (token !== undefined) bad('Turnstile is disabled for this posting mode.');
    return;
  }
  if (typeof token !== 'string' || token.length < 1 || token.length > 2048) {
    throw new ApiError(403, 'challenge_required', 'A fresh Turnstile token is required.');
  }
  let result;
  try {
    const response = await fetchUpstream(siteverify, {
      method: 'POST',
      body: new URLSearchParams({ secret: env.TURNSTILE_SECRET, response: token, remoteip: address }),
      signal: AbortSignal.timeout(5000),
    });
    if (!response.ok) throw unavailable();
    result = await response.json();
  } catch {
    throw unavailable();
  }
  if (result?.success !== true || result.action !== ACCESS_ACTION || !values(env.TURNSTILE_HOSTNAMES).includes(result.hostname)) {
    throw new ApiError(403, 'challenge_failed', 'Turnstile verification failed.');
  }
}

function bytes(part) {
  if (!JWT_PART.test(part)) throw forbidden();
  return Uint8Array.from(atob(part.replaceAll('-', '+').replaceAll('_', '/')), (char) => char.charCodeAt(0));
}

function jsonPart(part) {
  return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes(part)));
}

export function maintainerAuth(fetchUpstream) {
  const cache = new Map();

  async function keys(issuer, kid, now) {
    const cached = cache.get(issuer);
    if (cached && cached.expires > now && (cached.keys.has(kid) || cached.retryAfter > now)) return cached.keys;
    try {
      const response = await fetchUpstream(`${issuer}/cdn-cgi/access/certs`, { signal: AbortSignal.timeout(5000) });
      if (!response.ok) throw unavailable();
      const body = await response.json();
      const result = new Map(body.keys.filter((key) => key.kty === 'RSA' && key.alg === 'RS256' &&
        typeof key.kid === 'string' && (!key.use || key.use === 'sig')).map((key) => [key.kid, key]));
      cache.set(issuer, { keys: result, expires: now + 300000, retryAfter: now + 30000 });
      return result;
    } catch {
      throw unavailable();
    }
  }

  return async function authenticate(request, env, now) {
    if (local(request, env) && TOKEN.test(env.REVIEW_LOCAL_SECRET || '')) {
      const token = bearer(request);
      if (token && constantEqual(token, env.REVIEW_LOCAL_SECRET)) return 'maintainer:local';
    }
    const jwt = request.headers.get('Cf-Access-Jwt-Assertion');
    if (!jwt || jwt.length > 12000) throw forbidden();
    const issuer = env.ACCESS_ISSUER;
    const allowed = values(env.ACCESS_MAINTAINERS).map((email) => email.toLowerCase());
    if (!TEAM.test(issuer || '') || !env.ACCESS_AUD || !allowed.length) throw unavailable();
    let header, claims, signature, input;
    try {
      const parts = jwt.split('.');
      if (parts.length !== 3) throw forbidden();
      header = jsonPart(parts[0]);
      claims = jsonPart(parts[1]);
      signature = bytes(parts[2]);
      input = encoder.encode(`${parts[0]}.${parts[1]}`);
    } catch {
      throw forbidden();
    }
    const seconds = Math.floor(now / 1000);
    if (header?.alg !== 'RS256' || typeof header.kid !== 'string' || claims?.iss !== issuer ||
        !Array.isArray(claims.aud) || !claims.aud.includes(env.ACCESS_AUD) ||
        !Number.isSafeInteger(claims.exp) || claims.exp <= seconds ||
        (claims.nbf !== undefined && (!Number.isSafeInteger(claims.nbf) || claims.nbf > seconds)) ||
        typeof claims.sub !== 'string' || !claims.sub || typeof claims.email !== 'string' ||
        !allowed.includes(claims.email.toLowerCase())) throw forbidden();
    const jwk = (await keys(issuer, header.kid, now)).get(header.kid);
    if (!jwk) throw forbidden();
    try {
      const key = await crypto.subtle.importKey('jwk', jwk, { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' }, false, ['verify']);
      if (!await crypto.subtle.verify('RSASSA-PKCS1-v1_5', key, signature, input)) throw forbidden();
    } catch {
      throw forbidden();
    }
    return `maintainer:${await sha256(`${issuer}:${claims.sub}`)}`;
  };
}
