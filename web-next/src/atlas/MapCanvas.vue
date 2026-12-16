<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { project } from './geo.js'

const props = defineProps({
  items: { type: Array, default: () => [] },
  bbox: { type: Array, default: null },
  fitKey: { type: String, default: '' },
  selectedId: { type: String, default: '' },
  hoverId: { type: String, default: '' },
  showRevisions: { type: Boolean, default: false },
  revisionItems: { type: Array, default: () => [] },
  revisedIds: { type: Object, default: null },
  nameOverrides: { type: Object, default: null }
})

const emit = defineEmits(['select', 'hover'])

const FILLS = ['#e9e3d5', '#e5dece', '#ede7da', '#e7e0d1', '#ebe4d5', '#e3dccb']

const rootEl = ref(null)
const size = reactive({ w: 0, h: 0 })
const view = reactive({ cx: 0, cy: 0, w: 1 })
const baseFitW = ref(1)
const hasFit = ref(false)
const dragging = ref(false)
let isFitted = true

let resizeObserver = null
let pointers = new Map()
let gesture = null
let dragStart = null
let moved = false
let listening = false

const bounds = computed(() => {
  const b = props.bbox
  if (!Array.isArray(b) || b.length !== 4) return null
  const [minX, minY, maxX, maxY] = b
  if (![minX, minY, maxX, maxY].every(Number.isFinite)) return null
  if (maxX <= minX || maxY <= minY) return null
  return { minX, minY, maxX, maxY, w: maxX - minX, h: maxY - minY }
})

const aspect = computed(() => (size.w > 0 && size.h > 0 ? size.w / size.h : 1.6))
const viewH = computed(() => view.w / aspect.value)
const viewMinX = computed(() => view.cx - view.w / 2)
const viewMinY = computed(() => view.cy - viewH.value / 2)
const viewBox = computed(() => `${viewMinX.value} ${viewMinY.value} ${view.w} ${viewH.value}`)
const minW = computed(() => baseFitW.value / 16)
const maxW = computed(() => baseFitW.value * 1.15)
const unitPerPx = computed(() => (size.w > 0 ? view.w / size.w : 1))

const selectedItem = computed(() => props.items.find((item) => item.id === props.selectedId) || null)
const hoveredItem = computed(() => {
  if (!props.hoverId || props.hoverId === props.selectedId) return null
  return props.items.find((item) => item.id === props.hoverId) || null
})

function fillFor(item) {
  const text = String(item.code || item.id || '')
  let hash = 0
  for (let i = 0; i < text.length; i++) hash = (hash * 31 + text.charCodeAt(i)) >>> 0
  return FILLS[hash % FILLS.length]
}

function fit() {
  const b = bounds.value
  if (!b || !size.w || !size.h) return
  const fitW = Math.max(b.w, b.h * aspect.value) * 1.12
  if (!Number.isFinite(fitW) || fitW <= 0) return
  baseFitW.value = fitW
  view.w = fitW
  view.cx = (b.minX + b.maxX) / 2
  view.cy = (b.minY + b.maxY) / 2
  hasFit.value = true
  isFitted = true
}

function clampView() {
  const b = bounds.value
  if (!b) return
  const marginX = b.w * 0.22
  const marginY = b.h * 0.22
  view.cx = Math.min(b.maxX + marginX, Math.max(b.minX - marginX, view.cx))
  view.cy = Math.min(b.maxY + marginY, Math.max(b.minY - marginY, view.cy))
}

function clampWidth(w) {
  return Math.min(maxW.value, Math.max(minW.value, w))
}

function zoomAt(px, py, factor) {
  if (!bounds.value || !Number.isFinite(px) || !Number.isFinite(py)) return
  const nextW = clampWidth(view.w * factor)
  if (Math.abs(nextW - view.w) < 1e-6) return
  const ratio = nextW / view.w
  view.cx = px - (px - view.cx) * ratio
  view.cy = py - (py - view.cy) * ratio
  view.w = nextW
  isFitted = false
  clampView()
}

function zoomIn() {
  zoomAt(view.cx, view.cy, 0.72)
}

function zoomOut() {
  zoomAt(view.cx, view.cy, 1.38)
}

function svgPointFromClient(clientX, clientY) {
  const el = rootEl.value
  if (!el) return null
  const rect = el.getBoundingClientRect()
  if (!rect.width || !rect.height) return null
  return [
    viewMinX.value + ((clientX - rect.left) / rect.width) * view.w,
    viewMinY.value + ((clientY - rect.top) / rect.height) * viewH.value
  ]
}

function focusOn(id) {
  const item = props.items.find((entry) => entry.id === id)
  const b = bounds.value
  if (!item || !b || !size.w || !size.h) return
  const bw = Math.max(item.bbox[2] - item.bbox[0], b.w / 14)
  const bh = Math.max(item.bbox[3] - item.bbox[1], b.h / 14)
  const target = Math.max(bw * 2.7, bh * aspect.value * 2.7, baseFitW.value / 8)
  view.w = clampWidth(target)
  view.cx = (item.bbox[0] + item.bbox[2]) / 2
  view.cy = (item.bbox[1] + item.bbox[3]) / 2
  isFitted = false
  clampView()
}

function onWheel(event) {
  if (!bounds.value) return
  const point = svgPointFromClient(event.clientX, event.clientY)
  if (!point) return
  let delta = event.deltaY
  if (event.deltaMode === 1) delta *= 32
  else if (event.deltaMode === 2) delta *= 400
  delta = Math.max(-480, Math.min(480, delta))
  zoomAt(point[0], point[1], Math.exp(delta * 0.0014))
}

function addWindowListeners() {
  if (listening) return
  listening = true
  window.addEventListener('pointermove', onPointerMove, { passive: true })
  window.addEventListener('pointerup', onPointerUp)
  window.addEventListener('pointercancel', onPointerUp)
}

function removeWindowListeners() {
  if (!listening) return
  listening = false
  window.removeEventListener('pointermove', onPointerMove)
  window.removeEventListener('pointerup', onPointerUp)
  window.removeEventListener('pointercancel', onPointerUp)
}

function onPointerDown(event) {
  if (event.pointerType === 'mouse' && event.button !== 0) return
  if (event.pointerType === 'touch' && event.isPrimary === false && pointers.size > 0) return
  const el = rootEl.value
  if (!el) return
  pointers.set(event.pointerId, { x: event.clientX, y: event.clientY })
  addWindowListeners()
  if (pointers.size === 1) {
    dragStart = { x: event.clientX, y: event.clientY, cx: view.cx, cy: view.cy }
    gesture = { type: 'pan' }
    moved = false
  } else if (pointers.size === 2) {
    const [a, b] = [...pointers.values()]
    const mid = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 }
    const anchor = svgPointFromClient(mid.x, mid.y)
    const rect = el.getBoundingClientRect()
    gesture = {
      type: 'pinch',
      dist: Math.hypot(a.x - b.x, a.y - b.y),
      w: view.w,
      anchor,
      rect
    }
    moved = true
    dragging.value = true
    emit('hover', '')
  }
}

function onPointerMove(event) {
  if (!pointers.has(event.pointerId)) return
  pointers.set(event.pointerId, { x: event.clientX, y: event.clientY })

  if (gesture && gesture.type === 'pinch' && pointers.size >= 2) {
    const [a, b] = [...pointers.values()]
    const dist = Math.hypot(a.x - b.x, a.y - b.y)
    const mid = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 }
    if (gesture.dist > 0 && dist > 0 && gesture.anchor && gesture.rect.width && gesture.rect.height) {
      const nextW = clampWidth(gesture.w * (gesture.dist / dist))
      const nextH = nextW / aspect.value
      const fx = (mid.x - gesture.rect.left) / gesture.rect.width
      const fy = (mid.y - gesture.rect.top) / gesture.rect.height
      view.w = nextW
      view.cx = gesture.anchor[0] + nextW / 2 - fx * nextW
      view.cy = gesture.anchor[1] + nextH / 2 - fy * nextH
      isFitted = false
      clampView()
    }
    return
  }

  if (gesture && gesture.type === 'pan' && dragStart && size.w > 0 && size.h > 0) {
    const dx = event.clientX - dragStart.x
    const dy = event.clientY - dragStart.y
    if (!moved && Math.abs(dx) + Math.abs(dy) > 3) {
      moved = true
      dragging.value = true
      emit('hover', '')
    }
    if (moved) {
      view.cx = dragStart.cx - dx * (view.w / size.w)
      view.cy = dragStart.cy - dy * (viewH.value / size.h)
      isFitted = false
      clampView()
    }
  }
}

function onPointerUp(event) {
  if (!pointers.has(event.pointerId)) return
  pointers.delete(event.pointerId)
  if (pointers.size === 0) {
    gesture = null
    dragStart = null
    dragging.value = false
    removeWindowListeners()
  } else if (pointers.size === 1) {
    const [only] = [...pointers.values()]
    dragStart = { x: only.x, y: only.y, cx: view.cx, cy: view.cy }
    gesture = { type: 'pan' }
  }
}

function onPointerLeave() {
  if (pointers.size === 0 && props.hoverId) emit('hover', '')
}

function onPathClick(id) {
  if (moved) return
  emit('select', id)
}

function onBackgroundClick() {
  if (moved) return
  emit('select', '')
}

function onDblClick(event) {
  if (!bounds.value) return
  const point = svgPointFromClient(event.clientX, event.clientY)
  if (!point) return
  zoomAt(point[0], point[1], 1 / 1.8)
}

function onKeydown(event) {
  if (!bounds.value) return
  const target = event.target
  if (target && target !== rootEl.value && /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName)) return
  const step = view.w * 0.12
  let handled = true
  if (event.key === 'ArrowLeft') view.cx -= step
  else if (event.key === 'ArrowRight') view.cx += step
  else if (event.key === 'ArrowUp') view.cy -= step
  else if (event.key === 'ArrowDown') view.cy += step
  else if (event.key === '+' || event.key === '=') zoomAt(view.cx, view.cy, 0.75)
  else if (event.key === '-' || event.key === '_') zoomAt(view.cx, view.cy, 1.33)
  else if (event.key === 'Home' || event.key === '0') fit()
  else if (event.key === 'Escape') {
    emit('select', '')
    emit('hover', '')
  } else handled = false
  if (!handled) return
  event.preventDefault()
  if (event.key.startsWith('Arrow')) {
    isFitted = false
    clampView()
  }
}

function onEnter(id) {
  if (!dragging.value) emit('hover', id)
}

function onLeave(id) {
  if (props.hoverId === id) emit('hover', '')
}

const graticulePath = computed(() => {
  let d = ''
  for (let lon = 70; lon <= 140; lon += 10) {
    let segment = ''
    for (let lat = 5; lat <= 58; lat += 1.5) {
      const [x, y] = project(lon, lat)
      if (!Number.isFinite(x) || !Number.isFinite(y)) continue
      segment += `${segment ? 'L' : 'M'}${x.toFixed(1)} ${y.toFixed(1)}`
    }
    d += segment
  }
  for (let lat = 10; lat <= 55; lat += 10) {
    let segment = ''
    for (let lon = 55; lon <= 150; lon += 2) {
      const [x, y] = project(lon, lat)
      if (!Number.isFinite(x) || !Number.isFinite(y)) continue
      segment += `${segment ? 'L' : 'M'}${x.toFixed(1)} ${y.toFixed(1)}`
    }
    d += segment
  }
  return d
})

const labels = computed(() => {
  if (!size.w || !size.h || !bounds.value) return []
  const W = size.w
  const H = size.h
  const minX = viewMinX.value
  const minY = viewMinY.value
  const w = view.w
  const h = viewH.value
  const zoom = baseFitW.value / w
  const unit = w / W
  const candidates = []

  for (const item of props.items) {
    if (!item.centroid) continue
    const selected = item.id === props.selectedId
    const hovered = item.id === props.hoverId
    let visible = selected || hovered
    if (!visible) {
      if (item.level === 'province') visible = zoom >= 0.82 || props.items.length <= 40
      else if (item.level === 'prefecture') visible = zoom >= 1.45 || (props.items.length <= 22 && zoom >= 0.95)
      else visible = zoom >= 2.4 || (props.items.length <= 30 && zoom >= 0.98)
    }
    if (!visible) continue
    const sx = ((item.centroid[0] - minX) / w) * W
    const sy = ((item.centroid[1] - minY) / h) * H
    if (sx < -60 || sx > W + 60 || sy < -30 || sy > H + 30) continue
    if (!selected && !hovered) {
      const sw = ((item.bbox[2] - item.bbox[0]) / w) * W
      const sh = ((item.bbox[3] - item.bbox[1]) / h) * H
      if (item.level !== 'province' && sw < 30 && sh < 16) continue
    }
    let text = item.label || item.name
    if (props.nameOverrides && props.nameOverrides[item.id]) {
      text = String(props.nameOverrides[item.id])
    }
    text = String(text || '').trim()
    if (!text) continue
    candidates.push({
      item,
      text,
      selected,
      hovered,
      sx,
      sy,
      priority: selected ? 3 : hovered ? 2 : 1,
      area: item.area
    })
  }

  candidates.sort((a, b) => (b.priority - a.priority) || (b.area - a.area))
  const placed = []
  const result = []
  for (const candidate of candidates) {
    const fontPx = candidate.selected ? 13 : candidate.hovered ? 12 : 11
    const textWidth = candidate.text.length * fontPx * 1.04 + 6
    const textHeight = fontPx + 6
    const box = [
      candidate.sx - textWidth / 2,
      candidate.sy - textHeight / 2,
      candidate.sx + textWidth / 2,
      candidate.sy + textHeight / 2
    ]
    if (!candidate.selected && !candidate.hovered) {
      let overlaps = false
      for (const other of placed) {
        if (!(box[2] < other[0] || box[0] > other[2] || box[3] < other[1] || box[1] > other[3])) {
          overlaps = true
          break
        }
      }
      if (overlaps) continue
    }
    placed.push(box)
    result.push({
      id: candidate.item.id,
      x: candidate.item.centroid[0],
      y: candidate.item.centroid[1],
      text: candidate.text,
      fontSize: fontPx * unit,
      halo: 2.6 * unit,
      selected: candidate.selected,
      hovered: candidate.hovered
    })
  }
  return result
})

const revisionMarkers = computed(() => {
  if (!props.showRevisions || !props.revisedIds || typeof props.revisedIds.has !== 'function') return []
  const ids = props.revisedIds
  const out = []
  for (const item of props.items) {
    if (ids.has(item.id) && item.centroid) {
      out.push({ id: item.id, x: item.centroid[0], y: item.centroid[1] })
    }
  }
  return out
})

const scaleInfo = computed(() => {
  if (!size.w || !view.w) return null
  const kmPerPx = view.w / size.w
  const raw = kmPerPx * 108
  if (!Number.isFinite(raw) || raw <= 0) return null
  const pow = 10 ** Math.floor(Math.log10(raw))
  const mult = raw / pow
  const nice = (mult >= 5 ? 5 : mult >= 2 ? 2 : 1) * pow
  const width = nice / kmPerPx
  let text
  if (nice >= 100) text = `${Math.round(nice)} km`
  else if (nice >= 1) text = `${Number(nice.toFixed(1))} km`
  else text = `${Math.round(nice * 1000)} m`
  return { width: Math.max(26, Math.min(150, width)), text }
})

watch(() => props.fitKey, () => {
  nextTick(() => fit())
})

watch(bounds, (value) => {
  if (value && (!hasFit.value || props.fitKey) && size.w && size.h) {
    nextTick(() => fit())
  }
})

function applySize() {
  const el = rootEl.value
  if (!el) return
  const rect = el.getBoundingClientRect()
  size.w = Math.round(rect.width)
  size.h = Math.round(rect.height)
  if (bounds.value && (!hasFit.value || isFitted)) fit()
}

onMounted(() => {
  const el = rootEl.value
  if (!el) return
  applySize()
  if (typeof ResizeObserver !== 'undefined') {
    resizeObserver = new ResizeObserver(() => applySize())
    resizeObserver.observe(el)
  }
  window.addEventListener('resize', applySize)
})

onBeforeUnmount(() => {
  resizeObserver?.disconnect()
  resizeObserver = null
  window.removeEventListener('resize', applySize)
  removeWindowListeners()
  pointers = new Map()
  gesture = null
  dragStart = null
})

defineExpose({ fit, zoomIn, zoomOut, focusOn, resetView: fit })
</script>

<template>
  <div
    ref="rootEl"
    class="map"
    :class="{ 'is-dragging': dragging, 'is-empty': !bounds }"
    role="application"
    aria-label="行政区划地图，可拖拽平移、滚轮缩放、点击选择区划"
    tabindex="0"
    @wheel.prevent="onWheel"
    @pointerdown="onPointerDown"
    @pointerleave="onPointerLeave"
    @dblclick="onDblClick"
    @keydown="onKeydown"
  >
    <svg class="map__svg" :viewBox="viewBox" preserveAspectRatio="xMidYMid meet" aria-hidden="true" @click="onBackgroundClick">
      <g v-if="bounds" class="map__layer">
        <path class="map__graticule" :d="graticulePath" />
        <g class="map__units">
          <path
            v-for="item in items"
            :key="item.id"
            :d="item.d"
            class="unit"
            :class="{
              'is-selected': item.id === selectedId,
              'is-hover': item.id === hoverId && item.id !== selectedId
            }"
            :style="{ '--unit-fill': fillFor(item) }"
            fill-rule="evenodd"
            vector-effect="non-scaling-stroke"
            @pointerenter="onEnter(item.id)"
            @pointerleave="onLeave(item.id)"
            @click.stop="onPathClick(item.id)"
          />
        </g>

        <g v-if="showRevisions && revisionItems.length" class="map__revisions" aria-hidden="true">
          <path
            v-for="revision in revisionItems"
            :key="revision.id"
            :d="revision.d"
            class="revision-geom"
            fill-rule="evenodd"
            vector-effect="non-scaling-stroke"
          />
        </g>

        <g class="map__outlines" aria-hidden="true">
          <path
            v-if="hoveredItem"
            :d="hoveredItem.d"
            class="outline outline--hover"
            fill-rule="evenodd"
            vector-effect="non-scaling-stroke"
          />
          <path
            v-if="selectedItem"
            :d="selectedItem.d"
            class="outline outline--selected"
            fill-rule="evenodd"
            vector-effect="non-scaling-stroke"
          />
        </g>

        <g v-if="showRevisions && revisionMarkers.length" class="map__markers" aria-hidden="true">
          <circle
            v-for="marker in revisionMarkers"
            :key="marker.id"
            :cx="marker.x"
            :cy="marker.y"
            :r="3.4 * unitPerPx"
            class="revision-marker"
            vector-effect="non-scaling-stroke"
          />
        </g>

        <g v-if="labels.length" class="map__labels" aria-hidden="true">
          <text
            v-for="label in labels"
            :key="label.id"
            :x="label.x"
            :y="label.y"
            :font-size="label.fontSize"
            :stroke-width="label.halo"
            class="map__label"
            :class="{ 'is-selected': label.selected, 'is-hover': label.hovered }"
            text-anchor="middle"
            dominant-baseline="central"
            paint-order="stroke"
          >{{ label.text }}</text>
        </g>
      </g>
    </svg>

    <div v-if="scaleInfo" class="map__scale" aria-hidden="true">
      <span class="map__scale-bar" :style="{ width: `${scaleInfo.width}px` }"></span>
      <span class="map__scale-text">{{ scaleInfo.text }}</span>
    </div>
  </div>
</template>

<style scoped>
.map {
  position: absolute;
  inset: 0;
  overflow: hidden;
  background:
    radial-gradient(120% 95% at 68% 12%, rgba(8, 127, 120, 0.055) 0%, rgba(250, 249, 245, 0) 55%),
    radial-gradient(90% 80% at 12% 92%, rgba(20, 47, 64, 0.05) 0%, rgba(250, 249, 245, 0) 60%),
    #faf9f5;
  cursor: grab;
  touch-action: none;
  user-select: none;
  -webkit-user-select: none;
  outline: none;
}

.map:focus-visible {
  box-shadow: inset 0 0 0 2px rgba(8, 127, 120, 0.55);
}

.map.is-dragging {
  cursor: grabbing;
}

.map__svg {
  display: block;
  width: 100%;
  height: 100%;
}

.map__layer {
  pointer-events: visiblePainted;
}

.map__graticule {
  fill: none;
  stroke: rgba(20, 47, 64, 0.09);
  stroke-width: 0.7;
  stroke-dasharray: 2 3;
  pointer-events: none;
}

.map__units,
.map__revisions,
.map__outlines,
.map__markers,
.map__labels {
  pointer-events: none;
}

.unit {
  fill: var(--unit-fill, #e8e2d4);
  stroke: #fbfaf6;
  stroke-width: 0.85;
  stroke-linejoin: round;
  pointer-events: auto;
  cursor: pointer;
  transition: fill 0.13s ease, stroke 0.13s ease;
}

.unit.is-hover {
  fill: #d5eae6;
  stroke: #0a6f69;
  stroke-width: 1.15;
}

.unit.is-selected {
  fill: #bfe0da;
  stroke: #05635e;
  stroke-width: 1.3;
}

.map.is-dragging .unit {
  pointer-events: none;
}

.outline {
  fill: none;
  stroke-linejoin: round;
  pointer-events: none;
}

.outline--hover {
  stroke: rgba(5, 99, 94, 0.7);
  stroke-width: 1.4;
}

.outline--selected {
  stroke: #05635e;
  stroke-width: 1.9;
}

.revision-geom {
  fill: rgba(188, 120, 26, 0.09);
  stroke: #b87318;
  stroke-width: 1.5;
  stroke-dasharray: 5 3;
  stroke-linejoin: round;
  pointer-events: none;
}

.revision-marker {
  fill: #c07a1a;
  stroke: #faf9f5;
  stroke-width: 1.3;
  pointer-events: none;
}

.map__label {
  fill: #142f40;
  stroke: #faf9f5;
  stroke-linejoin: round;
  pointer-events: none;
  font-family: var(--font-sans, "Inter", "PingFang SC", "Microsoft YaHei", sans-serif);
  font-weight: 500;
  letter-spacing: 0.02em;
}

.map__label.is-hover {
  fill: #05635e;
  font-weight: 600;
}

.map__label.is-selected {
  fill: #054d49;
  font-weight: 700;
}

.map__scale {
  position: absolute;
  right: 18px;
  bottom: 86px;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 3px;
  color: var(--ink-soft, #3c5766);
  font-family: var(--font-mono, monospace);
  font-size: 10.5px;
  line-height: 1;
  pointer-events: none;
  text-shadow: 0 1px 2px rgba(250, 249, 245, 0.9);
}

.map__scale-bar {
  display: block;
  height: 5px;
  border: 1px solid rgba(20, 47, 64, 0.55);
  border-top: 0;
  background:
    linear-gradient(90deg, rgba(20, 47, 64, 0.55) 0 50%, transparent 50% 100%);
}

.map__scale-text {
  letter-spacing: 0.04em;
}

@media (max-width: 860px) {
  .map__scale {
    right: 12px;
    bottom: 74px;
  }
}
</style>
