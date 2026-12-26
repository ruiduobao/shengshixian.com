/*
 * Legacy mirror mixed-content repair regression (synthetic fixture tree only).
 * The legacy pages are served over HTTPS, so plaintext http:// images/links are
 * blocked or downgraded. applyLegacyFixes must upgrade only hosts confirmed to
 * answer on HTTPS (pics.landcover100.com) and leave/report every other host.
 * No network/browser/build; run: node --test qa/test_legacy_mixed_content.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { applyLegacyFixes } from '../legacy-tools/apply_legacy_fixes.mjs';

function makeTree() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'ctamap-legacy-mixed-'));
  fs.mkdirSync(path.join(dir, 'pages', '169026'), { recursive: true });
  fs.writeFileSync(
    path.join(dir, 'pages', '169026', 'index.html'),
    [
      '<img src="http://pics.landcover100.com/images/a.png" alt="a">',
      '<a href="http://pics.landcover100.com/post/b">link</a>',
      '<a href="http://example.org/unknown">unverified</a>',
      '<svg xmlns="http://www.w3.org/2000/svg"></svg>',
    ].join('\n'),
    'utf8',
  );
  fs.writeFileSync(path.join(dir, 'pages', 'clean.html'), '<p>no external http</p>', 'utf8');
  return dir;
}

test('pics.landcover100.com http refs upgrade to https; other hosts stay and are reported', () => {
  const dir = makeTree();
  try {
    const manifest = applyLegacyFixes({ dir, log: () => {} });
    const html = fs.readFileSync(path.join(dir, 'pages', '169026', 'index.html'), 'utf8');
    assert.equal((html.match(/http:\/\/pics\.landcover100\.com/g) || []).length, 0,
      'confirmed HTTPS host must have no plaintext http left');
    assert.equal((html.match(/https:\/\/pics\.landcover100\.com/g) || []).length, 2,
      'both image and link are upgraded');
    // Unverified host is never guessed into https.
    assert.match(html, /http:\/\/example\.org\/unknown/);
    // XML namespace declarations are not external resources.
    assert.match(html, /xmlns="http:\/\/www\.w3\.org\/2000\/svg"/);

    assert.equal(manifest.mixedContent.httpsCapableHosts.includes('pics.landcover100.com'), true);
    assert.equal(manifest.mixedContent.filesChanged, 1);
    assert.equal(manifest.mixedContent.occurrences, 2);
    assert.equal(manifest.mixedContent.remainingHttpCount, 1);
    assert.deepEqual(manifest.mixedContent.remainingHttpHosts, { 'example.org': 1 });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('applyLegacyFixes is idempotent for mixed-content repairs', () => {
  const dir = makeTree();
  try {
    applyLegacyFixes({ dir, log: () => {} });
    const second = applyLegacyFixes({ dir, log: () => {} });
    assert.equal(second.mixedContent.filesChanged, 0, 'second pass changes nothing');
    assert.equal(second.mixedContent.occurrences, 0, 'second pass upgrades nothing');
    const html = fs.readFileSync(path.join(dir, 'pages', '169026', 'index.html'), 'utf8');
    assert.equal((html.match(/https:\/\/pics\.landcover100\.com/g) || []).length, 2,
      'no double-upgrade (https:// not re-prefixed)');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
