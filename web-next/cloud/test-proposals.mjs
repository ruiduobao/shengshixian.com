import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { handleProposals } from './proposals.mjs';

function setup() {
  const sql = new DatabaseSync(':memory:');
  sql.exec(`CREATE TABLE users(id TEXT PRIMARY KEY,role TEXT,disabled INTEGER); CREATE TABLE sessions(hash TEXT PRIMARY KEY,user_id TEXT,expires_at TEXT);`);
  sql.exec(readFileSync(new URL('./schema.sql', import.meta.url), 'utf8'));
  const db={ prepare(query) { return { bind(...params) { return {
    async first() { return sql.prepare(query).get(...params) ?? null; },
    async all() { return {results:sql.prepare(query).all(...params)}; },
    async run() { return sql.prepare(query).run(...params); },
  }; } }; } };
  for (const [id,role,char] of [['alice','user','a'],['bob','user','b'],['reviewer','reviewer','r']]) {
    sql.prepare('INSERT INTO users VALUES(?,?,0)').run(id,role);
    sql.prepare('INSERT INTO sessions VALUES(?,?,?)').run(createHash('sha256').update(char.repeat(43)).digest('hex'),id,'2099-01-01T00:00:00.000Z');
  }
  const env={DB:db,PUBLIC_ORIGIN:'https://example.test',PROPOSALS_POSTING_MODE:'authenticated'};
  const lookup=async () => ({type:'Feature',properties:{name:'原名称',code:'123'}});
  async function call(path,{method='GET',who,body,headers={}}={}) {
    const h=new Headers(headers); if (who) h.set('Cookie',`ctamap_session=${who.repeat(43)}`);
    if (method==='POST') { if (!h.has('Origin')) h.set('Origin','https://example.test'); h.set('Content-Type','application/json'); }
    const response=await handleProposals(new Request(`https://example.test${path}`,{method,headers:h,body:typeof body==='string'?body:body===undefined?undefined:JSON.stringify(body)}),env,lookup);
    return {status:response.status, data:await response.json()};
  }
  return {sql,env,call};
}
const proposal={year:1950,level:'county',province:'110000',featureId:'a1',field:'name',newValue:'新名称',reason:'私人理由',source:'私人来源'};

test('账户隔离、审阅授权、公开字段和幂等',async () => {
  const {call,sql}=setup();
  assert.equal((await call('/api/proposals',{method:'POST',body:proposal})).status,401);
  let r=await call('/api/proposals',{method:'POST',who:'a',body:proposal}); assert.equal(r.status,201); const id=r.data.proposal.id;
  assert.equal((await call('/api/proposals',{method:'POST',who:'a',body:proposal})).status,409);
  assert.equal((await call('/api/proposals',{who:'b'})).data.proposals.length,0);
  assert.equal((await call('/api/reviews?status=pending',{who:'b'})).status,403);
  assert.equal((await call('/api/reviews?status=accepted')).data.proposals.length,0);
  const decision={id,decision:'accept',reason:'内部意见'};
  assert.equal((await call('/api/reviews',{method:'POST',who:'b',body:decision})).status,403);
  r=await call('/api/reviews',{method:'POST',who:'r',body:decision,headers:{'X-Request-Id':'req-1'}}); assert.equal(r.status,200); assert.equal(r.data.proposal.status,'accepted');
  assert.equal((await call('/api/reviews',{method:'POST',who:'r',body:decision,headers:{'X-Request-Id':'req-1'}})).status,200);
  assert.equal((await call('/api/reviews',{method:'POST',who:'r',body:decision})).status,200);
  assert.equal((await call('/api/reviews',{method:'POST',who:'r',body:{...decision,reason:'不同'},headers:{'X-Request-Id':'req-1'}})).status,409);
  assert.equal(sql.prepare('SELECT count(*) n FROM web_review_events').get().n,1);
  r=await call('/api/reviews?status=accepted'); assert.equal(r.data.proposals.length,1);
  assert.equal(r.data.proposals[0].newValue,'新名称');
  for (const k of ['reason','source','reviewReason','owner','dedupe_key']) assert.equal(Object.hasOwn(r.data.proposals[0],k),false);
  assert.equal((await call('/api/reviews',{method:'POST',who:'r',body:{id,decision:'reject',reason:'x'}})).status,409);
  assert.equal((await call('/api/reviews',{method:'POST',who:'r',body:{id,decision:'revert',reason:''}})).status,200);
  assert.equal((await call('/api/reviews?status=accepted')).data.proposals.length,0);
});

test('提案整行按 UTF-8 字节限制，超限时不写入提案',async () => {
  const {call,sql}=setup();
  const point=[1.123456789,2.123456789];
  const count=Math.floor(1894500/(JSON.stringify(point).length+1));
  const geometry=JSON.stringify({type:'Polygon',coordinates:[[...Array(count).fill(point),point]]});
  const base={...proposal,field:'geometry',newValue:geometry,reason:'x'};
  assert.equal((await call('/api/proposals',{method:'POST',who:'a',body:base})).status,201);
  // The geometry is unchanged; multibyte metadata alone pushes the row past the limit.
  const rejected=await call('/api/proposals',{method:'POST',who:'a',body:{...base,reason:'理'.repeat(1000)}});
  assert.equal(rejected.status,413);
  assert.match(rejected.data.error,/提案数据过大/);
  assert.equal(sql.prepare('SELECT count(*) n FROM web_proposals').get().n,1);
  const oversized=JSON.stringify({type:'Polygon',coordinates:[[...Array(80000).fill(point),point]]});
  assert.equal((await call('/api/proposals',{method:'POST',who:'a',body:{...base,newValue:oversized}})).status,413);
});

test('来源、字段和配置默认拒绝，且不回显敏感输入',async () => {
  const {call,env}=setup();
  assert.equal((await call('/api/proposals',{method:'POST',who:'a',body:proposal,headers:{Origin:'https://evil.test'}})).status,403);
  const bad=await call('/api/proposals',{method:'POST',who:'a',body:{...proposal,password:'secret-value'}}); assert.equal(bad.status,400); assert.equal(JSON.stringify(bad).includes('secret-value'),false);
  const duplicate=JSON.stringify(proposal).replace('"year":1950','"year":1950,"year":1951');
  assert.equal((await call('/api/proposals',{method:'POST',who:'a',body:duplicate})).status,400);
  env.PROPOSALS_POSTING_MODE=''; assert.equal((await call('/api/proposals',{method:'POST',who:'a',body:proposal})).status,503);
  env.PROPOSALS_POSTING_MODE='turnstile'; assert.equal((await call('/api/proposals',{method:'POST',who:'a',body:proposal})).status,503);
});

test('公开历史按状态和目标过滤，并隐藏敏感来源及几何坐标',async () => {
  const {call}=setup();
  async function submit(data) {
    const r=await call('/api/proposals',{method:'POST',who:'a',body:{...proposal,...data}});
    assert.equal(r.status,201); return r.data.proposal.id;
  }
  async function accept(id) {
    assert.equal((await call('/api/reviews',{method:'POST',who:'r',body:{id,decision:'accept',reason:'私人审阅理由'}})).status,200);
  }
  const codeId=await submit({field:'code',newValue:'abc_123',source:'secret@example.com?token=secret'});
  const nameId=await submit({featureId:'a2',newValue:'新城区',source:'内部资料'});
  const geomId=await submit({featureId:'a3',field:'geometry',newValue:JSON.stringify({type:'Polygon',coordinates:[[[0,0],[1,0],[1,1],[0,0]]]})});
  await submit({featureId:'pending',field:'code',newValue:'pending'});
  await accept(codeId); await accept(nameId); await accept(geomId);
  let r=await call('/api/reviews?status=accepted&history=1');
  assert.equal(r.status,200); assert.deepEqual(r.data.history.map(x=>x.id).sort(),[codeId,nameId,geomId].sort());
  assert.equal(r.data.nextCursor,null);
  const geom=r.data.history.find(x=>x.id===geomId);
  assert.equal(geom.status,'accepted'); assert.equal(geom.geometryVerified,false);
  assert.equal(geom.oldValue,null); assert.equal(geom.newValue,null);
  const code=r.data.history.find(x=>x.id===codeId);
  assert.deepEqual(Object.keys(code),['id','year','level','province','featureId','name','field','oldValue','newValue','source','createdAt','reviewedAt']);
  assert.equal(code.newValue,'abc_123'); assert.equal(code.source,null); assert.equal(code.name,'原名称');
  const name=r.data.history.find(x=>x.id===nameId); assert.equal(name.newValue,'新城区'); assert.equal(name.oldValue,'原名称');
  assert.doesNotMatch(JSON.stringify(r.data),/secret|私人|coordinates|\[\[\[/);
  r=await call('/api/reviews?status=accepted&history=1&year=1950&featureId=a1');
  assert.deepEqual(r.data.history.map(x=>x.id),[codeId]);
  assert.deepEqual((await call('/api/reviews?status=accepted&history=1&year=1951')).data.history,[]);
  assert.equal((await call('/api/reviews?history=1')).status,400);
  assert.equal((await call('/api/reviews?status=accepted&history=0')).status,400);
  assert.equal((await call('/api/reviews?status=accepted&history=1&history=1')).status,400);
  assert.equal((await call('/api/proposals?history=1',{who:'a'})).status,400);
  assert.equal((await call('/api/reviews',{method:'POST',who:'r',body:{id:codeId,decision:'revert',reason:''}})).status,200);
  assert.deepEqual((await call('/api/reviews?status=accepted&history=1&featureId=a1')).data.history,[]);
});

test('历史来源和名称只公开符合规则的值',async () => {
  const {call,sql}=setup();
  const insert=sql.prepare(`INSERT INTO web_proposals(owner,year,level,province,feature_id,name,field,old_value,new_value,reason,source,status,dedupe_key,created_at,reviewed_at) VALUES('a',1950,'county','110000',?,'基线名','name','原城区',?,'私人',?,'accepted',?,'2020-01-01','2020-01-02')`);
  const sources=[
    ['https://www.gov.cn/zhengce/2020-01/01/content_123.htm',true],
    ['https://x.gov.cn/',true], ['国发〔2020〕12号',true],
    ['https://gov.cn/notice',false], ['http://www.gov.cn/a',false],
    ['https://www.gov.cn.evil.test/a',false], ['https://user@www.gov.cn/a',false],
    ['https://www.gov.cn/a?token=abc',false], ['https://www.gov.cn/a#private',false],
    ['https://www.gov.cn/a?',false], ['https://www.gov.cn/%61',false],
    ['联系人张某 13800000000',false], ['国发〔2020〕12号 联系人张某',false],
  ];
  sources.forEach(([source],i)=>insert.run(`f${i}`,i===0?'<script>alert(1)</script>':'新城区',source,`d${i}`));
  const r=await call('/api/reviews?status=accepted&history=1'); assert.equal(r.status,200);
  for (let i=0;i<sources.length;i++) {
    const item=r.data.history.find(x=>x.featureId===`f${i}`);
    assert.equal(item.name,'基线名'); assert.equal(item.oldValue,'原城区');
    assert.equal(item.source,sources[i][1]?sources[i][0]:null);
    assert.equal(item.newValue,i===0?null:'新城区');
  }
  assert.doesNotMatch(JSON.stringify(r.data),/<script>|联系人|token=abc/);
});

test('历史游标翻页超过一千条且不重复或遗漏',async () => {
  const {call,sql}=setup();
  sql.exec(`WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<1005)
    INSERT INTO web_proposals(owner,year,level,province,feature_id,name,field,old_value,new_value,reason,source,status,dedupe_key,created_at,reviewed_at)
    SELECT 'a',1950,'county','110000','f'||x,'基线','code','old','new','private','private','accepted','key'||x,'2020','2021' FROM n`);
  const first=await call('/api/reviews?status=accepted&history=1&year=1950');
  assert.equal(first.status,200); assert.equal(first.data.history.length,1000);
  assert.equal(first.data.nextCursor,first.data.history.at(-1).id);
  const second=await call(`/api/reviews?status=accepted&history=1&year=1950&cursor=${first.data.nextCursor}`);
  assert.equal(second.data.history.length,5); assert.equal(second.data.nextCursor,null);
  assert.equal(new Set([...first.data.history,...second.data.history].map(x=>x.id)).size,1005);
  assert.equal((await call('/api/reviews?status=accepted&history=1&cursor=0')).status,400);
  assert.equal((await call('/api/reviews?status=accepted&history=1&cursor=9007199254740992')).status,400);
  assert.equal((await call('/api/reviews?status=accepted&cursor=1')).status,400);
  assert.deepEqual((await call('/api/reviews?status=accepted&history=1&cursor=1')).data.history,[]);
});

test('审阅人不能采纳、驳回或撤回自己的提案',async () => {
  const {call,sql}=setup();
  const own=await call('/api/proposals',{method:'POST',who:'r',body:proposal});
  assert.equal(own.status,201); const id=own.data.proposal.id;
  for (const decision of ['accept','reject','revert']) {
    const r=await call('/api/reviews',{method:'POST',who:'r',body:{id,decision,reason:'理由'},headers:{'X-Request-Id':`own-${decision}`}});
    assert.equal(r.status,403);
  }
  assert.equal(sql.prepare('SELECT status FROM web_proposals WHERE id=?').get(id).status,'pending');
  assert.equal(sql.prepare('SELECT count(*) n FROM web_review_events').get().n,0);
  assert.deepEqual((await call('/api/proposals',{who:'a'})).data.proposals,[]);
  sql.prepare('INSERT INTO users VALUES(?,?,0)').run('other-reviewer','reviewer');
  sql.prepare('INSERT INTO sessions VALUES(?,?,?)').run(createHash('sha256').update('x'.repeat(43)).digest('hex'),'other-reviewer','2099-01-01T00:00:00.000Z');
  assert.equal((await call('/api/reviews',{method:'POST',who:'x',body:{id,decision:'accept',reason:''}})).status,200);
  assert.equal((await call('/api/reviews',{method:'POST',who:'r',body:{id,decision:'revert',reason:''}})).status,403);
  assert.equal(sql.prepare('SELECT status FROM web_proposals WHERE id=?').get(id).status,'accepted');
});

test('回退与待审重复的数据库冲突保持原状态',async () => {
  const {call,sql}=setup();
  const first=await call('/api/proposals',{method:'POST',who:'a',body:proposal}); const id=first.data.proposal.id;
  await call('/api/reviews',{method:'POST',who:'r',body:{id,decision:'accept',reason:''}});
  assert.equal((await call('/api/proposals',{method:'POST',who:'a',body:proposal})).status,201);
  assert.equal((await call('/api/reviews',{method:'POST',who:'r',body:{id,decision:'revert',reason:''}})).status,409);
  assert.equal(sql.prepare('SELECT status FROM web_proposals WHERE id=?').get(id).status,'accepted');
  assert.equal(sql.prepare('SELECT count(*) n FROM web_review_events').get().n,1);
});
