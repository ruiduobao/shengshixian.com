#!/usr/bin/env node
// Verify the legacy static mirror: page inventory, local reference resolution,
// external-host inventory, and optional provenance comparison against a source snapshot.
// Portable: no drive letters or absolute paths are hardcoded.
// Usage:
//   node legacy-tools/verify_mirror.mjs [--dir <legacy-dir>] [--source <source-dist>] [--json <report.json>]
// Defaults:
//   --dir = <repo>/legacy

import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const repoRoot = path.resolve(__dirname, '..');

function parseArgs(argv) {
  const args = { dir: path.join(repoRoot, 'legacy'), source: null, json: null };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === '--dir') args.dir = argv[++i];
    else if (a === '--source') args.source = argv[++i];
    else if (a === '--json') args.json = argv[++i];
    else if (a === '-h' || a === '--help') {
      console.log('Usage: node verify_mirror.mjs [--dir <legacy-dir>] [--source <source-dist>] [--json <report.json>]');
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
if (!fs.existsSync(root)) {
  console.error(`ERROR: mirror directory not found: ${root}`);
  process.exit(1);
}

function walk(dir, rel = '') {
  const out = [];
  for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
    const abs = path.join(dir, ent.name);
    const r = rel ? `${rel}/${ent.name}` : ent.name;
    if (ent.isDirectory()) out.push(...walk(abs, r));
    else if (ent.isFile()) out.push(r);
  }
  return out;
}

const files = walk(root).sort();
const fileSet = new Set(files);
const htmlFiles = files.filter((f) => f.endsWith('.html'));
const routes = htmlFiles.map((f) => (f.endsWith('index.html') ? f.slice(0, -'index.html'.length) : f)).sort();

let totalBytes = 0;
for (const f of files) totalBytes += fs.statSync(path.join(root, ...f.split('/'))).size;

function existsLocal(urlPath) {
  let clean = decodeURIComponent(urlPath.split('#')[0].split('?')[0]).replace(/^\/+/, '');
  clean = clean.replace(/\/+$/, '');
  if (!clean) return fileSet.has('index.html');
  const candidates = [clean, `${clean}/index.html`, `${clean}.html`];
  return candidates.some((c) => fileSet.has(c));
}

const missing = [];
const externalHosts = new Map();
const htmlLocalRefs = new Set();
// Plaintext http:// resources in an HTTPS-served mirror cause mixed content.
// apply_legacy_fixes.mjs upgrades confirmed HTTPS-capable hosts; anything left
// is surfaced here so an unverified host is visible instead of silent.
const mixedContent = new Map(); // host -> { count, pages:Set }
const attrRe = /\b(?:href|src|data-src|poster|action)\s*=\s*["']([^"']+)["']/gi;
const absRe = /https?:\/\/([^\s"'<>)\\]+)/gi;
const httpRe = /http:\/\/([^\s"'<>)\\]+)/gi;
const cssUrlRe = /url\(\s*["']?([^"')]+)["']?\s*\)/gi;
const cssImportRe = /@import\s+["']([^"']+)["']/gi;

function recordMixed(file, ref) {
  let host = '';
  try { host = new URL(ref).hostname; } catch { return; }
  if (!host || host === 'www.w3.org' || host === 'www.sitemaps.org') return;
  if (!mixedContent.has(host)) mixedContent.set(host, { count: 0, pages: new Set() });
  const entry = mixedContent.get(host);
  entry.count += 1;
  entry.pages.add(file);
}

function recordExternal(ref) {
  try {
    const u = new URL(ref);
    externalHosts.set(u.hostname, (externalHosts.get(u.hostname) || 0) + 1);
  } catch { /* ignore */ }
}

function checkRef(file, ref) {
  if (!ref) return;
  const r = ref.trim();
  if (!r || r.startsWith('#') || /^(data|mailto|tel|javascript):/i.test(r)) return;
  if (/^https?:\/\//i.test(r)) { recordExternal(r); return; }
  if (r.startsWith('//')) { recordExternal(`https:${r}`); return; }
  let baseDir = path.posix.dirname(file);
  if (baseDir === '.') baseDir = '';
  let resolved; // eslint-disable-line prefer-const
  if (r.startsWith('/')) {
    resolved = r;
  } else {
    const joined = path.posix.normalize(path.posix.join(baseDir, r));
    resolved = '/' + joined;
    if (!existsLocal(resolved) && !fileSet.has(path.posix.normalize(path.posix.join(baseDir, r)))) {
      // relative may point to a directory index
      resolved = '/' + path.posix.join(path.posix.normalize(path.posix.join(baseDir, r)), 'index.html');
      if (!existsLocal(resolved)) {
        missing.push({ file, ref: r });
        return;
      }
      htmlLocalRefs.add(resolved);
      return;
    }
  }
  if (!existsLocal(resolved)) missing.push({ file, ref: r });
  else htmlLocalRefs.add(resolved);
}

for (const f of files) {
  const abs = path.join(root, ...f.split('/'));
  if (f.endsWith('.html')) {
    const text = fs.readFileSync(abs, 'utf8');
    let m;
    attrRe.lastIndex = 0;
    while ((m = attrRe.exec(text))) checkRef(f, m[1]);
    absRe.lastIndex = 0;
    while ((m = absRe.exec(text))) recordExternal(m[0]);
  } else if (f.endsWith('.css')) {
    const text = fs.readFileSync(abs, 'utf8');
    let m;
    cssUrlRe.lastIndex = 0;
    while ((m = cssUrlRe.exec(text))) checkRef(f, m[1]);
    cssImportRe.lastIndex = 0;
    while ((m = cssImportRe.exec(text))) checkRef(f, m[1]);
  } else if (f.endsWith('.js')) {
    // Count external hosts referenced from JS bundles (informational only).
    const text = fs.readFileSync(abs, 'utf8');
    let m;
    absRe.lastIndex = 0;
    while ((m = absRe.exec(text))) recordExternal(m[0]);
  }
  if (f.endsWith('.html') || f.endsWith('.css')) {
    const text = fs.readFileSync(abs, 'utf8');
    httpRe.lastIndex = 0;
    let m;
    while ((m = httpRe.exec(text))) recordMixed(f, `http://${m[1]}`);
  }
}

function sha256(file) {
  return crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
}

let provenance = null;
if (args.source) {
  const srcRoot = path.resolve(args.source);
  const srcFiles = walk(srcRoot).sort();
  const srcSet = new Set(srcFiles);
  const same = files.filter((f) => srcSet.has(f));
  const changed = [];
  for (const f of same) {
    const a = sha256(path.join(root, ...f.split('/')));
    const b = sha256(path.join(srcRoot, ...f.split('/')));
    if (a !== b) changed.push(f);
  }
  provenance = {
    source: srcRoot,
    sourceFileCount: srcFiles.length,
    mirrorFileCount: files.length,
    overlapping: same.length,
    onlyInMirror: files.filter((f) => !srcSet.has(f)),
    onlyInSource: srcFiles.filter((f) => !fileSet.has(f)),
    changedAfterCopy: changed,
  };
}

const report = {
  generatedAt: new Date().toISOString(),
  mirrorDir: root,
  totals: {
    files: files.length,
    bytes: totalBytes,
    htmlPages: htmlFiles.length,
  },
  routes,
  assetCounts: {
    css: files.filter((f) => f.endsWith('.css')).length,
    js: files.filter((f) => f.endsWith('.js')).length,
    images: files.filter((f) => /\.(png|jpe?g|gif|webp|svg|ico)$/i.test(f)).length,
    mjs: files.filter((f) => f.endsWith('.mjs')).length,
    other: files.filter((f) => !/\.(html|css|js|mjs|png|jpe?g|gif|webp|svg|ico)$/i.test(f)).length,
  },
  localRefsResolved: htmlLocalRefs.size,
  brokenLocalRefs: missing,
  externalHosts: Object.fromEntries([...externalHosts.entries()].sort((a, b) => b[1] - a[1]).slice(0, 25)),
  mixedContent: {
    hosts: Object.fromEntries(
      [...mixedContent.entries()]
        .sort((a, b) => b[1].count - a[1].count)
        .map(([host, entry]) => [host, { count: entry.count, pages: entry.pages.size }]),
    ),
    total: [...mixedContent.values()].reduce((sum, entry) => sum + entry.count, 0),
  },
  provenance,
};

console.log(`mirror: ${root}`);
console.log(`files: ${report.totals.files}, bytes: ${report.totals.bytes}, htmlPages: ${report.totals.htmlPages}`);
console.log(`assets: ${JSON.stringify(report.assetCounts)}`);
console.log(`resolved local refs: ${report.localRefsResolved}`);
console.log(`broken local refs: ${missing.length}`);
for (const m of missing.slice(0, 30)) console.log(`  MISSING ${m.file} -> ${m.ref}`);
if (report.mixedContent.total > 0) {
  console.log(`mixed content (http:// on an HTTPS page): ${report.mixedContent.total}`);
  for (const [host, entry] of Object.entries(report.mixedContent.hosts)) {
    console.log(`  MIXED ${host} x${entry.count} on ${entry.pages} page(s)`);
  }
}
if (provenance) {
  console.log(`provenance: overlapping=${provenance.overlapping}, onlyInMirror=${provenance.onlyInMirror.length}, onlyInSource=${provenance.onlyInSource.length}, changedAfterCopy=${provenance.changedAfterCopy.length}`);
  for (const f of provenance.onlyInMirror.slice(0, 20)) console.log(`  onlyInMirror: ${f}`);
  for (const f of provenance.changedAfterCopy.slice(0, 20)) console.log(`  changedAfterCopy: ${f}`);
}
if (args.json) {
  fs.writeFileSync(path.resolve(args.json), JSON.stringify(report, null, 2), 'utf8');
  console.log(`report written: ${path.resolve(args.json)}`);
}
process.exit(missing.length > 0 ? 1 : 0);
