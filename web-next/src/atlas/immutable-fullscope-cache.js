/*
 * Narrow browser Cache Storage layer for immutable anonymous full-scope reads.
 *
 * DESIGN (r2, per review):
 *   - Network fetch ALWAYS uses `credentials: 'omit'`: JS cannot see cookies the
 *     browser attaches automatically, so only omit actually proves the read is
 *     anonymous. Any auth header passed in opts.headers also disqualifies caching.
 *   - Persistent caching happens ONLY when the server sends an authoritative
 *     `X-CTAmap-Immutable-Revision` (emitted by native-features.mjs for verified
 *     phase complete-scope reads where no D1 overlay was applied). Full roots
 *     or overlay/review-affected responses never carry it -> never persisted.
 *   - Warm reads revalidate with `If-None-Match: "<stored revision>"`:
 *       304 -> reuse the stored body (zero body bytes, immediate invalidation);
 *       200 -> store the new body + new revision (or drop entry if now ineligible).
 *     There is NO TTL/short-lived freeze: a changed server revision invalidates
 *     immediately, and stale entries are never served without server confirmation.
 *   - Wrong root, abort, decode budget (MAX_STORED_BYTES), and original
 *     coordinates (body stored verbatim) are preserved. No geometry rewriting,
 *     no /api/features fallback, no private/editor API, no business queue.
 */

import { sanitizePublicMessage } from '../publicErrors.js'

const SCHEMA = 'ctamap-native-immutable-fullscope-v2';
const CACHE_NAME = `ctamap-native-immutable-fullscope:${SCHEMA}`;
const URL_PREFIX = '/__ctamap_immutable_fullscope/';
const MAX_STORED_BYTES = 64 * 1024 * 1024; // worker maxStreamBytes ceiling
// Bounded retention so root switches cannot accumulate old entries forever.
// Production full-scope body text is ~27.7MB, so 64MiB keeps about 2 entries.
const MAX_CACHE_ENTRIES = 4;
const MAX_TOTAL_BYTES = 64 * 1024 * 1024;

const AUTH_HEADERS = [
  'authorization',
  'cookie',
  'cf-access-jwt-assertion',
  'proxy-authorization',
];
const encoder = new TextEncoder();
const byteLength = (text) => encoder.encode(text).byteLength;

function hasCredentials(headers) {
  if (!headers || typeof headers.get !== 'function') return false;
  for (const name of AUTH_HEADERS) {
    const value = headers.get(name);
    if (typeof value === 'string' && value.trim() !== '') return true;
  }
  return false;
}

function isReviewedOverlay(value) {
  if (value === true) return true;
  if (!value || typeof value !== 'object') return false;
  if (value.applied === true) return true;
  const status = typeof value.status === 'string' ? value.status.toLowerCase() : '';
  if (status === 'applied' || status === 'legacy') return true;
  const count = Number(value.count ?? value.scopeCount ?? 0);
  return Number.isFinite(count) && count > 0;
}

/** Whether this request is even a candidate for the narrow cache path. */
export function isImmutableFullScope(params, init = {}) {
  if (!params || typeof params !== 'object') return false;
  if (String(params.method || 'GET').toUpperCase() !== 'GET') return false;
  const featureId = params.featureId == null ? '' : String(params.featureId).trim();
  if (featureId !== '') return false;
  if (String(params.level || '') !== 'province' || String(params.province || '') !== 'all') return false;
  const year = Number(params.year);
  if (!Number.isInteger(year) || year < 1949 || year > 2026) return false;
  const rootVersion = typeof params.rootVersion === 'string' ? params.rootVersion.trim() : '';
  if (!rootVersion) return false;
  // Explicit anonymous assertion + no auth headers; actual fetch uses omit.
  if (params.anonymous !== true) return false;
  if (params.private === true || params.draft === true) return false;
  if (init && hasCredentials(init.headers)) return false;
  return true;
}

function cacheApi() {
  const api = globalThis.caches;
  return api && typeof api.open === 'function' ? api : null;
}

function cacheOrigin() {
  try {
    if (globalThis.location && typeof globalThis.location.origin === 'string'
      && globalThis.location.origin !== 'null') {
      return globalThis.location.origin;
    }
  } catch { /* ignore */ }
  return 'https://www.shengshixian.com';
}

export function buildKeyUrl(params) {
  const rootVersion = String(params.rootVersion).trim();
  const segments = [
    SCHEMA,
    rootVersion,
    String(params.year),
    String(params.level),
    String(params.province),
  ].map((value) => encodeURIComponent(String(value)));
  return `${cacheOrigin()}${URL_PREFIX}${segments.join('/')}`;
}

function contentLengthOf(headers) {
  if (!headers || typeof headers.get !== 'function') return null;
  const raw = headers.get('content-length');
  if (typeof raw !== 'string' || !/^[0-9]+$/.test(raw.trim())) return null;
  const value = Number(raw.trim());
  return Number.isSafeInteger(value) && value > 0 ? value : null;
}

function headerOf(headers, name) {
  return headers && typeof headers.get === 'function' ? headers.get(name) : null;
}

function validRevision(value, rootVersion) {
  if (typeof value !== 'string' || value.length < 16 || value.length > 4096) return false;
  if (!value.startsWith(`${rootVersion}.`)) return false;
  const rest = value.slice(rootVersion.length + 1);
  // New opaque revision: "<rootVersion>.<64-hex digest>". The digest binds the
  // internal root/year pins and the review watermark without exposing either.
  if (/^[0-9a-f]{64}$/.test(rest)) return true;
  // Legacy pinned revision accepted for already-cached entries and older
  // servers: "<rootVersion>.<pins...>.rev:<digits>".
  return /\.rev:[0-9]+$/.test(value);
}

async function readCached(cache, keyUrl, rootVersion) {
  let cached;
  try {
    cached = await cache.match(new Request(keyUrl, { method: 'GET' }));
  } catch {
    return null;
  }
  if (!cached || cached.status !== 200) return null;
  const length = contentLengthOf(cached.headers);
  if (length !== null && length > MAX_STORED_BYTES) return null;
  if (headerOf(cached.headers, 'X-CTAmap-Cached-Schema') !== SCHEMA) return null;
  if (headerOf(cached.headers, 'X-CTAmap-Cached-Root-Version') !== rootVersion) return null;
  const revision = headerOf(cached.headers, 'X-CTAmap-Cached-Revision');
  if (!validRevision(revision, rootVersion)) return null;
  let text;
  try { text = await cached.text(); } catch { return null; }
  if (typeof text !== 'string' || byteLength(text) > MAX_STORED_BYTES) return null;
  return { text, revision };
}

async function writeCached(cache, keyUrl, body, rootVersion, revision, extraHeaders, cachedAt = Date.now()) {
  const headers = new Headers({
    'Content-Type': 'application/json; charset=utf-8',
    'X-CTAmap-Cached-Schema': SCHEMA,
    'X-CTAmap-Cached-Root-Version': rootVersion,
    'X-CTAmap-Cached-Revision': revision,
    'X-CTAmap-Cached-At': String(Number.isFinite(cachedAt) ? cachedAt : Date.now()),
    'Content-Length': String(byteLength(body)),
  });
  for (const [name, value] of Object.entries(extraHeaders || {})) {
    if (/^[A-Za-z0-9-]+$/.test(name) && value != null) {
      try { headers.set(name, String(value)); } catch { /* ignore */ }
    }
  }
  try {
    await cache.put(new Request(keyUrl, { method: 'GET' }),
      new Response(body, { status: 200, headers }));
  } catch { /* best-effort */ }
}

async function deleteCached(cache, keyUrl) {
  try { await cache.delete(new Request(keyUrl, { method: 'GET' })); } catch { /* ignore */ }
}


async function pruneCache(cache, keepUrl, maxEntries, maxTotalBytes) {
  if (!cache || typeof cache.keys !== 'function') return;
  let requests;
  try { requests = await cache.keys(); } catch { return; }
  if (!Array.isArray(requests)) return;
  const entries = [];
  for (const req of requests) {
    const url = typeof req === 'string' ? req : req && req.url;
    if (typeof url !== 'string' || !url.includes(URL_PREFIX)) continue;
    let size = 0;
    let at = 0;
    try {
      const res = await cache.match(req);
      if (res && res.headers) {
        size = contentLengthOf(res.headers) || 0;
        const stamp = Number(headerOf(res.headers, 'X-CTAmap-Cached-At'));
        at = Number.isFinite(stamp) ? stamp : 0;
      }
    } catch { /* best-effort */ }
    entries.push({ url, size, at });
  }
  entries.sort((a, b) => {
    if (a.url === keepUrl) return -1;
    if (b.url === keepUrl) return 1;
    return b.at - a.at;
  });
  let count = 0;
  let total = 0;
  for (const entry of entries) {
    const keep = entry.url === keepUrl;
    const fits = count < maxEntries && total + entry.size <= maxTotalBytes;
    if (keep || fits) {
      count += 1;
      total += entry.size;
      continue;
    }
    try { await cache.delete(new Request(entry.url, { method: 'GET' })); } catch { /* best-effort */ }
  }
}

function makeError(message, status = 0, code) {
  const error = new Error(message);
  error.name = 'ApiError';
  error.status = status;
  if (code) error.code = code;
  return error;
}

const STREAM_PREFIX_HEAD = '{"type":"FeatureCollection","precision":"native"';

function parseStreamPrefixLine(line) {
  if (typeof line !== 'string') return null;
  const trimmed = line.trim();
  if (!trimmed.startsWith(STREAM_PREFIX_HEAD)) return null;
  if (!/,"features"\s*:\s*\[\s*$/.test(trimmed)) return null;
  let meta;
  try {
    meta = JSON.parse(trimmed.replace(/,"features"\s*:\s*\[\s*$/, '}'));
  } catch {
    return null;
  }
  if (!meta || typeof meta !== 'object' || meta.type !== 'FeatureCollection'
    || meta.precision !== 'native') return null;
  return meta;
}

// Read a real streaming FeatureCollection while preserving the exact body text
// for the existing verbatim CacheStorage layer. The server's streamed chunked
// path puts the version/precision/contract prefix on line 1 and one original
// feature per following line; any whole-body/minified or older-server response
// falls back to JSON.parse(text) with identical semantics.
async function readStreamedResponse(response, { onPartial, maxBytes } = {}) {
  const body = response && response.body;
  const getReader = body && typeof body.getReader === 'function' ? body.getReader.bind(body) : null;
  if (!getReader) {
    const text = await response.text();
    const bytes = byteLength(text);
    if (Number.isFinite(maxBytes) && bytes > maxBytes) {
      throw makeError('原始精度响应超出解码预算');
    }
    let data = null;
    try { data = JSON.parse(text); } catch { data = null; }
    return { text, data, bytes, streamed: false };
  }
  const reader = getReader();
  const decoder = new TextDecoder('utf-8', { fatal: true });
  const parts = [];
  let pending = '';
  let bytes = 0;
  let mode = 'unknown';
  let data = null;
  let tailSeen = false;
  let firstLineHandled = false;
  let released = false;
  let decodedAny = false;
  const cancel = async () => {
    if (released) return;
    released = true;
    try { await reader.cancel(); } catch { /* ignore */ }
  };
  const emitPartial = () => {
    // Progressive paint requires complete catalogue-only exclusion info in the
    // prefix; when the server defers/omits it (patched/filtered scopes), keep
    // the full-response behavior and paint only after final validation.
    if (typeof onPartial === 'function' && data && data.features.length
      && Array.isArray(data.catalogueOnlyIds)) onPartial(data);
  };
  const handleLine = (line) => {
    if (!firstLineHandled) {
      if (!line.trim()) return true;
      const meta = parseStreamPrefixLine(line);
      if (!meta) {
        mode = 'whole';
        return false;
      }
      data = { ...meta, features: [] };
      firstLineHandled = true;
      return true;
    }
    const trimmed = line.trim();
    if (!trimmed) return true;
    if (trimmed[0] === ']') {
      const rest = trimmed.replace(/^\]\s*,?\s*/, '');
      if (rest) {
        const tail = JSON.parse(`{${rest}`);
        if (tail && typeof tail === 'object' && !Array.isArray(tail)) {
          for (const key of Object.keys(tail)) data[key] = tail[key];
        }
      }
      tailSeen = true;
      return true;
    }
    const featureText = trimmed.endsWith(',') ? trimmed.slice(0, -1).trimEnd() : trimmed;
    data.features.push(JSON.parse(featureText));
    emitPartial();
    return true;
  };
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      if (value instanceof Uint8Array) bytes += value.byteLength;
      else if (typeof value === 'string') bytes += byteLength(value);
      else if (value && Number.isFinite(value.byteLength)) bytes += value.byteLength;
      if (Number.isFinite(maxBytes) && bytes > maxBytes) {
        throw makeError('原始精度响应超出解码预算');
      }
      const decoded = typeof value === 'string' ? value : decoder.decode(value, { stream: true });
      if (!decoded) continue;
      decodedAny = true;
      parts.push(decoded);
      if (mode === 'whole') continue;
      pending += decoded;
      if (mode === 'unknown') {
        if (STREAM_PREFIX_HEAD.startsWith(pending) && pending.length < STREAM_PREFIX_HEAD.length) continue;
        if (pending.startsWith(STREAM_PREFIX_HEAD)) mode = 'lines';
        else {
          mode = 'whole';
          pending = '';
          continue;
        }
      }
      let newline;
      while (mode === 'lines' && (newline = pending.indexOf('\n')) >= 0) {
        const line = pending.slice(0, newline);
        pending = pending.slice(newline + 1);
        if (!handleLine(line)) {
          pending = '';
          break;
        }
      }
    }
    if (decodedAny) {
      const flushed = decoder.decode();
      if (flushed) {
        parts.push(flushed);
        if (mode !== 'whole') pending += flushed;
      }
    }
    if (mode === 'lines') {
      let newline;
      while ((newline = pending.indexOf('\n')) >= 0) {
        const line = pending.slice(0, newline);
        pending = pending.slice(newline + 1);
        if (!handleLine(line)) {
          pending = '';
          break;
        }
      }
      if (mode === 'lines' && pending.trim()) handleLine(pending);
    }
    released = true;
    try { reader.releaseLock?.(); } catch { /* ignore */ }
    const text = parts.join('');
    if (mode === 'lines' && data && tailSeen) {
      return { text, data, bytes, streamed: true };
    }
    let whole = null;
    try { whole = JSON.parse(text); } catch { whole = null; }
    return { text, data: whole, bytes, streamed: false };
  } catch (error) {
    await cancel();
    throw error;
  }
}

/**
 * Fetch the public /api/native-features endpoint for the narrow anonymous
 * full-scope path, returning the parsed JSON body (same shape api.js expects).
 *
 * opts: { url, params, fetchImpl, timeout, headers, onPartial? }
 * params: { year, level, province, rootVersion, anonymous, featureId? }
 * onPartial(data) is best-effort on the cold streamed path only; the final
 * validation/caching/version rules below are unchanged and run on the full body.
 */
export async function requestNativeImmutable(opts, signal) {
  const o = opts || {};
  if (!o.url || typeof o.url !== 'string') throw makeError('数据请求地址无效');
  const doFetch = typeof o.fetchImpl === 'function' ? o.fetchImpl : globalThis.fetch;
  if (typeof doFetch !== 'function') throw makeError('无法连接数据服务，请稍后重试');
  const makeAbortError = () => {
    const e = new Error('请求已取消'); e.name = 'AbortError'; e.aborted = true; return e;
  };
  if (signal && signal.aborted) throw makeAbortError();
  const params = o.params || {};
  const candidate = isImmutableFullScope(params, { headers: o.headers });
  const maxStoredBytes = Number.isFinite(o.maxStoredBytes) && o.maxStoredBytes > 0
    ? Math.min(o.maxStoredBytes, MAX_STORED_BYTES) : MAX_STORED_BYTES;
  const maxCacheEntries = Number.isFinite(o.maxCacheEntries) && o.maxCacheEntries > 0
    ? Math.max(1, Math.min(Math.trunc(o.maxCacheEntries), MAX_CACHE_ENTRIES)) : MAX_CACHE_ENTRIES;
  const maxTotalBytes = Number.isFinite(o.maxTotalBytes) && o.maxTotalBytes > 0
    ? Math.min(o.maxTotalBytes, MAX_TOTAL_BYTES) : MAX_TOTAL_BYTES;
  const cachedAt = Number.isFinite(o.now) ? o.now : Date.now();
  const rootVersion = candidate ? String(params.rootVersion).trim() : '';
  const keyUrl = candidate ? buildKeyUrl(params) : null;
  const api = candidate ? cacheApi() : null;
  let cache = null;
  if (api) {
    try { cache = await api.open(CACHE_NAME); } catch { cache = null; }
  }

  const timeout = Number.isFinite(o.timeout) && o.timeout > 0 ? o.timeout : 60000;
  const controller = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => { timedOut = true; controller.abort(); }, timeout);
  const onExternalAbort = () => controller.abort();
  if (signal) signal.addEventListener('abort', onExternalAbort, { once: true });
  const abortIfNeeded = () => {
    if (signal && signal.aborted) throw makeAbortError();
    if (timedOut) throw makeError('请求超时，请稍后重试');
  };

  let cached = null;
  let response = null;
  let bodyText = '';
  let parseError = false;
  let payloadBytes = 0;
  let data;

  try {
    if (cache) cached = await readCached(cache, keyUrl, rootVersion);
    abortIfNeeded();

    const headers = { Accept: 'application/json' };
    if (cached) headers['If-None-Match'] = `"${cached.revision}"`;

    try {
      response = await doFetch(o.url, {
        method: 'GET',
        headers,
        // PROOF OF ANONYMITY: omit cookies/credentials entirely.
        credentials: 'omit',
        cache: 'no-store',
        signal: controller.signal,
      });
    } catch (error) {
      if (signal && signal.aborted) throw makeAbortError();
      if (timedOut) throw makeError('请求超时，请稍后重试');
      if (error && error.name === 'AbortError') throw makeAbortError();
      throw makeError('无法连接数据服务，请稍后重试');
    }
    abortIfNeeded();

    // 304: server confirmed the stored revision is still authoritative.
    if (response.status === 304) {
      if (!cached) throw makeError('数据请求失败（HTTP 304）', 304);
      try { data = JSON.parse(cached.text); } catch {
        if (cache) await deleteCached(cache, keyUrl);
        throw makeError('数据服务返回了无法解析的内容');
      }
      abortIfNeeded();
      if (!data || typeof data !== 'object' || data.rootVersion !== rootVersion) {
        if (cache) await deleteCached(cache, keyUrl);
        throw makeError('原始精度数据版本与当前根不一致', 200, 'stale_root_version');
      }
      return data;
    }

    // Body read stays inside the timer/abort lifecycle: the large body (27MB)
    // can still be streaming here, so external abort and timeout must apply.
    let streamed = null;
    if (response.ok && typeof o.onPartial === 'function') {
      try {
        streamed = await readStreamedResponse(response, {
          onPartial: o.onPartial,
          maxBytes: maxStoredBytes,
        });
        bodyText = streamed.text;
      } catch (error) {
        if (signal && signal.aborted) throw makeAbortError();
        if (timedOut) throw makeError('请求超时，请稍后重试');
        if (error && (error.name === 'ApiError' || error.aborted)) throw error;
        if (error && error.name === 'AbortError') throw makeAbortError();
        parseError = true;
      }
    } else {
      try {
        bodyText = await response.text();
      } catch (error) {
        if (signal && signal.aborted) throw makeAbortError();
        if (timedOut) throw makeError('请求超时，请稍后重试');
        parseError = true;
      }
    }
    abortIfNeeded();

    if (!response.ok) {
      let errBody = null;
      try { errBody = JSON.parse(bodyText); } catch { errBody = null; }
      if (cache) await deleteCached(cache, keyUrl);
      const rawError = errBody && typeof errBody.error === 'string' ? errBody.error : '';
      const message = sanitizePublicMessage(rawError, `数据请求失败（HTTP ${response.status}）`);
      throw makeError(message, response.status,
        errBody && typeof errBody.code === 'string' ? errBody.code : undefined);
    }
    if (parseError) throw makeError('数据服务返回了无法解析的内容');

    // Decode budget: refuse to parse/store absurdly large payloads.
    payloadBytes = streamed ? streamed.bytes : byteLength(bodyText);
    if (payloadBytes > maxStoredBytes) {
      if (cache) await deleteCached(cache, keyUrl);
      throw makeError('原始精度响应超出解码预算');
    }

    if (streamed) {
      data = streamed.data;
      if (!data || typeof data !== 'object') {
        throw makeError('数据服务返回了无法解析的内容');
      }
    } else {
      try { data = JSON.parse(bodyText); } catch {
        throw makeError('数据服务返回了无法解析的内容');
      }
      if (!data || typeof data !== 'object') {
        throw makeError('数据服务返回了无法解析的内容');
      }
    }
    abortIfNeeded();

    if (candidate && cache) {
      const revision = headerOf(response.headers, 'X-CTAmap-Immutable-Revision');
      const overlayFlag = isReviewedOverlay(data.reviewedOverlay)
        || data.reviewedOverlay === true || data.private === true || data.draft === true;
      if (data.rootVersion !== rootVersion) {
        // Return to api.js so its existing stale-root handling/meta invalidation runs;
        // never keep a mismatched entry.
        await deleteCached(cache, keyUrl);
      } else if (validRevision(revision, rootVersion)
        && data.precision === 'native'
        && !overlayFlag
        && payloadBytes <= maxStoredBytes) {
        await writeCached(cache, keyUrl, bodyText, rootVersion, revision, o.contractHeaders, cachedAt);
        await pruneCache(cache, keyUrl, maxCacheEntries, maxTotalBytes);
        // If abort/timeout raced the local cache write, leave zero cache.
        if ((signal && signal.aborted) || timedOut) {
          await deleteCached(cache, keyUrl);
          abortIfNeeded();
        }
      } else {
        // Server did not attest an immutable phase revision (e.g. full root or
        // overlay/review-affected response): never persist; drop any stale entry.
        await deleteCached(cache, keyUrl);
      }
    }
  } finally {
    clearTimeout(timer);
    if (signal) signal.removeEventListener('abort', onExternalAbort);
  }
  return data;
}

export const IMMUTABLE_FULLSCOPE_INTERNALS = Object.freeze({
  SCHEMA,
  CACHE_NAME,
  URL_PREFIX,
  MAX_STORED_BYTES,
  MAX_CACHE_ENTRIES,
  MAX_TOTAL_BYTES,
  byteLength,
  pruneCache,
  isImmutableFullScope,
  isReviewedOverlay,
  validRevision,
  buildKeyUrl,
  readCached,
});

export default requestNativeImmutable;
