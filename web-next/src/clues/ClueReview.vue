<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { formatDateTime, levelLabel } from '../review/format.js'

/*
 * 线索处理面板（仅已登录审核员可见）。
 *
 * 契约：
 *   GET  /api/clues?review=1 -> { items: [{ id, description, source, year, level,
 *        province, featureId, name, createdAt, status, file: null|{name,size}, reviewReason }] }
 *   GET  /api/clues/{id}/file -> 私有附件（必须携带审核认证，前端用 fetch 拉取后另存）
 *   POST /api/clues/{id}/review  JSON { action: 'accept'|'reject', reason }
 *   错误统一为 { error: '中文' }。
 *
 * 认证头与 Review 页面保持一致：本机模式使用内存里的 X-Review-Token，
 * 云端模式只依赖 Access 同源会话（credentials: same-origin），不向 URL 写口令，
 * 也不写入任何持久化存储。401/403 时立即清空线索、附件状态与请求，再通知父级清理登录态。
 * 附件只以 application/octet-stream Blob + 下载链接触发保存，不在页面内打开、预览或执行。
 */

const props = defineProps({
  mode: { type: String, default: 'local' },
  token: { type: String, default: '' }
})

const emit = defineEmits(['auth-failure'])

const STATUS_TABS = [
  { value: 'all', label: '全部' },
  { value: 'pending', label: '待处理' },
  { value: 'accepted', label: '已采纳' },
  { value: 'rejected', label: '已驳回' }
]

const MAX_REASON = 1000
const MAX_DESCRIPTION = 20_000

class ClueApiError extends Error {
  constructor(message, options = {}) {
    super(message)
    this.name = 'ClueApiError'
    this.status = Number(options.status || 0)
    this.kind = options.kind || 'api'
  }
}

function sanitizeServerMessage(text) {
  if (typeof text !== 'string') return ''
  return text
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 300)
}

function asText(value, max = 4000) {
  if (value === null || value === undefined) return ''
  let text = ''
  if (typeof value === 'string') text = value
  else if (typeof value === 'number' || typeof value === 'boolean' || typeof value === 'bigint') text = String(value)
  else return ''
  text = text.replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, ' ')
  if (text.length > max) text = `${text.slice(0, max)}…`
  return text.trim()
}

function normalizeFile(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const name = asText(raw.name, 400)
  if (!name) return null
  const sizeNumber = Number(raw.size)
  const size = Number.isFinite(sizeNumber) && sizeNumber >= 0 ? Math.floor(sizeNumber) : null
  return { name, size }
}

function normalizeStatus(raw) {
  const key = typeof raw === 'string' ? raw.trim().toLowerCase() : ''
  return key === 'pending' || key === 'accepted' || key === 'rejected' ? key : 'unknown'
}

function normalizePublicInfo(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const body = asText(raw.body, MAX_DESCRIPTION)
  if (!body) return null
  return {
    sourceKey: asText(raw.sourceKey, 200),
    body,
    author: asText(raw.author, 120),
    time: asText(raw.time, 120),
    source: asText(raw.source, 1000),
    sourceUrl: asText(raw.sourceUrl, 2000),
    parentSourceKey: asText(raw.parentSourceKey, 200)
  }
}

function normalizeClue(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const id = raw.id
  if (id === null || id === undefined || id === '') return null
  if (typeof id !== 'string' && typeof id !== 'number') return null
  const idText = String(id).trim()
  if (!idText) return null
  const statusRaw = typeof raw.status === 'string' ? raw.status.trim() : ''
  return {
    id,
    idText,
    description: asText(raw.description, MAX_DESCRIPTION),
    source: asText(raw.source, 4000),
    year: typeof raw.year === 'number' ? raw.year : asText(raw.year, 32),
    level: asText(raw.level, 120),
    province: asText(raw.province, 300),
    featureId: asText(raw.featureId, 300),
    name: asText(raw.name, 600),
    createdAt: asText(raw.createdAt, 120),
    status: normalizeStatus(statusRaw),
    statusRaw,
    file: normalizeFile(raw.file),
    reviewReason: asText(raw.reviewReason, MAX_DESCRIPTION),
    publicInfo: normalizePublicInfo(raw.public)
  }
}

function fallbackForStatus(status) {
  if (status === 400 || status === 422) return '请求内容有误，请检查输入后重试。'
  if (status === 401) return '登录状态已失效，请重新登录后重试。'
  if (status === 403) return '当前账号没有处理线索的权限。'
  if (status === 404) return '未找到线索接口（/api/clues），请确认审核后端已启动或部署配置正确。'
  if (status === 405) return '线索接口不支持当前请求方式。'
  if (status === 409) return '该线索已被其他审核员处理，请刷新最新状态后再试。'
  if (status === 429) return '操作过于频繁，请稍候再试。'
  if (status >= 500) return '线索服务暂时不可用，请稍后重试。'
  return `线索服务返回错误（HTTP ${status}）。`
}

function kindForStatus(status) {
  if (status === 401 || status === 403) return 'auth'
  if (status === 409) return 'conflict'
  if (status === 400 || status === 422) return 'validation'
  return 'http'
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
  return new ClueApiError(message, { status, kind: kindForStatus(status) })
}

function buildHeaders({ json = false, accept = 'application/json' } = {}) {
  const headers = { Accept: accept }
  if (props.mode !== 'cloud') {
    const clean = typeof props.token === 'string' ? props.token.trim() : ''
    if (!clean) {
      throw new ClueApiError('请先登录审核员账号。', { status: 401, kind: 'auth' })
    }
    if (/[^\x20-\x7E]/.test(clean)) {
      throw new ClueApiError('审核口令包含无法发送的字符，请重新登录。', { kind: 'validation' })
    }
    headers['X-Review-Token'] = clean
  }
  if (json) headers['Content-Type'] = 'application/json'
  return headers
}

function yearLabel(year) {
  if (year === null || year === undefined || year === '') return '年份未填'
  const text = String(year).trim()
  return text ? `${text} 年` : '年份未填'
}

function statusLabel(status) {
  if (status === 'pending') return '待处理'
  if (status === 'accepted') return '已采纳'
  if (status === 'rejected') return '已驳回'
  return '未知状态'
}

function statusTone(status) {
  return status === 'pending' || status === 'accepted' || status === 'rejected' ? status : 'unknown'
}

function formatFileSize(size) {
  if (size === null || size === undefined) return '大小未知'
  const n = Number(size)
  if (!Number.isFinite(n) || n < 0) return '大小未知'
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} MB`
  return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`
}

function previewDescription(text) {
  const single = String(text || '').replace(/\s+/g, ' ').trim()
  if (!single) return '未填写线索描述'
  return single.length > 46 ? `${single.slice(0, 46)}…` : single
}

/* ---------- 状态 ---------- */

const items = ref([])
const selected = ref(null)
const statusFilter = ref('all')

const listState = ref('loading') // loading | ready | error
const listError = ref('')
const listErrorKind = ref('')
const refreshing = ref(false)

const reasonDraft = ref('')
const reasonInput = ref(null)
const submitting = ref(false)
const actionError = ref('')
const actionErrorKind = ref('')
const actionNotice = ref('')
const conflictMessage = ref('')

const downloadingId = ref('')
const downloadError = ref('')
const downloadNotice = ref('')

const detailRef = ref(null)

let mounted = false
let listSeq = 0
let actionSeq = 0
let fileSeq = 0
let listController = null
let actionController = null
let fileController = null
let activeObjectUrl = ''

function revokeObjectUrl(url) {
  if (!url) return
  try {
    if (typeof URL !== 'undefined' && typeof URL.revokeObjectURL === 'function') {
      URL.revokeObjectURL(url)
    }
  } catch {
    /* ignore */
  }
}

function revokeActiveObjectUrl() {
  if (activeObjectUrl) {
    revokeObjectUrl(activeObjectUrl)
    activeObjectUrl = ''
  }
}

function invalidateRequests() {
  listController?.abort()
  actionController?.abort()
  fileController?.abort()
  listSeq++
  actionSeq++
  fileSeq++
  listController = null
  actionController = null
  fileController = null
  submitting.value = false
  refreshing.value = false
  downloadingId.value = ''
  revokeActiveObjectUrl()
}

function clearActionFeedback() {
  actionError.value = ''
  actionErrorKind.value = ''
  actionNotice.value = ''
  conflictMessage.value = ''
}

function clearDownloadFeedback() {
  downloadError.value = ''
  downloadNotice.value = ''
}

function clearSensitiveState() {
  invalidateRequests()
  items.value = []
  selected.value = null
  listError.value = ''
  listErrorKind.value = ''
  reasonDraft.value = ''
  clearActionFeedback()
  clearDownloadFeedback()
}

function handleAuthFailure(message) {
  if (!mounted) return
  clearSensitiveState()
  listState.value = 'error'
  listErrorKind.value = 'auth'
  listError.value = message || '登录状态已失效，请重新登录。'
  emit('auth-failure')
}

/* ---------- 列表加载 ---------- */

async function loadList({ selectMode = 'keep', silent = false, reportError = true } = {}) {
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
    const headers = buildHeaders()
    let response
    try {
      response = await fetch('/api/clues?review=1', {
        method: 'GET',
        headers,
        credentials: 'same-origin',
        cache: 'no-store',
        signal: controller.signal
      })
    } catch (error) {
      if (error && error.name === 'AbortError') throw error
      throw new ClueApiError('无法连接线索服务，请确认审核后端已启动后重试。', { kind: 'network' })
    }
    if (!response.ok) throw await errorFromResponse(response)

    let text = ''
    try {
      text = await response.text()
    } catch {
      throw new ClueApiError('读取线索服务响应失败，请稍后重试。', {
        status: response.status,
        kind: 'invalid'
      })
    }
    if (!text) {
      throw new ClueApiError('线索服务返回了空响应。', { status: response.status, kind: 'invalid' })
    }
    let data
    try {
      data = JSON.parse(text)
    } catch {
      throw new ClueApiError('线索服务返回了无法解析的内容。', {
        status: response.status,
        kind: 'invalid'
      })
    }
    if (data && typeof data === 'object' && !Array.isArray(data) && typeof data.error === 'string' && data.error.trim()) {
      throw new ClueApiError(sanitizeServerMessage(data.error), { status: response.status, kind: 'api' })
    }
    const rawItems = Array.isArray(data)
      ? data
      : data && typeof data === 'object' && Array.isArray(data.items)
        ? data.items
        : null
    if (!rawItems) {
      throw new ClueApiError('线索服务返回的数据格式不正确（缺少 items 列表）。', { kind: 'invalid' })
    }

    const normalized = rawItems.map(normalizeClue).filter(Boolean)
    if (!mounted || seq !== listSeq || controller !== listController) return false

    items.value = normalized
    listState.value = 'ready'
    listError.value = ''
    listErrorKind.value = ''

    const current = selected.value
    const fresh = current ? normalized.find(item => item.idText === current.idText) : null
    if (selectMode === 'first') {
      selected.value = fresh || visible.value[0] || null
    } else if (fresh) {
      selected.value = fresh
    } else if (!current || !normalized.some(item => item.idText === current.idText)) {
      selected.value = visible.value[0] || null
    }
    return true
  } catch (error) {
    if (error?.name === 'AbortError' || seq !== listSeq || controller !== listController || !mounted) {
      return false
    }
    const message = error instanceof ClueApiError && error.message
      ? error.message
      : '加载线索列表失败，请稍后重试。'
    const kind = error instanceof ClueApiError ? error.kind : 'unknown'

    if (kind === 'auth' && error.status) {
      handleAuthFailure(message)
      return false
    }

    if (reportError) {
      listError.value = message
      listErrorKind.value = kind
    }
    if (!silent) {
      listState.value = 'error'
      items.value = []
      selected.value = null
    }
    return false
  }
}

async function refresh() {
  if (refreshing.value) return
  refreshing.value = true
  clearActionFeedback()
  clearDownloadFeedback()
  try {
    await loadList({ selectMode: 'keep', silent: true, reportError: true })
  } finally {
    if (mounted) refreshing.value = false
  }
}

function refreshQuietly() {
  if (!mounted) return
  loadList({ selectMode: 'keep', silent: true, reportError: false })
}

async function syncAfterConflict(targetIdText, message) {
  await loadList({ selectMode: 'keep', silent: true, reportError: false })
  if (!mounted || listErrorKind.value === 'auth') return
  const fresh = items.value.find(item => item.idText === targetIdText)
  if (fresh && selected.value && selected.value.idText === targetIdText) {
    selected.value = fresh
  }
  if (message) {
    conflictMessage.value = fresh
      ? `${message} 最新状态：${statusLabel(fresh.status)}。`
      : `${message} 未能在最新列表定位该线索，请点击“刷新线索”确认。`
  }
}

/* ---------- 派生数据 ---------- */

const counts = computed(() => {
  const result = { all: items.value.length, pending: 0, accepted: 0, rejected: 0 }
  for (const item of items.value) {
    if (item.status === 'pending' || item.status === 'accepted' || item.status === 'rejected') {
      result[item.status]++
    }
  }
  return result
})

const visible = computed(() => {
  const active = statusFilter.value
  if (active === 'all') return items.value
  return items.value.filter(item => item.status === active)
})

function setStatus(next) {
  if (!STATUS_TABS.some(tab => tab.value === next) || next === statusFilter.value) return
  statusFilter.value = next
  clearActionFeedback()
  clearDownloadFeedback()
  if (selected.value && !visible.value.some(item => item.idText === selected.value.idText)) {
    selected.value = visible.value[0] || null
  }
}

function selectClue(clue, { scroll = true } = {}) {
  selected.value = clue || null
  if (!clue || !scroll) return
  nextTick(() => {
    if (typeof window === 'undefined') return
    if (window.matchMedia && window.matchMedia('(max-width: 900px)').matches) {
      detailRef.value?.scrollIntoView({ behavior: 'smooth', block: 'start' })
    }
  })
}

/* ---------- 提交处理决定 ---------- */

function patchClue(updated) {
  const idx = items.value.findIndex(item => item.idText === updated.idText)
  if (idx === -1) {
    items.value = [updated, ...items.value]
  } else {
    const next = items.value.slice()
    next[idx] = updated
    items.value = next
  }
}

function patchLocalStatus(idText, action, reason) {
  const idx = items.value.findIndex(item => item.idText === idText)
  if (idx === -1) return
  const status = action === 'accept' ? 'accepted' : 'rejected'
  const changed = { ...items.value[idx], status, statusRaw: status, reviewReason: reason }
  const next = items.value.slice()
  next[idx] = changed
  items.value = next
}

async function submit(action) {
  const clue = selected.value
  if (!clue || submitting.value) return
  if (action !== 'accept' && action !== 'reject') return
  if (clue.status !== 'pending') {
    conflictMessage.value = '该线索当前不是待处理状态，可能已被处理。请刷新最新状态后再操作。'
    return
  }

  const reason = reasonDraft.value.trim()
  if (action === 'reject' && !reason) {
    actionError.value = '驳回线索前请填写处理理由（1–1000 字）。'
    actionErrorKind.value = 'validation'
    actionNotice.value = ''
    conflictMessage.value = ''
    nextTick(() => reasonInput.value?.focus())
    return
  }
  if (reason.length > MAX_REASON) {
    actionError.value = '处理理由请控制在 1000 字以内。'
    actionErrorKind.value = 'validation'
    return
  }

  clearActionFeedback()
  submitting.value = true

  actionController?.abort()
  const controller = new AbortController()
  actionController = controller
  const seq = ++actionSeq
  const targetIdText = clue.idText

  try {
    const headers = buildHeaders({ json: true })
    let response
    try {
      response = await fetch(`/api/clues/${encodeURIComponent(targetIdText)}/review`, {
        method: 'POST',
        headers,
        credentials: 'same-origin',
        cache: 'no-store',
        body: JSON.stringify({ action, reason }),
        signal: controller.signal
      })
    } catch (error) {
      if (error && error.name === 'AbortError') throw error
      throw new ClueApiError('无法连接线索服务，请确认审核后端已启动后重试。', { kind: 'network' })
    }
    if (!response.ok) throw await errorFromResponse(response)

    let data = null
    try {
      const text = await response.text()
      if (text) data = JSON.parse(text)
    } catch {
      data = null
    }
    if (!mounted || seq !== actionSeq || controller !== actionController) return
    if (data && typeof data === 'object' && !Array.isArray(data) && typeof data.error === 'string' && data.error.trim()) {
      throw new ClueApiError(sanitizeServerMessage(data.error), { status: response.status, kind: 'api' })
    }

    let updated = null
    if (data && typeof data === 'object' && !Array.isArray(data)) {
      const candidate = data.item || data.clue || (data.id !== undefined ? data : null)
      if (candidate && typeof candidate === 'object' && !Array.isArray(candidate)) {
        const normalized = normalizeClue(candidate)
        if (normalized && normalized.status !== 'unknown') {
          const hasDetail = [
            'description',
            'source',
            'year',
            'level',
            'province',
            'featureId',
            'name',
            'createdAt',
            'file',
            'public'
          ].some(key => Object.prototype.hasOwnProperty.call(candidate, key))
          const existing = items.value.find(item => item.idText === normalized.idText)
          if (hasDetail) {
            updated = normalized
          } else if (existing) {
            // 本机审核接口只返回 { id, status, reviewReason }，需与已有详情合并，
            // 避免用不完整记录覆盖描述、来源与私有附件状态。
            updated = {
              ...existing,
              status: normalized.status,
              statusRaw: normalized.statusRaw || normalized.status,
              reviewReason: Object.prototype.hasOwnProperty.call(candidate, 'reviewReason')
                ? normalized.reviewReason
                : existing.reviewReason,
              publicInfo: Object.prototype.hasOwnProperty.call(candidate, 'public')
                ? normalized.publicInfo
                : existing.publicInfo
            }
          }
        }
      }
    }
    if (updated) patchClue(updated)
    else patchLocalStatus(targetIdText, action, reason)

    if (selected.value && selected.value.idText === targetIdText) {
      selected.value = items.value.find(item => item.idText === targetIdText) || selected.value
      reasonDraft.value = ''
      actionNotice.value = action === 'accept' ? '已采纳该线索。' : '已驳回该线索。'
    }
    refreshQuietly()
  } catch (error) {
    if (error?.name === 'AbortError') return
    if (!mounted || seq !== actionSeq || controller !== actionController) return
    const kind = error instanceof ClueApiError ? error.kind : 'unknown'
    const message = error instanceof ClueApiError && error.message
      ? error.message
      : '提交线索处理失败，请稍后重试。'
    const stillSelected = Boolean(selected.value && selected.value.idText === targetIdText)

    if (kind === 'auth' && error.status) {
      handleAuthFailure(message)
    } else if (kind === 'conflict') {
      if (stillSelected) conflictMessage.value = message
      await syncAfterConflict(targetIdText, message)
    } else if (stillSelected) {
      actionError.value = message
      actionErrorKind.value = kind
    }
  } finally {
    if (mounted && controller === actionController) submitting.value = false
  }
}

/* ---------- 私有附件下载 ---------- */

function filenameFromDisposition(header) {
  if (typeof header !== 'string' || !header) return ''
  const star = /filename\*\s*=\s*(?:UTF-8'')?([^;]+)/i.exec(header)
  if (star) {
    const raw = star[1].trim().replace(/^"|"$/g, '')
    try {
      return decodeURIComponent(raw)
    } catch {
      return raw
    }
  }
  const plain = /filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;]+)/i.exec(header)
  return plain ? String(plain[1] || plain[2] || '').trim() : ''
}

function sanitizeFilename(name, fallback) {
  let base = typeof name === 'string' ? name : ''
  base = base
    .replace(/[\u0000-\u001F\u007F]/g, '')
    .replace(/[\\/]/g, '_')
    .replace(/[<>:"|?*]/g, '_')
    .trim()
    .replace(/^\.+/, '')
    .replace(/[. ]+$/g, '')
  if (!base) base = fallback
  if (/^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$/i.test(base)) base = `_${base}`
  if (base.length > 120) {
    const dot = base.lastIndexOf('.')
    const ext = dot > 0 && base.length - dot <= 16 ? base.slice(dot) : ''
    base = `${base.slice(0, 120 - ext.length)}${ext}`
  }
  return base || fallback
}

async function downloadFile(clue) {
  if (!clue || downloadingId.value) return
  clearDownloadFeedback()
  fileController?.abort()
  const controller = new AbortController()
  fileController = controller
  const seq = ++fileSeq
  const targetIdText = clue.idText
  downloadingId.value = targetIdText

  try {
    const headers = buildHeaders({ accept: 'application/octet-stream' })
    let response
    try {
      response = await fetch(`/api/clues/${encodeURIComponent(targetIdText)}/file`, {
        method: 'GET',
        headers,
        credentials: 'same-origin',
        cache: 'no-store',
        signal: controller.signal
      })
    } catch (error) {
      if (error && error.name === 'AbortError') throw error
      throw new ClueApiError('无法连接线索服务，请确认审核后端已启动后重试。', { kind: 'network' })
    }
    if (!response.ok) throw await errorFromResponse(response)

    let blob
    try {
      if (typeof response.blob === 'function') {
        blob = await response.blob()
      } else if (typeof response.arrayBuffer === 'function') {
        blob = new Blob([await response.arrayBuffer()])
      } else {
        throw new Error('blob unavailable')
      }
    } catch {
      throw new ClueApiError('读取私有附件失败，请稍后重试。', {
        status: response.status,
        kind: 'invalid'
      })
    }
    if (!mounted || seq !== fileSeq || controller !== fileController) return

    const headerName = filenameFromDisposition(
      typeof response.headers?.get === 'function' ? response.headers.get('Content-Disposition') : ''
    )
    const filename = sanitizeFilename(
      clue.file?.name || headerName,
      `clue-${targetIdText}-attachment`
    )
    // 统一按二进制附件另存，避免任何内联打开/解析执行
    const safeBlob = new Blob([blob], { type: 'application/octet-stream' })
    if (typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') {
      throw new ClueApiError('当前环境不支持保存附件，请更换浏览器后重试。', { kind: 'invalid' })
    }
    const objectUrl = URL.createObjectURL(safeBlob)
    activeObjectUrl = objectUrl
    try {
      const link = document.createElement('a')
      link.href = objectUrl
      link.download = filename
      link.rel = 'noopener noreferrer'
      link.style.display = 'none'
      document.body.appendChild(link)
      try {
        link.click()
      } finally {
        link.remove()
      }
    } finally {
      // 点击后即释放对象地址；延迟到下一轮事件循环避免部分浏览器来不及触发下载
      setTimeout(() => {
        revokeObjectUrl(objectUrl)
        if (activeObjectUrl === objectUrl) activeObjectUrl = ''
      }, 0)
    }
    downloadNotice.value = `已保存附件：${filename}`
  } catch (error) {
    if (error?.name === 'AbortError') return
    if (!mounted || seq !== fileSeq || controller !== fileController) return
    const kind = error instanceof ClueApiError ? error.kind : 'unknown'
    const message = error instanceof ClueApiError && error.message
      ? error.message
      : '保存附件失败，请稍后重试。'
    if (kind === 'auth' && error.status) {
      handleAuthFailure(message)
    } else {
      downloadError.value = message
    }
  } finally {
    if (mounted && controller === fileController) {
      downloadingId.value = ''
      fileController = null
    }
  }
}

/* ---------- 监听与生命周期 ---------- */

watch(
  () => selected.value?.idText || '',
  () => {
    reasonDraft.value = ''
    clearActionFeedback()
    clearDownloadFeedback()
  }
)

watch(
  () => [props.mode, props.token],
  () => {
    if (!mounted) return
    clearSensitiveState()
    statusFilter.value = 'all'
    if (props.mode !== 'cloud' && !props.token.trim()) {
      listState.value = 'ready'
      return
    }
    listState.value = 'loading'
    loadList({ selectMode: 'first' })
  }
)

onMounted(() => {
  mounted = true
  if (props.mode !== 'cloud' && !props.token.trim()) {
    listState.value = 'ready'
    return
  }
  loadList({ selectMode: 'first' })
})

onBeforeUnmount(() => {
  mounted = false
  invalidateRequests()
  items.value = []
  selected.value = null
  reasonDraft.value = ''
  clearActionFeedback()
  clearDownloadFeedback()
})
</script>

<template>
  <section class="clue-panel" aria-label="线索处理">
    <div class="clue-toolbar">
      <div class="clue-toolbar-copy">
        <h2>线索处理</h2>
        <p>核对线索内容与私有附件，选择采纳或驳回；不会直接改动地图数据。</p>
      </div>
      <div class="clue-toolbar-actions">
        <button
          type="button"
          class="btn-ghost"
          :disabled="refreshing"
          aria-label="刷新线索列表"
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
          {{ refreshing ? '刷新中…' : '刷新线索' }}
        </button>
      </div>
    </div>

    <div class="clue-status-bar">
      <div class="clue-tabs" role="group" aria-label="按线索状态筛选">
        <button
          v-for="tab in STATUS_TABS"
          :key="tab.value"
          type="button"
          class="clue-tab"
          :aria-pressed="statusFilter === tab.value ? 'true' : 'false'"
          @click="setStatus(tab.value)"
        >
          {{ tab.label }}
          <span class="count">{{ counts[tab.value] }}</span>
        </button>
      </div>
    </div>

    <div v-if="listError && listState === 'ready'" class="alert alert-error banner" role="alert">
      <div class="alert-row">
        <span>{{ listError }}</span>
        <div class="alert-actions">
          <button type="button" class="link-button" :disabled="refreshing" @click="refresh">重试</button>
          <button type="button" class="link-button subtle" @click="listError = ''; listErrorKind = ''">关闭</button>
        </div>
      </div>
    </div>

    <div class="clue-workspace">
      <aside class="clue-list-panel" aria-label="线索列表">
        <div class="clue-list-head">
          <span>{{ STATUS_TABS.find(tab => tab.value === statusFilter)?.label || '线索' }}</span>
          <span class="clue-list-count">{{ visible.length }} 条</span>
        </div>
        <div class="clue-list-scroll">
          <div v-if="listState === 'loading'" class="list-state" role="status">
            <p class="state-title">正在加载线索…</p>
            <div v-for="n in 4" :key="n" class="skeleton-card" aria-hidden="true">
              <span class="skeleton-line w40"></span>
              <span class="skeleton-line w80"></span>
              <span class="skeleton-line w60"></span>
            </div>
          </div>

          <div v-else-if="listState === 'error' && !items.length" class="list-state">
            <template v-if="listErrorKind === 'auth'">
              <p class="state-title">需要重新登录</p>
              <p class="state-text">{{ listError || '登录状态已失效，请重新登录。' }}</p>
            </template>
            <template v-else>
              <p class="state-title">加载失败</p>
              <p class="state-text">{{ listError || '无法加载线索列表。' }}</p>
              <button type="button" class="btn-ghost small" :disabled="refreshing" @click="refresh">
                重试
              </button>
            </template>
          </div>

          <div v-else-if="!visible.length" class="list-state">
            <p class="state-title">
              {{ statusFilter === 'pending' ? '暂无待处理线索' : '暂无线索' }}
            </p>
            <p class="state-text">
              {{ items.length && statusFilter !== 'all' ? '当前状态下没有线索，可切换其他状态查看。' : '新的线索提交后会显示在这里。' }}
            </p>
          </div>

          <ul v-else class="clue-list">
            <li v-for="item in visible" :key="item.idText">
              <button
                type="button"
                class="clue-item"
                :class="{ active: selected && selected.idText === item.idText }"
                :aria-pressed="selected && selected.idText === item.idText ? 'true' : 'false'"
                @click="selectClue(item)"
              >
                <span class="item-top">
                  <span class="pill" :class="`is-${statusTone(item.status)}`">{{ statusLabel(item.status) }}</span>
                  <span class="item-context">{{ yearLabel(item.year) }}</span>
                  <span v-if="item.file" class="file-chip">附件</span>
                </span>
                <strong class="item-title">{{ item.name || '未命名线索' }}</strong>
                <span class="item-desc">{{ previewDescription(item.description) }}</span>
                <span class="item-meta">
                  {{ item.province || '省份未填' }} · {{ levelLabel(item.level) }}<template v-if="item.featureId"> · {{ item.featureId }}</template>
                </span>
                <span class="item-foot">
                  <span>{{ formatDateTime(item.createdAt) || '时间未记录' }}</span>
                  <span>#{{ item.idText }}</span>
                </span>
              </button>
            </li>
          </ul>
        </div>
      </aside>

      <section ref="detailRef" class="clue-detail" aria-label="线索详情">
        <article v-if="selected" class="clue-card">
          <header class="clue-head">
            <div class="clue-title">
              <div class="detail-chips">
                <span class="pill" :class="`is-${statusTone(selected.status)}`">{{ statusLabel(selected.status) }}</span>
                <span class="chip">{{ yearLabel(selected.year) }}</span>
                <span class="chip">{{ levelLabel(selected.level) }}</span>
                <span class="chip">ID {{ selected.idText }}</span>
              </div>
              <h2>{{ selected.name || '未命名线索' }}</h2>
              <p class="clue-sub">
                <span>{{ selected.province || '省份未填' }}</span>
                <span aria-hidden="true">·</span>
                <span>要素 ID：{{ selected.featureId || '未填' }}</span>
              </p>
            </div>
          </header>

          <section class="detail-section">
            <h3 class="section-title">线索内容</h3>
            <p class="clue-description" :class="{ 'is-empty': !selected.description }">
              {{ selected.description || '提交者未填写线索描述。' }}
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
                <dt>行政级别</dt>
                <dd>{{ levelLabel(selected.level) }}</dd>
              </div>
              <div>
                <dt>省份</dt>
                <dd>{{ selected.province || '未填写' }}</dd>
              </div>
              <div>
                <dt>要素 ID</dt>
                <dd>{{ selected.featureId || '未填写' }}</dd>
              </div>
              <div>
                <dt>线索 ID</dt>
                <dd><code>{{ selected.idText }}</code></dd>
              </div>
            </dl>
          </section>

          <section v-if="selected.publicInfo" class="detail-section">
            <h3 class="section-title">公开内容（审核通过后公开展示）</h3>
            <p class="clue-description">{{ selected.publicInfo.body }}</p>
            <dl class="meta-grid">
              <div>
                <dt>公开署名</dt>
                <dd>{{ selected.publicInfo.author || '匿名' }}</dd>
              </div>
              <div>
                <dt>公开时间</dt>
                <dd>{{ selected.publicInfo.time || '未填写' }}</dd>
              </div>
              <div>
                <dt>来源信息</dt>
                <dd>{{ selected.publicInfo.source || '未填写' }}</dd>
              </div>
              <div v-if="selected.publicInfo.sourceUrl">
                <dt>来源 URL（纯文本）</dt>
                <dd class="source-value">{{ selected.publicInfo.sourceUrl }}</dd>
              </div>
              <div v-if="selected.publicInfo.parentSourceKey">
                <dt>父回复来源键</dt>
                <dd><code>{{ selected.publicInfo.parentSourceKey }}</code></dd>
              </div>
              <div v-if="selected.publicInfo.sourceKey">
                <dt>独立来源键</dt>
                <dd><code>{{ selected.publicInfo.sourceKey }}</code></dd>
              </div>
            </dl>
          </section>

          <section class="detail-section">
            <h3 class="section-title">私有附件</h3>
            <template v-if="selected.file">
              <div class="file-box">
                <div class="file-info">
                  <strong class="file-name">{{ selected.file.name }}</strong>
                  <span class="file-size">{{ formatFileSize(selected.file.size) }}</span>
                </div>
                <div class="file-actions">
                  <button
                    type="button"
                    class="btn-ghost"
                    :disabled="Boolean(downloadingId)"
                    :aria-busy="downloadingId === selected.idText ? 'true' : 'false'"
                    @click="downloadFile(selected)"
                  >
                    {{ downloadingId === selected.idText ? '正在保存…' : '保存附件' }}
                  </button>
                </div>
              </div>
              <p class="file-note">
                附件通过审核认证下载并直接保存为本地文件，不在页面内打开、预览或执行。
              </p>
              <div v-if="downloadError" class="alert alert-error" role="alert">{{ downloadError }}</div>
              <div v-if="downloadNotice" class="alert alert-ok" role="status">{{ downloadNotice }}</div>
            </template>
            <p v-else class="muted-text">该线索没有附件。</p>
          </section>

          <section
            v-if="selected.status !== 'pending' || selected.reviewReason"
            class="detail-section record-section"
          >
            <h3 class="section-title">处理记录</h3>
            <div class="record-grid">
              <div class="record-row">
                <span class="record-label">当前状态</span>
                <span class="record-value">
                  <span class="pill" :class="`is-${statusTone(selected.status)}`">{{ statusLabel(selected.status) }}</span>
                </span>
              </div>
              <div class="record-row">
                <span class="record-label">处理理由</span>
                <span class="record-value record-note" :class="{ 'is-empty': !selected.reviewReason }">
                  {{ selected.reviewReason || '未填写处理理由' }}
                </span>
              </div>
            </div>
          </section>

          <section class="detail-section action-section">
            <h3 class="section-title">线索处理</h3>

            <div v-if="conflictMessage" class="alert alert-conflict" role="alert">
              <div class="alert-row">
                <span>{{ conflictMessage }}</span>
                <div class="alert-actions">
                  <button type="button" class="link-button" :disabled="refreshing" @click="refresh">刷新线索</button>
                  <button type="button" class="link-button subtle" @click="conflictMessage = ''">关闭</button>
                </div>
              </div>
            </div>
            <div v-if="actionNotice" class="alert alert-ok" role="status">{{ actionNotice }}</div>
            <div v-if="actionError" class="alert alert-error" role="alert">
              <span>{{ actionError }}</span>
            </div>
            <div v-if="selected.status === 'unknown'" class="alert alert-warn" role="alert">
              当前状态“{{ selected.statusRaw || '未知' }}”无法识别，暂不能操作；请刷新最新数据后再试。
            </div>

            <template v-if="selected.status === 'pending'">
              <label class="reason-field" for="clue-review-reason">
                <span class="reason-label">
                  处理理由
                  <span class="required-hint">驳回必填 · 1–1000 字</span>
                </span>
                <textarea
                  id="clue-review-reason"
                  ref="reasonInput"
                  v-model="reasonDraft"
                  class="reason-textarea"
                  rows="3"
                  :maxlength="MAX_REASON"
                  placeholder="说明采纳或驳回的依据（驳回必填，1–1000 字）"
                  :disabled="submitting"
                ></textarea>
                <span class="reason-counter" aria-hidden="true">{{ reasonDraft.length }} / 1000</span>
              </label>

              <div class="action-buttons">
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
                  {{ submitting ? '提交中…' : '采纳线索' }}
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
                  {{ submitting ? '提交中…' : '驳回线索' }}
                </button>
              </div>
            </template>
            <p v-else class="current-note">
              该线索当前为「{{ statusLabel(selected.status) }}」，无需再次处理。
            </p>

            <p class="scope-note">
              处理仅更新线索状态，不会直接改动地图或正式发布数据。
            </p>
          </section>
        </article>

        <div v-else class="detail-placeholder">
          <div class="placeholder-mark" aria-hidden="true">
            <svg viewBox="0 0 48 48" fill="none">
              <path d="M10 8h20l8 8v24H10z" />
              <path d="M30 8v8h8M16 24h16M16 30h12" />
            </svg>
          </div>
          <h2>
            {{ listState === 'loading' ? '正在加载线索' : listState === 'error' ? '暂时无法加载线索' : '选择一条线索' }}
          </h2>
          <p>
            {{
              listState === 'loading'
                ? '正在读取线索列表…'
                : listState === 'error'
                  ? (listError || '请稍后重试。')
                  : '从列表中选择一条线索，核对内容与附件后进行处理。'
            }}
          </p>
          <div v-if="listState === 'error' && listErrorKind !== 'auth'" class="placeholder-actions">
            <button type="button" class="btn-ghost" :disabled="refreshing" @click="refresh">重试</button>
          </div>
        </div>
      </section>
    </div>
  </section>
</template>

<style scoped>
.clue-panel {
  margin-top: 16px;
}

/* ---------- 顶部工具条 ---------- */

.clue-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px 20px;
  padding: 14px 16px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.62);
}

.clue-toolbar-copy {
  min-width: 0;
}

.clue-toolbar-copy h2 {
  font-size: 19px;
  letter-spacing: 0.02em;
}

.clue-toolbar-copy p {
  margin-top: 4px;
  font-size: 13px;
  line-height: 1.7;
  color: var(--ink-muted);
  overflow-wrap: anywhere;
}

.clue-toolbar-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

/* ---------- 通用控件（与 Review 页视觉一致） ---------- */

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

.refresh-icon {
  width: 15px;
  height: 15px;
  stroke: currentColor;
  stroke-width: 1.8;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.refresh-icon.spinning {
  animation: clue-spin 0.9s linear infinite;
}

@keyframes clue-spin {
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

/* ---------- 状态筛选 ---------- */

.clue-status-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px 16px;
  margin-top: 12px;
}

.clue-tabs {
  display: inline-flex;
  gap: 2px;
  padding: 4px;
  border: 1px solid var(--line);
  border-radius: var(--radius-control);
  background: rgba(20, 47, 64, 0.045);
  max-width: 100%;
  overflow-x: auto;
}

.clue-tab {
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

.clue-tab:hover {
  color: var(--ink);
  background: rgba(255, 255, 255, 0.6);
}

.clue-tab[aria-pressed="true"] {
  background: var(--paper-raised);
  color: var(--ink);
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(20, 47, 64, 0.12);
}

.clue-tab .count {
  padding: 1px 6px;
  border-radius: var(--radius-pill);
  background: rgba(20, 47, 64, 0.07);
  color: var(--ink-muted);
  font-size: 11px;
  font-weight: 500;
  font-variant-numeric: tabular-nums;
}

.clue-tab[aria-pressed="true"] .count {
  background: rgba(8, 127, 120, 0.12);
  color: var(--teal-deep);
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

.alert-conflict,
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

/* ---------- 工作区 ---------- */

.clue-workspace {
  display: grid;
  grid-template-columns: minmax(280px, 360px) minmax(0, 1fr);
  align-items: start;
  gap: 18px;
  margin-top: 12px;
}

.clue-list-panel {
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

.clue-list-head {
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

.clue-list-count {
  color: var(--ink-muted);
  font-variant-numeric: tabular-nums;
}

.clue-list-scroll {
  flex: 1 1 auto;
  min-height: 120px;
  overflow-y: auto;
  padding: 8px;
  scrollbar-width: thin;
  scrollbar-color: #d8d1c2 transparent;
}

.clue-list-scroll::-webkit-scrollbar {
  width: 8px;
}

.clue-list-scroll::-webkit-scrollbar-thumb {
  border: 2px solid transparent;
  border-radius: var(--radius-pill);
  background: #d8d1c2;
  background-clip: padding-box;
}

.clue-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.clue-item {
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

.clue-item:hover {
  border-color: var(--line);
  background: rgba(255, 255, 255, 0.86);
}

.clue-item.active {
  border-color: rgba(8, 127, 120, 0.42);
  background: var(--paper-raised);
  box-shadow: 0 2px 10px rgba(20, 47, 64, 0.07);
}

.clue-item.active::before {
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

.file-chip {
  margin-left: auto;
  padding: 1px 6px;
  border: 1px solid rgba(8, 127, 120, 0.22);
  border-radius: var(--radius-pill);
  background: rgba(8, 127, 120, 0.07);
  color: var(--teal-deep);
  font-size: 10.5px;
  line-height: 1.5;
  white-space: nowrap;
}

.item-title {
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

.item-desc {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--ink-soft);
  overflow-wrap: anywhere;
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
  animation: clue-shimmer 1.5s ease-in-out infinite;
}

.skeleton-line.w40 { width: 40%; }
.skeleton-line.w80 { width: 80%; }
.skeleton-line.w60 { width: 60%; }

@keyframes clue-shimmer {
  from { background-position: 200% 0; }
  to { background-position: -200% 0; }
}

@media (prefers-reduced-motion: reduce) {
  .skeleton-line {
    animation: none;
  }
}

/* ---------- 详情 ---------- */

.clue-detail {
  min-width: 0;
  scroll-margin-top: calc(var(--header-h) + 12px);
}

.clue-card {
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--paper-raised);
  box-shadow: var(--shadow-soft);
}

.clue-head {
  padding: 22px 24px 18px;
  border-bottom: 1px solid var(--line);
  background: linear-gradient(180deg, rgba(8, 127, 120, 0.04), transparent 72%);
}

.clue-title {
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

.clue-head h2 {
  font-size: clamp(21px, 2.5vw, 27px);
  overflow-wrap: anywhere;
}

.clue-sub {
  display: flex;
  flex-wrap: wrap;
  gap: 3px 8px;
  margin-top: 8px;
  font-size: 13px;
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

.clue-description {
  font-size: 14.5px;
  line-height: 1.85;
  color: var(--ink);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.clue-description.is-empty,
.record-note.is-empty {
  color: var(--ink-muted);
  font-size: 13px;
}

.muted-text {
  font-size: 13px;
  line-height: 1.7;
  color: var(--ink-muted);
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

.meta-grid code,
.record-value code {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--ink-soft);
  overflow-wrap: anywhere;
}

/* ---------- 附件 ---------- */

.file-box {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 16px;
  padding: 12px 13px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--paper);
}

.file-info {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}

.file-name {
  font-size: 13.5px;
  line-height: 1.55;
  color: var(--ink);
  overflow-wrap: anywhere;
}

.file-size {
  font-size: 11.5px;
  color: var(--ink-muted);
  font-variant-numeric: tabular-nums;
}

.file-actions {
  flex: 0 0 auto;
}

.file-note {
  margin-top: 8px;
  font-size: 11.5px;
  line-height: 1.65;
  color: var(--ink-muted);
  overflow-wrap: anywhere;
}

.detail-section .alert {
  margin-top: 10px;
  margin-bottom: 0;
}

/* ---------- 处理记录与操作 ---------- */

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

.action-section {
  background: linear-gradient(180deg, rgba(250, 249, 245, 0.78), rgba(255, 255, 255, 0));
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
  min-height: 320px;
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
  overflow-wrap: anywhere;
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
  .clue-workspace {
    grid-template-columns: minmax(260px, 320px) minmax(0, 1fr);
    gap: 16px;
  }

  .clue-head {
    padding: 20px 20px 16px;
  }

  .detail-section {
    padding: 17px 20px 18px;
  }
}

@media (max-width: 900px) {
  .clue-workspace {
    grid-template-columns: minmax(0, 1fr);
  }

  .clue-list-panel {
    position: static;
    max-height: none;
  }

  .clue-list-scroll {
    max-height: 360px;
  }
}

@media (max-width: 720px) {
  .clue-panel {
    margin-top: 12px;
  }

  .clue-toolbar {
    gap: 10px;
    padding: 12px;
  }

  .clue-toolbar-actions {
    width: 100%;
  }

  .clue-toolbar-actions .btn-ghost {
    width: 100%;
    min-height: 42px;
  }

  .clue-tabs {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    width: 100%;
    overflow: visible;
  }

  .clue-tab {
    justify-content: center;
    min-height: 40px;
    padding-inline: 8px;
  }

  .clue-head {
    padding: 16px 14px 14px;
  }

  .detail-section {
    padding: 15px 14px 16px;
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

  .file-box {
    align-items: stretch;
  }

  .file-actions .btn-ghost {
    width: 100%;
    min-height: 42px;
  }

  .action-buttons .btn {
    flex: 1 1 150px;
    min-height: 44px;
  }

  .detail-placeholder {
    min-height: 220px;
    padding: 28px 18px;
  }
}

@media (max-width: 420px) {
  .clue-tab {
    padding: 7px 8px;
    font-size: 12.5px;
  }

  .clue-tab .count {
    padding-inline: 4px;
  }
}
</style>
