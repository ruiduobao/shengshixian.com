import test from 'node:test'
import assert from 'node:assert/strict'
import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import {
  EVENT_YEAR_BASIS_NOTE,
  buildEventPermalink,
  parseSourceSegments,
  sourceBlockLabel,
  summarizeEventProvenance
} from '../src/atlas/eventProvenance.js'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..')
const CHANGES_VUE = path.join(ROOT, 'web-next/src/views/Changes.vue')
const COMPONENT = path.join(ROOT, 'web-next/src/components/EventProvenance.vue')
const HELPER = path.join(ROOT, 'web-next/src/atlas/eventProvenance.js')

// 默认单测只用小型匿名/精简代表记录；真实 2447 条快照不进入 web-next。
// 全量核验通过显式环境变量 CTAMAP_CHANGES_INDEX 指向真实 changes/index.json。
const SAMPLE_EVENTS = [
  {
    id: 'sample-history-001',
    year: 2002,
    title: '示例历史事件（含 HTTPS 与 description 原站 HTTP）',
    source: '国函〔2001〕13号（国务院）；https://www.gov.cn/gongbao/content/2001/content_60695.htm；http://xzqh.mca.gov.cn/description?dcpid=2001'
  },
  {
    id: 'sample-history-002',
    year: 2017,
    title: '示例历史事件（含 statistics 原站 HTTP）',
    source: '国函〔2016〕5号（国务院）；http://xzqh.mca.gov.cn/statistics/2018.html'
  },
  {
    id: 'sample-http-only',
    year: 2001,
    title: '示例仅原站 HTTP',
    source: '民政部；http://xzqh.mca.gov.cn/description?dcpid=2000'
  },
  {
    id: 'sample-https-only',
    year: 2020,
    title: '示例仅 HTTPS',
    source: 'https://www.gov.cn/gongbao/content/2020/content_1.htm'
  },
  { id: 'sample-no-url', year: 1954, title: '示例纯文字出处', source: '省志文字说明，无网址' },
  { id: 'sample-no-source', year: 2002, title: '示例缺出处', source: '' }
]
const SAMPLE_URL_RE = /https?:\/\/[^\s，。；、）】"'<>]+/g
const OFFICIAL_MCA_HTTP_RE = /^http:\/\/xzqh\.mca\.gov\.cn\/(?:description\?dcpid=\d{4}|statistics\/\d{4}\.html)$/
const LEVELS = new Set(['province', 'prefecture', 'county'])
function validLocator(item) {
  return Boolean(
    item && typeof item === 'object' &&
    /^\d{4}$/.test(String(item.year ?? '')) &&
    LEVELS.has(item.level) &&
    /^\d{6}$/.test(String(item.provinceCode ?? '')) &&
    String(item.featureId ?? '').trim()
  )
}

test('代表记录：两种民政部原站HTTP与HTTPS可点击、缺失出处诚实处理', () => {
  const withUrl = SAMPLE_EVENTS.filter((item) => (item.source.match(SAMPLE_URL_RE) || []).length > 0)
  assert.equal(withUrl.length, 4)
  const officialRecords = SAMPLE_EVENTS.filter((item) => (item.source.match(SAMPLE_URL_RE) || []).some((url) => OFFICIAL_MCA_HTTP_RE.test(url)))
  assert.equal(officialRecords.length, 3)
  assert.equal(officialRecords.filter((item) => item.source.includes('/description?dcpid=')).length, 2)
  assert.equal(officialRecords.filter((item) => item.source.includes('/statistics/')).length, 1)

  const first = summarizeEventProvenance(SAMPLE_EVENTS[0])
  assert.equal(first.id, 'sample-history-001')
  assert.equal(first.year, '2002')
  assert.equal(first.permalink, '/changes/?view=history&year=2002&id=sample-history-001')
  assert.equal(first.source.linkCount, 2)
  assert.equal(first.source.officialHttpCount, 1)
  assert.equal(first.source.blockedCount, 0)
  const firstHttp = first.source.segments.find((segment) => segment.officialHttp)
  assert.equal(firstHttp.href, 'http://xzqh.mca.gov.cn/description?dcpid=2001')
  assert.equal(firstHttp.scheme, 'http')
  assert.equal(first.source.segments.find((segment) => segment.scheme === 'https').href, 'https://www.gov.cn/gongbao/content/2001/content_60695.htm')

  const second = summarizeEventProvenance(SAMPLE_EVENTS[1])
  const statsLink = second.source.segments.find((segment) => segment.officialHttp)
  assert.equal(statsLink.href, 'http://xzqh.mca.gov.cn/statistics/2018.html')

  const noSource = summarizeEventProvenance(SAMPLE_EVENTS[5])
  assert.equal(noSource.hasSource, false)
  assert.equal(noSource.source.segments.length, 0)
  assert.equal(noSource.permalink, '/changes/?view=history&year=2002&id=sample-no-source')

  let links = 0
  let blocked = 0
  let redacted = 0
  for (const item of SAMPLE_EVENTS) {
    const parsed = parseSourceSegments(item.source)
    links += parsed.linkCount
    blocked += parsed.blockedCount
    if (parsed.redacted) redacted += 1
  }
  assert.equal(links, 5)
  assert.equal(blocked, 0)
  assert.equal(redacted, 0)
  assert.equal(EVENT_YEAR_BASIS_NOTE, '年份按年初快照显示，批复日期请查原文。')
})

test('民政部原站HTTP严格白名单：仅允许 host=xzqh.mca.gov.cn 与两类规范路径', () => {
  const allowed = [
    'http://xzqh.mca.gov.cn/description?dcpid=2001',
    'http://xzqh.mca.gov.cn/description?dcpid=2026',
    'http://xzqh.mca.gov.cn/statistics/2018.html'
  ]
  for (const url of allowed) {
    const result = parseSourceSegments(`依据 ${url} 结束`)
    assert.equal(result.linkCount, 1, url)
    assert.equal(result.blockedCount, 0, url)
    const link = result.segments.find((segment) => segment.type === 'link')
    assert.equal(link.href, url, url)
    assert.equal(link.officialHttp, true, url)
    assert.equal(link.scheme, 'http', url)
    assert.equal(link.hostname, 'xzqh.mca.gov.cn', url)
  }

  const blockedCases = [
    'http://xzqh.mca.gov.cn/description?dcpid=20011',
    'http://xzqh.mca.gov.cn/description?dcpid=abcd',
    'http://xzqh.mca.gov.cn/description?dcpid=2001&x=1',
    'http://xzqh.mca.gov.cn/description?dcpid=2001#x',
    'http://xzqh.mca.gov.cn/statistics/18.html',
    'http://xzqh.mca.gov.cn/statistics/2018.htm',
    'http://xzqh.mca.gov.cn/other?dcpid=2001',
    'http://xzqh.mca.gov.cn:80/description?dcpid=2001',
    'http://xzqh.mca.gov.cn.evil.example/description?dcpid=2001',
    'http://user:pass@xzqh.mca.gov.cn/description?dcpid=2001',
    'http://www.sm.gov.cn/sq/page.htm',
    'https://user:pass@example.gov.cn/x',
    'https://example.gov.cn/x?token=abc',
    'https://example.gov.cn/x?api_key=abc',
    'https://127.0.0.1/x',
    'https://localhost/x',
    'https://[::1]/x',
    'https://192.168.1.5/x',
    'https://intranet/x',
    'https://foo.local/x',
    'https://example.com:8443/x',
    'file:///C:/Windows/win.ini',
    'ftp://example.com/a',
    'javascript://%0aalert(1)',
    'www.example.com/x'
  ]
  for (const url of blockedCases) {
    const result = parseSourceSegments(`出处 ${url} 结束`)
    assert.equal(result.linkCount, 0, url)
    assert.equal(result.blockedCount, 1, url)
    const segment = result.segments.find((item) => item.type === 'blocked')
    assert.ok(segment, url)
    assert.equal(segment.href, undefined, url)
    assert.ok(!JSON.stringify(result).includes('href'), `${url} 不得产生 href`)
  }

  // 纯文本中的 javascript:/data: 不成为链接；Vue 文本插值/演示 textContent 转义显示。
  for (const text of ['javascript:alert(1)', 'data:text/html,<script>alert(1)</script>']) {
    const result = parseSourceSegments(text)
    assert.equal(result.linkCount, 0, text)
    assert.equal(result.blockedCount, 0, text)
    assert.ok(!JSON.stringify(result).includes('href'), text)
  }
})

test('安全清洗负例：路径尾部、凭据值、私有URL、www./解析失败敏感查询均不泄漏', () => {
  const fake = [
    'password=hunter2secret',
    'password = "hunter2 with space"',
    'api_key=sk-abc123456789',
    'Token: abcdef123456',
    'Authorization: Bearer topsecret.token',
    'D:\\CTAmap\\work\\private\\secret.json',
    'D:\\My Unquoted Folder\\file.txt',
    '"D:\\My Secret Folder\\file.txt"',
    '/home/alice/private.txt',
    '/Users/bob/Desktop/private.txt',
    'research/internal/foo.json',
    'runtime/private/db.sqlite',
    'docs/releases/local.json',
    '../secret.txt',
    'alice@example.com'
  ].join('；')
  const info = summarizeEventProvenance({ id: 'redact-negative', year: '2002', title: 'fake', source: fake })
  const serialized = JSON.stringify(info)
  for (const leaked of [
    'hunter2secret', 'hunter2 with space', 'sk-abc123456789', 'abcdef123456',
    'topsecret.token', 'CTAmap', 'work', 'private', 'secret.json', 'My Unquoted Folder',
    'My Secret Folder', 'file.txt', 'alice', 'bob', 'Desktop', 'internal', 'foo.json', 'db.sqlite',
    'docs/releases', 'local.json', '../secret.txt', 'alice@example.com'
  ]) {
    assert.ok(!serialized.includes(leaked), `不得泄漏：${leaked}`)
  }
  assert.ok(serialized.includes('[已隐藏]'))
  assert.equal(info.source.linkCount, 0)
  assert.equal(info.source.blockedCount, 0)

  const privateUrls = [
    'https://10.0.0.5/secret-path?token=abc123',
    'http://internal.local:8080/secret?password=hunter2',
    'https://alice:secretpass@example.gov.cn/private-path',
    'file:///C:/Users/alice/secret.txt',
    'http://xzqh.mca.gov.cn:80/description?dcpid=2001',
    'https://example.gov.cn/x?token=abc123'
  ]
  for (const url of privateUrls) {
    const result = parseSourceSegments(`见 ${url} 结束`)
    assert.equal(result.linkCount, 0, url)
    const serializedResult = JSON.stringify(result)
    for (const tail of ['10.0.0.5', 'secret-path', 'abc123', 'internal.local', '8080', 'hunter2', 'alice', 'secretpass', 'private-path', 'Users', 'secret.txt', ':80']) {
      assert.ok(!serializedResult.includes(tail), `${url} 不得泄漏 ${tail}`)
    }
    assert.ok(!serializedResult.includes('href'), url)
  }

  // www./解析失败分支：不得把敏感查询或凭据尾部留在纯文本里。
  const unsafeTokens = [
    ['www.example.com/path?token=supersecret', ['supersecret', 'token=']],
    ['www.example.com/path?api_key=abc123', ['abc123', 'api_key']],
    ['www.user:pass@example.com/x', ['pass', 'user:pass']],
    ['http://[broken?password=hunter2', ['hunter2', 'password']],
    ['http://%zz?token=leakme', ['leakme', 'token=']],
    ['www.example.com/path?password=hidden-value', ['hidden-value', 'password']]
  ]
  for (const [url, tails] of unsafeTokens) {
    const result = parseSourceSegments(`出处 ${url} 结束`)
    assert.equal(result.linkCount, 0, url)
    assert.ok(result.blockedCount >= 1, url)
    assert.equal(result.segments.some((segment) => segment.type === 'link'), false, url)
    const out = JSON.stringify(result)
    for (const tail of tails) assert.ok(!out.includes(tail), `${url} 不得泄漏 ${tail}`)
    assert.ok(!out.includes('href'), url)
  }
})

test('事件 id 截断防护：超长/非法 id 不截断成可点击链接，边界 120 位保持完整', () => {
  const maxId = 'a'.repeat(120)
  const maxInfo = summarizeEventProvenance({ id: maxId, year: '2002', source: 'x' })
  assert.equal(maxInfo.id, maxId)
  assert.equal(maxInfo.permalink, `/changes/?view=history&year=2002&id=${maxId}`)
  assert.equal(buildEventPermalink({ id: maxId, year: '2002' }), `/changes/?view=history&year=2002&id=${maxId}`)

  for (const longId of ['a'.repeat(121), 'b'.repeat(300), `modern-EVT-2001-010${'x'.repeat(120)}`]) {
    const info = summarizeEventProvenance({ id: longId, year: '2002', source: 'x' })
    assert.equal(info.id, '')
    assert.equal(info.permalink, null)
    assert.equal(buildEventPermalink({ id: longId, year: '2002' }), null)
  }
  assert.equal(buildEventPermalink({ id: '../secret', year: '2002' }), null)
  assert.equal(buildEventPermalink({ id: 'modern-EVT-2001-010?token=abc', year: '2002' }), null)
  assert.equal(buildEventPermalink({ id: 'valid-id', year: '1800' }), null)
  assert.equal(buildEventPermalink({ id: 'valid-id', year: '2002<script>' }), null)
  assert.equal(buildEventPermalink({ id: 'valid-id', year: '2002' }, { view: 'diffs' }), '/changes/?view=diffs&year=2002&id=valid-id')
  assert.equal(sourceBlockLabel('non-canonical-http'), '非规范 HTTP 链接，未启用点击')
})

test('差异与历史分开：组件文案、无技术管理语、无绝对路径', () => {
  const component = fs.readFileSync(COMPONENT, 'utf8')
  assert.ok(component.includes("view === 'diffs' ? '差异引用' : '事件引用'"))
  assert.ok(component.includes("view === 'diffs' ? '差异' : '快照'"))
  assert.ok(component.includes("v-if=\"view !== 'diffs'\""))
  assert.ok(component.includes('EVENT_YEAR_BASIS_NOTE'))
  assert.ok(component.includes('事件引用'))
  assert.ok(component.includes('差异引用'))
  assert.ok(component.includes('出处待补充'))
  assert.ok(component.includes('原站 HTTP'))
  assert.ok(!component.includes('v-html'))
  for (const phrase of ['独立验收回执', '回滚锚点', '来源文件固定', '哈希', '复制', '事件生效后']) {
    assert.ok(!component.includes(phrase), `组件不应展示：${phrase}`)
  }

  const vue = fs.readFileSync(CHANGES_VUE, 'utf8')
  assert.ok(vue.includes("import EventProvenance from '../components/EventProvenance.vue'"))
  assert.ok(vue.includes('<EventProvenance :event="selected" :view="isDiffMode ? \'diffs\' : \'history\'" />'))
  assert.ok(!vue.includes('const sourceParts'))
  assert.ok(!vue.includes('const pattern = /https?:\\/\\/'))
  assert.ok(!/[A-Za-z]:[\\/]/.test(component) && !/[A-Za-z]:[\\/]/.test(vue))

  const helper = fs.readFileSync(HELPER, 'utf8')
  assert.ok(!helper.includes("from './publicProperties.js'"))
  assert.ok(!helper.includes('v-html'))
})

test('负例：非法 id/year 与空值不抛错且不生成深链', () => {
  for (const bad of [null, undefined, [], 'text', 7]) {
    const info = summarizeEventProvenance(bad)
    assert.equal(info.id, '')
    assert.equal(info.year, '')
    assert.equal(info.permalink, null)
    assert.equal(info.hasSource, false)
  }
  const malformed = summarizeEventProvenance({ id: 'ok-id', year: '2002', source: 'https://www.gov.cn/ok', before: 'bad', after: { extra: 'leak' } })
  assert.equal(malformed.permalink, '/changes/?view=history&year=2002&id=ok-id')
  assert.ok(!JSON.stringify(malformed).includes('leak'))
})

// 可选全量测试：只有显式设置 CTAMAP_CHANGES_INDEX 时才读取真实 changes/index.json。
// 示例命令：
//   CTAMAP_CHANGES_INDEX=<local-bare>/release-6aa8308/cloud-pages-6aa8308/changes/index.json \
//     node --test web-next/qa/event-provenance.test.mjs
const FULL_INDEX = process.env.CTAMAP_CHANGES_INDEX || ''
test('可选全量真实 changes/index.json：2447 条、42 HTTPS、429 民政部原站HTTP无回归', { skip: FULL_INDEX ? false : 'set CTAMAP_CHANGES_INDEX to real changes/index.json' }, () => {
  const bytes = fs.readFileSync(FULL_INDEX)
  const hash = crypto.createHash('sha256').update(bytes).digest('hex')
  assert.equal(hash, '7aee1de3d453e13e9315012bd34aec7fa821f2315a57c20999562515b5693afe')
  const data = JSON.parse(bytes.toString('utf8'))
  assert.equal(data.length, 2447)
  assert.equal(new Set(data.map((item) => item.id)).size, 2447)

  let httpsRecords = 0
  let officialHttpRecords = 0
  let officialDescriptionRecords = 0
  let officialStatisticsRecords = 0
  let officialHttpOccurrences = 0
  let otherHttpOccurrences = 0
  let noUrlRecords = 0
  let emptySource = 0
  let bothLocator = 0
  let links = 0
  let officialLinks = 0
  let blocked = 0
  let redacted = 0
  let noPermalink = 0
  for (const item of data) {
    const urls = String(item.source || '').match(SAMPLE_URL_RE) || []
    const https = urls.filter((url) => url.startsWith('https://'))
    const http = urls.filter((url) => url.startsWith('http://'))
    if (https.length) httpsRecords += 1
    if (!urls.length) noUrlRecords += 1
    if (!String(item.source || '').trim()) emptySource += 1
    if (validLocator(item.before) && validLocator(item.after)) bothLocator += 1
    const official = http.filter((url) => OFFICIAL_MCA_HTTP_RE.test(url))
    if (official.length) officialHttpRecords += 1
    officialHttpOccurrences += official.length
    otherHttpOccurrences += http.length - official.length
    if (official.some((url) => url.includes('/description?dcpid='))) officialDescriptionRecords += 1
    if (official.some((url) => url.includes('/statistics/'))) officialStatisticsRecords += 1
    const parsed = parseSourceSegments(item.source)
    links += parsed.linkCount
    officialLinks += parsed.officialHttpCount
    blocked += parsed.blockedCount
    if (parsed.redacted) redacted += 1
    if (!summarizeEventProvenance(item).permalink) noPermalink += 1
  }
  assert.equal(httpsRecords, 42)
  assert.equal(officialHttpRecords, 429)
  assert.equal(officialHttpOccurrences, 429)
  assert.equal(officialDescriptionRecords, 427)
  assert.equal(officialStatisticsRecords, 2)
  assert.equal(otherHttpOccurrences, 0)
  assert.equal(noUrlRecords, 1977)
  assert.equal(emptySource, 0)
  assert.equal(bothLocator, 1186)
  assert.equal(links, 471)
  assert.equal(officialLinks, 429)
  assert.equal(blocked, 0)
  assert.equal(redacted, 0)
  assert.equal(noPermalink, 0)
})
