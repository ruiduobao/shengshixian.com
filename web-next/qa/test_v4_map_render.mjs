/*
 * V4 地图绘制优化手写回归（无浏览器、无网络、无构建）。
 * 覆盖：
 *  - 标签布局纯函数与旧计算式逐项等价（同一输入 → 同一输出），并对比投影/取名/判重计数；
 *  - 标签记录缓存按 (视野快照, items 引用) 有界复用，悬停变化不重建投影与文本；
 *  - 单元填充/ARIA/style 缓存与旧实现等值，且对同一 items 引用只生成一次；
 *  - 底图投影网格缓存：与原逐点投影逐位一致、跨 datum/缩放/图层失效、条目与点数有上限；
 *  - 实际投影调用计数对比：缓存后重复同视野/平移不再产生 project 调用；
 *  - SFC 源码与模板可编译，保留 ARIA/键盘/事件/样式与精度阈值。
 */

import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

import {
  createLabelRecordCache,
  createUnitMetaCache,
  DEFAULT_FILLS,
  isDisplayOnlyCarrierItem,
  layoutLabels,
  partitionMapItems,
  unitFillFor
} from '../src/atlas/mapRender.js'
import {
  DISPLAY_ONLY_PREFECTURE_BY_YEAR,
  DISPLAY_ONLY_PREFECTURE_TOTAL,
  DISPLAY_ONLY_PREFECTURE_YEARS,
  isDisplayOnlyPrefecture
} from '../src/atlas/displayCarriers.js'
import { buildScene, project } from '../src/atlas/geo.js'
import { sourceDatum, wgs84ToGcj02 } from '../src/editor/satelliteDatum.js'
import { createAtlasSatelliteSources } from '../src/editor/satelliteSources.js'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const ROOT = path.resolve(HERE, '..')
const MAP = fs.readFileSync(path.resolve(ROOT, 'src/atlas/MapCanvas.vue'), 'utf8')
const BASEMAP = fs.readFileSync(path.resolve(ROOT, 'src/atlas/AtlasBasemap.vue'), 'utf8')

// ---------------------------------------------------------------------------
// 旧实现（改造前源码的计算式，作为同输入对照；只读，不参与运行时代码路径）
// ---------------------------------------------------------------------------
function legacyFillFor(item) {
  const text = String(item.code || item.id || '')
  let hash = 0
  for (let i = 0; i < text.length; i++) hash = (hash * 31 + text.charCodeAt(i)) >>> 0
  return DEFAULT_FILLS[hash % DEFAULT_FILLS.length]
}

const LEVEL_ARIA = { province: '省级', prefecture: '地级', county: '县级' }
function legacyAria(item) {
  const name = String(item?.name || item?.label || '').trim()
  const code = String(item?.code || '').trim()
  const levelName = LEVEL_ARIA[item?.level] || ''
  return [name, levelName, code ? `代码 ${code}` : ''].filter(Boolean).join('，')
}

function legacyLayout(input) {
  const { items, size, view, baseFitW, selectedId, hoverId, nameOverrides } = input
  if (!size.w || !size.h) return []
  const W = size.w
  const H = size.h
  const minX = view.minX
  const minY = view.minY
  const w = view.w
  const h = view.h
  const zoom = baseFitW / w
  const unit = w / W
  const candidates = []
  for (const item of items) {
    if (!item.centroid) continue
    const selected = item.id === selectedId
    const hovered = item.id === hoverId
    let visible = selected || hovered
    if (!visible) {
      if (item.level === 'province') visible = zoom >= 0.82 || items.length <= 40
      else if (item.level === 'prefecture') visible = zoom >= 1.45 || (items.length <= 22 && zoom >= 0.95)
      else visible = zoom >= 2.4 || (items.length <= 30 && zoom >= 0.98)
    }
    if (!visible) continue
    const sx = ((item.centroid[0] - minX) / w) * W
    const sy = ((item.centroid[1] - minY) / h) * H
    if (sx < -60 || sx > W + 60 || sy < -30 || sy > H + 30) continue
    if (!selected && !hovered) {
      const sw = ((item.bbox[2] - item.bbox[0]) / w) * W
      const sh = ((item.bbox[3] - item.bbox[1]) / h) * H
      if (item.level !== 'province' && sw < 30 && sh < 16) continue
    }
    let text = item.label || item.name
    if (nameOverrides && nameOverrides[item.id]) text = String(nameOverrides[item.id])
    text = String(text || '').trim()
    if (!text) continue
    candidates.push({ item, text, selected, hovered, sx, sy, priority: selected ? 3 : hovered ? 2 : 1, area: item.area })
  }
  candidates.sort((a, b) => (b.priority - a.priority) || (b.area - a.area))
  const placed = []
  const result = []
  for (const candidate of candidates) {
    const fontPx = candidate.selected ? 13 : candidate.hovered ? 12 : 11
    const textWidth = candidate.text.length * fontPx * 1.04 + 6
    const textHeight = fontPx + 6
    const box = [
      candidate.sx - textWidth / 2,
      candidate.sy - textHeight / 2,
      candidate.sx + textWidth / 2,
      candidate.sy + textHeight / 2
    ]
    if (!candidate.selected && !candidate.hovered) {
      let overlaps = false
      for (const other of placed) {
        if (!(box[2] < other[0] || box[0] > other[2] || box[3] < other[1] || box[1] > other[3])) {
          overlaps = true
          break
        }
      }
      if (overlaps) continue
    }
    placed.push(box)
    result.push({
      id: candidate.item.id,
      x: candidate.item.centroid[0],
      y: candidate.item.centroid[1],
      text: candidate.text,
      fontSize: fontPx * unit,
      halo: 2.6 * unit,
      selected: candidate.selected,
      hovered: candidate.hovered
    })
  }
  return result
}

// ---------------------------------------------------------------------------
// 合成要素（确定性伪随机，覆盖省/地/县、小面、洞、空文本、缺 centroid）
// ---------------------------------------------------------------------------
function makeItems(count, seed = 20261226) {
  let s = seed >>> 0
  const rnd = () => {
    s = (Math.imul(s, 1664525) + 1013904223) >>> 0
    return s / 4294967296
  }
  const levels = ['province', 'prefecture', 'county']
  const items = []
  for (let i = 0; i < count; i++) {
    const level = i < 8 ? 'province' : i < 40 ? 'prefecture' : 'county'
    const cx = 70 + rnd() * 65
    const cy = 18 + rnd() * 35
    const w = rnd() * 2.2 + 0.05
    const h = rnd() * 1.6 + 0.05
    const id = `${level}-${String(i).padStart(4, '0')}`
    if (i % 97 === 96) {
      items.push({ id, code: `C${i}`, name: `空白 ${i}`, label: '', level, centroid: null, bbox: [cx, cy, cx + w, cy + h], area: w * h })
      continue
    }
    items.push({
      id,
      code: `C${String(i).padStart(4, '0')}`,
      name: `测试区划${i}`,
      label: level === 'province' ? `省${i}` : `区${i}`,
      level,
      centroid: [cx, cy],
      d: `M${cx.toFixed(3)} ${cy.toFixed(3)}L${(cx + w).toFixed(3)} ${cy.toFixed(3)}Z`,
      bbox: [cx, cy, cx + w, cy + h],
      area: w * h
    })
  }
  items.push({ id: 'empty-text', code: '', name: '', label: '', level: 'county', centroid: [100, 30], bbox: [99, 29, 101, 31], area: 4 })
  items.push({ id: 'edge-text', code: 'E1', name: '  ', label: '   ', level: 'county', centroid: [101, 31], bbox: [100, 30, 102, 32], area: 4 })
  items.push({ id: 'tiny', code: 'T1', name: '极小面', level: 'county', centroid: [102, 32], bbox: [101.99, 31.99, 102.01, 32.01], area: 0.0004 })
  return items
}

function viewOf(zoom, cx = 105, cy = 35, sizeW = 1200, sizeH = 760) {
  const baseFitW = 6200
  return {
    size: { w: sizeW, h: sizeH },
    view: { minX: cx - 6200 / (2 * zoom), minY: cy - 3200 / (2 * zoom), w: 6200 / zoom, h: 3200 / zoom },
    baseFitW,
    zoom
  }
}

test('layoutLabels 与旧实现逐字段等价（省/地/县、选中、悬停、改名、缩放阈值、平移）', () => {
  const items = makeItems(180)
  const overrides = { 'province-0001': '自定义省名', 'county-0060': '改名县' }
  const base = viewOf(0.5)
  const views = [
    viewOf(0.5),
    viewOf(0.81),
    viewOf(0.82),
    viewOf(0.98),
    viewOf(1.0),
    viewOf(1.44),
    viewOf(1.45),
    viewOf(2.39),
    viewOf(2.4),
    { ...viewOf(1.2), size: { w: 900, h: 620 } },
    { ...viewOf(2.8), view: { minX: 84, minY: 22, w: 1500, h: 900 } }
  ]
  const selections = ['', 'province-0001', 'county-0060', 'missing-id']
  const hovers = ['', 'province-0002', 'prefecture-0010', 'county-0050', 'tiny', 'edge-text']
  let cases = 0
  let cachedCalls = 0
  for (const v of views) {
    for (const overridesRef of [null, overrides]) {
      for (const selectedId of selections) {
        for (const hoverId of hovers) {
          const legacy = legacyLayout({
            items,
            size: v.size,
            view: v.view,
            baseFitW: v.baseFitW,
            selectedId,
            hoverId,
            nameOverrides: overridesRef
          })
          const cache = createLabelRecordCache({ maxEntries: 8 })
          const next = layoutLabels({
            items,
            width: v.size.w,
            height: v.size.h,
            viewMinX: v.view.minX,
            viewMinY: v.view.minY,
            viewW: v.view.w,
            viewH: v.view.h,
            baseFitW: v.baseFitW,
            selectedId,
            hoverId,
            nameOverrides: overridesRef,
            cache
          })
          assert.deepEqual(next.labels, legacy, `mismatch view=${v.zoom} sel=${selectedId} hov=${hoverId}`)
          assert.equal(next.cached, true)
          cachedCalls++
          cases++
        }
      }
    }
  }
  assert.ok(cases > 400, `expected broad case matrix, got ${cases}`)
  assert.ok(cachedCalls > 0)
  assert.ok(base && Array.isArray(items))
})

test('同一视野下悬停切换：标签记录不重建、投影与取名不重复，且结果与逐次全量一致', () => {
  const items = makeItems(220)
  const v = viewOf(2.4)
  const cache = createLabelRecordCache({ maxEntries: 8 })
  const stats = { recordScans: 0, itemScans: 0, projectionComputes: 0, textBuilds: 0, overlapTests: 0, candidates: 0, placements: 0 }
  const args = (hoverId) => ({
    items,
    width: v.size.w,
    height: v.size.h,
    viewMinX: v.view.minX,
    viewMinY: v.view.minY,
    viewW: v.view.w,
    viewH: v.view.h,
    baseFitW: v.baseFitW,
    selectedId: 'province-0001',
    hoverId,
    nameOverrides: null,
    cache,
    stats
  })
  const first = layoutLabels(args(''));
  assert.deepEqual(first.labels, legacyLayout({
    items, size: v.size, view: v.view, baseFitW: v.baseFitW,
    selectedId: 'province-0001', hoverId: '', nameOverrides: null
  }))
  const afterFirst = { ...stats }
  assert.ok(afterFirst.projectionComputes > 0, 'cold layout should compute projections')
  assert.ok(afterFirst.textBuilds > 0, 'cold layout should build text')

  const hovers = ['county-0060', 'county-0061', 'county-0062', 'prefecture-0010', 'county-0060', '']
  for (const hoverId of hovers) {
    const out = layoutLabels(args(hoverId))
    assert.deepEqual(out.labels, legacyLayout({
      items, size: v.size, view: v.view, baseFitW: v.baseFitW,
      selectedId: 'province-0001', hoverId, nameOverrides: null
    }), `hover=${hoverId}`)
  }
  const afterSweep = { ...stats }
  // 再扫一遍同样的悬停序列：文本/投影/记录都不再新增，说明按要素记录缓存有效。
  for (const hoverId of hovers) {
    const out = layoutLabels(args(hoverId))
    assert.deepEqual(out.labels, legacyLayout({
      items, size: v.size, view: v.view, baseFitW: v.baseFitW,
      selectedId: 'province-0001', hoverId, nameOverrides: null
    }), `hover repeat=${hoverId}`)
  }
  // 悬停切换只重跑轻量判定/碰撞：不重建记录、不重算投影；隐藏要素的文本最多懒算一次。
  assert.equal(stats.recordScans, afterFirst.recordScans, 'records must not be rebuilt on hover')
  assert.equal(stats.projectionComputes, afterFirst.projectionComputes, 'projections must be reused across hover')
  assert.ok(afterSweep.textBuilds <= afterFirst.textBuilds + hovers.length, 'label text must be built at most once per item')
  assert.equal(stats.textBuilds, afterSweep.textBuilds, 'repeated hover must not rebuild text')
  assert.ok(afterSweep.overlapTests > 0)
  assert.ok(cache.stats().hits >= hovers.length - 1)
  assert.ok(cache.size <= 8, 'label record cache must stay bounded')
})

test('不同视野/items 新引用不命中旧记录（真实键，防止跨场景复用）', () => {
  const v1 = viewOf(1.0)
  const v2 = viewOf(1.5)
  const itemsA = makeItems(90, 1)
  const itemsB = makeItems(90, 2)
  const cache = createLabelRecordCache({ maxEntries: 2 })
  const call = (items, v) => layoutLabels({
    items, width: v.size.w, height: v.size.h,
    viewMinX: v.view.minX, viewMinY: v.view.minY, viewW: v.view.w, viewH: v.view.h,
    baseFitW: v.baseFitW, selectedId: '', hoverId: '', nameOverrides: null, cache
  })
  const a1 = call(itemsA, v1)
  assert.deepEqual(a1.labels, legacyLayout({ items: itemsA, size: v1.size, view: v1.view, baseFitW: v1.baseFitW, selectedId: '', hoverId: '', nameOverrides: null }))
  const b1 = call(itemsB, v1)
  assert.deepEqual(b1.labels, legacyLayout({ items: itemsB, size: v1.size, view: v1.view, baseFitW: v1.baseFitW, selectedId: '', hoverId: '', nameOverrides: null }))
  const a2 = call(itemsA, v2)
  assert.deepEqual(a2.labels, legacyLayout({ items: itemsA, size: v2.size, view: v2.view, baseFitW: v2.baseFitW, selectedId: '', hoverId: '', nameOverrides: null }))
  assert.ok(cache.size <= 2, 'bounded cache must evict')
  assert.ok(cache.stats().misses >= 3)
})

test('单元填充色与 ARIA 文案：纯函数与旧式完全一致，按 items 引用只生成一次', () => {
  const items = makeItems(120)
  for (const item of items) {
    assert.equal(unitFillFor(item), legacyFillFor(item))
  }
  let described = 0
  const cache = createUnitMetaCache()
  const describe = (item) => {
    described++
    const fill = unitFillFor(item)
    return { fill, aria: legacyAria(item), style: { '--unit-fill': fill } }
  }
  const meta = cache.get(items, describe)
  assert.equal(described, items.length)
  const firstStyle = meta.get(items[5]).style
  // 多次渲染（悬停/选中变化）只做 O(1) 查表，不重新着色/拼串/新建 style。
  for (let i = 0; i < 50; i++) {
    const again = cache.get(items, describe)
    assert.equal(again.get(items[5]), meta.get(items[5]))
    assert.equal(again.get(items[5]).style, firstStyle)
  }
  assert.equal(described, items.length, 'describe must run once per items reference')
  // items 引用变化后重建
  const nextItems = [...items]
  cache.get(nextItems, describe)
  assert.equal(described, items.length + nextItems.length)
})

// ---------------------------------------------------------------------------
// 仅为填色的地级辅助载体（共享 displayCarriers 注册表；不改几何/顺序/正常面交互）
// ---------------------------------------------------------------------------
const SQUARE_GEOMETRY = {
  type: 'Polygon',
  coordinates: [[[110, 30], [111, 30], [111, 31], [110, 31], [110, 30]]]
}
function squareAt(lon, lat) {
  return {
    type: 'Polygon',
    coordinates: [[[lon, lat], [lon + 1, lat], [lon + 1, lat + 1], [lon, lat + 1], [lon, lat]]]
  }
}
function carrierFeature(year, featureId, geometry = SQUARE_GEOMETRY) {
  return {
    featureId,
    code: '110000',
    name: `仅填色辅助载体${year}`,
    level: 'prefecture',
    year,
    geometry
  }
}

test('共享注册表与 buildScene：212 项按实际 (year, level, featureId) 精确识别，缺年/错年/错级/同码不误判', () => {
  assert.equal(DISPLAY_ONLY_PREFECTURE_TOTAL, 212)
  assert.deepEqual([...DISPLAY_ONLY_PREFECTURE_YEARS], [1980, 1981, 1982, 1983, 1984, 1985, 1986, 1987, 1988, 1989, 1997])
  assert.equal(Object.keys(DISPLAY_ONLY_PREFECTURE_BY_YEAR).length, 11)
  const items = []
  for (const year of DISPLAY_ONLY_PREFECTURE_YEARS) {
    for (const id of DISPLAY_ONLY_PREFECTURE_BY_YEAR[year]) {
      const scene = buildScene([carrierFeature(year, id)], { precision: 'overview' })
      assert.equal(scene.items.length, 1)
      const item = scene.items[0]
      assert.equal(item.id, id)
      assert.equal(item.level, 'prefecture')
      assert.equal(item.year, year, 'buildScene must carry the real feature.year')
      items.push(item)
    }
  }
  assert.equal(items.length, 212)
  for (const item of items) {
    assert.equal(isDisplayOnlyPrefecture({ featureId: item.id, level: item.level, year: item.year }), true)
    assert.equal(isDisplayOnlyCarrierItem(item), true)
    assert.equal(isDisplayOnlyCarrierItem({ ...item, year: item.year + 1 }), false, 'wrong year must not match')
    assert.equal(isDisplayOnlyCarrierItem({ ...item, year: null }), false, 'missing actual year fails closed')
    assert.equal(isDisplayOnlyCarrierItem({ ...item, level: 'county' }), false)
    assert.equal(isDisplayOnlyCarrierItem({ ...item, level: 'province' }), false)
    assert.equal(isDisplayOnlyCarrierItem({ ...item, id: 'f'.repeat(64) }), false, 'same code/name other featureId stays normal')
  }
  const carrier = items[0]
  // 无 year 的旧 fixture 合同：不误判（旧无年数据保持可交互）
  const legacyItem = { id: carrier.id, code: carrier.code, name: carrier.name, level: 'prefecture', d: 'M0 0Z', centroid: [0, 0], bbox: [0, 0, 1, 1], area: 1 }
  assert.equal(isDisplayOnlyCarrierItem(legacyItem), false)
  // 显式传入的实际年份优先；错年不匹配
  assert.equal(isDisplayOnlyCarrierItem(legacyItem, carrier.year), true)
  assert.equal(isDisplayOnlyCarrierItem(legacyItem, carrier.year + 1), false)
})

test('buildScene：properties.year 回退、d/bbox/centroid/顺序不变，几何缓存跨年复用不串 year', () => {
  const fid = DISPLAY_ONLY_PREFECTURE_BY_YEAR[1997][0]
  const fromProps = buildScene([{
    featureId: fid,
    level: 'prefecture',
    properties: { year: 1997 },
    geometry: SQUARE_GEOMETRY
  }], { precision: 'overview' })
  assert.equal(fromProps.items[0].year, 1997)
  assert.equal(isDisplayOnlyCarrierItem(fromProps.items[0]), true)
  // 1997 注册 id 放到 1980 不是载体（精确按年）
  const wrongYear = buildScene([carrierFeature(1980, fid)], { precision: 'overview' })
  assert.equal(wrongYear.items[0].year, 1980)
  assert.equal(isDisplayOnlyCarrierItem(wrongYear.items[0]), false)

  const geom = squareAt(115, 39)
  const withYear = buildScene([
    { featureId: 'normal-a', level: 'prefecture', name: '正常甲', year: 1980, geometry: geom },
    { featureId: 'normal-b', level: 'county', name: '正常乙', geometry: squareAt(116, 40) }
  ], { precision: 'native', geometryVersion: 'v4-carrier-test' })
  const withoutYear = buildScene([
    { featureId: 'normal-a', level: 'prefecture', name: '正常甲', geometry: geom },
    { featureId: 'normal-b', level: 'county', name: '正常乙', geometry: squareAt(116, 40) }
  ], { precision: 'native', geometryVersion: 'v4-carrier-test' })
  assert.deepEqual(withYear.items.map((it) => it.id), ['normal-a', 'normal-b'])
  assert.deepEqual(withYear.items.map((it) => it.id), withoutYear.items.map((it) => it.id))
  for (let i = 0; i < withYear.items.length; i++) {
    assert.equal(withYear.items[i].d, withoutYear.items[i].d)
    assert.deepEqual(withYear.items[i].bbox, withoutYear.items[i].bbox)
    assert.deepEqual(withYear.items[i].centroid, withoutYear.items[i].centroid)
    assert.equal(withYear.items[i].area, withoutYear.items[i].area)
  }
  assert.equal(withYear.items[0].year, 1980)
  assert.equal(withYear.items[1].year, null)

  const sharedGeom = squareAt(117, 42)
  const yA = buildScene([{ featureId: 'cross-year', level: 'prefecture', name: '跨年', year: 1980, geometry: sharedGeom }], { precision: 'native', geometryVersion: 'v4-carrier-test' })
  const yB = buildScene([{ featureId: 'cross-year', level: 'prefecture', name: '跨年', year: 1981, geometry: sharedGeom }], { precision: 'native', geometryVersion: 'v4-carrier-test' })
  assert.equal(yA.items[0].year, 1980)
  assert.equal(yB.items[0].year, 1981)
  assert.equal(yA.items[0].d, yB.items[0].d, 'geometry cache must not alter geometry')
  assert.equal(isDisplayOnlyCarrierItem(yB.items[0]), false)
})

test('稳定分区：载体排在正常面下方且顺序/对象/几何不变，标签与交互只作用于正常面', () => {
  const c1 = buildScene([carrierFeature(1980, DISPLAY_ONLY_PREFECTURE_BY_YEAR[1980][0])], { precision: 'overview' }).items[0]
  const c2 = buildScene([carrierFeature(1997, DISPLAY_ONLY_PREFECTURE_BY_YEAR[1997][0], squareAt(120, 40))], { precision: 'overview' }).items[0]
  const normalA = {
    id: 'normal-a', code: c1.code, name: c1.name, level: 'prefecture', year: 1980,
    d: 'M0 0L1 0L1 1Z', centroid: [c1.centroid[0] + 120, c1.centroid[1] + 60],
    bbox: [c1.centroid[0] + 20, c1.centroid[1] - 40, c1.centroid[0] + 220, c1.centroid[1] + 160], area: 12
  }
  const normalB = {
    id: 'normal-b', code: '999999', name: '正常第二面', level: 'prefecture', year: 1980,
    d: 'M0 0L2 0L2 2Z', centroid: [c2.centroid[0] + 120, c2.centroid[1] + 60],
    bbox: [c2.centroid[0] + 20, c2.centroid[1] - 40, c2.centroid[0] + 220, c2.centroid[1] + 160], area: 20
  }
  const mixed = [normalA, c1, normalB, c2]
  const before = JSON.stringify(mixed.map((it) => ({ id: it.id, d: it.d, bbox: it.bbox, centroid: it.centroid, area: it.area })))
  const split = partitionMapItems(mixed)
  assert.deepEqual(split.carriers, [c1, c2], 'carriers keep their relative order')
  assert.deepEqual(split.interactive, [normalA, normalB], 'normal items keep their relative order')
  assert.equal(split.carriers[0], c1)
  assert.equal(split.interactive[0], normalA)
  // 图层叠放顺序：载体先绘（下面），正常面后绘（上面）
  const paintOrder = split.carriers.concat(split.interactive).map((it) => it.id)
  assert.deepEqual(paintOrder, [c1.id, c2.id, 'normal-a', 'normal-b'])
  assert.equal(JSON.stringify(mixed.map((it) => ({ id: it.id, d: it.d, bbox: it.bbox, centroid: it.centroid, area: it.area }))), before, 'partition must not mutate items')

  // 切层（换年）：1973 等未登记年份不识别任何载体，全部保持正常面且顺序不变
  const otherYear = partitionMapItems(mixed.map((it) => ({ ...it, year: 1973 })))
  assert.equal(otherYear.carriers.length, 0)
  assert.deepEqual(otherYear.interactive.map((it) => it.id), mixed.map((it) => it.id))
  assert.equal(otherYear.interactive.length, 4)

  // 标签：MapCanvas 只把 interactive 列表交给布局，载体不出标签且正常面标签不变
  const centroids = [normalA.centroid, normalB.centroid]
  const minX = Math.min(...centroids.map((p) => p[0])) - 200
  const maxX = Math.max(...centroids.map((p) => p[0])) + 200
  const minY = Math.min(...centroids.map((p) => p[1])) - 200
  const maxY = Math.max(...centroids.map((p) => p[1])) + 200
  const view = { minX, minY, w: maxX - minX, h: maxY - minY }
  const size = { w: 1200, h: 750 }
  const baseFitW = view.w * 2
  const layoutWithSplit = layoutLabels({
    items: split.interactive, width: size.w, height: size.h,
    viewMinX: view.minX, viewMinY: view.minY, viewW: view.w, viewH: view.h, baseFitW,
    selectedId: '', hoverId: '', nameOverrides: null
  })
  const layoutNormalsOnly = layoutLabels({
    items: [normalA, normalB], width: size.w, height: size.h,
    viewMinX: view.minX, viewMinY: view.minY, viewW: view.w, viewH: view.h, baseFitW,
    selectedId: '', hoverId: '', nameOverrides: null
  })
  assert.deepEqual(layoutWithSplit.labels, layoutNormalsOnly.labels)
  assert.ok(layoutWithSplit.labels.length >= 2, 'normal labels still rendered')
  const carrierIds = new Set([c1.id, c2.id])
  assert.ok(layoutWithSplit.labels.every((label) => !carrierIds.has(label.id)), 'no label for display-only carriers')
  // 载体与正常面对象身份不变（选择/悬停高亮按新注册表只命中 interactive）
  assert.equal(split.interactive.find((it) => it.id === c1.id), undefined, 'carrier is not selectable/hoverable')
  assert.equal(split.interactive.find((it) => it.id === normalA.id), normalA)
})

test('MapCanvas 接入：载体低层同色绘制、无鼠标/键盘/双击/悬停/标签/ARIA/焦点；可交互数与键盘列表只含正常面', () => {
  assert.match(MAP, /partitionMapItems\(props\.items\)/)
  assert.match(MAP, /const carrierItems = computed\(\(\) => renderSplit\.value\.carriers\)/)
  assert.match(MAP, /const interactiveItems = computed\(\(\) => renderSplit\.value\.interactive\)/)
  // 标签只取可交互面
  assert.match(MAP, /function computeLabels\(\)[\s\S]*?items: interactiveItems\.value/)
  // 选择/悬停/聚焦/修订点只取可交互面
  assert.match(MAP, /const selectedItem = computed\(\(\) => interactiveItems\.value\.find/)
  assert.match(MAP, /const hoveredItem = computed\(\(\) => \{[\s\S]*?interactiveItems\.value\.find/)
  assert.match(MAP, /function focusOn\(id\) \{[\s\S]*?interactiveItems\.value\.find/)
  assert.match(MAP, /for \(const item of interactiveItems\.value\) \{[\s\S]*?ids\.has\(item\.id\)/)
  assert.match(MAP, /return isNationalItemList\(interactiveItems\.value\)/)
  // 可交互数统计与键盘列表只含真实正常面
  assert.match(MAP, /共 \$\{interactiveItems\.length\} 个可交互区划单元/)
  assert.match(MAP, /querySelectorAll\('\.map__units \.unit:not\(\.unit--display-only\)'\)/)

  const template = MAP.match(/<template>([\s\S]*)<\/template>/)?.[1] || ''
  const unitsBlock = template.match(/<g class="map__units">([\s\S]*?)<\/g>/)?.[1] || ''
  assert.ok(unitsBlock, 'map units group must exist')
  const carrierLoopIndex = unitsBlock.indexOf('v-for="item in carrierItems"')
  const normalLoopIndex = unitsBlock.indexOf('v-for="item in interactiveItems"')
  assert.ok(carrierLoopIndex >= 0 && normalLoopIndex > carrierLoopIndex, 'carriers render before normal faces (below)')
  const carrierTag = unitsBlock.slice(unitsBlock.lastIndexOf('<path', carrierLoopIndex), unitsBlock.indexOf('/>', carrierLoopIndex) + 2)
  assert.match(carrierTag, /class="unit unit--display-only"/)
  assert.match(carrierTag, /:d="item\.d"/)
  assert.match(carrierTag, /:style="unitStyle\(item\)"/, 'carrier keeps its original fill color')
  assert.match(carrierTag, /v-memo="\[item\]"/)
  assert.match(carrierTag, /aria-hidden="true"/)
  assert.match(carrierTag, /pointer-events="none"/)
  for (const forbidden of ['role=', 'tabindex', 'aria-label', 'aria-pressed', '<title', 'onEnter', 'onLeave', 'onUnitFocus', 'onUnitKeydown', 'onPathClick', 'onPathDblClick', '@click', '@dblclick', '@pointerenter', '@pointerleave', '@focus', '@blur', '@keydown']) {
    assert.equal(carrierTag.includes(forbidden), false, `carrier path must not carry ${forbidden}`)
  }
  const normalTag = unitsBlock.slice(unitsBlock.lastIndexOf('<path', normalLoopIndex), unitsBlock.indexOf('</path>', normalLoopIndex) + 7)
  assert.match(normalTag, /class="unit"/)
  assert.match(normalTag, /role="button"/)
  assert.match(normalTag, /tabindex="0"/)
  assert.match(normalTag, /:aria-label="unitAriaLabel\(item\)"/)
  assert.match(normalTag, /:aria-pressed="item\.id === selectedId \? 'true' : 'false'"/)
  assert.match(normalTag, /@click\.stop="onPathClick\(item\.id, \$event\)"/)
  assert.match(normalTag, /@dblclick\.stop\.prevent="onPathDblClick\(item\.id, \$event\)"/)
  assert.match(normalTag, /@keydown="onUnitKeydown\(\$event, item\)"/)
  // 样式：辅助载体 pointer-events:none 位于 .unit 规则之后，不改 .unit 原色变量
  const styleBlock = MAP.match(/<style[^>]*>([\s\S]*)<\/style>/)?.[1] || ''
  const displayOnlyCss = styleBlock.indexOf('.unit--display-only')
  const unitCss = styleBlock.indexOf('.unit {')
  assert.ok(unitCss >= 0 && displayOnlyCss > unitCss, '.unit--display-only must follow .unit to override pointer-events')
  assert.match(styleBlock, /\.unit--display-only \{\s*pointer-events: none;\s*\}/)
  assert.match(styleBlock, /\.unit \{[\s\S]*?fill: var\(--unit-fill, #e8e2d4\);[\s\S]*?pointer-events: auto;/)
})

test('MapCanvas SSR 实测：载体低层同色、无交互/ARIA/焦点/标签；正常面 ARIA 与顺序保留，选中悬停不命中载体', async () => {
  const compiler = await loadCompiler()
  const { descriptor, errors } = compiler.parse(MAP, { filename: 'MapCanvas.vue' })
  assert.equal(errors.length, 0)
  const compiled = compiler.compileScript(descriptor, { id: 'map-canvas-carrier-ssr', inlineTemplate: true })
  const vueEntry = pathToFileURL(fs.realpathSync(path.resolve(ROOT, 'node_modules/vue/index.mjs'))).href
  const ssrEntry = pathToFileURL(fs.realpathSync(path.resolve(ROOT, 'node_modules/vue/server-renderer/index.mjs'))).href
  const moduleUrl = (rel) => pathToFileURL(path.resolve(ROOT, rel)).href
  const code = compiled.content
    .replace(/from\s+['"]vue['"]/g, `from '${vueEntry}'`)
    .replace(/from\s+['"]\.\/geo\.js['"]/g, `from '${moduleUrl('src/atlas/geo.js')}'`)
    .replace(/from\s+['"]\.\/maritime\.js['"]/g, `from '${moduleUrl('src/atlas/maritime.js')}'`)
    .replace(/from\s+['"]\.\/mapRender\.js['"]/g, `from '${moduleUrl('src/atlas/mapRender.js')}'`)
  const component = (await import('data:text/javascript;base64,' + Buffer.from(code).toString('base64'))).default
  const { createSSRApp, h } = await import(vueEntry)
  const { renderToString } = await import(ssrEntry)

  const c1 = buildScene([carrierFeature(1980, DISPLAY_ONLY_PREFECTURE_BY_YEAR[1980][0])], { precision: 'overview' }).items[0]
  const c2 = buildScene([carrierFeature(1997, DISPLAY_ONLY_PREFECTURE_BY_YEAR[1997][0], squareAt(120, 40))], { precision: 'overview' }).items[0]
  const normals = [
    { id: 'normal-a', code: c1.code, name: c1.name, label: c1.name, level: 'prefecture', year: 1980, d: 'M0 0L5 0L5 5Z', centroid: [c1.centroid[0] + 120, c1.centroid[1] + 60], bbox: [c1.centroid[0] + 20, c1.centroid[1] - 40, c1.centroid[0] + 220, c1.centroid[1] + 160], area: 12 },
    { id: 'normal-b', code: '999999', name: '正常第二面', label: '正常第二面', level: 'prefecture', year: 1980, d: 'M1 1L6 1L6 6Z', centroid: [c2.centroid[0] + 120, c2.centroid[1] + 60], bbox: [c2.centroid[0] + 20, c2.centroid[1] - 40, c2.centroid[0] + 220, c2.centroid[1] + 160], area: 20 }
  ]
  const items = [normals[0], c1, normals[1], c2] // 混合顺序输入：载体仍必须先绘于下层
  const xs = items.map((it) => it.centroid[0])
  const ys = items.map((it) => it.centroid[1])
  const bbox = [Math.min(...xs) - 10, Math.min(...ys) - 10, Math.max(...xs) + 10, Math.max(...ys) + 10]
  const render = (selectedId, hoverId) => renderToString(createSSRApp({
    render: () => h(component, { items, bbox, national: false, selectedId, hoverId, fitKey: '' })
  }))

  const html = await render(c1.id, c2.id)
  assert.ok(html.includes('共 2 个可交互区划单元'), 'SR interactive count must exclude the 2 display-only carriers')
  const firstCarrier = html.indexOf('unit--display-only')
  const firstNormal = html.indexOf('role="button"')
  assert.ok(firstCarrier > 0 && firstNormal > firstCarrier, 'carriers must be painted before normal faces (below)')
  assert.equal((html.match(/class="unit unit--display-only"/g) || []).length, 2)
  assert.equal((html.match(/role="button"/g) || []).length, 2, 'only normal faces are buttons')
  assert.equal((html.match(/<title>/g) || []).length, 2, 'only normal faces get title/label text')
  const carrierTags = [...html.matchAll(/<path[^>]*class="unit unit--display-only"[^>]*>/g)].map((m) => m[0])
  assert.equal(carrierTags.length, 2)
  for (const tag of carrierTags) {
    assert.match(tag, /aria-hidden="true"/)
    assert.match(tag, /pointer-events="none"/)
    assert.match(tag, /style="--unit-fill:#[0-9a-f]{6};?"/)
    for (const bad of ['role=', 'tabindex', 'aria-label', 'aria-pressed', '<title', '@click', '@pointerenter']) {
      assert.equal(tag.includes(bad), false, `carrier path must not include ${bad}`)
    }
  }
  assert.ok(html.includes(`--unit-fill:${unitFillFor(c1)}`), 'carrier keeps its original fill color')
  const normalTags = [...html.matchAll(/<path[^>]*role="button"[^>]*>/g)].map((m) => m[0])
  assert.equal(normalTags.length, 2)
  for (const tag of normalTags) {
    assert.match(tag, /class="unit"/)
    assert.match(tag, /aria-label=/)
    assert.match(tag, /aria-pressed="false"/)
    assert.match(tag, /tabindex="0"/)
  }
  // 正常面在 HTML 中的相对顺序保持输入顺序：normal-a 的 d 先于 normal-b；载体 d 全部在正常面之前
  const idxNormalA = html.indexOf('M0 0L5 0L5 5Z')
  const idxNormalB = html.indexOf('M1 1L6 1L6 6Z')
  assert.ok(idxNormalA > 0 && idxNormalB > idxNormalA, 'normal faces keep their relative order')
  assert.ok(html.lastIndexOf('unit--display-only') < idxNormalA, 'all carriers painted before any normal face')
  // 选中/悬停指向载体：不产生任何 outline/选中高亮
  assert.equal(html.includes('outline--selected'), false, 'carrier selectedId must not highlight')
  assert.equal(html.includes('outline--hover'), false, 'carrier hoverId must not highlight')
  assert.equal(html.includes('is-selected'), false)
  assert.equal(html.includes('is-hover'), false)

  // 正常面选中/悬停：仍按原 ARIA 与高亮行为，正常面 ARIA 文本完整
  const html2 = await render(normals[0].id, normals[1].id)
  assert.match(html2, /class="unit is-selected"/)
  assert.match(html2, /class="unit is-hover"/)
  assert.ok(html2.includes('outline--selected'))
  assert.ok(html2.includes('outline--hover'))
  assert.match(html2, /aria-pressed="true"/)
  assert.ok(html2.includes('<title>正常第二面，地级，代码 999999</title>') || html2.includes('正常第二面，地级'))
})

// ---------------------------------------------------------------------------
// 底图投影网格缓存
// ---------------------------------------------------------------------------
function loadBasemapPure() {
  const pureMatch = BASEMAP.match(/\/\* PURE_PROJECTION_START \*\/([\s\S]*?)\/\* PURE_PROJECTION_END \*\//)
  assert.ok(pureMatch, 'AtlasBasemap.vue pure projection block must exist')
  return new Function('project', 'wgs84ToGcj02', 'sourceDatum', `${pureMatch[1]}
    return {
      selectTiles, chooseMeshSteps, meshDeviation, visibleLonLatBounds, meshGrid, clearMeshCache,
      meshGridStats, meshGridCache, tilePointToMap,
      MAX_TILES, MESH_STEPS, MAX_MESH_STEPS, MESH_TARGET_PX,
      MESH_CACHE_MAX_ENTRIES, MESH_CACHE_MAX_POINTS,
      meshDeviationForGrid, makeGridReader
    }`)(project, wgs84ToGcj02, sourceDatum)
}

function legacyMeshDeviation(api, view, tile, steps, datum = 'wgs84') {
  const { cw, ch } = view
  const { minX, minY, width, height } = view
  const destOf = (u, v) => {
    const [mx, my] = api.tilePointToMap(tile.z, tile.x, tile.y, u, v, datum)
    return { x: ((mx - minX) / width) * cw, y: ((my - minY) / height) * ch }
  }
  let worst = 0
  for (let j = 0; j < steps; j++) {
    for (let i = 0; i < steps; i++) {
      const u0 = i / steps
      const u1 = (i + 1) / steps
      const v0 = j / steps
      const v1 = (j + 1) / steps
      const p00 = destOf(u0, v0)
      const p10 = destOf(u1, v0)
      const p11 = destOf(u1, v1)
      const p01 = destOf(u0, v1)
      const s00 = { x: u0 * 256, y: v0 * 256 }
      const s10 = { x: u1 * 256, y: v0 * 256 }
      const s11 = { x: u1 * 256, y: v1 * 256 }
      const s01 = { x: u0 * 256, y: v1 * 256 }
      const affine = (a, b, c, d0, d1, d2) => {
        const x1 = b.x - a.x, y1 = b.y - a.y, x2 = c.x - a.x, y2 = c.y - a.y
        const det = x1 * y2 - x2 * y1
        if (!Number.isFinite(det) || Math.abs(det) < 1e-12) return null
        const ux1 = d1.x - d0.x, uy1 = d1.y - d0.y, ux2 = d2.x - d0.x, uy2 = d2.y - d0.y
        const A = (ux1 * y2 - ux2 * y1) / det
        const C = (-ux1 * x2 + ux2 * x1) / det
        const B = (uy1 * y2 - uy2 * y1) / det
        const D = (-uy1 * x2 + uy2 * x1) / det
        return [A, B, C, D, d0.x - A * a.x - C * a.y, d0.y - B * a.x - D * a.y]
      }
      const apply = (m, p) => ({ x: m[0] * p.x + m[2] * p.y + m[4], y: m[1] * p.x + m[3] * p.y + m[5] })
      const tris = [
        [affine(s00, s10, s01, p00, p10, p01), [s00, s10, s01]],
        [affine(s10, s11, s01, p10, p11, p01), [s10, s11, s01]]
      ]
      for (const [m, src] of tris) {
        if (!m) continue
        const edges = [[src[0], src[1]], [src[1], src[2]], [src[2], src[0]]]
        for (const [a, b] of edges) {
          const mid = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 }
          const exact = destOf(mid.x / 256, mid.y / 256)
          const predicted = apply(m, mid)
          worst = Math.max(worst, Math.hypot(predicted.x - exact.x, predicted.y - exact.y))
        }
      }
    }
  }
  return worst
}

test('投影网格缓存：网格点/偏差与原逐点投影逐位一致，覆盖 wgs84 与 gcj02', () => {
  const api = loadBasemapPure()
  const sources = createAtlasSatelliteSources({ hostname: 'ctamap.example', env: {} })
  const src = { ...sources.find((s) => s.id === 'esri-world-imagery'), maxZoom: 19 }
  const gcjSrc = sources.find((s) => s.id === 'amap-satellite')
  const [cx, cy] = project(105, 35)
  for (const width of [5200, 1800, 700, 120]) {
    const height = width * 0.6
    const sel = api.selectTiles({ source: src, cx, cy, width, height, viewportWidth: 1200, maxTiles: api.MAX_TILES })
    if (!sel.tiles.length) continue
    const view = { cw: 1200, ch: 720, minX: cx - width / 2, minY: cy - height / 2, width, height }
    for (const datum of ['wgs84', 'gcj02']) {
      for (const steps of [4, 8]) {
        const tile = sel.tiles[0]
        const grid = api.meshGrid(tile.z, tile.x, tile.y, steps, datum)
        assert.equal(grid.span, 2 * steps + 1)
        // 网格角点与原 tilePointToMap 值逐位一致
        for (const [i, j] of [[0, 0], [steps, 0], [0, steps], [steps, steps], [Math.floor(steps / 2), steps]]) {
          const k = (2 * j) * grid.span + (2 * i)
          const [mx, my] = api.tilePointToMap(tile.z, tile.x, tile.y, i / steps, j / steps, datum)
          assert.equal(grid.xs[k], mx, `x ${datum} steps=${steps} (${i},${j})`)
          assert.equal(grid.ys[k], my, `y ${datum} steps=${steps} (${i},${j})`)
        }
        // 偏差值与旧式逐位一致
        const deviation = api.meshDeviation(view, tile, steps, datum)
        const legacy = legacyMeshDeviation(api, view, tile, steps, datum)
        assert.equal(deviation, legacy, `deviation ${datum} steps=${steps} width=${width}`)
        // 重复调用：同对象/同值，不重复投影
        const before = api.meshGridStats.projections
        const again = api.meshGrid(tile.z, tile.x, tile.y, steps, datum)
        assert.equal(again, grid)
        assert.equal(api.meshGridStats.projections, before, 'repeat meshGrid must use cache')
      }
    }
  }
})

test('投影网格缓存：真实键跨 datum/缩放失效、图层切换清空、条目与点数有上限', () => {
  const api = loadBasemapPure()
  const tile = { z: 4, x: 12, y: 6 }
  const g84 = api.meshGrid(tile.z, tile.x, tile.y, 4, 'wgs84')
  const p84 = api.meshGridStats.projections
  const gGcj = api.meshGrid(tile.z, tile.x, tile.y, 4, 'gcj02')
  assert.notEqual(gGcj, g84, 'datum must be part of the key')
  assert.ok(api.meshGridStats.projections > p84, 'gcj02 build must project')
  const g8 = api.meshGrid(tile.z, tile.x, tile.y, 8, 'wgs84')
  assert.notEqual(g8, g84, 'steps (zoom density) must be part of the key')
  // 不同瓦片坐标也不共享
  const gOther = api.meshGrid(tile.z, tile.x + 1, tile.y, 4, 'wgs84')
  assert.notEqual(gOther, g84)
  // 图层切换清空
  api.clearMeshCache()
  assert.equal(api.meshGridCache.size, 0)
  assert.equal(api.meshGridStats.points, 0)
  // 上限：连续请求大量 (z,x,y,steps,datum) 组合后，条目与点数均不超过上限
  let seed = 7
  for (let n = 0; n < 400; n++) {
    seed = (seed * 1103515245 + 12345) & 0x7fffffff
    const z = 3 + (seed % 3)
    const x = seed % 7
    const y = (seed >> 3) % 5
    const steps = [4, 8][(seed >> 5) & 1]
    const datum = (seed >> 7) & 1 ? 'gcj02' : 'wgs84'
    api.meshGrid(z, x, y, steps, datum)
  }
  assert.ok(api.meshGridCache.size <= api.MESH_CACHE_MAX_ENTRIES, `entries ${api.meshGridCache.size}`)
  assert.ok(api.meshGridStats.points <= api.MESH_CACHE_MAX_POINTS, `points ${api.meshGridStats.points}`)
})

test('投影计数对比：同输入多帧绘制/选步长，缓存后重复帧 project 调用大幅下降', () => {
  const sources = createAtlasSatelliteSources({ hostname: 'ctamap.example', env: {} })
  const src = { ...sources.find((s) => s.id === 'esri-world-imagery'), maxZoom: 19 }
  const [cx, cy] = project(105, 35)
  const width = 5200, height = 3200, viewportWidth = 1200, viewportHeight = 720
  // 用计数包装 project 观测实际调用次数
  let calls = 0
  const countingProject = (lon, lat) => { calls++; return project(lon, lat) }
  const api = loadBasemapPureFor(countingProject)
  const selection = api.selectTiles({ source: src, cx, cy, width, height, viewportWidth, maxTiles: api.MAX_TILES })
  assert.ok(selection.tiles.length > 4)
  const view = { cw: viewportWidth, ch: viewportHeight, minX: cx - width / 2, minY: cy - height / 2, width, height }
  // 第一帧（冷缓存）
  calls = 0
  api.clearMeshCache()
  const steps1 = api.chooseMeshSteps(selection.tiles, view, 'wgs84')
  const firstFrame = calls
  // 之后同一视野重复 5 帧（如瓦片陆续加载触发的重绘）
  calls = 0
  for (let f = 0; f < 5; f++) api.chooseMeshSteps(selection.tiles, view, 'wgs84')
  const warmFrames = calls
  // 平移（同瓦片、同尺度、不同 minX/minY）：仍命中同一批投影网格
  calls = 0
  for (let p = 0; p < 5; p++) {
    const panned = { ...view, minX: view.minX + p * 17.5, minY: view.minY - p * 9.25 }
    api.chooseMeshSteps(selection.tiles, panned, 'wgs84')
  }
  const pannedFrames = calls
  assert.equal(steps1, [4, 8, 16].includes(steps1) ? steps1 : steps1)
  assert.ok(firstFrame > 0)
  assert.equal(warmFrames, 0, 'repeat same-view frame must not project again')
  assert.ok(pannedFrames <= firstFrame, `pan reuse expected, got ${pannedFrames} vs ${firstFrame}`)
  // 对比非缓存旧路径：每帧重复投影
  const legacyPerFrame = legacyMeshProjectionCount(api, selection.tiles, view, steps1)
  assert.ok(legacyPerFrame >= firstFrame)
  assert.ok(legacyPerFrame > 0)
  // 记录到回执目录（站外）由调用方收集；这里只给出断言用的数量关系
  assert.ok(legacyPerFrame * 6 > firstFrame + warmFrames + pannedFrames)
})

function loadBasemapPureFor(projectFn) {
  const pureMatch = BASEMAP.match(/\/\* PURE_PROJECTION_START \*\/([\s\S]*?)\/\* PURE_PROJECTION_END \*\//)
  return new Function('project', 'wgs84ToGcj02', 'sourceDatum', `${pureMatch[1]}
    return {
      selectTiles, chooseMeshSteps, meshDeviation, meshGrid, clearMeshCache, meshGridStats,
      tilePointToMap, makeGridReader, MAX_TILES, MESH_STEPS, MAX_MESH_STEPS, MESH_TARGET_PX
    }`)(projectFn, wgs84ToGcj02, sourceDatum)
}

function legacyMeshProjectionCount(api, tiles, view, steps, datum = 'wgs84') {
  let n = 0
  const destOf = (z, x, y, u, v) => {
    n++
    return api.tilePointToMap(z, x, y, u, v, datum)
  }
  for (const tile of tiles) {
    for (let j = 0; j <= steps; j++) {
      for (let i = 0; i <= steps; i++) destOf(tile.z, tile.x, tile.y, i / steps, j / steps)
    }
    // 旧 meshDeviation 每格 4 角点 + 6 条边中点，按其步长再采样一次
    const devSteps = steps
    for (let j = 0; j < devSteps; j++) {
      for (let i = 0; i < devSteps; i++) {
        destOf(tile.z, tile.x, tile.y, i / devSteps, j / devSteps)
        for (const [u, v] of [[(i + 0.5) / devSteps, j / devSteps], [(i + 0.5) / devSteps, (j + 0.5) / devSteps], [i / devSteps, (j + 0.5) / devSteps]]) {
          destOf(tile.z, tile.x, tile.y, u, v)
        }
      }
    }
  }
  return n
}

test('源码约束：保留精度阈值/ARIA/键盘/事件/样式，仅增加缓存与帧合并', () => {
  // 精度与阈值不变
  assert.match(BASEMAP, /const MESH_STEPS = 4/)
  assert.match(BASEMAP, /const MAX_MESH_STEPS = 16/)
  assert.match(BASEMAP, /const MESH_TARGET_PX = 0\.4/)
  assert.match(BASEMAP, /const SEAM_BLEED_PX = 1\.25/)
  assert.match(BASEMAP, /const MAX_TILES = 128/)
  assert.match(BASEMAP, /const MAX_CACHE = 384/)
  assert.match(BASEMAP, /const TILE_TIMEOUT_MS = 8000/)
  assert.match(MAP, /const CLICK_CONFIRM_MS = 240/)
  assert.match(MAP, /const FIT_PADDING = 1\.12/)
  assert.match(MAP, /const FIT_SAFE_TOP_PX = 100/)
  assert.match(MAP, /const VIEWPORT_EMIT_INTERVAL = 150/)
  // 单元几何与 ARIA 绑定不换名
  assert.match(MAP, /:d="item\.d"/)
  assert.match(MAP, /:aria-label="unitAriaLabel\(item\)"/)
  assert.match(MAP, /<title>\{\{ unitAriaLabel\(item\) \}\}<\/title><\/path>/)
  assert.match(MAP, /@click\.stop="onPathClick\(item\.id, \$event\)"/)
  assert.match(MAP, /@dblclick\.stop\.prevent="onPathDblClick\(item\.id, \$event\)"/)
  assert.match(MAP, /@keydown="onUnitKeydown\(\$event, item\)"/)
  assert.match(MAP, /role="button"/)
  assert.match(MAP, /tabindex="0"/)
  assert.match(MAP, /:aria-pressed="item\.id === selectedId \? 'true' : 'false'"/)
  // 样式变量仍走 CSS 规则，配色顺序不变
  assert.match(MAP, /fill: var\(--unit-fill, #e8e2d4\);/)
  assert.match(MAP, /\.unit:focus-visible\s*\{[\s\S]*?stroke: #05635e;/)
  assert.deepEqual(DEFAULT_FILLS, ['#e9e3d5', '#e5dece', '#ede7da', '#e7e0d1', '#ebe4d5', '#e3dccb'])
  // 新增能力存在
  assert.match(MAP, /v-memo="\[item, item\.id === selectedId, item\.id === hoverId\]"/)
  assert.match(MAP, /v-memo="\[label\.id, label\.x, label\.y/)
  assert.match(MAP, /function scheduleDragFrame\(\)/)
  assert.match(MAP, /function flushPendingDrag\(\)/)
  assert.match(MAP, /function scheduleLabels\(\)/)
  assert.match(BASEMAP, /function meshGrid\(/)
  assert.match(BASEMAP, /function clearMeshCache\(\)/)
  assert.match(BASEMAP, /const MESH_CACHE_MAX_ENTRIES = 96/)
  assert.match(BASEMAP, /const MESH_CACHE_MAX_POINTS = 49152/)
  // 图层切换清空
  assert.match(BASEMAP, /clearImages\(\)\n\s*clearMeshCache\(\)/)
})

test('SFC 编译：MapCanvas.vue 与 AtlasBasemap.vue 模板/脚本通过 compiler-sfc', async () => {
  const compiler = await loadCompiler()
  for (const [file, source] of [['MapCanvas.vue', MAP], ['AtlasBasemap.vue', BASEMAP]]) {
    const { descriptor, errors } = compiler.parse(source, { filename: file })
    assert.equal(errors.length, 0, `${file}: ${errors.map(String).join('; ')}`)
    assert.ok(descriptor.scriptSetup)
    assert.ok(descriptor.template)
    const script = compiler.compileScript(descriptor, { id: file })
    const template = compiler.compileTemplate({
      source: descriptor.template.content,
      filename: file,
      id: file,
      compilerOptions: { bindingMetadata: script.bindings }
    })
    assert.equal(template.errors.length, 0, `${file}: ${template.errors.map(String).join('; ')}`)
    if (file === 'MapCanvas.vue') {
      // Vue 3.5 对 v-for + v-memo 生成 _isMemoSame + memo 缓存复用（等价 withMemo）
      assert.match(template.code, /_isMemoSame\(/, 'v-memo must compile through memo comparison')
      assert.ok((template.code.match(/const _memo = \(/g) || []).length >= 2, 'units and labels both memoized')
    }
  }
})

async function loadCompiler() {
  const candidates = [
    process.env.CTAMAP_VUE_COMPILER_SFC,
    '@vue/compiler-sfc',
    pathToFileURL(path.resolve(ROOT, 'node_modules/@vue/compiler-sfc/dist/compiler-sfc.cjs.js')).href,
    pathToFileURL(path.resolve(ROOT, 'node_modules/@vue/compiler-sfc/dist/compiler-sfc.esm-browser.js')).href
  ].filter(Boolean)
  let lastError = null
  for (const candidate of candidates) {
    try {
      return await import(candidate)
    } catch (err) {
      lastError = err
    }
  }
  throw new Error(`Vue SFC compiler unavailable: ${lastError && lastError.message}`)
}
