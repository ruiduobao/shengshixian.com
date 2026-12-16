/*
 * 几何建议的解析、统计与 SVG 对照辅助（纯函数，不触碰 DOM）。
 * 输入来自审阅后端，一律当作不可信数据：只解析、不执行、不生成任何地址。
 * 坐标顶点数有上限，路径生成会抽稀，避免一次性渲染超长坐标文本。
 */

const MAX_PARSE_CHARS = 4_000_000
const VIEW_W = 360
const VIEW_H = 240
const VIEW_PAD = 18
const DRAW_BUDGET = 1600
const WKT_ERROR = Symbol('wkt-error')

const GEOMETRY_TYPES = new Set([
  'Point',
  'MultiPoint',
  'LineString',
  'MultiLineString',
  'Polygon',
  'MultiPolygon'
])

const WKT_TYPES = new Set([
  'POINT',
  'LINESTRING',
  'POLYGON',
  'MULTIPOINT',
  'MULTILINESTRING',
  'MULTIPOLYGON',
  'GEOMETRYCOLLECTION'
])

const WKT_RE = /^(?:SRID=\d+;\s*)?(?:POINT|LINESTRING|POLYGON|MULTIPOINT|MULTILINESTRING|MULTIPOLYGON|GEOMETRYCOLLECTION)\b/i

function createShape() {
  return { points: [], lines: [], polygons: [], types: new Set() }
}

function toPos(raw) {
  if (!Array.isArray(raw) || raw.length < 2) return null
  const x = raw[0]
  const y = raw[1]
  if (typeof x !== 'number' || typeof y !== 'number') return null
  if (!Number.isFinite(x) || !Number.isFinite(y)) return null
  if (Math.abs(x) > 1e15 || Math.abs(y) > 1e15) return null
  return [x, y]
}

function toPositions(list) {
  if (!Array.isArray(list)) return []
  const out = []
  const limit = Math.min(list.length, 400_000)
  for (let i = 0; i < limit; i++) {
    const p = toPos(list[i])
    if (p) out.push(p)
  }
  return out
}

function addLine(shape, rawLine) {
  const line = toPositions(rawLine)
  if (line.length >= 2) shape.lines.push(line)
  else if (line.length === 1) shape.points.push(line[0])
}

function addPolygon(shape, rawRings) {
  if (!Array.isArray(rawRings)) return
  const rings = []
  for (const rawRing of rawRings.slice(0, 10_000)) {
    const ring = toPositions(rawRing)
    if (ring.length >= 3) rings.push(ring)
  }
  if (rings.length) shape.polygons.push(rings)
}

function extractGeoJSON(node, shape, depth) {
  if (!node || typeof node !== 'object' || depth > 8) return
  const type = typeof node.type === 'string' ? node.type : ''
  if (type === 'Feature') {
    extractGeoJSON(node.geometry, shape, depth + 1)
    return
  }
  if (type === 'FeatureCollection') {
    if (Array.isArray(node.features)) {
      for (const feature of node.features.slice(0, 10_000)) extractGeoJSON(feature, shape, depth + 1)
    }
    return
  }
  if (type === 'GeometryCollection') {
    if (Array.isArray(node.geometries)) {
      for (const geometry of node.geometries.slice(0, 10_000)) extractGeoJSON(geometry, shape, depth + 1)
    }
    return
  }
  if (!GEOMETRY_TYPES.has(type)) return
  shape.types.add(type)
  const coords = node.coordinates
  if (!coords) return

  if (type === 'Point') {
    const p = toPos(coords)
    if (p) shape.points.push(p)
    return
  }
  if (type === 'MultiPoint') {
    if (!Array.isArray(coords)) return
    for (const raw of coords.slice(0, 200_000)) {
      const p = toPos(raw)
      if (p) shape.points.push(p)
    }
    return
  }
  if (type === 'LineString') {
    if (Array.isArray(coords)) addLine(shape, coords)
    return
  }
  if (type === 'MultiLineString') {
    if (!Array.isArray(coords)) return
    for (const line of coords.slice(0, 100_000)) addLine(shape, line)
    return
  }
  if (type === 'Polygon') {
    if (Array.isArray(coords)) addPolygon(shape, coords)
    return
  }
  if (type === 'MultiPolygon') {
    if (!Array.isArray(coords)) return
    for (const poly of coords.slice(0, 50_000)) addPolygon(shape, poly)
  }
}

function buildShape(geojson) {
  if (!geojson || typeof geojson !== 'object') return null
  const shape = createShape()
  extractGeoJSON(geojson, shape, 0)
  return shape
}

/* ---------- WKT（兜底格式；契约主格式为 GeoJSON） ---------- */

function tokenizeWkt(src) {
  const tokens = []
  const re = /([A-Za-z]+)|([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)|([(),])/g
  let last = 0
  let match
  while ((match = re.exec(src))) {
    if (src.slice(last, match.index).trim() !== '') return null
    last = re.lastIndex
    if (match[1]) {
      tokens.push({ t: 'word', v: match[1].toUpperCase() })
    } else if (match[2]) {
      const n = Number(match[2])
      if (!Number.isFinite(n)) return null
      tokens.push({ t: 'num', v: n })
    } else {
      tokens.push({ t: match[3] })
    }
  }
  if (src.slice(last).trim() !== '') return null
  return tokens
}

function emptyWkt(type) {
  const map = {
    POINT: 'Point',
    LINESTRING: 'LineString',
    POLYGON: 'Polygon',
    MULTIPOINT: 'MultiPoint',
    MULTILINESTRING: 'MultiLineString',
    MULTIPOLYGON: 'MultiPolygon'
  }
  if (type === 'GEOMETRYCOLLECTION') return { type: 'GeometryCollection', geometries: [] }
  const mapped = map[type]
  if (!mapped) throw WKT_ERROR
  return { type: mapped, coordinates: [] }
}

function parseWkt(src) {
  const tokens = tokenizeWkt(src)
  if (!tokens) return null
  let pos = 0
  const peek = () => tokens[pos]
  const is = (t, v) => {
    const tok = tokens[pos]
    return Boolean(tok) && tok.t === t && (v === undefined || tok.v === v)
  }
  const take = t => {
    const tok = tokens[pos]
    if (!tok || tok.t !== t) throw WKT_ERROR
    pos++
    return tok
  }
  const takeWord = () => take('word').v
  const takeNum = () => take('num').v
  const optComma = () => {
    if (is(',')) {
      pos++
      return true
    }
    return false
  }

  function parseCoord() {
    const x = takeNum()
    const y = takeNum()
    let extra = 0
    while (is('num') && extra < 4) {
      pos++
      extra++
    }
    return [x, y]
  }
  function parseCoordSeq() {
    const list = [parseCoord()]
    while (optComma()) list.push(parseCoord())
    return list
  }
  function parseClosedCoordSeq() {
    take('(')
    const list = parseCoordSeq()
    take(')')
    return list
  }
  function parsePolygonBody() {
    const rings = [parseClosedCoordSeq()]
    while (optComma()) rings.push(parseClosedCoordSeq())
    return rings
  }
  function parseGeometry() {
    const type = takeWord()
    if (!WKT_TYPES.has(type)) throw WKT_ERROR
    while (is('word') && ['Z', 'M', 'ZM'].includes(peek().v)) pos++

    if (is('word') && peek().v === 'EMPTY') {
      pos++
      return emptyWkt(type)
    }

    switch (type) {
      case 'POINT': {
        take('(')
        const c = parseCoord()
        take(')')
        return { type: 'Point', coordinates: c }
      }
      case 'LINESTRING': {
        take('(')
        const coords = parseCoordSeq()
        take(')')
        return { type: 'LineString', coordinates: coords }
      }
      case 'POLYGON': {
        take('(')
        const rings = parsePolygonBody()
        take(')')
        return { type: 'Polygon', coordinates: rings }
      }
      case 'MULTIPOINT': {
        take('(')
        const points = []
        do {
          if (is('(')) {
            pos++
            points.push(parseCoord())
            take(')')
          } else {
            points.push(parseCoord())
          }
        } while (optComma())
        take(')')
        return { type: 'MultiPoint', coordinates: points }
      }
      case 'MULTILINESTRING': {
        take('(')
        const lines = [parseClosedCoordSeq()]
        while (optComma()) lines.push(parseClosedCoordSeq())
        take(')')
        return { type: 'MultiLineString', coordinates: lines }
      }
      case 'MULTIPOLYGON': {
        take('(')
        const polys = []
        do {
          take('(')
          const rings = parsePolygonBody()
          take(')')
          polys.push(rings)
        } while (optComma())
        take(')')
        return { type: 'MultiPolygon', coordinates: polys }
      }
      case 'GEOMETRYCOLLECTION': {
        take('(')
        const geometries = [parseGeometry()]
        while (optComma()) geometries.push(parseGeometry())
        take(')')
        return { type: 'GeometryCollection', geometries }
      }
      default:
        throw WKT_ERROR
    }
  }

  try {
    const geometry = parseGeometry()
    if (pos !== tokens.length) return null
    return geometry
  } catch (error) {
    if (error === WKT_ERROR) return null
    throw error
  }
}

/* ---------- 坐标数组兜底 ---------- */

function coordsArrayToGeoJSON(arr) {
  if (!Array.isArray(arr) || !arr.length) return null

  if (
    arr.length >= 2 &&
    arr.length <= 4 &&
    arr.every(v => typeof v === 'number' && Number.isFinite(v))
  ) {
    return { type: 'Point', coordinates: [arr[0], arr[1]] }
  }

  if (!arr.every(Array.isArray)) return null

  // [[x, y], ...] —— 视为一条折线
  const flat = []
  let allFlatPairs = true
  for (const item of arr) {
    if (item.length >= 2 && typeof item[0] === 'number' && typeof item[1] === 'number') {
      flat.push(item)
    } else {
      allFlatPairs = false
      break
    }
  }
  if (allFlatPairs) {
    const positions = toPositions(flat)
    if (positions.length !== flat.length) return null
    if (positions.length === 1) return { type: 'Point', coordinates: positions[0] }
    return { type: 'LineString', coordinates: positions }
  }

  // [[[x, y], ...], ...] —— 闭合环视为面，否则视为多段线
  const groups = []
  let allRings = true
  for (const group of arr) {
    if (!Array.isArray(group) || !group.every(Array.isArray)) return null
    const positions = toPositions(group)
    if (!positions.length || positions.length !== group.length) return null
    groups.push(positions)
  }
  if (!groups.length) return null
  allRings = groups.every(ring => {
    if (ring.length < 4) return false
    const first = ring[0]
    const last = ring[ring.length - 1]
    return first[0] === last[0] && first[1] === last[1]
  })
  return allRings
    ? { type: 'Polygon', coordinates: groups }
    : { type: 'MultiLineString', coordinates: groups }
}

/**
 * 解析任意值：GeoJSON 纯 geometry 对象、其 JSON.stringify 字符串、WKT、坐标数组。
 * 解析失败或超过长度上限时返回 null（调用方按普通文本降级展示）。
 */
export function parseGeometryValue(value) {
  if (value === null || value === undefined) return null

  if (typeof value === 'object') {
    if (Array.isArray(value)) {
      const geojson = coordsArrayToGeoJSON(value)
      return geojson ? buildShape(geojson) : null
    }
    const type = typeof value.type === 'string' ? value.type : ''
    if (GEOMETRY_TYPES.has(type) || type === 'Feature' || type === 'FeatureCollection' || type === 'GeometryCollection') {
      return buildShape(value)
    }
    return null
  }

  if (typeof value !== 'string') return null
  const text = value.trim()
  if (!text || text.length > MAX_PARSE_CHARS) return null

  const first = text.charCodeAt(0)
  if (first === 123 || first === 91) {
    let parsed
    try {
      parsed = JSON.parse(text)
    } catch {
      return null
    }
    if (!parsed || typeof parsed !== 'object') return null
    if (Array.isArray(parsed)) {
      const geojson = coordsArrayToGeoJSON(parsed)
      return geojson ? buildShape(geojson) : null
    }
    const type = typeof parsed.type === 'string' ? parsed.type : ''
    if (GEOMETRY_TYPES.has(type) || type === 'Feature' || type === 'FeatureCollection' || type === 'GeometryCollection') {
      return buildShape(parsed)
    }
    return null
  }

  if (WKT_RE.test(text)) {
    const geojson = parseWkt(text)
    return geojson ? buildShape(geojson) : null
  }
  return null
}

/* ---------- 统计 ---------- */

export function isGeographicBBox(bbox) {
  if (!bbox) return false
  return bbox[0] >= -180 && bbox[2] <= 180 && bbox[1] >= -90 && bbox[3] <= 90
}

export function formatBBox(bbox) {
  if (!bbox) return '—'
  const geographic = isGeographicBBox(bbox)
  const fmt = geographic ? n => n.toFixed(4) : n => n.toFixed(1)
  return `${fmt(bbox[0])}, ${fmt(bbox[1])} — ${fmt(bbox[2])}, ${fmt(bbox[3])}`
}

export function summarizeShape(shape) {
  if (!shape) return null
  let vertexCount = 0
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity

  const extend = p => {
    vertexCount++
    if (p[0] < minX) minX = p[0]
    if (p[0] > maxX) maxX = p[0]
    if (p[1] < minY) minY = p[1]
    if (p[1] > maxY) maxY = p[1]
  }

  for (const p of shape.points) extend(p)
  for (const line of shape.lines) for (const p of line) extend(p)
  for (const poly of shape.polygons) for (const ring of poly) for (const p of ring) extend(p)

  const bbox = vertexCount ? [minX, minY, maxX, maxY] : null
  const polygonCount = shape.polygons.length
  const ringCount = shape.polygons.reduce((sum, poly) => sum + poly.length, 0)
  const lineCount = shape.lines.length
  const pointCount = shape.points.length

  const kinds = []
  if (polygonCount) kinds.push('面')
  if (lineCount) kinds.push('线')
  if (pointCount) kinds.push('点')
  const kindLabel = kinds.length === 1 ? kinds[0] : kinds.length > 1 ? '混合几何' : '空几何'

  const typeParts = []
  for (const type of shape.types) typeParts.push(type)
  const typeLabel = typeParts.length ? typeParts.join(' / ') : 'Geometry'

  const partBits = []
  if (polygonCount) partBits.push(`面 ${polygonCount}${ringCount !== polygonCount ? `（${ringCount} 环）` : ''}`)
  if (lineCount) partBits.push(`线 ${lineCount}`)
  if (pointCount) partBits.push(`点 ${pointCount}`)

  return {
    vertexCount,
    bbox,
    kindLabel,
    typeLabel,
    polygonCount,
    ringCount,
    lineCount,
    pointCount,
    partCount: polygonCount + lineCount + pointCount,
    partsText: partBits.join(' · ') || '无可绘制坐标',
    empty: vertexCount === 0
  }
}

export function describeGeometryDelta(oldStats, newStats) {
  const oldV = oldStats ? oldStats.vertexCount : null
  const newV = newStats ? newStats.vertexCount : null
  const vertexText = `${oldV === null ? '—' : oldV} → ${newV === null ? '—' : newV}`

  let bboxText = '无几何范围'
  let bboxChanged = false
  if (oldStats && oldStats.bbox && newStats && newStats.bbox) {
    const a = oldStats.bbox
    const b = newStats.bbox
    const diffs = [
      Math.abs(a[0] - b[0]),
      Math.abs(a[1] - b[1]),
      Math.abs(a[2] - b[2]),
      Math.abs(a[3] - b[3])
    ]
    const maxDiff = Math.max(...diffs)
    bboxChanged = maxDiff > 1e-9
    if (!bboxChanged) {
      bboxText = '外包框一致'
    } else {
      const geographic = isGeographicBBox(a) && isGeographicBBox(b)
      bboxText = geographic
        ? `外包框最大偏移 ${maxDiff.toFixed(4)}°`
        : `外包框最大偏移 ${maxDiff.toFixed(1)}`
    }
  } else if (oldStats && oldStats.bbox && newStats && !newStats.bbox) {
    bboxText = '修订后没有几何范围'
    bboxChanged = true
  } else if (oldStats && !oldStats.bbox && newStats && newStats.bbox) {
    bboxText = '修订前没有几何范围'
    bboxChanged = true
  }

  return { vertexText, bboxText, bboxChanged }
}

/* ---------- 对照图生成 ---------- */

function unionBBox(shapes) {
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity
  const visit = coords => {
    for (const p of coords) {
      if (p[0] < minX) minX = p[0]
      if (p[0] > maxX) maxX = p[0]
      if (p[1] < minY) minY = p[1]
      if (p[1] > maxY) maxY = p[1]
    }
  }
  for (const shape of shapes) {
    if (!shape) continue
    visit(shape.points)
    for (const line of shape.lines) visit(line)
    for (const poly of shape.polygons) for (const ring of poly) visit(ring)
  }
  return Number.isFinite(minX) ? [minX, minY, maxX, maxY] : null
}

function sampleLine(coords, maxCount) {
  if (coords.length <= maxCount) return coords
  const safeCount = Math.max(2, maxCount)
  const last = coords.length - 1
  const out = []
  const seen = new Set()
  for (let i = 0; i < safeCount; i++) {
    const index = Math.round((i * last) / (safeCount - 1))
    if (seen.has(index)) continue
    seen.add(index)
    out.push(coords[index])
  }
  return out
}

function prepareShape(shape) {
  const result = { polygons: [], lines: [], points: [], sampled: false }
  if (!shape) return result

  let total = shape.points.length
  for (const line of shape.lines) total += line.length
  for (const poly of shape.polygons) for (const ring of poly) total += ring.length
  const ratio = total > DRAW_BUDGET ? DRAW_BUDGET / total : 1

  const prepareCoords = (coords, minCount) => {
    if (coords.length <= minCount || ratio >= 1) return coords
    const maxCount = Math.max(minCount, Math.floor(coords.length * ratio))
    if (maxCount >= coords.length) return coords
    result.sampled = true
    return sampleLine(coords, maxCount)
  }

  let emitted = 0
  const emitLimit = Math.floor(DRAW_BUDGET * 1.5)

  for (const line of shape.lines) {
    if (emitted >= emitLimit) {
      result.sampled = true
      break
    }
    if (line.length < 2) continue
    const sampled = prepareCoords(line, 2)
    result.lines.push(sampled)
    emitted += sampled.length
  }

  for (const poly of shape.polygons) {
    if (emitted >= emitLimit) {
      result.sampled = true
      break
    }
    const rings = []
    for (const ring of poly) {
      if (ring.length < 3) continue
      if (emitted >= emitLimit) {
        result.sampled = true
        break
      }
      const sampled = prepareCoords(ring, 3)
      rings.push(sampled)
      emitted += sampled.length
    }
    if (rings.length) result.polygons.push(rings)
  }

  const pointLimit = 160
  if (shape.points.length > pointLimit) {
    result.sampled = true
    const step = shape.points.length / pointLimit
    const points = []
    for (let i = 0; i < pointLimit; i++) points.push(shape.points[Math.floor(i * step)])
    result.points = points
  } else {
    result.points = shape.points
  }
  return result
}

function makeProjector(bbox) {
  const [minX, minY, maxX, maxY] = bbox
  const spanX = maxX - minX
  const spanY = maxY - minY
  if (spanX === 0 && spanY === 0) {
    return () => [VIEW_W / 2, VIEW_H / 2]
  }
  const scaleX = spanX > 0 ? (VIEW_W - VIEW_PAD * 2) / spanX : Infinity
  const scaleY = spanY > 0 ? (VIEW_H - VIEW_PAD * 2) / spanY : Infinity
  const scale = Math.min(scaleX, scaleY)
  const drawW = spanX * scale
  const drawH = spanY * scale
  const left = (VIEW_W - drawW) / 2
  const top = (VIEW_H - drawH) / 2
  return ([x, y]) => [
    left + (x - minX) * scale,
    VIEW_H - top - (y - minY) * scale
  ]
}

function fmtProjected(n) {
  return (Math.round(n * 10) / 10).toFixed(1)
}

function projectShape(shape, project) {
  const polygons = []
  const lines = []
  const points = []
  if (!shape) return { polygons, lines, points }

  for (const poly of shape.polygons) {
    let d = ''
    for (const ring of poly) {
      if (ring.length < 3) continue
      const pts = ring.map(project)
      d += `M${fmtProjected(pts[0][0])} ${fmtProjected(pts[0][1])}`
      for (let i = 1; i < pts.length; i++) {
        d += `L${fmtProjected(pts[i][0])} ${fmtProjected(pts[i][1])}`
      }
      d += 'Z'
    }
    if (d) polygons.push(d)
  }

  for (const line of shape.lines) {
    if (line.length < 2) continue
    const pts = line.map(project)
    let d = `M${fmtProjected(pts[0][0])} ${fmtProjected(pts[0][1])}`
    for (let i = 1; i < pts.length; i++) {
      d += `L${fmtProjected(pts[i][0])} ${fmtProjected(pts[i][1])}`
    }
    lines.push(d)
  }

  for (const p of shape.points) {
    const projected = project(p)
    points.push([fmtProjected(projected[0]), fmtProjected(projected[1])])
  }

  return { polygons, lines, points }
}

function countVisual(visual) {
  return visual.polygons.length + visual.lines.length + visual.points.length
}

export function compareGeometryShapes(oldShape, newShape) {
  const oldStats = summarizeShape(oldShape)
  const newStats = summarizeShape(newShape)
  const delta = describeGeometryDelta(oldStats, newStats)
  const emptyResult = {
    hasDrawable: false,
    viewBox: `0 0 ${VIEW_W} ${VIEW_H}`,
    old: { polygons: [], lines: [], points: [] },
    new: { polygons: [], lines: [], points: [] },
    oldStats,
    newStats,
    delta,
    sampled: false
  }
  if (!oldShape && !newShape) return emptyResult

  const bbox = unionBBox([oldShape, newShape])
  if (!bbox) return emptyResult

  const project = makeProjector(bbox)
  const oldPrepared = prepareShape(oldShape)
  const newPrepared = prepareShape(newShape)
  const oldVisual = projectShape(oldPrepared, project)
  const newVisual = projectShape(newPrepared, project)
  const hasDrawable = countVisual(oldVisual) + countVisual(newVisual) > 0

  return {
    hasDrawable,
    viewBox: `0 0 ${VIEW_W} ${VIEW_H}`,
    old: oldVisual,
    new: newVisual,
    oldStats,
    newStats,
    delta,
    sampled: oldPrepared.sampled || newPrepared.sampled
  }
}
