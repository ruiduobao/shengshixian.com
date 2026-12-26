// Read-only local adapters for the preview Worker:
//   * env.ASSETS  - static dist + explicit supplemental whitelist overlays
//                   (baseline public: /home/map/*.json and /overview/*.json;
//                    changes dir: /changes/index.json and /changes/diffs/YYYY.json;
//                    region events: /region-events/v1/... for the real handler)
//   * env.DATA    - optional read-only R2-like bucket over a local data root
//   * env.REGION_EVENTS - read-only R2-like bucket for region-events/v1/*
//
// No absolute local path is stored in this module; every root is injected by
// CLI arguments. Supplemental roots are consulted only for their exact
// whitelisted paths and are never used as a general static root.

import fs from 'node:fs';
import fsp from 'node:fs/promises';
import path from 'node:path';
import { Readable } from 'node:stream';

export const MIME_TYPES = Object.freeze({
  '.html': 'text/html; charset=utf-8',
  '.htm': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.webmanifest': 'application/manifest+json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.webp': 'image/webp',
  '.gif': 'image/gif',
  '.ico': 'image/x-icon',
  '.xml': 'application/xml; charset=utf-8',
  '.txt': 'text/plain; charset=utf-8',
  '.csv': 'text/csv; charset=utf-8',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
  '.ttf': 'font/ttf',
  '.otf': 'font/otf',
  '.eot': 'application/vnd.ms-fontobject',
  '.map': 'application/json; charset=utf-8',
  '.wasm': 'application/wasm',
});

// Extensions that may ever be served from the static dist tree or the
// supplemental whitelist roots. Anything else (sqlite/db/env/key/sql/log/...)
// is a 404 even if a file happens to be there.
const STATIC_EXTENSIONS = new Set([
  'html', 'htm', 'js', 'mjs', 'css', 'json', 'webmanifest', 'svg', 'png', 'jpg', 'jpeg',
  'webp', 'gif', 'ico', 'xml', 'txt', 'woff', 'woff2', 'ttf', 'otf', 'eot', 'map', 'wasm',
]);
const JSON_ONLY = new Set(['json']);

const DENIED_SEGMENTS = new Set([
  'node_modules', 'cloud', 'server', 'tools', 'compat', 'qa', 'runtime', 'logs', 'src',
  '.git', '.zcode', '.wrangler', '.wrangler-dry-run', '__pycache__',
]);

const REGION_EVENTS_ASSET_RE = /^\/region-events\/v1\/(?:index\.json|shards\/[0-9]{2}\.json)$/;
const REGION_EVENTS_KEY_RE = /^region-events\/v1\/(?:index\.json|shards\/[0-9]{2}\.json)$/;
const CHANGES_DIFF_RE = /^\/changes\/diffs\/(\d{4})\.json$/;
const CHANGES_DIFF_MIN_YEAR = 1950;
const CHANGES_DIFF_MAX_YEAR = 2026;
const SEARCH_HISTORY_ASSET_RE = /^\/search-history\/[0-9a-f]{64}\/(?:manifest\.json|objects\/[0-9a-f]{64}\.json)$/;
const HOME_MAP_RE = /^\/home\/map\/([A-Za-z0-9][A-Za-z0-9._-]{0,80}\.json)$/;
const DATA_KEY_RE = /^(?:manifest\.json|packages\/[0-9]{4}\/(?:catalog|search)\.json|(?:native-features|native-annual|region-events|changes|search-history)\/[A-Za-z0-9._/-]+|\.native-features[A-Za-z0-9._-]*)$/;

function plainError(message) {
  const error = new Error(message);
  error.name = 'PreviewConfigError';
  return error;
}

function isInside(root, candidate) {
  const rel = path.relative(root, candidate);
  return rel === '' || (!rel.startsWith('..') && !path.isAbsolute(rel));
}

function realRoot(dir, label) {
  let real;
  try {
    real = fs.realpathSync(dir);
  } catch {
    throw plainError(`${label} 目录不存在或不可读: ${dir}`);
  }
  let stat;
  try {
    stat = fs.statSync(real);
  } catch {
    throw plainError(`${label} 目录不可读: ${dir}`);
  }
  if (!stat.isDirectory()) throw plainError(`${label} 不是目录: ${dir}`);
  return real;
}

// Decode and validate a URL pathname for static lookups. Returns null for
// anything suspicious (traversal, dotfiles, control bytes, backslash, empty
// segments, non-leading slash).
export function decodeStaticPath(pathname) {
  if (typeof pathname !== 'string' || !pathname.startsWith('/') || pathname.length > 2048) return null;
  if (pathname.includes('\\') || /[\x00-\x1f\x7f]/.test(pathname)) return null;
  let decoded;
  try {
    decoded = decodeURIComponent(pathname);
  } catch {
    return null;
  }
  if (decoded.includes('\\') || /[\x00-\x1f\x7f]/.test(decoded)) return null;
  if (decoded.length > 2048) return null;
  const parts = decoded.split('/');
  if (parts[0] !== '') return null;
  for (let index = 1; index < parts.length; index += 1) {
    const segment = parts[index];
    if (segment === '') {
      // Only a single trailing slash is allowed.
      if (index === parts.length - 1) continue;
      return null;
    }
    if (segment === '.' || segment === '..') return null;
    if (segment.startsWith('.')) return null;
    if (DENIED_SEGMENTS.has(segment.toLowerCase())) return null;
  }
  return decoded;
}

function extensionOf(relPath) {
  const ext = path.posix.extname(relPath).slice(1).toLowerCase();
  return ext;
}

async function resolveRegularFile(rootReal, relPath, allowedExtensions) {
  if (!rootReal || typeof relPath !== 'string' || !relPath) return null;
  if (relPath.includes('\\') || relPath.startsWith('/') || /[\x00-\x1f\x7f]/.test(relPath)) return null;
  const segments = relPath.split('/');
  if (segments.some((s) => !s || s === '.' || s === '..')) return null;
  const ext = extensionOf(relPath);
  if (!allowedExtensions.has(ext)) return null;
  const candidate = path.resolve(rootReal, ...segments);
  if (!isInside(rootReal, candidate)) return null;
  let real;
  try {
    real = await fsp.realpath(candidate);
  } catch {
    return null;
  }
  if (!isInside(rootReal, real)) return null;
  let stat;
  try {
    stat = await fsp.stat(real);
  } catch {
    return null;
  }
  if (!stat.isFile()) return null;
  return { real, size: stat.size, mtimeMs: stat.mtimeMs };
}

function notFoundResponse() {
  return new Response('missing', {
    status: 404,
    headers: { 'Content-Type': 'text/plain; charset=utf-8', 'Cache-Control': 'no-store' },
  });
}

function fileResponse(file, method, contentType) {
  const headers = {
    'Content-Type': contentType,
    'Content-Length': String(file.size),
    'X-Content-Type-Options': 'nosniff',
  };
  if (method === 'HEAD') return new Response(null, { status: 200, headers });
  const stream = Readable.toWeb(fs.createReadStream(file.real));
  return new Response(stream, { status: 200, headers });
}

function mimeFor(filePath) {
  const ext = path.posix.extname(filePath).toLowerCase();
  return MIME_TYPES[ext] || 'application/octet-stream';
}

// Validate that a static root is a build output and never the source tree.
function validateDistRoot(distDir) {
  const real = realRoot(distDir, 'dist');
  for (const marker of [
    'cloud/worker.mjs', 'cloud/worker.js', 'src/main.js', 'src/App.vue',
    'tools/preview-worker.mjs', 'server/serve.py',
  ]) {
    if (fs.existsSync(path.join(real, ...marker.split('/')))) {
      throw plainError('dist 不能指向源码目录（检测到源码标记文件）');
    }
  }
  const index = path.join(real, 'index.html');
  let stat;
  try {
    stat = fs.lstatSync(index);
  } catch {
    throw plainError('dist 缺少 index.html（请传入真实构建产物目录）');
  }
  if (!stat.isFile()) throw plainError('dist/index.html 不是普通文件');
  return real;
}

function resolveRegionEventsBase(regionEventsDir, label = 'region-events') {
  const dir = realRoot(regionEventsDir, label);
  // Accept either the directory containing v1/ or a parent containing
  // region-events/v1/ (the layout used by qa-events fixtures).
  for (const candidate of [dir, path.join(dir, 'region-events')]) {
    const index = path.join(candidate, 'v1', 'index.json');
    try {
      if (fs.statSync(index).isFile()) return candidate;
    } catch { /* try next */ }
  }
  throw plainError('region-events 目录缺少 v1/index.json');
}

function resolveSearchHistoryBase(searchHistoryDir, label = 'search-history') {
  const dir = realRoot(searchHistoryDir, label);
  for (const candidate of [dir, path.join(dir, 'search-history')]) {
    let entries;
    try {
      entries = fs.readdirSync(candidate, { withFileTypes: true });
    } catch {
      continue;
    }
    for (const entry of entries) {
      if (!entry.isDirectory() || !/^[0-9a-f]{64}$/.test(entry.name)) continue;
      try {
        if (fs.statSync(path.join(candidate, entry.name, 'manifest.json')).isFile()) return candidate;
      } catch { /* keep looking */ }
    }
  }
  throw plainError('search-history 目录缺少 <64hex>/manifest.json');
}

export function createAssetsAdapter(options = {}) {
  const distReal = validateDistRoot(options.dist);
  const baselineReal = options.baselinePublic ? realRoot(options.baselinePublic, 'baseline-public') : null;
  let changesReal = null;
  if (options.changesDir !== undefined && options.changesDir !== null && String(options.changesDir).trim() !== '') {
    changesReal = realRoot(options.changesDir, 'changes-dir');
  } else {
    const fallback = path.join(distReal, 'changes');
    try {
      if (fs.statSync(fallback).isDirectory()) changesReal = fs.realpathSync(fallback);
    } catch { /* optional */ }
  }
  let changesIndexReal = null;
  if (options.changesIndexFile !== undefined && options.changesIndexFile !== null && String(options.changesIndexFile).trim() !== '') {
    const candidate = path.resolve(String(options.changesIndexFile));
    let stat;
    try {
      stat = fs.statSync(candidate);
    } catch {
      throw plainError('changes-index 文件不存在或不可读');
    }
    if (!stat.isFile()) throw plainError('changes-index 不是普通文件');
    if (extensionOf(candidate) !== 'json') throw plainError('changes-index 必须是 .json 文件');
    changesIndexReal = fs.realpathSync(candidate);
  }
  const regionReal = options.regionEventsDir
    ? resolveRegionEventsBase(options.regionEventsDir)
    : null;
  const searchHistoryReal = options.searchHistoryDir
    ? resolveSearchHistoryBase(options.searchHistoryDir)
    : null;

  async function fetchAsset(request) {
    const method = (request && request.method) || 'GET';
    if (method !== 'GET' && method !== 'HEAD') {
      return new Response('method not allowed', {
        status: 405,
        headers: { 'Content-Type': 'text/plain; charset=utf-8', Allow: 'GET, HEAD' },
      });
    }
    let url;
    try {
      url = new URL(request.url);
    } catch {
      return notFoundResponse();
    }
    const pathname = decodeStaticPath(url.pathname);
    if (pathname === null) return notFoundResponse();

    // 1. /changes/*: explicit changes index file and/or changes dir.
    if (pathname === '/changes/index.json' || CHANGES_DIFF_RE.test(pathname)) {
      let file = null;
      if (pathname === '/changes/index.json' && changesIndexReal) {
        let stat;
        try {
          stat = await fsp.stat(changesIndexReal);
        } catch { stat = null; }
        if (stat && stat.isFile()) {
          file = { real: changesIndexReal, size: stat.size, mtimeMs: stat.mtimeMs };
        }
        return file ? fileResponse(file, method, mimeFor('index.json')) : notFoundResponse();
      }
      if (!changesReal) return notFoundResponse();
      let rel = 'index.json';
      if (pathname !== '/changes/index.json') {
        const year = Number(CHANGES_DIFF_RE.exec(pathname)[1]);
        if (year < CHANGES_DIFF_MIN_YEAR || year > CHANGES_DIFF_MAX_YEAR) return notFoundResponse();
        rel = `diffs/${year}.json`;
      }
      file = await resolveRegularFile(changesReal, rel, JSON_ONLY);
      return file ? fileResponse(file, method, mimeFor(rel)) : notFoundResponse();
    }

    // 2. Region-event index/shards for the real region-events handler.
    if (REGION_EVENTS_ASSET_RE.test(pathname)) {
      if (!regionReal) return notFoundResponse();
      const rel = pathname.slice('/region-events/'.length);
      const file = await resolveRegularFile(regionReal, rel, JSON_ONLY);
      return file ? fileResponse(file, method, mimeFor(rel)) : notFoundResponse();
    }

    // 2b. Full-history search assets for the real Worker search handler.
    if (SEARCH_HISTORY_ASSET_RE.test(pathname)) {
      if (!searchHistoryReal) return notFoundResponse();
      const rel = pathname.slice('/search-history/'.length);
      const file = await resolveRegularFile(searchHistoryReal, rel, JSON_ONLY);
      return file ? fileResponse(file, method, mimeFor(rel)) : notFoundResponse();
    }

    // 3. Baseline public supplement: /home/map/*.json only (no subdirectories).
    if (pathname.startsWith('/home/map/')) {
      const match = HOME_MAP_RE.exec(pathname);
      if (!match) return notFoundResponse();
      const rel = `home/map/${match[1]}`;
      let file = baselineReal ? await resolveRegularFile(baselineReal, rel, JSON_ONLY) : null;
      if (!file) file = await resolveRegularFile(distReal, rel, JSON_ONLY);
      return file ? fileResponse(file, method, mimeFor(rel)) : notFoundResponse();
    }

    // 4. Baseline public supplement: /overview/* (JSON only, safe relative path).
    if (pathname.startsWith('/overview/')) {
      const rel = pathname.slice(1);
      let file = baselineReal ? await resolveRegularFile(baselineReal, rel, JSON_ONLY) : null;
      if (!file) file = await resolveRegularFile(distReal, rel, JSON_ONLY);
      return file ? fileResponse(file, method, mimeFor(rel)) : notFoundResponse();
    }

    // 5. Main dist tree. Directory-style paths resolve to index.html.
    let rel = pathname.slice(1);
    if (rel === '' || pathname.endsWith('/')) rel += 'index.html';
    const file = await resolveRegularFile(distReal, rel, STATIC_EXTENSIONS);
    if (!file) return notFoundResponse();
    return fileResponse(file, method, mimeFor(rel));
  }

  return {
    fetch: fetchAsset,
    describe() {
      return {
        dist: true,
        baselinePublic: Boolean(baselineReal),
        changesDir: Boolean(changesReal),
        changesIndex: Boolean(changesIndexReal),
        regionEventsDir: Boolean(regionReal),
        searchHistoryDir: Boolean(searchHistoryReal),
      };
    },
  };
}

function makeBucketObject(realPath, key, stat) {
  const contentType = MIME_TYPES[path.posix.extname(realPath).toLowerCase()] || 'application/octet-stream';
  const etag = `"${stat.size.toString(16)}-${Math.floor(stat.mtimeMs).toString(16)}"`;
  const readBytes = async () => {
    const buffer = await fsp.readFile(realPath);
    return buffer.buffer.slice(buffer.byteOffset, buffer.byteOffset + buffer.byteLength);
  };
  const readableText = async () => {
    const buffer = await fsp.readFile(realPath);
    return new TextDecoder('utf-8', { fatal: true }).decode(buffer);
  };
  const object = {
    key,
    size: stat.size,
    etag,
    uploaded: new Date(stat.mtimeMs),
    httpMetadata: { contentType },
    customMetadata: {},
    async arrayBuffer() {
      return readBytes();
    },
    async text() {
      return readableText();
    },
    async json() {
      return JSON.parse(await readableText());
    },
    get body() {
      return Readable.toWeb(fs.createReadStream(realPath));
    },
  };
  return object;
}

function validateKey(key) {
  if (typeof key !== 'string' || !key || key.length > 1024) return null;
  if (key.startsWith('/') || key.includes('\\') || /[\x00-\x1f\x7f]/.test(key)) return null;
  const segments = key.split('/');
  if (segments.some((segment) => !segment || segment === '.' || segment === '..')) return null;
  return segments;
}

function makeBucket(rootReal, keyFilter, keyMapper = (key) => key) {
  async function statKey(key) {
    if (typeof key !== 'string' || !keyFilter(key)) return null;
    const relKey = keyMapper(key);
    if (typeof relKey !== 'string' || !relKey) return null;
    if (relKey.startsWith('/') || relKey.includes('\\') || /[\x00-\x1f\x7f]/.test(relKey)) return null;
    const segments = relKey.split('/');
    if (segments.some((segment) => !segment || segment === '.' || segment === '..')) return null;
    const candidate = path.resolve(rootReal, ...segments);
    if (!isInside(rootReal, candidate)) return null;
    let real;
    try {
      real = await fsp.realpath(candidate);
    } catch {
      return null;
    }
    if (!isInside(rootReal, real)) return null;
    let stat;
    try {
      stat = await fsp.stat(real);
    } catch {
      return null;
    }
    if (!stat.isFile()) return null;
    return { real, stat };
  }

  return {
    async get(key) {
      const found = await statKey(key);
      if (!found) return null;
      return makeBucketObject(found.real, key, found.stat);
    },
    async head(key) {
      const found = await statKey(key);
      if (!found) return null;
      return {
        key,
        size: found.stat.size,
        etag: `"${found.stat.size.toString(16)}-${Math.floor(found.stat.mtimeMs).toString(16)}"`,
        uploaded: new Date(found.stat.mtimeMs),
        httpMetadata: { contentType: MIME_TYPES[path.posix.extname(found.real).toLowerCase()] || 'application/octet-stream' },
        customMetadata: {},
      };
    },
  };
}

export function createEmptyBucket() {
  return {
    async get() {
      return null;
    },
    async head() {
      return null;
    },
  };
}

const DATA_KEY_ALLOWED = (key) => DATA_KEY_RE.test(key);

export function createDataBucket(options = {}) {
  if (!options.root) return createEmptyBucket();
  const real = realRoot(options.root, 'data-dir');
  return makeBucket(real, DATA_KEY_ALLOWED);
}

export function createRegionEventsBucket(options = {}) {
  if (!options.regionEventsDir) return createEmptyBucket();
  const base = resolveRegionEventsBase(options.regionEventsDir, 'region-events');
  return makeBucket(
    base,
    (key) => REGION_EVENTS_KEY_RE.test(key),
    (key) => (key.startsWith('region-events/') ? key.slice('region-events/'.length) : null),
  );
}

export const __internal = Object.freeze({
  validateDistRoot,
  resolveRegionEventsBase,
  resolveRegularFile,
  STATIC_EXTENSIONS,
});
