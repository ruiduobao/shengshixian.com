import { splitFeature } from './splitFeature.js'
import { validateChange } from './validateChange.js'

const fail = (message) => { throw new Error(message) }
const isObject = (value) => value !== null && typeof value === 'object' && !Array.isArray(value)
const point = (p) => Array.isArray(p) && p.length === 2 && p.every(Number.isFinite)
const equal = (a, b) => a[0] === b[0] && a[1] === b[1]
const collinear = (a, b, c) => {
  const x = (b[0] - a[0]) * (c[1] - a[1])
  const y = (b[1] - a[1]) * (c[0] - a[0])
  // Only account for floating-point rounding; this is not a geographic snap tolerance.
  const error = Number.EPSILON * 8 * (Math.abs(x) + Math.abs(y) +
    (Math.abs(b[0] - a[0]) + Math.abs(c[0] - a[0])) * Math.max(Math.abs(a[1]), Math.abs(b[1]), Math.abs(c[1])) +
    (Math.abs(b[1] - a[1]) + Math.abs(c[1] - a[1])) * Math.max(Math.abs(a[0]), Math.abs(b[0]), Math.abs(c[0])))
  return Math.abs(x - y) <= error
}
const onSegment = (p, a, b) => collinear(a, b, p) &&
  p[0] >= Math.min(a[0], b[0]) && p[0] <= Math.max(a[0], b[0]) &&
  p[1] >= Math.min(a[1], b[1]) && p[1] <= Math.max(a[1], b[1])

// A single touching point is not a shared edge.
function overlap(a, b, c, d) {
  if (equal(a, b) || equal(c, d) || !collinear(a, b, c) || !collinear(a, b, d)) return false
  const axis = a[0] !== b[0] ? 0 : 1
  return Math.max(Math.min(a[axis], b[axis]), Math.min(c[axis], d[axis])) <
    Math.min(Math.max(a[axis], b[axis]), Math.max(c[axis], d[axis]))
}

function clone(value) {
  if (Array.isArray(value)) return value.map(clone)
  if (isObject(value)) return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, clone(item)]))
  return value
}

function rings(feature) {
  const geometry = feature && feature.geometry
  if (!geometry || !Array.isArray(geometry.coordinates)) fail('Invalid polygon geometry')
  const polygons = geometry.type === 'Polygon' ? [geometry.coordinates] :
    geometry.type === 'MultiPolygon' ? geometry.coordinates : null
  if (!polygons || !polygons.length) fail('Expected Polygon or MultiPolygon')
  const result = []
  for (const polygon of polygons) {
    if (!Array.isArray(polygon) || !polygon.length) fail('Invalid polygon')
    for (const ring of polygon) {
      if (!Array.isArray(ring) || ring.length < 4 || !ring.every(point) || !equal(ring[0], ring[ring.length - 1])) fail('Invalid ring')
      for (let i = 0; i < ring.length - 1; i++) if (equal(ring[i], ring[i + 1])) fail('Invalid zero-length edge')
      result.push(ring)
    }
  }
  return result
}

function inspect(features, id) {
  if (!Array.isArray(features) || typeof id !== 'string' || !id) fail('Invalid features or selected id')
  const ids = new Set()
  let selected
  for (const feature of features) {
    const p = feature && feature.properties
    if (!feature || feature.type !== 'Feature' || !isObject(p) || typeof p.featureId !== 'string' || !p.featureId || ids.has(p.featureId)) fail('Invalid or duplicate feature id')
    ids.add(p.featureId)
    if (p.featureId === id) selected = feature
  }
  if (!selected) fail('Selected feature not found')
  const p = selected.properties
  if (p.year == null || p.year === '' || p.level == null || p.level === '' || !['string', 'number'].includes(typeof p.year) || !['string', 'number'].includes(typeof p.level) || (typeof p.year === 'number' && !Number.isFinite(p.year)) || (typeof p.level === 'number' && !Number.isFinite(p.level))) fail('Selected feature has no valid year or level')
  const scoped = features.filter((feature) => String(feature.properties.year) === String(p.year) && String(feature.properties.level) === String(p.level))
  for (const feature of scoped) rings(feature)
  return { selected, scoped, ids }
}

function edges(feature) {
  const result = []
  for (const ring of rings(feature)) for (let i = 0; i < ring.length - 1; i++) result.push([ring[i], ring[i + 1]])
  return result
}

// Require complete coverage, including when the neighbor uses several segments.
function covered(a, b, otherEdges) {
  const axis = a[0] !== b[0] ? 0 : 1
  const lo = Math.min(a[axis], b[axis]), hi = Math.max(a[axis], b[axis])
  const intervals = otherEdges.filter(([c, d]) => overlap(a, b, c, d))
    .map(([c, d]) => [Math.max(lo, Math.min(c[axis], d[axis])), Math.min(hi, Math.max(c[axis], d[axis]))])
    .sort((x, y) => x[0] - y[0])
  let end = lo
  for (const [start, stop] of intervals) {
    if (start > end) return false
    end = Math.max(end, stop)
    if (end >= hi) return true
  }
  return false
}

function requireShared(scoped, selected, op) {
  const all = scoped.map((feature) => ({ feature, edges: edges(feature) }))
  if (op.type === 'insert') {
    const others = all.filter((item) => item.feature !== selected).flatMap((item) => item.edges)
    if (!covered(op.edge[0], op.edge[1], others)) fail('无法插点：该边未被当前图层同年同级的邻面完整共享，可能是外缘、跨省边界或简化后边界不重合。')
    return
  }
  // Check every incident branch on every affected feature, including T-junctions.
  for (const item of all) {
    const incident = item.edges.filter(([a, b]) => onSegment(op.from, a, b))
    if (!incident.length) continue
    const others = all.filter((other) => other !== item).flatMap((other) => other.edges)
    for (const [a, b] of incident) {
      for (const endpoint of [a, b]) {
        if (!equal(endpoint, op.from) && !covered(op.from, endpoint, others)) {
          fail('无法编辑该节点：相连边未被当前图层同年同级的邻面完整共享，可能是外缘、跨省边界或简化后边界不重合。')
        }
      }
    }
  }
}

export function neighbors(features, id) {
  const { selected, scoped } = inspect(features, id)
  const selectedEdges = edges(selected)
  return scoped.filter((feature) => feature !== selected && edges(feature).some(([c, d]) => selectedEdges.some(([a, b]) => overlap(a, b, c, d))))
    .map((feature) => feature.properties.featureId)
}

function checkOperation(op) {
  if (!isObject(op) || typeof op.type !== 'string') fail('Invalid operation')
  const fields = {
    move: ['type', 'from', 'to'], insert: ['type', 'edge', 'point'],
    delete: ['type', 'from'], split: ['type', 'line', 'name', 'code', 'newId']
  }[op.type]
  if (!fields || Object.keys(op).length !== fields.length || fields.some((field) => !Object.prototype.hasOwnProperty.call(op, field))) fail('Invalid operation fields')
  if ((op.type === 'move' || op.type === 'delete') && !point(op.from)) fail('Invalid node')
  if (op.type === 'move' && (!point(op.to) || equal(op.from, op.to))) fail('Invalid destination')
  if (op.type === 'insert' && (!Array.isArray(op.edge) || op.edge.length !== 2 || !op.edge.every(point) || equal(op.edge[0], op.edge[1]) || !point(op.point) || !onSegment(op.point, op.edge[0], op.edge[1]) || equal(op.point, op.edge[0]) || equal(op.point, op.edge[1]))) fail('Invalid insertion')
  if (op.type === 'split' && (typeof op.name !== 'string' || !op.name.trim() || typeof op.code !== 'string' || !/^[0-9A-Za-z_-]{0,64}$/.test(op.code) || typeof op.newId !== 'string' || !/^new:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(op.newId))) fail('Invalid split fields')
}

export function applyOperation(features, selectedId, op) {
  checkOperation(op)
  const { selected, scoped, ids } = inspect(features, selectedId)
  const selectedRings = rings(selected)
  if (op.type === 'move' || op.type === 'delete') {
    if (!selectedRings.some((ring) => ring.slice(0, -1).some((p) => equal(p, op.from)))) fail('Node is not on selected feature')
  }
  if (op.type === 'insert' && !edges(selected).some(([a, b]) => (equal(a, op.edge[0]) && equal(b, op.edge[1])) || (equal(a, op.edge[1]) && equal(b, op.edge[0])))) fail('Edge is not on selected feature')
  if (op.type === 'split' && ids.has(op.newId)) fail('New id already exists')
  if (op.type !== 'split') requireShared(scoped, selected, op)

  let next = clone(features)
  if (op.type === 'split') {
    const index = features.indexOf(selected)
    const parts = splitFeature(clone(selected), clone(op))
    if (!Array.isArray(parts) || parts.length !== 2 || parts.some((f) => !f || f.type !== 'Feature' || !isObject(f.properties)) || parts[0].properties.featureId !== selectedId || parts[1].properties.featureId !== op.newId) fail('Invalid split result')
    for (const f of parts) {
      if (String(f.properties.year) !== String(selected.properties.year) || String(f.properties.level) !== String(selected.properties.level)) fail('Split changed scope')
      rings(f)
    }
    next.splice(index, 1, ...clone(parts))
  } else {
    const scopeIds = new Set(scoped.map((f) => f.properties.featureId))
    const incidentEdges = op.type === 'move' ? edges(selected).filter(([a, b]) => equal(a, op.from) || equal(b, op.from)) : []
    for (const feature of next) {
      if (!scopeIds.has(feature.properties.featureId)) continue
      for (const ring of rings(feature)) {
        const original = ring.slice(0, -1)
        const updated = []
        for (let i = 0; i < original.length; i++) {
          const a = original[i], b = original[(i + 1) % original.length]
          const matches = (op.type === 'move' || op.type === 'delete') && equal(a, op.from)
          if (!matches || op.type === 'move') updated.push(matches ? clone(op.to) : a)
          if (op.type === 'move' && !equal(a, op.from) && !equal(b, op.from) && onSegment(op.from, a, b) && incidentEdges.some(([c, d]) => overlap(a, b, c, d))) updated.push(clone(op.to))
          if (op.type === 'insert' && overlap(a, b, op.edge[0], op.edge[1]) && onSegment(op.point, a, b) && !equal(op.point, a) && !equal(op.point, b)) updated.push(clone(op.point))
        }
        if (updated.length < 3) fail('Operation would collapse a ring')
        updated.push(clone(updated[0]))
        ring.splice(0, ring.length, ...updated)
      }
    }
  }
  validateChange(clone(features), clone(next), selectedId, clone(op))
  return next
}
