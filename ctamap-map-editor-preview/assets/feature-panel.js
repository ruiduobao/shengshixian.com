import { lifecycleForm } from './feature-exchange.js';

const levels = { province: '省级', prefecture: '地级', county: '县级' };

export const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (ch) =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));

export function featureTarget(record, scope, online) {
  const props = record.feature.properties;
  return {
    featureId: String(record.stableFeatureId || props.featureId || record.id),
    year: Number(props.year ?? scope.year),
    level: props.level || scope.level || 'county',
    province: String(scope.province.code),
    dataset: online ? 'public-open' : scope.province.legacy ? 'local-legacy' : 'local-research',
  };
}

export function featureMetadata(record, scope, entry, catalog, online) {
  const target = featureTarget(record, scope, online);
  const props = record.feature.properties;
  const identity = props.identity || {};
  const sourceYear = Number(props.sourceYear ?? scope.sourceYear ?? entry?.sourceYear ?? target.year);
  const inherited = Boolean(props.inherited || scope.inherited || entry?.inherited || identity.status === 'proxy' || sourceYear !== target.year);
  const source = entry?.source || catalog?.source || catalog;
  return {
    target, props, identity, sourceYear, inherited,
    layer: levels[target.level] || '行政区划',
    sourceDate: identity.observedAt || entry?.date || (online ? null : `${sourceYear}-01-01`),
    sourceLabel: (online ? source?.attribution || source?.title : source?.label) || (online ? '公开边界样本' : 'CTAmap 研究快照'),
    sourceUrl: identity.sourceUrl || source?.attributionUrl || source?.metadataUrl,
    sourceFeatureId: props.sourceFeatureId,
    isPublic: online,
  };
}

function safeLink(label, href) {
  return typeof href === 'string' && href.startsWith('https://')
    ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>` : esc(label);
}

function fact(label, value) {
  if (value == null || value === '') return '';
  return `<div><dt>${label}</dt><dd>${value}</dd></div>`;
}

export function featureFacts(meta, { version, versionStatus, canShowId, shortId }) {
  const { target, props, identity, isPublic, inherited, sourceYear, sourceDate, sourceLabel, sourceUrl, sourceFeatureId, layer } = meta;
  const id = canShowId
    ? `<button class="link mono" data-action="show-id" title="查看完整年度要素 ID">${esc(shortId(target.featureId))}</button>`
    : `<span class="mono">T${esc(target.year)} / ${esc(props.code)}</span>`;
  const sourceIdLabel = inherited ? '来源年度要素 ID' : '样本原编号';
  const identityLabel = inherited ? '来源年托底' : identity.isCarrier ? '覆盖载体' : isPublic ? '独立公开样本' :
    identity.status === 'registered' ? '已登记' : '';
  const currentState = [version, versionStatus].filter(Boolean).join(' · ');
  return `<dl class="facts">${fact('年度要素 ID', id)}${fact('名称', esc(props.name))}${fact(isPublic ? '来源要素编号' : '行政区划代码', esc(props.code))}
    ${fact('层级', esc(layer))}${fact('区划类型', esc(props.kind || identity.kind))}${fact('上级代码', esc(identity.parentCode ?? props.parentCode))}
    ${fact('实体 ID', esc(props.entityId))}${fact('来源实体 ID', inherited ? esc(props.sourceEntityId) : '')}${fact('要素状态', esc(identityLabel))}
    ${fact(isPublic ? '来源标注年份' : '查看年份', esc(target.year))}${fact('来源年份', inherited ? esc(sourceYear) : '')}
    ${fact(isPublic ? '来源快照时间' : '来源观测日', sourceDate ? esc(sourceDate) : '来源仅标注年份')}
    ${fact('数据来源', safeLink(sourceLabel, sourceUrl))}${fact(sourceIdLabel, esc(sourceFeatureId))}${fact('来源原名', isPublic ? esc(identity.sourceName) : '')}
    ${fact('源图层 FID', isPublic ? '' : esc(identity.nativeFid))}
    ${fact('当前编辑版本', esc(currentState))}</dl>`;
}

export function sampleDetails(meta) {
  if (meta.inherited) {
    return `<p class="banner">T${esc(meta.target.year)} 使用 T${esc(meta.sourceYear)} 的来源观测托底。目标年份的实际边界和沿革仍待查证。</p>`;
  }
  if (meta.isPublic) {
    return '<p class="sub">公开样本的来源、时点和覆盖范围各异。缺少某年或某地的样本无法判断撤并，也无法据此建立跨年沿革。</p>';
  }
  return '';
}

export const publicReviewScope = '公开样本的邻区检查范围限于已载入要素。采纳只更新本要素。正式县界成对调整请使用离线众包几何审核流程。';

function crowdURL(home, meta) {
  const site = new URL(home);
  site.search = site.hash = '';
  if (!site.pathname.endsWith('/')) site.pathname += '/';
  const url = new URL('crowd/', site);
  if (!meta.isPublic && !meta.identity.isCarrier) {
    const id = meta.inherited ? meta.sourceFeatureId : meta.target.featureId;
    if (id && id !== meta.props.code) {
      url.hash = new URLSearchParams({ feature: id, year: String(meta.sourceYear) }).toString();
    }
  }
  return url.href;
}

export function contributionTools(meta, home) {
  const isOfficial = !meta.isPublic && !meta.identity.isCarrier;
  const intro = isOfficial ? (meta.inherited ? '请先从来源年份导出正式快照。' : '请先从正式库导出此要素快照。') :
    '如需勘误正式属性，请在工作台导入对应的正式库快照。';
  return `<section class="panel-section"><h3>属性勘误</h3><p class="sub">${intro}工作台从快照读取字段前值和几何摘要，生成提案供你提交。</p>
    <a class="btn" href="${esc(crowdURL(home, meta))}" target="_blank" rel="noopener noreferrer">打开众包工作台</a></section>${lifecycleForm()}`;
}

export function geoJSONImport() {
  return `<label class="field">导入边界 GeoJSON<input id="draft-geojson" type="file" accept=".geojson,.json,application/geo+json,application/json" aria-describedby="draft-geojson-help"></label>
    <p class="sub" id="draft-geojson-help">支持单要素 WGS84 面。导入将替换此工作稿的边界，可撤销。</p>
    <p class="sub">GeoPackage 通过 QGIS 等 GIS 软件交换。在 GIS 选中单个要素并另存为 EPSG:4326 GeoJSON，再在此导入。编辑器导出的 GeoJSON 也可在 GIS 中另存为 GeoPackage。转换时保留年度要素 ID（featureId）。</p>`;
}
