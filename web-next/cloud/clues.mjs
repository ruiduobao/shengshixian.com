// Clues API. Mount from the worker/517 adapter and call only for /api/clues*
// paths. Private metadata lives in D1 (env.DB); attachments live in the
// separate private R2 binding env.CLUE_FILES, never in the public DATA bucket.
// GET /api/clues/public is the only anonymous route and reads only the
// public_clues projection table. Authentication reuses cloud/session.mjs.
// Review only changes clue status; it never edits the map or published/base
// layers. Historical private rows have no public_clues row and stay private.
import { authenticate } from './session.mjs';
import { readContact } from './guest-access.mjs';
import { independentReviewer } from './review-identity.mjs';
// Guest submissions never touch the legacy owner notification module: those
// hooks belonged to the old logged-in flow and produced owner mail for a
// personal account. Only the manual owner retry route still imports it.
import { drainOwnerNotificationsSafely } from './owner-notifications.mjs';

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
const MAX_PUBLIC_BODY = 5000;
const MAX_PUBLIC_AUTHOR = 120;
const MAX_PUBLIC_TIME = 120;
const MAX_PUBLIC_SOURCE = 1000;
const MAX_PUBLIC_SOURCE_URL = 2000;
const MAX_PUBLIC_MESSAGE_REQUEST = 32768;
const PUBLIC_PAGE_DEFAULT = 20;
const PUBLIC_PAGE_MAX = 100;
const REVIEW_LIMIT_PER_HOUR = 60;
const REVIEW_ROLES = new Set(['reviewer', 'admin']);
const LEVELS = new Set(['province', 'prefecture', 'county']);
const FORM_FIELDS = new Set([
  'description', 'source', 'year', 'level', 'province', 'featureId', 'name',
  'publicRelease', 'publicBody', 'publicAuthor', 'publicTime', 'publicSource',
  'username', 'email',
]);
const PUBLIC_MESSAGE_FIELDS = new Set(['body', 'author', 'nickname', 'source', 'sourceUrl', 'username', 'email']);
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

async function readGuestContact(fields) {
  let contact;
  try {
    contact = await readContact({ username: fields.username, email: fields.email });
  } catch (error) {
    if (error && Number(error.status) === 400) {
      const message = typeof error.message === 'string' && error.message.trim()
        ? error.message.trim().slice(0, 120)
        : '联系方式无效';
      fail(400, message);
    }
    fail(503, '留言服务暂不可用');
  }
  if (!contact || typeof contact !== 'object'
    || typeof contact.username !== 'string' || typeof contact.email !== 'string') {
    fail(400, '联系方式无效');
  }
  const username = contact.username.trim();
  const email = contact.email.trim().toLowerCase();
  if (!username || username.length > 60 || SINGLE_LINE_CTRL.test(username)) fail(400, '用户名无效');
  if (!email || email.length > 254 || !email.includes('@') || SINGLE_LINE_CTRL.test(email)) {
    fail(400, '邮箱无效');
  }
  return { username, email };
}

async function ensureGuestContact(env, kind, targetId, contact, createdAt) {
  try {
    await env.DB.prepare(`INSERT OR IGNORE INTO guest_message_contacts(
        target_kind,target_id,username,email,created_at
      ) VALUES(?,?,?,?,?)`)
      .bind(kind, targetId, contact.username, contact.email, createdAt).run();
  } catch (error) {
    logServerEvent({
      event: 'ctamap.guest_contact_write_failed.v1',
      kind,
      cause: error && typeof error.name === 'string' ? error.name : 'Error',
    });
  }
}

function logServerEvent(event) {
  try { console.error(JSON.stringify(event)); } catch { /* logging must not hide failures */ }
}

// Ambiguous D1 batch failures are resolved by re-reading the unique created
// record instead of blindly issuing another INSERT.
async function hasPersistedClueRecord(env, id, expectPublic) {
  try {
    const row = await env.DB.prepare('SELECT id FROM web_clues WHERE id=?').bind(id).first();
    if (!row || Number(row.id) !== Number(id)) return false;
    if (expectPublic) {
      const publicRow = await env.DB.prepare('SELECT clue_id FROM public_clues WHERE clue_id=?').bind(id).first();
      if (!publicRow || Number(publicRow.clue_id) !== Number(id)) return false;
    }
    return true;
  } catch {
    return false;
  }
}

async function hasPersistedPublicMessageRecord(env, sourceKey) {
  try {
    const row = await env.DB.prepare('SELECT source_key FROM public_clues WHERE source_key=?').bind(sourceKey).first();
    return Boolean(row && row.source_key === sourceKey);
  } catch {
    return false;
  }
}

let lastGeneratedClueId = 0;
// Explicit safe-integer row id for the atomic batch path. It avoids relying on
// last_insert_rowid() across statements, stays chronological, and leaves the
// historical private-only single INSERT path untouched.
function nextClueRowId() {
  const random = new Uint32Array(1);
  crypto.getRandomValues(random);
  let id = Date.now() * 1024 + (random[0] % 1024);
  if (!Number.isSafeInteger(id) || id < 1) throw new Error('id generation failed');
  if (id <= lastGeneratedClueId) {
    id = lastGeneratedClueId + 1;
    if (!Number.isSafeInteger(id)) throw new Error('id generation failed');
  }
  lastGeneratedClueId = id;
  return id;
}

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

function normalizePublicMessageData(data) {
  if (!data || typeof data !== 'object' || Array.isArray(data)) fail(400, '留言内容无效');
  for (const key of Object.keys(data)) {
    if (!PUBLIC_MESSAGE_FIELDS.has(key)) fail(400, '留言包含不支持的字段');
  }
  if (Object.hasOwn(data, 'author') && Object.hasOwn(data, 'nickname')) {
    fail(400, '留言包含重复字段');
  }
  const body = cleanText(data.body, {
    max: MAX_PUBLIC_BODY, label: 'body', required: true, multiline: true,
  });
  const authorRaw = Object.hasOwn(data, 'author') ? data.author : data.nickname;
  const author = authorRaw === null || authorRaw === undefined
    ? null
    : cleanText(authorRaw, { max: MAX_PUBLIC_AUTHOR, label: 'author' });
  const sourceRaw = data.source === null ? undefined : data.source;
  const sourceUrlRaw = data.sourceUrl === null ? undefined : data.sourceUrl;
  const source = sourceRaw === undefined
    ? null
    : cleanText(sourceRaw, { max: MAX_PUBLIC_SOURCE, label: 'source' });
  const sourceUrl = sourceUrlRaw === undefined
    ? null
    : cleanText(sourceUrlRaw, { max: MAX_PUBLIC_SOURCE_URL, label: 'sourceUrl' });
  return { body, author, source, sourceUrl };
}

async function parsePublicMessagePayload(request) {
  const contentType = request.headers.get('Content-Type') || '';
  const media = contentType.split(';')[0].trim().toLowerCase();
  if (media === 'application/json') {
    const raw = await jsonBody(request, 16384);
    return {
      data: normalizePublicMessageData(raw),
      contactFields: { username: raw.username, email: raw.email },
    };
  }
  if (media === 'multipart/form-data') {
    if (!/boundary\s*=/i.test(contentType)) fail(400, '留言数据无效');
    const bytes = await readBytes(request, MAX_PUBLIC_MESSAGE_REQUEST);
    let form;
    try {
      form = await new Request('https://clue.invalid/', {
        method: 'POST',
        headers: { 'Content-Type': contentType },
        body: bytes,
      }).formData();
    } catch {
      fail(400, '留言数据无效');
    }
    const fields = Object.create(null);
    for (const [name, value] of form.entries()) {
      if (typeof value !== 'string') fail(400, '留言不接受附件');
      if (!PUBLIC_MESSAGE_FIELDS.has(name)) fail(400, '留言包含不支持的字段');
      if (Object.hasOwn(fields, name)) fail(400, '留言包含重复字段');
      fields[name] = value;
    }
    return {
      data: normalizePublicMessageData(fields),
      contactFields: { username: fields.username, email: fields.email },
    };
  }
  fail(415, '仅接受 application/json 或 multipart/form-data');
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

function rowSortTime(row) {
  for (const key of ['public_time', 'published_at', 'created_at']) {
    const value = row[key];
    if (typeof value === 'string' && value.trim()) return value.trim();
  }
  return '';
}

function compareThreadRowsDesc(a, b) {
  const timeA = rowSortTime(a);
  const timeB = rowSortTime(b);
  if (timeA !== timeB) return timeA < timeB ? 1 : -1;
  return Number(b.id) - Number(a.id);
}

function publicView(row, { includeSourceUrl = false } = {}) {
  return {
    sourceKey: row.source_key,
    body: row.body,
    author: row.author ?? null,
    time: rowSortTime(row) || null,
    source: row.source ?? null,
    // Original-thread source URLs are private provenance; anonymous responses
    // keep only the compatible null placeholder, never the URL value.
    sourceUrl: includeSourceUrl ? (row.source_url ?? null) : null,
    parentSourceKey: row.parent_source_key ?? null,
  };
}

async function listClues(db, owner) {
  if (owner === null) {
    const rows = await db.prepare(`SELECT id,description,source,year,level,province,feature_id,name,created_at,
        status,review_reason,file_key,file_name,file_size FROM web_clues ORDER BY id DESC LIMIT 1000`).bind().all();
    // Read optional public projections separately so a database that has not
    // applied migration 004 keeps the exact original private review list.
    const publicByClue = new Map();
    try {
      const publicRows = await db.prepare(`SELECT clue_id,source_key,body,author,public_time,source,
          source_url,parent_source_key,published_at FROM public_clues WHERE clue_id IS NOT NULL`).bind().all();
      for (const row of publicRows.results || []) {
        if (row && row.clue_id !== null && row.clue_id !== undefined) {
          publicByClue.set(row.clue_id, publicView(row, { includeSourceUrl: true }));
        }
      }
    } catch { /* public_clues not migrated yet: preserve private behavior */ }
    return json({
      items: (rows.results || []).map((row) => {
        const item = clueView(row);
        const publicInfo = publicByClue.get(row.id);
        if (publicInfo) item.public = publicInfo;
        return item;
      }),
    });
  }
  const rows = await db.prepare(`SELECT id,description,source,year,level,province,feature_id,name,created_at,
      status,review_reason,file_key,file_name,file_size FROM web_clues
      WHERE owner=? ORDER BY id DESC LIMIT 1000`).bind(owner).all();
  return json({ items: (rows.results || []).map(clueView) });
}

async function listPublicClues(db, query) {
  const allowedKeys = new Set(['limit', 'offset', 'threads']);
  for (const key of query.keys()) {
    if (!allowedKeys.has(key) || query.getAll(key).length !== 1) {
      fail(400, '查询参数无效');
    }
  }
  let limit = PUBLIC_PAGE_DEFAULT;
  if (query.has('limit')) {
    const raw = query.get('limit');
    if (!/^[0-9]+$/.test(raw)) fail(400, '查询参数无效');
    limit = Number(raw);
    if (!Number.isSafeInteger(limit) || limit < 1 || limit > PUBLIC_PAGE_MAX) fail(400, '查询参数无效');
  }
  let offset = 0;
  if (query.has('offset')) {
    const raw = query.get('offset');
    if (!/^[0-9]+$/.test(raw)) fail(400, '查询参数无效');
    offset = Number(raw);
    if (!Number.isSafeInteger(offset) || offset < 0) fail(400, '查询参数无效');
  }
  let threaded = false;
  if (query.has('threads')) {
    if (query.get('threads') !== '1') fail(400, '查询参数无效');
    threaded = true;
  }
  if (!threaded) {
    const rows = await db.prepare(`SELECT source_key,body,author,public_time,source,source_url,
        parent_source_key,published_at,created_at FROM public_clues
        WHERE status='accepted' ORDER BY id DESC LIMIT ? OFFSET ?`)
      .bind(limit + 1, offset).all();
    const results = Array.isArray(rows?.results) ? rows.results : [];
    const hasMore = results.length > limit;
    const items = results.slice(0, limit).map((row) => publicView(row));
    return json({ items, nextOffset: hasMore ? offset + items.length : null });
  }
  // Threaded mode: limit/offset count top-level threads (roots), not flat rows.
  // Each page contains the root and every accepted descendant recursively, so
  // replies are never separated from their parent by pagination.
  const rootRows = await db.prepare(`SELECT id,source_key,body,author,public_time,source,source_url,
      parent_source_key,published_at,created_at FROM public_clues AS c
      WHERE c.status='accepted' AND (
        c.parent_source_key IS NULL OR NOT EXISTS (
          SELECT 1 FROM public_clues AS p
          WHERE p.source_key=c.parent_source_key AND p.status='accepted'
        )
      )
      ORDER BY COALESCE(NULLIF(TRIM(c.public_time), ''), c.published_at, c.created_at) DESC, c.id DESC
      LIMIT ? OFFSET ?`).bind(limit + 1, offset).all();
  const rootResults = Array.isArray(rootRows?.results) ? rootRows.results : [];
  const hasMore = rootResults.length > limit;
  const pageRoots = rootResults.slice(0, limit);
  if (!pageRoots.length) return json({ items: [], nextOffset: null });
  const rootKeys = pageRoots.map((row) => row.source_key);
  const placeholders = rootKeys.map(() => '?').join(',');
  const descendantRows = await db.prepare(`WITH RECURSIVE thread(source_key) AS (
      SELECT source_key FROM public_clues
      WHERE status='accepted' AND source_key IN (${placeholders})
      UNION
      SELECT child.source_key FROM public_clues AS child
      JOIN thread AS parent ON child.parent_source_key=parent.source_key
      WHERE child.status='accepted'
    )
    SELECT c.id,c.source_key,c.body,c.author,c.public_time,c.source,c.source_url,
      c.parent_source_key,c.published_at,c.created_at
    FROM public_clues AS c
    JOIN thread AS t ON c.source_key=t.source_key
    WHERE c.status='accepted'
    ORDER BY c.id ASC`).bind(...rootKeys).all();
  const allRows = Array.isArray(descendantRows?.results) ? descendantRows.results : [];
  const rowByKey = new Map(allRows.map((row) => [row.source_key, row]));
  const childrenByParent = new Map();
  for (const row of allRows) {
    const parentKey = row.parent_source_key;
    if (!parentKey || parentKey === row.source_key || !rowByKey.has(parentKey)) continue;
    if (!childrenByParent.has(parentKey)) childrenByParent.set(parentKey, []);
    childrenByParent.get(parentKey).push(row);
  }
  for (const children of childrenByParent.values()) {
    children.sort(compareThreadRowsDesc);
  }
  const ordered = [];
  const visited = new Set();
  const visit = (row) => {
    if (!row || visited.has(row.source_key)) return;
    visited.add(row.source_key);
    ordered.push(row);
    for (const child of childrenByParent.get(row.source_key) || []) visit(child);
  };
  for (const root of pageRoots) visit(rowByKey.get(root.source_key) || root);
  // Defensive: never drop an accepted descendant if stored data has a cycle.
  for (const row of allRows.slice().sort(compareThreadRowsDesc)) visit(row);
  return json({
    items: ordered.map((row) => publicView(row)),
    nextOffset: hasMore ? offset + pageRoots.length : null,
  });
}

// ---- Handlers -------------------------------------------------------------

async function createClue(request, env, ctx = null) {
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

  // Optional public projection fields. A submission without any public field
  // keeps the exact historical private-only behavior. When public content is
  // provided (or publicRelease=1), a linked public_clues row is created in
  // pending status; the review trigger publishes it only on independent
  // acceptance and never copies attachments, owner, or review metadata.
  const publicContentKeys = ['publicBody', 'publicAuthor', 'publicTime', 'publicSource'];
  const hasPublicContent = publicContentKeys.some((key) => {
    const value = fields[key];
    return value !== undefined && value.trim() !== '';
  });
  let publicRelease = false;
  if (fields.publicRelease !== undefined) {
    if (fields.publicRelease !== '0' && fields.publicRelease !== '1') {
      fail(400, 'publicRelease 无效');
    }
    publicRelease = fields.publicRelease === '1';
  }
  if (!publicRelease && hasPublicContent) {
    if (fields.publicRelease === '0') fail(400, '公开内容与 publicRelease 不一致');
    publicRelease = true;
  }
  let publicItem = null;
  if (publicRelease) {
    const publicBody = cleanText(fields.publicBody, {
      max: MAX_PUBLIC_BODY, label: 'publicBody', required: true, multiline: true,
    });
    const publicAuthor = cleanText(fields.publicAuthor, { max: MAX_PUBLIC_AUTHOR, label: 'publicAuthor' });
    const publicTime = cleanText(fields.publicTime, { max: MAX_PUBLIC_TIME, label: 'publicTime' });
    const publicSource = cleanText(fields.publicSource, { max: MAX_PUBLIC_SOURCE, label: 'publicSource' });
    publicItem = { body: publicBody, author: publicAuthor, time: publicTime, source: publicSource };
  }

  // Every submission is unconditionally a guest submission: the request's
  // Cookie/session is never read, so no personal account is linked, no legacy
  // account mail flow runs and no old owner record is created. username +
  // email are validated by readContact and stored only in the private
  // guest_message_contacts table (never projected or returned here).
  const contact = await readGuestContact({ username: fields.username, email: fields.email });
  const owner = `guest:${crypto.randomUUID()}`;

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

  // No per-account submission rate limit: guest submissions carry no account
  // identity, and link-free intake is intentionally unlinked from old sessions.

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

  const hasBatch = typeof env.DB.batch === 'function';
  // Guest submissions never enqueue a legacy owner notification: those hooks
  // belonged to the old logged-in flow and produced owner mail for personal
  // accounts. Only the guest contact + optional public projection are written.
  const writeMode = publicItem
    ? (hasBatch ? 'd1_public_batch' : 'd1_public_fallback')
    : 'private_single';
  let fallbackClueId = null;
  let batchClueId = null;
  const createdAt = new Date().toISOString();
  try {
    if (publicItem && hasBatch) {
      // D1 batch() runs all INSERTs in one transaction and rolls back all on
      // any statement failure. The explicit id removes any cross-statement
      // last_insert_rowid() dependency while keeping id ORDER BY chronological.
      batchClueId = nextClueRowId();
      const clueStmt = env.DB.prepare(`INSERT INTO web_clues(
          id,owner,description,source,year,level,province,feature_id,name,status,created_at,
          file_key,file_name,file_size,file_type
        ) VALUES(?,?,?,?,?,?,?,?,?,'pending',?,?,?,?,?)`)
        .bind(
          batchClueId, owner, description, source, year, level, province, featureId, name,
          createdAt, fileKey, attachment ? attachment.fileName : null,
          attachment ? attachment.size : null, attachment ? attachment.mime : null,
        );
      const contactStmt = env.DB.prepare(`INSERT INTO guest_message_contacts(
          target_kind,target_id,username,email,created_at
        ) VALUES('private_clue',?,?,?,?)`)
        .bind(String(batchClueId), contact.username, contact.email, createdAt);
      const publicStmt = env.DB.prepare(`INSERT INTO public_clues(
          source_key,source_url,parent_source_key,clue_id,kind,body,author,public_time,source,status,created_at
        ) VALUES(?,NULL,NULL,?,'clue',?,?,?,?,'pending',?)`)
        .bind(
          `clue:${batchClueId}`, batchClueId, publicItem.body, publicItem.author, publicItem.time,
          publicItem.source, createdAt,
        );
      const batchStatements = [clueStmt, contactStmt, publicStmt];
      let batchFailed = null;
      try {
        const results = await env.DB.batch(batchStatements);
        if (Array.isArray(results) && results.some((row) => row && row.success === false)) {
          throw new Error('batch statement failed');
        }
      } catch (error) {
        batchFailed = error;
      }
      if (!batchFailed) return json({ id: batchClueId }, 201);
      // Ambiguous batch failure: re-read the unique explicit clue id before
      // issuing any retry INSERT, so a committed transaction is never duplicated.
      if (await hasPersistedClueRecord(env, batchClueId, true)) {
        return json({ id: batchClueId }, 201);
      }
      // Main rows were not persisted: retry the same statements with the same
      // explicit clue id.
      try {
        const retryResults = await env.DB.batch(batchStatements);
        if (Array.isArray(retryResults) && retryResults.some((row) => row && row.success === false)) {
          throw new Error('batch statement failed');
        }
      } catch (retryError) {
        if (await hasPersistedClueRecord(env, batchClueId, true)) {
          return json({ id: batchClueId }, 201);
        }
        throw retryError;
      }
      return json({ id: batchClueId }, 201);
    }
    const row = await env.DB.prepare(`INSERT INTO web_clues(
        owner,description,source,year,level,province,feature_id,name,status,created_at,
        file_key,file_name,file_size,file_type
      ) VALUES(?,?,?,?,?,?,?,?,'pending',?,?,?,?,?) RETURNING id`)
      .bind(
        owner, description, source, year, level, province, featureId, name, createdAt,
        fileKey, attachment ? attachment.fileName : null,
        attachment ? attachment.size : null, attachment ? attachment.mime : null,
      )
      .first();
    if (!row || !Number.isSafeInteger(Number(row.id))) throw new Error('insert failed');
    fallbackClueId = Number(row.id);
    if (publicItem) {
      const clueId = Number(row.id);
      await env.DB.prepare(`INSERT INTO public_clues(
          source_key,source_url,parent_source_key,clue_id,kind,body,author,public_time,source,status,created_at
        ) VALUES(?,NULL,NULL,?,'clue',?,?,?,?,'pending',?)`)
        .bind(
          `clue:${clueId}`, clueId, publicItem.body, publicItem.author, publicItem.time,
          publicItem.source, createdAt,
        )
        .run();
    }
    await env.DB.prepare(`INSERT INTO guest_message_contacts(
        target_kind,target_id,username,email,created_at
      ) VALUES('private_clue',?,?,?,?)`)
      .bind(String(fallbackClueId), contact.username, contact.email, createdAt)
      .run();
    return json({ id: row.id }, 201);
  } catch (error) {
    const cause = error && typeof error.name === 'string' ? error.name : 'Error';
    const batchAtomic = writeMode === 'd1_public_batch';
    let dbCleanup = batchAtomic ? 'atomic_rollback' : 'not_needed';
    let dbOrphanId = null;
    if (fallbackClueId !== null) {
      dbCleanup = 'delete_unavailable';
      try {
        await env.DB.prepare('DELETE FROM web_clues WHERE id=?').bind(fallbackClueId).run();
        dbCleanup = 'deleted';
      } catch {
        dbCleanup = 'delete_failed';
        dbOrphanId = fallbackClueId;
      }
    }
    logServerEvent({
      event: 'ctamap.clue_write_failed.v1',
      boundary: writeMode,
      atomic: batchAtomic,
      clueId: batchClueId ?? fallbackClueId,
      publicRowCreated: false,
      cleanup: dbCleanup,
      cause,
    });
    if (dbOrphanId !== null) {
      // Degraded non-batch binding only: the private pending row remains, but
      // no public_clues row was created and it stays invisible to the public
      // projection. Operators can reconcile by clueId from this event.
      logServerEvent({
        event: 'ctamap.clue_write_orphan.v1',
        boundary: writeMode,
        clueId: dbOrphanId,
        publicRowCreated: false,
        cleanup: 'delete_failed',
        cause,
      });
    }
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
        logServerEvent({
          event: 'ctamap.clue_attachment_orphan.v1',
          boundary: 'private_clue_bucket',
          key: fileKey,
          cleanup,
          cause,
        });
        const orphan = new HttpError(503, '附件存储清理未完成，请人工核对私有附件');
        orphan.orphanKey = fileKey;
        orphan.cleanup = cleanup;
        throw orphan;
      }
    }
    throw error;
  }
}

async function createPublicMessage(request, env, ctx = null) {
  sourceCheck(request, env);
  const { data, contactFields } = await parsePublicMessagePayload(request);
  // All public guestbook submissions are handled as guests: no login is
  // consulted and the contact is mandatory (username + email).
  const contact = await readGuestContact(contactFields);
  const sourceKey = `message:${crypto.randomUUID()}`;
  const createdAt = new Date().toISOString();
  const author = contact.username;
  // No legacy owner notification for guest submissions (old logged-in flow
  // only). Write the public row + private guest contact atomically.
  try {
    const messageStmt = env.DB.prepare(`INSERT INTO public_clues(
        source_key,source_url,parent_source_key,clue_id,kind,body,author,public_time,
        source,status,created_at,published_at
      ) VALUES(?,?,NULL,NULL,'clue',?,?,NULL,?,'accepted',?,?)`)
      .bind(
        sourceKey, data.sourceUrl, data.body, author, data.source, createdAt, createdAt,
      );
    const contactStmt = env.DB.prepare(`INSERT INTO guest_message_contacts(
        target_kind,target_id,username,email,created_at
      ) VALUES('public_message',?,?,?,?)`)
      .bind(sourceKey, contact.username, contact.email, createdAt);
    const mainStatements = [messageStmt, contactStmt];
    if (typeof env.DB.batch === 'function') {
      let batchFailed = null;
      try {
        const results = await env.DB.batch(mainStatements);
        if (Array.isArray(results) && results.some((row) => row && row.success === false)) {
          throw new Error('batch statement failed');
        }
      } catch (error) {
        batchFailed = error;
      }
      if (!batchFailed) return json({ sourceKey }, 201);
      // Ambiguous D1 batch failure: re-read the unique source_key before any
      // retry so a committed message is never duplicated.
      if (await hasPersistedPublicMessageRecord(env, sourceKey)) {
        await ensureGuestContact(env, 'public_message', sourceKey, contact, createdAt);
        return json({ sourceKey }, 201);
      }
      try {
        await env.DB.batch(mainStatements);
      } catch (retryError) {
        if (await hasPersistedPublicMessageRecord(env, sourceKey)) {
          await ensureGuestContact(env, 'public_message', sourceKey, contact, createdAt);
          return json({ sourceKey }, 201);
        }
        throw retryError;
      }
      return json({ sourceKey }, 201);
    }
    // No batch(): insert the message then the contact; clean up on failure.
    await messageStmt.run();
    try {
      await contactStmt.run();
    } catch (error) {
      try {
        await env.DB.prepare('DELETE FROM public_clues WHERE source_key=?').bind(sourceKey).run();
      } catch { /* best effort cleanup */ }
      throw error;
    }
  } catch (error) {
    logServerEvent({
      event: 'ctamap.public_message_write_failed.v1',
      boundary: 'public_clues',
      cause: error && typeof error.name === 'string' ? error.name : 'Error',
    });
    fail(503, '留言服务暂不可用');
  }
  return json({ sourceKey }, 201);
}

async function removePublicClue(request, env, account, rawTarget) {
  if (!REVIEW_ROLES.has(account.role)) fail(403, '需要审核权限');
  sourceCheck(request, env);
  let target;
  try {
    target = decodeURIComponent(rawTarget);
  } catch {
    fail(404, '留言不存在');
  }
  if (!target || target.length > 300 || SINGLE_LINE_CTRL.test(target)) fail(404, '留言不存在');
  let row;
  if (/^[1-9]\d{0,15}$/.test(target)) {
    const id = parseId(target);
    row = await env.DB.prepare(`UPDATE public_clues SET status='rejected'
        WHERE id=? AND status='accepted' RETURNING id,source_key`).bind(id).first();
  } else {
    row = await env.DB.prepare(`UPDATE public_clues SET status='rejected'
        WHERE source_key=? AND status='accepted' RETURNING id,source_key`).bind(target).first();
  }
  if (!row) fail(404, '留言不存在');
  return json({ removed: true, sourceKey: row.source_key });
}

async function getFile(env, account, id) {
  const row = await env.DB.prepare('SELECT * FROM web_clues WHERE id=?').bind(id).first();
  if (!row) fail(404, '线索不存在');
  // Private attachments are historical private data: only an independent
  // reviewer/admin identity may read them. An ordinary legacy session is not a
  // valid new authorization, and the submitter's own identity is no longer
  // linked (all new submissions are guests).
  const allowed = REVIEW_ROLES.has(account.role);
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
  // The review trigger has already synchronised the optional public_projection
  // row; return it for reviewer visibility without changing the private view.
  let publicInfo = null;
  try {
    const publicRow = await env.DB.prepare(`SELECT source_key,body,author,public_time,source,source_url,
        parent_source_key,published_at FROM public_clues WHERE clue_id=?`).bind(id).first();
    if (publicRow) publicInfo = publicView(publicRow, { includeSourceUrl: true });
  } catch { publicInfo = null; }
  const item = clueView(updated);
  if (publicInfo) item.public = publicInfo;
  // Intentionally no map, topology, edit-layer, or publication writes here.
  return json({ item });
}

function parseId(raw) {
  if (!/^[1-9]\d{0,15}$/.test(raw)) fail(404, '线索不存在');
  const id = Number(raw);
  if (!Number.isSafeInteger(id) || id < 1) fail(404, '线索不存在');
  return id;
}

// Narrow owner-only authorization for the manual owner-notification retry:
// legacy Access admin role is preserved; otherwise delegate to the verified
// owner-admin guard (owner GitHub account session + current 15-minute
// elevation cookie bound to the current ctamap_auth session). Returns only
// { ok: true, actorId } or { ok: false, status }, denied fail-closed 403.
async function authorizeOwnerNotificationRetry(request, env, account) {
  if (account && account.role === 'admin' && typeof account.id === 'string' && account.id) {
    return { ok: true, actorId: account.id };
  }
  let mod;
  try {
    mod = await import('./owner-admin.mjs');
  } catch {
    return { ok: false, status: 503 };
  }
  if (!mod || typeof mod.authenticateOwnerAdmin !== 'function') {
    return { ok: false, status: 503 };
  }
  let result;
  try {
    result = await mod.authenticateOwnerAdmin(request, env, env.DB);
  } catch {
    return { ok: false, status: 503 };
  }
  if (result && result.ok === true && typeof result.accountId === 'string' && result.accountId) {
    return { ok: true, actorId: result.accountId };
  }
  const status = result && (result.status === 401 || result.status === 403) ? result.status : 503;
  return { ok: false, status };
}

export async function handleClues(request, env = {}, ctx = null) {
  try {
    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, '') || '/';
    if (path !== '/api/clues' && !path.startsWith('/api/clues/')) return null;
    if (!env?.DB || typeof env.DB.prepare !== 'function') fail(503, '线索库暂不可用');

    const method = (request.method || 'GET').toUpperCase();
    // Anonymous public projection route: exact path only, GET only, reads only
    // accepted public_clues rows. All other /api/clues* paths keep their
    // existing authenticated route and no-store boundaries below.
    if (path === '/api/clues/public') {
      if (method === 'GET') return await listPublicClues(env.DB, url.searchParams);
      if (method !== 'POST') return json({ error: '不支持的请求方法' }, 405, { Allow: 'GET, POST' });
    }

    // Login-free public message submission: old sessions/Cookies are never
    // consulted and every submission is handled as a guest with a required
    // username+email.
    if (path === '/api/clues/public') {
      return await createPublicMessage(request, env, ctx);
    }

    // Login-free private clue submission: identical rule, no Cookie read, no
    // account owner, no legacy owner-notification mail flow.
    if (path === '/api/clues' && method === 'POST') {
      return await createClue(request, env, ctx);
    }

    // Every remaining /api/clues* route keeps its existing authenticated
    // boundary: a legacy session is still required, but it only unlocks
    // reviewer/admin review and their review queue listing.
    let account = null;
    try {
      account = await authenticate(request, env, env.DB);
    } catch {
      fail(503, '登录服务暂不可用');
    }
    if (!account) fail(401, '请先登录');

    const removeMatch = /^\/api\/clues\/public\/([^/]+)\/remove$/.exec(path);
    if (removeMatch) {
      if (method !== 'POST') return json({ error: '不支持的请求方法' }, 405, { Allow: 'POST' });
      return await removePublicClue(request, env, account, removeMatch[1]);
    }
    if (path === '/api/clues/owner-notifications/retry') {
      if (method !== 'POST') return json({ error: '不支持的请求方法' }, 405, { Allow: 'POST' });
      const retryAuth = await authorizeOwnerNotificationRetry(request, env, account);
      if (!retryAuth.ok) fail(403, '需要管理员权限');
      sourceCheck(request, env);
      await rateLimit(env.DB, `clue:notify-retry:${retryAuth.actorId}`, 60);
      const retry = await drainOwnerNotificationsSafely(env, { max: 1 });
      return json({ retry });
    }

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
        // A session is no longer a personal submission identity (all new
        // submissions are guests), so this historical self-list only applies
        // to reviewer/admin accounts and never exposes a guest's own data.
        if (!REVIEW_ROLES.has(account.role)) fail(403, '需要审核权限');
        return await listClues(env.DB, account.id);
      }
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
