<script setup>
import { computed, ref, watch, nextTick, onMounted, onBeforeUnmount } from 'vue'
import { fetchYears } from '../atlas/api.js'

const props = defineProps({ fallbackFocus: { type: Object, default: null } })
const levelLabels = { province: '省级', prefecture: '地级', county: '县级' }
const validYear = value => {
  const text = value === null || value === undefined ? '' : String(value).trim()
  if (!/^\d{4}$/.test(text)) return null
  const year = Number(text)
  return year >= 1949 && year <= 2026 ? year : null
}
const readUrlYear = () => validYear(new URLSearchParams(window.location.search).get('year'))
const explicitUrlYear = ref(readUrlYear())
const open = ref(false)
const query = ref('')
const results = ref([])
const state = ref('idle')
const active = ref(-1)
const input = ref(null)
const dialog = ref(null)
const trigger = ref(null)
const availableYears = ref([])
const yearLookup = ref('loading')
const yearError = ref('')
const retryToken = ref(0)
const searchYear = computed(() => {
  const options = availableYears.value
  if (!options.length) return null
  const explicit = explicitUrlYear.value
  return explicit !== null && options.includes(explicit) ? explicit : options[0]
})
const yearScopeLabel = computed(() => (
  yearLookup.value === 'ok' && availableYears.value.length === 1
    ? `当前仅提供 ${availableYears.value[0]} 年数据`
    : '直接按名称或代码查找'
))
let previousFocus = null
let requestId = 0
let yearController = null
let disposed = false

function normalizeYears(raw) {
  const out = []
  for (const item of Array.isArray(raw) ? raw : []) {
    const year = validYear(item)
    if (year !== null && !out.includes(year)) out.push(year)
  }
  return out.sort((a, b) => b - a)
}

async function loadYears() {
  yearLookup.value = 'loading'
  yearError.value = ''
  yearController?.abort()
  yearController = new AbortController()
  try {
    const raw = await fetchYears(yearController.signal)
    if (disposed) return
    const options = normalizeYears(raw)
    if (!options.length) throw new Error('年份列表为空')
    availableYears.value = options
    yearLookup.value = 'ok'
  } catch (error) {
    if (error?.name === 'AbortError' || disposed) return
    availableYears.value = []
    yearLookup.value = 'error'
    yearError.value = error?.message ? `年份列表暂不可用：${error.message}` : '年份列表暂不可用'
  }
}

function retryYears() {
  loadYears()
}

function retrySearch() {
  if (yearLookup.value === 'error' || !availableYears.value.length) {
    loadYears()
    return
  }
  retryToken.value += 1
}

function onUrlChange() {
  explicitUrlYear.value = readUrlYear()
}

function canFocus(element) {
  return element instanceof HTMLElement && element.isConnected && !element.matches(':disabled') &&
    !element.closest('[inert], [aria-hidden="true"]') && element.getClientRects().length > 0 &&
    getComputedStyle(element).visibility === 'visible'
}

function show(event) {
  if (open.value) return
  previousFocus = event?.currentTarget || document.activeElement
  open.value = true
  if (yearLookup.value === 'error') loadYears()
  nextTick(() => input.value?.focus())
}

function close() {
  if (!open.value) return
  open.value = false
  requestId++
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
    year: String(item.year ?? searchYear.value ?? ''),
    province: String(item.provinceCode ?? ''),
    level: String(item.level ?? ''),
    featureId: String(item.featureId ?? '')
  })
  return `/atlas/?${params.toString()}`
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

watch([open, query, searchYear, yearLookup, retryToken], ([visible, text, selectedYear, lookup], _, onCleanup) => {
  const id = ++requestId
  results.value = []
  active.value = -1
  const trimmed = String(text || '').trim()
  if (!visible || !trimmed) {
    state.value = 'idle'
    return
  }
  if (lookup === 'loading') {
    state.value = 'year-loading'
    return
  }
  if (lookup === 'error' || selectedYear === null) {
    state.value = 'year-unavailable'
    return
  }
  state.value = 'loading'
  const controller = new AbortController()
  const timer = setTimeout(async () => {
    try {
      // 当前稳定接口：按真实可用年份自动取一个年（phase 为 1999），单请求，不逐年扇出。
      // full 跨年后端口径等待下一工位路由后在此替换稳定接口。
      const params = new URLSearchParams({ year: String(selectedYear), q: trimmed })
      const response = await fetch(`/api/search?${params}`, { signal: controller.signal })
      if (!response.ok) throw new Error('Search failed')
      const data = await response.json()
      if (id !== requestId) return
      results.value = Array.isArray(data.results) ? data.results : []
      active.value = results.value.length ? 0 : -1
      state.value = results.value.length ? 'results' : 'empty'
    } catch (error) {
      if (error.name === 'AbortError' || id !== requestId) return
      state.value = 'error'
    }
  }, 250)
  onCleanup(() => {
    clearTimeout(timer)
    controller.abort()
  })
}, { flush: 'sync' })

watch(active, index => {
  if (index >= 0) nextTick(() => document.getElementById(`quick-search-option-${index}`)?.scrollIntoView({ block: 'nearest' }))
})

onMounted(() => {
  document.addEventListener('keydown', onGlobalKey)
  window.addEventListener('ctamap:url-change', onUrlChange)
  loadYears()
})
onBeforeUnmount(() => {
  disposed = true
  requestId++
  yearController?.abort()
  document.removeEventListener('keydown', onGlobalKey)
  window.removeEventListener('ctamap:url-change', onUrlChange)
})
</script>

<template>
  <button ref="trigger" class="quick-search-trigger" type="button" aria-label="打开快速查找" aria-keyshortcuts="Control+K Meta+K" @click="show">
    <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><circle cx="10.8" cy="10.8" r="6.5"/><path d="m16 16 4.2 4.2"/></svg>
    <span class="trigger-label">快速查找</span><kbd>Ctrl K</kbd>
  </button>
  <Teleport to="body">
    <div v-if="open" class="quick-search-overlay" @click.self="close">
      <section ref="dialog" class="quick-search-dialog" role="dialog" aria-modal="true" aria-labelledby="quick-search-title" @keydown="trapFocus">
        <div class="dialog-heading">
          <div><span class="eyebrow">CTA MAP · SEARCH</span><h2 id="quick-search-title">快速查找</h2><small>{{ yearScopeLabel }}</small></div>
          <button class="close-button" type="button" aria-label="关闭快速查找" @click="close">×</button>
        </div>
        <div class="search-controls">
          <label class="query-field"><span class="visually-hidden">名称或代码</span><svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><circle cx="10.8" cy="10.8" r="6.5"/><path d="m16 16 4.2 4.2"/></svg><input ref="input" v-model="query" type="search" placeholder="输入地名或行政区划码" autocomplete="off" role="combobox" aria-autocomplete="list" :aria-expanded="state === 'results'" aria-controls="quick-search-results" :aria-activedescendant="active >= 0 ? `quick-search-option-${active}` : undefined" @keydown="onInputKey"></label>
        </div>
        <p v-if="yearLookup === 'error'" class="year-error" role="alert" data-testid="quicksearch-year-error">
          {{ yearError }} <button type="button" class="year-retry" @click="retryYears">重试年份列表</button>
        </p>
        <div class="results-area" aria-live="polite">
          <p v-if="state === 'idle'" class="status">输入地名或行政区划码，直接查找。</p>
          <p v-else-if="state === 'year-loading'" class="status">正在确认可用年份…</p>
          <p v-else-if="state === 'loading'" class="status">正在查找…</p>
          <p v-else-if="state === 'empty'" class="status" data-testid="quicksearch-empty">没有找到相关结果，试试其他名称或代码。 <button type="button" class="year-retry" @click="retrySearch">重试查找</button></p>
          <p v-else-if="state === 'year-unavailable'" class="status" data-testid="quicksearch-year-gate">{{ yearError || '年份列表暂不可用' }} <button type="button" class="year-retry" @click="retrySearch">重试</button></p>
          <p v-else-if="state === 'error'" class="status" data-testid="quicksearch-error">查找暂时不可用，请稍后重试。 <button type="button" class="year-retry" @click="retrySearch">重试查找</button></p>
          <ul v-else id="quick-search-results" class="results-list" role="listbox" aria-label="查找结果">
            <li v-for="(item, index) in results" :id="`quick-search-option-${index}`" :key="`${item.featureId}-${index}`" role="option" :aria-selected="active === index" :class="{ selected: active === index }" @mouseenter="active = index">
              <a :href="hrefFor(item)" @focus="active = index"><span class="result-main"><strong>{{ item.name }}</strong><small>{{ levelLabels[item.level] || '层级未注明' }} · {{ item.provinceName || '行政区划' }}<template v-if="item.code"> · {{ item.code }}</template></small></span><span class="result-meta">{{ item.year ?? searchYear }} 年 <span aria-hidden="true">↗</span></span></a>
            </li>
          </ul>
        </div>
        <div class="dialog-footer"><span>↑ ↓ 选择　↵ 打开</span><span>Esc 关闭</span></div>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.quick-search-trigger{display:inline-flex;align-items:center;gap:9px;border:1px solid rgba(20,47,64,.14);border-radius:var(--radius-pill);background:#faf9f5;color:#142f40;padding:9px 13px;cursor:pointer;font:inherit;transition:border-color .2s,background .2s,color .2s}.quick-search-trigger:hover{border-color:#087f78;color:#087f78;background:#fff}.quick-search-trigger svg,.query-field svg{width:18px;height:18px;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;flex:none}.trigger-label{font-size:13px;font-weight:600}.quick-search-trigger kbd{font-family:var(--font-mono);font-size:11px;line-height:1.4;color:#788a8e;border:1px solid #dce3df;border-radius:var(--radius-xs);padding:2px 5px;white-space:nowrap}.quick-search-overlay{position:fixed;inset:0;z-index:10000;display:flex;justify-content:center;align-items:flex-start;padding:clamp(24px,12vh,120px) 16px 24px;background:rgba(10,29,40,.64);backdrop-filter:blur(4px)}.quick-search-dialog{box-sizing:border-box;width:min(100%,620px);max-height:calc(100dvh - 48px);display:flex;flex-direction:column;overflow:hidden;border:1px solid rgba(255,255,255,.7);border-radius:var(--radius-dialog);background:#faf9f5;color:#142f40;box-shadow:0 24px 80px rgba(6,26,35,.28);font-family:var(--font-sans)}.dialog-heading{display:flex;justify-content:space-between;align-items:center;padding:23px 25px 17px}.eyebrow{font-size:10px;letter-spacing:.16em;color:#087f78;font-weight:700}.dialog-heading h2{font-family:var(--font-serif);font-size:22px;line-height:1.3;margin:6px 0 0}.close-button{width:34px;height:34px;border:0;border-radius:50%;background:#e9efeb;color:#36535a;font-size:24px;line-height:1;cursor:pointer}.close-button:hover{background:#dce9eb}.search-controls{display:flex;gap:10px;padding:0 25px 16px}.query-field{flex:1;display:flex;align-items:center;gap:8px;min-width:0;height:48px;box-sizing:border-box;border:1px solid #d6e1dc;border-radius:var(--radius-control);background:#fff;padding:0 13px;color:#087f78}.query-field:focus-within{border-color:#087f78;box-shadow:0 0 0 3px rgba(8,127,120,.12)}.query-field input{width:100%;min-width:0;border:0;color:#142f40;background:transparent;font:inherit;font-size:15px}.query-field input::placeholder{color:#93a4a2}.year-error{margin:0;padding:9px 25px;background:#fff6ed;color:#854b2b;font-size:12px}.year-retry{border:0;background:none;color:inherit;text-decoration:underline;cursor:pointer;font:inherit;padding:0}.results-area{min-height:120px;overflow-y:auto;border-top:1px solid #e6ebe6}.status{margin:0;padding:35px 25px;color:#718583;text-align:center;font-size:14px}.results-list{padding:8px;margin:0;list-style:none}.results-list li{border-radius:var(--radius-control)}.results-list li.selected,.results-list li:hover{background:#e8f2ed}.results-list a{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 15px;color:inherit;text-decoration:none}.result-main{display:flex;flex-direction:column;gap:4px;min-width:0}.result-main strong{font-size:15px;overflow-wrap:anywhere}.result-main small{font-size:12px;color:#718583;overflow-wrap:anywhere}.result-meta{white-space:nowrap;color:#087f78;font-size:12px}.result-meta span{margin-left:8px;font-size:17px}.dialog-footer{display:flex;flex-wrap:wrap;justify-content:space-between;gap:12px;padding:12px 25px;border-top:1px solid #e6ebe6;color:#8a9a96;font-size:11px}.visually-hidden{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}.quick-search-trigger:focus-visible,.quick-search-dialog button:focus-visible,.quick-search-dialog a:focus-visible,.quick-search-dialog input:focus-visible{outline:2px solid var(--teal);outline-offset:2px}@media(max-width:520px){.trigger-label,.quick-search-trigger kbd{display:none}.quick-search-trigger{padding:9px}.quick-search-overlay{padding:16px 12px;align-items:flex-start}.quick-search-dialog{max-height:calc(100dvh - 32px);border-radius:var(--radius-dialog)}.dialog-heading{padding:20px 17px 15px}.search-controls{padding:0 17px 14px;gap:7px}.query-field{padding:0 10px}.year-error{padding:8px 17px}.dialog-footer{padding:11px 17px}}
</style>
