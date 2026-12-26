<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, toRaw, watch } from 'vue'
import PublicPropertyList from '../components/PublicPropertyList.vue'
import RegionExport from '../components/RegionExportLazy.vue'
import * as atlasApi from '../atlas/api.js'
import {
  getRememberedYear,
  latestYear,
  loadYearOptions,
  mergeYearOptions,
  preservedYearOptions,
  rememberSuccessfulYear,
  validYearValue,
  yearAvailabilityErrorText
} from '../atlas/yearAvailability.js'
import { project } from '../atlas/geo.js'
import { isDisplayOnlyPrefecture } from '../atlas/displayCarriers.js'
import { maritimePaths, maritimeSegments } from '../atlas/maritime.js'
import { pickPublicProperties, PUBLIC_FEATURE_FIELDS } from '../atlas/publicProperties.js'

const params = new URLSearchParams(window.location.search)
const validYear = (value, fallback) => validYearValue(value) ?? fallback
const yearMemoryKey = 'compare'
const explicitUrlYear = validYear(params.get('year'), null)
const explicitUrlTo = validYear(params.get('to'), null)
const rememberedLeft = getRememberedYear(`${yearMemoryKey}:left`)
const rememberedRight = getRememberedYear(`${yearMemoryKey}:right`)
const year = ref(explicitUrlYear ?? rememberedLeft)
const to = ref(explicitUrlTo ?? rememberedRight ?? rememberedLeft)
const province = ref(/^\d{6}$/.test(params.get('province') || '') || params.get('province') === 'all' ? params.get('province') : '370000')
const level = ref(['province', 'prefecture', 'county'].includes(params.get('level')) ? params.get('level') : 'prefecture')
const levels = [{ value: 'province', label: '省级' }, { value: 'prefecture', label: '地级' }, { value: 'county', label: '县级' }]
const COMPARE_LOAD_FAILED_TITLE = '地图暂时未能加载'
const COMPARE_LOAD_FAILED_HINT = '请重试，底图与十段线仍可查看'
const CONTRACT_INVALID_NOTE = '当前数据信息不完整，暂时无法加载'
const CONTRACT_CONFLICT_NOTE = '当前数据信息不一致，暂时无法加载'

function publicCompareWarnings(list) {
  if (!Array.isArray(list)) return []
  const out = []
  for (const item of list) {
    const text = String(item || '').trim()
    if (!text) continue
    let friendly = ''
    if (/未认定为原始精度/.test(text)) friendly = '当前结果未确认为原始精度。'
    else if (/reviewedOverlay|catalogueOnlyIds|格式无效/.test(text)) friendly = '部分附加信息格式异常，已忽略。'
    else if (/\/api\/|rootVersion|scope|coverage|fullCoverage|precision=|featureId|\bpartial\b/i.test(text)) continue
    else friendly = text
    if (friendly && !out.includes(friendly)) out.push(friendly)
  }
  return out
}
const years = ref([])
const yearLookup = ref('loading')
const yearError = ref('')
const yearOptions = computed(() => mergeYearOptions(years.value, preservedYearOptions(year.value, to.value)))
// 全年下载链接只认 /api/files 原生精度清单的实际可用年份：
// 加载中、失败、空清单或不在范围内的年份都不生成可点击的 /api/download 链接。
const downloadState = ref('loading')
const downloadYears = ref([])
const downloadError = ref('')
let downloadController = null
let downloadRequestId = 0
const catalog = ref([null, null])
const data = ref([[], []])
const errors = ref([])
// 每侧状态显式区分：loading=加载中 / native=原始 / partial=局部原始 / empty=无几何
// too_large=范围过大 / failed=原始精度失败 / unavailable=原始精度不可用；不含概览回落状态
const sides = ref([initialSideState(), initialSideState()])
const receivedReviews = ref([[], []])
const loading = computed(() => sides.value.some((side) => side.loading))
const allSidesLoading = computed(() => sides.value.every((side) => side.loading))
const singleYearView = computed(() => yearLookup.value === 'ok' && years.value.length === 1 &&
  Number(year.value) === years.value[0] && Number(to.value) === years.value[0])
const sideIndexes = computed(() => (singleYearView.value ? [0] : [0, 1]))
const yearAvailabilityNotice = computed(() => {
  if (yearLookup.value === 'error') return yearError.value || '年份列表暂不可用，请重试。'
  if (yearLookup.value !== 'ok' || !years.value.length) return '年份列表尚未确认，请等待加载或重试。'
  const available = years.value
  const missing = []
  if (!available.includes(Number(year.value))) missing.push(Number(year.value))
  if (!available.includes(Number(to.value)) && Number(to.value) !== Number(year.value)) missing.push(Number(to.value))
  const preserved = missing.length ? `已保留地址指定的 ${missing.join('、')} 年，未用其他年份替代。` : ''
  if (available.length === 1) {
    const only = available[0]
    if (missing.length) return `当前仅提供 ${only} 年原始精度数据；${preserved}`
    return `当前仅提供 ${only} 年原始精度数据；左右两侧均显示 ${only} 年，未构造其他年份对照。`
  }
  return missing.length ? `当前可用年份：${available.join('、')}；${preserved}` : ''
})
const yearGateText = computed(() => yearLookup.value === 'error'
  ? '年份列表尚未确认，未向该年份发送请求；请重试年份列表后再加载对照。'
  : '年份列表尚未确认，请等待加载或重试。')
const mapLoadingText = computed(() => {
  if (yearLookup.value !== 'ok') return '正在确认年份列表…'
  return singleYearView.value ? `正在加载 ${year.value} 年地图…` : '正在加载两年地图…'
})
const mapEmptyText = computed(() => (
  singleYearView.value
    ? `${year.value} 年当前范围没有可显示的地图数据`
    : '当前范围没有可显示的地图数据'
))
let activeRootVersion = ''
function initialSideState() {
  return {
    precision: 'loading',
    note: '',
    loading: true,
    hasGeometry: false,
    featureCount: 0,
    catalogueOnlyIds: [],
    reviewedOverlay: null,
    historicalReference: false,
    precisionNote: '',
    warnings: [],
    nullGeometryCount: 0,
    emptyKind: '',
    rootVersion: '',
    scope: '',
    focusNote: ''
  }
}
const split = ref(50)
const selected = ref(null)
const view = ref(initialView())
const mapElement = ref(null)
const detailPanel = ref(null)
let detailReturnFocus = null
const mapSize = ref({ width: 0, height: 0 })
let resizeObserver
let controller
let requestNumber = 0
let drag = null
let initial = true
// 全国地/县级聚焦窗口：按当前投影视野取限量可见省，双侧同年同 scope 请求原生坐标
const NATIVE_BATCH_CONCURRENCY = 2
const NATIVE_BATCH_MAX_PROVINCES = 4
const DENSE_VIEWPORT_DEBOUNCE = 150
let denseViewportTimer = null
let denseTargetKeys = ['', '']
let denseInflightKeys = ['', '']

// 遥感底图：复用 Atlas 的 AtlasBasemap 与 atlasSatelliteSources（既有图源清单，
// 不新增外部服务）；仅在用户主动启用时动态加载模块，首屏不下载底图代码。
const BASEMAP_ERROR_DISCONNECTED = '网络已断开，底图暂不可用；边界仍可正常查看。'
const BASEMAP_ERROR_TIMEOUT = '底图加载超时，请检查网络或切换图源；边界仍可正常查看。'
const BASEMAP_ERROR_FAILED = '底图瓦片加载失败，请检查网络或切换图源；边界仍可正常查看。'
const basemapOpen = ref(false)
const basemapEnabled = ref(false)
const basemapSourceId = ref('')
const basemapOpacity = ref(0.75)
const basemapError = ref('')
const basemapSources = ref([])
const basemapComponent = shallowRef(null)
const basemapLoading = ref(false)
const basemapLoadError = ref('')
let basemapModulesPromise = null
const basemapSource = computed(() => {
  const sources = basemapSources.value
  return sources.find((source) => source.id === basemapSourceId.value) || sources[0] || null
})
const basemapActive = computed(() =>
  basemapEnabled.value && Boolean(basemapSource.value) && Boolean(basemapComponent.value)
)

function loadBasemapModules() {
  if (basemapModulesPromise) return basemapModulesPromise
  basemapLoading.value = true
  basemapLoadError.value = ''
  basemapModulesPromise = Promise.all([
    import('../atlas/AtlasBasemap.vue'),
    import('../editor/satelliteSources.js')
  ]).then(([componentModule, sourcesModule]) => {
    const sources = Array.isArray(sourcesModule.atlasSatelliteSources) ? sourcesModule.atlasSatelliteSources : []
    basemapComponent.value = componentModule.default || null
    basemapSources.value = sources
    if (!basemapSourceId.value && sources.length) basemapSourceId.value = sources[0].id
    basemapLoading.value = false
    return true
  }).catch(() => {
    basemapModulesPromise = null
    basemapComponent.value = null
    basemapSources.value = []
    basemapLoading.value = false
    basemapLoadError.value = '底图模块加载失败，请稍后重试；边界与十段线仍可正常查看。'
    basemapEnabled.value = false
    return false
  })
  return basemapModulesPromise
}

function basemapIsOffline() {
  return typeof navigator !== 'undefined' && navigator.onLine === false
}

watch([basemapSourceId, basemapEnabled], () => {
  basemapError.value = ''
})

watch(basemapEnabled, (enabled) => {
  if (enabled) loadBasemapModules()
})

function onBasemapError(error) {
  if (error?.sourceId && error.sourceId !== basemapSource.value?.id) return
  if (error?.reason === 'offline' || basemapIsOffline()) basemapError.value = BASEMAP_ERROR_DISCONNECTED
  else if (error?.reason === 'timeout') basemapError.value = BASEMAP_ERROR_TIMEOUT
  else basemapError.value = BASEMAP_ERROR_FAILED
}

function onWindowOffline() {
  if (basemapActive.value) basemapError.value = BASEMAP_ERROR_DISCONNECTED
}

function onWindowOnline() {
  if (basemapActive.value) basemapError.value = ''
}


const provinces = computed(() => {
  const items = new Map([['all', { code: 'all', name: '全国' }]])
  for (const c of catalog.value) for (const item of c?.levels?.province || []) {
    const code = String(item.code || '')
    if (/^\d{6}$/.test(code) && !items.has(code)) items.set(code, { code, name: item.name || code })
  }
  if (!items.has(province.value)) items.set(province.value, { code: province.value, name: province.value === '370000' ? '山东省' : province.value })
  return [...items.values()].sort((a, b) => a.code.localeCompare(b.code))
})
const provinceName = computed(() => province.value === 'all' ? '全国' : (provinces.value.find(p => p.code === province.value)?.name || province.value))
const provinceCaption = computed(() => province.value === 'all' ? '全国' : province.value)
const label = computed(() => levels.find(l => l.value === level.value)?.label)
// 每个标注只陈述接口实际返回的精度，概览绝不冒充原图；并单列仅名录/实绘/空几何/历史/已审叠加。
function sideCounts(side, index) {
  const catalogue = new Set(Array.isArray(side.catalogueOnlyIds) ? side.catalogueOnlyIds : [])
  const features = Array.isArray(data.value[index]) ? data.value[index] : []
  let drawn = 0
  for (const feature of features) {
    if (catalogue.has(featureIdOf(feature))) continue
    if (hasGeometry(feature)) drawn++
  }
  const catalogueCount = catalogue.size
  const nullGeoms = Number.isFinite(side.nullGeometryCount) ? side.nullGeometryCount : nullGeometryCount(features)
  const parts = []
  if (catalogueCount) parts.push('仅名录边界待核')
  if (side.historicalReference) parts.push('历史分级参考，部分边界或位置可能不可靠')
  const overlay = side.reviewedOverlay
  if (overlay) {
    if (overlay.applied && overlay.count > 0) parts.push(`已叠加 ${overlay.count} 条已审修订`)
    else if (overlay.status === 'legacy') parts.push('已审修订基于旧简化底图，未叠加')
    else if (overlay.status === 'conflict') parts.push('已审修订底图基线冲突，未叠加')
  }
  return { drawn, catalogueCount, nullGeometryCount: nullGeoms, text: parts.join('；') }
}
const precisionInfo = computed(() => sides.value.map((side, index) => {
  const state = side.precision
  const yearText = index ? to.value : year.value
  const counts = sideCounts(side, index)
  const title = [side.precisionNote, ...publicCompareWarnings(side.warnings)].filter(Boolean).join('；')
  const withCounts = (base) => [base, counts.text].filter(Boolean).join('；')
  const version = String(side.rootVersion || '')
  const meta = {
    year: yearText,
    version,
    scope: String(side.scope || ''),
    focusNote: side.focusNote == null ? '' : String(side.focusNote),
    drawnCount: counts.drawn,
    catalogueCount: counts.catalogueCount,
    nullGeometryCount: counts.nullGeometryCount,
    historicalReference: Boolean(side.historicalReference),
    reviewedOverlay: side.reviewedOverlay || null,
    title: title || withCounts('')
  }
  if (state === 'loading') {
    return {
      ...meta,
      key: 'loading',
      label: '加载中…',
      title: side.precisionNote || '正在加载该年原始精度…',
      note: side.note || '正在加载该年原始精度…'
    }
  }
  if (state === 'too_large') {
    return {
      ...meta,
      key: 'too_large',
      label: '范围过大',
      title: side.precisionNote || side.note || '原始精度范围过大，请选择省份后查看',
      note: withCounts(side.note || '原始精度范围过大，请选择省份后查看')
    }
  }
  if (state === 'empty') {
    if (side.emptyKind === 'catalogue') {
      return { ...meta, key: 'empty', label: '仅名录', note: withCounts(side.note || '仅名录成员默认不绘制（边界待核）') }
    }
    const noFeatures = !side.featureCount
    const base = side.note || (noFeatures ? '该年该范围没有返回要素' : '该年返回的要素均无可用边界几何')
    return { ...meta, key: 'empty', label: noFeatures ? '无数据' : '无几何', note: withCounts(base) }
  }
  if (state === 'partial_unavailable') return { ...meta, key: 'partial_unavailable', label: '局部不可用', note: withCounts(side.note || '局部范围原始精度：当前未覆盖全国范围，不宣称全国或完整') }
  if (state === 'failed') return { ...meta, key: 'failed', label: '地图暂时未能加载', note: withCounts(COMPARE_LOAD_FAILED_HINT) }
  if (state === 'unavailable') return { ...meta, key: 'unavailable', label: '地图暂时未能加载', note: withCounts(COMPARE_LOAD_FAILED_HINT) }
  if (state === 'native') return { ...meta, key: 'native', label: '', note: counts.text }
  if (state === 'partial') return { ...meta, key: 'partial', label: '局部', note: withCounts(side.note || '所选区为原始精度，其余区域未加载') }
  return { ...meta, key: 'unavailable', label: '地图暂时未能加载', note: withCounts(COMPARE_LOAD_FAILED_HINT) }
}))
const reviewedCount = computed(() => receivedReviews.value.reduce((sum, list) => sum + (Array.isArray(list) ? list.length : 0), 0))

function initialView() {
  const [x1, y1] = project(117.15, 36.85)
  const [x2, y2] = project(118.5, 35.65)
  if (![x1, y1, x2, y2].every(Number.isFinite)) return [0, 0, 100, 100]
  return [Math.min(x1, x2), Math.min(y1, y2), Math.max(Math.abs(x2 - x1), 0.1), Math.max(Math.abs(y2 - y1), 0.1)]
}
function visibleProjectedBox() {
  const raw = Array.isArray(view.value) ? view.value : []
  const [vx, vy, vw, vh] = raw.map(Number)
  if (![vx, vy, vw, vh].every(Number.isFinite) || vw <= 0 || vh <= 0) return null
  const width = Number(mapSize.value?.width) || 0
  const height = Number(mapSize.value?.height) || 0
  if (!(width > 0 && height > 0)) return { minX: vx, minY: vy, maxX: vx + vw, maxY: vy + vh }
  // 与 Compare SVG 的 preserveAspectRatio="xMidYMid meet" 同源：viewBox 与容器共同决定真实可见投影范围
  const scale = Math.min(width / vw, height / vh)
  if (!(scale > 0) || !Number.isFinite(scale)) return null
  const visibleW = width / scale
  const visibleH = height / scale
  const left = vx + (vw - visibleW) / 2
  const top = vy + (vh - visibleH) / 2
  return { minX: left, minY: top, maxX: left + visibleW, maxY: top + visibleH }
}
// 底图沿用同一 viewBox 与 xMidYMid meet 容器适配：按真实可见投影范围传给
// AtlasBasemap，避免 Compare 容器与 viewBox 比例不一致时底图偏移或拉伸。
const basemapView = computed(() => {
  const viewportWidth = Number(mapSize.value?.width) || 0
  const viewportHeight = Number(mapSize.value?.height) || 0
  if (!(viewportWidth > 0 && viewportHeight > 0)) return null
  const box = visibleProjectedBox()
  if (!box) return null
  const width = box.maxX - box.minX
  const height = box.maxY - box.minY
  if (!(width > 0 && height > 0)) return null
  return {
    cx: (box.minX + box.maxX) / 2,
    cy: (box.minY + box.maxY) / 2,
    width,
    height,
    viewportWidth,
    viewportHeight
  }
})
function projectLonLatBBox(bbox) {
  if (!Array.isArray(bbox) || bbox.length !== 4) return null
  const [minLon, minLat, maxLon, maxLat] = bbox.map(Number)
  if (![minLon, minLat, maxLon, maxLat].every(Number.isFinite) || minLon > maxLon || minLat > maxLat) return null
  const lons = [minLon, (minLon + maxLon) / 2, maxLon]
  const lats = [minLat, (minLat + maxLat) / 2, maxLat]
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
  for (const lon of lons) for (const lat of lats) {
    const [x, y] = project(lon, lat)
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue
    if (x < minX) minX = x
    if (x > maxX) maxX = x
    if (y < minY) minY = y
    if (y > maxY) maxY = y
  }
  return [minX, minY, maxX, maxY].every(Number.isFinite) ? { minX, minY, maxX, maxY } : null
}
function projectedBoxOverlap(a, b) {
  if (!a || !b) return 0
  const ix = Math.min(a.maxX, b.maxX) - Math.max(a.minX, b.minX)
  const iy = Math.min(a.maxY, b.maxY) - Math.max(a.minY, b.minY)
  return ix > 0 && iy > 0 ? ix * iy : 0
}
function denseCatalogYearItems(yearCatalog) {
  return Array.isArray(yearCatalog?.levels?.province) ? yearCatalog.levels.province : []
}
function denseCatalogCodeSet(yearCatalog) {
  return new Set(denseCatalogYearItems(yearCatalog)
    .map((item) => String(item?.code || ''))
    .filter((code) => /^\d{6}$/.test(code)))
}
function denseProvinceName(code) {
  for (const yearCatalog of Array.isArray(catalog.value) ? catalog.value : []) {
    const entry = denseCatalogYearItems(yearCatalog).find((item) => String(item?.code) === String(code))
    if (entry?.name) return String(entry.name)
  }
  const found = provinces.value.find((item) => item.code === String(code))
  return found?.name || String(code)
}
function formatDenseProvinces(codes) {
  return codes.map((code) => `${denseProvinceName(code)}(${code})`).join('、')
}
// 沿用 Atlas 的真实目录 bbox 可见省逻辑：按“两年各自可信 bbox × 当前投影视野”取交集，再按省码去重。
// 同码某年缺 bbox/记录只跳过该年参与可见性计算，不遮蔽另一年的可信范围；不用全局 dominant。
function resolveDenseViewportScope(options = {}) {
  const levelValue = options.level ?? level.value
  const provinceValue = options.province ?? province.value
  if (provinceValue !== 'all' || levelValue === 'province') return null
  const scopeYear = options.year ?? year.value
  const yearCatalog = options.catalog !== undefined
    ? options.catalog
    : (Array.isArray(catalog.value) ? catalog.value[0] : catalog.value)
  const box = visibleProjectedBox()
  const scopePrefix = `${scopeYear}|${levelValue}|all`
  if (!box) {
    return {
      key: `dense|${scopePrefix}|invalid-view`,
      codes: [],
      tooLarge: true,
      note: '全国地级/县级原始精度范围过大：当前视野无效，请放大到区域或选择省份后查看'
    }
  }
  let withBBox = 0
  const visibleByCode = new Map()
  for (const item of denseCatalogYearItems(yearCatalog)) {
    const code = String(item?.code || '')
    if (!/^\d{6}$/.test(code)) continue
    const projected = projectLonLatBBox(item.bbox)
    if (!projected) continue // 该年记录缺可信 bbox：仅不作为该年可见性依据
    withBBox += 1
    const weight = projectedBoxOverlap(projected, box)
    if (weight <= 0) continue
    const prev = visibleByCode.get(code) || { code, weight: 0, yearHits: 0 }
    prev.weight += weight
    prev.yearHits += 1
    visibleByCode.set(code, prev)
  }
  if (!withBBox) {
    return {
      key: `dense|${scopePrefix}|no-bbox`,
      codes: [],
      tooLarge: true,
      note: '全国地级/县级原始精度范围过大：目录缺少可信省级范围，无法按当前视野加载；请选择省份后查看原始精度'
    }
  }
  const visibleCodes = [...visibleByCode.values()]
    .sort((a, b) => b.weight - a.weight || a.code.localeCompare(b.code))
    .map((item) => item.code)
  const keyCodes = [...visibleCodes].sort()
  if (!visibleCodes.length) {
    return {
      key: `dense|${scopePrefix}|none`,
      codes: [],
      tooLarge: true,
      note: '全国地级/县级原始精度范围过大：当前视野内没有可加载的省级范围，请选择区域或选择省份后查看'
    }
  }
  if (visibleCodes.length > NATIVE_BATCH_MAX_PROVINCES) {
    return {
      key: `dense|${scopePrefix}|too-many|${keyCodes.join(',')}`,
      codes: [],
      tooLarge: true,
      note: `全国地级/县级原始精度范围过大：当前视野覆盖 ${visibleCodes.length} 个省级范围，超过单次原始精度限量 ${NATIVE_BATCH_MAX_PROVINCES} 个；请继续放大或选择省份后查看`
    }
  }
  return {
    key: `dense|${scopePrefix}|focus|${keyCodes.join(',')}`,
    codes: visibleCodes,
    tooLarge: false,
    note: ''
  }
}
// 十段线共享参考层：独立于业务数据，使用与区划要素完全相同的投影与 viewBox，
// 仅在全国范围适配视野时纳入包围盒，避免小区视图被拉远。
const showMaritime = computed(() => province.value === 'all')
const maritimePathList = maritimePaths(project)
const maritimeBounds = (() => {
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
  for (const segment of maritimeSegments) {
    if (!Array.isArray(segment)) continue
    for (const pos of segment) {
      if (!Array.isArray(pos) || pos.length < 2) continue
      const lon = Number(pos[0]), lat = Number(pos[1])
      if (!Number.isFinite(lon) || !Number.isFinite(lat)) continue
      const [x, y] = project(lon, lat)
      if (!Number.isFinite(x) || !Number.isFinite(y)) continue
      if (x < minX) minX = x
      if (x > maxX) maxX = x
      if (y < minY) minY = y
      if (y > maxY) maxY = y
    }
  }
  return Number.isFinite(minX) ? [minX, minY, maxX, maxY] : null
})()
function fmtCoord(value) {
  const rounded = Math.round(value * 10000) / 10000
  return Object.is(rounded, -0) ? '0' : String(rounded)
}
function hasGeometry(feature) {
  // 与渲染同源：只有能投影成至少一个有效多边形环才算有几何。
  return projectPolygonRings(feature?.geometry).length > 0
}
function countGeometry(features) {
  if (!Array.isArray(features)) return 0
  let count = 0
  for (const feature of features) if (hasGeometry(feature)) count++
  return count
}
function featureIdOf(feature) {
  return String(feature?.featureId ?? feature?.properties?.featureId ?? '')
}
// 仅填色的地级辅助载体：复用共享注册表按原始 (year, level, featureId) 精确识别。
// 保留绘制与原始 features，只排除选择/详情/编辑与同码对照匹配。
function isDisplayOnlyCarrierFeature(feature) {
  if (!feature || typeof feature !== 'object') return false
  return isDisplayOnlyPrefecture(feature)
}
function isSelectableFeature(feature) {
  return Boolean(feature) && !isDisplayOnlyCarrierFeature(feature)
}
const LEVEL_ARIA = { province: '省级', prefecture: '地级', county: '县级' }

function shapeAriaLabel(shape, sideIndex) {
  const props = shape?.feature?.properties || {}
  const name = String(props.name || '未命名').trim()
  const code = String(props.code || '').trim()
  const sideYear = sideIndex === 1 ? to.value : year.value
  const levelName = LEVEL_ARIA[props.level] || LEVEL_ARIA[level.value] || ''
  return [
    `${sideYear} 年${sideIndex === 1 ? '右侧' : '左侧'}`,
    name,
    levelName,
    code ? `代码 ${code}` : ''
  ].filter(Boolean).join('，')
}

function isShapeSelected(feature, sideIndex) {
  if (!selected.value || selected.value.side !== sideIndex) return false
  if (!isSelectableFeature(feature)) return false
  return selected.value.feature === feature || featureIdOf(selected.value.feature) === featureIdOf(feature)
}

function onShapeKeydown(event, feature, sideIndex) {
  if (event.defaultPrevented) return
  if (event.key === 'Enter' || event.key === ' ' || event.key === 'Spacebar') {
    event.preventDefault()
    event.stopPropagation()
    selectFeature(feature, sideIndex)
    return
  }
  if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    return
  }
  const navKeys = ['ArrowRight', 'ArrowDown', 'ArrowLeft', 'ArrowUp', 'Home', 'End']
  if (!navKeys.includes(event.key)) return
  const layer = event.currentTarget?.closest?.('svg.map-layer')
  if (!layer) return
  const paths = [...layer.querySelectorAll(':scope > path[role="button"]')]
  if (!paths.length) return
  const current = paths.indexOf(event.currentTarget)
  const base = current < 0 ? 0 : current
  let next = base
  if (event.key === 'ArrowRight' || event.key === 'ArrowDown') next = (base + 1) % paths.length
  else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') next = (base - 1 + paths.length) % paths.length
  else if (event.key === 'Home') next = 0
  else if (event.key === 'End') next = paths.length - 1
  event.preventDefault()
  event.stopPropagation()
  paths[next]?.focus()
}

function selectedDetailKey() {
  const current = selected.value
  if (!current) return ''
  const props = current.feature?.properties || {}
  return `${current.side}|${featureIdOf(current.feature)}|${props.code || ''}|${props.name || ''}`
}

// 可见详情焦点转移：选中要素后区域信息变为可见时，将焦点移入详情区域；
// 选择被清除时若焦点仍在详情内，恢复到原触发元素或地图容器。
watch(() => selectedDetailKey(), async (key, previous) => {
  if (typeof document === 'undefined') return
  if (!key) {
    if (!previous) return
    const panel = detailPanel.value
    const active = document.activeElement
    if (panel && active && (active === panel || panel.contains(active))) {
      const target = detailReturnFocus
      detailReturnFocus = null
      await nextTick()
      if (typeof document === 'undefined') return
      if (target?.isConnected && typeof target.focus === 'function') target.focus()
      else mapElement.value?.focus?.({ preventScroll: true })
    } else {
      detailReturnFocus = null
    }
    return
  }
  if (key === previous) return
  const active = document.activeElement
  detailReturnFocus = active && active !== document.body ? active : null
  await nextTick()
  if (typeof document === 'undefined' || selectedDetailKey() !== key) return
  const panel = detailPanel.value
  if (!panel) return
  if (!panel.contains(document.activeElement)) panel.focus()
})
// 仅名录成员与已审叠加报告都只按接口真实返回解析；不猜测、不把概览算进原图。
function normalizeCatalogueOnlyIds(value, features) {
  if (!Array.isArray(value) || !Array.isArray(features)) return []
  const present = new Set(features.map(featureIdOf).filter(Boolean))
  const seen = new Set()
  const out = []
  for (const item of value) {
    if (typeof item !== 'string') continue
    const id = item.trim()
    if (!id || seen.has(id) || !present.has(id)) continue
    seen.add(id)
    out.push(id)
  }
  return out
}
function normalizeReviewedOverlay(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  const statuses = ['none', 'applied', 'legacy', 'conflict']
  const status = statuses.includes(String(value.status)) ? String(value.status) : 'none'
  const toCount = (raw) => {
    const number = Number(raw)
    return Number.isFinite(number) && number > 0 ? Math.trunc(number) : 0
  }
  const report = {
    applied: Boolean(value.applied) && status === 'applied',
    status,
    count: toCount(value.count),
    scopeCount: toCount(value.scopeCount)
  }
  if (value.legacySource != null && String(value.legacySource) !== '') report.legacySource = String(value.legacySource)
  return report
}
function nullGeometryCount(features) {
  if (!Array.isArray(features)) return 0
  let count = 0
  for (const feature of features) if (!feature || !feature.geometry) count++
  return count
}
function projectPoint(pos) {
  if (!Array.isArray(pos) || pos.length < 2) return null
  const lon = Number(pos[0]), lat = Number(pos[1])
  if (!Number.isFinite(lon) || !Number.isFinite(lat)) return null
  if (lon < -180 || lon > 180 || lat < -90 || lat > 90) return null
  const [x, y] = project(lon, lat)
  return Number.isFinite(x) && Number.isFinite(y) ? [x, y] : null
}
// 原精度几何只读：按 raw geometry 引用缓存投影与 path 构造，避免 Compare 首绘/交换/
// 重复视图对同一 native 几何重复 projectPolygonRings/buildShape；不修改或简化源坐标。
const projectedGeometryCache = new WeakMap()
const shapeCoreCache = new WeakMap()
function rawGeometryOf(geometry) {
  if (!geometry || typeof geometry !== 'object') return null
  const raw = toRaw(geometry)
  return raw && typeof raw === 'object' ? raw : null
}
function projectPolygonRings(geometry) {
  const rawGeometry = rawGeometryOf(geometry)
  if (!rawGeometry) return []
  const cached = projectedGeometryCache.get(rawGeometry)
  if (cached) return cached
  const polygons = rawGeometry.type === 'Polygon' ? [rawGeometry.coordinates] : rawGeometry.type === 'MultiPolygon' ? rawGeometry.coordinates : []
  const result = []
  for (const polygon of polygons || []) {
    if (!Array.isArray(polygon) || !polygon.length) continue
    const rings = []
    for (const ring of polygon) {
      if (!Array.isArray(ring)) continue
      const points = []
      for (const pos of ring) {
        const point = projectPoint(pos)
        if (!point) continue
        const last = points[points.length - 1]
        if (last && Math.abs(last[0] - point[0]) < 1e-9 && Math.abs(last[1] - point[1]) < 1e-9) continue
        points.push(point)
      }
      if (points.length > 1) {
        const first = points[0], last = points[points.length - 1]
        if (Math.abs(first[0] - last[0]) < 1e-9 && Math.abs(first[1] - last[1]) < 1e-9) points.pop()
      }
      if (points.length >= 3) rings.push(points)
    }
    if (rings.length) result.push(rings)
  }
  projectedGeometryCache.set(rawGeometry, result)
  return result
}
function buildShapeCore(geometry) {
  const rawGeometry = rawGeometryOf(geometry)
  if (!rawGeometry) return { path: '', parts: [] }
  const cached = shapeCoreCache.get(rawGeometry)
  if (cached) return cached
  const polygons = projectPolygonRings(rawGeometry)
  const pathParts = []
  const parts = []
  for (const rings of polygons) {
    const d = rings.map(ring => ring.map((p, i) => `${i ? 'L' : 'M'}${fmtCoord(p[0])},${fmtCoord(p[1])}`).join('') + 'Z').join('')
    if (!d) continue
    pathParts.push(d)
    const outer = rings[0]
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
    for (const point of outer) {
      minX = Math.min(minX, point[0]); maxX = Math.max(maxX, point[0])
      minY = Math.min(minY, point[1]); maxY = Math.max(maxY, point[1])
    }
    if (Number.isFinite(minX)) parts.push({ polygon: rings, bounds: [minX, minY, maxX, maxY] })
  }
  const core = { path: pathParts.join(''), parts }
  shapeCoreCache.set(rawGeometry, core)
  return core
}
function buildShape(feature, index) {
  const core = buildShapeCore(feature.geometry)
  return { feature, path: core.path, parts: core.parts, key: `${feature.properties?.featureId ?? feature.properties?.code ?? index}-${index}` }
}
function insideRing(x, y, ring) {
  let inside = false
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const xi = ring[i][0], yi = ring[i][1], xj = ring[j][0], yj = ring[j][1]
    if ((yi > y) !== (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi) inside = !inside
  }
  return inside
}
function insidePolygon(x, y, polygon) {
  return insideRing(x, y, polygon[0]) && !polygon.slice(1).some(ring => insideRing(x, y, ring))
}
// 仅名录成员（边界待核）默认不绘制、不参与标签定位与视野适配，但身份信息保留在 data 中。
const shapes = computed(() => data.value.map((features, sideIndex) => {
  const catalogue = new Set(Array.isArray(sides.value[sideIndex]?.catalogueOnlyIds) ? sides.value[sideIndex].catalogueOnlyIds : [])
  return features
    .filter((feature) => !catalogue.has(featureIdOf(feature)))
    .map(buildShape)
    .filter((shape) => shape.path)
}))
// 仅填色辅助载体：保留 shapes 绘制与范围完整性，从可交互面与标签中排除。
const selectableShapes = computed(() => shapes.value.map((side) => side.filter((shape) => isSelectableFeature(shape.feature))))
const displayOnlyShapes = computed(() => shapes.value.map((side) => side.filter((shape) => !isSelectableFeature(shape.feature))))
// Search only the visible, unclipped portion of each polygon; never place an anchor in a hole.
const labels = computed(() => {
  const { width, height } = mapSize.value
  const [vx, vy, vw, vh] = view.value
  if (!width || !height) return [[], []]
  const scale = Math.min(width / vw, height / vh)
  const ox = (width - vw * scale) / 2, oy = (height - vh * scale) / 2
  const cut = width * split.value / 100
  return selectableShapes.value.map((side, sideIndex) => {
    if (singleYearView.value && sideIndex === 1) return []
    const left = singleYearView.value ? 8 : (sideIndex ? cut + 24 : 8)
    const right = singleYearView.value ? width - 8 : (sideIndex ? width - 8 : cut - 24)
    const placed = []
    const ordered = [...side].sort((a, b) => {
      const priority = s => /^(莱芜市|济南市)$/.test(s.feature.properties?.name || '') ? 1 : 0
      return priority(b) - priority(a)
    })
    for (const shape of ordered) {
      const name = String(shape.feature.properties?.name || '').trim()
      if (!name) continue
      const textWidth = Math.max(32, [...name].length * 13 + 8)
      if (right - left < textWidth) continue
      let best = null
      for (const part of shape.parts) {
        const [minX, minY, maxX, maxY] = part.bounds
        const x0 = Math.max(ox + (minX - vx) * scale, left + textWidth / 2)
        const x1 = Math.min(ox + (maxX - vx) * scale, right - textWidth / 2)
        const y0 = Math.max(oy + (minY - vy) * scale, 58)
        const y1 = Math.min(oy + (maxY - vy) * scale, height - 38)
        if (x1 <= x0 || y1 <= y0) continue
        // Center-first sampling gives an interior anchor even for concave polygons.
        for (let row = 0; row < 9; row++) for (let col = 0; col < 9; col++) {
          const px = x0 + (col + 0.5) * (x1 - x0) / 9
          const py = y0 + (row + 0.5) * (y1 - y0) / 9
          if (placed.some(p => Math.abs(p.x - px) < (p.width + textWidth) / 2 + 12 && Math.abs(p.y - py) < 25)) continue
          if (!insidePolygon(vx + (px - ox) / scale, vy + (py - oy) / scale, part.polygon)) continue
          const score = Math.min(px - x0, x1 - px, py - y0, y1 - py)
          if (!best || score > best.score) best = { x: px, y: py, width: textWidth, score, name, key: shape.key }
        }
      }
      if (best) placed.push(best)
    }
    return placed
  })
})
const showLaiwuNote = computed(() => province.value === '370000' && level.value === 'prefecture' && year.value === 2018 && to.value === 2019 && !loading.value && data.value[0].some(f => f.properties?.name === '莱芜市') && data.value[0].some(f => f.properties?.name === '济南市') && data.value[1].some(f => f.properties?.name === '济南市') && !data.value[1].some(f => f.properties?.name === '莱芜市'))
function fit() {
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
  for (const side of shapes.value) for (const shape of side) for (const part of shape.parts) {
    const [partMinX, partMinY, partMaxX, partMaxY] = part.bounds
    if (!Number.isFinite(partMinX)) continue
    minX = Math.min(minX, partMinX); maxX = Math.max(maxX, partMaxX)
    minY = Math.min(minY, partMinY); maxY = Math.max(maxY, partMaxY)
  }
  // 全国范围纳入十段线包围盒，初始/全图视图不截断；具体省份（小区）不拉远。
  if (province.value === 'all' && maritimeBounds) {
    minX = Math.min(minX, maritimeBounds[0]); maxX = Math.max(maxX, maritimeBounds[2])
    minY = Math.min(minY, maritimeBounds[1]); maxY = Math.max(maxY, maritimeBounds[3])
  }
  if (Number.isFinite(minX)) {
    const w = Math.max(maxX - minX, 0.1), h = Math.max(maxY - minY, 0.1)
    view.value = [minX - w * 0.08, minY - h * 0.08, w * 1.16, h * 1.16]
  }
}
function zoom(factor) {
  const [x, y, w, h] = view.value
  const nextW = Math.max(0.02, Math.min(30000, w * factor))
  const scale = nextW / w
  view.value = [x + (w - nextW) / 2, y + (h - h * scale) / 2, nextW, h * scale]
}
function startPan(event) {
  if (event.button !== 0 || event.target.closest?.('button, input')) return
  drag = { x: event.clientX, y: event.clientY, view: [...view.value], moved: false }
}
function movePan(event) {
  if (!drag || !mapElement.value) return
  const rect = mapElement.value.getBoundingClientRect()
  const [x, y, w, h] = drag.view
  // SVG uses xMidYMid meet: one map unit has the same screen scale on both axes.
  const scale = Math.min(rect.width / w, rect.height / h)
  const dx = event.clientX - drag.x, dy = event.clientY - drag.y
  if (Math.abs(dx) + Math.abs(dy) > 3 && !drag.moved) {
    drag.moved = true
    event.currentTarget.setPointerCapture(event.pointerId)
  }
  if (drag.moved) view.value = [x - dx / scale, y - dy / scale, w, h]
}
function moveSplit(event) {
  const rect = mapElement.value?.getBoundingClientRect()
  if (rect?.width) split.value = Math.max(0, Math.min(100, Math.round((event.clientX - rect.left) / rect.width * 100)))
}
function startSplit(event) {
  event.currentTarget.setPointerCapture(event.pointerId)
  moveSplit(event)
}
function splitKey(event) {
  if (event.key === 'ArrowLeft' || event.key === 'ArrowDown') split.value = Math.max(0, split.value - 2)
  else if (event.key === 'ArrowRight' || event.key === 'ArrowUp') split.value = Math.min(100, split.value + 2)
  else if (event.key === 'Home') split.value = 0
  else if (event.key === 'End') split.value = 100
  else return
  event.preventDefault()
}
let suppressClick = false
function endPan() { if (drag?.moved) { suppressClick = true; setTimeout(() => { suppressClick = false }, 0) } drag = null }
function selectFeature(feature, side) {
  if (!isSelectableFeature(feature)) return
  if (sides.value[side]?.loading || suppressClick || drag?.moved) return
  selected.value = { feature, side }
  loadFocusedNative(side)
}
const counterpart = computed(() => {
  const current = selected.value
  if (!current || !isSelectableFeature(current.feature)) return null
  const code = String(current.feature.properties?.code || '')
  if (!code) return null
  const matches = data.value[1 - current.side].filter(f => (
    isSelectableFeature(f) && String(f.properties?.code || '') === code
  ))
  return matches.length === 1 ? matches[0] : null
})
const COMPARE_LEVEL_LABELS = Object.freeze({ province: '省级', prefecture: '地级', county: '县级' })
function comparePublicProperties(properties) {
  const picked = pickPublicProperties(properties)
  if (Object.prototype.hasOwnProperty.call(picked, 'level') && picked.level != null) {
    const key = String(picked.level).trim()
    if (Object.prototype.hasOwnProperty.call(COMPARE_LEVEL_LABELS, key)) picked.level = COMPARE_LEVEL_LABELS[key]
  }
  return picked
}
function blankPublicProperties() {
  const out = {}
  for (const field of PUBLIC_FEATURE_FIELDS) out[field] = null
  return out
}
const counterpartProps = computed(() => counterpart.value
  ? comparePublicProperties(counterpart.value.properties)
  : blankPublicProperties())
const selectedProps = computed(() => comparePublicProperties(selected.value?.feature?.properties))
const selectedYear = computed(() => selected.value?.side === 1 ? to.value : year.value)
const counterpartSideYear = computed(() => selected.value?.side === 1 ? year.value : to.value)
const selectedPropsYear = computed(() => selectedProps.value.year ?? selectedYear.value)
const counterpartPropsYear = computed(() => counterpartProps.value.year ?? counterpartSideYear.value)
const counterpartPropsLabel = computed(() => counterpart.value
  ? `${counterpartPropsYear.value} 年公开属性`
  : '另一年份公开属性（未匹配，留空）')
const selectedFeatureId = computed(() => String(selectedProps.value.featureId ?? ''))
const fullYearTargetYear = computed(() => {
  const raw = selected.value ? selectedYear.value : year.value
  if (raw === null || raw === undefined || raw === '') return null
  const parsed = Number(raw)
  return Number.isInteger(parsed) ? parsed : null
})
function normalizeAvailabilityYears(raw) {
  const seen = new Set()
  for (const value of Array.isArray(raw) ? raw : []) {
    const parsed = Number(value)
    if (Number.isInteger(parsed) && parsed >= 1949 && parsed <= 2026) seen.add(parsed)
  }
  return [...seen].sort((a, b) => a - b)
}
function availabilityPrecision(payload, headerPrecision) {
  const value = (raw) => typeof raw === 'string' && raw.trim().toLowerCase() === 'native'
  const rows = Array.isArray(payload && payload.files) ? payload.files : []
  return value(payload && payload.precision) || value(headerPrecision) || rows.some((row) => value(row && row.precision))
}
function validAvailabilityRow(raw, year) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return false
  if (!Number.isSafeInteger(raw.bytes) || raw.bytes <= 0) return false
  const rawUrl = typeof raw.url === 'string' ? raw.url.trim() : ''
  if (!rawUrl.startsWith('/api/download?')) return false
  try {
    const parsed = new URL(rawUrl, 'https://example.invalid')
    if (parsed.origin !== 'https://example.invalid' || parsed.pathname !== '/api/download' || parsed.hash) return false
    if (parsed.searchParams.get('year') !== String(year)) return false
  } catch {
    return false
  }
  return true
}
function formatAvailabilityRanges(years) {
  const sorted = normalizeAvailabilityYears(years)
  if (!sorted.length) return ''
  const ranges = []
  let start = sorted[0]
  let prev = sorted[0]
  for (let index = 1; index <= sorted.length; index += 1) {
    const current = sorted[index]
    if (current === prev + 1) { prev = current; continue }
    ranges.push(start === prev ? String(start) : `${start}–${prev}`)
    start = current
    prev = current
  }
  return ranges.join('、')
}
async function loadDownloadAvailability() {
  const id = ++downloadRequestId
  downloadController?.abort()
  const controller = new AbortController()
  downloadController = controller
  downloadState.value = 'loading'
  downloadYears.value = []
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
      scopeYears = normalizeAvailabilityYears(payload.scope.availableYears)
    }
    const headerPrecision = response.headers && typeof response.headers.get === 'function'
      ? response.headers.get('X-CTAmap-Precision')
      : ''
    if (!availabilityPrecision(payload, headerPrecision)) throw new Error('下载清单未标注原始精度')
    const rows = new Set()
    for (const raw of payload.files) {
      const rowYear = Number(raw && raw.year)
      if (!Number.isInteger(rowYear) || rowYear < 1949 || rowYear > 2026) continue
      if (validAvailabilityRow(raw, rowYear)) rows.add(rowYear)
    }
    const rowYears = [...rows].sort((a, b) => a - b)
    const available = scopeYears !== null ? scopeYears.filter((value) => rows.has(value)) : rowYears
    if (disposed || id !== downloadRequestId) return
    downloadYears.value = available
    downloadState.value = 'ready'
  } catch (error) {
    if (disposed || id !== downloadRequestId || isAborted(error, controller.signal)) return
    downloadError.value = '下载范围暂不可用，请稍后重试'
    downloadYears.value = []
    downloadState.value = 'error'
  }
}
const fullYearDownloadAvailable = computed(() => {
  const target = fullYearTargetYear.value
  return downloadState.value === 'ready'
    && Number.isInteger(target)
    && downloadYears.value.includes(target)
})
const fullYearDownloadUrl = computed(() => {
  if (!fullYearDownloadAvailable.value) return ''
  return `/api/download?${new URLSearchParams({ year: String(fullYearTargetYear.value) })}`
})
const fullYearDownloadStatusText = computed(() => {
  if (downloadState.value === 'loading') return '正在读取可下载年份…'
  if (downloadState.value === 'error') return downloadError.value || '下载范围暂不可用，请稍后重试。'
  if (fullYearDownloadAvailable.value) return ''
  if (downloadState.value !== 'ready') return '下载范围尚未确认，请稍后重试。'
  const target = fullYearTargetYear.value
  if (downloadYears.value.length) {
    if (target === null) return `当前可下载全年数据：${formatAvailabilityRanges(downloadYears.value)}；请先选择年份。`
    return `当前可下载全年数据：${formatAvailabilityRanges(downloadYears.value)}；${target} 年暂未开放下载。`
  }
  return '当前暂无可下载的全年数据。'
})
const changesUrl = computed(() => {
  const name = String(selectedProps.value.name || '').trim()
  return name ? `/changes/?${new URLSearchParams({ q: name })}` : null
})
function targetUrl(path) {
  const p = new URLSearchParams({ year: String(selected.value?.side === 1 ? to.value : year.value), province: province.value, level: level.value })
  if (selectedProps.value.code) p.set('code', String(selectedProps.value.code))
  if (selectedProps.value.featureId) p.set('featureId', String(selectedProps.value.featureId))
  return `${path}/?${p}`
}
function isAborted(error, signal) {
  return Boolean(signal?.aborted || error?.aborted || error?.name === 'AbortError')
}
function createAbortError() {
  return Object.assign(new Error('已取消'), { name: 'AbortError', aborted: true })
}
function createStaleVersionError(expected, actual) {
  const error = new Error(`原始精度数据版本已变更（期望 ${expected || '空'}，收到 ${actual || '空'}）`)
  error.code = 'stale_root_version'
  error.expectedRootVersion = expected || ''
  error.actualRootVersion = actual || ''
  return error
}
function createMissingRootVersionError() {
  const error = new Error('原始精度数据缺少必需版本 rootVersion')
  error.code = 'missing_root_version'
  return error
}
function isStaleVersionError(error) {
  return error?.code === 'stale_root_version' ||
    error?.code === 'missing_root_version' ||
    /数据版本已变更|版本与当前根不一致|根版本.*不一致|缺少.*rootVersion/.test(String(error?.message || ''))
}
function versionFailureNote(error) {
  const missing = error?.code === 'missing_root_version' || /缺少.*rootVersion/.test(String(error?.message || ''))
  return missing ? '地图数据暂时不可用，请重新加载' : '地图数据已更新，请重新加载'
}
// 公用依赖 atlas/api.js 唯一约定：prepareNativeFeatures(signal) 校验并返回 { rootVersion, ... } 元数据。
async function prepareNativeRoot(signal) {
  if (signal?.aborted) throw createAbortError()
  const meta = await atlasApi.prepareNativeFeatures(signal)
  if (signal?.aborted) throw createAbortError()
  const rootVersion = typeof meta?.rootVersion === 'string' ? meta.rootVersion.trim() : ''
  if (!rootVersion) throw createMissingRootVersionError()
  return { rootVersion, meta }
}
function nativeRequestArgs(base, rootVersion) {
  const request = { ...base }
  if (rootVersion) request.rootVersion = rootVersion
  return request
}
function verifyResponseRootVersion(result, expectedRootVersion) {
  if (!expectedRootVersion || !result || typeof result !== 'object' || result.rejected) return
  const actual = typeof result.rootVersion === 'string' ? result.rootVersion.trim() : ''
  if (!actual) throw createMissingRootVersionError()
  if (actual !== expectedRootVersion) throw createStaleVersionError(expectedRootVersion, actual)
}
async function requestFeatures(sideYear, signal, rootVersion = '', scopeSnapshot = null) {
  const levelValue = scopeSnapshot?.level ?? level.value
  const provinceValue = scopeSnapshot?.province ?? province.value
  // 省级单省也直接请求该省（不再请求全国 all 后在客户端过滤）
  const provinceParam = provinceValue
  const native = typeof atlasApi.fetchNativeFeatures === 'function'
  const emptyMeta = {
    catalogueOnlyIds: [],
    reviewedOverlay: null,
    historicalReference: false,
    precisionNote: '',
    warnings: [],
    raw: null
  }
  if (!native) {
    logCompareFailure('原始精度接口缺失', { year: sideYear, level: levelValue, province: provinceValue })
    return { ...emptyMeta, features: [], precision: '', useNative: true, unavailableNote: COMPARE_LOAD_FAILED_HINT, unavailableKind: 'unavailable' }
  }
  // 全国地级/县级不能整国请求原始精度：明确范围过大状态，不使用概览替代。
  if (provinceValue === 'all' && levelValue !== 'province') {
    return {
      ...emptyMeta,
      features: [],
      precision: '',
      useNative: true,
      unavailableNote: '全国地级/县级原始精度范围过大，请选择省份后查看原始精度',
      unavailableKind: 'too_large'
    }
  }
  if (signal?.aborted) throw createAbortError()
  const result = await atlasApi.fetchNativeFeatures(nativeRequestArgs({
    year: sideYear,
    level: levelValue,
    province: provinceParam
  }, rootVersion), signal)
  if (signal?.aborted) throw createAbortError()
  verifyResponseRootVersion(result, rootVersion)
  const precision = String(result?.precision ?? '').trim().toLowerCase()
  let features = Array.isArray(result?.features) ? result.features : []
  if (levelValue === 'province' && /^\d{6}$/.test(provinceValue)) {
    features = features.filter((feature) => {
      const props = feature?.properties || {}
      return String(props.code ?? feature?.code ?? '') === provinceValue ||
        String(props.provinceCode ?? feature?.provinceCode ?? '') === provinceValue
    })
  }
  const meta = {
    precision,
    useNative: true,
    catalogueOnlyIds: Array.isArray(result?.catalogueOnlyIds) ? result.catalogueOnlyIds : [],
    reviewedOverlay: result?.reviewedOverlay && typeof result.reviewedOverlay === 'object' ? result.reviewedOverlay : null,
    historicalReference: Boolean(result?.historicalReference),
    precisionNote: result?.precisionNote == null ? '' : String(result.precisionNote),
    warnings: publicCompareWarnings(result?.warnings),
    ...nativeContractMeta(result),
    requestedProvince: provinceParam,
    requestedScope: { year: sideYear, level: levelValue, province: provinceParam },
    raw: result
  }
  if (result?.rejected) {
    const rejectionNote = publicCompareWarnings(result?.warnings)[0] || '当前数据请求未能完成'
    logCompareFailure('原始精度请求被拒绝', { year: sideYear, level: levelValue, province: provinceValue, rejectionNote })
    const tooLarge = isOversizedText(rejectionNote)
    return { ...meta, features: [], unavailableNote: tooLarge ? rejectionNote : COMPARE_LOAD_FAILED_HINT, unavailableKind: tooLarge ? 'too_large' : 'unavailable' }
  }
  if (precision !== 'native') {
    // 只承认接口明确返回的 native；非 native 响应不进入渲染，避免概览等精度补位。
    logCompareFailure('原始精度响应未返回 native', { year: sideYear, level: levelValue, province: provinceValue, precision })
    return { ...meta, features: [], unavailableNote: COMPARE_LOAD_FAILED_HINT, unavailableKind: 'unavailable' }
  }
  return { ...meta, features }
}
function nativeContractMeta(result) {
  return {
    rootVersion: typeof result?.rootVersion === 'string' ? result.rootVersion.trim() : '',
    scope: result?.scope == null ? '' : String(result.scope),
    fullCoverage: typeof result?.fullCoverage === 'boolean' ? result.fullCoverage : null,
    partial: typeof result?.partial === 'boolean' ? result.partial : null,
    previewOnly: result?.previewOnly === true,
    coverage: result?.coverage && typeof result.coverage === 'object' && !Array.isArray(result.coverage) ? result.coverage : null,
    overlay: result?.overlay && typeof result.overlay === 'object' && !Array.isArray(result.overlay) ? result.overlay : null
  }
}
function partialCoverageNote() {
  // 局部范围只显示面向读者的简洁说明，不暴露内部范围串或请求参数，也不宣称全国或完整。
  return '局部范围原始精度：仅覆盖当前开放范围，不宣称全国或完整'
}
function nativeContractState(meta, requestedProvince, requestedScope = null) {
  if (!meta.rootVersion) return { ok: false, state: 'unavailable', note: CONTRACT_INVALID_NOTE }
  if (typeof meta.fullCoverage !== 'boolean') return { ok: false, state: 'unavailable', note: CONTRACT_INVALID_NOTE }
  if (meta.fullCoverage === true) {
    if (meta.partial === true) return { ok: false, state: 'unavailable', note: CONTRACT_CONFLICT_NOTE }
    return { ok: true, state: 'native', note: '' }
  }
  if (meta.partial !== true) return { ok: false, state: 'unavailable', note: CONTRACT_INVALID_NOTE }
  const coverage = meta.coverage
  if (!coverage || coverage.complete === true || coverage.fullCoverage === true || coverage.notNationwide === false) {
    return { ok: false, state: 'unavailable', note: CONTRACT_INVALID_NOTE }
  }
  if (String(requestedProvince) === 'all') {
    const scope = requestedScope || {}
    const scopeYear = Number(scope.year)
    const scopeLevel = String(scope.level || '')
    const scopeProvince = String(scope.province || requestedProvince)
    const declaredComplete = Number.isInteger(scopeYear) && typeof atlasApi.nativeAllowsCompleteScopeAll === 'function' &&
      atlasApi.nativeAllowsCompleteScopeAll(meta, scopeYear, scopeLevel, scopeProvince)
    if (!declaredComplete) {
      return { ok: false, state: 'partial_unavailable', note: '局部范围原始精度：当前未覆盖全国范围，不宣称全国或完整' }
    }
  }
  return { ok: true, state: 'partial', note: partialCoverageNote(meta, requestedProvince) }
}
function isPartialNationwideError(error) {
  const status = Number(error?.status ?? error?.response?.status ?? 0)
  const code = String(error?.code ?? error?.payload?.code ?? error?.response?.code ?? '')
  const message = String(error?.message || '')
  return status === 409 || code === 'partial_coverage_nationwide_unavailable' || /partial_coverage_nationwide_unavailable|当前根仅声明有限局部覆盖|当前版本仅声明有限局部覆盖|局部覆盖（全国(?:不可用|范围未覆盖)）/.test(message)
}
function classifySideState(features, precision, useNative, meta = {}) {
  const catalogueOnlyIds = normalizeCatalogueOnlyIds(meta.catalogueOnlyIds, features)
  const catalogue = new Set(catalogueOnlyIds)
  const drawable = features.filter((feature) => !catalogue.has(featureIdOf(feature)))
  const geometryCount = countGeometry(drawable)
  const featureCount = features.length
  const base = {
    loading: false,
    featureCount,
    catalogueOnlyIds,
    reviewedOverlay: normalizeReviewedOverlay(meta.reviewedOverlay),
    historicalReference: Boolean(meta.historicalReference),
    precisionNote: meta.precisionNote == null ? '' : String(meta.precisionNote),
    warnings: publicCompareWarnings(meta.warnings),
    nullGeometryCount: nullGeometryCount(features),
    rootVersion: typeof meta.rootVersion === 'string' ? meta.rootVersion.trim() : '',
    scope: meta.scope == null ? '' : String(meta.scope),
    focusNote: ''
  }
  if (meta.unavailableNote) {
    const unavailableState = meta.unavailableKind === 'too_large' ? 'too_large' : 'unavailable'
    return { ...base, precision: unavailableState, note: String(meta.unavailableNote), hasGeometry: false }
  }
  if (!featureCount) {
    return { ...base, precision: 'empty', emptyKind: 'no-data', note: meta.emptyNote || '该年该范围没有返回要素', hasGeometry: false }
  }
  if (geometryCount === 0) {
    // 全部为仅名录成员（边界待核）时默认不绘制；这与原始空几何不是同一回事，说明分开。
    const allCatalogue = drawable.length === 0 && catalogueOnlyIds.length > 0
    return {
      ...base,
      precision: 'empty',
      emptyKind: allCatalogue ? 'catalogue' : 'no-geometry',
      note: allCatalogue ? '仅名录成员默认不绘制（边界待核）' : '该年返回的要素均无可用边界几何',
      hasGeometry: false
    }
  }
  // 7777 实际覆盖合同：只有 precision=native && fullCoverage===true && partial!==true 才可标为完整原始精度；
  // fullCoverage=false + partial=true + 有效 coverage 为局部原始精度；缺标志/含糊标志 fail-closed 为不可用。
  const contractState = nativeContractState(nativeContractMeta(meta), meta.requestedProvince, meta.requestedScope)
  if (!contractState.ok) {
    return {
      ...base,
      precision: contractState.state === 'partial_unavailable' ? 'partial_unavailable' : 'unavailable',
      note: contractState.note,
      hasGeometry: false
    }
  }
  if (precision === 'native') {
    if (contractState.state === 'partial') {
      const notes = [contractState.note, meta.partialNote, meta.precisionNote, ...(base.warnings || [])].filter(Boolean)
      return { ...base, precision: 'partial', note: notes.join('；') || '局部范围原始精度：仅覆盖当前开放范围，不宣称全国或完整', hasGeometry: true }
    }
    return { ...base, precision: 'native', note: '', hasGeometry: true }
  }
  if (precision === 'partial') {
    const notes = [contractState.state === 'partial' ? contractState.note : '', meta.partialNote || '可见省原始精度；其余区域未加载，不使用概览替代'].filter(Boolean)
    return { ...base, precision: 'partial', note: notes.join('；'), hasGeometry: true }
  }
  // 请求原始精度但接口未返回 native：不得把可用几何或概览几何当作原图。
  return { ...base, precision: 'unavailable', note: COMPARE_LOAD_FAILED_HINT, hasGeometry: false }
}
function nativeScopeMatches(result, { year, level, province }, expectedRootVersion = '') {
  if (!result || result.rejected || !Array.isArray(result.features)) return false
  if (String(result.precision ?? '').trim().toLowerCase() !== 'native') return false
  if (Number(result.year) !== Number(year)) return false
  if (String(result.level ?? '') !== String(level)) return false
  if (String(result.province ?? '') !== String(province)) return false
  if (expectedRootVersion) {
    const actual = typeof result.rootVersion === 'string' ? result.rootVersion.trim() : ''
    if (!actual || actual !== expectedRootVersion) return false
  }
  if (!nativeContractState(nativeContractMeta(result), province, { year, level, province }).ok) return false
  return true
}
function denseBatchAbortError() {
  return createAbortError()
}
function isEmptyNativeError(error) {
  return /原始精度数据为空/.test(String(error?.message || ''))
}
function emptyNativeResult(sideYear, levelValue, code, reason = 'empty', rootVersion = '') {
  return {
    year: sideYear, level: levelValue, province: code, precision: 'native',
    features: [], warnings: [], catalogueOnlyIds: [], reviewedOverlay: null,
    historicalReference: false, precisionNote: '', rejected: false, emptyKind: reason,
    rootVersion: String(rootVersion || '').trim()
  }
}
// 每侧按同一可见省集合请求同年 native：并发受限、真实 api.js 做严格校验、AbortSignal 取消迟到。
// 某省不在该年目录时仍按同 scope 请求（可能存在原始回退要素），不预设为空/不可用；
// 若该期原生成功但无要素（真实 api.js 以“原始精度数据为空”拒绝）且该年目录无此省，归为“空”，
// 而 HTTP/网络/非 native 等错误仍归为不可用/失败。
async function fetchNativeProvinceBatch(sideYear, levelValue, codes, signal, sideCatalogCodes = null, rootVersion = '') {
  const results = []
  const failed = []
  let cursor = 0
  async function worker() {
    while (cursor < codes.length) {
      const code = codes[cursor++]
      if (signal?.aborted) throw denseBatchAbortError()
      try {
        const result = await atlasApi.fetchNativeFeatures(nativeRequestArgs({
          year: sideYear,
          level: levelValue,
          province: code
        }, rootVersion), signal)
        if (signal?.aborted) throw denseBatchAbortError()
        verifyResponseRootVersion(result, rootVersion)
        if (!nativeScopeMatches(result, { year: sideYear, level: levelValue, province: code }, rootVersion)) {
          throw new Error('地图数据校验未通过，请重新加载')
        }
        if (!result.features.length) {
          if (sideCatalogCodes && !sideCatalogCodes.has(code)) {
            results.push({ code, result })
            continue
          }
          throw new Error('当前范围没有可显示的原始精度数据')
        }
        results.push({ code, result })
      } catch (error) {
        if (isAborted(error, signal)) throw error
        if (isEmptyNativeError(error) && sideCatalogCodes && !sideCatalogCodes.has(code)) {
          results.push({ code, result: emptyNativeResult(sideYear, levelValue, code, 'catalog-absent-native-empty', rootVersion) })
          continue
        }
        failed.push({ code, error })
      }
    }
  }
  const concurrency = Math.max(1, Math.min(NATIVE_BATCH_CONCURRENCY, codes.length))
  await Promise.all(Array.from({ length: concurrency }, () => worker()))
  results.sort((a, b) => codes.indexOf(a.code) - codes.indexOf(b.code))
  failed.sort((a, b) => codes.indexOf(a.code) - codes.indexOf(b.code))
  return { results, failed }
}
function mergeDenseBatchResults(batch) {
  const byId = new Map()
  const warnings = []
  const catalogue = new Set()
  let reviewedOverlay = null
  let historicalReference = false
  let precisionNote = ''
  let contract = null
  for (const { result } of batch.results) {
    if (result && !result.emptyKind) {
      const meta = nativeContractMeta(result)
      const contractState = nativeContractState(meta, '')
      if (contractState.ok) {
        if (!contract) contract = meta
        else if (contract.rootVersion !== meta.rootVersion || contract.scope !== meta.scope || contract.fullCoverage !== meta.fullCoverage || contract.partial !== meta.partial || contract.previewOnly !== meta.previewOnly) {
          throw new Error('地图数据校验未通过，请重新加载')
        }
      }
    }
    for (const feature of Array.isArray(result?.features) ? result.features : []) {
      const id = featureIdOf(feature)
      if (!id) throw new Error('地图数据校验未通过，请重新加载')
      if (byId.has(id)) throw new Error('地图数据校验未通过，请重新加载')
      byId.set(id, feature)
    }
    for (const id of Array.isArray(result?.catalogueOnlyIds) ? result.catalogueOnlyIds : []) {
      if (typeof id === 'string' && id.trim()) catalogue.add(id.trim())
    }
    for (const warning of publicCompareWarnings(result?.warnings)) {
      if (warning && !warnings.includes(warning)) warnings.push(warning)
    }
    if (!reviewedOverlay && result?.reviewedOverlay && typeof result.reviewedOverlay === 'object') reviewedOverlay = result.reviewedOverlay
    if (!precisionNote && result?.precisionNote) precisionNote = String(result.precisionNote)
    if (result?.historicalReference) historicalReference = true
  }
  return {
    features: [...byId.values()],
    warnings,
    catalogueOnlyIds: [...catalogue],
    reviewedOverlay,
    historicalReference,
    precisionNote,
    ...(contract || { rootVersion: '', scope: '', fullCoverage: null, partial: null, previewOnly: false, coverage: null, overlay: null }),
    requestedProvince: ''
  }
}
async function requestFocusedDenseBatch(sideYear, levelValue, codes, signal, sideCatalogCodes = null, rootVersion = '') {
  const batch = await fetchNativeProvinceBatch(sideYear, levelValue, codes, signal, sideCatalogCodes, rootVersion)
  if (signal?.aborted) throw denseBatchAbortError()
  if (!batch.results.length) throw batch.failed[0]?.error || new Error('原始精度暂时未能加载')
  const merged = mergeDenseBatchResults(batch)
  const failedCodes = batch.failed.map((item) => item.code)
  const loadedCodes = batch.results
    .filter((item) => Array.isArray(item.result?.features) && item.result.features.length > 0)
    .map((item) => item.code)
  const emptyCodes = batch.results
    .filter((item) => !Array.isArray(item.result?.features) || item.result.features.length === 0)
    .map((item) => item.code)
  // 没有要素又存在真实失败/不可用时按失败边处理，不把失败伪装成空数据
  if (!merged.features.length && failedCodes.length) throw batch.failed[0]?.error || new Error('原始精度暂时未能加载')
  const parts = []
  if (loadedCodes.length) parts.push(`可见省原始精度：${formatDenseProvinces(loadedCodes)}`)
  // 某省该年 native 成功返回 0 要素：明确标为“空”，不当作不可用；目录缺失本身也不预设为空/不可用
  if (emptyCodes.length) parts.push(`该年无要素（空）：${formatDenseProvinces(emptyCodes)}`)
  if (failedCodes.length) {
    logCompareFailure('部分省级原始精度未能加载', batch.failed.map((item) => ({ code: item.code, error: item.error?.message || String(item.error || '') })))
    parts.push(`暂时未能加载：${formatDenseProvinces(failedCodes)}`)
  }
  parts.push('其余区域未加载，不使用概览替代')
  const contractFields = {
    rootVersion: merged.rootVersion,
    scope: merged.scope,
    fullCoverage: merged.fullCoverage,
    partial: merged.partial,
    previewOnly: merged.previewOnly,
    coverage: merged.coverage,
    overlay: merged.overlay,
    requestedProvince: merged.requestedProvince
  }
  if (!merged.features.length) {
    return {
      features: [],
      precision: '',
      useNative: true,
      catalogueOnlyIds: merged.catalogueOnlyIds,
      reviewedOverlay: merged.reviewedOverlay,
      historicalReference: merged.historicalReference,
      precisionNote: merged.precisionNote,
      warnings: merged.warnings,
      emptyNote: parts.join('；'),
      ...contractFields
    }
  }
  return {
    features: merged.features,
    precision: 'partial',
    useNative: true,
    catalogueOnlyIds: merged.catalogueOnlyIds,
    reviewedOverlay: merged.reviewedOverlay,
    historicalReference: merged.historicalReference,
    precisionNote: merged.precisionNote,
    warnings: merged.warnings,
    partialNote: parts.join('；'),
    ...contractFields
  }
}
function mergeFeatures(sideIndex, incoming) {
  const byId = new Map()
  for (const feature of incoming) {
    const id = String(feature?.featureId ?? feature?.properties?.featureId ?? '')
    if (id) byId.set(id, feature)
  }
  if (!byId.size) return
  let changed = false
  const next = data.value[sideIndex].map((feature) => {
    const id = String(feature?.featureId ?? feature?.properties?.featureId ?? '')
    const replacement = byId.get(id)
    if (!replacement) return feature
    changed = true
    return replacement
  })
  if (!changed) return
  const nextData = [data.value[0], data.value[1]]
  nextData[sideIndex] = next
  data.value = nextData
  if (selected.value?.side === sideIndex) {
    const currentId = String(selected.value.feature?.featureId ?? selected.value.feature?.properties?.featureId ?? '')
    const updated = next.find((feature) => String(feature?.featureId ?? feature?.properties?.featureId ?? '') === currentId)
    if (updated) selected.value = { ...selected.value, feature: updated }
  }
}
let focusController = null
let focusToken = 0
let focusedKey = ''
function provinceCodeOf(feature) {
  const props = feature?.properties || {}
  const direct = String(props.provinceCode ?? feature?.provinceCode ?? '')
  if (/^\d{6}$/.test(direct)) return direct
  const code = String(props.code ?? feature?.code ?? '')
  if (/^\d{6}$/.test(code)) {
    if (level.value === 'province') return code
    if (level.value === 'prefecture' || level.value === 'county') return `${code.slice(0, 2)}0000`
  }
  return ''
}
function setSideState(sideIndex, patch) {
  const next = [sides.value[0], sides.value[1]]
  next[sideIndex] = { ...next[sideIndex], ...patch }
  sides.value = next
}
function logCompareFailure(context, detail) {
  if (typeof console !== 'undefined' && typeof console.warn === 'function') {
    console.warn(`[Compare] ${context}`, detail)
  }
}
function isOversizedText(value) {
  return /too.?large|oversized|超大|范围过大|范围太大|体积过大|数量过大|超出预算/.test(String(value || ''))
}
function isOversizedError(error) {
  const status = Number(error?.status ?? error?.response?.status ?? 0)
  const code = String(error?.code ?? error?.name ?? '').toLowerCase()
  return status === 413 || code === 'too_large' || isOversizedText(error?.message || '')
}
// 取消或超大请求不应被误报为原始精度失败；超大（413/too_large/范围过大）单独给出说明。
function focusFailureNote(error) {
  if (isOversizedError(error)) return '原始精度范围过大，请选择省份后重试'
  return COMPARE_LOAD_FAILED_HINT
}
// 已显示图层的侧：焦点请求失败只单独提示，不把图层精度标签从 native/partial 降级。
function setFocusFailureState(sideIndex, { precision = 'failed', note = COMPARE_LOAD_FAILED_HINT } = {}) {
  const existing = sides.value[sideIndex]
  const layerVisible = Boolean(existing?.hasGeometry) &&
    Array.isArray(data.value[sideIndex]) && data.value[sideIndex].length > 0
  if (layerVisible) {
    setSideState(sideIndex, { loading: false, focusNote: note })
    return
  }
  setSideState(sideIndex, { precision, note, loading: false, focusNote: '' })
}
async function loadFocusedNative(sideIndex) {
  // 全国地/县级仅对当前选区所属省份请求原始精度单要素，避免全国全量要素下载（不使用概览）。
  if (province.value !== 'all' || level.value === 'province') return
  if (typeof atlasApi.fetchNativeFeatures !== 'function') return
  // 该侧已完成原精度展开（precision=native）时避免点击属性再次重复聚焦请求。
  if (sides.value[sideIndex]?.precision === 'native') return
  const chosen = selected.value
  if (!chosen || chosen.side !== sideIndex) return
  const feature = chosen.feature
  const featureId = String(feature?.featureId ?? feature?.properties?.featureId ?? '')
  if (!featureId) return
  const focusProvince = provinceCodeOf(feature)
  if (!/^\d{6}$/.test(focusProvince)) return
  const sideYear = sideIndex === 1 ? to.value : year.value
  const key = `${sideIndex}|${sideYear}|${level.value}|${focusProvince}|${featureId}`
  if (key === focusedKey) return
  focusController?.abort()
  const local = new AbortController()
  focusController = local
  const token = ++focusToken
  const loadId = requestNumber
  const levelValue = level.value
  const sideRootVersion = sides.value[sideIndex]?.rootVersion || activeRootVersion
  setSideState(sideIndex, { loading: true, focusNote: '' })
  try {
    const result = await atlasApi.fetchNativeFeatures(nativeRequestArgs({
      year: sideYear,
      level: levelValue,
      province: focusProvince,
      featureId
    }, sideRootVersion), local.signal)
    if (token !== focusToken || loadId !== requestNumber || local.signal.aborted) return
    if (province.value !== 'all' || level.value !== levelValue || (sideIndex === 1 ? to.value : year.value) !== sideYear) return
    verifyResponseRootVersion(result, sideRootVersion)
    if (result?.rejected) {
      const rejectionNote = publicCompareWarnings(result?.warnings)[0] || '当前数据请求未能完成'
      logCompareFailure('聚焦原始精度请求被拒绝', { sideIndex, sideYear, featureId, rejectionNote })
      setFocusFailureState(sideIndex, { precision: 'failed', note: COMPARE_LOAD_FAILED_HINT })
      return
    }
    const focusContract = nativeContractState(nativeContractMeta(result), focusProvince)
    if (!focusContract.ok) {
      setFocusFailureState(sideIndex, {
        precision: focusContract.state === 'partial_unavailable' ? 'partial_unavailable' : 'failed',
        note: focusContract.note
      })
      return
    }
    const precision = String(result?.precision ?? '').trim().toLowerCase()
    const incomingAll = Array.isArray(result?.features) ? result.features : []
    // 检测 featureId：聚焦只接受请求的那一个要素；多项或错要素不合并（api.js 已做完整原图校验）
    const requested = incomingAll.find((item) => featureIdOf(item) === featureId)
    const incoming = precision === 'native' && requested && incomingAll.length === 1 ? [requested] : []
    const catalogueOnlyIds = normalizeCatalogueOnlyIds(result?.catalogueOnlyIds, incoming)
    const incomingCatalogue = new Set(catalogueOnlyIds)
    const incomingDrawable = incoming.filter((item) => !incomingCatalogue.has(featureIdOf(item)))
    const existing = sides.value[sideIndex]
    const mergedCatalogue = Array.from(new Set([...(Array.isArray(existing.catalogueOnlyIds) ? existing.catalogueOnlyIds : []), ...catalogueOnlyIds]))
    const overlay = normalizeReviewedOverlay(result?.reviewedOverlay) || existing.reviewedOverlay
    const focusPatch = {
      catalogueOnlyIds: mergedCatalogue,
      reviewedOverlay: overlay,
      historicalReference: existing.historicalReference || Boolean(result?.historicalReference),
      precisionNote: result?.precisionNote == null || result.precisionNote === '' ? existing.precisionNote : String(result.precisionNote),
      warnings: publicCompareWarnings(result?.warnings),
      focusNote: ''
    }
    // 只承认接口确实返回的 native 精度；非 native 不冒充原图。
    if (incoming.length && precision === 'native' && countGeometry(incomingDrawable) > 0) {
      mergeFeatures(sideIndex, incoming)
      focusedKey = key
      setSideState(sideIndex, {
        ...focusPatch,
        precision: 'partial',
        note: [focusContract.state === 'partial' ? focusContract.note : '', '所选区为原始精度，其余区域未加载'].filter(Boolean).join('；'),
        loading: false,
        hasGeometry: true,
        nullGeometryCount: nullGeometryCount(data.value[sideIndex])
      })
    } else if (incoming.length && precision === 'native' && catalogueOnlyIds.length > 0) {
      // 仅名录成员可保留身份信息但不进入默认绘图与定位。
      mergeFeatures(sideIndex, incoming)
      setSideState(sideIndex, {
        ...focusPatch,
        precision: 'partial',
        note: '仅名录成员默认不绘制（边界待核）',
        loading: false,
        nullGeometryCount: nullGeometryCount(data.value[sideIndex])
      })
    } else {
      // 请求成功但接口未标明 native、featureId 不匹配或无几何：不算原图，明确标记失败。
      logCompareFailure('聚焦原始精度响应未通过校验', { sideIndex, sideYear, featureId, precision, incoming: incomingAll.length })
      setFocusFailureState(sideIndex, { precision: 'failed', note: COMPARE_LOAD_FAILED_HINT })
    }
  } catch (error) {
    // 取消不报错；其余失败保留已加载数据，但必须让用户看到状态，不再静默。
    if (!isAborted(error, local.signal)) {
      logCompareFailure('聚焦原始精度加载失败', error)
      const versionError = isStaleVersionError(error)
      const note = versionError ? versionFailureNote(error) : focusFailureNote(error)
      setFocusFailureState(sideIndex, { precision: versionError ? 'unavailable' : 'failed', note })
    }
  } finally {
    if (focusController === local) focusController = null
    // 仅当前仍有效的聚焦请求才收尾；被新请求/切换取代时不要误清新请求的 loading。
    if (token === focusToken && sides.value[sideIndex].loading) setSideState(sideIndex, { loading: false })
  }
}
async function loadReviews(id, signal, years = [year.value, to.value]) {
  if (typeof atlasApi.fetchReviews !== 'function') return
  const uniqueYears = [...new Set(years.map((value) => Number(value)))]
  const results = await Promise.allSettled(uniqueYears.map((value) => atlasApi.fetchReviews(value, signal)))
  if (id !== requestNumber || signal.aborted) return
  const byYear = new Map()
  uniqueYears.forEach((value, index) => {
    const result = results[index]
    byYear.set(value, result?.status === 'fulfilled' && Array.isArray(result.value) ? result.value : [])
  })
  receivedReviews.value = years.map((value) => byYear.get(Number(value)) || [])
}
function applySideResult(sideIndex, features, state) {
  const nextData = [data.value[0], data.value[1]]
  nextData[sideIndex] = features
  data.value = nextData
  const nextSides = [sides.value[0], sides.value[1]]
  nextSides[sideIndex] = state
  sides.value = nextSides
}
function failedSideState(error, fallback) {
  const partialUnavailable = isPartialNationwideError(error)
  const oversized = !partialUnavailable && isOversizedError(error)
  if (error) logCompareFailure('对照侧加载失败', error)
  return {
    precision: partialUnavailable ? 'partial_unavailable' : (oversized ? 'too_large' : 'failed'),
    note: partialUnavailable
      ? '局部范围原始精度：当前未覆盖全国范围，不宣称全国或完整'
      : (oversized
        ? '原始精度范围过大，请选择省份后重试'
        : COMPARE_LOAD_FAILED_HINT),
    loading: false,
    hasGeometry: false,
    featureCount: 0,
    catalogueOnlyIds: [],
    reviewedOverlay: null,
    historicalReference: false,
    precisionNote: '',
    warnings: [],
    nullGeometryCount: 0,
    emptyKind: '',
    rootVersion: '',
    scope: '',
    focusNote: ''
  }
}
function metaUnavailableSideState(error) {
  return {
    ...failedSideState(error, '元数据加载失败'),
    precision: 'unavailable',
    note: COMPARE_LOAD_FAILED_HINT
  }
}
async function load(resetView) {
  if (yearLookup.value !== 'ok' || year.value === null || to.value === null) {
    requestNumber++
    controller?.abort()
    focusController?.abort()
    errors.value = []
    data.value = [[], []]
    sides.value = [initialSideState(), initialSideState()]
    catalog.value = [null, null]
    return
  }
  const id = ++requestNumber
  const previous = controller
  controller = new AbortController()
  previous?.abort()
  focusToken++
  focusController?.abort()
  focusController = null
  focusedKey = ''
  if (denseViewportTimer) { clearTimeout(denseViewportTimer); denseViewportTimer = null }
  denseTargetKeys = ['', '']
  denseInflightKeys = ['', '']
  const signal = controller.signal
  errors.value = []
  selected.value = null
  // 新一次加载（首次/用户换年/改范围）两侧先进入显式加载态并清空旧图，避免旧年份/旧范围残留在新标签下。
  data.value = [[], []]
  sides.value = [initialSideState(), initialSideState()]
  catalog.value = [null, null]
  // 请求参数快照：本次加载内两侧各自固定年/层/省，不随后续控件变化漂移。
  const snapshot = {
    years: [year.value, to.value],
    level: level.value,
    province: province.value
  }
  const denseCandidate = snapshot.province === 'all' && snapshot.level !== 'province'
  const issues = []
  const sideFailures = [null, null]
  const recordSideFailure = (index, message) => {
    sideFailures[index] = message
    errors.value = sideFailures.filter(Boolean)
  }
  const prepareTask = prepareNativeRoot(signal).then(
    (prepared) => ({ prepared }),
    (error) => ({ error })
  )
  const updateCatalogSide = (index, value) => {
    const next = [catalog.value?.[0] ?? null, catalog.value?.[1] ?? null]
    next[index] = value
    catalog.value = next
  }
  // 两侧独立加载：各自目录/bbox/请求与结果提交独立；一侧快或失败不影响另一侧。
  async function loadSide(index) {
    if (id !== requestNumber || signal.aborted) return
    const sideYear = snapshot.years[index]
    // 每侧目录独立启动；显式范围不等目录即可触发原生请求，全国地/县只等本侧目录实际 bbox。
    const catalogPromise = Promise.resolve()
      .then(() => atlasApi.fetchCatalog(sideYear, signal))
      .then((yearCatalog) => {
        if (id !== requestNumber || signal.aborted) return { ok: false, aborted: true }
        if (!yearCatalog?.levels) return { ok: false, error: new Error('目录数据格式不正确') }
        updateCatalogSide(index, yearCatalog)
        return { ok: true, catalog: yearCatalog }
      }, (error) => ({ ok: false, error }))
    catalogPromise.catch(() => null)
    const preparedResult = await prepareTask
    if (id !== requestNumber || signal.aborted) return
    if (preparedResult.error) {
      if (isAborted(preparedResult.error, signal)) return
      recordSideFailure(index, `${sideYear} 年地图暂时未能加载`)
      applySideResult(index, [], metaUnavailableSideState(preparedResult.error))
      return
    }
    const rootVersion = preparedResult.prepared.rootVersion
    activeRootVersion = rootVersion
    let sideDenseRequest = null
    let sideCatalog = null
    if (denseCandidate) {
      const catalogResult = await catalogPromise
      if (id !== requestNumber || signal.aborted) return
      if (!catalogResult?.ok) {
        if (catalogResult?.aborted) return
        const reason = String(catalogResult?.error?.message || '').trim()
        recordSideFailure(index, `${sideYear} 年目录加载失败`)
        applySideResult(index, [], {
          ...failedSideState(catalogResult?.error || new Error(reason || '目录加载失败'), '目录加载失败'),
          precision: 'failed',
          note: COMPARE_LOAD_FAILED_HINT
        })
        return
      }
      sideCatalog = catalogResult.catalog
      sideDenseRequest = resolveDenseViewportScope({
        year: sideYear,
        level: snapshot.level,
        province: snapshot.province,
        catalog: sideCatalog
      })
      if (sideDenseRequest) {
        denseTargetKeys[index] = sideDenseRequest.key
        denseInflightKeys[index] = sideDenseRequest.key
        if (sideDenseRequest.tooLarge) {
          const tooLargeMeta = { unavailableNote: sideDenseRequest.note, unavailableKind: 'too_large' }
          applySideResult(index, [], classifySideState([], '', true, tooLargeMeta))
          return
        }
      }
    }
    try {
      const result = sideDenseRequest
        ? await requestFocusedDenseBatch(sideYear, snapshot.level, sideDenseRequest.codes, signal, denseCatalogCodeSet(sideCatalog), rootVersion)
        : await requestFeatures(sideYear, signal, rootVersion, snapshot)
      if (id !== requestNumber || signal.aborted) return
      const sideState = classifySideState(result.features, result.precision, Boolean(result.useNative), result)
      const dropFeatures = sideState.precision === 'unavailable' || sideState.precision === 'partial_unavailable' || sideState.precision === 'failed' || sideState.precision === 'too_large'
      applySideResult(index, dropFeatures ? [] : result.features, sideState)
    } catch (error) {
      if (id !== requestNumber || signal.aborted || isAborted(error, signal)) return
      if (!isPartialNationwideError(error)) recordSideFailure(index, `${sideYear} 年地图加载失败`)
      const versionError = isStaleVersionError(error)
      const sideState = versionError
        ? { ...failedSideState(error, '地图数据加载失败'), precision: 'unavailable', note: versionFailureNote(error) }
        : failedSideState(error, '地图数据加载失败')
      applySideResult(index, [], sideState)
    }
  }
  await Promise.all([loadSide(0), loadSide(1)])
  if (id !== requestNumber || signal.aborted) return
  for (const failure of sideFailures) if (failure) issues.push(failure)
  errors.value = issues
  denseInflightKeys = ['', '']
  if (resetView && !denseCandidate) fit()
  // 已审协作状态不影响几何精度判定；接口返回的要素已包含服务端叠加的已审修订。
  loadReviews(id, signal, snapshot.years)
}
let compareStarted = false
let disposed = false
let yearLookupController = null
function handleScopeChange([y, t, p, l], old) {
  if (!compareStarted || yearLookup.value !== 'ok') return
  const url = new URL(window.location.href)
  for (const [key, value] of Object.entries({ year: y, to: t, province: p, level: l })) {
    if (value === null || value === undefined) url.searchParams.delete(key)
    else url.searchParams.set(key, String(value))
  }
  window.history.replaceState(window.history.state, '', url)
  window.dispatchEvent(new CustomEvent('ctamap:url-change'))
  const defaultLaiwu = initial && y === 2018 && t === 2019 && p === '370000' && l === 'prefecture'
  const reset = !defaultLaiwu && (initial || p !== old?.[2] || l !== old?.[3])
  initial = false
  load(reset)
}
watch([year, to, province, level], handleScopeChange, { flush: 'sync' })
async function initYearAvailability() {
  yearLookup.value = 'loading'
  yearError.value = ''
  yearLookupController?.abort()
  yearLookupController = new AbortController()
  try {
    const result = await loadYearOptions(yearLookupController.signal)
    if (disposed) return
    if (!result.ok) {
      years.value = []
      yearLookup.value = 'error'
      yearError.value = yearAvailabilityErrorText(result.error, '年份列表暂不可用')
      if (explicitUrlYear === null) year.value = getRememberedYear(`${yearMemoryKey}:left`)
      if (explicitUrlTo === null) to.value = getRememberedYear(`${yearMemoryKey}:right`) ?? year.value
      compareStarted = false
      return
    }
    years.value = result.options
    yearLookup.value = 'ok'
    // 明确 URL 年份原样保留；未指定的一侧在完整 78 年中仍默认 2018/2019，
    // phase/局部范围则取真实可用年份，1999-only 两侧都为 1999。
    if (explicitUrlYear === null) {
      if (years.value.includes(2018)) year.value = 2018
      else if (!years.value.includes(Number(year.value))) year.value = latestYear(years.value)
    } else {
      year.value = explicitUrlYear
    }
    if (explicitUrlTo === null) {
      if (years.value.includes(2019)) to.value = 2019
      else if (!years.value.includes(Number(to.value)) || Number(to.value) === Number(year.value)) {
        to.value = years.value.find((item) => item !== Number(year.value)) ?? latestYear(years.value)
      }
    } else {
      to.value = explicitUrlTo
    }
    if (years.value.includes(Number(year.value))) rememberSuccessfulYear(`${yearMemoryKey}:left`, year.value)
    if (years.value.includes(Number(to.value))) rememberSuccessfulYear(`${yearMemoryKey}:right`, to.value)
  } catch (error) {
    if (disposed || isAborted(error, yearLookupController.signal)) return
    years.value = []
    yearLookup.value = 'error'
    yearError.value = yearAvailabilityErrorText(error, '年份列表暂不可用')
    if (explicitUrlYear === null) year.value = getRememberedYear(`${yearMemoryKey}:left`)
    if (explicitUrlTo === null) to.value = getRememberedYear(`${yearMemoryKey}:right`) ?? year.value
    compareStarted = false
    return
  }
  if (disposed) return
  compareStarted = true
  handleScopeChange([year.value, to.value, province.value, level.value], undefined)
}
function retryYears() {
  initYearAvailability()
}
function onUrlChange() {
  const nextYear = validYearValue(new URLSearchParams(window.location.search).get('year'))
  const nextTo = validYearValue(new URLSearchParams(window.location.search).get('to'))
  if (nextYear !== null && nextYear !== year.value) year.value = nextYear
  if (nextTo !== null && nextTo !== to.value) to.value = nextTo
}
// 聚焦窗口变化（缩放/平移/容器尺寸）：去抖后若可见省 scope 变了，取消旧请求并按新 scope 双侧重载。
function scheduleDenseViewportReload() {
  if (province.value !== 'all' || level.value === 'province') return
  if (denseViewportTimer) clearTimeout(denseViewportTimer)
  denseViewportTimer = setTimeout(() => {
    denseViewportTimer = null
    if (province.value !== 'all' || level.value === 'province') return
    const years = [year.value, to.value]
    let needsReload = false
    for (let index = 0; index < 2; index++) {
      const yearCatalog = Array.isArray(catalog.value) ? catalog.value[index] : null
      if (!yearCatalog) continue
      const next = resolveDenseViewportScope({
        year: years[index],
        level: level.value,
        province: province.value,
        catalog: yearCatalog
      })
      if (!next) continue
      const activeKey = denseInflightKeys[index] || denseTargetKeys[index]
      if (!activeKey && loading.value) continue // 初始目录尚在加载时由 load() 按最新视野解析
      if (next.key !== activeKey) { needsReload = true; break }
    }
    if (needsReload) load(false)
  }, DENSE_VIEWPORT_DEBOUNCE)
}
watch([view, mapSize], scheduleDenseViewportReload)
onMounted(() => {
  window.addEventListener('ctamap:url-change', onUrlChange)
  window.addEventListener('offline', onWindowOffline)
  window.addEventListener('online', onWindowOnline)
  resizeObserver = new ResizeObserver(entries => {
    const rect = entries[0]?.contentRect
    if (rect) mapSize.value = { width: rect.width, height: rect.height }
  })
  if (mapElement.value) resizeObserver.observe(mapElement.value)
  initYearAvailability()
  loadDownloadAvailability()
})
onBeforeUnmount(() => {
  disposed = true
  window.removeEventListener('offline', onWindowOffline)
  window.removeEventListener('online', onWindowOnline)
  yearLookupController?.abort()
  downloadRequestId += 1
  downloadController?.abort()
  downloadController = null
  ++requestNumber
  controller?.abort()
  focusToken++
  focusController?.abort()
  resizeObserver?.disconnect()
  if (denseViewportTimer) { clearTimeout(denseViewportTimer); denseViewportTimer = null }
})
</script>

<template>
  <div class="compare-page">
    <div class="intro">
      <div><div class="eyebrow">CTAmap / TEMPORAL COMPARISON</div><h1>时序对照<span>。</span></h1><p>同一视野，比较两年行政区划差异。</p></div>
      <div class="intro-note"><span>观察方法</span>拖动分割线比较边界，拖动画布平移，滚轮缩放。</div>
    </div>

    <section class="workspace" aria-label="行政区划对照">
      <div class="controls">
        <div class="control-title"><span class="control-number">01</span><div><strong>设置对照</strong><small>年份与范围</small></div></div>
        <label>左侧年份<select v-model.number="year"><option v-if="year === null" :value="null">待确认</option><option v-if="year !== null && !yearOptions.includes(year)" :value="year" disabled>{{ year }} 年（当前地址）</option><option v-for="y in yearOptions" :key="y" :value="y">{{ y }} 年</option></select></label>
        <span class="arrow" aria-hidden="true">→</span>
        <label>右侧年份<select v-model.number="to"><option v-if="to === null" :value="null">待确认</option><option v-if="to !== null && !yearOptions.includes(to)" :value="to" disabled>{{ to }} 年（当前地址）</option><option v-for="y in yearOptions" :key="y" :value="y">{{ y }} 年</option></select></label>
        <label>省份<select v-model="province"><option v-for="p in provinces" :key="p.code" :value="p.code">{{ p.code === 'all' ? '全国' : `${p.name} · ${p.code}` }}</option></select></label>
        <label>行政层级<select v-model="level"><option v-for="l in levels" :key="l.value" :value="l.value">{{ l.label }}</option></select></label>
        <button type="button" class="swap-button" title="交换左右年份" :disabled="singleYearView" @click="[year, to] = [to, year]">⇄ 交换</button>
      </div>
      <p v-if="yearLookup === 'error'" class="year-scope-note is-error" role="alert" data-testid="compare-year-scope-note">{{ yearAvailabilityNotice }} <button type="button" class="year-retry" @click="retryYears">重试年份列表</button></p>
      <p v-else-if="yearLookup === 'loading'" class="year-scope-note" role="status" data-testid="compare-year-scope-note">{{ yearAvailabilityNotice }}</p>
      <p v-else-if="yearAvailabilityNotice" class="year-scope-note" role="status" data-testid="compare-year-scope-note">{{ yearAvailabilityNotice }}</p>
      <div class="map-heading"><div><span class="live-dot"></span><strong>{{ provinceName }}</strong><span class="subheading">{{ label }}边界 · {{ singleYearView ? '单一年份' : '同视野对照' }}</span></div><span class="hint">{{ singleYearView ? '当前仅提供一年数据' : '拖动平移 · 滚轮缩放' }}</span></div>
      <div ref="mapElement" class="map" :class="{ 'has-basemap': basemapActive }" role="group" aria-label="行政区划双年对照地图，可拖拽平移、滚轮缩放，Tab 聚焦地图要素后按 Enter 或空格查看区域信息" aria-describedby="compare-map-instructions" tabindex="-1" @pointerdown="startPan" @pointermove="movePan" @pointerup="endPan" @pointercancel="endPan" @wheel.prevent="zoom($event.deltaY < 0 ? 0.8 : 1.25)">
        <p id="compare-map-instructions" class="map-sr">使用 Tab 进入地图要素，方向键在同年要素间切换，Enter 或空格查看所选区域信息；分割滑块可用方向键或 Home、End 调整。</p>
        <div class="map-grid"></div>
        <svg v-if="basemapActive && basemapSource && basemapComponent && basemapView" class="basemap-layer" :viewBox="view.join(' ')" preserveAspectRatio="xMidYMid meet" aria-hidden="true" pointer-events="none">
          <component :is="basemapComponent" :source="basemapSource" :opacity="basemapOpacity" :cx="basemapView.cx" :cy="basemapView.cy" :width="basemapView.width" :height="basemapView.height" :viewport-width="basemapView.viewportWidth" :viewport-height="basemapView.viewportHeight" @tile-error="onBasemapError" />
        </svg>
        <template v-for="index in sideIndexes" :key="index">
          <svg class="map-layer" role="group" :class="{ 'right-layer': index === 1 }" :style="singleYearView ? null : (index === 0 ? { clipPath: `inset(0 ${100 - split}% 0 0)` } : { clipPath: `inset(0 0 0 ${split}%)` })" :viewBox="view.join(' ')" preserveAspectRatio="xMidYMid meet" :aria-label="`${index ? to : year} 年地图`">
            <path v-for="shape in displayOnlyShapes[index]" :key="`display-${shape.key}`" class="map-shape--display-only" :d="shape.path" fill-rule="evenodd" vector-effect="non-scaling-stroke" aria-hidden="true"></path>
            <path v-for="shape in selectableShapes[index]" :key="shape.key" :d="shape.path" :class="{ active: selected?.feature === shape.feature }" fill-rule="evenodd" vector-effect="non-scaling-stroke" role="button" tabindex="0" :aria-label="shapeAriaLabel(shape, index)" :aria-pressed="isShapeSelected(shape.feature, index) ? 'true' : 'false'" @keydown="onShapeKeydown($event, shape.feature, index)" @click.stop="selectFeature(shape.feature, index)"><title>{{ shape.feature.properties?.name || '未命名' }} {{ shape.feature.properties?.code || '' }}</title></path>
            <g v-if="showMaritime" class="maritime-layer" aria-hidden="true"><path v-for="(segPath, segIndex) in maritimePathList" :key="`maritime-${segIndex}`" :d="segPath" /></g>
          </svg>
        </template>
        <div v-for="index in sideIndexes" :key="`labels-${index}`" class="label-layer" :style="singleYearView ? null : (index === 0 ? { clipPath: `inset(0 ${100 - split}% 0 0)` } : { clipPath: `inset(0 0 0 ${split}%)` })" aria-hidden="true">
          <span v-for="item in labels[index]" :key="item.key" class="map-label" :style="{ left: `${item.x}px`, top: `${item.y}px` }">{{ item.name }}</span>
        </div>
        <div class="year-tag left-tag" :data-precision="precisionInfo[0].key"><i></i>{{ year }} <small v-if="!singleYearView">左侧</small><em v-if="precisionInfo[0].label" class="precision-chip" :data-precision="precisionInfo[0].key" :title="precisionInfo[0].title || precisionInfo[0].note || precisionInfo[0].label">{{ precisionInfo[0].label }}</em></div><div v-if="!singleYearView" class="year-tag right-tag" :data-precision="precisionInfo[1].key"><i></i>{{ to }} <small>右侧</small><em v-if="precisionInfo[1].label" class="precision-chip" :data-precision="precisionInfo[1].key" :title="precisionInfo[1].title || precisionInfo[1].note || precisionInfo[1].label">{{ precisionInfo[1].label }}</em></div>
        <div v-if="!singleYearView" class="divider" :style="{ left: `${split}%` }" aria-hidden="true"><span>‹ ›</span></div>
        <div v-if="!singleYearView" class="split-input" role="slider" tabindex="0" aria-label="调整左右年份分割位置" aria-valuemin="0" aria-valuemax="100" :aria-valuenow="split" :aria-valuetext="`左侧占 ${split}%`" :style="{ left: `${split}%` }" @pointerdown.stop.prevent="startSplit" @pointermove.stop="event => { if (event.buttons) moveSplit(event) }" @pointerup.stop @keydown="splitKey"></div>
        <div class="map-tools" @pointerdown.stop><button type="button" aria-label="放大地图" @click="zoom(0.7)">+</button><button type="button" aria-label="缩小地图" @click="zoom(1.4)">−</button><button class="fit-button" type="button" @click="fit">全图</button></div>
        <div class="basemap" data-testid="compare-basemap-control" :data-source-id="basemapSourceId" @pointerdown.stop @pointermove.stop @pointerup.stop @pointercancel.stop @dblclick.stop @wheel.stop @keydown.stop>
          <button type="button" class="basemap__toggle" :class="{ 'is-open': basemapOpen, 'is-active': basemapActive }" :aria-expanded="basemapOpen" aria-controls="compare-basemap-panel" aria-label="底图" title="底图" @click="basemapOpen = !basemapOpen">
            <svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M8 2.2 14 5.4 8 8.6 2 5.4 8 2.2Z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round" /><path d="m2.4 8.1 5.6 3 5.6-3M2.4 10.7l5.6 3 5.6-3" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" /></svg>
            <span>底图</span>
            <i v-if="basemapActive" class="basemap__dot" aria-hidden="true"></i>
          </button>
          <div v-if="basemapOpen" id="compare-basemap-panel" class="basemap__panel" role="group" aria-label="底图设置">
            <div class="basemap__body" role="group" aria-label="底图">
              <label class="basemap__row basemap__check" title="开启或关闭地图底图">
                <input v-model="basemapEnabled" type="checkbox" :disabled="basemapLoading" aria-label="启用底图" />
                <span>启用底图</span>
              </label>
              <label class="basemap__row">
                <span>图源</span>
                <select v-model="basemapSourceId" aria-label="底图图源" :title="basemapSource?.label || ''">
                  <option v-if="!basemapSources.length" value="" disabled>{{ basemapLoading ? '正在加载底图…' : '勾选后加载图源' }}</option>
                  <option v-for="source in basemapSources" :key="source.id" :value="source.id">{{ source.label }}</option>
                </select>
              </label>
              <label class="basemap__row basemap__range">
                <span>不透明度 {{ Math.round(basemapOpacity * 100) }}%</span>
                <input v-model.number="basemapOpacity" type="range" min="0" max="1" step="0.05" aria-label="底图不透明度" />
              </label>
              <small class="basemap__note">底图仅作地理参考，不代表历史界线。</small>
              <small v-if="basemapError || basemapLoadError" class="basemap__error" role="status">{{ basemapLoadError || basemapError }}</small>
            </div>
          </div>
          <p v-if="basemapActive && basemapSource?.attribution" class="basemap__credit basemap__attribution" :title="basemapSource.attribution">
            <a v-if="basemapSource?.attributionUrl" :href="basemapSource.attributionUrl" target="_blank" rel="noopener noreferrer" @pointerdown.stop>{{ basemapSource.attribution }}</a>
            <template v-else>{{ basemapSource.attribution }}</template>
          </p>
          <p v-if="(basemapError || basemapLoadError) && !basemapOpen" class="basemap__credit basemap__error basemap__error--inline" role="status">{{ basemapLoadError || basemapError }}</p>
        </div>
        <div v-if="yearLookup !== 'ok'" class="map-status" role="status">{{ yearGateText }}</div>
        <div v-else-if="allSidesLoading" class="map-status" role="status">{{ mapLoadingText }}</div>
        <div v-else-if="!loading && !shapes[0].length && !shapes[1].length" class="map-status" role="status">{{ mapEmptyText }}</div>
        <div class="map-caption">{{ provinceCaption }} <span>/</span> {{ label }} <span>/</span> {{ singleYearView ? year : `${year} — ${to}` }}</div>
        <div v-if="!singleYearView" class="guide-tip" aria-hidden="true">拖动手柄切换两年边界</div>
      </div>
      <p v-if="showLaiwuNote" class="case-note"><strong>案例说明</strong>2018 年莱芜市在地级层单列，2019 年并入济南市。</p>
      <div v-if="errors.length" class="error" role="alert">{{ COMPARE_LOAD_FAILED_TITLE }}，请<button type="button" @click="load(false)">重试</button></div>
      <div class="precision-strip" aria-live="polite">
        <span v-for="(info, index) in precisionInfo" :key="index" class="precision-line" :data-precision="info.key" :data-version="info.version || ''">
          <b>{{ index ? '右' : '左' }} · {{ info.year }}</b>
          <span v-if="info.label">{{ info.label }}</span>
          <span class="count-chip" data-count="drawn">{{ info.drawnCount }} 条</span>
          <span v-if="info.catalogueCount" class="count-chip count-chip--catalogue" data-count="catalogue">仅名录 {{ info.catalogueCount }}</span>
          <span v-if="info.nullGeometryCount" class="count-chip count-chip--null" data-count="null-geometry">空几何 {{ info.nullGeometryCount }}</span>
          <small v-if="info.note">{{ info.note }}</small>
          <small v-if="info.focusNote" class="focus-note" data-focus-note>{{ info.focusNote }}</small>
        </span>
        <span v-if="reviewedCount" class="review-note">已采纳协作修订 {{ reviewedCount }} 条（叠加状态见各侧标注）</span>
      </div>
      <div class="map-footer"><span><b></b> 点击区域查看信息</span><span>以年度数据为准</span></div>
    </section>

    <section class="details" aria-labelledby="compare-detail-heading">
      <div class="detail-heading"><span class="control-number">02</span><div><h2 id="compare-detail-heading">区域信息</h2><p>点击地图区域查看记录。</p></div></div>
      <div v-if="selected" ref="detailPanel" class="detail-panel" role="region" aria-label="所选区域信息" tabindex="-1">
        <div class="detail-content">
          <div class="selected-name"><span>{{ selectedPropsYear }} 年 · {{ label }}</span><strong>{{ selectedProps.name || '未提供名称' }}</strong><code>{{ selectedProps.code || '未提供代码' }}</code></div>
          <div class="comparison"><template v-if="singleYearView"><span>单一年份</span><strong>当前仅提供 {{ year }} 年数据</strong><p>未提供其他年份，不进行跨年同代码匹配。</p></template><template v-else><span>另一年份的同代码记录</span><strong v-if="counterpart">{{ counterpartProps.name || '未提供名称' }} <code>{{ counterpartProps.code }}</code></strong><strong v-else>未找到唯一的同代码记录</strong><p>仅按代码匹配，不代表沿革或范围一致。</p></template></div>
          <div class="actions"><a v-if="changesUrl" class="change-link" :href="changesUrl">查看变更 ↗</a><a :href="targetUrl('/atlas')">查看年度地图 ↗</a><a :href="targetUrl('/edit')">提交修订 ↗</a><RegionExport v-if="selectedFeatureId" :selected-only="true" :year="selectedYear" :level="level" :province="province" :feature-id="selectedFeatureId" /><a v-else-if="fullYearDownloadAvailable" class="full-year-download" data-testid="compare-full-year-download" :href="fullYearDownloadUrl">下载全年数据 ↗</a><span v-else class="full-year-download-note" data-testid="compare-full-year-download-note">{{ fullYearDownloadStatusText }}<button v-if="downloadState === 'error'" type="button" class="download-retry" @click="loadDownloadAvailability">重试</button></span></div>
        </div>
        <div class="detail-properties">
          <div class="detail-property-card" data-testid="compare-selected-properties">
            <PublicPropertyList
              :properties="selectedProps"
              :label="`${selectedPropsYear} 年公开属性`"
            />
          </div>
          <div class="detail-property-card" :class="{ 'detail-property-card--unmatched': !counterpart }" data-testid="compare-counterpart-properties" :data-matched="counterpart ? 'true' : 'false'">
            <PublicPropertyList
              :properties="counterpartProps"
              :label="counterpartPropsLabel"
            />
          </div>
        </div>
      </div>
      <div v-else class="empty-detail"><span>↖</span><p>点击地图上的区域<br><small>查看名称、代码及相关入口</small><br><a v-if="fullYearDownloadAvailable" class="full-year-download" data-testid="compare-full-year-download" :href="fullYearDownloadUrl">下载全年数据 ↗</a><span v-else class="full-year-download-note" data-testid="compare-full-year-download-note">{{ fullYearDownloadStatusText }}<button v-if="downloadState === 'error'" type="button" class="download-retry" @click="loadDownloadAvailability">重试</button></span></p></div>
      <p class="caution">提示：年份间名称、代码及要素数量可能不同，差异需结合权威资料核实。边界精度以地图标注为准：原始精度保留采集坐标，局部范围仅覆盖当前开放范围，不宣称全国或完整；暂时未能加载或无几何时不使用概览替代。历史及参考几何仅供研究参考，不代表官方测绘成果。</p>
    </section>
  </div>
</template>

<style scoped>
.compare-page{max-width:1440px;margin:0 auto;padding:44px 32px 80px;color:#142f40}.intro{display:flex;justify-content:space-between;align-items:end;gap:30px;margin-bottom:30px}.eyebrow{font-size:11px;letter-spacing:.18em;color:#087f78;font-weight:700;margin-bottom:12px}.intro h1{font-size:clamp(32px,4vw,48px);letter-spacing:.02em}.intro h1 span{color:#087f78}.intro p{color:#667c85;margin-top:9px;font-size:15px}.intro-note{max-width:315px;border-left:2px solid #087f78;padding-left:16px;color:#647983;font-size:13px;line-height:1.7}.intro-note span{display:block;color:#142f40;font-weight:700;margin-bottom:3px}.workspace,.details{background:#fff;border:1px solid #e4e8e4;box-shadow:0 12px 35px rgba(20,47,64,.06)}.controls{display:flex;align-items:end;gap:14px;padding:20px 24px;border-bottom:1px solid #e8eeeb;flex-wrap:wrap}.control-title,.detail-heading{display:flex;align-items:center;gap:12px;margin-right:auto}.control-number{display:grid;place-items:center;width:32px;height:32px;border:1px solid #b6d5d0;border-radius:50%;color:#087f78;font-size:11px;font-weight:700;flex:none}.control-title strong,.control-title small{display:block}.control-title strong{font-size:14px}.control-title small{color:#889a9f;font-size:11px}.controls label{display:grid;gap:4px;font-size:11px;font-weight:700;color:#768a91}.controls select{min-width:116px;max-width:220px;border:1px solid #d9e3df;border-radius:var(--radius-control);background:#fafcfb;color:#142f40;padding:9px 28px 9px 10px;font:inherit;font-size:13px;cursor:pointer}.arrow{color:#9fb0b2;padding-bottom:8px}.map-heading{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:15px 24px;font-size:14px}.map-heading>div{display:flex;align-items:center;gap:9px;flex-wrap:wrap}.live-dot,.map-footer b{width:7px;height:7px;background:#087f78;border-radius:50%;display:inline-block}.subheading,.hint{color:#8a9a9e;font-size:12px}.map{height:clamp(390px,56vw,650px);position:relative;overflow:hidden;background:#eaf1ef;touch-action:none;cursor:grab}.map:active{cursor:grabbing}.map-grid{position:absolute;inset:0;background-image:linear-gradient(#d7e6e2 1px,transparent 1px),linear-gradient(90deg,#d7e6e2 1px,transparent 1px);background-size:52px 52px;opacity:.55}.map-layer{position:absolute;inset:0;width:100%;height:100%;max-width:none}.map-layer path{fill:#b1ccc4;stroke:#faf9f5;stroke-width:1.1;cursor:pointer;transition:fill .15s}.map-layer.right-layer path{fill:#83b5a9}.map-layer path:hover,.map-layer path.active{fill:#087f78;stroke:#fff;stroke-width:1.7}.year-tag{position:absolute;top:18px;z-index:2;background:rgba(255,255,255,.92);padding:8px 12px;font-weight:700;font-size:14px;box-shadow:0 2px 10px #142f4012;pointer-events:none}.year-tag i{display:inline-block;width:7px;height:7px;background:#a5c7bd;border-radius:50%;margin-right:7px}.right-tag i{background:#087f78}.year-tag small{font-size:11px;color:#849794;font-weight:400;margin-left:5px}.left-tag{left:18px}.right-tag{right:18px}.divider{position:absolute;top:0;bottom:0;width:2px;background:white;z-index:3;transform:translateX(-50%);pointer-events:none;box-shadow:0 0 5px #142f4040}.divider span{position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);width:38px;height:38px;border-radius:50%;display:grid;place-items:center;background:#087f78;border:3px solid #fff;color:#fff;font-size:18px;white-space:nowrap;box-shadow:0 2px 8px #142f4044}.split-input{position:absolute;top:0;height:100%;width:38px;z-index:4;transform:translateX(-50%);opacity:0;cursor:ew-resize;writing-mode:vertical-lr;direction:ltr;touch-action:none}.split-input:focus-visible{opacity:.25;outline:2px solid var(--teal);outline-offset:2px}.map-tools{position:absolute;right:18px;bottom:45px;z-index:5;display:grid;box-shadow:0 2px 10px #142f4020}.map-tools button{width:38px;height:36px;border:0;border-bottom:1px solid #e5edeb;background:white;color:#142f40;font-size:21px;cursor:pointer}.map-tools .fit-button{font-size:11px}.map-caption{position:absolute;bottom:16px;left:18px;color:#607d79;font-size:10px;letter-spacing:.08em;pointer-events:none}.map-caption span{padding:0 4px;color:#a4b7b1}.map-status{position:absolute;inset:0;display:grid;place-items:center;background:#eaf1efbd;color:#345a58;z-index:6;font-size:14px;pointer-events:none}.error{padding:12px 24px;background:#fff6ed;color:#854b2b;font-size:13px}.error button{border:0;background:none;text-decoration:underline;color:inherit;cursor:pointer}.map-footer{display:flex;justify-content:space-between;gap:12px;padding:12px 24px;color:#849692;font-size:11px}.map-footer b{margin-right:5px}.details{margin-top:20px;padding:24px}.detail-heading h2{font-size:18px}.detail-heading p{font-size:12px;color:#8a9a9e}.detail-content{display:grid;grid-template-columns:1fr 1.3fr auto;gap:28px;align-items:center;margin:24px 0}.selected-name span,.comparison>span{display:block;font-size:11px;color:#879a9d;margin-bottom:5px}.selected-name strong{font-family:var(--font-serif);font-size:23px;display:block}.selected-name code,.comparison code{font-size:12px;color:#087f78}.comparison{border-left:1px solid #e4ebe7;padding-left:24px}.comparison strong{font-size:14px}.comparison p{font-size:12px;color:#839397;margin-top:4px}.actions{display:flex;flex-wrap:wrap;gap:8px}.actions a{border:1px solid #d9e7e2;padding:8px 12px;font-size:12px;color:#087f78}.actions a:first-child{background:#087f78;color:white;border-color:#087f78}.empty-detail{display:flex;align-items:center;gap:16px;margin:22px 0;color:#607a80;font-size:14px}.empty-detail>span{display:grid;place-items:center;width:46px;height:46px;background:#eff6f3;color:#087f78;font-size:22px}.empty-detail small{color:#97a7a8}.caution{border-top:1px solid #edf1ee;padding-top:15px;font-size:12px;color:#839397;line-height:1.7}
.label-layer{position:absolute;inset:0;pointer-events:none;overflow:hidden}.map-label{position:absolute;transform:translate(-50%,-50%);color:#142f40;font-size:13px;font-weight:700;white-space:nowrap;line-height:1.2;text-shadow:-1px -1px 2px #faf9f5,1px -1px 2px #faf9f5,-1px 1px 2px #faf9f5,1px 1px 2px #faf9f5,0 0 5px #faf9f5}.case-note{padding:10px 24px;background:#f1f7f4;color:#385d5b;font-size:13px}.case-note strong{color:#087f78;margin-right:12px}.compare-page{padding-top:24px}.year-scope-note{margin:0;padding:10px 24px;background:#f1f7f4;color:#385d5b;font-size:12px;border-bottom:1px solid #e8eeeb}.year-scope-note.is-error{background:#fff6ed;color:#854b2b}.year-retry{border:0;background:none;color:inherit;text-decoration:underline;cursor:pointer;font:inherit;padding:0}.swap-button:disabled{opacity:.55;cursor:not-allowed}.intro{margin-bottom:16px}.eyebrow{margin-bottom:6px}.intro h1{font-size:clamp(30px,3vw,40px)}.intro p{margin-top:4px}.controls{padding-top:12px;padding-bottom:12px}.map-heading{padding-top:9px;padding-bottom:9px}.swap-button{margin-left:auto;padding:9px 11px;border:1px solid #c9dfd8;border-radius:var(--radius-control);background:#fff;color:#087f78;font:inherit;font-size:12px;cursor:pointer}.swap-button:hover{background:#eff7f4}.guide-tip{position:absolute;top:54px;left:50%;transform:translateX(-50%);z-index:2;padding:6px 12px;border:1px solid #ffffffb3;border-radius:var(--radius-pill);background:#142f40d9;color:white;font-size:12px;white-space:nowrap;pointer-events:none;box-shadow:0 3px 10px #142f4026}.actions .change-link{background:#087f78;border-color:#087f78;color:white;font-weight:700}.full-year-download-note{display:inline-block;padding:8px 10px;font-size:12px;color:#7a8f94;line-height:1.4}.download-retry{border:0;background:none;color:inherit;text-decoration:underline;cursor:pointer;font:inherit;padding:0;margin-left:4px}
.precision-chip{display:inline-block;margin-left:8px;padding:2px 6px;border:1px solid #b6d5d0;border-radius:var(--radius-pill);font-size:10px;font-style:normal;font-weight:700;color:#0b6f68;background:#f1f8f6;letter-spacing:.02em}.precision-chip[data-precision="native"]{background:#087f78;color:#fff;border-color:#087f78}.precision-chip[data-precision="failed"],.precision-chip[data-precision="unavailable"],.precision-chip[data-precision="too_large"],.precision-chip[data-precision="empty"],.precision-chip[data-precision="partial_unavailable"]{background:#fff3ec;color:#a4522a;border-color:#e6c3ab}.precision-chip[data-precision="partial"]{background:#eef4ff;color:#385a8a;border-color:#bccfe8}.map-layer .maritime-layer path,.map-layer.right-layer .maritime-layer path{fill:none;stroke:#000;stroke-width:1.2;stroke-linecap:round;stroke-linejoin:round;pointer-events:none;cursor:default;vector-effect:non-scaling-stroke;transition:none}.precision-strip{display:flex;flex-wrap:wrap;gap:8px 18px;padding:10px 24px;border-top:1px solid #edf1ee;color:#587075;font-size:11px}.precision-line{display:inline-flex;align-items:baseline;gap:6px;flex-wrap:wrap}.precision-line b{color:#2a4a50;font-weight:700}.precision-line small{color:#8a9a9e}.precision-line[data-precision="failed"] span,.precision-line[data-precision="unavailable"] span,.precision-line[data-precision="too_large"] span,.precision-line[data-precision="partial_unavailable"] span{color:#a4522a}.precision-line[data-precision="native"] span{color:#087f78;font-weight:700}.count-chip{display:inline-block;padding:1px 6px;border:1px solid #dbe6e2;border-radius:var(--radius-pill);background:#f6faf8;font-size:10px;color:#41605d;font-weight:600}.count-chip--catalogue{border-color:#e6c3ab;background:#fff3ec;color:#a4522a}.count-chip--null{border-color:#d7d9e8;background:#f3f4fb;color:#4b5378}.focus-note{color:#a4522a}.review-note{margin-left:auto;color:#385d5b;font-size:11px}.maritime-note{padding:8px 24px;color:#6c8286;font-size:11px;border-top:1px solid #edf1ee}
@media(max-width:800px){.compare-page{padding:20px 16px 55px}.intro-note{display:none}.controls{padding:16px;gap:10px}.control-title{width:100%;margin-bottom:5px}.controls label{flex:1 1 115px}.controls select{width:100%;max-width:none}.arrow{display:none}.map-heading{padding:13px 16px}.hint{display:none}.map{height:480px}.map-footer{padding:10px 16px}.detail-content{grid-template-columns:1fr 1fr}.actions{grid-column:1/-1}.details{padding:20px 16px}.swap-button{flex:1 1 100%;justify-content:center}.guide-tip{display:none}}
@media(max-width:480px){.map{height:400px}.year-tag{top:12px;padding:6px 8px}.left-tag{left:10px}.right-tag{right:10px}.map-footer span:last-child{display:none}.detail-content{grid-template-columns:1fr;gap:16px}.comparison{border-left:0;border-top:1px solid #e4ebe7;padding:14px 0 0}.actions{grid-column:auto}}
.detail-properties{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;max-width:920px;margin:0 0 24px}.detail-property-card{min-width:0}.detail-property-card--unmatched{opacity:.85}
@media(max-width:800px){.detail-properties{grid-template-columns:1fr}}
.map-sr{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.map-layer path:focus-visible{outline:none;stroke:#05635e;stroke-width:2.4}
.map-layer path.map-shape--display-only{cursor:default;pointer-events:none}
.map:focus-visible{outline:2px solid var(--teal);outline-offset:-2px}
.detail-panel:focus-visible{outline:2px solid var(--teal);outline-offset:4px}
.detail-content:focus-visible{outline:2px solid var(--teal);outline-offset:4px}
.basemap-layer{position:absolute;inset:0;width:100%;height:100%;max-width:none;pointer-events:none}
.map.has-basemap .map-layer > path{fill-opacity:.42;transition:fill .15s,fill-opacity .15s}
.map.has-basemap .map-layer > path:hover,.map.has-basemap .map-layer > path.active{fill-opacity:.78}
.basemap{position:absolute;left:18px;top:58px;z-index:7;display:flex;flex-direction:column;align-items:flex-start;gap:6px;max-width:min(268px,calc(100% - 36px));pointer-events:none;font-family:var(--font-sans);cursor:default}
.basemap > *{pointer-events:auto}
.basemap__toggle{display:inline-flex;align-items:center;gap:6px;height:34px;padding:0 10px;border:1px solid rgba(207,199,182,.8);border-radius:var(--radius-control);background:rgba(250,249,245,.9);backdrop-filter:blur(8px);color:#3c5766;font:inherit;font-size:12px;cursor:pointer;touch-action:manipulation;transition:background-color .15s ease,color .15s ease,border-color .15s ease}
.basemap__toggle svg{width:15px;height:15px;flex:none}
.basemap__toggle:hover,.basemap__toggle.is-open{color:#05635e;border-color:rgba(8,127,120,.45);background:rgba(240,250,247,.96)}
.basemap__toggle.is-active{color:#05635e}
.basemap__toggle:focus-visible,.basemap__panel select:focus-visible,.basemap__panel input:focus-visible{outline:2px solid var(--teal);outline-offset:2px}
.basemap__dot{width:6px;height:6px;border-radius:50%;background:#087f78;flex:none}
.basemap__panel{box-sizing:border-box;width:min(256px,calc(100vw - 36px));max-width:100%;max-height:min(52vh,260px);overflow:auto;display:flex;flex-direction:column;gap:8px;padding:10px;border:1px solid rgba(207,199,182,.85);border-radius:var(--radius-card);background:rgba(250,249,245,.96);backdrop-filter:blur(10px) saturate(130%);box-shadow:0 6px 20px rgba(20,47,64,.14);color:#142f40;font-size:12px;line-height:1.35;cursor:default}
.basemap__body{display:flex;flex-direction:column;gap:8px;min-width:0}
.basemap__row{display:flex;align-items:center;gap:8px;min-height:28px}
.basemap__row > span{flex:none;color:#3c5766}
.basemap__check{gap:7px;cursor:pointer}
.basemap__check input{width:18px;height:18px;margin:0;accent-color:#087f78;cursor:pointer}
.basemap__panel select{flex:1;min-width:0;height:32px;padding:0 6px;border:1px solid #d7ded9;border-radius:6px;background:#fff;color:#142f40;font:inherit;font-size:12px;cursor:pointer}
.basemap__range{flex-wrap:wrap;row-gap:4px}
.basemap__range > span{width:100%}
.basemap__range input[type='range']{flex:1;min-width:100px;height:26px;margin:0;accent-color:#087f78;cursor:pointer;touch-action:manipulation}
.basemap__attribution,.basemap__credit,.basemap__note,.basemap__error{display:block;font-size:10.5px;line-height:1.4;overflow-wrap:anywhere}
.basemap__attribution{color:#3c5766}
.basemap__credit{margin:0;max-width:100%;padding:2px 5px;border-radius:4px;background:rgba(250,249,245,.82);color:#3c5766;font-size:10px;pointer-events:auto;backdrop-filter:blur(4px)}
.basemap__attribution a,.basemap__credit a{color:inherit;text-decoration:underline;text-decoration-color:rgba(8,127,120,.5);text-underline-offset:2px;pointer-events:auto;cursor:pointer}
.basemap__attribution a:hover,.basemap__credit a:hover{color:#05635e;text-decoration-color:#05635e}
.basemap__note{color:#73858c}
.basemap__error{color:#854b2b}
@media(max-width:800px){.basemap{left:10px;top:48px;max-width:calc(100% - 20px)}.basemap__panel{width:min(224px,calc(100vw - 20px));max-height:min(40vh,220px)}}
</style>
