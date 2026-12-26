<script setup>
import { ref, watch, nextTick, onMounted, onBeforeUnmount } from 'vue'

const props = defineProps({ fallbackFocus: { type: Object, default: null } })
const levelLabels = { province: '省级', prefecture: '地级', county: '县级' }
// 响应慢：1.2s 后追加提示；超时：12s 中止并给出可重试的错误
const SLOW_HINT_MS = 1200
const TIMEOUT_MS = 12000
const open = ref(false)
const query = ref('')
const results = ref([])
const state = ref('idle')
const active = ref(-1)
const errorMessage = ref('')
const retryToken = ref(0)
const slow = ref(false)
const input = ref(null)
const dialog = ref(null)
const trigger = ref(null)
let previousFocus = null
let requestId = 0
let lockedBodyOverflow = null

function canFocus(element) {
  return element instanceof HTMLElement && element.isConnected && !element.matches(':disabled') &&
    !element.closest('[inert], [aria-hidden="true"]') && element.getClientRects().length > 0 &&
    getComputedStyle(element).visibility === 'visible'
}

function lockBodyScroll() {
  if (typeof document === 'undefined' || !document.body) return
  if (lockedBodyOverflow === null) lockedBodyOverflow = document.body.style.overflow
  document.body.style.overflow = 'hidden'
}

function unlockBodyScroll() {
  if (typeof document === 'undefined' || !document.body || lockedBodyOverflow === null) return
  document.body.style.overflow = lockedBodyOverflow
  lockedBodyOverflow = null
}

function show(event) {
  if (open.value) return
  previousFocus = event?.currentTarget || document.activeElement
  open.value = true
  lockBodyScroll()
  nextTick(() => input.value?.focus())
}

function close() {
  if (!open.value) return
  open.value = false
  requestId++
  unlockBodyScroll()
  nextTick(() => {
    const target = [previousFocus, trigger.value, props.fallbackFocus].find(canFocus)
    target?.focus()
  })
}

function isEditable(target) {
  return target instanceof Element && Boolean(target.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"]), [role="textbox"]'))
}

function onGlobalKey(event) {
  if (event.key === 'Escape' && open.value) {
    event.preventDefault()
    close()
  } else if (!event.defaultPrevented && !open.value && (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && event.key.toLowerCase() === 'k' && !event.isComposing && !isEditable(event.target) &&
    ![...document.querySelectorAll('[role="dialog"], [role="alertdialog"], dialog[open]')].some(element =>
      element.getClientRects().length > 0 && getComputedStyle(element).visibility === 'visible')) {
    event.preventDefault()
    show()
  }
}

function hrefFor(item) {
  const params = new URLSearchParams({
    year: String(item.year ?? ''),
    province: String(item.provinceCode ?? ''),
    level: String(item.level ?? ''),
    featureId: String(item.featureId ?? '')
  })
  return `/atlas/?${params.toString()}`
}

function retrySearch() {
  retryToken.value += 1
}

// 与 src/atlas/displayCarriers.js 登记的候选年一致；仅用于决定是否按需加载过滤表。
// 212 个 featureId 列表只存在于该模块内，绝不在首屏/组件顶层静态引入。
const CARRIER_YEARS = new Set([1980, 1981, 1982, 1983, 1984, 1985, 1986, 1987, 1988, 1989, 1997])

// 仅看结构字段（level / year），不看名称、后缀或行政区划码
function hasCandidateCarrierRow(rows) {
  return rows.some(row => {
    if (!row || typeof row !== 'object') return false
    if (typeof row.level !== 'string' || row.level.trim().toLowerCase() !== 'prefecture') return false
    const year = typeof row.year === 'number'
      ? (Number.isInteger(row.year) ? row.year : null)
      : (typeof row.year === 'string' && /^\d{4}$/.test(row.year.trim()) ? Number(row.year.trim()) : null)
    return year !== null && CARRIER_YEARS.has(year)
  })
}

function onInputKey(event) {
  if (event.isComposing) return
  const count = results.value.length
  if (event.key === 'ArrowDown' && count) {
    event.preventDefault()
    active.value = (active.value + 1) % count
  } else if (event.key === 'ArrowUp' && count) {
    event.preventDefault()
    active.value = (active.value - 1 + count) % count
  } else if (event.key === 'Enter' && active.value >= 0 && results.value[active.value]) {
    event.preventDefault()
    window.location.assign(hrefFor(results.value[active.value]))
  }
}

function trapFocus(event) {
  if (event.key !== 'Tab' || !dialog.value) return
  const elements = [...dialog.value.querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), a[href]')]
    .filter(element => element.getClientRects().length)
  if (!elements.length) return
  const first = elements[0]
  const last = elements[elements.length - 1]
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault()
    last.focus()
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault()
    first.focus()
  }
}

watch([open, query, retryToken], ([visible, text], _, onCleanup) => {
  const id = ++requestId
  // 切换查询/重试时立即清空旧结果，避免过期命中伪装成新查询的结果
  results.value = []
  active.value = -1
  errorMessage.value = ''
  slow.value = false
  const trimmed = String(text || '').trim()
  if (!visible || !trimmed) {
    state.value = 'idle'
    return
  }
  state.value = 'loading'
  const controller = new AbortController()
  let settled = false
  let timedOut = false
  const settle = () => {
    settled = true
    clearTimeout(slowTimer)
    clearTimeout(timeoutTimer)
    slow.value = false
  }
  const slowTimer = setTimeout(() => {
    if (!settled && id === requestId) slow.value = true
  }, SLOW_HINT_MS)
  const timeoutTimer = setTimeout(() => {
    if (settled || id !== requestId) return
    timedOut = true
    controller.abort()
  }, TIMEOUT_MS)
  const timer = setTimeout(async () => {
    try {
      // 无年稳定接口：范围由服务端处理（phase 自动单年 1999；full 走全史索引），单请求不扇出。
      const params = new URLSearchParams({ q: trimmed })
      const response = await fetch(`/api/search?${params}`, {
        signal: controller.signal,
        cache: 'no-store',
        credentials: 'same-origin',
        headers: { Accept: 'application/json' }
      })
      let data = null
      try { data = await response.json() } catch { data = null }
      // 过期响应：只有最后一次请求能落地
      if (id !== requestId) return
      if (response.status === 503) {
        settle()
        errorMessage.value = '查找服务尚未就绪，请稍后重试。'
        state.value = 'error'
        return
      }
      if (!response.ok || !data || !Array.isArray(data.results)) {
        settle()
        errorMessage.value = '查找暂时不可用，请稍后重试。'
        state.value = 'error'
        return
      }
      let rows = data.results
      if (hasCandidateCarrierRow(rows)) {
        // 仅成功且含候选年地级行时才按需加载：对原始 row 精确匹配 featureId+year+level，
        // 同码普通历史行、其它年份/层级以及名称相近的行都不会被误删。
        const { isDisplayOnlyPrefecture } = await import('../atlas/displayCarriers.js')
        if (id !== requestId) return
        if (timedOut) {
          settle()
          errorMessage.value = '查找超时，请稍后重试。'
          state.value = 'error'
          return
        }
        rows = rows.filter(row => !isDisplayOnlyPrefecture(row))
      }
      settle()
      results.value = rows
      active.value = rows.length ? 0 : -1
      /* 过滤后为空按“无结果”展示，避免出现空列表却宣称有结果的误报 */
      state.value = rows.length ? 'results' : 'empty'
    } catch (error) {
      if (id !== requestId) return
      settle()
      if (error && error.name === 'AbortError' && !timedOut) return
      if (timedOut) {
        errorMessage.value = '查找超时，请稍后重试。'
        state.value = 'error'
        return
      }
      errorMessage.value = '查找暂时不可用，请稍后重试。'
      state.value = 'error'
    }
  }, 250)
  onCleanup(() => {
    clearTimeout(timer)
    clearTimeout(slowTimer)
    clearTimeout(timeoutTimer)
    settled = true
    controller.abort()
  })
}, { flush: 'sync' })

watch(active, index => {
  if (index >= 0) nextTick(() => document.getElementById(`quick-search-option-${index}`)?.scrollIntoView({ block: 'nearest' }))
})

onMounted(() => document.addEventListener('keydown', onGlobalKey))
onBeforeUnmount(() => {
  requestId++
  unlockBodyScroll()
  document.removeEventListener('keydown', onGlobalKey)
})
</script>

<template>
  <button
    ref="trigger"
    class="quick-search-trigger"
    type="button"
    aria-label="打开快速查找"
    aria-keyshortcuts="Control+K Meta+K"
    @click="show"
  >
    <svg viewBox="0 0 24 24" fill="none" aria-hidden="true" focusable="false"><circle cx="10.8" cy="10.8" r="6.5"/><path d="m16 16 4.2 4.2"/></svg>
    <span class="trigger-label">快速查找</span><kbd>Ctrl K</kbd>
  </button>
  <Teleport to="body">
    <div v-if="open" class="quick-search-overlay" @click.self="close">
      <section
        ref="dialog"
        class="quick-search-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="quick-search-title"
        aria-describedby="quick-search-hint"
        @keydown="trapFocus"
      >
        <div class="dialog-heading">
          <div>
            <span class="eyebrow">CTA MAP · SEARCH</span>
            <h2 id="quick-search-title">快速查找</h2>
            <small id="quick-search-hint">直接按名称或代码查找</small>
          </div>
          <button class="close-button" type="button" aria-label="关闭快速查找" @click="close"><span aria-hidden="true">×</span></button>
        </div>
        <div class="search-controls">
          <label class="query-field">
            <span class="visually-hidden">名称或代码</span>
            <svg viewBox="0 0 24 24" fill="none" aria-hidden="true" focusable="false"><circle cx="10.8" cy="10.8" r="6.5"/><path d="m16 16 4.2 4.2"/></svg>
            <input
              ref="input"
              v-model="query"
              type="search"
              placeholder="输入地名或行政区划码"
              autocomplete="off"
              role="combobox"
              aria-autocomplete="list"
              aria-haspopup="listbox"
              :aria-expanded="state === 'results' ? 'true' : 'false'"
              aria-controls="quick-search-results"
              :aria-activedescendant="active >= 0 ? `quick-search-option-${active}` : undefined"
              @keydown="onInputKey"
            >
          </label>
        </div>
        <div class="results-area" aria-live="polite" :aria-busy="state === 'loading' ? 'true' : 'false'">
          <p v-if="state === 'idle'" class="status">输入地名或行政区划码，直接查找。</p>
          <p v-else-if="state === 'loading'" class="status" data-testid="quicksearch-loading">{{ slow ? '正在查找… 网络较慢，仍在查找，请稍候。' : '正在查找…' }}</p>
          <p v-else-if="state === 'empty'" class="status" data-testid="quicksearch-empty">没有找到相关结果，试试其他名称或代码。 <button type="button" class="year-retry" @click="retrySearch">重试查找</button></p>
          <p v-else-if="state === 'error'" class="status status--error" data-testid="quicksearch-error">{{ errorMessage || '查找暂时不可用，请稍后重试。' }} <button type="button" class="year-retry" @click="retrySearch">重试查找</button></p>
          <ul v-else id="quick-search-results" class="results-list" role="listbox" aria-label="查找结果">
            <li v-for="(item, index) in results" :id="`quick-search-option-${index}`" :key="`${item.featureId ?? item.code ?? 'item'}-${item.year ?? ''}-${index}`" role="option" :aria-selected="active === index ? 'true' : 'false'" :class="{ selected: active === index }" @mouseenter="active = index">
              <a :href="hrefFor(item)" :data-hit-year="item.year ?? ''" :data-feature-id="item.featureId ?? ''" @focus="active = index"><span class="result-main"><strong>{{ item.name }}</strong><small>{{ levelLabels[item.level] || '层级未注明' }} · {{ item.provinceName || '行政区划' }}<template v-if="item.code"> · {{ item.code }}</template></small></span><span class="result-meta">{{ item.year !== undefined && item.year !== null && String(item.year).trim() !== '' ? `${item.year} 年` : '年份未注明' }} <span aria-hidden="true">↗</span></span></a>
            </li>
          </ul>
        </div>
        <div class="dialog-footer"><span>↑ ↓ 选择　↵ 打开</span><span>Esc 关闭</span></div>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.quick-search-trigger {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-height: var(--control-height);
  padding: 0 10px 0 12px;
  border: var(--border-width) solid var(--color-border-control);
  border-radius: var(--radius-pill);
  background: var(--color-surface-raised);
  color: var(--color-text);
  font: inherit;
  font-size: 13px;
  font-weight: var(--font-weight-semibold);
  line-height: 1.2;
  white-space: nowrap;
  cursor: pointer;
  transition: border-color var(--duration-fast) var(--ease-standard),
    color var(--duration-fast) var(--ease-standard),
    background-color var(--duration-fast) var(--ease-standard);
}

.quick-search-trigger:hover {
  border-color: var(--color-accent);
  color: var(--color-accent-strong);
}

.quick-search-trigger:active {
  border-color: var(--color-accent-strong);
  background: var(--color-accent-wash);
}

.quick-search-trigger svg,
.query-field svg {
  width: 18px;
  height: 18px;
  flex: none;
  stroke: currentColor;
  stroke-width: 1.8;
  stroke-linecap: round;
}

.trigger-label {
  font-size: 13px;
  font-weight: var(--font-weight-semibold);
}

.quick-search-trigger kbd {
  padding: 2px 5px;
  border: var(--border-width) solid var(--color-border-strong);
  border-radius: var(--radius-xs);
  background: var(--color-surface-sunken);
  color: var(--color-text-muted);
  font-family: var(--font-mono);
  font-size: 11px;
  line-height: 1.4;
  white-space: nowrap;
}

.quick-search-overlay {
  position: fixed;
  inset: 0;
  z-index: var(--z-modal);
  display: flex;
  align-items: flex-start;
  justify-content: center;
  padding: clamp(16px, 8vh, 72px) 16px 24px;
  background: var(--color-surface-overlay);
  overflow-y: auto;
  overscroll-behavior: contain;
}

.quick-search-dialog {
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
  width: min(100%, 620px);
  max-height: calc(100vh - 96px);
  max-height: calc(100dvh - clamp(16px, 8vh, 72px) - 24px);
  overflow: hidden;
  border: var(--border-width) solid var(--color-border);
  border-radius: var(--radius-dialog);
  background: var(--color-surface);
  color: var(--color-text);
  box-shadow: var(--shadow-overlay);
  font-family: var(--font-sans);
}

.dialog-heading {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-4);
  padding: 22px 24px 14px;
}

.dialog-heading > div {
  min-width: 0;
}

.eyebrow {
  display: block;
  color: var(--color-accent-strong);
  font-size: 11px;
  font-weight: var(--font-weight-bold);
  letter-spacing: 0.16em;
}

.dialog-heading h2 {
  margin: 4px 0 0;
  font-family: var(--font-serif);
  font-size: 22px;
  line-height: 1.3;
}

.dialog-heading small {
  display: block;
  margin-top: 4px;
  color: var(--color-text-muted);
  font-size: 12.5px;
}

.close-button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  width: 40px;
  height: 40px;
  padding: 0;
  border: var(--border-width) solid var(--color-border);
  border-radius: 50%;
  background: var(--color-surface-sunken);
  color: var(--color-text-secondary);
  font: inherit;
  font-size: 22px;
  line-height: 1;
  cursor: pointer;
  transition: border-color var(--duration-fast) var(--ease-standard),
    background-color var(--duration-fast) var(--ease-standard),
    color var(--duration-fast) var(--ease-standard);
}

.close-button:hover {
  border-color: var(--color-border-control);
  background: var(--color-surface-raised);
  color: var(--color-text);
}

.search-controls {
  display: flex;
  gap: 10px;
  padding: 0 24px 16px;
}

.query-field {
  display: flex;
  align-items: center;
  gap: 9px;
  flex: 1;
  min-width: 0;
  height: 48px;
  padding: 0 13px;
  border: var(--border-width) solid var(--color-border-control);
  border-radius: var(--radius-control);
  background: var(--color-surface-raised);
  color: var(--color-accent-strong);
  transition: border-color var(--duration-fast) var(--ease-standard),
    box-shadow var(--duration-fast) var(--ease-standard);
}

.query-field:focus-within {
  border-color: var(--color-accent);
  box-shadow: 0 0 0 3px var(--color-accent-wash-strong);
}

.query-field input {
  width: 100%;
  min-width: 0;
  margin: 0;
  padding: 0;
  border: 0;
  outline: none;
  background: transparent;
  color: var(--color-text);
  font: inherit;
  /* 16px 避免 iOS Safari 聚焦时自动放大页面 */
  font-size: 16px;
  line-height: 1.4;
  caret-color: var(--color-seal);
}

.query-field input::placeholder {
  color: var(--color-text-placeholder);
  opacity: 1;
}

.year-retry {
  padding: 0 2px;
  border: 0;
  background: none;
  color: var(--color-accent-strong);
  font: inherit;
  text-decoration: underline;
  text-underline-offset: 0.18em;
  cursor: pointer;
}

.year-retry:hover {
  color: var(--color-accent);
}

.results-area {
  flex: 1 1 auto;
  min-height: 140px;
  overflow-y: auto;
  overscroll-behavior: contain;
  border-top: var(--border-width) solid var(--color-hairline);
  -webkit-overflow-scrolling: touch;
}

.status {
  margin: 0;
  padding: 32px 24px;
  color: var(--color-text-muted);
  text-align: center;
  font-size: 14px;
  line-height: 1.65;
  text-wrap: pretty;
}

.status--error {
  color: var(--color-text-secondary);
}

.results-list {
  margin: 0;
  padding: 6px;
  list-style: none;
}

.results-list li {
  border-radius: var(--radius-control);
}

.results-list li.selected,
.results-list li:hover {
  background: var(--color-accent-wash-strong);
}

.results-list a {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  min-height: var(--target-touch);
  padding: 10px 12px;
  border-radius: var(--radius-control);
  color: var(--color-text);
}

.results-list a:hover {
  color: var(--color-text);
}

.result-main {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.result-main strong {
  font-size: 15px;
  font-weight: var(--font-weight-semibold);
  overflow-wrap: anywhere;
}

.result-main small {
  color: var(--color-text-muted);
  font-size: 12px;
  overflow-wrap: anywhere;
}

.result-meta {
  flex: none;
  color: var(--color-accent-strong);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.result-meta span {
  margin-left: 6px;
  color: var(--color-accent);
  font-size: 16px;
}

.dialog-footer {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 8px 12px;
  padding: 10px 24px 12px;
  border-top: var(--border-width) solid var(--color-hairline);
  color: var(--color-text-muted);
  font-size: 12px;
}

.visually-hidden {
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

.quick-search-trigger:focus-visible,
.quick-search-dialog button:focus-visible,
.quick-search-dialog a:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: var(--focus-ring-offset);
}

.query-field input:focus-visible {
  outline: none;
}

@media (max-width: 1200px) {
  .quick-search-trigger {
    gap: 7px;
    padding: 0 10px;
  }
}

@media (max-width: 520px) {
  .trigger-label,
  .quick-search-trigger kbd {
    display: none;
  }

  .quick-search-trigger {
    padding: 0 9px;
  }

  .quick-search-overlay {
    padding: 10px;
  }

  .quick-search-dialog {
    max-height: calc(100vh - 20px);
    max-height: calc(100dvh - 20px);
    border-radius: var(--radius-lg);
  }

  .dialog-heading {
    padding: 16px 16px 12px;
  }

  .dialog-heading h2 {
    font-size: 19px;
  }

  .close-button {
    width: var(--target-touch);
    height: var(--target-touch);
  }

  .search-controls {
    padding: 0 16px 12px;
  }

  .query-field {
    height: 46px;
    padding: 0 10px;
  }

  .results-area {
    min-height: 120px;
  }

  .status {
    padding: 24px 16px;
    font-size: 13.5px;
  }

  .results-list {
    padding: 4px;
  }

  .results-list a {
    padding: 10px;
  }

  .result-main strong {
    font-size: 14.5px;
  }

  .dialog-footer {
    padding: 10px 16px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .quick-search-trigger,
  .close-button,
  .query-field {
    transition: none;
  }
}

@media (forced-colors: active) {
  .query-field:focus-within {
    outline: 2px solid Highlight;
    outline-offset: 2px;
  }

  .results-list li.selected {
    outline: 1px solid Highlight;
    outline-offset: -1px;
  }
}
</style>
