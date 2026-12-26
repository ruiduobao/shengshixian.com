// Immutable per-feature update layer for native-precision features.
//
// Storage (all under R2 env.DATA):
//   native-features/updates/current.json
//   native-features/updates/versions/<raw-json-sha>.json
//   native-features/updates/manifests/<year>/<level>/<raw-json-sha>.json
//   native-features/patches/<year>/<level>/<raw-json-sha>.json
//
// The base native-features tree (index.json, index/<year>.json, shards/,
// scopes/, chunks/) is never rewritten. Manifests contain at most one active
// patch per identity tuple (sourceTable, level, year, featureId), so reads
// never walk a patch chain. This module is self-contained; the caller passes
// a bucket, failure callback and optional limits.

import { validatePublicationMetadata } from './native-publication-binding.mjs';

export const UPDATE_SCHEMA = 'ctamap-native-feature-updates-v1';
export const UPDATE_MANIFEST_SCHEMA = 'ctamap-native-feature-update-manifest-v1';
export const PATCH_SCHEMA = 'ctamap-native-feature-patch-v1';
export const PATCH_SCHEMA_V2 = 'ctamap-native-feature-patch-v2';
export const UPDATE_PREFIX = 'native-features/updates/';
export const PATCH_PREFIX = 'native-features/patches/';

export const UPDATE_LIMITS = Object.freeze({
  maxCurrentBytes: 512 * 1024,
  maxVersionBytes: 512 * 1024,
  maxManifestBytes: 4 * 1024 * 1024,
  maxPatchBytes: 8 * 1024 * 1024,
  maxPatchEntries: 20000,
});

const YEAR_RE = /^[0-9]{4}$/;
const CODE_RE = /^[0-9]{6}$/;
const SHA_RE = /^[0-9a-f]{64}$/;
const LEVELS = Object.freeze(['province', 'prefecture', 'county']);
const PUBLIC_FIELDS = Object.freeze([
  'featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind',
]);
const V2_PATCH_TOP_KEYS = Object.freeze([
  'schema', 'sourceTable', 'year', 'level', 'featureId', 'baseVersion',
  'sourceFid', 'baseFeatureSha256', 'from', 'to',
]);
const V2_SIDE_KEYS = Object.freeze([
  'provinceCode', 'bbox', 'featureSha256', 'geometrySha256', 'geometryBytes',
  'geometryEncoding', 'geometryPrecision', 'geometryCrs',
]);
const V2_TO_KEYS = Object.freeze([...V2_SIDE_KEYS, 'feature']);
const GEOMETRY_ENCODING = 'geojson';
const GEOMETRY_PRECISION = 'native';
const GEOMETRY_CRS = 'EPSG:4326';
const SOURCE_TABLE_RE = /^T([0-9]{4})_(province|prefecture|county)$/;
const MANIFEST_KEY_RE = /^native-features\/updates\/manifests\/([0-9]{4})\/(province|prefecture|county)\/([0-9a-f]{64})\.json$/;
const PATCH_KEY_RE = /^native-features\/patches\/([0-9]{4})\/(province|prefecture|county)\/([0-9a-f]{64})\.json$/;

export class NativeFeatureUpdateError extends Error {
  constructor(status, code, message, context = null) {
    super(message);
    this.name = 'NativeFeatureUpdateError';
    this.status = status;
    this.code = code;
    this.context = context;
  }
}

function defaultFail(status, code, message, context = null) {
  throw new NativeFeatureUpdateError(status, code, message, context);
}

function raise(fail, status, code, message, context = null) {
  if (typeof fail === 'function') fail(status, code, message, context);
  throw new NativeFeatureUpdateError(status, code, message, context);
}

function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function hasOwn(value, key) {
  return Object.prototype.hasOwnProperty.call(value, key);
}

function nowFail(options) {
  return typeof options?.fail === 'function' ? options.fail : defaultFail;
}

function limitsOf(options) {
  const source = isObject(options?.limits) ? options.limits : {};
  const out = {};
  for (const key of Object.keys(UPDATE_LIMITS)) {
    const value = source[key];
    out[key] = Number.isSafeInteger(value) && value > 0 ? value : UPDATE_LIMITS[key];
  }
  return out;
}

export function stableStringify(value) {
  if (value === null || typeof value !== 'object') return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(stableStringify).join(',')}]`;
  const keys = Object.keys(value).sort();
  return `{${keys.map((key) => `${JSON.stringify(key)}:${stableStringify(value[key])}`).join(',')}}`;
}

export async function sha256Hex(bytes, fail = defaultFail) {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle || typeof subtle.digest !== 'function') {
    raise(fail, 503, 'unavailable', '原生要素校验服务暂不可用');
  }
  let digest;
  try {
    digest = await subtle.digest('SHA-256', bytes);
  } catch {
    raise(fail, 503, 'unavailable', '原生要素校验失败');
  }
  const view = new Uint8Array(digest);
  let output = '';
  for (let index = 0; index < view.length; index += 1) {
    output += view[index].toString(16).padStart(2, '0');
  }
  return output;
}

function validSha(value) {
  return typeof value === 'string' && SHA_RE.test(value);
}

function validFeatureId(value) {
  return typeof value === 'string' && value.length > 0 && value.length <= 256
    && !/[\x00-\x1f\x7f]/.test(value);
}

function parseJsonBytes(bytes, label, fail) {
  let text;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch {
    raise(fail, 503, 'corrupt', `${label}编码无效`);
  }
  try {
    return JSON.parse(text);
  } catch {
    raise(fail, 503, 'corrupt', `${label}格式无效`);
  }
}

async function readObjectBytes(bucket, key, limit, label, fail) {
  if (!bucket || typeof bucket.get !== 'function') {
    raise(fail, 503, 'unavailable', '原生要素更新对象存储暂不可用');
  }
  let object;
  try {
    object = await bucket.get(key);
  } catch (error) {
    if (error && typeof error === 'object' && typeof error.status === 'number'
      && typeof error.code === 'string') {
      throw error;
    }
    const status = Number(error?.status ?? error?.statusCode);
    if (status === 401 || status === 403) raise(fail, 403, 'forbidden', '无权读取原生要素更新数据');
    raise(fail, 503, 'unavailable', `${label}暂不可用`);
  }
  if (object === null || object === undefined) return null;
  if (Number.isInteger(object.size) && object.size > limit) {
    raise(fail, 413, 'too_large', `${label}体积过大`);
  }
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
    if (error && typeof error === 'object' && typeof error.status === 'number'
      && typeof error.code === 'string') {
      throw error;
    }
    raise(fail, 503, 'unavailable', `${label}暂不可用`);
  }
  if (bytes.byteLength > limit) raise(fail, 413, 'too_large', `${label}体积过大`);
  if (Number.isInteger(object.size) && object.size >= 0 && object.size !== bytes.byteLength) {
    raise(fail, 503, 'corrupt', `${label}体积不一致`);
  }
  return bytes;
}

function normalizeBBox(value, label, fail, { allowNull = true } = {}) {
  if (value === null) {
    if (allowNull) return null;
    raise(fail, 503, 'corrupt', `${label}不能为空`);
  }
  if (!Array.isArray(value) || value.length !== 4
    || value.some((item) => typeof item !== 'number' || !Number.isFinite(item))) {
    raise(fail, 503, 'corrupt', `${label}无效`);
  }
  if (value[0] < -180 || value[2] > 180 || value[1] < -90 || value[3] > 90) {
    raise(fail, 503, 'corrupt', `${label}超出 WGS84 范围`);
  }
  if (value[0] > value[2] || value[1] > value[3]) {
    raise(fail, 503, 'corrupt', `${label}范围无效`);
  }
  return [value[0], value[1], value[2], value[3]];
}

function sameBBox(a, b, tolerance = 1e-9) {
  if (a === null || b === null) return a === b;
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== 4 || b.length !== 4) return false;
  for (let index = 0; index < 4; index += 1) {
    if (Math.abs(a[index] - b[index]) > tolerance) return false;
  }
  return true;
}

function scanGeometry(geometry, label, fail) {
  if (geometry === null) return null;
  if (!isObject(geometry)) raise(fail, 503, 'corrupt', `${label}几何无效`);
  const keys = Object.keys(geometry);
  if (keys.length !== 2 || !hasOwn(geometry, 'type') || !hasOwn(geometry, 'coordinates')) {
    raise(fail, 503, 'corrupt', `${label}几何字段无效`);
  }
  const type = geometry.type;
  if (type !== 'Polygon' && type !== 'MultiPolygon') {
    raise(fail, 503, 'corrupt', `${label}几何类型无效`);
  }
  if (!Array.isArray(geometry.coordinates)) {
    raise(fail, 503, 'corrupt', `${label}几何坐标无效`);
  }
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  let points = 0;

  function scanRing(ring) {
    if (!Array.isArray(ring)) raise(fail, 503, 'corrupt', `${label}几何环无效`);
    for (const position of ring) {
      if (!Array.isArray(position) || position.length < 2
        || position.some((value) => typeof value !== 'number' || !Number.isFinite(value))) {
        raise(fail, 503, 'corrupt', `${label}几何坐标无效`);
      }
      const x = position[0];
      const y = position[1];
      if (x < -180 || x > 180 || y < -90 || y > 90) {
        raise(fail, 503, 'corrupt', `${label}几何坐标超出 WGS84 范围`);
      }
      if (x < minX) minX = x;
      if (x > maxX) maxX = x;
      if (y < minY) minY = y;
      if (y > maxY) maxY = y;
      points += 1;
    }
  }

  function scanPolygon(polygon) {
    if (!Array.isArray(polygon)) raise(fail, 503, 'corrupt', `${label}几何多边形无效`);
    for (const ring of polygon) scanRing(ring);
  }

  if (type === 'Polygon') {
    scanPolygon(geometry.coordinates);
  } else {
    for (const polygon of geometry.coordinates) scanPolygon(polygon);
  }
  if (points === 0) raise(fail, 503, 'corrupt', `${label}几何无坐标`);
  return [minX, minY, maxX, maxY];
}

export function bboxOfGeometry(geometry, fail = defaultFail) {
  return scanGeometry(geometry, '要素', fail);
}

function validatePublicFeature(raw, label, fail) {
  if (!isObject(raw) || raw.type !== 'Feature' || !isObject(raw.properties)) {
    raise(fail, 503, 'corrupt', `${label}格式无效`);
  }
  const topKeys = Object.keys(raw);
  if (topKeys.length !== 3 || !hasOwn(raw, 'type') || !hasOwn(raw, 'properties')
    || !hasOwn(raw, 'geometry')) {
    raise(fail, 503, 'corrupt', `${label}字段无效`);
  }
  const source = raw.properties;
  const propKeys = Object.keys(source);
  if (propKeys.length !== PUBLIC_FIELDS.length) {
    raise(fail, 503, 'corrupt', `${label}属性字段无效`);
  }
  for (const field of PUBLIC_FIELDS) {
    if (!hasOwn(source, field)) raise(fail, 503, 'corrupt', `${label}属性字段无效`);
  }
  if (!validFeatureId(source.featureId)) {
    raise(fail, 503, 'corrupt', `${label}要素标识无效`);
  }
  if (typeof source.level !== 'string' || !LEVELS.includes(source.level)) {
    raise(fail, 503, 'corrupt', `${label}层级字段无效`);
  }
  const yearValue = source.year;
  const validYear = (typeof yearValue === 'number' && Number.isInteger(yearValue)
      && yearValue >= 1949 && yearValue <= 2026)
    || (typeof yearValue === 'string' && /^(?:19[4-9][0-9]|20[0-2][0-9])$/.test(yearValue));
  if (!validYear) raise(fail, 503, 'corrupt', `${label}年度字段无效`);
  for (const field of ['code', 'name', 'provinceName', 'kind']) {
    const value = source[field];
    if (value !== null && (typeof value !== 'string' || value.length > 512
      || /[\x00-\x1f\x7f]/.test(value))) {
      raise(fail, 503, 'corrupt', `${label}${field}字段无效`);
    }
  }
  const provinceCode = source.provinceCode;
  if (provinceCode !== null && provinceCode !== ''
    && (typeof provinceCode !== 'string' || !CODE_RE.test(provinceCode))) {
    raise(fail, 503, 'corrupt', `${label}省码字段无效`);
  }
  const properties = {};
  for (const field of PUBLIC_FIELDS) properties[field] = source[field];
  let geometry = null;
  if (raw.geometry !== null) {
    scanGeometry(raw.geometry, label, fail);
    geometry = {
      type: raw.geometry.type,
      coordinates: raw.geometry.coordinates,
    };
  }
  return { type: 'Feature', properties, geometry };
}

export async function featureSha256(feature, fail = defaultFail) {
  const normalized = validatePublicFeature(feature, '要素', fail);
  const bytes = new TextEncoder().encode(stableStringify(normalized));
  return await sha256Hex(bytes, fail);
}

export async function rawFeatureSha256(feature, fail = defaultFail) {
  const normalized = validatePublicFeature(feature, '要素', fail);
  const bytes = new TextEncoder().encode(JSON.stringify(normalized));
  return await sha256Hex(bytes, fail);
}

async function featureDigestMatches(feature, expected, fail, label) {
  if (!validSha(expected)) raise(fail, 503, 'corrupt', `${label}字段无效`);
  const canonical = await featureSha256(feature, fail);
  if (canonical === expected) return true;
  const raw = await rawFeatureSha256(feature, fail);
  return raw === expected;
}

function normalizeProvinceCode(value, label, fail) {
  if (value === null) return null;
  if (typeof value !== 'string' || !CODE_RE.test(value)) {
    raise(fail, 503, 'corrupt', `${label}无效`);
  }
  return value;
}

function normalizeSourceFid(value, label, fail) {
  if (!isObject(value) || !hasOwn(value, 'base') || !hasOwn(value, 'next')) {
    raise(fail, 503, 'corrupt', `${label}无效`);
  }
  const out = {};
  for (const key of ['base', 'next']) {
    const item = value[key];
    if (item !== null && (!Number.isSafeInteger(item) || item < 0)) {
      raise(fail, 503, 'corrupt', `${label}无效`);
    }
    out[key] = item;
  }
  return out;
}

function validateSourceTable(value, year, level, fail, label) {
  if (typeof value !== 'string') raise(fail, 503, 'corrupt', `${label}源表无效`);
  const match = SOURCE_TABLE_RE.exec(value);
  if (!match || Number(match[1]) !== year || match[2] !== level) {
    raise(fail, 503, 'corrupt', `${label}源表与年份/层级不一致`);
  }
  return value;
}

function normalizeReview(value, label, fail) {
  if (value === null) return null;
  if (!isObject(value)) raise(fail, 503, 'corrupt', `${label}无效`);
  return value;
}

function scopeRefKey(year, level, sha) {
  return `${UPDATE_PREFIX}manifests/${year}/${level}/${sha}.json`;
}

function patchRefKey(year, level, sha) {
  return `${PATCH_PREFIX}${year}/${level}/${sha}.json`;
}

function normalizeScopeRef(raw, scopeKey, limits, fail) {
  if (!isObject(raw)) raise(fail, 503, 'corrupt', '原生要素更新范围索引无效');
  if (!validSha(raw.sha256)) raise(fail, 503, 'corrupt', '原生要素更新范围索引摘要无效');
  const match = MANIFEST_KEY_RE.exec(raw.key || '');
  if (!match || `${match[1]}/${match[2]}` !== scopeKey || match[3] !== raw.sha256) {
    raise(fail, 503, 'corrupt', '原生要素更新范围索引路径无效');
  }
  if (!Number.isSafeInteger(raw.bytes) || raw.bytes < 1 || raw.bytes > limits.maxManifestBytes) {
    raise(fail, 503, 'corrupt', '原生要素更新范围索引体积无效');
  }
  return { key: raw.key, bytes: raw.bytes, sha256: raw.sha256 };
}

function validateVersionSnapshot(raw, fail) {
  if (!isObject(raw)) raise(fail, 503, 'corrupt', '原生要素更新版本无效');
  if (raw.schema !== UPDATE_SCHEMA) raise(fail, 503, 'corrupt', '原生要素更新版本 schema 无效');
  if (hasOwn(raw, 'version')) {
    raise(fail, 503, 'corrupt', '原生要素更新版本不得包含自身 version');
  }
  if (!validSha(raw.baseVersion)) raise(fail, 503, 'corrupt', '原生要素更新版本缺少 baseVersion');
  if (raw.parentVersion !== null && !validSha(raw.parentVersion)) {
    raise(fail, 503, 'corrupt', '原生要素更新版本 parentVersion 无效');
  }
  if (!isObject(raw.scopes)) raise(fail, 503, 'corrupt', '原生要素更新版本缺少 scopes');
  // Optional minimal publication metadata (new writer). Legacy version files
  // without this field remain valid for existing active chains/consumers; the
  // public snapshot view below deliberately omits publication/job internals.
  if (hasOwn(raw, 'publication')) {
    const publication = validatePublicationMetadata(raw.publication);
    if (!publication) raise(fail, 503, 'corrupt', '原生要素更新版本 publication 元数据无效');
    if (publication.parent_version !== raw.parentVersion) {
      raise(fail, 503, 'corrupt', '原生要素更新版本 publication parent 不一致');
    }
    const scopeRef = isObject(raw.scopes[publication.scope_key]) ? raw.scopes[publication.scope_key] : null;
    if (!scopeRef || scopeRef.sha256 !== publication.manifest_sha256) {
      raise(fail, 503, 'corrupt', '原生要素更新版本 publication scope/manifest 不一致');
    }
  }
  return {
    schema: raw.schema,
    baseVersion: raw.baseVersion,
    parentVersion: raw.parentVersion,
    scopes: raw.scopes,
  };
}

function validateCurrent(raw, fail) {
  if (!isObject(raw)) raise(fail, 503, 'corrupt', '原生要素更新当前指针无效');
  if (raw.schema !== UPDATE_SCHEMA) raise(fail, 503, 'corrupt', '原生要素更新当前指针 schema 无效');
  if (!Number.isSafeInteger(raw.generation) || raw.generation < 0) {
    raise(fail, 503, 'corrupt', '原生要素更新当前指针 generation 无效');
  }
  if (!validSha(raw.version)) raise(fail, 503, 'corrupt', '原生要素更新当前指针 version 无效');
  const out = { schema: raw.schema, generation: raw.generation, version: raw.version };
  if (hasOwn(raw, 'baseVersion')) {
    if (!validSha(raw.baseVersion)) raise(fail, 503, 'corrupt', '原生要素更新当前指针 baseVersion 无效');
    out.baseVersion = raw.baseVersion;
  }
  if (hasOwn(raw, 'parentVersion')) {
    if (raw.parentVersion !== null && !validSha(raw.parentVersion)) {
      raise(fail, 503, 'corrupt', '原生要素更新当前指针 parentVersion 无效');
    }
    out.parentVersion = raw.parentVersion;
  }
  if (hasOwn(raw, 'scopes')) {
    if (!isObject(raw.scopes)) raise(fail, 503, 'corrupt', '原生要素更新当前指针 scopes 无效');
    out.scopes = raw.scopes;
  }
  if (hasOwn(raw, 'activatedVersions')) {
    if (!Array.isArray(raw.activatedVersions) || raw.activatedVersions.length > 256) {
      raise(fail, 503, 'corrupt', '原生要素更新当前指针 activatedVersions 无效');
    }
    const seen = new Set();
    const versions = [];
    for (const item of raw.activatedVersions) {
      if (!validSha(item) || seen.has(item)) {
        raise(fail, 503, 'corrupt', '原生要素更新当前指针 activatedVersions 无效');
      }
      seen.add(item);
      versions.push(item);
    }
    out.activatedVersions = versions;
  }
  return out;
}

function validateScopes(scopes, limits, fail) {
  if (!isObject(scopes)) raise(fail, 503, 'corrupt', '原生要素更新版本 scopes 无效');
  const normalized = {};
  for (const scopeKey of Object.keys(scopes)) {
    const match = /^([0-9]{4})\/(province|prefecture|county)$/.exec(scopeKey);
    if (!match) raise(fail, 503, 'corrupt', '原生要素更新版本 scopes 键无效');
    const ref = normalizeScopeRef(scopes[scopeKey], scopeKey, limits, fail);
    normalized[scopeKey] = ref;
  }
  return normalized;
}

export async function loadActivation(options = {}) {
  const fail = nowFail(options);
  const limits = limitsOf(options);
  const bucket = options.bucket;
  const baseVersion = options.baseVersion;
  if (!validSha(baseVersion)) raise(fail, 503, 'corrupt', '原生要素更新基线版本无效');
  const explicitVersion = options.explicitVersion ?? null;
  if (explicitVersion !== null && !validSha(explicitVersion)) {
    raise(fail, 400, 'invalid_request', '更新版本必须是 64 位小写十六进制');
  }

  const currentBytes = await readObjectBytes(
    bucket, `${UPDATE_PREFIX}current.json`, limits.maxCurrentBytes, '原生要素更新当前指针', fail,
  );
  if (currentBytes === null) {
    if (explicitVersion !== null) {
      raise(fail, 404, 'not_found', '未找到已激活的原生要素更新版本');
    }
    return null;
  }
  const rawCurrent = parseJsonBytes(currentBytes, '原生要素更新当前指针', fail);
  const current = validateCurrent(rawCurrent, fail);
  let version = current.version;
  if (explicitVersion !== null) {
    const activated = new Set([current.version, ...(current.activatedVersions || [])]);
    if (!activated.has(explicitVersion)) {
      raise(fail, 404, 'not_found', '未找到已激活的原生要素更新版本');
    }
    version = explicitVersion;
  }

  const versionKey = `${UPDATE_PREFIX}versions/${version}.json`;
  const versionBytes = await readObjectBytes(
    bucket, versionKey, limits.maxVersionBytes, '原生要素更新版本', fail,
  );
  if (versionBytes === null) {
    if (explicitVersion !== null) raise(fail, 404, 'not_found', '未找到指定原生要素更新版本');
    raise(fail, 503, 'unavailable', '原生要素更新版本暂不可用');
  }
  if (!validSha(version)) raise(fail, 503, 'corrupt', '原生要素更新版本摘要无效');
  if (await sha256Hex(versionBytes, fail) !== version) {
    raise(fail, 503, 'corrupt', '原生要素更新版本摘要校验失败');
  }
  const rawSnapshot = parseJsonBytes(versionBytes, '原生要素更新版本', fail);
  const snapshot = validateVersionSnapshot(rawSnapshot, fail);
  const scopes = validateScopes(snapshot.scopes, limits, fail);

  if (current !== null) {
    if (hasOwn(current, 'baseVersion') && current.baseVersion !== snapshot.baseVersion) {
      raise(fail, 503, 'corrupt', '原生要素更新当前指针 baseVersion 不一致');
    }
    // parentVersion/scopes on the current pointer describe the current version
    // only. When an older activated version is explicitly selected, they must
    // not be compared against that historical snapshot; legacy minimal pointers
    // (schema/generation/version/activatedVersions) stay valid for all history.
    if (version === current.version) {
      if (hasOwn(current, 'parentVersion') && current.parentVersion !== snapshot.parentVersion) {
        raise(fail, 503, 'corrupt', '原生要素更新当前指针 parentVersion 不一致');
      }
      if (hasOwn(current, 'scopes')
        && stableStringify(current.scopes) !== stableStringify(snapshot.scopes)) {
        raise(fail, 503, 'corrupt', '原生要素更新当前指针 scopes 不一致');
      }
    }
  }
  if (snapshot.baseVersion !== baseVersion) {
    raise(fail, 409, 'stale_base_version', '原生要素更新版本基线不匹配');
  }
  return {
    activeVersion: version,
    baseVersion: snapshot.baseVersion,
    parentVersion: snapshot.parentVersion,
    scopes,
    generation: current ? current.generation : null,
    explicit: explicitVersion !== null,
  };
}

function validateManifestBase(raw, expected) {
  const fail = expected.fail;
  if (!isObject(raw)) raise(fail, 503, 'corrupt', '原生要素更新清单缺少 base');
  if (!validSha(raw.baseVersion)) raise(fail, 503, 'corrupt', '原生要素更新清单 baseVersion 无效');
  if (!validSha(raw.rootIndexSha256)) raise(fail, 503, 'corrupt', '原生要素更新清单 rootIndexSha256 无效');
  if (raw.manifestSha256 !== null && !validSha(raw.manifestSha256)) {
    raise(fail, 503, 'corrupt', '原生要素更新清单 manifestSha256 无效');
  }
  return {
    baseVersion: raw.baseVersion,
    rootIndexSha256: raw.rootIndexSha256,
    manifestSha256: raw.manifestSha256,
  };
}

function optionalProvince(entry, key, nestedKey, fail, label) {
  if (hasOwn(entry, key)) return normalizeProvinceCode(entry[key], label, fail);
  if (hasOwn(entry, nestedKey) && isObject(entry[nestedKey]) && hasOwn(entry[nestedKey], 'provinceCode')) {
    return normalizeProvinceCode(entry[nestedKey].provinceCode, label, fail);
  }
  return undefined;
}

function optionalManifestBBox(entry, key, nestedKey, fail, label) {
  if (hasOwn(entry, key)) {
    if (entry[key] === undefined) raise(fail, 503, 'corrupt', `${label}无效`);
    return normalizeBBox(entry[key], label, fail);
  }
  if (hasOwn(entry, nestedKey) && isObject(entry[nestedKey]) && hasOwn(entry[nestedKey], 'bbox')) {
    return normalizeBBox(entry[nestedKey].bbox, label, fail);
  }
  return undefined;
}

function validateManifestEntry(raw, expected, fail, limits) {
  if (!isObject(raw)) raise(fail, 503, 'corrupt', '原生要素更新清单条目无效');
  if (!validSha(raw.sha256)) raise(fail, 503, 'corrupt', '原生要素更新清单条目摘要无效');
  if (raw.key !== patchRefKey(expected.year, expected.level, raw.sha256)) {
    raise(fail, 503, 'corrupt', '原生要素更新清单条目路径无效');
  }
  if (!Number.isSafeInteger(raw.bytes) || raw.bytes < 1 || raw.bytes > limits.maxPatchBytes) {
    raise(fail, 503, 'corrupt', '原生要素更新清单条目体积无效');
  }
  if (!validFeatureId(raw.featureId)) raise(fail, 503, 'corrupt', '原生要素更新清单条目标识无效');
  validateSourceTable(raw.sourceTable, expected.year, expected.level, fail, '原生要素更新清单条目');

  const entry = {
    key: raw.key,
    bytes: raw.bytes,
    sha256: raw.sha256,
    featureId: raw.featureId,
    sourceTable: raw.sourceTable,
  };
  const fromProvince = optionalProvince(raw, 'fromProvince', 'from', fail, '原生要素更新清单 fromProvince');
  const toProvince = optionalProvince(raw, 'toProvince', 'to', fail, '原生要素更新清单 toProvince');
  if (fromProvince !== undefined) entry.fromProvince = fromProvince;
  if (toProvince !== undefined) entry.toProvince = toProvince;
  const oldBBox = optionalManifestBBox(raw, 'oldBBox', 'from', fail, '原生要素更新清单 oldBBox');
  const newBBox = optionalManifestBBox(raw, 'newBBox', 'to', fail, '原生要素更新清单 newBBox');
  if (oldBBox !== undefined) entry.oldBBox = oldBBox;
  if (newBBox !== undefined) entry.newBBox = newBBox;
  if (hasOwn(raw, 'baseFeatureSha256')) {
    if (raw.baseFeatureSha256 !== null && !validSha(raw.baseFeatureSha256)) {
      raise(fail, 503, 'corrupt', '原生要素更新清单 baseFeatureSha256 无效');
    }
    entry.baseFeatureSha256 = raw.baseFeatureSha256;
  }
  if (hasOwn(raw, 'sourceFid')) {
    entry.sourceFid = normalizeSourceFid(raw.sourceFid, '原生要素更新清单 sourceFid', fail);
  }
  if (hasOwn(raw, 'catalogueOnly')) {
    if (typeof raw.catalogueOnly !== 'boolean') {
      raise(fail, 503, 'corrupt', '原生要素更新清单 catalogueOnly 无效');
    }
    entry.catalogueOnly = raw.catalogueOnly;
  }
  if (hasOwn(raw, 'review')) entry.review = normalizeReview(raw.review, '原生要素更新清单 review', fail);
  if (hasOwn(raw, 'op')) {
    if (typeof raw.op !== 'string' || raw.op.length === 0 || raw.op.length > 32) {
      raise(fail, 503, 'corrupt', '原生要素更新清单 op 无效');
    }
    entry.op = raw.op;
  }
  return entry;
}

function validateScopeManifest(raw, expected, fail, limits) {
  if (!isObject(raw)) raise(fail, 503, 'corrupt', '原生要素更新清单无效');
  if (raw.schema !== UPDATE_MANIFEST_SCHEMA) raise(fail, 503, 'corrupt', '原生要素更新清单 schema 无效');
  if (raw.year !== expected.year || raw.level !== expected.level) {
    raise(fail, 503, 'corrupt', '原生要素更新清单年份/层级不一致');
  }
  const base = validateManifestBase(raw.base, { fail });
  if (!Array.isArray(raw.patches)) raise(fail, 503, 'corrupt', '原生要素更新清单缺少 patches');
  if (raw.patches.length > limits.maxPatchEntries) {
    raise(fail, 413, 'too_large', '原生要素更新清单补丁数量过多');
  }
  const entries = [];
  const byFeature = new Map();
  const identities = new Set();
  for (const item of raw.patches) {
    const entry = validateManifestEntry(item, expected, fail, limits);
    const identity = `${entry.sourceTable}\u0000${expected.year}\u0000${expected.level}\u0000${entry.featureId}`;
    if (identities.has(identity) || byFeature.has(entry.featureId)) {
      raise(fail, 503, 'corrupt', '原生要素更新清单同一身份存在多个补丁');
    }
    identities.add(identity);
    byFeature.set(entry.featureId, entry);
    entries.push(entry);
  }
  // Same source-table row FID must resolve to at most one feature identity per
  // snapshot side. Base and next are checked separately so a real move that
  // changes FID (base != next) and a delete/add reusing a FID across snapshots
  // remain valid.
  const sourceFidClaims = new Map();
  for (const entry of entries) {
    if (!hasOwn(entry, 'sourceFid')) continue;
    for (const side of ['base', 'next']) {
      const fid = entry.sourceFid[side];
      if (fid === null || fid === undefined) continue;
      const key = `${side}:${fid}`;
      const existing = sourceFidClaims.get(key);
      if (existing !== undefined && existing !== entry.featureId) {
        raise(fail, 503, 'corrupt', '原生要素更新清单同一源表 FID 被多个身份引用');
      }
      sourceFidClaims.set(key, entry.featureId);
    }
  }
  let catalogueOnlyIds = [];
  if (hasOwn(raw, 'catalogueOnlyIds')) {
    if (!Array.isArray(raw.catalogueOnlyIds)) raise(fail, 503, 'corrupt', '原生要素更新清单 catalogueOnlyIds 无效');
    const seen = new Set();
    for (const id of raw.catalogueOnlyIds) {
      if (!validFeatureId(id) || seen.has(id)) raise(fail, 503, 'corrupt', '原生要素更新清单 catalogueOnlyIds 无效');
      seen.add(id);
      catalogueOnlyIds.push(id);
    }
  }
  return { base, entries, byFeature, catalogueOnlyIds };
}

export async function loadScopeUpdates(options = {}) {
  const fail = nowFail(options);
  const limits = limitsOf(options);
  const { bucket, activation, year, level } = options;
  if (!activation) return null;
  if (!Number.isSafeInteger(year) || !YEAR_RE.test(String(year)) || !LEVELS.includes(level)) {
    raise(fail, 400, 'invalid_request', '更新范围无效');
  }
  const scopeKey = `${year}/${level}`;
  if (!isObject(activation.scopes) || !hasOwn(activation.scopes, scopeKey)) return null;
  const ref = normalizeScopeRef(activation.scopes[scopeKey], scopeKey, limits, fail);
  const bytes = await readObjectBytes(
    bucket, ref.key, limits.maxManifestBytes, '原生要素更新清单', fail,
  );
  if (bytes === null) raise(fail, 503, 'unavailable', '原生要素更新清单暂不可用');
  if (bytes.byteLength !== ref.bytes) raise(fail, 503, 'corrupt', '原生要素更新清单体积不一致');
  if (await sha256Hex(bytes, fail) !== ref.sha256) {
    raise(fail, 503, 'corrupt', '原生要素更新清单摘要校验失败');
  }
  const raw = parseJsonBytes(bytes, '原生要素更新清单', fail);
  const manifest = validateScopeManifest(raw, { year, level }, fail, limits);
  if (manifest.base.baseVersion !== activation.baseVersion
    || manifest.base.baseVersion !== options.baseVersion) {
    raise(fail, 409, 'stale_base_version', '原生要素更新清单基线版本不匹配');
  }
  const pins = isObject(options.basePins) ? options.basePins : {};
  if (hasOwn(pins, 'rootIndexSha256')
    && manifest.base.rootIndexSha256 !== pins.rootIndexSha256) {
    raise(fail, 409, 'stale_base_version', '原生要素更新清单根索引基线不匹配');
  }
  if (hasOwn(pins, 'manifestSha256')
    && (manifest.base.manifestSha256 ?? null) !== (pins.manifestSha256 ?? null)) {
    raise(fail, 409, 'stale_base_version', '原生要素更新清单总清单基线不匹配');
  }
  return {
    year,
    level,
    key: ref.key,
    sha256: ref.sha256,
    base: manifest.base,
    entries: manifest.entries,
    byFeature: manifest.byFeature,
    catalogueOnlyIds: manifest.catalogueOnlyIds,
  };
}

function hasExactKeys(value, keys) {
  if (!isObject(value)) return false;
  const actual = Object.keys(value);
  if (actual.length !== keys.length) return false;
  return keys.every((key) => hasOwn(value, key));
}

function validGeometryMetaNumber(value) {
  return Number.isSafeInteger(value) && value >= 1 && value <= UPDATE_LIMITS.maxPatchBytes;
}

function scanV2Geometry(geometry, label, fail) {
  if (geometry === null) return null;
  const bbox = scanGeometry(geometry, label, fail);
  function checkRing(ring) {
    if (!Array.isArray(ring) || ring.length < 4) raise(fail, 503, 'corrupt', `${label}几何环无效`);
    const first = ring[0];
    const last = ring[ring.length - 1];
    if (first.length < 2 || last.length < 2
      || first[0] !== last[0] || first[1] !== last[1]) {
      raise(fail, 503, 'corrupt', `${label}几何环未闭合`);
    }
  }
  function checkPolygon(polygon) {
    if (!Array.isArray(polygon) || polygon.length === 0) {
      raise(fail, 503, 'corrupt', `${label}几何多边形无效`);
    }
    for (const ring of polygon) checkRing(ring);
  }
  if (geometry.type === 'Polygon') {
    checkPolygon(geometry.coordinates);
  } else {
    for (const polygon of geometry.coordinates) checkPolygon(polygon);
  }
  return bbox;
}

async function geometryDigest(geometry, fail, label) {
  const bytes = new TextEncoder().encode(stableStringify(geometry));
  return { sha256: await sha256Hex(bytes, fail), bytes: bytes.byteLength };
}

function validateV2SideMeta(side, label, fail, { requireFeature = false } = {}) {
  if (!hasExactKeys(side, requireFeature ? V2_TO_KEYS : V2_SIDE_KEYS)) {
    raise(fail, 503, 'corrupt', `${label}字段不符合 v2 白名单`);
  }
  const provinceCode = normalizeProvinceCode(side.provinceCode, `${label}.provinceCode`, fail);
  const bbox = normalizeBBox(side.bbox, `${label}.bbox`, fail);
  if (!validSha(side.featureSha256) || !validSha(side.geometrySha256)
    || !validGeometryMetaNumber(side.geometryBytes)) {
    raise(fail, 503, 'corrupt', `${label}摘要/字节字段无效`);
  }
  if (side.geometryEncoding !== GEOMETRY_ENCODING
    || side.geometryPrecision !== GEOMETRY_PRECISION
    || side.geometryCrs !== GEOMETRY_CRS) {
    raise(fail, 503, 'corrupt', `${label}几何编码/精度/坐标系无效`);
  }
  return { provinceCode, bbox, featureSha256: side.featureSha256, geometrySha256: side.geometrySha256,
    geometryBytes: side.geometryBytes };
}

async function validatePatchV2(raw, expected, fail) {
  if (!hasExactKeys(raw, V2_PATCH_TOP_KEYS)) {
    raise(fail, 503, 'corrupt', '原生要素 v2 补丁字段不符合白名单');
  }
  if (!validSha(raw.baseVersion)) raise(fail, 503, 'corrupt', '原生要素 v2 补丁 baseVersion 无效');
  if (expected.baseVersion && raw.baseVersion !== expected.baseVersion) {
    raise(fail, 503, 'corrupt', '原生要素 v2 补丁 baseVersion 不匹配');
  }
  const sourceFid = normalizeSourceFid(raw.sourceFid, '原生要素补丁 sourceFid', fail);
  if (raw.from !== null && !validSha(raw.baseFeatureSha256)) {
    raise(fail, 503, 'corrupt', '原生要素补丁 baseFeatureSha256 无效');
  }
  if (raw.from === null && raw.baseFeatureSha256 !== null) {
    raise(fail, 503, 'corrupt', '原生要素补丁新增项不得携带 baseFeatureSha256');
  }
  if (raw.from === null && raw.to === null) {
    raise(fail, 503, 'corrupt', '原生要素补丁没有变更内容');
  }
  if (raw.from === null) {
    if (sourceFid.base !== null) raise(fail, 503, 'corrupt', '原生要素补丁源行 fid 与 from 不一致');
  } else if (!Number.isSafeInteger(sourceFid.base)) {
    raise(fail, 503, 'corrupt', '原生要素补丁源行 fid 无效');
  }
  if (raw.to === null) {
    if (sourceFid.next !== null) raise(fail, 503, 'corrupt', '原生要素补丁源行 fid 与 to 不一致');
  } else if (!Number.isSafeInteger(sourceFid.next)) {
    raise(fail, 503, 'corrupt', '原生要素补丁源行 fid 无效');
  }

  let from = null;
  if (raw.from !== null) {
    const meta = validateV2SideMeta(raw.from, '原生要素补丁 from', fail);
    if (meta.featureSha256 !== raw.baseFeatureSha256) {
      raise(fail, 503, 'corrupt', '原生要素补丁 from.featureSha256 与 baseFeatureSha256 不一致');
    }
    if (meta.bbox === null && meta.geometrySha256 !== '74234e98afe7498fb5daf1f36ac2d78acc339464f950703b8c019892f982b90b'
      || meta.bbox === null && meta.geometryBytes !== 4) {
      raise(fail, 503, 'corrupt', '原生要素补丁 from.bbox 与几何摘要不一致');
    }
    from = { ...meta };
  }

  let to = null;
  let feature = null;
  if (raw.to !== null) {
    const meta = validateV2SideMeta(raw.to, '原生要素补丁 to', fail, { requireFeature: true });
    if (meta.provinceCode === null) raise(fail, 503, 'corrupt', '原生要素补丁 to.provinceCode 无效');
    feature = validatePublicFeature(raw.to.feature, '原生要素补丁要素', fail);
    if (feature.properties.featureId !== expected.featureId
      || feature.properties.level !== expected.level
      || Number(feature.properties.year) !== expected.year
      || feature.properties.provinceCode !== meta.provinceCode) {
      raise(fail, 503, 'corrupt', '原生要素补丁要素身份与元数据不一致');
    }
    const computed = scanV2Geometry(feature.geometry, '原生要素补丁要素', fail);
    if (!sameBBox(meta.bbox, computed)) {
      raise(fail, 503, 'corrupt', '原生要素补丁 to.bbox 与几何不一致');
    }
    const gd = await geometryDigest(feature.geometry, fail, '原生要素补丁要素几何');
    if (gd.sha256 !== meta.geometrySha256 || gd.bytes !== meta.geometryBytes) {
      raise(fail, 503, 'corrupt', '原生要素补丁 to.geometrySha256/geometryBytes 校验失败');
    }
    const computedFeature = await featureSha256(feature, fail);
    if (computedFeature !== meta.featureSha256) {
      raise(fail, 503, 'corrupt', '原生要素补丁 to.featureSha256 校验失败');
    }
    to = { ...meta, feature };
  }
  return {
    schema: raw.schema,
    sourceTable: raw.sourceTable,
    level: raw.level,
    year: raw.year,
    featureId: raw.featureId,
    sourceFid,
    baseFeatureSha256: raw.baseFeatureSha256,
    baseVersion: raw.baseVersion,
    from,
    to,
    feature,
    catalogueOnly: false,
    review: null,
  };
}

function validatePatchIdentity(raw, expected, fail) {
  if (!isObject(raw)) raise(fail, 503, 'corrupt', '原生要素补丁无效');
  const allowV2 = expected.allowPatchV2 === true;
  if (raw.schema !== PATCH_SCHEMA && !(allowV2 && raw.schema === PATCH_SCHEMA_V2)) {
    raise(fail, 503, 'corrupt', '原生要素补丁 schema 无效');
  }
  if (!Number.isSafeInteger(raw.year) || raw.year !== expected.year) {
    raise(fail, 503, 'corrupt', '原生要素补丁年份无效');
  }
  if (raw.level !== expected.level) raise(fail, 503, 'corrupt', '原生要素补丁层级无效');
  if (!validFeatureId(raw.featureId) || raw.featureId !== expected.featureId) {
    raise(fail, 503, 'corrupt', '原生要素补丁要素标识无效');
  }
  validateSourceTable(raw.sourceTable, expected.year, expected.level, fail, '原生要素补丁');
  if (expected.sourceTable !== undefined && raw.sourceTable !== expected.sourceTable) {
    raise(fail, 503, 'corrupt', '原生要素补丁源表身份不匹配');
  }
}

async function validatePatch(raw, expected, fail) {
  validatePatchIdentity(raw, expected, fail);
  if (raw.schema === PATCH_SCHEMA_V2) return await validatePatchV2(raw, expected, fail);
  const sourceFid = normalizeSourceFid(raw.sourceFid, '原生要素补丁 sourceFid', fail);
  if (!hasOwn(raw, 'baseFeatureSha256')) {
    raise(fail, 503, 'corrupt', '原生要素补丁缺少 baseFeatureSha256');
  }
  if (raw.from !== null && !validSha(raw.baseFeatureSha256)) {
    raise(fail, 503, 'corrupt', '原生要素补丁 baseFeatureSha256 无效');
  }
  if (raw.from === null && raw.baseFeatureSha256 !== null) {
    raise(fail, 503, 'corrupt', '原生要素补丁新增项不得携带 baseFeatureSha256');
  }
  if (!hasOwn(raw, 'from') || !hasOwn(raw, 'to')) {
    raise(fail, 503, 'corrupt', '原生要素补丁缺少 from/to');
  }
  if (raw.from === null && raw.to === null) {
    raise(fail, 503, 'corrupt', '原生要素补丁没有变更内容');
  }
  if (raw.from === null) {
    if (sourceFid.base !== null) raise(fail, 503, 'corrupt', '原生要素补丁源行 fid 与 from 不一致');
  } else if (!Number.isSafeInteger(sourceFid.base)) {
    raise(fail, 503, 'corrupt', '原生要素补丁源行 fid 无效');
  }
  if (raw.to === null) {
    if (sourceFid.next !== null) raise(fail, 503, 'corrupt', '原生要素补丁源行 fid 与 to 不一致');
  } else if (!Number.isSafeInteger(sourceFid.next)) {
    raise(fail, 503, 'corrupt', '原生要素补丁源行 fid 无效');
  }

  let from = null;
  if (raw.from !== null) {
    if (!isObject(raw.from) || !hasOwn(raw.from, 'provinceCode') || !hasOwn(raw.from, 'bbox')
      || !validSha(raw.from.featureSha256)) {
      raise(fail, 503, 'corrupt', '原生要素补丁 from 无效');
    }
    from = {
      provinceCode: normalizeProvinceCode(raw.from.provinceCode, '原生要素补丁 from.provinceCode', fail),
      bbox: normalizeBBox(raw.from.bbox, '原生要素补丁 from.bbox', fail),
      featureSha256: raw.from.featureSha256,
    };
  }

  let to = null;
  let feature = null;
  if (raw.to !== null) {
    if (!isObject(raw.to) || !hasOwn(raw.to, 'provinceCode') || !hasOwn(raw.to, 'bbox')
      || !validSha(raw.to.featureSha256) || !hasOwn(raw.to, 'feature')) {
      raise(fail, 503, 'corrupt', '原生要素补丁 to 无效');
    }
    const provinceCode = normalizeProvinceCode(raw.to.provinceCode, '原生要素补丁 to.provinceCode', fail);
    if (provinceCode === null) raise(fail, 503, 'corrupt', '原生要素补丁 to.provinceCode 无效');
    const bbox = normalizeBBox(raw.to.bbox, '原生要素补丁 to.bbox', fail);
    feature = validatePublicFeature(raw.to.feature, '原生要素补丁要素', fail);
    if (feature.properties.featureId !== expected.featureId
      || feature.properties.level !== expected.level
      || Number(feature.properties.year) !== expected.year
      || feature.properties.provinceCode !== provinceCode) {
      raise(fail, 503, 'corrupt', '原生要素补丁要素身份与元数据不一致');
    }
    const computed = scanGeometry(feature.geometry, '原生要素补丁要素', fail);
    if (!sameBBox(bbox, computed)) {
      raise(fail, 503, 'corrupt', '原生要素补丁 to.bbox 与几何不一致');
    }
    if (!(await featureDigestMatches(feature, raw.to.featureSha256, fail, '原生要素补丁 to.featureSha256'))) {
      raise(fail, 503, 'corrupt', '原生要素补丁 to.featureSha256 校验失败');
    }
    to = { provinceCode, bbox, featureSha256: raw.to.featureSha256, feature };
  }

  let catalogueOnly = false;
  if (hasOwn(raw, 'catalogueOnly')) {
    if (typeof raw.catalogueOnly !== 'boolean') raise(fail, 503, 'corrupt', '原生要素补丁 catalogueOnly 无效');
    catalogueOnly = raw.catalogueOnly;
  }
  let review = null;
  if (hasOwn(raw, 'review')) review = normalizeReview(raw.review, '原生要素补丁 review', fail);
  if (hasOwn(raw, 'op')) {
    if (typeof raw.op !== 'string' || raw.op.length === 0 || raw.op.length > 32) {
      raise(fail, 503, 'corrupt', '原生要素补丁 op 无效');
    }
  }
  return {
    schema: raw.schema,
    sourceTable: raw.sourceTable,
    level: raw.level,
    year: raw.year,
    featureId: raw.featureId,
    sourceFid,
    baseFeatureSha256: raw.baseFeatureSha256,
    from,
    to,
    feature,
    catalogueOnly,
    review,
  };
}

export async function loadPatchObject(options = {}) {
  const fail = nowFail(options);
  const limits = limitsOf(options);
  const { bucket, entry } = options;
  const year = options.year;
  const level = options.level;
  if (!isObject(entry) || !validFeatureId(entry.featureId)) {
    raise(fail, 503, 'corrupt', '原生要素补丁索引无效');
  }
  if (entry.key !== patchRefKey(year, level, entry.sha256)) {
    raise(fail, 503, 'corrupt', '原生要素补丁路径无效');
  }
  if (!Number.isSafeInteger(entry.bytes) || entry.bytes < 1 || entry.bytes > limits.maxPatchBytes) {
    raise(fail, 413, 'too_large', '原生要素补丁体积无效');
  }
  const bytes = await readObjectBytes(bucket, entry.key, limits.maxPatchBytes, '原生要素补丁', fail);
  if (bytes === null) raise(fail, 503, 'unavailable', '原生要素补丁暂不可用');
  if (bytes.byteLength !== entry.bytes) raise(fail, 503, 'corrupt', '原生要素补丁体积不一致');
  if (await sha256Hex(bytes, fail) !== entry.sha256) {
    raise(fail, 503, 'corrupt', '原生要素补丁摘要校验失败');
  }
  const raw = parseJsonBytes(bytes, '原生要素补丁', fail);
  const expectedPatch = {
    year,
    level,
    featureId: entry.featureId,
    sourceTable: entry.sourceTable,
  };
  if (validSha(options.baseVersion)) expectedPatch.baseVersion = options.baseVersion;
  if (options.allowPatchV2 === true) expectedPatch.allowPatchV2 = true;
  const patch = await validatePatch(raw, expectedPatch, fail);
  const fromProvince = patch.from ? patch.from.provinceCode : null;
  const toProvince = patch.to ? patch.to.provinceCode : null;
  if (hasOwn(entry, 'fromProvince') && entry.fromProvince !== fromProvince) {
    raise(fail, 503, 'corrupt', '原生要素补丁 fromProvince 与索引不一致');
  }
  if (hasOwn(entry, 'toProvince') && entry.toProvince !== toProvince) {
    raise(fail, 503, 'corrupt', '原生要素补丁 toProvince 与索引不一致');
  }
  if (hasOwn(entry, 'oldBBox') && !sameBBox(entry.oldBBox, patch.from ? patch.from.bbox : null)) {
    raise(fail, 503, 'corrupt', '原生要素补丁 oldBBox 与索引不一致');
  }
  if (hasOwn(entry, 'newBBox') && !sameBBox(entry.newBBox, patch.to ? patch.to.bbox : null)) {
    raise(fail, 503, 'corrupt', '原生要素补丁 newBBox 与索引不一致');
  }
  if (hasOwn(entry, 'baseFeatureSha256')
    && entry.baseFeatureSha256 !== patch.baseFeatureSha256) {
    raise(fail, 503, 'corrupt', '原生要素补丁 baseFeatureSha256 与索引不一致');
  }
  if (hasOwn(entry, 'sourceFid')
    && (entry.sourceFid.base !== patch.sourceFid.base
      || entry.sourceFid.next !== patch.sourceFid.next)) {
    raise(fail, 503, 'corrupt', '原生要素补丁 sourceFid 与索引不一致');
  }
  return {
    ...patch,
    key: entry.key,
    bytes: entry.bytes,
    sha256: entry.sha256,
    entry,
    fromProvince,
    toProvince,
    oldBBox: patch.from ? patch.from.bbox : null,
    newBBox: patch.to ? patch.to.bbox : null,
    catalogueOnly: entry.catalogueOnly === true || patch.catalogueOnly === true,
  };
}

function entryRelevantToProvince(entry, provinceFilter) {
  if (provinceFilter === null) return true;
  if (!hasOwn(entry, 'fromProvince') && !hasOwn(entry, 'toProvince')) return true;
  const from = hasOwn(entry, 'fromProvince') ? entry.fromProvince : null;
  const to = hasOwn(entry, 'toProvince') ? entry.toProvince : null;
  if (from === null && to === null) return true;
  return from === provinceFilter || to === provinceFilter;
}

export async function loadScopePatches(options = {}) {
  const fail = nowFail(options);
  const limits = limitsOf(options);
  const { bucket, scopeUpdates } = options;
  const provinceFilter = options.provinceFilter ?? null;
  if (!scopeUpdates || !Array.isArray(scopeUpdates.entries)) return [];
  const patches = [];
  for (const entry of scopeUpdates.entries) {
    if (!entryRelevantToProvince(entry, provinceFilter)) continue;
    patches.push(await loadPatchObject({
      bucket,
      entry,
      year: scopeUpdates.year,
      level: scopeUpdates.level,
      baseVersion: scopeUpdates.base && scopeUpdates.base.baseVersion,
      allowPatchV2: options.allowPatchV2 === true,
      fail,
      limits,
    }));
  }
  return patches;
}

export function patchRelevantToProvince(patch, provinceFilter) {
  if (provinceFilter === null) return true;
  const from = patch.fromProvince ?? (patch.from ? patch.from.provinceCode : null);
  const to = patch.toProvince ?? (patch.to ? patch.to.provinceCode : null);
  if (from === null && to === null) return true;
  return from === provinceFilter || to === provinceFilter;
}

export function selectPatchFeatureForProvince(patch, provinceFilter) {
  const from = patch.fromProvince ?? (patch.from ? patch.from.provinceCode : null);
  const to = patch.toProvince ?? (patch.to ? patch.to.provinceCode : null);
  const feature = patch.to ? patch.to.feature : (patch.feature ?? null);
  if (provinceFilter === null) return { matched: true, feature };
  if (to === provinceFilter) return { matched: true, feature };
  if (from === provinceFilter) return { matched: true, feature: null };
  return { matched: false, feature: null };
}

export function createScopePatchApplier(patches, options = {}) {
  const fail = nowFail(options);
  const provinceFilter = options.provinceFilter ?? null;
  const map = new Map();
  for (const patch of patches) {
    const id = patch?.featureId;
    if (!validFeatureId(id)) raise(fail, 503, 'corrupt', '原生要素补丁身份无效');
    if (map.has(id)) raise(fail, 503, 'corrupt', '同一范围存在重复补丁身份');
    map.set(id, patch);
  }
  const seen = new Set();
  const baseCatalogue = new Set(Array.isArray(options.baseCatalogueOnlyIds)
    ? options.baseCatalogueOnlyIds : []);
  const patchCatalogue = new Set();
  for (const patch of patches) {
    if (patch.catalogueOnly === true || patch.entry?.catalogueOnly === true) {
      patchCatalogue.add(patch.featureId);
    }
  }
  return {
    applyBaseFeature(baseFeature) {
      const id = baseFeature?.properties?.featureId;
      if (!validFeatureId(id)) raise(fail, 503, 'corrupt', '原生要素补丁基础要素标识无效');
      if (seen.has(id)) raise(fail, 503, 'corrupt', '同一范围基础要素身份重复');
      seen.add(id);
      const patch = map.get(id);
      if (!patch) {
        if (provinceFilter !== null && baseFeature.properties.provinceCode !== provinceFilter) {
          return null;
        }
        return baseFeature;
      }
      map.delete(id);
      const selected = selectPatchFeatureForProvince(patch, provinceFilter);
      if (!selected.matched) raise(fail, 503, 'corrupt', '原生要素补丁身份与查询范围不一致');
      return selected.feature;
    },
    finish() {
      const out = [];
      for (const patch of map.values()) {
        const selected = selectPatchFeatureForProvince(patch, provinceFilter);
        if (selected.matched && selected.feature) out.push(selected.feature);
      }
      map.clear();
      return out;
    },
    isCatalogueOnly(featureOrId) {
      const id = typeof featureOrId === 'string'
        ? featureOrId
        : featureOrId?.properties?.featureId;
      return baseCatalogue.has(id) || patchCatalogue.has(id);
    },
    catalogueOnlyIds() {
      return [...new Set([...baseCatalogue, ...patchCatalogue])];
    },
  };
}

export function applyScopePatches(baseFeatures, patches, options = {}) {
  const applier = createScopePatchApplier(patches, options);
  const features = [];
  for (const baseFeature of baseFeatures) {
    const next = applier.applyBaseFeature(baseFeature);
    if (next) features.push(next);
  }
  features.push(...applier.finish());
  const present = new Set(features.map((feature) => feature.properties.featureId));
  const catalogueOnlyIds = [...new Set(applier.catalogueOnlyIds())].filter((id) => present.has(id));
  return { features, catalogueOnlyIds };
}

export default {
  UPDATE_SCHEMA,
  UPDATE_MANIFEST_SCHEMA,
  PATCH_SCHEMA,
  PATCH_SCHEMA_V2,
  UPDATE_LIMITS,
  loadActivation,
  loadScopeUpdates,
  loadPatchObject,
  loadScopePatches,
  patchRelevantToProvince,
  selectPatchFeatureForProvince,
  createScopePatchApplier,
  applyScopePatches,
  featureSha256,
  bboxOfGeometry,
  stableStringify,
  sha256Hex,
};
