/**
 * 单区 Shapefile 导出。
 *
 * 输入为来自地图接口的单个 GeoJSON Feature（不可信数据）。输出为真实、可被
 * GDAL/QGIS 读取的 Shapefile ZIP Blob，包含同一基名的 .shp/.shx/.dbf/.prj/.cpg。
 *
 * 约定：
 * - 仅接受 Polygon / MultiPolygon，坐标系为 WGS84（经度 [-180, 180]，纬度 [-90, 90]）。
 * - 属性按白名单输出；其余属性一律忽略，避免把接口返回的任意内容写入文件。
 * - Shapefile 规范要求外环顺时针、洞环逆时针；输入 GeoJSON 的环绕方向不作要求，
 *   输出时统一校正。
 * - 文本统一使用 UTF-8，并通过 .cpg 声明。
 */
import { strToU8, zipSync } from 'fflate'

const SHAPE_TYPE_POLYGON = 5
const WGS84_PRJ = 'GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",SPHEROID["WGS_1984",6378137.0,298.257223563]],PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]]'

// DBF 字段名最多 10 个 ASCII 字节。除 provinceCode/provinceName 外均使用与 GeoJSON
// 属性同名的字段名；这两个字段使用不超过 10 字节的缩写。
const WHITELIST_FIELDS = [
  { key: 'featureId', dbf: 'featureId', width: 64 },
  { key: 'code', dbf: 'code', width: 32 },
  { key: 'name', dbf: 'name', width: 128 },
  { key: 'level', dbf: 'level', width: 16 },
  { key: 'provinceCode', dbf: 'provinceCd', width: 32 },
  { key: 'provinceName', dbf: 'provinceNm', width: 128 },
  { key: 'year', dbf: 'year', width: 8 },
  { key: 'kind', dbf: 'kind', width: 32 }
]

function fail(message) {
  throw new Error(message)
}

function cleanProperties(raw) {
  if (raw == null || typeof raw !== 'object' || Array.isArray(raw)) {
    fail('返回的区划属性格式不正确，无法导出。')
  }
  const properties = {}
  for (const field of WHITELIST_FIELDS) {
    const value = raw[field.key]
    if (value != null) {
      const kind = typeof value
      if (kind !== 'string' && kind !== 'number' && kind !== 'boolean') {
        fail('返回的区划属性格式不正确，无法导出。')
      }
      if (kind === 'number' && !Number.isFinite(value)) {
        fail('返回的区划属性格式不正确，无法导出。')
      }
    }
    properties[field.key] = value == null ? null : value
  }
  return properties
}

function signedArea2(points) {
  // points 已闭合（首尾相同），这里只累加相邻点叉积，不重复计算最后一段。
  let sum = 0
  for (let i = 0; i < points.length - 1; i++) {
    const [x1, y1] = points[i]
    const [x2, y2] = points[i + 1]
    sum += x1 * y2 - x2 * y1
  }
  return sum
}

function normalizeRing(rawRing) {
  if (!Array.isArray(rawRing)) fail('返回的区划几何格式不正确，请稍后重试。')
  const points = []
  for (const position of rawRing) {
    if (!Array.isArray(position) || position.length < 2) {
      fail('返回的区划几何格式不正确，请稍后重试。')
    }
    const x = position[0]
    const y = position[1]
    if (typeof x !== 'number' || typeof y !== 'number' || !Number.isFinite(x) || !Number.isFinite(y)) {
      fail('返回的区划几何坐标无效，请稍后重试。')
    }
    if (x < -180 || x > 180 || y < -90 || y > 90) {
      fail('返回的区划几何坐标超出 WGS84 范围，无法导出。')
    }
    points.push([x, y])
  }
  if (points.length) {
    const first = points[0]
    const last = points[points.length - 1]
    if (first[0] !== last[0] || first[1] !== last[1]) points.push([first[0], first[1]])
  }
  if (points.length < 4) {
    fail('返回的区划几何环无效：至少需要 3 个不同顶点。')
  }
  const area2 = signedArea2(points)
  if (area2 === 0) {
    fail('返回的区划几何环无效：面积为零。')
  }
  return { points, area2 }
}

function orientRing(points, area2, clockwise) {
  // 标准平面坐标（x 向右、y 向上）下，叉积和为正表示逆时针，为负表示顺时针。
  const isClockwise = area2 < 0
  if (isClockwise === clockwise) return points
  return points.slice().reverse()
}

function normalizePolygon(rawPolygon) {
  if (!Array.isArray(rawPolygon) || rawPolygon.length === 0) {
    fail('返回的区划几何格式不正确，请稍后重试。')
  }
  const rings = []
  for (let index = 0; index < rawPolygon.length; index++) {
    const { points, area2 } = normalizeRing(rawPolygon[index])
    // Shapefile：外环（第一个环）顺时针，洞环逆时针。
    rings.push(orientRing(points, area2, index === 0))
  }
  return rings
}

function normalizeGeometry(geometry) {
  if (geometry == null || typeof geometry !== 'object' || Array.isArray(geometry)) {
    fail('返回的区划几何格式不正确，请稍后重试。')
  }
  if (geometry.type !== 'Polygon' && geometry.type !== 'MultiPolygon') {
    fail('仅支持导出 Polygon / MultiPolygon 区划。')
  }
  if (!Array.isArray(geometry.coordinates)) {
    fail('返回的区划几何格式不正确，请稍后重试。')
  }
  const polygons = geometry.type === 'Polygon' ? [geometry.coordinates] : geometry.coordinates
  if (polygons.length === 0) {
    fail('返回的区划几何为空，无法导出。')
  }
  const rings = []
  for (const polygon of polygons) {
    for (const ring of normalizePolygon(polygon)) rings.push(ring)
  }
  if (!rings.length) fail('返回的区划几何为空，无法导出。')
  return rings
}

function writeMainHeader(view, fileLengthWords, bbox) {
  view.setUint32(0, 9994, false) // File code (big endian)
  // 4..23: five unused big-endian 32-bit integers, already zero.
  view.setUint32(24, fileLengthWords, false)
  view.setUint32(28, 1000, true) // Version
  view.setUint32(32, SHAPE_TYPE_POLYGON, true)
  view.setFloat64(36, bbox.minX, true)
  view.setFloat64(44, bbox.minY, true)
  view.setFloat64(52, bbox.maxX, true)
  view.setFloat64(60, bbox.maxY, true)
  // 68..99: Z/M ranges, all zero.
}

function buildShp(rings, parts, numPoints, bbox) {
  const contentBytes = 4 + 32 + 4 + 4 + 4 * parts.length + 16 * numPoints
  const totalBytes = 100 + 8 + contentBytes
  const bytes = new Uint8Array(totalBytes)
  const view = new DataView(bytes.buffer)
  writeMainHeader(view, totalBytes / 2, bbox)

  // Record header: record number and content length in 16-bit words (big endian).
  view.setUint32(100, 1, false)
  view.setUint32(104, contentBytes / 2, false)

  let offset = 108
  view.setUint32(offset, SHAPE_TYPE_POLYGON, true)
  offset += 4
  view.setFloat64(offset, bbox.minX, true)
  offset += 8
  view.setFloat64(offset, bbox.minY, true)
  offset += 8
  view.setFloat64(offset, bbox.maxX, true)
  offset += 8
  view.setFloat64(offset, bbox.maxY, true)
  offset += 8
  view.setUint32(offset, parts.length, true)
  offset += 4
  view.setUint32(offset, numPoints, true)
  offset += 4
  for (const part of parts) {
    view.setUint32(offset, part, true)
    offset += 4
  }
  for (const ring of rings) {
    for (const [x, y] of ring) {
      view.setFloat64(offset, x, true)
      offset += 8
      view.setFloat64(offset, y, true)
      offset += 8
    }
  }
  return { bytes, contentWords: contentBytes / 2 }
}

function buildShx(contentWords, bbox) {
  const bytes = new Uint8Array(100 + 8)
  const view = new DataView(bytes.buffer)
  writeMainHeader(view, bytes.length / 2, bbox)
  // Single record: offset is the byte offset of the SHP record header (100) in words.
  view.setUint32(100, 50, false)
  view.setUint32(104, contentWords, false)
  return bytes
}

function encodeFixedUtf8(text, width) {
  const encoded = strToU8(text)
  const out = new Uint8Array(width)
  out.fill(0x20)
  if (!encoded.length) return out
  let length = Math.min(encoded.length, width)
  if (encoded.length > width) {
    // 不要在 UTF-8 多字节字符中间截断。
    while (length > 0 && (encoded[length] & 0xc0) === 0x80) length--
  }
  out.set(encoded.subarray(0, length), 0)
  return out
}

function dbfText(value) {
  if (value == null) return ''
  let text
  if (typeof value === 'string') text = value
  else if (typeof value === 'number') text = String(value)
  else if (typeof value === 'boolean') text = value ? 'true' : 'false'
  else fail('返回的区划属性格式不正确，无法导出。')
  // DBF 是定长二进制记录，避免控制字符破坏记录边界。
  return text.replace(/[\u0000-\u001f\u007f]/g, ' ')
}

function buildDbf(properties) {
  const headerLength = 32 + 32 * WHITELIST_FIELDS.length + 1
  const recordLength = 1 + WHITELIST_FIELDS.reduce((sum, field) => sum + field.width, 0)
  const bytes = new Uint8Array(headerLength + recordLength + 1)
  const view = new DataView(bytes.buffer)

  const now = new Date()
  view.setUint8(0, 0x03) // dBASE III without memo
  view.setUint8(1, (now.getUTCFullYear() - 1900) & 0xff)
  view.setUint8(2, now.getUTCMonth() + 1)
  view.setUint8(3, now.getUTCDate())
  view.setUint32(4, 1, true) // number of records
  view.setUint16(8, headerLength, true)
  view.setUint16(10, recordLength, true)
  // Bytes 12..31: reserved / incomplete transaction / encryption / MDX / language driver, zero.

  let offset = 32
  for (const field of WHITELIST_FIELDS) {
    const nameBytes = strToU8(field.dbf)
    if (!nameBytes.length || nameBytes.length > 10) fail('内部错误：DBF 字段名超出长度限制。')
    bytes.set(nameBytes, offset)
    // Bytes 11..15 (field name terminator + 4 reserved bytes) remain zero.
    bytes[offset + 11] = 0x43 // 'C' character field
    bytes[offset + 16] = field.width
    bytes[offset + 17] = 0 // decimal count
    offset += 32
  }
  bytes[offset] = 0x0d // field descriptor terminator

  offset = headerLength
  bytes[offset] = 0x20 // active record
  offset += 1
  for (const field of WHITELIST_FIELDS) {
    bytes.set(encodeFixedUtf8(dbfText(properties[field.key]), field.width), offset)
    offset += field.width
  }
  bytes[offset] = 0x1a // end of file
  return bytes
}

function safeBaseName(properties) {
  const raw = properties.featureId == null ? '' : String(properties.featureId)
  const safe = raw
    .replace(/[^A-Za-z0-9_-]+/g, '_')
    .replace(/^[_-]+|[_-]+$/g, '')
    .slice(0, 64)
  return safe || 'region'
}

export async function shpBlob(feature) {
  if (feature == null || typeof feature !== 'object' || Array.isArray(feature) || feature.type !== 'Feature') {
    fail('返回的区划数据格式不正确，请稍后重试。')
  }
  const properties = cleanProperties(feature.properties)
  const rings = normalizeGeometry(feature.geometry)

  let numPoints = 0
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity
  const parts = []
  for (const ring of rings) {
    parts.push(numPoints)
    numPoints += ring.length
    for (const [x, y] of ring) {
      if (x < minX) minX = x
      if (x > maxX) maxX = x
      if (y < minY) minY = y
      if (y > maxY) maxY = y
    }
  }
  const bbox = { minX, minY, maxX, maxY }

  const shp = buildShp(rings, parts, numPoints, bbox)
  const shx = buildShx(shp.contentWords, bbox)
  const dbf = buildDbf(properties)
  const prj = strToU8(WGS84_PRJ)
  const cpg = strToU8('UTF-8')

  const base = safeBaseName(properties)
  const archive = zipSync({
    [`${base}.shp`]: shp.bytes,
    [`${base}.shx`]: shx,
    [`${base}.dbf`]: dbf,
    [`${base}.prj`]: prj,
    [`${base}.cpg`]: cpg
  })
  return new Blob([archive], { type: 'application/zip' })
}
