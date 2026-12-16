#!/usr/bin/env python3
"""Real Guangdong split, review, export and revert against an isolated database.

Run: python -B qa/e2e/topology_split.py
Requires Shapely and Playwright/Chromium, plus the project's configured catalog.
"""
from __future__ import annotations

import json
import subprocess
import unittest
import uuid
from urllib.parse import urlencode

from shapely.geometry import LineString, shape
from shapely.ops import split, unary_union

from harness import IsolatedSite, PROJECT_ROOT, PageLog, install_network_guard
from topology_api import QUERY, REVIEWS, Session, feature_id


class RealSplit(unittest.TestCase):
    def fetch(self, session, path=QUERY):
        status, data = session.request('GET', path)
        self.assertEqual(status, 200, f'{path}: {data}')
        self.assertEqual(data.get('type'), 'FeatureCollection')
        return {feature_id(f): f for f in data['features']}

    def candidate(self, features, new_id):
        """Find a real, valid, single-component county cut into exactly two pieces."""
        script = """import {splitFeature} from './src/editor/splitFeature.js';
import {readFileSync} from 'node:fs';
const {feature,op}=JSON.parse(readFileSync(0,'utf8'));
try { splitFeature(feature,op); process.stdout.write('ok') }
catch (e) { console.error(e.stack || String(e)); process.exitCode=1 }
"""
        failures = []
        for feature in features.values():
            try:
                geom = shape(feature['geometry'])
                if not geom.is_valid or geom.is_empty or (geom.geom_type == 'MultiPolygon' and len(geom.geoms) != 1):
                    continue
                minx, miny, maxx, maxy = geom.bounds
                for fraction in (0.5, 0.4, 0.6, 0.3, 0.7):
                    y = miny + (maxy - miny) * fraction
                    margin = max(maxx - minx, maxy - miny) * 0.05 + 0.001
                    line = [[minx - margin, y], [maxx + margin, y]]
                    parts = list(split(geom, LineString(line)).geoms)
                    if len(parts) != 2 or min(p.area for p in parts) < geom.area * 0.01:
                        continue
                    op = {'type': 'split', 'line': line, 'name': '端到端拆分测试区',
                          'code': 'E2E-' + new_id[4:], 'newId': new_id}
                    proc = subprocess.run(['node', '--input-type=module', '-e', script],
                                          cwd=PROJECT_ROOT, input=json.dumps({'feature': feature, 'op': op}),
                                          text=True, encoding='utf-8', capture_output=True, timeout=60)
                    if proc.returncode == 0 and proc.stdout == 'ok':
                        return feature, op
                    failures.append(proc.stderr.strip())
            except (ValueError, TypeError) as exc:
                failures.append(str(exc))
        self.fail('未找到真实可拆分县级面；客户端拆分错误: ' + repr(failures[:3]))

    def assert_same_area(self, original, parts):
        target = shape(original['geometry'])
        geometries = [shape(f['geometry']) for f in parts]
        self.assertTrue(all(g.is_valid and not g.is_empty and g.area > 0 for g in geometries))
        tolerance = max(target.area * 1e-9, 1e-14)
        merged = unary_union(geometries)
        self.assertLessEqual(target.symmetric_difference(merged).area, tolerance, '并集与原范围不一致')
        self.assertLessEqual(abs(sum(g.area for g in geometries) - target.area), tolerance, '面积不守恒或存在重叠')

    def export_new(self, site, new_id, expected):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=['--disable-background-networking'])
            context = browser.new_context(accept_downloads=True, locale='zh-CN')
            install_network_guard(context, site.base_url, PageLog())
            page = context.new_page()
            page.set_default_timeout(30000)
            try:
                query = urlencode({'year': 2026, 'level': 'county', 'province': '440000', 'featureId': new_id})
                page.goto(site.base_url + '/atlas/?' + query, wait_until='domcontentloaded')
                page.wait_for_selector('.detail__export .re-trigger', state='visible')
                page.locator('.detail__export .re-trigger').click()
                button = page.locator('.re-downloads .re-format-btn[data-format="geojson"]')
                button.wait_for(state='visible')
                page.wait_for_function("() => { const b=document.querySelector('.re-downloads .re-format-btn[data-format=geojson]'); return b && !b.disabled }")
                with page.expect_download(timeout=60000) as download:
                    button.click()
                exported = json.loads(download.value.path().read_text(encoding='utf-8'))
                self.assertEqual(exported['type'], 'FeatureCollection')
                self.assertEqual(len(exported['features']), 1)
                self.assertEqual(feature_id(exported['features'][0]), new_id)
                self.assert_same_area(expected, exported['features'])
            finally:
                context.close()
                browser.close()

    def test_real_split_review_export_revert(self):
        with IsolatedSite() as site:
            author, reviewer = Session(site), Session(site)
            before = self.fetch(author)
            self.fetch(reviewer)  # establish distinct signed cookies before submission
            new_id = 'new:' + str(uuid.uuid4())
            original, op = self.candidate(before, new_id)
            old_id = feature_id(original)
            self.assertNotIn(new_id, before)
            body = {'year': 2026, 'level': 'county', 'province': '440000',
                    'selectedId': old_id, 'ops': [op],
                    'versions': {fid: f['properties']['version'] for fid, f in before.items()},
                    'reason': '真实县级面拆分端到端验证', 'source': 'isolated e2e'}
            status, result = author.request('POST', '/api/topology', body)
            self.assertIn(status, (200, 201), f'提交失败 HTTP {status}: {result}; 检查 topology-cli / validateChange')
            self.assertEqual(result.get('status'), 'pending')
            pid = result['id']
            pending = self.fetch(reviewer)
            self.assertNotIn(new_id, pending)
            self.assertEqual(pending[old_id]['geometry'], original['geometry'])
            decision = {'id': pid, 'decision': 'accept', 'reason': 'isolated e2e'}
            status, data = author.request('POST', REVIEWS, decision, site.review_token)
            self.assertIn(status, (403, 409), f'作者不应采纳自己的提案: {data}')
            status, data = reviewer.request('POST', REVIEWS, decision, site.review_token)
            self.assertEqual(status, 200, f'跨会话采纳失败: {data}')
            self.assertEqual(data.get('status'), 'accepted')
            current = self.fetch(Session(site))
            self.assertIn(old_id, current)
            self.assertIn(new_id, current)
            self.assert_same_area(original, [current[old_id], current[new_id]])
            self.assertGreater(current[old_id]['properties']['version'], original['properties']['version'])
            public = self.fetch(Session(site), '/api/features?year=2026&level=county&province=440000')
            self.assertIn(old_id, public)
            self.assertIn(new_id, public)
            self.assert_same_area(original, [public[old_id], public[new_id]])
            self.export_new(site, new_id, public[new_id])
            decision['decision'] = 'revert'
            status, data = reviewer.request('POST', REVIEWS, decision, site.review_token)
            self.assertEqual(status, 200, f'撤销失败: {data}')
            self.assertEqual(data.get('status'), 'reverted')
            reverted = self.fetch(Session(site))
            self.assertNotIn(new_id, reverted)
            self.assertIn(old_id, reverted)
            self.assert_same_area(original, [reverted[old_id]])
            self.assertEqual(reverted[old_id]['geometry'], original['geometry'])
            public_reverted = self.fetch(Session(site), '/api/features?year=2026&level=county&province=440000')
            self.assertNotIn(new_id, public_reverted)
            self.assert_same_area(original, [public_reverted[old_id]])


if __name__ == '__main__':
    unittest.main(verbosity=2)
