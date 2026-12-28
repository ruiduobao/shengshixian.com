// Native-precision feature API. Objects live in R2 (env.DATA) under the
// explicit native-features/ whitelist tree produced by tools/build_native_features.py.
// This module never falls back to packages/ (which may contain simplified
// geometry) and has no static dependency on topology/collaboration modules.
import { sanitizePublicMessage } from './public-errors.mjs';
import {
  loadActivation as loadNativeUpdateActivation,
  loadScopeUpdates as loadNativeScopeUpdates,
  loadPatchObject as loadNativePatchObject,
  loadScopePatches as loadNativeScopePatches,
  createScopePatchApplier as createNativeScopePatchApplier,
  patchRelevantToProvince as updatePatchRelevantToProvince,
  selectPatchFeatureForProvince as updateSelectPatchFeatureForProvince,
} from './native-feature-updates.mjs';
const FIRST_YEAR = 1949;
const LAST_YEAR = 2026;
const LEVELS = Object.freeze(['province', 'prefecture', 'county']);
const PREFIX = 'native-features/';
const FORMAT = 'ctamap-native-features';
const YEAR_RE = /^[0-9]{4}$/;
const CODE_RE = /^[0-9]{6}$/;
const SHA_RE = /^[0-9a-f]{64}$/;
const PUBLIC_FIELDS = Object.freeze([
  'featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind',
]);
const MANIFEST_KEY = '.native-features-manifest.json';
const OVERLAY_SCOPE = 'five-prefecture-layer-overlay';
const MAX_MANIFEST_BYTES = 16 * 1024 * 1024;
const FULL_SCOPE_REGISTRY_KEY = '.native-features-full-scope-registry.json';
const FULL_SCOPE_REGISTRY_SCHEMA = 'ctamap-native-full-scope-registry-v1';
const MAX_SCOPE_REGISTRY_BYTES = 8 * 1024 * 1024;
// Independent SHA-pinned phase metadata root. It is selected only when
// NATIVE_FEATURES_PHASE_ROOT_SHA256 is set; canonical full root keys are never
// touched/read in phase mode. Canonical full activation returns by removing
// the phase env vars (explicit env switch) and uses the normal fixed root.
const PHASE_ROOT_SCHEMA = 'ctamap-native-features-phase-v1';
const PHASE_ROOT_DEFAULT_KEY = 'native-features/phase.json';
const PHASE_ROOT_KEY_RE = /^native-features\/(?:phase\.json|phases\/[A-Za-z0-9._-]{1,64}\.json)$/;
const MAX_PHASE_ROOT_BYTES = 512 * 1024;
const PHASE_SCOPE_ID_RE = /^[0-9]{4}\/(?:province|prefecture|county)\/(?:all|[0-9]{6})$/;
// Optional Cloudflare Cache API edge caching. The cache key is a fixed schema
// plus verified root/year-index content pins, never a self-reported version.
const EDGE_CACHE_SCHEMA = 'ctamap-native-feature-edge-cache-v1';
const EDGE_CACHE_PATH_PREFIX = '/__ctamap_native_features_edge_cache';
// Shared edge cache has a smaller bound than the 32 MiB direct response cap so
// cache reads never parse a full maxResponseBytes body.
const EDGE_CACHE_MAX_BYTES = 2 * 1024 * 1024;
// Internal stored responses use cacheable headers; browser responses always keep
// JSON_HEADERS (Cache-Control: no-store) and are reconstructed on cache hits.
const EDGE_CACHE_STORED_HEADERS = Object.freeze({
  'Content-Type': 'application/json; charset=utf-8',
  'Cache-Control': 'public, max-age=3600, immutable',
});


export const NATIVE_FEATURE_LIMITS = Object.freeze({
  maxIndexBytes: 512 * 1024,
  maxYearIndexBytes: 512 * 1024,
  maxScopeIndexBytes: 4 * 1024 * 1024,
  maxShardBytes: 8 * 1024 * 1024,
  maxChunkBytes: 8 * 1024 * 1024,
  maxMergeBytes: 16 * 1024 * 1024,
  maxMergeShards: 80,
  maxScopeChunks: 512,
  maxShardFeatures: 20000,
  maxMergeFeatures: 20000,
  // Buffered JSON response budget (non-streaming paths). Large chunked scopes
  // stream instead of being buffered under this cap.
  maxResponseBytes: 32 * 1024 * 1024,
  // Large chunked scopes (e.g. nationwide province=all, ~42 MiB worst case)
  // are served by bounded streaming concatenation: one <=8 MiB chunk is
  // parsed at a time and nothing close to the full scope is held in memory.
  maxStreamBytes: 64 * 1024 * 1024,
  // Per-request R2 GET budget (Cloudflare Workers subrequest ceiling; real
  // province=all uses ~11 reads, multi-province merges stay bounded by this).
  maxR2Subrequests: 50,
  maxFeatureIdLength: 256,
});

const JSON_HEADERS = {
  'Content-Type': 'application/json; charset=utf-8',
  'Cache-Control': 'no-store',
  'X-Content-Type-Options': 'nosniff',
};

export class NativeFeaturesError extends Error {
  constructor(status, code, message, context = null) {
    super(message);
    this.name = 'NativeFeaturesError';
    this.status = status;
    this.code = code;
    this.context = context;
  }
}

function fail(status, code, message, context = null) {
  throw new NativeFeaturesError(status, code, message, context);
}

function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function hasOwn(value, key) {
  return Object.prototype.hasOwnProperty.call(value, key);
}

function jsonResponse(data, status = 200, extra = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { ...JSON_HEADERS, ...extra },
  });
}

function normalizeYear(raw) {
  if (typeof raw === 'string') {
    if (!YEAR_RE.test(raw)) fail(400, 'invalid_request', 'year 必须是 1949 至 2026 的四位年份');
    const year = Number(raw);
    if (!Number.isInteger(year) || year < FIRST_YEAR || year > LAST_YEAR) {
      fail(400, 'invalid_request', 'year 必须是 1949 至 2026 的四位年份');
    }
    return year;
  }
  if (typeof raw === 'number' && Number.isInteger(raw) && raw >= FIRST_YEAR && raw <= LAST_YEAR) {
    return raw;
  }
  fail(400, 'invalid_request', 'year 必须是 1949 至 2026 的四位年份');
}

function normalizeLevel(value) {
  if (typeof value !== 'string' || !LEVELS.includes(value)) {
    fail(400, 'invalid_request', 'level 必须是 province、prefecture 或 county');
  }
  return value;
}

function normalizeProvince(value) {
  if (value === 'all' || (typeof value === 'string' && CODE_RE.test(value))) return value;
  fail(400, 'invalid_request', 'province 必须是六位省级代码，或 all');
}

function normalizeFeatureId(value) {
  if (value === null || value === undefined) return null;
  if (typeof value !== 'string' || value.length === 0
    || value.length > NATIVE_FEATURE_LIMITS.maxFeatureIdLength
    || /[\x00-\x1f\x7f]/.test(value)) {
    fail(400, 'invalid_request', 'featureId 须为 1 至 256 个有效字符');
  }
  return value;
}

function normalizeUpdateVersion(value) {
  if (value === null || value === undefined) return null;
  if (typeof value !== 'string' || !SHA_RE.test(value)) {
    fail(400, 'invalid_request', 'version 必须是 64 位小写十六进制更新版本');
  }
  return value;
}

function normalizeCatalogueIds(raw) {
  if (raw === undefined || raw === null) return [];
  if (!Array.isArray(raw)
    || raw.length > NATIVE_FEATURE_LIMITS.maxMergeFeatures) {
    fail(503, 'corrupt', '原生要素名录索引无效');
  }
  const result = [];
  const seen = new Set();
  for (const value of raw) {
    if (typeof value !== 'string' || value.length === 0
      || value.length > NATIVE_FEATURE_LIMITS.maxFeatureIdLength
      || /[\x00-\x1f\x7f]/.test(value) || seen.has(value)) {
      fail(503, 'corrupt', '原生要素名录索引无效');
    }
    seen.add(value);
    result.push(value);
  }
  return result;
}

function filterCatalogueIds(ids, features) {
  if (!ids || !ids.length) return [];
  const present = new Set(features.map((feature) => feature.properties.featureId));
  return ids.filter((id) => present.has(id));
}

function oneQueryValue(params, name, required) {
  const values = params.getAll(name);
  if (values.length === 0) {
    if (required) fail(400, 'invalid_request', `缺少 ${name} 参数`);
    return null;
  }
  if (values.length !== 1) fail(400, 'invalid_request', `${name} 参数重复`);
  return values[0];
}

function validateHeader(data, label) {
  if (!isObject(data) || data.schemaVersion !== 1 || data.format !== FORMAT
    || data.precision !== 'native' || data.simplified !== false) {
    fail(503, 'corrupt', `${label}无效`);
  }
}

function bucketOf(env) {
  const bucket = env?.DATA;
  if (!bucket || typeof bucket.get !== 'function') {
    fail(503, 'unavailable', '原生要素数据暂不可用');
  }
  return bucket;
}

function budgetedEnv(env, limit) {
  const bucket = env?.DATA;
  if (!env || typeof env !== 'object' || !bucket || typeof bucket.get !== 'function') {
    return env;
  }
  let reads = 0;
  const spend = () => {
    reads += 1;
    if (reads > limit) {
      fail(413, 'too_large', '原生要素 R2 子请求超出预算');
    }
  };
  const wrapped = {
    async get(key) {
      spend();
      return bucket.get(key);
    },
  };
  // Metadata probes used by the isolate-level root-contract memo count against
  // the same subrequest budget as body reads.
  if (typeof bucket.head === 'function') {
    wrapped.head = async (key) => {
      spend();
      return bucket.head(key);
    };
  }
  const scoped = Object.create(env);
  scoped.DATA = wrapped;
  // Unwrap target for the isolate-level root-contract memo (see
  // memoBucketOf): the wrapper is per-request, the binding is stable.
  wrapped.__ctamapRootBucket = bucket;
  return scoped;
}

async function readBytes(bucket, key, limit, label) {
  let object;
  try {
    object = await bucket.get(key);
  } catch (error) {
    if (error instanceof NativeFeaturesError) throw error;
    const status = Number(error?.status ?? error?.statusCode);
    if (status === 401 || status === 403) fail(403, 'forbidden', '无权读取原生要素数据');
    fail(503, 'unavailable', `${label}暂不可用`);
  }
  if (object === null || object === undefined) return null;
  let bytes;
  try {
    if (typeof object.arrayBuffer === 'function') {
      const buffer = await object.arrayBuffer();
      bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
    } else if (typeof object.text === 'function') {
      const text = await object.text();
      if (typeof text !== 'string') throw new Error('text');
      bytes = new TextEncoder().encode(text);
    } else {
      throw new Error('unreadable');
    }
  } catch (error) {
    if (error instanceof NativeFeaturesError) throw error;
    fail(503, 'unavailable', `${label}暂不可用`);
  }
  if (bytes.byteLength > limit) fail(413, 'too_large', `${label}体积过大`);
  if (Number.isInteger(object.size) && object.size >= 0 && object.size !== bytes.byteLength) {
    fail(503, 'corrupt', `${label}体积不一致`);
  }
  return bytes;
}

const UTF8_DECODER = new TextDecoder('utf-8', { fatal: true });

function decodeAndParse(bytes, label) {
  let text;
  try {
    text = UTF8_DECODER.decode(bytes);
  } catch {
    fail(503, 'corrupt', `${label}编码无效`);
  }
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    fail(503, 'corrupt', `${label}格式无效`);
  }
  return { text, data };
}

async function sha256Hex(bytes) {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle || typeof subtle.digest !== 'function') {
    fail(503, 'unavailable', '原生要素校验服务暂不可用');
  }
  let digest;
  try {
    digest = await subtle.digest('SHA-256', bytes);
  } catch {
    fail(503, 'unavailable', '原生要素校验失败');
  }
  const view = new Uint8Array(digest);
  let output = '';
  for (let index = 0; index < view.length; index += 1) {
    output += view[index].toString(16).padStart(2, '0');
  }
  return output;
}

function stableStringify(value) {
  if (value === null || typeof value !== 'object') return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(stableStringify).join(',')}]`;
  const keys = Object.keys(value).sort();
  return `{${keys.map((key) => `${JSON.stringify(key)}:${stableStringify(value[key])}`).join(',')}}`;
}

function objectFromBytes(bytes) {
  return {
    size: bytes.byteLength,
    async arrayBuffer() {
      return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
    },
    async text() {
      return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
    },
  };
}

async function objectBytes(object) {
  if (typeof object.arrayBuffer === 'function') {
    const buffer = await object.arrayBuffer();
    return buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  }
  if (typeof object.text === 'function') {
    const text = await object.text();
    if (typeof text !== 'string') throw new Error('unreadable');
    return new TextEncoder().encode(text);
  }
  throw new Error('unreadable');
}

function makeVersionedBucket(bucket, versionId, cache) {
  if (!(cache instanceof Map)) return bucket;
  return {
    async get(key) {
      const nsKey = `${versionId}\u0000${key}`;
      if (cache.has(nsKey)) return objectFromBytes(cache.get(nsKey));
      const object = await bucket.get(key);
      if (object === null || object === undefined) return object;
      let bytes;
      try {
        bytes = await objectBytes(object);
      } catch {
        fail(503, 'unavailable', '原生要素对象暂不可用');
      }
      if (Number.isInteger(object.size) && object.size >= 0 && object.size !== bytes.byteLength) {
        fail(503, 'corrupt', '原生要素对象体积不一致');
      }
      cache.set(nsKey, bytes);
      return objectFromBytes(bytes);
    },
  };
}

// Versioned object resolver: the only cache namespace is (versionId, key).
// The same bucket key read under two different root versions never shares a
// cache entry, even when both roots use identical object keys.
export class VersionedObjectResolver {
  constructor(bucket, cache = new Map()) {
    if (!bucket || typeof bucket.get !== 'function') {
      fail(503, 'unavailable', '原生要素对象解析器暂不可用');
    }
    this.bucket = bucket;
    this.cache = cache;
    this.calls = [];
  }

  async get(versionId, key) {
    if (typeof versionId !== 'string' || !versionId) {
      fail(503, 'corrupt', '原生要素对象解析缺少版本锁');
    }
    if (typeof key !== 'string' || !key.startsWith(PREFIX)) {
      fail(503, 'corrupt', '原生要素对象解析键超出白名单');
    }
    const nsKey = `${versionId}\u0000${key}`;
    if (this.cache.has(nsKey)) {
      this.calls.push({ versionId, key, hit: true });
      return objectFromBytes(this.cache.get(nsKey));
    }
    this.calls.push({ versionId, key, hit: false });
    const object = await this.bucket.get(key);
    if (object === null || object === undefined) return null;
    let bytes;
    try {
      bytes = await objectBytes(object);
    } catch {
      fail(503, 'unavailable', '原生要素对象暂不可用');
    }
    if (Number.isInteger(object.size) && object.size >= 0 && object.size !== bytes.byteLength) {
      fail(503, 'corrupt', '原生要素对象体积不一致');
    }
    this.cache.set(nsKey, bytes);
    return objectFromBytes(bytes);
  }
}

function deriveCoverage(root, manifest, mode, overlay) {
  const source = isObject(root.coverage) && Object.keys(root.coverage).length
    ? root.coverage
    : (isObject(manifest) && isObject(manifest.coverage) ? manifest.coverage : {});
  const cov = { ...source };
  const ov = isObject(overlay) ? overlay : {};
  if (mode === 'overlay') {
    if (!Array.isArray(cov.years) && Array.isArray(ov.years)) cov.years = ov.years;
    if (!Array.isArray(cov.levels) && Array.isArray(ov.levels)) cov.levels = ov.levels;
    cov.mode = cov.mode || OVERLAY_SCOPE;
    cov.complete = false;
    cov.fullCoverage = false;
    cov.notNationwide = true;
  } else if (mode === 'preview') {
    cov.mode = cov.mode || root.scope || 'narrow-preview-only';
    cov.complete = false;
    cov.fullCoverage = false;
    cov.notNationwide = true;
  } else if (mode === 'legacy-local') {
    cov.mode = 'legacy-local-only';
    cov.complete = false;
    cov.fullCoverage = false;
    cov.notNationwide = true;
    if (!Array.isArray(cov.years)) {
      cov.years = Object.keys(root.years || {}).map(Number).sort((a, b) => a - b);
    }
  } else if (mode === 'full') {
    cov.mode = cov.mode || 'full';
    cov.complete = true;
    cov.fullCoverage = true;
    cov.notNationwide = false;
    if (!Array.isArray(cov.years)) cov.years = Object.keys(root.years || {}).map(Number).sort((a, b) => a - b);
  }
  return cov;
}

function contractContext(root, rootSha, manifest, manifestSha, options) {
  const mode = options.mode;
  const scope = options.scope;
  const fullCoverage = options.fullCoverage === true;
  const overlay = options.overlay === undefined ? null : options.overlay;
  const coverage = options.coverage || deriveCoverage(root, manifest, mode, overlay);
  const partial = mode === 'overlay' || mode === 'preview' || mode === 'legacy-local' || !fullCoverage;
  return {
    mode,
    scope,
    fullCoverage,
    partial,
    previewOnly: mode === 'preview',
    nationwideForYear: false,
    coverage,
    overlay,
    versionId: options.versionId,
    rootIndexKey: `${PREFIX}index.json`,
    rootIndexSha256: rootSha,
    manifestKey: manifest ? MANIFEST_KEY : null,
    manifestSha256: manifestSha,
    fullScopeRegistrySha256: options.fullScopeRegistrySha256 || null,
    baselineDependency: manifest && isObject(manifest.baselineDependency)
      ? manifest.baselineDependency : null,
  };
}

function publicScope(scope) {
  if (typeof scope !== 'string' || !/^[A-Za-z0-9._-]{1,128}$/.test(scope)) return 'unknown';
  return scope;
}

function publicCoverage(coverage) {
  if (!isObject(coverage)) return null;
  const out = {};
  if (typeof coverage.mode === 'string' && /^[A-Za-z0-9._-]{1,64}$/.test(coverage.mode)) {
    out.mode = coverage.mode;
  }
  for (const key of ['complete', 'fullCoverage', 'notNationwide']) {
    if (typeof coverage[key] === 'boolean') out[key] = coverage[key];
  }
  if (Array.isArray(coverage.years)) {
    out.years = [...new Set(coverage.years.filter((y) => Number.isInteger(y)))];
  }
  if (Array.isArray(coverage.levels)) {
    out.levels = [...new Set(coverage.levels.filter((lv) => LEVELS.includes(lv)))];
  }
  if (Array.isArray(coverage.provinces)) {
    out.provinces = [...new Set(coverage.provinces.filter((c) => typeof c === 'string' && CODE_RE.test(c)))];
  }
  if (Array.isArray(coverage.scopeIds)) {
    out.scopeIds = [...new Set(coverage.scopeIds.filter((id) =>
      typeof id === 'string' && /^[0-9]{4}\/(?:province|prefecture|county)\/(?:all|[0-9]{6})$/.test(id)))];
  }
  if (Array.isArray(coverage.completeScopeIds)) {
    out.completeScopeIds = [...new Set(coverage.completeScopeIds.filter((id) =>
      typeof id === 'string' && /^[0-9]{4}\/province\/all$/.test(id)))];
  }
  if (Array.isArray(coverage.unsupported)) {
    out.unsupported = coverage.unsupported
      .filter((item) => typeof item === 'string' && item.length <= 120
        && !/[\/:\\]/.test(item) && !/[\x00-\x1f\x7f]/.test(item))
      .slice(0, 32);
  }
  return out;
}

function publicOverlay(overlay) {
  if (!isObject(overlay)) return null;
  const out = {};
  if (typeof overlay.kind === 'string' && /^[A-Za-z0-9._-]{1,64}$/.test(overlay.kind)) {
    out.kind = overlay.kind;
  }
  for (const key of ['notNationwide', 'fullDomainExcluded']) {
    if (typeof overlay[key] === 'boolean') out[key] = overlay[key];
  }
  if (Array.isArray(overlay.years)) {
    out.years = [...new Set(overlay.years.filter((y) => Number.isInteger(y)))];
  }
  if (Array.isArray(overlay.levels)) {
    out.levels = [...new Set(overlay.levels.filter((lv) => LEVELS.includes(lv)))];
  }
  if (typeof overlay.compositionPlanSchema === 'string'
    && /^[A-Za-z0-9._-]{1,128}$/.test(overlay.compositionPlanSchema)) {
    out.compositionPlanSchema = overlay.compositionPlanSchema;
  }
  if (typeof overlay.contentVersion === 'number' && Number.isFinite(overlay.contentVersion)) {
    out.contentVersion = overlay.contentVersion;
  } else if (typeof overlay.contentVersion === 'string'
    && /^[A-Za-z0-9._-]{1,64}$/.test(overlay.contentVersion)) {
    out.contentVersion = overlay.contentVersion;
  }
  return out;
}

// Internal baseline digest scrubber (admin publish baseline normalization);
// public responses never include these digests.
function publicBaselineDependency(dep) {
  if (!isObject(dep)) return null;
  const out = {};
  if (typeof dep.stateSha256 === 'string' && SHA_RE.test(dep.stateSha256)) {
    out.stateSha256 = dep.stateSha256;
  }
  if (typeof dep.journalSha256 === 'string' && SHA_RE.test(dep.journalSha256)) {
    out.journalSha256 = dep.journalSha256;
  }
  return Object.keys(out).length ? out : null;
}

function contractPayload(contract) {
  if (!contract) return {};
  // Only the opaque public version and coverage contract cross the public API.
  // Internal root pins, baseline dependency digests and review watermarks stay
  // server-side; internal callers use loadNativeRootContract(env, { includePins: true }).
  return {
    rootVersion: contract.versionId,
    scope: publicScope(contract.scope),
    fullCoverage: contract.fullCoverage === true,
    partial: contract.partial === true,
    previewOnly: contract.mode === 'preview',
    nationwideForYear: contract.fullCoverage === true && contract.nationwideForYear === true,
    coverage: publicCoverage(contract.coverage),
    overlay: publicOverlay(contract.overlay),
  };
}

function errorContractView(contract) {
  if (!contract) return null;
  return {
    ...contract,
    fullCoverage: false,
    partial: true,
    nationwideForYear: false,
  };
}

function contractHeaderValue(value) {
  return String(value == null ? '' : value).replace(/[^\x21-\x7e]/g, '_');
}

function contractHeaders(contract) {
  if (!contract) return {};
  const nationwide = contract.fullCoverage === true && contract.nationwideForYear === true;
  return {
    'X-CTAmap-Root-Version': contractHeaderValue(contract.versionId),
    'X-CTAmap-Data-Scope': contractHeaderValue(publicScope(contract.scope)),
    'X-CTAmap-Full-Coverage': contract.fullCoverage ? 'true' : 'false',
    'X-CTAmap-Partial-Coverage': contract.partial ? 'true' : 'false',
    'X-CTAmap-Nationwide-For-Year': nationwide ? 'true' : 'false',
  };
}

function withContractHeaders(response, contract) {
  if (!contract) return response;
  const headers = new Headers(response.headers);
  for (const [name, value] of Object.entries(contractHeaders(contract))) headers.set(name, value);
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

function ensureScopeAllowed(contract, year, level, province) {
  if (!contract || contract.fullCoverage === true) return;
  if (contract.mode === 'phase') {
    const cov = isObject(contract.coverage) ? contract.coverage : {};
    const years = Array.isArray(cov.years) ? new Set(cov.years.map(String)) : null;
    const levels = Array.isArray(cov.levels) ? new Set(cov.levels.map(String)) : null;
    const provinces = Array.isArray(cov.provinces) ? new Set(cov.provinces.map(String)) : null;
    const scopeIds = Array.isArray(cov.scopeIds) ? new Set(cov.scopeIds.map(String)) : null;
    if ((years && !years.has(String(year))) || (levels && !levels.has(level))
      || (province !== 'all' && provinces && !provinces.has(province))) {
      fail(404, 'not_found', `当前阶段根（${contract.scope}）未声明范围 ${year}/${level}/${province}`, contract);
    }
    if (province === 'all') {
      const complete = new Set(Array.isArray(cov.completeScopeIds) ? cov.completeScopeIds.map(String) : []);
      if (level !== 'province' || !complete.has(`${year}/${level}/all`)
        || (scopeIds && !scopeIds.has(`${year}/${level}/all`))) {
        fail(409, 'partial_coverage_nationwide_unavailable',
          `当前阶段根仅声明有限可用范围（${contract.scope}），${year}/${level}/all 未经全部范围证明，已拒绝`,
          contract);
      }
      return;
    }
    const scopeId = `${year}/${level}/${province}`;
    if (scopeIds && !scopeIds.has(scopeId)) {
      fail(404, 'not_found', `当前阶段根（${contract.scope}）未声明范围 ${scopeId}`, contract);
    }
    return;
  }
  if (province === 'all') {
    fail(409, 'partial_coverage_nationwide_unavailable',
      `当前根仅声明有限局部覆盖（${contract.scope}），province=all 不宣称全国，已拒绝`,
      contract);
  }
  const cov = isObject(contract.coverage) ? contract.coverage : {};
  const scopeId = `${year}/${level}/${province}`;
  const years = Array.isArray(cov.years) ? new Set(cov.years.map(String)) : null;
  const levels = Array.isArray(cov.levels) ? new Set(cov.levels.map(String)) : null;
  const provinces = Array.isArray(cov.provinces) ? new Set(cov.provinces.map(String)) : null;
  const scopeIds = Array.isArray(cov.scopeIds) ? new Set(cov.scopeIds.map(String)) : null;
  if ((years && !years.has(String(year))) || (levels && !levels.has(level))
    || (provinces && !provinces.has(province))
    || (scopeIds && !scopeIds.has(scopeId))) {
    fail(404, 'not_found',
      `当前有限覆盖根（${contract.scope}）未声明范围 ${scopeId}，不宣称全国`,
      contract);
  }
}

function contractRootUnsupported(root, manifest, manifestSha, rootSha, versionId, reason) {
  const rootScope = typeof root.scope === 'string' ? root.scope : null;
  const manifestScope = manifest && typeof manifest.scope === 'string' ? manifest.scope : null;
  const rootOverlay = isObject(root.overlay) ? root.overlay : null;
  const manifestOverlay = manifest && isObject(manifest.overlay) ? manifest.overlay : null;
  const overlayIntent = rootScope === OVERLAY_SCOPE
    || (rootOverlay && rootOverlay.notNationwide === true)
    || manifestScope === OVERLAY_SCOPE
    || (manifestOverlay && manifestOverlay.notNationwide === true);
  const baseCoverage = isObject(root.coverage)
    ? root.coverage
    : (manifest && isObject(manifest.coverage) ? manifest.coverage : {});
  const coverage = {
    ...baseCoverage,
    mode: baseCoverage.mode || (overlayIntent ? OVERLAY_SCOPE : 'rejected-partial'),
    complete: false,
    fullCoverage: false,
    notNationwide: true,
  };
  return contractContext(root, rootSha, manifest, manifestSha, {
    mode: overlayIntent ? 'overlay' : 'rejected',
    scope: overlayIntent ? OVERLAY_SCOPE : (rootScope || manifestScope || 'unknown'),
    fullCoverage: false,
    overlay: rootOverlay || manifestOverlay || null,
    coverage,
    versionId,
  });
}

function expectedFullYearStrings() {
  const years = [];
  for (let year = FIRST_YEAR; year <= LAST_YEAR; year += 1) years.push(String(year));
  return years;
}

function approvedFullScopeRegistryShas(env) {
  const raw = env?.NATIVE_FULL_SCOPE_REGISTRY_SHA256;
  const values = Array.isArray(raw) ? raw : (typeof raw === 'string' ? raw.split(',') : []);
  const out = new Set();
  for (const item of values) {
    if (typeof item !== 'string') continue;
    const sha = item.trim().toLowerCase();
    if (SHA_RE.test(sha)) out.add(sha);
  }
  return out;
}

function parseFullScopeRegistry(registry, rootBytesLength, rootSha, errorContext) {
  const failReg = (message) =>
    fail(503, 'corrupt', `原生要素全量范围登记合同无效：${message}`,
      errorContext('full-scope-registry-invalid'));
  if (!isObject(registry) || registry.schema !== FULL_SCOPE_REGISTRY_SCHEMA) {
    failReg('schema 无效');
  }
  if (!isObject(registry.rootIndex)
    || registry.rootIndex.key !== `${PREFIX}index.json`
    || registry.rootIndex.bytes !== rootBytesLength
    || registry.rootIndex.sha256 !== rootSha) {
    failReg('未锁定根索引 bytes/SHA');
  }
  if (registry.firstYear !== FIRST_YEAR || registry.lastYear !== LAST_YEAR) {
    failReg('年份配置与现有配置不一致');
  }
  if (!Array.isArray(registry.levels) || registry.levels.length !== LEVELS.length
    || !LEVELS.every((level, index) => registry.levels[index] === level)) {
    failReg('层级配置与现有配置不一致');
  }
  const expectedYears = expectedFullYearStrings();
  if (!isObject(registry.years)) failReg('缺少 years');
  const yearKeys = Object.keys(registry.years).sort();
  if (yearKeys.length !== expectedYears.length
    || yearKeys.some((year, index) => year !== expectedYears[index])) {
    failReg('years 未覆盖现有配置全部年份');
  }
  const out = new Map();
  for (const year of expectedYears) {
    const yearInfo = registry.years[year];
    if (!isObject(yearInfo)) failReg(`${year} 年不是对象`);
    const normalized = {};
    for (const level of LEVELS) {
      const item = yearInfo[level];
      if (!isObject(item)) failReg(`${year}/${level} 缺少 scope 登记`);
      const provinceCodes = item.provinceCodes;
      const scopeKeys = item.scopeKeys;
      if (!Array.isArray(provinceCodes) || provinceCodes.length === 0
        || provinceCodes.some((code) => typeof code !== 'string' || !CODE_RE.test(code))
        || new Set(provinceCodes).size !== provinceCodes.length) {
        failReg(`${year}/${level} provinceCodes 无效`);
      }
      if (!Array.isArray(scopeKeys) || scopeKeys.length === 0
        || scopeKeys.some((scope) => typeof scope !== 'string')
        || new Set(scopeKeys).size !== scopeKeys.length) {
        failReg(`${year}/${level} scopeKeys 无效`);
      }
      const sortedCodes = [...provinceCodes].sort();
      const expectedScopes = level === 'province'
        ? [...sortedCodes, 'all'].sort()
        : [...sortedCodes];
      const sortedScopes = [...scopeKeys].sort();
      if (level === 'province' && item.allScope !== 'all') {
        failReg(`${year}/province 缺少 allScope='all' 登记`);
      }
      if (level !== 'province' && item.allScope != null) {
        failReg(`${year}/${level} 不应声明省级 allScope`);
      }
      if (sortedScopes.length !== expectedScopes.length
        || sortedScopes.some((scope, index) => scope !== expectedScopes[index])) {
        failReg(`${year}/${level} scopeKeys 与 provinceCodes/省级 all 登记不一致`);
      }
      normalized[level] = {
        provinceCodes: sortedCodes,
        scopeKeys: sortedScopes,
        allScope: level === 'province' ? 'all' : null,
      };
    }
    out.set(year, normalized);
  }
  return out;
}

async function loadFullScopeRegistry(env, bucket, manifest, rootBytesLength, rootSha, errorContext) {
  const ref = manifest.fullScopeRegistry;
  if (!isObject(ref) || ref.key !== FULL_SCOPE_REGISTRY_KEY
    || !Number.isSafeInteger(ref.bytes) || ref.bytes < 1
    || ref.bytes > MAX_SCOPE_REGISTRY_BYTES
    || typeof ref.sha256 !== 'string' || !SHA_RE.test(ref.sha256)) {
    fail(503, 'full_scope_registry_missing',
      '完整根缺少独立可信的 fullScopeRegistry 合同登记',
      errorContext('full-scope-registry-missing'));
  }
  const bytes = await readBytes(bucket, FULL_SCOPE_REGISTRY_KEY,
    MAX_SCOPE_REGISTRY_BYTES, '原生要素全量范围登记合同');
  if (bytes === null) {
    fail(503, 'full_scope_registry_missing',
      '完整根 fullScopeRegistry 合同对象缺失',
      errorContext('full-scope-registry-missing'));
  }
  if (bytes.byteLength !== ref.bytes) {
    fail(503, 'corrupt', '完整根 fullScopeRegistry 合同体积不一致',
      errorContext('full-scope-registry-bytes'));
  }
  const registrySha = await sha256Hex(bytes);
  if (registrySha !== ref.sha256) {
    fail(503, 'corrupt', '完整根 fullScopeRegistry 合同 SHA 不一致',
      errorContext('full-scope-registry-sha'));
  }
  if (!approvedFullScopeRegistryShas(env).has(registrySha)) {
    fail(503, 'full_scope_registry_unapproved',
      '完整根缺少独立批准的全量范围登记合同发布键',
      errorContext('full-scope-registry-unapproved'));
  }
  const parsed = decodeAndParse(bytes, '原生要素全量范围登记合同').data;
  const yearScopes = parseFullScopeRegistry(parsed, rootBytesLength, rootSha, errorContext);
  return { registrySha256: registrySha, yearScopes };
}

function validateFullRootBasics(root, manifest, coverage, errorContext) {
  const failFull = (message) =>
    fail(503, 'incomplete_full_coverage', message, errorContext('incomplete-full-coverage'));
  const expectedYears = expectedFullYearStrings();
  const sameYears = (value) => {
    if (!Array.isArray(value)) return false;
    const list = value.map(String);
    return list.length === expectedYears.length && list.every((year, index) => year === expectedYears[index]);
  };
  const sameLevels = (value) => {
    if (!Array.isArray(value)) return false;
    return value.length === LEVELS.length && LEVELS.every((level, index) => value[index] === level);
  };
  const checkCoverage = (value, label) => {
    if (!isObject(value)) return;
    if (value.complete === false || value.fullCoverage === false || value.notNationwide === true) {
      failFull(`${label} 声明局部/非全国覆盖，不能作为完整根`);
    }
    if (Array.isArray(value.years) && !sameYears(value.years)) {
      failFull(`${label} 年份集合未覆盖现有配置全部年份`);
    }
    if (Array.isArray(value.levels)
      && (value.levels.length !== LEVELS.length
        || !LEVELS.every((level) => value.levels.includes(level)))) {
      failFull(`${label} 层级集合未覆盖现有配置全部层级`);
    }
  };
  checkCoverage(root.coverage, '根索引 coverage');
  if (isObject(root.coverage) && isObject(manifest?.coverage)
    && stableStringify(root.coverage) !== stableStringify(manifest.coverage)) {
    fail(503, 'corrupt', '根索引与总清单 coverage 标记不一致',
      errorContext('coverage-mismatch'));
  }
  checkCoverage(manifest?.coverage, '总清单 coverage');
  if (!sameYears(Object.keys(root.years || {}).sort())) {
    failFull('完整根必须登记现有配置全部年份索引，不能将有限年份样本标为全国');
  }
  if (!sameYears(manifest.years)) {
    failFull('完整根总清单 years 未覆盖现有配置全部年份');
  }
  if (!sameLevels(manifest.levels)) {
    failFull('完整根总清单 levels 未覆盖现有配置全部层级');
  }
  if (!Array.isArray(manifest.files) || manifest.files.length === 0) {
    failFull('完整根总清单缺少 files 索引登记');
  }
  const registered = new Map();
  let totalBytes = 0;
  let shardCount = 0;
  let scopeCount = 0;
  for (const file of manifest.files) {
    if (!isObject(file) || typeof file.key !== 'string' || !file.key.startsWith(PREFIX)
      || !Number.isSafeInteger(file.bytes) || file.bytes < 1
      || typeof file.sha256 !== 'string' || !SHA_RE.test(file.sha256)
      || registered.has(file.key)) {
      failFull('完整根总清单 files 登记无效或重复');
    }
    registered.set(file.key, file);
    totalBytes += file.bytes;
    if (file.key.includes('/shards/') || file.key.includes('/chunks/')) shardCount += 1;
    if (file.key.includes('/scopes/')) scopeCount += 1;
  }
  if (manifest.shardCount !== shardCount || manifest.scopeCount !== scopeCount
    || manifest.totalBytes !== totalBytes) {
    failFull('完整根总清单 shardCount/scopeCount/totalBytes 与 files 登记不一致');
  }
  const rootKey = `${PREFIX}index.json`;
  const rootRecord = registered.get(rootKey);
  if (!rootRecord || rootRecord.bytes !== manifest.entryIndex.bytes
    || rootRecord.sha256 !== manifest.entryIndex.sha256) {
    failFull('完整根总清单 files 缺少根索引登记');
  }
  for (const year of expectedYears) {
    const entry = root.years[year];
    const yearKey = `${PREFIX}index/${year}.json`;
    if (!isObject(entry) || entry.key !== yearKey
      || !Number.isSafeInteger(entry.bytes) || entry.bytes < 1
      || entry.bytes > NATIVE_FEATURE_LIMITS.maxYearIndexBytes
      || typeof entry.sha256 !== 'string' || !SHA_RE.test(entry.sha256)) {
      failFull('完整根年份索引登记无效');
    }
    const record = registered.get(yearKey);
    if (!record || record.bytes !== entry.bytes || record.sha256 !== entry.sha256) {
      failFull('完整根总清单 files 未按实际索引登记年份索引');
    }
  }
  return registered;
}

function assertFullScopeRegistration(registered, scopeRegistry, errorContext) {
  const failFull = (message) =>
    fail(503, 'incomplete_full_coverage', message, errorContext('incomplete-full-coverage'));
  const layerPatterns = [
    /^native-features\/shards\/([0-9]{4})\/(province|prefecture|county)\/([^/]+)\.json$/,
    /^native-features\/chunks\/([0-9]{4})\/(province|prefecture|county)\/([^/]+)\/[0-9]+\.json$/,
    /^native-features\/scopes\/([0-9]{4})\/(province|prefecture|county)\/([^/]+)\.json$/,
  ];
  const registeredScopes = new Set();
  for (const key of registered.keys()) {
    for (const pattern of layerPatterns) {
      const match = pattern.exec(key);
      if (!match) continue;
      registeredScopes.add(`${match[1]}/${match[2]}/${match[3]}`);
      break;
    }
  }
  for (const [year, levelsMap] of scopeRegistry.entries()) {
    for (const level of LEVELS) {
      const info = levelsMap[level];
      for (const scope of info.scopeKeys) {
        if (!registeredScopes.has(`${year}/${level}/${scope}`)) {
          failFull(`完整根总清单未登记 ${year}/${level}/${scope} 层对象，不能声称全国完整`);
        }
      }
    }
  }
}

function verifyYearIndexAgainstScopeRegistry(contract, year, yearIndex) {
  const failYear = (message) => {
    fail(503, 'year_scope_registry_mismatch', message,
      errorContractView(contract));
  };
  const scopeRegistry = contract._scopeRegistry;
  if (!scopeRegistry) failYear('完整根缺少独立 fullScopeRegistry 合同');
  const yearInfo = scopeRegistry.get(String(year));
  if (!yearInfo) failYear(`完整根独立范围登记合同缺少 ${year} 年`);
  const registered = contract._registeredFiles || new Map();
  const levels = yearIndex.levels;
  for (const level of LEVELS) {
    const expected = yearInfo[level];
    if (!expected) failYear(`完整根 ${year} 年缺少 ${level} 层登记`);
    const entries = isObject(levels[level]) ? levels[level] : null;
    if (!entries) failYear(`完整根 ${year} 年索引缺少 ${level} 层`);
    const actualKeys = Object.keys(entries).sort();
    if (actualKeys.length !== expected.scopeKeys.length
      || actualKeys.some((key, index) => key !== expected.scopeKeys[index])) {
      failYear(`${year}/${level} 年索引范围与独立范围登记合同不一致`);
    }
    if (level === 'province' && !hasOwn(entries, 'all')) {
      failYear(`完整根 ${year} 年省级索引缺少 all 登记`);
    }
    if (level !== 'province' && hasOwn(entries, 'all')) {
      failYear(`${year}/${level} 年索引不应以 all 冒充省级范围`);
    }
    for (const scope of expected.scopeKeys) {
      let parsed;
      try {
        parsed = parseEntry(entries[scope], year, level, scope);
      } catch {
        failYear(`${year}/${level}/${scope} 年索引条目无效`);
      }
      const single = parsed.kind === 'single';
      const topKey = single ? parsed.key : parsed.manifest.key;
      const topBytes = single ? parsed.bytes : parsed.manifest.bytes;
      const topSha = single ? parsed.sha256 : parsed.manifest.sha256;
      const record = registered.get(topKey);
      if (!record || record.bytes !== topBytes || record.sha256 !== topSha) {
        failYear(`${year}/${level}/${scope} 年索引条目未按总清单登记`);
      }
    }
  }
  contract.nationwideForYear = true;
}

function phaseRootConfig(env) {
  const rawSha = typeof env?.NATIVE_FEATURES_PHASE_ROOT_SHA256 === 'string'
    ? env.NATIVE_FEATURES_PHASE_ROOT_SHA256.trim().toLowerCase() : '';
  const rawKey = typeof env?.NATIVE_FEATURES_PHASE_ROOT_KEY === 'string'
    ? env.NATIVE_FEATURES_PHASE_ROOT_KEY.trim() : '';
  if (!rawSha) {
    if (rawKey) fail(503, 'phase_root_unconfigured', '阶段根配置缺少 NATIVE_FEATURES_PHASE_ROOT_SHA256');
    return null;
  }
  if (!SHA_RE.test(rawSha)) fail(503, 'phase_root_unconfigured', 'NATIVE_FEATURES_PHASE_ROOT_SHA256 无效');
  const key = rawKey || PHASE_ROOT_DEFAULT_KEY;
  if (!PHASE_ROOT_KEY_RE.test(key)) fail(503, 'phase_root_unconfigured', '阶段根 key 不在白名单');
  return { key, sha256: rawSha };
}

function parsePhaseRootDocument(doc, phaseKey, phaseSha) {
  const failPhase = (message) => fail(503, 'phase_root_corrupt', `原生要素阶段根无效：${message}`);
  if (!isObject(doc)) failPhase('根不是对象');
  validateHeader(doc, '原生要素阶段根');
  if (doc.schema !== PHASE_ROOT_SCHEMA) failPhase('schema 无效');
  if (typeof doc.phase !== 'string' || !/^[A-Za-z0-9._-]{1,128}$/.test(doc.phase)) failPhase('phase 标识无效');
  const scope = publicScope(doc.scope);
  if (scope === 'unknown') failPhase('scope 无效');
  const year = doc.year;
  if (!Number.isInteger(year) || year < FIRST_YEAR || year > LAST_YEAR) failPhase('year 无效');
  const yi = doc.yearIndex;
  if (!isObject(yi) || yi.key !== `${PREFIX}index/${year}.json`
    || !Number.isSafeInteger(yi.bytes) || yi.bytes < 1 || yi.bytes > NATIVE_FEATURE_LIMITS.maxYearIndexBytes
    || typeof yi.sha256 !== 'string' || !SHA_RE.test(yi.sha256)) failPhase('yearIndex 锁定无效');
  if (!isObject(doc.coverage)) failPhase('缺少 coverage');
  const cov = doc.coverage;
  if (cov.complete === true || cov.fullCoverage === true || cov.notNationwide === false) {
    failPhase('coverage 不能自称完整或全时段');
  }
  if (!Array.isArray(cov.years) || cov.years.length !== 1 || cov.years[0] !== year) {
    failPhase('coverage.years 必须仅绑定当前已验年份');
  }
  if (!Array.isArray(cov.levels) || cov.levels.length === 0
    || !cov.levels.every((lv) => LEVELS.includes(lv)) || new Set(cov.levels).size !== cov.levels.length) {
    failPhase('coverage.levels 无效');
  }
  const provinces = cov.provinces;
  if (!Array.isArray(provinces) || provinces.some((c) => typeof c !== 'string' || !CODE_RE.test(c))
    || new Set(provinces).size !== provinces.length) failPhase('coverage.provinces 无效');
  const scopeIds = cov.scopeIds;
  if (!Array.isArray(scopeIds) || scopeIds.length === 0
    || scopeIds.some((id) => typeof id !== 'string' || !PHASE_SCOPE_ID_RE.test(id) || !id.startsWith(`${year}/`))
    || new Set(scopeIds).size !== scopeIds.length) failPhase('coverage.scopeIds 无效');
  const completeScopeIds = doc.completeScopeIds === undefined ? [] : doc.completeScopeIds;
  if (!Array.isArray(completeScopeIds)
    || completeScopeIds.some((id) => typeof id !== 'string' || !/^[0-9]{4}\/province\/all$/.test(id)
      || !id.startsWith(`${year}/`) || !scopeIds.includes(id))
    || new Set(completeScopeIds).size !== completeScopeIds.length) failPhase('completeScopeIds 无效');
  if (completeScopeIds.length > 0 && !cov.levels.includes('province')) failPhase('completeScopeIds 需要 province 层');
  const normalizedCoverage = {
    mode: typeof cov.mode === 'string' && /^[A-Za-z0-9._-]{1,64}$/.test(cov.mode) ? cov.mode : scope,
    complete: false,
    fullCoverage: false,
    notNationwide: true,
    years: [year],
    levels: [...cov.levels],
    provinces: [...provinces],
    scopeIds: [...scopeIds],
    completeScopeIds: [...completeScopeIds],
  };
  const root = {
    schemaVersion: 1,
    format: FORMAT,
    precision: 'native',
    simplified: false,
    version: doc.phase,
    scope,
    previewOnly: false,
    complete: false,
    coverage: normalizedCoverage,
    years: { [String(year)]: { key: yi.key, bytes: yi.bytes, sha256: yi.sha256 } },
  };
  return { root, scope, coverage: normalizedCoverage, phase: doc.phase, year, phaseKey, phaseSha };
}

async function loadPhaseRootContract(env, config) {
  const bucket = bucketOf(env);
  const bytes = await readBytes(bucket, config.key, MAX_PHASE_ROOT_BYTES, '原生要素阶段根');
  if (bytes === null) fail(503, 'phase_root_missing', '原生要素阶段根对象缺失');
  const actualSha = await sha256Hex(bytes);
  if (actualSha !== config.sha256) fail(503, 'phase_root_corrupt', '原生要素阶段根 SHA 与配置 pin 不一致');
  const parsed = decodeAndParse(bytes, '原生要素阶段根').data;
  const info = parsePhaseRootDocument(parsed, config.key, actualSha);
  const versionId = await sha256Hex(new TextEncoder().encode(`phase:${actualSha}`));
  const context = contractContext(info.root, actualSha, null, null, {
    mode: 'phase',
    scope: info.scope,
    fullCoverage: false,
    overlay: null,
    coverage: info.coverage,
    versionId,
  });
  context.rootIndexKey = config.key;
  context._root = info.root;
  context._phase = {
    phase: info.phase,
    year: info.year,
    completeScopeIds: info.coverage.completeScopeIds,
    phaseRootKey: config.key,
    phaseRootSha256: actualSha,
  };
  return { contract: context, root: info.root };
}

// ---- Isolate-level root-contract memo --------------------------------------
// Reading, parsing and SHA-verifying the root index + manifest + full-scope
// registry is a fixed per-request cost (the manifest alone is ~1.75 MB) that
// repeatedly exceeded the free Workers CPU budget. The memo below is guarded by
// R2 object *metadata* (etag/size/version/uploaded) pinned per bucket, so a
// republished root/manifest/registry always misses and is re-verified from
// bytes; a short TTL additionally bounds any metadata staleness.
//
// Fail-closed rules: entries are only written after the uncached loader fully
// validated the root (header, double lock, coverage, scope registry). Any thrown
// validation error leaves no entry. When the bucket has no head() (for example
// the local test fakes) metadata cannot be compared and the memo is bypassed
// entirely, so behaviour and R2 read counts are unchanged there.
//
// The cached value holds only the immutable base contract; each request receives
// a shallow copy so per-request fields (updateState/versionId/nationwideForYear)
// never leak between concurrent requests. Nested objects (root, coverage,
// overlay, scope registry, registered files) are treated as read-only.
const ROOT_CONTRACT_MEMO = new WeakMap();
const ROOT_CONTRACT_MEMO_TTL_MS = 60 * 1000;

// budgetedEnv wraps env.DATA in a fresh object per request; unwrap to the
// underlying binding so identical storage always maps to the same memo entry.
function memoBucketOf(bucket) {
  if (!bucket || typeof bucket !== 'object') return null;
  return bucket.__ctamapRootBucket || bucket;
}

async function rootMetadataSignature(bucket, phaseConfig, approvals) {
  if (!bucket || typeof bucket !== 'object' || typeof bucket.head !== 'function') return null;
  const parts = [];
  if (phaseConfig !== null) {
    parts.push(`phase:${phaseConfig.key}:${phaseConfig.sha256}`);
  } else {
    parts.push(`full:approvals:${[...approvals].sort().join(',')}`);
  }
  const keys = phaseConfig !== null
    ? [phaseConfig.key]
    : [`${PREFIX}index.json`, MANIFEST_KEY, FULL_SCOPE_REGISTRY_KEY];
  try {
    // Probe every object concurrently so the memo check costs one round trip.
    const heads = await Promise.all(keys.map(async (key) => {
      const object = await bucket.head(key);
      if (object === null || object === undefined) return `${key}=null`;
      const etag = typeof object.etag === 'string' ? object.etag : '';
      const version = typeof object.version === 'string' ? object.version : '';
      const size = Number.isSafeInteger(object.size) ? object.size : '';
      let uploaded = '';
      if (object.uploaded instanceof Date) uploaded = object.uploaded.getTime();
      else if (typeof object.uploaded === 'string') uploaded = object.uploaded;
      return `${key}=${etag}/${version}/${size}/${uploaded}`;
    }));
    for (const part of heads) parts.push(part);
  } catch {
    // Metadata probes are best-effort: an error simply disables the memo for
    // this request and the normal (fully verified) load path runs instead.
    return null;
  }
  return parts.join('|');
}

async function loadBaseRootContract(env) {
  const phaseConfig = phaseRootConfig(env);
  const bucket = bucketOf(env);
  const approvals = phaseConfig === null ? approvedFullScopeRegistryShas(env) : new Set();
  const signature = await rootMetadataSignature(bucket, phaseConfig, approvals);
  const memoKey = signature === null ? null : memoBucketOf(bucket);
  const now = Date.now();
  if (memoKey) {
    const entry = ROOT_CONTRACT_MEMO.get(memoKey);
    if (entry && entry.signature === signature && now - entry.at < ROOT_CONTRACT_MEMO_TTL_MS) {
      return { contract: { ...entry.contract }, root: entry.root };
    }
  }
  let loaded;
  try {
    loaded = phaseConfig !== null
      ? await loadPhaseRootContract(env, phaseConfig)
      : await loadBaseRootContractUncached(env);
  } catch (error) {
    // Any verification failure drops the cached entry so a subsequent request
    // can never fall back to a previously validated snapshot.
    if (memoKey) ROOT_CONTRACT_MEMO.delete(memoKey);
    throw error;
  }
  if (memoKey) {
    ROOT_CONTRACT_MEMO.set(memoKey, {
      signature,
      at: now,
      contract: { ...loaded.contract },
      root: loaded.root,
    });
  }
  return loaded;
}

async function loadBaseRootContractUncached(env) {
  const bucket = bucketOf(env);
  const rootBytes = await readBytes(bucket, `${PREFIX}index.json`,
    NATIVE_FEATURE_LIMITS.maxIndexBytes, '原生要素索引');
  if (rootBytes === null) fail(404, 'not_built', '原生要素数据尚未构建');
  const rootParsed = decodeAndParse(rootBytes, '原生要素索引');
  const root = rootParsed.data;
  validateHeader(root, '原生要素索引');
  if (!isObject(root.years)) fail(503, 'corrupt', '原生要素索引无效');
  const rootSha = await sha256Hex(rootBytes);

  const manifestBytes = await readBytes(bucket, MANIFEST_KEY,
    MAX_MANIFEST_BYTES, '原生要素总清单');
  let manifest = null;
  let manifestSha = null;
  if (manifestBytes !== null) {
    manifest = decodeAndParse(manifestBytes, '原生要素总清单').data;
    manifestSha = await sha256Hex(manifestBytes);
  }
  const versionId = await sha256Hex(new TextEncoder().encode(
    manifestBytes !== null
      ? `manifest:${manifestSha}:root:${rootSha}`
      : `root:${rootSha}`,
  ));
  const errorContext = (reason) => contractRootUnsupported(
    root, manifest, manifestSha, rootSha, versionId, reason,
  );

  if (manifestBytes !== null) {
    try {
      validateHeader(manifest, '原生要素总清单');
    } catch {
      fail(503, 'corrupt', '原生要素总清单无效', errorContext('invalid-manifest-header'));
    }
    if (!isObject(manifest.entryIndex)
      || manifest.entryIndex.key !== `${PREFIX}index.json`
      || manifest.entryIndex.bytes !== rootBytes.byteLength
      || manifest.entryIndex.sha256 !== rootSha) {
      fail(503, 'corrupt', '原生要素总清单与根索引双锁不一致',
        errorContext('entry-index-mismatch'));
    }
    const rootScope = typeof root.scope === 'string' ? root.scope : null;
    const rootFull = typeof root.fullCoverage === 'boolean' ? root.fullCoverage : null;
    const manifestScope = typeof manifest.scope === 'string' ? manifest.scope : null;
    const manifestFull = typeof manifest.fullCoverage === 'boolean' ? manifest.fullCoverage : null;
    if (rootScope === null || rootFull === null || manifestScope === null || manifestFull === null) {
      fail(503, 'corrupt', '根索引与总清单缺少 scope/fullCoverage 双标记',
        errorContext('missing-scope-marker'));
    }
    if (rootScope !== manifestScope || rootFull !== manifestFull) {
      fail(503, 'corrupt', '根索引与总清单 scope/fullCoverage 标记不一致',
        errorContext('scope-mismatch'));
    }
    const rootOverlay = root.overlay === undefined ? null : root.overlay;
    const manifestOverlay = manifest.overlay === undefined ? null : manifest.overlay;
    if (stableStringify(rootOverlay) !== stableStringify(manifestOverlay)) {
      fail(503, 'corrupt', '根索引与总清单 overlay 标记不一致',
        errorContext('overlay-mismatch'));
    }
    if (rootScope === OVERLAY_SCOPE) {
      if (rootFull !== false || !isObject(rootOverlay)
        || rootOverlay.notNationwide !== true) {
        fail(503, 'corrupt', 'overlay 根标记必须声明 fullCoverage=false/notNationwide=true',
          errorContext('overlay-marker-invalid'));
      }
      const dep = manifest.baselineDependency;
      if (!isObject(dep)
        || typeof dep.stateSha256 !== 'string' || !SHA_RE.test(dep.stateSha256)
        || typeof dep.journalSha256 !== 'string' || !SHA_RE.test(dep.journalSha256)) {
        fail(503, 'corrupt', 'overlay 总清单缺少 baselineDependency 双摘要锁',
          errorContext('baseline-dependency-missing'));
      }
      if (isObject(manifest.coverage) && isObject(root.coverage)
        && stableStringify(manifest.coverage) !== stableStringify(root.coverage)) {
        fail(503, 'corrupt', '根索引与总清单 coverage 标记不一致',
          errorContext('coverage-mismatch'));
      }
      const coverage = deriveCoverage(root, manifest, 'overlay', rootOverlay);
      const context = contractContext(root, rootSha, manifest, manifestSha, {
        mode: 'overlay', scope: rootScope, fullCoverage: false,
        overlay: rootOverlay, coverage, versionId,
      });
      context._root = root;
      return { contract: context, root };
    }
    // A complete root carrying a manifest must explicitly declare complete
    // full coverage; an unknown non-full manifest is not silently accepted.
    if (rootFull !== true) {
      fail(503, 'corrupt', '非 overlay 总清单根必须声明 fullCoverage=true',
        errorContext('full-marker-invalid'));
    }
    if (isObject(rootOverlay) && rootOverlay.notNationwide === true) {
      fail(503, 'corrupt', '完整根不能携带 overlay notNationwide 标记',
        errorContext('full-overlay-conflict'));
    }
    const coverage = deriveCoverage(root, manifest, 'full', null);
    const registered = validateFullRootBasics(root, manifest, coverage, errorContext);
    const registryInfo = await loadFullScopeRegistry(
      env, bucket, manifest, rootBytes.byteLength, rootSha, errorContext,
    );
    assertFullScopeRegistration(registered, registryInfo.yearScopes, errorContext);
    const context = contractContext(root, rootSha, manifest, manifestSha, {
      mode: 'full', scope: rootScope, fullCoverage: true,
      overlay: null, coverage, versionId,
      fullScopeRegistrySha256: registryInfo.registrySha256,
    });
    context._root = root;
    context._scopeRegistry = registryInfo.yearScopes;
    context._registeredFiles = registered;
    return { contract: context, root };
  }

  // No manifest: overlay markers require the manifest double lock. A root that
  // explicitly claims full coverage without manifest + independent scope
  // registry is rejected; declared partial roots stay readable locally and
  // reject province=all; old manifest-less roots serve only partial local native
  // precision (never a nationwide guarantee, even with an old approval env key).
  const overlayIntent = root.scope === OVERLAY_SCOPE
    || (isObject(root.overlay) && root.overlay.notNationwide === true);
  if (overlayIntent) {
    fail(503, 'overlay_manifest_missing',
      '根索引声明 overlay 覆盖但缺少 .native-features-manifest.json 双锁',
      errorContext('manifest-missing'));
  }
  const fullClaim = root.fullCoverage === true
    || root.scope === 'full-national'
    || (typeof root.scope === 'string' && root.scope.startsWith('full-domain'));
  if (fullClaim) {
    fail(503, 'full_scope_registry_missing',
      '根索引声称完整覆盖但缺少 manifest 与独立 fullScopeRegistry 合同',
      errorContext('full-claim-without-registry'));
  }
  const previewLike = root.previewOnly === true || root.complete === false
    || (isObject(root.coverage) && (root.coverage.complete === false
      || (root.fullCoverage === false && isObject(root.coverage))));
  if (previewLike) {
    if (!isObject(root.coverage)) {
      fail(503, 'corrupt', '局部根缺少声明 coverage',
        errorContext('preview-coverage-missing'));
    }
    const coverage = deriveCoverage(root, null, 'preview', root.overlay || null);
    const context = contractContext(root, rootSha, null, null, {
      mode: 'preview',
      scope: typeof root.scope === 'string' ? root.scope : (coverage.mode || 'narrow-preview-only'),
      fullCoverage: false,
      overlay: isObject(root.overlay) ? root.overlay : null,
      coverage,
      versionId,
    });
    context._root = root;
    return { contract: context, root };
  }
  const coverage = deriveCoverage(root, null, 'legacy-local', null);
  const context = contractContext(root, rootSha, null, null, {
    mode: 'legacy-local',
    scope: 'legacy-local-only',
    fullCoverage: false,
    overlay: null,
    coverage,
    versionId,
  });
  context._root = root;
  return { contract: context, root };
}

async function loadRootContract(env, options = {}) {
  const loaded = await loadBaseRootContract(env);
  const contract = loaded.contract;
  if (contract.mode === 'phase') return loaded;
  const baseVersion = contract.versionId;
  contract.baseVersion = baseVersion;
  contract.updateState = null;
  const activation = await loadNativeUpdateActivation({
    bucket: bucketOf(env),
    baseVersion,
    explicitVersion: options.version ?? null,
    fail,
  });
  if (activation !== null) {
    contract.updateState = activation;
    const baseText = contract.manifestSha256 !== null
      ? `manifest:${contract.manifestSha256}:root:${contract.rootIndexSha256}`
      : `root:${contract.rootIndexSha256}`;
    contract.versionId = await sha256Hex(new TextEncoder().encode(
      `updates:${activation.activeVersion}:${baseText}`,
    ));
  }
  return loaded;
}

export async function loadNativeRootContract(env, options = {}) {
  const scopedEnv = budgetedEnv(env, NATIVE_FEATURE_LIMITS.maxR2Subrequests);
  const { contract } = await loadRootContract(scopedEnv);
  const payload = contractPayload(contract);
  // Internal callers (admin publish baseline normalization) may explicitly
  // request raw pins; public responses never use this option.
  if (options && options.includePins === true) {
    payload.rootIndexSha256 = contract.rootIndexSha256;
    payload.manifestSha256 = contract.manifestSha256 ?? null;
    payload.fullScopeRegistrySha256 = contract.fullScopeRegistrySha256 || null;
    payload.baselineDependency = publicBaselineDependency(contract.baselineDependency);
  }
  return payload;
}

async function loadYearIndex(env, year, contract = null) {
  if (!contract || !contract._root) {
    const loaded = await loadRootContract(env);
    contract = loaded.contract;
  }
  const root = contract._root;
  const yearKey = String(year);
  if (!hasOwn(root.years, yearKey)) {
    fail(404, 'not_found', '未找到该年份的原生要素数据', contract);
  }
  const entry = root.years[yearKey];
  const expectedKey = `${PREFIX}index/${year}.json`;
  if (!isObject(entry) || entry.key !== expectedKey
    || !Number.isSafeInteger(entry.bytes) || entry.bytes < 1
    || entry.bytes > NATIVE_FEATURE_LIMITS.maxYearIndexBytes
    || typeof entry.sha256 !== 'string' || !SHA_RE.test(entry.sha256)) {
    fail(503, 'corrupt', '原生要素索引无效', contract);
  }
  const rawBucket = bucketOf(env);
  const baseVersion = contract.baseVersion || contract.versionId;
  const bucket = makeVersionedBucket(rawBucket, baseVersion,
    env && env.NATIVE_OBJECT_CACHE);
  const updateBucket = makeVersionedBucket(rawBucket, contract.versionId,
    env && env.NATIVE_OBJECT_CACHE);
  const yearBytes = await readBytes(bucket, expectedKey,
    NATIVE_FEATURE_LIMITS.maxYearIndexBytes, '原生要素索引');
  if (yearBytes === null) fail(503, 'unavailable', '原生要素索引暂不可用', contract);
  if (yearBytes.byteLength !== entry.bytes) fail(503, 'corrupt', '原生要素索引体积不一致', contract);
  const yearSha = await sha256Hex(yearBytes);
  if (yearSha !== entry.sha256) {
    fail(503, 'corrupt', '原生要素索引校验失败', contract);
  }
  const yearIndex = decodeAndParse(yearBytes, '原生要素索引').data;
  validateHeader(yearIndex, '原生要素索引');
  if (yearIndex.year !== year || !isObject(yearIndex.levels)) {
    fail(503, 'corrupt', '原生要素索引无效', contract);
  }
  if (contract.mode === 'phase') {
    const complete = Array.isArray(contract.coverage?.completeScopeIds)
      ? contract.coverage.completeScopeIds : [];
    if (complete.includes(`${year}/province/all`)) {
      const provinceEntries = isObject(yearIndex.levels) ? yearIndex.levels.province : null;
      if (!isObject(provinceEntries) || !hasOwn(provinceEntries, 'all')) {
        fail(503, 'year_scope_registry_mismatch', '阶段根声明的全国省级范围缺少 year index all 条目', contract);
      }
      parseEntry(provinceEntries.all, year, 'province', 'all');
    }
  }
  if (contract.fullCoverage === true) {
    contract.nationwideForYear = false;
    verifyYearIndexAgainstScopeRegistry(contract, year, yearIndex);
  }
  return {
    bucket,
    updateBucket,
    levels: yearIndex.levels,
    contract,
    yearIndexPin: { key: expectedKey, bytes: yearBytes.byteLength, sha256: yearSha },
  };
}

function parseEntry(raw, year, level, province) {
  if (!isObject(raw)) fail(503, 'corrupt', '原生要素分片索引无效');
  if (hasOwn(raw, 'manifest') || !hasOwn(raw, 'key')) {
    const manifest = raw.manifest;
    const expectedManifest = `${PREFIX}scopes/${year}/${level}/${province}.json`;
    if (!isObject(manifest) || manifest.key !== expectedManifest
      || !Number.isSafeInteger(manifest.bytes) || manifest.bytes < 1
      || manifest.bytes > NATIVE_FEATURE_LIMITS.maxScopeIndexBytes
      || typeof manifest.sha256 !== 'string' || !SHA_RE.test(manifest.sha256)) {
      fail(503, 'corrupt', '原生要素范围索引无效');
    }
    if (!Number.isSafeInteger(raw.bytes) || raw.bytes < 1
      || !Number.isSafeInteger(raw.features) || raw.features < 0
      || !Number.isSafeInteger(raw.chunks) || raw.chunks < 1) {
      fail(503, 'corrupt', '原生要素范围索引无效');
    }
    if (raw.chunks > NATIVE_FEATURE_LIMITS.maxScopeChunks) {
      fail(413, 'too_large', '原生要素分片数量过多');
    }
    return {
      kind: 'chunked',
      province,
      manifest: {
        key: expectedManifest, bytes: manifest.bytes, sha256: manifest.sha256,
      },
      bytes: raw.bytes,
      features: raw.features,
      chunks: raw.chunks,
      catalogueOnlyIds: normalizeCatalogueIds(raw.catalogueOnlyIds),
    };
  }
  const expectedKey = `${PREFIX}shards/${year}/${level}/${province}.json`;
  if (raw.key !== expectedKey) fail(503, 'corrupt', '原生要素分片路径无效');
  if (!Number.isSafeInteger(raw.bytes) || raw.bytes < 1) {
    fail(503, 'corrupt', '原生要素分片索引无效');
  }
  if (raw.bytes > NATIVE_FEATURE_LIMITS.maxShardBytes) {
    fail(413, 'too_large', '原生要素分片体积过大');
  }
  if (typeof raw.sha256 !== 'string' || !SHA_RE.test(raw.sha256)) {
    fail(503, 'corrupt', '原生要素分片索引无效');
  }
  let features = null;
  if (raw.features !== undefined) {
    if (!Number.isSafeInteger(raw.features) || raw.features < 0) {
      fail(503, 'corrupt', '原生要素分片索引无效');
    }
    if (raw.features > NATIVE_FEATURE_LIMITS.maxShardFeatures) {
      fail(413, 'too_large', '原生要素分片数量过大');
    }
    features = raw.features;
  }
  return {
    kind: 'single', province, key: expectedKey, bytes: raw.bytes, sha256: raw.sha256,
    features, catalogueOnlyIds: normalizeCatalogueIds(raw.catalogueOnlyIds),
  };
}

function parseChunkEntry(raw, year, level, province, index) {
  if (!isObject(raw)) fail(503, 'corrupt', '原生要素细块索引无效');
  const expectedKey = `${PREFIX}chunks/${year}/${level}/${province}/${index}.json`;
  if (raw.key !== expectedKey
    || !Number.isSafeInteger(raw.bytes) || raw.bytes < 1
    || typeof raw.sha256 !== 'string' || !SHA_RE.test(raw.sha256)) {
    fail(503, 'corrupt', '原生要素细块索引无效');
  }
  let features = null;
  if (raw.features !== undefined) {
    if (!Number.isSafeInteger(raw.features) || raw.features < 0) {
      fail(503, 'corrupt', '原生要素细块索引无效');
    }
    features = raw.features;
  }
  return {
    key: expectedKey,
    bytes: raw.bytes,
    sha256: raw.sha256,
    features,
    oversized: raw.bytes > NATIVE_FEATURE_LIMITS.maxChunkBytes,
  };
}

function selectScope(levels, year, level, province) {
  const entries = levels[level];
  if (!isObject(entries)) fail(404, 'not_found', '未找到对应原生要素数据');
  if (level === 'province') {
    if (province === 'all') {
      if (!hasOwn(entries, 'all')) fail(404, 'not_found', '未找到对应原生要素数据');
      return {
        kind: 'single',
        entry: parseEntry(entries.all, year, level, 'all'),
        filterProvince: null,
      };
    }
    if (hasOwn(entries, province)) {
      return {
        kind: 'single',
        entry: parseEntry(entries[province], year, level, province),
        filterProvince: null,
      };
    }
    if (hasOwn(entries, 'all')) {
      return {
        kind: 'single',
        entry: parseEntry(entries.all, year, level, 'all'),
        filterProvince: province,
      };
    }
    fail(404, 'not_found', '未找到对应原生要素数据');
  }
  if (province === 'all') {
    if (hasOwn(entries, 'all')) {
      return {
        kind: 'single',
        entry: parseEntry(entries.all, year, level, 'all'),
        filterProvince: null,
      };
    }
    const codes = Object.keys(entries).filter((code) => CODE_RE.test(code)).sort();
    if (codes.length === 0) fail(404, 'not_found', '未找到对应原生要素数据');
    if (codes.length > NATIVE_FEATURE_LIMITS.maxMergeShards) {
      fail(413, 'too_large', '原生要素合并分片数量过大');
    }
    const list = codes.map((code) => parseEntry(entries[code], year, level, code));
    let totalBytes = 0;
    let totalFeatures = 0;
    for (const item of list) {
      totalBytes += item.bytes;
      if (totalBytes > NATIVE_FEATURE_LIMITS.maxMergeBytes) {
        fail(413, 'too_large', '原生要素合并体积过大');
      }
      if (item.features !== null) {
        totalFeatures += item.features;
        if (totalFeatures > NATIVE_FEATURE_LIMITS.maxMergeFeatures) {
          fail(413, 'too_large', '原生要素合并数量过大');
        }
      }
    }
    return { kind: 'merge', entries: list, filterProvince: null };
  }
  if (!hasOwn(entries, province)) fail(404, 'not_found', '未找到对应原生要素数据');
  return {
    kind: 'single',
    entry: parseEntry(entries[province], year, level, province),
    filterProvince: null,
  };
}

async function readShard(bucket, entry) {
  const bytes = await readBytes(bucket, entry.key,
    NATIVE_FEATURE_LIMITS.maxShardBytes, '原生要素分片');
  if (bytes === null) fail(404, 'not_found', '未找到对应原生要素数据');
  if (bytes.byteLength !== entry.bytes) fail(503, 'corrupt', '原生要素分片体积不一致');
  if (await sha256Hex(bytes) !== entry.sha256) {
    fail(503, 'corrupt', '原生要素分片校验失败');
  }
  const parsed = decodeAndParse(bytes, '原生要素分片');
  if (!isObject(parsed.data) || parsed.data.type !== 'FeatureCollection'
    || !Array.isArray(parsed.data.features)) {
    fail(503, 'corrupt', '原生要素分片格式无效');
  }
  if (parsed.data.features.length > NATIVE_FEATURE_LIMITS.maxShardFeatures) {
    fail(413, 'too_large', '原生要素分片数量过大');
  }
  if (entry.features !== null && parsed.data.features.length !== entry.features) {
    fail(503, 'corrupt', '原生要素分片数量不一致');
  }
  return parsed;
}

async function readChunk(bucket, chunk) {
  if (chunk.oversized) fail(413, 'too_large', '原生要素细块体积过大');
  const bytes = await readBytes(bucket, chunk.key,
    NATIVE_FEATURE_LIMITS.maxChunkBytes, '原生要素细块');
  if (bytes === null) fail(404, 'not_found', '未找到对应原生要素数据');
  if (bytes.byteLength !== chunk.bytes) fail(503, 'corrupt', '原生要素细块体积不一致');
  if (await sha256Hex(bytes) !== chunk.sha256) {
    fail(503, 'corrupt', '原生要素细块校验失败');
  }
  const parsed = decodeAndParse(bytes, '原生要素细块');
  if (!isObject(parsed.data) || parsed.data.type !== 'FeatureCollection'
    || !Array.isArray(parsed.data.features)) {
    fail(503, 'corrupt', '原生要素细块格式无效');
  }
  if (parsed.data.features.length > NATIVE_FEATURE_LIMITS.maxShardFeatures) {
    fail(413, 'too_large', '原生要素细块数量过大');
  }
  if (chunk.features !== null && parsed.data.features.length !== chunk.features) {
    fail(503, 'corrupt', '原生要素细块数量不一致');
  }
  return parsed;
}

async function readScopeManifest(bucket, year, level, province, entry) {
  const bytes = await readBytes(bucket, entry.manifest.key,
    NATIVE_FEATURE_LIMITS.maxScopeIndexBytes, '原生要素范围索引');
  if (bytes === null) fail(404, 'not_found', '未找到对应原生要素数据');
  if (bytes.byteLength !== entry.manifest.bytes) {
    fail(503, 'corrupt', '原生要素范围索引体积不一致');
  }
  if (await sha256Hex(bytes) !== entry.manifest.sha256) {
    fail(503, 'corrupt', '原生要素范围索引校验失败');
  }
  const data = decodeAndParse(bytes, '原生要素范围索引').data;
  validateHeader(data, '原生要素范围索引');
  if (data.year !== year || data.level !== level || data.province !== province
    || !Array.isArray(data.chunks) || data.chunks.length !== entry.chunks
    || data.chunks.length > NATIVE_FEATURE_LIMITS.maxScopeChunks) {
    fail(503, 'corrupt', '原生要素范围索引无效');
  }
  const chunks = data.chunks.map((raw, index) =>
    parseChunkEntry(raw, year, level, province, index));
  let totalBytes = 0;
  let totalFeatures = 0;
  let completeCounts = true;
  for (const chunk of chunks) {
    totalBytes += chunk.bytes;
    if (chunk.features === null) completeCounts = false;
    else totalFeatures += chunk.features;
  }
  if (totalBytes !== entry.bytes) fail(503, 'corrupt', '原生要素范围索引无效');
  if (completeCounts && totalFeatures !== entry.features) {
    fail(503, 'corrupt', '原生要素范围索引无效');
  }
  let featureChunks = null;
  if (hasOwn(data, 'featureChunks')) {
    if (!isObject(data.featureChunks)) fail(503, 'corrupt', '原生要素范围索引无效');
    featureChunks = new Map();
    for (const [featureId, index] of Object.entries(data.featureChunks)) {
      if (typeof featureId !== 'string' || featureId.length === 0
        || featureId.length > NATIVE_FEATURE_LIMITS.maxFeatureIdLength
        || /[\x00-\x1f\x7f]/.test(featureId)
        || !Number.isSafeInteger(index) || index < 0 || index >= chunks.length) {
        fail(503, 'corrupt', '原生要素范围索引无效');
      }
      featureChunks.set(featureId, index);
    }
  }
  const catalogueOnlyIds = hasOwn(data, 'catalogueOnlyIds')
    ? normalizeCatalogueIds(data.catalogueOnlyIds)
    : normalizeCatalogueIds(entry.catalogueOnlyIds);
  return { chunks, featureChunks, totalBytes, totalFeatures, catalogueOnlyIds };
}

function featureIsPure(raw) {
  if (!isObject(raw)) return false;
  const topKeys = Object.keys(raw);
  if (topKeys.length !== 3 || !hasOwn(raw, 'type') || !hasOwn(raw, 'properties')
    || !hasOwn(raw, 'geometry')) return false;
  if (raw.type !== 'Feature' || !isObject(raw.properties)) return false;
  const propKeys = Object.keys(raw.properties);
  if (propKeys.length !== PUBLIC_FIELDS.length) return false;
  for (const field of PUBLIC_FIELDS) {
    if (!hasOwn(raw.properties, field)) return false;
  }
  if (raw.geometry === null) return true;
  if (!isObject(raw.geometry)) return false;
  const geomKeys = Object.keys(raw.geometry);
  if (geomKeys.length !== 2 || !hasOwn(raw.geometry, 'type')
    || !hasOwn(raw.geometry, 'coordinates')) return false;
  return true;
}

function pureFeature(raw, label) {
  if (!isObject(raw) || raw.type !== 'Feature' || !isObject(raw.properties)) {
    fail(503, 'corrupt', `${label}要素格式无效`);
  }
  if (!hasOwn(raw, 'geometry')) fail(503, 'corrupt', `${label}要素缺少几何字段`);
  const source = raw.properties;
  const featureId = source.featureId;
  if (typeof featureId !== 'string' || featureId.length === 0
    || featureId.length > NATIVE_FEATURE_LIMITS.maxFeatureIdLength
    || /[\x00-\x1f\x7f]/.test(featureId)) {
    fail(503, 'corrupt', `${label}要素标识无效`);
  }
  const properties = {};
  for (const field of PUBLIC_FIELDS) {
    if (hasOwn(source, field)) properties[field] = source[field];
  }
  let geometry = null;
  if (raw.geometry !== null) {
    const sourceGeometry = raw.geometry;
    if (!isObject(sourceGeometry)
      || (sourceGeometry.type !== 'Polygon' && sourceGeometry.type !== 'MultiPolygon')
      || !Array.isArray(sourceGeometry.coordinates)) {
      fail(503, 'corrupt', `${label}要素几何无效`);
    }
    geometry = { type: sourceGeometry.type, coordinates: sourceGeometry.coordinates };
  }
  return { type: 'Feature', properties, geometry };
}

function selectFeatures(data, options, year, level) {
  const selected = [];
  let pure = true;
  for (const raw of data.features) {
    if (!featureIsPure(raw)) pure = false;
    const feature = pureFeature(raw, '原生要素分片');
    if (options.featureId !== null && feature.properties.featureId !== options.featureId) continue;
    if (options.filterProvince !== null
      && feature.properties.provinceCode !== options.filterProvince) continue;
    selected.push(feature);
  }
  return { selected, pure };
}

async function loadScopeEntry(bucket, year, level, entry, options) {
  if (entry.kind === 'single') {
    const parsed = await readShard(bucket, entry);
    const { selected, pure } = selectFeatures(parsed.data, options, year, level);
    const unfiltered = options.featureId === null && options.filterProvince === null;
    return {
      features: selected,
      rawText: unfiltered && pure ? parsed.text : null,
      catalogueOnlyIds: filterCatalogueIds(entry.catalogueOnlyIds, selected),
    };
  }
  if (options.featureId === null
    && (entry.bytes > NATIVE_FEATURE_LIMITS.maxStreamBytes
      || entry.features > NATIVE_FEATURE_LIMITS.maxMergeFeatures)) {
    fail(413, 'too_large', '原生要素范围体积过大');
  }
  const manifest = await readScopeManifest(bucket, year, level, entry.province, entry);
  if (options.featureId !== null && manifest.featureChunks !== null) {
    const index = manifest.featureChunks.get(options.featureId);
    if (index === undefined) return { features: [], rawText: null, catalogueOnlyIds: [] };
    const parsed = await readChunk(bucket, manifest.chunks[index]);
    const { selected } = selectFeatures(parsed.data, options, year, level);
    return {
      features: selected, rawText: null,
      catalogueOnlyIds: filterCatalogueIds(manifest.catalogueOnlyIds, selected),
    };
  }
  if (entry.bytes > NATIVE_FEATURE_LIMITS.maxStreamBytes
    || entry.features > NATIVE_FEATURE_LIMITS.maxMergeFeatures) {
    fail(413, 'too_large', '原生要素范围体积过大');
  }
  const features = [];
  for (const chunk of manifest.chunks) {
    const parsed = await readChunk(bucket, chunk);
    const { selected } = selectFeatures(parsed.data, options, year, level);
    for (const feature of selected) {
      features.push(feature);
      if (features.length > NATIVE_FEATURE_LIMITS.maxMergeFeatures) {
        fail(413, 'too_large', '原生要素范围数量过大');
      }
    }
    if (options.featureId !== null && selected.length > 0) break;
  }
  return {
    features, rawText: null,
    catalogueOnlyIds: filterCatalogueIds(manifest.catalogueOnlyIds, features),
  };
}

async function resolveNativeScope(env, year, level, province, contract = null) {
  if (!contract) {
    const loaded = await loadRootContract(env);
    contract = loaded.contract;
  }
  ensureScopeAllowed(contract, year, level, province);
  const { bucket, updateBucket, levels, yearIndexPin } = await loadYearIndex(env, year, contract);
  const scope = selectScope(levels, year, level, province);
  return { bucket, updateBucket, scope, contract, yearIndexPin };
}

function makeUpdateContext(contract, updateBucket) {
  if (!contract?.updateState) return null;
  return {
    activation: contract.updateState,
    updateBucket,
    baseVersion: contract.baseVersion,
    basePins: {
      rootIndexSha256: contract.rootIndexSha256,
      manifestSha256: contract.manifestSha256,
    },
    scopeCache: new Map(),
  };
}

async function getScopeUpdates(updateContext, year, level) {
  if (!updateContext) return null;
  const key = `${year}/${level}`;
  if (updateContext.scopeCache.has(key)) return updateContext.scopeCache.get(key);
  const value = await loadNativeScopeUpdates({
    bucket: updateContext.updateBucket,
    activation: updateContext.activation,
    year,
    level,
    baseVersion: updateContext.baseVersion,
    basePins: updateContext.basePins,
    fail,
  });
  updateContext.scopeCache.set(key, value);
  return value;
}

function scopeEffectiveProvince(scope) {
  if (scope.kind === 'single') {
    if (scope.filterProvince !== null) return scope.filterProvince;
    if (scope.entry && scope.entry.province !== 'all') return scope.entry.province;
    return null;
  }
  return null;
}

function applyPatchesToFeatureList(features, patches, provinceFilter, catalogueOnlyIds) {
  if (!patches.length) {
    return {
      features,
      rawText: null,
      catalogueOnlyIds: filterCatalogueIds(catalogueOnlyIds || [], features),
    };
  }
  const applier = createNativeScopePatchApplier(patches, {
    provinceFilter,
    baseCatalogueOnlyIds: catalogueOnlyIds || [],
    fail,
  });
  const applied = [];
  for (const feature of features) {
    const next = applier.applyBaseFeature(feature);
    if (next) applied.push(next);
  }
  applied.push(...applier.finish());
  const ids = [...new Set(applier.catalogueOnlyIds())];
  return {
    features: applied,
    rawText: null,
    catalogueOnlyIds: filterCatalogueIds(ids, applied),
  };
}

function applyPatchesToBaseResult(base, patches, provinceFilter) {
  if (!patches.length) return base;
  return applyPatchesToFeatureList(
    base.features, patches, provinceFilter, base.catalogueOnlyIds || [],
  );
}

async function loadResolvedCore(bucket, year, level, scope, featureId, updateContext = null) {
  const options = { featureId, filterProvince: scope.filterProvince };
  const scopeUpdates = updateContext ? await getScopeUpdates(updateContext, year, level) : null;
  const queryProvince = scopeEffectiveProvince(scope);
  if (featureId !== null && scopeUpdates) {
    const entry = scopeUpdates.byFeature.get(featureId);
    if (entry) {
      const patch = await loadNativePatchObject({
        bucket: updateContext.updateBucket,
        entry,
        year,
        level,
        baseVersion: scopeUpdates.base && scopeUpdates.base.baseVersion,
        fail,
      });
      const selected = updateSelectPatchFeatureForProvince(patch, queryProvince);
      const selectedFeatures = selected.feature ? [selected.feature] : [];
      return {
        features: selectedFeatures,
        rawText: null,
        catalogueOnlyIds: selected.feature && patch.catalogueOnly === true ? [featureId] : [],
      };
    }
  }
  if (scope.kind === 'single') {
    const base = await loadScopeEntry(bucket, year, level, scope.entry, options);
    if (!scopeUpdates || featureId !== null) return base;
    const patches = await loadNativeScopePatches({
      bucket: updateContext.updateBucket,
      scopeUpdates,
      provinceFilter: queryProvince,
      fail,
    });
    return applyPatchesToBaseResult(base, patches, queryProvince);
  }
  const allPatches = scopeUpdates
    ? await loadNativeScopePatches({
      bucket: updateContext.updateBucket,
      scopeUpdates,
      provinceFilter: null,
      fail,
    })
    : [];
  const features = [];
  const catalogueOnlyIds = [];
  for (const entry of scope.entries) {
    const part = await loadScopeEntry(bucket, year, level, entry, options);
    let applied = part;
    if (allPatches.length) {
      const entryFilter = entry.province;
      const relevant = allPatches.filter((patch) =>
        updatePatchRelevantToProvince(patch, entryFilter));
      if (relevant.length) applied = applyPatchesToBaseResult(part, relevant, entryFilter);
    }
    for (const feature of applied.features) {
      features.push(feature);
      if (features.length > NATIVE_FEATURE_LIMITS.maxMergeFeatures) {
        fail(413, 'too_large', '原生要素合并数量过大');
      }
    }
    if (Array.isArray(applied.catalogueOnlyIds)) {
      catalogueOnlyIds.push(...applied.catalogueOnlyIds);
    }
  }
  return { features, rawText: null, catalogueOnlyIds };
}

async function loadNativeCore(env, year, level, province, featureId, contract = null, options = {}) {
  if (!contract) {
    const loaded = await loadRootContract(env);
    contract = loaded.contract;
  }
  ensureScopeAllowed(contract, year, level, province);
  const { bucket, updateBucket, scope, contract: active } = await resolveNativeScope(
    env, year, level, province, contract,
  );
  const updateContext = options.skipUpdates ? null : makeUpdateContext(active, updateBucket);
  const result = await loadResolvedCore(bucket, year, level, scope, featureId, updateContext);
  return { ...result, contract: active };
}

const STREAM_PREFIX_HEAD = '{"type":"FeatureCollection","precision":"native"';
// Whitespace-only itinerary: each streamed feature is its own newline-delimited
// line inside the same valid JSON FeatureCollection. Whole-body JSON.parse is
// unchanged; line-aware clients can validate the prefix contract and paint each
// original-precision feature as soon as it arrives.
const STREAM_SEPARATOR = new TextEncoder().encode(',\n');

function streamHeader(contract, cataloguePrefixIds = null) {
  const payload = contractPayload(contract);
  const fields = Object.keys(payload)
    .map((key) => `,${JSON.stringify(key)}:${JSON.stringify(payload[key])}`).join('');
  // Only complete, trustworthy exclusion info belongs before features. When
  // patches/filtering can change catalogue-only membership this is omitted and
  // line-aware clients keep waiting for the final tail (full response behavior).
  const catalogue = Array.isArray(cataloguePrefixIds)
    ? `,"catalogueOnlyIds":${JSON.stringify(cataloguePrefixIds)}` : '';
  return new TextEncoder().encode(`${STREAM_PREFIX_HEAD}${fields}${catalogue},"features":[\n`);
}

async function* streamChunkedScope(bucket, year, level, manifest, filterProvince, contract,
  patchApplier = null, cataloguePrefixIds = null) {
  yield streamHeader(contract, cataloguePrefixIds);
  let count = 0;
  let first = true;
  const catalogueSet = new Set(manifest.catalogueOnlyIds || []);
  const matchedCatalogue = [];
  for (const chunk of manifest.chunks) {
    const parsed = await readChunk(bucket, chunk);
    for (const raw of parsed.data.features) {
      let feature = pureFeature(raw, '原生要素细块');
      let isCatalogue;
      if (patchApplier) {
        const next = patchApplier.applyBaseFeature(feature);
        if (!next) continue;
        feature = next;
        isCatalogue = patchApplier.isCatalogueOnly(feature.properties.featureId);
      } else {
        if (filterProvince !== null
          && feature.properties.provinceCode !== filterProvince) continue;
        isCatalogue = catalogueSet.has(feature.properties.featureId);
      }
      count += 1;
      if (count > NATIVE_FEATURE_LIMITS.maxMergeFeatures) {
        fail(413, 'too_large', '原生要素范围数量过大');
      }
      if (!first) yield STREAM_SEPARATOR;
      first = false;
      const featureId = feature.properties.featureId;
      if (isCatalogue) matchedCatalogue.push(featureId);
      yield new TextEncoder().encode(JSON.stringify(feature));
    }
  }
  if (patchApplier) {
    for (const feature of patchApplier.finish()) {
      count += 1;
      if (count > NATIVE_FEATURE_LIMITS.maxMergeFeatures) {
        fail(413, 'too_large', '原生要素范围数量过大');
      }
      if (!first) yield STREAM_SEPARATOR;
      first = false;
      const featureId = feature.properties.featureId;
      if (patchApplier.isCatalogueOnly(featureId)) matchedCatalogue.push(featureId);
      yield new TextEncoder().encode(JSON.stringify(feature));
    }
  }
  const exactCatalogue = [...new Set(matchedCatalogue)].sort();
  if (Array.isArray(cataloguePrefixIds)
    && exactCatalogue.length === cataloguePrefixIds.length
    && exactCatalogue.every((id, index) => id === cataloguePrefixIds[index])) {
    yield new TextEncoder().encode('\n]}');
    return;
  }
  yield new TextEncoder().encode(
    `\n],"catalogueOnlyIds":${JSON.stringify(exactCatalogue)}}`,
  );
}

async function streamedChunkedResponse(bucket, year, level, scope, contract,
  updateContext = null, scopeUpdates = null) {
  const entry = scope.entry;
  // Validate all metadata (manifest presence, total size, every chunk's size)
  // before any body bytes are sent; the generator then reads one <=8 MiB chunk
  // at a time and enqueues its features incrementally.
  if (entry.bytes > NATIVE_FEATURE_LIMITS.maxStreamBytes) {
    fail(413, 'too_large', '原生要素范围体积过大');
  }
  if (entry.features > NATIVE_FEATURE_LIMITS.maxMergeFeatures) {
    fail(413, 'too_large', '原生要素范围数量过大');
  }
  const manifest = await readScopeManifest(bucket, year, level, entry.province, entry);
  for (const chunk of manifest.chunks) {
    if (chunk.oversized) fail(413, 'too_large', '原生要素细块体积过大');
  }
  let patchApplier = null;
  if (updateContext && scopeUpdates) {
    const filter = scopeEffectiveProvince(scope);
    const patches = await loadNativeScopePatches({
      bucket: updateContext.updateBucket,
      scopeUpdates,
      provinceFilter: filter,
      fail,
    });
    if (patches.length) {
      const patchBytes = patches.reduce((sum, patch) =>
        sum + (Number.isSafeInteger(patch.bytes) ? patch.bytes : 0), 0);
      if (entry.bytes + patchBytes > NATIVE_FEATURE_LIMITS.maxStreamBytes) {
        fail(413, 'too_large', '原生要素范围体积过大');
      }
      patchApplier = createNativeScopePatchApplier(patches, {
        provinceFilter: filter,
        baseCatalogueOnlyIds: manifest.catalogueOnlyIds || [],
        fail,
      });
    }
  }
  const cataloguePrefixIds = (!patchApplier && scope.filterProvince === null)
    ? [...new Set(manifest.catalogueOnlyIds || [])].sort()
    : null;
  const iterator = streamChunkedScope(
    bucket, year, level, manifest, scope.filterProvince, contract, patchApplier,
    cataloguePrefixIds,
  );
  let done = false;
  const source = new ReadableStream({
    async pull(controller) {
      if (done) return;
      try {
        const { value, done: finished } = await iterator.next();
        if (finished) {
          done = true;
          controller.close();
          return;
        }
        controller.enqueue(value);
      } catch (error) {
        done = true;
        controller.error(error);
      }
    },
    cancel() {
      done = true;
    },
  });
  return new Response(source, { status: 200, headers: JSON_HEADERS });
}

let topologyModulePromise = null;

function loadTopologyModule() {
  if (!topologyModulePromise) {
    topologyModulePromise = import('./topology.mjs').catch((error) => {
      topologyModulePromise = null;
      throw error;
    });
  }
  return topologyModulePromise;
}

async function topologyRows(db, year, level, province) {
  const result = await db.prepare(
    'SELECT feature_id, version FROM topology_features WHERE year=? AND level=? AND province=?',
  ).bind(year, level, province).all();
  const rows = Array.isArray(result?.results) ? result.results : [];
  for (const row of rows) {
    if (!isObject(row) || typeof row.feature_id !== 'string' || !row.feature_id
      || !Number.isSafeInteger(row.version) || row.version < 1) {
      fail(503, 'corrupt', '修订记录无效');
    }
  }
  return rows;
}

async function reviewedFeatureIds(db, year, level) {
  if (!db || typeof db.prepare !== 'function') return new Set();
  let result;
  try {
    result = await db.prepare(
      'SELECT DISTINCT feature_id FROM topology_features WHERE year=? AND level=?',
    ).bind(year, level).all();
  } catch {
    fail(503, 'unavailable', '已审修订记录暂不可用');
  }
  const rows = Array.isArray(result?.results) ? result.results : [];
  const ids = new Set();
  for (const row of rows) {
    if (isObject(row) && typeof row.feature_id === 'string' && row.feature_id) {
      ids.add(row.feature_id);
    }
  }
  return ids;
}

async function reviewedAttributePatches(db, year, level) {
  if (!db || typeof db.prepare !== 'function') return new Map();
  let result;
  try {
    result = await db.prepare(
      "SELECT feature_id, base_source, base_precision, base_root_version, base_active_version FROM reviewed_attribute_patches WHERE year=? AND level=? AND patch <> '{}'",
    ).bind(year, level).all();
  } catch (error) {
    if (/no such table/i.test(String(error))) return new Map();
    fail(503, 'unavailable', '已审属性修订记录暂不可用');
  }
  const rows = Array.isArray(result?.results) ? result.results : [];
  const rowsById = new Map();
  for (const row of rows) {
    if (isObject(row) && typeof row.feature_id === 'string' && row.feature_id) {
      rowsById.set(row.feature_id, row);
    }
  }
  return rowsById;
}

function contractActiveVersion(contract) {
  if (isObject(contract?.updateState)
    && typeof contract.updateState.activeVersion === 'string'
    && contract.updateState.activeVersion) {
    return contract.updateState.activeVersion;
  }
  if (typeof contract?.baseVersion === 'string' && contract.baseVersion) return contract.baseVersion;
  return typeof contract?.versionId === 'string' ? contract.versionId : '';
}

async function attributeOverlayApplicable(env, year, level, province) {
  const db = env?.DB;
  if (!db || typeof db.prepare !== 'function') return false;
  const nationwide = level === 'province' || province === 'all';
  const where = nationwide
    ? 'year=? AND level=?'
    : 'year=? AND level=? AND province=?';
  const params = nationwide ? [year, level] : [year, level, province];
  try {
    // Include empty {} tombstones left by an accepted-then-reverted patch so a
    // reload after withdrawal still bypasses any stale edge cache entry and
    // returns the refreshed overlay revision.
    const row = await db.prepare(
      `SELECT 1 AS present FROM reviewed_attribute_patches WHERE ${where} LIMIT 1`,
    ).bind(...params).first();
    return row !== null && row !== undefined;
  } catch (error) {
    if (/no such table/i.test(String(error))) return false;
    fail(503, 'unavailable', '已审属性修订记录暂不可用');
  }
}

async function topologyProvinces(db, year, level) {
  const result = await db.prepare(
    'SELECT DISTINCT province FROM topology_features WHERE year=? AND level=?',
  ).bind(year, level).all();
  const rows = Array.isArray(result?.results) ? result.results : [];
  const codes = new Set();
  for (const row of rows) {
    if (isObject(row) && typeof row.province === 'string' && CODE_RE.test(row.province)) {
      codes.add(row.province);
    }
  }
  return codes;
}

async function overlayApplicable(env, year, level, province) {
  const db = env?.DB;
  if (!db || typeof db.prepare !== 'function') return false;
  if (level === 'province') {
    // Province-level topology revisions (including per-province filtered reads)
    // are always keyed to the province='all' scope.
    return (await topologyRows(db, year, level, 'all')).length > 0;
  }
  if (province === 'all') return (await topologyProvinces(db, year, level)).size > 0;
  return (await topologyRows(db, year, level, province)).length > 0;
}

function cleanOverlayCollection(collection) {
  if (!isObject(collection) || collection.type !== 'FeatureCollection'
    || !Array.isArray(collection.features)) {
    fail(503, 'corrupt', '修订叠加结果无效');
  }
  return collection.features.map((feature) => pureFeature(feature, '原生要素修订'));
}

async function overlayBaseMeta(db, scope) {
  try {
    return await db.prepare(
      'SELECT precision, source, base_hash FROM topology_base_meta WHERE year=? AND level=? AND province=?',
    ).bind(scope.year, scope.level, scope.province).first();
  } catch {
    // Legacy databases may predate topology_base_meta; the base lock hash check
    // in topology.overlay still decides whether the native base matches.
    return null;
  }
}

async function overlayBaseLock(db, scope) {
  try {
    return await db.prepare(
      'SELECT base_hash FROM topology_base_locks WHERE year=? AND level=? AND province=?',
    ).bind(scope.year, scope.level, scope.province).first();
  } catch {
    return null;
  }
}

// Never overlay revisions that were bound to a simplified (legacy) base onto
// native geometry and label the result precision=native.
async function validateNativeOverlaySource(db, scope) {
  if (!db || typeof db.prepare !== 'function') return;
  const meta = await overlayBaseMeta(db, scope);
  if (meta === null || meta === undefined) return;
  if (!isObject(meta) || meta.precision !== 'native' || meta.source !== 'native_features'
    || typeof meta.base_hash !== 'string' || !SHA_RE.test(meta.base_hash)) {
    fail(409, 'conflict', '修订底图来源摘要无效，不能把旧简化修订标记为原始精度');
  }
  const lock = await overlayBaseLock(db, scope);
  if (!isObject(lock) || lock.base_hash !== meta.base_hash) {
    fail(409, 'conflict', '修订底图摘要不匹配');
  }
}

async function callOverlay(db, scope, features) {
  await validateNativeOverlaySource(db, scope);
  let topology;
  try {
    topology = await loadTopologyModule();
  } catch {
    fail(503, 'unavailable', '修订叠加暂不可用');
  }
  if (typeof topology?.overlay !== 'function') {
    fail(503, 'unavailable', '修订叠加暂不可用');
  }
  let overlaid;
  try {
    overlaid = await topology.overlay(db, scope,
      { type: 'FeatureCollection', features }, false);
  } catch (error) {
    if (error instanceof NativeFeaturesError) throw error;
    const status = Number(error?.status);
    if (status >= 400 && status < 500) {
      fail(status, status === 409 ? 'conflict' : 'invalid_request',
        error?.message || '修订叠加暂不可用');
    }
    fail(503, 'unavailable', error?.message || '修订叠加暂不可用');
  }
  return cleanOverlayCollection(overlaid);
}

async function applyReviewedOverlays(env, year, level, province, features) {
  const db = env?.DB;
  if (!db || typeof db.prepare !== 'function') return { features, reviewed: false, count: 0 };
  if (level === 'province') {
    const rows = await topologyRows(db, year, level, 'all');
    if (!rows.length) return { features, reviewed: false, count: 0 };
    const overlayed = await callOverlay(db, { year, level, province: 'all' }, features);
    return { features: overlayed, reviewed: true, count: rows.length };
  }
  if (province === 'all') {
    const codes = await topologyProvinces(db, year, level);
    if (!codes.size) return { features, reviewed: false, count: 0 };
    const groups = new Map();
    for (let index = 0; index < features.length; index += 1) {
      const code = features[index]?.properties?.provinceCode;
      if (typeof code !== 'string' || !CODE_RE.test(code)) continue;
      if (!groups.has(code)) groups.set(code, []);
      groups.get(code).push(index);
    }
    if (!groups.size) return { features, reviewed: false, count: 0 };
    let reviewed = false;
    let count = 0;
    const replaced = new Map();
    const removed = new Set();
    const extras = [];
    for (const code of [...groups.keys()].sort()) {
      if (!codes.has(code)) continue;
      const rows = await topologyRows(db, year, level, code);
      if (!rows.length) continue;
      const indexes = groups.get(code);
      const group = indexes.map((index) => features[index]);
      const scoped = await callOverlay(db, { year, level, province: code }, group);
      reviewed = true;
      count += rows.length;
      const byId = new Map();
      for (const feature of scoped) {
        const id = feature.properties.featureId;
        if (!byId.has(id)) byId.set(id, feature);
      }
      for (const index of indexes) {
        const id = features[index].properties.featureId;
        if (byId.has(id)) {
          replaced.set(index, byId.get(id));
          byId.delete(id);
        } else {
          removed.add(index);
        }
      }
      for (const feature of byId.values()) extras.push(feature);
    }
    if (!reviewed) return { features, reviewed: false, count: 0 };
    const merged = [];
    for (let index = 0; index < features.length; index += 1) {
      if (removed.has(index)) continue;
      merged.push(replaced.get(index) ?? features[index]);
    }
    merged.push(...extras);
    return { features: merged, reviewed: true, count };
  }
  const rows = await topologyRows(db, year, level, province);
  if (!rows.length) return { features, reviewed: false, count: 0 };
  const overlayed = await callOverlay(db, { year, level, province }, features);
  return { features: overlayed, reviewed: true, count: rows.length };
}

export async function loadNativeFeatures(env, year, level, province, featureId = null) {
  const normalizedYear = normalizeYear(year);
  const normalizedLevel = normalizeLevel(level);
  const normalizedProvince = normalizeProvince(province);
  const normalizedFeatureId = normalizeFeatureId(featureId);
  const result = await loadNativeCore(env, normalizedYear, normalizedLevel,
    normalizedProvince, normalizedFeatureId);
  // 只在内存中随图层传递同一次读取的版本，不能改变公开 JSON 或历史基线哈希。
  const features = result.features.slice();
  const contract = result.contract;
  Object.defineProperty(features, '__ctamapProposalLookup', { value: Object.freeze({
    source: 'native', precision: 'native', rootVersion: contract.versionId,
    baseRootVersion: contract.baseVersion || contract.versionId,
    activeVersion: contractActiveVersion(contract),
  }) });
  return features;
}

// Original-precision lookup used by proposal/review baselines. Returns the
// active native feature (base root + active incremental update, no reviewed
// topology overlay) together with the real contract bindings: composite public
// rootVersion, canonical baseRootVersion (manifest/root-derived base pin),
// parentVersion and actual active updateVersion. Phase roots are immutable
// preview roots with no updateState and keep their own phase pin.
export async function lookupNativeFeatureForProposal(env, year, level, province, featureId) {
  const normalizedYear = normalizeYear(year);
  const normalizedLevel = normalizeLevel(level);
  const normalizedProvince = normalizeProvince(province);
  const normalizedFeatureId = normalizeFeatureId(featureId);
  const scopedEnv = budgetedEnv(env, NATIVE_FEATURE_LIMITS.maxR2Subrequests);
  const result = await loadNativeCore(
    scopedEnv, normalizedYear, normalizedLevel, normalizedProvince, normalizedFeatureId,
  );
  let match = null;
  for (const feature of result.features) {
    if (!feature || feature.type !== 'Feature' || !isObject(feature.properties)) continue;
    const properties = feature.properties;
    if (String(properties.featureId ?? '') !== normalizedFeatureId) continue;
    if (properties.provinceCode != null && properties.provinceCode !== normalizedProvince) continue;
    if (properties.year != null && Number(properties.year) !== normalizedYear) continue;
    if (properties.level != null && properties.level !== normalizedLevel) continue;
    match = feature;
    break;
  }
  const contract = result.contract;
  const baseRootVersion = typeof contract.baseVersion === 'string' && contract.baseVersion
    ? contract.baseVersion : contract.versionId;
  return {
    feature: match,
    source: 'native',
    precision: 'native',
    rootVersion: contract.versionId,
    baseRootVersion,
    activeVersion: contractActiveVersion(contract),
    parentVersion: baseRootVersion,
  };
}

function normalizedApiPath(pathname) {
  if (typeof pathname !== 'string') return '';
  return pathname.length > 1 ? pathname.replace(/\/+$/, '') : pathname;
}

function edgeCacheEnabled(env) {
  const value = env?.NATIVE_FEATURE_EDGE_CACHE;
  return value === 'true' || value === true;
}

function edgeCacheRequestEligible(request, url, province, featureId) {
  // Single-feature reads and arbitrary query parameters (bbox etc.) are never
  // served from or written to the edge cache.
  if (featureId !== null) return false;
  // Never cache the real nationwide all scope; partial roots must continue to
  // go through ensureScopeAllowed and reject all unchanged.
  if (province === 'all') return false;
  if (typeof province !== 'string' || !CODE_RE.test(province)) return false;
  const allowed = ['year', 'level', 'province'];
  for (const name of allowed) {
    if (url.searchParams.getAll(name).length !== 1) return false;
  }
  const keys = [...url.searchParams.keys()];
  if (keys.length !== allowed.length) return false;
  for (const key of keys) {
    if (!allowed.includes(key)) return false;
  }
  // Credentialed/private requests bypass the shared public edge cache.
  const headers = request?.headers;
  if (headers && typeof headers.get === 'function') {
    for (const name of ['authorization', 'cookie', 'cf-access-jwt-assertion', 'proxy-authorization']) {
      const value = headers.get(name);
      if (typeof value === 'string' && value.trim() !== '') return false;
    }
  }
  return true;
}

function edgeCacheContractEligible(contract) {
  if (!contract || typeof contract !== 'object') return false;
  if (typeof contract.versionId !== 'string' || !SHA_RE.test(contract.versionId)) return false;
  if (typeof contract.rootIndexSha256 !== 'string' || !SHA_RE.test(contract.rootIndexSha256)) return false;
  if (typeof contract.manifestSha256 !== 'string' || !SHA_RE.test(contract.manifestSha256)) return false;
  // Only approved immutable root contracts are cacheable: full roots with an
  // approved independent full-scope registry pin, or verified partial overlay
  // roots with manifest double-lock and baseline dependency pins. Legacy-local
  // and preview/draft roots stay uncached.
  if (contract.mode === 'full') {
    if (contract.fullCoverage !== true) return false;
    if (typeof contract.fullScopeRegistrySha256 !== 'string'
      || !SHA_RE.test(contract.fullScopeRegistrySha256)) {
      return false;
    }
  } else if (contract.mode === 'overlay') {
    if (contract.fullCoverage === true || contract.previewOnly === true) return false;
    if (contract.scope !== OVERLAY_SCOPE) return false;
    const dep = contract.baselineDependency;
    if (!isObject(dep)
      || typeof dep.stateSha256 !== 'string' || !SHA_RE.test(dep.stateSha256)
      || typeof dep.journalSha256 !== 'string' || !SHA_RE.test(dep.journalSha256)) {
      return false;
    }
  } else {
    return false;
  }
  if (contract.previewOnly === true) return false;
  const root = contract._root;
  if (isObject(root) && (root.private === true || root.draft === true || root.previewOnly === true)) {
    return false;
  }
  return true;
}

function edgeCacheYearPinValid(pin, year) {
  return isObject(pin) && pin.key === `${PREFIX}index/${year}.json`
    && Number.isSafeInteger(pin.bytes) && pin.bytes > 0
    && typeof pin.sha256 === 'string' && SHA_RE.test(pin.sha256);
}

function edgeCacheScopeBounded(scope) {
  if (!isObject(scope)) return false;
  if (scope.kind === 'single') {
    return isObject(scope.entry) && Number.isSafeInteger(scope.entry.bytes)
      && scope.entry.bytes > 0 && scope.entry.bytes <= EDGE_CACHE_MAX_BYTES;
  }
  if (scope.kind === 'merge') {
    if (!Array.isArray(scope.entries) || scope.entries.length === 0) return false;
    let total = 0;
    for (const entry of scope.entries) {
      if (!isObject(entry) || !Number.isSafeInteger(entry.bytes) || entry.bytes < 1) return false;
      total += entry.bytes;
      if (total > EDGE_CACHE_MAX_BYTES) return false;
    }
    return true;
  }
  return false;
}

function edgeCacheKeyUrl(origin, contract, yearPin, year, level, province) {
  const segments = [
    EDGE_CACHE_SCHEMA,
    contract.versionId,
    contract.rootIndexSha256,
    contract.manifestSha256,
    contract.fullScopeRegistrySha256 || 'no-scope-registry',
    String(yearPin.bytes),
    yearPin.sha256,
    String(year),
    level,
    province,
  ].map((value) => encodeURIComponent(String(value)));
  return `${origin}${EDGE_CACHE_PATH_PREFIX}/${segments.join('/')}`;
}

function edgeCacheApi() {
  const api = globalThis.caches;
  const cache = api && typeof api === 'object' ? api.default : null;
  return cache && typeof cache.match === 'function' && typeof cache.put === 'function'
    ? cache
    : null;
}

async function readEdgeCacheBody(cached) {
  const contentLength = cached.headers && typeof cached.headers.get === 'function'
    ? cached.headers.get('content-length')
    : null;
  if (typeof contentLength === 'string' && /^[0-9]+$/.test(contentLength.trim())
    && Number(contentLength.trim()) > EDGE_CACHE_MAX_BYTES) {
    return null;
  }
  const decoder = new TextDecoder('utf-8', { fatal: true });
  const body = cached.body;
  if (body && typeof body.getReader === 'function') {
    const reader = body.getReader();
    const chunks = [];
    let total = 0;
    try {
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        if (!(value instanceof Uint8Array)) {
          await reader.cancel().catch(() => {});
          return null;
        }
        total += value.byteLength;
        if (total > EDGE_CACHE_MAX_BYTES) {
          await reader.cancel().catch(() => {});
          return null;
        }
        chunks.push(value);
      }
    } catch {
      await reader.cancel().catch(() => {});
      return null;
    }
    const bytes = new Uint8Array(total);
    let offset = 0;
    for (const chunk of chunks) {
      bytes.set(chunk, offset);
      offset += chunk.byteLength;
    }
    try {
      return decoder.decode(bytes);
    } catch {
      return null;
    }
  }
  if (typeof cached.text === 'function') {
    let text;
    try {
      text = await cached.text();
    } catch {
      return null;
    }
    if (typeof text !== 'string') return null;
    try {
      if (new TextEncoder().encode(text).byteLength > EDGE_CACHE_MAX_BYTES) return null;
    } catch {
      return null;
    }
    return text;
  }
  let buffer;
  try {
    buffer = await cached.arrayBuffer();
  } catch {
    return null;
  }
  const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  if (bytes.byteLength > EDGE_CACHE_MAX_BYTES) return null;
  try {
    return decoder.decode(bytes);
  } catch {
    return null;
  }
}

async function readEdgeCacheHit(cache, keyUrl, contract) {
  let cached;
  try {
    cached = await cache.match(new Request(keyUrl, { method: 'GET' }));
  } catch {
    return null;
  }
  if (!cached || cached.status !== 200) return null;
  const text = await readEdgeCacheBody(cached);
  if (text === null) return null;
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    return null;
  }
  if (!isObject(data) || data.type !== 'FeatureCollection'
    || data.precision !== 'native' || !Array.isArray(data.features)
    || !Array.isArray(data.catalogueOnlyIds)) {
    return null;
  }
  if (data.rootVersion !== contract.versionId) return null;
  // The cache key already binds the internal root/year pins. Public bodies no
  // longer expose those pins, so only validate optional legacy fields when a
  // pre-upgrade entry happens to contain them.
  if (hasOwn(data, 'rootIndexSha256') && data.rootIndexSha256 !== contract.rootIndexSha256) return null;
  if (hasOwn(data, 'manifestSha256') && (data.manifestSha256 ?? null) !== (contract.manifestSha256 ?? null)) return null;
  if (hasOwn(data, 'fullScopeRegistrySha256')
    && (data.fullScopeRegistrySha256 ?? null) !== (contract.fullScopeRegistrySha256 ?? null)) return null;
  if (data.reviewedOverlay === true || data.private === true || data.draft === true) return null;
  return text;
}

async function writeEdgeCache(cache, keyUrl, body, bodyBytes, ctx) {
  let stored;
  try {
    stored = new Response(body, {
      status: 200,
      headers: { ...EDGE_CACHE_STORED_HEADERS, 'Content-Length': String(bodyBytes) },
    });
  } catch {
    return;
  }
  const task = (async () => {
    try {
      await cache.put(new Request(keyUrl, { method: 'GET' }), stored);
    } catch {
      // Cache writes are best-effort; never affect the public response.
    }
  })();
  try {
    if (ctx && typeof ctx.waitUntil === 'function') ctx.waitUntil(task);
  } catch {
    // Ignore a broken/missing execution context.
  }
  await task;
}

// Authoritative, immediately-invalidating revision for anonymous immutable
// phase complete-scope reads. Binds root/index pins, exact scope, and the D1
// topology review watermark, so any accepted/reverted review changes it.
// Never emitted for credentialed requests, full roots, overlay-applicable
// responses, reviewed results, featureId reads, or private/draft roots.
function immutableRequestAnonymous(request) {
  const headers = request && request.headers;
  if (!headers || typeof headers.get !== 'function') return true;
  for (const name of ['authorization', 'cookie', 'cf-access-jwt-assertion', 'proxy-authorization']) {
    const value = headers.get(name);
    if (typeof value === 'string' && value.trim() !== '') return false;
  }
  return true;
}

function immutablePhaseRevisionMaterial(contract, yearPin, year, level, province) {
  if (!contract || contract.mode !== 'phase') return null;
  if (contract.fullCoverage === true || contract.previewOnly === true) return null;
  if (province !== 'all' || level !== 'province') return null;
  const coverage = isObject(contract.coverage) ? contract.coverage : {};
  const complete = Array.isArray(coverage.completeScopeIds) ? coverage.completeScopeIds : [];
  if (!complete.map(String).includes(`${year}/province/all`)) return null;
  if (!contract.rootIndexSha256 || !SHA_RE.test(contract.rootIndexSha256)) return null;
  const manifestPin = contract.manifestSha256 ? String(contract.manifestSha256) : 'no-manifest';
  if (manifestPin !== 'no-manifest' && !SHA_RE.test(manifestPin)) return null;
  if (!yearPin || !SHA_RE.test(yearPin.sha256)) return null;
  return `${contract.versionId}|${contract.rootIndexSha256}|${manifestPin}|${yearPin.sha256}|${year}|${level}|${province}`;
}

async function immutablePhaseRevision(contract, yearPin, year, level, province, watermark) {
  const material = immutablePhaseRevisionMaterial(contract, yearPin, year, level, province);
  if (!material) return null;
  // Opaque revision: digest root/year pins and the review watermark so any
  // change invalidates 304/cache entries without exposing raw pins or clocks.
  // The client validRevision keeps accepting the legacy pinned `.rev:<n>` form.
  const digest = await sha256Hex(new TextEncoder().encode(`${material}|watermark:${watermark}`));
  return `${contract.versionId}.${digest}`;
}

async function topologyReviewWatermark(env) {
  const db = env && env.DB;
  if (!db || typeof db.prepare !== 'function') return 'no-db';
  const readMaxId = async (table) => {
    const row = await db.prepare(`SELECT MAX(id) AS watermark FROM ${table}`).first();
    const value = row && row.watermark;
    return Number.isSafeInteger(Number(value)) && Number(value) > 0 ? Number(value) : 0;
  };
  try {
    const topology = await readMaxId('topology_review_events');
    let attribute = 0;
    try {
      attribute = await readMaxId('web_review_events');
    } catch (error) {
      // Older deployments may not have the attribute review table yet.
      if (!/no such table/i.test(String(error))) throw error;
    }
    // Both maxima are monotonic, so their sum changes on any topology or
    // attribute review event and stays a single numeric watermark token.
    return String(BigInt(topology) + BigInt(attribute));
  } catch {
    return 'db-unavailable';
  }
}

function immutableIfNoneMatch(request, revision) {
  const headers = request && request.headers;
  if (!headers || typeof headers.get !== 'function') return false;
  const raw = headers.get('if-none-match');
  if (typeof raw !== 'string' || raw.trim() === '') return false;
  const quoted = `"${revision}"`;
  return raw.split(',').map((part) => part.trim())
    .some((part) => part === '*' || part === quoted || part === revision);
}

function immutableNotModifiedResponse(contract, revision) {
  return new Response(null, {
    status: 304,
    headers: {
      ...JSON_HEADERS,
      ...contractHeaders(contract),
      'X-CTAmap-Immutable-Revision': revision,
      'ETag': `"${revision}"`,
    },
  });
}

export async function handleNativeFeatures(request, env, ctx) {
  let activeContract = null;
  try {
    if (!request || typeof request.url !== 'string') {
      fail(400, 'invalid_request', '请求无效');
    }
    let url;
    try {
      url = new URL(request.url);
    } catch {
      fail(400, 'invalid_request', '请求无效');
    }
    if (normalizedApiPath(url.pathname) !== '/api/native-features') {
      fail(404, 'not_found', '接口不存在');
    }
    const method = String(request.method || 'GET').toUpperCase();
    if (method !== 'GET') fail(405, 'method_not_allowed', '仅支持 GET 请求');
    // Bound every R2 GET made for this request (Cloudflare subrequest budget).
    const scopedEnv = budgetedEnv(env, NATIVE_FEATURE_LIMITS.maxR2Subrequests);
    const params = url.searchParams;
    const year = normalizeYear(oneQueryValue(params, 'year', true));
    const level = normalizeLevel(oneQueryValue(params, 'level', true));
    const province = normalizeProvince(oneQueryValue(params, 'province', true));
    const featureId = normalizeFeatureId(oneQueryValue(params, 'featureId', false));
    const explicitVersion = normalizeUpdateVersion(oneQueryValue(params, 'version', false));
    const loadedContract = await loadRootContract(scopedEnv, { version: explicitVersion });
    activeContract = loadedContract.contract;
    ensureScopeAllowed(activeContract, year, level, province);
    // Compute once so both buffered and streaming province=all paths can attach it.
    let immutableRevision = null;
    let applicable = false;
    let attributeOverlayPresent = false;
    try {
      applicable = activeContract.mode === 'phase' ? false : await overlayApplicable(scopedEnv, year, level, province);
    } catch (error) {
      if (error instanceof NativeFeaturesError) throw error;
      fail(503, 'unavailable', '修订叠加暂不可用');
    }
    if (!applicable && activeContract.mode !== 'phase') {
      try {
        attributeOverlayPresent = await attributeOverlayApplicable(scopedEnv, year, level, province);
      } catch (error) {
        if (error instanceof NativeFeaturesError) throw error;
        fail(503, 'unavailable', '修订叠加暂不可用');
      }
      applicable = attributeOverlayPresent;
    }
    let features;
    let reviewed = false;
    let reviewedCount = 0;
    let catalogueOnlyIds = [];
    let edgeCacheStore = null;
    if (applicable) {
      // Reviewed topology revisions require the complete base scope for base
      // hash/version verification before any featureId filtering. Province
      // topology is keyed to province='all', even for a single-province read.
      const baseProvince = level === 'province' ? 'all' : province;
      const base = await loadNativeCore(
        scopedEnv, year, level, baseProvince, null, activeContract, { skipUpdates: true },
      );
      const overlaid = await applyReviewedOverlays(
        scopedEnv, year, level, baseProvince, base.features,
      );
      reviewed = overlaid.reviewed;
      reviewedCount = overlaid.count;
      features = overlaid.features;
      // Active original-precision source (raw native base + active incremental
      // updates, WITHOUT reviewed topology replacement) is the exact reference
      // for accepted attribute base_ref validation. Attribute baseline
      // base_root_version binds the canonical base root, not the composite
      // public rootVersion that rolls with each active update.
      const activeBaseRootVersion = typeof activeContract.baseVersion === 'string' && activeContract.baseVersion
        ? activeContract.baseVersion : activeContract.versionId;
      let activeNativeFeatures = base.features;
      let baseCatalogueOnlyIds = base.catalogueOnlyIds || [];
      if (activeContract.updateState) {
        const updateBucket = makeVersionedBucket(
          bucketOf(scopedEnv), activeContract.versionId,
          scopedEnv && scopedEnv.NATIVE_OBJECT_CACHE,
        );
        const updateContext = makeUpdateContext(activeContract, updateBucket);
        const scopeUpdates = await getScopeUpdates(updateContext, year, level);
        if (scopeUpdates) {
          const filter = province === 'all' ? null : province;
          const patches = await loadNativeScopePatches({
            bucket: updateBucket,
            scopeUpdates,
            provinceFilter: filter,
            fail,
          });
          if (patches.length) {
            const reviewedIds = await reviewedFeatureIds(scopedEnv.DB, year, level);
            const reviewedAttr = await reviewedAttributePatches(scopedEnv.DB, year, level);
            const currentRootVersion = activeBaseRootVersion;
            const currentActiveVersion = contractActiveVersion(activeContract);
            for (const patch of patches) {
              if (reviewedIds.has(patch.featureId)) {
                fail(409, 'review_conflict', '本地要素补丁与已审修订冲突，已拒绝本地覆盖');
              }
              const attributeRow = reviewedAttr.get(patch.featureId);
              if (attributeRow) {
                // An incremental patch that was already part of the active
                // snapshot when the attribute was approved is the baseline
                // itself and composes; a newer same-feature incremental patch
                // conflicts with the older approved attribute and is refused.
                const sameApprovedSnapshot = attributeRow.base_source === 'native'
                  && attributeRow.base_precision === 'native'
                  && attributeRow.base_root_version === currentRootVersion
                  && attributeRow.base_active_version === currentActiveVersion;
                if (!sameApprovedSnapshot) {
                  fail(409, 'review_conflict', '本地要素补丁与已审修订冲突，已拒绝本地覆盖');
                }
              }
            }
            const activeApplied = applyPatchesToFeatureList(
              base.features, patches, filter, base.catalogueOnlyIds || [],
            );
            activeNativeFeatures = activeApplied.features;
            const applied = applyPatchesToFeatureList(
              features, patches, filter, baseCatalogueOnlyIds,
            );
            features = applied.features;
            baseCatalogueOnlyIds = applied.catalogueOnlyIds;
          }
        }
      }
      if (activeContract.mode !== 'phase'
        && scopedEnv.DB && typeof scopedEnv.DB.prepare === 'function') {
        let topology;
        try {
          topology = await loadTopologyModule();
        } catch {
          fail(503, 'unavailable', '修订叠加暂不可用');
        }
        let snapshot = null;
        try {
          snapshot = await topology.readReviewedSnapshot(
            scopedEnv.DB, { year, level, province: baseProvince },
          );
        } catch (error) {
          const status = Number(error?.status);
          if (status >= 400 && status < 500) {
            fail(status, status === 409 ? 'conflict' : 'invalid_request',
              error?.message || '修订叠加暂不可用');
          }
          fail(503, 'unavailable', error?.message || '修订叠加暂不可用');
        }
        if (snapshot && Array.isArray(snapshot.attributes) && snapshot.attributes.length) {
          if (typeof topology.applyReviewedAttributesToFeatures !== 'function') {
            fail(503, 'unavailable', '修订叠加暂不可用');
          }
          const attributeApplied = await topology.applyReviewedAttributesToFeatures(
            features, activeNativeFeatures, snapshot,
            {
              rootVersion: activeBaseRootVersion,
              activeVersion: contractActiveVersion(activeContract),
              enforceNative: true,
            },
          );
          features = attributeApplied.features;
          reviewed = true;
          reviewedCount += attributeApplied.count;
        }
        if (attributeOverlayPresent) reviewed = true;
      }
      if (level === 'province' && province !== 'all') {
        features = features.filter(
          (feature) => feature.properties.provinceCode === province,
        );
      }
      if (featureId !== null) {
        features = features.filter((feature) => feature.properties.featureId === featureId);
      }
      catalogueOnlyIds = filterCatalogueIds(baseCatalogueOnlyIds, features);
    } else {
      // Large chunked scopes (nationwide province=all or a large single
      // region) stream chunk-by-chunk instead of materialising every feature.
      const { bucket, updateBucket, scope, yearIndexPin } = await resolveNativeScope(
        scopedEnv, year, level, province, activeContract,
      );
      const updateContext = makeUpdateContext(activeContract, updateBucket);
      const scopeUpdates = await getScopeUpdates(updateContext, year, level);
      if (!applicable && featureId === null && province === 'all' && level === 'province'
        && immutableRequestAnonymous(request)) {
        if (immutablePhaseRevisionMaterial(activeContract, yearIndexPin, year, level, province)) {
          const watermark = await topologyReviewWatermark(env);
          if (watermark !== 'db-unavailable' && watermark !== 'no-db') {
            immutableRevision = await immutablePhaseRevision(
              activeContract, yearIndexPin, year, level, province, watermark);
            if (immutableRevision && immutableIfNoneMatch(request, immutableRevision)) {
              return immutableNotModifiedResponse(activeContract, immutableRevision);
            }
          }
        }
      }
      if (featureId === null && scope.kind === 'single' && scope.entry.kind === 'chunked') {
        const streamed = await streamedChunkedResponse(
          bucket, year, level, scope, activeContract, updateContext, scopeUpdates,
        );
        if (immutableRevision) {
          const headers = new Headers(streamed.headers);
          headers.set('X-CTAmap-Immutable-Revision', immutableRevision);
          headers.set('ETag', `"${immutableRevision}"`);
          return withContractHeaders(new Response(streamed.body, { status: 200, headers }), activeContract);
        }
        return withContractHeaders(streamed, activeContract);
      }
      if (edgeCacheEnabled(env)
        && edgeCacheRequestEligible(request, url, province, featureId)
        && edgeCacheContractEligible(activeContract)
        && edgeCacheYearPinValid(yearIndexPin, year)
        && edgeCacheScopeBounded(scope)) {
        const cache = edgeCacheApi();
        if (cache) {
          const keyUrl = edgeCacheKeyUrl(url.origin, activeContract, yearIndexPin, year, level, province);
          const cachedText = await readEdgeCacheHit(cache, keyUrl, activeContract);
          if (cachedText !== null) {
            return new Response(cachedText, {
              status: 200,
              headers: { ...JSON_HEADERS, ...contractHeaders(activeContract) },
            });
          }
          edgeCacheStore = { cache, keyUrl };
        }
      }
      const result = await loadResolvedCore(
        bucket, year, level, scope, featureId, updateContext,
      );
      features = result.features;
      catalogueOnlyIds = result.catalogueOnlyIds || [];
    }
    catalogueOnlyIds = [...new Set(catalogueOnlyIds)].sort();
    if (applicable || reviewed) immutableRevision = null;
    const payload = {
      type: 'FeatureCollection', features, precision: 'native', catalogueOnlyIds,
      ...contractPayload(activeContract),
    };
    if (reviewed) {
      payload.reviewedOverlay = true;
      payload.reviewedOverlayFeatures = reviewedCount;
    }
    const body = JSON.stringify(payload);
    const bodyBytes = new TextEncoder().encode(body).byteLength;
    if (bodyBytes > NATIVE_FEATURE_LIMITS.maxResponseBytes) {
      fail(413, 'too_large', '原生要素响应体积过大');
    }
    if (edgeCacheStore && reviewed !== true && payload.precision === 'native'
      && payload.rootVersion === activeContract.versionId
      && bodyBytes <= EDGE_CACHE_MAX_BYTES) {
      await writeEdgeCache(edgeCacheStore.cache, edgeCacheStore.keyUrl, body, bodyBytes, ctx);
    }
    const headers = { ...JSON_HEADERS, ...contractHeaders(activeContract) };
    if (immutableRevision) {
      headers['X-CTAmap-Immutable-Revision'] = immutableRevision;
      headers['ETag'] = `"${immutableRevision}"`;
    }
    return new Response(body, { status: 200, headers });
  } catch (error) {
    if (error instanceof NativeFeaturesError) {
      const errorContract = errorContractView(error.context || activeContract);
      const extra = {
        ...(error.status === 405 ? { Allow: 'GET' } : {}),
        ...contractHeaders(errorContract),
      };
      return jsonResponse({
        error: sanitizePublicMessage(error.message, '原生要素服务暂不可用'), code: error.code, precision: 'native',
        ...contractPayload(errorContract),
      }, error.status, extra);
    }
    const errorContract = errorContractView(activeContract);
    return jsonResponse({
      error: '原生要素服务暂不可用', code: 'unavailable', precision: 'native',
      ...contractPayload(errorContract),
    }, 503, contractHeaders(errorContract));
  }
}

// --- Meta bboxScopes: per-province WGS84 envelopes from the locked year index ---
// Contract (97a): GET /api/native-features-meta?year=YYYY&level=county|prefecture|province
// adds top-level bboxScopes:{year,level,state,provinces} plus additive
// levelCounts/catalogueOnly/scope000000 counts from the same locked year index,
// next to the existing contractPayload fields.
// * provinces lists only six-digit province codes actually present in the
//   root/year-locked year index and allowed by ensureScopeAllowed (fail-closed:
//   never 'all', never a scope the contract does not declare). Sorted by code.
// * bbox comes from levels[level][code].bbox: null = truly empty envelope,
//   a missing key = the old index never generated one, malformed = 503 corrupt.
// * state: 'complete' = every allowed indexed scope carries a bbox field,
//   'partial' = only some do, 'no-bbox' = none does. Only scopes with a bbox
//   field appear in provinces. On a partial root 'complete' only
//   describes the registered subset; fullCoverage/nationwide semantics are
//   unchanged and no nationwide claim is ever made.
// * Shard/chunk geometry bytes are never read and packages/ is never touched;
//   only the already root+year version-locked index is consulted.

const SCOPE_BBOX_LON_MIN = -180;
const SCOPE_BBOX_LON_MAX = 180;
const SCOPE_BBOX_LAT_MIN = -90;
const SCOPE_BBOX_LAT_MAX = 90;

function validScopeBbox(bbox) {
  if (bbox === null) return true;
  if (!Array.isArray(bbox) || bbox.length !== 4) return false;
  for (const value of bbox) {
    if (typeof value !== 'number' || !Number.isFinite(value)) return false;
  }
  const [minLon, minLat, maxLon, maxLat] = bbox;
  return minLon >= SCOPE_BBOX_LON_MIN && maxLon <= SCOPE_BBOX_LON_MAX
    && minLat >= SCOPE_BBOX_LAT_MIN && maxLat <= SCOPE_BBOX_LAT_MAX
    && minLon <= maxLon && minLat <= maxLat;
}

function scopeBboxesPayload(contract, levels, year, level) {
  const entries = isObject(levels[level]) ? levels[level] : null;
  if (!entries) fail(404, 'not_found', '未找到对应原生要素数据', contract);
  const provinces = [];
  let withBbox = 0;
  let withoutBbox = 0;
  for (const code of Object.keys(entries).sort()) {
    if (!CODE_RE.test(code)) continue; // 'all' and non-province keys are never listed
    try {
      ensureScopeAllowed(contract, year, level, code);
    } catch (error) {
      // Undeclared scope on a partial root: fail-closed, simply not listed.
      if (!(error instanceof NativeFeaturesError) || error.status !== 404) throw error;
      continue;
    }
    // Partial contracts need an explicit scope declaration; the general
    // feature handler permits older contracts with incomplete coverage lists.
    if (contract.fullCoverage !== true) {
      const cov = isObject(contract.coverage) ? contract.coverage : {};
      const explicitScope = Array.isArray(cov.scopeIds)
        && cov.scopeIds.includes(`${year}/${level}/${code}`);
      const explicitProduct = Array.isArray(cov.years) && cov.years.map(String).includes(String(year))
        && Array.isArray(cov.levels) && cov.levels.includes(level)
        && Array.isArray(cov.provinces) && cov.provinces.includes(code);
      if (!explicitScope && !explicitProduct) continue;
    }
    const raw = entries[code];
    if (!isObject(raw)) fail(503, 'corrupt', '原生要素分片索引无效', contract);
    parseEntry(raw, year, level, code);
    if (hasOwn(raw, 'bbox')) {
      if (!validScopeBbox(raw.bbox)) {
        fail(503, 'corrupt', '原生要素范围 bbox 无效', contract);
      }
      provinces.push(raw.bbox === null ? { code, bbox: null } : { code, bbox: [...raw.bbox] });
      withBbox += 1;
    } else {
      withoutBbox += 1;
    }
  }
  const state = withBbox === 0 ? 'no-bbox' : (withoutBbox === 0 ? 'complete' : 'partial');
  return { year, level, state, provinces };
}

// --- Scoped meta native record counts (additive) ---
// Counts are derived only from the already root/year-locked native year index:
// - province: levels.province.all.features (aggregate all once; never also add
//   per-province scopes)
// - prefecture/county: sum scope.features over every six-digit scope including
//   000000; aggregate 'all' is excluded and never double-counted
// - catalogueOnly: sum catalogueOnlyIds lengths over non-all scopes, reported
//   separately (never folded into an opaque geometry count)
// - scope000000: features of the 000000 carrier scope per level, separately
// No geometry body/object is read and no extra R2 request is issued beyond the
// year index already loaded by loadYearIndex.
function scopedLevelCountsPayload(contract, levels, year) {
  const records = { province: null, prefecture: null, county: null };
  const catalogueOnly = { province: null, prefecture: null, county: null };
  const scope000000 = { province: null, prefecture: null, county: null };
  // Full roots keep the strict fail-closed lock: every level/aggregate and
  // numeric feature count must be present and valid. Legacy/phase scoped bbox
  // roots may legitimately omit whole levels, the province aggregate, or the
  // optional per-entry features field; counts then degrade to null instead of
  // breaking the existing bbox response.
  const strict = Boolean(contract && (contract.fullCoverage === true || contract.mode === 'full'));
  const failCount = () => fail(503, 'corrupt', '原生要素索引计数无效', contract);
  const safeFeatures = (value) => Number.isSafeInteger(value) && value >= 0;
  for (const level of LEVELS) {
    if (!isObject(levels[level])) {
      if (strict) failCount();
      continue;
    }
    const entries = levels[level];
    let count = 0;
    let catalogue = 0;
    let carrier = 0;
    let countKnown = true;
    let catalogueKnown = true;
    let carrierKnown = true;
    if (level === 'province') {
      if (!isObject(entries.all)) {
        if (strict) failCount();
        countKnown = false;
      } else {
        const allEntry = parseEntry(entries.all, year, level, 'all');
        if (!safeFeatures(allEntry.features)) {
          if (strict) failCount();
          countKnown = false;
        } else {
          count = allEntry.features;
        }
      }
      if (hasOwn(entries, '000000')) {
        const carrierEntry = parseEntry(entries['000000'], year, level, '000000');
        if (!safeFeatures(carrierEntry.features)) {
          if (strict) failCount();
          carrierKnown = false;
        } else {
          carrier = carrierEntry.features;
        }
      }
    }
    for (const scope of Object.keys(entries)) {
      if (scope === 'all') continue;
      if (!CODE_RE.test(scope)) failCount();
      const parsed = parseEntry(entries[scope], year, level, scope);
      if (!safeFeatures(parsed.features)) {
        if (strict) failCount();
        if (level !== 'province') countKnown = false;
        if (scope === '000000') carrierKnown = false;
      } else if (level !== 'province') {
        count += parsed.features;
        if (scope === '000000') carrier = parsed.features;
      }
      catalogue += parsed.catalogueOnlyIds.length;
    }
    records[level] = countKnown ? count : null;
    catalogueOnly[level] = catalogueKnown ? catalogue : null;
    scope000000[level] = carrierKnown ? carrier : null;
  }
  const sumKnown = (group) => {
    let total = 0;
    let known = false;
    for (const level of LEVELS) {
      if (Number.isSafeInteger(group[level])) {
        total += group[level];
        known = true;
      }
    }
    return known ? total : null;
  };
  return {
    levelCounts: {
      year,
      province: records.province,
      prefecture: records.prefecture,
      county: records.county,
      total: sumKnown(records),
    },
    catalogueOnly: { ...catalogueOnly, total: sumKnown(catalogueOnly) },
    scope000000: { ...scope000000, total: sumKnown(scope000000) },
  };
}

export async function handleNativeFeaturesMeta(request, env) {
  let activeContract = null;
  try {
    if (!request || typeof request.url !== 'string') {
      fail(400, 'invalid_request', '请求无效');
    }
    let url;
    try {
      url = new URL(request.url);
    } catch {
      fail(400, 'invalid_request', '请求无效');
    }
    if (normalizedApiPath(url.pathname) !== '/api/native-features-meta') {
      fail(404, 'not_found', '接口不存在');
    }
    const method = String(request.method || 'GET').toUpperCase();
    if (method !== 'GET') fail(405, 'method_not_allowed', '仅支持 GET 请求');
    const params = url.searchParams;
    // Only a request mentioning year/level switches to the bboxScopes shape;
    // everything else keeps the legacy byte-identical response.
    const mentionsScope = params.getAll('year').length > 0
      || params.getAll('level').length > 0;
    let year;
    let level;
    if (mentionsScope) {
      year = normalizeYear(oneQueryValue(params, 'year', true));
      level = normalizeLevel(oneQueryValue(params, 'level', true));
      for (const key of params.keys()) {
        if (key !== 'year' && key !== 'level') {
          fail(400, 'invalid_request', `未知参数 ${key}`);
        }
      }
    }
    const scopedEnv = budgetedEnv(env, NATIVE_FEATURE_LIMITS.maxR2Subrequests);
    const loaded = await loadRootContract(scopedEnv);
    activeContract = loaded.contract;
    if (!mentionsScope) {
      activeContract.nationwideForYear = false;
      return jsonResponse({ ok: true, ...contractPayload(activeContract) }, 200,
        contractHeaders(activeContract));
    }
    const { levels } = await loadYearIndex(scopedEnv, year, activeContract);
    const bboxScopes = scopeBboxesPayload(activeContract, levels, year, level);
    const counts = scopedLevelCountsPayload(activeContract, levels, year);
    return jsonResponse({
      ok: true,
      ...contractPayload(activeContract),
      bboxScopes,
      levelCounts: counts.levelCounts,
      catalogueOnly: counts.catalogueOnly,
      scope000000: counts.scope000000,
    }, 200, contractHeaders(activeContract));
  } catch (error) {
    if (error instanceof NativeFeaturesError) {
      const errorContract = errorContractView(error.context || activeContract);
      const extra = {
        ...(error.status === 405 ? { Allow: 'GET' } : {}),
        ...contractHeaders(errorContract),
      };
      return jsonResponse({
        ok: false, error: sanitizePublicMessage(error.message, '原生要素服务暂不可用'), code: error.code, precision: 'native',
        ...contractPayload(errorContract),
      }, error.status, extra);
    }
    const errorContract = errorContractView(activeContract);
    return jsonResponse({
      ok: false, error: '原生要素服务暂不可用', code: 'unavailable', precision: 'native',
      ...contractPayload(errorContract),
    }, 503, contractHeaders(errorContract));
  }
}

// ---- Thin public search visibility projection ------------------------------
// Projects the active incremental update chain onto the yearly public search
// index without copying whole years/layers and without any second pointer. It
// reuses the single verified current->version->manifest->patch snapshot that
// /api/native-features reads via loadRootContract + native-feature-updates, and
// only projects the eight public search fields. Geometry never enters search.
// Phase mode returns only the phase baseline years and never touches the full
// update chain.
function searchContractActiveVersion(contract) {
  if (isObject(contract?.updateState)
    && typeof contract.updateState.activeVersion === 'string'
    && contract.updateState.activeVersion) {
    return contract.updateState.activeVersion;
  }
  if (typeof contract?.baseVersion === 'string' && contract.baseVersion) return contract.baseVersion;
  return typeof contract?.versionId === 'string' ? contract.versionId : '';
}

const SEARCH_DEFAULT_YEAR = 1999;
export async function loadNativeSearchVisibility(env, year) {
  const requestedYear = year === null || year === undefined ? null : normalizeYear(year);
  const explicitYear = requestedYear === null ? SEARCH_DEFAULT_YEAR : requestedYear;
  const scopedEnv = budgetedEnv(env, NATIVE_FEATURE_LIMITS.maxR2Subrequests);
  let loaded;
  try {
    loaded = await loadRootContract(scopedEnv);
  } catch (error) {
    // A not-yet-built native full root keeps the legacy public-only search
    // contract working from packages/YYYY/search.json. Every other failure
    // (corrupt/inconsistent chain, unavailable bucket) fails closed.
    if (error instanceof NativeFeaturesError && error.code === 'not_built') {
      return {
        phase: false, years: null, changes: null, year: explicitYear,
        rootVersion: null, baseRootVersion: null, activeVersion: null,
      };
    }
    throw error;
  }
  const contract = loaded.contract;
  if (contract.mode === 'phase') {
    const years = Array.isArray(contract?.coverage?.years)
      ? [...new Set(contract.coverage.years.map(Number).filter((value) =>
        Number.isInteger(value) && value >= FIRST_YEAR && value <= LAST_YEAR))].sort((a, b) => a - b)
      : [];
    if (!years.length) fail(503, 'unavailable', '目录暂不可用');
    const effectiveYear = requestedYear === null
      ? (years.length === 1 ? years[0] : SEARCH_DEFAULT_YEAR)
      : requestedYear;
    return { phase: true, years, year: effectiveYear, changes: null };
  }
  const normalizedYear = explicitYear;
  const rootVersion = contract.versionId;
  const baseRootVersion = typeof contract.baseVersion === 'string' && contract.baseVersion
    ? contract.baseVersion : contract.versionId;
  const activeVersion = contract.updateState ? searchContractActiveVersion(contract) : null;
  const changes = new Map();
  if (contract.updateState) {
    const activation = contract.updateState;
    const updateBucket = makeVersionedBucket(bucketOf(scopedEnv), rootVersion,
      scopedEnv && scopedEnv.NATIVE_OBJECT_CACHE);
    for (const level of LEVELS) {
      const scopeKey = `${normalizedYear}/${level}`;
      if (!isObject(activation.scopes) || !hasOwn(activation.scopes, scopeKey)) continue;
      const scopeUpdates = await loadNativeScopeUpdates({
        bucket: updateBucket,
        activation,
        year: normalizedYear,
        level,
        baseVersion: contract.baseVersion,
        basePins: {
          rootIndexSha256: contract.rootIndexSha256,
          manifestSha256: contract.manifestSha256,
        },
        fail,
      });
      if (!scopeUpdates) continue;
      const scopePatches = await loadNativeScopePatches({
        bucket: updateBucket,
        scopeUpdates,
        provinceFilter: null,
        fail,
      });
      if (!scopePatches.length) continue;
      for (const patch of scopePatches) {
        if (patch.to === null || patch.to === undefined) {
          changes.set(patch.featureId, { featureId: patch.featureId, delete: true });
        } else {
          const props = patch.to.feature?.properties;
          if (!isObject(props)) fail(503, 'corrupt', '原生要素补丁要素属性无效');
          const row = {};
          for (const field of PUBLIC_FIELDS) row[field] = props[field];
          changes.set(patch.featureId, { featureId: patch.featureId, fields: row });
        }
      }
    }
  }

  if (!changes.size) {
    return {
      phase: false, years: null, changes: null, year: normalizedYear,
      rootVersion, baseRootVersion, activeVersion,
    };
  }
  return {
    phase: false,
    years: null,
    changes: [...changes.values()],
    year: normalizedYear,
    rootVersion,
    baseRootVersion,
    activeVersion,
  };
}


// ---- Full-history omitted-year public search projection --------------------
// Non-phase /api/search?q=... (no year) projects the compact pinned history
// index under search-history/v1/<baseRootIndexSha256>/ from ONE verified root
// snapshot. Manifest ABI:
//   manifest.json (pins root/version, layout.directory + layout.shards keyed
//   objects/<sha256>.json) -> directory object -> needed shard objects ->
//   optional immutable overlays/<activeVersion>.json (suppressIdentities+rows).
// It never fans out across per-year packages and never returns geometry.
const HISTORY_KEY_PREFIX = 'search-history/v1/';
const HISTORY_ASSET_PREFIX = '/search-history/';
const HISTORY_MANIFEST_SCHEMA = 'ctamap.search-history-index-manifest.v1';
// Exact release binding keyed by the verified aggregate root pin. The
// expected source-manifest SHA and data version are not shape-only: they
// must equal the verified full release tied to this root.
const HISTORY_EXPECTED_RELEASE_BY_ROOT = Object.freeze({
  'c475f8d3313c5c4e759b133d1ad8e6e48e1b1fb490bf5e78e6be09309a6d0f5c': Object.freeze({
    version: 'full-1949-2026-macau-composed-v1',
    sourceManifestSha256: '6b237566265a666fb61a779185c14d5bef7ee3fcc6431e5cc46329a8d382fa68',
  }),
});
const HISTORY_INDEX_SCHEMA = 'ctamap.search-history-index.v1';
const HISTORY_OVERLAY_SCHEMA = 'ctamap.search-history-overlay.v1';
const HISTORY_MAX_MANIFEST_BYTES = 1024 * 1024;
const HISTORY_MAX_DIRECTORY_BYTES = 4 * 1024 * 1024;
const HISTORY_MAX_SHARD_BYTES = 4 * 1024 * 1024;
const HISTORY_MAX_OVERLAY_BYTES = 16 * 1024 * 1024;
const HISTORY_MAX_SHARDS = 8;
const HISTORY_MAX_RESULTS = 50;
const HISTORY_MAX_OVERLAY_ROWS = 200000;
const HISTORY_MAX_SUPPRESSED = 200000;
const HISTORY_UNAVAILABLE_MESSAGE = '全历史搜索索引暂不可用，请稍后重试';

function historyUnavailable() {
  fail(503, 'history_index_unavailable', HISTORY_UNAVAILABLE_MESSAGE);
}

function historyCompareBinary(a, b) {
  const left = typeof a === 'string' ? a : '';
  const right = typeof b === 'string' ? b : '';
  return left < right ? -1 : left > right ? 1 : 0;
}

function historyBase64Bytes(text) {
  const binary = atob(text);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

function decodeHistoryFeatureId(value) {
  if (typeof value !== 'string' || !value || value.length > 256) historyUnavailable();
  if (value.length === 44) {
    try {
      const bytes = historyBase64Bytes(value);
      if (bytes.length === 32) {
        let hex = '';
        for (const byte of bytes) hex += byte.toString(16).padStart(2, '0');
        return hex;
      }
    } catch { /* raw featureId fallback */ }
  }
  return value;
}

function historyIdentityKey(row) {
  // Fixed order shared with f8 search_history_core.IDENTITY_FIELDS.
  return JSON.stringify([
    row.name ?? '', row.level ?? '', row.provinceCode ?? '',
    row.code ?? '', row.provinceName ?? '', row.kind ?? '',
  ]);
}

function historyRowMatches(row, term) {
  return row.code === term || (typeof row.name === 'string' && row.name.includes(term));
}

function historyValidatePublicRow(row, year, label) {
  if (!isObject(row)) historyUnavailable();
  const keys = Object.keys(row);
  if (keys.length !== PUBLIC_FIELDS.length) historyUnavailable();
  for (const field of PUBLIC_FIELDS) if (!hasOwn(row, field)) historyUnavailable();
  if (row.year !== undefined && row.year !== year) historyUnavailable();
  if (typeof row.featureId !== 'string' || !row.featureId || row.featureId.length > 256) historyUnavailable();
  if (typeof row.level !== 'string' || !LEVELS.includes(row.level)) historyUnavailable();
  for (const field of ['code', 'name', 'provinceCode', 'provinceName', 'kind']) {
    const value = row[field];
    if (typeof value !== 'string' || value.length > 256 || /[\x00-\x1f\x7f]/.test(value)) {
      historyUnavailable();
    }
  }
  return row;
}

function historyObjectKey(prefix, relativeKey, sha256) {
  if (typeof relativeKey !== 'string' || typeof sha256 !== 'string' || !SHA_RE.test(sha256)) {
    historyUnavailable();
  }
  if (relativeKey !== `objects/${sha256}.json`) historyUnavailable();
  return `${prefix}${relativeKey}`;
}

function parseHistoryManifest(raw, rootIndexSha, expectedManifestSha) {
  if (!isObject(raw) || raw.schema !== HISTORY_MANIFEST_SCHEMA) historyUnavailable();
  const pins = raw.pins;
  if (!isObject(pins)) historyUnavailable();
  if (pins.rootIndexSha256 !== rootIndexSha) historyUnavailable();
  const expectedRelease = hasOwn(HISTORY_EXPECTED_RELEASE_BY_ROOT, rootIndexSha)
    ? HISTORY_EXPECTED_RELEASE_BY_ROOT[rootIndexSha] : null;
  if (!expectedRelease) historyUnavailable();
  if (pins.version !== expectedRelease.version) historyUnavailable();
  if (pins.sourceManifestSha256 !== expectedRelease.sourceManifestSha256) historyUnavailable();
  if (hasOwn(raw, 'version') && raw.version !== expectedRelease.version) historyUnavailable();
  if (hasOwn(raw, 'source')) {
    if (!isObject(raw.source)) historyUnavailable();
    if (hasOwn(raw.source, 'rootIndexSha256') && raw.source.rootIndexSha256 !== rootIndexSha) {
      historyUnavailable();
    }
    if (hasOwn(raw.source, 'manifestSha256')
      && raw.source.manifestSha256 !== expectedRelease.sourceManifestSha256) {
      historyUnavailable();
    }
  }
  if (hasOwn(raw, 'indexVersion') && (typeof raw.indexVersion !== 'string' || !raw.indexVersion)) {
    historyUnavailable();
  }
  const layout = raw.layout;
  if (!isObject(layout)) historyUnavailable();
  const directoryMeta = layout.directory;
  if (!isObject(directoryMeta)) historyUnavailable();
  const directoryKey = historyObjectKey('', directoryMeta.key, directoryMeta.sha256);
  if (!Number.isSafeInteger(directoryMeta.bytes) || directoryMeta.bytes < 1
    || directoryMeta.bytes > HISTORY_MAX_DIRECTORY_BYTES) {
    historyUnavailable();
  }
  if (!Array.isArray(layout.shards) || layout.shards.length < 1
    || layout.shards.length > HISTORY_MAX_SHARDS) {
    historyUnavailable();
  }
  const shards = [];
  let cursor = 0;
  for (let i = 0; i < layout.shards.length; i += 1) {
    const item = layout.shards[i];
    if (!isObject(item) || item.index !== i) historyUnavailable();
    const start = item.start;
    const end = item.end;
    const count = item.count;
    if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || !Number.isSafeInteger(count)
      || start !== cursor || end <= start || count !== end - start) {
      historyUnavailable();
    }
    if (!Number.isSafeInteger(item.bytes) || item.bytes < 1 || item.bytes > HISTORY_MAX_SHARD_BYTES) {
      historyUnavailable();
    }
    const key = historyObjectKey('', item.key, item.sha256);
    shards.push({ index: i, start, end, count, bytes: item.bytes, sha256: item.sha256, key });
    cursor = end;
  }
  const totalRows = cursor;
  if (totalRows < 1) historyUnavailable();
  const overlaySchema = layout.overlaySchema === undefined
    ? HISTORY_OVERLAY_SCHEMA : layout.overlaySchema;
  if (overlaySchema !== HISTORY_OVERLAY_SCHEMA) historyUnavailable();
  const overlayPattern = layout.overlayKeyPattern === undefined
    ? 'overlays/{activeVersion}.json' : layout.overlayKeyPattern;
  if (overlayPattern !== 'overlays/{activeVersion}.json') historyUnavailable();
  return {
    pins: { version: pins.version, sourceManifestSha256: pins.sourceManifestSha256, rootIndexSha256: rootIndexSha },
    directoryMeta: { key: directoryKey, sha256: directoryMeta.sha256, bytes: directoryMeta.bytes },
    shards,
    totalRows,
    expectedManifestSha: expectedManifestSha || null,
  };
}

function normalizeHistoryDirectory(raw, manifest) {
  if (!isObject(raw) || raw.schema !== HISTORY_INDEX_SCHEMA) historyUnavailable();
  if (typeof raw.format !== 'string' || !raw.format) historyUnavailable();
  if (raw.firstYear !== FIRST_YEAR || raw.lastYear !== LAST_YEAR) historyUnavailable();
  if (!Array.isArray(raw.years) || raw.years.length !== LAST_YEAR - FIRST_YEAR + 1) historyUnavailable();
  for (let i = 0; i < raw.years.length; i += 1) {
    if (raw.years[i] !== FIRST_YEAR + i) historyUnavailable();
  }
  if (!Array.isArray(raw.provinces) || raw.provinces.length === 0) historyUnavailable();
  const provinces = [];
  for (const item of raw.provinces) {
    if (!Array.isArray(item) || item.length !== 2
      || typeof item[0] !== 'string' || typeof item[1] !== 'string') historyUnavailable();
    provinces.push([item[0], item[1]]);
  }
  if (!Array.isArray(raw.kinds) || raw.kinds.length === 0
    || raw.kinds.some((kind) => typeof kind !== 'string')) historyUnavailable();
  const kinds = raw.kinds.slice();

  if (!Array.isArray(raw.names) || raw.names.length === 0
    || !Array.isArray(raw.nameStart) || !Array.isArray(raw.nameCount)
    || raw.nameStart.length !== raw.names.length
    || raw.nameCount.length !== raw.names.length) historyUnavailable();
  const names = [];
  const rowNames = new Array(manifest.totalRows);
  let nameCursor = 0;
  for (let i = 0; i < raw.names.length; i += 1) {
    const name = raw.names[i];
    const start = raw.nameStart[i];
    const count = raw.nameCount[i];
    if (typeof name !== 'string' || name.length > 256 || /[\x00-\x1f\x7f]/.test(name)) historyUnavailable();
    if (!Number.isSafeInteger(start) || !Number.isSafeInteger(count)
      || start !== nameCursor || count < 1 || start + count > manifest.totalRows) historyUnavailable();
    if (names.length && historyCompareBinary(names[names.length - 1][0], name) >= 0) historyUnavailable();
    for (let idx = start; idx < start + count; idx += 1) rowNames[idx] = name;
    names.push([name, start, count]);
    nameCursor = start + count;
  }
  if (nameCursor !== manifest.totalRows) historyUnavailable();

  if (!Array.isArray(raw.shards) || raw.shards.length !== manifest.shards.length) historyUnavailable();
  const shards = [];
  for (let i = 0; i < raw.shards.length; i += 1) {
    const item = raw.shards[i];
    const meta = manifest.shards[i];
    if (!isObject(item)) historyUnavailable();
    for (const field of ['index', 'start', 'end', 'count', 'key', 'sha256', 'bytes']) {
      if (item[field] !== meta[field]) historyUnavailable();
    }
    shards.push(meta);
  }
  const recordCount = hasOwn(raw, 'recordCount') ? raw.recordCount : manifest.totalRows;
  if (!Number.isSafeInteger(recordCount) || recordCount !== manifest.totalRows) historyUnavailable();
  if (hasOwn(raw, 'identityGroupCount')
    && (!Number.isSafeInteger(raw.identityGroupCount) || raw.identityGroupCount < 1
      || raw.identityGroupCount > manifest.totalRows)) historyUnavailable();
  if (hasOwn(raw, 'sameYearRepresentativeRecords')
    && (!Number.isSafeInteger(raw.sameYearRepresentativeRecords) || raw.sameYearRepresentativeRecords < 0)) {
    historyUnavailable();
  }

  const codes = new Map();
  if (isObject(raw.codes)) {
    for (const [code, ids] of Object.entries(raw.codes)) {
      if (code.length > 256 || /[\x00-\x1f\x7f]/.test(code)) historyUnavailable();
      if (!Array.isArray(ids)
        || ids.some((id) => !Number.isSafeInteger(id) || id < 0 || id >= manifest.totalRows)
        || new Set(ids).size !== ids.length) {
        historyUnavailable();
      }
      codes.set(code, ids.slice());
    }
  } else if (Array.isArray(raw.codes)) {
    for (const pair of raw.codes) {
      if (!Array.isArray(pair) || pair.length !== 2 || typeof pair[0] !== 'string') historyUnavailable();
      const [code, ids] = pair;
      if (code.length > 256 || /[\x00-\x1f\x7f]/.test(code) || codes.has(code)) historyUnavailable();
      if (!Array.isArray(ids)
        || ids.some((id) => !Number.isSafeInteger(id) || id < 0 || id >= manifest.totalRows)
        || new Set(ids).size !== ids.length) {
        historyUnavailable();
      }
      codes.set(code, ids.slice());
    }
  } else {
    historyUnavailable();
  }

  return {
    names,
    rowNames,
    codes,
    provinces,
    kinds,
    shards,
    totalRows: manifest.totalRows,
  };
}

function lookupHistoryDirectory(directory, term) {
  const rankByIdx = new Map();
  const codeIds = directory.codes.get(term);
  if (codeIds) for (const idx of codeIds) rankByIdx.set(idx, 0);

  let lo = 0;
  let hi = directory.names.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const cmp = historyCompareBinary(directory.names[mid][0], term);
    if (cmp === 0) {
      const [, start, count] = directory.names[mid];
      for (let offset = 0; offset < count; offset += 1) {
        if (!rankByIdx.has(start + offset)) rankByIdx.set(start + offset, 1);
      }
      break;
    }
    if (cmp < 0) lo = mid + 1;
    else hi = mid - 1;
  }

  const need = HISTORY_MAX_RESULTS + rankByIdx.size;
  let rank2Count = 0;
  for (const entry of directory.names) {
    if (!entry[0].includes(term)) continue;
    const [, start, count] = entry;
    for (let offset = 0; offset < count; offset += 1) {
      if (!rankByIdx.has(start + offset)) rankByIdx.set(start + offset, 2);
    }
    rank2Count += count;
    if (rank2Count >= need) break;
  }
  return rankByIdx;
}

function decodeHistoryRecord(record, directory) {
  if (!Array.isArray(record) || record.length < 8) historyUnavailable();
  const [nameId, code, levelIdx, provinceId, kindId, year, featureIdPacked, yearsMask] = record;
  if (!Number.isSafeInteger(nameId) || nameId < 0 || nameId >= directory.names.length) {
    historyUnavailable();
  }
  if (typeof code !== 'string' || code.length > 256 || /[\x00-\x1f\x7f]/.test(code)) {
    historyUnavailable();
  }
  if (!Number.isSafeInteger(levelIdx) || levelIdx < 0 || levelIdx >= LEVELS.length) {
    historyUnavailable();
  }
  if (!Number.isSafeInteger(provinceId) || provinceId < 0 || provinceId >= directory.provinces.length) {
    historyUnavailable();
  }
  if (!Number.isSafeInteger(kindId) || kindId < 0 || kindId >= directory.kinds.length) {
    historyUnavailable();
  }
  if (!Number.isSafeInteger(year) || year < FIRST_YEAR || year > LAST_YEAR) historyUnavailable();
  if (typeof yearsMask !== 'string' || !yearsMask) historyUnavailable();
  try {
    if (historyBase64Bytes(yearsMask).length !== 10) historyUnavailable();
  } catch {
    historyUnavailable();
  }
  const featureId = decodeHistoryFeatureId(featureIdPacked);
  const province = directory.provinces[provinceId];
  return {
    featureId,
    code,
    name: directory.names[nameId][0],
    level: LEVELS[levelIdx],
    provinceCode: province[0],
    provinceName: province[1],
    year,
    kind: directory.kinds[kindId],
  };
}

function validateHistoryOverlay(raw, expected) {
  if (!isObject(raw) || raw.schema !== HISTORY_OVERLAY_SCHEMA) historyUnavailable();
  if (raw.baseRootIndexSha256 !== expected.rootIndexSha) historyUnavailable();
  if (raw.sourceManifestSha256 !== expected.sourceManifestSha256) historyUnavailable();
  if (raw.version !== expected.version) historyUnavailable();
  if (raw.baseVersion !== expected.baseVersion) historyUnavailable();
  if (raw.activeVersion !== expected.activeVersion) historyUnavailable();
  if (hasOwn(raw, 'changesSha256') && (typeof raw.changesSha256 !== 'string' || !SHA_RE.test(raw.changesSha256))) {
    historyUnavailable();
  }
  if (!Array.isArray(raw.suppressIdentities)
    || raw.suppressIdentities.length > HISTORY_MAX_SUPPRESSED) historyUnavailable();
  const suppressed = new Set();
  for (const identity of raw.suppressIdentities) {
    if (!Array.isArray(identity) || identity.length !== 6
      || identity.some((item) => typeof item !== 'string' || item.length > 256
        || /[\x00-\x1f\x7f]/.test(item))) {
      historyUnavailable();
    }
    if (suppressed.has(JSON.stringify(identity))) historyUnavailable();
    suppressed.add(JSON.stringify(identity));
  }
  if (!Array.isArray(raw.rows) || raw.rows.length > HISTORY_MAX_OVERLAY_ROWS) historyUnavailable();
  const rows = [];
  for (const item of raw.rows) {
    if (!isObject(item)) historyUnavailable();
    const year = item.year;
    if (!Number.isSafeInteger(year) || year < FIRST_YEAR || year > LAST_YEAR) historyUnavailable();
    rows.push(historyValidatePublicRow(item, year, 'overlay row'));
  }
  return { suppressed, rows };
}

function finalizeHistoryRows(rows, term) {
  const seen = new Set();
  const matched = [];
  for (const row of rows) {
    if (!historyRowMatches(row, term)) continue;
    const dedupe = `${row.year}\u0000${row.featureId}\u0000${historyIdentityKey(row)}`;
    if (seen.has(dedupe)) continue;
    seen.add(dedupe);
    matched.push(row);
  }
  const groups = new Map();
  for (const row of matched) {
    const key = historyIdentityKey(row);
    let group = groups.get(key);
    if (!group) {
      group = [];
      groups.set(key, group);
    }
    group.push(row);
  }
  const reps = [];
  for (const group of groups.values()) {
    let maxYear = group[0].year;
    for (const row of group) if (row.year > maxYear) maxYear = row.year;
    const byFeature = new Map();
    for (const row of group) {
      if (row.year !== maxYear) continue;
      if (!byFeature.has(row.featureId)) byFeature.set(row.featureId, row);
    }
    for (const row of byFeature.values()) reps.push(row);
  }
  const rank = (row) => (row.code === term ? 0 : row.name === term ? 1 : 2);
  reps.sort((a, b) => rank(a) - rank(b)
    || historyCompareBinary(a.name, b.name)
    || historyCompareBinary(a.provinceCode, b.provinceCode)
    || historyCompareBinary(a.level, b.level)
    || historyCompareBinary(a.code, b.code)
    || historyCompareBinary(a.featureId, b.featureId)
    || (a.year - b.year));
  return reps.slice(0, HISTORY_MAX_RESULTS).map((row) => {
    const out = {};
    for (const field of PUBLIC_FIELDS) out[field] = row[field];
    return out;
  });
}

async function readHistoryObject(bucket, key, limit) {
  let raw;
  try {
    raw = await readBytes(bucket, key, limit, '全历史搜索索引');
  } catch (error) {
    if (error instanceof NativeFeaturesError) historyUnavailable();
    throw error;
  }
  if (raw === null) historyUnavailable();
  return raw;
}

// Base immutable history index assets (manifest + directory + shards) are served
// from Pages ASSETS, with paths derived from the verified fixed root pin. Any
// missing/abnormal ASSETS response or oversized body fails closed (503) and
// never falls back to a single-year search path.
async function readHistoryAsset(env, origin, assetPath, limit) {
  const assets = env?.ASSETS;
  if (!assets || typeof assets.fetch !== 'function') historyUnavailable();
  let requestUrl;
  try {
    requestUrl = new URL(assetPath, typeof origin === 'string' && origin ? origin : 'https://assets.local');
  } catch {
    historyUnavailable();
  }
  let response;
  try {
    response = await assets.fetch(new Request(requestUrl.toString(), { method: 'GET' }));
  } catch {
    historyUnavailable();
  }
  if (!response || response.status !== 200) historyUnavailable();
  let bytes;
  try {
    const buffer = await response.arrayBuffer();
    bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  } catch {
    historyUnavailable();
  }
  if (!(bytes instanceof Uint8Array) || bytes.byteLength > limit) historyUnavailable();
  return bytes;
}

function parseHistoryJson(raw, label) {
  try {
    return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(raw));
  } catch {
    historyUnavailable();
  }
}

// Returns {mode:'legacy'} when no native root exists (caller keeps legacy
// auto-1999), {mode:'phase', years, year} when a phase root is selected
// (caller keeps phase baseline), or {mode:'full', results} for the pinned
// full-history manifest/directory/shards/overlay projection. Any missing,
// mismatched or corrupt full index fails closed with retryable 503 instead of
// a fake auto-1999/2026 fallback.
export async function searchNativeHistory(env, term, origin = null) {
  if (typeof term !== 'string' || !term || term.length > 64) {
    fail(400, 'invalid_request', '搜索关键词须为 1 至 64 个有效字符');
  }
  const scopedEnv = budgetedEnv(env, NATIVE_FEATURE_LIMITS.maxR2Subrequests);
  let loaded;
  try {
    loaded = await loadRootContract(scopedEnv);
  } catch (error) {
    if (error instanceof NativeFeaturesError && error.code === 'not_built') {
      return { mode: 'legacy' };
    }
    throw error;
  }
  const contract = loaded.contract;
  if (contract.mode === 'phase') {
    const years = Array.isArray(contract?.coverage?.years)
      ? [...new Set(contract.coverage.years.map(Number).filter((year) =>
        Number.isInteger(year) && year >= FIRST_YEAR && year <= LAST_YEAR))].sort((a, b) => a - b)
      : [];
    if (!years.length) fail(503, 'unavailable', '目录暂不可用');
    return { mode: 'phase', years, year: years[0] };
  }
  const rootIndexSha = contract.rootIndexSha256;
  if (typeof rootIndexSha !== 'string' || !SHA_RE.test(rootIndexSha)) historyUnavailable();
  const assetPrefix = `${HISTORY_ASSET_PREFIX}${rootIndexSha}/`;
  const overlayPrefix = `${HISTORY_KEY_PREFIX}${rootIndexSha}/`;

  // Required static package pointer: manifest bytes must match the pinned SHA.
  const manifestPin = typeof env?.SEARCH_HISTORY_MANIFEST_SHA256 === 'string'
    ? env.SEARCH_HISTORY_MANIFEST_SHA256.trim().toLowerCase() : '';
  if (!manifestPin || !SHA_RE.test(manifestPin)) historyUnavailable();
  const manifestBytes = await readHistoryAsset(env, origin, `${assetPrefix}manifest.json`,
    HISTORY_MAX_MANIFEST_BYTES);
  if (await sha256Hex(manifestBytes) !== manifestPin) historyUnavailable();
  const manifestRaw = parseHistoryJson(manifestBytes, 'index manifest');
  const manifest = parseHistoryManifest(manifestRaw, rootIndexSha, manifestPin);

  const directoryBytes = await readHistoryAsset(env, origin,
    `${assetPrefix}${manifest.directoryMeta.key}`, HISTORY_MAX_DIRECTORY_BYTES);
  if (directoryBytes.byteLength !== manifest.directoryMeta.bytes) historyUnavailable();
  if (await sha256Hex(directoryBytes) !== manifest.directoryMeta.sha256) historyUnavailable();
  const directoryRaw = parseHistoryJson(directoryBytes, 'index directory');
  const directory = normalizeHistoryDirectory(directoryRaw, manifest);

  const rankByIdx = lookupHistoryDirectory(directory, term);
  const neededShards = new Set();
  for (const idx of rankByIdx.keys()) {
    let lo = 0;
    let hi = manifest.shards.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (manifest.shards[mid].start <= idx) lo = mid;
      else hi = mid - 1;
    }
    neededShards.add(lo);
  }
  const shardRows = new Map();
  for (const shardIndex of [...neededShards].sort((a, b) => a - b)) {
    const meta = manifest.shards[shardIndex];
    const raw = await readHistoryAsset(env, origin, `${assetPrefix}${meta.key}`, HISTORY_MAX_SHARD_BYTES);
    if (raw.byteLength !== meta.bytes) historyUnavailable();
    if (await sha256Hex(raw) !== meta.sha256) historyUnavailable();
    const parsed = parseHistoryJson(raw, `index shard ${shardIndex}`);
    if (!isObject(parsed) || !Array.isArray(parsed.rows) || parsed.rows.length !== meta.count) {
      historyUnavailable();
    }
    shardRows.set(shardIndex, parsed.rows);
  }
  const baseRows = [];
  for (const [ordinal, _rank] of rankByIdx) {
    let lo = 0;
    let hi = manifest.shards.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (manifest.shards[mid].start <= ordinal) lo = mid;
      else hi = mid - 1;
    }
    const meta = manifest.shards[lo];
    const rows = shardRows.get(lo);
    if (!rows) historyUnavailable();
    const record = rows[ordinal - meta.start];
    if (!record) historyUnavailable();
    baseRows.push(decodeHistoryRecord(record, directory));
  }

  let rows = baseRows;
  if (contract.updateState && !isObject(contract.updateState.scopes)) historyUnavailable();
  const activeUpdateScopes = contract.updateState && Object.keys(contract.updateState.scopes).length > 0;
  if (activeUpdateScopes) {
    const activeVersion = searchContractActiveVersion(contract);
    if (typeof activeVersion !== 'string' || !SHA_RE.test(activeVersion)) historyUnavailable();
    // Overlays remain live R2 objects keyed by the verified active version pin.
    const overlayBucket = bucketOf(scopedEnv);
    const overlayBytes = await readHistoryObject(overlayBucket,
      `${overlayPrefix}overlays/${activeVersion}.json`, HISTORY_MAX_OVERLAY_BYTES);
    const overlayRaw = parseHistoryJson(overlayBytes, 'index overlay');
    const overlay = validateHistoryOverlay(overlayRaw, {
      rootIndexSha,
      sourceManifestSha256: manifest.pins.sourceManifestSha256,
      version: manifest.pins.version,
      baseVersion: contract.baseVersion,
      activeVersion,
    });
    rows = [];
    for (const row of baseRows) {
      if (overlay.suppressed.has(historyIdentityKey(row))) continue;
      rows.push(row);
    }
    for (const row of overlay.rows) rows.push(row);
  }
  return { mode: 'full', results: finalizeHistoryRows(rows, term) };
}

export default {
  handleNativeFeatures, loadNativeFeatures, loadNativeRootContract,
  lookupNativeFeatureForProposal, handleNativeFeaturesMeta,
};
