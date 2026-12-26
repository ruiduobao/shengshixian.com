/*
 * Static data contract for the refactor's generated public data:
 *
 *   public/home/map/index.json + per-year province map JSON
 *   public/overview/{year}/{level}.json  (schema ctamap.overview.v1)
 *
 * These files are produced by data agents (D) and are NOT committed as
 * sources; they may be absent while the refactor is in flight.  Every check
 * here is existence-gated: a missing artifact is reported as SKIP with an
 * actionable reason instead of a false failure.  Set
 * ``CTAMAP_QA_STRICT_ARTIFACTS=1`` (the analogue of the e2e
 * ``--strict-artifacts`` flag) to turn any missing/invalid artifact into a
 * hard failure so the post-integration run catches incomplete data.
 *
 * No network/browser; run: node --test qa/test_public_static_data_contract.mjs
 *
 * Memory note: per-year files are parsed one at a time and never retained,
 * so peak usage stays far below the single-agent memory budget.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..');
// ``CTAMAP_QA_PUBLIC_DIR`` lets QA self-verify these assertions against a
// synthetic fixture tree (this only swaps the *root* directory; it never relaxes
// any schema check).  Defaults to the real public/ tree.
const PUBLIC_DIR = process.env.CTAMAP_QA_PUBLIC_DIR
  ? path.resolve(process.env.CTAMAP_QA_PUBLIC_DIR)
  : path.join(ROOT, 'public');
const STRICT = process.env.CTAMAP_QA_STRICT_ARTIFACTS === '1'
  || process.env.CTAMAP_QA_STRICT_ARTIFACTS === 'true';

const YEAR_MIN = 1949;
const YEAR_MAX = 2026;
const ALL_YEARS = Array.from({ length: YEAR_MAX - YEAR_MIN + 1 }, (_, i) => YEAR_MIN + i);
const SAMPLE_YEARS = [1949, 1999, 2026];
const OVERVIEW_SCHEMA = 'ctamap.overview.v1';
const OVERVIEW_LEVELS = ['province', 'prefecture', 'county'];

function gate(t, ok, reason) {
  // Returns true when the artifact is present; otherwise SKIPs (or fails under
  // strict mode) and returns false so the caller early-returns.
  if (ok) return true;
  if (STRICT) throw new Error(`STRICT: missing artifact - ${reason}`);
  t.skip(reason);
  return false;
}

function readJson(filePath) {
  const text = fs.readFileSync(filePath, 'utf8');
  return JSON.parse(text);
}

function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

// Accept either a top-level field or one nested under feature.properties.
function featureField(feature, name) {
  if (!isPlainObject(feature)) return undefined;
  if (Object.prototype.hasOwnProperty.call(feature, name)) return feature[name];
  if (isPlainObject(feature.properties) && Object.prototype.hasOwnProperty.call(feature.properties, name)) {
    return feature.properties[name];
  }
  return undefined;
}

test('public/home/map: index.json lists all 78 years with projection + counts', (t) => {
  const indexPath = path.join(PUBLIC_DIR, 'home', 'map', 'index.json');
  if (!gate(t, fs.existsSync(indexPath), `public/home/map/index.json missing (gitignored generated asset; run tools/home/build_home_map.py)`)) return;

  const index = readJson(indexPath);
  assert.equal(typeof index.schema, 'string', 'index.json schema must be a string');
  assert.equal(index.schema, 'ctamap-home-map/1', `unexpected home-map schema: ${JSON.stringify(index.schema)}`);

  assert.ok(isPlainObject(index.projection), 'index.json projection must be an object');
  assert.deepEqual(index.projection.viewBox?.[0], 0, 'projection.viewBox[0] must be 0');
  assert.deepEqual(index.projection.viewBox?.[1], 0, 'projection.viewBox[1] must be 0');
  assert.ok(Number.isFinite(index.projection.viewBox?.[2]) && index.projection.viewBox[2] > 0,
    'projection.viewBox width must be positive');

  assert.ok(Array.isArray(index.years), 'index.json years must be an array');
  const listed = index.years.map((row) => Number(row?.year));
  assert.deepEqual(listed, ALL_YEARS, `index.json must list every year ${YEAR_MIN}..${YEAR_MAX} exactly once`);
  for (const row of index.years) {
    assert.ok(Number.isInteger(row?.provinceCount) && row.provinceCount >= 0,
      `year ${row?.year} provinceCount must be a non-negative integer`);
  }

  assert.ok(isPlainObject(index.countyCounts), 'index.json countyCounts must be an object');
});

test('public/home/map: sampled year files exist, parse, and follow the projection schema', (t) => {
  let checked = 0;
  for (const year of SAMPLE_YEARS) {
    const filePath = path.join(PUBLIC_DIR, 'home', 'map', `${year}.json`);
    if (!fs.existsSync(filePath)) {
      if (STRICT) throw new Error(`STRICT: public/home/map/${year}.json missing (sampled year from the 78-year set)`);
      t.diagnostic(`public/home/map/${year}.json absent (sampled year not generated yet)`);
      continue;
    }

    const doc = readJson(filePath);
    assert.equal(Number(doc.year), year, `${year}.json year mismatch: ${doc.year}`);
    assert.ok(typeof doc.outline === 'string' && doc.outline.length > 0,
      `${year}.json must include a non-empty national outline path`);
    assert.ok(Array.isArray(doc.provinces) && doc.provinces.length > 0,
      `${year}.json provinces must be a non-empty array`);

    for (const province of doc.provinces) {
      assert.ok(typeof province.code === 'string' && province.code.length === 6,
        `${year}.json province code must be a 6-digit string, got ${province.code}`);
      assert.ok(typeof province.name === 'string' && province.name.trim().length > 0,
        `${year}.json province name missing for ${province.code}`);
      assert.ok(typeof province.path === 'string' && province.path.length > 0,
        `${year}.json province path missing for ${province.code}`);
      // Generated map payload must not leak raw catalog properties/source paths.
      assert.ok(!Object.prototype.hasOwnProperty.call(province, 'properties'),
        `${year}.json must not leak raw catalog "properties"`);
    }
    checked += 1;
  }
  if (checked === 0) {
    t.skip('no public/home/map sampled year files generated yet');
    return;
  }
  assert.ok(checked > 0, 'at least one sampled home-map year must parse');
});

test('public/overview: province layer covers all 78 years (sampled files match ctamap.overview.v1)', (t) => {
  const overviewDir = path.join(PUBLIC_DIR, 'overview');
  if (!gate(t, fs.existsSync(overviewDir), 'public/overview/ missing (generated overview payloads from data agent D)')) return;

  // Full 78-year coverage is only meaningful for the province layer.
  const missing = [];
  for (const year of ALL_YEARS) {
    if (!fs.existsSync(path.join(overviewDir, String(year), 'province.json'))) missing.push(year);
  }
  if (missing.length === ALL_YEARS.length) {
    if (STRICT) throw new Error('STRICT: overview province layer not generated at all');
    t.skip('overview province layer not generated yet');
    return;
  }
  if (missing.length) {
    const reason = `overview province coverage gap (${missing.length} year(s)): ${missing.join(', ')}`;
    if (STRICT) throw new Error(`STRICT: ${reason}`);
    // Make the gap visible without failing the suite while data is in flight.
    t.diagnostic(reason);
  }

  for (const year of SAMPLE_YEARS) {
    const filePath = path.join(overviewDir, String(year), 'province.json');
    if (!gate(t, fs.existsSync(filePath), `public/overview/${year}/province.json missing (sampled year)`)) return;

    const doc = readJson(filePath);
    assert.equal(doc.schema, OVERVIEW_SCHEMA, `${year} province schema mismatch: ${doc.schema}`);
    assert.equal(doc.precision, 'overview', `${year} province precision must be "overview"`);
    assert.equal(Number(doc.year), year, `${year} province doc year mismatch: ${doc.year}`);
    assert.equal(doc.level, 'province', `${year} province doc level mismatch: ${doc.level}`);
    assert.ok(Array.isArray(doc.features) && doc.features.length > 0,
      `${year} province features must be a non-empty array`);
    assert.equal(Number(doc.feature_count), doc.features.length,
      `${year} province feature_count (${doc.feature_count}) != features length (${doc.features.length})`);

    for (const feature of doc.features) {
      assert.equal(featureField(feature, 'year'), year, `${year} province feature year mismatch`);
      assert.equal(featureField(feature, 'level'), 'province', `${year} province feature level mismatch`);
      assert.ok(typeof featureField(feature, 'featureId') === 'string' && featureField(feature, 'featureId').length > 0,
        `${year} province feature missing featureId`);
      assert.ok(typeof featureField(feature, 'code') === 'string' && featureField(feature, 'code').length === 6,
        `${year} province feature code must be 6 digits for ${featureField(feature, 'featureId')}`);
      assert.ok(typeof featureField(feature, 'name') === 'string' && featureField(feature, 'name').trim().length > 0,
        `${year} province feature name missing for ${featureField(feature, 'code')}`);
      assert.ok(typeof featureField(feature, 'provinceCode') === 'string' && featureField(feature, 'provinceCode').length === 6,
        `${year} province feature provinceCode must be 6 digits for ${featureField(feature, 'code')}`);
    }
  }
});

test('public/overview: every existing sample year/level file parses as ctamap.overview.v1', (t) => {
  const overviewDir = path.join(PUBLIC_DIR, 'overview');
  if (!gate(t, fs.existsSync(overviewDir), 'public/overview/ missing (pending data generation)')) return;

  let checked = 0;
  for (const year of SAMPLE_YEARS) {
    for (const level of OVERVIEW_LEVELS) {
      const filePath = path.join(overviewDir, String(year), `${level}.json`);
      if (!fs.existsSync(filePath)) {
        if (STRICT) throw new Error(`STRICT: public/overview/${year}/${level}.json missing`);
        t.diagnostic(`overview/${year}/${level}.json absent (level may be generated later)`);
        continue;
      }
      const doc = readJson(filePath);
      assert.equal(doc.schema, OVERVIEW_SCHEMA, `${year}/${level} schema mismatch: ${doc.schema}`);
      assert.equal(doc.precision, 'overview', `${year}/${level} precision must be "overview"`);
      assert.equal(Number(doc.year), year, `${year}/${level} doc year mismatch`);
      assert.equal(doc.level, level, `${year}/${level} doc level mismatch`);
      assert.ok(Array.isArray(doc.features), `${year}/${level} features must be an array`);
      for (const feature of doc.features) {
        assert.equal(featureField(feature, 'year'), year, `${year}/${level} feature year mismatch`);
        assert.equal(featureField(feature, 'level'), level, `${year}/${level} feature level mismatch`);
      }
      checked += 1;
    }
  }
  if (checked === 0) {
    t.skip('no overview year/level files generated yet');
    return;
  }
  assert.ok(checked > 0, 'at least one overview sample file must parse');
});
