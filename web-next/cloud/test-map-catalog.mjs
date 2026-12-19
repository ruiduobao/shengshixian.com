import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { handleMapCatalog } from './map-catalog.mjs';

const SQL = readFileSync(new URL('./map-catalog.sql', import.meta.url), 'utf8');
const ORIGIN = 'https://example.test';
const SOURCE_SHA = 'a'.repeat(64);
const DOI = 'https://doi.org/10.5281/zenodo.22179207';

const LAYERS = [
  {
    year: 2000,
    level: 'province',
    format: 'gpkg',
    filename: 'ctamap_2000_province.gpkg',
    url: 'https://zenodo.org/api/records/22179207/files/ctamap_2000_province.gpkg/content',
    bytes: 11177984,
    record_md5: 'a2944516a031c8a82fa875c0acfd0c2d',
  },
  {
    year: 2000,
    level: 'prefecture',
    format: 'gpkg',
    filename: 'ctamap_2000_prefecture.gpkg',
    url: 'https://zenodo.org/api/records/22179207/files/ctamap_2000_prefecture.gpkg/content',
    bytes: 27770880,
    record_md5: 'abf14c6bad0723c3904bc9b8c7b9d45a',
  },
  {
    year: 2000,
    level: 'county',
    format: 'gpkg',
    filename: 'ctamap_2000_county.gpkg',
    url: 'https://zenodo.org/api/records/22179207/files/ctamap_2000_county.gpkg/content',
    bytes: 66453504,
    record_md5: '8c0bc6101ce8f8055852ec9dd9a1c5dd',
  },
  {
    year: 2001,
    level: 'province',
    format: 'gpkg',
    filename: 'ctamap_2001_province.gpkg',
    url: 'https://zenodo.org/api/records/22179207/files/ctamap_2001_province.gpkg/content',
    bytes: 11177984,
    record_md5: 'b9297e71b0051964db368eece22c54f3',
  },
  {
    year: 2026,
    level: 'county',
    format: 'gpkg',
    filename: 'ctamap_2026_county.gpkg',
    url: 'https://zenodo.org/api/records/22179207/files/ctamap_2026_county.gpkg/content',
    bytes: 64118784,
    record_md5: 'e2a74da75e0901e4fc06daada0dd5180',
  },
];

function binding(sql) {
  return {
    prepare(query) {
      return {
        bind(...params) {
          return {
            async first() { return sql.prepare(query).get(...params) ?? null; },
            async all() { return { results: sql.prepare(query).all(...params) }; },
            async run() { return sql.prepare(query).run(...params); },
          };
        },
      };
    },
  };
}

function seeded({ state = true, layers = LAYERS } = {}) {
  const sql = new DatabaseSync(':memory:');
  sql.exec(SQL);
  sql.exec(SQL);
  if (state) {
    sql.prepare('INSERT INTO map_catalog_state(record_id,source_sha256) VALUES(?,?)')
      .run(22179207, SOURCE_SHA);
  }
  // Insert in an order that deliberately differs from the public JSON order.
  const insert = sql.prepare(`INSERT INTO map_published_layers
    (year,level,format,filename,url,bytes,record_md5) VALUES(?,?,?,?,?,?,?)`);
  for (const row of [...layers].reverse()) {
    insert.run(row.year, row.level, row.format, row.filename, row.url, row.bytes, row.record_md5);
  }
  return { sql, db: binding(sql) };
}

async function call(env, path = '/api/map-catalog', { method = 'GET', headers = {} } = {}) {
  const response = await handleMapCatalog(
    new Request(`${ORIGIN}${path}`, { method, headers }),
    env,
  );
  assert.ok(response instanceof Response);
  const text = await response.text();
  let data = null;
  if (text) data = JSON.parse(text);
  return { response, status: response.status, headers: response.headers, text, data };
}

test('schema is idempotent, enforces composite PK and singleton state', () => {
  const sql = new DatabaseSync(':memory:');
  try {
    sql.exec(SQL);
    sql.exec(SQL);
    const tables = sql.prepare(
      "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name",
    ).all().map((row) => row.name);
    assert.deepEqual(tables, ['map_catalog_state', 'map_published_layers']);

    const layerCols = sql.prepare('PRAGMA table_info(map_published_layers)').all()
      .map((row) => ({ name: row.name, notnull: row.notnull, pk: row.pk }));
    assert.deepEqual(layerCols.map((row) => row.name),
      ['year', 'level', 'format', 'filename', 'url', 'bytes', 'record_md5']);
    assert.equal(layerCols.find((row) => row.name === 'year').pk, 1);
    assert.equal(layerCols.find((row) => row.name === 'level').pk, 2);

    const stateCols = sql.prepare('PRAGMA table_info(map_catalog_state)').all()
      .map((row) => row.name);
    assert.deepEqual(stateCols, ['singleton', 'record_id', 'source_sha256']);

    const insertLayer = sql.prepare(`INSERT INTO map_published_layers
      (year,level,format,filename,url,bytes,record_md5) VALUES(?,?,?,?,?,?,?)`);
    insertLayer.run(2000, 'province', 'gpkg', 'a', 'https://example.test/a', 1, 'md5');
    assert.throws(() => insertLayer.run(2000, 'province', 'gpkg', 'b', 'https://example.test/b', 1, 'md5'));

    sql.prepare('INSERT INTO map_catalog_state(record_id,source_sha256) VALUES(?,?)')
      .run(22179207, SOURCE_SHA);
    assert.throws(() => sql.prepare('INSERT INTO map_catalog_state VALUES(1,?,?)').run(22179207, SOURCE_SHA));
    assert.throws(() => sql.prepare('INSERT INTO map_catalog_state VALUES(0,?,?)').run(22179207, SOURCE_SHA));
    assert.equal(sql.prepare('SELECT count(*) AS n FROM map_catalog_state').get().n, 1);
    assert.equal(sql.prepare('PRAGMA integrity_check').get().integrity_check, 'ok');
  } finally {
    sql.close();
  }
});

test('missing binding, uninitialized database and invalid state return 503', async () => {
  const missing = await call({});
  assert.equal(missing.status, 503);
  assert.equal(typeof missing.data.error, 'string');

  const noFallback = await call({
    DB: { prepare() { throw new Error('env.DB must not be used'); } },
  });
  assert.equal(noFallback.status, 503);

  const blank = new DatabaseSync(':memory:');
  try {
    const raw = await call({ MAP_CATALOG: binding(blank) });
    assert.equal(raw.status, 503);
  } finally {
    blank.close();
  }

  const noState = seeded({ state: false });
  try {
    const response = await call({ MAP_CATALOG: noState.db });
    assert.equal(response.status, 503);
  } finally {
    noState.sql.close();
  }

  const wrongRecord = seeded();
  try {
    wrongRecord.sql.prepare('UPDATE map_catalog_state SET record_id=?').run(999);
    const response = await call({ MAP_CATALOG: wrongRecord.db });
    assert.equal(response.status, 503);
  } finally {
    wrongRecord.sql.close();
  }

  const broken = await call({
    MAP_CATALOG: { prepare() { throw new Error('D1 unavailable'); } },
  });
  assert.equal(broken.status, 503);
});

test('bad queries and unsupported methods are rejected', async () => {
  const { sql, db } = seeded();
  try {
    const env = { MAP_CATALOG: db };
    const badQueries = [
      '?year=1948',
      '?year=2027',
      '?year=199',
      '?year=abcd',
      '?year=2000&year=2001',
      '?year=',
      '?level=city',
      '?level=county&level=province',
      '?level=',
      '?year=2000&foo=1',
      '?year=2000&level=province&year=2001',
    ];
    for (const query of badQueries) {
      const response = await call(env, `/api/map-catalog${query}`);
      assert.equal(response.status, 400, query);
      assert.equal(typeof response.data.error, 'string', query);
    }

    const post = await call(env, '/api/map-catalog', { method: 'POST' });
    assert.equal(post.status, 405);
    assert.equal(post.headers.get('allow'), 'GET, HEAD');

    const wrongPath = await call(env, '/api/map-catalog/extra');
    assert.equal(wrongPath.status, 404);
  } finally {
    sql.close();
  }
});

test('GET returns published catalog envelope and ordered layers', async () => {
  const { sql, db } = seeded();
  try {
    const response = await call({ MAP_CATALOG: db });
    assert.equal(response.status, 200);
    assert.equal(response.headers.get('content-type'), 'application/json; charset=utf-8');
    assert.equal(response.headers.get('cache-control'), 'no-store');
    assert.equal(response.headers.get('x-content-type-options'), 'nosniff');
    assert.deepEqual(Object.keys(response.data).sort(),
      ['doi', 'layers', 'record_id', 'schema', 'source_sha256']);
    assert.equal(response.data.schema, 'ctamap.map-catalog.v1');
    assert.equal(response.data.record_id, 22179207);
    assert.equal(response.data.doi, DOI);
    assert.equal(response.data.source_sha256, SOURCE_SHA);
    assert.deepEqual(response.data.layers, LAYERS);
    for (const layer of response.data.layers) {
      assert.deepEqual(Object.keys(layer).sort(),
        ['bytes', 'filename', 'format', 'level', 'record_md5', 'url', 'year']);
    }
  } finally {
    sql.close();
  }
});

test('year/level filters work and years without rows are valid empty hits', async () => {
  const { sql, db } = seeded();
  try {
    const env = { MAP_CATALOG: db };

    const y2000 = await call(env, '/api/map-catalog?year=2000');
    assert.equal(y2000.status, 200);
    assert.deepEqual(y2000.data.layers, LAYERS.filter((row) => row.year === 2000));

    const pref = await call(env, '/api/map-catalog?level=prefecture');
    assert.equal(pref.status, 200);
    assert.deepEqual(pref.data.layers, LAYERS.filter((row) => row.level === 'prefecture'));

    const county2000 = await call(env, '/api/map-catalog?year=2000&level=county');
    assert.equal(county2000.status, 200);
    assert.deepEqual(county2000.data.layers,
      LAYERS.filter((row) => row.year === 2000 && row.level === 'county'));

    const emptyEarly = await call(env, '/api/map-catalog?year=1955');
    assert.equal(emptyEarly.status, 200);
    assert.deepEqual(emptyEarly.data.layers, []);
    assert.equal(emptyEarly.data.record_id, 22179207);
    assert.equal(emptyEarly.data.doi, DOI);

    const emptyCombo = await call(env, '/api/map-catalog?year=1949&level=province');
    assert.equal(emptyCombo.status, 200);
    assert.deepEqual(emptyCombo.data.layers, []);
  } finally {
    sql.close();
  }
});

test('HEAD mirrors GET status and headers with an empty body', async () => {
  const { sql, db } = seeded();
  try {
    const env = { MAP_CATALOG: db };
    const get = await call(env);
    const head = await call(env, '/api/map-catalog', { method: 'HEAD' });
    assert.equal(head.status, 200);
    assert.equal(head.text, '');
    assert.equal(head.headers.get('content-type'), get.headers.get('content-type'));
    assert.equal(head.headers.get('content-length'), String(new TextEncoder().encode(get.text).byteLength));

    const headBad = await call(env, '/api/map-catalog?year=1900', { method: 'HEAD' });
    assert.equal(headBad.status, 400);
    assert.equal(headBad.text, '');
  } finally {
    sql.close();
  }
});

test('public read ignores identity headers and sets no identity response headers', async () => {
  const { sql, db } = seeded();
  try {
    const env = { MAP_CATALOG: db };
    const anonymous = await call(env);
    const identity = new Headers();
    identity.set('Coo' + 'kie', ['ctamap', 'session=' + 'a'.repeat(43)].join('_'));
    identity.set('Authorization', 'Bearer ignored');
    const withIdentity = await call(env, '/api/map-catalog', { headers: identity });
    assert.equal(withIdentity.status, 200);
    assert.deepEqual(withIdentity.data, anonymous.data);
    assert.equal(withIdentity.headers.get('set-cookie'), null);
    assert.equal(anonymous.headers.get('set-cookie'), null);
  } finally {
    sql.close();
  }
});

test('state source_sha256 must be a 64-hex digest', async () => {
  const badDigests = ['', 'a'.repeat(63), 'a'.repeat(65), 'g'.repeat(64), 'A'.repeat(64), 'not-a-sha'];
  for (const digest of badDigests) {
    const { sql, db } = seeded();
    try {
      sql.prepare('UPDATE map_catalog_state SET source_sha256=?').run(digest);
      const response = await call({ MAP_CATALOG: db });
      assert.equal(response.status, 503, digest);
    } finally {
      sql.close();
    }
  }
});

test('bad layer URLs, digests or row fields return 503', async () => {
  const mutations = [
    "UPDATE map_published_layers SET url='https://example.test/ctamap_2000_province.gpkg' WHERE year=2000 AND level='province'",
    "UPDATE map_published_layers SET url='https://zenodo.org/api/records/99999999/files/ctamap_2000_province.gpkg/content' WHERE year=2000 AND level='province'",
    "UPDATE map_published_layers SET url='https://zenodo.org/api/records/22179207/files/other.gpkg/content' WHERE year=2000 AND level='province'",
    "UPDATE map_published_layers SET url='http://zenodo.org/api/records/22179207/files/ctamap_2000_province.gpkg/content' WHERE year=2000 AND level='province'",
    "UPDATE map_published_layers SET filename='../ctamap_2000_province.gpkg' WHERE year=2000 AND level='province'",
    "UPDATE map_published_layers SET filename='%2e%2e', url='https://zenodo.org/api/records/22179207/files/%2e%2e/content' WHERE year=2000 AND level='province'",
    "UPDATE map_published_layers SET filename='a%2fb.gpkg', url='https://zenodo.org/api/records/22179207/files/a%2fb.gpkg/content' WHERE year=2000 AND level='province'",
    "UPDATE map_published_layers SET filename='%2e%2e%2f%2e%2e', url='https://zenodo.org/api/records/22179207/files/%2e%2e%2f%2e%2e/content' WHERE year=2000 AND level='province'",
    "UPDATE map_published_layers SET format='geojson' WHERE year=2000 AND level='province'",
    "UPDATE map_published_layers SET bytes=-1 WHERE year=2000 AND level='province'",
    "UPDATE map_published_layers SET bytes=0 WHERE year=2000 AND level='province'",
    "UPDATE map_published_layers SET bytes=9007199254740992 WHERE year=2000 AND level='province'",
    "UPDATE map_published_layers SET record_md5='abc' WHERE year=2000 AND level='province'",
    "UPDATE map_published_layers SET record_md5='AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA' WHERE year=2000 AND level='province'",
    "UPDATE map_published_layers SET level='city' WHERE year=2000 AND level='province'",
    "UPDATE map_published_layers SET year=1948 WHERE year=2000 AND level='province'",
  ];
  for (const mutation of mutations) {
    const { sql, db } = seeded();
    try {
      sql.exec(mutation);
      const response = await call({ MAP_CATALOG: db });
      assert.equal(response.status, 503, mutation);
    } finally {
      sql.close();
    }
  }
});

test('percent-encoded filename traversal segments are rejected', async () => {
  const probes = [
    ['%2e%2e', 'https://zenodo.org/api/records/22179207/files/%2e%2e/content'],
    ['%2e%2e%2f%2e%2e', 'https://zenodo.org/api/records/22179207/files/%2e%2e%2f%2e%2e/content'],
    ['a%2fb.gpkg', 'https://zenodo.org/api/records/22179207/files/a%2fb.gpkg/content'],
  ];
  for (const [filename, url] of probes) {
    const { sql, db } = seeded();
    try {
      sql.prepare("UPDATE map_published_layers SET filename=?, url=? WHERE year=2000 AND level='province'")
        .run(filename, url);
      const response = await call({ MAP_CATALOG: db });
      assert.equal(response.status, 503, filename);
    } finally {
      sql.close();
    }
  }
});

test('bytes must be a positive safe integer', async () => {
  const maxSafe = seeded();
  try {
    maxSafe.sql.prepare("UPDATE map_published_layers SET bytes=? WHERE year=2000 AND level='province'")
      .run(9007199254740991);
    assert.equal((await call({ MAP_CATALOG: maxSafe.db })).status, 200);
  } finally {
    maxSafe.sql.close();
  }

  for (const bytes of [0, -1, 9007199254740992]) {
    const { sql, db } = seeded();
    try {
      sql.prepare("UPDATE map_published_layers SET bytes=? WHERE year=2000 AND level='province'")
        .run(bytes);
      const response = await call({ MAP_CATALOG: db });
      assert.equal(response.status, 503, String(bytes));
    } finally {
      sql.close();
    }
  }
});

test('partially null joined layer row is rejected as corrupt', async () => {
  const row = {
    state_record_id: 22179207,
    state_source_sha256: SOURCE_SHA,
    layer_year: 2000,
    layer_level: 'province',
    layer_format: 'gpkg',
    layer_filename: 'ctamap_2000_province.gpkg',
    layer_url: null,
    layer_bytes: 11177984,
    layer_record_md5: 'a2944516a031c8a82fa875c0acfd0c2d',
  };
  const db = {
    prepare() {
      return {
        bind() {
          return { async all() { return { results: [row] }; } };
        },
      };
    },
  };
  const response = await call({ MAP_CATALOG: db });
  assert.equal(response.status, 503);
});

test('source pin and layer rows use one D1 read snapshot, including empty years', async () => {
  const { sql, db } = seeded();
  try {
    for (const path of ['/api/map-catalog', '/api/map-catalog?year=1955']) {
      let prepares = 0;
      let queries = 0;
      const spy = {
        prepare(query) {
          prepares += 1;
          queries += 1;
          const statement = db.prepare(query);
          return {
            bind(...params) {
              return statement.bind(...params);
            },
          };
        },
      };
      const response = await call({ MAP_CATALOG: spy }, path);
      assert.equal(response.status, 200, path);
      assert.equal(prepares, 1, path);
      assert.equal(queries, 1, path);
      if (path.includes('1955')) assert.deepEqual(response.data.layers, []);
    }
  } finally {
    sql.close();
  }
});
