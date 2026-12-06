import GeoJSONReader from 'jsts/org/locationtech/jts/io/GeoJSONReader.js';
import IsValidOp from 'jsts/org/locationtech/jts/operation/valid/IsValidOp.js';
import TopologyValidationError from 'jsts/org/locationtech/jts/operation/valid/TopologyValidationError.js';
import { ApiError } from './protocol.mjs';

const reader = new GeoJSONReader();
const messages = new Map([
  [TopologyValidationError.HOLE_OUTSIDE_SHELL, '内环必须位于外环内部。'],
  [TopologyValidationError.NESTED_HOLES, '内环之间不能相互嵌套。'],
  [TopologyValidationError.DISCONNECTED_INTERIOR, '边界或内环接触导致面内部不连通。'],
  [TopologyValidationError.SELF_INTERSECTION, '边界存在自交、重叠或退化线段。'],
  [TopologyValidationError.RING_SELF_INTERSECTION, '边界环存在自交。'],
  [TopologyValidationError.NESTED_SHELLS, '多面中的外环不能重叠或相互嵌套。'],
  [TopologyValidationError.DUPLICATE_RINGS, '边界存在重复的环。'],
  [TopologyValidationError.TOO_FEW_POINTS, '边界退化，环中有效顶点不足。'],
]);

// The caller has already applied the structural, coordinate, and size limits.
export function validateTopology(geometry) {
  const shape = reader.read(geometry);
  const violation = new IsValidOp(shape).getValidationError();
  if (violation) {
    throw new ApiError(400, 'invalid_geometry', messages.get(violation.getErrorType()) || '边界几何拓扑无效。');
  }
  for (let index = 0; index < shape.getNumGeometries(); index++) {
    if (!(shape.getGeometryN(index).getArea() > 0)) {
      throw new ApiError(400, 'invalid_geometry', '边界退化，面面积必须大于零。');
    }
  }
}
