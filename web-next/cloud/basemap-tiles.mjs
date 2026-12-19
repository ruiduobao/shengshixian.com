// CTAmap same-origin basemap tile adapter.
//
// Public route (same-origin only, no credentials sent by the browser):
//   GET|HEAD /api/basemap/geovis/{z}/{x}/{y}
//   GET|HEAD /api/basemap/jilin/{z}/{x}/{y}
//
// Read-only Pages Secrets (configured only by the authorized cloud workstation):
//   BASEMAP_GEOVIS_TOKEN
//   BASEMAP_JILIN_MK
//   BASEMAP_JILIN_TK
//
// Security contract:
//   * Only GET/HEAD and the two allowlisted provider names are accepted.
//   * z/x/y are strict canonical non-negative integers with x,y < 2**z.
//   * Client query strings and request headers (cookies/auth/referer) are never
//     forwarded. Upstream hosts, paths and query parameter names are fixed.
//   * The Jilin source expects TMS {-y}; for standard XYZ input this is
//     2**z - 1 - y (Leaflet TileLayer: _globalTileRange.max.y - coords.y).
//     The public route coordinates themselves are never rewritten.
//   * Redirects, non-200 responses, non-raster content types, empty/oversized
//     bodies and secret-less configurations fail closed without exposing the
//     upstream URL or credentials.
//   * Caching is opt-in from the upstream response's own Cache-Control:
//     explicit public + bounded max-age is mirrored (capped at 3600s), and
//     stale-while-revalidate is forwarded only if the upstream explicitly
//     grants it (also capped at 3600s). Anything else, including a missing
//     header, is fail-safe no-store. Every error is no-store, including CDN
//     caches.

export const BASEMAP_MAX_ZOOM = 22;
export const BASEMAP_MAX_TILE_BYTES = 4 * 1024 * 1024;
export const BASEMAP_MAX_CACHE_SECONDS = 3600;

const MAX_SECRET_LENGTH = 1024;
const COORDINATE_RE = /^(?:0|[1-9][0-9]{0,6})$/;
const BASEMAP_PREFIX = '/api/basemap/';

const IMAGE_KINDS = new Map([
  ['image/webp', 'webp'],
  ['image/png', 'png'],
  ['image/jpeg', 'jpeg'],
  ['image/jpg', 'jpeg'],
]);

function readSecret(value) {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  if (!trimmed || trimmed.length > MAX_SECRET_LENGTH) return null;
  if (/[\x00-\x1f\x7f]/.test(trimmed)) return null;
  return trimmed;
}

function assertAllowlistedUpstream(url, host, pathname) {
  if (url.protocol !== 'https:' || url.hostname !== host || url.port !== ''
    || url.username !== '' || url.password !== ''
    || url.origin !== `https://${host}` || url.pathname !== pathname) {
    throw new Error('upstream rejected');
  }
}

function geovisSecrets(env) {
  const token = readSecret(env?.BASEMAP_GEOVIS_TOKEN);
  return token ? { token } : null;
}

function geovisUrl({ z, x, y }, secrets) {
  const pathname = `/base/v1/img/${z}/${x}/${y}`;
  const url = new URL(`https://tiles1.geovisearth.com${pathname}`);
  url.searchParams.set('format', 'webp');
  url.searchParams.set('tmsIds', 'w');
  url.searchParams.set('token', secrets.token);
  assertAllowlistedUpstream(url, 'tiles1.geovisearth.com', pathname);
  return url;
}

function jilinSecrets(env) {
  const mk = readSecret(env?.BASEMAP_JILIN_MK);
  const tk = readSecret(env?.BASEMAP_JILIN_TK);
  return mk && tk ? { mk, tk } : null;
}

function jilinUrl({ z, x, y }, secrets) {
  const upstreamY = 2 ** z - 1 - y;
  const pathname = `/getMap/${z}/${x}/${upstreamY}`;
  const url = new URL(`https://api.jl1mall.com${pathname}`);
  url.searchParams.set('mk', secrets.mk);
  url.searchParams.set('tk', secrets.tk);
  assertAllowlistedUpstream(url, 'api.jl1mall.com', pathname);
  return url;
}

const PROVIDERS = new Map([
  ['geovis', { readSecrets: geovisSecrets, buildUrl: geovisUrl }],
  ['jilin', { readSecrets: jilinSecrets, buildUrl: jilinUrl }],
]);

function parseCoordinates(zRaw, xRaw, yRaw) {
  if (!COORDINATE_RE.test(zRaw) || !COORDINATE_RE.test(xRaw) || !COORDINATE_RE.test(yRaw)) {
    return null;
  }
  const z = Number(zRaw);
  const x = Number(xRaw);
  const y = Number(yRaw);
  if (!Number.isSafeInteger(z) || !Number.isSafeInteger(x) || !Number.isSafeInteger(y)) {
    return null;
  }
  if (z < 0 || z > BASEMAP_MAX_ZOOM) return null;
  const size = 2 ** z;
  if (x < 0 || x >= size || y < 0 || y >= size) return null;
  return { z, x, y };
}

function parseBasemapPath(pathname) {
  if (!pathname.startsWith(BASEMAP_PREFIX)) return { error: 404 };
  const parts = pathname.slice(BASEMAP_PREFIX.length).split('/');
  if (parts.length !== 4) return { error: 404 };
  const [providerName, zRaw, xRaw, yRaw] = parts;
  const provider = PROVIDERS.get(providerName);
  if (!provider) return { error: 404 };
  const coords = parseCoordinates(zRaw, xRaw, yRaw);
  if (!coords) return { error: 400 };
  return { provider, coords };
}

function errorResponse(status, message, method, extra = {}) {
  const headers = new Headers(extra);
  headers.set('Content-Type', 'application/json; charset=utf-8');
  headers.set('Cache-Control', 'no-store');
  headers.set('CDN-Cache-Control', 'no-store');
  headers.set('Cloudflare-CDN-Cache-Control', 'no-store');
  headers.set('X-Content-Type-Options', 'nosniff');
  return new Response(method === 'HEAD' ? null : JSON.stringify({ error: message }), { status, headers });
}

function positiveSeconds(value) {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  if (!/^[0-9]{1,9}$/.test(trimmed)) return null;
  const seconds = Number(trimmed);
  if (!Number.isSafeInteger(seconds) || seconds <= 0) return null;
  return seconds;
}

function cacheControlFromUpstream(response) {
  const raw = response.headers?.get?.('cache-control');
  if (typeof raw !== 'string' || !raw.trim()) return 'no-store';
  const directives = new Map();
  for (const part of raw.split(',')) {
    const token = part.trim().toLowerCase();
    if (!token) continue;
    const eq = token.indexOf('=');
    if (eq === -1) {
      directives.set(token, true);
      continue;
    }
    const name = token.slice(0, eq).trim();
    let value = token.slice(eq + 1).trim();
    if (value.startsWith('"') && value.endsWith('"') && value.length >= 2) {
      value = value.slice(1, -1);
    }
    directives.set(name, value);
  }
  if (directives.has('no-store') || directives.has('private') || directives.has('no-cache')) {
    return 'no-store';
  }
  if (!directives.has('public')) return 'no-store';
  const maxAge = positiveSeconds(directives.get('max-age'));
  if (!maxAge) return 'no-store';
  let effectiveMaxAge = maxAge;
  if (directives.has('s-maxage')) {
    const sMaxAge = positiveSeconds(directives.get('s-maxage'));
    if (!sMaxAge) return 'no-store';
    effectiveMaxAge = Math.min(effectiveMaxAge, sMaxAge);
  }
  effectiveMaxAge = Math.min(effectiveMaxAge, BASEMAP_MAX_CACHE_SECONDS);
  let result = `public, max-age=${effectiveMaxAge}`;
  if (directives.has('stale-while-revalidate')) {
    const stale = positiveSeconds(directives.get('stale-while-revalidate'));
    if (stale) {
      result += `, stale-while-revalidate=${Math.min(stale, BASEMAP_MAX_CACHE_SECONDS)}`;
    }
  }
  return result;
}

async function cancelResponseBody(response) {
  try {
    if (response?.body && typeof response.body.cancel === 'function') {
      await response.body.cancel();
    }
  } catch {
    // Ignore cleanup failures; the response is already being rejected.
  }
}

function safeRetryAfter(value) {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  if (/^[0-9]{1,6}$/.test(trimmed)) return trimmed;
  if (trimmed.length <= 64
    && /^[A-Za-z]{3}, [0-9]{2} [A-Za-z]{3} [0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2} GMT$/.test(trimmed)
    && Number.isFinite(Date.parse(trimmed))) {
    return trimmed;
  }
  return null;
}

function mediaKind(contentType) {
  if (typeof contentType !== 'string') return null;
  const base = contentType.split(';', 1)[0].trim().toLowerCase();
  return IMAGE_KINDS.get(base) || null;
}

function hasImageSignature(kind, bytes) {
  if (kind === 'webp') {
    return bytes.length >= 12
      && bytes[0] === 0x52 && bytes[1] === 0x49 && bytes[2] === 0x46 && bytes[3] === 0x46
      && bytes[8] === 0x57 && bytes[9] === 0x45 && bytes[10] === 0x42 && bytes[11] === 0x50;
  }
  if (kind === 'png') {
    return bytes.length >= 8
      && bytes[0] === 0x89 && bytes[1] === 0x50 && bytes[2] === 0x4e && bytes[3] === 0x47
      && bytes[4] === 0x0d && bytes[5] === 0x0a && bytes[6] === 0x1a && bytes[7] === 0x0a;
  }
  if (kind === 'jpeg') {
    return bytes.length >= 3 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff;
  }
  return false;
}

async function readBoundedTile(response) {
  const declared = response.headers?.get?.('content-length');
  if (declared && /^[0-9]+$/.test(declared.trim())
    && Number(declared) > BASEMAP_MAX_TILE_BYTES) {
    await cancelResponseBody(response);
    return null;
  }
  const body = response.body;
  if (!body || typeof body.getReader !== 'function') return null;
  const reader = body.getReader();
  const chunks = [];
  let total = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!value || value.byteLength === 0) continue;
      total += value.byteLength;
      if (total > BASEMAP_MAX_TILE_BYTES) {
        try { await reader.cancel(); } catch { /* ignore */ }
        return null;
      }
      chunks.push(value);
    }
  } catch {
    try { await reader.cancel(); } catch { /* ignore */ }
    return null;
  }
  if (total === 0) return new Uint8Array(0);
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return bytes;
}

export async function handleBasemap(request, env = {}) {
  const method = (request?.method || 'GET').toUpperCase();
  let url;
  try {
    url = new URL(request.url);
  } catch {
    return errorResponse(400, '请求无效', method);
  }
  const route = parseBasemapPath(url.pathname);
  if (route.error === 404) return errorResponse(404, '接口不存在', method);
  if (route.error === 400) return errorResponse(400, '瓦片坐标无效', method);
  if (method !== 'GET' && method !== 'HEAD') {
    return errorResponse(405, '仅支持 GET、HEAD 请求', method, { Allow: 'GET, HEAD' });
  }

  let secrets;
  try {
    secrets = route.provider.readSecrets(env);
  } catch {
    secrets = null;
  }
  if (!secrets) return errorResponse(503, '底图服务暂不可用', method);

  let upstreamUrl;
  try {
    upstreamUrl = route.provider.buildUrl(route.coords, secrets);
  } catch {
    return errorResponse(503, '底图服务暂不可用', method);
  }

  let upstream;
  try {
    upstream = await fetch(upstreamUrl.toString(), {
      method: 'GET',
      redirect: 'manual',
      credentials: 'omit',
    });
  } catch {
    return errorResponse(502, '底图暂不可用', method);
  }

  if (!upstream || upstream.status !== 200) {
    const status = Number.isInteger(upstream?.status) ? upstream.status : 0;
    const extra = {};
    const retryAfter = safeRetryAfter(upstream?.headers?.get?.('retry-after'));
    if (retryAfter && status >= 400 && status <= 599) extra['Retry-After'] = retryAfter;
    await cancelResponseBody(upstream);
    if (status >= 400 && status <= 599) {
      return errorResponse(status, '底图暂不可用', method, extra);
    }
    return errorResponse(502, '底图暂不可用', method);
  }

  const kind = mediaKind(upstream.headers.get('content-type'));
  if (!kind) {
    await cancelResponseBody(upstream);
    return errorResponse(502, '底图暂不可用', method);
  }

  let bytes;
  try {
    bytes = await readBoundedTile(upstream);
  } catch {
    await cancelResponseBody(upstream);
    bytes = null;
  }
  if (!bytes || bytes.byteLength === 0 || !hasImageSignature(kind, bytes)) {
    await cancelResponseBody(upstream);
    return errorResponse(502, '底图暂不可用', method);
  }

  const cacheControl = cacheControlFromUpstream(upstream);
  const headers = new Headers({
    'Content-Type': `image/${kind}`,
    'Content-Length': String(bytes.byteLength),
    'Cache-Control': cacheControl,
    'X-Content-Type-Options': 'nosniff',
  });
  if (cacheControl === 'no-store') {
    headers.set('CDN-Cache-Control', 'no-store');
    headers.set('Cloudflare-CDN-Cache-Control', 'no-store');
  }
  return new Response(method === 'HEAD' ? null : bytes, { status: 200, headers });
}
