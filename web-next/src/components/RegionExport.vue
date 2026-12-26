<script setup>
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { imageBlob } from '../export/images.js'
import { kmlBlob } from '../export/kml.js'
import { shpBlob } from '../export/shp.js'
import { fetchFeatures, fetchNativeFeatures, isAbortError } from '../atlas/api.js'

const props = defineProps({
  year: { type: [String, Number], default: '' },
  level: { type: String, default: '' },
  province: { type: [String, Number], default: '' },
  featureId: { type: [String, Number], default: '' },
  selectedOnly: { type: Boolean, default: false },
  // 地图当前选中的要素（可选）。province=all 且层级为地/县级时，
  // 用它携带的 provinceCode/code 定位单省原生数据；父组件可按需传入。
  feature: { type: Object, default: null },
  // 由延迟加载外壳触发时隐藏组件自带按钮，避免出现两个 .re-trigger。
  hideTrigger: { type: Boolean, default: false },
  // 延迟加载外壳每次点击递增该令牌以打开弹窗（默认 0：不改变原组件用法）。
  openTrigger: { type: Number, default: 0 }
})

const fields = ['featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind']
const levels = { province: '省级', prefecture: '地级', county: '县级' }
const NATIVE_PRECISION = 'native'
const downloadFormats = [
  { key: 'geojson', label: '下载 GeoJSON', ext: 'geojson' },
  { key: 'jpg', label: '下载 JPG', ext: 'jpg' },
  { key: 'svg', label: '下载 SVG', ext: 'svg' },
  { key: 'kml', label: '下载 KML', ext: 'kml' },
  { key: 'shp', label: '下载 SHP（ZIP）', ext: 'zip' },
  { key: 'csv', label: '下载 CSV', ext: 'csv' }
]
const open = ref(false)
const scope = ref('region')
const format = ref('geojson')
const busy = ref(false)
const message = ref('')
const trigger = ref(null)
const dialog = ref(null)
const selectedFeature = ref(null)
const loadingFeature = ref(false)
const activeFormat = ref('')
const nativeMeta = ref(null)
const downloadState = ref('idle')
const downloadYears = ref([])
const downloadRowYears = ref([])
let downloadController = null
let downloadRequestId = 0
let controller = null
let previousFocus = null
let requestId = 0

const yearText = computed(() => String(props.year ?? ''))
const provinceText = computed(() => String(props.province ?? ''))
const selectedId = computed(() => String(props.featureId ?? ''))
const validYear = computed(() => /^\d{4}$/.test(yearText.value) && Number(yearText.value) >= 1949 && Number(yearText.value) <= 2026)
const validLevel = computed(() => Object.prototype.hasOwnProperty.call(levels, props.level))
const validRegion = computed(() => validLevel.value && (/^\d{6}$/.test(provinceText.value) || provinceText.value === 'all'))
// 全国地级/县级：原生几何体量过大，接口本身拒绝，禁止用简图代替。
const nationwideDense = computed(() => provinceText.value === 'all' && props.level !== 'province')
const scopeLabel = computed(() => provinceText.value === 'all' ? `全国${levels[props.level] || ''}（原生精度）` : '本省（原生精度）')
const downloadUrl = computed(() => `/api/download?${new URLSearchParams({ year: yearText.value })}`)
const downloadYearNumber = computed(() => Number(yearText.value))
const downloadYearAvailable = computed(() => downloadState.value === 'ready'
  && validYear.value
  && downloadYears.value.includes(downloadYearNumber.value)
  && downloadRowYears.value.includes(downloadYearNumber.value))
const downloadStatusText = computed(() => {
  if (!validYear.value) return '请选择有效年份后下载。'
  if (downloadState.value === 'loading') return '正在读取可下载年份…'
  if (downloadState.value === 'error') return '下载范围暂不可用，请稍后重试。'
  if (!downloadYearAvailable.value) {
    const years = downloadYears.value
    return years.length
      ? `${yearText.value} 年完整数据暂未开放下载（当前可下载：${formatYearRanges(years)}）`
      : '当前暂无可下载的年度完整数据。'
  }
  return ''
})
function formatYearRanges(years) {
  const sorted = [...new Set(years)].sort((a, b) => a - b)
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
function normalizeDownloadYears(raw) {
  const seen = new Set()
  for (const value of raw) {
    const year = Number(value)
    if (Number.isInteger(year) && year >= 1949 && year <= 2026) seen.add(year)
  }
  return [...seen].sort((a, b) => a - b)
}
function downloadPrecisionValue(value) {
  return typeof value === 'string' && value.trim().toLowerCase() === 'native' ? 'native' : ''
}
function detectDownloadPrecision(payload, headerPrecision) {
  const rows = Array.isArray(payload && payload.files) ? payload.files : []
  return downloadPrecisionValue(payload && payload.precision) === 'native'
    || downloadPrecisionValue(headerPrecision) === 'native'
    || rows.some((row) => downloadPrecisionValue(row && row.precision) === 'native')
    ? 'native'
    : ''
}
function validDownloadRow(raw, year) {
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
async function loadDownloadAvailability() {
  const id = ++downloadRequestId
  downloadController?.abort()
  downloadController = new AbortController()
  downloadState.value = 'loading'
  downloadYears.value = []
  downloadRowYears.value = []
  try {
    const response = await fetch('/api/files', {
      cache: 'no-store',
      headers: { Accept: 'application/json' },
      signal: downloadController.signal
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
    const rows = new Set()
    for (const raw of payload.files) {
      const year = Number(raw && raw.year)
      if (!Number.isInteger(year) || year < 1949 || year > 2026) continue
      if (validDownloadRow(raw, year)) rows.add(year)
    }
    const rowYears = [...rows].sort((a, b) => a - b)
    const availableYears = scopeYears !== null ? scopeYears.filter((year) => rows.has(year)) : rowYears
    if (id !== downloadRequestId) return
    downloadYears.value = availableYears
    downloadRowYears.value = rowYears
    downloadState.value = 'ready'
  } catch (error) {
    if (id !== downloadRequestId || isAbortError(error)) return
    downloadState.value = 'error'
  }
}
function cancelDownloadAvailability() {
  downloadRequestId += 1
  downloadController?.abort()
  downloadController = null
  downloadState.value = 'idle'
}
const titleText = computed(() => props.selectedOnly ? '下载所选区划' : '导出当前范围')
const eyebrowText = computed(() => props.selectedOnly ? 'CTAmap · 原始数据下载' : 'CTAmap · 原始数据导出')
const selectedLabel = computed(() => {
  const feature = selectedFeature.value
  if (!feature) return ''
  const { name, code } = feature.properties
  return [name, code].filter(value => value != null && String(value) !== '').join(' · ')
})
const canDownloadSelected = computed(() => Boolean(
  selectedFeature.value &&
  validYear.value &&
  validLevel.value &&
  selectedId.value &&
  String(selectedFeature.value.properties.featureId) === selectedId.value
))

function normalizeCatalogueOnlyIds(raw) {
  const out = new Set()
  if (!Array.isArray(raw)) return out
  for (const item of raw) {
    if (typeof item !== 'string') continue
    const id = item.trim()
    if (id) out.add(id)
  }
  return out
}

function normalizeReviewedOverlay(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return { applied: false, status: 'none', count: 0, scopeCount: 0 }
  }
  const status = ['none', 'applied', 'legacy', 'conflict'].includes(String(raw.status))
    ? String(raw.status)
    : 'none'
  const toCount = value => {
    const number = Number(value)
    return Number.isFinite(number) && number > 0 ? Math.trunc(number) : 0
  }
  return {
    applied: raw.applied === true && status === 'applied',
    status,
    count: toCount(raw.count),
    scopeCount: toCount(raw.scopeCount)
  }
}

const noticeText = computed(() => {
  const meta = nativeMeta.value
  if (!meta) return ''
  const parts = []
  if (meta.reviewedOverlay?.applied && meta.reviewedOverlay.count > 0) {
    parts.push(`已叠加 ${meta.reviewedOverlay.count} 个要素的已审核拓扑修订，相关几何与原始 GPKG 未改原件不同`)
  } else if (meta.reviewedOverlay?.status === 'legacy' || meta.reviewedOverlay?.status === 'conflict') {
    parts.push('已审核拓扑修订未叠加到原始精度视图（底图基线不一致）')
  }
  if (meta.catalogueOnlyMatched > 0) {
    const labels = Array.isArray(meta.catalogueOnlyLabels) ? meta.catalogueOnlyLabels : []
    const shown = labels.slice(0, 5).join('、')
    const more = labels.length > 5 ? ` 等 ${labels.length} 条` : ''
    parts.push(`其中仅名录 ${meta.catalogueOnlyMatched} 条${shown ? `：${shown}${more}` : ''}（分级参考，不应定位或作为已核实边界；原始坐标原样保留，NULL 如实保留）`)
  }
  if (meta.noGeometryCount > 0) {
    parts.push(`无几何 ${meta.noGeometryCount} 条（原文件 NULL/空原样保留，未补面，可取属性）`)
  }
  for (const warning of meta.warnings || []) {
    const text = String(warning || '').trim()
    if (text && !parts.includes(text)) parts.push(text)
  }
  if (meta.precisionNote) {
    const text = String(meta.precisionNote).trim()
    if (text && !parts.includes(text)) parts.push(text)
  }
  return parts.join('；')
})

function metaSummary(meta, count = 0) {
  if (!meta) return ''
  const parts = []
  if (meta.catalogueOnlyMatched > 0) {
    parts.push(`其中仅名录 ${meta.catalogueOnlyMatched} 条（不应定位或作为已核实边界，原始坐标/真实 NULL 原样保留）`)
  }
  if (meta.noGeometryCount > 0) {
    parts.push(`无几何 ${meta.noGeometryCount} 条（原样保留空几何，未补面，可取属性）`)
  }
  if (meta.reviewedOverlay?.applied && meta.reviewedOverlay.count > 0) {
    parts.push(`已叠加 ${meta.reviewedOverlay.count} 个要素的已审核拓扑修订（与原始 GPKG 未改原件不同）`)
  }
  return parts.length ? `；${parts.join('；')}` : ''
}

function cancelRequest() {
  requestId++
  controller?.abort()
  controller = null
  busy.value = false
  loadingFeature.value = false
  activeFormat.value = ''
  message.value = ''
  nativeMeta.value = null
}

function show() {
  previousFocus = document.activeElement
  scope.value = 'region'
  format.value = 'geojson'
  message.value = ''
  selectedFeature.value = null
  nativeMeta.value = null
  open.value = true
  nextTick(() => dialog.value?.focus())
  if (!props.selectedOnly) loadDownloadAvailability()
  if (!props.selectedOnly) return
  if (!validYear.value) { message.value = '请选择 1949—2026 年的有效年份。'; return }
  if (!validLevel.value) { message.value = '请选择有效的区划层级。'; return }
  if (!selectedId.value) { message.value = '请先在地图上选中一个区划。'; return }
  loadSelectedFeature()
}

function close() {
  cancelRequest()
  cancelDownloadAvailability()
  selectedFeature.value = null
  open.value = false
  nextTick(() => {
    if (previousFocus?.isConnected && typeof previousFocus.focus === 'function') previousFocus.focus()
    else trigger.value?.focus()
  })
}

function onKeydown(event) {
  if (event.key === 'Escape') {
    event.preventDefault()
    close()
    return
  }
  if (event.key !== 'Tab' || !dialog.value) return
  const items = [...dialog.value.querySelectorAll('button:not([disabled]), input:not([disabled]), a[href]')].filter(item => item.getClientRects().length)
  if (!items.length) return
  if (event.shiftKey && (document.activeElement === items[0] || document.activeElement === dialog.value)) {
    event.preventDefault()
    items[items.length - 1].focus()
  } else if (!event.shiftKey && document.activeElement === items[items.length - 1]) {
    event.preventDefault()
    items[0].focus()
  }
}

function csvCell(value) {
  let text = value == null ? '' : String(value)
  // A leading apostrophe prevents spreadsheet applications from evaluating formulas.
  if (/^[\s\u0000-\u001f\u007f\ufeff]*[=+\-@]/.test(text)) text = `'${text}`
  return `"${text.replace(/"/g, '""')}"`
}

function csvContent(features) {
  return '\ufeff' + [fields.map(csvCell).join(','), ...features.map(feature => fields.map(field => csvCell(feature.properties[field])).join(','))].join('\r\n') + '\r\n'
}

function pickProperties(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new Error('返回要素属性格式不正确，已拒绝导出。')
  const properties = {}
  for (const field of fields) {
    const value = raw[field]
    if (value != null && !['string', 'number', 'boolean'].includes(typeof value)) throw new Error('返回要素属性格式不正确，已拒绝导出。')
    properties[field] = value ?? null
  }
  return properties
}

function provinceFromFeature(feature, level) {
  const raw = feature || {}
  const props = raw.properties && typeof raw.properties === 'object' ? raw.properties : raw
  const direct = String(props.provinceCode ?? raw.provinceCode ?? '')
  if (/^\d{6}$/.test(direct)) return direct
  const code = String(props.code ?? raw.code ?? '')
  if (/^\d{6}$/.test(code)) return level === 'province' ? code : `${code.slice(0, 2)}0000`
  return ''
}

function validateGeometry(geometry) {
  if (geometry == null) return null
  if (typeof geometry !== 'object' || Array.isArray(geometry)) {
    throw new Error('原始几何格式不正确，已拒绝导出。')
  }
  if (!['Polygon', 'MultiPolygon'].includes(geometry.type) || !Array.isArray(geometry.coordinates)) {
    throw new Error('原始几何类型不正确，已拒绝导出。')
  }
  const polygons = geometry.type === 'Polygon' ? [geometry.coordinates] : geometry.coordinates
  let hasCoordinates = false
  for (const polygon of polygons) {
    if (!Array.isArray(polygon)) throw new Error('原始几何格式不正确，已拒绝导出。')
    if (polygon.length === 0) continue
    for (const ring of polygon) {
      if (!Array.isArray(ring)) throw new Error('原始几何格式不正确，已拒绝导出。')
      if (ring.length === 0) continue
      if (ring.length < 3) throw new Error('原始几何环顶点不足，已拒绝导出。')
      for (const position of ring) {
        if (!Array.isArray(position) || position.length < 2) throw new Error('原始几何坐标格式不正确，已拒绝导出。')
        const [x, y] = position
        if (typeof x !== 'number' || typeof y !== 'number' || !Number.isFinite(x) || !Number.isFinite(y)) {
          throw new Error('原始几何坐标不是有限数，已拒绝导出。')
        }
        if (x < -180 || x > 180 || y < -90 || y > 90) throw new Error('原始几何坐标超出经纬度范围，已拒绝导出。')
      }
      hasCoordinates = true
    }
  }
  // 原始 NULL/空几何不补面、不伪造，按无几何原样保留。
  if (!hasCoordinates) return null
  return { type: geometry.type, coordinates: geometry.coordinates }
}

function validateFeature(raw, { province, wantedId }) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new Error('返回的原始数据格式不正确，已拒绝导出。')
  const properties = pickProperties(raw.properties)
  const featureId = String(raw.featureId ?? properties.featureId ?? '')
  if (!featureId) throw new Error('返回要素缺少标识，已拒绝导出。')
  if (wantedId && featureId !== wantedId) throw new Error('返回要素标识与所选区划不一致，已拒绝导出。')
  if (properties.year != null && Number(properties.year) !== Number(yearText.value)) throw new Error('返回要素年份与所选年份不一致，已拒绝导出。')
  if (properties.level != null && String(properties.level) !== props.level) throw new Error('返回要素层级与所选层级不一致，已拒绝导出。')
  if (province !== 'all' && properties.provinceCode != null) {
    const derived = provinceFromFeature({ properties }, props.level)
    if (derived && derived !== province) throw new Error('返回要素不属于所选省份范围，已拒绝导出。')
  }
  const geometry = validateGeometry(raw.geometry)
  // 坐标原样保留：不抽稀、不量化、不改环绕序；无几何如实为 null。
  return { type: 'Feature', properties, geometry }
}

async function resolveProvince(signal) {
  const requested = provinceText.value
  if (/^\d{6}$/.test(requested)) return requested
  if (requested === 'all' && props.level === 'province') return 'all'
  if (requested === 'all') {
    // 全国地/县级单选：优先使用父组件传入的所选要素提供的省码。
    const fromFeature = provinceFromFeature(props.feature, props.level)
    if (fromFeature) return fromFeature
    // 未传入时用展示接口仅做身份定位（只读属性，几何一律不使用、不导出）。
    const result = await fetchFeatures({ year: yearText.value, level: props.level, province: 'all' }, signal)
    const matches = (Array.isArray(result?.features) ? result.features : [])
      .filter(item => String(item?.featureId ?? item?.properties?.featureId ?? '') === selectedId.value)
    if (matches.length !== 1) throw new Error('无法确定所选区划所属省份，请从地图选中后重试。')
    const derived = provinceFromFeature(matches[0], props.level)
    if (!derived) throw new Error('所选要素缺少省码，无法下载原始精度数据。')
    return derived
  }
  throw new Error('请选择有效的省份范围。')
}

async function loadNativeFeatures({ featureId: wantedId = '' } = {}, signal) {
  const province = await resolveProvince(signal)
  const query = { year: yearText.value, level: props.level, province }
  if (wantedId) query.featureId = wantedId
  const result = await fetchNativeFeatures(query, signal)
  if (!result || result.rejected === true || result.precision !== NATIVE_PRECISION) {
    const reason = result && Array.isArray(result.warnings) && result.warnings[0]
      ? `：${String(result.warnings[0])}`
      : ''
    throw new Error(`数据服务未返回原始精度几何，已拒绝导出${reason}。`)
  }
  if (Number(result.year) !== Number(yearText.value)) throw new Error('数据年份与所选年份不一致，已拒绝导出。')
  if (result.level !== props.level) throw new Error('数据层级与所选层级不一致，已拒绝导出。')
  if (result.province !== province) throw new Error('数据范围与所选范围不一致，已拒绝导出。')
  const incoming = Array.isArray(result.features) ? result.features : []
  const matched = wantedId
    ? incoming.filter(item => String(item?.featureId ?? item?.properties?.featureId ?? '') === wantedId)
    : incoming
  if (wantedId && matched.length !== 1) {
    throw new Error(matched.length > 1 ? '所选区划标识不唯一，已拒绝导出。' : '当前范围未找到所选区划，请重新选择。')
  }
  const exportable = wantedId ? matched : incoming
  if (!exportable.length) throw new Error('当前范围没有可导出的原始精度数据。')
  const features = exportable.map(item => validateFeature(item, { province, wantedId }))
  const catalogueOnlyIds = normalizeCatalogueOnlyIds(result.catalogueOnlyIds)
  const reviewedOverlay = normalizeReviewedOverlay(result.reviewedOverlay)
  const warnings = Array.isArray(result.warnings)
    ? result.warnings.map(item => String(item)).filter(Boolean)
    : []
  const catalogueOnlyFeatures = features.filter(feature => catalogueOnlyIds.has(String(feature.properties.featureId)))
  const meta = {
    catalogueOnlyIds,
    catalogueOnlyMatched: catalogueOnlyFeatures.length,
    catalogueOnlyLabels: catalogueOnlyFeatures.map(feature => {
      const label = feature.properties.name || feature.properties.code || ''
      const id = String(feature.properties.featureId)
      return label ? `${label}（${id}）` : id
    }),
    noGeometryCount: features.filter(feature => !feature.geometry).length,
    reviewedOverlay,
    warnings,
    precisionNote: result.precisionNote == null ? '' : String(result.precisionNote),
    historicalReference: Boolean(result.historicalReference)
  }
  return { features, meta }
}

function safeFilenamePart(value, fallback) {
  const cleaned = String(value ?? '')
    .replace(/[\u0000-\u001f\u007f]/g, ' ')
    .replace(/[\\/:*?"<>|]/g, '_')
    .replace(/\s+/g, ' ')
    .replace(/[. ]+$/g, '')
    .trim()
  const clipped = Array.from(cleaned).slice(0, 80).join('').trim()
  return clipped || fallback
}

function selectedFileName(feature, ext) {
  const properties = feature.properties
  const name = safeFilenamePart(properties.name || properties.code, '区划')
  const year = safeFilenamePart(yearText.value, '年份')
  const code = safeFilenamePart(properties.code ?? properties.featureId, '代码')
  return `CTAmap_${name}_${year}_${code}.${ext}`
}

function saveBlob(blob, filename) {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1500)
}

async function loadSelectedFeature() {
  if (selectedFeature.value && String(selectedFeature.value.properties.featureId) === selectedId.value && validYear.value && validLevel.value) return
  const id = ++requestId
  const selected = selectedId.value
  const currentController = new AbortController()
  controller = currentController
  loadingFeature.value = true
  activeFormat.value = ''
  selectedFeature.value = null
  nativeMeta.value = null
  message.value = '正在加载所选区划的原始精度数据…'
  try {
    const loaded = await loadNativeFeatures({ featureId: selected }, currentController.signal)
    if (id !== requestId) return
    const feature = loaded.features[0]
    selectedFeature.value = feature
    nativeMeta.value = loaded.meta
    const catalogueOnly = loaded.meta.catalogueOnlyIds.has(String(feature.properties.featureId))
    const hasGeometry = Boolean(feature.geometry)
    if (catalogueOnly && !hasGeometry) {
      message.value = '该区划为仅名录成员（无几何，边界待核，不应定位或作为已核实边界）；仅可取属性（CSV 或空几何 GeoJSON），不能导出 SHP/KML/图像。'
    } else if (catalogueOnly) {
      message.value = '该区划为仅名录成员（边界待核，不应定位或作为已核实边界）；原始坐标按原样保留，可取属性（CSV）或原始几何（GeoJSON/KML/SHP/图像）。'
    } else if (!hasGeometry) {
      message.value = '该区划在原始年度数据中无几何（原文件 NULL/空原样保留，未补面）；可取属性（CSV 或空几何 GeoJSON），不能导出 SHP/KML/图像。'
    } else {
      message.value = ''
    }
  } catch (error) {
    if (id === requestId && !isAbortError(error)) {
      selectedFeature.value = null
      message.value = error.message || '加载原始数据失败，请检查网络后重试。'
    }
  } finally {
    if (id === requestId) { controller = null; loadingFeature.value = false }
  }
}

async function exportSelected(key) {
  if (busy.value || loadingFeature.value) return
  message.value = ''
  if (!validYear.value) { message.value = '请选择 1949—2026 年的有效年份。'; return }
  if (!validLevel.value) { message.value = '请选择有效的区划层级。'; return }
  const selected = selectedId.value
  if (!selected) { message.value = '请先在地图上选中一个区划。'; return }
  const item = downloadFormats.find(format => format.key === key)
  if (!item) return
  let feature = selectedFeature.value
  if (!feature || String(feature.properties.featureId) !== selected) {
    const loadId = requestId
    await loadSelectedFeature()
    // 加载期间用户可能切换了年份/省份/选中项；不得用过期结果继续生成。
    if (requestId !== loadId + 1 || selectedId.value !== selected) return
    feature = selectedFeature.value
  }
  if (!feature || String(feature.properties.featureId) !== selected) return
  const meta = nativeMeta.value
  const catalogueOnly = Boolean(meta && meta.catalogueOnlyIds.has(selected))
  const hasGeometry = Boolean(feature.geometry)
  const geometryFormat = key === 'jpg' || key === 'svg' || key === 'kml' || key === 'shp'
  if (geometryFormat && !hasGeometry) {
    message.value = catalogueOnly
      ? '该区划为仅名录成员（原文件无几何 NULL/空，未补面，不可作为可量测边界），无法导出此几何格式；仅可取属性（CSV 或空几何 GeoJSON）。'
      : '该区划在原始年度数据中无几何（原文件 NULL/空原样保留，未补面）；无法导出此几何格式，仅可取属性（CSV 或空几何 GeoJSON）。'
    return
  }
  const id = ++requestId
  busy.value = true
  activeFormat.value = key
  try {
    let blob
    if (key === 'geojson') {
      blob = new Blob([JSON.stringify({ type: 'FeatureCollection', features: [feature] })], { type: 'application/geo+json;charset=utf-8' })
    } else if (key === 'csv') {
      blob = new Blob([csvContent([feature])], { type: 'text/csv;charset=utf-8' })
    } else if (key === 'jpg' || key === 'svg') {
      blob = await imageBlob(feature, key)
    } else if (key === 'kml') {
      blob = kmlBlob(feature)
    } else if (key === 'shp') {
      blob = await shpBlob(feature)
    }
    if (id !== requestId) return
    if (!(blob instanceof Blob)) throw new Error('生成的导出文件格式不正确，请稍后重试。')
    if (selectedId.value !== selected || String(feature.properties.featureId) !== selected) {
      message.value = '地图范围已变化，请重新选择后下载。'
      return
    }
    const filename = selectedFileName(feature, item.ext)
    saveBlob(blob, filename)
    const notes = []
    if (key === 'csv') notes.push('仅属性 CSV，不含边界几何')
    else if (key === 'jpg' || key === 'svg') notes.push('投影渲染图像，仅供浏览，不用于精确空间分析')
    else notes.push('原始精度几何，未抽稀、未量化')
    if (!hasGeometry) notes.push(key === 'csv' ? '该区划无几何，仅可取属性' : '无几何，geometry 原样为 null，未补面')
    if (catalogueOnly) notes.push('仅名录成员，原始坐标/空几何仅供查取，不应定位或作为已核实边界')
    if (meta?.reviewedOverlay?.applied && meta.reviewedOverlay.count > 0) {
      notes.push(`已叠加 ${meta.reviewedOverlay.count} 个要素的已审核拓扑修订，相关坐标与原始 GPKG 未改原件不同`)
    }
    message.value = `已生成 ${filename}（${notes.join('；')}）。`
  } catch (error) {
    if (id === requestId && !isAbortError(error)) message.value = error.message || '生成文件失败，请稍后重试。'
  } finally {
    if (id === requestId) { busy.value = false; activeFormat.value = ''; controller = null }
  }
}

async function exportRegion() {
  if (busy.value) return
  message.value = ''
  if (!validYear.value) { message.value = '请选择 1949—2026 年的有效年份。'; return }
  if (!validLevel.value) { message.value = '请选择有效的区划层级。'; return }
  if (!validRegion.value) { message.value = '请选择有效的省份范围。'; return }
  if (nationwideDense.value) {
    message.value = `全国地级/县级原始几何范围过大，本站不提供简化替代。请下载 ${yearText.value} 年完整数据。`
    return
  }
  if (scope.value === 'selected' && !selectedId.value) { message.value = '请先在地图上选中一个区划。'; return }
  const id = ++requestId
  const currentController = new AbortController()
  controller = currentController
  busy.value = true
  const selected = selectedId.value
  const chosenScope = scope.value
  const chosenFormat = format.value
  try {
    const loaded = await loadNativeFeatures(
      { featureId: chosenScope === 'selected' ? selected : '' },
      currentController.signal
    )
    if (id !== requestId) return
    if (selectedId.value !== selected) { message.value = '地图范围已变化，请重新选择后下载。'; return }
    const features = loaded.features
    nativeMeta.value = loaded.meta
    const blob = chosenFormat === 'csv'
      ? new Blob([csvContent(features)], { type: 'text/csv;charset=utf-8' })
      : new Blob([JSON.stringify({ type: 'FeatureCollection', features })], { type: 'application/geo+json;charset=utf-8' })
    if (id !== requestId) return
    saveBlob(blob, `CTAmap_${yearText.value}_${props.level}_${provinceText.value}_${chosenScope}.${chosenFormat}`)
    const summary = metaSummary(loaded.meta, features.length)
    message.value = chosenFormat === 'csv'
      ? `已生成 ${features.length} 个区划的属性 CSV（不含边界几何，不能用于空间分析）${summary}。`
      : `已生成 ${features.length} 个区划的原始精度 GeoJSON（未抽稀、未量化）${summary}。`
  } catch (error) {
    if (id === requestId && !isAbortError(error)) {
      message.value = error instanceof SyntaxError ? '服务器返回的数据无法解析，请稍后重试。' : (error.message || '导出失败，请检查网络后重试。')
    }
  } finally {
    if (id === requestId) { controller = null; busy.value = false }
  }
}

watch(() => [props.year, props.level, props.province, props.featureId, props.selectedOnly, props.feature], () => {
  cancelRequest()
  selectedFeature.value = null
  if (!selectedId.value) scope.value = 'region'
  if (!open.value) return
  if (!props.selectedOnly) {
    message.value = '地图范围已变化，请确认后导出。'
    return
  }
  message.value = ''
  if (!validYear.value) { message.value = '请选择 1949—2026 年的有效年份。'; return }
  if (!validLevel.value) { message.value = '请选择有效的区划层级。'; return }
  if (!selectedId.value) { message.value = '请先在地图上选中一个区划。'; return }
  loadSelectedFeature()
})
watch(() => props.openTrigger, (value) => {
  if (Number(value) > 0) show()
}, { immediate: true })
onBeforeUnmount(() => {
  cancelRequest()
  cancelDownloadAvailability()
  selectedFeature.value = null
})
</script>

<template>
  <button v-if="!hideTrigger" ref="trigger" type="button" class="re-trigger" @click="show">{{ selectedOnly ? '下载' : '导出当前范围' }}</button>
  <Teleport to="body">
    <div v-if="open" class="re-overlay" @click.self="close">
      <section ref="dialog" class="re-dialog" role="dialog" aria-modal="true" aria-labelledby="re-title" tabindex="-1" @keydown="onKeydown">
        <div class="re-heading">
          <div><p class="re-eyebrow">{{ eyebrowText }}</p><h2 id="re-title">{{ titleText }}</h2></div>
          <button type="button" class="re-close" aria-label="关闭导出窗口" @click="close">×</button>
        </div>
        <p v-if="selectedOnly" class="re-context">{{ yearText || '未选年份' }} · {{ levels[level] || '未选层级' }} · {{ selectedLabel || '所选区划' }}</p>
        <p v-else class="re-context">{{ yearText || '未选年份' }} · {{ levels[level] || '未选层级' }} · {{ provinceText === 'all' ? '全国' : (provinceText || '未选省份') }}</p>
        <p class="re-note">原图参考导出（区别于默认地图展示）：GeoJSON / KML / SHP 使用年度原始精度数据，保留全部顶点、孔洞与多部件，不抽稀、不量化；如服务端叠加已审核拓扑修订（reviewedOverlay）会另行提示，此时相关几何与未改原件不同。CSV 仅含公开属性、不含边界几何；JPG / SVG 为投影渲染图像，仅供浏览。仅名录与无几何成员不作为可量测边界：仅名录不应定位，无几何按真实 NULL 原样保留，可取属性。</p>
        <p v-if="noticeText" class="re-status" role="note">{{ noticeText }}</p>
        <template v-if="selectedOnly">
          <div class="re-downloads" role="group" aria-label="一键下载所选区划">
            <button
              v-for="item in downloadFormats"
              :key="item.key"
              type="button"
              class="re-primary re-format-btn"
              :data-format="item.key"
              :disabled="loadingFeature || busy || !canDownloadSelected"
              @click="exportSelected(item.key)"
            >{{ activeFormat === item.key ? '正在生成…' : item.label }}</button>
          </div>
          <p v-if="message" class="re-status" role="status" aria-live="polite">{{ message }}</p>
        </template>
        <template v-else>
          <template v-if="nationwideDense">
            <p class="re-status">全国地级 / 县级原生几何范围过大，本站不提供简化替代，也不以简图冒充原始数据。请下载 {{ yearText }} 年完整数据后自行裁切。</p>
            <template v-if="validYear && downloadYearAvailable">
              <a :href="downloadUrl" class="re-link">下载 {{ yearText }} 年完整 GeoPackage</a>
            </template>
            <span v-else class="re-muted">{{ downloadStatusText }}</span>
          </template>
          <template v-else>
            <fieldset>
              <legend>导出范围</legend>
              <label><input v-model="scope" type="radio" value="region" name="re-scope"> {{ scopeLabel }}</label>
              <label><input v-model="scope" type="radio" value="selected" name="re-scope" :disabled="!selectedId"> 选中一个区划<span v-if="!selectedId" class="re-muted">（请先在地图上选择）</span></label>
            </fieldset>
            <fieldset>
              <legend>文件格式</legend>
              <label><input v-model="format" type="radio" value="geojson" name="re-format"> GeoJSON（原始精度几何）</label>
              <label><input v-model="format" type="radio" value="csv" name="re-format"> 属性 CSV（UTF-8 BOM，无几何）</label>
            </fieldset>
            <p v-if="message" class="re-status" role="status" aria-live="polite">{{ message }}</p>
            <button type="button" class="re-primary" :disabled="busy || !validYear || !validRegion || (scope === 'selected' && !selectedId)" @click="exportRegion">{{ busy ? '正在生成…' : '下载数据' }}</button>
          </template>
          <div class="re-original">
            <strong>需要全年数据？</strong>
            <p>年度 GeoPackage 包含该年省、地、县三级原始精度数据，不受当前范围或选中区划限制；具体内容以数据服务提供的版本为准。</p>
            <template v-if="validYear && downloadYearAvailable">
              <a :href="downloadUrl" class="re-link">下载 {{ yearText }} 年 GeoPackage</a>
            </template>
            <span v-else class="re-muted">{{ downloadStatusText }}</span>
          </div>
        </template>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.re-trigger,.re-primary{border:1px solid #1c716d;border-radius:var(--radius-control);background:#1c716d;color:#fff;font:inherit;font-size:.875rem;font-weight:600;cursor:pointer;padding:.48rem .8rem;line-height:1.3}
.re-trigger:hover,.re-primary:hover:not(:disabled){background:#155d59}
.re-primary:disabled{opacity:.5;cursor:not-allowed}
.re-overlay{position:fixed;inset:0;z-index:10000;display:flex;align-items:center;justify-content:center;padding:16px;background:rgba(15,35,48,.52)}
.re-dialog{box-sizing:border-box;width:min(100%,480px);max-height:calc(100dvh - 32px);overflow:auto;padding:24px;border:1px solid #d9e3df;border-radius:var(--radius-dialog);background:#fbfaf5;color:#203b49;box-shadow:0 18px 55px rgba(15,35,48,.25);font-family:var(--font-sans)}
.re-heading{display:flex;justify-content:space-between;gap:16px;align-items:flex-start}
.re-heading>div{min-width:0}
.re-heading h2{margin:3px 0 0;font-family:var(--font-serif);font-size:1.3rem;overflow-wrap:anywhere}
.re-eyebrow{margin:0;color:#43827b;font-size:.72rem;font-weight:700;letter-spacing:.08em}
.re-close{border:0;border-radius:var(--radius-control);background:transparent;color:#435c65;font-size:1.6rem;line-height:1;cursor:pointer}
.re-context{font-size:.85rem;font-weight:600;margin:16px 0 8px;overflow-wrap:anywhere}
.re-note,.re-hint,.re-status{font-size:.84rem;line-height:1.6}
.re-note{color:#536a70;margin:0 0 15px}
.re-hint,.re-status{color:#235c59;margin:10px 0;overflow-wrap:anywhere}
fieldset{min-width:0;border:0;border-top:1px solid #e0e9e4;margin:0;padding:13px 0}
legend{padding:0 8px 0 0;font-weight:700;font-size:.88rem}
label{display:block;margin:8px 0;font-size:.88rem;cursor:pointer;overflow-wrap:anywhere}
input{accent-color:#1c716d;vertical-align:middle;margin-right:5px}
.re-muted{color:#75858a;font-size:.82rem}
.re-original{border-top:1px solid #dce6e1;margin-top:20px;padding-top:16px;font-size:.85rem}
.re-original p{color:#536a70;line-height:1.6;margin:6px 0 10px;overflow-wrap:anywhere}
.re-link{color:#176b66;font-weight:700;text-underline-offset:3px}
.re-downloads{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-top:16px}
.re-format-btn{box-sizing:border-box;width:100%;min-height:44px;cursor:pointer}
.re-trigger:focus-visible,.re-dialog :is(button,input,a):focus-visible{outline:2px solid var(--teal);outline-offset:2px}
@media(max-width:480px){.re-overlay{align-items:flex-end;padding:8px}.re-dialog{max-height:calc(100dvh - 16px);padding:20px;border-radius:var(--radius-dialog)}.re-downloads{grid-template-columns:1fr}}
</style>
