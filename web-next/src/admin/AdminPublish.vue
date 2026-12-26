<script setup>
/*
 * 管理员发布后台（/admin/）。
 *
 * 权限完全由服务端 owner-only 接口判定：
 *   GET  /api/owner-admin/session  -> owner + elevated
 *   POST /api/owner-admin/verify   -> 管理员口令二次验证（提权 cookie）
 *   POST /api/owner-admin/logout   -> 清除提权
 *   GET  /api/admin/publish        -> 待处理/待发布/历史发布验收/失败/已拒绝列表
 *   POST /api/admin/publish/decision -> 仅 {id, version, decision:'approve'|'reject'}
 *   POST /api/admin/publish/credential -> 仅 {id, version}，签发短期 job/version 凭据
 *
 * 前端不按用户名/display name 猜管理员；口令只存组件内存、提交后清空、不打印；
 * 不拼接/不执行服务端生成的固定命令；发布核验只采用服务端真实 worker 校验结果；
 * 短期凭据只经一次性下载文件交付，不进入页面文本、命令文本、地址栏或浏览器存储；
 * 只展示审核所需字段（前后值/依据/检查结果/出处），不展示提交者个人信息。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  AdminApiError,
  decideAdminItem,
  fetchOwnerSession,
  issuePublishCredential,
  loadAdminPublish,
  logoutOwnerAdmin,
  verifyOwnerCredential
} from './api.js'
import {
  FILTER_TABS,
  approveBlockReason,
  canApprove,
  canCopyCommand,
  canIssueCredential,
  canReject,
  canRetry,
  commandTextOf,
  countForTab,
  effectiveText,
  failureText,
  filterItems,
  hasReviewDetail,
  hasSameVersionProof,
  isEffective,
  itemSummary,
  reviewTargets,
  statusHint,
  statusLabel,
  statusTone,
  validationLabel,
  validationTone,
  verificationLabel,
  versionText
} from './state.js'

const gate = ref('checking') // checking | login | owner | credential | ready | error
const gateMessage = ref('')
const ownerExpiresAt = ref('')

const items = ref([])
const listState = ref('loading') // loading | ready | error
const listError = ref('')
const listErrorKind = ref('')
const refreshing = ref(false)
const filter = ref('all')
const selectedIdText = ref('')

const credential = ref('')
const credentialError = ref('')
const unlocking = ref(false)
const credentialInput = ref(null)
const loggingOut = ref(false)

const actionBusy = ref('') // '' | 'approve' | 'reject'
const actionError = ref('')
const actionNotice = ref('')
const conflictMessage = ref('')
const copyNotice = ref('')
const copyFailed = ref(false)
const commandRef = ref(null)

const publishCredentialBusy = ref(false)
const publishCredentialNotice = ref('')
const publishCredentialError = ref('')
const publishCredentialExpiresAt = ref('')

let mounted = false
let gateSeq = 0
let listSeq = 0
let listController = null
let actionController = null
let publishCredentialController = null
let publishCredentialSeq = 0
let lastFocusReload = 0

const selected = computed(() => items.value.find(item => item.idText === selectedIdText.value) || null)
const visibleItems = computed(() => filterItems(items.value, filter.value))
const effective = computed(() => isEffective(selected.value))

function errorMessage(error, fallback) {
  return error instanceof AdminApiError && error.message ? error.message : fallback
}

function clearFeedback() {
  actionError.value = ''
  actionNotice.value = ''
  conflictMessage.value = ''
  copyNotice.value = ''
  copyFailed.value = false
  publishCredentialNotice.value = ''
  publishCredentialError.value = ''
  publishCredentialExpiresAt.value = ''
}

function clearSensitive() {
  items.value = []
  selectedIdText.value = ''
  credential.value = ''
  credentialError.value = ''
  filter.value = 'all'
  listState.value = 'ready'
  listError.value = ''
  listErrorKind.value = ''
  ownerExpiresAt.value = ''
  publishCredentialController?.abort()
  publishCredentialController = null
  publishCredentialSeq += 1
  publishCredentialBusy.value = false
  clearFeedback()
}

function setGateFromError(error) {
  clearSensitive()
  if (error instanceof AdminApiError && error.kind === 'login') {
    gate.value = 'login'
    gateMessage.value = error.message || '管理员权限不足。'
    return
  }
  if (error instanceof AdminApiError && error.kind === 'owner') {
    gate.value = 'owner'
    gateMessage.value = error.message || '当前账号不是管理员，无法使用管理后台。'
    return
  }
  if (error instanceof AdminApiError && error.kind === 'credential') {
    gate.value = 'credential'
    gateMessage.value = error.message || '请输入管理员口令完成服务端验证。'
    nextTick(() => credentialInput.value?.focus())
    return
  }
  gate.value = 'error'
  gateMessage.value = errorMessage(error, '无法连接管理后台服务，请稍后重试。')
}

function selectItem(idText) {
  selectedIdText.value = idText
  clearFeedback()
}

function ensureSelection() {
  if (selected.value) return
  const firstVisible = visibleItems.value[0]
  selectedIdText.value = firstVisible ? firstVisible.idText : ''
}

function setFilter(next) {
  if (next === filter.value || !FILTER_TABS.some(tab => tab.value === next)) return
  filter.value = next
  clearFeedback()
  ensureSelection()
}

function replaceItem(updated) {
  const index = items.value.findIndex(item => item.idText === updated.idText)
  if (index === -1) items.value = [updated, ...items.value]
  else {
    const next = items.value.slice()
    next.splice(index, 1, updated)
    items.value = next
  }
}

async function loadList({ silent = false } = {}) {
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
    const result = await loadAdminPublish({ status: 'all', signal: controller.signal })
    if (!mounted || seq !== listSeq) return false
    gate.value = 'ready'
    gateMessage.value = ''
    items.value = result.items
    listState.value = 'ready'
    listError.value = ''
    listErrorKind.value = ''
    ensureSelection()
    return true
  } catch (error) {
    if (error?.name === 'AbortError' || seq !== listSeq || !mounted) return false
    if (error instanceof AdminApiError && ['login', 'owner', 'credential'].includes(error.kind)) {
      setGateFromError(error)
      return false
    }
    listError.value = errorMessage(error, '加载提案列表失败，请稍后重试。')
    listErrorKind.value = error instanceof AdminApiError ? error.kind : 'unknown'
    if (!silent) {
      listState.value = 'error'
      items.value = []
      selectedIdText.value = ''
    }
    return false
  }
}

async function applySession(session, { silent = false } = {}) {
  ownerExpiresAt.value = session.expiresAt || ''
  if (!session.elevated) {
    clearSensitive()
    ownerExpiresAt.value = session.expiresAt || ''
    gate.value = 'credential'
    gateMessage.value = '请输入管理员口令完成服务端验证。'
    nextTick(() => credentialInput.value?.focus())
    return false
  }
  gate.value = 'ready'
  gateMessage.value = ''
  return await loadList({ silent })
}

async function bootstrap() {
  gateSeq += 1
  const seq = gateSeq
  listController?.abort()
  actionController?.abort()
  listSeq += 1
  clearSensitive()
  gate.value = 'checking'
  gateMessage.value = ''
  try {
    const session = await fetchOwnerSession()
    if (!mounted || seq !== gateSeq) return
    await applySession(session, { silent: false })
  } catch (error) {
    if (!mounted || seq !== gateSeq) return
    setGateFromError(error)
  }
}

async function submitCredential() {
  if (unlocking.value) return
  credentialError.value = ''
  if (!credential.value.trim()) {
    credentialError.value = '请输入管理员口令。'
    nextTick(() => credentialInput.value?.focus())
    return
  }
  unlocking.value = true
  try {
    const result = await verifyOwnerCredential({ password: credential.value })
    credential.value = ''
    ownerExpiresAt.value = result.expiresAt || ''
    gate.value = 'ready'
    gateMessage.value = ''
    clearFeedback()
    const ok = await loadList({ silent: false })
    if (ok) selectedIdText.value = visibleItems.value[0]?.idText || items.value[0]?.idText || ''
  } catch (error) {
    credential.value = ''
    if (error instanceof AdminApiError && error.code === 'owner_admin_verify_failed') {
      credentialError.value = error.message || '管理员口令错误，请重试。'
      nextTick(() => credentialInput.value?.focus())
    } else if (error instanceof AdminApiError && (error.kind === 'login' || error.kind === 'owner')) {
      setGateFromError(error)
    } else {
      credentialError.value = errorMessage(error, '管理员验证失败，请重试。')
      nextTick(() => credentialInput.value?.focus())
    }
  } finally {
    unlocking.value = false
  }
}

async function logoutElevation() {
  if (loggingOut.value || unlocking.value) return
  loggingOut.value = true
  try {
    await logoutOwnerAdmin()
    await bootstrap()
  } catch (error) {
    if (error?.name === 'AbortError') return
    if (error instanceof AdminApiError && ['login', 'owner', 'credential'].includes(error.kind)) {
      setGateFromError(error)
    } else {
      actionError.value = errorMessage(error, '清除管理员验证失败，请稍后重试。')
    }
  } finally {
    if (mounted) loggingOut.value = false
  }
}

async function refreshOwnerState({ fromButton = false } = {}) {
  if (refreshing.value || actionBusy.value || loggingOut.value) return
  if (fromButton) {
    refreshing.value = true
    clearFeedback()
  }
  try {
    const session = await fetchOwnerSession()
    if (!mounted) return
    const ok = await applySession(session, { silent: Boolean(items.value.length) })
    if (ok && fromButton && mounted) {
      actionNotice.value = '已按服务端最新状态刷新；这里仅展示历史发布验收记录，不代表当前有效版本；当前有效版本以实际读取公开 current/meta 为准。'
    }
  } catch (error) {
    if (error?.name === 'AbortError' || !mounted) return
    setGateFromError(error)
  } finally {
    if (mounted && fromButton) refreshing.value = false
  }
}

async function refreshAndVerify() {
  await refreshOwnerState({ fromButton: true })
}

async function decide(decision) {
  const item = selected.value
  if (!item || actionBusy.value) return
  const isRetry = decision === 'retry'
  if (isRetry && !canRetry(item)) {
    conflictMessage.value = '当前失败条目状态或版本已变化，请刷新最新状态后再试。'
    return
  }
  if (!isRetry && decision === 'approve' && !canApprove(item)) {
    conflictMessage.value = approveBlockReason(item) || '当前提案暂不能同意，请刷新最新状态后再试。'
    return
  }
  if (decision === 'reject' && !canReject(item)) {
    conflictMessage.value = '当前提案状态不允许拒绝。请刷新最新状态后再试。'
    return
  }
  actionController?.abort()
  publishCredentialController?.abort()
  publishCredentialController = null
  publishCredentialSeq += 1
  publishCredentialBusy.value = false
  const controller = new AbortController()
  actionController = controller
  clearFeedback()
  actionBusy.value = decision
  const targetIdText = item.idText
  try {
    const updated = await decideAdminItem({
      id: item.id,
      version: item.version,
      decision: isRetry ? 'approve' : decision,
      signal: controller.signal
    })
    if (!mounted || actionController !== controller) return
    replaceItem(updated)
    selectedIdText.value = targetIdText
    if (isRetry) {
      actionNotice.value = canCopyCommand(updated)
        ? `已重新生成待发布命令（版本 ${updated.version}）；旧命令失效，请复制新命令重新执行。`
        : '已提交重试，但服务端未返回可复制命令；请刷新确认，页面不会自行拼接命令。'
    } else if (decision === 'approve') {
      actionNotice.value = canCopyCommand(updated)
        ? '已同意并批准：请复制下方服务端生成的固定命令，在本地校验并同步 Cloudflare；完成前尚未完成发布验收。'
        : '已同意并批准，但服务端未返回可复制命令；请刷新确认，页面不会自行拼接命令。'
    } else {
      actionNotice.value = '已拒绝该提案；正式数据不受影响。'
    }
  } catch (error) {
    if (error?.name === 'AbortError' || !mounted || actionController !== controller) return
    if (error instanceof AdminApiError && ['login', 'owner', 'credential'].includes(error.kind)) {
      setGateFromError(error)
      return
    }
    if (error instanceof AdminApiError && error.kind === 'conflict') {
      conflictMessage.value = `${error.message} 正在刷新最新状态。`
      await loadList({ silent: true })
      return
    }
    actionError.value = errorMessage(error, '提交决定失败，请稍后重试。')
  } finally {
    if (mounted && actionController === controller) actionBusy.value = ''
  }
}

async function copyCommand() {
  const item = selected.value
  if (!canCopyCommand(item)) return
  const text = commandTextOf(item)
  copyNotice.value = ''
  copyFailed.value = false
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(text)
    } else {
      const el = commandRef.value
      if (!el || typeof el.select !== 'function') throw new Error('copy unavailable')
      el.focus()
      el.select()
      if (typeof document.execCommand !== 'function' || !document.execCommand('copy')) {
        throw new Error('copy failed')
      }
    }
    copyNotice.value = '命令已复制到剪贴板。'
  } catch {
    copyFailed.value = true
    copyNotice.value = '复制失败，请选中命令文本后手动复制。'
  }
}

async function downloadPublishCredential() {
  const item = selected.value
  if (!canIssueCredential(item) || publishCredentialBusy.value || actionBusy.value || loggingOut.value) return
  publishCredentialController?.abort()
  const controller = new AbortController()
  publishCredentialController = controller
  const seq = ++publishCredentialSeq
  const targetIdText = item.idText
  const targetVersion = item.version
  publishCredentialNotice.value = ''
  publishCredentialError.value = ''
  publishCredentialExpiresAt.value = ''
  publishCredentialBusy.value = true
  let token = ''
  let tokenIssued = false
  try {
    const issued = await issuePublishCredential({
      id: item.id,
      version: targetVersion,
      signal: controller.signal
    })
    if (!mounted || seq !== publishCredentialSeq || publishCredentialController !== controller) return
    const current = selected.value
    if (!current || current.idText !== targetIdText || current.version !== targetVersion) {
      publishCredentialError.value = '当前提案状态或版本已变化，请刷新后重新签发短期凭据。'
      return
    }
    token = issued.token
    tokenIssued = true
    const safeJob = String(issued.jobId || `job-${targetIdText}`).replace(/[^A-Za-z0-9._-]/g, '_').slice(0, 96)
    const fileName = `ctamap-credential-${safeJob}-v${issued.version}.txt`
    const blob = new Blob([token], { type: 'text/plain;charset=utf-8' })
    const objectUrl = URL.createObjectURL(blob)
    try {
      const link = document.createElement('a')
      link.href = objectUrl
      link.download = fileName
      link.rel = 'noopener'
      link.style.display = 'none'
      document.body.appendChild(link)
      link.click()
      link.remove()
    } finally {
      URL.revokeObjectURL(objectUrl)
    }
    publishCredentialExpiresAt.value = issued.expiresAt
    publishCredentialNotice.value = `短期凭据已通过一次性下载文件交付（有效期至 ${issued.expiresAt}）。凭据只绑定当前任务与版本，页面不展示、不写入浏览器存储或地址栏；请仅保存到源仓库与工作根之外的受保护位置，执行固定命令时通过标准输入（--credential-stdin）交给 CLI，不要把凭据写进命令文本、环境变量或 URL。离开或重新进入页面会重新确认管理员会话与提权，不会保留短期凭据；若本地文件未保存，请重新生成。`
  } catch (error) {
    if (error?.name === 'AbortError' || !mounted || seq !== publishCredentialSeq || publishCredentialController !== controller) return
    if (error instanceof AdminApiError && ['login', 'owner', 'credential'].includes(error.kind)) {
      setGateFromError(error)
      return
    }
    if (error instanceof AdminApiError && error.kind === 'conflict') {
      conflictMessage.value = `${error.message} 正在刷新最新状态。`
      await loadList({ silent: true })
      return
    }
    publishCredentialError.value = tokenIssued
      ? '短期凭据已签发但下载文件失败或取消：旧凭据已失效，新凭据不会显示在页面中，请重新点击“生成/补发短期凭据文件”。'
      : errorMessage(error, '签发短期凭据失败，请稍后重试。')
  } finally {
    token = ''
    if (mounted && publishCredentialController === controller) {
      publishCredentialController = null
      publishCredentialBusy.value = false
    }
  }
}

function onFocusReload() {
  if (!mounted || gate.value !== 'ready' || actionBusy.value || refreshing.value || loggingOut.value || publishCredentialBusy.value) return
  const now = Date.now()
  if (now - lastFocusReload < 8000) return
  lastFocusReload = now
  refreshOwnerState({ fromButton: false })
}

function onVisibilityChange() {
  if (typeof document !== 'undefined' && document.visibilityState === 'visible') onFocusReload()
}

function onPageShow(event) {
  if (!mounted || !event || !event.persisted) return
  bootstrap()
}

onMounted(() => {
  mounted = true
  bootstrap()
  if (typeof window !== 'undefined') {
    window.addEventListener('focus', onFocusReload)
    window.addEventListener('pageshow', onPageShow)
  }
  if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibilityChange)
})

onBeforeUnmount(() => {
  mounted = false
  gateSeq += 1
  listSeq += 1
  listController?.abort()
  actionController?.abort()
  publishCredentialController?.abort()
  publishCredentialController = null
  publishCredentialSeq += 1
  credential.value = ''
  if (typeof window !== 'undefined') {
    window.removeEventListener('focus', onFocusReload)
    window.removeEventListener('pageshow', onPageShow)
  }
  if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibilityChange)
})
</script>

<template>
  <section class="admin-page" aria-labelledby="admin-title">
    <div class="wrap">
      <header class="admin-head">
        <p class="admin-kicker">CTAmap · 仅管理员</p>
        <h1 id="admin-title">管理后台</h1>
        <p class="admin-lede">
          审核与发布分离：未批准不影响原数据；批准只生成仅含受约束提案 ID/版本的固定命令，
          需在本地校验并同步 Cloudflare；发布核验只采用服务端真实 worker 校验结果。
          重新进入页面会重新确认管理员会话与提权，不会保留短期凭据。
        </p>
      </header>

      <section v-if="gate === 'checking'" class="admin-gate" role="status" aria-live="polite">
        <h2>正在确认管理员身份…</h2>
        <p>请稍候，正在向服务端查询管理员会话与提权状态。</p>
      </section>

      <section v-else-if="gate === 'login'" class="admin-gate" role="alert">
        <h2>权限不足</h2>
        <p>{{ gateMessage || '未检测到有效的管理员授权。发布后台不提供公开登录，请通过服务端配置的管理员凭据访问。' }}</p>
        <p class="admin-note">公开地图、数据查询与下载无需登录，仍可照常使用。</p>
        <a class="admin-btn" href="/review/">去独立审阅台</a>
      </section>

      <section v-else-if="gate === 'owner'" class="admin-gate" role="alert">
        <h2>当前账号不是管理员</h2>
        <p>{{ gateMessage || '此页面仅对授权的管理员账号开放。' }}</p>
        <p class="admin-note">普通审阅员仍可使用 <a href="/review/">修订审核</a> 页面处理待审内容。</p>
        <a class="admin-btn" href="/">返回首页</a>
      </section>

      <section v-else-if="gate === 'credential'" class="admin-gate">
        <h2>管理员二次验证</h2>
        <p>{{ gateMessage || '请输入管理员口令，由服务端验证后进入管理后台。' }}</p>
        <form class="admin-cred" @submit.prevent="submitCredential">
          <label for="admin-credential">管理员口令</label>
          <input
            id="admin-credential"
            ref="credentialInput"
            v-model="credential"
            type="password"
            name="admin-credential"
            autocomplete="current-password"
            maxlength="1024"
            spellcheck="false"
            :disabled="unlocking"
            aria-describedby="admin-credential-note"
            required
          />
          <p id="admin-credential-note" class="admin-note">
            口令只用于本次服务端校验，保存在当前页面内存中，提交后立即清空；不写入存储、不进入地址栏、不打印日志。
          </p>
          <p v-if="credentialError" class="admin-error" role="alert">{{ credentialError }}</p>
          <div class="admin-actions-row">
            <button type="submit" class="admin-btn primary" :disabled="unlocking">
              {{ unlocking ? '验证中…' : '验证并进入后台' }}
            </button>
            <a class="admin-link" href="/review/">去独立审阅台</a>
          </div>
        </form>
      </section>

      <section v-else-if="gate === 'error'" class="admin-gate" role="alert">
        <h2>管理后台暂不可用</h2>
        <p>{{ gateMessage || '无法连接管理后台服务，请稍后重试。' }}</p>
        <div class="admin-actions-row">
          <button type="button" class="admin-btn primary" @click="bootstrap">重试</button>
          <a class="admin-link" href="/review/">去独立审阅台</a>
        </div>
      </section>

      <div v-else-if="gate === 'ready'" class="admin-body">
        <div class="admin-toolbar">
          <div class="admin-tabs" role="group" aria-label="按提案状态筛选">
            <button
              v-for="tab in FILTER_TABS"
              :key="tab.value"
              type="button"
              class="admin-tab"
              :aria-pressed="filter === tab.value ? 'true' : 'false'"
              @click="setFilter(tab.value)"
            >
              {{ tab.label }}
              <span class="admin-tab-count">{{ countForTab(items, tab.value) }}</span>
            </button>
          </div>
          <div class="admin-actions-row">
            <button type="button" class="admin-btn" :disabled="refreshing || Boolean(actionBusy)" @click="refreshAndVerify">
              {{ refreshing ? '核验中…' : '刷新并核验发布状态' }}
            </button>
            <button type="button" class="admin-btn" :disabled="loggingOut || unlocking" @click="logoutElevation">
              {{ loggingOut ? '清除中…' : '清除管理员验证' }}
            </button>
          </div>
        </div>
        <p v-if="ownerExpiresAt" class="admin-muted">当前提权有效期至：{{ ownerExpiresAt }}</p>

        <div v-if="conflictMessage" class="admin-alert conflict" role="alert">
          <span>{{ conflictMessage }}</span>
          <button type="button" class="admin-link" :disabled="refreshing" @click="refreshAndVerify">刷新最新状态</button>
        </div>
        <p v-if="actionError" class="admin-alert error" role="alert">{{ actionError }}</p>
        <p v-if="actionNotice" class="admin-alert ok" role="status">{{ actionNotice }}</p>

        <div class="admin-grid">
          <aside class="admin-list" aria-label="待处理提案列表">
            <div class="admin-list-head">
              <span>提案列表</span>
              <span class="admin-muted">{{ visibleItems.length }} 条</span>
            </div>
            <div v-if="listState === 'loading'" class="admin-state" role="status">正在加载提案…</div>
            <div v-else-if="listState === 'error'" class="admin-state error" role="alert">
              <p>{{ listError }}</p>
              <button type="button" class="admin-btn small" @click="refreshAndVerify">重试</button>
            </div>
            <div v-else-if="!visibleItems.length" class="admin-state">
              {{ filter === 'all' ? '暂无需要处理的提案。' : '当前筛选下没有提案。' }}
            </div>
            <ul v-else class="admin-items">
              <li v-for="item in visibleItems" :key="item.idText">
                <button
                  type="button"
                  class="admin-item"
                  :class="{ active: selectedIdText === item.idText }"
                  :aria-pressed="selectedIdText === item.idText ? 'true' : 'false'"
                  @click="selectItem(item.idText)"
                >
                  <span class="admin-item-top">
                    <span class="admin-pill" :class="`tone-${statusTone(item)}`">{{ statusLabel(item) }}</span>
                    <span class="admin-muted">#{{ item.idText }}</span>
                  </span>
                  <strong class="admin-item-title">{{ itemSummary(item) }}</strong>
                  <span class="admin-muted">{{ versionText(item) }}<template v-if="item.updatedAt"> · {{ item.updatedAt }}</template></span>
                </button>
              </li>
            </ul>
          </aside>

          <section class="admin-detail" aria-label="提案详情与发布操作">
            <div v-if="!selected" class="admin-state">请选择左侧提案查看修改依据、校验报告与发布状态。</div>
            <article v-else class="admin-card">
              <header class="admin-card-head">
                <div class="admin-chips">
                  <span class="admin-pill" :class="`tone-${statusTone(selected)}`">{{ statusLabel(selected) }}</span>
                  <span class="admin-chip">提案 #{{ selected.idText }}</span>
                  <span class="admin-chip">{{ versionText(selected) }}</span>
                  <span v-if="selected.kind" class="admin-chip">{{ selected.kind }}</span>
                </div>
                <h2>{{ itemSummary(selected) }}</h2>
                <p class="admin-muted">{{ statusHint(selected) }}</p>
              </header>

              <section class="admin-sec">
                <h3>当前状态</h3>
                <p class="admin-state-line" :class="{ effective }">{{ effectiveText(selected) }}</p>
                <dl class="admin-meta">
                  <div><dt>服务端状态</dt><dd><code>{{ selected.statusRaw || selected.status }}</code></dd></div>
                  <div><dt>版本</dt><dd>{{ selected.version === null ? '未提供' : selected.version }}</dd></div>
                  <div v-if="selected.updatedAt"><dt>更新时间</dt><dd>{{ selected.updatedAt }}</dd></div>
                </dl>
              </section>

              <section class="admin-sec">
                <h3>修改详情与依据</h3>
                <template v-if="selected.reviewDetail">
                  <div v-if="reviewTargets(selected).length" class="admin-targets" aria-label="多目标完整集合">
                    <p class="admin-targets-title">多目标完整集合（{{ reviewTargets(selected).length }} 个要素）</p>
                    <ol class="admin-targets-list">
                      <li v-for="target in reviewTargets(selected)" :key="target.id" class="admin-target-item">
                        <p class="admin-target-id">目标：<code>{{ target.id }}</code></p>
                        <dl class="admin-meta">
                          <div>
                            <dt>修改前（before）</dt>
                            <dd><pre class="admin-detail-value">{{ target.oldValue || '（空或新增）' }}</pre></dd>
                          </div>
                          <div>
                            <dt>修改后（after）</dt>
                            <dd><pre class="admin-detail-value">{{ target.newValue || '（未提供）' }}</pre></dd>
                          </div>
                        </dl>
                      </li>
                    </ol>
                    <p v-if="selected.reviewDetail.beforeTruncated || selected.reviewDetail.afterTruncated" class="admin-note admin-warn">
                      部分目标内容过长，服务端已截断；目标集合以服务端返回的完整 id 列表为准。
                    </p>
                  </div>
                  <dl v-else class="admin-meta">
                    <div v-if="selected.reviewDetail.field"><dt>字段</dt><dd>{{ selected.reviewDetail.field }}</dd></div>
                    <div>
                      <dt>修改前（before）</dt>
                      <dd>
                        <pre class="admin-detail-value">{{ selected.reviewDetail.oldValue || '（空或新增）' }}</pre>
                        <span v-if="selected.reviewDetail.beforeTruncated" class="admin-muted">内容过长，服务端已截断</span>
                      </dd>
                    </div>
                    <div>
                      <dt>修改后（after）</dt>
                      <dd>
                        <pre class="admin-detail-value">{{ selected.reviewDetail.newValue || '（未提供）' }}</pre>
                        <span v-if="selected.reviewDetail.afterTruncated" class="admin-muted">内容过长，服务端已截断</span>
                      </dd>
                    </div>
                  </dl>
                  <dl class="admin-meta admin-review-reason">
                    <div>
                      <dt>审核依据（reason）</dt>
                      <dd>
                        <pre v-if="selected.reviewDetail.reason" class="admin-detail-value">{{ selected.reviewDetail.reason }}</pre>
                        <span v-else class="admin-note admin-warn">待接：owner-only 接口尚未返回审核依据</span>
                      </dd>
                    </div>
                    <div>
                      <dt>出处（source）</dt>
                      <dd>
                        <span v-if="selected.reviewDetail.source" class="admin-detail-value">{{ selected.reviewDetail.source }}</span>
                        <span v-else class="admin-note admin-warn">待接：owner-only 接口尚未返回出处</span>
                      </dd>
                    </div>
                  </dl>
                </template>
                <p v-else class="admin-note admin-warn">
                  详情待接：当前 owner-only 接口未返回具体修改前后值与依据；放行前需核对后再同意。
                </p>
                <p v-if="selected.status === 'pending' && !hasReviewDetail(selected)" class="admin-note admin-warn">
                  {{ approveBlockReason(selected) }}
                </p>
                <p class="admin-note">仅展示审核所需字段，不展示提交者个人信息。</p>
              </section>

              <section class="admin-sec">
                <h3>校验报告</h3>
                <p>
                  <span class="admin-pill" :class="`check-${validationTone(selected)}`">{{ validationLabel(selected) }}</span>
                  <span v-if="selected.validation.message" class="admin-muted"> {{ selected.validation.message }}</span>
                </p>
                <ul v-if="selected.validation.checks.length" class="admin-checks">
                  <li v-for="(check, index) in selected.validation.checks" :key="index">
                    <span class="admin-check-mark" :class="check.ok === true ? 'ok' : check.ok === false ? 'failed' : 'unknown'">
                      {{ check.ok === true ? '通过' : check.ok === false ? '失败' : '未知' }}
                    </span>
                    <strong>{{ check.name }}</strong>
                    <span v-if="check.message" class="admin-muted">{{ check.message }}</span>
                  </li>
                </ul>
                <p v-else class="admin-muted">服务端未返回具体校验项。</p>
              </section>

              <section class="admin-sec">
                <h3>发布命令</h3>
                <template v-if="canCopyCommand(selected)">
                  <p class="admin-note">
                    以下固定命令由服务端生成并与本地 CLI 校验字段一致（仅含受约束的 job/提案 ID 与版本及固定环境变量名）；
                    页面不解析、不拼接、不执行命令，也不包含用户正文、坐标或短期凭据。
                  </p>
                  <textarea
                    ref="commandRef"
                    class="admin-command"
                    readonly
                    rows="3"
                    aria-label="可复制的本地执行命令"
                    :value="commandTextOf(selected)"
                    @focus="$event.target.select?.()"
                  ></textarea>
                  <div class="admin-actions-row">
                    <button type="button" class="admin-btn primary" @click="copyCommand">复制命令</button>
                    <span v-if="copyNotice" class="admin-muted" :class="{ 'admin-error': copyFailed }" role="status">{{ copyNotice }}</span>
                  </div>
                </template>
                <p v-else-if="selected.status === 'approved_pending_publish'" class="admin-note">
                  已批准，但服务端尚未返回可复制命令；请点击“刷新并核验发布状态”，页面不会自行拼接命令。
                </p>
                <p v-else-if="selected.status === 'pending' || selected.status === 'saved'" class="admin-note">
                  同意并批准后，由服务端生成仅含受约束 job/提案 ID 与版本的固定命令。
                </p>
                <p v-else class="admin-note">当前状态没有待复制的发布命令。</p>
              </section>

              <section class="admin-sec">
                <h3>短期发布凭据（补证/补发）</h3>
                <template v-if="selected.status === 'approved_pending_publish'">
                  <p class="admin-note">
                    固定命令只包含固定参数与环境变量名，不包含凭据本体。签发后浏览器会直接下载一个仅含凭据的文本文件；
                    页面不展示凭据，也不写入浏览器存储、地址栏或命令文本。请将文件保存到源仓库与工作根之外的受保护位置
                    （仅当前用户可读），执行固定命令时通过标准输入（--credential-stdin）交给本地 CLI，不要把凭据写进命令文本、环境变量或 URL。
                    重新进入页面会重新确认管理员会话与提权，不会保留短期凭据状态。
                  </p>
                  <div class="admin-actions-row">
                    <button
                      type="button"
                      class="admin-btn primary"
                      :disabled="!canIssueCredential(selected) || publishCredentialBusy || Boolean(actionBusy) || loggingOut"
                      @click="downloadPublishCredential"
                    >
                      {{ publishCredentialBusy ? '签发中…' : '生成/补发短期凭据文件' }}
                    </button>
                    <span class="admin-muted">重新生成会立即吊销该任务/版本此前签发的凭据；若下载失败或取消，旧凭据已失效，需重新点击生成新凭据。</span>
                  </div>
                  <p v-if="publishCredentialExpiresAt" class="admin-muted">最近签发有效期至：{{ publishCredentialExpiresAt }}</p>
                  <p v-if="publishCredentialError" class="admin-error" role="alert">{{ publishCredentialError }}</p>
                  <p v-if="publishCredentialNotice" class="admin-note" role="status">{{ publishCredentialNotice }}</p>
                </template>
                <p v-else class="admin-note">仅“已批准 · 待发布”的任务可签发短期 job/version 凭据；批准后请先下载凭据文件，再复制并执行固定命令。</p>
              </section>

              <section class="admin-sec">
                <h3>历史发布验收（读回记录）</h3>
                <p>
                  <span class="admin-pill" :class="selected.verification?.ok === true ? 'check-ok' : selected.verification?.ok === false ? 'check-failed' : 'check-unknown'">
                    {{ verificationLabel(selected) }}
                  </span>
                </p>
                <p class="admin-note">{{ effectiveText(selected) }}</p>
                <dl v-if="selected.verification" class="admin-meta">
                  <div v-if="selected.verification.checkedAt"><dt>核验时间</dt><dd>{{ selected.verification.checkedAt }}</dd></div>
                  <div v-if="selected.verification.publishedAt"><dt>发布时间</dt><dd>{{ selected.verification.publishedAt }}</dd></div>
                  <div v-if="selected.verification.failedAt"><dt>失败时间</dt><dd>{{ selected.verification.failedAt }}</dd></div>
                  <div v-if="selected.verification.failureCode"><dt>失败代码</dt><dd><code>{{ selected.verification.failureCode }}</code></dd></div>
                  <div v-if="selected.verification.revision"><dt>修订版本</dt><dd>{{ selected.verification.revision }}</dd></div>
                  <div v-if="selected.verification.generation !== null"><dt>发布代数</dt><dd>{{ selected.verification.generation }}</dd></div>
                  <div v-if="selected.verification.activeVersion"><dt>历史发布时 activeVersion</dt><dd><code>{{ selected.verification.activeVersion }}</code></dd></div>
                  <div v-if="selected.verification.rootVersion"><dt>根版本</dt><dd><code>{{ selected.verification.rootVersion }}</code></dd></div>
                  <div v-if="selected.verification.featureHash"><dt>要素哈希</dt><dd><code>{{ selected.verification.featureHash }}</code></dd></div>
                  <div v-if="selected.verification.searchRowHash"><dt>搜索读回摘要</dt><dd><code>{{ selected.verification.searchRowHash }}</code></dd></div>
                  <div v-if="selected.verification.exportDigestSha256"><dt>任务导出摘要</dt><dd><code>{{ selected.verification.exportDigestSha256 }}</code></dd></div>
                  <div v-if="selected.verification.updateManifestSha256"><dt>更新清单摘要</dt><dd><code>{{ selected.verification.updateManifestSha256 }}</code></dd></div>
                  <div v-if="selected.verification.expectedBaseRootVersion"><dt>预期基线根版本</dt><dd><code>{{ selected.verification.expectedBaseRootVersion }}</code></dd></div>
                  <div v-if="selected.verification.expectedBaseActiveVersion"><dt>预期基线活跃版本（activeVersion）</dt><dd><code>{{ selected.verification.expectedBaseActiveVersion }}</code></dd></div>
                  <div v-if="selected.verification.readbackSha256"><dt>读回摘要</dt><dd><code>{{ selected.verification.readbackSha256 }}</code></dd></div>
                  <div v-if="selected.verification.message"><dt>核验说明</dt><dd>{{ selected.verification.message }}</dd></div>
                </dl>
                <div v-if="selected.verification?.publicationBinding" class="admin-proof-block">
                  <p class="admin-note">
                    <strong>历史发布回执：</strong>{{ hasSameVersionProof(selected) ? '服务端同版本凭据与覆盖目标齐全' : '同版本回执字段不完整，暂不能作为历史发布验收记录' }}
                  </p>
                  <dl class="admin-meta">
                    <div v-if="selected.verification.publicationBinding.schema"><dt>回执格式</dt><dd><code>{{ selected.verification.publicationBinding.schema }}</code></dd></div>
                    <div v-if="selected.verification.publicationBinding.jobId"><dt>任务 ID</dt><dd><code>{{ selected.verification.publicationBinding.jobId }}</code></dd></div>
                    <div v-if="selected.verification.publicationBinding.jobVersion !== null"><dt>任务版本</dt><dd>{{ selected.verification.publicationBinding.jobVersion }}</dd></div>
                    <div v-if="selected.verification.publicationBinding.parentVersion"><dt>父版本</dt><dd><code>{{ selected.verification.publicationBinding.parentVersion }}</code></dd></div>
                    <div v-if="selected.verification.publicationBinding.scopeKey"><dt>范围</dt><dd><code>{{ selected.verification.publicationBinding.scopeKey }}</code></dd></div>
                    <div v-if="selected.verification.publicationBinding.manifestSha256"><dt>清单摘要</dt><dd><code>{{ selected.verification.publicationBinding.manifestSha256 }}</code></dd></div>
                    <div v-if="selected.verification.publicationBinding.patchCollectionSha256"><dt>补丁集合摘要</dt><dd><code>{{ selected.verification.publicationBinding.patchCollectionSha256 }}</code></dd></div>
                  </dl>
                </div>
                <div v-if="selected.verification?.features?.length" class="admin-proof-block">
                  <p class="admin-note">同版本覆盖目标（{{ selected.verification.features.length }} 个要素）：</p>
                  <ul class="admin-proof-targets">
                    <li v-for="feature in selected.verification.features" :key="feature.featureId">
                      <code>{{ feature.featureId }}</code>
                      <span v-if="feature.geometrySha256" class="admin-muted">几何 {{ feature.geometrySha256 }}</span>
                      <span v-if="feature.searchRowHash" class="admin-muted">搜索 {{ feature.searchRowHash }}</span>
                    </li>
                  </ul>
                </div>
                <div class="admin-actions-row">
                  <button
                    type="button"
                    class="admin-btn"
                    :disabled="refreshing || Boolean(actionBusy) || loggingOut"
                    @click="refreshAndVerify"
                  >
                    {{ refreshing ? '核验中…' : '刷新并核验发布状态' }}
                  </button>
                  <span class="admin-muted">页面不提交读回结果，也不自行判定成功；仅展示服务端真实 worker 核验结果。</span>
                </div>
              </section>

              <section class="admin-sec">
                <h3>审核操作</h3>
                <template v-if="selected.status === 'pending'">
                  <p v-if="!canApprove(selected)" class="admin-note admin-warn">{{ approveBlockReason(selected) }}</p>
                  <div class="admin-actions-row">
                    <button
                      type="button"
                      class="admin-btn primary"
                      :disabled="!canApprove(selected) || Boolean(actionBusy)"
                      @click="decide('approve')"
                    >
                      {{ actionBusy === 'approve' ? '批准中…' : '同意并批准' }}
                    </button>
                    <button
                      type="button"
                      class="admin-btn danger"
                      :disabled="!canReject(selected) || Boolean(actionBusy)"
                      @click="decide('reject')"
                    >
                      {{ actionBusy === 'reject' ? '拒绝中…' : '拒绝' }}
                    </button>
                  </div>
                  <p class="admin-note">批准只生成待发布任务与固定命令，不会在点击时直接改动封存源；拒绝不影响原数据。</p>
                </template>
                <p v-else-if="selected.status === 'approved_pending_publish'" class="admin-note">
                  已批准待发布：请复制固定命令到本地受控 Agent 校验并同步 Cloudflare，再刷新查看服务端结果。
                </p>
                <p v-else-if="selected.status === 'published'" class="admin-note">
                  服务端已登记历史发布验收记录；仅代表该次发布验收，不代表当前有效版本。
                </p>
                <template v-else-if="selected.status === 'failed'">
                  <p class="admin-note admin-warn">
                    发布失败（failed）：{{ failureText(selected) }}。正式数据未变；任务版本 {{ selected.version }}。
                  </p>
                  <div class="admin-actions-row">
                    <button
                      type="button"
                      class="admin-btn primary"
                      :disabled="!canRetry(selected) || Boolean(actionBusy)"
                      @click="decide('retry')"
                    >
                      {{ actionBusy === 'retry' ? '重试中…' : '重试发布' }}
                    </button>
                  </div>
                  <p class="admin-note">重试会以当前任务版本做版本校验；若版本已变化会提示冲突并刷新，重试成功后旧命令与旧凭据失效，需复制新命令并重新生成/补发短期凭据后再执行。</p>
                </template>
                <p v-else-if="selected.status === 'rejected'" class="admin-note">已拒绝，无可用操作。</p>
                <p v-else class="admin-note">未知状态，暂不提供操作；请刷新确认。</p>
                <p class="admin-note">自审与身份关联由后端拒绝，本页不绕过该限制。</p>
              </section>
            </article>
          </section>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.admin-page { padding: 28px 0 56px; color: #173747; }
.admin-head { max-width: 820px; margin-bottom: 20px; }
.admin-kicker { margin: 0 0 6px; font-size: 12px; font-weight: 700; letter-spacing: .1em; color: #087f78; }
.admin-head h1 { margin: 0 0 10px; font-size: 30px; }
.admin-lede { margin: 0; color: #46646a; line-height: 1.7; }
.admin-gate { max-width: 640px; padding: 22px; border: 1px solid #dce7e3; border-radius: 12px; background: #fff; }
.admin-gate h2 { margin: 0 0 10px; font-size: 20px; }
.admin-gate p { margin: 8px 0; line-height: 1.6; }
.admin-note { color: #5b7378; font-size: 13px; line-height: 1.65; }
.admin-warn { color: #8a4c08; }
.admin-muted { color: #61757a; font-size: 13px; }
.admin-error { color: #a32929; }
.admin-cred { display: grid; gap: 10px; margin-top: 14px; }
.admin-cred label { font-weight: 600; }
.admin-cred input { box-sizing: border-box; width: 100%; padding: 10px 12px; border: 1px solid #b8cbc6; border-radius: 8px; font: inherit; }
.admin-btn { display: inline-flex; align-items: center; justify-content: center; padding: 9px 16px; border: 1px solid #087f78; border-radius: 8px; background: #fff; color: #075f5a; font: inherit; cursor: pointer; text-decoration: none; }
.admin-btn.primary { background: #087f78; color: #fff; }
.admin-btn.danger { border-color: #b33a3a; color: #9d2424; }
.admin-btn.small { padding: 6px 12px; font-size: 13px; }
.admin-btn:disabled { opacity: .55; cursor: not-allowed; }
.admin-link { border: 0; background: transparent; color: #075f5a; font: inherit; cursor: pointer; text-decoration: underline; }
.admin-actions-row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-top: 10px; }
.admin-toolbar { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 8px; }
.admin-tabs { display: flex; flex-wrap: wrap; gap: 6px; }
.admin-tab { padding: 6px 12px; border: 1px solid #d2e2dd; border-radius: 999px; background: #fff; color: #294b52; font: inherit; font-size: 13px; cursor: pointer; }
.admin-tab[aria-pressed="true"] { border-color: #087f78; background: #e8f5f2; color: #075f5a; font-weight: 600; }
.admin-tab-count { margin-left: 4px; color: #61757a; font-variant-numeric: tabular-nums; }
.admin-alert { margin: 8px 0 12px; padding: 10px 12px; border-radius: 8px; border: 1px solid #d6e4e0; background: #f6fbfa; }
.admin-alert.conflict { border-color: #e0b4b4; background: #fdf2f2; color: #7a1f1f; }
.admin-alert.error { border-color: #e0b4b4; background: #fdf2f2; color: #a32929; }
.admin-alert.ok { border-color: #b8dccb; background: #eff8f3; color: #075f4c; }
.admin-grid { display: grid; grid-template-columns: minmax(260px, 340px) minmax(0, 1fr); gap: 16px; align-items: start; }
.admin-list, .admin-detail .admin-card { border: 1px solid #dce7e3; border-radius: 12px; background: #fff; }
.admin-list-head { display: flex; justify-content: space-between; padding: 12px 14px; border-bottom: 1px solid #e7efec; font-weight: 600; }
.admin-items { list-style: none; margin: 0; padding: 8px; display: grid; gap: 6px; max-height: 70vh; overflow: auto; }
.admin-item { display: grid; gap: 4px; width: 100%; padding: 10px; border: 1px solid transparent; border-radius: 8px; background: transparent; text-align: left; font: inherit; cursor: pointer; color: inherit; }
.admin-item:hover { background: #f4faf8; }
.admin-item.active { border-color: #087f78; background: #eef8f5; }
.admin-item-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.admin-item-title { overflow-wrap: anywhere; }
.admin-state { padding: 18px; color: #546e73; }
.admin-state.error { color: #a32929; }
.admin-card { padding: 18px; }
.admin-card-head h2 { margin: 10px 0 6px; font-size: 20px; overflow-wrap: anywhere; }
.admin-chips { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.admin-chip { padding: 2px 9px; border-radius: 999px; background: #eef4f2; color: #35565c; font-size: 12px; }
.admin-pill { display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 12px; background: #eef2f1; color: #41595f; }
.admin-pill.tone-pending { background: #fdf3e0; color: #8a4c08; }
.admin-pill.tone-failed, .admin-pill.tone-rejected { background: #fbe9e9; color: #a32929; }
.admin-pill.tone-approved_pending_publish { background: #e8f0fb; color: #1e4f8a; }
.admin-pill.tone-published { background: #e5f4ec; color: #08704d; }
.admin-pill.check-ok { background: #e5f4ec; color: #08704d; }
.admin-pill.check-failed { background: #fbe9e9; color: #a32929; }
.admin-pill.check-unknown { background: #eef2f1; color: #41595f; }
.admin-sec { margin-top: 18px; padding-top: 14px; border-top: 1px solid #e7efec; }
.admin-sec h3 { margin: 0 0 8px; font-size: 15px; }
.admin-state-line { margin: 0 0 8px; padding: 9px 11px; border-radius: 8px; background: #f6faf9; color: #35565c; line-height: 1.6; }
.admin-state-line.effective { background: #e9f6ef; color: #075f4c; font-weight: 600; }
.admin-meta { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 8px 16px; margin: 8px 0 0; }
.admin-meta div { display: grid; gap: 2px; }
.admin-meta dt { color: #61757a; font-size: 12px; }
.admin-meta dd { margin: 0; overflow-wrap: anywhere; }
.admin-detail-value { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; font-size: 13px; line-height: 1.55; }
.admin-targets { margin: 10px 0 12px; padding: 12px; border: 1px solid #dce7e3; border-radius: 10px; background: #f8fbfa; }
.admin-targets-title { margin: 0 0 8px; font-weight: 600; }
.admin-targets-list { margin: 0; padding-left: 20px; display: grid; gap: 10px; }
.admin-target-item { padding: 8px 0; border-top: 1px solid #e7efec; }
.admin-target-item:first-child { border-top: 0; padding-top: 0; }
.admin-target-id { margin: 0 0 4px; }
.admin-review-reason { margin-top: 12px; }
.admin-proof-block { margin-top: 12px; padding: 10px 12px; border: 1px solid #e2ece8; border-radius: 10px; background: #f8fbfa; }
.admin-proof-targets { list-style: none; margin: 6px 0 0; padding: 0; display: grid; gap: 4px; }
.admin-proof-targets li { display: flex; flex-wrap: wrap; gap: 8px; align-items: baseline; overflow-wrap: anywhere; }
.admin-checks { list-style: none; margin: 8px 0 0; padding: 0; display: grid; gap: 6px; }
.admin-checks li { display: flex; flex-wrap: wrap; gap: 6px; align-items: baseline; }
.admin-check-mark { padding: 1px 7px; border-radius: 999px; font-size: 12px; background: #eef2f1; }
.admin-check-mark.ok { background: #e5f4ec; color: #08704d; }
.admin-check-mark.failed { background: #fbe9e9; color: #a32929; }
.admin-command { box-sizing: border-box; width: 100%; margin: 8px 0 0; padding: 10px 12px; border: 1px solid #b8cbc6; border-radius: 8px; background: #f7faf9; color: #173747; font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12.5px; line-height: 1.55; resize: vertical; }
@media (max-width: 860px) {
  .admin-grid { grid-template-columns: 1fr; }
  .admin-items { max-height: 280px; }
}
</style>
