/*
 * Lightweight legacy-compatible immutable revision contract regressions.
 * Covers opaque 64-hex revisions and legacy pinned `.rev:<n>` cache entries.
 * Run: node --test qa/test_legacy_pins_contract.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { IMMUTABLE_FULLSCOPE_INTERNALS } from '../src/atlas/immutable-fullscope-cache.js';

const { SCHEMA, validRevision, readCached } = IMMUTABLE_FULLSCOPE_INTERNALS;
const ROOT = 'a'.repeat(64);
const ROOT2 = 'b'.repeat(64);
const OPAQUE = `${ROOT}.${'c'.repeat(64)}`;
const LEGACY = `${ROOT}.${'c'.repeat(64)}.${'d'.repeat(64)}.${'e'.repeat(64)}.1999.province.all.rev:0`;

test('immutable revision: accepts opaque digest and legacy pinned forms for the same root only', () => {
  assert.equal(validRevision(OPAQUE, ROOT), true);
  assert.equal(validRevision(LEGACY, ROOT), true);
  assert.equal(validRevision(OPAQUE, ROOT2), false);
  assert.equal(validRevision(LEGACY, ROOT2), false);
  assert.equal(validRevision(`${ROOT}.${'c'.repeat(63)}`, ROOT), false);
  assert.equal(validRevision(`${ROOT}.${'c'.repeat(64)}0`, ROOT), false);
  assert.equal(validRevision(`${ROOT}.rev:0`, ROOT), true, 'legacy bare .rev:N remains accepted');
  assert.equal(validRevision(`${ROOT}.${'c'.repeat(64)}.rev:`, ROOT), false);
  assert.equal(validRevision(null, ROOT), false);
});

test('immutable revision: cached bodies without internal pins stay readable for opaque and legacy entries', async () => {
  for (const revision of [OPAQUE, LEGACY]) {
    const entry = new Response(JSON.stringify({
      type: 'FeatureCollection', precision: 'native', rootVersion: ROOT,
      features: [], catalogueOnlyIds: [],
    }), {
      status: 200,
      headers: {
        'Content-Type': 'application/json; charset=utf-8',
        'X-CTAmap-Cached-Schema': SCHEMA,
        'X-CTAmap-Cached-Root-Version': ROOT,
        'X-CTAmap-Cached-Revision': revision,
      },
    });
    const cache = { match: async () => entry };
    const hit = await readCached(cache, 'https://example.test/cache', ROOT);
    assert.ok(hit);
    assert.equal(hit.revision, revision);
    assert.equal(hit.text.includes('rootIndexSha256'), false);
    assert.equal(await readCached(cache, 'https://example.test/cache', ROOT2), null);
  }
});
