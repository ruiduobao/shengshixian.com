<script setup>
/*
 * 提交线索与本人提交记录页（/clues/）。
 * 登录态走 GET /api/auth/session；未登录时引导到 /login/?returnTo=...。
 * 地图链接中的 year、level、province、featureId、name 会自动带入并关联。
 */

import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import {
  ALLOWED_ACCEPT,
  ALLOWED_FILE_LABEL,
  FIELD_MAX,
  FORM_FIELDS,
  LEVEL_OPTIONS,
  MAP_FIELDS,
  MAX_FILE_LABEL,
  STATUS_FILTERS,
  buildLoginHref,
  cleanFileName,
  cleanText,
  createEmptyFields,
  formatBytes,
  formatDate,
  hasFieldContent,
  levelLabel,
  parseMapContext,
  statusLabel,
  validateAttachment,
  validateClueForm
} from '../clues/contract.js'
import { ClueApiError, clueFileUrl, fetchAuthSession, listClues, submitClue } from '../clues/api.js'
import {
  clearDraft,
  forgetAllDrafts,
  forgetUserDrafts,
  loadDraft,
  pruneOtherUserDrafts,
  saveDraft
} from '../clues/draft.js'

const LINK_LABELS = {
  year: '年份',
  level: '层级',
  province: '省份',
  featureId: '要素 ID',
  name: '地名'
}

function readLocation() {
  try {
    if (typeof window !== 'undefined' && window.location) {
      return {
        pathname: window.location.pathname || '/clues/',
        search: window.location.search || ''
      }
    }
  } catch {
    /* 读取地址失败时退回当前页面路径 */
  }
  return { pathname: '/clues/', search: '' }
}

const locationInfo = readLocation()
const urlContext = parseMapContext(locationInfo.search)
const loginHref = buildLoginHref(locationInfo)
const linkedItems = MAP_FIELDS.filter(key => urlContext[key]).map(key => ({
  key,
  label: LINK_LABELS[key],
  value: key === 'level' ? levelLabel(urlContext[key]) : urlContext[key]
}))

const mapHref = (() => {
  const params = new URLSearchParams()
  if (urlContext.year) params.set('year', urlContext.year)
  if (urlContext.level) params.set('level', urlContext.level)
  if (/^\d{6}$/.test(urlContext.province)) params.set('province', urlContext.province)
  if (urlContext.featureId) params.set('featureId', urlContext.featureId)
  const query = params.toString()
  return query ? `/atlas/?${query}` : '/atlas/'
})()

const fields = reactive(createEmptyFields())
const autoLinked = ref(false)

const selectedFile = shallowRef(null)
const isDragging = ref(false)
let dragDepth = 0
const selectedFileName = computed(() => {
  if (!selectedFile.value) return ''
  return cleanFileName(selectedFile.value.name, 255) || '附件'
})
const hasContent = computed(() => hasFieldContent(fields) || Boolean(selectedFile.value))

/* ---------- 登录会话 ---------- */

const sessionStatus = ref('loading')
const user = ref(null)
const providers = ref({ email: false, github: false })
const sessionError = ref('')
const authNotice = ref('')
let sessionController = null
let activeDraftScope = null

const userInitial = computed(() => {
  const first = Array.from(String(user.value?.name || ''))[0]
  return first ? first.toUpperCase() : '用'
})
const providersMessage = computed(() => {
  const { email, github } = providers.value
  if (email && github) return '支持邮箱或 GitHub 登录；登录后会回到本页继续。'
  if (email) return '支持邮箱登录；登录后会回到本页继续。'
  if (github) return '支持 GitHub 登录；登录后会回到本页继续。'
  return '登录服务尚未配置或暂不可用；公开地图、数据查询与下载无需登录，可照常使用。'
})

/* 清空页面内所有私有内容，并停止草稿读写；不主动删除当前账号的隔离草稿。 */
function clearPrivateView() {
  activeDraftScope = null
  for (const key of FORM_FIELDS) fields[key] = ''
  selectedFile.value = null
  isDragging.value = false
  dragDepth = 0
  autoLinked.value = false
  if (fileInput.value) fileInput.value.value = ''
  descriptionError.value = ''
  yearError.value = ''
  fileError.value = ''
  submitError.value = ''
  submitSuccess.value = ''
  historySeq += 1
  historyCheckSeq += 1
  historyItems.value = []
  historyError.value = ''
  historyStatus.value = 'idle'
  historyRefreshing.value = false
  historyChecking.value = false
  statusFilter.value = 'all'
  lastSubmittedId.value = ''
  if (historyController) {
    const controller = historyController
    historyController = null
    controller.abort()
  }
  if (submitController) {
    const controller = submitController
    submitController = null
    controller.abort()
  }
}

/* 确认登录后才按「身份 + 地图场景」读取草稿；有草稿时不再用 URL 参数覆盖用户编辑。 */
function hydrateForUser(account) {
  activeDraftScope = null
  pruneOtherUserDrafts(account)
  const draft = loadDraft(account, urlContext)
  for (const key of FORM_FIELDS) fields[key] = ''
  selectedFile.value = null
  isDragging.value = false
  dragDepth = 0
  if (fileInput.value) fileInput.value.value = ''
  descriptionError.value = ''
  yearError.value = ''
  fileError.value = ''
  submitError.value = ''
  submitSuccess.value = ''
  historySeq += 1
  historyCheckSeq += 1
  historyItems.value = []
  historyError.value = ''
  historyStatus.value = 'idle'
  historyRefreshing.value = false
  historyChecking.value = false
  statusFilter.value = 'all'
  lastSubmittedId.value = ''
  if (draft) {
    for (const key of FORM_FIELDS) fields[key] = draft[key] || ''
    autoLinked.value = false
  } else {
    if (urlContext.hasContext) {
      for (const key of MAP_FIELDS) fields[key] = urlContext[key] || ''
    }
    autoLinked.value = Boolean(urlContext.hasContext)
  }
  activeDraftScope = { user: { id: account.id, name: account.name }, mapContext: urlContext }
}

/* 会话失效（401/403）时立即退出工作区，避免继续展示上一账号的线索、附件与草稿。 */
function expireSession(message) {
  activeDraftScope = null
  if (sessionController) {
    const controller = sessionController
    sessionController = null
    controller.abort()
  }
  user.value = null
  sessionStatus.value = 'ready'
  sessionError.value = ''
  authNotice.value = message || '登录状态已失效，请重新登录后继续。'
  clearPrivateView()
}

function loadSession() {
  historyCheckSeq += 1
  historyChecking.value = false
  if (sessionController) sessionController.abort()
  sessionController = new AbortController()
  const controller = sessionController
  sessionStatus.value = 'loading'
  sessionError.value = ''
  fetchAuthSession({ signal: controller.signal })
    .then(data => {
      if (controller.signal.aborted || sessionController !== controller) return
      const previous = user.value
      providers.value = data.providers
      if (!data.user) {
        activeDraftScope = null
        user.value = null
        sessionStatus.value = 'ready'
        authNotice.value = ''
        clearPrivateView()
        forgetAllDrafts()
        return
      }
      if (previous && previous.id !== data.user.id) {
        activeDraftScope = null
        clearPrivateView()
        forgetUserDrafts(previous)
      }
      user.value = data.user
      sessionStatus.value = 'ready'
      authNotice.value = ''
      hydrateForUser(data.user)
      loadHistory()
    })
    .catch(error => {
      if (controller.signal.aborted || sessionController !== controller || error?.name === 'AbortError') return
      activeDraftScope = null
      user.value = null
      sessionError.value = error?.message || '无法确认登录状态，请稍后重试。'
      sessionStatus.value =
        error?.kind === 'unconfigured' || error?.status === 503 ? 'unconfigured' : 'error'
      authNotice.value = ''
      clearPrivateView()
    })
}

/* ---------- 本人提交记录 ---------- */

const historyStatus = ref('idle')
const historyItems = ref([])
const historyError = ref('')
const historyRefreshing = ref(false)
const statusFilter = ref('all')
const lastSubmittedId = ref('')
const historyChecking = ref(false)
let historyController = null
let historySeq = 0
let historyCheckSeq = 0

function loadHistory() {
  if (historyController) historyController.abort()
  historyController = new AbortController()
  const controller = historyController
  const seq = ++historySeq
  historyError.value = ''
  if (!historyItems.value.length) historyStatus.value = 'loading'
  historyRefreshing.value = true
  listClues({ signal: controller.signal })
    .then(items => {
      if (seq !== historySeq || controller.signal.aborted) return
      historyItems.value = items
      historyStatus.value = 'ready'
    })
    .catch(error => {
      if (seq !== historySeq || controller.signal.aborted || error?.name === 'AbortError') return
      if (error instanceof ClueApiError && error.kind === 'auth') {
        expireSession(error?.message)
        return
      }
      historyError.value = error?.message || '读取提交记录失败，请稍后重试。'
      historyStatus.value = historyItems.value.length ? 'ready' : 'error'
    })
    .finally(() => {
      if (seq === historySeq) historyRefreshing.value = false
    })
}

/**
 * 手动刷新“我的提交”前先重新确认登录身份。
 * 若其他标签页已退出或切换账号，不能继续用旧账号的界面请求并展示新账号的私人线索。
 */
async function refreshHistory() {
  if (historyRefreshing.value || historyChecking.value) return
  const currentUser = user.value
  if (!currentUser) return
  const checkSeq = ++historyCheckSeq
  historyChecking.value = true
  try {
    const session = await fetchAuthSession()
    if (checkSeq !== historyCheckSeq || !user.value) return
    if (!session.user) {
      expireSession('登录状态已失效，请重新登录后继续。')
      return
    }
    if (session.user.id !== currentUser.id) {
      loadSession()
      return
    }
    providers.value = session.providers
    loadHistory()
  } catch (error) {
    if (checkSeq !== historyCheckSeq) return
    historyError.value = error?.message || '无法确认登录状态，请稍后重试。'
    historyStatus.value = historyItems.value.length ? 'ready' : 'error'
  } finally {
    if (checkSeq === historyCheckSeq) historyChecking.value = false
  }
}

const historyCounts = computed(() => {
  const counts = { all: historyItems.value.length, pending: 0, accepted: 0, rejected: 0 }
  for (const item of historyItems.value) {
    if (item.status === 'pending' || item.status === 'accepted' || item.status === 'rejected') {
      counts[item.status] += 1
    }
  }
  return counts
})

function buildClueTags(item) {
  const tags = []
  if (item.year) tags.push({ key: 'year', label: '年份', value: item.year })
  if (item.level) tags.push({ key: 'level', label: '层级', value: levelLabel(item.level) || item.level })
  if (item.province) tags.push({ key: 'province', label: '省份', value: item.province })
  if (item.featureId) tags.push({ key: 'featureId', label: '要素 ID', value: item.featureId })
  if (item.name) tags.push({ key: 'name', label: '地名', value: item.name })
  return tags
}

const visibleHistory = computed(() => {
  const list =
    statusFilter.value === 'all'
      ? historyItems.value
      : historyItems.value.filter(item => item.status === statusFilter.value)
  return list.map(item => ({
    ...item,
    tags: buildClueTags(item),
    fileUrl: item.file ? clueFileUrl(item.id) : ''
  }))
})

/* ---------- 表单与附件 ---------- */

const descriptionEl = ref(null)
const yearEl = ref(null)
const fileInput = ref(null)
const successEl = ref(null)
const descriptionError = ref('')
const yearError = ref('')
const fileError = ref('')
const submitError = ref('')
const submitSuccess = ref('')
const submitting = ref(false)
let submitController = null

function openFilePicker() {
  if (submitting.value) return
  fileInput.value?.click()
}

function acceptFile(file) {
  if (!file || submitting.value) return
  const check = validateAttachment(file)
  if (!check.ok) {
    fileError.value = check.message
    return
  }
  fileError.value = ''
  selectedFile.value = file
  if (submitSuccess.value) submitSuccess.value = ''
}

function onFileChange(event) {
  const input = event.target
  const file = input?.files && input.files[0]
  if (file) acceptFile(file)
  if (input) input.value = ''
}

function removeFile() {
  if (submitting.value) return
  selectedFile.value = null
  fileError.value = ''
  if (fileInput.value) fileInput.value.value = ''
}

function onDragEnter(event) {
  if (submitting.value) return
  const types = event.dataTransfer && event.dataTransfer.types
  if (types && !Array.from(types).includes('Files')) return
  dragDepth += 1
  isDragging.value = true
}

function onDragOver(event) {
  if (submitting.value) return
  if (event.dataTransfer) {
    try {
      event.dataTransfer.dropEffect = 'copy'
    } catch {
      /* 忽略只读 dataTransfer */
    }
  }
}

function onDragLeave(event) {
  if (event && event.relatedTarget === null) {
    dragDepth = 0
    isDragging.value = false
    return
  }
  dragDepth = Math.max(0, dragDepth - 1)
  if (dragDepth === 0) isDragging.value = false
}

function onDrop(event) {
  dragDepth = 0
  isDragging.value = false
  if (submitting.value) return
  const files = event.dataTransfer && event.dataTransfer.files
  if (!files || !files.length) {
    fileError.value = '未检测到文件，请重新选择或拖放附件。'
    return
  }
  if (files.length > 1) {
    fileError.value = '一次只能上传 1 个附件，请只选择一个文件。'
    return
  }
  acceptFile(files[0])
}

function clearAssociation() {
  if (submitting.value) return
  for (const key of MAP_FIELDS) fields[key] = ''
  autoLinked.value = false
}

function resetForm() {
  const scope = activeDraftScope
  activeDraftScope = null
  for (const key of FORM_FIELDS) fields[key] = ''
  selectedFile.value = null
  fileError.value = ''
  descriptionError.value = ''
  yearError.value = ''
  autoLinked.value = false
  dragDepth = 0
  isDragging.value = false
  if (fileInput.value) fileInput.value.value = ''
  if (scope) clearDraft(scope.user, scope.mapContext)
  if (scope && user.value && sessionStatus.value === 'ready') activeDraftScope = scope
}

function clearForm() {
  if (submitting.value) return
  resetForm()
  submitError.value = ''
  submitSuccess.value = ''
  nextTick(() => descriptionEl.value?.focus())
}

function focusFirstError() {
  if (descriptionError.value) {
    nextTick(() => descriptionEl.value?.focus())
  } else if (yearError.value) {
    nextTick(() => yearEl.value?.focus())
  }
}

async function onSubmit() {
  if (submitting.value) return
  submitSuccess.value = ''
  submitError.value = ''
  descriptionError.value = ''
  yearError.value = ''
  if (!selectedFile.value) fileError.value = ''

  const check = validateClueForm(fields)
  descriptionError.value = check.errors.description || ''
  yearError.value = check.errors.year || ''
  let fileRejected = false
  if (selectedFile.value) {
    const fileCheck = validateAttachment(selectedFile.value)
    if (!fileCheck.ok) {
      fileError.value = fileCheck.message
      selectedFile.value = null
      fileRejected = true
    }
  }
  if (!check.ok) {
    const otherKey = Object.keys(check.errors).find(key => key !== 'description' && key !== 'year')
    if (otherKey) submitError.value = check.errors[otherKey]
    focusFirstError()
    return
  }
  if (fileRejected) return

  submitting.value = true
  if (submitController) submitController.abort()
  submitController = new AbortController()
  const controller = submitController
  try {
    const result = await submitClue({
      fields: { ...fields },
      file: selectedFile.value || null,
      signal: controller.signal
    })
    if (controller.signal.aborted) return
    const id = result.id
    resetForm()
    lastSubmittedId.value = id
    statusFilter.value = 'all'
    // 等重置表单触发的 watch 清空旧消息后再写入成功提示，避免被误清。
    await nextTick()
    submitSuccess.value = `提交成功，提交编号 ${id}。审核状态、反馈与附件下载已同步到“我的提交”。`
    await nextTick()
    if (successEl.value && typeof successEl.value.focus === 'function') successEl.value.focus()
    // 提交完成后重新确认登录身份，避免账号已在其他标签页切换时把新账号记录显示在旧账号下。
    refreshHistory()
  } catch (error) {
    if (error?.name === 'AbortError' || controller.signal.aborted) return
    if (error instanceof ClueApiError && error.kind === 'auth') {
      expireSession(error?.message)
      return
    }
    submitError.value = error?.message || '提交失败，请稍后重试。'
    if (activeDraftScope) saveDraft(activeDraftScope.user, activeDraftScope.mapContext, fields)
  } finally {
    if (submitController === controller) submitController = null
    submitting.value = false
  }
}

watch(
  fields,
  () => {
    if (descriptionError.value && cleanText(fields.description, 0, { multiline: true })) {
      descriptionError.value = ''
    }
    if (yearError.value) yearError.value = ''
    if (submitSuccess.value) submitSuccess.value = ''
    if (activeDraftScope && user.value && sessionStatus.value === 'ready') {
      saveDraft(activeDraftScope.user, activeDraftScope.mapContext, fields)
    }
  },
  { deep: true, flush: 'sync' }
)

onMounted(() => {
  loadSession()
})

onBeforeUnmount(() => {
  historyCheckSeq += 1
  if (sessionController) sessionController.abort()
  if (historyController) historyController.abort()
  if (submitController) submitController.abort()
})
</script>

<template>
  <article class="clues-page wrap">
    <header class="clues-head">
      <div class="head-copy">
        <p class="eyebrow">CTAmap · 反馈与修订</p>
        <h1>提交区划修订线索</h1>
        <p class="lede">
          发现行政区划的名称、边界、隶属关系或年份对应有误？请描述问题并附上依据。
          提交后，审核状态、反馈与附件会集中显示在本页“我的提交”中。
        </p>
        <p class="head-note">
          从地图页跳转时会自动关联当前年份、层级、省份、要素与地名。
          <a class="text-link head-map-link" :href="mapHref">返回地图</a>
        </p>
      </div>

      <aside id="clue-privacy" class="privacy-card" aria-labelledby="clue-privacy-title">
        <div class="privacy-card__head">
          <svg class="privacy-card__icon" viewBox="0 0 24 24" fill="none" aria-hidden="true" focusable="false">
            <path
              d="M12 3.5 5.5 6v5.3c0 4.1 2.7 7.7 6.5 9.2 3.8-1.5 6.5-5.1 6.5-9.2V6L12 3.5Z"
              stroke="currentColor"
              stroke-width="1.5"
              stroke-linejoin="round"
            />
            <path d="m9 12 2.1 2.1L15.2 10" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
          <div>
            <p class="privacy-card__eyebrow">隐私与使用说明</p>
            <h2 id="clue-privacy-title">线索仅用于审核与数据改进</h2>
          </div>
        </div>
        <ul class="privacy-list">
          <li>线索与附件不会公开展示，仅用于核实与改进 CTAmap 行政区划数据；本页历史只显示你本人的提交。</li>
          <li>请勿上传身份证件、联系方式等个人敏感信息，或涉密、未授权材料；附件如含无关个人信息，请先遮盖或删除。</li>
          <li>
            文本草稿只暂存在当前标签页的会话存储中，并按登录账号与地图关联场景隔离，仅在确认登录后读取；附件不写入草稿。提交成功、清空草稿或退出登录后不会展示给其他账号。
          </li>
        </ul>
        <p class="privacy-card__foot">提交即表示你已阅读并了解上述说明。</p>
      </aside>
    </header>

    <section v-if="sessionStatus === 'loading'" class="state-card" role="status" aria-live="polite">
      <span class="state-dot" aria-hidden="true"></span>正在确认登录状态…
    </section>

    <section v-else-if="sessionStatus === 'error'" class="state-card state-card--error" role="alert">
      <h2>暂时无法确认登录状态</h2>
      <p>{{ sessionError }}</p>
      <p>公开地图、数据查询与下载无需登录，可照常使用。</p>
      <div class="state-actions">
        <button type="button" class="btn-secondary" @click="loadSession">重试</button>
        <a class="text-link" :href="loginHref">前往登录页</a>
        <a class="text-link" :href="mapHref">返回地图</a>
      </div>
    </section>

    <section v-else-if="sessionStatus === 'unconfigured'" class="state-card state-card--warn" role="alert">
      <h2>登录与线索服务尚未配置</h2>
      <p>{{ sessionError || '登录服务尚未配置或暂不可用。' }}</p>
      <p>
        可用操作：公开地图、数据查询与下载无需登录，可照常使用；提交线索与查看本人记录需等待站点管理员配置登录服务后使用。
      </p>
      <div class="state-actions">
        <button type="button" class="btn-secondary" @click="loadSession">重新检测</button>
        <a class="text-link" :href="loginHref">前往登录页</a>
        <a class="text-link" :href="mapHref">返回地图</a>
      </div>
    </section>

    <section v-else-if="!user" class="login-gate" aria-labelledby="login-gate-title">
      <p class="eyebrow">需登录 · 仅本人可查看记录</p>
      <h2 id="login-gate-title">登录后提交线索并查看审核反馈</h2>
      <p class="login-gate__lede">
        提交线索和查看“我的提交”需要登录，以便只向你本人展示审核状态、审核反馈与附件下载。
      </p>
      <p v-if="authNotice" class="login-gate__notice" role="alert">{{ authNotice }}</p>
      <p class="login-gate__providers">{{ providersMessage }}</p>
      <a class="btn-primary login-gate__cta" :href="loginHref">登录后继续</a>
      <p class="login-gate__return">
        登录后会自动返回当前页面{{ urlContext.hasContext ? '，并保留地图链接中的关联信息' : '' }}。
      </p>
    </section>

    <div v-else class="clues-workspace">
      <div class="account-bar">
        <div class="account-bar__who">
          <span class="avatar" aria-hidden="true">{{ userInitial }}</span>
          <p>已登录 <strong>{{ user.name }}</strong></p>
        </div>
        <p class="account-bar__hint">仅显示你本人提交的线索</p>
      </div>

      <div class="clues-grid">
        <section class="panel form-panel" aria-labelledby="clue-form-title">
          <div class="panel-head">
            <div>
              <p class="panel-step">01 · 提交</p>
              <h2 id="clue-form-title">线索内容</h2>
            </div>
            <button v-if="hasContent" type="button" class="text-button" :disabled="submitting" @click="clearForm">
              清空草稿
            </button>
          </div>
          <p class="panel-lede">
            带 <span class="required" aria-hidden="true">*</span> 为必填。写清地名、年份、问题与依据，更便于核对与反馈。
          </p>

          <form class="clue-form" novalidate :aria-busy="submitting ? 'true' : 'false'" @submit.prevent="onSubmit">
            <div v-if="autoLinked" class="linked-banner">
              <div class="linked-banner__body">
                <p class="linked-banner__title">
                  <span class="linked-dot" aria-hidden="true"></span>已从地图链接自动关联要素
                </p>
                <div class="linked-chips">
                  <span v-for="item in linkedItems" :key="item.key" class="linked-chip">
                    <span class="linked-chip__label">{{ item.label }}</span>
                    <span>{{ item.value }}</span>
                  </span>
                </div>
              </div>
              <button type="button" class="text-button" :disabled="submitting" @click="clearAssociation">清除关联</button>
            </div>

            <div class="field">
              <label for="clue-description" class="field-label">
                线索描述 <span class="required" aria-hidden="true">*</span>
              </label>
              <textarea
                id="clue-description"
                ref="descriptionEl"
                v-model="fields.description"
                class="control textarea"
                rows="5"
                :maxlength="FIELD_MAX.description"
                required
                aria-required="true"
                :aria-invalid="descriptionError ? 'true' : undefined"
                :aria-describedby="descriptionError ? 'clue-description-help clue-description-error' : 'clue-description-help'"
                :disabled="submitting"
                placeholder="请说明需要修订的行政区划、年份、具体问题与依据，例如：某地某年撤县设区后名称或边界未更新…"
              ></textarea>
              <div class="field-foot">
                <p id="clue-description-help" class="field-help">
                  必填。可写明涉及地名、年份、问题类型及判断依据，便于审核核实。
                </p>
                <span class="char-count" aria-hidden="true">{{ fields.description.length }} / {{ FIELD_MAX.description }}</span>
              </div>
              <p v-if="descriptionError" id="clue-description-error" class="field-error" role="alert">
                {{ descriptionError }}
              </p>
            </div>

            <div class="field">
              <label for="clue-source" class="field-label">
                资料来源 / 依据 <span class="optional">选填</span>
              </label>
              <input
                id="clue-source"
                v-model="fields.source"
                class="control"
                type="text"
                :maxlength="FIELD_MAX.source"
                :disabled="submitting"
                autocomplete="off"
                placeholder="如：民政部批复文号、地方志、新闻链接或测绘资料"
              />
            </div>

            <fieldset class="assoc-fieldset">
              <legend>关联地图要素 <span class="optional">选填</span></legend>
              <p class="field-help">从地图页跳转时会自动填入；也可以手动补充、修改或清除。</p>
              <div class="assoc-grid">
                <div class="field">
                  <label for="clue-year" class="field-label">年份</label>
                  <input
                    id="clue-year"
                    ref="yearEl"
                    v-model="fields.year"
                    class="control"
                    type="text"
                    inputmode="numeric"
                    :maxlength="FIELD_MAX.year"
                    :disabled="submitting"
                    autocomplete="off"
                    placeholder="如 2024"
                    :aria-invalid="yearError ? 'true' : undefined"
                    :aria-describedby="yearError ? 'clue-year-error' : undefined"
                  />
                  <p v-if="yearError" id="clue-year-error" class="field-error" role="alert">{{ yearError }}</p>
                </div>

                <div class="field">
                  <label for="clue-level" class="field-label">层级</label>
                  <select id="clue-level" v-model="fields.level" class="control" :disabled="submitting">
                    <option value="">不指定</option>
                    <option v-for="option in LEVEL_OPTIONS" :key="option.value" :value="option.value">
                      {{ option.label }}
                    </option>
                  </select>
                </div>

                <div class="field">
                  <label for="clue-province" class="field-label">省份 / 省级代码</label>
                  <input
                    id="clue-province"
                    v-model="fields.province"
                    class="control"
                    type="text"
                    :maxlength="FIELD_MAX.province"
                    :disabled="submitting"
                    autocomplete="off"
                    placeholder="如 370000 或 山东省"
                  />
                </div>

                <div class="field">
                  <label for="clue-featureId" class="field-label">要素 ID</label>
                  <input
                    id="clue-featureId"
                    v-model="fields.featureId"
                    class="control"
                    type="text"
                    :maxlength="FIELD_MAX.featureId"
                    :disabled="submitting"
                    autocomplete="off"
                    placeholder="地图要素 featureId"
                  />
                </div>

                <div class="field field--wide">
                  <label for="clue-name" class="field-label">地名 / 要素名称</label>
                  <input
                    id="clue-name"
                    v-model="fields.name"
                    class="control"
                    type="text"
                    :maxlength="FIELD_MAX.name"
                    :disabled="submitting"
                    autocomplete="off"
                    placeholder="如 济南市"
                  />
                </div>
              </div>
            </fieldset>

            <div class="field file-field">
              <p id="clue-file-label" class="field-label">附件 <span class="optional">选填 · 单个文件</span></p>
              <div
                class="dropzone"
                :class="{ 'is-dragging': isDragging, 'has-file': Boolean(selectedFile) }"
                role="group"
                aria-labelledby="clue-file-label"
                :aria-describedby="fileError ? 'clue-file-help clue-file-error' : 'clue-file-help'"
                :aria-disabled="submitting ? 'true' : undefined"
                @dragenter.prevent="onDragEnter"
                @dragover.prevent="onDragOver"
                @dragleave.prevent="onDragLeave"
                @drop.prevent="onDrop"
              >
                <svg class="dropzone__icon" viewBox="0 0 24 24" fill="none" aria-hidden="true" focusable="false">
                  <path
                    d="M12 16V5m0 0L7.5 9.5M12 5l4.5 4.5"
                    stroke="currentColor"
                    stroke-width="1.6"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                  />
                  <path
                    d="M5 15.5v2.2a1.8 1.8 0 0 0 1.8 1.8h10.4a1.8 1.8 0 0 0 1.8-1.8v-2.2"
                    stroke="currentColor"
                    stroke-width="1.6"
                    stroke-linecap="round"
                  />
                </svg>
                <div class="dropzone__copy">
                  <p class="dropzone__title">{{ selectedFile ? '已选择 1 个附件' : '拖放附件到此处' }}</p>
                  <p class="dropzone__hint">{{ selectedFile ? '可更换文件，或在下方移除' : '也可以点击按钮从设备选择' }}</p>
                </div>
                <button type="button" class="btn-file" :disabled="submitting" @click="openFilePicker">
                  {{ selectedFile ? '更换文件' : '选择文件' }}
                </button>
                <input
                  ref="fileInput"
                  class="sr-only"
                  type="file"
                  tabindex="-1"
                  aria-hidden="true"
                  :accept="ALLOWED_ACCEPT"
                  :disabled="submitting"
                  @change="onFileChange"
                />
              </div>
              <p id="clue-file-help" class="field-help">
                支持 {{ ALLOWED_FILE_LABEL }}，单个文件不超过 {{ MAX_FILE_LABEL }}；一次只能上传 1 个附件。
              </p>
              <p v-if="fileError" id="clue-file-error" class="field-error" role="alert">{{ fileError }}</p>

              <div v-if="selectedFile" class="selected-file">
                <svg class="selected-file__icon" viewBox="0 0 24 24" fill="none" aria-hidden="true" focusable="false">
                  <path
                    d="M14 3.5H7.2A1.7 1.7 0 0 0 5.5 5.2v13.6a1.7 1.7 0 0 0 1.7 1.7h9.6a1.7 1.7 0 0 0 1.7-1.7V8l-4.5-4.5Z"
                    stroke="currentColor"
                    stroke-width="1.5"
                    stroke-linejoin="round"
                  />
                  <path d="M14 3.8V8h4.2" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" />
                </svg>
                <div class="selected-file__info">
                  <span class="selected-file__name" :title="selectedFileName">{{ selectedFileName }}</span>
                  <span class="selected-file__size">{{ formatBytes(selectedFile.size) }}</span>
                </div>
                <button
                  type="button"
                  class="text-button selected-file__remove"
                  :disabled="submitting"
                  :aria-label="'移除附件 ' + selectedFileName"
                  @click="removeFile"
                >
                  移除
                </button>
              </div>
            </div>

            <p class="form-privacy">
              隐私提示：线索与附件仅用于审核及数据改进，不会公开展示；请勿提交个人敏感信息或涉密、未授权材料。
              <a href="#clue-privacy">隐私说明</a>
            </p>

            <p v-if="submitSuccess" ref="successEl" class="form-message form-message--success" role="status" tabindex="-1">
              {{ submitSuccess }}
            </p>
            <div v-if="submitError" class="form-message form-message--error" role="alert">
              <p>{{ submitError }}</p>
              <p class="form-message__action">
                当前填写内容与已选附件已保留，可直接修改后重试；文本草稿会继续保存在当前标签页。
              </p>
            </div>

            <div class="form-actions">
              <button
                type="submit"
                class="btn-primary submit-button"
                :disabled="submitting"
                :aria-busy="submitting ? 'true' : 'false'"
              >
                <span v-if="submitting" class="spinner" aria-hidden="true"></span>
                {{ submitting ? '正在提交…' : '提交线索' }}
              </button>
              <p class="form-actions__hint">非登录失效的上传失败不会清空表单与已选附件，可直接重试；文本草稿仅存于当前标签页。</p>
            </div>
          </form>
        </section>

        <section class="panel history-panel" aria-labelledby="clue-history-title">
          <div class="panel-head">
            <div>
              <p class="panel-step">02 · 记录</p>
              <h2 id="clue-history-title">我的提交</h2>
            </div>
            <button
              type="button"
              class="btn-ghost"
              :disabled="historyRefreshing || historyChecking || historyStatus === 'loading'"
              @click="refreshHistory"
            >
              {{ historyRefreshing || historyChecking ? '刷新中…' : '刷新' }}
            </button>
          </div>
          <p class="panel-lede">仅显示你本人提交的线索；可查看审核状态与反馈、下载已上传的附件。</p>

          <div v-if="historyItems.length" class="filter-row" role="group" aria-label="按审核状态筛选">
            <button
              v-for="filter in STATUS_FILTERS"
              :key="filter.key"
              type="button"
              class="filter-chip"
              :class="{ 'is-active': statusFilter === filter.key }"
              :aria-pressed="statusFilter === filter.key ? 'true' : 'false'"
              @click="statusFilter = filter.key"
            >
              <span>{{ filter.label }}</span>
              <span class="filter-chip__count">{{ historyCounts[filter.key] }}</span>
            </button>
          </div>

          <div v-if="historyStatus === 'loading'" class="history-state" role="status" aria-live="polite">
            正在读取提交记录…
          </div>
          <div v-else-if="historyStatus === 'error'" class="history-state history-state--error" role="alert">
            <p>{{ historyError || '读取提交记录失败，请稍后重试。' }}</p>
            <div class="state-actions state-actions--center">
              <button type="button" class="btn-secondary" :disabled="historyChecking" @click="refreshHistory">重试</button>
            </div>
          </div>
          <template v-else>
            <p v-if="historyError" class="history-warning" role="alert">
              刷新失败：{{ historyError }}
              <button type="button" class="text-button" :disabled="historyChecking" @click="refreshHistory">重试</button>
            </p>

            <div v-if="!historyItems.length" class="empty-state">
              <svg class="empty-state__icon" viewBox="0 0 24 24" fill="none" aria-hidden="true" focusable="false">
                <path
                  d="M6.2 4.5h11.6a1.7 1.7 0 0 1 1.7 1.7v11.6a1.7 1.7 0 0 1-1.7 1.7H6.2a1.7 1.7 0 0 1-1.7-1.7V6.2a1.7 1.7 0 0 1 1.7-1.7Z"
                  stroke="currentColor"
                  stroke-width="1.4"
                />
                <path d="M8 9h8M8 12.5h8M8 16h5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" />
              </svg>
              <p class="empty-state__title">还没有提交记录</p>
              <p class="empty-state__hint">在左侧提交第一条线索后，可在这里查看审核状态、审核反馈与附件。</p>
            </div>
            <div v-else-if="!visibleHistory.length" class="empty-state">
              <p class="empty-state__title">当前筛选条件下暂无记录</p>
              <button type="button" class="text-button" @click="statusFilter = 'all'">查看全部提交</button>
            </div>
            <ul v-else class="history-list">
              <li
                v-for="item in visibleHistory"
                :key="item.id"
                class="history-card"
                :class="{ 'is-new': item.id === lastSubmittedId }"
              >
                <div class="history-card__head">
                  <span class="status-badge" :class="`status-badge--${item.status}`" :data-status="item.status">
                    {{ statusLabel(item.status) }}
                  </span>
                  <span class="clue-id" :title="'提交编号 ' + item.id">#{{ item.id }}</span>
                </div>
                <p class="clue-desc">{{ item.description }}</p>
                <p v-if="item.source" class="clue-source">
                  <span class="clue-key">来源</span>
                  <span class="clue-value">{{ item.source }}</span>
                </p>
                <div v-if="item.tags.length" class="meta-tags">
                  <span v-for="tag in item.tags" :key="tag.key" class="meta-tag">
                    <span class="meta-tag__label">{{ tag.label }}</span>
                    <span class="meta-tag__value">{{ tag.value }}</span>
                  </span>
                </div>

                <div v-if="item.file" class="clue-file">
                  <svg class="clue-file__icon" viewBox="0 0 24 24" fill="none" aria-hidden="true" focusable="false">
                    <path
                      d="M14 3.5H7.2A1.7 1.7 0 0 0 5.5 5.2v13.6a1.7 1.7 0 0 0 1.7 1.7h9.6a1.7 1.7 0 0 0 1.7-1.7V8l-4.5-4.5Z"
                      stroke="currentColor"
                      stroke-width="1.5"
                      stroke-linejoin="round"
                    />
                  </svg>
                  <div class="clue-file__info">
                    <span class="clue-file__name" :title="item.file.name">{{ item.file.name }}</span>
                    <span class="clue-file__size">{{ formatBytes(item.file.size) }}</span>
                  </div>
                  <a
                    v-if="item.fileUrl"
                    class="file-download"
                    :href="item.fileUrl"
                    :download="item.file.name"
                    :aria-label="'下载附件 ' + item.file.name"
                  >
                    下载附件
                  </a>
                </div>

                <div
                  v-if="item.reviewReason || item.status === 'rejected'"
                  class="review-feedback"
                  :class="`review-feedback--${item.status}`"
                >
                  <p class="review-feedback__title">{{ statusLabel(item.status) }} · 审核反馈</p>
                  <p v-if="item.reviewReason" class="review-feedback__text">{{ item.reviewReason }}</p>
                  <p v-else class="review-feedback__text review-feedback__text--empty">审核未通过，未提供补充原因。</p>
                </div>

                <div class="history-card__foot">
                  <span class="clue-time">
                    提交于
                    <time v-if="item.createdAt" :datetime="item.createdAt">{{ formatDate(item.createdAt) }}</time>
                    <span v-else>—</span>
                  </span>
                </div>
              </li>
            </ul>
          </template>
        </section>
      </div>
    </div>
  </article>
</template>

<style scoped>
.clues-page {
  max-width: 1180px;
  padding-top: 34px;
  padding-bottom: 68px;
}

/* ---------- 页头与隐私说明 ---------- */

.clues-head {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(320px, 380px);
  align-items: end;
  gap: 24px 36px;
  padding-bottom: 24px;
  border-bottom: 1px solid var(--line);
}

.eyebrow {
  margin: 0 0 10px;
  color: var(--teal-deep);
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.18em;
}

.clues-head h1 {
  font-size: clamp(30px, 3.8vw, 42px);
  line-height: 1.18;
  letter-spacing: -0.01em;
}

.lede {
  max-width: 680px;
  margin-top: 12px;
  color: var(--ink-soft);
  font-size: 15.5px;
  line-height: 1.8;
}

.head-note {
  margin-top: 10px;
  color: var(--ink-muted);
  font-size: 13px;
  line-height: 1.65;
}

.head-map-link {
  margin-left: 6px;
  white-space: nowrap;
}

.privacy-card {
  min-width: 0;
  padding: 18px 20px;
  border: 1px solid var(--line);
  border-left: 3px solid var(--teal);
  border-radius: var(--radius-card);
  background: linear-gradient(180deg, rgba(255, 255, 255, 0.92), rgba(246, 251, 250, 0.9));
  box-shadow: 0 6px 22px rgba(20, 47, 64, 0.04);
}

.privacy-card__head {
  display: flex;
  align-items: flex-start;
  gap: 10px;
}

.privacy-card__icon {
  flex: none;
  width: 19px;
  height: 19px;
  margin-top: 2px;
  color: var(--teal-deep);
}

.privacy-card__eyebrow {
  margin: 0;
  color: var(--teal-deep);
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: 0.16em;
}

.privacy-card h2 {
  margin-top: 3px;
  font-size: 16px;
  line-height: 1.42;
}

.privacy-list {
  margin: 10px 0 0;
  padding-left: 18px;
  color: var(--ink-soft);
  font-size: 12.5px;
  line-height: 1.7;
}

.privacy-list li {
  margin: 4px 0;
}

.privacy-list li::marker {
  color: var(--teal);
}

.privacy-card__foot {
  margin-top: 10px;
  color: var(--ink-muted);
  font-size: 11.5px;
  line-height: 1.6;
}

/* ---------- 状态 / 登录引导 ---------- */

.state-card {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 24px;
  padding: 24px 26px;
  border: 1px dashed var(--line-strong);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.6);
  color: var(--ink-soft);
  font-size: 14px;
}

.state-card--error,
.state-card--warn {
  display: block;
  border-style: solid;
  color: var(--ink);
}

.state-card--error {
  border-color: #d8a29c;
  background: rgba(180, 84, 75, 0.045);
}

.state-card--warn {
  border-color: #e2c98e;
  background: rgba(180, 140, 60, 0.06);
}

.state-card--error h2,
.state-card--warn h2 {
  font-size: 19px;
}

.state-card--error p,
.state-card--warn p {
  margin-top: 6px;
  color: var(--ink-soft);
  font-size: 14px;
  line-height: 1.7;
}

.state-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px 16px;
  margin-top: 14px;
}

.state-actions--center {
  justify-content: center;
  margin-top: 0;
}

.state-dot {
  flex: none;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--teal);
  animation: clues-pulse 1.4s ease-in-out infinite;
}

@keyframes clues-pulse {
  0%,
  100% {
    opacity: 0.35;
    transform: scale(0.85);
  }
  50% {
    opacity: 1;
    transform: scale(1);
  }
}

.login-gate {
  max-width: 660px;
  margin: 26px auto 0;
  padding: 30px 34px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--paper-raised);
  box-shadow: var(--shadow-soft);
  text-align: center;
}

.login-gate h2 {
  font-size: clamp(22px, 2.6vw, 27px);
  line-height: 1.32;
}

.login-gate__lede {
  max-width: 520px;
  margin: 10px auto 0;
  color: var(--ink-soft);
  font-size: 14.5px;
  line-height: 1.8;
}

.login-gate__notice {
  max-width: 520px;
  margin: 12px auto 0;
  padding: 9px 12px;
  border: 1px solid #e3b5b0;
  border-radius: var(--radius-sm);
  background: #fdf4f2;
  color: #8e2f27;
  font-size: 13px;
  line-height: 1.65;
}

.login-gate__providers {
  margin-top: 12px;
  color: var(--ink-muted);
  font-size: 13px;
}

.login-gate__cta {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 190px;
  margin-top: 18px;
  text-decoration: none;
}

.login-gate__return {
  margin-top: 12px;
  color: var(--ink-muted);
  font-size: 12.5px;
  line-height: 1.65;
}

/* ---------- 通用按钮 ---------- */

.btn-primary,
.btn-secondary,
.btn-ghost,
.btn-file {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 44px;
  padding: 0 20px;
  border-radius: var(--radius-control);
  font: inherit;
  font-size: 14.5px;
  font-weight: 600;
  line-height: 1.2;
  cursor: pointer;
  text-decoration: none;
  transition: background-color 0.16s ease, border-color 0.16s ease, color 0.16s ease, box-shadow 0.16s ease;
}

.btn-primary {
  border: 1px solid var(--teal-deep);
  background: var(--teal);
  color: #fff;
  box-shadow: 0 8px 18px rgba(8, 127, 120, 0.18);
}

.btn-primary:hover {
  background: var(--teal-deep);
  color: #fff;
}

.btn-primary:disabled {
  opacity: 0.62;
  cursor: not-allowed;
  box-shadow: none;
}

.btn-secondary {
  border: 1px solid var(--line-strong);
  background: #fff;
  color: var(--ink);
}

.btn-secondary:hover {
  border-color: var(--teal);
  background: rgba(8, 127, 120, 0.05);
  color: var(--teal-deep);
}

.btn-ghost {
  min-height: 38px;
  padding: 0 14px;
  border: 1px solid var(--line-strong);
  background: transparent;
  color: var(--ink-soft);
  font-size: 13px;
}

.btn-ghost:hover {
  border-color: var(--teal);
  background: rgba(8, 127, 120, 0.05);
  color: var(--teal-deep);
}

.btn-ghost:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.btn-file {
  flex: none;
  min-height: 40px;
  padding: 0 16px;
  border: 1px solid var(--line-strong);
  background: #fff;
  color: var(--ink);
  font-size: 13.5px;
}

.btn-file:hover {
  border-color: var(--teal);
  background: rgba(8, 127, 120, 0.05);
  color: var(--teal-deep);
}

.btn-file:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.text-button {
  padding: 4px 6px;
  border: 0;
  border-radius: var(--radius-xs);
  background: transparent;
  color: var(--teal-deep);
  font: inherit;
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.5;
  cursor: pointer;
  text-decoration: underline;
  text-underline-offset: 3px;
}

.text-button:hover {
  background: rgba(8, 127, 120, 0.06);
  color: var(--teal);
}

.text-button:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.text-link {
  font-size: 13.5px;
  font-weight: 600;
}

/* ---------- 登录后的工作区 ---------- */

.clues-workspace {
  margin-top: 22px;
}

.account-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 18px;
  margin-bottom: 18px;
  padding: 10px 16px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.62);
}

.account-bar__who {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.account-bar__who p {
  font-size: 13.5px;
  color: var(--ink-soft);
  overflow-wrap: anywhere;
}

.account-bar__who strong {
  color: var(--ink);
  font-weight: 600;
}

.avatar {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  width: 28px;
  height: 28px;
  border-radius: 50%;
  background: rgba(8, 127, 120, 0.12);
  color: var(--teal-deep);
  font-size: 12px;
  font-weight: 700;
}

.account-bar__hint {
  color: var(--ink-muted);
  font-size: 12px;
}

.clues-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.08fr) minmax(0, 0.92fr);
  align-items: start;
  gap: 24px;
}

.panel {
  min-width: 0;
  padding: 24px 24px 26px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--paper-raised);
  box-shadow: 0 10px 30px rgba(20, 47, 64, 0.05);
}

.panel-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 14px;
}

.panel-step {
  margin: 0 0 4px;
  color: var(--teal-deep);
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: 0.16em;
}

.panel-head h2 {
  font-size: 22px;
  line-height: 1.3;
}

.panel-lede {
  margin-top: 8px;
  color: var(--ink-soft);
  font-size: 13.5px;
  line-height: 1.75;
}

/* ---------- 表单 ---------- */

.clue-form {
  display: flex;
  flex-direction: column;
  gap: 18px;
  margin-top: 18px;
}

.field {
  min-width: 0;
}

.field-label {
  display: block;
  margin: 0 0 6px;
  color: var(--ink);
  font-size: 13.5px;
  font-weight: 600;
  line-height: 1.5;
}

.required {
  margin-left: 2px;
  color: #a84238;
}

.optional {
  margin-left: 4px;
  color: var(--ink-muted);
  font-size: 11.5px;
  font-weight: 500;
}

.control {
  width: 100%;
  min-height: 44px;
  padding: 10px 12px;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-control);
  background: #fff;
  color: var(--ink);
  font: inherit;
  font-size: 14.5px;
  line-height: 1.55;
  transition: border-color 0.16s ease, box-shadow 0.16s ease;
}

.control::placeholder {
  color: #87959c;
}

.control:hover:not(:disabled) {
  border-color: #b7ad9a;
}

.control:focus {
  border-color: var(--teal);
}

.control:disabled {
  background: #f6f5f1;
  color: var(--ink-muted);
  cursor: not-allowed;
}

.control[aria-invalid="true"] {
  border-color: #b4544b;
  background: #fffdfc;
}

.textarea {
  min-height: 142px;
  resize: vertical;
}

.field-foot {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px 16px;
  margin-top: 6px;
}

.field-help {
  margin: 0;
  color: var(--ink-muted);
  font-size: 12px;
  line-height: 1.65;
}

.char-count {
  flex: none;
  color: var(--ink-muted);
  font-size: 11.5px;
  line-height: 1.65;
  white-space: nowrap;
}

.field-error {
  margin: 6px 0 0;
  color: #9f342c;
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.55;
}

/* 地图链接关联提示 */

.linked-banner {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px 16px;
  padding: 12px 14px;
  border: 1px solid rgba(8, 127, 120, 0.28);
  border-radius: var(--radius-sm);
  background: rgba(8, 127, 120, 0.045);
}

.linked-banner__body {
  min-width: 0;
}

.linked-banner__title {
  display: flex;
  align-items: center;
  gap: 7px;
  color: var(--teal-deep);
  font-size: 12.5px;
  font-weight: 700;
  line-height: 1.5;
}

.linked-dot {
  flex: none;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--teal);
}

.linked-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}

.linked-chip {
  display: inline-flex;
  align-items: baseline;
  gap: 4px;
  max-width: 100%;
  padding: 3px 8px;
  border: 1px solid rgba(8, 127, 120, 0.18);
  border-radius: var(--radius-xs);
  background: rgba(255, 255, 255, 0.72);
  color: var(--ink);
  font-size: 12px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.linked-chip__label {
  color: var(--ink-muted);
  font-size: 11px;
}

/* 关联要素字段 */

.assoc-fieldset {
  min-width: 0;
  margin: 0;
  padding: 14px 14px 15px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: #fcfbf8;
}

.assoc-fieldset legend {
  margin-left: -4px;
  padding: 0 6px;
  color: var(--ink);
  font-size: 13.5px;
  font-weight: 600;
}

.assoc-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 13px 14px;
  margin-top: 11px;
}

.field--wide {
  grid-column: 1 / -1;
}

/* 附件拖放与选择 */

.file-field {
  margin-top: 2px;
}

.dropzone {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px 14px;
  padding: 18px;
  border: 1.5px dashed var(--line-strong);
  border-radius: var(--radius-md);
  background: linear-gradient(180deg, #fff, #fbfaf7);
  transition: border-color 0.16s ease, background-color 0.16s ease, box-shadow 0.16s ease;
}

.dropzone.is-dragging {
  border-color: var(--teal);
  background: rgba(8, 127, 120, 0.07);
  box-shadow: 0 0 0 3px rgba(8, 127, 120, 0.12);
}

.dropzone.has-file {
  border-style: solid;
  border-color: rgba(8, 127, 120, 0.35);
  background: rgba(8, 127, 120, 0.03);
}

.dropzone__icon {
  flex: none;
  width: 28px;
  height: 28px;
  color: var(--teal-deep);
}

.dropzone__copy {
  flex: 1 1 150px;
  min-width: 0;
}

.dropzone__title {
  color: var(--ink);
  font-size: 14px;
  font-weight: 600;
  line-height: 1.5;
}

.dropzone__hint {
  margin-top: 2px;
  color: var(--ink-muted);
  font-size: 12px;
  line-height: 1.55;
}

.selected-file {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 10px;
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: #fff;
}

.selected-file__icon {
  flex: none;
  width: 22px;
  height: 22px;
  color: var(--teal-deep);
}

.selected-file__info {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
}

.selected-file__name {
  overflow: hidden;
  color: var(--ink);
  font-size: 13.5px;
  font-weight: 600;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.selected-file__size {
  color: var(--ink-muted);
  font-size: 11.5px;
}

.selected-file__remove {
  flex: none;
  color: #9f342c;
}

/* 提示、反馈与提交 */

.form-privacy {
  margin: 0;
  padding: 10px 12px;
  border-left: 2px solid var(--teal);
  background: rgba(8, 127, 120, 0.035);
  color: var(--ink-soft);
  font-size: 12px;
  line-height: 1.7;
}

.form-privacy a {
  font-weight: 600;
}

.form-message {
  margin: 0;
  padding: 12px 14px;
  border-radius: var(--radius-sm);
  font-size: 13.5px;
  line-height: 1.7;
  overflow-wrap: anywhere;
}

.form-message--success {
  border: 1px solid rgba(8, 127, 120, 0.32);
  background: rgba(8, 127, 120, 0.06);
  color: var(--teal-deep);
  font-weight: 600;
}

.form-message--error {
  border: 1px solid #e3b5b0;
  background: #fdf4f2;
  color: #8e2f27;
}

.form-message--error > p:first-child {
  font-weight: 600;
}

.form-message__action {
  margin: 6px 0 0;
  color: var(--ink-soft);
  font-weight: 400;
}

.form-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px 16px;
  padding-top: 2px;
}

.submit-button {
  min-width: 144px;
}

.spinner {
  width: 14px;
  height: 14px;
  border: 2px solid rgba(255, 255, 255, 0.45);
  border-top-color: #fff;
  border-radius: 50%;
  animation: clues-spin 0.8s linear infinite;
}

@keyframes clues-spin {
  to {
    transform: rotate(360deg);
  }
}

.form-actions__hint {
  flex: 1 1 200px;
  margin: 0;
  color: var(--ink-muted);
  font-size: 12px;
  line-height: 1.65;
}

/* ---------- 我的提交 ---------- */

.filter-row {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  margin-top: 14px;
}

.filter-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: 36px;
  padding: 0 11px;
  border: 1px solid var(--line);
  border-radius: var(--radius-pill);
  background: #fff;
  color: var(--ink-soft);
  font: inherit;
  font-size: 12.5px;
  line-height: 1;
  cursor: pointer;
  transition: border-color 0.16s ease, background-color 0.16s ease, color 0.16s ease;
}

.filter-chip:hover {
  border-color: var(--teal);
  color: var(--teal-deep);
}

.filter-chip.is-active {
  border-color: var(--teal);
  background: rgba(8, 127, 120, 0.08);
  color: var(--teal-deep);
  font-weight: 600;
}

.filter-chip__count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 18px;
  height: 18px;
  padding: 0 5px;
  border-radius: var(--radius-pill);
  background: rgba(20, 47, 64, 0.07);
  color: var(--ink-soft);
  font-size: 11px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.filter-chip.is-active .filter-chip__count {
  background: var(--teal);
  color: #fff;
}

.history-state {
  margin-top: 16px;
  padding: 20px 16px;
  border: 1px dashed var(--line-strong);
  border-radius: var(--radius-sm);
  color: var(--ink-soft);
  font-size: 13.5px;
  text-align: center;
}

.history-state--error {
  border-style: solid;
  border-color: #e3b5b0;
  background: #fdf4f2;
  color: #8e2f27;
}

.history-state--error p {
  margin-bottom: 12px;
}

.history-warning {
  margin: 14px 0 0;
  padding: 9px 12px;
  border: 1px solid #f0d7a3;
  border-radius: var(--radius-sm);
  background: #fffaf0;
  color: #7a5300;
  font-size: 12.5px;
  line-height: 1.65;
}

.empty-state {
  margin-top: 16px;
  padding: 30px 18px;
  border: 1px dashed var(--line-strong);
  border-radius: var(--radius-md);
  background: rgba(250, 249, 245, 0.6);
  text-align: center;
}

.empty-state__icon {
  width: 38px;
  height: 38px;
  margin: 0 auto 10px;
  color: #8fa5a6;
}

.empty-state__title {
  color: var(--ink);
  font-size: 14.5px;
  font-weight: 600;
}

.empty-state__hint {
  max-width: 330px;
  margin: 6px auto 0;
  color: var(--ink-muted);
  font-size: 12.5px;
  line-height: 1.7;
}

.empty-state .text-button {
  margin-top: 10px;
}

.history-list {
  display: grid;
  gap: 12px;
  margin: 16px 0 0;
  padding: 0;
  list-style: none;
}

.history-card {
  min-width: 0;
  padding: 16px 16px 14px;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: #fefdfb;
  transition: border-color 0.16s ease, box-shadow 0.16s ease;
}

.history-card:hover {
  border-color: #cfdcd6;
  box-shadow: 0 6px 18px rgba(20, 47, 64, 0.045);
}

.history-card.is-new {
  border-color: rgba(8, 127, 120, 0.45);
  box-shadow: 0 0 0 2px rgba(8, 127, 120, 0.08);
}

.history-card__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px 10px;
}

.status-badge {
  display: inline-flex;
  align-items: center;
  min-height: 24px;
  padding: 2px 9px;
  border: 1px solid transparent;
  border-radius: var(--radius-pill);
  font-size: 11.5px;
  font-weight: 700;
  letter-spacing: 0.03em;
  line-height: 1.4;
  white-space: nowrap;
}

.status-badge--pending {
  border-color: #ecd39c;
  background: #fff8e8;
  color: #7d5600;
}

.status-badge--accepted {
  border-color: #b7ded9;
  background: #eaf7f5;
  color: #05635e;
}

.status-badge--rejected {
  border-color: #ecc1bc;
  background: #fdf1ef;
  color: #963229;
}

.status-badge--unknown {
  border-color: var(--line);
  background: #f4f2ed;
  color: var(--ink-muted);
}

.clue-id {
  max-width: 190px;
  overflow: hidden;
  color: var(--ink-muted);
  font-family: var(--font-mono);
  font-size: 10.5px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.clue-desc {
  margin-top: 10px;
  color: var(--ink);
  font-size: 14px;
  line-height: 1.75;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.clue-source {
  display: flex;
  gap: 7px;
  margin-top: 8px;
  color: var(--ink-soft);
  font-size: 12.5px;
  line-height: 1.65;
  overflow-wrap: anywhere;
}

.clue-key {
  flex: none;
  color: var(--ink-muted);
  font-size: 11.5px;
}

.clue-value {
  min-width: 0;
}

.meta-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 10px;
}

.meta-tag {
  display: inline-flex;
  align-items: baseline;
  gap: 4px;
  max-width: 100%;
  padding: 3px 8px;
  border: 1px solid var(--line);
  border-radius: var(--radius-xs);
  background: #fff;
  color: var(--ink-soft);
  font-size: 11.5px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.meta-tag__label {
  color: var(--ink-muted);
  font-size: 10.5px;
}

.clue-file {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 11px;
  padding: 9px 11px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: #fff;
}

.clue-file__icon {
  flex: none;
  width: 20px;
  height: 20px;
  color: var(--teal-deep);
}

.clue-file__info {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
}

.clue-file__name {
  overflow: hidden;
  color: var(--ink);
  font-size: 12.5px;
  font-weight: 600;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.clue-file__size {
  color: var(--ink-muted);
  font-size: 11px;
}

.file-download {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  min-height: 36px;
  padding: 0 12px;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-control);
  background: #fff;
  color: var(--teal-deep);
  font-size: 12.5px;
  font-weight: 600;
  text-decoration: none;
}

.file-download:hover {
  border-color: var(--teal);
  background: rgba(8, 127, 120, 0.06);
}

.review-feedback {
  margin-top: 11px;
  padding: 10px 12px;
  border-left: 3px solid var(--line-strong);
  border-radius: 0 var(--radius-sm) var(--radius-sm) 0;
  background: #f8f7f3;
}

.review-feedback--accepted {
  border-left-color: #0b8f86;
  background: rgba(8, 127, 120, 0.055);
}

.review-feedback--rejected {
  border-left-color: #b4544b;
  background: rgba(180, 84, 75, 0.055);
}

.review-feedback__title {
  color: var(--ink);
  font-size: 12px;
  font-weight: 700;
}

.review-feedback__text {
  margin-top: 4px;
  color: var(--ink-soft);
  font-size: 12.5px;
  line-height: 1.7;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.review-feedback__text--empty {
  color: var(--ink-muted);
}

.history-card__foot {
  display: flex;
  justify-content: space-between;
  gap: 8px 12px;
  margin-top: 11px;
  padding-top: 9px;
  border-top: 1px solid var(--line);
}

.clue-time {
  color: var(--ink-muted);
  font-size: 11.5px;
  line-height: 1.5;
}

.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  margin: -1px;
  padding: 0;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

/* ---------- 响应式 ---------- */

@media (max-width: 1020px) {
  .clues-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}

@media (max-width: 900px) {
  .clues-head {
    grid-template-columns: minmax(0, 1fr);
    align-items: start;
  }
}

@media (max-width: 720px) {
  .clues-page {
    padding-top: 24px;
    padding-bottom: 48px;
  }

  .panel {
    padding: 18px 16px 20px;
  }

  .login-gate {
    padding: 24px 18px;
  }

  .assoc-grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .field--wide {
    grid-column: auto;
  }

  .control {
    min-height: 46px;
    font-size: 16px;
  }

  .btn-primary,
  .btn-secondary,
  .btn-ghost,
  .btn-file {
    min-height: 46px;
    font-size: 15px;
  }

  .btn-ghost {
    min-height: 44px;
  }

  .text-button {
    min-height: 40px;
    padding: 6px 8px;
    font-size: 13px;
  }

  .filter-chip {
    min-height: 44px;
  }

  .file-download {
    min-height: 44px;
    padding: 0 14px;
  }

  .dropzone {
    padding: 15px 14px;
  }

  .form-actions {
    align-items: stretch;
  }

  .submit-button {
    width: 100%;
  }
}

@media (max-width: 520px) {
  .btn-file {
    flex: 1 1 100%;
  }

  .filter-chip {
    flex: 1 1 calc(50% - 4px);
    justify-content: center;
  }

  .history-card {
    padding: 14px 13px 12px;
  }

  .clue-file {
    flex-wrap: wrap;
  }

  .file-download {
    width: 100%;
  }

  .clue-id {
    max-width: 140px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .state-dot,
  .spinner {
    animation: none;
  }

  .btn-primary,
  .btn-secondary,
  .btn-ghost,
  .btn-file,
  .text-button,
  .control,
  .dropzone,
  .history-card,
  .filter-chip {
    transition: none;
  }
}
</style>
