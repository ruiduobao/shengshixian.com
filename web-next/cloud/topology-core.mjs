import { applyOperation, neighbors } from '../src/editor/topology.js'

const MAX_BYTES = 8 * 1024 * 1024
const MAX_FEATURES = 1024
const MAX_OPS = 100
const own = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key)
const object = value => value !== null && typeof value === 'object' && !Array.isArray(value)
const fail = message => { throw new Error(message) }
export class VersionConflictError extends Error {}
const size = value => {
  let text
  try { text = JSON.stringify(value) } catch { fail('数据格式无效') }
  if (typeof text !== 'string' || new TextEncoder().encode(text).length > MAX_BYTES) fail('数据体积超限')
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
// Bounding boxes only prune impossible pairs; topology.js decides actual adjacency.
const bounds = feature => {
  const box = [Infinity, Infinity, -Infinity, -Infinity]
  const visit = value => {
    if (!Array.isArray(value)) return
    if (typeof value[0] === 'number' && typeof value[1] === 'number') {
      box[0] = Math.min(box[0], value[0]); box[1] = Math.min(box[1], value[1])
      box[2] = Math.max(box[2], value[0]); box[3] = Math.max(box[3], value[1])
    } else for (const child of value) visit(child)
  }
  visit(feature.geometry?.coordinates)
  return box
}
const neighborLookup = features => {
  const boxes = features.map(bounds)
  const byId = new Map(features.map((f, i) => [f.properties.featureId, i]))
  const cache = new Map()
  return id => {
    if (cache.has(id)) return cache.get(id)
    const i = byId.get(id), a = boxes[i], source = features[i]
    const candidates = features.filter((f, j) => {
      const b = boxes[j]
      return i === j || (scope(source.properties, f.properties) && a[0] <= b[2] && b[0] <= a[2] && a[1] <= b[3] && b[1] <= a[3])
    })
    const result = neighbors(candidates, id).sort()
    cache.set(id, result)
    return result
  }
}
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b)
const scope = (a, b) => String(a.year) === String(b.year) && String(a.level) === String(b.level)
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
// Native and package builds may differ only in coordinate precision; this
// companion digest lets the shared attribute patch apply across both paths
// while still rejecting non-geometry baseline changes.
export async function featureIdentityHash(feature) {
  return sha256Of(canonical(baselineProjection(feature)))
}

export function replay({ features, selectedId, ops, versions }) {
  size({ features, selectedId, ops, versions })
  if (typeof selectedId !== 'string' || !selectedId || !Array.isArray(ops) || ops.length > MAX_OPS || !object(versions)) fail('请求格式无效')
  const original = copy(features)
  const initial = index(original)
  if (!initial.has(selectedId)) fail('选中要素不存在')
  for (const [id, version] of Object.entries(versions)) {
    if (!initial.has(id) || !Number.isSafeInteger(version) || version < 0) fail('要素版本无效')
    if (version !== versionOf(initial.get(id))) throw new VersionConflictError('要素版本冲突')
  }
  let current = copy(original)
  for (const op of ops) {
    if (!object(op) || !['move', 'insert', 'delete', 'split'].includes(op.type)) fail('操作类型无效')
    if (op.type === 'split') {
      const selected = current.find(f => f.properties.featureId === selectedId)
      if (typeof op.name !== 'string' || typeof op.code !== 'string' || !normalized(op.name) || !/^[0-9A-Za-z_-]{0,64}$/.test(op.code) || op.name.length > 256) fail('拆分名称或代码无效')
      if (current.some(f => scope(f.properties, selected.properties) && (normalized(f.properties.name) === normalized(op.name) || (op.code !== '' && normalized(f.properties.code) === normalized(op.code))))) fail('名称或代码重复')
    }
    current = applyOperation(current, selectedId, op)
    size(current)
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
  const beforeNeighbors = neighborLookup(original)
  const afterNeighbors = neighborLookup(current)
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
