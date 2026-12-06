import './review.js';
import * as renderer from './map.js';
import { levelLabels, loadCatalog, loadSnapshot } from './catalog.js';
import { ApiError, createApi, requestVerification } from './remote-review.js';
import { icon, paintIcons } from './icons.js';
import { createWorkDraft, geometrySummary, sameGeometry } from './editor-draft.js';

import { contributionTools, esc, featureFacts, featureMetadata, featureTarget, geoJSONImport, publicReviewScope, sampleDetails } from './feature-panel.js';
import { downloadJSON, exchangeFeature, lifecycleDraft, readGeoJSON } from './feature-exchange.js';

const $ = (id) => document.getElementById(id);
const meta = (name) => document.querySelector(`meta[name="ctamap-${name}"]`)?.content;
const loopback = ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname);
const params = new URLSearchParams(location.search);
const online = meta('mode') === 'online' || (loopback && params.get('mode') === 'online');
const api = online ? createApi(meta('api') || '/api/') : null;
let reviewerToken = '';
let catalog, scope, mapData, store;
let features = [], names = {};
let connection = 'loading', connectionDetail = '';
let busy = false, operationDone;
let scopeLoading = null, scopeSync = null, scopeError = '';
let remoteConfig = {};
let proposals = [], pendingProposals = [], nextCursor = null, morePending = false, queueError = '';
let versionError = '';
let currentFeatures = new Map(), histories = new Map();
let activeProposal = null, work = null, proposalEvent = null, revisionConflict = null;
let relatedPending = null;
let changeRevision = null;
let queueLoaded = false;
let renderKey = '', renderedGeometry = null;
const inspectorShell = document.querySelector('.inspector');
const PAGE_SIZE = 30;
const labels = {
  draft: '草案',
  pending: '待审核',
  rejected: '已驳回',
  accepted: '已采纳',
  voided: '已作废',
  withdrawn: '已撤回',
};
const eventLabels = {
  create: '创建草案',
  created: '创建草案',
  draft_created: '创建草案',
  update: '修改提案',
  updated: '修改提案',
  modified: '修改提案',
  draft_updated: '修改草案',
  submit: '提交审核',
  submitted: '提交审核',
  reject: '驳回提案',
  rejected: '驳回提案',
  accept: '采纳提案',
  accepted: '采纳提案',
  revised: '修改提案',
  resubmitted: '重新提交',
  voided: '作者作废草案',
  withdrawn: '作者撤回待审提案',
};
const layers = { boundaries: true, water: true, labels: true };
let selected = null;
let basemap = null;
let mode = 'map',
  activeId = null,
  editing = false,
  tool = 'select',
  selectedVersion = null,
  comparing = true,
  map;
let filter = 'all',
  toastTimer;
const history = () => online ? histories.get(selected) || [] : store?.getFeatureHistory(selected) || [];
const current = () => online ? currentFeatures.get(selected)?.feature || names[selected]?.feature : store?.getFeature(selected);
const proposal = () => editing ? work.value : activeProposal;
const proposalList = () => online ? proposals : store?.listProposals() || [];
const privateStatus = (status) => status === 'draft' || status === 'voided';
const editableStatus = (status) => ['draft', 'pending', 'rejected'].includes(status);
const authorAction = (status) => status === 'draft' ? 'void' : status === 'pending' ? 'withdraw' : null;
const canWrite = () => Boolean(scope) && !scopeLoading && (!online || connection === 'online');
const persistenceTag = () => online ? '在线工作区' : '本地预览';
const yearLabel = (year) => online ? `${year} 年` : `T${year}`;
const versionLabel = (version) => version == null ? '待同步' : `v${esc(version)}`;
const currentVersion = () => online ? currentFeatures.get(selected)?.version ?? (changeRevision === null ? null : 1) : history().at(-1)?.version;
const canPost = () => !online || remoteConfig.postingMode === 'local' ||
  (remoteConfig.postingMode === 'turnstile' && Boolean(remoteConfig.turnstileSiteKey));
const badge = (s) =>
  `<span class="pill ${esc(s)}">${esc(labels[s] || s)}</span>`;
const writeActions = new Set(['new', 'save', 'submit', 'revise', 'edit-submit', 'reject', 'accept', 'rebase', 'restore-version', 'void', 'withdraw']);
function action(id, label, style = '', glyph = '') {
  const disabled = (writeActions.has(id) && !canWrite()) ||
    (['new', 'restore-version'].includes(id) && !canPost()) ||
    (id === 'undo' && !work?.canUndo) || (id === 'redo' && !work?.canRedo);
  return `<button class="btn ${style}" data-action="${id}"${disabled ? ' disabled' : ''}>${
    glyph ? icon(glyph) : ''
  }${label}</button>`;
}
function note(message) {
  $('notice').textContent = message;
  $('notice').hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    $('notice').hidden = true;
  }, 2900);
}
function panel(title, glyph, tag, body) {
  $('inspector').innerHTML = `<div class="panel-head"><span>${icon(
    glyph
  )}${title}</span><span class="small-tag">${tag}</span></div><div class="panel-body">${body}</div>`;
}
function selectedMetadata() {
  const entry = catalog.years.find(({ year }) => year === scope.year);
  return featureMetadata(names[selected], scope, entry, catalog, online);
}
function featureHead(meta = selectedMetadata()) {
  const f = names[selected];
  const type = meta.identity.isCarrier ? `${meta.layer}覆盖载体` : `${meta.layer}行政面`;
  return `<div class="feature-top"><span class="feature-icon">${icon('polygon')}</span><div><h2>${esc(f.name)}</h2>
    <div class="sub">${esc(f.code)} · ${esc(type)}</div></div></div>`;
}
function instant(value) {
  if (!value) return '';
  const d = new Date(value);
  return Number.isNaN(d.getTime())
    ? ''
    : d.toLocaleString('zh-CN', {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      });
}
function shortId(id) {
  return String(id).length > 22
    ? String(id).slice(0, 10) + '…' + String(id).slice(-5)
    : String(id);
}
function scopeURL({ proposalId, featureId, version } = {}) {
  const url = new URL(location.href);
  url.searchParams.set('year', scope.year);
  url.searchParams.set('province', scope.province.code);
  if (!online && !scope.province.legacy && catalog.schemaVersion === 2) url.searchParams.set('level', scope.level);
  for (const [name, value] of Object.entries({ proposal: proposalId, feature: featureId, version })) {
    if (value == null) url.searchParams.delete(name);
    else url.searchParams.set(name, value);
  }
  return url.href;
}
function proposalURL(id) {
  return scopeURL({ proposalId: id });
}
function writeScopeURL(proposalId = null, version = null) {
  const url = scopeURL({ proposalId, featureId: version === null ? null : selected, version });
  if (url !== location.href) window.history.replaceState(null, '', url);
}
const number = new Intl.NumberFormat('zh-CN');
const areaNumber = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 });
function geometryDifference(before, after, from, to) {
  if (!before || !after) return '';
  const a = geometrySummary(before);
  const b = geometrySummary(after);
  const changed = !sameGeometry(before, after);
  const area = (value) => `${areaNumber.format(value)} km²`;
  const delta = b && a ? b.area - a.area : 0;
  const deltaText = Math.abs(delta) < 0.005 ? '约 0 km²' : `${delta > 0 ? '+' : '−'}${area(Math.abs(delta))}`;
  const row = (label, oldValue, newValue) => `<tr><th scope="row">${label}</th><td>${oldValue}</td><td>${newValue}</td></tr>`;
  return `<div class="geometry-diff"><p class="diff-status">${changed ? '边界坐标有变化' : '边界坐标一致'}</p>${a && b ? `<table aria-label="边界几何差异"><thead><tr><th scope="col">指标</th><th scope="col">${esc(from)}</th><th scope="col">${esc(to)}</th></tr></thead><tbody>${row('地块', number.format(a.parts), number.format(b.parts))}${row('内环', number.format(a.holes), number.format(b.holes))}${row('顶点', number.format(a.vertices), number.format(b.vertices))}${row('近似面积', area(a.area), area(b.area))}</tbody></table><p class="sub">面积变化 ${deltaText}</p>` : ''}</div>`;
}
function sourceDetails(baseline) {
  if (!baseline) return '';
  const source = baseline.source;
  const label = source?.attribution || source?.name || baseline.dataset;
  const url = source?.attributionUrl || source?.metadataUrl;
  if (!label) return '';
  return `<p class="sub">基线来源 ${typeof url === 'string' && url.startsWith('https://') ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>` : esc(label)}</p>`;
}
function queueCard(p) {
  return `<button class="queue-item" data-proposal="${esc(
    p.id
  )}"><span class="row-between">${badge(
    p.status
  )}<span class="mono" style="font-size:10px;color:var(--muted)">${esc(
    shortId(p.id)
  )}</span></span><strong>${esc(p.title)}</strong><small>${esc(
    names[p.featureId]?.name || p.featureId
  )}${online && privateStatus(p.status) ? ' · 仅本人可见' : ''}</small></button>`;
}
function actorLabel(actor) {
  if (actor === 'author') return '提案作者（未绑定账号）';
  if (actor === 'maintainer:local') return '本机审核员';
  if (typeof actor === 'string' && /^maintainer:[a-f0-9]{64}$/.test(actor)) return `审核员 ${actor.slice(11, 19)}`;
  return typeof actor === 'string' ? actor : actor?.name || '';
}
function versionRow(v, active = false) {
  const title = v.proposalId ? '已采纳边界修订' : v.origin === 'demo-history' ? '演示前版边界' : `${yearLabel(scope.year)}基准几何`;
  const meta = [instant(v.createdAt), actorLabel(v.actor), v.isDemo ? '演示' : ''].filter(Boolean).join(' · ');
  return `<button class="history-item" data-version="${esc(v.version)}"${active ? ' aria-current="true"' : ''}>
    <i class="history-dot" aria-hidden="true"></i><span><b>${versionLabel(v.version)} · ${esc(title)}${v.version === currentVersion() ? ' · 当前' : ''}</b>${meta ? `<small>${esc(meta)}</small>` : ''}</span></button>`;
}
function renderFeature() {
  const metadata = selectedMetadata(), versions = history();
  const version = currentVersion();
  const currentState = version == null ? '' : online
    ? (connection !== 'online' ? '上次同步' : version === 1 ? '公开样本基线' : '已采纳')
    : version === 1 ? '本机基线' : '浏览器版本';
  const facts = featureFacts(metadata, { version: versionLabel(version), versionStatus: currentState,
    canShowId: Boolean(names[selected].stableFeatureId), shortId });
  panel('要素详情', 'info', persistenceTag(), featureHead(metadata) +
    `<div class="tabbar"><button class="active" data-mode="map">要素属性</button><button data-mode="history">版本记录${versions.length ? ` ${versions.length}` : ''}</button></div>
    <div class="actions">${action('new', '编辑此边界', 'primary', 'nodes')}${version == null ? '' : action('export-current', '导出当前 GeoJSON')}</div>
    ${facts}${sampleDetails(metadata)}${online && connection !== 'online' && connectionDetail ? `<p class="banner">${esc(connectionDetail)}</p>` : ''}
    ${versions.length ? `<div class="panel-section"><h3>最近版本</h3>${versions.slice(-2).reverse().map((v) => versionRow(v)).join('')}</div>` : ''}
    ${contributionTools(metadata, $('site-home').href)}`);
}
function renderForm() {
  const p = proposal();
  const stale = currentVersion() != null && p.baseVersion !== currentVersion();
  panel('修改边界提案', 'edit', labels[p.status], featureHead() +
    `<p class="banner editor-guide">${icon('nodes')} <span>选择节点工具，拖动节点并松手确认。也可用 Tab 聚焦节点，再用方向键微调。</span></p>
    <div class="draft-tools" role="group" aria-label="工作稿撤销与重做">
      ${action('undo', '撤销', '', 'back')}${action('redo', '重做', '', 'arrow-right')}${action('restore-base', '恢复基准几何')}
      <span id="draft-state" class="sub" role="status"></span>
    </div>
    <section class="panel-section" aria-labelledby="related-pending-title">
      <h3 id="related-pending-title">同一要素的待审提案</h3>
      <div id="related-pending" aria-live="polite"></div>
    </section>
    <label class="field">提案名称<input id="draft-title" maxlength="100" value="${esc(p.title)}"></label>
    <label class="field">修改依据<textarea id="draft-note" rows="3" maxlength="500" placeholder="说明改动位置和依据">${esc(p.note)}</textarea></label>
    ${geoJSONImport()}
    ${renderProposalConflict()}
    ${stale ? `<p class="banner" role="status">当前边界已更新至 ${versionLabel(currentVersion())}。保存前请核对新基准。</p>${action('rebase', `核对并以 ${versionLabel(currentVersion())} 为基准`)}` : ''}
    ${action('check-editing', '检查最新修订与基准')}
    <dl class="facts draft-facts"><div><dt>基于版本</dt><dd>${versionLabel(p.baseVersion)}</dd></div><div><dt>边界</dt><dd id="draft-geometry-state"></dd></div></dl>
    ${online && !canWrite() ? '<p class="banner">工作稿仍可编辑。恢复连接后即可保存。</p>' : ''}
    <p id="pending-geometry-warning" class="sub" hidden>边界与基准一致。可撤销恢复，或返回提案撤回待审记录。</p>
    <div class="actions draft-actions">${action('save', p.status === 'pending' ? '保存待审修改' : p.status === 'rejected' ? '保存返工修改' : '保存草案')}${p.status !== 'pending' ? action('submit', '提交审核', 'primary') : ''}
    ${action('export-proposal', '导出工作稿 GeoJSON')}
    <button class="btn" data-action="leave-edit">${p.id ? '返回提案' : '退出编辑'}</button></div>`);
  renderDraftStatus();
  renderRelatedPending();
}
function renderRelatedPending() {
  const panel = $('related-pending');
  if (!panel) return;
  if (relatedPending?.failed) {
    panel.innerHTML = '<p class="sub">暂时无法读取同要素待审提案。</p>';
    return;
  }
  if (!relatedPending?.rows) {
    panel.innerHTML = '<p class="sub">正在读取待审提案…</p>';
    return;
  }
  const others = relatedPending.rows.filter((p) => p.id !== work.value.id);
  panel.innerHTML = others.length ?
    `<div class="version-list">${others.map((p) => `<button class="link" data-proposal="${esc(p.id)}" data-public-proposal>查看 ${esc(p.title)}</button>`).join('')}</div>` :
    '<p class="sub">暂无其他待审提案。</p>';
}
function renderProposalConflict() {
  if (!revisionConflict) return '';
  const p = revisionConflict.latest;
  if (!p) return `<div class="banner">提案已有更新。工作稿已保留。<div class="actions">${action('read-proposal-conflict', '读取最新提案')}</div></div>`;
  const editable = editableStatus(p.status);
  return `<section class="banner" role="status"><h3>最新提案 · 修订 ${esc(p.revision)} · ${esc(labels[p.status])}</h3>
    <p class="version-note">${esc(p.title)}</p><p class="version-note">${esc(p.note || '尚未填写依据')}</p>
    ${geometryDifference(p.proposedFeature.geometry, work.value.proposedFeature.geometry, '最新提案', '本次编辑')}
    <p>${editable ? '保留本次编辑会把你改过的字段放到最新版工作稿。核对边界和依据后可再次保存。' : '此提案已结束。打开最新版会放弃当前工作稿。'}</p>
    <div class="actions">${editable ? action('keep-proposal-work', '保留本次编辑') : ''}${action('use-latest-proposal', '放弃更改并打开最新版')}</div></section>`;
}
function renderDraftStatus() {
  if (!work || !$('draft-state')) return;
  const p = work.value;
  $('draft-state').textContent = work.dirty ? '有未保存的更改' : p.id ? '已保存' : '新工作稿';
  $('draft-state').dataset.dirty = String(work.dirty);
  const unchangedGeometry = sameGeometry(p.baseFeature.geometry, p.proposedFeature.geometry);
  $('draft-geometry-state').textContent = unchangedGeometry ? '与基准一致' : '已调整';
  $('inspector').querySelector('[data-action="restore-base"]').disabled = unchangedGeometry;
  $('pending-geometry-warning').hidden = p.status !== 'pending' || !unchangedGeometry;
  for (const [id, enabled] of [['undo', work.canUndo], ['redo', work.canRedo]]) {
    const button = $('inspector').querySelector(`[data-action="${id}"]`);
    button.disabled = !enabled;
    button.title = id === 'undo' ? 'Ctrl/⌘+Z' : 'Ctrl/⌘+Shift+Z 或 Ctrl+Y';
  }
  const outdated = currentVersion() != null && p.baseVersion !== currentVersion();
  const save = $('inspector').querySelector('[data-action="save"]');
  const submit = $('inspector').querySelector('[data-action="submit"]');
  save.disabled = !canWrite() || Boolean(revisionConflict) || outdated || Boolean(p.id && !work.dirty) ||
    (p.status === 'pending' && unchangedGeometry);
  if (submit) submit.disabled = !canWrite() || Boolean(revisionConflict) || outdated || unchangedGeometry;
}
function stepDraft(direction) {
  if (!work) return;
  const old = work.value;
  if (!work.step(direction)) return;
  const p = work.value;
  updateUnloadGuard();
  if (old.baseVersion !== p.baseVersion) { render(); return; }
  if ($('draft-title').value !== p.title) $('draft-title').value = p.title;
  if ($('draft-note').value !== p.note) $('draft-note').value = p.note;
  renderDraftStatus();
  if (!sameGeometry(old.proposedFeature.geometry, p.proposedFeature.geometry)) syncMap();
}
function renderQueue() {
  const all = proposalList();
  panel(
    '提案审核',
    'queue',
    persistenceTag(),
    `<h2>提案列表</h2><p class="sub">选择提案，对照基准边界并审核。</p><label class="field">提案状态<select id="filter">${[
      ['all', '全部状态'],
      ...Object.entries({ ...labels, ...(online ? { draft: '我的草案', voided: '我已作废的草案' } : {}) }),
    ]
      .map(
        ([key, label]) =>
          `<option value="${key}" ${
            filter === key ? 'selected' : ''
          }>${label}</option>`
      )
      .join('')}</select></label><div style="margin-top:12px">${
      all
        .filter((p) => filter === 'all' || p.status === filter)
        .map(queueCard)
        .join('') || '<p class="empty">此状态下暂无提案。</p>'
    }</div>${queueError ? `<p class="banner">${esc(queueError)}</p>` : ''}${nextCursor ? action('more-proposals', '加载更多') : ''}`
  );
}
const canReview = () => !online || (loopback && remoteConfig.reviewMode === 'local-bearer' && Boolean(reviewerToken));
function renderReview() {
  const p = proposal();
  if (!p) return renderQueue();
  const ev = proposalEvent?.event;
  const base = proposalEvent?.base || p.baseFeature;
  const proposed = ev?.feature || p.proposedFeature;
  const baseLabel = versionLabel(ev?.baseVersion ?? p.baseVersion);
  const proposedLabel = ev ? '此次提案' : '当前提案';
  const editAllowed = !online || p.authorOwned;
  const closeAction = editAllowed && !ev ? authorAction(p.status) : null;
  const stale = currentVersion() != null && p.baseVersion !== currentVersion();
  const available = p.status === 'pending' && !ev && canReview();
  panel('提案审核', 'queue', labels[p.status],
    `<div class="detail-head"><button class="link" data-action="queue">${icon('back')} 全部提案</button>${online && !privateStatus(p.status) ? `<a class="link" href="${esc(proposalURL(p.id))}">提案分享链接</a>` : ''}</div>
    <h2 class="proposal-heading">${esc(p.title)}</h2><p class="sub">${esc(names[selected]?.name)} · 基于 ${versionLabel(p.baseVersion)}${online ? ` · 修订 ${esc(p.revision)}` : ''}</p>
    ${ev ? `<div class="banner detail-head"><span>正在查看修订 ${esc(ev.revision)}</span><button class="link" data-action="latest-proposal">回到当前提案</button></div>` : ''}
    <div class="version-legend"><span><b></b>基准 ${baseLabel}</span><span><b class="new"></b>${proposedLabel}</span></div>
    ${action('compare', comparing ? '隐藏基准边界' : '显示基准边界', '', 'compare')}${geometryDifference(base.geometry, proposed.geometry, baseLabel, proposedLabel)}
    <section class="panel-section"><h3>修改依据</h3><p class="version-note">${esc((ev ? ev.note : p.note) || '尚未填写')}</p>${sourceDetails(p.baseline)}</section>
    ${p.rejectionReason ? `<p class="banner">驳回理由　${esc(p.rejectionReason)}</p>` : ''}
    ${stale && editableStatus(p.status) ? `<p class="banner" role="status">当前边界已更新至 ${versionLabel(currentVersion())}。提交或采纳前需更新提案基准。</p>` : ''}
    <div class="actions">${action('proposal-base-version', `查看基准 ${baseLabel}`)}${action('current-boundary-history', '查看边界版本记录')}</div>
    ${online ? `<p class="sub review-scope">${publicReviewScope}</p>` : ''}
    <div class="actions">${action('export-proposal', ev ? '导出此次修订 GeoJSON' : '导出提案 GeoJSON')}${p.status === 'pending' && editAllowed ? action('revise', '修改提案', '', 'edit') : ''}
    ${available ? action('reject', '驳回', 'danger') + (stale ? '' : action('accept', '采纳', 'primary', 'check')) : ''}
    ${editAllowed && ['draft', 'rejected'].includes(p.status) ? action('edit-submit', p.status === 'rejected' ? '返工并重新提交' : '继续编辑草案', 'primary') : ''}
    ${closeAction ? action(closeAction, closeAction === 'void' ? '作废草案' : '撤回待审提案', 'danger') : ''}
    ${p.acceptedVersion ? action('accepted-version', `查看采纳版本 ${versionLabel(p.acceptedVersion)}`) : ''}</div>
    <section class="panel-section"><h3>提案记录</h3>${p.eventsError ? `<p class="banner">${esc(p.eventsError)}</p>` : ''}${[...(p.events || [])].reverse().map((e, index) =>
      `<div class="history-item"><i class="history-dot" aria-hidden="true"></i><span><b>${esc(eventLabels[e.type] || e.type)}</b><small>${[instant(e.at), actorLabel(e.actor)].filter(Boolean).map(esc).join(' · ')}</small>
      ${(e.feature || e.geometrySha256) ? `<button class="link" data-event-revision="${esc(e.revision)}" data-event-index="${p.events.length - index - 1}"${p.events.length - index - 1 === proposalEvent?.index ? ' aria-current="true"' : ''}>查看此次几何 ${icon('arrow-right')}</button>` : ''}${e.reason ? `<small>${esc(e.reason)}</small>` : ''}</span></div>`).join('')}</section>`);
}
function viewedVersion() {
  const records = history();
  return records.find((entry) => entry.version === selectedVersion) || records.at(-1);
}
function versionComparison(versions, v) {
  if (!v) return null;
  const latest = versions.at(-1);
  if (v.version < latest.version) return { version: latest, label: '当前版' };
  if (versions.length > 1) return { version: versions.at(-2), label: '上一版' };
  return null;
}
function renderHistory() {
  const versions = history();
  const v = viewedVersion();
  const comparison = versionComparison(versions, v);
  const baseName = comparison ? versionLabel(comparison.version.version) : '';
  const targetName = v ? versionLabel(v.version) : '';
  const issue = versionError ? `<p class="banner">${esc(versionError)}</p>` : '';
  const details = v ? `<section class="version-detail"><div class="detail-head"><h3>${targetName}${v.version === currentVersion() ? ' · 当前版本' : ''}</h3>${v.proposalId ? `<button class="link" data-proposal="${esc(v.proposalId)}">来源提案 ${icon('arrow-right')}</button>` : ''}</div>
    <p class="version-note">${esc(v.note || '基准观测几何')}</p>${sourceDetails(v.baseline)}
    ${online ? `<a class="link version-share" href="${esc(scopeURL({ featureId: selected, version: v.version }))}">版本链接 ${icon('arrow-right')}</a>` : ''}
    ${comparison ? `<div class="version-legend"><span><b></b>${comparison.label} ${baseName}</span><span><b class="new"></b>选中 ${targetName}</span></div>${action('compare', `${comparing ? '隐藏' : '显示'}${comparison.label}`, '', 'compare')}${geometryDifference(comparison.version.feature?.geometry, v.feature?.geometry, baseName, targetName)}` : ''}
    ${v.version < currentVersion() && v.feature && !sameGeometry(v.feature.geometry, current()?.geometry) ? `<div class="actions">${action('restore-version', '恢复此版为新提案', '', 'history')}</div><p class="sub">以当前版本为基准，将此版边界放入新工作稿，保存后可提交审核。</p>` : ''}</section>` : '<p class="empty">暂无版本记录可供查看。</p>';
  panel('版本追溯', 'history', persistenceTag(), featureHead() +
    `<div class="tabbar"><button data-mode="map">要素属性</button><button class="active" data-mode="history" aria-current="page">版本记录</button></div>` + issue + details +
    (versions.length ? `<section class="panel-section"><h3>版本记录</h3><div class="version-list">${versions.slice().reverse().map((entry) => versionRow(entry, entry.version === v?.version)).join('')}</div></section>` : ''));
}
function render() {
  const key = `${scope?.year}/${scope?.province.code}/${selected}/${mode}/${editing}/${activeId}`;
  const oldScroll = renderKey === key ? inspectorShell.scrollTop : 0;
  renderKey = key;
  const pending = online ? pendingProposals : proposalList().filter((p) => p.status === 'pending');
  $('nav-count').textContent = `${pending.length}${online && morePending ? '+' : ''}`;
  $('mini-queue').innerHTML =
    pending.slice(0, 2).map(queueCard).join('') ||
    '<p class="empty">暂无待审核提案</p>';
  document
    .querySelectorAll('#main-nav [data-mode]')
    .forEach((n) => {
      n.classList.toggle('active', n.dataset.mode === mode);
      if (n.dataset.mode === mode) n.setAttribute('aria-current', 'page');
      else n.removeAttribute('aria-current');
    });
  if (editing) renderForm();
  else if (mode === 'review' && scope) renderReview();
  else if (!selected) panel('要素详情', 'info', persistenceTag(), '<p class="empty">请选择可用的年份和省份。</p>');
  else if (mode === 'history') renderHistory();
  else renderFeature();
  if ((mode === 'history' || (mode === 'map' && !editing)) && mapData?.historicalGeometries?.[selected]) {
    const box = document.createElement('section');
    box.className = 'panel-section';
    box.innerHTML = `<h3>历史观测对照</h3><p class="sub">叠看 T2019 和 T2026 两个元旦的原始观测。</p>${action(
      'historic',
      '对照 T2019 与 T2026',
      '',
      'compare'
    )}${geometryDifference(mapData.historicalGeometries[selected], names[selected].geometry, 'T2019', 'T2026')}`;
    const body = $('inspector').querySelector('.panel-body');
    body.insertBefore(box, body.querySelector('#lifecycle-draft')?.closest('details') || null);
  }
  inspectorShell.scrollTop = oldScroll;
  syncMap();
  renderControls();
}
function syncMap() {
  if (!map || !current()) return;
  let geom = current().geometry,
    before = null,
    hint = '';
  const p = proposal();
  if (p && (mode === 'review' || editing)) {
    const ev = proposalEvent?.event;
    geom = ev?.feature.geometry || p.proposedFeature.geometry;
    before = comparing ? (proposalEvent?.base || p.baseFeature).geometry : null;
    hint = editing ? (tool === 'vertex' ? '拖动节点调整边界' : '切换节点工具继续编辑')
      : ev ? `提案修订 ${ev.revision}` : '正在预览提案边界';
  } else if (mode === 'history' && history().length) {
    const versions = history();
    const v = viewedVersion();
    geom = v.feature?.geometry || geom;
    before = comparing ? versionComparison(versions, v)?.version.feature?.geometry || null : null;
    hint = `${names[selected].name} · 编辑版本 v${v.version}`;
  }
  map.select(selected);
  if (renderedGeometry !== geom) {
    map.setGeometry(selected, geom);
    renderedGeometry = geom;
  }
  map.showCompare(selected, before);
  map.setTool(tool);
  document
    .querySelectorAll('[data-tool]')
    .forEach((b) =>
      b.setAttribute('aria-pressed', String(tool === b.dataset.tool))
    );
  $('map-context').textContent = hint;
  $('map-context').hidden = !hint;
}
function restore() {
  if (!map || !current()) return;
  map.showCompare(selected, null);
  map.setGeometry(selected, current().geometry);
  renderedGeometry = null;
}
const defaultTitle = () => `${names[selected].name}边界校订`;
const guardUnload = (event) => {
  if (!work?.dirty) return;
  event.preventDefault();
  event.returnValue = '';
};
function updateUnloadGuard() {
  if (work?.dirty) window.addEventListener('beforeunload', guardUnload);
  else window.removeEventListener('beforeunload', guardUnload);
}
async function allowLeave() {
  if (!work?.dirty) return true;
  const dialog = $('leave-dialog');
  const p = work.value;
  $('leave-save').disabled = !canWrite() || Boolean(revisionConflict) || (currentVersion() != null && p.baseVersion !== currentVersion()) ||
    (p.status === 'pending' && sameGeometry(p.baseFeature.geometry, p.proposedFeature.geometry));
  dialog.returnValue = '';
  const result = await new Promise((resolve) => {
    dialog.addEventListener('close', () => resolve(dialog.returnValue), { once: true });
    dialog.showModal();
  });
  if (result === 'save') {
    await saveDraft();
    return true;
  }
  return result === 'discard';
}
function finishEditing() {
  restore();
  editing = false;
  work = null;
  relatedPending?.controller.abort();
  relatedPending = null;
  revisionConflict = null;
  updateUnloadGuard();
  tool = 'select';
}
function resetSelection(nextMode) {
  activeId = null;
  activeProposal = null;
  proposalEvent = null;
  selectedVersion = null;
  versionError = '';
  comparing = true;
  mode = nextMode;
}
async function setMode(next, version = null) {
  if (!await allowLeave()) return;
  finishEditing();
  closeCatalog();
  resetSelection(next);
  if (scope) writeScopeURL();
  if (online && scope && next === 'review' && !queueLoaded) await refreshQueue();
  if (selected && next === 'history') {
    if (online) await loadVersionHistory(version);
    else if (version !== null) await viewVersion(version);
  }
  render();
}
async function selectFeature(id) {
  id = String(id);
  if (!Object.hasOwn(names, id) || selected === id) return true;
  if (!await allowLeave()) { syncMap(); return false; }
  finishEditing();
  selected = id;
  resetSelection(mode === 'history' ? 'history' : 'map');
  writeScopeURL();
  if (online && mode === 'history') await loadVersionHistory();
  render();
  return true;
}
async function loadProposalEvents(p, { shared = false } = {}) {
  delete p.eventsError;
  p.publicOnly = shared;
  try { p.events = await allPages((cursor) => api.events(p.id, cursor, { publicOnly: shared, summary: Boolean(api.event) }), 'events'); }
  catch (error) { p.eventsError = `提案记录读取失败。${error.message}`; }
}
async function openProposal(id, { shared = false, leaveApproved = false } = {}) {
  if (!leaveApproved && !await allowLeave()) return;
  let p = online ? (await api.proposal(id, { publicOnly: shared })).proposal : store.getProposal(id);
  if (!p || !Object.hasOwn(names, p.featureId) || (online && p.year !== scope.year)) {
    throw new Error('所选年份和省份下找不到这条提案。');
  }
  if (online) {
    if (shared && api.canEdit(id)) p = (await api.proposal(id)).proposal;
    if (p.currentVersion > (currentFeatures.get(p.featureId)?.version ?? 1)) await readCurrentFeature(p.featureId);
    await loadProposalEvents(p, { shared: shared && !p.authorOwned });
  }
  finishEditing();
  closeCatalog();
  resetSelection('review');
  selected = String(p.featureId);
  activeId = id;
  activeProposal = p;
  if (online) writeScopeURL(privateStatus(p.status) ? null : id);
  render();
}
async function startEditing({ reuse = false, restoreVersion = null } = {}) {
  if (editing || !selected || !canWrite()) return;
  let p = reuse ? proposal() : null;
  if (p && (!editableStatus(p.status) || (online && !p.authorOwned))) return;
  if (online && !p && !canPost()) throw new Error('当前在线工作区未开放新建提案。');
  const latest = online ? await readCurrentFeature(selected) : history().at(-1);
  if (restoreVersion && (restoreVersion.version >= latest.version || sameGeometry(restoreVersion.feature.geometry, latest.feature.geometry))) {
    throw new Error('所选几何已是当前边界。');
  }
  if (!online && !restoreVersion) p ||= proposalList().find((item) => String(item.featureId) === selected && item.status === 'draft');
  restore();
  const initial = p || {
    featureId: selected, status: 'draft', title: defaultTitle(), note: '',
    baseVersion: latest.version, baseFeature: latest.feature, proposedFeature: latest.feature,
  };
  activeId = p?.id ?? null;
  activeProposal = p;
  proposalEvent = null;
  work = createWorkDraft(initial);
  if (restoreVersion) {
    const from = `v${restoreVersion.version}`;
    work.change({
      title: `${names[selected].name}恢复 ${from} 边界`.slice(0, 100),
      note: `恢复历史版本 ${from} 的边界。${restoreVersion.proposalId ? `来源提案 ${restoreVersion.proposalId}。` : ''}`,
      proposedFeature: { ...latest.feature, geometry: restoreVersion.feature.geometry },
    });
  }
  updateUnloadGuard();
  mode = 'map';
  editing = true;
  comparing = true;
  tool = 'vertex';
  render();
  void loadRelatedPending();
}
async function loadRelatedPending() {
  const editor = work, editingScope = scope, featureId = selected;
  const pending = { controller: new AbortController(), rows: null, failed: false };
  relatedPending = pending;
  const { signal } = pending.controller;
  try {
    const query = { year: editingScope.year, featureId, status: 'pending', limit: PAGE_SIZE };
    const rows = online ? await allPages((cursor) => api.list({ ...query, cursor }, { signal }), 'proposals') : store.listProposals();
    pending.rows = rows.filter((p) => p.status === 'pending' && String(p.featureId) === featureId &&
      (!online || p.year === query.year)).map(({ id, title }) => ({ id, title }));
  } catch {
    pending.failed = true;
  }
  if (!signal.aborted && relatedPending === pending && work === editor && scope === editingScope && selected === featureId) {
    renderRelatedPending();
  }
}
async function allPages(getPage, field) {
  const rows = [];
  let cursor;
  do {
    const page = await getPage(cursor);
    rows.push(...page[field]);
    if (page.nextCursor && page.nextCursor === cursor) throw new Error('服务返回了重复的分页标识。');
    cursor = page.nextCursor;
  } while (cursor);
  return rows;
}

function setConnection(state, detail = '') {
  connection = state;
  connectionDetail = detail;
  renderControls();
}
function handleError(error) {
  const message = error.message || '操作失败，请重试。';
  if (online && error instanceof ApiError && (!error.status || error.status >= 500)) setConnection('offline', message);
  note(message);
  render();
}
async function run(task) {
  if (busy) return;
  busy = true;
  let operationFinished;
  operationDone = new Promise((resolve) => { operationFinished = resolve; });
  const lastFocus = document.activeElement;
  $('inspector').inert = true;
  $('map').inert = true;
  renderControls();
  try {
    await task();
  } catch (error) {
    handleError(error);
  } finally {
    busy = false;
    operationFinished();
    $('inspector').inert = false;
    $('map').inert = false;
    renderControls();
    if (document.activeElement === document.body && lastFocus?.isConnected) lastFocus.focus({ preventScroll: true });
  }
}
function renderControls() {
  const storage = store?.getStorageStatus();
  const states = { loading: '正在加载', local: '本地预览', online: '在线', offline: '连接中断', error: '加载失败' };
  const label = connection === 'local' && storage?.mode === 'memory' ? '本机临时' : states[connection];
  $('workspace-state').dataset.state = connection;
  if ($('state-label').textContent !== label) $('state-label').textContent = label;
  $('persistence-label').textContent = online ? '在线提案服务' : '本地浏览器提案';
  $('persistence-detail').textContent = connectionDetail || (online
    ? (canPost() ? '提案与采纳版本保存在服务端。' : '可查看在线记录，新建提案暂未开放。')
    : storage?.message || '编辑记录保存在当前浏览器。');
  $('refresh-workspace').hidden = !online && Boolean(scope);
  $('refresh-workspace').textContent = connection === 'online' ? '刷新在线数据' : '重新加载';
  $('reviewer-settings').hidden = !online || !loopback || remoteConfig.reviewMode !== 'local-bearer';
  $('reviewer-settings').textContent = reviewerToken ? '已设置审核凭证' : '审核凭证';
  $('refresh-workspace').disabled = busy || Boolean(scopeLoading || scopeSync) || connection === 'loading';
  $('reviewer-settings').disabled = busy;
  $('snapshot-year').disabled = busy || !catalog?.years.length;
  $('snapshot-province').disabled = busy || !(scopeLoading || scope);
  $('snapshot-level').disabled = busy || !(scopeLoading || scope);
  renderScopeFeedback();
  const active = mode === 'review' ? proposal() : null;
  const reusable = editableStatus(active?.status);
  const canStart = canWrite() && (reusable ? !online || active.authorOwned : canPost());
  document.querySelector('[data-tool="vertex"]').disabled = !selected || busy || (!editing && !canStart);
  for (const button of document.querySelectorAll('#main-nav [data-mode], [data-layer], [data-tool="select"], [data-tool="pan"], #all-proposals')) button.disabled = busy;
  renderDraftStatus();
}
function attributionLink(text, url) {
  if (!url?.startsWith('https://')) return document.createTextNode(text || '');
  const link = document.createElement('a');
  link.href = url;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  link.textContent = text;
  return link;
}
function renderScopeFeedback() {
  const target = scopeLoading || (scopeSync ? scope : null);
  const message = scopeLoading || !scopeError
    ? (target ? `正在加载 ${yearLabel(target.year)} · ${target.province.name} · ${levelLabels[target.level]}…` : '')
    : scopeError;
  const error = Boolean(!scopeLoading && scopeError);
  for (const id of ['scope-feedback', 'map-scope-feedback']) {
    const feedback = $(id);
    if (feedback.textContent !== message) feedback.textContent = message;
    feedback.dataset.error = String(error);
    feedback.hidden = !message;
  }
}
function renderScopeSelection({ year, province, level }) {
  $('snapshot-year').replaceChildren(...catalog.years.map((entry) => new Option(
    entry.inherited ? `${yearLabel(entry.year)}（沿用${entry.sourceYear}）` : yearLabel(entry.year), entry.year,
  )));
  const entry = catalog.years.find((item) => item.year === year);
  $('snapshot-year').value = year;
  const available = Object.keys(entry.levels);
  $('snapshot-level-field').hidden = available.length < 2;
  $('snapshot-level').replaceChildren(...available.map((key) => new Option(levelLabels[key], key)));
  $('snapshot-level').value = level;
  $('snapshot-province').replaceChildren(...entry.levels[level].map(({ code, name }) => new Option(name, code)));
  $('snapshot-province').value = province.code;
}
function renderScope() {
  renderScopeSelection(scopeLoading || scope);
  const entry = catalog.years.find(({ year }) => year === scope.year);
  const level = levelLabels[scope.level];
  const inherited = entry.inherited ? `沿用 ${entry.sourceYear} 年边界（该年无实测）` : '';
  $('dataset-title').textContent = scope.province.name;
  $('dataset-detail').textContent = `${features.length} 个${level}要素 · ${inherited || catalog.label || '本地研究快照'}`;
  $('map-location').textContent = `${yearLabel(scope.year)} · ${scope.province.name}${scope.level === 'county' ? '' : ` · ${level}`}`;
  $('map-source').textContent = online
    ? (entry.label || entry.date || `${yearLabel(scope.year)} · 公开示例`)
    : `CTAmap · ${yearLabel(scope.year)} ${inherited || '研究快照'}`;
  document.querySelector('[data-layer="boundaries"] .swatch + span').textContent = `${level}行政界线`;
  const searchLabel = scope.level === 'county' ? '搜索区县名称或代码' : `搜索${level}名称或代码`;
  $('search').placeholder = searchLabel;
  $('search').setAttribute('aria-label', searchLabel);
  const attribution = $('data-attribution');
  const source = entry.source || catalog;
  attribution.hidden = !online || !source.attribution;
  if (!attribution.hidden) {
    const creditLink = attributionLink(source.attribution, source.attributionUrl || source.metadataUrl);
    const licenseLink = attributionLink(source.license, source.licenseUrl);
    attribution.replaceChildren(creditLink);
    if (source.license) attribution.append(' · ', licenseLink);
  }
  const credit = $('basemap-credit');
  credit.hidden = !scope.province.legacy || basemap !== 'local';
  if (!credit.hidden && !credit.children.length) {
    const link = document.createElement('a');
    link.href = 'https://www.openstreetmap.org/copyright';
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.textContent = '© OpenStreetMap 贡献者';
    credit.append(link, ' · 地形 SRTM / AWS');
  }
}

async function readCurrentFeature(id) {
  const { version } = await api.feature(scope.year, id);
  if ((currentFeatures.get(id)?.version ?? 0) > version.version) return currentFeatures.get(id);
  currentFeatures.set(id, version);
  return version;
}
async function loadVersionHistory(preferred = selectedVersion) {
  try {
    const id = selected;
    const versions = await allPages((cursor) => api.versions(scope.year, id, cursor), 'versions');
    const latest = await readCurrentFeature(id);
    // An approval may land between the history pages and the current-version read.
    for (let v = (versions.at(-1)?.version ?? 0) + 1; v < latest.version; v += 1) {
      versions.push((await api.version(scope.year, id, v)).version);
    }
    const existing = histories.get(id) || [];
    const records = new Map(versions.map((entry) => [entry.version, existing.find((v) => v.version === entry.version && v.feature) || entry]));
    records.set(latest.version, latest);
    histories.set(id, [...records.values()].sort((a, b) => a.version - b.version));
    await viewVersion(records.has(preferred) ? preferred : latest.version);
    versionError = preferred != null && !records.has(preferred) ? `找不到 ${versionLabel(preferred)}，当前显示 ${versionLabel(latest.version)}。` : '';
  } catch (error) {
    versionError = `版本记录读取失败。${error.message}`;
    if (error instanceof ApiError && (!error.status || error.status >= 500)) setConnection('offline', error.message);
  }
}
async function viewVersion(number) {
  const records = history();
  const index = records.findIndex((entry) => String(entry.version) === String(number));
  if (index < 0) return;
  if (online) {
    const reference = index === records.length - 1 ? index - 1 : records.length - 1;
    await Promise.all([index, reference].filter((i) => i >= 0 && !records[i].feature).map(async (i) => {
      records[i] = (await api.version(scope.year, selected, records[i].version)).version;
    }));
  }
  selectedVersion = records[index].version;
  if (online) writeScopeURL(null, selectedVersion);
}
function scopeQuery() {
  return { year: scope.year, provinceCode: scope.province.code, limit: PAGE_SIZE };
}
function inScope(p) {
  return p.year === scope.year && Object.hasOwn(names, p.featureId);
}
function setPending(page) {
  pendingProposals = page.proposals.filter(inScope);
  morePending = Boolean(page.nextCursor);
}
async function refreshPending(signal) {
  try {
    const page = await api.list({ ...scopeQuery(), status: 'pending' }, { signal });
    if (!signal?.aborted) setPending(page);
  } catch (error) {
    if (!signal?.aborted) queueError = `待审提案读取失败。${error.message}`;
  }
}
async function readOwnPrivateProposals() {
  const ids = api.ownedIds();
  const items = [];
  for (let i = 0; i < ids.length; i += 4) {
    const batch = await Promise.all(ids.slice(i, i + 4).map(async (id) => {
      try { return (await api.ownedSummary(id)).proposal; }
      catch (error) { if (error.status !== 404) throw error; return null; }
    }));
    items.push(...batch.filter((p) => p && inScope(p) && privateStatus(p.status)));
  }
  return items;
}
async function refreshQueue({ more = false, pending = false } = {}) {
  if (!online || !scope) return;
  try {
    const query = scopeQuery();
    const publicPage = privateStatus(filter) ? { proposals: [], nextCursor: null }
      : api.list({ ...query, status: filter === 'all' ? undefined : filter, cursor: more ? nextCursor : undefined });
    const privatePage = !more && (filter === 'all' || privateStatus(filter)) ? readOwnPrivateProposals() : [];
    queueError = '';
    const [published, owned] = await Promise.allSettled([publicPage, privatePage, pending && filter !== 'pending' ? refreshPending() : null]);
    if (published.status === 'rejected') throw published.reason;
    const page = published.value;
    const items = [...page.proposals.filter(inScope), ...(owned.value || [])];
    if (!more) items.sort((a, b) => b.createdAt.localeCompare(a.createdAt));
    proposals = [...new Map([...(more ? proposals : []), ...items].map((item) => [item.id, item])).values()];
    nextCursor = page.nextCursor;
    queueLoaded = owned.status === 'fulfilled';
    if (!queueLoaded) queueError = `我的草案读取失败。${owned.reason.message}`;
    if (!more && filter === 'pending') setPending(page);
  } catch (error) {
    queueError = `提案列表读取失败。${error.message}`;
    queueLoaded = false;
  }
}

async function readPublishedChanges(signal) {
  const { year, province } = scope;
  const changes = new Map();
  const cursors = new Set();
  let cursor, revision;
  do {
    const page = await api.changes(year, province.code, cursor, { signal, limit: 20 });
    signal.throwIfAborted();
    if (page.year !== year || String(page.provinceCode) !== province.code || typeof page.revision !== 'string' || !page.revision || !Array.isArray(page.changes)) {
      throw new Error('在线变更返回了无效的范围或版本。');
    }
    if (!revision) {
      if (!mapData.sourceSha256 || page.baseline?.sha256 !== mapData.sourceSha256 || page.baseline.count !== features.length || Object.keys(names).length !== features.length) {
        throw new Error('在线基线与当前地图分片不一致。');
      }
      revision = page.revision;
    } else if (revision !== page.revision) {
      throw new ApiError('分页期间在线变更发生更新。', 409, 'changes_revision_conflict');
    }
    for (const row of page.changes) {
      const { featureId, version, geometry, geometrySha256, proposalId } = row;
      if (!Object.hasOwn(names, featureId) || changes.has(featureId) || !Number.isSafeInteger(version) || version < 2 ||
          !['Polygon', 'MultiPolygon'].includes(geometry?.type) || !Array.isArray(geometry.coordinates)) {
        throw new Error('在线变更含有无法验证的要素或版本。');
      }
      changes.set(featureId, { version, geometrySha256, proposalId, feature: { ...names[featureId].feature, geometry } });
    }
    cursor = page.nextCursor;
    if (cursor) {
      if (typeof cursor !== 'string' || cursors.has(cursor)) throw new Error('在线变更返回了无效的分页标识。');
      cursors.add(cursor);
    }
  } while (cursor);
  return { revision, changes };
}
function applyPublishedChanges({ revision, changes }) {
  const ids = new Set([...currentFeatures.keys(), ...changes.keys()]);
  for (const id of ids) {
    const old = currentFeatures.get(id);
    const next = changes.get(id);
    if (old?.version !== (next?.version ?? 1)) histories.delete(id);
    const oldGeometry = old?.feature.geometry || names[id].geometry;
    const geometry = next?.feature.geometry || names[id].geometry;
    if (!sameGeometry(oldGeometry, geometry)) {
      map.setGeometry(id, geometry);
      if (id === selected) renderedGeometry = null;
    }
  }
  currentFeatures = changes;
  changeRevision = revision;
}
async function refreshPublished(scopeSignal) {
  const timeout = AbortSignal.timeout(30000);
  const signal = scopeSignal ? AbortSignal.any([scopeSignal, timeout]) : timeout;
  for (let attempt = 1; attempt <= 3; attempt += 1) {
    try {
      const changes = await readPublishedChanges(signal);
      signal.throwIfAborted();
      applyPublishedChanges(changes);
      return;
    } catch (error) {
      if (error.code !== 'changes_revision_conflict' || attempt === 3) throw error;
    }
  }
}
async function refreshOnline({ initial = false, signal } = {}) {
  const configuration = initial && remoteConfig.postingMode ? Promise.resolve(remoteConfig) : api.config({ signal });
  const queue = !initial && mode === 'review' && !activeId ? refreshQueue({ pending: true }) : refreshPending(signal);
  const [config, published] = await Promise.allSettled([configuration, refreshPublished(signal), queue]);
  if (signal?.aborted) return;
  if (config.status === 'fulfilled') remoteConfig = config.value;
  const error = published.reason || config.reason;
  const workspaceError = error ? `在线同步失败，已暂停写入。${error.message}` : '';
  const offline = error instanceof ApiError && (!error.status || error.status >= 500);
  setConnection(error ? (offline ? 'offline' : 'error') : 'online', workspaceError);
}
async function changeScope(year, province, { shared = null, level = 'county' } = {}) {
  if (!province || busy) return false;
  if (scopeLoading?.year === year && scopeLoading.level === level && scopeLoading.province.code === province.code) return false;
  if (scope?.year === year && scope.level === level && scope.province.code === province.code) {
    scopeLoading?.controller.abort();
    scopeLoading = null;
    scopeError = '';
    renderScope();
    render();
    return false;
  }
  if (work?.dirty) {
    let approved = false;
    await run(async () => { approved = await allowLeave(); });
    if (!approved) {
      renderScope();
      return false;
    }
  }
  scopeLoading?.controller.abort();
  const controller = new AbortController();
  scopeLoading = { year, province, level, controller };
  scopeError = '';
  if (editing) finishEditing();
  closeCatalog();
  renderScopeSelection(scopeLoading);
  render();
  let next;
  try {
    next = await loadSnapshot(catalog, year, province, { signal: controller.signal });
    // A panel operation already reading this map must finish before replacing its data.
    while (busy && !controller.signal.aborted) await operationDone;
    if (controller.signal.aborted) return false;
    if (!map) {
      map = renderer.mountMap($('map'), { dataset: next, basemapControl: false, onSelect: (id) => run(() => selectFeature(id)), onEdit });
      selected = map.getSelectedId();
      renderBasemaps();
    } else {
      selected = map.setDataset(next);
    }
  } catch (error) {
    if (controller.signal.aborted) return false;
    scopeLoading = null;
    scopeError = error.message;
    if (scope) renderScope();
    else {
      if (!map) $('map').replaceChildren();
      setConnection('error', error.message);
    }
    render();
    throw error;
  }
  scopeSync?.abort();
  scopeSync = online ? controller : null;
  scopeLoading = null;
  renderedGeometry = null;
  scope = { year, province, level };
  mapData = next;
  features = next.baseline.features.map((f) => ({
    id: String(f.id), feature: f, geometry: f.geometry, name: f.properties.name, code: f.properties.code,
    stableFeatureId: f.properties.featureId || (province.legacy && next.features.find((item) => String(item.id) === String(f.id))?.stableFeatureId),
  }));
  names = Object.fromEntries(features.map((f) => [f.id, f]));
  selected = selected == null ? null : String(selected);
  const storageScope = level === 'county' ? `${year}:${province.code}` : `${year}:${province.code}:${level}`;
  store = online ? null : window.CTAmapReview.createReviewStore({
    baseline: next.baseline, seedDemo: Boolean(province.legacy),
    ...(province.legacy ? {} : { storageKey: `${window.CTAmapReview.STORAGE_KEY}:${storageScope}` }),
  });
  currentFeatures = new Map();
  changeRevision = null;
  histories = new Map();
  proposals = pendingProposals = [];
  nextCursor = null;
  morePending = false;
  queueLoaded = false;
  queueError = '';
  resetSelection('map');
  if (store) {
    for (const f of store.getAcceptedFeatures()) map.setGeometry(f.id, f.geometry);
  }
  map.setLayers({ ...layers });
  renderScope();
  $('search').value = '';
  $('results').hidden = true;
  writeScopeURL(shared);
  setConnection(online ? 'loading' : 'local');
  render();
  if (scopeSync === controller) {
    await refreshOnline({ initial: true, signal: controller.signal });
    if (controller.signal.aborted) return false;
    scopeSync = null;
    render();
  }
  return !scopeLoading;
}
function renderBasemaps() {
  $('basemap').replaceChildren(...renderer.basemapOptions.map(({ id, label }) => new Option(label, id)));
  basemap = map.getBasemap();
  $('basemap').value = basemap;
  $('basemap').disabled = false;
}
async function initialize() {
  setConnection('loading');
  try {
    catalog = await loadCatalog(online);
    const legacyYear = catalog.years.find(({ levels }) => levels.county?.some((province) => province.legacy));
    const requested = catalog.years.find(({ year }) => String(year) === params.get('year'));
    const preferLegacy = !online && params.get('catalog') !== 'local' && !requested;
    const entry = requested || (preferLegacy && legacyYear) || catalog.years[0];
    if (!entry) throw new Error('当前地图目录没有可用快照。');
    const requestedLevel = params.get('level');
    const level = !online && Object.hasOwn(entry.levels, requestedLevel) ? requestedLevel : 'county';
    const provinces = entry.levels[level];
    const province = provinces.find(({ code }) => code === params.get('province')) ||
      (preferLegacy && provinces.find((item) => item.legacy)) || provinces[0];
    const proposalId = online && params.get('proposal');
    const shared = proposalId && /^[a-f\d-]{36}$/i.test(proposalId) ? proposalId : null;
    if (!await changeScope(entry.year, province, { shared, level })) return;
    if (shared) await run(() => openProposal(shared, { shared: true }));
    else if (online && Object.hasOwn(names, params.get('feature')) && /^[1-9]\d*$/.test(params.get('version') || '')) {
      const requestedVersion = Number(params.get('version'));
      if (Number.isSafeInteger(requestedVersion)) {
        selected = params.get('feature');
        await run(() => setMode('history', requestedVersion));
      }
    }
  } catch (error) {
    if (!scope) setConnection('error', error.message);
    throw error;
  }
}

function draftPatch(original, next) {
  const patch = {};
  if (next.title !== original.title) patch.title = next.title;
  if (next.note !== original.note) patch.note = next.note;
  if (next.baseVersion !== original.baseVersion || !sameGeometry(next.proposedFeature.geometry, original.proposedFeature.geometry)) {
    patch.geometry = next.proposedFeature.geometry;
    patch.baseVersion = next.baseVersion;
  }
  return patch;
}
function savedWork(p, { reset = false } = {}) {
  activeId = p.id;
  activeProposal = online ? { ...p, authorOwned: true } : p;
  work.checkpoint(activeProposal, { reset });
  revisionConflict = null;
  updateUnloadGuard();
}
async function saveDraft(submit = false) {
  if (!canWrite() || revisionConflict) throw new Error('请处理当前连接或提案冲突后再保存。');
  work.endGroup();
  const p = { ...work.value, title: work.value.title.trim() || defaultTitle(), note: work.value.note.trim() };
  const { geometry } = p.proposedFeature;
  const changed = !sameGeometry(geometry, p.baseFeature.geometry);
  if ((submit || p.status === 'pending') && !changed) throw new Error('请先调整边界再提交审核。');
  try {
    await checkEditingChanges();
    if (revisionConflict) throw new Error('提案已有更新，请先处理最新修订。');
    if (currentVersion() != null && p.baseVersion !== currentVersion()) throw new Error('当前边界已更新，请先核对并更新基准。');
    let saved = activeProposal;
    let topologyNotice;
    if (!p.id) {
      const fields = { featureId: selected, title: p.title, note: p.note, ...(changed ? { geometry } : {}) };
      if (online) {
        const turnstileToken = await requestVerification(remoteConfig);
        saved = (await api.create({ ...fields, year: scope.year, baseVersion: p.baseVersion, turnstileToken })).proposal;
      } else saved = store.createDraft({ ...fields, baseVersion: p.baseVersion });
    } else {
      const patch = draftPatch(activeProposal, p);
      if (Object.keys(patch).length) {
        const revision = activeProposal.revision;
        if (patch.baseVersion === undefined) patch.expectedCurrentVersion = p.baseVersion;
        saved = online ? (await api.update(p.id, { ...patch, revision })).proposal : store.updateProposal(p.id, patch, revision);
      }
    }
    savedWork(saved);
    if (submit && saved.status !== 'pending') {
      if (online) {
        const result = await api.submit(saved.id, { revision: saved.revision });
        saved = result.proposal;
        topologyNotice = result.topology?.notice;
      } else saved = store.submitProposal(saved.id, saved.revision);
      savedWork(saved);
    }
    if (online) {
      if (submit) await loadProposalEvents(activeProposal);
      queueLoaded = false;
      await refreshPending();
    }
    return topologyNotice;
  } catch (error) {
    if (error.code === 'stale_revision') revisionConflict = {};
    if (error.code === 'stale_base' || error.code === 'stale_revision') {
      try { await checkEditingChanges(); } catch { /* Keep the original save error visible. */ }
    }
    throw error;
  }
}
async function checkEditingChanges() {
  const previous = activeProposal;
  const latest = online
    ? (await Promise.all([readCurrentFeature(selected), previous && api.proposal(previous.id)]))[1]?.proposal
    : previous && store.getProposal(previous.id);
  if (previous && (!latest || latest.revision !== previous.revision || latest.status !== previous.status)) {
    revisionConflict = { latest };
  }
}
async function readProposalConflict() {
  const latest = online ? (await api.proposal(activeId)).proposal : store.getProposal(activeId);
  if (!latest) throw new Error('找不到该提案，工作稿仍保留。');
  revisionConflict = { latest };
  render();
}
function resolveProposalConflict(keepMine) {
  const latest = revisionConflict?.latest;
  if (!latest) return;
  if (keepMine && !editableStatus(latest.status)) return;
  const previous = work.value;
  const patch = keepMine ? draftPatch(activeProposal, work.value) : {};
  const text = Object.fromEntries(Object.entries(patch).filter(([field]) => field === 'title' || field === 'note'));
  const { geometry } = patch;
  savedWork(latest, { reset: true });
  if (!editableStatus(latest.status)) {
    finishEditing();
    mode = 'review';
    return openProposal(latest.id);
  }
  work.change({ ...text, ...(geometry ? {
    baseVersion: previous.baseVersion,
    baseFeature: previous.baseFeature,
    proposedFeature: { ...previous.proposedFeature, geometry },
  } : {}) });
  updateUnloadGuard();
  render();
}

async function reloadAfterProposalConflict(error, p) {
  if (['stale_revision', 'stale_base'].includes(error.code)) {
    queueLoaded = false;
    try { await openProposal(p.id, { shared: p.publicOnly, leaveApproved: true }); }
    catch { /* Preserve the original conflict message. */ }
  }
  throw error;
}
async function closeOwnProposal(kind) {
  const p = proposal();
  if (!p || !canWrite() || (online && !p.authorOwned) || authorAction(p.status) !== kind) return;
  const label = kind === 'void' ? '作废草案' : '撤回待审提案';
  const detail = kind === 'void' ? '作废记录仅作者可见。' : '撤回会结束审核，已公开的提案记录仍可查阅。';
  if (!window.confirm(`${label}？${detail}`)) return;
  try {
    if (online) await api.dispose(p.id, kind, p.revision);
    else store.disposeProposal(p.id, kind, p.revision);
  } catch (error) {
    return reloadAfterProposalConflict(error, p);
  }
  queueLoaded = false;
  if (online) await refreshPending();
  await openProposal(p.id, { leaveApproved: true });
  note(kind === 'void' ? '草案已作废' : '待审提案已撤回');
}
let decisionTarget = null;
function decide(kind) {
  if (!canWrite() || !activeId) return;
  decisionTarget = { scope, id: activeId, proposal: proposal() };
  const dlg = $('decision-dialog');
  $('dialog-title').textContent =
    kind === 'reject' ? '驳回提案' : '采纳为新版本';
  $('dialog-label').textContent =
    kind === 'reject'
      ? '驳回理由（必填）'
      : `采纳后将生成一个可追溯的${online ? '在线' : '本地'}几何版本。`;
  $('dialog-note').value = '';
  $('dialog-note').hidden = kind !== 'reject';
  $('dialog-note').required = kind === 'reject';
  dlg.dataset.kind = kind;
  dlg.returnValue = '';
  dlg.showModal();
}
$('decision-dialog').addEventListener('close', () => {
  const target = decisionTarget;
  decisionTarget = null;
  if ($('decision-dialog').returnValue !== 'ok' || target?.scope !== scope || target?.id !== activeId) return;
  run(async () => {
    const kind = $('decision-dialog').dataset.kind;
    const p = target.proposal;
    if (!canReview() || !canWrite() || p?.status !== 'pending') return;
    const reason = $('dialog-note').value.trim();
    if (kind === 'reject' && !reason) throw new Error('请填写驳回理由。');
    let topologyNotice;
    try {
      if (online) {
        const body = { revision: p.revision, ...(kind === 'reject' ? { reason } : {}) };
        const result = await api.decision(activeId, kind, body, reviewerToken);
        activeProposal = { ...result.proposal, ...(p.authorOwned ? { authorOwned: true } : {}) };
        topologyNotice = result.topology?.notice;
        if (kind === 'accept') {
          currentFeatures.set(selected, { feature: activeProposal.proposedFeature, version: activeProposal.acceptedVersion });
          histories.delete(selected);
        }
        await loadProposalEvents(activeProposal, { shared: p.publicOnly });
        queueLoaded = false;
        await refreshPending();
      } else {
        activeProposal = kind === 'reject' ? store.rejectProposal(activeId, reason, p.revision) : store.acceptProposal(activeId, p.revision);
      }
    } catch (error) {
      return reloadAfterProposalConflict(error, p);
    }
    render();
    const message = kind === 'reject' ? '提案已驳回，仍可修改后再提交' : '已采纳，几何已加入版本记录';
    note([message, topologyNotice].filter(Boolean).join('。'));
  });
});
function exportSelected(kind) {
  const target = featureTarget(names[selected], scope, online);
  const prefix = `ctamap-T${target.year}-${names[selected].code}`;
  let metadata, feature;
  if (kind === 'current') {
    const version = currentVersion();
    if (version == null) return;
    feature = current();
    metadata = { kind, version };
  } else {
    const p = proposal();
    const ev = proposalEvent?.event;
    feature = ev?.feature || p.proposedFeature;
    metadata = {
      kind: editing ? 'work-draft' : 'proposal', baseVersion: ev?.baseVersion ?? p.baseVersion,
      status: editing && (work.dirty || !p.id) ? 'unsaved' : ev?.status ?? p.status,
      proposalId: p.id ?? null, revision: ev?.revision ?? p.revision ?? null,
      title: ev?.title ?? p.title, note: ev?.note ?? p.note,
    };
  }
  downloadJSON(exchangeFeature(feature, target, metadata), `${prefix}-${metadata.kind}.geojson`, 'application/geo+json');
}
async function act(id) {
  if (writeActions.has(id) && !canWrite()) return;
  switch (id) {
    case 'show-id': {
      const dd = $('inspector').querySelector(
        '[data-action="show-id"]'
      ).parentElement;
      dd.textContent = names[selected].stableFeatureId;
      break;
    }
    case 'export-current':
      return exportSelected('current');
    case 'export-proposal':
      return exportSelected('proposal');
    case 'historic': {
      map.setGeometry(selected, names[selected].geometry);
      renderedGeometry = null;
      map.showCompare(selected, mapData.historicalGeometries[selected]);
      $('map-context').textContent = '橙色虚线 T2019 · 绿色实线 T2026';
      $('map-context').hidden = false;
      break;
    }
    case 'rebase': {
      if (!editing || !canWrite() || !window.confirm('将以当前边界为新基准，并保留工作稿的边界。请对照核查新基准后再提交。')) return;
      const latest = online ? await readCurrentFeature(selected) : history().at(-1);
      const p = work.value;
      const geometry = sameGeometry(p.baseFeature.geometry, p.proposedFeature.geometry) ? latest.feature.geometry : p.proposedFeature.geometry;
      work.change({ baseVersion: latest.version, baseFeature: latest.feature, proposedFeature: { ...latest.feature, geometry } });
      updateUnloadGuard();
      render();
      break;
    }
    case 'undo':
    case 'redo':
      return stepDraft(id);
    case 'restore-base': {
      const p = work?.value;
      if (!p) return;
      work.change({ proposedFeature: { ...p.proposedFeature, geometry: p.baseFeature.geometry } });
      updateUnloadGuard();
      renderDraftStatus();
      syncMap();
      break;
    }
    case 'new':
      return startEditing();
    case 'restore-version':
      return startEditing({ restoreVersion: viewedVersion() });
    case 'revise':
    case 'edit-submit':
      return startEditing({ reuse: true });
    case 'check-editing':
      await checkEditingChanges();
      render();
      if (!revisionConflict && work.value.baseVersion === currentVersion()) note('提案修订与基准版本均为最新');
      break;
    case 'read-proposal-conflict':
      return readProposalConflict();
    case 'keep-proposal-work':
    case 'use-latest-proposal':
      return resolveProposalConflict(id === 'keep-proposal-work');
    case 'latest-proposal':
      return openProposal(activeId, { shared: proposal()?.publicOnly, leaveApproved: true });
    case 'queue':
      return setMode('review');
    case 'save':
      await saveDraft();
      render();
      note(online ? '提案已保存到在线工作区' : '提案已保存到本机');
      break;
    case 'leave-edit': {
      if (!await allowLeave()) return;
      const id = activeId;
      if (id) return openProposal(id, { leaveApproved: true });
      finishEditing();
      resetSelection('map');
      writeScopeURL();
      render();
      break;
    }
    case 'submit': {
      const topologyNotice = await saveDraft(true);
      finishEditing();
      mode = 'review';
      if (online) writeScopeURL(activeId);
      render();
      note(['提案已进入审核', topologyNotice].filter(Boolean).join('。'));
      break;
    }
    case 'more-proposals':
      await refreshQueue({ more: true });
      render();
      break;
    case 'proposal-base-version':
      return setMode('history', proposalEvent?.event.baseVersion ?? proposal().baseVersion);
    case 'current-boundary-history':
      return setMode('history');
    case 'void':
    case 'withdraw':
      return closeOwnProposal(id);
    case 'accepted-version': {
      const version = proposal().acceptedVersion;
      await setMode('history', version);
      break;
    }
    case 'accept':
    case 'reject':
      decide(id);
      break;
    case 'compare':
      comparing = !comparing;
      render();
      break;
  }
}
document.addEventListener('click', (e) => {
  const b = e.target.closest('button');
  if (!b || !Object.keys(b.dataset).length) return;
  run(async () => {
    if (b.dataset.eventRevision) {
      const p = proposal(),
        ev = p?.events?.[Number(b.dataset.eventIndex)];
      if (ev) {
        if (online && !ev.feature) {
          const { events: [event] } = await api.event(p.id, ev.revision, { publicOnly: p.publicOnly });
          if (event?.revision !== ev.revision || !event.feature || proposal()?.id !== p.id) throw new Error('未能读取此次修订的几何。');
          Object.assign(ev, event);
        }
        const base = ev.baseVersion === p.baseVersion ? p.baseFeature : online
          ? (await api.version(scope.year, selected, ev.baseVersion)).version.feature
          : history().find((v) => v.version === ev.baseVersion)?.feature;
        if (!base) throw new Error('找不到此次修订使用的基准边界。');
        proposalEvent = { event: ev, base, index: Number(b.dataset.eventIndex) };
        comparing = true;
        render();
      }
    } else if (b.dataset.action) await act(b.dataset.action);
    else if (b.dataset.mode) await setMode(b.dataset.mode);
    else if (b.dataset.proposal) await openProposal(b.dataset.proposal, { shared: b.hasAttribute('data-public-proposal') });
    else if (b.dataset.version) {
      if (mode !== 'history' || editing) return setMode('history', Number(b.dataset.version));
      await viewVersion(b.dataset.version);
      render();
    } else if (b.dataset.tool) {
      if (b.dataset.tool === 'vertex' && !editing)
        await startEditing({ reuse: mode === 'review' && editableStatus(proposal()?.status) });
      else {
        tool = b.dataset.tool;
        syncMap();
      }
    } else if (b.dataset.layer) {
      const key = b.dataset.layer;
      layers[key] = !layers[key];
      b.setAttribute('aria-pressed', String(layers[key]));
      map.setLayers({ ...layers });
    } else if (b.dataset.feature) {
      if (!await selectFeature(b.dataset.feature)) return;
      $('search').value = '';
      $('results').hidden = true;
      closeCatalog();
    }
  });
});
$('inspector').addEventListener('submit', (event) => {
  if (event.target.id !== 'lifecycle-draft') return;
  event.preventDefault();
  if (busy || scopeLoading || !selected) return;
  const form = event.target;
  const status = form.querySelector('[data-lifecycle-status]');
  const metadata = selectedMetadata();
  try {
    const anchor = { ...metadata.target, name: names[selected].name, code: names[selected].code,
      sourceYear: metadata.sourceYear, sourceFeatureId: metadata.sourceFeatureId ?? null,
      sourceDate: metadata.sourceDate, inherited: metadata.inherited, editorVersion: currentVersion() ?? null };
    const draft = lifecycleDraft(new FormData(form), anchor);
    downloadJSON(draft, `ctamap-T${anchor.year}-${anchor.code}-lifecycle-draft.json`);
    status.textContent = '已生成文件，可下载后交维护者审核。';
  } catch (error) {
    status.textContent = error.message;
  }
});
$('inspector').addEventListener('change', (e) => {
  if (e.target.id === 'draft-geojson') {
    const [file] = e.target.files;
    e.target.value = '';
    if (!file || !editing || scopeLoading) return;
    return run(async () => {
      const target = featureTarget(names[selected], scope, online);
      const geometry = await readGeoJSON(file, target, online);
      if (sameGeometry(geometry, work.value.proposedFeature.geometry)) {
        note('文件边界与工作稿一致。');
        return;
      }
      const { bbox, ...feature } = work.value.proposedFeature;
      work.change({ proposedFeature: { ...feature, geometry } });
      updateUnloadGuard();
      syncMap();
      renderDraftStatus();
      note('边界已导入工作稿，可撤销。');
    });
  }
  if (e.target.id !== 'filter') return;
  run(async () => {
    filter = e.target.value;
    await refreshQueue();
    render();
  });
});
$('search').addEventListener('input', () => {
  const key = $('search').value.trim();
  $('results').hidden = !key;
  const found = features.filter(
    (f) => String(f.name).includes(key) || String(f.code).includes(key)
  );
  $('results').innerHTML =
    found
      .map(
        (f) =>
          `<button class="result" data-feature="${esc(f.id)}"><span>${esc(
            f.name
          )}</span><small class="mono">${esc(f.code)}</small></button>`
      )
      .join('') || '<div class="empty">无匹配区县</div>';
});
function onEdit(id, geometry) {
  if (busy || !canWrite() || !editing || String(id) !== selected) return;
  work.change({ proposedFeature: { ...work.value.proposedFeature, geometry } });
  renderedGeometry = work.value.proposedFeature.geometry;
  updateUnloadGuard();
  renderDraftStatus();
}
const draftFields = { 'draft-title': 'title', 'draft-note': 'note' };
$('inspector').addEventListener('input', (event) => {
  const field = draftFields[event.target.id];
  if (!work || !field || !canWrite()) return;
  work.change({ [field]: event.target.value }, field);
  updateUnloadGuard();
  renderDraftStatus();
});
$('inspector').addEventListener('focusout', (event) => {
  if (draftFields[event.target.id]) work?.endGroup();
});
const mobileDrawer = matchMedia('(max-width: 800px)');
const catalogPanel = $('catalog');
const catalogButton = $('mobile-layers');
const catalogClose = $('hide-layers');
const catalogBackdrop = $('catalog-backdrop');
const drawerBackground = [document.querySelector('.topbar'), document.querySelector('.map-stage'), inspectorShell];
let lastFocusInCatalog = false;
document.addEventListener('focusin', (event) => {
  lastFocusInCatalog = catalogPanel.contains(event.target);
});

function closeCatalog() {
  if (!catalogPanel.classList.contains('open')) return;
  const focused = document.activeElement;
  catalogPanel.classList.remove('open');
  catalogPanel.removeAttribute('role');
  catalogPanel.removeAttribute('aria-modal');
  catalogButton.setAttribute('aria-expanded', 'false');
  catalogBackdrop.hidden = true;
  for (const region of drawerBackground) region.inert = false;

  if (mobileDrawer.matches) catalogButton.focus({ preventScroll: true });
  else if (focused === catalogClose || focused === catalogBackdrop || focused === document.body) {
    $('search').focus({ preventScroll: true });
  }
}
catalogButton.onclick = () => {
  if (!mobileDrawer.matches) return;
  catalogPanel.classList.add('open');
  catalogPanel.setAttribute('role', 'dialog');
  catalogPanel.setAttribute('aria-modal', 'true');
  catalogButton.setAttribute('aria-expanded', 'true');
  catalogBackdrop.hidden = false;
  for (const region of drawerBackground) region.inert = true;
  catalogClose.focus({ preventScroll: true });
};
catalogClose.onclick = catalogBackdrop.onclick = closeCatalog;
mobileDrawer.addEventListener('change', () => {
  closeCatalog();
  const focused = document.activeElement;
  if (mobileDrawer.matches && (catalogPanel.contains(focused) || (focused === document.body && lastFocusInCatalog))) {
    catalogButton.focus({ preventScroll: true });
  }
});

document.addEventListener('keydown', (event) => {
  if (document.querySelector('dialog[open]')) return;
  if (catalogPanel.classList.contains('open')) {
    if (event.key === 'Escape') {
      event.preventDefault();
      closeCatalog();
    } else if (event.key === 'Tab' && !event.ctrlKey && !event.metaKey && !event.altKey) {
      const stops = [...catalogPanel.querySelectorAll('button, input, select, a[href], [tabindex]')]
        .filter((element) => element.tabIndex >= 0 && !element.matches(':disabled') && element.getClientRects().length);
      const first = stops[0];
      const last = stops.at(-1);
      const focused = document.activeElement;
      if (!stops.includes(focused) || focused === (event.shiftKey ? first : last)) {
        event.preventDefault();
        (event.shiftKey ? last : first)?.focus();
      }
    }
    return;
  }
  if (!editing || busy || !canWrite() || event.isComposing || event.altKey || !(event.ctrlKey || event.metaKey)) return;
  const leaf = event.target.closest?.('input, textarea, select, [contenteditable]');
  if (leaf && !Object.hasOwn(draftFields, leaf.id)) return;
  const key = event.key.toLowerCase();
  if (key !== 'z' && key !== 'y') return;
  event.preventDefault();
  stepDraft(key === 'y' || event.shiftKey ? 'redo' : 'undo');
});
$('all-proposals').onclick = () => run(() => setMode('review'));
$('site-home').addEventListener('click', (event) => {
  if (!work?.dirty || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  const url = event.currentTarget.href;
  run(async () => {
    if (!await allowLeave()) return;
    finishEditing();
    location.assign(url);
  });
});
$('zoom-in').onclick = () => map?.zoom(1);
$('zoom-out').onclick = () => map?.zoom(-1);
$('fit').onclick = () => map?.fit();
function selectScope(year, level, provinceCode) {
  const entry = catalog.years.find((item) => item.year === year);
  if (!entry) return;
  const targetLevel = Object.hasOwn(entry.levels, level) ? level : 'county';
  const provinces = entry.levels[targetLevel];
  const province = provinces.find(({ code }) => code === provinceCode) || provinces[0];
  return changeScope(year, province, { level: targetLevel }).catch(handleError);
}
$('snapshot-year').onchange = (event) => {
  const target = scopeLoading || scope;
  return selectScope(Number(event.target.value), target?.level, target?.province.code);
};
$('snapshot-province').onchange = (event) => {
  const target = scopeLoading || scope;
  if (target) return selectScope(target.year, target.level, event.target.value);
};
$('snapshot-level').onchange = (event) => {
  const target = scopeLoading || scope;
  if (target) return selectScope(target.year, event.target.value, target.province.code);
};
$('basemap').onchange = (event) => {
  if (map?.setBasemap(event.target.value)) {
    basemap = event.target.value;
    renderScope();
  }
};
$('refresh-workspace').onclick = () => {
  if (!scope) return initialize().catch(handleError);
  return run(async () => {
    await refreshOnline();
    if (editing) await checkEditingChanges();
    else if (mode === 'review' && activeId) await openProposal(activeId, { shared: activeProposal.publicOnly, leaveApproved: true });
    if (mode === 'history' && selected) await loadVersionHistory();
    render();
  });
};
$('reviewer-settings').onclick = () => {
  const dialog = $('reviewer-dialog');
  $('reviewer-token').value = '';
  dialog.returnValue = '';
  dialog.showModal();
};
$('reviewer-dialog').addEventListener('close', () => {
  if ($('reviewer-dialog').returnValue === 'ok') reviewerToken = $('reviewer-token').value.trim();
  $('reviewer-token').value = '';
  render();
  renderControls();
});
window.addEventListener('offline', () => {
  if (!online) return;
  setConnection('offline', '浏览器当前离线，在线修改需在重连后保存。');
  render();
});
paintIcons();
initialize().catch(handleError);
