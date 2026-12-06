const SCHEMA_VERSION = 1;
const MAX_TARGETS = 78;
const MAX_JSON_BYTES = 8 * 1024 * 1024;
const MAX_ISSUE_URL_LENGTH = 2000;
const MAX_PASTE_BYTES = 60_000;
const EDITABLE_FIELDS = new Set([
  'name', 'name_zh', 'name_en', '地名', '名称', '县名', '区县名称', '常用名',
  '已核历史别名', '曾用名', '备注', '沿革摘要', '关联文号', 'doc_ref',
]);
const NEW_ISSUE_URL = 'https://github.com/ruiduobao/shengshixian.com/issues/new?template=ctamap-proposal.md';
export const ISSUES_URL = 'https://github.com/ruiduobao/shengshixian.com/issues?q=is%3Aissue+%22CTAmap%22+in%3Atitle';

const encoder = new TextEncoder();
const byteLength = value => encoder.encode(value).length;
const isRecord = value => value !== null && typeof value === 'object' &&
  [Object.prototype, null].includes(Object.getPrototypeOf(value));
const editable = field => EDITABLE_FIELDS.has(field.toLowerCase());
const unpairedSurrogate = /\p{Surrogate}/u;
const nonPrintable = /[\p{C}\p{Z}]/u;

function requireValue(condition, message) {
  if (!condition) throw new Error(message);
}

function exactKeys(value, keys, label) {
  requireValue(isRecord(value) && Object.keys(value).length === keys.length &&
    keys.every(key => Object.hasOwn(value, key)), `${label}字段无效。`);
}

function text(value, limit, label) {
  requireValue(typeof value === 'string' && value.trim() && [...value].length <= limit &&
    !nonPrintable.test(value.replace(/[ \n\t]/g, '')), `${label}需填写有效文字，最多 ${limit} 个字符。`);
}

function attributeValue(value, isNew) {
  if (value === null) return;
  if (isNew) {
    text(value, 4000, '新值');
    requireValue(value === value.trim(), '新值首尾不能有空白。');
    return;
  }
  requireValue(typeof value === 'string' && [...value].length <= 4000 && !unpairedSurrogate.test(value),
    '旧值必须为文本或 null，最多 4000 个字符。');
}

function revision(value) {
  requireValue(Number.isSafeInteger(value) && value >= 1, '快照或提案的基准修订号无效。');
}

function targetIdentity({ year, feature_id, old_geometry_sha256 }) {
  requireValue(Number.isInteger(year) && year >= 1949 && year <= 2026, '观测年必须在 1949 至 2026 之间。');
  text(feature_id, 250, '要素 ID');
  requireValue(old_geometry_sha256 === null || (typeof old_geometry_sha256 === 'string' &&
    old_geometry_sha256.length === 64 && /^[a-f0-9]+$/.test(old_geometry_sha256)), '原几何 SHA-256 无效。');
}

function targetCount(targets) {
  requireValue(Array.isArray(targets) && targets.length >= 1 && targets.length <= MAX_TARGETS,
    `需要 1 至 ${MAX_TARGETS} 个目标。`);
}

function distinctFeatures(targets) {
  requireValue(new Set(targets.map(target => target.feature_id)).size === targets.length, '要素 ID 重复。');
}

function publicEvidence(evidence) {
  requireValue(Array.isArray(evidence) && evidence.length >= 1 && evidence.length <= 10,
    '需要 1 至 10 条公开证据。');
  for (const item of evidence) {
    exactKeys(item, ['title', 'url', 'locator'], '证据');
    text(item.title, 300, '证据标题');
    text(item.locator, 300, '证据定位');
    text(item.url, 2048, '证据链接');
    requireValue(/^https?:\/\/[a-z0-9.-]+(?::[0-9]+)?(?:[/?#]|$)/i.test(item.url) && !/[\s\\]/u.test(item.url),
      '证据须使用无凭证的公开 HTTP(S) 域名链接。');
    const link = new URL(item.url);
    const host = link.hostname.replace(/\.$/, '');
    requireValue(host.includes('.') && /^[a-z0-9.-]+$/.test(host) && !/^[0-9.]+$/.test(host) &&
      !/\.(local|localhost|internal|lan|home|onion|invalid|test)$/.test(host),
      '证据须使用公开域名。');
    const secretParam = /^(?:access[_-]?token|auth(?:orization)?|api[_-]?key|credential|jwt|key|password|pwd|sig(?:nature)?|token|x-amz-.+|x-goog-.+)$/i;
    for (const params of [link.searchParams, new URLSearchParams(link.hash.slice(1))]) {
      requireValue(!Array.from(params.keys()).some(key => secretParam.test(key)), '证据链接须移除令牌、密码和签名。');
    }
  }
}

/** Read the JSON shape produced by `ctamap.py contribute export`. */
export function parseSnapshot(input) {
  if (typeof input === 'string') {
    requireValue(byteLength(input) <= MAX_JSON_BYTES, '快照 JSON 超过 8 MiB。');
    input = JSON.parse(input.replace(/^\uFEFF/, ''));
  }
  exactKeys(input, ['schema_version', 'base_revision', 'features'], '快照');
  requireValue(input.schema_version === SCHEMA_VERSION, '此快照版本不受支持。');
  revision(input.base_revision);
  targetCount(input.features);
  const features = [];
  for (const feature of input.features) {
    requireValue(isRecord(feature) && isRecord(feature.values), '快照目标缺少属性。');
    targetIdentity(feature);
    const { year, feature_id, entity_id, old_geometry_sha256 } = feature;
    text(entity_id, 250, '实体 ID');
    const values = Object.fromEntries(Object.entries(feature.values).filter(([field, value]) =>
      editable(field) && (value === null || typeof value === 'string')));
    features.push({ year, feature_id, entity_id, old_geometry_sha256, values });
  }
  distinctFeatures(features);
  return { schema_version: SCHEMA_VERSION, base_revision: input.base_revision, features };
}

/** Load a browser File without uploading it. */
export async function readSnapshot(file) {
  requireValue(file && typeof file.arrayBuffer === 'function', '请选择本地快照 JSON。');
  requireValue(file.size <= MAX_JSON_BYTES, '快照 JSON 超过 8 MiB。');
  const content = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer());
  return parseSnapshot(content);
}

function attributeProperties(oldValues, newValues) {
  requireValue(isRecord(oldValues) && isRecord(newValues), '须填写新旧属性。');
  const keys = Object.keys(newValues);
  requireValue(keys.length && keys.length === Object.keys(oldValues).length &&
    keys.every(field => Object.hasOwn(oldValues, field)), '须填写相同字段的新旧属性。');
  for (const field of keys) {
    requireValue(editable(field), `字段不可编辑：${field}`);
    attributeValue(oldValues[field], false);
    attributeValue(newValues[field], true);
    requireValue(oldValues[field] !== newValues[field], `字段没有变更：${field}`);
  }
}

function distinctYears(targets) {
  requireValue(new Set(targets.map(target => target.year)).size === targets.length,
    '批量属性提案每个观测年只能包含一个目标。');
}

function proposalJSON(proposal) {
  exactKeys(proposal, ['schema_version', 'base_revision', 'kind', 'targets', 'reason', 'evidence'], '提案');
  requireValue(proposal.schema_version === SCHEMA_VERSION && proposal.kind === 'attributes', '此页面仅接收 v1 属性提案。');
  revision(proposal.base_revision);
  text(proposal.reason, 4000, '提案理由');
  publicEvidence(proposal.evidence);
  targetCount(proposal.targets);
  for (const target of proposal.targets) {
    exactKeys(target, ['year', 'feature_id', 'old_geometry_sha256', 'old_values', 'new_values'], '提案目标');
    targetIdentity(target);
    attributeProperties(target.old_values, target.new_values);
  }
  distinctFeatures(proposal.targets);
  distinctYears(proposal.targets);
  const compact = JSON.stringify(proposal);
  requireValue(byteLength(compact) < MAX_JSON_BYTES, '提案 JSON 超过 8 MiB。');
  const pretty = JSON.stringify(proposal, null, 2) + '\n';
  return byteLength(pretty) <= MAX_JSON_BYTES ? pretty : compact + '\n';
}

function attributeTargets(features, changes) {
  requireValue(isRecord(changes) && Object.keys(changes).length, '请至少填写一个目标的修改。');
  const byId = new Map(features.map(feature => [feature.feature_id, feature]));
  const entityIds = new Set();
  const targets = Object.keys(changes).sort().map(featureId => {
    const feature = byId.get(featureId);
    requireValue(feature, '修改的要素 ID 必须来自同一份快照。');
    entityIds.add(feature.entity_id);
    const change = changes[featureId];
    exactKeys(change, ['properties'], '属性修改');
    const { properties } = change;
    requireValue(isRecord(properties), '属性修改需按字段填写。');
    const entries = Object.entries(properties);
    requireValue(entries.every(([field]) => Object.hasOwn(feature.values, field)), '只能修改快照中存在的可编辑字段。');
    return {
      year: feature.year,
      feature_id: featureId,
      old_geometry_sha256: feature.old_geometry_sha256,
      old_values: Object.fromEntries(entries.map(([field]) => [field, feature.values[field]])),
      new_values: Object.fromEntries(entries),
    };
  });
  requireValue(entityIds.size === 1, '批量属性提案的目标必须属于同一目录实体。');
  return targets;
}

/** Group the selected fields against a parsed snapshot before collecting evidence. */
export function collectDraftChanges(snapshot, entries) {
  const changes = Object.create(null);
  for (const { featureId, field, value } of entries) {
    const change = changes[featureId] ??= { properties: Object.create(null) };
    change.properties[field] = value;
  }
  const targets = attributeTargets(snapshot.features, changes);
  distinctYears(targets);
  for (const target of targets) attributeProperties(target.old_values, target.new_values);
  return changes;
}

/** Match the `contribute create` attributes interface and preserve native field spelling. */
export function makeProposal(snapshot, changes, reason, evidence) {
  const { base_revision, features } = parseSnapshot(snapshot);
  const targets = attributeTargets(features, changes);
  publicEvidence(evidence);
  const proposal = {
    schema_version: SCHEMA_VERSION, base_revision, kind: 'attributes', targets, reason,
    evidence: evidence.map(({ title, url, locator }) => ({ title, url, locator })),
  };
  proposalJSON(proposal);
  return proposal;
}

const proposalFilename = 'ctamap-proposal.json';

/** Build an Issue preview and a link. Opening the link and submitting are user actions. */
export function createIssueIntake(proposal) {
  const json = proposalJSON(proposal);
  const years = proposal.targets.map(target => target.year);
  const span = years.length === 1 ? `T${years[0]}` : `T${Math.min(...years)}–T${Math.max(...years)}`;
  const title = `[CTAmap] ${span} 属性勘误`;
  const heading = `属性提案 · 基准修订 ${proposal.base_revision} · ${years.length} 个目标`;
  const inlineBody = `${heading}\n\n\`\`\`json\n${json}\`\`\`\n`;
  const attach = byteLength(inlineBody) > MAX_PASTE_BYTES;
  const body = attach ? `${heading}\n\n提案 JSON 随 ZIP 附件提交。\n` : inlineBody;
  const prefilled = new URL(NEW_ISSUE_URL);
  if (!attach) {
    prefilled.searchParams.set('title', title);
    prefilled.searchParams.set('body', body);
  }
  const mode = !attach && prefilled.href.length <= MAX_ISSUE_URL_LENGTH ? 'prefilled' : 'manual';
  let instructions = '打开 GitHub 草稿，核对标题和正文中的完整 JSON，再手动提交。';
  if (mode === 'manual') {
    instructions = attach
      ? '下载 JSON，仅将该文件压缩为 ZIP。打开新 Issue，粘贴标题和正文，再附上 ZIP。'
      : '打开新 Issue，粘贴标题和完整正文。也可先下载 JSON，留存原始提案。';
  }
  return { mode, url: mode === 'prefilled' ? prefilled.href : NEW_ISSUE_URL,
    title, body, json, filename: proposalFilename, instructions };
}

export function downloadProposal(proposal) {
  const url = URL.createObjectURL(new Blob([proposalJSON(proposal)], { type: 'application/json' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = proposalFilename;
  document.body.append(link);
  try {
    link.click();
  } finally {
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}

const zigongFeatureId = '46e934cb-6692-503a-bb6f-f056e268f90d';

/** Public DOC_REF correction for the real CTAmap v1 revision-1 observation. */
export const ZIGONG_EXAMPLE = Object.freeze({
  snapshot: Object.freeze({
    schema_version: SCHEMA_VERSION,
    base_revision: 1,
    features: Object.freeze([Object.freeze({
      year: 2006,
      feature_id: zigongFeatureId,
      entity_id: '043d045f-a7ab-53e4-9251-76b9a6eb11a3',
      old_geometry_sha256: '1a146b77f1c021da2946797b0807432a8d2705fbff2d2f60e1062eb8a5a389ba',
      values: Object.freeze({ DOC_REF: '国函〔2005〕41号' }),
    })]),
  }),
  changes: Object.freeze({ [zigongFeatureId]: Object.freeze({
    properties: Object.freeze({ DOC_REF: '国函〔2005〕52号' }),
  }) }),
  reason: '更正 T2006 自流井区划转批复文号。',
  evidence: Object.freeze([Object.freeze({
    title: '国务院关于同意四川省调整自贡市部分行政区划的批复',
    url: 'https://www.gov.cn/zhengce/pdfFile/2005_PDF.pdf#page=50',
    locator: '2005 年政府信息公开目录第 50 页，国函〔2005〕52号',
  })]),
});
