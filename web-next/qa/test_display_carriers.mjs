/*
 * Display-only prefecture carriers regression.
 * Pins the 212 registered native featureIds (1980-1989: 203, 1997: 9) and proves
 * classification treats exactly those features as special without touching
 * precomputed aggregates, ordinary same-code prefectures, 1973 Chizhou, or other
 * levels/years.
 * Run: node --test qa/test_display_carriers.mjs
 */
import assert from 'node:assert/strict'
import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'

import {
  DISPLAY_ONLY_PREFECTURE_BY_YEAR,
  DISPLAY_ONLY_PREFECTURE_SOURCE_SHA256,
  DISPLAY_ONLY_PREFECTURE_TOTAL,
  DISPLAY_ONLY_PREFECTURE_YEARS,
  isDisplayOnlyPrefecture
} from '../src/atlas/displayCarriers.js'
import {
  classifyUnitFeature,
  getUnitSummary,
  summarizeUnitFeatures
} from '../src/atlas/unitCategorySummary.js'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const SITE = path.resolve(HERE, '..')
const YEARS = [1980, 1981, 1982, 1983, 1984, 1985, 1986, 1987, 1988, 1989, 1997]
const EXPECTED_COUNTS = {
  1980: 15, 1981: 21, 1982: 14, 1983: 27, 1984: 17, 1985: 21,
  1986: 19, 1987: 25, 1988: 22, 1989: 22, 1997: 9
}
const REGISTRY_DIGEST = '0d1e3599a482dbd795ad697d200350fb4f5e18f6094c0ff3773ef249b7acb0a6'
const SOURCE_SHA = 'ddf2256fb20ad9d141a7571fc620b6e1d3016125759e262a1311a009f8b647e5'
const SAMPLE_1980_ID = '45bba6bf247333d888a75ee5f387889a5f58f3db37ff8c1cd4d2e3d27c46c643'
const SAMPLE_1997_ID = '8214e2bd9499f37e99a06deb21601b94bccbfb080e88b3dedec4d8ddd6188ed0'
const CHIZHOU_1973_ID = 'abf330a3114eb190ef0ff14f494219c48e6e965f4f9eaa8ace6854742f374e38'
const UNKNOWN_ID = 'f'.repeat(64)

function props(featureId, year, level, extra = {}) {
  return {
    featureId,
    code: '110000',
    name: '测试单元',
    level,
    provinceCode: '110000',
    year,
    kind: '',
    ...extra
  }
}

function feature(properties) {
  return { type: 'Feature', properties, geometry: null }
}

test('registry holds exactly the verified 212 display-only prefecture ids by year', () => {
  assert.equal(DISPLAY_ONLY_PREFECTURE_TOTAL, 212)
  assert.equal(DISPLAY_ONLY_PREFECTURE_SOURCE_SHA256, SOURCE_SHA)
  assert.deepEqual([...DISPLAY_ONLY_PREFECTURE_YEARS], YEARS)
  assert.deepEqual(Object.keys(DISPLAY_ONLY_PREFECTURE_BY_YEAR).map(Number).sort((a, b) => a - b), YEARS)
  assert.ok(Object.isFrozen(DISPLAY_ONLY_PREFECTURE_BY_YEAR))

  const ids = new Set()
  const lines = []
  let total = 0
  for (const year of YEARS) {
    const list = DISPLAY_ONLY_PREFECTURE_BY_YEAR[String(year)]
    assert.ok(Array.isArray(list) && Object.isFrozen(list), `${year} frozen list`)
    assert.equal(list.length, EXPECTED_COUNTS[year], `${year} count`)
    total += list.length
    for (const id of list) {
      assert.match(id, /^[0-9a-f]{64}$/, `${year} id format`)
      assert.equal(ids.has(id), false, 'featureId must be unique across years')
      ids.add(id)
      lines.push(`${year}:${id}`)
    }
  }
  assert.equal(total, 212)
  assert.equal(ids.size, 212)
  assert.equal(
    crypto.createHash('sha256').update(lines.join('\n') + '\n').digest('hex'),
    REGISTRY_DIGEST,
    'registry id set drifted from the verified 212'
  )
  assert.ok(ids.has(SAMPLE_1980_ID))
  assert.ok(ids.has(SAMPLE_1997_ID))
  assert.equal(ids.has(CHIZHOU_1973_ID), false, '1973 Chizhou is not display-only')
})

test('all 212 registered ids are display-only special in Feature, properties and flat forms', () => {
  for (const year of YEARS) {
    for (const id of DISPLAY_ONLY_PREFECTURE_BY_YEAR[String(year)]) {
      const p = props(id, year, 'prefecture', { kind: year === 1997 ? 'R2载体' : '' })
      assert.equal(isDisplayOnlyPrefecture(feature(p)), true, `${year} feature`)
      assert.equal(isDisplayOnlyPrefecture(p), true, `${year} properties`)
      assert.equal(isDisplayOnlyPrefecture({ ...p }), true, `${year} flat`)
      assert.equal(isDisplayOnlyPrefecture({ ...p, year: String(year) }), true, `${year} string year`)

      const result = classifyUnitFeature(feature(p), 'prefecture')
      assert.equal(result.special, true, `${year} special`)
      assert.equal(result.category, null, `${year} category`)
      assert.equal(result.reason, 'display-only-prefecture', `${year} reason`)
      assert.equal(classifyUnitFeature(p, 'prefecture').special, true, `${year} flat classify`)
    }
  }
})

test('wrong id, wrong year, wrong level and malformed input never match', () => {
  const carrier = feature(props(SAMPLE_1980_ID, 1980, 'prefecture'))
  assert.equal(isDisplayOnlyPrefecture(carrier), true)

  // Wrong native id (same year/level/code).
  assert.equal(isDisplayOnlyPrefecture(feature(props(UNKNOWN_ID, 1980, 'prefecture'))), false)
  assert.equal(isDisplayOnlyPrefecture(feature(props('not-a-64-hex-id', 1980, 'prefecture'))), false)
  assert.equal(classifyUnitFeature(feature(props(UNKNOWN_ID, 1980, 'prefecture')), 'prefecture').special, false)

  // Wrong year: cross-year id reuse and outside-registry years.
  for (const year of [1979, 1981, 1989, 1990, 1997, 1998]) {
    assert.equal(isDisplayOnlyPrefecture(feature(props(SAMPLE_1980_ID, year, 'prefecture'))), false, String(year))
  }
  assert.equal(isDisplayOnlyPrefecture(feature(props(SAMPLE_1997_ID, 1990, 'prefecture'))), false)
  assert.equal(isDisplayOnlyPrefecture(feature(props(SAMPLE_1997_ID, 1980, 'prefecture'))), false)

  // Wrong level: same id/year, other layers stay untouched.
  for (const level of ['county', 'province', 'prefecture ', 'prefecturex', '']) {
    if (level.trim().toLowerCase() === 'prefecture') continue
    assert.equal(isDisplayOnlyPrefecture(feature(props(SAMPLE_1980_ID, 1980, level))), false, level || 'blank')
  }
  const county = classifyUnitFeature(feature(props(SAMPLE_1980_ID, 1980, 'county')), 'county')
  assert.equal(county.special, false)
  assert.equal(county.category, '未分类')

  // Explicit level conflicts are never overridden by a caller fallback hint.
  const countyProps = props(SAMPLE_1980_ID, 1980, 'county')
  assert.equal(isDisplayOnlyPrefecture(feature(countyProps), 'prefecture'), false)
  assert.equal(isDisplayOnlyPrefecture(countyProps, 'prefecture'), false)
  assert.equal(classifyUnitFeature(feature(countyProps), 'prefecture').special, false)

  // Missing level never matches, even if a caller supplies a fallback level hint.
  const missingLevel = { featureId: SAMPLE_1980_ID, year: 1980, code: '110000', kind: '' }
  assert.equal(isDisplayOnlyPrefecture(feature(missingLevel)), false)
  assert.equal(isDisplayOnlyPrefecture(feature(missingLevel), 'prefecture'), false)
  assert.equal(classifyUnitFeature(feature(missingLevel), 'prefecture').special, false)

  // Malformed / missing fields fail closed (no throw).
  assert.equal(isDisplayOnlyPrefecture(feature({ featureId: SAMPLE_1980_ID, year: 1980 })), false)
  assert.equal(isDisplayOnlyPrefecture(feature({ featureId: SAMPLE_1980_ID, level: 'prefecture' })), false)
  assert.equal(isDisplayOnlyPrefecture(feature({ year: 1980, level: 'prefecture' })), false)
  for (const bad of [null, undefined, 0, '', 'id', [], {}]) {
    assert.equal(isDisplayOnlyPrefecture(bad), false)
  }
})

test('1973 Chizhou and ordinary same-code prefectures are not display-only', () => {
  const chizhou = feature({
    featureId: CHIZHOU_1973_ID,
    code: '342900',
    name: '池州专区',
    level: 'prefecture',
    provinceCode: '340000',
    year: 1973,
    kind: '地区'
  })
  assert.equal(isDisplayOnlyPrefecture(chizhou), false)
  assert.equal(isDisplayOnlyPrefecture({ ...chizhou.properties, year: 1980 }), false)
  const chizhouClass = classifyUnitFeature(chizhou, 'prefecture')
  assert.equal(chizhouClass.special, false)
  assert.equal(chizhouClass.category, '地区')

  // Same code + same year as a registered 1980 carrier, but an ordinary id/kind.
  const sameCode1980 = feature(props(UNKNOWN_ID, 1980, 'prefecture', {
    code: '110000', name: '北京市', kind: '地级市'
  }))
  assert.equal(isDisplayOnlyPrefecture(sameCode1980), false)
  const normal1980 = classifyUnitFeature(sameCode1980, 'prefecture')
  assert.equal(normal1980.special, false)
  assert.equal(normal1980.category, '地级市')

  // Same code + blank kind + same year, still a different (unregistered) carrier.
  const blankSameCode = feature(props(UNKNOWN_ID, 1980, 'prefecture', {
    code: '110000', name: '北京市省级直辖辖域覆盖', kind: ''
  }))
  assert.equal(isDisplayOnlyPrefecture(blankSameCode), false)
  const blankResult = classifyUnitFeature(blankSameCode, 'prefecture')
  assert.equal(blankResult.special, false)
  assert.equal(blankResult.category, '未分类')

  // 1997 same-code ordinary prefecture stays normal (different id, normal kind).
  const sameCode1997 = feature(props(UNKNOWN_ID, 1997, 'prefecture', {
    code: '429000', name: '湖北省直辖县级行政单位', kind: '地级市'
  }))
  assert.equal(isDisplayOnlyPrefecture(sameCode1997), false)
  const normal1997 = classifyUnitFeature(sameCode1997, 'prefecture')
  assert.equal(normal1997.special, false)
  assert.equal(normal1997.category, '地级市')

  // The actual registered carrier with the same code IS special.
  assert.equal(
    classifyUnitFeature(feature(props(SAMPLE_1997_ID, 1997, 'prefecture', {
      code: '429000', name: '湖北省省直辖县级行政单位', kind: 'R2载体'
    })), 'prefecture').special,
    true
  )
})

test('summarizeUnitFeatures counts only registered carriers as special, preserving normal totals', () => {
  const year = 1985
  const ids = DISPLAY_ONLY_PREFECTURE_BY_YEAR[String(year)]
  const rows = ids.map((id) => feature(props(id, year, 'prefecture', { kind: '' })))
  rows.push(feature(props('a'.repeat(64), year, 'prefecture', { code: '110100', kind: '地级市' })))
  rows.push(feature(props('b'.repeat(64), year, 'prefecture', { code: '110000', kind: '地级市' })))

  const got = summarizeUnitFeatures(rows, { level: 'prefecture', year })
  assert.equal(got.total, ids.length + 2)
  assert.equal(got.specialCount, ids.length)
  assert.equal(got.normalCount, 2)
  assert.deepEqual(Object.fromEntries(got.categories.map((x) => [x.label, x.count])), { 地级市: 2 })

  // Precomputed aggregates were not touched by this change.
  assert.deepEqual(
    (({ normalCount, specialCount, total }) => ({ normalCount, specialCount, total }))(
      getUnitSummary({ year: 1985, level: 'prefecture', scope: 'all' })
    ),
    { normalCount: 323, specialCount: 22, total: 345 }
  )
  assert.deepEqual(
    (({ normalCount, specialCount, total }) => ({ normalCount, specialCount, total }))(
      getUnitSummary({ year: 1997, level: 'prefecture', scope: 'all' })
    ),
    { normalCount: 335, specialCount: 10, total: 345 }
  )
})

test('homepage summary bundle stays free of display-only dependencies', () => {
  const homeSource = fs.readFileSync(path.join(SITE, 'src/atlas/unitCategorySummaryHome.js'), 'utf8')
  assert.doesNotMatch(homeSource, /displayCarriers|isDisplayOnlyPrefecture|classifyUnitFeature|summarizeUnitFeatures/)
  const carriersSource = fs.readFileSync(path.join(SITE, 'src/atlas/displayCarriers.js'), 'utf8')
  assert.equal(/^\s*import\s/m.test(carriersSource), false, 'displayCarriers must stay dependency-free')
  assert.equal(/require\s*\(/.test(carriersSource), false)
  assert.equal(/\b(window|document|location|fetch)\b/.test(carriersSource), false)
  assert.equal(/[A-Za-z]:[\\/]/.test(carriersSource), false, 'no local drive paths in generated registry')
})
