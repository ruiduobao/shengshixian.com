<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import AnnualFormat from '../components/AnnualFormat.vue'
import { maritimePaths, maritimeSegments } from '../atlas/maritime.js'
import { resolveUnitSummaryView } from '../atlas/unitCategorySummary.js'
import { fetchNativeLevelCounts } from '../atlas/api.js'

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
const colors = ['#b9d8cb', '#99c8b8', '#cbe0d1', '#abd1c1', '#d8e8d9', '#8dbfb0', '#c1d9c8']
const carrier = /覆盖|待核|无省级归属|不统计/

// Albers equal-area conic, standard parallels 25°N and 47°N.
const rad = Math.PI / 180
const n = (Math.sin(25 * rad) + Math.sin(47 * rad)) / 2
const c = Math.cos(25 * rad) ** 2 + 2 * n * Math.sin(25 * rad)
const rho0 = Math.sqrt(c) / n
function project([lon, lat]) {
  const rho = Math.sqrt(Math.max(0, c - 2 * n * Math.sin(lat * rad))) / n
  const theta = n * (lon - 105) * rad
  return [500 + 900 * rho * Math.sin(theta), 835 - 900 * (rho0 - rho * Math.cos(theta))]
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
const ticks = [1949, 1960, 1970, 1980, 1990, 2000, 2010, 2020, 2026]
const progress = computed(() => `${((year.value - 1949) / 77) * 100}%`)
const unitSummaryView = computed(() => resolveUnitSummaryView({ year: year.value, level: 'all', scope: 'all' }))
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
async function loadYear(value, timeoutMs = FEATURES_TIMEOUT_MS) {
  const id = ++requestId
  requestFeatureRoot = ''
  requestFeatureUnverified = false
  requestStatsRoot = ''
  statsCtrl?.abort()
  const statsController = new AbortController()
  statsCtrl = statsController
  featureCtrl?.abort()
  if (featureTimer) clearTimeout(featureTimer)
  const controller = new AbortController()
  featureCtrl = controller
  let timedOut = false
  const timer = setTimeout(() => {
    if (featureCtrl !== controller) return
    timedOut = true
    controller.abort()
  }, timeoutMs)
  featureTimer = timer
  stats.value = null
  statsLoading.value = true
  statsError.value = false
  const statsPromise = loadNativeStats(value, id, statsController.signal)
  loading.value = true
  error.value = ''
  active.value = null
  features.value = []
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
      if (features.value.length && !firstGeometryNotified) {
        firstGeometryNotified = true
        if (typeof window !== 'undefined' && typeof CustomEvent === 'function' && typeof window.dispatchEvent === 'function') {
          window.dispatchEvent(new CustomEvent('ctamap:first-geometry'))
        }
      }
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
})
watch(year, (value, _, onCleanup) => {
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
      <div class="hero-side">
        <div class="hero-copy">
          <h1 id="home-title"><span>中国历史</span><span>行政区划</span></h1>
          <p class="years">1949 <span>—</span> 2026</p>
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
          </div>
        </div>

        <div class="hero-note" aria-live="polite">
          <span class="stats-label">{{ year }} 年单位统计</span>
          <template v-if="unitSummaryView.state === 'ready'">
            <span class="stats-values">省级 <b>{{ formatUnitCount(unitSummaryLevels.province) }}</b><em>·</em>地级 <b>{{ formatUnitCount(unitSummaryLevels.prefecture) }}</b><em>·</em>县级 <b>{{ formatUnitCount(unitSummaryLevels.county) }}</b></span>
            <span v-if="unitSpecialTotal" class="stats-special">另特殊面 {{ formatUnitCount(unitSpecialTotal) }} 个，不计入行政单位</span>
          </template>
          <span v-else class="stats-state">该年份暂无单位统计</span>
        </div>
      </div>

      <div class="map-panel">
        <div class="map-top">
          <div class="map-heading"><strong>{{ year }}</strong><span>年 · 省级区划</span></div>
        </div>
        <div class="map-frame" :aria-busy="loading">
          <svg :viewBox="mapViewBox" role="img" :aria-label="maritimePathList.length ? `${year}年中国省级行政区划地图，含十段线现代参考` : `${year}年中国省级行政区划地图`">
            <g class="provinces">
              <path v-for="province in features" :key="province.id" :d="province.path" :fill="province.color" fill-rule="evenodd" tabindex="0" role="img" :aria-label="`${province.name} ${province.code}`" @mouseenter="active = province" @mouseleave="active = null" @focus="active = province" @blur="active = null"><title>{{ province.name }} · {{ province.code }}</title></path>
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
          <div class="year-display" aria-live="polite">
            <strong>{{ year }}</strong><span>年</span><i aria-hidden="true"></i>
            <span v-if="loading" class="year-state">读取中</span>
            <span v-else-if="error" class="year-state">数据不可用</span>
            <span v-else>全国 <b>{{ formatUnitCount(unitSummaryLevels.province) }}</b> 个省级单位</span>
          </div>
        </div>
        <div class="range-wrap">
          <input v-model.number="year" type="range" min="1949" max="2026" step="1" aria-label="选择地图年份" :style="{ '--progress': progress }">
          <div class="ticks"><button v-for="tick in ticks" :key="tick" type="button" :class="{ selected: year === tick }" @click="year = tick">{{ tick }}</button></div>
        </div>
      </section>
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
  --home-radius-sm:var(--radius-sm);
  --home-radius-md:var(--radius-md);
  --home-radius-lg:var(--radius-lg);
  --home-radius-pill:var(--radius-pill);
  --home-font-sans:var(--font-sans);
  --home-font-serif:var(--font-serif);
  --home-line-soft:#dfe6e0;
  --home-accent-soft:#eef8f5;
  --home-accent-soft-hover:#e3f4ef;
  width:100%;max-width:1320px;margin:0 auto;padding:0 32px;
  font-family:var(--home-font-sans);line-height:1.6;color:var(--ink);
}
.home a:focus-visible,.home button:focus-visible,.home input:focus-visible{outline:2px solid var(--teal);outline-offset:2px}
.explore-links a:focus-visible{outline-offset:-2px}
.workspace{display:grid;grid-template-columns:310px minmax(0,1fr);grid-template-areas:"side map" "timeline map";column-gap:38px;align-items:start;padding:36px 0 0}
.hero-side{grid-area:side;display:flex;flex-direction:column;gap:26px;min-width:0;padding-top:22px}
.hero-copy h1{max-width:260px;font-family:var(--home-font-serif);font-size:clamp(35px,3.1vw,44px);font-weight:700;line-height:1.3;letter-spacing:.02em;color:var(--ink);margin:0}
.hero-copy h1 span{display:block;white-space:nowrap}
.years{font-family:var(--home-font-sans);font-size:16px;font-weight:600;letter-spacing:.08em;color:var(--teal);margin-top:10px;font-variant-numeric:tabular-nums}
.years span{color:#9ab0ac;margin:0 2px}

.actions{display:grid;gap:14px}
.actions a{display:inline-flex;align-items:center;justify-content:center;gap:8px;min-height:46px;padding:0 12px;border-radius:var(--home-radius-md);font-family:var(--home-font-sans);font-size:14px;font-weight:600;line-height:1.4;white-space:nowrap;transition:background .16s ease,color .16s ease}
.explore-links{display:grid;grid-template-columns:1fr 1fr;gap:1px;overflow:hidden;border:1px solid #b9ded4;border-radius:var(--home-radius-md);background:#b9ded4}
.explore-links a{border-radius:0;background:var(--home-accent-soft);color:var(--teal-deep)}
.explore-links a:hover{background:var(--home-accent-soft-hover)}
.download-controls{display:grid;gap:8px;min-width:0}
.download-controls :deep(.annual-format){margin-bottom:0}
.download-controls button.primary{display:inline-flex;align-items:center;justify-content:center;gap:8px;min-height:46px;padding:0 12px;border:0;border-radius:var(--home-radius-md);font-family:var(--home-font-sans);font-size:14px;font-weight:600;line-height:1.4;white-space:nowrap;cursor:pointer}
.download-controls button.primary:disabled{opacity:.6;cursor:not-allowed;box-shadow:none}
.download-controls .download-note{margin:0;color:#7a8f94;font-size:11.5px;line-height:1.55}
.download-controls .download-retry{margin-left:6px;border:0;background:none;color:var(--teal);font:inherit;font-weight:600;text-decoration:underline;cursor:pointer;padding:0}
.download-years{display:grid;gap:6px;min-width:0}
.download-years-label{color:#7a8f94;font-size:11.5px;line-height:1.4}
.download-years-list{display:flex;flex-wrap:wrap;gap:6px;max-height:124px;overflow-y:auto;padding-right:2px}
.download-year{min-width:46px;padding:7px 10px;border:1px solid #b9ded4;border-radius:var(--home-radius-pill);background:var(--home-accent-soft);color:var(--teal-deep);font-family:var(--home-font-sans);font-size:12px;font-weight:600;line-height:1;font-variant-numeric:tabular-nums;cursor:pointer;transition:background .16s ease,color .16s ease,border-color .16s ease}
.download-year:hover{background:var(--home-accent-soft-hover)}
.download-year.selected{background:var(--teal);border-color:var(--teal);color:#fff}
.actions .primary{background:var(--teal);color:#fff;box-shadow:0 6px 16px rgba(8,127,120,.18)}
.actions .primary:hover{background:var(--teal-deep);color:#fff}

.hero-note{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;margin-top:0;padding-top:18px;border-top:1px solid var(--home-line-soft);color:var(--ink-muted);font-size:12px;line-height:1.5}
.hero-note .stats-label{font-weight:600;color:var(--teal);white-space:nowrap}
.hero-note .stats-state{color:#7e9399}
.hero-note .stats-values{display:flex;align-items:center;flex-wrap:wrap;gap:2px 5px;color:#667e85}
.stats-values b{font-family:var(--home-font-sans);font-size:13px;font-weight:700;color:var(--ink);font-variant-numeric:tabular-nums}
.stats-values em{font-style:normal;color:#b0c0bb;margin:0 2px}
.hero-note .stats-special{color:#7a8f94;font-size:11.5px;line-height:1.55}

.map-panel{grid-area:map;min-width:0;display:flex;flex-direction:column;background:#fff;border:1px solid #dbe4de;border-radius:var(--home-radius-lg);box-shadow:0 14px 40px rgba(20,47,64,.07),0 1px 2px rgba(20,47,64,.04);overflow:hidden}
.map-top{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:16px 20px 10px}
.map-heading{display:flex;align-items:baseline;gap:6px;color:#637a83;font-size:13px;line-height:1.4;white-space:nowrap}
.map-heading strong{font-family:var(--home-font-sans);font-size:19px;font-weight:700;color:var(--ink);letter-spacing:-.01em;font-variant-numeric:tabular-nums}
.map-frame{position:relative;margin:0 12px;border-radius:var(--home-radius-md);background:linear-gradient(180deg,#f5faf7 0%,#f9fcfa 55%,#fff 100%);overflow:hidden}
.map-frame svg{display:block;width:100%;height:clamp(440px,67vh,620px)}
.provinces path{stroke:#fff;stroke-width:1.05;vector-effect:non-scaling-stroke;transition:fill .16s ease,filter .16s ease;cursor:pointer}
.provinces path:hover,.provinces path:focus{fill:var(--teal);filter:drop-shadow(0 2px 4px rgba(20,47,64,.25));outline:none}
.provinces path:focus-visible{stroke:var(--ink);stroke-width:1.8}
.maritime-layer,.maritime-layer path{pointer-events:none}
.maritime-layer path{fill:none;stroke:#162b2b;stroke-width:1.5;stroke-linecap:round;stroke-linejoin:round;vector-effect:non-scaling-stroke}
.map-status{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;padding:24px;text-align:center;color:#55726a;font-size:14px;background:rgba(247,251,249,.74)}
.map-status.error{flex-direction:column;gap:8px}
.map-status button{border:0;background:none;color:var(--teal);font:inherit;font-weight:600;text-decoration:underline;cursor:pointer}
.map-tooltip{position:absolute;right:16px;bottom:16px;padding:8px 12px;border-radius:var(--home-radius-md);background:var(--ink);color:#fff;box-shadow:0 8px 22px rgba(20,47,64,.22);pointer-events:none}
.map-tooltip strong{display:block;font-size:13px;font-weight:600;line-height:1.4}
.map-tooltip span{display:block;margin-top:1px;color:#bcd1ca;font-size:11px;line-height:1.4;font-variant-numeric:tabular-nums}
.map-caption{display:flex;justify-content:flex-end;gap:12px;padding:11px 20px 13px;color:#7e9298;font-size:12px;line-height:1.5}

.timeline{grid-area:timeline;margin-top:28px;padding:22px 0 8px;border-top:1px solid var(--home-line-soft)}
.timeline-head{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px}
.timeline-title{display:flex;flex-direction:column;gap:4px;min-width:0}
.timeline-title h2{font-family:var(--home-font-serif);font-size:18px;font-weight:700;line-height:1.4;letter-spacing:.01em;color:var(--ink);margin:0;white-space:nowrap}
.timeline-title p{font-size:13px;line-height:1.5;color:var(--ink-muted)}
.year-display{display:flex;align-items:baseline;gap:6px;white-space:nowrap;color:#667e86;font-size:13px;line-height:1.4}
.year-display strong{font-family:var(--home-font-sans);font-size:34px;line-height:1;font-weight:700;letter-spacing:-.01em;color:var(--teal);font-variant-numeric:tabular-nums}
.year-display b{color:var(--ink);font-size:16px;font-weight:700;font-variant-numeric:tabular-nums}
.year-display i{width:1px;height:16px;background:#d5dfd8;margin:0 8px;align-self:center}
.year-display .year-state{color:#789096}
.range-wrap{margin-top:18px}
.range-wrap input{display:block;width:100%;height:32px;margin:0;border-radius:var(--home-radius-pill);appearance:none;background:linear-gradient(to right,var(--teal) 0,var(--teal) var(--progress),#d9e4dd var(--progress),#d9e4dd 100%) center / 100% 4px no-repeat;cursor:pointer;touch-action:pan-y}
.range-wrap input::-webkit-slider-thumb{appearance:none;width:20px;height:20px;border-radius:50%;background:var(--teal);border:3px solid #fff;box-shadow:0 0 0 1px var(--teal),0 2px 6px rgba(8,127,120,.25)}
.range-wrap input::-moz-range-thumb{width:14px;height:14px;border-radius:50%;background:var(--teal);border:3px solid #fff;box-shadow:0 0 0 1px var(--teal),0 2px 6px rgba(8,127,120,.25)}
.range-wrap input:focus-visible{outline:2px solid var(--teal);outline-offset:5px;border-radius:var(--home-radius-pill)}
.ticks{display:flex;justify-content:space-between;margin-top:4px}
.ticks button{flex:0 1 32px;min-width:24px;min-height:32px;padding:0 2px;border:0;border-radius:var(--home-radius-sm);background:none;color:#7e949b;font:500 12px/1 var(--home-font-sans);font-variant-numeric:tabular-nums;white-space:nowrap;cursor:pointer;transition:color .16s ease,background .16s ease}
.ticks button:hover{color:var(--teal);background:#eef7f4}
.ticks button.selected{color:var(--teal);font-weight:700}

.more-links{display:flex;align-items:center;flex-wrap:wrap;gap:4px 18px;padding:8px 2px 24px;color:#8a9ca0;font-size:13px}
.more-links>span{color:#97a8ac}
.more-links a{display:inline-flex;align-items:center;min-height:32px;color:#496875;border-radius:var(--home-radius-sm);transition:color .16s ease}
.more-links a:hover{color:var(--teal);text-decoration:underline}

@media(max-width:1040px){
  .workspace{grid-template-columns:280px minmax(0,1fr);column-gap:26px}
  .hero-copy h1{font-size:36px}
  .actions{gap:8px}
  .actions a{font-size:13px;padding:0 8px}
  .map-frame svg{height:clamp(420px,60vh,560px)}
}

@media(max-width:800px){
  .home{padding:0 16px}
  .workspace{grid-template-columns:minmax(0,1fr);grid-template-areas:"copy" "map" "actions" "timeline" "note";row-gap:14px;padding-top:16px}
  .hero-side{display:contents}
  .hero-copy{grid-area:copy;display:flex;align-items:baseline;justify-content:space-between;flex-wrap:wrap;gap:4px 12px}
  .hero-copy h1{max-width:none;font-size:26px;line-height:1.3;letter-spacing:-.01em;white-space:nowrap}
  .hero-copy h1 span{display:inline}
  .years{margin-top:0;font-size:13px;letter-spacing:.04em;white-space:nowrap}

  .map-panel{grid-area:map}
  .map-top{padding:11px 12px 6px}
  .map-heading{font-size:12px}
  .map-heading strong{font-size:17px}
  .map-frame{margin:0 6px}
  .map-frame svg{width:100%;height:auto}
  .map-caption{padding:8px 12px 10px;font-size:10.5px}
  .map-tooltip{right:10px;bottom:10px}

  .actions{grid-area:actions;gap:10px;margin-top:0}
  .actions a{min-height:48px;padding:0 12px;font-size:14px}

  .timeline{grid-area:timeline;margin-top:6px;padding:18px 0 20px}
  .timeline-head{align-items:baseline;gap:10px}
  .timeline-title{gap:0}
  .timeline-title h2{font-size:17px}
  .timeline-title p{display:none}
  .year-display{gap:5px;font-size:12px}
  .year-display strong{font-size:27px}
  .year-display b{font-size:14px}
  .year-display i{margin:0 4px;height:14px}
  .range-wrap{margin-top:18px}
  .ticks button:nth-child(even){display:none}

  .hero-note{grid-area:note;gap:4px 8px;margin-top:0;padding:12px 14px;border:1px solid #e1e8e3;border-radius:var(--home-radius-md);background:#fff;font-size:12.5px}
  .more-links{gap:4px 14px;padding:6px 0 22px;font-size:12.5px}
}

@media(max-width:380px){
  .hero-copy h1{font-size:24px}
  .years{font-size:12px}
  .map-caption{gap:8px}
}
</style>
