<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import { project } from './geo.js'
import { maritimeSegments, maritimePaths } from './maritime.js'
import { createLabelRecordCache, createUnitMetaCache, DEFAULT_FILLS, layoutLabels, partitionMapItems, unitFillFor } from './mapRender.js'

/* PURE_FIT_START */
const FIT_PADDING = 1.12
// 全国适配时扣除顶部年份卡/工具栏以及底部时间轴等覆盖控件占用的安全边距（像素）。
const FIT_SAFE_TOP_PX = 100
const FIT_SAFE_BOTTOM_PX = 88
const FIT_SAFE_SIDE_PX = 18

function unionBounds(a, b) {
  if (!a) return b || null
  if (!b) return a
  const minX = Math.min(a.minX, b.minX)
  const minY = Math.min(a.minY, b.minY)
  const maxX = Math.max(a.maxX, b.maxX)
  const maxY = Math.max(a.maxY, b.maxY)
  return { minX, minY, maxX, maxY, w: maxX - minX, h: maxY - minY }
}

function nationalFitInsets(sizeW, sizeH) {
  const top = Math.min(FIT_SAFE_TOP_PX, sizeH * 0.28)
  const bottom = Math.min(FIT_SAFE_BOTTOM_PX, sizeH * 0.24)
  const side = Math.min(FIT_SAFE_SIDE_PX, sizeW * 0.06)
  return { top, right: side, bottom, left: side }
}

// 目标投影包围盒完整落入安全矩形并居中；返回 view 宽/中心（地图坐标）。
function fitBoundsIntoSafeRect(target, sizeW, sizeH, insets) {
  if (!target || !Number.isFinite(sizeW) || !Number.isFinite(sizeH) || sizeW <= 0 || sizeH <= 0) return null
  const safeW = Math.max(1, sizeW - insets.left - insets.right)
  const safeH = Math.max(1, sizeH - insets.top - insets.bottom)
  if (!(target.w > 0) || !(target.h > 0)) return null
  const scale = Math.min(safeW / target.w, safeH / target.h)
  if (!Number.isFinite(scale) || scale <= 0) return null
  const width = sizeW / scale
  const targetCx = (target.minX + target.maxX) / 2
  const targetCy = (target.minY + target.maxY) / 2
  const safeCx = insets.left + safeW / 2
  const safeCy = insets.top + safeH / 2
  return {
    width,
    cx: targetCx + (sizeW / 2 - safeCx) / scale,
    cy: targetCy + (sizeH / 2 - safeCy) / scale,
    scale
  }
}

function isNationalItemList(list) {
  if (!Array.isArray(list) || !list.length) return false
  if (list.some((item) => item && item.level === 'province')) return list.length > 1
  const prefixes = new Set()
  for (const item of list) {
    const code = String(item?.code || '')
    if (code.length >= 6) prefixes.add(code.slice(0, 2))
    if (prefixes.size >= 8) return true
  }
  return false
}
/* PURE_FIT_END */

const props = defineProps({
  items: { type: Array, default: () => [] },
  referenceParents: { type: Array, default: () => [] },
  clipParents: { type: Array, default: () => [] },
  referencePrefectures: { type: Array, default: () => [] },
  researchItems: { type: Array, default: () => [] },
  bbox: { type: Array, default: null },
  fitKey: { type: String, default: '' },
  // 可选显式全国标记（Atlas 传入）；缺省时按 items 是否覆盖多省自动推断。
  national: { type: Boolean, default: null },
  selectedId: { type: String, default: '' },
  hoverId: { type: String, default: '' },
  showRevisions: { type: Boolean, default: false },
  revisionItems: { type: Array, default: () => [] },
  revisedIds: { type: Object, default: null },
  nameOverrides: { type: Object, default: null }
})

const emit = defineEmits(['select', 'drill', 'hover', 'viewport-change', 'reference-select'])

const FILLS = DEFAULT_FILLS
const LEVEL_ARIA = { province: '省级', prefecture: '地级', county: '县级' }

// 仅为填色的地级辅助载体：保留原色与填图能力，稳定排到正常面之前（SVG 先绘于下层），
// 不参与鼠标/键盘/双击/悬停/标签/普通区划 ARIA 与焦点命中；正常面的交互、几何、顺序不变。
// 识别走 mapRender.partitionMapItems（内部调共享 displayCarriers.isDisplayOnlyPrefecture）。
const renderSplit = computed(() => partitionMapItems(props.items))
const carrierItems = computed(() => renderSplit.value.carriers)
const interactiveItems = computed(() => renderSplit.value.interactive)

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

// 标签记录缓存：键为视野快照，值为“不含选中/悬停”的要素记录（投影/文本/小面判定只算一次）。
// 同一视野内悬停或选中变化只重跑轻量判定与碰撞消解，不重复投影、取名与重建记录。
const labelCache = createLabelRecordCache({ maxEntries: 8 })
// 标签布局按帧合并：拖动/滚轮连续改变视野时，每帧最多重算一次，避免逐事件同步全量布局。
const labelState = shallowRef({ labels: [] })
let labelFrame = null
let labelDirty = false

function computeLabels() {
  if (!bounds.value) {
    labelState.value = { labels: [] }
    return
  }
  const state = layoutLabels({
    items: interactiveItems.value,
    width: size.w,
    height: size.h,
    viewMinX: viewMinX.value,
    viewMinY: viewMinY.value,
    viewW: view.w,
    viewH: viewH.value,
    baseFitW: baseFitW.value,
    selectedId: props.selectedId,
    hoverId: props.hoverId,
    nameOverrides: props.nameOverrides,
    cache: labelCache
  })
  labelState.value = { labels: state.labels }
}

function flushLabels() {
  labelFrame = null
  if (!labelDirty) return
  labelDirty = false
  computeLabels()
}

function scheduleLabels() {
  labelDirty = true
  if (labelFrame !== null) return
  if (typeof requestAnimationFrame === 'function') {
    labelFrame = requestAnimationFrame(flushLabels)
  } else {
    labelFrame = setTimeout(flushLabels, 16)
  }
}

function cancelLabels() {
  if (labelFrame !== null) {
    if (typeof cancelAnimationFrame === 'function') cancelAnimationFrame(labelFrame)
    else clearTimeout(labelFrame)
    labelFrame = null
  }
  labelDirty = false
}

// 十段线投影包围盒（用于全国初始适配纳入完整范围）。
const maritimeBounds = computed(() => {
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity
  for (const segment of maritimeSegments) {
    for (const point of segment) {
      const [lon, lat] = point
      const [x, y] = project(lon, lat)
      if (!Number.isFinite(x) || !Number.isFinite(y)) continue
      if (x < minX) minX = x
      if (x > maxX) maxX = x
      if (y < minY) minY = y
      if (y > maxY) maxY = y
    }
  }
  if (![minX, minY, maxX, maxY].every(Number.isFinite) || maxX <= minX || maxY <= minY) return null
  return { minX, minY, maxX, maxY, w: maxX - minX, h: maxY - minY }
})

// 全国视图判定：优先采用显式 national prop，否则按真实可交互要素是否覆盖多省推断。
const isNationalView = computed(() => {
  if (typeof props.national === 'boolean') return props.national
  return isNationalItemList(interactiveItems.value)
})

// 适配用包围盒：全国视图并入十段线投影范围；省/单区视图保持场景包围盒不变。
const fitBounds = computed(() => {
  const base = bounds.value
  if (!base) return null
  return isNationalView.value ? unionBounds(base, maritimeBounds.value) : base
})

// 数值反算当前地图投影（与 geo.js 的 project 保持一致），用于底图对齐与视野地理范围。
function unproject(x, y) {
  let lon = 105 + x / 95
  let lat = Math.max(-89, Math.min(89, 35 - y / 111))
  const h = 1e-3
  for (let i = 0; i < 8; i++) {
    const p = project(lon, lat)
    const pLon = project(lon + h, lat)
    const pLat = project(lon, lat + h)
    const ex = x - p[0]
    const ey = y - p[1]
    if (!Number.isFinite(ex) || !Number.isFinite(ey)) return [NaN, NaN]
    if (Math.hypot(ex, ey) < 1e-6) break
    const a = (pLon[0] - p[0]) / h
    const b = (pLat[0] - p[0]) / h
    const c = (pLon[1] - p[1]) / h
    const d = (pLat[1] - p[1]) / h
    const det = a * d - b * c
    if (!Number.isFinite(det) || Math.abs(det) < 1e-9) return [NaN, NaN]
    lon += (d * ex - b * ey) / det
    lat = Math.max(-89, Math.min(89, lat + (-c * ex + a * ey) / det))
    if (!Number.isFinite(lon) || !Number.isFinite(lat)) return [NaN, NaN]
  }
  return [lon, lat]
}

const VIEWPORT_EMIT_INTERVAL = 150
let viewportTimer = null
let lastViewportEmitAt = 0

function viewportPayload() {
  if (!bounds.value || !hasFit.value || !size.w || !size.h || !Number.isFinite(baseFitW.value) || baseFitW.value <= 0) return null
  let west = Infinity
  let south = Infinity
  let east = -Infinity
  let north = -Infinity
  const steps = 4
  for (let j = 0; j <= steps; j++) {
    for (let i = 0; i <= steps; i++) {
      const x = viewMinX.value + view.w * (i / steps)
      const y = viewMinY.value + viewH.value * (j / steps)
      const [lon, lat] = unproject(x, y)
      if (!Number.isFinite(lon) || !Number.isFinite(lat)) continue
      if (lon < west) west = lon
      if (lon > east) east = lon
      if (lat < south) south = lat
      if (lat > north) north = lat
    }
  }
  if (![west, south, east, north].every(Number.isFinite)) return null
  return {
    bbox: [
      Math.max(-180, Math.min(180, west)),
      Math.max(-90, Math.min(90, south)),
      Math.max(-180, Math.min(180, east)),
      Math.max(-90, Math.min(90, north))
    ],
    zoom: baseFitW.value / view.w
  }
}

function emitViewportNow() {
  const payload = viewportPayload()
  if (!payload) return
  lastViewportEmitAt = Date.now()
  emit('viewport-change', payload)
}

function scheduleViewportEmit() {
  if (viewportTimer) return
  const wait = Math.max(0, VIEWPORT_EMIT_INTERVAL - (Date.now() - lastViewportEmitAt))
  if (wait === 0) {
    emitViewportNow()
    return
  }
  viewportTimer = setTimeout(() => {
    viewportTimer = null
    emitViewportNow()
  }, wait)
}

const selectedItem = computed(() => interactiveItems.value.find((item) => item.id === props.selectedId) || null)
const hoveredItem = computed(() => {
  if (!props.hoverId || props.hoverId === props.selectedId) return null
  return interactiveItems.value.find((item) => item.id === props.hoverId) || null
})

const BASEMAP_ERROR_DISCONNECTED = '网络已断开，底图暂不可用；区划仍可正常查看。'
const BASEMAP_ERROR_TIMEOUT = '底图加载超时，请检查网络或切换图源；区划仍可正常查看。'
const BASEMAP_ERROR_FAILED = '底图瓦片加载失败，请检查网络或切换图源；区划仍可正常查看。'

const basemapOpen = ref(false)
const basemapEnabled = ref(false)
const basemapSourceId = ref('')
const basemapOpacity = ref(0.75)
const basemapError = ref('')
// 底图组件与图源列表只在用户勾选“启用底图”时加载，避免 Atlas 首屏下发卫星底图代码。
const basemapSources = ref([])
const basemapComponent = shallowRef(null)
const basemapLoading = ref(false)
const basemapLoadError = ref('')
let basemapModulesPromise = null
const basemapSource = computed(() => {
  const sources = basemapSources.value
  return sources.find((source) => source.id === basemapSourceId.value) || sources[0] || null
})
const basemapActive = computed(() =>
  basemapEnabled.value && Boolean(basemapSource.value) && Boolean(basemapComponent.value)
)

function loadBasemapModules() {
  if (basemapModulesPromise) return basemapModulesPromise
  basemapLoading.value = true
  basemapLoadError.value = ''
  basemapModulesPromise = Promise.all([
    import('./AtlasBasemap.vue'),
    import('../editor/satelliteSources.js')
  ]).then(([componentModule, sourcesModule]) => {
    const sources = Array.isArray(sourcesModule.atlasSatelliteSources) ? sourcesModule.atlasSatelliteSources : []
    basemapComponent.value = componentModule.default || null
    basemapSources.value = sources
    if (!basemapSourceId.value && sources.length) basemapSourceId.value = sources[0].id
    basemapLoading.value = false
    return true
  }).catch(() => {
    basemapModulesPromise = null
    basemapComponent.value = null
    basemapSources.value = []
    basemapLoading.value = false
    basemapLoadError.value = '底图模块加载失败，请稍后重试；区划仍可正常查看。'
    basemapEnabled.value = false
    return false
  })
  return basemapModulesPromise
}

function isOffline() {
  return typeof navigator !== 'undefined' && navigator.onLine === false
}

watch([basemapSourceId, basemapEnabled], () => {
  basemapError.value = ''
})
watch(basemapEnabled, (enabled) => {
  if (enabled) loadBasemapModules()
})

function onBasemapError(error) {
  if (error?.sourceId && error.sourceId !== basemapSource.value?.id) return
  if (error?.reason === 'offline' || isOffline()) basemapError.value = BASEMAP_ERROR_DISCONNECTED
  else if (error?.reason === 'timeout') basemapError.value = BASEMAP_ERROR_TIMEOUT
  else basemapError.value = BASEMAP_ERROR_FAILED
}

function onWindowOffline() {
  if (basemapActive.value) basemapError.value = BASEMAP_ERROR_DISCONNECTED
}

function onWindowOnline() {
  if (basemapActive.value) basemapError.value = ''
}

function fillFor(item) {
  return unitMetaOf(item).fill
}

// 单元呈现缓存：填充色、ARIA 文案与 style 对象按 items 引用缓存，
// 悬停/选中切换时不再逐要素重复散列、取色与拼接（渲染输出与原来完全一致）。
const unitMeta = createUnitMetaCache()

function describeUnit(item) {
  const name = String(item?.name || item?.label || '').trim()
  const code = String(item?.code || '').trim()
  const levelName = LEVEL_ARIA[item?.level] || ''
  const aria = [name, levelName, code ? `代码 ${code}` : ''].filter(Boolean).join('，')
  const fill = unitFillFor(item, FILLS)
  return { fill, aria, style: { '--unit-fill': fill } }
}

function unitMetaOf(item) {
  const meta = unitMeta.get(props.items, describeUnit)
  return meta.get(item) || describeUnit(item)
}

function unitStyle(item) {
  return unitMetaOf(item).style
}

function unitAriaLabel(item) {
  return unitMetaOf(item).aria
}

function fit() {
  const b = bounds.value
  if (!b || !size.w || !size.h) return
  flushPendingDrag()
  const target = fitBounds.value || b
  let nextW = NaN
  let nextCx = NaN
  let nextCy = NaN
  if (isNationalView.value) {
    // 全国视图：把十段线完整投影范围与时间轴/控件安全边距一并计入适配，
    // 使全段（含最南端）落在可见安全区且不被时间轴遮挡。
    const fitted = fitBoundsIntoSafeRect(target, size.w, size.h, nationalFitInsets(size.w, size.h))
    if (fitted) {
      nextW = fitted.width
      nextCx = fitted.cx
      nextCy = fitted.cy
    }
  }
  if (!Number.isFinite(nextW) || nextW <= 0) {
    // 省域/单区沿用原对称 FIT_PADDING 余量，不因十段线或安全边距被拉远。
    nextW = Math.max(b.w, b.h * aspect.value) * FIT_PADDING
    nextCx = (b.minX + b.maxX) / 2
    nextCy = (b.minY + b.maxY) / 2
  }
  if (!Number.isFinite(nextW) || nextW <= 0) return
  baseFitW.value = nextW
  view.w = nextW
  view.cx = nextCx
  view.cy = nextCy
  hasFit.value = true
  isFitted = true
}

function clampView() {
  const b = fitBounds.value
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
  flushPendingDrag()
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
  const item = interactiveItems.value.find((entry) => entry.id === id)
  const b = bounds.value
  if (!item || !b || !size.w || !size.h) return
  flushPendingDrag()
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
  flushPendingDrag()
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
  if (pointers.size >= 2) return
  const el = rootEl.value
  if (!el) return
  clearPendingClick()
  flushPendingDrag()
  pointers.set(event.pointerId, { x: event.clientX, y: event.clientY })
  addWindowListeners()
  if (pointers.size === 1) {
    dragStart = { x: event.clientX, y: event.clientY, cx: view.cx, cy: view.cy }
    lastDragClient = null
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
  lastDragClient = { x: event.clientX, y: event.clientY }

  if (gesture && gesture.type === 'pinch' && pointers.size >= 2) {
    dragDirty = true
    scheduleDragFrame()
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
      dragDirty = true
      scheduleDragFrame()
    }
  }
}

// 拖动/捏合视图更新按帧合并：同一帧内多次 pointermove 只应用最后一次状态，
// 计算式与逐事件版本逐字一致（均从 dragStart/gesture 绝对值求出），最终视图不变。
let dragFrame = null
let dragDirty = false
let lastDragClient = null

function scheduleDragFrame() {
  if (dragFrame !== null) return
  if (typeof requestAnimationFrame === 'function') dragFrame = requestAnimationFrame(applyDragFrame)
  else dragFrame = setTimeout(applyDragFrame, 16)
}

function cancelDragFrame() {
  if (dragFrame === null) return
  if (typeof cancelAnimationFrame === 'function') cancelAnimationFrame(dragFrame)
  else clearTimeout(dragFrame)
  dragFrame = null
}

function applyDragFrame() {
  dragFrame = null
  if (!dragDirty) return
  dragDirty = false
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
  if (gesture && gesture.type === 'pan' && dragStart && size.w > 0 && size.h > 0 && moved && lastDragClient) {
    const dx = lastDragClient.x - dragStart.x
    const dy = lastDragClient.y - dragStart.y
    view.cx = dragStart.cx - dx * (view.w / size.w)
    view.cy = dragStart.cy - dy * (viewH.value / size.h)
    isFitted = false
    clampView()
  }
}

function flushPendingDrag() {
  if (!dragDirty) return
  cancelDragFrame()
  applyDragFrame()
}

function onPointerUp(event) {
  if (!pointers.has(event.pointerId)) return
  flushPendingDrag()
  pointers.delete(event.pointerId)
  if (pointers.size === 0) {
    gesture = null
    dragStart = null
    lastDragClient = null
    dragging.value = false
    removeWindowListeners()
  } else if (pointers.size === 1) {
    const [only] = [...pointers.values()]
    dragStart = { x: only.x, y: only.y, cx: view.cx, cy: view.cy }
    lastDragClient = null
    gesture = { type: 'pan' }
  }
}

function onPointerLeave() {
  if (pointers.size === 0 && props.hoverId) emit('hover', '')
}

// 单击与双击区分：单击延后极短窗口确认不是双击；双击取消待选并发出下钻事件，
// 路径自身阻止默认事件，避免地图双击放大与单击选择冲突；空白处仍由根节点双击放大。
const CLICK_CONFIRM_MS = 240
let clickTimer = null
let pendingSelectId = ''

function clearPendingClick() {
  if (clickTimer) {
    clearTimeout(clickTimer)
    clickTimer = null
  }
  pendingSelectId = ''
}

function onPathClick(id, event) {
  if (moved) return
  const detail = Number(event?.detail || 1)
  if (detail > 1) {
    clearPendingClick()
    return
  }
  clearPendingClick()
  pendingSelectId = id
  clickTimer = setTimeout(() => {
    clickTimer = null
    const pending = pendingSelectId
    pendingSelectId = ''
    if (pending) emit('select', pending)
  }, CLICK_CONFIRM_MS)
}

function onPathDblClick(id, event) {
  if (moved) return
  if (event && typeof event.preventDefault === 'function') event.preventDefault()
  clearPendingClick()
  emit('drill', id)
}

function onBackgroundClick() {
  if (moved) return
  clearPendingClick()
  emit('select', '')
}

function onReferenceClick(kind, id, event) {
  if (moved) return
  const detail = Number(event?.detail || 1)
  clearPendingClick()
  if (detail > 1) return
  emit('reference-select', kind, id)
}

function onReferenceKeydown(event, kind, id) {
  if (event.defaultPrevented) return
  if (event.key === 'Enter' || event.key === ' ' || event.key === 'Spacebar') {
    event.preventDefault()
    event.stopPropagation()
    clearPendingClick()
    emit('reference-select', kind, id)
    return
  }
  if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    clearPendingClick()
    emit('select', '')
    emit('hover', '')
  }
}

function onUnitFocus(id) {
  if (!dragging.value) emit('hover', id)
}

function onUnitKeydown(event, item) {
  if (event.defaultPrevented) return
  if (event.key === 'Enter' || event.key === ' ' || event.key === 'Spacebar') {
    event.preventDefault()
    event.stopPropagation()
    clearPendingClick()
    emit('select', item.id)
    return
  }
  if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    clearPendingClick()
    emit('select', '')
    emit('hover', '')
    return
  }
  const navKeys = ['ArrowRight', 'ArrowDown', 'ArrowLeft', 'ArrowUp', 'Home', 'End']
  if (!navKeys.includes(event.key)) return
  // 键盘移动只在真实可交互区划间循环，跳过仅填色辅助载体。
  const units = [...(rootEl.value?.querySelectorAll('.map__units .unit:not(.unit--display-only)') || [])]
  if (!units.length) return
  const current = units.indexOf(event.currentTarget)
  const base = current < 0 ? 0 : current
  let next = base
  if (event.key === 'ArrowRight' || event.key === 'ArrowDown') next = (base + 1) % units.length
  else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') next = (base - 1 + units.length) % units.length
  else if (event.key === 'Home') next = 0
  else if (event.key === 'End') next = units.length - 1
  event.preventDefault()
  event.stopPropagation()
  units[next]?.focus()
}

function onDblClick(event) {
  if (!bounds.value) return
  flushPendingDrag()
  const point = svgPointFromClient(event.clientX, event.clientY)
  if (!point) return
  zoomAt(point[0], point[1], 1 / 1.8)
}

function onKeydown(event) {
  if (!bounds.value) return
  // 仅地图画布自身获得焦点时处理快捷键，避免干扰底图控件/输入框键盘操作。
  if (event.target && event.target !== rootEl.value) return
  flushPendingDrag()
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
    clearPendingClick()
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

// 十段线共享参考层：直接使用 geo.project 投影为 10 条独立 SVG path（不参与行政区拓扑/导出）。
const maritimePathList = computed(() => maritimePaths(project))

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

const labels = computed(() => labelState.value.labels)

const revisionMarkers = computed(() => {
  if (!props.showRevisions || !props.revisedIds || typeof props.revisedIds.has !== 'function') return []
  const ids = props.revisedIds
  const out = []
  for (const item of interactiveItems.value) {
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

watch(fitBounds, (value) => {
  if (!value) {
    hasFit.value = false
    return
  }
  if (!hasFit.value && size.w && size.h) {
    nextTick(() => fit())
  }
})

watch(
  [() => view.cx, () => view.cy, () => view.w, aspect, hasFit],
  () => scheduleViewportEmit()
)

// 标签只在“视野/尺寸/要素集合/选中/悬停/改名”变化时重算，并按帧合并。
watch(
  [
    () => size.w,
    () => size.h,
    () => view.cx,
    () => view.cy,
    () => view.w,
    baseFitW,
    () => bounds.value,
    () => props.items,
    () => props.selectedId,
    () => props.hoverId,
    () => props.nameOverrides
  ],
  () => scheduleLabels()
)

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
  computeLabels()
  if (typeof ResizeObserver !== 'undefined') {
    resizeObserver = new ResizeObserver(() => applySize())
    resizeObserver.observe(el)
  }
  window.addEventListener('resize', applySize)
  window.addEventListener('offline', onWindowOffline)
  window.addEventListener('online', onWindowOnline)
})

onBeforeUnmount(() => {
  clearPendingClick()
  cancelLabels()
  cancelDragFrame()
  dragDirty = false
  labelCache.clear()
  unitMeta.clear()
  if (viewportTimer) {
    clearTimeout(viewportTimer)
    viewportTimer = null
  }
  resizeObserver?.disconnect()
  resizeObserver = null
  window.removeEventListener('resize', applySize)
  window.removeEventListener('offline', onWindowOffline)
  window.removeEventListener('online', onWindowOnline)
  removeWindowListeners()
  pointers = new Map()
  gesture = null
  dragStart = null
})

function focusCanvas() {
  rootEl.value?.focus?.()
}

defineExpose({ fit, zoomIn, zoomOut, focusOn, resetView: fit, focusCanvas })
</script>

<template>
  <div
    ref="rootEl"
    class="map"
    :class="{ 'is-dragging': dragging, 'is-empty': !bounds, 'has-basemap': basemapActive }"
    role="application"
    aria-label="行政区划地图，可拖拽平移、滚轮缩放、点击或按 Enter 选择区划"
    aria-describedby="map-canvas-instructions"
    tabindex="0"
    @wheel.prevent="onWheel"
    @pointerdown="onPointerDown"
    @pointerleave="onPointerLeave"
    @dblclick="onDblClick"
    @keydown="onKeydown"
  >
    <span class="map__sr" role="img" :aria-label="`行政区划地图图形，共 ${interactiveItems.length} 个可交互区划单元`"></span>
    <p id="map-canvas-instructions" class="map__sr">
      使用方向键平移地图，加号或减号缩放，0 或 Home 复位；按 Tab 聚焦区划，方向键切换区划，Enter 或空格选择区划，Escape 取消选择。
    </p>
    <svg class="map__svg" :viewBox="viewBox" preserveAspectRatio="xMidYMid meet" @click="onBackgroundClick">
      <g v-if="bounds" class="map__layer">
        <component
          :is="basemapComponent"
          v-if="basemapActive && basemapSource && basemapComponent"
          :source="basemapSource"
          :opacity="basemapOpacity"
          :cx="view.cx"
          :cy="view.cy"
          :width="view.w"
          :height="viewH"
          :viewport-width="size.w"
          :viewport-height="size.h"
          @tile-error="onBasemapError"
        />
        <path class="map__graticule" :d="graticulePath" vector-effect="non-scaling-stroke" aria-hidden="true" />
        <defs>
          <pattern id="coverage-parent-pattern" width="8" height="8" patternUnits="userSpaceOnUse"><rect width="8" height="8" fill="#e8e2d1"/><path d="M-2 2L2 -2M0 8L8 0M6 10L10 6" stroke="#c1b79d" stroke-width="0.7"/></pattern>
          <pattern id="coverage-prefecture-pattern" width="10" height="10" patternUnits="userSpaceOnUse"><rect width="10" height="10" fill="#e9e0ca"/><path d="M0 5H10" stroke="#c6b697" stroke-width="0.7"/></pattern>
          <pattern id="coverage-research-pattern" width="7" height="7" patternUnits="userSpaceOnUse"><rect width="7" height="7" fill="#efd5a9"/><path d="M0 0L7 7M-2 5L2 9M5 -2L9 2" stroke="#ae6f37" stroke-width="0.8"/></pattern>
          <clipPath v-for="parent in clipParents" :id="`coverage-clip-${parent.provinceCode}`" :key="parent.id" clipPathUnits="userSpaceOnUse"><path :d="parent.d" clip-rule="evenodd" /></clipPath>
        </defs>
        <g class="map__reference-parents">
          <path v-for="item in referenceParents" :key="item.id" :d="item.d" fill="url(#coverage-parent-pattern)" fill-rule="evenodd" stroke="#b5aa91" stroke-width="0.5" vector-effect="non-scaling-stroke" role="button" tabindex="0" :aria-label="`${item.name}，省级概览参考，县界待核`" @click.stop="onReferenceClick('province', item.id, $event)" @keydown="onReferenceKeydown($event, 'province', item.id)"><title>{{ item.name }}：省级概览参考，县界待核</title></path>
        </g>
        <g class="map__reference-prefectures">
          <path v-for="item in referencePrefectures" :key="item.id" :d="item.d" :clip-path="`url(#coverage-clip-${item.provinceCode})`" fill="url(#coverage-prefecture-pattern)" fill-rule="evenodd" stroke="#b5aa91" stroke-width="0.45" vector-effect="non-scaling-stroke" role="button" tabindex="0" :aria-label="`${item.name}，地级简化参考，县界待核`" @click.stop="onReferenceClick('prefecture', item.id, $event)" @keydown="onReferenceKeydown($event, 'prefecture', item.id)"><title>{{ item.name }}：地级简化参考，县界待核</title></path>
        </g>
        <g class="map__research-reference">
          <path v-for="item in researchItems" :key="item.id" :d="item.d" :clip-path="`url(#coverage-clip-${item.provinceCode})`" fill="url(#coverage-research-pattern)" fill-rule="evenodd" stroke="#ae6f37" stroke-width="0.6" vector-effect="non-scaling-stroke" role="button" tabindex="0" :aria-label="`${item.name}，受保护研究参考，边界待核`" @click.stop="onReferenceClick('research', item.id, $event)" @keydown="onReferenceKeydown($event, 'research', item.id)"><title>{{ item.name }}：研究参考，边界待核</title></path>
        </g>
        <g class="map__units">
          <path
            v-for="item in carrierItems"
            :key="item.id"
            v-memo="[item]"
            :d="item.d"
            class="unit unit--display-only"
            :style="unitStyle(item)"
            fill-rule="evenodd"
            vector-effect="non-scaling-stroke"
            aria-hidden="true"
            pointer-events="none"
          />
          <path
            v-for="item in interactiveItems"
            :key="item.id"
            v-memo="[item, item.id === selectedId, item.id === hoverId]"
            :d="item.d"
            class="unit"
            :class="{
              'is-selected': item.id === selectedId,
              'is-hover': item.id === hoverId && item.id !== selectedId
            }"
            :style="unitStyle(item)"
            :aria-label="unitAriaLabel(item)"
            :aria-pressed="item.id === selectedId ? 'true' : 'false'"
            role="button"
            tabindex="0"
            fill-rule="evenodd"
            vector-effect="non-scaling-stroke"
            @pointerenter="onEnter(item.id)"
            @pointerleave="onLeave(item.id)"
            @focus="onUnitFocus(item.id)"
            @blur="onLeave(item.id)"
            @keydown="onUnitKeydown($event, item)"
            @click.stop="onPathClick(item.id, $event)"
            @dblclick.stop.prevent="onPathDblClick(item.id, $event)"
          ><title>{{ unitAriaLabel(item) }}</title></path>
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

        <g v-if="maritimePathList.length" class="map__maritime" aria-hidden="true" pointer-events="none">
          <path
            v-for="(maritimePath, index) in maritimePathList"
            :key="`maritime-${index}`"
            :d="maritimePath"
            class="maritime-line"
            fill="none"
            stroke="#000"
            stroke-width="1.4"
            stroke-dasharray="none"
            stroke-linecap="round"
            stroke-linejoin="round"
            vector-effect="non-scaling-stroke"
            pointer-events="none"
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
            v-memo="[label.id, label.x, label.y, label.text, label.fontSize, label.halo, label.selected, label.hovered]"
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

    <div
      class="basemap"
      data-testid="basemap-control"
      :data-source-id="basemapSourceId"
      @pointerdown.stop
      @pointermove.stop
      @pointerup.stop
      @pointercancel.stop
      @dblclick.stop
      @wheel.stop
      @keydown.stop
    >
      <button
        type="button"
        class="basemap__toggle"
        :class="{ 'is-open': basemapOpen, 'is-active': basemapActive }"
        :aria-expanded="basemapOpen"
        aria-controls="atlas-basemap-panel"
        aria-label="底图"
        title="底图"
        @click="basemapOpen = !basemapOpen"
      >
        <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path d="M8 2.2 14 5.4 8 8.6 2 5.4 8 2.2Z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round" />
          <path d="m2.4 8.1 5.6 3 5.6-3M2.4 10.7l5.6 3 5.6-3" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" />
        </svg>
        <span>底图</span>
        <i v-if="basemapActive" class="basemap__dot" aria-hidden="true"></i>
      </button>

      <div v-if="basemapOpen" id="atlas-basemap-panel" class="basemap__panel" role="group" aria-label="底图设置">
        <div class="basemap__body" role="group" aria-label="底图">
          <label class="basemap__row basemap__check" title="开启或关闭地图底图">
            <input v-model="basemapEnabled" type="checkbox" :disabled="basemapLoading" aria-label="启用底图" />
            <span>启用底图</span>
          </label>
          <label class="basemap__row">
            <span>图源</span>
            <select v-model="basemapSourceId" aria-label="底图图源" :title="basemapSource?.label || ''">
              <option v-if="!basemapSources.length" value="" disabled>{{ basemapLoading ? '正在加载底图…' : '勾选后加载图源' }}</option>
              <option v-for="source in basemapSources" :key="source.id" :value="source.id">{{ source.label }}</option>
            </select>
          </label>
          <label class="basemap__row basemap__range">
            <span>不透明度 {{ Math.round(basemapOpacity * 100) }}%</span>
            <input
              v-model.number="basemapOpacity"
              type="range"
              min="0"
              max="1"
              step="0.05"
              aria-label="底图不透明度"
            />
          </label>
          <small class="basemap__note">底图仅作地理参考，不代表历史界线。</small>
          <small v-if="basemapError || basemapLoadError" class="basemap__error" role="status">{{ basemapLoadError || basemapError }}</small>
        </div>
      </div>

      <p
        v-if="basemapActive && basemapSource?.attribution"
        class="basemap__credit basemap__attribution"
        :title="basemapSource.attribution"
      >
        <a
          v-if="basemapSource?.attributionUrl"
          :href="basemapSource.attributionUrl"
          target="_blank"
          rel="noopener noreferrer"
          @pointerdown.stop
        >{{ basemapSource.attribution }}</a>
        <template v-else>{{ basemapSource.attribution }}</template>
      </p>

      <p
        v-if="(basemapError || basemapLoadError) && !basemapOpen"
        class="basemap__credit basemap__error basemap__error--inline"
        role="status"
      >{{ basemapLoadError || basemapError }}</p>
    </div>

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
  outline: 2px solid var(--teal);
  outline-offset: 2px;
}

.map.is-dragging {
  cursor: grabbing;
}

.map__svg {
  display: block;
  width: 100%;
  height: 100%;
  shape-rendering: geometricPrecision;
}

.map__sr {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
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
.map__maritime,
.map__markers,
.map__labels {
  pointer-events: none;
}

.map__maritime {
  pointer-events: none;
}

.maritime-line {
  fill: none;
  stroke: #000;
  stroke-width: 1.4;
  stroke-dasharray: none;
  stroke-linecap: round;
  stroke-linejoin: round;
  pointer-events: none;
}

.unit {
  fill: var(--unit-fill, #e8e2d4);
  stroke: #8c826d;
  stroke-width: 0.9;
  stroke-linejoin: round;
  pointer-events: auto;
  cursor: pointer;
  transition: fill 0.13s ease, stroke 0.13s ease, fill-opacity 0.13s ease;
}

/* 仅为填色的地级辅助载体：只保留原色填图并排在正常面下方，不接收鼠标/键盘/悬停/焦点。 */
.unit--display-only {
  pointer-events: none;
}

.map.has-basemap .unit {
  fill-opacity: 0.34;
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

.unit:focus-visible {
  outline: none;
  stroke: #05635e;
  stroke-width: 1.8;
}

.map.has-basemap .unit.is-hover {
  fill-opacity: 0.56;
}

.map.has-basemap .unit.is-selected {
  fill-opacity: 0.64;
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
  font-family: var(--font-sans);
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
  font-family: var(--font-mono);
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

/* 底图控件固定在右下角：视觉顺序为 面板 / 署名 / 错误 / 按钮，
   整体避开底部时间轴与右下比例尺，且不与右上缩放工具同区。 */
.basemap {
  position: absolute;
  right: 16px;
  bottom: 112px;
  z-index: 11;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 6px;
  max-width: min(268px, calc(100% - 32px));
  pointer-events: none;
  font-family: var(--font-sans);
  cursor: default;
}

.basemap > * {
  pointer-events: auto;
}

.basemap__toggle {
  order: 4;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 34px;
  padding: 0 10px;
  border: 1px solid rgba(207, 199, 182, 0.8);
  border-radius: var(--radius-control, 6px);
  background: rgba(250, 249, 245, 0.9);
  backdrop-filter: blur(8px);
  color: var(--ink-soft, #3c5766);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  touch-action: manipulation;
  transition: background-color 0.15s ease, color 0.15s ease, border-color 0.15s ease;
}

.basemap__toggle svg {
  width: 15px;
  height: 15px;
  flex: none;
}

.basemap__toggle:hover,
.basemap__toggle.is-open {
  color: #05635e;
  border-color: rgba(8, 127, 120, 0.45);
  background: rgba(240, 250, 247, 0.96);
}

.basemap__toggle.is-active {
  color: #05635e;
}

.basemap__toggle:focus-visible,
.basemap__panel select:focus-visible,
.basemap__panel input:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}

.basemap__dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #087f78;
  flex: none;
}

.basemap__panel {
  order: 1;
  box-sizing: border-box;
  width: min(256px, calc(100vw - 32px));
  max-width: 100%;
  max-height: min(52vh, 260px);
  overflow: auto;
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px;
  border: 1px solid rgba(207, 199, 182, 0.85);
  border-radius: var(--radius-card, 10px);
  background: rgba(250, 249, 245, 0.96);
  backdrop-filter: blur(10px) saturate(130%);
  box-shadow: 0 6px 20px rgba(20, 47, 64, 0.14);
  color: #142f40;
  font-size: 12px;
  line-height: 1.35;
  cursor: default;
}

.basemap__body {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}

.basemap__row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 28px;
}

.basemap__row > span {
  flex: none;
  color: #3c5766;
}

.basemap__check {
  gap: 7px;
  cursor: pointer;
}

.basemap__check input {
  width: 18px;
  height: 18px;
  margin: 0;
  accent-color: #087f78;
  cursor: pointer;
}

.basemap__panel select {
  flex: 1;
  min-width: 0;
  height: 32px;
  padding: 0 6px;
  border: 1px solid #d7ded9;
  border-radius: 6px;
  background: #fff;
  color: #142f40;
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}

.basemap__range {
  flex-wrap: wrap;
  row-gap: 4px;
}

.basemap__range > span {
  width: 100%;
}

.basemap__range input[type='range'] {
  flex: 1;
  min-width: 100px;
  height: 26px;
  margin: 0;
  accent-color: #087f78;
  cursor: pointer;
  touch-action: manipulation;
}

.basemap__attribution,
.basemap__credit,
.basemap__note,
.basemap__error {
  display: block;
  font-size: 10.5px;
  line-height: 1.4;
  overflow-wrap: anywhere;
}

.basemap__attribution {
  color: #3c5766;
}

/* 底图收起后署名仍可见（含来源链接），半透明底提升地图上可读性。 */
.basemap__credit {
  order: 2;
  margin: 0;
  max-width: 100%;
  padding: 2px 5px;
  border-radius: 4px;
  background: rgba(250, 249, 245, 0.82);
  color: #3c5766;
  font-size: 10px;
  pointer-events: auto;
  backdrop-filter: blur(4px);
}

.basemap__attribution a,
.basemap__credit a {
  color: inherit;
  text-decoration: underline;
  text-decoration-color: rgba(8, 127, 120, 0.5);
  text-underline-offset: 2px;
  pointer-events: auto;
  cursor: pointer;
}

.basemap__attribution a:hover,
.basemap__credit a:hover {
  color: #05635e;
  text-decoration-color: #05635e;
}

.basemap__note {
  color: #73858c;
}

.basemap__error {
  color: #854b2b;
}

.basemap__error--inline {
  order: 3;
}

@media (max-width: 860px) {
  .basemap {
    top: auto;
    left: auto;
    right: 8px;
    bottom: 100px;
    max-width: calc(100% - 16px);
  }

  .basemap__panel {
    width: min(224px, calc(100vw - 16px));
    max-height: min(40vh, 220px);
  }
}

@media (max-width: 860px) {
  .map__scale {
    right: 12px;
    bottom: 74px;
  }
}
</style>
