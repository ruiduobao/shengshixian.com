<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import EditorMap from '../editor/EditorMap.vue'
import ProposalHistory from '../editor/ProposalHistory.vue'
import GuestContact from '../components/GuestContact.vue'
import { validateGuestContact } from '../components/GuestContact.vue'
import { fetchNativeFeatures, setNativeRootVersion } from '../atlas/api.js'
import { isDisplayOnlyPrefecture } from '../atlas/displayCarriers.js'
import { sanitizePublicMessage } from '../publicErrors.js'
import {
  FULL_YEAR_OPTIONS,
  getRememberedYear,
  latestYear,
  loadYearOptions,
  mergeYearOptions,
  preservedYearOptions,
  rememberSuccessfulYear,
  validYearValue,
  yearAvailabilityErrorText
} from '../atlas/yearAvailability.js'
import {
  MAX_EDITABLE_POSITIONS,
  cloneGeometry,
  extractPolygons,
  formatBbox,
  geometryBbox,
  geometryStructureStats,
  geometryVertexCount,
  probeGeometryStructure,
  ringArea,
  validateGeometryForSubmit
} from '../editor/useGeometry'

/*
 * 协作修订页（/edit/?mode=attributes）。
 * 匿名人类与外部 AI/Agent 均可直接提交，无需登录：
 *   GET  /api/catalog?year=YYYY
 *   GET  /api/native-features-meta（新合同：ok/rootVersion/fullCoverage/partial/coverage；先绑定根版本）
 *   GET  /api/native-features?year=YYYY&level=province|prefecture|county&province=六位代码|all
 *        （经共享 atlas/api.js 版本化读取；属性身份与只读地图几何来自同一次 native 范围响应；不读概览）
 *   GET  /api/proposals?year=YYYY&featureId=...（未登录时只返回已采纳历史）
 *   POST /api/proposals（顶层带 username/email；服务端返回提案 id 字符串、status=pending）
 *   GET  /api/v1/contributions/:id（提交回执，按 id 查状态，公开只读）
 * 提交仅生成待复核提案，不直接写回原始 GeoPackage / 目录。
 * 联系方式只在当前组件内存中使用：不写入公开提案、URL 或本地存储。
 */

const YEAR_MIN = 1949
const YEAR_MAX = 2026

const LEVEL_ITEMS = [
  { key: 'province', label: '省级', short: '省' },
  { key: 'prefecture', label: '地级', short: '地' },
  { key: 'county', label: '县级', short: '县' }
]
const LEVEL_LABELS = { province: '省级', prefecture: '地级', county: '县级' }

const FIELD_ITEMS = [
  { key: 'name', label: '名称', hint: '填写正确的地区名称。' },
  { key: 'code', label: '代码', hint: '填写正确的地区代码。' },
  { key: 'note', label: '备注', hint: '补充说明，可留空。' },
  { key: 'geometry', label: '边界', hint: '在地图上拖动边界点，调整地区形状。' }
]
const FIELD_LABELS = { name: '名称', code: '代码', note: '备注', geometry: '边界' }

const MAX_NAME = 120
const MAX_CODE_LENGTH = 64
const MAX_NOTE = 2000
const MAX_REASON = 1000
const MAX_SOURCE = 200
const MAX_UNDO = 50
const MAX_RING_HANDLES = 1500
const EMPTY_GEOMETRY_STATS = Object.freeze({
  polygonCount: 0,
  ringCount: 0,
  holeCount: 0,
  positionCount: 0,
  vertexCount: 0,
  maxRingPositions: 0
})
const DRAFT_PREFIX = 'ctamap:editor:draft:v1:'
const CODE_RE = /^[0-9A-Za-z_-]{1,64}$/
const NATIVE_FIELDS = ['featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind']

const year = ref(2026)
const level = ref('province')
const province = ref('')
const selectedFeature = ref(null)
const selectedFeatureId = ref('')

const catalog = ref(null)
const catalogLoading = ref(false)
const catalogError = ref('')
const features = ref([])
const featuresLoading = ref(false)
const featuresError = ref('')
const nativeWarnings = ref([])
const publicNativeWarnings = computed(() => {
  const out = []
  for (const item of nativeWarnings.value) {
    const text = String(item || '').trim()
    if (!text) continue
    if (/\/api\/|rootVersion|scope|coverage|fullCoverage|precision=|featureId|\bpartial\b|reviewedOverlay|catalogueOnlyIds/i.test(text)) {
      if (/reviewedOverlay|catalogueOnlyIds|格式无效/.test(text)) {
        const friendly = '部分附加信息格式异常，已忽略。'
        if (!out.includes(friendly)) out.push(friendly)
      }
      continue
    }
    if (!out.includes(text)) out.push(text)
  }
  return out
})
const catalogueOnlyIds = ref([])
const nativeContract = ref(null)
const featureListLoaded = ref(false)
const searchTerm = ref('')

const originalGeometry = ref(null)
const editableGeometry = ref(null)
const baseGeometryJson = ref('')
const geometryDirty = ref(false)
const geometryPreview = ref(false)
const componentIndex = ref(0)
const ringIndex = ref(0)
const focusSelectedComponent = ref(false)
const undoStack = ref([])
const redoStack = ref([])

const activeField = ref('name')
const values = reactive({ name: '', code: '', note: '' })
const source = ref('')
const reason = ref('')
const submitting = ref(false)
const formError = ref('')
const successProposal = ref(null)
const notice = ref('')
const draftSavedAt = ref('')
const availableDraft = ref(null)

const proposals = ref([])
const historyLoading = ref(false)
const historyError = ref('')

// 提交联系方式（仅为私下回复）：只存在组件内存，不进 URL/本地存储/公开历史。
const guestUsername = ref('')
const guestEmail = ref('')
const receipt = ref(null)
const receiptLoading = ref(false)
const receiptError = ref('')

let catalogReq = 0
let featuresReq = 0
let historyReq = 0
let receiptReq = 0
let catalogController = null
let featuresController = null
let historyController = null
let receiptController = null
let yearsController = null
let initialFeatureId = ''
let editorInitialized = false
let disposed = false
let savedFormSignature = ''

function formSignature() {
  // 巨型只读几何不做整段 JSON 序列化；属性草稿/未保存判断不依赖几何内容。
  const geometry = geometryOversized.value ? null : editableGeometry.value
  return JSON.stringify({ field: activeField.value, values: { ...values }, source: source.value, reason: reason.value, geometry })
}
function hasUnsavedChanges() {
  return Boolean(selectedFeature.value && savedFormSignature && formSignature() !== savedFormSignature)
}
function confirmDiscard() {
  return !submitting.value && (!hasUnsavedChanges() || window.confirm('存在未保存的修改，切换将丢失这些内容。确定继续吗？'))
}
function beforeUnload(event) {
  if (!hasUnsavedChanges()) return
  event.preventDefault()
  event.returnValue = ''
}
window.addEventListener('beforeunload', beforeUnload)
onBeforeUnmount(() => {
  disposed = true
  window.removeEventListener('beforeunload', beforeUnload)
  window.removeEventListener('ctamap:url-change', onUrlChange)
  yearsController?.abort()
  cancelScopeRequests()
  historyController?.abort()
  receiptController?.abort()
})

const selectedId = computed(() => (selectedFeature.value ? featureIdOf(selectedFeature.value) : ''))

const scopeTag = computed(() => '匿名协作 · 待复核')

const yearMemoryKey = 'attribute-editor'
const availableYearOptions = ref([])
const yearLookup = ref('loading')
const yearError = ref('')
const years = computed(() => mergeYearOptions(availableYearOptions.value, preservedYearOptions(year.value)))
const yearAvailabilityNote = computed(() => {
  if (yearLookup.value === 'error') return yearError.value || '年份列表暂不可用，请重试。'
  const available = availableYearOptions.value
  if (!available.length) return '年份列表尚未确认，请等待加载或重试。'
  if (available.length >= FULL_YEAR_OPTIONS.length) return ''
  if (available.length === 1) {
    const only = available[0]
    return year.value === only
      ? `当前仅提供 ${only} 年原始精度数据。`
      : `当前仅提供 ${only} 年原始精度数据；${year.value} 年不在可用列表。`
  }
  return `当前可用原始精度年份：${available.join('、')}。`
})

const provinceOptions = computed(() => {
  const levels = catalog.value && catalog.value.levels ? catalog.value.levels : null
  const list = levels ? levels[level.value] : null
  if (!Array.isArray(list)) return []
  return list.filter((item) => item && typeof item.code === 'string')
})

const levelItems = computed(() =>
  LEVEL_ITEMS.map((item) => {
    const list = catalog.value && catalog.value.levels ? catalog.value.levels[item.key] : null
    return Array.isArray(list) ? { ...item, available: true } : item
  })
)

const activeFieldItem = computed(() => FIELD_ITEMS.find((item) => item.key === activeField.value) || FIELD_ITEMS[0])

const catalogMeta = computed(() => {
  const data = catalog.value
  if (!data) return ''
  const sourceYear = data.sourceYear !== undefined && data.sourceYear !== null ? data.sourceYear : data.year
  return data.inherited
    ? `目录沿用 ${sourceYear} 年`
    : `${sourceYear} 年目录`
})

const filteredFeatures = computed(() => {
  const term = searchTerm.value.trim().toLowerCase()
  // 辅助展示面不进入可选列表/搜索结果，但 features 与原始几何保持不变。
  const selectable = features.value.filter((feature) => !isDisplayOnlyCarrier(feature))
  if (!term) return selectable
  return selectable.filter((feature) => {
    const properties = feature.properties || {}
    return [properties.name, properties.code, properties.featureId, properties.kind, properties.provinceName]
      .some((value) => value !== undefined && value !== null && String(value).toLowerCase().includes(term))
  })
})

const editableFeatureCount = computed(() => features.value.filter((feature) => !isDisplayOnlyCarrier(feature)).length)

const selectedProperties = computed(() => {
  return selectedFeature.value && selectedFeature.value.properties ? selectedFeature.value.properties : {}
})

const mapGeometry = computed(() => {
  if (!selectedFeature.value) return null
  if (isCatalogueOnlyId(selectedId.value)) return null
  return originalGeometry.value
})

const mapFeature = computed(() => {
  if (!selectedFeature.value || isCatalogueOnlyId(selectedId.value)) return null
  return selectedFeature.value
})

// 属性页只读预览同一 native scope 返回的精确几何，不再绘概览简化几何。
const mapEditable = computed(() => false)

// 先做零拷贝结构探测；超过上限的巨型几何不再触发完整 geometryStructureStats 统计分配。
const geometryProbe = computed(() => probeGeometryStructure(originalGeometry.value, MAX_EDITABLE_POSITIONS))
const geometryOversized = computed(() => geometryProbe.value.exceeded)

const originalStats = computed(() => {
  if (!originalGeometry.value) return EMPTY_GEOMETRY_STATS
  if (geometryOversized.value) {
    const probe = geometryProbe.value
    return {
      polygonCount: probe.polygonCount,
      ringCount: probe.ringCount,
      holeCount: probe.holeCount,
      positionCount: probe.positionCount,
      vertexCount: null,
      maxRingPositions: probe.maxRingPositions,
      degraded: true
    }
  }
  return geometryStructureStats(originalGeometry.value)
})

const geometryLimitIssue = computed(() => {
  if (!originalGeometry.value) return ''
  const stats = originalStats.value
  if (!stats.polygonCount) {
    return '该要素没有可编辑的边界数据。'
  }
  if (geometryOversized.value || stats.positionCount > MAX_EDITABLE_POSITIONS) {
    return `几何包含 ${stats.positionCount} 个顶点，超过在线编辑上限 ${MAX_EDITABLE_POSITIONS}；已降级为只读属性查看（跳过完整 SVG 路径与逐点统计），请改用「备注」提交边界建议或前往原精度拓扑编辑器修改边界。`
  }
  if (stats.maxRingPositions > MAX_RING_HANDLES) {
    return `存在 ${stats.maxRingPositions} 个顶点的环，超过单环上限 ${MAX_RING_HANDLES}；请改用「备注」提交边界建议。`
  }
  return ''
})

const geometryEditable = computed(() => false)

const geometrySubmitBlocked = computed(() => activeField.value === 'geometry')

const nativePartial = computed(() => {
  const contract = nativeContract.value
  return Boolean(contract && (contract.fullCoverage === false || contract.partial === true || contract.previewOnly === true))
})

const nativeScopeLabel = computed(() => {
  const contract = nativeContract.value
  if (!contract) return ''
  const coverage = contract.coverage || {}
  const parts = []
  if (Array.isArray(coverage.years) && coverage.years.length) parts.push(coverage.years.join('、') + ' 年')
  if (Array.isArray(coverage.levels) && coverage.levels.length) parts.push(coverage.levels.map((item) => LEVEL_LABELS[item] || '其他层级').join('、'))
  if (Array.isArray(coverage.provinces) && coverage.provinces.length) {
    parts.push(coverage.provinces.map((code) => {
      const item = provinceOptions.value.find((entry) => entry.code === code)
      return item?.name || '其他省份'
    }).join('、'))
  }
  return parts.length ? parts.join(' · ') : '部分范围'
})

const nativeContractLabel = computed(() => {
  const contract = nativeContract.value
  if (!contract) return ''
  if (!nativePartial.value) return '原始精度'
  return contract.previewOnly ? '部分原始精度（预览）' : '部分原始精度'
})

const submissionProtection = computed(() => {
  if (!selectedFeature.value) return ''
  const contract = nativeContract.value
  if (!contract) return '数据尚未加载完成，暂不能提交属性修订。'
  if (contract.fullCoverage !== true || contract.partial === true || contract.previewOnly === true) {
    return '当前仅提供部分范围的数据，已停用属性提交；请在完整范围数据下重新核对后再提交。'
  }
  if (isCatalogueOnlyId(selectedId.value)) return '该要素为仅名录（分级参考）成员，不能提交属性修订。'
  if (isDisplayOnlyCarrier(selectedFeature.value)) return '该要素为辅助展示面（非真实行政单元），不能作为真实编辑目标提交。'
  return ''
})

const polygonComponents = computed(() => {
  if (geometryOversized.value) return []
  const geometry = editableGeometry.value || originalGeometry.value
  const polygons = extractPolygons(geometry)
  const areas = polygons.map((polygon) => ringArea(polygon[0] || []))
  let mainIndex = 0
  areas.forEach((area, index) => {
    if (area > areas[mainIndex]) mainIndex = index
  })
  return polygons.map((polygon, index) => {
    const outer = polygon[0] || []
    const holeCount = Math.max(0, polygon.length - 1)
    return {
      index,
      isMain: index === mainIndex,
      outerPoints: outer.length,
      ringCount: polygon.length,
      holeCount,
      label: `部件 ${index + 1}${index === mainIndex ? '（主）' : ''} · ${outer.length} 点${holeCount ? ` · ${holeCount} 孔` : ''}`
    }
  })
})

const selectedComponentInfo = computed(() => {
  return polygonComponents.value[componentIndex.value] || polygonComponents.value[0] || null
})

const selectedRingOptions = computed(() => {
  if (geometryOversized.value) return []
  const geometry = editableGeometry.value || originalGeometry.value
  const polygons = extractPolygons(geometry)
  const polygon = polygons[componentIndex.value] || polygons[0] || []
  return polygon.map((ring, index) => ({
    index,
    label: `${index === 0 ? '外环' : `孔洞 ${index}`} · ${ring.length} 点`
  }))
})

const selectedComponentGeometry = computed(() => {
  if (geometryOversized.value) return null
  const geometry = editableGeometry.value || originalGeometry.value
  const polygons = extractPolygons(geometry)
  const polygon = polygons[componentIndex.value] || polygons[0]
  if (!polygon || !polygon.length) return null
  return { type: 'Polygon', coordinates: polygon }
})

const mapFitGeometry = computed(() => {
  if (activeField.value === 'geometry' && focusSelectedComponent.value && selectedComponentGeometry.value) {
    return selectedComponentGeometry.value
  }
  return originalGeometry.value || editableGeometry.value
})

const selectedBbox = computed(() => {
  if (geometryOversized.value) return null
  return geometryBbox(originalGeometry.value || editableGeometry.value)
})

const oldValueDisplay = computed(() => {
  if (!selectedFeature.value) return ''
  const properties = selectedProperties.value
  if (activeField.value === 'name') {
    return properties.name !== undefined && properties.name !== null ? String(properties.name) : '（无名称）'
  }
  if (activeField.value === 'code') {
    return properties.code !== undefined && properties.code !== null ? String(properties.code) : '（无代码）'
  }
  if (activeField.value === 'note') {
    return properties.note !== undefined && properties.note !== null && properties.note !== ''
      ? String(properties.note)
      : '（无备注）'
  }
  return originalGeometrySummary.value
})

const originalGeometrySummary = computed(() => {
  if (!originalGeometry.value) return '（无几何数据）'
  if (geometryOversized.value) {
    return `${geometryProbe.value.positionCount} 个顶点（只读降级，未逐点统计）`
  }
  return `${geometryVertexCount(originalGeometry.value)} 个顶点`
})

const editableVertexCount = computed(() => {
  if (!editableGeometry.value) return 0
  if (geometryOversized.value) return null
  return geometryVertexCount(editableGeometry.value)
})

const geometryJson = computed(() => {
  if (!editableGeometry.value || geometryOversized.value) return ''
  try {
    return JSON.stringify(editableGeometry.value)
  } catch (error) {
    return ''
  }
})

const geometryByteLength = computed(() => {
  if (!geometryJson.value) return 0
  try {
    return new TextEncoder().encode(geometryJson.value).length
  } catch (error) {
    return geometryJson.value.length
  }
})

const geometryPrettyJson = computed(() => {
  if (!editableGeometry.value || geometryOversized.value) return ''
  try {
    return JSON.stringify(editableGeometry.value, null, 2)
  } catch (error) {
    return ''
  }
})

const canUndo = computed(() => undoStack.value.length > 0 && !!editableGeometry.value)
const canRedo = computed(() => redoStack.value.length > 0 && !!editableGeometry.value)

const atlasHref = computed(() => {
  const params = new URLSearchParams()
  params.set('year', String(year.value))
  params.set('level', level.value)
  const prov = province.value || (level.value === 'province' ? String(selectedProperties.value.provinceCode || '') : '')
  if (prov) params.set('province', prov)
  if (selectedId.value) params.set('featureId', selectedId.value)
  return `/atlas/?${params.toString()}`
})

const geometryEditorHint = computed(() => {
  if (!originalGeometry.value) return '这个地区没有边界数据，无法预览边界。'
  if (geometryOversized.value) {
    return `该要素几何超过在线编辑上限 ${MAX_EDITABLE_POSITIONS} 个坐标点，地图预览已降级为只读占位，边界修改请前往原精度拓扑编辑器。`
  }
  return '边界画布为原精度只读预览，边界修改请前往原精度拓扑编辑器。'
})

const boundaryEditHref = computed(() => {
  if (!selectedFeature.value) return ''
  const properties = selectedProperties.value
  const prov = level.value === 'province'
    ? String(properties.provinceCode || properties.code || province.value || '')
    : String(province.value || properties.provinceCode || '')
  const params = new URLSearchParams()
  params.set('year', String(year.value))
  params.set('level', level.value)
  if (/^\d{6}$/.test(prov)) params.set('province', prov)
  if (selectedId.value) params.set('featureId', selectedId.value)
  return `/edit/?${params.toString()}`
})

function featureIdOf(feature) {
  if (!feature || !feature.properties) return ''
  const raw = feature.properties.featureId
  return raw === undefined || raw === null ? '' : String(raw)
}

function normalizeFeature(raw) {
  if (!raw || raw.type !== 'Feature' || !raw.properties || typeof raw.properties !== 'object') return null
  const id = raw.properties.featureId
  if (id === undefined || id === null || String(id).trim() === '') return null
  return raw
}

function parseQuery() {
  const params = new URLSearchParams(window.location.search)
  const rawYear = params.get('year')
  const parsedYear = rawYear !== null && /^\d{4}$/.test(rawYear) ? Number(rawYear) : NaN
  const yearExplicit = Number.isInteger(parsedYear) && parsedYear >= YEAR_MIN && parsedYear <= YEAR_MAX
  const validYear = yearExplicit ? parsedYear : YEAR_MAX
  const rawLevel = (params.get('level') || '').toLowerCase()
  const validLevel = LEVEL_ITEMS.some((item) => item.key === rawLevel) ? rawLevel : 'province'
  const rawProvince = (params.get('province') || '').trim()
  const validProvince = /^\d{6}$/.test(rawProvince) ? rawProvince : ''
  const rawFeatureId = (params.get('featureId') || '').trim()
  return {
    year: validYear,
    yearExplicit,
    level: validLevel,
    province: validProvince,
    featureId: rawFeatureId
  }
}

function syncUrl() {
  try {
    const url = new URL(window.location.href)
    url.searchParams.set('year', String(year.value))
    url.searchParams.set('level', level.value)
    const currentProvince =
      province.value ||
      (level.value === 'province' ? String(selectedProperties.value.provinceCode || selectedProperties.value.code || '') : '')
    if (currentProvince) url.searchParams.set('province', currentProvince)
    else url.searchParams.delete('province')
    const fid = selectedId.value || selectedFeatureId.value
    if (fid) url.searchParams.set('featureId', fid)
    else url.searchParams.delete('featureId')
    if (url.href !== window.location.href) {
      window.history.replaceState(null, '', url)
    }
  } catch (error) {
    /* 忽略地址栏同步失败，不影响表单操作 */
  }
}

function describeError(error, fallback) {
  const message = error && error.message ? String(error.message) : ''
  if (!message) return fallback
  if (/failed to fetch|networkerror|load failed|network request failed/i.test(message)) {
    return '无法连接数据服务，请稍后重试。'
  }
  if (/\/api\/|HTTP\s*\d|rootVersion|scopeId|province=all|coverage|Stack|TypeError|ReferenceError|JSON/i.test(message)) return fallback
  return message
}

async function requestJson(url, options = {}) {
  const response = await fetch(url, {
    cache: 'no-store',
    ...options,
    headers: {
      Accept: 'application/json',
      ...(options.headers || {})
    }
  })
  let payload = null
  try {
    payload = await response.json()
  } catch (error) {
    payload = null
  }
  if (!response.ok) {
    const rawMessage = payload && payload.error ? String(payload.error) : ''
    const message = sanitizePublicMessage(rawMessage, '请求未能完成，请稍后重试。')
    const error = new Error(message)
    error.status = response.status
    throw error
  }
  return payload
}

function isCatalogueOnlyId(id) {
  return catalogueOnlyIds.value.includes(String(id ?? ''))
}

// 212 个已核实的地级辅助展示面：按真实 featureId + level + year 精确匹配，
// 只拒绝作为编辑目标；feature 与其原始几何仍留在 features 中，不删除、不改写。
function isDisplayOnlyCarrier(featureOrProperties) {
  return isDisplayOnlyPrefecture(featureOrProperties) === true
}

function cancelScopeRequests() {
  catalogController?.abort()
  featuresController?.abort()
  catalogReq += 1
  featuresReq += 1
  catalogLoading.value = false
  featuresLoading.value = false
}

function nativeContractError(message, extra = {}) {
  const detail = String(message || '数据暂时不可用，请稍后重试。')
  const error = new Error(detail)
  error.status = extra.status || 0
  error.code = extra.code || ''
  return error
}

function sanitizeCoverage(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const coverage = {
    mode: raw.mode == null ? '' : String(raw.mode),
    complete: raw.complete === true,
    fullCoverage: raw.fullCoverage === true,
    notNationwide: raw.notNationwide === true,
  }
  for (const key of ['years', 'levels', 'provinces', 'scopeIds', 'unsupported', 'completeScopeIds']) {
    if (Array.isArray(raw[key])) coverage[key] = raw[key].slice()
  }
  return coverage
}

function scopeLabelOf(contract) {
  return contract ? '部分范围' : '部分范围'
}

async function fetchNativeRootMeta(signal) {
  let response
  try {
    response = await fetch('/api/native-features-meta', {
      method: 'GET',
      cache: 'no-store',
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
      signal
    })
  } catch (error) {
    if (error && error.name === 'AbortError') throw error
    if (signal && signal.aborted) throw error
    throw nativeContractError('数据服务暂不可用，请稍后重试。')
  }
  let payload = null
  try { payload = await response.json() } catch { payload = null }
  if (!response.ok) {
    const rawDetail = payload && typeof payload.error === 'string' ? payload.error : ''
    const detail = sanitizePublicMessage(rawDetail, '请求未能完成，请稍后重试。')
    const partialUnavailable = payload && payload.code === 'partial_coverage_nationwide_unavailable'
    const message = partialUnavailable
      ? '当前仅提供部分范围的数据，未覆盖全国。'
      : '数据加载失败，请稍后重试。'
    throw nativeContractError(message, { status: response.status, code: payload?.code || '' })
  }
  if (!payload || typeof payload !== 'object' || Array.isArray(payload) || payload.ok !== true) {
    throw nativeContractError('当前数据暂时不可用，请稍后重试。')
  }
  const rootVersion = typeof payload.rootVersion === 'string' ? payload.rootVersion.trim() : ''
  if (!rootVersion) throw nativeContractError('当前数据暂时不可用，请稍后重试。')
  if (typeof payload.fullCoverage !== 'boolean') {
    throw nativeContractError('当前数据暂时不可用，请稍后重试。')
  }
  const partial = payload.partial === true
  if (payload.fullCoverage === true && partial) throw nativeContractError('当前数据暂时不可用，请稍后重试。')
  if (payload.fullCoverage === false && !partial) throw nativeContractError('当前数据暂时不可用，请稍后重试。')
  if (payload.previewOnly === true && payload.fullCoverage === true) throw nativeContractError('当前数据暂时不可用，请稍后重试。')
  const coverage = sanitizeCoverage(payload.coverage)
  if (payload.fullCoverage === false) {
    if (!coverage) throw nativeContractError('当前数据暂时不可用，请稍后重试。')
    if (coverage.complete === true || coverage.fullCoverage === true || coverage.notNationwide === false) {
      throw nativeContractError('当前数据暂时不可用，请稍后重试。')
    }
  } else if (coverage && (coverage.complete === false || coverage.fullCoverage === false)) {
    throw nativeContractError('当前数据暂时不可用，请稍后重试。')
  }
  // Sanitized meta only: never retain/display/forward baselineDependency (incl. baselineDependency.root).
  return {
    ok: true,
    rootVersion,
    scope: payload.scope == null ? '' : String(payload.scope),
    fullCoverage: payload.fullCoverage,
    partial,
    previewOnly: payload.previewOnly === true,
    coverage,
    overlay: payload.overlay && typeof payload.overlay === 'object' && !Array.isArray(payload.overlay)
      ? {
          kind: payload.overlay.kind == null ? '' : String(payload.overlay.kind),
          notNationwide: payload.overlay.notNationwide === true,
          years: Array.isArray(payload.overlay.years) ? payload.overlay.years.slice() : undefined,
          levels: Array.isArray(payload.overlay.levels) ? payload.overlay.levels.slice() : undefined,
        }
      : null
  }
}

function allowsDeclaredCompleteScopeAll(meta, target) {
  if (!meta || meta.fullCoverage === true || meta.partial !== true) return false
  if (!target || String(target.level) !== 'province' || String(target.province) !== 'all') return false
  const coverage = meta.coverage || {}
  const complete = Array.isArray(coverage.completeScopeIds) ? coverage.completeScopeIds.map(String) : []
  return complete.includes(`${Number(target.year)}/province/all`)
}

function ensurePartialScopeAllowed(meta, target) {
  if (!meta || meta.fullCoverage === true) return
  const coverage = meta.coverage || {}
  if (target.province === 'all' && !allowsDeclaredCompleteScopeAll(meta, target)) {
    throw nativeContractError('当前仅提供部分范围的数据，无法加载全国范围，请选择具体省份。')
  }
  if (Array.isArray(coverage.years) && !coverage.years.map(String).includes(String(target.year))) {
    throw nativeContractError('该年份不在当前可用范围内。')
  }
  if (Array.isArray(coverage.levels) && !coverage.levels.map(String).includes(String(target.level))) {
    throw nativeContractError('该层级不在当前可用范围内。')
  }
  if (Array.isArray(coverage.provinces) && target.province !== 'all' && !coverage.provinces.map(String).includes(String(target.province))) {
    throw nativeContractError('该省份不在当前可用范围内。')
  }
  if (Array.isArray(coverage.scopeIds) && !coverage.scopeIds.map(String).includes(scopeId)) {
    throw nativeContractError('当前所选范围不在可用范围内。')
  }
}

function validateNativeFeature(feature, target) {
  if (!feature || !feature.properties || typeof feature.properties !== 'object' || Array.isArray(feature.properties)) {
    return { error: '要素数据格式不符合要求。' }
  }
  const properties = feature.properties
  const keys = Object.keys(properties)
  if (keys.length !== NATIVE_FIELDS.length || keys.some((key) => !NATIVE_FIELDS.includes(key))) {
    return { error: '要素附加字段不符合要求。' }
  }
  const id = properties.featureId
  if (typeof id !== 'string' || !/^[^\s\x00-\x1f\x7f]{1,256}$/.test(id)) {
    return { error: '要素缺少有效标识。' }
  }
  if (Number(properties.year) !== Number(target.year)) {
    return { error: '要素年份与请求不一致。' }
  }
  if (String(properties.level) !== String(target.level)) {
    return { error: '要素层级与请求不一致。' }
  }
  const provinceCode = String(properties.provinceCode ?? '')
  if (target.province !== 'all' && provinceCode !== String(target.province)) {
    return { error: '要素所属省份与请求不一致。' }
  }
  if (String(target.level) === 'province' && !/^\d{6}$/.test(provinceCode)) {
    return { error: '要素缺少有效省级代码。' }
  }
  if (!Object.prototype.hasOwnProperty.call(feature, 'geometry')) {
    return { error: '要素缺少边界数据。' }
  }
  if (feature.geometry !== null) {
    const geometry = feature.geometry
    if (!geometry || typeof geometry !== 'object' || !['Polygon', 'MultiPolygon'].includes(geometry.type) || !Array.isArray(geometry.coordinates)) {
      return { error: '要素边界数据格式不符合要求。' }
    }
  }
  const preserved = {}
  for (const key of NATIVE_FIELDS) preserved[key] = properties[key]
  return { feature: { type: 'Feature', properties: preserved, geometry: feature.geometry === null ? null : feature.geometry } }
}

function validateNativeResult(result, target, meta) {
  if (!result || result.rejected) return { error: '当前数据暂时不可用，请稍后重试。' }
  if (result.precision !== 'native') return { error: '当前数据精度信息不符合要求。' }
  if (typeof result.rootVersion !== 'string' || !result.rootVersion) {
    return { error: '当前数据暂时不可用，请稍后重试。' }
  }
  if (result.rootVersion !== meta.rootVersion) {
    return { error: '数据已更新，请重新加载。' }
  }
  if (typeof result.fullCoverage !== 'boolean') {
    return { error: '当前数据暂时不可用，请稍后重试。' }
  }
  const partial = result.partial === true
  if (result.fullCoverage === true && partial) return { error: '当前数据暂时不可用，请稍后重试。' }
  if (result.previewOnly === true && result.fullCoverage === true) return { error: '当前数据暂时不可用，请稍后重试。' }
  const coverage = sanitizeCoverage(result.coverage)
  if (result.fullCoverage === false) {
    if (!partial) return { error: '当前数据暂时不可用，请稍后重试。' }
    if (!coverage) return { error: '当前数据暂时不可用，请稍后重试。' }
    if (coverage.complete === true || coverage.fullCoverage === true || coverage.notNationwide === false) {
      return { error: '当前数据暂时不可用，请稍后重试。' }
    }
    if (!result.scope && !coverage.mode) return { error: '当前数据暂时不可用，请稍后重试。' }
    if (target.province === 'all' && !allowsDeclaredCompleteScopeAll({ fullCoverage: result.fullCoverage, partial: result.partial, coverage }, target)) {
      return { error: '当前仅提供部分范围的数据，无法加载全国范围，请选择具体省份。' }
    }
    if (Array.isArray(coverage.years) && !coverage.years.map(String).includes(String(target.year))) {
      return { error: '该年份不在当前可用范围内。' }
    }
    if (Array.isArray(coverage.levels) && !coverage.levels.map(String).includes(String(target.level))) {
      return { error: '该层级不在当前可用范围内。' }
    }
    if (Array.isArray(coverage.provinces) && target.province !== 'all' && !coverage.provinces.map(String).includes(String(target.province))) {
      return { error: '该省份不在当前可用范围内。' }
    }
    if (Array.isArray(coverage.scopeIds) && !coverage.scopeIds.map(String).includes(scopeId)) {
      return { error: '当前所选范围不在可用范围内。' }
    }
  } else if (coverage && (coverage.complete === false || coverage.fullCoverage === false)) {
    return { error: '当前数据暂时不可用，请稍后重试。' }
  }
  const features = []
  const ids = new Set()
  const rawFeatures = Array.isArray(result.features) ? result.features : []
  for (const raw of rawFeatures) {
    const checked = validateNativeFeature(raw, target)
    if (checked.error) return { error: checked.error }
    const id = checked.feature.properties.featureId
    if (ids.has(id)) return { error: '要素标识存在重复，请重新加载。' }
    ids.add(id)
    features.push(checked.feature)
  }
  if (!features.length) return { error: '当前范围没有可显示的要素。' }
  const catalogueOnlyIds = Array.isArray(result.catalogueOnlyIds)
    ? result.catalogueOnlyIds.filter((id) => typeof id === 'string' && id)
    : []
  const warnings = Array.isArray(result.warnings)
    ? result.warnings.filter((item) => typeof item === 'string' && item.trim())
    : []
  return {
    features,
    contract: {
      rootVersion: result.rootVersion,
      scope: result.scope || (coverage && coverage.mode) || '',
      fullCoverage: result.fullCoverage,
      partial,
      previewOnly: result.previewOnly === true,
      coverage,
      catalogueOnlyIds,
      warnings
    }
  }
}

function formatNativeLoadError(error) {
  let message = error && error.message ? String(error.message) : '数据加载失败，请稍后重试。'
  if (error && error.status === 409 && !/部分范围|不在当前可用范围/.test(message)) {
    message = '当前仅提供部分范围的数据，无法加载所选范围。'
  }
  if (error && error.status === 503 && !/暂不可用/.test(message)) {
    message = '数据服务暂不可用，请稍后重试。'
  }
  const status = error && error.status
  if (status === 401 || status === 403) return describeError({ message, status }, message)
  return message
}

function reconcileProvince() {
  const options = provinceOptions.value
  if (!options.length) return
  const exists = options.some((item) => item.code === province.value)
  if (level.value === 'province') {
    if (province.value && !exists) province.value = ''
    return
  }
  if (!exists) province.value = options[0].code
}

function clearSelectionState() {
  selectedFeature.value = null
  selectedFeatureId.value = ''
  originalGeometry.value = null
  editableGeometry.value = null
  baseGeometryJson.value = ''
  geometryDirty.value = false
  geometryPreview.value = false
  componentIndex.value = 0
  ringIndex.value = 0
  focusSelectedComponent.value = false
  undoStack.value = []
  redoStack.value = []
  activeField.value = 'name'
  values.name = ''
  values.code = ''
  values.note = ''
  source.value = ''
  reason.value = ''
  formError.value = ''
  successProposal.value = null
  notice.value = ''
  draftSavedAt.value = ''
  availableDraft.value = null
  proposals.value = []
  historyError.value = ''
  historyLoading.value = false
  historyController?.abort()
  historyReq += 1
  savedFormSignature = ''
}

function resetFormForFeature(feature) {
  const properties = feature && feature.properties ? feature.properties : {}
  activeField.value = 'name'
  values.name = properties.name !== undefined && properties.name !== null ? String(properties.name) : ''
  values.code = properties.code !== undefined && properties.code !== null ? String(properties.code) : ''
  values.note = ''
  source.value = ''
  reason.value = ''
  formError.value = ''
  successProposal.value = null
  draftSavedAt.value = ''
  availableDraft.value = null
  geometryDirty.value = false
  geometryPreview.value = false
  componentIndex.value = 0
  ringIndex.value = 0
  focusSelectedComponent.value = false
  undoStack.value = []
  redoStack.value = []
  notice.value = ''
}

function setupGeometry(feature) {
  const geometry = feature && !isCatalogueOnlyId(featureIdOf(feature)) && feature.geometry ? feature.geometry : null
  componentIndex.value = 0
  ringIndex.value = 0
  focusSelectedComponent.value = false
  if (!geometry) {
    originalGeometry.value = null
    editableGeometry.value = null
    baseGeometryJson.value = ''
    return
  }
  const probe = probeGeometryStructure(geometry, MAX_EDITABLE_POSITIONS)
  if (probe.exceeded) {
    // 巨型只读几何不复制、不序列化基线：避免选择要素时同步深拷贝与生成超大 JSON；
    // 地图与统计走降级路径，属性查看/提交仍使用原要素，不改动几何内容。
    originalGeometry.value = geometry
    editableGeometry.value = geometry
    baseGeometryJson.value = ''
    return
  }
  const cloned = cloneGeometry(geometry)
  originalGeometry.value = cloned
  // 编辑基线是完整原始几何：不简化、不截断任何多边形、外环或孔洞。
  editableGeometry.value = cloned ? cloneGeometry(cloned) : null
  baseGeometryJson.value = editableGeometry.value ? JSON.stringify(editableGeometry.value) : ''
}

function clampGeometrySelection() {
  const count = polygonComponents.value.length
  if (!count) {
    componentIndex.value = 0
    ringIndex.value = 0
    return
  }
  if (componentIndex.value < 0 || componentIndex.value >= count) {
    componentIndex.value = 0
    ringIndex.value = 0
  }
  const info = polygonComponents.value[componentIndex.value]
  const ringCount = info ? info.ringCount : 1
  if (ringIndex.value < 0 || ringIndex.value >= ringCount) {
    ringIndex.value = 0
  }
}

function isGeometryChanged(geometry) {
  if (!geometry || !baseGeometryJson.value) return false
  try {
    return JSON.stringify(geometry) !== baseGeometryJson.value
  } catch (error) {
    return true
  }
}

function selectFeature(feature, options = {}) {
  if (!feature) return
  // 辅助展示面不可作为真实行政单元编辑目标；原始几何仍保留在 features 中供约束使用。
  if (isDisplayOnlyCarrier(feature)) {
    notice.value = '该要素为辅助展示面（仅用于展示，非真实行政单元），不能作为真实编辑目标。'
    return
  }
  const properties = feature.properties || {}
  const id = featureIdOf(feature)
  const previous = selectedFeature.value
  const previousId = previous ? featureIdOf(previous) : ''
  const same =
    !!previous &&
    previousId === id &&
    String(previous.properties && previous.properties.year) === String(properties.year) &&
    String(previous.properties && previous.properties.level) === String(properties.level)

  if (!same && previous && !options.skipConfirm && !confirmDiscard()) return
  selectedFeatureId.value = id
  selectedFeature.value = feature

  if (level.value === 'province') {
    const code = String(properties.provinceCode || properties.code || '')
    if (/^\d{6}$/.test(code)) province.value = code
  }

  if (!same) {
    setupGeometry(feature)
    resetFormForFeature(feature)
    savedFormSignature = formSignature()
    checkDraft()
    loadHistory()
    if (isCatalogueOnlyId(id)) notice.value = '该要素为仅名录（分级参考）成员，不绘制参考边界。'
  }

  if (options.updateUrl !== false) syncUrl()
}

function clearSelection() {
  clearSelectionState()
  syncUrl()
}

async function loadCatalog(targetYear) {
  catalogController?.abort()
  catalogController = new AbortController()
  const signal = catalogController.signal
  const reqId = ++catalogReq
  catalogLoading.value = true
  catalogError.value = ''
  try {
    const payload = await requestJson(`/api/catalog?year=${encodeURIComponent(targetYear)}`, { signal })
      if (!payload || typeof payload !== 'object' || !payload.levels || typeof payload.levels !== 'object') {
      throw new Error('年度目录暂时不可用，请稍后重试。')
    }
    if (reqId !== catalogReq || signal.aborted) return null
    catalog.value = payload
    return payload
  } catch (error) {
    if (reqId !== catalogReq || signal.aborted || error?.name === 'AbortError') return null
    catalog.value = null
    catalogError.value = describeError(error, '加载年度目录失败')
    return null
  } finally {
    if (reqId === catalogReq) catalogLoading.value = false
  }
}

async function loadFeatures(options = {}) {
  featuresController?.abort()
  featuresController = new AbortController()
  const signal = featuresController.signal
  const reqId = ++featuresReq
  const targetYear = year.value
  const targetLevel = level.value
  const targetProvince = province.value
  const targetSelectId =
    options.selectFeatureId !== undefined
      ? String(options.selectFeatureId || '')
      : options.autoSelect
        ? ''
        : selectedFeatureId.value

  nativeWarnings.value = []
  catalogueOnlyIds.value = []
  nativeContract.value = null
  let provinceParam = 'all'
  if (targetLevel !== 'province') {
    if (!/^\d{6}$/.test(targetProvince)) {
      features.value = []
      featuresError.value = '请选择省份后再加载要素列表'
      featureListLoaded.value = false
      featuresLoading.value = false
      return
    }
    provinceParam = targetProvince
  }

  featuresLoading.value = true
  featuresError.value = ''
  featureListLoaded.value = false
  try {
    const target = { year: Number(targetYear), level: targetLevel, province: provinceParam }
    // New 7777 contract: fetch meta root lock, bind it to the shared atlas/api.js
    // versioned native helper before any read (Root A -> B cache isolation).
    const meta = await fetchNativeRootMeta(signal)
    if (reqId !== featuresReq || signal.aborted) return
    setNativeRootVersion(meta.rootVersion)
    ensurePartialScopeAllowed(meta, target)
    // Single same-scope native read via shared helper (attributes + read-only geometry).
    const result = await fetchNativeFeatures({
      year: target.year,
      level: target.level,
      province: target.province
    }, signal)
    if (reqId !== featuresReq || signal.aborted) return
    const checked = validateNativeResult(result, target, meta)
    if (checked.error) throw nativeContractError(checked.error, { status: result?.responseStatus || 0 })
    const list = checked.features
    nativeContract.value = checked.contract
    nativeWarnings.value = checked.contract.warnings
    catalogueOnlyIds.value = checked.contract.catalogueOnlyIds
    features.value = list
    featureListLoaded.value = true

    if (targetSelectId) {
      const found = list.find((feature) => featureIdOf(feature) === targetSelectId)
      if (!found) {
        clearSelectionState()
        notice.value = `未找到该要素（${targetSelectId}），请从左侧重新选择。`
      } else if (isDisplayOnlyCarrier(found)) {
        // 深链指向辅助展示面时不自动选中；features 原样保留（含原始几何）。
        clearSelectionState()
        notice.value = '该要素为辅助展示面（仅用于展示，非真实行政单元），不能作为真实编辑目标。'
      } else {
        selectFeature(found, { updateUrl: false })
      }
    } else {
      let candidate = null
      if (targetLevel === 'province' && targetProvince) {
        candidate = list.find((feature) => {
          if (isDisplayOnlyCarrier(feature)) return false
          const properties = feature.properties || {}
          return String(properties.code || '') === targetProvince || String(properties.provinceCode || '') === targetProvince
        })
      }
      if (!candidate && options.autoSelect !== false) {
        candidate = list.find((feature) => !isDisplayOnlyCarrier(feature)) || null
      }
      if (candidate && !isDisplayOnlyCarrier(candidate)) selectFeature(candidate, { updateUrl: false })
      else {
        clearSelectionState()
      }
    }
    syncUrl()
  } catch (error) {
    if (reqId !== featuresReq || signal.aborted || error?.name === 'AbortError') return
    nativeContract.value = null
    nativeWarnings.value = []
    catalogueOnlyIds.value = []
    features.value = []
    featureListLoaded.value = false
    featuresError.value = formatNativeLoadError(error)
    clearSelectionState()
  } finally {
    if (reqId === featuresReq) featuresLoading.value = false
  }
}

function retryCatalog() {
  loadCatalog(year.value).then((payload) => {
    if (!payload) return
    reconcileProvince()
    loadFeatures({ autoSelect: true })
  })
}

function retryFeatures() {
  if (!catalog.value && !catalogLoading.value) {
    retryCatalog()
    return
  }
  reconcileProvince()
  loadFeatures({ autoSelect: true })
}

async function handleYearChange(event) {
  const parsed = validYearValue(event.target.value)
  if (parsed === null || !confirmDiscard()) {
    event.target.value = String(year.value ?? '')
    return
  }
  if (yearLookup.value !== 'ok' || !availableYearOptions.value.includes(parsed)) {
    event.target.value = String(year.value ?? '')
    return
  }
  cancelScopeRequests()
  year.value = parsed
  rememberSuccessfulYear(yearMemoryKey, parsed)
  clearSelectionState()
  catalog.value = null
  catalogError.value = ''
  features.value = []
  featuresError.value = ''
  featureListLoaded.value = false
  searchTerm.value = ''
  const payload = await loadCatalog(year.value)
  if (!payload) return
  reconcileProvince()
  await loadFeatures({ autoSelect: true })
}

async function handleLevelChange(nextLevel) {
  if (yearLookup.value !== 'ok' || year.value === null) return
  if (nextLevel === level.value || !confirmDiscard()) return
  cancelScopeRequests()
  level.value = nextLevel
  clearSelectionState()
  features.value = []
  featuresError.value = ''
  featureListLoaded.value = false
  searchTerm.value = ''
  if (!catalog.value && !catalogLoading.value) {
    const payload = await loadCatalog(year.value)
    if (!payload) return
  }
  reconcileProvince()
  await loadFeatures({ autoSelect: true })
}

async function handleProvinceChange(event) {
  if (yearLookup.value !== 'ok' || year.value === null) {
    event.target.value = province.value
    return
  }
  const nextProvince = event.target.value
  if (nextProvince === province.value) return
  if (!confirmDiscard()) { event.target.value = province.value; return }
  cancelScopeRequests()
  province.value = nextProvince
  if (level.value === 'province') {
    if (!province.value) {
      clearSelection()
      return
    }
    const match = features.value.find((feature) => {
      if (isDisplayOnlyCarrier(feature)) return false
      const properties = feature.properties || {}
      return String(properties.code || '') === province.value || String(properties.provinceCode || '') === province.value
    })
    if (match) {
      selectFeature(match, { skipConfirm: true })
      return
    }
    clearSelectionState()
    await loadFeatures({ autoSelect: true })
    return
  }
  if (!province.value) return
  clearSelectionState()
  await loadFeatures({ autoSelect: true })
}

function currentDraftKey() {
  if (!selectedFeature.value) return ''
  const properties = selectedProperties.value
  const prov =
    level.value === 'province'
      ? String(properties.provinceCode || properties.code || province.value || '')
      : String(province.value || properties.provinceCode || '')
  return `${DRAFT_PREFIX}${year.value}:${level.value}:${prov}:${selectedId.value}`
}

function checkDraft() {
  availableDraft.value = null
  const key = currentDraftKey()
  if (!key) return
  try {
    const raw = window.localStorage.getItem(key)
    if (!raw) return
    const parsed = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object') return
    availableDraft.value = {
      key,
      savedAt: parsed.savedAt ? String(parsed.savedAt) : '',
      data: parsed
    }
  } catch (error) {
    availableDraft.value = null
  }
}

function restoreDraft() {
  const draft = availableDraft.value
  if (!draft || !draft.data) return
  const data = draft.data
  if (FIELD_ITEMS.some((item) => item.key === data.field)) {
    activeField.value = data.field
  }
  if (data.values && typeof data.values === 'object') {
    values.name = data.values.name !== undefined && data.values.name !== null ? String(data.values.name) : values.name
    values.code = data.values.code !== undefined && data.values.code !== null ? String(data.values.code) : values.code
    values.note = data.values.note !== undefined && data.values.note !== null ? String(data.values.note) : ''
  }
  source.value = data.source !== undefined && data.source !== null ? String(data.source) : ''
  reason.value = data.reason !== undefined && data.reason !== null ? String(data.reason) : ''

  // 旧草稿可能含概览简化几何：只恢复属性/依据/理由，忽略旧边界几何。
  const ignoredLegacyGeometry = Boolean(data.geometry)
  draftSavedAt.value = draft.savedAt
  savedFormSignature = formSignature()
  availableDraft.value = null
  formError.value = ''
  successProposal.value = null
  notice.value = ignoredLegacyGeometry
    ? '已恢复本地草稿中的属性内容；旧草稿中的边界几何已忽略，边界修改请前往原精度拓扑编辑器。'
    : '已恢复本地草稿。'
}

function discardDraft() {
  const draft = availableDraft.value
  if (!draft) return
  try {
    window.localStorage.removeItem(draft.key)
  } catch (error) {
    /* 忽略存储异常 */
  }
  availableDraft.value = null
  notice.value = '已丢弃草稿。'
}

function saveDraft() {
  if (!selectedFeature.value) {
    formError.value = '请先选择要素再保存草稿'
    return
  }
  const key = currentDraftKey()
  if (!key) return
  const savedAt = new Date().toISOString()
  const data = {
    version: 1,
    savedAt,
    year: year.value,
    level: level.value,
    province: province.value,
    featureId: selectedId.value,
    field: activeField.value,
    values: { name: values.name, code: values.code, note: values.note },
    source: source.value,
    reason: reason.value,
    componentIndex: componentIndex.value,
    ringIndex: ringIndex.value,
    geometry: null,
    geometryDirty: false
  }
  try {
    window.localStorage.setItem(key, JSON.stringify(data))
    savedFormSignature = formSignature()
    draftSavedAt.value = savedAt
    availableDraft.value = null
    formError.value = ''
    successProposal.value = null
    notice.value = `草稿已保存（${formatLocalTime(savedAt)}）。`
  } catch (error) {
    formError.value = '草稿保存失败：本地存储不可用或空间不足'
  }
}

function removeCurrentDraft() {
  const key = currentDraftKey()
  if (!key) return
  try {
    window.localStorage.removeItem(key)
  } catch (error) {
    /* 忽略存储异常 */
  }
  draftSavedAt.value = ''
  availableDraft.value = null
}

function clearDraftManually() {
  removeCurrentDraft()
  savedFormSignature = '{}'
  notice.value = '已清除草稿。'
  formError.value = ''
  successProposal.value = null
}

function setField(field) {
  if (!FIELD_ITEMS.some((item) => item.key === field)) return
  if (field === activeField.value) return
  activeField.value = field
  formError.value = ''
  successProposal.value = null
  if (field !== 'geometry') geometryPreview.value = false
}

function clearFormFeedback() {
  if (formError.value) formError.value = ''
  if (successProposal.value) successProposal.value = null
}

function pushUndo() {
  if (!editableGeometry.value) return
  undoStack.value.push(cloneGeometry(editableGeometry.value))
  if (undoStack.value.length > MAX_UNDO) undoStack.value.shift()
  redoStack.value = []
}

function handleGeometryDragStart() {
  if (submitting.value || !editableGeometry.value) return
  pushUndo()
  geometryDirty.value = true
  geometryPreview.value = false
  formError.value = ''
  successProposal.value = null
}

function handleGeometryUpdate(nextGeometry) {
  if (submitting.value || !nextGeometry) return
  editableGeometry.value = nextGeometry
  geometryDirty.value = isGeometryChanged(nextGeometry)
  formError.value = ''
}

function undoGeometry() {
  if (!canUndo.value) return
  redoStack.value.push(cloneGeometry(editableGeometry.value))
  const previous = undoStack.value.pop()
  editableGeometry.value = cloneGeometry(previous)
  geometryDirty.value = isGeometryChanged(editableGeometry.value)
  formError.value = ''
}

function redoGeometry() {
  if (!canRedo.value) return
  undoStack.value.push(cloneGeometry(editableGeometry.value))
  const next = redoStack.value.pop()
  editableGeometry.value = cloneGeometry(next)
  geometryDirty.value = isGeometryChanged(editableGeometry.value)
  formError.value = ''
}

function resetGeometry() {
  if (!originalGeometry.value) {
    formError.value = '该要素没有原始几何，无法重置'
    return
  }
  pushUndo()
  editableGeometry.value = cloneGeometry(originalGeometry.value)
  baseGeometryJson.value = editableGeometry.value ? JSON.stringify(editableGeometry.value) : ''
  geometryDirty.value = false
  geometryPreview.value = false
  clampGeometrySelection()
  formError.value = ''
}

function handleComponentChange() {
  if (!Number.isInteger(componentIndex.value) || componentIndex.value < 0) componentIndex.value = 0
  ringIndex.value = 0
  geometryPreview.value = false
}

function handleRingChange() {
  if (!Number.isInteger(ringIndex.value) || ringIndex.value < 0) ringIndex.value = 0
  geometryPreview.value = false
}

function handleMapSelectComponent(index) {
  if (!Number.isInteger(index)) return
  componentIndex.value = index
  ringIndex.value = 0
  geometryPreview.value = false
}

function loadHistory(options = {}) {
  const feature = selectedFeature.value
  if (!feature) {
    proposals.value = []
    return Promise.resolve()
  }
  historyController?.abort()
  historyController = new AbortController()
  const signal = historyController.signal
  const reqId = ++historyReq
  historyLoading.value = true
  historyError.value = ''
  const params = new URLSearchParams({
    year: String(year.value),
    featureId: featureIdOf(feature)
  })
  return requestJson(`/api/proposals?${params.toString()}`, { signal })
    .then((payload) => {
      if (reqId !== historyReq || signal.aborted) return
      if (!payload || !Array.isArray(payload.proposals)) {
        throw new Error('提案历史暂时不可用，请稍后重试。')
      }
      proposals.value = payload.proposals
    })
    .catch((error) => {
      if (reqId !== historyReq || signal.aborted || error?.name === 'AbortError') return
      if (!options.silent) historyError.value = describeError(error, '加载提案历史失败')
    })
    .finally(() => {
      if (reqId === historyReq) historyLoading.value = false
    })
}

function buildNewValueForSubmit() {
  if (!selectedFeature.value) return { error: '请先选择要素' }
  const field = activeField.value
  if (field === 'geometry') {
    if (geometryLimitIssue.value) return { error: geometryLimitIssue.value }
    if (!editableGeometry.value || !geometryEditable.value) return { error: '当前要素没有可提交的边界几何' }
    const geometryError = validateGeometryForSubmit(editableGeometry.value)
    if (geometryError) return { error: `边界几何无效：${geometryError}` }
    let text = ''
    try {
      text = JSON.stringify(editableGeometry.value)
    } catch (error) {
      return { error: '边界几何无法序列化' }
    }
    if (!text) return { error: '边界几何不能为空' }
    if (new TextEncoder().encode(text).length > 2_000_000) {
      return { error: '几何数据超过 2 MB 上限，请改用「备注」提交边界建议' }
    }
    return { value: text }
  }

  const raw = String(values[field] !== undefined && values[field] !== null ? values[field] : '').trim()
  if (!raw) return { error: `${FIELD_LABELS[field] || '新值'}不能为空` }
  const properties = selectedProperties.value

  if (field === 'name') {
    if (raw.length > MAX_NAME) return { error: `名称不能超过 ${MAX_NAME} 个字符` }
    const oldName = properties.name !== undefined && properties.name !== null ? String(properties.name).trim() : ''
    if (raw === oldName) return { error: '名称与原值相同，无需提交修订' }
  } else if (field === 'code') {
    if (!CODE_RE.test(raw)) {
      return { error: '代码格式无效（仅字母、数字、下划线和连字符，最长 64 位）' }
    }
    const oldCode = properties.code !== undefined && properties.code !== null ? String(properties.code).trim() : ''
    if (raw === oldCode) return { error: '代码与原值相同，无需提交修订' }
  } else if (field === 'note') {
    if (raw.length > MAX_NOTE) return { error: `备注不能超过 ${MAX_NOTE} 个字符` }
  } else {
    return { error: '字段无效' }
  }
  return { value: raw }
}

async function submitProposal() {
  if (submitting.value) return
  formError.value = ''
  successProposal.value = null
  resetReceipt()
  if (!selectedFeature.value) {
    formError.value = '请先选择要修订的要素'
    return
  }
  const field = activeField.value
  if (field === 'geometry') {
    formError.value = '边界修改请前往原精度拓扑编辑器。'
    return
  }
  if (submissionProtection.value) {
    formError.value = submissionProtection.value
    return
  }
  const contactCheck = validateGuestContact({ username: guestUsername.value, email: guestEmail.value })
  if (!contactCheck.ok) {
    formError.value = `请检查联系方式：${contactCheck.message}`
    return
  }
  const built = buildNewValueForSubmit()
  if (built.error) {
    formError.value = built.error
    return
  }
  const trimmedSource = source.value.trim()
  const trimmedReason = reason.value.trim()
  if (!trimmedSource) {
    formError.value = '请填写依据来源'
    return
  }
  if (trimmedSource.length > MAX_SOURCE) {
    formError.value = `依据来源不能超过 ${MAX_SOURCE} 个字符`
    return
  }
  if (!trimmedReason) {
    formError.value = '请填写修订理由'
    return
  }
  if (trimmedReason.length > MAX_REASON) {
    formError.value = `修订理由不能超过 ${MAX_REASON} 个字符`
    return
  }

  const properties = selectedProperties.value
  const submitProvince =
    level.value === 'province'
      ? String(properties.provinceCode || properties.code || province.value || '')
      : String(province.value || properties.provinceCode || '')
  if (!/^\d{6}$/.test(submitProvince)) {
    formError.value = '缺少有效的六位省级代码，无法提交提案'
    return
  }
  const featureId = featureIdOf(selectedFeature.value)
  if (!featureId) {
    formError.value = '缺少要素标识，无法提交提案'
    return
  }

  const payload = {
    year: Number(year.value),
    level: level.value,
    province: submitProvince,
    featureId,
    field,
    newValue: built.value,
    reason: trimmedReason,
    source: trimmedSource,
    // 联系方式置顶字段，仅供私下回复；服务端存入私有联系表，不回显到公开记录。
    username: contactCheck.username,
    email: contactCheck.email
  }

  submitting.value = true
  try {
    // Submission protection: re-read current root meta and require exact loaded
    // rootVersion + full coverage (not partial/preview) before any attribute POST.
    const currentMeta = await fetchNativeRootMeta()
    if (!nativeContract.value || currentMeta.rootVersion !== nativeContract.value.rootVersion) {
      formError.value = '数据已更新，当前选择已过期，请重新加载地区后再核对提交；本次未提交。'
      return
    }
    if (currentMeta.fullCoverage !== true || currentMeta.partial === true || currentMeta.previewOnly === true) {
      formError.value = '当前数据不再完整，已停用属性提交；本次未提交。'
      return
    }
    const response = await requestJson('/api/proposals', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    })
    if (!response || !response.proposal) {
      throw new Error('提交结果暂时无法确认，请刷新后核对提交记录。')
    }
    const proposal = response.proposal
    successProposal.value = proposal
    formError.value = ''
    removeCurrentDraft()
    savedFormSignature = '{}'
    await loadHistory({ silent: true })
    // 回执：按提案 id 查询公开状态（GET /api/v1/contributions/:id）。
    loadReceipt(proposal.id)
    notice.value = `已提交修订提案 #${proposal.id}（${featureStatusLabel(proposal.status)}）。`
  } catch (error) {
    formError.value = describeError(error, '提交修订提案失败')
  } finally {
    submitting.value = false
  }
}

/* 公开回执查询：只按提案 id 读取状态，失败不阻塞提交，也不重复提交。 */
async function loadReceipt(id) {
  const key = id === null || id === undefined ? '' : String(id).trim()
  if (!key) return
  receiptLoading.value = true
  receiptError.value = ''
  try {
    const payload = await requestJson(`/api/v1/contributions/${encodeURIComponent(key)}`)
    receipt.value = normalizeReceipt(payload)
    if (!receipt.value) receiptError.value = '回执内容无法确认，可稍后按提案编号重查。'
  } catch (error) {
    // 404 / 503 说明回执暂不可用；提交本身已成功，保留 id 供稍后重查。
    receipt.value = null
    receiptError.value = describeError(error, '回执暂不可用，可稍后按提案编号重查。')
  } finally {
    receiptLoading.value = false
  }
}

async function retryReceipt() {
  const id = successProposal.value ? successProposal.value.id : ''
  if (!id) return
  await loadReceipt(id)
}

function formatLocalTime(value) {
  if (!value) return '时间未知'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  const pad = (number) => String(number).padStart(2, '0')
  return `${date.getMonth() + 1} 月 ${date.getDate()} 日 ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function displayFieldOldValue() {
  return oldValueDisplay.value
}

/*
 * 回执状态（最小回执 {id,status,kind,version,createdAt,updatedAt}）：
 * pending/advised/approved/rejected 是审核队列内部状态；triaged/adopted 是旧 009 口径。
 * approved 只表示人工批准，仍待本机发布，绝不代表正式发布。
 */
const RECEIPT_STATUS_LABELS = {
  pending: '待复核',
  advised: '已收到审核意见',
  approved: '已批准 · 待发布',
  triaged: '已转审核',
  adopted: '已发布',
  accepted: '已采纳',
  rejected: '未采纳',
  needs_info: '需补充'
}
function featureStatusLabel(status) {
  return status ? RECEIPT_STATUS_LABELS[status] || `状态：${status}` : '待复核'
}

const RECEIPT_KIND_LABELS = {
  attribute: '属性修订',
  geometry: '边界几何',
  topology: '边界拓扑',
  message: '留言'
}
function featureKindLabel(kind) {
  return kind ? RECEIPT_KIND_LABELS[kind] || String(kind) : '—'
}

function receiptVersionText(value) {
  // version 0 是合法初始版本，不能用 falsy 判断吞掉。
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? String(value) : '—'
}

/* 最小回执归一化：只取公布的六个字段，缺字段不补造内容。 */
function normalizeReceipt(payload) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) return null
  const id = payload.id === null || payload.id === undefined ? '' : String(payload.id).trim()
  if (!id) return null
  return {
    id,
    status: typeof payload.status === 'string' ? payload.status.trim() : '',
    kind: typeof payload.kind === 'string' ? payload.kind.trim() : '',
    version: typeof payload.version === 'number'
      ? (Number.isSafeInteger(payload.version) && payload.version >= 0 ? payload.version : null)
      : (payload.version === null || payload.version === undefined || payload.version === ''
          ? null
          : (Number.isSafeInteger(Number(payload.version)) && Number(payload.version) >= 0 ? Number(payload.version) : null)),
    createdAt: payload.createdAt === null || payload.createdAt === undefined ? '' : String(payload.createdAt),
    updatedAt: payload.updatedAt === null || payload.updatedAt === undefined ? '' : String(payload.updatedAt)
  }
}

async function initializeEditor() {
  if (editorInitialized) return
  editorInitialized = true
  const query = parseQuery()
  yearsController = new AbortController()
  try {
    const result = await loadYearOptions(yearsController.signal)
    if (disposed) return
    availableYearOptions.value = result.options
    if (!result.ok) {
      yearLookup.value = 'error'
      yearError.value = yearAvailabilityErrorText(result.error, '年份列表暂不可用')
      if (!query.yearExplicit) year.value = getRememberedYear(yearMemoryKey)
      year.value = query.yearExplicit ? query.year : year.value
      level.value = query.level
      province.value = query.province
      initialFeatureId = query.featureId
      notice.value = ''
      return
    }
    yearLookup.value = 'ok'
    yearError.value = ''
    year.value = query.yearExplicit ? query.year : latestYear(result.options)
    if (availableYearOptions.value.includes(Number(year.value))) rememberSuccessfulYear(yearMemoryKey, year.value)
  } catch (error) {
    if (error?.name === 'AbortError' || disposed) return
    yearLookup.value = 'error'
    yearError.value = yearAvailabilityErrorText(error, '年份列表暂不可用')
    if (!query.yearExplicit) year.value = getRememberedYear(yearMemoryKey)
    year.value = query.yearExplicit ? query.year : year.value
    level.value = query.level
    province.value = query.province
    initialFeatureId = query.featureId
    notice.value = ''
    return
  }
  level.value = query.level
  province.value = query.province
  initialFeatureId = query.featureId
  notice.value = ''
  const payload = await loadCatalog(year.value)
  if (!payload) return
  reconcileProvince()
  await loadFeatures({
    selectFeatureId: initialFeatureId,
    autoSelect: !initialFeatureId
  })
}

async function retryYears() {
  editorInitialized = false
  await initializeEditor()
}

function onUrlChange() {
  const next = validYearValue(new URLSearchParams(window.location.search).get('year'))
  if (next === null || next === year.value) return
  year.value = next
  if (yearLookup.value === 'ok') {
    handleYearChange({ target: { value: String(next) } })
  }
}

onMounted(async () => {
  window.addEventListener('ctamap:url-change', onUrlChange)
  // 匿名协作：进入即加载，不再探测 /api/session 或 Access 会话。
  await initializeEditor()
})
</script>

<template>
  <article class="editor-page">
    <header class="editor-hero">
      <div class="editor-hero__copy">
        <p class="kicker">修改地区信息</p>
        <h1>修改地区信息</h1>
        <p class="lede">
          按 3 步完成：选择地区 → 修改内容 → 填写依据并提交审核。
          无需登录，审核通过前不会影响正式数据。
        </p>
      </div>
      <aside class="scope-card" aria-label="当前状态与入口">
        <span class="scope-card__tag">{{ scopeTag }}</span>
        <p>
          匿名提交：只需填写用户名与邮箱。邮箱仅供审核人员私下回复，不进入公开提案、
          公开历史、地址栏或本地存储；提交后进入待复核队列，审核通过前不影响正式数据。
        </p>
        <div class="scope-card__actions">
          <a class="btn btn--small" href="/atlas/">年度地图 →</a>
        </div>
      </aside>
    </header>

    <div v-if="notice" class="notice-banner" role="status">
      <span>{{ notice }}</span>
      <button type="button" class="notice-banner__close" aria-label="关闭提示" @click="notice = ''">×</button>
    </div>

    <div class="editor-workspace" :inert="submitting ? '' : null" :aria-busy="submitting">
      <aside class="selector-panel panel" aria-label="选择地区">
        <div class="panel-head">
          <p class="panel__kicker">01 · 选择地区</p>
          <h2>选择地区</h2>
        </div>

        <div class="field-group">
          <label class="field-label" for="editor-year">年份</label>
          <div class="select-wrap">
            <select
              id="editor-year"
              :value="year"
              class="input-select"
              :disabled="submitting"
              @change="handleYearChange"
            >
              <option v-for="item in years" :key="item" :value="item">{{ item }} 年</option>
            </select>
          </div>
          <p v-if="yearAvailabilityNote" class="field-note" role="status" :data-failed="yearLookup === 'error' ? 'true' : null">{{ yearAvailabilityNote }} <button v-if="yearLookup === 'error'" type="button" class="btn btn--small" @click="retryYears">重试年份列表</button></p>
          <p v-if="yearLookup === 'error'" class="inline-error" role="status">年份列表尚未确认，未向该年份发送目录/要素请求；可重试年份列表后再选择地区。</p>
          <p v-if="catalogMeta" class="field-note" :class="{ 'is-warn': catalog && catalog.inherited }">
            {{ catalogMeta }}
          </p>
          <p v-else-if="catalogLoading" class="field-note">正在读取年度目录…</p>
        </div>

        <div v-if="catalogError" class="inline-error" role="alert">
          <span>{{ catalogError }}</span>
          <button type="button" class="btn btn--small" @click="retryCatalog">重试</button>
        </div>

        <div class="field-group">
          <span class="field-label">层级</span>
          <div class="segmented" role="group" aria-label="行政层级">
            <button
              v-for="item in levelItems"
              :key="item.key"
              type="button"
              class="segmented__btn"
              :class="{ 'is-active': level === item.key }"
              :aria-pressed="level === item.key"
              :disabled="submitting || catalogLoading || yearLookup !== 'ok'"
              @click="handleLevelChange(item.key)"
            >
              <span class="segmented__long">{{ item.label }}</span>
              <span class="segmented__short">{{ item.short }}</span>
            </button>
          </div>
        </div>

        <div class="field-group">
          <label class="field-label" for="editor-province">省份</label>
          <div class="select-wrap">
            <select
              id="editor-province"
              :value="province"
              class="input-select"
              :disabled="submitting || catalogLoading || !provinceOptions.length || yearLookup !== 'ok'"
              @change="handleProvinceChange"
            >
              <option v-if="level === 'province'" value="">全部省份（按列表选择）</option>
              <option v-else-if="!provinceOptions.length" value="">请先加载目录</option>
              <option
                v-for="item in provinceOptions"
                :key="item.code"
                :value="item.code"
              >{{ item.name || item.code }}（{{ item.code }}）{{ item.count !== undefined && item.count !== null ? ` · ${item.count}` : '' }}</option>
            </select>
          </div>
          <p class="field-note">
            {{ level === 'province' ? '选择省份后，在下方选择地区。' : `共 ${provinceOptions.find((item) => item.code === province)?.count ?? '—'} 个地区` }}
          </p>
        </div>

        <div class="field-group">
          <label class="field-label" for="editor-search">查找地区</label>
          <div class="search-wrap">
            <input
              id="editor-search"
              v-model="searchTerm"
              class="input-text"
              type="search"
              placeholder="输入名称或代码"
              autocomplete="off"
              spellcheck="false"
            />
          </div>
          <p class="field-note">
            <template v-if="featuresLoading">正在加载地区列表…</template>
            <template v-else-if="featuresError">列表加载失败</template>
            <template v-else-if="featureListLoaded">
              共 {{ editableFeatureCount }} 个地区<template v-if="searchTerm.trim()">，筛选出 {{ filteredFeatures.length }} 个</template>
            </template>
            <template v-else>请先选择年份与省份。</template>
          </p>
        </div>

        <div v-if="featuresError" class="inline-error" role="alert">
          <span>{{ featuresError }}</span>
          <button type="button" class="btn btn--small" @click="retryFeatures">重试</button>
        </div>

        <div class="feature-list" :class="{ 'is-loading': featuresLoading }">
          <p v-if="featuresLoading" class="feature-list__state">正在加载地区列表…</p>
          <p v-else-if="!featureListLoaded && !featuresError" class="feature-list__state">
            请选择年份与省份。
          </p>
          <p v-else-if="featureListLoaded && !filteredFeatures.length" class="feature-list__state">
            {{ searchTerm.trim() ? '没有匹配的地区。' : '没有地区。' }}
          </p>
          <ul v-else-if="filteredFeatures.length" class="feature-list__items">
            <li v-for="feature in filteredFeatures" :key="featureIdOf(feature)">
              <button
                type="button"
                class="feature-item"
                :class="{ 'is-selected': selectedId === featureIdOf(feature) }"
                :aria-pressed="selectedId === featureIdOf(feature)"
                @click="selectFeature(feature)"
              >
                <span class="feature-item__name">{{ feature.properties.name || '未命名地区' }}</span>
                <span class="feature-item__meta">
                  <span class="feature-item__code">{{ feature.properties.code !== undefined && feature.properties.code !== null ? feature.properties.code : '—' }}</span>
                  <span v-if="feature.properties.kind" class="feature-item__kind">{{ feature.properties.kind }}</span>
                </span>
              </button>
            </li>
          </ul>
        </div>
      </aside>

      <div class="editor-content">
        <section v-if="!selectedFeature" class="empty-panel panel" aria-live="polite">
          <p class="panel__kicker">02 · 修改内容</p>
          <h2>先在左侧选择一个地区</h2>
          <p class="empty-panel__text">选中地区后，可以查看边界，也可以修改名称、代码、备注或边界。</p>
          <p v-if="featuresLoading" class="empty-panel__state">正在加载地区列表…</p>
          <p v-else-if="catalogError || featuresError" class="empty-panel__state is-error">数据加载失败，请按左侧提示重试。</p>
        </section>

        <template v-else>
          <section class="feature-head panel">
            <div class="feature-head__main">
              <div>
                <h2 class="feature-head__name">{{ selectedProperties.name || '未命名地区' }}</h2>
              </div>
              <div class="feature-head__tags">
                <span class="tag tag--level">{{ LEVEL_LABELS[selectedProperties.level] || LEVEL_LABELS[level] || level }}</span>
                <span v-if="selectedProperties.kind" class="tag">{{ selectedProperties.kind }}</span>
                <span class="tag tag--year">{{ selectedProperties.year || year }} 年</span>
              </div>
            </div>
            <dl class="feature-meta">
              <div>
                <dt>代码</dt>
                <dd class="mono">{{ selectedProperties.code !== undefined && selectedProperties.code !== null ? selectedProperties.code : '—' }}</dd>
              </div>
              <div>
                <dt>省份</dt>
                <dd>{{ selectedProperties.provinceName || '—' }}<span v-if="selectedProperties.provinceCode" class="mono feature-meta__code"> {{ selectedProperties.provinceCode }}</span></dd>
              </div>
              <div>
                <dt>技术信息</dt>
                <dd>
                  <details class="feature-id-details">
                    <summary>查看标识与范围</summary>
                    <span class="mono feature-meta__fid" :title="selectedId">标识：{{ selectedId }}</span>
                    <span class="mono feature-meta__fid">范围：{{ formatBbox(selectedBbox) }}</span>
                  </details>
                </dd>
              </div>
            </dl>
            <div class="feature-head__links">
              <a :href="atlasHref">在年度地图查看该区域 →</a>
              <a v-if="boundaryEditHref" :href="boundaryEditHref" data-testid="boundary-editor-link">修改边界（原精度拓扑编辑器）→</a>
            </div>
          </section>

          <section class="form-panel panel" aria-labelledby="form-title">
            <div class="panel-head">
              <p class="panel__kicker">02 · 修改内容</p>
              <h2 id="form-title">修改内容</h2>
            </div>

            <div
              v-if="selectedFeature"
              class="form-alert"
              role="status"
              data-testid="native-baseline-notice"
              :data-coverage="nativePartial ? 'partial' : (nativeContract ? 'full' : 'unknown')"
              :data-root-version="nativeContract ? nativeContract.rootVersion : ''"
            >
              <strong v-if="nativePartial">属性来自{{ nativeContractLabel }}数据（范围：{{ nativeScopeLabel }}）；边界预览为原精度只读。</strong>
              <strong v-else>属性来自原精度数据；边界预览为原精度只读。</strong>
              <span v-if="nativeContract" data-testid="native-contract-meta">{{ nativePartial ? '当前仅提供部分范围的数据，未覆盖全国' : '当前范围数据完整' }}</span>
              <span v-if="nativePartial" data-testid="native-coverage-note">可用范围：{{ nativeScopeLabel }}{{ nativeContract && nativeContract.previewOnly ? '（预览）' : '' }}</span>
              <span v-for="(warning, index) in publicNativeWarnings" :key="`native-warning-${index}`">{{ warning }}</span>
            </div>
            <p v-if="selectedFeature && submissionProtection" class="form-alert form-alert--error" role="alert" data-testid="submission-protection">
              {{ submissionProtection }}
            </p>
            <p
              v-if="selectedFeature && geometryOversized"
              class="form-alert form-alert--error"
              role="status"
              data-testid="geometry-oversized-banner"
            >
              当前要素边界包含 {{ originalStats.positionCount }} 个坐标点，超过在线编辑上限 {{ MAX_EDITABLE_POSITIONS }}；
              已降级为只读属性查看（跳过完整 SVG 路径与逐点统计），不影响名称、代码、备注查看与提交；边界修改请前往原精度拓扑编辑器。
            </p>

            <div v-if="availableDraft" class="draft-banner" role="status">
              <div>
                <strong>发现本地草稿</strong>
                <span>保存于 {{ formatLocalTime(availableDraft.savedAt) }}，仅存当前浏览器。</span>
              </div>
              <div class="draft-banner__actions">
                <button type="button" class="btn btn--small btn--accent" @click="restoreDraft">恢复草稿</button>
                <button type="button" class="btn btn--small" @click="discardDraft">丢弃草稿</button>
              </div>
            </div>

            <div class="field-tabs" role="group" aria-label="选择修订字段">
              <button
                v-for="item in FIELD_ITEMS"
                :key="item.key"
                type="button"
                class="field-tab"
                :class="{ 'is-active': activeField === item.key }"
                :aria-pressed="activeField === item.key"
                @click="setField(item.key)"
              >
                {{ item.label }}
                <span v-if="item.key === 'geometry' && geometryDirty" class="field-tab__dot" aria-label="已修改"></span>
              </button>
            </div>
            <p class="field-note field-note--form" aria-live="polite">{{ activeFieldItem.hint }} 每次提交一项内容。</p>

          <details class="map-disclosure" :open="activeField === 'geometry'">
            <summary>{{ activeField === 'geometry' ? '地图与边界（原精度只读；修改请前往拓扑编辑器）' : '展开原精度边界预览（可选）' }}</summary>
          <section class="map-panel panel map-panel--embedded" aria-labelledby="map-title">
            <div class="panel-head panel-head--row">
              <div>
                <p class="panel__kicker">地图 · 查看原精度边界</p>
                <h2 id="map-title">当前边界（原精度只读）</h2>
              </div>
              <div class="map-panel__mode" aria-live="polite">
                <span class="mode-chip mode-chip--teal">原精度只读</span>
              </div>
            </div>

            <EditorMap
              :feature="mapFeature"
              :geometry="mapGeometry"
              :original-geometry="originalGeometry"
              :fit-geometry="mapFitGeometry"
              :editable="mapEditable"
              :context-features="[]"
              :component-index="componentIndex"
              :ring-index="ringIndex"
              @drag-start="handleGeometryDragStart"
              @update:geometry="handleGeometryUpdate"
              @select-component="handleMapSelectComponent"
            />

            <div v-if="activeField === 'geometry'" class="form-alert" role="status" data-testid="geometry-rework-entry">
              <strong>边界修改入口：</strong>属性来自原精度要素；边界预览为原精度只读，不在此提交边界提案。
              <a v-if="boundaryEditHref" :href="boundaryEditHref" data-testid="boundary-editor-link-field">前往原精度拓扑编辑器（{{ year }} / {{ level }} / {{ selectedId }}）→</a>
            </div>

            <div class="geometry-disclaimer" :class="{ 'is-strong': activeField === 'geometry' }">
              <template v-if="activeField === 'geometry'">
                <strong>只读预览：</strong>{{ geometryEditorHint }}
                <a v-if="boundaryEditHref" :href="boundaryEditHref">修改边界请前往原精度拓扑编辑器 →</a>
              </template>
              <template v-else>
                <strong>修改边界：</strong>边界修改请前往原精度拓扑编辑器。
              </template>
            </div>
          </section>
          </details>


            <div v-if="activeField !== 'geometry'" class="edit-field">
              <div class="old-value">
                <span class="old-value__label">当前值</span>
                <span class="old-value__text" :class="{ 'is-placeholder': !selectedProperties[activeField] }">{{ displayFieldOldValue() }}</span>
              </div>

              <label class="field-label" :for="`editor-new-${activeField}`">
                新的{{ FIELD_LABELS[activeField] || '值' }}
              </label>
              <textarea
                v-if="activeField === 'note'"
                :id="`editor-new-${activeField}`"
                v-model="values.note"
                class="input-textarea"
                rows="4"
                :maxlength="MAX_NOTE"
                placeholder="填写备注（可留空）"
                @input="clearFormFeedback"
              ></textarea>
              <input
                v-else
                :id="`editor-new-${activeField}`"
                v-model="values[activeField]"
                class="input-text"
                type="text"
                :maxlength="activeField === 'name' ? MAX_NAME : MAX_CODE_LENGTH"
                :placeholder="activeField === 'name' ? '输入新名称' : '输入新代码'"
                autocomplete="off"
                spellcheck="false"
                @input="clearFormFeedback"
              />
              <p class="field-note">
                <template v-if="activeField === 'name'">最多 {{ MAX_NAME }} 字，且与原值不同。</template>
                <template v-else-if="activeField === 'code'">字母、数字、下划线、连字符，最多 {{ MAX_CODE_LENGTH }} 位，且与原值不同。</template>
                <template v-else>最多 {{ MAX_NOTE }} 字。</template>
              </p>
            </div>

            <div v-else class="edit-field geometry-field">
              <dl class="geometry-stats">
                <div>
                  <dt>部件</dt>
                  <dd>{{ originalStats.polygonCount }} 个</dd>
                </div>
                <div>
                  <dt>环 / 孔洞</dt>
                  <dd>{{ originalStats.ringCount }} / {{ originalStats.holeCount }}</dd>
                </div>
                <div>
                  <dt>顶点</dt>
                  <dd>{{ originalStats.positionCount }} 个<template v-if="geometryOversized">（超过上限，未逐点统计）</template></dd>
                </div>
                <div>
                  <dt>当前编辑</dt>
                  <dd>
                    <template v-if="geometryOversized">已降级（仅只读属性查看）</template>
                    <template v-else>
                      <template v-if="selectedComponentInfo">部件 {{ selectedComponentInfo.index + 1 }} / {{ selectedRingOptions[ringIndex]?.label || '外环' }}</template>
                      <template v-else>—</template>
                      · {{ editableVertexCount }} 点
                    </template>
                  </dd>
                </div>
              </dl>
              <p v-if="!originalGeometry || !editableGeometry" class="geometry-field__warn">
                缺少几何数据，无法预览边界。
              </p>
              <p
                v-else-if="geometryLimitIssue"
                class="geometry-field__warn"
                role="status"
                :data-testid="geometryOversized ? 'geometry-degraded-notice' : 'geometry-limit-notice'"
              >
                {{ geometryLimitIssue }}<template v-if="!geometryOversized"> 请切换到「备注」。</template>
              </p>
              <details v-else class="geometry-json">
                <summary>查看几何数据（{{ geometryByteLength }} 字节）</summary>
                <pre>{{ geometryPrettyJson }}</pre>
              </details>
            </div>

            <details class="basis-details">
            <summary><span class="panel__kicker">03 · 给出依据并提交审核</span><span class="basis-summary-title">填写依据并提交</span></summary>
            <div class="basis-grid">
              <div class="field-group">
                <label class="field-label" for="editor-source">修改依据 <span class="required">*</span></label>
                <input
                  id="editor-source"
                  v-model="source"
                  class="input-text"
                  type="text"
                  :maxlength="MAX_SOURCE"
                  placeholder="例如：民政部公告链接、年鉴页码或资料说明"
                  autocomplete="off"
                  @input="clearFormFeedback"
                />
                <p class="field-note">必填，最多 {{ MAX_SOURCE }} 字。</p>
              </div>
              <div class="field-group">
                <label class="field-label" for="editor-reason">修改原因 <span class="required">*</span></label>
                <textarea
                  id="editor-reason"
                  v-model="reason"
                  class="input-textarea"
                  rows="3"
                  :maxlength="MAX_REASON"
                  placeholder="简单说明为什么这样改，方便审核人员理解"
                  @input="clearFormFeedback"
                ></textarea>
                <p class="field-note">必填，最多 {{ MAX_REASON }} 字。</p>
              </div>
            </div>

            <GuestContact
              id-prefix="editor-contact"
              v-model:username="guestUsername"
              v-model:email="guestEmail"
              :disabled="submitting"
            />

            <div v-if="formError" class="form-alert form-alert--error" role="alert">
              {{ formError }}
            </div>

            <div v-if="successProposal" class="form-alert form-alert--success" role="status">
              <strong>已提交修改 #{{ successProposal.id }} · {{ featureStatusLabel(successProposal.status) }}</strong>
              <p>
                已进入公开待复核队列，审核通过前不影响正式数据。
              </p>
              <div class="receipt">
                <p class="receipt__title">提交回执</p>
                <p v-if="receiptLoading" class="receipt__state">正在读取提案状态…</p>
                <p v-else-if="receiptError" class="receipt__state receipt__state--error">{{ receiptError }} <button type="button" class="btn btn--small" @click="retryReceipt">重查</button></p>
                <dl v-else-if="receipt" class="receipt__fields">
                  <div><dt>提案编号</dt><dd class="mono">{{ receipt.id }}</dd></div>
                  <div><dt>状态</dt><dd>{{ featureStatusLabel(receipt.status) }}</dd></div>
                  <div v-if="receipt.kind"><dt>类型</dt><dd>{{ featureKindLabel(receipt.kind) }}</dd></div>
                  <div><dt>版本</dt><dd>{{ receiptVersionText(receipt.version) }}</dd></div>
                  <div><dt>提交时间</dt><dd>{{ formatLocalTime(receipt.createdAt) }}</dd></div>
                  <div v-if="receipt.updatedAt && receipt.updatedAt !== receipt.createdAt"><dt>更新时间</dt><dd>{{ formatLocalTime(receipt.updatedAt) }}</dd></div>
                </dl>
                <p v-if="receipt" class="receipt__note">“已批准”仅表示人工通过审核，发布仍由后台单独执行，届时才会修改正式数据。</p>
                <p v-else class="receipt__state">提交已受理，可按提案编号稍后重查状态。</p>
              </div>
            </div>

            <div class="form-actions">
              <button type="button" class="btn btn--small" :disabled="submitting" @click="saveDraft">
                保存草稿
              </button>
              <button
                v-if="draftSavedAt"
                type="button"
                class="btn btn--small btn--ghost"
                :disabled="submitting"
                @click="clearDraftManually"
              >清除草稿</button>
              <span v-if="draftSavedAt" class="draft-saved">
                草稿仅存当前浏览器 · {{ formatLocalTime(draftSavedAt) }}
              </span>
              <span class="form-actions__spacer"></span>
              <button
                type="button"
                class="btn btn--accent btn--submit"
                :disabled="submitting || !selectedFeature || geometrySubmitBlocked || Boolean(submissionProtection)"
                @click="submitProposal"
              >
                {{ submitting ? '正在提交…' : geometrySubmitBlocked ? '边界请用拓扑编辑器' : submissionProtection ? '当前范围/成员禁止提交' : '提交审核' }}
              </button>
            </div>
            <p class="form-footnote">
              提交后由审核人员复核，通过前不会修改正式数据；邮箱仅用于私下回复。
            </p>
            </details>
          </section>

          <ProposalHistory
            :proposals="proposals"
            :loading="historyLoading"
            :error="historyError"
            @refresh="loadHistory()"
          />
        </template>
      </div>
    </div>
  </article>
</template>

<style scoped>
.map-disclosure { margin-bottom: 18px; }
.map-disclosure > summary { cursor: pointer; color: var(--teal-deep); font-size: 13px; font-weight: 700; }
.map-disclosure[open] > summary { margin-bottom: 10px; }
.map-panel--embedded { margin: 0 0 20px; box-shadow: none; }
.geometry-advanced { margin-bottom: 12px; }
.geometry-advanced summary { cursor: pointer; color: var(--teal-deep); font-size: 13px; font-weight: 700; }
.geometry-advanced[open] summary { margin-bottom: 12px; }
.geometry-help summary { cursor: pointer; color: var(--teal-deep); font-size: 12.5px; font-weight: 700; }
.geometry-help[open] summary { margin-bottom: 6px; }
.geometry-help .geometry-toolbar__hint { margin: 0; }
.basis-heading { margin: 24px 0 14px; }
.basis-heading h3 { font-size: 18px; }
.basis-heading > p:last-child { color: var(--ink-soft); font-size: 13px; margin-top: 5px; }
.basis-details { margin-top: 24px; padding-top: 14px; border-top: 1px solid var(--line); }
.basis-details > summary { display: flex; align-items: baseline; gap: 10px; cursor: pointer; list-style: none; }
.basis-details > summary::-webkit-details-marker { display: none; }
.basis-details > summary::after { content: '展开'; margin-left: auto; color: var(--teal-deep); font-size: 12px; font-weight: 600; }
.basis-details[open] > summary::after { content: '收起'; }
.basis-details > summary .panel__kicker { margin: 0; }
.basis-details[open] > summary { margin-bottom: 14px; }
.basis-summary-title { font-family: var(--font-serif); font-size: 18px; font-weight: 600; color: var(--ink); }
.feature-id-details summary { color: var(--teal-deep); font-size: 12px; }
.feature-id-details .feature-meta__fid + .feature-meta__fid { margin-top: 2px; }

.editor-page {
  width: min(1320px, calc(100% - 48px));
  margin: 0 auto;
  padding: 44px 0 24px;
}

.editor-hero {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(280px, 360px);
  gap: 28px;
  align-items: start;
  margin-bottom: 26px;
}

.kicker {
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 0.16em;
  color: var(--teal-deep);
  margin-bottom: 8px;
}

.editor-hero h1 {
  font-size: clamp(30px, 4vw, 42px);
  letter-spacing: 0.02em;
  margin-bottom: 12px;
}

.lede {
  max-width: 720px;
  font-size: 15.5px;
  line-height: 1.8;
  color: var(--ink-soft);
}

.scope-card {
  padding: 16px 18px;
  border: 1px solid rgba(8, 127, 120, 0.22);
  border-radius: var(--radius-card);
  background:
    linear-gradient(180deg, rgba(255, 255, 255, 0.8), rgba(250, 249, 245, 0.65)),
    radial-gradient(300px 120px at 100% 0%, rgba(8, 127, 120, 0.1), transparent 70%);
  box-shadow: var(--shadow-soft);
}

.scope-card__tag {
  display: inline-flex;
  align-items: center;
  padding: 2px 9px;
  margin-bottom: 8px;
  border-radius: var(--radius-pill);
  background: rgba(8, 127, 120, 0.11);
  color: var(--teal-deep);
  font-size: 11.5px;
  font-weight: 700;
  letter-spacing: 0.05em;
}

.scope-card p {
  font-size: 13px;
  line-height: 1.7;
  color: var(--ink-soft);
}

.scope-card__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 12px;
}

.notice-banner {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 14px;
  margin-bottom: 18px;
  padding: 11px 14px;
  border: 1px solid rgba(8, 127, 120, 0.24);
  border-radius: var(--radius-card);
  background: rgba(8, 127, 120, 0.07);
  color: var(--teal-deep);
  font-size: 13.5px;
  line-height: 1.65;
}

.notice-banner__close {
  border: 0;
  background: transparent;
  color: inherit;
  font-size: 20px;
  line-height: 1;
  padding: 0 2px;
  cursor: pointer;
  opacity: 0.7;
}

.notice-banner__close:hover {
  opacity: 1;
}

.editor-workspace {
  display: grid;
  grid-template-columns: 310px minmax(0, 1fr);
  gap: 24px;
  align-items: start;
}

.panel {
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.76);
  box-shadow: 0 1px 2px rgba(20, 47, 64, 0.03), 0 14px 34px rgba(20, 47, 64, 0.05);
}

.panel__kicker {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.12em;
  color: var(--teal-deep);
  margin-bottom: 3px;
}

.panel-head {
  margin-bottom: 16px;
}

.panel-head--row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 14px;
}

.panel-head h2 {
  font-size: 19px;
  line-height: 1.35;
}

.selector-panel {
  position: sticky;
  top: calc(var(--header-h) + 18px);
  padding: 18px 18px 16px;
  max-height: calc(100vh - var(--header-h) - 36px);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.selector-panel .panel-head {
  margin-bottom: 14px;
  flex: none;
}

.field-group {
  display: flex;
  flex-direction: column;
  gap: 5px;
  margin-bottom: 13px;
  min-width: 0;
}

.field-label {
  font-size: 12.5px;
  font-weight: 700;
  color: var(--ink);
  letter-spacing: 0.02em;
}

.required {
  color: #a44732;
}

.field-note {
  font-size: 11.5px;
  line-height: 1.55;
  color: var(--ink-muted);
}

.field-note.is-warn {
  color: #8a5a08;
}

.field-note--form {
  margin: -6px 0 14px;
  font-size: 12.5px;
}

.input-select,
.input-text,
.input-textarea {
  width: 100%;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-control);
  background: #fffefb;
  color: var(--ink);
  font-family: var(--font-sans);
  font-size: 13.5px;
  line-height: 1.5;
  padding: 8px 10px;
  transition: border-color 0.16s ease, box-shadow 0.16s ease;
}

.input-select {
  appearance: none;
  padding-right: 30px;
  cursor: pointer;
}

.input-textarea {
  resize: vertical;
  min-height: 84px;
}

.input-select:hover,
.input-text:hover,
.input-textarea:hover {
  border-color: #b9ae98;
}

.input-select:focus,
.input-text:focus,
.input-textarea:focus {
  border-color: var(--teal);
  box-shadow: 0 0 0 3px rgba(8, 127, 120, 0.12);
}

.input-select:disabled {
  cursor: not-allowed;
  background: #f3f1ea;
  color: var(--ink-muted);
}

.select-wrap {
  position: relative;
}

.select-wrap::after {
  content: '';
  position: absolute;
  right: 11px;
  top: 50%;
  width: 7px;
  height: 7px;
  border-right: 1.5px solid var(--ink-soft);
  border-bottom: 1.5px solid var(--ink-soft);
  transform: translateY(-70%) rotate(45deg);
  pointer-events: none;
}

.segmented {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 4px;
  padding: 3px;
  border: 1px solid var(--line);
  border-radius: var(--radius-control);
  background: #f5f2e9;
}

.segmented__btn {
  border: 0;
  border-radius: var(--radius-control);
  background: transparent;
  color: var(--ink-soft);
  font-family: var(--font-sans);
  font-size: 13px;
  font-weight: 600;
  padding: 6px 4px;
  cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
}

.segmented__btn:hover:not(:disabled) {
  color: var(--ink);
}

.segmented__btn.is-active {
  background: #ffffff;
  color: var(--teal-deep);
  box-shadow: 0 1px 4px rgba(20, 47, 64, 0.12);
}

.segmented__btn:disabled {
  cursor: not-allowed;
  opacity: 0.6;
}

.segmented__short {
  display: none;
}

.inline-error {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 12px;
  padding: 9px 11px;
  border: 1px solid rgba(178, 74, 60, 0.3);
  border-radius: var(--radius-card);
  background: #fdf4f1;
  color: #8a3327;
  font-size: 12.5px;
  line-height: 1.55;
}

.feature-list {
  flex: 1;
  min-height: 140px;
  overflow-y: auto;
  border-top: 1px solid var(--line);
  margin-top: 2px;
  padding-top: 10px;
  scrollbar-width: thin;
}

.feature-list.is-loading {
  opacity: 0.75;
}

.feature-list__state {
  margin: 10px 2px;
  font-size: 12.5px;
  line-height: 1.65;
  color: var(--ink-muted);
}

.feature-list__items {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.feature-item {
  width: 100%;
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 10px;
  border: 1px solid transparent;
  border-radius: var(--radius-control);
  background: transparent;
  color: var(--ink);
  font-family: var(--font-sans);
  text-align: left;
  cursor: pointer;
  transition: background-color 0.14s ease, border-color 0.14s ease;
}

.feature-item:hover {
  background: rgba(20, 47, 64, 0.045);
}

.feature-item.is-selected {
  background: rgba(8, 127, 120, 0.09);
  border-color: rgba(8, 127, 120, 0.28);
  box-shadow: inset 3px 0 0 var(--teal);
}

.feature-item__name {
  font-size: 13.5px;
  font-weight: 600;
  line-height: 1.45;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.feature-item.is-selected .feature-item__name {
  color: var(--teal-deep);
}

.feature-item__meta {
  display: inline-flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 1px;
  flex: none;
  max-width: 45%;
}

.feature-item__code {
  font-family: var(--font-mono);
  font-size: 10.5px;
  color: var(--ink-muted);
  white-space: nowrap;
}

.feature-item__kind {
  font-size: 10px;
  color: var(--ink-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 100%;
}

.editor-content {
  display: flex;
  flex-direction: column;
  gap: 18px;
  min-width: 0;
}

.empty-panel {
  padding: 40px 32px;
  text-align: center;
}

.empty-panel h2 {
  font-size: 22px;
  margin-bottom: 10px;
}

.empty-panel__text {
  max-width: 540px;
  margin: 0 auto;
  font-size: 14px;
  line-height: 1.8;
  color: var(--ink-soft);
}

.empty-panel__state {
  margin-top: 14px;
  font-size: 13px;
  color: var(--ink-muted);
}

.empty-panel__state.is-error {
  color: #8a3327;
}

.receipt {
  display: grid;
  gap: 6px;
  margin-top: 10px;
  padding: 10px 12px;
  border: 1px solid var(--color-border, #e3ded2);
  border-radius: var(--radius-card, 12px);
  background: var(--color-surface, #faf9f5);
}

.receipt__title {
  margin: 0;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.12em;
  color: var(--color-accent-strong, #05635e);
}

.receipt__state {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--color-text-muted, #566b74);
}

.receipt__state--error {
  color: var(--color-danger-text, #9b3b2e);
}

.receipt__note {
  margin: 4px 0 0;
  font-size: 11.5px;
  line-height: 1.55;
  color: var(--color-text-muted, #566b74);
}

.receipt__fields {
  display: grid;
  gap: 4px;
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
}

.receipt__fields > div {
  display: grid;
  grid-template-columns: 76px minmax(0, 1fr);
  gap: 8px;
  min-width: 0;
}

.receipt__fields dt {
  color: var(--color-text-muted, #566b74);
  font-weight: 600;
}

.receipt__fields dd {
  margin: 0;
  overflow-wrap: anywhere;
  color: var(--color-text, #142f40);
}

.feature-head {
  padding: 18px 20px;
}

.feature-head__main {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 14px;
  margin-bottom: 12px;
}

.feature-head__name {
  font-size: 23px;
  line-height: 1.3;
}

.feature-head__tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  justify-content: flex-end;
}

.tag {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: var(--radius-pill);
  background: rgba(20, 47, 64, 0.07);
  color: var(--ink-soft);
  font-size: 11.5px;
  font-weight: 600;
  line-height: 1.65;
  white-space: nowrap;
}

.tag--level {
  background: rgba(8, 127, 120, 0.11);
  color: var(--teal-deep);
}

.tag--year {
  font-family: var(--font-mono);
}

.feature-meta {
  display: grid;
  grid-template-columns: 0.9fr 1.1fr 1.4fr;
  gap: 10px 18px;
  margin: 0;
  padding-top: 12px;
  border-top: 1px solid var(--line);
}

.feature-meta div {
  min-width: 0;
}

.feature-meta dt {
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: 0.08em;
  color: var(--ink-muted);
  margin-bottom: 2px;
}

.feature-meta dd {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--ink);
  overflow-wrap: anywhere;
}

.feature-meta__code {
  color: var(--ink-muted);
}

.feature-id-details summary { cursor: pointer; color: var(--teal-deep); }

.feature-meta__fid {
  display: block;
  overflow-wrap: anywhere;
  font-size: 11px;
  white-space: normal;
}

.mono {
  font-family: var(--font-mono);
}

.feature-head__links {
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
  margin-top: 12px;
  font-size: 12.5px;
}

.feature-head__links a {
  font-weight: 600;
}

.map-panel,
.form-panel {
  padding: 18px 20px 20px;
}

.map-panel__mode {
  flex: none;
}

.mode-chip {
  display: inline-flex;
  align-items: center;
  padding: 3px 9px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--line-strong);
  background: #fbfaf6;
  color: var(--ink-soft);
  font-size: 11.5px;
  font-weight: 600;
  white-space: nowrap;
}

.mode-chip--teal {
  border-color: rgba(8, 127, 120, 0.3);
  background: rgba(8, 127, 120, 0.09);
  color: var(--teal-deep);
}

.mode-chip--warn {
  border-color: rgba(191, 132, 32, 0.35);
  background: rgba(191, 132, 32, 0.1);
  color: #7a5209;
}

.geometry-toolbar {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-top: 12px;
  padding-top: 12px;
  border-top: 1px solid var(--line);
}

.component-selectors {
  display: grid;
  grid-template-columns: minmax(0, 1.5fr) minmax(0, 1fr);
  gap: 10px 14px;
  padding: 10px 12px;
  border-radius: var(--radius-card);
  background: rgba(8, 127, 120, 0.045);
  border: 1px solid rgba(8, 127, 120, 0.12);
}

.component-selectors__item {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.geometry-limit-alert {
  margin-top: 12px;
  margin-bottom: 0;
}

.geometry-toolbar__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.geometry-toolbar__hint {
  font-size: 12px;
  line-height: 1.6;
  color: var(--ink-muted);
}

.geometry-disclaimer {
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: var(--radius-card);
  background: rgba(20, 47, 64, 0.035);
  border: 1px solid rgba(20, 47, 64, 0.07);
  color: var(--ink-soft);
  font-size: 12.5px;
  line-height: 1.7;
}

.geometry-disclaimer.is-strong {
  background: rgba(191, 132, 32, 0.07);
  border-color: rgba(191, 132, 32, 0.22);
  color: #6e4d0b;
}

.draft-banner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 16px;
  margin-bottom: 14px;
  padding: 10px 12px;
  border: 1px solid rgba(8, 127, 120, 0.26);
  border-radius: var(--radius-card);
  background: rgba(8, 127, 120, 0.065);
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--teal-deep);
}

.draft-banner strong {
  margin-right: 8px;
}

.draft-banner__actions {
  display: flex;
  gap: 8px;
}

.field-tabs {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 4px;
  padding: 3px;
  border: 1px solid var(--line);
  border-radius: var(--radius-control);
  background: #f5f2e9;
}

.field-tab {
  position: relative;
  border: 0;
  border-radius: var(--radius-control);
  background: transparent;
  color: var(--ink-soft);
  font-family: var(--font-sans);
  font-size: 13.5px;
  font-weight: 600;
  padding: 8px 6px;
  cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
}

.field-tab:hover {
  color: var(--ink);
}

.field-tab.is-active {
  background: #ffffff;
  color: var(--teal-deep);
  box-shadow: 0 1px 4px rgba(20, 47, 64, 0.13);
}

.field-tab__dot {
  position: absolute;
  top: 7px;
  right: 8px;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--teal);
}

.edit-field {
  margin-bottom: 16px;
}

.old-value {
  display: flex;
  flex-direction: column;
  gap: 3px;
  margin-bottom: 12px;
  padding: 9px 11px;
  border-radius: var(--radius-card);
  background: rgba(20, 47, 64, 0.035);
  border: 1px solid rgba(20, 47, 64, 0.06);
}

.old-value__label {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.06em;
  color: var(--ink-muted);
}

.old-value__text {
  font-size: 14px;
  line-height: 1.65;
  color: var(--ink);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-weight: 500;
}

.old-value__text.is-placeholder {
  color: var(--ink-muted);
  font-weight: 400;
  font-style: normal;
}

.geometry-stats {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px 14px;
  margin: 0 0 12px;
}

.geometry-stats div {
  min-width: 0;
  padding: 8px 10px;
  border-radius: var(--radius-card);
  background: rgba(8, 127, 120, 0.055);
  border: 1px solid rgba(8, 127, 120, 0.1);
}

.geometry-stats dt {
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: 0.06em;
  color: var(--ink-muted);
  margin-bottom: 2px;
}

.geometry-stats dd {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.5;
  color: var(--ink);
  overflow-wrap: anywhere;
}

.geometry-field__warn {
  margin-bottom: 10px;
  padding: 9px 11px;
  border-radius: var(--radius-card);
  background: #fdf4f1;
  border: 1px solid rgba(178, 74, 60, 0.26);
  color: #8a3327;
  font-size: 12.5px;
}

.geometry-json {
  margin-bottom: 4px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: #fbfaf6;
  font-size: 12px;
}

.geometry-json summary {
  padding: 7px 10px;
  cursor: pointer;
  color: var(--ink-soft);
  font-weight: 600;
  user-select: none;
}

.geometry-json pre {
  margin: 0;
  padding: 0 10px 10px;
  max-height: 200px;
  overflow: auto;
  font-family: var(--font-mono);
  font-size: 11px;
  line-height: 1.55;
  color: var(--ink-soft);
  white-space: pre;
}

.basis-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px 18px;
  padding-top: 14px;
  border-top: 1px solid var(--line);
}

.basis-grid .field-group {
  margin-bottom: 0;
}

.form-alert {
  margin-top: 14px;
  padding: 10px 12px;
  border-radius: var(--radius-card);
  font-size: 13px;
  line-height: 1.7;
}

.form-alert--error {
  background: #fdf4f1;
  border: 1px solid rgba(178, 74, 60, 0.32);
  color: #8a3327;
}

.form-alert--success {
  background: rgba(8, 127, 120, 0.075);
  border: 1px solid rgba(8, 127, 120, 0.28);
  color: var(--teal-deep);
}

.form-alert--success p {
  margin-top: 4px;
  color: var(--ink-soft);
  font-size: 12.5px;
}

.form-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 9px;
  margin-top: 16px;
}

.form-actions__spacer {
  flex: 1;
}

.draft-saved {
  font-size: 11.5px;
  color: var(--ink-muted);
}

.form-footnote {
  margin-top: 10px;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--ink-muted);
}

.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 8px 14px;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-control);
  background: #fffefb;
  color: var(--ink);
  font-family: var(--font-sans);
  font-size: 13px;
  font-weight: 600;
  line-height: 1.4;
  cursor: pointer;
  text-decoration: none;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
}

.btn:hover:not(:disabled) {
  border-color: #b6ab93;
  background: #ffffff;
  color: var(--ink);
}

.btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.btn--small {
  padding: 5px 10px;
  font-size: 12px;
  border-radius: var(--radius-control);
}

.btn--ghost {
  background: transparent;
}

.btn--accent {
  border-color: var(--teal);
  background: var(--teal);
  color: #ffffff;
}

.btn--accent:hover:not(:disabled) {
  border-color: var(--teal-deep);
  background: var(--teal-deep);
  color: #ffffff;
}

.btn--submit {
  padding: 8px 18px;
  font-size: 13.5px;
  box-shadow: 0 4px 14px rgba(8, 127, 120, 0.22);
}

@media (max-width: 1120px) {
  .editor-workspace {
    grid-template-columns: 280px minmax(0, 1fr);
    gap: 18px;
  }

  .feature-meta {
    grid-template-columns: 1fr 1fr;
  }

  .geometry-stats {
    grid-template-columns: 1fr 1fr;
  }
}

@media (max-width: 900px) {
  .editor-page {
    width: min(100% - 32px, 760px);
    padding-top: 30px;
  }

  .editor-hero {
    grid-template-columns: 1fr;
    gap: 16px;
  }

  .editor-workspace {
    grid-template-columns: 1fr;
  }

  .selector-panel {
    position: static;
    max-height: none;
    overflow: visible;
  }

  .feature-list {
    max-height: 320px;
  }
}

@media (max-width: 640px) {
  .editor-page {
    width: calc(100% - 24px);
    padding-top: 22px;
  }

  .feature-head,
  .map-panel,
  .form-panel,
  .selector-panel {
    padding: 14px;
  }

  .feature-head__main {
    flex-direction: column;
    gap: 8px;
  }

  .feature-head__tags {
    justify-content: flex-start;
  }

  .feature-meta {
    grid-template-columns: 1fr;
    gap: 8px;
  }

  .panel-head--row {
    flex-direction: column;
    gap: 8px;
  }

  .segmented__long {
    display: none;
  }

  .segmented__short {
    display: inline;
  }

  .field-tabs {
    grid-template-columns: repeat(2, 1fr);
  }

  .basis-grid {
    grid-template-columns: 1fr;
  }

  .geometry-stats {
    grid-template-columns: 1fr;
  }

  .component-selectors {
    grid-template-columns: 1fr;
  }

  .form-actions__spacer {
    display: none;
  }

  .btn--submit {
    width: 100%;
  }
}
</style>
