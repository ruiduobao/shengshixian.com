<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  MAX_EDITABLE_POSITIONS,
  buildPreviewGeometry,
  createView,
  geometryBbox,
  geometryToPath,
  probeGeometryStructure
} from './useGeometry'

/*
 * 纯 SVG 边界预览 / 完整几何顶点编辑器（无第三方地图库）。
 * - 预览模式：显示选中要素的完整边界（全部多边形与孔洞）与周边要素参照；
 * - 编辑模式：按部件/环选择可拖动顶点，并支持“选中线段插点”和“选中顶点删点”；
 *   修改时只替换所选环，全部其他部件、外环与孔洞保持原样；
 *   每次离散编辑只触发一次 drag-start，沿用父组件的撤销栈契约。
 */

const VIEW_W = 1000
const VIEW_H = 620
const PAD = 46
const MAX_CONTEXT = 120
const TOOL_SELECT = 'select'
const TOOL_INSERT = 'insert'
const MIN_RING_VERTEX_COUNT = 3
const DRAG_THRESHOLD_PX = 5
const COORD_EPS = 1e-9
const AREA_EPS = 1e-14
const HINT_ID = 'editor-map-edit-hint'

const props = defineProps({
  feature: { type: Object, default: null },
  geometry: { type: Object, default: null },
  originalGeometry: { type: Object, default: null },
  fitGeometry: { type: Object, default: null },
  editable: { type: Boolean, default: false },
  contextFeatures: { type: Array, default: () => [] },
  componentIndex: { type: Number, default: 0 },
  ringIndex: { type: Number, default: 0 }
})

const emit = defineEmits(['update:geometry', 'drag-start', 'drag-end', 'select-component'])

const svgRef = ref(null)
const activeKey = ref('')
const selectedKey = ref('')
const activeCoord = ref(null)
const toolMode = ref(TOOL_SELECT)
const isDragging = ref(false)
const feedbackMessage = ref('')
const feedbackType = ref('info')

let activeHandle = null
let listenersAttached = false
let dragStarted = false
let pressStart = null

function probeGeometryCandidates(candidates) {
  const seen = new Set()
  let fallback = probeGeometryStructure(null, MAX_EDITABLE_POSITIONS)
  for (const geometry of candidates) {
    if (!geometry || typeof geometry !== 'object' || seen.has(geometry)) continue
    seen.add(geometry)
    const probe = probeGeometryStructure(geometry, MAX_EDITABLE_POSITIONS)
    if (probe.exceeded) return probe
    if (probe.positionCount > fallback.positionCount) fallback = probe
  }
  return fallback
}

// 先做零拷贝结构探测；超过上限的巨型几何跳过完整 SVG path / bbox / createView。
const geometryProbe = computed(() => probeGeometryCandidates([
  props.geometry,
  props.fitGeometry,
  props.originalGeometry
]))
const geometryOversized = computed(() => geometryProbe.value.exceeded)

const view = computed(() => {
  if (geometryOversized.value) return null
  return createView(props.fitGeometry || props.geometry, VIEW_W, VIEW_H, PAD)
})

const contextPaths = computed(() => {
  if (!view.value) return []
  const currentId = props.feature && props.feature.properties
    ? String(props.feature.properties.featureId || '')
    : ''
  const viewBox = view.value.bbox
  const paths = []
  let rendered = 0
  for (const item of props.contextFeatures) {
    if (rendered >= MAX_CONTEXT) break
    const properties = item && item.properties ? item.properties : {}
    if (currentId && String(properties.featureId || '') === currentId) continue
    if (probeGeometryStructure(item && item.geometry, MAX_EDITABLE_POSITIONS).exceeded) continue
    const featureBox = geometryBbox(item && item.geometry)
    if (!featureBox) continue
    if (
      featureBox[2] < viewBox[0] ||
      featureBox[0] > viewBox[2] ||
      featureBox[3] < viewBox[1] ||
      featureBox[1] > viewBox[3]
    ) {
      continue
    }
    // 周边要素仅做显示用简化，保留其全部多边形与孔洞，不丢岛。
    const simplified = buildPreviewGeometry(item && item.geometry, 64)
    if (!simplified) continue
    const path = geometryToPath(simplified, view.value)
    if (!path) continue
    paths.push({
      key: `${String(properties.featureId || 'ctx')}-${rendered}`,
      d: path
    })
    rendered += 1
  }
  return paths
})

const componentPaths = computed(() => {
  if (geometryOversized.value || !view.value || !props.geometry) return []
  const source =
    props.geometry.type === 'Polygon'
      ? [props.geometry.coordinates]
      : props.geometry.type === 'MultiPolygon'
        ? props.geometry.coordinates
        : []
  if (!Array.isArray(source)) return []
  return source
    .map((rings, index) => ({
      index,
      d: geometryToPath({ type: 'Polygon', coordinates: rings }, view.value)
    }))
    .filter((item) => item.d)
})

const originalPath = computed(() => {
  if (geometryOversized.value || !props.editable || !props.originalGeometry || !view.value) return ''
  return geometryToPath(props.originalGeometry, view.value)
})

const graticule = computed(() => {
  if (!view.value) return { lines: [], labels: [] }
  const [minLon, minLat, maxLon, maxLat] = view.value.bbox
  const steps = 4
  const lines = []
  const labels = []
  for (let i = 0; i <= steps; i += 1) {
    const ratio = i / steps
    const lon = minLon + (maxLon - minLon) * ratio
    const top = view.value.project(lon, maxLat)
    const bottom = view.value.project(lon, minLat)
    lines.push({
      key: `lon-${i}`,
      x1: top.x,
      y1: top.y,
      x2: bottom.x,
      y2: bottom.y
    })
    labels.push({
      key: `lon-label-${i}`,
      x: top.x,
      y: VIEW_H - 12,
      text: `${Math.abs(lon).toFixed(1)}°${lon >= 0 ? 'E' : 'W'}`,
      anchor: 'middle'
    })

    const lat = minLat + (maxLat - minLat) * ratio
    const left = view.value.project(minLon, lat)
    const right = view.value.project(maxLon, lat)
    lines.push({
      key: `lat-${i}`,
      x1: left.x,
      y1: left.y,
      x2: right.x,
      y2: right.y
    })
    labels.push({
      key: `lat-label-${i}`,
      x: 10,
      y: left.y + 4,
      text: `${Math.abs(lat).toFixed(1)}°${lat >= 0 ? 'N' : 'S'}`,
      anchor: 'start'
    })
  }
  return { lines, labels }
})

function normalizeCoordinate(position) {
  if (!Array.isArray(position)) return null
  const lon = Number(position[0])
  const lat = Number(position[1])
  if (!Number.isFinite(lon) || !Number.isFinite(lat)) return null
  if (lon < -180 || lon > 180 || lat < -90 || lat > 90) return null
  return [lon, lat]
}

function sameCoordinate(first, second) {
  const a = normalizeCoordinate(first)
  const b = normalizeCoordinate(second)
  return !!a && !!b && a[0] === b[0] && a[1] === b[1]
}

function roundCoordinate(value) {
  return Number(Number(value).toFixed(6))
}

const selectedRing = computed(() => {
  if (geometryOversized.value || !props.editable || !props.geometry || !view.value) return null
  const geometry = props.geometry
  const polygonIndex = Number.isInteger(props.componentIndex) ? props.componentIndex : 0
  const ringIndex = Number.isInteger(props.ringIndex) ? props.ringIndex : 0
  let rawRings = null
  if (geometry.type === 'Polygon') {
    if (polygonIndex !== 0) return null
    rawRings = geometry.coordinates
  } else if (geometry.type === 'MultiPolygon') {
    rawRings = geometry.coordinates && geometry.coordinates[polygonIndex]
  } else {
    return null
  }
  if (!Array.isArray(rawRings)) return null
  const rawRing = rawRings[ringIndex]
  if (!Array.isArray(rawRing) || rawRing.length < 3) return null

  const rawIsClosed = rawRing.length >= 4 && sameCoordinate(rawRing[0], rawRing[rawRing.length - 1])
  const openRaw = rawIsClosed ? rawRing.slice(0, -1) : rawRing.slice()
  const points = []
  let hasInvalidCoordinate = false
  openRaw.forEach((position, index) => {
    const coordinate = normalizeCoordinate(position)
    if (!coordinate) {
      hasInvalidCoordinate = true
      return
    }
    const projected = view.value.project(coordinate[0], coordinate[1])
    points.push({
      key: `${polygonIndex}-${ringIndex}-${index}`,
      index,
      lon: coordinate[0],
      lat: coordinate[1],
      x: projected.x,
      y: projected.y
    })
  })
  if (points.length < MIN_RING_VERTEX_COUNT) return null

  let safetyReason = ''
  if (hasInvalidCoordinate) {
    safetyReason = '所选环含无效坐标，已禁用增删点与拖动。'
  } else if (!rawIsClosed) {
    safetyReason = '所选环未按闭合环保存，已禁用增删点与拖动。'
  } else if (openRaw.length < MIN_RING_VERTEX_COUNT) {
    safetyReason = '所选环不足 3 个顶点，已禁用增删点与拖动。'
  }

  return {
    key: `${polygonIndex}-${ringIndex}`,
    polygonIndex,
    ringIndex,
    rawRings,
    rawIsClosed,
    points,
    openCoords: points.map((point) => [point.lon, point.lat]),
    safe: !safetyReason,
    safetyReason
  }
})

const handleRing = computed(() => {
  const ring = selectedRing.value
  return ring && ring.points.length >= MIN_RING_VERTEX_COUNT ? ring : null
})

const ringEdges = computed(() => {
  const ring = handleRing.value
  if (!ring) return []
  return ring.points.map((point, index) => {
    const next = ring.points[(index + 1) % ring.points.length]
    return {
      key: `${ring.key}-edge-${index}`,
      index,
      a: point,
      b: next
    }
  })
})

const selectedPoint = computed(() => {
  const ring = handleRing.value
  if (!ring || !selectedKey.value) return null
  return ring.points.find((point) => point.key === selectedKey.value) || null
})

function crossValue(a, b, c) {
  return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
}

function orientation(a, b, c) {
  const length = Math.hypot(b[0] - a[0], b[1] - a[1])
  if (length <= COORD_EPS) return 0
  const value = crossValue(a, b, c)
  const tolerance = COORD_EPS * length
  if (value > tolerance) return 1
  if (value < -tolerance) return -1
  return 0
}

function pointOnSegment(a, b, point) {
  if (
    point[0] < Math.min(a[0], b[0]) - COORD_EPS ||
    point[0] > Math.max(a[0], b[0]) + COORD_EPS ||
    point[1] < Math.min(a[1], b[1]) - COORD_EPS ||
    point[1] > Math.max(a[1], b[1]) + COORD_EPS
  ) {
    return false
  }
  return orientation(a, b, point) === 0
}

function segmentsIntersect(a, b, c, d) {
  const o1 = orientation(a, b, c)
  const o2 = orientation(a, b, d)
  const o3 = orientation(c, d, a)
  const o4 = orientation(c, d, b)
  if (o1 === 0 && pointOnSegment(a, b, c)) return true
  if (o2 === 0 && pointOnSegment(a, b, d)) return true
  if (o3 === 0 && pointOnSegment(c, d, a)) return true
  if (o4 === 0 && pointOnSegment(c, d, b)) return true
  return o1 !== 0 && o2 !== 0 && o3 !== 0 && o4 !== 0 && o1 !== o2 && o3 !== o4
}

function edgesAreAdjacent(firstIndex, secondIndex, count) {
  const difference = Math.abs(firstIndex - secondIndex)
  return difference === 1 || difference === count - 1
}

/** 校验一个未闭合环：最少 3 点、无退化边/面积，且任意非相邻边不自交或重叠。 */
function validateOpenRing(points) {
  if (!Array.isArray(points) || points.length < MIN_RING_VERTEX_COUNT) {
    return '顶点不足 3 个，无法保持最小闭合'
  }
  const count = points.length
  const edges = []
  for (let index = 0; index < count; index += 1) {
    const a = points[index]
    const b = points[(index + 1) % count]
    if (Math.hypot(b[0] - a[0], b[1] - a[1]) <= COORD_EPS) {
      return '存在重合或过短的边'
    }
    edges.push({
      index,
      a,
      b,
      minX: Math.min(a[0], b[0]),
      maxX: Math.max(a[0], b[0]),
      minY: Math.min(a[1], b[1]),
      maxY: Math.max(a[1], b[1])
    })
  }

  // 相邻边若共线且朝同一侧折返，会造成边重叠，普通非相邻边检测不会发现。
  for (let index = 0; index < count; index += 1) {
    const previous = points[(index - 1 + count) % count]
    const current = points[index]
    const next = points[(index + 1) % count]
    if (orientation(previous, current, next) !== 0) continue
    const firstX = previous[0] - current[0]
    const firstY = previous[1] - current[1]
    const secondX = next[0] - current[0]
    const secondY = next[1] - current[1]
    if (firstX * secondX + firstY * secondY > 0) return '存在折返重叠的相邻边'
  }

  let area2 = 0
  for (let index = 0; index < count; index += 1) {
    const current = points[index]
    const next = points[(index + 1) % count]
    area2 += current[0] * next[1] - next[0] * current[1]
  }
  if (Math.abs(area2) <= AREA_EPS) return '边界面积退化'

  const sortedEdges = edges.slice().sort((first, second) => first.minX - second.minX)
  const active = []
  for (const edge of sortedEdges) {
    for (let index = active.length - 1; index >= 0; index -= 1) {
      if (active[index].maxX < edge.minX - COORD_EPS) active.splice(index, 1)
    }
    for (const other of active) {
      if (edgesAreAdjacent(other.index, edge.index, count)) continue
      if (other.maxY < edge.minY - COORD_EPS || edge.maxY < other.minY - COORD_EPS) continue
      if (segmentsIntersect(other.a, other.b, edge.a, edge.b)) {
        return '边界自相交或边重叠'
      }
    }
    active.push(edge)
  }
  return ''
}

function pointInRing(point, ring) {
  let inside = false
  for (let index = 0, previous = ring.length - 1; index < ring.length; previous = index, index += 1) {
    const currentPoint = ring[index]
    const previousPoint = ring[previous]
    const crosses =
      currentPoint[1] > point[1] !== previousPoint[1] > point[1] &&
      point[0] <
        ((previousPoint[0] - currentPoint[0]) * (point[1] - currentPoint[1])) /
          (previousPoint[1] - currentPoint[1]) +
          currentPoint[0]
    if (crosses) inside = !inside
  }
  return inside
}

function ringsIntersect(first, second) {
  if (
    !Array.isArray(first) ||
    !Array.isArray(second) ||
    first.length < MIN_RING_VERTEX_COUNT ||
    second.length < MIN_RING_VERTEX_COUNT
  ) {
    return true
  }
  for (let firstIndex = 0; firstIndex < first.length; firstIndex += 1) {
    const a = first[firstIndex]
    const b = first[(firstIndex + 1) % first.length]
    const minX = Math.min(a[0], b[0])
    const maxX = Math.max(a[0], b[0])
    const minY = Math.min(a[1], b[1])
    const maxY = Math.max(a[1], b[1])
    for (let secondIndex = 0; secondIndex < second.length; secondIndex += 1) {
      const c = second[secondIndex]
      const d = second[(secondIndex + 1) % second.length]
      if (
        Math.max(c[0], d[0]) < minX - COORD_EPS ||
        Math.min(c[0], d[0]) > maxX + COORD_EPS ||
        Math.max(c[1], d[1]) < minY - COORD_EPS ||
        Math.min(c[1], d[1]) > maxY + COORD_EPS
      ) {
        continue
      }
      if (segmentsIntersect(a, b, c, d)) return true
    }
  }
  return false
}

function rawRingToOpen(rawRing) {
  if (!Array.isArray(rawRing) || rawRing.length < 4) return null
  if (!sameCoordinate(rawRing[0], rawRing[rawRing.length - 1])) return null
  const points = []
  for (let index = 0; index < rawRing.length - 1; index += 1) {
    const point = normalizeCoordinate(rawRing[index])
    if (!point) return null
    points.push(point)
  }
  return points.length >= MIN_RING_VERTEX_COUNT ? points : null
}

/** 校验所选环所在部件的拓扑：孔洞必须仍在外环内，孔洞之间不得相交或嵌套。 */
function polygonTopologyIssue(rawRings, candidateRingIndex, candidateOpen) {
  if (!Array.isArray(rawRings) || !rawRings.length) return '无法读取部件环结构'
  const openRings = rawRings.map((rawRing, index) => {
    if (index === candidateRingIndex) return candidateOpen
    return rawRingToOpen(rawRing)
  })
  if (openRings.some((ring) => !Array.isArray(ring))) {
    return '部件内存在未闭合或无效的环'
  }
  const outer = openRings[0]
  const candidate = openRings[candidateRingIndex]
  if (!Array.isArray(outer) || !Array.isArray(candidate)) return '无法读取所选环'

  if (candidateRingIndex === 0) {
    for (let index = 1; index < openRings.length; index += 1) {
      const hole = openRings[index]
      if (ringsIntersect(candidate, hole)) return '孔洞会与外环边界交叉或接触'
      if (!pointInRing(hole[0], candidate)) return '孔洞会落到外环之外'
    }
    return ''
  }

  if (ringsIntersect(outer, candidate)) return '孔洞会与外环边界交叉或接触'
  if (!pointInRing(candidate[0], outer)) return '孔洞会移到外环之外'
  for (let index = 1; index < openRings.length; index += 1) {
    if (index === candidateRingIndex) continue
    const otherHole = openRings[index]
    if (ringsIntersect(candidate, otherHole)) return '孔洞之间会交叉或接触'
    if (pointInRing(candidate[0], otherHole) || pointInRing(otherHole[0], candidate)) {
      return '孔洞之间会嵌套重叠'
    }
  }
  return ''
}

function candidateValidationIssue(openCoords) {
  const ring = selectedRing.value
  if (!ring) return '未找到可安全编辑的所选环'
  const ringIssue = validateOpenRing(openCoords)
  if (ringIssue) return ringIssue
  return polygonTopologyIssue(ring.rawRings, ring.ringIndex, openCoords)
}

function buildGeometryWithOpenRing(openCoords, ring) {
  if (!props.geometry || !ring) return null
  let next
  try {
    next = JSON.parse(JSON.stringify(props.geometry))
  } catch (error) {
    return null
  }
  let rings = null
  if (next.type === 'Polygon') {
    if (ring.polygonIndex !== 0) return null
    rings = next.coordinates
  } else if (next.type === 'MultiPolygon') {
    rings = next.coordinates && next.coordinates[ring.polygonIndex]
  } else {
    return null
  }
  if (!Array.isArray(rings) || !Array.isArray(rings[ring.ringIndex])) return null
  if (openCoords.length < MIN_RING_VERTEX_COUNT) return null

  const closed = []
  for (const position of openCoords) {
    const coordinate = normalizeCoordinate(position)
    if (!coordinate) return null
    closed.push([roundCoordinate(coordinate[0]), roundCoordinate(coordinate[1])])
  }
  const first = closed[0]
  closed.push([first[0], first[1]])
  rings[ring.ringIndex] = closed
  return next
}

/** 防御性校验：增删点只允许改变所选环，不得丢失任何部件、外环或孔洞。 */
function preservesGeometryStructure(before, after, polygonIndex, ringIndex) {
  if (!before || !after || before.type !== after.type) return false
  const beforePolygons =
    before.type === 'Polygon'
      ? [before.coordinates]
      : before.type === 'MultiPolygon'
        ? before.coordinates
        : null
  const afterPolygons =
    after.type === 'Polygon'
      ? [after.coordinates]
      : after.type === 'MultiPolygon'
        ? after.coordinates
        : null
  if (!Array.isArray(beforePolygons) || !Array.isArray(afterPolygons)) return false
  if (beforePolygons.length !== afterPolygons.length) return false
  for (let currentPolygon = 0; currentPolygon < beforePolygons.length; currentPolygon += 1) {
    const beforeRings = beforePolygons[currentPolygon]
    const afterRings = afterPolygons[currentPolygon]
    if (!Array.isArray(beforeRings) || !Array.isArray(afterRings)) return false
    if (beforeRings.length !== afterRings.length) return false
    for (let currentRing = 0; currentRing < beforeRings.length; currentRing += 1) {
      if (currentPolygon === polygonIndex && currentRing === ringIndex) continue
      let beforeText = ''
      let afterText = ''
      try {
        beforeText = JSON.stringify(beforeRings[currentRing])
        afterText = JSON.stringify(afterRings[currentRing])
      } catch (error) {
        return false
      }
      if (beforeText !== afterText) return false
    }
  }
  return true
}

const dragBlockedReason = computed(() => {
  if (!props.editable) return ''
  const ring = selectedRing.value
  if (!ring) return ''
  return ring.safe ? '' : ring.safetyReason
})

const currentRingIssue = computed(() => {
  if (!props.editable) return ''
  // 拖动中的每一步已经单独校验候选环；避免在每个 pointermove 重复全量拓扑校验。
  if (isDragging.value && activeHandle) return ''
  if (!props.geometry) return '当前没有可编辑的完整几何，已禁用增删点。'
  if (props.geometry.type !== 'Polygon' && props.geometry.type !== 'MultiPolygon') {
    return '当前几何类型不受支持，已禁用增删点。'
  }
  if (!view.value) return '无法建立地图视图，已禁用增删点。'
  const ring = selectedRing.value
  if (!ring) return '未找到可安全编辑的所选环，已禁用增删点。'
  if (!ring.safe) return ring.safetyReason
  const ringIssue = validateOpenRing(ring.openCoords)
  if (ringIssue) {
    return `当前所选环${ringIssue}，已禁用增删点；请先拖动修正或重置几何。`
  }
  const topologyIssue = polygonTopologyIssue(ring.rawRings, ring.ringIndex, ring.openCoords)
  if (topologyIssue) {
    return `当前所选环所在部件未通过安全校验（${topologyIssue}），已禁用增删点；请重置或修正。`
  }
  return ''
})

const insertDisabledReason = computed(() => currentRingIssue.value)

const deletePreview = computed(() => {
  const ring = selectedRing.value
  const point = selectedPoint.value
  if (!ring || !point || currentRingIssue.value) return null
  if (ring.openCoords.length <= MIN_RING_VERTEX_COUNT) {
    return {
      reason: `当前环仅有 ${ring.openCoords.length} 个顶点；为保证最小闭合，至少保留 3 个，不能删除。`
    }
  }
  const candidate = ring.openCoords.filter((item, index) => index !== point.index)
  const issue = candidateValidationIssue(candidate)
  if (issue) {
    return {
      reason: `不能删除该顶点：${issue}。已禁用删除，避免破坏边界或误删分量。`
    }
  }
  return { candidate, reason: '' }
})

const deleteDisabledReason = computed(() => {
  if (currentRingIssue.value) return currentRingIssue.value
  if (!selectedPoint.value) return '请先在图上点选一个顶点，再按「删除所选点」。'
  return (deletePreview.value && deletePreview.value.reason) || ''
})

const editHint = computed(() => {
  if (!props.editable) return ''
  if (feedbackMessage.value) return feedbackMessage.value
  if (currentRingIssue.value) return currentRingIssue.value
  if (toolMode.value === TOOL_INSERT) {
    return '增点模式：点击所选环的线段，在点击处插入顶点；插入后仍可拖动或删除该顶点。'
  }
  if (selectedPoint.value) {
    return (
      deleteDisabledReason.value ||
      `已选中顶点（${selectedPoint.value.lon.toFixed(4)}°, ${selectedPoint.value.lat.toFixed(4)}°）；可拖动调整或点「删除所选点」。`
    )
  }
  return '增点：点「线段增点」后点选线段；删点：点选顶点后按「删除所选点」。拖动顶点仍可调整边界。'
})

function setFeedback(message, type = 'info') {
  const text = message ? String(message) : ''
  if (feedbackMessage.value === text && feedbackType.value === type) return
  feedbackMessage.value = text
  feedbackType.value = type
}

function clearFeedback() {
  setFeedback('', 'info')
}

function setToolMode(mode) {
  if (!props.editable) return
  if (mode === TOOL_INSERT) {
    if (insertDisabledReason.value) {
      setFeedback(insertDisabledReason.value, 'error')
      return
    }
    toolMode.value = TOOL_INSERT
    selectedKey.value = ''
    clearFeedback()
    return
  }
  if (mode !== TOOL_SELECT) return
  toolMode.value = TOOL_SELECT
  clearFeedback()
}

function commitRingOperation(next, message) {
  const ring = selectedRing.value
  if (!next || !ring) return false
  if (!preservesGeometryStructure(props.geometry, next, ring.polygonIndex, ring.ringIndex)) {
    setFeedback('安全校验未通过：操作会改动其他部件或环，已取消。', 'error')
    return false
  }
  // 离散增删点同样走父组件的 drag-start 契约：只压入一个撤销快照。
  emit('drag-start')
  emit('update:geometry', next)
  emit('drag-end')
  setFeedback(message, 'info')
  return true
}

function handleEdgeClick(event, edge) {
  if (!props.editable || toolMode.value !== TOOL_INSERT) return
  if (insertDisabledReason.value) {
    event.preventDefault()
    event.stopPropagation()
    setFeedback(insertDisabledReason.value, 'error')
    return
  }
  const ring = selectedRing.value
  if (!ring || !ring.safe) return
  const clickPoint = eventToSvgPoint(event)
  if (!clickPoint) return
  event.preventDefault()
  event.stopPropagation()

  const a = edge.a
  const b = edge.b
  const deltaX = b.x - a.x
  const deltaY = b.y - a.y
  const lengthSquared = deltaX * deltaX + deltaY * deltaY
  if (lengthSquared <= 0) {
    setFeedback('该线段过短，无法安全插入顶点。', 'error')
    return
  }
  const ratio = Math.max(
    0,
    Math.min(1, ((clickPoint.x - a.x) * deltaX + (clickPoint.y - a.y) * deltaY) / lengthSquared)
  )
  if (ratio <= 0.01 || ratio >= 0.99) {
    setFeedback('插入点太靠近已有顶点，请点击线段中部。', 'error')
    return
  }

  const start = ring.openCoords[edge.index]
  const end = ring.openCoords[(edge.index + 1) % ring.openCoords.length]
  const inserted = [
    roundCoordinate(start[0] + (end[0] - start[0]) * ratio),
    roundCoordinate(start[1] + (end[1] - start[1]) * ratio)
  ]
  if (
    (inserted[0] === start[0] && inserted[1] === start[1]) ||
    (inserted[0] === end[0] && inserted[1] === end[1])
  ) {
    setFeedback('插入点与相邻顶点重合，请换一段线段。', 'error')
    return
  }

  const candidate = ring.openCoords.slice()
  candidate.splice(edge.index + 1, 0, inserted)
  const issue = candidateValidationIssue(candidate)
  if (issue) {
    setFeedback(`不能插入：${issue}。未修改几何。`, 'error')
    return
  }
  const next = buildGeometryWithOpenRing(candidate, ring)
  if (!next || !commitRingOperation(next, '已插入顶点；可继续点击其他线段增点，或拖动/删除该顶点。')) {
    return
  }
  selectedKey.value = `${ring.key}-${edge.index + 1}`
  activeCoord.value = { lon: inserted[0], lat: inserted[1] }
}

function deleteSelectedPoint() {
  if (!props.editable) return
  if (deleteDisabledReason.value) {
    setFeedback(deleteDisabledReason.value, 'error')
    return
  }
  const ring = selectedRing.value
  const preview = deletePreview.value
  if (!ring || !preview || preview.reason || !Array.isArray(preview.candidate)) return
  const next = buildGeometryWithOpenRing(preview.candidate, ring)
  if (
    !next ||
    !commitRingOperation(
      next,
      `已删除所选顶点，当前环保留 ${preview.candidate.length} 个顶点并保持闭合；其他部件、外环与孔洞未改动。`
    )
  ) {
    return
  }
  selectedKey.value = ''
  activeCoord.value = null
}

watch(
  () => [props.componentIndex, props.ringIndex],
  () => {
    detachListeners()
    activeHandle = null
    dragStarted = false
    pressStart = null
    isDragging.value = false
    activeKey.value = ''
    selectedKey.value = ''
    activeCoord.value = null
    toolMode.value = TOOL_SELECT
    clearFeedback()
  }
)

watch(
  () => props.editable,
  (editable) => {
    if (editable) return
    detachListeners()
    activeHandle = null
    dragStarted = false
    pressStart = null
    isDragging.value = false
    activeKey.value = ''
    selectedKey.value = ''
    activeCoord.value = null
    toolMode.value = TOOL_SELECT
    clearFeedback()
  }
)

watch(
  () => (handleRing.value ? handleRing.value.points.map((point) => point.key).join('|') : ''),
  (keys) => {
    if (!selectedKey.value) return
    const available = keys ? keys.split('|') : []
    if (!available.includes(selectedKey.value)) selectedKey.value = ''
  }
)

watch(insertDisabledReason, (reason) => {
  if (!reason || toolMode.value !== TOOL_INSERT) return
  toolMode.value = TOOL_SELECT
  setFeedback(reason, 'error')
})

const featureName = computed(() => {
  const properties = props.feature && props.feature.properties ? props.feature.properties : {}
  return properties.name ? String(properties.name) : '未命名要素'
})

const featureCode = computed(() => {
  const properties = props.feature && props.feature.properties ? props.feature.properties : {}
  return properties.code !== undefined && properties.code !== null ? String(properties.code) : ''
})

function eventToSvgPoint(event) {
  const svg = svgRef.value
  if (!svg) return null
  const rect = svg.getBoundingClientRect()
  if (!rect.width || !rect.height) return null
  const x = ((event.clientX - rect.left) / rect.width) * VIEW_W
  const y = ((event.clientY - rect.top) / rect.height) * VIEW_H
  return {
    x: Math.max(0, Math.min(VIEW_W, x)),
    y: Math.max(0, Math.min(VIEW_H, y))
  }
}

function buildVertexMove(lon, lat) {
  const ring = selectedRing.value
  if (!activeHandle || !ring || !ring.safe) {
    return { reason: (ring && ring.safetyReason) || '所选环暂不可安全编辑' }
  }
  if (
    activeHandle.polygonIndex !== ring.polygonIndex ||
    activeHandle.ringIndex !== ring.ringIndex ||
    activeHandle.index < 0 ||
    activeHandle.index >= ring.openCoords.length
  ) {
    return { reason: '所选顶点已变化，请重新选择' }
  }
  const candidate = ring.openCoords.map((point) => [point[0], point[1]])
  candidate[activeHandle.index] = [roundCoordinate(lon), roundCoordinate(lat)]
  const issue = candidateValidationIssue(candidate)
  if (issue) return { reason: issue }
  const next = buildGeometryWithOpenRing(candidate, ring)
  if (!next) return { reason: '无法安全生成新的完整几何' }
  return {
    next,
    lon: candidate[activeHandle.index][0],
    lat: candidate[activeHandle.index][1],
    reason: ''
  }
}

function onPointerMove(event) {
  if (!activeHandle || !view.value) return
  if (!dragStarted && pressStart) {
    const distance = Math.hypot(event.clientX - pressStart.x, event.clientY - pressStart.y)
    if (distance < DRAG_THRESHOLD_PX) return
  }
  const point = eventToSvgPoint(event)
  if (!point) return
  const coordinate = view.value.unproject(point.x, point.y)
  const lon = Math.max(-180, Math.min(180, coordinate.lon))
  const lat = Math.max(-90, Math.min(90, coordinate.lat))
  const result = buildVertexMove(lon, lat)
  if (result.reason) {
    setFeedback(
      dragStarted
        ? `该位置不可用：${result.reason}；已保留上一个安全位置。`
        : `当前位置不可用：${result.reason}；未修改几何。`,
      'error'
    )
    return
  }
  if (!dragStarted) {
    dragStarted = true
    isDragging.value = true
    selectedKey.value = ''
    // 仅在首个安全移动时压入撤销快照，保持原有拖动契约。
    emit('drag-start')
  }
  activeCoord.value = { lon: result.lon, lat: result.lat }
  clearFeedback()
  emit('update:geometry', result.next)
}

function detachListeners() {
  if (!listenersAttached) return
  window.removeEventListener('pointermove', onPointerMove)
  window.removeEventListener('pointerup', onPointerUp)
  window.removeEventListener('pointercancel', onPointerUp)
  listenersAttached = false
}

function onPointerUp() {
  detachListeners()
  isDragging.value = false
  pressStart = null
  if (activeHandle) {
    activeHandle = null
    activeKey.value = ''
    if (dragStarted) {
      dragStarted = false
      emit('drag-end')
    }
  }
}

function handleComponentClick(index) {
  if (!props.editable) return
  if (index !== props.componentIndex) emit('select-component', index)
}

function startDrag(event, ring, point) {
  if (!props.editable) return
  if (dragBlockedReason.value) {
    event.preventDefault()
    event.stopPropagation()
    setFeedback(dragBlockedReason.value, 'error')
    return
  }
  if (typeof event.button === 'number' && event.button !== 0 && event.pointerType !== 'touch') return
  if (activeHandle) return
  event.preventDefault()
  event.stopPropagation()
  dragStarted = false
  isDragging.value = false
  activeHandle = {
    polygonIndex: ring.polygonIndex,
    ringIndex: ring.ringIndex,
    index: point.index
  }
  activeKey.value = point.key
  selectedKey.value = point.key
  activeCoord.value = { lon: point.lon, lat: point.lat }
  pressStart = { x: event.clientX, y: event.clientY }
  clearFeedback()
  if (!listenersAttached) {
    window.addEventListener('pointermove', onPointerMove)
    window.addEventListener('pointerup', onPointerUp)
    window.addEventListener('pointercancel', onPointerUp)
    listenersAttached = true
  }
}

onBeforeUnmount(() => {
  detachListeners()
})
</script>

<template>
  <div
    class="editor-map"
    :class="{
      'is-editable': editable,
      'is-dragging': isDragging,
      'is-inserting': editable && toolMode === TOOL_INSERT
    }"
  >
    <div v-if="editable" class="editor-map__tools" role="toolbar" aria-label="边界绘制工具">
      <div class="editor-map__tool-buttons">
        <button
          type="button"
          class="editor-map__tool-btn"
          :class="{ 'is-active': toolMode === TOOL_SELECT }"
          :aria-pressed="toolMode === TOOL_SELECT"
          :aria-describedby="HINT_ID"
          @click="setToolMode(TOOL_SELECT)"
        >拖动/选点</button>
        <button
          type="button"
          class="editor-map__tool-btn"
          :class="{ 'is-active': toolMode === TOOL_INSERT }"
          :aria-pressed="toolMode === TOOL_INSERT"
          :aria-describedby="HINT_ID"
          :disabled="!!insertDisabledReason"
          :title="insertDisabledReason || '点击所选环的线段插入顶点'"
          @click="setToolMode(TOOL_INSERT)"
        >线段增点</button>
        <button
          type="button"
          class="editor-map__tool-btn"
          :aria-describedby="HINT_ID"
          :disabled="!!deleteDisabledReason"
          :title="deleteDisabledReason || '删除当前选中的顶点'"
          @click="deleteSelectedPoint"
        >删除所选点</button>
      </div>
      <p
        :id="HINT_ID"
        class="editor-map__hint"
        :class="{ 'is-error': feedbackType === 'error' }"
        role="status"
        aria-live="polite"
      >{{ editHint }}</p>
    </div>

    <div class="editor-map__stage">
      <div
        v-if="geometryOversized"
        class="editor-map__degraded"
        role="status"
        data-testid="editor-map-degraded"
      >
        <p>巨型几何已降级为只读查看</p>
        <span>
          几何包含 {{ geometryProbe.positionCount }} 个坐标点，超过在线编辑上限 {{ MAX_EDITABLE_POSITIONS }}；
          已跳过完整 SVG 路径与逐点统计，属性仍可只读查看，边界修改请前往原精度拓扑编辑器。
        </span>
      </div>
      <svg
        v-else-if="view"
        ref="svgRef"
        class="editor-map__svg"
        :viewBox="`0 0 ${VIEW_W} ${VIEW_H}`"
        role="img"
        :aria-label="`${featureName} 的边界预览${editable ? '与顶点编辑' : ''}`"
      >
        <rect class="map-paper" x="0" y="0" :width="VIEW_W" :height="VIEW_H" rx="12" />

        <g class="graticule" aria-hidden="true">
          <line
            v-for="line in graticule.lines"
            :key="line.key"
            :x1="line.x1"
            :y1="line.y1"
            :x2="line.x2"
            :y2="line.y2"
          />
          <text
            v-for="label in graticule.labels"
            :key="label.key"
            :x="label.x"
            :y="label.y"
            :text-anchor="label.anchor"
          >{{ label.text }}</text>
        </g>

        <g class="context-layer" aria-hidden="true">
          <path v-for="item in contextPaths" :key="item.key" :d="item.d" />
        </g>

        <g v-if="originalPath" class="original-layer" aria-hidden="true">
          <path :d="originalPath" />
        </g>

        <g class="current-layer">
          <path
            v-for="item in componentPaths"
            :key="item.index"
            :d="item.d"
            fill-rule="evenodd"
            :class="{
              'is-selected': !editable || item.index === componentIndex,
              'is-selectable': editable
            }"
            @click="handleComponentClick(item.index)"
          />
        </g>

        <g
          v-if="editable && toolMode === TOOL_INSERT && !insertDisabledReason && handleRing"
          class="edge-layer"
        >
          <line
            v-for="edge in ringEdges"
            :key="edge.key"
            class="ring-edge-hit"
            :x1="edge.a.x"
            :y1="edge.a.y"
            :x2="edge.b.x"
            :y2="edge.b.y"
            @click.stop="handleEdgeClick($event, edge)"
          />
        </g>

        <g v-if="editable && handleRing" class="handle-layer">
          <g
            v-for="point in handleRing.points"
            :key="point.key"
            class="vertex-handle"
            :class="{
              'is-active': activeKey === point.key,
              'is-selected': selectedKey === point.key,
              'is-disabled': !!dragBlockedReason
            }"
            role="slider"
            :aria-label="`顶点 ${point.key}，可拖动；点选后可按“删除所选点”`"
            :aria-valuetext="`${point.lon.toFixed(4)}, ${point.lat.toFixed(4)}`"
            :aria-disabled="dragBlockedReason ? 'true' : 'false'"
            @pointerdown="startDrag($event, handleRing, point)"
          >
            <circle class="vertex-handle__hit" :cx="point.x" :cy="point.y" r="12" />
            <circle
              class="vertex-handle__dot"
              :cx="point.x"
              :cy="point.y"
              :r="activeKey === point.key ? 5.4 : selectedKey === point.key ? 4.8 : 3.7"
            />
          </g>
        </g>

        <g class="compass" aria-hidden="true">
          <line x1="946" y1="82" x2="946" y2="44" />
          <path d="M946 36 L952 52 L946 48 L940 52 Z" />
          <text x="946" y="100" text-anchor="middle">N</text>
        </g>
      </svg>

      <div v-else class="editor-map__empty">
        <p>暂无可预览的边界几何</p>
        <span>请从左侧选择带有几何数据的要素，或确认数据服务已启动。</span>
      </div>

      <div v-if="feature" class="editor-map__chip">
        <span class="editor-map__chip-name">{{ featureName }}</span>
        <span v-if="featureCode" class="editor-map__chip-code">{{ featureCode }}</span>
        <span v-if="geometryOversized" class="editor-map__chip-badge">只读降级</span>
        <span v-else-if="editable" class="editor-map__chip-badge">完整几何 · 仅建议</span>
      </div>

      <div v-if="view" class="editor-map__legend">
        <template v-if="editable">
          <span class="legend-item"><i class="legend-swatch legend-swatch--original"></i>原始边界</span>
          <span class="legend-item"><i class="legend-swatch legend-swatch--edited"></i>修订建议</span>
          <span class="legend-item"><i class="legend-dot"></i>顶点（可拖动/点选）</span>
        </template>
        <template v-else>
          <span class="legend-item"><i class="legend-swatch legend-swatch--edited"></i>要素边界</span>
          <span class="legend-item"><i class="legend-swatch legend-swatch--context"></i>周边要素</span>
        </template>
      </div>

      <div v-if="activeCoord" class="editor-map__coords">
        顶点坐标 {{ activeCoord.lon.toFixed(4) }}°, {{ activeCoord.lat.toFixed(4) }}°
      </div>
    </div>
  </div>
</template>

<style scoped>
.editor-map {
  position: relative;
  border-radius: var(--radius-card);
  overflow: hidden;
  border: 1px solid var(--line);
  background: #f4f2ea;
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.65);
}

.editor-map.is-editable {
  border-color: rgba(8, 127, 120, 0.42);
  box-shadow: 0 0 0 3px rgba(8, 127, 120, 0.07);
}

.editor-map__tools {
  position: relative;
  z-index: 3;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 10px;
  padding: 9px 12px;
  background: rgba(250, 249, 245, 0.98);
  border-bottom: 1px solid rgba(20, 47, 64, 0.1);
}

.editor-map__tool-buttons {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.editor-map__tool-btn {
  min-height: 36px;
  padding: 0 12px;
  border: 1px solid rgba(20, 47, 64, 0.18);
  border-radius: var(--radius-control);
  background: #ffffff;
  color: var(--ink-soft);
  font-family: inherit;
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.2;
  cursor: pointer;
  touch-action: manipulation;
  transition: background 0.12s ease, border-color 0.12s ease, color 0.12s ease;
}

.editor-map__tool-btn:hover:not(:disabled) {
  border-color: var(--teal);
  color: var(--teal-deep);
}

.editor-map__tool-btn.is-active {
  background: rgba(8, 127, 120, 0.13);
  border-color: var(--teal);
  color: var(--teal-deep);
  box-shadow: inset 0 0 0 1px rgba(8, 127, 120, 0.2);
}

.editor-map__tool-btn:disabled {
  cursor: not-allowed;
  opacity: 0.46;
}

.editor-map__tool-btn:focus-visible {
  outline: 2px solid var(--teal);
  outline-offset: 2px;
}

.editor-map__hint {
  flex: 1 1 260px;
  min-width: 0;
  margin: 0;
  color: var(--ink-soft);
  font-size: 12px;
  line-height: 1.5;
}

.editor-map__hint.is-error {
  color: #a13c2f;
}

.editor-map__stage {
  position: relative;
  background: #f4f2ea;
}

.editor-map.is-inserting .editor-map__svg {
  cursor: crosshair;
}

.editor-map__svg {
  display: block;
  width: 100%;
  height: auto;
  aspect-ratio: 1000 / 620;
  touch-action: none;
  user-select: none;
}

.editor-map__svg text {
  font-family: var(--font-mono);
  font-size: 11px;
  fill: #7f9098;
  pointer-events: none;
}

.map-paper {
  fill: #f7f5ee;
}

.graticule line {
  stroke: rgba(20, 47, 64, 0.09);
  stroke-width: 1;
  stroke-dasharray: 2 5;
  pointer-events: none;
}

.context-layer path {
  fill: #e3ece9;
  fill-opacity: 0.72;
  stroke: #c4d4cf;
  stroke-width: 0.9;
  stroke-linejoin: round;
  pointer-events: none;
}

.original-layer path {
  fill: none;
  stroke: #758a94;
  stroke-width: 1.6;
  stroke-dasharray: 7 5;
  stroke-linejoin: round;
  pointer-events: none;
}

.current-layer path {
  fill: rgba(8, 127, 120, 0.15);
  stroke: var(--teal);
  stroke-width: 2.2;
  stroke-linejoin: round;
  vector-effect: non-scaling-stroke;
  pointer-events: none;
}

.editor-map.is-editable .current-layer path {
  fill: rgba(8, 127, 120, 0.2);
  stroke-width: 2.4;
}

.editor-map.is-editable .current-layer path.is-selectable {
  pointer-events: all;
  cursor: pointer;
}

.editor-map.is-editable .current-layer path:not(.is-selected) {
  fill: rgba(8, 127, 120, 0.07);
  stroke: rgba(8, 127, 120, 0.5);
  stroke-width: 1.4;
}

.editor-map.is-editable .current-layer path:not(.is-selected):hover {
  fill: rgba(8, 127, 120, 0.13);
  stroke: var(--teal);
}

.ring-edge-hit {
  fill: none;
  stroke: transparent;
  stroke-width: 28px;
  vector-effect: non-scaling-stroke;
  pointer-events: stroke;
  cursor: crosshair;
}

.ring-edge-hit:hover {
  stroke: rgba(8, 127, 120, 0.22);
  stroke-width: 10px;
}

.vertex-handle {
  cursor: grab;
  touch-action: none;
}

.editor-map.is-dragging .vertex-handle {
  cursor: grabbing;
}

.vertex-handle__hit {
  fill: transparent;
  pointer-events: all;
}

.vertex-handle__dot {
  fill: #ffffff;
  stroke: var(--teal);
  stroke-width: 2;
  pointer-events: none;
  filter: drop-shadow(0 1px 1.5px rgba(20, 47, 64, 0.28));
  transition: fill 0.12s ease, stroke 0.12s ease;
}

.vertex-handle:hover .vertex-handle__dot {
  fill: #e6f4f2;
}

.vertex-handle.is-selected .vertex-handle__dot {
  fill: #d9efec;
  stroke-width: 2.6;
}

.vertex-handle.is-active .vertex-handle__dot {
  fill: var(--teal);
  stroke: #ffffff;
  stroke-width: 2.2;
}

.vertex-handle.is-disabled {
  cursor: not-allowed;
}

.compass {
  pointer-events: none;
}

.compass line {
  stroke: var(--ink-soft);
  stroke-width: 1.4;
}

.compass path {
  fill: var(--ink-soft);
}

.compass text {
  font-family: var(--font-sans);
  font-size: 11px;
  font-weight: 600;
  fill: var(--ink-soft);
  letter-spacing: 0.08em;
}

.editor-map__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-height: 280px;
  aspect-ratio: 1000 / 620;
  padding: 24px;
  text-align: center;
  color: var(--ink-muted);
}

.editor-map__empty p {
  font-family: var(--font-serif);
  font-size: 17px;
  color: var(--ink-soft);
}

.editor-map__empty span {
  font-size: 13px;
}

.editor-map__degraded {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 280px;
  aspect-ratio: 1000 / 620;
  padding: 24px;
  text-align: center;
  background: #f7f3e9;
  color: var(--ink-muted);
}

.editor-map__degraded p {
  font-family: var(--font-serif);
  font-size: 17px;
  color: var(--ink-soft);
}

.editor-map__degraded span {
  max-width: 560px;
  font-size: 13px;
  line-height: 1.65;
  color: var(--ink-muted);
}

.editor-map__chip {
  position: absolute;
  top: 14px;
  left: 14px;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  max-width: calc(100% - 96px);
  padding: 6px 10px;
  border-radius: var(--radius-pill);
  background: rgba(250, 249, 245, 0.93);
  border: 1px solid rgba(20, 47, 64, 0.12);
  box-shadow: 0 2px 10px rgba(20, 47, 64, 0.08);
  backdrop-filter: blur(6px);
  font-size: 12px;
  line-height: 1.4;
  pointer-events: none;
}

.editor-map__chip-name {
  font-weight: 600;
  color: var(--ink);
}

.editor-map__chip-code {
  font-family: var(--font-mono);
  color: var(--ink-soft);
}

.editor-map__chip-badge {
  padding: 1px 7px;
  border-radius: var(--radius-pill);
  background: rgba(8, 127, 120, 0.12);
  color: var(--teal-deep);
  font-weight: 600;
}

.editor-map__legend {
  position: absolute;
  left: 14px;
  bottom: 14px;
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  max-width: calc(100% - 28px);
  padding: 6px 10px;
  border-radius: var(--radius-xs);
  background: rgba(250, 249, 245, 0.93);
  border: 1px solid rgba(20, 47, 64, 0.1);
  font-size: 11.5px;
  color: var(--ink-soft);
  pointer-events: none;
}

.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  white-space: nowrap;
}

.legend-swatch {
  display: inline-block;
  width: 16px;
  height: 10px;
  border-radius: var(--radius-xs);
}

.legend-swatch--edited {
  background: rgba(8, 127, 120, 0.2);
  border: 1.5px solid var(--teal);
}

.legend-swatch--original {
  background: transparent;
  border: 1.5px dashed #758a94;
}

.legend-swatch--context {
  background: #e3ece9;
  border: 1px solid #c4d4cf;
}

.legend-dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #ffffff;
  border: 2px solid var(--teal);
}

.editor-map__coords {
  position: absolute;
  right: 14px;
  bottom: 14px;
  padding: 5px 9px;
  border-radius: var(--radius-xs);
  background: rgba(20, 47, 64, 0.86);
  color: #f6f4ec;
  font-family: var(--font-mono);
  font-size: 11px;
  line-height: 1.4;
  pointer-events: none;
}

@media (max-width: 640px) {
  .editor-map__tools {
    gap: 7px;
    padding: 8px 10px;
  }

  .editor-map__tool-buttons {
    width: 100%;
    gap: 6px;
  }

  .editor-map__tool-btn {
    flex: 1 1 0;
    min-height: 44px;
    padding: 0 6px;
    font-size: 12px;
  }

  .editor-map__hint {
    flex-basis: 100%;
    font-size: 11.5px;
  }

  .editor-map__legend {
    gap: 8px;
    font-size: 10.5px;
  }

  .editor-map__coords {
    right: 10px;
    bottom: 52px;
  }
}
</style>
