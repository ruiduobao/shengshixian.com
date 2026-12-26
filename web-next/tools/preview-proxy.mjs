// Strict GET/HEAD read-only proxy from the local preview Worker to the local
// existing data service (default http://127.0.0.1:8911).
//
// Only the exact map/annual read API endpoints below may ever be forwarded, and
// only with their documented query keys. Everything else (POST/PUT/PATCH/
// DELETE, login/auth, proposals, reviews, clues, admin/private routes, unknown
// query parameters, duplicate parameters, sensitive headers) is never sent
// upstream: the dispatcher either routes the request to the real local Worker
// or rejects it with a local 400/403.

import http from 'node:http';
import https from 'node:https';

const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);

// Exact read-only API whitelist: pathname -> allowed single-value query keys.
export const READ_PROXY_ROUTES = Object.freeze({
  '/api/years': Object.freeze([]),
  '/api/catalog': Object.freeze(['year']),
  '/api/search': Object.freeze(['year', 'q']),
  '/api/features': Object.freeze(['year', 'level', 'province']),
  '/api/native-features': Object.freeze(['year', 'level', 'province', 'featureId']),
  '/api/native-features-meta': Object.freeze(['year', 'level', 'province']),
  '/api/topology': Object.freeze(['year', 'level', 'province']),
  '/api/download': Object.freeze(['year', 'format', 'layer']),
  '/api/files': Object.freeze(['year', 'format', 'layer']),
});

const HOP_BY_HOP = new Set([
  'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te',
  'trailer', 'transfer-encoding', 'upgrade',
]);

const SAFE_REQUEST_HEADERS = ['accept', 'accept-language', 'if-none-match', 'if-modified-since'];

const MAX_QUERY_VALUE_LENGTH = 2048;
const CONTROL_RE = /[\x00-\x1f\x7f]/;

function reject(error, code = 'proxy_query_rejected') {
  return { action: 'reject', status: 400, code, error };
}

// Decide how a GET/HEAD request for the whitelist is handled:
//   proxy   - forward to the local read service
//   worker  - not a read-proxy request; let cloud/worker.mjs handle it
//   reject  - whitelisted path but disallowed query shape; answer 400 locally
export function inspectReadProxy({ method, pathname, query }) {
  const upper = String(method || 'GET').toUpperCase();
  if (upper !== 'GET' && upper !== 'HEAD') return { action: 'worker' };
  if (typeof pathname !== 'string' || !Object.prototype.hasOwnProperty.call(READ_PROXY_ROUTES, pathname)) {
    return { action: 'worker' };
  }
  const allowed = READ_PROXY_ROUTES[pathname];
  const params = query instanceof URLSearchParams ? query : new URLSearchParams(query || '');
  const seen = new Set();
  const canonical = new URLSearchParams();
  for (const [key, value] of params) {
    if (!allowed.includes(key)) return reject('本地预览代理拒绝非白名单查询参数');
    if (seen.has(key)) return reject('本地预览代理拒绝重复查询参数');
    seen.add(key);
    if (typeof value !== 'string' || value.length > MAX_QUERY_VALUE_LENGTH || CONTROL_RE.test(value)) {
      return reject('本地预览代理拒绝无效查询参数');
    }
    canonical.append(key, value);
  }
  // The frontend's stable no-year search (/api/search?q=...) is a Worker read
  // (history index). Only a year-bound search is an annual read for 8911.
  if (pathname === '/api/search' && !seen.has('year')) return { action: 'worker' };
  const canonicalSearch = canonical.toString();
  return {
    action: 'proxy',
    pathname,
    search: canonicalSearch ? `?${canonicalSearch}` : '',
    entries: [...canonical.entries()],
  };
}

export function validateProxyOrigin(raw) {
  let url;
  try {
    url = new URL(String(raw));
  } catch {
    throw new Error('proxy-origin 不是合法 URL');
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new Error('proxy-origin 仅支持 http(s)');
  }
  const host = url.hostname.toLowerCase();
  if (!LOOPBACK_HOSTS.has(host)) {
    throw new Error('proxy-origin 必须指向本机回环地址（127.0.0.1/localhost）');
  }
  if (url.username || url.password || url.search || url.hash) {
    throw new Error('proxy-origin 不得包含凭据、查询或片段');
  }
  if (url.pathname !== '/' && url.pathname !== '') {
    throw new Error('proxy-origin 不得包含路径');
  }
  if (!url.port) throw new Error('proxy-origin 必须显式包含端口');
  return {
    origin: url.origin,
    protocol: url.protocol,
    hostname: url.hostname,
    port: Number(url.port),
    host: url.host,
  };
}

function sendJson(res, status, payload) {
  if (res.headersSent || res.writableEnded || res.destroyed) {
    if (!res.destroyed) res.destroy();
    return;
  }
  const body = JSON.stringify(payload);
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Content-Length': String(Buffer.byteLength(body)),
  });
  res.end(body);
}

// Forward one already-validated read request upstream. No request body and no
// credentials/cookies/private headers are ever forwarded; response cookies are
// stripped as well.
export function forwardReadProxy({ req, res, target, pathname, search, timeoutMs = 120000 }) {
  return new Promise((resolve) => {
    const method = (req.method || 'GET').toUpperCase();
    if (method !== 'GET' && method !== 'HEAD') {
      sendJson(res, 405, { error: '本地预览代理仅支持 GET/HEAD' });
      resolve();
      return;
    }
    const headers = {};
    for (const name of SAFE_REQUEST_HEADERS) {
      const value = req.headers[name];
      if (typeof value === 'string' && value) headers[name] = value;
    }
    headers.Host = target.host;
    const transport = target.protocol === 'https:' ? https : http;
    let settled = false;
    let upstreamResponse = null;
    const finish = () => {
      if (settled) return;
      settled = true;
      resolve();
    };

    const upstreamReq = transport.request({
      protocol: target.protocol,
      hostname: target.hostname,
      port: target.port,
      method,
      path: `${pathname}${search || ''}`,
      headers,
      agent: false,
    }, (upstreamRes) => {
      upstreamResponse = upstreamRes;
      if (res.writableEnded || res.destroyed) {
        upstreamRes.resume();
        finish();
        return;
      }
      const responseHeaders = {};
      for (const [name, value] of Object.entries(upstreamRes.headers)) {
        const lower = name.toLowerCase();
        if (HOP_BY_HOP.has(lower) || lower === 'set-cookie') continue;
        if (value === undefined) continue;
        responseHeaders[name] = value;
      }
      responseHeaders['X-CTAmap-Preview-Proxy'] = 'read-whitelist';
      const status = upstreamRes.statusCode || 502;
      res.writeHead(status, responseHeaders);
      if (method === 'HEAD' || status === 204 || status === 304 || !upstreamRes.readable) {
        upstreamRes.resume();
        res.end();
        finish();
        return;
      }
      upstreamRes.on('error', () => {
        res.destroy();
        finish();
      });
      upstreamRes.on('end', finish);
      upstreamRes.pipe(res);
    });

    upstreamReq.on('error', () => {
      if (!res.headersSent) {
        sendJson(res, 502, { error: '本地只读数据服务暂不可用', upstream: 'loopback-read-service' });
      } else {
        res.destroy();
      }
      finish();
    });
    upstreamReq.setTimeout(timeoutMs, () => {
      upstreamReq.destroy(new Error('upstream timeout'));
    });
    res.on('close', () => {
      if (!res.writableEnded) {
        if (upstreamReq && !upstreamReq.destroyed) upstreamReq.destroy();
        if (upstreamResponse && !upstreamResponse.destroyed) upstreamResponse.destroy();
      }
      finish();
    });
    upstreamReq.end();
  });
}
