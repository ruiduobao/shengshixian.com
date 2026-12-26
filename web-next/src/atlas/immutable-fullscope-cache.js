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

// Header-only proof of a stored entry: no body decode is needed to decide
// whether a conditional (If-None-Match) read may reuse this revision. The
// stored body text is decoded lazily only after the server confirms 304.
async function readCachedMeta(cache, keyUrl, rootVersion, maxBytes = MAX_STORED_BYTES) {
  let entry;
  try {
    entry = await cache.match(new Request(keyUrl, { method: 'GET' }));
  } catch {
    return null;
  }
  if (!entry || entry.status !== 200) return null;
  const length = contentLengthOf(entry.headers);
  // A stored header above the budget already disqualifies the entry (cheap
  // reject, no body read). A low or wrong header never widens the budget: the
  // body itself is measured exactly in readCachedText.
  if (length !== null && length > maxBytes) return null;
  if (headerOf(entry.headers, 'X-CTAmap-Cached-Schema') !== SCHEMA) return null;
  if (headerOf(entry.headers, 'X-CTAmap-Cached-Root-Version') !== rootVersion) return null;
  const revision = headerOf(entry.headers, 'X-CTAmap-Cached-Revision');
  if (!validRevision(revision, rootVersion)) return null;
  return { entry, revision, length, maxBytes };
}

// Segment-exact UTF-8 byte count without a giant allocation: encode slices that
// never split a surrogate pair and stop counting once the budget is exceeded.
function countUtf8BytesSegmented(text, limit) {
  const chunkChars = 8192;
  let total = 0;
  let start = 0;
  while (start < text.length) {
    let end = Math.min(start + chunkChars, text.length);
    if (end < text.length) {
      const last = text.charCodeAt(end - 1);
      // Keep a high surrogate with its low surrogate in the same slice, so no
      // lone surrogate is ever encoded (which would inflate the byte count).
      if (last >= 0xd800 && last <= 0xdbff) end += 1;
    }
    total += encoder.encode(text.slice(start, end)).byteLength;
    if (total > limit) return total;
    start = end;
  }
  return total;
}

// Normalise a streamed body chunk to bytes; DataView/typed-array chunks count
// their real byteLength instead of silently yielding an empty view.
function chunkBytes(value) {
  if (value instanceof Uint8Array) return value;
  if (value instanceof ArrayBuffer) return new Uint8Array(value);
  if (ArrayBuffer.isView(value)) {
    return new Uint8Array(value.buffer, value.byteOffset, value.byteLength);
  }
  return null;
}

// Decode the stored body exactly once, under the exact UTF-8 byte budget.
// The stored Content-Length is NOT trusted as a size proof (a plausible but
// low value must not let an oversized multibyte body through), so the bytes
// are counted from the body itself:
//   - streamed counting + incremental decode: no giant byte copy, and an
//     oversized body is rejected as soon as the running count exceeds the
//     budget (the remaining body is cancelled);
//   - arrayBuffer fallback: exact buffer.byteLength before decoding;
//   - text fallback (stubs that expose only text()): skip counting only when
//     `text.length * 3` provably fits the budget; larger text gets a
//     segment-exact count with no giant allocation.
// `isAborted` lets a cancelled caller stop a large local read early; the abort
// propagates as an error so the stored entry is never deleted.
async function readCachedText(meta, isAborted = null) {
  if (!meta || !meta.entry) return null;
  const maxBytes = Number.isFinite(meta.maxBytes) && meta.maxBytes > 0
    ? Math.min(meta.maxBytes, MAX_STORED_BYTES) : MAX_STORED_BYTES;
  const entry = meta.entry;
  const abortReason = () => {
    if (typeof isAborted !== 'function') return null;
    const reason = isAborted();
    if (!reason) return null;
    if (reason instanceof Error) {
      reason.localAbort = true;
      return reason;
    }
    const error = makeError('请求已取消', 0);
    error.name = 'AbortError';
    error.aborted = true;
    error.localAbort = true;
    return error;
  };
  const stopIfAborted = () => {
    const reason = abortReason();
    if (reason) throw reason;
  };

  const body = entry.body;
  const getReader = body && typeof body.getReader === 'function' ? body.getReader.bind(body) : null;
  if (getReader) {
    const reader = getReader();
    const decoder = new TextDecoder('utf-8');
    const parts = [];
    let bytes = 0;
    let released = false;
    const release = () => {
      if (released) return;
      released = true;
      try { reader.releaseLock?.(); } catch { /* ignore */ }
    };
    const throwAbort = async (reason) => {
      try { await reader.cancel(); } catch { /* ignore */ }
      release();
      throw reason;
    };
    try {
      while (true) {
        const reason = abortReason();
        if (reason) await throwAbort(reason);
        const { value, done } = await reader.read();
        if (done) break;
        let chunk = null;
        if (typeof value === 'string') chunk = encoder.encode(value);
        else chunk = chunkBytes(value);
        if (!chunk) continue;
        bytes += chunk.byteLength;
        if (bytes > maxBytes) {
          try { await reader.cancel(); } catch { /* ignore */ }
          release();
          return null;
        }
        parts.push(decoder.decode(chunk, { stream: true }));
      }
      const reason = abortReason();
      if (reason) await throwAbort(reason);
      parts.push(decoder.decode());
      release();
      return parts.join('');
    } catch (error) {
      if (error && (error.localAbort || error.aborted || error.name === 'AbortError')) throw error;
      try { await reader.cancel(); } catch { /* ignore */ }
      release();
      return null;
    }
  }

  stopIfAborted();
  if (typeof entry.arrayBuffer === 'function') {
    let buffer;
    try { buffer = await entry.arrayBuffer(); } catch { return null; }
    stopIfAborted();
    const bytes = buffer && typeof buffer.byteLength === 'number' ? buffer.byteLength : -1;
    if (bytes < 0 || bytes > maxBytes) return null;
    try { return new TextDecoder('utf-8').decode(buffer); } catch { return null; }
  }

  let text;
  try { text = await entry.text(); } catch { return null; }
  stopIfAborted();
  if (typeof text !== 'string') return null;
  // Guaranteed safe skip only when even the worst-case UTF-8 size fits.
  if (text.length <= Math.floor(maxBytes / 3)) return text;
  if (countUtf8BytesSegmented(text, maxBytes) > maxBytes) return null;
  return text;
}

async function readCached(cache, keyUrl, rootVersion, maxBytes = MAX_STORED_BYTES) {
  const meta = await readCachedMeta(cache, keyUrl, rootVersion, maxBytes);
  if (!meta) return null;
  const text = await readCachedText(meta);
  if (text === null) return null;
  return { text, revision: meta.revision };
}

async function writeCached(cache, keyUrl, body, rootVersion, revision, extraHeaders, cachedAt = Date.now(), bodyBytes = null) {
  // Callers that already counted the received stream bytes (streamed path) or
  // encoded the text for the decode budget (buffered path) pass bodyBytes so
  // the full body is not UTF-8 encoded a second time just for Content-Length.
  const knownBytes = Number.isFinite(bodyBytes) && bodyBytes >= 0 ? bodyBytes : byteLength(body);
  const headers = new Headers({
    'Content-Type': 'application/json; charset=utf-8',
    'X-CTAmap-Cached-Schema': SCHEMA,
    'X-CTAmap-Cached-Root-Version': rootVersion,
    'X-CTAmap-Cached-Revision': revision,
    'X-CTAmap-Cached-At': String(Number.isFinite(cachedAt) ? cachedAt : Date.now()),
    'Content-Length': String(knownBytes),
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
  // Local cached-body reads can be long; let them stop when the caller aborted
  // or the request timed out, without touching the stored entry.
  const localAborted = () => {
    if (signal && signal.aborted) {
      const error = new Error('请求已取消');
      error.name = 'AbortError';
      error.aborted = true;
      return error;
    }
    if (timedOut) return makeError('请求超时，请稍后重试');
    return null;
  };

  let cachedMeta = null;
  let response = null;
  let bodyText = '';
  let parseError = false;
  let payloadBytes = 0;
  let data;

  try {
    if (cache) cachedMeta = await readCachedMeta(cache, keyUrl, rootVersion, maxStoredBytes);
    abortIfNeeded();

    const headers = { Accept: 'application/json' };
    if (cachedMeta) headers['If-None-Match'] = `"${cachedMeta.revision}"`;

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

    // 304: server confirmed the stored revision is still authoritative. Only
    // now is the stored body decoded (a 200 response never decodes the old body).
    if (response.status === 304) {
      if (!cachedMeta) throw makeError('数据请求失败（HTTP 304）', 304);
      // An abort/timeout during this local read throws out (entry preserved);
      // only a genuinely unreadable or oversized entry is deleted here.
      const cachedText = await readCachedText(cachedMeta, localAborted);
      abortIfNeeded();
      if (cachedText === null) {
        if (cache) await deleteCached(cache, keyUrl);
        throw makeError('数据服务返回了无法解析的内容');
      }
      try { data = JSON.parse(cachedText); } catch {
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
        await writeCached(cache, keyUrl, bodyText, rootVersion, revision, o.contractHeaders, cachedAt, payloadBytes);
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
  readCachedMeta,
  readCachedText,
  countUtf8BytesSegmented,
});

export default requestNativeImmutable;
