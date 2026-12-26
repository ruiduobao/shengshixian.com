#!/usr/bin/env node
// Apply minimal, idempotent compatibility fixes to the legacy mirror:
//   1) href="www.shengshixian.com" -> href="https://www.shengshixian.com/" (no scheme in old content)
//   2) Restore missing historical images that are still referenced by original relative URLs
//      (e.g. src="assets/image-xxx.png" under a page directory).
//      Real source files only; refuses to fabricate images. If an image is not found,
//      it is left untouched and reported as a missing-image placeholder need.
//   3) Upgrade plaintext-HTTP references to HTTPS-capable external hosts (mixed-content fix).
//      The page itself is served over HTTPS, so an http:// image or link is blocked or
//      downgraded; hosts verified to answer on https are rewritten in place. Hosts without a
//      confirmed HTTPS endpoint are left untouched and reported instead of guessed.
// Does NOT change page paths, permalinks, or comment keys (twikoo anchors/ids).
// Portable: no drive letters or absolute paths are hardcoded.
// Usage:
//   node legacy-tools/apply_legacy_fixes.mjs [--dir <legacy-dir>] [--images-dir <dir-with-originals>] [--images-dir <dir2>] [--manifest <path>]

import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const repoRoot = path.resolve(__dirname, '..');

const BAD_HREF_RE = /href=(["'])www\.shengshixian\.com\1/g;
const GOOD_HREF = 'https://www.shengshixian.com/';
const REL_IMG_SRC_RE = /(?:src|data-src)=(["'])(assets\/[^"']+\.(?:png|jpe?g|gif|webp|svg))\1/gi;
const PNG_SIG = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
// External hosts confirmed to serve the same resource over HTTPS. Only these are
// upgraded; anything else stays http and is reported for manual review.
const HTTPS_CAPABLE_HOSTS = ['pics.landcover100.com'];
const HTTP_URL_RE = /http:\/\/([^\s"'<>()\\]+)/gi;
const SKIP_SCHEME_SUFFIX_RE = /(?:[?#]|$)/;
const LOCALHOST_RE = /^(?:localhost|127\.0\.0\.1|\[[0-9a-f:]*\]|10\.[0-9.]+|192\.168\.[0-9.]+)/i;

function httpsCapableHost(hostname) {
  const host = String(hostname || '').toLowerCase();
  if (!host) return false;
  if (LOCALHOST_RE.test(host)) return false;
  return HTTPS_CAPABLE_HOSTS.some((capable) => host === capable || host.endsWith(`.${capable}`));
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

function sha256(buf) {
  return crypto.createHash('sha256').update(buf).digest('hex');
}

function verifyImageSignature(buf, name) {
  const lower = name.toLowerCase();
  if (lower.endsWith('.png')) return buf.length > 8 && buf.subarray(0, 8).equals(PNG_SIG);
  if (lower.endsWith('.jpg') || lower.endsWith('.jpeg')) return buf.length > 3 && buf[0] === 0xff && buf[1] === 0xd8;
  if (lower.endsWith('.gif')) return buf.length > 6 && buf.subarray(0, 4).toString('ascii') === 'GIF8';
  if (lower.endsWith('.webp')) return buf.length > 12 && buf.subarray(0, 4).toString('ascii') === 'RIFF' && buf.subarray(8, 12).toString('ascii') === 'WEBP';
  return true;
}

export function applyLegacyFixes({ dir, imagesDirs = [], manifestPath = null, log = console.log } = {}) {
  const root = path.resolve(dir || path.join(repoRoot, 'legacy'));
  if (!fs.existsSync(root)) throw new Error(`legacy dir not found: ${root}`);

  const files = walk(root).sort();
  const htmlFiles = files.filter((f) => f.endsWith('.html'));

  // 1) Minimal href repair
  const hrefFixed = [];
  const remainingBadHrefs = [];
  for (const f of htmlFiles) {
    const abs = path.join(root, ...f.split('/'));
    const before = fs.readFileSync(abs, 'utf8');
    let hits = 0;
    const after = before.replace(BAD_HREF_RE, (m, q) => {
      hits += 1;
      return `href=${q}${GOOD_HREF}${q}`;
    });
    if (hits > 0) {
      fs.writeFileSync(abs, after, 'utf8');
      hrefFixed.push({ file: f, occurrences: hits });
    }
    if (/href=(["'])www\.shengshixian\.com\1/.test(after)) remainingBadHrefs.push(f);
  }

  // 1b) Mixed-content repair: upgrade plaintext HTTP references to hosts that
  // answer on HTTPS. Hosts without a confirmed HTTPS endpoint are left as-is
  // and reported (never guessed), so an unreachable host is not silently linked.
  const httpsFixed = [];
  const remainingHttp = []; // { file, host, url }
  for (const f of htmlFiles) {
    const abs = path.join(root, ...f.split('/'));
    const before = fs.readFileSync(abs, 'utf8');
    let upgraded = 0;
    const after = before.replace(HTTP_URL_RE, (match, rest) => {
      const host = rest.split(SKIP_SCHEME_SUFFIX_RE)[0].split('/')[0].split(':')[0];
      if (!httpsCapableHost(host)) return match;
      upgraded += 1;
      return `https://${rest}`;
    });
    if (upgraded > 0) {
      fs.writeFileSync(abs, after, 'utf8');
      httpsFixed.push({ file: f, occurrences: upgraded });
    }
    HTTP_URL_RE.lastIndex = 0;
    const text = upgraded > 0 ? after : before;
    let m;
    while ((m = HTTP_URL_RE.exec(text))) {
      const rest = m[1];
      const host = rest.split(SKIP_SCHEME_SUFFIX_RE)[0].split('/')[0].split(':')[0];
      // Namespace/xmlns declarations and scanner-suffix paths are not resources.
      if (host === 'www.w3.org' || host === 'www.sitemaps.org') continue;
      remainingHttp.push({ file: f, host, url: `http://${rest}` });
    }
  }

  // 2) Missing images referenced by original relative URLs
  // Collect name -> referencing page dirs from HTML.
  const missingRefs = new Map(); // name -> Set(pageDir)
  for (const f of htmlFiles) {
    const text = fs.readFileSync(path.join(root, ...f.split('/')), 'utf8');
    let m;
    REL_IMG_SRC_RE.lastIndex = 0;
    while ((m = REL_IMG_SRC_RE.exec(text))) {
      const rel = m[2];
      const name = path.posix.basename(rel);
      const targetDir = path.posix.dirname(rel); // e.g. assets
      const absRel = path.posix.join(path.posix.dirname(f), rel); // relative to mirror root
      const canonical = rel; // e.g. assets/name (also primary VuePress asset path)
      const exists = [absRel, canonical, path.posix.join(targetDir, name)].some((p) => fs.existsSync(path.join(root, ...p.split('/'))));
      // Only treat as missing-image defect when the page-local target does not exist.
      if (!fs.existsSync(path.join(root, ...absRel.split('/')))) {
        if (!missingRefs.has(name)) missingRefs.set(name, { pageDirs: new Set(), canonical });
        missingRefs.get(name).pageDirs.add(path.posix.dirname(f));
      }
      void exists;
    }
  }

  function findOriginals(name) {
    const found = [];
    for (const d of imagesDirs) {
      if (!d) continue;
      const base = path.resolve(d);
      if (!fs.existsSync(base)) continue;
      const direct = path.join(base, name);
      if (fs.existsSync(direct) && fs.statSync(direct).isFile()) {
        found.push(direct);
        continue;
      }
      // shallow recursive search (depth-limited by walk, only when dir is small enough)
      const stack = [{ d: base, depth: 0 }];
      while (stack.length) {
        const { d: cur, depth } = stack.pop();
        if (depth > 5) continue;
        let ents;
        try { ents = fs.readdirSync(cur, { withFileTypes: true }); } catch { continue; }
        for (const ent of ents) {
          const abs = path.join(cur, ent.name);
          if (ent.isFile() && ent.name === name) found.push(abs);
          else if (ent.isDirectory() && depth < 5) stack.push({ d: abs, depth: depth + 1 });
        }
      }
    }
    return found;
  }

  const imagesRestored = [];
  const imagesMissing = [];
  for (const [name, info] of [...missingRefs.entries()].sort()) {
    const originals = findOriginals(name);
    if (originals.length === 0) {
      imagesMissing.push({ name, referencedBy: [...info.pageDirs].sort() });
      continue;
    }
    const src = originals[0];
    const buf = fs.readFileSync(src);
    if (!verifyImageSignature(buf, name)) {
      imagesMissing.push({ name, referencedBy: [...info.pageDirs].sort(), reason: 'source file is not a valid image' });
      continue;
    }
    const digest = sha256(buf);
    const written = [];
    // Page-local relative target(s) so the original URL keeps working unchanged.
    for (const pageDir of info.pageDirs) {
      const relTarget = path.posix.join(pageDir, 'assets', name);
      const absTarget = path.join(root, ...relTarget.split('/'));
      fs.mkdirSync(path.dirname(absTarget), { recursive: true });
      fs.copyFileSync(src, absTarget);
      written.push(relTarget);
    }
    // Canonical VuePress asset path.
    const canonicalTarget = path.posix.join('assets', name);
    const absCanonical = path.join(root, ...canonicalTarget.split('/'));
    fs.mkdirSync(path.dirname(absCanonical), { recursive: true });
    fs.copyFileSync(src, absCanonical);
    written.push(canonicalTarget);

    imagesRestored.push({
      name,
      source: src,
      sha256: digest,
      bytes: buf.length,
      mime: name.toLowerCase().endsWith('.png') ? 'image/png' : undefined,
      referencedBy: [...info.pageDirs].sort(),
      writtenTo: written,
    });
  }

  // 3) Remaining unresolved local refs report (for quick sanity check)
  const remainingHttpHosts = {};
  for (const item of remainingHttp) {
    remainingHttpHosts[item.host] = (remainingHttpHosts[item.host] || 0) + 1;
  }
  const manifest = {
    generatedAt: new Date().toISOString(),
    mirrorDir: root,
    hrefFixes: {
      rule: 'href="www.shengshixian.com" -> href="https://www.shengshixian.com/"',
      filesChanged: hrefFixed.length,
      occurrences: hrefFixed.reduce((n, x) => n + x.occurrences, 0),
      files: hrefFixed,
      remainingBadHrefs,
    },
    mixedContent: {
      rule: 'plaintext http:// -> https:// for confirmed HTTPS-capable hosts only',
      httpsCapableHosts: [...HTTPS_CAPABLE_HOSTS],
      filesChanged: httpsFixed.length,
      occurrences: httpsFixed.reduce((n, x) => n + x.occurrences, 0),
      files: httpsFixed,
      remainingHttpCount: remainingHttp.length,
      remainingHttpHosts,
      policy: 'upgrade only hosts verified on HTTPS; leave unverified http references untouched and report them',
    },
    images: {
      restored: imagesRestored,
      missing: imagesMissing,
      policy: 'restore real byte-identical originals only; never fabricate images; original URLs and comment keys untouched',
    },
  };

  if (manifestPath) {
    const mp = path.resolve(manifestPath);
    fs.mkdirSync(path.dirname(mp), { recursive: true });
    fs.writeFileSync(mp, JSON.stringify(manifest, null, 2), 'utf8');
    log(`fix manifest written: ${mp}`);
  }
  log(`href fixes: ${manifest.hrefFixes.filesChanged} files / ${manifest.hrefFixes.occurrences} occurrences`);
  log(`mixed-content upgrades: ${manifest.mixedContent.filesChanged} files / ${manifest.mixedContent.occurrences} occurrences; ${manifest.mixedContent.remainingHttpCount} unverified http refs remain`);
  log(`images restored: ${imagesRestored.length}; missing originals: ${imagesMissing.length}`);
  for (const im of imagesRestored) log(`  restored ${im.name} <- ${im.source}`);
  for (const im of imagesMissing) log(`  MISSING ORIGINAL ${im.name} (referenced by ${im.referencedBy.join(', ')})`);
  return manifest;
}

function parseArgs(argv) {
  const args = { dir: path.join(repoRoot, 'legacy'), imagesDirs: [], manifestPath: null };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === '--dir') args.dir = argv[++i];
    else if (a === '--images-dir') args.imagesDirs.push(argv[++i]);
    else if (a === '--manifest') args.manifestPath = argv[++i];
    else if (a === '-h' || a === '--help') {
      console.log('Usage: node apply_legacy_fixes.mjs [--dir <legacy-dir>] [--images-dir <dir>]... [--manifest <path>]');
      process.exit(0);
    } else {
      console.error(`Unknown argument: ${a}`);
      process.exit(2);
    }
  }
  return args;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const args = parseArgs(process.argv.slice(2));
  const manifestPath = args.manifestPath || path.join(__dirname, 'fix_manifest.json');
  const manifest = applyLegacyFixes({
    dir: args.dir,
    imagesDirs: args.imagesDirs,
    manifestPath,
  });
  process.exit(manifest.hrefFixes.remainingBadHrefs.length > 0 ? 1 : 0);
}
