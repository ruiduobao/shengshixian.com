// Pages integration: call only for /api/proposals and /api/reviews.
// DB stores the proposal tables; Access identities need no users/sessions tables.
// A legacy editor ctamap_session cookie is still accepted through session.mjs.
import { authenticate } from './session.mjs';
import { independentReviewer } from './review-identity.mjs';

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
function sourceCheck(request, env) {
  let configured;
  try { configured = new URL(env.PUBLIC_ORIGIN); } catch { fail(503, '服务来源未配置'); }
  if (configured.protocol !== 'https:' || configured.origin !== env.PUBLIC_ORIGIN || configured.username || configured.password) fail(503, '服务来源配置无效');
  if (new URL(request.url).origin !== configured.origin) fail(403, '请求来源无效');
  const origin = request.headers.get('Origin');
  const referer = request.headers.get('Referer');
  if (origin !== configured.origin) fail(403, '请求来源无效');
  if (referer) { try { if (new URL(referer).origin !== configured.origin) fail(403, '请求来源无效'); } catch { fail(403, '请求来源无效'); } }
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
  keys(d, ['year','level','province','featureId','field','newValue','reason','source']);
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
async function limit(db, subject) {
  const window = Math.floor(Date.now()/3600000);
  const row = await db.prepare(`INSERT INTO web_rate_limits(subject,window,count) VALUES(?,?,1) ON CONFLICT(subject,window) DO UPDATE SET count=count+1 WHERE count<8 RETURNING count`).bind(subject,window).first();
  if (!row) fail(429, '提交过于频繁，请稍后再试');
}
async function posting(request, env, db, account) {
  if (!['authenticated','turnstile'].includes(env.PROPOSALS_POSTING_MODE)) fail(503, '提交服务未配置');
  await limit(db, account.id);
  if (env.PROPOSALS_POSTING_MODE === 'turnstile') {
    const token = request.headers.get('X-Turnstile-Token');
    if (!env.TURNSTILE_SECRET || !env.TURNSTILE_HOSTNAMES) fail(503, '验证服务未配置');
    if (!token || token.length > 2048) fail(403, '需要人机验证');
    let data; try { const response = await fetch('https://challenges.cloudflare.com/turnstile/v0/siteverify', { method:'POST', body:new URLSearchParams({ secret:env.TURNSTILE_SECRET, response:token }), signal:AbortSignal.timeout(5000) }); if (!response.ok) throw Error(); data=await response.json(); } catch { fail(503, '验证服务暂不可用'); }
    const hosts = env.TURNSTILE_HOSTNAMES.split(',').map(x => x.trim());
    if (data.success !== true || data.action !== 'ctamap_proposal' || !hosts.includes(data.hostname) || data.hostname !== new URL(env.PUBLIC_ORIGIN).hostname) fail(403, '人机验证失败');
  }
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
async function list(request, db, account, reviews) {
  const q = new URL(request.url).searchParams;
  for (const k of q.keys()) if (!['status','year','featureId','history','cursor'].includes(k) || q.getAll(k).length !== 1 || (!reviews && ['status','history','cursor'].includes(k))) fail(400, '查询参数无效');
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
      oldValue:r.field === 'code' ? historyCode(r.old_value) : r.field === 'name' ? historyName(r.old_value) : null,
      newValue:r.field === 'code' ? historyCode(r.new_value) : r.field === 'name' ? historyName(r.new_value) : null,
      source:historySource(r.source), createdAt:r.created_at, reviewedAt:r.reviewed_at,
      ...(r.field === 'geometry' ? {status:'accepted',geometryVerified:false} : {}) })),
      nextCursor: rows.results.length > 1000 ? page[page.length-1].id : null });
  }
  const rows = await db.prepare(`SELECT * FROM web_proposals ${where.length ? 'WHERE '+where.join(' AND ') : ''} ORDER BY id DESC LIMIT 1000`).bind(...args).all();
  return json({ proposals: rows.results.map(r => result(r, !reviews || !!reviewer)) });
}
async function create(request, env, db, account, lookupFeature) {
  if (!account) fail(401, '请先登录');
  sourceCheck(request, env);
  const d = validate(await body(request,4000000));
  await posting(request,env,db,account);
  if (typeof lookupFeature !== 'function') fail(503, '目录暂不可用');
  let feature; try { feature = await lookupFeature(d.year,d.level,d.province,d.featureId); } catch { fail(503, '目录暂不可用'); }
  if (feature === null) fail(404, '目标要素不存在');
  if (!feature || feature.type !== 'Feature' || !feature.properties || typeof feature.properties !== 'object' || Array.isArray(feature.properties)) fail(502, '目录返回的要素无效');
  const props=feature.properties, pick = names => { for (const k of names) if (typeof props[k] === 'string' || typeof props[k] === 'number') return String(props[k]).slice(0,10000); return null; };
  const names=['name','NAME','Name','名称','featureName'];
  const name=(pick(names) || '').slice(0,120);
  const old = d.field === 'geometry' ? null : pick({name:names,code:['code','CODE','Code','adcode','ADCODE','adcode2020'],note:['note','NOTE','Note','备注','remark','REMARK','remarks']}[d.field]);
  const dedupe=await hash(JSON.stringify([d.year,d.level,d.province,d.featureId,d.field,d.newValue]));
  const values=[account.id,d.year,d.level,d.province,d.featureId,name,d.field,old,d.newValue,d.reason,d.source,dedupe,new Date().toISOString()];
  checkProposalRow(values);
  let row; try { row=await db.prepare(`INSERT INTO web_proposals(owner,year,level,province,feature_id,name,field,old_value,new_value,reason,source,dedupe_key,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *`).bind(...values).first(); } catch (e) { if (String(e).includes('UNIQUE constraint failed')) fail(409, '已存在相同内容的待审议提案'); throw e; }
  return json({proposal:result(row,true)},201);
}
async function review(request, env, db, account) {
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
  try { await db.prepare(`INSERT INTO web_review_events(proposal_id,actor,request_id,request_hash,action,expected_version,previous_status,new_status,reason,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)`).bind(row.id,account.id,requestId,rh,d.decision,row.version,row.status,target,reason,new Date().toISOString()).run(); }
  catch (e) { old=await previous(); if (old) return replay(old); if (/review conflict|UNIQUE constraint failed/.test(String(e))) fail(409, '提案状态或待审去重发生冲突'); throw e; }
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
      // The accepted list is public; a bad cookie or auth outage must not block it.
      const publicAccepted=request.method==='GET' && path==='/api/reviews' &&
        url.searchParams.getAll('status').length===1 && url.searchParams.get('status')==='accepted';
      if (!publicAccepted) throw error;
    }
    if (request.method==='GET') return await list(request,env.DB,account,path==='/api/reviews');
    return path==='/api/proposals' ? await create(request,env,env.DB,account,lookupFeature) : await review(request,env,env.DB,account);
  } catch (e) { return json({error:e instanceof HttpError ? e.message : '服务暂不可用'},e instanceof HttpError ? e.status : 503); }
}
