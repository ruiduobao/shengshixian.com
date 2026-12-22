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

const NEW_PAGES = new Set(['atlas', 'download', 'edit', 'guide', 'review', 'admin', 'compare', 'changes', 'login', 'clues']);
const PRODUCTION_CANONICAL_ORIGIN = 'https://shengshixian.com';
const PRODUCTION_WWW_ORIGIN = 'https://www.shengshixian.com';
const PRIVATE_NEW_PAGES = new Set(['review', 'admin', 'login', 'clues']);
const ROOT_FILES = new Set([
  '/favicon.svg', '/favicon.ico', '/favicon.png', '/apple-touch-icon.png',
  '/robots.txt', '/sitemap.xml', '/manifest.webmanifest', '/site.webmanifest',
  '/sitemap-years.xml',
]);
const DENIED_FIRST_SEGMENTS = new Set([
  'server', 'dist', 'legacy', 'node_modules', 'src', 'tools',
  'runtime', 'cloud', 'compat', 'logs', 'qa',
]);
const STATIC_PREFIXES = ['/assets/', '/home/', '/years/', '/img/', '/crowd/', '/markmap/', '/pages/', '/en/', '/blog/', '/relations/'];
const CHANGES_DIFF_RE = /^\/changes\/diffs\/(\d{4})\.json$/;
const CHANGES_DIFF_FIRST_YEAR = 1950;
const CHANGES_DIFF_LAST_YEAR = 2026;
const RELATIONS_SHARD_RE = /^\/relations\/by-year\/(\d{4})\/(\d{6})\.json$/;

const JSON_HEADERS = {
  'Content-Type': 'application/json; charset=utf-8',
  'Cache-Control': 'no-store',
  'X-Content-Type-Options': 'nosniff',
};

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

let sessionModulePromise = null;
let proposalsModulePromise = null;
let accountsModulePromise = null;
let cluesModulePromise = null;
let adminPublishModulePromise = null;
let ownerAdminModulePromise = null;

function loadSessionModule() {
  if (!sessionModulePromise) {
    sessionModulePromise = import('./session.mjs').catch((error) => {
      sessionModulePromise = null;
      throw error;
    });
  }
  return sessionModulePromise;
}

function loadAccountsModule() {
  if (!accountsModulePromise) {
    accountsModulePromise = import('./accounts.mjs').catch((error) => {
      accountsModulePromise = null;
      throw error;
    });
  }
  return accountsModulePromise;
}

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

async function callSession(request, env, path) {
  const route = normalizeRoutePath(path);
  try {
    const mod = await loadSessionModule();
    if (!mod || typeof mod.handleSession !== 'function') {
      return route === '/api/session' ? errorJson(503, '会话服务暂不可用') : null;
    }
    const response = await mod.handleSession(request, env);
    return response instanceof Response ? response : null;
  } catch {
    return route === '/api/session' ? errorJson(503, '会话服务暂不可用') : null;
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

async function callAuth(request, env, path) {
  const route = normalizeRoutePath(path);
  if (route !== '/api/auth' && !route.startsWith('/api/auth/')) return null;
  try {
    const mod = await loadAccountsModule();
    if (!mod || typeof mod.handleAuth !== 'function') {
      return hardenPrivateResponse(errorJson(503, '登录服务暂不可用'));
    }
    const response = await mod.handleAuth(request, env);
    if (!(response instanceof Response)) return hardenPrivateResponse(errorJson(503, '登录服务暂不可用'));
    return hardenPrivateResponse(response);
  } catch {
    return hardenPrivateResponse(errorJson(503, '登录服务暂不可用'));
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
  const init = { status: response.status, statusText: response.statusText, headers };
  if (method === 'HEAD' || response.status === 204 || response.status === 304) {
    return new Response(null, init);
  }
  return new Response(response.body, init);
}

async function handleApi(request, env, url, path, method) {
  const route = normalizeRoutePath(path);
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

async function fetchAsset(request, env, url, assetPath, method) {
  const assets = env?.ASSETS;
  if (!assets || typeof assets.fetch !== 'function') throw new DataError(503, '静态资源暂不可用');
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

function configuredAuthOrigin(env) {
  if (!env || typeof env !== 'object') return null;
  const useAuth = env.AUTH_ORIGIN !== undefined && env.AUTH_ORIGIN !== null
    && String(env.AUTH_ORIGIN).trim() !== '';
  const raw = useAuth ? env.AUTH_ORIGIN : env.PUBLIC_ORIGIN;
  if (typeof raw !== 'string') return null;
  const value = raw.trim();
  if (!value || value.length > 256) return null;
  let parsed;
  try { parsed = new URL(value); } catch { return null; }
  if (parsed.username || parsed.password || parsed.search || parsed.hash) return null;
  if (parsed.pathname !== '/' && parsed.pathname !== '') return null;
  const host = parsed.hostname.toLowerCase();
  const local = host === 'localhost' || host === '127.0.0.1' || host === '[::1]';
  if (parsed.protocol !== 'https:' && !(parsed.protocol === 'http:' && local)) return null;
  return parsed.origin;
}

async function handleNewPage(request, env, url, path, method) {
  const info = newPageInfo(path);
  if (!info) return null;
  // Production uses AUTH_ORIGIN=apex with PUBLIC_ORIGIN=www. A www login page
  // must move to the trusted apex before the SPA submits its relative
  // same-origin email request. Only redirect when the configured trusted auth
  // origin actually is apex; single-origin www deployments stay on www.
  if (info.page === 'login' && url.origin === PRODUCTION_WWW_ORIGIN
    && configuredAuthOrigin(env) === PRODUCTION_CANONICAL_ORIGIN) {
    return redirectResponse(302, `${PRODUCTION_CANONICAL_ORIGIN}/login/`, url.search);
  }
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
  return response;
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
    const method = (request.method || 'GET').toUpperCase();
    if (path === '/search-history' || path.startsWith('/search-history/')) return notFound(path);
    try {
      const sessionResponse = await callSession(request, env, path);
      if (sessionResponse) {
        const sessionRoute = normalizeRoutePath(path);
        if (sessionRoute === '/api/auth' || sessionRoute.startsWith('/api/auth/')) {
          return hardenPrivateResponse(sessionResponse);
        }
        return sessionResponse;
      }
      const authResponse = await callAuth(request, env, path);
      if (authResponse) return authResponse;
      const cluesResponse = await callClues(request, env, path, ctx);
      if (cluesResponse) return cluesResponse;
      const ownerAdminAuthResponse = await callOwnerAdminAuth(request, env, path);
      if (ownerAdminAuthResponse) return ownerAdminAuthResponse;
      const ownerAdminGuardResponse = await guardOwnerAdminRequest(request, env, path);
      if (ownerAdminGuardResponse) return ownerAdminGuardResponse;
      const adminPublishResponse = await callAdminPublish(request, env, path);
      if (adminPublishResponse) return adminPublishResponse;
      const nativeResponse = await callNativeFeatures(request, env, path, method, ctx);
      if (nativeResponse) return nativeResponse;
      const mapCatalogResponse = await callMapCatalog(request, env, path, method);
      if (mapCatalogResponse) return mapCatalogResponse;
      if (path === '/api/basemap' || path.startsWith('/api/basemap/')) {
        const { handleBasemap } = await import('./basemap-tiles.mjs');
        return await handleBasemap(request, env);
      }

      if (path === '/api' || path.startsWith('/api/')) {
        return await handleApi(request, env, url, path, method);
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
  },
};
