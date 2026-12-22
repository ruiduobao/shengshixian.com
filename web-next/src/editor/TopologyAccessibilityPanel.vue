<script setup>
import { computed, ref, watch } from 'vue'

const props = defineProps({
  features: { type: Array, default: () => [] },
  selectedId: { type: String, default: '' },
  mode: { type: String, default: 'select' },
  line: { type: Array, default: () => [] },
  model: { type: Object, default: () => ({ moveVertices: [], deleteVertices: [], insertEdges: [] }) }
})
const emit = defineEmits(['select', 'operation', 'line'])

function validPoint(point) {
  return Array.isArray(point) && point.length >= 2 && Number.isFinite(point[0]) && Number.isFinite(point[1])
}
function samePoint(a, b) {
  return validPoint(a) && validPoint(b) && a[0] === b[0] && a[1] === b[1]
}
function pointKey(point) {
  return `${point[0]},${point[1]}`
}
function roundCoord(value) {
  return Number(value.toFixed(9))
}
function coordText(value) {
  return Number.isFinite(value) ? String(value) : ''
}
function coordLabel(point) {
  if (!validPoint(point)) return ''
  return `${Number(point[0].toFixed(6))}, ${Number(point[1].toFixed(6))}`
}
function finiteNumber(raw) {
  if (typeof raw === 'string' && raw.trim() === '') return null
  if (raw === null || raw === undefined) return null
  const value = Number(raw)
  return Number.isFinite(value) ? value : null
}
function parseLonLat(lonRaw, latRaw) {
  const lon = finiteNumber(lonRaw)
  const lat = finiteNumber(latRaw)
  if (lon === null || lat === null) return null
  if (lon < -180 || lon > 180 || lat < -90 || lat > 90) return null
  return [lon, lat]
}
function idOf(feature) {
  return String(feature?.properties?.featureId ?? feature?.id ?? feature?.properties?.id ?? '')
}

const featureOptions = computed(() => props.features.map(feature => ({
  id: idOf(feature),
  label: `${feature?.properties?.name ?? '未命名'} · ${feature?.properties?.code ?? idOf(feature)}`
})))
function chooseFeature(event) {
  emit('select', event.target.value)
}

const moveVertices = computed(() => (props.model?.moveVertices || []).filter(validPoint))
const deleteVertices = computed(() => (props.model?.deleteVertices || []).filter(validPoint))
const insertEdges = computed(() => (props.model?.insertEdges || []).filter(edge =>
  validPoint(edge?.start) && validPoint(edge?.end) && !samePoint(edge.start, edge.end)))
const vertices = computed(() => {
  const map = new Map()
  for (const point of moveVertices.value) {
    const key = pointKey(point)
    map.set(key, { key, point: point.slice(0, 2), canMove: true, canDelete: false })
  }
  for (const point of deleteVertices.value) {
    const key = pointKey(point)
    if (map.has(key)) map.get(key).canDelete = true
    else map.set(key, { key, point: point.slice(0, 2), canMove: false, canDelete: true })
  }
  return [...map.values()]
})
const vertexByKey = computed(() => new Map(vertices.value.map(vertex => [vertex.key, vertex])))
const selectedVertexKey = ref('')
const activeVertex = computed(() => vertexByKey.value.get(selectedVertexKey.value) || null)
const vertexLon = ref('')
const vertexLat = ref('')
const stepText = ref('0.001')
const stepValue = computed(() => {
  const value = Number(stepText.value)
  return Number.isFinite(value) && value > 0 ? value : 0.001
})
let pendingVertexKey = ''

function syncVertexDraft(vertex = activeVertex.value) {
  vertexLon.value = vertex ? coordText(vertex.point[0]) : ''
  vertexLat.value = vertex ? coordText(vertex.point[1]) : ''
}
function chooseVertex(event) {
  selectedVertexKey.value = event.target.value
  pendingVertexKey = ''
  syncVertexDraft()
}
function nudgeValue(text, direction, accelerate = false) {
  const current = finiteNumber(text)
  if (current === null) return null
  return roundCoord(current + direction * stepValue.value * (accelerate ? 10 : 1))
}
function nudgeVertex(axis, direction, accelerate = false) {
  const current = axis === 'lon' ? vertexLon.value : vertexLat.value
  const next = nudgeValue(current, direction, accelerate)
  if (next === null) return
  if (axis === 'lon') vertexLon.value = String(next)
  else vertexLat.value = String(next)
}
function handleVertexKeydown(event, axis) {
  const action = {
    ArrowLeft: ['lon', -1],
    ArrowRight: ['lon', 1],
    ArrowDown: ['lat', -1],
    ArrowUp: ['lat', 1]
  }[event.key]
  if (!action || action[0] !== axis || event.ctrlKey || event.metaKey || event.altKey) return
  event.preventDefault()
  nudgeVertex(axis, action[1], event.shiftKey)
}
const moveTarget = computed(() => {
  const vertex = activeVertex.value
  if (!vertex?.canMove) return null
  const target = parseLonLat(vertexLon.value, vertexLat.value)
  if (!target || samePoint(vertex.point, target)) return null
  return target
})
const canApplyMove = computed(() => Boolean(moveTarget.value))
function applyMove() {
  const vertex = activeVertex.value
  const target = moveTarget.value
  if (!vertex || !target) return
  pendingVertexKey = pointKey(target)
  emit('operation', { type: 'move', from: vertex.point.slice(0, 2), to: target })
}
function applyDelete() {
  const vertex = activeVertex.value
  if (!vertex?.canDelete) return
  emit('operation', { type: 'delete', from: vertex.point.slice(0, 2) })
}

const edgeIndex = ref(0)
const activeEdge = computed(() => insertEdges.value[edgeIndex.value] || null)
const insertPercent = ref('50')
const insertPoint = computed(() => {
  const edge = activeEdge.value
  const percent = finiteNumber(insertPercent.value)
  if (!edge || percent === null || percent <= 0 || percent >= 100) return null
  const t = percent / 100
  const point = [
    edge.start[0] + t * (edge.end[0] - edge.start[0]),
    edge.start[1] + t * (edge.end[1] - edge.start[1])
  ]
  if (!parseLonLat(point[0], point[1]) || samePoint(point, edge.start) || samePoint(point, edge.end)) return null
  return point
})
const canApplyInsert = computed(() => Boolean(activeEdge.value && insertPoint.value))
function chooseEdge(event) {
  edgeIndex.value = Number(event.target.value) || 0
}
function nudgePercent(direction, accelerate = false) {
  const current = finiteNumber(insertPercent.value)
  const base = current === null ? 50 : current
  const next = Math.max(0, Math.min(100, base + direction * (accelerate ? 10 : 1)))
  insertPercent.value = String(Number(next.toFixed(6)))
}
function handlePercentKeydown(event) {
  const direction = { ArrowLeft: -1, ArrowDown: -1, ArrowRight: 1, ArrowUp: 1 }[event.key]
  if (!direction || event.ctrlKey || event.metaKey || event.altKey) return
  event.preventDefault()
  nudgePercent(direction, event.shiftKey)
}
function applyInsert() {
  const edge = activeEdge.value
  const point = insertPoint.value
  if (!edge || !point) return
  pendingVertexKey = pointKey(point)
  emit('operation', {
    type: 'insert',
    edge: [edge.start.slice(0, 2), edge.end.slice(0, 2)],
    point: [point[0], point[1]]
  })
}

const splitLon = ref('')
const splitLat = ref('')
const splitAddPoint = computed(() => parseLonLat(splitLon.value, splitLat.value))
const splitAddInvalid = computed(() => {
  const hasValue = String(splitLon.value).trim() !== '' || String(splitLat.value).trim() !== ''
  return hasValue && !splitAddPoint.value
})
function addSplitPoint() {
  const point = splitAddPoint.value
  if (!point) return
  emit('line', [...props.line.map(item => item.slice(0, 2)), point])
  splitLon.value = ''
  splitLat.value = ''
}
function updateLinePoint(index, axis, raw, element) {
  const point = props.line[index]
  if (!Array.isArray(point)) return
  const value = finiteNumber(raw)
  const candidate = point.slice(0, 2)
  if (value === null) {
    if (element) element.value = String(point[axis])
    return
  }
  candidate[axis] = value
  if (!parseLonLat(candidate[0], candidate[1])) {
    if (element) element.value = String(point[axis])
    return
  }
  const next = props.line.map(item => item.slice(0, 2))
  next[index][axis] = candidate[axis]
  emit('line', next)
}
function handleLinePointKeydown(event, index, axis) {
  const action = {
    ArrowLeft: ['lon', -1],
    ArrowRight: ['lon', 1],
    ArrowDown: ['lat', -1],
    ArrowUp: ['lat', 1]
  }[event.key]
  const wantedAxis = axis === 0 ? 'lon' : 'lat'
  if (!action || action[0] !== wantedAxis || event.ctrlKey || event.metaKey || event.altKey) return
  event.preventDefault()
  const point = props.line[index]
  if (!Array.isArray(point)) return
  const current = finiteNumber(event.target?.value)
  const base = current === null ? point[axis] : current
  const value = roundCoord(base + action[1] * stepValue.value * (event.shiftKey ? 10 : 1))
  const clamped = axis === 0 ? Math.max(-180, Math.min(180, value)) : Math.max(-90, Math.min(90, value))
  if (event.target) event.target.value = String(clamped)
  const next = props.line.map(item => item.slice(0, 2))
  next[index][axis] = clamped
  emit('line', next)
}
function removeSplitPoint(index) {
  emit('line', props.line.filter((_, itemIndex) => itemIndex !== index).map(item => item.slice(0, 2)))
}

watch(vertices, () => {
  if (pendingVertexKey && vertexByKey.value.has(pendingVertexKey)) selectedVertexKey.value = pendingVertexKey
  pendingVertexKey = ''
  if (!vertexByKey.value.has(selectedVertexKey.value)) selectedVertexKey.value = ''
  syncVertexDraft()
})
watch(insertEdges, edges => {
  if (edgeIndex.value < 0 || edgeIndex.value >= edges.length) edgeIndex.value = 0
})
watch(() => props.selectedId, () => {
  selectedVertexKey.value = ''
  pendingVertexKey = ''
  edgeIndex.value = 0
  insertPercent.value = '50'
  splitLon.value = ''
  splitLat.value = ''
  syncVertexDraft()
})
</script>

<template>
  <section class="keyboard-editor" aria-labelledby="keyboard-editor-title" data-testid="topology-keyboard-editor">
    <details open>
      <summary id="keyboard-editor-title">键盘与表单编辑</summary>
      <p class="keyboard-editor__hint">无需指针即可选择地区、顶点或线段。坐标输入框支持方向键微调：←/→ 调整经度，↑/↓ 调整纬度，按住 Shift 每次移动 10 倍步长。</p>

      <div class="keyboard-editor__field">
        <label>选择地区
          <select aria-label="表单选择地区" :value="selectedId" @change="chooseFeature">
            <option value="">请选择地区</option>
            <option v-for="item in featureOptions" :key="item.id" :value="item.id">{{ item.label }}</option>
          </select>
        </label>
      </div>

      <fieldset class="keyboard-editor__group">
        <legend>边界顶点</legend>
        <template v-if="vertices.length">
          <label>选择边界顶点
            <select aria-label="选择边界顶点" :value="selectedVertexKey" @change="chooseVertex">
              <option value="">请选择共享边界顶点</option>
              <option v-for="vertex in vertices" :key="vertex.key" :value="vertex.key">
                {{ coordLabel(vertex.point) }}{{ vertex.canMove ? '（可拖点）' : '' }}{{ vertex.canDelete ? '（可删点）' : '' }}
              </option>
            </select>
          </label>
          <p v-if="activeVertex" class="keyboard-editor__readout" data-testid="keyboard-selected-vertex">
            已选顶点：{{ coordLabel(activeVertex.point) }}（{{ activeVertex.canMove ? '可拖点' : '不可拖点' }}，{{ activeVertex.canDelete ? '可删点' : '不可删点' }}）
          </p>
          <div class="keyboard-editor__grid">
            <label>经度<input aria-label="顶点经度" type="number" step="any" :value="vertexLon" :disabled="!activeVertex" @input="vertexLon = $event.target.value" @keydown="handleVertexKeydown($event, 'lon')" /></label>
            <label>纬度<input aria-label="顶点纬度" type="number" step="any" :value="vertexLat" :disabled="!activeVertex" @input="vertexLat = $event.target.value" @keydown="handleVertexKeydown($event, 'lat')" /></label>
            <label>步长（度）<input aria-label="坐标步长" type="number" min="0.000001" step="0.001" :value="stepText" @input="stepText = $event.target.value" /></label>
          </div>
          <div class="keyboard-editor__nudges" role="group" aria-label="坐标微调">
            <button type="button" :disabled="!activeVertex" aria-label="经度减少" @click="nudgeVertex('lon', -1)">← 西</button>
            <button type="button" :disabled="!activeVertex" aria-label="经度增加" @click="nudgeVertex('lon', 1)">东 →</button>
            <button type="button" :disabled="!activeVertex" aria-label="纬度减少" @click="nudgeVertex('lat', -1)">↓ 南</button>
            <button type="button" :disabled="!activeVertex" aria-label="纬度增加" @click="nudgeVertex('lat', 1)">↑ 北</button>
          </div>
          <div class="keyboard-editor__actions">
            <button type="button" :disabled="!canApplyMove" @click="applyMove">应用坐标（拖点）</button>
            <button type="button" :disabled="!activeVertex?.canDelete" @click="applyDelete">删除所选点</button>
          </div>
        </template>
        <p v-else class="keyboard-editor__empty">该地区暂无可编辑的共享边界顶点。</p>
      </fieldset>

      <fieldset class="keyboard-editor__group">
        <legend>线段加点</legend>
        <template v-if="insertEdges.length">
          <label>选择线段
            <select aria-label="选择加点线段" :value="String(edgeIndex)" @change="chooseEdge">
              <option v-for="(edge, index) in insertEdges" :key="`${index}-${edge.start.join(',')}-${edge.end.join(',')}`" :value="String(index)">
                线段 {{ index + 1 }}：（{{ coordLabel(edge.start) }}）→（{{ coordLabel(edge.end) }}）
              </option>
            </select>
          </label>
          <label>位置（%）
            <input aria-label="加点位置百分比" type="number" min="0" max="100" step="1" :value="insertPercent" @input="insertPercent = $event.target.value" @keydown="handlePercentKeydown" />
          </label>
          <div class="keyboard-editor__nudges" role="group" aria-label="加点位置微调">
            <button type="button" aria-label="加点位置减少" @click="nudgePercent(-1)">− 1%</button>
            <button type="button" aria-label="加点位置增加" @click="nudgePercent(1)">+ 1%</button>
          </div>
          <p class="keyboard-editor__readout" data-testid="keyboard-insert-point">
            目标坐标：{{ insertPoint ? coordLabel(insertPoint) : '请选择线段并输入 0–100 之间且不为端点的位置' }}
          </p>
          <button type="button" :disabled="!canApplyInsert" @click="applyInsert">添加点</button>
        </template>
        <p v-else class="keyboard-editor__empty">该地区暂无可加点的共享线段。</p>
      </fieldset>

      <fieldset v-if="mode === 'split'" class="keyboard-editor__group" data-testid="keyboard-split-editor">
        <legend>分割线坐标</legend>
        <p v-if="!line.length" class="keyboard-editor__empty">尚无分割点，请至少添加两个点。</p>
        <div v-for="(point, index) in line" :key="index" class="keyboard-editor__split-row">
          <span>点 {{ index + 1 }}</span>
          <input type="number" step="any" :aria-label="`分割点 ${index + 1} 经度`" :value="point[0]" @change="updateLinePoint(index, 0, $event.target.value, $event.target)" @keydown="handleLinePointKeydown($event, index, 0)" />
          <input type="number" step="any" :aria-label="`分割点 ${index + 1} 纬度`" :value="point[1]" @change="updateLinePoint(index, 1, $event.target.value, $event.target)" @keydown="handleLinePointKeydown($event, index, 1)" />
          <button type="button" :aria-label="`删除分割点 ${index + 1}`" @click="removeSplitPoint(index)">删除该点</button>
        </div>
        <div class="keyboard-editor__grid">
          <label>新点经度<input aria-label="分割线新点经度" type="number" step="any" :value="splitLon" @input="splitLon = $event.target.value" /></label>
          <label>新点纬度<input aria-label="分割线新点纬度" type="number" step="any" :value="splitLat" @input="splitLat = $event.target.value" /></label>
        </div>
        <p v-if="splitAddInvalid" class="keyboard-editor__error" role="status">经度须在 -180–180 之间，纬度须在 -90–90 之间。</p>
        <button type="button" :disabled="!splitAddPoint" @click="addSplitPoint">添加分割点</button>
        <p class="keyboard-editor__hint">也可在“分割地区”填写名称后点击“完成分割”，或在工具栏按 5 切换到分割工具。</p>
      </fieldset>
    </details>
  </section>
</template>

<style scoped>
.keyboard-editor { padding: 10px; border: 1px solid #d9e3e0; border-radius: var(--radius-card); background: #f7faf9; overflow-wrap: anywhere; }
.keyboard-editor summary { cursor: pointer; color: #087f78; font-weight: 700; }
.keyboard-editor__hint { margin: 6px 0; color: #526965; font-size: 12px; line-height: 1.5; }
.keyboard-editor__field { margin-top: 8px; }
.keyboard-editor__group { display: grid; gap: 6px; margin: 10px 0 0; padding: 8px; border: 1px solid #d9e3e0; border-radius: var(--radius-control); background: white; min-width: 0; }
.keyboard-editor__group legend { padding: 0 4px; color: #263d40; font-weight: 700; }
.keyboard-editor label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; font-weight: 600; min-width: 0; }
.keyboard-editor select, .keyboard-editor input { width: 100%; min-width: 0; min-height: 34px; padding: 6px; border: 1px solid #a9bcb7; border-radius: var(--radius-control); background: white; color: inherit; font: inherit; font-weight: 400; }
.keyboard-editor button { min-height: 34px; padding: 6px 8px; border: 1px solid #a9bcb7; border-radius: var(--radius-control); background: white; color: inherit; font: inherit; cursor: pointer; }
.keyboard-editor button:disabled { opacity: .5; cursor: not-allowed; }
.keyboard-editor select:focus-visible, .keyboard-editor input:focus-visible, .keyboard-editor button:focus-visible, .keyboard-editor summary:focus-visible { outline: 2px solid var(--teal, #087f78); outline-offset: 2px; }
.keyboard-editor__grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px; }
.keyboard-editor__nudges { display: flex; flex-wrap: wrap; gap: 6px; }
.keyboard-editor__nudges button { flex: 1 1 48px; }
.keyboard-editor__actions { display: flex; flex-wrap: wrap; gap: 6px; }
.keyboard-editor__actions button { flex: 1 1 110px; }
.keyboard-editor__readout { margin: 0; font-size: 12px; line-height: 1.45; color: #263d40; }
.keyboard-editor__empty { margin: 0; color: #526965; font-size: 12px; }
.keyboard-editor__error { margin: 0; color: #a53325; font-size: 12px; }
.keyboard-editor__split-row { display: grid; grid-template-columns: auto minmax(0, 1fr) minmax(0, 1fr) auto; gap: 6px; align-items: center; margin-bottom: 6px; }
.keyboard-editor__split-row span { font-size: 12px; font-weight: 600; }
@media (max-width: 760px) { .keyboard-editor__grid { grid-template-columns: 1fr; } }
</style>
