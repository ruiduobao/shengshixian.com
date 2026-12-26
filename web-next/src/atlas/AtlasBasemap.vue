<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { project } from './geo.js'
import { sourceDatum, wgs84ToGcj02 } from '../editor/satelliteDatum.js'

const props = defineProps({
  source: { type: Object, default: null },
  opacity: { type: Number, default: 0.75 },
  cx: { type: Number, required: true },
  cy: { type: Number, required: true },
  width: { type: Number, required: true },
  height: { type: Number, required: true },
  viewportWidth: { type: Number, default: 0 },
  viewportHeight: { type: Number, default: 0 }
})

const emit = defineEmits(['tile-error'])

/*
 * 精确投影重采样：
 * - 地图/矢量仍使用 geo.js 的 Albers 投影；
 * - 卫星瓦片不按经纬度线性铺设，而是把瓦片细分为 MESH_STEPS×MESH_STEPS 小片，
 *   每个小片三角按地图投影反算后的精确屏幕位置做仿射纹理映射；
 * - 细分后单小片内投影非线性误差控制在亚像素级（见 qa/test_atlas_basemap.mjs）；
 * - 低缩放（视野很宽）时单瓦片屏幕跨度大，固定 4×4 的非线性误差会超过 1px，
 *   故按实测仿射偏差自适应加倍网格步长（同一批瓦片使用统一步长，保证相邻瓦片接缝一致）。
 */
/* PURE_PROJECTION_START */
const ATLAS_DEG = Math.PI / 180
const ATLAS_RADIUS = 6371.0088
const ATLAS_LON0 = 105 * ATLAS_DEG
const ATLAS_LAT0 = 35 * ATLAS_DEG
const ATLAS_LAT1 = 25 * ATLAS_DEG
const ATLAS_LAT2 = 47 * ATLAS_DEG
const ATLAS_N = (Math.sin(ATLAS_LAT1) + Math.sin(ATLAS_LAT2)) / 2
const ATLAS_C = Math.cos(ATLAS_LAT1) ** 2 + 2 * ATLAS_N * Math.sin(ATLAS_LAT1)
const ATLAS_RHO0 = Math.sqrt(Math.max(0, ATLAS_C - 2 * ATLAS_N * Math.sin(ATLAS_LAT0))) / ATLAS_N
const MESH_STEPS = 4
const MAX_MESH_STEPS = 16
const MESH_TARGET_PX = 0.4
const SEAM_BLEED_PX = 1.25
const MAX_MERCATOR_LAT = 85.0511287798066
const MAX_TILES = 128

function clampNumber(value, min, max) {
  return Math.max(min, Math.min(max, value))
}

// 与 geo.js 的 project 严格互逆的 Albers 反算（只读，不改共享投影模块）。
function atlasUnproject(x, y) {
  const xn = x / ATLAS_RADIUS
  const yn = y / ATLAS_RADIUS + ATLAS_RHO0
  const rho = Math.hypot(xn, yn)
  if (!Number.isFinite(rho) || rho <= 0) return [NaN, NaN]
  const theta = Math.atan2(xn, yn)
  const sinPhi = (ATLAS_C - (rho * ATLAS_N) ** 2) / (2 * ATLAS_N)
  if (!Number.isFinite(sinPhi) || sinPhi < -1 || sinPhi > 1) return [NaN, NaN]
  const lat = Math.asin(sinPhi) / ATLAS_DEG
  const lon = (ATLAS_LON0 + theta / ATLAS_N) / ATLAS_DEG
  if (!Number.isFinite(lon) || !Number.isFinite(lat)) return [NaN, NaN]
  return [lon, lat]
}

function latFromTileY(worldY) {
  const y = clampNumber(worldY, 0, 1)
  return Math.atan(Math.sinh(Math.PI * (1 - 2 * y))) / ATLAS_DEG
}

function yFromLatitude(lat) {
  const clamped = clampNumber(lat, -MAX_MERCATOR_LAT, MAX_MERCATOR_LAT)
  return (1 - Math.asinh(Math.tan(clamped * ATLAS_DEG)) / Math.PI) / 2
}

function tileLonLat(z, tx, ty, u, v) {
  const n = 2 ** z
  return [
    ((tx + u) / n) * 360 - 180,
    latFromTileY((ty + v) / n)
  ]
}

// 仅当图源显式声明 datum:'gcj02'（高德）时，在瓦片显示采样层把 GCJ-02 坐标反解回
// WGS84 再投影到 Albers；矢量几何、选中与存储坐标始终为 WGS84。逆解迭代与编辑页
// 测试的 gcj02ToWgs84 一致，误差远小于瓦片像素。
function sourceToWgs84(lon, lat, datum) {
  if (datum !== 'gcj02' || !Number.isFinite(lon) || !Number.isFinite(lat)) return [lon, lat]
  let wLon = lon
  let wLat = lat
  for (let i = 0; i < 6; i++) {
    const [gLon, gLat] = wgs84ToGcj02(wLon, wLat)
    const dLon = lon - gLon
    const dLat = lat - gLat
    wLon += dLon
    wLat += dLat
    if (Math.abs(dLon) < 1e-9 && Math.abs(dLat) < 1e-9) break
  }
  return [wLon, wLat]
}

function tilePointToMap(z, tx, ty, u, v, datum = 'wgs84') {
  const [lon, lat] = tileLonLat(z, tx, ty, u, v)
  const [wLon, wLat] = sourceToWgs84(lon, lat, datum)
  return project(wLon, wLat)
}

// 由三个源点/目标点求仿射矩阵 [a,b,c,d,e,f]（canvas setTransform 约定）。
function affineFromTriangle(s0, s1, s2, d0, d1, d2) {
  const x1 = s1.x - s0.x
  const y1 = s1.y - s0.y
  const x2 = s2.x - s0.x
  const y2 = s2.y - s0.y
  const det = x1 * y2 - x2 * y1
  if (!Number.isFinite(det) || Math.abs(det) < 1e-12) return null
  const ux1 = d1.x - d0.x
  const uy1 = d1.y - d0.y
  const ux2 = d2.x - d0.x
  const uy2 = d2.y - d0.y
  if (![ux1, uy1, ux2, uy2].every(Number.isFinite)) return null
  const a = (ux1 * y2 - ux2 * y1) / det
  const c = (-ux1 * x2 + ux2 * x1) / det
  const b = (uy1 * y2 - uy2 * y1) / det
  const d = (-uy1 * x2 + uy2 * x1) / det
  const e = d0.x - a * s0.x - c * s0.y
  const f = d0.y - b * s0.x - d * s0.y
  if (![a, b, c, d, e, f].every(Number.isFinite)) return null
  return [a, b, c, d, e, f]
}

function applyAffine(affine, point) {
  const [a, b, c, d, e, f] = affine
  return { x: a * point.x + c * point.y + e, y: b * point.x + d * point.y + f }
}

// 投影网格缓存（纯块内自带，便于离线回归直接读取计数）。
// 键 = (datum, z, x, y, steps)：不同 datum / 缩放步长 / 图层瓦片互不复用；条目数与累计点数双上限。
const MESH_CACHE_MAX_ENTRIES = 96
const MESH_CACHE_MAX_POINTS = 49152
const MESH_CACHE_LIMIT_PER_ENTRY = (2 * MAX_MESH_STEPS + 1) ** 2
const meshGridCache = new Map()
const meshGridStats = { hits: 0, misses: 0, builds: 0, projections: 0, evictions: 0, points: 0 }

function meshGridCacheGet(key) {
  const hit = meshGridCache.get(key)
  if (!hit) {
    meshGridStats.misses++
    return null
  }
  meshGridStats.hits++
  meshGridCache.delete(key)
  meshGridCache.set(key, hit)
  return hit
}

function meshGridCachePut(key, value) {
  if (!value || !value.xs || value.xs.length > MESH_CACHE_LIMIT_PER_ENTRY) return value
  const points = value.xs.length
  if (points > MESH_CACHE_MAX_POINTS) return value
  meshGridCache.set(key, value)
  meshGridStats.builds++
  meshGridStats.points += points
  while (meshGridCache.size > MESH_CACHE_MAX_ENTRIES ||
         (meshGridStats.points > MESH_CACHE_MAX_POINTS && meshGridCache.size > 1)) {
    const oldest = meshGridCache.keys().next().value
    if (oldest === undefined || oldest === key) break
    const evicted = meshGridCache.get(oldest)
    meshGridCache.delete(oldest)
    meshGridStats.points -= evicted && evicted.xs ? evicted.xs.length : 0
    meshGridStats.evictions++
  }
  return value
}

// 用三角边中点的实测偏差估计该瓦片在给定网格步长下的最大仿射误差。
// 实测（qa/test_atlas_basemap.mjs）表明边中点与密采样峰值之比约为 1.0，
// 比只用重心更保守，且每个三角只需 3 次投影，开销可控。
//
// 投影网格：网格点的瓦片空间位置 (u,v) 与视野无关，只有映射到画布像素时才用 view。
// 因此按 (datum, z, x, y, steps) 缓存 (2·steps+1)² 的投影坐标，pan/zoom 期间直接复用；
// 采样点取值与原表达式的 u=i/steps 及 (a·256+b·256)/2/256 完全同式，精度与阈值不变。
function meshGrid(z, tx, ty, steps, datum = 'wgs84') {
  const key = `${datum}|${z}|${tx}|${ty}|${steps}`
  const cached = meshGridCacheGet(key)
  if (cached) return cached
  const n = steps * 2
  const span = n + 1
  const count = span * span
  const xs = new Float64Array(count)
  const ys = new Float64Array(count)
  const at = (i) => (i % 2 === 0
    ? i / n
    : (((i - 1) / n) * 256 + ((i + 1) / n) * 256) / 2 / 256)
  for (let j = 0; j < span; j++) {
    const v = at(j)
    for (let i = 0; i < span; i++) {
      const [mx, my] = tilePointToMap(z, tx, ty, at(i), v, datum)
      meshGridStats.projections++
      xs[j * span + i] = mx
      ys[j * span + i] = my
    }
  }
  return meshGridCachePut(key, { xs, ys, span })
}

// 图层/图源切换时清空投影网格缓存（datum/缩放已在键中逐项失效）。
function clearMeshCache() {
  meshGridCache.clear()
  meshGridStats.points = 0
}

// 画面坐标换算与网格读取：算术顺序与原 destOf 完全一致。
function makeGridReader(grid, view) {
  const { xs, ys, span } = grid
  const minX = view.minX
  const minY = view.minY
  const width = view.width
  const height = view.height
  const cw = view.cw
  const ch = view.ch
  return (i2, j2) => {
    const k = j2 * span + i2
    return { x: ((xs[k] - minX) / width) * cw, y: ((ys[k] - minY) / height) * ch }
  }
}

function meshDeviationForGrid(grid, view) {
  const steps = (grid.span - 1) / 2
  const destAt = makeGridReader(grid, view)
  let worst = 0
  for (let j = 0; j < steps; j++) {
    for (let i = 0; i < steps; i++) {
      const u0 = i / steps
      const u1 = (i + 1) / steps
      const v0 = j / steps
      const v1 = (j + 1) / steps
      const s00 = { x: u0 * 256, y: v0 * 256 }
      const s10 = { x: u1 * 256, y: v0 * 256 }
      const s11 = { x: u1 * 256, y: v1 * 256 }
      const s01 = { x: u0 * 256, y: v1 * 256 }
      const p00 = destAt(2 * i, 2 * j)
      const p10 = destAt(2 * i + 2, 2 * j)
      const p11 = destAt(2 * i + 2, 2 * j + 2)
      const p01 = destAt(2 * i, 2 * j + 2)
      const triangles = [
        [affineFromTriangle(s00, s10, s01, p00, p10, p01), [s00, s10, s01], [[2 * i + 1, 2 * j], [2 * i + 1, 2 * j + 1], [2 * i, 2 * j + 1]]],
        [affineFromTriangle(s10, s11, s01, p10, p11, p01), [s10, s11, s01], [[2 * i + 2, 2 * j + 1], [2 * i + 1, 2 * j + 2], [2 * i + 1, 2 * j + 1]]]
      ]
      for (const [affine, source, mids] of triangles) {
        if (!affine) continue
        const edges = [[source[0], source[1], mids[0]], [source[1], source[2], mids[1]], [source[2], source[0], mids[2]]]
        for (const [a, b, midIndex] of edges) {
          const mid = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 }
          const exact = destAt(midIndex[0], midIndex[1])
          const predicted = applyAffine(affine, mid)
          worst = Math.max(worst, Math.hypot(predicted.x - exact.x, predicted.y - exact.y))
        }
      }
    }
  }
  return worst
}

function meshDeviation(view, tile, steps, datum = 'wgs84') {
  return meshDeviationForGrid(meshGrid(tile.z, tile.x, tile.y, steps, datum), view)
}

// 为整批瓦片挑选统一的网格步长：从 4 起按 2 倍增，直到最差偏差低于目标。
// 统一步长确保相邻瓦片共享边采用相同的三角剖分，不产生渲染缝隙。
function chooseMeshSteps(tiles, view, datum = 'wgs84') {
  let steps = MESH_STEPS
  while (steps < MAX_MESH_STEPS) {
    let worst = 0
    for (const tile of tiles) {
      worst = Math.max(worst, meshDeviation(view, tile, steps, datum))
      if (worst > MESH_TARGET_PX) break
    }
    if (worst <= MESH_TARGET_PX) return steps
    steps *= 2
  }
  return steps
}


// 将三角形沿三边法线方向向外扩 bleed 像素：
// 逐三角裁剪时边缘反走样会透出底色，微小外扩可让相邻三角重叠覆盖接缝。
function expandTriangle(p0, p1, p2, bleed) {
  const pts = [p0, p1, p2]
  const cx = (p0.x + p1.x + p2.x) / 3
  const cy = (p0.y + p1.y + p2.y) / 3
  const lines = []
  for (let i = 0; i < 3; i++) {
    const a = pts[i]
    const b = pts[(i + 1) % 3]
    const ex0 = b.x - a.x
    const ey0 = b.y - a.y
    const len = Math.hypot(ex0, ey0)
    if (!(len > 1e-9)) return [p0, p1, p2]
    const ex = ex0 / len
    const ey = ey0 / len
    let nx = ey
    let ny = -ex
    const mx = (a.x + b.x) / 2
    const my = (a.y + b.y) / 2
    if (nx * (cx - mx) + ny * (cy - my) > 0) {
      nx = -nx
      ny = -ny
    }
    lines.push({ ax: a.x + nx * bleed, ay: a.y + ny * bleed, ex, ey })
  }
  const out = []
  for (let i = 0; i < 3; i++) {
    const l1 = lines[(i + 2) % 3]
    const l2 = lines[i]
    const det = l1.ex * l2.ey - l1.ey * l2.ex
    if (!Number.isFinite(det) || Math.abs(det) < 1e-9) {
      out.push({ x: pts[i].x, y: pts[i].y })
      continue
    }
    const rx = l2.ax - l1.ax
    const ry = l2.ay - l1.ay
    const t = (rx * l2.ey - ry * l2.ex) / det
    out.push({ x: l1.ax + l1.ex * t, y: l1.ay + l1.ey * t })
  }
  return out
}

function visibleLonLatBounds(cx, cy, width, height, datum = 'wgs84') {
  let west = Infinity
  let south = Infinity
  let east = -Infinity
  let north = -Infinity
  const steps = 4
  for (let j = 0; j <= steps; j++) {
    for (let i = 0; i <= steps; i++) {
      const x = cx - width / 2 + (width * i) / steps
      const y = cy - height / 2 + (height * j) / steps
      let [lon, lat] = atlasUnproject(x, y)
      if (!Number.isFinite(lon) || !Number.isFinite(lat)) continue
      if (datum === 'gcj02') [lon, lat] = wgs84ToGcj02(lon, lat)
      if (!Number.isFinite(lon) || !Number.isFinite(lat)) continue
      if (lon < west) west = lon
      if (lon > east) east = lon
      if (lat < south) south = lat
      if (lat > north) north = lat
    }
  }
  if (![west, south, east, north].every(Number.isFinite)) return null
  const minPad = datum === 'gcj02' ? 0.003 : 0.001
  const padLon = Math.max((east - west) * 0.01, minPad)
  const padLat = Math.max((north - south) * 0.01, minPad)
  return {
    west: clampNumber(west - padLon, -180, 180),
    south: clampNumber(south - padLat, -90, 90),
    east: clampNumber(east + padLon, -180, 180),
    north: clampNumber(north + padLat, -90, 90)
  }
}

function selectTiles(input) {
  const source = input?.source
  const { cx, cy, width, height, viewportWidth } = input || {}
  const maxTiles = input?.maxTiles
  if (!source || typeof source.url !== 'function') return { tiles: [], bounds: null, z: 0 }
  if (![cx, cy, width, height, viewportWidth].every(Number.isFinite) || width <= 0 || height <= 0 || viewportWidth <= 0) {
    return { tiles: [], bounds: null, z: 0 }
  }
  const datum = sourceDatum(source)
  const bounds = visibleLonLatBounds(cx, cy, width, height, datum)
  if (!bounds) return { tiles: [], bounds: null, z: 0 }
  const [lon0, lat0] = atlasUnproject(cx, cy)
  const [lonE, latE] = atlasUnproject(cx + width / viewportWidth, cy)
  const degPerPx = Math.hypot(lonE - lon0, latE - lat0)
  if (!Number.isFinite(degPerPx) || degPerPx <= 0) return { tiles: [], bounds, z: 0 }
  const pxPerDeg = 1 / degPerPx
  const maxZoom = Number.isFinite(source.maxZoom) ? clampNumber(Math.floor(source.maxZoom), 0, 22) : 19
  let z = clampNumber(Math.ceil(Math.log2((360 * pxPerDeg) / 256)), 0, maxZoom)
  const limit = Number.isFinite(maxTiles) ? clampNumber(Math.floor(maxTiles), 1, 256) : MAX_TILES
  let tiles = []
  while (true) {
    const n = 2 ** z
    const x0 = clampNumber(Math.floor(((bounds.west + 180) / 360) * n), 0, n - 1)
    const x1 = clampNumber(Math.ceil(((bounds.east + 180) / 360) * n) - 1, 0, n - 1)
    const y0 = clampNumber(Math.floor(yFromLatitude(bounds.north) * n), 0, n - 1)
    const y1 = clampNumber(Math.ceil(yFromLatitude(bounds.south) * n) - 1, 0, n - 1)
    const count = Math.max(0, x1 - x0 + 1) * Math.max(0, y1 - y0 + 1)
    if (count <= limit || z === 0) {
      tiles = []
      for (let y = y0; y <= y1; y++) for (let x = x0; x <= x1; x++) tiles.push({ z, x, y })
      break
    }
    z--
  }
  return { z, tiles, bounds }
}
/* PURE_PROJECTION_END */

const canvasEl = ref(null)
const version = ref(0)
const cache = new Map()
const MAX_CACHE = 384
const TILE_TIMEOUT_MS = 8000
let mounted = false
let rafTask = null

const effectiveOpacity = computed(() => clampNumber(Number.isFinite(props.opacity) ? props.opacity : 0, 0, 1))
const viewMinX = computed(() => props.cx - props.width / 2)
const viewMinY = computed(() => props.cy - props.height / 2)
const canvasTransform = computed(() => {
  const { width, height, viewportWidth, viewportHeight } = props
  if (![width, height, viewportWidth, viewportHeight].every(Number.isFinite) || viewportWidth <= 0 || viewportHeight <= 0) return ''
  const sx = width / viewportWidth
  const sy = height / viewportHeight
  if (!Number.isFinite(sx) || !Number.isFinite(sy) || sx <= 0 || sy <= 0) return ''
  return `translate(${viewMinX.value} ${viewMinY.value}) scale(${sx} ${sy})`
})
const resolution = computed(() => {
  const w = Number(props.viewportWidth)
  const h = Number(props.viewportHeight)
  if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0) return { w: 1, h: 1 }
  const dpr = typeof window !== 'undefined' && Number.isFinite(window.devicePixelRatio)
    ? Math.min(window.devicePixelRatio || 1, 1.5)
    : 1
  const scale = Math.max(0.25, Math.min(dpr, 1600 / Math.max(w, h)))
  return { w: Math.max(1, Math.round(w * scale)), h: Math.max(1, Math.round(h * scale)) }
})
const canvasVisible = computed(() =>
  effectiveOpacity.value > 0 &&
  Boolean(props.source) &&
  [props.cx, props.cy, props.width, props.height, props.viewportWidth, props.viewportHeight].every(Number.isFinite) &&
  props.width > 0 && props.height > 0 && props.viewportWidth > 0 && props.viewportHeight > 0
)

function cleanupEntry(entry) {
  if (!entry) return
  if (entry.timer) {
    clearTimeout(entry.timer)
    entry.timer = null
  }
  if (!entry.img) return
  entry.img.onload = null
  entry.img.onerror = null
  if (entry.status === 'loading') entry.img.src = ''
}

function clearImages() {
  for (const entry of cache.values()) cleanupEntry(entry)
  cache.clear()
}

function pruneImages(needed) {
  if (cache.size <= MAX_CACHE) return
  for (const [key, entry] of [...cache]) {
    if (cache.size <= MAX_CACHE) break
    if (needed.has(key)) continue
    cleanupEntry(entry)
    cache.delete(key)
  }
}

function ensureImage(tile, source, needed) {
  const key = `${source.id ?? ''}:${tile.z}/${tile.x}/${tile.y}`
  needed.add(key)
  const existing = cache.get(key)
  if (existing) return existing
  let url = ''
  try {
    url = source.url(tile.z, tile.x, tile.y)
  } catch {
    url = ''
  }
  const entry = { img: null, status: 'error', url: '', timer: null }
  cache.set(key, entry)
  if (typeof url !== 'string' || !url) {
    emit('tile-error', { sourceId: source.id, z: tile.z, x: tile.x, y: tile.y, url: url || '' })
    return entry
  }
  entry.url = url
  entry.status = 'loading'
  const img = new Image()
  entry.img = img
  // 遵循图源声明的 referrer 策略：OSM 要求发送 origin 级 Referer，
  // 不能固定 no-referrer（见 satelliteSources.js 的 referrerPolicy 约定）。
  const policy = source.referrerPolicy === 'origin' ? 'origin' : 'no-referrer'
  img.referrerPolicy = policy
  let settled = false
  const clearTimer = () => {
    if (entry.timer) {
      clearTimeout(entry.timer)
      entry.timer = null
    }
  }
  const fail = (reason) => {
    if (settled || cache.get(key) !== entry) return
    settled = true
    clearTimer()
    img.onload = null
    img.onerror = null
    entry.status = 'error'
    emit('tile-error', { sourceId: source.id, z: tile.z, x: tile.x, y: tile.y, url, reason })
  }
  // 快速断网由 onerror 立即提示；挂起连接超过时限也按超时结束，避免无限等待。
  entry.timer = setTimeout(() => fail('timeout'), TILE_TIMEOUT_MS)
  img.onload = () => {
    if (settled || cache.get(key) !== entry) return
    if (!img.naturalWidth || !img.naturalHeight) { fail('error'); return }
    settled = true
    clearTimer()
    entry.status = 'loaded'
    version.value++
  }
  img.onerror = () => fail('error')
  img.src = url
  return entry
}

function handleOnline() {
  let changed = false
  for (const [key, entry] of [...cache]) {
    if (entry.status === 'error') {
      cleanupEntry(entry)
      cache.delete(key)
      changed = true
    }
  }
  if (changed) {
    version.value++
    scheduleDraw()
  }
}

function drawTriangle(ctx, img, s0, s1, s2, d0, d1, d2) {
  if (![d0.x, d0.y, d1.x, d1.y, d2.x, d2.y].every(Number.isFinite)) return
  const affine = affineFromTriangle(s0, s1, s2, d0, d1, d2)
  if (!affine) return
  const minSx = Math.min(s0.x, s1.x, s2.x)
  const minSy = Math.min(s0.y, s1.y, s2.y)
  const maxSx = Math.max(s0.x, s1.x, s2.x)
  const maxSy = Math.max(s0.y, s1.y, s2.y)
  const sw = maxSx - minSx
  const sh = maxSy - minSy
  if (!(sw > 0) || !(sh > 0)) return
  const nw = img.naturalWidth
  const nh = img.naturalHeight
  if (!nw || !nh) return
  const [a, b, c, d, e, f] = affine
  const [e0, e1, e2] = expandTriangle(d0, d1, d2, SEAM_BLEED_PX)
  ctx.save()
  ctx.beginPath()
  ctx.moveTo(e0.x, e0.y)
  ctx.lineTo(e1.x, e1.y)
  ctx.lineTo(e2.x, e2.y)
  ctx.closePath()
  ctx.clip()
  ctx.setTransform(a, b, c, d, e, f)
  // 与裁剪外扩同步外扩源纹理矩形并夹取到图像范围：
  // 若只绘制原三角包围矩形，外扩区域会缺纹理而再次透底。
  const scale = Math.max(1e-6, Math.min(Math.hypot(a, b), Math.hypot(c, d)))
  const srcPad = Math.min(16, Math.max(1, SEAM_BLEED_PX / scale + 1))
  const srcX0 = Math.max(0, Math.floor(minSx - srcPad))
  const srcY0 = Math.max(0, Math.floor(minSy - srcPad))
  const srcX1 = Math.min(nw, Math.ceil(maxSx + srcPad))
  const srcY1 = Math.min(nh, Math.ceil(maxSy + srcPad))
  if (srcX1 > srcX0 && srcY1 > srcY0) {
    ctx.drawImage(img, srcX0, srcY0, srcX1 - srcX0, srcY1 - srcY0, srcX0, srcY0, srcX1 - srcX0, srcY1 - srcY0)
  }
  ctx.restore()
}

function drawTile(ctx, img, tile, view, steps = MESH_STEPS, datum = 'wgs84') {
  const nw = img.naturalWidth
  const nh = img.naturalHeight
  if (!nw || !nh) return
  // 直接复用 (2·steps+1)² 缓存网格的偶数下标（角点 u=i/steps），投影不再逐帧重算。
  const mesh = meshGrid(tile.z, tile.x, tile.y, steps, datum)
  const span2 = mesh.span
  const xs = mesh.xs
  const ys = mesh.ys
  const minX = view.minX
  const minY = view.minY
  const width = view.width
  const height = view.height
  const cw = view.cw
  const ch = view.ch
  const px = (i2, j2) => {
    const k = j2 * span2 + i2
    return { x: ((xs[k] - minX) / width) * cw, y: ((ys[k] - minY) / height) * ch }
  }
  for (let j = 0; j < steps; j++) {
    for (let i = 0; i < steps; i++) {
      const p00 = px(2 * i, 2 * j)
      const p10 = px(2 * i + 2, 2 * j)
      const p11 = px(2 * i + 2, 2 * j + 2)
      const p01 = px(2 * i, 2 * j + 2)
      if (!p00 || !p10 || !p11 || !p01) continue
      const sx0 = (i / steps) * nw
      const sx1 = ((i + 1) / steps) * nw
      const sy0 = (j / steps) * nh
      const sy1 = ((j + 1) / steps) * nh
      drawTriangle(
        ctx, img,
        { x: sx0, y: sy0 }, { x: sx1, y: sy0 }, { x: sx0, y: sy1 },
        p00, p10, p01
      )
      drawTriangle(
        ctx, img,
        { x: sx1, y: sy0 }, { x: sx1, y: sy1 }, { x: sx0, y: sy1 },
        p10, p11, p01
      )
    }
  }
}

function draw() {
  const canvas = canvasEl.value
  if (!mounted || !canvas) return
  const ctx = canvas.getContext('2d')
  if (!ctx) return
  const cw = canvas.width
  const ch = canvas.height
  ctx.setTransform(1, 0, 0, 1, 0, 0)
  ctx.clearRect(0, 0, cw, ch)
  if (effectiveOpacity.value <= 0 || !props.source) return
  const selection = selectTiles({
    source: props.source,
    cx: props.cx,
    cy: props.cy,
    width: props.width,
    height: props.height,
    viewportWidth: props.viewportWidth,
    maxTiles: MAX_TILES
  })
  if (!selection.tiles.length) return
  const needed = new Set()
  for (const tile of selection.tiles) ensureImage(tile, props.source, needed)
  pruneImages(needed)
  ctx.imageSmoothingEnabled = true
  ctx.imageSmoothingQuality = 'high'
  const view = { cw, ch, minX: viewMinX.value, minY: viewMinY.value, width: props.width, height: props.height }
  // 步长按屏幕（CSS 像素）偏差选择，canvas 分辨率缩放不会放大屏上误差。
  const measureView = {
    cw: props.viewportWidth,
    ch: props.viewportHeight,
    minX: view.minX,
    minY: view.minY,
    width: view.width,
    height: view.height
  }
  const datum = sourceDatum(props.source)
  const meshSteps = chooseMeshSteps(selection.tiles, measureView, datum)
  for (const tile of selection.tiles) {
    const key = `${props.source.id ?? ''}:${tile.z}/${tile.x}/${tile.y}`
    const entry = cache.get(key)
    if (entry && entry.status === 'loaded' && entry.img) drawTile(ctx, entry.img, tile, view, meshSteps, datum)
  }
}

function scheduleDraw() {
  if (!mounted || rafTask) return
  const run = () => {
    rafTask = null
    draw()
  }
  if (typeof requestAnimationFrame === 'function') {
    rafTask = { raf: true, id: requestAnimationFrame(run) }
  } else {
    rafTask = { raf: false, id: setTimeout(run, 16) }
  }
}

function cancelDraw() {
  if (!rafTask) return
  if (rafTask.raf && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(rafTask.id)
  else clearTimeout(rafTask.id)
  rafTask = null
}

watch(
  () => [
    props.cx, props.cy, props.width, props.height,
    props.viewportWidth, props.viewportHeight, props.opacity, props.source,
    version.value, canvasEl.value, resolution.value.w, resolution.value.h
  ],
  () => { if (mounted) scheduleDraw() },
  { flush: 'post' }
)

watch(
  () => [props.source?.id, props.source?.url, props.source?.datum],
  () => {
    clearImages()
    clearMeshCache()
    version.value++
  }
)

onMounted(() => {
  mounted = true
  if (typeof window !== 'undefined') window.addEventListener('online', handleOnline)
  scheduleDraw()
})

onBeforeUnmount(() => {
  mounted = false
  if (typeof window !== 'undefined') window.removeEventListener('online', handleOnline)
  cancelDraw()
  clearImages()
  clearMeshCache()
})
</script>

<template>
  <g
    class="satellite-tiles atlas-basemap"
    :opacity="effectiveOpacity"
    :data-source-id="source?.id || ''"
    :data-datum="sourceDatum(source)"
    pointer-events="none"
    aria-hidden="true"
  >
    <foreignObject
      v-if="canvasVisible"
      x="0"
      y="0"
      :width="viewportWidth"
      :height="viewportHeight"
      :transform="canvasTransform"
      pointer-events="none"
    >
      <canvas
        ref="canvasEl"
        xmlns="http://www.w3.org/1999/xhtml"
        :width="resolution.w"
        :height="resolution.h"
        class="atlas-basemap__canvas"
        style="display: block; width: 100%; height: 100%; pointer-events: none;"
      ></canvas>
    </foreignObject>
  </g>
</template>
