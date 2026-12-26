import { test, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createHash, createHmac } from 'node:crypto';
import * as mailModule from './mail-tencent-ses.mjs';
import {
  TENCENT_SES_PROVIDER,
  TENCENT_SES_HOST,
  TENCENT_SES_URL,
  TENCENT_SES_ACTION,
  TENCENT_SES_VERSION,
  TENCENT_SES_SERVICE,
  TENCENT_SES_REGIONS,
  TENCENT_SES_TIMEOUT_MS,
  TENCENT_SES_OTP_SUBJECT,
  TENCENT_SES_NOTICE_SUBJECT,
  tencentSesProviderSelected,
  tencentSesConfigured,
  sendTencentSesOtp,
  sendTencentSesOwnerNotice,
} from './mail-tencent-ses.mjs';

const REAL_FETCH = globalThis.fetch;
const REAL_DATE_NOW = Date.now;
const REAL_ABORT_TIMEOUT = AbortSignal.timeout;
const MODULE_URL = new URL('./mail-tencent-ses.mjs', import.meta.url);
const SYNTHETIC_ID = 'synthetic-secret-id-0001';
const SYNTHETIC_KEY = 'synthetic-secret-key-0001';
const FIXED_TIMESTAMP = 1700000000; // UTC date 2023-11-14, CST calendar date 2023-11-15
const FIXED_OTP_SIGNATURE = '21f39c03ef485b302b93a828b4718f916a0d1ee619a510ffa9cc8e19e03c8f97';
const OTP_EMAIL = 'user@example.test';
const OWNER_EMAIL = 'owner@example.test';
const OTP_CODE = '123456';
const FIXED_OTP_BODY = '{"FromEmailAddress":"CTAmap <noreply@example.test>","Destination":["user@example.test"],"Subject":"CTAmap 登录验证码","TriggerType":1,"Template":{"TemplateID":100091,"TemplateData":"{\\"code\\":\\"123456\\"}"}}';

const BASE_ENV = Object.freeze({
  AUTH_EMAIL_PROVIDER: 'tencent-ses',
  AUTH_EMAIL_FROM: 'CTAmap <noreply@example.test>',
  TENCENT_SES_SECRET_ID: SYNTHETIC_ID,
  TENCENT_SES_SECRET_KEY: SYNTHETIC_KEY,
  TENCENT_SES_REGION: 'ap-guangzhou',
  TENCENT_SES_OTP_TEMPLATE_ID: '100091',
  TENCENT_SES_OWNER_NOTICE_TEMPLATE_ID: '100092',
  OWNER_NOTIFY_EMAIL: OWNER_EMAIL,
  AUTH_ORIGIN: 'https://example.test',
});

beforeEach(() => {
  globalThis.fetch = async () => {
    throw new Error('real network is forbidden in tests');
  };
  Date.now = REAL_DATE_NOW;
  AbortSignal.timeout = REAL_ABORT_TIMEOUT;
});

afterEach(() => {
  globalThis.fetch = REAL_FETCH;
  Date.now = REAL_DATE_NOW;
  AbortSignal.timeout = REAL_ABORT_TIMEOUT;
});

function makeEnv(overrides = {}) {
  return { ...BASE_ENV, ...overrides };
}

function envWithout(key) {
  const env = { ...BASE_ENV };
  delete env[key];
  return env;
}

function expectedResult(overrides = {}) {
  return {
    ok: false,
    provider: 'tencent-ses',
    purpose: 'otp',
    outcome: 'rejected',
    accepted: false,
    deliveryVerified: false,
    httpStatus: 0,
    providerCode: 'InvalidInput',
    rateLimited: false,
    retryable: false,
    messageId: null,
    requestId: null,
    ...overrides,
  };
}

function sha256Hex(value) {
  return createHash('sha256').update(value).digest('hex');
}

function hmac(key, value) {
  return createHmac('sha256', key).update(value).digest();
}

function verifySignedRequest(env, timestamp, body, authHdr, headers) {
  const date = new Date(timestamp * 1000).toISOString().slice(0, 10);
  const scope = `${date}/ses/tc3_request`;
  const prefix = `TC3-HMAC-SHA256 Credential=${env.TENCENT_SES_SECRET_ID}/${scope}, SignedHeaders=content-type;host, Signature=`;
  assert.equal(authHdr.startsWith(prefix), true);
  const signature = authHdr.slice(prefix.length);
  assert.match(signature, /^[0-9a-f]{64}$/);
  const canonicalHeaders = 'content-type:application/json; charset=utf-8\nhost:ses.tencentcloudapi.com\n';
  const canonicalRequest = [
    'POST',
    '/',
    '',
    canonicalHeaders,
    'content-type;host',
    sha256Hex(body),
  ].join('\n');
  const stringToSign = [
    'TC3-HMAC-SHA256',
    String(timestamp),
    scope,
    sha256Hex(canonicalRequest),
  ].join('\n');
  const secretDate = hmac(`TC3${env.TENCENT_SES_SECRET_KEY}`, date);
  const secretService = hmac(secretDate, 'ses');
  const secretSigning = hmac(secretService, 'tc3_request');
  const expected = createHmac('sha256', secretSigning).update(stringToSign).digest('hex');
  assert.equal(signature, expected);
  assert.equal(headers['Content-Type'], 'application/json; charset=utf-8');
  assert.equal(headers['X-TC-Action'], 'SendEmail');
  assert.equal(headers['X-TC-Version'], '2020-10-02');
  assert.equal(headers['X-TC-Timestamp'], String(timestamp));
  assert.equal(headers['X-TC-Region'], env.TENCENT_SES_REGION);
  assert.equal(headers.Authorization, authHdr);
  return { signature, scope, canonicalRequest, stringToSign };
}

function captureFetch(responder) {
  const calls = [];
  const fetchImpl = async (url, options = {}) => {
    calls.push({ url: String(url), options, body: options.body });
    if (responder) return await responder({ url: String(url), options, calls });
    return Response.json({
      Response: {
        RequestId: 'req-synthetic-0001',
        MessageId: 'msg-synthetic-0001',
      },
    });
  };
  return { calls, fetchImpl };
}

async function sendOtpWith(fetchImpl, env, email, code) {
  const previous = globalThis.fetch;
  globalThis.fetch = fetchImpl;
  try {
    return await sendTencentSesOtp(env, email, code);
  } finally {
    globalThis.fetch = previous;
  }
}

async function sendNoticeWith(fetchImpl, env, notice) {
  const previous = globalThis.fetch;
  globalThis.fetch = fetchImpl;
  try {
    return await sendTencentSesOwnerNotice(env, notice);
  } finally {
    globalThis.fetch = previous;
  }
}

function assertNoLeak(result, values) {
  const text = JSON.stringify(result);
  for (const value of values) {
    assert.equal(text.includes(value), false, 'result must not include sensitive or raw values');
  }
}

test('常量与导出保持官方固定目标及公开 provider 契约', () => {
  assert.equal(TENCENT_SES_PROVIDER, 'tencent-ses');
  assert.equal(TENCENT_SES_HOST, 'ses.tencentcloudapi.com');
  assert.equal(TENCENT_SES_URL, 'https://ses.tencentcloudapi.com/');
  assert.equal(TENCENT_SES_ACTION, 'SendEmail');
  assert.equal(TENCENT_SES_VERSION, '2020-10-02');
  assert.equal(TENCENT_SES_SERVICE, 'ses');
  assert.deepEqual([...TENCENT_SES_REGIONS], ['ap-guangzhou', 'ap-hongkong']);
  assert.equal(TENCENT_SES_TIMEOUT_MS, 5000);
  assert.equal(TENCENT_SES_OTP_SUBJECT, 'CTAmap 登录验证码');
  assert.equal(TENCENT_SES_NOTICE_SUBJECT, 'CTAmap 站点通知');
});

test('配置门禁：显式 tencent-ses 与完整字段，分用途拒绝部分或非法配置', () => {
  assert.equal(tencentSesProviderSelected(BASE_ENV), true);
  assert.equal(tencentSesProviderSelected(makeEnv({ AUTH_EMAIL_PROVIDER: ' TENCENT-SES ' })), true);
  assert.equal(tencentSesProviderSelected(makeEnv({ AUTH_EMAIL_PROVIDER: 'resend' })), false);
  assert.equal(tencentSesProviderSelected(makeEnv({ AUTH_EMAIL_PROVIDER: 'cloudflare' })), false);
  assert.equal(tencentSesProviderSelected(envWithout('AUTH_EMAIL_PROVIDER')), false);
  assert.equal(tencentSesProviderSelected(null), false);

  assert.equal(tencentSesConfigured(BASE_ENV), true);
  assert.equal(tencentSesConfigured(BASE_ENV, 'otp'), true);
  assert.equal(tencentSesConfigured(BASE_ENV, 'owner-notice'), true);
  assert.equal(tencentSesConfigured(BASE_ENV, 'other'), false);
  assert.equal(tencentSesConfigured(BASE_ENV, null), false);

  assert.equal(tencentSesConfigured(envWithout('AUTH_EMAIL_PROVIDER'), 'otp'), false);
  for (const key of [
    'AUTH_EMAIL_FROM',
    'TENCENT_SES_SECRET_ID',
    'TENCENT_SES_SECRET_KEY',
    'TENCENT_SES_REGION',
    'TENCENT_SES_OTP_TEMPLATE_ID',
  ]) {
    assert.equal(tencentSesConfigured(envWithout(key), 'otp'), false, `missing ${key}`);
  }
  for (const key of [
    'AUTH_EMAIL_FROM',
    'TENCENT_SES_SECRET_ID',
    'TENCENT_SES_SECRET_KEY',
    'TENCENT_SES_REGION',
    'TENCENT_SES_OWNER_NOTICE_TEMPLATE_ID',
    'OWNER_NOTIFY_EMAIL',
  ]) {
    assert.equal(tencentSesConfigured(envWithout(key), 'owner-notice'), false, `missing ${key}`);
  }
  // Purpose separation: owner notice does not require the OTP template ID.
  assert.equal(tencentSesConfigured(envWithout('TENCENT_SES_OTP_TEMPLATE_ID'), 'owner-notice'), true);
  assert.equal(tencentSesConfigured(envWithout('TENCENT_SES_OWNER_NOTICE_TEMPLATE_ID'), 'otp'), true);

  for (const region of ['ap-shanghai', 'us-east-1', '', 'ap-guangzhou;evil', 'https://evil.example',
    'ap-guangzhou\r\nX-Test: 1']) {
    assert.equal(tencentSesConfigured(makeEnv({ TENCENT_SES_REGION: region })), false, `region ${JSON.stringify(region)}`);
  }
  assert.equal(tencentSesConfigured(makeEnv({ TENCENT_SES_REGION: 'ap-hongkong' })), true);

  for (const id of ['', '0', '-1', 'abc', '1e3', '0001', '1234567890123456', '  ', '100091;']) {
    assert.equal(tencentSesConfigured(makeEnv({ TENCENT_SES_OTP_TEMPLATE_ID: id })), false, `template ${JSON.stringify(id)}`);
  }
  assert.equal(tencentSesConfigured(makeEnv({ TENCENT_SES_OTP_TEMPLATE_ID: 100091 })), true);

  for (const sender of [
    '', 'not-an-email', 'a@b', 'Name <not-an-email>', 'Bad:Name <noreply@example.test>',
    'noreply@example.test\r\nBcc: x@example.test', 'a@example.test, b@example.test',
  ]) {
    assert.equal(tencentSesConfigured(makeEnv({ AUTH_EMAIL_FROM: sender })), false, `sender ${JSON.stringify(sender)}`);
  }
  assert.equal(tencentSesConfigured(makeEnv({ AUTH_EMAIL_FROM: 'noreply@example.test' })), true);
  assert.equal(tencentSesConfigured(makeEnv({ AUTH_EMAIL_FROM: 'CTAmap <noreply@example.test>' })), true);

  assert.equal(tencentSesConfigured(makeEnv({ OWNER_NOTIFY_EMAIL: 'bad' }), 'owner-notice'), false);
  assert.equal(tencentSesConfigured(makeEnv({ OWNER_NOTIFY_EMAIL: '' }), 'owner-notice'), false);

  assert.equal(tencentSesConfigured(makeEnv({
    TENCENT_SES_ALLOWED_RECIPIENTS: `${OTP_EMAIL}, ${OWNER_EMAIL}`,
  })), true);
  assert.equal(tencentSesConfigured(makeEnv({
    TENCENT_SES_ALLOWED_RECIPIENTS: 'not-an-email',
  })), false);
  assert.equal(tencentSesConfigured(makeEnv({
    TENCENT_SES_ALLOWED_RECIPIENTS: `${OTP_EMAIL}\r\n${OWNER_EMAIL}`,
  })), false);
});

test('固定伪数据 TC3 test vector：经 send 捕获 exact 请求签名，无旁路 helper', async () => {
  Date.now = () => FIXED_TIMESTAMP * 1000;
  const { calls, fetchImpl } = captureFetch();
  const result = await sendOtpWith(fetchImpl, BASE_ENV, OTP_EMAIL, OTP_CODE);
  assert.equal(result.ok, true);
  assert.equal(calls.length, 1);
  const call = calls[0];
  assert.equal(call.url, TENCENT_SES_URL);
  assert.equal(call.options.method, 'POST');
  assert.equal(call.options.redirect, 'error');
  assert.ok(call.options.signal instanceof AbortSignal);
  assert.equal(call.body, FIXED_OTP_BODY);
  assert.equal(call.options.headers['X-TC-Action'], 'SendEmail');
  assert.equal(call.options.headers['X-TC-Version'], '2020-10-02');
  assert.equal(call.options.headers['X-TC-Timestamp'], '1700000000');
  assert.equal(call.options.headers['X-TC-Region'], 'ap-guangzhou');
  assert.equal(call.options.headers['Content-Type'], 'application/json; charset=utf-8');
  assert.equal(call.options.headers.Authorization,
    `TC3-HMAC-SHA256 Credential=${SYNTHETIC_ID}/2023-11-14/ses/tc3_request, `
    + `SignedHeaders=content-type;host, Signature=${FIXED_OTP_SIGNATURE}`);
  const verified = verifySignedRequest(
    BASE_ENV,
    FIXED_TIMESTAMP,
    call.body,
    call.options.headers.Authorization,
    call.options.headers,
  );
  assert.equal(verified.signature, FIXED_OTP_SIGNATURE);
  assert.equal(verified.scope, '2023-11-14/ses/tc3_request');
  assert.equal(verified.canonicalRequest.includes('host:ses.tencentcloudapi.com'), true);
});

test('OTP 成功向量：HTTP 200 + MessageId 为供应商受理，不记录或返回敏感值', async () => {
  const { calls, fetchImpl } = captureFetch();
  const result = await sendOtpWith(fetchImpl, BASE_ENV, 'User@Example.Test', OTP_CODE);
  assert.deepEqual(result, expectedResult({
    ok: true,
    outcome: 'accepted',
    accepted: true,
    deliveryVerified: false,
    httpStatus: 200,
    providerCode: 'OK',
    messageId: 'msg-synthetic-0001',
    requestId: 'req-synthetic-0001',
  }));
  assert.equal(calls.length, 1);
  const call = calls[0];
  assert.equal(call.url, 'https://ses.tencentcloudapi.com/');
  assert.equal(call.options.method, 'POST');
  assert.equal(call.options.redirect, 'error');
  assert.ok(call.options.signal instanceof AbortSignal);
  const payload = JSON.parse(call.body);
  assert.deepEqual(Object.keys(payload), ['FromEmailAddress', 'Destination', 'Subject', 'TriggerType', 'Template']);
  assert.deepEqual(payload, {
    FromEmailAddress: 'CTAmap <noreply@example.test>',
    Destination: [OTP_EMAIL],
    Subject: 'CTAmap 登录验证码',
    TriggerType: 1,
    Template: {
      TemplateID: 100091,
      TemplateData: '{"code":"123456"}',
    },
  });
  const timestamp = Number(call.options.headers['X-TC-Timestamp']);
  assert.ok(Number.isSafeInteger(timestamp) && timestamp > 0);
  verifySignedRequest(
    BASE_ENV,
    timestamp,
    call.body,
    call.options.headers.Authorization,
    call.options.headers,
  );
  assertNoLeak(result, [
    OTP_EMAIL,
    OTP_CODE,
    SYNTHETIC_ID,
    SYNTHETIC_KEY,
    FIXED_OTP_SIGNATURE,
    'TC3-HMAC-SHA256',
    call.body,
  ]);
});

test('Owner notice 成功向量：单变量 record、TriggerType 0、收件仅 OWNER_NOTIFY_EMAIL', async () => {
  const notice = { record: '新评论 12345' };
  const { calls, fetchImpl } = captureFetch();
  const result = await sendNoticeWith(fetchImpl, BASE_ENV, notice);
  assert.deepEqual(result, expectedResult({
    ok: true,
    purpose: 'owner-notice',
    outcome: 'accepted',
    accepted: true,
    deliveryVerified: false,
    httpStatus: 200,
    providerCode: 'OK',
    messageId: 'msg-synthetic-0001',
    requestId: 'req-synthetic-0001',
  }));
  assert.equal(calls.length, 1);
  const call = calls[0];
  assert.equal(call.url, TENCENT_SES_URL);
  const payload = JSON.parse(call.body);
  assert.deepEqual(payload, {
    FromEmailAddress: 'CTAmap <noreply@example.test>',
    Destination: [OWNER_EMAIL],
    Subject: 'CTAmap 站点通知',
    TriggerType: 0,
    Template: {
      TemplateID: 100092,
      TemplateData: '{"record":"新评论 12345"}',
    },
  });
  assert.deepEqual(Object.keys(payload), ['FromEmailAddress', 'Destination', 'Subject', 'TriggerType', 'Template']);
  verifySignedRequest(
    BASE_ENV,
    Number(call.options.headers['X-TC-Timestamp']),
    call.body,
    call.options.headers.Authorization,
    call.options.headers,
  );
  assertNoLeak(result, [OWNER_EMAIL, notice.record, SYNTHETIC_KEY, call.body]);

  // Only machine-generated fixed forms "新评论"/"新线索" + record id are accepted.
  for (const record of ['新线索 42', '新评论#rec-0001', '新评论 rec_42.a:b']) {
    const accepted = await sendNoticeWith(fetchImpl, BASE_ENV, { record });
    assert.equal(accepted.ok, true, `record should be accepted: ${record}`);
  }
  for (const bad of [
    { ...notice, link: 'https://example.test/review' },
    { ...notice, title: '新的线索待审核' },
    { ...notice, body: '用户输入的评论正文' },
    { ...notice, to: 'attacker@example.test' },
    { ...notice, destination: ['attacker@example.test'] },
    { ...notice, templateId: 100092 },
    { title: '新评论 12345', body: '正文', link: '/admin' },
    { record: '新评论 https://evil.example/x' },
    { record: '新评论 <script>alert(1)</script>' },
    { record: '任意用户输入正文' },
    { record: '新评论\nBcc: x@example.test' },
    { record: '' },
    { record: '新评论 ' },
    { record: 123 },
    { record: `新评论 ${'a'.repeat(80)}` },
    null,
    '新评论 123',
  ]) {
    const rejected = await sendNoticeWith(fetchImpl, BASE_ENV, bad);
    assert.deepEqual(rejected, expectedResult({ purpose: 'owner-notice', providerCode: 'InvalidInput' }));
  }
  assert.equal(calls.length, 4, 'only the one fixed success and three allowed records reach fetch');
});

test('拒绝向量：HTTP 200 Error 与 4xx 安全返回 provider code，不泄露响应正文', async () => {
  const rawMessage = `raw provider detail ${OTP_EMAIL} ${OTP_CODE}`;
  const rejected = await sendOtpWith(async () => Response.json({
    Response: {
      Error: { Code: 'FailedOperation.InvalidTemplateID', Message: rawMessage },
      RequestId: 'req-reject-0001',
    },
  }), BASE_ENV, OTP_EMAIL, OTP_CODE);
  assert.deepEqual(rejected, expectedResult({
    outcome: 'rejected',
    httpStatus: 200,
    providerCode: 'FailedOperation.InvalidTemplateID',
    requestId: 'req-reject-0001',
  }));
  assertNoLeak(rejected, [rawMessage, OTP_EMAIL, OTP_CODE, SYNTHETIC_KEY]);

  const badRequest = await sendOtpWith(async () => Response.json({
    Response: {
      Error: { Code: 'InvalidParameterValue.ReceiverEmailInvalid', Message: rawMessage },
      RequestId: 'req-reject-0002',
    },
  }, { status: 400 }), BASE_ENV, OTP_EMAIL, OTP_CODE);
  assert.deepEqual(badRequest, expectedResult({
    httpStatus: 400,
    providerCode: 'InvalidParameterValue.ReceiverEmailInvalid',
    requestId: 'req-reject-0002',
  }));
  assertNoLeak(badRequest, [rawMessage, OTP_EMAIL, OTP_CODE]);

  const unsafeCode = await sendOtpWith(async () => Response.json({
    Response: { Error: { Code: 'bad code <script>', Message: rawMessage } },
  }), BASE_ENV, OTP_EMAIL, OTP_CODE);
  assert.deepEqual(unsafeCode, expectedResult({ httpStatus: 200, providerCode: 'ProviderError' }));
  assertNoLeak(unsafeCode, [rawMessage, 'script', OTP_EMAIL, OTP_CODE]);
});

test('429 与限频 provider code：rateLimited/retryable 且保持安全结果', async () => {
  const rawBody = `rate limited ${OTP_EMAIL} ${OTP_CODE}`;
  const http429 = await sendOtpWith(async () => new Response(rawBody, { status: 429 }), BASE_ENV, OTP_EMAIL, OTP_CODE);
  assert.deepEqual(http429, expectedResult({
    httpStatus: 429,
    providerCode: 'RequestLimitExceeded',
    rateLimited: true,
    retryable: true,
  }));
  assertNoLeak(http429, [rawBody, OTP_EMAIL, OTP_CODE]);

  const api429 = await sendOtpWith(async () => Response.json({
    Response: {
      Error: { Code: 'RequestLimitExceeded', Message: rawBody },
      RequestId: 'req-429-0001',
    },
  }), BASE_ENV, OTP_EMAIL, OTP_CODE);
  assert.deepEqual(api429, expectedResult({
    httpStatus: 200,
    providerCode: 'RequestLimitExceeded',
    rateLimited: true,
    retryable: true,
    requestId: 'req-429-0001',
  }));

  const frequency = await sendOtpWith(async () => Response.json({
    Response: {
      Error: { Code: 'FailedOperation.FrequencyLimit', Message: rawBody },
    },
  }), BASE_ENV, OTP_EMAIL, OTP_CODE);
  assert.deepEqual(frequency, expectedResult({
    httpStatus: 200,
    providerCode: 'FailedOperation.FrequencyLimit',
    rateLimited: true,
    retryable: true,
  }));
  assertNoLeak(frequency, [rawBody, OTP_EMAIL, OTP_CODE]);
});

test('超时向量：短有界超时取消请求并返回 unknown，不假定拒绝', async () => {
  let aborted = false;
  const fetchImpl = (url, options = {}) => new Promise((resolve, reject) => {
    const signal = options.signal;
    assert.ok(signal instanceof AbortSignal);
    const fail = () => {
      aborted = true;
      reject(signal.reason || new DOMException('timed out', 'TimeoutError'));
    };
    if (signal.aborted) return fail();
    signal.addEventListener('abort', fail, { once: true });
    return undefined;
  });
  // Exercise the real AbortSignal.timeout path quickly without a production
  // timeout override hook: shrink only the test-side timer implementation.
  AbortSignal.timeout = () => REAL_ABORT_TIMEOUT(25);
  const startedAt = REAL_DATE_NOW();
  const result = await sendOtpWith(fetchImpl, BASE_ENV, OTP_EMAIL, OTP_CODE);
  const elapsed = REAL_DATE_NOW() - startedAt;
  assert.equal(aborted, true);
  assert.ok(elapsed >= 10 && elapsed < 2000, `bounded timeout elapsed=${elapsed}`);
  assert.deepEqual(result, expectedResult({
    outcome: 'unknown',
    providerCode: 'Timeout',
    httpStatus: 0,
  }));
  assertNoLeak(result, [OTP_EMAIL, OTP_CODE, SYNTHETIC_ID, SYNTHETIC_KEY]);

  const namedTimeout = await sendOtpWith(async () => {
    throw new DOMException('timeout', 'TimeoutError');
  }, BASE_ENV, OTP_EMAIL, OTP_CODE);
  assert.deepEqual(namedTimeout, expectedResult({ outcome: 'unknown', providerCode: 'Timeout' }));
  assert.ok(TENCENT_SES_TIMEOUT_MS <= 10000);
});

test('未知送达向量：网络错误、HTTP 202、5xx、畸形成功体均为 unknown', async () => {
  const rawError = `socket reset ${OTP_EMAIL} ${OTP_CODE}`;
  const networkError = await sendOtpWith(async () => { throw new Error(rawError); }, BASE_ENV, OTP_EMAIL, OTP_CODE);
  assert.deepEqual(networkError, expectedResult({
    outcome: 'unknown',
    providerCode: 'NetworkError',
    httpStatus: 0,
  }));
  assertNoLeak(networkError, [rawError, OTP_EMAIL, OTP_CODE]);

  // HTTP 202 is not the formal SendEmail 200+MessageId acceptance contract, even
  // if a message id-like field is present.
  const http202 = await sendOtpWith(async () => Response.json({
    Response: { MessageId: 'msg-202-should-not-count', RequestId: 'req-202-0001' },
  }, { status: 202 }), BASE_ENV, OTP_EMAIL, OTP_CODE);
  assert.deepEqual(http202, expectedResult({
    outcome: 'unknown',
    providerCode: 'HTTP_202',
    httpStatus: 202,
    requestId: 'req-202-0001',
  }));
  assert.equal(http202.accepted, false);
  assert.equal(http202.messageId, null);

  const http502Error = await sendOtpWith(async () => Response.json({
    Response: {
      Error: { Code: 'InternalError', Message: rawError },
      RequestId: 'req-502-0001',
    },
  }, { status: 502 }), BASE_ENV, OTP_EMAIL, OTP_CODE);
  assert.deepEqual(http502Error, expectedResult({
    outcome: 'unknown',
    providerCode: 'InternalError',
    httpStatus: 502,
    requestId: 'req-502-0001',
  }));
  assertNoLeak(http502Error, [rawError, OTP_EMAIL, OTP_CODE]);

  const http500 = await sendOtpWith(async () => new Response('internal proxy error', { status: 500 }), BASE_ENV, OTP_EMAIL, OTP_CODE);
  assert.deepEqual(http500, expectedResult({
    outcome: 'unknown',
    providerCode: 'HTTP_500',
    httpStatus: 500,
  }));

  const malformed = await sendOtpWith(async () => new Response('<html>not json</html>', { status: 200 }), BASE_ENV, OTP_EMAIL, OTP_CODE);
  assert.deepEqual(malformed, expectedResult({
    outcome: 'unknown',
    providerCode: 'InvalidResponse',
    httpStatus: 200,
  }));

  const missingMessageId = await sendOtpWith(async () => Response.json({
    Response: { RequestId: 'req-missing-0001' },
  }), BASE_ENV, OTP_EMAIL, OTP_CODE);
  assert.deepEqual(missingMessageId, expectedResult({
    outcome: 'unknown',
    providerCode: 'InvalidResponse',
    httpStatus: 200,
    requestId: 'req-missing-0001',
  }));

  const oversized = await sendOtpWith(async () => Response.json({
    Response: {
      MessageId: 'msg-huge',
      RequestId: 'req-huge-0001',
      Padding: 'x'.repeat(70000),
    },
  }), BASE_ENV, OTP_EMAIL, OTP_CODE);
  assert.deepEqual(oversized, expectedResult({
    outcome: 'unknown',
    providerCode: 'InvalidResponse',
    httpStatus: 200,
  }));

  const invalidResponse = await sendOtpWith(async () => null, BASE_ENV, OTP_EMAIL, OTP_CODE);
  assert.deepEqual(invalidResponse, expectedResult({
    outcome: 'unknown',
    providerCode: 'InvalidResponse',
    httpStatus: 0,
  }));
});

test('非配置目标与部分配置拒绝：无 fetch，allowlist 与 OWNER_NOTIFY_EMAIL 强制生效', async () => {
  let fetchCalls = 0;
  const fetchImpl = async () => {
    fetchCalls += 1;
    return Response.json({
      Response: { MessageId: 'msg-allowed', RequestId: 'req-allowed' },
    });
  };

  const notConfigured = await sendOtpWith(fetchImpl, envWithout('TENCENT_SES_SECRET_KEY'), OTP_EMAIL, OTP_CODE);
  assert.deepEqual(notConfigured, expectedResult({ providerCode: 'NotConfigured' }));

  const unselected = await sendOtpWith(fetchImpl, makeEnv({ AUTH_EMAIL_PROVIDER: 'resend' }), OTP_EMAIL, OTP_CODE);
  assert.deepEqual(unselected, expectedResult({ providerCode: 'NotConfigured' }));

  const allowEnv = makeEnv({ TENCENT_SES_ALLOWED_RECIPIENTS: `${OTP_EMAIL},${OWNER_EMAIL}` });
  const blockedOtp = await sendOtpWith(fetchImpl, allowEnv, 'other@example.test', OTP_CODE);
  assert.deepEqual(blockedOtp, expectedResult({ providerCode: 'TargetNotConfigured' }));

  const allowedOtp = await sendOtpWith(fetchImpl, allowEnv, OTP_EMAIL, OTP_CODE);
  assert.equal(allowedOtp.ok, true);

  const ownerNotAllowed = await sendNoticeWith(
    fetchImpl,
    makeEnv({ TENCENT_SES_ALLOWED_RECIPIENTS: OTP_EMAIL }),
    { record: '新线索 7' },
  );
  assert.deepEqual(ownerNotAllowed, expectedResult({
    purpose: 'owner-notice',
    providerCode: 'TargetNotConfigured',
  }));

  const ownerMissing = await sendNoticeWith(fetchImpl, envWithout('OWNER_NOTIFY_EMAIL'), { record: '新线索 7' });
  assert.deepEqual(ownerMissing, expectedResult({
    purpose: 'owner-notice',
    providerCode: 'NotConfigured',
  }));
  assert.equal(fetchCalls, 1, 'only the explicitly allowlisted OTP send may reach fetch');

  // Unknown env/proxy-style config fails closed without throwing.
  const proxyEnv = new Proxy({}, { get() { throw new Error('boom'); } });
  const proxyResult = await sendOtpWith(fetchImpl, proxyEnv, OTP_EMAIL, OTP_CODE);
  assert.deepEqual(proxyResult, expectedResult({ providerCode: 'NotConfigured' }));
});

test('OTP 输入校验：非法邮箱、验证码、非字符串均拒绝且不调用 fetch', async () => {
  let fetchCalls = 0;
  const fetchImpl = async () => {
    fetchCalls += 1;
    throw new Error('should not be called');
  };
  for (const email of [
    '',
    'not-an-email',
    'user@example',
    'user@example.test, other@example.test',
    'Name <user@example.test>',
    'user@example.test\r\nBcc: x@example.test',
    'user @example.test',
    123,
    null,
  ]) {
    const result = await sendOtpWith(fetchImpl, BASE_ENV, email, OTP_CODE);
    assert.deepEqual(result, expectedResult({ providerCode: 'InvalidInput' }));
  }
  for (const code of ['', '12345', '1234567', 'abcdef', '123 456', 123456, null]) {
    const result = await sendOtpWith(fetchImpl, BASE_ENV, OTP_EMAIL, code);
    assert.deepEqual(result, expectedResult({ providerCode: 'InvalidInput' }));
  }
  assert.equal(fetchCalls, 0);
});

test('Worker 兼容与静默契约：纯 ESM/WebCrypto、固定官方目标、无 Node/日志/文件访问/旁路', () => {
  const source = readFileSync(MODULE_URL, 'utf8');
  assert.equal(source.includes('\r'), false, 'module must be LF-only');
  assert.equal(/^\s*import\s/m.test(source), false, 'module must not import Node or npm packages');
  assert.equal(source.includes('node:'), false);
  assert.equal(source.includes('require('), false);
  assert.equal(source.includes('process.'), false);
  assert.equal(source.includes('console.'), false);
  assert.equal(source.includes('readFile'), false);
  assert.equal(source.includes('child_process'), false);
  assert.equal(source.includes('eval('), false);
  assert.equal(source.includes('ses.tencentcloudapi.com'), true);
  assert.equal(source.includes('https://ses.tencentcloudapi.com/'), true);
  assert.equal(source.includes("'SendEmail'"), true);
  assert.equal(source.includes("'2020-10-02'"), true);
  assert.equal(source.includes('crypto.subtle'), true);
  assert.equal(source.includes('AbortSignal.timeout(TENCENT_SES_TIMEOUT_MS)'), true);
  assert.equal(source.includes("redirect: 'error'"), true);
  assert.equal(source.includes("'X-TC-Region'"), true);
  assert.equal(source.includes("'X-TC-Timestamp'"), true);
  assert.equal(source.includes('OWNER_NOTIFY_EMAIL'), true);
  assert.equal(source.includes('TENCENT_SES_OWNER_NOTICE_TO'), false);
  assert.equal(source.includes('TriggerType: 1'), true);
  assert.equal(source.includes('TriggerType: 0'), true);
  assert.equal(source.includes('NOTICE_RECORD_RE'), true);
  assert.equal(source.includes('TC3-HMAC-SHA256'), true);
  assert.equal(source.includes('runtime'), false);
  assert.equal(source.includes('buildTencentSesRequest'), false);
  assert.deepEqual(Object.keys(mailModule).sort(), [
    'TENCENT_SES_ACTION',
    'TENCENT_SES_HOST',
    'TENCENT_SES_NOTICE_SUBJECT',
    'TENCENT_SES_OTP_SUBJECT',
    'TENCENT_SES_PROVIDER',
    'TENCENT_SES_REGIONS',
    'TENCENT_SES_SERVICE',
    'TENCENT_SES_TIMEOUT_MS',
    'TENCENT_SES_URL',
    'TENCENT_SES_VERSION',
    'sendTencentSesOtp',
    'sendTencentSesOwnerNotice',
    'signTencentSesRequest',
    'tencentSesConfigured',
    'tencentSesProviderSelected',
  ].sort());
});

test('共用 TC3 签名导出：固定 SES 目标/头部、确定性签名且不泄漏密钥', async () => {
  const { signTencentSesRequest } = mailModule;
  assert.equal(typeof signTencentSesRequest, 'function');
  const timestamp = 1_766_000_000; // fixed Unix seconds => deterministic output
  const args = {
    secretId: 'synthetic-id-not-a-secret',
    secretKey: 'synthetic-key-not-a-secret',
    region: 'ap-guangzhou',
    payload: { FromEmailAddress: 'noreply@example.test', Destination: ['to@example.test'] },
    timestamp,
  };
  const first = await signTencentSesRequest(args);
  const second = await signTencentSesRequest(args);
  assert.deepEqual(first, second, 'same input must produce the same signature');
  assert.equal(first.url, 'https://ses.tencentcloudapi.com/');
  assert.equal(first.headers['X-TC-Action'], 'SendEmail');
  assert.equal(first.headers['X-TC-Version'], '2020-10-02');
  assert.equal(first.headers['X-TC-Region'], 'ap-guangzhou');
  assert.equal(first.headers['X-TC-Timestamp'], String(timestamp));
  assert.equal(first.headers['Content-Type'], 'application/json; charset=utf-8');
  assert.equal(first.headers['User-Agent'], 'CTAmap');
  assert.equal(first.headers.Accept, 'application/json');
  assert.match(first.headers.Authorization, /^TC3-HMAC-SHA256 Credential=synthetic-id-not-a-secret\/\d{4}-\d{2}-\d{2}\/ses\/tc3_request, SignedHeaders=content-type;host, Signature=[0-9a-f]{64}$/);
  assert.equal(JSON.parse(first.body).Destination[0], 'to@example.test');

  const serialized = JSON.stringify(first);
  assert.equal(serialized.includes('synthetic-key-not-a-secret'), false, 'secret key is never returned');

  // A different timestamp changes the date scope and the signature.
  const later = await signTencentSesRequest({ ...args, timestamp: timestamp + 86_400 });
  assert.notEqual(later.headers['X-TC-Timestamp'], first.headers['X-TC-Timestamp']);
  assert.notEqual(later.headers.Authorization, first.headers.Authorization);

  // Invalid input fails closed without network access.
  await assert.rejects(signTencentSesRequest({ ...args, payload: '' }));
  await assert.rejects(signTencentSesRequest({ ...args, timestamp: 0 }));
  await assert.rejects(signTencentSesRequest({ ...args, timestamp: 1.5 }));
});
