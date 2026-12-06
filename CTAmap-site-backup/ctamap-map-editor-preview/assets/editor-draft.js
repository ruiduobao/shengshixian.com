export function sameGeometry(a, b) {
  return a === b || (a?.type === b?.type && JSON.stringify(a?.coordinates) === JSON.stringify(b?.coordinates));
}

function sameWork(a, b) {
  return a.title === b.title && a.note === b.note && a.baseVersion === b.baseVersion &&
    sameGeometry(a.proposedFeature.geometry, b.proposedFeature.geometry);
}

function content({ title, note, baseVersion, baseFeature, proposedFeature }) {
  return { title, note, baseVersion, baseFeature, proposedFeature };
}

export function createWorkDraft(proposal) {
  const undo = [];
  const redo = [];
  let saved = proposal;
  let value = content(saved);
  let group = null;

  return {
    get value() { return { ...saved, ...value }; },
    get dirty() { return !sameWork(value, saved); },
    get canUndo() { return undo.length > 0; },
    get canRedo() { return redo.length > 0; },
    endGroup() { group = null; },
    change(patch, field = null, now = Date.now()) {
      const next = { ...value, ...patch };
      if (sameWork(value, next)) return;
      if (!field || group?.field !== field || now - group.at > 750) {
        undo.push(value);
        // Large geometries are shared between snapshots unless a vertex edit replaces them.
        if (undo.length > 30) undo.shift();
      }
      value = next;
      group = field ? { field, at: now } : null;
      redo.length = 0;
    },
    step(direction) {
      const [from, to] = direction === 'undo' ? [undo, redo] : [redo, undo];
      group = null;
      if (!from.length) return false;
      to.push(value);
      value = from.pop();
      return true;
    },
    checkpoint(proposal, { reset = false } = {}) {
      saved = proposal;
      value = content(saved);
      if (reset) undo.length = redo.length = 0;
      group = null;
    },
  };
}

const radians = Math.PI / 180;
const earthRadiusKm = 6371.0088;

function ringArea(ring) {
  let sum = 0;
  for (let i = 1; i < ring.length; i += 1) {
    const [lon1, lat1] = ring[i - 1];
    const [lon2, lat2] = ring[i];
    const delta = ((lon2 - lon1 + 540) % 360 - 180) * radians;
    sum += delta * (Math.sin(lat1 * radians) + Math.sin(lat2 * radians));
  }
  return Math.abs(sum) * earthRadiusKm ** 2 / 2;
}

export function geometrySummary(geometry) {
  if (!geometry || !['Polygon', 'MultiPolygon'].includes(geometry.type)) return null;
  const polygons = geometry.type === 'Polygon' ? [geometry.coordinates] : geometry.coordinates;
  let rings = 0;
  let vertices = 0;
  let area = 0;
  for (const polygon of polygons) {
    rings += polygon.length;
    for (const [index, ring] of polygon.entries()) {
      vertices += Math.max(0, ring.length - 1);
      area += (index === 0 ? 1 : -1) * ringArea(ring);
    }
  }
  return { parts: polygons.length, holes: rings - polygons.length, vertices, area };
}
