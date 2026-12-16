/*
 * 协作修订（/api/reviews）相关的安全校验。
 * 修订提案来自 API 的不可信数据：几何建议必须经过严格白名单校验后才能叠加渲染；
 * 属性修订仅作为文本展示，绝不作为 HTML 注入。
 */

const MAX_GEOMETRY_STRING = 2_000_000
const MAX_POINTS = 120_000
const MAX_POLYGONS = 3_000
const MAX_RINGS = 4_000

export function proposalFeatureId(proposal) {
  if (!proposal || typeof proposal !== 'object') return ''
  const id = proposal.featureId ?? proposal.targetFeatureId
  return id == null ? '' : String(id)
}

export function isGeometryField(field) {
  const name = String(field == null ? '' : field).trim().toLowerCase()
  if (!name) return false
  return /^(geometry|geom|the_geom|wkb_geometry|shape|boundary|outline|geo)$/u.test(name) || name.includes('geom')
}

export function looksLikeGeometry(value) {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    return typeof value.type === 'string' && ('coordinates' in value || value.type === 'GeometryCollection' || value.type === 'Feature')
  }
  if (typeof value === 'string') {
    const head = value.trim().slice(0, 400)
    return head.startsWith('{') && /"type"\s*:/.test(head) && (/"coordinates"\s*:/.test(head) || /"geometry"\s*:/.test(head))
  }
  return false
}

export function isGeometryProposal(proposal) {
  if (!proposal) return false
  if (isGeometryField(proposal.field)) return true
  return looksLikeGeometry(proposal.newValue)
}

function fail(reason) {
  return { ok: false, reason }
}

function markExterior(ring) {
  let area = 0
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    area += ring[j][0] * ring[i][1] - ring[i][0] * ring[j][1]
  }
  return area / 2
}

function sanitizeRing(ring) {
  if (!Array.isArray(ring) || ring.length < 4) return { error: '环顶点不足' }
  if (ring.length > MAX_POINTS) return { error: '单个环顶点数量超出限制' }
  const out = []
  for (const pos of ring) {
    if (!Array.isArray(pos) || pos.length < 2) return { error: '坐标格式无效' }
    const lon = pos[0]
    const lat = pos[1]
    if (typeof lon !== 'number' || typeof lat !== 'number' || !Number.isFinite(lon) || !Number.isFinite(lat)) {
      return { error: '坐标包含非数值' }
    }
    // 限定在中国及近海范围内，避免异常坐标把地图带离视野
    if (lon < 60 || lon > 150 || lat < 0 || lat > 60) return { error: '坐标超出中国范围' }
    const last = out[out.length - 1]
    if (last && last[0] === lon && last[1] === lat) continue
    out.push([lon, lat])
  }
  if (out.length < 3) return { error: '环顶点不足' }
  const first = out[0]
  const last = out[out.length - 1]
  if (first[0] !== last[0] || first[1] !== last[1]) out.push([first[0], first[1]])
  if (out.length < 4) return { error: '环未正确闭合' }
  if (!(Math.abs(markExterior(out)) > 1e-13)) return { error: '环面积为零' }
  return { ring: out }
}

/**
 * 严格校验并净化几何建议。
 * @returns {{ok: true, geometry: object, points: number} | {ok: false, reason: string}}
 */
export function validateGeometrySuggestion(value) {
  let object = value
  if (typeof value === 'string') {
    if (value.length > MAX_GEOMETRY_STRING) return fail('几何数据过大')
    const trimmed = value.trim()
    if (!trimmed.startsWith('{')) return fail('不是有效的几何 JSON')
    try {
      object = JSON.parse(trimmed)
    } catch {
      return fail('几何 JSON 解析失败')
    }
  }
  if (!object || typeof object !== 'object' || Array.isArray(object)) return fail('几何格式无效')

  let geometry = object
  if (object.type === 'Feature') {
    geometry = object.geometry
    if (!geometry || typeof geometry !== 'object' || Array.isArray(geometry)) return fail('缺少几何对象')
  }
  const type = geometry.type
  let polygons
  if (type === 'Polygon') {
    polygons = [geometry.coordinates]
  } else if (type === 'MultiPolygon') {
    polygons = geometry.coordinates
  } else if (geometry.geometry && typeof geometry.geometry === 'object') {
    // 兼容 { geometry: { type, coordinates } } 形式
    return validateGeometrySuggestion(geometry)
  } else {
    return fail('仅支持 Polygon / MultiPolygon 几何')
  }
  if (!Array.isArray(polygons) || !polygons.length) return fail('缺少面坐标')
  if (polygons.length > MAX_POLYGONS) return fail('面数量超出限制')

  let points = 0
  const outPolygons = []
  for (const polygon of polygons) {
    if (!Array.isArray(polygon) || !polygon.length) return fail('面结构无效')
    if (polygon.length > MAX_RINGS) return fail('环数量超出限制')
    const outRings = []
    for (let ringIndex = 0; ringIndex < polygon.length; ringIndex++) {
      const ring = polygon[ringIndex]
      if (!Array.isArray(ring)) return fail('环结构无效')
      if (points + ring.length > MAX_POINTS) return fail('顶点数量超出限制')
      const result = sanitizeRing(ring)
      if (result.error) return fail(result.error)
      points += result.ring.length
      if (ringIndex > 0 && points > MAX_POINTS) return fail('顶点数量超出限制')
      outRings.push(result.ring)
    }
    outPolygons.push(outRings)
  }
  if (!outPolygons.length) return fail('缺少面坐标')
  return {
    ok: true,
    geometry: {
      type,
      coordinates: type === 'Polygon' ? outPolygons[0] : outPolygons
    },
    points
  }
}

/**
 * 综合后端校验标记与本地安全校验：
 * - 后端标记 geometryVerified === false 的建议一律不叠加；
 * - 仅当本地白名单校验通过时才允许渲染。
 */
export function geometryGate(proposal) {
  if (!proposal) return { applicable: false, ok: false, reason: '无效的修订记录' }
  const warning = proposal.geometryWarning ? String(proposal.geometryWarning) : ''
  if (proposal.geometryVerified === false) {
    return { applicable: false, ok: false, reason: warning || '后端几何校验未通过，未叠加' }
  }
  const check = validateGeometrySuggestion(proposal.newValue)
  if (!check.ok) {
    return { applicable: false, ok: false, reason: `本地安全校验未通过：${check.reason}` }
  }
  return { applicable: true, ok: true, geometry: check.geometry, points: check.points, warning }
}
