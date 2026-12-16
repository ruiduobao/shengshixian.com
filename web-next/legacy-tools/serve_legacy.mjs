#!/usr/bin/env node
// Minimal static server for the legacy mirror (VuePress "directory index" style).
// Portable: no drive letters or absolute paths are hardcoded.
// Usage: node legacy-tools/serve_legacy.mjs [--dir <legacy-dir>] [--port 4173] [--host 127.0.0.1]

import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const repoRoot = path.resolve(__dirname, '..');

function parseArgs(argv) {
  const args = { dir: path.join(repoRoot, 'legacy'), port: 4173, host: '127.0.0.1' };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === '--dir') args.dir = argv[++i];
    else if (a === '--port') args.port = Number(argv[++i]);
    else if (a === '--host') args.host = argv[++i];
    else if (a === '-h' || a === '--help') {
      console.log('Usage: node serve_legacy.mjs [--dir <legacy-dir>] [--port 4173] [--host 127.0.0.1]');
      process.exit(0);
    } else {
      console.error(`Unknown argument: ${a}`);
      process.exit(2);
    }
  }
  return args;
}

const args = parseArgs(process.argv.slice(2));
const root = path.resolve(args.dir);

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.mjs': 'application/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.gif': 'image/gif',
  '.webp': 'image/webp',
  '.svg': 'image/svg+xml',
  '.ico': 'image/x-icon',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
  '.ttf': 'font/ttf',
  '.txt': 'text/plain; charset=utf-8',
  '.xml': 'application/xml; charset=utf-8',
  '.map': 'application/json; charset=utf-8',
};

function send(res, status, body, headers = {}) {
  res.writeHead(status, { 'Content-Type': 'text/plain; charset=utf-8', ...headers });
  res.end(body);
}

const server = http.createServer((req, res) => {
  let pathname;
  try {
    pathname = decodeURIComponent(new URL(req.url, 'http://localhost').pathname);
  } catch {
    send(res, 400, 'Bad Request');
    return;
  }
  const relative = pathname.replace(/^\/+/, '');
  const target = path.resolve(root, relative);
  const rootWithSep = root.endsWith(path.sep) ? root : root + path.sep;
  if (target !== root && !target.startsWith(rootWithSep)) {
    send(res, 403, 'Forbidden');
    return;
  }
  let filePath = null;
  try {
    const st = fs.statSync(target);
    if (st.isFile()) filePath = target;
    else if (st.isDirectory()) {
      const idx = path.join(target, 'index.html');
      if (fs.existsSync(idx)) filePath = idx;
    }
  } catch { /* not found */ }
  if (!filePath && !path.extname(target)) {
    const html = `${target}.html`;
    if (fs.existsSync(html) && fs.statSync(html).isFile()) filePath = html;
  }
  if (!filePath) {
    const notFound = path.join(root, '404.html');
    if (fs.existsSync(notFound)) {
      res.writeHead(404, { 'Content-Type': MIME['.html'] });
      fs.createReadStream(notFound).pipe(res);
    } else {
      send(res, 404, 'Not Found');
    }
    return;
  }
  const ext = path.extname(filePath).toLowerCase();
  res.writeHead(200, { 'Content-Type': MIME[ext] || 'application/octet-stream' });
  if (req.method === 'HEAD') {
    res.end();
    return;
  }
  fs.createReadStream(filePath).pipe(res);
});

server.listen(args.port, args.host, () => {
  console.log(`Legacy mirror: http://${args.host}:${args.port}/  (root: ${root})`);
});
