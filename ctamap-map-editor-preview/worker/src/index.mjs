import { ApiError, PROVINCE, bad, geometryBody, identifier, positive, readBody, sha256, text } from './protocol.mjs';
import { authorDigest, checkPosting, limit, maintainerAuth, newEditToken, serviceConfig, values } from './auth.mjs';
import { validateTopology } from './geometry.mjs';
import { assertOwner, changeProposal, createProposal, disposeProposal, getChanges, getEvents, getFeatures, getOwnedSummary,
  getProposal, getProposals, getVersion, getVersions, getYears, notFound } from './store.mjs';

const actionNames = { submit: 'submitted', accept: 'accepted', reject: 'rejected' };

function allowedOrigin(request, url, env) {
  const origin = request.headers.get('Origin');
  return origin && origin !== 'null' && (origin === url.origin || values(env.ALLOWED_ORIGINS).includes(origin)) ? origin : null;
}

function responseHeaders(request, origin) {
  const headers = new Headers({
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Vary': 'Origin',
  });
  if (origin) {
    headers.set('Access-Control-Allow-Origin', origin);
    headers.set('Access-Control-Allow-Credentials', 'true');
  } else if (request.method === 'GET' && !request.headers.has('Authorization')) {
    headers.set('Access-Control-Allow-Origin', '*');
  }
  return headers;
}

async function proposedGeometry(body) {
  if (body === null) return null;
  validateTopology(JSON.parse(body));
  return { body, hash: await sha256(body) };
}

function readFeatureRoute(db, url, match) {
  const year = positive(match[1], 'year', 9999);
  const id = match[2] ? identifier(match[2], 'featureId') : null;
  const query = url.searchParams;
  if (!id) {
    const cursor = query.has('cursor') ? identifier(query.get('cursor'), 'cursor') : '';
    const province = query.get('provinceCode');
    if (province !== null && !PROVINCE.test(province)) bad('Invalid provinceCode.');
    return getFeatures(db, year, query, cursor, province);
  }
  if (!match[3]) return getVersion(db, year, id, null);
  if (!match[4]) return getVersions(db, year, id, query);
  return getVersion(db, year, id, positive(match[4], 'version'));
}

export function createWorker({ fetchUpstream = fetch, clock = Date.now } = {}) {
  const maintainer = maintainerAuth(fetchUpstream);

  async function route(request, url, env, db) {
    const path = url.pathname;
    const query = url.searchParams;
    const now = clock();
    const at = new Date(now).toISOString();
    if (request.method === 'GET') {
      if (path === '/api/config') return serviceConfig(request, env);
      if (path === '/api/years') return getYears(db);
      const changes = /^\/api\/years\/([^/]+)\/changes$/.exec(path);
      if (changes) {
        const year = positive(changes[1], 'year', 9999);
        const province = query.get('provinceCode');
        if (!province || !PROVINCE.test(province) || query.getAll('provinceCode').length > 1) bad('Invalid provinceCode.');
        return getChanges(db, year, province, query);
      }
      const feature = /^\/api\/years\/([^/]+)\/features(?:\/([^/]+)(\/(?:versions)(?:\/([^/]+))?)?)?$/.exec(path);
      if (feature) return readFeatureRoute(db, url, feature);
      if (path === '/api/proposals') {
        const year = query.has('year') ? positive(query.get('year'), 'year', 9999) : null;
        const id = query.has('featureId') ? identifier(query.get('featureId'), 'featureId') : null;
        const province = query.get('provinceCode');
        if (province !== null && !PROVINCE.test(province)) bad('Invalid provinceCode.');
        return getProposals(db, query, year, id, province);
      }
    }
    if (request.method === 'POST' && path === '/api/proposals') {
      const body = await readBody(request, ['year', 'featureId', 'baseVersion', 'title', 'note', 'geometry', 'turnstileToken']);
      const id = crypto.randomUUID();
      const editToken = newEditToken();
      const input = {
        id, authorHash: await sha256(`${id}:${editToken}`),
        year: positive(body.year, 'year', 9999), featureId: identifier(body.featureId, 'featureId'),
        baseVersion: positive(body.baseVersion, 'baseVersion'), title: text(body.title, 'title', 120, true),
        note: text(body.note ?? '', 'note', 2000),
      };
      const geometry = body.geometry === undefined ? null : geometryBody(body.geometry);
      await checkPosting(request, env, db, body.turnstileToken, now, fetchUpstream);
      return { ...await createProposal(db, { ...input, geometry: await proposedGeometry(geometry) }, at), editToken };
    }
    const match = /^\/api\/proposals\/([^/]+)(?:\/(events|summary|submit|accept|reject|void|withdraw))?$/.exec(path);
    if (!match) throw notFound();
    const id = identifier(match[1], 'proposal id');
    const command = match[2];
    const method = request.method;
    if (method === 'GET' && (!command || command === 'events' || command === 'summary')) {
      const digest = await authorDigest(request, id);
      if (command === 'summary') return getOwnedSummary(db, id, digest);
      return command ? getEvents(db, id, query, digest) : getProposal(db, id, digest);
    }
    const edit = method === 'PATCH' && !command;
    const disposition = method === 'POST' && (command === 'void' || command === 'withdraw');
    const author = edit || disposition || (method === 'POST' && command === 'submit');
    const review = method === 'POST' && (command === 'accept' || command === 'reject');
    if (!author && !review) throw notFound();
    const digest = author ? await authorDigest(request, id) : null;
    if (author) {
      if (!digest) throw notFound();
      await assertOwner(db, id, digest);
      await limit(db, 'author', digest, 24, now);
    }
    const actor = review ? await maintainer(request, env, now) : 'author';
    const fields = edit ? ['revision', 'baseVersion', 'expectedCurrentVersion', 'geometry', 'title', 'note'] : ['revision'];
    if (command === 'reject') fields.push('reason');
    const body = await readBody(request, fields);
    const revision = positive(body.revision, 'revision');
    if (disposition) return disposeProposal(db, { id, authorHash: digest, revision,
      action: command === 'void' ? 'voided' : 'withdrawn' }, at);
    const hasGeometry = Object.hasOwn(body, 'geometry');
    const hasBase = Object.hasOwn(body, 'baseVersion');
    if (edit && ((!hasGeometry && !Object.hasOwn(body, 'title') && !Object.hasOwn(body, 'note')) || hasBase !== hasGeometry)) {
      bad('Send at least one change. Sending geometry requires its current baseVersion.');
    }
    return changeProposal(db, {
      id, authorHash: digest, actor, action: edit ? 'updated' : actionNames[command],
      revision, baseVersion: hasBase ? positive(body.baseVersion, 'baseVersion') : null,
      expectedCurrentVersion: Object.hasOwn(body, 'expectedCurrentVersion') ? positive(body.expectedCurrentVersion, 'expectedCurrentVersion') : null,
      geometry: await proposedGeometry(hasGeometry ? geometryBody(body.geometry) : null),
      title: Object.hasOwn(body, 'title') ? text(body.title, 'title', 120, true) : null,
      note: Object.hasOwn(body, 'note') ? text(body.note, 'note', 2000) : null,
      reason: command === 'reject' ? text(body.reason, 'reason', 2000, true) : null,
    }, at);
  }

  return {
    async fetch(request, env) {
      const url = new URL(request.url);
      const origin = allowedOrigin(request, url, env);
      const headers = responseHeaders(request, origin);
      try {
        if (!url.pathname.startsWith('/api/')) throw notFound();
        if (request.method === 'OPTIONS') {
          if (!origin) throw new ApiError(403, 'origin_denied', 'This browser origin is not allowed.');
          headers.set('Access-Control-Allow-Methods', 'GET, POST, PATCH, OPTIONS');
          headers.set('Access-Control-Allow-Headers', 'Content-Type, Authorization');
          headers.set('Access-Control-Max-Age', '600');
          return new Response(null, { status: 204, headers });
        }
        if (request.method !== 'GET' && request.headers.has('Origin') && !origin) {
          throw new ApiError(403, 'origin_denied', 'This browser origin is not allowed.');
        }
        const db = env.DB?.withSession('first-primary');
        const payload = await route(request, url, env, db);
        const created = Object.hasOwn(payload, 'editToken');
        if (created) headers.set('Location', `/api/proposals/${payload.proposal.id}`);
        return Response.json(payload, { status: created ? 201 : 200, headers });
      } catch (error) {
        if (error instanceof ApiError) {
          for (const [key, value] of Object.entries(error.headers || {})) headers.set(key, value);
          return Response.json({ error: { code: error.code, message: error.message,
            ...(error.details ? { details: error.details } : {}) } }, { status: error.status, headers });
        }
        console.error('CTAmap review request failed', error instanceof Error ? error.message : 'Unknown error');
        return Response.json({ error: { code: 'internal_error', message: 'The request could not be completed.' } }, { status: 500, headers });
      }
    },
  };
}

export default createWorker();
