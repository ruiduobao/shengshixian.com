// CTAmap Cloudflare Pages Advanced Mode worker.
// Public data objects live in the R2 binding env.DATA and are produced by
// cloud/build_public.py (manifest.json + packages/YYYY/...). Download files are
// a separate, explicitly indexed tree (downloads/index.json +
// downloads/TYYYY.gpkg); missing downloads never fall back to research data.
// Account/session and proposal handlers are loaded dynamically so the worker
// can be bundled by esbuild while keeping those modules independently owned.
import legacyRouteMap from '../compat/legacy-route-map.json' with { type: 'json' };

const FIRST_YEAR = 1949;
const LAST_YEAR = 2026;
const LEVELS = ['province', 'prefecture', 'county'];
const YEAR_RE = /^[0-9]{4}$/;
const PROVINCE_RE = /^[0-9]{6}$/;
const SAFE_NAME_RE = /^[A-Za-z0-9._-]{1,64}$/;
const MAX_SEARCH_TERM = 64;
const MAX_SEARCH_RESULTS = 50;

const NEW_PAGES = new Set(['atlas', 'download', 'edit', 'guide', 'review', 'compare', 'changes', 'login', 'clues']);
const PRIVATE_NEW_PAGES = new Set(['review', 'login', 'clues']);
const ROOT_FILES = new Set([
  '/favicon.svg', '/favicon.ico', '/favicon.png', '/apple-touch-icon.png',
  '/robots.txt', '/sitemap.xml', '/manifest.webmanifest', '/site.webmanifest',
  '/sitemap-years.xml',
]);
const DENIED_FIRST_SEGMENTS = new Set([
  'server', 'dist', 'legacy', 'node_modules', 'src', 'tools',
  'runtime', 'cloud', 'compat', 'logs', 'qa',
]);
const STATIC_PREFIXES = ['/assets/', '/home/', '/years/', '/img/', '/crowd/', '/markmap/', '/pages/', '/en/', '/blog/'];
const CHANGES_DIFF_RE = /^\/changes\/diffs\/(\d{4})\.json$/;
const CHANGES_DIFF_FIRST_YEAR = 1950;
const CHANGES_DIFF_LAST_YEAR = 2026;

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
  return jsonResponse({ error: message }, status, extra);
}

function notFound(path) {
  if (path === '/api' || path.startsWith('/api/')) return errorJson(404, '接口不存在');
  return new Response(
    '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>404 · CTAmap</title></head><body><h1>页面不存在</h1></body></html>',
    { status: 404, headers: { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff' } },
  );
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

async function handleYears(env) {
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

async function applyEditLayerToFeatures(env, year, level, province, features) {
  const editText = await readR2Text(env, `edit-layers/${year}/features/${level}/${province}.json`, '编辑底图暂不可用');
  if (editText === null) return null;
  const edit = parseJsonText(editText, '编辑底图暂不可用');
  if (!edit || edit.type !== 'FeatureCollection' || !Array.isArray(edit.features)) throw new DataError(503, '编辑底图无效');
  const indexed = new Map();
  for (const f of edit.features) {
    const p = f?.properties, id = p?.featureId;
    if (f?.type !== 'Feature' || typeof id !== 'string' || !id || indexed.has(id) || Number(p.year) !== year || p.level !== level || !f.geometry || !['Polygon','MultiPolygon'].includes(f.geometry.type) || !Array.isArray(f.geometry.coordinates)) throw new DataError(503, '编辑底图无效');
    indexed.set(id, f.geometry);
  }
  const seen = new Set();
  const edited = features.map(f => {
    const id = f?.properties?.featureId;
    if (typeof id !== 'string' || seen.has(id) || !indexed.has(id) || Number(f.properties.year) !== year || f.properties.level !== level) throw new DataError(503, '编辑底图无效');
    seen.add(id);
    return { ...f, geometry: indexed.get(id) };
  });
  if (seen.size !== indexed.size) throw new DataError(503, '编辑底图无效');
  return edited;
}

async function applyNationwideEditLayers(env, year, level, collection) {
  if (env?.EDIT_LAYERS_ENABLED !== 'true') return collection;
  const groups = new Map();
  for (let index = 0; index < collection.features.length; index += 1) {
    const code = collection.features[index]?.properties?.provinceCode;
    if (typeof code !== 'string' || !PROVINCE_RE.test(code)) continue;
    if (!groups.has(code)) groups.set(code, []);
    groups.get(code).push(index);
  }
  if (!groups.size) return collection;
  let features = collection.features;
  let changed = false;
  for (const code of [...groups.keys()].sort()) {
    const indexes = groups.get(code);
    const edited = await applyEditLayerToFeatures(env, year, level, code, indexes.map((index) => features[index]));
    if (edited === null) continue;
    if (!changed) {
      features = collection.features.slice();
      changed = true;
    }
    for (let i = 0; i < indexes.length; i += 1) features[indexes[i]] = edited[i];
  }
  return changed ? { ...collection, features } : collection;
}

async function applyEditLayers(env, year, level, province, collection) {
  if (env?.EDIT_LAYERS_ENABLED !== 'true') return collection;
  if (province === 'all' && level !== 'province') {
    return applyNationwideEditLayers(env, year, level, collection);
  }
  const edited = await applyEditLayerToFeatures(env, year, level, province, collection.features);
  return edited === null ? collection : { ...collection, features: edited };
}

function parseFeatureCollection(text) {
  const collection = parseJsonText(text, '目录暂不可用');
  if (!collection || collection.type !== 'FeatureCollection' || !Array.isArray(collection.features)) {
    throw new DataError(503, '目录暂不可用');
  }
  return collection;
}

function catalogProvinceCodes(catalog, year, level) {
  if (!catalog || typeof catalog !== 'object' || Array.isArray(catalog)
    || !catalog.levels || typeof catalog.levels !== 'object' || Array.isArray(catalog.levels)) {
    throw new DataError(503, '目录暂不可用');
  }
  if (catalog.year !== undefined && catalog.year !== year) throw new DataError(503, '目录暂不可用');
  const entries = catalog.levels[level];
  if (!Array.isArray(entries)) throw new DataError(503, '目录暂不可用');
  const codes = new Set();
  for (const entry of entries) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)
      || typeof entry.code !== 'string' || !PROVINCE_RE.test(entry.code) || codes.has(entry.code)) {
      throw new DataError(503, '目录暂不可用');
    }
    codes.add(entry.code);
  }
  return [...codes].sort();
}

async function loadFeaturesForScope(env, year, level, province) {
  if (province !== 'all' || level === 'province') {
    const key = level === 'province'
      ? `packages/${year}/features/province/all.json`
      : `packages/${year}/features/${level}/${province}.json`;
    const text = await readR2Text(env, key, '目录暂不可用');
    if (text === null) return null;
    return { collection: parseFeatureCollection(text), text, nationwide: false };
  }
  // Nationwide prefecture/county: prefer the prebuilt all.json, otherwise
  // merge per-province shards in catalogue order.
  const allText = await readR2Text(env, `packages/${year}/features/${level}/all.json`, '目录暂不可用');
  if (allText !== null) {
    return { collection: parseFeatureCollection(allText), text: allText, nationwide: true };
  }
  const catalogText = await readR2Text(env, `packages/${year}/catalog.json`, '目录暂不可用');
  if (catalogText === null) return null;
  const catalog = parseJsonText(catalogText, '目录暂不可用');
  const codes = catalogProvinceCodes(catalog, year, level);
  const features = [];
  for (const code of codes) {
    const text = await readR2Text(env, `packages/${year}/features/${level}/${code}.json`, '目录暂不可用');
    if (text === null) return null;
    features.push(...parseFeatureCollection(text).features);
  }
  return { collection: { type: 'FeatureCollection', features }, text: null, nationwide: true };
}

async function overlayNationwide(overlay, db, year, level, collection) {
  const groups = new Map();
  for (let index = 0; index < collection.features.length; index += 1) {
    const code = collection.features[index]?.properties?.provinceCode;
    if (typeof code !== 'string' || !PROVINCE_RE.test(code)) continue;
    if (!groups.has(code)) groups.set(code, []);
    groups.get(code).push(index);
  }
  if (!groups.size) return collection;
  const replaced = new Map();
  const removed = new Set();
  const extras = [];
  for (const code of [...groups.keys()].sort()) {
    const indexes = groups.get(code);
    const group = indexes.map((index) => collection.features[index]);
    const scoped = await overlay(db, { year, level, province: code }, { type: 'FeatureCollection', features: group }, false);
    const byId = new Map();
    for (const feature of scoped.features) {
      const id = feature?.properties?.featureId;
      if (typeof id === 'string' && !byId.has(id)) byId.set(id, feature);
    }
    for (const index of indexes) {
      const id = collection.features[index]?.properties?.featureId;
      if (typeof id === 'string' && byId.has(id)) {
        replaced.set(index, byId.get(id));
        byId.delete(id);
      } else {
        removed.add(index);
      }
    }
    for (const feature of byId.values()) extras.push(feature);
  }
  const features = [];
  for (let index = 0; index < collection.features.length; index += 1) {
    if (removed.has(index)) continue;
    features.push(replaced.get(index) ?? collection.features[index]);
  }
  features.push(...extras);
  return { ...collection, features };
}

async function handleFeatures(env, params) {
  const year = parseYearParam(params);
  if (year === null) return errorJson(400, 'year 必须是 1949 至 2026 的四位年份');
  const level = oneParam(params, 'level');
  if (level === null || !LEVELS.includes(level)) {
    return errorJson(400, 'level 必须是 province、prefecture 或 county');
  }
  const provinceValues = params.getAll('province');
  if (provinceValues.length === 0 || provinceValues[0] === '') return errorJson(400, '缺少 province 参数');
  if (provinceValues.length !== 1) return errorJson(400, 'province 必须是六位省级代码，或省级层的 all');
  const province = provinceValues[0];
  if (province !== 'all' && !PROVINCE_RE.test(province)) {
    return errorJson(400, 'province 必须是六位省级代码，或省级层的 all');
  }
  if (level === 'province' && province !== 'all') return errorJson(400, '省级层仅支持 province=all');
  const loaded = await loadFeaturesForScope(env, year, level, province);
  if (loaded === null) return errorJson(404, '未找到对应要素数据');
  const { collection, text, nationwide } = loaded;
  const base = await applyEditLayers(env, year, level, province, collection);
  if (!env?.DB) {
    if (base === collection && text !== null) return jsonTextResponse(text);
    return jsonResponse(base);
  }
  const { overlay } = await import('./topology.mjs');
  if (nationwide) return jsonResponse(await overlayNationwide(overlay, env.DB, year, level, base));
  return jsonResponse(await overlay(env.DB, { year, level, province }, base, false));
}

function compareBinary(a, b) {
  const left = typeof a === 'string' ? a : '';
  const right = typeof b === 'string' ? b : '';
  return left < right ? -1 : left > right ? 1 : 0;
}

async function handleSearch(env, params) {
  const year = parseYearParam(params);
  if (year === null) return errorJson(400, 'year 必须是 1949 至 2026 的四位年份');
  const qValues = params.getAll('q');
  if (qValues.length === 0) return errorJson(400, '请提供一个搜索关键词');
  if (qValues.length !== 1) return errorJson(400, '搜索关键词须为 1 至 64 个有效字符');
  const rawTerm = qValues[0];
  if (rawTerm.length > MAX_SEARCH_TERM || /[\x00-\x1f\x7f]/.test(rawTerm)) {
    return errorJson(400, '搜索关键词须为 1 至 64 个有效字符');
  }
  const term = rawTerm.trim();
  if (!term) return errorJson(400, '搜索关键词须为 1 至 64 个有效字符');

  const text = await readR2Text(env, `packages/${year}/search.json`, '目录暂不可用');
  if (text === null) return errorJson(404, '未找到该年份的搜索索引');
  const search = parseJsonText(text, '目录暂不可用');
  if (!search || typeof search !== 'object' || Array.isArray(search) || !Array.isArray(search.results)) {
    throw new DataError(503, '目录暂不可用');
  }

  const matched = [];
  for (const item of search.results) {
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

async function readDownloadsIndex(env) {
  const text = await readR2Text(env, 'downloads/index.json', '下载服务暂不可用');
  if (text === null) return { files: [], byYear: new Map() };
  const parsed = parseJsonText(text, '下载索引暂不可用');
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed) || !Array.isArray(parsed.files)) {
    throw new DataError(503, '下载索引暂不可用');
  }
  const seen = new Set();
  const files = [];
  for (const raw of parsed.files) {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new DataError(503, '下载索引暂不可用');
    const year = raw.year;
    if (!Number.isInteger(year) || year < FIRST_YEAR || year > LAST_YEAR || seen.has(year)) {
      throw new DataError(503, '下载索引暂不可用');
    }
    const bytes = raw.bytes;
    if (!Number.isInteger(bytes) || bytes < 0) throw new DataError(503, '下载索引暂不可用');
    const version = raw.version;
    if (typeof version !== 'string' || !SAFE_NAME_RE.test(version)) throw new DataError(503, '下载索引暂不可用');
    const url = `/api/download?year=${year}`;
    if (raw.url !== undefined && raw.url !== url) throw new DataError(503, '下载索引暂不可用');
    const item = { year, bytes, version, url };
    if (raw.sha256 !== undefined) {
      if (typeof raw.sha256 !== 'string' || raw.sha256.length > 256 || /[\x00-\x1f\x7f]/.test(raw.sha256)) {
        throw new DataError(503, '下载索引暂不可用');
      }
      item.sha256 = raw.sha256;
    }
    // Existing R2 indexes may carry an internal revision marker. Validate it
    // so corrupt indexes still fail closed, but never expose it via the API.
    if (raw.revision !== undefined && raw.revision !== null) {
      if (typeof raw.revision !== 'string' || !SAFE_NAME_RE.test(raw.revision)) {
        throw new DataError(503, '下载索引暂不可用');
      }
    }
    seen.add(year);
    files.push(item);
  }
  files.sort((a, b) => a.year - b.year);
  return { files, byYear: new Map(files.map((item) => [item.year, item])) };
}

async function handleFiles(env) {
  const { files } = await readDownloadsIndex(env);
  if (!files.length) return jsonResponse({ files });
  const text = await readR2Text(env, 'annual-formats/sizes.json', '下载索引暂不可用');
  if (text === null) {
    for (const file of files) file.formats = {};
    return jsonResponse({ files });
  }
  const sizes = parseJsonText(text, '下载索引暂不可用');
  if (!sizes || typeof sizes !== 'object' || Array.isArray(sizes)) throw new DataError(503, '下载索引暂不可用');
  for (const file of files) {
    const yearSizes = sizes[file.year];
    if (!yearSizes || typeof yearSizes !== 'object' || Array.isArray(yearSizes)) throw new DataError(503, '下载索引暂不可用');
    file.formats = {};
    for (const format of ['kml', 'shp', 'geojson']) {
      const size = yearSizes[format];
      if (!Number.isSafeInteger(size) || size <= 0) throw new DataError(503, '下载索引暂不可用');
      file.formats[format] = { size };
    }
  }
  return jsonResponse({ files });
}

async function handleDownload(env, params, method = 'GET') {
  const year = parseYearParam(params);
  if (year === null) return errorJson(400, 'year 必须是 1949 至 2026 的四位年份');
  const formats = params.getAll('format');
  if (formats.length > 1 || (formats.length === 1 && !['gpkg', 'shp', 'kml', 'geojson'].includes(formats[0]))) {
    return errorJson(400, 'format 必须是 gpkg、shp、kml 或 geojson');
  }
  const layers = params.getAll('layer');
  if (layers.length > 1 || (layers.length === 1 && !['maritime', 'county', 'prefecture', 'province'].includes(layers[0]))) {
    return errorJson(400, 'layer 必须是 maritime、county、prefecture 或 province');
  }
  if (layers.length === 1) return errorJson(404, `未找到 ${year} 年的 ${layers[0]} 图层数据`);
  const format = formats[0] ?? 'gpkg';
  if (format !== 'gpkg') {
    const label = format.toUpperCase();
    const bucket = env?.DATA;
    if (!bucket || typeof bucket.get !== 'function') throw new DataError(503, `${label} 文件暂不可读`);
    let object;
    try {
      const key = `annual-formats/${year}/${format}.zip`;
      object = method === 'HEAD' && typeof bucket.head === 'function' ? await bucket.head(key) : await bucket.get(key);
    } catch {
      throw new DataError(503, `${label} 文件暂不可读`);
    }
    if (object === null || object === undefined) return errorJson(404, `未找到 ${year} 年的 ${label} 文件`);
    let body;
    try {
      if (method === 'HEAD') {
        if (object.body && typeof object.body.cancel === 'function') await object.body.cancel();
        body = null;
      } else if (object.body !== undefined && object.body !== null) body = object.body;
      else if (typeof object.arrayBuffer === 'function') body = await object.arrayBuffer();
      else if (typeof object.text === 'function') body = await object.text();
      else throw new Error('unreadable');
    } catch {
      throw new DataError(503, `${label} 文件暂不可读`);
    }
    const headers = {
      'Content-Type': 'application/zip',
      'Cache-Control': 'no-store',
      'X-Content-Type-Options': 'nosniff',
      'Content-Disposition': `attachment; filename="CTAmap_${year}_${label}.zip"`,
      'X-CTAmap-Year': String(year),
    };
    if (Number.isInteger(object.size) && object.size >= 0) headers['Content-Length'] = String(object.size);
    return new Response(body, { status: 200, headers });
  }
  const { byYear } = await readDownloadsIndex(env);
  const entry = byYear.get(year);
  if (!entry) return errorJson(404, `未找到 ${year} 年的 GPKG 文件`);

  const bucket = env?.DATA;
  if (!bucket || typeof bucket.get !== 'function') throw new DataError(503, 'GPKG 文件暂不可读');
  let object;
  try {
    // Only the explicit, indexed public download key is ever read here.
    const key = `downloads/T${year}.gpkg`;
    object = method === 'HEAD' && typeof bucket.head === 'function' ? await bucket.head(key) : await bucket.get(key);
  } catch {
    throw new DataError(503, 'GPKG 文件暂不可读');
  }
  if (object === null || object === undefined) return errorJson(404, `未找到 ${year} 年的 GPKG 文件`);

  let body;
  let size;
  try {
    if (method === 'HEAD') {
      if (object.body && typeof object.body.cancel === 'function') await object.body.cancel();
      body = null;
    } else if (object.body !== undefined && object.body !== null) body = object.body;
    else if (typeof object.arrayBuffer === 'function') body = await object.arrayBuffer();
    else if (typeof object.text === 'function') body = await object.text();
    else throw new Error('unreadable');
    size = Number.isInteger(object.size) && object.size >= 0 ? object.size : entry.bytes;
  } catch {
    throw new DataError(503, 'GPKG 文件暂不可读');
  }

  const headers = {
    'Content-Type': 'application/geopackage+sqlite3',
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Content-Disposition': `attachment; filename="CTAmap_${year}_${entry.version}.gpkg"`,
    'X-CTAmap-Version': entry.version,
    'X-CTAmap-Year': String(year),
    'X-CTAmap-Layers': 'province,prefecture,county',
  };
  if (Number.isFinite(size) && size >= 0) headers['Content-Length'] = String(size);
  return new Response(body, { status: 200, headers });
}

// ---- Account / proposals integration --------------------------------------

let sessionModulePromise = null;
let proposalsModulePromise = null;
let accountsModulePromise = null;
let cluesModulePromise = null;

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

async function callClues(request, env, path) {
  const route = normalizeRoutePath(path);
  if (route !== '/api/clues' && !route.startsWith('/api/clues/')) return null;
  try {
    const mod = await loadCluesModule();
    if (!mod || typeof mod.handleClues !== 'function') {
      return hardenPrivateResponse(errorJson(503, '线索服务暂不可用'));
    }
    const response = await mod.handleClues(request, env);
    if (!(response instanceof Response)) return hardenPrivateResponse(errorJson(404, '接口不存在'));
    return hardenPrivateResponse(response);
  } catch {
    return hardenPrivateResponse(errorJson(503, '线索服务暂不可用'));
  }
}

async function callNativeFeatures(request, env, path, method, context) {
  const route = normalizeRoutePath(path);
  if (route !== '/api/native-features' && route !== '/api/native-features-meta') return null;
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
    const response = await handler(request, env, context);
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

function makeLookupFeature(env) {
  return async (year, level, province, featureId) => {
    if (typeof year === 'string' && YEAR_RE.test(year)) year = Number(year);
    if (!Number.isInteger(year) || year < FIRST_YEAR || year > LAST_YEAR) return null;
    if (!LEVELS.includes(level)) return null;
    if (typeof province !== 'string' || !PROVINCE_RE.test(province)) return null;
    if (typeof featureId !== 'string' || !featureId || featureId.length > 256) return null;
    const key = level === 'province'
      ? `packages/${year}/features/province/all.json`
      : `packages/${year}/features/${level}/${province}.json`;
    const text = await readR2Text(env, key, '目录暂不可用');
    if (text === null) return null;
    const collection = parseJsonText(text, '目录暂不可用');
    if (!collection || collection.type !== 'FeatureCollection' || !Array.isArray(collection.features)) {
      throw new DataError(503, '目录暂不可用');
    }
    for (const feature of collection.features) {
      if (!feature || feature.type !== 'Feature' || !feature.properties
        || typeof feature.properties !== 'object' || Array.isArray(feature.properties)) continue;
      const properties = feature.properties;
      if (properties.featureId !== featureId) continue;
      if (properties.provinceCode != null && properties.provinceCode !== province) continue;
      if (properties.year != null && Number(properties.year) !== year) continue;
      if (properties.level != null && properties.level !== level) continue;
      return feature;
    }
    return null;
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

// Native annual data owns /api/files and /api/download when the deployment
// explicitly opts in. Missing/incomplete/corrupt native index fails closed;
// the legacy Worker download path remains the no-native-material fallback.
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
  if (env?.NATIVE_ANNUAL_ENABLED !== 'true') return null;
  if (route !== '/api/files' && route !== '/api/download') return null;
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
        const params = new URLSearchParams({ year: String(year), level, province });
        const response = await handleFeatures({ ...env, DB: undefined }, params);
        if (!response.ok) throw new DataError(response.status, '未找到对应要素数据');
        return await response.json();
      });
    } catch (error) {
      return errorJson(error.status || 503, error.status ? error.message : '拓扑服务暂不可用');
    }
  }
  const proposalResponse = await handleProposalRoutes(request, env, route);
  if (proposalResponse) return proposalResponse;
  const ownRoutes = new Set(['/api/years', '/api/catalog', '/api/features', '/api/search', '/api/files', '/api/download']);
  if (!ownRoutes.has(route)) return errorJson(404, '接口不存在');
  if (route === '/api/download' && method === 'HEAD') {
    let response;
    try {
      response = await handleDownload(env, url.searchParams, method);
    } catch (error) {
      response = error instanceof DataError
        ? errorJson(error.status, error.message)
        : errorJson(500, '服务暂不可用');
    }
    return new Response(null, { status: response.status, statusText: response.statusText, headers: response.headers });
  }
  if (method !== 'GET') return errorJson(405, '仅支持 GET 请求', { Allow: route === '/api/download' ? 'GET, HEAD' : 'GET' });
  switch (route) {
    case '/api/years': return await handleYears(env);
    case '/api/catalog': return await handleCatalog(env, url.searchParams);
    case '/api/features': return await handleFeatures(env, url.searchParams);
    case '/api/search': return await handleSearch(env, url.searchParams);
    case '/api/files': return await handleFiles(env);
    case '/api/download': return await handleDownload(env, url.searchParams);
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

async function handleNewPage(request, env, url, path, method) {
  const info = newPageInfo(path);
  if (!info) return null;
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
      const cluesResponse = await callClues(request, env, path);
      if (cluesResponse) return cluesResponse;
      const nativeResponse = await callNativeFeatures(request, env, path, method, ctx);
      if (nativeResponse) return nativeResponse;
      const mapCatalogResponse = await callMapCatalog(request, env, path, method);
      if (mapCatalogResponse) return mapCatalogResponse;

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
