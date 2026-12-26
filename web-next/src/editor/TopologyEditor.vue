<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { fetchCatalog } from '../atlas/api.js'
import PublicPropertyList from '../components/PublicPropertyList.vue'
import {
  FULL_YEAR_OPTIONS,
  getRememberedYear,
  latestYear,
  loadYearOptions,
  mergeYearOptions,
  preservedYearOptions,
  rememberSuccessfulYear,
  validYearValue,
  yearAvailabilityErrorText
} from '../atlas/yearAvailability.js'
import { pickPublicProperties } from '../atlas/publicProperties.js'
import { isDisplayOnlyPrefecture } from '../atlas/displayCarriers.js'
import { loadLayer } from './topologyApi.js'
import { applyOperation } from './topology.js'
import TopologyCanvas from './TopologyCanvas.vue'
import TopologyAccessibilityPanel from './TopologyAccessibilityPanel.vue'
import TopologySubmit from './TopologySubmit.vue'

const query = new URLSearchParams(window.location.search)
const yearMemoryKey = 'topology-editor'
let initialExplicitYear = validYearValue(query.get('year'))
const year = ref(initialExplicitYear ?? getRememberedYear(yearMemoryKey))
const availableYears = ref([])
const yearLookup = ref('loading')
const yearError = ref('')
const years = computed(() => mergeYearOptions(availableYears.value, preservedYearOptions(year.value)))
const yearAvailabilityNote = computed(() => {
  if (yearLookup.value === 'error') return '年份列表暂不可用，请重试。'
  const available = availableYears.value
  if (!available.length) return '年份列表尚未确认，请等待加载或重试。'
  if (available.length >= FULL_YEAR_OPTIONS.length) return ''
  if (available.length === 1) {
    const only = available[0]
    return year.value === only
      ? `当前仅提供 ${only} 年数据`
      : `当前仅提供 ${only} 年数据；${year.value} 年暂不可用`
  }
  return `当前可用年份：${available.join('、')}`
})
const level = ref(['province', 'prefecture', 'county'].includes(query.get('level')) ? query.get('level') : 'county')
const province = ref(/^\d{6}$/.test(query.get('province') || '') ? query.get('province') : '')
const selectedId = ref(query.get('featureId') || '')
const catalog = ref(null)
const features = ref([])
const original = ref([])
const ops = ref([])
const redoStack = ref([])
const mode = ref('select')
const line = ref([])
const a11yModel = ref({ moveVertices: [], deleteVertices: [], insertEdges: [] })
const splitName = ref('')
const splitCode = ref('')
const search = ref('')
const loading = ref(false)
const error = ref('')
const notice = ref('')
const canvas = ref(null)
const toolHint = ref('')
const submitArea = ref(null)
const submitForm = ref(null)
const submitDraftDirty = ref(false)
const submitting = ref(false)
const tools = [
  { id: 'select', label: '选地区', icon: '↖', key: '1', hint: '点击地图选择地区；拖动地图可以平移。' },
  { id: 'move', label: '拖点', icon: '✥', key: '2', hint: '拖动边界上的点，调整地区形状。' },
  { id: 'insert', label: '加点', icon: '＋', key: '3', hint: '点击边界线，增加一个点。' },
  { id: 'delete', label: '删点', icon: '−', key: '4', hint: '点击边界上的点，删除这个点。' },
  { id: 'split', label: '分割', icon: '✂', key: '5', hint: '在地图上画一条线，把地区分成两块。' }
]
const activeTool = computed(() => tools.find(tool => tool.id === mode.value))
async function showSubmit() {
  // 共享边连带改动辅助展示面时必须提醒并阻止提交；保留整批范围（features/original）不动。
  if (carrierIdsChanged(original.value, features.value).length) {
    error.value = '当前修改会连带改变辅助展示面（非真实行政单元）的边界，已阻止提交；请先撤销相关改动。'
    return
  }
  submitForm.value?.open?.()
  await nextTick()
  submitArea.value?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  submitArea.value?.focus({ preventScroll: true })
}
function handleKeydown(event) {
  if (submitting.value || loading.value) return
  const target = event.target
  if (event.defaultPrevented || event.isComposing || target?.closest?.('input, textarea, select, [contenteditable]:not([contenteditable="false"]), [role="textbox"]')) return
  const key = event.key.toLowerCase()
  if ((event.ctrlKey || event.metaKey) && !event.altKey) {
    if (key === 'z') { event.preventDefault(); event.shiftKey ? redo() : undo() }
    else if (key === 'y' && !event.shiftKey) { event.preventDefault(); redo() }
    return
  }
  if (event.ctrlKey || event.metaKey || event.altKey) return
  const tool = tools.find(item => item.key === key)
  if (tool && !event.shiftKey) { event.preventDefault(); chooseMode(tool.id) }
  else if (key === 'escape') { event.preventDefault(); line.value = []; error.value = ''; chooseMode('select') }
  else if (key === '+' || key === '=') { event.preventDefault(); canvas.value?.zoomIn?.() }
  else if (key === '-') { event.preventDefault(); canvas.value?.zoomOut?.() }
  else if (key === '0') { event.preventDefault(); canvas.value?.fitAll?.() }
  else if (key === 'f' && selectedId.value) { event.preventDefault(); canvas.value?.fitSelection?.() }
}
async function chooseMode(next) {
  mode.value = next
  toolHint.value = ''
  await nextTick()
  if (!selectedId.value && next !== 'select') toolHint.value = '请先选择一个地区。'
  else if (selectedId.value && ['move', 'insert', 'delete'].includes(next)) {
    const selector = next === 'insert' ? '[data-testid="topology-edge"]' : '[data-testid="topology-vertex"]'
    if (!canvas.value?.$el?.querySelector(selector)) toolHint.value = '该地区暂无可编辑的共享边界点或线段。'
  }
}
let controller
let yearsController = null
let disposed = false
let requestId = 0
let currentUrl = window.location.href
let currentHistoryState = window.history.state
let notifyingUrl = false
const clone = value => JSON.parse(JSON.stringify(value))
const idOf = feature => String(feature?.properties?.featureId ?? feature?.id ?? '')
// 212 个已核实的地级辅助展示面：按真实 featureId + level + year 精确匹配，
// 只拒绝作为编辑目标；其原始几何保留在 features/original 中，供共享边邻接约束使用。
const isDisplayOnlyCarrier = (featureOrProperties) => isDisplayOnlyPrefecture(featureOrProperties) === true

// 直接比较辅助展示面在操作前后的几何/内容；任一条被连带改动即返回其 featureId。
function carrierIdsChanged(beforeFeatures, afterFeatures) {
  const before = new Map()
  for (const feature of beforeFeatures || []) {
    if (isDisplayOnlyCarrier(feature)) before.set(idOf(feature), JSON.stringify(feature))
  }
  const changedIds = []
  const seen = new Set()
  for (const feature of afterFeatures || []) {
    if (!isDisplayOnlyCarrier(feature)) continue
    const id = idOf(feature)
    seen.add(id)
    if (!before.has(id) || before.get(id) !== JSON.stringify(feature)) changedIds.push(id)
  }
  for (const id of before.keys()) if (!seen.has(id)) changedIds.push(id)
  return changedIds
}
const options = computed(() => catalog.value?.levels?.[level.value] || [])
const selected = computed(() => features.value.find(f => idOf(f) === selectedId.value))
const selectedProperties = computed(() => pickPublicProperties(selected.value?.properties))
const originalSelected = computed(() => original.value.find(f => idOf(f) === selectedId.value))
function pointCount(value) {
  if (!Array.isArray(value)) return 0
  if (typeof value[0] === 'number' && typeof value[1] === 'number') return 1
  return value.reduce((sum, item) => sum + pointCount(item), 0)
}
const results = computed(() => {
  const term = search.value.trim().toLowerCase()
  if (!term) return []
  return features.value
    .filter(f => !isDisplayOnlyCarrier(f) && [f.properties?.name, f.properties?.code, idOf(f)].some(v => String(v ?? '').toLowerCase().includes(term)))
    .slice(0, 30)
})
const changed = computed(() => {
  const before = new Map(original.value.map(f => [idOf(f), JSON.stringify(f)]))
  const after = new Map(features.value.map(f => [idOf(f), JSON.stringify(f)]))
  return [...new Set([...before.keys(), ...after.keys()])].filter(id => before.get(id) !== after.get(id))
})
const neighbors = computed(() => changed.value.filter(id => id !== selectedId.value && original.value.some(f => idOf(f) === id)).map(id => {
  const f = features.value.find(item => idOf(item) === id) || original.value.find(item => idOf(item) === id)
  return f?.properties?.name || id
}))
const dirty = computed(() => ops.value.length > 0 || line.value.length > 0 || Boolean(splitName.value || splitCode.value) || submitDraftDirty.value)
function confirmDiscard() { return !submitting.value && (!dirty.value || window.confirm('存在未提交的修改或填写内容，切换将丢失这些内容。确定继续吗？')) }
function buildDraftUrl(baseHref) {
  const url = new URL(baseHref)
  url.searchParams.set('year', String(year.value))
  url.searchParams.set('level', level.value)
  if (province.value) url.searchParams.set('province', province.value); else url.searchParams.delete('province')
  if (selectedId.value) url.searchParams.set('featureId', selectedId.value); else url.searchParams.delete('featureId')
  url.searchParams.delete('mode')
  return url
}
function notifyUrlChange() {
  if (typeof window.dispatchEvent !== 'function' || typeof CustomEvent !== 'function') return
  notifyingUrl = true
  try { window.dispatchEvent(new CustomEvent('ctamap:url-change')) } finally { notifyingUrl = false }
}
function syncUrl() {
  const url = buildDraftUrl(window.location.href)
  const changedUrl = url.href !== window.location.href
  window.history.replaceState(window.history.state, '', url)
  currentUrl = url.href
  currentHistoryState = window.history.state
  if (changedUrl) notifyUrlChange()
}
function resetEdits(keepSuccess = false) { ops.value = []; redoStack.value = []; line.value = []; splitName.value = ''; splitCode.value = ''; submitForm.value?.resetDraft(keepSuccess) }
async function load() {
  if (yearLookup.value !== 'ok' || year.value === null) {
    loading.value = false
    error.value = ''
    features.value = []; original.value = []
    return
  }
  controller?.abort()
  controller = new AbortController()
  const signal = controller.signal
  const id = ++requestId
  loading.value = true; error.value = ''; notice.value = ''
  try {
    const data = await fetchCatalog(year.value, signal)
    if (disposed || id !== requestId) return
    catalog.value = data
    const list = data.levels?.[level.value] || []
    if (level.value !== 'province' && !list.some(item => item.code === province.value)) province.value = list[0]?.code || ''
    if (level.value !== 'province' && !province.value) throw new Error('该年份和层级没有可用省份。')
    const result = await loadLayer(year.value, level.value, province.value || 'all', signal)
    if (disposed || id !== requestId) return
    if (!Array.isArray(result) || result.some(f => f?.type !== 'Feature')) throw new Error('地图数据格式不正确。')
    original.value = clone(result)
    features.value = clone(result)
    resetEdits()
    if (selectedId.value) {
      const current = features.value.find(f => idOf(f) === selectedId.value)
      if (!current) {
        notice.value = `未找到要素 ${selectedId.value}，请重新选择。`
        selectedId.value = ''
      } else if (isDisplayOnlyCarrier(current)) {
        // 深链指向辅助展示面：拒绝当作真实编辑目标；辅助面本身及其几何仍在 features 内。
        selectedId.value = ''
        notice.value = '该要素为辅助展示面（仅用于展示，非真实行政单元），不能作为真实编辑目标，请重新选择。'
      }
    }
    syncUrl()
    await nextTick()
    if (!disposed && id === requestId) canvas.value?.fitAll?.()
  } catch (e) {
    if (disposed || id !== requestId || e?.name === 'AbortError') return
    features.value = []; original.value = []; error.value = e?.message || '加载地图失败，请重试。'
  } finally { if (!disposed && id === requestId) loading.value = false }
}
function changeScope(key, value, event) {
  const target = { year, level, province }[key]
  if (String(target.value) === String(value)) return
  if (!confirmDiscard()) { event.target.value = target.value; return }
  target.value = key === 'year' ? Number(value) : value
  selectedId.value = ''; search.value = ''; resetEdits(); load()
}
function selectFeature(id) {
  if (submitting.value || loading.value) return
  id = String(id ?? '')
  if (id === selectedId.value) return
  const target = features.value.find(f => idOf(f) === id)
  if (target && isDisplayOnlyCarrier(target)) {
    error.value = '该要素为辅助展示面（仅用于展示，非真实行政单元），不能作为真实编辑目标。'
    toolHint.value = ''
    return
  }
  if (!confirmDiscard()) return
  if (ops.value.length) features.value = clone(original.value)
  resetEdits(); selectedId.value = id; search.value = ''
  error.value = ''
  if (level.value === 'province') {
    const properties = features.value.find(f => idOf(f) === id)?.properties
    const code = String(properties?.provinceCode || properties?.code || '')
    if (/^\d{6}$/.test(code)) province.value = code
  }
  syncUrl()
  toolHint.value = ''
  nextTick(() => { if (selectedId.value === id && id) canvas.value?.fitSelection?.() })
}
function operate(op) {
  if (!selectedId.value || loading.value || submitting.value) return
  if (isDisplayOnlyCarrier(selected.value)) {
    error.value = '该要素为辅助展示面（仅用于展示，非真实行政单元），不能作为真实编辑目标。'
    return
  }
  try {
    const before = clone(features.value)
    const next = applyOperation(clone(features.value), selectedId.value, clone(op))
    if (!Array.isArray(next) || next.some(f => f?.type !== 'Feature')) throw new Error('操作未返回有效的地图要素。')
    if (JSON.stringify(before) === JSON.stringify(next)) throw new Error('操作未改变边界，请检查所选位置。')
    // 共享边连带变更：若同时改到辅助展示面，提醒并阻止该操作；不丢弃整批范围，不删邻接几何。
    if (carrierIdsChanged(before, next).length) {
      throw new Error('该修改会通过共享边连带改变辅助展示面（非真实行政单元）的边界，已阻止；请调整该共享边上的改动。')
    }
    ops.value.push({ op: clone(op), before, after: clone(next) })
    features.value = next; redoStack.value = []; error.value = ''
    if (op.type === 'split') line.value = []
  } catch (e) { error.value = e?.message || '边界操作失败。' }
}
function undo() {
  const entry = ops.value.pop(); if (!entry) return
  features.value = clone(entry.before); redoStack.value.push(entry); error.value = ''
}
function redo() {
  const entry = redoStack.value.pop(); if (!entry) return
  features.value = clone(entry.after); ops.value.push(entry); error.value = ''
}
function split() {
  if (!selectedId.value || line.value.length < 2 || !splitName.value.trim()) { error.value = '请选择要素、绘制至少两点的分割线，并填写新区域名称。'; return }
  const name = splitName.value.trim()
  const code = splitCode.value.trim()
  const normalize = value => String(value ?? '').trim().normalize('NFKC').toLocaleLowerCase('en-US')
  if (name.length > 256 || !normalize(name)) { error.value = '新区域名称不能为空且不能超过 256 字符。'; return }
  const current = selected.value?.properties
  if (current && features.value.some(feature => {
    const p = feature.properties || {}
    return String(p.year) === String(current.year) && String(p.level) === String(current.level) &&
      (normalize(p.name) === normalize(name) || (code !== '' && normalize(p.code) === normalize(code)))
  })) { error.value = '同年同级地区的名称或代码重复。'; return }
  if (code && !/^[0-9A-Za-z_-]{1,64}$/.test(code)) { error.value = '代码格式无效：仅允许字母、数字、下划线和连字符，最长 64 位。'; return }
  if (!globalThis.crypto?.randomUUID) { error.value = '当前环境无法生成新要素标识，请使用安全连接。'; return }
  operate({ type: 'split', line: clone(line.value), name: splitName.value.trim(), code, newId: `new:${crypto.randomUUID()}` })
}
function submitted() {
  features.value = clone(original.value); resetEdits(true); notice.value = '提案已提交，地图已恢复为原始数据，等待审核；回执见提交面板。'
}
function attributes() {
  if (!confirmDiscard()) return
  resetEdits()
  const url = new URL(window.location.href); url.searchParams.set('mode', 'attributes'); window.location.assign(url.href)
}
function beforeUnload(event) { if (dirty.value) { event.preventDefault(); event.returnValue = '' } }
function popstate() {
  // 先判定 URL 是否真的切换了作用域；同作用域的历史记录不提示、不清空当前草稿。
  const next = parseUrlScope()
  if (next === null) return
  if (!urlScopeChanged(next)) { restoreDraftUrl(); return }
  if (!confirmDiscard()) {
    const url = buildDraftUrl(currentUrl || window.location.href)
    window.history.pushState(currentHistoryState, '', url)
    currentUrl = url.href
    currentHistoryState = window.history.state
    notifyUrlChange()
    return
  }
  resetEdits(); window.location.reload()
}
async function initialize() {
  loading.value = true
  yearsController = new AbortController()
  try {
    const result = await loadYearOptions(yearsController.signal)
    if (disposed) return
    availableYears.value = result.options
    if (!result.ok) {
      yearLookup.value = 'error'
      yearError.value = yearAvailabilityErrorText(result.error, '年份列表暂不可用')
      if (initialExplicitYear === null) year.value = getRememberedYear(yearMemoryKey)
      loading.value = false
      return
    }
    yearLookup.value = 'ok'
    yearError.value = ''
    // 仅在 URL 未明确指定年份时按真实可用范围取最新年份；完整 78 年仍为 2026。
    if (initialExplicitYear === null) year.value = latestYear(result.options)
    if (availableYears.value.includes(Number(year.value))) rememberSuccessfulYear(yearMemoryKey, year.value)
  } catch (e) {
    if (e?.name === 'AbortError' || disposed) return
    yearLookup.value = 'error'
    yearError.value = yearAvailabilityErrorText(e, '年份列表暂不可用')
    if (initialExplicitYear === null) year.value = getRememberedYear(yearMemoryKey)
    loading.value = false
    return
  }
  if (disposed) return
  await load()
}
function retryYears() {
  year.value = initialExplicitYear ?? getRememberedYear(yearMemoryKey)
  initialize()
}
const URL_LEVELS = ['province', 'prefecture', 'county']
function parseUrlScope() {
  const params = new URLSearchParams(window.location.search)
  const scope = {}
  if (params.has('year')) {
    const nextYear = validYearValue(params.get('year'))
    if (nextYear === null) return null
    scope.year = nextYear
  }
  if (params.has('level')) {
    const nextLevel = params.get('level')
    if (!URL_LEVELS.includes(nextLevel)) return null
    scope.level = nextLevel
  }
  if (params.has('province')) {
    const rawProvince = params.get('province')
    if (rawProvince === '' || rawProvince === 'all') scope.province = ''
    else if (/^\d{6}$/.test(rawProvince)) scope.province = rawProvince
    else return null
  } else if (params.has('year') || params.has('level')) {
    // URL 明确给出年份/层级但未带省份时按默认范围处理，清掉旧层级/旧省码。
    scope.province = ''
  }
  return scope
}
function urlScopeChanged(next) {
  return (next.year !== undefined && next.year !== year.value) ||
    (next.level !== undefined && next.level !== level.value) ||
    (next.province !== undefined && next.province !== province.value)
}
function restoreDraftUrl() {
  const url = buildDraftUrl(currentUrl || window.location.href)
  if (window.location.href === url.href) {
    currentUrl = url.href
    currentHistoryState = window.history.state
    return
  }
  // 当前历史条目可能来自 popstate/外部 pushState，保留该条目自己的 state；
  // currentHistoryState 仅用于 popstate 取消时复制旧草稿条目的 state 到新条目。
  window.history.replaceState(window.history.state, '', url)
  currentUrl = url.href
  currentHistoryState = window.history.state
  notifyUrlChange()
}
function clearScopeState() {
  controller?.abort()
  requestId += 1
  selectedId.value = ''
  search.value = ''
  mode.value = 'select'
  toolHint.value = ''
  error.value = ''
  notice.value = ''
  submitDraftDirty.value = false
  catalog.value = null
  features.value = []
  original.value = []
  resetEdits()
}
function onUrlChange() {
  if (notifyingUrl) return
  const next = parseUrlScope()
  if (next === null) return
  if (!urlScopeChanged(next)) {
    restoreDraftUrl()
    return
  }
  // 作用域确实改变时也必须先确认；确认前不改作用域、不清空草稿、不中止/触发请求。
  if (!confirmDiscard()) {
    restoreDraftUrl()
    return
  }
  if (next.year !== undefined) {
    year.value = next.year
    initialExplicitYear = next.year
  }
  if (next.level !== undefined) level.value = next.level
  if (next.province !== undefined) province.value = next.province
  currentUrl = window.location.href
  currentHistoryState = window.history.state
  clearScopeState()
  if (yearLookup.value === 'ok' && year.value !== null) load()
  else if (yearLookup.value === 'error') loading.value = false
}
onMounted(() => {
  window.addEventListener('beforeunload', beforeUnload)
  window.addEventListener('popstate', popstate)
  window.addEventListener('keydown', handleKeydown)
  window.addEventListener('ctamap:url-change', onUrlChange)
  initialize()
})
onBeforeUnmount(() => {
  disposed = true
  controller?.abort()
  yearsController?.abort()
  window.removeEventListener('beforeunload', beforeUnload)
  window.removeEventListener('popstate', popstate)
  window.removeEventListener('keydown', handleKeydown)
  window.removeEventListener('ctamap:url-change', onUrlChange)
})
</script>

<template>
  <main class="topology-editor">
    <header class="topbar" :inert="submitting ? '' : null" :aria-busy="submitting">
      <h1>修改边界</h1>
      <span class="guest-badge" role="note">匿名协作 · 无需登录</span>
      <div class="scope-controls" :inert="submitting ? '' : null">
        <label>年份<select aria-label="年份" :value="year" :disabled="loading" @change="changeScope('year', $event.target.value, $event)"><option v-for="item in years" :key="item" :value="item">{{ item }}</option></select></label>
        <label>层级<select aria-label="层级" :value="level" :disabled="loading" @change="changeScope('level', $event.target.value, $event)"><option value="county">县级</option><option value="prefecture">地级</option><option value="province">省级</option></select></label>
        <label>省份<select aria-label="省份" :value="province" :disabled="loading || !options.length" @change="changeScope('province', $event.target.value, $event)"><option v-if="level === 'province'" value="">全部</option><option v-for="item in options" :key="item.code" :value="item.code">{{ item.name || item.code }}</option></select></label>
        <span v-if="yearAvailabilityNote" class="year-scope-note" role="status" :data-failed="yearLookup === 'error' ? 'true' : null">{{ yearAvailabilityNote }} <button v-if="yearLookup === 'error'" type="button" class="year-retry" @click="retryYears">重试年份列表</button></span>
      </div>
      <div v-if="yearLookup === 'error'" class="year-gate" role="status">年份列表尚未确认，未向该年份发送请求。请重试年份列表后再加载地图。</div>
      <div class="search-box"><label class="search"><span class="visually-hidden">查找地区</span><input v-model="search" type="search" :disabled="loading" :placeholder="loading ? '正在加载地区…' : '搜索地区名称或代码'" /></label>
        <ul v-if="search.trim()" class="results"><li v-for="f in results" :key="idOf(f)"><button type="button" @click="selectFeature(idOf(f))">{{ f.properties?.name || '未命名' }} · {{ f.properties?.code || idOf(f) }}</button></li><li v-if="!results.length">没有匹配地区</li></ul>
      </div>
      <button type="button" class="attribute-button" @click="attributes">修改属性</button>
      <button type="button" class="save-button" @click="showSubmit">提交修改<span v-if="ops.length"> · {{ ops.length }}</span></button>
    </header>
    <div class="workspace" :inert="submitting || loading ? '' : null" :aria-busy="submitting || loading">
      <section class="map-area" aria-label="边界地图">
        <div class="map-frame"><TopologyCanvas ref="canvas" :features="features" :selected-id="selectedId" :mode="mode" :line="line" @select="selectFeature" @operation="operate" @line="!submitting && !loading && (line = $event)" @a11y-model="a11yModel = $event" />
          <div class="toolbar" role="group" aria-label="地图工具">
            <button v-for="tool in tools" :key="tool.id" type="button" :class="{active: mode === tool.id}" :aria-pressed="mode === tool.id" :aria-label="`${tool.label}（${tool.key}）`" :title="`${tool.label}（${tool.key}）`" @click="chooseMode(tool.id)"><span aria-hidden="true">{{ tool.icon }}</span><small>{{ tool.key }}</small></button>
            <span class="toolbar-divider" aria-hidden="true"></span>
            <button type="button" :disabled="!ops.length" aria-label="撤销（Ctrl+Z）" title="撤销（Ctrl+Z）" @click="undo"><span aria-hidden="true">↶</span></button>
            <button type="button" :disabled="!redoStack.length" aria-label="重做（Ctrl+Shift+Z 或 Ctrl+Y）" title="重做（Ctrl+Shift+Z 或 Ctrl+Y）" @click="redo"><span aria-hidden="true">↷</span></button>
          </div>
          <div class="map-messages">
            <p v-if="loading" role="status">正在加载地图…</p>
            <p v-if="error" class="error" role="alert">{{ error }} <button v-if="!features.length" type="button" @click="load">重试</button></p>
            <p v-if="notice" role="status">{{ notice }}</p>
            <p class="tool-hint" role="status"><strong>{{ activeTool?.label }}</strong> · {{ toolHint || (!selectedId && mode !== 'select' ? '请先选择地区。' : activeTool?.hint) }}</p>
          </div>
        </div>
      </section>
      <aside class="sidebar" aria-label="地区检查器">
        <div class="inspector-heading"><span>当前地区</span><span v-if="ops.length" class="edit-count">{{ ops.length }} 次修改</span></div>
        <div class="selection">
          <span class="eyebrow">当前选择</span>
          <h2>{{ selectedProperties.name || selectedId || '尚未选择地区' }}</h2>
          <PublicPropertyList
            v-if="selected"
            class="selection__properties"
            :properties="selectedProperties"
            label="公开属性"
          />
          <details v-if="selectedId" class="selection__more"><summary>查看地区标识</summary><p>标识：{{ selectedId }}</p></details>
          <p v-if="!selected">点击地图上的地区，或在上方搜索。</p>
        </div>
        <div v-if="mode === 'split'" class="split-fields"><strong>分割地区</strong><p>在地图上画一条线，把地区分成两块（已选 {{ line.length }} 个点）。</p><label>新地区名称<input v-model="splitName" /></label><label>新地区代码（选填）<input v-model="splitCode" maxlength="64" placeholder="不知道可以留空" /></label><div class="split-actions"><button type="button" :disabled="!selectedId" @click="split">完成分割</button><button type="button" :disabled="!line.length" @click="line = []">重画</button></div></div>
        <TopologyAccessibilityPanel :features="features" :selected-id="selectedId" :mode="mode" :line="line" :model="a11yModel" @select="selectFeature" @operation="operate" @line="!submitting && !loading && (line = $event)" />
        <details class="changes" :open="ops.length > 0"><summary>修改摘要<span v-if="ops.length" class="edit-count"> · {{ ops.length }} 次</span></summary><p>原有 {{ original.length }} 个地区 → 现在 {{ features.length }} 个地区；{{ ops.length }} 次操作，其中 {{ changed.length }} 个地区有变化。</p><p v-if="originalSelected && selected">所选地区边界点数：{{ pointCount(originalSelected.geometry?.coordinates) }} → {{ pointCount(selected.geometry?.coordinates) }}</p><p>相邻地区：{{ neighbors.length ? neighbors.join('、') : '无' }}</p></details>
        <div ref="submitArea" class="submit-area" tabindex="-1"><TopologySubmit ref="submitForm" :year="year" :level="level" :province="province" :selected-id="selectedId" :ops="ops.map(entry => entry.op)" :features="features" :original="original" @submitted="submitted" @draft-change="submitDraftDirty = $event" @busy-change="submitting = $event" /></div>
      </aside>
    </div>
  </main>
</template>

<style scoped>
.topology-editor { width: min(1600px, calc(100% - 32px)); margin: 16px auto; color: #173b40; }
.topbar,.toolbar { display:flex; flex-wrap:wrap; align-items:end; gap:8px; }
.topbar { margin-bottom:12px; }
.topbar h1 { font-size:22px; margin:0 auto 0 0; }
label { display:flex; flex-direction:column; gap:4px; font-size:13px; font-weight:600; }
button,select,input { font:inherit; border:1px solid #a9bcb7; border-radius:var(--radius-control); background:white; color:inherit; padding:8px; min-height:38px; }
button { cursor:pointer; } button:disabled { opacity:.5; cursor:not-allowed; } button.active { background:#087f78; color:white; }
.workspace { display:grid; grid-template-columns:minmax(0,1fr) 300px; gap:12px; align-items:start; }
.map-area,.sidebar { min-width:0; background:white; border:1px solid #d8e1dc; border-radius:var(--radius-card); padding:10px; }
.map-area { min-height:65vh; } .toolbar { margin-bottom:8px; } .sidebar { display:grid; gap:14px; font-size:14px; }
.sidebar p { margin:0; line-height:1.6; } .search-box { position:relative; } .results { position:absolute; z-index:5; top:100%; left:0; right:0; list-style:none; margin:0; padding:4px; max-height:220px; overflow:auto; background:white; border:1px solid #a9bcb7; border-radius:var(--radius-control); box-shadow:0 4px 12px #0002; } .results button { width:100%; text-align:left; } .tool-hint { margin:4px 0; font-size:13px; color:#8a4c08; }
.split-fields { display:grid; gap:8px; } .changes { padding:10px; background:#eef6f3; border-radius:var(--radius-card); overflow-wrap:anywhere; } .error { color:#a53325; }
@media(max-width:760px) { .topology-editor { width:calc(100% - 16px); margin:6px auto; } .topbar { gap:6px; } .topbar h1 { font-size:18px; } .search-box { order:2; flex:1 1 100%; } .search-box input { width:100%; } .workspace { grid-template-columns:1fr; } .map-area { min-height:0; padding:6px; } .toolbar { gap:4px; } .toolbar button { padding:6px; min-height:36px; font-size:13px; } .sidebar { gap:10px; } }
/* Map-first workspace */
.topology-editor { width:100%; margin:0; color:#263d40; background:#f3f6f5; }
.topology-editor * { box-sizing:border-box; }
.topbar { align-items:center; gap:10px; margin:0; padding:10px 14px; background:#fffdf8; border-bottom:1px solid #d9e3e0; }
.topbar h1 { margin:0 8px 0 0; font-size:20px; white-space:nowrap; }
.guest-badge { display:inline-flex; align-items:center; padding:2px 9px; border:1px solid rgba(8, 127, 120, 0.26); border-radius:var(--radius-pill); background:rgba(8, 127, 120, 0.07); color:var(--teal-deep, #05635e); font-size:12px; font-weight:600; white-space:nowrap; }
.scope-controls { display:flex; align-items:end; gap:6px; flex-wrap:wrap; }
.year-scope-note { align-self:center; color:#8a4c08; font-size:12px; }
.year-retry { border:0; background:none; color:inherit; text-decoration:underline; cursor:pointer; font:inherit; padding:0; }
.year-gate { position:absolute; z-index:3; top:76px; left:16px; max-width:480px; padding:9px 12px; background:#fff6ed; color:#854b2b; border-radius:var(--radius-control); box-shadow:0 2px 8px #0002; font-size:13px; }
button:hover:not(:disabled) { border-color:#087f78; }
button:focus-visible,select:focus-visible,input:focus-visible { outline:2px solid var(--teal); outline-offset:2px; }
.save-button { margin-left:auto; padding:9px 18px; background:#087f78; border-color:#087f78; color:white; font-weight:700; }
.search-box { flex:1 1 180px; max-width:300px; } .search-box input { width:100%; }
.results { z-index:8; margin-top:4px; } .results button { border:0; }
.workspace { grid-template-columns:minmax(0,1fr) 320px; gap:0; align-items:stretch; min-height:calc(100vh - 75px); }
.map-area { display:flex; min-width:0; min-height:0; padding:0; border:0; border-radius:0; }
.map-frame { position:relative; flex:1; min-width:0; min-height:65vh; overflow:hidden; }
.map-frame :deep(.topology-canvas) { width:100%; height:100%; }
.toolbar { position:absolute; top:12px; left:12px; z-index:2; display:flex; flex-direction:column; align-items:stretch; margin:0; padding:4px; gap:2px; background:#fff; border:1px solid #d3dfdc; border-radius:var(--radius-card); box-shadow:0 3px 12px #203c3c26; }
.toolbar button { position:relative; display:grid; place-items:center; width:40px; height:40px; min-height:40px; padding:0; border:0; font-size:23px; line-height:1; }
.toolbar small { position:absolute; right:3px; bottom:2px; font-size:9px; opacity:.75; }
.toolbar-divider { height:1px; margin:3px 4px; background:#d9e3e0; }
.map-messages { position:absolute; z-index:1; right:12px; bottom:12px; left:64px; display:flex; align-items:flex-start; flex-direction:column; gap:5px; pointer-events:none; }
.map-messages p { max-width:100%; margin:0; padding:8px 10px; background:#fff; border-radius:var(--radius-control); box-shadow:0 2px 8px #0002; font-size:13px; line-height:1.45; pointer-events:auto; }
.tool-hint strong { color:#087f78; }
.sidebar { min-width:0; max-height:calc(100vh - 75px); overflow:auto; padding:16px; display:grid; align-content:start; gap:16px; background:#fff; border:0; border-left:1px solid #d9e3e0; border-radius:0; font-size:14px; }
.sidebar p { margin:4px 0; line-height:1.5; overflow-wrap:anywhere; } .inspector-heading { display:flex; justify-content:space-between; gap:8px; font-weight:700; }
.edit-count { color:#087f78; font-size:12px; } .selection { padding-bottom:12px; border-bottom:1px solid #e3ebe8; }
.selection h2 { margin:4px 0; font-size:19px; overflow-wrap:anywhere; } .eyebrow { color:#68807b; font-size:12px; }
.selection__properties { margin-top:10px; }
.selection__more { margin-top:6px; font-size:12px; color:#68807b; } .selection__more summary, .changes summary { cursor:pointer; color:#087f78; font-weight:600; } .selection__more p { margin:2px 0 0; font-size:12px; color:#68807b; }
.changes > p { margin:4px 0; }
.split-fields input { width:100%; } .split-actions { display:flex; flex-wrap:wrap; gap:6px; }
.visually-hidden { position:absolute; width:1px; height:1px; padding:0; margin:-1px; overflow:hidden; clip:rect(0,0,0,0); white-space:nowrap; border:0; }
@media(max-width:760px) { .topology-editor { width:100%; margin:0; } .topbar { gap:6px; padding:8px; } .scope-controls { order:2; flex:1 1 100%; } .scope-controls label { flex:1; min-width:0; } .scope-controls select { width:100%; } .search-box { order:3; flex:1 1 100%; max-width:none; } .attribute-button { margin-left:auto; } .save-button { margin-left:0; } .workspace { grid-template-columns:1fr; } .map-frame { min-height:55vh; } .toolbar { top:8px; left:8px; } .toolbar button { width:38px; height:38px; min-height:38px; } .map-messages { right:8px; bottom:8px; left:58px; } .sidebar { max-height:none; overflow:visible; border-left:0; border-top:1px solid #d9e3e0; padding:14px; } }
</style>
