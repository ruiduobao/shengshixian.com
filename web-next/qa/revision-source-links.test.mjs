import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import {
  REVISION_SOURCE_BLOCK_TEXT,
  REVISION_SOURCE_MAX,
  REVISION_SOURCE_MISSING_NOTE,
  parseRevisionSource,
  revisionSourceBlockLabel,
  summarizeRevisionProvenance
} from '../src/atlas/revisionSource.js'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const COMPONENT = path.join(ROOT, 'src/components/RevisionSource.vue')
const TIMELINE = path.join(ROOT, 'src/components/RevisionTimeline.vue')

// 与 worker/local 公开 history 契约同形的精简样例；不含线上数据或私有字段值。
const HISTORY_ITEMS = [
  {
    id: 101,
    year: 2002,
    level: 'county',
    province: '330000',
    featureId: 'f1',
    name: '余杭区',
    field: 'name',
    oldValue: '余杭市',
    newValue: '余杭区',
    source: '国函〔2001〕13号',
    createdAt: '2026-12-20T01:02:03Z',
    reviewedAt: '2026-12-21T04:05:06Z'
  },
  {
    id: 102,
    year: 2002,
    level: 'county',
    province: '330000',
    featureId: 'f2',
    name: '示例区',
    field: 'code',
    oldValue: '330184',
    newValue: '330110',
    source: 'https://www.gov.cn/gongbao/content/2001/content_60695.htm',
    createdAt: '2026-12-20T01:02:03Z',
    reviewedAt: '2026-12-21T04:05:06Z'
  },
  {
    id: 103,
    year: 2002,
    level: 'county',
    province: '330000',
    featureId: 'f3',
    name: '示例区',
    field: 'note',
    oldValue: null,
    newValue: null,
    source: null,
    createdAt: '2026-12-20T01:02:03Z',
    reviewedAt: '2026-12-21T04:05:06Z'
  },
  {
    id: 104,
    year: 2002,
    level: 'county',
    province: '330000',
    featureId: 'f4',
    name: '示例区',
    field: 'geometry',
    oldValue: null,
    newValue: null,
    source: 'https://xzqh.mca.gov.cn/map',
    createdAt: '2026-12-20T01:02:03Z',
    reviewedAt: '2026-12-21T04:05:06Z',
    status: 'accepted',
    geometryVerified: false
  }
]

test('worker/local history 公开记录：仅规范来源可点击，缺失明确提示', () => {
  const doc = summarizeRevisionProvenance(HISTORY_ITEMS[0])
  assert.equal(doc.hasSource, true)
  assert.equal(doc.hasLink, false)
  assert.equal(doc.missingNote, '')
  assert.deepEqual(doc.source.segments, [{ type: 'text', text: '国函〔2001〕13号' }])
  assert.equal(doc.source.linkCount, 0)
  assert.equal(doc.source.blockedCount, 0)
  assert.equal(JSON.stringify(doc).includes('href'), false)

  const link = summarizeRevisionProvenance(HISTORY_ITEMS[1])
  assert.equal(link.hasSource, true)
  assert.equal(link.hasLink, true)
  assert.equal(link.source.linkCount, 1)
  assert.equal(link.source.blockedCount, 0)
  assert.deepEqual(link.source.segments, [{
    type: 'link',
    text: 'https://www.gov.cn/gongbao/content/2001/content_60695.htm',
    href: 'https://www.gov.cn/gongbao/content/2001/content_60695.htm',
    hostname: 'www.gov.cn',
    scheme: 'https',
    officialHttp: false
  }])

  const missing = summarizeRevisionProvenance(HISTORY_ITEMS[2])
  assert.equal(missing.hasSource, false)
  assert.equal(missing.hasLink, false)
  assert.deepEqual(missing.source.segments, [])
  assert.equal(missing.missingNote, REVISION_SOURCE_MISSING_NOTE)

  const geometry = summarizeRevisionProvenance(HISTORY_ITEMS[3])
  assert.equal(geometry.source.linkCount, 1)
  assert.equal(geometry.source.segments[0].href, 'https://xzqh.mca.gov.cn/map')
  assert.equal(geometry.source.segments[0].officialHttp, false)
})

test('公开来源白名单：公文号与无 query/hash/凭据/端口的 https gov.cn 链接', () => {
  const allowed = [
    ['国发〔2020〕12号', '国发〔2020〕12号', false],
    ['民政部公告〔2026〕1号', '民政部公告〔2026〕1号', false],
    ['https://www.gov.cn/zhengce/2020-01/01/content_123.htm', 'https://www.gov.cn/zhengce/2020-01/01/content_123.htm', true],
    ['https://x.gov.cn/', 'https://x.gov.cn/', true],
    ['https://www.gov.cn', 'https://www.gov.cn/', true],
    ['https://WWW.GOV.CN/a', 'https://www.gov.cn/a', true]
  ]
  for (const [value, expectedText, isLink] of allowed) {
    const parsed = parseRevisionSource(value)
    assert.equal(parsed.linkCount, isLink ? 1 : 0, value)
    assert.equal(parsed.blockedCount, 0, value)
    assert.equal(parsed.redacted, false, value)
    const segment = parsed.segments[0]
    assert.equal(segment.type, isLink ? 'link' : 'text', value)
    assert.equal(segment.text, expectedText, value)
    if (isLink) {
      assert.equal(segment.href, expectedText, value)
      assert.equal(segment.hostname, new URL(expectedText).hostname, value)
      assert.equal(segment.scheme, 'https', value)
      assert.equal(segment.officialHttp, false, value)
    } else {
      assert.equal('href' in segment, false, value)
    }
  }
  // 长度边界：201 位一律不展示；恰好 200 位的规范链接仍可点击。
  const exact = `https://www.gov.cn/${'a'.repeat(REVISION_SOURCE_MAX - 'https://www.gov.cn/'.length)}`
  assert.equal(exact.length, REVISION_SOURCE_MAX)
  assert.equal(parseRevisionSource(exact).linkCount, 1)
  assert.equal(parseRevisionSource(`${exact}a`).blockedCount, 1)
})

test('非公开/非法来源整段隐藏：无 href、不回显路径凭据文本', () => {
  const rejected = [
    ['https://gov.cn/notice', ['gov.cn/notice']],
    ['http://www.gov.cn/a', ['http://www.gov.cn/a']],
    ['http://xzqh.mca.gov.cn/description?dcpid=2001', ['dcpid=2001', 'xzqh.mca.gov.cn']],
    ['https://www.gov.cn.evil.test/a', ['evil.test']],
    ['https://user@www.gov.cn/a', ['user@']],
    ['https://user:pass@www.gov.cn/a', ['user:pass', 'pass']],
    ['https://www.gov.cn:443/a', [':443']],
    ['https://www.gov.cn/a?token=abc', ['token=abc', 'abc']],
    ['https://www.gov.cn/a#private', ['#private', 'private']],
    ['https://www.gov.cn/a?', ['a?']],
    ['https://www.gov.cn/%61', ['%61']],
    ['https://www.gov.cn/a b', ['a b']],
    ['https://example.com/a', ['example.com']],
    ['https://127.0.0.1/a', ['127.0.0.1']],
    ['https://foo.local/a', ['foo.local']],
    ['www.gov.cn/a', ['www.gov.cn/a']],
    ['javascript:alert(1)', ['alert(1)']],
    ['data:text/html,<script>alert(1)</script>', ['<script>', 'alert(1)']],
    ['file:///C:/Users/alice/secret.txt', ['alice', 'secret.txt', 'Users']],
    ['D:\\CTAmap\\work\\private\\source.json', ['CTAmap', 'private', 'source.json']],
    ['<local-ctamap>/work/private/source.json', ['CTAmap', 'private', 'source.json']],
    ['/home/alice/private.txt', ['alice', 'private.txt']],
    ['research/internal/foo.json', ['research', 'internal', 'foo.json']],
    ['runtime/private/db.sqlite', ['runtime', 'db.sqlite']],
    ['../secret.txt', ['secret.txt']],
    ['api_key=sk-abc123456789', ['api_key', 'sk-abc123456789']],
    ['Authorization: Bearer token-secret', ['Authorization', 'token-secret']],
    ['alice@example.com', ['alice@example.com']],
    ['联系人张某 13800000000', ['联系人', '13800000000']],
    ['国发〔2020〕12号 联系人张某', ['联系人']],
    ['<script>alert(1)</script>', ['<script>', 'alert(1)']],
    ['secret', ['secret']]
  ]
  for (const [value, tails] of rejected) {
    const parsed = parseRevisionSource(value)
    assert.equal(parsed.linkCount, 0, value)
    assert.equal(parsed.blockedCount, 1, value)
    assert.equal(parsed.redacted, true, value)
    assert.equal(parsed.segments.length, 1, value)
    assert.equal(parsed.segments[0].type, 'blocked', value)
    assert.equal(parsed.segments[0].text, REVISION_SOURCE_BLOCK_TEXT, value)
    assert.equal('href' in parsed.segments[0], false, value)
    const out = JSON.stringify(parsed)
    assert.equal(out.includes('http'), false, value)
    assert.equal(out.includes('href'), false, value)
    for (const tail of tails) assert.equal(out.includes(tail), false, `${value} 泄漏 ${tail}`)
  }
  assert.equal(revisionSourceBlockLabel('not-public-source'), '非公开或非规范来源，未启用链接')

  for (const value of [null, undefined, '', '   ']) {
    const parsed = parseRevisionSource(value)
    assert.deepEqual(parsed, {
      segments: [],
      linkCount: 0,
      blockedCount: 0,
      officialHttpCount: 0,
      redacted: false
    })
  }
  for (const value of [{ text: 'https://www.gov.cn/ok' }, ['https://www.gov.cn/ok'], 42, true]) {
    const parsed = parseRevisionSource(value)
    assert.equal(parsed.linkCount, 0)
    assert.equal(parsed.blockedCount, 1)
    assert.equal(JSON.stringify(parsed).includes('www.gov.cn'), false)
  }
})

test('仅 history 视图信任 source；匿名 accepted 缺省不编造来源、不透传未授权字段', () => {
  const sentinels = [
    'PRIVATE_REASON_9f3',
    'PRIVATE_REVIEW_REASON_8a2',
    'PRIVATE_OWNER_7b1',
    'PRIVATE_DEDUPE_6c',
    'PRIVATE_HASH_5d',
    'PRIVATE_SOURCE_KEYS_4e',
    'PRIVATE_TOKEN_3f',
    'PRIVATE_PATH_2e'
  ]
  const raw = {
    id: 101,
    year: 2002,
    level: 'county',
    province: '330000',
    featureId: 'f1',
    name: '余杭区',
    field: 'name',
    oldValue: '余杭市',
    newValue: '余杭区',
    source: 'https://www.gov.cn/gongbao/content/2001/content_60695.htm',
    createdAt: '2026-12-20T01:02:03Z',
    reviewedAt: '2026-12-21T04:05:06Z',
    reason: sentinels[0],
    reviewReason: sentinels[1],
    owner: sentinels[2],
    dedupe_key: sentinels[3],
    contentHash: sentinels[4],
    source_keys: sentinels[5],
    token: sentinels[6],
    internalPath: `D:\\CTAmap\\${sentinels[7]}`
  }
  const history = summarizeRevisionProvenance(raw)
  assert.equal(history.source.linkCount, 1)
  const serialized = JSON.stringify(history)
  for (const sentinel of sentinels) assert.equal(serialized.includes(sentinel), false, sentinel)
  for (const key of ['reason', 'reviewReason', 'owner', 'dedupe_key', 'contentHash', 'source_keys', 'token', 'internalPath', 'createdAt', 'reviewedAt', 'oldValue', 'newValue']) {
    assert.equal(key in history, false, key)
  }

  // 匿名 GET /api/reviews?status=accepted 普通列表按契约不含 source，不得用其它字段编造。
  const anonymousAccepted = {
    id: 7,
    year: 2002,
    level: 'county',
    province: '330000',
    featureId: 'f7',
    name: 'PRIVATE_NAME_6b',
    field: 'name',
    oldValue: 'PRIVATE_OLD_5a',
    newValue: 'PRIVATE_NEW_4b',
    status: 'accepted',
    reviewedAt: '2026-12-21T04:05:06Z',
    reviewReason: 'PRIVATE_REVIEW_REASON_3c'
  }
  const acceptedInfo = summarizeRevisionProvenance(anonymousAccepted)
  assert.equal(acceptedInfo.hasSource, false)
  assert.equal(acceptedInfo.hasLink, false)
  assert.equal(acceptedInfo.missingNote, REVISION_SOURCE_MISSING_NOTE)
  const acceptedOut = JSON.stringify(acceptedInfo)
  for (const leak of ['PRIVATE_NAME_6b', 'PRIVATE_OLD_5a', 'PRIVATE_NEW_4b', 'PRIVATE_REVIEW_REASON_3c', 'href', '余杭区']) {
    assert.equal(acceptedOut.includes(leak), false, leak)
  }

  // 非 history 视图即使被直接塞入 source 字段也不渲染为来源。
  for (const view of ['accepted', 'diffs', 'public']) {
    const info = summarizeRevisionProvenance(raw, { view })
    assert.equal(info.hasSource, false, view)
    assert.equal(info.source.segments.length, 0, view)
    assert.equal(JSON.stringify(info).includes('href'), false, view)
    assert.equal(info.missingNote, REVISION_SOURCE_MISSING_NOTE, view)
  }

  for (const malformed of [null, undefined, [], 'https://www.gov.cn/ok', 7]) {
    const info = summarizeRevisionProvenance(malformed)
    assert.equal(info.hasSource, false)
    assert.equal(info.missingNote, REVISION_SOURCE_MISSING_NOTE)
    assert.equal(JSON.stringify(info).includes('www.gov.cn'), false)
  }
})

test('组件与候选时间线：无 v-html、外链安全属性、缺依据文案与最小接入', () => {
  const component = fs.readFileSync(COMPONENT, 'utf8')
  assert.ok(component.includes('summarizeRevisionProvenance'))
  assert.ok(component.includes('revisionSourceBlockLabel'))
  assert.ok(component.includes('target="_blank"'))
  assert.ok(component.includes('rel="noopener noreferrer nofollow"'))
  assert.ok(component.includes("part.type === 'link'"))
  assert.ok(component.includes("part.type === 'blocked'"))
  assert.ok(component.includes('info.missingNote'))
  assert.equal(component.includes('v-html'), false)
  assert.equal(component.includes('innerHTML'), false)
  assert.equal(/https?:\/\//.test(component), false)

  const timeline = fs.readFileSync(TIMELINE, 'utf8')
  assert.ok(timeline.includes("import RevisionSource from './RevisionSource.vue'"))
  assert.ok(timeline.includes("summarizeRevisionProvenance(raw, { view: 'history' })"))
  assert.ok(timeline.includes('<RevisionSource :review="item" view="history" />'))
  assert.ok(timeline.includes("new URLSearchParams({ status: 'accepted', history: '1' })"))
  assert.equal(timeline.includes('textOf(raw.source'), false)
  assert.equal(timeline.includes("{{ item.source || '未注明依据' }}"), false)
  assert.equal(timeline.includes('v-html'), false)
  assert.equal(timeline.includes('{{ item.source'), false)
})

test('原时间线精确请求 accepted history=1，且不信任匿名或私密字段', () => {
  const timeline = fs.readFileSync(TIMELINE, 'utf8')
  assert.match(timeline, /const API_PATH = '\/api\/reviews'/)
  const endpointBlock = timeline.match(/function endpoint\(year, cursor\) \{([\s\S]*?)\n\}/)
  assert.ok(endpointBlock, 'endpoint 函数缺失')
  const paramsCall = endpointBlock[1].match(/new URLSearchParams\(\{([^}]*)\}\)/)
  assert.ok(paramsCall, 'endpoint 未使用固定查询参数')
  const pairs = [...paramsCall[1].matchAll(/(\w+)\s*:\s*'([^']+)'/g)]
    .map((match) => [match[1], match[2]])
  assert.deepEqual(pairs, [['status', 'accepted'], ['history', '1']])
  assert.match(endpointBlock[1], /if \(year\) params\.set\('year', String\(year\)\)/)
  assert.match(endpointBlock[1], /if \(cursor\) params\.set\('cursor', cursor\)/)
  assert.match(endpointBlock[1], /return `\$\{API_PATH\}\?\$\{params\.toString\(\)\}`/)
  assert.match(timeline, /fetch\(endpoint\(year, cursor\), \{/)
  assert.equal(/status:\s*'(?:pending|rejected|all)'/.test(endpointBlock[1]), false)
  assert.equal(/history:\s*'0'/.test(endpointBlock[1]), false)

  const sentinels = [
    'https://www.gov.cn/private-source',
    'D:\\CTAmap\\private\\source.json',
    'https://www.gov.cn/source-url',
    '国发〔2020〕12号',
    'PRIVATE_REASON_1',
    'PRIVATE_REVIEW_REASON_2',
    'PRIVATE_REVIEWER_3',
    'private@example.com',
    'PRIVATE_KEY_PATH_4'
  ]
  const spoofed = {
    id: 9,
    year: 2002,
    status: 'accepted',
    source: null,
    privateSource: sentinels[0],
    private_source: sentinels[1],
    sourceUrl: sentinels[2],
    rawSource: sentinels[3],
    reason: sentinels[4],
    reviewReason: sentinels[5],
    reviewer: sentinels[6],
    ownerEmail: sentinels[7],
    source_keys: [sentinels[8]]
  }
  const info = summarizeRevisionProvenance(spoofed)
  assert.equal(info.hasSource, false)
  assert.equal(info.hasLink, false)
  assert.equal(info.missingNote, REVISION_SOURCE_MISSING_NOTE)
  assert.deepEqual(info.source.segments, [])
  const serialized = JSON.stringify(info)
  for (const sentinel of sentinels) {
    assert.equal(serialized.includes(sentinel), false, sentinel)
  }
  assert.equal(serialized.includes('href'), false)
  assert.equal(serialized.includes('http'), false)

  // 匿名 accepted 视图即便混入 source 或私密字段也一律不展示。
  const leakedAnonymous = {
    id: 10,
    year: 2002,
    status: 'accepted',
    featureId: 'f10',
    source: sentinels[0],
    reason: sentinels[4],
    reviewReason: sentinels[5],
    private_source: sentinels[1]
  }
  const anonymous = summarizeRevisionProvenance(leakedAnonymous, { view: 'accepted' })
  assert.equal(anonymous.hasSource, false)
  assert.equal(anonymous.missingNote, REVISION_SOURCE_MISSING_NOTE)
  const anonymousOut = JSON.stringify(anonymous)
  for (const sentinel of sentinels) {
    assert.equal(anonymousOut.includes(sentinel), false, sentinel)
  }
  assert.equal(anonymousOut.includes('href'), false)
})
