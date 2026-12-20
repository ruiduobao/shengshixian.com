/*
 * Atlas 双击下钻与同年真实父属筛选辅助（纯函数，无网络/DOM 副作用）。
 *
 * 设计边界：
 * - 省 -> 地级：只使用同年地级要素的 provinceCode 真实字段筛选；字段不可用时回退到
 *   同年省级面与该要素代表点的空间包含关系，绝不只凭名称。
 * - 地级 -> 县级：公开要素没有地级父码字段，只用同年真实面几何包含关系判断
 *   县级面代表点是否落在所选地级面内；缺少几何时 fail closed，不做代码前缀/
 *   名称猜测或跨年推断。载体地级空下级不猜测。本候选不接入 relations 数据。
 * - 所有筛选都校验 feature.year 与当前选择年份一致；跨年旧父属不得复用。
 */

export const DRILL_PARENT_LEVELS = Object.freeze(['province', 'prefecture'])

export function nextDrillLevel(level) {
  if (level === 'province') return 'prefecture'
  if (level === 'prefecture') return 'county'
  return ''
}

export function drillLevelLabel(level) {
  return level === 'province' ? '省级' : level === 'prefecture' ? '地级' : level === 'county' ? '县级' : ''
}

export function normalizeDrillLevel(value) {
  const text = String(value == null ? '' : value).trim().toLowerCase()
  return DRILL_PARENT_LEVELS.includes(text) ? text : ''
}

function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function featureProperties(feature) {
  return feature && isObject(feature.properties) ? feature.properties : (isObject(feature) ? feature : {})
}

function featureLevel(feature) {
  return String(featureLevelRaw(feature) || '').trim()
}

function featureLevelRaw(feature) {
  if (!feature || typeof feature !== 'object') return ''
  const props = featureProperties(feature)
  return feature.level ?? props.level ?? ''
}

function featureYear(feature) {
  if (!feature || typeof feature !== 'object') return null
  const props = featureProperties(feature)
  const raw = feature.year ?? props.year
  if (raw === null || raw === undefined || String(raw).trim() === '') return null
  const n = Number(raw)
  return Number.isInteger(n) ? n : null
}

function featureCode(feature) {
  if (!feature || typeof feature !== 'object') return ''
  const props = featureProperties(feature)
  return String(feature.code ?? props.code ?? '').trim()
}

function featureProvinceCode(feature) {
  if (!feature || typeof feature !== 'object') return ''
  const props = featureProperties(feature)
  return String(feature.provinceCode ?? props.provinceCode ?? '').trim()
}

function sameYear(feature, year) {
  if (year === null || year === undefined || String(year).trim() === '') return true
  const fy = featureYear(feature)
  if (fy === null) return false
  return fy === Number(year)
}

function polygonsOf(geometry) {
  if (!geometry || typeof geometry !== 'object') return []
  if (geometry.type === 'Polygon') {
    return Array.isArray(geometry.coordinates) && geometry.coordinates.length ? [geometry.coordinates] : []
  }
  if (geometry.type === 'MultiPolygon') {
    return Array.isArray(geometry.coordinates)
      ? geometry.coordinates.filter((polygon) => Array.isArray(polygon) && polygon.length)
      : []
  }
  if (geometry.type === 'GeometryCollection' && Array.isArray(geometry.geometries)) {
    const out = []
    for (const child of geometry.geometries) out.push(...polygonsOf(child))
    return out
  }
  return []
}

function pointOnSegment(px, py, ax, ay, bx, by) {
  const cross = (px - ax) * (by - ay) - (py - ay) * (bx - ax)
  if (Math.abs(cross) > 1e-10) return false
  const minX = Math.min(ax, bx) - 1e-10
  const maxX = Math.max(ax, bx) + 1e-10
  const minY = Math.min(ay, by) - 1e-10
  const maxY = Math.max(ay, by) + 1e-10
  return px >= minX && px <= maxX && py >= minY && py <= maxY
}

function ringContains(ring, x, y) {
  if (!Array.isArray(ring) || ring.length < 3) return false
  let inside = false
  let valid = 0
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const a = ring[j]
    const b = ring[i]
    if (!Array.isArray(a) || !Array.isArray(b) || a.length < 2 || b.length < 2) continue
    const ax = Number(a[0])
    const ay = Number(a[1])
    const bx = Number(b[0])
    const by = Number(b[1])
    if (![ax, ay, bx, by].every(Number.isFinite)) continue
    valid += 1
    if (pointOnSegment(x, y, ax, ay, bx, by)) return true
    if ((ay > y) !== (by > y)) {
      const xAtY = ((bx - ax) * (y - ay)) / (by - ay) + ax
      if (x < xAtY) inside = !inside
    }
  }
  return valid >= 3 && inside
}

function polygonContains(polygon, x, y) {
  if (!Array.isArray(polygon) || !polygon.length) return false
  if (!ringContains(polygon[0], x, y)) return false
  for (let i = 1; i < polygon.length; i += 1) {
    if (ringContains(polygon[i], x, y)) return false
  }
  return true
}

export function pointInPolygons(polygons, point) {
  if (!Array.isArray(polygons) || !Array.isArray(point)) return false
  const x = Number(point[0])
  const y = Number(point[1])
  if (!Number.isFinite(x) || !Number.isFinite(y)) return false
  for (const polygon of polygons) {
    if (polygonContains(polygon, x, y)) return true
  }
  return false
}

function ringBBox(ring) {
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity
  if (!Array.isArray(ring)) return null
  for (const pos of ring) {
    if (!Array.isArray(pos) || pos.length < 2) continue
    const x = Number(pos[0])
    const y = Number(pos[1])
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue
    if (x < minX) minX = x
    if (x > maxX) maxX = x
    if (y < minY) minY = y
    if (y > maxY) maxY = y
  }
  if (![minX, minY, maxX, maxY].every(Number.isFinite)) return null
  return [minX, minY, maxX, maxY]
}

function ringCentroid(ring) {
  if (!Array.isArray(ring) || ring.length < 3) return null
  let crossSum = 0
  let cx = 0
  let cy = 0
  let sx = 0
  let sy = 0
  let count = 0
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const a = ring[j]
    const b = ring[i]
    if (!Array.isArray(a) || !Array.isArray(b) || a.length < 2 || b.length < 2) continue
    const x0 = Number(a[0])
    const y0 = Number(a[1])
    const x1 = Number(b[0])
    const y1 = Number(b[1])
    if (![x0, y0, x1, y1].every(Number.isFinite)) continue
    const cross = x0 * y1 - x1 * y0
    crossSum += cross
    cx += (x0 + x1) * cross
    cy += (y0 + y1) * cross
    sx += x1
    sy += y1
    count += 1
  }
  if (!count) return null
  if (Math.abs(crossSum) < 1e-12) return [sx / count, sy / count]
  const point = [cx / (3 * crossSum), cy / (3 * crossSum)]
  return point.every(Number.isFinite) ? point : null
}

function scanlineInteriorPoint(polygon) {
  const outer = polygon && polygon[0]
  const bbox = ringBBox(outer)
  if (!bbox) return null
  const [minX, minY, maxX, maxY] = bbox
  const ys = [0.5, 0.35, 0.65, 0.2, 0.8, 0.45, 0.55, 0.1, 0.9]
    .map((f) => minY + (maxY - minY) * f)
  for (const y of ys) {
    const xs = []
    for (const ring of polygon) {
      if (!Array.isArray(ring)) continue
      for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
        const a = ring[j]
        const b = ring[i]
        if (!Array.isArray(a) || !Array.isArray(b) || a.length < 2 || b.length < 2) continue
        const ax = Number(a[0])
        const ay = Number(a[1])
        const bx = Number(b[0])
        const by = Number(b[1])
        if (![ax, ay, bx, by].every(Number.isFinite)) continue
        if ((ay > y) === (by > y)) continue
        xs.push(((bx - ax) * (y - ay)) / (by - ay) + ax)
      }
    }
    xs.sort((a, b) => a - b)
    for (let i = 0; i + 1 < xs.length; i += 2) {
      const x = (xs[i] + xs[i + 1]) / 2
      if (x >= minX && x <= maxX && polygonContains(polygon, x, y)) return [x, y]
    }
  }
  return null
}

const centroidCache = new WeakMap()

function polygonArea(bbox) {
  return bbox ? Math.max(0, bbox[2] - bbox[0]) * Math.max(0, bbox[3] - bbox[1]) : 0
}

/**
 * 要素代表点（经纬度）：取面积最大面的内部点，避免质心落在凹面外或用名称猜测。
 * @param {object} feature
 * @returns {[number, number] | null}
 */
export function representativePoint(feature) {
  if (!feature || typeof feature !== 'object') return null
  const cached = centroidCache.get(feature)
  if (cached !== undefined) return cached
  const polygons = polygonsOf(feature.geometry)
  let best = null
  let bestArea = -1
  for (const polygon of polygons) {
    const bbox = ringBBox(polygon && polygon[0])
    const area = polygonArea(bbox)
    if (area > bestArea) {
      bestArea = area
      best = polygon
    }
  }
  let point = null
  if (best) {
    const outer = best[0]
    const bbox = ringBBox(outer)
    const centroid = ringCentroid(outer)
    if (centroid && polygonContains(best, centroid[0], centroid[1])) point = centroid
    if (!point && bbox) {
      const center = [(bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2]
      if (polygonContains(best, center[0], center[1])) point = center
    }
    if (!point) point = scanlineInteriorPoint(best)
  }
  centroidCache.set(feature, point)
  return point
}

function validSixCode(code) {
  return /^\d{6}$/.test(String(code || '').trim())
}

function sameYearFeatures(a, b, year) {
  if (year !== null && year !== undefined && String(year).trim() !== '') {
    if (!sameYear(a, year) || !sameYear(b, year)) return false
  }
  const ay = featureYear(a)
  const by = featureYear(b)
  if (ay !== null && by !== null && ay !== by) return false
  return true
}

/**
 * 判断县级要素是否属于所选地级要素（同年真实父属）。
 * 优先：同年 + 省码一致 + 县级面代表点落入地级面；几何缺失才使用代码前缀兜底。
 */
export function countyBelongsToPrefecture(county, prefecture, year = null) {
  if (!county || !prefecture) return false
  if (featureLevel(county) && featureLevel(county) !== 'county') return false
  if (featureLevel(prefecture) && featureLevel(prefecture) !== 'prefecture') return false
  if (!sameYearFeatures(county, prefecture, year)) return false
  const cp = featureProvinceCode(county)
  const pp = featureProvinceCode(prefecture)
  if (cp && pp && validSixCode(cp) && validSixCode(pp) && cp !== pp) return false
  const prefPolygons = polygonsOf(prefecture.geometry)
  const point = representativePoint(county)
  if (prefPolygons.length && point) {
    return pointInPolygons(prefPolygons, point)
  }
  // 不使用代码前缀或名称猜测父属；缺少几何且无公开父属关系时返回 false（fail closed）。
  return false
}

/**
 * 判断地级要素是否属于所选省级要素（同年真实父属）。
 * 优先使用真实 provinceCode 字段；字段缺失时才用同年面包含关系；不按名称。
 */
export function prefectureBelongsToProvince(prefecture, province, year = null) {
  if (!prefecture) return false
  if (featureLevel(prefecture) && featureLevel(prefecture) !== 'prefecture') return false
  if (province && featureLevel(province) && featureLevel(province) !== 'province') return false
  if (province && !sameYearFeatures(prefecture, province, year)) return false
  if (year !== null && year !== undefined && String(year).trim() !== '' && !sameYear(prefecture, year)) return false
  const parentCode = province ? featureCode(province) : ''
  const prefProvinceCode = featureProvinceCode(prefecture)
  if (validSixCode(parentCode) && validSixCode(prefProvinceCode)) {
    return prefProvinceCode === parentCode
  }
  if (province) {
    const polys = polygonsOf(province.geometry)
    const point = representativePoint(prefecture)
    if (polys.length && point) return pointInPolygons(polys, point)
  }
  return false
}

/**
 * 按当前范围与下钻父属过滤要素。不修改输入数组。
 * @param {Array} features
 * @param {{ level?: string, year?: number|string|null, drillParent?: object|null, parentFeature?: object|null }} options
 */
export function filterFeaturesForDrill(features, { level = '', year = null, drillParent = null, parentFeature = null } = {}) {
  const list = Array.isArray(features) ? features : []
  if (!drillParent || !drillParent.level) return list
  const parentLevel = normalizeDrillLevel(drillParent.level)
  if (!parentLevel) return list
  const expectedLevel = nextDrillLevel(parentLevel)
  if (!expectedLevel || String(level || '') !== expectedLevel) return list
  const targetYear = year !== null && year !== undefined && String(year).trim() !== ''
    ? Number(year)
    : (drillParent.year != null ? Number(drillParent.year) : null)
  if (drillParent.year != null && targetYear != null && Number(drillParent.year) !== targetYear) return []
  if (targetYear != null && !Number.isInteger(targetYear)) return []
  if (parentLevel === 'province') {
    // 地级 -> 省级使用公开 provinceCode 真实字段（不是地级 identity.parentCode 自身码），
    // 不使用代码前缀或名称猜测；字段缺失时才用同年省级面几何包含关系。
    const parentCode = String(drillParent.code || '').trim()
    const parent = {
      level: 'province',
      code: parentCode,
      provinceCode: parentCode,
      year: targetYear,
      geometry: parentFeature && parentFeature.geometry ? parentFeature.geometry : null
    }
    return list.filter((feature) => {
      if (!feature) return false
      if (featureLevel(feature) !== 'prefecture') return false
      if (!sameYear(feature, targetYear)) return false
      const code = featureProvinceCode(feature)
      if (validSixCode(parentCode) && validSixCode(code)) return code === parentCode
      return prefectureBelongsToProvince(feature, parent, targetYear)
    })
  }
  if (parentLevel === 'prefecture') {
    if (!parentFeature) return []
    if (featureLevel(parentFeature) !== 'prefecture') return []
    if (targetYear != null && !sameYear(parentFeature, targetYear)) return []
    // 不接入 relations：载体的空下级明确不猜；普通地级使用同年面几何包含关系，
    // 仍禁止代码前缀/名称/跨年/虚构父行。
    if (isSpecialFace(parentFeature, 'prefecture')) return []
    return list.filter((feature) => (
      feature && featureLevel(feature) === 'county' && countyBelongsToPrefecture(feature, parentFeature, targetYear)
    ))
  }
  return list
}

export function drillReturnTarget(drillParent, { provinceName = '' } = {}) {
  if (!drillParent || !drillParent.level) return null
  const parentLevel = normalizeDrillLevel(drillParent.level)
  if (parentLevel === 'province') {
    return {
      level: 'province',
      province: 'all',
      label: '返回省级',
      title: '返回全国省级地图'
    }
  }
  if (parentLevel === 'prefecture') {
    const code = validSixCode(drillParent.provinceCode) ? String(drillParent.provinceCode) : 'all'
    return {
      level: 'prefecture',
      province: code,
      label: '返回地级',
      title: code === 'all' ? '返回地级地图' : `返回${provinceName || code}地级地图`
    }
  }
  return null
}

// ---- 当前范围实际单位数与公开类别（特殊面单列） -------------------------
// 分类口径与 27 的 unit-category-summary 对齐：优先使用真实 kind 字段；
// 特殊面（载体/占位/管理区等）单列且不计入法定单位总数；未知 kind 归入未分类。
const CARRIER_NAMES = new Set([
  '市辖区', '县', '省直辖县级行政区划', '自治区直辖县级行政区划', '不统计'
])
const SPECIAL_KINDS = {
  province: new Set(['覆盖载体', 'R2载体', '不统计', '制图占位', '非行政聚合', '未回归过渡地区', '管理区（非建制）']),
  prefecture: new Set(['覆盖载体', 'R2载体', '不统计', '制图占位', '非行政聚合', '未回归过渡地区', '管理区（非建制）', '省直辖县级行政区划', '市辖区', '县']),
  county: new Set(['覆盖载体', 'R2载体', '不统计', '制图占位', '非行政聚合', '未回归过渡地区', '管理区（非建制）', '地级市(直管)'])
}
export function isSpecialFace(feature, level = '') {
  if (!feature) return false
  const code = featureCode(feature)
  const name = String(featureProperties(feature).name ?? feature.name ?? '').trim()
  const kind = String(featureProperties(feature).kind ?? feature.kind ?? '').trim()
  const lv = featureLevel(feature) || String(level || '')
  if (!validSixCode(code) || code === '000000') return true
  if (SPECIAL_KINDS[lv] && SPECIAL_KINDS[lv].has(kind)) return true
  if (kind === '不统计' || name === '不统计') return true
  if (lv === 'prefecture' && CARRIER_NAMES.has(name)) return true
  // 省级以下出现 0000 汇总面、县级出现 00 结尾汇总面，属于载体/特殊面单列。
  if (lv !== 'province' && code.endsWith('0000')) return true
  if (lv === 'county' && code.endsWith('00')) return true
  return false
}
