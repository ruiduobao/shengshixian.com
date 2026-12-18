// CTAmap auth-only Cloudflare Pages Advanced Mode overlay worker.
//
// Scope:
//   * /api/auth/* delegates only to the real cloud/accounts.mjs handleAuth.
//   * Old URL alias paths from compat/legacy-route-map.json keep redirecting.
//   * Every other request is returned verbatim by env.ASSETS.fetch(request);
//     this worker never rewrites old static pages/assets or adds headers to
//     static responses.
// No proposals, clues, notifications, topology, native-features, files or
// research APIs are handled or bundled here.
//
// Dynamic auth responses always get no-store / no-cache / no-referrer headers
// here; this does not depend on Cloudflare applying _headers to worker output.
// Old static assets never receive the auth-only Referrer-Policy header.
import legacyRouteMap from '../compat/legacy-route-map.json' with { type: 'json' };
import { handleAuth } from './accounts.mjs';

// Alias status contract shared with package_auth_overlay.py:
// allowed 301/302/307/308 only; a missing status field defaults to 308.
const ALIAS_STATUSES = new Set([301, 302, 307, 308]);
const ALIASES = new Map();
for (const alias of Array.isArray(legacyRouteMap?.aliases) ? legacyRouteMap.aliases : []) {
  if (!alias || typeof alias.from !== 'string' || typeof alias.to !== 'string') continue;
  if (!alias.to.startsWith('/') || alias.to.startsWith('//')) continue;
  const status = Object.prototype.hasOwnProperty.call(alias, 'status') ? alias.status : 308;
  if (!ALIAS_STATUSES.has(status)) continue;
  ALIASES.set(alias.from, { to: alias.to, status });
}

const JSON_HEADERS = {
  'Content-Type': 'application/json; charset=utf-8',
  'Cache-Control': 'no-store',
  'X-Content-Type-Options': 'nosniff',
  'Referrer-Policy': 'no-referrer',
};

function jsonError(status, message) {
  return new Response(JSON.stringify({ error: message }), {
    status, headers: JSON_HEADERS,
  });
}

function hardenAuthResponse(response) {
  const headers = new Headers(response.headers);
  if (!/\bno-store\b/i.test(headers.get('Cache-Control') || '')) {
    headers.set('Cache-Control', 'no-store');
  }
  headers.set('CDN-Cache-Control', 'no-store');
  headers.set('Cloudflare-CDN-Cache-Control', 'no-store');
  headers.set('Pragma', 'no-cache');
  headers.set('X-Content-Type-Options', 'nosniff');
  headers.set('Referrer-Policy', 'no-referrer');
  headers.delete('Access-Control-Allow-Origin');
  headers.delete('Access-Control-Allow-Credentials');
  headers.delete('Access-Control-Allow-Methods');
  headers.delete('Access-Control-Allow-Headers');
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

function redirectResponse(status, target, search = '') {
  const location = encodeURI(target) + (search || '');
  return new Response(null, {
    status,
    headers: {
      Location: location,
      'Cache-Control': 'no-store',
      'X-Content-Type-Options': 'nosniff',
    },
  });
}

export default {
  async fetch(request, env = {}, ctx) {
    let url;
    let path;
    try {
      url = new URL(request.url);
      path = decodeURIComponent(url.pathname);
    } catch {
      return jsonError(400, '请求无效');
    }
    if (path.length > 4096) return jsonError(414, '路径过长');
    const route = path.replace(/\/+$/, '') || '/';
    if (route === '/api/auth' || route.startsWith('/api/auth/')) {
      try {
        const response = await handleAuth(request, env);
        if (!(response instanceof Response)) {
          return hardenAuthResponse(jsonError(503, '登录服务暂不可用'));
        }
        return hardenAuthResponse(response);
      } catch {
        return hardenAuthResponse(jsonError(503, '登录服务暂不可用'));
      }
    }
    const alias = ALIASES.get(path);
    if (alias) return redirectResponse(alias.status, alias.to, url.search);
    const assets = env && env.ASSETS;
    if (!assets || typeof assets.fetch !== 'function') {
      return jsonError(503, '静态资源暂不可用');
    }
    try {
      return await assets.fetch(request);
    } catch {
      return jsonError(503, '静态资源暂不可用');
    }
  },
};
