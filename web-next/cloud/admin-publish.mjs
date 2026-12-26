// Owner-admin data approval queue with D1 atomic approval + pending publish job.
//
// Contract (ABI v1, explicit authenticateOwnerAdmin + verifyPublishedReadback injection):
//   GET  /api/admin/publish?status=all|pending|approved_pending_publish|published|failed|rejected
//        -> { owner: true, unlocked: true, items: [...] }
//   POST /api/admin/publish/decision { id, version, decision: 'approve' | 'reject' }
//        -> { item }
//   POST /api/admin/publish/readback { id, version, status: 'published' | 'failed', failureCode? }
//        -> { item }
//
// Security/visibility boundaries:
//   - Every route requires injected authenticateOwnerAdmin(request, env) returning
//     { id, role: 'admin' } (or { owner: true, account: {...} }). No secret or
//     plaintext password is accepted/stored here.
//   - Approval inserts an immutable approval record plus one pending publish job
//     plus an immutable event in one D1 batch; it never writes
//     reviewed_attribute_patches/reviewed_overlay_clock/topology_features/R2
//     current.json/sealed source. The proposal row stays pending and version is
//     only CAS-bumped; the admin view maps it to approved_pending_publish.
//   - Readback published NEVER trusts browser-provided hashes/versions/URLs.
//     It requires injected verifyPublishedReadback({ job, proposal, env }) to
//     re-read the actual fixed bucket current version + expected after-image
//     using the existing root chain reader (or an equivalent trusted verifier).
//     Missing verifier fails 503; verifier false/old-current/wrong-after keeps
//     the job approved_pending_publish and never marks published.
//   - Admin responses expose concrete before/after values and evidence but
//     strip owner/reason/source; there is no public status route in this module.
//   - Failed jobs are terminal for visibility and can be retried by admin
//     approve with the current job version; every transition is versioned in
//     admin_publish_job_events. Effective version tables are never touched.

import {
  computePatchCollectionSha256,
  validatePublicationMetadata,
  validatePublicationSnapshotShape,
  verifyApprovedBaseAncestry,
} from './native-publication-binding.mjs';

const ADMIN_PATH = '/api/admin/publish';
const JOB_SCHEMA = 'ctamap.admin-publish-job.v1';
const LOCAL_ENTRY_REL = 'web-next/tools/ctamap_admin_publish.py';

function canonicalJobCommand(jobId, proposalId, version) {
  return `ctamap-admin-publish --schema ${JOB_SCHEMA} --job ${jobId} --proposal ${proposalId} --version ${version}`;
}

function localAgentCommand(jobId, proposalId, version) {
  // Browser/UI copyable command: fixed mainline script path + fixed flags and
  // env-var names only. No arbitrary paths, bucket names, endpoints, argv JSON,
  // or secrets are placed in the browser command. The short-lived job/version
  // credential is supplied separately through standard input
  // (--credential-stdin) and is never embedded in this fixed command text or
  // any URL.
  return `python -I -B "$CTAMAP_REPO_CHECKOUT/${LOCAL_ENTRY_REL}" --schema ${JOB_SCHEMA} --job ${jobId} --proposal ${proposalId} --version ${version} --export-origin "$CTAMAP_ADMIN_PUBLISH_ORIGIN" --credential-stdin --local-config "$CTAMAP_APPROVAL_LOCAL_CONFIG" --work-root "$CTAMAP_APPROVAL_WORK_ROOT" --repo "$CTAMAP_REPO_CHECKOUT" --bucket "$CTAMAP_R2_BUCKET" --endpoint-url "$CTAMAP_R2_ENDPOINT" --aws-cli-json "$CTAMAP_R2_AWS_CLI_JSON" --stage verify`;
}
const MAX_BODY = 65536;
const STATUSES = new Set(['pending', 'approved_pending_publish', 'published', 'failed', 'rejected']);
const QUERY_STATUSES = new Set(['all', ...STATUSES]);
const DECISIONS = new Set(['approve', 'reject']);
const HEX64 = /^[0-9a-f]{64}$/;
const SAFE_CODE = /^[A-Za-z0-9._:-]{1,64}$/;
const SAFE_REVISION = /^[A-Za-z0-9._:-]{0,80}$/;
const VALUE_CLIP = 20000;

class AdminPublishError extends Error {
  constructor(status, code, message) {
    super(message);
    this.name = 'AdminPublishError';
    this.status = status;
    this.code = code;
  }
}

const fail = (status, code, message) => { throw new AdminPublishError(status, code, message); };
const jsonResponse = (data, status = 200) => Response.json(data, {
  status,
  headers: { 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff' },
});
const isObject = (value) => value !== null && typeof value === 'object' && !Array.isArray(value);

function phaseReadOnlyActive(env) {
  // Mirror native-features/proposals phase activation. KEY-only also counts so
  // a misconfigured phase deployment fails closed instead of publishing to the
  // immutable preview root.
  const rawSha = typeof env?.NATIVE_FEATURES_PHASE_ROOT_SHA256 === 'string'
    ? env.NATIVE_FEATURES_PHASE_ROOT_SHA256.trim() : '';
  const rawKey = typeof env?.NATIVE_FEATURES_PHASE_ROOT_KEY === 'string'
    ? env.NATIVE_FEATURES_PHASE_ROOT_KEY.trim() : '';
  return rawSha !== '' || rawKey !== '';
}

function rejectPhaseReadOnly(env) {
  if (phaseReadOnlyActive(env)) {
    fail(409, 'phase_readonly', '当前阶段根为只读预览，禁止创建、签发或导出管理员发布任务');
  }
}

function normalizePath(pathname) {
  if (typeof pathname !== 'string') return '';
  return pathname.length > 1 ? pathname.replace(/\/+$/, '') : pathname;
}

function proposalId(value) {
  if (typeof value === 'number') {
    if (!Number.isSafeInteger(value) || value < 1) fail(400, 'invalid_request', '提案 ID 无效');
    return value;
  }
  if (typeof value === 'string' && /^[1-9][0-9]{0,15}$/.test(value.trim())) {
    const parsed = Number(value.trim());
    if (Number.isSafeInteger(parsed) && parsed >= 1) return parsed;
  }
  fail(400, 'invalid_request', '提案 ID 无效');
}

function nonNegativeVersion(value) {
  if (!Number.isSafeInteger(value) || value < 0 || value > Number.MAX_SAFE_INTEGER) {
    fail(400, 'invalid_request', '版本号无效');
  }
  return value;
}

async function readJsonBody(request) {
  const contentType = String(request.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase();
  if (contentType !== 'application/json') fail(415, 'invalid_request', '仅接受 application/json');
  const contentLength = request.headers.get('Content-Length');
  if (contentLength !== null && (!/^\d+$/.test(contentLength) || Number(contentLength) > MAX_BODY)) {
    fail(413, 'invalid_request', '请求体过大');
  }
  if (!request.body) fail(400, 'invalid_request', '请求体为空');
  const reader = request.body.getReader();
  const chunks = [];
  let size = 0;
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    size += value.length;
    if (size > MAX_BODY) { await reader.cancel(); fail(413, 'invalid_request', '请求体过大'); }
    chunks.push(value);
  }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.length; }
  let value;
  try { value = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)); }
  catch { fail(400, 'invalid_request', 'JSON 无效'); }
  if (!isObject(value)) fail(400, 'invalid_request', '请求体必须为 JSON 对象');
  return value;
}

function pickString(body, names, max = 256) {
  for (const name of names) {
    if (Object.prototype.hasOwnProperty.call(body, name)) {
      const value = body[name];
      if (typeof value !== 'string') return null;
      const text = value.trim();
      if (!text || text.length > max || /[\x00-\x1f\x7f]/.test(text)) return null;
      return text;
    }
  }
  return '';
}

function safeCode(value, fallback) {
  return typeof value === 'string' && /^[A-Za-z0-9._:-]{1,64}$/.test(value) ? value : fallback;
}

function authMessage(status, code) {
  if (status === 401) return '请先登录管理员账号';
  if (status === 429) return '操作过于频繁，请稍候再试';
  if (status >= 500) return '认证服务暂不可用';
  if (code === 'owner_admin_elevation_required') return '需要后台密码验证';
  return '当前账号无权使用管理后台';
}

function adaptOwnerAdminResult(result) {
  if (!result || typeof result !== 'object') {
    return { ok: false, status: 401, code: 'login_required', message: '请先登录管理员账号' };
  }
  if (result.ok === false) {
    const status = Number(result.status);
    const safeStatus = [401, 403, 429, 503].includes(status) ? status : 503;
    const fallbackCode = safeStatus === 401 ? 'login_required'
      : safeStatus === 403 ? 'owner_only'
      : safeStatus === 429 ? 'rate_limited' : 'service_unavailable';
    const code = safeCode(result.code, fallbackCode);
    return { ok: false, status: safeStatus, code, message: authMessage(safeStatus, code) };
  }
  if (result.ok === true) {
    // Narrow trusted 815 ABI: {ok:true, accountId, provider:'github', ...}.
    // Only a verified GitHub account identity is adapted into an owner admin;
    // no display name/login field is ever trusted.
    if (result.provider !== 'github'
      || typeof result.accountId !== 'string'
      || !result.accountId.startsWith('github:')
      || result.accountId.length > 512) {
      return { ok: false, status: 503, code: 'service_unavailable', message: '管理员认证返回无效' };
    }
    return { ok: true, id: result.accountId, role: 'admin' };
  }
  return { ok: false, status: 503, code: 'service_unavailable', message: '管理员认证返回无效' };
}

async function requireOwnerAdmin(authenticateOwnerAdmin, request, env) {
  if (typeof authenticateOwnerAdmin !== 'function') {
    fail(503, 'service_unavailable', '管理员认证暂不可用');
  }
  let raw;
  try {
    raw = await authenticateOwnerAdmin(request, env);
  } catch (error) {
    const status = Number(error?.status);
    const safeStatus = [401, 403, 429, 503].includes(status) ? status : 503;
    const fallbackCode = safeStatus === 401 ? 'login_required'
      : safeStatus === 403 ? 'owner_only'
      : safeStatus === 429 ? 'rate_limited' : 'service_unavailable';
    const code = safeCode(error?.code, fallbackCode);
    fail(safeStatus, code, authMessage(safeStatus, code));
  }
  const adapted = adaptOwnerAdminResult(raw);
  if (!adapted.ok) fail(adapted.status, adapted.code, adapted.message);
  return { id: adapted.id, role: adapted.role };
}

function parseVerification(text) {
  if (typeof text !== 'string' || !text) return null;
  try {
    const value = JSON.parse(text);
    return isObject(value) ? value : null;
  } catch {
    return null;
  }
}

function safeValue(value) {
  if (typeof value !== 'string') return value ?? null;
  return value.length > VALUE_CLIP ? value.slice(0, VALUE_CLIP) : value;
}

function makeItem(row) {
  const hasJob = typeof row.job_id === 'string' && row.job_id.length > 0;
  const status = hasJob ? String(row.job_status) : String(row.proposal_status);
  const version = Number.isSafeInteger(Number(hasJob ? row.job_version : row.proposal_version))
    ? Number(hasJob ? row.job_version : row.proposal_version) : 0;
  const updatedAt = hasJob
    ? String(row.job_updated_at || row.job_created_at || '')
    : String(row.reviewed_at || row.created_at || '');
  const command = hasJob && typeof row.command_text === 'string' && row.command_text
    ? {
        text: localAgentCommand(row.job_id, row.id, version),
        serverText: row.command_text,
        proposalId: row.id,
        version,
      }
    : null;
  const verification = parseVerification(row.verification_json);
  const isTopology = row.item_kind === 'topology_proposal';
  let oldValue = row.old_value;
  let newValue = row.new_value;
  if (isTopology && typeof row.changes === 'string') {
    try {
      const changes = JSON.parse(row.changes);
      if (Array.isArray(changes)) {
        oldValue = JSON.stringify(changes.map((c) => ({ id: c?.id, before: c?.before ?? null })));
        newValue = JSON.stringify(changes.map((c) => ({ id: c?.id, after: c?.after ?? null })));
      }
    } catch { /* projection stays null */ }
  }
  const fieldName = isTopology ? 'geometry' : String(row.field || '');
  const baselineValid = typeof row.baseline_ref === 'string' && row.baseline_ref.length > 0;
  const validationOk = status === 'failed' ? false : baselineValid;
  const validationChecks = [{
    name: isTopology ? '拓扑底图锁基线' : '基线引用校验',
    ok: baselineValid,
    message: baselineValid
      ? (isTopology ? '提案已绑定拓扑底图锁哈希' : '提案已绑定原始精度基线摘要')
      : '缺少有效基线，不能批准',
  }];
  const verificationOut = verification || null;
  const reviewDetails = {
    field: fieldName,
    oldValue: safeValue(oldValue),
    newValue: safeValue(newValue),
    reason: typeof row.reason === 'string' ? row.reason.slice(0, 1000) : '',
    source: typeof row.source === 'string' ? row.source.slice(0, 400) : '',
  };
  return {
    id: isTopology ? `topology:${row.id}` : row.id,
    kind: isTopology ? 'topology_proposal' : 'web_proposal',
    version,
    status,
    statusRaw: status,
    year: row.year,
    level: row.level,
    province: row.province,
    title: String(row.feature_id || ''),
    summary: fieldName,
    before: reviewDetails.oldValue,
    after: reviewDetails.newValue,
    beforeTruncated: typeof oldValue === 'string' && oldValue.length > VALUE_CLIP,
    afterTruncated: typeof newValue === 'string' && newValue.length > VALUE_CLIP,
    details: reviewDetails,
    reviewDetail: reviewDetails,
    updatedAt,
    validation: {
      ok: validationOk,
      message: validationOk ? '服务端基线校验通过' : '缺少有效基线或状态不一致',
      checks: validationChecks,
    },
    command,
    verification: verificationOut,
    evidence: verificationOut,
  };
}

const WEB_ITEM_SELECT = `SELECT
    'web_proposal' AS item_kind, p.id, p.year, p.level, p.province, p.feature_id, p.field,
    p.old_value, p.new_value, p.reason, p.source, NULL AS changes,
    b.base_ref AS baseline_ref,
    p.created_at, p.reviewed_at, p.status AS proposal_status, p.version AS proposal_version,
    j.job_id, j.status AS job_status, j.version AS job_version,
    j.command_text, j.created_at AS job_created_at, j.updated_at AS job_updated_at,
    j.verification_json
  FROM web_proposals p
  LEFT JOIN web_proposal_baselines b ON b.proposal_id = p.id
  LEFT JOIN admin_publish_jobs j ON j.proposal_kind = 'web_proposal' AND j.proposal_id = p.id`;

const TOPO_ITEM_SELECT = `SELECT
    'topology_proposal' AS item_kind, p.id, p.year, p.level, p.province,
    CAST(json_extract(p.changes, '$[0].id') AS TEXT) AS feature_id,
    'geometry' AS field, NULL AS old_value, NULL AS new_value, p.reason, p.source, p.changes,
    l.base_hash AS baseline_ref,
    p.created_at, NULL AS reviewed_at, p.status AS proposal_status, p.version AS proposal_version,
    j.job_id, j.status AS job_status, j.version AS job_version,
    j.command_text, j.created_at AS job_created_at, j.updated_at AS job_updated_at,
    j.verification_json
  FROM topology_proposals p
  LEFT JOIN topology_base_locks l ON l.year = p.year AND l.level = p.level AND l.province = p.province
  LEFT JOIN admin_publish_jobs j ON j.proposal_kind = 'topology_proposal' AND j.proposal_id = p.id`;

function parseItemId(value) {
  if (typeof value === 'number') {
    if (!Number.isSafeInteger(value) || value < 1) fail(400, 'invalid_request', '提案 ID 无效');
    return { kind: 'web_proposal', id: value };
  }
  if (typeof value === 'string') {
    const text = value.trim();
    const prefixed = /^(web|topology):([1-9][0-9]{0,15})$/.exec(text);
    if (prefixed) {
      const id = Number(prefixed[2]);
      if (Number.isSafeInteger(id) && id >= 1) {
        return { kind: prefixed[1] === 'topology' ? 'topology_proposal' : 'web_proposal', id };
      }
    }
    if (/^[1-9][0-9]{0,15}$/.test(text)) {
      const id = Number(text);
      if (Number.isSafeInteger(id) && id >= 1) return { kind: 'web_proposal', id };
    }
  }
  fail(400, 'invalid_request', '提案 ID 无效');
}

async function readItem(db, kind, id) {
  const select = kind === 'topology_proposal' ? TOPO_ITEM_SELECT : WEB_ITEM_SELECT;
  const row = await db.prepare(`${select}
    WHERE p.id = ? AND (p.status IN ('pending', 'rejected') OR j.job_id IS NOT NULL)
    LIMIT 1`).bind(id).first();
  return row ? makeItem(row) : null;
}

async function listItems(db, status) {
  const webRows = await db.prepare(`${WEB_ITEM_SELECT}
    WHERE p.status IN ('pending', 'rejected') OR j.job_id IS NOT NULL
    ORDER BY p.id DESC LIMIT 1000`).bind().all();
  const topoRows = await db.prepare(`${TOPO_ITEM_SELECT}
    WHERE p.status IN ('pending', 'rejected') OR j.job_id IS NOT NULL
    ORDER BY p.id DESC LIMIT 1000`).bind().all();
  const all = [
    ...(Array.isArray(webRows?.results) ? webRows.results.map(makeItem) : []),
    ...(Array.isArray(topoRows?.results) ? topoRows.results.map(makeItem) : []),
  ];
  if (status === 'all') return all;
  return all.filter((item) => item.status === status);
}

function batchChanges(results) {
  return Array.isArray(results)
    ? results.map((entry) => Array.isArray(entry?.results) ? entry.results.length : 0)
    : [];
}

const BASELINE_FIELDS = ['featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind'];

function baselineProjection(feature) {
  const props = isObject(feature?.properties) ? feature.properties : {};
  const projected = {};
  for (const field of BASELINE_FIELDS) {
    if (Object.prototype.hasOwnProperty.call(props, field) && props[field] !== undefined) {
      projected[field] = props[field];
    }
  }
  return {
    type: 'Feature',
    featureId: String(props.featureId ?? feature?.id ?? ''),
    properties: projected,
  };
}

async function featureBaselineHashLocal(feature) {
  return sha256HexText(canonicalStable({ ...baselineProjection(feature), geometry: feature?.geometry ?? null }));
}

async function featureIdentityHashLocal(feature) {
  return sha256HexText(canonicalStable(baselineProjection(feature)));
}

// Resolve the canonical base root pinned by the immutable read-only root
// manifest/entries. New baselines store this canonical base root directly.
// Already-existing legitimate baseline/approval rows that stored the old
// composite public rootVersion are normalized only when their exact
// updates:<baseActiveVersion>:<base pins> hash matches; anything else fails
// closed instead of exporting a wrong base.version to the local CLI.
async function resolveCanonicalBaseRootVersion(env, row) {
  const storedRoot = typeof row?.base_root_version === 'string' ? row.base_root_version : '';
  const storedActive = typeof row?.base_active_version === 'string' ? row.base_active_version : '';
  if (!HEX64.test(storedRoot) || !HEX64.test(storedActive)) return null;
  let mod;
  try { mod = await import('./native-features.mjs'); } catch { return null; }
  if (!mod || typeof mod.loadNativeRootContract !== 'function') return null;
  let contract;
  try { contract = await mod.loadNativeRootContract(env, { includePins: true }); } catch { return null; }
  if (!isObject(contract)) return null;
  const rootIndexSha = contract.rootIndexSha256;
  const manifestSha = contract.manifestSha256 ?? null;
  if (typeof rootIndexSha !== 'string' || !HEX64.test(rootIndexSha)) return null;
  if (manifestSha !== null && (typeof manifestSha !== 'string' || !HEX64.test(manifestSha))) return null;
  const baseText = manifestSha !== null
    ? `manifest:${manifestSha}:root:${rootIndexSha}`
    : `root:${rootIndexSha}`;
  const canonical = await sha256HexText(baseText);
  if (storedRoot === canonical) return canonical;
  const legacyComposite = await sha256HexText(`updates:${storedActive}:${baseText}`);
  return storedRoot === legacyComposite ? canonical : null;
}

async function defaultResolveNativeBaseline({ env, proposal, topologyBaseHash = null }) {
  let mod;
  try { mod = await import('./native-features.mjs'); } catch { fail(503, 'service_unavailable', '原生基线读取暂不可用'); }
  if (!mod || typeof mod.lookupNativeFeatureForProposal !== 'function') {
    fail(503, 'service_unavailable', '原生基线读取暂不可用');
  }
  const ids = Array.isArray(proposal?.featureIds) && proposal.featureIds.length
    ? proposal.featureIds.map((id) => String(id))
    : [String(proposal?.featureId ?? '')];
  if (!ids.length || ids.some((id) => !id) || new Set(ids).size !== ids.length) {
    fail(409, 'baseline_conflict', '原生基线目标无效，无法批准');
  }
  if (ids.length > 512) fail(409, 'unsupported_scope', '拓扑批次目标过多，请分批提交');
  let rootVersion = '';
  let baseRootVersion = '';
  let activeVersion = '';
  const features = [];
  for (const featureId of ids) {
    let result;
    try {
      result = await mod.lookupNativeFeatureForProposal(env, proposal.year, proposal.level, proposal.province, featureId);
    } catch { fail(409, 'baseline_conflict', '当前原生基线不可用或已变化，无法批准'); }
    if (!result || !result.feature) fail(409, 'baseline_conflict', '当前原生基线不存在或已变化，无法批准');
    if (typeof result.rootVersion !== 'string' || !HEX64.test(result.rootVersion)) {
      fail(503, 'service_unavailable', '原生根版本无效');
    }
    const idBaseRoot = typeof result.baseRootVersion === 'string' && HEX64.test(result.baseRootVersion)
      ? result.baseRootVersion
      : (typeof result.parentVersion === 'string' && HEX64.test(result.parentVersion)
        ? result.parentVersion : result.rootVersion);
    const idActive = typeof result.activeVersion === 'string' && HEX64.test(result.activeVersion)
      ? result.activeVersion : idBaseRoot;
    if (!rootVersion) {
      rootVersion = result.rootVersion;
      baseRootVersion = idBaseRoot;
      activeVersion = idActive;
    } else if (rootVersion !== result.rootVersion
      || baseRootVersion !== idBaseRoot || activeVersion !== idActive) {
      fail(409, 'baseline_conflict', '批次目标原生基线版本不一致，无法批准');
    }
    features.push({
      feature_id: featureId,
      baseline_ref: await featureBaselineHashLocal(result.feature),
      identity_ref: await featureIdentityHashLocal(result.feature),
    });
  }
  const baseRef = features.length === 1
    ? features[0].baseline_ref
    : await sha256HexText(canonicalStable(features.map((f) => ({ feature_id: f.feature_id, baseline_ref: f.baseline_ref }))));
  const baseIdentityRef = features.length === 1
    ? features[0].identity_ref
    : await sha256HexText(canonicalStable(features.map((f) => ({ feature_id: f.feature_id, identity_ref: f.identity_ref }))));
  return {
    rootVersion,
    baseRootVersion,
    activeVersion,
    baseRef,
    baseIdentityRef,
    topologyBaseHash: topologyBaseHash || null,
    features,
  };
}

function validateTopologyScope({ changes, scope, year, level, province }) {
  if (!Array.isArray(changes) || !changes.length) fail(409, 'unsupported_scope', '拓扑提案变更格式无效');
  if (changes.length > 512) fail(409, 'unsupported_scope', '拓扑批次目标过多，请分批提交');
  for (const change of changes) {
    if (!isObject(change)) fail(409, 'unsupported_scope', '拓扑提案变更格式无效');
    if (typeof change.id !== 'string' || !change.id.trim() || change.id.length > 256) {
      fail(409, 'unsupported_scope', '拓扑变更目标无效');
    }
    const rawAfter = change.after;
    const after = isObject(rawAfter) && isObject(rawAfter.feature) ? rawAfter.feature : rawAfter;
    if (!isObject(after)) fail(409, 'scope_mismatch', '拓扑变更缺少目标要素后像');
    const props = isObject(after.properties) ? after.properties : null;
    if (!props) fail(409, 'scope_mismatch', '拓扑变更后像缺少要素属性，无法绑定范围');
    for (const field of BASELINE_FIELDS) {
      if (!Object.prototype.hasOwnProperty.call(props, field) || props[field] === null || props[field] === undefined || typeof props[field] === 'object') {
        fail(409, 'scope_mismatch', `拓扑变更后像缺少字段 ${field}`);
      }
    }
    if (String(props.featureId) !== String(change.id)) {
      fail(409, 'scope_mismatch', '拓扑变更后像 featureId 与目标不一致');
    }
    if (Number(props.year) !== Number(year)) {
      fail(409, 'scope_mismatch', '拓扑变更后像年份与任务范围不一致');
    }
    if (String(props.level) !== String(level)) {
      fail(409, 'scope_mismatch', '拓扑变更后像级别与任务范围不一致');
    }
    if (province && String(province) !== 'all' && String(props.provinceCode) !== String(province)) {
      fail(409, 'scope_mismatch', '拓扑变更后像省份与任务范围不一致');
    }
    if (typeof props.name !== 'string' || !props.name.trim() || props.name.length > 120) {
      fail(409, 'scope_mismatch', '拓扑变更后像名称无效');
    }
    if (typeof props.code !== 'string' || !props.code.trim() || props.code.length > 64) {
      fail(409, 'scope_mismatch', '拓扑变更后像代码无效');
    }
    if (after.geometry !== null && after.geometry !== undefined) {
      if (!isObject(after.geometry) || !['Polygon', 'MultiPolygon'].includes(after.geometry.type) || !Array.isArray(after.geometry.coordinates)) {
        fail(409, 'scope_mismatch', '拓扑变更后像几何格式无效');
      }
    }
    if (isObject(scope) && scope.province && String(scope.province) !== 'all'
      && (scope.level && String(scope.level) === String(level)) && (scope.year && Number(scope.year) === Number(year))
      && String(scope.province) !== String(province)) {
      fail(409, 'scope_mismatch', '拓扑变更范围与任务范围不一致');
    }
  }
}

function validateTopologyBatchMetadata({ changes, neighborsRaw, oldNeighborsRaw, year, level, province, neighborsOptional = false }) {
  validateTopologyScope({ changes, year, level, province, scope: { year, level, province } });
  const ids = changes.map((c) => String(c.id));
  if (new Set(ids).size !== ids.length) fail(409, 'unsupported_scope', '拓扑批次包含重复目标');
  let neighbors = null;
  let oldNeighbors = null;
  if (neighborsRaw !== undefined && neighborsRaw !== null) {
    try { neighbors = typeof neighborsRaw === 'string' ? JSON.parse(neighborsRaw) : neighborsRaw; }
    catch { fail(409, 'neighbors_invalid', '拓扑邻接关系无效'); }
    if (!isObject(neighbors)) fail(409, 'neighbors_invalid', '拓扑邻接关系无效');
  }
  if (oldNeighborsRaw !== undefined && oldNeighborsRaw !== null) {
    try { oldNeighbors = typeof oldNeighborsRaw === 'string' ? JSON.parse(oldNeighborsRaw) : oldNeighborsRaw; }
    catch { fail(409, 'neighbors_invalid', '旧拓扑邻接关系无效'); }
    if (!isObject(oldNeighbors)) fail(409, 'neighbors_invalid', '旧拓扑邻接关系无效');
  }
  const isEmptyObj = (obj) => !obj || Object.keys(obj).length === 0;
  if (changes.length > 1 || !isEmptyObj(neighbors)) {
    if (!neighbors || isEmptyObj(neighbors)) {
      if (changes.length > 1) fail(409, 'neighbors_invalid', '多要素拓扑批次缺少完整邻接关系');
    } else {
      const keys = Object.keys(neighbors);
      if (keys.some((id) => !ids.includes(id))) fail(409, 'neighbors_invalid', '拓扑邻接关系包含未变更目标');
      if (keys.length !== ids.length) fail(409, 'neighbors_invalid', '拓扑邻接关系未覆盖全部变更目标');
      const oldNeighborIds = new Set();
      if (oldNeighbors) {
        for (const vals of Object.values(oldNeighbors)) {
          if (Array.isArray(vals)) for (const n of vals) if (typeof n === 'string' && n) oldNeighborIds.add(n);
        }
      }
      for (const id of ids) {
        const arr = neighbors[id];
        if (!Array.isArray(arr) || new Set(arr).size !== arr.length) fail(409, 'neighbors_invalid', '拓扑邻接列表无效');
        for (const n of arr) {
          if (typeof n !== 'string' || !n || n.length > 256 || n === id) fail(409, 'neighbors_invalid', '拓扑邻接列表无效');
          if (!ids.includes(n) && !oldNeighborIds.has(n)) fail(409, 'neighbors_invalid', '拓扑邻接关系引用未知要素');
        }
      }
    }
  }
  if (oldNeighbors && !isEmptyObj(oldNeighbors)) {
    for (const [id, arr] of Object.entries(oldNeighbors)) {
      if (!ids.includes(id)) fail(409, 'neighbors_invalid', '旧邻接关系包含未变更目标');
      if (!Array.isArray(arr) || new Set(arr).size !== arr.length || arr.some((n) => typeof n !== 'string' || !n || n === id)) {
        fail(409, 'neighbors_invalid', '旧邻接关系无效');
      }
    }
  }
  return { ids, neighbors, oldNeighbors };
}

function parseBaseFeaturesJson(raw, ids) {
  if (raw === undefined || raw === null || raw === '') return null;
  let value;
  try { value = typeof raw === 'string' ? JSON.parse(raw) : raw; } catch { fail(409, 'baseline_invalid', '拓扑基线特征记录无效'); }
  if (!Array.isArray(value) || value.length !== ids.length) fail(409, 'baseline_invalid', '拓扑基线特征数量与目标不一致');
  const byId = new Map();
  for (const item of value) {
    if (!isObject(item) || typeof item.feature_id !== 'string'
      || typeof item.baseline_ref !== 'string' || !HEX64.test(item.baseline_ref)
      || typeof item.identity_ref !== 'string' || !HEX64.test(item.identity_ref)) {
      fail(409, 'baseline_invalid', '拓扑基线特征记录无效');
    }
    if (!ids.includes(item.feature_id) || byId.has(item.feature_id)) fail(409, 'baseline_invalid', '拓扑基线特征目标不一致');
    byId.set(item.feature_id, { feature_id: item.feature_id, baseline_ref: item.baseline_ref, identity_ref: item.identity_ref });
  }
  return ids.map((id) => byId.get(id));
}

function tableForKind(kind) {
  return kind === 'topology_proposal' ? 'topology_proposals' : 'web_proposals';
}

function itemKey(kind, id) {
  return kind === 'topology_proposal' ? `topology:${id}` : id;
}

function requireSameOriginWrite(request, env) {
  const expected = typeof env?.AUTH_ORIGIN === 'string' && env.AUTH_ORIGIN.trim()
    ? env.AUTH_ORIGIN.trim()
    : (typeof env?.PUBLIC_ORIGIN === 'string' ? env.PUBLIC_ORIGIN.trim() : '');
  let parsed;
  try { parsed = new URL(expected); } catch { fail(503, 'service_unavailable', '服务来源未配置'); }
  if (parsed.protocol !== 'https:' || parsed.origin !== expected) fail(503, 'service_unavailable', '服务来源配置无效');
  let requestOrigin;
  try { requestOrigin = new URL(request.url).origin; } catch { fail(400, 'invalid_request', '请求无效'); }
  if (requestOrigin !== expected) fail(403, 'invalid_origin', '请求来源无效');
  if (request.headers.get('Origin') !== expected) fail(403, 'invalid_origin', '请求来源无效');
  const referer = request.headers.get('Referer');
  if (referer) {
    try { if (new URL(referer).origin !== expected) fail(403, 'invalid_origin', '请求来源无效'); }
    catch (error) { if (error instanceof AdminPublishError) throw error; fail(403, 'invalid_origin', '请求来源无效'); }
  }
  const site = (request.headers.get('Sec-Fetch-Site') || '').toLowerCase();
  if (site === 'cross-site' || site === 'same-site') fail(403, 'invalid_origin', '请求来源无效');
}

function trustedOriginForEnv(env) {
  const expected = typeof env?.AUTH_ORIGIN === 'string' && env.AUTH_ORIGIN.trim()
    ? env.AUTH_ORIGIN.trim()
    : (typeof env?.PUBLIC_ORIGIN === 'string' ? env.PUBLIC_ORIGIN.trim() : '');
  let parsed;
  try { parsed = new URL(expected); } catch { fail(503, 'service_unavailable', '服务来源未配置'); }
  if (parsed.protocol !== 'https:' || parsed.origin !== expected) fail(503, 'service_unavailable', '服务来源配置无效');
  return expected;
}

function requireProgrammaticRequestSafe(request, env) {
  const expected = trustedOriginForEnv(env);
  let requestOrigin;
  try { requestOrigin = new URL(request.url).origin; } catch { fail(400, 'invalid_request', '请求无效'); }
  if (requestOrigin !== expected) fail(403, 'invalid_origin', '请求来源无效');
  const origin = request.headers.get('Origin');
  if (origin !== null && origin !== expected) fail(403, 'invalid_origin', '请求来源无效');
  const referer = request.headers.get('Referer');
  if (referer) {
    try { if (new URL(referer).origin !== expected) fail(403, 'invalid_origin', '请求来源无效'); }
    catch (error) { if (error instanceof AdminPublishError) throw error; fail(403, 'invalid_origin', '请求来源无效'); }
  }
  const site = (request.headers.get('Sec-Fetch-Site') || '').toLowerCase();
  if (site === 'cross-site' || site === 'same-site') fail(403, 'invalid_origin', '请求来源无效');
}

function base64UrlFromBytes(bytes) {
  let binary = '';
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/g, '');
}

function randomCredentialToken(byteLength = 32) {
  const bytes = new Uint8Array(byteLength);
  crypto.getRandomValues(bytes);
  return base64UrlFromBytes(bytes);
}


function credentialTtlSeconds(env) {
  const raw = Number.parseInt(String(env?.ADMIN_PUBLISH_CREDENTIAL_TTL_SECONDS ?? ''), 10);
  if (!Number.isFinite(raw)) return 600;
  return Math.min(900, Math.max(60, raw));
}

function validateWebProposalTarget(proposal, approval) {
  if (!isObject(proposal) || !isObject(approval)) fail(409, 'scope_mismatch', '提案批准信息不完整');
  if (String(approval.proposal_kind || 'web_proposal') !== 'web_proposal') fail(409, 'scope_mismatch', '批准类型不匹配');
  if (String(proposal.feature_id) !== String(approval.feature_id)) fail(409, 'scope_mismatch', '提案目标与批准范围不一致');
  if (Number(proposal.year) !== Number(approval.scope_year)
    || String(proposal.level) !== String(approval.scope_level)
    || String(proposal.province) !== String(approval.scope_province)) {
    fail(409, 'scope_mismatch', '提案范围与批准范围不一致');
  }
  if (String(proposal.field) !== String(approval.field)) fail(409, 'scope_mismatch', '提案字段与批准字段不一致');
  if (!['name', 'code', 'geometry'].includes(proposal.field)) fail(409, 'scope_mismatch', '提案字段不受支持');
  const value = proposal.new_value;
  if (typeof value !== 'string' || !value.length) fail(409, 'scope_mismatch', '提案目标值无效');
  if (proposal.field === 'name' && value.length > 120) fail(409, 'scope_mismatch', '名称长度超限');
  if (proposal.field === 'code' && value.length > 64) fail(409, 'scope_mismatch', '代码长度超限');
  if (proposal.field === 'geometry') {
    let geometry;
    try { geometry = JSON.parse(value); } catch { fail(409, 'scope_mismatch', '几何 GeoJSON 无效'); }
    if (!isObject(geometry) || !['Polygon', 'MultiPolygon'].includes(geometry.type) || !Array.isArray(geometry.coordinates)) {
      fail(409, 'scope_mismatch', '几何类型或坐标无效');
    }
  }
}

function requireApprovalBaseline(approval) {
  if (typeof approval.base_ref !== 'string' || !HEX64.test(approval.base_ref)
    || typeof approval.base_identity_ref !== 'string' || !HEX64.test(approval.base_identity_ref)
    || typeof approval.base_root_version !== 'string' || !HEX64.test(approval.base_root_version)
    || typeof approval.base_active_version !== 'string' || !HEX64.test(approval.base_active_version)) {
    fail(409, 'baseline_invalid', '批准记录缺少有效原生基线版本，无法签发发布凭据');
  }
  if (String(approval.proposal_kind) === 'topology_proposal' && approval.topology_base_hash) {
    if (approval.base_ref === approval.topology_base_hash
      || approval.base_root_version === approval.topology_base_hash
      || approval.base_active_version === approval.topology_base_hash) {
      fail(409, 'baseline_conflict', '拓扑集合摘要不得作为原生版本链基线');
    }
  }
}

async function loadApprovedProposal(db, kind, id, approval, proposalVersion) {
  if (kind === 'web_proposal') {
    const proposal = await db.prepare(`SELECT id, owner, year, level, province, feature_id, field,
        old_value, new_value, status, version FROM web_proposals WHERE id = ?`).bind(id).first();
    if (!proposal) fail(409, 'credential_stale', '提案不存在');
    if (proposal.status !== 'pending' || Number(proposal.version) !== Number(proposalVersion) + 1) {
      fail(409, 'credential_stale', '提案状态或版本已变化，请重新审批');
    }
    validateWebProposalTarget(proposal, approval);
    return proposal;
  }
  if (kind === 'topology_proposal') {
    const proposal = await db.prepare(`SELECT id, owner, year, level, province, changes, neighbors, old_neighbors, status, version
        FROM topology_proposals WHERE id = ?`).bind(id).first();
    if (!proposal) fail(409, 'credential_stale', '提案不存在');
    if (proposal.status !== 'pending' || Number(proposal.version) !== Number(proposalVersion) + 1) {
      fail(409, 'credential_stale', '提案状态或版本已变化，请重新审批');
    }
    let changes;
    try { changes = JSON.parse(proposal.changes); } catch { changes = null; }
    if (!Array.isArray(changes) || !changes.length || !isObject(changes[0])) {
      fail(409, 'unsupported_scope', '拓扑提案变更格式无效');
    }
    if (Number(proposal.year) !== Number(approval.scope_year)
      || String(proposal.level) !== String(approval.scope_level)
      || String(proposal.province) !== String(approval.scope_province)) {
      fail(409, 'scope_mismatch', '提案范围与批准范围不一致');
    }
    const meta = validateTopologyBatchMetadata({
      changes, neighborsRaw: proposal.neighbors, oldNeighborsRaw: proposal.old_neighbors,
      year: proposal.year, level: proposal.level, province: proposal.province,
    });
    if (String(meta.ids[0]) !== String(approval.feature_id)) {
      fail(409, 'scope_mismatch', '拓扑变更目标与批准记录不一致');
    }
    const baseFeatures = parseBaseFeaturesJson(approval.base_features_json, meta.ids);
    if (meta.ids.length > 1 && !baseFeatures) fail(409, 'baseline_invalid', '多要素拓扑批次缺少逐目标基线');
    proposal.targetIds = meta.ids;
    return proposal;
  }
  fail(409, 'credential_binding', '发布凭据类型无效');
}

async function authenticateJobCredential(db, request, env) {
  const header = String(request.headers.get('Authorization') || '').trim();
  const match = /^Bearer\s+([A-Za-z0-9_-]{32,128})$/.exec(header);
  if (!match) fail(401, 'invalid_credential', '发布凭据格式无效');
  const rawToken = match[1];
  const tokenHash = await sha256HexText(rawToken);
  let row;
  try {
    row = await db.prepare(`SELECT credential_id, job_id, proposal_id, proposal_kind, job_version,
        token_hash, issued_to, origin, issued_at, expires_at, revoked_at, use_count
      FROM admin_publish_credentials WHERE token_hash = ?`).bind(tokenHash).first();
  } catch { fail(503, 'service_unavailable', '发布凭据存储暂不可用'); }
  if (!row || row.token_hash !== tokenHash) fail(401, 'invalid_credential', '发布凭据无效');
  if (row.revoked_at) fail(401, 'credential_revoked', '发布凭据已失效');
  const expiresMs = Date.parse(row.expires_at);
  if (!Number.isFinite(expiresMs) || expiresMs <= Date.now()) fail(401, 'credential_expired', '发布凭据已过期');
  const expectedOrigin = trustedOriginForEnv(env);
  if (row.origin !== expectedOrigin) fail(409, 'credential_origin', '发布凭据来源与当前服务来源不一致');
  const kind = row.proposal_kind;
  const id = Number(row.proposal_id);
  const job = await db.prepare(`SELECT job_id, proposal_kind, proposal_id, status, version
      FROM admin_publish_jobs WHERE job_id = ?`).bind(row.job_id).first();
  if (!job || job.proposal_kind !== kind || Number(job.proposal_id) !== id) {
    fail(409, 'credential_binding', '发布凭据与任务不一致');
  }
  if (job.status !== 'approved_pending_publish' || Number(job.version) !== Number(row.job_version)) {
    fail(409, 'credential_stale', '任务状态或版本已变化，发布凭据失效');
  }
  const approval = await db.prepare(`SELECT job_id, proposal_id, proposal_version, proposal_kind, decision,
      scope_year, scope_level, scope_province, field, feature_id, base_ref, base_identity_ref,
      base_root_version, base_active_version, topology_base_hash, base_features_json
    FROM admin_publish_approvals WHERE job_id = ?`).bind(row.job_id).first();
  if (!approval || approval.decision !== 'approved' || approval.proposal_kind !== kind
    || Number(approval.proposal_id) !== id) {
    fail(409, 'credential_stale', '当前批准记录已变化');
  }
  requireApprovalBaseline(approval);
  const proposal = await loadApprovedProposal(db, kind, id, approval, approval.proposal_version);
  return { row, job, approval, proposal, rawToken, actorId: row.issued_to };
}

async function issueCredential(request, env, db, account) {
  rejectPhaseReadOnly(env);
  const body = await readJsonBody(request);
  const keys = Object.keys(body);
  if (keys.length !== 2 || !keys.includes('id') || !keys.includes('version')) {
    fail(400, 'invalid_request', '请求字段不完整或包含不支持的字段');
  }
  const parsed = parseItemId(body.id);
  const version = nonNegativeVersion(body.version);
  if (version < 1) fail(400, 'invalid_request', '版本号无效');
  const kind = parsed.kind;
  const id = parsed.id;
  const job = await db.prepare(`SELECT job_id, proposal_kind, proposal_id, status, version
      FROM admin_publish_jobs WHERE proposal_kind = ? AND proposal_id = ?`).bind(kind, id).first();
  if (!job) fail(404, 'not_found', '待发布任务不存在');
  if (job.status !== 'approved_pending_publish' || Number(job.version) !== version) {
    fail(409, 'conflict', '待发布任务状态或版本已发生变化，请刷新最新状态后再试');
  }
  const approval = await db.prepare(`SELECT job_id, proposal_id, proposal_version, proposal_kind, decision,
      scope_year, scope_level, scope_province, field, feature_id, base_ref, base_identity_ref,
      base_root_version, base_active_version, topology_base_hash, base_features_json
    FROM admin_publish_approvals WHERE job_id = ?`).bind(job.job_id).first();
  if (!approval || approval.decision !== 'approved' || approval.proposal_kind !== kind
    || Number(approval.proposal_id) !== id) {
    fail(409, 'conflict', '当前批准记录不存在或已变化');
  }
  requireApprovalBaseline(approval);
  if (!(await resolveCanonicalBaseRootVersion(env, approval))) {
    fail(409, 'baseline_invalid', '批准记录基线版本无法按当前只读根链验证');
  }
  await loadApprovedProposal(db, kind, id, approval, approval.proposal_version);
  const origin = trustedOriginForEnv(env);
  const ttlSeconds = credentialTtlSeconds(env);
  const nowMs = Date.now();
  const now = new Date(nowMs).toISOString();
  const expiresAt = new Date(nowMs + ttlSeconds * 1000).toISOString();
  const rawToken = `ctap1_${randomCredentialToken(32)}`;
  const tokenHash = await sha256HexText(rawToken);
  const credentialId = `cred_${randomCredentialToken(12)}`;
  let results;
  try {
    results = await db.batch([
      db.prepare(`UPDATE admin_publish_credentials SET revoked_at = ?
        WHERE job_id = ? AND job_version = ? AND revoked_at IS NULL`).bind(now, job.job_id, version),
      db.prepare(`INSERT INTO admin_publish_credentials(
          credential_id, job_id, proposal_id, proposal_kind, job_version, token_hash,
          issued_to, origin, issued_at, expires_at, revoked_at, use_count
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0)`).bind(
        credentialId, job.job_id, id, kind, version, tokenHash, account.id, origin, now, expiresAt,
      ),
    ]);
  } catch { fail(503, 'service_unavailable', '发布凭据签发暂不可用'); }
  if (Array.isArray(results) && results.some((entry) => entry && entry.success === false)) {
    fail(503, 'service_unavailable', '发布凭据签发未完成');
  }
  return jsonResponse({
    ok: true,
    credential: {
      schema: 'ctamap.admin-publish-credential.v1',
      credential_id: credentialId,
      token: rawToken,
      scheme: 'Bearer',
      job_id: job.job_id,
      proposal_id: id,
      proposal_kind: kind,
      version,
      origin,
      issued_at: now,
      expires_at: expiresAt,
      ttl_seconds: ttlSeconds,
    },
  });
}

async function decide(request, env, db, account, resolveNativeBaseline) {
  const body = await readJsonBody(request);
  const keys = Object.keys(body);
  if (keys.length !== 3 || !keys.includes('id') || !keys.includes('version') || !keys.includes('decision')) {
    fail(400, 'invalid_request', '请求字段不完整或包含不支持的字段');
  }
  const parsed = parseItemId(body.id);
  const kind = parsed.kind;
  const id = parsed.id;
  const table = tableForKind(kind);
  const version = nonNegativeVersion(body.version);
  if (typeof body.decision !== 'string' || !DECISIONS.has(body.decision)) {
    fail(400, 'invalid_request', 'decision 必须是 approve 或 reject');
  }
  const decision = body.decision;
  if (decision === 'approve') rejectPhaseReadOnly(env);
  const row = await db.prepare(
    `SELECT id, owner, status, version FROM ${table} WHERE id = ?`,
  ).bind(id).first();
  if (!row) fail(404, 'not_found', '提案不存在');
  if (row.owner === account.id) fail(403, 'self_review', '不能审批自己的提案');
  if (typeof db.batch !== 'function') fail(503, 'service_unavailable', 'D1 事务批处理暂不可用');

  const existing = await db.prepare(`SELECT a.job_id, a.proposal_version, a.decision,
      j.status AS job_status, j.version AS job_version
    FROM admin_publish_approvals a
    JOIN admin_publish_jobs j ON j.job_id = a.job_id
    WHERE a.proposal_kind = ? AND a.proposal_id = ?`).bind(kind, id).first();
  if (existing) {
    if (decision !== 'approve') fail(409, 'conflict', '提案已进入管理员发布流程，不能改判驳回');
    if (Number(existing.proposal_version) === version) {
      const item = await readItem(db, kind, id);
      if (!item) fail(503, 'service_unavailable', '审批结果暂不可读');
      return jsonResponse({ item });
    }
    if (existing.job_status === 'failed' && Number(existing.job_version) === version) {
      const newVersion = version + 1;
      const now = new Date().toISOString();
      const commandText = canonicalJobCommand(existing.job_id, id, newVersion);
      let results;
      try {
        results = await db.batch([
          db.prepare(`UPDATE admin_publish_jobs
            SET status = 'approved_pending_publish', version = version + 1, updated_at = ?,
                published_at = NULL, failed_at = NULL, failure_code = NULL,
                verification_json = NULL, command_text = ?
            WHERE proposal_kind = ? AND proposal_id = ? AND job_id = ? AND version = ? AND status = 'failed'
            RETURNING job_id`).bind(now, commandText, kind, id, existing.job_id, version),
          db.prepare(`INSERT INTO admin_publish_job_events(
              job_id, proposal_id, version, from_status, to_status, actor, created_at
            )
            SELECT j.job_id, j.proposal_id, j.version, 'failed', 'approved_pending_publish', ?, ?
            FROM admin_publish_jobs j
            WHERE j.proposal_kind = ? AND j.proposal_id = ? AND j.job_id = ? AND j.version = ? AND j.status = 'approved_pending_publish'
            RETURNING id`).bind(account.id, now, kind, id, existing.job_id, newVersion),
        ]);
      } catch (error) {
        if (/constraint|conflict|unique/i.test(String(error))) {
          fail(409, 'conflict', '待发布任务状态或版本已发生变化，请刷新最新状态后再试');
        }
        throw error;
      }
      if (Array.isArray(results) && results.some((entry) => entry && entry.success === false)) {
        fail(503, 'service_unavailable', '重试事务未完成');
      }
      if (batchChanges(results).some((count) => count !== 1)) {
        fail(409, 'conflict', '待发布任务状态或版本已发生变化，请刷新最新状态后再试');
      }
      const item = await readItem(db, kind, id);
      if (!item) fail(503, 'service_unavailable', '审批结果暂不可读');
      return jsonResponse({ item });
    }
    fail(409, 'conflict', '提案状态或版本已发生变化，请刷新最新状态后再试');
  }

  if (row.status !== 'pending' || Number(row.version) !== version) {
    fail(409, 'conflict', '提案状态或版本已发生变化，请刷新最新状态后再试');
  }
  const now = new Date().toISOString();
  if (decision === 'reject') {
    let results;
    const rejectSql = kind === 'web_proposal'
      ? `UPDATE web_proposals SET status = 'rejected', version = version + 1, reviewed_at = ?
         WHERE id = ? AND version = ? AND status = 'pending' AND owner <> ? RETURNING id`
      : `UPDATE topology_proposals SET status = 'rejected', version = version + 1
         WHERE id = ? AND version = ? AND status = 'pending' AND owner <> ? RETURNING id`;
    try {
      const stmt = kind === 'web_proposal'
        ? db.prepare(rejectSql).bind(now, id, version, account.id)
        : db.prepare(rejectSql).bind(id, version, account.id);
      results = await db.batch([stmt]);
    } catch (error) {
      if (/constraint|conflict|unique/i.test(String(error))) fail(409, 'conflict', '提案状态或版本已发生变化，请刷新最新状态后再试');
      throw error;
    }
    if (batchChanges(results)[0] !== 1) fail(409, 'conflict', '提案状态或版本已发生变化，请刷新最新状态后再试');
    const item = await readItem(db, kind, id);
    if (!item) fail(503, 'service_unavailable', '审批结果暂不可读');
    return jsonResponse({ item });
  }

  const newVersion = version + 1;
  const jobId = `publish:${kind === 'topology_proposal' ? 'topology' : 'web'}:${id}`;
  const commandText = canonicalJobCommand(jobId, id, newVersion);
  let approvalStmt;
  if (kind === 'web_proposal') {
    approvalStmt = db.prepare(`INSERT INTO admin_publish_approvals(
        job_id, proposal_id, proposal_version, proposal_kind, decision, approved_by, approved_at,
        scope_year, scope_level, scope_province, field, feature_id,
        base_ref, base_identity_ref, base_source, base_precision, base_root_version, base_active_version,
        topology_base_hash, base_features_json
      )
      SELECT ?, p.id, p.version, 'web_proposal', 'approved', ?, ?,
        p.year, p.level, p.province, p.field, p.feature_id,
        b.base_ref, b.base_identity_ref, b.base_source, b.base_precision, b.base_root_version, b.base_active_version,
        NULL, NULL
      FROM web_proposals p
      JOIN web_proposal_baselines b ON b.proposal_id = p.id
      WHERE p.id = ? AND p.version = ? AND p.status = 'pending' AND p.owner <> ?
        AND length(b.base_ref) > 0 AND length(b.base_identity_ref) > 0
      RETURNING job_id`).bind(jobId, account.id, now, id, version, account.id);
  } else {
    // Topology: resolve actual native root/active + before-feature hashes from the
    // fixed source (or injected trusted resolver). topology_base_locks.base_hash
    // is kept separately as topology_base_hash (collection digest), never as a
    // version/root chain identifier.
    const topo = await db.prepare('SELECT owner, year, level, province, changes, neighbors, old_neighbors, version, status FROM topology_proposals WHERE id = ?').bind(id).first();
    if (!topo) fail(404, 'not_found', '提案不存在');
    if (topo.owner === account.id) fail(403, 'self_review', '不能审批自己的提案');
    if (topo.status !== 'pending' || Number(topo.version) !== version) {
      fail(409, 'conflict', '提案状态或版本已发生变化，请刷新最新状态后再试');
    }
    let changes;
    try { changes = JSON.parse(topo.changes); } catch { changes = null; }
    if (!Array.isArray(changes) || !changes.length || !isObject(changes[0])) {
      fail(409, 'unsupported_scope', '拓扑提案变更格式无效');
    }
    const batchMeta = validateTopologyBatchMetadata({
      changes, neighborsRaw: topo.neighbors, oldNeighborsRaw: topo.old_neighbors,
      year: topo.year, level: topo.level, province: topo.province,
    });
    const topologyProvince = topo.level === 'province' ? 'all' : topo.province;
    const lock = await db.prepare('SELECT base_hash FROM topology_base_locks WHERE year = ? AND level = ? AND province = ?')
      .bind(topo.year, topo.level, topologyProvince).first();
    if (!lock || typeof lock.base_hash !== 'string' || !HEX64.test(lock.base_hash)) {
      fail(409, 'baseline_conflict', '拓扑提案缺少有效底图锁基线，无法生成待发布任务');
    }
    let resolved;
    try {
      resolved = await resolveNativeBaseline({
        env,
        proposal: { id: topo.id, year: topo.year, level: topo.level, province: topo.province, featureId: changes[0].id, featureIds: batchMeta.ids, changes: topo.changes },
        topologyBaseHash: lock.base_hash,
      });
    } catch (error) {
      if (error instanceof AdminPublishError) throw error;
      fail(409, 'baseline_conflict', '当前原生基线不可用或已变化，无法批准');
    }
    if (!resolved || typeof resolved.rootVersion !== 'string' || !HEX64.test(resolved.rootVersion)
      || (resolved.baseRootVersion !== undefined
        && (typeof resolved.baseRootVersion !== 'string' || !HEX64.test(resolved.baseRootVersion)))
      || typeof resolved.activeVersion !== 'string' || !HEX64.test(resolved.activeVersion)
      || typeof resolved.baseRef !== 'string' || !HEX64.test(resolved.baseRef)
      || typeof resolved.baseIdentityRef !== 'string' || !HEX64.test(resolved.baseIdentityRef)) {
      fail(409, 'baseline_conflict', '拓扑提案原生基线无效，无法批准');
    }
    const resolvedBaseRootVersion = typeof resolved.baseRootVersion === 'string'
      ? resolved.baseRootVersion : resolved.rootVersion;
    const resolvedFeatures = Array.isArray(resolved.features) && resolved.features.length
      ? resolved.features
      : batchMeta.ids.map((fid) => ({ feature_id: fid, baseline_ref: resolved.baseRef, identity_ref: resolved.baseIdentityRef }));
    const baseFeatures = parseBaseFeaturesJson(resolvedFeatures, batchMeta.ids);
    if (!baseFeatures) fail(409, 'baseline_conflict', '拓扑提案缺少逐目标基线记录');
    approvalStmt = db.prepare(`INSERT INTO admin_publish_approvals(
        job_id, proposal_id, proposal_version, proposal_kind, decision, approved_by, approved_at,
        scope_year, scope_level, scope_province, field, feature_id,
        base_ref, base_identity_ref, base_source, base_precision, base_root_version, base_active_version,
        topology_base_hash, base_features_json
      )
      SELECT ?, p.id, p.version, 'topology_proposal', 'approved', ?, ?,
        p.year, p.level, p.province, 'geometry', ?,
        ?, ?, 'native', 'native', ?, ?, l.base_hash, ?
      FROM topology_proposals p
      JOIN topology_base_locks l ON l.year = p.year AND l.level = p.level AND l.province = ?
      WHERE p.id = ? AND p.version = ? AND p.status = 'pending' AND p.owner <> ?
        AND typeof(l.base_hash) = 'text' AND l.base_hash = ?
      RETURNING job_id`).bind(
        jobId, account.id, now, changes[0].id,
        resolved.baseRef, resolved.baseIdentityRef, resolvedBaseRootVersion, resolved.activeVersion,
        JSON.stringify(baseFeatures),
        topologyProvince, id, version, account.id, lock.base_hash,
      );
  }
  const approvalSql = null;
  let results;
  try {
    results = await db.batch([
      approvalStmt,
      db.prepare(`INSERT INTO admin_publish_jobs(
          job_id, proposal_id, proposal_kind, status, version, command_text, created_at, updated_at
        )
        SELECT a.job_id, a.proposal_id, a.proposal_kind, 'approved_pending_publish', p.version + 1, ?, ?, ?
        FROM admin_publish_approvals a
        JOIN ${table} p ON p.id = a.proposal_id
        WHERE a.job_id = ? AND a.proposal_kind = ? AND a.proposal_id = ? AND p.status = 'pending' AND p.version = ?
        RETURNING job_id`).bind(commandText, now, now, jobId, kind, id, version),
      db.prepare(`INSERT INTO admin_publish_job_events(
          job_id, proposal_id, version, from_status, to_status, actor, created_at
        )
        SELECT j.job_id, j.proposal_id, j.version, NULL, 'approved_pending_publish', ?, ?
        FROM admin_publish_jobs j
        JOIN admin_publish_approvals a ON a.job_id = j.job_id
        WHERE j.proposal_kind = ? AND j.proposal_id = ? AND j.job_id = ? AND j.version = ?
          AND j.status = 'approved_pending_publish' AND a.proposal_version = ?
        RETURNING id`).bind(account.id, now, kind, id, jobId, newVersion, version),
      db.prepare(`UPDATE ${table}
        SET version = version + 1
        WHERE id = ? AND version = ? AND status = 'pending'
          AND EXISTS (SELECT 1 FROM admin_publish_approvals a
            WHERE a.proposal_kind = ? AND a.proposal_id = ? AND a.proposal_version = ? AND a.job_id = ?)
          AND EXISTS (SELECT 1 FROM admin_publish_jobs j
            WHERE j.proposal_kind = ? AND j.proposal_id = ? AND j.job_id = ?)
        RETURNING id`).bind(id, version, kind, id, version, jobId, kind, id, jobId),
    ]);
  } catch (error) {
    if (/constraint|conflict|unique/i.test(String(error))) {
      fail(409, 'conflict', '提案状态或版本已发生变化，请刷新最新状态后再试');
    }
    throw error;
  }
  if (Array.isArray(results) && results.some((entry) => entry && entry.success === false)) {
    fail(503, 'service_unavailable', '审批事务未完成');
  }
  if (batchChanges(results).some((count) => count !== 1)) {
    const baseline = kind === 'web_proposal'
      ? await db.prepare('SELECT proposal_id FROM web_proposal_baselines WHERE proposal_id = ?').bind(id).first()
      : await db.prepare('SELECT 1 AS present FROM topology_base_locks WHERE year=(SELECT year FROM topology_proposals WHERE id=?) AND level=(SELECT level FROM topology_proposals WHERE id=?) AND province=(SELECT province FROM topology_proposals WHERE id=?) AND length(base_hash)>0 LIMIT 1').bind(id, id, id).first();
    if (!baseline) fail(409, 'baseline_conflict', '提案缺少有效基线版本，无法生成待发布任务');
    fail(409, 'conflict', '提案状态或版本已发生变化，请刷新最新状态后再试');
  }
  const item = await readItem(db, kind, id);
  if (!item) fail(503, 'service_unavailable', '审批结果暂不可读');
  return jsonResponse({ item });
}

function pickBaselineFields(source) {
  if (!isObject(source)) return null;
  const out = {};
  for (const field of BASELINE_FIELDS) {
    if (!Object.prototype.hasOwnProperty.call(source, field)) return null;
    const value = source[field];
    if (value === null || value === undefined || typeof value === 'object') return null;
    out[field] = value;
  }
  return out;
}

// Mirror worker.mjs applySearchChanges / SEARCH_PUBLIC_FIELDS exactly so
// readback verifies the public search projection at the same activeVersion
// without rewriting or trusting the immutable raw packages/<year>/search.json.
function applyPublicSearchChanges(results, changes) {
  if (!Array.isArray(results)) return null;
  if (!Array.isArray(changes) || changes.length === 0) return results;
  const project = (fields) => {
    const row = {};
    for (const field of BASELINE_FIELDS) {
      const value = fields[field];
      row[field] = value === undefined ? null : value;
    }
    return row;
  };
  const index = new Map();
  for (let i = 0; i < results.length; i += 1) {
    const item = results[i];
    if (isObject(item) && typeof item.featureId === 'string' && !index.has(item.featureId)) {
      index.set(item.featureId, i);
    }
  }
  let next = results;
  let copied = false;
  const removed = new Set();
  for (const change of changes) {
    if (!isObject(change) || typeof change.featureId !== 'string' || !change.featureId) continue;
    const id = change.featureId;
    const at = index.get(id);
    if (change.delete === true) {
      if (at !== undefined) removed.add(at);
      continue;
    }
    if (!isObject(change.fields)) continue;
    if (at === undefined) {
      const complete = BASELINE_FIELDS.every((field) =>
        Object.prototype.hasOwnProperty.call(change.fields, field));
      if (!complete) continue;
      if (!copied) { next = results.slice(); copied = true; }
      index.set(id, next.length);
      next.push(project(change.fields));
    } else {
      if (!copied) { next = results.slice(); copied = true; }
      const existing = next[at];
      const row = {};
      for (const field of BASELINE_FIELDS) {
        row[field] = Object.prototype.hasOwnProperty.call(change.fields, field)
          ? change.fields[field] : (existing ? existing[field] : undefined);
      }
      next[at] = row;
    }
  }
  if (!copied) return results;
  if (removed.size === 0) return next;
  return next.filter((_item, idx) => !removed.has(idx));
}

function normalizeEvidenceFeatures(rawFeatures, expectedIds) {
  if (!Array.isArray(rawFeatures) || !Array.isArray(expectedIds) || !expectedIds.length) return null;
  const expected = [...new Set(expectedIds.map((id) => String(id)))].sort();
  if (expected.length !== expectedIds.length) return null;
  const normalized = [];
  for (const entry of rawFeatures) {
    if (!isObject(entry) || typeof entry.feature_id !== 'string' || !entry.feature_id) return null;
    if (typeof entry.geometry_sha256 !== 'string' || !HEX64.test(entry.geometry_sha256)) return null;
    if (typeof entry.search_row_hash !== 'string' || !HEX64.test(entry.search_row_hash)) return null;
    const fields = pickBaselineFields(entry.fields);
    const searchFields = pickBaselineFields(entry.search_fields);
    if (!fields || !searchFields) return null;
    normalized.push({
      feature_id: entry.feature_id,
      fields,
      geometry_sha256: entry.geometry_sha256,
      search_fields: searchFields,
      search_row_hash: entry.search_row_hash,
    });
  }
  normalized.sort((a, b) => (a.feature_id < b.feature_id ? -1 : a.feature_id > b.feature_id ? 1 : 0));
  if (normalized.length !== expected.length) return null;
  for (let i = 0; i < expected.length; i += 1) {
    if (normalized[i].feature_id !== expected[i]) return null;
  }
  return normalized;
}

async function readback(request, env, db, account, verifyPublishedReadback, credentialContext = null) {
  const body = await readJsonBody(request);
  const parsed = parseItemId(body.id);
  const kind = parsed.kind;
  const id = parsed.id;
  const version = nonNegativeVersion(body.version);
  if (credentialContext) {
    const cred = credentialContext.row;
    if (cred.proposal_kind !== kind || Number(cred.proposal_id) !== id || Number(cred.job_version) !== version) {
      fail(409, 'credential_binding', '发布凭据与任务或版本不一致');
    }
  }
  const status = typeof body.status === 'string' ? body.status.trim() : '';
  if (status !== 'published' && status !== 'failed') fail(400, 'invalid_request', 'readback status 无效');
  if (status === 'published') rejectPhaseReadOnly(env);
  const now = new Date().toISOString();
  const row = await db.prepare(
    'SELECT job_id, proposal_kind, proposal_id, status, version FROM admin_publish_jobs WHERE proposal_kind = ? AND proposal_id = ?',
  ).bind(kind, id).first();
  if (!row) fail(404, 'not_found', '待发布任务不存在');
  if (row.proposal_kind !== kind || Number(row.proposal_id) !== id) fail(409, 'credential_binding', '任务绑定不一致');
  if (row.status !== 'approved_pending_publish' || Number(row.version) !== version) {
    fail(409, 'conflict', '待发布任务状态或版本已发生变化，请刷新最新状态后再试');
  }
  let verificationJson;
  let failureCode = null;
  let publication = null;
  if (status === 'published') {
    if (typeof verifyPublishedReadback !== 'function') {
      fail(503, 'service_unavailable', '可信发布读回验证器未接入');
    }
    const proposalRow = kind === 'web_proposal'
      ? await db.prepare(`SELECT
          p.id, p.owner, p.year, p.level, p.province, p.feature_id, p.field,
          p.old_value, p.new_value, p.status, p.version,
          a.job_id, a.base_ref, a.base_identity_ref, a.base_source, a.base_precision,
          a.base_root_version, a.base_active_version, a.topology_base_hash
        FROM admin_publish_approvals a
        JOIN web_proposals p ON p.id = a.proposal_id
        WHERE a.proposal_kind = 'web_proposal' AND a.proposal_id = ?`).bind(id).first()
      : await db.prepare(`SELECT
          p.id, p.owner, p.year, p.level, p.province,
          CAST(json_extract(p.changes, '$[0].id') AS TEXT) AS feature_id,
          'geometry' AS field, NULL AS old_value, NULL AS new_value, p.reason, p.source,
          p.changes, p.neighbors, p.old_neighbors, p.status, p.version,
          a.job_id, a.base_ref, a.base_identity_ref, a.base_source, a.base_precision,
          a.base_root_version, a.base_active_version, a.topology_base_hash
        FROM admin_publish_approvals a
        JOIN topology_proposals p ON p.id = a.proposal_id
        WHERE a.proposal_kind = 'topology_proposal' AND a.proposal_id = ?`).bind(id).first();
    if (!proposalRow) fail(503, 'service_unavailable', '待发布任务缺少批准记录');
    const canonicalBaseRootVersion = await resolveCanonicalBaseRootVersion(env, proposalRow);
    if (!canonicalBaseRootVersion) {
      fail(409, 'baseline_invalid', '批准记录基线版本无法按当前只读根链验证');
    }
    proposalRow.base_root_version = canonicalBaseRootVersion;
    let targetIds;
    if (kind === 'web_proposal') {
      targetIds = [String(proposalRow.feature_id)];
    } else {
      let changes;
      try { changes = JSON.parse(proposalRow.changes); } catch { changes = null; }
      if (!Array.isArray(changes) || !changes.length || !isObject(changes[0])) {
        fail(409, 'unsupported_scope', '拓扑提案变更格式无效');
      }
      const meta = validateTopologyBatchMetadata({
        changes, neighborsRaw: proposalRow.neighbors, oldNeighborsRaw: proposalRow.old_neighbors,
        year: proposalRow.year, level: proposalRow.level, province: proposalRow.province,
      });
      targetIds = meta.ids;
    }
    const job = {
      jobId: proposalRow.job_id,
      proposalId: proposalRow.id,
      kind,
      year: proposalRow.year,
      level: proposalRow.level,
      province: proposalRow.province,
      field: proposalRow.field,
      featureId: proposalRow.feature_id,
      featureIds: targetIds,
      baseRef: proposalRow.base_ref,
      baseIdentityRef: proposalRow.base_identity_ref,
      baseSource: proposalRow.base_source,
      basePrecision: proposalRow.base_precision,
      baseRootVersion: proposalRow.base_root_version,
      baseActiveVersion: proposalRow.base_active_version,
      topologyBaseHash: proposalRow.topology_base_hash || null,
    };
    const proposal = {
      id: proposalRow.id,
      year: proposalRow.year,
      level: proposalRow.level,
      province: proposalRow.province,
      featureId: proposalRow.feature_id,
      featureIds: targetIds,
      field: proposalRow.field,
      oldValue: proposalRow.old_value,
      newValue: proposalRow.new_value,
      changes: proposalRow.changes,
      reason: proposalRow.reason,
      source: proposalRow.source,
    };
    // Server recomputes the immutable job/version export core digest before
    // asking the trusted verifier; the published native version must contain
    // publication metadata matching this job/version/export/base/scope.
    const currentExport = await exportApprovedTask(
      db, kind, id, version, env.PUBLIC_ORIGIN, null, env,
    );
    const exportDigestSha256 = currentExport.export_digest_sha256;
    if (typeof exportDigestSha256 !== 'string' || !HEX64.test(exportDigestSha256)) {
      fail(503, 'service_unavailable', '发布任务导出摘要无效');
    }
    job.version = Number(row.version);
    job.exportDigestSha256 = exportDigestSha256;
    let verified;
    try {
      verified = await verifyPublishedReadback({ job, proposal, env });
    } catch (error) {
      fail(503, 'service_unavailable', '可信发布读回校验暂不可用');
    }
    if (!verified || verified.ok !== true) {
      fail(409, 'readback_not_confirmed', '可信读回未确认当前版本与预期后像，任务保持待发布');
    }
    const evidence = isObject(verified.evidence) ? verified.evidence : verified;
    const rootVersion = typeof evidence.rootVersion === 'string' ? evidence.rootVersion : '';
    const featureHash = typeof evidence.featureHash === 'string' ? evidence.featureHash : '';
    const readbackSha256 = typeof evidence.readbackSha256 === 'string' ? evidence.readbackSha256 : '';
    const revision = typeof evidence.revision === 'string' ? evidence.revision : '';
    const rawKinds = Array.isArray(evidence.proofKinds) ? evidence.proofKinds
      : Array.isArray(evidence.proof_kinds) ? evidence.proof_kinds : [];
    const proofKinds = [...new Set(rawKinds.filter((item) =>
      item === 'multi_point_readback' || item === 'local_credential'))];
    if (!proofKinds.length) {
      fail(503, 'service_unavailable', '可信读回验证器缺少多点读回/本机凭据证明');
    }
    if (!HEX64.test(rootVersion) || !HEX64.test(featureHash) || !HEX64.test(readbackSha256) || !SAFE_REVISION.test(revision)) {
      fail(503, 'service_unavailable', '可信读回验证器返回证据无效');
    }
    const multiPointReadback = evidence.multiPointReadback === true || proofKinds.includes('multi_point_readback');
    const localCredential = evidence.localCredential === true || proofKinds.includes('local_credential');
    const generation = Number(evidence.generation);
    const activeVersion = typeof evidence.activeVersion === 'string' ? evidence.activeVersion : '';
    const searchRowHash = typeof evidence.searchRowHash === 'string' ? evidence.searchRowHash : '';
    if (!Number.isSafeInteger(generation) || generation < 1
      || !HEX64.test(activeVersion) || !HEX64.test(searchRowHash)) {
      fail(503, 'service_unavailable', '可信读回验证器缺少 generation/active/search 证据');
    }
    const normalizedFeatures = normalizeEvidenceFeatures(evidence.features, targetIds);
    if (!normalizedFeatures) {
      fail(503, 'service_unavailable', '可信读回验证器缺少8字段/几何/搜索读回证据');
    }
    const updateManifestSha256 = typeof evidence.manifestSha256 === 'string' ? evidence.manifestSha256 : '';
    if (!HEX64.test(updateManifestSha256)) {
      fail(503, 'service_unavailable', '可信读回验证器缺少不可变更新清单摘要');
    }
    const publicationBinding = validatePublicationMetadata(evidence.publication);
    if (!publicationBinding) {
      fail(409, 'readback_not_confirmed', '可信读回缺少不可变版本 publication 绑定，任务保持待发布');
    }
    if (publicationBinding.job_id !== row.job_id
      || publicationBinding.job_version !== version
      || publicationBinding.export_digest_sha256 !== exportDigestSha256
      || publicationBinding.base_root_version !== job.baseRootVersion
      || publicationBinding.base_active_version !== job.baseActiveVersion
      || publicationBinding.scope_key !== `${job.year}/${job.level}`
      || publicationBinding.manifest_sha256 !== updateManifestSha256) {
      fail(409, 'readback_not_confirmed', '可信读回 publication 绑定与当前任务不一致，任务保持待发布');
    }
    if (typeof job.baseRootVersion !== 'string' || !HEX64.test(job.baseRootVersion)
      || typeof job.baseActiveVersion !== 'string' || !HEX64.test(job.baseActiveVersion)) {
      fail(409, 'baseline_invalid', '任务缺少有效基线版本，无法登记发布回执');
    }
    const otherPublished = await db.prepare(
      "SELECT job_id, verification_json FROM admin_publish_jobs WHERE status = 'published' AND job_id <> ?",
    ).bind(row.job_id).all();
    for (const other of (Array.isArray(otherPublished?.results) ? otherPublished.results : [])) {
      const otherProof = parseVerification(other.verification_json);
      if (otherProof && (otherProof.activeVersion === activeVersion
        || (otherProof.rootVersion === rootVersion && Number(otherProof.generation) === generation))) {
        fail(409, 'version_already_bound', '当前有效版本已绑定其他发布任务，请按新基线重新审批');
      }
    }
    const fieldsJson = JSON.stringify(normalizedFeatures.map((f) => ({ feature_id: f.feature_id, fields: f.fields })));
    const searchJson = JSON.stringify(normalizedFeatures.map((f) => ({
      feature_id: f.feature_id, search_fields: f.search_fields, search_row_hash: f.search_row_hash,
    })));
    const geometrySha256 = await sha256HexText(canonicalStable(normalizedFeatures.map((f) => ({
      feature_id: f.feature_id, geometry_sha256: f.geometry_sha256,
    }))));
    verificationJson = JSON.stringify({
      ok: true,
      message: '可信多点读回已确认8字段/几何/搜索、当前版本与预期后像',
      checkedAt: now,
      publishedAt: now,
      revision,
      generation,
      activeVersion,
      searchRowHash,
      rootVersion,
      featureHash,
      readbackSha256,
      exportDigestSha256,
      updateManifestSha256,
      expectedBaseRootVersion: job.baseRootVersion,
      expectedBaseActiveVersion: job.baseActiveVersion,
      publicationBinding,
      features: normalizedFeatures,
      proofKinds,
      multiPointReadback,
      localCredential,
    });
    publication = {
      jobId: row.job_id,
      proposalId: id,
      proposalKind: kind,
      jobVersion: version,
      exportDigestSha256,
      expectedBaseRootVersion: job.baseRootVersion,
      expectedBaseActiveVersion: job.baseActiveVersion,
      rootVersion,
      activeVersion,
      generation,
      searchRowHash,
      featureHash,
      geometrySha256,
      manifestSha256: updateManifestSha256,
      parentVersion: publicationBinding.parent_version,
      scopeKey: publicationBinding.scope_key,
      patchCollectionSha256: publicationBinding.patch_collection_sha256,
      versionPublicationJson: JSON.stringify(publicationBinding),
      fieldsJson,
      searchJson,
      readbackSha256,
    };
  } else {
    failureCode = pickString(body, ['failureCode', 'failure_code'], 64);
    if (!failureCode || !SAFE_CODE.test(failureCode)) fail(400, 'invalid_request', 'failureCode 无效');
    verificationJson = JSON.stringify({
      ok: false,
      message: '本地发布失败，未改有效版',
      checkedAt: now,
      failedAt: now,
      failureCode,
    });
  }
  const newVersion = version + 1;
  let results;
  if (status === 'published') {
    try {
      results = await db.batch([
        db.prepare(`UPDATE admin_publish_jobs
          SET status = 'published', version = version + 1, updated_at = ?, published_at = ?,
              failure_code = NULL, verification_json = ?
          WHERE proposal_kind = ? AND proposal_id = ? AND version = ? AND status = 'approved_pending_publish'
          RETURNING job_id`).bind(now, now, verificationJson, kind, id, version),
        db.prepare(`INSERT INTO admin_publish_job_events(
            job_id, proposal_id, version, from_status, to_status, actor, created_at, verification_json
          )
          SELECT j.job_id, j.proposal_id, j.version, 'approved_pending_publish', 'published', ?, ?, ?
          FROM admin_publish_jobs j
          WHERE j.proposal_kind = ? AND j.proposal_id = ? AND j.version = ? AND j.status = 'published'
          RETURNING id`).bind(account.id, now, verificationJson, kind, id, newVersion),
        db.prepare(`INSERT INTO admin_publish_publications(
            job_id, proposal_id, proposal_kind, job_version, export_digest_sha256,
            expected_base_root_version, expected_base_active_version, root_version, active_version, generation,
            search_row_hash, feature_hash, geometry_sha256, update_manifest_sha256,
            parent_version, scope_key, patch_collection_sha256, version_publication_json,
            fields_json, search_json, readback_sha256, created_at
          ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
          RETURNING job_id`).bind(
          publication.jobId, publication.proposalId, publication.proposalKind, publication.jobVersion,
          publication.exportDigestSha256, publication.expectedBaseRootVersion, publication.expectedBaseActiveVersion,
          publication.rootVersion, publication.activeVersion, publication.generation,
          publication.searchRowHash, publication.featureHash, publication.geometrySha256,
          publication.manifestSha256, publication.parentVersion, publication.scopeKey,
          publication.patchCollectionSha256, publication.versionPublicationJson,
          publication.fieldsJson, publication.searchJson, publication.readbackSha256, now,
        ),
      ]);
    } catch (error) {
      if (/unique|constraint/i.test(String(error))) {
        fail(409, 'version_already_bound', '当前有效版本已由其他任务确认，请按新基线重新审批');
      }
      fail(503, 'service_unavailable', '发布状态登记事务未完成');
    }
  } else {
    try {
      results = await db.batch([
        db.prepare(`UPDATE admin_publish_jobs
          SET status = 'failed', version = version + 1, updated_at = ?, failed_at = ?,
              failure_code = ?, verification_json = ?
          WHERE proposal_kind = ? AND proposal_id = ? AND version = ? AND status = 'approved_pending_publish'
          RETURNING job_id`).bind(now, now, failureCode, verificationJson, kind, id, version),
        db.prepare(`INSERT INTO admin_publish_job_events(
            job_id, proposal_id, version, from_status, to_status, actor, created_at, failure_code, verification_json
          )
          SELECT j.job_id, j.proposal_id, j.version, 'approved_pending_publish', 'failed', ?, ?, ?, ?
          FROM admin_publish_jobs j
          WHERE j.proposal_kind = ? AND j.proposal_id = ? AND j.version = ? AND j.status = 'failed'
          RETURNING id`).bind(account.id, now, failureCode, verificationJson, kind, id, newVersion),
      ]);
    } catch (error) {
      fail(503, 'service_unavailable', '发布状态登记事务未完成');
    }
  }
  if (Array.isArray(results) && results.some((entry) => entry && entry.success === false)) {
    fail(503, 'service_unavailable', '发布状态登记事务未完成');
  }
  if (batchChanges(results).some((count) => count !== 1)) {
    fail(409, 'conflict', '待发布任务状态或版本已发生变化，请刷新最新状态后再试');
  }
  const item = await readItem(db, kind, id);
  if (!item) fail(503, 'service_unavailable', '发布状态暂不可读');
  return jsonResponse({ item });
}

function canonicalStable(value) {
  if (Array.isArray(value)) return `[${value.map(canonicalStable).join(',')}]`;
  if (isObject(value)) {
    const keys = Object.keys(value).filter((key) => value[key] !== undefined).sort();
    return `{${keys.map((key) => `${JSON.stringify(key)}:${canonicalStable(value[key])}`).join(',')}}`;
  }
  return JSON.stringify(value === undefined ? null : value);
}

async function exportApprovedTask(
  db, kind, id, requestedVersion, requestOrigin = null, credentialContext = null, env = null,
) {
  const row = await db.prepare(`SELECT
      a.job_id, a.proposal_id, a.proposal_kind, a.proposal_version, a.decision,
      a.approved_by, a.approved_at, a.scope_year, a.scope_level, a.scope_province,
      a.field, a.feature_id, a.base_ref, a.base_identity_ref, a.base_source,
      a.base_precision, a.base_root_version, a.base_active_version, a.topology_base_hash,
      a.base_features_json,
      j.status AS job_status, j.version AS job_version, j.command_text,
      j.created_at AS job_created_at, j.updated_at AS job_updated_at
    FROM admin_publish_approvals a
    JOIN admin_publish_jobs j ON j.job_id = a.job_id
    WHERE a.proposal_kind = ? AND a.proposal_id = ?`).bind(kind, id).first();
  if (!row) fail(404, 'not_found', '待发布任务不存在');
  if (row.job_status !== 'approved_pending_publish') {
    fail(409, 'conflict', '只有已批准待发布任务可导出本地任务');
  }
  if (requestedVersion !== null && Number(row.job_version) !== requestedVersion) {
    fail(409, 'conflict', '任务版本已变化，请刷新最新状态后再导出');
  }
  const canonicalBaseRootVersion = await resolveCanonicalBaseRootVersion(env, row);
  if (!canonicalBaseRootVersion) {
    fail(409, 'baseline_invalid', '批准记录基线版本无法按当前只读根链验证');
  }
  const proposalRow = kind === 'web_proposal'
    ? await db.prepare(`SELECT p.id, p.year, p.level, p.province, p.feature_id, p.field,
        p.old_value, p.new_value, p.reason, p.source
      FROM web_proposals p WHERE p.id = ?`).bind(id).first()
    : await db.prepare(`SELECT p.id, p.year, p.level, p.province,
        CAST(json_extract(p.changes, '$[0].id') AS TEXT) AS feature_id,
        'geometry' AS field, p.changes, p.neighbors, p.old_neighbors, p.reason, p.source
      FROM topology_proposals p WHERE p.id = ?`).bind(id).first();
  if (!proposalRow) fail(503, 'service_unavailable', '待发布任务缺少提案详情');
  let targets;
  let geometryBefore = null;
  let featureIds;
  let batchMeta = null;
  if (kind === 'web_proposal') {
    featureIds = [String(proposalRow.feature_id)];
    targets = [{
      feature_id: proposalRow.feature_id,
      field: proposalRow.field,
      old_value: proposalRow.old_value ?? null,
      new_value: proposalRow.new_value,
    }];
  } else {
    let changes;
    try { changes = JSON.parse(proposalRow.changes); } catch { changes = null; }
    if (!Array.isArray(changes) || !changes.length || !isObject(changes[0])) {
      fail(409, 'unsupported_scope', '拓扑提案变更格式无效');
    }
    batchMeta = validateTopologyBatchMetadata({
      changes, neighborsRaw: proposalRow.neighbors, oldNeighborsRaw: proposalRow.old_neighbors,
      year: proposalRow.year, level: proposalRow.level, province: proposalRow.province,
    });
    featureIds = batchMeta.ids;
    if (String(featureIds[0]) !== String(row.feature_id)) fail(409, 'scope_mismatch', '拓扑目标与批准记录不一致');
    const beforeItems = [];
    targets = [];
    for (const change of changes) {
      const before = change.before && typeof change.before === 'object' ? change.before.geometry : null;
      const rawAfter = change.after && typeof change.after === 'object' ? change.after : null;
      const afterFeature = rawAfter && isObject(rawAfter.feature) ? rawAfter.feature : rawAfter;
      const afterGeometry = afterFeature && isObject(afterFeature.geometry)
        ? afterFeature.geometry
        : (rawAfter && isObject(rawAfter.geometry) ? rawAfter.geometry : null);
      if (!afterGeometry) fail(409, 'scope_mismatch', '拓扑变更缺少目标几何后像');
      const beforeSha = before === null ? null : await sha256HexText(canonicalStable(before));
      beforeItems.push({ feature_id: String(change.id), geometry_sha256: beforeSha });
      targets.push({
        feature_id: String(change.id),
        field: 'geometry',
        old_value: null,
        new_value: JSON.stringify(afterGeometry),
      });
    }
    // Python local single-target contract requires geometry target old_value === null.
    // Keep single-shape legacy geometry_before for one target; batch targets keep
    // one before-image digest per target, all in the same immutable export core.
    geometryBefore = beforeItems.length === 1
      ? { feature_id: beforeItems[0].feature_id, source: 'sealed_source_before_image', geometry_sha256: beforeItems[0].geometry_sha256 }
      : { source: 'sealed_source_before_image', features: beforeItems };
  }
  const baseExport = {
    version: canonicalBaseRootVersion,
    root_version: canonicalBaseRootVersion,
    active_version: row.base_active_version,
    baseline_ref: row.base_ref,
    identity_ref: row.base_identity_ref,
    source: row.base_source,
    precision: row.base_precision,
  };
  if (kind === 'topology_proposal' && featureIds.length > 1) {
    const baseFeatures = parseBaseFeaturesJson(row.base_features_json, featureIds);
    if (!baseFeatures) fail(409, 'baseline_invalid', '多要素拓扑批次缺少逐目标基线');
    baseExport.features = baseFeatures;
  }
  const immutableCore = {
    job: {
      schema: JOB_SCHEMA,
      job_id: row.job_id,
      proposal_id: row.proposal_id,
      proposal_kind: row.proposal_kind,
      version: Number(row.job_version),
      review_id: row.job_id,
      command_text: row.command_text,
      local_command_text: localAgentCommand(row.job_id, row.proposal_id, Number(row.job_version)),
      status: row.job_status,
    },
    review: {
      proposal_version: Number(row.proposal_version),
      decision: row.decision,
      approved_by: row.approved_by,
      approved_at: row.approved_at,
    },
    scope: {
      year: Number(row.scope_year),
      level: row.scope_level,
      province: row.scope_province,
      scope_key: `${row.scope_year}/${row.scope_level}`,
    },
    feature_ids: featureIds,
    targets,
    base: baseExport,
    user_data: {
      reason: typeof proposalRow.reason === 'string' ? proposalRow.reason.slice(0, 1000) : '',
      source: typeof proposalRow.source === 'string' ? proposalRow.source.slice(0, 400) : '',
    },
    field_contract: {
      schema: 'ctamap.approval-local-task-field-contract.v1',
      name: { old_value: 'string <=120', new_value: 'string <=120' },
      code: { old_value: 'string <=64', new_value: 'string <=64' },
      geometry: {
        old_value: null,
        new_value: 'Polygon/MultiPolygon GeoJSON JSON string',
        before_image: 'read-only from sealed source at base.feature_sha256 / base.baseline_ref; never in target.old_value',
      },
    },
  };
  const exportDigest = await sha256HexText(canonicalStable(immutableCore));
  const publicOrigin = typeof requestOrigin === 'string' && /^https:\/\/[^/]+$/.test(requestOrigin)
    ? requestOrigin : null;
  const exported = {
    schema: 'ctamap.approval-local-task-export.v1',
    ...immutableCore,
    geometry_before: geometryBefore,
    topology_base_hash: row.topology_base_hash || null,
    export_digest_sha256: exportDigest,
    provenance: {
      schema: 'ctamap.approval-local-task-provenance.v1',
      source: 'owner-admin-elevated-session-https-export',
      origin: publicOrigin,
      auth: 'owner-admin-elevation-cookie',
      job_id: row.job_id,
      job_version: Number(row.job_version),
      proposal_version: Number(row.proposal_version),
      approved_by: row.approved_by,
      approved_at: row.approved_at,
      export_digest_sha256: exportDigest,
    },
    local_config_required: [
      'job.idempotency_key',
      'base.root_index_sha256',
      'base.manifest_sha256',
      'base.parent_version',
      'base.feature_sha256',
      'source',
      'parent_guard',
    ],
  };
  if (credentialContext) {
    const cred = credentialContext.row;
    exported.provenance = {
      ...exported.provenance,
      source: 'job-version-credential-https-export',
      auth: 'job-version-credential',
      credential_id: cred.credential_id,
      credential_expires_at: cred.expires_at,
    };
  }
  return exported;
}

async function sha256HexText(text) {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
}

// Default worker-side verifier for the fixed native bucket. It ignores every
// client-supplied hash/URL and re-reads the actual current root chain and target
// feature through the existing native-features contract from env.DATA.
export function createNativeFixedBucketReadbackVerifier() {
  return async function verifyNativeFixedBucketReadback({ job, proposal, env }) {
    if (!job || !proposal) return { ok: false };
    if (job.kind !== 'web_proposal' && job.kind !== 'topology_proposal') return { ok: false };
    if (!['name', 'code', 'geometry'].includes(proposal.field)) return { ok: false };
    let plannedTargets;
    if (job.kind === 'web_proposal') {
      plannedTargets = [{
        featureId: String(proposal.featureId),
        afterFields: null,
        afterGeometry: null,
        webField: proposal.field,
      }];
    } else {
      let changes;
      try { changes = JSON.parse(proposal.changes); } catch { return { ok: false }; }
      if (!Array.isArray(changes) || !changes.length || changes.length > 512) return { ok: false };
      plannedTargets = [];
      const seenIds = new Set();
      for (const change of changes) {
        if (!isObject(change) || typeof change.id !== 'string' || !change.id || seenIds.has(change.id)) return { ok: false };
        seenIds.add(change.id);
        const rawAfter = change.after;
        const afterFeature = isObject(rawAfter) && isObject(rawAfter.feature) ? rawAfter.feature : rawAfter;
        if (!isObject(afterFeature) || !isObject(afterFeature.geometry)) return { ok: false };
        const afterFields = pickBaselineFields(afterFeature.properties);
        if (!afterFields) return { ok: false };
        plannedTargets.push({ featureId: change.id, afterFields, afterGeometry: afterFeature.geometry, webField: null });
      }
    }
    if (Array.isArray(job.featureIds)) {
      const expected = [...new Set(job.featureIds.map((id) => String(id)))].sort();
      const actual = plannedTargets.map((t) => t.featureId).sort();
      if (expected.length !== actual.length || expected.some((id, i) => id !== actual[i])) return { ok: false };
    }
    let current;
    try {
      const pointer = await env?.DATA?.get?.('native-features/updates/current.json');
      if (!pointer) return { ok: false };
      current = JSON.parse(await pointer.text());
    } catch { return { ok: false }; }
    if (!isObject(current)
      || current.schema !== 'ctamap-native-feature-updates-v1'
      || !Number.isSafeInteger(current.generation) || current.generation < 1
      || typeof current.version !== 'string' || !HEX64.test(current.version)
      || (Array.isArray(current.activatedVersions) && !current.activatedVersions.includes(current.version))) {
      return { ok: false };
    }
    if (typeof job.baseRef !== 'string' || !HEX64.test(job.baseRef)
      || typeof job.baseIdentityRef !== 'string' || !HEX64.test(job.baseIdentityRef)
      || typeof job.baseRootVersion !== 'string' || !HEX64.test(job.baseRootVersion)
      || typeof job.baseActiveVersion !== 'string' || !HEX64.test(job.baseActiveVersion)) {
      return { ok: false };
    }
    if (current.version === job.baseActiveVersion) return { ok: false };
    let snapshot;
    let snapshotText;
    try {
      const snapshotObj = await env?.DATA?.get?.(`native-features/updates/versions/${current.version}.json`);
      if (!snapshotObj) return { ok: false };
      snapshotText = await snapshotObj.text();
      snapshot = JSON.parse(snapshotText);
    } catch { return { ok: false }; }
    if (typeof snapshotText !== 'string' || await sha256HexText(snapshotText) !== current.version) return { ok: false };
    snapshot = validatePublicationSnapshotShape(snapshot);
    if (!snapshot) return { ok: false };
    if (!(await verifyApprovedBaseAncestry({
      env, snapshot, currentVersion: current.version, baseActiveVersion: job.baseActiveVersion,
    }))) return { ok: false };
    // Bind the active update's immutable manifest to this job's exact target
    // set: reject extra/partial patches or full-layer re-upload for a job.
    const scopeKey = `${job.year}/${job.level}`;
    const scopeEntry = isObject(snapshot.scopes) ? snapshot.scopes[scopeKey] : null;
    if (!isObject(scopeEntry) || typeof scopeEntry.key !== 'string' || !scopeEntry.key
      || typeof scopeEntry.sha256 !== 'string' || !HEX64.test(scopeEntry.sha256)) return { ok: false };
    let manifestText;
    try {
      const manifestObj = await env?.DATA?.get?.(scopeEntry.key);
      if (!manifestObj) return { ok: false };
      manifestText = await manifestObj.text();
    } catch { return { ok: false }; }
    const manifestSha = await sha256HexText(manifestText);
    if (manifestSha !== scopeEntry.sha256) return { ok: false };
    let manifest;
    try { manifest = JSON.parse(manifestText); } catch { return { ok: false }; }
    if (!isObject(manifest) || !Array.isArray(manifest.patches)) return { ok: false };
    const plannedIds = plannedTargets.map((t) => t.featureId);
    const patchIds = manifest.patches.map((item) => (isObject(item) && typeof item.featureId === 'string' ? item.featureId : null));
    if (patchIds.some((id) => !id || !plannedIds.includes(id))) return { ok: false };
    if (patchIds.length !== plannedIds.length || new Set(patchIds).size !== plannedIds.length) return { ok: false };
    const patchCollectionSha256 = await computePatchCollectionSha256(manifest.patches);
    if (!patchCollectionSha256) return { ok: false };
    if (!Object.prototype.hasOwnProperty.call(snapshot, 'publication')) return { ok: false };
    const publication = validatePublicationMetadata(snapshot.publication);
    if (!publication) return { ok: false };
    if (publication.job_id !== job.jobId
      || publication.job_version !== Number(job.version)
      || publication.export_digest_sha256 !== job.exportDigestSha256
      || publication.base_root_version !== job.baseRootVersion
      || publication.base_active_version !== job.baseActiveVersion
      || publication.parent_version !== snapshot.parentVersion
      || publication.scope_key !== scopeKey
      || publication.manifest_sha256 !== manifestSha
      || publication.patch_collection_sha256 !== patchCollectionSha256) return { ok: false };
    let mod;
    try { mod = await import('./native-features.mjs'); } catch { return { ok: false }; }
    if (!mod || typeof mod.lookupNativeFeatureForProposal !== 'function'
      || typeof mod.loadNativeSearchVisibility !== 'function') return { ok: false };
    let visibility;
    try {
      visibility = await mod.loadNativeSearchVisibility(env, job.year);
    } catch { return { ok: false }; }
    if (!isObject(visibility) || visibility.phase === true
      || visibility.activeVersion !== current.version
      || visibility.baseRootVersion !== job.baseRootVersion
      || typeof visibility.rootVersion !== 'string' || !HEX64.test(visibility.rootVersion)
      || (visibility.changes !== null && visibility.changes !== undefined
        && !Array.isArray(visibility.changes))) {
      return { ok: false };
    }
    let search;
    try {
      const searchObj = await env?.DATA?.get?.(`packages/${job.year}/search.json`);
      if (!searchObj) return { ok: false };
      search = JSON.parse(await searchObj.text());
    } catch { return { ok: false }; }
    if (!isObject(search) || !Array.isArray(search.results)) return { ok: false };
    // Public search is raw base rows plus the active-version visibility
    // projection. Geometry-only updates may leave all 8 public fields equal to
    // the baseline; compare the actual projected row to the active feature,
    // never requiring a name/code delta or trusting the untouched raw file.
    const visibleResults = applyPublicSearchChanges(search.results, visibility.changes);
    if (!Array.isArray(visibleResults)) return { ok: false };
    let rootVersion = '';
    const featuresEvidence = [];
    const featureHashes = [];
    const searchHashes = [];
    for (const target of plannedTargets) {
      let result;
      try {
        result = await mod.lookupNativeFeatureForProposal(env, job.year, job.level, job.province, target.featureId);
      } catch { return { ok: false }; }
      if (!result || !result.feature) return { ok: false };
      if (typeof result.rootVersion !== 'string' || !HEX64.test(result.rootVersion)) return { ok: false };
      if (typeof result.activeVersion !== 'string' || result.activeVersion !== current.version) {
        return { ok: false };
      }
      const lookupBaseRoot = typeof result.baseRootVersion === 'string' && HEX64.test(result.baseRootVersion)
        ? result.baseRootVersion
        : (typeof result.parentVersion === 'string' && HEX64.test(result.parentVersion)
          ? result.parentVersion : null);
      if (!lookupBaseRoot || lookupBaseRoot !== job.baseRootVersion) return { ok: false };
      if (!rootVersion) rootVersion = result.rootVersion;
      else if (rootVersion !== result.rootVersion) return { ok: false };
      if (result.rootVersion !== visibility.rootVersion) return { ok: false };
      const feature = result.feature;
      if (!feature || feature.type !== 'Feature' || !isObject(feature.properties)) return { ok: false };
      const fields = pickBaselineFields(feature.properties);
      if (!fields) return { ok: false };
      if (String(fields.featureId) !== String(target.featureId)) return { ok: false };
      if (Number(fields.year) !== Number(job.year)) return { ok: false };
      if (String(fields.level) !== String(job.level)) return { ok: false };
      if (String(fields.provinceCode) !== String(job.province)) return { ok: false };
      if (typeof fields.name !== 'string' || !fields.name.trim() || typeof fields.code !== 'string' || !fields.code.trim()) {
        return { ok: false };
      }
      if (job.kind === 'web_proposal') {
        if (target.webField === 'name' || target.webField === 'code') {
          if (String(fields[target.webField]) !== String(proposal.newValue)) return { ok: false };
        } else {
          let expectedGeometry;
          try { expectedGeometry = JSON.parse(proposal.newValue); } catch { return { ok: false }; }
          if (JSON.stringify(feature.geometry) !== JSON.stringify(expectedGeometry)) return { ok: false };
        }
      } else {
        if (JSON.stringify(feature.geometry) !== JSON.stringify(target.afterGeometry)) return { ok: false };
        for (const field of BASELINE_FIELDS) {
          if (String(fields[field]) !== String(target.afterFields[field])) return { ok: false };
        }
      }
      const rows = visibleResults.filter((row) => isObject(row) && String(row.featureId) === String(target.featureId));
      if (rows.length !== 1) return { ok: false };
      const row = rows[0];
      const searchFields = pickBaselineFields(row);
      if (!searchFields) return { ok: false };
      for (const field of BASELINE_FIELDS) {
        if (String(searchFields[field]) !== String(fields[field])) return { ok: false };
      }
      const featureSha = await sha256HexText(JSON.stringify(feature));
      const rowSha = await sha256HexText(JSON.stringify(row));
      const geometrySha = await sha256HexText(JSON.stringify(feature.geometry ?? null));
      featuresEvidence.push({
        feature_id: target.featureId,
        fields,
        geometry_sha256: geometrySha,
        search_fields: searchFields,
        search_row_hash: rowSha,
      });
      featureHashes.push({ feature_id: target.featureId, feature_sha256: featureSha });
      searchHashes.push({ feature_id: target.featureId, search_row_hash: rowSha });
    }
    if (rootVersion !== visibility.rootVersion) return { ok: false };
    featuresEvidence.sort((a, b) => (a.feature_id < b.feature_id ? -1 : a.feature_id > b.feature_id ? 1 : 0));
    featureHashes.sort((a, b) => (a.feature_id < b.feature_id ? -1 : a.feature_id > b.feature_id ? 1 : 0));
    searchHashes.sort((a, b) => (a.feature_id < b.feature_id ? -1 : a.feature_id > b.feature_id ? 1 : 0));
    const featureHash = plannedTargets.length === 1
      ? featureHashes[0].feature_sha256
      : await sha256HexText(canonicalStable(featureHashes));
    const searchRowHash = plannedTargets.length === 1
      ? searchHashes[0].search_row_hash
      : await sha256HexText(canonicalStable(searchHashes));
    const readbackSha256 = await sha256HexText(
      `${rootVersion}:${featureHash}:${job.proposalId}:${proposal.field}:${current.generation}:${current.version}:${searchRowHash}`,
    );
    return {
      ok: true,
      rootVersion,
      featureHash,
      readbackSha256,
      revision: `g${current.generation}:${current.version.slice(0, 16)}`,
      generation: current.generation,
      activeVersion: current.version,
      searchRowHash,
      manifestSha256: manifestSha,
      publication,
      features: featuresEvidence,
      proofKinds: ['multi_point_readback'],
      multiPointReadback: true,
    };
  };
}

export function createAdminPublishHandler({ authenticateOwnerAdmin, verifyPublishedReadback, resolveNativeBaseline } = {}) {
  const resolveBaseline = typeof resolveNativeBaseline === 'function' ? resolveNativeBaseline : defaultResolveNativeBaseline;
  return async function handleAdminPublish(request, env = {}) {
    let url;
    try { url = new URL(request.url); } catch { return jsonResponse({ error: '请求无效', code: 'invalid_request' }, 400); }
    const path = normalizePath(url.pathname);
    if (path !== ADMIN_PATH && !path.startsWith(`${ADMIN_PATH}/`)) return null;
    try {
      if (!env.DB || typeof env.DB.prepare !== 'function') {
        fail(503, 'service_unavailable', '管理后台数据库暂不可用');
      }
      const method = String(request.method || 'GET').toUpperCase();
      const authHeader = request.headers.get('Authorization') || '';
      const bearerPresent = /^Bearer\s+/i.test(authHeader);
      let credentialContext = null;
      let account;
      if (bearerPresent) {
        requireProgrammaticRequestSafe(request, env);
        credentialContext = await authenticateJobCredential(env.DB, request, env);
        account = { id: credentialContext.row.issued_to, role: 'admin', credentialId: credentialContext.row.credential_id };
      } else {
        if (method === 'POST') requireSameOriginWrite(request, env);
        account = await requireOwnerAdmin(authenticateOwnerAdmin, request, env);
      }
      if (path === ADMIN_PATH) {
        if (credentialContext) fail(403, 'credential_scope_forbidden', '发布凭据不能用于后台列表接口');
        if (method !== 'GET') return jsonResponse({ error: '仅支持 GET 请求', code: 'method_not_allowed' }, 405);
        const statusParams = url.searchParams.getAll('status');
        if (statusParams.length > 1) fail(400, 'invalid_request', 'status 参数重复');
        const status = statusParams.length === 1 ? statusParams[0] : 'all';
        if (!QUERY_STATUSES.has(status)) fail(400, 'invalid_request', 'status 无效');
        const items = await listItems(env.DB, status);
        return jsonResponse({ owner: true, unlocked: true, items });
      }
      if (path === `${ADMIN_PATH}/export`) {
        if (method !== 'GET') return jsonResponse({ error: '仅支持 GET 请求', code: 'method_not_allowed' }, 405);
        rejectPhaseReadOnly(env);
        const idParam = url.searchParams.get('id');
        if (!idParam || url.searchParams.getAll('id').length !== 1) fail(400, 'invalid_request', '缺少 id 参数');
        const versionParams = url.searchParams.getAll('version');
        if (versionParams.length > 1) fail(400, 'invalid_request', 'version 参数重复');
        let requestedVersion = null;
        if (versionParams.length === 1) {
          if (!/^[0-9]{1,15}$/.test(versionParams[0])) fail(400, 'invalid_request', 'version 参数无效');
          requestedVersion = Number(versionParams[0]);
          if (!Number.isSafeInteger(requestedVersion) || requestedVersion < 0) fail(400, 'invalid_request', 'version 参数无效');
        }
        const parsedId = parseItemId(idParam);
        let exported;
        if (credentialContext) {
          if (requestedVersion === null) fail(400, 'credential_binding', '发布凭据必须绑定明确版本');
          const cred = credentialContext.row;
          if (parsedId.kind !== cred.proposal_kind || parsedId.id !== Number(cred.proposal_id)
            || requestedVersion !== Number(cred.job_version)) {
            fail(409, 'credential_binding', '发布凭据与任务或版本不一致');
          }
          exported = await exportApprovedTask(
            env.DB, parsedId.kind, parsedId.id, requestedVersion, env.PUBLIC_ORIGIN, credentialContext, env,
          );
        } else {
          exported = await exportApprovedTask(
            env.DB, parsedId.kind, parsedId.id, requestedVersion, env.PUBLIC_ORIGIN, null, env,
          );
        }
        return jsonResponse(exported);
      }
      if (path === `${ADMIN_PATH}/decision`) {
        if (credentialContext) fail(403, 'credential_scope_forbidden', '发布凭据不能用于审批操作');
        if (method !== 'POST') return jsonResponse({ error: '仅支持 POST 请求', code: 'method_not_allowed' }, 405);
        return await decide(request, env, env.DB, account, resolveBaseline);
      }
      if (path === `${ADMIN_PATH}/credential`) {
        if (credentialContext) fail(403, 'credential_scope_forbidden', '发布凭据不能用于签发新凭据');
        if (method !== 'POST') return jsonResponse({ error: '仅支持 POST 请求', code: 'method_not_allowed' }, 405);
        return await issueCredential(request, env, env.DB, account);
      }
      if (path === `${ADMIN_PATH}/readback` || path === `${ADMIN_PATH}/result`) {
        if (method !== 'POST') return jsonResponse({ error: '仅支持 POST 请求', code: 'method_not_allowed' }, 405);
        return await readback(request, env, env.DB, account, verifyPublishedReadback, credentialContext);
      }
      return jsonResponse({ error: '接口不存在', code: 'not_found' }, 404);
    } catch (error) {
      if (error instanceof AdminPublishError) {
        return jsonResponse({ error: error.message, code: error.code }, error.status);
      }
      return jsonResponse({ error: '管理后台服务暂不可用', code: 'service_unavailable' }, 503);
    }
  };
}

export async function handleAdminPublish(request, env = {}, options = {}) {
  return await createAdminPublishHandler(options)(request, env);
}

export const ADMIN_PUBLISH_JOB_SCHEMA = JOB_SCHEMA;
export default { createAdminPublishHandler, handleAdminPublish, createNativeFixedBucketReadbackVerifier, ADMIN_PUBLISH_JOB_SCHEMA };
