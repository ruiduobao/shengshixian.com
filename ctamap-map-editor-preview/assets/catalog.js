const catalogRoot = new URL('./assets/catalog/', document.baseURI);
export const levelLabels = { province: '省级', prefecture: '地级', county: '县级' };
const legacyProvince = { code: 'yibin', name: '四川省宜宾市', level: 'county', legacy: true };

export async function loadCatalog(online) {
  const url = new URL(`${online ? 'demo' : 'local'}/index.json`, catalogRoot);
  const response = await fetch(url);
  if (!response.ok && (online || response.status !== 404)) {
    throw new Error(`地图目录读取失败（HTTP ${response.status}）`);
  }
  const catalog = response.ok ? await response.json() : { schemaVersion: 1, years: [] };
  if (![1, 2].includes(catalog.schemaVersion) || (online && catalog.schemaVersion !== 1) || !Array.isArray(catalog.years)) {
    throw new Error('地图目录格式不受支持。');
  }
  const years = catalog.years.map(({ year, provinces, levels, ...metadata }) => {
    const entries = catalog.schemaVersion === 1 ? { county: provinces } : levels;
    const scopes = Object.fromEntries(Object.keys(levelLabels).filter((level) => entries?.[level]?.length).map((level) => [
      level, entries[level].map((province) => ({
        ...province, code: String(province.code), level, sourceYear: metadata.sourceYear, inherited: metadata.inherited,
      })),
    ]));
    return { ...metadata, year: Number(year), levels: scopes };
  });
  if (!online) {
    const snapshot = years.find((entry) => entry.year === 2026);
    if (snapshot) (snapshot.levels.county ??= []).push(legacyProvince);
    else years.push({ year: 2026, levels: { county: [legacyProvince] } });
  }
  return { ...catalog, url, years: years.filter((entry) => Object.keys(entry.levels).length).sort((a, b) => b.year - a.year) };
}

export async function loadSnapshot(catalog, year, province, { signal } = {}) {
  if (province.legacy) {
    const legacy = await import('./map-data.js');
    const baseline = {
      type: 'FeatureCollection',
      features: legacy.features.map((feature) => ({
        type: 'Feature', id: String(feature.id), geometry: feature.geometry,
        properties: { id: String(feature.id), name: feature.name, code: feature.code },
      })),
    };
    return { ...legacy, year, region: province.name, baseline };
  }

  const url = new URL(province.url, catalog.url);
  if (url.origin !== catalog.url.origin || !url.pathname.startsWith(new URL('.', catalog.url).pathname)) {
    throw new Error('地图数据路径超出当前目录范围。');
  }
  const response = await fetch(url, { signal });
  if (!response.ok) throw new Error(`区划地图读取失败（HTTP ${response.status}）`);
  let sourceSha256 = null;
  let baseline;
  if (catalog.mode === 'demo') {
    const bytes = await response.arrayBuffer();
    const digest = await crypto.subtle.digest('SHA-256', bytes);
    sourceSha256 = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
    baseline = JSON.parse(new TextDecoder().decode(bytes));
  } else {
    baseline = await response.json();
  }
  if (catalog.schemaVersion === 2 && (baseline?.year !== year || baseline.provinceCode !== province.code ||
      baseline.level !== province.level || baseline.sourceYear !== province.sourceYear || baseline.inherited !== province.inherited)) {
    throw new Error('区划地图与所选年份、层级或省份不一致。');
  }
  if (baseline.type !== 'FeatureCollection' || !Array.isArray(baseline.features) ||
      baseline.features.some((feature) => !feature.id || feature.id !== feature.properties?.featureId)) {
    throw new Error('区划地图缺少年度要素标识。');
  }
  const features = province.labelPoints ? {
    ...baseline,
    features: baseline.features.map(feature => ({
      ...feature, properties: { ...feature.properties, label: province.labelPoints[feature.id] },
    })),
  } : baseline;
  return { year, region: province.name, bounds: province.bbox, viewBounds: province.viewBbox, features, baseline, sourceSha256 };
}
