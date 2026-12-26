// Admin backend API for login-free guest messages and guest private clues.
//
// Mounted by the worker for `/api/admin/messages` and `/api/admin/messages/*`.
// Every request is authorized by the dedicated independent Bearer gate
// `hasReviewAccess(request, env, 'admin')` from ./guest-access.mjs (no cookies,
// no old sessions, no query tokens). Admin-only contact details (username and
// email) are returned here and nowhere else.
//
// Routes:
//   GET  /api/admin/messages?kind=public|private&limit=50&before=<id>
//   POST /api/admin/messages/:id/reply                (:id = public_clues.id or message:<uuid>)
//   POST /api/admin/messages/private/:id/reply        (:id = web_clues.id)
//   POST /api/admin/messages/mail-retry               (drain at most one queued mail)
//
// Replies are idempotent: the same target + Idempotency-Key (or the derived
// sha256(target + body) when no key is supplied) replays the original result
// without creating a second reply or a second mail row. A different body under
// the same explicit key is a 409 conflict.
//
// Public replies become accepted public_clues thread rows. Private replies are
// stored only in guest_clue_replies and are NEVER written to public_clues.

import { hasReviewAccess } from './guest-access.mjs';
import {
  completeGuestReplyMail,
  drainGuestReplyMailSafely,
  prepareGuestReplyMail,
} from './reply-mail.mjs';

const enc = new TextEncoder();
const MAX_BODY_BYTES = 8192;
const MAX_PUBLIC_REPLY = 5000;
const MAX_PRIVATE_REPLY = 2000;
const MAX_IDEMPOTENCY_KEY = 128;
const LIST_DEFAULT = 50;
const LIST_MAX = 100;
const ADMIN_REPLY_AUTHOR = 'CTAmap 管理员';
const MESSAGE_ID_RE = /^message:[0-9a-f-]{36}$/;
const NUMERIC_ID_RE = /^[1-9][0-9]{0,15}$/;
const REPLY_CTRL_RE = /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/;
const INVISIBLE_RE = /[\u200B-\u200F\u202A-\u202E\u2060-\u2064\uFEFF]/;

class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

function jsonResponse(data, status = 200, extra = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'no-store',
      'X-Content-Type-Options': 'nosniff',
      ...extra,
    },
  });
}

function errorJson(status, message, extra = {}) {
  return jsonResponse({ error: message }, status, extra);
}

async function sha256Hex(value) {
  const digest = await crypto.subtle.digest('SHA-256', enc.encode(value));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('');
}

async function allRows(db, sql, params) {
  const result = await db.prepare(sql).bind(...params).all();
  if (Array.isArray(result)) return result;
  return Array.isArray(result?.results) ? result.results : [];
}

async function firstRow(db, sql, params) {
  const row = await db.prepare(sql).bind(...params).first();
  return row ?? null;
}

function isUniqueViolation(error) {
  return /UNIQUE constraint failed/i.test(String(error?.message || error));
}

// ---- Request parsing ------------------------------------------------------

async function readJsonBody(request, maxBytes) {
  const media = (request.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase();
  if (media !== 'application/json') throw new ApiError(415, '仅接受 application/json');
  const declared = request.headers.get('Content-Length');
  if (declared !== null && !/^[0-9]+$/.test(declared.trim())) throw new ApiError(400, '请求体长度无效');
  if (declared !== null && Number(declared.trim()) > maxBytes) throw new ApiError(413, '请求体过大');
  if (!request.body) throw new ApiError(400, '缺少请求体');
  let bytes;
  try {
    const buffer = await request.arrayBuffer();
    bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  } catch {
    throw new ApiError(400, '请求体不可读');
  }
  if (bytes.byteLength > maxBytes) throw new ApiError(413, '请求体过大');
  if (bytes.byteLength === 0) throw new ApiError(400, '缺少请求体');
  let text;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch {
    throw new ApiError(400, '请求体编码无效');
  }
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    throw new ApiError(400, '请求体不是有效 JSON');
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new ApiError(400, '请求体必须为 JSON 对象');
  }
  return data;
}

function cleanReplyBody(raw, max) {
  if (typeof raw !== 'string') throw new ApiError(400, '回复内容无效');
  if (raw.length > max * 4) throw new ApiError(400, '回复内容无效');
  const normalized = raw.replace(/\r\n?/g, '\n').trim();
  if (!normalized) throw new ApiError(400, '回复内容不能为空');
  if (normalized.length > max) throw new ApiError(400, `回复内容不能超过 ${max} 字符`);
  if (REPLY_CTRL_RE.test(normalized) || INVISIBLE_RE.test(normalized)) {
    throw new ApiError(400, '回复内容包含无效字符');
  }
  return normalized;
}

function normalizePublicReplyBody(data) {
  const allowed = new Set(['body', 'idempotencyKey']);
  for (const key of Object.keys(data)) {
    if (!allowed.has(key)) throw new ApiError(400, '请求包含不支持的字段');
  }
  return cleanReplyBody(data.body, MAX_PUBLIC_REPLY);
}

function normalizePrivateReplyBody(data) {
  const allowed = new Set(['body', 'idempotencyKey']);
  for (const key of Object.keys(data)) {
    if (!allowed.has(key)) throw new ApiError(400, '请求包含不支持的字段');
  }
  return cleanReplyBody(data.body, MAX_PRIVATE_REPLY);
}

async function resolveIdempotencyKey(request, body, seed) {
  const header = request.headers.get('Idempotency-Key');
  let candidate = null;
  if (header !== null) candidate = header;
  else if (body.idempotencyKey !== undefined) candidate = body.idempotencyKey;
  if (candidate === null) return { key: await sha256Hex(seed), explicit: false };
  if (typeof candidate !== 'string') throw new ApiError(400, '幂等键无效');
  const key = candidate.trim();
  if (!key || key.length > MAX_IDEMPOTENCY_KEY || /[\x00-\x1f\x7f]/.test(key)) {
    throw new ApiError(400, '幂等键无效');
  }
  if (header !== null && body.idempotencyKey !== undefined) {
    if (typeof body.idempotencyKey !== 'string' || body.idempotencyKey.trim() !== key) {
      throw new ApiError(400, '幂等键不一致');
    }
  }
  return { key, explicit: true };
}

function parseListQuery(searchParams) {
  const allowed = new Set(['kind', 'limit', 'before']);
  for (const key of searchParams.keys()) {
    if (!allowed.has(key) || searchParams.getAll(key).length !== 1) {
      throw new ApiError(400, '查询参数无效');
    }
  }
  const kind = searchParams.has('kind') ? searchParams.get('kind') : 'public';
  if (kind !== 'public' && kind !== 'private') throw new ApiError(400, 'kind 必须是 public 或 private');
  let limit = LIST_DEFAULT;
  if (searchParams.has('limit')) {
    const raw = searchParams.get('limit');
    if (!/^[0-9]+$/.test(raw)) throw new ApiError(400, 'limit 必须是 1 至 100 的整数');
    limit = Number(raw);
    if (!Number.isSafeInteger(limit) || limit < 1 || limit > LIST_MAX) {
      throw new ApiError(400, 'limit 必须是 1 至 100 的整数');
    }
  }
  let before = null;
  if (searchParams.has('before')) {
    const raw = searchParams.get('before');
    if (!NUMERIC_ID_RE.test(raw)) throw new ApiError(400, 'before 必须是正整数 id');
    before = Number(raw);
    if (!Number.isSafeInteger(before) || before < 1) throw new ApiError(400, 'before 必须是正整数 id');
  }
  return { kind, limit, before };
}

function placeholders(count) {
  return new Array(count).fill('?').join(',');
}

// ---- Listing --------------------------------------------------------------

async function listPublicMessages(db, { limit, before }) {
  const rows = await allRows(
    db,
    `SELECT id, source_key, body, author, source, public_time, created_at, status
       FROM public_clues
      WHERE parent_source_key IS NULL${before !== null ? ' AND id < ?' : ''}
      ORDER BY id DESC LIMIT ?`,
    before !== null ? [before, limit + 1] : [limit + 1],
  );
  const hasMore = rows.length > limit;
  const page = rows.slice(0, limit);
  if (page.length === 0) return { items: [], nextBefore: null };

  const rootKeys = page.map((row) => row.source_key);
  const contacts = new Map();
  const contactRows = await allRows(
    db,
    `SELECT target_id, username, email FROM guest_message_contacts
      WHERE target_kind='public_message' AND target_id IN (${placeholders(rootKeys.length)})`,
    rootKeys,
  );
  for (const row of contactRows) contacts.set(row.target_id, row);

  const replyRows = await allRows(
    db,
    `SELECT p.id, p.source_key, p.parent_source_key, p.body, p.author, p.created_at, p.status
       FROM public_clues p
      WHERE p.parent_source_key IN (${placeholders(rootKeys.length)})
      ORDER BY p.id ASC`,
    rootKeys,
  );
  const replyKeys = replyRows.map((row) => row.source_key);
  const mailByRef = new Map();
  if (replyKeys.length > 0) {
    const mailRows = await allRows(
      db,
      `SELECT ref, status, attempt_count FROM guest_reply_mail_outbox
        WHERE ref IN (${placeholders(replyKeys.length)})`,
      replyKeys,
    );
    for (const row of mailRows) mailByRef.set(row.ref, row);
  }
  const repliesByTarget = new Map();
  for (const row of replyRows) {
    const list = repliesByTarget.get(row.parent_source_key) || [];
    const mail = mailByRef.get(row.source_key);
    list.push({
      id: row.id,
      sourceKey: row.source_key,
      body: row.body,
      author: row.author ?? null,
      status: row.status,
      createdAt: row.created_at,
      mailStatus: mail ? mail.status : null,
      mailAttemptCount: mail ? Number(mail.attempt_count) || 0 : 0,
    });
    repliesByTarget.set(row.parent_source_key, list);
  }

  const items = page.map((row) => {
    const contact = contacts.get(row.source_key) || null;
    return {
      id: row.id,
      sourceKey: row.source_key,
      body: row.body,
      author: row.author ?? null,
      username: contact ? contact.username : null,
      email: contact ? contact.email : null,
      source: row.source ?? null,
      time: row.public_time ?? null,
      createdAt: row.created_at,
      status: row.status,
      replies: repliesByTarget.get(row.source_key) || [],
    };
  });
  return { items, nextBefore: hasMore ? page[page.length - 1].id : null };
}

async function listPrivateClues(db, { limit, before }) {
  const rows = await allRows(
    db,
    `SELECT id, description, source, year, level, province, feature_id, name,
            status, review_reason, created_at, file_key, file_name, file_size
       FROM web_clues${before !== null ? ' WHERE id < ?' : ''}
      ORDER BY id DESC LIMIT ?`,
    before !== null ? [before, limit + 1] : [limit + 1],
  );
  const hasMore = rows.length > limit;
  const page = rows.slice(0, limit);
  if (page.length === 0) return { items: [], nextBefore: null };

  const clueIds = page.map((row) => row.id);
  const targetIds = clueIds.map((id) => String(id));
  const contacts = new Map();
  const contactRows = await allRows(
    db,
    `SELECT target_id, username, email FROM guest_message_contacts
      WHERE target_kind='private_clue' AND target_id IN (${placeholders(targetIds.length)})`,
    targetIds,
  );
  for (const row of contactRows) contacts.set(row.target_id, row);

  const replyRows = await allRows(
    db,
    `SELECT reply_id, clue_id, body, created_at FROM guest_clue_replies
      WHERE clue_id IN (${placeholders(clueIds.length)})
      ORDER BY created_at ASC, reply_id ASC`,
    clueIds,
  );
  const replyIds = replyRows.map((row) => row.reply_id);
  const mailByRef = new Map();
  if (replyIds.length > 0) {
    const mailRows = await allRows(
      db,
      `SELECT ref, status, attempt_count FROM guest_reply_mail_outbox
        WHERE ref IN (${placeholders(replyIds.length)})`,
      replyIds,
    );
    for (const row of mailRows) mailByRef.set(row.ref, row);
  }
  const repliesByClue = new Map();
  for (const row of replyRows) {
    const list = repliesByClue.get(row.clue_id) || [];
    const mail = mailByRef.get(row.reply_id);
    list.push({
      replyId: row.reply_id,
      body: row.body,
      createdAt: row.created_at,
      mailStatus: mail ? mail.status : null,
      mailAttemptCount: mail ? Number(mail.attempt_count) || 0 : 0,
    });
    repliesByClue.set(row.clue_id, list);
  }

  const items = page.map((row) => {
    const contact = contacts.get(String(row.id)) || null;
    return {
      id: row.id,
      description: row.description,
      source: row.source ?? null,
      year: row.year ?? null,
      level: row.level ?? null,
      province: row.province ?? null,
      featureId: row.feature_id ?? null,
      name: row.name ?? null,
      status: row.status,
      reviewReason: row.review_reason ?? null,
      createdAt: row.created_at,
      file: row.file_key && row.file_name ? { name: row.file_name, size: row.file_size } : null,
      username: contact ? contact.username : null,
      email: contact ? contact.email : null,
      replies: repliesByClue.get(row.id) || [],
    };
  });
  return { items, nextBefore: hasMore ? page[page.length - 1].id : null };
}

// ---- Reply helpers --------------------------------------------------------

async function readMailState(db, ref) {
  const row = await firstRow(
    db,
    'SELECT status, attempt_count FROM guest_reply_mail_outbox WHERE ref=?',
    [ref],
  );
  if (!row) return null;
  return { status: row.status, attemptCount: Number(row.attempt_count) || 0 };
}

// Persist reply rows via D1 batch() when available (reply row + idempotency
// row + optional outbox row in one transaction). When batch() is unavailable
// the reply rows are written first and the outbox statement is attempted
// separately: a mail enqueue failure must never lose the saved reply.
async function persistReply(db, baseStatements, prepared) {
  const queued = Boolean(prepared && prepared.queued);
  if (typeof db.batch === 'function') {
    const statements = queued ? [...baseStatements, prepared.statement] : baseStatements;
    const results = await db.batch(statements);
    if (Array.isArray(results) && results.some((row) => row && row.success === false)) {
      throw new Error('batch statement failed');
    }
    return { mailQueued: queued, prepared };
  }
  for (const statement of baseStatements) {
    await statement.run();
  }
  if (!queued) return { mailQueued: false, prepared };
  try {
    await prepared.statement.run();
    return { mailQueued: true, prepared };
  } catch {
    return { mailQueued: false, prepared: { ...prepared, queued: false } };
  }
}

async function resolvePublicTarget(db, rawId) {
  let row = null;
  if (NUMERIC_ID_RE.test(rawId)) {
    row = await firstRow(
      db,
      'SELECT id, source_key, status, parent_source_key FROM public_clues WHERE id=?',
      [Number(rawId)],
    );
  } else if (MESSAGE_ID_RE.test(rawId)) {
    row = await firstRow(
      db,
      'SELECT id, source_key, status, parent_source_key FROM public_clues WHERE source_key=?',
      [rawId],
    );
  } else {
    throw new ApiError(404, '留言不存在');
  }
  if (!row || row.parent_source_key !== null || row.status !== 'accepted') {
    throw new ApiError(404, '留言不存在');
  }
  return { sourceKey: row.source_key };
}

function publicReplyPayload(replyKey, row, replay) {
  return {
    replySourceKey: replyKey,
    idempotentReplay: replay,
    mailQueued: Boolean(row),
    mail: row ? { status: row.status, attemptCount: Number(row.attempt_count) || 0 } : null,
  };
}

async function handlePublicReply(request, env, ctx, rawId) {
  const db = env.DB;
  const target = await resolvePublicTarget(db, rawId);
  const data = await readJsonBody(request, MAX_BODY_BYTES);
  const body = normalizePublicReplyBody(data);
  const { key } = await resolveIdempotencyKey(
    request, data, `public\n${target.sourceKey}\n${body}`,
  );
  const bodyHash = await sha256Hex(body);

  const existing = await firstRow(
    db,
    'SELECT reply_source_key, body_sha256 FROM guest_public_replies WHERE target_source_key=? AND idempotency_key=?',
    [target.sourceKey, key],
  );
  if (existing) {
    if (existing.body_sha256 !== bodyHash) throw new ApiError(409, '幂等键已用于不同的回复内容');
    const mail = await readMailState(db, existing.reply_source_key);
    return jsonResponse(publicReplyPayload(existing.reply_source_key, mail, true), 200);
  }

  const replyKey = `reply:${crypto.randomUUID()}`;
  const createdAt = new Date().toISOString();
  const contact = await firstRow(
    db,
    "SELECT email FROM guest_message_contacts WHERE target_kind='public_message' AND target_id=?",
    [target.sourceKey],
  );
  const hasContact = Boolean(contact && typeof contact.email === 'string' && contact.email);
  const prepared = hasContact
    ? await prepareGuestReplyMail(env, {
      kind: 'public_message', ref: replyKey, targetId: target.sourceKey, createdAt,
    })
    : null;

  const baseStatements = [
    db.prepare(`INSERT INTO public_clues(
        source_key,source_url,parent_source_key,clue_id,kind,body,author,public_time,
        source,status,created_at,published_at
      ) VALUES(?,NULL,?,NULL,'clue',?,?,NULL,NULL,'accepted',?,?)`)
      .bind(replyKey, target.sourceKey, body, ADMIN_REPLY_AUTHOR, createdAt, createdAt),
    db.prepare(`INSERT INTO guest_public_replies(
        reply_source_key,target_source_key,idempotency_key,body_sha256,created_at
      ) VALUES(?,?,?,?,?)`)
      .bind(replyKey, target.sourceKey, key, bodyHash, createdAt),
  ];

  let persisted;
  try {
    persisted = await persistReply(db, baseStatements, prepared);
  } catch (error) {
    if (isUniqueViolation(error)) {
      const raced = await firstRow(
        db,
        'SELECT reply_source_key, body_sha256 FROM guest_public_replies WHERE target_source_key=? AND idempotency_key=?',
        [target.sourceKey, key],
      );
      if (raced) {
        if (raced.body_sha256 !== bodyHash) throw new ApiError(409, '幂等键已用于不同的回复内容');
        const mail = await readMailState(db, raced.reply_source_key);
        return jsonResponse(publicReplyPayload(raced.reply_source_key, mail, true), 200);
      }
    }
    throw new ApiError(503, '回复保存失败，请稍后重试');
  }

  if (persisted.prepared) {
    await completeGuestReplyMail(env, persisted.prepared, {
      inTransaction: persisted.mailQueued,
      ctx,
    });
  }
  const mail = persisted.mailQueued ? await readMailState(db, replyKey) : null;
  return jsonResponse(publicReplyPayload(replyKey, mail, false), 201);
}

async function handlePrivateReply(request, env, ctx, rawId) {
  const db = env.DB;
  if (!NUMERIC_ID_RE.test(rawId)) throw new ApiError(404, '线索不存在');
  const clueId = Number(rawId);
  if (!Number.isSafeInteger(clueId) || clueId < 1) throw new ApiError(404, '线索不存在');
  const clue = await firstRow(db, 'SELECT id FROM web_clues WHERE id=?', [clueId]);
  if (!clue) throw new ApiError(404, '线索不存在');

  const data = await readJsonBody(request, MAX_BODY_BYTES);
  const body = normalizePrivateReplyBody(data);
  const { key } = await resolveIdempotencyKey(request, data, `private\n${clueId}\n${body}`);

  const existing = await firstRow(
    db,
    'SELECT reply_id, body FROM guest_clue_replies WHERE clue_id=? AND idempotency_key=?',
    [clueId, key],
  );
  if (existing) {
    if (existing.body !== body) throw new ApiError(409, '幂等键已用于不同的回复内容');
    const mail = await readMailState(db, existing.reply_id);
    return jsonResponse({
      replyId: existing.reply_id,
      idempotentReplay: true,
      mailQueued: Boolean(mail),
      mail: mail ? { status: mail.status, attemptCount: mail.attemptCount } : null,
    }, 200);
  }

  const replyId = `private-reply:${crypto.randomUUID()}`;
  const createdAt = new Date().toISOString();
  const contact = await firstRow(
    db,
    "SELECT email FROM guest_message_contacts WHERE target_kind='private_clue' AND target_id=?",
    [String(clueId)],
  );
  const hasContact = Boolean(contact && typeof contact.email === 'string' && contact.email);
  const prepared = hasContact
    ? await prepareGuestReplyMail(env, {
      kind: 'private_clue', ref: replyId, targetId: String(clueId), createdAt,
    })
    : null;

  const baseStatements = [
    db.prepare(`INSERT INTO guest_clue_replies(
        reply_id,clue_id,idempotency_key,body,created_at
      ) VALUES(?,?,?,?,?)`).bind(replyId, clueId, key, body, createdAt),
  ];

  let persisted;
  try {
    persisted = await persistReply(db, baseStatements, prepared);
  } catch (error) {
    if (isUniqueViolation(error)) {
      const raced = await firstRow(
        db,
        'SELECT reply_id, body FROM guest_clue_replies WHERE clue_id=? AND idempotency_key=?',
        [clueId, key],
      );
      if (raced) {
        if (raced.body !== body) throw new ApiError(409, '幂等键已用于不同的回复内容');
        const mail = await readMailState(db, raced.reply_id);
        return jsonResponse({
          replyId: raced.reply_id,
          idempotentReplay: true,
          mailQueued: Boolean(mail),
          mail: mail ? { status: mail.status, attemptCount: mail.attemptCount } : null,
        }, 200);
      }
    }
    throw new ApiError(503, '回复保存失败，请稍后重试');
  }

  if (persisted.prepared) {
    await completeGuestReplyMail(env, persisted.prepared, {
      inTransaction: persisted.mailQueued,
      ctx,
    });
  }
  const mail = persisted.mailQueued ? await readMailState(db, replyId) : null;
  return jsonResponse({
    replyId,
    idempotentReplay: false,
    mailQueued: persisted.mailQueued,
    mail: mail ? { status: mail.status, attemptCount: mail.attemptCount } : null,
  }, 201);
}

// ---- Router ---------------------------------------------------------------

function safeRetryResult(result) {
  const out = { attempted: result?.attempted === true };
  if (typeof result?.reason === 'string' && /^[a-z_]{1,40}$/.test(result.reason)) out.reason = result.reason;
  if (typeof result?.status === 'string' && /^[a-z_]{1,20}$/.test(result.status)) out.status = result.status;
  if (typeof result?.errorCode === 'string' && /^[A-Za-z0-9_.:-]{1,100}$/.test(result.errorCode)) {
    out.errorCode = result.errorCode;
  }
  if (Number.isSafeInteger(result?.attempt) && result.attempt >= 1) out.attempt = result.attempt;
  return out;
}

export async function handleGuestMessages(request, env = {}, ctx = null) {
  let path;
  try {
    path = new URL(request.url).pathname.replace(/\/+$/, '') || '/';
  } catch {
    return null;
  }
  if (path !== '/api/admin/messages' && !path.startsWith('/api/admin/messages/')) return null;

  let allowed = false;
  try {
    allowed = await hasReviewAccess(request, env, 'admin') === true;
  } catch {
    allowed = false;
  }
  if (!allowed) return errorJson(403, '需要管理员权限');

  const method = String(request.method || 'GET').toUpperCase();
  try {
    if (path === '/api/admin/messages') {
      if (method !== 'GET') return errorJson(405, '仅支持 GET 请求', { Allow: 'GET' });
      let url;
      try { url = new URL(request.url); } catch { throw new ApiError(400, '请求无效'); }
      const query = parseListQuery(url.searchParams);
      const db = env && env.DB;
      if (!db || typeof db.prepare !== 'function') throw new ApiError(503, '留言库暂不可用');
      let result;
      if (query.kind === 'private') {
        result = await listPrivateClues(db, query);
      } else {
        result = await listPublicMessages(db, query);
      }
      return jsonResponse(result, 200);
    }

    if (path === '/api/admin/messages/mail-retry') {
      if (method !== 'POST') return errorJson(405, '仅支持 POST 请求', { Allow: 'POST' });
      if (!env || !env.DB || typeof env.DB.prepare !== 'function') throw new ApiError(503, '留言库暂不可用');
      const result = await drainGuestReplyMailSafely(env, { max: 1 });
      return jsonResponse(safeRetryResult(result), 200);
    }

    const privateMatch = /^\/api\/admin\/messages\/private\/([^/]+)\/reply$/.exec(path);
    if (privateMatch) {
      if (method !== 'POST') return errorJson(405, '仅支持 POST 请求', { Allow: 'POST' });
      if (!env || !env.DB || typeof env.DB.prepare !== 'function') throw new ApiError(503, '留言库暂不可用');
      let id;
      try { id = decodeURIComponent(privateMatch[1]); } catch { throw new ApiError(400, '线索 id 无效'); }
      return await handlePrivateReply(request, env, ctx, id);
    }

    const publicMatch = /^\/api\/admin\/messages\/([^/]+)\/reply$/.exec(path);
    if (publicMatch) {
      if (method !== 'POST') return errorJson(405, '仅支持 POST 请求', { Allow: 'POST' });
      if (!env || !env.DB || typeof env.DB.prepare !== 'function') throw new ApiError(503, '留言库暂不可用');
      let id;
      try { id = decodeURIComponent(publicMatch[1]); } catch { throw new ApiError(400, '留言 id 无效'); }
      return await handlePublicReply(request, env, ctx, id);
    }

    return errorJson(404, '接口不存在');
  } catch (error) {
    if (error instanceof ApiError) return errorJson(error.status, error.message);
    return errorJson(503, '留言服务暂不可用');
  }
}

export const GUEST_MESSAGES = Object.freeze({
  PUBLIC_REPLY_PREFIX: 'reply:',
  PRIVATE_REPLY_PREFIX: 'private-reply:',
  ADMIN_REPLY_AUTHOR,
  MAX_PUBLIC_REPLY,
  MAX_PRIVATE_REPLY,
  LIST_DEFAULT,
  LIST_MAX,
});

export default { handleGuestMessages, GUEST_MESSAGES };
