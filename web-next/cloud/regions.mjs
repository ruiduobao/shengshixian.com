// Public read-only administrative-region query: GET /api/v1/regions
//
// Answers "which units does the published native root hold for one
// (year, level, province) scope, with which public attributes and original
// geometry". It never invents data and never rewrites the source.
//
// Data source: the already published, already verified public read path
// `GET /api/native-features` (cloud/native-features.mjs), invoked in-process
// for exactly one scope. That single call supplies the verified features,
// the contract (rootVersion/scope/coverage/overlay), the published
// `catalogueOnlyIds` membership and the module's own size/scope guards
// (404/409 for undeclared scopes, 413 for oversized scopes, 503 for corrupt
// shards). No shard key, object key or index field is derived here, no
// packages/ (simplified) tree is consulted, and no second read path exists.
//
// Identity rules (historical correctness):
//   * `code` is compared only against the literal 6-digit code stored on that
//     year's own record. A modern code is NEVER expanded into a historical one
//     and a name is NEVER mapped back to a code.
//   * `q` is a case-insensitive substring test on the record's own `name`, plus
//     an exact `featureId` hit; it is a text search, not identity resolution.
//   * Several records may legitimately share one code inside a year (carriers,
//     historical duplicates). Every match is returned separately and flagged
//     `duplicateCode`; the envelope lists `duplicateCodes`.
//   * Catalogue-only members (published membership without usable geometry) are
//     returned with `catalogueOnly: true` and `geometry: null`. No geometry is
//     synthesized, buffered or repaired.
//
// Positioning limits (added after the 1954 Jiangsu county audit: 114 rows, 11
// catalogue-only of which 9 still carry stored geometry and 2 (第十区/第十二区)
// genuinely have none; extended for the 212 approved display-only prefecture
// carriers visible in the native API for 1980-1989 and 1997). Every row — json
// item, GeoJSON feature properties and CSV row — carries a four-state
// `positioningStatus` plus booleans:
//   * catalogue-only                  -> 'catalogue-only', forbidden, unauthorized
//   * no geometry in that year        -> 'unavailable',    forbidden, unauthorized
//   * approved display-only carrier   -> 'display-only',   forbidden, unauthorized
//   * real source geometry, not listed-> 'source-geometry', not forbidden, but
//                                       STILL unauthorized (no implicit grant)
// Precedence is catalogue-only > no-geometry > display-only, so a row that is
// both catalogue-only and display-only keeps the catalogue-only state, and a
// geometry-less row keeps 'unavailable'.
// Display-only detection is exact on the ORIGINAL native feature's year + level
// 'prefecture' + featureId via src/atlas/displayCarriers.js; code and name are
// never used (a same-code neighbour, other level or other year never matches).
// A stored outline is therefore never a licence to locate: `positioningAuthorized`
// stays false for every state, and original coordinates, codes and attributes
// are never altered to make a row look locatable.
//
// Worker build note: the only cross-directory import is the pure-data module
// ../src/atlas/displayCarriers.js (no browser globals, no network, no fs); the
// esbuild worker bundle resolves it like any other relative module.
//
// Formats: json (attributes only), geojson (original coordinates verbatim),
// csv (UTF-8 BOM, fixed whitelist, formula-injection guarded). Download links
// are never fabricated: the response advertises only the real /api/download
// parameter contract plus the /api/files capability-discovery path, and marks
// per-year availability `unverified`.

import { handleNativeFeatures } from './native-features.mjs';
import { publicCodeFor, publicErrorInfo, publicErrorPayload } from './public-errors.mjs';
import { isDisplayOnlyPrefecture } from '../src/atlas/displayCarriers.js';

const ROUTE = '/api/v1/regions';
const NATIVE_ROUTE = '/api/native-features';
const RESPONSE_SCHEMA = 'ctamap.regions.response.v1';
const FEATURE_SCHEMA = 'ctamap.region.v1';
const YEAR_MIN = 1949;
const YEAR_MAX = 2026;
const LEVELS = Object.freeze(['province', 'prefecture', 'county']);
const CODE_RE = /^[0-9]{6}$/;
const YEAR_RE = /^[0-9]{4}$/;
const INTEGER_RE = /^[0-9]{1,9}$/;

// The eight published native attribute fields; nothing else crosses the
// boundary (no index keys, shard digests, material versions, pins or contacts).
const PUBLIC_FIELDS = Object.freeze([
  'featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind',
]);

const FORMATS = Object.freeze(['json', 'geojson', 'csv']);
const CSV_COLUMNS = Object.freeze([
  'featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind',
  'catalogueOnly', 'geometryAvailable', 'duplicateCode',
  'positioningStatus', 'positioningForbidden', 'positioningAuthorized',
]);

// Real capabilities of /api/download today (formats and layer codes it accepts).
const DOWNLOAD_FORMATS = Object.freeze(['gpkg', 'shp', 'kml', 'geojson']);
const DOWNLOAD_LAYERS = Object.freeze(['maritime', 'county', 'prefecture', 'province']);

export const REGION_LIMITS = Object.freeze({
  limitDefault: 20,
  limitMax: 100,
  qMaxChars: 64,
  featureIdMaxChars: 256,
  cursorMaxChars: 512,
  duplicateCodeListingMax: 20,
  scopeReadMaxBytes: 64 * 1024 * 1024,
});

const JSON_HEADERS = Object.freeze({
  'Content-Type': 'application/json; charset=utf-8',
  'Cache-Control': 'no-store',
  'X-Content-Type-Options': 'nosniff',
});

const NOTICES = Object.freeze([
  'year=YYYY 表示 YYYY-01-01（即 YYYY-1 年末）的年度快照；1949 为观察例外。',
  'code 只与该年度记录中的六位字面代码精确比较，不用现代码推断历史码，也不由名称反推代码。',
  '同一代码在同一 (year, level, province) 内可能对应多条记录，全部逐条返回并以 duplicateCode 标注。',
  '仅名录成员（catalogueOnly）为公开名录登记成员；其原始几何缺失时 geometry 如实为 null，未补面、未按名录编造边界。',
  '存在轮廓不等于可据此定位：positioningStatus 为 catalogue-only、unavailable 或 display-only 时 positioningForbidden=true；display-only 指同版已核准仅用于填色的地级面（1980–1989、1997），按其原始 year+level+featureId 精确识别，不可据此定位；即使为 source-geometry（有原始坐标）也不代表已获定位授权，positioningAuthorized 在所有状态下恒为 false。',
  'province 与单条记录的 provinceCode/provinceName 均取自该年度记录自身字段；本接口不内置也不推断外部省码表。',
  'range 读取有硬上限（scopeReadMaxBytes），单页仅是当前范围过滤结果的切片；complete=false 或响应头存在 X-CTAmap-Next-Cursor/Link rel=next 时还有下一页。',
  'geojson 输出逐字保留原始坐标（不抽稀、不量化、不改环绕序），不回写源数据。',
  '下载可用性不在本接口断言：请以 /api/files 实时返回为准。',
]);

// ---- errors ----------------------------------------------------------------

export class RegionsError extends Error {
  constructor(status, code, message, extra = null) {
    super(message);
    this.name = 'RegionsError';
    this.status = status;
    this.code = code;
    this.extra = extra;
  }
}

function fail(status, code, message, extra = null) {
  throw new RegionsError(status, code, message, extra);
}

function errorResponse(error) {
  const status = Number.isInteger(error.status) ? error.status : 503;
  const payload = publicErrorPayload(error.code, status, {
    ok: false,
    schema: RESPONSE_SCHEMA,
    route: ROUTE,
    ...(error.extra || {}),
  });
  return new Response(JSON.stringify(payload), {
    status,
    headers: { ...JSON_HEADERS, ...(status === 405 ? { Allow: 'GET, HEAD' } : {}) },
  });
}

// ---- query parsing ---------------------------------------------------------

function hasControl(value) {
  return /[\x00-\x1f\x7f]/.test(value);
}

function single(query, key) {
  const values = query.getAll(key);
  if (values.length === 0) return null;
  if (values.length > 1) fail(400, 'invalid_request', `参数 ${key} 不能重复出现`);
  return values[0];
}

function textParam(raw, key, maxChars) {
  if (raw === null) return null;
  if (raw.length > maxChars || hasControl(raw)) {
    fail(400, 'invalid_request', `参数 ${key} 长度或字符无效`);
  }
  const value = raw.trim();
  if (!value) fail(400, 'invalid_request', `参数 ${key} 不能为空`);
  return value;
}

function parseYear(raw) {
  if (raw === null) fail(400, 'invalid_request', '缺少必填参数 year');
  if (!YEAR_RE.test(raw)) fail(400, 'invalid_request', 'year 必须是 1949 至 2026 的四位年份');
  const value = Number(raw);
  if (value < YEAR_MIN || value > YEAR_MAX) {
    fail(400, 'invalid_request', 'year 必须是 1949 至 2026 的四位年份');
  }
  return value;
}

function parseLevel(raw) {
  if (raw === null) fail(400, 'invalid_request', '缺少必填参数 level');
  if (!LEVELS.includes(raw)) fail(400, 'invalid_request', 'level 必须是 province、prefecture 或 county');
  return raw;
}

function parseProvince(raw, level) {
  if (raw === null) fail(400, 'invalid_request', '缺少必填参数 province（六位省级代码，省级可用 all）');
  if (raw === 'all') {
    if (level !== 'province') {
      fail(400, 'invalid_request', '仅 province 层级允许 province=all；地级/县级必须给定六位省级代码');
    }
    return 'all';
  }
  if (!CODE_RE.test(raw)) {
    fail(400, 'invalid_request', 'province 必须是六位省级代码，或 province 层级使用 all');
  }
  return raw;
}

function parseLimit(raw) {
  if (raw === null) return REGION_LIMITS.limitDefault;
  if (!INTEGER_RE.test(raw)) {
    fail(400, 'invalid_request', `limit 必须是 1 至 ${REGION_LIMITS.limitMax} 的整数`);
  }
  const value = Number(raw);
  if (value < 1 || value > REGION_LIMITS.limitMax) {
    fail(400, 'invalid_request', `limit 必须是 1 至 ${REGION_LIMITS.limitMax} 的整数`);
  }
  return value;
}

function parseFormat(raw) {
  if (raw === null) return 'json';
  if (!FORMATS.includes(raw)) fail(400, 'invalid_request', 'format 必须是 json、geojson 或 csv');
  return raw;
}

const ALLOWED_PARAMS = Object.freeze([
  'year', 'level', 'province', 'code', 'q', 'featureId', 'format', 'limit', 'cursor',
]);

// Pure query parser: whitelist + validation only, no I/O.
export function parseRegionQuery(query) {
  for (const key of query.keys()) {
    if (!ALLOWED_PARAMS.includes(key)) fail(400, 'invalid_request', `未知参数 ${key}`);
  }
  const year = parseYear(single(query, 'year'));
  const level = parseLevel(single(query, 'level'));
  const province = parseProvince(single(query, 'province'), level);

  let code = null;
  const rawCode = single(query, 'code');
  if (rawCode !== null) {
    code = textParam(rawCode, 'code', 8);
    if (!CODE_RE.test(code)) {
      fail(400, 'invalid_request', 'code 必须是六位数字行政区划代码（按当年度字面代码精确匹配）');
    }
  }

  let q = null;
  const rawQ = single(query, 'q');
  if (rawQ !== null) q = textParam(rawQ, 'q', REGION_LIMITS.qMaxChars);

  let featureId = null;
  const rawFeatureId = single(query, 'featureId');
  if (rawFeatureId !== null) {
    featureId = textParam(rawFeatureId, 'featureId', REGION_LIMITS.featureIdMaxChars);
    if (/[\\/\s]/.test(featureId)) fail(400, 'invalid_request', 'featureId 含有不允许的字符');
  }

  const format = parseFormat(single(query, 'format'));
  const limit = parseLimit(single(query, 'limit'));
  const cursor = single(query, 'cursor');
  if (cursor !== null && (cursor.length > REGION_LIMITS.cursorMaxChars || hasControl(cursor))) {
    fail(400, 'invalid_cursor', 'cursor 无效');
  }

  return Object.freeze({ year, level, province, code, q, featureId, format, limit, cursor });
}

// ---- projection ------------------------------------------------------------

function whitelistProperties(raw) {
  const out = {};
  for (const field of PUBLIC_FIELDS) {
    const value = raw && Object.prototype.hasOwnProperty.call(raw, field) ? raw[field] : null;
    out[field] = value === undefined ? null : value;
  }
  return out;
}

function normalizeFeature(raw, catalogueOnlyIds) {
  if (!raw || typeof raw !== 'object' || raw.type !== 'Feature'
    || !raw.properties || typeof raw.properties !== 'object') {
    fail(503, 'corrupt', '原生要素格式无效');
  }
  const properties = whitelistProperties(raw.properties);
  const id = properties.featureId;
  if (typeof id !== 'string' || !id) fail(503, 'corrupt', '原生要素缺少标识');
  // Original geometry is passed through by reference: never rewritten,
  // quantified, simplified or re-ordered. Absence stays absence.
  let geometry = null;
  if (raw.geometry !== null && raw.geometry !== undefined) {
    if (typeof raw.geometry !== 'object'
      || (raw.geometry.type !== 'Polygon' && raw.geometry.type !== 'MultiPolygon')
      || !Array.isArray(raw.geometry.coordinates)) {
      fail(503, 'corrupt', '原生要素几何无效');
    }
    geometry = { type: raw.geometry.type, coordinates: raw.geometry.coordinates };
  }
  return {
    featureId: id,
    properties,
    geometry,
    catalogueOnly: catalogueOnlyIds.has(id),
    // Exact in-year identity check against the shared display-only registry,
    // evaluated on the ORIGINAL native feature's year + level + featureId.
    // Codes, names and neighbouring years never match.
    displayOnly: isDisplayOnlyPrefecture(raw),
  };
}

function textHits(properties, q) {
  if (q === null) return true;
  const name = typeof properties.name === 'string' ? properties.name : '';
  if (name.toLowerCase().includes(q.toLowerCase())) return true;
  return properties.featureId === q;
}

// Pure filter + deterministic ordering over an already bounded scope.
// Ordering is (code, featureId) so cursors stay stable across requests.
export function selectRegionRows(features, { code = null, q = null, featureId = null, catalogueOnlyIds = new Set() } = {}) {
  const rows = [];
  for (const raw of features) {
    const item = normalizeFeature(raw, catalogueOnlyIds);
    const props = item.properties;
    if (code !== null && props.code !== code) continue;
    if (featureId !== null && item.featureId !== featureId) continue;
    if (!textHits(props, q)) continue;
    rows.push(item);
  }
  rows.sort((a, b) => {
    const left = typeof a.properties.code === 'string' ? a.properties.code : '';
    const right = typeof b.properties.code === 'string' ? b.properties.code : '';
    if (left !== right) return left < right ? -1 : 1;
    return a.featureId < b.featureId ? -1 : a.featureId > b.featureId ? 1 : 0;
  });
  const counts = new Map();
  for (const row of rows) {
    const c = row.properties.code;
    if (typeof c === 'string' && c) counts.set(c, (counts.get(c) || 0) + 1);
  }
  const duplicated = [...counts.entries()].filter(([, n]) => n > 1);
  duplicated.sort((x, y) => (x[0] < y[0] ? -1 : 1));
  const duplicateCodes = duplicated.slice(0, REGION_LIMITS.duplicateCodeListingMax)
    .map(([codeValue, count]) => ({ code: codeValue, count }));
  const duplicateCodeListingComplete = duplicated.length <= REGION_LIMITS.duplicateCodeListingMax;
  for (const row of rows) row.duplicateCode = counts.get(row.properties.code) > 1;
  return { rows, duplicateCodes, duplicateCodeListingComplete };
}

// ---- positioning state -----------------------------------------------------
// A published outline is NOT a licence to locate anything with it. Only the
// subset of rows that (a) are not catalogue-only members, (b) carry real
// source geometry and (c) are not approved display-only fill carriers gets
// `source-geometry`; and even that state does not grant permission
// (positioningAuthorized stays false everywhere). The documented prohibitions
// are explicit, in this precedence order:
//   * catalogue-only membership          -> forbidden, 'catalogue-only'
//   * no geometry in that year           -> forbidden, 'unavailable'
//   * approved display-only prefecture   -> forbidden, 'display-only'
// The display-only set is the 212 prefecture carriers (1980-1989, 1997) that
// are visible in the native API only to fill map colour; they are recognised
// strictly by the original feature's year + level 'prefecture' + featureId via
// src/atlas/displayCarriers.js (never by code or name, so ordinary prefectures
// sharing a code, other levels and other years never match). catalogue-only and
// missing-geometry rows keep their priority over display-only, so a row that is
// both is still reported with the stricter earlier state.
// This module never authorizes positioning for any other case, and never
// alters the original coordinates, codes or native attributes.
const POSITIONING_STATES = Object.freeze(['source-geometry', 'catalogue-only', 'display-only', 'unavailable']);

// Per-row four-state positioning decision. Exported for direct testing.
export function positioningOf(row) {
  if (row.catalogueOnly) {
    return {
      positioningStatus: 'catalogue-only',
      positioningForbidden: true,
      positioningAuthorized: false,
    };
  }
  if (row.geometry === null) {
    return {
      positioningStatus: 'unavailable',
      positioningForbidden: true,
      positioningAuthorized: false,
    };
  }
  if (row.displayOnly === true) {
    return {
      positioningStatus: 'display-only',
      positioningForbidden: true,
      positioningAuthorized: false,
    };
  }
  return {
    positioningStatus: 'source-geometry',
    positioningForbidden: false,
    positioningAuthorized: false,
  };
}

// Envelope-level counts over the matched rows, so a caller (and the 1954
// Jiangsu audit: 114 rows, 11 catalogue-only, 2 truly geometry-less) can see
// how much of this scope may not be used for positioning without paging.
export function positioningSummary(rows) {
  const counts = { 'source-geometry': 0, 'catalogue-only': 0, 'display-only': 0, unavailable: 0 };
  const forbiddenIds = [];
  for (const row of rows) {
    const state = positioningOf(row).positioningStatus;
    counts[state] += 1;
    if (state !== 'source-geometry') forbiddenIds.push(row.featureId);
  }
  return {
    states: [...POSITIONING_STATES],
    counts,
    matched: rows.length,
    positioningForbiddenCount: forbiddenIds.length,
    positioningAuthorizedCount: 0,
    catalogueOnlyCount: counts['catalogue-only'],
    displayOnlyCount: counts['display-only'],
    noGeometryCount: counts.unavailable,
    forbiddenIds: forbiddenIds.slice(0, REGION_LIMITS.duplicateCodeListingMax),
    forbiddenIdsComplete: forbiddenIds.length <= REGION_LIMITS.duplicateCodeListingMax,
    note: '有轮廓不等于可据此定位；display-only 为同版已核准仅用于填色的地级面，不可据此定位；source-geometry 仅表示该年度存在原始坐标，未授予定位许可。',
  };
}

function jsonItem(row) {
  return {
    schema: FEATURE_SCHEMA,
    featureId: row.featureId,
    code: row.properties.code,
    name: row.properties.name,
    level: row.properties.level,
    provinceCode: row.properties.provinceCode,
    provinceName: row.properties.provinceName,
    year: row.properties.year,
    kind: row.properties.kind,
    catalogueOnly: row.catalogueOnly,
    duplicateCode: row.duplicateCode,
    geometryAvailable: row.geometry !== null,
    codeSource: 'record',
    ...positioningOf(row),
  };
}

function geoJsonFeature(row) {
  return {
    type: 'Feature',
    id: row.featureId,
    properties: {
      ...row.properties,
      catalogueOnly: row.catalogueOnly,
      duplicateCode: row.duplicateCode,
      ...positioningOf(row),
    },
    geometry: row.geometry,
  };
}

// ---- CSV -------------------------------------------------------------------

function csvCell(value) {
  let text = value === null || value === undefined ? '' : String(value);
  text = text.replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, ' ')
    .replace(/\r?\n/g, ' ');
  // Formula-injection guard: leading =,+,-,@ (also after whitespace/BOM).
  if (/^[\s\ufeff]*[=+\-@]/.test(text)) text = `'${text}`;
  return `"${text.replace(/"/g, '""')}"`;
}

export function formatCsv(rows) {
  const lines = [CSV_COLUMNS.map(csvCell).join(',')];
  for (const row of rows) {
    const p = row.properties;
    const pos = positioningOf(row);
    lines.push([
      row.featureId, p.code, p.name, p.level, p.provinceCode, p.provinceName, p.year, p.kind,
      row.catalogueOnly, row.geometry !== null, row.duplicateCode,
      pos.positioningStatus, pos.positioningForbidden, pos.positioningAuthorized,
    ].map(csvCell).join(','));
  }
  return `\ufeff${lines.join('\r\n')}\r\n`;
}

// ---- capability discovery --------------------------------------------------

export function buildDownloadCapability({ year, level }) {
  return {
    endpoint: '/api/download',
    discover: `/api/files?year=${year}`,
    index: '/api/files',
    params: { year: String(year), format: null, layer: null },
    formats: [...DOWNLOAD_FORMATS],
    layers: [...DOWNLOAD_LAYERS],
    note: 'format 缺省为 gpkg；shp/kml/geojson 为 ZIP；layer 仅下载单图层，显式 layer 缺失时不回退整年包。',
    availability: 'unverified',
    verifiedBy: '/api/files',
    layerHint: DOWNLOAD_LAYERS.includes(level) ? level : null,
  };
}

// ---- cursor ----------------------------------------------------------------

const BASE64URL_RE = /^[A-Za-z0-9_-]+$/;

function base64UrlEncode(text) {
  const bytes = new TextEncoder().encode(text);
  let binary = '';
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function base64UrlDecode(raw) {
  if (!BASE64URL_RE.test(raw)) return null;
  const padded = raw.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (raw.length % 4)) % 4);
  let binary;
  try {
    binary = atob(padded);
  } catch {
    return null;
  }
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch {
    return null;
  }
}

async function sha256Hex(text) {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle || typeof subtle.digest !== 'function') {
    fail(503, 'unavailable', '分页游标服务暂不可用');
  }
  const digest = await subtle.digest('SHA-256', new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
}

function queryKey(filter) {
  return JSON.stringify({
    year: filter.year, level: filter.level, province: filter.province,
    code: filter.code, q: filter.q, featureId: filter.featureId, format: filter.format,
  });
}

async function queryFingerprint(filter, version) {
  return await sha256Hex(`${version}\n${queryKey(filter)}`);
}

async function encodeCursor(filter, version, after) {
  return base64UrlEncode(JSON.stringify({
    v: 1, ver: version, q: await queryFingerprint(filter, version), a: after,
  }));
}

async function decodeCursor(raw, filter, version) {
  const text = base64UrlDecode(raw);
  if (text === null) fail(400, 'invalid_cursor', 'cursor 无效');
  let doc;
  try {
    doc = JSON.parse(text);
  } catch {
    fail(400, 'invalid_cursor', 'cursor 无效');
  }
  if (!doc || typeof doc !== 'object' || Array.isArray(doc) || doc.v !== 1
    || typeof doc.ver !== 'string' || typeof doc.q !== 'string'
    || !Number.isSafeInteger(doc.a) || doc.a < -1) {
    fail(400, 'invalid_cursor', 'cursor 无效');
  }
  if (doc.ver !== version) {
    fail(400, 'invalid_cursor', 'cursor 与当前数据版本不匹配，请从第一页重新查询');
  }
  if (doc.q !== await queryFingerprint(filter, version)) {
    fail(400, 'invalid_cursor', 'cursor 与当前查询条件不匹配，请从第一页重新查询');
  }
  return doc.a;
}

// ---- one verified scope read ----------------------------------------------

// Invoke the published native read path in-process for exactly this scope.
// It applies contract scope declarations, size caps and shard verification,
// and returns the published catalogueOnlyIds membership. A non-200 answer is
// mapped onto this route's stable public error contract (never a silent empty
// list that a caller could misread as "no such region").
// Bounded, encoding-strict JSON read of an internal response; exported so the
// declared cap can be verified directly without building a 64 MiB fixture.
export async function readResponseJsonCapped(response, maxBytes = REGION_LIMITS.scopeReadMaxBytes) {
  const declared = response.headers?.get?.('content-length');
  if (typeof declared === 'string' && /^[0-9]+$/.test(declared.trim())
    && Number(declared.trim()) > maxBytes) {
    try { await response.body?.cancel?.(); } catch { /* ignore */ }
    fail(413, 'too_large', `范围读取超过上限 ${maxBytes} 字节，请缩小范围后重试`);
  }
  let bytes;
  const body = response.body;
  if (!body || typeof body.getReader !== 'function') {
    try {
      const buffer = await response.arrayBuffer();
      bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
    } catch {
      fail(503, 'corrupt', '原生要素数据无效');
    }
    if (bytes.byteLength > maxBytes) {
      fail(413, 'too_large', `范围读取超过上限 ${maxBytes} 字节，请缩小范围后重试`);
    }
  } else {
    const reader = body.getReader();
    const chunks = [];
    let total = 0;
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        if (!(value instanceof Uint8Array)) {
          await reader.cancel().catch(() => {});
          fail(503, 'corrupt', '原生要素数据无效');
        }
        total += value.byteLength;
        if (total > maxBytes) {
          await reader.cancel().catch(() => {});
          fail(413, 'too_large', `范围读取超过上限 ${maxBytes} 字节，请缩小范围后重试`);
        }
        chunks.push(value);
      }
    } catch (error) {
      if (error instanceof RegionsError) throw error;
      fail(503, 'corrupt', '原生要素数据无效');
    }
    bytes = new Uint8Array(total);
    let offset = 0;
    for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  }
  let text;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch {
    fail(503, 'corrupt', '原生要素数据无效');
  }
  try {
    return JSON.parse(text);
  } catch {
    fail(503, 'corrupt', '原生要素数据无效');
  }
}

async function readScopeFeatures(env, filter, origin) {
  const target = new URL(NATIVE_ROUTE, origin);
  target.searchParams.set('year', String(filter.year));
  target.searchParams.set('level', filter.level);
  target.searchParams.set('province', filter.province);
  if (filter.featureId !== null) target.searchParams.set('featureId', filter.featureId);
  const request = new Request(target.toString(), { method: 'GET', headers: { Accept: 'application/json' } });
  let response;
  try {
    response = await handleNativeFeatures(request, env);
  } catch {
    fail(503, 'unavailable', '原生要素数据暂不可用');
  }
  // The declared scopeReadMaxBytes is enforced here (not merely reported):
  // a buffered or streamed body above it is aborted and refused with 413.
  let body;
  try {
    body = await readResponseJsonCapped(response, REGION_LIMITS.scopeReadMaxBytes);
  } catch (error) {
    if (error instanceof RegionsError) throw error;
    fail(503, 'corrupt', '原生要素数据无效');
  }
  if (!response.ok) {
    const status = response.status >= 400 && response.status <= 599 ? response.status : 503;
    fail(status, typeof body?.code === 'string' ? body.code : publicCodeFor(null, status), '原生要素数据暂不可用');
  }
  if (!body || body.type !== 'FeatureCollection' || !Array.isArray(body.features)) {
    fail(503, 'corrupt', '原生要素数据无效');
  }
  const catalogueOnlyIds = new Set(
    Array.isArray(body.catalogueOnlyIds) ? body.catalogueOnlyIds.filter((v) => typeof v === 'string' && v) : [],
  );
  // Precision is never defaulted: a missing/unknown label is carried through
  // so the handler fails closed instead of presenting rows as "native".
  const precision = typeof body.precision === 'string' && body.precision ? body.precision : null;
  return {
    features: body.features,
    catalogueOnlyIds,
    contract: {
      precision,
      rootVersion: typeof body.rootVersion === 'string' && body.rootVersion ? body.rootVersion : null,
      scope: typeof body.scope === 'string' ? body.scope : null,
      fullCoverage: body.fullCoverage === true,
      partial: body.partial === true,
      nationwideForYear: body.nationwideForYear === true,
      coverage: body.coverage && typeof body.coverage === 'object' ? body.coverage : null,
      overlay: body.overlay && typeof body.overlay === 'object' ? body.overlay : null,
    },
  };
}

// ---- response pieces -------------------------------------------------------

function scopeEcho(filter) {
  return {
    year: filter.year,
    level: filter.level,
    province: filter.province,
    provinceScope: filter.province === 'all' ? 'nationwide-province' : 'single-province',
  };
}

function pageInfo(filter, matched, start, end, nextCursor) {
  return {
    limit: filter.limit,
    offsetStart: start,
    returned: end - start,
    matched,
    complete: end >= matched,
    nextCursor,
    cursor: filter.cursor === null ? null : 'opaque',
    order: 'code-then-featureId',
  };
}

function limitsBlock() {
  return {
    limitMax: REGION_LIMITS.limitMax,
    limitDefault: REGION_LIMITS.limitDefault,
    qMaxChars: REGION_LIMITS.qMaxChars,
    featureIdMaxChars: REGION_LIMITS.featureIdMaxChars,
    scopeReadMaxBytes: REGION_LIMITS.scopeReadMaxBytes,
    scopeReadMaxBytesEnforced: true,
    unit: 'one mandatory (year, level, province) scope per request',
    pageSemantics: 'matched/returned 仅覆盖本次受限范围读取；complete=false 或 nextCursor 非空表示还有下一页，单页不是全量。',
  };
}

function nextPageLink(filter, nextCursor) {
  if (nextCursor === null) return null;
  const params = new URLSearchParams({
    year: String(filter.year), level: filter.level, province: filter.province,
    format: filter.format, limit: String(filter.limit), cursor: nextCursor,
  });
  if (filter.code !== null) params.set('code', filter.code);
  if (filter.q !== null) params.set('q', filter.q);
  if (filter.featureId !== null) params.set('featureId', filter.featureId);
  return `${ROUTE}?${params.toString()}`;
}

// Pagination headers for every format (including CSV, whose body cannot carry
// the cursor): a caller can always tell whether the page is the whole answer.
function addPageHeaders(headers, { contract, filter, matched, start, end, nextCursor }) {
  if (contract && typeof contract.rootVersion === 'string' && contract.rootVersion) {
    headers['X-CTAmap-Root-Version'] = contract.rootVersion;
  }
  headers['X-CTAmap-Precision'] = typeof contract?.precision === 'string' && contract.precision
    ? contract.precision : 'unknown';
  headers['X-CTAmap-Regions-Schema'] = RESPONSE_SCHEMA;
  if (contract && typeof contract.scope === 'string' && contract.scope) {
    headers['X-CTAmap-Data-Scope'] = contract.scope;
  }
  headers['X-CTAmap-Page-Limit'] = String(filter.limit);
  headers['X-CTAmap-Page-Returned'] = String(end - start);
  headers['X-CTAmap-Page-Matched'] = String(matched);
  headers['X-CTAmap-Page-Complete'] = end >= matched ? 'true' : 'false';
  if (nextCursor !== null) {
    headers['X-CTAmap-Next-Cursor'] = nextCursor;
    headers['Link'] = `<${nextPageLink(filter, nextCursor)}>; rel="next"`;
  }
  return headers;
}

function responseHeaders(contract) {
  const headers = { ...JSON_HEADERS };
  if (contract && typeof contract.rootVersion === 'string' && contract.rootVersion) {
    headers['X-CTAmap-Root-Version'] = contract.rootVersion;
  }
  headers['X-CTAmap-Precision'] = typeof contract?.precision === 'string' && contract.precision
    ? contract.precision : 'unknown';
  headers['X-CTAmap-Regions-Schema'] = RESPONSE_SCHEMA;
  if (contract && typeof contract.scope === 'string' && contract.scope) {
    headers['X-CTAmap-Data-Scope'] = contract.scope;
  }
  return headers;
}

// ---- handler --------------------------------------------------------------

export async function handleRegions(request, env = {}) {
  try {
    if (!request || typeof request.url !== 'string') fail(400, 'invalid_request', '请求无效');
    let url;
    try {
      url = new URL(request.url);
    } catch {
      fail(400, 'invalid_request', '请求无效');
    }
    if (url.pathname.replace(/\/+$/, '') !== ROUTE) fail(404, 'not_found', '接口不存在');
    const method = String(request.method || 'GET').toUpperCase();
    if (method !== 'GET' && method !== 'HEAD') fail(405, 'method_not_allowed', '仅支持 GET、HEAD 请求');

    const filter = parseRegionQuery(url.searchParams);
    const read = await readScopeFeatures(env, filter, url.origin);
    if (read.contract.precision !== 'native') {
      // Never present non-native geometry as original-precision output.
      fail(503, 'corrupt', '原生要素精度不符合预期');
    }
    const version = read.contract.rootVersion;
    if (typeof version !== 'string' || !version) fail(503, 'corrupt', '数据版本暂不可用');

    const selected = selectRegionRows(read.features, {
      code: filter.code,
      q: filter.q,
      featureId: filter.featureId,
      catalogueOnlyIds: read.catalogueOnlyIds,
    });
    const rows = selected.rows;
    const after = filter.cursor === null ? -1 : await decodeCursor(filter.cursor, filter, version);
    const start = Math.min(after + 1, rows.length);
    const end = Math.min(start + filter.limit, rows.length);
    const pageRows = rows.slice(start, end);
    const nextCursor = end < rows.length ? await encodeCursor(filter, version, end - 1) : null;

    const base = {
      ok: true,
      schema: RESPONSE_SCHEMA,
      route: ROUTE,
      capability: buildDownloadCapability({ year: filter.year, level: filter.level }),
      query: {
        year: filter.year,
        level: filter.level,
        province: filter.province,
        code: filter.code,
        q: filter.q,
        featureId: filter.featureId,
        format: filter.format,
        limit: filter.limit,
      },
      scope: scopeEcho(filter),
      precision: read.contract.precision,
      rootVersion: version,
      dataScope: read.contract.scope,
      fullCoverage: read.contract.fullCoverage,
      partial: read.contract.partial,
      nationwideForYear: read.contract.nationwideForYear,
      coverage: read.contract.coverage,
      overlay: read.contract.overlay,
      selectedFeature: filter.featureId !== null,
      duplicateCodes: selected.duplicateCodes,
      duplicateCodeListingComplete: selected.duplicateCodeListingComplete,
      page: pageInfo(filter, rows.length, start, end, nextCursor),
      positioning: positioningSummary(rows),
      limits: limitsBlock(),
      notices: [...NOTICES],
    };

    const pageHead = (headers) => addPageHeaders(headers, {
      contract: read.contract, filter, matched: rows.length, start, end, nextCursor,
    });

    if (filter.format === 'geojson') {
      const payload = {
        type: 'FeatureCollection',
        features: pageRows.map(geoJsonFeature),
        ...base,
        catalogueOnlyIds: pageRows.filter((r) => r.catalogueOnly).map((r) => r.featureId),
        geometryPrecision: 'original-source-coordinates',
      };
      const headers = pageHead(responseHeaders(read.contract));
      if (method === 'HEAD') return new Response(null, { status: 200, headers });
      return new Response(JSON.stringify(payload), { status: 200, headers });
    }

    if (filter.format === 'csv') {
      const headers = pageHead({
        'Content-Type': 'text/csv; charset=utf-8',
        'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff',
        'Content-Disposition': `attachment; filename="CTAmap_regions_${filter.year}_${filter.level}_${filter.province}.csv"`,
      });
      if (method === 'HEAD') return new Response(null, { status: 200, headers });
      return new Response(formatCsv(pageRows), { status: 200, headers });
    }

    const payload = { ...base, regions: pageRows.map(jsonItem) };
    const headers = pageHead(responseHeaders(read.contract));
    if (method === 'HEAD') return new Response(null, { status: 200, headers });
    return new Response(JSON.stringify(payload), { status: 200, headers });
  } catch (error) {
    if (error instanceof RegionsError) {
      return errorResponse(new RegionsError(
        error.status, publicCodeFor(error.code, error.status), error.message, error.extra));
    }
    return errorResponse(new RegionsError(503, 'unavailable', '行政区查询服务暂不可用'));
  }
}

// Public error contract used by this route (status/code/message, no identifiers).
export function regionErrorContract() {
  return Object.fromEntries(['invalid_request', 'not_found', 'method_not_allowed',
    'too_large', 'partial_coverage_nationwide_unavailable', 'corrupt', 'unavailable']
    .map((code) => {
      const info = publicErrorInfo(code);
      return [code, {
        status: info.status, code: info.code, message: info.error, retryable: info.retryable,
      }];
    }));
}

export default { handleRegions };
