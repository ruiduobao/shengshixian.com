/*
 * validateChange —— 行政区划拓扑编辑校验（纯 ESM，Node / Web Worker / 浏览器通用）。
 *
 * 由 topology.js 的 applyOperation 调用：
 *   validateChange(features, nextFeatures, selectedId, op)
 * features / nextFeatures 为改动前后全层原始 GeoJSON Feature[]（以 properties.featureId 标识），
 * op.type ∈ move / insert / delete / split。校验不通过时抛出中文异常并中止本次操作。
 *
 * 校验内容与容差策略（容差单位：度 / 平方度）：
 *   1) 改动面结构：自交或环交叉、退化（连续重复点、面积趋零）、经纬度范围、孔洞数量守恒；
 *   2) 变更范围约束：仅选中要素（拆分时含新要素）及共享该节点/边的邻区可变，
 *      其余要素必须完全不变（bbox 等值 + 顶点数指纹 + 相交者逐字节比对）；
 *   3) 邻区关系（先用 bbox 筛选候选，再只对少量小要素做布尔运算，绝不做全层 union）：
 *      - 精确共边节点移位：两侧同步更新时总面积必须守恒（共边移位不丢面积）；
 *      - 基线既有重叠 / 缝隙（简化误差）允许原样保留，只拒绝“新增”的重叠与裂缝（误差不放大）；
 *      - 不共享的近似边单侧拖动：若基线上两要素贴近（≤ WIGGLE_TOL），按“新增重叠/裂缝
 *        与边界扫过面积之比”拦截，微小抖动放行、成片裂缝/压盖拦截；
 *      - 真外边界（无任何邻区共享该节点）允许自由调整；
 *   4) 拆分：两份面积和 = 原要素、互不重叠、symDifference 覆盖完全等价。
 */

import GeoJSONReader from 'jsts/org/locationtech/jts/io/GeoJSONReader.js'
import IsValidOp from 'jsts/org/locationtech/jts/operation/valid/IsValidOp.js'
import OverlayOp from 'jsts/org/locationtech/jts/operation/overlay/OverlayOp.js'
import DistanceOp from 'jsts/org/locationtech/jts/operation/distance/DistanceOp.js'

const OP_TYPES = ['move', 'insert', 'delete', 'split']
const MAX_CHANGED_FEATURES = 32          // 改动要素数上限（资源保护）
const MAX_NEIGHBORS = 256                // bbox 命中的候选邻区上限（资源保护）
const WIGGLE_TOL = 5e-3                  // 基线近似共边的贴近阈值（度，约 550 m）
const OVERLAP_RATIO = 0.3                // 新增重叠 / 扫过面积 的拦截比例
const GAP_RATIO = 0.5                    // 新增裂缝 / 扫过面积 的拦截比例
const AREA_REL_TOL = 1e-8                // 共边面积守恒相对容差
const INSERT_AREA_REL_TOL = 1e-10        // 插入节点面积不变相对容差
const SPLIT_REL_TOL = 1e-8               // 拆分覆盖等价相对容差
const MIN_AREA = 1e-12                   // 退化判定绝对面积下限（平方度）
const COLLAPSE_RATIO = 1e-6              // 面积骤缩退化比例
const BBOX_PAD = 1e-6                    // 变化区外扩基础量（度）
const SWEEP_FLOOR = 1e-12                // 扫过面积的下限（平方度）

const fail = (message) => { throw new Error(`校验失败：${message}`) }
const isPosition = (p) => Array.isArray(p) && p.length >= 2 && Number.isFinite(p[0]) && Number.isFinite(p[1])
const inRange = (p) => p[0] >= -180 && p[0] <= 180 && p[1] >= -90 && p[1] <= 90
const samePoint = (a, b) => a[0] === b[0] && a[1] === b[1]

/* ---------- 基础几何扫描（不依赖 jsts，宽松解析） ---------- */

function polygonParts(geometry) {
  if (!geometry || typeof geometry.type !== 'string') return null
  const raw = geometry.type === 'Polygon' ? [geometry.coordinates]
    : geometry.type === 'MultiPolygon' ? geometry.coordinates : null
  if (!Array.isArray(raw)) return null
  const polygons = []
  for (const polygon of raw) {
    if (!Array.isArray(polygon)) return null
    const rings = []
    for (const ring of polygon) {
      if (!Array.isArray(ring)) return null
      rings.push(ring)
    }
    polygons.push(rings)
  }
  return polygons
}

/** 一次性算出 bbox 与坐标点数，用于指纹比对与 bbox 筛选；解析失败返回 null。 */
function scanGeometry(geometry) {
  const polygons = polygonParts(geometry)
  if (!polygons || !polygons.length) return null
  let minLon = Infinity
  let minLat = Infinity
  let maxLon = -Infinity
  let maxLat = -Infinity
  let count = 0
  for (const polygon of polygons) {
    for (const ring of polygon) {
      for (const p of ring) {
        if (!isPosition(p)) return null
        count += 1
        if (p[0] < minLon) minLon = p[0]
        if (p[0] > maxLon) maxLon = p[0]
        if (p[1] < minLat) minLat = p[1]
        if (p[1] > maxLat) maxLat = p[1]
      }
    }
  }
  return count ? { bbox: [minLon, minLat, maxLon, maxLat], count } : null
}

function holeCountOf(polygons) {
  let holes = 0
  for (const polygon of polygons) holes += Math.max(0, polygon.length - 1)
  return holes
}

function envelopesIntersect(a, b) {
  return a[0] <= b[2] && b[0] <= a[2] && a[1] <= b[3] && b[1] <= a[3]
}

function expandBbox(bbox, pad) {
  return [bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad]
}

function unionBbox(list) {
  const result = [Infinity, Infinity, -Infinity, -Infinity]
  let found = false
  for (const bbox of list) {
    if (!bbox) continue
    found = true
    if (bbox[0] < result[0]) result[0] = bbox[0]
    if (bbox[1] < result[1]) result[1] = bbox[1]
    if (bbox[2] > result[2]) result[2] = bbox[2]
    if (bbox[3] > result[3]) result[3] = bbox[3]
  }
  return found ? result : null
}

/* ---------- 索引与变更检测 ---------- */

function indexFeatures(features, label) {
  const map = new Map()
  const scan = new Map()
  for (const feature of features) {
    const props = feature && feature.properties
    const id = props && typeof props === 'object' && !Array.isArray(props) ? props.featureId : undefined
    if (!feature || feature.type !== 'Feature' || typeof id !== 'string' || !id) {
      fail(`${label}存在缺少有效 featureId 的要素`)
    }
    if (map.has(id)) fail(`${label}要素 ID 重复（${id}）`)
    map.set(id, feature)
    scan.set(id, scanGeometry(feature.geometry))
  }
  return { map, scan }
}

function checkIdSets(before, after, op, selectedId) {
  const removed = [...before.map.keys()].filter((id) => !after.map.has(id))
  const added = [...after.map.keys()].filter((id) => !before.map.has(id))
  if (op.type === 'split') {
    if (removed.length || added.length !== 1 || added[0] !== op.newId) {
      fail('拆分必须且只能新增一个要素（newId）')
    }
    if (op.newId === selectedId) fail('拆分新要素 ID 不能与原要素相同')
  } else if (removed.length || added.length) {
    fail('移动 / 插入 / 删除节点不得新增或删除要素')
  }
}

/**
 * 找出几何发生变化的要素：先 bbox+点数指纹全层粗筛，变化区内的再用
 * JSON 逐字节比对确认；远离变化区的要素不做全量序列化，节约资源。
 */
function detectChanges(before, after, selectedId) {
  const ids = new Set([...before.map.keys(), ...after.map.keys()])
  const changed = new Set()
  const rest = []
  for (const id of ids) {
    const bf = before.map.get(id)
    const af = after.map.get(id)
    if (!bf || !af) { changed.add(id); continue }
    const sb = before.scan.get(id)
    const sa = after.scan.get(id)
    let differs = false
    if (!sb || !sa) {
      differs = sb !== sa
    } else if (sb.count !== sa.count || sb.bbox[0] !== sa.bbox[0] || sb.bbox[1] !== sa.bbox[1] ||
        sb.bbox[2] !== sa.bbox[2] || sb.bbox[3] !== sa.bbox[3]) {
      differs = true
    }
    if (differs) changed.add(id)
    else rest.push(id)
  }

  const beforeSelScan = before.scan.get(selectedId)
  const zoneList = [beforeSelScan ? beforeSelScan.bbox : null]
  for (const id of changed) {
    const bb = before.scan.get(id)
    const ab = after.scan.get(id)
    zoneList.push(bb ? bb.bbox : null, ab ? ab.bbox : null)
  }
  const zoneRaw = unionBbox(zoneList)
  if (!zoneRaw) fail('选中要素基线几何无效')
  const zone = expandBbox(zoneRaw, BBOX_PAD)

  for (const id of rest) {
    const bbox = (before.scan.get(id) || after.scan.get(id)).bbox
    if (!envelopesIntersect(bbox, zone)) continue
    const coordsBefore = before.map.get(id).geometry.coordinates
    const coordsAfter = after.map.get(id).geometry.coordinates
    if (JSON.stringify(coordsBefore) !== JSON.stringify(coordsAfter)) changed.add(id)
  }
  if (changed.size > MAX_CHANGED_FEATURES) {
    fail(`一次改动涉及 ${changed.size} 个要素，超出上限 ${MAX_CHANGED_FEATURES}，已中止以节约资源`)
  }
  return { changed, zone }
}

/* ---------- 节点 / 边的从属关系（与 topology.js 同口径，带极小容差） ---------- */

function eachRingEdge(polygons, visit) {
  for (const polygon of polygons) {
    for (const ring of polygon) {
      for (let i = 0; i < ring.length - 1; i += 1) {
        if (visit(ring[i], ring[i + 1])) return true
      }
    }
  }
  return false
}

function hasVertex(polygons, p) {
  return eachRingEdge(polygons, (a) => {
    if (samePoint(a, p)) return true
    return false
  })
}

function pointOnSegment(a, b, p) {
  const dx = b[0] - a[0]
  const dy = b[1] - a[1]
  const len = Math.sqrt(dx * dx + dy * dy) || 1e-12
  const cross = dx * (p[1] - a[1]) - dy * (p[0] - a[0])
  if (Math.abs(cross) > 1e-9 * len) return false
  const dot = (p[0] - a[0]) * dx + (p[1] - a[1]) * dy
  if (dot < -1e-9 * len) return false
  return dot <= dx * dx + dy * dy + 1e-9 * len
}

/** 该要素（改动前）是否直接挂在被操作的节点上（顶点或边内共线点）。 */
function touchesNode(polygons, p) {
  if (hasVertex(polygons, p)) return true
  return eachRingEdge(polygons, (a, b) => pointOnSegment(a, b, p))
}

function segmentsOverlapCollinear(a, b, c, d) {
  return (pointOnSegment(a, b, c) && pointOnSegment(a, b, d)) ||
    (pointOnSegment(c, d, a) && pointOnSegment(c, d, b))
}

function touchesEdge(polygons, edge) {
  return eachRingEdge(polygons, (a, b) => segmentsOverlapCollinear(a, b, edge[0], edge[1]))
}

/* ---------- 操作字段检查 ---------- */

function checkOpShape(op) {
  if (op.type === 'move' || op.type === 'delete') {
    if (!isPosition(op.from) || !inRange(op.from)) fail('操作节点坐标无效或超出经纬度范围')
  }
  if (op.type === 'move') {
    if (!isPosition(op.to) || !inRange(op.to)) fail('目标坐标无效或超出经纬度范围')
    if (samePoint(op.from, op.to)) fail('目标坐标与原坐标相同')
  }
  if (op.type === 'insert') {
    const edge = op.edge
    if (!Array.isArray(edge) || edge.length !== 2 || !edge.every(isPosition) ||
        !edge.every(inRange) || samePoint(edge[0], edge[1])) {
      fail('插入边坐标无效或超出经纬度范围')
    }
    if (!isPosition(op.point) || !inRange(op.point)) fail('插入点坐标无效或超出经纬度范围')
  }
  if (op.type === 'split') {
    if (!Array.isArray(op.line) || op.line.length < 2 || !op.line.every(isPosition) || !op.line.every(inRange)) {
      fail('拆分线无效或超出经纬度范围')
    }
    if (typeof op.newId !== 'string' || !op.newId) fail('拆分新要素 ID 无效')
  }
}

function checkOpMembership(op, beforePolygons) {
  if ((op.type === 'move' || op.type === 'delete') && !touchesNode(beforePolygons, op.from)) {
    fail('操作节点不在选中要素上')
  }
  if (op.type === 'insert' && !touchesEdge(beforePolygons, op.edge)) {
    fail('插入边不在选中要素上')
  }
}

/* ---------- 改动后要素的严格结构校验 ---------- */

function validateChangedFeature(reader, feature, id, expectedHoles) {
  const polygons = polygonParts(feature.geometry)
  if (!polygons || !polygons.length) fail(`要素几何无效（${id}）`)
  for (const polygon of polygons) {
    if (!polygon.length) fail(`多边形必须至少包含一个环（${id}）`)
    for (const ring of polygon) {
      if (!Array.isArray(ring) || ring.length < 4) fail(`环坐标点数不足（${id}）`)
      for (const p of ring) {
        if (!isPosition(p)) fail(`坐标不是有限数值（${id}）`)
        if (!inRange(p)) fail(`坐标超出经纬度范围（${id}）`)
      }
      if (!samePoint(ring[0], ring[ring.length - 1])) fail(`环首尾未闭合（${id}）`)
      for (let i = 0; i < ring.length - 1; i += 1) {
        if (samePoint(ring[i], ring[i + 1])) fail(`环存在连续重复坐标点，几何退化（${id}）`)
      }
    }
  }
  if (expectedHoles != null && holeCountOf(polygons) !== expectedHoles) {
    fail(`不允许新增或删除孔洞（${id}）`)
  }
  let geometry
  try {
    geometry = reader.read(feature.geometry)
  } catch (error) {
    fail(`几何解析失败（${id}）：${error && error.message}`)
  }
  if (!IsValidOp.isValid(geometry)) fail(`面要素存在自交或环交叉（${id}）`)
  const area = geometry.getArea()
  if (!Number.isFinite(area) || area <= MIN_AREA) fail(`面要素已退化（面积接近零）（${id}）`)
  return { geometry, area, polygons }
}

/* ---------- 主流程 ---------- */

export function validateChange(features, nextFeatures, selectedId, op) {
  if (!Array.isArray(features) || !features.length) fail('变更前要素列表必须为非空数组')
  if (!Array.isArray(nextFeatures) || !nextFeatures.length) fail('变更后要素列表必须为非空数组')
  if (typeof selectedId !== 'string' || !selectedId) fail('缺少有效的选中要素 ID')
  if (!op || typeof op.type !== 'string' || !OP_TYPES.includes(op.type)) {
    fail(`不支持的操作类型（${op && op.type}）`)
  }

  const before = indexFeatures(features, '变更前')
  const after = indexFeatures(nextFeatures, '变更后')
  if (!before.map.has(selectedId)) fail(`未找到选中要素（${selectedId}）`)
  const beforePolygons = polygonParts(before.map.get(selectedId).geometry)
  if (!beforePolygons || !before.scan.get(selectedId)) fail('选中要素基线几何无效')

  checkIdSets(before, after, op, selectedId)
  checkOpShape(op)
  checkOpMembership(op, beforePolygons)

  const { changed, zone } = detectChanges(before, after, selectedId)

  // 变更范围约束：除选中要素（拆分含新要素）外，只有共享该节点/边的邻区可以变化。
  for (const id of changed) {
    if (id === selectedId || (op.type === 'split' && id === op.newId)) continue
    const featureBefore = before.map.get(id)
    const polygons = featureBefore ? polygonParts(featureBefore.geometry) : null
    const allowed = op.type === 'insert'
      ? polygons && touchesEdge(polygons, op.edge)
      : polygons && touchesNode(polygons, op.from)
    if (!allowed) fail(`存在超出本次操作范围的改动（${id}）`)
  }

  // 改动后要素：结构 / 范围 / 孔洞 / 自交 / 退化。
  // 孔洞按“每个改动要素与其自身改前”逐一比较（邻区各自的洞数互不相干）。
  const reader = new GeoJSONReader()
  const baseHoles = holeCountOf(beforePolygons)
  const changedIds = [...changed]
  const beforeGeomCache = new Map()
  const afterGeomCache = new Map()

  const readBefore = (id) => {
    if (!beforeGeomCache.has(id)) beforeGeomCache.set(id, reader.read(before.map.get(id).geometry))
    return beforeGeomCache.get(id)
  }
  const readAfter = (id) => {
    if (!afterGeomCache.has(id)) afterGeomCache.set(id, reader.read(after.map.get(id).geometry))
    return afterGeomCache.get(id)
  }

  // 改动后要素：结构 / 范围 / 孔洞 / 自交 / 退化
  const afterAreas = new Map()
  for (const id of changedIds) {
    const feature = after.map.get(id)
    if (!feature) { afterAreas.set(id, 0); continue }
    let expected = null
    if (op.type !== 'split') {
      const featureBefore = before.map.get(id)
      const polygonsBefore = featureBefore ? polygonParts(featureBefore.geometry) : null
      if (polygonsBefore) expected = holeCountOf(polygonsBefore)
    }
    const result = validateChangedFeature(reader, feature, id, expected)
    afterAreas.set(id, result.area)
  }
  if (op.type === 'split') {
    let holes = 0
    for (const id of changedIds) {
      if (!after.map.has(id)) continue
      holes += holeCountOf(polygonParts(after.map.get(id).geometry))
    }
    if (holes !== baseHoles) fail('拆分后孔洞数量与原要素不一致')
  }

  if (op.type === 'split') {
    checkSplit(reader, before.map.get(selectedId), after, selectedId, op, baseHoles)
    return
  }

  // 面积守恒：共享节点/边的共边调整不得丢失或凭空多出面积。
  // 基线取“所有被改动要素改前面积之和”，与改后之和比较。
  let baseArea = 0
  for (const id of changedIds) {
    if (before.map.has(id)) baseArea += readBefore(id).getArea()
  }
  let sumAfter = 0
  for (const id of changedIds) sumAfter += afterAreas.get(id) || 0
  if (op.type === 'insert') {
    if (Math.abs(sumAfter - baseArea) > INSERT_AREA_REL_TOL * Math.max(baseArea, MIN_AREA)) {
      fail('插入节点不应改变要素面积')
    }
  } else {
    const shared = changedIds.length > 1 || touchesOthers(before, selectedId, op.from)
    if (shared && Math.abs(sumAfter - baseArea) > AREA_REL_TOL * Math.max(baseArea, MIN_AREA)) {
      fail('共边节点调整导致总面积改变（面积丢失或多余）')
    }
  }

  if (op.type === 'move' || op.type === 'delete') {
    const displacement = op.type === 'move'
      ? Math.sqrt((op.to[0] - op.from[0]) ** 2 + (op.to[1] - op.from[1]) ** 2)
      : 0
    checkNeighborPairs(before, after, changedIds, readBefore, readAfter, zone, displacement, op)
  }
}

/** move/delete：除选中要素外是否还有其他要素共享该节点（决定是否要求面积守恒）。 */
function touchesOthers(before, selectedId, p) {
  for (const [id, feature] of before.map) {
    if (id === selectedId) continue
    const bbox = before.scan.get(id) ? before.scan.get(id).bbox : null
    if (!bbox || bbox[0] > p[0] || bbox[2] < p[0] || bbox[1] > p[1] || bbox[3] < p[1]) continue
    if (touchesNode(polygonParts(feature.geometry), p)) return true
  }
  return false
}

/** 拆分覆盖等价：面积和一致、互不重叠、symDifference 为零。 */
function checkSplit(reader, beforeFeature, after, selectedId, op, baseHoles) {
  const original = reader.read(beforeFeature.geometry)
  const originalArea = original.getArea()
  const parts = []
  for (const id of [selectedId, op.newId]) {
    if (!after.map.has(id)) fail('拆分结果缺少组成部分')
    parts.push(reader.read(after.map.get(id).geometry))
  }
  const sum = parts.reduce((acc, g) => acc + g.getArea(), 0)
  if (Math.abs(sum - originalArea) > SPLIT_REL_TOL * Math.max(originalArea, MIN_AREA)) {
    fail('拆分覆盖与原要素不等价（两份面积之和不一致）')
  }
  if (parts.length === 2) {
    const inter = OverlayOp.intersection(parts[0], parts[1]).getArea()
    if (Number.isFinite(inter) && inter > SPLIT_REL_TOL * Math.max(originalArea, MIN_AREA)) {
      fail('拆分结果相互重叠')
    }
  }
  let union = parts[0]
  for (let i = 1; i < parts.length; i += 1) union = OverlayOp.union(union, parts[i])
  const diff = OverlayOp.symDifference(union, original).getArea()
  if (!Number.isFinite(diff) || diff > SPLIT_REL_TOL * Math.max(originalArea, MIN_AREA)) {
    fail('拆分覆盖与原要素不等价（存在缺口或多余区域）')
  }
}

/**
 * 邻区校验（move / delete）：先 bbox 筛出候选，再分三步，全部只做小要素布尔运算：
 *   1) 每个改动要素在变化区矩形内取“扫过区域”（改前 △ 改后）；
 *   2) 成对比较新增重叠：交叠面积增量超过双方扫过面积的 OVERLAP_RATIO → 拒绝
 *      （基线既有重叠保留，误差不放大）；
 *   3) 仅当存在与扫过区域贴近（≤ WIGGLE_TOL 或基线重叠）的对方时，在“局部走廊”
 *      （全部扫过区域外扩）内对改动要素 + 候选邻区做一次总覆盖比较：
 *      并集面积减少超过总扫过面积的 GAP_RATIO → 拒绝（新裂缝）。
 *      用总覆盖而非逐对并集，四面共点等场景的得失由第三方补偿，不会误报；
 *      真外边界（无贴近对方）不检查，允许自由调整。
 */
function checkNeighborPairs(before, after, changedIds, readBefore, readAfter, zone, displacement, op) {
  const changedSet = new Set(changedIds)
  const candidateIds = []
  for (const [id, scan] of before.scan) {
    if (changedSet.has(id) || !scan) continue
    if (envelopesIntersect(scan.bbox, zone)) candidateIds.push(id)
  }
  if (candidateIds.length > MAX_NEIGHBORS) {
    fail(`改动涉及邻区（${candidateIds.length} 个）超出上限 ${MAX_NEIGHBORS}，已中止以节约资源`)
  }

  try {
    checkNeighborsInner(before, after, changedIds, candidateIds, readBefore, readAfter, zone, displacement)
  } catch (error) {
    if (error && typeof error.message === 'string' && error.message.startsWith('校验失败：')) throw error
    fail(`邻区几何计算失败：${error && error.message}（基线或邻区几何可能无效）`)
  }
}

function checkNeighborsInner(before, after, changedIds, candidateIds, readBefore, readAfter, zone, displacement) {
  const reader = new GeoJSONReader()
  const margin = displacement + WIGGLE_TOL + BBOX_PAD

  // 1) 各改动要素的扫过区域（变化区矩形内）
  const zoneRect = rectanglePolygon(zone, reader)
  const sweptGeoms = new Map()
  let sweptTotal = 0
  for (const id of changedIds) {
    const cb = OverlayOp.intersection(readBefore(id), zoneRect)
    const ca = OverlayOp.intersection(readAfter(id), zoneRect)
    if (cb.isEmpty() || ca.isEmpty()) continue
    const geom = OverlayOp.symDifference(cb, ca)
    const area = geom.getArea()
    if (Number.isFinite(area) && area > 0) {
      sweptGeoms.set(id, geom)
      sweptTotal += area
    }
  }
  if (!sweptGeoms.size || sweptTotal <= SWEEP_FLOOR) return

  // 2) 局部走廊 = 全部扫过区域包络并集外扩
  const sweptEnvelopeList = []
  for (const geom of sweptGeoms.values()) sweptEnvelopeList.push(envOf(geom))
  const localRect = rectanglePolygon(expandBbox(unionBbox(sweptEnvelopeList), margin), reader)

  // 3) 局部裁剪：改动要素改前/改后 + 候选邻区（未变）
  const clipBefore = new Map()
  const clipAfter = new Map()
  for (const id of changedIds) {
    clipBefore.set(id, OverlayOp.intersection(readBefore(id), localRect))
    clipAfter.set(id, OverlayOp.intersection(readAfter(id), localRect))
  }
  const clipNeighbor = new Map()
  for (const id of candidateIds) {
    clipNeighbor.set(id, OverlayOp.intersection(readBefore(id), localRect))
  }

  // 4) 成对新增重叠 + 邻接判定
  const scale2 = Math.max(...[...clipBefore.values()].map((g) => g.getArea()), MIN_AREA)
  const guard = SWEEP_FLOOR * scale2
  let anyAdjacent = false
  const sweptOf = (id) => sweptGeoms.get(id) || null
  const pairIds = []
  for (let i = 0; i < changedIds.length; i += 1) {
    for (let j = i + 1; j < changedIds.length; j += 1) pairIds.push([changedIds[i], changedIds[j], true])
    for (const neighborId of candidateIds) pairIds.push([changedIds[i], neighborId, false])
  }
  for (const [aId, bId, bChanged] of pairIds) {
    const aB2 = clipBefore.get(aId)
    const aA2 = clipAfter.get(aId)
    const bB2 = bChanged ? clipBefore.get(bId) : clipNeighbor.get(bId)
    const bA2 = bChanged ? clipAfter.get(bId) : bB2
    const baseOverlap = OverlayOp.intersection(aB2, bB2).getArea()
    const newOverlap = OverlayOp.intersection(aA2, bA2).getArea() - baseOverlap
    if (Number.isFinite(newOverlap) && newOverlap > guard + OVERLAP_RATIO * sweptTotal) {
      fail(`改动（${aId}）与对方（${bId}）产生新增重叠`)
    }
    const sweptA = sweptOf(aId)
    if (!anyAdjacent && sweptA && !bB2.isEmpty() && (
      (Number.isFinite(baseOverlap) && baseOverlap > guard) ||
      DistanceOp.distance(sweptA, bB2) <= WIGGLE_TOL
    )) anyAdjacent = true
  }
  if (!anyAdjacent) return

  // 5) 走廊内总覆盖比较（改动要素 + 候选一起联合，允许第三方补偿）
  let unionBefore = null
  let unionAfter = null
  for (const id of changedIds) {
    unionBefore = unionBefore ? OverlayOp.union(unionBefore, clipBefore.get(id)) : clipBefore.get(id)
    unionAfter = unionAfter ? OverlayOp.union(unionAfter, clipAfter.get(id)) : clipAfter.get(id)
  }
  for (const id of candidateIds) {
    const clip = clipNeighbor.get(id)
    unionBefore = unionBefore ? OverlayOp.union(unionBefore, clip) : clip
    unionAfter = unionAfter ? OverlayOp.union(unionAfter, clip) : clip
  }
  const loss = unionBefore.getArea() - unionAfter.getArea()
  if (Number.isFinite(loss) && loss > guard + GAP_RATIO * sweptTotal) {
    fail('共边调整在邻区走廊内撕出新裂缝（覆盖出现缺口）')
  }
}

function envOf(geometry) {
  const env = geometry.getEnvelopeInternal()
  return [env.getMinX(), env.getMinY(), env.getMaxX(), env.getMaxY()]
}

function rectanglePolygon(rect, reader) {
  return reader.read({
    type: 'Polygon',
    coordinates: [[
      [rect[0], rect[1]], [rect[2], rect[1]], [rect[2], rect[3]], [rect[0], rect[3]], [rect[0], rect[1]]
    ]]
  })
}
