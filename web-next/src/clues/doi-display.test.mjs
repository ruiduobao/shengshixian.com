// Synthetic regression for the confirmed historical Zenodo DOI display.
// The exact record DOI is public confirmation from 19; no real user/private
// data, no network. Malicious adjacent/embedded links must remain text.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { parse, compileScript, compileTemplate } from '@vue/compiler-sfc'
import {
  APPROVED_HISTORICAL_DOI,
  APPROVED_HISTORICAL_DOI_URL,
  splitApprovedHistoricalDoi
} from './doi-display.js'

const ROOT = fileURLToPath(new URL('.', import.meta.url))
const VUE = `${ROOT}/PublicClueThread.vue`
const confirmedBody = `您好。无审图号。DOI请引用ZENODO的：${APPROVED_HISTORICAL_DOI_URL}`
const redactedBody = '您好。无审图号。DOI请引用ZENODO的：[链接已移除]'

test('confirmed historical Zenodo DOI renders exact safe link and preserves text/time/author', () => {
  assert.equal(APPROVED_HISTORICAL_DOI, '10.5281/zenodo.22179207')
  assert.equal(APPROVED_HISTORICAL_DOI_URL, 'https://doi.org/10.5281/zenodo.22179207')
  const segments = splitApprovedHistoricalDoi(confirmedBody)
  assert.deepEqual(segments, [
    { type: 'text', text: '您好。无审图号。DOI请引用ZENODO的：' },
    {
      type: 'link',
      href: 'https://doi.org/10.5281/zenodo.22179207',
      label: 'https://doi.org/10.5281/zenodo.22179207'
    }
  ])
  const item = { sourceKey: 'legacy:synthetic-reply', body: confirmedBody, author: '合成作者', time: '2026-12-05T04:16:01Z' }
  const before = JSON.stringify(item)
  splitApprovedHistoricalDoi(item.body)
  assert.equal(JSON.stringify(item), before, 'helper must not mutate author/time/sourceKey')

  const bare = splitApprovedHistoricalDoi('DOI请引用ZENODO的：10.5281/zenodo.22179207。')
  assert.deepEqual(bare, [
    { type: 'text', text: 'DOI请引用ZENODO的：' },
    { type: 'link', href: 'https://doi.org/10.5281/zenodo.22179207', label: '10.5281/zenodo.22179207' },
    { type: 'text', text: '。' }
  ])
})

test('redacted placeholder stays plain text until reviewed data/D1 correction', () => {
  assert.deepEqual(splitApprovedHistoricalDoi(redactedBody), [{ type: 'text', text: redactedBody }])
})

test('arbitrary or malicious adjacent links stay text; only exact confirmed DOI gets anchor', () => {
  const malicious = [
    'https://evil.example/10.5281/zenodo.22179207',
    'https://evil.example/?next=https://doi.org/10.5281/zenodo.22179207',
    'https://doi.org/10.5281/zenodo.22179207.evil.example',
    'https://doi.org/10.5281/zenodo.22179207/extra',
    'https://doi.evil.org/10.5281/zenodo.22179207',
    'https://doi.org.evil.test/10.5281/zenodo.22179207',
    'javascript:alert(1)',
    'javascript:10.5281/zenodo.22179207',
    'data:text/html,<script>alert(1)</script>',
    '[点击](javascript:alert(1))',
    '<script>alert(1)</script>',
    '10.5281/zenodo.221792070',
    '10.5281/zenodo.22179207?x=1',
    'x10.5281/zenodo.22179207'
  ]
  for (const raw of malicious) {
    const segments = splitApprovedHistoricalDoi(raw)
    assert.deepEqual(segments, [{ type: 'text', text: raw }], raw)
  }
  const adjacent = `${malicious[0]} 以及 ${APPROVED_HISTORICAL_DOI_URL} <script>alert(1)</script> javascript:alert(1)`
  const segments = splitApprovedHistoricalDoi(adjacent)
  assert.equal(segments.length, 3)
  assert.equal(segments[0].type, 'text')
  assert.ok(segments[0].text.includes('evil.example'))
  assert.deepEqual(segments[1], {
    type: 'link',
    href: 'https://doi.org/10.5281/zenodo.22179207',
    label: 'https://doi.org/10.5281/zenodo.22179207'
  })
  assert.equal(segments[2].type, 'text')
  assert.ok(segments[2].text.includes('<script>alert(1)</script>'))
  assert.ok(segments[2].text.includes('javascript:alert(1)'))
})

test('PublicClueThread.vue compiles and only renders safe structured segments (no v-html/sourceUrl)', () => {
  const source = readFileSync(VUE, 'utf8')
  const { descriptor, errors } = parse(source, { filename: VUE })
  assert.equal(errors.length, 0)
  assert.ok(descriptor.scriptSetup)
  assert.ok(descriptor.template)
  const script = compileScript(descriptor, { id: 'doi-thread-test' })
  const template = compileTemplate({
    source: descriptor.template.content,
    filename: VUE,
    id: 'doi-thread-test',
    compilerOptions: { bindingMetadata: script.bindings }
  })
  assert.equal(template.errors.length, 0, template.errors.map(String).join('\n'))
  assert.equal(source.includes('sourceUrl'), false)
  assert.equal(source.includes('原链接'), false)
  assert.equal(source.includes('查看原链接'), false)
  assert.equal(source.includes('v-html'), false)
  assert.equal(source.includes('evil.example'), false)
  assert.match(source, /:href="segment\.href"/)
  assert.match(source, /rel="noopener noreferrer"/)
  assert.match(source, /splitApprovedHistoricalDoi/)
  assert.match(source, /<details v-if="item\.replies && item\.replies\.length" class="public-clue-replies">/)
  assert.match(source, /<summary class="public-clue-replies__summary">\{\{ item\.replyCount \}\} 条回复<\/summary>/)
  assert.match(source, /<ul class="public-clue-reply-list">/)
  assert.equal(/\sopen\s*=/.test(source), false)
})
