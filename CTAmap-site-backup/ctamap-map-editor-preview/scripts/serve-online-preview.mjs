// Public preview and loopback review use separate listeners. Point the tunnel only at PUBLIC_PORT.
import http from 'node:http';
import {createReadStream} from 'node:fs';
import {readdir, readFile, realpath, stat} from 'node:fs/promises';
import path from 'node:path';

const root = await realpath(process.argv[2]); // Isolated public build, outside the research checkout.
const worker = new URL(process.env.WORKER_URL || 'http://127.0.0.1:8796');
const mime = {'.html':'text/html', '.js':'text/javascript', '.mjs':'text/javascript', '.css':'text/css', '.json':'application/json', '.geojson':'application/geo+json', '.png':'image/png', '.svg':'image/svg+xml', '.jpg':'image/jpeg', '.webp':'image/webp', '.woff2':'font/woff2'};
const routes = /^\/api\/(config|years(?:\/\d{4}\/(?:changes|features(?:\/[\w-]+(?:\/versions(?:\/\d+)?)?)?))?|proposals(?:\/[\w-]+(?:\/(?:events|summary|submit|reject|accept|void|withdraw))?)?)$/;
const changesRoute = /^\/api\/years\/\d{4}\/changes$/;
const mutableAssets = new Set(['index.html', 'assets/catalog/demo/index.json']);
const shard = /^assets\/catalog\/demo\/shards\/\d{4}\/\d{6}\.([a-f0-9]{64})\.geojson$/;
const frontendAsset = /^(?:[\w-]+\/)*[\w.-]+\.(?:m?js|css|png|svg|jpg|webp|woff2)$/;
const legacyAssets = new Map();
const digest = /^[a-f0-9]{64}$/;
const maxBody = 82 * 1024;

function safeName(name) {
  return !/[\\:%\x00-\x1f\x7f]/.test(name) && name.split('/').every(part => part && !part.startsWith('.'));
}

function validRepresentation(info) {
  return info && Number.isSafeInteger(info.size) && info.size >= 0 && digest.test(info.sha256);
}

async function loadRelease(directory, assets, active) {
  const manifest = path.join(directory, '.preview-assets.json');
  if (await realpath(directory) !== directory || await realpath(manifest) !== manifest) throw new Error('Invalid release path');
  const {version, files} = JSON.parse(await readFile(manifest, 'utf8'));
  if (!digest.test(version) || !files || typeof files !== 'object') throw new Error('Invalid release manifest');
  const prefix = `assets/v/${version}/`;
  const entries = [];
  for (const [name, info] of Object.entries(files)) {
    const source = name.startsWith(prefix) ? name.slice(prefix.length) : '';
    const expectedShard = shard.exec(name)?.[1];
    const mutable = mutableAssets.has(name);
    if (!safeName(name) || !validRepresentation(info?.identity) ||
        (info.gzip && !validRepresentation(info.gzip)) ||
        !(mutable || expectedShard === info.identity.sha256 ||
          (frontendAsset.test(source) && !source.toLowerCase().startsWith('catalog/') &&
            path.posix.basename(source).toLowerCase() !== 'map-data.js'))) {
      throw new Error(`Invalid release asset ${name}`);
    }
    if (active || !mutable) {
      const legacy = source ? `assets/${source}` : expectedShard ? name.replace(`.${expectedShard}.geojson`, '.geojson') : null;
      entries.push([name, {directory, immutable: !mutable, identity: info.identity, gzip: info.gzip}, legacy]);
    }
  }
  if (!Object.hasOwn(files, 'index.html') || !Object.hasOwn(files, 'assets/catalog/demo/index.json')) {
    throw new Error('Release is missing its HTML or demo catalog');
  }
  for (const [name, info, legacy] of entries) {
    if (!assets.has(name)) assets.set(name, info);
    if (active && legacy) legacyAssets.set(legacy, name);
  }
}

const assets = new Map();
await loadRelease(root, assets, true);
// The launcher retains completed open-* siblings. Only their registered immutable URLs remain available.
if (/^open-[\w-]+$/.test(path.basename(root))) {
  const releases = path.dirname(root);
  for (const entry of await readdir(releases, {withFileTypes: true})) {
    if (!entry.isDirectory() || !/^open-[\w-]+$/.test(entry.name) || entry.name === path.basename(root)) continue;
    try {
      await loadRelease(path.join(releases, entry.name), assets, false);
    } catch {
      // An older release may predate the manifest or have been removed during startup.
    }
  }
}

function fail(res, status, message, headers = {}) {
  res.writeHead(status, {'Content-Type':'application/json; charset=utf-8', 'Cache-Control':'no-store', ...headers});
  res.end(JSON.stringify({error: {code:'preview_gateway', message}}));
}

function selectEncoding(value, hasGzip) {
  const qualities = new Map();
  for (const entry of (value || '').split(',')) {
    const [coding, ...params] = entry.trim().toLowerCase().split(';');
    const declared = params.find(param => /^\s*q\s*=/.test(param));
    const quality = declared === undefined ? 1 : Number(declared.split('=')[1]);
    qualities.set(coding.trim(), quality >= 0 && quality <= 1 ? quality : 0);
  }
  const gzip = hasGzip ? (qualities.get('gzip') ?? qualities.get('*') ?? 0) : 0;
  const identity = qualities.get('identity') ?? (qualities.get('*') === 0 ? 0 : 1);
  if (gzip > 0 && (gzip >= identity || !qualities.has('identity'))) return 'gzip';
  return identity > 0 ? 'identity' : null;
}

function matchesETag(value, etag) {
  return (value || '').split(',').some(tag => tag.trim() === '*' || tag.trim().replace(/^W\//, '') === etag);
}

async function serveAsset(req, res, name) {
  const asset = assets.get(name);
  if (!asset) return fail(res,404,'资源不存在');
  const encoding = selectEncoding(req.headers['accept-encoding'], Boolean(asset.gzip));
  if (!encoding) return fail(res,406,'无可用的内容编码', {Vary:'Accept-Encoding'});
  const variant = asset[encoding];
  const target = path.join(asset.directory, name + (encoding === 'gzip' ? '.gz' : ''));
  try {
    if (await realpath(target) !== target) return fail(res,404,'资源不存在');
    const info = await stat(target);
    if (!info.isFile() || info.size !== variant.size) return fail(res,404,'资源不存在');
  } catch { return fail(res,404,'资源不存在'); }

  const etag = `"${variant.sha256}"`;
  const headers = {'Cache-Control': asset.immutable ? 'public, max-age=31536000, immutable' : 'no-cache',
    ETag:etag, Vary:'Accept-Encoding'};
  if (matchesETag(req.headers['if-none-match'], etag)) {
    res.writeHead(304, headers);
    return res.end();
  }
  const extension = path.extname(name);
  headers['Content-Type'] = mime[extension] + (['.png', '.jpg', '.webp', '.woff2'].includes(extension) ? '' : '; charset=utf-8');
  headers['Content-Length'] = variant.size;
  if (encoding === 'gzip') headers['Content-Encoding'] = 'gzip';
  res.writeHead(200, headers);
  if (req.method === 'HEAD') return res.end();
  createReadStream(target).on('error', () => res.destroy()).pipe(res);
}

async function handle(req, res, reviewer) {
  res.setHeader('X-Content-Type-Options','nosniff');
  res.setHeader('Referrer-Policy','strict-origin-when-cross-origin');
  res.setHeader('X-Robots-Tag','noindex, nofollow');
  if (reviewer && !/^127\.0\.0\.1:\d+$/.test(req.headers.host || '')) return fail(res,403,'仅限本机审核入口');
  const rawPath = req.url.split('?')[0];
  let name;
  try { name = rawPath === '/' ? 'index.html' : decodeURIComponent(rawPath.slice(1)); }
  catch { return fail(res,404,'资源不存在'); }
  if (!rawPath.startsWith('/') || !safeName(name)) return fail(res,404,'资源不存在');
  const url = new URL(req.url, 'http://localhost');
  if (url.pathname.startsWith('/api/')) {
    if (!routes.test(url.pathname)) return fail(res,404,'无此接口');
    if (!reviewer && /\/(accept|reject)$/.test(url.pathname)) return fail(res,403,'请从本机维护者入口审核');
    if (changesRoute.test(url.pathname) && req.method !== 'GET') return fail(res,405,'不支持该请求方式', {Allow:'GET'});
    if (!['GET','POST','PATCH'].includes(req.method)) return fail(res,405,'不支持该请求方式');
    const headers = {Accept:'application/json'};
    if (req.headers.authorization) headers.Authorization = req.headers.authorization;
    let body;
    if (req.method !== 'GET') {
      const origin = req.headers.origin;
      if (origin && new URL(origin).host !== req.headers.host) return fail(res,403,'请在同源工作区提交');
      if (req.headers['sec-fetch-site'] === 'cross-site') return fail(res,403,'请在同源工作区提交');
      if (req.headers['content-type']?.split(';')[0].trim() !== 'application/json') return fail(res,415,'请使用 JSON');
      headers['Content-Type'] = 'application/json';
      const chunks = [];
      let size = 0;
      for await (const chunk of req) {
        size += chunk.length;
        if (size > maxBody) return fail(res,413,'请求超出大小限制');
        chunks.push(chunk);
      }
      body = Buffer.concat(chunks);
    }
    const response = await fetch(new URL(url.pathname + url.search, worker), {method:req.method, headers, body, redirect:'error', signal:AbortSignal.timeout(15000)});
    const result = !reviewer && req.method === 'GET' && url.pathname === '/api/config' && response.ok
      ? JSON.stringify({...await response.json(), reviewMode:'disabled'})
      : Buffer.from(await response.arrayBuffer());
    res.writeHead(response.status, {'Content-Type':'application/json; charset=utf-8', 'Cache-Control':'no-store'});
    res.end(result);
    return;
  }
  if (!['GET','HEAD'].includes(req.method)) return fail(res,405,'仅供读取');
  const canonical = legacyAssets.get(name);
  if (canonical) {
    res.writeHead(302, {Location:`/${canonical}`, 'Cache-Control':'no-cache'});
    return res.end();
  }
  await serveAsset(req, res, name);
}
for (const [port, reviewer] of [[Number(process.env.PUBLIC_PORT || 8798),false],[Number(process.env.REVIEW_PORT || 8797),true]]) {
  const server = http.createServer((req,res) => handle(req,res,reviewer).catch(() => { if (!res.headersSent) fail(res,502,'预览服务暂时不可用'); else res.destroy(); }));
  server.requestTimeout = 20000;
  server.headersTimeout = 10000;
  server.listen(port, '127.0.0.1', () => console.log(`Serving ${reviewer ? 'local review' : 'public preview'} on loopback port ${server.address().port}`));
}
