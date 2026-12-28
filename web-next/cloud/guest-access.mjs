// Guest contact normalization + dedicated admin/agent access gate.
//
// Two independent responsibilities live here so every public submission and
// every protected review/admin mount shares one contract:
//
//   readContact(raw)
//     Validates a public guest contact object and returns exactly
//     `{ username, email }`. Invalid input throws an Error with `status = 400`
//     and a fixed Chinese message; the offending value is never echoed back.
//
//   hasReviewAccess(request, env, role)
//     Returns a boolean for `role` in {'admin', 'agent'}. Admin and agent use
//     separate env tokens (`CTA_ADMIN_TOKEN`, `CTA_REVIEW_AGENT_TOKEN`) that
//     are each at least 32 characters and must differ from one another. Only
//     `Authorization: Bearer <token>` is accepted, compared in constant time
//     after SHA-256 normalization. HTTPS is required (plain HTTP is tolerated
//     only for loopback test hosts). Cookies, query tokens, client-supplied
//     roles and old session fallbacks are never consulted. Missing/invalid
//     configuration fails closed, but a missing agent token never blocks a
//     properly configured admin token (and vice versa).

const EMAIL_MAX = 254;
const EMAIL_LOCAL_MAX = 64;
const USERNAME_MAX = 60;
const TOKEN_MIN_LENGTH = 32;
const TOKEN_MAX_LENGTH = 4096;

// C0/C1 control characters (incl. tab/newline) and zero-width/bidi marks are
// rejected so a value can never smuggle line breaks into logs or headers.
const CONTROL_CHARS = /[\u0000-\u001F\u007F-\u009F]/;
const INVISIBLE_CHARS = /[\u200B-\u200F\u202A-\u202E\u2060-\u2064\uFEFF]/;
const WHITESPACE = /\s/;

// One `@`, bounded local part, dotted domain labels.
const EMAIL_RE = /^[^\s@<>()[\],;:\\"]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$/;

const TOKEN_ENV_KEYS = Object.freeze({
  admin: 'CTA_ADMIN_TOKEN',
  agent: 'CTA_REVIEW_AGENT_TOKEN',
});
const REVIEW_ROLES = new Set(['admin', 'agent']);

// Reserved site/account identities only. Ordinary institutional or academic
// nicks like "浙江大学历史地理团队", "XX工作组" or "地理信息系统研究者" are NOT
// impersonation; only prefixes/exact forms that claim to BE the site staff.
const RESERVED_CJK_PREFIXES = ['ctamap', '官方', '管理员', '站长', '审核员'];
const RESERVED_CJK_EXACT = new Set(['系统', '版主', '客服', 'root', 'sysop']);
// "admin" only counts as a standalone token or full-name form, so "academic",
// "webadmin notes" and similar academic handles are not rejected.
const RESERVED_ASCII_SUBSTRINGS = ['ctamap', 'moderator', 'webmaster'];
const RESERVED_ASCII_EXACT = new Set([
  'root', 'system', 'sysop', 'support', 'staff', 'owner', 'reviewer',
  'administrator', 'admin', 'servicedesk', 'helpdesk', 'operator', 'manager',
  'official',
]);
// Standalone-token bracketing: separators around "admin" decide whether it is
// an impersonation claim ("admin" / "the-admin" / "admin team") or harmless
// ("academic", "webadmin", "adminnotes").
const ASCII_TOKEN_BOUNDARY = /(?:^|[\s\-_.·•・~～!！?？,，。:：;；'‘’"“”()（）[\]【】{}｛｝<>《》|/\\])admin(?:$|[\s\-_.·•・~～!！?？,，。:：;；'‘’"“”()（）[\]【】{}｛｝<>《》|/\\])/;

function contactError(message, code) {
  const error = new Error(message);
  error.name = 'GuestContactError';
  error.status = 400;
  error.code = code || 'invalid_contact';
  return error;
}

function isPlainObject(value) {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

function rejectControlChars(value) {
  return CONTROL_CHARS.test(value) || INVISIBLE_CHARS.test(value);
}

function foldForImpersonation(value) {
  return value
    .toLowerCase()
    .replace(/[\s\-_.·•・~～!！?？,，。:：;；'‘’"“”()（）[\]【】{}｛｝<>《》|/\\]+/g, '');
}

function isOfficialOrEmailLike(username) {
  if (username.includes('@')) return true;
  const lower = username.toLowerCase();
  const folded = foldForImpersonation(username);
  if (!folded) return true;
  for (const marker of RESERVED_ASCII_SUBSTRINGS) {
    if (folded.includes(marker)) return true;
  }
  if (RESERVED_ASCII_EXACT.has(folded)) return true;
  if (ASCII_TOKEN_BOUNDARY.test(lower)) return true;
  for (const prefix of RESERVED_CJK_PREFIXES) {
    if (folded.startsWith(prefix)) return true;
  }
  if (RESERVED_CJK_EXACT.has(folded)) return true;
  return false;
}

function normalizeUsername(raw) {
  if (typeof raw !== 'string') {
    throw contactError('用户名格式无效', 'invalid_username');
  }
  if (rejectControlChars(raw)) {
    throw contactError('用户名包含无效字符', 'invalid_username');
  }
  const username = raw.trim();
  const length = Array.from(username).length;
  if (length < 1 || length > USERNAME_MAX) {
    throw contactError('用户名长度需为 1 至 60 个字符', 'invalid_username');
  }
  if (WHITESPACE.test(username.replace(/ /g, ''))) {
    throw contactError('用户名包含无效字符', 'invalid_username');
  }
  if (isOfficialOrEmailLike(username)) {
    throw contactError('用户名不得冒充官方或使用邮箱形式', 'invalid_username');
  }
  return username;
}

function normalizeEmail(raw) {
  if (typeof raw !== 'string') {
    throw contactError('邮箱格式无效', 'invalid_email');
  }
  if (rejectControlChars(raw)) {
    throw contactError('邮箱包含无效字符', 'invalid_email');
  }
  const email = raw.trim();
  if (email.length < 3 || email.length > EMAIL_MAX) {
    throw contactError('邮箱长度无效', 'invalid_email');
  }
  if (!EMAIL_RE.test(email)) {
    throw contactError('邮箱格式无效', 'invalid_email');
  }
  const at = email.lastIndexOf('@');
  const local = email.slice(0, at);
  const domain = email.slice(at + 1);
  if (!local || local.length > EMAIL_LOCAL_MAX || !domain || !domain.includes('.')) {
    throw contactError('邮箱格式无效', 'invalid_email');
  }
  return email;
}

/**
 * Validate a guest contact object and return only `{ username, email }`.
 *
 * `username` is required; there is no alias fallback (a private clue's `name`
 * is a place name, never a person's handle). Extra fields are dropped and
 * errors never echo submitted values.
 */
export function readContact(raw) {
  if (!isPlainObject(raw)) {
    throw contactError('联系方式格式无效', 'invalid_contact');
  }
  const username = normalizeUsername(raw.username);
  const email = normalizeEmail(raw.email);
  return { username, email };
}

function isLoopbackHost(hostname) {
  const host = typeof hostname === 'string' ? hostname.trim().toLowerCase() : '';
  if (!host) return false;
  const bare = host.startsWith('[') && host.endsWith(']') ? host.slice(1, -1) : host;
  if (bare === 'localhost' || bare === '::1' || bare === '::ffff:127.0.0.1') return true;
  return /^127(?:\.\d{1,3}){3}$/.test(bare);
}

function configuredToken(env, role) {
  const key = TOKEN_ENV_KEYS[role];
  if (!key || !env || typeof env !== 'object') return null;
  let raw;
  try {
    raw = env[key];
  } catch {
    return null;
  }
  if (typeof raw !== 'string') return null;
  const token = raw.trim();
  if (token.length < TOKEN_MIN_LENGTH || token.length > TOKEN_MAX_LENGTH) return null;
  if (CONTROL_CHARS.test(token) || WHITESPACE.test(token)) return null;
  return token;
}

async function constantTimeEqual(provided, expected) {
  const encoder = new TextEncoder();
  const subtle = typeof crypto !== 'undefined' && crypto && crypto.subtle ? crypto.subtle : null;
  if (subtle && typeof subtle.digest === 'function') {
    const [a, b] = await Promise.all([
      subtle.digest('SHA-256', encoder.encode(provided)),
      subtle.digest('SHA-256', encoder.encode(expected)),
    ]);
    const av = new Uint8Array(a);
    const bv = new Uint8Array(b);
    if (av.length !== bv.length) return false;
    let diff = 0;
    for (let i = 0; i < av.length; i += 1) diff |= av[i] ^ bv[i];
    return diff === 0;
  }
  // Fallback for runtimes without WebCrypto: still scan in constant time over
  // the longer input so length is not short-circuited.
  const pa = encoder.encode(provided);
  const pb = encoder.encode(expected);
  const length = Math.max(pa.length, pb.length);
  let diff = pa.length ^ pb.length;
  for (let i = 0; i < length; i += 1) diff |= (pa[i] || 0) ^ (pb[i] || 0);
  return diff === 0;
}

/**
 * Verify dedicated review/agent access for a server-owned role.
 *
 * `role` must be supplied by trusted server code ('admin' or 'agent'); it is
 * never read from request headers, query or body. Returns true only when the
 * request is secure (HTTPS, or loopback HTTP for tests), carries a single
 * well-formed `Authorization: Bearer <token>`, the role's env token is valid
 * (>= 32 chars), and the two configured tokens are not identical.
 */
export async function hasReviewAccess(request, env, role) {
  try {
    if (!REVIEW_ROLES.has(role)) return false;
    if (!request || typeof request !== 'object') return false;
    let url;
    try {
      url = new URL(request.url);
    } catch {
      return false;
    }
    if (url.username || url.password) return false;
    const protocol = url.protocol.toLowerCase();
    if (protocol !== 'https:' && !(protocol === 'http:' && isLoopbackHost(url.hostname))) {
      return false;
    }

    const adminToken = configuredToken(env, 'admin');
    const agentToken = configuredToken(env, 'agent');
    // Two distinct roles must never share a token; ambiguous configuration is
    // rejected for both roles rather than silently granting the wrong scope.
    if (adminToken && agentToken && adminToken === agentToken) return false;

    const expected = role === 'admin' ? adminToken : agentToken;
    if (!expected) return false;

    const headers = request.headers;
    if (!headers || typeof headers.get !== 'function') return false;
    const authorization = headers.get('Authorization');
    if (typeof authorization !== 'string') return false;
    // Exactly one Bearer credential, no extra segments or whitespace.
    const match = /^Bearer ([^\s]+)$/.exec(authorization);
    if (!match) return false;
    return await constantTimeEqual(match[1], expected);
  } catch {
    return false;
  }
}

// 与留言的规范站点一致。AUTH_ORIGIN 一旦配置就不能同时接受别名域。
export function guestSourceOrigin(env, fail) {
  function configured(value, error) {
    let url;
    try { url = new URL(value); } catch { fail(503, error); }
    if (url.protocol !== 'https:' || url.origin !== value || url.username || url.password) fail(503, error);
    return url.origin;
  }
  const site = configured(env.PUBLIC_ORIGIN, '服务来源配置无效');
  const canonical = String(env.AUTH_ORIGIN ?? '').trim();
  return canonical ? configured(canonical, '登录来源配置无效') : site;
}
