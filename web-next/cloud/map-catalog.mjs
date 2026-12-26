// Published map catalog API. Public read-only metadata for externally
// published layer links lives in the independent D1 binding env.MAP_CATALOG.
// Native availability/status remains owned by the existing native-meta route;
// this module never reads R2 objects, auth sessions, or published local state.
import { publicErrorPayload } from './public-errors.mjs';

const ROUTE = '/api/map-catalog';
const RESPONSE_SCHEMA = 'ctamap.map-catalog.v1';
const RECORD_ID = 22179207;
const DOI = 'https://doi.org/10.5281/zenodo.22179207';
const ZENODO_FILES_PREFIX = 'https://zenodo.org/api/records/22179207/files/';
const FIRST_YEAR = 1949;
const LAST_YEAR = 2026;
const LEVELS = Object.freeze(['province', 'prefecture', 'county']);
const FORMAT = 'gpkg';
const YEAR_RE = /^[0-9]{4}$/;
const SHA256_RE = /^[0-9a-f]{64}$/;
const MD5_RE = /^[0-9a-f]{32}$/;
const BAD_FILENAME_RE = /[\/\\?#%\x00-\x1f\x7f]/;
const MAX_FILENAME_LENGTH = 1024;

const JSON_HEADERS = {
  'Content-Type': 'application/json; charset=utf-8',
  'Cache-Control': 'no-store',
  'X-Content-Type-Options': 'nosniff',
};

class MapCatalogError extends Error {
  constructor(status, message, extra = {}) {
    super(message);
    this.status = status;
    this.extra = extra;
  }
}

function fail(status, message, extra = {}) {
  throw new MapCatalogError(status, message, extra);
}

function jsonResponse(data, status = 200, method = 'GET', extra = {}) {
  const text = JSON.stringify(data);
  const headers = {
    ...JSON_HEADERS,
    'Content-Length': String(new TextEncoder().encode(text).byteLength),
    ...extra,
  };
  if (method === 'HEAD') return new Response(null, { status, headers });
  return new Response(text, { status, headers });
}

function parseRequestUrl(request) {
  if (!request || typeof request.url !== 'string') fail(400, '请求无效');
  try {
    return new URL(request.url);
  } catch {
    fail(400, '请求无效');
  }
}

function parseQuery(params) {
  for (const key of params.keys()) {
    if (key !== 'year' && key !== 'level') fail(400, '查询参数无效');
    if (params.getAll(key).length !== 1) fail(400, '查询参数无效');
  }

  let year = null;
  if (params.has('year')) {
    const raw = params.get('year');
    if (!YEAR_RE.test(raw)) fail(400, 'year 必须是 1949 至 2026 的四位年份');
    const parsed = Number(raw);
    if (!Number.isInteger(parsed) || parsed < FIRST_YEAR || parsed > LAST_YEAR) {
      fail(400, 'year 必须是 1949 至 2026 的四位年份');
    }
    year = parsed;
  }

  let level = null;
  if (params.has('level')) {
    const raw = params.get('level');
    if (!LEVELS.includes(raw)) fail(400, 'level 必须是 province、prefecture 或 county');
    level = raw;
  }

  return { year, level };
}

function catalogBinding(env) {
  const db = env?.MAP_CATALOG;
  if (!db || typeof db.prepare !== 'function') fail(503, '地图目录库暂不可用');
  return db;
}

function validateStateRecord(recordId, sourceSha256) {
  if (Number(recordId) !== RECORD_ID) fail(503, '地图目录状态无效');
  if (typeof sourceSha256 !== 'string' || !SHA256_RE.test(sourceSha256)) {
    fail(503, '地图目录状态无效');
  }
  return sourceSha256;
}

function validateLayerRow(row) {
  const year = row.layer_year;
  const level = row.layer_level;
  const format = row.layer_format;
  const filename = row.layer_filename;
  const url = row.layer_url;
  const bytes = row.layer_bytes;
  const recordMd5 = row.layer_record_md5;

  if (!Number.isInteger(year) || year < FIRST_YEAR || year > LAST_YEAR) {
    fail(503, '地图目录层数据无效');
  }
  if (typeof level !== 'string' || !LEVELS.includes(level)) {
    fail(503, '地图目录层数据无效');
  }
  if (format !== FORMAT) fail(503, '地图目录层数据无效');
  if (typeof filename !== 'string' || filename.length === 0
    || filename.length > MAX_FILENAME_LENGTH
    || filename === '.' || filename === '..'
    || BAD_FILENAME_RE.test(filename)) {
    fail(503, '地图目录层数据无效');
  }
  if (typeof url !== 'string' || url !== `${ZENODO_FILES_PREFIX}${filename}/content`) {
    fail(503, '地图目录层数据无效');
  }
  if (!Number.isSafeInteger(bytes) || bytes <= 0) fail(503, '地图目录层数据无效');
  if (typeof recordMd5 !== 'string' || !MD5_RE.test(recordMd5)) {
    fail(503, '地图目录层数据无效');
  }

  return { year, level, format, filename, url, bytes, record_md5: recordMd5 };
}

async function readCatalog(db, { year, level }) {
  const conditions = [];
  const args = [];
  if (year !== null) {
    conditions.push('l.year = ?');
    args.push(year);
  }
  if (level !== null) {
    conditions.push('l.level = ?');
    args.push(level);
  }
  const joinCondition = conditions.length ? conditions.join(' AND ') : '1 = 1';
  // One statement keeps the singleton source pin and filtered layer rows in
  // the same D1 read snapshot. LEFT JOIN yields one null-layer row for a
  // valid state with no matching year/level rows.
  const sql = `SELECT
      s.record_id AS state_record_id,
      s.source_sha256 AS state_source_sha256,
      l.year AS layer_year,
      l.level AS layer_level,
      l.format AS layer_format,
      l.filename AS layer_filename,
      l.url AS layer_url,
      l.bytes AS layer_bytes,
      l.record_md5 AS layer_record_md5
    FROM map_catalog_state AS s
    LEFT JOIN map_published_layers AS l ON ${joinCondition}
    WHERE s.singleton = 1
    ORDER BY l.year ASC,
      CASE l.level WHEN 'province' THEN 1 WHEN 'prefecture' THEN 2 ELSE 3 END ASC`;

  let result;
  try {
    result = await db.prepare(sql).bind(...args).all();
  } catch {
    fail(503, '地图目录暂不可用');
  }
  const rows = Array.isArray(result) ? result : result?.results;
  if (!Array.isArray(rows) || rows.length === 0) fail(503, '地图目录尚未初始化');

  let sourceSha256 = null;
  const layers = [];
  for (const row of rows) {
    if (!row || typeof row !== 'object') fail(503, '地图目录数据无效');
    const currentSha = validateStateRecord(row.state_record_id, row.state_source_sha256);
    if (sourceSha256 === null) sourceSha256 = currentSha;
    else if (sourceSha256 !== currentSha) fail(503, '地图目录状态无效');

    const layerValues = [
      row.layer_year, row.layer_level, row.layer_format, row.layer_filename,
      row.layer_url, row.layer_bytes, row.layer_record_md5,
    ];
    if (layerValues.every((value) => value === null || value === undefined)) continue;
    layers.push(validateLayerRow(row));
  }

  return {
    record_id: RECORD_ID,
    doi: DOI,
    source_sha256: sourceSha256,
    layers,
  };
}

export async function handleMapCatalog(request, env = {}) {
  let method = 'GET';
  try {
    const url = parseRequestUrl(request);
    const path = url.pathname.replace(/\/+$/, '') || '/';
    if (path !== ROUTE) fail(404, '接口不存在');

    method = String(request.method || 'GET').toUpperCase();
    if (method !== 'GET' && method !== 'HEAD') {
      fail(405, '仅支持 GET、HEAD 请求', { Allow: 'GET, HEAD' });
    }

    const filters = parseQuery(url.searchParams);
    const db = catalogBinding(env);
    const catalog = await readCatalog(db, filters);

    return jsonResponse({
      schema: RESPONSE_SCHEMA,
      record_id: catalog.record_id,
      doi: catalog.doi,
      source_sha256: catalog.source_sha256,
      layers: catalog.layers,
    }, 200, method);
  } catch (error) {
    const known = error instanceof MapCatalogError;
    const status = known ? error.status : 503;
    const extra = known ? (error.extra || {}) : {};
    let internalCode = 'unavailable';
    if (known) {
      if (status === 400) internalCode = 'invalid_request';
      else if (status === 404) internalCode = 'not_found';
      else if (status === 405) internalCode = 'method_not_allowed';
      else if (status === 503 && /状态无效|数据无效|层数据无效|尚未初始化/.test(error.message)) {
        internalCode = 'corrupt';
      }
    }
    return jsonResponse(publicErrorPayload(internalCode, status), status, method, extra);
  }
}

export default { handleMapCatalog };
