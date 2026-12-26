<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import AnnualFormat from '../components/AnnualFormat.vue'
import { maritimePaths, maritimeSegments } from '../atlas/maritime.js'
import { fetchNativeLevelCounts } from '../atlas/api.js'
// 790KB 单位统计数据不进首屏包：运行期按需动态加载。测试/注入环境若已提供
// resolveUnitSummaryView 全局则直接复用，保证既有 vm 测试与统计数字不变。
const injectedUnitSummaryResolver = typeof globalThis !== 'undefined'
  && typeof globalThis.resolveUnitSummaryView === 'function'
  ? globalThis.resolveUnitSummaryView
  : null
const unitSummaryResolver = ref(injectedUnitSummaryResolver)
// ready=已加载；loading=首次加载中；unavailable=动态分块失败/超时，提供重试入口
const unitSummaryState = ref(unitSummaryResolver.value ? 'ready' : 'loading')
const UNIT_SUMMARY_LOAD_TIMEOUT_MS = 8000
let unitSummaryPromise = null
let unitSummaryIdleScheduled = false
let unitSummarySeq = 0
function ensureUnitSummaryModule() {
  if (unitSummaryResolver.value) {
    unitSummaryState.value = 'ready'
    return unitSummaryPromise
  }
  if (unitSummaryPromise) return unitSummaryPromise
  const seq = ++unitSummarySeq
  unitSummaryState.value = 'loading'
  let timer = null
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error('统计模块加载超时')), UNIT_SUMMARY_LOAD_TIMEOUT_MS)
  })
  unitSummaryPromise = Promise.race([import('../atlas/unitCategorySummaryHome.js'), timeout])
    .then((module) => {
      if (seq !== unitSummarySeq) return null
      const resolver = module && typeof module.resolveUnitSummaryView === 'function'
        ? module.resolveUnitSummaryView
        : null
      if (resolver) {
        unitSummaryResolver.value = resolver
        unitSummaryState.value = 'ready'
      } else {
        unitSummaryState.value = 'unavailable'
      }
      return resolver
    })
    .catch(() => {
      // 分块加载失败或超时不锁死：清掉 promise 并落到可重试的降级态。
      if (seq === unitSummarySeq) {
        unitSummaryPromise = null
        unitSummaryState.value = 'unavailable'
      }
      return null
    })
    .finally(() => {
      if (timer) clearTimeout(timer)
    })
  return unitSummaryPromise
}
function scheduleUnitSummaryIdle() {
  if (unitSummaryResolver.value || unitSummaryIdleScheduled || unitSummaryPromise) return
  unitSummaryIdleScheduled = true
  const run = () => {
    unitSummaryIdleScheduled = false
    ensureUnitSummaryModule()
  }
  if (typeof requestIdleCallback === 'function') {
    requestIdleCallback(run, { timeout: 1600 })
  } else {
    setTimeout(run, 350)
  }
}
function retryUnitSummary() {
  if (unitSummaryResolver.value || unitSummaryPromise) return
  ensureUnitSummaryModule()
}

const year = ref(2026)
const format = ref('gpkg')
const features = ref([])
const loading = ref(true)
const error = ref('')
const active = ref(null)
let requestId = 0
let statsCtrl = null
let featureCtrl = null
let featureTimer = null
let downloadCtrl = null
let downloadTimer = null
let downloadSeq = 0
const FEATURES_TIMEOUT_MS = 20000
const DOWNLOAD_TIMEOUT_MS = 15000
let firstGeometryNotified = false
const cache = new Map()
// 根切换（增量几何补丁激活）会改变 rootVersion：组件几何缓存键带 rootVersion，
// 切根时清空旧几何，避免同一年份重访复用旧根 path/bounds。
let activeRootVersion = ''
let requestFeatureRoot = ''
let requestFeatureUnverified = false
let requestStatsRoot = ''
function syncFeatureCacheRoot(root) {
  const next = typeof root === 'string' ? root.trim() : ''
  if (!next) return ''
  if (next === activeRootVersion) return activeRootVersion
  activeRootVersion = next
  cache.clear()
  return activeRootVersion
}
function featureCacheKey(value, root = activeRootVersion) {
  return `${root}|${value}`
}
function invalidateMismatchedStats(root) {
  if (stats.value && String(stats.value.rootVersion || '').trim() !== root) {
    stats.value = null
    statsError.value = true
  }
}
// 计数响应仍用于根版本与几何缓存校验；页面展示的单位数来自可靠单位摘要。
const stats = ref(null)
const statsLoading = ref(true)
const statsError = ref(false)
const downloadState = ref('loading')
const downloadInfo = ref(null)
const downloadError = ref('')
const FORMAT_LABELS = { gpkg: 'GeoPackage', shp: 'Shapefile', kml: 'KML', geojson: 'GeoJSON' }
const colors = [
  '#cfe2d3', '#a9cdbd', '#8dbfb6', '#75aaa5', '#5f9797', '#a6c9c5',
  '#bfd9c2', '#dde8d3', '#7fb0a0', '#93b8c0', '#b7d2c9', '#6b9e9b'
]
const carrier = /覆盖|待核|无省级归属|不统计/

// 静态首页概览（public/home/map/{year}.json，由 tools/home/build_home_map.py 产出）
// 与投影常量完全一致：阿尔伯斯等积圆锥（25°N/47°N，中央经线 105°E），
// 固定 1000 宽 viewBox。静态文件里的 province.path 已是该坐标系下的 SVG path，
// 前端直接使用、不再逐点投影/抽稀，首屏不再等待大体量 native JSON。
const HOME_MAP_BASE = '/home/map'
const HOME_MAP_EXTENT = [73.3, 3.6, 135.3, 53.8]
const HOME_MAP_VIEW_W = 1000
const HOME_MAP_PAD_RATIO = 0.035
// Albers equal-area conic, standard parallels 25°N and 47°N, central meridian 105°E.
const rad = Math.PI / 180
const n = (Math.sin(25 * rad) + Math.sin(47 * rad)) / 2
const c = Math.cos(25 * rad) ** 2 + 2 * n * Math.sin(25 * rad)
const rho0 = Math.sqrt(c) / n
function homeMapPlane(lon, lat) {
  const rho = Math.sqrt(Math.max(0, c - 2 * n * Math.sin(lat * rad))) / n
  const theta = n * (lon - 105) * rad
  return [rho * Math.sin(theta), rho0 - rho * Math.cos(theta)]
}
// 共享 viewBox 极值直接取原 161×161 网格上的四个极点，不再每次初始化采样 25,921 点。
// 等价性：x=ρ(φ)sinθ 对 ρ 与 |θ| 同向单调，ρ 在最低纬度最大、最高纬度最小；
// y=ρ0-ρ(φ)cosθ 的最大值在 ρ 最小且 |θ| 最大的格点（53.8°N, 73.3°E），最小值在
// ρ 最大且 cosθ 最大的格点（3.6°N, 105.075°E，即原 161 网格距 105°E 最近的节点）。
// 四个极点均在原网格上，故 scale/viewH/offX/offY 逐位一致（qa/test_home_v4.mjs 穷举校验）。
const HOME_MAP_FRAME = (() => {
  const points = [
    [73.3, 3.6],
    [135.3, 3.6],
    [73.3, 53.8],
    [105.075, 3.6]
  ].map(([lon, lat]) => homeMapPlane(lon, lat))
  const xs = points.map(([x]) => x)
  const ys = points.map(([, y]) => y)
  const minX = Math.min(...xs)
  const maxX = Math.max(...xs)
  const minY = Math.min(...ys)
  const maxY = Math.max(...ys)
  const scale = (HOME_MAP_VIEW_W * (1 - 2 * HOME_MAP_PAD_RATIO)) / (maxX - minX)
  const viewH = Math.round((HOME_MAP_VIEW_W * (maxY - minY) / (maxX - minX)) * 10) / 10
  return Object.freeze({
    scale,
    viewH,
    offX: HOME_MAP_VIEW_W * HOME_MAP_PAD_RATIO - minX * scale,
    offY: viewH * HOME_MAP_PAD_RATIO - minY * scale
  })
})()
function project([lon, lat]) {
  const [x, y] = homeMapPlane(lon, lat)
  return [
    x * HOME_MAP_FRAME.scale + HOME_MAP_FRAME.offX,
    HOME_MAP_FRAME.viewH - (y * HOME_MAP_FRAME.scale + HOME_MAP_FRAME.offY)
  ]
}
function buildGraticulePaths() {
  const paths = []
  const pushPath = (points) => {
    if (!points.length) return
    paths.push(points.map((point, index) => {
      const [x, y] = project(point)
      return `${index ? 'L' : 'M'}${x.toFixed(1)} ${y.toFixed(1)}`
    }).join(''))
  }
  for (let lon = 70; lon <= 140; lon += 10) {
    const points = []
    for (let lat = HOME_MAP_EXTENT[1]; lat <= HOME_MAP_EXTENT[3]; lat += 5) points.push([lon, lat])
    pushPath(points)
  }
  for (let lat = 10; lat <= 50; lat += 10) {
    const points = []
    for (let lon = HOME_MAP_EXTENT[0]; lon <= HOME_MAP_EXTENT[2]; lon += 5) points.push([lon, lat])
    pushPath(points)
  }
  return paths
}
const graticulePaths = buildGraticulePaths()
function provinceAtlasHref(feature, targetYear = year.value) {
  const params = new URLSearchParams()
  const safeYear = normalizeHomeYear(targetYear)
  if (safeYear !== null) params.set('year', String(safeYear))
  const code = String(feature && feature.code || '').trim()
  if (/^\d{6}$/.test(code)) params.set('province', code)
  return `/atlas/?${params.toString()}`
}
function openProvince(feature) {
  if (typeof window === 'undefined' || !window || !window.location) return
  window.location.href = provinceAtlasHref(feature)
}
function linePath(points, close = false, bounds = null) {
  if (!points?.length) return ''
  return points.map((p, i) => {
    const [x, y] = project(p)
    if (bounds && Number.isFinite(x) && Number.isFinite(y)) {
      bounds[0] = Math.min(bounds[0], x)
      bounds[1] = Math.min(bounds[1], y)
      bounds[2] = Math.max(bounds[2], x)
      bounds[3] = Math.max(bounds[3], y)
    }
    return `${i ? 'L' : 'M'}${x.toFixed(1)} ${y.toFixed(1)}`
  }).join('') + (close ? 'Z' : '')
}
function geometryPath(geometry, bounds) {
  if (!geometry) return ''
  if (geometry.type === 'GeometryCollection') return geometry.geometries.map(g => geometryPath(g, bounds)).join('')
  const polygons = geometry.type === 'Polygon' ? [geometry.coordinates] : geometry.type === 'MultiPolygon' ? geometry.coordinates : []
  return polygons.flatMap(poly => poly.map(ring => linePath(ring, true, bounds))).join('')
}
const count = computed(() => features.value.length)
const homeMapFrame = ref(null)
const outlinePath = ref('')
const islandDots = computed(() => {
  const dots = []
  for (const feature of features.value) {
    if (!Array.isArray(feature.dots) || !feature.dots.length) continue
    for (const dot of feature.dots) {
      if (!Array.isArray(dot) || dot.length !== 2) continue
      const x = Number(dot[0]), y = Number(dot[1])
      if (!Number.isFinite(x) || !Number.isFinite(y)) continue
      dots.push([x, y])
    }
  }
  return dots
})
// 十段线共用真实矢量：与省面使用 Home 同一 Albers 投影，并纳入全国 viewBox。
const maritimeProject = (lon, lat) => project([lon, lat])
const maritimePathList = maritimePaths(maritimeProject)
const maritimeBounds = (() => {
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
  for (const segment of maritimeSegments) {
    if (!Array.isArray(segment)) continue
    for (const pos of segment) {
      if (!Array.isArray(pos) || pos.length < 2) continue
      const lon = Number(pos[0]), lat = Number(pos[1])
      if (!Number.isFinite(lon) || !Number.isFinite(lat)) continue
      const [x, y] = project([lon, lat])
      if (!Number.isFinite(x) || !Number.isFinite(y)) continue
      if (x < minX) minX = x
      if (x > maxX) maxX = x
      if (y < minY) minY = y
      if (y > maxY) maxY = y
    }
  }
  return Number.isFinite(minX) ? [minX, minY, maxX, maxY] : null
})()
const mapViewBox = computed(() => {
  // 静态图表 path 已按构建脚本的共享 viewBox 投影（含 3.5% 内边距与十段线），
  // 直接使用该固定范围即可满幅显示，不再二次外扩。
  if (homeMapFrame.value) return homeMapFrame.value.join(' ')
  const boxes = features.value.map(feature => feature.bounds).filter(box => box && box.every(Number.isFinite))
  if (maritimeBounds) boxes.push(maritimeBounds)
  if (!boxes.length) return '0 0 1000 850'
  const minX = Math.min(...boxes.map(box => box[0]))
  const minY = Math.min(...boxes.map(box => box[1]))
  const maxX = Math.max(...boxes.map(box => box[2]))
  const maxY = Math.max(...boxes.map(box => box[3]))
  const padding = Math.max(maxX - minX, maxY - minY, 1) * 0.065
  return `${minX - padding} ${minY - padding} ${maxX - minX + 2 * padding} ${maxY - minY + 2 * padding}`
})
const HOME_YEAR_MIN = 1949
const HOME_YEAR_MAX = 2026
const ticks = [1949, 1959, 1969, 1979, 1989, 1999, 2009, 2026]
function yearPercent(value) {
  return ((Number(value) - HOME_YEAR_MIN) / (HOME_YEAR_MAX - HOME_YEAR_MIN)) * 100
}
const progress = computed(() => `${yearPercent(year.value)}%`)
function normalizeHomeYear(value) {
  if (value === '' || value === null || value === undefined) return null
  const parsed = Number(value)
  if (!Number.isFinite(parsed) || !Number.isInteger(parsed)) return null
  if (parsed < HOME_YEAR_MIN || parsed > HOME_YEAR_MAX) return null
  return parsed
}
function setHomeYear(value) {
  const next = normalizeHomeYear(value)
  if (next === null) return false
  year.value = next
  return true
}
function stepHomeYear(delta) {
  const current = normalizeHomeYear(year.value)
  const base = current === null ? HOME_YEAR_MIN : current
  const next = base + Number(delta || 0)
  if (next < HOME_YEAR_MIN || next > HOME_YEAR_MAX) return
  year.value = next
}
const jumpYearInput = ref(null)
const jumpInvalid = ref(false)
function onYearJumpInput() {
  jumpInvalid.value = false
}
function submitYearJump() {
  const input = jumpYearInput.value
  const raw = input && typeof input === 'object' ? input.value : input
  if (!setHomeYear(typeof raw === 'string' ? raw.trim() : raw)) {
    jumpInvalid.value = true
    return
  }
  jumpInvalid.value = false
}
// 单位统计数据（790KB）按需加载完成前保持 loading 态，不显示误导性的空统计。
const unitSummaryView = computed(() => {
  const resolver = unitSummaryResolver.value
  if (!resolver) {
    return unitSummaryState.value === 'unavailable'
      ? { state: 'unavailable', summary: null, message: '统计暂不可用' }
      : { state: 'loading', summary: null, message: '统计读取中…' }
  }
  return resolver({ year: year.value, level: 'all', scope: 'all' })
})
const unitSummaryLevels = computed(() => {
  const summary = unitSummaryView.value.state === 'ready' ? unitSummaryView.value.summary : null
  const levels = summary && summary.kind === 'whole' ? summary.levels : []
  const read = (level) => {
    const row = levels.find((item) => item.level === level)
    return row && Number.isSafeInteger(row.normalCount) ? row.normalCount : null
  }
  return { province: read('province'), prefecture: read('prefecture'), county: read('county') }
})
const unitSpecialTotal = computed(() => {
  const summary = unitSummaryView.value.state === 'ready' ? unitSummaryView.value.summary : null
  return summary && summary.kind === 'whole' && Number.isSafeInteger(summary.specialCount) ? summary.specialCount : 0
})
function formatUnitCount(value) {
  return Number.isSafeInteger(value) && value >= 0 ? value.toLocaleString() : '—'
}
function isAbort(error) {
  return Boolean(error && (error.name === 'AbortError' || error.aborted))
}
async function loadNativeStats(value, id, signal) {
  try {
    const data = await fetchNativeLevelCounts(value, signal)
    if (id !== requestId || Number(data?.year) !== Number(value)) return ''
    const root = typeof data?.rootVersion === 'string' ? data.rootVersion.trim() : ''
    if (!root || (requestFeatureRoot && requestFeatureRoot !== root)) {
      // 缺根或与本请求已提交几何的根不一致：不得贴旧根、不得混显统计。
      stats.value = null
      statsError.value = true
      return ''
    }
    stats.value = data
    requestStatsRoot = root
    // 几何响应缺根（未核）时只展示统计，不把任何根绑定到几何缓存/activeRoot。
    if (requestFeatureUnverified) return ''
    return syncFeatureCacheRoot(data.rootVersion)
  } catch (error) {
    if (isAbort(error) || id !== requestId) return ''
    if (id === requestId) statsError.value = true
    return ''
  } finally {
    if (id === requestId) statsLoading.value = false
  }
}
function normalizeDownloadYears(raw) {
  const seen = new Set()
  for (const value of raw) {
    const yearValue = Number(value)
    if (Number.isInteger(yearValue) && yearValue >= 1949 && yearValue <= 2026) seen.add(yearValue)
  }
  return [...seen].sort((a, b) => a - b)
}
function formatYearRanges(list) {
  const sorted = [...new Set(list)].sort((a, b) => a - b)
  if (!sorted.length) return ''
  const ranges = []
  let start = sorted[0]
  let prev = sorted[0]
  for (let i = 1; i <= sorted.length; i += 1) {
    const current = sorted[i]
    if (current === prev + 1) { prev = current; continue }
    ranges.push(start === prev ? String(start) : `${start}–${prev}`)
    start = current
    prev = current
  }
  return ranges.join('、')
}
function downloadPrecisionValue(value) {
  return typeof value === 'string' && value.trim().toLowerCase() === 'native' ? 'native' : ''
}
function detectDownloadPrecision(payload, headerPrecision) {
  const rows = Array.isArray(payload && payload.files) ? payload.files : []
  if (
    downloadPrecisionValue(payload && payload.precision) === 'native' ||
    downloadPrecisionValue(headerPrecision) === 'native' ||
    rows.some((row) => downloadPrecisionValue(row && row.precision) === 'native')
  ) return 'native'
  return ''
}
function validPositiveBytes(value) {
  return Number.isSafeInteger(value) && value > 0
}
function validSiteDownloadUrl(rawUrl, year) {
  if (typeof rawUrl !== 'string') return false
  const text = rawUrl.trim()
  if (!text.startsWith('/api/download?') || text.startsWith('//')) return false
  let parsed
  try {
    parsed = new URL(text, 'https://example.invalid')
  } catch {
    return false
  }
  if (parsed.origin !== 'https://example.invalid' || parsed.pathname !== '/api/download' || parsed.hash) return false
  if (String(parsed.searchParams.get('year')) !== String(year)) return false
  const format = parsed.searchParams.get('format')
  if (format !== null && format !== '' && format !== 'gpkg') return false
  for (const key of parsed.searchParams.keys()) {
    if (key !== 'year' && key !== 'format') return false
  }
  return true
}
// 当前 /api/files 行把整年 GPKG 放在顶层 bytes/url，formats 只含 shp/kml/geojson。
// 同步兼容旧行显式提供的合法 formats.gpkg；缺失或错误元数据绝不合成可用格式。
function directGpkgMeta(raw, year) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  if (validPositiveBytes(raw.bytes) && validSiteDownloadUrl(raw.url, year)) {
    return { size: raw.bytes, url: raw.url }
  }
  const legacy = raw.formats && typeof raw.formats === 'object' && !Array.isArray(raw.formats)
    ? raw.formats.gpkg
    : null
  if (!legacy || typeof legacy !== 'object' || Array.isArray(legacy)) return null
  if (!validPositiveBytes(legacy.size)) return null
  if (typeof raw.url === 'string' && raw.url.trim() && !validSiteDownloadUrl(raw.url, year)) return null
  if (legacy.url != null && legacy.url !== '' && !validSiteDownloadUrl(legacy.url, year)) return null
  return { size: legacy.size, url: typeof legacy.url === 'string' ? legacy.url : '' }
}
// 与 Downloads 使用同一 /api/files 年度合同：仅接受明确标注原精度的清单，
// 年份范围来自 scope.availableYears（缺省时取实际返回的文件年份），链接只对
// 当前年真实存在的格式开放；加载、错误或未开放年份不猜链接。
async function loadDownloadContract(timeoutMs = DOWNLOAD_TIMEOUT_MS) {
  const seq = ++downloadSeq
  downloadCtrl?.abort()
  if (downloadTimer) clearTimeout(downloadTimer)
  const controller = new AbortController()
  downloadCtrl = controller
  let timedOut = false
  const timer = setTimeout(() => {
    if (downloadCtrl !== controller) return
    timedOut = true
    controller.abort()
  }, timeoutMs)
  downloadTimer = timer
  downloadState.value = 'loading'
  downloadInfo.value = null
  downloadError.value = ''
  try {
    const response = await fetch('/api/files', {
      cache: 'no-store',
      headers: { Accept: 'application/json' },
      signal: controller.signal
    })
    if (!response.ok) throw new Error(`HTTP ${response.status}`)
    const payload = await response.json()
    if (!payload || !Array.isArray(payload.files)) throw new Error('文件清单格式不正确')
    let scopeYears = null
    if (payload.scope !== undefined) {
      if (!payload.scope || !Array.isArray(payload.scope.availableYears)) throw new Error('下载范围格式不正确')
      scopeYears = normalizeDownloadYears(payload.scope.availableYears)
    }
    const headerPrecision = response.headers && typeof response.headers.get === 'function'
      ? response.headers.get('X-CTAmap-Precision')
      : ''
    if (detectDownloadPrecision(payload, headerPrecision) !== 'native') throw new Error('下载清单未标注原始精度')
    const byYear = new Map()
    for (const raw of payload.files) {
      const fileYear = Number(raw && raw.year)
      if (!Number.isInteger(fileYear) || fileYear < 1949 || fileYear > 2026) continue
      const rawFormats = raw && raw.formats && typeof raw.formats === 'object' && !Array.isArray(raw.formats)
        ? raw.formats
        : {}
      const formats = {}
      for (const key of ['shp', 'kml', 'geojson']) {
        const meta = rawFormats[key]
        if (meta && typeof meta === 'object' && !Array.isArray(meta)) formats[key] = meta
      }
      const wholeFormats = raw && raw.whole && raw.whole.formats && typeof raw.whole.formats === 'object' && !Array.isArray(raw.whole.formats)
        ? raw.whole.formats
        : null
      for (const key of ['shp', 'kml', 'geojson']) {
        const meta = wholeFormats && wholeFormats[key]
        if (meta && typeof meta === 'object' && !Array.isArray(meta) && validPositiveBytes(meta.size)) {
          formats[key] = { ...(formats[key] || {}), size: meta.size, sha256: typeof meta.sha256 === 'string' ? meta.sha256 : '' }
        }
      }
      const gpkg = directGpkgMeta(raw, fileYear)
      if (gpkg) formats.gpkg = gpkg
      const rawWholeLayers = raw && raw.whole && Array.isArray(raw.whole.layers)
        ? raw.whole.layers.filter((code) => typeof code === 'string')
        : null
      byYear.set(fileYear, { year: fileYear, formats, layers: rawWholeLayers })
    }
    const availableYears = scopeYears !== null
      ? scopeYears
      : [...byYear.keys()].sort((a, b) => a - b)
    if (seq !== downloadSeq) return
    downloadInfo.value = { availableYears, files: byYear }
    downloadState.value = 'ready'
  } catch (caught) {
    if (seq !== downloadSeq) return
    if (isAbort(caught) && !timedOut) return
    downloadError.value = timedOut
      ? '下载信息读取超时，请稍后重试'
      : '下载信息暂不可用，请稍后重试'
    downloadState.value = 'error'
  } finally {
    clearTimeout(timer)
    if (downloadTimer === timer) downloadTimer = null
  }
}
const downloadYears = computed(() => downloadInfo.value?.availableYears || [])
const currentDownloadLayers = computed(() => currentDownloadFile.value?.layers || null)
function selectDownloadYear(value) {
  const next = Number(value)
  if (!downloadYears.value.includes(next)) return
  year.value = next
}
const downloadYearAvailable = computed(() => downloadState.value === 'ready' && downloadYears.value.includes(Number(year.value)))
const currentDownloadFile = computed(() => {
  if (!downloadYearAvailable.value) return null
  const row = downloadInfo.value?.files?.get(Number(year.value))
  return row && row.year === Number(year.value) ? row : null
})
const DOWNLOAD_FORMATS = ['gpkg', 'shp', 'kml', 'geojson']
const downloadAvailableFormats = computed(() => {
  const row = currentDownloadFile.value
  if (!row) return []
  return DOWNLOAD_FORMATS.filter((key) => {
    const meta = row.formats && row.formats[key]
    return meta && typeof meta === 'object' && !Array.isArray(meta) && validPositiveBytes(meta.size)
  })
})
watch(downloadAvailableFormats, (formats) => {
  if (!formats.length) return
  if (!formats.includes(format.value)) format.value = formats.includes('gpkg') ? 'gpkg' : formats[0]
}, { immediate: true, flush: 'sync' })
const currentFormatMeta = computed(() => {
  const row = currentDownloadFile.value
  if (!row) return null
  const meta = row.formats && row.formats[format.value]
  return meta && typeof meta === 'object' && !Array.isArray(meta) ? meta : null
})
const downloadUrl = computed(() => {
  if (!currentDownloadFile.value || !currentFormatMeta.value) return ''
  return `/api/download?${new URLSearchParams({ year: String(year.value), format: format.value })}`
})
const downloadStatusText = computed(() => {
  if (downloadState.value === 'loading') return '正在读取可下载范围…'
  if (downloadState.value === 'error') return downloadError.value || '下载信息暂不可用，请稍后重试'
  if (!downloadInfo.value) return '下载信息暂不可用'
  if (!downloadYearAvailable.value) {
    const years = downloadYears.value
    if (years.length) return `${year.value} 年数据暂未开放下载；当前可下载年份：${formatYearRanges(years)}`
    return '当前暂无可下载年份'
  }
  if (!currentDownloadFile.value) return `${year.value} 年下载信息未就绪`
  if (!currentFormatMeta.value) {
    const label = FORMAT_LABELS[format.value] || format.value
    return `${year.value} 年暂未提供 ${label} 格式下载`
  }
  return ''
})
/* ---------- 首屏静态概览（/home/map/{year}.json） ---------- */
const HOME_MAP_CACHE_MAX = 3
const homeMapCache = new Map()
const homeMapPrefetchInFlight = new Set()
const homeMapPrefetchControllers = new Set()
function cachedHomeMap(value) {
  const key = String(Number(value))
  const cached = homeMapCache.get(key)
  return cached && Array.isArray(cached.features) && cached.features.length ? cached : null
}
function canPrefetchHomeMap() {
  if (typeof navigator !== 'undefined') {
    const connection = navigator && navigator.connection
    if (connection && (connection.saveData || connection.effectiveType === 'slow-2g' || connection.effectiveType === '2g')) return false
  }
  if (typeof document !== 'undefined' && document && document.visibilityState === 'hidden') return false
  return true
}
function isDrawableHomeMapProvince(province) {
  return Boolean(province && typeof province.path === 'string' && province.path.length > 2
    && Array.isArray(province.bbox) && province.bbox.length === 4 && province.bbox.every(Number.isFinite))
}
function buildHomeMapFeatures(doc) {
  const provinces = Array.isArray(doc?.provinces) ? doc.provinces : []
  return provinces
    .filter(province => isDrawableHomeMapProvince(province) && !carrier.test(String(province.name || '')))
    .map((province, index) => ({
      id: String(province.code || `${index}-${index}`),
      name: String(province.name || '未命名'),
      code: String(province.code || ''),
      path: province.path,
      bounds: province.bbox.map(Number),
      dots: Array.isArray(province.dots)
        ? province.dots.filter(point => Array.isArray(point) && point.length === 2 && point.every(Number.isFinite))
        : [],
      color: colors[index % colors.length]
    }))
}
async function fetchStaticHomeMap(value, signal) {
  const key = String(Number(value))
  const cached = cachedHomeMap(value)
  if (cached) return cached
  const response = await fetch(`${HOME_MAP_BASE}/${key}.json`, {
    signal,
    credentials: 'same-origin',
    cache: 'default',
    headers: { Accept: 'application/json' }
  })
  if (!response.ok) throw new Error(`HTTP ${response.status}`)
  const doc = await response.json()
  if (!doc || typeof doc !== 'object' || !Array.isArray(doc.provinces)) throw new Error('数据格式错误')
  if (Number(doc.year) !== Number(value)) throw new Error('年份不一致')
  const result = {
    features: buildHomeMapFeatures(doc),
    outline: typeof doc.outline === 'string' ? doc.outline : '',
    // 静态图表使用固定共享 viewBox；直接作为地图范围，年份切换不跳动。
    frame: [0, 0, HOME_MAP_VIEW_W, HOME_MAP_FRAME.viewH]
  }
  if (result.features.length) {
    homeMapCache.set(key, result)
    while (homeMapCache.size > HOME_MAP_CACHE_MAX) homeMapCache.delete(homeMapCache.keys().next().value)
  }
  return result
}
function notifyFirstGeometry() {
  if (features.value.length && !firstGeometryNotified) {
    firstGeometryNotified = true
    if (typeof window !== 'undefined' && typeof CustomEvent === 'function' && typeof window.dispatchEvent === 'function') {
      window.dispatchEvent(new CustomEvent('ctamap:first-geometry'))
    }
  }
}
// 首屏出图后空闲预热相邻年份静态图（每份 ~60–90KB），拖动时间轴时命中缓存即秒开。
let homeMapPrefetchScheduled = false
function scheduleHomeMapPrefetch(value) {
  if (homeMapPrefetchScheduled) return
  // 省流、弱网或页面不可见时不预热；正常场景只预热相邻真实年份，不重复请求在途目标。
  if (!canPrefetchHomeMap()) return
  homeMapPrefetchScheduled = true
  const targets = [Number(value) - 1, Number(value) + 1]
    .filter((candidate) => Number.isInteger(candidate) && candidate >= 1949 && candidate <= 2026)
    .map((candidate) => String(candidate))
    .filter((candidate) => !homeMapCache.has(candidate) && !homeMapPrefetchInFlight.has(candidate))
  if (!targets.length) {
    homeMapPrefetchScheduled = false
    return
  }
  const run = () => {
    homeMapPrefetchScheduled = false
    for (const target of targets) {
      if (cachedHomeMap(target) || homeMapPrefetchInFlight.has(target)) continue
      homeMapPrefetchInFlight.add(target)
      const controller = typeof AbortController === 'function' ? new AbortController() : null
      if (controller) homeMapPrefetchControllers.add(controller)
      const init = {
        credentials: 'same-origin',
        cache: 'default',
        headers: { Accept: 'application/json' },
        priority: 'low'
      }
      if (controller) init.signal = controller.signal
      fetch(`${HOME_MAP_BASE}/${target}.json`, init)
        .then((response) => (response.ok ? response.json() : null))
        .then((doc) => {
          if (!doc || Number(doc.year) !== Number(target) || !Array.isArray(doc.provinces)) return
          const cached = {
            features: buildHomeMapFeatures(doc),
            outline: typeof doc.outline === 'string' ? doc.outline : '',
            frame: [0, 0, HOME_MAP_VIEW_W, HOME_MAP_FRAME.viewH]
          }
          if (!cached.features.length) return
          homeMapCache.set(String(target), cached)
          while (homeMapCache.size > HOME_MAP_CACHE_MAX) homeMapCache.delete(homeMapCache.keys().next().value)
        })
        .catch(() => { /* 预热失败或卸载中止不影响当前年份 */ })
        .finally(() => {
          homeMapPrefetchInFlight.delete(target)
          if (controller) homeMapPrefetchControllers.delete(controller)
        })
    }
  }
  if (typeof requestIdleCallback === 'function') requestIdleCallback(run, { timeout: 2500 })
  else setTimeout(run, 700)
}
async function loadYear(value, timeoutMs = FEATURES_TIMEOUT_MS) {
  const id = ++requestId
  requestFeatureRoot = ''
  requestFeatureUnverified = false
  requestStatsRoot = ''
  statsCtrl?.abort()
  statsCtrl = null
  featureCtrl?.abort()
  featureCtrl = null
  if (featureTimer) {
    clearTimeout(featureTimer)
    featureTimer = null
  }
  stats.value = null
  statsLoading.value = true
  statsError.value = false
  loading.value = true
  error.value = ''
  active.value = null
  // 预热/缓存命中：同步替换为缓存几何，不进入 140ms 冷启动防抖，也避免先清空上一帧。
  const cachedStatic = cachedHomeMap(value)
  if (cachedStatic) {
    features.value = cachedStatic.features
    homeMapFrame.value = cachedStatic.frame
    outlinePath.value = typeof cachedStatic.outline === 'string' ? cachedStatic.outline : ''
    statsLoading.value = false
    loading.value = false
    notifyFirstGeometry()
    scheduleHomeMapPrefetch(value)
    return
  }
  const controller = new AbortController()
  featureCtrl = controller
  let timedOut = false
  const timer = setTimeout(() => {
    if (featureCtrl !== controller) return
    timedOut = true
    controller.abort()
  }, timeoutMs)
  featureTimer = timer
  // 首屏静态概览不需要 native 统计：成功时不发 worker 请求，直接出图。
  // 只有回退 /api/features 时才启动统计（用于根版本校验与原有统计契约）。
  features.value = []
  homeMapFrame.value = null
  outlinePath.value = ''
  // 1) 首屏优先用 Pages 静态概览：几百 KB 内、无 worker、无根版本；成功即出图。
  let staticApplied = false
  try {
    const staticMap = await fetchStaticHomeMap(value, controller.signal)
    if (id !== requestId) return
    if (staticMap && staticMap.features.length) {
      features.value = staticMap.features
      homeMapFrame.value = staticMap.frame
      outlinePath.value = typeof staticMap.outline === 'string' ? staticMap.outline : ''
      statsLoading.value = false
      error.value = ''
      staticApplied = true
      notifyFirstGeometry()
      scheduleHomeMapPrefetch(value)
    }
  } catch (caught) {
    if (id !== requestId) return
    // 取消（切年/卸载）静默返回；超时或请求失败则回退到现有 native 流程。
    if (isAbort(caught) && !timedOut) return
  }
  if (staticApplied) {
    clearTimeout(timer)
    if (featureTimer === timer) featureTimer = null
    if (id === requestId) loading.value = false
    return
  }
  if (timedOut || controller.signal.aborted) {
    clearTimeout(timer)
    if (featureTimer === timer) featureTimer = null
    if (id === requestId) {
      statsLoading.value = false
      loading.value = false
      error.value = '地图暂时无法加载，请稍后重试。'
    }
    return
  }
  // 2) 静态文件缺失或不可用时回退原有 /api/features 精确流程（含根版本校验）。
  const statsController = new AbortController()
  statsCtrl = statsController
  const statsPromise = loadNativeStats(value, id, statsController.signal)
  try {
    // 同一年份再次进入时先由统计响应的 rootVersion 确认根是否已切换；
    // 新根会清空旧几何缓存，绝不把旧根缓存画在新根下。
    const hasCachedYear = [...cache.keys()].some((key) => key.endsWith(`|${value}`))
    if (hasCachedYear) {
      const root = await statsPromise
      if (id !== requestId) return
      if (!root) cache.clear()
    }
    let data = cache.get(featureCacheKey(value))
    let responseRoot = ''
    if (!data) {
      const response = await fetch(`/api/features?year=${value}&level=province&province=all`, { signal: controller.signal })
      if (!response.ok) throw new Error(`HTTP ${response.status}`)
      const collection = await response.json()
      if (collection.type !== 'FeatureCollection' || !Array.isArray(collection.features)) throw new Error('数据格式错误')
      // 旧年份请求在 await 后才返回：不得清理/改写当前选择的新根缓存。
      if (id !== requestId) return
      const rawHeaderRoot = response.headers && typeof response.headers.get === 'function'
        ? response.headers.get('X-CTAmap-Root-Version')
        : ''
      const bodyRoot = typeof collection.rootVersion === 'string' ? collection.rootVersion.trim() : ''
      const headerRoot = typeof rawHeaderRoot === 'string' ? rawHeaderRoot.trim() : ''
      if (bodyRoot && headerRoot && bodyRoot !== headerRoot) {
        // 头体根声明冲突：fail closed，不绑定任何根、不写几何缓存、不显示该几何。
        requestFeatureRoot = ''
        requestFeatureUnverified = true
        activeRootVersion = ''
        cache.clear()
        stats.value = null
        statsError.value = true
        throw new Error('响应头与响应体 rootVersion 不一致')
      }
      responseRoot = bodyRoot || headerRoot
      if (responseRoot && requestStatsRoot && responseRoot !== requestStatsRoot) {
        // 同一请求中统计已先提交根（例如切根后的 B），迟到要素响应仍是旧根 A：
        // 两个根声明冲突时 fail closed，丢弃旧几何且不保留冲突根/缓存。
        requestFeatureRoot = ''
        requestFeatureUnverified = false
        activeRootVersion = ''
        cache.clear()
        stats.value = null
        statsError.value = true
        throw new Error('地图数据版本与当前统计根不一致，已丢弃旧版本结果，请重试')
      }
      if (responseRoot) {
        requestFeatureRoot = responseRoot
        syncFeatureCacheRoot(responseRoot)
        invalidateMismatchedStats(responseRoot)
      } else {
        // 几何响应缺少 rootVersion：不贴旧根、不写入旧根缓存。
        requestFeatureRoot = ''
        requestFeatureUnverified = true
        activeRootVersion = ''
        cache.clear()
      }
      data = collection.features
        .filter(f => f.geometry && !f.properties?.identity?.isCarrier && !carrier.test(f.properties?.name || ''))
        .map((f, i) => {
          const bounds = [Infinity, Infinity, -Infinity, -Infinity]
          const path = geometryPath(f.geometry, bounds)
          // 实绘数只数真正可绘制的面几何：空坐标、非面类型或无效范围不进入地图与计数。
          if (!path || !bounds.every(Number.isFinite)) return null
          return {
            id: f.properties?.featureId || `${f.properties?.code || i}-${i}`,
            name: f.properties?.name || '未命名', code: f.properties?.code || f.properties?.provinceCode || '',
            path, bounds, color: colors[i % colors.length]
          }
        })
        .filter(Boolean)
      if (responseRoot) cache.set(featureCacheKey(value, responseRoot), data)
    }
    // 缓存命中时也要以当前请求的已提交/已核根校验统计，避免迟到 stats(A) 贴到 B 几何上。
    const committedRoot = requestFeatureRoot || activeRootVersion || responseRoot
    if (committedRoot && stats.value && String(stats.value.rootVersion || '').trim() !== committedRoot) {
      stats.value = null
      statsError.value = true
    }
    if (id === requestId) {
      features.value = data
      if (features.value.length) notifyFirstGeometry()
    }
  } catch (e) {
    if (id !== requestId) return
    if (isAbort(e) && !timedOut) return
    error.value = '地图暂时无法加载，请稍后重试。'
  } finally {
    clearTimeout(timer)
    if (featureTimer === timer) featureTimer = null
    if (id === requestId) loading.value = false
  }
}
onMounted(() => {
  loadYear(year.value)
  loadDownloadContract()
  scheduleUnitSummaryIdle()
})
function resetYearViewState() {
  ++requestId
  statsCtrl?.abort()
  statsCtrl = null
  featureCtrl?.abort()
  featureCtrl = null
  if (featureTimer) {
    clearTimeout(featureTimer)
    featureTimer = null
  }
  stats.value = null
  statsLoading.value = true
  statsError.value = false
  loading.value = true
  error.value = ''
  active.value = null
  features.value = []
  homeMapFrame.value = null
  outlinePath.value = ''
}
watch(year, (value, _, onCleanup) => {
  // 缓存命中直接切年：loadYear 同步应用缓存并中止旧请求，取消 140ms 等待。
  if (cachedHomeMap(value)) {
    loadYear(value)
    return
  }
  // 冷请求保留 140ms 防抖；旧请求在此中止、待定销毁，避免切年串图。
  resetYearViewState()
  const timer = setTimeout(() => loadYear(value), 140)
  onCleanup(() => clearTimeout(timer))
})
onBeforeUnmount(() => {
  statsCtrl?.abort()
  statsCtrl = null
  featureCtrl?.abort()
  featureCtrl = null
  if (featureTimer) {
    clearTimeout(featureTimer)
    featureTimer = null
  }
  for (const controller of homeMapPrefetchControllers) controller.abort()
  homeMapPrefetchControllers.clear()
  homeMapPrefetchInFlight.clear()
  downloadCtrl?.abort()
  downloadCtrl = null
  downloadSeq += 1
  requestId += 1
  if (downloadTimer) {
    clearTimeout(downloadTimer)
    downloadTimer = null
  }
})
</script>

<template>
  <div class="home">
    <div class="workspace">
      <aside class="hero-side" aria-label="年度地图导览">
        <div class="hero-copy">
          <h1 id="home-title"><span>中国历史</span><span>行政区划</span></h1>
          <p class="years">1949 <span>—</span> 2026</p>
        </div>

        <div class="hero-note" aria-live="polite">
          <span class="stats-label">{{ year }} 年单位统计</span>
          <div v-if="unitSummaryView.state === 'ready'" class="stats-ready">
            <div class="stats-values" role="group" aria-label="省级、地级、县级单位数">
              <span class="stat"><b>{{ formatUnitCount(unitSummaryLevels.province) }}</b><span class="stat__label">省级</span></span>
              <span class="stat"><b>{{ formatUnitCount(unitSummaryLevels.prefecture) }}</b><span class="stat__label">地级</span></span>
              <span class="stat"><b>{{ formatUnitCount(unitSummaryLevels.county) }}</b><span class="stat__label">县级</span></span>
            </div>
            <span v-if="unitSpecialTotal" class="stats-special">另特殊面 {{ formatUnitCount(unitSpecialTotal) }} 个，不计入行政单位</span>
          </div>
          <span v-else-if="unitSummaryView.state === 'loading'" class="stats-state">统计读取中…</span>
          <span v-else-if="unitSummaryView.state === 'unavailable'" class="stats-state">统计暂不可用 <button type="button" class="stats-retry" @click="retryUnitSummary">重试</button></span>
          <span v-else class="stats-state">该年份暂无单位统计</span>
        </div>

        <div class="actions">
          <div class="explore-links" aria-label="地图与变更">
            <a :href="`/atlas/?year=${year}`">查看地图 <span aria-hidden="true">→</span></a>
            <a :href="`/changes/?year=${year}`">区划变更 <span aria-hidden="true">→</span></a>
          </div>
          <div class="download-controls">
            <AnnualFormat
              v-if="downloadYearAvailable && downloadAvailableFormats.length"
              v-model="format"
              :available="downloadAvailableFormats"
              :layers="currentDownloadLayers"
            />
            <a v-if="downloadUrl" class="primary" :href="downloadUrl">下载 {{ year }} 年数据 <span aria-hidden="true">↓</span></a>
            <button v-else type="button" class="primary" disabled>下载 {{ year }} 年数据</button>
            <p v-if="downloadStatusText" class="download-note" role="status">{{ downloadStatusText }}<button v-if="downloadState === 'error'" type="button" class="download-retry" @click="loadDownloadContract()">重试</button></p>
            <details v-if="downloadYears.length" class="download-more">
              <summary>
                <span>下载年份</span>
                <small>{{ downloadYears.length }} 个可选</small>
              </summary>
              <div v-if="downloadYears.length" class="download-years" role="group" aria-label="当前可下载年份">
                <span class="download-years-label">当前可下载年份</span>
                <div class="download-years-list">
                  <button
                    v-for="availableYear in downloadYears"
                    :key="availableYear"
                    type="button"
                    class="download-year"
                    :class="{ selected: Number(year) === availableYear }"
                    :aria-pressed="Number(year) === availableYear ? 'true' : 'false'"
                    @click="selectDownloadYear(availableYear)"
                  >{{ availableYear }}</button>
                </div>
              </div>
            </details>
          </div>
        </div>
      </aside>

      <div class="map-column">
        <div class="map-panel">
          <div class="map-top">
            <div class="map-heading"><strong>{{ year }}</strong><span>年 · 省级区划</span></div>
            <div class="map-meta" aria-hidden="true">
              <span class="map-meta__dot"></span>
              <span>全国</span>
              <span v-if="count">· {{ count }} 个省级单元</span>
            </div>
          </div>
          <div class="map-frame" :aria-busy="loading">
            <svg :viewBox="mapViewBox" preserveAspectRatio="xMidYMid meet" role="img" :aria-label="maritimePathList.length ? `${year}年中国省级行政区划地图，含十段线现代参考` : `${year}年中国省级行政区划地图`">
              <g class="graticule" aria-hidden="true" pointer-events="none">
                <path v-for="(gridPath, index) in graticulePaths" :key="`grid-${index}`" :d="gridPath" />
              </g>
              <path v-if="outlinePath" class="outline" :d="outlinePath" fill="none" stroke="#c3d5cd" stroke-width="1" fill-rule="evenodd" vector-effect="non-scaling-stroke" aria-hidden="true" pointer-events="none" />
              <g class="provinces">
                <path
                  v-for="province in features"
                  :key="province.id"
                  :d="province.path"
                  :fill="province.color"
                  fill-rule="evenodd"
                  tabindex="0"
                  role="link"
                  :aria-label="`${province.name} ${province.code}，查看该省年度地图`"
                  @mouseenter="active = province"
                  @mouseleave="active = null"
                  @focus="active = province"
                  @blur="active = null"
                  @click="openProvince(province)"
                  @keydown.enter.prevent="openProvince(province)"
                  @keydown.space.prevent="openProvince(province)"
                ><title>{{ province.name }} · {{ province.code }}</title></path>
              </g>
              <g v-if="islandDots.length" class="islands" aria-hidden="true" pointer-events="none">
                <circle v-for="(dot, index) in islandDots" :key="`island-${index}`" :cx="dot[0]" :cy="dot[1]" r="1.5" fill="#6b9e9b" />
              </g>
              <g v-if="maritimePathList.length" class="maritime-layer" aria-hidden="true" pointer-events="none">
                <path v-for="(maritimePath, index) in maritimePathList" :key="`maritime-${index}`" :d="maritimePath" fill="none" stroke="#162b2b" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" vector-effect="non-scaling-stroke" pointer-events="none" />
              </g>
            </svg>
            <div v-if="loading" class="map-status">正在读取 {{ year }} 年地图…</div>
            <div v-else-if="error" class="map-status error" role="alert">{{ error }} <button @click="loadYear(year)">重试</button></div>
            <div v-else-if="!count" class="map-status">该年份暂无省级地图数据</div>
            <div v-if="active" class="map-tooltip"><strong>{{ active.name }}</strong><span>{{ active.code }}</span></div>
          </div>
          <div class="map-caption"><span>数据来源：CTAmap<template v-if="maritimePathList.length"> · 十段线仅作现代参考</template></span></div>
        </div>

        <section class="timeline" aria-labelledby="timeline-title">
          <div class="timeline-head">
            <div class="timeline-title">
              <h2 id="timeline-title">时间轴</h2>
              <p>拖动选择年份</p>
            </div>
            <div class="timeline-status">
              <div class="year-display" aria-live="polite">
                <strong>{{ year }}</strong><span>年</span><i aria-hidden="true"></i>
                <span v-if="loading" class="year-state">读取中</span>
                <span v-else-if="error" class="year-state">数据不可用</span>
                <span v-else>全国 <b>{{ formatUnitCount(unitSummaryLevels.province) }}</b> 个省级单位</span>
              </div>
              <form class="year-jump" @submit.prevent="submitYearJump">
                <label class="year-jump__label" for="home-year-jump">跳转年份</label>
                <input
                  id="home-year-jump"
                  ref="jumpYearInput"
                  class="year-jump__input"
                  type="number"
                  inputmode="numeric"
                  :min="HOME_YEAR_MIN"
                  :max="HOME_YEAR_MAX"
                  step="1"
                  :value="year"
                  :aria-invalid="jumpInvalid ? 'true' : 'false'"
                  aria-describedby="home-year-jump-hint"
                  @input="onYearJumpInput"
                />
                <button type="submit" class="year-jump__btn">跳转</button>
                <span id="home-year-jump-hint" class="year-jump__hint">可输入 1949 至 2026</span>
              </form>
            </div>
          </div>
          <div class="timeline-track">
            <button
              type="button"
              class="year-step"
              aria-label="上一年"
              title="上一年"
              :disabled="year <= HOME_YEAR_MIN"
              @click="stepHomeYear(-1)"
            ><span aria-hidden="true">‹</span></button>
            <div class="range-wrap">
              <input v-model.number="year" type="range" :min="HOME_YEAR_MIN" :max="HOME_YEAR_MAX" step="1" aria-label="选择地图年份" :style="{ '--progress': progress }">
              <div class="ticks">
                <button
                  v-for="tick in ticks"
                  :key="tick"
                  type="button"
                  :class="{ selected: year === tick }"
                  :style="{ left: `${yearPercent(tick)}%` }"
                  :aria-pressed="year === tick ? 'true' : 'false'"
                  @click="setHomeYear(tick)"
                >{{ tick }}</button>
              </div>
            </div>
            <button
              type="button"
              class="year-step"
              aria-label="下一年"
              title="下一年"
              :disabled="year >= HOME_YEAR_MAX"
              @click="stepHomeYear(1)"
            ><span aria-hidden="true">›</span></button>
          </div>
        </section>
      </div>
    </div>

    <nav class="more-links" aria-label="更多入口">
      <span>更多</span>
      <a :href="`/compare/?year=2018&to=2019&province=370000&level=prefecture`">双年对照</a>
      <a :href="`/edit/?year=${year}`">协作修订</a>
      <a href="/guide/">使用文档</a>
    </nav>
  </div>
</template>

<style scoped>
.home{
  --home-ink:var(--ink, #142f40);
  --home-ink-soft:var(--ink-soft, #3c5766);
  --home-ink-muted:var(--ink-muted, #566b74);
  --home-paper:var(--paper, #faf9f5);
  --home-paper-raised:#fffdf9;
  --home-teal:var(--teal, #087f78);
  --home-teal-deep:var(--teal-deep, #05635e);
  --home-cinnabar:#a3432f;
  --home-line:rgba(60,87,102,.14);
  --home-line-strong:rgba(60,87,102,.28);
  --home-radius-sm:var(--radius-sm);
  --home-radius-md:var(--radius-md);
  --home-radius-lg:var(--radius-lg);
  --home-radius-pill:var(--radius-pill);
  --home-font-sans:var(--font-sans);
  --home-font-serif:var(--font-serif);
  width:100%;max-width:1400px;margin:0 auto;padding:0 32px;
  font-family:var(--home-font-sans);line-height:1.6;color:var(--home-ink);
}
.home a:focus-visible,.home button:focus-visible,.home input:focus-visible,.home summary:focus-visible{outline:2px solid var(--home-teal);outline-offset:2px}
.workspace{display:grid;grid-template-columns:minmax(264px,288px) minmax(0,1fr);column-gap:34px;align-items:start;padding:6px 0 0}
.hero-side{display:flex;flex-direction:column;gap:22px;min-width:0;padding-top:8px}

.hero-copy{padding-top:4px}
.hero-copy::before{content:"";display:block;width:38px;height:2px;margin-bottom:18px;background:var(--home-cinnabar);opacity:.88}
.hero-copy h1{max-width:300px;font-family:var(--home-font-serif);font-size:clamp(38px,3.55vw,54px);font-weight:700;line-height:1.15;letter-spacing:.02em;color:var(--home-ink);margin:0}
.hero-copy h1 span{display:block;white-space:nowrap}
.years{margin-top:12px;font-family:var(--home-font-sans);font-size:15px;font-weight:600;letter-spacing:.08em;color:var(--home-teal-deep);font-variant-numeric:tabular-nums}
.years span{color:#a7b6b3;margin:0 4px}

.hero-note{display:grid;gap:7px;padding-top:16px;border-top:1px solid var(--home-line);color:var(--home-ink-muted);font-size:12px;line-height:1.5}
.hero-note .stats-label{font-weight:600;letter-spacing:.04em;color:var(--home-ink-soft);white-space:nowrap}
.stats-ready{display:grid;gap:7px;min-width:0}
.stats-values{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:0;min-width:0}
.stat{display:flex;flex-direction:column;gap:3px;min-width:0;padding:0 11px;border-left:1px solid var(--home-line)}
.stat:first-child{padding-left:0;border-left:0}
.stat b{font-family:var(--home-font-serif);font-size:22px;font-weight:700;line-height:1.1;color:var(--home-ink);font-variant-numeric:tabular-nums}
.stat__label{font-size:11px;color:var(--home-ink-muted);letter-spacing:.04em;line-height:1.4}
.hero-note .stats-special{color:var(--home-ink-muted);font-size:11px;line-height:1.5}
.hero-note .stats-state{color:var(--home-ink-muted)}
.hero-note .stats-retry{margin-left:4px;border:0;background:none;color:var(--home-teal-deep);font:inherit;font-weight:600;text-decoration:underline;cursor:pointer;padding:0}

.actions{display:grid;gap:11px}
.explore-links{display:grid;grid-template-columns:1.05fr .95fr;gap:8px}
.explore-links a{display:inline-flex;align-items:center;justify-content:center;gap:7px;min-height:46px;padding:0 12px;border-radius:var(--home-radius-md);font-family:var(--home-font-sans);font-size:14px;font-weight:600;line-height:1.4;text-decoration:none;white-space:nowrap;transition:background-color .16s ease,color .16s ease,border-color .16s ease}
.explore-links a:first-child{background:var(--home-teal-deep);color:#fff}
.explore-links a:first-child:hover{background:#044f4b}
.explore-links a:last-child{border:1px solid var(--home-line-strong);background:transparent;color:var(--home-ink)}
.explore-links a:last-child:hover{border-color:var(--home-teal-deep);color:var(--home-teal-deep);background:rgba(8,127,120,.05)}
.explore-links a span{font-size:15px;line-height:1}
.download-controls{display:grid;gap:8px;min-width:0}
.download-controls :deep(.annual-format){margin:0}
.download-controls :deep(.annual-format legend){margin-bottom:6px;color:var(--home-ink-muted);font-size:11px;font-weight:600;letter-spacing:.04em}
.download-controls :deep(.annual-format__options){gap:6px}
.download-controls :deep(.annual-format label){padding:5px 9px;border:1px solid var(--home-line-strong);border-radius:var(--home-radius-pill);color:var(--home-ink-soft);font-size:12px;line-height:1.3}
.download-controls :deep(.annual-format label.is-selected){border-color:var(--home-teal-deep);background:rgba(8,127,120,.08);color:var(--home-teal-deep)}
.download-controls :deep(.annual-format p){margin:6px 0 0;color:var(--home-ink-muted);font-size:11px;line-height:1.5}
.download-controls button.primary,.download-controls a.primary{display:inline-flex;align-items:center;justify-content:center;gap:8px;min-height:46px;padding:0 12px;border:0;border-radius:var(--home-radius-md);font-family:var(--home-font-sans);font-size:14px;font-weight:600;line-height:1.4;white-space:nowrap;text-decoration:none;cursor:pointer}
.download-controls button.primary:disabled{opacity:.55;cursor:not-allowed;box-shadow:none}
.download-controls .download-note{margin:0;color:var(--home-ink-muted);font-size:11.5px;line-height:1.55}
.download-controls .download-retry{margin-left:6px;border:0;background:none;color:var(--home-teal-deep);font:inherit;font-weight:600;text-decoration:underline;cursor:pointer;padding:0}
.download-controls .primary{background:var(--home-ink);color:#fff}
.download-controls .primary:hover{background:var(--home-teal-deep);color:#fff}
.download-more{border-top:1px solid var(--home-line);padding-top:8px}
.download-more summary{display:flex;align-items:center;justify-content:space-between;gap:8px;min-height:30px;border-radius:var(--home-radius-sm);color:var(--home-ink-soft);font-size:12px;font-weight:600;cursor:pointer;list-style:none}
.download-more summary::-webkit-details-marker{display:none}
.download-more summary::after{content:"+";margin-left:auto;color:var(--home-teal-deep);font-size:15px;font-weight:600;line-height:1}
.download-more[open] summary::after{content:"–"}
.download-more summary small{font-size:11px;font-weight:400;color:var(--home-ink-muted);white-space:nowrap}
.download-years{display:grid;gap:6px;min-width:0;padding-top:4px}
.download-years-label{color:var(--home-ink-muted);font-size:11px;line-height:1.4}
.download-years-list{display:flex;flex-wrap:wrap;gap:6px;max-height:none;overflow:visible;padding:0}
.download-year{min-width:44px;min-height:30px;padding:5px 8px;border:1px solid var(--home-line-strong);border-radius:var(--home-radius-pill);background:transparent;color:var(--home-ink-soft);font-family:var(--home-font-sans);font-size:12px;font-weight:600;line-height:1;font-variant-numeric:tabular-nums;cursor:pointer;transition:background-color .16s ease,color .16s ease,border-color .16s ease}
.download-year:hover{border-color:var(--home-teal-deep);color:var(--home-teal-deep);background:rgba(8,127,120,.06)}
.download-year.selected{background:var(--home-teal-deep);border-color:var(--home-teal-deep);color:#fff}

.map-column{display:flex;flex-direction:column;min-width:0}
.map-panel{position:relative;display:flex;flex-direction:column;min-width:0;background:var(--home-paper-raised);border:1px solid var(--home-line);border-radius:18px;box-shadow:0 1px 2px rgba(20,47,64,.03),0 22px 48px -34px rgba(20,47,64,.2);overflow:hidden}
.map-top{position:absolute;top:0;left:0;right:0;z-index:6;display:flex;align-items:baseline;justify-content:space-between;gap:12px;padding:12px 18px 10px;pointer-events:none;background:linear-gradient(180deg,rgba(255,253,249,.92) 0%,rgba(255,253,249,0) 100%)}
.map-heading{display:flex;align-items:baseline;gap:6px;color:var(--home-ink-soft);font-size:13px;line-height:1.4;white-space:nowrap}
.map-heading strong{font-family:var(--home-font-sans);font-size:22px;font-weight:700;color:var(--home-ink);letter-spacing:-.01em;font-variant-numeric:tabular-nums}
.map-meta{display:flex;align-items:center;gap:6px;color:var(--home-ink-muted);font-size:11px;line-height:1.4;white-space:nowrap;letter-spacing:.03em}
.map-meta__dot{width:5px;height:5px;border-radius:50%;background:var(--home-cinnabar);flex:0 0 auto}
.map-frame{position:relative;margin:0;border-radius:0;background:radial-gradient(120% 95% at 58% 40%,#fbfdfb 0%,#f4f8f5 58%,#edf3ef 100%);overflow:hidden}
.map-frame svg{display:block;width:100%;height:auto;max-height:clamp(320px,calc(100vh - 188px),780px);max-height:clamp(320px,calc(100dvh - 188px),780px);aspect-ratio:1000 / 773.5}
.graticule path{fill:none;stroke:rgba(60,87,102,.13);stroke-width:.65;vector-effect:non-scaling-stroke}
.provinces path{stroke:rgba(255,253,249,.92);stroke-width:1.05;vector-effect:non-scaling-stroke;transition:fill .16s ease,filter .16s ease,stroke .16s ease;cursor:pointer}
.provinces path:hover{filter:brightness(.94) saturate(1.08);stroke:#fffdf9;stroke-width:1.35}
.provinces path:focus{outline:none}
.provinces path:focus-visible{stroke:var(--home-cinnabar);stroke-width:2;filter:brightness(.96)}
.islands,.islands circle{pointer-events:none}
.outline{pointer-events:none}
.maritime-layer,.maritime-layer path{pointer-events:none}
.maritime-layer path{fill:none;stroke:#162b2b;stroke-width:1.5;stroke-linecap:round;stroke-linejoin:round;vector-effect:non-scaling-stroke}
.map-status{position:absolute;inset:0;z-index:5;display:flex;align-items:center;justify-content:center;padding:24px;text-align:center;color:var(--home-ink-soft);font-size:14px;background:rgba(250,249,245,.82)}
.map-status.error{flex-direction:column;gap:8px}
.map-status button{border:0;background:none;color:var(--home-teal-deep);font:inherit;font-weight:600;text-decoration:underline;cursor:pointer}
.map-tooltip{position:absolute;left:16px;bottom:16px;z-index:7;padding:8px 12px;border-radius:var(--home-radius-md);background:var(--home-ink);color:#fff;box-shadow:0 8px 22px rgba(20,47,64,.22);pointer-events:none}
.map-tooltip strong{display:block;font-size:13px;font-weight:600;line-height:1.4}
.map-tooltip span{display:block;margin-top:1px;color:#bcd1ca;font-size:11px;line-height:1.4;font-variant-numeric:tabular-nums}
.map-caption{position:absolute;right:12px;bottom:10px;z-index:4;display:flex;justify-content:flex-end;gap:12px;padding:4px 8px;border-radius:6px;background:rgba(250,249,245,.82);color:var(--home-ink-muted);font-size:10.5px;line-height:1.4;pointer-events:none}

.timeline{margin-top:8px;padding:8px 2px 0;border-top:1px solid var(--home-line)}
.timeline-head{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px 14px}
.timeline-title{display:flex;align-items:baseline;gap:10px;min-width:0}
.timeline-title h2{display:inline-flex;align-items:center;gap:7px;font-family:var(--home-font-serif);font-size:16px;font-weight:700;line-height:1.35;letter-spacing:.02em;color:var(--home-ink);margin:0;white-space:nowrap}
.timeline-title h2::before{content:"";width:5px;height:5px;border-radius:50%;background:var(--home-cinnabar)}
.timeline-title p{font-size:12px;line-height:1.5;color:var(--home-ink-muted);margin:0}
.timeline-status{display:flex;align-items:center;flex-wrap:wrap;justify-content:flex-end;gap:5px 12px;min-width:0}
.year-display{display:flex;align-items:baseline;gap:5px;white-space:nowrap;color:var(--home-ink-soft);font-size:12px;line-height:1.4}
.year-display strong{font-family:var(--home-font-serif);font-size:26px;line-height:1;font-weight:700;letter-spacing:-.01em;color:var(--home-ink);font-variant-numeric:tabular-nums}
.year-display b{color:var(--home-ink);font-size:14px;font-weight:700;font-variant-numeric:tabular-nums}
.year-display i{width:1px;height:14px;background:var(--home-line-strong);margin:0 5px;align-self:center}
.year-display .year-state{color:var(--home-ink-muted)}
.year-jump{display:inline-flex;align-items:center;gap:5px;min-width:0}
.year-jump__label,.year-jump__hint{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.year-jump__input{width:62px;height:28px;padding:0 7px;border:1px solid var(--home-line-strong);border-radius:var(--home-radius-sm);background:rgba(255,255,255,.6);color:var(--home-ink);font:inherit;font-size:12px;font-variant-numeric:tabular-nums;appearance:textfield;-moz-appearance:textfield}
.year-jump__input::-webkit-outer-spin-button,.year-jump__input::-webkit-inner-spin-button{margin:0;-webkit-appearance:none}
.year-jump__input[aria-invalid="true"]{border-color:var(--state-danger-line,#b4544b)}
.year-jump__btn{height:28px;padding:0 9px;border:1px solid var(--home-line-strong);border-radius:var(--home-radius-sm);background:transparent;color:var(--home-ink-soft);font:inherit;font-size:12px;font-weight:600;cursor:pointer}
.year-jump__btn:hover{border-color:var(--home-teal-deep);color:var(--home-teal-deep)}
.timeline-track{display:flex;align-items:center;gap:10px;margin-top:4px}
.year-step{flex:0 0 auto;display:inline-flex;align-items:center;justify-content:center;width:30px;height:30px;border:1px solid var(--home-line-strong);border-radius:50%;background:transparent;color:var(--home-ink-soft);font:inherit;font-size:19px;line-height:1;cursor:pointer;transition:background-color .16s ease,color .16s ease,border-color .16s ease}
.year-step:hover:not(:disabled){border-color:var(--home-teal-deep);color:var(--home-teal-deep);background:rgba(8,127,120,.06)}
.year-step:disabled{opacity:.35;cursor:not-allowed}
.range-wrap{flex:1 1 auto;min-width:0}
.range-wrap input[type=range]{display:block;width:100%;height:24px;margin:0;border-radius:var(--home-radius-pill);appearance:none;background:linear-gradient(to right,var(--home-teal-deep) 0,var(--home-teal-deep) var(--progress),#d9e3dc var(--progress),#d9e3dc 100%) center / 100% 4px no-repeat;cursor:pointer;touch-action:pan-y}
.range-wrap input[type=range]::-webkit-slider-thumb{appearance:none;width:16px;height:16px;border-radius:50%;background:var(--home-teal-deep);border:3px solid #fffdf9;box-shadow:0 0 0 1px var(--home-teal-deep),0 2px 6px rgba(5,99,94,.22);cursor:pointer}
.range-wrap input[type=range]::-moz-range-thumb{width:11px;height:11px;border-radius:50%;background:var(--home-teal-deep);border:3px solid #fffdf9;box-shadow:0 0 0 1px var(--home-teal-deep),0 2px 6px rgba(5,99,94,.22);cursor:pointer}
.range-wrap input[type=range]:focus-visible{outline:2px solid var(--home-teal);outline-offset:4px}
.ticks{position:relative;height:24px;margin-top:0}
.ticks button{position:absolute;top:0;transform:translateX(-50%);min-width:28px;min-height:24px;padding:0 3px;border:0;border-radius:var(--home-radius-sm);background:none;color:var(--home-ink-muted);font:500 10.5px/1.1 var(--home-font-sans);font-variant-numeric:tabular-nums;white-space:nowrap;cursor:pointer;transition:color .16s ease,background-color .16s ease}
.ticks button:first-child{transform:none;padding-left:0}
.ticks button:last-child{transform:translateX(-100%);padding-right:0}
.ticks button:hover{color:var(--home-teal-deep);background:rgba(8,127,120,.07)}
.ticks button.selected{color:var(--home-teal-deep);font-weight:700}
.ticks button.selected::after{content:"";position:absolute;left:50%;bottom:1px;width:4px;height:4px;margin-left:-2px;border-radius:50%;background:var(--home-cinnabar)}
.ticks button:first-child.selected::after{left:0;margin-left:0}
.ticks button:last-child.selected::after{left:auto;right:0;margin-left:0}

.more-links{display:flex;align-items:center;flex-wrap:wrap;gap:4px 18px;padding:6px 2px 22px;color:var(--home-ink-muted);font-size:12px}
.more-links>span{color:var(--home-ink-muted);letter-spacing:.04em}
.more-links a{display:inline-flex;align-items:center;min-height:32px;color:var(--home-ink-soft);border-radius:var(--home-radius-sm);text-decoration:none;transition:color .16s ease}
.more-links a:hover{color:var(--home-teal-deep);text-decoration:underline}

@media(max-width:1040px){
  .workspace{grid-template-columns:264px minmax(0,1fr);column-gap:26px}
  .hero-copy h1{font-size:clamp(34px,4vw,44px)}
  .map-top{padding:11px 14px 8px}
  .map-caption{right:10px;bottom:8px}
  .timeline-head{gap:6px 12px}
}

@media(max-width:800px){
  .home{padding:0 16px}
  .workspace{grid-template-columns:minmax(0,1fr);column-gap:0;row-gap:12px;padding-top:10px}
  .hero-side{display:contents}
  .hero-copy{order:1;display:flex;align-items:baseline;justify-content:space-between;flex-wrap:wrap;gap:4px 12px;padding-top:0}
  .hero-copy::before{display:none}
  .hero-copy h1{max-width:none;font-size:26px;line-height:1.22;letter-spacing:.01em}
  .years{margin-top:0;font-size:12px;letter-spacing:.05em;white-space:nowrap}

  .map-column{order:2}
  .map-panel{border-radius:14px}
  /* 手机：头部信息回到正常流，与地图分开，避免压住东北最高处 */
  .map-top{position:static;padding:9px 12px 5px;background:none}
  .map-heading{font-size:12px}
  .map-heading strong{font-size:18px}
  .map-meta{font-size:10px}
  .map-frame{margin:0;border-radius:0}
  .map-frame svg{width:100%;height:auto;max-height:none}
  .map-caption{position:static;justify-content:flex-end;padding:6px 10px 8px;background:transparent;font-size:10.5px}
  .map-tooltip{left:10px;bottom:10px}

  .timeline{order:3;margin-top:8px;padding:8px 0 0}
  .timeline-head{gap:5px 8px}
  .timeline-title h2{font-size:14px;font-family:var(--home-font-sans)}
  .timeline-title p{display:none}
  .timeline-status{flex:1 1 auto;justify-content:flex-end;gap:4px 8px}
  .year-display{gap:4px;font-size:11px}
  .year-display strong{font-size:22px}
  .year-display b{font-size:13px}
  .year-display i{height:12px;margin:0 3px}
  .year-jump__input{width:56px;height:28px}
  .year-jump__btn{height:28px;padding:0 8px}
  .timeline-track{gap:6px;margin-top:3px}
  /* 触控热区 ≥ 40px；不增大视觉圆环，只扩可点区域 */
  .year-step{width:40px;height:40px;min-width:40px;min-height:40px;font-size:18px;border-color:transparent}
  .range-wrap input[type=range]{height:26px}
  .ticks{height:26px;margin-top:0}
  .ticks button{min-height:26px;font-size:10px}
  /* 只隐藏中间偶数刻度，首末年份（1949/2026）始终保留 */
  .ticks button:not(:first-child):not(:last-child):nth-child(even){display:none}

  .actions{order:4;gap:10px;margin-top:2px}
  .explore-links a{min-height:46px;font-size:14px}
  .hero-note{order:5;gap:6px;padding-top:14px}
  .more-links{gap:4px 14px;padding:4px 0 20px;font-size:12px}
}

@media(max-width:380px){
  .hero-copy h1{font-size:24px}
  .years{font-size:11px}
  .map-caption{gap:8px}
  .timeline-title h2{font-size:13px}
  .year-display strong{font-size:20px}
  .year-jump__input{width:52px}
}
</style>
