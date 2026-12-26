// Unified contribution review queue (010) + private contact ingestion.
//
// Mounted by worker.mjs for:
//   /api/admin/contributions            admin (CTA_ADMIN_TOKEN)  GET list
//   /api/admin/contributions/:id        admin                     GET detail
//   /api/admin/contributions/:id/contact admin                    GET private contact (audited)
//   /api/admin/contributions/:id/decision admin                   POST final decision
//   /api/v1/review-queue                agent (CTA_REVIEW_AGENT_TOKEN) GET list
//   /api/v1/review-queue/:id            agent                     GET detail
//   /api/v1/review-queue/:id/advice     agent                     POST advice (never decides)
//
// Invariants:
//   * contact (username/email) is written ONLY to the private contribution_contacts
//     table and never appears in list/detail/advice/decision/error payloads.
//   * Advice is append-only and cannot change a status; only an admin decision
//     through the version-locked trigger may approve/reject/revert.
//   * approved != published: no code here writes web_proposals, topology_features,
//     reviewed_attribute_patches, R2 or any published/base object.
//   * Every write is a single D1 batch (transaction); a failure leaves nothing
//     half-written and fails closed.
//   * History can never be erased: content columns are trigger-frozen and every
//     table rejects DELETE.
import { hasReviewAccess, readContact } from './guest-access.mjs';

const ADMIN_PREFIX = '/api/admin/contributions';
const AGENT_PREFIX = '/api/v1/review-queue';
const MAX_BODY = 64 * 1024;
const MAX_SUBMISSION_BYTES = 512 * 1024;
const MAX_BASELINE_BYTES = 64 * 1024;
const MAX_EVIDENCE_JSON_BYTES = 32 * 1024;
const KINDS = new Set(['attribute', 'geometry', 'topology', 'message']);
const ORIGINS = new Set(['public-intake', 'editor', 'api']);
const ATTRIBUTE_FIELDS = new Set(['name', 'code', 'note']);
const LEVELS = new Set(['province', 'prefecture', 'county']);
const DECISIONS = new Set(['approve', 'reject', 'revert']);
const ADVICE_VALUES = new Set(['support', 'oppose', 'insufficient']);
const REVIEW_STATUSES = new Set(['pending', 'advised', 'approved', 'rejected', 'all']);
const STATUS_AFTER = { approve: 'approved', reject: 'rejected', revert: 'pending' };
// Public receipt vocabulary for 009 compatibility: only actual publish may
// claim 'adopted'; approval maps to 'triaged' (reviewed, not published).
const PUBLIC_STATUS = { pending: 'pending', advised: 'triaged', approved: 'triaged', rejected: 'rejected', adopted: 'adopted' };
const LEGACY_PUBLIC_STATUS = { pending: 'pending', triaged: 'advised', adopted: 'approved', rejected: 'rejected' };
const SECRET_QUERY_RE = /(?:^|[?&])(?:token|access_token|id_token|api[_-]?key|apikey|key|sig|signature|expires|auth|x-amz-[a-z]+|sas|password|secret|session)(?:=|%3D)/i;
const ID_RE = /^[A-Za-z0-9_.:-]{1,64}$/;
const HEX64_RE = /^[0-9a-f]{64}$/;
const PUBLIC_STATUSES = new Set(['pending', 'triaged', 'adopted', 'rejected']);
const enc = new TextEncoder();
// Any email-looking token is masked before a payload leaves the review API, so
// a submitter's email typed into reason/newValue/agent label can never reach a
// list, detail, advice or decision response.
const EMAIL_TOKEN_RE = /[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}/g;

function redactEmails(value) {
  if (typeof value === 'string') return value.replace(EMAIL_TOKEN_RE, '[email]');
  if (Array.isArray(value)) return value.map(redactEmails);
  if (value && typeof value === 'object') {
    const out = {};
    for (const key of Object.keys(value)) out[key] = redactEmails(value[key]);
    return out;
  }
  return value;
}

export class ContributionError extends Error {
  constructor(status, code, message, extra = null) {
    super(message);
    this.name = 'ContributionError';
    this.status = status;
    this.code = code;
    if (extra && typeof extra === 'object') Object.assign(this, extra);
  }
}

function fail(status, code, message, extra = null) {
  throw new ContributionError(status, code, message, extra);
}

const isPlainObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);

async function sha256Hex(text) {
  const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', enc.encode(text)));
  let out = '';
  for (let i = 0; i < digest.length; i += 1) out += digest[i].toString(16).padStart(2, '0');
  return out;
}

function stableStringify(value) {
  if (Array.isArray(value)) return `[${value.map(stableStringify).join(',')}]`;
  if (value && typeof value === 'object') {
    const keys = Object.keys(value).sort();
    return `{${keys.map((k) => `${JSON.stringify(k)}:${stableStringify(value[k])}`).join(',')}}`;
  }
  return JSON.stringify(value === undefined ? null : value);
}

function jsonResponse(data, status = 200, extra = {}) {
  return Response.json(data, {
    status,
    headers: {
      'Cache-Control': 'no-store',
      'X-Content-Type-Options': 'nosniff',
      'Referrer-Policy': 'no-referrer',
      ...extra,
    },
  });
}

function errorResponse(status, code, message, extra = null) {
  return jsonResponse({ error: message, code, ...(extra || {}) }, status);
}

// ---- primitive validators --------------------------------------------------

function text(value, { min = 1, max, label, multiline = false }) {
  if (typeof value !== 'string') fail(400, 'invalid_field', `${label} 必须是字符串`);
  const trimmed = value.trim();
  if (trimmed.length < min) fail(400, 'invalid_field', `${label} 不能为空`);
  if (trimmed.length > max) fail(400, 'invalid_field', `${label} 超过 ${max} 字符`);
  const bad = multiline ? /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/ : /[\x00-\x1f\x7f]/;
  if (bad.test(trimmed)) fail(400, 'invalid_field', `${label} 含无效控制字符`);
  return trimmed;
}

function optionalText(value, { max, label }) {
  if (value === undefined || value === null) return null;
  if (typeof value !== 'string') fail(400, 'invalid_field', `${label} 必须是字符串`);
  const trimmed = value.trim();
  if (!trimmed) return null;
  if (trimmed.length > max) fail(400, 'invalid_field', `${label} 超过 ${max} 字符`);
  if (/[\x00-\x1f\x7f]/.test(trimmed)) fail(400, 'invalid_field', `${label} 含无效控制字符`);
  return trimmed;
}

function normalizeYear(raw) {
  const year = typeof raw === 'string' && /^[0-9]{4}$/.test(raw.trim()) ? Number(raw.trim()) : raw;
  if (!Number.isInteger(year) || year < 1949 || year > 2026) {
    fail(400, 'invalid_target', 'target.year 必须是 1949 至 2026 的整数');
  }
  return year;
}

function normalizeProvince(raw) {
  const value = typeof raw === 'number' && Number.isInteger(raw) ? String(raw) : raw;
  if (typeof value !== 'string' || !/^[0-9]{6}$/.test(value.trim())) {
    fail(400, 'invalid_target', 'target.province 必须是六位省级代码');
  }
  return value.trim();
}

function normalizeFeatureId(raw) {
  if (typeof raw === 'number' && Number.isSafeInteger(raw)) raw = String(raw);
  if (typeof raw !== 'string') fail(400, 'invalid_target', 'target.featureId 必须是字符串');
  const value = raw.trim();
  if (!value || value.length > 128 || /[\x00-\x1f\x7f]/.test(value)) {
    fail(400, 'invalid_target', 'target.featureId 无效');
  }
  return value;
}

function validateTarget(kind, raw) {
  if (!isPlainObject(raw)) fail(400, 'invalid_target', 'target 必须是对象');
  if (kind === 'message') {
    let serialized;
    try { serialized = JSON.stringify(raw); } catch { fail(400, 'invalid_target', 'target 无效'); }
    if (typeof serialized !== 'string' || serialized.length > 4096) fail(400, 'invalid_target', 'target 过大');
    return raw;
  }
  for (const key of Object.keys(raw)) {
    if (!['year', 'level', 'province', 'featureId'].includes(key)) {
      fail(400, 'invalid_target', `target 不支持字段 ${key}`);
    }
  }
  const year = normalizeYear(raw.year);
  if (typeof raw.level !== 'string' || !LEVELS.has(raw.level)) {
    fail(400, 'invalid_target', 'target.level 必须是 province、prefecture 或 county');
  }
  const province = normalizeProvince(raw.province);
  const needsFeature = kind === 'attribute' || kind === 'geometry';
  if (raw.featureId === undefined || raw.featureId === null || raw.featureId === '') {
    if (needsFeature) fail(400, 'invalid_target', 'target.featureId 不能为空');
    return { year, level: raw.level, province };
  }
  return { year, level: raw.level, province, featureId: normalizeFeatureId(raw.featureId) };
}

function validateNewValue(kind, field, raw, origin) {
  if (kind === 'attribute') {
    if (typeof raw !== 'string') fail(400, 'invalid_value', 'newValue 必须是字符串');
    const value = raw.trim();
    if (!value) fail(400, 'invalid_value', 'newValue 不能为空');
    if (value.length > 500) fail(400, 'invalid_value', 'newValue 超过 500 字符');
    if (field === 'code') {
      const ok = origin === 'public-intake' ? /^[0-9]{1,6}$/.test(value) : /^[A-Za-z0-9_-]{1,64}$/.test(value);
      if (!ok) fail(400, 'invalid_value', 'field=code 的 newValue 格式无效');
    } else {
      const bad = field === 'note' ? /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/ : /[\x00-\x1f\x7f]/;
      if (bad.test(value)) fail(400, 'invalid_value', 'newValue 含无效控制字符');
    }
    return value;
  }
  if (kind === 'message') {
    if (typeof raw !== 'string') fail(400, 'invalid_value', 'newValue 必须是字符串');
    const value = raw.trim();
    if (!value || value.length > 4000) fail(400, 'invalid_value', 'newValue 长度无效');
    if (/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(value)) fail(400, 'invalid_value', 'newValue 含无效控制字符');
    return value;
  }
  // geometry / topology: JSON object or array (or a JSON string of one)
  let value = raw;
  if (typeof raw === 'string') {
    const trimmed = raw.trim();
    if (!trimmed) fail(400, 'invalid_value', 'newValue 不能为空');
    try { value = JSON.parse(trimmed); } catch { fail(400, 'invalid_value', 'newValue 必须是有效 JSON'); }
  }
  if (!value || typeof value !== 'object') fail(400, 'invalid_value', 'newValue 必须是 JSON 对象或数组');
  let serialized;
  try { serialized = JSON.stringify(value); } catch { fail(400, 'invalid_value', 'newValue 无法序列化'); }
  if (enc.encode(serialized).byteLength > MAX_SUBMISSION_BYTES) fail(400, 'invalid_value', 'newValue 过大');
  return value;
}

function validateUrl(raw) {
  const value = text(raw, { min: 1, max: 2048, label: 'evidence.url' });
  let url;
  try { url = new URL(value); } catch { fail(400, 'invalid_evidence', 'evidence.url 必须是有效的 http(s) 链接'); }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') fail(400, 'invalid_evidence', 'evidence.url 必须是 http(s) 链接');
  if (url.username || url.password) fail(400, 'invalid_evidence', 'evidence.url 不得包含凭据');
  if (url.hash) fail(400, 'invalid_evidence', 'evidence.url 不得包含片段标识');
  if (SECRET_QUERY_RE.test(url.search)) fail(400, 'invalid_evidence', 'evidence.url 不得包含 token/签名等敏感参数');
  return url.href;
}

function validateEvidence(raw, { origin, min }) {
  if (!Array.isArray(raw)) fail(400, 'invalid_evidence', 'evidence 必须是数组');
  if (raw.length < min || raw.length > 10) fail(400, 'invalid_evidence', `evidence 需要 ${min} 至 10 条`);
  const out = [];
  for (const item of raw) {
    if (!isPlainObject(item)) fail(400, 'invalid_evidence', 'evidence 每项必须是对象');
    for (const key of Object.keys(item)) {
      if (!['title', 'url', 'locator'].includes(key)) fail(400, 'invalid_evidence', `evidence 不支持字段 ${key}`);
    }
    const title = text(item.title, { min: 1, max: 400, label: 'evidence.title' });
    let url = null;
    if (item.url !== undefined && item.url !== null && item.url !== '') url = validateUrl(item.url);
    if (origin === 'public-intake' && !url) fail(400, 'invalid_evidence', 'evidence.url 必须是 http(s) 链接');
    const locator = optionalText(item.locator, { max: 200, label: 'evidence.locator' });
    out.push({ title, url, locator });
  }
  if (enc.encode(JSON.stringify(out)).byteLength > MAX_EVIDENCE_JSON_BYTES) fail(400, 'invalid_evidence', 'evidence 过大');
  return out;
}

function validateBaseline(raw) {
  if (raw === undefined || raw === null) return null;
  if (typeof raw === 'number' && !Number.isFinite(raw)) fail(400, 'invalid_baseline', 'baseline 无效');
  if (typeof raw !== 'object' && typeof raw !== 'string' && typeof raw !== 'number' && typeof raw !== 'boolean') {
    fail(400, 'invalid_baseline', 'baseline 无效');
  }
  let serialized;
  try { serialized = JSON.stringify(raw); } catch { fail(400, 'invalid_baseline', 'baseline 无法序列化'); }
  if (typeof serialized !== 'string') fail(400, 'invalid_baseline', 'baseline 无效');
  if (enc.encode(serialized).byteLength > MAX_BASELINE_BYTES) fail(400, 'invalid_baseline', 'baseline 过大');
  return raw;
}

function validateOptionalKey(value) {
  if (value === undefined || value === null) return null;
  const key = text(value, { min: 1, max: 128, label: 'idempotencyKey' });
  return key;
}

function validateAgentLabel(value) {
  return optionalText(value, { max: 200, label: 'agentLabel' });
}

function assertKeys(data, allowed, required) {
  if (!isPlainObject(data)) fail(400, 'invalid_body', '请求体必须是 JSON 对象');
  for (const key of Object.keys(data)) {
    if (!allowed.includes(key)) fail(400, 'invalid_body', `请求包含不支持的字段 ${key}`);
  }
  for (const key of required) {
    if (!Object.hasOwn(data, key)) fail(400, 'invalid_body', `缺少字段 ${key}`);
  }
}

async function readJsonObject(request, maxBytes) {
  const contentType = (request.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase();
  if (contentType !== 'application/json') fail(415, 'unsupported_media_type', '仅接受 application/json');
  const declared = request.headers.get('Content-Length');
  if (declared !== null && (!/^\d+$/.test(declared.trim()) || Number(declared.trim()) > maxBytes)) {
    fail(413, 'payload_too_large', '请求体过大');
  }
  if (!request.body) fail(400, 'invalid_body', '缺少请求体');
  let buffer;
  try { buffer = await request.arrayBuffer(); } catch { fail(400, 'invalid_body', '请求体不可读'); }
  if (buffer.byteLength > maxBytes) fail(413, 'payload_too_large', '请求体过大');
  if (buffer.byteLength === 0) fail(400, 'invalid_body', '缺少请求体');
  let obj;
  try { obj = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(new Uint8Array(buffer))); }
  catch { fail(400, 'invalid_body', '请求体不是有效 JSON'); }
  if (!isPlainObject(obj)) fail(400, 'invalid_body', '请求体必须是 JSON 对象');
  return obj;
}

// ---- contribution preparation ----------------------------------------------

export async function prepareContribution(input) {
  if (!isPlainObject(input)) fail(400, 'invalid_input', '提交内容无效');
  const kind = typeof input.kind === 'string' ? input.kind.trim() : '';
  if (!KINDS.has(kind)) fail(400, 'invalid_kind', 'kind 必须是 attribute、geometry、topology 或 message');
  const origin = input.origin === undefined ? 'public-intake' : String(input.origin).trim();
  if (!ORIGINS.has(origin)) fail(400, 'invalid_origin', 'origin 无效');

  let contact;
  try {
    contact = readContact({ username: input.username, email: input.email });
  } catch (error) {
    throw new ContributionError(
      400,
      error && typeof error.code === 'string' ? error.code : 'invalid_contact',
      error && typeof error.message === 'string' ? error.message : '联系方式格式无效',
    );
  }
  // Subject pseudonym binds the exact username AND the normalized email, so a
  // later submission with the same email but a different display name is a
  // DIFFERENT subject and can never rewrite an earlier proposal's author.
  const normalizedEmail = contact.email.toLowerCase();
  const subjectId = (await sha256Hex(
    `ctamap-contact\0${contact.username}\0${normalizedEmail}`,
  )).slice(0, 32);
  const emailDomain = normalizedEmail.slice(normalizedEmail.lastIndexOf('@') + 1);

  const target = validateTarget(kind, input.target);
  let field = null;
  if (kind === 'attribute') {
    if (typeof input.field !== 'string' || !ATTRIBUTE_FIELDS.has(input.field)) {
      fail(400, 'invalid_field', 'attribute 的 field 必须是 name、code 或 note');
    }
    field = input.field;
  } else if (input.field !== undefined && input.field !== null && input.field !== '') {
    fail(400, 'invalid_field', '该 kind 不接受 field');
  }

  const newValue = validateNewValue(kind, field, input.newValue, origin);
  const reason = text(input.reason, { min: 1, max: 2000, label: 'reason', multiline: true });
  const evidence = validateEvidence(input.evidence, { origin, min: kind === 'message' ? 0 : 1 });
  const baseline = validateBaseline(input.baseline);
  const agentLabel = validateAgentLabel(input.agentLabel);
  const idempotencyKey = validateOptionalKey(input.idempotencyKey);

  let legacyIntakeId = null;
  if (input.legacyIntakeId !== undefined && input.legacyIntakeId !== null && input.legacyIntakeId !== '') {
    if (typeof input.legacyIntakeId !== 'string' || input.legacyIntakeId.length > 62
      || /[\x00-\x1f\x7f]/.test(input.legacyIntakeId)) {
      fail(400, 'invalid_legacy_id', 'legacyIntakeId 无效');
    }
    legacyIntakeId = input.legacyIntakeId;
  }
  const intakeId = legacyIntakeId || crypto.randomUUID();
  const itemId = `q-${intakeId}`;
  const requestedLegacyIntakeId = legacyIntakeId;
  if (origin === 'public-intake') legacyIntakeId = intakeId;

  // Content hashes. Public-intake keeps the original 009 digest so legacy
  // pending duplicates and receipts remain byte-identical; editors get a
  // stable key-sorted digest that is independent of key ordering.
  const legacyEvidence = evidence.map((e) => [e.title, e.url || '', e.locator || ''])
    .sort((a, b) => (a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0));
  const legacyDigest = await sha256Hex(JSON.stringify({
    target,
    field,
    newValue,
    reason,
    evidence: legacyEvidence,
    agent: agentLabel || null,
  }));
  const canonical = await sha256Hex(stableStringify({ kind, target, field, newValue, reason, evidence }));
  const content = { kind, target, field, newValue, reason, evidence, baseline };
  let dedupeKey = null;
  if (input.dedupeKey !== undefined && input.dedupeKey !== null) {
    if (typeof input.dedupeKey !== 'string' || !HEX64_RE.test(input.dedupeKey)) {
      fail(400, 'invalid_dedupe_key', 'dedupeKey 必须是 64 位小写十六进制');
    }
    dedupeKey = input.dedupeKey;
  }
  if (!dedupeKey) dedupeKey = origin === 'public-intake' ? legacyDigest : canonical;
  const contentHash = await sha256Hex(stableStringify({
    ...content, subjectId, origin, agentLabel, dedupeKey, legacyIntakeId: requestedLegacyIntakeId,
  }));

  const createdAt = new Date().toISOString();
  return {
    kind, origin, contact, subjectId, emailDomain,
    target, field, newValue, reason, evidence, baseline, agentLabel,
    idempotencyKey, dedupeKey, contentHash, content, requestedLegacyIntakeId,
    intakeId, itemId, legacyIntakeId, createdAt,
  };
}

// ---- D1 helpers ------------------------------------------------------------

function requireDb(db) {
  if (!db || typeof db.prepare !== 'function' || typeof db.batch !== 'function') {
    fail(503, 'review_unavailable', '贡献审核存储不可用');
  }
  return true;
}

async function dbAll(db, sql, params = []) {
  const result = await db.prepare(sql).bind(...params).all();
  return Array.isArray(result?.results) ? result.results : [];
}

async function dbFirst(db, sql, params = []) {
  const row = await db.prepare(sql).bind(...params).first();
  return row ?? null;
}

async function runAtomic(db, statements) {
  if (!Array.isArray(statements) || statements.length === 0) {
    throw new ContributionError(503, 'review_unavailable', '贡献审核存储不可用');
  }
  let results;
  try {
    results = await db.batch(statements);
  } catch (error) {
    // Raw error: callers distinguish UNIQUE conflicts from hard failures.
    throw error;
  }
  if (!Array.isArray(results) || results.length !== statements.length) {
    throw new ContributionError(503, 'review_unavailable', '贡献审核写入结果无效');
  }
  for (const entry of results) {
    if (!entry || entry.success === false) {
      throw new ContributionError(503, 'review_unavailable', '贡献审核写入失败');
    }
  }
  return results;
}

function mapDbError(error) {
  const message = String(error?.message ?? error);
  if (/self review/i.test(message)) return new ContributionError(403, 'self_review_forbidden', '不能审核本人提交的贡献');
  if (/version conflict|contribution version/i.test(message)) {
    return new ContributionError(409, 'version_conflict', '条目状态已变化，请刷新后重试');
  }
  if (/no such table|no such column/i.test(message)) {
    return new ContributionError(503, 'review_unavailable', '贡献审核服务尚未初始化');
  }
  if (error instanceof ContributionError) return error;
  return new ContributionError(503, 'review_unavailable', '贡献审核服务暂不可用');
}

function isUniqueError(error) {
  return /UNIQUE constraint failed/i.test(String(error?.message ?? error));
}

async function hasLegacyTable(db) {
  try {
    const row = await dbFirst(
      db, "SELECT 1 AS present FROM sqlite_master WHERE type = 'table' AND name = 'public_intake_proposals' LIMIT 1", [],
    );
    return Boolean(row);
  } catch {
    return false;
  }
}

// ---- writes ----------------------------------------------------------------

function recordFromRow(row, replay = false) {
  return {
    id: row.id,
    status: row.status,
    version: Number(row.version),
    kind: row.kind,
    origin: row.origin,
    target: JSON.parse(row.target_json),
    field: row.field ?? null,
    newValue: JSON.parse(row.new_value_json),
    baseline: row.baseline_json === null || row.baseline_json === undefined ? null : JSON.parse(row.baseline_json),
    reason: row.reason,
    evidence: JSON.parse(row.evidence_json),
    agentLabel: row.agent_label ?? null,
    dedupeKey: row.dedupe_key,
    idempotencyKey: row.idempotency_key ?? null,
    legacyIntakeId: row.legacy_intake_id ?? null,
    createdAt: row.created_at,
    updatedAt: row.updated_at,
    replay,
  };
}

function recordFromPrepared(prepared) {
  return {
    id: prepared.itemId,
    status: 'pending',
    version: 0,
    kind: prepared.kind,
    origin: prepared.origin,
    target: prepared.target,
    field: prepared.field,
    newValue: prepared.newValue,
    baseline: prepared.baseline,
    reason: prepared.reason,
    evidence: prepared.evidence,
    agentLabel: prepared.agentLabel,
    dedupeKey: prepared.dedupeKey,
    idempotencyKey: prepared.idempotencyKey,
    legacyIntakeId: prepared.legacyIntakeId,
    createdAt: prepared.createdAt,
    updatedAt: prepared.createdAt,
    replay: false,
  };
}

function conflict(status, code, message, extra) {
  return new ContributionError(status, code, message, extra);
}

// Resolve a UNIQUE failure into either an idempotent replay, an idempotency
// conflict (same key, different content) or a duplicate-content conflict.
async function resolveWriteConflict(db, prepared) {
  const replay = await checkReplay(db, prepared);
  if (replay) return replay;
  const live = await dbFirst(
    db, "SELECT id, origin, legacy_intake_id FROM contribution_items WHERE dedupe_key = ? AND status IN ('pending', 'advised') LIMIT 1",
    [prepared.dedupeKey],
  );
  if (live) throw conflict(409, 'duplicate', '已存在相同内容的待审贡献', receiptIds(live));
  if (await hasLegacyTable(db)) {
    const legacy = await dbFirst(
      db, "SELECT * FROM public_intake_proposals WHERE dedupe_key = ? AND status = 'pending' LIMIT 1",
      [prepared.dedupeKey],
    );
    if (legacy) throw conflict(409, 'duplicate', '已存在相同内容的待审贡献', { existingId: `q-${legacy.id}`, publicReceiptId: legacy.id });
  }
  return null;
}

async function enqueuePrepared(db, prepared) {
  requireDb(db);
  // Pre-check idempotency/dedupe so the happy path never relies on unique
  // violations, and so replays/conflicts are resolved deterministically.
  const existingReplay = await checkReplay(db, prepared);
  if (existingReplay) return existingReplay;

  const now = prepared.createdAt;
  const statements = [
    // Insert-only snapshot. A conflict means this exact (username,email) pair was
    // already recorded; IGNORE keeps the first snapshot byte-for-byte (no
    // later submission can rewrite an earlier proposal's author).
    db.prepare(`INSERT OR IGNORE INTO contribution_contacts(subject_id, username, email, email_domain, created_at)
      VALUES(?, ?, ?, ?, ?)`)
      .bind(prepared.subjectId, prepared.contact.username, prepared.contact.email, prepared.emailDomain, now),
  ];
  if (prepared.origin === 'public-intake') {
    // 009 legacy row stays the public receipt/ledger; no UA is ever stored.
    const subjectHash = (await sha256Hex(
      `${prepared.target.year}|${prepared.target.level}|${prepared.target.province}|${prepared.target.featureId}`,
    )).slice(0, 32).padEnd(32, '0');
    statements.push(
      db.prepare(`INSERT INTO public_intake_proposals(
        id, dedupe_key, idempotency_key, subject_hash, agent_label, agent_ua, year, level, province,
        feature_id, field, new_value, reason, evidence_json, baseline_json, status, created_at
      ) VALUES(?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'pending', ?)`)
        .bind(
          prepared.intakeId, prepared.dedupeKey, prepared.idempotencyKey, subjectHash,
          prepared.agentLabel, prepared.target.year, prepared.target.level, prepared.target.province,
          prepared.target.featureId, prepared.field, prepared.newValue, prepared.reason,
          JSON.stringify(prepared.evidence), prepared.createdAt,
        ),
    );
  }
  statements.push(
    db.prepare(`INSERT INTO contribution_items(
      id, kind, origin, subject_id, legacy_intake_id, target_json, field, new_value_json, reason,
      evidence_json, baseline_json, dedupe_key, idempotency_key, content_hash, status, version,
      created_at, updated_at
    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)`)
      .bind(
        prepared.itemId, prepared.kind, prepared.origin, prepared.subjectId, prepared.legacyIntakeId,
        JSON.stringify(prepared.target), prepared.field, JSON.stringify(prepared.newValue), prepared.reason,
        JSON.stringify(prepared.evidence),
        prepared.baseline === null ? null : JSON.stringify(prepared.baseline),
        prepared.dedupeKey, prepared.idempotencyKey, prepared.contentHash, prepared.createdAt, prepared.createdAt,
      ),
  );
  try {
    await runAtomic(db, statements);
  } catch (error) {
    if (isUniqueError(error)) {
      const resolved = await resolveWriteConflict(db, prepared);
      if (resolved) return resolved;
      throw conflict(409, 'duplicate', '已存在相同内容的待审贡献');
    }
    throw mapDbError(error);
  }
  return recordFromPrepared(prepared);
}

function receiptIds(row) {
  return {
    existingId: row.id,
    publicReceiptId: row.origin === 'public-intake' ? row.legacy_intake_id : null,
  };
}

async function checkReplay(db, prepared) {
  if (!prepared.idempotencyKey) return null;
  const existing = await dbFirst(
    db, 'SELECT * FROM contribution_items WHERE idempotency_key = ? LIMIT 1', [prepared.idempotencyKey],
  );
  if (existing) {
    let matches = existing.content_hash === prepared.contentHash;
    // Earlier 010 public rows have a private contact snapshot and store the
    // agent label in 009. Both must match before the old digest can be reused.
    if (!matches && existing.origin === 'public-intake' && prepared.origin === existing.origin
      && existing.subject_id === prepared.subjectId && existing.dedupe_key === prepared.dedupeKey
      && (!prepared.requestedLegacyIntakeId || prepared.requestedLegacyIntakeId === existing.legacy_intake_id)
      && existing.content_hash === await sha256Hex(stableStringify(prepared.content))) {
      const ledger = await dbFirst(db, 'SELECT agent_label FROM public_intake_proposals WHERE id = ?',
        [existing.legacy_intake_id]);
      matches = Boolean(ledger) && (ledger.agent_label ?? null) === prepared.agentLabel;
    }
    if (!matches || existing.subject_id !== prepared.subjectId || existing.origin !== prepared.origin) {
      throw conflict(409, 'idempotency_conflict', '同一幂等键不能提交不同内容', receiptIds(existing));
    }
    return recordFromRow({ ...existing, agent_label: prepared.agentLabel }, true);
  }
  if (await hasLegacyTable(db)) {
    const legacy = await dbFirst(db, 'SELECT id FROM public_intake_proposals WHERE idempotency_key = ? LIMIT 1',
      [prepared.idempotencyKey]);
    // A historical 009 row has no contact snapshot. Keep its receipt and key
    // reserved, since we cannot verify that this request is the same submission.
    if (legacy) {
      throw conflict(409, 'idempotency_conflict', '该幂等键已用于历史投稿', {
        existingId: `q-${legacy.id}`, publicReceiptId: legacy.id,
      });
    }
  }
  return null;
}

/**
 * Validate + atomically enqueue one contribution (contact + item, plus the 009
 * ledger row for public-intake) in a single D1 batch. Returns the created (or
 * replayed) record; never exposes the contact and never half-writes.
 */
export async function enqueueContribution(db, input) {
  // Validate before touching storage so malformed input is always 400 even
  // when the DB binding is missing.
  const prepared = await prepareContribution(input);
  requireDb(db);
  return await enqueuePrepared(db, prepared);
}

// ---- legacy 009 bridge -----------------------------------------------------

const ITEM_COLUMNS = `i.id AS row_id, i.kind AS kind, i.origin AS origin, i.subject_id AS subject_id,
  i.legacy_intake_id AS legacy_intake_id, i.target_json AS target_json, i.field AS field,
  i.new_value_json AS new_value_json, i.reason AS reason, i.evidence_json AS evidence_json,
  i.baseline_json AS baseline_json, i.dedupe_key AS dedupe_key, i.idempotency_key AS idempotency_key,
  i.content_hash AS content_hash, i.status AS status, i.version AS version,
  i.created_at AS created_at, i.updated_at AS updated_at,
  (SELECT COUNT(*) FROM contribution_advices a WHERE a.item_id = i.id) AS advice_count,
  (SELECT COUNT(*) FROM contribution_decisions d WHERE d.item_id = i.id) AS decision_count,
  0 AS is_legacy`;

const LEGACY_COLUMNS = `('q-' || p.id) AS row_id, 'attribute' AS kind, 'public-intake' AS origin,
  '00000000000000000000000000000000' AS subject_id, p.id AS legacy_intake_id,
  json_object('year', p.year, 'level', p.level, 'province', p.province, 'featureId', p.feature_id) AS target_json,
  p.field AS field, json_quote(p.new_value) AS new_value_json, p.reason AS reason,
  p.evidence_json AS evidence_json, p.baseline_json AS baseline_json, p.dedupe_key AS dedupe_key,
  p.idempotency_key AS idempotency_key, p.dedupe_key AS content_hash,
  CASE p.status WHEN 'triaged' THEN 'advised' WHEN 'adopted' THEN 'approved' ELSE p.status END AS status,
  0 AS version, p.created_at AS created_at, COALESCE(p.updated_at, p.created_at) AS updated_at,
  0 AS advice_count, 0 AS decision_count, 1 AS is_legacy`;

const LEGACY_FROM = `public_intake_proposals p
  WHERE NOT EXISTS (SELECT 1 FROM contribution_items ci WHERE ci.legacy_intake_id = p.id)`;

function legacySyntheticRow(p) {
  return {
    row_id: `q-${p.id}`,
    kind: 'attribute',
    origin: 'public-intake',
    subject_id: '00000000000000000000000000000000',
    legacy_intake_id: p.id,
    target_json: JSON.stringify({
      year: p.year, level: p.level, province: p.province, featureId: p.feature_id,
    }),
    field: p.field,
    new_value_json: JSON.stringify(p.new_value),
    reason: p.reason,
    evidence_json: p.evidence_json,
    baseline_json: p.baseline_json ?? null,
    dedupe_key: p.dedupe_key,
    idempotency_key: p.idempotency_key ?? null,
    content_hash: p.dedupe_key,
    status: LEGACY_PUBLIC_STATUS[p.status] || 'pending',
    version: 0,
    created_at: p.created_at,
    updated_at: p.updated_at ?? p.created_at,
    advice_count: 0,
    decision_count: 0,
    is_legacy: 1,
  };
}

function legacyImportStatement(db, p) {
  const subject = '00000000000000000000000000000000';
  return db.prepare(`INSERT OR IGNORE INTO contribution_items(
    id, kind, origin, subject_id, legacy_intake_id, target_json, field, new_value_json, reason,
    evidence_json, baseline_json, dedupe_key, idempotency_key, content_hash, status, version,
    created_at, updated_at
  ) VALUES(?, 'attribute', 'public-intake', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)`)
    .bind(
      `q-${p.id}`, subject, p.id,
      JSON.stringify({
        year: p.year, level: p.level, province: p.province, featureId: p.feature_id,
      }),
      p.field, JSON.stringify(p.new_value), p.reason, p.evidence_json,
      p.baseline_json ?? null, p.dedupe_key, p.idempotency_key ?? null, p.dedupe_key,
      LEGACY_PUBLIC_STATUS[p.status] || 'pending',
      p.created_at, p.updated_at ?? p.created_at,
    );
}

async function findItem(db, id) {
  if (typeof id !== 'string' || !ID_RE.test(id)) return null;
  const row = await dbFirst(db, `SELECT ${ITEM_COLUMNS} FROM contribution_items i WHERE i.id = ? LIMIT 1`, [id]);
  if (row) return { row, legacyRow: null };
  if (id.startsWith('q-') && (await hasLegacyTable(db))) {
    const p = await dbFirst(db, 'SELECT * FROM public_intake_proposals WHERE id = ? LIMIT 1', [id.slice(2)]);
    if (p) return { row: legacySyntheticRow(p), legacyRow: p };
  }
  return null;
}

function viewItem(row, { redact = false } = {}) {
  const baseline = row.baseline_json === null || row.baseline_json === undefined
    ? null : JSON.parse(row.baseline_json);
  const item = {
    id: row.row_id,
    kind: row.kind,
    origin: row.origin,
    status: row.status,
    version: Number(row.version),
    target: JSON.parse(row.target_json),
    field: row.field ?? null,
    newValue: JSON.parse(row.new_value_json),
    baseline,
    // Explicit: a null baseline is NEVER a verified baseline. Nothing here
    // claims independent verification of the old value.
    baselineVerified: baseline !== null,
    reason: row.reason,
    evidence: JSON.parse(row.evidence_json),
    adviceCount: Number(row.advice_count || 0),
    decisionCount: Number(row.decision_count || 0),
    legacy: Boolean(row.is_legacy),
    legacyIntakeId: row.legacy_intake_id ?? null,
    createdAt: row.created_at,
    updatedAt: row.updated_at,
  };
  return redact ? redactEmails(item) : item;
}

function viewAdvice(row, { redact = false } = {}) {
  const advice = {
    id: Number(row.id),
    advice: row.advice,
    confidence: Number(row.confidence),
    rationale: row.rationale,
    evidence: JSON.parse(row.evidence_json),
    agentLabel: row.agent_label ?? null,
    createdAt: row.created_at,
  };
  return redact ? redactEmails(advice) : advice;
}

function viewDecision(row, { redact = false } = {}) {
  const decision = {
    id: Number(row.id),
    actorRole: row.actor_role,
    decision: row.decision,
    expectedVersion: Number(row.expected_version),
    previousStatus: row.previous_status,
    newStatus: row.new_status,
    reason: row.reason,
    createdAt: row.created_at,
  };
  return redact ? redactEmails(decision) : decision;
}

// ---- pagination ------------------------------------------------------------

function encodeCursor(createdAt, id) {
  const raw = `${createdAt}\n${id}`;
  let binary = '';
  for (let i = 0; i < raw.length; i += 1) binary += String.fromCharCode(raw.charCodeAt(i));
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function decodeCursor(cursor) {
  if (typeof cursor !== 'string' || !/^[A-Za-z0-9_-]{1,512}$/.test(cursor)) {
    fail(400, 'invalid_cursor', 'cursor 无效');
  }
  let raw;
  try {
    const b64 = cursor.replace(/-/g, '+').replace(/_/g, '/');
    raw = atob(b64 + '='.repeat((4 - (b64.length % 4)) % 4));
  } catch {
    fail(400, 'invalid_cursor', 'cursor 无效');
  }
  const idx = raw.indexOf('\n');
  if (idx <= 0) fail(400, 'invalid_cursor', 'cursor 无效');
  const createdAt = raw.slice(0, idx);
  const id = raw.slice(idx + 1);
  if (!/^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+Z$/.test(createdAt) || !ID_RE.test(id)) {
    fail(400, 'invalid_cursor', 'cursor 无效');
  }
  return { createdAt, id };
}

// ---- review API handlers ---------------------------------------------------

function parseId(raw) {
  if (typeof raw !== 'string' || !ID_RE.test(raw)) fail(400, 'invalid_id', '条目 ID 无效');
  return raw;
}

async function requireRole(request, env, role) {
  let allowed = false;
  try {
    allowed = await hasReviewAccess(request, env, role);
  } catch {
    allowed = false;
  }
  if (!allowed) {
    // Missing/invalid/absent dedicated bearer credential: forbidden. The
    // shared worker route contract (and existing protected mounts) answer 403
    // so an unauthenticated caller or the other role's token can never learn
    // whether a record exists.
    fail(403, 'review_auth_required', role === 'admin' ? '需要管理员凭据' : '需要审核 Agent 凭据');
  }
}

async function listQueue(db, url, { agent }) {
  const params = url.searchParams;
  for (const key of params.keys()) {
    if (!['status', 'kind', 'limit', 'cursor'].includes(key)) fail(400, 'invalid_query', `未知参数 ${key}`);
    if (params.getAll(key).length !== 1) fail(400, 'invalid_query', `参数 ${key} 重复`);
  }
  const status = params.has('status') ? params.get('status') : 'pending';
  if (!REVIEW_STATUSES.has(status)) fail(400, 'invalid_status', 'status 无效');
  const kind = params.has('kind') ? params.get('kind') : null;
  if (kind !== null && !KINDS.has(kind)) fail(400, 'invalid_kind', 'kind 无效');
  let limit = 20;
  if (params.has('limit')) {
    const raw = params.get('limit');
    if (!/^[0-9]{1,3}$/.test(raw) || Number(raw) < 1 || Number(raw) > 50) {
      fail(400, 'invalid_limit', 'limit 必须是 1 至 50 的整数');
    }
    limit = Number(raw);
  }
  const cursor = params.has('cursor') ? decodeCursor(params.get('cursor')) : null;
  const legacy = await hasLegacyTable(db);
  const branches = [
    { sql: `SELECT ${ITEM_COLUMNS} FROM contribution_items i`, alias: 'i' },
  ];
  if (legacy) branches.push({ sql: `SELECT ${LEGACY_COLUMNS} FROM ${LEGACY_FROM}`, alias: 'p' });

  const where = [];
  const args = [];
  if (status !== 'all') {
    where.push('t.status = ?');
    args.push(status);
  }
  if (kind !== null) {
    where.push('t.kind = ?');
    args.push(kind);
  }
  if (cursor) {
    where.push('(t.created_at < ? OR (t.created_at = ? AND t.row_id < ?))');
    args.push(cursor.createdAt, cursor.createdAt, cursor.id);
  }
  const sql = `SELECT * FROM (${branches.map((b) => b.sql).join(' UNION ALL ')}) t
    ${where.length ? `WHERE ${where.join(' AND ')}` : ''}
    ORDER BY t.created_at DESC, t.row_id DESC LIMIT ?`;
  args.push(limit + 1);
  let rows;
  try {
    rows = await dbAll(db, sql, args);
  } catch (error) {
    throw mapDbError(error);
  }
  const hasMore = rows.length > limit;
  const page = rows.slice(0, limit);
  // Item fields are always email-redacted in list/detail payloads; the single
  // audited contact endpoint is the only place a raw email may appear.
  const items = page.map((row) => viewItem(row, { redact: true }));
  const last = page[page.length - 1];
  return {
    items,
    nextCursor: hasMore && last ? encodeCursor(last.created_at, last.row_id) : null,
  };
}

async function contactForSubject(db, subjectId) {
  if (typeof subjectId !== 'string' || subjectId.length !== 32) return null;
  if (subjectId === '00000000000000000000000000000000') return null;
  try {
    return await dbFirst(db, 'SELECT subject_id, username, email, email_domain FROM contribution_contacts WHERE subject_id = ? LIMIT 1', [subjectId]);
  } catch (error) {
    if (/no such table/i.test(String(error?.message ?? error))) return null;
    throw error;
  }
}

function rejectEmailLeak(value, email, code) {
  if (!email) return;
  let probe;
  try { probe = typeof value === 'string' ? value : JSON.stringify(value); } catch { probe = ''; }
  if (typeof probe === 'string' && probe.toLowerCase().includes(email.toLowerCase())) {
    fail(400, code || 'contact_leak', '内容不得包含提交人联系方式');
  }
}

async function detailHandler(db, id, { admin }) {
  const found = await findItem(db, id);
  if (!found) fail(404, 'not_found', '贡献条目不存在');
  const advices = await dbAll(
    db, `SELECT id, advice, confidence, rationale, evidence_json, agent_label, created_at
         FROM contribution_advices WHERE item_id = ? ORDER BY id ASC`, [found.row.row_id],
  );
  const item = viewItem(found.row, { redact: true });
  const contact = found.legacyRow
    ? null
    : await contactForSubject(db, found.row.subject_id);
  if (!admin) {
    return {
      item,
      advices: advices.map((row) => viewAdvice(row, { redact: true })),
    };
  }
  const decisions = await dbAll(
    db, `SELECT id, actor_role, decision, expected_version, previous_status, new_status, reason, created_at
         FROM contribution_decisions WHERE item_id = ? ORDER BY id ASC`, [found.row.row_id],
  );
  return {
    item,
    advices: advices.map((row) => viewAdvice(row, { redact: true })),
    decisions: decisions.map((row) => viewDecision(row, { redact: true })),
    contactStatus: contact ? 'present' : 'missing',
  };
}

async function contactHandler(db, id, env) {
  requireDb(db);
  const found = await findItem(db, id);
  if (!found) fail(404, 'not_found', '贡献条目不存在');
  if (found.legacyRow) return { contact: null, contactStatus: 'missing' };
  const contact = await contactForSubject(db, found.row.subject_id);
  if (!contact) return { contact: null, contactStatus: 'missing' };
  // Audited read: record the access, never the value.
  const now = new Date().toISOString();
  try {
    await db.prepare(`INSERT INTO contribution_contact_access(subject_id, actor_role, reason_code, created_at)
      VALUES(?, 'admin', 'admin_contact_read', ?)`).bind(contact.subject_id, now).run();
  } catch (error) {
    if (!/no such table/i.test(String(error?.message ?? error))) throw mapDbError(error);
  }
  return {
    // Self-reported contact only: never treat an email as a verified real
    // identity. `verified` stays false until a separate verification flow exists.
    contact: { username: contact.username, email: contact.email, verified: false },
    contactStatus: 'present',
  };
}

async function decisionHandler(request, env, db, id) {
  const body = await readJsonObject(request, 16 * 1024);
  assertKeys(body, ['decision', 'version', 'reason'], ['decision', 'version', 'reason']);
  const decision = body.decision;
  if (typeof decision !== 'string' || !DECISIONS.has(decision)) {
    fail(400, 'invalid_decision', 'decision 必须是 approve、reject 或 revert');
  }
  if (!Number.isSafeInteger(body.version) || body.version < 0) {
    fail(400, 'invalid_version', 'version 必须是非负整数');
  }
  const reason = text(body.reason, { min: 1, max: 1000, label: 'reason', multiline: true });
  const expectedVersion = body.version;
  const found = await findItem(db, id);
  if (!found) fail(404, 'not_found', '贡献条目不存在');
  const row = found.row;
  // Self-review is NEVER inferred from a client-supplied header: a caller could
  // forge it in either direction. Admin and agent are separate server-held
  // credentials that carry no submitter identity, so the authoritative controls
  // are the DB CHECK(actor_self = 0) plus the audited contact-read endpoint.
  const contact = found.legacyRow ? null : await contactForSubject(db, row.subject_id);
  rejectEmailLeak(reason, contact?.email || null);
  const currentVersion = Number(row.version);
  const currentStatus = row.status;
  if (currentVersion !== expectedVersion) {
    throw conflict(409, 'version_conflict', '条目状态已变化，请刷新后重试', { currentVersion, currentStatus });
  }
  const pendingLike = currentStatus === 'pending' || currentStatus === 'advised';
  const closed = currentStatus === 'approved' || currentStatus === 'rejected';
  const legal = decision === 'revert' ? closed : pendingLike;
  if (!legal) {
    throw conflict(409, 'transition_conflict', '当前状态不允许该决定', { currentVersion, currentStatus });
  }
  const newStatus = STATUS_AFTER[decision];
  const now = new Date().toISOString();
  const statements = [];
  if (found.legacyRow) statements.push(legacyImportStatement(db, found.legacyRow));
  statements.push(
    db.prepare(`INSERT INTO contribution_decisions(
      item_id, actor_role, actor_self, decision, expected_version, previous_status, new_status, reason, created_at
    ) VALUES(?, 'admin', 0, ?, ?, ?, ?, ?, ?)`)
      .bind(row.row_id, decision, expectedVersion, currentStatus, newStatus, reason, now),
  );
  // One-way mirror into the legacy 009 receipt row, kept in the same batch so
  // a decision and its receipt can never diverge. Never downgrades 'adopted'
  // and never claims adoption from a review approval ('approved' -> triaged).
  const legacyId = row.legacy_intake_id || null;
  if (legacyId && await hasLegacyTable(db)) {
    const legacyStatus = newStatus === 'approved' ? 'triaged' : newStatus;
    statements.push(
      db.prepare(`UPDATE public_intake_proposals
        SET status = ?, triage_note = ?, updated_at = ?
        WHERE id = ? AND status <> 'adopted'`)
        .bind(legacyStatus, reason, now, legacyId),
    );
  }
  try {
    await runAtomic(db, statements);
  } catch (error) {
    if (isUniqueError(error)) {
      throw conflict(409, 'live_duplicate_conflict', '存在相同内容的新待审记录，无法恢复该条', {
        currentVersion, currentStatus,
      });
    }
    if (error instanceof ContributionError) throw error;
    throw mapDbError(error);
  }
  const fresh = await findItem(db, row.row_id);
  return { item: viewItem(fresh.row, { redact: true }) };
}

async function adviceHandler(request, env, db, id) {
  const body = await readJsonObject(request, 32 * 1024);
  assertKeys(body, ['advice', 'confidence', 'rationale', 'evidence'], ['advice', 'confidence', 'rationale']);
  const advice = body.advice;
  if (typeof advice !== 'string' || !ADVICE_VALUES.has(advice)) {
    fail(400, 'invalid_advice', 'advice 必须是 support、oppose 或 insufficient');
  }
  if (typeof body.confidence !== 'number' || !Number.isFinite(body.confidence)
    || body.confidence < 0 || body.confidence > 1) {
    fail(400, 'invalid_confidence', 'confidence 必须是 0 至 1 之间的数字');
  }
  const confidence = body.confidence;
  const rationale = text(body.rationale, { min: 1, max: 4000, label: 'rationale', multiline: true });
  const evidence = body.evidence === undefined ? [] : validateEvidence(body.evidence, { origin: 'editor', min: 0 });
  const agentLabel = validateAgentLabel(request.headers.get('X-Agent-Label') || null);

  const found = await findItem(db, id);
  if (!found) fail(404, 'not_found', '贡献条目不存在');
  const row = found.row;
  if (row.status !== 'pending' && row.status !== 'advised') {
    throw conflict(409, 'state_conflict', '该条目已结束审核，不能追加建议', {
      currentVersion: Number(row.version), currentStatus: row.status,
    });
  }
  const contact = found.legacyRow ? null : await contactForSubject(db, row.subject_id);
  rejectEmailLeak(rationale, contact?.email || null);
  rejectEmailLeak(evidence, contact?.email || null);

  const now = new Date().toISOString();
  const statements = [];
  if (found.legacyRow) statements.push(legacyImportStatement(db, found.legacyRow));
  statements.push(
    db.prepare(`INSERT INTO contribution_advices(item_id, advice, confidence, rationale, evidence_json, agent_label, created_at)
      VALUES(?, ?, ?, ?, ?, ?, ?)`)
      .bind(row.row_id, advice, confidence, rationale, JSON.stringify(evidence), agentLabel, now),
  );
  try {
    await runAtomic(db, statements);
  } catch (error) {
    if (error instanceof ContributionError) throw error;
    throw mapDbError(error);
  }
  const stored = await dbFirst(
    db, `SELECT id, advice, confidence, rationale, evidence_json, agent_label, created_at
         FROM contribution_advices WHERE item_id = ? ORDER BY id DESC LIMIT 1`, [row.row_id],
  );
  const fresh = await findItem(db, row.row_id);
  return { advice: viewAdvice(stored, { redact: true }), item: viewItem(fresh.row, { redact: true }) };
}

/**
 * Handle the private contribution review routes. Returns null when the path is
 * not owned here (so worker.mjs can keep its existing dispatch untouched).
 */
export async function handleContributionReview(request, env = {}) {
  let url;
  try {
    url = new URL(request.url);
  } catch {
    return null;
  }
  const path = url.pathname.replace(/\/+$/, '') || '/';
  const isAdmin = path === ADMIN_PREFIX || path.startsWith(`${ADMIN_PREFIX}/`);
  const isAgent = path === AGENT_PREFIX || path.startsWith(`${AGENT_PREFIX}/`);
  if (!isAdmin && !isAgent) return null;
  const base = isAdmin ? ADMIN_PREFIX : AGENT_PREFIX;
  const rest = path.slice(base.length);
  const method = String(request.method || 'GET').toUpperCase();
  try {
    await requireRole(request, env, isAdmin ? 'admin' : 'agent');
    const db = env?.DB;
    requireDb(db);

    if (rest === '') {
      if (method !== 'GET') return jsonResponse({ error: '仅支持 GET 请求', code: 'method_not_allowed' }, 405, { Allow: 'GET' });
      return jsonResponse(await listQueue(db, url, { agent: isAgent }));
    }
    const parts = rest.split('/').filter(Boolean);
    if (parts.length === 1) {
      if (method !== 'GET') return jsonResponse({ error: '仅支持 GET 请求', code: 'method_not_allowed' }, 405, { Allow: 'GET' });
      return jsonResponse(await detailHandler(db, parseId(parts[0]), { admin: isAdmin }));
    }
    if (parts.length === 2 && parts[1] === 'contact') {
      if (!isAdmin) fail(403, 'admin_only', '仅管理员可读取联系人');
      if (method !== 'GET') return jsonResponse({ error: '仅支持 GET 请求', code: 'method_not_allowed' }, 405, { Allow: 'GET' });
      return jsonResponse(await contactHandler(db, parseId(parts[0]), env));
    }
    if (parts.length === 2 && parts[1] === 'decision') {
      if (!isAdmin) fail(403, 'advice_only', 'Agent 只能提交建议，不能做出决定');
      if (method !== 'POST') return jsonResponse({ error: '仅支持 POST 请求', code: 'method_not_allowed' }, 405, { Allow: 'POST' });
      return jsonResponse(await decisionHandler(request, env, db, parseId(parts[0])));
    }
    if (parts.length === 2 && parts[1] === 'advice') {
      if (!isAgent) fail(403, 'admin_route_conflict', '建议须通过 Agent 审核队列提交');
      if (method !== 'POST') return jsonResponse({ error: '仅支持 POST 请求', code: 'method_not_allowed' }, 405, { Allow: 'POST' });
      return jsonResponse(await adviceHandler(request, env, db, parseId(parts[0])), 201);
    }
    return jsonResponse({ error: '接口不存在', code: 'not_found' }, 404);
  } catch (error) {
    if (error instanceof ContributionError) {
      return errorResponse(error.status, error.code, error.message, error);
    }
    if (/no such table|no such column/i.test(String(error?.message ?? error))) {
      return errorResponse(503, 'review_unavailable', '贡献审核服务尚未初始化');
    }
    return errorResponse(503, 'review_unavailable', '贡献审核服务暂不可用');
  }
}

export { PUBLIC_STATUS as INTERNAL_TO_PUBLIC_STATUS };
