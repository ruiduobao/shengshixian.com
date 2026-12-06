import { ApiError, bad, constantEqual, identifier, positive } from './protocol.mjs';
import { boundarySnapshotCheck, checkSharedBoundary } from './shared-boundary.mjs';

const sourceJoin = 'LEFT JOIN baseline_sources s ON s.dataset = f.dataset AND s.source_sha256 = f.source_sha256';
const metadata = 'v.*, f.dataset, f.source_sha256, f.baseline_sha256, s.metadata AS source_metadata';
const joinedVersions = `FROM versions v JOIN features f ON f.year = v.year AND f.id = v.feature_id ${sourceJoin}`;
const dispositionJoin = 'LEFT JOIN proposal_dispositions d ON d.proposal_id = p.id';
const dispositionFields = 'd.action AS disposition, d.created_at AS disposed_at';
const selectProposal = `SELECT p.*, ${dispositionFields}, f.properties, f.dataset, f.source_sha256, f.baseline_sha256, s.metadata AS source_metadata,
    base.geometry_sha256 AS base_geometry_sha256,
    g_base.body AS base_geometry, g_proposed.body AS proposed_geometry,
    (SELECT max(version) FROM versions WHERE year = p.year AND feature_id = p.feature_id) AS current_version
  FROM proposals p ${dispositionJoin} JOIN features f ON f.year = p.year AND f.id = p.feature_id ${sourceJoin}
  JOIN versions base ON base.year = p.year AND base.feature_id = p.feature_id AND base.version = p.base_version
  JOIN geometries g_base ON g_base.sha256 = base.geometry_sha256
  JOIN geometries g_proposed ON g_proposed.sha256 = p.geometry_sha256`;

export const notFound = () => new ApiError(404, 'not_found', 'Record not found.');

export function baseline(row) {
  return { dataset: row.dataset, sourceSha256: row.source_sha256, sha256: row.baseline_sha256,
    source: row.source_metadata ? JSON.parse(row.source_metadata) : null };
}

function feature(row, geometry, version) {
  return {
    type: 'Feature',
    id: row.feature_id,
    properties: { ...JSON.parse(row.properties), year: row.year, featureId: row.feature_id, version },
    geometry: JSON.parse(geometry),
  };
}

function formatVersion(row) {
  return {
    year: row.year,
    featureId: row.feature_id,
    version: row.version,
    geometrySha256: row.geometry_sha256,
    origin: row.proposal_id ? 'accepted-proposal' : 'baseline',
    baseline: baseline(row),
    proposalId: row.proposal_id,
    note: row.note,
    actor: row.actor,
    createdAt: row.created_at,
    ...(row.geometry === undefined ? {} : { feature: feature(row, row.geometry, row.version) }),
  };
}

function summary(row) {
  return {
    id: row.id,
    year: row.year,
    featureId: row.feature_id,
    baseVersion: row.base_version,
    geometrySha256: row.geometry_sha256,
    title: row.title,
    note: row.note,
    status: row.disposition ?? row.status,
    revision: row.revision + (row.disposition ? 1 : 0),
    acceptedVersion: row.accepted_version,
    rejectionReason: row.rejection_reason,
    createdAt: row.created_at,
    updatedAt: row.disposed_at ?? row.updated_at,
  };
}

function proposal(row) {
  return {
    ...summary(row),
    baseline: baseline(row),
    currentVersion: row.current_version,
    baseGeometrySha256: row.base_geometry_sha256,
    baseFeature: feature(row, row.base_geometry, row.base_version),
    proposedFeature: feature(row, row.proposed_geometry, row.accepted_version ?? row.base_version),
  };
}

function page(rows, limit, value) {
  return { rows: rows.slice(0, limit), nextCursor: rows.length > limit ? String(value(rows[limit - 1])) : null };
}

function limitFor(query, max = 50) {
  return query.has('limit') ? positive(query.get('limit'), 'limit', max) : max;
}

export async function getYears(db) {
  const { results } = await db.prepare('SELECT DISTINCT year FROM features ORDER BY year').all();
  return { years: results.map((row) => row.year) };
}

export async function getFeatures(db, year, query, cursor, province) {
  const limit = limitFor(query, 20);
  const { results } = await db.prepare(`SELECT v.year, v.feature_id, v.version, f.properties, g.body AS geometry
    FROM features f JOIN versions v ON v.year = f.year AND v.feature_id = f.id
      AND v.version = (SELECT max(version) FROM versions WHERE year = f.year AND feature_id = f.id)
    JOIN geometries g ON g.sha256 = v.geometry_sha256
    WHERE f.year = ? AND f.id > ? ${province ? 'AND f.province_code = ?' : ''} ORDER BY f.id LIMIT ?`)
    .bind(year, cursor, ...(province ? [province] : []), limit + 1).all();
  const result = page(results, limit, (row) => row.feature_id);
  return {
    type: 'FeatureCollection', year, nextCursor: result.nextCursor,
    features: result.rows.map((row) => feature(row, row.geometry, row.version)),
  };
}

export async function getChanges(db, year, provinceCode, query) {
  const limit = limitFor(query, 20);
  const scope = `${year}:${provinceCode}`;
  let cursorRevision = null;
  let after = '';
  if (query.has('cursor')) {
    const cursor = query.get('cursor').split(':');
    if (query.getAll('cursor').length > 1 || cursor.length !== 4 || `${cursor[0]}:${cursor[1]}` !== scope ||
        !/^[0-9a-f]{32}$/.test(cursor[2])) bad('Invalid changes cursor for this scope.');
    cursorRevision = cursor[2];
    after = identifier(cursor[3], 'cursor');
  }

  // The scope and page must observe the same snapshot even on the first request.
  const [state, pageRows] = await db.batch([
    db.prepare(`SELECT shard_sha256, feature_count, revision FROM boundary_scopes
      WHERE year = ? AND province_code = ?`).bind(year, provinceCode),
    db.prepare(`SELECT b.feature_id, b.version, v.proposal_id, v.geometry_sha256, g.body AS geometry
      FROM boundary_scopes s JOIN accepted_boundaries b ON b.year = s.year AND b.province_code = s.province_code
      JOIN versions v ON v.year = b.year AND v.feature_id = b.feature_id AND v.version = b.version
      JOIN geometries g ON g.sha256 = v.geometry_sha256
      WHERE s.year = ? AND s.province_code = ? AND s.shard_sha256 IS NOT NULL
        AND (? IS NULL OR s.revision = ?) AND b.feature_id > ? ORDER BY b.feature_id LIMIT ?`)
      .bind(year, provinceCode, cursorRevision, cursorRevision, after, limit + 1),
  ]);
  const baseline = state.results[0];
  if (!baseline) throw notFound();
  const revision = `${scope}:${baseline.revision}`;
  if (cursorRevision !== null && cursorRevision !== baseline.revision) {
    throw new ApiError(409, 'changes_revision_conflict', 'Accepted boundaries or the baseline changed. Restart from the first page.', { revision });
  }
  if (!baseline.shard_sha256) {
    throw new ApiError(409, 'baseline_unavailable', 'This scope has no single verified baseline shard.');
  }
  const result = page(pageRows.results, limit, (row) => `${revision}:${row.feature_id}`);
  return {
    year, provinceCode, revision,
    baseline: cursorRevision === null ? { sha256: baseline.shard_sha256, count: baseline.feature_count } : null,
    changes: result.rows.map((row) => ({
      featureId: row.feature_id, version: row.version, proposalId: row.proposal_id,
      geometrySha256: row.geometry_sha256, geometry: JSON.parse(row.geometry),
    })),
    nextCursor: result.nextCursor,
  };
}

export async function getVersion(db, year, id, version) {
  const row = await db.prepare(`SELECT ${metadata}, f.properties, g.body AS geometry
    ${joinedVersions} JOIN geometries g ON g.sha256 = v.geometry_sha256
    WHERE v.year = ? AND v.feature_id = ? ${version ? 'AND v.version = ?' : ''} ORDER BY v.version DESC LIMIT 1`)
    .bind(year, id, ...(version ? [version] : [])).first();
  if (!row) throw notFound();
  return { version: formatVersion(row) };
}

export async function getVersions(db, year, id, query) {
  const limit = limitFor(query);
  const cursor = query.has('cursor') ? positive(query.get('cursor'), 'cursor') : 0;
  const { results } = await db.prepare(`SELECT ${metadata} ${joinedVersions}
    WHERE v.year = ? AND v.feature_id = ? AND v.version > ? ORDER BY v.version LIMIT ?`)
    .bind(year, id, cursor, limit + 1).all();
  if (!results.length && !cursor) throw notFound();
  const result = page(results, limit, (row) => row.version);
  return { versions: result.rows.map(formatVersion), nextCursor: result.nextCursor };
}

export async function getProposals(db, query, year, id, province) {
  const limit = limitFor(query);
  const status = query.get('status');
  if (status !== null && !['pending', 'accepted', 'rejected', 'withdrawn'].includes(status)) bad('Invalid public status.');
  const cursor = query.has('cursor') ? positive(query.get('cursor'), 'cursor') : null;
  const joins = province ? 'JOIN features f INDEXED BY features_by_province ON f.year = p.year AND f.id = p.feature_id' : '';
  const yearColumn = province ? 'f.year' : 'p.year';
  const { results } = await db.prepare(`SELECT p.rowid AS seq, p.*, ${dispositionFields}
    FROM proposals p ${joins} ${dispositionJoin} WHERE p.status <> 'draft'
    ${year ? `AND ${yearColumn} = ?` : ''} ${province ? 'AND f.province_code = ?' : ''}
    ${id ? 'AND p.feature_id = ?' : ''} ${status ? 'AND COALESCE(d.action, p.status) = ?' : ''}
    ${cursor ? 'AND p.rowid < ?' : ''} ORDER BY p.rowid DESC LIMIT ?`)
    .bind(...[year, province, id, status, cursor].filter((value) => value !== null), limit + 1).all();
  const result = page(results, limit, (row) => row.seq);
  return { proposals: result.rows.map(summary), nextCursor: result.nextCursor };
}

function owns(row, authorHash) {
  return Boolean(authorHash && constantEqual(row.author_hash, authorHash));
}

function checkOwner(row, authorHash) {
  if (!owns(row, authorHash)) throw notFound();
}

export async function getOwnedSummary(db, id, authorHash) {
  const row = await db.prepare(`SELECT p.*, ${dispositionFields}
    FROM proposals p ${dispositionJoin} WHERE p.id = ?`).bind(id).first();
  if (!row) throw notFound();
  checkOwner(row, authorHash);
  return { proposal: summary(row) };
}

export async function getProposal(db, id, authorHash) {
  const row = await db.prepare(`${selectProposal} WHERE p.id = ?`).bind(id).first();
  if (!row) throw notFound();
  const authorOwned = owns(row, authorHash);
  if (row.status === 'draft' && !authorOwned) throw notFound();
  return { proposal: { ...proposal(row), ...(authorOwned ? { authorOwned } : {}) } };
}

export async function disposeProposal(db, { id, authorHash, revision, action }, at) {
  const expectedStatus = action === 'voided' ? 'draft' : 'pending';
  const row = await db.prepare(`INSERT INTO proposal_dispositions (proposal_id, from_revision, action, created_at)
    SELECT p.id, p.revision, ?, ? FROM proposals p ${dispositionJoin}
    WHERE p.id = ? AND p.author_hash = ? AND p.revision = ? AND p.status = ? AND d.proposal_id IS NULL
    RETURNING proposal_id`).bind(action, at, id, authorHash, revision, expectedStatus).first();
  const result = await getProposal(db, id, authorHash);
  const latest = result.proposal;
  if (row || (latest.status === action && latest.revision === revision + 1)) return result;
  const details = { revision: latest.revision, status: latest.status, currentVersion: latest.currentVersion };
  if (latest.revision !== revision) throw new ApiError(409, 'stale_revision', 'Load the latest proposal revision.', details);
  throw new ApiError(409, 'invalid_transition', 'This action is unavailable for the current proposal status.', details);
}

export async function getEvents(db, id, query, authorHash) {
  const view = query.get('view');
  if ((view !== null && view !== 'summary') || query.getAll('view').length > 1) bad('Invalid event view.');
  const revision = query.has('revision') ? positive(query.get('revision'), 'revision') : null;
  if (revision !== null && (view || query.has('cursor') || query.has('limit') || query.getAll('revision').length > 1)) {
    bad('Request a revision without view, cursor or limit.');
  }
  const includeGeometry = view !== 'summary';
  const limit = revision === null ? limitFor(query, 15) : 1;
  const cursor = query.has('cursor') ? positive(query.get('cursor'), 'cursor') : 0;
  const row = await db.prepare('SELECT status, author_hash FROM proposals WHERE id = ?').bind(id).first();
  if (!row) throw notFound();
  if (row.status === 'draft') checkOwner(row, authorHash);
  const { results } = await db.prepare(`WITH audit AS (
      SELECT * FROM proposal_events WHERE proposal_id = ?
      UNION ALL
      SELECT d.proposal_id, d.from_revision + 1, d.action, d.action, source.base_version,
        source.geometry_sha256, source.title, source.note, NULL, NULL, 'author', d.created_at
      FROM proposal_dispositions d JOIN proposal_events source
        ON source.proposal_id = d.proposal_id AND source.revision = d.from_revision
      WHERE d.proposal_id = ?
    ) SELECT e.*, previous.geometry_sha256 AS base_geometry_sha256
    ${includeGeometry ? ', p.year, p.feature_id, f.properties, g.body AS geometry' : ''}
    FROM audit e JOIN proposals p ON p.id = e.proposal_id
    JOIN versions previous ON previous.year = p.year AND previous.feature_id = p.feature_id AND previous.version = e.base_version
    ${includeGeometry ? `JOIN geometries g ON g.sha256 = e.geometry_sha256
    JOIN features f ON f.year = p.year AND f.id = p.feature_id` : ''}
    WHERE e.revision ${revision === null ? '>' : '='} ? ORDER BY e.revision LIMIT ?`)
    .bind(id, id, revision ?? cursor, revision === null ? limit + 1 : limit).all();
  if (revision !== null && !results.length) throw notFound();
  const result = page(results, limit, (event) => event.revision);
  return { events: result.rows.map((event) => ({
    type: event.action,
    status: event.status,
    revision: event.revision,
    baseVersion: event.base_version,
    baseGeometrySha256: event.base_geometry_sha256,
    geometrySha256: event.geometry_sha256,
    title: event.title,
    note: event.note,
    reason: ['accepted', 'rejected'].includes(event.action) ? event.reason : null,
    acceptedVersion: event.accepted_version,
    actor: event.actor,
    at: event.created_at,
    ...(includeGeometry ? { feature: feature(event, event.geometry, event.accepted_version ?? event.base_version) } : {}),
  })), nextCursor: result.nextCursor };
}

const openProposalCheck = 'NOT EXISTS (SELECT 1 FROM proposal_dispositions WHERE proposal_id = proposals.id)';
const currentCheck = `base_version = (SELECT max(version) FROM versions
  WHERE year = proposals.year AND feature_id = proposals.feature_id)`;
const changedCheck = `geometry_sha256 <> (SELECT geometry_sha256 FROM versions
  WHERE year = proposals.year AND feature_id = proposals.feature_id AND version = proposals.base_version)`;

async function withGeometry(db, geometry, mutation) {
  if (!geometry) return mutation.first();
  const { hash, body } = geometry;
  const [, result] = await db.batch([
    db.prepare('INSERT INTO geometries (sha256, body) VALUES (?, ?) ON CONFLICT (sha256) DO NOTHING').bind(hash, body),
    mutation,
    db.prepare(`DELETE FROM geometries WHERE sha256 = ?
      AND NOT EXISTS (SELECT 1 FROM versions WHERE geometry_sha256 = ?)
      AND NOT EXISTS (SELECT 1 FROM proposal_events WHERE geometry_sha256 = ?)`).bind(hash, hash, hash),
  ]);
  return result.results[0] ?? null;
}

async function snapshot(db, row) {
  const inputs = await db.prepare(`SELECT f.properties, f.dataset, f.source_sha256, f.baseline_sha256, s.metadata AS source_metadata,
    v.geometry_sha256 AS base_geometry_sha256, gb.body AS base_geometry, gp.body AS proposed_geometry,
    (SELECT max(version) FROM versions WHERE year = f.year AND feature_id = f.id) AS current_version
    FROM features f JOIN versions v ON v.year = f.year AND v.feature_id = f.id ${sourceJoin}
    JOIN geometries gb ON gb.sha256 = v.geometry_sha256 JOIN geometries gp ON gp.sha256 = ?
    WHERE f.year = ? AND f.id = ? AND v.version = ?`)
    .bind(row.geometry_sha256, row.year, row.feature_id, row.base_version).first();
  return { proposal: proposal({ ...row, ...inputs }) };
}

export async function createProposal(db, input, at) {
  const mutation = db.prepare(`INSERT INTO proposals (id, year, feature_id, author_hash, base_version, geometry_sha256,
    title, note, status, revision, last_action, last_actor, created_at, updated_at)
    SELECT ?, v.year, v.feature_id, ?, v.version, COALESCE(?, v.geometry_sha256), ?, ?, 'draft', 1, 'created', 'author', ?, ?
    FROM versions v WHERE v.year = ? AND v.feature_id = ? AND v.version = ?
    AND v.version = (SELECT max(version) FROM versions WHERE year = v.year AND feature_id = v.feature_id) RETURNING *`)
    .bind(input.id, input.authorHash, input.geometry?.hash ?? null, input.title, input.note, at, at,
      input.year, input.featureId, input.baseVersion);
  const row = await withGeometry(db, input.geometry, mutation);
  if (row) return snapshot(db, row);
  const current = (await getVersion(db, input.year, input.featureId)).version.version;
  throw new ApiError(409, 'stale_base', 'Load the current server version before creating the proposal.', { currentVersion: current });
}

export async function assertOwner(db, id, authorHash) {
  const row = await db.prepare('SELECT author_hash FROM proposals WHERE id = ?').bind(id).first();
  if (!row) throw notFound();
  checkOwner(row, authorHash);
}

export async function changeProposal(db, input, at) {
  const { action, actor, id, revision, authorHash, baseVersion, expectedCurrentVersion, geometry, title, note, reason } = input;
  const requestedBase = baseVersion ?? expectedCurrentVersion ?? null;
  let mutation, validation;
  if (action === 'updated') {
    mutation = db.prepare(`UPDATE proposals SET title = COALESCE(?, title), note = COALESCE(?, note),
      base_version = COALESCE(?, base_version), geometry_sha256 = COALESCE(?, geometry_sha256),
      revision = revision + 1, last_action = 'updated', last_actor = 'author', updated_at = ?
      WHERE id = ? AND revision = ? AND author_hash = ? AND status IN ('draft', 'pending', 'rejected')
      AND ${openProposalCheck}
      AND (? IS NULL OR ? = (SELECT max(version) FROM versions WHERE year = proposals.year AND feature_id = proposals.feature_id))
      AND (status <> 'pending' OR ? IS NULL OR ? <> (SELECT geometry_sha256 FROM versions
        WHERE year = proposals.year AND feature_id = proposals.feature_id AND version = ?)) RETURNING *`)
      .bind(title, note, baseVersion, geometry?.hash ?? null, at, id, revision, authorHash,
        requestedBase, requestedBase, baseVersion, geometry?.hash ?? null, baseVersion);
  } else {
    const author = action === 'submitted';
    const needsCurrent = action !== 'rejected';
    const status = author ? 'pending' : action;
    const target = `id = ? AND revision = ? ${author ? "AND author_hash = ? AND status IN ('draft', 'rejected')" : "AND status = 'pending'"}
      AND ${openProposalCheck} ${needsCurrent ? `AND ${currentCheck} AND ${changedCheck}` : ''}`;
    const targetArgs = [id, revision, ...(author ? [authorHash] : [])];
    validation = needsCurrent ? await checkSharedBoundary(db, target, targetArgs) : null;
    if (!needsCurrent || validation) {
      mutation = db.prepare(`UPDATE proposals SET status = ?, rejection_reason = ?,
        accepted_version = CASE WHEN ? = 'accepted' THEN base_version + 1 ELSE NULL END,
        revision = revision + 1, last_action = ?, last_actor = ?, updated_at = ?
        WHERE ${target} ${validation ? `AND ${boundarySnapshotCheck}` : ''} RETURNING *`)
        .bind(status, reason, status, action, actor, at, ...targetArgs, ...(validation ? [validation.revision] : []));
    }
  }
  const row = mutation ? await withGeometry(db, geometry, mutation) : null;
  if (row) {
    const result = await snapshot(db, row);
    return validation ? { ...result, topology: validation.topology } : result;
  }
  const state = await db.prepare(`SELECT p.revision, p.status, p.author_hash, p.base_version, ${dispositionFields},
      p.geometry_sha256, v.version AS current_version, v.geometry_sha256 AS current_geometry
    FROM proposals p ${dispositionJoin} JOIN versions v ON v.year = p.year AND v.feature_id = p.feature_id
    WHERE p.id = ? ORDER BY v.version DESC LIMIT 1`).bind(id).first();
  if (!state || (!authorHash && state.status === 'draft')) throw notFound();
  if (authorHash) checkOwner(state, authorHash);
  const details = { revision: state.revision + (state.disposition ? 1 : 0), status: state.disposition ?? state.status, currentVersion: state.current_version };
  if (details.revision !== revision) throw new ApiError(409, 'stale_revision', 'Load the latest proposal revision.', details);
  if (state.disposition) throw new ApiError(409, 'invalid_transition', 'This proposal was closed by its author.', details);
  if ((action === 'submitted' || action === 'accepted' || requestedBase !== null) &&
      (requestedBase ?? state.base_version) !== state.current_version) {
    throw new ApiError(409, 'stale_base', 'Rebase against the current server version.', details);
  }
  if ((action === 'submitted' || action === 'accepted' || (geometry && state.status === 'pending')) &&
      (geometry?.hash ?? state.geometry_sha256) === state.current_geometry) {
    throw new ApiError(409, 'unchanged_geometry', 'The proposal must change the current geometry.', details);
  }
  if (validation) {
    throw new ApiError(409, 'boundary_neighborhood_changed', '同年现行边界在核验时发生变化，请重试以重新检查邻区。', details);
  }
  throw new ApiError(409, 'invalid_transition', 'This action is unavailable for the current proposal status.', details);
}
