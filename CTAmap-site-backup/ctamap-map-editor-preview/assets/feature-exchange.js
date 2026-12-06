const FILE_LIMIT = 8 * 1024 * 1024;
const ONLINE_GEOMETRY_LIMIT = 64 * 1024;
const encoder = new TextEncoder();
const isObject = (value) => value !== null && typeof value === 'object' && !Array.isArray(value);
const wgs84 = new Set(['EPSG:4326', 'urn:ogc:def:crs:EPSG::4326', 'urn:ogc:def:crs:EPSG:6.6:4326',
  'OGC:CRS84', 'urn:ogc:def:crs:OGC:1.3:CRS84']);

function checkCrs(value) {
  if (Object.hasOwn(value, 'crs') && (value.crs?.type !== 'name' || !wgs84.has(value.crs.properties?.name))) {
    throw new Error('请在 GIS 中转换为 WGS84 经度、纬度后，再导出 GeoJSON。');
  }
}

function validRing(ring) {
  if (!Array.isArray(ring) || ring.length < 4) return false;
  const first = ring[0];
  const dimensions = first?.length;
  if (dimensions !== 2 && dimensions !== 3) return false;
  const positions = new Set();
  let doubleArea = 0;
  for (let i = 0; i < ring.length; i++) {
    const pos = ring[i];
    if (!Array.isArray(pos) || pos.length !== dimensions || !pos.every(Number.isFinite) ||
        Math.abs(pos[0]) > 180 || Math.abs(pos[1]) > 90) return false;
    positions.add(`${pos[0]},${pos[1]}`);
    if (i) {
      const previous = ring[i - 1];
      doubleArea += (previous[0] - first[0]) * (pos[1] - first[1]) - (pos[0] - first[0]) * (previous[1] - first[1]);
    }
  }
  return positions.size >= 3 && doubleArea !== 0 && ring.at(-1).every((value, i) => value === first[i]);
}

function validPolygon(polygon) {
  return Array.isArray(polygon) && polygon.length > 0 && polygon.every(validRing);
}

function checkTarget(value, target) {
  if (Object.hasOwn(value, 'ctamap')) {
    const context = value.ctamap;
    if (!isObject(context) || ['featureId', 'year', 'level', 'province', 'dataset'].some(key => context[key] !== target[key])) {
      throw new Error('文件的 CTAmap 数据范围或要素 ID 与当前选择不符。');
    }
  }
}

export function importGeometry(value, target, online = false) {
  if (!isObject(value)) throw new Error('请选择有效的 GeoJSON。');
  checkCrs(value);
  checkTarget(value, target);
  let item = value;
  if (value.type === 'FeatureCollection') {
    if (!Array.isArray(value.features) || value.features.length !== 1 || value.features[0]?.type !== 'Feature') {
      throw new Error('每次只能导入含一个要素的 GeoJSON。');
    }
    item = value.features[0];
  }
  if (item.type === 'Feature') {
    checkCrs(item);
    checkTarget(item, target);
    const props = item.properties;
    const ids = [props?.featureId, props?.feature_id].filter(id => id != null);
    // GIS drivers can generate a numeric FID when converting formats. A stable property still has to match.
    if (item.id != null && (!ids.length || !/^\d+$/.test(String(item.id)))) ids.push(item.id);
    if (ids.some(id => String(id) !== target.featureId) ||
        (props?.year != null && String(props.year) !== String(target.year)) ||
        (props?.level != null && props.level !== target.level) ||
        (props?.provinceCode != null && String(props.provinceCode) !== target.province)) {
      throw new Error('文件标识与当前要素不符。请核对年度要素 ID、年份和层级。');
    }
    item = item.geometry;
  }
  if (!isObject(item)) throw new Error('GeoJSON 缺少边界几何。');
  checkCrs(item);
  const { type, coordinates } = item;
  const valid = type === 'Polygon' ? validPolygon(coordinates) : type === 'MultiPolygon' &&
    Array.isArray(coordinates) && coordinates.length > 0 && coordinates.every(validPolygon);
  if (!valid) throw new Error('仅支持 WGS84 Polygon 或 MultiPolygon。请检查闭合、坐标范围及退化边界。');
  const geometry = { type, coordinates };
  if (online && encoder.encode(JSON.stringify(geometry)).length > ONLINE_GEOMETRY_LIMIT) {
    throw new Error('在线提案的边界上限为 64 KiB，请在 GIS 中处理后重新导入。');
  }
  return geometry;
}

export async function readGeoJSON(file, target, online) {
  if (file.size > FILE_LIMIT) throw new Error('GeoJSON 文件上限为 8 MiB。');
  if (/\.gpkg$/i.test(file.name)) throw new Error('请先在 GIS 中将目标要素另存为 WGS84 GeoJSON。');
  let value;
  try {
    value = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer()));
  } catch {
    throw new Error('文件须为有效的 UTF-8 GeoJSON。');
  }
  return importGeometry(value, target, online);
}

export function exchangeFeature(feature, target, metadata) {
  return {
    type: 'Feature', id: target.featureId,
    properties: { ...feature.properties, featureId: target.featureId, year: target.year,
      level: target.level, provinceCode: target.province },
    geometry: { type: feature.geometry.type, coordinates: feature.geometry.coordinates },
    ctamap: { ...target, ...metadata },
  };
}

export function downloadJSON(data, filename, type = 'application/json') {
  const url = URL.createObjectURL(new Blob([JSON.stringify(data) + '\n'], { type }));
  const link = document.createElement('a');
  link.href = url;
  link.download = filename.replace(/[\\/:*?"<>|\u0000-\u001f]/g, '_');
  document.body.append(link);
  try {
    link.click();
  } finally {
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}

const events = {
  establish: { label: '建置', before: [0, Infinity], after: [1, 1], guidance: '填写一个新设要素。原有来源单位可一并列出。' },
  abolish: { label: '撤销', before: [1, 1], after: [0, Infinity], guidance: '填写一个拟撤销要素。若有承接单位，请列入拟议要素。' },
  merge: { label: '合并', before: [2, Infinity], after: [1, 1], guidance: '填写至少两个原有要素和一个承接要素。' },
  add_observation: { label: '补录观测', before: [0, 0], after: [1, 1], guidance: '在拟议要素中填写一条待补录观测。' },
  remove_observation: { label: '移除观测', before: [1, 1], after: [0, 0], guidance: '在原有要素中填写一条待移除观测。' },
};

export function lifecycleForm() {
  return `<details class="panel-section"><summary>起草沿革提案</summary>
    <p class="sub">下载后交维护者人工审核。每行填写一个要素的年度 ID 或名称及代码。补录、移除观测用于订正数据记录。</p>
    <form id="lifecycle-draft">
      <label class="field">拟议操作<select name="eventType" required>${Object.entries(events).map(([value, { label }]) => `<option value="${value}">${label}</option>`).join('')}</select></label>
      <label class="field">拟议生效日期（待核时留空）<input type="date" name="effectiveDate" max="9999-12-31"></label>
      <label class="field">原有要素<textarea name="before" rows="2" maxlength="1000"></textarea></label>
      <label class="field">拟议要素<textarea name="after" rows="2" maxlength="1000"></textarea></label>
      <label class="field">理由<textarea name="reason" rows="2" required maxlength="1000"></textarea></label>
      <label class="field">公开证据网址<input type="url" name="evidenceUrl" required maxlength="2048"></label>
      <label class="field">证据标题及定位<input name="evidenceLocator" required maxlength="300"></label>
      <button type="submit" class="btn">下载沿革提案 JSON</button>
      <p class="sub" role="status" data-lifecycle-status></p>
    </form></details>`;
}

export function lifecycleDraft(fields, anchor) {
  const get = (key) => fields.get(key).trim();
  const eventType = get('eventType');
  if (!Object.hasOwn(events, eventType)) throw new Error('请选择拟议操作。');
  const event = events[eventType];
  const lines = (field) => get(field).split(/\r?\n/).map(line => line.trim()).filter(Boolean);
  const before = lines('before');
  const after = lines('after');
  const within = (values, [min, max]) => values.length >= min && values.length <= max;
  if (!within(before, event.before) || !within(after, event.after)) throw new Error(event.guidance);
  if (new Set(before).size !== before.length || new Set(after).size !== after.length) {
    throw new Error('同一组要素中请勿重复列出同一记录。');
  }
  const reason = get('reason');
  const locator = get('evidenceLocator');
  if (!reason || !locator) throw new Error('请填写理由和证据定位。');
  const rawUrl = get('evidenceUrl');
  let url;
  try { url = new URL(rawUrl); } catch { throw new Error('请填写公开证据网址。'); }
  const host = url.hostname.replace(/\.$/, '');
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || !host.includes('.') ||
      /^[\d.]+$/.test(host) || /\.(localhost|local|internal|test|invalid|lan|home|onion)$/i.test(host) ||
      [url.searchParams, new URLSearchParams(url.hash.slice(1))].some(params =>
        [...params.keys()].some(key => /^(?:access[_-]?token|auth(?:orization)?|api[_-]?key|credential|jwt|key|password|pwd|sig(?:nature)?|token|x-amz-.+|x-goog-.+)$/i.test(key)))) {
    throw new Error('证据须为无凭证的公开 HTTP(S) 网址。');
  }
  const effectiveDate = get('effectiveDate') || null;
  return { schema_version: 1, kind: 'ctamap_lifecycle_review_draft', event_type: eventType,
    anchor, effective_date: effectiveDate, before, after, reason, evidence: [{ url: url.href, locator }] };
}
