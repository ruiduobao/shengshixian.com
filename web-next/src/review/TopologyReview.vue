<script setup>
/*
 * 多面拓扑变更独立审核组件。
 *
 * 接口契约（与审阅后端约定）：
 *   GET  /api/topology/reviews?status=pending|accepted  -> { items: [...] }
 *        审核鉴权：本机模式携带 X-Review-Token 请求头；云端模式依赖 Access 同源会话，不发本机口令。
 *        item = { id, year, level, province, reason, source, status,
 *                 changes: [{ id, before, after, version }] }
 *        before / after 为原始 GeoJSON Feature；新增区划 before 为 null。
 *   POST /api/topology/reviews  { id, decision: 'accept'|'reject'|'revert', reason }
 *
 * 安全约束与既有审阅页一致：所有返回数据仅做纯文本插值与几何解析，
 * 不构造任何数据驱动地址，不执行返回内容；口令只保留在内存 props 中。
 *
 * 新旧共享视野地图复用 src/review/geometry.js 的 compareGeometryShapes：
 * 修订前（虚线红）与修订后（青色）投影到同一外包框视口内对照。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { ReviewApiError } from './api.js'
import {
  compareGeometryShapes,
  formatBBox,
  parseGeometryValue,
  summarizeShape
} from './geometry.js'
import {
  clipText,
  formatInteger,
  levelLabel,
  statusLabel,
  statusTone,
  stringifyBounded
} from './format.js'

const TOPO_URL = '/api/topology/reviews'
const TOPO_STATUSES = new Set(['pending', 'accepted'])
const TOPO_DECISIONS = new Set(['accept', 'reject', 'revert'])
const REVIEW_ROLES = new Set(['reviewer', 'admin'])

const TAB_LABELS = { pending: '待审批次', accepted: '已采纳批次' }

const props = defineProps({
  /** 'local' 使用本机口令（X-Review-Token）；'cloud' 使用 Access 同源会话 */
  mode: { type: String, default: 'local' },
  /** 本机审阅口令，仅存在于父页面内存；云端模式恒为空 */
  token: { type: String, default: '' },
  /** 父页面刷新计数：父级“刷新数据 / 应用并刷新”时递增，触发本组件静默刷新 */
  refreshTick: { type: Number, default: 0 }
})

const emit = defineEmits([
  'auth-needed', // 本机模式需要口令：父页面高亮口令栏
  'auth-restored', // 本机模式口令校验通过：父页面取消高亮
  'focus-token', // 用户请求父页面聚焦口令输入框
  'session-expired', // 云端会话失效，由用户主动重新检测
  'auth-invalid' // 本机已有口令失效
])

/* ---------- 接口访问 ---------- */

function fallbackForStatus(status) {
  if (status === 400 || status === 422) return '请求内容有误，请检查输入后重试。'
  if (status === 401 || status === 403) return '会话未授权或已过期，请重新登录后重试。'
  if (status === 404) return '未找到拓扑审阅接口（/api/topology/reviews），请确认审阅后端已启动或部署配置正确。'
  if (status === 405) return '审阅接口不支持当前请求方式。'
  if (status === 409) return '该批次已被其他审阅操作处理，请刷新最新状态后再试。'
  if (status === 429) return '操作过于频繁，请稍候再试。'
  if (status >= 500) return '审阅服务暂时不可用，请稍后重试。'
  return `审阅服务返回错误（HTTP ${status}）。`
}

function kindForStatus(status) {
  if (status === 401 || status === 403) return 'auth'
  if (status === 409) return 'conflict'
  if (status === 400 || status === 422) return 'validation'
  return 'http'
}

function sanitizeServerMessage(text) {
  if (typeof text !== 'string') return ''
  return text
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 300)
}

async function errorFromResponse(response) {
  let raw = ''
  try {
    raw = await response.text()
  } catch {
    raw = ''
  }
  let message = ''
  if (raw && raw.length <= 100_000) {
    try {
      const data = JSON.parse(raw)
      if (data && typeof data === 'object' && typeof data.error === 'string') {
        message = sanitizeServerMessage(data.error)
      }
    } catch {
      /* 非 JSON 错误体，不直接展示 */
    }
  }
  const status = Number(response.status) || 0
  if (!message) message = fallbackForStatus(status)
  const kind = status === 403 && /不能审(?:核|阅)自己的提案/.test(message)
    ? 'self-review'
    : kindForStatus(status)
  return new ReviewApiError(message, { status, kind })
}

function tokenHeaders(token) {
  const clean = typeof token === 'string' ? token.trim() : ''
  if (!clean) return {}
  // HTTP 头只能安全携带可打印 ASCII 字符，避免 fetch 抛底层 TypeError
  if (/[^\x20-\x7E]/.test(clean)) {
    throw new ReviewApiError('审阅口令包含无法发送的字符，请检查后重试。', { kind: 'validation' })
  }
  return { 'X-Review-Token': clean }
}

async function requestJson(url, options = {}) {
  let response
  try {
    response = await fetch(url, options)
  } catch (error) {
    if (error && error.name === 'AbortError') throw error
    throw new ReviewApiError('无法连接审阅服务，请确认后端已启动后重试。', { kind: 'network' })
  }
  if (!response.ok) throw await errorFromResponse(response)

  let text = ''
  try {
    text = await response.text()
  } catch {
    throw new ReviewApiError('读取审阅服务响应失败，请稍后重试。', {
      status: response.status,
      kind: 'invalid'
    })
  }
  if (!text) {
    throw new ReviewApiError('审阅服务返回了空响应。', { status: response.status, kind: 'invalid' })
  }
  let data
  try {
    data = JSON.parse(text)
  } catch {
    throw new ReviewApiError('审阅服务返回了无法解析的内容。', {
      status: response.status,
      kind: 'invalid'
    })
  }
  if (data && typeof data === 'object' && !Array.isArray(data) && typeof data.error === 'string' && data.error.trim()) {
    throw new ReviewApiError(sanitizeServerMessage(data.error), { status: response.status, kind: 'api' })
  }
  return data
}

function normalizeChange(raw, index) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const id = raw.id
  if (id === null || id === undefined || id === '') return null
  const asFeature = value =>
    value && typeof value === 'object' && !Array.isArray(value) ? value : null
  return {
    id,
    idText: String(id),
    before: asFeature(raw.before),
    after: asFeature(raw.after),
    hasBefore: Boolean(asFeature(raw.before)),
    versionText:
      raw.version === null || raw.version === undefined || raw.version === ''
        ? ''
        : clipText(String(raw.version), 40).text,
    order: index
  }
}

function normalizeItem(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const id = raw.id
  if (id === null || id === undefined || id === '') return null
  const statusRaw = typeof raw.status === 'string' ? raw.status.trim() : ''
  const status = TOPO_STATUSES.has(statusRaw.toLowerCase()) ? statusRaw.toLowerCase() : 'unknown'
  const changes = Array.isArray(raw.changes)
    ? raw.changes.map(normalizeChange).filter(Boolean)
    : []
  return {
    id,
    idText: String(id),
    year: typeof raw.year === 'number' ? raw.year : clipText(raw.year, 24).text,
    level: clipText(raw.level, 120).text,
    province: clipText(raw.province, 300).text,
    reason: clipText(raw.reason, 20_000).text,
    source: clipText(raw.source, 4000).text,
    status,
    statusRaw,
    changes
  }
}

function extractItems(data) {
  if (Array.isArray(data)) return data
  if (data && typeof data === 'object' && Array.isArray(data.items)) return data.items
  throw new ReviewApiError('拓扑审阅服务返回的数据格式不正确（缺少 items 列表）。', { kind: 'invalid' })
}

async function listTopologyReviews({ status, token, mode, signal }) {
  const normalized = TOPO_STATUSES.has(status) ? status : 'pending'
  const cloud = mode === 'cloud'
  const baseHeaders = { Accept: 'application/json' }
  let headers = baseHeaders
  if (!cloud) headers = { ...baseHeaders, ...tokenHeaders(token) }

  const data = await requestJson(`${TOPO_URL}?status=${encodeURIComponent(normalized)}`, {
    method: 'GET',
    headers,
    credentials: 'same-origin',
    cache: 'no-store',
    signal
  })
  return extractItems(data)
    .map(normalizeItem)
    .filter(Boolean)
}

function extractUpdatedItem(data) {
  if (!data || typeof data !== 'object') return null
  for (const candidate of [data.item, data.review, data.proposal, data.data]) {
    const normalized = normalizeItem(candidate)
    if (normalized) return normalized
  }
  return null
}

async function submitTopologyDecision({ id, decision, reason, token, mode, signal }) {
  if (id === null || id === undefined || id === '') {
    throw new ReviewApiError('该批次缺少有效 ID，无法提交审阅决定。', { kind: 'validation' })
  }
  if (!TOPO_DECISIONS.has(decision)) {
    throw new ReviewApiError('不支持的审阅操作。', { kind: 'validation' })
  }
  const textReason = typeof reason === 'string' ? reason : ''
  if (textReason.length > 20_000) {
    throw new ReviewApiError('审阅理由过长，请精简后再提交。', { kind: 'validation' })
  }
  const headers = { Accept: 'application/json', 'Content-Type': 'application/json' }
  if (mode !== 'cloud') Object.assign(headers, tokenHeaders(token))
  const data = await requestJson(TOPO_URL, {
    method: 'POST',
    headers,
    credentials: 'same-origin',
    cache: 'no-store',
    body: JSON.stringify({ id, decision, reason: textReason }),
    signal
  })
  if (!data || String(data.id) !== String(id) || !['accepted', 'rejected', 'pending', 'reverted'].includes(data.status)) {
    throw new ReviewApiError('审阅结果格式不正确，请刷新列表确认状态。', { kind: 'invalid' })
  }
  return data
}

/* ---------- 状态 ---------- */

const tab = ref('pending')
const items = ref([])
const counts = reactive({ pending: null, accepted: null })

const listState = ref('loading') // loading | ready | error
const listError = ref('')
const listErrorKind = ref('')
const refreshing = ref(false)

const selectedIdText = ref('')
const selected = computed(() => items.value.find(item => item.idText === selectedIdText.value) || null)

const reasonDraft = ref('')
const reasonInput = ref(null)
const submitting = ref(false)
const actionError = ref('')
const actionErrorKind = ref('')
const actionNotice = ref('')
const conflictMessage = ref('')

const expandedKey = ref('')
const rawOpen = reactive({})

let mounted = false
let listSeq = 0
let countsSeq = 0
let actionSeq = 0
let listController = null
let countsController = null
let actionController = null

const isLocal = computed(() => props.mode !== 'cloud')

/* ---------- 小工具 ---------- */

function featureNameOf(feature) {
  if (!feature || typeof feature !== 'object') return ''
  const fp = feature.properties
  if (!fp || typeof fp !== 'object') return ''
  const name = fp.name ?? fp.Name ?? fp.NAME
  if (name === null || name === undefined) return ''
  return clipText(String(name), 40).text
}

function yearLabel(year) {
  if (year === null || year === undefined || year === '') return '年份未填'
  const text = String(year).trim()
  return text ? `${text} 年` : '年份未填'
}

function clearActionFeedback() {
  actionError.value = ''
  actionErrorKind.value = ''
  actionNotice.value = ''
  conflictMessage.value = ''
}

function resetRawOpen() {
  for (const key of Object.keys(rawOpen)) delete rawOpen[key]
}

function toggleRaw(key) {
  rawOpen[key] = !rawOpen[key]
}

function rawPreview(value) {
  if (!value || typeof value !== 'object') return null
  return stringifyBounded(value, 1600)
}

/* ---------- 受影响区划视图 ---------- */

const changeViews = computed(() => {
  const item = selected.value
  if (!item) return []
  return item.changes.map((change, index) => {
    const beforeShape = parseGeometryValue(change.before)
    const afterShape = parseGeometryValue(change.after)
    const beforeStats = summarizeShape(beforeShape)
    const afterStats = summarizeShape(afterShape)
    return {
      key: `c${index}-${change.idText}`,
      change,
      index,
      beforeStats,
      afterStats,
      comparison: compareGeometryShapes(beforeShape, afterShape),
      name: featureNameOf(change.after) || featureNameOf(change.before),
      isNew: !change.hasBefore,
      afterMissing: !change.after
    }
  })
})

function briefText(view) {
  if (view.afterMissing && !view.isNew) return '删除 · 修订后无要素'
  if (view.isNew) {
    return view.afterStats
      ? `新增 · ${view.afterStats.kindLabel} ${formatInteger(view.afterStats.vertexCount)} 顶点`
      : '新增'
  }
  const beforeBit = view.beforeStats
    ? `${formatInteger(view.beforeStats.vertexCount)} 顶点`
    : '不可解析'
  const afterBit = view.afterStats
    ? `${formatInteger(view.afterStats.vertexCount)} 顶点`
    : '不可解析'
  return `调整 · 修订前 ${beforeBit} → 修订后 ${afterBit}`
}

function changeAriaLabel(view) {
  const oldCount = view.beforeStats ? view.beforeStats.vertexCount : 0
  const newCount = view.afterStats ? view.afterStats.vertexCount : 0
  return `区划 ${view.index + 1} 新旧共享视野对照图：修订前顶点 ${oldCount}，修订后顶点 ${newCount}；${view.comparison.delta.bboxText}。`
}

function toggleChange(view) {
  expandedKey.value = expandedKey.value === view.key ? '' : view.key
}

function expandChange(view) {
  expandedKey.value = view.key
  nextTick(() => {
    if (typeof document === 'undefined') return
    const el = document.getElementById(`tp-change-${view.index}`)
    if (el && typeof el.scrollIntoView === 'function') {
      el.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
    }
  })
}

const changeSummaryText = computed(() => {
  const views = changeViews.value
  if (!views.length) return ''
  const added = views.filter(view => view.isNew).length
  const removed = views.filter(view => !view.isNew && view.afterMissing).length
  const adjusted = views.length - added - removed
  const bits = [`共 ${formatInteger(views.length)} 处`]
  if (added) bits.push(`新增 ${formatInteger(added)} 处`)
  if (removed) bits.push(`删除 ${formatInteger(removed)} 处`)
  if (adjusted) bits.push(`边界调整 ${formatInteger(adjusted)} 处`)
  return bits.join(' · ')
})

/* ---------- 列表加载 ---------- */

function notifyAuthState(ok) {
  if (!isLocal.value) return
  if (ok) {
    if (props.token.trim()) emit('auth-restored')
  } else {
    emit('auth-needed')
  }
}

function handleAuthFailure() {
  if (isLocal.value && !props.token.trim()) {
    notifyAuthState(false)
    return
  }
  listSeq++
  countsSeq++
  actionSeq++
  listController?.abort()
  countsController?.abort()
  actionController?.abort()
  items.value = []
  selectedIdText.value = ''
  counts.pending = null
  counts.accepted = null
  reasonDraft.value = ''
  clearActionFeedback()
  resetRawOpen()
  expandedKey.value = ''
  submitting.value = false
  refreshing.value = false
  emit(isLocal.value ? 'auth-invalid' : 'session-expired')
}

async function loadList(targetTab, { silent = false } = {}) {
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
    const nextItems = await listTopologyReviews({
      status: targetTab,
      token: props.token,
      mode: props.mode,
      signal: controller.signal
    })
    if (!mounted || seq !== listSeq) return false

    items.value = nextItems
    counts[targetTab] = nextItems.length
    listState.value = 'ready'
    listError.value = ''
    listErrorKind.value = ''
    notifyAuthState(true)

    const current = selectedIdText.value
    const keep = current ? nextItems.find(item => item.idText === current) : null
    selectedIdText.value = keep ? keep.idText : nextItems[0]?.idText || ''
    if (!counts[pendingOrOther(targetTab)]) loadOtherCount(targetTab)
    return true
  } catch (error) {
    if (error?.name === 'AbortError' || seq !== listSeq || !mounted) return false
    const kind = error instanceof ReviewApiError ? error.kind : 'unknown'
    if (kind === 'auth' && (!isLocal.value || props.token.trim())) {
      handleAuthFailure()
      return false
    }
    listError.value =
      error instanceof ReviewApiError && error.message
        ? error.message
        : '加载拓扑变更批次失败，请稍后重试。'
    listErrorKind.value = kind
    if (!silent) {
      listState.value = 'error'
      items.value = []
      selectedIdText.value = ''
    }
    if (kind === 'auth') notifyAuthState(false)
    return false
  }
}

function pendingOrOther(tabValue) {
  return tabValue === 'pending' ? 'accepted' : 'pending'
}

async function loadOtherCount(activeTab) {
  const other = pendingOrOther(activeTab)
  countsController?.abort()
  const controller = new AbortController()
  countsController = controller
  const seq = ++countsSeq
  try {
    const otherItems = await listTopologyReviews({
      status: other,
      token: props.token,
      mode: props.mode,
      signal: controller.signal
    })
    if (!mounted || seq !== countsSeq) return
    counts[other] = otherItems.length
  } catch (error) {
    if (mounted && seq === countsSeq && error instanceof ReviewApiError && error.kind === 'auth' &&
        (!isLocal.value || props.token.trim())) handleAuthFailure()
  }
}

async function loadCounts() {
  await Promise.all([
    loadList(tab.value, { silent: listState.value === 'ready' }),
    loadOtherCount(tab.value)
  ])
}

function setTab(next) {
  if (next === tab.value || !TOPO_STATUSES.has(next)) return
  tab.value = next
  selectedIdText.value = ''
  clearActionFeedback()
  reasonDraft.value = ''
  loadList(next)
}

function refreshQuietly() {
  if (!mounted) return
  loadList(tab.value, { silent: true })
  loadOtherCount(tab.value)
}

async function refresh() {
  if (refreshing.value) return
  refreshing.value = true
  clearActionFeedback()
  try {
    await loadCounts()
  } finally {
    if (mounted) refreshing.value = false
  }
}

watch(
  () => props.refreshTick,
  () => {
    if (mounted) refreshQuietly()
  }
)

watch(
  () => props.token,
  (next, prev) => {
    // 本机口令从无到有（或更换）后静默重试当前列表
    if (!mounted || !isLocal.value) return
    if (next.trim() && next !== prev) refreshQuietly()
  }
)

/* ---------- 选择与详情 ---------- */

watch(
  () => selected.value?.idText || '',
  () => {
    reasonDraft.value = ''
    clearActionFeedback()
    resetRawOpen()
    expandedKey.value = changeViews.value[0]?.key || ''
  }
)

/* ---------- 提交审阅决定 ---------- */

function successText(decision, status) {
  if (status === 'accepted') return '已采纳该拓扑变更批次。'
  if (status === 'rejected') return '已驳回该拓扑变更批次。'
  if (status === 'pending') return '已撤销审阅决定，批次恢复为待审。'
  if (status === 'reverted') return '已撤销审阅决定，批次状态为已撤销；当前列表不显示已撤销批次。'
  return `操作已提交（${decision}），请刷新确认状态。`
}

function validationMessage(decision) {
  if (decision === 'reject') return '驳回前请填写审阅理由（1–1000 字），便于提交者了解驳回原因。'
  if (decision === 'accept') return '采纳前请填写审阅理由（1–1000 字）。'
  return '撤销审阅决定前请填写理由（1–1000 字）。'
}

async function submit(decision) {
  const item = selected.value
  if (!item || submitting.value) return

  if (decision === 'accept' || decision === 'reject') {
    if (item.status !== 'pending') {
      conflictMessage.value = '该批次当前不是待审状态，可能已被处理。请刷新最新状态后再操作。'
      return
    }
  } else if (decision === 'revert') {
    if (item.status !== 'accepted') {
      conflictMessage.value = '只有已采纳的批次可以撤销。请刷新最新状态后再操作。'
      return
    }
  } else {
    return
  }

  const reasonText = reasonDraft.value.trim()
  if (!reasonText) {
    actionError.value = validationMessage(decision)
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

  clearActionFeedback()
  submitting.value = true

  actionController?.abort()
  const controller = new AbortController()
  actionController = controller
  const seq = ++actionSeq
  const targetIdText = item.idText

  try {
    const updated = await submitTopologyDecision({
      id: item.id,
      decision,
      reason: reasonText,
      token: props.token,
      mode: props.mode,
      signal: controller.signal
    })
    if (!mounted || seq !== actionSeq || controller !== actionController) return

    reasonDraft.value = ''
    // 服务端返回实际状态；刷新后再显示结果，避免选中项变化清除提示。
    await Promise.all([loadList(tab.value, { silent: true }), loadOtherCount(tab.value)])
    if (mounted && seq === actionSeq) actionNotice.value = successText(decision, updated.status)
  } catch (error) {
    if (error?.name === 'AbortError') return
    if (!mounted || seq !== actionSeq || controller !== actionController) return
    const kind = error instanceof ReviewApiError ? error.kind : 'unknown'
    const message =
      error instanceof ReviewApiError && error.message
        ? error.message
        : '提交审阅决定失败，请稍后重试。'
    if (kind === 'conflict') {
      conflictMessage.value = `${message} 请刷新最新状态。`
      refreshQuietly()
    } else if (kind === 'self-review') {
      actionError.value = `${message}，请由其他审阅员处理。`
      actionErrorKind.value = kind
    } else if (kind === 'auth') {
      if (!isLocal.value || props.token.trim()) {
        handleAuthFailure()
      } else {
        actionError.value = message
        actionErrorKind.value = 'auth'
        emit('auth-needed')
        emit('focus-token')
      }
    } else {
      actionError.value = message
      actionErrorKind.value = kind
    }
  } finally {
    if (mounted && controller === actionController) submitting.value = false
  }
}

/* ---------- 生命周期 ---------- */

onMounted(() => {
  mounted = true
  loadList(tab.value)
})

onBeforeUnmount(() => {
  mounted = false
  listSeq++
  countsSeq++
  actionSeq++
  listController?.abort()
  countsController?.abort()
  actionController?.abort()
})

const tabLabel = computed(() => TAB_LABELS[tab.value] || '批次')
const emptyListText = computed(() =>
  tab.value === 'pending' ? '当前没有待审的多面拓扑变更批次。' : '当前没有已采纳的拓扑变更批次。'
)
</script>

<template>
  <section class="tp-section" aria-labelledby="tp-heading">
    <header class="tp-head">
      <div class="tp-head-copy">
        <h2 id="tp-heading">多面拓扑变更审核</h2>
        <p class="tp-lede">
          独立于上方字段修订建议：每个批次对应一次多面变更，逐区划列出新旧共享视野图形对照、
          版本与依据理由，核对后可采纳、驳回或撤销。
        </p>
      </div>
      <div class="tp-head-actions">
        <button
          type="button"
          class="tp-ghost"
          :disabled="refreshing"
          aria-label="刷新拓扑变更批次列表"
          @click="refresh"
        >
          <svg class="tp-refresh-icon" :class="{ spinning: refreshing }" viewBox="0 0 24 24" fill="none" aria-hidden="true">
            <path d="M20 11a8 8 0 1 0-2.3 6.3" />
            <path d="M20 5v6h-6" />
          </svg>
          {{ refreshing ? '刷新中…' : '刷新批次' }}
        </button>
      </div>
    </header>

    <div class="tp-tabs" role="group" aria-label="按拓扑变更状态筛选">
      <button
        v-for="key in ['pending', 'accepted']"
        :key="key"
        type="button"
        class="tp-tab"
        :aria-pressed="tab === key ? 'true' : 'false'"
        @click="setTab(key)"
      >
        {{ TAB_LABELS[key] }}
        <span v-if="counts[key] !== null" class="tp-tab-count">{{ counts[key] }}</span>
      </button>
    </div>

    <div v-if="conflictMessage" class="tp-alert tp-alert-conflict" role="alert">
      <div class="tp-alert-row">
        <span>{{ conflictMessage }}</span>
        <button type="button" class="tp-link" :disabled="refreshing" @click="refresh">刷新数据</button>
      </div>
    </div>
    <div v-if="actionNotice" class="tp-alert tp-alert-ok" role="status">{{ actionNotice }}</div>
    <div v-if="actionError" class="tp-alert tp-alert-error" role="alert">
      <div class="tp-alert-row">
        <span>{{ actionError }}</span>
        <button
          v-if="actionErrorKind === 'auth'"
          type="button"
          class="tp-link"
          @click="isLocal ? emit('focus-token') : emit('session-expired')"
        >
          {{ isLocal ? '填写口令' : '重新检测会话' }}
        </button>
      </div>
    </div>

    <div class="tp-body">
      <aside class="tp-list" aria-label="拓扑变更批次列表">
        <div class="tp-list-head">
          <span>{{ tabLabel }}</span>
          <span class="tp-list-count">{{ items.length }} 条</span>
        </div>
        <div class="tp-list-scroll">
          <div v-if="listState === 'loading'" class="tp-state" role="status">
            <p class="tp-state-title">正在加载批次…</p>
            <div v-for="n in 3" :key="n" class="tp-skeleton" aria-hidden="true">
              <span class="tp-skel-line w60"></span>
              <span class="tp-skel-line w80"></span>
            </div>
          </div>

          <div v-else-if="listState === 'error'" class="tp-state">
            <template v-if="listErrorKind === 'auth'">
              <template v-if="isLocal">
                <p class="tp-state-title">此列表需要审阅口令</p>
                <p class="tp-state-text">{{ listError }}</p>
                <button type="button" class="tp-ghost small" @click="emit('focus-token')">填写口令</button>
              </template>
              <template v-else>
                <p class="tp-state-title">云端会话无权访问</p>
                <p class="tp-state-text">{{ listError }}</p>
                <button type="button" class="tp-ghost small" @click="emit('session-expired')">重新检测会话</button>
              </template>
            </template>
            <template v-else>
              <p class="tp-state-title">加载失败</p>
              <p class="tp-state-text">{{ listError }}</p>
              <button type="button" class="tp-ghost small" :disabled="refreshing" @click="refresh">重试</button>
            </template>
          </div>

          <div v-else-if="!items.length" class="tp-state">
            <p class="tp-state-title">暂无批次</p>
            <p class="tp-state-text">{{ emptyListText }}</p>
          </div>

          <ul v-else class="tp-items">
            <li v-for="item in items" :key="item.idText">
              <button
                type="button"
                class="tp-item"
                :class="{ active: selected && selected.idText === item.idText }"
                :aria-pressed="selected && selected.idText === item.idText ? 'true' : 'false'"
                @click="selectedIdText = item.idText"
              >
                <span class="tp-item-top">
                  <span class="tp-pill" :class="`is-${statusTone(item.status)}`">{{ statusLabel(item.status) }}</span>
                  <span class="tp-item-context">{{ yearLabel(item.year) }} · {{ levelLabel(item.level) }}</span>
                </span>
                <strong class="tp-item-name">拓扑变更批次 #{{ item.idText }}</strong>
                <span class="tp-item-meta">
                  {{ item.province || '省份未填' }} · 受影响区划 {{ item.changes.length }} 处
                </span>
                <span v-if="item.reason" class="tp-item-reason">{{ item.reason }}</span>
              </button>
            </li>
          </ul>
        </div>
      </aside>

      <section class="tp-detail" aria-label="拓扑变更详情">
        <article v-if="selected" class="tp-card">
          <header class="tp-card-head">
            <div class="tp-card-title">
              <div class="tp-chips">
                <span class="tp-pill" :class="`is-${statusTone(selected.status)}`">{{ statusLabel(selected.status) }}</span>
                <span class="tp-chip">{{ yearLabel(selected.year) }}</span>
                <span class="tp-chip">{{ levelLabel(selected.level) }}</span>
                <span class="tp-chip">批次 ID {{ selected.idText }}</span>
              </div>
              <h3>拓扑变更批次 #{{ selected.idText }}</h3>
              <p class="tp-card-sub">
                <span>{{ selected.province || '省份未填' }}</span>
                <span aria-hidden="true">·</span>
                <span>{{ changeSummaryText || '未返回受影响区划' }}</span>
              </p>
            </div>
          </header>

          <section class="tp-sec">
            <h4 class="tp-sec-title">受影响区划（{{ changeViews.length }}）</h4>
            <p v-if="!changeViews.length" class="tp-empty-note">
              该批次没有返回任何受影响区划数据，无法核对图形，请谨慎处理。
            </p>
            <div
              v-for="view in changeViews"
              :id="`tp-change-${view.index}`"
              :key="view.key"
              class="tp-change"
              :class="{ 'is-open': expandedKey === view.key }"
            >
              <button
                type="button"
                class="tp-change-head"
                :aria-expanded="expandedKey === view.key ? 'true' : 'false'"
                :aria-controls="`tp-change-body-${view.index}`"
                @click="toggleChange(view)"
              >
                <span class="tp-change-no">{{ view.index + 1 }}</span>
                <strong class="tp-change-name">
                  {{ view.name || `区划 ${view.change.idText}` }}
                </strong>
                <span class="tp-change-tags">
                  <span class="tp-tag" :class="view.isNew ? 'is-add' : 'is-mod'">
                    {{ view.isNew ? '新增' : view.afterMissing ? '删除' : '边界调整' }}
                  </span>
                  <span v-if="view.change.versionText" class="tp-tag is-version">
                    版本 {{ view.change.versionText }}
                  </span>
                </span>
                <span class="tp-change-brief">{{ briefText(view) }}</span>
                <svg class="tp-caret" viewBox="0 0 24 24" fill="none" aria-hidden="true">
                  <path d="m6 9 6 6 6-6" />
                </svg>
              </button>

              <div
                v-if="expandedKey === view.key"
                :id="`tp-change-body-${view.index}`"
                class="tp-change-body"
              >
                <div class="tp-geo">
                  <div class="tp-geo-head">
                    <span class="tp-geo-title">新旧共享视野对照</span>
                    <div class="tp-legend" aria-hidden="true">
                      <span class="tp-legend-item">
                        <span class="tp-swatch is-old"></span>{{ view.isNew ? '修订前（无）' : '修订前' }}
                      </span>
                      <span class="tp-legend-item"><span class="tp-swatch is-new"></span>修订后</span>
                    </div>
                  </div>
                  <p v-if="view.isNew" class="tp-geo-note">
                    新增区划：修订前几何为 null，对照图仅绘制修订后图形。
                  </p>
                  <p v-else-if="!view.beforeStats" class="tp-geo-note">
                    修订前几何未能解析为可绘制图形，对照图仅绘制修订后一侧。
                  </p>
                  <p v-else-if="!view.afterStats" class="tp-geo-note">
                    修订后几何未能解析为可绘制图形，对照图仅绘制修订前一侧。
                  </p>
                  <div v-if="view.comparison.hasDrawable" class="tp-geo-svg-wrap">
                    <svg
                      class="tp-geo-svg"
                      :viewBox="view.comparison.viewBox"
                      preserveAspectRatio="xMidYMid meet"
                      role="img"
                      :aria-label="changeAriaLabel(view)"
                    >
                      <g class="tp-geo-group tp-old" aria-hidden="true">
                        <path
                          v-for="(d, i) in view.comparison.old.polygons"
                          :key="`op-${i}`"
                          class="tp-fill"
                          :d="d"
                          fill-rule="evenodd"
                          vector-effect="non-scaling-stroke"
                        />
                        <path
                          v-for="(d, i) in view.comparison.old.lines"
                          :key="`ol-${i}`"
                          class="tp-stroke"
                          :d="d"
                          vector-effect="non-scaling-stroke"
                        />
                        <circle
                          v-for="(p, i) in view.comparison.old.points"
                          :key="`oc-${i}`"
                          class="tp-point"
                          :cx="p[0]"
                          :cy="p[1]"
                          r="3.6"
                          vector-effect="non-scaling-stroke"
                        />
                      </g>
                      <g class="tp-geo-group tp-new" aria-hidden="true">
                        <path
                          v-for="(d, i) in view.comparison.new.polygons"
                          :key="`np-${i}`"
                          class="tp-fill"
                          :d="d"
                          fill-rule="evenodd"
                          vector-effect="non-scaling-stroke"
                        />
                        <path
                          v-for="(d, i) in view.comparison.new.lines"
                          :key="`nl-${i}`"
                          class="tp-stroke"
                          :d="d"
                          vector-effect="non-scaling-stroke"
                        />
                        <circle
                          v-for="(p, i) in view.comparison.new.points"
                          :key="`nc-${i}`"
                          class="tp-point"
                          :cx="p[0]"
                          :cy="p[1]"
                          r="2.6"
                          vector-effect="non-scaling-stroke"
                        />
                      </g>
                    </svg>
                  </div>
                  <p v-else class="tp-geo-empty">两侧几何都没有可绘制的顶点，仅显示统计信息。</p>
                  <div class="tp-geo-foot">
                    <span class="tp-metric">顶点 {{ view.comparison.delta.vertexText }}</span>
                    <span class="tp-metric">{{ view.comparison.delta.bboxText }}</span>
                    <span v-if="view.comparison.sampled" class="tp-metric tp-metric-warn">顶点较多，图形已抽稀显示</span>
                    <span v-if="view.change.versionText" class="tp-metric">版本 {{ view.change.versionText }}</span>
                  </div>

                  <div class="tp-cols">
                    <div class="tp-col is-before">
                      <div class="tp-col-head"><strong>修订前</strong><code>before</code></div>
                      <div class="tp-col-body">
                        <template v-if="view.isNew">
                          <p class="tp-empty-note">新增区划，无修订前几何（before 为 null）。</p>
                        </template>
                        <template v-else-if="view.beforeStats && !view.beforeStats.empty">
                          <p class="tp-geom-kind">
                            {{ view.beforeStats.kindLabel }}
                            <span class="tp-geom-type">{{ view.beforeStats.typeLabel }}</span>
                          </p>
                          <p>{{ view.beforeStats.partsText }} · 顶点 {{ formatInteger(view.beforeStats.vertexCount) }}</p>
                          <p class="tp-geom-bbox">外包框 {{ formatBBox(view.beforeStats.bbox) }}</p>
                        </template>
                        <template v-else>
                          <p class="tp-empty-note">修订前几何为空或不可解析。</p>
                        </template>
                        <button
                          v-if="view.change.before"
                          type="button"
                          class="tp-link"
                          :aria-expanded="rawOpen[`${view.key}-before`] ? 'true' : 'false'"
                          @click="toggleRaw(`${view.key}-before`)"
                        >
                          {{ rawOpen[`${view.key}-before`] ? '收起原始 GeoJSON' : '查看原始 GeoJSON（截断）' }}
                        </button>
                        <pre v-if="rawOpen[`${view.key}-before`] && view.change.before" class="tp-pre">{{
                          rawPreview(view.change.before)?.text
                        }}{{ rawPreview(view.change.before)?.truncated ? '…' : '' }}</pre>
                      </div>
                    </div>
                    <div class="tp-col is-after">
                      <div class="tp-col-head"><strong>修订后</strong><code>after</code></div>
                      <div class="tp-col-body">
                        <template v-if="view.afterMissing">
                          <p class="tp-empty-note">修订后无要素（after 为 null）。</p>
                        </template>
                        <template v-else-if="view.afterStats && !view.afterStats.empty">
                          <p class="tp-geom-kind">
                            {{ view.afterStats.kindLabel }}
                            <span class="tp-geom-type">{{ view.afterStats.typeLabel }}</span>
                          </p>
                          <p>{{ view.afterStats.partsText }} · 顶点 {{ formatInteger(view.afterStats.vertexCount) }}</p>
                          <p class="tp-geom-bbox">外包框 {{ formatBBox(view.afterStats.bbox) }}</p>
                        </template>
                        <template v-else>
                          <p class="tp-empty-note">修订后几何为空或不可解析。</p>
                        </template>
                        <button
                          v-if="view.change.after"
                          type="button"
                          class="tp-link"
                          :aria-expanded="rawOpen[`${view.key}-after`] ? 'true' : 'false'"
                          @click="toggleRaw(`${view.key}-after`)"
                        >
                          {{ rawOpen[`${view.key}-after`] ? '收起原始 GeoJSON' : '查看原始 GeoJSON（截断）' }}
                        </button>
                        <pre v-if="rawOpen[`${view.key}-after`] && view.change.after" class="tp-pre">{{
                          rawPreview(view.change.after)?.text
                        }}{{ rawPreview(view.change.after)?.truncated ? '…' : '' }}</pre>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </section>

          <section class="tp-sec">
            <h4 class="tp-sec-title">依据理由</h4>
            <p class="tp-basis" :class="{ 'is-empty': !selected.reason }">
              {{ selected.reason || '提交者未填写变更依据。' }}
            </p>
            <dl class="tp-meta">
              <div class="tp-meta-wide">
                <dt>来源（纯文本展示）</dt>
                <dd class="tp-source">{{ selected.source || '未提供来源' }}</dd>
              </div>
              <div>
                <dt>年份</dt>
                <dd>{{ yearLabel(selected.year) }}</dd>
              </div>
              <div>
                <dt>行政级别</dt>
                <dd>{{ levelLabel(selected.level) }}</dd>
              </div>
              <div>
                <dt>批次 ID</dt>
                <dd><code>{{ selected.idText }}</code></dd>
              </div>
            </dl>
          </section>

          <section class="tp-sec tp-action-sec">
            <h4 class="tp-sec-title">审阅操作</h4>
            <p class="tp-action-lead">
              整批采纳或驳回，覆盖批次内全部 {{ changeViews.length }} 处受影响区划。
            </p>

            <div v-if="selected.status === 'unknown'" class="tp-alert tp-alert-warn" role="alert">
              当前状态“{{ selected.statusRaw || '未知' }}”无法识别，暂不能操作；请刷新最新数据后再试。
            </div>

            <template v-if="selected.status === 'pending' || selected.status === 'accepted'">
              <label class="tp-reason-field" for="tp-review-reason">
                <span class="tp-reason-label">
                  审阅理由
                  <span class="tp-required">必填 · 1–1000 字</span>
                </span>
                <textarea
                  id="tp-review-reason"
                  ref="reasonInput"
                  v-model="reasonDraft"
                  class="tp-textarea"
                  rows="3"
                  maxlength="1000"
                  :placeholder="
                    selected.status === 'pending'
                      ? '说明采纳或驳回该拓扑变更批次的理由（1–1000 字）'
                      : '说明撤销采纳的理由（1–1000 字）'
                  "
                  :disabled="submitting"
                ></textarea>
                <span class="tp-counter" aria-hidden="true">{{ reasonDraft.length }} / 1000</span>
              </label>

              <div v-if="selected.status === 'pending'" class="tp-action-buttons">
                <button
                  type="button"
                  class="tp-btn primary"
                  :disabled="submitting"
                  :aria-busy="submitting ? 'true' : 'false'"
                  @click="submit('accept')"
                >
                  <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
                    <path d="m5 12.5 4.2 4.2L19 7" />
                  </svg>
                  {{ submitting ? '提交中…' : '采纳批次' }}
                </button>
                <button
                  type="button"
                  class="tp-btn danger"
                  :disabled="submitting"
                  :aria-busy="submitting ? 'true' : 'false'"
                  @click="submit('reject')"
                >
                  <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
                    <path d="M6 6l12 12M18 6 6 18" />
                  </svg>
                  {{ submitting ? '提交中…' : '驳回批次' }}
                </button>
              </div>
              <div v-else class="tp-action-buttons">
                <button
                  type="button"
                  class="tp-btn revert"
                  :disabled="submitting"
                  :aria-busy="submitting ? 'true' : 'false'"
                  @click="submit('revert')"
                >
                  <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
                    <path d="M9 7 4 12l5 5" />
                    <path d="M4 12h9a6 6 0 0 1 6 6" />
                  </svg>
                  {{ submitting ? '提交中…' : '撤销采纳' }}
                </button>
                <span class="tp-current-note">当前为「已采纳」，撤销后的状态由服务端决定。</span>
              </div>
            </template>

            <p class="tp-scope-note">操作仅写入{{ isLocal ? '本机修订层' : '修订层' }}，可撤销，不会改动正式发布数据。</p>
          </section>
        </article>

        <div v-else class="tp-placeholder">
          <div class="tp-placeholder-mark" aria-hidden="true">
            <svg viewBox="0 0 48 48" fill="none">
              <rect x="7" y="9" width="34" height="30" rx="4" />
              <path d="M7 19h34M17 19v20" />
            </svg>
          </div>
          <h3 v-if="listState === 'loading'">正在加载拓扑变更批次</h3>
          <h3 v-else-if="listState === 'error'">暂时无法加载批次列表</h3>
          <h3 v-else>选择一个拓扑变更批次</h3>
          <p v-if="listState === 'error'">{{ listError || '请稍后重试。' }}</p>
          <p v-else>从左侧选择批次，逐区划核对新旧共享视野图形、依据理由后再操作。</p>
        </div>
      </section>
    </div>
  </section>
</template>

<style scoped>
.tp-section {
  margin-top: 38px;
  padding-top: 26px;
  border-top: 1px solid var(--line);
}

/* ---------- 页头 ---------- */

.tp-head {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px 28px;
}

.tp-head-copy {
  min-width: 0;
}

.tp-head h2 {
  font-size: clamp(21px, 2.6vw, 27px);
  letter-spacing: 0.01em;
}

.tp-lede {
  max-width: 680px;
  margin-top: 7px;
  font-size: 13.5px;
  line-height: 1.75;
  color: var(--ink-soft);
}

.tp-head-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

/* ---------- 通用控件 ---------- */

.tp-ghost {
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

.tp-ghost:hover:not(:disabled) {
  border-color: var(--teal);
  color: var(--teal-deep);
  background: #fff;
}

.tp-ghost:disabled {
  opacity: 0.55;
  cursor: default;
}

.tp-ghost.small {
  height: 36px;
  padding: 0 11px;
  font-size: 12.5px;
}

.tp-refresh-icon {
  width: 15px;
  height: 15px;
  stroke: currentColor;
  stroke-width: 1.8;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.tp-refresh-icon.spinning {
  animation: tp-spin 0.9s linear infinite;
}

@keyframes tp-spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .tp-refresh-icon.spinning {
    animation: none;
  }
}

.tp-link {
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

.tp-link:hover {
  color: var(--teal);
}

/* ---------- 页签 ---------- */

.tp-tabs {
  display: inline-flex;
  gap: 2px;
  margin-top: 16px;
  padding: 4px;
  border: 1px solid var(--line);
  border-radius: var(--radius-control);
  background: rgba(20, 47, 64, 0.045);
  max-width: 100%;
  overflow-x: auto;
}

.tp-tab {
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

.tp-tab:hover {
  color: var(--ink);
  background: rgba(255, 255, 255, 0.6);
}

.tp-tab[aria-pressed="true"] {
  background: var(--paper-raised);
  color: var(--ink);
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(20, 47, 64, 0.12);
}

.tp-tab-count {
  padding: 1px 6px;
  border-radius: var(--radius-pill);
  background: rgba(20, 47, 64, 0.07);
  color: var(--ink-muted);
  font-size: 11px;
  font-weight: 500;
  font-variant-numeric: tabular-nums;
}

.tp-tab[aria-pressed="true"] .tp-tab-count {
  background: rgba(8, 127, 120, 0.12);
  color: var(--teal-deep);
}

/* ---------- 提示条 ---------- */

.tp-alert {
  margin-top: 12px;
  padding: 10px 12px;
  border: 1px solid;
  border-radius: var(--radius-card);
  font-size: 13px;
  line-height: 1.65;
  overflow-wrap: anywhere;
}

.tp-alert-error {
  border-color: #efcfc7;
  background: #fdf1ee;
  color: #8f2f22;
}

.tp-alert-conflict,
.tp-alert-warn {
  border-color: #ead9b5;
  background: #fcf6e6;
  color: #76571b;
}

.tp-alert-ok {
  border-color: rgba(8, 127, 120, 0.25);
  background: rgba(8, 127, 120, 0.07);
  color: var(--teal-deep);
}

.tp-alert-row {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 6px 14px;
}

/* ---------- 双栏布局 ---------- */

.tp-body {
  display: grid;
  grid-template-columns: minmax(280px, 350px) minmax(0, 1fr);
  align-items: start;
  gap: 18px;
  margin-top: 14px;
}

/* ---------- 批次列表 ---------- */

.tp-list {
  position: sticky;
  top: calc(var(--header-h, 64px) + 14px);
  display: flex;
  flex-direction: column;
  max-height: calc(100vh - var(--header-h, 64px) - 28px);
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.55);
}

.tp-list-head {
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

.tp-list-count {
  color: var(--ink-muted);
  font-variant-numeric: tabular-nums;
}

.tp-list-scroll {
  flex: 1 1 auto;
  min-height: 120px;
  overflow-y: auto;
  padding: 8px;
  scrollbar-width: thin;
  scrollbar-color: #d8d1c2 transparent;
}

.tp-items {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.tp-item {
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

.tp-item:hover {
  border-color: var(--line);
  background: rgba(255, 255, 255, 0.86);
}

.tp-item.active {
  border-color: rgba(8, 127, 120, 0.42);
  background: var(--paper-raised);
  box-shadow: 0 2px 10px rgba(20, 47, 64, 0.07);
}

.tp-item.active::before {
  content: "";
  position: absolute;
  left: 0;
  top: 9px;
  bottom: 9px;
  width: 3px;
  border-radius: 0 var(--radius-xs) var(--radius-xs) 0;
  background: var(--teal);
}

.tp-item-top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px 8px;
}

.tp-item-context {
  font-size: 11.5px;
  color: var(--ink-muted);
  font-variant-numeric: tabular-nums;
}

.tp-item-name {
  font-size: 14px;
  font-weight: 600;
  line-height: 1.4;
  overflow-wrap: anywhere;
}

.tp-item-meta {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12px;
  color: var(--ink-muted);
}

.tp-item-reason {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  font-size: 12px;
  line-height: 1.6;
  color: var(--ink-soft);
}

.tp-state {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 8px;
  padding: 22px 16px;
  color: var(--ink-soft);
}

.tp-state-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--ink);
}

.tp-state-text {
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--ink-muted);
  overflow-wrap: anywhere;
}

.tp-skeleton {
  display: flex;
  flex-direction: column;
  gap: 7px;
  width: 100%;
  padding: 12px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.6);
}

.tp-skel-line {
  display: block;
  height: 9px;
  border-radius: var(--radius-pill);
  background: linear-gradient(90deg, #ebe6db 25%, #f5f1e8 50%, #ebe6db 75%);
  background-size: 200% 100%;
  animation: tp-shimmer 1.5s ease-in-out infinite;
}

.tp-skel-line.w60 { width: 60%; }
.tp-skel-line.w80 { width: 80%; }

@keyframes tp-shimmer {
  from { background-position: 200% 0; }
  to { background-position: -200% 0; }
}

@media (prefers-reduced-motion: reduce) {
  .tp-skel-line {
    animation: none;
  }
}

/* ---------- 徽标 ---------- */

.tp-pill {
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

.tp-pill::before {
  content: "";
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: currentColor;
}

.tp-pill.is-pending {
  border-color: #ead9b5;
  background: #fbf3df;
  color: #805d1c;
}

.tp-pill.is-accepted {
  border-color: rgba(8, 127, 120, 0.26);
  background: rgba(8, 127, 120, 0.09);
  color: var(--teal-deep);
}

.tp-pill.is-rejected {
  border-color: #efcfc7;
  background: #fcefeb;
  color: #98382b;
}

.tp-pill.is-unknown {
  border-color: var(--line);
  background: #f1efe9;
  color: var(--ink-muted);
}

/* ---------- 详情卡 ---------- */

.tp-detail {
  min-width: 0;
}

.tp-card {
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--paper-raised);
  box-shadow: var(--shadow-soft);
}

.tp-card-head {
  padding: 20px 24px 17px;
  border-bottom: 1px solid var(--line);
  background: linear-gradient(180deg, rgba(8, 127, 120, 0.04), transparent 72%);
}

.tp-chips {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 7px;
  margin-bottom: 9px;
}

.tp-chip {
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

.tp-card-head h3 {
  font-size: clamp(19px, 2.2vw, 24px);
  overflow-wrap: anywhere;
}

.tp-card-sub {
  display: flex;
  flex-wrap: wrap;
  gap: 3px 8px;
  margin-top: 7px;
  font-size: 13px;
  color: var(--ink-muted);
  overflow-wrap: anywhere;
}

.tp-sec {
  padding: 18px 24px 20px;
}

.tp-sec + .tp-sec {
  border-top: 1px solid var(--line);
}

.tp-sec-title {
  margin-bottom: 12px;
  font-size: 16.5px;
  font-weight: 600;
  letter-spacing: 0.02em;
  color: var(--ink);
}

.tp-empty-note {
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--ink-muted);
}

/* ---------- 受影响区划卡片 ---------- */

.tp-change {
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--paper);
}

.tp-change + .tp-change {
  margin-top: 9px;
}

.tp-change.is-open {
  border-color: rgba(8, 127, 120, 0.32);
  background: var(--paper-raised);
}

.tp-change-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 7px 10px;
  width: 100%;
  padding: 10px 13px;
  border: 0;
  background: transparent;
  color: var(--ink);
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.tp-change-head:hover {
  background: rgba(8, 127, 120, 0.045);
}

.tp-change-no {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
  width: 22px;
  height: 22px;
  border-radius: var(--radius-pill);
  background: rgba(20, 47, 64, 0.07);
  color: var(--ink-soft);
  font-size: 11.5px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.tp-change-name {
  min-width: 0;
  font-size: 14px;
  font-weight: 600;
  overflow-wrap: anywhere;
}

.tp-change-tags {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 5px;
}

.tp-tag {
  padding: 1px 7px;
  border: 1px solid var(--line);
  border-radius: var(--radius-pill);
  background: rgba(250, 249, 245, 0.85);
  color: var(--ink-soft);
  font-size: 10.5px;
  line-height: 1.55;
  white-space: nowrap;
}

.tp-tag.is-add {
  border-color: rgba(8, 127, 120, 0.3);
  background: rgba(8, 127, 120, 0.08);
  color: var(--teal-deep);
}

.tp-tag.is-mod {
  border-color: #ead9b5;
  background: #fbf3df;
  color: #805d1c;
}

.tp-tag.is-version {
  font-family: var(--font-mono);
}

.tp-change-brief {
  min-width: 0;
  margin-left: auto;
  font-size: 11.5px;
  color: var(--ink-muted);
  font-variant-numeric: tabular-nums;
  overflow-wrap: anywhere;
}

.tp-caret {
  flex: 0 0 auto;
  width: 15px;
  height: 15px;
  color: var(--ink-muted);
  stroke: currentColor;
  stroke-width: 1.8;
  stroke-linecap: round;
  stroke-linejoin: round;
  transition: transform 0.15s ease;
}

.tp-change.is-open .tp-caret {
  transform: rotate(180deg);
}

.tp-change-body {
  border-top: 1px solid var(--line);
  padding: 12px 13px 13px;
}

/* ---------- 共享视野对照图 ---------- */

.tp-geo {
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--paper-raised);
}

.tp-geo-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px 16px;
  padding: 9px 13px;
  border-bottom: 1px solid var(--line);
  background: rgba(255, 255, 255, 0.58);
}

.tp-geo-title {
  font-size: 12.5px;
  font-weight: 600;
  letter-spacing: 0.02em;
  color: var(--ink-soft);
}

.tp-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 5px 14px;
  font-size: 11.5px;
  color: var(--ink-muted);
}

.tp-legend-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.tp-swatch {
  display: inline-block;
  width: 22px;
  height: 0;
  border-top: 2.5px solid var(--teal);
  border-radius: var(--radius-xs);
}

.tp-swatch.is-old {
  border-top: 2.5px dashed #b44434;
}

.tp-geo-note {
  padding: 9px 13px;
  border-bottom: 1px solid var(--line);
  background: rgba(252, 246, 230, 0.55);
  font-size: 12px;
  line-height: 1.65;
  color: #76571b;
}

.tp-geo-svg-wrap {
  padding: 12px 13px 4px;
}

.tp-geo-svg {
  width: 100%;
  height: auto;
  max-height: 360px;
  aspect-ratio: 3 / 2;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background-color: #fffdf8;
  background-image:
    linear-gradient(rgba(20, 47, 64, 0.045) 1px, transparent 1px),
    linear-gradient(90deg, rgba(20, 47, 64, 0.045) 1px, transparent 1px);
  background-size: 40px 40px;
}

.tp-geo-group path,
.tp-geo-group circle {
  vector-effect: non-scaling-stroke;
}

.tp-old .tp-fill {
  fill: rgba(180, 68, 52, 0.09);
  stroke: #b44434;
  stroke-width: 1.6;
  stroke-dasharray: 5 3;
  stroke-linejoin: round;
}

.tp-old .tp-stroke {
  fill: none;
  stroke: #b44434;
  stroke-width: 1.6;
  stroke-dasharray: 5 3;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.tp-old .tp-point {
  fill: rgba(180, 68, 52, 0.14);
  stroke: #b44434;
  stroke-width: 1.6;
  stroke-dasharray: 3 2;
}

.tp-new .tp-fill {
  fill: rgba(8, 127, 120, 0.13);
  stroke: var(--teal);
  stroke-width: 1.8;
  stroke-linejoin: round;
}

.tp-new .tp-stroke {
  fill: none;
  stroke: var(--teal);
  stroke-width: 1.8;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.tp-new .tp-point {
  fill: var(--teal);
  stroke: #fff;
  stroke-width: 1;
}

.tp-geo-empty {
  padding: 16px 14px;
  font-size: 12.5px;
  color: var(--ink-muted);
}

.tp-geo-foot {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 8px;
  padding: 8px 13px 11px;
}

.tp-metric {
  padding: 3px 9px;
  border: 1px solid var(--line);
  border-radius: var(--radius-pill);
  background: rgba(20, 47, 64, 0.04);
  color: var(--ink-soft);
  font-size: 11.5px;
  line-height: 1.55;
  font-variant-numeric: tabular-nums;
}

.tp-metric-warn {
  border-color: #ead9b5;
  background: #fcf6e6;
  color: #805d1c;
}

/* ---------- 前后统计双栏 ---------- */

.tp-cols {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
  margin-top: 10px;
}

.tp-col {
  min-width: 0;
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--paper);
}

.tp-col.is-before {
  border-color: #ecd8d1;
  background: linear-gradient(180deg, #fff8f6, #fffdfc);
}

.tp-col.is-after {
  border-color: rgba(8, 127, 120, 0.28);
  background: linear-gradient(180deg, #f3fbf9, #fdfffe);
}

.tp-col-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--line);
  font-size: 12px;
}

.tp-col-head strong {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--ink);
  font-size: 12.5px;
  font-weight: 600;
}

.tp-col-head strong::before {
  content: "";
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #b44434;
}

.tp-col.is-after .tp-col-head strong::before {
  background: var(--teal);
}

.tp-col-head code {
  font-family: var(--font-mono);
  font-size: 10.5px;
  color: var(--ink-muted);
}

.tp-col-body {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 3px;
  padding: 11px 12px 12px;
}

.tp-col-body > p {
  font-size: 12.5px;
  line-height: 1.65;
  color: var(--ink-soft);
  overflow-wrap: anywhere;
}

.tp-col-body .tp-link {
  margin-top: 6px;
}

.tp-geom-kind {
  font-size: 14px !important;
  font-weight: 600;
  color: var(--ink) !important;
}

.tp-geom-type {
  margin-left: 4px;
  font-family: var(--font-mono);
  font-size: 10.5px;
  font-weight: 400;
  color: var(--ink-muted);
}

.tp-geom-bbox {
  font-family: var(--font-mono);
  font-size: 11.5px !important;
  color: var(--ink-muted) !important;
}

.tp-pre {
  margin: 4px 0 0;
  max-height: 170px;
  overflow: auto;
  align-self: stretch;
  padding: 9px 10px;
  border: 1px solid var(--line);
  border-radius: var(--radius-control);
  background: rgba(255, 255, 255, 0.72);
  color: var(--ink-soft);
  font-family: var(--font-mono);
  font-size: 11.5px;
  line-height: 1.6;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

/* ---------- 依据理由 ---------- */

.tp-basis {
  font-size: 14px;
  line-height: 1.8;
  color: var(--ink);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.tp-basis.is-empty {
  color: var(--ink-muted);
  font-size: 13px;
}

.tp-meta {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px 16px;
  margin: 15px 0 0;
  padding-top: 13px;
  border-top: 1px dashed var(--line);
}

.tp-meta > div {
  min-width: 0;
}

.tp-meta .tp-meta-wide {
  grid-column: 1 / -1;
}

.tp-meta dt {
  margin-bottom: 3px;
  font-size: 11px;
  letter-spacing: 0.06em;
  color: var(--ink-muted);
}

.tp-meta dd {
  margin: 0;
  font-size: 13px;
  line-height: 1.65;
  color: var(--ink-soft);
  overflow-wrap: anywhere;
}

.tp-meta code,
.tp-action-lead code {
  padding: 1px 5px;
  border-radius: var(--radius-xs);
  background: rgba(20, 47, 64, 0.06);
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--ink-soft);
  overflow-wrap: anywhere;
}

.tp-source {
  font-family: var(--font-mono);
  font-size: 12px !important;
  white-space: pre-wrap;
}

/* ---------- 审阅操作 ---------- */

.tp-action-sec {
  background: linear-gradient(180deg, rgba(250, 249, 245, 0.78), rgba(255, 255, 255, 0));
}

.tp-action-lead {
  margin-top: -4px;
  margin-bottom: 12px;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--ink-muted);
}

.tp-reason-field {
  position: relative;
  display: block;
}

.tp-reason-label {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 6px;
  margin-bottom: 6px;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink-soft);
}

.tp-required {
  color: #98382b;
  font-size: 11.5px;
  font-weight: 500;
}

.tp-textarea {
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

.tp-textarea::placeholder {
  color: #8a9aa2;
}

.tp-textarea:hover {
  border-color: #b9af9b;
}

.tp-textarea:focus {
  border-color: var(--teal);
  box-shadow: 0 0 0 3px rgba(8, 127, 120, 0.14);
}

.tp-textarea:disabled {
  opacity: 0.65;
  cursor: default;
}

.tp-counter {
  position: absolute;
  right: 11px;
  bottom: 8px;
  font-size: 11px;
  color: var(--ink-muted);
  font-variant-numeric: tabular-nums;
  pointer-events: none;
}

.tp-action-buttons {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-top: 13px;
}

.tp-btn {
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

.tp-btn svg {
  width: 16px;
  height: 16px;
  stroke: currentColor;
  stroke-width: 2;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.tp-btn:disabled {
  opacity: 0.58;
  cursor: default;
}

.tp-btn.primary {
  border-color: var(--teal);
  background: var(--teal);
  color: #fff;
  box-shadow: 0 2px 8px rgba(8, 127, 120, 0.2);
}

.tp-btn.primary:hover:not(:disabled) {
  border-color: var(--teal-deep);
  background: var(--teal-deep);
}

.tp-btn.danger {
  border-color: #d8a79d;
  background: #fdf3f0;
  color: #8f2f22;
}

.tp-btn.danger:hover:not(:disabled) {
  border-color: #b54738;
  background: #fbe7e2;
  color: #7c261b;
}

.tp-btn.revert {
  border-color: rgba(8, 127, 120, 0.45);
  background: var(--paper-raised);
  color: var(--teal-deep);
}

.tp-btn.revert:hover:not(:disabled) {
  border-color: var(--teal);
  background: rgba(8, 127, 120, 0.07);
}

.tp-current-note {
  font-size: 12.5px;
  line-height: 1.65;
  color: var(--ink-muted);
}

.tp-scope-note {
  margin-top: 13px;
  padding-top: 11px;
  border-top: 1px dashed var(--line);
  font-size: 12px;
  line-height: 1.7;
  color: var(--ink-muted);
}

/* ---------- 空详情 ---------- */

.tp-placeholder {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 260px;
  padding: 36px 24px;
  border: 1px dashed var(--line-strong);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.42);
  text-align: center;
}

.tp-placeholder-mark {
  width: 42px;
  height: 42px;
  margin-bottom: 4px;
  color: var(--line-strong);
}

.tp-placeholder-mark svg {
  width: 100%;
  height: 100%;
  stroke: currentColor;
  stroke-width: 1.5;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.tp-placeholder h3 {
  font-size: 18px;
}

.tp-placeholder p {
  max-width: 420px;
  font-size: 13px;
  line-height: 1.7;
  color: var(--ink-muted);
  overflow-wrap: anywhere;
}

/* ---------- 响应式 ---------- */

@media (max-width: 1080px) {
  .tp-body {
    grid-template-columns: minmax(260px, 320px) minmax(0, 1fr);
    gap: 14px;
  }

  .tp-sec {
    padding: 16px 20px 18px;
  }
}

@media (max-width: 900px) {
  .tp-body {
    grid-template-columns: minmax(0, 1fr);
  }

  .tp-list {
    position: static;
    max-height: none;
  }

  .tp-list-scroll {
    max-height: 320px;
  }
}

@media (max-width: 720px) {
  .tp-section {
    margin-top: 28px;
    padding-top: 20px;
  }

  .tp-head-actions {
    width: 100%;
  }

  .tp-head-actions .tp-ghost {
    width: 100%;
  }

  .tp-tabs {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    width: 100%;
    overflow: visible;
  }

  .tp-tab {
    justify-content: center;
  }

  .tp-sec {
    padding: 14px 14px 16px;
  }

  .tp-card-head {
    padding: 16px 14px 14px;
  }

  .tp-meta {
    grid-template-columns: minmax(0, 1fr);
  }

  .tp-cols {
    grid-template-columns: minmax(0, 1fr);
  }

  .tp-change-brief {
    flex-basis: 100%;
    margin-left: 32px;
  }

  .tp-geo-svg {
    max-height: 280px;
  }

  .tp-action-buttons .tp-btn {
    flex: 1 1 150px;
  }
}
</style>
