<script setup>
import { computed, defineAsyncComponent, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import RegionExport from '../components/RegionExportLazy.vue'
import AtlasEventLinks from '../components/AtlasEventLinks.vue'
import MapCanvas from '../atlas/MapCanvas.vue'
// Changes.vue 仅在面板首次打开时动态加载；保留既有 changesMounted/changesOpen 行为，
// 且不把变更面板代码放入 Atlas 首屏包（无 defineAsyncComponent 的测试 vm 环境回退占位名）。
const Changes = typeof defineAsyncComponent === 'function'
  ? defineAsyncComponent(() => import('./Changes.vue'))
  : 'Changes'
// 单位分类摘要组件按需加载：汇总数据随组件 chunk 加载，不进入 Atlas 首屏包。
const UnitCountSummary = typeof defineAsyncComponent === 'function'
  ? defineAsyncComponent(() => import('../components/UnitCountSummary.vue'))
  : { name: 'UnitCountSummary' }
import {
  FALLBACK_YEARS,
  fetchCatalog,
  fetchNativeFeatures,
  fetchNativeLevelCounts,
  fetchOverview,
  fetchOverviewIndex,
  fetchReviews,
  fetchYears,
  isAbortError,
  nativeAllowsCompleteScopeAll,
  nativeAvailableYears,
  prepareNativeFeatures,
  prepareNativeMetaAndCounts,
  qualityNotices
} from '../atlas/api.js'
import { buildScene, project } from '../atlas/geo.js'
import { isDisplayOnlyPrefecture } from '../atlas/displayCarriers.js'
import {
  PUBLIC_FEATURE_FIELDS,
  PUBLIC_FEATURE_LABELS,
  formatPublicValue,
  pickPublicProperties
} from '../atlas/publicProperties.js'
import {
  geometryGate,
  isGeometryProposal,
  looksLikeGeometry,
  proposalFeatureId
} from '../atlas/revisions.js'
import {
  drillLevelLabel,
  drillReturnTarget,
  nextDrillLevel,
  normalizeDrillLevel,
  resolveDrillFeatures
} from '../atlas/drilldown.js'
import { createParentRelationLoader } from '../atlas/parentRelations.js'

const LEVELS = [
  { key: 'province', label: '省级', short: '省' },
  { key: 'prefecture', label: '地级', short: '地' },
  { key: 'county', label: '县级', short: '县' }
]
const LEVEL_LABEL = { province: '省级', prefecture: '地级', county: '县级' }

// 仅填色的地级辅助载体：复用共享注册表按原始 (year, level, featureId) 精确识别。
// 仅用于排除搜索/选择/详情/编辑/双击与顶部可选计数；features、地图绘制、导出与统计不变。
function isDisplayOnlyCarrierFeature(feature) {
  if (!feature || typeof feature !== 'object') return false
  return isDisplayOnlyPrefecture(feature)
}

function isSelectableFeature(feature) {
  return Boolean(feature) && !isDisplayOnlyCarrierFeature(feature)
}

const LOAD_FAILED_TITLE = '地图暂时未能加载，请重试'
const LOAD_FAILED_TEXT = '底图与十段线仍可查看。'
const LOAD_FAILED_HINT = '请重试，底图与十段线仍可查看'
const CATALOG_LOAD_FAILED_TEXT = '地图目录暂时未能加载，请重试，底图与十段线仍可查看'
const PARTIAL_COVERAGE_NOTE = '当前仅提供部分范围的数据，未覆盖全国'
const CONTRACT_INVALID_NOTE = '当前数据信息不完整，暂时无法加载'
const CONTRACT_CONFLICT_NOTE = '当前数据信息不一致，暂时无法加载'

function publicFailureText(error, fallback = '数据加载失败，请稍后重试。') {
  const raw = String(error?.message || '').trim()
  if (!raw) return fallback
  const internal = /\/api\/|rootVersion|scope|coverage|fullCoverage|partial|featureId|HTTP\s*\d|stack|TypeError|ReferenceError|SyntaxError|JSON/i.test(raw)
  if (!internal && /无法连接数据服务|请求超时|暂不可用|暂时未能加载/.test(raw)) return raw
  return fallback
}

function publicWarnings(list) {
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
// 区划变更旧入口（/changes/ 分享链接格式）的 view 参数取值归一
const CHANGES_VIEW_KEYS = { history: 'history', diff: 'diff', diffs: 'diff', reviews: 'reviews' }
// 变更工作台专用参数：收起面板时从地址清除
const CHANGES_URL_KEYS = ['view', 'tab', 'id', 'q', 'region', 'type', 'mapYear']
// 标准省级名称兜底：所选省在某年目录中缺失时（如 1949 无海南）仍显示中文省名而非裸代码
const STANDARD_PROVINCE_NAMES = Object.freeze({
  110000: '北京市',
  120000: '天津市',
  130000: '河北省',
  140000: '山西省',
  150000: '内蒙古自治区',
  210000: '辽宁省',
  220000: '吉林省',
  230000: '黑龙江省',
  310000: '上海市',
  320000: '江苏省',
  330000: '浙江省',
  340000: '安徽省',
  350000: '福建省',
  360000: '江西省',
  370000: '山东省',
  410000: '河南省',
  420000: '湖北省',
  430000: '湖南省',
  440000: '广东省',
  450000: '广西壮族自治区',
  460000: '海南省',
  500000: '重庆市',
  510000: '四川省',
  520000: '贵州省',
  530000: '云南省',
  540000: '西藏自治区',
  610000: '陕西省',
  620000: '甘肃省',
  630000: '青海省',
  640000: '宁夏回族自治区',
  650000: '新疆维吾尔自治区',
  710000: '台湾省',
  810000: '香港特别行政区',
  820000: '澳门特别行政区'
})

function normLevel(value) {
  return LEVELS.some((item) => item.key === value) ? value : 'province'
}

function normProvince(value) {
  const text = String(value ?? '').trim()
  if (text === 'all') return 'all'
  return /^\d{6}$/.test(text) ? text : ''
}

// App 已将 /changes 与 /atlas 同指向本工作台：/changes 路径即变更面板展开态
function isChangesPath() {
  if (typeof window === 'undefined') return false
  return window.location.pathname.replace(/\/index\.html$/i, '').replace(/\/+$/, '').toLowerCase() === '/changes'
}

function readQuery() {
  const query = new URLSearchParams(window.location.search)
  const rawYear = Number(query.get('year'))
  const yearValue = Number.isInteger(rawYear) && rawYear >= 1949 && rawYear <= 2026 ? rawYear : null
  const rawMapYear = Number(query.get('mapYear'))
  const mapYearValue = Number.isInteger(rawMapYear) && rawMapYear >= 1949 && rawMapYear <= 2026 ? rawMapYear : null
  const rawProvince = query.get('province') || ''
  const feature = (query.get('featureId') || '').trim().slice(0, 160)
  const rawView = (query.get('view') || '').trim().toLowerCase()
  const rawDrillLevel = (query.get('drillLevel') || '').trim().toLowerCase()
  const drillLevel = normalizeDrillLevel(rawDrillLevel)
  const drillFeatureId = (query.get('drillId') || '').trim().slice(0, 160)
  const rawDrillCode = (query.get('drillCode') || '').trim()
  const drillCode = /^\d{6}$/.test(rawDrillCode) ? rawDrillCode : ''
  const rawDrillTrail = (query.get('drillTrail') || '').trim()
  return {
    year: yearValue,
    mapYear: mapYearValue,
    level: normLevel(query.get('level') || 'province'),
    province: normProvince(rawProvince),
    featureId: feature,
    changesView: CHANGES_VIEW_KEYS[rawView] || '',
    changesId: (query.get('id') || '').trim().slice(0, 120),
    drillLevel,
    drillFeatureId,
    drillCode,
    drillTrail: rawDrillTrail
  }
}

function parseDrillTrail(raw) {
  if (!raw) return []
  try {
    const parsed = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    return parsed.map((entry) => {
      if (!entry || typeof entry !== 'object') return null
      const level = normalizeDrillLevel(entry.level)
      const featureId = String(entry.featureId || '').trim().slice(0, 160)
      const code = String(entry.code || '').trim()
      const provinceCode = String(entry.provinceCode || '').trim()
      if (!level || !/^\d{6}$/.test(provinceCode)) return null
      if (level === 'prefecture' && !featureId) return null
      return { level, featureId, code, provinceCode, name: String(entry.name || '').slice(0, 120), year: null }
    }).filter(Boolean)
  } catch {
    return []
  }
}

function buildDrillParentFromQuery(query) {
  const parentLevel = normalizeDrillLevel(query && query.drillLevel)
  if (!parentLevel) return null
  if (String(query.level || '') !== nextDrillLevel(parentLevel)) return null
  const provinceParam = String(query.province || '').trim()
  if (!/^\d{6}$/.test(provinceParam)) return null
  const featureId = String(query.drillFeatureId || '').trim().slice(0, 160)
  // 省级返回路径只需要真实省码；地级下钻仍必须有同年真实 featureId。
  if (!featureId && !(parentLevel === 'province' && /^\d{6}$/.test(String(query.drillCode || provinceParam)))) return null
  const code = query.drillCode || (parentLevel === 'province' ? provinceParam : '')
  return {
    level: parentLevel,
    featureId,
    code,
    provinceCode: provinceParam,
    name: '',
    year: null
  }
}

const initialQuery = readQuery()
const initialProvince = initialQuery.province || (initialQuery.level === 'province' ? '' : 'all')
function initialDrillStack() {
  const trail = parseDrillTrail(initialQuery.drillTrail)
  if (trail.length) return trail
  const parent = buildDrillParentFromQuery({
    drillLevel: initialQuery.drillLevel,
    drillFeatureId: initialQuery.drillFeatureId,
    drillCode: initialQuery.drillCode,
    level: initialQuery.level,
    province: initialQuery.province
  })
  return parent ? [parent] : []
}
function initialDrillParent() {
  const stack = initialDrillStack()
  return stack[stack.length - 1] || null
}

const mapRef = ref(null)
const searchInput = ref(null)
const searchWrap = ref(null)
const notesDialog = ref(null)
const notesClose = ref(null)
let notesReturnFocus = null
const detailPanel = ref(null)
let detailReturnFocus = null

const years = ref([])
const yearsWarning = ref('')
const booted = ref(false)
const year = ref(null)
const scrubYear = ref(null)
const level = ref(initialQuery.level)
const province = ref(initialProvince)
const lastProvince = ref(initialProvince)
const featureId = ref(initialQuery.featureId)
const hoverId = ref('')
// 双击下钻父属：{ level:'province'|'prefecture', featureId, code, provinceCode, name, year }
// drillStack 保存返回路径祖先，drillParent 始终为栈顶；县级返回地级后仍保留省级返回入口。
const drillStack = ref(initialDrillStack())
const drillParent = ref(drillStack.value[drillStack.value.length - 1] || null)
const drillParentFeature = ref(null)
const drillParentError = ref('')
const drillParentLoading = ref(false)
let drillParentSeq = 0
let drillParentCtrl = null
// 同年轻量公开父属关系（compact.v1；仅下钻时按年+省懒加载，按 rootVersion 隔离）
const parentRelationLoader = createParentRelationLoader()
const drillRelation = ref(null)
const drillRelationScope = ref('')
const drillRelationProvince = ref('')
const drillRelationLoading = ref(false)
let drillRelationSeq = 0
let drillRelationCtrl = null

// 区划变更面板：默认收起；/changes 路径或 ?view=…|?id= 旧入口默认打开
const changesOpen = ref(Boolean(initialQuery.changesView || initialQuery.changesId || isChangesPath()))
const changesMounted = ref(changesOpen.value)
const changesView = ref(initialQuery.changesView || 'history')

let hasBooted = false
// 真实 boot meta rootVersion：同批 native 请求必须显式钉住该根，避免依赖可变全局绑定。
let bootNativeRootVersion = ''
let pendingFeatureId = initialQuery.featureId || ''
let pendingFocus = Boolean(initialQuery.featureId)

const catalog = ref(null)
const catalogLoading = ref(false)
const catalogError = ref('')
// 原始精度索引记录数（含 000000 载体；仅名录单列），独立于旧 /api/catalog 计数
const nativeLevelCounts = ref(null)
const nativeCountsLoading = ref(false)
const nativeCountsError = ref('')
let nativeCountsSeq = 0
// 跨年份保留已加载目录中出现的省名，配合标准省名兜底
const knownProvinceNames = ref({ ...STANDARD_PROVINCE_NAMES })

const features = ref([])
const featuresKey = ref('')
const featuresLoading = ref(false)
const featuresError = ref('')

// 原始精度状态：loading=清帧加载中；native=原始坐标；mixed=部分原始坐标；unavailable=不可用/未就绪
const precision = ref('loading')
const precisionMessage = ref('')
const precisionPartialKind = ref('')
// 概览底图升级原生精度失败后保持“可重试”的显式失败态：
// 概览帧仍可查看，但精度说明不再长期停在“正在加载原始精度…”。
const overviewUpgradeFailed = ref(false)
// 概览（/overview/{year}/{level}.json，precision:'overview'）：
// 全国低缩放/无省聚焦时先出概览底图，放大或选省后由 fetchNativeFeatures 替换。
// overview 只用于展示，不作导出/下载/审查提交依据，也不与 native 混淆。
const overviewMeta = ref(null)
// 概览元数据只描述“当前概览底图”；进入任何 native/partial native 帧时必须清空，
// 避免把概览元数据带进导出/审查或误触发概览专用逻辑。
function clearOverviewMeta() {
  overviewMeta.value = null
}
const nativeFeatureIds = ref(new Set())
const nativeNote = ref('')
// 7777 native 覆盖合同：rootVersion/fullCoverage/partial/coverage 决定完整/局部/不可用
const nativeContract = ref(null)
const nativeContractRequested = ref('')
const nativeContractStateName = ref('')
const nativeContractNote = ref('')
const reviewedOverlay = ref(null)
const catalogueOnlyIds = ref(new Set())
const showCatalogueReference = ref(false)
const supplementLoading = ref(false)
const nativeLoading = computed(() => supplementLoading.value)
const viewport = { bbox: null, zoom: 1 }
const NATIVE_ZOOM_THRESHOLD = 1.25
// 缩放/视野切换序号：异步返回的原生结果只允许作用于发起时的视野
let viewportSeq = 0

const searchQuery = ref('')
const searchOpen = ref(false)
const searchActive = ref(0)
const searchRemoteResults = ref([])
const searchRemoteQuery = ref('')
const searchRemoteYear = ref(null)
const searchRemoteLoading = ref(false)
const searchRemoteError = ref('')
const searchRemoteErrorQuery = ref('')
const searchRemoteErrorYear = ref(null)
const searchRemoteRetry = ref(0)
let searchRemoteSeq = 0
let searchRemoteCtrl = null
let searchRemoteTimer = null

const showNotes = ref(false)
const showRevisions = ref(false)
const reviews = ref([])
const reviewsLoading = ref(false)
const reviewsError = ref('')
const shareMessage = ref('')
const playing = ref(false)
const playSpeed = ref(2)

let catalogSeq = 0
let featureSeq = 0
let reviewSeq = 0
let unmounted = false
let catalogCtrl = null
let featureCtrl = null
let supplementSeq = 0
let supplementCtrl = null
let supplementActiveKey = ''
let supplementDoneKeys = new Set()
let reviewCtrl = null
let yearsCtrl = null
let reviewDeferTimer = null
let reviewDeferToken = 0
let pendingAuxLoads = null
let preloadedNativeCounts = null
let firstGeometryNotified = false
let inflightKey = ''
let playTimer = null
let playTimerResolve = null
let playFrameStarted = 0
let playGeneration = 0
let prefetchCtrl = null
let prefetchTimer = null
const PREFETCH_TIMEOUT = 5000
// 全国地级/县级原始精度按可见省/选区批量请求：并发与缓存上限（不重造 API）
const NATIVE_BATCH_CONCURRENCY = 2
const NATIVE_BATCH_MAX_PROVINCES = 4
const NATIVE_PROVINCE_CACHE_MAX = 8
const nativeProvinceCache = new Map()
// 根切换（增量几何补丁激活）会改变 rootVersion：批量 native 省缓存键带 rootVersion，
// 切根时清空旧根条目，避免同一年同层同省复用旧几何。
function syncNativeProvinceCacheRoot(root) {
  const next = typeof root === 'string' ? root.trim() : ''
  if (!next) return ''
  for (const key of [...nativeProvinceCache.keys()]) {
    if (!key.startsWith(`${next}|`)) nativeProvinceCache.delete(key)
  }
  return next
}
// 稳定请求目标键：scopeKey + 可见省集合；区分在途/已提交，防止迟到响应与旧帧残留
let nationalDenseTargetKey = ''
let featuresTargetKey = ''
let inflightTargetKey = ''
let locateSeq = 0
let currentCatalogLoad = Promise.resolve()
let scrubTimer = null
let shareTimer = null
// 仅随层级/省份范围变化触发一次适配；年份切换沿用同一视野，避免播放时每年重算 fit 跳动
const viewFitKey = ref('')
let lastFitScope = ''
let fitToken = 0
let fitResetTimer = null

const levelLabel = computed(() => LEVEL_LABEL[level.value] || '省级')
// 保留旧目录时仅在新目录确实对应当前年份时展示继承/说明信息
const catalogMatchesYear = computed(() => Boolean(catalog.value && Number(catalog.value.year) === Number(year.value)))
const catalogInherited = computed(() => catalogMatchesYear.value && Boolean(catalog.value?.inherited))
const catalogSourceYear = computed(() => (catalogMatchesYear.value ? catalog.value?.sourceYear : null))
const selectedId = computed(() => featureId.value)
const expectedDrillCountyScope = computed(() => (
  drillParent.value && drillParent.value.level === 'prefecture'
    ? `${year.value}|county|${province.value}`
    : ''
))
const drillResolution = computed(() => resolveDrillFeatures(features.value, {
  level: level.value,
  year: year.value,
  drillParent: drillParent.value,
  parentFeature: drillParentFeature.value,
  relationDoc: drillParent.value && drillParent.value.level === 'prefecture' ? drillRelation.value : null,
  provinceCode: province.value,
  relationProvinceCode: drillRelationProvince.value,
  complete: !featuresLoading.value,
  loading: featuresLoading.value,
  loadedScopeValid: drillParent.value && drillParent.value.level === 'prefecture'
    ? (featuresKey.value === expectedDrillCountyScope.value && !featuresLoading.value)
    : true
}))
const visibleFeatures = computed(() => drillResolution.value.features)
// 顶部“个单元”只统计可选真实成员；地图仍用全部 visibleFeatures 绘制，不改范围完整性。
const selectableFeatures = computed(() => visibleFeatures.value.filter((feature) => isSelectableFeature(feature)))
const drillNotice = computed(() => drillResolution.value.notice || drillParentError.value || '')
const drillActive = computed(() => Boolean(drillParent.value))
const drillParentName = computed(() => {
  const parent = drillParent.value
  if (!parent) return ''
  if (parent.name) return parent.name
  if (parent.level === 'province') return provinceDisplayName(parent.code || parent.provinceCode)
  return String(drillParentFeature.value?.name || parent.code || '')
})
const drillBackTarget = computed(() => drillReturnTarget(drillParent.value, {
  provinceName: provinceDisplayName(province.value)
}))
const selected = computed(() => {
  if (!featureId.value) return null
  const match = visibleFeatures.value.find((item) => item.featureId === featureId.value) || null
  return isSelectableFeature(match) ? match : null
})
// 省级单省应保留所选六位省码；只有明确为全国（all/空）时才按 all 处理
const activeProvince = computed(() => {
  if (level.value === 'province') {
    return /^\d{6}$/.test(String(province.value || '')) ? String(province.value) : 'all'
  }
  return province.value
})
// 展示参考与正式县要素完全隔离；引用仅在同年同范围有效。
const coverageParents = ref(null)
const coveragePrefectures = ref(null)
const researchCoverage = ref(null)
const referenceSelection = ref(null)
const researchQuery = ref('')
const researchError = ref('')
let coverageSeq = 0
let coverageCtrl = null
const localResearch = typeof window !== 'undefined' && window.location?.protocol === 'http:'
  && window.location?.hostname === '127.0.0.1' && window.location?.port === '8927'
const coverageScope = computed(() => `${year.value}|${level.value}|${activeProvince.value}|${drillParent.value ? 'drill' : 'plain'}`)
watch(coverageScope, async (scope) => {
  const seq = ++coverageSeq
  coverageCtrl?.abort()
  coverageCtrl = new AbortController()
  coverageParents.value = null
  coveragePrefectures.value = null
  researchCoverage.value = null
  referenceSelection.value = null
  researchQuery.value = ''
  researchError.value = ''
  const y = Number(year.value), pv = activeProvince.value
  if (level.value !== 'county' || drillParent.value || (!Number.isInteger(y) || y < 1949 || y > 2026)) return
  const signal = coverageCtrl.signal
  const live = () => seq === coverageSeq && scope === coverageScope.value && !signal.aborted
  const parentsPromise = fetchOverview(y, 'province', signal).then((result) => {
    if (!live() || !result || result.year !== y || result.level !== 'province' || result.precision !== 'overview') return
    const valid = result.features.filter(f => Number(f.year) === y && f.level === 'province'
      && /^\d{6}$/.test(String(f.code)) && f.name && f.geometry
      && String(f.provinceCode) === String(f.code) && (pv === 'all' || String(f.code) === String(pv)))
    coverageParents.value = { scope, features: valid }
  }).catch(() => {})
  const prefecturesPromise = fetchOverview(y, 'prefecture', signal).then(result => {
    if (!live() || !result || result.year !== y || result.level !== 'prefecture' || result.precision !== 'overview' || !Array.isArray(result.features)) return
    // 不统计、覆盖载体、县级借位及无上级身份的记录均不作为地级参考。
    const allowedKinds = new Set(['地区', '地级市', '盟', '自治州', '行政区', '不设区地级市'])
    const valid = result.features.filter(f => Number(f.year) === y && f.level === 'prefecture'
      && /^\d{6}$/.test(String(f.code)) && String(f.code) !== '000000'
      && /^\d{6}$/.test(String(f.provinceCode)) && String(f.provinceCode) !== '000000'
      && f.name && f.provinceName && f.geometry && allowedKinds.has(String(f.kind))
      && !isDisplayOnlyPrefecture(f) && (pv === 'all' || String(f.provinceCode) === String(pv)))
    coveragePrefectures.value = { scope, features: valid }
  }).catch(() => {})
  const researchPromise = localResearch && y >= 1949 && y <= 1979 ? fetch(`/research-coverage/${y}/county.json`, {
    signal, credentials: 'same-origin', mode: 'same-origin', redirect: 'error', cache: 'no-store'
  }).then(r => { if (!r.ok) throw new Error('研究参考不可用'); return r.json() }).then(data => {
    if (!live()) return
    if (data?.schema !== 'ctamap.research-coverage.v1' || data.research_only !== true || Number(data.year) !== y || data.level !== 'county' || !Array.isArray(data.features)) throw new Error('研究参考校验失败')
    const ids = new Set(), list = []
    for (const raw of data.features) {
      const p = raw?.properties, g = raw?.geometry
      if (raw?.type !== 'Feature' || !p || Number(p.year) !== y || p.level !== 'county' || p.referenceRiskCode !== 'P0' || p.displayOnly !== true || p.editable !== false || p.exportable !== false || !p.featureId || !p.name || !p.provinceName || !/^\d{6}$/.test(String(p.provinceCode)) || ids.has(String(p.featureId))) throw new Error('研究参考记录校验失败')
      if (g !== null && (!g || !['Polygon','MultiPolygon'].includes(g.type) || !Array.isArray(g.coordinates))) throw new Error('研究参考几何校验失败')
      ids.add(String(p.featureId))
      if (pv === 'all' || String(p.provinceCode) === String(pv)) list.push({ ...p, featureId: String(p.featureId), geometry: g })
    }
    researchCoverage.value = { scope, features: list }
  }).catch(error => { if (live()) researchError.value = '本机研究参考暂不可用；省级参考仍可查看。' }) : Promise.resolve()
  await Promise.all([parentsPromise, prefecturesPromise, researchPromise])
}, { immediate: true, flush: 'sync' })
const parentReferenceFeatures = computed(() => coverageParents.value?.scope === coverageScope.value ? coverageParents.value.features : [])
const parentReferenceScene = computed(() => buildScene(parentReferenceFeatures.value, { precision: 'overview', preSimplified: true }))
const prefectureReferenceFeatures = computed(() => {
  const names = new Map(parentReferenceFeatures.value.map(f => [String(f.code), String(f.name)]))
  const list = coveragePrefectures.value?.scope === coverageScope.value ? coveragePrefectures.value.features : []
  return list.filter(f => names.get(String(f.provinceCode)) === String(f.provinceName))
})
const prefectureReferenceScene = computed(() => buildScene(prefectureReferenceFeatures.value, { precision: 'overview', preSimplified: true }))
const prefectureItems = computed(() => {
  const byId = new Map(prefectureReferenceFeatures.value.map(f => [f.featureId, f]))
  return (prefectureReferenceScene.value?.items || []).map(item => ({ ...item, provinceCode: String(byId.get(item.id)?.provinceCode || '') }))
})
const researchFeatures = computed(() => researchCoverage.value?.scope === coverageScope.value ? researchCoverage.value.features : [])
const researchScene = computed(() => buildScene(researchFeatures.value, { precision: 'overview', preSimplified: true }))
const parentItems = computed(() => (parentReferenceScene.value?.items || []).map(item => ({ ...item, provinceCode: item.code })))
const researchItems = computed(() => {
  const byId = new Map(researchFeatures.value.map(f => [f.featureId, f]))
  const parents = new Set(parentItems.value.map(p => p.code))
  return (researchScene.value?.items || []).map(item => ({ ...item, provinceCode: String(byId.get(item.id)?.provinceCode || '') })).filter(item => parents.has(item.provinceCode))
})
const researchList = computed(() => {
  const q = researchQuery.value.trim().toLowerCase()
  return researchFeatures.value.filter(f => !q || [f.name, f.code, f.provinceName, f.prefectureName].some(v => String(v || '').toLowerCase().includes(q)))
})
function selectReference(kind, id) {
  if (kind === 'province') {
    const f = parentReferenceFeatures.value.find(x => x.featureId === id)
    referenceSelection.value = f ? { kind, name: f.name, year: f.year } : null
  } else if (kind === 'prefecture') {
    const f = prefectureReferenceFeatures.value.find(x => x.featureId === id)
    referenceSelection.value = f ? { ...f, kind } : null
  } else if (kind === 'research') {
    const f = researchFeatures.value.find(x => x.featureId === id)
    referenceSelection.value = f ? { ...f, kind } : null
  } else return
  if (referenceSelection.value) clearSelection()
}
// 独立核查小图只取选中的研究记录原几何，不参与地图要素或省裁切。
const referenceOutline = computed(() => {
  const feature = referenceSelection.value
  if (!feature || feature.kind !== 'research' || !feature.geometry || Number(feature.year) !== Number(year.value)) return null
  const result = buildScene([feature], { precision: 'overview', preSimplified: true })
  const item = result?.items?.[0], box = result?.bbox
  if (!item?.d || !Array.isArray(box) || box.length !== 4 || !box.every(Number.isFinite)) return null
  const [x1, y1, x2, y2] = box
  const width = x2 - x1, height = y2 - y1
  if (!(width > 0) || !(height > 0)) return null
  const pad = Math.max(width, height) * 0.06
  return { d: item.d, viewBox: `${x1 - pad} ${y1 - pad} ${width + 2 * pad} ${height + 2 * pad}` }
})
watch(featureId, id => { if (id) referenceSelection.value = null }, { flush: 'sync' })

const selectedProvinceCode = computed(() => provinceCodeOfFeature(selected.value))

// 单一来源质量提示：历史参考重建（1949–1979）与 1958 北京县级边界待核对
const qualityFlags = computed(() => qualityNotices({
  year: Number(year.value),
  level: level.value,
  province: activeProvince.value,
  feature: selected.value
}))

const qualityCluesHref = computed(() => {
  const flag = qualityFlags.value.find((item) => item.clue)
  if (!flag) return ''
  const clue = flag.clue || {}
  const params = new URLSearchParams()
  params.set('year', String(clue.year || year.value || ''))
  params.set('level', String(clue.level || level.value || ''))
  params.set('province', String(clue.province || province.value || 'all'))
  if (clue.featureId) params.set('featureId', String(clue.featureId))
  return `/clues/?${params.toString()}`
})

const catalogueSummary = computed(() => {
  const total = catalogueOnlyIds.value.size
  if (!total) return ''
  return `仅名录 ${total} 条（边界待核，默认不绘制、不可编辑）；无几何 ${noGeometryCount.value} 条；实绘 ${drawnCount.value} 条`
})

function nativeNoteText() {
  const parts = []
  const report = reviewedOverlay.value
  if (report && report.applied && Number(report.count) > 0) {
    parts.push(`已叠加 ${Number(report.count)} 条已审修订`)
  }
  if (catalogueOnlyIds.value.size) parts.push(catalogueSummary.value)
  if (showCatalogueReference.value && catalogueOnlyIds.value.size) parts.push('已按用户选择显示仅名录原始参考')
  if (nativeNote.value) parts.push(nativeNote.value)
  return parts.join('；')
}

const precisionInfo = computed(() => {
  const loading = supplementLoading.value
  if (precision.value === 'loading') {
    const nationwide = activeProvince.value === 'all'
    return {
      key: 'loading',
      label: nationwide ? '加载中…' : '原始精度加载中…',
      note: '',
      title: nationwide ? '正在加载全国概览底图…' : '原始精度加载中…'
    }
  }
  if (precision.value === 'native') {
    const partial = nativeContractStateName.value === 'partial'
    return {
      key: partial ? 'partial' : 'native',
      label: partial ? '局部原始精度' : '原始精度',
      note: [partial ? nativeContractNote.value : '', partial && precisionMessage.value ? precisionMessage.value : '', nativeNoteText()].filter(Boolean).join('；'),
      title: partial
        ? '当前仅显示已声明范围内的原始坐标；保留采集坐标未简化，其余范围未加载'
        : '当前显示原始坐标；部分早年历史几何属于参考重建，不等同测绘真值'
    }
  }
  if (precision.value === 'overview') {
    const focused = isViewportFocused()
    if (overviewUpgradeFailed.value && focused) {
      return {
        key: 'overview_failed',
        label: '概览',
        note: '已放大，原始精度暂时未能加载；可点“重试”或缩小查看',
        title: '当前仍为全国概览底图；放大后的原始精度加载失败。可点“重试”重新加载，或缩小到全国视图继续查看概览（概览不用于导出、下载或审查提交）'
      }
    }
    return {
      key: 'overview',
      label: '概览',
      note: focused
        ? '已放大，正在加载原始精度…'
        : '降低精度显示，放大或选省后加载原始精度',
      title: '当前为全国概览底图（简化坐标，非原始精度）；放大到可见省或选择省份后自动加载原始精度，概览不用于导出、下载或审查提交'
    }
  }
  if (precision.value === 'unavailable') {
    const partialAll = nativeContractStateName.value === 'partial_unavailable'
    const rangeTooLarge = !partialAll && isNationwideDenseRangeLimit(precisionMessage.value)
    return {
      key: partialAll ? 'partial_unavailable' : (rangeTooLarge ? 'too_large' : 'unavailable'),
      label: partialAll ? '局部原始精度' : (rangeTooLarge ? '范围过大' : '原始精度暂时未能加载'),
      note: loading
        ? '原始精度加载中…'
        : (precisionMessage.value || (partialAll
          ? PARTIAL_COVERAGE_NOTE
          : (rangeTooLarge ? '全国地级/县级原始精度范围过大，请选择省份或放大到可见省后查看' : LOAD_FAILED_HINT))),
      title: partialAll
        ? `${PARTIAL_COVERAGE_NOTE}；请改用可用年份、层级或省份`
        : (rangeTooLarge
          ? (precisionMessage.value || '全国地级/县级原始精度范围过大，请选择省份或放大到可见省后查看')
          : (precisionMessage.value || `原始精度暂时未能加载，${LOAD_FAILED_HINT}`))
    }
  }
  if (precision.value === 'mixed') {
    const featurePartial = precisionPartialKind.value === 'feature' && Boolean(featureId.value) && Boolean(selected.value)
    const visibleProvinces = precisionPartialKind.value === 'visible-provinces'
    const noOverview = visibleProvinces || featurePartial
    const rest = visibleProvinces
      ? (precisionMessage.value || '仅可见省为原始精度；其余区域未加载')
      : featurePartial
        ? (precisionMessage.value || '所选区为原始精度；其余区域未加载')
        : '其余区域为概览'
    const extra = nativeNoteText()
    const contractNote = nativeContractStateName.value === 'partial' ? nativeContractNote.value : ''
    return {
      key: 'mixed',
      label: featurePartial ? '所选区原始精度' : (visibleProvinces ? '可见省原始精度' : '部分原始精度'),
      note: loading ? '原始精度加载中…' : [rest, contractNote, extra].filter(Boolean).join('；'),
      title: noOverview
        ? '仅可见省/已选区加载原始坐标；其余区域未加载，不使用概览数据替代'
        : '部分区域已加载原始坐标，其余仍为概览；早年历史几何可能为参考重建'
    }
  }
  return {
    key: 'unavailable',
    label: '原始精度暂时未能加载',
    note: loading ? '原始精度加载中…' : (precisionMessage.value || '当前范围未加载原始精度，不使用概览替代'),
    title: precisionMessage.value || '当前范围未加载原始精度；不使用概览数据替代'
  }
})

function provinceDisplayName(code) {
  const text = String(code || '')
  if (!text || text === 'all') return '全国'
  const found = (catalog.value?.levels?.province || []).find((item) => item.code === text)
  if (found?.name) return found.name
  return knownProvinceNames.value[text] || text
}

function rememberCatalogProvinceNames(data) {
  const entries = data?.levels?.province
  if (!Array.isArray(entries) || !entries.length) return
  let changed = false
  const next = { ...knownProvinceNames.value }
  for (const item of entries) {
    if (!item || !/^\d{6}$/.test(String(item.code || '')) || !item.name) continue
    const code = String(item.code)
    const name = String(item.name)
    if (next[code] !== name) {
      next[code] = name
      changed = true
    }
  }
  if (changed) knownProvinceNames.value = next
}

const provinceOptions = computed(() => {
  const seen = new Set(['all'])
  const out = [{ code: 'all', name: '全国' }]
  const entries = Array.isArray(catalog.value?.levels?.province) ? catalog.value.levels.province : []
  for (const item of entries) {
    if (!/^\d{6}$/.test(item.code) || seen.has(item.code)) continue
    seen.add(item.code)
    out.push({ code: item.code, name: item.name || knownProvinceNames.value[item.code] || item.code })
  }
  // 目录不可用时仍用标准省名保持省份选择可操作（仅名称，不引入任何几何或计数）
  if (!entries.length) {
    for (const [code, name] of Object.entries(knownProvinceNames.value)) {
      if (!/^\d{6}$/.test(code) || seen.has(code)) continue
      seen.add(code)
      out.push({ code, name })
    }
  }
  if (province.value && province.value !== 'all' && !seen.has(province.value)) {
    out.push({ code: province.value, name: provinceDisplayName(province.value) })
  }
  return out
})

const nativeCountsInfo = computed(() => {
  const counts = nativeLevelCounts.value
  if (!counts || Number(counts.year) !== Number(year.value)) return null
  const currentRoot = nativeContract.value?.rootVersion
  if (currentRoot && counts.rootVersion && counts.rootVersion !== currentRoot) return null
  return counts
})

function countSummary(group) {
  if (!group || typeof group !== 'object') return '未提供'
  const entries = LEVELS.map(({ key, label }) => [label, group[key]])
  if (entries.some(([, value]) => !Number.isSafeInteger(value) || value < 0)) return '未提供'
  return entries.map(([label, value]) => `${label} ${value}`).join(' / ')
}
const carrierCountText = computed(() => nativeCountsInfo.value ? countSummary(nativeCountsInfo.value.scope000000) : '')
const catalogueOnlyText = computed(() => nativeCountsInfo.value ? countSummary(nativeCountsInfo.value.catalogueOnly) : '')

// 按钮计数只取 native year index 记录数；未就绪时隐藏，绝不用旧目录求和冒充。
function levelCount(key) {
  const info = nativeCountsInfo.value
  if (!info) return null
  const value = info.levelCounts ? info.levelCounts[key] : info[key]
  return Number.isSafeInteger(value) && value >= 0 ? value : null
}

function levelButtonTitle(key) {
  const item = LEVELS.find((entry) => entry.key === key)
  const label = item ? item.label : key
  const count = levelCount(key)
  if (count == null) return `${label}：统计加载中`
  return `${label}：记录 ${count} 条`
}

async function loadNativeLevelCounts(y, signal) {
  const seq = ++nativeCountsSeq
  nativeLevelCounts.value = null
  nativeCountsError.value = ''
  if (typeof fetchNativeLevelCounts !== 'function') {
    nativeCountsLoading.value = false
    return null
  }
  // Atlas boot may already have obtained validated counts together with the
  // scoped root meta in one request; consume that snapshot instead of re-fetching.
  if (preloadedNativeCounts && Number(preloadedNativeCounts.year) === Number(y)) {
    const counts = preloadedNativeCounts
    preloadedNativeCounts = null
    nativeLevelCounts.value = counts
    nativeCountsLoading.value = false
    return counts
  }
  nativeCountsLoading.value = true
  try {
    const counts = await fetchNativeLevelCounts(y, signal)
    if (seq !== nativeCountsSeq || Number(year.value) !== Number(y)) return null
    nativeLevelCounts.value = counts
    return counts
  } catch (error) {
    if (seq !== nativeCountsSeq || isAbortError(error)) return null
    logLoadFailure('记录统计加载失败', error)
    nativeCountsError.value = '统计暂不可用，请稍后重试'
    return null
  } finally {
    if (seq === nativeCountsSeq) nativeCountsLoading.value = false
  }
}

const provinceName = computed(() => provinceDisplayName(province.value))

const loading = computed(() => !booted.value || catalogLoading.value || featuresLoading.value)
const scenePrecision = computed(() => (precision.value === 'native' || precision.value === 'mixed' ? 'native' : 'overview'))
// 仅名录要素（边界待核）默认不参与绘制；需用户明确开启“原始参考”才按真实数据查看
const sceneFeatures = computed(() => {
  const hidden = catalogueOnlyIds.value
  if (showCatalogueReference.value || !hidden.size) return visibleFeatures.value
  return visibleFeatures.value.filter((feature) => !hidden.has(feature.featureId))
})
const scene = computed(() => buildScene(sceneFeatures.value, {
  precision: scenePrecision.value,
  // 静态概览文件已在构建期完成拓扑保持抽稀：跳过二次 DP，直接投影渲染。
  preSimplified: Boolean(overviewMeta.value) && precision.value === 'overview',
  // 把已提交 rootVersion 纳入几何缓存键，避免同引用/同 scope 重载时复用旧根 path/bbox。
  geometryVersion: typeof nativeContract.value?.rootVersion === 'string' ? nativeContract.value.rootVersion : ''
}))
// 目录/原始精度不可用时仍保留可用的全国（或已选省）底图范围（投影坐标），
// 让真实底图瓦片与打包十段线保持可见/可操作；有真实要素时始终使用 scene.bbox。
const FALLBACK_NATIONAL_LONLAT = [73, 18, 135, 54]
function projectedLonLatBBox(west, south, east, north) {
  const corners = [
    project(west, south),
    project(east, south),
    project(west, north),
    project(east, north)
  ]
  const xs = corners.map((point) => point[0]).filter(Number.isFinite)
  const ys = corners.map((point) => point[1]).filter(Number.isFinite)
  if (!xs.length || !ys.length) return null
  return [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)]
}
function featureProjectedBBox(feature) {
  const geometry = feature && feature.geometry
  if (!geometry || typeof geometry !== 'object') return null
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity
  const visit = (node) => {
    if (!Array.isArray(node)) return
    if (node.length >= 2 && typeof node[0] === 'number' && typeof node[1] === 'number') {
      const [x, y] = project(node[0], node[1])
      if (!Number.isFinite(x) || !Number.isFinite(y)) return
      if (x < minX) minX = x
      if (x > maxX) maxX = x
      if (y < minY) minY = y
      if (y > maxY) maxY = y
      return
    }
    for (const child of node) visit(child)
  }
  visit(geometry.coordinates)
  if (![minX, minY, maxX, maxY].every(Number.isFinite) || maxX <= minX || maxY <= minY) return null
  return [minX, minY, maxX, maxY]
}
const drillFrameBBox = computed(() => {
  if (drillResolution.value.binding !== 'unbound') return null
  const frameFeature = drillResolution.value.frameFeature || drillParentFeature.value
  return frameFeature ? featureProjectedBBox(frameFeature) : null
})
const fallbackMapBBox = computed(() => {
  const entries = Array.isArray(catalog.value?.levels?.province) ? catalog.value.levels.province : []
  const active = activeProvince.value
  const boxes = []
  for (const entry of entries) {
    if (!entry || !Array.isArray(entry.bbox) || entry.bbox.length !== 4) continue
    if (active !== 'all' && String(entry.code || '') !== String(active)) continue
    const bbox = entry.bbox.map(Number)
    if (bbox.every(Number.isFinite)) boxes.push(bbox)
  }
  if (boxes.length) {
    const projected = projectedLonLatBBox(
      Math.min(...boxes.map((b) => b[0])),
      Math.min(...boxes.map((b) => b[1])),
      Math.max(...boxes.map((b) => b[2])),
      Math.max(...boxes.map((b) => b[3]))
    )
    if (projected) return projected
  }
  return projectedLonLatBBox(...FALLBACK_NATIONAL_LONLAT)
})
// 正常加载/健康状态保持原有 MapCanvas 输入（scene.bbox）；仅在加载结束且确实失败/不可用时兜底。
// 无法唯一绑定的地级->县级下钻：items 保留省内县区，bbox 框定所选地级范围。
const mapBBox = computed(() => {
  if (drillFrameBBox.value) return drillFrameBBox.value
  if (scene.value.bbox) return scene.value.bbox
  if (loading.value) return null
  if (catalogError.value || featuresError.value || precision.value === 'unavailable') return fallbackMapBBox.value
  return null
})
const items = computed(() => scene.value.items)
const selectedIsCatalogueOnly = computed(() => Boolean(featureId.value) && catalogueOnlyIds.value.has(featureId.value))
const catalogueOnlyCount = computed(() => catalogueOnlyIds.value.size)
const noGeometryCount = computed(() => visibleFeatures.value.filter((feature) => !feature || !feature.geometry).length)
const drawnCount = computed(() => items.value.length)

const yearIndex = computed(() => {
  const index = years.value.indexOf(Number(year.value))
  return index < 0 ? 0 : index
})
const playDisabled = computed(() =>
  years.value.length < 2 ||
  Boolean(catalogError.value || featuresError.value) ||
  (!playing.value && yearIndex.value >= years.value.length - 1)
)
const sliderIndex = computed(() => {
  const target = Number(scrubYear.value ?? year.value)
  const index = years.value.indexOf(target)
  return index < 0 ? yearIndex.value : index
})
const yearPct = computed(() => {
  const total = years.value.length
  if (total < 2) return 0
  return (sliderIndex.value / (total - 1)) * 100
})
const ticks = computed(() => {
  const list = years.value
  const total = list.length
  if (total < 2) return []
  return [1949, 1959, 1979, 1995, 2000, 2010, 2026]
    .filter((mark) => list.includes(mark))
    .map((mark) => ({ year: mark, pct: (list.indexOf(mark) / (total - 1)) * 100 }))
})

function isUnavailableNativeError(error) {
  const status = Number(error?.status ?? error?.response?.status ?? 0)
  const code = String(error?.code ?? error?.payload?.code ?? error?.response?.code ?? '').toLowerCase()
  if (['unavailable', 'not_found', 'not_built'].includes(code)) return true
  return status === 404
}

function logLoadFailure(context, detail) {
  if (typeof console !== 'undefined' && typeof console.warn === 'function') {
    console.warn(`[Atlas] ${context}`, detail)
  }
}

const emptyState = computed(() => {
  if (loading.value) return null
  if (featuresError.value) {
    return { kind: 'error', title: LOAD_FAILED_TITLE, text: LOAD_FAILED_TEXT, canRetry: true }
  }
  if (!features.value.length && precision.value === 'unavailable' && precisionMessage.value) {
    if (precisionMessage.value === LOAD_FAILED_HINT) {
      return { kind: 'error', title: LOAD_FAILED_TITLE, text: LOAD_FAILED_TEXT, canRetry: true }
    }
    const text = catalogError.value && !precisionMessage.value.includes(catalogError.value)
      ? `${precisionMessage.value}；目录：${catalogError.value}`
      : precisionMessage.value
    if (isNationwideDenseRangeLimit(precisionMessage.value)) {
      // 该年该层有静态概览时，全国视图本就已显示概览底图；走到这里说明概览本身
      // 也没能加载。保留既有“范围过大”文案（可重试/缩小），并补充可操作指引。
      const hasOverview = hasOverviewFor(year.value, level.value)
      const hint = hasOverview
        ? '；请选择具体省份或放大地图重试'
        : '；该年暂无全国概览，请选择具体省份或切换年份查看'
      return { kind: 'too_large', title: '原始精度范围过大', text: `${text}${hint}`, canRetry: false }
    }
    if (nativeContractStateName.value === 'partial_unavailable') {
      return { kind: 'restricted', title: '当前范围原始精度未加载', text, canRetry: false }
    }
    return { kind: 'unavailable', title: '当前范围原始精度未加载', text, canRetry: true }
  }
  // 仅在没有可绘制要素时用 emptyState 呈现目录失败；native 成功时目录错误只留 rail 提示，不遮挡地图。
  if (catalogError.value && !features.value.length) {
    return { kind: 'error', title: LOAD_FAILED_TITLE, text: LOAD_FAILED_TEXT, canRetry: true }
  }
  if (!features.value.length && precision.value === 'mixed') {
    const text = [precisionMessage.value || '仅部分范围已加载原始精度', catalogError.value].filter(Boolean).join('；')
    return { kind: 'partial', title: '当前范围原始精度未完整加载', text, canRetry: true }
  }
  if (!visibleFeatures.value.length) {
    if (drillParent.value) {
      if (drillParentError.value) {
        return { kind: 'error', title: '所选上级边界加载失败', text: drillParentError.value, canRetry: true }
      }
      if (drillResolution.value.binding === 'year_mismatch') {
        return { kind: 'empty', title: '下钻父级年份不一致', text: '请返回上一级或切换年份查看。', canRetry: false }
      }
      if (drillResolution.value.binding === 'no_lower_level') {
        return {
          kind: 'empty',
          title: `${year.value || ''} 年所选地级无下辖县级单位`,
          text: drillResolution.value.notice || '所选地级在当年没有下辖县级单位。',
          canRetry: false
        }
      }
      return {
        kind: 'empty',
        title: `${year.value || ''} 年所选${drillLevelLabel(drillParent.value.level)}暂无${levelLabel.value}数据`,
        text: drillResolution.value.notice || '当前所选上级在此年份没有可见下级单位，可返回上一级或切换年份查看。',
        canRetry: false
      }
    }
    const scopeText = province.value === 'all' ? '全国' : `${provinceName.value}（${province.value}）`
    return {
      kind: 'empty',
      title: `${year.value || ''} 年暂无${levelLabel.value}数据`,
      text: level.value === 'province'
        ? '可切换年份查看。'
        : `${scopeText}该年为 0 个单元，可切换年份、层级或省份。`,
      canRetry: false
    }
  }
  return null
})

const currentScopeLabel = computed(() => {
  const lv = levelLabel.value
  const parent = drillParent.value
  if (parent) {
    const parentName = drillParentName.value || String(parent.code || '')
    if (parent.level === 'prefecture') {
      const provName = provinceDisplayName(parent.provinceCode || province.value)
      return `${provName} · ${parentName}（${lv}）`
    }
    return `${parentName || provinceDisplayName(parent.code || parent.provinceCode)}（${lv}）`
  }
  const active = activeProvince.value
  if (active !== 'all') return `${provinceDisplayName(active)}（${lv}）`
  if (precision.value === 'overview' && overviewMeta.value) {
    // 概览底图覆盖全国行政集合，明确标注“概览”，不与 native 全国混淆。
    return `全国（${lv}） · 概览`
  }
  const contract = nativeContract.value
  const partial = precision.value !== 'native'
    || nativeContractStateName.value === 'partial'
    || nativeContractStateName.value === 'partial_unavailable'
    || !contract
    || contract.fullCoverage !== true
    || contract.partial === true
  return partial ? `部分范围 · 已加载${lv}（非全国）` : `全国（${lv}）`
})
// 范围摘要仅在对应范围数据完整时给数值：完整单省/完整全国用共享汇总，
// 下钻须完成绑定且当前范围要素与合同一致；局部/错误/未知与真实空分开，绝不把不完整行当全国总数。
const unitSummaryState = computed(() => {
  if (loading.value || featuresLoading.value || drillParentLoading.value || drillRelationLoading.value) {
    return { mode: 'loading' }
  }
  if (featuresError.value) {
    return { mode: 'error', text: '统计暂不可用' }
  }
  if (drillParent.value && drillParentError.value) {
    return { mode: 'error', text: '所选上级暂不可用' }
  }
  if (precision.value === 'unavailable') {
    return { mode: 'error', text: '统计暂不可用' }
  }
  // 概览底图不是原精度，也不是完整合同范围：不显示任何“全国总数”，
  // 放大或选省加载原精度后再按完整范围统计。
  if (precision.value === 'overview' && overviewMeta.value) {
    return { mode: 'partial', text: '概览模式，暂不显示精确总数' }
  }
  const partialState = precision.value === 'mixed'
    || nativeContractStateName.value === 'partial_unavailable'
  const parent = drillParent.value
  if (parent) {
    const completeScope = precision.value === 'native'
      && featuresKey.value === currentScope().key
      && Boolean(nativeContract.value)
      && nativeContractStateName.value !== 'partial_unavailable'
      && !(nativeContract.value.fullCoverage === true && nativeContract.value.partial === true)
    if (partialState || !completeScope) {
      return { mode: 'partial', text: '局部范围，暂不显示总数' }
    }
    const binding = drillResolution.value.binding
    if (binding === 'no_lower_level') {
      return { mode: 'empty', text: '该层暂无下级单位' }
    }
    if (binding === 'resolved') {
      if (!visibleFeatures.value.length) {
        return { mode: 'empty', text: '该层暂无单位' }
      }
      return { mode: 'local', features: visibleFeatures.value }
    }
    return { mode: 'partial', text: '下钻范围待确认，暂不显示总数' }
  }
  if (precision.value === 'loading') {
    return { mode: 'loading' }
  }
  const emptyKind = emptyState.value?.kind || ''
  if (emptyKind === 'error') {
    return { mode: 'error', text: '统计暂不可用' }
  }
  if (!features.value.length) {
    if (emptyKind === 'empty' && precision.value === 'native' && featuresKey.value === currentScope().key) {
      return { mode: 'empty', text: '该层暂无单位' }
    }
    return { mode: 'partial', text: '局部范围，暂不显示总数' }
  }
  if (partialState || precision.value !== 'native' || featuresKey.value !== currentScope().key) {
    return { mode: 'partial', text: '局部范围，暂不显示总数' }
  }
  if (!nativeContract.value) {
    return { mode: 'partial', text: '当前范围信息不完整' }
  }
  const active = activeProvince.value
  if (active === 'all') {
    const contract = nativeContract.value
    if (contract.fullCoverage !== true || contract.partial === true || nativeContractStateName.value !== 'native') {
      return { mode: 'partial', text: '部分覆盖，暂不显示全国总数' }
    }
    return { mode: 'shared', scope: 'all' }
  }
  if (!/^\d{6}$/.test(String(active || ''))) {
    return { mode: 'partial', text: '当前范围信息不完整' }
  }
  return { mode: 'shared', scope: active }
})

const notes = computed(() => {
  const list = []
  const y = Number(year.value)
  if (!y) return list
  if (catalogInherited.value) {
    list.push({
      key: 'inherit',
      label: '继承数据',
      text: `继承自 ${catalogSourceYear.value ?? '—'} 年。`
    })
  }
  if (y >= 1949 && y <= 1979) {
    list.push({
      key: 'early',
      label: '参考数据',
      text: '1949–1979 年为早期分级参考数据，仅供研究参考。'
    })
  }
  if (y === 1959) {
    list.push({
      key: 'y1959',
      label: '资料受限',
      text: '原始资料受限，部分单元可能缺失或推断处理。'
    })
  }
  if (y >= 1995 && y <= 1998) {
    list.push({
      key: 'r1',
      label: '已知局限',
      text: '沿用早期参考成果，存在已知局限，请谨慎使用。'
    })
  }
  list.push({
    key: 'boundary',
    label: '边界声明',
    text: '非官方研究边界，仅供学术研究。'
  })
  return list
})

/* ---------- 原始精度（native）加载 ---------- */

function currentScope() {
  const y = year.value
  const lv = level.value
  let pv = lv === 'province'
    ? (/^\d{6}$/.test(String(province.value || '')) ? String(province.value) : 'all')
    : province.value
  if (lv !== 'province' && pv !== 'all' && !/^\d{6}$/.test(String(pv))) pv = 'all'
  return { year: y, level: lv, province: pv, key: `${y}|${lv}|${pv}` }
}

function provinceCodeOfFeature(feature) {
  if (!feature) return ''
  const explicit = String(feature.provinceCode || '').trim()
  if (/^\d{6}$/.test(explicit)) return explicit
  const code = String(feature.code || '').trim()
  if (feature.level === 'province') return /^\d{6}$/.test(code) ? code : ''
  // 标准六位区划代码前两位为省级代码
  if (/^\d{6}$/.test(code)) return `${code.slice(0, 2)}0000`
  return ''
}

function featureNativeProvince(feature) {
  if (!feature) return ''
  const lv = feature.level || level.value
  if (lv === 'province') {
    const scope = currentScope()
    if (scope.province !== 'all') return scope.province
    const fromFeature = provinceCodeOfFeature(feature)
    return fromFeature || 'all'
  }
  const fromFeature = provinceCodeOfFeature(feature)
  if (fromFeature) return fromFeature
  if (level.value !== 'province' && /^\d{6}$/.test(String(province.value))) return String(province.value)
  return ''
}

function isNativeForFeature(id) {
  return Boolean(id) && nativeFeatureIds.value.has(id)
}

function normalizePrecision(value) {
  return value == null ? '' : String(value).trim().toLowerCase()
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

function partialCoverageNote(meta) {
  const coverage = meta.coverage || {}
  const bits = []
  if (Array.isArray(coverage.years) && coverage.years.length) bits.push('年份：' + coverage.years.join('、'))
  if (Array.isArray(coverage.levels) && coverage.levels.length) bits.push('层级：' + coverage.levels.map((item) => LEVEL_LABEL[item] || '其他层级').join('、'))
  if (Array.isArray(coverage.provinces) && coverage.provinces.length) bits.push('省份：' + coverage.provinces.map((code) => provinceDisplayName(code)).join('、'))
  const preview = meta.previewOnly === true
  const detail = bits.length ? '（' + bits.join('；') + '）' : ''
  return '当前仅提供部分范围的数据' + detail + (preview ? '，尚在预览' : '') + '，不宣称覆盖全国。'
}

function nativeContractState(meta, requestedProvince, requestedYear = null, requestedLevel = null) {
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
    if (nativeAllowsCompleteScopeAll(meta, requestedYear, requestedLevel, 'all')) {
      return { ok: true, state: 'partial', note: partialCoverageNote(meta) }
    }
    return { ok: false, state: 'partial_unavailable', note: PARTIAL_COVERAGE_NOTE }
  }
  return { ok: true, state: 'partial', note: partialCoverageNote(meta) }
}

function isPartialNationwideError(error) {
  const status = Number(error?.status ?? error?.response?.status ?? 0)
  const code = String(error?.code ?? error?.payload?.code ?? error?.response?.code ?? '')
  const message = String(error?.message || '')
  return status === 409 || code === 'partial_coverage_nationwide_unavailable' || /partial_coverage_nationwide_unavailable|当前根仅声明有限局部覆盖|当前版本仅声明有限局部覆盖|当前仅提供部分范围的数据|局部覆盖（全国(?:不可用|范围未覆盖)）/.test(message)
}

// 全国地级/县级“范围过大”是范围限制状态，不是成功空范围或网络/合同失败。
function isNationwideDenseRangeLimit(value) {
  return /全国地级\/县级原始精度范围过大|请选择省份或放大到可见省后查看/.test(String(value || ''))
}

// 该年该层是否有 Pages 静态概览（/overview/index.json 的 files 键）。
// 用于区分“可放大地图看概览”与“该年无概览、需选省/换年”的可操作提示。
const overviewAvailability = ref({ province: [], prefecture: [], county: [] })
async function loadOverviewAvailability(signal) {
  if (typeof fetchOverviewIndex !== 'function') return
  const index = await Promise.resolve()
    .then(() => fetchOverviewIndex(signal))
    .catch(() => null)
  if (!index) return
  const next = { province: [], prefecture: [], county: [] }
  for (const level of ['province', 'prefecture', 'county']) {
    const range = Array.isArray(index.coverage?.[level]) ? index.coverage[level] : null
    if (range && range.length === 2 && Number.isInteger(range[0]) && Number.isInteger(range[1])) {
      // coverage 只记录年份区间；逐键核对 files 避免把区间外的缺口当可用。
      for (let y = range[0]; y <= range[1]; y += 1) if (index.has(y, level)) next[level].push(y)
    }
  }
  overviewAvailability.value = next
}
function hasOverviewFor(yearValue, levelValue) {
  const list = overviewAvailability.value[String(levelValue)] || []
  return list.includes(Number(yearValue))
}

/*
 * 全国视图概览底图：pv === 'all' 时先读 Pages 静态 /overview/{year}/{level}.json，
 * 立即画出低精度全国底图（概览，不是 native）。放大（zoom ≥ 1.25）或选省/选要素后，
 * 才由既有 native（fetchNativeFeatures / 按可见省批量）替换；概览不参与导出/提交。
 * 概览缺失时按调用方传入的 nativeLoader 回退（省级=全国 native all；
 * 地级/县级=按可见省/选区批量或“范围过大”提示）。
 * 返回值与 native 结果兼容：概览结果带 kind:'overview'，native 回退保持原结构。
 */
async function loadNationwideOverviewFirst(yearValue, levelValue, { nativeLoader = null, signal = null } = {}) {
  let overview = null
  try {
    overview = await fetchOverview(yearValue, levelValue, signal)
  } catch (error) {
    if (isAbortError(error) || (signal && signal.aborted)) throw error
    // 概览文件不可解析/校验失败：按“无概览”回退，不冒充 native。
    overview = null
  }
  if (signal && signal.aborted) throw abortErrorLike()
  if (overview && Array.isArray(overview.features) && overview.features.length) {
    return { kind: 'overview', year: yearValue, level: levelValue, province: 'all', features: overview.features, precision: 'overview' }
  }
  if (typeof nativeLoader !== 'function') throw new Error('概览与原始精度均不可用')
  return nativeLoader()
}

function abortErrorLike() {
  const error = new Error('已取消')
  error.name = 'AbortError'
  error.aborted = true
  return error
}

// 精确核对原图结果：precision 必须明确为 native，且年度/层级/省码/featureId/重复冲突均与请求一致。
// 合法空范围（无 targetId 且 features=[]）通过合同/范围核对后属于成功结果；单要素仍需恰好 1 个命中。
function scopeMatchesNativeResult(result, scope, targetId = '') {
  if (!result || typeof result !== 'object') return false
  if (normalizePrecision(result.precision) !== 'native') return false
  if (!nativeContractState(nativeContractMeta(result), scope.province, scope.year, scope.level).ok) return false
  if (Number(result.year) !== Number(scope.year)) return false
  if (String(result.level) !== String(scope.level)) return false
  if (String(result.province) !== String(scope.province)) return false
  const list = Array.isArray(result.features) ? result.features : []
  const ids = new Set()
  for (const feature of list) {
    const id = feature && feature.featureId != null ? String(feature.featureId) : ''
    if (!id || ids.has(id)) return false
    ids.add(id)
    if (feature.year != null && Number(feature.year) !== Number(scope.year)) return false
    if (feature.level && String(feature.level) !== String(scope.level)) return false
    const pcode = String(feature.provinceCode || '').trim()
    if (scope.province !== 'all' && pcode && pcode !== String(scope.province)) return false
  }
  if (targetId) {
    if (list.length !== 1 || !ids.has(String(targetId))) return false
  }
  return true
}

function markUnavailable(message, contractState = '') {
  precision.value = 'unavailable'
  nativeContractStateName.value = contractState
  nativeContractNote.value = ''
  precisionMessage.value = message || LOAD_FAILED_HINT
}

function resetNativeState() {
  nativeFeatureIds.value = new Set()
  nativeNote.value = ''
  nativeContract.value = null
  nativeContractRequested.value = ''
  nativeContractStateName.value = ''
  nativeContractNote.value = ''
  reviewedOverlay.value = null
  catalogueOnlyIds.value = new Set()
  showCatalogueReference.value = false
  precisionPartialKind.value = ''
  precisionMessage.value = ''
  overviewUpgradeFailed.value = false
  supplementDoneKeys = new Set()
  supplementActiveKey = ''
  supplementLoading.value = false
  // 概览元数据只描述“当前概览底图”；切范围/年份/层级时一并清除，避免串到 native 帧。
  clearOverviewMeta()
}

function cancelSupplement() {
  supplementSeq += 1
  supplementCtrl?.abort()
  supplementCtrl = null
  supplementActiveKey = ''
  locatingFeatureId = ''
  supplementLoading.value = false
}

function isViewportFocused() {
  const zoom = Number(viewport.zoom)
  if (Number.isFinite(zoom) && zoom >= NATIVE_ZOOM_THRESHOLD) return true
  const b = viewport.bbox
  if (Array.isArray(b) && b.length === 4) {
    const [west, south, east, north] = b.map(Number)
    if ([west, south, east, north].every(Number.isFinite) && east > west && north > south) {
      if (east - west < 42 || north - south < 24) return true
    }
  }
  return false
}

function viewportProjectedBox() {
  const b = viewport.bbox
  if (!Array.isArray(b) || b.length !== 4) return null
  const [west, south, east, north] = b.map(Number)
  if (![west, south, east, north].every(Number.isFinite) || east <= west || north <= south) return null
  const lons = [west, (west + east) / 2, east]
  const lats = [south, (south + north) / 2, north]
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
  if (!Number.isFinite(minX) || !Number.isFinite(minY) || !Number.isFinite(maxX) || !Number.isFinite(maxY)) return null
  return { minX, minY, maxX, maxY }
}

function provinceScores(box) {
  const featureById = new Map(features.value.map((feature) => [feature.featureId, feature]))
  const scores = new Map()
  for (const item of items.value) {
    const feature = featureById.get(item.id)
    if (!feature) continue
    const code = provinceCodeOfFeature(feature)
    if (!/^\d{6}$/.test(code)) continue
    let weight = 0
    if (box && Array.isArray(item.bbox) && item.bbox.length === 4) {
      const ix = Math.min(item.bbox[2], box.maxX) - Math.max(item.bbox[0], box.minX)
      const iy = Math.min(item.bbox[3], box.maxY) - Math.max(item.bbox[1], box.minY)
      if (ix > 0 && iy > 0) {
        weight = ix * iy
      } else if (item.centroid && item.centroid[0] >= box.minX && item.centroid[0] <= box.maxX && item.centroid[1] >= box.minY && item.centroid[1] <= box.maxY) {
        weight = Math.max(Number(item.area) || 1, 1) * 0.01
      }
    } else if (!box) {
      weight = Math.max(Number(item.area) || 1, 1)
    }
    if (weight > 0) scores.set(code, (scores.get(code) || 0) + weight)
  }
  return scores
}

function bestProvinceFromScores(scores) {
  let best = ''
  let bestScore = 0
  for (const [code, score] of scores) {
    if (score > bestScore) {
      best = code
      bestScore = score
    }
  }
  return best
}

function resolveViewportProvince() {
  const box = viewportProjectedBox()
  if (!box) return ''
  return bestProvinceFromScores(provinceScores(box))
}

function resolveDominantProvince() {
  return bestProvinceFromScores(provinceScores(null))
}

function provinceBBoxOverlap(entryBBox, viewportBox) {
  const [minLon, minLat, maxLon, maxLat] = entryBBox
  const [west, south, east, north] = viewportBox
  const ix = Math.min(maxLon, east) - Math.max(minLon, west)
  const iy = Math.min(maxLat, north) - Math.max(minLat, south)
  return ix > 0 && iy > 0 ? ix * iy : 0
}

function visibleProvinceCodesFromItems(box) {
  if (!box) return []
  const scores = provinceScores(box)
  return [...scores.entries()]
    .filter(([, weight]) => weight > 0)
    .sort((a, b) => b[1] - a[1])
    .slice(0, NATIVE_BATCH_MAX_PROVINCES)
    .map(([code]) => code)
}

function nationalDenseRequestKey(scope, codes) {
  return `${scope.year}|${scope.level}|all|${(codes || []).join(',')}`
}

// 只按“用户选区/当前视野内真实可见省”解析；绝不把与视野无关的 dominant 省当可见省。
function resolveNationalDenseProvinces() {
  const chosen = selected.value
  const chosenProvince = chosen ? provinceCodeOfFeature(chosen) : ''
  if (/^\d{6}$/.test(chosenProvince)) return [chosenProvince]
  if (/^\d{6}$/.test(String(province.value || ''))) return [String(province.value)]
  if (!isViewportFocused()) return []
  const box = Array.isArray(viewport.bbox) ? viewport.bbox.map(Number) : null
  if (!box || box.length !== 4 || !box.every(Number.isFinite)) return []
  const entries = Array.isArray(catalog.value?.levels?.province) ? catalog.value.levels.province : []
  let withBBox = 0
  const scored = []
  for (const entry of entries) {
    if (!entry || !/^\d{6}$/.test(String(entry.code || '')) || !Array.isArray(entry.bbox) || entry.bbox.length !== 4) continue
    const bbox = entry.bbox.map(Number)
    if (!bbox.every(Number.isFinite)) continue
    withBBox += 1
    const weight = provinceBBoxOverlap(bbox, box)
    if (weight > 0) scored.push({ code: String(entry.code), weight })
  }
  if (withBBox > 0) {
    scored.sort((a, b) => b.weight - a.weight)
    return scored.slice(0, NATIVE_BATCH_MAX_PROVINCES).map((item) => item.code)
  }
  // catalog 未带 bbox 时才退回已加载几何的视野交集；仍不使用全局 dominant。
  return visibleProvinceCodesFromItems(viewportProjectedBox())
}

function nativeBatchAbortError() {
  const error = new Error('已取消')
  error.name = 'AbortError'
  error.aborted = true
  return error
}

async function fetchNativeBatchMetaRoot(signal) {
  if (typeof prepareNativeFeatures !== 'function') return ''
  const meta = await prepareNativeFeatures(signal)
  return typeof meta?.rootVersion === 'string' ? meta.rootVersion.trim() : ''
}

function nativeBatchStaleRootError(message = '原始精度数据校验未通过（同批根版本不一致）') {
  const error = new Error(message)
  error.staleRootVersion = true
  return error
}

// 按可见省/选区批量请求同年 native；并发受限、组件级 LRU 缓存、AbortSignal 取消。
// 根切换处理：先用服务端 meta 验证当前根，再统一提交同一根的 results/缓存，不按响应顺序猜根。
async function fetchNativeProvinceBatch(yearValue, levelValue, codes, signal) {
  const results = []
  const failed = []
  let cursor = 0
  let batchRoot = typeof nativeContract.value?.rootVersion === 'string' ? nativeContract.value.rootVersion.trim() : ''
  if (!batchRoot) {
    batchRoot = typeof bootNativeRootVersion === 'string' ? bootNativeRootVersion.trim() : ''
  }
  const requestedHasCache = codes.some((code) => {
    const suffix = `|${yearValue}|${levelValue}|${code}`
    for (const key of nativeProvinceCache.keys()) {
      if (key.endsWith(suffix)) return true
    }
    return false
  })
  let cacheAllowed = true
  if (!batchRoot || requestedHasCache) {
    // 全旧缓存命中或尚无已知根时，先向服务端确认当前根；不可仅凭旧缓存/响应顺序猜根。
    let metaRoot = ''
    let metaError = null
    try {
      metaRoot = await fetchNativeBatchMetaRoot(signal)
    } catch (error) {
      if (isAbortError(error) || signal?.aborted) throw error
      metaError = error
    }
    if (!metaRoot) {
      // 元数据缺根/校验失败：fail closed，不接受任何旧缓存结果，并清掉未核组件缓存。
      nativeProvinceCache.clear()
      const error = metaError || new Error('原精度要素根元数据无效：缺少 rootVersion')
      if (!error.code) error.code = 'missing_root_version'
      for (const code of codes) failed.push({ code, error })
      failed.sort((a, b) => codes.indexOf(a.code) - codes.indexOf(b.code))
      return { results: [], failed }
    }
    bootNativeRootVersion = metaRoot
    if (!batchRoot || metaRoot !== batchRoot) {
      batchRoot = syncNativeProvinceCacheRoot(metaRoot) || metaRoot
    } else {
      syncNativeProvinceCacheRoot(batchRoot)
    }
  } else if (batchRoot) {
    syncNativeProvinceCacheRoot(batchRoot)
  }
  const outcomes = []
  let verificationTask = null
  async function verifyCandidateRoot(candidateRoot) {
    if (!candidateRoot) return false
    if (candidateRoot === batchRoot) return true
    if (!verificationTask) {
      verificationTask = (async () => {
        let metaRoot = ''
        try {
          metaRoot = await fetchNativeBatchMetaRoot(signal)
        } catch (error) {
          if (isAbortError(error) || signal?.aborted) throw error
          metaRoot = ''
        }
        if (metaRoot) {
          bootNativeRootVersion = metaRoot
          if (metaRoot !== batchRoot) {
            batchRoot = syncNativeProvinceCacheRoot(metaRoot) || metaRoot
          }
        }
        return batchRoot
      })()
      try {
        await verificationTask
      } finally {
        verificationTask = null
      }
    } else {
      await verificationTask
    }
    return candidateRoot === batchRoot
  }
  async function worker() {
    while (cursor < codes.length) {
      const code = codes[cursor++]
      if (signal?.aborted) throw nativeBatchAbortError()
      const requestRoot = batchRoot
      if (cacheAllowed && requestRoot) {
        const cached = nativeProvinceCache.get(`${requestRoot}|${yearValue}|${levelValue}|${code}`)
        if (cached) {
          const cachedRoot = typeof cached?.rootVersion === 'string' ? cached.rootVersion.trim() : ''
          outcomes.push({ code, result: cached, resultRoot: cachedRoot })
          continue
        }
      }
      let tries = 0
      while (true) {
        if (signal?.aborted) throw nativeBatchAbortError()
        const attemptRoot = batchRoot
        try {
          const request = { year: yearValue, level: levelValue, province: code }
          // 真实 boot meta/当前已核根显式传入，和 api.js 的显式 rootVersion 合同一致。
          if (attemptRoot) request.rootVersion = attemptRoot
          const result = await fetchNativeFeatures(request, signal)
          if (signal?.aborted) throw nativeBatchAbortError()
          const resultRoot = typeof result?.rootVersion === 'string' ? result.rootVersion.trim() : ''
          if (!resultRoot) {
            const error = new Error('原始精度数据校验未通过（缺少 rootVersion）')
            error.missingRootVersion = true
            failed.push({ code, error })
            break
          }
          if (resultRoot !== batchRoot) {
            // 根变化必须先用服务端 meta 验证，绝不按响应到达顺序切换 batchRoot。
            const verified = await verifyCandidateRoot(resultRoot)
            if (!verified) {
              failed.push({ code, error: nativeBatchStaleRootError() })
              break
            }
          }
          if (!scopeMatchesNativeResult(result, { year: yearValue, level: levelValue, province: code })) {
            const cs = nativeContractState(nativeContractMeta(result), code)
            throw new Error('原始精度数据校验未通过（' + (cs.ok ? '年度/层级/省码/标识或重复冲突' : cs.note) + '）')
          }
          outcomes.push({ code, result, resultRoot })
          break
        } catch (error) {
          if (isAbortError(error) || signal?.aborted) throw error
          const errorCode = String(error?.code || '')
          if (tries === 0 && (errorCode === 'stale_root_version' || errorCode === 'missing_root_version')) {
            // 真实 api.js 对显式钉住的旧根响应会抛 stale_root_version；先用 meta 刷新服务端
            // 根并清旧缓存，再仅重试一次，仍不按响应顺序猜根。
            let metaRoot = ''
            try {
              metaRoot = await fetchNativeBatchMetaRoot(signal)
            } catch (refreshError) {
              if (isAbortError(refreshError) || signal?.aborted) throw refreshError
              metaRoot = ''
            }
            if (metaRoot) {
              bootNativeRootVersion = metaRoot
              if (metaRoot !== batchRoot) {
                batchRoot = syncNativeProvinceCacheRoot(metaRoot) || metaRoot
              }
            }
            if (batchRoot && batchRoot !== attemptRoot) {
              tries += 1
              continue
            }
          }
          failed.push({ code, error })
          break
        }
      }
    }
  }
  const concurrency = Math.max(1, Math.min(NATIVE_BATCH_CONCURRENCY, codes.length))
  await Promise.all(Array.from({ length: concurrency }, () => worker()))
  // 所有响应验证为同一最终根后再统一提交 results/缓存；旧根缓存命中绝不混入。
  const commitRoot = batchRoot
  if (commitRoot) syncNativeProvinceCacheRoot(commitRoot)
  for (const outcome of outcomes) {
    if (!commitRoot || outcome.resultRoot !== commitRoot) {
      failed.push({ code: outcome.code, error: nativeBatchStaleRootError('原始精度数据校验未通过（根版本不一致）') })
      continue
    }
    nativeProvinceCache.set(`${commitRoot}|${yearValue}|${levelValue}|${outcome.code}`, outcome.result)
    results.push({ code: outcome.code, result: outcome.result })
  }
  while (nativeProvinceCache.size > NATIVE_PROVINCE_CACHE_MAX) {
    const oldest = nativeProvinceCache.keys().next().value
    nativeProvinceCache.delete(oldest)
  }
  results.sort((a, b) => codes.indexOf(a.code) - codes.indexOf(b.code))
  failed.sort((a, b) => codes.indexOf(a.code) - codes.indexOf(b.code))
  return { results, failed }
}

function mergeNativeBatch(results) {
  const featuresById = new Map()
  const warnings = []
  const catalogue = new Set()
  let reviewedOverlay = null
  let precisionNote = ''
  let contract = null
  for (const { result } of results) {
    const meta = nativeContractMeta(result)
    const contractState = nativeContractState(meta, '')
    if (!contractState.ok) throw new Error('原始精度数据校验未通过（' + contractState.note + '）')
    if (!contract) contract = meta
    else if (contract.rootVersion !== meta.rootVersion || contract.scope !== meta.scope || contract.fullCoverage !== meta.fullCoverage || contract.partial !== meta.partial || contract.previewOnly !== meta.previewOnly) {
      throw new Error('原始精度数据校验未通过（根版本/覆盖合同不一致）')
    }
    for (const feature of Array.isArray(result?.features) ? result.features : []) {
      const id = feature && feature.featureId != null ? String(feature.featureId) : ''
      if (!id) throw new Error('原始精度数据缺少要素标识')
      if (featuresById.has(id)) throw new Error('原始精度数据要素标识重复')
      featuresById.set(id, feature)
    }
    if (Array.isArray(result?.catalogueOnlyIds)) {
      for (const id of result.catalogueOnlyIds) if (typeof id === 'string' && id.trim()) catalogue.add(id.trim())
    }
    if (Array.isArray(result?.warnings)) {
      for (const warning of result.warnings) {
        const text = String(warning || '').trim()
        if (text && !warnings.includes(text)) warnings.push(text)
      }
    }
    if (!reviewedOverlay && result?.reviewedOverlay && typeof result.reviewedOverlay === 'object') reviewedOverlay = result.reviewedOverlay
    if (!precisionNote && result?.precisionNote) precisionNote = String(result.precisionNote)
  }
  const chosenContract = contract || { rootVersion: '', scope: '', fullCoverage: null, partial: null, previewOnly: false, coverage: null, overlay: null }
  return {
    features: [...featuresById.values()],
    warnings,
    catalogueOnlyIds: [...catalogue],
    reviewedOverlay,
    precisionNote,
    rootVersion: chosenContract.rootVersion,
    scope: chosenContract.scope,
    fullCoverage: chosenContract.fullCoverage,
    partial: chosenContract.partial,
    previewOnly: chosenContract.previewOnly,
    coverage: chosenContract.coverage,
    overlay: chosenContract.overlay,
    requestedProvince: ''
  }
}

function provinceNameOf(code) {
  const found = (catalog.value?.levels?.province || []).find((item) => String(item?.code || '') === String(code))
  if (found?.name) return String(found.name)
  return knownProvinceNames.value[code] || String(code)
}

function formatProvinceRange(codes) {
  if (!Array.isArray(codes) || !codes.length) return '无'
  return codes.map((code) => `${provinceNameOf(code)}(${code})`).join('、')
}

async function loadNationalDenseNative(yearValue, levelValue, codes, signal) {
  const catalogProvinceCodes = (Array.isArray(catalog.value?.levels?.province) ? catalog.value.levels.province : [])
    .map((item) => String(item?.code || ''))
    .filter((code) => /^\d{6}$/.test(code))
  if (!codes.length) {
    return {
      kind: 'national-dense',
      scopeLimited: true,
      features: [],
      precision: 'unavailable',
      precisionMessage: `全国地级/县级原始精度范围过大，请选择省份或放大到可见省后查看；已加载范围：无；未加载：${formatProvinceRange(catalogProvinceCodes)}`,
      loadedCodes: [],
      unloadedCodes: catalogProvinceCodes
    }
  }
  const batch = await fetchNativeProvinceBatch(yearValue, levelValue, codes, signal)
  const loadedCodes = batch.results.map((item) => item.code)
  const failedCodes = batch.failed.map((item) => item.code)
  const loadedSet = new Set(loadedCodes)
  const unloadedCodes = catalogProvinceCodes.length
    ? catalogProvinceCodes.filter((code) => !loadedSet.has(code))
    : failedCodes.slice()
  if (!batch.results.length) {
    logLoadFailure('全国地级/县级原始精度全部未能加载', { unloadedCodes, failed: batch.failed.map((item) => ({ code: item.code, error: item.error?.message || String(item.error || '') })) })
    return {
      kind: 'national-dense',
      features: [],
      precision: 'unavailable',
      precisionMessage: LOAD_FAILED_HINT,
      loadedCodes: [],
      unloadedCodes
    }
  }
  if (failedCodes.length) {
    logLoadFailure('部分省级原始精度未能加载', batch.failed.map((item) => ({ code: item.code, error: item.error?.message || String(item.error || '') })))
  }
  const failedNote = failedCodes.length
    ? `，未能加载：${formatProvinceRange(failedCodes)}`
    : ''
  const merged = mergeNativeBatch(batch.results)
  const fullyLoaded = failedCodes.length === 0 && catalogProvinceCodes.length > 0 && unloadedCodes.length === 0
  return {
    kind: 'national-dense',
    features: merged.features,
    precision: fullyLoaded ? 'native' : 'partial',
    precisionMessage: `已加载范围：${formatProvinceRange(loadedCodes)}，未加载：${formatProvinceRange(unloadedCodes)}${failedNote}`,
    nativeNote: publicWarnings(merged.warnings).join('；'),
    catalogueOnlyIds: merged.catalogueOnlyIds,
    reviewedOverlay: merged.reviewedOverlay,
    loadedCodes,
    unloadedCodes,
    rootVersion: merged.rootVersion,
    scope: merged.scope,
    fullCoverage: merged.fullCoverage,
    partial: merged.partial,
    previewOnly: merged.previewOnly,
    coverage: merged.coverage,
    overlay: merged.overlay,
    requestedProvince: ''
  }
}

function mergeNativeFeatures(result, { kind = 'feature', targetFeatureId = '' } = {}) {
  let list = Array.isArray(result?.features) ? result.features : []
  if (!list.length) {
    // 无目标 featureId 的合法空范围是成功结果：不改动几何；若当前范围本无要素，
    // 保留 native 精度状态让 emptyState 呈现“暂无数据”，而不是误报为空/失败。
    if (targetFeatureId) throw new Error('原始精度数据为空')
    const scope = currentScope()
    const nationalDense = scope.province === 'all' && scope.level !== 'province'
    if (!features.value.length && !nationalDense) {
      clearOverviewMeta()
      precision.value = 'native'
      precisionMessage.value = ''
      precisionPartialKind.value = ''
    }
    return
  }
  if (kind === 'feature' && targetFeatureId) {
    // 单区补载必须能关联到所选区划，避免把不匹配的要素错误归并
    const requested = list.find((feature) => feature.featureId === targetFeatureId)
    if (!requested) throw new Error('原始精度返回的要素与所选区划不匹配')
    list = [requested]
  }
  const incoming = new Map(list.map((feature) => [feature.featureId, feature]))
  const next = []
  const seen = new Set()
  for (const existing of features.value) {
    if (seen.has(existing.featureId)) continue
    seen.add(existing.featureId)
    const replacement = incoming.get(existing.featureId)
    if (replacement) {
      next.push(replacement)
      incoming.delete(existing.featureId)
    } else {
      next.push(existing)
    }
  }
  // 原始精度全量可能包含此前帧缺失的真实行政区，不能只做 map 替换而漏掉
  for (const [id, feature] of incoming) {
    if (seen.has(id)) continue
    next.push(feature)
    seen.add(id)
  }
  features.value = next
  const nextIds = new Set(next.map((feature) => feature.featureId))
  const nativeSet = new Set(nativeFeatureIds.value)
  for (const feature of list) {
    if (nextIds.has(feature.featureId)) nativeSet.add(feature.featureId)
  }
  nativeFeatureIds.value = nativeSet
  // 原始坐标替换只更新几何，保留当前选区与仍然存在的悬浮要素
  if (hoverId.value && !nextIds.has(hoverId.value)) hoverId.value = ''
  const scope = currentScope()
  const nationalDense = scope.province === 'all' && scope.level !== 'province'
  const allNative = !nationalDense && next.length > 0 && next.every((feature) => nativeSet.has(feature.featureId))
  if (allNative) {
    clearOverviewMeta()
    precision.value = 'native'
    precisionMessage.value = ''
    precisionPartialKind.value = ''
  } else {
    clearOverviewMeta()
    precision.value = 'mixed'
    precisionMessage.value = ''
    precisionPartialKind.value = nationalDense ? (kind === 'feature' ? 'feature' : 'visible-provinces') : kind
  }
}

function requestSupplement({ provinceCode, featureId: targetFeatureId = '', kind = 'feature', reason = '', select = '', focus = false } = {}, { force = false } = {}) {
  if (playing.value) return false
  const scope = currentScope()
  const safeTargetId = String(targetFeatureId || '').trim()
  if (!scope.year || featuresKey.value !== scope.key || (!features.value.length && !safeTargetId)) return false
  if (precision.value === 'native' && !safeTargetId) return false
  const pv = scope.level === 'province'
    ? (scope.province !== 'all'
        ? scope.province
        : (/^\d{6}$/.test(String(provinceCode || '')) ? String(provinceCode) : 'all'))
    : String(provinceCode || '')
  if (scope.level !== 'province' && !/^\d{6}$/.test(pv)) {
    markUnavailable('无法确定所属省级代码，无法加载原始精度')
    return false
  }
  const key = `${scope.key}|${pv}|${safeTargetId || '*'}`
  const requestViewportSeq = viewportSeq
  if (!force && supplementLoading.value && supplementActiveKey === key) return false
  if (!force && supplementDoneKeys.has(key)) return false

  supplementSeq += 1
  const seq = supplementSeq
  supplementCtrl?.abort()
  const controller = new AbortController()
  supplementCtrl = controller
  supplementActiveKey = key
  supplementLoading.value = true
  // 发起重试/升级即清除上一次的失败标记；后续成功或再次失败会重新置位。
  overviewUpgradeFailed.value = false
  const requestScopeKey = scope.key

  const params = { year: scope.year, level: scope.level, province: pv }
  if (safeTargetId) params.featureId = safeTargetId
  fetchNativeFeatures(params, controller.signal)
    .then((result) => {
      if (seq !== supplementSeq) return
      if (currentScope().key !== requestScopeKey || featuresKey.value !== requestScopeKey) return
      if (reason === 'viewport' && requestViewportSeq !== viewportSeq) return
      // 严格校验原图接口返回：缺 precision / 覆盖合同无效 / 范围错 / 重复冲突都不能冒充原图
      const contractMeta = nativeContractMeta(result)
      const resultContract = nativeContractState(contractMeta, pv, scope.year, scope.level)
      if (!scopeMatchesNativeResult(result, { year: scope.year, level: scope.level, province: pv }, safeTargetId)) {
        if (!resultContract.ok) {
          const contractError = new Error(resultContract.note || '原始精度数据校验未通过')
          contractError.contractState = resultContract.state
          throw contractError
        }
        throw new Error('原始精度数据校验未通过（年度/层级/省码/标识或重复冲突）')
      }
      nativeContract.value = contractMeta
      nativeContractRequested.value = pv
      nativeContractStateName.value = resultContract.state
      nativeContractNote.value = resultContract.note || ''
      nativeNote.value = publicWarnings(result.warnings).join('；')
      reviewedOverlay.value = result.reviewedOverlay && typeof result.reviewedOverlay === 'object'
        ? result.reviewedOverlay
        : null
      if (Array.isArray(result.catalogueOnlyIds) && result.catalogueOnlyIds.length) {
        const nextCatalogue = new Set(catalogueOnlyIds.value)
        for (const id of result.catalogueOnlyIds) {
          if (typeof id === 'string' && id.trim()) nextCatalogue.add(id.trim())
        }
        catalogueOnlyIds.value = nextCatalogue
      }
      mergeNativeFeatures(result, { kind, targetFeatureId: safeTargetId })
      supplementDoneKeys.add(key)
      if (safeTargetId && locatingFeatureId === safeTargetId) locatingFeatureId = ''
      if (select && String(select) === safeTargetId) {
        const merged = features.value.find((item) => item.featureId === safeTargetId)
        if (merged && isSelectableFeature(merged)) {
          featureId.value = safeTargetId
          rememberProvinceSelection(merged)
          if (focus && !catalogueOnlyIds.value.has(safeTargetId)) focusSelection(safeTargetId)
        } else if (merged) {
          // 仅填色辅助载体不进入选择/详情/编辑；清除深链或延迟定位中的 featureId
          if (featureId.value === safeTargetId) featureId.value = ''
          if (pendingFeatureId === safeTargetId) pendingFeatureId = ''
          pendingFocus = false
          syncUrl()
        }
      }
    })
    .catch((error) => {
      if (isAbortError(error) || seq !== supplementSeq) return
      // 失败不写入 doneKeys，允许缩放、暂停、重新选择或重试再次发起
      nativeNote.value = ''
      if (locatingFeatureId === safeTargetId) {
        locatingFeatureId = ''
        if (featureId.value === safeTargetId && !features.value.some((item) => item.featureId === safeTargetId)) {
          featureId.value = ''
        }
      }
      logLoadFailure('原始精度补充加载失败', error)
      const contractAll = isPartialNationwideError(error) || error?.contractState === 'partial_unavailable'
      // 概览底图升级失败时保留已绘制的概览帧，不清空地图、不误报整幅不可用：
      // 置 overviewUpgradeFailed 显示明确的失败态与“重试”入口，避免说明长期停
      // 在“正在加载原始精度…”；重试复用同一 native 加载路径（不重建概览）。
      if (precision.value === 'overview' && overviewMeta.value && features.value.length) {
        precision.value = 'overview'
        precisionPartialKind.value = ''
        overviewUpgradeFailed.value = true
        precisionMessage.value = contractAll
          ? PARTIAL_COVERAGE_NOTE
          : '已放大，原始精度暂时未能加载，可点“重试”或缩小查看'
        return
      }
      if (contractAll) {
        markUnavailable(PARTIAL_COVERAGE_NOTE, 'partial_unavailable')
      } else {
        markUnavailable(LOAD_FAILED_HINT)
      }
    })
    .finally(() => {
      if (seq !== supplementSeq) return
      if (locatingFeatureId === safeTargetId) locatingFeatureId = ''
      supplementCtrl = null
      supplementActiveKey = ''
      supplementLoading.value = false
    })
  return true
}

function scheduleSelectedNative(feature = selected.value, { force = false } = {}) {
  if (playing.value || !feature) return false
  const scope = currentScope()
  if (!scope.year || featuresKey.value !== scope.key) return false
  if (isNativeForFeature(feature.featureId)) return false
  return requestSupplement(
    { provinceCode: featureNativeProvince(feature), featureId: feature.featureId, kind: 'feature', reason: 'feature' },
    { force }
  )
}

function maybeUpgradeNative(reason = 'auto', { force = false } = {}) {
  if (playing.value) return
  const scope = currentScope()
  if (!scope.year || featuresKey.value !== scope.key || !features.value.length) return
  if (precision.value === 'native') return
  if (scope.province === 'all' && scope.level !== 'province' && (precisionPartialKind.value === 'visible-provinces' || precisionPartialKind.value === 'feature')) return
  const current = selected.value
  if (featureId.value && current && !isNativeForFeature(current.featureId)) {
    scheduleSelectedNative(current, { force })
    return
  }
  // 概览底图只在“已放大到可见范围”时升级为 native；全国全图时继续用概览，
  // 避免每次 Fit 都拉全国原精度。
  if (precision.value === 'overview' && !isViewportFocused()) return
  if (scope.province !== 'all') {
    if (scope.level !== 'province') {
      requestSupplement({ provinceCode: scope.province, featureId: '', kind: 'province', reason }, { force })
    }
    return
  }
  if (scope.level === 'province') {
    // 省级接口支持 province=all
    requestSupplement({ provinceCode: 'all', featureId: '', kind: 'province', reason }, { force })
    return
  }
  // 全国地县不能整国请求；仅按选区/当前可见省（不再用与视野无关的 dominant 省）
  if (reason === 'viewport' && !isViewportFocused()) return
  const provinceCodes = resolveNationalDenseProvinces()
  if (!provinceCodes.length) {
    if (reason === 'pause' || reason === 'locate' || reason === 'retry') markUnavailable('全国地级/县级原始精度范围过大，请选择省份或放大到可见省后查看')
    return
  }
  requestSupplement({ provinceCode: provinceCodes[0], featureId: '', kind: 'province', reason }, { force })
}

function onViewportChange(event) {
  if (!event || typeof event !== 'object') return
  if (Array.isArray(event.bbox) && event.bbox.length === 4) {
    const next = event.bbox.map(Number)
    if (next.every(Number.isFinite)) viewport.bbox = next
  }
  const zoom = Number(event.zoom)
  if (Number.isFinite(zoom)) viewport.zoom = zoom
  // 视野/缩放每次变化都推进序号，异步返回的旧原图结果不得覆盖新视野
  viewportSeq += 1
  if (playing.value) return
  const scope = currentScope()
  if (!scope.year) return
  // 在途首批（featuresKey 尚空）也必须响应视野：用 inflightKey/featuresKey 的 scope key 判定
  const activeScopeKey = inflightKey || featuresKey.value
  if (activeScopeKey !== scope.key) return
  if (scope.province !== 'all' || scope.level === 'province') {
    if (precision.value === 'native') return
    if (!isViewportFocused()) return
    maybeUpgradeNative('viewport')
    return
  }
  // 全国地级/县级：Fit 触发的视野变化不反向触发加载，避免异步 catalog/Fit 循环
  if (viewFitKey.value || catalogLoading.value) return
  const codes = resolveNationalDenseProvinces()
  const nextKey = nationalDenseRequestKey(scope, codes)
  if (nextKey === nationalDenseTargetKey) return
  if (nextKey === inflightTargetKey && featuresLoading.value) return
  // 在途/同年重试：目标键变化时由 loadFeatures 取消旧批次并清旧帧；缩回全国无目标也切到范围过大状态
  loadFeatures({ force: true })
}

/* ---------- 数据加载 ---------- */

// 记住用户明确选中的省份（地图点击、检索、下拉选择、URL 初始参数），
// 避免切换层级或年份时被回退逻辑覆盖成默认省份（如北京）。
function rememberProvinceSelection(feature) {
  if (!feature || feature.level !== 'province') return
  const raw = String(feature.code || feature.provinceCode || '')
  const code = /^\d{6}$/.test(raw) ? raw : ''
  // 全国省级 all 视图内点选/检索省级要素只做选中与聚焦，不把查询 scope/URL 偷偷改成单省
  if (level.value === 'province' && !/^\d{6}$/.test(String(province.value || ''))) {
    if (code) lastProvince.value = code
    return
  }
  province.value = code
  lastProvince.value = code
}

function repairProvince() {
  if (level.value === 'province') return
  // 全国与任何合法省码都必须原样保留；即使该年该省没有数据也保持省码并显示 0，
  // 不能根据目录/数量把用户选择悄悄改成其他省份（例如北京）。
  if (province.value === 'all' || /^\d{6}$/.test(province.value)) return
  if (lastProvince.value === 'all' || /^\d{6}$/.test(lastProvince.value)) {
    province.value = lastProvince.value
  } else {
    province.value = 'all'
  }
}

async function focusSelection(id) {
  const key = featuresKey.value
  // MapCanvas 在更新边界后也会安排一次 nextTick 全图适配。
  await nextTick()
  await nextTick()
  if (featureId.value === id && featuresKey.value === key) mapRef.value?.focusOn(id)
}

function isRosterOnlyItem(item) {
  if (!item) return false
  if (item.catalogueOnly === true || item.catalogOnly === true) return true
  // SQL 无面（hasGeometry=false）不等同 P0/仅名录；P0 只按显式标注识别
  return /catalog_only|catalogue_only|catalog-only|catalogue-only|p0|仅名录/i.test(`${item.referenceLabel || ''} ${item.sourceClass || ''}`)
}

let locatingFeatureId = ''

function resolvePendingSelection() {
  if (!pendingFeatureId) return
  const wanted = pendingFeatureId
  const shouldFocus = pendingFocus
  pendingFeatureId = ''
  pendingFocus = false
  const match = visibleFeatures.value.find((item) => item.featureId === wanted)
  if (match && !isSelectableFeature(match)) {
    pendingFeatureId = ''
    pendingFocus = false
    if (featureId.value === wanted) featureId.value = ''
    syncUrl()
    return
  }
  if (match) {
    featureId.value = wanted
    rememberProvinceSelection(match)
    // 仅名录条目只定位名录与属性，不把待核边界当作真实边界自动聚焦
    if (shouldFocus && !catalogueOnlyIds.value.has(wanted)) focusSelection(wanted)
    scheduleSelectedNative(match)
    return
  }
  const scope = currentScope()
  const pv = scope.province
  const canLocate = Boolean(scope.year) && featuresKey.value === scope.key &&
    (scope.level === 'province' || /^\d{6}$/.test(String(pv)))
  if (canLocate) {
    locatingFeatureId = wanted
    const started = requestSupplement(
      { provinceCode: pv, featureId: wanted, kind: 'feature', reason: 'locate', select: wanted, focus: shouldFocus },
      { force: true }
    )
    if (started) return
    locatingFeatureId = ''
  }
  // 深链：全国地级/县级无省码。已核公开接口无精确 ID→省元数据入口（lookup_feature 仅内部函数），
  // 按约束不取全国 overview、不猜省；保留 featureId 并给出清晰省份提示，不静默清空。
  if (Boolean(scope.year) && featuresKey.value === scope.key && scope.level !== 'province' && pv === 'all') {
    locatingFeatureId = wanted
    precision.value = 'unavailable'
    precisionMessage.value = '未指定省份，无法定位所选地区；请选择省份或通过快速查找重新选择该要素'
    return
  }
  if (featureId.value === wanted) featureId.value = ''
}

async function loadReviews(y) {
  const seq = ++reviewSeq
  reviewCtrl?.abort()
  reviewCtrl = new AbortController()
  reviewsLoading.value = true
  reviewsError.value = ''
  try {
    const list = await fetchReviews(y, reviewCtrl.signal)
    if (seq !== reviewSeq || unmounted) return
    reviews.value = list
    if (!list.length) showRevisions.value = false
  } catch (error) {
    if (isAbortError(error) || seq !== reviewSeq || unmounted) return
    reviewsError.value = publicFailureText(error, '协作修订数据暂不可用')
    showRevisions.value = false
  } finally {
    if (seq === reviewSeq) reviewsLoading.value = false
  }
}

function notifyFirstGeometry() {
  if (firstGeometryNotified || unmounted) return
  firstGeometryNotified = true
  if (typeof window !== 'undefined' && typeof CustomEvent === 'function' && typeof window.dispatchEvent === 'function') {
    window.dispatchEvent(new CustomEvent('ctamap:first-geometry'))
  }
}

function notifyAuxReady(y) {
  const fn = pendingAuxLoads
  if (!fn) return
  if (unmounted || Number(year.value) !== Number(y)) return
  pendingAuxLoads = null
  fn()
}

function scheduleDeferredReviews(y) {
  if (unmounted) return
  const target = Number(y)
  const token = ++reviewDeferToken
  if (reviewDeferTimer) clearTimeout(reviewDeferTimer)
  reviewDeferTimer = setTimeout(() => {
    reviewDeferTimer = null
    if (unmounted || token !== reviewDeferToken || Number(year.value) !== target) return
    loadReviews(target)
  }, 60)
}

function cancelFeatureLoad() {
  featureSeq++
  locateSeq += 1
  featureCtrl?.abort()
  featureCtrl = null
  inflightKey = ''
  inflightTargetKey = ''
  featuresLoading.value = false
  cancelSupplement()
}

async function loadFeatures({ force = false } = {}) {
  if (unmounted) return
  const y = year.value
  const lv = level.value
  let pv = lv === 'province'
    ? (/^\d{6}$/.test(String(province.value || '')) ? String(province.value) : 'all')
    : province.value
  if (lv !== 'province' && pv !== 'all' && !/^\d{6}$/.test(pv)) pv = 'all'
  if (!y) return
  const key = `${y}|${lv}|${pv}`
  const nationalProvince = lv === 'province' && pv === 'all'
  const nationalDense = lv !== 'province' && pv === 'all'
  const targetCodes = nationalDense ? resolveNationalDenseProvinces() : []
  const requestTargetKey = nationalDense
    ? nationalDenseRequestKey({ year: y, level: lv, province: pv }, targetCodes)
    : key
  if (!force && requestTargetKey === featuresTargetKey && !featuresError.value) return
  if (!force && requestTargetKey === inflightTargetKey && featuresLoading.value) return
  // 同 scope 重载时记录已提交根版本：仅在 root 未变时保留用户对仅名录参考的显式选择；
  // 换年/换 scope/reset 仍由既有 resetNativeState 清为默认隐藏。
  const priorNativeRoot = (requestTargetKey === featuresTargetKey
    && nativeContract.value && typeof nativeContract.value.rootVersion === 'string')
    ? nativeContract.value.rootVersion
    : ''
  let catalogueReferenceRoot = priorNativeRoot

  const seq = ++featureSeq
  locateSeq += 1
  featureCtrl?.abort()
  featureCtrl = new AbortController()
  inflightKey = key
  inflightTargetKey = requestTargetKey
  if (nationalDense) nationalDenseTargetKey = requestTargetKey
  featuresLoading.value = true
  featuresError.value = ''
  cancelSupplement()
  // 目标范围/年份/可见省集合变化即清空旧帧，避免把旧年度、旧精度或旧可见省几何画在新状态下
  if (requestTargetKey !== featuresTargetKey) {
    features.value = []
    featuresKey.value = ''
    featuresTargetKey = ''
    resetNativeState()
    precision.value = 'loading'
    precisionMessage.value = '原始精度加载中…'
  }

  // 全国（province=all）：先读静态概览 /overview/{year}/{level}.json 立即出图；
  // 概览缺省才回退原 native 路径。放大/选省后由 maybeUpgradeNative 等替换为精确几何。
  // 单省仍直接 native（明确省份即需精确边界，不预取概览）。
  // 全国省级 all 流式响应：每个已逐要素校验且合同/版本/范围一致的批次先画，
  // 最终仍由下方完整结果校验与 resetNativeState 提交；过期请求由 seq/abort 丢弃。
  const progressiveNative = (partial) => {
    if (seq !== featureSeq) return
    if (requestTargetKey !== inflightTargetKey) return
    if (!partial || normalizePrecision(partial.precision) !== 'native') return
    if (!Array.isArray(partial.catalogueOnlyIds)) return
    const partialMeta = nativeContractMeta(partial)
    const partialContract = nativeContractState(partialMeta, pv, y, lv)
    if (!partialContract.ok
      || !scopeMatchesNativeResult(partial, { year: y, level: lv, province: pv })) return
    const partialRoot = typeof partialMeta.rootVersion === 'string' ? partialMeta.rootVersion : ''
    if (partialRoot) {
      if (!catalogueReferenceRoot) {
        catalogueReferenceRoot = partialRoot
      } else if (catalogueReferenceRoot !== partialRoot) {
        // 同 scope 重载跨 root：沿用旧 reset 语义，先关闭旧 root 上的勾选；
        // 之后用户若在新 root 上再次显式勾选则按新 root 保留。
        if (showCatalogueReference.value) showCatalogueReference.value = false
        catalogueReferenceRoot = partialRoot
      }
    }
    clearOverviewMeta()
    precision.value = 'native'
    precisionMessage.value = ''
    precisionPartialKind.value = ''
    // 不覆盖用户在同一 scope/root 期间对“查看仅名录原始参考”的实际勾选。
    catalogueOnlyIds.value = new Set(partial.catalogueOnlyIds.filter(
      (id) => typeof id === 'string' && id.trim()
    ))
    nativeContract.value = partialMeta
    nativeContractRequested.value = pv
    nativeContractStateName.value = partialContract.state
    nativeContractNote.value = partialContract.note || ''
    nativeNote.value = publicWarnings(partial.warnings).join('；')
    nativeFeatureIds.value = new Set(partial.features.map((item) => item.featureId))
    features.value = partial.features
    if (partial.features.length) {
      notifyFirstGeometry()
      notifyAuxReady(y)
    }
  }
  let loader
  if (pv !== 'all') {
    loader = fetchNativeFeatures(
      { year: y, level: lv, province: pv, onProgress: nationalProvince ? progressiveNative : null },
      featureCtrl.signal
    )
  } else {
    const nativeLoader = nationalProvince
      ? () => fetchNativeFeatures(
          { year: y, level: 'province', province: 'all', onProgress: progressiveNative },
          featureCtrl.signal
        )
      : () => loadNationalDenseNative(y, lv, targetCodes, featureCtrl.signal)
    // 仅“全国低缩放且无省聚焦/选区”用静态概览；放大（zoom≥1.25）或已选要素直接走 native，
    // 避免概览帧刚提交就被升级请求覆盖。概览缺失由 nativeLoader 兜底；
    // 测试环境未注入 fetchOverview 时同样直接走 nativeLoader，保持既有行为。
    const wantOverview = typeof fetchOverview === 'function'
      && !isViewportFocused()
      && !featureId.value
      && !pendingFeatureId
      && targetCodes.length === 0
    loader = wantOverview
      ? loadNationwideOverviewFirst(y, lv, { nativeLoader, signal: featureCtrl.signal })
      : nativeLoader()
  }

  try {
    // 地级->县级下钻：在提交县区要素前先核对同年真实父级与公开父属关系，
    // 渐进加载/关系未就绪期间不按代码前缀猜测，也不误筛掉省内真实县。
    if (drillParent.value && drillParent.value.level === 'prefecture' && lv === 'county') {
      await ensureDrillParentFeature(y)
      if (seq !== featureSeq) return
      await ensureDrillRelation(y, pv)
      if (seq !== featureSeq) return
    }
    const result = await loader
    if (seq !== featureSeq) return
    // 目标键保护：在途期间可见省集合/范围已变化时，迟到结果不得提交
    if (requestTargetKey !== inflightTargetKey) return
    if (nationalDense && requestTargetKey !== nationalDenseTargetKey) return
    const nationalDenseResult = result?.kind === 'national-dense'
    const overviewResult = result?.kind === 'overview'
    const rawPrecision = normalizePrecision(result?.precision)
    const contractMeta = nativeContractMeta(result)
    const resultContract = nativeContractState(contractMeta, nationalDenseResult || overviewResult ? '' : pv, y, lv)
    // 只有明确返回 native 且覆盖合同/范围/年度/层级/标识/重复冲突全部吻合才标记原图
    const resultIsNative = !nationalDenseResult && !overviewResult && rawPrecision === 'native' && resultContract.ok &&
      scopeMatchesNativeResult(result, { year: y, level: lv, province: pv })
    const acceptOverview = overviewResult && Array.isArray(result?.features) && result.features.length > 0
    const acceptFeatures = acceptOverview || resultIsNative || (nationalDenseResult && (result?.precision === 'partial' || result?.precision === 'native') && resultContract.ok)
    features.value = acceptFeatures && Array.isArray(result?.features) ? result.features : []
    featuresKey.value = key
    inflightKey = ''
    if (inflightTargetKey === requestTargetKey) inflightTargetKey = ''
    featuresTargetKey = requestTargetKey
    const keepCatalogueReference = showCatalogueReference.value
    resetNativeState()
    reviewedOverlay.value = result?.reviewedOverlay && typeof result.reviewedOverlay === 'object'
      ? result.reviewedOverlay
      : null
    catalogueOnlyIds.value = new Set(
      Array.isArray(result?.catalogueOnlyIds)
        ? result.catalogueOnlyIds.filter((id) => typeof id === 'string' && id.trim())
        : []
    )
    showCatalogueReference.value = keepCatalogueReference
      && acceptFeatures
      && catalogueOnlyIds.value.size > 0
      && (!catalogueReferenceRoot || catalogueReferenceRoot === contractMeta.rootVersion)
    if (overviewResult && acceptOverview) {
      // 概览底图：只展示、明确标注“概览”，不进入 native 集合；不用于导出/提交。
      overviewMeta.value = { year: y, level: lv, featureCount: features.value.length }
      nativeFeatureIds.value = new Set()
      nativeContract.value = null
      nativeContractRequested.value = ''
      nativeContractStateName.value = ''
      nativeContractNote.value = ''
      precision.value = 'overview'
      precisionMessage.value = ''
      precisionPartialKind.value = ''
      nativeNote.value = ''
    } else if (nationalDenseResult) {
      if (result.scopeLimited) {
        precision.value = 'unavailable'
        precisionPartialKind.value = ''
        nativeContractStateName.value = ''
        nativeContractNote.value = ''
        precisionMessage.value = result.precisionMessage || '全国地级/县级原始精度范围过大，请选择省份或放大到可见省后查看'
        nativeNote.value = ''
      } else if (resultContract.ok && (result.precision === 'partial' || result.precision === 'native')) {
        clearOverviewMeta()
        nativeFeatureIds.value = new Set(features.value.map((item) => item.featureId))
        nativeContract.value = contractMeta
        nativeContractRequested.value = ''
        nativeContractStateName.value = resultContract.state
        nativeContractNote.value = resultContract.note || ''
        precision.value = result.precision === 'native' ? 'native' : 'mixed'
        precisionPartialKind.value = result.precision === 'native' ? '' : 'visible-provinces'
        precisionMessage.value = result.precisionMessage || ''
        nativeNote.value = result.nativeNote || ''
      } else {
        if (!resultContract.ok) logLoadFailure('全国原始精度覆盖合同校验未通过', { resultContract, contractMeta })
        precision.value = 'unavailable'
        precisionPartialKind.value = ''
        nativeContractStateName.value = resultContract.state === 'partial_unavailable' ? 'partial_unavailable' : ''
        precisionMessage.value = (!resultContract.ok && contractMeta.rootVersion && resultContract.state === 'partial_unavailable')
          ? resultContract.note
          : (result.precisionMessage || LOAD_FAILED_HINT)
        nativeNote.value = ''
      }
    } else if (resultIsNative) {
      // 概览元数据只描述概览帧：切换到 native 场景时必须清空，避免中间态串入导出/审查。
      clearOverviewMeta()
      nativeFeatureIds.value = new Set(features.value.map((item) => item.featureId))
      nativeContract.value = contractMeta
      nativeContractRequested.value = pv
      nativeContractStateName.value = resultContract.state
      nativeContractNote.value = resultContract.note || ''
      precision.value = 'native'
      precisionMessage.value = ''
      precisionPartialKind.value = ''
      nativeNote.value = publicWarnings(result?.warnings).join('；')
    } else if (pv !== 'all') {
      if (!resultContract.ok) logLoadFailure('原始精度覆盖合同校验未通过', { resultContract, contractMeta })
      else logLoadFailure('原始精度响应未通过校验', { rawPrecision, scope: { year: y, level: lv, province: pv } })
      precision.value = 'unavailable'
      nativeContractStateName.value = resultContract.state === 'partial_unavailable' ? 'partial_unavailable' : ''
      precisionMessage.value = (!resultContract.ok && resultContract.note && resultContract.state === 'partial_unavailable')
        ? resultContract.note
        : LOAD_FAILED_HINT
      precisionPartialKind.value = ''
    } else {
      precision.value = 'unavailable'
      precisionMessage.value = '当前范围未加载原始精度，不使用概览替代'
      precisionPartialKind.value = ''
    }
    if (hoverId.value && !visibleFeatures.value.some((item) => item.featureId === hoverId.value)) {
      hoverId.value = ''
    }
    const drillScope = drillParent.value
      ? `|drill:${drillParent.value.level}:${drillParent.value.featureId}:${drillParent.value.year ?? ''}`
      : ''
    const scope = `${lv}|${pv}${drillScope}`
    if (!nationalDense && scope !== lastFitScope) {
      lastFitScope = scope
      fitToken += 1
      const token = `${scope}|${fitToken}`
      viewFitKey.value = token
      if (fitResetTimer) clearTimeout(fitResetTimer)
      fitResetTimer = setTimeout(() => {
        fitResetTimer = null
        if (viewFitKey.value === token) viewFitKey.value = ''
      }, 80)
    }
    resolvePendingSelection()
    if (
      featureId.value &&
      locatingFeatureId !== featureId.value &&
      !visibleFeatures.value.some((item) => item.featureId === featureId.value) &&
      !nationalDense
    ) {
      featureId.value = ''
    }
    // 全国省级/全国地县批量/单省路径已直接请求几何；仅非全国范围且缺原生时补载
    if (!nationalDense && precision.value !== 'native' && !playing.value) {
      if (featureId.value) {
        const chosen = selected.value
        if (chosen && !isNativeForFeature(chosen.featureId)) scheduleSelectedNative(chosen)
      } else if (isViewportFocused()) {
        maybeUpgradeNative('viewport')
      }
    }
    if (features.value.length) notifyFirstGeometry()
    notifyAuxReady(y)
    syncUrl()
  } catch (error) {
    if (isAbortError(error) || seq !== featureSeq) return
    logLoadFailure('地图要素加载失败', error)
    inflightKey = ''
    if (inflightTargetKey === requestTargetKey) inflightTargetKey = ''
    featuresTargetKey = requestTargetKey
    // 失败时不得把旧年度/旧精度帧继续画在当前年度下
    features.value = []
    featuresKey.value = key
    resetNativeState()
    const partialAll = isPartialNationwideError(error)
    const unavailable = !partialAll && isUnavailableNativeError(error)
    // 仅明确 unavailable/404 视为当前数据不可用；corrupt 与其它真实错误原样保留为加载失败
    featuresError.value = (unavailable || partialAll) ? '' : publicFailureText(error, LOAD_FAILED_TITLE)
    precision.value = 'unavailable'
    if (partialAll) {
      nativeContractStateName.value = 'partial_unavailable'
      precisionMessage.value = PARTIAL_COVERAGE_NOTE
    } else if (unavailable) {
      nativeContractStateName.value = ''
      precisionMessage.value = LOAD_FAILED_HINT
    } else {
      precisionMessage.value = LOAD_FAILED_HINT
    }
    notifyAuxReady(y)
    stopPlay()
  } finally {
    if (seq === featureSeq) featuresLoading.value = false
  }
}

function loadCatalog(y, { forceFeatures = false } = {}) {
  currentCatalogLoad = runLoadCatalog(y, { forceFeatures })
  return currentCatalogLoad
}

async function runLoadCatalog(y, { forceFeatures = false } = {}) {
  if (!y || unmounted) return
  const seq = ++catalogSeq
  catalogCtrl?.abort()
  catalogCtrl = new AbortController()
  catalogLoading.value = true
  catalogError.value = ''
  // 保留上一帧 catalog/features，等新目录与要素都就绪后一次性替换；
  // 等待期间只显示顶部轻量进度条，不清空地图，避免播放闪烁/白屏。
  cancelFeatureLoad()
  featuresError.value = ''
  if (reviewDeferTimer) {
    clearTimeout(reviewDeferTimer)
    reviewDeferTimer = null
  }
  reviewDeferToken += 1
  reviewCtrl?.abort()
  reviewSeq += 1
  reviewsLoading.value = false
  reviewsError.value = ''
  const earlyYear = year.value
  const earlyLevel = level.value
  const earlyProvince = province.value
  const initialPv = earlyLevel === 'province'
    ? (/^\d{6}$/.test(String(earlyProvince || '')) ? String(earlyProvince) : 'all')
    : earlyProvince
  // 全国地级/县级（province=all）依赖目录 bbox 决定可见省批量；其余 scope 可立即
  // 并行请求几何，不必等目录返回后再进入 loadFeatures。
  const needsCatalogForFeatures = earlyLevel !== 'province' && initialPv === 'all'
  // 计数与协作修订都不是首个合法几何的前置条件：等首个有效几何出现后再生效，
  // 避免与目录/几何的首屏请求争抢连接；旧目录/年份仍按信号与序号丢弃。
  pendingAuxLoads = () => {
    if (unmounted) return
    loadNativeLevelCounts(y, catalogCtrl.signal)
    scheduleDeferredReviews(y)
  }
  const earlyFeatures = needsCatalogForFeatures ? null : loadFeatures({ force: forceFeatures })
  try {
    const data = await fetchCatalog(y, catalogCtrl.signal)
    if (seq !== catalogSeq) return
    rememberCatalogProvinceNames(data)
    catalog.value = data
    repairProvince()
    syncUrl()
    if (earlyFeatures) {
      await earlyFeatures
      if (seq !== catalogSeq) return
    }
    const scopeChanged = year.value !== earlyYear || level.value !== earlyLevel || province.value !== earlyProvince
    if (!earlyFeatures || scopeChanged) await loadFeatures({ force: forceFeatures })
  } catch (error) {
    if (isAbortError(error) || seq !== catalogSeq) return
    logLoadFailure('地图目录加载失败', error)
    catalogError.value = CATALOG_LOAD_FAILED_TEXT
    // 目录首次失败不得沿用上一年度目录/几何：目录年份不符即作废，旧年帧交给 loadFeatures 清空
    if (catalog.value && Number(catalog.value.year) !== Number(y)) catalog.value = null
    if (features.value.length && String(featuresKey.value).split('|')[0] !== String(y)) {
      features.value = []
      featuresKey.value = ''
      resetNativeState()
    }
    // 目录不可用时仍尝试当前范围可独立加载的原始精度（单省/全国省级；失败则明确不可用）
    if (earlyFeatures) {
      await earlyFeatures.catch(() => {})
      if (seq !== catalogSeq) return
    }
    const scopeChanged = year.value !== earlyYear || level.value !== earlyLevel || province.value !== earlyProvince
    if (!earlyFeatures || scopeChanged) await loadFeatures({ force: true }).catch(() => {})
    if (seq !== catalogSeq) return
    if (!features.value.length && precision.value === 'unavailable' && !precisionMessage.value) {
      precisionMessage.value = catalogError.value
    }
    stopPlay()
  } finally {
    if (seq === catalogSeq && !unmounted) notifyAuxReady(y)
    if (seq === catalogSeq) catalogLoading.value = false
  }
}

async function boot() {
  if (unmounted) return
  yearsCtrl = new AbortController()
  const requested = initialQuery.mapYear || initialQuery.year || null
  const explicit = Number.isInteger(requested) && requested >= 1949 && requested <= 2026 ? requested : null
  const supportsCombinedMeta = typeof prepareNativeMetaAndCounts === 'function'
  // Optimistic scoped meta year: explicit URL year when present, otherwise the
  // modern latest-year default. The scoped response carries the same root
  // contract + counts; if that year is absent (phase root), fall back to the
  // legacy unscoped root meta below so contract/root pin semantics are intact.
  const optimisticYear = explicit || FALLBACK_YEARS[FALLBACK_YEARS.length - 1]
  // 概览可用性索引并行预取（仅静态文件，不缺年份列表）；用于范围提示的可操作文案。
  loadOverviewAvailability(yearsCtrl.signal)
  let list
  let nativeMeta = null
  let preloadedCounts = null
  const [yearsResult, initialMetaResult] = await Promise.allSettled([
    fetchYears(yearsCtrl.signal),
    supportsCombinedMeta
      ? prepareNativeMetaAndCounts(optimisticYear, yearsCtrl.signal)
      : prepareNativeFeatures(yearsCtrl.signal)
  ])
  let metaResult = initialMetaResult
  if (unmounted) return
  if (supportsCombinedMeta && metaResult.status === 'rejected' && !isAbortError(metaResult.reason)) {
    const error = metaResult.reason
    const status = Number(error?.status)
    const yearMissing = status === 404 || status === 400 || status === 409 || error?.code === 'not_found'
    const proxyYear = explicit || (yearsResult.status === 'fulfilled' && yearsResult.value.length
      ? yearsResult.value[yearsResult.value.length - 1]
      : null)
    let retried = false
    if (yearMissing && proxyYear && proxyYear !== optimisticYear && !unmounted) {
      // Phase roots may not cover the modern default year; retry the scoped
      // meta+counts request once with the year list's actual latest year.
      const retry = await Promise.allSettled([prepareNativeMetaAndCounts(proxyYear, yearsCtrl.signal)])
      if (unmounted) return
      if (retry[0].status === 'fulfilled') {
        metaResult = retry[0]
        retried = true
      }
    }
    if (!retried) {
      // Keep legacy root preparation/contract on optimistic-year miss or errors.
      const fallbackMeta = await Promise.allSettled([prepareNativeFeatures(yearsCtrl.signal)])
      if (unmounted) return
      metaResult = fallbackMeta[0]
    }
  }
  if (yearsResult.status === 'fulfilled') {
    list = yearsResult.value
  } else {
    const error = yearsResult.reason
    if (isAbortError(error)) return
    logLoadFailure('年份列表加载失败', error)
    list = [...FALLBACK_YEARS]
    yearsWarning.value = '年份列表暂时未能加载，已使用默认范围 1949–2026。'
  }
  if (unmounted) return
  if (metaResult.status === 'fulfilled') {
    const value = metaResult.value
    if (supportsCombinedMeta && value && value.meta) {
      nativeMeta = value.meta
      preloadedCounts = value.counts || null
    } else {
      nativeMeta = value
    }
    const metaRoot = typeof nativeMeta?.rootVersion === 'string' ? nativeMeta.rootVersion.trim() : ''
    if (metaRoot) bootNativeRootVersion = metaRoot
  }
  const nativeYears = nativeAvailableYears(nativeMeta)
  if (nativeYears.length) {
    list = nativeYears
    yearsWarning.value = `当前可用原始精度年份：${nativeYears.join('、')}。`
  }
  years.value = list
  // 地图年优先取 mapYear（有变更上下文时 year 为事件年），否则 year；
  // 未明确选择年份时，若 phase meta 只声明实际可用年份，默认查该年份（1999）。
  const fallback = nativeYears.length ? nativeYears[nativeYears.length - 1] : list[list.length - 1]
  const chosen = explicit || fallback
  if (
    preloadedCounts &&
    Number(preloadedCounts.year) === Number(chosen) &&
    (!nativeMeta?.rootVersion || String(preloadedCounts.rootVersion || '') === String(nativeMeta.rootVersion || ''))
  ) {
    preloadedNativeCounts = preloadedCounts
  }
  year.value = chosen
  scrubYear.value = chosen
  if (drillParent.value) drillParent.value = { ...drillParent.value, year: Number(chosen) }
  booted.value = true
  hasBooted = true
  syncUrl()
  await loadCatalog(chosen)
}

function retry() {
  if (catalogError.value || !catalog.value) {
    loadCatalog(year.value, { forceFeatures: true })
    return
  }
  loadFeatures({ force: true })
}

// 概览升级原始精度失败后的显式重试：保留当前概览帧，仅重新发起同一 native 加载，
// 不重置概览、不改变层级/省份选择。未聚焦（已缩小）时退回常规重试行为。
function retryOverviewUpgrade() {
  if (precision.value === 'overview' && overviewUpgradeFailed.value) {
    if (!isViewportFocused()) {
      overviewUpgradeFailed.value = false
      return
    }
    maybeUpgradeNative('retry', { force: true })
    return
  }
  retry()
}

/* ---------- URL 状态 ---------- */

function syncUrl() {
  if (unmounted || !hasBooted || !year.value || typeof window === 'undefined') return
  // 参数归属（不互相覆盖）：
  // - 本页管理 level/province/featureId；
  // - 无变更上下文（view/id）时 year=地图年，mapYear 冗余删除；
  // - 有变更上下文时 year 为事件年（面板维护，本页不触碰），地图年不同则写入 mapYear。
  const params = new URLSearchParams(window.location.search)
  params.set('level', level.value)
  const keepProvince = level.value !== 'province'
    ? (province.value === 'all' || /^\d{6}$/.test(province.value))
    : /^\d{6}$/.test(String(province.value || ''))
  if (keepProvince) params.set('province', province.value)
  else params.delete('province')
  if (featureId.value) params.set('featureId', featureId.value)
  else params.delete('featureId')
  const drill = drillParent.value
  const drillHasIdentity = Boolean(drill && drill.level
    && (drill.featureId || (drill.level === 'province' && /^\d{6}$/.test(String(drill.code || '')))))
  if (drillHasIdentity) {
    params.set('drillLevel', drill.level)
    if (drill.featureId) params.set('drillId', drill.featureId)
    else params.delete('drillId')
    if (/^\d{6}$/.test(String(drill.code || ''))) params.set('drillCode', String(drill.code))
    else params.delete('drillCode')
  } else {
    params.delete('drillLevel')
    params.delete('drillId')
    params.delete('drillCode')
  }
  if (drillStack.value.length) params.set('drillTrail', JSON.stringify(drillStack.value))
  else params.delete('drillTrail')
  const inChangesContext = params.has('view') || params.has('id')
  const yearText = String(year.value)
  if (inChangesContext) {
    if (params.get('year') !== yearText) params.set('mapYear', yearText)
    else params.delete('mapYear')
  } else {
    params.set('year', yearText)
    params.delete('mapYear')
  }
  const next = `${window.location.pathname}?${params.toString()}`
  if (window.location.pathname + window.location.search !== next) {
    window.history.replaceState(window.history.state, '', next)
    if (typeof CustomEvent === 'function' && typeof window.dispatchEvent === 'function') {
      window.dispatchEvent(new CustomEvent('ctamap:url-change'))
    }
  }
}

function setYear(value, { fromUrl = false, fromPlay = false } = {}) {
  if (!fromPlay) stopPlay()
  const next = Number(value)
  if (!years.value.includes(next)) return
  if (next === year.value) {
    scrubYear.value = next
    return
  }
  // 切年清理旧父属与下钻状态，绝不复用上一年父级边界/关系过滤。
  clearDrill()
  year.value = next
  scrubYear.value = next
  featureId.value = ''
  pendingFeatureId = ''
  hoverId.value = ''
  searchOpen.value = false
  // 切年立即清空旧帧与原生状态；加载完成前不把旧年度几何画在新年度下
  features.value = []
  featuresKey.value = ''
  resetNativeState()
  precision.value = 'loading'
  precisionMessage.value = '原始精度加载中…'
  if (!fromUrl) syncUrl()
  return loadCatalog(next)
}

function setLevel(value) {
  stopPlay()
  const next = normLevel(value)
  if (next === level.value) return
  clearDrill()
  level.value = next
  featureId.value = ''
  pendingFeatureId = ''
  hoverId.value = ''
  searchQuery.value = ''
  searchOpen.value = false
  if (next !== 'province') {
    // 全国与已选省码始终保留（即使该年/层级无数据也显示 0），不回退到任何默认省
    if (/^\d{6}$/.test(String(province.value || ''))) {
      // keep current explicit province scope
    } else if (/^\d{6}$/.test(String(lastProvince.value || ''))) {
      // 全国省级 all 视图选中某省后下钻：沿用最近选中的省
      province.value = lastProvince.value
    } else {
      province.value = 'all'
    }
  } else if (/^\d{6}$/.test(String(province.value || ''))) {
    // 切到省级时保留当前明确六位省码，避免普通切层把单省查看隐式重置为全国 all。
    lastProvince.value = province.value
  } else {
    // 全国总览或无有效省码时才回到 all（非法/空省码仍按原语义恢复全国）。
    province.value = 'all'
    lastProvince.value = 'all'
  }
  syncUrl()
  if (year.value) loadFeatures()
}

function setProvince(code) {
  stopPlay()
  const next = String(code || '')
  if (!(next === 'all' || /^\d{6}$/.test(next)) || next === province.value) return
  clearDrill()
  province.value = next
  lastProvince.value = next
  featureId.value = ''
  pendingFeatureId = ''
  hoverId.value = ''
  searchQuery.value = ''
  searchOpen.value = false
  syncUrl()
  if (year.value) loadFeatures()
}

function selectFeature(id, { focus = false } = {}) {
  stopPlay()
  const next = id == null ? '' : String(id)
  if (!next) {
    clearSelection()
    return
  }
  const feature = visibleFeatures.value.find((item) => item.featureId === next)
  if (!isSelectableFeature(feature)) return
  referenceSelection.value = null
  featureId.value = next
  pendingFeatureId = ''
  rememberProvinceSelection(feature)
  syncUrl()
  // 仅名录要素只定位名录与属性，不自动聚焦为真实边界
  if (focus && !catalogueOnlyIds.value.has(next)) focusSelection(next)
  scheduleSelectedNative(feature)
}

function clearSelection() {
  if (!featureId.value) return
  featureId.value = ''
  pendingFeatureId = ''
  syncUrl()
}

/* ---------- 双击下钻（省 -> 地级；地级 -> 县级） ---------- */

function currentRelationRoot() {
  const root = nativeContract.value && typeof nativeContract.value.rootVersion === 'string'
    ? nativeContract.value.rootVersion.trim()
    : ''
  return root || (typeof bootNativeRootVersion === 'string' ? bootNativeRootVersion.trim() : '')
}

function resetDrillRelation() {
  drillRelationSeq += 1
  if (drillRelationCtrl) {
    const controller = drillRelationCtrl
    drillRelationCtrl = null
    controller.abort()
  }
  drillRelation.value = null
  drillRelationScope.value = ''
  drillRelationProvince.value = ''
  drillRelationLoading.value = false
}

function clearDrill() {
  drillParentSeq += 1
  if (drillParentCtrl) {
    const controller = drillParentCtrl
    drillParentCtrl = null
    controller.abort()
  }
  resetDrillRelation()
  drillStack.value = []
  drillParent.value = null
  drillParentFeature.value = null
  drillParentError.value = ''
  drillParentLoading.value = false
}

function adoptDrillParent(parent, targetYear) {
  if (!parent || !parent.level) {
    clearDrill()
    return
  }
  const next = { ...parent, year: Number(targetYear) }
  const cached = drillParentFeature.value
  const keepCached = Boolean(
    cached && String(cached.featureId) === String(next.featureId)
      && (cached.year == null || Number(cached.year) === Number(targetYear))
  )
  const previous = drillParent.value
  resetDrillRelation()
  if (!keepCached) {
    drillParentSeq += 1
    if (drillParentCtrl) {
      const controller = drillParentCtrl
      drillParentCtrl = null
      controller.abort()
    }
    drillParentFeature.value = null
  } else if (!next.name && cached.name) {
    next.name = cached.name
  }
  if (!next.name && previous && String(previous.featureId) === String(next.featureId)) {
    next.name = previous.name || ''
  }
  drillStack.value = [next]
  drillParent.value = next
  drillParentError.value = ''
}

async function ensureDrillParentFeature(targetYear) {
  const parent = drillParent.value
  if (!parent || parent.level !== 'prefecture') return true
  const y = Number(targetYear)
  const existing = drillParentFeature.value
  if (existing && String(existing.featureId) === String(parent.featureId)
    && (existing.year == null || Number(existing.year) === y)) {
    return true
  }
  const prov = String(parent.provinceCode || province.value || '').trim()
  if (!/^\d{6}$/.test(prov) || !parent.featureId) {
    drillParentError.value = '父级边界范围无效，请返回上一级重试'
    drillParentFeature.value = null
    return false
  }
  const token = ++drillParentSeq
  if (drillParentCtrl) drillParentCtrl.abort()
  const controller = new AbortController()
  drillParentCtrl = controller
  drillParentError.value = ''
  drillParentLoading.value = true
  try {
    const result = await fetchNativeFeatures({
      year: y,
      level: 'prefecture',
      province: prov,
      featureId: parent.featureId
    }, controller.signal)
    if (token !== drillParentSeq || controller.signal.aborted) return false
    if (normalizePrecision(result?.precision) !== 'native') throw new Error('父级边界精度标识无效')
    if (Number(result.year) !== y || String(result.level) !== 'prefecture'
      || String(result.province) !== prov) throw new Error('父级边界范围不匹配')
    if (!Array.isArray(result.features) || result.features.length !== 1) throw new Error('父级边界返回数量无效')
    const feature = result.features[0]
    if (!feature || String(feature.featureId) !== String(parent.featureId)
      || (feature.level && String(feature.level) !== 'prefecture')
      || (feature.year != null && Number(feature.year) !== y)) {
      throw new Error('父级边界身份不匹配')
    }
    drillParentFeature.value = feature
    if (drillParent.value && String(drillParent.value.featureId) === String(parent.featureId)) {
      drillParent.value = {
        ...drillParent.value,
        name: drillParent.value.name || feature.name || '',
        code: drillParent.value.code || feature.code || ''
      }
      syncUrl()
    }
    return true
  } catch (error) {
    if (isAbortError(error) || token !== drillParentSeq || controller.signal.aborted) return false
    drillParentError.value = '父级边界加载失败，请返回上一级重试'
    drillParentFeature.value = null
    return false
  } finally {
    if (drillParentCtrl === controller) drillParentCtrl = null
    if (token === drillParentSeq) drillParentLoading.value = false
  }
}

async function ensureDrillRelation(targetYear, provinceCode) {
  const parent = drillParent.value
  if (!parent || parent.level !== 'prefecture') return true
  const y = Number(targetYear)
  const prov = String(provinceCode || parent.provinceCode || province.value || '').trim()
  if (!/^\d{6}$/.test(prov)) {
    resetDrillRelation()
    return false
  }
  const root = currentRelationRoot()
  const scopeKey = `${y}|${prov}|${root}`
  const current = drillRelation.value
  if (current && Number(current.year) === y && drillRelationScope.value === scopeKey
    && drillRelationProvince.value === prov) return true
  const token = ++drillRelationSeq
  if (drillRelationCtrl) drillRelationCtrl.abort()
  const controller = new AbortController()
  drillRelationCtrl = controller
  // 切年/换省/切根先清空旧映射，失败也不复用 stale 关系。
  drillRelation.value = null
  drillRelationScope.value = ''
  drillRelationProvince.value = ''
  drillRelationLoading.value = true
  try {
    const doc = await parentRelationLoader.load(y, prov, { signal: controller.signal, rootVersion: root })
    if (token !== drillRelationSeq || controller.signal.aborted) return false
    drillRelation.value = doc || null
    drillRelationScope.value = doc ? scopeKey : ''
    drillRelationProvince.value = doc ? prov : ''
    return Boolean(doc)
  } catch (error) {
    if (isAbortError(error) || token !== drillRelationSeq || controller.signal.aborted) return false
    drillRelation.value = null
    drillRelationScope.value = ''
    drillRelationProvince.value = ''
    return false
  } finally {
    if (drillRelationCtrl === controller) drillRelationCtrl = null
    if (token === drillRelationSeq) drillRelationLoading.value = false
  }
}

function onMapDrill(id) {
  const next = id == null ? '' : String(id)
  if (!next) return
  const feature = visibleFeatures.value.find((item) => item.featureId === next)
  if (!isSelectableFeature(feature)) return
  const currentLevel = String(level.value || '')
  if (feature.level && String(feature.level) !== currentLevel) return
  const targetLevel = nextDrillLevel(currentLevel)
  if (!targetLevel) {
    selectFeature(next)
    return
  }
  const yearValue = Number(year.value)
  if (!Number.isInteger(yearValue)) return
  let parent = null
  if (currentLevel === 'province') {
    const code = /^\d{6}$/.test(String(feature.code || '')) ? String(feature.code) : ''
    if (!code) return
    parent = {
      level: 'province',
      featureId: feature.featureId,
      code,
      provinceCode: code,
      name: feature.name || provinceDisplayName(code),
      year: yearValue
    }
  } else if (currentLevel === 'prefecture') {
    const explicitProvince = /^\d{6}$/.test(String(feature.provinceCode || '')) ? String(feature.provinceCode) : ''
    const scopeProvince = /^\d{6}$/.test(String(province.value || '')) ? String(province.value) : ''
    const code = explicitProvince || scopeProvince
    if (!code) return
    parent = {
      level: 'prefecture',
      featureId: feature.featureId,
      code: String(feature.code || ''),
      provinceCode: code,
      name: feature.name || '',
      year: yearValue
    }
  }
  if (!parent) return
  stopPlay()
  drillParentSeq += 1
  if (drillParentCtrl) {
    const controller = drillParentCtrl
    drillParentCtrl = null
    controller.abort()
  }
  resetDrillRelation()
  const nextStack = currentLevel === 'province'
    ? [parent]
    : (drillStack.value.length && drillStack.value[drillStack.value.length - 1]?.level === 'province'
      ? [...drillStack.value, parent]
      : [parent])
  drillStack.value = nextStack
  drillParent.value = parent
  drillParentFeature.value = feature
  drillParentError.value = ''
  level.value = targetLevel
  province.value = parent.provinceCode
  lastProvince.value = parent.provinceCode
  featureId.value = ''
  pendingFeatureId = ''
  hoverId.value = ''
  searchQuery.value = ''
  searchOpen.value = false
  syncUrl()
  if (year.value) loadFeatures()
}

function backFromDrill() {
  if (!drillParent.value || !drillStack.value.length) return
  stopPlay()
  const nextStack = drillStack.value.slice(0, -1)
  const targetParent = nextStack[nextStack.length - 1] || null
  clearDrill()
  drillStack.value = nextStack
  drillParent.value = targetParent ? { ...targetParent, year: Number(year.value) } : null
  level.value = targetParent ? nextDrillLevel(targetParent.level) : 'province'
  province.value = targetParent ? targetParent.provinceCode : 'all'
  lastProvince.value = province.value
  featureId.value = ''
  pendingFeatureId = ''
  hoverId.value = ''
  searchQuery.value = ''
  searchOpen.value = false
  syncUrl()
  if (year.value) loadFeatures()
}

/* ---------- 区划变更面板 ---------- */

function writeChangesParam() {
  if (typeof window === 'undefined') return
  const previous = new URLSearchParams(window.location.search)
  const params = new URLSearchParams()
  let path = window.location.pathname
  if (changesOpen.value) {
    // 展开：保留地址上的既有参数（含面板写入的 view/id 等），仅补缺省 view
    for (const [key, value] of previous.entries()) params.set(key, value)
    if (!params.get('view')) params.set('view', changesView.value || 'history')
  } else {
    // 收起：清除变更专用参数并切回 /atlas/，仅保留地图状态与其他未知参数
    for (const [key, value] of previous.entries()) {
      if (!CHANGES_URL_KEYS.includes(key)) params.set(key, value)
    }
    if (year.value) params.set('year', String(year.value))
    params.set('level', level.value)
    if (level.value !== 'province' && (province.value === 'all' || /^\d{6}$/.test(province.value))) params.set('province', province.value)
    if (featureId.value) params.set('featureId', featureId.value)
    if (path.replace(/\/+$/, '').toLowerCase() !== '/atlas') path = '/atlas/'
  }
  const next = `${path}?${params.toString()}`
  if (window.location.pathname + window.location.search !== next) {
    window.history.replaceState(window.history.state, '', next)
  }
}

function openChanges(view = '') {
  if (view) changesView.value = view
  changesOpen.value = true
  changesMounted.value = true
  writeChangesParam()
}

function closeChanges() {
  if (!changesOpen.value) return
  changesOpen.value = false
  writeChangesParam()
}

function toggleChanges() {
  if (changesOpen.value) closeChanges()
  else openChanges()
}

function openChangesFromDetail() {
  openChanges()
  // 保留旧 /changes/?q= 入口的按名检索语义：面板首次挂载时嵌入侧会读取 q 参数；
  // 不覆盖嵌入侧已写入的 view，避免地址与面板视图脱节。
  if (!displayName.value || typeof window === 'undefined') return
  try {
    const params = new URLSearchParams(window.location.search)
    if (!params.get('view')) params.set('view', 'history')
    params.set('q', displayName.value.slice(0, 60))
    const next = `${window.location.pathname}?${params.toString()}`
    window.history.replaceState(window.history.state, '', next)
  } catch {
    /* 地址栏写入失败不影响面板打开 */
  }
}

/*
 * 嵌入面板定位：payload = { year, level, provinceCode, featureId }（事件对象口径）。
 * 契约：year 采用事件年——定位旧边界时主地图切换到事件年份，实际地图年经
 * mapYear prop 回传面板；面板内选中事件由 Changes 自身状态保留，
 * 不因地图年份/层级切换而丢失。
 */
function locateFromChanges(payload) {
  if (!payload || typeof payload !== 'object') return
  const nextFeature = String(payload.featureId ?? '').trim().slice(0, 160)
  if (!nextFeature) return
  stopPlay()
  clearDrill()
  const nextYear = Number(payload.year)
  const nextLevel = normLevel(payload.level)
  const nextProvinceRaw = String(payload.provinceCode ?? '').trim()
  const nextProvince = normProvince(nextProvinceRaw)
  const yearChanged = Number.isInteger(nextYear) && years.value.includes(nextYear) && nextYear !== year.value
  const levelChanged = nextLevel !== level.value
  const provinceChanged = nextLevel !== 'province' && nextProvince && nextProvince !== province.value
  changesOpen.value = true
  changesMounted.value = true
  if (!yearChanged && !levelChanged && !provinceChanged) {
    const match = features.value.find((item) => item.featureId === nextFeature)
    if (match) {
      selectFeature(nextFeature, { focus: true })
    } else {
      // 数据尚未就绪或该年份暂缺该要素：登记待选，加载完成后不丢失本次定位
      pendingFeatureId = nextFeature
      pendingFocus = true
      featureId.value = ''
      loadFeatures()
      if (!featuresLoading.value) {
        resolvePendingSelection()
        syncUrl()
      }
    }
    return
  }
  pendingFeatureId = nextFeature
  pendingFocus = true
  featureId.value = ''
  hoverId.value = ''
  searchOpen.value = false
  searchQuery.value = ''
  if (yearChanged) {
    year.value = nextYear
    scrubYear.value = nextYear
  }
  if (levelChanged) level.value = nextLevel
  if ((levelChanged || yearChanged || provinceChanged) && nextLevel !== 'province' && nextProvince) {
    province.value = nextProvince
    lastProvince.value = nextProvince
  }
  syncUrl()
  if (yearChanged) loadCatalog(nextYear)
  else {
    repairProvince()
    loadFeatures()
    if (!featuresLoading.value) {
      resolvePendingSelection()
      syncUrl()
    }
  }
}

function onPopState() {
  const normalizedPath = window.location.pathname.replace(/\/index\.html$/i, '').replace(/\/+$/, '').toLowerCase()
  if (normalizedPath !== '/atlas' && normalizedPath !== '/changes') return
  stopPlay()
  const query = readQuery()
  // 前进/后退：随 URL（含 /changes 路径）恢复面板开合与视图
  if (query.changesView || query.changesId || normalizedPath === '/changes') {
    changesOpen.value = true
    changesMounted.value = true
    if (query.changesView) changesView.value = query.changesView
  } else {
    changesOpen.value = false
  }
  if (scrubTimer) {
    clearTimeout(scrubTimer)
    scrubTimer = null
  }
  const list = years.value
  const nextYear = query.mapYear && list.includes(query.mapYear)
    ? query.mapYear
    : (query.year && list.includes(query.year) ? query.year : year.value)
  const yearChanged = nextYear !== year.value
  year.value = nextYear
  scrubYear.value = nextYear
  level.value = query.level
  if (query.province) {
    province.value = query.province
    lastProvince.value = query.province
  } else {
    // 地址缺省 province 语义为全国（省级也不沿用旧单省码），避免 URL 与已加载 scope 不一致
    province.value = 'all'
    lastProvince.value = 'all'
  }
  featureId.value = query.featureId
  pendingFeatureId = query.featureId
  pendingFocus = Boolean(query.featureId)
  hoverId.value = ''
  const priorDrillKey = drillParent.value
    ? `${drillParent.value.level}|${drillParent.value.featureId}|${drillParent.value.year ?? ''}`
    : ''
  const queryStack = parseDrillTrail(query.drillTrail)
  const parentFromQuery = buildDrillParentFromQuery(query)
  if (queryStack.length) {
    drillStack.value = queryStack.map((entry) => ({ ...entry, year: Number(nextYear) }))
    drillParent.value = drillStack.value[drillStack.value.length - 1] || null
    resetDrillRelation()
  } else if (parentFromQuery) {
    adoptDrillParent(parentFromQuery, nextYear)
  } else {
    clearDrill()
  }
  const nextDrillKey = drillParent.value
    ? `${drillParent.value.level}|${drillParent.value.featureId}|${drillParent.value.year ?? ''}`
    : ''
  if (yearChanged || !catalog.value) {
    loadCatalog(nextYear)
    return
  }
  repairProvince()
  const scopeProvince = level.value === 'province'
    ? (/^\d{6}$/.test(String(province.value || '')) ? String(province.value) : 'all')
    : province.value
  const key = `${nextYear}|${level.value}|${scopeProvince}`
  if (key !== featuresKey.value || priorDrillKey !== nextDrillKey) {
    loadFeatures({ force: true })
  } else {
    resolvePendingSelection()
  }
}

/* ---------- 交互 ---------- */

watch(showNotes, (open) => {
  if (open) {
    notesReturnFocus = document.activeElement
    nextTick(() => {
      if (showNotes.value) notesClose.value?.focus()
    })
  } else {
    const target = notesReturnFocus
    notesReturnFocus = null
    nextTick(() => {
      if (!showNotes.value && target?.isConnected) target.focus?.()
    })
  }
}, { flush: 'sync' })

// 可见详情焦点转移：详情抽屉出现或切换到新要素时，把键盘焦点移入详情面板；
// 面板隐藏（关闭/切换变更面板）且焦点仍在面板内时，恢复到原触发元素或地图画布。
const detailVisible = computed(() => Boolean(selected.value) && !changesOpen.value)
watch([detailVisible, () => featureId.value], async ([visible, id], previous) => {
  if (!visible) {
    if (previous?.[0] && typeof document !== 'undefined' && detailPanel.value) {
      const panel = detailPanel.value
      const active = document.activeElement
      if (active && (active === panel || panel.contains(active))) {
        const target = detailReturnFocus
        detailReturnFocus = null
        await nextTick()
        if (typeof document === 'undefined') return
        if (target?.isConnected && typeof target.focus === 'function') target.focus()
        else mapRef.value?.focusCanvas?.()
      } else {
        detailReturnFocus = null
      }
    }
    return
  }
  if (typeof document === 'undefined') return
  const active = document.activeElement
  detailReturnFocus = active && active !== document.body ? active : null
  await nextTick()
  if (typeof document === 'undefined') return
  if (!detailVisible.value || featureId.value !== id) return
  const panel = detailPanel.value
  if (!panel) return
  if (!panel.contains(document.activeElement)) panel.focus({ preventScroll: true })
})

function onNotesKeydown(event) {
  if (event.key !== 'Tab') return
  const focusable = [...(notesDialog.value?.querySelectorAll('button:not(:disabled), a[href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])') || [])]
  if (!focusable.length) {
    event.preventDefault()
    notesDialog.value?.focus()
    return
  }
  const first = focusable[0]
  const last = focusable[focusable.length - 1]
  if (event.shiftKey && (document.activeElement === first || !notesDialog.value?.contains(document.activeElement))) {
    event.preventDefault()
    last.focus()
  } else if (!event.shiftKey && (document.activeElement === last || !notesDialog.value?.contains(document.activeElement))) {
    event.preventDefault()
    first.focus()
  }
}

function onGlobalKey(event) {
  if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return
  const target = event.target
  const tag = (target && target.tagName) || ''
  if (/^(INPUT|TEXTAREA|SELECT)$/.test(tag) || (target && target.isContentEditable)) return
  if (event.key === '/') {
    event.preventDefault()
    searchInput.value?.focus()
    searchInput.value?.select?.()
  } else if (event.key === 'Escape') {
    if (showNotes.value) showNotes.value = false
    else if (searchOpen.value) searchOpen.value = false
    else if (changesOpen.value) closeChanges()
  }
}

const searchResults = computed(() => {
  const query = searchQuery.value.trim()
  if (!query) return []
  const lower = query.toLowerCase()
  const scored = []
  for (const item of visibleFeatures.value) {
    if (!isSelectableFeature(item)) continue
    const name = item.name || ''
    const code = item.code || ''
    let score = -1
    if (code === query || item.featureId === query) score = 0
    else if (name === query) score = 1
    else if (name.startsWith(query)) score = 2
    else if (code.startsWith(query)) score = 3
    else if (name.includes(query)) score = 4
    else if (code.includes(query)) score = 5
    else if (item.featureId.toLowerCase().includes(lower)) score = 6
    if (score >= 0) scored.push({ score, item })
  }
  scored.sort((a, b) => {
    if (a.score !== b.score) return a.score - b.score
    const byName = a.item.name.localeCompare(b.item.name, 'zh-Hans-CN')
    if (byName !== 0) return byName
    return a.item.code.localeCompare(b.item.code)
  })
  const local = scored.slice(0, 30).map((entry) => entry.item)
  if (searchRemoteQuery.value !== query || Number(searchRemoteYear.value) !== Number(year.value)) return local
  const merged = []
  const seen = new Set()
  for (const item of [...searchRemoteResults.value, ...local]) {
    if (String(item?.level ?? '') !== String(level.value)) continue
    if (!isSelectableFeature(item)) continue
    const id = String(item?.featureId ?? '')
    if (!id || seen.has(id)) continue
    seen.add(id)
    merged.push(item)
  }
  return merged.slice(0, 30)
})

watch(searchQuery, () => {
  searchActive.value = 0
})

// 全局同年检索：同视口/未加载省均可查（复用既有 /api/search；新查询取消过期请求）
const searchRemoteSettled = computed(() => {
  const query = searchQuery.value.trim()
  return Boolean(query) && searchRemoteQuery.value === query &&
    Number(searchRemoteYear.value) === Number(year.value)
})

const searchRemoteErrorVisible = computed(() => {
  const query = searchQuery.value.trim()
  return Boolean(searchRemoteError.value) && Boolean(query) &&
    searchRemoteErrorQuery.value === query &&
    Number(searchRemoteErrorYear.value) === Number(year.value)
})

const searchPending = computed(() => {
  if (!searchQuery.value.trim()) return false
  if (loading.value) return true
  if (searchRemoteErrorVisible.value) return false
  if (searchRemoteSettled.value) return false
  return true
})

watch([searchQuery, year, searchRemoteRetry], ([query, selectedYear]) => {
  const term = String(query || '').trim()
  searchRemoteSeq += 1
  const seq = searchRemoteSeq
  if (searchRemoteCtrl) { searchRemoteCtrl.abort(); searchRemoteCtrl = null }
  if (searchRemoteTimer) { clearTimeout(searchRemoteTimer); searchRemoteTimer = null }
  searchRemoteError.value = ''
  searchRemoteErrorQuery.value = ''
  searchRemoteErrorYear.value = null
  if (!term || !selectedYear) {
    searchRemoteResults.value = []
    searchRemoteQuery.value = ''
    searchRemoteYear.value = null
    searchRemoteLoading.value = false
    return
  }
  searchRemoteLoading.value = true
  searchRemoteTimer = setTimeout(async () => {
    searchRemoteTimer = null
    const controller = new AbortController()
    searchRemoteCtrl = controller
    const fail = (message) => {
      searchRemoteResults.value = []
      searchRemoteQuery.value = ''
      searchRemoteYear.value = null
      searchRemoteError.value = message
      searchRemoteErrorQuery.value = term
      searchRemoteErrorYear.value = Number(selectedYear)
    }
    try {
      const params = new URLSearchParams({ year: String(selectedYear), q: term })
      const response = await fetch(`/api/search?${params}`, {
        signal: controller.signal,
        headers: { Accept: 'application/json' },
        credentials: 'same-origin',
        cache: 'no-store'
      })
      if (seq !== searchRemoteSeq || controller.signal.aborted) return
      if (!response.ok) {
        fail(response.status === 503 ? '查找服务暂时不可用，请稍后重试。' : '查找暂时不可用，请稍后重试。')
        return
      }
      let data = null
      try { data = await response.json() } catch { data = null }
      if (seq !== searchRemoteSeq || controller.signal.aborted) return
      if (!data || !Array.isArray(data.results)) {
        fail('查找暂时不可用，请稍后重试。')
        return
      }
      searchRemoteResults.value = data.results
      searchRemoteQuery.value = term
      searchRemoteYear.value = Number(selectedYear)
    } catch (error) {
      if (seq !== searchRemoteSeq || isAbortError(error)) return
      fail('查找暂时不可用，请稍后重试。')
    } finally {
      if (seq === searchRemoteSeq) {
        searchRemoteLoading.value = false
        if (searchRemoteCtrl === controller) searchRemoteCtrl = null
      }
    }
  }, 160)
})

function retrySearch() {
  searchRemoteRetry.value += 1
}

function onSearchInput() {
  searchOpen.value = true
  searchActive.value = 0
}

function onSearchFocus() {
  if (searchQuery.value.trim()) searchOpen.value = true
}

function onSearchBlur() {
  searchOpen.value = false
}

function clearSearch() {
  searchQuery.value = ''
  searchOpen.value = false
  nextTick(() => searchInput.value?.focus())
}

function onSearchKeydown(event) {
  if (event.isComposing) return
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    searchOpen.value = true
    const total = searchResults.value.length
    if (total) searchActive.value = (searchActive.value + 1) % total
  } else if (event.key === 'ArrowUp') {
    event.preventDefault()
    const total = searchResults.value.length
    if (total) searchActive.value = (searchActive.value - 1 + total) % total
  } else if (event.key === 'Enter') {
    event.preventDefault()
    const list = searchResults.value
    if (!list.length) return
    const index = Math.min(Math.max(searchActive.value, 0), list.length - 1)
    selectSearchResult(list[index])
  } else if (event.key === 'Escape') {
    searchOpen.value = false
    searchInput.value?.blur()
  }
}

function selectSearchResult(item) {
  if (!item || !isSelectableFeature(item)) return
  stopPlay()
  if (drillParent.value && !visibleFeatures.value.some((feature) => feature.featureId === item.featureId)) {
    clearDrill()
  }
  const rosterOnly = catalogueOnlyIds.value.has(item.featureId) || isRosterOnlyItem(item)
  const shouldFocus = !rosterOnly
  const itemProvince = provinceCodeOfFeature(item)
  const scope = currentScope()
  // 跨省同层结果：先切到目标省 scope 再加载，绝不把外省要素合并进当前单省底图
  if (/^\d{6}$/.test(itemProvince) && scope.province !== 'all' && itemProvince !== scope.province) {
    province.value = itemProvince
    lastProvince.value = itemProvince
    featureId.value = item.featureId
    pendingFeatureId = item.featureId
    pendingFocus = shouldFocus
    searchQuery.value = ''
    searchOpen.value = false
    searchActive.value = 0
    syncUrl()
    loadFeatures({ force: true })
    return
  }
  // 以唯一 featureId 定位，绝不以同名/同区名替代，避免选到别的同名区
  featureId.value = item.featureId
  pendingFeatureId = ''
  rememberProvinceSelection(item)
  searchQuery.value = ''
  searchOpen.value = false
  searchActive.value = 0
  syncUrl()
  // 仅名录/P0 只保留身份与属性，不自动聚焦为真实边界；默认由 catalogueOnlyIds 约束不绘制
  if (shouldFocus) focusSelection(item.featureId)
  const alreadyLoaded = features.value.some((feature) => feature.featureId === item.featureId)
  const provinceCode = featureNativeProvince(item)
  if (!alreadyLoaded && /^\d{6}$/.test(provinceCode) && featuresKey.value === currentScope().key) {
    // 未加载区/不在当前几何内的同年检索结果：单要素 native 定位，不触发整省或全国请求
    requestSupplement(
      { provinceCode, featureId: item.featureId, kind: 'feature', reason: 'feature', select: item.featureId, focus: shouldFocus },
      { force: false }
    )
    return
  }
  scheduleSelectedNative(item)
}

function onProvinceSelect(event) {
  setProvince(event.target.value)
}

/* ---------- 时间轴 ---------- */

function commitScrub() {
  if (scrubTimer) {
    clearTimeout(scrubTimer)
    scrubTimer = null
  }
  const target = Number(scrubYear.value)
  if (target && target !== year.value) setYear(target)
}

function onSliderInput(event) {
  stopPlay()
  const target = years.value[Number(event.target.value)]
  if (!target) return
  scrubYear.value = target
  if (scrubTimer) clearTimeout(scrubTimer)
  scrubTimer = setTimeout(() => {
    scrubTimer = null
    commitScrub()
  }, 260)
}

function onSliderChange() {
  commitScrub()
}

function waitForMap() {
  if (!playing.value || (!catalogLoading.value && !featuresLoading.value)) return Promise.resolve()
  return new Promise((resolve) => {
    const unwatch = watch([playing, catalogLoading, featuresLoading], ([active, catalogBusy, featuresBusy]) => {
      if (!active || (!catalogBusy && !featuresBusy)) {
        unwatch()
        resolve()
      }
    }, { flush: 'sync' })
  })
}

function scheduleFrame() {
  if (!playTimerResolve) return
  if (playTimer) clearTimeout(playTimer)
  const remaining = Math.max(0, 900 / playSpeed.value - (performance.now() - playFrameStarted))
  playTimer = setTimeout(() => {
    playTimer = null
    const resolve = playTimerResolve
    playTimerResolve = null
    resolve?.()
  }, remaining)
}

function waitForFrame() {
  return new Promise((resolve) => {
    playTimerResolve = resolve
    playFrameStarted = performance.now()
    scheduleFrame()
  })
}

function cyclePlaySpeed() {
  playSpeed.value = playSpeed.value === 1 ? 2 : playSpeed.value === 2 ? 4 : 1
  scheduleFrame()
}

function cancelPrefetch() {
  if (prefetchTimer) {
    clearTimeout(prefetchTimer)
    prefetchTimer = null
  }
  if (prefetchCtrl) {
    const controller = prefetchCtrl
    prefetchCtrl = null
    controller.abort()
  }
}

function startPrefetch(nextYear) {
  cancelPrefetch()
  const lv = level.value
  let pv = activeProvince.value
  if (lv !== 'province' && pv !== 'all' && !/^\d{6}$/.test(pv)) pv = 'all'
  const canFetchFeatures = lv === 'province' || pv === 'all' || /^\d{6}$/.test(pv)
  const controller = new AbortController()
  prefetchCtrl = controller
  prefetchTimer = setTimeout(() => {
    if (prefetchCtrl === controller) {
      prefetchCtrl = null
      prefetchTimer = null
      controller.abort()
    }
  }, PREFETCH_TIMEOUT)
  const requests = [
    fetchCatalog(nextYear, controller.signal)
  ]
  if (showRevisions.value) requests.push(fetchReviews(nextYear, controller.signal))
  if (canFetchFeatures) {
    // 全国（province=all）低缩放视图实际先画静态概览：播放/预取也应预热概览，
    // 不能再预取 20+ MB 的 native 全国包（否则播放仍会被大 JSON 拖慢）。
    const wantOverviewPrefetch = typeof fetchOverview === 'function'
      && pv === 'all' && !isViewportFocused()
    if (wantOverviewPrefetch) {
      requests.push(fetchOverview(nextYear, lv, controller.signal))
    } else if (lv === 'province' || pv !== 'all') {
      requests.push(fetchNativeFeatures({ year: nextYear, level: lv, province: pv }, controller.signal))
    } else {
      // 全国地级/县级：仅预取当前可见/选区的首个目标省 native
      const targetCodes = resolveNationalDenseProvinces()
      if (targetCodes.length) {
        requests.push(fetchNativeFeatures({ year: nextYear, level: lv, province: targetCodes[0] }, controller.signal))
      }
    }
  }
  const promise = Promise.allSettled(requests).then((results) => {
    if (prefetchCtrl === controller) {
      prefetchCtrl = null
      if (prefetchTimer) {
        clearTimeout(prefetchTimer)
        prefetchTimer = null
      }
    }
    return results
  })
  return { year: nextYear, promise }
}

async function playYears(generation) {
  while (playing.value && generation === playGeneration) {
    await currentCatalogLoad
    await waitForMap()
    if (!playing.value || generation !== playGeneration) return
    if (catalogError.value || featuresError.value) {
      stopPlay()
      return
    }
    const index = years.value.indexOf(Number(year.value))
    if (index < 0 || index >= years.value.length - 1) {
      stopPlay()
      return
    }
    const next = years.value[index + 1]
    // 预取下一年的目录、要素与修订；同时等待最小帧间隔，
    // 数据未就绪时保持当前画面不动，就绪后一次性切换，避免白屏/闪屏。
    const prefetch = startPrefetch(next)
    const frame = waitForFrame()
    await Promise.all([frame, prefetch.promise])
    if (!playing.value || generation !== playGeneration) return
    await setYear(next, { fromPlay: true })
    if (!playing.value || generation !== playGeneration) return
    if (catalogError.value || featuresError.value) {
      stopPlay()
      return
    }
  }
}

function togglePlay() {
  if (playing.value) {
    stopPlay()
    maybeUpgradeNative('pause')
    return
  }
  if (playDisabled.value) return
  cancelSupplement()
  if (scrubTimer) clearTimeout(scrubTimer)
  scrubTimer = null
  scrubYear.value = year.value
  const index = years.value.indexOf(Number(year.value))
  // 已在最新年份时保持当前画面，不回绕跳转到 1949
  if (index < 0 || index >= years.value.length - 1) return
  playing.value = true
  const generation = ++playGeneration
  playYears(generation)
}

function stopPlay() {
  playing.value = false
  playGeneration++
  cancelPrefetch()
  if (playTimer) clearTimeout(playTimer)
  playTimer = null
  if (playTimerResolve) playTimerResolve()
  playTimerResolve = null
  if (scrubTimer) clearTimeout(scrubTimer)
  scrubTimer = null
  scrubYear.value = year.value
}

/* ---------- 协作修订叠加 ---------- */

const parsedReviews = computed(() => {
  const list = Array.isArray(reviews.value) ? reviews.value : []
  const out = []
  for (const review of list) {
    if (!review || !proposalFeatureId(review)) continue
    if (review.year && Number(review.year) !== Number(year.value)) continue
    const isGeometry = isGeometryProposal(review)
    out.push({
      ...review,
      featureId: proposalFeatureId(review),
      isGeometry,
      gate: isGeometry ? geometryGate(review) : null
    })
  }
  return out
})

const reviewsById = computed(() => {
  const map = new Map()
  for (const review of parsedReviews.value) {
    if (!map.has(review.featureId)) map.set(review.featureId, [])
    map.get(review.featureId).push(review)
  }
  return map
})

const featureIds = computed(() => new Set(features.value.map((item) => item.featureId)))

const revisionCount = computed(() => {
  let count = 0
  const ids = featureIds.value
  for (const [id, list] of reviewsById.value) {
    if (ids.has(id)) count += list.length
  }
  return count
})

const revisionsActive = computed(() => showRevisions.value && revisionCount.value > 0)
const toggleAvailable = computed(() => !reviewsLoading.value && !reviewsError.value && revisionCount.value > 0)
const revisionTitle = computed(() => {
  if (reviewsLoading.value) return '正在加载修订…'
  if (reviewsError.value) return `修订暂不可用：${reviewsError.value}`
  if (!revisionCount.value) return '暂无协作修订'
  return `叠加协作修订（${revisionCount.value} 条）`
})

function toggleRevision() {
  if (!toggleAvailable.value) return
  showRevisions.value = !showRevisions.value
}

const revisionScene = computed(() => {
  if (!revisionsActive.value) return { items: [], bbox: null, pointCount: 0 }
  const ids = featureIds.value
  const latest = new Map()
  for (const [id, list] of reviewsById.value) {
    if (!ids.has(id)) continue
    for (const review of list) {
      if (review.isGeometry && review.gate && review.gate.applicable) {
        latest.set(id, review.gate.geometry)
      }
    }
  }
  if (!latest.size) return { items: [], bbox: null, pointCount: 0 }
  const synthetic = []
  const nativeSet = nativeFeatureIds.value
  for (const [id, geometry] of latest) {
    // 原图接口已叠加已审拓扑修订，原生要素不再重复叠一层协作修订几何
    if (nativeSet.has(id)) continue
    synthetic.push({ featureId: `revision-${id}`, code: '', name: '', level: '', geometry })
  }
  if (!synthetic.length) return { items: [], bbox: null, pointCount: 0 }
  return buildScene(synthetic, {
    precision: scenePrecision.value,
    geometryVersion: typeof nativeContract.value?.rootVersion === 'string' ? nativeContract.value.rootVersion : ''
  })
})

const attributeRevisedIds = computed(() => {
  const ids = new Set()
  if (!revisionsActive.value) return ids
  const featureSet = featureIds.value
  for (const [id, list] of reviewsById.value) {
    if (!featureSet.has(id)) continue
    if (list.some((review) => !review.isGeometry)) ids.add(id)
  }
  return ids
})

const nameOverrides = computed(() => {
  if (!revisionsActive.value) return null
  const out = {}
  const featureSet = featureIds.value
  for (const [id, list] of reviewsById.value) {
    if (!featureSet.has(id)) continue
    let name = ''
    for (const review of list) {
      if (!review.isGeometry && /^(name|名称)$/i.test(review.field || '') && typeof review.newValue === 'string' && review.newValue.trim()) {
        name = review.newValue.trim()
      }
    }
    if (name) out[id] = name
  }
  return Object.keys(out).length ? out : null
})

/* ---------- 详情 ---------- */

const FIELD_ALIASES = {
  featureId: ['featureId', 'feature_id', '要素标识'],
  name: ['name', '名称'],
  code: ['code', '代码', '行政区划代码'],
  kind: ['kind', '类别', '类型'],
  level: ['level', '层级'],
  year: ['year', '年份'],
  provinceName: ['provinceName', 'province_name', '所属省级', '省级名称'],
  provinceCode: ['provinceCode', 'province_code', '省级代码']
}
const FIELD_LABELS = {
  name: '名称',
  code: '代码',
  kind: '类别',
  level: '层级',
  year: '年份',
  provinceName: '所属省级',
  provinceCode: '省级代码',
  province: '省级范围',
  featureId: '要素标识',
  geometry: '几何',
  geom: '几何'
}

function fieldLabel(field) {
  const raw = String(field == null ? '' : field)
  return FIELD_LABELS[raw] || raw || '未命名字段'
}

function formatValue(value) {
  if (value == null) return '—'
  if (typeof value === 'string') {
    if (looksLikeGeometry(value)) return '几何（GeoJSON）'
    return value.length > 160 ? `${value.slice(0, 160)}…` : value
  }
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  if (looksLikeGeometry(value)) return '几何（GeoJSON）'
  try {
    const text = JSON.stringify(value)
    return text.length > 120 ? `${text.slice(0, 120)}…` : text
  } catch {
    return String(value)
  }
}

function formatDate(value) {
  const text = String(value || '').trim()
  if (!text) return ''
  const date = new Date(text)
  if (Number.isNaN(date.getTime())) return text.slice(0, 24)
  const pad = (n) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
}

function metaLine(review) {
  if (!review) return ''
  return [
    formatDate(review.createdAt),
    review.source ? `来源：${review.source}` : '',
    review.id ? `#${String(review.id).slice(0, 20)}` : ''
  ].filter(Boolean).join(' · ')
}

const featureReviews = computed(() => {
  if (!featureId.value) return []
  return reviewsById.value.get(featureId.value) || []
})

const attributeReviews = computed(() => featureReviews.value.filter((review) => !review.isGeometry))
const geometryReviews = computed(() => featureReviews.value.filter((review) => review.isGeometry))

const geometryStatus = computed(() => geometryReviews.value.map((review) => ({
  id: review.id,
  ok: Boolean(review.gate && review.gate.applicable),
  reason: (review.gate && review.gate.reason) || review.geometryWarning || '几何校验未通过',
  warning: review.geometryWarning || '',
  points: (review.gate && review.gate.points) || 0,
  meta: metaLine(review)
})))

const baseRows = computed(() => {
  const feature = selected.value
  if (!feature) return []
  const props = pickPublicProperties(feature.properties || {})
  return PUBLIC_FEATURE_FIELDS.map((field) => {
    const raw = Object.prototype.hasOwnProperty.call(props, field) ? props[field] : (feature[field] ?? null)
    let value = formatPublicValue(raw)
    if (field === 'level') value = raw == null || raw === '' ? '—' : (LEVEL_LABEL[String(raw)] || String(raw))
    else if (field === 'year') value = raw == null || raw === '' ? '—' : `${raw} 年`
    return {
      key: field,
      label: PUBLIC_FEATURE_LABELS[field] || field,
      value,
      field
    }
  })
})

function revisionMatchesRow(review, row) {
  if (!review || review.isGeometry) return false
  const field = String(review.field || '').trim()
  if (!field) return false
  if (row.field) return FIELD_ALIASES[row.field]?.includes(field) || field === row.field
  return false
}

const detailRows = computed(() => {
  const rows = baseRows.value
  if (!revisionsActive.value || !attributeReviews.value.length) {
    return rows.map((row) => ({ ...row, revised: false, original: null }))
  }
  return rows.map((row) => {
    let match = null
    for (let i = attributeReviews.value.length - 1; i >= 0; i--) {
      if (revisionMatchesRow(attributeReviews.value[i], row)) {
        match = attributeReviews.value[i]
        break
      }
    }
    if (!match) return { ...row, revised: false, original: null }
    let revisedValue = formatValue(match.newValue)
    if (row.field === 'level') revisedValue = LEVEL_LABEL[String(match.newValue)] || revisedValue
    else if (row.field === 'year' && match.newValue != null && String(match.newValue).trim() !== '') revisedValue = `${match.newValue} 年`
    return {
      ...row,
      revised: true,
      original: row.value,
      value: revisedValue
    }
  })
})

const baseName = computed(() => selected.value?.name || '')
const nameRevision = computed(() => {
  if (!revisionsActive.value) return null
  for (let i = featureReviews.value.length - 1; i >= 0; i--) {
    const review = featureReviews.value[i]
    if (!review.isGeometry && /^(name|名称)$/i.test(review.field || '') && typeof review.newValue === 'string' && review.newValue.trim()) {
      return review
    }
  }
  return null
})
const displayName = computed(() => (nameRevision.value ? nameRevision.value.newValue.trim() : baseName.value))

const cluesHref = computed(() => {
  const feature = selected.value
  if (!feature) return ''
  const params = new URLSearchParams()
  const y = Number(year.value) || Number(feature.year) || ''
  params.set('year', String(y))
  const lv = feature.level || level.value
  params.set('level', String(lv))
  let prov = ''
  if (lv === 'province') {
    prov = /^\d{6}$/.test(String(feature.code || '')) ? String(feature.code) : ''
  } else {
    prov = provinceCodeOfFeature(feature)
  }
  if (!prov && province.value && province.value !== 'all') prov = String(province.value)
  if (!prov) prov = 'all'
  params.set('province', prov)
  params.set('featureId', feature.featureId)
  params.set('name', displayName.value || feature.name || '')
  return `/clues/?${params.toString()}`
})

const editHref = computed(() => {
  const feature = selected.value
  // 仅名录要素边界待核，默认不提供编辑入口，避免把待核名录当作真实边界修改
  if (!feature || selectedIsCatalogueOnly.value) return ''
  // 概览帧同样可以进入修订页：编辑页/TopologyEditor 自行按 featureId 拉取原始精度
  // 并在 precision !== 'native' 时拒绝，概览不会被当作可提交几何；这里不隐藏入口，
  // 避免用户在全国概览下失去“提供线索/协作修订”通道。
  const params = new URLSearchParams()
  params.set('year', String(year.value || feature?.year || ''))
  params.set('level', String(feature?.level || level.value))
  const prov = feature?.provinceCode || (feature?.level === 'province' ? feature.code : '') || province.value
  if (prov && /^\d{6}$/.test(String(prov))) params.set('province', String(prov))
  if (feature?.featureId) params.set('featureId', feature.featureId)
  return `/edit/?${params.toString()}`
})

const compareToYear = computed(() => {
  const current = Number(year.value) || 2026
  return current < 2026 ? current + 1 : current - 1
})

const compareHref = computed(() => {
  const params = new URLSearchParams()
  const current = Number(year.value) || 2026
  params.set('year', String(current))
  params.set('to', String(compareToYear.value))
  params.set('level', level.value)
  let prov = ''
  if (level.value === 'province') {
    const feature = selected.value
    if (feature && /^\d{6}$/.test(feature.code)) prov = feature.code
    else if (/^\d{6}$/.test(province.value)) prov = province.value
    else prov = 'all'
  } else {
    prov = province.value === 'all' ? 'all' : (/^\d{6}$/.test(province.value) ? province.value : 'all')
  }
  params.set('province', prov)
  return `/compare/?${params.toString()}`
})

async function copyLink() {
  if (shareTimer) clearTimeout(shareTimer)
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(window.location.href)
    } else {
      throw new Error('clipboard unavailable')
    }
    shareMessage.value = '链接已复制'
  } catch {
    shareMessage.value = '复制失败，请手动复制地址栏链接'
  }
  shareTimer = setTimeout(() => {
    shareMessage.value = ''
    shareTimer = null
  }, 2200)
}

function onLevelClick(value) {
  setLevel(value)
}

// 地图工作区固定为可用视高，锁定页面滚动，避免选择/滚动后年份、工具、精度角标跑出屏幕
let previousBodyOverflow = ''
function lockWorkspaceScroll() {
  if (typeof document === 'undefined' || !document.body) return
  previousBodyOverflow = document.body.style.overflow
  document.body.style.overflow = 'hidden'
}
function unlockWorkspaceScroll() {
  if (typeof document === 'undefined' || !document.body) return
  document.body.style.overflow = previousBodyOverflow
}

watch(
  () => nativeContract.value?.rootVersion || '',
  (next, previous) => {
    if (!next || !previous || next === previous || !booted.value) return
    // 根切换：旧根计数立即清空，按当前年份/新绑定根重新取 scoped meta；
    // 旧根在途响应由 API 的 version/epoch 校验丢弃，不跨根显示。
    // 父属关系同样按 rootVersion 隔离：清空缓存与旧映射，禁止复用 stale 关系。
    parentRelationLoader.clearCache()
    resetDrillRelation()
    if (drillParent.value && drillParent.value.level === 'prefecture' && level.value === 'county') {
      loadFeatures({ force: true })
    }
    loadNativeLevelCounts(year.value, catalogCtrl?.signal)
  }
)

onMounted(() => {
  window.addEventListener('popstate', onPopState)
  window.addEventListener('keydown', onGlobalKey)
  lockWorkspaceScroll()
  boot()
})

onBeforeUnmount(() => {
  coverageSeq += 1
  coverageCtrl?.abort()
  unmounted = true
  catalogSeq += 1
  featureSeq += 1
  reviewSeq += 1
  unlockWorkspaceScroll()
  window.removeEventListener('popstate', onPopState)
  window.removeEventListener('keydown', onGlobalKey)
  locateSeq += 1
  if (searchRemoteCtrl) searchRemoteCtrl.abort()
  if (searchRemoteTimer) clearTimeout(searchRemoteTimer)
  yearsCtrl?.abort()
  catalogCtrl?.abort()
  nativeCountsSeq += 1
  featureCtrl?.abort()
  reviewCtrl?.abort()
  pendingAuxLoads = null
  preloadedNativeCounts = null
  if (reviewDeferTimer) {
    clearTimeout(reviewDeferTimer)
    reviewDeferTimer = null
  }
  reviewDeferToken += 1
  // 卸载后不保留任何已提交几何/键，迟到响应由各 seq 守卫丢弃。
  features.value = []
  featuresKey.value = ''
  cancelSupplement()
  stopPlay()
  if (scrubTimer) clearTimeout(scrubTimer)
  if (shareTimer) clearTimeout(shareTimer)
  if (fitResetTimer) clearTimeout(fitResetTimer)
})
</script>

<template>
  <section class="atlas" aria-label="CTAmap 年度地图工作台">
    <!-- 左侧工作栏 -->
    <aside class="rail" aria-label="地图控制">
      <header class="rail__head">
        <h1 class="rail__title">年度地图</h1>
      </header>

      <div class="rail__group rail__group--level">
        <span class="rail__label">层级</span>
        <div class="seg" role="group" aria-label="行政层级">
          <button
            v-for="item in LEVELS"
            :key="item.key"
            type="button"
            class="seg__btn"
            :class="{ 'is-active': level === item.key }"
            :aria-pressed="level === item.key"
            :title="levelButtonTitle(item.key)"
            @click="onLevelClick(item.key)"
          >
            {{ item.label }}
            <span v-if="levelCount(item.key) != null" class="seg__count">{{ levelCount(item.key) }}</span>
          </button>
        </div>
      </div>

      <div class="rail__summary" data-testid="atlas-scope-summary" role="note" aria-live="polite">
        <p class="rail__summary-scope">{{ currentScopeLabel }}</p>
        <UnitCountSummary
          v-if="unitSummaryState.mode === 'shared'"
          :year="year"
          :level="level"
          :scope="unitSummaryState.scope"
          :features="features"
          shared
          compact
        />
        <UnitCountSummary
          v-else-if="unitSummaryState.mode === 'local'"
          :year="year"
          :level="level"
          :features="unitSummaryState.features"
          :loading="loading || featuresLoading"
          :error="featuresError || ''"
          compact
        />
        <p v-else-if="unitSummaryState.mode === 'loading'" class="rail__summary-state rail__summary-state--loading">当前范围统计读取中…</p>
        <p v-else class="rail__summary-state" :class="`rail__summary-state--${unitSummaryState.mode}`">{{ unitSummaryState.text }}</p>
      </div>

      <div v-if="level !== 'province' || activeProvince !== 'all'" class="rail__group rail__group--province">
        <label class="rail__label" for="atlas-province">省份</label>
        <div class="select-wrap">
          <select
            id="atlas-province"
            class="select"
            :value="province"
            :disabled="!provinceOptions.length"
            @change="onProvinceSelect"
          >
            <option v-if="!provinceOptions.length" value="">暂无可选省份</option>
            <option v-for="option in provinceOptions" :key="option.code" :value="option.code">
              {{ option.code === 'all' ? '全国' : `${option.name}（${option.code}）` }}
            </option>
          </select>
        </div>
      </div>

      <div v-if="drillParent && drillBackTarget" class="drill-rail" role="navigation" aria-label="下钻返回路径">
        <span class="drill-rail__scope">{{ drillLevelLabel(drillParent.level) }}：{{ drillParentName }}</span>
        <button type="button" class="drill-rail__back" @click="backFromDrill">← {{ drillBackTarget.label }}</button>
      </div>
      <p v-if="drillNotice && !loading && !drillRelationLoading && !drillParentLoading" class="drill-rail__notice" role="status">{{ drillNotice }}</p>

      <div class="rail__group rail__group--search">
        <label class="rail__label" for="atlas-search">查找</label>
        <div ref="searchWrap" class="search">
          <svg class="search__icon" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <circle cx="7" cy="7" r="4.6" stroke="currentColor" stroke-width="1.5" />
            <path d="M10.6 10.6 14 14" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" />
          </svg>
          <input
            id="atlas-search"
            ref="searchInput"
            v-model="searchQuery"
            class="search__input"
            type="text"
            maxlength="48"
            autocomplete="off"
            spellcheck="false"
            placeholder="名称或代码"
            role="combobox"
            aria-autocomplete="list"
            aria-controls="atlas-search-results"
            :aria-expanded="searchOpen && Boolean(searchQuery.trim())"
            :aria-activedescendant="searchOpen && searchResults[searchActive] ? `atlas-search-option-${searchActive}` : undefined"
            @input="onSearchInput"
            @focus="onSearchFocus"
            @blur="onSearchBlur"
            @keydown="onSearchKeydown"
          />
          <button
            v-if="searchQuery"
            type="button"
            class="search__clear"
            title="清空检索"
            aria-label="清空检索"
            @mousedown.prevent
            @click="clearSearch"
          >
            <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <path d="M4.4 4.4l7.2 7.2M11.6 4.4l-7.2 7.2" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" />
            </svg>
          </button>
          <div
            v-if="searchOpen && searchQuery.trim()"
            id="atlas-search-results"
            class="search__panel"
            role="listbox"
          >
            <div v-if="searchRemoteErrorVisible" class="search__error" role="alert" data-testid="atlas-search-error">
              <span>{{ searchRemoteError }}</span>
              <button type="button" class="search__retry" @mousedown.prevent @click="retrySearch">重试</button>
            </div>
            <p v-if="searchPending && !searchResults.length" class="search__empty" role="status" data-testid="atlas-search-loading">加载中…</p>
            <p v-else-if="!searchResults.length && !searchRemoteErrorVisible" class="search__empty" data-testid="atlas-search-empty">无匹配结果</p>
            <button
              v-for="(item, index) in searchResults"
              :key="item.featureId"
              :id="`atlas-search-option-${index}`"
              type="button"
              class="search__item"
              :class="{ 'is-active': index === searchActive }"
              role="option"
              :aria-selected="index === searchActive"
              @mousedown.prevent
              @mouseenter="searchActive = index"
              @click="selectSearchResult(item)"
            >
              <span class="search__name">{{ item.name || item.code }}</span>
              <span class="search__meta">{{ item.code }}<template v-if="item.kind"> · {{ item.kind }}</template></span>
            </button>
          </div>
        </div>
      </div>

      <div class="rail__utils">
        <RegionExport
          :year="year || ''"
          :level="level"
          :province="activeProvince"
          :feature-id="selectedId"
          :feature="selected"
        />
        <a class="rail__link" :href="compareHref" :title="`与 ${compareToYear} 年双年对比`" :aria-label="`与 ${compareToYear} 年双年对比`">双年对比</a>
      </div>

      <section v-if="level === 'county' && (parentItems.length || prefectureItems.length || researchCoverage || researchError)" class="coverage-panel" aria-label="参考范围">
        <header class="coverage-panel__head">
          <h2 class="coverage-panel__title">参考范围</h2>
          <span v-if="localResearch && Number(year) >= 1949 && Number(year) <= 1979" class="coverage-tag">{{ year }} · 研究模式</span>
        </header>
        <div v-if="parentItems.length || prefectureItems.length" class="coverage-item">
          <p class="coverage-item__note">斜纹表示当年省级或地级概览范围。县界待核，点击可查看上级。</p>
        </div>
        <template v-if="localResearch && Number(year) >= 1949 && Number(year) <= 1979">
          <div class="coverage-item coverage-item--research">
            <p class="coverage-item__note">橙色为受保护名录参考，按当年省界概览裁切。边界与归属待核，不可编辑、导出或计入正式统计。</p>
            <p v-if="researchError" role="status" class="coverage-item__error">{{ researchError }}</p>
            <details v-if="researchCoverage" class="research-find">
              <summary>
                <span>查询研究名录</span>
                <small>{{ researchFeatures.length }} 条</small>
              </summary>
              <div class="research-find__body">
                <p class="coverage-item__note">选择条目可看未裁切轮廓或缺界说明。</p>
                <input v-model="researchQuery" class="research-find__input" type="text" aria-label="查询研究名录" placeholder="县名、省名或代码" />
                <ul v-if="researchList.length" class="coverage-list">
                  <li v-for="f in researchList" :key="f.featureId">
                    <button type="button" @click="selectReference('research', f.featureId)">{{ f.provinceName }} · {{ f.prefectureName }} · {{ f.name }}{{ f.geometry ? '' : '（无几何）' }}</button>
                  </li>
                </ul>
                <p v-else class="coverage-empty">无匹配研究记录</p>
              </div>
            </details>
          </div>
        </template>
        <div v-if="referenceSelection" role="region" aria-label="参考对象详情" class="coverage-detail">
          <header class="coverage-detail__head">
            <span>参考详情</span>
            <button type="button" class="coverage-detail__close" @click="referenceSelection = null" aria-label="关闭参考说明">关闭</button>
          </header>
          <template v-if="referenceSelection.kind === 'province'"><b>{{ referenceSelection.year }} 年 {{ referenceSelection.name }}</b><p>省级概览参考，县级边界待核；该区域不是县级单元。</p></template>
          <template v-else-if="referenceSelection.kind === 'prefecture'"><b>{{ referenceSelection.year }} 年 {{ referenceSelection.provinceName }} · {{ referenceSelection.name }}</b><p>地级简化参考范围，县界待核；不能据此认定县级边界。</p></template>
          <template v-else>
            <b>{{ referenceSelection.year }} 年 {{ referenceSelection.name }}</b>
            <p>{{ referenceSelection.provinceName }} · {{ referenceSelection.prefectureName || '上级未提供' }} · {{ referenceSelection.code }}</p>
            <p v-if="!referenceSelection.geometry">原记录无几何，未绘制边界。</p>
            <template v-else>
              <p>以下轮廓未按省界裁切，可能错位，仅供核查，不能作为历史县界。</p>
              <svg v-if="referenceOutline" class="coverage-outline" :viewBox="referenceOutline.viewBox" preserveAspectRatio="xMidYMid meet" role="img" :aria-label="`${referenceSelection.name} 未按省界裁切的研究参考轮廓`">
                <path :d="referenceOutline.d" fill="#f3d6ad" fill-rule="evenodd" stroke="#9b541f" stroke-width="1.5" stroke-dasharray="5 3" vector-effect="non-scaling-stroke" />
              </svg>
              <p v-else>该记录的几何暂无法绘制，请查核数据。</p>
            </template>
            <p>核查备注：{{ referenceSelection.note || '未提供' }}</p>
          </template>
        </div>
      </section>
      <div class="rail__legend" role="group" aria-label="图例">
        <span class="legend__item"><i class="legend__swatch legend__swatch--original"></i>原始几何</span>
        <span class="legend__item"><i class="legend__swatch legend__swatch--boundary"></i>边界</span>
        <span class="legend__item"><i class="legend__swatch legend__swatch--maritime"></i>十段线（参考）</span>
        <span v-if="revisionsActive" class="legend__item"><i class="legend__swatch legend__swatch--local"></i>协作修订</span>
      </div>

      <div v-if="yearsWarning" class="rail__warn">{{ yearsWarning }}</div>
      <div v-if="catalogError" class="rail__warn" role="status">{{ catalogError }}</div>

      <div v-if="notes.length" class="rail__notes">
        <details>
          <summary>
            <span>说明</span>
            <small>{{ notes.length }} 项</small>
          </summary>
          <div class="rail__notes-body">
            <p v-for="note in notes" :key="note.key" class="note">
              <b>{{ note.label }}</b>
              <span class="note__text">{{ note.text }}</span>
            </p>
          </div>
        </details>
      </div>
    </aside>

    <!-- 地图舞台 -->
    <div class="stage" :class="{ 'has-detail': Boolean(selected) && !changesOpen, 'has-changes': changesOpen, 'has-drill': drillActive }">
      <MapCanvas
        ref="mapRef"
        :items="items"
        :reference-parents="activeProvince === 'all' ? parentItems : []"
        :clip-parents="parentItems"
        :reference-prefectures="prefectureItems"
        :research-items="researchItems"
        @reference-select="selectReference"
        :bbox="mapBBox"
        :fit-key="viewFitKey"
        :national="activeProvince === 'all'"
        :selected-id="featureId"
        :hover-id="hoverId"
        :show-revisions="revisionsActive"
        :revision-items="revisionScene.items"
        :revised-ids="attributeRevisedIds"
        :name-overrides="nameOverrides"
        @select="selectFeature"
        @drill="onMapDrill"
        @hover="hoverId = $event"
        @viewport-change="onViewportChange"
      />

      <div v-if="loading || nativeLoading" class="stage__progress" aria-hidden="true"><i></i></div>

      <div class="stage__top-left">
      <div class="stage__year" aria-live="polite">
        <span class="stage__year-num">{{ year || '—' }}</span>
        <div class="stage__year-meta">
          <span class="stage__year-unit">年 · {{ levelLabel }}</span>
          <span class="stage__year-sub">
            <template v-if="loading">加载中…</template>
            <template v-else>{{ selectableFeatures.length }} 个单元</template>
          </span>
          <span v-if="catalogInherited" class="tag tag--amber">继承自 {{ catalogSourceYear ?? '—' }} 年</span>
          <span
            class="tag precision-tag"
            :class="`precision-tag--${precisionInfo.key}`"
            :title="precisionInfo.title"
          >{{ precisionInfo.label }}</span>
          <span
            v-if="precisionInfo.note"
            class="stage__precision-note"
            role="status"
            :title="precisionInfo.title"
          >{{ precisionInfo.note }}</span>
          <button
            v-if="precisionInfo.key === 'overview_failed'"
            type="button"
            class="stage__precision-retry"
            data-testid="atlas-precision-retry"
            :title="precisionInfo.title"
            @click="retryOverviewUpgrade"
          >重试</button>
        </div>
      </div>

      <div
        v-if="qualityFlags.length || catalogueOnlyCount"
        class="stage__quality"
        role="note"
        aria-label="数据质量提示"
      >
        <p
          v-for="flag in qualityFlags"
          :key="flag.key"
          class="stage__quality-item"
          :class="`stage__quality-item--${flag.tone}`"
          :title="flag.text"
        >
          <b>{{ flag.title }}</b>{{ flag.text }}
          <a
            v-if="flag.clue && qualityCluesHref"
            class="stage__quality-link"
            :href="qualityCluesHref"
          >提供线索</a>
        </p>
        <div
          v-if="catalogueOnlyCount"
          class="stage__quality-item stage__quality-item--warn stage__quality-item--catalogue"
          title="仅名录要素只有名录与属性，边界待核，默认不作为真实边界绘制"
        >
          <div class="stage__quality-line">
            <b>仅名录，边界待核</b>
            <span class="stage__quality-counts">名录 {{ catalogueOnlyCount }} 条 · 无几何 {{ noGeometryCount }} 条 · 实绘 {{ drawnCount }} 条</span>
          </div>
          <div class="stage__quality-foot">
            <span class="stage__quality-note">仅名录与属性，默认不绘制，也不用于定位或编辑。</span>
            <label class="stage__quality-toggle">
              <input v-model="showCatalogueReference" type="checkbox" />
              查看仅名录原始参考
            </label>
          </div>
        </div>
      </div>
      </div>

      <div class="tools" role="toolbar" aria-label="地图工具">
        <div class="tools__group" role="group" aria-label="缩放与复位">
          <button type="button" class="tool" title="放大" aria-label="放大地图" @click="mapRef?.zoomIn()">
            <svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M8 3v10M3 8h10" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" /></svg>
          </button>
          <button type="button" class="tool" title="缩小" aria-label="缩小地图" @click="mapRef?.zoomOut()">
            <svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M3 8h10" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" /></svg>
          </button>
          <button type="button" class="tool" title="复位全图" aria-label="复位全图" @click="mapRef?.fit()">
            <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <path d="M2.6 6V2.6H6M10 2.6h3.4V6M13.4 10v3.4H10M6 13.4H2.6V10" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" />
            </svg>
          </button>
        </div>
        <button
          type="button"
          class="tool tool--switch"
          :class="{ 'is-on': revisionsActive }"
          :disabled="!toggleAvailable"
          :aria-pressed="revisionsActive"
          :title="revisionTitle"
          @click="toggleRevision"
        >
          <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <path d="M2.4 8h11.2" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-dasharray="3 2.4" />
            <circle cx="8" cy="8" r="2.4" fill="currentColor" />
          </svg>
          <span class="tool__label">协作修订</span>
          <span v-if="revisionCount" class="tool__count">{{ revisionCount }}</span>
          <span class="switch" aria-hidden="true"><i></i></span>
        </button>
        <button
          type="button"
          class="tool tool--changes"
          :class="{ 'is-on': changesOpen }"
          :aria-expanded="changesOpen"
          aria-controls="atlas-changes-dock"
          title="区划变更"
          aria-label="区划变更面板"
          @click="toggleChanges"
        >
          <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <circle cx="8" cy="8.4" r="5.2" stroke="currentColor" stroke-width="1.5" />
            <path d="M8 5.6v2.8l2.2 1.3" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" />
            <path d="M13.2 2.6v3h-3" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
          <span class="tool__label">区划变更</span>
        </button>
        <button
          type="button"
          class="tool"
          :class="{ 'is-on': showNotes }"
          :aria-expanded="showNotes"
          title="数据与使用说明"
          aria-label="数据与使用说明"
          @click="showNotes = !showNotes"
        >
          <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <circle cx="8" cy="8" r="6" stroke="currentColor" stroke-width="1.5" />
            <path d="M8 7.2v3.6" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" />
            <circle cx="8" cy="5" r="0.85" fill="currentColor" />
          </svg>
          <span class="tool__label">说明</span>
        </button>
        <button
          type="button"
          class="tool"
          title="复制当前链接"
          aria-label="复制当前页面链接"
          @click="copyLink"
        >
          <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <path d="M6.6 9.4a3 3 0 0 0 4.2 0l1.8-1.8a3 3 0 0 0-4.2-4.2l-.8.8" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" />
            <path d="M9.4 6.6a3 3 0 0 0-4.2 0L3.4 8.4a3 3 0 0 0 4.2 4.2l.8-.8" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" />
          </svg>
          <span class="tool__label">分享</span>
        </button>
      </div>

      <Transition name="fade">
        <div v-if="shareMessage" class="toast" role="status" aria-live="polite">{{ shareMessage }}</div>
      </Transition>

      <div v-if="loading && !features.length && !emptyState" class="stage__loading" role="status" aria-live="polite">
        <span class="spinner" aria-hidden="true"></span>
        <span>正在加载 {{ year || '' }} 年{{ levelLabel }}数据…</span>
      </div>

      <div v-if="emptyState" class="stage__state" :class="`stage__state--${emptyState.kind}`" role="status">
        <svg class="stage__state-icon" viewBox="0 0 48 48" fill="none" aria-hidden="true">
          <path d="M8 13.5 18 9l12 5 10-4.5v24L30 38l-12-5-10 4.5z" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round" />
          <path d="M18 9v24M30 14v24" stroke="currentColor" stroke-width="1.3" opacity="0.55" />
        </svg>
        <h3>{{ emptyState.title }}</h3>
        <p>{{ emptyState.text }}</p>
        <button v-if="emptyState.canRetry" type="button" class="state__btn" @click="retry">重试</button>
      </div>

      <!-- 数据说明面板 -->
      <div v-if="showNotes" class="info-backdrop" @click="showNotes = false"></div>
      <Transition name="fade">
        <section v-if="showNotes" ref="notesDialog" class="info" role="dialog" aria-modal="true" aria-label="数据与使用说明" tabindex="-1" @keydown="onNotesKeydown">
          <header class="info__head">
            <h3>数据与使用说明</h3>
            <button ref="notesClose" type="button" class="info__close" aria-label="关闭说明" title="关闭说明" @click="showNotes = false">
              <svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M4.4 4.4l7.2 7.2M11.6 4.4l-7.2 7.2" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" /></svg>
            </button>
          </header>
          <div class="info__body">
            <p v-if="yearsWarning" class="info__note info__note--warn">{{ yearsWarning }}</p>
            <p v-if="catalogError" class="info__note info__note--warn"><b>地图目录</b>{{ catalogError }}</p>
            <p v-for="note in notes" :key="note.key" class="info__note">
              <b>{{ note.label }}</b>{{ note.text }}
            </p>
            <p class="info__note">
              <b>协作修订</b>已接受的修订以琥珀色显示，非原始研究数据。
            </p>
            <p v-if="reviewsError" class="info__note info__note--warn">
              <b>协作修订</b>{{ reviewsError }}（地图仍可查看）
            </p>
            <p v-else-if="reviewsLoading" class="info__note">
              <b>协作修订</b>加载中…
            </p>
            <p class="info__note">
              <b>精度说明</b>“原始精度”表示当前显示原始坐标，部分早年历史几何属于参考重建，不等同测绘真值。“概览”表示全国低缩放时先显示的简化底图（非原始坐标，不用于导出/下载/审查提交），放大到可见省或选择省份后自动替换为原始精度；概览缺失或原始精度无法取得时提示“暂时未能加载”或“范围过大”。
            </p>
            <div class="info__keys" aria-hidden="true">
              <span><kbd>/</kbd> 检索</span>
              <span><kbd>+</kbd><kbd>−</kbd> 缩放</span>
              <span><kbd>0</kbd> 复位</span>
              <span><kbd>Esc</kbd> 取消选择</span>
            </div>
          </div>
        </section>
      </Transition>

      <!-- 底部时间轴 -->
      <div class="timeline" :class="{ 'is-playing': playing }" role="group" aria-label="年份时间轴">
        <button
          type="button"
          class="timeline__play"
          :aria-label="playing ? '暂停年份播放' : (yearIndex >= years.length - 1 ? '已是最新年份' : '播放年份变化')"
          :title="playing ? '暂停' : (yearIndex >= years.length - 1 ? '已是最新年份' : '逐年播放')"
          :disabled="playDisabled"
          @click="togglePlay"
        >
          <svg v-if="!playing" viewBox="0 0 16 16" aria-hidden="true"><path d="M4.8 2.9v10.2L13 8z" fill="currentColor" /></svg>
          <svg v-else viewBox="0 0 16 16" aria-hidden="true"><rect x="3.6" y="2.9" width="3.1" height="10.2" rx="0.6" fill="currentColor" /><rect x="9.3" y="2.9" width="3.1" height="10.2" rx="0.6" fill="currentColor" /></svg>
        </button>
        <button
          type="button"
          class="timeline__speed"
          :aria-label="`播放速度 ${playSpeed} 倍，点击切换`"
          title="切换播放速度（1×、2×、4×）"
          @click="cyclePlaySpeed"
        >{{ playSpeed }}×</button>
        <div class="timeline__main">
          <div class="timeline__slider-wrap">
            <input
              class="timeline__range"
              type="range"
              min="0"
              :max="Math.max(0, years.length - 1)"
              step="1"
              :value="sliderIndex"
              :disabled="years.length < 2"
              :style="{ '--pct': `${yearPct}%` }"
              aria-label="选择年份"
              :aria-valuetext="`${scrubYear || year || ''} 年`"
              @input="onSliderInput"
              @change="onSliderChange"
            />
            <div class="timeline__ticks" aria-hidden="true">
              <span
                v-for="tick in ticks"
                :key="tick.year"
                :class="{ 'is-current': tick.year === year }"
                :style="{ left: `${tick.pct}%` }"
              >{{ tick.year }}</span>
            </div>
          </div>
        </div>
        <span class="timeline__now" aria-hidden="true">{{ scrubYear || year || '—' }}<small>年</small></span>
      </div>

      <!-- 要素详情抽屉：变更面板展开时不渲染，避免挤压主图与工具 -->
      <aside v-if="selected && !changesOpen" ref="detailPanel" class="detail" aria-label="区划详情" tabindex="-1">
          <header class="detail__head">
            <span class="detail__crumb">{{ levelLabel }} <i>/</i> {{ year }} 年</span>
            <button type="button" class="detail__close" aria-label="关闭详情" title="关闭详情" @click="clearSelection">
              <svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M4.4 4.4l7.2 7.2M11.6 4.4l-7.2 7.2" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" /></svg>
            </button>
          </header>

          <div class="detail__scroll">
            <div class="detail__title">
              <h2>{{ displayName || selected.code || selected.featureId }}</h2>
              <span
                v-if="selectedIsCatalogueOnly"
                class="tag tag--warn detail__badge"
                title="仅名录要素只有名录与属性，边界待核，默认不作为真实边界绘制"
              >仅名录 · 边界待核</span>
              <span v-if="nameRevision" class="tag tag--amber">协作修订</span>
            </div>
            <p v-if="nameRevision" class="detail__orig-name">原始名称：{{ baseName }}</p>
            <AtlasEventLinks
              :feature="selected"
              :display-name="displayName"
              @name-search="openChangesFromDetail"
            />
            <p class="detail__sub">
              <code>{{ selected.code || selected.featureId }}</code>
              <span v-if="selected.kind" class="detail__kind">{{ selected.kind }}</span>
            </p>

            <div
              class="prov"
              :class="revisionsActive && featureReviews.length ? 'prov--local' : 'prov--raw'"
            >
              <span class="prov__dot" aria-hidden="true"></span>
              <div class="prov__text">
                <template v-if="revisionsActive && featureReviews.length">
                  <strong>含协作修订</strong>
                  <small>修订内容单独标示，原始数据保留</small>
                </template>
                <template v-else>
                  <strong>CTAmap {{ selected.year }} 年</strong>
                  <small v-if="catalogInherited">继承自 {{ catalogSourceYear ?? '—' }} 年</small>
                  <small v-else-if="featureReviews.length">有 {{ featureReviews.length }} 条修订未叠加</small>
                </template>
              </div>
            </div>

            <dl class="facts">
              <div
                v-for="row in detailRows"
                :key="row.key"
                class="fact"
                :class="{ 'fact--revised': row.revised }"
              >
                <dt>{{ row.label }}</dt>
                <dd>
                  <span class="fact__value">{{ row.value }}</span>
                  <em v-if="row.revised" class="tag tag--amber">协作修订</em>
                  <small v-if="row.revised && row.original != null" class="fact__old">原始：{{ row.original }}</small>
                </dd>
              </div>
            </dl>

            <p v-if="!revisionsActive && featureReviews.length" class="detail__hint">
              有 {{ featureReviews.length }} 条修订，开启“协作修订”查看。
            </p>
            <p v-if="reviewsError && !revisionsActive" class="detail__hint detail__hint--warn">
              协作修订暂不可用。
            </p>

            <template v-if="revisionsActive">
              <section v-if="geometryStatus.length" class="revisions">
                <h3 class="revisions__title">几何修订 <small>协作修订</small></h3>
                <div v-for="item in geometryStatus" :key="item.id" class="rev">
                  <p class="rev__field">
                    <span>{{ fieldLabel('geometry') }}</span>
                    <em class="tag" :class="item.ok ? 'tag--amber' : 'tag--warn'">{{ item.ok ? '已校验并叠加' : '未叠加' }}</em>
                  </p>
                  <p v-if="item.ok" class="rev__line">
                    已校验并叠加（{{ item.points }} 个顶点）
                  </p>
                  <p v-else class="rev__line rev__line--warn">{{ item.reason }}</p>
                  <p v-if="item.ok && item.warning" class="rev__line rev__line--warn">提示：{{ item.warning }}</p>
                  <p class="rev__meta">{{ item.meta }}</p>
                </div>
              </section>

              <section v-if="attributeReviews.length" class="revisions">
                <h3 class="revisions__title">属性修订 <small>协作修订</small></h3>
                <article v-for="review in attributeReviews" :key="review.id" class="rev">
                  <p class="rev__field">
                    <span>{{ fieldLabel(review.field) }}</span>
                  </p>
                  <p class="rev__line">
                    <span class="rev__old">{{ formatValue(review.oldValue) }}</span>
                    <span class="rev__arrow" aria-hidden="true">→</span>
                    <span class="rev__new">{{ formatValue(review.newValue) }}</span>
                  </p>
                  <p v-if="review.reason" class="rev__reason">{{ review.reason }}</p>
                  <p class="rev__meta">{{ metaLine(review) }}</p>
                </article>
              </section>

              <p v-if="featureReviews.length" class="detail__foot-note">
                未标注“协作修订”的内容为原始研究数据。
              </p>
            </template>
          </div>

          <footer class="detail__actions">
            <p v-if="selectedIsCatalogueOnly" class="detail__hint detail__hint--warn">
              仅名录，边界待核：默认不作为真实边界定位或编辑，仅展示名录与属性。
            </p>
            <a v-if="editHref" class="btn btn--primary" :href="editHref">协作修订</a>
            <a class="btn btn--quiet" :href="cluesHref" title="为所选区划提供资料线索">提供线索</a>
            <div v-if="!selectedIsCatalogueOnly" class="detail__export">
              <RegionExport
                :year="year || ''"
                :level="selected.level || level"
                :province="(selected.level || level) === 'province' ? 'all' : (selectedProvinceCode || province)"
                :feature-id="selected.featureId"
                :feature="selected"
                :selected-only="true"
              />
            </div>
            <button type="button" class="btn btn--quiet" title="复制当前页面链接" @click="copyLink">复制链接</button>
          </footer>
      </aside>

      <!-- 区划变更面板：与年度地图同工作区，默认收起，收起后保持挂载以保留选中事件 -->
      <Transition name="dock">
        <aside
          v-show="changesOpen"
          id="atlas-changes-dock"
          class="changes-dock"
          aria-label="区划变更"
        >
          <header class="changes-dock__head">
            <div class="changes-dock__title">
              <h2>区划变更</h2>
              <span class="changes-dock__hint">与年度地图联动</span>
            </div>
            <button
              type="button"
              class="changes-dock__close"
              aria-label="收起区划变更面板"
              title="收起区划变更面板"
              @click="closeChanges"
            >
              <svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M4.4 4.4l7.2 7.2M11.6 4.4l-7.2 7.2" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" /></svg>
            </button>
          </header>
          <div class="changes-dock__body">
            <Changes
              v-if="changesMounted"
              embedded
              :active="changesOpen"
              :map-year="year"
              :map-province="level === 'province' ? '' : province"
              @locate="locateFromChanges"
            />
          </div>
        </aside>
      </Transition>
    </div>
  </section>
</template>

<style scoped>
.coverage-panel {
  display: flex;
  flex-direction: column;
  gap: 7px;
  padding: 9px 10px;
  margin: 2px 0 0;
  background: #fff8ea;
  color: #483b25;
  font-size: 11.5px;
  line-height: 1.5;
  border: 1px solid #e5c996;
  border-radius: 10px;
}
.coverage-panel__head { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
.coverage-panel__title { margin: 0; font-size: 11px; font-weight: 700; letter-spacing: 0.08em; color: #6f4c1b; }
.coverage-tag { flex: none; padding: 1px 5px; border-radius: 4px; background: rgba(188, 120, 26, 0.14); color: #8a5a12; font-size: 10px; font-weight: 600; line-height: 1.5; white-space: nowrap; }
.coverage-item { display: grid; gap: 3px; padding-top: 7px; border-top: 1px solid rgba(189, 157, 103, 0.32); }
.coverage-item__note { margin: 0; overflow-wrap: anywhere; }
.coverage-item__error { margin: 0; color: #9b3b2e; }
.coverage-empty { margin: 0; padding: 4px 2px; font-size: 11px; color: #7a5523; }
.research-find { border: 1px solid rgba(189, 157, 103, 0.45); border-radius: 8px; background: rgba(255, 253, 248, 0.72); }
.research-find summary { display: flex; align-items: center; gap: 6px; min-height: 32px; padding: 5px 8px; border-radius: 8px; color: #6f4c1b; font-size: 11.5px; font-weight: 600; cursor: pointer; list-style: none; }
.research-find summary::-webkit-details-marker { display: none; }
.research-find summary::before { content: "＋"; flex: none; color: #9b541f; font-weight: 700; }
.research-find[open] summary::before { content: "－"; }
.research-find summary span { flex: 1; }
.research-find summary small { flex: none; font-size: 10.5px; font-weight: 400; color: #7a5523; }
.research-find summary:hover { background: rgba(188, 120, 26, 0.08); }
.research-find summary:focus-visible { outline: 2px solid #8a5a12; outline-offset: 1px; }
.research-find__body { display: grid; gap: 6px; padding: 0 8px 8px; }
.research-find__input { width: 100%; height: 32px; padding: 0 8px; box-sizing: border-box; border: 1px solid #d6b782; border-radius: 6px; background: #fffdf8; color: #483b25; font: inherit; font-size: 11.5px; }
.research-find__input:focus-visible { outline: 2px solid #8a5a12; outline-offset: 1px; }
.coverage-list { display: grid; gap: 3px; max-height: 148px; margin: 0; padding: 0; overflow-y: auto; list-style: none; }
.coverage-list button { width: 100%; padding: 4px 6px; border: 1px solid transparent; border-radius: 6px; background: transparent; color: #5a4428; font: inherit; font-size: 11px; line-height: 1.45; text-align: left; overflow-wrap: anywhere; cursor: pointer; }
.coverage-list button:hover { background: rgba(188, 120, 26, 0.1); }
.coverage-list button:focus-visible { outline: 2px solid #8a5a12; outline-offset: 1px; }
.coverage-detail { position: fixed; z-index: 80; top: max(80px, 10vh); right: 16px; width: min(360px, calc(100vw - 32px)); max-height: min(70vh, 620px); overflow: auto; box-sizing: border-box; padding: 0; background: #fff8ea; border: 1px solid #bd9d67; border-radius: 10px; box-shadow: 0 4px 18px rgba(30, 27, 20, 0.2); color: #483b25; }
.coverage-detail__head { position: sticky; top: 0; z-index: 1; display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 7px 10px 7px 12px; border-bottom: 1px solid #e5c996; background: #f7ecd6; color: #6f4c1b; font-size: 11.5px; font-weight: 700; }
.coverage-detail__close { min-height: 28px; padding: 2px 9px; border: 1px solid #bd9d67; border-radius: 6px; background: #fffdf8; color: #6f4c1b; font: inherit; font-size: 11px; cursor: pointer; }
.coverage-detail__close:hover { background: #f3e4c8; }
.coverage-detail__close:focus-visible { outline: 2px solid #8a5a12; outline-offset: 2px; }
.coverage-detail > b { display: block; margin: 10px 12px 4px; font-size: 13px; line-height: 1.45; }
.coverage-detail > p { margin: 6px 12px; font-size: 11.5px; line-height: 1.55; }
.coverage-detail > p:last-child { margin-bottom: 10px; }
.coverage-outline { display: block; width: calc(100% - 24px); height: 180px; margin: 8px 12px; box-sizing: border-box; background: #fffdf8; border: 1px solid #d6b782; }

/* ---------- 工作台骨架 ---------- */
.atlas {
  --rail-w: 272px;
  --detail-w: 348px;
  --atlas-hairline: rgba(20, 47, 64, 0.12);
  --atlas-hairline-strong: rgba(20, 47, 64, 0.2);
  --atlas-glass: rgba(250, 249, 245, 0.9);
  --atlas-glass-strong: rgba(250, 249, 245, 0.97);
  --atlas-shadow-soft: 0 1px 2px rgba(20, 47, 64, 0.04), 0 8px 22px rgba(20, 47, 64, 0.05);
  --atlas-shadow-drawer: -10px 0 28px rgba(20, 47, 64, 0.08);
  position: relative;
  display: grid;
  grid-template-columns: var(--rail-w) minmax(0, 1fr);
  height: calc(100dvh - var(--header-h, 72px));
  min-height: 560px;
  overflow: hidden;
  background: var(--paper, #faf9f5);
  color: var(--ink, #142f40);
  font-family: var(--font-sans, "Noto Sans SC", "PingFang SC", "Microsoft YaHei", sans-serif);
}

.rail {
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-height: 0;
  padding: 14px 14px 10px;
  overflow-y: auto;
  background: linear-gradient(180deg, #fbfaf6 0%, #f5f2ea 100%);
  border-right: 1px solid var(--atlas-hairline, rgba(20, 47, 64, 0.12));
  scrollbar-width: thin;
}

.rail__head {
  padding-bottom: 0;
}

.rail__title {
  margin: 0;
  font-family: var(--font-serif, "Noto Serif SC", "Songti SC", Georgia, serif);
  font-size: 21px;
  font-weight: 600;
  line-height: 1.15;
  letter-spacing: 0.01em;
}

.rail__title::after {
  content: "";
  display: block;
  width: 22px;
  height: 2px;
  margin-top: 7px;
  border-radius: 2px;
  background: var(--teal, #087f78);
  opacity: 0.85;
}

.rail__group {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.rail__group--level,
.rail__group--province,
.rail__group--search {
  display: grid;
  grid-template-columns: 30px minmax(0, 1fr);
  align-items: center;
  column-gap: 8px;
  row-gap: 0;
}

.rail__group--search .search,
.rail__group--province .select-wrap {
  min-width: 0;
}

.rail__group--level .rail__label,
.rail__group--province .rail__label,
.rail__group--search .rail__label {
  line-height: 1.2;
}

.rail__label {
  font-size: 11.5px;
  font-weight: 600;
  letter-spacing: 0.12em;
  color: var(--ink-muted, #566b74);
}

.seg {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 2px;
  padding: 3px;
  border: 1px solid rgba(20, 47, 64, 0.05);
  border-radius: 8px;
  background: rgba(20, 47, 64, 0.06);
}

.seg__btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 32px;
  padding: 0 4px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--ink-soft, #3c5766);
  font: inherit;
  font-size: 13px;
  cursor: pointer;
  white-space: nowrap;
  -webkit-tap-highlight-color: transparent;
  transition: background-color 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
}

.seg__btn:hover:not(.is-active) {
  color: var(--ink, #142f40);
  background: rgba(255, 253, 248, 0.62);
}

.seg__btn.is-active {
  background: #fffdf8;
  color: var(--ink, #142f40);
  font-weight: 600;
  box-shadow: inset 0 -2px 0 var(--teal, #087f78), 0 1px 2px rgba(20, 47, 64, 0.08);
}

.seg__btn:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}

.seg__count {
  font-family: var(--font-mono, "Cascadia Mono", Consolas, monospace);
  font-size: 10px;
  font-weight: 400;
  color: var(--ink-muted, #566b74);
}

.seg__btn.is-active .seg__count {
  color: var(--teal-deep, #05635e);
}

.select-wrap {
  position: relative;
}

.select-wrap::after {
  content: "";
  position: absolute;
  top: 50%;
  right: 11px;
  width: 6px;
  height: 6px;
  border-right: 1.5px solid var(--ink-soft, #3c5766);
  border-bottom: 1.5px solid var(--ink-soft, #3c5766);
  transform: translateY(-70%) rotate(45deg);
  pointer-events: none;
}

.select {
  width: 100%;
  height: 38px;
  padding: 0 30px 0 11px;
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: 8px;
  background: #fffdf8;
  color: var(--ink, #142f40);
  font: inherit;
  font-size: 13px;
  appearance: none;
  -webkit-appearance: none;
  cursor: pointer;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

.select:hover:not(:disabled) {
  border-color: rgba(20, 47, 64, 0.3);
}

.select:focus-visible {
  border-color: var(--teal, #087f78);
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 1px;
}

.select:disabled {
  opacity: 0.62;
  cursor: not-allowed;
}

.search {
  position: relative;
}

.search__icon {
  position: absolute;
  left: 11px;
  top: 50%;
  width: 15px;
  height: 15px;
  transform: translateY(-50%);
  color: var(--ink-muted, #566b74);
  pointer-events: none;
}

.search__input {
  width: 100%;
  height: 38px;
  padding: 0 34px 0 34px;
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: 8px;
  background: #fffdf8;
  color: var(--ink, #142f40);
  font: inherit;
  font-size: 13px;
  outline: none;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

.search__input::placeholder {
  color: var(--color-text-placeholder, #5e6f76);
}

.search__input:hover {
  border-color: rgba(20, 47, 64, 0.3);
}

.search__input:focus {
  border-color: var(--teal, #087f78);
  box-shadow: 0 0 0 3px rgba(8, 127, 120, 0.14);
}

.search__input:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 1px;
}

.search__clear {
  position: absolute;
  top: 50%;
  right: 5px;
  display: grid;
  place-items: center;
  width: 28px;
  height: 28px;
  transform: translateY(-50%);
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--ink-muted, #566b74);
  line-height: 1;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
}

.search__clear svg {
  width: 13px;
  height: 13px;
}

.search__clear:hover {
  background: rgba(8, 127, 120, 0.1);
  color: var(--teal-deep, #05635e);
}

.search__clear:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 1px;
}

.search__panel {
  position: absolute;
  top: calc(100% + 6px);
  left: 0;
  right: 0;
  z-index: 40;
  max-height: 260px;
  padding: 6px;
  overflow-y: auto;
  border: 1px solid var(--atlas-hairline-strong, rgba(20, 47, 64, 0.2));
  border-radius: 10px;
  background: #fffdf8;
  box-shadow: 0 12px 28px rgba(20, 47, 64, 0.12);
}

.search__empty {
  padding: 11px 9px;
  font-size: 12.5px;
  color: var(--ink-muted, #566b74);
}

.search__error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 10px 9px;
  font-size: 12.5px;
  color: var(--color-danger-text, #9b3b2e);
}

.search__retry {
  flex: none;
  min-height: 28px;
  padding: 3px 10px;
  border: 1px solid currentColor;
  border-radius: 6px;
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: 12px;
  line-height: 1.4;
  cursor: pointer;
}

.search__retry:hover {
  background: rgba(155, 59, 46, 0.08);
}

.search__retry:focus-visible {
  outline: 2px solid var(--color-danger-text, #9b3b2e);
  outline-offset: 2px;
}

.search__item {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  padding: 8px 9px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.search__item.is-active,
.search__item:hover {
  background: rgba(8, 127, 120, 0.09);
}

.search__item.is-active {
  box-shadow: inset 2px 0 0 var(--teal, #087f78);
}

.search__item:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: -2px;
}

.search__name {
  font-size: 13.5px;
  color: var(--ink, #142f40);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.search__meta {
  flex-shrink: 0;
  font-family: var(--font-mono, "Cascadia Mono", Consolas, monospace);
  font-size: 10.5px;
  color: var(--ink-muted, #566b74);
}

.rail__utils {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 8px;
  padding-top: 0;
}

.rail__utils :deep(.re-trigger) {
  padding: 6px 10px;
  border-radius: 8px;
  font-size: 12px;
  line-height: 1.25;
}

.rail__link {
  display: inline-flex;
  align-items: center;
  height: 30px;
  padding: 0 2px;
  font-size: 12px;
  font-weight: 600;
  color: var(--teal-deep, #05635e);
  text-decoration: underline;
  text-decoration-color: rgba(8, 127, 120, 0.35);
  text-underline-offset: 3px;
}

.rail__link:hover {
  color: var(--teal, #087f78);
  text-decoration-color: currentColor;
}

.rail__link:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}

.rail__legend {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 12px;
  padding-top: 2px;
  font-size: 11.5px;
  color: var(--ink-muted, #566b74);
}

.legend__item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}

.legend__swatch {
  display: inline-block;
  width: 13px;
  height: 10px;
  border-radius: var(--radius-xs, 4px);
}

.legend__swatch--original {
  background: #e9e3d5;
  border: 1px solid #8c826d;
}

.legend__swatch--boundary {
  height: 0;
  border: 0;
  border-top: 1.5px solid #8c826d;
  border-radius: 0;
}

.legend__swatch--maritime {
  height: 0;
  border: 0;
  border-top: 1.5px dashed #000;
  border-radius: 0;
}

.legend__swatch--local {
  background: rgba(188, 120, 26, 0.12);
  border: 1.5px dashed #b87318;
}

.rail__warn {
  padding: 7px 9px;
  border-left: 2px solid #b58a3c;
  border-radius: 0 6px 6px 0;
  background: rgba(138, 90, 18, 0.07);
  font-size: 11px;
  line-height: 1.5;
  color: #7c4d0d;
}

.rail__notes {
  margin-top: auto;
  padding-top: 4px;
  border-top: 1px solid var(--atlas-hairline, rgba(20, 47, 64, 0.12));
  font-size: 11px;
}

.rail__notes summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  min-height: 30px;
  padding: 4px 2px;
  border-radius: 6px;
  color: var(--ink-soft, #3c5766);
  font-size: 11.5px;
  font-weight: 600;
  cursor: pointer;
  list-style: none;
}

.rail__notes summary::-webkit-details-marker {
  display: none;
}

.rail__notes summary::before {
  content: "＋";
  flex-shrink: 0;
  color: var(--teal-deep, #05635e);
  font-weight: 700;
}

.rail__notes details[open] summary::before {
  content: "－";
}

.rail__notes summary span {
  flex: 1;
}

.rail__notes summary small {
  flex-shrink: 0;
  font-size: 10.5px;
  font-weight: 400;
  color: var(--ink-muted, #566b74);
}

.rail__notes summary:hover {
  color: var(--teal-deep, #05635e);
}

.rail__notes summary:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 1px;
}

.rail__notes-body {
  display: flex;
  flex-direction: column;
  gap: 0;
  padding: 4px 0 2px;
}

.note {
  display: grid;
  grid-template-columns: 58px minmax(0, 1fr);
  align-items: start;
  gap: 6px;
  margin: 0;
  padding: 5px 0;
  border-top: 1px dashed rgba(20, 47, 64, 0.12);
  font-size: 11px;
  line-height: 1.5;
  color: var(--ink-muted, #566b74);
}

.note:first-child {
  border-top: 0;
  padding-top: 3px;
}

.note b {
  display: inline-block;
  justify-self: start;
  padding: 1px 4px;
  border-radius: 4px;
  background: rgba(8, 127, 120, 0.09);
  color: var(--teal-deep, #05635e);
  font-weight: 600;
  font-size: 10px;
  line-height: 1.5;
  letter-spacing: 0.03em;
}

.note__text {
  min-width: 0;
  overflow-wrap: anywhere;
}

/* ---------- 地图舞台 ---------- */
.stage {
  --detail-offset: 0px;
  --changes-offset: 0px;
  position: relative;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  background: var(--paper, #faf9f5);
}

/* 详情抽屉打开时，地图与浮层整体让出右侧宽度，避免遮挡已选要素与工具 */
.stage.has-detail {
  --detail-offset: var(--detail-w);
}

/* 区划变更面板打开时，地图与浮层让出右侧面板宽度（面板至多占舞台 45%） */
.stage.has-changes {
  --changes-offset: 45%;
}

.stage.has-detail :deep(.map) {
  right: var(--detail-offset);
}

.stage.has-changes :deep(.map) {
  right: var(--changes-offset);
}

.stage.has-detail.has-changes :deep(.map) {
  right: calc(var(--detail-offset) + var(--changes-offset));
}

.stage.has-detail .tools,
.stage.has-detail .timeline,
.stage.has-detail .toast {
  right: calc(var(--detail-offset) + var(--changes-offset) + 14px);
}

/* 详情打开后右侧工具会横向移入年份卡区域，改为垂直错开。 */
.stage.has-detail .tools {
  top: 88px;
}

.stage.has-detail .info {
  right: calc(var(--detail-offset) + var(--changes-offset) + 14px);
}

.stage__progress {
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  z-index: 20;
  height: 2px;
  overflow: hidden;
  background: rgba(8, 127, 120, 0.1);
  pointer-events: none;
}

.stage__progress i {
  display: block;
  width: 32%;
  height: 100%;
  background: var(--teal, #087f78);
  animation: atlas-progress 1.05s ease-in-out infinite;
}

@keyframes atlas-progress {
  0% { transform: translateX(-110%); }
  100% { transform: translateX(340%); }
}

/* 左上叠层：年份卡与数据质量提示同一列自然上下排，卡片长高/多警示时不再相互遮挡 */
.stage__top-left {
  position: absolute;
  top: 14px;
  left: 14px;
  z-index: 10;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 6px;
  width: min(560px, calc(100% - 28px));
  pointer-events: none;
}

.stage__year {
  position: static;
  display: flex;
  align-items: center;
  gap: 10px;
  max-width: 100%;
  padding: 7px 12px 8px;
  border: 1px solid var(--atlas-hairline, rgba(20, 47, 64, 0.12));
  border-radius: 10px;
  background: rgba(250, 249, 245, 0.84);
  backdrop-filter: blur(8px) saturate(125%);
  box-shadow: 0 1px 2px rgba(20, 47, 64, 0.04);
  pointer-events: none;
}

.stage__year-num {
  font-family: var(--font-serif, "Noto Serif SC", "Songti SC", Georgia, serif);
  font-size: 36px;
  font-weight: 600;
  line-height: 0.95;
  letter-spacing: -0.015em;
  color: var(--ink, #142f40);
  font-variant-numeric: tabular-nums;
}

.stage__year-meta {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding-left: 10px;
  border-left: 1px solid var(--atlas-hairline-strong, rgba(20, 47, 64, 0.2));
}

.stage__year-unit {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-soft, #3c5766);
  white-space: nowrap;
}

.stage__year-sub {
  font-size: 11px;
  color: var(--ink-muted, #566b74);
  white-space: nowrap;
}

.tag {
  display: inline-flex;
  align-items: center;
  align-self: flex-start;
  padding: 1px 6px;
  border-radius: 4px;
  font-style: normal;
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.02em;
  line-height: 1.5;
  white-space: nowrap;
}

.tag--amber {
  background: rgba(188, 120, 26, 0.13);
  color: #8a5a12;
}

.tag--warn {
  background: rgba(155, 59, 46, 0.1);
  color: var(--color-danger-text, #9b3b2e);
}

.tag--inherit {
  background: rgba(8, 127, 120, 0.1);
  color: var(--teal-deep, #05635e);
}

.precision-tag--native,
.precision-tag--partial,
.precision-tag--mixed {
  background: rgba(8, 127, 120, 0.12);
  color: var(--teal-deep, #05635e);
}

.precision-tag--overview {
  background: rgba(20, 47, 64, 0.08);
  color: var(--ink-soft, #3c5766);
}

.precision-tag--partial_unavailable,
.precision-tag--unavailable {
  background: rgba(155, 59, 46, 0.1);
  color: var(--color-danger-text, #9b3b2e);
}

.stage__precision-note {
  max-width: 220px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 10.5px;
  color: var(--ink-muted, #566b74);
}

/* 概览升级原始精度失败的显式重试入口：仅在该失败态渲染，保持紧凑不与标签换行 */
.precision-tag--overview_failed {
  background: rgba(20, 47, 64, 0.08);
  color: var(--ink-soft, #3c5766);
}

.stage__precision-retry {
  margin-left: 6px;
  min-height: 24px;
  padding: 2px 10px;
  border: 1px solid rgba(5, 99, 94, 0.45);
  border-radius: 999px;
  background: #fffdf8;
  color: var(--teal-deep, #05635e);
  font: inherit;
  font-size: 11px;
  font-weight: 600;
  line-height: 1.6;
  cursor: pointer;
  pointer-events: auto;
  transition: background-color 0.15s ease, border-color 0.15s ease;
}

.stage__precision-retry:hover {
  background: rgba(8, 127, 120, 0.1);
  border-color: var(--teal, #087f78);
}

.stage__precision-retry:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
  background: rgba(8, 127, 120, 0.1);
}

/* 数据质量 / 仅名录提示：位于左上同一列，随年份卡高度自然下移，避免遮挡地图关键控件 */
.stage__quality {
  position: relative;
  z-index: 1;
  display: flex;
  flex-direction: column;
  gap: 5px;
  width: 100%;
  max-width: 100%;
  pointer-events: none;
}

.stage__quality-item {
  margin: 0;
  padding: 6px 10px;
  border: 0;
  border-left: 2px solid var(--atlas-hairline-strong, rgba(20, 47, 64, 0.2));
  border-radius: 0 8px 8px 0;
  background: rgba(250, 249, 245, 0.84);
  color: var(--ink-soft, #3c5766);
  font-size: 11.5px;
  line-height: 1.55;
  overflow-wrap: anywhere;
  pointer-events: auto;
  backdrop-filter: blur(8px);
}

.stage__quality-item--catalogue {
  display: grid;
  gap: 2px;
}

.stage__quality-line {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 2px 8px;
}

.stage__quality-item--catalogue .stage__quality-line b {
  margin-right: 0;
}

.stage__quality-counts {
  font-size: 11px;
}

.stage__quality-foot {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 3px 10px;
}

.stage__quality-note {
  font-size: 10.5px;
  line-height: 1.45;
  opacity: 0.92;
}

.stage__quality-item b {
  margin-right: 6px;
  color: var(--ink, #142f40);
}

.stage__quality-item--warn {
  border-left-color: var(--color-danger-line, #b4544b);
  background: rgba(249, 241, 238, 0.9);
  color: var(--color-danger-text, #9b3b2e);
}

.stage__quality-item--warn b {
  color: #7d2c23;
}

.stage__quality-link {
  margin-left: 6px;
  color: var(--teal-deep, #05635e);
  text-decoration: underline;
  text-underline-offset: 2px;
}

.stage__quality-link:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}

.stage__quality-toggle {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  margin-left: 0;
  cursor: pointer;
}

.stage__quality-toggle input {
  width: 14px;
  height: 14px;
  margin: 0;
  accent-color: var(--teal, #087f78);
}

/* 工具栏 */
.tools {
  position: absolute;
  top: 14px;
  right: calc(var(--changes-offset, 0px) + 14px);
  z-index: 12;
  display: flex;
  align-items: center;
  gap: 6px;
}

.tools__group {
  display: flex;
  overflow: hidden;
  border: 1px solid var(--atlas-hairline, rgba(20, 47, 64, 0.12));
  border-radius: 8px;
  background: var(--atlas-glass, rgba(250, 249, 245, 0.9));
  box-shadow: 0 1px 2px rgba(20, 47, 64, 0.04);
  backdrop-filter: blur(8px);
}

.tools__group .tool {
  border: 0;
  border-right: 1px solid var(--atlas-hairline, rgba(20, 47, 64, 0.12));
  border-radius: 0;
  background: transparent;
  box-shadow: none;
  backdrop-filter: none;
}

.tools__group .tool:last-child {
  border-right: 0;
}

/* 分组按钮被 overflow:hidden 裁切，焦点环改为内描边以免被裁掉 */
.tools__group .tool:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: -2px;
}

.tool {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 36px;
  min-width: 36px;
  padding: 0 9px;
  border: 1px solid var(--atlas-hairline, rgba(20, 47, 64, 0.12));
  border-radius: 8px;
  background: var(--atlas-glass, rgba(250, 249, 245, 0.9));
  backdrop-filter: blur(8px);
  color: var(--ink-soft, #3c5766);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  transition: background-color 0.15s ease, color 0.15s ease, border-color 0.15s ease;
  white-space: nowrap;
}

.tool svg {
  width: 15px;
  height: 15px;
  flex-shrink: 0;
}

.tool:hover:not(:disabled) {
  background: #fffdf8;
  border-color: var(--atlas-hairline-strong, rgba(20, 47, 64, 0.2));
  color: var(--ink, #142f40);
}

.tool:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
  position: relative;
  z-index: 1;
}

.tool.is-on {
  color: var(--teal-deep, #05635e);
  border-color: rgba(8, 127, 120, 0.42);
  background: rgba(8, 127, 120, 0.1);
}

.tool:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.tool__label {
  line-height: 1;
}

.tool__count {
  font-family: var(--font-mono, "Cascadia Mono", Consolas, monospace);
  font-size: 10px;
  opacity: 0.85;
}

.tool--switch {
  padding-right: 9px;
}

.tool--switch.is-on {
  color: #7c4d0d;
  border-color: rgba(184, 115, 24, 0.42);
  background: rgba(184, 115, 24, 0.09);
}

.switch {
  position: relative;
  display: inline-block;
  width: 26px;
  height: 14px;
  border-radius: var(--radius-pill, 999px);
  background: rgba(20, 47, 64, 0.22);
  transition: background-color 0.15s ease;
}

.switch i {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 10px;
  height: 10px;
  border-radius: 50%;
  background: #fff;
  transition: transform 0.15s ease;
}

.tool--switch.is-on .switch {
  background: #b87318;
}

.tool--switch.is-on .switch i {
  transform: translateX(12px);
}

.toast {
  position: absolute;
  top: 58px;
  right: calc(var(--changes-offset, 0px) + 14px);
  z-index: 18;
  padding: 7px 12px;
  border-radius: 8px;
  background: rgba(20, 47, 64, 0.92);
  color: #faf9f5;
  font-size: 12px;
  box-shadow: 0 4px 14px rgba(20, 47, 64, 0.16);
  pointer-events: none;
}

/* 状态覆盖 */
.stage__loading {
  position: absolute;
  inset: 0;
  z-index: 9;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  color: var(--ink-soft, #3c5766);
  font-size: 13px;
  pointer-events: none;
}

.spinner {
  width: 22px;
  height: 22px;
  border: 2px solid rgba(8, 127, 120, 0.2);
  border-top-color: var(--teal, #087f78);
  border-radius: 50%;
  animation: atlas-spin 0.8s linear infinite;
}

@keyframes atlas-spin {
  to { transform: rotate(360deg); }
}

.stage__state {
  position: absolute;
  top: 50%;
  left: 50%;
  z-index: 9;
  width: min(360px, 82%);
  transform: translate(-50%, -54%);
  text-align: center;
  color: var(--ink-soft, #3c5766);
}

.stage__state-icon {
  width: 46px;
  height: 46px;
  margin: 0 auto 10px;
  color: var(--line-control, #8f8776);
  opacity: 0.9;
}

.stage__state--error .stage__state-icon {
  color: #a2662f;
  opacity: 1;
}

.stage__state h3 {
  margin: 0 0 6px;
  font-family: var(--font-serif, "Noto Serif SC", "Songti SC", Georgia, serif);
  font-size: 20px;
  font-weight: 600;
  color: var(--ink, #142f40);
}

.stage__state p {
  margin: 0;
  font-size: 13px;
  line-height: 1.7;
  color: var(--ink-muted, #566b74);
}

.state__btn {
  margin-top: 14px;
  height: 38px;
  padding: 0 18px;
  border: 1px solid var(--teal, #087f78);
  border-radius: 8px;
  background: var(--teal, #087f78);
  color: #fff;
  font: inherit;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  transition: background-color 0.15s ease, border-color 0.15s ease;
}

.state__btn:hover {
  background: var(--teal-deep, #05635e);
  border-color: var(--teal-deep, #05635e);
}

.state__btn:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}

/* 说明面板 */
.info-backdrop {
  position: absolute;
  inset: 0;
  z-index: 14;
  background: rgba(20, 47, 64, 0.06);
}

.info {
  position: absolute;
  top: 58px;
  right: calc(var(--changes-offset, 0px) + 14px);
  z-index: 15;
  display: flex;
  flex-direction: column;
  width: min(372px, calc(100% - var(--detail-offset, 0px) - var(--changes-offset, 0px) - 28px));
  max-height: calc(100% - 132px);
  border: 1px solid var(--atlas-hairline-strong, rgba(20, 47, 64, 0.2));
  border-radius: 14px;
  background: var(--paper, #faf9f5);
  box-shadow: 0 14px 36px rgba(20, 47, 64, 0.14);
  overflow: hidden;
}

.info__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 12px 14px 10px 16px;
  border-bottom: 1px solid var(--atlas-hairline, rgba(20, 47, 64, 0.12));
}

.info__head h3 {
  margin: 0;
  font-family: var(--font-serif, "Noto Serif SC", "Songti SC", Georgia, serif);
  font-size: 16px;
  font-weight: 600;
}

.info__close {
  display: grid;
  place-items: center;
  width: 30px;
  height: 30px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--ink-muted, #566b74);
  line-height: 1;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
}

.info__close svg {
  width: 13px;
  height: 13px;
}

.info__close:hover {
  background: rgba(8, 127, 120, 0.1);
  color: var(--teal-deep, #05635e);
}

.info__close:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}

.info__body {
  padding: 12px 16px 14px;
  overflow-y: auto;
  scrollbar-width: thin;
}

.info__note {
  margin: 0 0 10px;
  font-size: 12.5px;
  line-height: 1.68;
  color: var(--ink-soft, #3c5766);
}

.info__note b {
  display: inline-block;
  margin-right: 6px;
  padding: 0 5px;
  border-radius: 4px;
  background: rgba(8, 127, 120, 0.09);
  color: var(--teal-deep, #05635e);
  font-size: 10.5px;
  font-weight: 600;
}

.info__note--warn {
  padding: 7px 9px;
  border-left: 2px solid #b58a3c;
  background: rgba(138, 90, 18, 0.07);
  color: #7c4d0d;
}

.info__note--warn b {
  background: rgba(184, 115, 24, 0.14);
  color: #7c4d0d;
}

.info__keys {
  display: flex;
  flex-wrap: wrap;
  gap: 5px 12px;
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px solid var(--atlas-hairline, rgba(20, 47, 64, 0.12));
  font-size: 11px;
  color: var(--ink-muted, #566b74);
}

.info__keys kbd {
  display: inline-block;
  min-width: 18px;
  margin-right: 3px;
  padding: 0 4px;
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: 4px;
  background: #fffdf8;
  font-family: var(--font-mono, "Cascadia Mono", Consolas, monospace);
  font-size: 10.5px;
  text-align: center;
}

/* 时间轴 */
.timeline {
  position: absolute;
  left: 14px;
  right: calc(var(--changes-offset, 0px) + 14px);
  bottom: 12px;
  z-index: 11;
  display: flex;
  align-items: center;
  gap: 12px;
  min-height: 58px;
  padding: 7px 14px;
  border: 1px solid var(--atlas-hairline, rgba(20, 47, 64, 0.12));
  border-radius: 12px;
  background: rgba(250, 249, 245, 0.92);
  backdrop-filter: blur(10px) saturate(125%);
  box-shadow: 0 2px 10px rgba(20, 47, 64, 0.06);
}

.timeline__play {
  display: grid;
  place-items: center;
  flex-shrink: 0;
  width: 34px;
  height: 34px;
  border: 0;
  border-radius: 50%;
  background: var(--teal, #087f78);
  color: #fff;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  transition: background-color 0.15s ease, transform 0.15s ease;
}

.timeline__play:hover:not(:disabled) {
  background: var(--teal-deep, #05635e);
}

.timeline__play:active:not(:disabled) {
  transform: scale(0.95);
}

.timeline__play:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}

.timeline__play:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.timeline__play svg {
  width: 14px;
  height: 14px;
}

.timeline__speed {
  flex: 0 0 40px;
  height: 32px;
  padding: 0;
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: 8px;
  background: #fffdf8;
  color: var(--teal-deep, #05635e);
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: background-color 0.15s ease, border-color 0.15s ease;
}

.timeline__speed:hover {
  border-color: var(--teal, #087f78);
  background: rgba(8, 127, 120, 0.08);
}

.timeline__speed:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}

.timeline__main {
  flex: 1;
  min-width: 0;
}

.timeline__slider-wrap {
  padding: 0 4px;
}

.timeline__range {
  display: block;
  width: 100%;
  height: 24px;
  margin: 0;
  padding: 0;
  background: transparent;
  appearance: none;
  -webkit-appearance: none;
  cursor: pointer;
}

.timeline__range:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 4px;
  border-radius: 4px;
}

.timeline__range:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.timeline__range::-webkit-slider-runnable-track {
  height: 4px;
  border-radius: 4px;
  background: linear-gradient(
    90deg,
    var(--teal, #087f78) 0 var(--pct, 0%),
    #d8d2c4 var(--pct, 0%) 100%
  );
}

.timeline__range::-webkit-slider-thumb {
  width: 16px;
  height: 16px;
  margin-top: -6px;
  border: 2px solid #fff;
  border-radius: 50%;
  background: var(--teal, #087f78);
  box-shadow: 0 1px 4px rgba(20, 47, 64, 0.32);
  -webkit-appearance: none;
  appearance: none;
}

.timeline__range::-moz-range-track {
  height: 4px;
  border-radius: 4px;
  background: #d8d2c4;
}

.timeline__range::-moz-range-progress {
  height: 4px;
  border-radius: 4px;
  background: var(--teal, #087f78);
}

.timeline__range::-moz-range-thumb {
  width: 12px;
  height: 12px;
  border: 2px solid #fff;
  border-radius: 50%;
  background: var(--teal, #087f78);
  box-shadow: 0 1px 4px rgba(20, 47, 64, 0.32);
}

.timeline__ticks {
  position: relative;
  height: 14px;
  margin-top: 1px;
}

.timeline__ticks span {
  position: absolute;
  top: 0;
  transform: translateX(-50%);
  font-family: var(--font-mono, "Cascadia Mono", Consolas, monospace);
  font-size: 10px;
  color: var(--ink-muted, #566b74);
  white-space: nowrap;
  transition: color 0.15s ease;
}

.timeline__ticks span.is-current {
  color: var(--teal-deep, #05635e);
  font-weight: 700;
}

.timeline__now {
  flex-shrink: 0;
  min-width: 48px;
  font-family: var(--font-serif, "Noto Serif SC", "Songti SC", Georgia, serif);
  font-size: 18px;
  font-weight: 600;
  color: var(--ink, #142f40);
  text-align: right;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.timeline__now small {
  margin-left: 2px;
  font-family: var(--font-sans, "Microsoft YaHei", sans-serif);
  font-size: 11px;
  font-weight: 400;
  color: var(--ink-muted, #566b74);
}

.timeline.is-playing .timeline__now {
  color: var(--teal-deep, #05635e);
}

/* ---------- 详情抽屉 ---------- */
.detail {
  position: absolute;
  top: 0;
  right: var(--changes-offset, 0px);
  bottom: 0;
  z-index: 16;
  display: flex;
  flex-direction: column;
  width: var(--detail-w);
  max-width: 92%;
  border-left: 1px solid var(--atlas-hairline-strong, rgba(20, 47, 64, 0.2));
  background: rgba(250, 249, 245, 0.97);
  backdrop-filter: blur(12px) saturate(125%);
  box-shadow: var(--atlas-shadow-drawer, -10px 0 28px rgba(20, 47, 64, 0.08));
}

.detail__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 14px 16px 10px 18px;
  flex-shrink: 0;
}

.detail__crumb {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.1em;
  color: var(--teal-deep, #05635e);
}

.detail__crumb i {
  margin: 0 4px;
  font-style: normal;
  color: var(--line-strong, #cfc7b6);
}

.detail__close {
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--ink-muted, #566b74);
  line-height: 1;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
}

.detail__close svg {
  width: 14px;
  height: 14px;
}

.detail__close:hover {
  background: rgba(8, 127, 120, 0.1);
  color: var(--teal-deep, #05635e);
}

.detail__close:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}

.detail__scroll {
  flex: 1;
  min-height: 0;
  padding: 2px 18px 18px;
  overflow-y: auto;
  scrollbar-width: thin;
}

.detail__title {
  display: flex;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: 8px;
}

.detail__title h2 {
  margin: 0;
  font-family: var(--font-serif, "Noto Serif SC", "Songti SC", Georgia, serif);
  font-size: 24px;
  font-weight: 600;
  line-height: 1.2;
  letter-spacing: 0.01em;
  color: var(--ink, #142f40);
}

.detail__title .tag {
  margin-top: 5px;
}

.detail__orig-name {
  margin: 5px 0 0;
  font-size: 11.5px;
  color: var(--ink-muted, #566b74);
  text-decoration: line-through;
  text-decoration-color: rgba(107, 127, 138, 0.6);
}

.detail__sub {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 10px;
  margin: 7px 0 14px;
}

.detail__sub code {
  font-family: var(--font-mono, "Cascadia Mono", Consolas, monospace);
  font-size: 12.5px;
  color: var(--teal-deep, #05635e);
  letter-spacing: 0.03em;
}

.detail__changes {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin: 8px 0 0;
  padding: 4px 0;
  border: 0;
  border-radius: 4px;
  background: transparent;
  color: var(--teal-deep, #05635e);
  font: inherit;
  cursor: pointer;
  text-decoration: none;
  transition: background-color 0.15s ease, border-color 0.15s ease;
}

.detail__changes:hover {
  border-color: var(--teal, #087f78);
  background: rgba(8, 127, 120, 0.14);
}

.detail__changes:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}

.detail__changes svg {
  flex-shrink: 0;
  width: 16px;
  height: 16px;
}

.detail__changes span {
  font-size: 13.5px;
  font-weight: 700;
  text-decoration: underline;
  text-decoration-color: rgba(8, 127, 120, 0.45);
  text-underline-offset: 3px;
}

.detail__changes small {
  flex-basis: 100%;
  padding-left: 23px;
  font-size: 10.5px;
  color: var(--ink-soft, #3c5766);
}

.detail__kind {
  padding: 0 6px;
  border: 1px solid var(--line, #e3ded2);
  border-radius: 4px;
  font-size: 10.5px;
  color: var(--ink-soft, #3c5766);
  line-height: 1.6;
}

.prov {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  margin-bottom: 14px;
  padding: 9px 11px;
  border-radius: 0 6px 6px 0;
  font-size: 12px;
  line-height: 1.55;
}

.prov--raw {
  border-left: 2px solid var(--teal, #087f78);
  background: rgba(8, 127, 120, 0.06);
}

.prov--raw .prov__dot {
  background: var(--teal, #087f78);
}

.prov--local {
  border-left: 2px solid #b87318;
  background: rgba(184, 115, 24, 0.09);
}

.prov--local .prov__dot {
  background: #b87318;
}

.prov__dot {
  flex-shrink: 0;
  width: 6px;
  height: 6px;
  margin-top: 5px;
  border-radius: 50%;
}

.prov__text {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
}

.prov__text strong {
  font-weight: 600;
  color: var(--ink, #142f40);
}

.prov--local .prov__text strong {
  color: #7c4d0d;
}

.prov__text small {
  font-size: 11px;
  color: var(--ink-muted, #566b74);
}

.facts {
  margin: 0;
  padding: 0;
  border-top: 1px solid var(--atlas-hairline, rgba(20, 47, 64, 0.12));
}

.fact {
  display: grid;
  grid-template-columns: 76px minmax(0, 1fr);
  gap: 10px;
  align-items: start;
  padding: 8px 0;
  border-bottom: 1px solid rgba(20, 47, 64, 0.08);
}

.fact dt {
  margin: 0;
  padding-top: 1px;
  font-size: 12px;
  color: var(--ink-muted, #566b74);
  overflow-wrap: anywhere;
}

.fact dd {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 3px 7px;
  margin: 0;
  font-size: 13.5px;
  color: var(--ink, #142f40);
  min-width: 0;
}

.fact__value {
  overflow-wrap: anywhere;
}

.fact__old {
  flex-basis: 100%;
  font-size: 11px;
  color: var(--ink-muted, #566b74);
  text-decoration: line-through;
  text-decoration-color: rgba(107, 127, 138, 0.6);
}

.fact--revised dd {
  background: linear-gradient(90deg, rgba(184, 115, 24, 0.07), transparent 90%);
  border-radius: 4px;
  padding: 2px 4px;
  margin: -2px -4px;
}

.detail__hint {
  margin: 12px 0 0;
  padding: 9px 10px;
  border-radius: 6px;
  background: rgba(184, 115, 24, 0.08);
  font-size: 12px;
  line-height: 1.6;
  color: #7c4d0d;
}

.detail__hint--warn {
  background: rgba(155, 59, 46, 0.07);
  color: var(--color-danger-text, #9b3b2e);
}

.revisions {
  margin-top: 16px;
}

.revisions__title {
  display: flex;
  align-items: baseline;
  gap: 7px;
  margin: 0 0 8px;
  font-family: var(--font-serif, "Noto Serif SC", "Songti SC", Georgia, serif);
  font-size: 15px;
  font-weight: 600;
  color: var(--ink, #142f40);
}

.revisions__title small {
  font-family: var(--font-sans, "Microsoft YaHei", sans-serif);
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.04em;
  color: #8a5a12;
}

.rev {
  margin-bottom: 10px;
  padding: 0 0 0 10px;
  border-left: 2px solid rgba(184, 115, 24, 0.55);
  font-size: 12.5px;
  line-height: 1.6;
}

.rev__field {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  margin: 0 0 2px;
  font-weight: 600;
  color: var(--ink, #142f40);
}

.rev__field code {
  font-family: var(--font-mono, "Cascadia Mono", Consolas, monospace);
  font-size: 10.5px;
  font-weight: 400;
  color: var(--ink-muted, #566b74);
}

.rev__line {
  margin: 0;
  overflow-wrap: anywhere;
  color: var(--ink-soft, #3c5766);
}

.rev__line--warn {
  color: var(--color-danger-text, #9b3b2e);
}

.rev__old {
  color: var(--ink-muted, #566b74);
  text-decoration: line-through;
  text-decoration-color: rgba(107, 127, 138, 0.65);
}

.rev__arrow {
  margin: 0 5px;
  color: #b87318;
}

.rev__new {
  font-weight: 600;
  color: var(--ink, #142f40);
}

.rev__reason {
  margin: 3px 0 0;
  font-size: 12px;
  color: var(--ink-soft, #3c5766);
}

.rev__meta {
  margin: 3px 0 0;
  font-family: var(--font-mono, "Cascadia Mono", Consolas, monospace);
  font-size: 10px;
  color: var(--ink-muted, #566b74);
  overflow-wrap: anywhere;
}

.detail__foot-note {
  margin: 12px 0 0;
  font-size: 11px;
  line-height: 1.6;
  color: var(--ink-muted, #566b74);
}

.detail__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  flex-shrink: 0;
  padding: 12px 16px 14px;
  border-top: 1px solid var(--atlas-hairline, rgba(20, 47, 64, 0.12));
  background: rgba(250, 249, 245, 0.96);
}

.detail__export {
  display: flex;
  flex: 1 1 auto;
  min-width: 0;
}

.detail__export :deep(.re-trigger) {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  height: 38px;
  padding: 0 10px;
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: 8px;
  background: #fffdf8;
  color: var(--ink, #142f40);
  font: inherit;
  font-size: 12.5px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}

.detail__export :deep(.re-trigger:hover) {
  border-color: var(--teal, #087f78);
  color: var(--teal-deep, #05635e);
}

.detail__export :deep(.re-trigger:focus-visible) {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}

.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 1 1 auto;
  height: 38px;
  padding: 0 11px;
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: 8px;
  background: #fffdf8;
  color: var(--ink, #142f40);
  font: inherit;
  font-size: 12.5px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  text-decoration: none;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}

.btn:hover {
  border-color: var(--teal, #087f78);
  color: var(--teal-deep, #05635e);
}

.btn:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}

.btn--primary {
  flex: 1.15 1 auto;
  border-color: var(--teal, #087f78);
  background: var(--teal, #087f78);
  color: #fff;
  font-weight: 600;
}

.btn--primary:hover {
  border-color: var(--teal-deep, #05635e);
  background: var(--teal-deep, #05635e);
  color: #fff;
}

.btn--quiet {
  flex: 0 0 auto;
  color: var(--ink-soft, #3c5766);
}

/* 过渡 */
.fade-enter-active,
.fade-leave-active {
  transition: opacity 0.16s ease, transform 0.16s ease;
}

.fade-enter-from,
.fade-leave-to {
  opacity: 0;
  transform: translateY(-4px);
}

.drawer-enter-active,
.drawer-leave-active {
  transition: transform 0.22s ease, opacity 0.22s ease;
}

.drawer-enter-from,
.drawer-leave-to {
  transform: translateX(24px);
  opacity: 0;
}

/* ---------- 响应式 ---------- */
/* ---------- 区划变更面板 ---------- */
.changes-dock {
  position: absolute;
  top: 0;
  right: 0;
  bottom: 0;
  z-index: 19;
  display: flex;
  flex-direction: column;
  width: 45%;
  container: changes-dock / inline-size;
  border-left: 1px solid var(--atlas-hairline-strong, rgba(20, 47, 64, 0.2));
  background: rgba(250, 249, 245, 0.985);
  backdrop-filter: blur(10px) saturate(120%);
  box-shadow: -10px 0 28px rgba(20, 47, 64, 0.1);
}

.changes-dock__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 12px 10px 18px;
  border-bottom: 1px solid var(--atlas-hairline, rgba(20, 47, 64, 0.12));
  flex-shrink: 0;
}

.changes-dock__title {
  display: flex;
  align-items: baseline;
  gap: 10px;
  min-width: 0;
}

.changes-dock__title h2 {
  margin: 0;
  font-family: var(--font-serif, "Noto Serif SC", "Songti SC", Georgia, serif);
  font-size: 18px;
  font-weight: 600;
  line-height: 1.2;
  color: var(--ink, #142f40);
}

.changes-dock__hint {
  font-size: 11.5px;
  color: var(--ink-muted, #566b74);
  white-space: nowrap;
}

.changes-dock__close {
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  flex-shrink: 0;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--ink-muted, #566b74);
  line-height: 1;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
}

.changes-dock__close svg {
  width: 14px;
  height: 14px;
}

.changes-dock__close:hover {
  background: rgba(8, 127, 120, 0.1);
  color: var(--teal-deep, #05635e);
}

.changes-dock__close:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}

.changes-dock__body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
  scrollbar-width: thin;
}

/* 嵌入的区划变更页去掉独立页头，保留页签/筛选/列表/ChangeMap 对照 */
.changes-dock__body :deep(.changes-page) {
  max-width: none;
  margin: 0;
  padding: 0 16px 56px;
}

.changes-dock__body :deep(.page-header) {
  display: none;
}

.changes-dock__body :deep(.mode-tabs) {
  padding-top: 4px;
  margin-bottom: 14px;
}

/* 面板宽度随舞台收缩（至多 45%），窄面板内将列表与详情纵向堆叠 */
@container changes-dock (max-width: 720px) {
  .changes-dock__body :deep(.workspace) {
    grid-template-columns: 1fr;
  }

  .changes-dock__body :deep(.filters) {
    grid-template-columns: 1fr 1fr;
  }

  .changes-dock__body :deep(.field--keyword) {
    grid-column: 1 / -1;
  }
}

@container changes-dock (max-width: 460px) {
  .changes-dock__body :deep(.filters) {
    grid-template-columns: 1fr;
  }
}

/* 面板展开时压缩工具栏文字，保证工具按钮不被挤出地图区域 */
@media (max-width: 1320px) {
  .stage.has-changes .tool__label {
    display: none;
  }
}

.dock-enter-active,
.dock-leave-active {
  transition: transform 0.22s ease, opacity 0.18s ease;
}

.dock-enter-from,
.dock-leave-to {
  transform: translateX(26px);
  opacity: 0;
}

@media (max-width: 1080px) {
  .atlas {
    --rail-w: 240px;
    --detail-w: 320px;
  }

  .rail {
    padding: 16px 14px 12px;
  }

  .tool__label {
    display: none;
  }
}

@media (max-width: 860px) {
  .atlas {
    grid-template-columns: minmax(0, 1fr);
    grid-template-rows: auto minmax(0, 1fr);
    height: calc(100dvh - var(--header-h, 72px));
    min-height: 520px;
  }

  .rail {
    flex-direction: row;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    padding: 9px 10px;
    overflow: visible;
    background: #fbfaf6;
    border-right: 0;
    border-bottom: 1px solid var(--atlas-hairline, rgba(20, 47, 64, 0.12));
    z-index: 30;
  }

  .rail__head,
  .rail__label,
  .rail__notes,
  .rail__legend,
  .rail__warn {
    display: none;
  }

  .rail__group {
    flex: 0 1 auto;
    min-width: 0;
  }

  .rail__group--level,
  .rail__group--province,
  .rail__group--search {
    display: flex;
  }

  .rail__group--level {
    flex: 0 0 auto;
  }

  .coverage-panel {
    flex: 1 1 100%;
    width: 100%;
    max-height: 34dvh;
    margin: 0;
    padding: 7px 8px;
    gap: 5px;
    overflow-y: auto;
    font-size: 11px;
  }

  .coverage-item { padding-top: 5px; }

  .research-find summary {
    min-height: 30px;
    padding: 4px 7px;
  }

  .coverage-list { max-height: 112px; }

  .coverage-detail {
    top: 84px;
    right: 8px;
    width: calc(100vw - 16px);
    max-height: 60vh;
  }

  .rail__group--province {
    flex: 0 1 122px;
    min-width: 104px;
  }

  .rail__group--search {
    flex: 1 1 164px;
    min-width: 140px;
  }

  .seg__btn {
    height: 34px;
    padding: 0 8px;
    font-size: 12.5px;
  }

  .seg__count {
    display: none;
  }

  .select,
  .search__input {
    height: 36px;
  }

  .rail__utils {
    flex: 0 0 auto;
    flex-wrap: nowrap;
    gap: 8px;
  }

  .rail__utils :deep(.re-trigger) {
    padding: 6px 9px;
    font-size: 12px;
  }

  .rail__link {
    height: 34px;
    font-size: 12px;
  }

  .drill-rail {
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: center;
    gap: 8px;
    flex: 1 1 100%;
    padding: 7px 9px;
  }

  .drill-rail__scope {
    font-size: 11.5px;
    line-height: 1.35;
  }

  .drill-rail__back {
    justify-self: end;
    min-height: 34px;
    padding: 6px 10px;
    font-size: 12px;
  }

  .drill-rail__notice {
    flex: 1 1 100%;
    margin: 0;
    font-size: 11.5px;
  }

  .stage.has-detail {
    --detail-offset: 0px;
  }

  .stage.has-changes {
    --changes-offset: 0px;
  }

  .stage.has-detail :deep(.map) {
    right: 0;
  }

  .stage.has-changes :deep(.map) {
    right: 0;
  }

  .stage__top-left {
    top: 8px;
    left: 8px;
    gap: 5px;
    width: calc(100% - 16px);
  }

  .stage__year {
    gap: 8px;
    max-width: 100%;
    padding: 5px 10px 6px;
    border-radius: 9px;
  }

  .stage__year-num {
    font-size: 26px;
  }

  .stage__year-meta {
    flex-direction: row;
    flex-wrap: wrap;
    align-items: center;
    gap: 2px 6px;
    padding-left: 8px;
    line-height: 1.3;
  }

  .stage__year-meta .tag {
    align-self: center;
  }

  .stage__year-unit,
  .stage__year-sub {
    line-height: 1.3;
  }

  .stage__year-unit {
    font-size: 11.5px;
  }

  .stage__year-sub {
    font-size: 10.5px;
  }

  /* 窄屏年份卡可折成多行；长句精度说明在手机上收紧为标签+title，标签始终保留精度状态 */
  .stage__precision-note {
    max-width: 180px;
  }

  .tools,
  .stage.has-detail .tools {
    top: 56px;
    right: 8px;
    gap: 5px;
  }

  .stage.has-detail .timeline,
  .timeline {
    right: 8px;
  }

  .stage.has-detail .toast,
  .toast {
    top: 102px;
    right: 8px;
  }

  .stage.has-detail .info,
  .info {
    top: 104px;
    right: 8px;
    width: min(340px, calc(100% - 16px));
    max-height: calc(100% - 168px);
  }

  .stage__quality {
    position: absolute;
    top: max(96px, calc(100% + 5px));
    left: 0;
    width: 100%;
    max-width: 100%;
  }

  .stage__quality-item {
    font-size: 11px;
    padding: 5px 8px;
  }

  .stage__quality-foot { gap: 2px 8px; }
  .stage__quality-note { font-size: 10px; }
  .stage__quality-counts { font-size: 10.5px; }

  .tool {
    min-width: 38px;
    height: 40px;
    padding: 0 8px;
  }

  .tool svg {
    width: 16px;
    height: 16px;
  }

  .timeline {
    left: 8px;
    right: 8px;
    bottom: 8px;
    box-sizing: border-box;
    height: 54px;
    min-height: 54px;
    padding: 6px 10px;
    gap: 9px;
  }

  .timeline__play {
    width: 34px;
    height: 34px;
  }

  .timeline__speed {
    flex: 0 0 38px;
    height: 32px;
  }

  .timeline__now {
    font-size: 15px;
    min-width: 42px;
  }

  .timeline__ticks span {
    font-size: 9.5px;
  }

  .timeline__ticks span:not(:first-child):not(:last-child) {
    display: none;
  }

  /* 低缩放下地图上方留出海域与年份卡空间：时间轴与质量提示不再压到地图主体 */
  .stage__state {
    transform: translate(-50%, -46%);
  }

  .detail {
    top: auto;
    left: 0;
    right: 0;
    bottom: 0;
    width: auto;
    max-width: none;
    max-height: 64%;
    border-left: 0;
    border-top: 1px solid var(--atlas-hairline-strong, rgba(20, 47, 64, 0.2));
    border-radius: 14px 14px 0 0;
    box-shadow: 0 -12px 32px rgba(20, 47, 64, 0.14);
  }

  .detail__head {
    padding: 10px 12px 6px 16px;
  }

  .detail__close,
  .info__close,
  .changes-dock__close {
    width: 38px;
    height: 38px;
  }

  .detail__close svg,
  .info__close svg,
  .changes-dock__close svg {
    width: 15px;
    height: 15px;
  }

  .detail__scroll {
    padding: 0 16px 14px;
  }

  .detail__actions {
    padding: 10px 14px 12px;
    gap: 7px;
  }

  .detail__actions .btn {
    flex: 1 1 auto;
    min-height: 40px;
  }

  .drawer-enter-from,
  .drawer-leave-to {
    transform: translateY(24px);
  }

  /* 窄屏：区划变更面板改为底部抽屉，与详情抽屉一致，保留足够地图可见区域 */
  .changes-dock {
    top: auto;
    left: 0;
    bottom: 70px;
    width: 100%;
    max-height: min(58%, calc(100% - 70px));
    border-left: 0;
    border-top: 1px solid var(--atlas-hairline-strong, rgba(20, 47, 64, 0.2));
    border-radius: 14px 14px 0 0;
    box-shadow: 0 -12px 32px rgba(20, 47, 64, 0.14);
  }

  .changes-dock__head {
    padding: 9px 10px 8px 14px;
  }

  .dock-enter-from,
  .dock-leave-to {
    transform: translateY(24px);
  }
}

@media (max-width: 560px) {
  .rail__group--province,
  .rail__group--search {
    flex: 1 1 100%;
  }

  .stage__year-meta .tag:not(.precision-tag) {
    display: none;
  }

  .stage__year-unit {
    font-size: 11px;
  }

  .stage__year-sub {
    font-size: 10px;
  }

  /* 手机宽度下长句精度说明让位，精度标签与 title 仍完整保留状态 */
  .stage__precision-note {
    display: none;
  }

  .tools,
  .stage.has-detail .tools {
    top: 54px;
  }

  .tool {
    min-width: 40px;
    height: 42px;
  }

  .timeline__ticks span:nth-child(2),
  .timeline__ticks span:nth-child(4),
  .timeline__ticks span:nth-child(6) {
    display: none;
  }

  .timeline__now small {
    display: none;
  }

  .detail {
    max-height: 72%;
  }

  .detail__actions .btn,
  .detail__export :deep(.re-trigger) {
    min-height: 42px;
  }
}

/* 超窄屏（≤400px）保持工具栏单行，避免撑出横向滚动或与年份卡/提示重叠 */
@media (max-width: 400px) {
  .tool {
    min-width: 36px;
    height: 40px;
    padding: 0 6px;
  }

  .tool__count {
    display: none;
  }

  .tool--switch {
    padding: 0 7px;
    gap: 4px;
  }

  .switch {
    width: 22px;
    height: 13px;
  }

  .switch i {
    width: 9px;
    height: 9px;
  }

  .tool--switch.is-on .switch i {
    transform: translateX(9px);
  }
}

@media (prefers-reduced-motion: reduce) {
  .stage__progress i,
  .spinner {
    animation: none;
  }

  .fade-enter-active,
  .fade-leave-active,
  .drawer-enter-active,
  .drawer-leave-active,
  .dock-enter-active,
  .dock-leave-active {
    transition: none;
  }
}

/* 现代参考示意说明：共享十段线可见文字与无障碍语义 */
.maritime-note {
  position: absolute;
  left: 14px;
  bottom: 82px;
  z-index: 10;
  max-width: min(360px, calc(100% - 28px));
  margin: 0;
  padding: 4px 8px;
  border: 0;
  border-left: 2px solid rgba(20, 47, 64, 0.28);
  border-radius: 0 6px 6px 0;
  background: rgba(250, 249, 245, 0.82);
  color: var(--ink-soft, #3c5766);
  font-size: 11px;
  line-height: 1.45;
  pointer-events: none;
}
@media (max-width: 860px) {
  .maritime-note {
    left: 8px;
    bottom: 74px;
    max-width: calc(100% - 16px);
    font-size: 10.5px;
  }
}

/* 窄屏：为右下底图按钮与比例尺留出右列，并抬到比例尺上方，避免 360/390 相互遮挡 */
@media (max-width: 560px) {
  .maritime-note {
    right: 96px;
    bottom: 96px;
    max-width: none;
  }
}

/* 下钻返回路径放在侧栏，避免与年份卡、工具栏、时间轴争用地图空间。 */
.drill-rail {
  display: grid;
  gap: 8px;
  padding: 9px 10px;
  border: 1px solid var(--atlas-hairline, rgba(20, 47, 64, 0.12));
  border-left: 2px solid var(--teal, #087f78);
  border-radius: 0 8px 8px 0;
  background: rgba(8, 127, 120, 0.05);
}
.drill-rail__scope {
  min-width: 0;
  overflow-wrap: anywhere;
  color: var(--ink-soft, #3c5766);
  font-size: 12px;
  line-height: 1.4;
}
.drill-rail__back {
  justify-self: start;
  min-height: 32px;
  padding: 6px 11px;
  border: 1px solid var(--teal, #087f78);
  border-radius: 8px;
  background: var(--teal, #087f78);
  color: #fff;
  font: inherit;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  transition: background-color 0.15s ease, border-color 0.15s ease;
}
.drill-rail__back:hover { background: var(--teal-deep, #05635e); border-color: var(--teal-deep, #05635e); }
.drill-rail__back:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}
.drill-rail__notice {
  margin: -6px 0 0;
  padding: 7px 9px;
  border: 1px solid rgba(138, 90, 18, 0.28);
  border-left: 2px solid #b58a3c;
  border-radius: 0 8px 8px 0;
  background: rgba(138, 90, 18, 0.06);
  color: #854b2b;
  font-size: 11.5px;
  line-height: 1.45;
}

/* 当前范围摘要：只在完整范围给数值；窄屏独占一行并允许任意换行，避免侧栏/移动端溢出 */
.rail__summary {
  display: grid;
  gap: 3px;
  min-width: 0;
  max-width: 100%;
  box-sizing: border-box;
  padding: 7px 9px;
  border: 1px solid var(--atlas-hairline, rgba(20, 47, 64, 0.12));
  border-radius: 9px;
  background: rgba(255, 253, 248, 0.68);
  color: var(--ink-soft, #3c5766);
  font-size: 11px;
  line-height: 1.45;
  overflow-wrap: anywhere;
}
.rail__summary p { margin: 0; min-width: 0; overflow-wrap: anywhere; }
.rail__summary-scope { font-weight: 600; color: var(--ink, #142f40); }
.rail__summary-state { color: var(--ink-muted, #566b74); }
.rail__summary-state--error { color: var(--color-danger-text, #9b3b2e); }
.rail__summary :deep(.unit-summary) { min-width: 0; max-width: 100%; padding: 0; border: 0; background: transparent; font-size: inherit; }
.rail__summary :deep(.unit-summary__categories) { min-width: 0; gap: 2px 8px; }
.rail__summary :deep(.unit-summary__categories li) { max-width: 100%; white-space: normal; overflow-wrap: anywhere; }
@media (max-width: 860px) {
  .rail__summary { flex: 1 1 100%; width: 100%; padding: 5px 8px; }
  .rail__summary-scope { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .rail__summary :deep(.unit-summary__categories) { gap: 2px 6px; }
}

</style>
