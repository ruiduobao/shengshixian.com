/*
 * Atlas 双击下钻与移动端返回条布局最小离线回归。
 * 仅合成夹具；无网络、无浏览器、无 D/F 样本读取。
 * 本候选不接入属性接口或 relations，地级 -> 县级只走同年面几何包含。
 */
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import {
  nextDrillLevel,
  normalizeDrillLevel,
  drillLevelLabel,
  drillReturnTarget,
  filterFeaturesForDrill,
  countyBelongsToPrefecture,
  prefectureBelongsToProvince,
  pointInPolygons
} from '../src/atlas/drilldown.js'

function feature(id, level, code, opts = {}) {
  const year = opts.year ?? 2023
  const props = {
    featureId: id,
    code,
    name: opts.name || `${level}-${code}`,
    level,
    provinceCode: opts.provinceCode || '510000',
    provinceName: opts.provinceName || '四川省',
    year,
    kind: opts.kind || (level === 'province' ? '省' : level === 'prefecture' ? '地级市' : '县')
  }
  return {
    featureId: id,
    code: props.code,
    name: props.name,
    level,
    provinceCode: props.provinceCode,
    provinceName: props.provinceName,
    year,
    kind: props.kind,
    properties: props,
    geometry: opts.geometry === undefined ? null : opts.geometry
  }
}

const square = (x0, y0, x1, y1) => ({
  type: 'Polygon',
  coordinates: [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]]
})

test('drill levels and return targets are explicit and bounded', () => {
  assert.equal(nextDrillLevel('province'), 'prefecture')
  assert.equal(nextDrillLevel('prefecture'), 'county')
  assert.equal(nextDrillLevel('county'), '')
  assert.equal(normalizeDrillLevel('PROVINCE'), 'province')
  assert.equal(normalizeDrillLevel('county'), '')
  assert.equal(drillLevelLabel('prefecture'), '地级')
  assert.deepEqual(drillReturnTarget({ level: 'province', provinceCode: '510000' }), {
    level: 'province', province: 'all', label: '返回省级', title: '返回全国省级地图'
  })
  const back = drillReturnTarget({ level: 'prefecture', provinceCode: '510000' }, { provinceName: '四川省' })
  assert.equal(back.level, 'prefecture')
  assert.equal(back.province, '510000')
  assert.equal(back.label, '返回地级')
  assert.match(back.title, /四川省/)
})

test('prefecture -> province uses same-year public provinceCode; no prefix/name guessing', () => {
  const parent = feature('prov-510000', 'province', '510000', { provinceCode: '510000', name: '四川省' })
  const sameYear = feature('pref-513200', 'prefecture', '513200', { provinceCode: '510000', name: '阿坝藏族羌族自治州' })
  const wrongProvince = feature('pref-x', 'prefecture', '510100', { provinceCode: '120000', name: '同名市' })
  const wrongYear = feature('pref-old', 'prefecture', '513200', { provinceCode: '510000', year: 2022 })
  const filtered = filterFeaturesForDrill([sameYear, wrongProvince, wrongYear], {
    level: 'prefecture', year: 2023, drillParent: { level: 'province', code: '510000', provinceCode: '510000' },
    parentFeature: parent
  })
  assert.deepEqual(filtered.map((f) => f.featureId), ['pref-513200'])
  assert.equal(prefectureBelongsToProvince(wrongProvince, parent, 2023), false)
  assert.equal(prefectureBelongsToProvince(sameYear, parent, 2023), true)
  assert.equal(prefectureBelongsToProvince(wrongYear, parent, 2023), false)
})

test('geometry fallback works for normal prefecture but never code-prefix guesses', () => {
  const pref = feature('p', 'prefecture', '370100', { geometry: square(0, 0, 10, 10) })
  const inside = feature('c1', 'county', '370102', { geometry: square(1, 1, 2, 2) })
  const outside = feature('c2', 'county', '370103', { geometry: square(20, 20, 21, 21) })
  const otherProvince = feature('c3', 'county', '370104', { provinceCode: '120000', geometry: square(1, 1, 2, 2) })
  assert.equal(pointInPolygons([pref.geometry.coordinates], [1.5, 1.5]), true)
  assert.equal(countyBelongsToPrefecture(inside, pref, 2023), true)
  assert.equal(countyBelongsToPrefecture(outside, pref, 2023), false)
  assert.equal(countyBelongsToPrefecture(otherProvince, pref, 2023), false)
  const children = filterFeaturesForDrill([inside, outside, otherProvince], {
    level: 'county', year: 2023,
    drillParent: { level: 'prefecture', featureId: 'p', code: '370100', provinceCode: '510000' },
    parentFeature: pref
  })
  assert.deepEqual(children.map((f) => f.featureId), ['c1'])

  // 任一方没有几何时，不再使用代码前缀/名称兜底（fail closed）
  const noGeometryPref = feature('p-nogeo', 'prefecture', '379000')
  const prefixedCounty = feature('c-prefix', 'county', '379001')
  assert.equal(countyBelongsToPrefecture(prefixedCounty, noGeometryPref, 2023), false)

  // 载体地级即使几何包含也返回空下级
  const carrier = feature('p-carrier', 'prefecture', '500100', {
    name: '市辖区', kind: '市辖区', provinceCode: '500000',
    geometry: square(0, 0, 10, 10)
  })
  assert.deepEqual(filterFeaturesForDrill([inside], {
    level: 'county', year: 2023,
    drillParent: { level: 'prefecture', featureId: 'p-carrier', code: '500100', provinceCode: '500000' },
    parentFeature: carrier
  }), [])
  // 跨年父属不复用
  const oldParent = feature('p-old', 'prefecture', '370100', { year: 2022, geometry: square(0, 0, 10, 10) })
  assert.deepEqual(filterFeaturesForDrill([inside], {
    level: 'county', year: 2023,
    drillParent: { level: 'prefecture', featureId: 'p-old', code: '370100', provinceCode: '510000', year: 2022 },
    parentFeature: oldParent
  }), [])
})

test('candidate Atlas keeps drill UI layout fix and does not wire attributes or relations', () => {
  const atlas = fs.readFileSync(new URL('../src/views/Atlas.vue', import.meta.url), 'utf8')
  assert.match(atlas, /@drill="onMapDrill"/)
  assert.match(atlas, /class="drill-bar" role="navigation" aria-label="下钻返回路径"/)
  assert.match(atlas, /class="drill-bar__back"[^>]*@click="backFromDrill"/)
  assert.match(atlas, /'has-drill': Boolean\(drillParent\)/)
  assert.match(atlas, /visibleFeatures\.length/)
  // 明确不接入属性接口与 relations
  assert.doesNotMatch(atlas, /featureAttributes|AtlasFeatureAttributes|native-feature-attributes|parentRelations|createParentRelationLoader/)
  assert.doesNotMatch(atlas, /\/relations\//)

  // 返回条层级低于工具栏，桌面/窄屏均避免遮挡工具栏与详情抽屉
  const baseDrill = atlas.match(/\.drill-bar\s*\{([\s\S]*?)\n\}/)
  assert.ok(baseDrill, 'missing base .drill-bar rule')
  assert.match(baseDrill[1], /z-index:\s*11;/)
  const baseTools = atlas.match(/\.tools\s*\{([\s\S]*?)\n\}/)
  assert.ok(baseTools, 'missing .tools rule')
  assert.match(baseTools[1], /z-index:\s*12;/)
  assert.match(atlas, /\.stage\.has-detail \.drill-bar,\s*\.stage\.has-changes \.drill-bar\s*\{[\s\S]*?bottom:\s*88px;/)
  assert.match(atlas, /\.drill-bar,\s*\.stage\.has-detail \.drill-bar,\s*\.stage\.has-changes \.drill-bar\s*\{[\s\S]*?bottom:\s*68px;/)
  const mobileBlock = atlas.slice(atlas.indexOf('@media (max-width: 860px)'))
  assert.ok(mobileBlock.length > 0, 'missing mobile media block')
  assert.match(mobileBlock, /\.tools,\s*\.stage\.has-detail \.tools\s*\{[\s\S]*?top:\s*74px;/)
  assert.match(mobileBlock, /\.detail\s*\{[\s\S]*?bottom:\s*140px;/)
})
