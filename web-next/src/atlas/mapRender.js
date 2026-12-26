/*
 * 地图绘制纯函数与有界缓存（无 DOM、无网络、无浏览器依赖）。
 *
 * 只被 MapCanvas.vue / AtlasBasemap.vue 用于降低“同一输入下的重复计算”：
 * - 标签布局（layoutLabels）：把每个要素的投影/文本/小面判定与碰撞消解拆开，
 *   同一视野下重复调用（悬停、选中变化）只重跑轻量判定，绝不重复投影与取名；
 * - 有界 LRU 缓存（createLabelRecordCache）：按视野快照真实键 + items/nameOverrides 引用校验，
 *   条目数有上限，天然覆盖跨 datum/缩放/图层（图层切换时组件侧清空投影网格缓存）；
 * - 仅填色地级辅助载体分区（partitionMapItems）：复用共享 displayCarriers.isDisplayOnlyPrefecture
 *   按实际 (year, level, featureId) 识别，稳定排到正常面之前（下层），不改几何/顺序/对象；
 *
 * 本文件不改变任何阈值、投影、精度或可点范围：所有数值含义与 MapCanvas.vue 原实现一致，
 * qa/test_v4_map_render.mjs 对同一输入逐项比对旧实现的输出。
 */

import { isDisplayOnlyPrefecture } from './displayCarriers.js'

export const DEFAULT_FILLS = ['#e9e3d5', '#e5dece', '#ede7da', '#e7e0d1', '#ebe4d5', '#e3dccb']

// 与 MapCanvas.vue 的 fillFor 完全一致：按 code/id 的 31 进制散列分桶取色。
export function unitFillFor(item, fills = DEFAULT_FILLS) {
  const text = String(item?.code || item?.id || '')
  let hash = 0
  for (let i = 0; i < text.length; i++) hash = (hash * 31 + text.charCodeAt(i)) >>> 0
  return fills[hash % fills.length]
}

/*
 * 仅为填色的地级辅助载体识别：直接复用 displayCarriers.js 的共享函数与注册表，
 * 不另建 id 清单、不按 id 遍历年份推断。
 *
 * MapCanvas 的 scene item 经 geo.js 保留实际 year（feature.year），并以 id 承载原生
 * featureId、自带 level。这里用真实 (year, level, featureId) 调共享函数；无可选显式
 * year 时取 item.year；没有真实年份的旧无年 fixture 按非载体处理（保持旧合同、失败关闭）。
 */
export function isDisplayOnlyCarrierItem(item, year) {
  if (!item || typeof item !== 'object') return false
  const level = typeof item.level === 'string' ? item.level : ''
  if (level !== 'prefecture') return false
  const featureId = typeof item.id === 'string' && item.id
    ? item.id
    : (typeof item.featureId === 'string' ? item.featureId : '')
  if (!featureId) return false
  const resolvedYear = year !== undefined && year !== null && year !== ''
    ? year
    : item.year
  if (resolvedYear === undefined || resolvedYear === null || resolvedYear === '') return false
  return isDisplayOnlyPrefecture({ featureId, level, year: resolvedYear })
}

/*
 * 稳定分区：仅为填色的辅助载体在前（SVG 先绘，位于正常面下方，避免覆盖邻近正常区划），
 * 正常面保持原有相对顺序；不改写任何 item 对象、几何、字段或交互语义。
 */
export function partitionMapItems(items, year) {
  const list = Array.isArray(items) ? items : []
  const carriers = []
  const interactive = []
  for (let i = 0; i < list.length; i++) {
    const item = list[i]
    if (isDisplayOnlyCarrierItem(item, year)) carriers.push(item)
    else interactive.push(item)
  }
  return { carriers, interactive }
}

/*
 * 有界 LRU（按条目数上限）。get(key, ...identity, build) 支持额外身份参数：
 * items / nameOverrides 等若换成新引用，即使键相同也重建，避免跨集合复用旧记录。
 */
export function createLabelRecordCache(options = {}) {
  const maxEntries = Math.max(1, Math.trunc(Number(options.maxEntries) || 12))
  const entries = new Map()
  let hits = 0
  let misses = 0
  return {
    get(key, itemsRef, overridesRef, build) {
      const hit = entries.get(key)
      if (hit && hit.itemsRef === itemsRef && hit.overridesRef === overridesRef) {
        hits++
        entries.delete(key)
        entries.set(key, hit)
        return hit.value
      }
      misses++
      const value = build()
      entries.set(key, { itemsRef, overridesRef, value })
      while (entries.size > maxEntries) entries.delete(entries.keys().next().value)
      return value
    },
    clear() {
      entries.clear()
    },
    get size() {
      return entries.size
    },
    stats() {
      return { size: entries.size, maxEntries, hits, misses }
    }
  }
}

/*
 * 单元呈现缓存：把「填充色 + ARIA 文案 + style 对象」按要素集合引用缓存，
 * 悬停/选中变化时不再逐要素重复散列、取色与字符串拼接，也不再为每个 path 新建 style 对象。
 * items 引用变化时整体重建（同一集合内要素对象稳定，按对象索引）。
 */
export function createUnitMetaCache() {
  let cachedItems = null
  let meta = null
  return {
    get(items, describe) {
      if (items !== cachedItems || meta === null) {
        const next = new Map()
        for (const item of Array.isArray(items) ? items : []) {
          if (!item) continue
          next.set(item, describe(item))
        }
        cachedItems = items
        meta = next
      }
      return meta
    },
    clear() {
      cachedItems = null
      meta = null
    }
  }
}

/*
 * 标签布局（从 MapCanvas.vue 的 labels computed 原样抽出）。
 * 输入：items / 视野快照（viewMinX, viewMinY, viewW, viewH, width, height）/ baseFitW /
 *       selectedId / hoverId / nameOverrides / 可选记录缓存 / 可选计数对象。
 * 语义与原实现逐条一致：可见性阈值、60/30px 视口外裁剪、小面过滤、优先级排序、
 * 文本尺寸（11/12/13px、1.04、+6）、碰撞盒与横向优先消解、字号/描边随 unit 缩放。
 *
 * 返回 { labels, cached }；labels 元素字段与原实现相同。
 */
export function layoutLabels(input = {}) {
  const items = Array.isArray(input.items) ? input.items : []
  const W = Number(input.width) || 0
  const H = Number(input.height) || 0
  const minX = Number(input.viewMinX)
  const minY = Number(input.viewMinY)
  const w = Number(input.viewW)
  const h = Number(input.viewH)
  const baseFitW = Number(input.baseFitW)
  const selectedId = input.selectedId == null ? '' : input.selectedId
  const hoverId = input.hoverId == null ? '' : input.hoverId
  const nameOverrides = input.nameOverrides || null
  const stats = input.stats || null
  if (!W || !H || !(w > 0) || !(h > 0) || !Number.isFinite(minX) || !Number.isFinite(minY)) {
    return { labels: [], cached: false }
  }

  const zoom = baseFitW / w
  const unit = w / W
  const key = `${minX}|${minY}|${w}|${h}|${W}|${H}|${baseFitW}`
  const build = () => buildLabelRecords(items, zoom, stats)
  const cache = input.cache || null
  let cached = false
  let records
  if (cache && typeof cache.get === 'function') {
    records = cache.get(key, items, nameOverrides, build)
    cached = true
  } else {
    records = build()
  }

  const candidates = []
  for (const record of records) {
    if (stats) stats.itemScans++
    const item = record.item
    const selected = record.id === selectedId
    const hovered = record.id === hoverId
    if (!selected && !hovered && !record.visBase) continue
    // 投影与文本只在真正要参与放置时计算一次，同一视野内悬停/选中切换直接复用。
    if (record.sx === null) {
      record.sx = ((record.centroid[0] - minX) / w) * W
      record.sy = ((record.centroid[1] - minY) / h) * H
      if (stats) stats.projectionComputes++
    }
    if (record.sx < -60 || record.sx > W + 60 || record.sy < -30 || record.sy > H + 30) continue
    if (!selected && !hovered) {
      if (record.small === null) {
        const sw = ((item.bbox[2] - item.bbox[0]) / w) * W
        const sh = ((item.bbox[3] - item.bbox[1]) / h) * H
        record.small = item.level !== 'province' && sw < 30 && sh < 16
      }
      if (record.small) continue
    }
    if (record.text === null) {
      let text = item.label || item.name
      if (nameOverrides && nameOverrides[item.id]) text = String(nameOverrides[item.id])
      record.text = String(text || '').trim()
      if (stats) stats.textBuilds++
    }
    if (!record.text) continue
    candidates.push({
      record,
      text: record.text,
      selected,
      hovered,
      sx: record.sx,
      sy: record.sy,
      priority: selected ? 3 : hovered ? 2 : 1,
      area: record.area
    })
  }

  candidates.sort((a, b) => (b.priority - a.priority) || (b.area - a.area))
  if (stats) stats.candidates += candidates.length
  const placed = []
  const labels = []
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
        if (stats) stats.overlapTests++
        if (!(box[2] < other[0] || box[0] > other[2] || box[3] < other[1] || box[1] > other[3])) {
          overlaps = true
          break
        }
      }
      if (overlaps) continue
    }
    placed.push(box)
    if (stats) stats.placements++
    labels.push({
      id: candidate.record.id,
      x: candidate.record.centroid[0],
      y: candidate.record.centroid[1],
      text: candidate.text,
      fontSize: fontPx * unit,
      halo: 2.6 * unit,
      selected: candidate.selected,
      hovered: candidate.hovered
    })
  }
  return { labels, cached }
}

// 记录不含 selectedId/hoverId：同一视野下悬停或选中变化不重建任何投影与文本。
function buildLabelRecords(items, zoom, stats) {
  if (stats) stats.recordScans += items.length
  const records = []
  for (const item of items) {
    if (!item || !item.centroid) continue
    const level = item.level
    let visBase
    if (level === 'province') visBase = zoom >= 0.82 || items.length <= 40
    else if (level === 'prefecture') visBase = zoom >= 1.45 || (items.length <= 22 && zoom >= 0.95)
    else visBase = zoom >= 2.4 || (items.length <= 30 && zoom >= 0.98)
    records.push({
      item,
      id: item.id,
      centroid: item.centroid,
      area: item.area,
      visBase,
      sx: null,
      small: null,
      text: null
    })
  }
  return records
}
