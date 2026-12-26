<script setup>
/*
 * 提案审核面板：分页列表 + 详情 + 审核决定。
 *
 * 数据流：
 *   GET /api/admin/contributions?status=&limit=&cursor=  -> 列表（nextCursor 分页）
 *   GET /api/admin/contributions/:id                     -> 详情（item / advices / decisions）
 *   POST /api/admin/contributions/:id/decision           -> { decision, version, reason }
 *
 * 交互约束：
 *   - 通过 / 驳回 / 撤回都必须填写理由（1–1000 字），前端即时校验并给出提示。
 *   - 版本号以详情返回的 item.version 为准，操作成功后重新拉取详情与列表，避免脏状态。
 *   - 409 冲突保留当前填写内容，提示并重新拉取最新版本；不自动重放决定。
 *   - 401/403 立刻上报父级清除授权码（本组件不保留任何凭证副本）。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import UiButton from '../components/ui/UiButton.vue'
import UiSelect from '../components/ui/UiSelect.vue'
import UiState from '../components/ui/UiState.vue'
import UiTag from '../components/ui/UiTag.vue'
import ModerationValueView from './ModerationValueView.vue'
import ModerationGeometryCompare from './ModerationGeometryCompare.vue'
import {
  AdminApiError,
  AdminAuthError,
  CONTRIBUTION_ENDPOINT,
  adminRequest,
  getContributionContact,
  listContributions,
  parseContributionDetail,
  submitDecision
} from './moderationApi.js'
import {
  adviceLabel,
  adviceTone,
  baselineComparison,
  buildTextDiff,
  clipPlain,
  confidenceText,
  contributionStatusHint,
  contributionStatusLabel,
  contributionStatusTone,
  decisionLabel,
  decisionTone,
  fieldText,
  formatCount,
  kindLabel,
  maskEmail,
  originLabel,
  targetSummary,
  timeValue
} from './moderationFormat.js'
import { formatDateTime, stringifyBounded } from './format.js'

const props = defineProps({
  token: { type: String, required: true }
})

const emit = defineEmits(['auth-failure', 'notice'])

const STATUS_OPTIONS = Object.freeze([
  { value: 'all', label: '全部' },
  { value: 'pending', label: '待审' },
  { value: 'advised', label: '机器已建议' },
  { value: 'approved', label: '已批准' },
  { value: 'rejected', label: '已驳回' }
])

const LIMIT = 20
const REASON_MAX = 1000

/* ---------- 列表 ---------- */
const KIND_OPTIONS = Object.freeze([
  { value: '', label: '全部类型' },
  { value: 'attribute', label: '属性提案' },
  { value: 'geometry', label: '几何提案' },
  { value: 'topology', label: '拓扑提案' },
  { value: 'message', label: '留言类' }
])
const status = ref('all')
const kindFilter = ref('')
const items = ref([])
const listState = ref('loading') // loading | ready | error | empty
const listError = ref('')
const listErrorKind = ref('')
const nextCursor = ref('')
const loadingMore = ref(false)
const moreError = ref('')

/* ---------- 详情 ---------- */
const selectedId = ref('')
const detail = reactive({
  item: null,
  advices: [],
  decisions: [],
  contactStatus: 'unknown'
})
const detailState = ref('idle') // idle | loading | ready | error
const detailError = ref('')
const detailErrorKind = ref('')

/* ---------- 联系方式（按需、审计读取） ---------- */
const contact = ref(null) // { username, email } | null
const contactLoading = ref(false)
const contactError = ref('')
const contactShown = ref(false)

/* ---------- 决定 ---------- */
const reasonDraft = ref('')
const reasonError = ref('')
const pendingDecision = ref('') // 当前已展开的操作
const submitting = ref(false)
const actionError = ref('')
const actionErrorKind = ref('')
const conflictNotice = ref('')
const decisionNotice = ref('')
const reasonInput = ref(null)
const detailColRef = ref(null)

let mounted = false
let listSeq = 0
let detailSeq = 0
let listController = null
let detailController = null
let actionController = null

function abortAll() {
  listController?.abort()
  detailController?.abort()
  actionController?.abort()
  listController = null
  detailController = null
  actionController = null
  listSeq++
  detailSeq++
  loadingMore.value = false
  submitting.value = false
}

onBeforeUnmount(() => {
  mounted = false
  abortAll()
  // 明确丢弃页面持有的数据副本。
  items.value = []
  detail.item = null
  detail.advices = []
  detail.decisions = []
  reasonDraft.value = ''
})

function isAuthError(error) {
  return error instanceof AdminAuthError
    || (error instanceof AdminApiError && error.kind === 'auth')
}

function failAuth(error) {
  emit('auth-failure', error)
}

/* ---------- 列表加载 ---------- */

function resetDetail({ clearDraft = true } = {}) {
  detailSeq++
  detailController?.abort()
  detail.item = null
  detail.advices = []
  detail.decisions = []
  detail.contactStatus = 'unknown'
  detailState.value = 'idle'
  detailError.value = ''
  detailErrorKind.value = ''
  selectedId.value = ''
  if (clearDraft) reasonDraft.value = ''
  reasonError.value = ''
  pendingDecision.value = ''
  actionError.value = ''
  actionErrorKind.value = ''
  conflictNotice.value = ''
  decisionNotice.value = ''
  clearContact()
}

function clearContact() {
  contact.value = null
  contactError.value = ''
  contactLoading.value = false
  contactShown.value = false
}

async function loadList({ cursor = '', append = false } = {}) {
  listController?.abort()
  const controller = new AbortController()
  listController = controller
  const seq = ++listSeq
  if (append) loadingMore.value = true
  else {
    listState.value = 'loading'
    listError.value = ''
    listErrorKind.value = ''
  }
  moreError.value = ''
  try {
    const result = await listContributions({
      token: props.token,
      // 服务端缺省 status 等价于 pending；“全部”必须显式发送 status=all。
      status: status.value === 'all' ? 'all' : status.value,
      kind: kindFilter.value,
      limit: LIMIT,
      cursor,
      signal: controller.signal
    })
    if (!mounted || seq !== listSeq) return
    if (append) {
      const seen = new Set(items.value.map((it) => it.id))
      const merged = items.value.slice()
      for (const item of result.items) if (!seen.has(item.id)) merged.push(item)
      items.value = merged
    } else {
      items.value = result.items
      // 刷新列表时若当前选中项仍在，保留详情与焦点；否则清空重新选择。
      // 保留理由草稿：冲突后条目可能暂时/永久离开当前筛选，输入不应被静默丢弃。
      const keep = selectedId.value && result.items.some((it) => it.id === selectedId.value)
      if (!keep) resetDetail({ clearDraft: false })
    }
    nextCursor.value = result.nextCursor || ''
    if (!items.value.length) {
      listState.value = 'empty'
    } else {
      listState.value = 'ready'
      if (!selectedId.value) {
        // 首次加载默认选中第一项，键盘用户可直接进入详情。
        openItem(items.value[0].id)
      }
    }
  } catch (error) {
    if (!mounted || seq !== listSeq) return
    if (error && error.name === 'AbortError') return
    if (isAuthError(error)) {
      failAuth(error)
      return
    }
    const message = (error instanceof Error && error.message) || '读取提案列表失败，请稍后重试。'
    if (append) {
      // 加载更多失败：保留已加载内容，只在列表底部提示并允许重试。
      moreError.value = message
      return
    }
    listState.value = 'error'
    listErrorKind.value = error instanceof AdminApiError ? error.kind : 'unknown'
    listError.value = message
  } finally {
    if (seq === listSeq) loadingMore.value = false
  }
}

function changeStatus(value) {
  if (status.value === value) return
  status.value = value
  items.value = []
  nextCursor.value = ''
  moreError.value = ''
  resetDetail()
  loadList()
}

function changeKind(value) {
  const next = typeof value === 'string' ? value : ''
  if (kindFilter.value === next) return
  kindFilter.value = next
  items.value = []
  nextCursor.value = ''
  moreError.value = ''
  resetDetail()
  loadList()
}

function loadMore() {
  if (!nextCursor.value || loadingMore.value) return
  loadList({ cursor: nextCursor.value, append: true })
}

/* ---------- 详情加载 ---------- */

async function openItem(id, { preserveDraft = false } = {}) {
  if (!id) return
  if (detailState.value === 'loading' && selectedId.value === id) return
  detailController?.abort()
  const controller = new AbortController()
  detailController = controller
  const seq = ++detailSeq
  const switching = selectedId.value !== id
  selectedId.value = id
  detailState.value = 'loading'
  detailError.value = ''
  detailErrorKind.value = ''
  if (!preserveDraft) {
    pendingDecision.value = ''
    actionError.value = ''
    actionErrorKind.value = ''
    conflictNotice.value = ''
  }
  if (switching) {
    // 切换到另一条提案时丢弃上一条的理由草稿，避免错填到别的条目。
    reasonDraft.value = ''
    reasonError.value = ''
    decisionNotice.value = ''
  }
  clearContact()
  try {
    // id 来自归一化列表或详情。沿用请求层，在此保留详情响应中的完整要素编号。
    const { data } = await adminRequest(`${CONTRIBUTION_ENDPOINT}/${encodeURIComponent(id)}`, {
      token: props.token,
      signal: controller.signal
    })
    if (!mounted || seq !== detailSeq) return
    const result = parseContributionDetail(data)
    if (!result.item) {
      detailState.value = 'error'
      detailErrorKind.value = 'invalid'
      detailError.value = '该提案详情缺失，请刷新列表后重试。'
      return
    }
    const featureId = data.item?.target?.featureId
    if (result.item.target && typeof featureId === 'string') {
      result.item.target.featureId = clipPlain(featureId, 128)
    }
    detail.item = result.item
    detail.advices = result.advices
    detail.decisions = result.decisions
    detail.contactStatus = result.contactStatus
    detailState.value = 'ready'
  } catch (error) {
    if (!mounted || seq !== detailSeq) return
    if (error && error.name === 'AbortError') return
    if (isAuthError(error)) {
      failAuth(error)
      return
    }
    detailState.value = 'error'
    detailErrorKind.value = error instanceof AdminApiError ? error.kind : 'unknown'
    detailError.value = (error instanceof Error && error.message) || '读取提案详情失败，请稍后重试。'
  }
}

/* ---------- 联系方式（按需读取，服务端审计） ---------- */

async function revealContact() {
  if (!detail.item || contactLoading.value) return
  contactLoading.value = true
  contactError.value = ''
  try {
    const result = await getContributionContact({ token: props.token, id: detail.item.id })
    if (!mounted) return
    contact.value = result.contact || null
    detail.contactStatus = result.contactStatus
    contactShown.value = true
  } catch (error) {
    if (!mounted) return
    if (isAuthError(error)) {
      failAuth(error)
      return
    }
    contactError.value = (error instanceof Error && error.message) || '读取联系方式失败，请稍后重试。'
  } finally {
    if (mounted) contactLoading.value = false
  }
}

/* ---------- 决定 ---------- */

const statusTabs = computed(() =>
  STATUS_OPTIONS.map((opt) => ({
    ...opt,
    // 只做视觉分组计数（当前已载入项），不臆造全量统计。
    count: opt.value === 'all' ? items.value.length : items.value.filter((it) => it.status === opt.value).length
  }))
)

const itemStatusLabel = computed(() => contributionStatusLabel(detail.item?.status))
const itemStatusTone = computed(() => contributionStatusTone(detail.item?.status))
const itemStatusHint = computed(() => contributionStatusHint(detail.item?.status))

// 服务端合法转移：pending/advised 可 approve|reject；approved/rejected 可 revert。
const canApprove = computed(() => detail.item && ['pending', 'advised'].includes(detail.item.status))
const canReject = computed(() => detail.item && ['pending', 'advised'].includes(detail.item.status))
const canRevert = computed(() => detail.item && ['approved', 'rejected'].includes(detail.item.status))

const maskedContactEmail = computed(() => (contact.value ? maskEmail(contact.value.email) : ''))

const actionLabels = Object.freeze({
  approve: { label: '通过', variant: 'primary', hint: '通过会记录管理员决定；不会直接发布数据。' },
  reject: { label: '驳回', variant: 'danger', hint: '驳回会保留提案与理由，不影响原数据。' },
  revert: { label: '撤回决定', variant: 'ghost', hint: '撤回把提案退回待审状态，需要重新评估。' }
})

const baseline = computed(() => baselineComparison(detail.item?.baseline))
const baselineJson = computed(() => baseline.value.metadata
  ? stringifyBounded(baseline.value.metadata, 2400)
  : null)

const textDiff = computed(() => {
  const before = baseline.value.before
  const after = detail.item?.newValue
  if (before.kind !== 'text' || after?.kind !== 'text') return null
  return buildTextDiff(before.text, after.text)
})

const geometryField = computed(() => {
  const item = detail.item
  if (!item) return false
  const field = String(item.field || '').toLowerCase()
  if (['geometry', 'geom', 'shape'].includes(field)) return true
  const geometryType = /^(Point|MultiPoint|LineString|MultiLineString|Polygon|MultiPolygon|GeometryCollection|Feature|FeatureCollection)$/
  return [baseline.value.before, item.newValue].some((value) => {
    const type = value?.value?.type
    return typeof type === 'string' && geometryType.test(type)
  })
})

const evidenceRows = computed(() => {
  const item = detail.item
  return item ? item.evidence : []
})

const timeline = computed(() => {
  const entries = []
  for (const d of detail.decisions) {
    entries.push({
      key: `d-${d.createdAt}-${d.decision}-${String(d.reason || '').slice(0, 8)}`,
      type: 'decision',
      at: timeValue(d.createdAt),
      time: d.createdAt,
      decision: d.decision,
      label: decisionLabel(d.decision),
      tone: decisionTone(d.decision),
      reason: d.reason,
      from: d.previousStatus,
      to: d.newStatus,
      version: d.expectedVersion
    })
  }
  for (const a of detail.advices) {
    entries.push({
      key: `a-${a.createdAt}-${a.advice}`,
      type: 'advice',
      at: timeValue(a.createdAt),
      time: a.createdAt,
      advice: a.advice,
      label: adviceLabel(a.advice),
      tone: adviceTone(a.advice),
      rationale: a.rationale,
      confidence: a.confidence,
      agentLabel: a.agentLabel,
      evidence: a.evidence
    })
  }
  // 时间线只读：按时间从旧到新排列，同时间决定优先于机器意见。
  entries.sort((x, y) => {
    if (x.at !== y.at) return x.at - y.at
    if (x.type === y.type) return 0
    return x.type === 'decision' ? -1 : 1
  })
  return entries
})

function startDecision(kind) {
  if (!detail.item || submitting.value) return
  pendingDecision.value = kind
  reasonError.value = ''
  actionError.value = ''
  conflictNotice.value = ''
  decisionNotice.value = ''
  nextTick(() => {
    const el = reasonInput.value
    if (el && typeof el.focus === 'function') el.focus()
  })
}

function cancelDecision() {
  if (submitting.value) return
  pendingDecision.value = ''
  reasonError.value = ''
  actionError.value = ''
}

function validateReason() {
  const text = reasonDraft.value.trim()
  if (!text) {
    reasonError.value = '请填写审核理由后提交。'
    return null
  }
  if (Array.from(text).length > REASON_MAX) {
    reasonError.value = `审核理由请控制在 ${REASON_MAX} 字以内。`
    return null
  }
  reasonError.value = ''
  return text
}

async function confirmDecision() {
  const item = detail.item
  if (!item || !pendingDecision.value || submitting.value) return
  const reason = validateReason()
  if (reason === null) {
    nextTick(() => reasonInput.value?.focus?.())
    return
  }
  const kind = pendingDecision.value
  actionController?.abort()
  const controller = new AbortController()
  actionController = controller
  submitting.value = true
  actionError.value = ''
  actionErrorKind.value = ''
  conflictNotice.value = ''
  try {
    await submitDecision({
      token: props.token,
      id: item.id,
      decision: kind,
      version: item.version,
      reason,
      signal: controller.signal
    })
    if (!mounted) return
    decisionNotice.value = `已提交「${actionLabels[kind].label}」，正在刷新最新状态。`
    emit('notice', decisionNotice.value)
    reasonDraft.value = ''
    pendingDecision.value = ''
    // 成功后总是重新拉取详情（版本已变化），并静默刷新列表当前页。
    await openItem(item.id)
    await loadList()
  } catch (error) {
    if (!mounted) return
    if (error && error.name === 'AbortError') return
    if (isAuthError(error)) {
      failAuth(error)
      return
    }
    const kindOf = error instanceof AdminApiError ? error.kind : 'unknown'
    if (kindOf === 'conflict') {
      // 409：保留用户填写的理由与已选操作，提示并拉取最新版本，让用户复核后重新提交。
      const message = '该提案状态或版本已变化。已重新加载最新内容，请核对理由后再次提交。'
      emit('notice', message)
      actionError.value = ''
      try {
        await Promise.all([openItem(item.id, { preserveDraft: true }), loadList()])
      } catch {
        /* 刷新失败不覆盖冲突主提示 */
      }
      if (mounted) {
        conflictNotice.value = message
        nextTick(() => reasonInput.value?.focus?.())
      }
      return
    }
    actionError.value = (error instanceof Error && error.message) || '提交审核决定失败，请稍后重试。'
    actionErrorKind.value = kindOf
  } finally {
    if (mounted) submitting.value = false
  }
}

function retryDetail() {
  if (selectedId.value) openItem(selectedId.value)
}

function retryList() {
  loadList()
}

function scrollDetailIntoView() {
  nextTick(() => {
    const el = detailColRef.value
    if (el && typeof el.scrollIntoView === 'function') el.scrollIntoView({ block: 'nearest' })
  })
}

function selectItem(id) {
  if (id === selectedId.value && detailState.value === 'ready') return
  openItem(id)
  scrollDetailIntoView()
}

onMounted(() => {
  mounted = true
  loadList()
})
</script>

<template>
  <div class="mprop">
    <div class="mprop__toolbar">
      <div class="mprop__tabs" role="group" aria-label="按状态筛选提案">
        <button
          v-for="tab in statusTabs"
          :key="tab.value"
          type="button"
          class="mprop__tab"
          :class="{ 'is-active': status === tab.value }"
          :aria-pressed="status === tab.value ? 'true' : 'false'"
          @click="changeStatus(tab.value)"
        >
          {{ tab.label }}
          <span class="mprop__tab-count" aria-hidden="true">{{ formatCount(tab.count) }}</span>
        </button>
      </div>
      <UiSelect
        class="mprop__kind"
        :model-value="kindFilter"
        :options="KIND_OPTIONS"
        label="类型筛选"
        size="sm"
        @update:model-value="changeKind"
      />
      <UiButton variant="quiet" size="sm" :disabled="listState === 'loading'" @click="retryList">
        刷新列表
      </UiButton>
    </div>

    <div class="mprop__body">
      <!-- 列表 -->
      <section class="mprop__list-col" aria-label="提案列表">
        <UiState
          v-if="listState === 'loading'"
          state="loading"
          title="正在读取提案列表"
          compact
        />
        <UiState
          v-else-if="listState === 'error'"
          state="error"
          title="提案列表读取失败"
          :description="listError"
        >
          <template #actions>
            <UiButton size="sm" @click="retryList">重试</UiButton>
          </template>
        </UiState>
        <UiState
          v-else-if="listState === 'empty'"
          state="empty"
          title="此状态下没有提案"
          description="切换上方状态筛选，或稍后刷新。"
        />

        <ul v-else class="mprop__list" role="list">
          <li v-for="entry in items" :key="entry.id">
            <button
              type="button"
              class="mprop__row"
              :class="{ 'is-selected': selectedId === entry.id }"
              :aria-current="selectedId === entry.id ? 'true' : undefined"
              @click="selectItem(entry.id)"
            >
              <span class="mprop__row-top">
                <UiTag :tone="contributionStatusTone(entry.status)" size="xs">
                  {{ contributionStatusLabel(entry.status) }}
                </UiTag>
                <span class="mprop__row-kind">{{ kindLabel(entry.kind) }}</span>
                <span v-if="entry.version !== null && entry.version !== undefined" class="mprop__row-version">v{{ entry.version }}</span>
              </span>
              <span class="mprop__row-title">{{ fieldText(entry.field) }} · {{ targetSummary(entry.target) }}</span>
              <span class="mprop__row-reason">{{ clipPlain(entry.reason, 90) || '未填写依据' }}</span>
              <span class="mprop__row-meta">
                <span>{{ formatDateTime(entry.createdAt) || '时间未记录' }}</span>
                <span v-if="entry.origin">来源 {{ originLabel(entry.origin) }}</span>
              </span>
            </button>
          </li>
        </ul>

        <div v-if="listState === 'ready' && nextCursor" class="mprop__more">
          <UiButton size="sm" variant="secondary" :loading="loadingMore" @click="loadMore">
            加载更多
          </UiButton>
        </div>
        <p v-if="moreError" class="mprop__error-line" role="alert">
          {{ moreError }}
          <button type="button" class="mprop__link-btn" @click="loadMore">重试加载更多</button>
        </p>
        <p v-if="listState === 'ready'" class="mprop__list-foot">
          已载入 {{ formatCount(items.length) }} 条{{ nextCursor ? '，可继续加载' : '，已到本页末尾' }}
        </p>
      </section>

      <!-- 详情 -->
      <section ref="detailColRef" class="mprop__detail-col" aria-label="提案详情">
        <UiState
          v-if="detailState === 'idle'"
          state="empty"
          title="选择左侧提案查看详情"
          description="详情包含修改前后、证据、机器意见与不可覆盖的处理时间线。"
        />
        <UiState
          v-else-if="detailState === 'loading'"
          state="loading"
          title="正在读取提案详情"
        />
        <UiState
          v-else-if="detailState === 'error'"
          state="error"
          title="提案详情读取失败"
          :description="detailError"
        >
          <template #actions>
            <UiButton size="sm" @click="retryDetail">重试</UiButton>
            <UiButton size="sm" variant="quiet" @click="retryList">刷新列表</UiButton>
          </template>
        </UiState>

        <article v-else-if="detail.item" class="mdetail" aria-labelledby="mdetail-title">
          <header class="mdetail__head">
            <div class="mdetail__tags">
              <UiTag :tone="itemStatusTone" size="sm">{{ itemStatusLabel }}</UiTag>
              <UiTag tone="neutral" size="xs">{{ kindLabel(detail.item.kind) }}</UiTag>
              <UiTag v-if="detail.item.legacy" tone="warning" size="xs">历史回执导入</UiTag>
              <UiTag v-if="detail.item.version !== null && detail.item.version !== undefined" tone="info" size="xs">版本 v{{ detail.item.version }}</UiTag>
            </div>
            <h2 id="mdetail-title" class="mdetail__title">
              {{ fieldText(detail.item.field) }}
            </h2>
            <p class="mdetail__target">{{ targetSummary(detail.item.target) }}</p>
            <p class="mdetail__status-hint">{{ itemStatusHint }}</p>
          </header>

          <div v-if="decisionNotice" class="mdetail__alert is-ok" role="status">{{ decisionNotice }}</div>
          <div v-if="conflictNotice" class="mdetail__alert is-warn" role="alert">{{ conflictNotice }}</div>
          <div v-if="actionError" class="mdetail__alert is-error" role="alert">{{ actionError }}</div>

          <section class="mdetail__block" aria-labelledby="mdetail-change-title">
            <h3 id="mdetail-change-title" class="mdetail__h3">修改前后对照</h3>
            <div class="mdetail__values">
              <ModerationValueView
                label="修改前"
                tone="old"
                :value="baseline.before"
                :diff-segments="textDiff ? textDiff.before : null"
              />
              <ModerationValueView
                label="修改后"
                tone="new"
                :value="detail.item.newValue"
                :diff-segments="textDiff ? textDiff.after : null"
              />
            </div>
            <ModerationGeometryCompare
              v-if="geometryField"
              :before="baseline.before"
              :after="detail.item.newValue"
            />
            <details v-if="baselineJson || detail.item.target?.featureId" :key="detail.item.id" class="mdetail__technical">
              <summary>查看技术详情</summary>
              <dl v-if="detail.item.target?.featureId" class="mdetail__meta">
                <div><dt>要素编号</dt><dd><code>{{ detail.item.target.featureId }}</code></dd></div>
              </dl>
              <template v-if="baselineJson">
                <p class="mdetail__muted">基线记录{{ baselineJson.truncated ? '（已截断）' : '' }}</p>
                <pre class="mdetail__baseline">{{ baselineJson.text }}</pre>
              </template>
            </details>
          </section>

          <section class="mdetail__block" aria-labelledby="mdetail-reason-title">
            <h3 id="mdetail-reason-title" class="mdetail__h3">提交依据</h3>
            <p class="mdetail__reason">{{ detail.item.reason || '提交者未填写依据。' }}</p>
            <dl class="mdetail__meta">
              <div><dt>提交时间</dt><dd>{{ formatDateTime(detail.item.createdAt) || '未记录' }}</dd></div>
              <div>
                <dt>来源</dt>
                <dd>{{ originLabel(detail.item.origin) }}<code v-if="detail.item.origin">（{{ detail.item.origin }}）</code></dd>
              </div>
              <div><dt>提案编号</dt><dd><code>{{ detail.item.id }}</code></dd></div>
              <div v-if="detail.item.legacyIntakeId"><dt>公开回执号</dt><dd><code>{{ clipPlain(detail.item.legacyIntakeId, 40) }}</code>（旧公开回执，操作仍作用于当前条目）</dd></div>
              <div v-else-if="detail.item.legacy"><dt>历史记录</dt><dd>旧公开回执导入（无独立回执号）</dd></div>
              <div><dt>条目操作编号</dt><dd><code>{{ detail.item.id }}</code></dd></div>
            </dl>
            <div v-if="detail.contactStatus === 'present'" class="mdetail__contact">
              <template v-if="contactShown && contact">
                <p class="mdetail__contact-line">
                  <span>提交人 {{ clipPlain(contact.username, 60) || '未留用户名' }}</span>
                  <span>邮箱 {{ maskedContactEmail || '无效邮箱' }}</span>
                </p>
              </template>
              <template v-else>
                <UiButton size="sm" variant="quiet" :loading="contactLoading" @click="revealContact">
                  查看提交人联系方式
                </UiButton>
                <p class="mdetail__muted">联系方式属于隐私字段，按需读取并会记录一次访问审计。</p>
              </template>
              <p v-if="contactError" class="mdetail__error" role="alert">{{ contactError }}</p>
            </div>
            <p v-else-if="detail.contactStatus === 'missing'" class="mdetail__muted">
              该提案没有可用的提交人联系方式，回复只能通过站内记录。
            </p>
          </section>

          <section class="mdetail__block" aria-labelledby="mdetail-evidence-title">
            <h3 id="mdetail-evidence-title" class="mdetail__h3">
              证据 <span class="mdetail__count">{{ formatCount(evidenceRows.length) }} 条</span>
            </h3>
            <p v-if="!evidenceRows.length" class="mdetail__muted">提交者未提供证据条目。</p>
            <ul v-else class="mdetail__evidence" role="list">
              <li v-for="(ev, idx) in evidenceRows" :key="`ev-${idx}`" class="mdetail__evidence-item">
                <p class="mdetail__evidence-title">{{ ev.title || '未命名证据' }}</p>
                <p v-if="ev.url" class="mdetail__evidence-url">{{ ev.url }}</p>
                <p v-if="ev.locator" class="mdetail__evidence-locator">位置：{{ ev.locator }}</p>
              </li>
            </ul>
          </section>

          <section class="mdetail__block" aria-labelledby="mdetail-time-title">
            <h3 id="mdetail-time-title" class="mdetail__h3">处理时间线（只读）</h3>
            <p class="mdetail__muted">处理记录只追加，不可覆盖或删除；按发生时间从旧到新排列。</p>
            <p v-if="!timeline.length" class="mdetail__muted">还没有处理记录。</p>
            <ol v-else class="mdetail__timeline" role="list">
              <li v-for="node in timeline" :key="node.key" class="mdetail__timeline-item" :class="`is-${node.tone}`">
                <div class="mdetail__timeline-head">
                  <UiTag :tone="node.tone" size="xs">{{ node.type === 'decision' ? '人工决定' : '机器意见' }}</UiTag>
                  <strong>{{ node.label }}</strong>
                  <span class="mdetail__timeline-time">{{ formatDateTime(node.time) || '时间未记录' }}</span>
                </div>
                <template v-if="node.type === 'decision'">
                  <p v-if="node.from || node.to" class="mdetail__timeline-status">
                    {{ contributionStatusLabel(node.from) }} → {{ contributionStatusLabel(node.to) }}
                    <span v-if="node.version !== null && node.version !== undefined">（基于 v{{ node.version }}）</span>
                  </p>
                  <p class="mdetail__timeline-text">{{ node.reason || '未填写理由' }}</p>
                </template>
                <template v-else>
                  <p class="mdetail__timeline-text">{{ node.rationale || '机器未提供理由' }}</p>
                  <p class="mdetail__timeline-meta">
                    <span v-if="confidenceText(node.confidence)">置信度 {{ confidenceText(node.confidence) }}</span>
                    <span v-if="node.agentLabel">来源 {{ clipPlain(node.agentLabel, 60) }}</span>
                  </p>
                  <ul v-if="node.evidence && node.evidence.length" class="mdetail__timeline-ev" role="list">
                    <li v-for="(ev, i) in node.evidence" :key="`aev-${i}`">
                      {{ ev.title || '未命名证据' }}<span v-if="ev.url"> · {{ ev.url }}</span>
                    </li>
                  </ul>
                </template>
              </li>
            </ol>
          </section>

          <section class="mdetail__block mdetail__actions" aria-labelledby="mdetail-action-title">
            <h3 id="mdetail-action-title" class="mdetail__h3">审核决定</h3>
            <p class="mdetail__muted">
              通过 / 驳回 / 撤回都会记录理由与时间。决定不直接发布公开数据。
            </p>

            <div class="mdetail__action-row">
              <UiButton
                size="sm"
                variant="primary"
                :disabled="!canApprove || submitting"
                @click="startDecision('approve')"
              >通过</UiButton>
              <UiButton
                size="sm"
                variant="danger"
                :disabled="!canReject || submitting"
                @click="startDecision('reject')"
              >驳回</UiButton>
              <UiButton
                size="sm"
                variant="ghost"
                :disabled="!canRevert || submitting"
                @click="startDecision('revert')"
              >撤回决定</UiButton>
            </div>
            <p class="mdetail__muted">
              <template v-if="!canApprove && !canReject && !canRevert">当前状态没有可用操作。</template>
              <template v-else-if="detail.item.status === 'advised'">已有机器建议，可人工通过或驳回。</template>
              <template v-else-if="canRevert">已有决定，可撤回后重新评估。</template>
              <template v-else>当前为待审状态，可通过或驳回。</template>
            </p>

            <form v-if="pendingDecision" class="mdetail__form" novalidate @submit.prevent="confirmDecision">
              <p class="mdetail__form-title">
                将要执行：<strong>{{ actionLabels[pendingDecision].label }}</strong>
              </p>
              <p class="mdetail__muted">{{ actionLabels[pendingDecision].hint }}</p>
              <label class="mdetail__label" for="mdetail-reason">审核理由（必填，≤ {{ REASON_MAX }} 字）</label>
              <textarea
                id="mdetail-reason"
                ref="reasonInput"
                v-model="reasonDraft"
                class="mdetail__textarea"
                rows="4"
                :maxlength="REASON_MAX"
                :aria-invalid="reasonError ? 'true' : undefined"
                aria-describedby="mdetail-reason-error"
                placeholder="说明依据与核对过程，便于追溯"
              />
              <p v-if="reasonError" id="mdetail-reason-error" class="mdetail__error" role="alert">{{ reasonError }}</p>
              <p class="mdetail__muted">已填写 {{ formatCount(Array.from(reasonDraft).length) }} / {{ REASON_MAX }}</p>
              <div class="mdetail__form-actions">
                <UiButton type="submit" size="sm" variant="primary" :loading="submitting">
                  确认{{ actionLabels[pendingDecision].label }}
                </UiButton>
                <UiButton type="button" size="sm" variant="quiet" :disabled="submitting" @click="cancelDecision">
                  取消
                </UiButton>
              </div>
            </form>
          </section>
        </article>
      </section>
    </div>
  </div>
</template>

<style scoped>
.mprop {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

.mprop__toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2) var(--space-4);
}

.mprop__tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-right: auto;
}

.mprop__tab {
  appearance: none;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: var(--target-min);
  padding: 4px 12px;
  border: var(--border-width) solid var(--color-border-strong);
  border-radius: var(--radius-pill);
  background: var(--color-surface-raised);
  color: var(--color-text-secondary);
  font-family: inherit;
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  cursor: pointer;
  transition: background-color var(--duration-fast) var(--ease-standard),
    border-color var(--duration-fast) var(--ease-standard),
    color var(--duration-fast) var(--ease-standard);
}

.mprop__tab:hover {
  border-color: var(--color-accent);
  color: var(--color-accent-strong);
}

.mprop__tab.is-active {
  border-color: var(--color-accent-strong);
  background: var(--color-accent-wash-strong);
  color: var(--color-accent-strong);
}

.mprop__tab:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: var(--focus-ring-offset);
}

.mprop__tab-count {
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
  font-variant-numeric: tabular-nums;
}

.mprop__tab.is-active .mprop__tab-count {
  color: var(--color-accent-strong);
}

.mprop__body {
  display: grid;
  grid-template-columns: minmax(280px, 380px) minmax(0, 1fr);
  gap: var(--space-4);
  align-items: start;
}

.mprop__list-col {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
  position: sticky;
  top: calc(var(--header-h) + var(--space-3));
  max-height: calc(100vh - var(--header-h) - var(--space-8));
  overflow: auto;
  padding-right: 2px;
}

.mprop__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.mprop__row {
  appearance: none;
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: var(--space-2) var(--space-3);
  border: var(--border-width) solid var(--color-border);
  border-left: 3px solid transparent;
  border-radius: var(--radius-sm);
  background: var(--color-surface-raised);
  color: inherit;
  font: inherit;
  text-align: start;
  cursor: pointer;
  transition: border-color var(--duration-fast) var(--ease-standard),
    background-color var(--duration-fast) var(--ease-standard);
}

.mprop__row:hover {
  background: var(--color-ink-wash);
}

.mprop__row.is-selected {
  border-color: var(--color-accent);
  border-left-color: var(--color-accent);
  background: var(--color-accent-wash);
}

.mprop__row:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: var(--focus-ring-offset);
}

.mprop__row-top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.mprop__row-kind {
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
}

.mprop__row-version {
  margin-left: auto;
  font-family: var(--font-mono);
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
}

.mprop__row-title {
  font-size: var(--text-sm);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text);
  line-height: var(--leading-snug);
  overflow-wrap: anywhere;
}

.mprop__row-reason {
  font-size: var(--text-xs);
  color: var(--color-text-secondary);
  line-height: var(--leading-snug);
  overflow-wrap: anywhere;
}

.mprop__row-meta {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-1) var(--space-3);
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
}

.mprop__more {
  display: flex;
  justify-content: center;
  padding-block: var(--space-2);
}

.mprop__kind {
  width: 132px;
  flex: none;
}

.mprop__error-line {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--color-danger-text);
  text-align: center;
}

.mprop__link-btn {
  appearance: none;
  min-height: var(--target-min);
  margin-left: var(--space-2);
  padding: 0;
  border: 0;
  background: none;
  color: var(--color-accent-strong);
  font: inherit;
  font-weight: var(--font-weight-semibold);
  text-decoration: underline;
  text-underline-offset: 0.18em;
  cursor: pointer;
}

.mprop__link-btn:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: var(--focus-ring-offset);
}

.mprop__list-foot {
  margin: 0;
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
  text-align: center;
}

.mprop__detail-col {
  min-width: 0;
}

/* ---------- 详情 ---------- */
.mdetail {
  display: flex;
  flex-direction: column;
  gap: var(--space-5);
  padding: var(--space-4);
  border: var(--border-width-strong) solid var(--color-border-strong);
  border-radius: var(--radius-card);
  background: var(--color-surface-raised);
  box-shadow: var(--shadow-soft);
}

.mdetail__head {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding-bottom: var(--space-3);
  border-bottom: var(--border-width) solid var(--color-border);
}

.mdetail__tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.mdetail__title {
  font-size: var(--text-xl);
  line-height: var(--leading-tight);
}

.mdetail__target {
  margin: 0;
  font-size: var(--text-sm);
  color: var(--color-text-secondary);
  font-variant-numeric: tabular-nums;
  overflow-wrap: anywhere;
}

.mdetail__status-hint {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--color-text-muted);
  line-height: var(--leading-snug);
}

.mdetail__alert {
  margin: 0;
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-sm);
  border: var(--border-width) solid var(--color-border-strong);
  font-size: var(--text-sm);
}

.mdetail__alert.is-ok {
  border-color: var(--state-success-line);
  background: rgba(31, 107, 79, 0.07);
  color: var(--state-success-text);
}

.mdetail__alert.is-warn {
  border-color: var(--state-warning-line);
  background: rgba(138, 90, 18, 0.07);
  color: var(--color-warning-text);
}

.mdetail__alert.is-error {
  border-color: var(--color-danger-line);
  background: var(--color-danger-wash);
  color: var(--color-danger-text);
}

.mdetail__block {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.mdetail__h3 {
  font-size: var(--text-md);
  display: flex;
  align-items: baseline;
  gap: var(--space-2);
}

.mdetail__count {
  font-family: var(--font-sans);
  font-size: var(--text-2xs);
  font-weight: var(--font-weight-regular);
  color: var(--color-text-muted);
}

.mdetail__values {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--space-3);
}

.mdetail__technical > summary {
  color: var(--color-accent-strong);
  font-size: var(--text-xs);
  cursor: pointer;
}

.mdetail__technical > :not(summary) {
  margin-top: var(--space-2);
}

.mdetail__baseline {
  margin-bottom: 0;
  max-height: 200px;
  overflow: auto;
  padding: var(--space-2);
  background: var(--color-surface-sunken);
  color: var(--color-text-secondary);
  font-size: var(--text-xs);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.mdetail__reason {
  margin: 0;
  font-size: var(--text-base);
  line-height: var(--leading-snug);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  color: var(--color-text);
}

.mdetail__meta {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2) var(--space-6);
  margin: 0;
}

.mdetail__meta div {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.mdetail__meta dt {
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
}

.mdetail__meta dd {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--color-text-secondary);
  overflow-wrap: anywhere;
}

.mdetail__muted {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--color-text-muted);
  line-height: var(--leading-snug);
}

.mdetail__evidence {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.mdetail__evidence-item {
  padding: var(--space-2) var(--space-3);
  border: var(--border-width) solid var(--color-border);
  border-radius: var(--radius-sm);
  background: var(--color-surface-sunken);
}

.mdetail__evidence-title {
  margin: 0;
  font-size: var(--text-sm);
  font-weight: var(--font-weight-semibold);
}

.mdetail__evidence-url {
  margin: 2px 0 0;
  font-family: var(--font-mono);
  font-size: var(--text-2xs);
  color: var(--color-text-secondary);
  overflow-wrap: anywhere;
}

.mdetail__evidence-locator {
  margin: 2px 0 0;
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
}

.mdetail__timeline {
  list-style: none;
  margin: 0;
  padding: 0 0 0 var(--space-4);
  border-left: 2px solid var(--color-border-strong);
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

.mdetail__timeline-item {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding-left: var(--space-2);
}

.mdetail__timeline-item::before {
  content: "";
  position: absolute;
  left: calc(-1 * var(--space-4) - 5px);
  top: 6px;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: var(--color-surface-raised);
  border: 2px solid var(--color-border-strong);
}

.mdetail__timeline-item.is-success::before {
  border-color: var(--state-success-line);
}

.mdetail__timeline-item.is-danger::before {
  border-color: var(--color-danger-line);
}

.mdetail__timeline-item.is-warning::before {
  border-color: var(--state-warning-line);
}

.mdetail__timeline-item.is-info::before {
  border-color: var(--state-info-line);
}

.mdetail__timeline-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--text-sm);
}

.mdetail__timeline-time {
  margin-left: auto;
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
  font-variant-numeric: tabular-nums;
}

.mdetail__timeline-status,
.mdetail__timeline-text,
.mdetail__timeline-meta {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--color-text-secondary);
  line-height: var(--leading-snug);
  overflow-wrap: anywhere;
}

.mdetail__timeline-meta {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-3);
  color: var(--color-text-muted);
}

.mdetail__timeline-ev {
  margin: var(--space-1) 0 0;
  padding-left: 1.15em;
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
  line-height: var(--leading-snug);
  overflow-wrap: anywhere;
}

.mdetail__actions {
  padding-top: var(--space-3);
  border-top: var(--border-width) solid var(--color-border);
}

.mdetail__action-row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
}

.mdetail__form {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-3);
  border: var(--border-width) solid var(--color-border-strong);
  border-radius: var(--radius-sm);
  background: var(--color-surface-sunken);
}

.mdetail__form-title {
  margin: 0;
  font-size: var(--text-sm);
}

.mdetail__label {
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-secondary);
}

.mdetail__textarea {
  width: 100%;
  min-height: 96px;
  padding: var(--space-2);
  border: var(--border-width) solid var(--color-border-control);
  border-radius: var(--radius-control);
  background: var(--color-surface-raised);
  color: var(--color-text);
  font: inherit;
  font-size: var(--text-sm);
  line-height: var(--leading-snug);
  resize: vertical;
}

.mdetail__textarea[aria-invalid="true"] {
  border-color: var(--color-danger-line);
}

.mdetail__error {
  margin: 0;
  font-size: var(--text-xs);
  font-weight: var(--font-weight-medium);
  color: var(--color-danger-text);
}

.mdetail__form-actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
}

@media (max-width: 900px) {
  .mprop__body {
    grid-template-columns: minmax(0, 1fr);
  }

  .mprop__list-col {
    position: static;
    max-height: none;
    overflow: visible;
  }
}

@media (max-width: 640px) {
  .mdetail__values {
    grid-template-columns: minmax(0, 1fr);
  }
}

@media (prefers-reduced-motion: reduce) {
  .mprop__row,
  .mprop__tab {
    transition: none;
  }
}

@media (forced-colors: active) {
  .mprop__row.is-selected {
    border-color: Highlight;
  }
}
</style>
