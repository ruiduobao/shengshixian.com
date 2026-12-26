<script setup>
/*
 * 审核台（/review/）根组件。
 *
 * 设计目标（与旧审核页的区别）：
 *   - 不再依赖公开账号、Access 会话或本机审阅口令；只用管理员授权码。
 *   - 授权码仅存在于本组件内存：不写 localStorage/sessionStorage/cookie，
 *     不进入 URL（不使用任何 history 写入），不打印 console，不显示在错误里。
 *   - 提交授权码后先向服务端验证（GET /api/admin/contributions?limit=1），
 *     验证成功才显示“授权已确认”；无效授权（401/403）与服务不可用严格区分。
 *   - 退出、401/403、页面隐藏（pagehide）或从后退缓存恢复（pageshow persisted）时，
 *     清空授权码并重置全部子面板（换 key 丢弃缓存数据），避免敏感内容在缓存状态复现。
 *   - 提案、公开留言、私密线索都在同一后台里处理；通过/驳回/撤回都必须填写理由。
 *   - “批准”只改变审核结论，不直接发布：页面明确提示仍需受控发布流程。
 */
import { computed, KeepAlive, nextTick, onBeforeUnmount, onMounted, reactive, ref, shallowRef } from 'vue'
import UiButton from '../components/ui/UiButton.vue'
import UiTabs from '../components/ui/UiTabs.vue'
import ModerationProposalPanel from './ModerationProposalPanel.vue'
import ModerationMessagesPanel from './ModerationMessagesPanel.vue'
import {
  AdminAuthError,
  AdminApiError,
  listContributions,
  normalizeAdminToken,
  scrubSecret
} from './moderationApi.js'

const TABS = Object.freeze([
  { id: 'proposals', label: '提案审核' },
  { id: 'messages', label: '留言' },
  { id: 'clues', label: '线索' }
])

// 授权码：组件内存唯一副本。shallowRef 避免不必要的深层代理。
const token = shallowRef('')
const gateDraft = ref('')
const gateInput = ref(null)
const workspaceRef = ref(null)
const gateError = ref('')
const gateBusy = ref(false)

// locked（未授权）| verifying（正在向服务端验证授权）| unlocked（已确认授权）
const sessionState = ref('locked')
const sessionEpoch = ref(0) // 每次换授权码/退出都自增，子面板据此丢弃旧数据
const activeTab = ref('proposals')
const notice = ref('')
const verifiedNote = ref('')
let unmounted = false
let verifyController = null

const dialogRegion = reactive({ text: '' })

const isUnlocked = computed(() => sessionState.value === 'unlocked')
const isVerifying = computed(() => sessionState.value === 'verifying')
const tokenPreview = computed(() => {
  // 仅显示长度，不显示任何字符，避免肩窥。
  const n = token.value.length
  return n ? `${n} 位` : ''
})

function focusGate() {
  nextTick(() => {
    const el = gateInput.value
    if (!el) return
    el.focus()
    if (typeof el.select === 'function') el.select()
  })
}

function announce(text) {
  dialogRegion.text = ''
  nextTick(() => {
    dialogRegion.text = text
  })
}

function clearSecretState() {
  verifyController?.abort()
  verifyController = null
  gateBusy.value = false
  token.value = ''
  gateDraft.value = ''
  verifiedNote.value = ''
  sessionState.value = 'locked'
  sessionEpoch.value += 1
  notice.value = ''
  activeTab.value = 'proposals'
}

/**
 * 提交授权码：
 *  1) 本地格式校验（32–4096 可打印 ASCII，服务端同标准）；
 *  2) 立即清空输入框，仅把候选值留在闭包内；
 *  3) 调一次只读列表接口验证；成功才写入内存并显示“授权已确认”。
 *  4) 401/403 → 授权码无效；网络/5xx → 服务不可用（不误报授权码错误）。
 */
async function unlock(event) {
  if (event && typeof event.preventDefault === 'function') event.preventDefault()
  if (gateBusy.value) return
  gateError.value = ''
  let candidate = ''
  try {
    candidate = normalizeAdminToken(gateDraft.value)
  } catch (error) {
    gateError.value = error instanceof AdminAuthError ? error.message : '授权码格式无效。'
    gateDraft.value = ''
    focusGate()
    return
  }
  // 输入框立即清空，屏幕上不再保留明文。
  gateDraft.value = ''
  gateBusy.value = true
  sessionState.value = 'verifying'
  verifiedNote.value = ''
  announce('正在验证授权，请稍候。')
  verifyController?.abort()
  const controller = new AbortController()
  verifyController = controller
  try {
    await listContributions({ token: candidate, status: 'pending', limit: 1, signal: controller.signal })
    if (unmounted || controller.signal.aborted) return
    token.value = candidate
    candidate = ''
    sessionEpoch.value += 1
    sessionState.value = 'unlocked'
    verifiedNote.value = `授权已确认（${tokenPreview.value}）`
    announce('授权已确认，可以开始审核。')
    nextTick(() => {
      const el = workspaceRef.value
      if (el && typeof el.focus === 'function') el.focus()
    })
  } catch (error) {
    if (unmounted || (error && error.name === 'AbortError')) return
    sessionState.value = 'locked'
    if (error instanceof AdminAuthError || (error instanceof AdminApiError && error.kind === 'auth')) {
      // 401/403：授权码无效或过期，不保留任何内容。
      candidate = ''
      gateError.value = scrubSecret(
        (error instanceof Error && error.message) || '授权码无效或已过期，请重新输入。',
        token.value
      )
    } else {
      // 网络或服务端故障：不是授权码错误，保留输入让用户稍后直接重试。
      gateDraft.value = candidate
      candidate = ''
      gateError.value = scrubSecret(
        (error instanceof Error && error.message) || '管理服务暂时不可用，请稍后重试。',
        token.value
      )
    }
    announce(gateError.value)
    focusGate()
  } finally {
    if (!unmounted) gateBusy.value = false
    if (verifyController === controller) verifyController = null
  }
}

/** 退出：抹掉授权码并重置所有子面板状态。 */
function lock({ reason = '' } = {}) {
  // 先拿旧授权码做脱敏，再清空，确保提示里不会残留任何片段。
  const previous = token.value
  clearSecretState()
  gateError.value = reason ? scrubSecret(reason, previous) : ''
  announce('已退出审核台并清除授权码。')
  focusGate()
}

/** 子面板报告鉴权失败（401/403）：立刻清除并回到输入授权码状态。 */
function onAuthFailure(error) {
  if (unmounted) return
  let message = '授权码无效或已过期，请重新输入。'
  if (error instanceof AdminAuthError && error.message) message = scrubSecret(error.message, token.value)
  else if (error instanceof AdminApiError && error.message) message = scrubSecret(error.message, token.value)
  lock({ reason: message })
}

function onNotice(text) {
  if (typeof text === 'string' && text) notice.value = text
}

/*
 * 页面隐藏或进入后退缓存（bfcache）时立即抹掉内存敏感状态；
 * 从 bfcache 恢复（pageshow.persisted）时再强制回到授权关卡，
 * 保证浏览器后退/前进不会复原已确认授权的界面与旧数据。
 */
function onPageHide() {
  if (token.value || gateDraft.value || sessionState.value !== 'locked') {
    clearSecretState()
    gateError.value = '页面已离开，授权已清除，请重新输入授权码。'
  }
}

function onPageShow(event) {
  if (event && event.persisted && sessionState.value !== 'locked') {
    clearSecretState()
    gateError.value = '页面已从缓存恢复，授权已清除，请重新输入授权码。'
    focusGate()
  }
}

onMounted(() => {
  if (typeof window !== 'undefined') {
    window.addEventListener('pagehide', onPageHide)
    window.addEventListener('pageshow', onPageShow)
  }
})

onBeforeUnmount(() => {
  unmounted = true
  verifyController?.abort()
  verifyController = null
  if (typeof window !== 'undefined') {
    window.removeEventListener('pagehide', onPageHide)
    window.removeEventListener('pageshow', onPageShow)
  }
  token.value = ''
  gateDraft.value = ''
  verifiedNote.value = ''
})
</script>

<template>
  <div class="mod">
    <div class="wrap mod__wrap">
      <header class="mod__intro">
        <p class="mod__eyebrow">管理员审核台</p>
        <h1 class="mod__title">提案 · 留言 · 线索</h1>
        <p class="mod__lede">
          统一管理协作提议与公众留言。仅使用管理员授权码访问；授权码只保存在本页内存，
          退出即清除。审核决定只记录结论，不会直接发布数据。
        </p>
      </header>

      <section v-if="!isUnlocked" class="mod-gate" aria-labelledby="mod-gate-title">
        <h2 id="mod-gate-title" class="mod-gate__title">输入管理员授权码</h2>
        <p class="mod-gate__hint">
          授权码由站点维护者提供，仅用于进入本审核台。页面不会把授权码写入地址栏、
          本地存储或日志；关闭或刷新页面后需要重新输入。
        </p>
        <form class="mod-gate__form" novalidate @submit="unlock">
          <label class="mod-gate__label" for="mod-admin-token">管理员授权码</label>
          <div class="mod-gate__row">
            <input
              id="mod-admin-token"
              ref="gateInput"
              v-model="gateDraft"
              class="mod-gate__input"
              type="password"
              autocomplete="off"
              autocapitalize="off"
              autocorrect="off"
              spellcheck="false"
              inputmode="text"
              :disabled="isVerifying"
              :aria-invalid="gateError ? 'true' : undefined"
              aria-describedby="mod-gate-hint mod-gate-error"
              placeholder="粘贴或输入授权码"
            />
            <UiButton type="submit" variant="primary" :loading="isVerifying" :disabled="isVerifying">
              {{ isVerifying ? '正在验证授权' : '验证并进入审核台' }}
            </UiButton>
          </div>
          <p id="mod-gate-hint" class="mod-gate__note">
            输入内容提交后立即清空，不会留存明文；验证通过前不会读取任何审核数据。
          </p>
          <p v-if="isVerifying" class="mod-gate__note" role="status">正在验证授权，请稍候。</p>
          <p v-if="gateError" id="mod-gate-error" class="mod-gate__error" role="alert">
            {{ gateError }}
          </p>
        </form>
        <p class="mod-gate__fallback">
          没有授权码请联系站点维护者；本页仅对持有授权码的管理员开放。
        </p>
      </section>

      <template v-else>
        <div ref="workspaceRef" class="mod-bar" role="group" aria-label="会话操作" tabindex="-1">
          <span class="mod-bar__session">
            <span class="mod-bar__dot" aria-hidden="true" />
            {{ verifiedNote || `授权已确认（${tokenPreview}）` }}
          </span>
          <span v-if="notice" class="mod-bar__notice" role="status">{{ notice }}</span>
          <UiButton variant="quiet" size="sm" @click="lock()">退出并清除授权码</UiButton>
        </div>

        <UiTabs v-model="activeTab" :items="TABS" label="审核台分区">
          <template #proposals>
            <KeepAlive>
              <ModerationProposalPanel
                v-if="activeTab === 'proposals'"
                :key="`proposals-${sessionEpoch}`"
                :token="token"
                @auth-failure="onAuthFailure"
                @notice="onNotice"
              />
            </KeepAlive>
          </template>
          <template #messages>
            <KeepAlive>
              <ModerationMessagesPanel
                v-if="activeTab === 'messages'"
                :key="`messages-${sessionEpoch}`"
                :token="token"
                kind="public"
                @auth-failure="onAuthFailure"
                @notice="onNotice"
              />
            </KeepAlive>
          </template>
          <template #clues>
            <KeepAlive>
              <ModerationMessagesPanel
                v-if="activeTab === 'clues'"
                :key="`clues-${sessionEpoch}`"
                :token="token"
                kind="private"
                @auth-failure="onAuthFailure"
                @notice="onNotice"
              />
            </KeepAlive>
          </template>
        </UiTabs>
      </template>

      <p class="visually-hidden" role="status" aria-live="polite">{{ dialogRegion.text }}</p>

      <footer class="mod__foot">
        <p>
          审核通过不代表数据已发布。公开数据仍须经过拓扑核验与受控发布流程；
          本页只负责审核结论与沟通回复。
        </p>
      </footer>
    </div>
  </div>
</template>

<style scoped>
.mod {
  padding-block: var(--space-8) var(--space-16);
}

.mod__wrap {
  max-width: 1320px;
  display: flex;
  flex-direction: column;
  gap: var(--space-6);
}

.mod__intro {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  max-width: 68ch;
}

.mod__eyebrow {
  margin: 0;
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  letter-spacing: var(--tracking-caps);
  text-transform: uppercase;
  color: var(--color-accent-strong);
}

.mod__title {
  font-family: var(--font-serif);
  font-size: var(--text-2xl);
  line-height: var(--leading-tight);
}

.mod__lede {
  color: var(--color-text-secondary);
  font-size: var(--text-sm);
  line-height: var(--leading-snug);
}

/* ---------- 授权码关卡 ---------- */
.mod-gate {
  border: var(--border-width-strong) solid var(--color-border-strong);
  border-radius: var(--radius-card);
  background: var(--color-surface-raised);
  box-shadow: var(--shadow-soft);
  padding: var(--space-6);
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  max-width: 620px;
}

.mod-gate__title {
  font-size: var(--text-xl);
}

.mod-gate__hint,
.mod-gate__note,
.mod-gate__fallback {
  margin: 0;
  font-size: var(--text-xs);
  line-height: var(--leading-snug);
  color: var(--color-text-muted);
}

.mod-gate__form {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.mod-gate__label {
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-secondary);
}

.mod-gate__row {
  display: flex;
  gap: var(--space-2);
  align-items: stretch;
}

.mod-gate__input {
  flex: 1 1 auto;
  min-width: 0;
  min-height: var(--control-height-lg);
  padding: 0 var(--space-3);
  border: var(--border-width-strong) solid var(--color-border-control);
  border-radius: var(--radius-control);
  background: var(--color-surface-sunken);
  color: var(--color-text);
  font-family: var(--font-mono);
  font-size: var(--text-sm);
  letter-spacing: 0.04em;
}

.mod-gate__input:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: var(--focus-ring-offset);
}

.mod-gate__input[aria-invalid="true"] {
  border-color: var(--color-danger-line);
}

.mod-gate__input:disabled {
  color: var(--color-text-muted);
  cursor: progress;
}

.mod-gate__error {
  margin: 0;
  font-size: var(--text-sm);
  font-weight: var(--font-weight-medium);
  color: var(--color-danger-text);
}

/* ---------- 会话条 ---------- */
.mod-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2) var(--space-4);
  padding: var(--space-2) var(--space-3);
  border: var(--border-width) solid var(--color-border-strong);
  border-radius: var(--radius-md);
  background: var(--color-surface-sunken);
}

.mod-bar__session {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-secondary);
}

.mod-bar__dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--color-accent);
  box-shadow: 0 0 0 2px var(--color-accent-wash-strong);
}

.mod-bar__notice {
  font-size: var(--text-xs);
  color: var(--color-accent-strong);
  min-width: 0;
  flex: 1 1 240px;
}

.mod-bar :deep(.ui-btn) {
  margin-left: auto;
}

.mod__foot {
  border-top: var(--border-width) solid var(--color-border);
  padding-top: var(--space-4);
  font-size: var(--text-xs);
  color: var(--color-text-muted);
  line-height: var(--leading-snug);
  max-width: 78ch;
}

@media (max-width: 640px) {
  .mod-gate__row {
    flex-direction: column;
    align-items: stretch;
  }
}

@media (forced-colors: active) {
  .mod-bar__dot {
    background: Highlight;
  }
}
</style>
