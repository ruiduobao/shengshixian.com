import GeoJSONReader from 'jsts/org/locationtech/jts/io/GeoJSONReader.js'
import GeoJSONWriter from 'jsts/org/locationtech/jts/io/GeoJSONWriter.js'
import Polygonizer from 'jsts/org/locationtech/jts/operation/polygonize/Polygonizer.js'
import UnaryUnionOp from 'jsts/org/locationtech/jts/operation/union/UnaryUnionOp.js'
import OverlayOp from 'jsts/org/locationtech/jts/operation/overlay/OverlayOp.js'
import IsValidOp from 'jsts/org/locationtech/jts/operation/valid/IsValidOp.js'
import IsSimpleOp from 'jsts/org/locationtech/jts/operation/IsSimpleOp.js'
import InteriorPointArea from 'jsts/org/locationtech/jts/algorithm/InteriorPointArea.js'
import PointLocator from 'jsts/org/locationtech/jts/algorithm/PointLocator.js'
import Location from 'jsts/org/locationtech/jts/geom/Location.js'

function position(p) {
  return Array.isArray(p) && p.length === 2 && p.every(Number.isFinite) &&
    Math.abs(p[0]) <= 180 && Math.abs(p[1]) <= 90
}

function checkGeometry(geometry) {
  if (!geometry || !['Polygon', 'MultiPolygon'].includes(geometry.type)) throw new Error('仅支持 Polygon 或 MultiPolygon')
  const polygons = geometry.type === 'Polygon' ? [geometry.coordinates] : geometry.coordinates
  if (!Array.isArray(polygons) || !polygons.length) throw new Error('多边形为空')
  for (const polygon of polygons) {
    if (!Array.isArray(polygon) || !polygon.length) throw new Error('多边形为空')
    for (const ring of polygon) {
      if (!Array.isArray(ring) || ring.length < 4 || !ring.every(position) ||
          ring[0][0] !== ring[ring.length - 1][0] || ring[0][1] !== ring[ring.length - 1][1]) {
        throw new Error('多边形环无效')
      }
    }
  }
}

/** Split exactly one polygon component; untouched islands stay with the original. */
export function splitFeature(feature, op) {
  if (!feature || feature.type !== 'Feature' || !feature.properties ||
      typeof feature.properties !== 'object' || Array.isArray(feature.properties) ||
      feature.properties.featureId == null || String(feature.properties.featureId).trim() === '') throw new Error('缺少原要素 ID')
  if (!op || op.type !== 'split' || typeof op.name !== 'string' || !op.name.trim() ||
      (op.code != null && (typeof op.code !== 'string' || !/^[0-9A-Za-z_-]{0,64}$/.test(op.code))) ||
      typeof op.newId !== 'string' || !/^new:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(op.newId) ||
      op.newId === String(feature.properties.featureId)) throw new Error('拆分属性无效')
  if (!Array.isArray(op.line) || op.line.length < 2 || !op.line.every(position)) throw new Error('拆分线无效')
  checkGeometry(feature.geometry)

  const reader = new GeoJSONReader()
  const writer = new GeoJSONWriter()
  const original = reader.read(feature.geometry)
  const line = reader.read({ type: 'LineString', coordinates: op.line })
  if (original.isEmpty() || !IsValidOp.isValid(original) || line.getLength() === 0 || !new IsSimpleOp(line).isSimple()) {
    throw new Error('原几何或拆分线无效')
  }
  const factory = original.getFactory()
  const locator = new PointLocator()
  const untouched = []
  let pieces = null
  for (let i = 0; i < original.getNumGeometries(); i++) {
    const polygon = original.getGeometryN(i)
    const boundary = polygon.getBoundary()
    if (OverlayOp.intersection(boundary, line).getLength() > 0) throw new Error('拆分线不能沿边界重叠')
    const noded = UnaryUnionOp.union(factory.createGeometryCollection([boundary, line]))
    const polygonizer = new Polygonizer()
    polygonizer.add(noded)
    const faces = []
    const polygons = polygonizer.getPolygons().iterator()
    while (polygons.hasNext()) {
      const face = polygons.next()
      const point = InteriorPointArea.getInteriorPoint(face)
      if (point && locator.locate(point, polygon) === Location.INTERIOR) faces.push(face)
    }
    if (faces.length === 1) untouched.push(polygon)
    else if (faces.length === 2 && !pieces) pieces = faces
    else throw new Error('拆分必须恰好产生两份')
  }
  if (!pieces) throw new Error('拆分线没有将多边形分成两份')
  pieces.sort((a, b) => b.getArea() - a.getArea())
  const retained = untouched.length ? factory.createMultiPolygon([pieces[0], ...untouched]) : pieces[0]
  const created = pieces[1]
  if (!IsValidOp.isValid(retained) || !IsValidOp.isValid(created) || retained.getArea() <= 0 || created.getArea() <= 0) throw new Error('拆分结果无效')
  const total = OverlayOp.union(retained, created)
  const difference = OverlayOp.symDifference(original, total)
  if (!difference.isEmpty() && difference.getArea() > original.getArea() * 1e-10) throw new Error('拆分结果改变了原范围')
  const makeFeature = (geometry, properties, id) => {
    const result = { ...feature, geometry: writer.write(geometry), properties }
    delete result.bbox
    if (Object.prototype.hasOwnProperty.call(feature, 'id')) result.id = id
    return result
  }
  return [
    makeFeature(retained, { ...feature.properties }, feature.id),
    makeFeature(created, { ...feature.properties, featureId: op.newId, name: op.name.trim(), code: op.code ?? '' }, op.newId)
  ]
}
