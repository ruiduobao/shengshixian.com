// Pages integration: call only for /api/proposals and /api/reviews.
// DB stores the proposal tables; Access identities need no users/sessions tables.
// A legacy editor ctamap_session cookie is still accepted through session.mjs.
import { authenticate } from './session.mjs';
import { independentReviewer } from './review-identity.mjs';
import { featureBaselineHash, featureIdentityHash } from './topology-core.mjs';
import { readContact, guestSourceOrigin } from './guest-access.mjs';
import { enqueueContribution } from './contribution-review.mjs';
import { isDisplayOnlyPrefecture } from '../src/atlas/displayCarriers.js';

// The verified 212 display-only prefecture carriers are presentation fill
// faces, never real administrative units. Editor submissions may not edit
// their attributes/geometry directly; data issues stay reportable through
// public guest messages or the independent /api/v1/contributions intake.
const DISPLAY_ONLY_EDIT_ERROR = '该地级辅助面仅用于展示，不能作为真实行政区属性、几何或拓扑直接编辑；如有数据问题，请通过公开留言或独立 /api/v1/contributions 提交建议';
function rejectDisplayOnlyPrefectureTarget(year, level, featureId) {
  if (isDisplayOnlyPrefecture({ year, level, featureId })) fail(400, DISPLAY_ONLY_EDIT_ERROR);
}

const enc = new TextEncoder();
// Reserve space for SQLite record headers, integer fields, and later review metadata.
const MAX_PROPOSAL_ROW_BYTES = 1900000;
const PROPOSAL_ROW_RESERVE_BYTES = 4096;
function checkProposalRow(values) {
  const bytes = values.reduce((total, value) => total + (typeof value === 'string' ? enc.encode(value).length : 8), PROPOSAL_ROW_RESERVE_BYTES);
  if (bytes > MAX_PROPOSAL_ROW_BYTES) fail(413, '提案数据过大，超过存储限制');
}
class HttpError extends Error { constructor(status, message) { super(message); this.status = status; } }
const fail = (status, message) => { throw new HttpError(status, message); };
const json = (data, status = 200, headers = {}) => Response.json(data, { status, headers: { 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', ...headers } });
const hash = async s => Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', enc.encode(s))), b => b.toString(16).padStart(2, '0')).join('');
const clean = (s, max, multiline = false, required = true) => {
  if (typeof s !== 'string') fail(400, '字段必须是字符串');
  s = s.trim();
  if ((required && !s) || s.length > max || (multiline ? /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/ : /[\x00-\x1f\x7f]/).test(s)) fail(400, '字段内容无效');
  return s;
};
function phaseMapActive(env) {
  // Mirror worker.mjs/native-features.mjs phase activation. KEY-only is also
  // treated as active so a misconfigured phase deployment fails closed: no
  // public overlay approval may be marked accepted while the phase root is
  // intentionally not applying overlays.
  const rawSha = typeof env?.NATIVE_FEATURES_PHASE_ROOT_SHA256 === 'string'
    ? env.NATIVE_FEATURES_PHASE_ROOT_SHA256.trim() : '';
  const rawKey = typeof env?.NATIVE_FEATURES_PHASE_ROOT_KEY === 'string'
    ? env.NATIVE_FEATURES_PHASE_ROOT_KEY.trim() : '';
  return rawSha !== '' || rawKey !== '';
}

function phaseBlockedAttributeReview(env, row, decision) {
  if (!phaseMapActive(env)) return false;
  if (!['name', 'code'].includes(row?.field)) return false;
  // Only decisions that would write the public reviewed_attribute_patches
  // projection are blocked: accept pending and revert accepted. Pending
  // reject/revert and private/note/geometry history stay unaffected.
  return (decision === 'accept' && row.status === 'pending')
    || (decision === 'revert' && row.status === 'accepted');
}

function adminPublishQueueActive(env) {
  return env?.ADMIN_PUBLISH_QUEUE_ENABLED === 'true';
}

function adminPublishQueueBlocked(env, row, decision) {
  if (!adminPublishQueueActive(env)) return false;
  if (!['name', 'code'].includes(row?.field)) return false;
  // When the admin publish queue is enabled, legacy map review decisions must
  // not mutate the effective overlay. Normal submit and private clue review are
  // separate paths and remain untouched; reject stays history-only.
  return (decision === 'accept' && row.status === 'pending')
    || (decision === 'revert' && row.status === 'accepted');
}

async function hasAdminPublishReservation(db, kind, id) {
  // An approval/job row is authoritative even if the deployment flag is
  // missing or misconfigured: once an admin publish flow owns a proposal,
  // legacy review must never mutate the effective overlay for it.
  try {
    const row = await db.prepare(
      'SELECT 1 AS present FROM admin_publish_approvals WHERE proposal_kind = ? AND proposal_id = ? LIMIT 1',
    ).bind(kind, id).first();
    return Boolean(row);
  } catch (error) {
    if (/no such table/i.test(String(error))) return false;
    throw error;
  }
}

function sourceConfig(env) {
  let configured;
  try { configured = new URL(env.PUBLIC_ORIGIN); } catch { fail(503, '服务来源未配置'); }
  if (configured.protocol !== 'https:' || configured.origin !== env.PUBLIC_ORIGIN || configured.username || configured.password) fail(503, '服务来源配置无效');
  return configured;
}
function sourceCheck(request, env) {
  const configured = sourceConfig(env);
  if (new URL(request.url).origin !== configured.origin) fail(403, '请求来源无效');
  const origin = request.headers.get('Origin');
  const referer = request.headers.get('Referer');
  if (origin !== configured.origin) fail(403, '请求来源无效');
  if (referer) { try { if (new URL(referer).origin !== configured.origin) fail(403, '请求来源无效'); } catch { fail(403, '请求来源无效'); } }
  if (['cross-site', 'same-site'].includes((request.headers.get('Sec-Fetch-Site') || '').toLowerCase())) fail(403, '请求来源无效');
}
// Guest writes carry no credentials, so external Agents may submit without an
// Origin header. The configured site origin, optional Origin/Referer and
// browser cross-site metadata are still enforced.
function guestSourceCheck(request, env) {
  const configuredOrigin = guestSourceOrigin(env, fail);
  if (new URL(request.url).origin !== configuredOrigin) fail(403, '请求来源无效');
  const origin = request.headers.get('Origin');
  const referer = request.headers.get('Referer');
  if (origin !== null && origin !== configuredOrigin) fail(403, '请求来源无效');
  if (referer) { try { if (new URL(referer).origin !== configuredOrigin) fail(403, '请求来源无效'); } catch { fail(403, '请求来源无效'); } }
  if (['cross-site', 'same-site'].includes((request.headers.get('Sec-Fetch-Site') || '').toLowerCase())) fail(403, '请求来源无效');
}
async function body(request, max) {
  if ((request.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase() !== 'application/json') fail(415, '仅接受 application/json');
  const length = request.headers.get('Content-Length');
  if (length !== null && (!/^\d+$/.test(length) || Number(length) > max)) fail(413, '请求体过大或长度无效');
  if (!request.body) fail(400, '请求体不能为空');
  const reader = request.body.getReader(); let size = 0; const chunks = [];
  while (true) { const { value, done } = await reader.read(); if (done) break; size += value.length; if (size > max) { await reader.cancel(); fail(413, '请求体过大'); } chunks.push(value); }
  const bytes = new Uint8Array(size); let offset = 0; for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.length; }
  let text, data;
  try { text = new TextDecoder('utf-8', { fatal: true }).decode(bytes); data = JSON.parse(text); } catch { fail(400, '请求体不是有效的 JSON'); }
  if (!data || typeof data !== 'object' || Array.isArray(data)) fail(400, '请求体必须为 JSON 对象');
  // Detect duplicate top-level keys, including escaped spellings. Values are scanned as JSON tokens.
  let i = 0; const ws = () => { while (/\s/.test(text[i] || '') && i < text.length) i++; };
  const string = () => { const start = i++; while (i < text.length) { if (text[i] === '\\') { i += 2; continue; } if (text[i++] === '"') break; } return JSON.parse(text.slice(start, i)); };
  const skip = () => { ws(); if (text[i] === '"') { string(); return; } if (text[i] === '{' || text[i] === '[') { const open = text[i++], close = open === '{' ? '}' : ']'; while (true) { ws(); if (text[i] === close) { i++; return; } if (text[i] === ',' || text[i] === ':') { i++; continue; } skip(); } } else { while (i < text.length && !/[\s,}\]]/.test(text[i])) i++; } };
  const keys = new Set(); i = 1; while (true) { ws(); if (text[i] === '}') break; const key = string(); if (keys.has(key)) fail(400, '请求体包含重复字段'); keys.add(key); ws(); i++; skip(); ws(); if (text[i] === ',') i++; else break; }
  return data;
}
function keys(data, expected) { if (Object.keys(data).length !== expected.length || expected.some(k => !Object.hasOwn(data, k))) fail(400, '请求字段不完整或包含不支持的字段'); }
const featureId = x => { if (typeof x === 'number' && Number.isSafeInteger(x)) x = String(x); if (typeof x !== 'string' || !/^[A-Za-z0-9_.:-]{1,64}$/.test(x.trim())) fail(400, 'featureId 无效'); return x.trim(); };
const yearValue = x => { if (!/^[0-9]{4}$/.test(String(x)) || Number(x) < 1949 || Number(x) > 2026) fail(400, 'year 无效'); return Number(x); };
function geometry(s) {
  if (enc.encode(s).length > 2000000) fail(413, '几何数据过大，超过存储限制');
  let obj; try { obj = JSON.parse(s); } catch { fail(400, '几何 JSON 无效'); }
  if (!obj || !['Polygon','MultiPolygon'].includes(obj.type) || Object.keys(obj).some(k => !['type','coordinates'].includes(k))) fail(400, '几何格式无效');
  const polygons = obj.type === 'Polygon' ? [obj.coordinates] : obj.coordinates;
  if (!Array.isArray(polygons) || !polygons.length) fail(400, '几何格式无效');
  let count = 0;
  for (const polygon of polygons) { if (!Array.isArray(polygon) || !polygon.length) fail(400, '几何格式无效'); for (const ring of polygon) {
    if (!Array.isArray(ring) || ring.length < 4) fail(400, '几何环无效');
    for (const p of ring) { if (!Array.isArray(p) || ![2,3].includes(p.length) || p.some(n => typeof n !== 'number' || !Number.isFinite(n)) || Math.abs(p[0]) > 180 || Math.abs(p[1]) > 90 || ++count > 100000) fail(400, '几何坐标无效'); }
    if (ring[0][0] !== ring.at(-1)[0] || ring[0][1] !== ring.at(-1)[1]) fail(400, '几何环未闭合');
  } }
  return JSON.stringify({ type: obj.type, coordinates: obj.coordinates });
}
function validate(d) {
  keys(d, ['year','level','province','featureId','field','newValue','reason','source','username','email']);
  const year = yearValue(d.year), id = featureId(d.featureId);
  if (!['province','prefecture','county'].includes(d.level) || typeof d.province !== 'string' || !/^\d{6}$/.test(d.province.trim()) || !['name','code','note','geometry'].includes(d.field)) fail(400, '目标或字段无效');
  let value;
  if (d.field === 'geometry') { if (typeof d.newValue !== 'string') fail(400, '几何格式无效'); value = geometry(d.newValue); }
  else { value = clean(d.newValue, { name:120, code:64, note:2000 }[d.field], d.field === 'note'); if (d.field === 'code' && !/^[A-Za-z0-9_-]+$/.test(value)) fail(400, '代码无效'); }
  return { year, level:d.level, province:d.province.trim(), featureId:id, field:d.field, newValue:value, reason:clean(d.reason,1000,true), source:clean(d.source,200) };
}
function result(r, privateView) {
  const p = { id:r.id, year:r.year, level:r.level, province:r.province, featureId:r.feature_id, name:r.name, field:r.field, oldValue:r.old_value, newValue:r.new_value, status:r.status };
  if (privateView) { p.reason=r.reason; p.source=r.source; p.createdAt=r.created_at; if (r.review_reason) p.reviewReason=r.review_reason; }
  if (r.reviewed_at) p.reviewedAt=r.reviewed_at;
  if (r.field === 'geometry') { p.geometryVerified=false; p.geometryWarning='几何改动未完成完整拓扑核验，仅供参考，未并入研究基线。'; }
  return p;
}
// Guest submissions are unauthenticated and intentionally have no new public
// rate limit. Contact validation and the isolated pending queue own abuse
// controls (dedupe/idempotency) instead; legacy account limits never apply.
function contactOf(d) {
  let contact;
  try { contact = readContact(d); }
  catch (error) {
    fail(400, error?.status === 400 && typeof error.message === 'string' && error.message
      ? error.message.slice(0, 200) : '联系信息无效');
  }
  if (!contact || typeof contact !== 'object' || Array.isArray(contact)
    || typeof contact.username !== 'string' || !contact.username
    || typeof contact.email !== 'string' || !contact.email) {
    fail(400, '联系信息无效');
  }
  return { username: contact.username, email: contact.email };
}
function requestIdempotencyKey(request) {
  const raw = request.headers.get('Idempotency-Key');
  if (raw === null) return null;
  const key = raw.trim();
  if (!key || key.length > 128 || /[\x00-\x1f\x7f]/.test(key)) fail(400, 'Idempotency-Key 无效');
  return key;
}
function enqueueFailure(error) {
  const status = Number.isInteger(error?.status) && error.status >= 400 && error.status < 600
    ? error.status : 503;
  const message = typeof error?.message === 'string' && error.message
    ? error.message.slice(0, 200) : '提案提交服务暂不可用';
  return new HttpError(status, message);
}
// History contains only values that are safe to expose as plain text.
const historyName = value => typeof value === 'string' && value.length <= 120 && /^[\p{Script=Han}A-Za-z0-9\s（）()·._-]+$/u.test(value) && !/[\r\n\t]/.test(value) ? value : null;
const historyCode = value => typeof value === 'string' && /^[A-Za-z0-9_-]{1,64}$/.test(value) ? value : null;
function historySource(value) {
  if (typeof value !== 'string' || value.length > 200) return null;
  // A narrowly formatted official document number, with no surrounding text.
  if (/^[\p{Script=Han}]{1,12}(?:发|函|令|公告)〔\d{4}〕\d{1,6}号$/u.test(value)) return value;
  if (!/^https:\/\/[a-z0-9.-]+\.gov\.cn(?:\/[A-Za-z0-9._\/-]*)?$/i.test(value)) return null;
  try {
    const url = new URL(value);
    if (url.protocol !== 'https:' || url.username || url.password || url.port || url.search || url.hash || !url.hostname.endsWith('.gov.cn')) return null;
    return url.href;
  } catch { return null; }
}
const PUBLIC_FIELD_VALUE = (field, value) => field === 'code' ? historyCode(value) : field === 'name' ? historyName(value) : null;
function publicAcceptedProposal(r) {
  return {
    id: r.id, year: r.year, level: r.level, province: r.province, featureId: r.feature_id,
    name: historyName(r.name), field: r.field,
    oldValue: PUBLIC_FIELD_VALUE(r.field, r.old_value),
    newValue: PUBLIC_FIELD_VALUE(r.field, r.new_value),
    status: 'accepted', source: historySource(r.source),
    createdAt: r.created_at, reviewedAt: r.reviewed_at,
    ...(r.field === 'geometry' ? { geometryVerified: false } : {}),
  };
}
// Public de-privatized read of already-accepted legacy records for one
// year/feature. New isolated-queue submissions are never official accepted
// records until adopted through the guarded publication flow.
async function publicAcceptedList(db, q) {
  const where = ["status='accepted'"], args = [];
  if (q.has('year')) { where.push('year=?'); args.push(yearValue(q.get('year'))); }
  if (q.has('featureId')) { where.push('feature_id=?'); args.push(featureId(q.get('featureId'))); }
  if (!args.length) return json({ proposals: [] });
  const rows = await db.prepare(`SELECT id,year,level,province,feature_id,name,field,old_value,new_value,source,created_at,reviewed_at FROM web_proposals WHERE ${where.join(' AND ')} ORDER BY id DESC LIMIT 1000`).bind(...args).all();
  return json({ proposals: rows.results.map(publicAcceptedProposal) });
}
async function list(request, db, account, reviews) {
  const q = new URL(request.url).searchParams;
  for (const k of q.keys()) if (!['status','year','featureId','history','cursor'].includes(k) || q.getAll(k).length !== 1 || (!reviews && ['status','history','cursor'].includes(k))) fail(400, '查询参数无效');
  if (!reviews && !account) return publicAcceptedList(db, q);
  const status = reviews ? (q.get('status') || 'pending') : null;
  if (reviews && !['pending','accepted','rejected','all'].includes(status)) fail(400, 'status 无效');
  const history = q.has('history');
  if (history && (q.get('history') !== '1' || q.get('status') !== 'accepted')) fail(400, 'history 仅支持已采纳记录');
  if (q.has('cursor') && (!history || !/^[1-9]\d{0,15}$/.test(q.get('cursor')) || !Number.isSafeInteger(Number(q.get('cursor'))))) fail(400, 'cursor 无效');
  const reviewer = account && ['reviewer','admin'].includes(account.role);
  if (reviews && status !== 'accepted' && !reviewer) fail(403, '需要审阅权限');
  if (!reviews && !account) fail(401, '请先登录');
  const where = [], args = [];
  if (!reviews) { where.push('owner=?'); args.push(account.id); }
  if (reviews && status !== 'all') { where.push('status=?'); args.push(status); }
  if (q.has('year')) { where.push('year=?'); args.push(yearValue(q.get('year'))); }
  if (q.has('featureId')) { where.push('feature_id=?'); args.push(featureId(q.get('featureId'))); }
  if (history) {
    if (q.has('cursor')) { where.push('id < ?'); args.push(Number(q.get('cursor'))); }
    const rows = await db.prepare(`SELECT id,year,level,province,feature_id,name,field,old_value,new_value,source,created_at,reviewed_at FROM web_proposals WHERE ${where.join(' AND ')} ORDER BY id DESC LIMIT 1001`).bind(...args).all();
    const page = rows.results.slice(0,1000);
    return json({ history: page.map(r => ({ id:r.id, year:r.year, level:r.level, province:r.province,
      featureId:r.feature_id, name:historyName(r.name), field:r.field,
      oldValue: PUBLIC_FIELD_VALUE(r.field, r.old_value),
      newValue: PUBLIC_FIELD_VALUE(r.field, r.new_value),
      source:historySource(r.source), createdAt:r.created_at, reviewedAt:r.reviewed_at,
      ...(r.field === 'geometry' ? {status:'accepted',geometryVerified:false} : {}) })),
      nextCursor: rows.results.length > 1000 ? page[page.length-1].id : null });
  }
  const rows = await db.prepare(`SELECT * FROM web_proposals ${where.length ? 'WHERE '+where.join(' AND ') : ''} ORDER BY id DESC LIMIT 1000`).bind(...args).all();
  return json({ proposals: rows.results.map(r => result(r, !reviews || !!reviewer)) });
}
// Capture the immutable original-precision public baseline (full feature
// digest + public identity digest), native source precision, real native
// root/active versions, and active per-feature overlay versions in the same D1
// path used to record the pending proposal. Original precision is the only
// forward source; old rows without a baseline stay history-only.
async function captureProposalBaseline(db, target, feature, rawOld) {
  const fp = feature.properties;
  if (fp.featureId !== undefined && fp.featureId !== null && String(fp.featureId) !== target.featureId) {
    fail(502, '目录返回的要素身份不匹配');
  }
  if (fp.year !== undefined && fp.year !== null && Number(fp.year) !== target.year) {
    fail(502, '目录返回的要素身份不匹配');
  }
  if (fp.level !== undefined && fp.level !== null && String(fp.level) !== target.level) {
    fail(502, '目录返回的要素身份不匹配');
  }
  if (fp.provinceCode !== undefined && fp.provinceCode !== null && fp.provinceCode !== ''
    && String(fp.provinceCode) !== target.province) {
    fail(502, '目录返回的要素身份不匹配');
  }
  let baseRef, identityRef;
  try {
    baseRef = await featureBaselineHash(feature);
    identityRef = await featureIdentityHash(feature);
  } catch { fail(502, '目录返回的要素无效'); }
  const lookupMeta = feature && typeof feature === 'object'
    && feature.__ctamapProposalLookup && typeof feature.__ctamapProposalLookup === 'object'
    ? feature.__ctamapProposalLookup : null;
  let baseSource = 'direct';
  let basePrecision = 'unknown';
  let baseRootVersion = null;
  let baseActiveVersion = null;
  if (lookupMeta) {
    if (lookupMeta.source !== 'native' || lookupMeta.precision !== 'native') {
      fail(502, '目录返回的要素来源无效，原精度是唯一来源');
    }
    if (typeof lookupMeta.rootVersion !== 'string' || !lookupMeta.rootVersion) fail(502, '目录缺少原生根版本');
    baseSource = 'native';
    basePrecision = 'native';
    // Bind the canonical base root (manifest/root-derived pin), never the
    // composite public rootVersion that changes with every active update.
    baseRootVersion = typeof lookupMeta.baseRootVersion === 'string' && lookupMeta.baseRootVersion
      ? lookupMeta.baseRootVersion
      : (typeof lookupMeta.parentVersion === 'string' && lookupMeta.parentVersion
        ? lookupMeta.parentVersion : lookupMeta.rootVersion);
    baseActiveVersion = typeof lookupMeta.activeVersion === 'string' && lookupMeta.activeVersion
      ? lookupMeta.activeVersion : baseRootVersion;
  }
  const topologyProvince = target.level === 'province' ? 'all' : target.province;
  let geoRow = null, attrRow = null;
  try {
    geoRow = await db.prepare('SELECT version, feature FROM topology_features WHERE year=? AND level=? AND province=? AND feature_id=?')
      .bind(target.year, target.level, topologyProvince, target.featureId).first();
    attrRow = await db.prepare('SELECT version, patch, base_ref, base_identity_ref FROM reviewed_attribute_patches WHERE year=? AND level=? AND province=? AND feature_id=?')
      .bind(target.year, target.level, target.province, target.featureId).first();
  } catch (error) {
    // A deployment that has not applied the attribute overlay migration cannot
    // create new baseline-bound proposals; fail closed.
    if (/no such table/i.test(String(error))) fail(503, '提案基线迁移尚未完成');
    throw error;
  }
  const baseGeoVersion = Number.isSafeInteger(geoRow?.version) ? geoRow.version : 0;
  const baseAttrVersion = Number.isSafeInteger(attrRow?.version) ? attrRow.version : 0;
  let effectiveOld = rawOld;
  if (target.field === 'name' || target.field === 'code') {
    if (geoRow && typeof geoRow.feature === 'string') {
      try {
        const properties = JSON.parse(geoRow.feature)?.properties;
        const value = properties && Object.hasOwn(properties, target.field) ? properties[target.field] : undefined;
        if (typeof value === 'string' || typeof value === 'number') effectiveOld = String(value);
      } catch { /* corrupt topology row handled by overlay reporting */ }
    }
    if (attrRow && typeof attrRow.patch === 'string') {
      try {
        const patch = JSON.parse(attrRow.patch);
        if (patch && Object.hasOwn(patch, target.field) && typeof patch[target.field] === 'string') effectiveOld = patch[target.field];
      } catch { /* overlay will surface corrupt patch */ }
    }
  }
  return {
    baseRef, identityRef, baseSource, basePrecision, baseRootVersion, baseActiveVersion,
    baseGeoVersion, baseAttrVersion, effectiveOld,
  };
}

// Before any name/code acceptance, relookup the live original-precision source.
// Reject stale geometry or changed root/active version. This also protects the
// FIRST proposal when no reviewed_attribute_patches row exists yet (SQL
// triggers cannot read R2, so the approval path binds the live source version).
async function verifyApprovalBaseline(db, row, lookupFeature) {
  const baseline = await db.prepare('SELECT * FROM web_proposal_baselines WHERE proposal_id=?').bind(row.id).first();
  if (!baseline) fail(409, '提案缺少有效基线版本，请重新提交后再审阅');
  if (typeof lookupFeature !== 'function') fail(503, '目录暂不可用');
  let current;
  try { current = await lookupFeature(row.year, row.level, row.province, row.feature_id); }
  catch { fail(503, '目录暂不可用'); }
  if (!current) fail(409, '当前公开基线不存在或已变化，请刷新后重新提交');
  let currentRef, currentIdentity;
  try {
    currentRef = await featureBaselineHash(current);
    currentIdentity = await featureIdentityHash(current);
  } catch { fail(409, '当前公开基线无效，请刷新后重新提交'); }
  if (currentRef !== baseline.base_ref || currentIdentity !== baseline.base_identity_ref) {
    fail(409, '公开基线几何或版本已变化，请刷新后重新提交');
  }
  if (baseline.base_source && baseline.base_source !== 'direct') {
    const meta = current && typeof current === 'object'
      && current.__ctamapProposalLookup && typeof current.__ctamapProposalLookup === 'object'
      ? current.__ctamapProposalLookup : null;
    if (!meta || meta.source !== baseline.base_source) {
      fail(409, '公开基线来源已变化，请刷新后重新提交');
    }
    if (baseline.base_source === 'native' && meta.precision !== 'native') {
      fail(409, '公开基线原生精度来源已变化，请刷新后重新提交');
    }
    const rootVersion = typeof meta.rootVersion === 'string' ? meta.rootVersion : '';
    const baseRootVersion = typeof meta.baseRootVersion === 'string' && meta.baseRootVersion
      ? meta.baseRootVersion
      : (typeof meta.parentVersion === 'string' && meta.parentVersion
        ? meta.parentVersion : rootVersion);
    // New rows bind the canonical base root. Already-existing legitimate rows
    // captured under the same live composite root/active tuple are accepted
    // without rewriting the immutable baseline row.
    const legacyComposite = rootVersion && rootVersion !== baseRootVersion
      && rootVersion === baseline.base_root_version;
    if (!baseline.base_root_version
      || (baseRootVersion !== baseline.base_root_version && !legacyComposite)) {
      fail(409, '公开基线根版本已变化，请刷新后重新提交');
    }
    const activeVersion = typeof meta.activeVersion === 'string' && meta.activeVersion
      ? meta.activeVersion : baseRootVersion;
    if (!baseline.base_active_version || activeVersion !== baseline.base_active_version) {
      fail(409, '公开基线活跃版本已变化，请刷新后重新提交');
    }
  }
}

async function create(request, env, db, account, lookupFeature) {
  guestSourceCheck(request, env);
  const raw = await body(request,4000000);
  const contact = contactOf(raw);
  const d = validate(raw);
  // Match exact server scope year/level + original featureId; same-code or
  // same-name ordinary features never match.
  rejectDisplayOnlyPrefectureTarget(d.year, d.level, d.featureId);
  const idempotencyKey = requestIdempotencyKey(request);
  if (typeof lookupFeature !== 'function') fail(503, '目录暂不可用');
  let feature; try { feature = await lookupFeature(d.year,d.level,d.province,d.featureId); } catch { fail(503, '目录暂不可用'); }
  if (feature === null) fail(404, '目标要素不存在');
  if (!feature || feature.type !== 'Feature' || !feature.properties || typeof feature.properties !== 'object' || Array.isArray(feature.properties)) fail(502, '目录返回的要素无效');
  const props=feature.properties, pick = names => { for (const k of names) if (typeof props[k] === 'string' || typeof props[k] === 'number') return String(props[k]).slice(0,10000); return null; };
  const names=['name','NAME','Name','名称','featureName'];
  const name=(pick(names) || '').slice(0,120);
  const rawOld = d.field === 'geometry' ? null : pick({name:names,code:['code','CODE','Code','adcode','ADCODE','adcode2020'],note:['note','NOTE','Note','备注','remark','REMARK','remarks']}[d.field]);
  const baseline = await captureProposalBaseline(db, { year:d.year, level:d.level, province:d.province, featureId:d.featureId, field:d.field }, feature, rawOld);
  const old = (d.field === 'name' || d.field === 'code') ? baseline.effectiveOld : rawOld;
  const dedupe=await hash(JSON.stringify([d.year,d.level,d.province,d.featureId,d.field,d.newValue]));
  const createdAt = new Date().toISOString();
  // Retain the approved old value/version binding and the modified value for
  // human review. Submissions never write formal proposal/review overlay tables.
  const queuedBaseline = {
    oldValue: old,
    baseRef: baseline.baseRef,
    identityRef: baseline.identityRef,
    baseSource: baseline.baseSource,
    basePrecision: baseline.basePrecision,
    baseRootVersion: baseline.baseRootVersion,
    baseActiveVersion: baseline.baseActiveVersion,
    baseGeoVersion: baseline.baseGeoVersion,
    baseAttrVersion: baseline.baseAttrVersion,
  };
  const evidence = [{ title: d.source }];
  checkProposalRow([contact.username, contact.email, d.year, d.level, d.province, d.featureId,
    name, d.field, old, d.newValue, d.reason, d.source, dedupe, createdAt,
    JSON.stringify(queuedBaseline), JSON.stringify(evidence)]);
  let queued;
  try {
    queued = await enqueueContribution(db, {
      kind: d.field === 'geometry' ? 'geometry' : 'attribute',
      username: contact.username,
      email: contact.email,
      origin: 'editor',
      target: { year: d.year, level: d.level, province: d.province, featureId: d.featureId },
      ...(d.field === 'geometry' ? {} : { field: d.field }),
      newValue: d.newValue,
      reason: d.reason,
      evidence,
      baseline: queuedBaseline,
      dedupeKey: dedupe,
      idempotencyKey,
    });
  } catch (error) { throw enqueueFailure(error); }
  if (!queued || typeof queued !== 'object' || typeof queued.id !== 'string' || !queued.id
    || queued.status !== 'pending') fail(503, '提案服务返回无效');
  const proposal = {
    id: queued.id, year: d.year, level: d.level, province: d.province, featureId: d.featureId,
    name, field: d.field, oldValue: old, newValue: d.newValue,
    status: 'pending', reason: d.reason, source: d.source,
    createdAt: typeof queued.createdAt === 'string' && queued.createdAt ? queued.createdAt : createdAt,
  };
  if (d.field === 'geometry') { proposal.geometryVerified=false; proposal.geometryWarning='几何改动未完成完整拓扑核验，仅供参考，未并入研究基线。'; }
  return json({proposal},201);
}
async function review(request, env, db, account, lookupFeature) {
  if (!account || !['reviewer','admin'].includes(account.role)) fail(403, '需要审阅权限');
  sourceCheck(request,env);
  const d=await body(request,65536); keys(d,['id','decision','reason']);
  if (!/^[0-9]{1,15}$/.test(String(d.id)) || !Number.isSafeInteger(Number(d.id)) || Number(d.id)<1 || !['accept','reject','revert'].includes(d.decision)) fail(400, '审阅内容无效');
  const reason=clean(d.reason,1000,true,d.decision==='reject');
  const requestId=request.headers.get('X-Request-Id');
  if (requestId !== null && !/^[A-Za-z0-9._:-]{1,128}$/.test(requestId)) fail(400, 'X-Request-Id 无效');
  const rh=await hash(JSON.stringify([Number(d.id),d.decision,reason]));
  const row=await db.prepare('SELECT * FROM web_proposals WHERE id=?').bind(Number(d.id)).first();
  if (!row) fail(404, '提案不存在');
  if (row.owner === account.id) fail(403, '不能审阅自己的提案');
  let independent = false;
  try { independent = await independentReviewer(db, row.owner, account.id) === true; } catch { independent = false; }
  if (!independent) fail(403, '不能审阅与自己身份关联的提案');
  const previous = async () => requestId ? db.prepare('SELECT proposal_id,request_hash FROM web_review_events WHERE actor=? AND request_id=?').bind(account.id,requestId).first() : null;
  const replay = async e => { if (e.request_hash !== rh || e.proposal_id !== Number(d.id)) fail(409, '请求标识已用于其他审阅'); const p=await db.prepare('SELECT * FROM web_proposals WHERE id=?').bind(d.id).first(); return json({proposal:result(p,true)}); };
  let old=await previous(); if (old) return replay(old);
  const target=d.decision==='accept'?'accepted':d.decision==='reject'?'rejected':'pending';
  if ((d.decision==='revert' && row.status==='pending') || (d.decision!=='revert' && row.status!=='pending')) {
    const last=await db.prepare('SELECT actor,action,reason,new_status FROM web_review_events WHERE proposal_id=? ORDER BY id DESC LIMIT 1').bind(row.id).first();
    if (!requestId && last && last.actor===account.id && last.action===d.decision && last.reason===reason && last.new_status===row.status) return json({proposal:result(row,true)});
    fail(409, '提案状态已发生变化，请刷新后重试');
  }
  const legacyOverlayMutation = (d.decision === 'accept' && row.status === 'pending')
    || (d.decision === 'revert' && row.status === 'accepted');
  if (legacyOverlayMutation && (adminPublishQueueBlocked(env, row, d.decision)
      || await hasAdminPublishReservation(db, 'web_proposal', row.id))) {
    fail(409, '公开地图属性修订已切换为管理员发布队列，旧审阅入口不直接改有效叠加；请在管理员后台批准并由本机发布读回后再查看');
  }
  if (phaseBlockedAttributeReview(env, row, d.decision)) {
    // Fail closed BEFORE any state-changing statement. The proposal stays
    // pending/accepted exactly as it was; no review event, patch, clock, R2
    // current pointer or accepted flag is written. When the phase root is
    // removed (full root active), the same reviewer can approve normally.
    fail(409, '当前阶段根不应用审后属性叠加，提案已保留原状态；请在完整根生效后重新审阅');
  }
  if (d.decision === 'accept' && (row.field === 'name' || row.field === 'code')) {
    await verifyApprovalBaseline(db, row, lookupFeature);
  }
  try { await db.prepare(`INSERT INTO web_review_events(proposal_id,actor,request_id,request_hash,action,expected_version,previous_status,new_status,reason,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)`).bind(row.id,account.id,requestId,rh,d.decision,row.version,row.status,target,reason,new Date().toISOString()).run(); }
  catch (e) { old=await previous(); if (old) return replay(old); const message=String(e); if (/baseline conflict/.test(message)) fail(409, '提案缺少有效基线版本，请重新提交后再审阅'); if (/version conflict/.test(message)) fail(409, '要素版本或审核序列已变化，请刷新后重试'); if (/review conflict|UNIQUE constraint failed/.test(message)) fail(409, '提案状态或待审去重发生冲突'); throw e; }
  return json({proposal:result(await db.prepare('SELECT * FROM web_proposals WHERE id=?').bind(row.id).first(),true)});
}
export async function handleProposals(request, env, lookupFeature) {
  try {
    const url=new URL(request.url);
    const path=url.pathname.replace(/\/$/,'');
    if (!['/api/proposals','/api/reviews'].includes(path)) return null;
    if (!env?.DB || typeof env.DB.prepare !== 'function') fail(503, '提案库暂不可用');
    if (!['GET','POST'].includes(request.method)) return json({error:'不支持的请求方法'},405,{Allow:'GET, POST'});
    let account=null;
    try { account=await authenticate(request,env,env.DB); }
    catch (error) {
      // Public reads (accepted list and target-filtered proposals) and guest
      // submissions do not depend on old client credentials.
      const publicRead = request.method==='GET' && (path==='/api/proposals'
        || (path==='/api/reviews'
          && url.searchParams.getAll('status').length===1 && url.searchParams.get('status')==='accepted'));
      const guestWrite = request.method==='POST' && path==='/api/proposals';
      if (!publicRead && !guestWrite) throw error;
    }
    if (request.method==='GET') return await list(request,env.DB,account,path==='/api/reviews');
    return path==='/api/proposals' ? await create(request,env,env.DB,account,lookupFeature) : await review(request,env,env.DB,account,lookupFeature);
  } catch (e) { return json({error:e instanceof HttpError ? e.message : '服务暂不可用'},e instanceof HttpError ? e.status : 503); }
}
