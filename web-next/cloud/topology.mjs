import { authenticate } from './session.mjs';
import { independentReviewer } from './review-identity.mjs';
import { replay, VersionConflictError, featureBaselineHash, featureIdentityHash } from './topology-core.mjs';
import { readContact, guestSourceOrigin } from './guest-access.mjs';
import { enqueueContribution } from './contribution-review.mjs';
import { isDisplayOnlyPrefecture } from '../src/atlas/displayCarriers.js';

const DISPLAY_ONLY_EDIT_ERROR = '该地级辅助面仅用于展示，不能作为真实行政区属性、几何或拓扑直接编辑；如有数据问题，请通过公开留言或独立 /api/v1/contributions 提交建议';
// Displayed verbatim by the editor submit panel (messages containing /api/ are
// filtered there), so keep this actionable without internal paths.
const TOPOLOGY_SIZE_LIMIT_ERROR = '当前范围数据过大，超过在线拓扑整层回放或保存上限；请改用单个要素的图形或属性提案，或通过公开留言提交修改说明';
// Match exact server scope year/level + original featureId. Full layer
// membership or extra entries in `versions` never reject an unrelated edit.
function rejectDisplayOnlyPrefectureTarget(year, level, featureId) {
  if (isDisplayOnlyPrefecture({ year, level, featureId })) fail(400, DISPLAY_ONLY_EDIT_ERROR);
}
export { featureBaselineHash, featureIdentityHash };

class HttpError extends Error { constructor(status, message) { super(message); this.status = status; } }
const fail = (status, message) => { throw new HttpError(status, message); };
function phaseMapActive(env) {
  // Mirror worker.mjs/native-features.mjs/proposals.mjs phase activation.
  // KEY-only is also treated as active so a misconfigured phase deployment
  // fails closed: topology approval must never mark geometry as effective
  // while the phase root intentionally does not apply topology_features.
  const rawSha = typeof env?.NATIVE_FEATURES_PHASE_ROOT_SHA256 === 'string'
    ? env.NATIVE_FEATURES_PHASE_ROOT_SHA256.trim() : '';
  const rawKey = typeof env?.NATIVE_FEATURES_PHASE_ROOT_KEY === 'string'
    ? env.NATIVE_FEATURES_PHASE_ROOT_KEY.trim() : '';
  return rawSha !== '' || rawKey !== '';
}
function phaseBlockedTopologyReview(env, row, decision) {
  if (!phaseMapActive(env)) return false;
  // Only decisions whose schema triggers write topology_features/topology_neighbors
  // are blocked. reject (and revert of a rejected batch) remains history-only.
  return (decision === 'accept' && row?.status === 'pending')
    || (decision === 'revert' && row?.status === 'accepted');
}

function adminPublishQueueActive(env) {
  return env?.ADMIN_PUBLISH_QUEUE_ENABLED === 'true';
}

function adminPublishQueueBlocked(env, row, decision) {
  if (!adminPublishQueueActive(env)) return false;
  // Legacy topology accept/revert would write topology_features/neighbors in
  // the effective overlay. Queue-enabled deployments route public approvals
  // through the admin publish job; reject remains history-only.
  return (decision === 'accept' && row?.status === 'pending')
    || (decision === 'revert' && row?.status === 'accepted');
}

async function hasAdminPublishReservation(db, kind, id) {
  // An approval/job row is authoritative even if the deployment flag is
  // missing or misconfigured: once an admin publish flow owns a proposal,
  // legacy topology review must never mutate the effective overlay for it.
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
const json = (data, status = 200, headers = {}) => Response.json(data, { status, headers: { 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', ...headers } });
const featureId = f => String(f?.properties?.featureId ?? f?.id ?? '');
const validId = id => typeof id === 'string' && /^[A-Za-z0-9_.:-]{1,256}$/.test(id);
const fields = ['featureId','code','name','level','provinceCode','provinceName','year','kind'];
function scope(year, level, province) {
  if (!/^\d{4}$/.test(String(year)) || +year < 1949 || +year > 2026 || !['province','prefecture','county'].includes(level) || typeof province !== 'string' || (level === 'province' ? province !== 'all' : !/^\d{6}$/.test(province))) fail(400, '范围无效');
  return { year: +year, level, province };
}
function text(value, max, required = true) {
  if (typeof value !== 'string' || value.length > max || (required && !value.trim()) || /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(value)) fail(400, '字段内容无效');
  return value.trim();
}
function origin(request, env, { requireOrigin = true, preferAuthOrigin = false } = {}) {
  let trustedOrigin;
  if (preferAuthOrigin) {
    trustedOrigin = guestSourceOrigin(env, fail);
  } else {
    let url; try { url = new URL(env.PUBLIC_ORIGIN); } catch { fail(503, '服务来源未配置'); }
    if (url.protocol !== 'https:' || url.origin !== env.PUBLIC_ORIGIN) fail(403, '请求来源无效');
    trustedOrigin = url.origin;
  }
  if (new URL(request.url).origin !== trustedOrigin || ['cross-site','same-site'].includes((request.headers.get('Sec-Fetch-Site') || '').toLowerCase())) fail(403, '请求来源无效');
  const header = request.headers.get('Origin');
  if (requireOrigin && header !== trustedOrigin) fail(403, '请求来源无效');
  if (!requireOrigin && header !== null && header !== trustedOrigin) fail(403, '请求来源无效');
  const ref = request.headers.get('Referer');
  if (ref) { try { if (new URL(ref).origin !== trustedOrigin) fail(403, '请求来源无效'); } catch { fail(403, '请求来源无效'); } }
}
async function body(request, max = 4000000) {
  if ((request.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase() !== 'application/json') fail(415, '仅接受 JSON');
  const length = request.headers.get('Content-Length');
  if (length !== null && (!/^\d+$/.test(length) || +length > max)) fail(413, '请求体过大');
  if (!request.body) fail(400, '请求体为空');
  const reader = request.body.getReader(), chunks = []; let size = 0;
  while (true) { const {value,done} = await reader.read(); if (done) break; size += value.length; if (size > max) { await reader.cancel(); fail(413, '请求体过大'); } chunks.push(value); }
  const bytes = new Uint8Array(size); let pos = 0; for (const chunk of chunks) { bytes.set(chunk,pos); pos += chunk.length; }
  let value; try { value = JSON.parse(new TextDecoder('utf-8', {fatal:true}).decode(bytes)); } catch { fail(400, 'JSON 无效'); }
  if (!value || typeof value !== 'object' || Array.isArray(value)) fail(400, '请求体无效');
  return value;
}
async function baseHash(collection) {
  const bytes = new TextEncoder().encode(JSON.stringify(collection));
  return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)), b => b.toString(16).padStart(2,'0')).join('');
}
async function checkBase(db, s, collection, create = false, digest = null) {
  const args = [s.year,s.level,s.province], hash = typeof digest === 'string' && /^[0-9a-f]{64}$/.test(digest) ? digest : await baseHash(collection);
  if (s.level === 'province') {
    const legacy = await db.prepare("SELECT 1 AS present FROM topology_features WHERE year=? AND level='province' AND province<>'all' UNION ALL SELECT 1 FROM topology_proposals WHERE year=? AND level='province' AND province<>'all' LIMIT 1").bind(s.year,s.year).first();
    if (legacy) fail(409, '省级旧分片修订需要迁移');
  }
  if (create) await db.prepare('INSERT INTO topology_base_locks(year,level,province,base_hash) VALUES(?,?,?,?) ON CONFLICT(year,level,province) DO NOTHING').bind(...args,hash).run();
  const lock = await db.prepare('SELECT base_hash FROM topology_base_locks WHERE year=? AND level=? AND province=?').bind(...args).first();
  if (lock && lock.base_hash !== hash) fail(409, '底图已改变，修订不可叠加');
  if (!lock) {
    const existing = await db.prepare('SELECT 1 AS present FROM topology_features WHERE year=? AND level=? AND province=? UNION ALL SELECT 1 FROM topology_proposals WHERE year=? AND level=? AND province=? LIMIT 1').bind(...args,...args).first();
    if (existing) fail(409, '原有修订缺少底图标识');
  }
}
// Public attribute overlay only accepts name/code. note and evidence remain in
// the review/proposal list; geometry is exclusively owned by topology replay.
const PUBLIC_ATTRIBUTE_FIELDS = ['name', 'code'];
function parseAcceptedPatch(text) {
  let patch;
  try { patch = JSON.parse(text); } catch { fail(409, '已审属性修订无效'); }
  if (!patch || typeof patch !== 'object' || Array.isArray(patch)) fail(409, '已审属性修订无效');
  const out = {};
  for (const key of Object.keys(patch)) {
    if (!PUBLIC_ATTRIBUTE_FIELDS.includes(key)) fail(409, '已审属性修订包含不允许的字段');
    const value = patch[key];
    if (typeof value !== 'string' || !value.trim() || value.length > (key === 'name' ? 120 : 64)) fail(409, '已审属性修订无效');
    if (key === 'code' && !/^[A-Za-z0-9_-]+$/.test(value)) fail(409, '已审属性修订无效');
    out[key] = value;
  }
  return out;
}

function snapshotFilter(s) {
  // Province-level public layer is keyed nationwide (topology province='all')
  // while attribute proposals carry a six-digit province; nationwide
  // prefecture/county reads (province='all') cover every province shard. Both
  // aggregate one year/level snapshot. Other scopes stay exact.
  if (s.level === 'province' || s.province === 'all') {
    return { sql: 'year=? AND level=?', params: [s.year, s.level] };
  }
  return { sql: 'year=? AND level=? AND province=?', params: [s.year, s.level, s.province] };
}

// Read overlay rows and the reproducible data/review clock from ONE SQLite
// statement so the returned revision always matches the returned feature data
// even if an approval/revert commits concurrently.
export async function readReviewedSnapshot(db, s) {
  const filter = snapshotFilter(s);
  const where = filter.sql;
  const sql = `SELECT
    (SELECT COALESCE(json_group_array(json_object('province',province,'feature_id',feature_id,'feature',feature,'version',version)),'[]')
       FROM topology_features WHERE ${where}) AS topology_json,
    (SELECT COALESCE(json_group_array(json_object('province',province,'feature_id',feature_id,'patch',patch,'version',version,'base_ref',base_ref,'base_identity_ref',base_identity_ref,'base_source',base_source,'base_precision',base_precision,'base_root_version',base_root_version,'base_active_version',base_active_version)),'[]')
       FROM reviewed_attribute_patches WHERE ${where} AND patch <> '{}') AS attributes_json,
    (SELECT COALESCE(json_group_array(json_object('province',province,'data',data_version,'review',review_version)),'[]')
       FROM reviewed_overlay_clock WHERE ${where}) AS clock_json`;
  let raw, legacy = false;
  try {
    raw = await db.prepare(sql).bind(...filter.params, ...filter.params, ...filter.params).first();
  } catch (error) {
    if (!/no such table/i.test(String(error))) throw error;
    legacy = true;
  }
  if (legacy || !raw || typeof raw.topology_json !== 'string') {
    // Deployment predating the attribute overlay migration (or a minimal
    // legacy-compatible adapter): keep legacy topology-only behavior.
    const rows = await db.prepare('SELECT feature_id,feature,version FROM topology_features WHERE year=? AND level=? AND province=?')
      .bind(s.year, s.level, s.province).all();
    const topology = Array.isArray(rows?.results) ? rows.results.map(r => ({
      province: s.province, feature_id: r.feature_id, feature: r.feature, version: r.version,
    })) : [];
    return {
      scope: { year: s.year, level: s.level, province: s.province },
      topology, attributes: [], applicable: topology.length > 0,
      scopeCount: topology.length, clock: { data: 0, review: 0 },
    };
  }
  const parseArray = (text, label) => {
    try {
      const value = JSON.parse(typeof text === 'string' ? text : '[]');
      if (!Array.isArray(value)) fail(503, `${label} 无效`);
      return value;
    } catch (error) { if (error instanceof HttpError) throw error; fail(503, `${label} 无效`); }
  };
  const topology = parseArray(raw?.topology_json, '拓扑修订').sort((a, b) => String(a.feature_id).localeCompare(String(b.feature_id)));
  const attributes = parseArray(raw?.attributes_json, '属性修订').sort((a, b) => String(a.feature_id).localeCompare(String(b.feature_id)));
  const clockRows = parseArray(raw?.clock_json, '审核时钟');
  let data = 0, review = 0;
  for (const row of clockRows) {
    const d = Number(row?.data), r = Number(row?.review);
    data += Number.isSafeInteger(d) && d > 0 ? d : 0;
    review += Number.isSafeInteger(r) && r > 0 ? r : 0;
  }
  return {
    scope: { year: s.year, level: s.level, province: s.province },
    topology, attributes, applicable: topology.length > 0 || attributes.length > 0,
    scopeCount: topology.length + attributes.length, clock: { data, review },
  };
}

// Cheap single-statement applicability/clock query for the Worker read path.
// Bind the response revision from applyReviewedOverlay/readReviewedSnapshot
// (same snapshot as the served features), not from this summary alone.
export async function reviewedOverlayState(db, s) {
  if (!db) return { applicable: false, scopeCount: 0, clock: { data: 0, review: 0 } };
  const filter = snapshotFilter(s);
  const where = filter.sql;
  const sql = `SELECT
    (SELECT COUNT(*) FROM topology_features WHERE ${where}) AS topology_count,
    (SELECT COUNT(*) FROM reviewed_attribute_patches WHERE ${where} AND patch <> '{}') AS attribute_count,
    (SELECT COALESCE(SUM(data_version),0) FROM reviewed_overlay_clock WHERE ${where}) AS data_version,
    (SELECT COALESCE(SUM(review_version),0) FROM reviewed_overlay_clock WHERE ${where}) AS review_version`;
  let row;
  try {
    row = await db.prepare(sql).bind(...filter.params, ...filter.params, ...filter.params, ...filter.params).first();
  } catch (error) {
    if (!/no such table/i.test(String(error))) throw error;
    const legacy = await db.prepare('SELECT 1 AS present FROM topology_features WHERE year=? AND level=? AND province=? LIMIT 1')
      .bind(s.year, s.level, s.province).first();
    const count = legacy ? 1 : 0;
    return { applicable: count > 0, scopeCount: count, clock: { data: 0, review: 0 } };
  }
  const topologyCount = Number.isSafeInteger(Number(row?.topology_count)) ? Number(row.topology_count) : 0;
  const attributeCount = Number.isSafeInteger(Number(row?.attribute_count)) ? Number(row.attribute_count) : 0;
  const data = Number.isSafeInteger(Number(row?.data_version)) && Number(row.data_version) > 0 ? Number(row.data_version) : 0;
  const review = Number.isSafeInteger(Number(row?.review_version)) && Number(row.review_version) > 0 ? Number(row.review_version) : 0;
  const scopeCount = Math.max(0, topologyCount) + Math.max(0, attributeCount);
  return { applicable: scopeCount > 0, scopeCount, clock: { data, review } };
}

export async function overlayClock(db, s) {
  return (await reviewedOverlayState(db, s)).clock;
}

export function overlayRevisionString(clock) {
  const data = Number.isSafeInteger(Number(clock?.data)) && Number(clock.data) > 0 ? Number(clock.data) : 0;
  const review = Number.isSafeInteger(Number(clock?.review)) && Number(clock.review) > 0 ? Number(clock.review) : 0;
  return `d${data}.r${review}`;
}

export async function applyReviewedOverlay(db, s, collection, { versioned = true, snapshot = null, includeAttributes = true, source = null, precision = null, version = null, activeVersion = null, baseDigest = null } = {}) {
  if (!collection || collection.type !== 'FeatureCollection' || !Array.isArray(collection.features)) throw new Error('invalid collection');
  const readSource = typeof source === 'string' ? source : null;
  const readPrecision = typeof precision === 'string' ? precision : null;
  const readVersion = typeof version === 'string' && version ? version : null;
  const readActiveVersion = typeof activeVersion === 'string' && activeVersion ? activeVersion : null;
  const nativeRead = readSource === 'native' || readPrecision === 'native';
  if (db) await checkBase(db, s, collection, false, baseDigest);
  const snap = db
    ? (snapshot || await readReviewedSnapshot(db, s))
    : { scope: { year: s.year, level: s.level, province: s.province }, topology: [], attributes: [], applicable: false, scopeCount: 0, clock: { data: 0, review: 0 } };
  if (snapshot && snap.scope && (snap.scope.year !== s.year || snap.scope.level !== s.level || snap.scope.province !== s.province)) {
    fail(409, '修订快照范围不匹配');
  }
  const rows = Array.isArray(snap.topology) ? snap.topology : [];
  const patchRows = includeAttributes && Array.isArray(snap.attributes) ? snap.attributes : [];
  const attributeRowCount = patchRows.length;
  const baseById = new Map();
  for (const base of collection.features) {
    const id = featureId(base);
    if (id && !baseById.has(id)) baseById.set(id, base);
  }
  const changed = new Map(rows.map(r => [r.feature_id, r]));
  const affected = new Set();
  const features = [];
  const add = (f, id, version) => {
    if (!f || f.type !== 'Feature' || !f.properties || featureId(f) !== id) throw new Error('invalid feature');
    const properties = Object.fromEntries(fields.filter(k => Object.hasOwn(f.properties,k)).map(k => [k,f.properties[k]]));
    if (versioned) properties.version = version;
    features.push({ ...f, properties });
  };
  for (const base of collection.features) {
    const id = featureId(base), row = changed.get(id);
    changed.delete(id);
    if (row) affected.add(id);
    if (!row || row.feature !== null) add(row ? JSON.parse(row.feature) : base, id, row ? row.version : 0);
  }
  for (const [id,row] of changed) {
    if (row.feature !== null) { affected.add(id); add(JSON.parse(row.feature), id, row.version); }
  }
  // Apply accepted attribute patches after topology replacement so name/code
  // changes compose per feature. Original precision is the only source: every
  // patch requires an exact full base_ref match, with no identity-only fallback.
  const patches = new Map();
  for (const row of patchRows) {
    if (!row || typeof row.feature_id !== 'string') continue;
    patches.set(row.feature_id, row);
  }
  if (patches.size) {
    for (const feature of features) {
      const id = featureId(feature);
      const row = patches.get(id);
      if (!row) continue;
      patches.delete(id);
      const patch = parseAcceptedPatch(row.patch);
      if (!Object.keys(patch).length) continue;
      const base = baseById.get(id);
      if (!base) continue; // no silent creation for a missing public identity
      const baseDigest = await featureBaselineHash(base);
      const matched = baseDigest === row.base_ref;
      if (matched && nativeRead) {
        if (row.base_source !== 'native' || row.base_precision !== 'native'
          || !row.base_root_version || !row.base_active_version) {
          fail(409, '已审属性修订缺少原生原始精度来源或版本绑定，禁止静默覆盖');
        }
        if (readVersion && row.base_root_version !== readVersion) {
          fail(409, '已审属性修订根版本与当前原生读取不一致，禁止静默覆盖');
        }
        if (readActiveVersion && row.base_active_version !== readActiveVersion) {
          fail(409, '已审属性修订活跃版本与当前原生读取不一致，禁止静默覆盖');
        }
      } else if (matched && readVersion && row.base_root_version !== readVersion) {
        fail(409, '已审属性修订版本与当前读取不一致，禁止静默覆盖');
      }
      if (!matched) fail(409, '已审属性修订与当前公开基线不匹配，禁止静默覆盖');
      feature.properties = { ...feature.properties, ...patch };
      affected.add(id);
    }
  }
  const count = affected.size;
  const snapshotCount = Number.isSafeInteger(Number(snap.scopeCount)) && Number(snap.scopeCount) >= 0 ? Number(snap.scopeCount) : rows.length + attributeRowCount;
  const clock = snap.clock && Number.isSafeInteger(Number(snap.clock.data)) && Number(snap.clock.review)
    ? { data: Math.max(0, Number(snap.clock.data)), review: Math.max(0, Number(snap.clock.review)) }
    : { data: 0, review: 0 };
  const report = {
    applied: count > 0,
    status: count > 0 ? 'applied' : 'none',
    count,
    scopeCount: snapshotCount,
  };
  return {
    collection: { ...collection, features },
    report,
    clock,
    overlayRevision: overlayRevisionString(clock),
  };
}

// Native-handler hook (minimal original-precision path): one active-scope
// snapshot, per-feature exact base_ref matching, and no collection-wide base
// lock. A stale patch for one changed feature is skipped with status:'conflict'
// instead of failing the whole map request 409; unrelated feature version
// changes never invalidate other features' patches.
export async function applyReviewedOverlayForNative(db, s, collection, { versioned = false, snapshot = null, includeAttributes = true, rootVersion = null, activeVersion = null } = {}) {
  if (!collection || collection.type !== 'FeatureCollection' || !Array.isArray(collection.features)) throw new Error('invalid collection');
  const emptyClock = { data: 0, review: 0 };
  const snap = db
    ? (snapshot || await readReviewedSnapshot(db, s))
    : { scope: { year: s.year, level: s.level, province: s.province }, topology: [], attributes: [], applicable: false, scopeCount: 0, clock: emptyClock };
  if (snapshot && snap.scope && (snap.scope.year !== s.year || snap.scope.level !== s.level || snap.scope.province !== s.province)) {
    fail(409, '修订快照范围不匹配');
  }
  const rows = Array.isArray(snap.topology) ? snap.topology : [];
  const patchRows = includeAttributes && Array.isArray(snap.attributes) ? snap.attributes : [];
  const baseById = new Map();
  for (const base of collection.features) {
    const id = featureId(base);
    if (id && !baseById.has(id)) baseById.set(id, base);
  }
  const changed = new Map(rows.map(r => [r.feature_id, r]));
  const affected = new Set();
  const features = [];
  const add = (f, id, version) => {
    if (!f || f.type !== 'Feature' || !f.properties || featureId(f) !== id) throw new Error('invalid feature');
    const properties = Object.fromEntries(fields.filter(k => Object.hasOwn(f.properties,k)).map(k => [k,f.properties[k]]));
    if (versioned) properties.version = version;
    features.push({ ...f, properties });
  };
  for (const base of collection.features) {
    const id = featureId(base), row = changed.get(id);
    changed.delete(id);
    if (row) affected.add(id);
    if (!row || row.feature !== null) add(row ? JSON.parse(row.feature) : base, id, row ? row.version : 0);
  }
  for (const [id,row] of changed) {
    if (row.feature !== null) { affected.add(id); add(JSON.parse(row.feature), id, row.version); }
  }
  const patches = new Map();
  for (const row of patchRows) {
    if (!row || typeof row.feature_id !== 'string') continue;
    patches.set(row.feature_id, row);
  }
  const readRootVersion = typeof rootVersion === 'string' && rootVersion ? rootVersion : null;
  const readActiveVersion = typeof activeVersion === 'string' && activeVersion ? activeVersion : null;
  let conflicts = 0;
  if (patches.size) {
    for (const feature of features) {
      const id = featureId(feature);
      const row = patches.get(id);
      if (!row) continue;
      patches.delete(id);
      const patch = parseAcceptedPatch(row.patch);
      if (!Object.keys(patch).length) continue;
      const base = baseById.get(id);
      if (!base) { conflicts += 1; continue; } // no silent creation for a missing public identity
      if (row.base_source !== 'native' || row.base_precision !== 'native'
        || !row.base_root_version || !row.base_active_version) {
        conflicts += 1;
        continue;
      }
      if (readRootVersion && row.base_root_version !== readRootVersion) {
        conflicts += 1;
        continue;
      }
      if (readActiveVersion && row.base_active_version !== readActiveVersion) {
        conflicts += 1;
        continue;
      }
      const baseDigest = await featureBaselineHash(base);
      if (baseDigest !== row.base_ref) {
        conflicts += 1; // stale old patch: skip this feature, keep the map reachable
        continue;
      }
      feature.properties = { ...feature.properties, ...patch };
      affected.add(id);
    }
  }
  const count = affected.size;
  const snapshotCount = Number.isSafeInteger(Number(snap.scopeCount)) && Number(snap.scopeCount) >= 0
    ? Number(snap.scopeCount) : rows.length + patchRows.length;
  const clock = snap.clock && Number.isSafeInteger(Number(snap.clock.data)) && Number.isSafeInteger(Number(snap.clock.review))
    ? { data: Math.max(0, Number(snap.clock.data)), review: Math.max(0, Number(snap.clock.review)) }
    : { data: 0, review: 0 };
  const status = conflicts > 0 ? 'conflict' : count > 0 ? 'applied' : 'none';
  return {
    collection: { ...collection, features },
    report: { applied: count > 0, status, count, scopeCount: snapshotCount },
    clock,
    overlayRevision: overlayRevisionString(clock),
    conflicts,
  };
}

// Apply only accepted attribute patches to already-active native features.
// `referenceFeatures` must be the active original-precision native features
// WITHOUT reviewed topology replacement, because proposal baselines bind to
// the active native source feature (base root + active incremental updates).
// Exact full base_ref plus root/active version bindings are required; stale or
// cross-source rows are skipped as conflicts so the anonymous map stays
// reachable and the expired feature remains unchanged.
export async function applyReviewedAttributesToFeatures(features, referenceFeatures, snapshot, { rootVersion = null, activeVersion = null, enforceNative = true } = {}) {
  if (!Array.isArray(features)) throw new Error('invalid features');
  const referenceById = new Map();
  for (const base of (Array.isArray(referenceFeatures) ? referenceFeatures : [])) {
    const id = featureId(base);
    if (id && !referenceById.has(id)) referenceById.set(id, base);
  }
  const rows = Array.isArray(snapshot?.attributes) ? snapshot.attributes : [];
  const patches = new Map();
  for (const row of rows) {
    if (!row || typeof row.feature_id !== 'string') continue;
    patches.set(row.feature_id, row);
  }
  const readRootVersion = typeof rootVersion === 'string' && rootVersion ? rootVersion : null;
  const readActiveVersion = typeof activeVersion === 'string' && activeVersion ? activeVersion : null;
  let appliedCount = 0;
  let conflicts = 0;
  if (patches.size) {
    for (const feature of features) {
      const id = featureId(feature);
      const row = patches.get(id);
      if (!row) continue;
      patches.delete(id);
      const patch = parseAcceptedPatch(row.patch);
      if (!Object.keys(patch).length) continue;
      const base = referenceById.get(id);
      if (!base) { conflicts += 1; continue; }
      if (enforceNative) {
        if (row.base_source !== 'native' || row.base_precision !== 'native'
          || typeof row.base_root_version !== 'string' || !row.base_root_version
          || typeof row.base_active_version !== 'string' || !row.base_active_version) {
          conflicts += 1;
          continue;
        }
        if (readRootVersion && row.base_root_version !== readRootVersion) {
          conflicts += 1;
          continue;
        }
        if (readActiveVersion && row.base_active_version !== readActiveVersion) {
          conflicts += 1;
          continue;
        }
      } else if (readRootVersion && row.base_root_version !== readRootVersion) {
        conflicts += 1;
        continue;
      }
      const baseDigest = await featureBaselineHash(base);
      if (baseDigest !== row.base_ref) {
        conflicts += 1;
        continue;
      }
      feature.properties = { ...feature.properties, ...patch };
      appliedCount += 1;
    }
  }
  const status = conflicts > 0 ? 'conflict' : appliedCount > 0 ? 'applied' : 'none';
  return { features, applied: appliedCount > 0, count: appliedCount, conflicts, status };
}

// Nationwide package reads merge per-province shards. Read ONE nationwide
// snapshot for response revision/clock, then slice it by province for each
// base-lock/checkBase group so returned data and revision always match.
export async function applyReviewedOverlayNationwide(db, year, level, collection, { versioned = false } = {}) {
  if (!collection || collection.type !== 'FeatureCollection' || !Array.isArray(collection.features)) throw new Error('invalid collection');
  const emptyClock = { data: 0, review: 0 };
  if (!db) {
    return {
      collection, report: { applied: false, status: 'none', count: 0, scopeCount: 0 },
      clock: emptyClock, overlayRevision: overlayRevisionString(emptyClock),
    };
  }
  const snapshot = await readReviewedSnapshot(db, { year, level, province: 'all' });
  const groups = new Map();
  for (let index = 0; index < collection.features.length; index += 1) {
    const code = collection.features[index]?.properties?.provinceCode;
    if (typeof code !== 'string' || !/^[0-9]{6}$/.test(code)) continue;
    if (!groups.has(code)) groups.set(code, []);
    groups.get(code).push(index);
  }
  let count = 0;
  const features = [];
  if (groups.size) {
    const replaced = new Map();
    const removed = new Set();
    const extras = [];
    for (const code of [...groups.keys()].sort()) {
      const indexes = groups.get(code);
      const group = indexes.map((index) => collection.features[index]);
      const groupSnapshot = {
        ...snapshot,
        scope: { year, level, province: code },
        topology: snapshot.topology.filter((row) => row.province === code),
        attributes: snapshot.attributes.filter((row) => row.province === code),
        scopeCount: undefined,
      };
      const applied = await applyReviewedOverlay(
        db, { year, level, province: code },
        { type: 'FeatureCollection', features: group },
        { versioned, snapshot: groupSnapshot },
      );
      count += applied.report.count;
      const byId = new Map();
      for (const feature of applied.collection.features) {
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
    for (let index = 0; index < collection.features.length; index += 1) {
      if (removed.has(index)) continue;
      features.push(replaced.get(index) ?? collection.features[index]);
    }
    features.push(...extras);
  } else {
    features.push(...collection.features);
  }
  const report = {
    applied: count > 0,
    status: count > 0 ? 'applied' : 'none',
    count,
    scopeCount: Number.isSafeInteger(Number(snapshot.scopeCount)) ? Number(snapshot.scopeCount) : 0,
  };
  return {
    collection: { ...collection, features },
    report,
    clock: snapshot.clock,
    overlayRevision: overlayRevisionString(snapshot.clock),
  };
}

export async function overlay(db, s, collection, versioned = true) {
  // Preserve legacy topology-only overlay/raw-base semantics. Accepted public
  // attribute patches are layered separately by the native read path.
  return (await applyReviewedOverlay(db, s, collection, { versioned, includeAttributes: false })).collection;
}
async function identity(request, env, reviewer = false) {
  const account = await authenticate(request, env, env.DB);
  if (!account) fail(401, '请先登录');
  if (reviewer && !['reviewer','admin'].includes(account.role)) fail(403, '需要审阅权限');
  return account;
}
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
    ? error.message.slice(0, 200) : '拓扑提案服务暂不可用';
  return new HttpError(status, message);
}
export async function handleTopology(request, env, loadBase) {
  try {
    const url = new URL(request.url), reviews = url.pathname.replace(/\/$/,'').endsWith('/reviews');
    if (!['GET','POST'].includes(request.method)) return json({error:'不支持的请求方法'},405,{Allow:'GET, POST'});
    if (!reviews && request.method === 'GET') {
      for (const key of ['year','level','province']) if (url.searchParams.getAll(key).length !== 1) fail(400, '查询参数无效');
      const s = scope(url.searchParams.get('year'),url.searchParams.get('level'),url.searchParams.get('province'));
      const applied = await applyReviewedOverlay(env.DB, s, await loadBase(s.year,s.level,s.province));
      return json({
        ...applied.collection,
        reviewedOverlay: applied.report,
      });
    }
    if (!env.DB || typeof env.DB.prepare !== 'function') fail(503, '拓扑数据库暂不可用');
    if (reviews) {
      const account = await identity(request, env, true);
      if (request.method === 'GET') {
        const status = url.searchParams.get('status');
        if (!['pending','accepted'].includes(status) || url.searchParams.getAll('status').length !== 1) fail(400, 'status 无效');
        const rows = await env.DB.prepare('SELECT id,year,level,province,reason,source,status,changes FROM topology_proposals WHERE status=? ORDER BY id DESC LIMIT 1000').bind(status).all();
        return json({items:rows.results.map(r => ({...r,changes:JSON.parse(r.changes)}))});
      }
      origin(request,env);
      const d = await body(request);
      if (!Number.isSafeInteger(Number(d.id)) || Number(d.id) < 1 || !['accept','reject','revert'].includes(d.decision)) fail(400, '审阅内容无效');
      const reason = text(d.reason,1000,d.decision === 'reject');
      const row = await env.DB.prepare('SELECT id,owner,status,version,year,level,province FROM topology_proposals WHERE id=?').bind(Number(d.id)).first();
      if (!row) fail(404, '提案不存在');
      if (row.owner === account.id) fail(403, '不能审阅自己的提案');
      let independent = false;
      try { independent = await independentReviewer(env.DB, row.owner, account.id) === true; } catch { independent = false; }
      if (!independent) fail(403, '不能审阅与自己身份关联的提案');
      const legacyOverlayMutation = (d.decision === 'accept' && row.status === 'pending')
        || (d.decision === 'revert' && row.status === 'accepted');
      if (legacyOverlayMutation && (adminPublishQueueBlocked(env, row, d.decision)
          || await hasAdminPublishReservation(env.DB, 'topology_proposal', row.id))) {
        fail(409, '公开地图拓扑修订已切换为管理员发布队列，旧审阅入口不直接改有效叠加；请在管理员后台批准并由本机发布读回后再查看');
      }
      if (phaseBlockedTopologyReview(env, row, d.decision)) {
        // Fail closed before checkBase/loadBase and before any state-changing
        // statement. No topology_review_events, topology_features,
        // topology_neighbors, topology_base_locks or R2 current.json write.
        fail(409, '当前阶段根不应用已审拓扑几何，提案已保留原状态；请在完整根生效后重新审阅');
      }
      const reviewScope = scope(row.year,row.level,row.province);
      await checkBase(env.DB,reviewScope,await loadBase(row.year,row.level,row.province));
      try { await env.DB.prepare('INSERT INTO topology_review_events(proposal_id,actor,action,expected_version,reason,created_at) VALUES(?,?,?,?,?,?)').bind(row.id,account.id,d.decision,row.version,reason,new Date().toISOString()).run(); }
      catch (e) { if (/conflict/i.test(String(e))) fail(409, '提案状态或要素版本冲突'); throw e; }
      return json({id:row.id,status:d.decision === 'accept' ? 'accepted' : d.decision === 'reject' ? 'rejected' : 'pending'});
    }
    // Guest/Agent topology submission: no old client credential dependency.
    // Every submission is written only to the isolated pending review queue;
    // no topology_features/neighbors/base-lock/formal proposal row is written.
    origin(request, env, { requireOrigin: false, preferAuthOrigin: true });
    const d = await body(request);
    const contact = contactOf(d);
    const idempotencyKey = requestIdempotencyKey(request);
    const s = scope(d.year,d.level,d.province), reason = text(d.reason,1000), source = text(d.source,200);
    if (!validId(d.selectedId) || !Array.isArray(d.ops) || !d.ops.length || !d.versions || typeof d.versions !== 'object' || Array.isArray(d.versions)) fail(400, '拓扑请求无效');
    rejectDisplayOnlyPrefectureTarget(s.year, s.level, d.selectedId);
    const base = await loadBase(s.year,s.level,s.province);
    // Hash the raw base once and reuse it for the base-lock check and the
    // queued baseline; large-province layers otherwise serialize twice.
    const baseDigest = await baseHash(base);
    // Geometry replay operates on the topology layer; accepted attribute
    // patches remain layered after topology replacement so reverting an
    // attribute patch restores its accepted before_patch instead of a stale
    // value captured inside a topology row.
    const collection = (await applyReviewedOverlay(env.DB, s, base, { versioned: true, includeAttributes: false, baseDigest })).collection;
    let result;
    try { result = replay({features:collection.features,selectedId:d.selectedId,ops:d.ops,versions:d.versions}); }
    catch (e) {
      if (e instanceof VersionConflictError) fail(409, e.message);
      if (e?.message === '数据体积超限') fail(413, TOPOLOGY_SIZE_LIMIT_ERROR);
      fail(400, '拓扑操作或版本无效');
    }
    if (!result || !Array.isArray(result.changes) || !result.changes.length || !result.neighbors || typeof result.neighbors !== 'object' || Array.isArray(result.neighbors)) fail(400, '拓扑结果无效');
    const originals = new Map(collection.features.map(f => [featureId(f),f])), seen = new Set();
    for (const c of result.changes) {
      const original = originals.get(c.id);
      if (!validId(c.id) || seen.has(c.id) || !Number.isSafeInteger(c.version) || c.version !== (original?.properties.version ?? 0) || JSON.stringify(c.before) !== JSON.stringify(original ?? null) || featureId(c.after) !== c.id || c.after?.type !== 'Feature') fail(409, '要素或版本不匹配');
      seen.add(c.id);
    }
    // Reject only when the replayed operations truly touch a display-only
    // carrier (selected target or any actually changed/affected feature), not
    // merely because the full layer or `versions` mentions one.
    for (const id of seen) rejectDisplayOnlyPrefectureTarget(s.year, s.level, id);
    const old = {};
    for (const [id, neighbors] of Object.entries(result.neighbors)) {
      if (!validId(id) || !seen.has(id) || !Array.isArray(neighbors) || new Set(neighbors).size !== neighbors.length || neighbors.some(n => !validId(n) || (!originals.has(n) && !seen.has(n)) || n === id)) fail(400, '邻接关系无效');
      const rows = await env.DB.prepare('SELECT neighbor_id FROM topology_neighbors WHERE year=? AND level=? AND province=? AND feature_id=? ORDER BY neighbor_id').bind(s.year,s.level,s.province,id).all();
      old[id] = rows.results.map(r => r.neighbor_id);
    }
    const newValue = { ops: d.ops, changes: result.changes, neighbors: result.neighbors, versions: d.versions };
    const baseline = {
      selectedId: d.selectedId,
      versions: d.versions,
      oldVersions: Object.fromEntries(result.changes.map(c => [c.id, c.version])),
      oldNeighbors: old,
      baseHash: baseDigest,
      baseSource: 'native',
    };
    const lookup = base?.__ctamapProposalLookup ?? base?.features?.__ctamapProposalLookup;
    if (lookup) {
      if (typeof lookup.source === 'string' && lookup.source) baseline.baseSource = lookup.source;
      if (typeof lookup.precision === 'string') baseline.basePrecision = lookup.precision;
      if (typeof lookup.rootVersion === 'string') baseline.baseRootVersion = lookup.rootVersion;
      if (typeof lookup.baseRootVersion === 'string') baseline.baseRootVersion = lookup.baseRootVersion;
      else if (typeof lookup.parentVersion === 'string' && lookup.parentVersion) baseline.baseRootVersion = lookup.parentVersion;
      if (typeof lookup.activeVersion === 'string') baseline.baseActiveVersion = lookup.activeVersion;
    }
    const evidence = [{ title: source }];
    const dedupeKey = await baseHash([s.year, s.level, s.province, d.selectedId, d.ops, d.versions, newValue.changes]);
    const payload = {
      kind: 'topology',
      username: contact.username,
      email: contact.email,
      origin: 'editor',
      target: { year: s.year, level: s.level, province: s.province, featureId: d.selectedId },
      newValue,
      reason,
      evidence,
      baseline,
      dedupeKey,
      idempotencyKey,
    };
    const bytes = new TextEncoder().encode(JSON.stringify(payload)).length;
    if (bytes > 1900000) fail(413, TOPOLOGY_SIZE_LIMIT_ERROR);
    let queued;
    try { queued = await enqueueContribution(env.DB, payload); }
    catch (error) { throw enqueueFailure(error); }
    if (!queued || typeof queued !== 'object' || typeof queued.id !== 'string' || !queued.id
      || queued.status !== 'pending') fail(503, '拓扑提案服务返回无效');
    return json({id:queued.id,status:'pending'},201);
  } catch (e) { return json({error:e instanceof HttpError || e?.status ? e.message : '拓扑服务暂不可用'},e instanceof HttpError || e?.status ? e.status : 503); }
}
