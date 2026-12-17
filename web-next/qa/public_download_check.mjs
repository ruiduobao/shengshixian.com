#!/usr/bin/env node
// Public /api/files, /api/catalog and /api/download acceptance check for the
// Cloudflare worker, exercised against the real runtime/cloud-release tree as
// an R2 binding. Reads the release only; writes no reports and no files.
//
// Run: node qa/public_download_check.mjs [--worker <entry>]
//      --worker <path> loads a locally generated release bundle (for example
//      runtime/pages-release-78/_worker.js); default is source cloud/worker.mjs.
// Exit codes: 0 pass, 1 verification failure, 2 setup/usage error.

import { createHash } from 'node:crypto';
import { createReadStream, existsSync, lstatSync, readFileSync, statSync } from 'node:fs';
import { dirname, join, relative, resolve } from 'node:path';
import { Readable } from 'node:stream';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { isDeepStrictEqual } from 'node:util';

const QA_DIR = dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = resolve(QA_DIR, '..');
const DEFAULT_WORKER_ENTRY = resolve(PROJECT_ROOT, 'cloud', 'worker.mjs');
const RELEASE_ROOT = resolve(PROJECT_ROOT, 'runtime', 'cloud-release');
let worker = null;
const BASE = 'https://ctamap.invalid';
const FIRST_YEAR = 1949;
const LAST_YEAR = 2026;
const YEARS = Array.from({ length: LAST_YEAR - FIRST_YEAR + 1 }, (_, i) => FIRST_YEAR + i);
const ISLAND_YEARS = YEARS.filter((year) => year >= 2011);
const INTERNAL_MARKER = /neilingding|内伶仃|伶仃/i;
const SAFE_NAME_RE = /^[A-Za-z0-9._-]{1,64}$/;
const FIELDS = ['featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind'];
const EXPECTED_MIME = 'application/geopackage+sqlite3';
const EXPECTED_LAYERS = 'province,prefecture,county';
const ISLAND_POINTS = {
  inner: [113.8, 22.4133],
  outer: [114.036352, 22.101290],
};
const ISLAND_EXPECT = {
  inner: {
    county: { code: '440305', name: '南山区' },
    prefecture: { code: '440300', name: '深圳市' },
  },
  outer: {
    county: { code: '440402', name: '香洲区' },
    prefecture: { code: '440400', name: '珠海市' },
  },
};
const MARKER_BYTES = [Buffer.from('neilingding'), Buffer.from('内伶仃', 'utf8')];

class CheckFailure extends Error {}
class SetupFailure extends Error {}

function expect(condition, message) {
  if (!condition) throw new CheckFailure(message);
}

function fail(lines) {
  throw new CheckFailure(lines.join('\n  '));
}

function describeError(error) {
  return error instanceof CheckFailure ? error.message : (error?.stack || String(error));
}

function releasePath(...parts) {
  return join(RELEASE_ROOT, ...parts);
}

function readJson(path) {
  return JSON.parse(readFileSync(path, 'utf8'));
}

function assertSetup() {
  if (!existsSync(RELEASE_ROOT)) {
    throw new SetupFailure(`missing release root: ${RELEASE_ROOT}`);
  }
  if (!statSync(RELEASE_ROOT).isDirectory()) {
    throw new SetupFailure(`release root is not a directory: ${RELEASE_ROOT}`);
  }
  for (const rel of ['manifest.json', 'downloads/index.json']) {
    const path = releasePath(...rel.split('/'));
    if (!existsSync(path) || !statSync(path).isFile()) {
      throw new SetupFailure(`missing release object: ${rel}`);
    }
  }
}

const USAGE = [
  'Usage: node qa/public_download_check.mjs [--worker <entry>]',
  '  --worker <path>  Load a built release worker bundle (for example',
  '                   runtime/pages-release-78/_worker.js) instead of source',
  '                   cloud/worker.mjs. A bare positional path is also accepted.',
].join('\n');

function parseArgs(argv) {
  let entry = null;
  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    if (arg === '--help' || arg === '-h') {
      console.log(USAGE);
      return { help: true, entry: null };
    }
    const optionNames = ['--worker', '-w', '--worker-entry', '--entry'];
    const eq = arg.indexOf('=');
    const name = eq >= 0 ? arg.slice(0, eq) : arg;
    let value = null;
    if (optionNames.includes(name)) {
      if (eq >= 0) {
        value = arg.slice(eq + 1);
      } else {
        if (index + 1 >= argv.length) throw new SetupFailure(`${name} requires a path\n${USAGE}`);
        value = argv[index + 1];
        index += 1;
      }
    } else if (!arg.startsWith('-') && entry === null) {
      value = arg;
    } else {
      throw new SetupFailure(`unknown argument: ${arg}\n${USAGE}`);
    }
    if (!value || value.startsWith('-')) {
      throw new SetupFailure(`invalid worker entry: ${arg}\n${USAGE}`);
    }
    if (entry !== null) throw new SetupFailure(`multiple worker entries supplied\n${USAGE}`);
    entry = value;
  }
  return { help: false, entry };
}

function resolveWorkerEntry(raw) {
  if (raw === null) return DEFAULT_WORKER_ENTRY;
  let candidate = resolve(process.cwd(), raw);
  if (!existsSync(candidate)) {
    const fallback = resolve(PROJECT_ROOT, raw);
    if (existsSync(fallback)) candidate = fallback;
  }
  if (!existsSync(candidate) || !statSync(candidate).isFile()) {
    throw new SetupFailure(`worker entry not found or not a file: ${raw}`);
  }
  return candidate;
}

async function loadWorker(entryPath) {
  let module;
  try {
    module = await import(pathToFileURL(entryPath).href);
  } catch (error) {
    throw new SetupFailure(`cannot import worker entry ${entryPath}: ${error?.message || error}`);
  }
  const candidate = module?.default ?? module?.worker ?? module;
  if (!candidate || typeof candidate.fetch !== 'function') {
    throw new SetupFailure(`worker entry has no fetch export: ${entryPath}`);
  }
  worker = candidate;
}

function scanNoMarkerText(text, context) {
  expect(!INTERNAL_MARKER.test(text), `${context}: internal island/revision marker exposed`);
  expect(!/["']revision["']\s*:/.test(text), `${context}: internal revision field exposed`);
}

function scanNoMarkerValue(value, context, trail = '$') {
  if (typeof value === 'string') {
    expect(!INTERNAL_MARKER.test(value), `${context}: marker exposed at ${trail}`);
    return;
  }
  if (Array.isArray(value)) {
    value.forEach((item, index) => scanNoMarkerValue(item, context, `${trail}[${index}]`));
    return;
  }
  if (value && typeof value === 'object') {
    for (const [key, item] of Object.entries(value)) {
      expect(!INTERNAL_MARKER.test(key), `${context}: marker key at ${trail}.${key}`);
      expect(key !== 'revision', `${context}: revision key at ${trail}.${key}`);
      scanNoMarkerValue(item, context, `${trail}.${key}`);
    }
  }
}

function assertCleanHeaders(response, context) {
  for (const [name, value] of response.headers) {
    expect(!/revision|neilingding|内伶仃|伶仃/i.test(`${name}: ${value}`),
      `${context}: internal label in header ${name}`);
  }
}

function sha256File(path) {
  return new Promise((resolvePromise, rejectPromise) => {
    const hash = createHash('sha256');
    const stream = createReadStream(path);
    stream.on('data', (chunk) => hash.update(chunk));
    stream.on('error', rejectPromise);
    stream.on('end', () => resolvePromise(hash.digest('hex')));
  });
}

async function hashResponseBody(response, scanMarkers) {
  expect(response.body, 'response has no body stream');
  const hash = createHash('sha256');
  let bytes = 0;
  let markerFound = false;
  const overlap = Math.max(...MARKER_BYTES.map((item) => item.length)) - 1;
  let tail = Buffer.alloc(0);
  for await (const chunk of response.body) {
    const buffer = Buffer.from(chunk);
    hash.update(buffer);
    bytes += buffer.length;
    if (scanMarkers) {
      const inspected = tail.length ? Buffer.concat([tail, buffer]) : buffer;
      if (MARKER_BYTES.some((needle) => inspected.includes(needle))) markerFound = true;
      tail = inspected.length > overlap ? inspected.subarray(inspected.length - overlap) : inspected;
    }
  }
  return { sha256: hash.digest('hex'), bytes, markerFound };
}

function makeObject(bytes) {
  return {
    size: bytes.length,
    body: Readable.toWeb(Readable.from([bytes])),
    async text() { return bytes.toString('utf8'); },
    async arrayBuffer() {
      return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
    },
  };
}

// In-memory R2 facade over the real release root. Each get() reads the object
// on demand; nothing is cached or modified. Overrides simulate corrupt R2
// objects for negative tests without touching the release.
class ReleaseR2 {
  constructor(root, overrides = new Map()) {
    this.root = root;
    this.overrides = overrides;
    this.calls = [];
  }

  resetCalls() {
    this.calls = [];
  }

  async get(key) {
    this.calls.push(key);
    if (this.overrides.has(key)) {
      const value = this.overrides.get(key);
      const bytes = Buffer.from(typeof value === 'string' ? value : JSON.stringify(value));
      return makeObject(bytes);
    }
    expect(typeof key === 'string' && key.length > 0, `invalid R2 key: ${key}`);
    expect(!key.includes('\0') && !key.includes('\\'), `unsafe R2 key: ${key}`);
    const segments = key.split('/');
    expect(segments.every((part) => part && part !== '.' && part !== '..'), `unsafe R2 key: ${key}`);
    const keyPath = resolve(this.root, ...segments);
    const relative = keyPath.slice(this.root.length);
    expect(keyPath.startsWith(this.root) && (relative === '' || relative.startsWith('\\') || relative.startsWith('/')),
      `R2 key escapes release root: ${key}`);
    if (!existsSync(keyPath)) return null;
    const info = lstatSync(keyPath);
    if (!info.isFile()) return null;
    return {
      size: info.size,
      body: Readable.toWeb(createReadStream(keyPath)),
      async text() { return readFileSync(keyPath, 'utf8'); },
      async arrayBuffer() {
        const bytes = readFileSync(keyPath);
        return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
      },
    };
  }
}

async function callWorker(env, path) {
  const request = new Request(new URL(path, BASE).toString(), { method: 'GET' });
  const response = await worker.fetch(request, env, {});
  expect(response instanceof Response, `${path}: worker did not return a Response`);
  return response;
}

function pointInRing(point, ring) {
  const [px, py] = point;
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const [xi, yi] = ring[i];
    const [xj, yj] = ring[j];
    const onSegment = Math.abs((xj - xi) * (py - yi) - (yj - yi) * (px - xi)) <= 1e-12
      && px >= Math.min(xi, xj) - 1e-12 && px <= Math.max(xi, xj) + 1e-12
      && py >= Math.min(yi, yj) - 1e-12 && py <= Math.max(yi, yj) + 1e-12;
    if (onSegment) return true;
    const crosses = (yi > py) !== (yj > py)
      && px < ((xj - xi) * (py - yi)) / (yj - yi) + xi;
    if (crosses) inside = !inside;
  }
  return inside;
}

function geometryCoversPoint(geometry, point) {
  if (!geometry || typeof geometry !== 'object') return false;
  let polygons;
  if (geometry.type === 'Polygon') polygons = [geometry.coordinates];
  else if (geometry.type === 'MultiPolygon') polygons = geometry.coordinates;
  else return false;
  if (!Array.isArray(polygons)) return false;
  for (const polygon of polygons) {
    if (!Array.isArray(polygon) || polygon.length === 0) continue;
    if (!pointInRing(point, polygon[0])) continue;
    let inHole = false;
    for (const hole of polygon.slice(1)) {
      if (pointInRing(point, hole)) { inHole = true; break; }
    }
    if (!inHole) return true;
  }
  return false;
}

async function computeDiskFacts() {
  const facts = new Map();
  const errors = [];
  for (const year of YEARS) {
    const path = releasePath('downloads', `T${year}.gpkg`);
    try {
      expect(existsSync(path) && statSync(path).isFile(), `missing downloads/T${year}.gpkg`);
      const info = statSync(path);
      const sha256 = await sha256File(path);
      expect(/^[0-9a-f]{64}$/.test(sha256), `T${year}.gpkg invalid hash`);
      facts.set(year, { bytes: info.size, sha256 });
    } catch (error) {
      errors.push(`T${year}: ${describeError(error)}`);
    }
  }
  return { facts, errors };
}

function releaseIndexByYear() {
  const payload = readJson(releasePath('downloads', 'index.json'));
  expect(payload && typeof payload === 'object' && !Array.isArray(payload)
    && Array.isArray(payload.files), 'release downloads/index.json malformed');
  const byYear = new Map();
  for (const item of payload.files) {
    expect(item && Number.isInteger(item.year), 'release index entry missing year');
    expect(!byYear.has(item.year), `release index duplicate year ${item.year}`);
    byYear.set(item.year, item);
  }
  return byYear;
}

async function checkFilesEndpoint(env, diskFacts) {
  const response = await callWorker(env, '/api/files');
  expect(response.status === 200, `/api/files status=${response.status}`);
  const text = await response.text();
  scanNoMarkerText(text, '/api/files');
  expect(response.headers.get('content-type')?.startsWith('application/json'), '/api/files content-type');
  expect(response.headers.get('cache-control') === 'no-store', '/api/files cache-control');
  assertCleanHeaders(response, '/api/files');
  const payload = JSON.parse(text);
  scanNoMarkerValue(payload, '/api/files parsed');
  expect(payload && typeof payload === 'object' && !Array.isArray(payload), '/api/files payload type');
  expect(isDeepStrictEqual(Object.keys(payload), ['files']), '/api/files payload fields');
  expect(Array.isArray(payload.files), '/api/files files is not array');
  expect(payload.files.length === YEARS.length,
    `/api/files expected ${YEARS.length} entries, got ${payload.files.length}`);
  expect(payload.files.map((item) => item.year).join(',') === YEARS.join(','),
    '/api/files year order mismatch');
  const source = releaseIndexByYear();
  const errors = [];
  for (const item of payload.files) {
    const year = item.year;
    const context = `/api/files ${year}`;
    try {
      expect(Number.isInteger(year) && year >= FIRST_YEAR && year <= LAST_YEAR, `${context}: invalid year`);
      expect(isDeepStrictEqual(Object.keys(item).sort(), ['bytes', 'formats', 'sha256', 'url', 'version', 'year']),
        `${context}: unexpected public fields ${JSON.stringify(Object.keys(item))}`);
      expect(item.formats && isDeepStrictEqual(Object.keys(item.formats).sort(), ['geojson', 'kml', 'shp']),
        `${context}: invalid formats`);
      for (const format of ['kml', 'shp', 'geojson']) {
        const entry = item.formats[format];
        const size = statSync(releasePath('annual-formats', String(year), `${format}.zip`)).size;
        expect(entry && isDeepStrictEqual(Object.keys(entry), ['size']) && entry.size === size,
          `${context}: ${format} size differs from release ZIP`);
      }
      expect(item.url === `/api/download?year=${year}`, `${context}: url mismatch`);
      expect(typeof item.version === 'string' && SAFE_NAME_RE.test(item.version), `${context}: invalid version`);
      expect(Number.isInteger(item.bytes) && item.bytes > 0, `${context}: invalid bytes`);
      expect(typeof item.sha256 === 'string' && /^[0-9a-f]{64}$/.test(item.sha256), `${context}: invalid sha256`);
      const disk = diskFacts.get(year);
      expect(disk, `${context}: missing disk facts`);
      expect(item.bytes === disk.bytes, `${context}: response bytes ${item.bytes} != real ${disk.bytes}`);
      expect(item.sha256 === disk.sha256, `${context}: response sha256 ${item.sha256} != real ${disk.sha256}`);
      const indexItem = source.get(year);
      expect(indexItem, `${context}: missing from release index`);
      expect(item.version === indexItem.version, `${context}: version differs from index`);
      expect(item.bytes === indexItem.bytes, `${context}: bytes differs from index`);
      expect(item.sha256 === indexItem.sha256, `${context}: sha256 differs from index`);
    } catch (error) {
      errors.push(`${context}: ${describeError(error)}`);
    }
  }
  if (errors.length) fail(errors);
  return payload;
}

async function checkCatalogYear(env, year, sourceCatalog) {
  const response = await callWorker(env, `/api/catalog?year=${year}`);
  const context = `/api/catalog?year=${year}`;
  expect(response.status === 200, `${context}: status=${response.status}`);
  const text = await response.text();
  scanNoMarkerText(text, context);
  assertCleanHeaders(response, context);
  expect(response.headers.get('content-type')?.startsWith('application/json'),
    `${context}: content-type=${response.headers.get('content-type')}`);
  expect(response.headers.get('cache-control') === 'no-store', `${context}: cache-control`);
  const catalog = JSON.parse(text);
  scanNoMarkerValue(catalog, context);
  expect(catalog && typeof catalog === 'object' && !Array.isArray(catalog), `${context}: payload type`);
  expect(catalog.year === year, `${context}: catalog year mismatch`);
  expect(Object.prototype.hasOwnProperty.call(catalog, 'revision') === false,
    `${context}: catalog exposes revision`);
  expect(catalog.levels && typeof catalog.levels === 'object' && !Array.isArray(catalog.levels),
    `${context}: catalog levels missing`);
  expect(isDeepStrictEqual(Object.keys(catalog.levels).sort(), ['county', 'prefecture', 'province']),
    `${context}: catalog levels mismatch`);
  const expected = { ...sourceCatalog };
  delete expected.revision;
  expect(isDeepStrictEqual(catalog, expected),
    `${context}: response differs from sanitized release catalog`);
}

async function checkFeaturesAndIslands(env, year, sourceCatalog) {
  for (const level of ['prefecture', 'county']) {
    const url = `/api/features?year=${year}&level=${level}&province=440000`;
    const context = `${url}`;
    const response = await callWorker(env, url);
    expect(response.status === 200, `${context}: status=${response.status}`);
    const text = await response.text();
    scanNoMarkerText(text, context);
    assertCleanHeaders(response, context);
    const collection = JSON.parse(text);
    scanNoMarkerValue(collection, context);
    expect(collection.type === 'FeatureCollection' && Array.isArray(collection.features),
      `${context}: bad FeatureCollection`);
    const expectedCount = sourceCatalog.levels[level].find((item) => item.code === '440000')?.count;
    expect(collection.features.length === expectedCount,
      `${context}: feature count ${collection.features.length} != catalog ${expectedCount}`);
    const hits = { inner: [], outer: [] };
    for (const feature of collection.features) {
      const props = feature?.properties;
      expect(props && typeof props === 'object' && !Array.isArray(props),
        `${context}: invalid feature properties`);
      expect(isDeepStrictEqual(Object.keys(props), FIELDS),
        `${context}: feature property fields mismatch (${props.featureId})`);
      expect(props.level === level, `${context}: feature level mismatch (${props.featureId})`);
      expect(props.year === year, `${context}: feature year mismatch (${props.featureId})`);
      expect(props.provinceCode === '440000', `${context}: provinceCode mismatch (${props.featureId})`);
      for (const [name, point] of Object.entries(ISLAND_POINTS)) {
        if (geometryCoversPoint(feature.geometry, point)) hits[name].push(props);
      }
    }
    for (const [name, point] of Object.entries(ISLAND_POINTS)) {
      const expected = ISLAND_EXPECT[name][level];
      const matches = hits[name];
      expect(matches.length === 1,
        `${context} ${name} (${point.join(',')}): expected 1 hit, got ${matches.length}`);
      expect(matches[0].code === expected.code && matches[0].name === expected.name,
        `${context} ${name}: expected ${expected.code} ${expected.name}, got ${matches[0].code} ${matches[0].name}`);
    }
  }
}

async function checkDownloadYear(env, year, fileEntry, disk) {
  const context = `/api/download?year=${year}`;
  env.DATA.resetCalls();
  const response = await callWorker(env, context);
  expect(response.status === 200, `${context}: status=${response.status}`);
  assertCleanHeaders(response, context);
  expect(response.headers.get('content-type')?.split(';')[0].trim().toLowerCase() === EXPECTED_MIME,
    `${context}: content-type=${response.headers.get('content-type')}`);
  expect(response.headers.get('cache-control') === 'no-store', `${context}: cache-control`);
  expect(response.headers.get('x-ctamap-version') === fileEntry.version,
    `${context}: X-CTAmap-Version=${response.headers.get('x-ctamap-version')}`);
  expect(response.headers.get('x-ctamap-year') === String(year),
    `${context}: X-CTAmap-Year=${response.headers.get('x-ctamap-year')}`);
  expect(response.headers.get('x-ctamap-layers') === EXPECTED_LAYERS,
    `${context}: X-CTAmap-Layers=${response.headers.get('x-ctamap-layers')}`);
  expect(response.headers.get('x-ctamap-revision') === null, `${context}: X-CTAmap-Revision exposed`);
  const disposition = response.headers.get('content-disposition');
  const filename = `CTAmap_${year}_${fileEntry.version}.gpkg`;
  expect(disposition === `attachment; filename="${filename}"`,
    `${context}: Content-Disposition ${JSON.stringify(disposition)} != expected for ${filename}`);
  expect(!/revision|neilingding|内伶仃|伶仃/i.test(filename), `${context}: internal label in filename`);
  const expectedLength = fileEntry.bytes;
  const headerLength = Number(response.headers.get('content-length'));
  expect(headerLength === expectedLength, `${context}: Content-Length=${headerLength} != ${expectedLength}`);
  const body = await hashResponseBody(response, true);
  expect(!body.markerFound, `${context}: internal island marker present in downloaded bytes`);
  expect(body.bytes === expectedLength, `${context}: downloaded bytes ${body.bytes} != ${expectedLength}`);
  expect(body.bytes === disk.bytes, `${context}: downloaded bytes ${body.bytes} != disk ${disk.bytes}`);
  expect(body.sha256 === fileEntry.sha256, `${context}: downloaded sha256 ${body.sha256} != indexed ${fileEntry.sha256}`);
  expect(body.sha256 === disk.sha256, `${context}: downloaded sha256 ${body.sha256} != disk ${disk.sha256}`);
  for (const key of env.DATA.calls) {
    expect(key === 'downloads/index.json' || key === `downloads/T${year}.gpkg`,
      `${context}: unexpected R2 key read: ${key}`);
  }
  expect(env.DATA.calls.includes(`downloads/T${year}.gpkg`), `${context}: primary GPKG key was not read`);
}

async function checkInternalR2Validation() {
  const sourceIndex = readJson(releasePath('downloads', 'index.json'));
  const sample = sourceIndex.files[0];
  const errors = [];
  const badEntries = [
    ['../escape', 'traversal revision'],
    ['bad revision', 'space revision'],
    [42, 'non-string revision'],
    ['', 'empty revision'],
  ];
  for (const [revision, label] of badEntries) {
    const overrides = new Map([
      ['downloads/index.json', { files: [{ ...sample, revision }] }],
    ]);
    const env = { DATA: new ReleaseR2(RELEASE_ROOT, overrides) };
    for (const path of ['/api/files', `/api/download?year=${sample.year}`]) {
      try {
        const response = await callWorker(env, path);
        expect(response.status === 503,
          `${path}: accepted malformed R2 index revision (${label}, status=${response.status})`);
        const text = await response.text();
        scanNoMarkerText(text, `${path} error`);
        scanNoMarkerValue(JSON.parse(text), `${path} error parsed`);
      } catch (error) {
        errors.push(describeError(error));
      }
    }
  }
  const corrupt = [
    ['{broken', 'malformed JSON'],
    [{ files: [{ ...sample, bytes: -1 }] }, 'negative bytes'],
    [{ files: [{ ...sample, version: '../escape' }] }, 'unsafe version'],
  ];
  for (const [value, label] of corrupt) {
    const env = { DATA: new ReleaseR2(RELEASE_ROOT, new Map([['downloads/index.json', value]])) };
    try {
      const response = await callWorker(env, '/api/files');
      expect(response.status === 503, `/api/files accepted corrupt R2 index (${label}, status=${response.status})`);
    } catch (error) {
      errors.push(describeError(error));
    }
  }
  const baseCatalog = readJson(releasePath('packages', '2011', 'catalog.json'));
  {
    const bad = { ...baseCatalog, year: 2012 };
    const env = { DATA: new ReleaseR2(RELEASE_ROOT, new Map([['packages/2011/catalog.json', bad]])) };
    try {
      const response = await callWorker(env, '/api/catalog?year=2011');
      expect(response.status === 503, `/api/catalog accepted mismatched R2 catalog year (status=${response.status})`);
    } catch (error) {
      errors.push(describeError(error));
    }
  }
  {
    const validIndex = { files: [{ ...sample, revision: 'neilingding-island' }] };
    const env = { DATA: new ReleaseR2(RELEASE_ROOT, new Map([['downloads/index.json', validIndex]])) };
    try {
      const response = await callWorker(env, '/api/files');
      expect(response.status === 200, `/api/files rejected valid internal revision (status=${response.status})`);
      const text = await response.text();
      scanNoMarkerText(text, '/api/files valid internal revision');
      scanNoMarkerValue(JSON.parse(text), '/api/files valid internal revision parsed');
    } catch (error) {
      errors.push(describeError(error));
    }
  }
  if (errors.length) fail(errors);
}

async function main() {
  const options = parseArgs(process.argv.slice(2));
  if (options.help) return;
  assertSetup();
  const entryPath = resolveWorkerEntry(options.entry);
  await loadWorker(entryPath);
  let shownEntry = entryPath;
  if (entryPath === DEFAULT_WORKER_ENTRY) {
    shownEntry = 'cloud/worker.mjs (default source)';
  } else if (!relative(PROJECT_ROOT, entryPath).startsWith('..')) {
    shownEntry = relative(PROJECT_ROOT, entryPath);
  }
  console.log(`worker entry: ${shownEntry}`);
  const started = Date.now();
  const groups = [];
  const run = async (label, fn) => {
    const groupStart = Date.now();
    try {
      await fn();
      console.log(`PASS ${label} (${Date.now() - groupStart}ms)`);
    } catch (error) {
      if (error instanceof CheckFailure) {
        groups.push(`${label}: ${error.message}`);
        console.log(`FAIL ${label}: ${error.message.split('\n')[0]}`);
      } else {
        throw error;
      }
    }
  };

  const disk = await computeDiskFacts();
  const diskFacts = disk.facts;
  if (disk.errors.length) {
    groups.push(`real release files: ${disk.errors.join('; ')}`);
    console.log(`FAIL real release files: ${disk.errors[0]}`);
  }

  const env = { DATA: new ReleaseR2(RELEASE_ROOT) };
  let filesPayload = null;
  await run('/api/files', async () => {
    filesPayload = await checkFilesEndpoint(env, diskFacts);
  });

  await run('catalog 1949-2026', async () => {
    const errors = [];
    for (const year of YEARS) {
      try {
        const sourceCatalog = readJson(releasePath('packages', String(year), 'catalog.json'));
        await checkCatalogYear(env, year, sourceCatalog);
      } catch (error) {
        errors.push(`${year}: ${describeError(error)}`);
      }
    }
    if (errors.length) fail(errors);
  });

  await run('features/islands 2011-2026', async () => {
    const errors = [];
    for (const year of ISLAND_YEARS) {
      try {
        const sourceCatalog = readJson(releasePath('packages', String(year), 'catalog.json'));
        await checkFeaturesAndIslands(env, year, sourceCatalog);
      } catch (error) {
        errors.push(`${year}: ${describeError(error)}`);
      }
    }
    if (errors.length) fail(errors);
  });

  await run('downloads 1949-2026', async () => {
    const errors = [];
    if (!filesPayload) {
      // /api/files already reported its failure. Keep checking downloads using
      // the release index metadata rather than skipping filename/hash checks.
      const rawIndex = readJson(releasePath('downloads', 'index.json'));
      filesPayload = {
        files: rawIndex.files.map((item) => ({
          year: item.year,
          bytes: item.bytes,
          version: item.version,
          url: item.url,
          sha256: item.sha256,
        })),
      };
    }
    const byYear = new Map(filesPayload.files.map((item) => [item.year, item]));
    const downloadEnv = { DATA: new ReleaseR2(RELEASE_ROOT) };
    for (const year of YEARS) {
      try {
        const entry = byYear.get(year);
        expect(entry, `year ${year}: missing /api/files entry`);
        const diskEntry = diskFacts.get(year);
        expect(diskEntry, `year ${year}: missing disk facts`);
        await checkDownloadYear(downloadEnv, year, entry, diskEntry);
      } catch (error) {
        errors.push(`${year}: ${describeError(error)}`);
      }
    }
    if (errors.length) fail(errors);
  });

  await run('R2 internal validation', checkInternalR2Validation);

  const elapsed = ((Date.now() - started) / 1000).toFixed(1);
  if (groups.length) {
    console.error(`\nFAIL: ${groups.length} check group(s) failed in ${elapsed}s`);
    for (const item of groups) console.error(`- ${item}`);
    process.exitCode = 1;
  } else {
    console.log(`\nPASS: 78 years verified (/api/files, /api/catalog, /api/download), real hashes and filenames, no internal markers, islands 2011-2026, R2 internal validation (${elapsed}s)`);
  }
}

try {
  await main();
} catch (error) {
  if (error instanceof SetupFailure) {
    console.error(`ERROR: ${error.message}`);
    process.exitCode = 2;
  } else {
    console.error(error?.stack || error?.message || String(error));
    process.exitCode = 1;
  }
}
