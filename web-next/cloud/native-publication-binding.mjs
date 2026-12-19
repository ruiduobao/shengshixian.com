// Optional minimal publication metadata stored inside the immutable native
// update version JSON (and therefore covered by its version SHA identity).
// Old version files without publication remain readable; new admin readbacks
// require the published version's publication metadata to match this job,
// export digest, expected base, direct/verified parent chain, scope and patch
// collection. Publication metadata is internal and is never returned by public
// feature APIs.

export const NATIVE_PUBLICATION_SCHEMA = 'ctamap.native-publication-binding.v1';
export const NATIVE_PUBLICATION_KEYS = Object.freeze([
  'schema', 'job_id', 'job_version', 'export_digest_sha256',
  'base_root_version', 'base_active_version', 'parent_version',
  'scope_key', 'manifest_sha256', 'patch_collection_sha256',
]);
const HEX64 = /^[0-9a-f]{64}$/;
const JOB_ID_RE = /^[A-Za-z0-9._:-]{1,128}$/;
const SCOPE_KEY_RE = /^[0-9]{4}\/(province|prefecture|county)$/;

function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

export function canonicalStable(value) {
  if (Array.isArray(value)) return `[${value.map(canonicalStable).join(',')}]`;
  if (isObject(value)) {
    const keys = Object.keys(value).filter((key) => value[key] !== undefined).sort();
    return `{${keys.map((key) => `${JSON.stringify(key)}:${canonicalStable(value[key])}`).join(',')}}`;
  }
  return JSON.stringify(value === undefined ? null : value);
}

export async function sha256HexText(text) {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
}

export function validatePublicationMetadata(raw) {
  if (!isObject(raw)) return null;
  const keys = Object.keys(raw).sort();
  const expectedKeys = [...NATIVE_PUBLICATION_KEYS].sort();
  if (keys.length !== expectedKeys.length || keys.some((key, index) => key !== expectedKeys[index])) return null;
  if (raw.schema !== NATIVE_PUBLICATION_SCHEMA) return null;
  if (typeof raw.job_id !== 'string' || !JOB_ID_RE.test(raw.job_id)) return null;
  if (!Number.isSafeInteger(raw.job_version) || raw.job_version < 1) return null;
  for (const field of ['export_digest_sha256', 'base_root_version', 'base_active_version', 'manifest_sha256', 'patch_collection_sha256']) {
    if (typeof raw[field] !== 'string' || !HEX64.test(raw[field])) return null;
  }
  if (raw.parent_version !== null && (typeof raw.parent_version !== 'string' || !HEX64.test(raw.parent_version))) return null;
  if (typeof raw.scope_key !== 'string' || !SCOPE_KEY_RE.test(raw.scope_key)) return null;
  return {
    schema: raw.schema,
    job_id: raw.job_id,
    job_version: raw.job_version,
    export_digest_sha256: raw.export_digest_sha256,
    base_root_version: raw.base_root_version,
    base_active_version: raw.base_active_version,
    parent_version: raw.parent_version,
    scope_key: raw.scope_key,
    manifest_sha256: raw.manifest_sha256,
    patch_collection_sha256: raw.patch_collection_sha256,
  };
}

export async function computePatchCollectionSha256(patches) {
  if (!Array.isArray(patches) || !patches.length) return null;
  const items = [];
  for (const item of patches) {
    if (!isObject(item)
      || typeof item.featureId !== 'string' || !item.featureId
      || typeof item.patchId !== 'string' || !HEX64.test(item.patchId)
      || typeof item.sha256 !== 'string' || !HEX64.test(item.sha256)) return null;
    items.push({ featureId: item.featureId, patchId: item.patchId, sha256: item.sha256 });
  }
  items.sort((a, b) => {
    if (a.featureId !== b.featureId) return a.featureId < b.featureId ? -1 : 1;
    if (a.patchId !== b.patchId) return a.patchId < b.patchId ? -1 : 1;
    return a.sha256 < b.sha256 ? -1 : a.sha256 > b.sha256 ? 1 : 0;
  });
  return sha256HexText(canonicalStable(items));
}

export function validatePublicationSnapshotShape(snapshot) {
  if (!isObject(snapshot)) return null;
  if (snapshot.schema !== 'ctamap-native-feature-updates-v1') return null;
  if (typeof snapshot.baseVersion !== 'string' || !HEX64.test(snapshot.baseVersion)) return null;
  if (snapshot.parentVersion !== null && (typeof snapshot.parentVersion !== 'string' || !HEX64.test(snapshot.parentVersion))) return null;
  if (!isObject(snapshot.scopes)) return null;
  return snapshot;
}

// Verify the exact approved base ancestry. Accepted shapes:
//  - direct base root update: parentVersion===null and baseVersion===approved base_active
//  - direct child: parentVersion===approved base_active
//  - multi-step chain: walk hash-verified parent version files until the approved
//    base_active version is reached; every link file SHA must equal its version id
//    and all snapshots in the chain must share the same baseVersion.
// Membership in activatedVersions or equality with a common root is never used.
export async function verifyApprovedBaseAncestry({ env, snapshot, currentVersion, baseActiveVersion }) {
  if (!isObject(snapshot) || typeof currentVersion !== 'string' || !HEX64.test(currentVersion)) return false;
  if (typeof baseActiveVersion !== 'string' || !HEX64.test(baseActiveVersion)) return false;
  if (currentVersion === baseActiveVersion) return false;
  if (snapshot.parentVersion === null) return snapshot.baseVersion === baseActiveVersion;
  if (snapshot.parentVersion === baseActiveVersion) return true;
  const visited = new Set([currentVersion]);
  let parent = snapshot.parentVersion;
  for (let steps = 0; parent && steps < 256; steps += 1) {
    if (parent === baseActiveVersion) return true;
    if (visited.has(parent)) return false;
    visited.add(parent);
    let obj;
    try {
      obj = await env?.DATA?.get?.(`native-features/updates/versions/${parent}.json`);
      if (!obj) return false;
    } catch { return false; }
    let text;
    try { text = await obj.text(); } catch { return false; }
    if (await sha256HexText(text) !== parent) return false;
    let parentSnapshot;
    try { parentSnapshot = JSON.parse(text); } catch { return false; }
    parentSnapshot = validatePublicationSnapshotShape(parentSnapshot);
    if (!parentSnapshot || parentSnapshot.baseVersion !== snapshot.baseVersion) return false;
    if (parentSnapshot.parentVersion === null) return false;
    parent = parentSnapshot.parentVersion;
  }
  return false;
}
