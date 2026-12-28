// Portable regression tests for large-province shared-boundary replay.
// Run from a full web-next checkout: node --test cloud/test-topology-large-replay.mjs
// From the isolated candidate tree, point CTAMAP_BASELINE_WEB_NEXT at web-next.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { existsSync, readFileSync } from 'node:fs'
import { registerHooks } from 'node:module'
import { fileURLToPath, pathToFileURL } from 'node:url'
import path from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { createHash } from 'node:crypto'

const cloudDir = path.dirname(fileURLToPath(import.meta.url))
const candidateCloud = pathToFileURL(cloudDir + path.sep).href
const baselineRoot = process.env.CTAMAP_BASELINE_WEB_NEXT
  ? path.resolve(process.env.CTAMAP_BASELINE_WEB_NEXT.replace(/\\/g, '/'))
  : null

// In the isolated candidate tree, sibling modules and src/editor live in the
// baseline checkout. In a full repository checkout no hook is installed.
if (!existsSync(new URL('../src/editor/splitFeature.js', import.meta.url)) && baselineRoot) {
  registerHooks({
    resolve(specifier, context, nextResolve) {
      if (context.parentURL && context.parentURL.startsWith(candidateCloud)) {
        if (specifier.startsWith('../src/')) {
          const target = path.join(baselineRoot, 'src', specifier.slice('../src/'.length))
          if (existsSync(target)) return { url: pathToFileURL(target).href, shortCircuit: true }
        }
        if (specifier.startsWith('./')) {
          const local = path.join(path.dirname(fileURLToPath(context.parentURL.split('?')[0])), specifier)
          if (!existsSync(local)) {
            const fallback = path.join(baselineRoot, 'cloud', specifier.slice(2))
            if (existsSync(fallback)) return { url: pathToFileURL(fallback).href, shortCircuit: true }
          }
        }
      }
      return nextResolve(specifier, context)
    },
  })
}

const core = await import('./topology-core.mjs')
const baselineCore = baselineRoot
  ? await import(pathToFileURL(path.join(baselineRoot, 'cloud', 'topology-core.mjs')).href)
  : null

const round = value => Number(value.toFixed(8))
function makeFeature(id, ring, { year = 1950, level = 'county', provinceCode = '110000', code = id } = {}) {
  return {
    type: 'Feature',
    properties: {
      featureId: id, code, name: id, level, provinceCode, provinceName: '测试省',
      year, kind: '县',
    },
    geometry: { type: 'Polygon', coordinates: [ring] },
  }
}

// Grid of adjacent counties whose shared edges carry exact shared vertices
// (steps must be a power of two so reverse traversal keeps identical floats).
function gridProvince(rows, cols, steps = 8, baseX = 100, baseY = 30) {
  const step = 1 / steps
  const features = []
  for (let r = 0; r < rows; r++) {
    for (let c = 0; c < cols; c++) {
      const x0 = baseX + c, y0 = baseY + r, x1 = x0 + 1, y1 = y0 + 1
      const ring = []
      for (let k = 0; k < steps; k++) ring.push([round(x0 + k * step), y0])
      for (let k = 0; k < steps; k++) ring.push([x1, round(y0 + k * step)])
      for (let k = 0; k < steps; k++) ring.push([round(x1 - k * step), y1])
      for (let k = 0; k < steps; k++) ring.push([x0, round(y1 - k * step)])
      ring.push(ring[0])
      features.push(makeFeature(`grid:${r}:${c}`, ring, { code: String(110000 + r * 100 + c) }))
    }
  }
  return features
}

const hasPoint = (feature, p) => {
  const rings = feature.geometry.type === 'Polygon' ? feature.geometry.coordinates : feature.geometry.coordinates.flat()
  return rings.some(ring => ring.some(q => q[0] === p[0] && q[1] === p[1]))
}
const versionsOf = features => Object.fromEntries(features.map(f => [f.properties.featureId, 0]))

test('large shared-boundary multi-op replay preserves versions, scope and neighbors', () => {
  const steps = 16
  const rows = 7, cols = 7
  const features = gridProvince(rows, cols, steps)
  const selectedId = 'grid:3:3'
  const step = 1 / steps
  const x0 = 100 + 3, y0 = 30 + 3, x1 = x0 + 1, y1 = y0 + 1
  const ops = []
  // 12 distinct shared nodes on all four sides of the selected interior unit.
  for (let k = 1; k <= 3; k++) {
    ops.push({ type: 'move', from: [x1, round(y0 + k * step)], to: [round(x1 + 1e-5), round(y0 + k * step)] })
    ops.push({ type: 'move', from: [x0, round(y0 + k * step)], to: [round(x0 - 1e-5), round(y0 + k * step)] })
    ops.push({ type: 'move', from: [round(x0 + k * step), y1], to: [round(x0 + k * step), round(y1 + 1e-5)] })
    ops.push({ type: 'move', from: [round(x0 + k * step), y0], to: [round(x0 + k * step), round(y0 - 1e-5)] })
  }
  const input = JSON.parse(JSON.stringify(features))
  const inputText = JSON.stringify(input)
  const result = core.replay({ features, selectedId, ops, versions: versionsOf(features) })
  // Input snapshot must never be mutated by replay.
  assert.equal(JSON.stringify(features), inputText)
  assert.deepEqual(result.changes.map(c => c.id).sort(), ['grid:2:3', 'grid:3:2', 'grid:3:3', 'grid:3:4', 'grid:4:3'])
  for (const change of result.changes) {
    assert.equal(change.version, 0)
    assert.equal(change.before.properties.version ?? 0, 0)
    assert.equal(change.after.properties.version, 1)
    assert.equal(change.after.properties.featureId, change.id)
    assert.equal(change.before.geometry.coordinates[0].length, change.after.geometry.coordinates[0].length)
  }
  const afterById = new Map(result.changes.map(c => [c.id, c.after]))
  const selected = afterById.get(selectedId)
  for (const op of ops) {
    assert.equal(hasPoint(selected, op.from), false)
    assert.equal(hasPoint(selected, op.to), true)
  }
  for (const neighbor of ['grid:3:2', 'grid:3:4', 'grid:2:3', 'grid:4:3']) {
    assert.ok(afterById.has(neighbor), neighbor)
    assert.deepEqual(result.neighbors[selectedId].includes(neighbor), true)
    assert.deepEqual(result.neighbors[neighbor].includes(selectedId), true)
  }
  // Every untouched feature stays byte-identical and is not reported.
  const changedIds = new Set(result.changes.map(c => c.id))
  for (const feature of input) {
    if (!changedIds.has(feature.properties.featureId)) {
      assert.equal(JSON.stringify(feature), JSON.stringify(features.find(f => f.properties.featureId === feature.properties.featureId)))
    }
  }
})

test('diagonal and multi-segment shared edges match neighbors, point contact excluded', () => {
  const feature = (id, ring) => makeFeature(id, ring, { code: id })
  const features = [
    feature('diag-a', [[0, 0], [3, 0], [0, 3], [0, 0]]),
    feature('diag-b', [[3, 0], [3, 3], [0, 3], [1.5, 1.5], [3, 0]]),
    feature('touch-c', [[3, 0], [4, -1], [4, -2], [3, -2], [3, 0]]),
  ]
  const result = core.replay({
    features,
    selectedId: 'diag-b',
    ops: [{ type: 'move', from: [1.5, 1.5], to: [1.50001, 1.50001] }],
    versions: versionsOf(features),
  })
  assert.deepEqual(result.changes.map(c => c.id).sort(), ['diag-a', 'diag-b'])
  assert.deepEqual(result.neighbors['diag-a'], ['diag-b'])
  assert.deepEqual(result.neighbors['diag-b'], ['diag-a'])
  assert.equal(Object.hasOwn(result.neighbors, 'touch-c'), false)
  for (const change of result.changes) {
    assert.equal(hasPoint(change.after, [1.5, 1.5]), false)
    assert.equal(hasPoint(change.after, [1.50001, 1.50001]), true)
  }
})

test('shared-edge insert, delete and split keep edits inside the shared scope', () => {
  const features = gridProvince(3, 3, 4)
  const selectedId = 'grid:1:1'
  const rightId = 'grid:1:2'
  const sharedY1 = 30 + 1 + 0.25
  const sharedY2 = 30 + 1 + 0.5
  const learned = core.replay({
    features,
    selectedId,
    ops: [{ type: 'insert', edge: [[102, sharedY1], [102, sharedY2]], point: [102, 31.375] }],
    versions: versionsOf(features),
  })
  assert.deepEqual(learned.changes.map(c => c.id).sort(), [rightId, selectedId].sort())
  for (const change of learned.changes) {
    assert.equal(hasPoint(change.after, [102, 31.375]), true)
    assert.equal(change.after.properties.version, 1)
  }

  const removedPoint = [102, sharedY2]
  const removed = core.replay({
    features,
    selectedId,
    ops: [{ type: 'delete', from: removedPoint }],
    versions: versionsOf(features),
  })
  assert.deepEqual(removed.changes.map(c => c.id).sort(), [rightId, selectedId].sort())
  for (const change of removed.changes) {
    assert.equal(hasPoint(change.after, removedPoint), false)
    assert.equal(change.after.properties.version, 1)
  }

  const single = makeFeature('solo', [[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]], { code: '110101' })
  const newId = 'new:00000000-0000-4000-8000-000000000001'
  const split = core.replay({
    features: [single],
    selectedId: 'solo',
    ops: [{ type: 'split', line: [[1, 0], [1, 2]], name: '新片区', code: '110102', newId }],
    versions: { solo: 0 },
  })
  assert.deepEqual(split.changes.map(c => c.id).sort(), ['solo', newId].sort())
  assert.deepEqual(split.neighbors.solo, [newId])
  assert.deepEqual(split.neighbors[newId], ['solo'])
  for (const change of split.changes) assert.equal(change.after.properties.version, 1)
})

test('version, scope and non-shared boundary guards stay strict', () => {
  const features = gridProvince(2, 2, 4)
  const selectedId = 'grid:0:0'
  const neighborId = 'grid:0:1'
  // Shared vertex on the internal x=101 boundary.
  const shared = [101, 30.25]
  const move = { type: 'move', from: shared, to: [101.00001, 30.25] }
  const versions = versionsOf(features)

  assert.throws(
    () => core.replay({ features, selectedId, ops: [move], versions: { ...versions, [selectedId]: 1 } }),
    error => error instanceof core.VersionConflictError && /版本冲突/.test(error.message),
  )
  // Missing version for an actually affected neighbor must fail closed.
  const partial = { [selectedId]: 0 }
  for (const feature of features) {
    if (feature.properties.featureId !== neighborId && feature.properties.featureId !== selectedId) {
      partial[feature.properties.featureId] = 0
    }
  }
  assert.throws(
    () => core.replay({ features, selectedId, ops: [move], versions: partial }),
    error => error instanceof core.VersionConflictError && /缺少受影响要素版本/.test(error.message),
  )
  // Extra versions for unrelated but existing features are allowed.
  const accepted = core.replay({ features, selectedId, ops: [move], versions })
  assert.deepEqual(accepted.changes.map(c => c.id).sort(), [selectedId, neighborId].sort())
  // Unknown version id is still rejected.
  assert.throws(
    () => core.replay({ features, selectedId, ops: [move], versions: { ...versions, ghost: 0 } }),
    /要素版本无效/,
  )
  // A node on the outer (non-shared) province border must remain read-only.
  assert.throws(
    () => core.replay({
      features,
      selectedId,
      ops: [{ type: 'move', from: [100, 30], to: [100.00001, 30] }],
      versions,
    }),
    /无法编辑该节点|未被当前图层同年同级的邻面完整共享/,
  )
  // Another year's layer in the same input collection is never an edit target
  // or a neighbor for this op.
  const otherYear = gridProvince(2, 2, 4, 120, 40).map(feature => ({
    ...feature,
    properties: {
      ...feature.properties,
      featureId: `other:${feature.properties.featureId}`,
      year: 1951,
    },
  }))
  const mixedVersions = { ...versionsOf([...features, ...otherYear]) }
  const mixed = core.replay({
    features: [...features, ...otherYear],
    selectedId,
    ops: [move],
    versions: mixedVersions,
  })
  assert.deepEqual(mixed.changes.map(c => c.id).sort(), [selectedId, neighborId].sort())
  for (const other of otherYear) {
    assert.equal(mixed.changes.some(c => c.id === other.properties.featureId), false)
  }
  // Version and property guards on malformed inputs are unchanged.
  const clone = JSON.parse(JSON.stringify(features))
  clone[0].properties.version = -1
  assert.throws(() => core.replay({ features: clone, selectedId, ops: [move], versions }), /要素版本无效/)
  assert.throws(
    () => core.replay({ features, selectedId, ops: [...Array(101).fill(move)], versions }),
    /请求格式无效/,
  )
})

test('candidate matches baseline replay output and error classes when baseline is available', {
  skip: !baselineCore,
}, () => {
  const features = gridProvince(4, 4, 8)
  const selectedId = 'grid:1:1'
  const cases = [
    { name: 'move-multi', ops: [
      { type: 'move', from: [102, 31.25], to: [102.00001, 31.25] },
      { type: 'move', from: [101.25, 32], to: [101.25, 32.00001] },
    ] },
    { name: 'insert', ops: [{ type: 'insert', edge: [[102, 31.25], [102, 31.375]], point: [102, 31.3125] }] },
    { name: 'delete', ops: [{ type: 'delete', from: [102, 31.5] }] },
    { name: 'insert-then-move-then-delete', ops: [
      { type: 'insert', edge: [[102, 31.25], [102, 31.375]], point: [102, 31.3125] },
      { type: 'move', from: [102, 31.3125], to: [102.00002, 31.3125] },
      { type: 'delete', from: [102, 31.5] },
    ] },
  ]
  for (const entry of cases) {
    const payload = { features, selectedId, ops: entry.ops, versions: versionsOf(features) }
    const got = core.replay(JSON.parse(JSON.stringify(payload)))
    const want = baselineCore.replay(JSON.parse(JSON.stringify(payload)))
    assert.equal(JSON.stringify(got), JSON.stringify(want), entry.name)
  }
  const splitPayload = {
    features: [makeFeature('solo', [[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]], { code: '110101' })],
    selectedId: 'solo',
    ops: [{ type: 'split', line: [[1, 0], [1, 2]], name: '新片区', code: '110102', newId: 'new:00000000-0000-4000-8000-000000000009' }],
    versions: { solo: 0 },
  }
  assert.equal(
    JSON.stringify(core.replay(JSON.parse(JSON.stringify(splitPayload)))),
    JSON.stringify(baselineCore.replay(JSON.parse(JSON.stringify(splitPayload)))),
  )
  const invalid = { features, selectedId, ops: [{ type: 'move', from: [100, 30], to: [100.1, 30] }], versions: versionsOf(features) }
  let gotMessage = null, wantMessage = null
  try { core.replay(JSON.parse(JSON.stringify(invalid))) } catch (error) { gotMessage = error.message }
  try { baselineCore.replay(JSON.parse(JSON.stringify(invalid))) } catch (error) { wantMessage = error.message }
  assert.equal(gotMessage, wantMessage)
})

test('guest topology writes queue only and reuses one exact base digest', async () => {
  const asset = rel => {
    const local = path.join(cloudDir, rel)
    if (existsSync(local)) return local
    if (baselineRoot) return path.join(baselineRoot, 'cloud', rel)
    throw new Error(`missing asset ${rel}`)
  }
  const sql = new DatabaseSync(':memory:')
  sql.exec(readFileSync(asset('schema.sql'), 'utf8'))
  sql.exec(readFileSync(asset('migrations/009_public_intake.sql'), 'utf8'))
  sql.exec(readFileSync(asset('migrations/010_contribution_review.sql'), 'utf8'))
  const wrap = (query, params) => ({
    query, params,
    async first() { return sql.prepare(query).get(...params) ?? null },
    async all() { return { results: sql.prepare(query).all(...params) } },
    async run() { return sql.prepare(query).run(...params) },
  })
  const db = {
    prepare(query) { return { bind(...params) { return wrap(query, params) } } },
    async batch(statements) {
      const results = []
      sql.exec('BEGIN')
      try {
        for (const stmt of statements) {
          const prepared = sql.prepare(stmt.query)
          if (/^\s*(SELECT|PRAGMA|WITH)\b/i.test(stmt.query)) results.push({ success: true, results: prepared.all(...stmt.params) })
          else results.push({ success: true, meta: { changes: Number(prepared.run(...stmt.params).changes) }, results: [] })
        }
        sql.exec('COMMIT')
      } catch (error) { sql.exec('ROLLBACK'); throw error }
      return results
    },
  }
  const { handleTopology } = await import('./topology.mjs')
  const origin = 'https://example.test'
  const base = { type: 'FeatureCollection', features: gridProvince(3, 3, 4) }
  const selectedId = 'grid:1:1'
  const body = {
    year: 1950, level: 'county', province: '110000', selectedId,
    ops: [{ type: 'move', from: [102, 31.25], to: [102.00001, 31.25] }],
    versions: versionsOf(base.features),
    reason: '复杂共享边回归', source: '测试资料',
    username: '外部Agent', email: 'agent@example.com',
  }
  const post = async () => {
    const response = await handleTopology(new Request(`${origin}/api/topology`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Origin: origin },
      body: JSON.stringify(body),
    }), { DB: db, PUBLIC_ORIGIN: origin }, async () => base)
    return { status: response.status, data: await response.json() }
  }
  try {
    const first = await post()
    assert.equal(first.status, 201, JSON.stringify(first.data))
    assert.equal(sql.prepare('SELECT COUNT(*) AS n FROM contribution_items').get().n, 1)
    for (const table of ['topology_proposals', 'topology_features', 'topology_neighbors', 'topology_base_locks', 'web_proposals']) {
      assert.equal(sql.prepare(`SELECT COUNT(*) AS n FROM ${table}`).get().n, 0, table)
    }
    const item = sql.prepare('SELECT baseline_json,new_value_json FROM contribution_items').get()
    const baseline = JSON.parse(item.baseline_json)
    const wantHash = createHash('sha256').update(JSON.stringify(base)).digest('hex')
    assert.equal(baseline.baseHash, wantHash)
    assert.equal(baseline.oldVersions[selectedId], 0)
    assert.equal(typeof baseline.oldNeighbors[selectedId], 'object')
    assert.equal(item.baseline_json.includes('agent@example.com'), false)

    // A province layer over the 8 MiB replay budget returns an actionable 413
    // message that survives the editor's error-message sanitization.
    const hugeFeature = makeFeature('grid:0:0', [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]][0], { code: '110000' })
    hugeFeature.properties.name = '界'.repeat(3000000)
    const huge = await handleTopology(new Request(`${origin}/api/topology`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Origin: origin },
      body: JSON.stringify({ ...body, selectedId: 'grid:0:0' }),
    }), { DB: db, PUBLIC_ORIGIN: origin }, async () => ({ type: 'FeatureCollection', features: [hugeFeature] }))
    assert.equal(huge.status, 413)
    const hugeError = (await huge.json()).error
    assert.match(hugeError, /数据过大/)
    assert.match(hugeError, /单个要素的图形或属性提案/)
    assert.equal(/\/api\/|HTTP\s*\d|version|scope/i.test(hugeError), false)
    assert.equal(sql.prepare('SELECT COUNT(*) AS n FROM contribution_items').get().n, 1)

    // A wrong existing base-lock digest must still fail closed (the shared
    // precomputed digest is used by checkBase, not bypassed).
    sql.prepare('INSERT INTO topology_base_locks(year,level,province,base_hash) VALUES(?,?,?,?)')
      .run(1950, 'county', '110000', '0'.repeat(64))
    const conflict = await post()
    assert.equal(conflict.status, 409, JSON.stringify(conflict.data))
    assert.match(conflict.data.error, /底图已改变|底图已改变，修订不可叠加/)
    assert.equal(sql.prepare('SELECT COUNT(*) AS n FROM contribution_items').get().n, 1)
    assert.equal(sql.prepare('SELECT COUNT(*) AS n FROM topology_features').get().n, 0)
  } finally {
    sql.close()
  }
})
