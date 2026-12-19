/*
 * 将单个 GeoJSON 多边形要素导出为 KML 2.2（浏览器 Blob）。
 *
 * 仅接受 Feature + Polygon/MultiPolygon：
 * - 外环按逆时针、内环按顺时针输出（KML/OGC 右手规则）；
 * - 坐标仅输出经度、纬度，所有数值必须是有效范围内的有限数；
 * - 属性仅输出公开字段白名单，其余字段一律忽略；
 * - 所有文本均按 XML 规则转义，并剔除 XML 1.0 不允许的控制字符与孤立代理项。
 */

const KML_MIME = 'application/vnd.google-earth.kml+xml;charset=utf-8'
const KML_NS = 'http://www.opengis.net/kml/2.2'
const PUBLIC_FIELDS = Object.freeze([
  'featureId',
  'code',
  'name',
  'level',
  'provinceCode',
  'provinceName',
  'year',
  'kind'
])
function fail(message) {
  throw new Error(message)
}

function sanitizeXmlText(value) {
  const text = value == null ? '' : String(value)
  let out = ''
  for (const char of text) {
    const code = char.codePointAt(0)
    if (
      code === 0x09 ||
      code === 0x0a ||
      code === 0x0d ||
      (code >= 0x20 && code <= 0xd7ff) ||
      (code >= 0xe000 && code <= 0xfffd) ||
      (code >= 0x10000 && code <= 0x10ffff)
    ) {
      out += char
    }
  }
  return out
}

function escapeXml(value) {
  return sanitizeXmlText(value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&apos;')
}

function readPublicProperties(properties) {
  if (!properties || typeof properties !== 'object' || Array.isArray(properties)) return []
  const entries = []
  for (const field of PUBLIC_FIELDS) {
    const descriptor = Object.getOwnPropertyDescriptor(properties, field)
    if (!descriptor || !('value' in descriptor)) continue
    const value = descriptor.value
    if (value == null) continue
    let text
    if (typeof value === 'string') text = value
    else if (typeof value === 'number') {
      if (!Number.isFinite(value)) continue
      text = String(value)
    } else if (typeof value === 'boolean') text = value ? 'true' : 'false'
    else continue
    entries.push([field, sanitizeXmlText(text)])
  }
  return entries
}

function toLonLat(position) {
  if (!Array.isArray(position) || position.length < 2) fail('几何坐标格式不正确，无法导出 KML。')
  const lon = position[0]
  const lat = position[1]
  if (typeof lon !== 'number' || typeof lat !== 'number' || !Number.isFinite(lon) || !Number.isFinite(lat)) {
    fail('几何坐标不是有效的有限数，无法导出 KML。')
  }
  if (lon < -180 || lon > 180 || lat < -90 || lat > 90) {
    fail('几何坐标超出经纬度范围，无法导出 KML。')
  }
  return [lon, lat]
}

function signedArea(points) {
  let sum = 0
  for (let index = 0; index < points.length; index++) {
    const current = points[index]
    const next = points[(index + 1) % points.length]
    sum += current[0] * next[1] - next[0] * current[1]
  }
  return sum / 2
}

function normalizeRing(rawRing, outer) {
  if (!Array.isArray(rawRing)) fail('几何环数据格式不正确，无法导出 KML。')
  const points = []
  for (const position of rawRing) {
    const point = toLonLat(position)
    const previous = points[points.length - 1]
    if (!previous || previous[0] !== point[0] || previous[1] !== point[1]) points.push(point)
  }
  if (points.length > 1) {
    const first = points[0]
    const last = points[points.length - 1]
    if (first[0] === last[0] && first[1] === last[1]) points.pop()
  }
  if (points.length < 3) fail('几何环至少需要三个不同顶点，无法导出 KML。')
  const area = signedArea(points)
  if (!Number.isFinite(area) || area === 0) fail('几何环面积为零，无法导出 KML。')
  // KML/OGC 规定：外环逆时针（正面积），内环顺时针（负面积）。
  if ((area > 0) !== outer) points.reverse()
  return points
}

function formatNumber(value) {
  if (Object.is(value, -0)) return '0'
  const text = String(value)
  const match = /^(-?)(\d+)(?:\.(\d+))?[eE]([+-]?\d+)$/.exec(text)
  if (!match) return text
  // JS 的 String() 已是最短可往返表示；这里只移动小数点展开指数，
  // 不改变有效数字，避免 toFixed 在末位引入量化误差。
  const sign = match[1]
  const intPart = match[2]
  const fracPart = match[3] || ''
  const exponent = Number(match[4])
  const digits = intPart + fracPart
  const point = intPart.length + exponent
  let out
  if (point <= 0) out = '0.' + '0'.repeat(-point) + digits
  else if (point >= digits.length) out = digits + '0'.repeat(point - digits.length)
  else out = digits.slice(0, point) + '.' + digits.slice(point)
  if (out.includes('.')) out = out.replace(/0+$/, '').replace(/\.$/, '')
  return out === '' || out === '-' ? '0' : out
}

function ringCoordinates(points) {
  const tuples = points.map(point => `${formatNumber(point[0])},${formatNumber(point[1])}`)
  tuples.push(tuples[0])
  return tuples.join(' ')
}

function boundaryXml(tag, points, indent) {
  return [
    `${indent}<${tag}>`,
    `${indent}  <LinearRing>`,
    `${indent}    <coordinates>${ringCoordinates(points)}</coordinates>`,
    `${indent}  </LinearRing>`,
    `${indent}</${tag}>`
  ].join('\n')
}

function polygonXml(coordinates, indent) {
  if (!Array.isArray(coordinates) || coordinates.length === 0) {
    fail('多边形缺少外环，无法导出 KML。')
  }
  const rings = coordinates.map((ring, index) => normalizeRing(ring, index === 0))
  const lines = [`${indent}<Polygon>`]
  const innerIndent = `${indent}  `
  lines.push(boundaryXml('outerBoundaryIs', rings[0], innerIndent))
  for (let index = 1; index < rings.length; index++) {
    lines.push(boundaryXml('innerBoundaryIs', rings[index], innerIndent))
  }
  lines.push(`${indent}</Polygon>`)
  return lines.join('\n')
}

function geometryXml(geometry) {
  if (geometry.type === 'Polygon') {
    return polygonXml(geometry.coordinates, '      ')
  }
  if (!Array.isArray(geometry.coordinates) || geometry.coordinates.length === 0) {
    fail('多部件多边形缺少几何数据，无法导出 KML。')
  }
  const polygons = geometry.coordinates.map(coordinates => polygonXml(coordinates, '          '))
  return [
    '      <MultiGeometry>',
    ...polygons,
    '      </MultiGeometry>'
  ].join('\n')
}

/**
 * 将单个 GeoJSON Feature（Polygon / MultiPolygon）转换为 KML 2.2 的浏览器 Blob。
 * @param {object} feature GeoJSON Feature
 * @returns {Blob}
 */
export function kmlBlob(feature) {
  if (!feature || typeof feature !== 'object' || feature.type !== 'Feature') {
    fail('仅支持 GeoJSON Feature 导出 KML。')
  }
  const geometry = feature.geometry
  if (
    !geometry ||
    typeof geometry !== 'object' ||
    (geometry.type !== 'Polygon' && geometry.type !== 'MultiPolygon')
  ) {
    fail('仅支持 Polygon 或 MultiPolygon 几何导出 KML。')
  }

  const propertiesDescriptor = Object.getOwnPropertyDescriptor(feature, 'properties')
  const properties = propertiesDescriptor && 'value' in propertiesDescriptor
    ? propertiesDescriptor.value
    : null
  const entries = readPublicProperties(properties)
  const values = new Map(entries)
  const rawName = values.get('name')
  const name = rawName && rawName.trim()
    ? rawName
    : (values.get('featureId') || values.get('code') || '未命名')

  const lines = [
    '<?xml version="1.0" encoding="UTF-8"?>',
    `<kml xmlns="${KML_NS}">`,
    '  <Document>',
    '    <Placemark>',
    `      <name>${escapeXml(name)}</name>`
  ]
  if (entries.length) {
    lines.push('      <ExtendedData>')
    for (const [field, value] of entries) {
      lines.push(`        <Data name="${escapeXml(field)}"><value>${escapeXml(value)}</value></Data>`)
    }
    lines.push('      </ExtendedData>')
  }
  lines.push(geometryXml(geometry))
  lines.push('    </Placemark>')
  lines.push('  </Document>')
  lines.push('</kml>')
  lines.push('')

  return new Blob([lines.join('\n')], { type: KML_MIME })
}
