// Private clues API. Mount from the worker/517 adapter and call only for
// /api/clues* paths. Metadata lives in D1 (env.DB); attachments live in the
// separate private R2 binding env.CLUE_FILES, never in the public DATA bucket.
// Authentication reuses cloud/session.mjs. Review only changes clue status;
// it never edits the map or published/base layers.
import { authenticate } from './session.mjs';
import { independentReviewer } from './review-identity.mjs';

const enc = new TextEncoder();
const MAX_FILE_BYTES = 16 * 1024 * 1024;
// Room for the 16 MiB attachment plus bounded text fields and multipart framing.
const MAX_REQUEST_BYTES = 17 * 1024 * 1024;
const MAX_DESCRIPTION = 20000;
const MAX_SOURCE = 4000;
const MAX_NAME = 600;
const MAX_PROVINCE = 300;
const MAX_FEATURE_ID = 300;
const MAX_REASON = 1000;
const CREATE_LIMIT_PER_HOUR = 20;
const REVIEW_LIMIT_PER_HOUR = 60;
const REVIEW_ROLES = new Set(['reviewer', 'admin']);
const LEVELS = new Set(['province', 'prefecture', 'county']);
const FORM_FIELDS = new Set(['description', 'source', 'year', 'level', 'province', 'featureId', 'name']);
const GEOJSON_TYPES = new Set([
  'FeatureCollection', 'Feature', 'Point', 'MultiPoint', 'LineString',
  'MultiLineString', 'Polygon', 'MultiPolygon', 'GeometryCollection',
]);
const SINGLE_LINE_CTRL = /[\x00-\x1f\x7f]/;
const MULTILINE_CTRL = /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/;

class HttpError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

const fail = (status, message) => { throw new HttpError(status, message); };
const json = (data, status = 200, headers = {}) => Response.json(data, {
  status,
  headers: { 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', ...headers },
});

// ---- Request / field validation -------------------------------------------

async function readBytes(request, max) {
  const length = request.headers.get('Content-Length');
  if (length !== null && (!/^\d+$/.test(length) || Number(length) > max)) {
    fail(413, '请求体过大或长度无效');
  }
  if (!request.body) fail(400, '请求体不能为空');
  const reader = request.body.getReader();
  let size = 0;
  const chunks = [];
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    const chunk = value instanceof Uint8Array ? value : new Uint8Array(value);
    size += chunk.byteLength;
    if (size > max) {
      try { await reader.cancel(); } catch { /* ignore */ }
      fail(413, '请求体过大');
    }
    chunks.push(chunk);
  }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return bytes;
}

function configuredSourceOrigin(env) {
  // Validate PUBLIC_ORIGIN as before, then prefer the configured auth/canonical
  // origin (AUTH_ORIGIN) when present. This matches cloud/accounts.mjs authOrigin
  // precedence: production uses PUBLIC_ORIGIN=www with canonical AUTH_ORIGIN=apex.
  // Exactly one trusted origin is accepted; www and apex are never both opened.
  let publicUrl;
  try { publicUrl = new URL(env.PUBLIC_ORIGIN); } catch { fail(503, '服务来源未配置'); }
  if (publicUrl.protocol !== 'https:' || publicUrl.origin !== env.PUBLIC_ORIGIN
    || publicUrl.username || publicUrl.password
    || (publicUrl.pathname !== '/' && publicUrl.pathname !== '')
    || publicUrl.search || publicUrl.hash) {
    fail(503, '服务来源配置无效');
  }
  const authRaw = env.AUTH_ORIGIN === undefined || env.AUTH_ORIGIN === null
    ? '' : String(env.AUTH_ORIGIN).trim();
  if (!authRaw) return publicUrl.origin;
  let authUrl;
  try { authUrl = new URL(authRaw); } catch { fail(503, '登录来源配置无效'); }
  if (authUrl.protocol !== 'https:' || authUrl.origin !== authRaw
    || authUrl.username || authUrl.password
    || (authUrl.pathname !== '/' && authUrl.pathname !== '')
    || authUrl.search || authUrl.hash) {
    fail(503, '登录来源配置无效');
  }
  return authUrl.origin;
}

function sourceCheck(request, env) {
  const configuredOrigin = configuredSourceOrigin(env);
  if (new URL(request.url).origin !== configuredOrigin) fail(403, '请求来源无效');
  const origin = request.headers.get('Origin');
  if (origin !== configuredOrigin) fail(403, '请求来源无效');
  const referer = request.headers.get('Referer');
  if (referer) {
    try {
      if (new URL(referer).origin !== configuredOrigin) fail(403, '请求来源无效');
    } catch {
      fail(403, '请求来源无效');
    }
  }
  if (['cross-site', 'same-site'].includes((request.headers.get('Sec-Fetch-Site') || '').toLowerCase())) {
    fail(403, '请求来源无效');
  }
}

async function parseMultipart(request) {
  const contentType = request.headers.get('Content-Type') || '';
  if (contentType.split(';')[0].trim().toLowerCase() !== 'multipart/form-data') {
    fail(415, '仅接受 multipart/form-data');
  }
  if (!/boundary\s*=/i.test(contentType)) fail(400, '表单数据无效');
  const bytes = await readBytes(request, MAX_REQUEST_BYTES);
  let form;
  try {
    form = await new Request('https://clue.invalid/', {
      method: 'POST',
      headers: { 'Content-Type': contentType },
      body: bytes,
    }).formData();
  } catch {
    fail(400, '表单数据无效');
  }
  const fields = Object.create(null);
  let file = null;
  for (const [name, value] of form.entries()) {
    if (typeof value === 'string') {
      if (!FORM_FIELDS.has(name)) fail(400, '表单包含不支持的字段');
      if (Object.hasOwn(fields, name)) fail(400, '表单包含重复字段');
      fields[name] = value;
    } else {
      if (name !== 'file') fail(400, '表单包含不支持的字段');
      if (file) fail(400, '仅支持一个附件');
      file = value;
    }
  }
  return { fields, file, contentType };
}

function cleanText(raw, { max, label, required = false, multiline = false }) {
  if (raw === undefined) {
    if (required) fail(400, `${label}不能为空`);
    return null;
  }
  if (typeof raw !== 'string') fail(400, `${label}无效`);
  if (raw.length > max * 4) fail(400, `${label}内容无效`);
  const value = raw.trim();
  if (!value) {
    if (required) fail(400, `${label}不能为空`);
    return null;
  }
  if (value.length > max || (multiline ? MULTILINE_CTRL : SINGLE_LINE_CTRL).test(value)) {
    fail(400, `${label}内容无效`);
  }
  return value;
}

function parseYear(raw) {
  if (raw === undefined) return null;
  if (typeof raw !== 'string') fail(400, 'year 无效');
  const value = raw.trim();
  if (!value) return null;
  if (!/^[0-9]{4}$/.test(value) || Number(value) < 1949 || Number(value) > 2026) {
    fail(400, 'year 必须是 1949 至 2026 的四位年份');
  }
  return Number(value);
}

function parseLevel(raw) {
  if (raw === undefined) return null;
  if (typeof raw !== 'string') fail(400, 'level 无效');
  const value = raw.trim();
  if (!value) return null;
  if (!LEVELS.has(value)) fail(400, 'level 必须是 province、prefecture 或 county');
  return value;
}

function normalizeFilename(raw) {
  if (typeof raw !== 'string') fail(400, '附件名称无效');
  if (!raw || SINGLE_LINE_CTRL.test(raw) || /[\\/]/.test(raw)) fail(400, '附件名称无效');
  const base = raw.trim();
  if (!base || base === '.' || base === '..' || base.length > 255 || enc.encode(base).length > 255) {
    fail(400, '附件名称无效');
  }
  return typeof base.toWellFormed === 'function' ? base.toWellFormed() : base;
}

function startsWith(bytes, signature) {
  if (bytes.length < signature.length) return false;
  for (let i = 0; i < signature.length; i += 1) {
    if (bytes[i] !== signature[i]) return false;
  }
  return true;
}

function isZip(bytes) {
  return bytes.length >= 4 && bytes[0] === 0x50 && bytes[1] === 0x4b
    && ((bytes[2] === 0x03 && bytes[3] === 0x04)
      || (bytes[2] === 0x05 && bytes[3] === 0x06)
      || (bytes[2] === 0x07 && bytes[3] === 0x08));
}

function isRar(bytes) {
  if (bytes.length >= 8 && startsWith(bytes, [0x52, 0x61, 0x72, 0x21, 0x1a, 0x07, 0x01, 0x00])) return true;
  return bytes.length >= 7 && startsWith(bytes, [0x52, 0x61, 0x72, 0x21, 0x1a, 0x07, 0x00]);
}

function isGeoJson(bytes) {
  let text;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch {
    return false;
  }
  if (text.charCodeAt(0) === 0xfeff) text = text.slice(1);
  let value;
  try {
    value = JSON.parse(text);
  } catch {
    return false;
  }
  if (!value || typeof value !== 'object' || Array.isArray(value) || !GEOJSON_TYPES.has(value.type)) return false;
  if (value.type === 'FeatureCollection') return Array.isArray(value.features);
  if (value.type === 'Feature') {
    return value.geometry === null
      || (!!value.geometry && typeof value.geometry === 'object' && GEOJSON_TYPES.has(value.geometry.type));
  }
  if (value.type === 'GeometryCollection') return Array.isArray(value.geometries);
  return Array.isArray(value.coordinates);
}

// Private attachment format recognition only: extension plus magic-byte prefix.
// Accepted bytes are stored and served verbatim; nothing is extracted or parsed
// as an archive, and this is not archive integrity or content-safety proof.
const FILE_KINDS = new Map([
  ['.zip', { mime: 'application/zip', check: isZip }],
  ['.7z', { mime: 'application/x-7z-compressed', check: (b) => startsWith(b, [0x37, 0x7a, 0xbc, 0xaf, 0x27, 0x1c]) }],
  ['.rar', { mime: 'application/vnd.rar', check: isRar }],
  ['.geojson', { mime: 'application/geo+json', check: isGeoJson }],
  ['.json', { mime: 'application/geo+json', check: isGeoJson }],
  ['.gpkg', { mime: 'application/geopackage+sqlite3', check: (b) => startsWith(b, enc.encode('SQLite format 3\0')) }],
  ['.pdf', { mime: 'application/pdf', check: (b) => startsWith(b, enc.encode('%PDF-')) }],
  ['.png', { mime: 'image/png', check: (b) => startsWith(b, [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]) }],
  ['.jpg', { mime: 'image/jpeg', check: (b) => startsWith(b, [0xff, 0xd8, 0xff]) }],
  ['.jpeg', { mime: 'image/jpeg', check: (b) => startsWith(b, [0xff, 0xd8, 0xff]) }],
]);

function extensionOf(name) {
  const dot = name.lastIndexOf('.');
  return dot > 0 ? name.slice(dot).toLowerCase() : '';
}

function validateFile(name, bytes) {
  const spec = FILE_KINDS.get(extensionOf(name));
  if (!spec) fail(415, '附件格式不受支持');
  let ok = false;
  try { ok = spec.check(bytes); } catch { ok = false; }
  if (!ok) fail(415, '附件格式无效');
  return spec.mime;
}

function mimeForName(name) {
  const spec = FILE_KINDS.get(extensionOf(typeof name === 'string' ? name : ''));
  return spec ? spec.mime : 'application/octet-stream';
}

function contentDisposition(name) {
  const safe = typeof name === 'string' && name ? name : 'attachment';
  const ascii = safe.replace(/[\x00-\x1f\x7f"\\]/g, '_').replace(/[^\x20-\x7e]/g, '_').slice(0, 150) || 'attachment';
  let encoded;
  try {
    encoded = encodeURIComponent(typeof safe.toWellFormed === 'function' ? safe.toWellFormed() : safe);
  } catch {
    encoded = encodeURIComponent(ascii);
  }
  return `attachment; filename="${ascii}"; filename*=UTF-8''${encoded}`;
}

async function jsonBody(request, max) {
  const media = (request.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase();
  if (media !== 'application/json') fail(415, '仅接受 application/json');
  const bytes = await readBytes(request, max);
  let text;
  let data;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
    data = JSON.parse(text);
  } catch {
    fail(400, '请求体不是有效的 JSON');
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) fail(400, '请求体必须为 JSON 对象');
  // Reject duplicate top-level keys, including escaped spellings.
  let i = 0;
  const ws = () => { while (i < text.length && /\s/.test(text[i])) i += 1; };
  const string = () => {
    const start = i;
    i += 1;
    while (i < text.length) {
      if (text[i] === '\\') { i += 2; continue; }
      if (text[i] === '"') { i += 1; break; }
      i += 1;
    }
    return JSON.parse(text.slice(start, i));
  };
  const skip = () => {
    ws();
    if (text[i] === '"') { string(); return; }
    if (text[i] === '{' || text[i] === '[') {
      const open = text[i];
      const close = open === '{' ? '}' : ']';
      i += 1;
      while (i < text.length) {
        ws();
        if (text[i] === close) { i += 1; return; }
        if (text[i] === ',' || text[i] === ':') { i += 1; continue; }
        skip();
      }
      return;
    }
    while (i < text.length && !/[\s,}\]]/.test(text[i])) i += 1;
  };
  const keys = new Set();
  ws();
  if (text[i] !== '{') fail(400, '请求体必须为 JSON 对象');
  i += 1;
  while (i < text.length) {
    ws();
    if (text[i] === '}') break;
    if (text[i] !== '"') fail(400, '请求体不是有效的 JSON');
    const key = string();
    if (keys.has(key)) fail(400, '请求体包含重复字段');
    keys.add(key);
    ws();
    if (text[i] !== ':') fail(400, '请求体不是有效的 JSON');
    i += 1;
    skip();
    ws();
    if (text[i] === ',') { i += 1; continue; }
    break;
  }
  return data;
}

// ---- Database helpers -----------------------------------------------------

async function rateLimit(db, subject, max) {
  const window = Math.floor(Date.now() / 3600000);
  const row = await db.prepare(`INSERT INTO clue_rate_limits(subject,window,count) VALUES(?,?,1)
    ON CONFLICT(subject,window) DO UPDATE SET count=count+1 WHERE count<?
    RETURNING count`).bind(subject, window, max).first();
  if (!row) fail(429, '操作过于频繁，请稍后再试');
}

function clueView(row) {
  return {
    id: row.id,
    description: row.description,
    source: row.source ?? null,
    year: row.year ?? null,
    level: row.level ?? null,
    province: row.province ?? null,
    featureId: row.feature_id ?? null,
    name: row.name ?? null,
    createdAt: row.created_at,
    status: row.status,
    file: row.file_key && row.file_name
      ? { name: row.file_name, size: row.file_size }
      : null,
    reviewReason: row.review_reason ?? null,
  };
}

async function listClues(db, owner) {
  const rows = owner === null
    ? await db.prepare(`SELECT id,description,source,year,level,province,feature_id,name,created_at,
        status,review_reason,file_key,file_name,file_size FROM web_clues ORDER BY id DESC LIMIT 1000`).bind().all()
    : await db.prepare(`SELECT id,description,source,year,level,province,feature_id,name,created_at,
        status,review_reason,file_key,file_name,file_size FROM web_clues
        WHERE owner=? ORDER BY id DESC LIMIT 1000`).bind(owner).all();
  return json({ items: (rows.results || []).map(clueView) });
}

// ---- Handlers -------------------------------------------------------------

async function createClue(request, env, account) {
  sourceCheck(request, env);
  const { fields, file } = await parseMultipart(request);

  const description = cleanText(fields.description, {
    max: MAX_DESCRIPTION, label: 'description', required: true, multiline: true,
  });
  const source = cleanText(fields.source, { max: MAX_SOURCE, label: 'source' });
  const name = cleanText(fields.name, { max: MAX_NAME, label: 'name' });
  const province = cleanText(fields.province, { max: MAX_PROVINCE, label: 'province' });
  const featureId = cleanText(fields.featureId, { max: MAX_FEATURE_ID, label: 'featureId' });
  const year = parseYear(fields.year);
  const level = parseLevel(fields.level);

  let attachment = null;
  if (file) {
    const rawName = typeof file.name === 'string' ? file.name : '';
    const declaredSize = Number.isFinite(file.size) ? file.size : NaN;
    // Some browsers submit an empty file input as filename="" with zero bytes.
    if (!(rawName === '' && declaredSize === 0)) {
      if (!rawName) fail(400, '附件名称无效');
      const fileName = normalizeFilename(rawName);
      if (!Number.isFinite(declaredSize) || declaredSize <= 0) fail(400, '附件不能为空');
      if (declaredSize > MAX_FILE_BYTES) fail(413, '附件过大，最大 16 MiB');
      let buffer;
      try { buffer = await file.arrayBuffer(); } catch { fail(400, '附件读取失败'); }
      const bytes = new Uint8Array(buffer);
      if (bytes.length === 0) fail(400, '附件不能为空');
      if (bytes.length > MAX_FILE_BYTES) fail(413, '附件过大，最大 16 MiB');
      const mime = validateFile(fileName, bytes);
      attachment = { fileName, bytes, size: bytes.length, mime };
    }
  }

  await rateLimit(env.DB, `clue:create:${account.id}`, CREATE_LIMIT_PER_HOUR);

  let fileKey = null;
  let bucket = null;
  if (attachment) {
    bucket = env?.CLUE_FILES;
    if (!bucket || typeof bucket.put !== 'function' || typeof bucket.get !== 'function') {
      fail(503, '附件存储暂不可用');
    }
    fileKey = `clues/${crypto.randomUUID()}`;
    try {
      await bucket.put(fileKey, attachment.bytes, {
        httpMetadata: { contentType: attachment.mime },
      });
    } catch {
      fail(503, '附件存储暂不可用');
    }
  }

  try {
    const createdAt = new Date().toISOString();
    const row = await env.DB.prepare(`INSERT INTO web_clues(
        owner,description,source,year,level,province,feature_id,name,status,created_at,
        file_key,file_name,file_size,file_type
      ) VALUES(?,?,?,?,?,?,?,?,'pending',?,?,?,?,?) RETURNING id`)
      .bind(
        account.id, description, source, year, level, province, featureId, name, createdAt,
        fileKey, attachment ? attachment.fileName : null,
        attachment ? attachment.size : null, attachment ? attachment.mime : null,
      )
      .first();
    if (!row || !Number.isSafeInteger(Number(row.id))) throw new Error('insert failed');
    return json({ id: row.id }, 201);
  } catch (error) {
    if (fileKey && bucket) {
      let cleanup = 'delete_unavailable';
      if (typeof bucket.delete === 'function') {
        try {
          await bucket.delete(fileKey);
          cleanup = 'deleted';
        } catch {
          cleanup = 'delete_failed';
        }
      }
      if (cleanup !== 'deleted') {
        // Traceable failure boundary: the private object may still exist because
        // D1 insert and private-bucket cleanup both failed. Do not report this as
        // a guaranteed rollback; emit a structured server-side orphan event with
        // the private key so an operator can reconcile it, and return an explicit
        // cleanup-incomplete 503 without exposing the key in the client response.
        try {
          console.error(JSON.stringify({
            event: 'ctamap.clue_attachment_orphan.v1',
            boundary: 'private_clue_bucket',
            key: fileKey,
            cleanup,
            cause: error && typeof error.name === 'string' ? error.name : 'Error',
          }));
        } catch { /* logging must not hide the failure boundary */ }
        const orphan = new HttpError(503, '附件存储清理未完成，请人工核对私有附件');
        orphan.orphanKey = fileKey;
        orphan.cleanup = cleanup;
        throw orphan;
      }
    }
    throw error;
  }
}

async function getFile(env, account, id) {
  const row = await env.DB.prepare('SELECT * FROM web_clues WHERE id=?').bind(id).first();
  if (!row) fail(404, '线索不存在');
  const allowed = row.owner === account.id || REVIEW_ROLES.has(account.role);
  if (!allowed) fail(403, '无权访问该附件');
  if (!row.file_key || !row.file_name) fail(404, '该线索没有附件');

  const bucket = env?.CLUE_FILES;
  if (!bucket || typeof bucket.get !== 'function') fail(503, '附件存储暂不可用');
  let object;
  try {
    object = await bucket.get(row.file_key);
  } catch {
    fail(503, '附件存储暂不可用');
  }
  if (object === null || object === undefined) fail(404, '附件不存在');

  let body;
  try {
    if (object.body !== undefined && object.body !== null) body = object.body;
    else if (typeof object.arrayBuffer === 'function') body = await object.arrayBuffer();
    else throw new Error('unreadable');
  } catch {
    fail(503, '附件暂不可读');
  }

  const headers = {
    'Content-Type': mimeForName(row.file_name),
    'Content-Disposition': contentDisposition(row.file_name),
    'Cache-Control': 'private, no-store',
    'X-Content-Type-Options': 'nosniff',
    'Content-Security-Policy': "default-src 'none'; sandbox",
  };
  if (Number.isInteger(row.file_size) && row.file_size >= 0) {
    headers['Content-Length'] = String(row.file_size);
  }
  return new Response(body, { status: 200, headers });
}

async function reviewClue(request, env, account, id) {
  if (!REVIEW_ROLES.has(account.role)) fail(403, '需要审核权限');
  sourceCheck(request, env);
  const data = await jsonBody(request, 16384);
  for (const key of Object.keys(data)) {
    if (key !== 'action' && key !== 'reason') fail(400, '请求字段不完整或包含不支持的字段');
  }
  if (data.action !== 'accept' && data.action !== 'reject') fail(400, 'action 必须是 accept 或 reject');
  if (data.reason !== undefined && typeof data.reason !== 'string') fail(400, 'reason 无效');
  const reason = (data.reason ?? '').trim();
  if (reason.length > MAX_REASON || MULTILINE_CTRL.test(reason)) fail(400, 'reason 内容无效');
  if (data.action === 'reject' && !reason) fail(400, '驳回线索时请填写处理理由');

  const row = await env.DB.prepare('SELECT * FROM web_clues WHERE id=?').bind(id).first();
  if (!row) fail(404, '线索不存在');
  if (row.owner === account.id) fail(403, '不能审阅自己的线索');
  let independent = false;
  try { independent = await independentReviewer(env.DB, row.owner, account.id) === true; } catch { independent = false; }
  if (!independent) fail(403, '不能审阅与自己身份关联的线索');

  await rateLimit(env.DB, `clue:review:${account.id}`, REVIEW_LIMIT_PER_HOUR);

  if (row.status !== 'pending') fail(409, '线索状态已发生变化，请刷新后重试');
  const status = data.action === 'accept' ? 'accepted' : 'rejected';
  const updated = await env.DB.prepare(`UPDATE web_clues
      SET status=?,review_reason=?,reviewed_by=?,reviewed_at=?
      WHERE id=? AND status='pending' AND owner<>? RETURNING *`)
    .bind(status, reason || null, account.id, new Date().toISOString(), id, account.id)
    .first();
  if (!updated) fail(409, '线索状态已发生变化，请刷新后重试');
  // Intentionally no map, topology, edit-layer, or publication writes here.
  return json({ item: clueView(updated) });
}

function parseId(raw) {
  if (!/^[1-9]\d{0,15}$/.test(raw)) fail(404, '线索不存在');
  const id = Number(raw);
  if (!Number.isSafeInteger(id) || id < 1) fail(404, '线索不存在');
  return id;
}

export async function handleClues(request, env = {}) {
  try {
    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, '') || '/';
    if (path !== '/api/clues' && !path.startsWith('/api/clues/')) return null;
    if (!env?.DB || typeof env.DB.prepare !== 'function') fail(503, '线索库暂不可用');

    const method = (request.method || 'GET').toUpperCase();
    let account = null;
    try {
      account = await authenticate(request, env, env.DB);
    } catch {
      fail(503, '登录服务暂不可用');
    }
    if (!account) fail(401, '请先登录');

    if (path === '/api/clues') {
      if (method === 'GET') {
        const q = url.searchParams;
        for (const key of q.keys()) {
          if (key !== 'review' || q.getAll('review').length !== 1) fail(400, '查询参数无效');
        }
        if (q.has('review')) {
          if (q.get('review') !== '1') fail(400, '查询参数无效');
          if (!REVIEW_ROLES.has(account.role)) fail(403, '需要审核权限');
          return await listClues(env.DB, null);
        }
        return await listClues(env.DB, account.id);
      }
      if (method === 'POST') return await createClue(request, env, account);
      return json({ error: '不支持的请求方法' }, 405, { Allow: 'GET, POST' });
    }

    const match = /^\/api\/clues\/([^/]+)\/(file|review)$/.exec(path);
    if (!match) fail(404, '接口不存在');
    const id = parseId(match[1]);

    if (match[2] === 'file') {
      if (method !== 'GET') return json({ error: '不支持的请求方法' }, 405, { Allow: 'GET' });
      return await getFile(env, account, id);
    }
    if (method !== 'POST') return json({ error: '不支持的请求方法' }, 405, { Allow: 'POST' });
    return await reviewClue(request, env, account, id);
  } catch (error) {
    return json(
      { error: error instanceof HttpError ? error.message : '服务暂不可用' },
      error instanceof HttpError ? error.status : 503,
    );
  }
}
