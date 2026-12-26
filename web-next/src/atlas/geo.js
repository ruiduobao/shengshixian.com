/*
 * Atlas 专用地理计算工具（无外部地图库）：
 * - 中国 Albers 等积圆锥投影（球面近似，单位 km）
 * - 将 GeoJSON 多边形转为 SVG path（带 Douglas–Peucker 简化，控制 DOM/内存）
 * - 计算要素投影包围盒、面积与标签锚点
 */

import { toRaw } from 'vue'

const DEG = Math.PI / 180
const EARTH_RADIUS = 6371.0088
const LON0 = 105 * DEG
const LAT0 = 35 * DEG
const LAT1 = 25 * DEG
const LAT2 = 47 * DEG

const N = (Math.sin(LAT1) + Math.sin(LAT2)) / 2
const C = Math.cos(LAT1) ** 2 + 2 * N * Math.sin(LAT1)
const RHO0 = Math.sqrt(Math.max(0, C - 2 * N * Math.sin(LAT0))) / N

/** 经纬度 -> 投影坐标 [x km, y km] */
export function project(lon, lat) {
  const lo = Number(lon)
  const la = Number(lat)
  if (!Number.isFinite(lo) || !Number.isFinite(la)) return [NaN, NaN]
  const phi = Math.max(-Math.PI / 2 + 0.001, Math.min(Math.PI / 2 - 0.001, la * DEG))
  const rho = Math.sqrt(Math.max(0, C - 2 * N * Math.sin(phi))) / N
  const theta = N * (lo * DEG - LON0)
  // SVG 坐标系 y 轴向下：取负值使北向上、东向右
  return [rho * Math.sin(theta) * EARTH_RADIUS, (rho * Math.cos(theta) - RHO0) * EARTH_RADIUS]
}

function polygonList(geometry) {
  if (!geometry || typeof geometry !== 'object') return []
  // 场景按几何引用更新；避免逐坐标触发 Vue 深层代理，保留原始几何精度。
  geometry = toRaw(geometry)
  if (geometry.type === 'Polygon') return Array.isArray(geometry.coordinates) ? [geometry.coordinates] : []
  if (geometry.type === 'MultiPolygon') {
    return Array.isArray(geometry.coordinates) ? geometry.coordinates : []
  }
  if (geometry.type === 'GeometryCollection' && Array.isArray(geometry.geometries)) {
    const out = []
    for (const child of geometry.geometries) out.push(...polygonList(child))
    return out
  }
  return []
}

/**
 * 判断要素是否带有可用几何（Polygon / MultiPolygon / GeometryCollection）。
 * 用于区分「请求成功但无几何」与「请求失败」，避免把空几何误报成原图。
 */
export function hasRenderableGeometry(feature) {
  if (!feature || typeof feature !== 'object') return false
  return polygonList(feature.geometry).some((polygon) =>
    Array.isArray(polygon) && polygon.some((ring) => Array.isArray(ring) && ring.length >= 3)
  )
}

/** 统计集合中带可用几何的要素数量。 */
export function countRenderableGeometry(features) {
  if (!Array.isArray(features)) return 0
  let count = 0
  for (const feature of features) if (hasRenderableGeometry(feature)) count++
  return count
}

// 几何引用级缓存仅用于原精度场景（现有 Atlas 正常入口按几何引用替换，不原地改坐标）：
// - 非 native（概览/legacy/编辑）与显式 cache:false 完全走原计算路径，不读写缓存；
// - 每个几何只保留最近一个精度变体，避免集合变化导致 overview tolerance 反复变化时无界积累。
// 源坐标保持不变，只缓存统计与按当前精度参数生成的 path/锚点/包围盒。
// 若调用方原地改写同一 geometry 引用，可用 `geometryVersion`（如 rootVersion）
// 让缓存键失效，绝不按旧引用返回旧几何。
const geometryCache = new WeakMap()

function rawGeometryOf(geometry) {
  if (!geometry || typeof geometry !== 'object') return null
  const raw = toRaw(geometry)
  return raw && typeof raw === 'object' ? raw : null
}

function geometryEntry(rawGeometry, geometryVersion = '') {
  let entry = geometryCache.get(rawGeometry)
  if (!entry) {
    entry = { stats: null, statsKey: '', resultKey: '', result: null }
    geometryCache.set(rawGeometry, entry)
  }
  entry.geometryVersion = geometryVersion == null ? '' : String(geometryVersion)
  return entry
}

function computeRawStats(polygons) {
  let minLon = Infinity
  let minLat = Infinity
  let maxLon = -Infinity
  let maxLat = -Infinity
  let pointCount = 0
  for (const polygon of polygons) {
    if (!Array.isArray(polygon)) continue
    for (const ring of polygon) {
      if (!Array.isArray(ring)) continue
      for (const pos of ring) {
        if (!Array.isArray(pos) || pos.length < 2) continue
        const lon = pos[0]
        const lat = pos[1]
        if (typeof lon !== 'number' || typeof lat !== 'number') continue
        if (!Number.isFinite(lon) || !Number.isFinite(lat)) continue
        if (lon < -180 || lon > 180 || lat < -90 || lat > 90) continue
        if (lon < minLon) minLon = lon
        if (lon > maxLon) maxLon = lon
        if (lat < minLat) minLat = lat
        if (lat > maxLat) maxLat = lat
        pointCount++
      }
    }
  }
  return { minLon, minLat, maxLon, maxLat, pointCount }
}

function geometryStats(rawGeometry, geometryVersion = '') {
  const entry = geometryEntry(rawGeometry, geometryVersion)
  if (entry.stats && entry.statsKey === entry.geometryVersion) return entry.stats
  entry.stats = computeRawStats(polygonList(rawGeometry))
  entry.statsKey = entry.geometryVersion
  return entry.stats
}

function scanBounds(features, useGeometryCache, geometryVersion = '') {
  let minLon = Infinity
  let minLat = Infinity
  let maxLon = -Infinity
  let maxLat = -Infinity
  let pointCount = 0
  for (const feature of features) {
    if (!feature || !feature.geometry) continue
    let stats
    if (useGeometryCache) {
      const rawGeometry = rawGeometryOf(feature.geometry)
      if (!rawGeometry) continue
      stats = geometryStats(rawGeometry, geometryVersion)
    } else {
      stats = computeRawStats(polygonList(feature.geometry))
    }
    if (!stats.pointCount) continue
    pointCount += stats.pointCount
    if (stats.minLon < minLon) minLon = stats.minLon
    if (stats.maxLon > maxLon) maxLon = stats.maxLon
    if (stats.minLat < minLat) minLat = stats.minLat
    if (stats.maxLat > maxLat) maxLat = stats.maxLat
  }
  return { minLon, minLat, maxLon, maxLat, pointCount }
}

function projectedBounds(bounds) {
  const lons = [bounds.minLon, (bounds.minLon + bounds.maxLon) / 2, bounds.maxLon]
  const lats = [bounds.minLat, (bounds.minLat + bounds.maxLat) / 2, bounds.maxLat]
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity
  for (const lon of lons) {
    for (const lat of lats) {
      const [x, y] = project(lon, lat)
      if (!Number.isFinite(x) || !Number.isFinite(y)) continue
      if (x < minX) minX = x
      if (x > maxX) maxX = x
      if (y < minY) minY = y
      if (y > maxY) maxY = y
    }
  }
  return { minX, minY, maxX, maxY }
}

function projectRing(coords) {
  const points = []
  if (!Array.isArray(coords)) return points
  for (const pos of coords) {
    if (!Array.isArray(pos) || pos.length < 2) continue
    const lon = pos[0]
    const lat = pos[1]
    if (typeof lon !== 'number' || typeof lat !== 'number') continue
    if (!Number.isFinite(lon) || !Number.isFinite(lat)) continue
    if (lon < -180 || lon > 180 || lat < -90 || lat > 90) continue
    const [x, y] = project(lon, lat)
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue
    const last = points[points.length - 1]
    if (last && Math.abs(last[0] - x) < 1e-9 && Math.abs(last[1] - y) < 1e-9) continue
    points.push([x, y])
  }
  if (points.length > 1) {
    const first = points[0]
    const last = points[points.length - 1]
    if (Math.abs(first[0] - last[0]) < 1e-9 && Math.abs(first[1] - last[1]) < 1e-9) points.pop()
  }
  return points
}

/** Douglas–Peucker（迭代实现，避免递归栈溢出） */
function simplifyRing(points, tolerance) {
  const n = points.length
  if (n <= 4 || tolerance <= 0) return points
  const keep = new Uint8Array(n)
  keep[0] = 1
  keep[n - 1] = 1
  const toleranceSq = tolerance * tolerance
  const stack = [[0, n - 1]]
  while (stack.length) {
    const [start, end] = stack.pop()
    if (end - start < 2) continue
    const ax = points[start][0]
    const ay = points[start][1]
    const bx = points[end][0]
    const by = points[end][1]
    const dx = bx - ax
    const dy = by - ay
    const lenSq = dx * dx + dy * dy
    let maxDistSq = -1
    let index = -1
    for (let i = start + 1; i < end; i++) {
      const px = points[i][0]
      const py = points[i][1]
      let distSq
      if (lenSq === 0) {
        distSq = (px - ax) ** 2 + (py - ay) ** 2
      } else {
        const t = ((px - ax) * dx + (py - ay) * dy) / lenSq
        const cx = ax + t * dx
        const cy = ay + t * dy
        distSq = (px - cx) ** 2 + (py - cy) ** 2
      }
      if (distSq > maxDistSq) {
        maxDistSq = distSq
        index = i
      }
    }
    if (index > 0 && maxDistSq > toleranceSq) {
      keep[index] = 1
      stack.push([start, index], [index, end])
    }
  }
  const result = []
  for (let i = 0; i < n; i++) {
    if (keep[i]) result.push(points[i])
  }
  return result
}

function signedArea(points) {
  let sum = 0
  for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
    sum += points[j][0] * points[i][1] - points[i][0] * points[j][1]
  }
  return sum / 2
}

function centroidOf(points) {
  let crossSum = 0
  let cx = 0
  let cy = 0
  let sx = 0
  let sy = 0
  for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
    const x0 = points[j][0]
    const y0 = points[j][1]
    const x1 = points[i][0]
    const y1 = points[i][1]
    const cross = x0 * y1 - x1 * y0
    crossSum += cross
    cx += (x0 + x1) * cross
    cy += (y0 + y1) * cross
    sx += x1
    sy += y1
  }
  if (Math.abs(crossSum) < 1e-9) {
    return [sx / points.length, sy / points.length]
  }
  return [cx / (3 * crossSum), cy / (3 * crossSum)]
}

function fmt(value, digits = 3) {
  const factor = 10 ** digits
  const rounded = Math.round(value * factor) / factor
  return Object.is(rounded, -0) ? '0' : String(rounded)
}

function ringToPath(coords, tolerance, digits = 3) {
  const points = projectRing(coords)
  if (points.length < 3) return null
  let simplified = tolerance > 0 ? simplifyRing(points, tolerance) : points
  if (simplified.length < 3 && tolerance > 0) simplified = simplifyRing(points, tolerance * 0.12)
  if (simplified.length < 3) return null
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity
  let d = `M${fmt(simplified[0][0], digits)} ${fmt(simplified[0][1], digits)}`
  for (let i = 1; i < simplified.length; i++) {
    const x = simplified[i][0]
    const y = simplified[i][1]
    d += `L${fmt(x, digits)} ${fmt(y, digits)}`
  }
  for (const [x, y] of simplified) {
    if (x < minX) minX = x
    if (x > maxX) maxX = x
    if (y < minY) minY = y
    if (y > maxY) maxY = y
  }
  return {
    d: `${d}Z`,
    area: Math.abs(signedArea(simplified)),
    centroid: centroidOf(simplified),
    bbox: [minX, minY, maxX, maxY],
    pointCount: simplified.length
  }
}

/** 名称简写：仅省级去掉行政建制后缀，其余层级保留全称 */
export function shortLabel(name, level) {
  const text = String(name == null ? '' : name).trim()
  if (!text) return ''
  if (level === 'province') {
    return text.replace(/(壮族自治区|回族自治区|维吾尔自治区|特别行政区|自治区|省|市)$/u, '') || text
  }
  return text
}

function computeGeometryPolygons(polygons, tolerance, digits, holeMinArea) {
  let path = ''
  let bestArea = -1
  let bestCentroid = null
  let fMinX = Infinity
  let fMinY = Infinity
  let fMaxX = -Infinity
  let fMaxY = -Infinity
  let itemPoints = 0

  for (const polygon of polygons) {
    if (!Array.isArray(polygon) || !polygon.length) continue
    const outer = ringToPath(polygon[0], tolerance, digits)
    if (!outer) continue
    path += outer.d
    itemPoints += outer.pointCount
    if (outer.area > bestArea) {
      bestArea = outer.area
      bestCentroid = outer.centroid
    }
    if (outer.bbox[0] < fMinX) fMinX = outer.bbox[0]
    if (outer.bbox[1] < fMinY) fMinY = outer.bbox[1]
    if (outer.bbox[2] > fMaxX) fMaxX = outer.bbox[2]
    if (outer.bbox[3] > fMaxY) fMaxY = outer.bbox[3]

    for (let ringIndex = 1; ringIndex < polygon.length; ringIndex++) {
      const hole = ringToPath(polygon[ringIndex], tolerance, digits)
      if (!hole) continue
      // 过滤简化后过小的空洞，避免噪声
      if (hole.area < holeMinArea) continue
      path += hole.d
      itemPoints += hole.pointCount
    }
  }

  if (!path || !bestCentroid || !Number.isFinite(bestArea)) return null
  return {
    path,
    area: bestArea,
    centroid: bestCentroid,
    bbox: [fMinX, fMinY, fMaxX, fMaxY],
    pointCount: itemPoints
  }
}

function computeGeometryResult(rawGeometry, tolerance, digits, holeMinArea) {
  const polygons = polygonList(rawGeometry)
  if (!polygons.length) return null
  return computeGeometryPolygons(polygons, tolerance, digits, holeMinArea)
}

/**
 * 将规范化要素数组构建为可渲染场景。
 * @param {Array} features [{ featureId, code, name, level, geometry, ... }]
 */
export function buildScene(features, options = {}) {
  const empty = { items: [], bbox: null, pointCount: 0 }
  if (!Array.isArray(features) || !features.length) return empty

  const native = options.precision === 'native'
  // 预简化数据（/overview 静态文件已在构建期做拓扑保持 DP）不再二次 DP：
  // 直接投影+取整即可，几何量级只有几万顶点，重复抽稀只会白费 CPU 并损失细节。
  const preSimplified = !native && options.preSimplified === true
  const useGeometryCache = native && options.cache !== false
  const geometryVersion = options.geometryVersion == null ? '' : String(options.geometryVersion)
  const explicitTolerance = Number.isFinite(options.tolerance) ? Math.max(0, options.tolerance) : null
  const digits = Number.isFinite(options.digits) ? Math.max(0, Math.min(6, Math.trunc(options.digits))) : (native ? 4 : 3)

  const stats = scanBounds(features, useGeometryCache, geometryVersion)
  if (!Number.isFinite(stats.minLon) || stats.pointCount === 0) return empty

  const bounds = projectedBounds(stats)
  const extent = Math.max(bounds.maxX - bounds.minX, bounds.maxY - bounds.minY, 1)
  // 概览默认沿用原有抽稀强度，保证播放/共享地图缩放节点数量稳定；native 模式不简化，保留采集坐标细节。
  const divisor = 700 + Math.sqrt(stats.pointCount) * 2.2
  const overviewTolerance = Math.max(extent / divisor, 0.05)
  // native 模式绝不二次抽稀：即便调用方显式传入 tolerance 也忽略，原样保留采集坐标。
  const tolerance = native || preSimplified ? 0 : (explicitTolerance !== null ? explicitTolerance : overviewTolerance)
  const holeMinArea = explicitTolerance === 0 || native || preSimplified
    ? 1e-8
    : Math.max(tolerance * tolerance * 2, 0.01)

  const resultKey = `${geometryVersion}|${tolerance}|${digits}|${holeMinArea}`
  const items = []
  const seen = new Set()
  let totalPoints = 0
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity

  for (const feature of features) {
    if (!feature || !feature.geometry) continue
    const id = String(feature.featureId ?? '')
    if (!id || seen.has(id)) continue
    let result
    if (useGeometryCache) {
      const rawGeometry = rawGeometryOf(feature.geometry)
      if (!rawGeometry) continue
      const entry = geometryEntry(rawGeometry, geometryVersion)
      if (entry.resultKey === resultKey) {
        result = entry.result
      } else {
        result = computeGeometryResult(rawGeometry, tolerance, digits, holeMinArea)
        entry.resultKey = resultKey
        entry.result = result
      }
    } else {
      const polygons = polygonList(feature.geometry)
      if (!polygons.length) continue
      result = computeGeometryPolygons(polygons, tolerance, digits, holeMinArea)
    }
    if (!result) continue
    seen.add(id)
    totalPoints += result.pointCount
    const [fMinX, fMinY, fMaxX, fMaxY] = result.bbox
    if (fMinX < minX) minX = fMinX
    if (fMinY < minY) minY = fMinY
    if (fMaxX > maxX) maxX = fMaxX
    if (fMaxY > maxY) maxY = fMaxY

    const level = feature.level || 'province'
    const name = feature.name || ''
    // 仅保留要素实际年份（feature.year，退回原始 properties.year），供公共地图按
    // (year, level, featureId) 精确识别仅填色辅助载体；缺失/非法记为 null，不改几何与顺序。
    const propsYear = feature.properties && typeof feature.properties === 'object' ? feature.properties.year : null
    const rawYear = feature.year != null && feature.year !== '' ? feature.year : propsYear
    const yearNumber = Number(rawYear)
    items.push({
      id,
      code: feature.code || '',
      name,
      label: shortLabel(name, level),
      level,
      year: rawYear != null && rawYear !== '' && Number.isFinite(yearNumber) ? yearNumber : null,
      d: result.path,
      centroid: [result.centroid[0], result.centroid[1]],
      bbox: [fMinX, fMinY, fMaxX, fMaxY],
      area: result.area,
      pointCount: result.pointCount
    })
  }

  if (!items.length || !Number.isFinite(minX)) return empty
  return {
    items,
    bbox: [minX, minY, maxX, maxY],
    pointCount: totalPoints
  }
}
