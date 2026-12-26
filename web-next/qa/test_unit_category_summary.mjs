/*
 * Shared unit-count/category summary regression.
 * Covers: 1999/2026 real aggregate expectations, special surfaces vs legal
 * county/prefecture/province units, whole-year + maritime mode, missing-scope
 * fail-closed, and year/level/scope switch anti-stale behavior.
 * Run: node --experimental-default-type=module --test qa/test_unit_category_summary.mjs
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import summaryData from '../src/data/unit-category-summary.js'
import {
  UNIT_LEVELS,
  classifyUnitFeature,
  getUnitSummary,
  resolveUnitSummaryView,
  summarizeUnitFeatures,
  unitSummaryKey
} from '../src/atlas/unitCategorySummary.js'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const COMPONENT = path.join(HERE, '..', 'src', 'components', 'UnitCountSummary.vue')
const componentSource = fs.readFileSync(COMPONENT, 'utf8')
const DOWNLOADS = path.join(HERE, '..', 'src', 'views', 'Downloads.vue')
const downloadsSource = fs.readFileSync(DOWNLOADS, 'utf8')

function catMap(summary) {
  return Object.fromEntries(summary.categories.map((item) => [item.label, item.count]))
}
function feature(props) {
  return { type: 'Feature', properties: props, geometry: null }
}

test('data integrity: all 78 years x 3 levels totals and categories reconcile', () => {
  assert.equal(Object.keys(summaryData.years).length, 78)
  for (const year of Object.keys(summaryData.years)) {
    for (const level of UNIT_LEVELS) {
      for (const [scope, bucket] of [['all', summaryData.years[year][level].all], ...Object.entries(summaryData.years[year][level].scopes)]) {
        assert.ok(Number.isSafeInteger(bucket.normalCount) && bucket.normalCount >= 0, `${year}/${level}/${scope} normalCount`)
        assert.ok(Number.isSafeInteger(bucket.specialCount) && bucket.specialCount >= 0, `${year}/${level}/${scope} specialCount`)
        assert.equal(bucket.normalCount + bucket.specialCount, bucket.total, `${year}/${level}/${scope} total`)
        const sum = Object.values(bucket.categories).reduce((a, b) => a + b, 0)
        assert.equal(sum, bucket.normalCount, `${year}/${level}/${scope} categories sum`)
        assert.equal(Object.hasOwn(bucket.categories, 'R2载体'), false, 'no internal carrier label in public categories')
      }
    }
  }
})

test('1999 real expectations: 34/331/2858 standard, special 1/16/13, 县级市437 自治县117', () => {
  const p = getUnitSummary({ year: 1999, level: 'province', scope: 'all' })
  assert.equal(p.ok, true)
  assert.equal(p.normalCount, 34)
  assert.equal(p.specialCount, 1)
  assert.equal(p.total, 35)
  assert.deepEqual(catMap(p), { 省: 23, 自治区: 5, 直辖市: 4, 特别行政区: 1, 未回归过渡地区: 1 })

  const pf = getUnitSummary({ year: 1999, level: 'prefecture', scope: 'all' })
  assert.equal(pf.normalCount, 331)
  assert.equal(pf.specialCount, 16)
  assert.equal(pf.total, 347)
  assert.deepEqual(catMap(pf), { 地级市: 227, 地区: 66, 自治州: 30, 盟: 8 })

  const c = getUnitSummary({ year: 1999, level: 'county', scope: 'all' })
  assert.equal(c.normalCount, 2858)
  assert.equal(c.specialCount, 13)
  assert.equal(c.total, 2871)
  assert.deepEqual(catMap(c), { 县: 1511, 市辖区: 737, 县级市: 437, 自治县: 117, 旗: 49, 自治旗: 3, 特区: 3, 林区: 1 })
  assert.equal(catMap(c)['县级市'], 437)
  assert.equal(catMap(c)['自治县'], 117)
})

test('2026 real expectations: 34/333/2845 standard, special 0/12/9, suffix trap not 401', () => {
  const p = getUnitSummary({ year: 2026, level: 'province', scope: 'all' })
  assert.equal(p.normalCount, 34)
  assert.equal(p.specialCount, 0)
  assert.equal(p.total, 34)
  assert.deepEqual(catMap(p), { 省: 23, 自治区: 5, 直辖市: 4, 特别行政区: 2 })

  const pf = getUnitSummary({ year: 2026, level: 'prefecture', scope: 'all' })
  assert.equal(pf.normalCount, 333)
  assert.equal(pf.specialCount, 12)
  assert.equal(pf.total, 345)
  assert.deepEqual(catMap(pf), { 地级市: 293, 地区: 7, 自治州: 30, 盟: 3 })

  const c = getUnitSummary({ year: 2026, level: 'county', scope: 'all' })
  assert.equal(c.normalCount, 2845)
  assert.equal(c.specialCount, 9)
  assert.equal(c.total, 2854)
  assert.deepEqual(catMap(c), { 县: 1301, 市辖区: 976, 县级市: 397, 自治县: 117, 旗: 49, 自治旗: 3, 特区: 1, 林区: 1 })
  assert.equal(catMap(c)['县级市'], 397, '东莞/中山/儋州/嘉峪关 不统计 rows must not become 县级市')
})

test('real small-sample red/green classifier: province keeps 710/810/820 as standard, only 000000 carrier special', () => {
  const rows = [
    feature({ code: '440000', name: '广东省', kind: '省', level: 'province', provinceCode: '440000', year: 1999 }),
    feature({ code: '710000', name: '台湾省', kind: '省', level: 'province', provinceCode: '710000', year: 1999 }),
    feature({ code: '810000', name: '香港特别行政区', kind: '特别行政区', level: 'province', provinceCode: '810000', year: 1999 }),
    feature({ code: '820000', name: '澳门地区', kind: '未回归过渡地区', level: 'province', provinceCode: '820000', year: 1999 }),
    feature({ code: '000000', name: '不统计', kind: 'R2载体', level: 'province', provinceCode: '000000', year: 1999 })
  ]
  const result = summarizeUnitFeatures(rows, { level: 'province', year: 1999 })
  assert.equal(result.total, 5)
  assert.equal(result.normalCount, 4)
  assert.equal(result.specialCount, 1)
  assert.deepEqual(Object.fromEntries(result.categories.map((x) => [x.label, x.count])), { 省: 2, 特别行政区: 1, 未回归过渡地区: 1 })
})

test('real small-sample red/green classifier: prefecture containers special; county 县/市辖区 normal, 办事处 special', () => {
  const pref = summarizeUnitFeatures([
    feature({ code: '440100', name: '广州市', kind: '地级市', level: 'prefecture', provinceCode: '440000', year: 1999 }),
    feature({ code: '110100', name: '市辖区', kind: '市辖区', level: 'prefecture', provinceCode: '110000', year: 1999 }),
    feature({ code: '110200', name: '县', kind: '县', level: 'prefecture', provinceCode: '110000', year: 1999 }),
    feature({ code: '419000', name: '省直辖县级行政区划', kind: '省直辖县级行政区划', level: 'prefecture', provinceCode: '410000', year: 1999 }),
    feature({ code: '710000', name: '台湾省', kind: '不统计', level: 'prefecture', provinceCode: '710000', year: 1999 }),
    feature({ code: '000000', name: '中朝共有', kind: '不统计', level: 'prefecture', provinceCode: '000000', year: 1999 })
  ], { level: 'prefecture', year: 1999 })
  assert.equal(pref.total, 6)
  assert.equal(pref.normalCount, 1)
  assert.equal(pref.specialCount, 5)
  assert.deepEqual(Object.fromEntries(pref.categories.map((x) => [x.label, x.count])), { 地级市: 1 })

  const county = summarizeUnitFeatures([
    feature({ code: '130123', name: '正定县', kind: '县', level: 'county', provinceCode: '130000', year: 1999 }),
    feature({ code: '130102', name: '长安区', kind: '市辖区', level: 'county', provinceCode: '130000', year: 1999 }),
    feature({ code: '130181', name: '辛集市', kind: '县级市', level: 'county', provinceCode: '130000', year: 1999 }),
    feature({ code: '441900', name: '东莞市', kind: '不统计', level: 'county', provinceCode: '440000', year: 1999 }),
    feature({ code: '442000', name: '中山市', kind: '不统计', level: 'county', provinceCode: '440000', year: 1999 }),
    feature({ code: '460000', name: '西沙群岛、南沙群岛、中沙群岛办事处', kind: '办事处', level: 'county', provinceCode: '460000', year: 1999 }),
    feature({ code: '0', name: '南浔区管理区', kind: '管理区（非建制）', level: 'county', provinceCode: '330000', year: 1999 }),
    feature({ code: '0', name: '海西州直辖区域', kind: '非行政聚合', level: 'county', provinceCode: '630000', year: 1999 }),
    feature({ code: '0', name: '中朝共有', kind: '不统计', level: 'county', provinceCode: '000000', year: 1999 })
  ], { level: 'county', year: 1999 })
  assert.equal(county.total, 9)
  assert.equal(county.normalCount, 3)
  assert.equal(county.specialCount, 6)
  assert.deepEqual(Object.fromEntries(county.categories.map((x) => [x.label, x.count])), { 县: 1, 市辖区: 1, 县级市: 1 })
  const dongguan = classifyUnitFeature(feature({ code: '441900', name: '东莞市', kind: '不统计', level: 'county', provinceCode: '440000' }), 'county')
  assert.equal(dongguan.special, true)
  assert.equal(dongguan.category, null)
})

test('whole-year, maritime and scope modes', () => {
  const whole = getUnitSummary({ year: 2026, level: 'all', scope: 'all' })
  assert.equal(whole.ok, true)
  assert.equal(whole.kind, 'whole')
  assert.equal(whole.levels.length, 3)
  assert.equal(whole.normalCount, 3212)
  assert.deepEqual(whole.levels.map((r) => [r.level, r.normalCount, r.specialCount]), [
    ['province', 34, 0], ['prefecture', 333, 12], ['county', 2845, 9]
  ])

  const line = getUnitSummary({ year: 2026, level: 'maritime', scope: 'all' })
  assert.equal(line.ok, true)
  assert.equal(line.kind, 'maritime')
  assert.equal(line.segments, 10)
  assert.equal(line.normalCount, 0)
  assert.equal(line.specialCount, 0)
  assert.doesNotMatch(JSON.stringify(line), /maritime-v1|bea2930e|featureId/i)

  const scoped = getUnitSummary({ year: 2026, level: 'province', scope: '710000' })
  assert.equal(scoped.ok, true)
  assert.equal(scoped.normalCount, 1)
  assert.equal(scoped.specialCount, 0)
  assert.deepEqual(catMap(scoped), { 省: 1 })
})

test('switch anti-stale: loading/error clear prior numbers; changing year/level/scope changes key and never falls back to all', () => {
  const oldView = resolveUnitSummaryView({ year: 1999, level: 'county', scope: 'all', loading: false, error: '' })
  assert.equal(oldView.state, 'ready')
  assert.equal(oldView.summary.normalCount, 2858)

  const loadingView = resolveUnitSummaryView({ year: 2026, level: 'county', scope: 'all', loading: true, error: '' })
  assert.equal(loadingView.state, 'loading')
  assert.equal(loadingView.summary, null)

  const errorView = resolveUnitSummaryView({ year: 2026, level: 'county', scope: 'all', loading: false, error: 'boom' })
  assert.equal(errorView.state, 'error')
  assert.equal(errorView.summary, null)

  const missing = resolveUnitSummaryView({ year: 1999, level: 'county', scope: '999999', loading: false, error: '' })
  assert.equal(missing.state, 'unavailable')
  assert.equal(missing.summary, null)
  assert.equal(getUnitSummary({ year: 1999, level: 'county', scope: '999999' }).ok, false)

  const invalid = getUnitSummary({ year: 2026, level: 'county', scope: 'not-a-code' })
  assert.equal(invalid.ok, false)

  const k1 = unitSummaryKey({ year: 1999, level: 'county', scope: 'all' })
  const k2 = unitSummaryKey({ year: 2026, level: 'county', scope: 'all' })
  const k3 = unitSummaryKey({ year: 2026, level: 'province', scope: 'all' })
  const k4 = unitSummaryKey({ year: 2026, level: 'county', scope: '110000' })
  assert.equal(new Set([k1, k2, k3, k4]).size, 4)
  assert.equal(getUnitSummary({ year: 2026, level: 'county', scope: 'all' }).normalCount, 2845)
})


test('1985 Beijing county: only registered carrier kind 覆盖载体 becomes special; matches frozen 19/1 total 20', () => {
  const rows = []
  const add = (code, name, kind) => rows.push(feature({ code, name, kind, level: 'county', provinceCode: '110000', provinceName: '北京市', year: 1985 }))
  for (const [code, name] of [['110101', '东城区'], ['110102', '西城区'], ['110103', '崇文区'], ['110104', '宣武区'], ['110105', '朝阳区'], ['110106', '丰台区'], ['110107', '石景山区'], ['110108', '海淀区'], ['110109', '门头沟区'], ['110110', '燕山区']]) add(code, name, '区')
  for (const [code, name] of [['110221', '昌平县'], ['110222', '顺义县'], ['110223', '通县'], ['110224', '大兴县'], ['110225', '房山县'], ['110226', '平谷县'], ['110227', '怀柔县'], ['110228', '密云县'], ['110229', '延庆县']]) add(code, name, '县')
  add('110000', '北京市市辖区', '覆盖载体')
  const got = summarizeUnitFeatures(rows, { level: 'county', year: 1985 })
  assert.equal(got.total, 20)
  assert.equal(got.normalCount, 19)
  assert.equal(got.specialCount, 1)
  assert.deepEqual(catMap(got), { 县: 9, 区: 10 })
  const expected = getUnitSummary({ year: 1985, level: 'county', scope: '110000' })
  assert.equal(expected.ok, true)
  assert.equal(expected.normalCount, got.normalCount)
  assert.equal(expected.specialCount, got.specialCount)
  assert.equal(expected.total, got.total)
})

test('carrier-kind counterexample: blank kind without the registered carrier marker is NOT mechanically special', () => {
  const unknownBlank = feature({ code: '110299', name: '某待核县', kind: '', level: 'county', provinceCode: '110000', year: 1985 })
  const result = classifyUnitFeature(unknownBlank, 'county')
  assert.equal(result.special, false)
  assert.equal(result.category, '未分类')
  assert.equal(result.reason, 'unclassified')
  const carrier = classifyUnitFeature(feature({ code: '110000', name: '北京市市辖区', kind: '覆盖载体', level: 'county', provinceCode: '110000', year: 1985 }), 'county')
  assert.equal(carrier.special, true)
  assert.equal(carrier.reason, 'county-nonadmin')
})

test('1985 normalized Beijing list still matches static summary for every county scope', () => {
  const rows = []
  for (let i = 0; i < 9; i += 1) rows.push(feature({ code: `1102${21 + i}`, name: `县${i}`, kind: '县', level: 'county', provinceCode: '110000', year: 1985 }))
  for (let i = 0; i < 10; i += 1) rows.push(feature({ code: `1101${11 + i}`, name: `区${i}`, kind: '区', level: 'county', provinceCode: '110000', year: 1985 }))
  rows.push(feature({ code: '110000', name: '北京市市辖区', kind: '覆盖载体', level: 'county', provinceCode: '110000', year: 1985 }))
  const got = summarizeUnitFeatures(rows, { level: 'county', year: 1985 })
  const expected = getUnitSummary({ year: 1985, level: 'county', scope: '110000' })
  assert.deepEqual([got.total, got.normalCount, got.specialCount], [expected.total, expected.normalCount, expected.specialCount])
})

test('normal year 1990 Beijing county stays 18/0 with no carrier row', () => {
  const rows = []
  for (let i = 0; i < 8; i += 1) rows.push(feature({ code: `1102${24 + i}`, name: `县${i}`, kind: '县', level: 'county', provinceCode: '110000', year: 1990 }))
  for (let i = 0; i < 10; i += 1) rows.push(feature({ code: `1101${10 + i}`, name: `区${i}`, kind: '市辖区', level: 'county', provinceCode: '110000', year: 1990 }))
  const got = summarizeUnitFeatures(rows, { level: 'county', year: 1990 })
  assert.deepEqual([got.total, got.normalCount, got.specialCount], [18, 18, 0])
  const expected = getUnitSummary({ year: 1990, level: 'county', scope: '110000' })
  assert.deepEqual([got.total, got.normalCount, got.specialCount], [expected.total, expected.normalCount, expected.specialCount])
})

test('component contract: expected props exist, no internal identifiers or raw html injection', () => {
  assert.match(componentSource, /year:\s*\{\s*type:\s*\[Number,\s*String\],\s*required:\s*true/)
  assert.match(componentSource, /level:\s*\{\s*type:\s*String,\s*default:\s*'all'/)
  assert.match(componentSource, /scope:\s*\{\s*type:\s*String,\s*default:\s*'all'/)
  assert.match(componentSource, /loading:\s*\{\s*type:\s*Boolean,\s*default:\s*false/)
  assert.match(componentSource, /error:\s*\{\s*type:\s*String,\s*default:\s*''/)
  assert.doesNotMatch(componentSource, /v-html|featureId|maritime-v1|bea2930e|R2载体/)
  assert.match(componentSource, /特殊面/)
  assert.match(componentSource, /不计入法定单位/)
})

test('Downloads chunk: summary component is lazy-loaded instead of statically bundling 790KB data', () => {
  assert.doesNotMatch(downloadsSource, /import\s+UnitCountSummary\s+from/)
  assert.doesNotMatch(downloadsSource, /from\s+['"]\.\.\/components\/UnitCountSummary\.vue['"]/)
  assert.match(
    downloadsSource,
    /typeof defineAsyncComponent === 'function'[\s\S]*?defineAsyncComponent\(\(\) => import\('\.\.\/components\/UnitCountSummary\.vue'\)\)/
  )
  assert.match(downloadsSource, /<UnitCountSummary[\s\S]*?:year="selectedYear"/)
})

