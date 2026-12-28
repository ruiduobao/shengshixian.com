// CTAmap Cloudflare Pages Advanced Mode worker.
// Public data objects live in the R2 binding env.DATA and are produced by
// cloud/build_public.py (manifest.json + packages/YYYY/...). Download files are
// served exclusively from the explicit native-annual/ tree; legacy simplified
// downloads/ and annual-formats/ objects are never read or exposed.
// Account/session and proposal handlers are loaded dynamically so the worker
// can be bundled by esbuild while keeping those modules independently owned.
import legacyRouteMap from '../compat/legacy-route-map.json' with { type: 'json' };
import { sanitizePublicMessage } from './public-errors.mjs';

const FIRST_YEAR = 1949;
const LAST_YEAR = 2026;
const LEVELS = ['province', 'prefecture', 'county'];
const YEAR_RE = /^[0-9]{4}$/;
const PROVINCE_RE = /^[0-9]{6}$/;
const SAFE_NAME_RE = /^[A-Za-z0-9._-]{1,64}$/;
const MAX_SEARCH_TERM = 64;
const MAX_SEARCH_RESULTS = 50;

const NEW_PAGES = new Set(['atlas', 'download', 'edit', 'guide', 'review', 'admin', 'compare', 'changes', 'clues', 'ai']);
const PRODUCTION_CANONICAL_ORIGIN = 'https://shengshixian.com';
const PRODUCTION_WWW_ORIGIN = 'https://www.shengshixian.com';
const PRIVATE_NEW_PAGES = new Set(['edit', 'review', 'admin', 'clues']);
const ROOT_FILES = new Set([
  '/favicon.svg', '/favicon.ico', '/favicon.png', '/apple-touch-icon.png',
  '/robots.txt', '/sitemap.xml', '/manifest.webmanifest', '/site.webmanifest',
  '/sitemap-years.xml', '/sitemap-pages.xml', '/sitemap-data.xml', '/llms.txt',
  '/data-license.txt', '/data-release.json',
]);
const DENIED_FIRST_SEGMENTS = new Set([
  'server', 'dist', 'legacy', 'node_modules', 'src', 'tools',
  'runtime', 'cloud', 'compat', 'logs', 'qa',
]);
const STATIC_PREFIXES = [
  '/assets/', '/home/', '/years/', '/img/', '/crowd/', '/markmap/', '/pages/', '/en/',
  '/blog/', '/relations/', '/overview/', '/home/map/',
];
// Discovery documents served from env.ASSETS with a short public cache. Exact
// matches only where noted; schema documents are pattern-validated.
const API_DOC_PATHS = new Set([
  '/api', '/api/index.json', '/api/openapi.json', '/api/schemas/v1/index.json',
]);
const API_SCHEMA_RE = /^\/api\/schemas\/v1\/[A-Za-z0-9._-]{1,80}\.schema\.json$/;
// Machine-discovery links always advertised by GET /api, so a hand-authored
// index that omits them is still self-describing. The authored production
// document already carries these fields, making this a no-op there.
const API_DISCOVERY_LINKS = Object.freeze({
  openapi: '/api/openapi.json',
  schemaIndex: '/api/schemas/v1/index.json',
});
const STATIC_IMMUTABLE_PREFIXES = ['/assets/', '/img/years/'];
// Generated public data trees: per-year files are regenerated in place, so they
// get a long (not immutable) life with stale-while-revalidate rather than a
// year-long immutable promise that a data refresh would violate.
const STATIC_GENERATED_PREFIXES = ['/overview/', '/home/map/'];
const STATIC_GENERATED_CACHE = 'public, max-age=86400, stale-while-revalidate=604800';
const CHANGES_DIFF_RE = /^\/changes\/diffs\/(\d{4})\.json$/;
const CHANGES_DIFF_FIRST_YEAR = 1950;
const CHANGES_DIFF_LAST_YEAR = 2026;
const RELATIONS_SHARD_RE = /^\/relations\/by-year\/(\d{4})\/(\d{6})\.json$/;

const JSON_HEADERS = {
  'Content-Type': 'application/json; charset=utf-8',
  'Cache-Control': 'no-store',
  'X-Content-Type-Options': 'nosniff',
};

// ---- Anonymous public-read policy (CORS + shared caching) ------------------
// Only the explicit anonymous, read-only routes below ever receive a wildcard
// CORS header or a shared cache lifetime. Every private/authenticated route
// keeps JSON_HEADERS (no-store) and goes through hardenPrivateResponse, which
// strips ACAO. Credentialed requests to a public route keep the no-store
// private treatment: a response that depends on an identity is never written
// into a shared cache and never claims a wildcard origin.
const NO_STORE_HEADERS = Object.freeze({
  'Cache-Control': 'no-store',
  'CDN-Cache-Control': 'no-store',
  'Cloudflare-CDN-Cache-Control': 'no-store',
});

// Public JSON routes that may be shared-cached. `ttl` is the browser/shared
// lifetime; revisions accepted through D1 review overlays therefore surface
// within one minute, while stale-while-revalidate keeps bots fast.
const PUBLIC_READ_SHORT_TTL = 'public, max-age=60, stale-while-revalidate=300';
// Feature collections stay shorter (single-province reads only when buffered
// and small); large/streamed bodies keep no-store.
const PUBLIC_READ_FEATURE_TTL = 'public, max-age=30, stale-while-revalidate=120';
const PUBLIC_READ_DOCS_TTL = 'public, max-age=300';
const PUBLIC_INTAKE_TTL = 'public, max-age=15, stale-while-revalidate=45';
// Buffered ETag ceiling. Bodies larger than this are never read into memory
// just to hash them (that would burn the Workers CPU budget).
const PUBLIC_ETAG_MAX_BYTES = 512 * 1024;
// Feature collections may be shared-cached only when buffered under this cap;
// large/streamed nationwide reads stay no-store (see applyPublicReadPolicy).
const PUBLIC_FEATURE_ETAG_MAX_BYTES = 2 * 1024 * 1024;
const PUBLIC_CORS_EXPOSE = [
  'ETag', 'X-CTAmap-Root-Version', 'X-CTAmap-Data-Scope', 'X-CTAmap-Full-Coverage',
  'X-CTAmap-Partial-Coverage', 'X-CTAmap-Nationwide-For-Year', 'X-CTAmap-Precision',
  'X-CTAmap-Version', 'X-CTAmap-Year', 'X-CTAmap-Available-Years', 'X-CTAmap-Release-Scope',
  'X-CTAmap-Immutable-Revision', 'Content-Length', 'Content-Range', 'Content-Disposition',
  // /api/v1/regions paging: cross-origin CSV/agent readers must see the page
  // window and next-page cursor, otherwise they cannot follow pagination.
  'X-CTAmap-Page-Complete', 'X-CTAmap-Page-Limit', 'X-CTAmap-Page-Matched',
  'X-CTAmap-Page-Returned', 'X-CTAmap-Next-Cursor', 'X-CTAmap-Regions-Schema', 'Link',
  // /api/v1/events version markers.
  'X-CTAmap-Event-Mode', 'X-CTAmap-Event-Index-Version',
].join(', ');

const PUBLIC_CORS_HEADERS = Object.freeze({
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Expose-Headers': PUBLIC_CORS_EXPOSE,
  Vary: 'Origin',
});

function publicCorsHeaders(methods = 'GET, HEAD, OPTIONS', headers = 'If-None-Match, If-Modified-Since, Range, If-Range, Content-Type, Idempotency-Key') {
  return {
    ...PUBLIC_CORS_HEADERS,
    'Access-Control-Allow-Methods': methods,
    'Access-Control-Allow-Headers': headers,
    'Access-Control-Max-Age': '86400',
  };
}

// Path-only CORS predicate used for preflight, matching every documented
// anonymous public route. Contributions writes are also preflightable because
// agents submit JSON cross-origin; that path is still pending-only and
// unauthenticated, so a preflight leaks nothing.
function isPublicCorsPath(path) {
  if (!path || !path.startsWith('/api')) return false;
  if (path === '/api' || path === '/api/index.json' || path === '/api/openapi.json'
    || path === '/api/schemas/v1/index.json') return true;
  if (API_SCHEMA_RE.test(path)) return true;
  if (path === '/api/years' || path === '/api/catalog' || path === '/api/files'
    || path === '/api/download' || path === '/api/topology'
    || path === '/api/native-features-meta' || path === '/api/native-features'
    || path === '/api/features' || path === '/api/search' || path === '/api/map-catalog'
    || path === '/api/clues/public') return true;
  if (path === '/api/reviews') return true;
  if (path === '/api/v1/regions' || path === '/api/v1/events') return true;
  if (path === '/api/v1/contributions') return true;
  if (/^\/api\/v1\/contributions\/[A-Za-z0-9_-]{1,64}$/.test(path)) return true;
  return false;
}

// Anonymous public reads whose handler only accepts GET. HEAD is answered as
// GET with the body dropped (same status/ETag/Cache-Control/CORS), so HEAD-only
// link checkers do not read a healthy public endpoint as 405. Routes that
// already implement HEAD (/api/files, /api/download, /api/map-catalog, the
// discovery docs) are intentionally absent: they stay on their native path and
// never stream a body for HEAD.
const PUBLIC_HEAD_AS_GET_PATHS = Object.freeze(new Set([
  '/api/years', '/api/catalog', '/api/search', '/api/native-features',
  '/api/native-features-meta', '/api/features', '/api/clues/public',
  '/api/reviews', '/api/topology', '/api/v1/regions', '/api/v1/events',
]));

function isPublicHeadAsGetPath(path) {
  if (!path || !path.startsWith('/api')) return false;
  const route = normalizeRoutePath(path);
  if (PUBLIC_HEAD_AS_GET_PATHS.has(route)) return true;
  return route === '/api/v1/contributions'
    || /^\/api\/v1\/contributions\/[A-Za-z0-9_-]{1,64}$/.test(route);
}

// Anonymous cross-origin write/read routes need a preflight method set that
// matches their actual handler semantics; all other public paths are read-only.
function publicCorsMethods(path) {
  if (path === '/api/v1/contributions') return 'GET, HEAD, POST, OPTIONS';
  return 'GET, HEAD, OPTIONS';
}

function publicCorsAllowHeaders(path) {
  if (path === '/api/v1/contributions') return 'Content-Type, Idempotency-Key';
  return 'If-None-Match, If-Modified-Since, Range, If-Range, Content-Type, Idempotency-Key';
}

// Which paths are anonymous public reads. Only these get CORS/caching.
function publicReadPolicy(path, params, method) {
  switch (path) {
    case '/api':
    case '/api/index.json':
    case '/api/openapi.json':
    case '/api/schemas/v1/index.json':
      return { ttl: PUBLIC_READ_DOCS_TTL, etag: true };
    case '/api/years':
    case '/api/catalog':
    case '/api/files':
    case '/api/native-features-meta':
    case '/api/clues/public':
    case '/api/map-catalog':
    case '/api/search':
    case '/api/v1/regions':
    case '/api/v1/events':
      return { ttl: PUBLIC_READ_SHORT_TTL, etag: true };
    case '/api/native-features':
    case '/api/features':
      // Only a buffered, small (Content-Length known) body may be shared;
      // streamed/big collections keep no-store (see below).
      return { ttl: PUBLIC_READ_FEATURE_TTL, etag: true, features: true };
    case '/api/reviews': {
      // The accepted list is the only anonymous reviews shape.
      let accepted = false;
      try {
        const values = params ? params.getAll('status') : [];
        accepted = values.length === 1 && values[0] === 'accepted';
        if (params) {
          for (const key of params.keys()) {
            if (key !== 'status' && key !== 'year' && key !== 'featureId' && key !== 'history' && key !== 'cursor') {
              accepted = false;
            }
          }
        }
      } catch { accepted = false; }
      return accepted && method === 'GET' ? { ttl: PUBLIC_READ_SHORT_TTL, etag: true } : null;
    }
    case '/api/v1/contributions':
      return method === 'GET'
        ? { ttl: PUBLIC_INTAKE_TTL, etag: true }
        : { ttl: null, etag: false, mutating: true, cors: method === 'POST' };
    case '/api/download':
    case '/api/topology':
      // Streamed/opaque public reads: bodies are large or binary, so they stay
      // no-store, but anonymous callers may still read them cross-origin.
      // A credentialed request keeps the private no-store/no-CORS treatment.
      return method === 'GET' || method === 'HEAD'
        ? { ttl: null, etag: false, cors: true }
        : null;
    default:
      if (path.startsWith('/api/schemas/v1/')) {
        return /^\/api\/schemas\/v1\/[A-Za-z0-9._-]{1,80}\.schema\.json$/.test(path)
          ? { ttl: PUBLIC_READ_DOCS_TTL, etag: true }
          : null;
      }
      if (/^\/api\/v1\/contributions\/[A-Za-z0-9_-]{1,64}$/.test(path)) {
        return method === 'GET' ? { ttl: PUBLIC_INTAKE_TTL, etag: true } : null;
      }
      return null;
  }
}

function requestIsAnonymous(request) {
  const headers = request && request.headers;
  if (!headers || typeof headers.get !== 'function') return true;
  for (const name of ['authorization', 'cookie', 'cf-access-jwt-assertion', 'proxy-authorization']) {
    const value = headers.get(name);
    if (typeof value === 'string' && value.trim() !== '') return false;
  }
  return true;
}

// Cheap GET/HEAD public responses may carry a strong ETag derived from the
// body digest. Bodies are only buffered when their Content-Length is known and
// below the ceiling, or when the route is one of the always-small ones.
function alwaysSmallPublicRoute(path) {
  return path === '/api/years' || path === '/api/search' || path === '/api/clues/public'
    || path === '/api/native-features-meta' || path === '/api/map-catalog'
    || path === '/api/v1/regions' || path === '/api/v1/events'
    || path === '/api' || path === '/api/openapi.json'
    || path === '/api/schemas/v1/index.json' || path.startsWith('/api/schemas/v1/')
    || path.startsWith('/api/v1/contributions');
}

async function bufferCappedText(response, maxBytes) {
  const clone = response.clone();
  const body = clone.body;
  if (!body || typeof body.getReader !== 'function') {
    // Fall back to text() only for tiny already-buffered bodies.
    if (typeof clone.text !== 'function') return null;
    try {
      const text = await clone.text();
      return new TextEncoder().encode(text).byteLength <= maxBytes ? text : null;
    } catch { return null; }
  }
  const reader = body.getReader();
  const chunks = [];
  let total = 0;
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      if (!(value instanceof Uint8Array)) { await reader.cancel().catch(() => {}); return null; }
      total += value.byteLength;
      if (total > maxBytes) { await reader.cancel().catch(() => {}); return null; }
      chunks.push(value);
    }
  } catch {
    await reader.cancel().catch(() => {});
    return null;
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch { return null; }
}

function ifNoneMatchMatches(request, etag) {
  const raw = request.headers.get('if-none-match');
  if (typeof raw !== 'string' || raw.trim() === '') return false;
  const weak = `W/${etag}`;
  return raw.split(',').map((part) => part.trim())
    .some((part) => part === '*' || part === etag || part === weak);
}

async function bodySha256Hex(text) {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle || typeof subtle.digest !== 'function') return null;
  try {
    const digest = await subtle.digest('SHA-256', new TextEncoder().encode(text));
    const view = new Uint8Array(digest);
    let out = '';
    for (let i = 0; i < view.length; i += 1) out += view[i].toString(16).padStart(2, '0');
    return out;
  } catch { return null; }
}

// Applies the anonymous public-read policy to a finished response. Non-public
// paths and credentialed requests are returned untouched (no CORS, no shared
// caching), which preserves the existing private no-store contract exactly.
async function applyPublicReadPolicy(request, path, params, method, response) {
  const policy = publicReadPolicy(path, params, method);
  if (!policy) return response;
  if (!(response instanceof Response)) return response;
  const anonymous = requestIsAnonymous(request);
  const headers = new Headers(response.headers);
  headers.set('Vary', 'Origin');
  if (!anonymous) {
    // Credentialed: keep it private. Strip any wildcard CORS the handler may
    // have set and force no-store so identities never enter a shared cache.
    headers.delete('Access-Control-Allow-Origin');
    headers.delete('Access-Control-Allow-Credentials');
    if (!/\bno-store\b/i.test(headers.get('Cache-Control') || '')) {
      for (const [name, value] of Object.entries(NO_STORE_HEADERS)) headers.set(name, value);
    }
    return new Response(response.status === 304 ? null : response.body, {
      status: response.status, statusText: response.statusText, headers,
    });
  }
  if (response.status === 304) {
    return new Response(null, { status: 304, statusText: response.statusText, headers });
  }
  if (response.status !== 200 || policy.ttl === null) {
    // Errors and unsupported methods stay uncacheable and expose no CORS
    // surface, except the anonymous POST write itself which needs ACAO so
    // cross-origin agents can read the created/replay response.
    if (policy.cors && response.status >= 200 && response.status < 300) {
      for (const [name, value] of Object.entries(PUBLIC_CORS_HEADERS)) headers.set(name, value);
    }
    for (const [name, value] of Object.entries(NO_STORE_HEADERS)) headers.set(name, value);
    return new Response(method === 'HEAD' ? null : response.body, {
      status: response.status, statusText: response.statusText, headers,
    });
  }
  for (const [name, value] of Object.entries(PUBLIC_CORS_HEADERS)) headers.set(name, value);
  // A handler-supplied strong ETag marks an immutable native revision or a
  // streamed body that must not be buffered (e.g. nationwide chunked reads).
  // It wins, and bodies without a declared Content-Length stay no-store.
  const existing = headers.get('ETag');
  if (existing && /^"[^"]+"$/.test(existing.trim())) {
    const strong = existing.trim();
    if (ifNoneMatchMatches(request, strong)) {
      return new Response(null, { status: 304, statusText: 'Not Modified', headers });
    }
    const declaredLengthForEtag = headers.get('Content-Length');
    if (declaredLengthForEtag === null && policy.features) {
      for (const [name, value] of Object.entries(NO_STORE_HEADERS)) headers.set(name, value);
    }
    return new Response(response.body, { status: 200, statusText: response.statusText, headers });
  }
  if (method === 'HEAD') {
    if (policy.ttl) headers.set('Cache-Control', policy.ttl);
    if (policy.ttl) headers.set('CDN-Cache-Control', policy.ttl);
    return new Response(null, { status: 200, statusText: response.statusText, headers });
  }
  // Feature collections are cached when their declared length is small; when
  // a handler omits Content-Length we buffer up to the cap (never a streamed
  // nationwide read, which is always declared or tagged with an ETag).
  let cacheable = policy.ttl !== null;
  const featureCap = PUBLIC_FEATURE_ETAG_MAX_BYTES;
  if (policy.features) {
    const cl = headers.get('Content-Length');
    const declared = typeof cl === 'string' && /^[0-9]+$/.test(cl.trim()) ? Number(cl.trim()) : null;
    cacheable = declared === null || declared <= featureCap;
  }
  if (!cacheable) {
    for (const [name, value] of Object.entries(NO_STORE_HEADERS)) headers.set(name, value);
    return new Response(response.body, { status: 200, statusText: response.statusText, headers });
  }
  headers.set('Cache-Control', policy.ttl);
  headers.set('CDN-Cache-Control', policy.ttl);
  headers.set('Cloudflare-CDN-Cache-Control', policy.ttl);
  if (!policy.etag) {
    return new Response(response.body, { status: 200, statusText: response.statusText, headers });
  }
  const declared = headers.get('Content-Length');
  const declaredLength = typeof declared === 'string' && /^[0-9]+$/.test(declared.trim())
    ? Number(declared.trim()) : null;
  const cap = policy.features ? featureCap : PUBLIC_ETAG_MAX_BYTES;
  if (declaredLength !== null && declaredLength > cap) {
    for (const [name, value] of Object.entries(NO_STORE_HEADERS)) headers.set(name, value);
    return new Response(response.body, { status: 200, statusText: response.statusText, headers });
  }
  if (declaredLength === null && !alwaysSmallPublicRoute(path)) {
    // Buffer only up to the strict ETag ceiling; larger bodies stay no-store
    // and are never advertised as shared-cacheable.
    const strictCap = Math.min(cap, PUBLIC_ETAG_MAX_BYTES);
    const text = await bufferCappedText(response, strictCap);
    if (text === null) {
      for (const [name, value] of Object.entries(NO_STORE_HEADERS)) headers.set(name, value);
      return new Response(response.body, { status: 200, statusText: response.statusText, headers });
    }
    const digest = await bodySha256Hex(text);
    if (!digest) {
      for (const [name, value] of Object.entries(NO_STORE_HEADERS)) headers.set(name, value);
      return new Response(text, { status: 200, statusText: response.statusText, headers });
    }
    const etag = `"${digest}"`;
    headers.set('ETag', etag);
    headers.set('Content-Length', String(new TextEncoder().encode(text).byteLength));
    if (ifNoneMatchMatches(request, etag)) {
      return new Response(null, { status: 304, statusText: 'Not Modified', headers });
    }
    return new Response(text, { status: 200, statusText: response.statusText, headers });
  }
  const text = await bufferCappedText(response, cap);
  if (text === null) {
    // Larger than the buffering ceiling: never advertise a shared cache.
    for (const [name, value] of Object.entries(NO_STORE_HEADERS)) headers.set(name, value);
    return new Response(response.body, { status: 200, statusText: response.statusText, headers });
  }
  const digest = await bodySha256Hex(text);
  if (!digest) {
    for (const [name, value] of Object.entries(NO_STORE_HEADERS)) headers.set(name, value);
    return new Response(text, { status: 200, statusText: response.statusText, headers });
  }
  const etag = `"${digest}"`;
  headers.set('ETag', etag);
  headers.set('Content-Length', String(new TextEncoder().encode(text).byteLength));
  if (ifNoneMatchMatches(request, etag)) {
    return new Response(null, { status: 304, statusText: 'Not Modified', headers });
  }
  return new Response(text, { status: 200, statusText: response.statusText, headers });
}

class DataError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

function jsonResponse(data, status = 200, extra = {}) {
  return new Response(JSON.stringify(data), { status, headers: { ...JSON_HEADERS, ...extra } });
}

function jsonTextResponse(text, status = 200, extra = {}) {
  return new Response(text, { status, headers: { ...JSON_HEADERS, ...extra } });
}

function errorJson(status, message, extra = {}) {
  return jsonResponse({ error: sanitizePublicMessage(message, '服务暂不可用') }, status, extra);
}

function notFound(path) {
  if (path === '/api' || path.startsWith('/api/')) return errorJson(404, '接口不存在');
  const html = '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex,nofollow"><title>404 · CTAmap</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;background:#faf9f5;color:#142f40;font:16px/1.7 "Noto Sans SC","Microsoft YaHei",sans-serif}main{width:min(560px,100%);padding:32px;border:1px solid #e3ded2;border-radius:12px;background:#fff}h1{margin:0 0 8px;font-size:1.6rem}p{margin:0 0 14px;color:#3c5766}a{color:#05635e}</style></head><body><main><p>页面不存在</p><h1>404 · 未找到该页面</h1><p>该地址可能已变更或输入有误。</p><p><a href="/">返回首页</a></p></main></body></html>';
  return new Response(html, {
    status: 404,
    headers: {
      'Content-Type': 'text/html; charset=utf-8',
      'Cache-Control': 'no-store',
      'X-Content-Type-Options': 'nosniff',
      'X-Robots-Tag': 'noindex, nofollow',
    },
  });
}

function redirectResponse(status, target, search = '') {
  const location = encodeURI(target) + (search || '');
  return new Response(null, { status, headers: { Location: location, 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff' } });
}

const ALIASES = new Map();
for (const alias of Array.isArray(legacyRouteMap?.aliases) ? legacyRouteMap.aliases : []) {
  if (!alias || typeof alias.from !== 'string' || typeof alias.to !== 'string') continue;
  if (!alias.to.startsWith('/') || alias.to.startsWith('//')) continue;
  if (![301, 302, 307, 308].includes(alias.status)) continue;
  ALIASES.set(alias.from, { to: alias.to, status: alias.status });
}

function decodeRequestPath(url) {
  let decoded;
  try {
    decoded = decodeURIComponent(url.pathname);
  } catch {
    throw new DataError(400, '路径编码无效');
  }
  if (decoded.length > 4096) throw new DataError(414, '路径过长');
  if (!decoded.startsWith('/') || decoded.includes('\0') || decoded.includes('\\')
    || /[\x00-\x1f\x7f]/.test(decoded)) {
    throw new DataError(400, '路径无效');
  }
  for (const segment of decoded.split('/')) {
    if (!segment) continue;
    if (segment === '.' || segment === '..') throw new DataError(403, '拒绝路径穿越');
    if (segment.startsWith('.')) throw new DataError(404, '页面不存在');
    if (/^[A-Za-z]:/.test(segment)) throw new DataError(403, '拒绝路径穿越');
  }
  return decoded;
}

function normalizeRoutePath(path) {
  if (path === '/') return path;
  const stripped = path.replace(/\/+$/, '');
  return stripped || '/';
}

function oneParam(params, name) {
  const values = params.getAll(name);
  return values.length === 1 ? values[0] : null;
}

function parseYearParam(params) {
  const raw = oneParam(params, 'year');
  if (raw === null || !YEAR_RE.test(raw)) return null;
  const year = Number(raw);
  return year >= FIRST_YEAR && year <= LAST_YEAR ? year : null;
}

// ---- R2 public objects ----------------------------------------------------

async function readR2Text(env, key, unavailableMessage) {
  const bucket = env?.DATA;
  if (!bucket || typeof bucket.get !== 'function') throw new DataError(503, unavailableMessage);
  let object;
  try {
    object = await bucket.get(key);
  } catch {
    throw new DataError(503, unavailableMessage);
  }
  if (object === null || object === undefined) return null;
  try {
    if (typeof object.text === 'function') {
      const text = await object.text();
      if (typeof text !== 'string') throw new Error('text');
      return text;
    }
    if (typeof object.arrayBuffer === 'function') {
      return new TextDecoder('utf-8', { fatal: true }).decode(new Uint8Array(await object.arrayBuffer()));
    }
    throw new Error('unreadable');
  } catch {
    throw new DataError(503, unavailableMessage);
  }
}

function parseJsonText(text, unavailableMessage) {
  try {
    return JSON.parse(text);
  } catch {
    throw new DataError(503, unavailableMessage);
  }
}

function nativePhaseEnabled(env) {
  const rawSha = typeof env?.NATIVE_FEATURES_PHASE_ROOT_SHA256 === 'string'
    ? env.NATIVE_FEATURES_PHASE_ROOT_SHA256.trim() : '';
  const rawKey = typeof env?.NATIVE_FEATURES_PHASE_ROOT_KEY === 'string'
    ? env.NATIVE_FEATURES_PHASE_ROOT_KEY.trim() : '';
  return rawSha !== '' || rawKey !== '';
}

async function nativePhaseYears(env) {
  if (!nativePhaseEnabled(env)) return null;
  const mod = await import('./native-features.mjs');
  if (!mod || typeof mod.loadNativeRootContract !== 'function') {
    throw new DataError(503, '目录暂不可用');
  }
  let contract;
  try {
    contract = await mod.loadNativeRootContract(env);
  } catch (error) {
    throw new DataError(error?.status || 503, error?.message || '目录暂不可用');
  }
  const years = Array.isArray(contract?.coverage?.years)
    ? [...new Set(contract.coverage.years.map(Number).filter((year) =>
      Number.isInteger(year) && year >= FIRST_YEAR && year <= LAST_YEAR))].sort((a, b) => a - b)
    : [];
  if (!years.length) throw new DataError(503, '目录暂不可用');
  return years;
}

async function handleYears(env) {
  const phaseYears = await nativePhaseYears(env);
  if (phaseYears) return jsonResponse({ years: phaseYears });
  const text = await readR2Text(env, 'manifest.json', '目录暂不可用');
  if (text === null) throw new DataError(503, '目录暂不可用');
  const manifest = parseJsonText(text, '目录暂不可用');
  if (!manifest || typeof manifest !== 'object' || Array.isArray(manifest) || !Array.isArray(manifest.years)) {
    throw new DataError(503, '目录暂不可用');
  }
  const seen = new Set();
  for (const year of manifest.years) {
    if (!Number.isInteger(year) || year < FIRST_YEAR || year > LAST_YEAR) {
      throw new DataError(503, '目录暂不可用');
    }
    seen.add(year);
  }
  return jsonResponse({ years: [...seen].sort((a, b) => a - b) });
}

async function handleCatalog(env, params) {
  const year = parseYearParam(params);
  if (year === null) return errorJson(400, 'year 必须是 1949 至 2026 的四位年份');
  const phaseYears = await nativePhaseYears(env);
  if (phaseYears && !phaseYears.includes(year)) return errorJson(404, '未找到该年份的目录');
  const text = await readR2Text(env, `packages/${year}/catalog.json`, '目录暂不可用');
  if (text === null) return errorJson(404, '未找到该年份的目录');
  const catalog = parseJsonText(text, '目录暂不可用');
  if (!catalog || typeof catalog !== 'object' || Array.isArray(catalog)
    || !catalog.levels || typeof catalog.levels !== 'object' || Array.isArray(catalog.levels)) {
    throw new DataError(503, '目录暂不可用');
  }
  if (catalog.year !== undefined && catalog.year !== year) throw new DataError(503, '目录暂不可用');
  // Internal build metadata (for example an island overlay revision) is not
  // part of the public catalog contract.
  if (Object.prototype.hasOwnProperty.call(catalog, 'revision')) {
    delete catalog.revision;
    return jsonResponse(catalog);
  }
  return jsonTextResponse(text);
}

function compareBinary(a, b) {
  const left = typeof a === 'string' ? a : '';
  const right = typeof b === 'string' ? b : '';
  return left < right ? -1 : left > right ? 1 : 0;
}

const SEARCH_DEFAULT_YEAR = 1999;
const SEARCH_PUBLIC_FIELDS = Object.freeze([
  'featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind',
]);

// Apply only per-feature projected changes in memory; the verified base
// search.json object is never rewritten and unchanged rows keep their order.
function applySearchChanges(results, changes) {
  if (!Array.isArray(changes) || changes.length === 0) return results;
  const project = (fields) => {
    const row = {};
    for (const field of SEARCH_PUBLIC_FIELDS) {
      const value = fields[field];
      row[field] = value === undefined ? null : value;
    }
    return row;
  };
  const index = new Map();
  for (let i = 0; i < results.length; i += 1) {
    const item = results[i];
    if (item && typeof item === 'object' && !Array.isArray(item)
      && typeof item.featureId === 'string' && !index.has(item.featureId)) {
      index.set(item.featureId, i);
    }
  }
  let next = results;
  let copied = false;
  const removed = new Set();
  for (const change of changes) {
    if (!change || typeof change !== 'object' || typeof change.featureId !== 'string' || !change.featureId) continue;
    const id = change.featureId;
    const at = index.get(id);
    if (change.delete === true) {
      if (at !== undefined) removed.add(at);
      continue;
    }
    if (!change.fields || typeof change.fields !== 'object') continue;
    if (at === undefined) {
      // Reviewed name/code attributes are partial and cannot synthesize a row.
      const complete = SEARCH_PUBLIC_FIELDS.every((field) => Object.prototype.hasOwnProperty.call(change.fields, field));
      if (!complete) continue;
      if (!copied) { next = results.slice(); copied = true; }
      index.set(id, next.length);
      next.push(project(change.fields));
    } else {
      if (!copied) { next = results.slice(); copied = true; }
      const existing = next[at];
      const row = {};
      for (const field of SEARCH_PUBLIC_FIELDS) {
        row[field] = Object.prototype.hasOwnProperty.call(change.fields, field)
          ? change.fields[field] : (existing ? existing[field] : undefined);
      }
      next[at] = row;
    }
  }
  if (!copied) return results;
  if (removed.size === 0) return next;
  return next.filter((_item, idx) => !removed.has(idx));
}

async function handleSearch(env, params, requestUrl = null) {
  const yearValues = params.getAll('year');
  const yearOmitted = yearValues.length === 0;
  let year = parseYearParam(params);
  if (!yearOmitted && year === null) {
    return errorJson(400, 'year 必须是 1949 至 2026 的四位年份');
  }
  const qValues = params.getAll('q');
  if (qValues.length === 0) return errorJson(400, '请提供一个搜索关键词');
  if (qValues.length !== 1) return errorJson(400, '搜索关键词须为 1 至 64 个有效字符');
  const rawTerm = qValues[0];
  if (rawTerm.length > MAX_SEARCH_TERM || /[\x00-\x1f\x7f]/.test(rawTerm)) {
    return errorJson(400, '搜索关键词须为 1 至 64 个有效字符');
  }
  const term = rawTerm.trim();
  if (!term) return errorJson(400, '搜索关键词须为 1 至 64 个有效字符');
  let visibility = null;
  try {
    const mod = await import('./native-features.mjs');
    if (!mod || typeof mod.loadNativeSearchVisibility !== 'function') {
      throw new DataError(503, '目录暂不可用');
    }
    if (yearOmitted && !nativePhaseEnabled(env)) {
      if (typeof mod.searchNativeHistory !== 'function') {
        throw new DataError(503, '目录暂不可用');
      }
      const origin = requestUrl && typeof requestUrl.origin === 'string' ? requestUrl.origin : null;
      const history = await mod.searchNativeHistory(env, term, origin);
      if (history && history.mode === 'full') {
        return jsonResponse({ results: history.results });
      }
      if (history && history.mode === 'phase') {
        visibility = { phase: true, years: history.years, year: history.year, changes: null };
      } else {
        // Legacy public-only deployment (no native root): keep single-year 1999.
        year = SEARCH_DEFAULT_YEAR;
        visibility = null;
      }
    } else {
      visibility = await mod.loadNativeSearchVisibility(env, yearOmitted ? null : year);
    }
  } catch (error) {
    if (error instanceof DataError) throw error;
    throw new DataError(error?.status || 503, error?.message || '目录暂不可用');
  }
  if (yearOmitted && visibility && visibility.phase) {
    year = typeof visibility.year === 'number' ? visibility.year : SEARCH_DEFAULT_YEAR;
  }
  if (visibility && visibility.phase && !visibility.years.includes(year)) {
    return errorJson(404, '未找到该年份的搜索索引');
  }
  const text = await readR2Text(env, `packages/${year}/search.json`, '目录暂不可用');
  if (text === null) return errorJson(404, '未找到该年份的搜索索引');
  const search = parseJsonText(text, '目录暂不可用');
  if (!search || typeof search !== 'object' || Array.isArray(search) || !Array.isArray(search.results)) {
    throw new DataError(503, '目录暂不可用');
  }

  const visibleResults = visibility && Array.isArray(visibility.changes)
    ? applySearchChanges(search.results, visibility.changes)
    : search.results;
  const matched = [];
  for (const item of visibleResults) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) continue;
    if (item.year !== undefined && Number(item.year) !== year) continue;
    const code = typeof item.code === 'string' ? item.code : '';
    const name = typeof item.name === 'string' ? item.name : '';
    if (code === term || name.includes(term)) matched.push(item);
  }
  const rank = (item) => (item.code === term ? 0 : item.name === term ? 1 : 2);
  matched.sort((a, b) => rank(a) - rank(b)
    || compareBinary(a.name, b.name)
    || compareBinary(a.provinceCode, b.provinceCode)
    || compareBinary(a.level, b.level)
    || compareBinary(a.code, b.code)
    || compareBinary(a.featureId, b.featureId));
  const results = matched.slice(0, MAX_SEARCH_RESULTS).map((item) => ({
    featureId: item.featureId ?? null,
    code: item.code ?? null,
    name: item.name ?? null,
    level: item.level ?? null,
    provinceCode: item.provinceCode ?? null,
    provinceName: item.provinceName ?? null,
    year: item.year ?? year,
    kind: item.kind ?? null,
  }));
  return jsonResponse({ results });
}

// ---- Account / proposals integration --------------------------------------

let proposalsModulePromise = null;
let cluesModulePromise = null;
let adminPublishModulePromise = null;
let ownerAdminModulePromise = null;

function loadProposalsModule() {
  if (!proposalsModulePromise) {
    proposalsModulePromise = import('./proposals.mjs').catch((error) => {
      proposalsModulePromise = null;
      throw error;
    });
  }
  return proposalsModulePromise;
}

function loadCluesModule() {
  if (!cluesModulePromise) {
    cluesModulePromise = import('./clues.mjs').catch((error) => {
      cluesModulePromise = null;
      throw error;
    });
  }
  return cluesModulePromise;
}

function loadOwnerAdminModule() {
  if (!ownerAdminModulePromise) {
    ownerAdminModulePromise = import('./owner-admin.mjs').catch((error) => {
      ownerAdminModulePromise = null;
      throw error;
    });
  }
  return ownerAdminModulePromise;
}

async function callOwnerAdminAuth(request, env, path) {
  const route = normalizeRoutePath(path);
  if (route !== '/api/owner-admin/session' && route !== '/api/owner-admin/verify'
    && route !== '/api/owner-admin/logout') return null;
  try {
    const mod = await loadOwnerAdminModule();
    if (!mod || typeof mod.handleOwnerAdminAuth !== 'function') {
      return hardenPrivateResponse(errorJson(503, '认证服务暂不可用'));
    }
    const response = await mod.handleOwnerAdminAuth(request, env);
    if (!(response instanceof Response)) {
      return hardenPrivateResponse(errorJson(503, '认证服务暂不可用'));
    }
    return hardenPrivateResponse(response);
  } catch {
    return hardenPrivateResponse(errorJson(503, '认证服务暂不可用'));
  }
}

async function guardOwnerAdminRequest(request, env, path) {
  const route = normalizeRoutePath(path);
  const page = route === '/admin' || route.startsWith('/admin/');
  const api = route === '/api/admin' || route.startsWith('/api/admin/')
    || route === '/api/owner-admin' || route.startsWith('/api/owner-admin/');
  if (!page && !api) return null;
  // Short-lived job/version publish credentials are validated by the
  // admin-publish handler itself only on existing export/readback routes.
  const bearerPublishRoute = route === '/api/admin/publish/export'
    || route === '/api/admin/publish/readback' || route === '/api/admin/publish/result';
  if (bearerPublishRoute && /^Bearer\s+/i.test(request.headers.get('Authorization') || '')) return null;
  try {
    const mod = await loadOwnerAdminModule();
    let response = null;
    if (page) {
      if (!mod || typeof mod.guardOwnerAdminPage !== 'function') {
        return hardenPrivateResponse(errorJson(503, '认证服务暂不可用'));
      }
      response = await mod.guardOwnerAdminPage(request, env);
    } else {
      if (!mod || typeof mod.guardOwnerAdmin !== 'function') {
        return hardenPrivateResponse(errorJson(503, '认证服务暂不可用'));
      }
      response = await mod.guardOwnerAdmin(request, env);
    }
    if (response === null) return null;
    if (!(response instanceof Response)) {
      return hardenPrivateResponse(errorJson(503, '认证服务暂不可用'));
    }
    return hardenPrivateResponse(response);
  } catch {
    return hardenPrivateResponse(errorJson(503, '认证服务暂不可用'));
  }
}

function loadAdminPublishModule() {
  if (!adminPublishModulePromise) {
    adminPublishModulePromise = import('./admin-publish.mjs').catch((error) => {
      adminPublishModulePromise = null;
      throw error;
    });
  }
  return adminPublishModulePromise;
}

async function callAdminPublish(request, env, path) {
  const route = normalizeRoutePath(path);
  if (route !== '/api/admin/publish' && !route.startsWith('/api/admin/publish/')) return null;
  try {
    const mod = await loadAdminPublishModule();
    if (!mod || typeof mod.createAdminPublishHandler !== 'function') {
      return hardenPrivateResponse(errorJson(503, '管理后台服务暂不可用'));
    }
    let ownerAuth = null;
    try {
      const authMod = await loadOwnerAdminModule();
      if (authMod && typeof authMod.authenticateOwnerAdmin === 'function') {
        ownerAuth = authMod.authenticateOwnerAdmin;
      }
    } catch { ownerAuth = null; }
    const verifyPublishedReadback = typeof mod.createNativeFixedBucketReadbackVerifier === 'function'
      ? mod.createNativeFixedBucketReadbackVerifier()
      : undefined;
    const handler = mod.createAdminPublishHandler({
      authenticateOwnerAdmin: ownerAuth,
      verifyPublishedReadback,
    });
    const response = await handler(request, env);
    if (response === null) return errorJson(404, '接口不存在');
    if (!(response instanceof Response)) return hardenPrivateResponse(errorJson(503, '管理后台服务暂不可用'));
    return hardenPrivateResponse(response);
  } catch {
    return hardenPrivateResponse(errorJson(503, '管理后台服务暂不可用'));
  }
}

function hardenPrivateResponse(response) {
  const headers = new Headers(response.headers);
  if (!/\bno-store\b/i.test(headers.get('Cache-Control') || '')) {
    headers.set('Cache-Control', 'no-store');
  }
  headers.set('CDN-Cache-Control', 'no-store');
  headers.set('Cloudflare-CDN-Cache-Control', 'no-store');
  headers.set('Pragma', 'no-cache');
  headers.set('X-Content-Type-Options', 'nosniff');
  headers.set('Referrer-Policy', 'no-referrer');
  headers.delete('Access-Control-Allow-Origin');
  headers.delete('Access-Control-Allow-Credentials');
  headers.delete('Access-Control-Allow-Methods');
  headers.delete('Access-Control-Allow-Headers');
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

// ---- Exclusive public API wiring ------------------------------------------
// Protected review/admin mounts. Each module authenticates its own dedicated
// token via guest-access.mjs hasReviewAccess; the worker only guarantees
// no-store + no-CORS hardening on every response. Mounted before the legacy
// owner guard so their dedicated tokens are authoritative for these prefixes.
let contributionReviewModulePromise = null;
let guestMessagesModulePromise = null;

async function callContributionReview(request, env, path) {
  const route = normalizeRoutePath(path);
  const admin = route === '/api/admin/contributions' || route.startsWith('/api/admin/contributions/');
  const queue = route === '/api/v1/review-queue' || route.startsWith('/api/v1/review-queue/');
  if (!admin && !queue) return null;
  if (!contributionReviewModulePromise) {
    contributionReviewModulePromise = import('./contribution-review.mjs').catch((error) => {
      contributionReviewModulePromise = null;
      throw error;
    });
  }
  try {
    const mod = await contributionReviewModulePromise;
    if (!mod || typeof mod.handleContributionReview !== 'function') {
      return hardenPrivateResponse(errorJson(503, '审阅队列暂不可用'));
    }
    const response = await mod.handleContributionReview(request, env);
    if (!(response instanceof Response)) {
      return hardenPrivateResponse(errorJson(503, '审阅队列暂不可用'));
    }
    return hardenPrivateResponse(response);
  } catch {
    return hardenPrivateResponse(errorJson(503, '审阅队列暂不可用'));
  }
}

async function callGuestMessages(request, env, path, ctx) {
  const route = normalizeRoutePath(path);
  if (route !== '/api/admin/messages' && !route.startsWith('/api/admin/messages/')) return null;
  if (!guestMessagesModulePromise) {
    guestMessagesModulePromise = import('./guest-messages.mjs').catch((error) => {
      guestMessagesModulePromise = null;
      throw error;
    });
  }
  try {
    const mod = await guestMessagesModulePromise;
    if (!mod || typeof mod.handleGuestMessages !== 'function') {
      return hardenPrivateResponse(errorJson(503, '留言管理暂不可用'));
    }
    const response = await mod.handleGuestMessages(request, env, ctx);
    if (!(response instanceof Response)) {
      return hardenPrivateResponse(errorJson(503, '留言管理暂不可用'));
    }
    return hardenPrivateResponse(response);
  } catch {
    return hardenPrivateResponse(errorJson(503, '留言管理暂不可用'));
  }
}

async function callRegions(request, env, path) {
  if (normalizeRoutePath(path) !== '/api/v1/regions') return null;
  try {
    const mod = await import('./regions.mjs');
    if (!mod || typeof mod.handleRegions !== 'function') return errorJson(503, '区划查询服务暂不可用');
    const response = await mod.handleRegions(request, env);
    if (!(response instanceof Response)) return errorJson(503, '区划查询服务暂不可用');
    return response;
  } catch {
    return errorJson(503, '区划查询服务暂不可用');
  }
}

async function callRegionEvents(request, env, path) {
  if (normalizeRoutePath(path) !== '/api/v1/events') return null;
  try {
    const mod = await import('./region-events.mjs');
    if (!mod || typeof mod.handleRegionEvents !== 'function') return errorJson(503, '事件查询服务暂不可用');
    const response = await mod.handleRegionEvents(request, env);
    if (!(response instanceof Response)) return errorJson(503, '事件查询服务暂不可用');
    return response;
  } catch {
    return errorJson(503, '事件查询服务暂不可用');
  }
}

async function callClues(request, env, path, ctx) {
  const route = normalizeRoutePath(path);
  if (route !== '/api/clues' && !route.startsWith('/api/clues/')) return null;
  try {
    const mod = await loadCluesModule();
    if (!mod || typeof mod.handleClues !== 'function') {
      return hardenPrivateResponse(errorJson(503, '线索服务暂不可用'));
    }
    const response = await mod.handleClues(request, env, ctx);
    if (!(response instanceof Response)) return hardenPrivateResponse(errorJson(404, '接口不存在'));
    return hardenPrivateResponse(response);
  } catch {
    return hardenPrivateResponse(errorJson(503, '线索服务暂不可用'));
  }
}

async function callNativeFeatures(request, env, path, method, context) {
  const route = normalizeRoutePath(path);
  // Legacy /api/features callers (Home, ChangeMap, RegionExport, review and
  // topology) are answered from the ambiguous-free native-features/ tree.
  // Never fall back to the packaged simplified geometry.
  if (route !== '/api/native-features' && route !== '/api/native-features-meta'
    && route !== '/api/features') return null;
  if (method !== 'GET') {
    return hardenPrivateResponse(errorJson(405, '仅支持 GET 请求', { Allow: 'GET' }));
  }
  try {
    const mod = await import('./native-features.mjs');
    const handler = route === '/api/native-features-meta'
      ? mod?.handleNativeFeaturesMeta
      : mod?.handleNativeFeatures;
    if (typeof handler !== 'function') {
      return hardenPrivateResponse(errorJson(503, '原生要素服务暂不可用'));
    }
    let forwarded = request;
    if (route === '/api/features') {
      let target;
      try {
        target = new URL(request.url);
      } catch {
        return hardenPrivateResponse(errorJson(400, '请求无效'));
      }
      target.pathname = '/api/native-features';
      forwarded = new Request(target.toString(), { method: 'GET', headers: request.headers });
    }
    const response = await handler(forwarded, env, context);
    if (!(response instanceof Response)) return hardenPrivateResponse(errorJson(404, '接口不存在'));
    return hardenPrivateResponse(response);
  } catch {
    return hardenPrivateResponse(errorJson(503, '原生要素服务暂不可用'));
  }
}

async function callMapCatalog(request, env, path, method) {
  const route = normalizeRoutePath(path);
  if (route !== '/api/map-catalog') return null;
  if (method !== 'GET' && method !== 'HEAD') {
    return errorJson(405, '仅支持 GET、HEAD 请求', { Allow: 'GET, HEAD' });
  }
  try {
    const mod = await import('./map-catalog.mjs');
    if (!mod || typeof mod.handleMapCatalog !== 'function') {
      return errorJson(503, '地图目录服务暂不可用');
    }
    const response = await mod.handleMapCatalog(request, env);
    if (!(response instanceof Response)) return errorJson(404, '接口不存在');
    return response;
  } catch {
    return errorJson(503, '地图目录服务暂不可用');
  }
}

function decorateLookupFeature(feature, meta) {
  try {
    Object.defineProperty(feature, '__ctamapProposalLookup', {
      value: meta, enumerable: false, configurable: true, writable: false,
    });
  } catch { /* frozen feature objects stay direct-lookup compatible */ }
  return feature;
}

function makeLookupFeature(env) {
  return async (year, level, province, featureId) => {
    if (typeof year === 'string' && YEAR_RE.test(year)) year = Number(year);
    if (!Number.isInteger(year) || year < FIRST_YEAR || year > LAST_YEAR) return null;
    if (!LEVELS.includes(level)) return null;
    if (typeof province !== 'string' || !PROVINCE_RE.test(province)) return null;
    if (typeof featureId !== 'string' || !featureId || featureId.length > 256) return null;
    // Native-precision single source for proposals/reviews. Never read the
    // packaged simplified geometry; missing/corrupt native roots throw so the
    // caller reports a retryable 503 instead of silently degrading. The lookup
    // helper returns the active native feature plus real root/active versions
    // so proposal baselines bind the exact parent snapshot and active source.
    const mod = await import('./native-features.mjs');
    if (!mod || typeof mod.lookupNativeFeatureForProposal !== 'function') {
      throw new Error('native lookup unavailable');
    }
    let result;
    try {
      result = await mod.lookupNativeFeatureForProposal(env, String(year), level, province, featureId);
    } catch (error) {
      // Preserve the old "missing scope/feature" 404 while keeping corrupt or
      // unavailable native data visible as a retryable 503 upstream.
      if (error && error.code === 'not_found') return null;
      throw error;
    }
    if (!result || !result.feature) return null;
    const rootVersion = typeof result.rootVersion === 'string' && result.rootVersion
      ? result.rootVersion : null;
    const activeVersion = typeof result.activeVersion === 'string' && result.activeVersion
      ? result.activeVersion : null;
    if (!rootVersion || !activeVersion) throw new Error('native root version unavailable');
    return decorateLookupFeature(result.feature, {
      source: 'native',
      precision: 'native',
      rootVersion,
      baseRootVersion: typeof result.baseRootVersion === 'string' && result.baseRootVersion
        ? result.baseRootVersion
        : (typeof result.parentVersion === 'string' && result.parentVersion
          ? result.parentVersion : rootVersion),
      activeVersion,
      parentVersion: typeof result.parentVersion === 'string' && result.parentVersion
        ? result.parentVersion : rootVersion,
    });
  };
}

async function handleProposalRoutes(request, env, path) {
  const route = normalizeRoutePath(path);
  if (route !== '/api/proposals' && route !== '/api/reviews') return null;
  let mod;
  try {
    mod = await loadProposalsModule();
  } catch {
    return errorJson(503, '提案服务暂不可用');
  }
  if (!mod || typeof mod.handleProposals !== 'function') return errorJson(503, '提案服务暂不可用');
  try {
    const response = await mod.handleProposals(request, env, makeLookupFeature(env));
    return response instanceof Response ? response : errorJson(404, '接口不存在');
  } catch {
    return errorJson(503, '提案服务暂不可用');
  }
}

// Native annual data exclusively owns /api/files and /api/download. Missing,
// incomplete or corrupt native index fails closed and stays retryable; legacy
// simplified downloads/ and annual-formats/ roots are never consulted.
let nativeAnnualModulePromise = null;
function loadNativeAnnualModule() {
  if (!nativeAnnualModulePromise) {
    nativeAnnualModulePromise = import('./native-annual.mjs').catch((error) => {
      nativeAnnualModulePromise = null;
      throw error;
    });
  }
  return nativeAnnualModulePromise;
}

// Anonymous public-intake contributions (POST/GET /api/v1/contributions...).
// Pending-only and unauthenticated; isolated from every private/proposal path.
let publicIntakeModulePromise = null;
function loadPublicIntakeModule() {
  if (!publicIntakeModulePromise) {
    publicIntakeModulePromise = import('./public-intake.mjs').catch((error) => {
      publicIntakeModulePromise = null;
      throw error;
    });
  }
  return publicIntakeModulePromise;
}

async function callPublicIntake(request, env, path) {
  const route = normalizeRoutePath(path);
  if (route !== '/api/v1/contributions' && !route.startsWith('/api/v1/contributions/')) return null;
  let mod;
  try {
    mod = await loadPublicIntakeModule();
  } catch {
    return errorJson(503, '贡献提交服务暂不可用');
  }
  if (!mod || typeof mod.handlePublicIntake !== 'function') {
    return errorJson(503, '贡献提交服务暂不可用');
  }
  const response = await mod.handlePublicIntake(request, env);
  if (!(response instanceof Response)) return errorJson(404, '接口不存在');
  return response;
}

async function callNativeAnnual(request, env, route, method) {
  if (route !== '/api/files' && route !== '/api/download') return null;
  if (env?.NATIVE_ANNUAL_ENABLED !== 'true') {
    const disabled = errorJson(503, '下载服务暂不可用');
    return method === 'HEAD'
      ? new Response(null, { status: 503, statusText: 'Service Unavailable', headers: disabled.headers })
      : disabled;
  }
  let mod;
  try {
    mod = await loadNativeAnnualModule();
  } catch {
    return errorJson(503, '原生年度数据暂不可用');
  }
  if (!mod || typeof mod.handleNativeAnnual !== 'function') {
    return errorJson(503, '原生年度数据暂不可用');
  }
  const response = await mod.handleNativeAnnual(request, env);
  if (!(response instanceof Response)) return errorJson(503, '原生年度数据暂不可用');
  const headers = new Headers(response.headers);
  if (route === '/api/files') headers.set('X-CTAmap-Precision', 'native');
  if (response.ok) headers.append('Link', '</data-license.txt>; rel="license", </data-release.json>; rel="describedby"');
  const init = { status: response.status, statusText: response.statusText, headers };
  if (method === 'HEAD' || response.status === 204 || response.status === 304) {
    return new Response(null, init);
  }
  return new Response(response.body, init);
}

// ---- Discovery documents (served from env.ASSETS) -------------------------
// GET /api, /api/index.json, /api/openapi.json and /api/schemas/v1/*.schema.json are static
// machine docs authored under public/api/ and shipped with the site. They are
// fetched from ASSETS with an explicit short public cache; a missing file is a
// JSON 404 (never a 500, never the HTML 404 page).
async function handleApiDocs(request, env, url, path, method) {
  const docPath = path === '/api' ? '/api/index.json' : path;
  if (!(API_DOC_PATHS.has(path) || API_SCHEMA_RE.test(path))) return null;
  if (method !== 'GET' && method !== 'HEAD') {
    return errorJson(405, '仅支持 GET、HEAD 请求', { Allow: 'GET, HEAD, OPTIONS' });
  }
  let response;
  try {
    response = await fetchAsset(request, env, url, docPath, method);
  } catch {
    return errorJson(404, '接口文档暂不可用');
  }
  if (!staticAssetOk(response)) return errorJson(404, '接口文档不存在');
  const headers = new Headers(response.headers);
  headers.set('Cache-Control', 'public, max-age=300');
  headers.set('X-Content-Type-Options', 'nosniff');
  if (!headers.has('Content-Type')) headers.set('Content-Type', 'application/json; charset=utf-8');
  // GET /api self-describes: guarantee the openapi + schema-index entry points
  // are advertised even if the authored index predates them.
  if (path === '/api' && method === 'GET' && response.status === 200) {
    let body;
    try {
      body = await response.clone().text();
    } catch { body = null; }
    if (body !== null) {
      try {
        const doc = JSON.parse(body);
        if (doc && typeof doc === 'object' && !Array.isArray(doc)) {
          const merged = { ...doc };
          if (!merged.openapi) merged.openapi = API_DISCOVERY_LINKS.openapi;
          if (!merged.schemaIndex) merged.schemaIndex = API_DISCOVERY_LINKS.schemaIndex;
          const text = JSON.stringify(merged);
          headers.set('Content-Length', String(new TextEncoder().encode(text).byteLength));
          return new Response(text, { status: 200, statusText: response.statusText, headers });
        }
      } catch { /* non-object index: serve it verbatim below */ }
      headers.set('Content-Length', String(new TextEncoder().encode(body).byteLength));
      return new Response(body, { status: 200, statusText: response.statusText, headers });
    }
  }
  return new Response(method === 'HEAD' ? null : response.body, {
    status: 200,
    statusText: response.statusText,
    headers,
  });
}

async function handleApi(request, env, url, path, method) {
  const route = normalizeRoutePath(path);
  const docsResponse = await handleApiDocs(request, env, url, route, method);
  if (docsResponse) return docsResponse;
  // Anonymous public intake is routed before any authenticated path.
      const intakeResponse = await callPublicIntake(request, env, route);
      if (intakeResponse) {
        return await applyPublicReadPolicy(request, route, url.searchParams, method, intakeResponse);
      }
  const nativeAnnualResponse = await callNativeAnnual(request, env, route, method);
  if (nativeAnnualResponse) return nativeAnnualResponse;
  if (route === '/api/topology' || route === '/api/topology/reviews') {
    try {
      const { handleTopology } = await import('./topology.mjs');
      return await handleTopology(request, env, async (year, level, province) => {
        const { loadNativeFeatures } = await import('./native-features.mjs');
        const features = await loadNativeFeatures(env, String(year), level, province);
        return { type: 'FeatureCollection', features };
      });
    } catch (error) {
      return errorJson(error.status || 503, error.status ? error.message : '拓扑服务暂不可用');
    }
  }
  const proposalResponse = await handleProposalRoutes(request, env, route);
  if (proposalResponse) return proposalResponse;
  const ownRoutes = new Set(['/api/years', '/api/catalog', '/api/search']);
  if (!ownRoutes.has(route)) return errorJson(404, '接口不存在');
  if (method !== 'GET') return errorJson(405, '仅支持 GET 请求', { Allow: 'GET' });
  switch (route) {
    case '/api/years': return await handleYears(env);
    case '/api/catalog': return await handleCatalog(env, url.searchParams);
    case '/api/search': return await handleSearch(env, url.searchParams, url);
    default: return errorJson(404, '接口不存在');
  }
}

// ---- Static assets / routing ----------------------------------------------

function newPageInfo(path) {
  if (path === '/' || path === '/index.html' || path === '/index.htm') return { page: '' };
  const stripped = path.replace(/\/+$/, '') || '/';
  const name = stripped.startsWith('/') ? stripped.slice(1) : stripped;
  if (NEW_PAGES.has(name)) return { page: name };
  if (path.endsWith('/index.html') || path.endsWith('/index.htm')) {
    const base = stripped.slice(0, stripped.lastIndexOf('/'));
    const candidate = base.startsWith('/') ? base.slice(1) : base;
    if (NEW_PAGES.has(candidate)) return { page: candidate };
  }
  return null;
}

// Resolve the Pages static-asset binding. Production is always env.ASSETS; a
// bare binding object (an object exposing only fetch(), as some unit fixtures
// and the local ASSETS adapter pass) is also accepted so discovery docs can be
// served without a full env wrapper.
function assetsBinding(env) {
  const bound = env?.ASSETS;
  if (bound && typeof bound.fetch === 'function') return bound;
  if (env && typeof env.fetch === 'function'
    && env.DATA === undefined && env.DB === undefined) return env;
  return null;
}

async function fetchAsset(request, env, url, assetPath, method) {
  const assets = assetsBinding(env);
  if (!assets) throw new DataError(503, '静态资源暂不可用');
  const target = new URL(url.toString());
  target.pathname = assetPath;
  const init = { method: method === 'HEAD' ? 'HEAD' : 'GET', headers: request.headers };
  try {
    return await assets.fetch(new Request(target.toString(), init));
  } catch {
    throw new DataError(503, '静态资源暂不可用');
  }
}

function staticAssetOk(response) {
  return response.ok || response.status === 304;
}

function withHeaders(response, extra) {
  const headers = new Headers(response.headers);
  for (const [name, value] of Object.entries(extra)) headers.set(name, value);
  return new Response(response.status === 304 ? null : response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

async function handleNewPage(request, env, url, path, method) {
  const info = newPageInfo(path);
  if (!info) return null;
  // Public account login is retired: /login/ no longer resolves to an SPA
  // page at all, so it falls through to the normal 404 path below.
  if (path === '/index.html') return redirectResponse(308, '/', url.search);
  if (info.page && path.endsWith('/index.html')) {
    return redirectResponse(308, path.slice(0, -'index.html'.length), url.search);
  }
  // Cloudflare Pages redirects /index.html to /; fetch the root path so the
  // SPA shell is returned without redirecting the browser away from /atlas/ etc.
  const response = await fetchAsset(request, env, url, '/', method);
  if (!staticAssetOk(response)) return notFound(path);
  const privatePage = PRIVATE_NEW_PAGES.has(info.page);
  return withHeaders(response, {
    'X-CTAmap-Site': 'next',
    'Cache-Control': privatePage ? 'no-store' : 'no-cache',
    ...(privatePage ? { 'X-Robots-Tag': 'noindex, nofollow' } : {}),
  });
}

async function handleRelationsAsset(request, env, url, path, method) {
  if (path !== '/relations' && !path.startsWith('/relations/')) return null;
  let allowed = path === '/relations/index.json';
  if (!allowed) {
    const match = RELATIONS_SHARD_RE.exec(path);
    if (match) {
      const year = Number(match[1]);
      allowed = year >= FIRST_YEAR && year <= LAST_YEAR;
    }
  }
  if (!allowed) return notFound(path);
  const response = await fetchAsset(request, env, url, path, method);
  if (!staticAssetOk(response)) return notFound(path);
  return withHeaders(response, { 'X-CTAmap-Site': 'next' });
}

async function handleChangesAsset(request, env, url, path, method) {
  if (path === '/changes/index.json') {
    const response = await fetchAsset(request, env, url, path, method);
    if (!staticAssetOk(response)) return notFound(path);
    return withHeaders(response, { 'X-CTAmap-Site': 'next' });
  }
  if (path.startsWith('/changes/')) {
    const match = CHANGES_DIFF_RE.exec(path);
    if (match) {
      const year = Number(match[1]);
      if (year >= CHANGES_DIFF_FIRST_YEAR && year <= CHANGES_DIFF_LAST_YEAR) {
        const response = await fetchAsset(request, env, url, path, method);
        if (!staticAssetOk(response)) return notFound(path);
        return withHeaders(response, { 'X-CTAmap-Site': 'next' });
      }
    }
    return notFound(path);
  }
  return null;
}

async function handleSpecial(request, env, url, path, method) {
  const relationsResponse = await handleRelationsAsset(request, env, url, path, method);
  if (relationsResponse) return relationsResponse;
  const changesResponse = await handleChangesAsset(request, env, url, path, method);
  if (changesResponse) return changesResponse;
  if (ROOT_FILES.has(path)) {
    const response = await fetchAsset(request, env, url, path, method);
    if (!staticAssetOk(response)) return notFound(path);
    return withHeaders(response, { 'X-CTAmap-Site': 'next' });
  }
  if (path === '/years' || path === '/years/') {
    const response = await fetchAsset(request, env, url, '/years/', method);
    if (!staticAssetOk(response)) return notFound(path);
    return withHeaders(response, { 'X-CTAmap-Site': 'next' });
  }
  const match = /^\/years\/(\d{4})(?:\/(.*))?$/.exec(path);
  if (!match) return null;
  const year = match[1];
  const rest = match[2];
  if (rest === undefined) return redirectResponse(308, `/years/${year}/`, url.search);
  if (path.endsWith('/index.html')) {
    return redirectResponse(308, path.slice(0, -'index.html'.length), url.search);
  }
  let ref;
  if (rest === '' || rest === 'index.html' || rest === 'index.htm') {
    ref = `/years/${year}/`;
  } else {
    if (rest.endsWith('/')) return notFound(path);
    ref = `/years/${year}/${rest}`;
  }
  const response = await fetchAsset(request, env, url, ref, method);
  if (!staticAssetOk(response)) return notFound(path);
  return withHeaders(response, { 'X-CTAmap-Site': 'next', 'X-CTAmap-Year': year });
}

async function probeDirectoryAsset(request, env, url, path) {
  try {
    const response = await fetchAsset(request, env, url, `${path}/`, 'HEAD');
    return staticAssetOk(response);
  } catch {
    return false;
  }
}

async function handleStatic(request, env, url, path, method) {
  const first = path.split('/')[1]?.toLowerCase() || '';
  if (DENIED_FIRST_SEGMENTS.has(first)) return notFound(path);
  const pageLike = /^\/(?:pages|en\/pages)\/[^/.]+$/.test(path) || path === '/crowd' || path === '/blog' || path === '/en';
  if (pageLike && !path.endsWith('/') && await probeDirectoryAsset(request, env, url, path)) {
    return redirectResponse(308, `${path}/`, url.search);
  }
  if (!STATIC_PREFIXES.some((prefix) => path.startsWith(prefix))) return notFound(path);
  const response = await fetchAsset(request, env, url, path, method);
  if (!staticAssetOk(response)) return notFound(path);
  // Content-hashed build assets and versioned annual figures never change for
  // a given URL, so let browsers and the edge keep them for a year. Pages
  // otherwise serves /assets/* with max-age=14400 + must-revalidate
  // (revalidated on every visit); an immutable lifetime removes that round trip.
  const immutable = STATIC_IMMUTABLE_PREFIXES.some((prefix) => path.startsWith(prefix));
  if (immutable && response.status === 200) {
    return withHeaders(response, {
      'Cache-Control': 'public, max-age=31536000, immutable',
      'CDN-Cache-Control': 'public, max-age=31536000, immutable',
    });
  }
  const generated = STATIC_GENERATED_PREFIXES.some((prefix) => path.startsWith(prefix));
  if (generated && response.status === 200) {
    return withHeaders(response, {
      'Cache-Control': STATIC_GENERATED_CACHE,
      'CDN-Cache-Control': STATIC_GENERATED_CACHE,
    });
  }
  return response;
}

// Site-wide response-hardening headers. These mirror cloud/package_site.py
// SECURITY_HEADERS so worker-served and Pages-served responses agree. Existing
// values are never overwritten: private responses keep Referrer-Policy:
// no-referrer (set by hardenPrivateResponse) and JSON keeps its own nosniff.
const SITE_SECURITY_HEADERS = Object.freeze({
  'X-Content-Type-Options': 'nosniff',
  'Referrer-Policy': 'strict-origin-when-cross-origin',
  'X-Frame-Options': 'SAMEORIGIN',
  'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
});
// HSTS is only safe on a production HTTPS custom domain. *.pages.dev previews and
// the maintenance origin are excluded, so a wrong host cannot pin a scheme.
const HSTS_ORIGINS = Object.freeze(new Set([PRODUCTION_CANONICAL_ORIGIN, PRODUCTION_WWW_ORIGIN]));
// No includeSubDomains: a future HTTP-only subdomain must not be pinned by an
// apex-only policy. Production is HTTPS-only, so a one-year max-age is enough.
const HSTS_VALUE = 'max-age=31536000';

function applySiteSecurityHeaders(url, response) {
  if (!(response instanceof Response)) return response;
  const headers = new Headers(response.headers);
  for (const [name, value] of Object.entries(SITE_SECURITY_HEADERS)) {
    if (!headers.has(name)) headers.set(name, value);
  }
  if (url && url.protocol === 'https:' && HSTS_ORIGINS.has(url.origin) && !headers.has('Strict-Transport-Security')) {
    headers.set('Strict-Transport-Security', HSTS_VALUE);
  }
  const bodyless = response.status === 204 || response.status === 304;
  return new Response(bodyless ? null : response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

export default {
  async fetch(request, env = {}, ctx) {
    let url;
    let path;
    try {
      url = new URL(request.url);
      path = decodeRequestPath(url);
    } catch (error) {
      if (error instanceof DataError) return errorJson(error.status, error.message);
      return errorJson(400, '请求无效');
    }
    const requestedMethod = (request.method || 'GET').toUpperCase();
    if (path === '/search-history' || path.startsWith('/search-history/')) return notFound(path);
    // CORS preflight for anonymous public read routes. Answered before any
    // authentication so a browser/agent preflight never touches private
    // session/proposal auth. Private paths fall through and keep no CORS.
    if (requestedMethod === 'OPTIONS' && isPublicCorsPath(path)) {
      return new Response(null, {
        status: 204,
        headers: publicCorsHeaders(publicCorsMethods(path), publicCorsAllowHeaders(path)),
      });
    }
    // Public read handlers that only accept GET answer HEAD by running the
    // identical GET path (same status/headers/ETag/CORS/cache) and dropping the
    // body. Private routes and handlers with a native HEAD (files/download,
    // map-catalog, discovery docs) are never rewritten.
    const headAsGet = requestedMethod === 'HEAD' && isPublicHeadAsGetPath(path);
    const method = headAsGet ? 'GET' : requestedMethod;
    // Handlers also read request.method directly, so a HEAD-as-GET rewrite
    // forwards a GET request with the same URL/headers (no body) instead of
    // letting an inner `method !== 'GET'` guard answer 405.
    const effectiveRequest = headAsGet ? new Request(request, { method: 'GET' }) : request;
    const response = await dispatchRequest(effectiveRequest, env, ctx, url, path, method);
    const hardened = applySiteSecurityHeaders(url, response);
    if (!headAsGet || !(hardened instanceof Response)) return hardened;
    return new Response(null, {
      status: hardened.status,
      statusText: hardened.statusText,
      headers: hardened.headers,
    });
  },
};

async function dispatchRequest(request, env, ctx, url, path, method) {
    try {
      // Public account login and the public session probe are both retired:
      // /api/auth/* and /api/session have no worker handler and fall through to
      // the generic JSON 404 (never a login page, never a client identity).
      // Historical protected modules authenticate independently on the server.
      // Anonymous public read routes (clues public list, reviews accepted, ...)
      // finish here; apply the shared-cache/CORS policy only to those.
      const cluesResponse = await callClues(request, env, path, ctx);
      if (cluesResponse) {
        const cluesRoute = normalizeRoutePath(path);
        if (cluesRoute === '/api/clues/public') {
          return await applyPublicReadPolicy(request, cluesRoute, url.searchParams, method, cluesResponse);
        }
        return cluesResponse;
      }
      const regionsResponse = await callRegions(request, env, path);
      if (regionsResponse) {
        return await applyPublicReadPolicy(request, '/api/v1/regions', url.searchParams, method, regionsResponse);
      }
      const eventsResponse = await callRegionEvents(request, env, path);
      if (eventsResponse) {
        return await applyPublicReadPolicy(request, '/api/v1/events', url.searchParams, method, eventsResponse);
      }
      const contributionReviewResponse = await callContributionReview(request, env, path);
      if (contributionReviewResponse) return contributionReviewResponse;
      const guestMessagesResponse = await callGuestMessages(request, env, path, ctx);
      if (guestMessagesResponse) return guestMessagesResponse;
      const ownerAdminAuthResponse = await callOwnerAdminAuth(request, env, path);
      if (ownerAdminAuthResponse) return ownerAdminAuthResponse;
      const ownerAdminGuardResponse = await guardOwnerAdminRequest(request, env, path);
      if (ownerAdminGuardResponse) return ownerAdminGuardResponse;
      const adminPublishResponse = await callAdminPublish(request, env, path);
      if (adminPublishResponse) return adminPublishResponse;
      const intakeDispatchResponse = await callPublicIntake(request, env, path);
      if (intakeDispatchResponse) {
        return await applyPublicReadPolicy(request, normalizeRoutePath(path), url.searchParams, method, intakeDispatchResponse);
      }
      if (env.NATIVE_SNAPSHOT && method === 'GET' && requestIsAnonymous(request)) {
        const { readNativeSnapshot } = await import('./native-snapshot.mjs');
        const snapshot = await readNativeSnapshot(request, url, env);
        if (snapshot) return await applyPublicReadPolicy(request, path, url.searchParams, method, snapshot);
      }
      const nativeResponse = await callNativeFeatures(request, env, path, method, ctx);
      if (nativeResponse) {
        return await applyPublicReadPolicy(request, normalizeRoutePath(path), url.searchParams, method, nativeResponse);
      }
      const mapCatalogResponse = await callMapCatalog(request, env, path, method);
      if (mapCatalogResponse) {
        return await applyPublicReadPolicy(request, '/api/map-catalog', url.searchParams, method, mapCatalogResponse);
      }
      if (path === '/api/basemap' || path.startsWith('/api/basemap/')) {
        const { handleBasemap } = await import('./basemap-tiles.mjs');
        return await handleBasemap(request, env);
      }

      if (path === '/api' || path.startsWith('/api/')) {
        const apiRoute = normalizeRoutePath(path);
        const apiResponse = await handleApi(request, env, url, path, method);
        return await applyPublicReadPolicy(request, apiRoute, url.searchParams, method, apiResponse);
      }
      if (method !== 'GET' && method !== 'HEAD') return notFound(path);

      const alias = ALIASES.get(path);
      if (alias) return redirectResponse(alias.status, alias.to, url.search);

      const newPageResponse = await handleNewPage(request, env, url, path, method);
      if (newPageResponse) return newPageResponse;

      const specialResponse = await handleSpecial(request, env, url, path, method);
      if (specialResponse) return specialResponse;

      return await handleStatic(request, env, url, path, method);
    } catch (error) {
      if (error instanceof DataError) return errorJson(error.status, error.message);
      return errorJson(500, '服务暂不可用');
    }
}
