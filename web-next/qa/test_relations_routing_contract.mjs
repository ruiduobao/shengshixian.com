// Contract tests for Vite /relations proxy and unreviewed public/relations guard.
// Synthetic temp fixtures only; never touches the original tree.
// Run: node --test qa/test_relations_routing_contract.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  assertNoImplicitPublicRelations,
  relationsPublicGuardPlugin,
} from '../tools/relations_public_guard.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const VITE_CONFIG = fs.readFileSync(path.join(HERE, '..', 'vite.config.js'), 'utf8');
const GUARD_SOURCE = fs.readFileSync(
  path.join(HERE, '..', 'tools', 'relations_public_guard.mjs'), 'utf8'
);

test('vite config proxies /relations to local serve.py port 8911', () => {
  assert.match(VITE_CONFIG, /['"]\/relations['"]\s*:\s*\{[\s\S]*?target:\s*['"]http:\/\/127\.0\.0\.1:8911['"]/);
  assert.match(VITE_CONFIG, /changeOrigin:\s*false/);
  assert.match(VITE_CONFIG, /relationsPublicGuardPlugin\(\)/);
  assert.match(VITE_CONFIG, /publicDir:\s*['"]public['"]/);
  // No machine-local absolute path is embedded (ignore URL schemes like http://).
  assert.doesNotMatch(VITE_CONFIG, /(?:^|[\s'"`(])[A-Za-z]:[\\/]/m);
});

test('unreviewed public/relations shards are refused and never deleted', () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'ctamap-rel-guard-'));
  try {
    const publicDir = path.join(temp, 'public');
    const shard = path.join(publicDir, 'relations', 'by-year', '2026', '110000.json');
    fs.mkdirSync(path.dirname(shard), { recursive: true });
    const original = '{"schema":"unreviewed-decoy"}';
    fs.writeFileSync(shard, original, 'utf8');

    assert.throws(
      () => assertNoImplicitPublicRelations(publicDir),
      /contains unreviewed relation files; refusing implicit dev\/build access/
    );
    // Guard reads metadata only: original shard remains byte-identical.
    assert.equal(fs.existsSync(shard), true);
    assert.equal(fs.readFileSync(shard, 'utf8'), original);

    const plugin = relationsPublicGuardPlugin();
    assert.equal(plugin.name, 'ctamap-relations-public-guard');
    assert.throws(() => plugin.configResolved({ publicDir }), /contains unreviewed relation files/);
    assert.throws(() => plugin.buildStart(), /contains unreviewed relation files/);
    assert.equal(fs.readFileSync(shard, 'utf8'), original);

    // The guard implementation must not remove or mutate the source tree.
    assert.doesNotMatch(GUARD_SOURCE, /\b(?:rmSync|rmdirSync|unlinkSync|renameSync|writeFileSync|truncateSync)\b/);
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});

test('empty or missing public/relations does not block the mainline build', () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'ctamap-rel-guard-ok-'));
  try {
    const publicDir = path.join(temp, 'public');
    fs.mkdirSync(publicDir, { recursive: true });
    assert.doesNotThrow(() => assertNoImplicitPublicRelations(publicDir));
    const plugin = relationsPublicGuardPlugin();
    assert.doesNotThrow(() => plugin.configResolved({ publicDir }));
    assert.doesNotThrow(() => plugin.buildStart());

    fs.mkdirSync(path.join(publicDir, 'relations'));
    assert.doesNotThrow(() => assertNoImplicitPublicRelations(publicDir));
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});

test('non-directory public/relations is refused', () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'ctamap-rel-guard-file-'));
  try {
    const publicDir = path.join(temp, 'public');
    fs.mkdirSync(publicDir, { recursive: true });
    fs.writeFileSync(path.join(publicDir, 'relations'), '{"schema":"file-decoy"}', 'utf8');
    assert.throws(
      () => assertNoImplicitPublicRelations(publicDir),
      /not a regular directory; refusing implicit relation access/
    );
    assert.equal(fs.readFileSync(path.join(publicDir, 'relations'), 'utf8'), '{"schema":"file-decoy"}');
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});
