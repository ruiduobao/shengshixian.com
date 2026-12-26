import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  PUBLIC_ERRORS, INTERNAL_ERROR_CODE_MAP, publicCodeForStatus, publicCodeFor,
  publicErrorInfo, publicErrorPayload, publicErrorForStatus, sanitizePublicMessage,
  default as publicErrorsDefault,
} from './public-errors.mjs';

const SORTED_CODES = [
  'conflict', 'corrupt', 'forbidden', 'history_index_unavailable', 'invalid_request',
  'method_not_allowed', 'not_built', 'not_found', 'partial_coverage_nationwide_unavailable',
  'range_not_satisfiable', 'rate_limited', 'too_large', 'unauthenticated', 'unavailable',
  'unsupported_media_type', 'uri_too_long',
];

test('PUBLIC_ERRORS is a frozen, complete fixed-message contract', () => {
  assert.deepEqual(Object.keys(PUBLIC_ERRORS).sort(), SORTED_CODES);
  assert.equal(Object.isFrozen(PUBLIC_ERRORS), true);
  assert.equal(Object.isFrozen(INTERNAL_ERROR_CODE_MAP), true);
  for (const [code, entry] of Object.entries(PUBLIC_ERRORS)) {
    assert.equal(Object.isFrozen(entry), true, code);
    assert.ok(Number.isInteger(entry.status) && entry.status >= 400 && entry.status <= 599, code);
    assert.equal(typeof entry.message, 'string', code);
    assert.ok(entry.message.length > 0 && entry.message.length <= 100, code);
    assert.doesNotMatch(entry.message, /[A-Za-z0-9_]{16,}|SELECT|INSERT|UPDATE|DELETE|PRAGMA|rev:/i, code);
    assert.equal(typeof entry.retryable, 'boolean', code);
  }
  for (const entry of Object.values(INTERNAL_ERROR_CODE_MAP)) {
    assert.ok(Object.hasOwn(PUBLIC_ERRORS, entry), entry);
  }
});

test('fixed public prompts and statuses match the recovered contract', () => {
  assert.equal(PUBLIC_ERRORS.invalid_request.message, '请求参数无效，请检查输入后重试。');
  assert.equal(PUBLIC_ERRORS.unauthenticated.message, '当前操作需要管理员或审核权限。');
  assert.equal(PUBLIC_ERRORS.forbidden.message, '无权读取该数据。');
  assert.equal(PUBLIC_ERRORS.not_found.message, '未找到对应接口或数据，请检查年份、层级或地址后重试。');
  assert.equal(PUBLIC_ERRORS.not_built.message, '相关数据尚未构建，请稍后重试。');
  assert.equal(PUBLIC_ERRORS.method_not_allowed.message, '不支持当前请求方法，请按接口说明重试。');
  assert.equal(PUBLIC_ERRORS.conflict.message, '数据状态已变化，请刷新后重试。');
  assert.equal(PUBLIC_ERRORS.partial_coverage_nationwide_unavailable.message,
    '局部覆盖（全国不可用）：当前数据仅覆盖有限范围，请选择具体省份后重试。');
  assert.equal(PUBLIC_ERRORS.too_large.status, 413);
  assert.equal(PUBLIC_ERRORS.uri_too_long.status, 414);
  assert.equal(PUBLIC_ERRORS.unsupported_media_type.status, 415);
  assert.equal(PUBLIC_ERRORS.range_not_satisfiable.status, 416);
  assert.equal(PUBLIC_ERRORS.rate_limited.status, 429);
  assert.equal(PUBLIC_ERRORS.unavailable.status, 503);
  assert.equal(PUBLIC_ERRORS.corrupt.status, 503);
  assert.equal(PUBLIC_ERRORS.history_index_unavailable.status, 503);
  assert.equal(PUBLIC_ERRORS.not_found.retryable, false);
  assert.equal(PUBLIC_ERRORS.not_built.retryable, true);
  assert.equal(PUBLIC_ERRORS.conflict.retryable, true);
  assert.equal(PUBLIC_ERRORS.rate_limited.retryable, true);
});

test('internal codes collapse to the stable public set without leaking details', () => {
  assert.equal(publicCodeFor('review_conflict', 409), 'conflict');
  assert.equal(publicCodeFor('stale_base_version', 409), 'conflict');
  assert.equal(publicCodeFor('unauthorized', 401), 'unauthenticated');
  assert.equal(publicCodeFor('incomplete', 503), 'corrupt');
  assert.equal(publicCodeFor('index_pin_mismatch', 503), 'corrupt');
  assert.equal(publicCodeFor('index_missing', 503), 'unavailable');
  assert.equal(publicCodeFor('phase_root_unconfigured', 503), 'unavailable');
  assert.equal(publicCodeFor('phase_root_missing', 503), 'unavailable');
  assert.equal(publicCodeFor('overlay_manifest_missing', 503), 'corrupt');
  assert.equal(publicCodeFor('history_index_unavailable', 0), 'history_index_unavailable');
  assert.equal(publicCodeFor('not_in_table', 404), 'not_found');
  assert.equal(publicCodeForStatus(400), 'invalid_request');
  assert.equal(publicCodeForStatus(422), 'invalid_request');
  assert.equal(publicCodeForStatus(401), 'unauthenticated');
  assert.equal(publicCodeForStatus(403), 'forbidden');
  assert.equal(publicCodeForStatus(404), 'not_found');
  assert.equal(publicCodeForStatus(405), 'method_not_allowed');
  assert.equal(publicCodeForStatus(409), 'conflict');
  assert.equal(publicCodeForStatus(413), 'too_large');
  assert.equal(publicCodeForStatus(414), 'uri_too_long');
  assert.equal(publicCodeForStatus(415), 'unsupported_media_type');
  assert.equal(publicCodeForStatus(416), 'range_not_satisfiable');
  assert.equal(publicCodeForStatus(429), 'rate_limited');
  assert.equal(publicCodeForStatus(500), 'unavailable');
  assert.equal(publicCodeForStatus(503), 'unavailable');
  assert.equal(publicCodeForStatus(0), 'invalid_request');
});

test('publicErrorInfo / publicErrorPayload keep HTTP status and fixed fields', () => {
  const info = publicErrorInfo('review_conflict', 409);
  assert.deepEqual(info, {
    status: 409,
    code: 'conflict',
    error: '数据状态已变化，请刷新后重试。',
    retryable: true,
  });
  assert.equal(Object.isFrozen(info), true);
  assert.equal(publicErrorInfo('not_found', 0).status, 404);
  assert.equal(publicErrorInfo('not_found', 200).status, 404);
  assert.equal(publicErrorInfo('not_found', 404).status, 404);

  const payload = publicErrorPayload('index_pin_mismatch', 503, {
    precision: 'native', error: 'raw secret', code: 'fake_code', retryable: false,
  });
  assert.deepEqual(payload, {
    precision: 'native',
    error: '数据校验暂时失败，请稍后重试。',
    code: 'corrupt',
    retryable: true,
  });

  const fallbackPayload = publicErrorPayload('unknown_internal', 418, { ok: false });
  assert.equal(fallbackPayload.ok, false);
  assert.equal(fallbackPayload.code, 'invalid_request');
  assert.equal(fallbackPayload.retryable, false);

  const byStatus = publicErrorForStatus(429, { scope: 'x' });
  assert.equal(byStatus.scope, 'x');
  assert.equal(byStatus.code, 'rate_limited');
  assert.equal(byStatus.error, '操作过于频繁，请稍后再试。');
  assert.equal(byStatus.retryable, true);
  assert.equal(publicErrorsDefault.publicErrorPayload, publicErrorPayload);
});

test('sanitizePublicMessage strips controls and redacts internal material', () => {
  const NUL = String.fromCharCode(0);
  const TAB = String.fromCharCode(9);
  const LF = String.fromCharCode(10);
  assert.equal(sanitizePublicMessage(NUL + '  a' + TAB + 'b' + LF + 'c  '), 'a b c');
  assert.equal(sanitizePublicMessage('  配置 NATIVE_FEATURES_PHASE_ROOT_SHA256 与 ADMIN_PUBLISH_TOKEN 缺失  '),
    '配置 [已隐藏] 与 [已隐藏] 缺失');
  assert.equal(sanitizePublicMessage('root ' + 'a'.repeat(64) + ' mismatch'), 'root [已隐藏] mismatch');
  assert.equal(sanitizePublicMessage('表 topology_features 与 map_published_layers'),
    '表 [已隐藏] 与 [已隐藏]');
  assert.equal(sanitizePublicMessage('SELECT * FROM topology_features WHERE x=1'), '[已隐藏]');
  const review = sanitizePublicMessage('rev:12 d1.r2 review watermark');
  assert.equal(review.includes('rev:12'), false);
  assert.equal(review.includes('d1.r2'), false);
  assert.equal(review.includes('review watermark'), false);
  assert.ok(review.includes('[已隐藏]'));

  assert.equal(sanitizePublicMessage('year 必须是 1949 至 2026 的四位年份'),
    'year 必须是 1949 至 2026 的四位年份');
  assert.equal(sanitizePublicMessage('请稍后重试'), '请稍后重试');
  assert.equal(sanitizePublicMessage('   ', 'fallback'), 'fallback');
  assert.equal(sanitizePublicMessage(NUL + TAB + LF, 'fallback'), 'fallback');
  assert.equal(sanitizePublicMessage(null, 'fallback'), 'fallback');
  assert.equal(sanitizePublicMessage(undefined, 'fallback'), 'fallback');
  assert.equal(sanitizePublicMessage(123, 'fallback'), 'fallback');
  assert.equal(sanitizePublicMessage('x'.repeat(400)).length, 300);
  assert.equal(sanitizePublicMessage('x'.repeat(400)), 'x'.repeat(300));
});
