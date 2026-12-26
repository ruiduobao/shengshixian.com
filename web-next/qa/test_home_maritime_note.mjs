/*
 * Home modern ten-dash reference wording regression (web-next/qa layout).
 * Reads ../src/views/Home.vue exactly like existing qa tests.
 * Ensures caption/aria only advertise the modern reference when
 * maritimePathList.length > 0, while preserving the existing source label.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';

const HOME_PATH = new URL('../src/views/Home.vue', import.meta.url);
const source = fs.readFileSync(HOME_PATH, 'utf8');
const template = source.match(/<template>([\s\S]*)<\/template>/)?.[1] || '';

test('Home maritime remains shared drawing gated by maritimePathList.length', () => {
  assert.match(source, /import \{ maritimePaths, maritimeSegments \} from '\.\.\/atlas\/maritime\.js'/);
  assert.match(template, /<g[^>]*v-if="maritimePathList\.length"[^>]*class="maritime-layer"/);
  assert.match(template, /:d="maritimePath"/);
});

test('Home visible caption keeps old source and only adds concise modern reference when paths exist', () => {
  const caption = template.match(/<div class="map-caption">([\s\S]*?)<\/div>/)?.[1] || '';
  assert.match(caption, /数据来源：CTAmap/);
  const guarded = caption.match(/<template[^>]*v-if="maritimePathList\.length"[^>]*>([\s\S]*?)<\/template>/);
  assert.ok(guarded, 'modern-reference caption text must be guarded by maritimePathList.length');
  assert.match(guarded[1], /十段线仅作现代参考/);
  const withoutGuarded = caption.replace(/<template[^>]*v-if="maritimePathList\.length"[^>]*>[\s\S]*?<\/template>/g, '');
  assert.doesNotMatch(withoutGuarded, /十段线仅作现代参考/);
});

test('Home svg aria-label mentions modern reference only when maritimePathList.length > 0', () => {
  const match = template.match(/:aria-label="([^"]*maritimePathList\.length[^"]*)"/);
  assert.ok(match, 'svg aria-label should distinguish maritimePathList.length');
  const expr = match[1];
  assert.match(expr, /maritimePathList\.length\s*\?/);
  const parts = expr.match(/maritimePathList\.length\s*\?\s*(.+?)\s*:\s*(.+)$/);
  assert.ok(parts, 'expected ternary expression');
  assert.match(parts[1], /十段线现代参考/);
  assert.match(parts[2], /年中国省级行政区划地图/);
  assert.doesNotMatch(parts[2], /十段线/);
});
