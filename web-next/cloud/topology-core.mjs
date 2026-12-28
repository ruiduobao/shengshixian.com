import { splitFeature } from '../src/editor/splitFeature.js'
import { validateChange } from '../src/editor/validateChange.js'

const MAX_BYTES = 8 * 1024 * 1024
const MAX_FEATURES = 1024
const MAX_OPS = 100
const own = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key)
const object = value => value !== null && typeof value === 'object' && !Array.isArray(value)
const fail = message => { throw new Error(message) }
export class VersionConflictError extends Error {}
const encoder = new TextEncoder()
const size = value => {
  let text
  try { text = JSON.stringify(value) } catch { fail('数据格式无效') }
  if (typeof text !== 'string' || encoder.encode(text).length > MAX_BYTES) fail('数据体积超限')
  return text
}
const copy = value => JSON.parse(size(value))
const versionOf = feature => {
  const value = feature.properties.version ?? 0
  if (!Number.isSafeInteger(value) || value < 0 || value >= Number.MAX_SAFE_INTEGER) fail('要素版本无效')
  return value
}
const index = features => {
  if (!Array.isArray(features) || features.length > MAX_FEATURES) fail('要素数量超限或格式无效')
  const result = new Map()
  for (const f of features) {
    if (!object(f) || f.type !== 'Feature' || !object(f.properties) || typeof f.properties.featureId !== 'string' || !f.properties.featureId || f.properties.featureId.length > 256 || result.has(f.properties.featureId)) fail('要素 ID 无效或重复')
    versionOf(f)
    result.set(f.properties.featureId, f)
  }
  return result
}

// ---- topology helpers (identical semantics to src/editor/topology.js) ----
const point = p => Array.isArray(p) && p.length === 2 && p.every(Number.isFinite)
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
const overlap = (a, b, c, d) => {
  if (equal(a, b) || equal(c, d) || !collinear(a, b, c) || !collinear(a, b, d)) return false
  const axis = a[0] !== b[0] ? 0 : 1
  return Math.max(Math.min(a[axis], b[axis]), Math.min(c[axis], d[axis])) <
    Math.min(Math.max(a[axis], b[axis]), Math.max(c[axis], d[axis]))
}
function clone(value) {
  if (Array.isArray(value)) return value.map(clone)
  if (object(value)) return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, clone(item)]))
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
// Per-replay pure cache keyed by feature object identity. The fast operation
// path never mutates an existing feature object: touched features are cloned
// before editing, so cached derived topology data cannot go stale.
function createPrepare() {
  const ringsCache = new WeakMap()
  const edgesCache = new WeakMap()
  const boxCache = new WeakMap()
  const gridCache = new WeakMap()
  const sizeCache = new WeakMap()
  const bytesOf = feature => {
    if (feature && typeof feature === 'object') {
      const hit = sizeCache.get(feature)
      if (hit !== undefined) return hit
    }
    let text
    try { text = JSON.stringify(feature) } catch { fail('数据格式无效') }
    if (typeof text !== 'string') fail('数据格式无效')
    const bytes = encoder.encode(text).length
    if (feature && typeof feature === 'object') sizeCache.set(feature, bytes)
    return bytes
  }
  const collectionBytes = features => {
    let bytes = 2
    for (let i = 0; i < features.length; i++) {
      if (i) bytes += 1
      bytes += bytesOf(features[i])
      if (bytes > MAX_BYTES) fail('数据体积超限')
    }
    return bytes
  }
  const ringsOf = feature => {
    if (feature && typeof feature === 'object') {
      const hit = ringsCache.get(feature)
      if (hit) return hit
    }
    const value = rings(feature)
    if (feature && typeof feature === 'object') ringsCache.set(feature, value)
    return value
  }
  const edgesOf = feature => {
    if (feature && typeof feature === 'object') {
      const hit = edgesCache.get(feature)
      if (hit) return hit
    }
    const value = []
    for (const ring of ringsOf(feature)) for (let i = 0; i < ring.length - 1; i++) value.push([ring[i], ring[i + 1]])
    if (feature && typeof feature === 'object') edgesCache.set(feature, value)
    return value
  }
  const boxOf = feature => {
    if (feature && typeof feature === 'object') {
      const hit = boxCache.get(feature)
      if (hit) return hit
    }
    const box = [Infinity, Infinity, -Infinity, -Infinity]
    const visit = value => {
      if (!Array.isArray(value)) return
      if (typeof value[0] === 'number' && typeof value[1] === 'number') {
        box[0] = Math.min(box[0], value[0]); box[1] = Math.min(box[1], value[1])
        box[2] = Math.max(box[2], value[0]); box[3] = Math.max(box[3], value[1])
      } else for (const child of value) visit(child)
    }
    visit(feature?.geometry?.coordinates)
    if (feature && typeof feature === 'object') boxCache.set(feature, box)
    return box
  }
  const GRID = 64
  const gridOf = feature => {
    if (feature && typeof feature === 'object') {
      const hit = gridCache.get(feature)
      if (hit) return hit
    }
    const edges = edgesOf(feature)
    const box = boxOf(feature)
    const cellX = (box[2] - box[0]) / GRID || 1
    const cellY = (box[3] - box[1]) / GRID || 1
    const cells = new Map()
    const oversized = []
    const cellRange = (edge) => {
      const [ax, ay] = edge[0], [bx, by] = edge[1]
      const x0 = Math.max(0, Math.min(GRID - 1, Math.floor((Math.min(ax, bx) - box[0]) / cellX)))
      const x1 = Math.max(0, Math.min(GRID - 1, Math.floor((Math.max(ax, bx) - box[0]) / cellX)))
      const y0 = Math.max(0, Math.min(GRID - 1, Math.floor((Math.min(ay, by) - box[1]) / cellY)))
      const y1 = Math.max(0, Math.min(GRID - 1, Math.floor((Math.max(ay, by) - box[1]) / cellY)))
      return [x0, y0, x1, y1]
    }
    for (let index = 0; index < edges.length; index++) {
      const [x0, y0, x1, y1] = cellRange(edges[index])
      if ((x1 - x0 + 1) * (y1 - y0 + 1) > 256) { oversized.push(index); continue }
      for (let y = y0; y <= y1; y++) for (let x = x0; x <= x1; x++) {
        const key = y * GRID + x
        const bucket = cells.get(key)
        if (bucket) bucket.push(index); else cells.set(key, [index])
      }
    }
    const grid = { edges, cellX, cellY, originX: box[0], originY: box[1], cells, oversized, seen: new Int32Array(edges.length), stamp: 0 }
    if (feature && typeof feature === 'object') gridCache.set(feature, grid)
    return grid
  }
  // True when any edge in `edges` overlaps an edge of `feature` exactly as
  // topology.js overlap() defines. Grid cells only prune pairs; overlap() is
  // still authoritative, so no shared boundary can be missed.
  const sharesEdgeWith = (feature, edges) => {
    const grid = gridOf(feature)
    const stamps = grid.seen
    const test = (edge, index) => {
      const [a, b] = grid.edges[index]
      return overlap(a, b, edge[0], edge[1])
    }
    for (const edge of edges) {
      const [ax, ay] = edge[0], [bx, by] = edge[1]
      const x0 = Math.max(0, Math.min(GRID - 1, Math.floor((Math.min(ax, bx) - grid.originX) / grid.cellX)))
      const x1 = Math.max(0, Math.min(GRID - 1, Math.floor((Math.max(ax, bx) - grid.originX) / grid.cellX)))
      const y0 = Math.max(0, Math.min(GRID - 1, Math.floor((Math.min(ay, by) - grid.originY) / grid.cellY)))
      const y1 = Math.max(0, Math.min(GRID - 1, Math.floor((Math.max(ay, by) - grid.originY) / grid.cellY)))
      if ((x1 - x0 + 1) * (y1 - y0 + 1) > 256) {
        for (let index = 0; index < grid.edges.length; index++) if (test(edge, index)) return true
        continue
      }
      grid.stamp = (grid.stamp + 1) | 0
      if (grid.stamp <= 0) { grid.seen.fill(0); grid.stamp = 1 }
      const stamp = grid.stamp
      for (let y = y0; y <= y1; y++) for (let x = x0; x <= x1; x++) {
        const bucket = grid.cells.get(y * GRID + x)
        if (!bucket) continue
        for (const index of bucket) {
          if (stamps[index] === stamp) continue
          stamps[index] = stamp
          if (test(edge, index)) return true
        }
      }
      for (const index of grid.oversized) {
        if (stamps[index] === stamp) continue
        stamps[index] = stamp
        if (test(edge, index)) return true
      }
    }
    return false
  }
  return { rings: ringsOf, edges: edgesOf, bounds: boxOf, sharesEdgeWith, collectionBytes }
}

function inspect(features, id, prep) {
  if (!Array.isArray(features) || typeof id !== 'string' || !id) fail('Invalid features or selected id')
  const ids = new Set()
  let selected
  for (const feature of features) {
    const p = feature && feature.properties
    if (!feature || feature.type !== 'Feature' || !object(p) || typeof p.featureId !== 'string' || !p.featureId || ids.has(p.featureId)) fail('Invalid or duplicate feature id')
    ids.add(p.featureId)
    if (p.featureId === id) selected = feature
  }
  if (!selected) fail('Selected feature not found')
  const p = selected.properties
  if (p.year == null || p.year === '' || p.level == null || p.level === '' || !['string', 'number'].includes(typeof p.year) || !['string', 'number'].includes(typeof p.level) || (typeof p.year === 'number' && !Number.isFinite(p.year)) || (typeof p.level === 'number' && !Number.isFinite(p.level))) fail('Selected feature has no valid year or level')
  const scoped = features.filter((feature) => String(feature.properties.year) === String(p.year) && String(feature.properties.level) === String(p.level))
  for (const feature of scoped) prep.rings(feature)
  return { selected, scoped, ids }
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

function requireShared(scoped, selected, op, prep) {
  const all = scoped.map((feature) => ({ feature, edges: prep.edges(feature) }))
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

function checkOperation(op) {
  if (!object(op) || typeof op.type !== 'string') fail('Invalid operation')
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

function changesFeature(feature, op, incidentEdges, prep) {
  for (const ring of prep.rings(feature)) {
    const original = ring.slice(0, -1)
    for (let i = 0; i < original.length; i++) {
      const a = original[i], b = original[(i + 1) % original.length]
      if ((op.type === 'move' || op.type === 'delete') && equal(a, op.from)) return true
      if (op.type === 'move' && !equal(a, op.from) && !equal(b, op.from) && onSegment(op.from, a, b)
        && incidentEdges.some(([c, d]) => overlap(a, b, c, d))) return true
      if (op.type === 'insert' && overlap(a, b, op.edge[0], op.edge[1]) && onSegment(op.point, a, b)
        && !equal(op.point, a) && !equal(op.point, b)) return true
    }
  }
  return false
}

function mutateFeature(feature, op, incidentEdges, prep) {
  const target = clone(feature)
  for (const ring of prep.rings(target)) {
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
  return target
}

// Equivalent to src/editor/topology.js applyOperation, but only clones the
// features actually touched by the op (instead of deep-cloning the whole layer
// three times per op) and reuses validated ring/edge topology across ops.
function applyOperation(features, selectedId, op, prep) {
  checkOperation(op)
  const { selected, scoped, ids } = inspect(features, selectedId, prep)
  const selectedRings = prep.rings(selected)
  if (op.type === 'move' || op.type === 'delete') {
    if (!selectedRings.some((ring) => ring.slice(0, -1).some((p) => equal(p, op.from)))) fail('Node is not on selected feature')
  }
  if (op.type === 'insert' && !prep.edges(selected).some(([a, b]) => (equal(a, op.edge[0]) && equal(b, op.edge[1])) || (equal(a, op.edge[1]) && equal(b, op.edge[0])))) fail('Edge is not on selected feature')
  if (op.type === 'split' && ids.has(op.newId)) fail('New id already exists')
  if (op.type !== 'split') requireShared(scoped, selected, op, prep)

  let next
  if (op.type === 'split') {
    const position = features.indexOf(selected)
    const parts = splitFeature(clone(selected), clone(op))
    if (!Array.isArray(parts) || parts.length !== 2 || parts.some((f) => !f || f.type !== 'Feature' || !object(f.properties)) || parts[0].properties.featureId !== selectedId || parts[1].properties.featureId !== op.newId) fail('Invalid split result')
    for (const f of parts) {
      if (String(f.properties.year) !== String(selected.properties.year) || String(f.properties.level) !== String(selected.properties.level)) fail('Split changed scope')
      rings(f)
    }
    next = features.slice()
    next.splice(position, 1, ...parts)
  } else {
    const scopeIds = new Set(scoped.map((f) => f.properties.featureId))
    const incidentEdges = op.type === 'move' ? prep.edges(selected).filter(([a, b]) => equal(a, op.from) || equal(b, op.from)) : []
    next = null
    for (let position = 0; position < features.length; position++) {
      const feature = features[position]
      if (!scopeIds.has(feature.properties.featureId)) continue
      if (!changesFeature(feature, op, incidentEdges, prep)) continue
      if (!next) next = features.slice()
      next[position] = mutateFeature(feature, op, incidentEdges, prep)
    }
    if (!next) next = features.slice()
  }
  validateChange(features, next, selectedId, clone(op))
  return next
}

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b)
const scope = (a, b) => String(a.year) === String(b.year) && String(a.level) === String(b.level)

// Bounding boxes only prune impossible pairs; the shared-edge overlap test
// below is the same one used by src/editor/topology.js neighbors().
function neighborLookup(features, prep) {
  const boxes = features.map((feature) => prep.bounds(feature))
  const byId = new Map(features.map((f, i) => [f.properties.featureId, i]))
  const cache = new Map()
  return id => {
    if (cache.has(id)) return cache.get(id)
    const i = byId.get(id), a = boxes[i], source = features[i]
    const p = source && source.properties
    if (!object(p) || p.year == null || p.year === '' || p.level == null || p.level === '' || !['string', 'number'].includes(typeof p.year) || !['string', 'number'].includes(typeof p.level) || (typeof p.year === 'number' && !Number.isFinite(p.year)) || (typeof p.level === 'number' && !Number.isFinite(p.level))) fail('Selected feature has no valid year or level')
    const selectedEdges = prep.edges(source)
    const result = []
    for (let j = 0; j < features.length; j++) {
      if (j === i) continue
      const other = features[j], b = boxes[j]
      if (!(scope(source.properties, other.properties) && a[0] <= b[2] && b[0] <= a[2] && a[1] <= b[3] && b[1] <= a[3])) continue
      if (prep.sharesEdgeWith(source, prep.edges(other))) result.push(other.properties.featureId)
    }
    result.sort()
    cache.set(id, result)
    return result
  }
}

const normalized = value => typeof value === 'string' ? value.trim().normalize('NFKC').toLocaleLowerCase('en-US') : value == null ? '' : String(value).trim().normalize('NFKC').toLocaleLowerCase('en-US')

const BASELINE_FIELDS = ['featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind']
const canonical = value => {
  if (Array.isArray(value)) return `[${value.map(canonical).join(',')}]`
  if (object(value)) {
    const keys = Object.keys(value).filter(key => value[key] !== undefined).sort()
    return `{${keys.map(key => `${JSON.stringify(key)}:${canonical(value[key])}`).join(',')}}`
  }
  if (typeof value === 'number' && !Number.isFinite(value)) return 'null'
  return JSON.stringify(value === undefined ? null : value)
}
function baselineProjection(feature) {
  const fp = object(feature?.properties) ? feature.properties : {}
  const properties = {}
  for (const field of BASELINE_FIELDS) {
    if (own(fp, field) && fp[field] !== undefined) properties[field] = fp[field]
  }
  return { type: 'Feature', featureId: String(fp.featureId ?? feature?.id ?? ''), properties }
}
const sha256Of = async text => Array.from(
  new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))),
  b => b.toString(16).padStart(2, '0'),
).join('')
// Full immutable public baseline digest, including geometry. Used by attribute
// review proposals to bind a small D1 patch to the exact original-precision
// native feature selected at submission.
export async function featureBaselineHash(feature) {
  const projection = baselineProjection(feature)
  return sha256Of(canonical({ ...projection, geometry: feature?.geometry ?? null }))
}
// Precision-independent public identity/public-attribute digest (same
// year/level/province/featureId and public attributes, geometry excluded).
export async function featureIdentityHash(feature) {
  return sha256Of(canonical(baselineProjection(feature)))
}

export function replay({ features, selectedId, ops, versions }) {
  let requestText = size({ features, selectedId, ops, versions })
  if (typeof selectedId !== 'string' || !selectedId || !Array.isArray(ops) || ops.length > MAX_OPS || !object(versions)) fail('请求格式无效')
  // One serialize+parse replaces the previous separate size(features)+copy(features)
  // serializations; returned values are the same JSON-normalized copy.
  const original = JSON.parse(requestText).features
  requestText = null
  const initial = index(original)
  if (!initial.has(selectedId)) fail('选中要素不存在')
  for (const [id, version] of Object.entries(versions)) {
    if (!initial.has(id) || !Number.isSafeInteger(version) || version < 0) fail('要素版本无效')
    if (version !== versionOf(initial.get(id))) throw new VersionConflictError('要素版本冲突')
  }
  const prep = createPrepare()
  let current = original
  for (const op of ops) {
    if (!object(op) || !['move', 'insert', 'delete', 'split'].includes(op.type)) fail('操作类型无效')
    if (op.type === 'split') {
      const selected = current.find(f => f.properties.featureId === selectedId)
      if (typeof op.name !== 'string' || typeof op.code !== 'string' || !normalized(op.name) || !/^[0-9A-Za-z_-]{0,64}$/.test(op.code) || op.name.length > 256) fail('拆分名称或代码无效')
      if (current.some(f => scope(f.properties, selected.properties) && (normalized(f.properties.name) === normalized(op.name) || (op.code !== '' && normalized(f.properties.code) === normalized(op.code))))) fail('名称或代码重复')
    }
    current = applyOperation(current, selectedId, op, prep)
    // Same exact JSON byte budget as size(current) but only re-serializes
    // features created/changed by this op (unchanged features share objects).
    prep.collectionBytes(current)
    index(current)
  }
  const final = index(current)
  const affected = new Set()
  for (const [id, feature] of initial) {
    if (!final.has(id)) fail('原要素被删除')
    const after = final.get(id)
    if (!same(feature.properties, after.properties)) fail('原要素属性被篡改')
    if (!same(feature, after)) affected.add(id)
  }
  for (const id of final.keys()) if (!initial.has(id)) affected.add(id)
  const beforeNeighbors = neighborLookup(original, prep)
  const afterNeighbors = neighborLookup(current, prep)
  // Only changed geometries can change an adjacency. Symmetry identifies the
  // unchanged features whose neighbor lists also changed.
  for (const id of [...affected]) {
    const before = new Set(initial.has(id) ? beforeNeighbors(id) : [])
    const after = new Set(afterNeighbors(id))
    for (const other of before) if (!after.has(other)) affected.add(other)
    for (const other of after) if (!before.has(other)) affected.add(other)
  }
  const changes = []
  for (const id of affected) {
    const before = initial.get(id) ?? null
    const oldVersion = before ? versionOf(before) : 0
    if (before && (!own(versions, id) || versions[id] !== oldVersion)) throw new VersionConflictError('缺少受影响要素版本或版本冲突')
    const after = copy(final.get(id))
    after.properties.version = oldVersion + 1
    changes.push({ id, before, after, version: oldVersion })
  }
  return { changes, neighbors: Object.fromEntries([...affected].map(id => [id, afterNeighbors(id)])) }
}
