import { mountBasemap } from './basemap.js';

export { basemapOptions } from './basemap.js';

const NS = 'http://www.w3.org/2000/svg';
const RADIANS = Math.PI / 180;
const WORLD_UNIT = 1000;
const mercator = latitude => Math.asinh(Math.tan(latitude * RADIANS)) / RADIANS;
const project = ([lon, lat]) => [lon * WORLD_UNIT, -mercator(clamp(lat, -85.05112878, 85.05112878)) * WORLD_UNIT];
const unproject = ([x, y]) => [x / WORLD_UNIT, Math.atan(Math.sinh(-y / WORLD_UNIT * RADIANS)) / RADIANS];
const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
const distance = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1]);
const midpoint = (a, b) => [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
const asId = id => String(id);
const clone = object => structuredClone(object);
const positionKey = ([x, y]) => `${x},${y}`;
const edgeKey = (a, b) => [positionKey(a), positionKey(b)].sort().join('/');
const knowsTool = new Set(['pan', 'select', 'vertex']);
const coreIds = new Set(['511502', '511503', '511504', '511523', '511524', '511525']);
const prominentPlaces = new Set(['李庄镇', '罗龙街道', '南溪街道', '大观镇', '江南镇', '下长镇', '裴石镇']);
const majorRivers = new Set(['长江', '金沙江', '岷江']);
const namedRivers = new Set([...majorRivers, '南广河', '长宁河', '永宁河', '釜溪河', '沱江']);
const defaultBounds = [73, 18, 135, 54];
const isPoint = point => Array.isArray(point) && Number.isFinite(point[0]) && Number.isFinite(point[1])
  && Math.abs(point[0]) <= 180 && Math.abs(point[1]) <= 90;
const isBounds = bounds => Array.isArray(bounds) && bounds.length === 4
  && isPoint(bounds.slice(0, 2)) && isPoint(bounds.slice(2)) && bounds[0] < bounds[2] && bounds[1] < bounds[3];

function svgElement(tag, attributes = {}, parent) {
  const node = document.createElementNS(NS, tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  parent?.append(node);
  return node;
}

function htmlElement(tag, className, parent) {
  const node = document.createElement(tag);
  node.className = className;
  parent.append(node);
  return node;
}

function loadStyle(doc) {
  const href = new URL('./map.css', import.meta.url).href;
  if (Array.from(doc.querySelectorAll('link[rel="stylesheet"]')).some(link => link.href === href)) return;
  const link = doc.createElement('link');
  link.rel = 'stylesheet';
  link.href = href;
  doc.head.append(link);
}

function linePath(points, close = false) {
  return points.map((point, index) => {
    const [x, y] = project(point);
    return `${index ? 'L' : 'M'}${x.toFixed(2)},${y.toFixed(2)}`;
  }).join('') + (close ? 'Z' : '');
}

function polygonRings(geometry) {
  return geometry.type === 'Polygon' ? [geometry.coordinates] : geometry.coordinates;
}

function geometryBounds(geometry) {
  if (!['Polygon', 'MultiPolygon'].includes(geometry?.type)) return null;
  const polygons = polygonRings(geometry);
  if (!Array.isArray(polygons) || !polygons.length) return null;
  const bounds = [Infinity, Infinity, -Infinity, -Infinity];
  for (const polygon of polygons) {
    if (!Array.isArray(polygon) || !polygon.length) return null;
    for (const ring of polygon) {
      if (!Array.isArray(ring) || ring.length < 4) return null;
      for (const point of ring) {
        if (!isPoint(point)) return null;
        extendBounds(bounds, [point[0], point[1], point[0], point[1]]);
      }
      if (distance(ring[0], ring.at(-1)) !== 0) return null;
    }
  }
  return isBounds(bounds) ? bounds : null;
}

function extendBounds(bounds, [west, south, east, north]) {
  bounds[0] = Math.min(bounds[0], west);
  bounds[1] = Math.min(bounds[1], south);
  bounds[2] = Math.max(bounds[2], east);
  bounds[3] = Math.max(bounds[3], north);
}

function normalizeDataset(dataset) {
  const input = dataset.features?.type === 'FeatureCollection' ? dataset.features.features : dataset.features ?? [];
  if (!Array.isArray(input)) throw new TypeError('地图数据需要要素数组或 GeoJSON FeatureCollection');
  const extent = [Infinity, Infinity, -Infinity, -Infinity];
  const ids = new Set();
  const features = input.map(feature => {
    const properties = feature?.properties ?? feature;
    const bounds = geometryBounds(feature?.geometry);
    const code = properties?.code ?? properties?.adcode ?? properties?.adminCode;
    const rawId = feature?.id ?? properties?.id ?? properties?.stableFeatureId ?? code;
    if (!bounds || rawId == null || String(rawId).trim() === '') throw new TypeError('地图要素需要标识和有效的多边形几何');
    const id = asId(rawId);
    if (ids.has(id)) throw new TypeError(`地图要素标识重复（${id}）`);
    ids.add(id);
    extendBounds(extent, bounds);
    const label = isPoint(properties.label) ? properties.label : midpoint(bounds.slice(0, 2), bounds.slice(2));
    return { ...properties, id, code: code == null ? undefined : asId(code), label,
      name: String(properties.name ?? code ?? id), geometry: clone(feature.geometry) };
  });
  const suppliedBounds = dataset.bounds ?? dataset.dataBounds ?? dataset.features?.bbox;
  const bounds = isBounds(suppliedBounds) ? suppliedBounds : isBounds(extent) ? extent : defaultBounds;
  return { ...dataset, features, bounds };
}

function geometryPath(geometry) {
  if (geometry.type === 'LineString') return linePath(geometry.coordinates);
  if (geometry.type === 'MultiLineString') return geometry.coordinates.map(line => linePath(line)).join('');
  return polygonRings(geometry).flatMap(polygon => polygon.map(ring => linePath(ring, true))).join('');
}

function drawVectorGroup(parent, rows, style) {
  const paths = new Map();
  for (const row of rows) {
    const key = style(row);
    paths.set(key, (paths.get(key) ?? '') + geometryPath(row.geometry));
  }
  for (const [className, path] of paths) svgElement('path', { class: className, d: path }, parent);
}

function updateEdgeOwners(owners, id, shape, remove = false) {
  for (const ring of polygonRings(shape).flat()) {
    for (let i = 1; i < ring.length; i++) {
      const key = edgeKey(ring[i - 1], ring[i]);
      if (remove) {
        const existing = owners.get(key);
        existing?.delete(id);
        if (existing?.size === 0) owners.delete(key);
      } else {
        if (!owners.has(key)) owners.set(key, new Set());
        owners.get(key).add(id);
      }
    }
  }
}

const samePoint = (a, b) => a[0] === b[0] && a[1] === b[1];
const sharedHint = '共边操作只修改当前要素，邻区边界不会随之调整。';
const editMessages = {
  minimum: '闭环至少需要 3 个不同节点。',
  position: '节点超出有效经纬度范围。',
  ring: '此环的坐标维度或闭合点不一致，请先修复源边界。',
  duplicate: '边界节点不能重合。',
  crossing: '这会使边界自交或重叠。',
  area: '这会使闭环塌缩或翻转。',
  containment: '内环必须留在外环内，各部分不能相互覆盖。',
};

function ringIssue(ring) {
  const first = ring[0];
  if ((first.length !== 2 && first.length !== 3) || !ring.every(point =>
    point.length === first.length && point.every(Number.isFinite)) ||
    !first.every((value, axis) => value === ring.at(-1)[axis])) return 'ring';
  if (new Set(ring.map(positionKey)).size < 3) return 'minimum';
  return null;
}

function editCandidates(geometry, edges, id, mode) {
  const candidates = [];
  const edgeIsShared = (a, b) => {
    const owners = edges.get(edgeKey(a, b));
    return owners ? [...owners].some(owner => owner !== id) : false;
  };
  polygonRings(geometry).forEach((polygon, polygonIndex) => {
    polygon.forEach((ring, ringIndex) => {
      const count = ring.length - 1;
      const issue = ringIssue(ring);
      for (let index = 0; index < count; index++) {
        const previous = ring[(index + count - 1) % count];
        const next = ring[index + 1];
        const point = ring[index];
        const inserting = mode === 'insert';
        const projected = project(point);
        const projectedNext = project(next);
        const length = distance(projected, projectedNext);
        candidates.push({
          key: `${polygonIndex}:${ringIndex}:${index}`, polygonIndex, ringIndex, index, issue, count,
          shared: edgeIsShared(point, next) || (!inserting && edgeIsShared(previous, point)),
          point: inserting ? midpoint(projected, projectedNext) : projected,
          spacing: inserting ? length : Math.min(length, distance(projected, project(previous))),
        });
      }
    });
  });
  return candidates.sort((a, b) => Number(Boolean(a.issue)) - Number(Boolean(b.issue))
    || Number(b.shared) - Number(a.shared) || b.spacing - a.spacing);
}

function orientation(a, b, c) {
  const abx = b[0] - a[0];
  const aby = b[1] - a[1];
  const acx = c[0] - a[0];
  const acy = c[1] - a[1];
  const cross = abx * acy - aby * acx;
  const tolerance = 4 * Number.EPSILON * (
    (Math.abs(aby) + Math.abs(acy)) * Math.max(Math.abs(a[0]), Math.abs(b[0]), Math.abs(c[0])) +
    (Math.abs(abx) + Math.abs(acx)) * Math.max(Math.abs(a[1]), Math.abs(b[1]), Math.abs(c[1]))
  );
  return Math.abs(cross) <= tolerance ? 0 : Math.sign(cross);
}

function insideSegment(a, b, p) {
  return p[0] >= Math.min(a[0], b[0]) && p[0] <= Math.max(a[0], b[0])
    && p[1] >= Math.min(a[1], b[1]) && p[1] <= Math.max(a[1], b[1]);
}

function intersects(a, b, c, d) {
  if (Math.max(a[0], b[0]) < Math.min(c[0], d[0]) || Math.max(c[0], d[0]) < Math.min(a[0], b[0])
    || Math.max(a[1], b[1]) < Math.min(c[1], d[1]) || Math.max(c[1], d[1]) < Math.min(a[1], b[1])) return false;
  const ac = orientation(a, b, c);
  const ad = orientation(a, b, d);
  const ca = orientation(c, d, a);
  const cb = orientation(c, d, b);
  return (ac * ad < 0 && ca * cb < 0) || (ac === 0 && insideSegment(a, b, c))
    || (ad === 0 && insideSegment(a, b, d)) || (ca === 0 && insideSegment(c, d, a))
    || (cb === 0 && insideSegment(c, d, b));
}

function overlapsAtEndpoint(endpoint, a, b) {
  return orientation(endpoint, a, b) === 0
    && (insideSegment(endpoint, a, b) || insideSegment(endpoint, b, a));
}

function ringArea(ring) {
  const [x, y] = ring[0];
  let area = 0;
  for (let index = 1; index < ring.length - 1; index++) {
    const [ax, ay] = ring[index];
    const [bx, by] = ring[index + 1];
    area += (ax - x) * (by - y) - (ay - y) * (bx - x);
  }
  return area;
}

function insideRing(ring, point, includeBoundary = false) {
  let inside = false;
  for (let index = 1; index < ring.length; index++) {
    const a = ring[index - 1];
    const b = ring[index];
    if (insideSegment(a, b, point) && orientation(a, b, point) === 0) return includeBoundary;
    if ((a[1] > point[1]) !== (b[1] > point[1]) &&
      point[0] < a[0] + (b[0] - a[0]) * (point[1] - a[1]) / (b[1] - a[1])) inside = !inside;
  }
  return inside;
}

const insidePolygon = (polygon, point) => insideRing(polygon[0], point)
  && !polygon.slice(1).some(hole => insideRing(hole, point, true));

function editVertex(before, candidate, operation, point) {
  const { polygonIndex, ringIndex, index, issue } = candidate;
  const polygons = polygonRings(before);
  const original = polygons[polygonIndex][ringIndex];
  if (issue) return { error: issue };
  const ring = original.slice(0, -1);
  const previous = ring[(index + ring.length - 1) % ring.length];
  const current = ring[index];
  const next = original[index + 1];
  const at = operation === 'insert' ? index + 1 : index;

  if (operation === 'delete') {
    ring.splice(at, 1);
    if (new Set(ring.map(positionKey)).size < 3) return { error: 'minimum' };
  } else {
    const replacement = operation === 'insert'
      ? current.map((value, axis) => (value + next[axis]) / 2)
      : [...point, ...current.slice(2)];
    if (!isPoint(replacement)) return { error: 'position' };
    if (operation === 'move' && samePoint(current, replacement)) return {};
    if (ring.some((existing, i) => samePoint(existing, replacement) && (operation === 'insert' || i !== at))) {
      return { error: 'duplicate' };
    }
    ring.splice(at, operation === 'move' ? 1 : 0, replacement);
  }
  ring.push([...ring[0]]);

  const count = ring.length - 1;
  const changed = operation === 'delete' ? [(at + count - 1) % count] : [(at + count - 1) % count, at];
  for (const from of changed) {
    const to = (from + 1) % count;
    const a = ring[from];
    const b = ring[to];
    for (const polygon of polygons) {
      let touchesOtherPart = false;
      for (const originalOther of polygon) {
        const other = originalOther === original ? ring : originalOther;
        for (let i = 0; i < other.length - 1; i++) {
          const j = (i + 1) % (other.length - 1);
          if (other === ring && i === from) continue;
          const c = other[i];
          const d = other[j];
          if (other === ring && j === from) {
            if (overlapsAtEndpoint(a, b, c)) return { error: 'crossing' };
          } else if (other === ring && i === to) {
            if (overlapsAtEndpoint(b, a, d)) return { error: 'crossing' };
          } else if (intersects(a, b, c, d)) {
            // Disjoint MultiPolygon parts may already share an unchanged endpoint.
            const shared = polygon !== polygons[polygonIndex] && [a, b].find(endpoint =>
              (samePoint(endpoint, previous) || samePoint(endpoint, next) ||
                (operation === 'insert' && samePoint(endpoint, current))) &&
              (samePoint(endpoint, c) || samePoint(endpoint, d)));
            if (!shared || overlapsAtEndpoint(shared, samePoint(shared, a) ? b : a, samePoint(shared, c) ? d : c)) {
              return { error: 'crossing' };
            }
            touchesOtherPart = true;
          }
        }
      }
      if (touchesOtherPart && insidePolygon(polygon, midpoint(a, b))) return { error: 'containment' };
    }
  }
  const area = ringArea(ring);
  if (area === 0 || Math.sign(area) !== Math.sign(ringArea(original))) return { error: 'area' };

  const polygon = polygons[polygonIndex].slice();
  polygon[ringIndex] = ring;
  if (ringIndex === 0 ? polygon.slice(1).some(hole => !insideRing(ring, hole[0])) :
    !insideRing(polygon[0], ring[0]) || polygon.slice(1).some(hole => hole !== ring &&
      (insideRing(hole, ring[0]) || insideRing(ring, hole[0])))) return { error: 'containment' };
  if (polygons.some((other, i) => i !== polygonIndex &&
    (insidePolygon(polygon, other[0][0]) || (ringIndex === 0 && insidePolygon(other, ring[0]))))) {
    return { error: 'containment' };
  }

  const target = polygons.slice();
  target[polygonIndex] = polygon;
  const after = { ...before, coordinates: before.type === 'Polygon' ? polygon : target };
  return { after, key: `${polygonIndex}:${ringIndex}:${at % count}` };
}

function riverLabel(rows, name) {
  const segments = rows.filter(row => row.name === name).flatMap(({ geometry }) => (
    geometry.type === 'MultiLineString' ? geometry.coordinates : [geometry.coordinates]
  )).filter(segment => segment.length > 1);
  const line = segments.sort((a, b) => b.length - a.length)[0];
  if (!line) return null;
  let anchors = [0.5, 0.35, 0.65].map(fraction => line[Math.floor(line.length * fraction)]);
  if (name === '长江') {
    const positions = segments.flat();
    anchors = [[104.87, 28.81], [104.77, 28.79], [105.01, 28.81], [105.23, 28.74], [105.45, 28.83]].map(target => (
      positions.reduce((closest, point) => distance(point, target) < distance(closest, target) ? point : closest)
    ));
  }
  return { name, kind: 'river', anchors: anchors.map(project) };
}

function layoutLabels({ features, places = [], waterLines = [] }) {
  const featureNames = new Set(features.map(feature => feature.name));
  const counties = features.map(feature => ({
    id: feature.id, name: feature.name, point: project(feature.label), kind: 'county',
    priority: coreIds.has(feature.id) ? 20 : 33,
  }));
  const settlements = places.filter(place => !featureNames.has(place.name)).map(place => {
    const city = place.kind === 'city' && place.rank <= 9;
    return {
      name: place.name, point: project(place.point), kind: city ? 'city' : 'town',
      priority: city ? 5 : prominentPlaces.has(place.name) ? 42 : 54 + place.rank,
      minZoom: city || prominentPlaces.has(place.name) ? 0 : place.kind === 'village' ? 1.65 : place.rank <= 12 ? 0.90 : 1.24,
    };
  });
  const rivers = [...namedRivers].map(name => riverLabel(waterLines, name)).filter(Boolean)
    .map(river => ({ ...river, priority: majorRivers.has(river.name) ? 28 : 49, minZoom: 0.88 }));
  return [...counties, ...settlements, ...rivers];
}

export function mountMap(el, { dataset = {}, onSelect, onEdit, basemapControl = true } = {}) {
  loadStyle(el.ownerDocument);
  const widget = htmlElement('div', 'ctamap-map', el);
  widget.dataset.tool = 'select';
  const basemap = mountBasemap(widget, { worldSize: 360 * WORLD_UNIT, showControl: basemapControl, onChange: requestRender });
  const svg = svgElement('svg', { class: 'ctamap-canvas', tabindex: 0, role: 'region' }, widget);
  const world = svgElement('g', { class: 'ctamap-world' }, svg);
  const localBase = svgElement('g', { class: 'ctamap-local-base', 'pointer-events': 'none' }, world);
  const countyGroup = svgElement('g', { class: 'ctamap-counties' }, world);
  const waterGroup = svgElement('g', { class: 'ctamap-water', 'pointer-events': 'none' }, world);
  const borders = svgElement('g', { class: 'ctamap-boundaries', 'pointer-events': 'none' }, world);
  const selectedPath = svgElement('path', { class: 'ctamap-selected-boundary', 'pointer-events': 'none' }, world);
  const compareGroup = svgElement('g', { class: 'ctamap-comparison', 'pointer-events': 'none' }, world);
  const compareArea = svgElement('path', { class: 'ctamap-compare-area' }, compareGroup);
  const compareLine = svgElement('path', { class: 'ctamap-compare-line' }, compareGroup);
  const textLayer = svgElement('g', { class: 'ctamap-labels', 'pointer-events': 'none', 'aria-hidden': 'true' }, svg);
  const handles = svgElement('g', { class: 'ctamap-vertices' }, svg);
  const compass = htmlElement('div', 'ctamap-compass', widget);
  compass.setAttribute('aria-label', '指北针，北向朝上');
  const arrow = svgElement('svg', { viewBox: '0 0 20 29', 'aria-hidden': 'true' }, compass);
  svgElement('path', { d: 'M10 1L17 23 10 19 3 23Z', class: 'ctamap-compass-back' }, arrow);
  svgElement('path', { d: 'M10 1V19L3 23Z', class: 'ctamap-compass-front' }, arrow);
  htmlElement('span', 'ctamap-compass-north', compass).textContent = 'N';
  const scaleLabel = htmlElement('div', 'ctamap-scale', widget);
  const scaleBar = htmlElement('span', 'ctamap-scale-bar', scaleLabel);
  const scaleText = htmlElement('span', 'ctamap-scale-text', scaleLabel);
  const editPanel = htmlElement('div', 'ctamap-edit-panel', widget);
  widget.insertBefore(editPanel, svg);
  editPanel.hidden = true;
  const editActions = htmlElement('div', 'ctamap-edit-actions', editPanel);
  editActions.setAttribute('role', 'group');
  editActions.setAttribute('aria-label', '边界节点操作');
  const moveButton = htmlElement('button', 'ctamap-edit-move', editActions);
  const insertButton = htmlElement('button', 'ctamap-edit-insert', editActions);
  const deleteButton = htmlElement('button', 'ctamap-edit-delete', editActions);
  const snapButton = htmlElement('button', 'ctamap-edit-snap', editActions);
  for (const [button, text] of [[moveButton, '移动节点'], [insertButton, '插入节点'],
    [deleteButton, '删除节点'], [snapButton, '邻界捕捉']]) {
    button.type = 'button';
    button.textContent = text;
  }
  const editStatus = htmlElement('p', 'ctamap-edit-status', editPanel);
  editStatus.setAttribute('role', 'status');

  const geometry = new Map();
  const countyPaths = new Map();
  const boundaryPaths = new Map();
  const featureCodes = new Map();
  const codeIds = new Map();
  let edges = null;
  let labelModels = [];
  let dataExtent;
  let fitExtent;
  let fitCenter;
  let minimumScale;
  let assignedHandles = new Map();
  let candidates = [];
  let candidatesByKey = new Map();
  let editMode = 'move';
  let activeKey = null;
  let editNotice = null;
  let snapEnabled = false;
  let snapIndex = null;
  let selected = null;
  let compare = null;
  let viewport = [0, 0];
  let camera = [0, 0];
  let fitScale = 1;
  let scale = 1;
  let pendingFrame = 0;
  let tool = 'select';
  let gesture = null;
  const pointers = new Map();
  const coarsePointer = el.ownerDocument.defaultView.matchMedia('(any-pointer: coarse)');
  const layers = { labels: true, boundaries: true, water: true };

  const toScreen = ([x, y]) => [(x - camera[0]) * scale + viewport[0] / 2, (y - camera[1]) * scale + viewport[1] / 2];
  const toWorld = ([x, y]) => [(x - viewport[0] / 2) / scale + camera[0], (y - viewport[1] / 2) / scale + camera[1]];
  const pointFromEvent = event => {
    const rect = svg.getBoundingClientRect();
    return [event.clientX - rect.left, event.clientY - rect.top];
  };

  function setDataset(input, { selectedId } = {}) {
    const next = normalizeDataset(input);
    const { features, terrain, urbanAreas = [], roads = [], waterAreas = [], waterLines = [], bounds } = next;
    const nextLabels = layoutLabels(next);
    const base = el.ownerDocument.createDocumentFragment();
    const water = el.ownerDocument.createDocumentFragment();
    if (terrain?.dataUri && isBounds(terrain.bounds)) {
      const [west, south, east, north] = terrain.bounds;
      const [x, y] = project([west, north]);
      const [right, bottom] = project([east, south]);
      svgElement('image', { href: terrain.dataUri, x, y, width: right - x, height: bottom - y,
        class: 'ctamap-terrain', preserveAspectRatio: 'none' }, base);
    }
    drawVectorGroup(base, urbanAreas, () => 'ctamap-urban');
    drawVectorGroup(base, roads, row => `ctamap-road ctamap-road--${row.kind}`);
    drawVectorGroup(water, waterAreas, row => row.kind === 'river' ? 'ctamap-river-area' : 'ctamap-lake');
    drawVectorGroup(water, waterLines, row => majorRivers.has(row.name) ? 'ctamap-river ctamap-river--main' : 'ctamap-river');

    if (gesture) finishDrag(false);
    pointers.clear();
    resetEditSelection();
    const previousId = selected;
    const previousCode = featureCodes.get(selected);
    selected = null;
    compare = null;
    redrawCompare();
    selectedPath.removeAttribute('d');
    selectedPath.removeAttribute('data-selected-id');
    localBase.replaceChildren(base);
    waterGroup.replaceChildren(water);
    textLayer.replaceChildren();
    countyGroup.replaceChildren();
    borders.replaceChildren();
    geometry.clear();
    countyPaths.clear();
    boundaryPaths.clear();
    featureCodes.clear();
    codeIds.clear();
    snapIndex = null;
    for (const feature of features) {
      const { id, name, code, geometry: initial } = feature;
      geometry.set(id, initial);
      if (code !== undefined) {
        featureCodes.set(id, code);
        codeIds.set(code, codeIds.has(code) ? null : id);
      }
      const path = geometryPath(initial);
      const county = svgElement('path', { class: 'ctamap-county', 'data-feature-id': id, d: path }, countyGroup);
      svgElement('title', {}, county).textContent = name;
      countyPaths.set(id, county);
      boundaryPaths.set(id, svgElement('path', {
        class: `ctamap-boundary${feature.city === '宜宾市' ? ' ctamap-boundary--yibin' : ''}`, d: path,
      }, borders));
    }
    edges = null;
    labelModels = nextLabels;

    const [west, south, east, north] = bounds;
    dataExtent = [...project([west, north]), ...project([east, south])];
    const [viewWest, viewSouth, viewEast, viewNorth] = isBounds(next.viewBounds) ? next.viewBounds : bounds;
    const topLeft = project([viewWest, viewNorth]);
    const bottomRight = project([viewEast, viewSouth]);
    fitExtent = [...topLeft, ...bottomRight];
    fitCenter = isPoint(next.focusCenter) ? project(next.focusCenter) : midpoint(topLeft, bottomRight);
    svg.setAttribute('aria-label', [next.regionName ?? next.region, next.year, '行政区划地图']
      .filter(value => typeof value === 'string' || typeof value === 'number').join(' '));
    const target = resolveId(selectedId) ?? resolveId(previousId) ?? resolveId(previousCode)
      ?? resolveId(next.defaultId) ?? features[0]?.id;
    if (target !== undefined) select(target);
    else rebuildHandles();
    resize();
    fit();
    return selected;
  }

  function resolveId(id) {
    if (id == null) return undefined;
    const key = asId(id);
    return geometry.has(key) ? key : codeIds.get(key) ?? undefined;
  }

  function keepInData() {
    const [dataLeft, dataTop, dataRight, dataBottom] = dataExtent;
    const halfX = viewport[0] / (2 * scale);
    const halfY = viewport[1] / (2 * scale);
    const limit = (value, a, b, half) => {
      const padding = half * 0.58;
      const start = a + half - padding;
      const end = b - half + padding;
      return start > end ? (a + b) / 2 : clamp(value, start, end);
    };
    camera = [limit(camera[0], dataLeft, dataRight, halfX), limit(camera[1], dataTop, dataBottom, halfY)];
  }

  function renderLabels() {
    if (!layers.labels) return;
    const padded = [];
    const width = viewport[0];
    const height = viewport[1];
    const zoom = scale / fitScale;
    const visible = labelModels.filter(label => (label.minZoom ?? 0) <= zoom && (label.kind !== 'river' || layers.water));
    visible.sort((a, b) => (a.id === selected ? 0 : a.priority) - (b.id === selected ? 0 : b.priority));
    const shown = document.createDocumentFragment();
    for (const label of visible) {
      const active = label.id === selected;
      const size = active ? 17 : label.kind === 'city' ? 15 : label.kind === 'county' ? 13 : 10.5;
      const padding = label.kind === 'town' ? 10 : 7;
      const measure = [...label.name].length * size;
      const halfWidth = measure / 2 + padding;
      const halfHeight = size / 2 + padding;
      const lift = label.kind === 'river' ? 8 : 0;
      let placement = null;
      for (const anchor of label.anchors ?? [label.point]) {
        const [x, anchorY] = toScreen(anchor);
        const y = anchorY - lift;
        const rect = [x - halfWidth, y - halfHeight, x + halfWidth, y + halfHeight];
        if (rect[0] < 8 || rect[2] > width - 8 || rect[1] < 16 || rect[3] > height - 34) continue;
        if ((rect[1] < 55 && (rect[0] < 170 || rect[2] > width - 105))
          || (basemapControl && rect[1] < 92 && rect[0] < 145)) continue;
        if (padded.some(box => rect[0] < box[2] && rect[2] > box[0] && rect[1] < box[3] && rect[3] > box[1])) continue;
        padded.push(rect);
        placement = [x, y];
        break;
      }
      if (!placement) continue;
      const [x, y] = placement;
      const mark = svgElement('g', {
        class: `ctamap-label ctamap-label--${label.kind}${active ? ' ctamap-label--active' : ''}`,
        transform: `translate(${x.toFixed(1)} ${y.toFixed(1)})`,
      }, shown);
      if (label.kind === 'city' || label.kind === 'town') {
        svgElement('circle', { cx: -measure / 2 - 5, cy: 0, r: label.kind === 'city' ? 2.5 : 1.5 }, mark);
      }
      svgElement('text', { 'text-anchor': 'middle', 'dominant-baseline': 'central', 'font-size': size }, mark).textContent = label.name;
    }
    textLayer.replaceChildren(shown);
  }

  function renderEditStatus() {
    if (tool !== 'vertex') return;
    const active = assignedHandles.has(activeKey) ? candidatesByKey.get(activeKey) : null;
    const inserting = editMode === 'insert';
    const canDelete = !inserting && active && !active.issue && active.count > 3;
    moveButton.setAttribute('aria-pressed', String(!inserting));
    insertButton.setAttribute('aria-pressed', String(inserting));
    snapButton.textContent = snapEnabled ? '捕捉已开' : '捕捉已关';
    snapButton.setAttribute('aria-label', '邻界节点捕捉');
    snapButton.setAttribute('aria-pressed', String(snapEnabled));
    snapButton.title = '拖动时捕捉到当前载入地图上的相邻要素节点';
    deleteButton.setAttribute('aria-disabled', String(!canDelete));
    deleteButton.title = inserting || !active ? '请先选中要删除的节点。'
      : active.issue ? editMessages[active.issue] : canDelete ? '删除选中的节点（Delete）' : editMessages.minimum;
    const statuses = [...assignedHandles.keys()].map(key => candidatesByKey.get(key)).filter(Boolean);
    const insertHint = coarsePointer.matches ? '点按边界上的加号插入节点。' : '点按边界上的加号，或用 Tab 选中后按 Enter。';
    const moveHint = coarsePointer.matches ? '拖动节点可移动，点按节点后可删除。'
      : '拖动节点可移动，点按可选中。用 Tab 聚焦节点后可用方向键微调。';
    const hint = selected === null ? '请先选择要编辑的地图要素。'
      : !statuses.length ? '当前视野没有可操作的节点。请平移或放大到所选边界。'
      : statuses.every(candidate => candidate.issue) ? editMessages[statuses[0].issue]
      : inserting ? insertHint
      : active?.issue ? editMessages[active.issue]
      : active?.count === 3 ? '此闭环已有最少的 3 个节点。可移动或插入节点。'
      : active?.shared ? sharedHint : moveHint;
    const text = editNotice?.text ?? hint;
    editStatus.dataset.state = editNotice?.state ?? 'hint';
    if (editStatus.textContent !== text) editStatus.textContent = text;
  }

  function showEditStatus(text, state = 'hint') {
    editNotice = text ? { text, state } : null;
    renderEditStatus();
  }

  function makeHandle(candidate) {
    const inserting = editMode === 'insert';
    const handle = svgElement('g', {
      class: `ctamap-vertex${inserting ? ' ctamap-vertex--insert' : ''}`,
      'data-vertex-key': candidate.key, tabindex: 0, role: 'button',
    }, handles);
    svgElement('circle', { class: 'ctamap-vertex-target', r: 16 }, handle);
    svgElement('circle', { class: 'ctamap-vertex-mark', r: inserting ? 6 : 4.5 }, handle);
    if (inserting) svgElement('path', { class: 'ctamap-vertex-plus', d: 'M-3 0H3M0 -3V3' }, handle);
    return handle;
  }

  function renderHandles() {
    if (tool !== 'vertex') return;
    const handleSize = coarsePointer.matches ? 44 : 32;
    const radius = handleSize / 2;
    const canvasRect = svg.getBoundingClientRect();
    const panelRect = editPanel.getBoundingClientRect();
    const protectedKeys = [activeKey, el.ownerDocument.activeElement?.getAttribute('data-vertex-key')];
    const priority = [...new Set(protectedKeys)].map(key => candidatesByKey.get(key)).filter(Boolean);
    const grid = new Map();
    const retained = new Map();
    for (const candidate of [...priority, ...candidates]) {
      if (retained.has(candidate.key)) continue;
      const drag = gesture?.type === 'vertex' && gesture.vertex.key === candidate.key ? gesture : null;
      const [x, y] = toScreen(drag ? drag.current : candidate.point);
      if (!drag && (x < radius || x > viewport[0] - radius || y < radius || y > viewport[1] - radius
        || (x + radius > panelRect.left - canvasRect.left && x - radius < panelRect.right - canvasRect.left
          && y + radius > panelRect.top - canvasRect.top && y - radius < panelRect.bottom - canvasRect.top))) continue;
      const column = Math.floor(x / handleSize);
      const row = Math.floor(y / handleSize);
      let overlaps = false;
      for (let i = column - 1; i <= column + 1; i++) {
        for (let j = row - 1; j <= row + 1; j++) {
          if ((grid.get(`${i}:${j}`) ?? []).some(point => distance(point, [x, y]) < handleSize)) overlaps = true;
        }
      }
      if (!drag && overlaps && !protectedKeys.includes(candidate.key)) continue;
      const cell = `${column}:${row}`;
      if (!grid.has(cell)) grid.set(cell, []);
      grid.get(cell).push([x, y]);
      const handle = assignedHandles.get(candidate.key) ?? makeHandle(candidate);
      handle.setAttribute('transform', `translate(${x} ${y})`);
      handle.dataset.shared = candidate.shared;
      handle.dataset.invalid = Boolean(drag?.error);
      handle.setAttribute('aria-disabled', String(Boolean(candidate.issue)));
      if (editMode === 'move') handle.setAttribute('aria-pressed', String(candidate.key === activeKey));
      const kind = editMode === 'insert' ? '在边上插入节点' : `边界节点 ${candidate.index + 1}`;
      const label = [kind, candidate.shared && '共边', candidate.issue && editMessages[candidate.issue]];
      handle.setAttribute('aria-label', label.filter(Boolean).join('，'));
      retained.set(candidate.key, handle);
    }
    for (const [key, handle] of assignedHandles) {
      if (retained.has(key)) continue;
      if (handle === el.ownerDocument.activeElement) svg.focus({ preventScroll: true });
      handle.remove();
    }
    assignedHandles = retained;
    renderEditStatus();
  }

  function renderScale() {
    const latitude = unproject(camera)[1];
    const metersPerPixel = 111319.49 * Math.cos(latitude * RADIANS) / (scale * WORLD_UNIT);
    const available = metersPerPixel * 98;
    const magnitude = 10 ** Math.floor(Math.log10(available));
    const multiplier = [5, 2, 1].find(value => value * magnitude <= available) ?? 1;
    const length = multiplier * magnitude;
    scaleBar.style.width = `${length / metersPerPixel}px`;
    scaleText.textContent = length >= 1000 ? `${length / 1000} 公里` : `${length} 米`;
  }

  function render() {
    pendingFrame = 0;
    if (!viewport[0] || !viewport[1]) return;
    const [x, y] = toScreen([0, 0]);
    world.setAttribute('transform', `translate(${x} ${y}) scale(${scale})`);
    const interacting = gesture?.type === 'pinch' || (gesture?.type === 'pan' && gesture.moved);
    basemap.render({ scale, viewport, toWorld, toScreen, interacting });
    renderLabels();
    renderHandles();
    renderScale();
  }

  function requestRender() {
    if (!pendingFrame) pendingFrame = requestAnimationFrame(render);
  }

  function changeScale(nextScale, point, anchor = toWorld(point)) {
    basemap.pause();
    scale = clamp(nextScale, minimumScale, fitScale * 13);
    camera = [anchor[0] - (point[0] - viewport[0] / 2) / scale, anchor[1] - (point[1] - viewport[1] / 2) / scale];
    keepInData();
    requestRender();
  }

  function fit() {
    if (gesture) finishDrag(false);
    camera = [...fitCenter];
    scale = fitScale;
    requestRender();
  }

  function resize() {
    const rect = svg.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    if (gesture?.type === 'vertex' && (rect.width !== viewport[0] || rect.height !== viewport[1])) finishDrag(false);
    const zoom = scale / fitScale;
    viewport = [rect.width, rect.height];
    const [left, top, right, bottom] = fitExtent;
    const frameWidth = 2 * Math.max(fitCenter[0] - left, right - fitCenter[0], 1);
    const frameHeight = 2 * Math.max(fitCenter[1] - top, bottom - fitCenter[1], 1);
    fitScale = Math.min(rect.width * 0.9 / frameWidth, rect.height * 0.9 / frameHeight);
    minimumScale = Math.min(fitScale, rect.width / Math.max(1, dataExtent[2] - dataExtent[0]),
      rect.height / Math.max(1, dataExtent[3] - dataExtent[1])) * 0.68;
    scale = fitScale * zoom;
    svg.setAttribute('viewBox', `0 0 ${rect.width} ${rect.height}`);
    keepInData();
    requestRender();
  }

  function redrawCompare(activeGeometry) {
    if (!compare) {
      compareGroup.setAttribute('visibility', 'hidden');
      compareLine.removeAttribute('data-compare-id');
      return;
    }
    const live = activeGeometry ?? geometry.get(compare.id);
    compareLine.setAttribute('data-compare-id', compare.id);
    compareLine.setAttribute('d', compare.path);
    compareArea.setAttribute('d', compare.path + geometryPath(live));
    compareGroup.removeAttribute('visibility');
  }

  function redrawGeometry(id, next) {
    const path = geometryPath(next);
    countyPaths.get(id).setAttribute('d', path);
    boundaryPaths.get(id).setAttribute('d', path);
    if (id === selected) selectedPath.setAttribute('d', path);
    if (compare?.id === id) redrawCompare(next);
  }

  function resetEditSelection() {
    if (handles.contains(el.ownerDocument.activeElement)) svg.focus({ preventScroll: true });
    handles.replaceChildren();
    assignedHandles.clear();
    activeKey = null;
    editNotice = null;
  }

  function rebuildHandles() {
    candidates = [];
    if (tool === 'vertex' && selected !== null) {
      if (!edges) {
        edges = new Map();
        for (const [id, shape] of geometry) updateEdgeOwners(edges, id, shape);
      }
      candidates = editCandidates(geometry.get(selected), edges, selected, editMode);
    }
    candidatesByKey = new Map(candidates.map(candidate => [candidate.key, candidate]));
    requestRender();
  }

  function select(id) {
    id = resolveId(id);
    if (id === undefined) return false;
    if (id === selected) return true;
    if (gesture) finishDrag(false);
    resetEditSelection();
    snapIndex = null;
    countyPaths.get(selected)?.classList.remove('is-selected');
    selected = id;
    countyPaths.get(id).classList.add('is-selected');
    selectedPath.setAttribute('data-selected-id', id);
    selectedPath.setAttribute('d', geometryPath(geometry.get(id)));
    rebuildHandles();
    return true;
  }

  function applyGeometry(id, next) {
    if (edges) {
      updateEdgeOwners(edges, id, geometry.get(id), true);
      updateEdgeOwners(edges, id, next);
    }
    if (id !== selected) snapIndex = null;
    geometry.set(id, next);
    redrawGeometry(id, next);
  }

  function setGeometry(id, next) {
    id = resolveId(id);
    if (id === undefined || !geometryBounds(next)) return false;
    if (id === selected) {
      // The caller may echo the same geometry during its edit callback.
      if (JSON.stringify(geometry.get(id)) === JSON.stringify(next)) return true;
      if (gesture?.type === 'vertex') finishDrag(false);
      resetEditSelection();
    }
    applyGeometry(id, clone(next));
    if (tool === 'vertex') {
      if (gesture?.type === 'vertex' && id !== selected) requestRender();
      else rebuildHandles();
    }
    return true;
  }

  function showCompare(id, oldGeometry) {
    id = resolveId(id);
    compare = id !== undefined && geometryBounds(oldGeometry) ? { id, path: geometryPath(oldGeometry) } : null;
    redrawCompare();
  }

  function setLayers(changes) {
    for (const key of Object.keys(layers)) {
      if (typeof changes[key] === 'boolean') layers[key] = changes[key];
    }
    textLayer.setAttribute('visibility', layers.labels ? 'visible' : 'hidden');
    waterGroup.setAttribute('visibility', layers.water ? 'visible' : 'hidden');
    borders.setAttribute('visibility', layers.boundaries ? 'visible' : 'hidden');
    selectedPath.setAttribute('visibility', layers.boundaries ? 'visible' : 'hidden');
    widget.classList.toggle('ctamap-map--no-boundaries', !layers.boundaries);
    requestRender();
  }

  function setTool(next) {
    if (!knowsTool.has(next) || next === tool) return;
    if (gesture) finishDrag(false);
    tool = next;
    widget.dataset.tool = next;
    editPanel.hidden = next !== 'vertex';
    editMode = 'move';
    resetEditSelection();
    rebuildHandles();
  }

  function setEditMode(next) {
    if (next === editMode) return;
    if (gesture) finishDrag(false);
    editMode = next;
    resetEditSelection();
    rebuildHandles();
    renderHandles();
  }

  function activateVertex(candidate) {
    activeKey = candidate.key;
    showEditStatus(candidate.issue ? editMessages[candidate.issue] : null, candidate.issue ? 'error' : 'hint');
    requestRender();
  }

  function commitEdit(result, candidate, operation, focus = false, snapped = false) {
    if (result.error) {
      showEditStatus(editMessages[result.error], 'error');
      return;
    }
    const { after, key } = result;
    if (!after) return;
    const id = selected;
    applyGeometry(id, after);
    // Insert mode stays active so separate edges can be edited in succession.
    activeKey = operation === 'insert' ? null : key;
    const message = { move: '已移动节点。', insert: '已在边上插入节点。', delete: '已删除节点。' }[operation];
    const text = snapped ? `已捕捉到邻界节点。${sharedHint}` : candidate.shared ? `${message}${sharedHint}` : message;
    editNotice = { text, state: 'success' };
    rebuildHandles();
    renderHandles();
    if (focus) (assignedHandles.get(key) ?? svg).focus({ preventScroll: true });
    onEdit?.(id, clone(after));
  }

  function applyEdit(candidate, operation, focus = false, point) {
    if (operation === 'delete' && editMode !== 'move') {
      showEditStatus('请切换到移动节点，再选中要删除的节点。', 'error');
      return;
    }
    if (!candidate) {
      showEditStatus(selected === null ? '请先选择要编辑的地图要素。' : '请先点按或聚焦要删除的节点。', 'error');
      return;
    }
    commitEdit(editVertex(geometry.get(selected), candidate, operation, point), candidate, operation, focus);
  }

  moveButton.addEventListener('click', () => setEditMode('move'));
  insertButton.addEventListener('click', () => setEditMode('insert'));
  deleteButton.addEventListener('click', () => applyEdit(
    assignedHandles.has(activeKey) ? candidatesByKey.get(activeKey) : null, 'delete'));
  snapButton.addEventListener('click', () => {
    if (gesture) finishDrag(false);
    snapEnabled = !snapEnabled;
    showEditStatus(snapEnabled
      ? '捕捉已启用。拖动节点靠近本图邻区节点时会吸附，可放大后微调。'
      : '捕捉已关闭。拖动按落点移动节点。');
  });

  function nearestSnap(point, screenRadius) {
    if (!snapIndex) {
      snapIndex = [];
      for (const [id, shape] of geometry) {
        if (id === selected) continue;
        for (const ring of polygonRings(shape).flat()) {
          for (let i = 0; i < ring.length - 1; i++) {
            snapIndex.push({ coordinate: ring[i], point: project(ring[i]) });
          }
        }
      }
      snapIndex.sort((a, b) => a.point[0] - b.point[0]);
    }
    let radius = screenRadius / scale;
    const [x] = point;
    let start = 0;
    let end = snapIndex.length;
    while (start < end) {
      const middle = Math.floor((start + end) / 2);
      if (snapIndex[middle].point[0] < x - radius) start = middle + 1;
      else end = middle;
    }
    let nearest = null;
    for (let index = start; index < snapIndex.length && snapIndex[index].point[0] <= x + radius; index++) {
      const candidate = snapIndex[index];
      const separation = distance(candidate.point, point);
      if (separation < radius) {
        nearest = candidate;
        radius = separation;
      }
    }
    return nearest;
  }

  function finishDrag(commit) {
    const finished = gesture;
    gesture = null;
    widget.removeAttribute('data-dragging');
    if (finished?.type !== 'vertex') {
      if (finished?.type === 'pinch' || finished?.moved) requestRender();
      return;
    }
    if (commit && finished.result?.after) {
      commitEdit(finished.result, finished.vertex, 'move', false, finished.snapped);
      return;
    }
    if (finished.result?.after) redrawGeometry(finished.id, finished.before);
    if (!commit) showEditStatus(null);
    requestRender();
  }

  function previewDrag(point) {
    const { vertex, start, before } = gesture;
    const dx = point[0] - start[0];
    const dy = point[1] - start[1];
    const moved = Math.hypot(dx, dy) >= gesture.threshold;
    const current = moved ? [vertex.point[0] + dx / scale, vertex.point[1] + dy / scale] : vertex.point;
    const snapped = moved && snapEnabled ? nearestSnap(current, gesture.snapRadius) : null;
    const coordinate = snapped ? snapped.coordinate.slice(0, 2) : unproject(current).map(value => Number(value.toFixed(6)));
    const result = moved ? editVertex(before, vertex, 'move', coordinate) : {};
    if (result.after || gesture.result?.after) redrawGeometry(gesture.id, result.after ?? before);
    gesture.current = snapped?.point ?? current;
    gesture.result = result;
    gesture.error = result.error;
    gesture.snapped = Boolean(snapped);
    const text = result.error ? editMessages[result.error] : snapped ? '已对准邻界节点。' : null;
    showEditStatus(text, result.error ? 'error' : 'hint');
    requestRender();
  }

  function beginPinch() {
    if (gesture) finishDrag(false);
    const [a, b] = pointers.values();
    gesture = { type: 'pinch', separation: Math.max(1, distance(a, b)), scale, anchor: toWorld(midpoint(a, b)) };
    basemap.pause();
  }

  svg.addEventListener('pointerdown', event => {
    if (event.button !== 0) return;
    const point = pointFromEvent(event);
    pointers.set(event.pointerId, point);
    svg.setPointerCapture(event.pointerId);
    if (pointers.size > 1) {
      if (pointers.size === 2) beginPinch();
      return;
    }
    const key = event.target.closest('[data-vertex-key]')?.dataset.vertexKey;
    const vertex = candidatesByKey.get(key);
    const threshold = event.pointerType === 'touch' ? 7 : 3;
    if (vertex && editMode === 'move') {
      activateVertex(vertex);
      assignedHandles.get(key)?.focus({ preventScroll: true });
      gesture = { type: 'vertex', pointer: event.pointerId, id: selected, vertex, start: point, current: vertex.point,
        before: geometry.get(selected), threshold, snapRadius: event.pointerType === 'touch' ? 14 : 10 };
      widget.dataset.dragging = 'vertex';
      event.preventDefault();
      return;
    }
    if (vertex) event.preventDefault();
    gesture = { type: 'pan', pointer: event.pointerId, start: point, camera: [...camera], moved: false,
      featureId: event.target.closest('[data-feature-id]')?.dataset.featureId, insert: vertex, threshold };
  });

  svg.addEventListener('pointermove', event => {
    if (!pointers.has(event.pointerId)) return;
    const point = pointFromEvent(event);
    pointers.set(event.pointerId, point);
    if (!gesture) return;
    if (gesture.type === 'pinch') {
      const [a, b] = pointers.values();
      if (b) changeScale(gesture.scale * distance(a, b) / gesture.separation, midpoint(a, b), gesture.anchor);
      return;
    }
    if (event.pointerId !== gesture.pointer) return;
    if (gesture.type === 'vertex') {
      previewDrag(point);
      return;
    }
    const dx = point[0] - gesture.start[0];
    const dy = point[1] - gesture.start[1];
    if (Math.hypot(dx, dy) >= Math.max(4, gesture.threshold)) gesture.moved = true;
    if (gesture.moved) {
      widget.dataset.dragging = 'pan';
      basemap.pause();
      camera = [gesture.camera[0] - dx / scale, gesture.camera[1] - dy / scale];
      keepInData();
      requestRender();
    }
  });

  function endPointer(event, canceled = false) {
    const last = pointers.get(event.pointerId);
    if (!pointers.delete(event.pointerId)) return;
    if (gesture?.type === 'pinch') {
      if (pointers.size >= 2) beginPinch();
      else finishDrag(false);
      return;
    }
    if (event.pointerId !== gesture?.pointer) return;
    const point = pointFromEvent(event);
    if (!canceled && gesture.type === 'vertex' && !samePoint(last, point)) previewDrag(point);
    const clicked = !canceled && gesture.type === 'pan' && !gesture.moved && tool !== 'pan'
      && distance(gesture.start, point) < Math.max(4, gesture.threshold);
    const { insert, featureId } = gesture;
    finishDrag(!canceled);
    if (clicked && insert) applyEdit(insert, 'insert');
    else if (clicked && featureId && select(featureId)) onSelect?.(featureId);
  }

  svg.addEventListener('pointerup', event => endPointer(event));
  svg.addEventListener('pointercancel', event => endPointer(event, true));
  svg.addEventListener('lostpointercapture', event => endPointer(event, true));
  svg.addEventListener('wheel', event => {
    if (gesture || !viewport[0]) return;
    event.preventDefault();
    const delta = event.deltaY * (event.deltaMode === 1 ? 17 : event.deltaMode === 2 ? viewport[1] : 1);
    changeScale(scale * Math.exp(clamp(-delta * 0.002, -0.5, 0.5)), pointFromEvent(event));
  }, { passive: false });

  function zoom(delta) {
    if (!Number.isFinite(delta) || !viewport[0]) return;
    if (gesture?.type === 'vertex') finishDrag(false);
    changeScale(scale * (1.38 ** delta), [viewport[0] / 2, viewport[1] / 2]);
  }

  svg.addEventListener('focusin', event => {
    const candidate = candidatesByKey.get(event.target.closest('[data-vertex-key]')?.dataset.vertexKey);
    if (candidate && editMode === 'move' && candidate.key !== activeKey) activateVertex(candidate);
  });

  widget.addEventListener('keydown', event => {
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.key === 'Escape' && gesture) {
      finishDrag(false);
      event.preventDefault();
      return;
    }
    if (!svg.contains(event.target) || gesture) return;
    const directions = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
    const direction = directions[event.key];
    const vertex = candidatesByKey.get(event.target.closest('[data-vertex-key]')?.dataset.vertexKey);
    if (direction && vertex && editMode === 'move') {
      const point = vertex.point.map((value, axis) => value + direction[axis] * (event.shiftKey ? 6 : 1) / scale);
      applyEdit(vertex, 'move', true, unproject(point).map(value => Number(value.toFixed(6))));
    } else if (vertex && (event.key === 'Enter' || event.key === ' ')) {
      if (!event.repeat) {
        if (editMode === 'insert') applyEdit(vertex, 'insert', true);
        else activateVertex(vertex);
      }
    } else if (vertex && editMode === 'move' && (event.key === 'Delete' || event.key === 'Backspace')) {
      if (!event.repeat) applyEdit(vertex, 'delete', true);
    } else if (direction) {
      camera = camera.map((value, axis) => value + direction[axis] * 45 / scale);
      keepInData();
      requestRender();
    } else if (event.key === '+' || event.key === '=') zoom(1);
    else if (event.key === '-') zoom(-1);
    else if (event.key === 'Home') fit();
    else return;
    event.preventDefault();
  });

  setDataset(dataset);
  const observer = new ResizeObserver(resize);
  observer.observe(widget);
  new ResizeObserver(requestRender).observe(editPanel);
  coarsePointer.addEventListener('change', requestRender);

  return { select, setTool, setLayers, zoom, fit, setGeometry, showCompare, setDataset,
    setBasemap: basemap.set, getBasemap: basemap.get, getSelectedId: () => selected,
    getGeometry: id => {
      const key = resolveId(id);
      return key === undefined ? undefined : clone(geometry.get(key));
    } };
}
