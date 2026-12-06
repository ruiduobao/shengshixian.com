import GeoJSONReader from 'jsts/org/locationtech/jts/io/GeoJSONReader.js';
import BufferOp from 'jsts/org/locationtech/jts/operation/buffer/BufferOp.js';
import OverlayOp from 'jsts/org/locationtech/jts/operation/overlay/OverlayOp.js';
import { validateTopology } from './geometry.mjs';
import { ApiError } from './protocol.mjs';

const reader = new GeoJSONReader();
const maxNearbyFeatures = 64;
// The independently simplified demo borders can have small existing gaps. Use a local
// search band (WGS84 degrees) around loaded neighbors, including those just short of contact.
const seamDistance = 0.001;
const demoCities = {
  '110000': [115.9, 39.7, 116.8, 40.3],
  '310000': [121.2, 31.0, 121.65, 31.5],
};
const inlandDemoShards = {
  '2017:110000': '9e933e0890599204e9dd99ae3aa29ccf78f09ed2cfa9259b5eca28e4f97cf92f',
  '2017:310000': '941362e2094a8fd1a111854fd57a42bbfe8d7708051f6e5346916a9d87c419f7',
  '2026:110000': '071981b302b67ccda8706e649f3b6093ec4858bbe12a93a5cbc90dbb1f645bac',
  '2026:310000': '774356fb0144f983603b20b1d01444b0088573ea102244ba80c15fc5ddb3ebb1',
};

export const boundarySnapshotCheck = `? = (SELECT revision FROM boundary_validation_years WHERE year = proposals.year)`;

const scopeNotice = '共边校验使用系统已加载的同年现行邻区。公开样本范围有限，未加载的邻区和国界需要依权威数据离线核验。';

function inlandDemo(row, added, removed) {
  if (row.source_sha256 !== inlandDemoShards[`${row.year}:${row.province_code}`] ||
      row.source_id !== (row.year === 2017 ? 'gbopen-chn-adm3' : 'osm-polygons-mirror')) return false;
  const [west, south, east, north] = demoCities[row.province_code];
  // Some approved source features have detached components outside the city. Keep the
  // exception local to changed areas inside the city while preserving those components.
  return [added, removed].every((shape) => {
    if (shape.isEmpty()) return true;
    const bounds = shape.getEnvelopeInternal();
    return bounds.getMinX() >= west && bounds.getMinY() >= south && bounds.getMaxX() <= east && bounds.getMaxY() <= north;
  });
}

function unavailable() {
  return new ApiError(409, 'boundary_validation_unavailable', '当前邻区数据无法完成共边核验，请由维护者复核后重试。');
}

function compareCoverage(added, removed, neighbors, demo) {
  let uncovered = removed;
  const nearby = [];
  for (const row of neighbors) {
    const geometry = JSON.parse(row.geometry);
    validateTopology(geometry);
    const shape = reader.read(geometry);
    const bounds = shape.getEnvelopeInternal();
    if (!added.isEmpty() && added.getEnvelopeInternal().intersects(bounds) && OverlayOp.intersection(added, shape).getArea() > 0) {
      throw new ApiError(409, 'shared_boundary_overlap', '拟议边界会新增或扩大与当前邻区的重叠，请与该邻区对齐。',
        { neighborFeatureId: row.feature_id, neighborVersion: row.version });
    }
    if (!uncovered.isEmpty() && uncovered.getEnvelopeInternal().intersects(bounds)) {
      uncovered = OverlayOp.difference(uncovered, shape);
    }
    nearby.push({ row, shape });
  }

  if (uncovered.isEmpty()) return;
  const search = uncovered.getEnvelopeInternal();
  search.expandBy(seamDistance);
  for (const { row, shape } of nearby) {
    if (!search.intersects(shape.getEnvelopeInternal())) continue;
    const seam = BufferOp.bufferOp(shape, seamDistance);
    if (OverlayOp.intersection(uncovered, seam).getArea() > 0) {
      throw new ApiError(409, 'shared_boundary_gap', '拟议边界会在当前邻区附近留下新的未覆盖区域，请保持共边或与邻区协调修订。',
        { neighborFeatureId: row.feature_id, neighborVersion: row.version });
    }
  }
  if (!demo) {
    throw new ApiError(409, 'unverified_outer_boundary', '部分退缩位于当前邻区无法核验的外缘。为保护国界及其他外缘，请依据权威资料离线核验。');
  }
}

export async function checkSharedBoundary(db, target, args) {
  const row = await db.prepare(`WITH candidate AS (
      SELECT year, feature_id, base_version, geometry_sha256 FROM proposals WHERE ${target}
    ) SELECT c.year, c.feature_id, f.province_code, f.source_sha256, g_base.body AS base_geometry,
      g_new.body AS candidate_geometry, json_extract(s.metadata, '$.id') AS source_id
    FROM candidate c JOIN features f ON f.year = c.year AND f.id = c.feature_id
    LEFT JOIN baseline_sources s ON s.dataset = f.dataset AND s.source_sha256 = f.source_sha256
    JOIN versions v ON v.year = c.year AND v.feature_id = c.feature_id AND v.version = c.base_version
    JOIN geometries g_base ON g_base.sha256 = v.geometry_sha256
    JOIN geometries g_new ON g_new.sha256 = c.geometry_sha256`).bind(...args).first();
  if (!row) return null;

  const geometry = JSON.parse(row.candidate_geometry);
  validateTopology(geometry); // Drafts and pending proposals may predate single-feature checks.
  const candidate = reader.read(geometry);
  const baseGeometry = JSON.parse(row.base_geometry);
  let demo, added, removed;
  try {
    validateTopology(baseGeometry);
    const base = reader.read(baseGeometry);
    // Set differences compare where defects occur. Improving an old overlap cannot offset
    // a different new overlap, even when their total areas cancel out.
    added = OverlayOp.difference(candidate, base);
    removed = OverlayOp.difference(base, candidate);
    demo = inlandDemo(row, added, removed);
  } catch {
    throw unavailable();
  }

  const state = db.prepare('SELECT revision FROM boundary_validation_years WHERE year = ?').bind(row.year);
  let revision, neighbors = [];
  if (added.isEmpty() && removed.isEmpty()) {
    revision = (await state.first())?.revision;
  } else {
    const bounds = added.getEnvelopeInternal();
    bounds.expandToInclude(removed.getEnvelopeInternal());
    bounds.expandBy(seamDistance);
    const [snapshot, related] = await db.batch([state, db.prepare(`SELECT b.feature_id, b.version, g.body AS geometry
      FROM current_boundary_bounds b
      JOIN versions v ON v.year = b.year AND v.feature_id = b.feature_id AND v.version = b.version
      JOIN geometries g ON g.sha256 = v.geometry_sha256
      WHERE b.year = ? AND b.feature_id <> ? AND b.west <= ? AND b.east >= ? AND b.south <= ? AND b.north >= ? LIMIT ?`)
      .bind(row.year, row.feature_id, bounds.getMaxX(), bounds.getMinX(), bounds.getMaxY(), bounds.getMinY(), maxNearbyFeatures + 1)]);
    revision = snapshot.results[0]?.revision;
    neighbors = related.results;
    if (neighbors.length > maxNearbyFeatures) throw unavailable();
    try {
      compareCoverage(added, removed, neighbors, demo);
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) throw error;
      throw unavailable();
    }
    if (!demo && !added.isEmpty()) {
      throw new ApiError(409, 'unverified_outer_boundary', '部分扩展位于当前邻区无法核验的外缘。为保护国界及其他外缘，请依据权威资料离线核验。');
    }
  }
  if (revision === undefined) throw unavailable();

  return {
    revision,
    topology: {
      nearbyFeatureCount: neighbors.length,
      outerBoundary: demo ? 'inland-demo' : 'protected',
      notice: scopeNotice,
    },
  };
}
