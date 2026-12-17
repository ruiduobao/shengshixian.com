<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import SatelliteTiles from './SatelliteTiles.vue'
import { satelliteSources } from './satelliteSources.js'

const satelliteEnabled = ref(false)
const satelliteSourceId = ref(satelliteSources[0]?.id ?? '')
const satelliteOpacity = ref(0.75)
const satelliteError = ref('')
const satelliteSource = computed(() => satelliteSources.find(source => source.id === satelliteSourceId.value))
watch([satelliteSourceId, satelliteEnabled], () => { satelliteError.value = '' })
function onSatelliteError(error) {
  if (error?.sourceId !== satelliteSourceId.value) return
  satelliteError.value = '部分卫星影像加载失败，请检查网络或切换图源。'
}

const props = defineProps({
  features: { type: Array, default: () => [] },
  selectedId: { type: String, default: '' },
  mode: { type: String, default: 'select' },
  line: { type: Array, default: () => [] }
})
const emit = defineEmits(['select', 'operation', 'line'])
const svg = ref(null)
const controlScale = ref(1)
const visibleViewport = ref(null)
let resizeObserver
function updateControlScale() {
  const matrix = svg.value?.getScreenCTM()
  const scale = matrix && Math.hypot(matrix.a, matrix.b)
  if (scale > 0) controlScale.value = 1 / scale
  if (!matrix || !svg.value) { visibleViewport.value = null; return }
  try {
    const rect = svg.value.getBoundingClientRect()
    if (!rect.width || !rect.height) { visibleViewport.value = null; return }
    const inverse = matrix.inverse()
    const point = svg.value.createSVGPoint()
    const corners = [[rect.left, rect.top], [rect.right, rect.top], [rect.right, rect.bottom], [rect.left, rect.bottom]].map(([x, y]) => {
      point.x = x; point.y = y
      return point.matrixTransform(inverse)
    })
    visibleViewport.value = { left: Math.min(...corners.map(p => p.x)), right: Math.max(...corners.map(p => p.x)), top: Math.min(...corners.map(p => p.y)), bottom: Math.max(...corners.map(p => p.y)) }
  } catch { visibleViewport.value = null }
}
onMounted(() => {
  updateControlScale()
  if (typeof ResizeObserver !== 'undefined') {
    resizeObserver = new ResizeObserver(updateControlScale)
    resizeObserver.observe(svg.value)
  }
  window.addEventListener('resize', updateControlScale)
})
onBeforeUnmount(() => { resizeObserver?.disconnect(); window.removeEventListener('resize', updateControlScale) })
const zoom = ref(1)
const pan = ref({ x: 0, y: 0 })
const preview = ref(null)
const hoverFeature = ref('')
const hoverVertex = ref('')
const splitCursor = ref(null)
const pointers = new Map()
let gesture = null
let insertTimer = null
let pendingInsert = null
let lastTap = null
const W = 1000
const H = 600
const valid = p => Array.isArray(p) && Number.isFinite(p[0]) && Number.isFinite(p[1])
const equal = (a, b) => valid(a) && valid(b) && a[0] === b[0] && a[1] === b[1]
const idOf = f => String(f?.properties?.featureId ?? f?.id ?? f?.properties?.id ?? '')
const polygons = geometry => geometry?.type === 'Polygon' ? [geometry.coordinates] : geometry?.type === 'MultiPolygon' ? geometry.coordinates : []
const ringsOf = feature => (polygons(feature?.geometry) || []).flatMap(p => Array.isArray(p) ? p.filter(Array.isArray) : [])
const base = computed(() => {
  const points = props.features.flatMap(ringsOf).flat().filter(valid)
  if (!points.length) return { cx: 0, cy: 0, scale: 1 }
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
  for (const [x, y] of points) { minX = Math.min(minX, x); maxX = Math.max(maxX, x); minY = Math.min(minY, y); maxY = Math.max(maxY, y) }
  const dx = maxX - minX, dy = maxY - minY
  return { cx: (minX + maxX) / 2, cy: (minY + maxY) / 2, scale: Math.min((W - 80) / (dx || 1), (H - 80) / (dy || 1)) }
})
function project(p) { return [W / 2 + (p[0] - base.value.cx) * base.value.scale, H / 2 - (p[1] - base.value.cy) * base.value.scale] }
function unproject(p) { return [(p[0] - W / 2) / base.value.scale + base.value.cx, (H / 2 - p[1]) / base.value.scale + base.value.cy] }
const layerDownloadHref = computed(() => {
  const home = 'https://layerdownload.ruiduobao.com/'
  const { cx, cy, scale } = base.value
  const { x, y } = pan.value
  const z = zoom.value
  const viewport = visibleViewport.value
  if (!props.features.some(feature => ringsOf(feature).some(ring => ring.some(valid))) || !viewport || ![cx, cy, scale, x, y, z, viewport.left, viewport.right, viewport.top, viewport.bottom].every(Number.isFinite) || scale <= 0 || z <= 0) return home
  const [west, north] = unproject([(viewport.left - x) / z, (viewport.top - y) / z])
  const [east, south] = unproject([(viewport.right - x) / z, (viewport.bottom - y) / z])
  if (![west, south, east, north].every(Number.isFinite) || west >= east || south >= north || east <= -180 || west >= 180 || north <= -90 || south >= 90) return home
  const clamp = (value, min, max) => Math.max(min, Math.min(max, value))
  const bounds = [clamp(west, -180, 180), clamp(south, -90, 90), clamp(east, -180, 180), clamp(north, -90, 90)].map(value => Number(value.toFixed(5)))
  if (bounds[0] >= bounds[2] || bounds[1] >= bounds[3]) return home
  return `${home}?bbox=${bounds.map(value => value.toFixed(5)).join(',')}`
})
// Match topology.js: permit floating-point roundoff, never geographic snapping.
function collinear(a, b, c) {
  const x = (b[0] - a[0]) * (c[1] - a[1]), y = (b[1] - a[1]) * (c[0] - a[0])
  const error = Number.EPSILON * 8 * (Math.abs(x) + Math.abs(y) +
    (Math.abs(b[0] - a[0]) + Math.abs(c[0] - a[0])) * Math.max(Math.abs(a[1]), Math.abs(b[1]), Math.abs(c[1])) +
    (Math.abs(b[1] - a[1]) + Math.abs(c[1] - a[1])) * Math.max(Math.abs(a[0]), Math.abs(b[0]), Math.abs(c[0])))
  return Math.abs(x - y) <= error
}
const onSegment = (p, a, b) => collinear(a, b, p) && p[0] >= Math.min(a[0], b[0]) && p[0] <= Math.max(a[0], b[0]) && p[1] >= Math.min(a[1], b[1]) && p[1] <= Math.max(a[1], b[1])
function overlap(a, b, c, d) {
  if (equal(a, b) || equal(c, d) || !collinear(a, b, c) || !collinear(a, b, d)) return false
  const axis = a[0] !== b[0] ? 0 : 1
  return Math.max(Math.min(a[axis], b[axis]), Math.min(c[axis], d[axis])) < Math.min(Math.max(a[axis], b[axis]), Math.max(c[axis], d[axis]))
}
function sameScope(feature) {
  const a = selected.value?.properties, b = feature?.properties
  return a && b && a.year != null && a.year !== '' && a.level != null && a.level !== '' && String(a.year) === String(b.year) && String(a.level) === String(b.level)
}
function shown(p, feature) { return preview.value && sameScope(feature) && equal(p, preview.value.from) ? preview.value.to : p }
function path(feature) {
  return ringsOf(feature).map(ring => {
    const source = ring.filter(valid), points = []
    for (let i = 0; i < source.length; i++) {
      const p = source[i], next = source[(i + 1) % source.length]
      points.push(project(shown(p, feature)))
      if (preview.value && sameScope(feature) && !equal(p, preview.value.from) && !equal(next, preview.value.from) && onSegment(preview.value.from, p, next) && shared.value.incident.get(pointKey(preview.value.from))?.some(edge => overlap(p, next, edge.a, edge.b))) points.push(project(preview.value.to))
    }
    return points.length >= 3 ? `M${points.map(p => p.join(',')).join('L')}Z` : ''
  }).join(' ')
}
const rendered = computed(() => props.features.map((feature, index) => {
  const id = idOf(feature)
  const outer = polygons(feature?.geometry).flatMap(p => Array.isArray(p?.[0]) ? [p[0]] : []).sort((a, b) => b.length - a.length)[0] || []
  const pts = outer.filter(valid).map(p => project(shown(p, feature)))
  const label = pts.length ? [pts.reduce((s, p) => s + p[0], 0) / pts.length, pts.reduce((s, p) => s + p[1], 0) / pts.length] : null
  return { feature, id, key: `${id}-${index}`, d: path(feature), label, name: String(feature?.properties?.name ?? feature?.properties?.NAME ?? id) }
}))
const selected = computed(() => props.features.find(f => idOf(f) === props.selectedId))
const pointKey = p => `${p[0]},${p[1]}`
function edgesOf(feature) {
  const result = []
  for (const ring of ringsOf(feature)) {
    if (ring.length < 4 || !equal(ring[0], ring[ring.length - 1]) || !ring.every(p => valid(p) && p.length === 2)) continue
    for (let i = 0; i < ring.length - 1; i++) if (!equal(ring[i], ring[i + 1])) result.push({ a: ring[i], b: ring[i + 1] })
  }
  return result
}
const shared = computed(() => {
  const edges = edgesOf(selected.value), incident = new Map(), move = new Map(), del = new Map(), portions = []
  for (const edge of edges) for (const p of [edge.a, edge.b]) {
    const key = pointKey(p)
    if (!incident.has(key)) incident.set(key, [])
    incident.get(key).push(edge)
  }
  if (!edges.length || !sameScope(selected.value)) return { incident, move, del, portions }
  const all = props.features.filter(sameScope).flatMap(feature => edgesOf(feature).map(edge => ({ ...edge, feature })))
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
  for (const { a, b } of all) for (const p of [a, b]) { minX = Math.min(minX, p[0]); minY = Math.min(minY, p[1]); maxX = Math.max(maxX, p[0]); maxY = Math.max(maxY, p[1]) }
  const cells = new Map(), size = 128
  const cellX = x => Math.max(0, Math.min(size - 1, Math.floor((x - minX) / (maxX - minX || 1) * size)))
  const cellY = y => Math.max(0, Math.min(size - 1, Math.floor((y - minY) / (maxY - minY || 1) * size)))
  function visit(a, b, fn) {
    if (Math.max(a[0], b[0]) < minX || Math.min(a[0], b[0]) > maxX || Math.max(a[1], b[1]) < minY || Math.min(a[1], b[1]) > maxY) return
    for (let x = cellX(Math.min(a[0], b[0])); x <= cellX(Math.max(a[0], b[0])); x++) for (let y = cellY(Math.min(a[1], b[1])); y <= cellY(Math.max(a[1], b[1])); y++) fn(x * size + y)
  }
  all.forEach((edge, i) => visit(edge.a, edge.b, key => { if (!cells.has(key)) cells.set(key, []); cells.get(key).push(i) }))
  function candidates(a, b) {
    const found = new Set()
    visit(a, b, key => { for (const i of cells.get(key) || []) found.add(i) })
    return [...found].map(i => all[i])
  }
  // Same interval-union test as topology.js, excluding the feature being checked.
  function covered(a, b, owner) {
    const axis = a[0] !== b[0] ? 0 : 1
    const lo = Math.min(a[axis], b[axis]), hi = Math.max(a[axis], b[axis])
    const intervals = candidates(a, b).filter(e => e.feature !== owner && overlap(a, b, e.a, e.b))
      .map(e => [Math.max(lo, Math.min(e.a[axis], e.b[axis])), Math.min(hi, Math.max(e.a[axis], e.b[axis]))]).sort((x, y) => x[0] - y[0])
    let end = lo
    for (const [start, stop] of intervals) { if (start > end) return false; end = Math.max(end, stop); if (end >= hi) return true }
    return false
  }
  for (const edge of edges) {
    if (covered(edge.a, edge.b, selected.value)) portions.push({ ...edge, start: edge.a, end: edge.b })
  }
  for (const [key, branches] of incident) {
    const p = branches[0].a && (pointKey(branches[0].a) === key ? branches[0].a : branches[0].b)
    const touching = candidates(p, p).filter(e => onSegment(p, e.a, e.b))
    if (!touching.some(e => e.feature !== selected.value)) continue
    if (!touching.every(e => [e.a, e.b].every(endpoint => equal(endpoint, p) || covered(p, endpoint, e.feature)))) continue
    move.set(key, p)
    if (touching.some(e => e.feature !== selected.value && (equal(p, e.a) || equal(p, e.b)))) del.set(key, p)
  }
  return { incident, move, del, portions }
})
const vertices = computed(() => {
  const points = [...(props.mode === 'delete' ? shared.value.del : shared.value.move).values()]
  const grid = new Map(), gap = 28 / zoom.value
  const result = points.map((point, i) => ({ point, xy: project(shown(point, selected.value)), key: pointKey(point), radius: 7 / zoom.value, hitRadius: 14 / zoom.value }))
  for (const v of result) {
    const x = Math.floor(v.xy[0] / gap), y = Math.floor(v.xy[1] / gap)
    for (let dx = -1; dx <= 1; dx++) for (let dy = -1; dy <= 1; dy++) for (const other of grid.get((x + dx) + ',' + (y + dy)) || []) {
      const distance = Math.hypot(v.xy[0] - other.xy[0], v.xy[1] - other.xy[1])
      v.radius = Math.min(v.radius, distance * 0.45); other.radius = Math.min(other.radius, distance * 0.45)
      v.hitRadius = Math.min(v.hitRadius, distance * 0.49); other.hitRadius = Math.min(other.hitRadius, distance * 0.49)
    }
    const key = x + ',' + y
    if (!grid.has(key)) grid.set(key, [])
    grid.get(key).push(v)
  }
  return result
})
const segments = computed(() => shared.value.portions.map(edge => ({ ...edge, pa: project(edge.start), pb: project(edge.end) })))
const linePoints = computed(() => props.line.filter(valid).map(project).map(p => p.join(',')).join(' '))
function screenPoint(event) {
  const point = svg.value.createSVGPoint()
  point.x = event.clientX; point.y = event.clientY
  const matrix = svg.value.getScreenCTM()
  if (!matrix) return [0, 0]
  const p = point.matrixTransform(matrix.inverse())
  return [p.x, p.y]
}
function localPoint(event) {
  const [x, y] = screenPoint(event)
  return [(x - pan.value.x) / zoom.value, (y - pan.value.y) / zoom.value]
}
function zoomAt(factor, center) {
  const old = zoom.value, next = Math.max(0.5, Math.min(2000, old * factor))
  pan.value = { x: center[0] - (center[0] - pan.value.x) * next / old, y: center[1] - (center[1] - pan.value.y) * next / old }
  zoom.value = next
}
function wheel(event) {
  const delta = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? H : 1)
  zoomAt(Math.exp(-Math.max(-1000, Math.min(1000, delta)) * 0.0015), screenPoint(event))
}
function fit(features) {
  const points = features.flatMap(ringsOf).flat().filter(valid).map(project)
  if (!points.length) return
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
  for (const [x, y] of points) { minX = Math.min(minX, x); maxX = Math.max(maxX, x); minY = Math.min(minY, y); maxY = Math.max(maxY, y) }
  const next = Math.max(0.5, Math.min(2000, Math.min((W - 80) / (maxX - minX || 1), (H - 80) / (maxY - minY || 1))))
  zoom.value = next
  pan.value = { x: W / 2 - (minX + maxX) / 2 * next, y: H / 2 - (minY + maxY) / 2 * next }
}
function fitSelection() { if (selected.value) fit([selected.value]) }
function fitAll() { fit(props.features) }
function zoomIn() { zoomAt(2, [W / 2, H / 2]) }
function zoomOut() { zoomAt(0.5, [W / 2, H / 2]) }
defineExpose({ fitSelection, fitAll, zoomIn, zoomOut })
function cancelInsert() { clearTimeout(insertTimer); insertTimer = null; pendingInsert = null }
function insertAt(edge, p) {
  const { a, b, start, end, pa, pb } = edge
  const dx = pb[0] - pa[0], dy = pb[1] - pa[1], length = dx * dx + dy * dy
  if (!length) return
  const t = Math.max(0, Math.min(1, ((p[0] - pa[0]) * dx + (p[1] - pa[1]) * dy) / length))
  const candidate = [start[0] + t * (end[0] - start[0]), start[1] + t * (end[1] - start[1])]
  const point = onSegment(candidate, a, b) && !equal(candidate, a) && !equal(candidate, b) ? candidate : null
  if (point) emit('operation', { type: 'insert', edge: [a.slice(0, 2), b.slice(0, 2)], point })
}
function doubleClick(event) {
  event.preventDefault()
  if (props.mode === 'insert') {
    if (pendingInsert && event.target?.getAttribute('data-testid') === 'topology-edge') {
      const p = screenPoint(event)
      if (Math.hypot(p[0] - pendingInsert.screen[0], p[1] - pendingInsert.screen[1]) <= 8) {
        const { edge, point } = pendingInsert; cancelInsert(); insertAt(edge, point)
      }
    }
  } else if (props.mode === 'select') zoomAt(event.shiftKey ? 0.5 : 2, screenPoint(event))
}
function start(event, kind = 'background', data = null) {
  if (event.button !== undefined && event.button !== 0) return
  event.preventDefault()
  svg.value.setPointerCapture(event.pointerId)
  pointers.set(event.pointerId, screenPoint(event))
  if (pointers.size === 2) {
    cancelInsert()
    preview.value = null
    const [a, b] = [...pointers.values()]
    gesture = { kind: 'pinch', distance: Math.hypot(a[0] - b[0], a[1] - b[1]), center: [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2] }
    return
  }
  if (pointers.size > 2) return
  const p = screenPoint(event)
  gesture = { kind, data, start: p, last: p, moved: false, pointerId: event.pointerId }
  if (kind === 'vertex' && props.mode === 'move') preview.value = { from: data.slice(0, 2), to: data.slice(0, 2) }
}
function move(event) {
  if (props.mode === 'split' && !pointers.size) splitCursor.value = unproject(localPoint(event))
  if (!pointers.has(event.pointerId)) return
  const p = screenPoint(event)
  pointers.set(event.pointerId, p)
  if (gesture?.kind === 'pinch' && pointers.size >= 2) {
    const [a, b] = [...pointers.values()]
    const center = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2]
    const distance = Math.hypot(a[0] - b[0], a[1] - b[1])
    pan.value = { x: pan.value.x + center[0] - gesture.center[0], y: pan.value.y + center[1] - gesture.center[1] }
    if (gesture.distance > 0) zoomAt(distance / gesture.distance, center)
    gesture.center = center; gesture.distance = distance
    return
  }
  if (!gesture || gesture.pointerId !== event.pointerId) return
  if (Math.hypot(p[0] - gesture.start[0], p[1] - gesture.start[1]) > 3) gesture.moved = true
  if (gesture.kind === 'vertex' && props.mode === 'move' && preview.value) {
    const scale = base.value.scale * zoom.value
    preview.value = { ...preview.value, to: [preview.value.from[0] + (p[0] - gesture.start[0]) / scale, preview.value.from[1] - (p[1] - gesture.start[1]) / scale] }
  } else if (gesture.moved) {
    pan.value = { x: pan.value.x + p[0] - gesture.last[0], y: pan.value.y + p[1] - gesture.last[1] }
  }
  gesture.last = p
}
function finish(event, cancelled = false) {
  if (!pointers.has(event.pointerId)) return
  pointers.delete(event.pointerId)
  if (gesture?.kind === 'pinch') { if (!pointers.size) gesture = null; return }
  if (!gesture || gesture.pointerId !== event.pointerId) return
  if (!cancelled) {
    if (gesture.kind === 'vertex' && props.mode === 'move' && gesture.moved && preview.value && !equal(preview.value.from, preview.value.to)) emit('operation', { type: 'move', from: preview.value.from, to: preview.value.to })
    else if (!gesture.moved) {
      if (props.mode === 'split') {
        const now = Date.now(), p = screenPoint(event)
        if (!lastTap || now - lastTap.time > 400 || Math.hypot(p[0] - lastTap.point[0], p[1] - lastTap.point[1]) > 8) emit('line', [...props.line, unproject(localPoint(event))])
        lastTap = { time: now, point: p }
      } else if (gesture.kind === 'vertex' && props.mode === 'delete') {
        const now = Date.now(), p = screenPoint(event)
        if (!lastTap || now - lastTap.time > 400 || Math.hypot(p[0] - lastTap.point[0], p[1] - lastTap.point[1]) > 8) emit('operation', { type: 'delete', from: gesture.data.slice(0, 2) })
        lastTap = { time: now, point: p }
      }
      else if (gesture.kind === 'edge' && props.mode === 'insert') {
        const p = screenPoint(event)
        if (!pendingInsert || Math.hypot(p[0] - pendingInsert.screen[0], p[1] - pendingInsert.screen[1]) > 8) {
          if (pendingInsert) { const previous = pendingInsert; cancelInsert(); insertAt(previous.edge, previous.point) }
          pendingInsert = { edge: gesture.data, point: localPoint(event), screen: p }
          insertTimer = setTimeout(() => { const pending = pendingInsert; cancelInsert(); if (pending) insertAt(pending.edge, pending.point) }, 400)
        }
      } else if (gesture.kind === 'feature') emit('select', gesture.data)
    }
  }
  preview.value = null; gesture = null
}
watch([() => props.mode, () => props.selectedId], () => {
  cancelInsert(); preview.value = null; splitCursor.value = null; hoverVertex.value = ''; lastTap = null; gesture = null; pointers.clear()
})
watch(() => props.features, cancelInsert)
onBeforeUnmount(cancelInsert)
</script>

<template>
  <svg ref="svg" class="topology-canvas" :class="{ 'has-satellite': satelliteEnabled && satelliteSource && SatelliteTiles }" viewBox="0 0 1000 600" role="application" aria-label="地图拓扑编辑画布" data-testid="topology-canvas" @wheel.prevent="wheel" @dblclick="doubleClick" @pointerdown="start($event)" @pointermove="move" @pointerup="finish($event)" @pointercancel="finish($event, true)" @lostpointercapture="finish($event, true)" @pointerleave="splitCursor = null; hoverFeature = ''; hoverVertex = ''">
    <g :transform="`translate(${pan.x} ${pan.y}) scale(${zoom})`">
      <component :is="SatelliteTiles" v-if="satelliteEnabled && satelliteSource && SatelliteTiles" :source="satelliteSource" :base="base" :zoom="zoom" :pan="pan" :opacity="satelliteOpacity" :viewport-width="W" :viewport-height="H" :screen-scale="1 / controlScale" style="pointer-events: none" @tile-error="onSatelliteError" />
      <path v-for="item in rendered" :key="item.key" :d="item.d" fill-rule="evenodd" class="topology-canvas__feature" :class="{ 'is-selected': item.id === selectedId, 'is-hovered': item.id === hoverFeature }" :data-feature-id="item.id" @pointerenter="hoverFeature = item.id" @pointerleave="hoverFeature = ''" @pointerdown.stop="start($event, 'feature', item.id)" />
      <text v-for="item in rendered.filter(f => f.label && f.name)" :key="`label-${item.key}`" :x="item.label[0]" :y="item.label[1]" :font-size="14 / zoom" class="topology-canvas__label">{{ item.name }}</text>
      <template v-if="mode === 'insert'">
        <g v-for="(edge, i) in segments" :key="`edge-${i}`">
          <line :x1="edge.pa[0]" :y1="edge.pa[1]" :x2="edge.pb[0]" :y2="edge.pb[1]" :stroke-width="4 / zoom" class="topology-canvas__shared" />
          <line :x1="edge.pa[0]" :y1="edge.pa[1]" :x2="edge.pb[0]" :y2="edge.pb[1]" :stroke-width="18 / zoom" class="topology-canvas__edge" data-testid="topology-edge" @pointerdown.stop="start($event, 'edge', edge)" />
        </g>
      </template>
      <template v-if="mode === 'move' || mode === 'delete'">
        <g v-for="vertex in vertices" :key="vertex.key">
          <circle :cx="vertex.xy[0]" :cy="vertex.xy[1]" :r="vertex.radius" :stroke-width="Math.min(2 / zoom, vertex.radius / 2)" class="topology-canvas__vertex" :class="{ 'is-hovered': hoverVertex === vertex.key }" />
          <circle :cx="vertex.xy[0]" :cy="vertex.xy[1]" :r="vertex.hitRadius" class="topology-canvas__vertex-hit" data-testid="topology-vertex" @pointerenter="hoverVertex = vertex.key" @pointerleave="hoverVertex = ''" @pointerdown.stop="start($event, 'vertex', vertex.point)" />
        </g>
      </template>
      <polyline v-if="linePoints" :points="linePoints" :stroke-width="3 / zoom" class="topology-canvas__split" />
      <line v-if="mode === 'split' && line.length && valid(line[line.length - 1]) && splitCursor" :x1="project(line[line.length - 1])[0]" :y1="project(line[line.length - 1])[1]" :x2="project(splitCursor)[0]" :y2="project(splitCursor)[1]" :stroke-width="2 / zoom" class="topology-canvas__split topology-canvas__split-preview" />
      <circle v-for="(point, i) in line.filter(valid)" :key="`line-${i}`" :cx="project(point)[0]" :cy="project(point)[1]" :r="4 / zoom" class="topology-canvas__split-point" />
    </g>
    <foreignObject x="0" y="0" width="240" height="300" :transform="`translate(${1000 - 248 * controlScale} ${108 * controlScale}) scale(${controlScale})`" @pointerdown.stop @pointermove.stop @pointerup.stop @pointercancel.stop @dblclick.stop @wheel.stop>
      <div xmlns="http://www.w3.org/1999/xhtml" class="topology-canvas__satellite-controls" role="group" aria-label="卫星影像">
        <label><input v-model="satelliteEnabled" type="checkbox" :disabled="!satelliteSources.length || !SatelliteTiles" /> 卫星影像</label>
        <template v-if="satelliteEnabled">
          <label>图源
            <select v-model="satelliteSourceId" aria-label="卫星图源">
              <option v-for="source in satelliteSources" :key="source.id" :value="source.id">{{ source.label }}</option>
            </select>
          </label>
          <label>不透明度 {{ Math.round(satelliteOpacity * 100) }}%
            <input v-model.number="satelliteOpacity" type="range" min="0" max="1" step="0.05" aria-label="卫星影像不透明度" />
          </label>
          <small v-if="satelliteSource?.attribution">{{ satelliteSource.attribution }}</small>
          <small>现代影像不代表历史界线。</small>
          <small v-if="satelliteError" role="status">{{ satelliteError }}</small>
        </template>
        <a :href="layerDownloadHref" target="_blank" rel="noopener noreferrer">在图层下载查看当前范围 ↗</a>
      </div>
    </foreignObject>
    <foreignObject x="0" y="0" width="156" height="92" :transform="`translate(${1000 - 164 * controlScale} ${8 * controlScale}) scale(${controlScale})`" @pointerdown.stop @pointerup.stop @dblclick.stop @wheel.stop>
      <div xmlns="http://www.w3.org/1999/xhtml" class="topology-canvas__controls" role="group" aria-label="画布导航">
        <button type="button" aria-label="画布放大" title="放大" @click="zoomIn">＋</button>
        <button type="button" aria-label="画布缩小" title="缩小" @click="zoomOut">－</button>
        <button type="button" :disabled="!selected" @click="fitSelection">回到选区</button>
        <button type="button" :disabled="!features.length" @click="fitAll">显示全图</button>
      </div>
    </foreignObject>
  </svg>
</template>

<style scoped>
.topology-canvas { display: block; width: 100%; height: 100%; min-height: 300px; background: #eef4f7; touch-action: none; user-select: none; cursor: grab; }
.topology-canvas:active { cursor: grabbing; }
.topology-canvas__feature { fill: #dce8dc; stroke: #789289; stroke-width: 1.2; vector-effect: non-scaling-stroke; cursor: pointer; }
.topology-canvas__feature.is-hovered { fill: #c6ded0; stroke: #326c61; stroke-width: 2; }
.topology-canvas__feature.is-selected { fill: #b6d6ed; stroke: #1769aa; stroke-width: 2.5; }
.topology-canvas__feature.is-selected.is-hovered { fill: #a7cde8; }
.topology-canvas.has-satellite .topology-canvas__feature { fill-opacity: .24; }
.topology-canvas.has-satellite .topology-canvas__feature.is-selected { fill-opacity: .35; }
.topology-canvas__label { fill: #364b46; text-anchor: middle; dominant-baseline: middle; pointer-events: none; paint-order: stroke; stroke: #fff; stroke-width: 3px; stroke-linejoin: round; }
.topology-canvas__shared { stroke: #e77716; pointer-events: none; }
.topology-canvas__edge { stroke: transparent; cursor: crosshair; }
.topology-canvas__vertex { fill: #ffb340; stroke: #8a3a00; pointer-events: none; }
.topology-canvas__vertex.is-hovered { fill: #fff1b5; stroke: #c44700; }
.topology-canvas__vertex-hit { fill: transparent; cursor: pointer; pointer-events: all; }
.topology-canvas__edge:hover { stroke: #e7771655; }
.topology-canvas__split { fill: none; stroke: #df572d; stroke-dasharray: 8 5; pointer-events: none; }
.topology-canvas__split-point { fill: #df572d; pointer-events: none; }
.topology-canvas__split-preview { opacity: .6; }
.topology-canvas__satellite-controls { box-sizing: border-box; width: 232px; display: flex; flex-direction: column; gap: 6px; padding: 8px; border: 1px solid #a9bcb7; border-radius: var(--radius-card); background: rgba(255, 255, 255, .96); color: #173b40; font: 13px var(--font-sans); cursor: default; }
.topology-canvas__satellite-controls label { display: flex; align-items: center; gap: 6px; }
.topology-canvas__satellite-controls select, .topology-canvas__satellite-controls input[type="range"] { min-width: 0; flex: 1; }
.topology-canvas__satellite-controls small { overflow-wrap: anywhere; line-height: 1.3; }
.topology-canvas__satellite-controls a { color: #1769aa; }
.topology-canvas__controls { display: grid; grid-template-columns: repeat(2, 76px); grid-template-rows: repeat(2, 44px); gap: 4px; font: 14px var(--font-sans); }
.topology-canvas__controls button { box-sizing: border-box; width: 76px; height: 44px; min-width: 0; min-height: 0; border: 1px solid #a9bcb7; border-radius: var(--radius-control); background: white; color: #173b40; padding: 0; font: inherit; cursor: pointer; touch-action: manipulation; }
.topology-canvas__controls button:disabled { opacity: .5; cursor: default; }
</style>
