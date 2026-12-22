<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { listReviews, submitDecision, fetchSession, isReviewRole, ReviewApiError } from '../review/api.js'
import {
  analyzeValue,
  fieldIsGeometry,
  fieldLabel,
  formatDateTime,
  formatInteger,
  levelLabel,
  previewValue,
  statusLabel,
  statusTone
} from '../review/format.js'
import { compareGeometryShapes, formatBBox } from '../review/geometry.js'
import { loadOriginalGeometry as fetchOriginalGeometry, clearFeatureCaches } from '../review/features.js'
import TopologyReview from '../review/TopologyReview.vue'
import ClueReview from '../clues/ClueReview.vue'

const STATUS_TABS = [
  { value: 'pending', label: '待审' },
  { value: 'accepted', label: '已采纳' },
  { value: 'rejected', label: '已驳回' },
  { value: 'all', label: '全部' }
]

const SORT_OPTIONS = [
  { value: 'newest', label: '最新提交' },
  { value: 'oldest', label: '最早提交' },
  { value: 'year-desc', label: '年份从新到旧' },
  { value: 'year-asc', label: '年份从旧到新' }
]

const MAX_VISIBLE_TEXT = 600
const MAX_EXPANDED_TEXT = 6000

const ROLE_LABELS = {
  admin: '管理员',
  reviewer: '审阅员',
  user: '普通用户'
}

/* ---------- 状态 ---------- */

// 部署模式：local 使用本机口令；cloud 使用 Access 同源会话（GET /api/session）。
const sessionMode = ref('checking') // checking | local | cloud | error
const sessionAuthenticated = ref(false)
const sessionRole = ref(null)
const sessionMessage = ref('')
const sessionForbidden = ref(false)

const activeSection = ref('reviews') // reviews | clues
const status = ref('pending')
const proposals = ref([])
const allCache = ref(null)
const selected = ref(null)

const listState = ref('loading') // loading | ready | error
const listError = ref('')
const listErrorKind = ref('')
const refreshing = ref(false)

const filters = reactive({
  q: '',
  year: '',
  level: '',
  field: '',
  sort: 'newest'
})

// 审阅口令只存在当前组件内存里：不写 localStorage / sessionStorage / cookie，也不进 URL。
const token = ref('')
const tokenDraft = ref('')
const loginError = ref('')
const loggingIn = ref(false)
const tokenInput = ref(null)

const reasonDraft = ref('')
const reasonInput = ref(null)
const submitting = ref(false)
const actionError = ref('')
const actionErrorKind = ref('')
const actionNotice = ref('')
const conflictMessage = ref('')

const expanded = reactive({ old: false, new: false })
const rawOpen = reactive({ old: false, new: false })

// 几何提案的 oldValue 为 null：按需从 /api/features 读取原要素几何做“修订前”对照。
const originalGeometry = ref(null)
const originalGeometryState = ref('idle') // idle | loading | ready | error
const originalGeometryError = ref('')
let originalGeometryController = null
let originalGeometrySeq = 0

// 多面拓扑变更独立审核：复用同一口令与会话；auth-needed 时高亮本机口令栏。
const topologyNeedsToken = ref(false)
const topologyRefreshTick = ref(0)

const detailRef = ref(null)

let mounted = false
let sessionSeq = 0
let listSeq = 0
let countsSeq = 0
let sessionController = null
let listController = null
let countsController = null
let actionController = null
const topologyKey = ref(0)

function invalidateReviewRequests() {
  listController?.abort()
  countsController?.abort()
  actionController?.abort()
  listSeq++
  countsSeq++
  actionController = null
  submitting.value = false
  refreshing.value = false
}

function handleAuthFailure() {
  if (!mounted || sessionMode.value === 'checking') return
  const cloud = sessionMode.value === 'cloud'
  if (!cloud && !token.value) return
  sessionController?.abort()
  sessionSeq++
  invalidateReviewRequests()
  resetDataState()
  token.value = ''
  tokenDraft.value = ''
  loginError.value = ''
  topologyKey.value++
  if (cloud) {
    sessionAuthenticated.value = false
    sessionRole.value = null
    sessionMessage.value = '会话未授权或已过期，请重新登录后检测会话。'
  } else {
    listState.value = 'error'
    listErrorKind.value = 'auth'
    listError.value = '审阅口令已失效，请重新登录。'
  }
}

/* ---------- 通用小工具 ---------- */

function errorMessage(error, fallback) {
  if (error instanceof ReviewApiError && error.message) return error.message
  return fallback
}

function errorKind(error) {
  return error instanceof ReviewApiError ? error.kind : 'unknown'
}

function yearLabel(year) {
  if (year === null || year === undefined || year === '') return '年份未填'
  const text = String(year).trim()
  return text ? `${text} 年` : '年份未填'
}

function timeOf(proposal) {
  const value = Date.parse(proposal.createdAt)
  return Number.isFinite(value) ? value : 0
}

function focusToken() {
  nextTick(() => {
    const el = tokenInput.value
    if (!el) return
    el.focus()
    if (typeof el.select === 'function') el.select()
  })
}

function setSection(next) {
  if (next !== 'reviews' && next !== 'clues') return
  if (activeSection.value === next) return
  activeSection.value = next
  clearActionFeedback()
}

function clearActionFeedback() {
  actionError.value = ''
  actionErrorKind.value = ''
  actionNotice.value = ''
  conflictMessage.value = ''
}

function roleLabel(role) {
  return ROLE_LABELS[role] || '未授权角色'
}

const cloudMode = computed(() => sessionMode.value === 'cloud')
const cloudAuthorized = computed(
  () => sessionMode.value === 'cloud' && sessionAuthenticated.value && isReviewRole(sessionRole.value)
)
const cloudBlocked = computed(() => sessionMode.value === 'cloud' && !cloudAuthorized.value)
const reviewAuthorized = computed(() => {
  if (sessionMode.value === 'cloud') return cloudAuthorized.value
  return sessionMode.value === 'local' && Boolean(token.value)
})
const apiMode = computed(() => (sessionMode.value === 'cloud' ? 'cloud' : 'local'))
const scopeLabel = computed(() => (sessionMode.value === 'local' ? '本机修订层' : '修订层'))

const cloudGateTitle = computed(() => {
  if (sessionForbidden.value) return '云端会话无权访问审阅接口'
  if (sessionAuthenticated.value) return '当前账号没有审阅权限'
  return '云端会话未登录或已过期'
})

const cloudGateText = computed(() => {
  if (sessionAuthenticated.value) {
    const role = sessionRole.value
    const roleText = role ? `${roleLabel(role)}（${role}）` : '未授权角色'
    const extra = sessionMessage.value ? ` ${sessionMessage.value}` : ''
    return `当前已登录，但角色为${roleText}；审阅仅对 reviewer 或 admin 开放。请联系管理员授权，或在 Access 退出后重新访问本页。${extra}`
  }
  return sessionMessage.value || '请通过 Access 登录 /review/ 后刷新本页。'
})

function resetDataState() {
  clearFeatureCaches()
  activeSection.value = 'reviews'
  filters.q = ''
  filters.year = ''
  filters.level = ''
  filters.field = ''
  proposals.value = []
  allCache.value = null
  selected.value = null
  listError.value = ''
  listErrorKind.value = ''
  listState.value = 'ready'
  clearActionFeedback()
  originalGeometryController?.abort()
  originalGeometrySeq++
  originalGeometry.value = null
  originalGeometryState.value = 'idle'
  originalGeometryError.value = ''
  expanded.old = false
  expanded.new = false
  rawOpen.old = false
  rawOpen.new = false
  reasonDraft.value = ''
  topologyNeedsToken.value = false
}

function reloadForLogin() {
  if (typeof window !== 'undefined') window.location.reload()
}

/**
 * 回环地址使用本机口令；其他地址检测 /api/session，
 * 按云端角色决定是否加载审阅列表，接口异常时不启用本机口令。
 */
async function checkSession() {
  sessionController?.abort()
  const controller = new AbortController()
  sessionController = controller
  const seq = ++sessionSeq

  invalidateReviewRequests()
  topologyKey.value++

  sessionMode.value = 'checking'
  sessionMessage.value = ''
  sessionForbidden.value = false
  resetDataState()

  try {
    const result = await fetchSession({ signal: controller.signal })
    if (!mounted || seq !== sessionSeq) return
    sessionMode.value = result.mode

    if (result.mode === 'local') {
      sessionAuthenticated.value = false
      sessionRole.value = null
      sessionForbidden.value = false
      if (!token.value) {
        listState.value = 'ready'
        return
      }
      listState.value = 'loading'
      const ok = await loadList(status.value, { selectMode: 'first' })
      if (ok && mounted && seq === sessionSeq) loadAllCounts()
      return
    }

    if (result.mode === 'cloud') {
      sessionMode.value = 'cloud'
      sessionAuthenticated.value = Boolean(result.authenticated)
      sessionRole.value = result.role || null
      sessionForbidden.value = Boolean(result.forbidden)
      sessionMessage.value = result.message || ''
      // 云端模式隐藏并清空本机口令
      token.value = ''
      tokenDraft.value = ''
      loginError.value = ''
      if (sessionAuthenticated.value && isReviewRole(sessionRole.value)) {
        listState.value = 'loading'
        const ok = await loadList(status.value, { selectMode: 'first' })
        if (ok && mounted && seq === sessionSeq) loadAllCounts()
      } else {
        listState.value = 'ready'
      }
      return
    }

    sessionMode.value = 'error'
    sessionAuthenticated.value = false
    sessionRole.value = null
    sessionForbidden.value = false
    sessionMessage.value = result.message || '无法确认登录状态，请稍后重试。'
  } catch (error) {
    if (error?.name === 'AbortError' || !mounted || seq !== sessionSeq) return
    sessionMode.value = 'error'
    sessionAuthenticated.value = false
    sessionRole.value = null
    sessionForbidden.value = false
    sessionMessage.value = '确认登录状态失败，请稍后重试。'
  }
}

/* ---------- 列表与选择 ---------- */

async function loadList(targetStatus, { selectMode = 'first', silent = false, reportError = true } = {}) {
  listController?.abort()
  const controller = new AbortController()
  listController = controller
  const seq = ++listSeq

  if (!silent) {
    listState.value = 'loading'
    listError.value = ''
    listErrorKind.value = ''
  }

  try {
    const items = await listReviews({
      status: targetStatus,
      token: token.value,
      mode: apiMode.value,
      signal: controller.signal
    })
    if (!mounted || seq !== listSeq) return false

    proposals.value = items
    if (targetStatus === 'all') allCache.value = items
    listState.value = 'ready'
    listError.value = ''
    listErrorKind.value = ''

    if (selectMode === 'first') {
      const current = selected.value
      const keep = current ? items.find(item => item.idText === current.idText) : null
      if (keep) {
        selected.value = keep
      } else {
        const fallback = visible.value[0] || null
        if (fallback) selected.value = fallback
        else selected.value = null
      }
    }
    return true
  } catch (error) {
    if (error?.name === 'AbortError' || seq !== listSeq || !mounted) return false
    const message = errorMessage(error, '加载修订建议失败，请稍后重试。')
    const kind = errorKind(error)
    if (kind === 'auth' && (cloudMode.value || token.value)) {
      handleAuthFailure()
      return false
    }
    if (reportError) {
      listError.value = message
      listErrorKind.value = kind
    }
    if (!silent) {
      listState.value = 'error'
      proposals.value = []
      if (selectMode === 'first') selected.value = null
    }
    return false
  }
}

async function loadAllCounts() {
  countsController?.abort()
  const controller = new AbortController()
  countsController = controller
  const seq = ++countsSeq

  try {
    const items = await listReviews({
      status: 'all',
      token: token.value,
      mode: apiMode.value,
      signal: controller.signal
    })
    if (!mounted || seq !== countsSeq) return false
    allCache.value = items
    if (selected.value) {
      const fresh = items.find(item => item.idText === selected.value.idText)
      if (fresh) selected.value = fresh
    }
    return true
  } catch (error) {
    if (mounted && seq === countsSeq && errorKind(error) === 'auth' && (cloudMode.value || token.value)) {
      handleAuthFailure()
    }
    return false
  }
}

function reconcileSelection() {
  const current = selected.value
  const pool = [...(allCache.value || [])]
  for (const item of proposals.value) {
    if (!pool.some(other => other.idText === item.idText)) pool.push(item)
  }
  if (current) {
    const fresh = pool.find(item => item.idText === current.idText)
    selected.value = fresh || visible.value[0] || null
  } else {
    selected.value = visible.value[0] || null
  }
}

function setStatus(next) {
  if (next === status.value || !STATUS_TABS.some(tab => tab.value === next)) return
  status.value = next
  clearActionFeedback()
  const currentSession = sessionSeq
  loadList(next, { selectMode: 'first' }).then(ok => {
    if (ok && mounted && currentSession === sessionSeq && !allCache.value) loadAllCounts()
  })
}

function refreshQuietly() {
  if (!mounted) return
  loadList(status.value, { selectMode: 'keep', silent: true, reportError: false })
  loadAllCounts()
}

async function login() {
  if (loggingIn.value) return
  const candidate = tokenDraft.value.trim()
  if (!candidate) {
    loginError.value = '请输入密码。'
    return
  }
  loggingIn.value = true
  loginError.value = ''
  const currentSession = sessionSeq
  try {
    await listReviews({ status: 'pending', token: candidate, mode: 'local' })
    if (!mounted || currentSession !== sessionSeq || sessionMode.value !== 'local') return
    sessionSeq++
    invalidateReviewRequests()
    resetDataState()
    topologyKey.value++
    token.value = candidate
    tokenDraft.value = ''
    await refresh()
  } catch (error) {
    if (!mounted || currentSession !== sessionSeq || sessionMode.value !== 'local') return
    loginError.value = errorKind(error) === 'auth'
      ? '密码错误，请重试。'
      : errorMessage(error, '登录失败，请稍后重试。')
  } finally {
    loggingIn.value = false
  }
}

async function refresh() {
  if (refreshing.value) return
  refreshing.value = true
  const currentSession = sessionSeq
  clearActionFeedback()
  // 顶层的“刷新数据 / 应用并刷新”同时驱动下方拓扑变更区块静默刷新
  topologyRefreshTick.value++
  try {
    const ok = await loadList(status.value, {
      selectMode: 'keep',
      silent: true,
      reportError: true
    })
    if (!mounted || currentSession !== sessionSeq) return
    if (ok) {
      await loadAllCounts()
      if (!mounted || currentSession !== sessionSeq) return
      reconcileSelection()
    }
  } finally {
    if (mounted && currentSession === sessionSeq) refreshing.value = false
  }
}

function selectProposal(proposal, { scroll = true } = {}) {
  selected.value = proposal || null
  if (!proposal || !scroll) return
  nextTick(() => {
    if (typeof window === 'undefined') return
    if (window.matchMedia && window.matchMedia('(max-width: 900px)').matches) {
      detailRef.value?.scrollIntoView({ behavior: 'smooth', block: 'start' })
    }
  })
}

/* ---------- 筛选与派生列表 ---------- */

const statusItems = computed(() => {
  const active = status.value
  return proposals.value.filter(item => active === 'all' || item.status === active)
})

const optionSource = computed(() => {
  const seen = new Set()
  const out = []
  const push = list => {
    if (!list) return
    for (const item of list) {
      if (seen.has(item.idText)) continue
      seen.add(item.idText)
      out.push(item)
    }
  }
  push(proposals.value)
  push(allCache.value)
  return out
})

function buildOptions(values, labeler, sorter) {
  const map = new Map()
  for (const value of values) {
    if (value === null || value === undefined) continue
    const key = String(value).trim()
    if (!key || map.has(key)) continue
    map.set(key, value)
  }
  const list = [...map.entries()].map(([key, raw]) => ({
    value: key,
    label: labeler(raw, key)
  }))
  if (sorter) list.sort(sorter)
  return list
}

const yearOptions = computed(() =>
  buildOptions(
    optionSource.value.map(item => item.year),
    (raw, key) => `${key} 年`,
    (a, b) => {
      const na = Number(a.value)
      const nb = Number(b.value)
      if (Number.isFinite(na) && Number.isFinite(nb) && na !== nb) return nb - na
      return a.value.localeCompare(b.value, 'zh-CN')
    }
  )
)

const levelOptions = computed(() =>
  buildOptions(
    optionSource.value.map(item => item.level),
    (raw, key) => levelLabel(raw),
    (a, b) => a.label.localeCompare(b.label, 'zh-CN')
  )
)

const fieldOptions = computed(() =>
  buildOptions(
    optionSource.value.map(item => item.field),
    (raw, key) => fieldLabel(raw),
    (a, b) => a.label.localeCompare(b.label, 'zh-CN')
  )
)

const hasActiveFilters = computed(() =>
  Boolean(filters.q.trim() || filters.year || filters.level || filters.field)
)

function clearFilters() {
  filters.q = ''
  filters.year = ''
  filters.level = ''
  filters.field = ''
}

function searchHaystack(item) {
  return [
    item.name,
    item.province,
    item.featureId,
    item.idText,
    item.field,
    fieldLabel(item.field),
    item.level,
    levelLabel(item.level),
    item.reason,
    item.source,
    item.reviewReason,
    String(item.year ?? ''),
    statusLabel(item.status)
  ]
    .join('\n')
    .toLowerCase()
}

const visible = computed(() => {
  const q = filters.q.trim().toLowerCase()
  let list = statusItems.value

  if (filters.year !== '') list = list.filter(item => String(item.year ?? '').trim() === filters.year)
  if (filters.level !== '') list = list.filter(item => String(item.level ?? '').trim() === filters.level)
  if (filters.field !== '') list = list.filter(item => String(item.field ?? '').trim() === filters.field)
  if (q) list = list.filter(item => searchHaystack(item).includes(q))

  const sorted = [...list]
  const mode = filters.sort
  sorted.sort((a, b) => {
    if (mode === 'year-desc' || mode === 'year-asc') {
      const ya = Number(a.year)
      const yb = Number(b.year)
      const va = Number.isFinite(ya) ? ya : Number.NEGATIVE_INFINITY
      const vb = Number.isFinite(yb) ? yb : Number.NEGATIVE_INFINITY
      if (va !== vb) return mode === 'year-asc' ? va - vb : vb - va
    }
    const ta = timeOf(a)
    const tb = timeOf(b)
    if (ta !== tb) return mode === 'oldest' ? ta - tb : tb - ta
    return a.idText.localeCompare(b.idText, 'zh-CN')
  })
  return sorted
})

const counts = computed(() => {
  if (!allCache.value) return null
  const result = { pending: 0, accepted: 0, rejected: 0, all: allCache.value.length }
  for (const item of allCache.value) {
    if (item.status === 'pending' || item.status === 'accepted' || item.status === 'rejected') {
      result[item.status]++
    }
  }
  return result
})

function countFor(tabValue) {
  if (!counts.value) return null
  return counts.value[tabValue] ?? null
}

const activeTabLabel = computed(() => {
  return STATUS_TABS.find(tab => tab.value === status.value)?.label || '建议'
})

const emptyListText = computed(() => {
  if (hasActiveFilters.value && statusItems.value.length) return '当前筛选条件下没有匹配的修改。'
  if (status.value === 'all') return '暂无修改记录。'
  if (status.value === 'pending') return '暂无待审核的修改。'
  return `暂无${activeTabLabel.value}修改。`
})

const needsToken = computed(
  () =>
    sessionMode.value === 'local' &&
    (listErrorKind.value === 'auth' || actionErrorKind.value === 'auth' || topologyNeedsToken.value)
)

watch(
  () => [filters.q, filters.year, filters.level, filters.field],
  () => {
    const current = selected.value
    if (current && visible.value.some(item => item.idText === current.idText)) return
    selectProposal(visible.value[0] || null, { scroll: false })
  }
)

/* ---------- 详情：取值对照 ---------- */

watch(
  () => selected.value?.idText || '',
  () => {
    reasonDraft.value = ''
    clearActionFeedback()
    expanded.old = false
    expanded.new = false
    rawOpen.old = false
    rawOpen.new = false
    loadOriginalGeometryForSelection()
  }
)

const selectedId = computed(() => selected.value?.idText || '')
const selectedTone = computed(() => (selected.value ? statusTone(selected.value.status) : 'unknown'))
const selectedStatusLabel = computed(() => (selected.value ? statusLabel(selected.value.status) : ''))

const showPublicFieldsNote = computed(() => {
  const proposal = selected.value
  if (!proposal || proposal.status !== 'accepted') return false
  return !proposal.reason && !proposal.source
})

function isMissingValue(value) {
  return value === null || value === undefined || (typeof value === 'string' && value.trim() === '')
}

const needsOriginalGeometry = computed(() => {
  const proposal = selected.value
  return Boolean(proposal && fieldIsGeometry(proposal.field) && isMissingValue(proposal.oldValue))
})

async function loadOriginalGeometryForSelection() {
  originalGeometryController?.abort()
  const seq = ++originalGeometrySeq
  const proposal = selected.value
  originalGeometry.value = null
  originalGeometryError.value = ''

  if (!proposal || !needsOriginalGeometry.value) {
    originalGeometryState.value = 'idle'
    return
  }

  originalGeometryState.value = 'loading'
  const controller = new AbortController()
  originalGeometryController = controller

  try {
    const geometry = await fetchOriginalGeometry(proposal, { signal: controller.signal })
    if (!mounted || seq !== originalGeometrySeq || controller !== originalGeometryController) return
    originalGeometry.value = geometry
    originalGeometryState.value = 'ready'
  } catch (error) {
    if (
      error?.name === 'AbortError' ||
      !mounted ||
      seq !== originalGeometrySeq ||
      controller !== originalGeometryController
    ) {
      return
    }
    originalGeometry.value = null
    originalGeometryState.value = 'error'
    originalGeometryError.value =
      error && typeof error.message === 'string' && error.message
        ? error.message
        : '读取原几何失败，请重试。'
  }
}

function retryOriginalGeometry() {
  clearFeatureCaches()
  loadOriginalGeometryForSelection()
}

function buildValueView(key, label, rawKey, value, analysisOverride = null) {
  const analysis = analysisOverride || analyzeValue(value)
  const view = {
    key,
    label,
    rawKey,
    a: analysis,
    total: 0,
    shown: '',
    expandable: false,
    truncatedAtLimit: false,
    originalGeometry: false,
    origState: 'idle',
    origError: ''
  }
  if (analysis.kind === 'text' || analysis.kind === 'number' || analysis.kind === 'boolean') {
    const full = analysis.text
    view.total = full.length
    const limit = expanded[key] ? MAX_EXPANDED_TEXT : MAX_VISIBLE_TEXT
    view.shown = full.length > limit ? full.slice(0, limit) : full
    view.expandable = full.length > MAX_VISIBLE_TEXT
    view.truncatedAtLimit = full.length > limit
  }
  return view
}

const valueViews = computed(() => {
  const proposal = selected.value
  if (!proposal) return []

  const useOriginal = needsOriginalGeometry.value
  let oldAnalysis = analyzeValue(proposal.oldValue)
  let oldRawValue = proposal.oldValue
  if (useOriginal) {
    oldRawValue = originalGeometry.value
    oldAnalysis =
      originalGeometryState.value === 'ready' && originalGeometry.value
        ? analyzeValue(originalGeometry.value)
        : analyzeValue(null)
  }

  const views = [
    buildValueView('old', '修订前', 'oldValue', oldRawValue, oldAnalysis),
    buildValueView('new', '修订后', 'newValue', proposal.newValue)
  ]
  if (useOriginal) {
    views[0].originalGeometry = true
    views[0].origState = originalGeometryState.value
    views[0].origError = originalGeometryError.value
  }
  return views
})

const geometryComparison = computed(() => {
  const views = valueViews.value
  if (views.length < 2) return null
  const oldAnalysis = views[0].a
  const newAnalysis = views[1].a
  if (!oldAnalysis.geometry && !newAnalysis.geometry) return null
  return compareGeometryShapes(
    oldAnalysis.geometry ? oldAnalysis.shape : null,
    newAnalysis.geometry ? newAnalysis.shape : null
  )
})

const geometryFieldUnparsed = computed(() => {
  const proposal = selected.value
  if (!proposal) return false
  if (!fieldIsGeometry(proposal.field)) return false
  if (needsOriginalGeometry.value && originalGeometryState.value !== 'ready') return false
  return !geometryComparison.value
})

const geometryWarning = computed(() => {
  const proposal = selected.value
  if (!proposal) return ''
  const isGeometryProposal = fieldIsGeometry(proposal.field) || Boolean(geometryComparison.value)
  if (!isGeometryProposal) return ''
  if (proposal.geometryVerified === false) {
    return proposal.geometryWarning || '该几何建议尚未完成完整拓扑核验，请人工仔细核对图形变化。'
  }
  return proposal.geometryWarning || ''
})

const geometryAriaLabel = computed(() => {
  const comparison = geometryComparison.value
  if (!comparison) return ''
  const oldCount = comparison.oldStats ? comparison.oldStats.vertexCount : 0
  const newCount = comparison.newStats ? comparison.newStats.vertexCount : 0
  return `几何对照图：修订前顶点 ${oldCount}，修订后顶点 ${newCount}；${comparison.delta.bboxText}。`
})

const valueDeltaNote = computed(() => {
  const views = valueViews.value
  if (views.length < 2) return ''
  const a = views[0].a
  const b = views[1].a
  if (!a || !b) return ''
  if (a.kind === 'empty' && b.kind === 'empty') return '两侧均为空'
  if (a.kind === 'number' && b.kind === 'number') {
    const na = Number(a.text)
    const nb = Number(b.text)
    if (Number.isFinite(na) && Number.isFinite(nb)) {
      const delta = nb - na
      if (delta === 0) return '数值未变化'
      const rounded = Math.round(delta * 1e6) / 1e6
      return `数值变化 ${rounded > 0 ? '+' : ''}${rounded}`
    }
  }
  if (a.kind === 'geometry' && b.kind === 'geometry') return '几何变化见下方图形对照'
  if (a.kind === 'geometry' || b.kind === 'geometry') return '仅一侧为几何对象，图形对照仅绘制可解析的一侧'
  if (a.kind === 'json' || b.kind === 'json') return ''
  if (a.kind !== 'empty' && b.kind !== 'empty') {
    return `字符数 ${formatInteger(a.text.length)} → ${formatInteger(b.text.length)}`
  }
  return ''
})

function itemChangeText(item) {
  const oldPreview = previewValue(item.oldValue, item.field)
  const newPreview = previewValue(item.newValue, item.field)
  if (oldPreview.geometry || newPreview.geometry) return '几何对照'
  return `${oldPreview.text} → ${newPreview.text}`
}

function toggleExpanded(key) {
  expanded[key] = !expanded[key]
}

function toggleRaw(key) {
  rawOpen[key] = !rawOpen[key]
}

const placeholderTitle = computed(() => {
  if (listState.value === 'loading') return '正在加载修订建议'
  if (listState.value === 'error') {
    if (listErrorKind.value === 'auth') {
      return cloudMode.value ? '云端会话无权访问' : '需要审阅口令'
    }
    return '暂时无法加载列表'
  }
  if (!statusItems.value.length) return '暂无可审阅的建议'
  if (!visible.value.length && hasActiveFilters.value) return '当前筛选没有匹配项'
  return '选择一条修订建议'
})

const placeholderText = computed(() => {
  if (listState.value === 'loading') return '正在读取修订建议…'
  if (listState.value === 'error') {
    if (listErrorKind.value === 'auth') {
      if (cloudMode.value) {
        return '云端会话无权访问或已过期，请重新通过 Access 登录 /review/，确认角色为 reviewer 或 admin 后重新检测会话。'
      }
      return '请在页面顶部输入密码登录，或切换到「已采纳」查看公开记录。'
    }
    return listError.value || '请稍后重试加载列表。'
  }
  if (!statusItems.value.length) return emptyListText.value
  if (!visible.value.length && hasActiveFilters.value) {
    return '调整或清除筛选条件后，再选择一条建议。'
  }
  return '从列表中选择一条建议，查看修订前后对照、修订依据与审阅操作。'
})

/* ---------- 提交审阅决定 ---------- */

function patchProposal(updated) {
  const idx = proposals.value.findIndex(item => item.idText === updated.idText)
  if (idx !== -1) {
    const next = proposals.value.slice()
    next[idx] = updated
    proposals.value = next
  }
  if (Array.isArray(allCache.value)) {
    const cacheIdx = allCache.value.findIndex(item => item.idText === updated.idText)
    if (cacheIdx === -1) {
      allCache.value = [updated, ...allCache.value]
    } else {
      const nextCache = allCache.value.slice()
      nextCache[cacheIdx] = updated
      allCache.value = nextCache
    }
  }
}

function successText(decision, resultingStatus) {
  const base =
    decision === 'accept'
      ? `已采纳该建议，仅写入${scopeLabel.value}。`
      : decision === 'reject'
        ? `已驳回该建议，仅写入${scopeLabel.value}。`
        : `已撤回审阅决定，建议恢复为待审（仅影响${scopeLabel.value}）。`
  const expected = decision === 'accept' ? 'accepted' : decision === 'reject' ? 'rejected' : 'pending'
  if (resultingStatus && resultingStatus !== expected) {
    return `${base} 当前状态：${statusLabel(resultingStatus)}。`
  }
  return base
}

async function handleConflict(targetIdText, message) {
  if (!mounted) return
  const currentSession = sessionSeq
  await Promise.all([
    loadList(status.value, { selectMode: 'keep', silent: true, reportError: false }),
    loadAllCounts()
  ])
  if (!mounted || currentSession !== sessionSeq) return
  const stillSelected = selected.value && selected.value.idText === targetIdText
  const pool = [...(allCache.value || []), ...proposals.value]
  const fresh = pool.find(item => item.idText === targetIdText)
  if (fresh && stillSelected) selected.value = fresh
  if (stillSelected || !selected.value) {
    const base = message || '该建议已被其他审阅操作处理，已为您刷新最新状态。'
    if (fresh) {
      conflictMessage.value = `${base} 最新状态：${statusLabel(fresh.status)}。请确认后再操作。`
    } else {
      conflictMessage.value = `${base} 未能定位该建议的最新数据，请点击“刷新数据”重试。`
    }
  }
}

async function syncAfterMissingResponse(targetIdText) {
  const currentSession = sessionSeq
  await Promise.all([
    loadList(status.value, { selectMode: 'keep', silent: true, reportError: false }),
    loadAllCounts()
  ])
  if (!mounted || currentSession !== sessionSeq) return
  const pool = [...(allCache.value || []), ...proposals.value]
  const fresh = pool.find(item => item.idText === targetIdText)
  if (fresh && selected.value && selected.value.idText === targetIdText) {
    selected.value = fresh
  } else if (!fresh && selected.value && selected.value.idText === targetIdText) {
    actionError.value = '操作已提交，但未能在最新列表中定位该建议，请点击“刷新数据”确认结果。'
    actionErrorKind.value = 'http'
  }
}

async function submit(decision) {
  const proposal = selected.value
  if (!proposal || submitting.value) return

  if (decision === 'accept' || decision === 'reject') {
    if (proposal.status !== 'pending') {
      conflictMessage.value = '该建议当前不是待审状态，可能已被处理。请刷新最新状态后再操作。'
      return
    }
  } else if (decision === 'revert') {
    if (proposal.status !== 'accepted' && proposal.status !== 'rejected') {
      conflictMessage.value = '只有已采纳或已驳回的建议可以撤回。请刷新最新状态后再操作。'
      return
    }
  } else {
    return
  }

  const reasonText = reasonDraft.value.trim()
  if (!reasonText) {
    actionError.value =
      decision === 'reject'
        ? '驳回建议前请填写审阅理由（1–1000 字），便于提交者了解驳回原因。'
        : decision === 'accept'
          ? '采纳建议前请填写审阅理由（1–1000 字）。'
          : '撤回审阅决定前请填写理由（1–1000 字）。'
    actionErrorKind.value = 'validation'
    actionNotice.value = ''
    conflictMessage.value = ''
    nextTick(() => reasonInput.value?.focus())
    return
  }
  if (reasonText.length > 1000) {
    actionError.value = '审阅理由请控制在 1000 字以内。'
    actionErrorKind.value = 'validation'
    return
  }

  actionError.value = ''
  actionErrorKind.value = ''
  actionNotice.value = ''
  conflictMessage.value = ''
  submitting.value = true

  actionController?.abort()
  const controller = new AbortController()
  actionController = controller

  const targetId = proposal.id
  const targetIdText = proposal.idText

  try {
    const updated = await submitDecision({
      id: targetId,
      decision,
      reason: reasonText,
      token: token.value,
      mode: apiMode.value,
      signal: controller.signal
    })
    if (!mounted || controller !== actionController) return

    if (updated) {
      const stillSelected = Boolean(selected.value && selected.value.idText === targetIdText)
      patchProposal(updated)
      if (stillSelected) {
        selected.value = updated
        reasonDraft.value = ''
        actionNotice.value = successText(decision, updated.status)
      }
      refreshQuietly()
    } else {
      await syncAfterMissingResponse(targetIdText)
      if (mounted && controller === actionController && selected.value && selected.value.idText === targetIdText) {
        reasonDraft.value = ''
        actionNotice.value = successText(decision, selected.value.status)
      }
    }
  } catch (error) {
    if (error?.name === 'AbortError') return
    if (!mounted || controller !== actionController) return
    const kind = errorKind(error)
    const message = errorMessage(error, '提交审阅决定失败，请稍后重试。')
    const stillSelected = Boolean(selected.value && selected.value.idText === targetIdText)
    if (kind === 'conflict') {
      if (stillSelected) conflictMessage.value = message
      await handleConflict(targetIdText, message)
    } else if (kind === 'auth') {
      if (cloudMode.value || token.value) {
        handleAuthFailure()
      } else if (stillSelected) {
        actionError.value = message
        actionErrorKind.value = 'auth'
        focusToken()
      }
    } else {
      if (stillSelected) {
        actionError.value = message
        actionErrorKind.value = kind
      }
    }
  } finally {
    if (mounted && controller === actionController) submitting.value = false
  }
}

/* ---------- 生命周期 ---------- */

onMounted(() => {
  mounted = true
  checkSession()
})

onBeforeUnmount(() => {
  mounted = false
  sessionSeq++
  listSeq++
  countsSeq++
  originalGeometrySeq++
  sessionController?.abort()
  listController?.abort()
  countsController?.abort()
  actionController?.abort()
  originalGeometryController?.abort()
  clearFeatureCaches()
  // 离开页面时清空内存中的口令
  token.value = ''
  tokenDraft.value = ''
  loginError.value = ''
})
</script>

<template>
  <div class="review-page">
    <div class="wrap review-wrap">
      <header class="review-head">
        <div class="head-copy">
          <h1>{{ activeSection === 'clues' ? '线索处理' : '修改审核' }}</h1>
          <p class="lede">
            {{
              activeSection === 'clues'
                ? '核对提交线索与私有附件，选择采纳或驳回，不会直接改动地图。'
                : '逐条核对修改，选择采纳、驳回或撤回。'
            }}
          </p>
        </div>
      </header>

      <div v-if="sessionMode === 'checking'" class="session-gate" role="status">
        <div class="gate-icon" aria-hidden="true">
          <svg viewBox="0 0 48 48" fill="none">
            <path d="M24 5 40 11v11c0 9.6-6.4 17.4-16 21-9.6-3.6-16-11.4-16-21V11L24 5Z" />
            <path d="M17 24.5 22 29.5 31.5 19" />
          </svg>
        </div>
        <h2>正在确认登录状态…</h2>
        <p>正在检查云端 Access 同源会话或本机审阅服务。</p>
      </div>

      <div v-else-if="sessionMode === 'error'" class="session-gate" role="alert">
        <div class="gate-icon" aria-hidden="true">
          <svg viewBox="0 0 48 48" fill="none">
            <path d="M24 5 40 11v11c0 9.6-6.4 17.4-16 21-9.6-3.6-16-11.4-16-21V11L24 5Z" />
            <path d="M24 16v10M24 32.5v1" />
          </svg>
        </div>
        <h2>无法确认登录状态</h2>
        <p>{{ sessionMessage || '请稍后重试。' }}</p>
        <div class="gate-actions">
          <button type="button" class="btn primary" @click="checkSession">重试</button>
        </div>
        <p class="gate-hint">
          若为本机服务，请确认本机审阅后端已启动；若为云端部署，请检查网络与 Access 配置。
        </p>
      </div>

      <div v-else-if="cloudBlocked" class="session-gate" role="alert">
        <div class="gate-icon" aria-hidden="true">
          <svg viewBox="0 0 48 48" fill="none">
            <path d="M24 5 40 11v11c0 9.6-6.4 17.4-16 21-9.6-3.6-16-11.4-16-21V11L24 5Z" />
            <rect x="17" y="22" width="14" height="10" rx="2" />
            <path d="M20 22v-3a4 4 0 0 1 8 0v3" />
          </svg>
        </div>
        <span class="role-badge" :class="sessionAuthenticated ? 'is-limited' : 'is-muted'">
          {{
            sessionRole
              ? `${roleLabel(sessionRole)} · ${sessionRole}`
              : sessionAuthenticated
                ? '未授权角色'
                : '未登录'
          }}
        </span>
        <h2>{{ cloudGateTitle }}</h2>
        <p>{{ cloudGateText }}</p>
        <p class="gate-hint">公开地图、数据查询与下载无需登录，可照常使用；审阅仅对已授权审核员开放。</p>
        <div class="gate-actions">
          <button
            type="button"
            :class="['btn', sessionAuthenticated ? 'primary' : 'ghost-gate']"
            @click="checkSession"
          >
            重新检测会话
          </button>
          <button
            v-if="!sessionAuthenticated"
            type="button"
            class="btn primary"
            @click="reloadForLogin"
          >
            重新登录 / 刷新
          </button>
        </div>
      </div>

      <template v-else>
        <form v-if="sessionMode === 'local'" class="auth-bar" :class="{ 'needs-token': needsToken || loginError, 'auth-bar--gate': !token }" :aria-label="token ? '审核登录状态' : '审核登录'" @submit.prevent="login">
          <label v-if="token" class="auth-label" for="review-password"><strong>审核登录</strong></label>
          <div v-else class="login-card__head">
            <h2>审核登录</h2>
            <p>输入审核密码后，查看修改记录并进行审核。</p>
            <p>未持有审核口令时，公开地图、数据查询与下载无需登录仍可使用。</p>
          </div>
          <div class="auth-controls">
            <div class="auth-input-row">
              <input
                id="review-password"
                ref="tokenInput"
                aria-label="审阅口令"
                v-model="tokenDraft"
                class="field-control token-input"
                type="password"
                placeholder="输入密码"
                autocomplete="off"
                autocapitalize="off"
                spellcheck="false"
                maxlength="512"
                :disabled="loggingIn"
                :aria-invalid="Boolean(loginError)"
                :aria-describedby="loginError ? 'review-login-error' : undefined"
                @input="loginError = ''"
              />
              <button type="submit" class="btn-ghost small auth-apply" :disabled="loggingIn || refreshing">
                {{ loggingIn ? '登录中…' : '登录' }}
              </button>
            </div>
            <span v-if="loginError" id="review-login-error" role="alert">{{ loginError }}</span>
            <span v-else-if="token">已登录 <button type="button" class="link-button" @click="reloadForLogin">退出登录</button></span>
          </div>
        </form>

      <section v-else class="session-bar" aria-label="云端审阅会话">
        <div class="session-label">
          <svg class="auth-icon" viewBox="0 0 24 24" fill="none" aria-hidden="true">
            <path d="M12 3 20 6v6c0 4.8-3.2 8.7-8 10.5C7.2 20.7 4 16.8 4 12V6l8-3Z" />
            <path d="m8.5 12.2 2.4 2.4 4.6-4.8" />
          </svg>
          <div>
            <strong>云端审阅会话</strong>
            <span>
              已通过 Access 登录，当前角色：{{ roleLabel(sessionRole) }}（{{ sessionRole }}）。
            </span>
          </div>
        </div>
        <div class="session-controls">
          <span class="role-badge is-ok">{{ roleLabel(sessionRole) }} · {{ sessionRole }}</span>
          <button type="button" class="btn-ghost small" @click="checkSession">重新检测会话</button>
        </div>
      </section>

      <template v-if="reviewAuthorized">
        <div class="module-tabs" role="tablist" aria-label="审核模块">
          <button type="button" role="tab" class="module-tab" :aria-selected="activeSection === 'reviews' ? 'true' : 'false'" @click="setSection('reviews')">修改审核</button>
          <button type="button" role="tab" class="module-tab" :aria-selected="activeSection === 'clues' ? 'true' : 'false'" @click="setSection('clues')">线索处理</button>
        </div>
        <template v-if="activeSection === 'reviews'">
      <div class="status-bar">
        <div class="status-tabs" role="group" aria-label="按审核状态筛选">
          <button
            v-for="tab in STATUS_TABS"
            :key="tab.value"
            type="button"
            class="status-tab"
            :aria-pressed="status === tab.value ? 'true' : 'false'"
            @click="setStatus(tab.value)"
          >
            {{ tab.label }}
            <span v-if="countFor(tab.value) !== null" class="count">{{ countFor(tab.value) }}</span>
          </button>
        </div>
        <div class="status-actions">
          <button
            type="button"
            class="btn-ghost"
            :disabled="refreshing"
            aria-label="刷新修订建议列表"
            @click="refresh"
          >
            <svg
              class="refresh-icon"
              :class="{ spinning: refreshing }"
              viewBox="0 0 24 24"
              fill="none"
              aria-hidden="true"
            >
              <path d="M20 11a8 8 0 1 0-2.3 6.3" />
              <path d="M20 5v6h-6" />
            </svg>
            {{ refreshing ? '刷新中…' : '刷新数据' }}
          </button>
        </div>
      </div>

      <section class="filter-bar" aria-label="筛选与排序">
        <label class="filter-field filter-search">
          <span>关键词</span>
          <span class="search-input-wrap">
            <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
              <circle cx="10.8" cy="10.8" r="6.5" />
              <path d="m16 16 4.2 4.2" />
            </svg>
            <input
              v-model="filters.q"
              class="field-control"
              type="search"
              placeholder="名称、省份、要素 ID、依据…"
              autocomplete="off"
              spellcheck="false"
              aria-label="关键词筛选"
            />
          </span>
        </label>
        <label class="filter-field">
          <span>年份</span>
          <select v-model="filters.year" class="field-control" aria-label="按年份筛选">
            <option value="">全部年份</option>
            <option v-for="opt in yearOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
          </select>
        </label>
        <label class="filter-field">
          <span>行政级别</span>
          <select v-model="filters.level" class="field-control" aria-label="按行政级别筛选">
            <option value="">全部级别</option>
            <option v-for="opt in levelOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
          </select>
        </label>
        <label class="filter-field">
          <span>修订字段</span>
          <select v-model="filters.field" class="field-control" aria-label="按修订字段筛选">
            <option value="">全部字段</option>
            <option v-for="opt in fieldOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
          </select>
        </label>
        <label class="filter-field">
          <span>排序</span>
          <select v-model="filters.sort" class="field-control" aria-label="排序方式">
            <option v-for="opt in SORT_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
          </select>
        </label>
        <button v-if="hasActiveFilters" type="button" class="clear-filters" @click="clearFilters">
          清除筛选
        </button>
      </section>

      <p class="result-line" aria-live="polite">
        <span>
          {{ activeTabLabel }}：共 {{ statusItems.length }} 条<template v-if="hasActiveFilters">
            ，筛选后 {{ visible.length }} 条</template>
        </span>
      </p>

      <div v-if="listError && listState === 'ready'" class="alert alert-error banner" role="alert">
        <div class="alert-row">
          <span>{{ listError }}</span>
          <div class="alert-actions">
            <button type="button" class="link-button" :disabled="refreshing" @click="refresh">重试</button>
            <button type="button" class="link-button subtle" @click="listError = ''; listErrorKind = ''">关闭</button>
          </div>
        </div>
      </div>

      <div class="workspace">
        <aside class="list-panel" aria-label="修订建议列表">
          <div class="list-panel-head">
            <span>{{ activeTabLabel }}</span>
            <span class="list-panel-count">
              {{ visible.length }}<template v-if="statusItems.length !== visible.length"> / {{ statusItems.length }}</template> 条
            </span>
          </div>
          <div class="list-scroll">
            <div v-if="listState === 'loading'" class="list-state" role="status">
              <p class="state-title">正在加载修订建议…</p>
              <div v-for="n in 4" :key="n" class="skeleton-card" aria-hidden="true">
                <span class="skeleton-line w40"></span>
                <span class="skeleton-line w80"></span>
                <span class="skeleton-line w60"></span>
              </div>
            </div>

            <div v-else-if="listState === 'error' && !proposals.length" class="list-state">
              <template v-if="listErrorKind === 'auth'">
                <template v-if="cloudMode">
                  <p class="state-title">云端会话无权访问</p>
                  <p class="state-text">{{ listError }}</p>
                  <p class="state-text">
                    当前使用 Access 同源会话。请确认已通过 Access 登录 /review/ 且角色为 reviewer 或 admin，然后重新检测会话。
                  </p>
                  <button type="button" class="btn-ghost small" @click="checkSession">重新检测会话</button>
                </template>
                <template v-else>
                  <p class="state-title">此列表需要审阅口令</p>
                  <p class="state-text">{{ listError }}</p>
                  <p class="state-text">
                    请在页面顶部输入密码登录，或查看「已采纳」的公开记录。
                  </p>
                  <button type="button" class="btn-ghost small" @click="focusToken">填写口令</button>
                </template>
              </template>
              <template v-else>
                <p class="state-title">加载失败</p>
                <p class="state-text">{{ listError || '无法加载修订建议。' }}</p>
                <button type="button" class="btn-ghost small" :disabled="refreshing" @click="refresh">
                  重试
                </button>
              </template>
            </div>

            <div v-else-if="!visible.length" class="list-state">
              <p class="state-title">{{ hasActiveFilters && statusItems.length ? '没有匹配的修改' : (status === 'pending' ? '暂无待审核的修改' : '暂无修改') }}</p>
              <p class="state-text">{{ hasActiveFilters && statusItems.length ? '调整或清除筛选条件后再试。' : (status === 'pending' ? '新的修改提交后会显示在这里。' : emptyListText) }}</p>
              <button v-if="hasActiveFilters" type="button" class="btn-ghost small" @click="clearFilters">
                清除筛选条件
              </button>
            </div>

            <ul v-else class="proposal-list" aria-label="修订建议">
              <li v-for="item in visible" :key="item.idText">
                <button
                  type="button"
                  class="proposal-item"
                  :class="{ active: selected && selected.idText === item.idText }"
                  :aria-pressed="selected && selected.idText === item.idText ? 'true' : 'false'"
                  @click="selectProposal(item)"
                >
                  <span class="item-top">
                    <span class="pill" :class="`is-${statusTone(item.status)}`">{{ statusLabel(item.status) }}</span>
                    <span class="item-context">{{ yearLabel(item.year) }} · {{ levelLabel(item.level) }}</span>
                    <span v-if="item.geometryVerified === false" class="item-warn" title="几何未完成完整拓扑核验">几何待核</span>
                  </span>
                  <strong class="item-name">{{ item.name || '未命名要素' }}</strong>
                  <span class="item-field">
                    <span class="field-name">{{ fieldLabel(item.field) }}</span>
                    <span class="field-change">{{ itemChangeText(item) }}</span>
                  </span>
                  <span class="item-meta">{{ item.province || '省份未填' }} · {{ item.featureId || '要素 ID 未填' }}</span>
                  <span class="item-foot">
                    <span>{{ formatDateTime(item.createdAt) || '时间未记录' }}</span>
                    <span>#{{ item.idText }}</span>
                  </span>
                </button>
              </li>
            </ul>
          </div>
        </aside>

        <section ref="detailRef" class="detail-panel" aria-label="修订详情">
          <article v-if="selected" class="detail-card">
            <header class="detail-head">
              <div class="detail-title">
                <div class="detail-chips">
                  <span class="pill" :class="`is-${selectedTone}`">{{ selectedStatusLabel }}</span>
                  <span class="chip">{{ yearLabel(selected.year) }}</span>
                  <span class="chip">{{ levelLabel(selected.level) }}</span>
                  <span class="chip">ID {{ selectedId }}</span>
                </div>
                <h2>{{ selected.name || '未命名要素' }}</h2>
                <p class="detail-sub">
                  <span>{{ selected.province || '省份未填' }}</span>
                  <span aria-hidden="true">·</span>
                  <span>要素 ID：{{ selected.featureId || '未填' }}</span>
                </p>
              </div>
              <div class="field-badge">
                <span>修订字段</span>
                <strong>{{ fieldLabel(selected.field) }}</strong>
                <code v-if="selected.field && fieldLabel(selected.field) !== selected.field">{{ selected.field }}</code>
              </div>
            </header>

            <section class="detail-section compare-section">
              <h3 class="section-title">取值对照</h3>

              <div class="compare-grid">
                <template v-for="(view, index) in valueViews" :key="view.key">
                  <div v-if="index === 1" class="compare-arrow" aria-hidden="true">
                    <svg viewBox="0 0 24 24" fill="none">
                      <path d="M5 12h14M13 6l6 6-6 6" />
                    </svg>
                  </div>
                  <div class="value-col" :class="view.key === 'old' ? 'is-old' : 'is-new'">
                    <div class="value-col-head">
                      <strong>{{ view.label }}</strong>
                      <code v-if="!view.originalGeometry">{{ view.rawKey }}</code>
                      <code v-else>原几何快照</code>
                    </div>
                    <div class="value-body">
                      <template v-if="view.originalGeometry && view.origState !== 'ready'">
                        <p v-if="view.origState === 'error'" class="value-empty">
                          原几何读取失败：{{ view.origError }}
                        </p>
                        <p v-else class="value-empty">正在从要素库读取修订前原几何…</p>
                        <button
                          v-if="view.origState === 'error'"
                          type="button"
                          class="link-button"
                          @click="retryOriginalGeometry"
                        >
                          重试读取原几何
                        </button>
                        <p v-else class="value-note">
                          几何提案的 oldValue 为空；修订前图形按要素 ID 从 <code>/api/features</code> 读取。
                        </p>
                      </template>

                      <template v-else-if="view.a.kind === 'empty'">
                        <p class="value-empty">{{ view.key === 'old' ? '修订前没有值' : '修订后没有值' }}（空）</p>
                      </template>

                      <template v-else-if="view.a.kind === 'geometry'">
                        <div class="geom-summary">
                          <p class="geom-kind">
                            {{ view.a.stats.kindLabel }}
                            <span class="geom-type">{{ view.a.stats.typeLabel }}</span>
                          </p>
                          <p>{{ view.a.stats.partsText }} · 顶点 {{ formatInteger(view.a.stats.vertexCount) }}</p>
                          <p class="geom-bbox">外包框 {{ formatBBox(view.a.stats.bbox) }}</p>
                          <p v-if="view.originalGeometry" class="value-note orig-note">
                            修订前原几何来自要素库快照（oldValue 为空）。
                          </p>
                          <button
                            type="button"
                            class="link-button"
                            :aria-expanded="rawOpen[view.key] ? 'true' : 'false'"
                            @click="toggleRaw(view.key)"
                          >
                            {{ rawOpen[view.key] ? '收起原始几何' : '查看原始几何（截断显示）' }}
                          </button>
                          <template v-if="rawOpen[view.key]">
                            <pre class="value-pre">{{ view.a.raw.text }}{{ view.a.raw.truncated ? '…' : '' }}</pre>
                            <p v-if="view.a.raw.truncated" class="value-note">
                              原始内容过长，仅显示前 2,000 字符，不直接渲染完整坐标文本。
                            </p>
                          </template>
                        </div>
                      </template>

                      <template v-else-if="view.a.kind === 'json'">
                        <pre class="value-pre">{{ view.a.jsonText }}</pre>
                        <p v-if="view.a.jsonTruncated" class="value-note">对象内容较长，已截断显示。</p>
                      </template>

                      <template v-else>
                        <p class="value-text">{{ view.shown }}</p>
                        <p v-if="view.truncatedAtLimit" class="value-note">
                          原文共 {{ formatInteger(view.total) }} 字符，仅显示前
                          {{ formatInteger(expanded[view.key] ? MAX_EXPANDED_TEXT : MAX_VISIBLE_TEXT) }} 字符。
                        </p>
                        <button
                          v-if="view.expandable"
                          type="button"
                          class="link-button"
                          :aria-expanded="expanded[view.key] ? 'true' : 'false'"
                          @click="toggleExpanded(view.key)"
                        >
                          {{ expanded[view.key] ? '收起文本' : '展开全文' }}
                        </button>
                      </template>
                    </div>
                  </div>
                </template>
              </div>

              <p v-if="valueDeltaNote" class="delta-line">{{ valueDeltaNote }}</p>

              <div v-if="geometryFieldUnparsed" class="alert alert-warn">
                该建议的字段是几何字段，但旧值/新值未能解析为可对照的几何对象（可能为空、格式特殊或文本过长），已按文本摘要显示。
              </div>

              <div v-if="geometryComparison" class="geo-panel">
                <div class="geo-head">
                  <span class="geo-title">几何图形对照</span>
                  <div class="geo-legend" aria-hidden="true">
                    <span class="legend-item"><span class="legend-swatch is-old"></span>修订前</span>
                    <span class="legend-item"><span class="legend-swatch is-new"></span>修订后</span>
                  </div>
                </div>
                <p
                  v-if="needsOriginalGeometry && originalGeometryState !== 'ready'"
                  class="geo-loading-note"
                >
                  {{
                    originalGeometryState === 'error'
                      ? '修订前原几何未能读取，图形对照暂只绘制可解析的一侧；可在“修订前”栏重试。'
                      : '正在读取修订前原几何，图形对照暂只绘制修订后几何…'
                  }}
                </p>
                <div v-if="geometryComparison.hasDrawable" class="geo-svg-wrap">
                  <svg
                    class="geo-svg"
                    :viewBox="geometryComparison.viewBox"
                    preserveAspectRatio="xMidYMid meet"
                    role="img"
                    :aria-label="geometryAriaLabel"
                  >
                    <g class="geo-group geo-old" aria-hidden="true">
                      <path
                        v-for="(d, i) in geometryComparison.old.polygons"
                        :key="`op-${i}`"
                        class="geo-fill"
                        :d="d"
                        fill-rule="evenodd"
                        vector-effect="non-scaling-stroke"
                      />
                      <path
                        v-for="(d, i) in geometryComparison.old.lines"
                        :key="`ol-${i}`"
                        class="geo-stroke"
                        :d="d"
                        vector-effect="non-scaling-stroke"
                      />
                      <circle
                        v-for="(p, i) in geometryComparison.old.points"
                        :key="`oc-${i}`"
                        class="geo-point old-point"
                        :cx="p[0]"
                        :cy="p[1]"
                        r="3.6"
                        vector-effect="non-scaling-stroke"
                      />
                    </g>
                    <g class="geo-group geo-new" aria-hidden="true">
                      <path
                        v-for="(d, i) in geometryComparison.new.polygons"
                        :key="`np-${i}`"
                        class="geo-fill"
                        :d="d"
                        fill-rule="evenodd"
                        vector-effect="non-scaling-stroke"
                      />
                      <path
                        v-for="(d, i) in geometryComparison.new.lines"
                        :key="`nl-${i}`"
                        class="geo-stroke"
                        :d="d"
                        vector-effect="non-scaling-stroke"
                      />
                      <circle
                        v-for="(p, i) in geometryComparison.new.points"
                        :key="`nc-${i}`"
                        class="geo-point new-point"
                        :cx="p[0]"
                        :cy="p[1]"
                        r="2.6"
                        vector-effect="non-scaling-stroke"
                      />
                    </g>
                  </svg>
                </div>
                <p v-else class="geo-empty-note">两侧几何都没有可绘制的顶点，仅显示统计信息。</p>
                <div class="geo-foot">
                  <span class="metric-chip">顶点 {{ geometryComparison.delta.vertexText }}</span>
                  <span class="metric-chip">{{ geometryComparison.delta.bboxText }}</span>
                  <span v-if="geometryComparison.sampled" class="geo-sampled-note">顶点较多，图形已抽稀显示</span>
                </div>
              </div>

              <div v-if="geometryWarning" class="alert alert-warn geom-warning" role="note">
                <strong>几何核验提示{{ selected.geometryVerified === false ? '（未完成完整拓扑核验）' : '' }}</strong>
                <span>{{ geometryWarning }}</span>
              </div>
            </section>

            <section class="detail-section basis-section">
              <h3 class="section-title">修订依据</h3>
              <p class="basis-text" :class="{ 'is-empty': !selected.reason }">
                {{ selected.reason || '提交者未填写修订依据。' }}
              </p>
              <dl class="meta-grid">
                <div class="meta-wide">
                  <dt>来源（纯文本展示）</dt>
                  <dd class="source-value">{{ selected.source || '未提供来源' }}</dd>
                </div>
                <div>
                  <dt>提交时间</dt>
                  <dd>{{ formatDateTime(selected.createdAt) || '未记录' }}</dd>
                </div>
                <div>
                  <dt>原始字段</dt>
                  <dd><code>{{ selected.field || '未标注' }}</code></dd>
                </div>
                <div>
                  <dt>建议 ID</dt>
                  <dd><code>{{ selected.idText }}</code></dd>
                </div>
              </dl>
              <p v-if="showPublicFieldsNote" class="field-note">
                登录后可查看完整记录。
              </p>
            </section>

            <section
              v-if="selected.status !== 'pending' || selected.reviewReason || selected.reviewedAt"
              class="detail-section record-section"
            >
              <h3 class="section-title">审阅记录</h3>
              <div class="record-grid">
                <div class="record-row">
                  <span class="record-label">当前状态</span>
                  <span class="record-value">
                    <span class="pill" :class="`is-${selectedTone}`">{{ selectedStatusLabel }}</span>
                  </span>
                </div>
                <div class="record-row">
                  <span class="record-label">审阅时间</span>
                  <span class="record-value">{{ formatDateTime(selected.reviewedAt) || '未记录' }}</span>
                </div>
                <div class="record-row">
                  <span class="record-label">审阅理由</span>
                  <span class="record-value record-note" :class="{ 'is-empty': !selected.reviewReason }">
                    {{ selected.reviewReason || '未填写审阅理由' }}
                  </span>
                </div>
              </div>
            </section>

            <section class="detail-section action-section">
              <h3 class="section-title">审阅操作</h3>

              <div v-if="conflictMessage" class="alert alert-conflict" role="alert">
                <div class="alert-row">
                  <span>{{ conflictMessage }}</span>
                  <div class="alert-actions">
                    <button type="button" class="link-button" :disabled="refreshing" @click="refresh">刷新数据</button>
                    <button type="button" class="link-button subtle" @click="conflictMessage = ''">关闭</button>
                  </div>
                </div>
              </div>
              <div v-if="actionNotice" class="alert alert-ok" role="status">{{ actionNotice }}</div>
              <div v-if="actionError" class="alert alert-error" role="alert">
                <span>{{ actionError }}</span>
                <button
                  v-if="actionErrorKind === 'auth'"
                  type="button"
                  class="link-button inline-link"
                  @click="cloudMode ? checkSession() : focusToken()"
                >
                  {{ cloudMode ? '重新检测会话' : '填写口令' }}
                </button>
              </div>
              <div v-if="selected.status === 'unknown'" class="alert alert-warn" role="alert">
                当前状态“{{ selected.statusRaw || '未知' }}”无法识别，暂不能操作；请刷新最新数据后再试。
              </div>

              <template v-if="selected.status === 'pending' || selected.status === 'accepted' || selected.status === 'rejected'">
                <label class="reason-field" for="review-reason">
                  <span class="reason-label">
                    审阅理由
                    <span class="required-hint">必填 · 1–1000 字</span>
                  </span>
                  <textarea
                    id="review-reason"
                    ref="reasonInput"
                    v-model="reasonDraft"
                    class="reason-textarea"
                    rows="3"
                    maxlength="1000"
                    :placeholder="
                      selected.status === 'pending'
                        ? '说明采纳或驳回的理由，采纳与驳回均必填（1–1000 字）'
                        : '说明撤回的理由（必填，1–1000 字）'
                    "
                    :disabled="submitting"
                  ></textarea>
                  <span class="reason-counter" aria-hidden="true">{{ reasonDraft.length }} / 1000</span>
                </label>

                <div v-if="selected.status === 'pending'" class="action-buttons">
                  <button
                    type="button"
                    class="btn primary accept"
                    :disabled="submitting"
                    :aria-busy="submitting ? 'true' : 'false'"
                    @click="submit('accept')"
                  >
                    <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
                      <path d="m5 12.5 4.2 4.2L19 7" />
                    </svg>
                    {{ submitting ? '提交中…' : '采纳建议' }}
                  </button>
                  <button
                    type="button"
                    class="btn danger reject"
                    :disabled="submitting"
                    :aria-busy="submitting ? 'true' : 'false'"
                    @click="submit('reject')"
                  >
                    <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
                      <path d="M6 6l12 12M18 6 6 18" />
                    </svg>
                    {{ submitting ? '提交中…' : '驳回建议' }}
                  </button>
                </div>
                <div v-else class="action-buttons">
                  <button
                    type="button"
                    class="btn revert"
                    :disabled="submitting"
                    :aria-busy="submitting ? 'true' : 'false'"
                    @click="submit('revert')"
                  >
                    <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
                      <path d="M9 7 4 12l5 5" />
                      <path d="M4 12h9a6 6 0 0 1 6 6" />
                    </svg>
                    {{
                      submitting
                        ? '提交中…'
                        : selected.status === 'accepted'
                          ? '撤回采纳 · 恢复待审'
                          : '撤回驳回 · 恢复待审'
                    }}
                  </button>
                  <span class="current-note">
                    当前为「{{ selectedStatusLabel }}」，撤回后将回到待审，可重新审阅。
                  </span>
                </div>
              </template>

              <p class="scope-note">
                操作仅写入{{ scopeLabel }}，可随时撤回，不会改动正式发布数据。
              </p>
            </section>
          </article>

            <div v-else class="detail-placeholder">
            <div class="placeholder-mark" aria-hidden="true">
              <svg viewBox="0 0 48 48" fill="none">
                <rect x="7" y="9" width="34" height="30" rx="4" />
                <path d="M7 19h34M17 19v20" />
              </svg>
            </div>
            <h2>{{ placeholderTitle }}</h2>
            <p>{{ placeholderText }}</p>
            <div v-if="listErrorKind === 'auth' && listState === 'error'" class="placeholder-actions">
              <template v-if="cloudMode">
                <button type="button" class="btn-ghost" @click="checkSession">重新检测会话</button>
              </template>
              <template v-else>
                <button type="button" class="btn-ghost" @click="focusToken">填写审阅口令</button>
                <button type="button" class="btn-ghost" @click="setStatus('accepted')">查看已采纳列表</button>
              </template>
            </div>
          </div>
        </section>
      </div>

      <TopologyReview
        :key="topologyKey"
        :mode="apiMode"
        :token="token"
        :refresh-tick="topologyRefreshTick"
        @auth-needed="topologyNeedsToken = true"
        @auth-restored="topologyNeedsToken = false"
        @focus-token="focusToken"
        @session-expired="handleAuthFailure"
        @auth-invalid="handleAuthFailure"
      />
        </template>

        <ClueReview
          v-else
          :mode="apiMode"
          :token="token"
          @auth-failure="handleAuthFailure"
        />
        </template>
      </template>
    </div>
  </div>
</template>

<style scoped>
.review-page {
  padding: 34px 0 20px;
}

.review-wrap {
  max-width: 1240px;
}

/* ---------- 页头 ---------- */

.review-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 28px 40px;
  padding-bottom: 20px;
  border-bottom: 1px solid var(--line);
}

.head-copy {
  min-width: 0;
}

.review-head h1 {
  font-size: clamp(28px, 3.6vw, 38px);
  letter-spacing: 0.01em;
}

.lede {
  max-width: 650px;
  margin-top: 8px;
  font-size: 14.5px;
  line-height: 1.78;
  color: var(--ink-soft);
}

/* ---------- 口令栏 ---------- */

.auth-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px 24px;
  margin-top: 16px;
  padding: 12px 15px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.58);
  transition: border-color 0.18s ease, background-color 0.18s ease;
}

.auth-bar.needs-token {
  border-color: rgba(8, 127, 120, 0.48);
  background: rgba(8, 127, 120, 0.045);
}

.auth-bar--gate {
  flex-direction: column;
  align-items: stretch;
  gap: 14px;
  max-width: 560px;
  margin: 22px auto 0;
  padding: 24px 26px;
  border-radius: var(--radius-card);
  background: var(--paper-raised);
  box-shadow: var(--shadow-soft);
}

.login-card__head h2 {
  font-size: 21px;
  margin: 0;
}

.login-card__head p {
  margin: 5px 0 0;
  font-size: 13.5px;
  line-height: 1.65;
  color: var(--ink-muted);
}

.auth-bar--gate .auth-controls {
  flex: none;
  align-items: stretch;
}

.auth-bar--gate .auth-input-row {
  max-width: none;
}

.auth-bar--gate .token-input {
  height: 40px;
  border-radius: var(--radius-control);
}

.auth-label {
  display: flex;
  gap: 11px;
  min-width: 0;
  flex: 1 1 420px;
}

.auth-icon {
  flex: 0 0 auto;
  width: 19px;
  height: 19px;
  margin-top: 2px;
  color: var(--teal-deep);
  stroke: currentColor;
  stroke-width: 1.6;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.auth-label strong {
  display: block;
  font-size: 13px;
  color: var(--ink);
}

.auth-label span {
  display: block;
  margin-top: 2px;
  font-size: 12px;
  line-height: 1.65;
  color: var(--ink-muted);
}

.auth-label code,
.action-lead code {
  padding: 1px 5px;
  border-radius: var(--radius-xs);
  background: rgba(20, 47, 64, 0.06);
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--ink-soft);
  overflow-wrap: anywhere;
}

.auth-controls {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 5px;
  flex: 1 1 340px;
  min-width: 0;
}

.auth-state {
  font-size: 11.5px;
  color: var(--ink-muted);
}

.auth-state.is-set {
  color: var(--teal-deep);
}

.auth-input-row {
  display: flex;
  gap: 6px;
  width: 100%;
  max-width: 430px;
}

.token-input {
  flex: 1 1 auto;
  min-width: 0;
  font-family: var(--font-mono);
  font-size: 12.5px;
}

/* ---------- 云端会话与会话门禁 ---------- */

.session-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 24px;
  margin-top: 16px;
  padding: 12px 15px;
  border: 1px solid rgba(8, 127, 120, 0.26);
  border-radius: var(--radius-card);
  background: rgba(8, 127, 120, 0.05);
}

.session-label {
  display: flex;
  gap: 11px;
  min-width: 0;
  flex: 1 1 420px;
}

.session-label strong {
  display: block;
  font-size: 13px;
  color: var(--ink);
}

.session-label span {
  display: block;
  margin-top: 2px;
  font-size: 12px;
  line-height: 1.65;
  color: var(--ink-muted);
}

.session-controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.role-badge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 10px;
  border: 1px solid var(--line);
  border-radius: var(--radius-pill);
  font-size: 11.5px;
  font-weight: 600;
  line-height: 1.55;
  letter-spacing: 0.02em;
  white-space: nowrap;
}

.role-badge::before {
  content: "";
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: currentColor;
}

.role-badge.is-ok {
  border-color: rgba(8, 127, 120, 0.26);
  background: rgba(8, 127, 120, 0.1);
  color: var(--teal-deep);
}

.role-badge.is-limited {
  border-color: #ead9b5;
  background: #fbf3df;
  color: #805d1c;
}

.role-badge.is-muted {
  border-color: var(--line);
  background: #f1efe9;
  color: var(--ink-muted);
}

.session-gate {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  min-height: 320px;
  margin-top: 22px;
  padding: 42px 28px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.6);
  box-shadow: var(--shadow-soft);
  text-align: center;
}

.gate-icon {
  width: 46px;
  height: 46px;
  color: var(--teal-deep);
}

.gate-icon svg {
  width: 100%;
  height: 100%;
  stroke: currentColor;
  stroke-width: 1.5;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.session-gate h2 {
  font-size: clamp(20px, 2.4vw, 25px);
  overflow-wrap: anywhere;
}

.session-gate > p {
  max-width: 560px;
  font-size: 13.5px;
  line-height: 1.78;
  color: var(--ink-soft);
  overflow-wrap: anywhere;
}

.gate-actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 10px;
  margin-top: 6px;
}

.btn.ghost-gate {
  border-color: var(--line-strong);
  background: var(--paper-raised);
  color: var(--ink-soft);
}

.btn.ghost-gate:hover:not(:disabled) {
  border-color: var(--teal);
  color: var(--teal-deep);
}

.gate-hint {
  max-width: 540px;
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.7;
  color: var(--ink-muted);
}

.session-gate > .role-badge {
  margin-top: 2px;
}

/* ---------- 通用控件 ---------- */

.field-control {
  width: 100%;
  height: 38px;
  padding: 0 10px;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-control);
  background: var(--paper-raised);
  color: var(--ink);
  font: inherit;
  font-size: 13.5px;
  line-height: 1.4;
  transition: border-color 0.16s ease, box-shadow 0.16s ease;
}

.field-control::placeholder {
  color: #8a9aa2;
}

.field-control:hover {
  border-color: #b9af9b;
}

.field-control:focus {
  border-color: var(--teal);
  box-shadow: 0 0 0 3px rgba(8, 127, 120, 0.14);
}

select.field-control {
  padding-right: 26px;
  cursor: pointer;
}

.btn-ghost {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 38px;
  padding: 0 14px;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-control);
  background: var(--paper-raised);
  color: var(--ink-soft);
  font: inherit;
  font-size: 13px;
  line-height: 1;
  white-space: nowrap;
  cursor: pointer;
  transition: border-color 0.16s ease, color 0.16s ease, background-color 0.16s ease;
}

.btn-ghost:hover:not(:disabled) {
  border-color: var(--teal);
  color: var(--teal-deep);
  background: #fff;
}

.btn-ghost:disabled {
  opacity: 0.55;
  cursor: default;
}

.btn-ghost.small {
  height: 38px;
  padding: 0 11px;
  font-size: 12.5px;
}

.auth-apply {
  border-color: rgba(8, 127, 120, 0.45);
  color: var(--teal-deep);
}

.refresh-icon {
  width: 15px;
  height: 15px;
  stroke: currentColor;
  stroke-width: 1.8;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.refresh-icon.spinning {
  animation: review-spin 0.9s linear infinite;
}

@keyframes review-spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .refresh-icon.spinning {
    animation: none;
  }
}

.link-button {
  display: inline;
  margin: 0;
  padding: 0;
  border: 0;
  background: none;
  color: var(--teal-deep);
  font: inherit;
  font-size: 12.5px;
  line-height: 1.6;
  text-decoration: underline;
  text-decoration-thickness: 1px;
  text-underline-offset: 3px;
  cursor: pointer;
}

.link-button:hover:not(:disabled) {
  color: var(--teal);
}

.link-button:disabled {
  opacity: 0.5;
  cursor: default;
}

.link-button.subtle {
  color: var(--ink-muted);
}

.link-button.inline-link {
  margin-left: 6px;
}

/* ---------- 模块页签 ---------- */
.module-tabs {
  display: inline-flex;
  gap: 4px;
  max-width: 100%;
  margin-top: 16px;
  padding: 4px;
  border: 1px solid var(--line);
  border-radius: var(--radius-control);
  background: rgba(20, 47, 64, 0.045);
  overflow-x: auto;
}
.module-tab {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: 38px;
  padding: 0 18px;
  border: 0;
  border-radius: var(--radius-control);
  background: transparent;
  color: var(--ink-soft);
  font: inherit;
  font-size: 13.5px;
  line-height: 1;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 0.16s ease, color 0.16s ease, box-shadow 0.16s ease;
}
.module-tab:hover {
  color: var(--ink);
  background: rgba(255, 255, 255, 0.6);
}
.module-tab[aria-selected="true"] {
  background: var(--paper-raised);
  color: var(--ink);
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(20, 47, 64, 0.12);
}

/* ---------- 状态栏 ---------- */

.status-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px 16px;
  margin-top: 18px;
}

.status-tabs {
  display: inline-flex;
  gap: 2px;
  padding: 4px;
  border: 1px solid var(--line);
  border-radius: var(--radius-control);
  background: rgba(20, 47, 64, 0.045);
  max-width: 100%;
  overflow-x: auto;
}

.status-tab {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-height: 36px;
  padding: 7px 14px;
  border: 0;
  border-radius: var(--radius-control);
  background: transparent;
  color: var(--ink-soft);
  font: inherit;
  font-size: 13.5px;
  line-height: 1;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 0.16s ease, color 0.16s ease, box-shadow 0.16s ease;
}

.status-tab:hover {
  color: var(--ink);
  background: rgba(255, 255, 255, 0.6);
}

.status-tab[aria-pressed="true"] {
  background: var(--paper-raised);
  color: var(--ink);
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(20, 47, 64, 0.12);
}

.status-tab .count {
  padding: 1px 6px;
  border-radius: var(--radius-pill);
  background: rgba(20, 47, 64, 0.07);
  color: var(--ink-muted);
  font-size: 11px;
  font-weight: 500;
  font-variant-numeric: tabular-nums;
}

.status-tab[aria-pressed="true"] .count {
  background: rgba(8, 127, 120, 0.12);
  color: var(--teal-deep);
}

.status-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-left: auto;
}

/* ---------- 筛选条 ---------- */

.filter-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 10px 12px;
  margin-top: 12px;
  padding: 13px 15px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.62);
}

.filter-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
  flex: 0 1 148px;
  min-width: 124px;
}

.filter-field > span:first-child {
  font-size: 11px;
  letter-spacing: 0.08em;
  color: var(--ink-muted);
}

.filter-search {
  flex: 1 1 240px;
  min-width: 200px;
}

.search-input-wrap {
  position: relative;
  display: block;
}

.search-input-wrap svg {
  position: absolute;
  left: 10px;
  top: 50%;
  width: 15px;
  height: 15px;
  transform: translateY(-50%);
  stroke: var(--ink-muted);
  stroke-width: 1.8;
  stroke-linecap: round;
  pointer-events: none;
}

.search-input-wrap .field-control {
  padding-left: 33px;
}

.clear-filters {
  flex: 0 0 auto;
  height: 38px;
  padding: 0 6px;
  border: 0;
  background: none;
  color: var(--teal-deep);
  font: inherit;
  font-size: 12.5px;
  text-decoration: underline;
  text-decoration-thickness: 1px;
  text-underline-offset: 3px;
  cursor: pointer;
}

.clear-filters:hover {
  color: var(--teal);
}

.result-line {
  margin-top: 10px;
  padding-inline: 2px;
  font-size: 12.5px;
  color: var(--ink-soft);
  font-variant-numeric: tabular-nums;
}

/* ---------- 提示条 ---------- */

.alert {
  margin-bottom: 12px;
  padding: 10px 12px;
  border: 1px solid;
  border-radius: var(--radius-card);
  font-size: 13px;
  line-height: 1.65;
  overflow-wrap: anywhere;
}

.alert.banner {
  margin-top: 12px;
}

.alert-error {
  border-color: #efcfc7;
  background: #fdf1ee;
  color: #8f2f22;
}

.alert-conflict {
  border-color: #ead9b5;
  background: #fcf6e6;
  color: #76571b;
}

.alert-warn {
  border-color: #ead9b5;
  background: #fcf6e6;
  color: #76571b;
}

.alert-ok {
  border-color: rgba(8, 127, 120, 0.25);
  background: rgba(8, 127, 120, 0.07);
  color: var(--teal-deep);
}

.alert-row {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 6px 14px;
}

.alert-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 12px;
}

/* ---------- 工作区布局 ---------- */

.workspace {
  display: grid;
  grid-template-columns: minmax(290px, 372px) minmax(0, 1fr);
  align-items: start;
  gap: 20px;
  margin-top: 14px;
}

/* ---------- 列表 ---------- */

.list-panel {
  position: sticky;
  top: calc(var(--header-h) + 14px);
  display: flex;
  flex-direction: column;
  max-height: calc(100vh - var(--header-h) - 28px);
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.55);
}

.list-panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 11px 15px;
  border-bottom: 1px solid var(--line);
  font-size: 12px;
  letter-spacing: 0.06em;
  color: var(--ink-soft);
  background: rgba(250, 249, 245, 0.72);
}

.list-panel-count {
  color: var(--ink-muted);
  font-variant-numeric: tabular-nums;
}

.list-scroll {
  flex: 1 1 auto;
  min-height: 120px;
  overflow-y: auto;
  padding: 8px;
  scrollbar-width: thin;
  scrollbar-color: #d8d1c2 transparent;
}

.list-scroll::-webkit-scrollbar {
  width: 8px;
}

.list-scroll::-webkit-scrollbar-thumb {
  border: 2px solid transparent;
  border-radius: var(--radius-pill);
  background: #d8d1c2;
  background-clip: padding-box;
}

.proposal-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.proposal-item {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 5px;
  width: 100%;
  padding: 11px 12px 10px 14px;
  border: 1px solid transparent;
  border-radius: var(--radius-control);
  background: transparent;
  color: var(--ink);
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition: background-color 0.15s ease, border-color 0.15s ease, box-shadow 0.15s ease;
}

.proposal-item:hover {
  border-color: var(--line);
  background: rgba(255, 255, 255, 0.86);
}

.proposal-item.active {
  border-color: rgba(8, 127, 120, 0.42);
  background: var(--paper-raised);
  box-shadow: 0 2px 10px rgba(20, 47, 64, 0.07);
}

.proposal-item.active::before {
  content: "";
  position: absolute;
  left: 0;
  top: 9px;
  bottom: 9px;
  width: 3px;
  border-radius: 0 var(--radius-xs) var(--radius-xs) 0;
  background: var(--teal);
}

.item-top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px 8px;
}

.item-context {
  font-size: 11.5px;
  color: var(--ink-muted);
  font-variant-numeric: tabular-nums;
}

.item-warn {
  margin-left: auto;
  padding: 1px 6px;
  border: 1px solid #ead9b5;
  border-radius: var(--radius-pill);
  background: #fcf6e6;
  color: #76571b;
  font-size: 10.5px;
  line-height: 1.5;
  white-space: nowrap;
}

.item-name {
  font-family: var(--font-serif);
  font-size: 15.5px;
  font-weight: 600;
  line-height: 1.4;
  overflow-wrap: anywhere;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.item-field {
  display: flex;
  align-items: baseline;
  gap: 6px;
  min-width: 0;
  font-size: 12.5px;
  color: var(--ink-soft);
}

.field-name {
  flex: 0 0 auto;
  color: var(--teal-deep);
  font-weight: 600;
  white-space: nowrap;
}

.field-change {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.item-meta {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12px;
  color: var(--ink-muted);
}

.item-foot {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  font-size: 11px;
  color: var(--ink-muted);
  font-variant-numeric: tabular-nums;
}

.pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 8px;
  border: 1px solid transparent;
  border-radius: var(--radius-pill);
  font-size: 11px;
  font-weight: 600;
  line-height: 1.55;
  letter-spacing: 0.03em;
  white-space: nowrap;
}

.pill::before {
  content: "";
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: currentColor;
}

.pill.is-pending {
  border-color: #ead9b5;
  background: #fbf3df;
  color: #805d1c;
}

.pill.is-accepted {
  border-color: rgba(8, 127, 120, 0.26);
  background: rgba(8, 127, 120, 0.09);
  color: var(--teal-deep);
}

.pill.is-rejected {
  border-color: #efcfc7;
  background: #fcefeb;
  color: #98382b;
}

.pill.is-unknown {
  border-color: var(--line);
  background: #f1efe9;
  color: var(--ink-muted);
}

.list-state {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 8px;
  padding: 22px 16px;
  color: var(--ink-soft);
}

.state-title {
  font-family: var(--font-serif);
  font-size: 15px;
  font-weight: 600;
  color: var(--ink);
}

.state-text {
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--ink-muted);
  overflow-wrap: anywhere;
}

.skeleton-card {
  display: flex;
  flex-direction: column;
  gap: 7px;
  width: 100%;
  padding: 12px 12px 13px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.6);
}

.skeleton-line {
  display: block;
  height: 9px;
  border-radius: var(--radius-pill);
  background: linear-gradient(90deg, #ebe6db 25%, #f5f1e8 50%, #ebe6db 75%);
  background-size: 200% 100%;
  animation: review-shimmer 1.5s ease-in-out infinite;
}

.skeleton-line.w40 { width: 40%; }
.skeleton-line.w80 { width: 80%; }
.skeleton-line.w60 { width: 60%; }

@keyframes review-shimmer {
  from { background-position: 200% 0; }
  to { background-position: -200% 0; }
}

@media (prefers-reduced-motion: reduce) {
  .skeleton-line {
    animation: none;
  }
}

/* ---------- 详情卡 ---------- */

.detail-panel {
  min-width: 0;
  scroll-margin-top: calc(var(--header-h) + 12px);
}

.detail-card {
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--paper-raised);
  box-shadow: var(--shadow-soft);
}

.detail-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 18px;
  padding: 22px 24px 18px;
  border-bottom: 1px solid var(--line);
  background: linear-gradient(180deg, rgba(8, 127, 120, 0.04), transparent 72%);
}

.detail-title {
  min-width: 0;
}

.detail-chips {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 7px;
  margin-bottom: 9px;
}

.chip {
  padding: 2px 9px;
  border: 1px solid var(--line);
  border-radius: var(--radius-pill);
  background: rgba(250, 249, 245, 0.85);
  color: var(--ink-soft);
  font-size: 11.5px;
  line-height: 1.55;
  font-variant-numeric: tabular-nums;
  overflow-wrap: anywhere;
}

.detail-head h2 {
  font-size: clamp(21px, 2.5vw, 27px);
  overflow-wrap: anywhere;
}

.detail-sub {
  display: flex;
  flex-wrap: wrap;
  gap: 3px 8px;
  margin-top: 8px;
  font-size: 13px;
  color: var(--ink-muted);
  overflow-wrap: anywhere;
}

.field-badge {
  flex: 0 0 auto;
  min-width: 108px;
  max-width: 190px;
  padding: 8px 12px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--paper);
  text-align: right;
}

.field-badge span {
  display: block;
  font-size: 10.5px;
  letter-spacing: 0.12em;
  color: var(--ink-muted);
}

.field-badge strong {
  display: block;
  margin-top: 2px;
  font-size: 13.5px;
  color: var(--ink);
  overflow-wrap: anywhere;
}

.field-badge code {
  display: block;
  margin-top: 2px;
  font-family: var(--font-mono);
  font-size: 10.5px;
  color: var(--ink-muted);
  overflow-wrap: anywhere;
}

.detail-section {
  padding: 19px 24px 20px;
}

.detail-section + .detail-section {
  border-top: 1px solid var(--line);
}

.section-title {
  margin-bottom: 12px;
  font-family: var(--font-serif);
  font-size: 17px;
  font-weight: 600;
  letter-spacing: 0.02em;
  color: var(--ink);
}

/* ---------- 取值对照 ---------- */

.compare-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 26px minmax(0, 1fr);
  align-items: stretch;
}

.compare-arrow {
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--ink-muted);
}

.compare-arrow svg {
  width: 17px;
  height: 17px;
  stroke: currentColor;
  stroke-width: 1.7;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.value-col {
  display: flex;
  flex-direction: column;
  min-width: 0;
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--paper);
}

.value-col.is-old {
  border-color: #ecd8d1;
  background: linear-gradient(180deg, #fff8f6, #fffdfc);
}

.value-col.is-new {
  border-color: rgba(8, 127, 120, 0.28);
  background: linear-gradient(180deg, #f3fbf9, #fdfffe);
}

.value-col-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--line);
  font-size: 12px;
}

.value-col.is-old .value-col-head {
  border-bottom-color: #f0ddd7;
}

.value-col.is-new .value-col-head {
  border-bottom-color: rgba(8, 127, 120, 0.16);
}

.value-col-head strong {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--ink);
  font-size: 12.5px;
  font-weight: 600;
  letter-spacing: 0.02em;
}

.value-col-head strong::before {
  content: "";
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #b44434;
}

.value-col.is-new .value-col-head strong::before {
  background: var(--teal);
}

.value-col-head code {
  font-family: var(--font-mono);
  font-size: 10.5px;
  color: var(--ink-muted);
}

.value-body {
  min-width: 0;
  padding: 12px 13px 13px;
}

.value-text {
  font-size: 14px;
  line-height: 1.72;
  color: var(--ink);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.value-empty {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  color: var(--ink-muted);
}

.value-pre {
  margin: 0;
  max-height: 220px;
  overflow: auto;
  padding: 9px 10px;
  border: 1px solid var(--line);
  border-radius: var(--radius-control);
  background: rgba(255, 255, 255, 0.72);
  color: var(--ink-soft);
  font-family: var(--font-mono);
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.value-note {
  margin-top: 7px;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--ink-muted);
}

.value-body .link-button {
  margin-top: 7px;
}

.geom-summary {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.geom-summary > p {
  font-size: 12.5px;
  line-height: 1.65;
  color: var(--ink-soft);
  overflow-wrap: anywhere;
}

.geom-kind {
  font-size: 14px !important;
  font-weight: 600;
  color: var(--ink) !important;
}

.geom-type {
  margin-left: 4px;
  font-family: var(--font-mono);
  font-size: 10.5px;
  font-weight: 400;
  color: var(--ink-muted);
}

.geom-bbox {
  font-family: var(--font-mono);
  font-size: 11.5px !important;
  color: var(--ink-muted) !important;
}

.geom-summary .link-button {
  align-self: flex-start;
  margin-top: 4px;
}

.geom-summary .value-pre {
  margin-top: 6px;
  max-height: 170px;
}

.delta-line {
  margin-top: 10px;
  font-size: 12px;
  color: var(--ink-muted);
  font-variant-numeric: tabular-nums;
}

/* ---------- 几何对照图 ---------- */

.alert-warn strong {
  display: block;
  margin-bottom: 1px;
  font-size: 12.5px;
}

.geo-panel {
  margin-top: 14px;
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--paper);
}

.geo-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px 16px;
  padding: 9px 13px;
  border-bottom: 1px solid var(--line);
  background: rgba(255, 255, 255, 0.58);
}

.geo-title {
  font-size: 12.5px;
  font-weight: 600;
  letter-spacing: 0.02em;
  color: var(--ink-soft);
}

.geo-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 5px 14px;
  font-size: 11.5px;
  color: var(--ink-muted);
}

.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.legend-swatch {
  display: inline-block;
  width: 22px;
  height: 0;
  border-top: 2.5px solid var(--teal);
  border-radius: var(--radius-xs);
}

.legend-swatch.is-old {
  border-top: 2.5px dashed #b44434;
}

.geo-svg-wrap {
  padding: 12px 13px 4px;
}

.geo-svg {
  width: 100%;
  height: auto;
  max-height: 380px;
  aspect-ratio: 3 / 2;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background-color: #fffdf8;
  background-image:
    linear-gradient(rgba(20, 47, 64, 0.045) 1px, transparent 1px),
    linear-gradient(90deg, rgba(20, 47, 64, 0.045) 1px, transparent 1px);
  background-size: 40px 40px;
}

.geo-group path,
.geo-group circle {
  vector-effect: non-scaling-stroke;
}

.geo-old .geo-fill {
  fill: rgba(180, 68, 52, 0.09);
  stroke: #b44434;
  stroke-width: 1.6;
  stroke-dasharray: 5 3;
  stroke-linejoin: round;
}

.geo-old .geo-stroke {
  fill: none;
  stroke: #b44434;
  stroke-width: 1.6;
  stroke-dasharray: 5 3;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.geo-old .geo-point {
  fill: rgba(180, 68, 52, 0.14);
  stroke: #b44434;
  stroke-width: 1.6;
  stroke-dasharray: 3 2;
}

.geo-new .geo-fill {
  fill: rgba(8, 127, 120, 0.13);
  stroke: var(--teal);
  stroke-width: 1.8;
  stroke-linejoin: round;
}

.geo-new .geo-stroke {
  fill: none;
  stroke: var(--teal);
  stroke-width: 1.8;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.geo-new .geo-point {
  fill: var(--teal);
  stroke: #fff;
  stroke-width: 1;
}

.geo-empty-note {
  padding: 16px 14px;
  font-size: 12.5px;
  color: var(--ink-muted);
}

.geo-loading-note {
  padding: 10px 13px;
  border-bottom: 1px solid var(--line);
  background: rgba(252, 246, 230, 0.55);
  font-size: 12px;
  line-height: 1.65;
  color: #76571b;
}

.orig-note {
  margin-top: 2px;
  margin-bottom: 2px;
}

.geo-foot {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 8px;
  padding: 4px 13px 12px;
}

.metric-chip {
  padding: 3px 9px;
  border: 1px solid var(--line);
  border-radius: var(--radius-pill);
  background: rgba(20, 47, 64, 0.04);
  color: var(--ink-soft);
  font-size: 11.5px;
  line-height: 1.55;
  font-variant-numeric: tabular-nums;
}

.geo-sampled-note {
  font-size: 11.5px;
  color: #805d1c;
}

.geom-warning {
  margin-top: 14px;
  margin-bottom: 0;
}

/* ---------- 依据与记录 ---------- */

.basis-text {
  font-size: 14.5px;
  line-height: 1.85;
  color: var(--ink);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.basis-text.is-empty,
.record-note.is-empty {
  color: var(--ink-muted);
  font-size: 13px;
}

.meta-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px 16px;
  margin: 16px 0 0;
  padding-top: 14px;
  border-top: 1px dashed var(--line);
}

.meta-grid > div {
  min-width: 0;
}

.meta-grid .meta-wide {
  grid-column: 1 / -1;
}

.meta-grid dt {
  margin-bottom: 3px;
  font-size: 11px;
  letter-spacing: 0.06em;
  color: var(--ink-muted);
}

.meta-grid dd {
  margin: 0;
  font-size: 13px;
  line-height: 1.65;
  color: var(--ink-soft);
  overflow-wrap: anywhere;
}

.source-value {
  font-family: var(--font-mono);
  font-size: 12px !important;
  color: var(--ink-soft);
  white-space: pre-wrap;
}

.field-note {
  margin-top: 12px;
  padding: 8px 10px;
  border: 1px dashed var(--line);
  border-radius: var(--radius-card);
  background: rgba(250, 249, 245, 0.7);
  font-size: 12px;
  line-height: 1.65;
  color: var(--ink-muted);
}

.meta-grid code,
.record-value code {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--ink-soft);
  overflow-wrap: anywhere;
}

.record-grid {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.record-row {
  display: flex;
  align-items: baseline;
  gap: 10px;
  font-size: 13.5px;
}

.record-label {
  flex: 0 0 70px;
  font-size: 12px;
  color: var(--ink-muted);
}

.record-value {
  min-width: 0;
  color: var(--ink-soft);
  overflow-wrap: anywhere;
}

.record-note {
  white-space: pre-wrap;
  line-height: 1.75;
  color: var(--ink);
}

/* ---------- 审阅操作 ---------- */

.action-section {
  background: linear-gradient(180deg, rgba(250, 249, 245, 0.78), rgba(255, 255, 255, 0));
}

.action-lead {
  margin-top: -4px;
  margin-bottom: 12px;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--ink-muted);
}

.reason-field {
  position: relative;
  display: block;
}

.reason-label {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 6px;
  margin-bottom: 6px;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink-soft);
}

.required-hint {
  color: #98382b;
  font-size: 11.5px;
  font-weight: 500;
}

.reason-textarea {
  display: block;
  width: 100%;
  min-height: 90px;
  padding: 10px 12px 24px;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-control);
  background: var(--paper-raised);
  color: var(--ink);
  font: inherit;
  font-size: 13.5px;
  line-height: 1.7;
  resize: vertical;
  transition: border-color 0.16s ease, box-shadow 0.16s ease;
}

.reason-textarea::placeholder {
  color: #8a9aa2;
}

.reason-textarea:hover {
  border-color: #b9af9b;
}

.reason-textarea:focus {
  border-color: var(--teal);
  box-shadow: 0 0 0 3px rgba(8, 127, 120, 0.14);
}

.reason-textarea:disabled {
  opacity: 0.65;
  cursor: default;
}

.reason-counter {
  position: absolute;
  right: 11px;
  bottom: 8px;
  font-size: 11px;
  color: var(--ink-muted);
  font-variant-numeric: tabular-nums;
  pointer-events: none;
}

.action-buttons {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-top: 13px;
}

.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 7px;
  min-height: 42px;
  padding: 9px 18px;
  border: 1px solid transparent;
  border-radius: var(--radius-control);
  font: inherit;
  font-size: 14px;
  font-weight: 600;
  line-height: 1.2;
  letter-spacing: 0.02em;
  cursor: pointer;
  transition: background-color 0.16s ease, border-color 0.16s ease, color 0.16s ease, box-shadow 0.16s ease;
}

.btn svg {
  width: 16px;
  height: 16px;
  stroke: currentColor;
  stroke-width: 2;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.btn:disabled {
  opacity: 0.58;
  cursor: default;
}

.btn.primary {
  border-color: var(--teal);
  background: var(--teal);
  color: #fff;
  box-shadow: 0 2px 8px rgba(8, 127, 120, 0.2);
}

.btn.primary:hover:not(:disabled) {
  border-color: var(--teal-deep);
  background: var(--teal-deep);
}

.btn.danger {
  border-color: #d8a79d;
  background: #fdf3f0;
  color: #8f2f22;
}

.btn.danger:hover:not(:disabled) {
  border-color: #b54738;
  background: #fbe7e2;
  color: #7c261b;
}

.btn.revert {
  border-color: rgba(8, 127, 120, 0.45);
  background: var(--paper-raised);
  color: var(--teal-deep);
}

.btn.revert:hover:not(:disabled) {
  border-color: var(--teal);
  background: rgba(8, 127, 120, 0.07);
}

.current-note {
  font-size: 12.5px;
  line-height: 1.65;
  color: var(--ink-muted);
}

.scope-note {
  margin-top: 13px;
  padding-top: 11px;
  border-top: 1px dashed var(--line);
  font-size: 12px;
  line-height: 1.7;
  color: var(--ink-muted);
}

/* ---------- 空详情 ---------- */

.detail-placeholder {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 340px;
  padding: 40px 28px;
  border: 1px dashed var(--line-strong);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.42);
  text-align: center;
}

.placeholder-mark {
  width: 46px;
  height: 46px;
  margin-bottom: 4px;
  color: var(--line-strong);
}

.placeholder-mark svg {
  width: 100%;
  height: 100%;
  stroke: currentColor;
  stroke-width: 1.5;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.detail-placeholder h2 {
  font-size: 20px;
}

.detail-placeholder p {
  max-width: 440px;
  font-size: 13.5px;
  line-height: 1.75;
  color: var(--ink-muted);
}

.placeholder-actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 8px;
  margin-top: 8px;
}

/* ---------- 响应式 ---------- */

@media (max-width: 1080px) {
  .workspace {
    grid-template-columns: minmax(270px, 330px) minmax(0, 1fr);
    gap: 16px;
  }

  .detail-head {
    padding: 20px 20px 16px;
  }

  .detail-section {
    padding: 17px 20px 18px;
  }
}

@media (max-width: 900px) {
  .review-head {
    flex-direction: column;
    align-items: flex-start;
    gap: 16px;
  }

  .auth-controls {
    align-items: flex-start;
    flex-basis: 100%;
  }

  .auth-input-row {
    max-width: none;
  }

  .workspace {
    grid-template-columns: minmax(0, 1fr);
  }

  .list-panel {
    position: static;
    max-height: none;
  }

  .list-scroll {
    max-height: 360px;
  }
}

@media (max-width: 720px) {
  .review-page {
    padding-top: 20px;
  }

  .review-head {
    gap: 10px;
    padding-bottom: 16px;
  }

  .lede {
    margin-top: 4px;
    font-size: 13.5px;
    line-height: 1.7;
  }

  .session-bar,
  .auth-bar {
    gap: 10px;
    padding: 10px 12px;
  }

  .session-label,
  .auth-label {
    flex-basis: 100%;
    gap: 9px;
  }

  .auth-controls {
    gap: 6px;
  }

  .auth-input-row {
    flex-wrap: wrap;
  }

  .token-input {
    flex: 1 1 100%;
  }

  .auth-input-row .btn-ghost {
    flex: 1 1 0;
    padding-inline: 8px;
  }

  .session-controls {
    width: 100%;
    justify-content: space-between;
  }

  .session-gate {
    min-height: 240px;
    margin-top: 16px;
    padding: 28px 18px;
  }

  .gate-actions {
    width: 100%;
  }

  .gate-actions .btn {
    flex: 1 1 auto;
  }

  .module-tabs {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    width: 100%;
    overflow: visible;
  }

  .module-tab {
    min-height: 44px;
    padding-inline: 8px;
  }

  .status-tabs {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    width: 100%;
    overflow: visible;
  }

  .status-tab {
    justify-content: center;
    min-height: 40px;
    padding-inline: 8px;
  }

  .status-actions {
    margin-left: 0;
    width: 100%;
  }

  .status-actions .btn-ghost {
    width: 100%;
  }

  .filter-bar {
    gap: 8px;
    padding: 10px;
  }

  .filter-field {
    flex: 1 1 calc(50% - 4px);
    min-width: 0;
  }

  .filter-search {
    flex-basis: 100%;
  }

  .detail-head {
    flex-direction: column;
    padding: 16px 14px 14px;
  }

  .field-badge {
    max-width: 100%;
    text-align: left;
  }

  .detail-section {
    padding: 15px 14px 16px;
  }

  .compare-grid {
    grid-template-columns: minmax(0, 1fr);
    gap: 8px;
  }

  .compare-arrow {
    height: 22px;
    transform: rotate(90deg);
  }

  .meta-grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .record-row {
    flex-direction: column;
    gap: 3px;
  }

  .record-label {
    flex: none;
  }

  .geo-svg {
    max-height: 300px;
  }

  .action-buttons .btn {
    flex: 1 1 150px;
  }

  .detail-placeholder {
    min-height: 220px;
    padding: 28px 18px;
  }
}

@media (max-width: 420px) {
  .status-tab {
    padding: 7px 8px;
    font-size: 12.5px;
  }

  .status-tab .count {
    padding-inline: 4px;
  }

  .filter-field {
    flex-basis: calc(50% - 4px);
  }
}
</style>
