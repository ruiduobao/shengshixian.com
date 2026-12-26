/*
 * 协作修订页专用的 GeoJSON 几何工具（无第三方依赖）。
 * 仅处理 Polygon / MultiPolygon；所有坐标按 [经度, 纬度] 处理。
 */

/** 单个要素允许进入在线完整预览/编辑路径的坐标点上限（含环闭合点）。 */
export const MAX_EDITABLE_POSITIONS = 20000

function isFiniteNumber(value) {
  return typeof value === 'number' && Number.isFinite(value)
}

function isPosition(value) {
  return Array.isArray(value) && value.length >= 2 && isFiniteNumber(value[0]) && isFiniteNumber(value[1])
}

function samePosition(a, b) {
  return Array.isArray(a) && Array.isArray(b) && a[0] === b[0] && a[1] === b[1]
}

function roundPosition(position) {
  return [Number(Number(position[0]).toFixed(6)), Number(Number(position[1]).toFixed(6))]
}

export function cloneGeometry(geometry) {
  if (!geometry) return null
  try {
    return JSON.parse(JSON.stringify(geometry))
  } catch (error) {
    return null
  }
}

function normalizeRings(coordinates) {
  if (!Array.isArray(coordinates)) return []
  return coordinates.map((ring) => {
    if (!Array.isArray(ring)) return []
    return ring.filter(isPosition).map((position) => [Number(position[0]), Number(position[1])])
  })
}

/**
 * 把 Polygon / MultiPolygon 统一成 [[ring, ...], ...] 的多边形数组。
 * 无效环会被过滤，坐标只保留经度、纬度。
 */
export function extractPolygons(geometry) {
  if (!geometry || typeof geometry !== 'object') return []
  if (geometry.type === 'Polygon') {
    const rings = normalizeRings(geometry.coordinates).filter((ring) => ring.length >= 3)
    return rings.length ? [rings] : []
  }
  if (geometry.type === 'MultiPolygon') {
    if (!Array.isArray(geometry.coordinates)) return []
    return geometry.coordinates
      .map((polygon) => normalizeRings(polygon).filter((ring) => ring.length >= 3))
      .filter((polygon) => polygon.length > 0)
  }
  return []
}

export function ringArea(ring) {
  if (!Array.isArray(ring) || ring.length < 3) return 0
  let sum = 0
  for (let i = 0; i < ring.length; i += 1) {
    const current = ring[i]
    const next = ring[(i + 1) % ring.length]
    sum += current[0] * next[1] - next[0] * current[1]
  }
  return Math.abs(sum) / 2
}

function uniqueRingPoints(ring) {
  if (!Array.isArray(ring) || !ring.length) return []
  const points = []
  for (const position of ring) {
    if (!isPosition(position)) continue
    const point = [Number(position[0]), Number(position[1])]
    if (!points.length || !samePosition(points[points.length - 1], point)) {
      points.push(point)
    }
  }
  if (points.length > 1 && samePosition(points[0], points[points.length - 1])) {
    points.pop()
  }
  return points
}

function closeRing(points) {
  if (!Array.isArray(points) || !points.length) return []
  const closed = points.map((point) => [Number(point[0]), Number(point[1])])
  if (closed.length && !samePosition(closed[0], closed[closed.length - 1])) {
    closed.push([closed[0][0], closed[0][1]])
  }
  return closed
}

export function geometryBbox(geometry) {
  const polygons = extractPolygons(geometry)
  let minLon = Infinity
  let minLat = Infinity
  let maxLon = -Infinity
  let maxLat = -Infinity
  for (const polygon of polygons) {
    for (const ring of polygon) {
      for (const position of ring) {
        if (position[0] < minLon) minLon = position[0]
        if (position[0] > maxLon) maxLon = position[0]
        if (position[1] < minLat) minLat = position[1]
        if (position[1] > maxLat) maxLat = position[1]
      }
    }
  }
  if (!Number.isFinite(minLon) || !Number.isFinite(minLat)) return null
  if (!Number.isFinite(maxLon) || !Number.isFinite(maxLat)) return null
  return [minLon, minLat, maxLon, maxLat]
}

/** 返回未闭合环的总坐标点数（不含重复的闭合点）。 */
export function geometryVertexCount(geometry) {
  const polygons = extractPolygons(geometry)
  let total = 0
  for (const polygon of polygons) {
    for (const ring of polygon) {
      total += uniqueRingPoints(ring).length
    }
  }
  return total
}

/**
 * 零拷贝结构探测：只读取 Polygon/MultiPolygon 外层与环数组长度，
 * 不复制坐标、不做 normalize/投影、不生成路径或 JSON。
 * 用于在超限巨型几何上先做降级判断，避免同步生成超大 SVG path 与完整统计分配。
 * 对通过 native 校验的原始几何，positionCount / maxRingPositions 与
 * geometryStructureStats 的对应字段一致；未对环内每个坐标做单独校验。
 */
export function probeGeometryStructure(geometry, maxPositions = MAX_EDITABLE_POSITIONS) {
  const result = {
    polygonCount: 0,
    ringCount: 0,
    holeCount: 0,
    positionCount: 0,
    maxRingPositions: 0,
    exceeded: false
  }
  if (!geometry || typeof geometry !== 'object') return result
  let polygons = null
  if (geometry.type === 'Polygon') {
    if (!Array.isArray(geometry.coordinates)) return result
    polygons = [geometry.coordinates]
  } else if (geometry.type === 'MultiPolygon') {
    if (!Array.isArray(geometry.coordinates)) return result
    polygons = geometry.coordinates
  } else {
    return result
  }
  for (const polygon of polygons) {
    if (!Array.isArray(polygon)) continue
    let validRings = 0
    for (const ring of polygon) {
      if (!Array.isArray(ring) || ring.length < 3) continue
      validRings += 1
      result.ringCount += 1
      result.positionCount += ring.length
      if (ring.length > result.maxRingPositions) result.maxRingPositions = ring.length
    }
    if (validRings > 0) {
      result.polygonCount += 1
      result.holeCount += validRings - 1
    }
  }
  const limit = Number.isFinite(maxPositions) ? maxPositions : MAX_EDITABLE_POSITIONS
  result.exceeded = result.positionCount > limit
  return result
}

/** 统计多边形、环、孔洞、坐标点与最大单环顶点数，用于编辑上限判断与界面展示。 */
export function geometryStructureStats(geometry) {
  const polygons = extractPolygons(geometry)
  let ringCount = 0
  let holeCount = 0
  let positionCount = 0
  let vertexCount = 0
  let maxRingPositions = 0
  for (const polygon of polygons) {
    ringCount += polygon.length
    holeCount += Math.max(0, polygon.length - 1)
    for (const ring of polygon) {
      positionCount += ring.length
      if (ring.length > maxRingPositions) maxRingPositions = ring.length
      vertexCount += uniqueRingPoints(ring).length
    }
  }
  return {
    polygonCount: polygons.length,
    ringCount,
    holeCount,
    positionCount,
    vertexCount,
    maxRingPositions
  }
}

function simplifyOpen(points, tolerance) {
  const count = points.length
  if (count <= 2) return points.map((point) => [point[0], point[1]])
  const keep = new Uint8Array(count)
  keep[0] = 1
  keep[count - 1] = 1
  const toleranceSq = tolerance * tolerance
  const stack = [[0, count - 1]]

  while (stack.length) {
    const [start, end] = stack.pop()
    const ax = points[start][0]
    const ay = points[start][1]
    const bx = points[end][0]
    const by = points[end][1]
    const dx = bx - ax
    const dy = by - ay
    const lengthSq = dx * dx + dy * dy
    let maxDistSq = -1
    let maxIndex = -1

    for (let i = start + 1; i < end; i += 1) {
      const px = points[i][0]
      const py = points[i][1]
      let distSq
      if (lengthSq === 0) {
        distSq = (px - ax) * (px - ax) + (py - ay) * (py - ay)
      } else {
        let t = ((px - ax) * dx + (py - ay) * dy) / lengthSq
        if (t < 0) t = 0
        else if (t > 1) t = 1
        const qx = ax + t * dx
        const qy = ay + t * dy
        distSq = (px - qx) * (px - qx) + (py - qy) * (py - qy)
      }
      if (distSq > maxDistSq) {
        maxDistSq = distSq
        maxIndex = i
      }
    }

    if (maxIndex > -1 && maxDistSq > toleranceSq) {
      keep[maxIndex] = 1
      stack.push([start, maxIndex], [maxIndex, end])
    }
  }

  const result = []
  for (let i = 0; i < count; i += 1) {
    if (keep[i]) result.push([points[i][0], points[i][1]])
  }
  return result
}

function simplifyClosedRing(points, tolerance) {
  const unique = uniqueRingPoints(points)
  const count = unique.length
  if (count <= 3) return unique.map((point) => [point[0], point[1]])

  // 以离起点最远的顶点为另一个锚点，拆成两段简化，避免闭合边上的形状丢失。
  let anchor = 1
  let maxDistSq = -1
  for (let i = 1; i < count; i += 1) {
    const dx = unique[i][0] - unique[0][0]
    const dy = unique[i][1] - unique[0][1]
    const distSq = dx * dx + dy * dy
    if (distSq > maxDistSq) {
      maxDistSq = distSq
      anchor = i
    }
  }

  const firstPart = simplifyOpen(unique.slice(0, anchor + 1), tolerance)
  const secondPart = simplifyOpen(unique.slice(anchor).concat([[unique[0][0], unique[0][1]]]), tolerance)
  const merged = firstPart.concat(secondPart.slice(1))
  if (merged.length > 1 && samePosition(merged[0], merged[merged.length - 1])) {
    merged.pop()
  }
  return merged
}

function ensureMinRingPoints(original, simplified, minPoints) {
  if (simplified.length >= minPoints) return simplified
  const result = simplified.map((point) => [point[0], point[1]])
  const used = new Set(result.map((point) => `${point[0]},${point[1]}`))
  const step = Math.max(1, Math.floor(original.length / minPoints))
  for (let i = 0; i < original.length && result.length < minPoints; i += step) {
    const key = `${original[i][0]},${original[i][1]}`
    if (!used.has(key)) {
      used.add(key)
      result.push([original[i][0], original[i][1]])
    }
  }
  for (let i = 0; i < original.length && result.length < minPoints; i += 1) {
    const key = `${original[i][0]},${original[i][1]}`
    if (!used.has(key)) {
      used.add(key)
      result.push([original[i][0], original[i][1]])
    }
  }
  return result
}

/**
 * 仅用于地图背景/周边要素的预览简化：只减少环内顶点，
 * 绝不删除任何多边形、外环或孔洞。编辑与提交始终使用完整原始几何。
 */
export function buildPreviewGeometry(geometry, maxVertices = 400) {
  const polygons = extractPolygons(geometry)
  if (!polygons.length) return null
  const isMulti = geometry && geometry.type === 'MultiPolygon'
  const prepared = polygons.map((polygon) =>
    polygon.map((ring) => uniqueRingPoints(ring))
  )

  let minLon = Infinity
  let minLat = Infinity
  let maxLon = -Infinity
  let maxLat = -Infinity
  for (const polygon of prepared) {
    for (const ring of polygon) {
      for (const point of ring) {
        if (point[0] < minLon) minLon = point[0]
        if (point[0] > maxLon) maxLon = point[0]
        if (point[1] < minLat) minLat = point[1]
        if (point[1] > maxLat) maxLat = point[1]
      }
    }
  }
  const span = Math.sqrt((maxLon - minLon) ** 2 + (maxLat - minLat) ** 2)
  const diagonal = Number.isFinite(span) && span > 0 ? span : 1
  const target = Math.max(12, Number(maxVertices) || 400)

  const countAt = (tolerance) => {
    let total = 0
    for (const polygon of prepared) {
      for (const ring of polygon) {
        if (ring.length <= 3) {
          total += ring.length
          continue
        }
        const simplified = simplifyClosedRing(ring, tolerance)
        total += Math.max(3, Math.min(ring.length, simplified.length))
      }
    }
    return total
  }

  let tolerance = 0
  if (countAt(0) > target) {
    let low = 0
    let high = diagonal
    for (let iteration = 0; iteration < 20; iteration += 1) {
      const mid = (low + high) / 2
      if (countAt(mid) > target) low = mid
      else high = mid
    }
    tolerance = high
  }

  const coordinates = prepared.map((polygon) =>
    polygon.map((ring) => {
      if (ring.length <= 3) return closeRing(ring.map(roundPosition))
      const simplified = simplifyClosedRing(ring, tolerance)
      const ensured = ensureMinRingPoints(ring, simplified, 3)
      return closeRing(ensured.map(roundPosition))
    })
  )

  return {
    type: isMulti ? 'MultiPolygon' : 'Polygon',
    coordinates: isMulti ? coordinates : coordinates[0]
  }
}

/** 提交前校验几何（与本地服务端提案接口的 Polygon/MultiPolygon 约束一致）。 */
export function validateGeometryForSubmit(geometry) {
  if (!geometry || typeof geometry !== 'object') return '缺少边界几何'
  if (geometry.type !== 'Polygon' && geometry.type !== 'MultiPolygon') {
    return '几何类型仅支持 Polygon 或 MultiPolygon'
  }
  const polygons =
    geometry.type === 'Polygon' ? [geometry.coordinates] : geometry.coordinates
  if (!Array.isArray(polygons) || !polygons.length) return '多边形必须至少包含一个环'

  let totalPositions = 0
  for (const polygon of polygons) {
    if (!Array.isArray(polygon) || !polygon.length) return '多边形必须至少包含一个环'
    for (const ring of polygon) {
      if (!Array.isArray(ring) || ring.length < 4) return '每个环至少需要 4 个坐标点'
      for (const position of ring) {
        if (!Array.isArray(position) || (position.length !== 2 && position.length !== 3)) {
          return '坐标点格式无效'
        }
        if (!isFiniteNumber(position[0]) || !isFiniteNumber(position[1])) {
          return '坐标必须为有限数值'
        }
        if (position[0] < -180 || position[0] > 180 || position[1] < -90 || position[1] > 90) {
          return '坐标超出经纬度范围'
        }
      }
      const first = ring[0]
      const last = ring[ring.length - 1]
      if (first[0] !== last[0] || first[1] !== last[1]) return '环的首尾坐标必须闭合'
      totalPositions += ring.length
      if (totalPositions > 100000) return '几何坐标点过多'
    }
  }
  return null
}

/**
 * 生成固定的投影视图：保持经度按纬度余弦缩放，并为交互留出边距。
 */
export function createView(geometry, width = 1000, height = 620, padding = 44) {
  const bbox = geometryBbox(geometry)
  if (!bbox) return null
  const [minLon, minLat, maxLon, maxLat] = bbox
  let spanLon = maxLon - minLon
  let spanLat = maxLat - minLat
  if (!Number.isFinite(spanLon) || spanLon <= 0) spanLon = 0.002
  if (!Number.isFinite(spanLat) || spanLat <= 0) spanLat = 0.002

  const middleLat = (minLat + maxLat) / 2
  let cosLat = Math.cos((middleLat * Math.PI) / 180)
  if (!Number.isFinite(cosLat) || cosLat < 0.1) cosLat = 0.1

  const worldWidth = Math.max(spanLon * cosLat, 0.000001)
  const worldHeight = Math.max(spanLat, 0.000001)
  const innerWidth = Math.max(width - padding * 2, 1)
  const innerHeight = Math.max(height - padding * 2, 1)
  let scale = Math.min(innerWidth / worldWidth, innerHeight / worldHeight)
  if (!Number.isFinite(scale) || scale <= 0) scale = 1

  const drawWidth = worldWidth * scale
  const drawHeight = worldHeight * scale
  const offsetX = padding + (innerWidth - drawWidth) / 2
  const offsetY = padding + (innerHeight - drawHeight) / 2

  return {
    bbox: [minLon, minLat, maxLon, maxLat],
    width,
    height,
    padding,
    scale,
    cosLat,
    project(lon, lat) {
      return {
        x: offsetX + (lon - minLon) * cosLat * scale,
        y: offsetY + (maxLat - lat) * scale
      }
    },
    unproject(x, y) {
      return {
        lon: minLon + (x - offsetX) / (cosLat * scale),
        lat: maxLat - (y - offsetY) / scale
      }
    }
  }
}

export function geometryToPath(geometry, view) {
  if (!view) return ''
  const polygons = extractPolygons(geometry)
  if (!polygons.length) return ''
  const parts = []
  for (const polygon of polygons) {
    for (const ring of polygon) {
      if (!ring.length) continue
      for (let i = 0; i < ring.length; i += 1) {
        const point = view.project(ring[i][0], ring[i][1])
        parts.push(`${i === 0 ? 'M' : 'L'}${point.x.toFixed(2)} ${point.y.toFixed(2)}`)
      }
      parts.push('Z')
    }
  }
  return parts.join('')
}

/** 周边要素仅做低精度采样，用于地图背景参照，减少渲染压力。 */
export function geometryToCoarsePath(geometry, view, maxPerRing = 18) {
  if (!view) return ''
  const polygons = extractPolygons(geometry)
  if (!polygons.length) return ''
  const parts = []
  for (const polygon of polygons) {
    for (const ring of polygon) {
      const unique = uniqueRingPoints(ring)
      const count = unique.length
      if (count < 3) continue
      const step = Math.max(1, Math.ceil(count / maxPerRing))
      let started = false
      for (let i = 0; i < count; i += step) {
        const point = view.project(unique[i][0], unique[i][1])
        parts.push(`${started ? 'L' : 'M'}${point.x.toFixed(1)} ${point.y.toFixed(1)}`)
        started = true
      }
      if (started) parts.push('Z')
    }
  }
  return parts.join('')
}

export function formatBbox(bbox) {
  if (!bbox) return '—'
  const [minLon, minLat, maxLon, maxLat] = bbox
  const lonLabel = (value) => `${Math.abs(value).toFixed(2)}°${value >= 0 ? 'E' : 'W'}`
  const latLabel = (value) => `${Math.abs(value).toFixed(2)}°${value >= 0 ? 'N' : 'S'}`
  return `${lonLabel(minLon)}–${lonLabel(maxLon)}，${latLabel(minLat)}–${latLabel(maxLat)}`
}

export function formatCoordinate(longitude, latitude) {
  if (!isFiniteNumber(longitude) || !isFiniteNumber(latitude)) return '—'
  return `${Number(longitude).toFixed(4)}°, ${Number(latitude).toFixed(4)}°`
}
