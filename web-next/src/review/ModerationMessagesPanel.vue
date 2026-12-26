<script setup>
/*
 * 留言 / 线索面板（公开留言与私密线索共用）。
 *
 * 契约：
 *   GET  /api/admin/messages?kind=public|private&limit=50&before=<id> -> { items, nextBefore }
 *        public  item = { id, sourceKey, body, author, username, email, source, time,
 *                         createdAt, status, replies:[{ id, sourceKey, body, author,
 *                         createdAt, mailStatus, mailAttemptCount }] }
 *        private item = { id, description, source, year, level, province, featureId,
 *                         name, status, reviewReason, createdAt, file, username, email,
 *                         replies:[{ replyId, body, createdAt, mailStatus, mailAttemptCount }] }
 *   POST /api/admin/messages/:id/reply            { body(1–5000), idempotencyKey? }
 *   POST /api/admin/messages/private/:id/reply    { body(1–2000), idempotencyKey? }
 *   POST /api/admin/messages/mail-retry           -> { attempted, status, errorCode }
 *
 * 展示约束：
 *   - 联系邮箱脱敏后展示；私密线索的邮箱仅用于回复说明，不做任何导出。
 *   - 邮件状态如实显示：pending/sending/retryable 一律不写成“已发送”。
 *   - 发送失败或无邮件配置时，显示原因并给出“重试邮件”入口。
 *   - 附件只显示名称与大小，不提供下载链接（避免引导访问未校验地址）。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import UiButton from '../components/ui/UiButton.vue'
import UiTag from '../components/ui/UiTag.vue'
import UiState from '../components/ui/UiState.vue'
import {
  AdminApiError,
  AdminAuthError,
  listMessages,
  mailRetry,
  submitReply,
  MODERATION_LIMITS
} from '../review/moderationApi.js'
import {
  clipPlain,
  formatCount,
  levelText,
  mailStatusMeta,
  maskEmail
} from './moderationFormat.js'
import { formatDateTime } from './format.js'

const props = defineProps({
  token: { type: String, required: true },
  kind: { type: String, default: 'public', validator: (v) => ['public', 'private'].includes(v) }
})

const emit = defineEmits(['auth-failure', 'notice'])

const LIMIT = 50
const REPLY_LIMIT = computed(() => (props.kind === 'private' ? MODERATION_LIMITS.MAX_PRIVATE_REPLY : MODERATION_LIMITS.MAX_BODY_CHARS))

const items = ref([])
const listState = ref('loading') // loading | ready | error | empty
const listError = ref('')
const nextBefore = ref(null)
const loadingMore = ref(false)
const expanded = ref({}) // id -> bool
const replyDrafts = ref({}) // id -> string
const replyErrors = ref({}) // id -> string
const replyBusy = ref({}) // id -> bool
const replyResult = ref({}) // id -> { tone, text }
const retryBusy = ref(false)
const retryResult = ref('')
const retryTone = ref('info')

let mounted = false
let listSeq = 0
let listController = null
const replyControllers = new Map()
// 每个留言当前草稿的幂等键：同正文重试复用同名键（服务端折叠重复），改正文才换键。
const replyKeys = new Map()

const isPrivate = computed(() => props.kind === 'private')
const heading = computed(() => (isPrivate.value ? '私密线索' : '公开留言'))
const emptyHint = computed(() =>
  isPrivate.value
    ? '暂无线索。线索由访客提交，需要联系方式才能回复。'
    : '暂无公开留言。访客留言与管理员回复会显示在这里。'
)

function isAuthError(error) {
  return error instanceof AdminAuthError
    || (error instanceof AdminApiError && error.kind === 'auth')
}

function failAuth(error) {
  emit('auth-failure', error)
}

function abortAll() {
  listController?.abort()
  listController = null
  for (const controller of replyControllers.values()) controller.abort()
  replyControllers.clear()
  listSeq++
}

onBeforeUnmount(() => {
  mounted = false
  abortAll()
  items.value = []
  replyDrafts.value = {}
  replyResult.value = {}
})

async function loadList({ before = null, append = false } = {}) {
  listController?.abort()
  const controller = new AbortController()
  listController = controller
  const seq = ++listSeq
  if (append) loadingMore.value = true
  else {
    listState.value = 'loading'
    listError.value = ''
  }
  try {
    const result = await listMessages({
      token: props.token,
      kind: props.kind,
      limit: LIMIT,
      before,
      signal: controller.signal
    })
    if (!mounted || seq !== listSeq) return
    if (append) {
      const seen = new Set(items.value.map((it) => `${it.kind}:${it.id}`))
      const merged = items.value.slice()
      for (const item of result.items) {
        if (!seen.has(`${item.kind}:${item.id}`)) merged.push(item)
      }
      items.value = merged
    } else {
      items.value = result.items
      // 仅自动展开最新一条，避免一次渲染过多长文本。
      if (items.value.length) expanded.value = { [items.value[0].id]: true }
    }
    nextBefore.value = result.nextBefore
    listState.value = items.value.length ? 'ready' : 'empty'
  } catch (error) {
    if (!mounted || seq !== listSeq) return
    if (error && error.name === 'AbortError') return
    if (isAuthError(error)) {
      failAuth(error)
      return
    }
    listState.value = 'error'
    listError.value = (error instanceof Error && error.message) || '读取留言失败，请稍后重试。'
  } finally {
    if (seq === listSeq) loadingMore.value = false
  }
}

function loadMore() {
  if (nextBefore.value === null || nextBefore.value === undefined || loadingMore.value) return
  loadList({ before: nextBefore.value, append: true })
}

function retryList() {
  loadList()
}

function toggle(id) {
  expanded.value = { ...expanded.value, [id]: !expanded.value[id] }
}

function draftFor(id) {
  return replyDrafts.value[id] ?? ''
}

function setDraft(id, value) {
  replyDrafts.value = { ...replyDrafts.value, [id]: value }
  if (replyErrors.value[id]) replyErrors.value = { ...replyErrors.value, [id]: '' }
}

function sheetTitle(item) {
  if (isPrivate.value) return `${item.name ? `${clipPlain(item.name, 60)} · ` : ''}私密线索 #${item.id}`
  return `${item.author ? `${clipPlain(item.author, 48)} · ` : ''}留言 #${item.id}`
}

function sheetMeta(item) {
  if (isPrivate.value) {
    const parts = []
    if (item.year !== null) parts.push(`${item.year} 年`)
    const level = levelText(item.level)
    if (level) parts.push(level)
    if (item.province) parts.push(clipPlain(item.province, 20))
    if (item.featureId) parts.push(clipPlain(item.featureId, 40))
    return parts.join(' · ')
  }
  const parts = []
  if (item.time) parts.push(clipPlain(item.time, 40))
  if (item.source) parts.push(clipPlain(item.source, 60))
  return parts.join(' · ')
}

function replyCount(item) {
  return Array.isArray(item.replies) ? item.replies.length : 0
}

function lastReply(item) {
  const list = Array.isArray(item.replies) ? item.replies : []
  return list.length ? list[list.length - 1] : null
}

function mailLabel(item) {
  const last = lastReply(item)
  if (!last) return null
  return mailStatusMeta(last.mailStatus)
}

function needsMailRetry(item) {
  const last = lastReply(item)
  if (!last) return false
  const status = String(last.mailStatus || '').toLowerCase()
  // 仅 pending / retryable 会被邮件队列重新尝试；failed / unknown 为终态，不提供误导按钮。
  return status === 'pending' || status === 'retryable'
}

function maskedEmail(item) {
  return maskEmail(item.email)
}

function validateReply(id) {
  const raw = draftFor(id)
  const text = raw.trim()
  if (!text) return { reason: '请填写回复内容。' }
  if (Array.from(text).length > REPLY_LIMIT.value) {
    return { reason: `回复内容请控制在 ${REPLY_LIMIT.value} 字以内。` }
  }
  return { text }
}

async function sendReply(item) {
  const id = item.id
  if (replyBusy.value[id]) return
  const check = validateReply(id)
  if (check.reason) {
    replyErrors.value = { ...replyErrors.value, [id]: check.reason }
    return
  }
  // 幂等键按“留言 + 正文”缓存：同一草稿重试沿用同一个键，服务端折叠重复；
  // 只有正文变化时才换新键，避免同键不同正文触发 409。
  const cached = replyKeys.get(id)
  let idempotencyKey
  if (cached && cached.body === check.text) {
    idempotencyKey = cached.key
  } else {
    idempotencyKey = `${isPrivate.value ? 'private' : 'public'}-${id}-${replyCount(item)}-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
    replyKeys.set(id, { body: check.text, key: idempotencyKey })
  }
  replyControllers.get(id)?.abort()
  const controller = new AbortController()
  replyControllers.set(id, controller)
  replyBusy.value = { ...replyBusy.value, [id]: true }
  replyErrors.value = { ...replyErrors.value, [id]: '' }
  try {
    const result = await submitReply({
      token: props.token,
      kind: props.kind,
      id,
      body: check.text,
      idempotencyKey,
      signal: controller.signal
    })
    if (!mounted) return
    replyDrafts.value = { ...replyDrafts.value, [id]: '' }
    replyKeys.delete(id)
    const mail = mailStatusMeta(result.mailStatus)
    let note = result.idempotentReplay ? '该回复已提交过，本次未重复创建。' : '回复已保存。'
    if (result.mailQueued) note += ` ${mail.label}（${mail.label === '邮件已发送' ? '已完成' : '待发送，不代表已送达'}）。`
    else note += ' 该留言没有可用邮箱，未发送邮件。'
    replyResult.value = {
      ...replyResult.value,
      [id]: { tone: result.mailStatus === 'failed' ? 'warn' : 'ok', text: note }
    }
    emit('notice', note)
    await loadList()
    if (mounted) {
      expanded.value = { ...expanded.value, [id]: true }
      // 重新加载后卡片重建，等 DOM 稳定再把焦点交回该留言的回复输入框。
      nextTick(() => {
        if (typeof document === 'undefined') return
        const el = document.getElementById(`mmsg-reply-${props.kind}-${id}`)
        if (el && typeof el.focus === 'function') el.focus()
      })
    }
  } catch (error) {
    if (!mounted) return
    if (error && error.name === 'AbortError') return
    if (isAuthError(error)) {
      failAuth(error)
      return
    }
    const message = (error instanceof Error && error.message) || '发送回复失败，请稍后重试。'
    // 失败时保留草稿，便于修改后重试。
    replyErrors.value = { ...replyErrors.value, [id]: message }
    replyResult.value = { ...replyResult.value, [id]: { tone: 'error', text: message } }
  } finally {
    if (mounted) replyBusy.value = { ...replyBusy.value, [id]: false }
    replyControllers.delete(id)
  }
}

async function retryMail() {
  if (retryBusy.value) return
  retryBusy.value = true
  retryResult.value = ''
  try {
    const result = await mailRetry({ token: props.token })
    if (!mounted) return
    if (!result.attempted) {
      if (result.reason === 'transport_unconfigured') {
        retryTone.value = 'warn'
        retryResult.value = '邮件发送尚未配置，回复已保存并排队，配置后可重试。'
      } else {
        retryTone.value = 'info'
        retryResult.value = `当前没有可重试的邮件${result.status ? `（${result.status}）` : ''}。`
      }
    } else {
      const meta = mailStatusMeta(result.status)
      retryTone.value = result.status === 'sent' ? 'ok' : 'warn'
      retryResult.value = `已尝试发送一封邮件：${meta.label}${
        result.errorCode ? `（错误码 ${clipPlain(result.errorCode, 40)}）` : ''
      }。`
    }
    emit('notice', retryResult.value)
    await loadList()
  } catch (error) {
    if (!mounted) return
    if (error && error.name === 'AbortError') return
    if (isAuthError(error)) {
      failAuth(error)
      return
    }
    retryTone.value = 'error'
    retryResult.value = (error instanceof Error && error.message) || '重试邮件失败，请稍后重试。'
  } finally {
    if (mounted) retryBusy.value = false
  }
}

onMounted(() => {
  mounted = true
  loadList()
})
</script>

<template>
  <div class="mmsg">
    <div class="mmsg__bar">
      <div class="mmsg__summary">
        <h2 class="mmsg__title">{{ heading }}</h2>
        <p class="mmsg__hint">
          按提交时间倒序排列{{ isPrivate ? '，仅管理员可见，邮箱已脱敏展示' : '' }}。
          回复会按留言类型进入公开讨论或私密邮件。
        </p>
      </div>
      <div class="mmsg__tools">
        <UiButton variant="quiet" size="sm" :disabled="listState === 'loading'" @click="retryList">
          刷新
        </UiButton>
        <UiButton
          variant="secondary"
          size="sm"
          :loading="retryBusy"
          @click="retryMail"
        >重试一封待发邮件</UiButton>
      </div>
    </div>

    <p
      v-if="retryResult"
      class="mmsg__alert"
      :class="`is-${retryTone}`"
      :role="retryTone === 'error' ? 'alert' : 'status'"
    >{{ retryResult }}</p>

    <UiState
      v-if="listState === 'loading'"
      state="loading"
      title="正在读取留言"
      compact
    />
    <UiState
      v-else-if="listState === 'error'"
      state="error"
      title="留言读取失败"
      :description="listError"
    >
      <template #actions>
        <UiButton size="sm" @click="retryList">重试</UiButton>
      </template>
    </UiState>
    <UiState
      v-else-if="listState === 'empty'"
      state="empty"
      :title="isPrivate ? '暂无线索' : '暂无留言'"
      :description="emptyHint"
    />

    <ol v-else class="mmsg__list" role="list">
      <li v-for="item in items" :key="`${item.kind}-${item.id}`" class="mmsg-card">
        <article class="mmsg-card__inner" :aria-labelledby="`mmsg-title-${item.kind}-${item.id}`">
          <header class="mmsg-card__head">
            <h3 :id="`mmsg-title-${item.kind}-${item.id}`" class="mmsg-card__title">
              {{ sheetTitle(item) }}
            </h3>
            <div class="mmsg-card__badges">
              <UiTag v-if="mailLabel(item)" :tone="mailLabel(item).tone" size="xs">{{ mailLabel(item).label }}</UiTag>
              <UiTag v-if="replyCount(item)" tone="neutral" size="xs">回复 {{ formatCount(replyCount(item)) }} 条</UiTag>
            </div>
          </header>

          <p v-if="sheetMeta(item)" class="mmsg-card__meta">{{ sheetMeta(item) }}</p>

          <div class="mmsg-card__contact">
            <span v-if="item.username" class="mmsg-card__contact-item">留言人 {{ clipPlain(item.username, 60) }}</span>
            <span v-else class="mmsg-card__contact-item">留言人未留用户名</span>
            <span v-if="maskedEmail(item)" class="mmsg-card__contact-item">邮箱 {{ maskedEmail(item) }}</span>
            <span v-else class="mmsg-card__contact-item">无可用邮箱</span>
          </div>

          <p class="mmsg-card__body" :class="{ 'is-collapsed': !expanded[item.id] && isPrivate }">
            {{ isPrivate ? clipPlain(item.description, expanded[item.id] ? 4000 : 260) : clipPlain(item.body, expanded[item.id] ? 5000 : 220) }}
          </p>
          <p v-if="isPrivate && clipPlain(item.description, 4000).length > 260" class="mmsg-card__more">
            <button
              type="button"
              class="mmsg-card__toggle"
              :aria-expanded="expanded[item.id] ? 'true' : 'false'"
              @click="toggle(item.id)"
            >{{ expanded[item.id] ? '收起全文' : '展开全文' }}</button>
          </p>

          <dl v-if="isPrivate" class="mmsg-card__pairs">
            <div><dt>线索来源</dt><dd>{{ item.source || '未填写' }}</dd></div>
            <div><dt>关联对象</dt><dd>{{ item.featureId ? clipPlain(item.featureId, 120) : '未填写' }}</dd></div>
            <div v-if="item.name"><dt>地区名称</dt><dd>{{ clipPlain(item.name, 80) }}</dd></div>
            <div v-if="item.reviewReason"><dt>处理备注</dt><dd>{{ clipPlain(item.reviewReason, 200) }}</dd></div>
            <div v-if="item.file">
              <dt>附件</dt>
              <dd>{{ clipPlain(item.file.name, 80) }}<span v-if="item.file.size !== null"> · {{ formatCount(item.file.size) }} 字节</span></dd>
            </div>
          </dl>

          <section v-if="replyCount(item)" class="mmsg-card__thread" aria-label="已回复内容">
            <h4 class="mmsg-card__thread-title">已回复</h4>
            <ul class="mmsg-card__replies" role="list">
              <li v-for="(reply, idx) in item.replies" :key="`${item.id}-reply-${idx}`" class="mmsg-card__reply">
                <p class="mmsg-card__reply-head">
                  <span>{{ reply.author || (isPrivate ? '管理员回复' : '管理员') }}</span>
                  <span class="mmsg-card__reply-time">{{ formatDateTime(reply.createdAt) || '时间未记录' }}</span>
                  <span class="mmsg-card__reply-mail">
                    {{ mailStatusMeta(reply.mailStatus).label }}
                    <span v-if="reply.mailAttemptCount"> · 尝试 {{ reply.mailAttemptCount }} 次</span>
                  </span>
                </p>
                <p class="mmsg-card__reply-body">{{ clipPlain(reply.body, 1600) }}</p>
              </li>
            </ul>
          </section>

          <div class="mmsg-card__compose">
            <label class="mmsg-card__label" :for="`mmsg-reply-${item.kind}-${item.id}`">
              回复内容（≤ {{ formatCount(REPLY_LIMIT) }} 字）
            </label>
            <textarea
              :id="`mmsg-reply-${item.kind}-${item.id}`"
              class="mmsg-card__textarea"
              rows="3"
              :value="draftFor(item.id)"
              :maxlength="REPLY_LIMIT"
              :aria-invalid="replyErrors[item.id] ? 'true' : undefined"
              :aria-describedby="`mmsg-reply-error-${item.kind}-${item.id}`"
              :disabled="replyBusy[item.id]"
              placeholder="说明处理结果或补充信息；公开留言的回复会出现在公开讨论中。"
              @input="setDraft(item.id, $event.target.value)"
            />
            <p
              v-if="replyErrors[item.id]"
              :id="`mmsg-reply-error-${item.kind}-${item.id}`"
              class="mmsg-card__error"
              role="alert"
            >{{ replyErrors[item.id] }}</p>
            <div class="mmsg-card__compose-actions">
              <UiButton size="sm" variant="primary" :loading="replyBusy[item.id]" @click="sendReply(item)">
                发送回复
              </UiButton>
              <UiButton
                v-if="needsMailRetry(item)"
                size="sm"
                variant="secondary"
                :loading="retryBusy"
                @click="retryMail"
              >重试邮件</UiButton>
              <span class="mmsg-card__note">
                邮件状态仅反映投递队列，不代表对方已阅读。
              </span>
            </div>
            <p
              v-if="replyResult[item.id]"
              class="mmsg-card__result"
              :class="`is-${replyResult[item.id].tone}`"
              role="status"
            >{{ replyResult[item.id].text }}</p>
          </div>
        </article>
      </li>
    </ol>

    <div v-if="listState === 'ready' && nextBefore !== null && nextBefore !== undefined" class="mmsg__more">
      <UiButton size="sm" variant="secondary" :loading="loadingMore" @click="loadMore">加载更早留言</UiButton>
    </div>
    <p v-if="listState === 'ready'" class="mmsg__foot">
      已载入 {{ formatCount(items.length) }} 条
    </p>
  </div>
</template>

<style scoped>
.mmsg {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

.mmsg__bar {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  gap: var(--space-3);
  justify-content: space-between;
}

.mmsg__summary {
  max-width: 62ch;
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}

.mmsg__title {
  font-size: var(--text-lg);
}

.mmsg__hint {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--color-text-muted);
  line-height: var(--leading-snug);
}

.mmsg__tools {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
}

.mmsg__alert {
  margin: 0;
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-sm);
  border: var(--border-width) solid var(--color-border-strong);
  font-size: var(--text-sm);
}

.mmsg__alert.is-ok {
  border-color: var(--state-success-line);
  background: rgba(31, 107, 79, 0.07);
  color: var(--state-success-text);
}

.mmsg__alert.is-warn {
  border-color: var(--state-warning-line);
  background: rgba(138, 90, 18, 0.07);
  color: var(--color-warning-text);
}

.mmsg__alert.is-error {
  border-color: var(--color-danger-line);
  background: var(--color-danger-wash);
  color: var(--color-danger-text);
}

.mmsg__alert.is-info {
  border-color: var(--state-info-line);
  background: rgba(47, 93, 138, 0.06);
  color: var(--color-info-text);
}

.mmsg__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

.mmsg-card__inner {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-4);
  border: var(--border-width-strong) solid var(--color-border-strong);
  border-radius: var(--radius-card);
  background: var(--color-surface-raised);
  box-shadow: var(--shadow-soft);
}

.mmsg-card__head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-2);
}

.mmsg-card__title {
  font-size: var(--text-lg);
  line-height: var(--leading-snug);
  overflow-wrap: anywhere;
}

.mmsg-card__badges {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.mmsg-card__meta {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--color-text-muted);
  overflow-wrap: anywhere;
}

.mmsg-card__contact {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-1) var(--space-4);
  font-size: var(--text-2xs);
  color: var(--color-text-secondary);
}

.mmsg-card__contact-item {
  padding: 1px 8px;
  border: var(--border-width) solid var(--color-border);
  border-radius: var(--radius-pill);
  background: var(--color-surface-sunken);
}

.mmsg-card__body {
  margin: 0;
  font-size: var(--text-base);
  line-height: var(--leading-snug);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  color: var(--color-text);
}

.mmsg-card__more {
  margin: 0;
}

.mmsg-card__toggle {
  appearance: none;
  min-height: var(--target-min);
  padding: 0;
  border: 0;
  background: none;
  color: var(--color-accent-strong);
  font-family: inherit;
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  text-decoration: underline;
  text-underline-offset: 0.18em;
  cursor: pointer;
}

.mmsg-card__toggle:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: var(--focus-ring-offset);
}

.mmsg-card__pairs {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: var(--space-2) var(--space-4);
  margin: 0;
  padding: var(--space-2) var(--space-3);
  border: var(--border-width) solid var(--color-border);
  border-radius: var(--radius-sm);
  background: var(--color-surface-sunken);
}

.mmsg-card__pairs dt {
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
}

.mmsg-card__pairs dd {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--color-text-secondary);
  overflow-wrap: anywhere;
}

.mmsg-card__thread {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding-top: var(--space-2);
  border-top: var(--border-width) solid var(--color-border);
}

.mmsg-card__thread-title {
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  letter-spacing: var(--tracking-wide);
  color: var(--color-text-muted);
}

.mmsg-card__replies {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.mmsg-card__reply {
  padding: var(--space-2) var(--space-3);
  border-left: 3px solid var(--color-accent);
  background: var(--color-accent-wash);
  border-radius: 0 var(--radius-sm) var(--radius-sm) 0;
}

.mmsg-card__reply-head {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-1) var(--space-3);
  margin: 0 0 2px;
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
}

.mmsg-card__reply-mail {
  margin-left: auto;
  color: var(--color-text-secondary);
}

.mmsg-card__reply-body {
  margin: 0;
  font-size: var(--text-sm);
  line-height: var(--leading-snug);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  color: var(--color-text);
}

.mmsg-card__compose {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding-top: var(--space-3);
  border-top: var(--border-width) solid var(--color-border);
}

.mmsg-card__label {
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-secondary);
}

.mmsg-card__textarea {
  width: 100%;
  min-height: 88px;
  padding: var(--space-2);
  border: var(--border-width) solid var(--color-border-control);
  border-radius: var(--radius-control);
  background: var(--color-surface-sunken);
  color: var(--color-text);
  font: inherit;
  font-size: var(--text-sm);
  line-height: var(--leading-snug);
  resize: vertical;
}

.mmsg-card__textarea:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: var(--focus-ring-offset);
}

.mmsg-card__textarea[aria-invalid="true"] {
  border-color: var(--color-danger-line);
}

.mmsg-card__error {
  margin: 0;
  font-size: var(--text-xs);
  font-weight: var(--font-weight-medium);
  color: var(--color-danger-text);
}

.mmsg-card__compose-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2);
}

.mmsg-card__note {
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
}

.mmsg-card__result {
  margin: 0;
  font-size: var(--text-xs);
  line-height: var(--leading-snug);
}

.mmsg-card__result.is-ok {
  color: var(--state-success-text);
}

.mmsg-card__result.is-warn {
  color: var(--color-warning-text);
}

.mmsg-card__result.is-error {
  color: var(--color-danger-text);
}

.mmsg__more {
  display: flex;
  justify-content: center;
  padding-block: var(--space-2);
}

.mmsg__foot {
  margin: 0;
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
  text-align: center;
}

@media (prefers-reduced-motion: reduce) {
  .mmsg-card__toggle {
    transition: none;
  }
}
</style>
