import { test } from 'node:test';
import assert from 'node:assert/strict';
import { handleMapCatalog } from './map-catalog.mjs';
import { PUBLIC_ERRORS } from './public-errors.mjs';

const ORIGIN = 'https://example.test';

async function call(path = '/api/map-catalog', { method = 'GET', env = {} } = {}) {
  const response = await handleMapCatalog(new Request(`${ORIGIN}${path}`, { method }), env);
  const text = await response.text();
  let data = null;
  if (text) data = JSON.parse(text);
  return { response, status: response.status, data };
}

test('map catalog errors use fixed public code/message without touching storage', async () => {
  const bad = await call('/api/map-catalog?year=1948');
  assert.equal(bad.status, 400);
  assert.deepEqual(bad.data, {
    error: PUBLIC_ERRORS.invalid_request.message,
    code: 'invalid_request',
    retryable: false,
  });

  const wrongPath = await call('/api/map-catalog/extra');
  assert.equal(wrongPath.status, 404);
  assert.equal(wrongPath.data.code, 'not_found');
  assert.equal(wrongPath.data.error, PUBLIC_ERRORS.not_found.message);
  assert.equal(wrongPath.data.retryable, false);

  const post = await call('/api/map-catalog', { method: 'POST' });
  assert.equal(post.status, 405);
  assert.equal(post.response.headers.get('allow'), 'GET, HEAD');
  assert.equal(post.data.code, 'method_not_allowed');
  assert.equal(post.data.error, PUBLIC_ERRORS.method_not_allowed.message);
  assert.equal(post.data.retryable, false);
});

test('map catalog unavailable and corrupt bindings map to stable 503s', async () => {
  const missing = await call('/api/map-catalog');
  assert.equal(missing.status, 503);
  assert.deepEqual(missing.data, {
    error: PUBLIC_ERRORS.unavailable.message,
    code: 'unavailable',
    retryable: true,
  });

  const emptyDb = {
    prepare() {
      return {
        bind() {
          return { async all() { return { results: [] }; } };
        },
      };
    },
  };
  const uninitialized = await call('/api/map-catalog', { env: { MAP_CATALOG: emptyDb } });
  assert.equal(uninitialized.status, 503);
  assert.equal(uninitialized.data.code, 'corrupt');
  assert.equal(uninitialized.data.error, PUBLIC_ERRORS.corrupt.message);
  assert.equal(uninitialized.data.retryable, true);
});
