import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import {
  NativeAnnualError, NATIVE_ANNUAL_LIMITS, handleNativeAnnual,
} from './native-annual.mjs';

const BASE = 'https://example.test';
const PREFIX = 'native-annual/';
const FIRST_YEAR = 1949;
const LAST_YEAR = 2026;
const YEAR_COUNT = LAST_YEAR - FIRST_YEAR + 1;
const FIELDS = ['featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind'];
const FORMATS = ['shp', 'kml', 'geojson'];
const PUBLIC_FORMATS = ['gpkg', ...FORMATS];
const LAYERS = ['province', 'prefecture', 'county', 'maritime'];
const LOCKED_MARITIME = 'maritime-v1-df79084baadc';
const MARITIME_SOURCE = 'df79084baadcca17b61d5424b3b69f0d98c7182b2f3976f90b264fdcb20ab084';

// Exact shape from the real generated 1999 native-annual index (shipped in the
// release contract), so a mock-only fixture cannot silently drift from the
// consumer's optional maritime successor contract again.
const REAL_SUCCESSOR_MANIFEST = '509290fa34923def9f1fb00c9595b6978bc32a37bc8d97f71d72a23152c37359';
const REAL_MARITIME_SUCCESSOR = Object.freeze({
  schema: 'ctamap.maritime-release-zips-successor.v2',
  releaseVersion: 'maritime-publiczip-v1-509290fa3492',
  releaseObjectManifestSha256: REAL_SUCCESSOR_MANIFEST,
  sourceMaterialVersion: LOCKED_MARITIME,
  sourceObjectManifestSha256: 'aeb9ea568b9ae01334598d875775c9d31a3d559a72f972714a7b8f41be40fa95',
  sourceGpkgSha256: 'bea2930ef9e37b2485b213fa60375c30290d9d7c86bede4944fce917bd745ec5',
  sourceGpkgBytes: 106496,
  source: {
    dataset: 'CTAmap v2.0（2000–2026）',
    file: '十段线/十段线.shp',
    sha256: MARITIME_SOURCE,
    license: 'CC BY 4.0（CTAmap v2.0 数据集发布许可）',
    attributionSha256: '5621104896096a9659b84fba4043c891029fe95f550a8294cdf8e2bdb6e04b9b',
    officialReviewStatus: 'candidate-pending-standard-map-review',
  },
  declaration: {
    researchReference: true,
    wechatText: '请关注公众号锐多宝',
    preserveOriginalFormatReadme: true,
    attachmentsIncludeSource: true,
  },
  geometry: { featureCount: 10, vertexCount: 199, gpkgUnchanged: true },
  allYearsShared: true,
  attachments: [
    {
      arcname: 'CITATION.txt',
      bytes: 2551,
      sha256: 'c11946abe54324f961294e1612d20c1d656deb8335eb396e921e5dd00aae6832',
    },
    {
      arcname: 'README.txt',
      bytes: 2854,
      sha256: 'b1545f8505b899a766fb4377e1042d5d8774277846fcecc275145e1d74c14a98',
    },
  ],
});
const cloneRealSuccessor = () => JSON.parse(JSON.stringify(REAL_MARITIME_SUCCESSOR));
const encoder = new TextEncoder();

const bytesOf = (value) => {
  if (value instanceof Uint8Array) return value;
  const text = typeof value === 'string' ? value : JSON.stringify(value);
  return encoder.encode(text);
};
const sha256 = (bytes) => createHash('sha256').update(bytes).digest('hex');
const expectedText = (bytes) => new TextDecoder().decode(bytes);

class MockR2 {
  constructor(entries = new Map()) {
    this.entries = new Map();
    this.calls = [];
    this.getCalls = [];
    this.headCalls = [];
    this.arrayBufferCalls = [];
    this.textCalls = [];
    this.bytesServed = 0;
    for (const [key, value] of entries) this.entries.set(key, bytesOf(value));
  }

  _stream(entry, offset, length) {
    const self = this;
    const CHUNK = 64 * 1024;
    let sent = 0;
    return new ReadableStream({
      pull(controller) {
        if (sent >= length) {
          controller.close();
          return;
        }
        const n = Math.min(CHUNK, length - sent);
        const chunk = entry.subarray(offset + sent, offset + sent + n);
        sent += n;
        self.bytesServed += chunk.byteLength;
        controller.enqueue(chunk);
      },
    }, { highWaterMark: 0 });
  }

  _object(key, entry, options, method) {
    const fullSize = entry.byteLength;
    const requested = options && options.range ? options.range : null;
    const offset = requested ? requested.offset : 0;
    const length = requested ? requested.length : fullSize;
    const base = {
      size: fullSize,
      range: requested ? { offset: requested.offset, length: requested.length } : undefined,
      body: method === 'HEAD' ? null : this._stream(entry, offset, length),
    };
    base.arrayBuffer = async () => {
      this.arrayBufferCalls.push(key);
      if (base.body) { try { await base.body.cancel(); } catch { /* ignore */ } }
      return entry.buffer.slice(entry.byteOffset, entry.byteOffset + entry.byteLength);
    };
    base.text = async () => {
      this.textCalls.push(key);
      if (base.body) { try { await base.body.cancel(); } catch { /* ignore */ } }
      return new TextDecoder().decode(entry);
    };
    return base;
  }

  async get(key, options) {
    this.calls.push(key);
    this.getCalls.push({ key, options: options ?? null });
    const entry = this.entries.get(key);
    if (entry === undefined) return null;
    return this._object(key, entry, options, 'GET');
  }

  async head(key) {
    this.calls.push(key);
    this.headCalls.push(key);
    const entry = this.entries.get(key);
    if (entry === undefined) return null;
    return this._object(key, entry, null, 'HEAD');
  }
}

function putObject(objects, relativeKey, text) {
  const bytes = bytesOf(text);
  objects.set(`${PREFIX}${relativeKey}`, bytes);
  return { key: relativeKey, bytes: bytes.byteLength, sha256: sha256(bytes) };
}

function wholeGpkgText(year) {
  return `WHOLE-GPKG-${year}`;
}
function wholeFormatText(format, year) {
  return `WHOLE-ZIP-${format}-${year}`;
}
function layerObjectKey(code, year, format, materialVersion) {
  const ext = format === 'gpkg' ? 'gpkg' : `${format}.zip`;
  if (code === 'maritime') return `layers/maritime/${materialVersion}/${format}/maritime.${ext}`;
  return `layers/${code}/${year}/${format}/T${year}.${ext}`;
}
function layerObjectText(code, year, format) {
  if (code === 'maritime') return `MARITIME-${format}`;
  return `LAYER-${code}-${year}-${format}`;
}

function makeFixture({
  years = [2026],
  withLayers = true,
  layerRoster = LAYERS,
  dropLayer = null,
} = {}) {
  const objects = new Map();
  const entries = [];
  for (const year of years) {
    const gpkg = putObject(objects, `downloads/T${year}.gpkg`, wholeGpkgText(year));
    const formats = {};
    for (const format of FORMATS) {
      formats[format] = putObject(
        objects, `annual-formats/${year}/${format}.zip`, wholeFormatText(format, year));
    }
    const entry = { year, gpkg, formats };
    if (withLayers) {
      const layers = {};
      for (const code of layerRoster) {
        if (code === dropLayer) continue;
        const materialVersion = code === 'maritime' ? LOCKED_MARITIME : `${code}-v1`;
        const layerObjects = {};
        for (const format of PUBLIC_FORMATS) {
          const key = layerObjectKey(code, year, format, materialVersion);
          layerObjects[format] = putObject(objects, key, layerObjectText(code, year, format));
        }
        const layer = {
          objects: layerObjects,
          sourceSha256: code === 'maritime' ? MARITIME_SOURCE : sha256(bytesOf(`SRC-${code}-${year}`)),
          sourceVersion: code === 'maritime' ? 'shared-modern-v1' : `${code}-native-v1`,
          materialVersion,
          label: code === 'maritime' ? '十段线' : code,
          geometryType: 'MultiPolygon',
        };
        if (code === 'maritime') {
          layer.shared = true;
          layer.temporal = 'shared-modern-reference';
          layer.historicalUse = false;
        }
        layers[code] = layer;
      }
      entry.layers = layers;
    }
    entries.push(entry);
  }
  const doc = {
    schemaVersion: 1,
    version: 'native-annual',
    precision: 'native',
    fields: [...FIELDS],
    years: entries,
  };
  const fixture = { objects, doc, entries };
  reindex(fixture);
  return fixture;
}

function reindex(fixture) {
  fixture.objects.set(`${PREFIX}index.json`, bytesOf(JSON.stringify(fixture.doc)));
  return fixture;
}

function addRealSuccessor(fixture) {
  for (const entry of fixture.entries) {
    const maritime = entry.layers.maritime;
    maritime.objects.gpkg.bytes = REAL_MARITIME_SUCCESSOR.sourceGpkgBytes;
    maritime.objects.gpkg.sha256 = REAL_MARITIME_SUCCESSOR.sourceGpkgSha256;
    maritime.downloadZipSuccessor = cloneRealSuccessor();
  }
  return reindex(fixture);
}

function envFor(fixture) {
  return { DATA: new MockR2(fixture.objects) };
}

async function call(env, path, options = {}) {
  const response = await handleNativeAnnual(
    new Request(`${BASE}${path}`, {
      method: options.method || 'GET',
      headers: options.headers || {},
    }),
    env,
  );
  let data = null;
  let text = null;
  const contentType = response.headers.get('content-type') || '';
  if (contentType.includes('application/json')) {
    text = await response.clone().text();
    try { data = JSON.parse(text); } catch { /* ignore */ }
  }
  return { response, data, text, env };
}

// ---------------------------------------------------------------------------
// Scoped partial verified-year release compatibility
// ---------------------------------------------------------------------------

test('partial index exposes only verified years plus explicit scope metadata', async () => {
  const fixture = makeFixture({ years: [2025, 2026], withLayers: true });
  const env = envFor(fixture);

  const { response, data } = await call(env, '/api/files');
  assert.equal(response.status, 200);
  assert.equal(response.headers.get('x-ctamap-precision'), 'native');
  assert.equal(response.headers.get('x-ctamap-version'), 'native-annual');
  assert.equal(response.headers.get('x-ctamap-release-scope'), 'partial');
  assert.equal(response.headers.get('x-ctamap-available-years'), '2025,2026');
  assert.equal(data.precision, 'native');
  assert.deepEqual(data.files.map((file) => file.year), [2025, 2026]);
  assert.deepEqual(data.scope, {
    kind: 'verified-years',
    complete: false,
    availableYears: [2025, 2026],
    yearCount: 2,
  });
  for (const file of data.files) {
    assert.deepEqual(Object.keys(file.layers).sort(), [...LAYERS].sort());
    for (const code of LAYERS) {
      assert.deepEqual(Object.keys(file.layers[code].formats).sort(), [...PUBLIC_FORMATS].sort());
      assert.equal(file.layers[code].precision, 'native');
    }
  }

  const one = await call(env, '/api/files?year=2025');
  assert.equal(one.response.status, 200);
  assert.deepEqual(one.data.files.map((file) => file.year), [2025]);
  assert.deepEqual(one.data.scope.availableYears, [2025, 2026]);

  const absent = await call(env, '/api/files?year=2024');
  assert.equal(absent.response.status, 200);
  assert.deepEqual(absent.data.files, []);
  assert.deepEqual(absent.data.scope.availableYears, [2025, 2026]);

  const head = await call(env, '/api/files', { method: 'HEAD' });
  assert.equal(head.response.status, 200);
  assert.equal(head.response.headers.get('x-ctamap-release-scope'), 'partial');
  assert.equal(head.response.headers.get('x-ctamap-available-years'), '2025,2026');
  assert.equal((await head.response.arrayBuffer()).byteLength, 0);
});

test('download for an unreleased year returns 404 with scope headers, no object reads', async () => {
  const fixture = makeFixture({ years: [2025, 2026], withLayers: true });
  const env = envFor(fixture);
  for (const query of [
    '/api/download?year=2024',
    '/api/download?year=2024&format=kml&layer=county',
  ]) {
    const { response, data } = await call(env, query);
    assert.equal(response.status, 404, query);
    assert.equal(data.code, 'not_found', query);
    assert.equal(data.precision, 'native', query);
    assert.equal(response.headers.get('x-ctamap-release-scope'), 'partial', query);
    assert.equal(response.headers.get('x-ctamap-available-years'), '2025,2026', query);
  }
  assert.deepEqual(env.DATA.calls, [`${PREFIX}index.json`, `${PREFIX}index.json`]);
});

test('full 78-year legacy index keeps the legacy response shape', async () => {
  const allYears = Array.from({ length: YEAR_COUNT }, (_, i) => FIRST_YEAR + i);
  const fixture = makeFixture({ years: allYears, withLayers: false });
  const env = envFor(fixture);
  const { response, data } = await call(env, '/api/files');
  assert.equal(response.status, 200);
  assert.equal(data.files.length, 78);
  assert.equal(data.files[0].year, 1949);
  assert.equal(data.files[77].year, 2026);
  assert.equal(Object.hasOwn(data, 'scope'), false);
  assert.equal(response.headers.get('x-ctamap-release-scope'), null);
  assert.equal(response.headers.get('x-ctamap-available-years'), null);
  assert.equal(Object.hasOwn(data.files[0], 'layers'), false);
});

// ---------------------------------------------------------------------------
// Legacy no-layer whole-year package compatibility
// ---------------------------------------------------------------------------

test('legacy no-layer whole-year entry downloads GPKG and ZIP formats on a partial index', async () => {
  const fixture = makeFixture({ years: [2025], withLayers: false });
  const env = envFor(fixture);

  const listing = await call(env, '/api/files?year=2025');
  assert.equal(listing.response.status, 200);
  assert.equal(listing.data.files.length, 1);
  assert.equal(Object.hasOwn(listing.data.files[0], 'layers'), false);
  assert.equal(listing.data.files[0].url, '/api/download?year=2025');

  const gpkg = await call(env, '/api/download?year=2025');
  assert.equal(gpkg.response.status, 200);
  assert.equal(gpkg.response.headers.get('content-type'), 'application/geopackage+sqlite3');
  assert.equal(gpkg.response.headers.get('x-ctamap-layer'), null);
  assert.match(gpkg.response.headers.get('content-disposition'), /CTAmap_2025_native-annual\.gpkg/);
  assert.equal(expectedText(new Uint8Array(await gpkg.response.arrayBuffer())), wholeGpkgText(2025));

  for (const format of FORMATS) {
    const zip = await call(env, `/api/download?year=2025&format=${format}`);
    assert.equal(zip.response.status, 200, format);
    assert.equal(zip.response.headers.get('content-type'), 'application/zip', format);
    assert.equal(zip.response.headers.get('x-ctamap-layer'), null, format);
    assert.equal(
      expectedText(new Uint8Array(await zip.response.arrayBuffer())),
      wholeFormatText(format, 2025),
      format,
    );
  }

  const beforeLayer = env.DATA.calls.length;
  const layerRequest = await call(env, '/api/download?year=2025&layer=province');
  assert.equal(layerRequest.response.status, 404);
  assert.equal(layerRequest.data.code, 'not_found');
  // No fallback to the whole-year GPKG when a layer was explicitly requested.
  assert.deepEqual(env.DATA.calls.slice(beforeLayer), [`${PREFIX}index.json`]);
  assert.equal(env.DATA.calls.some((key) => key.startsWith(`${PREFIX}packages/`)), false);
});

// ---------------------------------------------------------------------------
// Four layers x four formats, exact-year independence, shared modern maritime
// ---------------------------------------------------------------------------

test('four layers x four formats are independently downloadable for each verified year', async () => {
  const years = [2025, 2026];
  const fixture = makeFixture({ years, withLayers: true });
  const env = envFor(fixture);

  const listed = await call(env, '/api/files');
  assert.equal(listed.response.status, 200);
  for (const file of listed.data.files) {
    assert.deepEqual(Object.keys(file.layers).sort(), [...LAYERS].sort());
    for (const code of LAYERS) {
      const layer = file.layers[code];
      assert.equal(layer.precision, 'native');
      assert.equal(layer.materialVersion, code === 'maritime' ? LOCKED_MARITIME : `${code}-v1`);
      assert.equal(layer.bytes, layer.formats.gpkg.size);
      assert.equal(layer.sha256, layer.formats.gpkg.sha256);
      for (const format of PUBLIC_FORMATS) {
        const entry = layer.formats[format];
        assert.ok(entry.size > 0);
        assert.match(entry.sha256, /^[0-9a-f]{64}$/);
        assert.equal(entry.url, `/api/download?year=${file.year}&format=${format}&layer=${code}`);
      }
      if (code === 'maritime') {
        assert.equal(layer.shared, true);
        assert.equal(layer.temporal, 'shared-modern-reference');
        assert.equal(layer.historicalUse, false);
      } else {
        assert.notEqual(layer.shared, true);
        assert.equal(layer.historicalUse, undefined);
      }
    }
  }

  for (const year of years) {
    for (const code of LAYERS) {
      for (const format of PUBLIC_FORMATS) {
        const before = env.DATA.calls.length;
        const path = `/api/download?year=${year}&format=${format}&layer=${code}`;
        const { response, env: used } = await call(env, path);
        assert.equal(response.status, 200, path);
        assert.equal(response.headers.get('x-ctamap-year'), String(year), path);
        assert.equal(response.headers.get('x-ctamap-layer'), code, path);
        assert.equal(response.headers.get('x-ctamap-format'), format, path);
        assert.equal(response.headers.get('x-ctamap-precision'), 'native', path);
        assert.equal(response.headers.get('x-ctamap-version'), 'native-annual', path);
        const materialVersion = code === 'maritime' ? LOCKED_MARITIME : `${code}-v1`;
        assert.equal(response.headers.get('x-ctamap-material-version'), materialVersion, path);
        const layerMeta = fixture.entries.find((entry) => entry.year === year).layers[code];
        assert.equal(response.headers.get('x-ctamap-source-sha256'), layerMeta.sourceSha256, path);
        assert.equal(response.headers.get('content-type'),
          format === 'gpkg' ? 'application/geopackage+sqlite3' : 'application/zip', path);
        assert.match(
          response.headers.get('content-disposition'),
          new RegExp(format === 'gpkg'
            ? `CTAmap_${year}_${code}_native-annual\\.gpkg`
            : `CTAmap_${year}_${code}_${format.toUpperCase()}\\.zip`),
          path,
        );
        const body = expectedText(new Uint8Array(await response.arrayBuffer()));
        assert.equal(body, layerObjectText(code, year, format), path);
        const added = used.DATA.calls.slice(before);
        const expectedKey = `${PREFIX}${layerObjectKey(code, year, format, materialVersion)}`;
        // Only the index (already cached in memory per request) plus the exact
        // layer object key is read; no simplified or cross-year fallback keys.
        assert.ok(added.every((key) => key === `${PREFIX}index.json` || key === expectedKey), path);
        if (format === 'gpkg') {
          // Shared maritime GPKG is the same fixed object namespace for both years.
          if (code === 'maritime') assert.ok(expectedKey.includes('/maritime/maritime-v1-'));
          else assert.ok(expectedKey.includes(`/${code}/${year}/gpkg/T${year}.gpkg`));
        }
      }
    }
    // Legacy whole-year no-layer download stays available beside per-layer files.
    const whole = await call(env, `/api/download?year=${year}&format=geojson`);
    assert.equal(whole.response.status, 200);
    assert.equal(whole.response.headers.get('x-ctamap-layer'), null);
    assert.equal(
      expectedText(new Uint8Array(await whole.response.arrayBuffer())),
      wholeFormatText('geojson', year),
    );
  }
  assert.ok(env.DATA.arrayBufferCalls.length > 0);
  assert.equal(env.DATA.arrayBufferCalls.every((key) => key === `${PREFIX}index.json`), true);
  assert.equal(env.DATA.calls.every((key) => key.startsWith(PREFIX)), true);
  assert.equal(env.DATA.calls.some((key) => key.includes('/packages/')), false);
  assert.equal(env.DATA.calls.some((key) => key.includes('downloads/index.json')), false);
  assert.equal(env.DATA.calls.some((key) => key.startsWith('native-annual/annual-formats/sizes.json')), false);
});

test('shared modern maritime object is identical across years while admin layers are year-bound', async () => {
  const fixture = makeFixture({ years: [2025, 2026], withLayers: true });
  const env = envFor(fixture);
  const { data } = await call(env, '/api/files');
  const [first, second] = data.files;
  for (const format of PUBLIC_FORMATS) {
    assert.equal(
      first.layers.maritime.formats[format].sha256,
      second.layers.maritime.formats[format].sha256,
    );
  }
  for (const code of ['province', 'prefecture', 'county']) {
    for (const format of PUBLIC_FORMATS) {
      assert.notEqual(
        first.layers[code].formats[format].sha256,
        second.layers[code].formats[format].sha256,
      );
    }
  }
});

test('missing layer is reported clearly and never falls back to the whole-year package', async () => {
  const fixture = makeFixture({ years: [2026], withLayers: true, dropLayer: 'county' });
  const env = envFor(fixture);
  const listed = await call(env, '/api/files?year=2026');
  assert.equal(listed.response.status, 200);
  assert.deepEqual(Object.keys(listed.data.files[0].layers).sort(),
    ['maritime', 'prefecture', 'province']);

  const missing = await call(env, '/api/download?year=2026&format=gpkg&layer=county');
  assert.equal(missing.response.status, 404);
  assert.equal(missing.data.code, 'not_found');
  assert.match(missing.data.error, /county/);
  assert.equal(env.DATA.calls.some((key) => key.includes('downloads/T2026.gpkg')), false);
  assert.equal(env.DATA.calls.some((key) => key.includes('/county/')), false);

  const province = await call(env, '/api/download?year=2026&format=gpkg&layer=province');
  assert.equal(province.response.status, 200);
  assert.equal(
    expectedText(new Uint8Array(await province.response.arrayBuffer())),
    layerObjectText('province', 2026, 'gpkg'),
  );
});

test('a layer entry with a missing exact format fails closed as corrupt', async () => {
  const fixture = makeFixture({ years: [2026], withLayers: true });
  delete fixture.entries[0].layers.province.objects.geojson;
  reindex(fixture);
  const env = envFor(fixture);
  const listed = await call(env, '/api/files');
  assert.equal(listed.response.status, 503);
  assert.equal(listed.data.code, 'corrupt');
  const download = await call(env, '/api/download?year=2026&format=geojson&layer=province');
  assert.equal(download.response.status, 503);
  assert.equal(download.data.code, 'corrupt');
  assert.deepEqual(env.DATA.calls, [`${PREFIX}index.json`, `${PREFIX}index.json`]);
});

// ---------------------------------------------------------------------------
// Index integrity and fail-closed boundaries
// ---------------------------------------------------------------------------

test('scoped index still rejects empty, duplicate, unsorted, out-of-range and unknown fields', async () => {
  const cases = [
    {
      label: 'empty',
      fixture: makeFixture({ years: [], withLayers: false }),
      status: 503,
      code: 'incomplete',
    },
    {
      label: 'duplicate',
      fixture: makeFixture({ years: [2025, 2025], withLayers: false }),
      status: 503,
      code: 'corrupt',
    },
    {
      label: 'unsorted',
      fixture: makeFixture({ years: [2026, 2025], withLayers: false }),
      status: 503,
      code: 'corrupt',
    },
    {
      label: 'unknown root field',
      fixture: (() => {
        const f = makeFixture({ years: [2026], withLayers: false });
        f.doc.releaseScope = 'partial-verified-years';
        reindex(f);
        return f;
      })(),
      status: 503,
      code: 'corrupt',
    },
    {
      label: 'previewOnly entry',
      fixture: (() => {
        const f = makeFixture({ years: [2026], withLayers: false });
        f.doc.years[0].previewOnly = true;
        reindex(f);
        return f;
      })(),
      status: 503,
      code: 'corrupt',
    },
    {
      label: 'out-of-range year',
      fixture: (() => {
        const f = makeFixture({ years: [2026], withLayers: false });
        f.doc.years[0].year = 2027;
        reindex(f);
        return f;
      })(),
      status: 503,
      code: 'corrupt',
    },
  ];
  for (const item of cases) {
    const env = envFor(item.fixture);
    const { response, data } = await call(env, '/api/files');
    assert.equal(response.status, item.status, item.label);
    assert.equal(data.code, item.code, item.label);
    assert.deepEqual(env.DATA.calls, [`${PREFIX}index.json`], item.label);
  }
});

test('shared maritime lock rejects version, flags, source and cross-year drift', async () => {
  const mutations = [
    (f) => { f.entries[1].layers.maritime.materialVersion = 'maritime-v2-other'; },
    (f) => { f.entries[0].layers.maritime.shared = false; },
    (f) => { f.entries[0].layers.maritime.historicalUse = true; },
    (f) => { f.entries[0].layers.maritime.temporal = 'yearly-history'; },
    (f) => { f.entries[1].layers.maritime.sourceSha256 = 'a'.repeat(64); },
    (f) => {
      const key = `${PREFIX}${f.entries[1].layers.maritime.objects.gpkg.key}`;
      const bytes = bytesOf('DRIFTED-MARITIME');
      f.objects.set(key, bytes);
      f.entries[1].layers.maritime.objects.gpkg.bytes = bytes.byteLength;
      f.entries[1].layers.maritime.objects.gpkg.sha256 = sha256(bytes);
    },
  ];
  for (const mutate of mutations) {
    const fixture = makeFixture({ years: [2025, 2026], withLayers: true });
    mutate(fixture);
    reindex(fixture);
    const env = envFor(fixture);
    const { response, data } = await call(env, '/api/files');
    assert.equal(response.status, 503);
    assert.equal(data.code, 'corrupt');
  }
});

test('real generated annual index successor contract accepts exact shape and rejects drift', async () => {
  const fixture = addRealSuccessor(makeFixture({ years: [1999, 2000], withLayers: true }));
  const accepted = await call(envFor(fixture), '/api/files?year=1999');
  assert.equal(accepted.response.status, 200);
  assert.equal(accepted.data.precision, 'native');
  assert.deepEqual(accepted.data.scope.availableYears, [1999, 2000]);
  const maritime = accepted.data.files[0].layers.maritime;
  assert.equal(maritime.materialVersion, LOCKED_MARITIME);
  assert.equal(maritime.formats.gpkg.size, REAL_MARITIME_SUCCESSOR.sourceGpkgBytes);
  assert.equal(maritime.formats.gpkg.sha256, REAL_MARITIME_SUCCESSOR.sourceGpkgSha256);

  const mutations = [
    ['unknown maritime field', (f) => { f.entries[0].layers.maritime.extraField = true; }],
    ['successor on non-maritime layer', (f) => {
      f.entries[0].layers.province.downloadZipSuccessor = cloneRealSuccessor();
    }],
    ['bad successor schema', (f) => {
      f.entries[0].layers.maritime.downloadZipSuccessor.schema = 'ctamap.maritime-release-zips-successor.v1';
    }],
    ['bad releaseVersion formula', (f) => {
      f.entries[0].layers.maritime.downloadZipSuccessor.releaseVersion = 'maritime-publiczip-v1-000000000000';
    }],
    ['source gpkg bytes mismatch', (f) => {
      f.entries[0].layers.maritime.downloadZipSuccessor.sourceGpkgBytes = 1;
    }],
    ['missing required attachment', (f) => {
      f.entries[0].layers.maritime.downloadZipSuccessor.attachments.pop();
    }],
    ['cross-year successor drift', (f) => {
      const successor = f.entries[1].layers.maritime.downloadZipSuccessor;
      successor.releaseObjectManifestSha256 = 'b'.repeat(64);
      successor.releaseVersion = `maritime-publiczip-v1-${'b'.repeat(12)}`;
    }],
  ];
  for (const [label, mutate] of mutations) {
    const bad = addRealSuccessor(makeFixture({ years: [1999, 2000], withLayers: true }));
    mutate(bad);
    reindex(bad);
    const env = envFor(bad);
    const { response, data } = await call(env, '/api/files?year=1999');
    assert.equal(response.status, 503, label);
    assert.equal(data.code, 'corrupt', label);
  }
});

test('real generated annual index raw-byte pin covers CRLF bytes and rejects LF-normalized pin', async () => {
  const fixture = addRealSuccessor(makeFixture({ years: [1999], withLayers: true }));
  const LF = String.fromCharCode(10);
  const CRLF = String.fromCharCode(13) + LF;
  const pretty = JSON.stringify(fixture.doc, null, 2).split(LF).join(CRLF);
  const crlf = encoder.encode(pretty);
  fixture.objects.set(`${PREFIX}index.json`, crlf);
  const rawPin = sha256(crlf);
  const lfPin = sha256(encoder.encode(pretty.split(CRLF).join(LF)));
  assert.notEqual(rawPin, lfPin);
  const bucket = new MockR2(fixture.objects);
  const accepted = await call({
    ANNUAL_DOWNLOADS: bucket,
    ANNUAL_DOWNLOADS_INDEX_SHA256: rawPin,
  }, '/api/files?year=1999');
  assert.equal(accepted.response.status, 200);
  assert.deepEqual(accepted.data.scope.availableYears, [1999]);
  const wrong = await call({
    ANNUAL_DOWNLOADS: new MockR2(fixture.objects),
    ANNUAL_DOWNLOADS_INDEX_SHA256: lfPin,
  }, '/api/files?year=1999');
  assert.equal(wrong.response.status, 503);
  assert.equal(wrong.data.code, 'index_pin_mismatch');
});

test('range requests on a layer object are forwarded to R2 and only expose the slice', async () => {
  const fixture = makeFixture({ years: [2026], withLayers: true });
  const env = envFor(fixture);
  const { response, data } = await call(
    env,
    '/api/download?year=2026&format=gpkg&layer=province',
    { headers: { range: 'bytes=4-11' } },
  );
  assert.equal(response.status, 206);
  const full = layerObjectText('province', 2026, 'gpkg');
  assert.equal(response.headers.get('content-range'), `bytes 4-11/${full.length}`);
  assert.equal(Number(response.headers.get('content-length')), 8);
  assert.equal(expectedText(new Uint8Array(await response.arrayBuffer())), full.slice(4, 12));
  const key = `${PREFIX}${layerObjectKey('province', 2026, 'gpkg', 'province-v1')}`;
  const ranged = env.DATA.getCalls.find((item) => item.key === key);
  assert.deepEqual(ranged.options, { range: { offset: 4, length: 8 } });
  assert.deepEqual(env.DATA.arrayBufferCalls, [`${PREFIX}index.json`]);
  // Range responses still carry no error payload.
  assert.equal(data, null);
});

test('NativeAnnualError and limits stay exported for consumers', () => {
  assert.equal(typeof NativeAnnualError, 'function');
  const err = new NativeAnnualError(400, 'invalid_request', 'bad');
  assert.equal(err.name, 'NativeAnnualError');
  assert.equal(err.status, 400);
  assert.ok(NATIVE_ANNUAL_LIMITS.maxIndexBytes > 0);
});
