import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  PUBLIC_ERRORS as SERVER_ERRORS, INTERNAL_ERROR_CODE_MAP,
  publicCodeForStatus as serverCodeForStatus, publicCodeFor as serverCodeFor,
  sanitizePublicMessage as serverSanitize,
} from '../cloud/public-errors.mjs';
import {
  PUBLIC_ERRORS as CLIENT_ERRORS, publicCodeForStatus, publicCodeFor,
  publicErrorInfo, publicErrorMessage, publicErrorFromPayload, sanitizePublicMessage,
} from '../src/publicErrors.js';

test('browser mirror has identical codes, prompts, retryable flags and aliases', () => {
  assert.deepEqual(Object.keys(CLIENT_ERRORS).sort(), Object.keys(SERVER_ERRORS).sort());
  for (const code of Object.keys(SERVER_ERRORS)) {
    assert.equal(CLIENT_ERRORS[code].message, SERVER_ERRORS[code].message, code);
    assert.equal(CLIENT_ERRORS[code].retryable, SERVER_ERRORS[code].retryable, code);
  }
  for (const [internal, mapped] of Object.entries(INTERNAL_ERROR_CODE_MAP)) {
    assert.equal(publicCodeFor(internal, 200), mapped, internal);
    assert.equal(serverCodeFor(internal, 200), mapped, internal);
  }
  for (const status of [400, 422, 401, 403, 404, 405, 409, 413, 414, 415, 416, 429, 500, 503, 599, 418]) {
    assert.equal(publicCodeForStatus(status), serverCodeForStatus(status), String(status));
  }
});

test('browser helpers map payload codes and sanitize raw text', () => {
  assert.deepEqual(publicErrorInfo('index_pin_mismatch', 503), {
    code: 'corrupt',
    message: SERVER_ERRORS.corrupt.message,
    retryable: true,
  });
  assert.equal(publicErrorMessage('not_found', 404), SERVER_ERRORS.not_found.message);
  assert.equal(publicErrorMessage('unknown', 0, 'fallback'), 'fallback');
  assert.equal(publicErrorMessage('unknown', 404), SERVER_ERRORS.not_found.message);

  const mapped = publicErrorFromPayload({
    error: '内部错误 NATIVE_FEATURES_PHASE_ROOT_SHA256 ' + 'a'.repeat(64),
    code: 'corrupt',
  }, 503, 'fallback');
  assert.deepEqual(mapped, {
    code: 'corrupt',
    message: SERVER_ERRORS.corrupt.message,
    retryable: true,
  });
  assert.equal(JSON.stringify(mapped).includes('NATIVE_FEATURES'), false);

  // Internal server codes must resolve through CODE_ALIASES before fallback.
  const aliasMapped = publicErrorFromPayload(
    { error: 'internal', code: 'index_pin_mismatch' }, 503, 'fallback');
  assert.deepEqual(aliasMapped, {
    code: 'corrupt',
    message: SERVER_ERRORS.corrupt.message,
    retryable: true,
  });
  const aliasConflict = publicErrorFromPayload({ code: 'stale_base_version' }, 400, 'fallback');
  assert.deepEqual(aliasConflict, {
    code: 'conflict',
    message: SERVER_ERRORS.conflict.message,
    retryable: true,
  });

  const fallback = publicErrorFromPayload({ error: 'ignored' }, 0,
    '请求失败 ' + 'f'.repeat(64));
  assert.equal(fallback.code, '');
  assert.equal(fallback.message.includes('[已隐藏]'), true);
  assert.equal(fallback.message.includes('f'.repeat(64)), false);
  assert.equal(fallback.retryable, true);

  const samples = [
    String.fromCharCode(0) + '  a' + String.fromCharCode(9) + 'b' + String.fromCharCode(10) + 'c  ',
    '配置 NATIVE_FEATURES_PHASE_ROOT_SHA256 无效',
    'pin ' + 'b'.repeat(64) + ' mismatch',
    'SELECT * FROM topology_features WHERE year=2026',
    'rev:3 d2.r4 review_watermark',
    'year 必须是 1949 至 2026 的四位年份',
    '   ',
    'x'.repeat(400),
  ];
  for (const sample of samples) {
    assert.equal(sanitizePublicMessage(sample, 'fallback'), serverSanitize(sample, 'fallback'), sample.slice(0, 40));
  }
});
