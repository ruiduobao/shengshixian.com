// Public read-only region-event query handler: GET /api/v1/events
//
// Data sources (never derived, never guessed):
//   * Indexed mode (default): the offline-built region-event index produced by
//     tools/build_region_event_index.py from the published changes/index.json.
//     One small directory read + at most MAX_SHARD_READS content-addressed
//     shards per request. No yearly package fetch, no per-year scan loop.
//   * Degraded mode: when only the published static changes/index.json exists
//     (no built index / no parent-relation history), the same query semantics
//     are answered by a bounded scan of that single 2MB object and the response
//     explicitly reports degraded=true and its own coverage bounds.
//
// Identity rules:
//   * Every returned event is an already published unit event. This module
//     never synthesizes an event, never joins by name/code similarity, and
//     never converts a modern code into a historical one.
//   * A side is reported only when the published row bound it (`before`/`after`
//     non-null). Declared text fields (`beforeCode` etc.) are matched as
//     declared values and labelled as such in `match`.
//   * `before` always belongs to year-1 and `after` to year; the response
//     carries sideYears so a caller cannot read a code out of its year.
//   * `year` is the first annual snapshot after the change, not a parsed
//     calendar date; `when.calendarDate` stays null.
//
// Empty results are never presented as "no change happened": an `absence`
// block explains what the published index does and does not cover. If no event
// source is readable at all the response is 503, not an empty 200.

const ROUTE = '/api/v1/events';
const INDEX_KEY = 'region-events/v1/index.json';
const DEGRADED_KEY = 'changes/index.json';
const INDEX_SCHEMA = 'ctamap.region-event-index.v1';
const SHARD_SCHEMA = 'ctamap.region-event-shard.v1';
const RESPONSE_SCHEMA = 'ctamap.region-events.response.v1';
const LEVELS = ['province', 'prefecture', 'county'];
const YEAR_MIN = 1949;
const YEAR_MAX = 2026;
const CODE_RE = /^[0-9]{6}$/;
const INTEGER_RE = /^[0-9]{1,9}$/;

const LIMIT_DEFAULT = 20;
const LIMIT_MAX = 100;
const MAX_INDEX_BYTES = 2 * 1024 * 1024;
const MAX_SHARD_BYTES = 2 * 1024 * 1024;
const MAX_INDEXED_SHARDS = 64;
const MAX_SHARD_READS = 4;
const MAX_DEGRADED_BYTES = 4 * 1024 * 1024;
const MAX_DEGRADED_SCAN_ROWS = 6000;
const MAX_CURSOR_CHARS = 512;
const MAX_NAME_CHARS = 64;
const MAX_FEATURE_ID_CHARS = 256;

const ALLOWED_PARAMS = new Set([
  'code', 'name', 'featureId', 'province', 'level', 'type',
  'year', 'fromYear', 'toYear', 'limit', 'cursor',
]);
const SELECTOR_KEYS = ['code', 'name', 'featureId', 'province', 'year', 'fromYear', 'toYear'];

const JSON_HEADERS = {
  'Content-Type': 'application/json; charset=utf-8',
  'X-Content-Type-Options': 'nosniff',
};

const RESULT_NOTICE =
  '事件 year 表示变更生效后的首个年度快照；before 属于 year-1，after 属于 year。'
  + '结果按 (year, id) 升序；code 仅精确匹配已公开记录中当年代码字面值，不按现代码前缀派生历史；'
  + '未绑定的一侧保持 null，不做名称/代码相似度推断。';

class RegionEventsError extends Error {
  constructor(status, code, message, extra = null) {
    super(message);
    this.status = status;
    this.code = code;
    this.extra = extra;
  }
}

function jsonResponse(payload, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { ...JSON_HEADERS, ...extraHeaders },
  });
}

function errorResponse(error) {
  const payload = {
    ok: false,
    schema: RESPONSE_SCHEMA,
    route: ROUTE,
    error: error.message,
    code: error.code,
  };
  if (error.extra) Object.assign(payload, error.extra);
  const headers = error.status === 405 ? { Allow: 'GET' } : {};
  return jsonResponse(payload, error.status, headers);
}

// ---- text / validation helpers ---------------------------------------------

function hasControl(value) {
  return /[\x00-\x1f\x7f]/.test(value);
}

function requireSingle(query, key) {
  const values = query.getAll(key);
  if (values.length > 1) {
    throw new RegionEventsError(400, 'invalid_query', `参数 ${key} 不能重复出现`);
  }
  return values.length ? values[0] : null;
}

function cleanTextParam(raw, key, maxChars) {
  if (raw === null) return null;
  if (raw.length > maxChars || hasControl(raw)) {
    throw new RegionEventsError(400, 'invalid_query', `参数 ${key} 长度或字符无效`);
  }
  const value = raw.trim();
  if (!value) throw new RegionEventsError(400, 'invalid_query', `参数 ${key} 不能为空`);
  return value;
}

function parseYearValue(raw, key) {
  if (raw === null) return null;
  if (!/^[0-9]{4}$/.test(raw)) {
    throw new RegionEventsError(400, 'invalid_query', `参数 ${key} 必须是 1949 至 2026 的四位年份`);
  }
  const value = Number(raw);
  if (value < YEAR_MIN || value > YEAR_MAX) {
    throw new RegionEventsError(400, 'invalid_query', `参数 ${key} 必须是 1949 至 2026 的四位年份`);
  }
  return value;
}

function parseLimit(raw) {
  if (raw === null) return LIMIT_DEFAULT;
  if (!INTEGER_RE.test(raw)) {
    throw new RegionEventsError(400, 'invalid_query', `limit 必须是 1 至 ${LIMIT_MAX} 的整数`);
  }
  const value = Number(raw);
  if (value < 1 || value > LIMIT_MAX) {
    throw new RegionEventsError(400, 'invalid_query', `limit 必须是 1 至 ${LIMIT_MAX} 的整数`);
  }
  return value;
}

function parseQuery(query) {
  for (const key of query.keys()) {
    if (!ALLOWED_PARAMS.has(key) || query.getAll(key).length !== 1) {
      throw new RegionEventsError(400, 'invalid_query', `未知或重复的查询参数：${key}`);
    }
  }
  const filter = {};

  const code = cleanTextParam(requireSingle(query, 'code'), 'code', 16);
  if (code !== null) {
    if (!CODE_RE.test(code)) {
      throw new RegionEventsError(400, 'invalid_query', 'code 必须是六位数字行政区划码（仅匹配公开记录中的字面代码）');
    }
    filter.code = code;
  }

  const name = cleanTextParam(requireSingle(query, 'name'), 'name', MAX_NAME_CHARS);
  if (name !== null) filter.name = name;

  const featureId = cleanTextParam(requireSingle(query, 'featureId'), 'featureId', MAX_FEATURE_ID_CHARS);
  if (featureId !== null) {
    if (/[\/\\\s]/.test(featureId)) {
      throw new RegionEventsError(400, 'invalid_query', 'featureId 含有不允许的字符');
    }
    filter.featureId = featureId;
  }

  const province = cleanTextParam(requireSingle(query, 'province'), 'province', MAX_NAME_CHARS);
  if (province !== null) {
    if (/^[0-9]+$/.test(province) && !CODE_RE.test(province)) {
      throw new RegionEventsError(400, 'invalid_query', 'province 须为六位省级代码或省级名称');
    }
    filter.province = province;
  }

  const level = cleanTextParam(requireSingle(query, 'level'), 'level', 16);
  if (level !== null) {
    if (!LEVELS.includes(level)) {
      throw new RegionEventsError(400, 'invalid_query', 'level 取 province、prefecture 或 county');
    }
    filter.level = level;
  }

  const type = cleanTextParam(requireSingle(query, 'type'), 'type', MAX_NAME_CHARS);
  if (type !== null) filter.type = type;

  const year = parseYearValue(requireSingle(query, 'year'), 'year');
  const fromYear = parseYearValue(requireSingle(query, 'fromYear'), 'fromYear');
  const toYear = parseYearValue(requireSingle(query, 'toYear'), 'toYear');
  if (year !== null && (fromYear !== null || toYear !== null)) {
    throw new RegionEventsError(400, 'invalid_query', 'year 与 fromYear/toYear 不能同时使用');
  }
  if (fromYear !== null && toYear !== null && fromYear > toYear) {
    throw new RegionEventsError(400, 'invalid_query', 'fromYear 不能大于 toYear');
  }
  if (year !== null) filter.year = year;
  if (fromYear !== null) filter.fromYear = fromYear;
  if (toYear !== null) filter.toYear = toYear;

  if (!SELECTOR_KEYS.some((key) => filter[key] !== undefined && filter[key] !== null)) {
    throw new RegionEventsError(
      400, 'invalid_query',
      '至少需要一个区域/时间选择器：code、name、featureId、province、year、fromYear 或 toYear',
    );
  }

  return { filter, limit: parseLimit(requireSingle(query, 'limit')), cursor: requireSingle(query, 'cursor') };
}

// ---- bounded object reads (ASSETS first, then optional buckets) ------------

async function readAssetsBytes(env, key, maxBytes, label) {
  const assets = env?.ASSETS;
  if (!assets || typeof assets.fetch !== 'function') return null;
  let response;
  try {
    response = await assets.fetch(new Request(`https://region-events.internal/${key}`, { method: 'GET' }));
  } catch {
    throw new RegionEventsError(503, 'event_index_unreadable', `${label}读取失败，请稍后重试`);
  }
  if (!response || response.status === 404) return null;
  if (response.status !== 200) {
    throw new RegionEventsError(503, 'event_index_unreadable', `${label}读取失败，请稍后重试`);
  }
  const declared = Number(response.headers.get('content-length'));
  if (Number.isFinite(declared) && declared > maxBytes) {
    throw new RegionEventsError(503, 'event_index_corrupt', `${label}超过大小上限`);
  }
  let buffer;
  try {
    buffer = await response.arrayBuffer();
  } catch {
    throw new RegionEventsError(503, 'event_index_unreadable', `${label}读取失败，请稍后重试`);
  }
  const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  if (bytes.byteLength > maxBytes) {
    throw new RegionEventsError(503, 'event_index_corrupt', `${label}超过大小上限`);
  }
  return bytes;
}

async function readBucketBytes(bucket, key, maxBytes, label) {
  if (!bucket || typeof bucket.get !== 'function') return null;
  let object;
  try {
    object = await bucket.get(key);
  } catch {
    throw new RegionEventsError(503, 'event_index_unreadable', `${label}读取失败，请稍后重试`);
  }
  if (object === null || object === undefined) return null;
  let bytes;
  try {
    if (typeof object.arrayBuffer === 'function') {
      const buffer = await object.arrayBuffer();
      bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
    } else if (typeof object.text === 'function') {
      bytes = new TextEncoder().encode(await object.text());
    } else {
      throw new Error('unreadable object');
    }
  } catch {
    throw new RegionEventsError(503, 'event_index_unreadable', `${label}读取失败，请稍后重试`);
  }
  if (bytes.byteLength > maxBytes) {
    throw new RegionEventsError(503, 'event_index_corrupt', `${label}超过大小上限`);
  }
  return bytes;
}

async function readPublicObject(env, key, maxBytes, label) {
  const fromAssets = await readAssetsBytes(env, key, maxBytes, label);
  if (fromAssets) return fromAssets;
  const fromRegion = await readBucketBytes(env?.REGION_EVENTS, key, maxBytes, label);
  if (fromRegion) return fromRegion;
  return await readBucketBytes(env?.DATA, key, maxBytes, label);
}

function parseUtf8Json(bytes, label, code) {
  let text;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch {
    throw new RegionEventsError(503, code, `${label}不是有效的 UTF-8`);
  }
  try {
    return JSON.parse(text);
  } catch {
    throw new RegionEventsError(503, code, `${label}不是有效的 JSON`);
  }
}

async function sha256Hex(bytes) {
  const digest = await crypto.subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('');
}

// ---- index loading ----------------------------------------------------------

function validateIndex(doc) {
  const corrupt = (why) => new RegionEventsError(503, 'event_index_corrupt', `事件索引校验失败：${why}`);
  if (!doc || typeof doc !== 'object' || Array.isArray(doc)) throw corrupt('index 不是对象');
  if (doc.schema !== INDEX_SCHEMA) throw corrupt('schema 不匹配');
  if (typeof doc.version !== 'string' || !doc.version) throw corrupt('version 缺失');
  if (!Number.isSafeInteger(doc.rowCount) || doc.rowCount < 0) throw corrupt('rowCount 无效');
  const selectors = doc.selectors;
  if (!selectors || typeof selectors !== 'object' || Array.isArray(selectors)) throw corrupt('selectors 无效');
  for (const bucket of ['codes', 'names', 'featureIds', 'provinceCodes', 'provinceNames', 'years']) {
    const table = selectors[bucket];
    if (!table || typeof table !== 'object' || Array.isArray(table)) throw corrupt(`selectors.${bucket} 无效`);
  }
  if (!Array.isArray(doc.shards) || doc.shards.length === 0 || doc.shards.length > MAX_INDEXED_SHARDS) {
    throw corrupt('shards 无效');
  }
  let expectedFirst = 0;
  for (const shard of doc.shards) {
    if (!shard || typeof shard !== 'object') throw corrupt('shard 元数据无效');
    if (typeof shard.file !== 'string' || !shard.file || typeof shard.sha256 !== 'string'
      || !/^[0-9a-f]{64}$/.test(shard.sha256)) throw corrupt('shard 元数据无效');
    if (!Number.isSafeInteger(shard.first) || shard.first !== expectedFirst
      || !Number.isSafeInteger(shard.count) || shard.count < 1
      || !Number.isSafeInteger(shard.bytes) || shard.bytes < 1 || shard.bytes > MAX_SHARD_BYTES
      || !Number.isSafeInteger(shard.firstYear) || !Number.isSafeInteger(shard.lastYear)
      || shard.firstYear < YEAR_MIN || shard.lastYear > YEAR_MAX || shard.firstYear > shard.lastYear) {
      throw corrupt('shard 区间无效');
    }
    expectedFirst += shard.count;
  }
  if (expectedFirst !== doc.rowCount) throw corrupt('shard 计数与 rowCount 不一致');
  const coverage = doc.coverage;
  if (!coverage || typeof coverage !== 'object' || !coverage.eventYears
    || !Array.isArray(coverage.eventYears.years) || !Array.isArray(coverage.eventYears.missingYears)) {
    throw corrupt('coverage 无效');
  }
  return doc;
}

async function loadIndexed(env) {
  const bytes = await readPublicObject(env, INDEX_KEY, MAX_INDEX_BYTES, '事件索引');
  if (!bytes) return null;
  const doc = validateIndex(parseUtf8Json(bytes, '事件索引', 'event_index_corrupt'));
  const sha = await sha256Hex(bytes);
  return { mode: 'indexed', index: doc, sourceSha256: sha };
}

async function loadShard(env, index, meta) {
  const key = `region-events/v1/${meta.file}`;
  const bytes = await readPublicObject(env, key, MAX_SHARD_BYTES, '事件分片');
  if (!bytes) throw new RegionEventsError(503, 'event_index_corrupt', '事件分片缺失');
  if (bytes.byteLength !== meta.bytes) {
    throw new RegionEventsError(503, 'event_index_corrupt', '事件分片字节数与索引不符');
  }
  if (await sha256Hex(bytes) !== meta.sha256) {
    throw new RegionEventsError(503, 'event_index_corrupt', '事件分片摘要与索引不符');
  }
  const doc = parseUtf8Json(bytes, '事件分片', 'event_index_corrupt');
  if (!doc || typeof doc !== 'object' || doc.schema !== SHARD_SCHEMA
    || !Array.isArray(doc.rows) || doc.rows.length !== meta.count) {
    throw new RegionEventsError(503, 'event_index_corrupt', '事件分片结构无效');
  }
  return doc.rows;
}

function normalizeDegradedSide(raw, eventYear, side) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const { featureId, code, name, level, provinceCode, provinceName, year, kind } = raw;
  const expectedYear = side === 'before' ? eventYear - 1 : eventYear;
  if (typeof featureId !== 'string' || !featureId || featureId.length > 256) return null;
  if (!LEVELS.includes(level)) return null;
  if (typeof code !== 'string' || code.length > 256) return null;
  if (!Number.isSafeInteger(year) || year !== expectedYear) return null;
  if (typeof provinceCode !== 'string' || provinceCode.length > 256) return null;
  if (typeof provinceName !== 'string' || provinceName.length > 256) return null;
  if (typeof name !== 'string' || !name) return null;
  if (kind !== null && kind !== undefined && (typeof kind !== 'string' || kind.length > 256)) return null;
  return {
    featureId, code, name, level, provinceCode, provinceName, year,
    kind: typeof kind === 'string' ? kind : null,
  };
}

// Project one raw published event exactly like the offline builder: no side is
// synthesized, no province code is inferred from a name.
function projectRawEvent(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  if (typeof raw.id !== 'string' || !raw.id || raw.id.length > 120) return null;
  if (!Number.isSafeInteger(raw.year) || raw.year < YEAR_MIN || raw.year > YEAR_MAX) return null;
  if (!LEVELS.includes(raw.level)) return null;
  const before = normalizeDegradedSide(raw.before, raw.year, 'before');
  const after = normalizeDegradedSide(raw.after, raw.year, 'after');
  const text = (value) => (typeof value === 'string' ? value : '');
  const province = text(raw.province);
  let provinceCode = CODE_RE.test(province) ? province : null;
  let provinceName = province && !CODE_RE.test(province) ? province : null;
  let provinceCodeSource = provinceCode ? 'event.province' : 'unstated';
  for (const side of [after, before]) {
    if (!side) continue;
    if (!provinceCode && CODE_RE.test(side.provinceCode)) {
      provinceCode = side.provinceCode;
      provinceCodeSource = 'bound-side';
    }
    if (!provinceName && side.provinceName) provinceName = side.provinceName;
  }
  const code = text(raw.code);
  return {
    schema: 'ctamap.region-event.v1',
    id: raw.id,
    year: raw.year,
    type: text(raw.type),
    title: text(raw.title),
    level: raw.level,
    name: text(raw.name),
    code: code || null,
    province: province || null,
    provinceCode,
    provinceName,
    provinceCodeSource,
    beforeName: text(raw.beforeName) || null,
    beforeCode: text(raw.beforeCode) || null,
    afterName: text(raw.afterName) || null,
    afterCode: text(raw.afterCode) || null,
    source: text(raw.source) || null,
    before,
    after,
    when: {
      year: raw.year,
      basis: 'first-annual-snapshot-after-change',
      calendarDate: null,
      note: '事件年份为变更生效后的首个年度快照；正文批复日期请查 source 原文，本接口不解析自由文本中的日期',
    },
    identityBinding: {
      before: before !== null,
      after: after !== null,
      both: before !== null && after !== null,
      neither: before === null && after === null,
    },
  };
}

async function loadDegraded(env) {
  const bytes = await readPublicObject(env, DEGRADED_KEY, MAX_DEGRADED_BYTES, '公开变更索引');
  if (!bytes) return null;
  const doc = parseUtf8Json(bytes, '公开变更索引', 'event_index_corrupt');
  if (!Array.isArray(doc)) throw new RegionEventsError(503, 'event_index_corrupt', '公开变更索引不是数组');
  if (doc.length > MAX_DEGRADED_SCAN_ROWS) {
    throw new RegionEventsError(
      503, 'event_index_degraded_too_large',
      `公开变更索引 ${doc.length} 行超出退化扫描上限 ${MAX_DEGRADED_SCAN_ROWS}，请部署构建索引`,
    );
  }
  const sha = await sha256Hex(bytes);
  const rows = doc.map(projectRawEvent);
  // A malformed published row is not silently skipped: the source is corrupt.
  if (rows.some((row) => row === null)) {
    throw new RegionEventsError(503, 'event_index_corrupt', '公开变更索引含无法解析的事件行');
  }
  return { mode: 'degraded', rows, sourceSha256: sha };
}

// ---- matching ---------------------------------------------------------------

function matchRow(row, filter) {
  const fields = [];
  const sides = new Set();
  let codeSides = null;
  let nameMatches = null;
  let provinceMatch = null;

  if (filter.code !== undefined) {
    const matched = [];
    if (row.code === filter.code) matched.push('subject');
    if (row.before && row.before.code === filter.code) { matched.push('before-bound'); sides.add('before'); }
    if (row.after && row.after.code === filter.code) { matched.push('after-bound'); sides.add('after'); }
    if (row.beforeCode === filter.code) { matched.push('before-declared'); sides.add('before'); }
    if (row.afterCode === filter.code) { matched.push('after-declared'); sides.add('after'); }
    if (!matched.length) return null;
    codeSides = matched;
    fields.push('code');
  }

  if (filter.name !== undefined) {
    const matched = [];
    if (row.name === filter.name) matched.push('subject');
    if (row.beforeName === filter.name) { matched.push('before-declared'); sides.add('before'); }
    if (row.afterName === filter.name) { matched.push('after-declared'); sides.add('after'); }
    if (row.before && row.before.name === filter.name) { matched.push('before-bound'); sides.add('before'); }
    if (row.after && row.after.name === filter.name) { matched.push('after-bound'); sides.add('after'); }
    if (!matched.length) return null;
    nameMatches = matched;
    fields.push('name');
  }

  if (filter.featureId !== undefined) {
    if (row.before && row.before.featureId === filter.featureId) sides.add('before');
    else if (row.after && row.after.featureId === filter.featureId) sides.add('after');
    else return null;
    fields.push('featureId');
  }

  if (filter.province !== undefined) {
    const byCode = CODE_RE.test(filter.province);
    if (byCode) {
      if (row.provinceCode === filter.province) provinceMatch = 'subject';
      else if (row.before && row.before.provinceCode === filter.province) { provinceMatch = 'before-bound'; sides.add('before'); }
      else if (row.after && row.after.provinceCode === filter.province) { provinceMatch = 'after-bound'; sides.add('after'); }
      else return null;
    } else {
      if (row.province === filter.province || row.provinceName === filter.province) provinceMatch = 'subject';
      else if (row.before && row.before.provinceName === filter.province) { provinceMatch = 'before-bound'; sides.add('before'); }
      else if (row.after && row.after.provinceName === filter.province) { provinceMatch = 'after-bound'; sides.add('after'); }
      else return null;
    }
    fields.push('province');
  }

  if (filter.level !== undefined) {
    if (row.level !== filter.level) return null;
    fields.push('level');
  }
  if (filter.type !== undefined) {
    if (row.type !== filter.type) return null;
    fields.push('type');
  }
  if (filter.year !== undefined && row.year !== filter.year) return null;
  if (filter.fromYear !== undefined && row.year < filter.fromYear) return null;
  if (filter.toYear !== undefined && row.year > filter.toYear) return null;
  if (filter.year !== undefined || filter.fromYear !== undefined || filter.toYear !== undefined) {
    fields.push('year');
  }

  return {
    fields,
    sides: [...sides],
    codeSide: codeSides ? codeSides[0] : null,
    codeSides,
    nameMatch: nameMatches ? nameMatches[0] : null,
    nameMatches,
    provinceMatch,
    sideYears: { before: row.year - 1, after: row.year },
  };
}

// ---- candidate resolution over the index selectors -------------------------

function intersectSorted(left, right) {
  if (!left.length || !right.length) return [];
  const out = [];
  let i = 0;
  let j = 0;
  while (i < left.length && j < right.length) {
    const a = left[i];
    const b = right[j];
    if (a === b) { out.push(a); i += 1; j += 1; }
    else if (a < b) i += 1;
    else j += 1;
  }
  return out;
}

function yearRangeOf(filter) {
  if (filter.year !== undefined) return { lo: filter.year, hi: filter.year };
  if (filter.fromYear !== undefined || filter.toYear !== undefined) {
    return { lo: filter.fromYear ?? YEAR_MIN, hi: filter.toYear ?? YEAR_MAX };
  }
  return null;
}

function candidateOrdinals(selectors, filter) {
  const sets = [];
  if (filter.code !== undefined) sets.push(selectors.codes[filter.code] || []);
  if (filter.name !== undefined) sets.push(selectors.names[filter.name] || []);
  if (filter.featureId !== undefined) sets.push(selectors.featureIds[filter.featureId] || []);
  if (filter.province !== undefined) {
    const bucket = CODE_RE.test(filter.province) ? selectors.provinceCodes : selectors.provinceNames;
    sets.push(bucket[filter.province] || []);
  }
  const range = yearRangeOf(filter);
  if (range) {
    const union = new Set();
    for (const [yearKey, ordinals] of Object.entries(selectors.years)) {
      const yearValue = Number(yearKey);
      if (yearValue < range.lo || yearValue > range.hi) continue;
      for (const ordinal of ordinals) union.add(ordinal);
    }
    sets.push([...union].sort((a, b) => a - b));
  }
  if (!sets.length) return [];
  let result = sets[0];
  for (let i = 1; i < sets.length && result.length; i += 1) {
    result = intersectSorted(result, sets[i]);
  }
  return result;
}

function shardIndexFor(shards, ordinal) {
  let lo = 0;
  let hi = shards.length - 1;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (shards[mid].first <= ordinal) lo = mid;
    else hi = mid - 1;
  }
  const meta = shards[lo];
  if (ordinal < meta.first || ordinal >= meta.first + meta.count) return -1;
  return lo;
}

function firstCandidateAfter(candidates, after) {
  let lo = 0;
  let hi = candidates.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (candidates[mid] <= after) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

// ---- cursor (opaque, query-bound, base64url) -------------------------------

function base64UrlEncode(text) {
  const bytes = new TextEncoder().encode(text);
  let binary = '';
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function base64UrlDecode(text) {
  if (!/^[A-Za-z0-9_-]+$/.test(text)) return null;
  const padded = text.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (text.length % 4)) % 4);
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

function canonicalQueryKey(filter) {
  const keys = ['code', 'name', 'featureId', 'province', 'level', 'type', 'year', 'fromYear', 'toYear'];
  const ordered = {};
  for (const key of keys) if (filter[key] !== undefined) ordered[key] = filter[key];
  return JSON.stringify(ordered);
}

async function queryFingerprint(filter, version) {
  return await sha256Hex(new TextEncoder().encode(`${version}\n${canonicalQueryKey(filter)}`));
}

async function encodeCursor(filter, version, after, kind) {
  const q = await queryFingerprint(filter, version);
  return base64UrlEncode(JSON.stringify({ v: 1, k: kind, ver: version, q, a: after }));
}

async function decodeCursor(raw, filter, version, kind) {
  if (raw.length > MAX_CURSOR_CHARS) {
    throw new RegionEventsError(400, 'invalid_cursor', 'cursor 无效');
  }
  const text = base64UrlDecode(raw);
  if (text === null) throw new RegionEventsError(400, 'invalid_cursor', 'cursor 无效');
  let doc;
  try {
    doc = JSON.parse(text);
  } catch {
    throw new RegionEventsError(400, 'invalid_cursor', 'cursor 无效');
  }
  if (!doc || typeof doc !== 'object' || Array.isArray(doc) || doc.v !== 1 || doc.k !== kind
    || typeof doc.ver !== 'string' || typeof doc.q !== 'string'
    || !Number.isSafeInteger(doc.a) || doc.a < -1) {
    throw new RegionEventsError(400, 'invalid_cursor', 'cursor 无效');
  }
  if (doc.ver !== version) {
    throw new RegionEventsError(400, 'invalid_cursor', 'cursor 与当前事件索引版本不匹配，请从第一页重新查询');
  }
  const expected = await queryFingerprint(filter, version);
  if (doc.q !== expected) {
    throw new RegionEventsError(400, 'invalid_cursor', 'cursor 与当前查询条件不匹配，请从第一页重新查询');
  }
  return doc.a;
}

// ---- public projection ------------------------------------------------------

function publicEvent(row, match) {
  return {
    id: row.id,
    year: row.year,
    type: row.type,
    title: row.title,
    level: row.level,
    name: row.name,
    code: row.code,
    province: row.province,
    provinceCode: row.provinceCode,
    provinceName: row.provinceName,
    provinceCodeSource: row.provinceCodeSource,
    beforeName: row.beforeName,
    beforeCode: row.beforeCode,
    afterName: row.afterName,
    afterCode: row.afterCode,
    before: row.before,
    after: row.after,
    when: row.when,
    identityBinding: row.identityBinding,
    source: row.source,
    match,
  };
}

function requestedYearsMissing(coverageYears, filter) {
  const published = new Set((coverageYears.years || []).map(Number));
  const requested = [];
  if (filter.year !== undefined) requested.push(filter.year);
  else {
    const lo = filter.fromYear ?? filter.toYear;
    const hi = filter.toYear ?? filter.fromYear;
    if (lo !== undefined && hi !== undefined) {
      for (let year = lo; year <= hi; year += 1) requested.push(year);
    }
  }
  return requested.filter((year) => !published.has(year));
}

function coverageBlock({ mode, index, sourceSha256, filter, degraded }) {
  const eventYears = mode === 'indexed'
    ? index.coverage.eventYears
    : {
      first: index.firstYear,
      last: index.lastYear,
      years: index.years,
      missingYears: index.missingYears,
    };
  const missingForRequest = requestedYearsMissing(eventYears, filter);
  return {
    mode,
    degraded: Boolean(degraded),
    indexVersion: mode === 'indexed' ? index.version : null,
    sourceSha256,
    eventYears: {
      first: eventYears.first,
      last: eventYears.last,
      missingYears: eventYears.missingYears,
    },
    requestedYears: filter.year !== undefined ? [filter.year]
      : (filter.fromYear !== undefined || filter.toYear !== undefined)
        ? [filter.fromYear ?? YEAR_MIN, filter.toYear ?? YEAR_MAX]
        : null,
    requestedYearsWithoutPublishedEvents: missingForRequest,
    sideBinding: mode === 'indexed' ? index.coverage.sideBinding : index.sideBinding,
    notes: mode === 'indexed'
      ? index.coverage.notes
      : [
        '当前使用退化模式：仅读取已公开的 changes/index.json 做有界扫描（未部署预构建事件索引）',
        '退化模式不提供按 featureId/代码/名称的预计算候选；每次请求扫描单份公开索引，行数上限 6000',
        '缺失年份表示该年没有任何已公开事件记录，不等于该年没有行政区划调整',
        '未绑定的一侧保持 null，不做名称/代码相似度推断；provinceCode 仅取自公开记录字面值',
      ],
  };
}

function absenceBlock(events, coverage, candidateCount, complete, hasMore) {
  if (events.length > 0) return null;
  return {
    matchedInPublishedIndex: 0,
    provenNoAdministrativeChange: false,
    conclusion: complete
      ? '在已公开事件索引中未匹配到事件记录；不能据此推断该地区或该年份没有发生行政区划调整。'
      : '本次扫描范围内未匹配到事件记录，且候选尚未扫描完（hasMore=true，请用 nextCursor 继续）；不能据此推断没有行政区划调整。',
    candidateCount,
    scanComplete: complete,
    hasMore,
    indexScope: {
      eventYears: coverage.eventYears,
      requestedYearsWithoutPublishedEvents: coverage.requestedYearsWithoutPublishedEvents,
    },
  };
}

// ---- indexed scan -----------------------------------------------------------

async function scanIndexed(env, loaded, filter, limit, afterOrdinal) {
  const { index, sourceSha256 } = loaded;
  const candidates = candidateOrdinals(index.selectors, filter);
  const range = yearRangeOf(filter);
  const startIndex = firstCandidateAfter(candidates, afterOrdinal);
  const loadedShards = new Map();
  const collected = [];
  let shardReads = 0;
  let scanned = 0;
  let nextIndex = startIndex;

  for (let i = startIndex; i < candidates.length; i += 1) {
    const ordinal = candidates[i];
    const shardIdx = shardIndexFor(index.shards, ordinal);
    if (shardIdx < 0) {
      throw new RegionEventsError(503, 'event_index_corrupt', '候选序号不在任何事件分片内');
    }
    const meta = index.shards[shardIdx];
    if (range && (meta.lastYear < range.lo || meta.firstYear > range.hi)) {
      nextIndex = i + 1;
      continue;
    }
    if (!loadedShards.has(shardIdx)) {
      if (shardReads >= MAX_SHARD_READS) break;
      loadedShards.set(shardIdx, await loadShard(env, index, meta));
      shardReads += 1;
    }
    const rows = loadedShards.get(shardIdx);
    const row = rows[ordinal - meta.first];
    if (!row || row.ordinal !== ordinal) {
      throw new RegionEventsError(503, 'event_index_corrupt', '事件分片序号不一致');
    }
    scanned += 1;
    const match = matchRow(row, filter);
    if (!match) { nextIndex = i + 1; continue; }
    collected.push(publicEvent(row, match));
    nextIndex = i + 1;
    if (collected.length === limit) break;
  }

  const hasMore = nextIndex < candidates.length;
  let nextCursor = null;
  if (hasMore) {
    const after = nextIndex === 0 ? afterOrdinal : candidates[nextIndex - 1];
    nextCursor = await encodeCursor(filter, index.version, after, 'i');
  }
  const coverage = coverageBlock({
    mode: 'indexed', index, sourceSha256, filter, degraded: false,
  });
  return {
    events: collected,
    page: {
      limit,
      returned: collected.length,
      hasMore,
      nextCursor,
      candidateCount: candidates.length,
      scanned,
      shardReads,
      complete: !hasMore,
    },
    coverage,
  };
}

// ---- degraded bounded scan ---------------------------------------------------

async function scanDegraded(loaded, filter, limit, afterIndex) {
  const { rows, sourceSha256 } = loaded;
  const years = [...new Set(rows.map((row) => row.year))].sort((a, b) => a - b);
  const missingYears = [];
  for (let year = YEAR_MIN; year <= YEAR_MAX; year += 1) {
    if (!years.includes(year)) missingYears.push(year);
  }
  const summary = {
    firstYear: years[0],
    lastYear: years[years.length - 1],
    years,
    missingYears,
    sideBinding: {
      before: rows.filter((row) => row.before).length,
      after: rows.filter((row) => row.after).length,
      both: rows.filter((row) => row.before && row.after).length,
      neither: rows.filter((row) => !row.before && !row.after).length,
    },
  };
  const collected = [];
  let scanned = 0;
  let nextIndex = Math.max(0, afterIndex + 1);
  while (nextIndex < rows.length) {
    if (scanned >= MAX_DEGRADED_SCAN_ROWS) break;
    const row = rows[nextIndex];
    scanned += 1;
    nextIndex += 1;
    const match = matchRow(row, filter);
    if (!match) continue;
    collected.push(publicEvent(row, match));
    if (collected.length === limit) break;
  }
  const hasMore = nextIndex < rows.length;
  const version = `degraded:${sourceSha256}`;
  let nextCursor = null;
  if (hasMore) nextCursor = await encodeCursor(filter, version, nextIndex - 1, 'd');
  const coverage = coverageBlock({
    mode: 'degraded', index: summary, sourceSha256, filter, degraded: true,
  });
  return {
    events: collected,
    page: {
      limit,
      returned: collected.length,
      hasMore,
      nextCursor,
      candidateCount: null,
      scanned,
      shardReads: 0,
      complete: !hasMore,
    },
    coverage,
  };
}

// ---- handler ----------------------------------------------------------------

export async function handleRegionEvents(request, env = {}) {
  try {
    if (!request || typeof request.url !== 'string') {
      throw new RegionEventsError(400, 'invalid_request', '请求无效');
    }
    let url;
    try {
      url = new URL(request.url);
    } catch {
      throw new RegionEventsError(400, 'invalid_request', '请求无效');
    }
    const path = url.pathname.replace(/\/+$/, '') || '/';
    if (path !== ROUTE) throw new RegionEventsError(404, 'not_found', '接口不存在');
    const method = String(request.method || 'GET').toUpperCase();
    if (method !== 'GET') {
      throw new RegionEventsError(405, 'method_not_allowed', '仅支持 GET 请求');
    }
    const { filter, limit, cursor } = parseQuery(url.searchParams);

    const indexed = await loadIndexed(env);
    let loaded;
    if (indexed) {
      loaded = indexed;
    } else {
      loaded = await loadDegraded(env);
      if (!loaded) {
        throw new RegionEventsError(503, 'event_index_unavailable',
          '事件索引暂不可用；为避免被误读为“无事件”，本次请求不返回空结果');
      }
    }

    let result;
    if (loaded.mode === 'indexed') {
      const version = loaded.index.version;
      const after = cursor === null ? -1 : await decodeCursor(cursor, filter, version, 'i');
      result = await scanIndexed(env, loaded, filter, limit, after);
    } else {
      const version = `degraded:${loaded.sourceSha256}`;
      const after = cursor === null ? -1 : await decodeCursor(cursor, filter, version, 'd');
      result = await scanDegraded(loaded, filter, limit, after);
    }

    const payload = {
      ok: true,
      schema: RESPONSE_SCHEMA,
      route: ROUTE,
      query: {
        ...filter,
        limit,
        cursor: cursor === null ? null : 'opaque',
      },
      events: result.events,
      page: result.page,
      coverage: result.coverage,
      resultNotice: RESULT_NOTICE,
    };
    const absence = absenceBlock(result.events, result.coverage, result.page.candidateCount,
      result.page.complete, result.page.hasMore);
    if (absence) payload.absence = absence;
    return jsonResponse(payload, 200, {
      'X-CTAmap-Event-Mode': result.coverage.mode,
      'X-CTAmap-Event-Index-Version': result.coverage.indexVersion || 'degraded',
    });
  } catch (error) {
    if (error instanceof RegionEventsError) return errorResponse(error);
    return errorResponse(new RegionEventsError(503, 'unavailable', '事件查询服务暂不可用'));
  }
}

export default { handleRegionEvents };
