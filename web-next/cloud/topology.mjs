import { authenticate } from './session.mjs';
import { replay, VersionConflictError } from './topology-core.mjs';

class HttpError extends Error { constructor(status, message) { super(message); this.status = status; } }
const fail = (status, message) => { throw new HttpError(status, message); };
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
function origin(request, env) {
  let url; try { url = new URL(env.PUBLIC_ORIGIN); } catch { fail(503, '服务来源未配置'); }
  if (url.protocol !== 'https:' || url.origin !== env.PUBLIC_ORIGIN || new URL(request.url).origin !== url.origin || request.headers.get('Origin') !== url.origin || ['cross-site','same-site'].includes((request.headers.get('Sec-Fetch-Site') || '').toLowerCase())) fail(403, '请求来源无效');
  const ref = request.headers.get('Referer');
  if (ref) { try { if (new URL(ref).origin !== url.origin) fail(403, '请求来源无效'); } catch { fail(403, '请求来源无效'); } }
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
async function checkBase(db, s, collection, create = false) {
  const args = [s.year,s.level,s.province], hash = await baseHash(collection);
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
export async function overlay(db, s, collection, versioned = true) {
  if (db) await checkBase(db,s,collection);
  const rows = db ? (await db.prepare('SELECT feature_id,feature,version FROM topology_features WHERE year=? AND level=? AND province=?').bind(s.year,s.level,s.province).all()).results : [];
  const changed = new Map(rows.map(r => [r.feature_id,r]));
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
    if (!row || row.feature !== null) add(row ? JSON.parse(row.feature) : base, id, row ? row.version : 0);
  }
  for (const [id,row] of changed) if (row.feature !== null) add(JSON.parse(row.feature),id,row.version);
  return { ...collection, features };
}
async function identity(request, env, reviewer = false) {
  const account = await authenticate(request, env, env.DB);
  if (!account) fail(401, '请先登录');
  if (reviewer && !['reviewer','admin'].includes(account.role)) fail(403, '需要审阅权限');
  return account;
}
export async function handleTopology(request, env, loadBase) {
  try {
    const url = new URL(request.url), reviews = url.pathname.replace(/\/$/,'').endsWith('/reviews');
    if (!['GET','POST'].includes(request.method)) return json({error:'不支持的请求方法'},405,{Allow:'GET, POST'});
    if (!reviews && request.method === 'GET') {
      for (const key of ['year','level','province']) if (url.searchParams.getAll(key).length !== 1) fail(400, '查询参数无效');
      const s = scope(url.searchParams.get('year'),url.searchParams.get('level'),url.searchParams.get('province'));
      return json(await overlay(env.DB,s,await loadBase(s.year,s.level,s.province)));
    }
    if (!env.DB || typeof env.DB.prepare !== 'function') fail(503, '拓扑数据库暂不可用');
    const account = await identity(request,env,reviews);
    if (reviews && request.method === 'GET') {
      const status = url.searchParams.get('status');
      if (!['pending','accepted'].includes(status) || url.searchParams.getAll('status').length !== 1) fail(400, 'status 无效');
      const rows = await env.DB.prepare('SELECT id,year,level,province,reason,source,status,changes FROM topology_proposals WHERE status=? ORDER BY id DESC LIMIT 1000').bind(status).all();
      return json({items:rows.results.map(r => ({...r,changes:JSON.parse(r.changes)}))});
    }
    origin(request,env);
    const d = await body(request);
    if (reviews) {
      if (!Number.isSafeInteger(Number(d.id)) || Number(d.id) < 1 || !['accept','reject','revert'].includes(d.decision)) fail(400, '审阅内容无效');
      const reason = text(d.reason,1000,d.decision === 'reject');
      const row = await env.DB.prepare('SELECT id,owner,status,version,year,level,province FROM topology_proposals WHERE id=?').bind(Number(d.id)).first();
      if (!row) fail(404, '提案不存在');
      if (row.owner === account.id) fail(403, '不能审阅自己的提案');
      const reviewScope = scope(row.year,row.level,row.province);
      await checkBase(env.DB,reviewScope,await loadBase(row.year,row.level,row.province));
      try { await env.DB.prepare('INSERT INTO topology_review_events(proposal_id,actor,action,expected_version,reason,created_at) VALUES(?,?,?,?,?,?)').bind(row.id,account.id,d.decision,row.version,reason,new Date().toISOString()).run(); }
      catch (e) { if (/conflict/i.test(String(e))) fail(409, '提案状态或要素版本冲突'); throw e; }
      return json({id:row.id,status:d.decision === 'accept' ? 'accepted' : d.decision === 'reject' ? 'rejected' : 'pending'});
    }
    const s = scope(d.year,d.level,d.province), reason = text(d.reason,1000), source = text(d.source,200);
    if (!validId(d.selectedId) || !Array.isArray(d.ops) || !d.ops.length || !d.versions || typeof d.versions !== 'object' || Array.isArray(d.versions)) fail(400, '拓扑请求无效');
    const base = await loadBase(s.year,s.level,s.province);
    const collection = await overlay(env.DB,s,base);
    let result;
    try { result = replay({features:collection.features,selectedId:d.selectedId,ops:d.ops,versions:d.versions}); }
    catch (e) { if (e instanceof VersionConflictError) fail(409, e.message); fail(400, '拓扑操作或版本无效'); }
    if (!result || !Array.isArray(result.changes) || !result.changes.length || !result.neighbors || typeof result.neighbors !== 'object' || Array.isArray(result.neighbors)) fail(400, '拓扑结果无效');
    const originals = new Map(collection.features.map(f => [featureId(f),f])), seen = new Set();
    for (const c of result.changes) {
      const original = originals.get(c.id);
      if (!validId(c.id) || seen.has(c.id) || !Number.isSafeInteger(c.version) || c.version !== (original?.properties.version ?? 0) || JSON.stringify(c.before) !== JSON.stringify(original ?? null) || featureId(c.after) !== c.id || c.after?.type !== 'Feature') fail(409, '要素或版本不匹配');
      seen.add(c.id);
    }
    const old = {};
    for (const [id, neighbors] of Object.entries(result.neighbors)) {
      if (!validId(id) || !seen.has(id) || !Array.isArray(neighbors) || new Set(neighbors).size !== neighbors.length || neighbors.some(n => !validId(n) || (!originals.has(n) && !seen.has(n)) || n === id)) fail(400, '邻接关系无效');
      const rows = await env.DB.prepare('SELECT neighbor_id FROM topology_neighbors WHERE year=? AND level=? AND province=? AND feature_id=? ORDER BY neighbor_id').bind(s.year,s.level,s.province,id).all();
      old[id] = rows.results.map(r => r.neighbor_id);
    }
    const values = [account.id,s.year,s.level,s.province,reason,source,JSON.stringify(result.changes),JSON.stringify(result.neighbors),JSON.stringify(old),new Date().toISOString()];
    // Leave space for the generated id, default columns, and SQLite record overhead.
    const rowBytes = values.reduce((sum, value) => sum + new TextEncoder().encode(String(value)).length, 1024);
    if (rowBytes > 1900000) fail(413, '拓扑提案数据过大，无法保存');
    await checkBase(env.DB,s,base,true);
    const row = await env.DB.prepare('INSERT INTO topology_proposals(owner,year,level,province,reason,source,changes,neighbors,old_neighbors,created_at) VALUES(?,?,?,?,?,?,?,?,?,?) RETURNING id').bind(...values).first();
    return json({id:row.id,status:'pending'},201);
  } catch (e) { return json({error:e instanceof HttpError || e?.status ? e.message : '拓扑服务暂不可用'},e instanceof HttpError || e?.status ? e.status : 503); }
}
