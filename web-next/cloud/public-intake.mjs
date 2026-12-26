// Anonymous public-intake contribution API (v1) — thin public surface over the
// unified 010 contribution queue (see contribution-review.mjs).
//
// Routes:
//   POST /api/v1/contributions           create (pending only)
//   GET  /api/v1/contributions           mask-only list
//   GET  /api/v1/contributions/{id}      mask-only receipt (status lookup)
//
// Public contract:
//   * Top-level `username` and `email` are REQUIRED on POST (validated by the
//     shared guest-access readContact()); they are stored only in the private
//     contribution_contacts table and NEVER returned by any public route.
//   * New submissions are written atomically (contact + 010 queue item + 009
//     ledger row in one D1 batch). The 009 table keeps serving as the public
//     receipt/list; its status is mirrored from human decisions (approved maps
//     to 'triaged', never 'adopted' — adoption only happens on real publish).
//   * No User-Agent / IP is stored (the 009 agent_ua column is always NULL).
//   * Every accepted submission is pending and inert: it never touches
//     web_proposals, reviewed_attribute_patches, topology_features or any
//     published data.
//   * Same Idempotency-Key + same content replays (200); same key + different
//     content is 409 idempotency_conflict; identical live content is 409
//     duplicate with existingId.
import { sanitizePublicMessage } from './public-errors.mjs';
import {
  enqueueContribution, ContributionError, INTERNAL_TO_PUBLIC_STATUS,
} from './contribution-review.mjs';

const PATH_PREFIX = '/api/v1/contributions';
const SCHEMA = 'ctamap.contribution.v1';
const MAX_REQUEST_BYTES = 64 * 1024;
const MAX_AGENT_PART = 100;
const MAX_AGENT_LABEL = 200;
const MAX_IDEMPOTENCY_KEY = 128;
// Strict editor queue id: lowercase `q-` + canonical UUIDv4 text. Only this
// shape reaches the editor receipt read; bare UUIDs keep the legacy 009 path.
const Q_UUID_RE = /^q-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
// Any email-shaped token is masked before it is echoed publicly (reason,
// newValue, agent label), so a submitter's email can never surface on the
// anonymous v1 contributions surface.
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

const JSON_HEADERS = {
  'Content-Type': 'application/json; charset=utf-8',
  'Cache-Control': 'no-store',
  'X-Content-Type-Options': 'nosniff',
};

class IntakeError extends Error {
  constructor(status, code, message, extra = null) {
    super(message);
    this.name = 'IntakeError';
    this.status = status;
    this.code = code;
    if (extra && typeof extra === 'object') Object.assign(this, extra);
  }
}

function fail(status, code, message, extra = null) {
  throw new IntakeError(status, code, message, extra);
}

function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function jsonResponse(body, status = 200, extra = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...JSON_HEADERS, ...extra },
  });
}

function sanitizeMessage(text, fallback) {
  try {
    return sanitizePublicMessage(text, fallback);
  } catch {
    return fallback;
  }
}

function errorResponse(status, code, message, extra = null) {
  return jsonResponse({
    error: sanitizeMessage(message, '贡献提交服务暂不可用'),
    code,
    ...(extra || {}),
  }, status);
}

function optionalString(raw, { max, label, code = 'invalid_field' }) {
  if (raw === undefined || raw === null) return null;
  if (typeof raw !== 'string') fail(400, code, `${label} 必须是字符串`);
  const value = raw.trim();
  if (!value) return null;
  if (value.length > max) fail(400, code, `${label} 超过 ${max} 字符`);
  if (/[\x00-\x1f\x7f]/.test(value)) fail(400, code, `${label} 含无效控制字符`);
  return value;
}

function validateAgent(raw) {
  if (raw === undefined || raw === null) return null;
  if (!isObject(raw)) fail(400, 'invalid_agent', 'agent 必须是对象');
  const name = optionalString(raw.name, { max: MAX_AGENT_PART, label: 'agent.name', code: 'invalid_agent' });
  const model = optionalString(raw.model, { max: MAX_AGENT_PART, label: 'agent.model', code: 'invalid_agent' });
  const version = optionalString(raw.version, { max: MAX_AGENT_PART, label: 'agent.version', code: 'invalid_agent' });
  const parts = [];
  if (name) parts.push(name);
  if (model) parts.push(`(${model})`);
  if (version) parts.push(version);
  const label = parts.join(' ').trim();
  if (!label) return null;
  if (label.length > MAX_AGENT_LABEL) fail(400, 'invalid_agent', `agent 组合标签超过 ${MAX_AGENT_LABEL} 字符`);
  return label;
}

async function readJsonBody(request) {
  const declared = request.headers.get('content-length');
  if (typeof declared === 'string' && /^[0-9]+$/.test(declared.trim())
    && Number(declared.trim()) > MAX_REQUEST_BYTES) {
    fail(413, 'payload_too_large', '请求体超过 64KB');
  }
  if (!request.body) fail(400, 'invalid_body', '缺少请求体');
  let buffer;
  try {
    buffer = await request.arrayBuffer();
  } catch {
    fail(400, 'invalid_body', '请求体不可读');
  }
  const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  if (bytes.byteLength > MAX_REQUEST_BYTES) fail(413, 'payload_too_large', '请求体超过 64KB');
  if (bytes.byteLength === 0) fail(400, 'invalid_body', '缺少请求体');
  let text;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch {
    fail(400, 'invalid_body', '请求体编码无效');
  }
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    fail(400, 'invalid_body', '请求体不是有效 JSON');
  }
  if (!isObject(data)) fail(400, 'invalid_body', '请求体必须是 JSON 对象');
  return data;
}

function publicStatus(internalStatus) {
  return INTERNAL_TO_PUBLIC_STATUS[internalStatus] || 'pending';
}

// Masked public projection. Contact (username/email), evidence internals,
// dedupe/idempotency keys and reviewer metadata never leave the server here.
function publicView(row) {
  return {
    id: row.id,
    status: row.status,
    field: row.field,
    target: {
      year: row.year,
      level: row.level,
      province: row.province,
      featureId: row.feature_id,
    },
    newValue: row.new_value,
    reason: row.reason,
    agent: row.agent_label || null,
    createdAt: row.created_at,
  };
}

function publicReceipt(record) {
  return redactEmails({
    id: record.legacyIntakeId || record.id,
    status: publicStatus(record.status),
    field: record.field,
    target: record.target,
    newValue: record.newValue,
    reason: record.reason,
    agent: record.agentLabel || null,
    createdAt: record.createdAt,
  });
}

function mapContributionError(error) {
  if (!(error instanceof ContributionError)) return null;
  if (error.status === 503) {
    return new IntakeError(503, 'intake_unavailable', '贡献提交库尚未初始化或暂不可用');
  }
  if (error.status === 409 && (error.code === 'duplicate' || error.code === 'idempotency_conflict')) {
    const extra = { existingId: error.publicReceiptId ?? null };
    const message = error.code === 'duplicate' ? '已存在相同内容的待审贡献' : '同一幂等键不能提交不同内容';
    return new IntakeError(409, error.code, message, extra);
  }
  return new IntakeError(error.status, error.code, error.message);
}

async function create(request, env) {
  const contentType = request.headers.get('content-type') || '';
  if (!/^application\/json\b/i.test(contentType.trim())) {
    fail(415, 'unsupported_media_type', '请以 application/json 提交');
  }
  const raw = await readJsonBody(request);
  if (raw.schema !== undefined && raw.schema !== SCHEMA) {
    fail(400, 'invalid_schema', `schema 必须是 ${SCHEMA}`);
  }
  // Legacy free-text contact field is retired: contact is username + email only.
  if (raw.contact !== undefined && raw.contact !== null && raw.contact !== '') {
    fail(400, 'invalid_contact', '请使用 username 和 email 字段提交联系方式');
  }
  if (raw.license !== undefined && raw.license !== null) {
    optionalString(raw.license, { max: 200, label: 'license' });
  }
  if (raw.field !== 'name' && raw.field !== 'code' && raw.field !== 'note') {
    fail(400, 'invalid_field', 'field 必须是 name、code 或 note');
  }
  const agentLabel = validateAgent(raw.agent);
  const idempotencyHeader = request.headers.get('idempotency-key');
  let idempotencyKey = null;
  if (idempotencyHeader !== null) {
    idempotencyKey = idempotencyHeader.trim();
    if (!idempotencyKey || idempotencyKey.length > MAX_IDEMPOTENCY_KEY || /[\x00-\x1f\x7f]/.test(idempotencyKey)) {
      fail(400, 'invalid_idempotency_key', 'Idempotency-Key 必须是 1 至 128 个可见字符');
    }
  }

  const db = env?.DB;
  let record;
  try {
    record = await enqueueContribution(db, {
      kind: 'attribute',
      origin: 'public-intake',
      username: raw.username,
      email: raw.email,
      target: raw.target,
      field: raw.field,
      newValue: raw.newValue,
      reason: raw.reason,
      evidence: raw.evidence,
      baseline: null,
      agentLabel,
      idempotencyKey,
    });
  } catch (error) {
    const mapped = mapContributionError(error);
    if (mapped) throw mapped;
    if (error instanceof IntakeError) throw error;
    if (/no such table|no such column/i.test(String(error?.message ?? error))) {
      fail(503, 'intake_unavailable', '贡献提交库尚未初始化（缺少审核队列表）');
    }
    fail(503, 'intake_unavailable', '贡献提交服务暂不可用');
  }
  const receipt = publicReceipt(record);
  if (record.replay) return { status: 200, body: { ...receipt, idempotentReplay: true } };
  return { status: 201, body: receipt };
}

async function read(request, env) {
  const db = env?.DB;
  if (!db || typeof db.prepare !== 'function') {
    fail(503, 'intake_unavailable', '贡献提交库暂不可用');
  }
  const url = new URL(request.url);
  const segments = url.pathname.replace(/\/+$/, '').split('/');
  const id = segments[segments.length - 1];

  // Editor adapters enqueue through the 010 queue and receive `q-<uuid>`.
  // A strict q-UUID read returns ONLY a minimal status receipt for editor
  // items: never public-intake items, never body/target/reason/evidence,
  // never any contact or review text, and it cannot be enumerated.
  if (Q_UUID_RE.test(id)) {
    let item;
    try {
      item = await db.prepare(`SELECT id, kind, status, version, created_at, updated_at
        FROM contribution_items WHERE id = ? AND origin = 'editor' LIMIT 1`).bind(id).first();
    } catch (error) {
      if (/no such table/i.test(String(error?.message || error))) {
        fail(503, 'intake_unavailable', '贡献提交库尚未初始化（缺少审核队列表）');
      }
      fail(503, 'intake_unavailable', '贡献提交服务暂不可用');
    }
    if (!item) fail(404, 'not_found', '未找到该贡献提案');
    return {
      id: item.id,
      status: item.status,
      kind: item.kind,
      version: Number(item.version),
      createdAt: item.created_at,
      updatedAt: item.updated_at,
    };
  }

  let row;
  try {
    row = await db.prepare('SELECT * FROM public_intake_proposals WHERE id=?').bind(id).first();
  } catch (error) {
    if (/no such table/i.test(String(error?.message || error))) {
      fail(503, 'intake_unavailable', '贡献提交库尚未初始化（缺少 public_intake_proposals 表）');
    }
    fail(503, 'intake_unavailable', '贡献提交服务暂不可用');
  }
  if (!row) fail(404, 'not_found', '未找到该贡献提案');
  return redactEmails(publicView(row));
}

async function list(request, env) {
  const db = env?.DB;
  if (!db || typeof db.prepare !== 'function') {
    fail(503, 'intake_unavailable', '贡献提交库暂不可用');
  }
  const params = new URL(request.url).searchParams;
  let status = 'pending';
  if (params.has('status')) {
    status = params.get('status');
    if (!['pending', 'triaged', 'adopted', 'rejected'].includes(status)) {
      fail(400, 'invalid_status', 'status 必须是 pending、triaged、adopted 或 rejected');
    }
  }
  let limit = 20;
  if (params.has('limit')) {
    const raw = params.get('limit');
    if (!/^[0-9]+$/.test(raw)) fail(400, 'invalid_limit', 'limit 必须是 1 至 50 的整数');
    limit = Number(raw);
    if (!Number.isSafeInteger(limit) || limit < 1 || limit > 50) {
      fail(400, 'invalid_limit', 'limit 必须是 1 至 50 的整数');
    }
  }
  let cursor = null;
  if (params.has('cursor')) {
    const raw = params.get('cursor');
    if (!/^[1-9][0-9]{0,15}$/.test(raw) || !Number.isSafeInteger(Number(raw))) {
      fail(400, 'invalid_cursor', 'cursor 无效');
    }
    cursor = Number(raw);
  }
  for (const key of params.keys()) {
    if (!['status', 'limit', 'cursor'].includes(key)) fail(400, 'invalid_query', `未知参数 ${key}`);
  }
  let rows;
  try {
    const sql = `SELECT rowid AS seq, * FROM public_intake_proposals
      WHERE status=?${cursor === null ? '' : ' AND rowid<?'}
      ORDER BY rowid DESC LIMIT ?`;
    const bind = cursor === null ? [status, limit + 1] : [status, cursor, limit + 1];
    rows = await db.prepare(sql).bind(...bind).all();
  } catch (error) {
    if (/no such table/i.test(String(error?.message || error))) {
      fail(503, 'intake_unavailable', '贡献提交库尚未初始化（缺少 public_intake_proposals 表）');
    }
    fail(503, 'intake_unavailable', '贡献提交服务暂不可用');
  }
  const results = Array.isArray(rows?.results) ? rows.results : [];
  const hasMore = results.length > limit;
  const page = results.slice(0, limit);
  const items = page.map((row) => redactEmails({ ...publicView(row), status: row.status }));
  const last = page[page.length - 1];
  return {
    status,
    limit,
    items,
    nextCursor: hasMore && last ? String(last.seq) : null,
  };
}

export async function handlePublicIntake(request, env) {
  const route = (() => {
    try { return new URL(request.url).pathname.replace(/\/+$/, '') || '/'; } catch { return ''; }
  })();
  if (route !== PATH_PREFIX && !route.startsWith(`${PATH_PREFIX}/`)) return null;
  const method = String(request.method || 'GET').toUpperCase();
  try {
    if (route === PATH_PREFIX) {
      if (method === 'POST') {
        const result = await create(request, env);
        return jsonResponse(result.body, result.status);
      }
      if (method === 'GET') return jsonResponse(await list(request, env));
      return jsonResponse({ error: '仅支持 GET、POST 请求', code: 'method_not_allowed' }, 405, {
        Allow: 'GET, POST, OPTIONS',
      });
    }
    const rest = route.slice(PATH_PREFIX.length + 1);
    if (!/^[A-Za-z0-9_-]{1,64}$/.test(rest)) fail(404, 'not_found', '接口不存在');
    if (method !== 'GET') {
      return jsonResponse({ error: '仅支持 GET 请求', code: 'method_not_allowed' }, 405, {
        Allow: 'GET, OPTIONS',
      });
    }
    return jsonResponse(await read(request, env));
  } catch (error) {
    if (error instanceof IntakeError) {
      return errorResponse(error.status, error.code, error.message, {
        ...(error.existingId !== undefined ? { existingId: error.existingId } : {}),
      });
    }
    return errorResponse(503, 'unavailable', '贡献提交服务暂不可用');
  }
}

export default { handlePublicIntake };
