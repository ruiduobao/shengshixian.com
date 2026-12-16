const DEG = Math.PI / 180
const EARTH_RADIUS = 6371.0088
const LON0 = 105 * DEG
const LAT0 = 35 * DEG
const LAT1 = 25 * DEG
const LAT2 = 47 * DEG

const N = (Math.sin(LAT1) + Math.sin(LAT2)) / 2
const C = Math.cos(LAT1) ** 2 + 2 * N * Math.sin(LAT1)
const RHO0 = Math.sqrt(Math.max(0, C - 2 * N * Math.sin(LAT0))) / N

const OUTPUT_LONG_SIDE = 2400
const MIN_ASPECT = 0.25
const MAX_ASPECT = 4

function project(lon, lat) {
  const phi = Math.max(-Math.PI / 2 + 0.001, Math.min(Math.PI / 2 - 0.001, lat * DEG))
  const rho = Math.sqrt(Math.max(0, C - 2 * N * Math.sin(phi))) / N
  const theta = N * (lon * DEG - LON0)
  return [
    rho * Math.sin(theta) * EARTH_RADIUS,
    (rho * Math.cos(theta) - RHO0) * EARTH_RADIUS
  ]
}
function trimFixed(value, digits) {
  let text = Number(value).toFixed(digits)
  if (text.indexOf('.') >= 0) {
    text = text.replace(/0+$/, '').replace(/\.$/, '')
  }
  return text === '-0' ? '0' : text
}

function xmlText(value) {
  let text = String(value == null ? '' : value)
  let out = ''
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i)
    if (
      code === 0x9 ||
      code === 0xa ||
      code === 0xd ||
      (code >= 0x20 && code <= 0xd7ff) ||
      (code >= 0xe000 && code <= 0xfffd)
    ) {
      out += text.charAt(i)
    } else if (code >= 0xd800 && code <= 0xdbff) {
      const next = text.charCodeAt(i + 1)
      if (next >= 0xdc00 && next <= 0xdfff) {
        out += text.charAt(i) + text.charAt(i + 1)
        i++
      }
    }
  }
  return out
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&apos;')
}
function parseRing(rawRing) {
  if (!Array.isArray(rawRing)) return null
  const points = []
  for (let i = 0; i < rawRing.length; i++) {
    const pos = rawRing[i]
    if (!Array.isArray(pos) || pos.length < 2) continue
    const lon = pos[0]
    const lat = pos[1]
    if (typeof lon !== 'number' || typeof lat !== 'number') continue
    if (!Number.isFinite(lon) || !Number.isFinite(lat)) continue
    if (lon < -180 || lon > 180 || lat < -90 || lat > 90) continue
    const xy = project(lon, lat)
    if (!Number.isFinite(xy[0]) || !Number.isFinite(xy[1])) continue
    const last = points[points.length - 1]
    if (last && Math.abs(last[0] - xy[0]) < 1e-9 && Math.abs(last[1] - xy[1]) < 1e-9) continue
    points.push(xy)
  }
  if (points.length > 1) {
    const first = points[0]
    const last = points[points.length - 1]
    if (Math.abs(first[0] - last[0]) < 1e-9 && Math.abs(first[1] - last[1]) < 1e-9) points.pop()
  }
  return points.length >= 3 ? points : null
}
function collectRawPolygons(node, out, depth, seen) {
  if (!node || typeof node !== 'object' || depth > 8) return
  if (seen.indexOf(node) >= 0) return
  seen.push(node)
  const type = node.type
  if (type === 'Feature') {
    collectRawPolygons(node.geometry, out, depth + 1, seen)
    return
  }
  if (type === 'GeometryCollection') {
    if (Array.isArray(node.geometries)) {
      for (let i = 0; i < node.geometries.length; i++) {
        collectRawPolygons(node.geometries[i], out, depth + 1, seen)
      }
    }
    return
  }
  if (type === 'Polygon') {
    if (Array.isArray(node.coordinates)) out.push(node.coordinates)
    return
  }
  if (type === 'MultiPolygon') {
    if (Array.isArray(node.coordinates)) {
      for (let i = 0; i < node.coordinates.length; i++) {
        if (Array.isArray(node.coordinates[i])) out.push(node.coordinates[i])
      }
    }
  }
}
function geometryOf(feature) {
  if (!feature || typeof feature !== 'object') throw new Error('Invalid feature')
  let geometry = feature.geometry
  if (typeof geometry === 'string') {
    try {
      geometry = JSON.parse(geometry)
    } catch (error) {
      geometry = null
    }
  }
  if (!geometry && (feature.type === 'Polygon' || feature.type === 'MultiPolygon' || feature.type === 'GeometryCollection')) {
    geometry = feature
  }
  return geometry
}
function projectFeature(feature) {
  const rawPolygons = []
  collectRawPolygons(geometryOf(feature), rawPolygons, 0, [])
  if (!rawPolygons.length) throw new Error('Feature has no polygon geometry')

  const polygons = []
  const bounds = { minX: Infinity, minY: Infinity, maxX: -Infinity, maxY: -Infinity }

  for (let p = 0; p < rawPolygons.length; p++) {
    const rawPolygon = rawPolygons[p]
    if (!Array.isArray(rawPolygon) || !rawPolygon.length) continue
    const outer = parseRing(rawPolygon[0])
    if (!outer) continue
    const rings = [outer]
    for (let r = 1; r < rawPolygon.length; r++) {
      const hole = parseRing(rawPolygon[r])
      if (hole) rings.push(hole)
    }
    polygons.push(rings)
    for (let r = 0; r < rings.length; r++) {
      const ring = rings[r]
      for (let i = 0; i < ring.length; i++) {
        const x = ring[i][0]
        const y = ring[i][1]
        if (x < bounds.minX) bounds.minX = x
        if (x > bounds.maxX) bounds.maxX = x
        if (y < bounds.minY) bounds.minY = y
        if (y > bounds.maxY) bounds.maxY = y
      }
    }
  }

  if (!polygons.length) throw new Error('Feature has no drawable polygon rings')
  if (!Number.isFinite(bounds.minX) || !Number.isFinite(bounds.minY)) throw new Error('Invalid geometry bounds')
  return { polygons, bounds }
}
function makeLayout(bounds) {
  const spanX = bounds.maxX - bounds.minX
  const spanY = bounds.maxY - bounds.minY
  if (!(spanX > 0) && !(spanY > 0)) throw new Error('Geometry has zero extent')
  const extent = Math.max(spanX, spanY)
  const pad = extent * 0.08
  let minX = bounds.minX - pad
  let minY = bounds.minY - pad
  let width = spanX + pad * 2
  let height = spanY + pad * 2
  let aspect = width / height
  if (aspect > MAX_ASPECT) {
    const nextWidth = height * MAX_ASPECT
    minX -= (nextWidth - width) / 2
    width = nextWidth
  } else if (aspect < MIN_ASPECT) {
    const nextHeight = width / MIN_ASPECT
    minY -= (nextHeight - height) / 2
    height = nextHeight
  }
  aspect = width / height
  let pxW
  let pxH
  if (aspect >= 1) {
    pxW = OUTPUT_LONG_SIDE
    pxH = Math.max(1, Math.round(OUTPUT_LONG_SIDE / aspect))
  } else {
    pxH = OUTPUT_LONG_SIDE
    pxW = Math.max(1, Math.round(OUTPUT_LONG_SIDE * aspect))
  }
  const digits = Math.min(6, Math.max(2, Math.ceil(Math.log10(12000 / extent))))
  return { minX, minY, width, height, pxW, pxH, digits, extent }
}
function ringToPath(ring, digits) {
  let output = 'M' + trimFixed(ring[0][0], digits) + ' ' + trimFixed(ring[0][1], digits)
  for (let i = 1; i < ring.length; i++) {
    output += 'L' + trimFixed(ring[i][0], digits) + ' ' + trimFixed(ring[i][1], digits)
  }
  return output + 'Z'
}

function featureTitle(feature) {
  let name = ''
  if (feature && feature.properties && typeof feature.properties === 'object') {
    if (typeof feature.properties.name === 'string') name = feature.properties.name
    else if (typeof feature.properties.name === 'number') name = String(feature.properties.name)
  } else if (feature && typeof feature.name === 'string') {
    name = feature.name
  }
  name = name.trim().slice(0, 200)
  return name || 'Region'
}
function buildSvg(feature) {
  const projected = projectFeature(feature)
  const layout = makeLayout(projected.bounds)
  const digits = layout.digits
  const fmt = function (value) { return trimFixed(value, digits) }
  const paths = []
  for (let p = 0; p < projected.polygons.length; p++) {
    const rings = projected.polygons[p]
    let d = ''
    for (let r = 0; r < rings.length; r++) d += ringToPath(rings[r], digits)
    paths.push('<path d="' + d + '"/>')
  }
  const viewBox = [layout.minX, layout.minY, layout.width, layout.height].map(fmt).join(' ')
  const strokeDigits = Math.min(6, Math.max(digits, 2))
  const stroke = trimFixed(layout.extent / 1200, strokeDigits)
  const title = xmlText(featureTitle(feature))
  const open = '<svg xmlns="http://www.w3.org/2000/svg" width="' + layout.pxW + '" height="' + layout.pxH + '" viewBox="' + viewBox + '" preserveAspectRatio="xMidYMid meet" role="img" aria-labelledby="ctamap-title">'
  const rect = '<rect x="' + fmt(layout.minX) + '" y="' + fmt(layout.minY) + '" width="' + fmt(layout.width) + '" height="' + fmt(layout.height) + '" fill="#ffffff"/>'
  const groupOpen = '<g fill="#ece5d5" stroke="#5a5146" stroke-width="' + stroke + '" stroke-linejoin="round" stroke-linecap="round" fill-rule="evenodd">'
  const parts = [open, '<title id="ctamap-title">' + title + '</title>', rect, groupOpen]
  for (let i = 0; i < paths.length; i++) parts.push(paths[i])
  parts.push('</g>')
  parts.push('</svg>')
  return { svg: parts.join('\n'), width: layout.pxW, height: layout.pxH }
}
function loadImage(url) {
  return new Promise(function (resolve, reject) {
    const image = new Image()
    image.onload = function () { resolve(image) }
    image.onerror = function () { reject(new Error('Failed to load SVG image')) }
    image.src = url
  })
}
async function renderJpeg(built) {
  if (typeof document === 'undefined' || typeof Image === 'undefined' || typeof URL === 'undefined') {
    throw new Error('Canvas rendering is not available in this environment')
  }
  const canvas = document.createElement('canvas')
  canvas.width = built.width
  canvas.height = built.height
  const context = canvas.getContext('2d')
  if (!context) throw new Error('Canvas 2D context is not available')
  if (typeof canvas.toBlob !== 'function') throw new Error('Canvas JPEG encoding is not supported')
  const svgBlob = new Blob([built.svg], { type: 'image/svg+xml;charset=utf-8' })
  const url = URL.createObjectURL(svgBlob)
  try {
    const image = await loadImage(url)
    context.fillStyle = '#ffffff'
    context.fillRect(0, 0, canvas.width, canvas.height)
    context.drawImage(image, 0, 0, canvas.width, canvas.height)
    return await new Promise(function (resolve, reject) {
      canvas.toBlob(function (blob) {
        if (blob) resolve(blob)
        else reject(new Error('Failed to encode JPEG'))
      }, 'image/jpeg', 0.95)
    })
  } finally {
    URL.revokeObjectURL(url)
  }
}
export async function imageBlob(feature, format) {
  const kind = String(format == null ? '' : format).trim().toLowerCase()
  if (kind !== 'jpg' && kind !== 'svg') {
    throw new Error('Unsupported image format: ' + String(format))
  }
  const built = buildSvg(feature)
  if (kind === 'svg') {
    return new Blob([built.svg], { type: 'image/svg+xml;charset=utf-8' })
  }
  return renderJpeg(built)
}
