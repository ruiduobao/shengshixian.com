<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { fetchCatalog } from '../atlas/api.js'
import { loadLayer } from './topologyApi.js'
import { applyOperation } from './topology.js'
import TopologyCanvas from './TopologyCanvas.vue'
import TopologySubmit from './TopologySubmit.vue'

const query = new URLSearchParams(window.location.search)
const initialYear = Number(query.get('year'))
const year = ref(Number.isInteger(initialYear) && initialYear >= 1949 && initialYear <= 2026 ? initialYear : 2026)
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
const splitName = ref('')
const splitCode = ref('')
const search = ref('')
const loading = ref(false)
const error = ref('')
const notice = ref('')
const canvas = ref(null)
const toolHint = ref('')
function zoomMap(delta, targetSelected = false) {
  const svg = canvas.value?.$el
  if (!svg) return
  const target = targetSelected ? svg.querySelector('.topology-canvas__feature.is-selected') : null
  const box = (target || svg).getBoundingClientRect()
  svg.dispatchEvent(new WheelEvent('wheel', { bubbles: true, cancelable: true, deltaY: delta, clientX: box.left + box.width / 2, clientY: box.top + box.height / 2 }))
}
async function chooseMode(next) {
  mode.value = next
  toolHint.value = ''
  await nextTick()
  if (!selectedId.value && next !== 'select') toolHint.value = '请先选择地区。'
  else if (selectedId.value && ['move', 'insert', 'delete'].includes(next)) {
    const selector = next === 'insert' ? '[data-testid="topology-edge"]' : '[data-testid="topology-vertex"]'
    if (!canvas.value?.$el?.querySelector(selector)) toolHint.value = '该地区暂无可编辑的共享边界点或线段。'
  }
}
let controller
let requestId = 0
let currentUrl = window.location.href
const clone = value => JSON.parse(JSON.stringify(value))
const idOf = feature => String(feature?.properties?.featureId ?? feature?.id ?? '')
const options = computed(() => catalog.value?.levels?.[level.value] || [])
const selected = computed(() => features.value.find(f => idOf(f) === selectedId.value))
const originalSelected = computed(() => original.value.find(f => idOf(f) === selectedId.value))
function pointCount(value) {
  if (!Array.isArray(value)) return 0
  if (typeof value[0] === 'number' && typeof value[1] === 'number') return 1
  return value.reduce((sum, item) => sum + pointCount(item), 0)
}
const results = computed(() => {
  const term = search.value.trim().toLowerCase()
  if (!term) return []
  return features.value.filter(f => [f.properties?.name, f.properties?.code, idOf(f)].some(v => String(v ?? '').toLowerCase().includes(term))).slice(0, 30)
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
const dirty = computed(() => ops.value.length > 0 || line.value.length > 0)
function confirmDiscard() { return !dirty.value || window.confirm('存在未提交的边界修改或分割线，切换将丢失这些内容。确定继续吗？') }
function syncUrl() {
  const url = new URL(window.location.href)
  url.searchParams.set('year', String(year.value))
  url.searchParams.set('level', level.value)
  if (province.value) url.searchParams.set('province', province.value); else url.searchParams.delete('province')
  if (selectedId.value) url.searchParams.set('featureId', selectedId.value); else url.searchParams.delete('featureId')
  url.searchParams.delete('mode')
  window.history.replaceState(window.history.state, '', url)
  currentUrl = url.href
}
function resetEdits() { ops.value = []; redoStack.value = []; line.value = []; splitName.value = ''; splitCode.value = '' }
async function load() {
  controller?.abort()
  controller = new AbortController()
  const signal = controller.signal
  const id = ++requestId
  loading.value = true; error.value = ''; notice.value = ''
  try {
    const data = await fetchCatalog(year.value, signal)
    if (id !== requestId) return
    catalog.value = data
    const list = data.levels?.[level.value] || []
    if (level.value !== 'province' && !list.some(item => item.code === province.value)) province.value = list[0]?.code || ''
    if (level.value !== 'province' && !province.value) throw new Error('该年份和层级没有可用省份。')
    const result = await loadLayer(year.value, level.value, province.value || 'all', signal)
    if (id !== requestId) return
    if (!Array.isArray(result) || result.some(f => f?.type !== 'Feature')) throw new Error('地图数据格式不正确。')
    original.value = clone(result)
    features.value = clone(result)
    resetEdits()
    if (selectedId.value && !features.value.some(f => idOf(f) === selectedId.value)) {
      notice.value = `未找到要素 ${selectedId.value}，请重新选择。`
      selectedId.value = ''
    }
    syncUrl()
  } catch (e) {
    if (id !== requestId || e?.name === 'AbortError') return
    features.value = []; original.value = []; error.value = e?.message || '加载地图失败，请重试。'
  } finally { if (id === requestId) loading.value = false }
}
function changeScope(key, value, event) {
  const target = { year, level, province }[key]
  if (String(target.value) === String(value)) return
  if (!confirmDiscard()) { event.target.value = target.value; return }
  target.value = key === 'year' ? Number(value) : value
  selectedId.value = ''; search.value = ''; resetEdits(); load()
}
function selectFeature(id) {
  id = String(id ?? '')
  if (id === selectedId.value) return
  if (!confirmDiscard()) return
  if (ops.value.length) features.value = clone(original.value)
  resetEdits(); selectedId.value = id; search.value = ''
  if (level.value === 'province') {
    const properties = features.value.find(f => idOf(f) === id)?.properties
    const code = String(properties?.provinceCode || properties?.code || '')
    if (/^\d{6}$/.test(code)) province.value = code
  }
  syncUrl()
  toolHint.value = ''
  nextTick(() => { if (selectedId.value === id && id) zoomMap(-1800, true) })
}
function operate(op) {
  if (!selectedId.value || loading.value) return
  try {
    const before = clone(features.value)
    const next = applyOperation(clone(features.value), selectedId.value, clone(op))
    if (!Array.isArray(next) || next.some(f => f?.type !== 'Feature')) throw new Error('操作未返回有效的地图要素。')
    if (JSON.stringify(before) === JSON.stringify(next)) throw new Error('操作未改变边界，请检查所选位置。')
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
  const code = splitCode.value.trim()
  if (code && !/^[0-9A-Za-z_-]{1,64}$/.test(code)) { error.value = '代码格式无效：仅允许字母、数字、下划线和连字符，最长 64 位。'; return }
  if (!globalThis.crypto?.randomUUID) { error.value = '当前环境无法生成新要素标识，请使用安全连接。'; return }
  operate({ type: 'split', line: clone(line.value), name: splitName.value.trim(), code, newId: `new:${crypto.randomUUID()}` })
}
function submitted() {
  features.value = clone(original.value); resetEdits(); notice.value = '提案已提交，地图已恢复为原始数据，等待审核。'
}
function attributes() {
  if (!confirmDiscard()) return
  resetEdits()
  const url = new URL(window.location.href); url.searchParams.set('mode', 'attributes'); window.location.assign(url.href)
}
function beforeUnload(event) { if (dirty.value) { event.preventDefault(); event.returnValue = '' } }
function popstate() {
  if (!confirmDiscard()) { window.history.pushState(null, '', currentUrl); return }
  resetEdits(); window.location.reload()
}
onMounted(() => { window.addEventListener('beforeunload', beforeUnload); window.addEventListener('popstate', popstate); load() })
onBeforeUnmount(() => { controller?.abort(); window.removeEventListener('beforeunload', beforeUnload); window.removeEventListener('popstate', popstate) })
</script>

<template>
  <main class="topology-editor">
    <header class="topbar">
      <h1>地图编辑</h1>
      <label>年份<select aria-label="年份" :value="year" :disabled="loading" @change="changeScope('year', $event.target.value, $event)"><option v-for="y in 78" :key="y" :value="2027-y">{{ 2027-y }}</option></select></label>
      <label>层级<select aria-label="层级" :value="level" :disabled="loading" @change="changeScope('level', $event.target.value, $event)"><option value="county">县级</option><option value="prefecture">地级</option><option value="province">省级</option></select></label>
      <label>省份<select aria-label="省份" :value="province" :disabled="loading || !options.length" @change="changeScope('province', $event.target.value, $event)"><option v-if="level === 'province'" value="">全部</option><option v-for="item in options" :key="item.code" :value="item.code">{{ item.name || item.code }}</option></select></label>
      <div class="search-box"><label class="search">查找地区<input v-model="search" type="search" :disabled="loading" :placeholder="loading ? '正在加载地区…' : '名称、代码或标识'" /></label>
        <ul v-if="search.trim()" class="results"><li v-for="f in results" :key="idOf(f)"><button type="button" @click="selectFeature(idOf(f))">{{ f.properties?.name || '未命名' }} · {{ f.properties?.code || idOf(f) }}</button></li><li v-if="!results.length">没有匹配地区</li></ul>
      </div>
      <button type="button" @click="attributes">属性编辑</button>
    </header>
    <div class="workspace">
      <section class="map-area" aria-label="边界地图">
        <div class="toolbar" role="group" aria-label="地图工具">
          <button v-for="tool in [{id:'select',label:'选择'}, {id:'move',label:'移动点'}, {id:'insert',label:'增加点'}, {id:'delete',label:'删除点'}, {id:'split',label:'分割'}]" :key="tool.id" type="button" :class="{active: mode === tool.id}" :aria-pressed="mode === tool.id" @click="chooseMode(tool.id)">{{ tool.label }}</button>
          <button type="button" :disabled="!ops.length" @click="undo">撤销</button><button type="button" :disabled="!redoStack.length" @click="redo">重做</button><button type="button" aria-label="放大地图" @click="zoomMap(-500)">＋</button><button type="button" aria-label="缩小地图" @click="zoomMap(500)">－</button>
        </div>
        <p v-if="loading" role="status">正在加载地图…</p>
        <p v-if="error" class="error" role="alert">{{ error }} <button v-if="!features.length" type="button" @click="load">重试</button></p>
        <p v-if="notice" role="status">{{ notice }}</p>
        <p v-if="toolHint" class="tool-hint" role="status">{{ toolHint }}</p>
        <TopologyCanvas ref="canvas" :features="features" :selected-id="selectedId" :mode="mode" :line="line" @select="selectFeature" @operation="operate" @line="line = $event" />
      </section>
      <aside class="sidebar">
        <p><strong>当前地区：</strong>{{ selected?.properties?.name || selectedId || '请在地图或搜索结果中选择' }}</p>
        <div v-if="mode === 'split'" class="split-fields"><p>在地图上绘制分割线（{{ line.length }} 点）。</p><label>新区域名称<input v-model="splitName" /></label><label>新区域代码（选填）<input v-model="splitCode" maxlength="64" placeholder="未知可留空" /></label><button type="button" :disabled="!selectedId" @click="split">执行分割</button><button type="button" :disabled="!line.length" @click="line = []">清除分割线</button></div>
        <div class="changes"><strong>变更前后</strong><p>原始 {{ original.length }} 个要素 → 当前 {{ features.length }} 个要素；{{ ops.length }} 次操作，{{ changed.length }} 个要素发生变化。</p><p v-if="originalSelected && selected">所选区域坐标点：{{ pointCount(originalSelected.geometry?.coordinates) }} → {{ pointCount(selected.geometry?.coordinates) }}</p><p>受影响邻区：{{ neighbors.length ? neighbors.join('、') : '无' }}</p></div>
        <TopologySubmit :year="year" :level="level" :province="province" :selected-id="selectedId" :ops="ops.map(entry => entry.op)" :features="features" :original="original" @submitted="submitted" />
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
button,select,input { font:inherit; border:1px solid #a9bcb7; border-radius:6px; background:white; color:inherit; padding:8px; min-height:38px; }
button { cursor:pointer; } button:disabled { opacity:.5; cursor:not-allowed; } button.active { background:#087f78; color:white; }
.workspace { display:grid; grid-template-columns:minmax(0,1fr) 300px; gap:12px; align-items:start; }
.map-area,.sidebar { min-width:0; background:white; border:1px solid #d8e1dc; border-radius:9px; padding:10px; }
.map-area { min-height:65vh; } .toolbar { margin-bottom:8px; } .sidebar { display:grid; gap:14px; font-size:14px; }
.sidebar p { margin:0; line-height:1.6; } .search-box { position:relative; } .results { position:absolute; z-index:5; top:100%; left:0; right:0; list-style:none; margin:0; padding:4px; max-height:220px; overflow:auto; background:white; border:1px solid #a9bcb7; border-radius:6px; box-shadow:0 4px 12px #0002; } .results button { width:100%; text-align:left; } .tool-hint { margin:4px 0; font-size:13px; color:#8a4c08; }
.split-fields { display:grid; gap:8px; } .changes { padding:10px; background:#eef6f3; border-radius:6px; overflow-wrap:anywhere; } .error { color:#a53325; }
@media(max-width:760px) { .topology-editor { width:calc(100% - 16px); margin:6px auto; } .topbar { gap:6px; } .topbar h1 { font-size:18px; } .search-box { order:2; flex:1 1 100%; } .search-box input { width:100%; } .workspace { grid-template-columns:1fr; } .map-area { min-height:0; padding:6px; } .toolbar { gap:4px; } .toolbar button { padding:6px; min-height:36px; font-size:13px; } .sidebar { gap:10px; } }
</style>
