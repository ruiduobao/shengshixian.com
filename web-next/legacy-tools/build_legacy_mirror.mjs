#!/usr/bin/env node
// Rebuild the legacy static mirror from a local built VuePress dist snapshot.
// Portable: no drive letters or absolute paths are hardcoded.
// Usage:
//   node legacy-tools/build_legacy_mirror.mjs --source <path-to-built-dist> [--out <legacy-dir>] [--force] [--dry-run]
// Defaults:
//   --out   <repo>/legacy  (resolved relative to this script)
// Safety: refuses to overwrite a non-empty --out directory unless --force is given,
//         because other teams may inject compatibility styles into legacy/.

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const repoRoot = path.resolve(__dirname, '..');

function parseArgs(argv) {
  const args = { source: null, out: path.join(repoRoot, 'legacy'), force: false, dryRun: false, fixImagesDirs: [], skipFixes: false };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === '--source') args.source = argv[++i];
    else if (a === '--out') args.out = argv[++i];
    else if (a === '--force') args.force = true;
    else if (a === '--dry-run') args.dryRun = true;
    else if (a === '--fix-images-dir') args.fixImagesDirs.push(argv[++i]);
    else if (a === '--skip-fixes') args.skipFixes = true;
    else if (a === '-h' || a === '--help') {
      console.log('Usage: node build_legacy_mirror.mjs --source <built-dist> [--out <legacy-dir>] [--force] [--dry-run] [--fix-images-dir <dir>]... [--skip-fixes]');
      process.exit(0);
    } else {
      console.error(`Unknown argument: ${a}`);
      process.exit(2);
    }
  }
  return args;
}

const args = parseArgs(process.argv.slice(2));
if (!args.source) {
  console.error('ERROR: --source <path-to-built-dist> is required (no hardcoded source path).');
  process.exit(2);
}

const sourceDir = path.resolve(args.source);
const outDir = path.resolve(args.out);

if (!fs.existsSync(sourceDir) || !fs.statSync(sourceDir).isDirectory()) {
  console.error(`ERROR: source directory not found: ${sourceDir}`);
  process.exit(1);
}
if (!fs.existsSync(path.join(sourceDir, 'index.html'))) {
  console.error(`ERROR: source does not look like a built site (missing index.html): ${sourceDir}`);
  process.exit(1);
}

const outExists = fs.existsSync(outDir);
const outEntries = outExists ? fs.readdirSync(outDir) : [];
if (outEntries.length > 0 && !args.force) {
  console.error(`ERROR: destination is non-empty: ${outDir}`);
  console.error('Refusing to overwrite existing legacy/ (another team may have injected styles). Use --force to replace.');
  process.exit(3);
}

function walk(dir, rel = '') {
  const entries = fs.readdirSync(dir, { withFileTypes: true });
  const files = [];
  for (const ent of entries) {
    const abs = path.join(dir, ent.name);
    const r = rel ? `${rel}/${ent.name}` : ent.name;
    if (ent.isDirectory()) files.push(...walk(abs, r));
    else if (ent.isFile()) files.push(r);
  }
  return files;
}

const files = walk(sourceDir);
let totalBytes = 0;
for (const f of files) totalBytes += fs.statSync(path.join(sourceDir, ...f.split('/'))).size;

console.log(`source: ${sourceDir}`);
console.log(`out:    ${outDir}`);
console.log(`files:  ${files.length}`);
console.log(`bytes:  ${totalBytes}`);

if (args.dryRun) {
  console.log('dry-run: no files written');
  process.exit(0);
}

fs.mkdirSync(outDir, { recursive: true });
if (outEntries.length > 0 && args.force) {
  for (const ent of outEntries) {
    fs.rmSync(path.join(outDir, ent), { recursive: true, force: true });
  }
}
fs.cpSync(sourceDir, outDir, { recursive: true, force: true });

let copied = 0;
for (const f of files) {
  if (fs.existsSync(path.join(outDir, ...f.split('/')))) copied += 1;
}
console.log(`copied: ${copied}/${files.length}`);

if (!args.skipFixes) {
  const { applyLegacyFixes } = await import('./apply_legacy_fixes.mjs');
  applyLegacyFixes({
    dir: outDir,
    imagesDirs: args.fixImagesDirs,
    manifestPath: path.join(__dirname, 'fix_manifest.json'),
  });
}
