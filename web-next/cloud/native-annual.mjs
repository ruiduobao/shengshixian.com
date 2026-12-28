// Native-precision annual download API. Objects live in R2 under the dedicated
// env.ANNUAL_DOWNLOADS binding when configured (legacy complete DATA-only
// deployments keep using env.DATA). Both use the explicit native-annual/
// whitelist tree produced by tools/build_native_annual.py. When
// ANNUAL_DOWNLOADS_INDEX_SHA256 is set (required with ANNUAL_DOWNLOADS), the
// selected index bytes must match that pin before any index/data read is served.
// ANNUAL_DOWNLOADS_INDEX_KEY optionally selects one server-side index object:
// the default native-annual/index.json, or one immutable generation under the
// fixed native-annual/indexes/ prefix (single path segment, .json). The key is
// local configuration only, never request input, and there is no fallback
// between generations.
// This module never reads the simplified overview roots (downloads/,
// annual-formats/, packages/) and never falls back to them: a missing, corrupt
// or incomplete native build is rejected instead of silently degrading.
//
// R2 layout (the publish prefix is added by the release tooling):
//   native-annual/index.json                 (default, 1999-compatible)
//   native-annual/indexes/<name>.json        (optional immutable generation)
//   native-annual/downloads/TYYYY.gpkg
//   native-annual/annual-formats/YYYY/{shp,kml,geojson}.zip
//
// Downloads are streamed straight from R2's object body. Range requests are
// resolved against the validated index size and forwarded to R2 with an
// explicit { offset, length } range so a small range never buffers the whole
// package. Only the small index document is read with arrayBuffer().

import { sanitizePublicMessage } from './public-errors.mjs';

const FIRST_YEAR = 1949;
const LAST_YEAR = 2026;
const YEAR_COUNT = LAST_YEAR - FIRST_YEAR + 1; // 78 years
const PREFIX = 'native-annual/';
const DEFAULT_INDEX_KEY = `${PREFIX}index.json`;
const IMMUTABLE_INDEX_KEY_PREFIX = `${PREFIX}indexes/`;
const IMMUTABLE_INDEX_KEY_RE = /^native-annual\/indexes\/[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}\.json$/;
const PACKAGE_VERSION = 'native-annual';
const SCHEMA_VERSION = 1;
const PRECISION = 'native';
const FORMATS = Object.freeze(['shp', 'kml', 'geojson']);
const PUBLIC_FORMATS = Object.freeze(['gpkg', ...FORMATS]);
const FIELDS = Object.freeze([
  'featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind',
]);
const INDEX_KEYS = Object.freeze(['schemaVersion', 'version', 'precision', 'fields', 'years']);
const ENTRY_KEYS = Object.freeze(['year', 'gpkg', 'formats']);
const ENTRY_KEYS_WITH_LAYERS = Object.freeze(['year', 'gpkg', 'formats', 'layers']);
const LAYER_ENTRY_KEYS = Object.freeze([
  'objects', 'label', 'geometryType', 'sourceSha256', 'sourceVersion',
  'materialVersion', 'shared', 'temporal', 'historicalUse',
]);
const DOWNLOAD_ZIP_SUCCESSOR_SCHEMA = 'ctamap.maritime-release-zips-successor.v2';
const DOWNLOAD_ZIP_SUCCESSOR_KEYS = Object.freeze([
  'schema', 'releaseVersion', 'releaseObjectManifestSha256',
  'sourceMaterialVersion', 'sourceObjectManifestSha256',
  'sourceGpkgSha256', 'sourceGpkgBytes', 'source', 'declaration',
  'geometry', 'allYearsShared', 'attachments',
]);
const DOWNLOAD_ZIP_SUCCESSOR_SOURCE_KEYS = Object.freeze([
  'dataset', 'file', 'sha256', 'license', 'attributionSha256', 'officialReviewStatus',
]);
const DOWNLOAD_ZIP_SUCCESSOR_DECLARATION_KEYS = Object.freeze([
  'researchReference', 'wechatText', 'preserveOriginalFormatReadme', 'attachmentsIncludeSource',
]);
const DOWNLOAD_ZIP_SUCCESSOR_GEOMETRY_KEYS = Object.freeze([
  'featureCount', 'vertexCount', 'gpkgUnchanged',
]);
const DOWNLOAD_ZIP_SUCCESSOR_ATTACHMENT_KEYS = Object.freeze(['arcname', 'bytes', 'sha256']);
const DOWNLOAD_ZIP_SUCCESSOR_RELEASE_RE = /^maritime-publiczip-v1-[0-9a-f]{12}$/;
const DOWNLOAD_ZIP_WECHAT_LINE = '请关注公众号锐多宝';
const LOCKED_MARITIME_SOURCE = 'df79084baadcca17b61d5424b3b69f0d98c7182b2f3976f90b264fdcb20ab084';
const LOCKED_MARITIME_OBJECT_MANIFEST = 'aeb9ea568b9ae01334598d875775c9d31a3d559a72f972714a7b8f41be40fa95';
const LOCKED_MARITIME_GPKG_SHA256 = 'bea2930ef9e37b2485b213fa60375c30290d9d7c86bede4944fce917bd745ec5';
const LOCKED_MARITIME_GPKG_BYTES = 106496;
const LAYER_CODES = Object.freeze(['maritime', 'county', 'prefecture', 'province']);
const LAYER_MESSAGE = 'layer 必须是 maritime、county、prefecture 或 province';
// Shared modern maritime reference is locked to this authoritative 523
// material version; it is embedded in the canonical object key so every year
// resolves the same fixed object namespace.
const LOCKED_MARITIME_MATERIAL_VERSION = 'maritime-v1-df79084baadc';
// Reviewed material-version registry. Adding a future material version means
// adding one reviewed entry here; existing entries stay readable unchanged.
const MARITIME_MATERIAL_POLICIES = Object.freeze({
  [LOCKED_MARITIME_MATERIAL_VERSION]: Object.freeze({
    sourceSha256: LOCKED_MARITIME_SOURCE,
    sourceObjectManifestSha256: LOCKED_MARITIME_OBJECT_MANIFEST,
    sourceGpkgSha256: LOCKED_MARITIME_GPKG_SHA256,
    sourceGpkgBytes: LOCKED_MARITIME_GPKG_BYTES,
    releaseObjectManifestSha256: '509290fa34923def9f1fb00c9595b6978bc32a37bc8d97f71d72a23152c37359',
    attributionSha256: '5621104896096a9659b84fba4043c891029fe95f550a8294cdf8e2bdb6e04b9b',
    geometry: Object.freeze({ featureCount: 10, vertexCount: 199, gpkgUnchanged: true }),
    objectPins: Object.freeze({
      gpkg: Object.freeze({ bytes: LOCKED_MARITIME_GPKG_BYTES, sha256: LOCKED_MARITIME_GPKG_SHA256 }),
      shp: Object.freeze({ bytes: 8122, sha256: '8e43d7b71977d0889b0577ac5545adc9802c35e953b41c1eb575a6021bc308f8' }),
      kml: Object.freeze({ bytes: 9164, sha256: 'ac983640213caaf8db590cf927fc7743e70398b3f9e7dfb4ba7b50e59b08d766' }),
      geojson: Object.freeze({ bytes: 9444, sha256: '04b74fc2d3fe2771df0e6e9e07568dbc070b6f1306c05067d617a039d52bd5a5' }),
    }),
    attachmentPins: Object.freeze({
      'CITATION.txt': Object.freeze({ bytes: 2551, sha256: 'c11946abe54324f961294e1612d20c1d656deb8335eb396e921e5dd00aae6832' }),
      'README.txt': Object.freeze({ bytes: 2854, sha256: 'b1545f8505b899a766fb4377e1042d5d8774277846fcecc275145e1d74c14a98' }),
    }),
  }),
});
function maritimePolicyOf(materialVersion) {
  if (typeof materialVersion !== 'string' || !hasOwn(MARITIME_MATERIAL_POLICIES, materialVersion)) return null;
  return MARITIME_MATERIAL_POLICIES[materialVersion];
}
const LAYER_MATERIAL_VERSION_RE = /^[A-Za-z0-9._-]{1,128}$/;
const META_KEYS = Object.freeze(['key', 'bytes', 'sha256']);
const YEAR_RE = /^[0-9]{4}$/;
const SHA_RE = /^[0-9a-f]{64}$/;
const SAFE_TEXT_RE = /^[^\x00-\x1f\x7f]{1,256}$/;
// Object keys from the index may only use these characters. No backslash,
// colon, leading slash or dot segment is ever accepted.
const SAFE_KEY_RE = /^[A-Za-z0-9_-][A-Za-z0-9._/-]*$/;

export const NATIVE_ANNUAL_LIMITS = Object.freeze({
  maxIndexBytes: 2 * 1024 * 1024,
  maxResponseBytes: 8 * 1024 * 1024,
});

const JSON_HEADERS = Object.freeze({
  'Content-Type': 'application/json; charset=utf-8',
  'Cache-Control': 'no-store',
  'X-Content-Type-Options': 'nosniff',
});

export class NativeAnnualError extends Error {
  constructor(status, code, message, extra = null) {
    super(message);
    this.name = 'NativeAnnualError';
    this.status = status;
    this.code = code;
    this.extra = extra;
  }
}

function fail(status, code, message, extra = null) {
  throw new NativeAnnualError(status, code, message, extra);
}

function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function hasOwn(value, key) {
  return Object.prototype.hasOwnProperty.call(value, key);
}

function hasExactKeys(value, keys) {
  if (!isObject(value)) return false;
  const actual = Object.keys(value);
  if (actual.length !== keys.length) return false;
  return keys.every((key) => hasOwn(value, key));
}

function jsonResponse(data, status = 200, extra = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { ...JSON_HEADERS, ...extra },
  });
}

function normalizeYear(raw) {
  if (typeof raw !== 'string' || !YEAR_RE.test(raw)) {
    fail(400, 'invalid_request', 'year 必须是 1949 至 2026 的四位年份');
  }
  const year = Number(raw);
  if (!Number.isInteger(year) || year < FIRST_YEAR || year > LAST_YEAR) {
    fail(400, 'invalid_request', 'year 必须是 1949 至 2026 的四位年份');
  }
  return year;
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

// Top-level storage selection only. A half-configured dedicated storage setup
// is rejected explicitly and never falls back to the shared/national DATA
// bucket: ANNUAL_DOWNLOADS present without a valid binding fails closed, and a
// configured ANNUAL_DOWNLOADS_INDEX_SHA256 or ANNUAL_DOWNLOADS_INDEX_KEY
// without ANNUAL_DOWNLOADS fails closed. Legacy deployments with DATA only
// (and no annual-only config) keep the existing behavior.
function indexKeyOf(raw) {
  if (raw === undefined || raw === null) return DEFAULT_INDEX_KEY;
  if (typeof raw !== 'string') fail(503, 'index_key_invalid', '原生年度索引键配置无效');
  const key = raw.trim();
  if (key === DEFAULT_INDEX_KEY) return DEFAULT_INDEX_KEY;
  if (!key.startsWith(IMMUTABLE_INDEX_KEY_PREFIX) || !IMMUTABLE_INDEX_KEY_RE.test(key)) {
    fail(503, 'index_key_invalid', '原生年度索引键配置无效');
  }
  return key;
}

function storageOf(env) {
  const annualRaw = env?.ANNUAL_DOWNLOADS;
  const annualPresent = annualRaw !== undefined;
  const annualValid = Boolean(annualRaw && typeof annualRaw.get === 'function');
  const pinRaw = env?.ANNUAL_DOWNLOADS_INDEX_SHA256;
  const pinConfigured = pinRaw !== undefined && pinRaw !== null;
  const indexKeyRaw = env?.ANNUAL_DOWNLOADS_INDEX_KEY;
  const indexKeyConfigured = indexKeyRaw !== undefined && indexKeyRaw !== null;
  if (annualPresent && !annualValid) {
    fail(503, 'annual_binding_invalid', '年度专用存储绑定无效');
  }
  if ((pinConfigured || indexKeyConfigured) && !annualValid) {
    fail(503, 'annual_binding_required', '年度专用存储绑定缺失');
  }
  if (annualValid) {
    if (!pinConfigured) fail(503, 'index_pin_required', '原生年度索引校验配置缺失');
    if (typeof pinRaw !== 'string') fail(503, 'index_pin_invalid', '原生年度索引校验配置无效');
    const pin = pinRaw.trim().toLowerCase();
    if (!pin) fail(503, 'index_pin_required', '原生年度索引校验配置缺失');
    if (!SHA_RE.test(pin)) fail(503, 'index_pin_invalid', '原生年度索引校验配置无效');
    const indexKey = indexKeyOf(indexKeyRaw);
    return { bucket: annualRaw, pin, indexKey };
  }
  const bucket = env?.DATA;
  if (!bucket || typeof bucket.get !== 'function') {
    fail(503, 'unavailable', '原生年度数据暂不可用');
  }
  return { bucket, pin: null, indexKey: DEFAULT_INDEX_KEY };
}

function bucketOf(env) {
  return storageOf(env).bucket;
}

async function sha256Hex(bytes) {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle || typeof subtle.digest !== 'function') {
    fail(503, 'unavailable', '原生年度索引校验服务暂不可用');
  }
  let digest;
  try {
    digest = await subtle.digest('SHA-256', bytes);
  } catch {
    fail(503, 'unavailable', '原生年度索引校验失败');
  }
  const view = new Uint8Array(digest);
  let output = '';
  for (let index = 0; index < view.length; index += 1) {
    output += view[index].toString(16).padStart(2, '0');
  }
  return output;
}

function bucketError(error) {
  const status = Number(error?.status ?? error?.statusCode);
  if (status === 401 || status === 403) fail(403, 'forbidden', '无权读取原生年度数据');
  fail(503, 'unavailable', '原生年度数据暂不可用');
}

async function getObject(bucket, key, options) {
  try {
    return options ? await bucket.get(key, options) : await bucket.get(key);
  } catch (error) {
    bucketError(error);
  }
}

async function headObject(bucket, key) {
  try {
    if (typeof bucket.head === 'function') return await bucket.head(key);
    return await bucket.get(key);
  } catch (error) {
    bucketError(error);
  }
}

async function cancelObjectBody(object) {
  try {
    if (object && object.body && typeof object.body.cancel === 'function') {
      await object.body.cancel();
    }
  } catch { /* ignore cancel failures */ }
}

const UTF8_DECODER = new TextDecoder('utf-8', { fatal: true });

function decodeJson(bytes, label) {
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
  return data;
}

function validateMeta(meta, expectedKey, label) {
  if (!hasExactKeys(meta, META_KEYS)
    || meta.key !== expectedKey
    || !Number.isSafeInteger(meta.bytes) || meta.bytes <= 0
    || typeof meta.sha256 !== 'string' || !SHA_RE.test(meta.sha256)) {
    fail(503, 'corrupt', `${label}元数据无效`);
  }
  return { key: meta.key, bytes: meta.bytes, sha256: meta.sha256 };
}

function layerFormatExt(format) {
  return format === 'gpkg' ? 'gpkg' : `${format}.zip`;
}

// Canonical unique object key: admin layers bind real year + layer + format;
// shared maritime binds layer + locked fixed materialVersion + format.
function expectedLayerObjectKey(code, year, format, materialVersion) {
  const ext = layerFormatExt(format);
  if (code === 'maritime') {
    return `layers/maritime/${materialVersion}/${format}/maritime.${ext}`;
  }
  return `layers/${code}/${year}/${format}/T${year}.${ext}`;
}

function validateLayerMeta(meta, expectedKey, label) {
  if (!isObject(meta) || !hasExactKeys(meta, META_KEYS)
    || meta.key !== expectedKey
    || !Number.isSafeInteger(meta.bytes) || meta.bytes <= 0
    || typeof meta.sha256 !== 'string' || !SHA_RE.test(meta.sha256)) {
    fail(503, 'corrupt', `${label}图层对象无效`);
  }
  return { key: meta.key, bytes: meta.bytes, sha256: meta.sha256 };
}

function validateDownloadZipSuccessor(raw, layerRaw, objects, policy, label) {
  const bad = (msg) => fail(503, 'corrupt', `${label}${msg || '共享十段线后继声明无效'}`);
  if (!hasExactKeys(raw, DOWNLOAD_ZIP_SUCCESSOR_KEYS)) bad();
  if (raw.schema !== DOWNLOAD_ZIP_SUCCESSOR_SCHEMA) bad();
  if (typeof raw.releaseObjectManifestSha256 !== 'string'
    || raw.releaseObjectManifestSha256 !== policy.releaseObjectManifestSha256) bad();
  if (typeof raw.releaseVersion !== 'string'
    || !DOWNLOAD_ZIP_SUCCESSOR_RELEASE_RE.test(raw.releaseVersion)
    || raw.releaseVersion !== `maritime-publiczip-v1-${raw.releaseObjectManifestSha256.slice(0, 12)}`) bad();
  if (raw.sourceMaterialVersion !== layerRaw.materialVersion) bad();
  if (raw.sourceObjectManifestSha256 !== policy.sourceObjectManifestSha256) bad();
  if (raw.sourceGpkgBytes !== policy.sourceGpkgBytes
    || raw.sourceGpkgBytes !== objects.gpkg.bytes
    || raw.sourceGpkgSha256 !== policy.sourceGpkgSha256
    || raw.sourceGpkgSha256 !== objects.gpkg.sha256) bad();
  if (raw.allYearsShared !== true) bad('共享十段线后继 allYearsShared 无效');
  if (!isObject(raw.source) || !hasExactKeys(raw.source, DOWNLOAD_ZIP_SUCCESSOR_SOURCE_KEYS)) {
    bad('共享十段线后继来源声明无效');
  }
  const source = raw.source;
  for (const name of ['dataset', 'file', 'license', 'officialReviewStatus']) {
    if (typeof source[name] !== 'string' || !source[name].trim() || !SAFE_TEXT_RE.test(source[name])) {
      bad('共享十段线后继来源声明无效');
    }
  }
  if (typeof source.sha256 !== 'string' || !SHA_RE.test(source.sha256)
    || source.sha256 !== policy.sourceSha256
    || source.sha256 !== layerRaw.sourceSha256) bad('共享十段线后继来源 SHA 无效');
  if (typeof source.attributionSha256 !== 'string'
    || source.attributionSha256 !== policy.attributionSha256) {
    bad('共享十段线后继归属 SHA 无效');
  }
  if (!isObject(raw.declaration)
    || !hasExactKeys(raw.declaration, DOWNLOAD_ZIP_SUCCESSOR_DECLARATION_KEYS)
    || raw.declaration.researchReference !== true
    || raw.declaration.wechatText !== DOWNLOAD_ZIP_WECHAT_LINE
    || raw.declaration.preserveOriginalFormatReadme !== true
    || raw.declaration.attachmentsIncludeSource !== true) bad('共享十段线后继声明无效');
  if (!isObject(raw.geometry)
    || !hasExactKeys(raw.geometry, DOWNLOAD_ZIP_SUCCESSOR_GEOMETRY_KEYS)
    || raw.geometry.featureCount !== policy.geometry.featureCount
    || raw.geometry.vertexCount !== policy.geometry.vertexCount
    || raw.geometry.gpkgUnchanged !== policy.geometry.gpkgUnchanged) bad('共享十段线后继几何声明无效');
  if (!Array.isArray(raw.attachments) || raw.attachments.length !== 2) bad('共享十段线后继附件声明无效');
  const arcs = new Set();
  for (const item of raw.attachments) {
    if (!isObject(item) || !hasExactKeys(item, DOWNLOAD_ZIP_SUCCESSOR_ATTACHMENT_KEYS)) {
      bad('共享十段线后继附件声明无效');
    }
    if (typeof item.arcname !== 'string' || !item.arcname
      || item.arcname.includes('/') || item.arcname.includes('\\') || arcs.has(item.arcname)) {
      bad('共享十段线后继附件名无效');
    }
    if (!Number.isSafeInteger(item.bytes) || item.bytes <= 0
      || typeof item.sha256 !== 'string' || !SHA_RE.test(item.sha256)) {
      bad('共享十段线后继附件 pin 无效');
    }
    const pin = hasOwn(policy.attachmentPins, item.arcname)
      ? policy.attachmentPins[item.arcname] : null;
    if (!pin || item.bytes !== pin.bytes || item.sha256 !== pin.sha256) {
      bad('共享十段线后继附件 pin 无效');
    }
    arcs.add(item.arcname);
  }
  if (!arcs.has('CITATION.txt') || !arcs.has('README.txt')) bad('共享十段线后继附件集合无效');
  return raw;
}

function validateLayerEntry(code, year, raw, label) {
  const bad = (msg) => fail(503, 'corrupt', `${label}${msg || '图层条目无效'}`);
  if (!isObject(raw)) bad();
  if (Object.keys(raw).some((key) => !LAYER_ENTRY_KEYS.includes(key)
    && !(code === 'maritime' && key === 'downloadZipSuccessor'))) bad();
  if (!hasOwn(raw, 'objects') || !hasOwn(raw, 'sourceSha256') || !hasOwn(raw, 'materialVersion')) bad();
  if (!isObject(raw.objects)
    || Object.keys(raw.objects).length !== PUBLIC_FORMATS.length
    || !PUBLIC_FORMATS.every((fmt) => hasOwn(raw.objects, fmt))) {
    bad('图层对象无效');
  }
  if (typeof raw.sourceSha256 !== 'string' || !SHA_RE.test(raw.sourceSha256)) bad('图层来源校验无效');
  if (typeof raw.materialVersion !== 'string' || !LAYER_MATERIAL_VERSION_RE.test(raw.materialVersion)) bad('图层物料版本无效');
  const policy = code === 'maritime' ? maritimePolicyOf(raw.materialVersion) : null;
  if (code === 'maritime') {
    if (!policy) bad('共享十段线物料版本未注册');
    if (raw.shared !== true) bad('共享十段线必须标记 shared');
    if (raw.historicalUse !== false) bad('共享十段线不得作为逐年历史界');
    if (raw.temporal !== 'shared-modern-reference') bad('共享十段线时间语义无效');
  } else {
    if (raw.shared === true) bad('行政图层不得标记 shared');
    if (raw.historicalUse === true) bad('行政图层不得标记历史共享参考');
  }
  const objects = {};
  for (const fmt of PUBLIC_FORMATS) {
    objects[fmt] = validateLayerMeta(
      raw.objects[fmt], expectedLayerObjectKey(code, year, fmt, raw.materialVersion), label);
  }
  if (code === 'maritime') {
    if (raw.sourceSha256 !== policy.sourceSha256) bad('共享十段线来源 SHA 不受支持');
    for (const fmt of PUBLIC_FORMATS) {
      const pin = policy.objectPins[fmt];
      if (objects[fmt].bytes !== pin.bytes || objects[fmt].sha256 !== pin.sha256) {
        bad('共享十段线对象与已注册物料不一致');
      }
    }
  }
  const downloadZipSuccessor = code === 'maritime' && hasOwn(raw, 'downloadZipSuccessor')
    ? validateDownloadZipSuccessor(raw.downloadZipSuccessor, raw, objects, policy, label)
    : null;
  const optString = (name, re) => {
    if (!hasOwn(raw, name)) return null;
    const value = raw[name];
    if (typeof value !== 'string' || !re.test(value)) bad('图层元数据无效');
    return value;
  };
  const optBool = (name) => {
    if (!hasOwn(raw, name)) return null;
    if (typeof raw[name] !== 'boolean') bad('图层元数据无效');
    return raw[name];
  };
  const labelText = optString('label', SAFE_TEXT_RE);
  const geometryType = optString('geometryType', SAFE_TEXT_RE);
  const sourceVersion = optString('sourceVersion', SAFE_TEXT_RE);
  const temporal = optString('temporal', SAFE_TEXT_RE);
  const shared = optBool('shared');
  const historicalUse = optBool('historicalUse');
  return {
    objects,
    label: labelText,
    geometryType,
    sourceSha256: raw.sourceSha256,
    sourceVersion,
    materialVersion: raw.materialVersion,
    shared: shared === true,
    temporal,
    historicalUse,
    downloadZipSuccessor,
  };
}

function validateEntry(raw) {
  if (!isObject(raw)) fail(503, 'corrupt', '原生年度索引条目无效');
  const keys = hasOwn(raw, 'layers') ? ENTRY_KEYS_WITH_LAYERS : ENTRY_KEYS;
  if (!hasExactKeys(raw, keys)) fail(503, 'corrupt', '原生年度索引条目无效');
  const year = raw.year;
  if (!Number.isInteger(year) || year < FIRST_YEAR || year > LAST_YEAR) {
    fail(503, 'corrupt', '原生年度索引年份无效');
  }
  const gpkg = validateMeta(raw.gpkg, `downloads/T${year}.gpkg`, '原生年度索引');
  if (!isObject(raw.formats) || Object.keys(raw.formats).length !== FORMATS.length
    || !FORMATS.every((fmt) => hasOwn(raw.formats, fmt))) {
    fail(503, 'corrupt', '原生年度索引格式无效');
  }
  const formats = {};
  for (const fmt of FORMATS) {
    formats[fmt] = validateMeta(
      raw.formats[fmt], `annual-formats/${year}/${fmt}.zip`, '原生年度索引');
  }
  let layers = null;
  if (hasOwn(raw, 'layers')) {
    if (!isObject(raw.layers)) fail(503, 'corrupt', '原生年度索引图层无效');
    if (Object.keys(raw.layers).some((code) => !LAYER_CODES.includes(code))) {
      fail(503, 'corrupt', '原生年度索引图层无效');
    }
    layers = {};
    for (const code of LAYER_CODES) {
      if (!hasOwn(raw.layers, code)) continue;
      layers[code] = validateLayerEntry(code, year, raw.layers[code], '原生年度索引');
    }
  }
  return { year, gpkg, formats, layers };
}

function validateIndex(data) {
  // Research previews are local-only and cannot enter the production index.
  if (data?.previewOnly !== undefined || (Array.isArray(data?.years) && data.years.some((entry) =>
    entry?.previewOnly !== undefined || (entry?.layers && Object.values(entry.layers).some((layer) => layer?.previewOnly !== undefined))))) {
    fail(503, 'corrupt', '生产索引不接受研究预览标记');
  }
  if (!hasExactKeys(data, INDEX_KEYS)
    || data.schemaVersion !== SCHEMA_VERSION
    || data.version !== PACKAGE_VERSION
    || data.precision !== PRECISION
    || !Array.isArray(data.fields)
    || data.fields.length !== FIELDS.length
    || !data.fields.every((field, index) => field === FIELDS[index])
    || !Array.isArray(data.years)) {
    fail(503, 'corrupt', '原生年度索引无效');
  }
  const entries = data.years.map(validateEntry);
  if (entries.length === 0) {
    // A scoped release may contain only the verified first batch, but it must
    // still contain at least one validated year; no year is ever invented.
    fail(503, 'incomplete', '原生年度索引至少需要包含一个年度');
  }
  const byYear = new Map();
  let previousYear = FIRST_YEAR - 1;
  for (const entry of entries) {
    // Verified scoped releases may omit not-yet-released years. Ordering,
    // uniqueness and range stay strict so a corrupt index cannot silently
    // mislabel or duplicate a year.
    if (entry.year <= previousYear || byYear.has(entry.year)) {
      fail(503, 'corrupt', '原生年度索引年份重复或未排序');
    }
    previousYear = entry.year;
    byYear.set(entry.year, entry);
  }
  let maritimeRef = null;
  for (const entry of entries) {
    if (!entry.layers || !entry.layers.maritime) continue;
    const layer = entry.layers.maritime;
    const ref = JSON.stringify([layer.materialVersion, layer.sourceSha256, layer.objects,
      layer.downloadZipSuccessor ?? null]);
    if (maritimeRef === null) maritimeRef = ref;
    else if (maritimeRef !== ref) fail(503, 'corrupt', '原生年度索引共享十段线对象不一致');
  }
  const availableYears = entries.map((entry) => entry.year);
  const complete = availableYears.length === YEAR_COUNT
    && availableYears[0] === FIRST_YEAR
    && availableYears[availableYears.length - 1] === LAST_YEAR;
  return {
    version: data.version,
    precision: data.precision,
    byYear,
    availableYears,
    complete,
  };
}

// Verified-index memo. A pinned index is content-addressed by its raw-byte
// SHA-256: once the R2 bytes have been read and re-verified against the exact
// configured pin, the parsed/validated structure for that (pin, indexKey) is
// immutable and can be reused without repeating JSON.parse/validateIndex.
// Every request still reads the index object from R2 and re-verifies the pin
// first; no-pin legacy reads stay uncached because no pin binds the parsed
// document to the object bytes. Keeping one entry keeps memory bounded and
// means switching pin or key can never serve a stale generation.
let lastVerifiedIndex = null;

function freezeVerifiedIndex(value) {
  if (value instanceof Map) {
    for (const entry of value.values()) freezeVerifiedIndex(entry);
    return value;
  }
  if (value && typeof value === 'object' && !Object.isFrozen(value)) {
    for (const child of Object.values(value)) freezeVerifiedIndex(child);
    Object.freeze(value);
  }
  return value;
}

// The index is the only small JSON document; reading it with arrayBuffer() is
// bounded by maxIndexBytes and checked against the R2 object size first.
async function loadIndex(env) {
  const { bucket, pin, indexKey } = storageOf(env);
  const key = indexKey;
  const object = await getObject(bucket, key);
  if (object === null || object === undefined) {
    // With an explicit dedicated-binding pin, a missing selected index object
    // is a broken configured release, never an unbuilt/absent year. Legacy
    // DATA-only deployments without a pin keep the historical 404 not_built.
    if (pin !== null) fail(503, 'index_missing', '原生年度索引对象缺失');
    fail(404, 'not_built', '原生年度数据尚未构建');
  }
  if (Number.isSafeInteger(object.size) && object.size > NATIVE_ANNUAL_LIMITS.maxIndexBytes) {
    await cancelObjectBody(object);
    fail(413, 'too_large', '原生年度索引体积过大');
  }
  let bytes;
  try {
    if (typeof object.arrayBuffer !== 'function') throw new Error('unreadable');
    const buffer = await object.arrayBuffer();
    bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  } catch {
    await cancelObjectBody(object);
    fail(503, 'unavailable', '原生年度索引暂不可用');
  }
  if (bytes.byteLength > NATIVE_ANNUAL_LIMITS.maxIndexBytes) {
    fail(413, 'too_large', '原生年度索引体积过大');
  }
  if (Number.isSafeInteger(object.size) && object.size >= 0 && object.size !== bytes.byteLength) {
    fail(503, 'corrupt', '原生年度索引体积不一致');
  }
  if (pin !== null) {
    const actualPin = await sha256Hex(bytes);
    if (actualPin !== pin) fail(503, 'index_pin_mismatch', '原生年度索引校验不匹配');
    if (lastVerifiedIndex !== null
      && lastVerifiedIndex.pin === pin
      && lastVerifiedIndex.indexKey === indexKey) {
      return lastVerifiedIndex.index;
    }
  }
  const index = validateIndex(decodeJson(bytes, '原生年度索引'));
  if (pin === null) return index;
  lastVerifiedIndex = { pin, indexKey, index: freezeVerifiedIndex(index) };
  return lastVerifiedIndex.index;
}

// Re-check the whitelist immediately before any object read. Index keys are
// relative to the publish root; the R2 object key adds the native-annual/
// prefix. This keeps the read boundary explicit and never derives keys from
// user input.
function objectKey(meta) {
  if (typeof meta.key !== 'string' || meta.key.length > 256
    || !SAFE_KEY_RE.test(meta.key)
    || meta.key.split('/').some((part) => part === '' || part === '.' || part === '..')) {
    fail(503, 'corrupt', '原生年度对象键无效');
  }
  return `${PREFIX}${meta.key}`;
}

function fileMeta(entry, format) {
  if (format === 'gpkg') return entry.gpkg;
  return entry.formats[format];
}

// Public API link only; internal object keys/paths are never exposed to clients.
function safeLayerDownloadUrl(year, format, layer) {
  return `/api/download?year=${year}&format=${format}&layer=${layer}`;
}

function layerMeta(entry, layer, format) {
  if (!entry.layers || !hasOwn(entry.layers, layer)) return null;
  return entry.layers[layer].objects[format];
}

function layerDownloadInfo(entry, layer) {
  const layerEntry = entry.layers[layer];
  return {
    sourceSha256: layerEntry.sourceSha256,
    materialVersion: layerEntry.materialVersion,
  };
}

// Normalised public mapping: internal index objects {key,bytes,sha256} ->
// per-layer formats {size,sha256,url} plus safe API links; internal keys and
// paths are never emitted to clients.
function layerFilesPayload(entry, year, version) {
  if (!entry.layers) return undefined;
  const layers = {};
  for (const code of LAYER_CODES) {
    const layer = entry.layers[code];
    if (!layer) continue;
    const formats = {};
    for (const fmt of PUBLIC_FORMATS) {
      formats[fmt] = {
        size: layer.objects[fmt].bytes,
        sha256: layer.objects[fmt].sha256,
        url: safeLayerDownloadUrl(year, fmt, code),
      };
    }
    const payload = {
      bytes: layer.objects.gpkg.bytes,
      sha256: layer.objects.gpkg.sha256,
      version,
      precision: PRECISION,
      url: safeLayerDownloadUrl(year, 'gpkg', code),
      formats,
    };
    if (layer.label !== null) payload.label = layer.label;
    if (layer.geometryType !== null) payload.geometryType = layer.geometryType;
    payload.sourceSha256 = layer.sourceSha256;
    if (layer.sourceVersion !== null) payload.sourceVersion = layer.sourceVersion;
    payload.materialVersion = layer.materialVersion;
    if (layer.shared) payload.shared = true;
    if (layer.temporal !== null) payload.temporal = layer.temporal;
    if (layer.historicalUse !== null) payload.historicalUse = layer.historicalUse;
    layers[code] = payload;
  }
  return layers;
}

function downloadHeaders(format, year, version, contentLength, layer = null, layerInfo = null, etagSha256 = null) {
  const isGpkg = format === 'gpkg';
  const label = format.toUpperCase();
  const layerPart = layer ? `_${layer}` : '';
  const headers = {
    'Content-Type': isGpkg ? 'application/geopackage+sqlite3' : 'application/zip',
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Accept-Ranges': 'bytes',
    ...(etagSha256 ? { ETag: `"${etagSha256}"` } : {}),
    'Content-Disposition': isGpkg
      ? `attachment; filename="CTAmap_${year}${layerPart}_${version}.gpkg"`
      : `attachment; filename="CTAmap_${year}${layerPart}_${label}.zip"`,
    'X-CTAmap-Version': version,
    'X-CTAmap-Year': String(year),
    'X-CTAmap-Precision': PRECISION,
    'Content-Length': String(contentLength),
  };
  if (layer) {
    headers['X-CTAmap-Layer'] = layer;
    headers['X-CTAmap-Format'] = format;
    headers['X-CTAmap-Source-SHA256'] = layerInfo?.sourceSha256 || '';
    headers['X-CTAmap-Material-Version'] = layerInfo?.materialVersion || version;
  }
  return headers;
}

// Parse a single-range bytes header against the validated index size. Returns
// null when no Range was supplied, or { start, end } for a satisfiable range.
// Unsatisfiable or malformed ranges throw a 416 carrying bytes */<size>.
function parseRange(header, size) {
  if (header === null || header === undefined) return null;
  const raw = String(header).trim();
  const unsatisfiable = () => fail(416, 'range_not_satisfiable',
    'Range 超出文件范围', { 'Content-Range': `bytes */${size}` });
  // A single range only. Multi-range requests are not supported: rejecting
  // them is safer than silently serving just one part of a combined request.
  if (raw.includes(',')) unsatisfiable();
  const match = /^bytes=([0-9]*)-([0-9]*)$/.exec(raw);
  if (!match) unsatisfiable();
  const first = match[1];
  const last = match[2];
  let start;
  let end;
  if (first === '' && last === '') unsatisfiable();
  if (first === '') {
    const suffix = Number(last);
    if (!Number.isSafeInteger(suffix) || suffix <= 0) unsatisfiable();
    start = Math.max(0, size - suffix);
    end = size - 1;
  } else {
    start = Number(first);
    if (!Number.isSafeInteger(start) || start < 0 || start >= size) unsatisfiable();
    end = last === '' ? size - 1 : Number(last);
    if (!Number.isSafeInteger(end) || end < start) unsatisfiable();
    if (end >= size) end = size - 1;
  }
  return { start, end };
}

// R2 reports size as the full object size for both ranged and full reads.
// Verify it against the validated index before trusting the stream.
function sizeMatches(object, expectedSize) {
  return Number.isSafeInteger(object.size) && object.size === expectedSize;
}

// R2's range property describes the bytes in the returned body for a ranged
// get. For a full get it may be absent or describe the whole object.
function rangeMetaMatches(object, requested) {
  const meta = object.range;
  if (requested) {
    if (meta === undefined || meta === null) {
      // A range that covers the whole object may be represented without range
      // metadata; a partial range must carry matching metadata.
      return requested.offset === 0 && requested.length === object.size;
    }
    return isObject(meta)
      && meta.offset === requested.offset
      && meta.length === requested.length;
  }
  if (meta === undefined || meta === null) return true;
  return isObject(meta) && meta.offset === 0 && meta.length === object.size;
}

function bodyIsStream(body) {
  return Boolean(body) && typeof body.getReader === 'function';
}

async function handleFilesRequest(env, method, params) {
  if (method !== 'GET' && method !== 'HEAD') {
    fail(405, 'method_not_allowed', '仅支持 GET 请求', { Allow: 'GET, HEAD' });
  }
  // Optional single-year view: /api/files?year=YYYY returns the same envelope
  // restricted to that year, so a client that has selected one year does not
  // wait on the rest. An absent year keeps the legacy full 78-year list
  // untouched; a bad year reuses the download route's 400 wording and code,
  // keeping normal / erroneous / legacy requests in one consistent state.
  const rawYear = oneQueryValue(params ?? new URLSearchParams(), 'year', false);
  const year = rawYear === null ? null : normalizeYear(rawYear);
  const index = await loadIndex(env);
  const files = [...index.byYear.values()]
    .filter((entry) => year === null || entry.year === year)
    .sort((a, b) => a.year - b.year)
    .map((entry) => {
      const item = {
        year: entry.year,
        bytes: entry.gpkg.bytes,
        version: index.version,
        url: `/api/download?year=${entry.year}`,
        formats: Object.fromEntries(FORMATS.map((fmt) => [fmt, { size: entry.formats[fmt].bytes }])),
      };
      // Legacy body stays byte-identical when the index has no layer entries.
      const layers = layerFilesPayload(entry, entry.year, index.version);
      if (layers) item.layers = layers;
      return item;
    });
  const extra = {
    'X-CTAmap-Precision': PRECISION,
    'X-CTAmap-Version': index.version,
  };
  const body = { files, precision: PRECISION };
  // Partial verified-year releases expose their exact scope without changing
  // the full 78-year legacy response shape.
  if (!index.complete) {
    extra['X-CTAmap-Release-Scope'] = 'partial';
    extra['X-CTAmap-Available-Years'] = index.availableYears.join(',');
    body.scope = {
      kind: 'verified-years',
      complete: false,
      availableYears: index.availableYears,
      yearCount: index.availableYears.length,
    };
  }
  if (method === 'HEAD') {
    return new Response(null, { status: 200, headers: { ...JSON_HEADERS, ...extra } });
  }
  return jsonResponse(body, 200, extra);
}

async function handleHeadDownload(request, env, key, meta, format, year, version, range, layer = null, layerInfo = null) {
  const bucket = bucketOf(env);
  const size = meta.bytes;
  const object = await headObject(bucket, key);
  if (object === null || object === undefined) {
    fail(404, 'not_found', layer
      ? `未找到 ${year} 年的 ${layer} 图层数据`
      : `未找到 ${year} 年的原生年度数据`);
  }
  // HEAD only touches metadata; never read or stream the body.
  if (!sizeMatches(object, size)) {
    await cancelObjectBody(object);
    fail(503, 'corrupt', '原生年度文件体积与索引不一致');
  }
  await cancelObjectBody(object);
  const length = range ? (range.end - range.start + 1) : size;
  const headers = downloadHeaders(format, year, version, length, layer, layerInfo, meta.sha256);
  if (range) headers['Content-Range'] = `bytes ${range.start}-${range.end}/${size}`;
  return new Response(null, { status: range ? 206 : 200, headers });
}

async function handleGetDownload(request, env, key, meta, format, year, version, range, layer = null, layerInfo = null) {
  const bucket = bucketOf(env);
  const size = meta.bytes;
  const requested = range
    ? { offset: range.start, length: range.end - range.start + 1 }
    : null;
  const getOptions = requested ? { range: requested } : undefined;
  const object = await getObject(bucket, key, getOptions);
  if (object === null || object === undefined) {
    fail(404, 'not_found', layer
      ? `未找到 ${year} 年的 ${layer} 图层数据`
      : `未找到 ${year} 年的原生年度数据`);
  }
  if (!sizeMatches(object, size)) {
    await cancelObjectBody(object);
    fail(503, 'corrupt', '原生年度文件体积与索引不一致');
  }
  if (!rangeMetaMatches(object, requested)) {
    await cancelObjectBody(object);
    fail(503, 'corrupt', '原生年度文件区间元数据不一致');
  }
  const body = object.body;
  if (!bodyIsStream(body)) {
    await cancelObjectBody(object);
    fail(503, 'unavailable', '原生年度文件暂不可读');
  }
  const length = requested ? requested.length : size;
  const headers = downloadHeaders(format, year, version, length, layer, layerInfo, meta.sha256);
  if (range) headers['Content-Range'] = `bytes ${range.start}-${range.end}/${size}`;
  try {
    return new Response(body, { status: range ? 206 : 200, headers });
  } catch {
    await cancelObjectBody(object);
    fail(503, 'unavailable', '原生年度文件暂不可读');
  }
}

async function handleDownloadRequest(request, env, params, method) {
  const year = normalizeYear(oneQueryValue(params, 'year', true));
  const rawFormat = oneQueryValue(params, 'format', false);
  if (rawFormat !== null && !PUBLIC_FORMATS.includes(rawFormat)) {
    fail(400, 'invalid_request', 'format 必须是 gpkg、shp、kml 或 geojson');
  }
  const format = rawFormat ?? 'gpkg';
  const rawLayer = oneQueryValue(params, 'layer', false);
  let layer = null;
  if (rawLayer !== null) {
    if (!LAYER_CODES.includes(rawLayer)) {
      fail(400, 'invalid_request', LAYER_MESSAGE);
    }
    layer = rawLayer;
  }
  const index = await loadIndex(env);
  const entry = index.byYear.get(year);
  if (!entry) {
    const extra = index.complete ? null : {
      'X-CTAmap-Release-Scope': 'partial',
      'X-CTAmap-Available-Years': index.availableYears.join(','),
    };
    fail(404, 'not_found', `未找到 ${year} 年的原生年度数据`, extra);
  }
  // No layer keeps the legacy whole-year package; an explicit layer never
  // falls back to the whole-year package when that layer entry is missing.
  const meta = layer === null ? fileMeta(entry, format) : layerMeta(entry, layer, format);
  if (meta === null) fail(404, 'not_found', `未找到 ${year} 年的 ${layer} 图层数据`);
  const key = objectKey(meta);
  const layerInfo = layer === null ? null : layerDownloadInfo(entry, layer);
  // Resolve the range against the validated index size before reading R2, so
  // the range can be pushed down to the storage layer. A strong ETag from the
  // indexed SHA-256 makes resume safe across version changes: If-Range only
  // keeps the range when it names the current object, otherwise the full
  // object is returned as required by RFC 9110 section 13.1.5. Check the
  // validator before parsing Range so a stale out-of-range offset falls back
  // to a full 200 instead of failing with 416.
  const rangeHeader = request?.headers?.get?.('range') ?? null;
  const ifRange = request?.headers?.get?.('if-range');
  const ifRangeStale = rangeHeader !== null && ifRange !== null && ifRange !== undefined
    && String(ifRange).trim() !== `"${meta.sha256}"`;
  const range = ifRangeStale ? null : parseRange(rangeHeader, meta.bytes);
  if (method === 'HEAD') {
    return await handleHeadDownload(request, env, key, meta, format, year, index.version, range, layer, layerInfo);
  }
  return await handleGetDownload(request, env, key, meta, format, year, index.version, range, layer, layerInfo);
}

export async function handleNativeAnnual(request, env) {
  try {
    if (!request || typeof request.url !== 'string') fail(400, 'invalid_request', '请求无效');
    let url;
    try {
      url = new URL(request.url);
    } catch {
      fail(400, 'invalid_request', '请求无效');
    }
    const route = url.pathname.replace(/\/+$/, '') || '/';
    if (route !== '/api/files' && route !== '/api/download') {
      fail(404, 'not_found', '接口不存在');
    }
    const method = String(request.method || 'GET').toUpperCase();
    if (route === '/api/files') return await handleFilesRequest(env, method, url.searchParams);
    if (method !== 'GET' && method !== 'HEAD') {
      fail(405, 'method_not_allowed', '仅支持 GET、HEAD 请求', { Allow: 'GET, HEAD' });
    }
    return await handleDownloadRequest(request, env, url.searchParams, method);
  } catch (error) {
    if (error instanceof NativeAnnualError) {
      const extra = { ...(error.extra || {}) };
      if (error.status === 405) extra.Allow = extra.Allow || 'GET, HEAD';
      return jsonResponse({
        error: sanitizePublicMessage(error.message, '原生年度数据服务暂不可用'), code: error.code, precision: PRECISION,
      }, error.status, extra);
    }
    return jsonResponse({
      error: '原生年度数据服务暂不可用', code: 'unavailable', precision: PRECISION,
    }, 503);
  }
}

export default { handleNativeAnnual };
