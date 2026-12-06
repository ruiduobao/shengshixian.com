"""Run locally with `python tests/test_map_browser.py` (Playwright and Edge/Chrome)."""

import functools
import hashlib
import json
import math
import os
import re
import shutil
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None

ROOT = Path(__file__).resolve().parents[1]
SCREENSHOTS = os.environ.get('CTA_MAP_TEST_SCREENSHOTS')
A = [[100, 30, 10], [104, 30, 20], [104, 34, 30], [100, 34, 40], [100, 30, 10]]
B = [[104, 30], [104.4, 29.7], [107, 30], [107, 34], [104, 34], [104, 30]]
HOLE = [[102.7, 32], [103.3, 32], [103.3, 33], [102.7, 33], [102.7, 32]]
MAP_FEATURE = {'id': 'a', 'name': '测试区', 'geometry': {'type': 'Polygon', 'coordinates': [A]}}
NEIGHBOR = {'id': 'b', 'name': '邻区', 'geometry': {'type': 'Polygon', 'coordinates': [B]}}


def fixture(name):
    if name == 'tiles':
        return '''<!doctype html><meta charset="utf-8"><div id="map"></div>
            <script type="module">
              import { mountBasemap } from '/assets/basemap.js';
              const requests = [];
              const src = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, 'src');
              Object.defineProperty(HTMLImageElement.prototype, 'src', {
                ...src,
                set(url) {
                  requests.push(new URL(url).pathname.match(/(\\d+\\/\\d+\\/\\d+)\\.jpg$/)[1]);
                },
              });
              const basemap = mountBasemap(document.querySelector('#map'), { worldSize: 4096, onChange: () => draw() });
              const draw = (left = -1124, top = -624, interacting = false) => basemap.render({
                scale: 1, viewport: [1000, 800], interacting,
                toWorld: ([x, y]) => [x + left, y + top], toScreen: ([x, y]) => [x - left, y - top],
              });
              window.tiles = { requests, draw, set: basemap.set };
              basemap.set('sentinel');
            </script>'''
    case = {
        'triangle': {'type': 'Polygon', 'coordinates': [[A[0], A[1], A[2], A[0]]]},
        'hole': {'type': 'Polygon', 'coordinates': [A, HOLE]},
        'multipart': {'type': 'MultiPolygon', 'coordinates': [[A], [[
            [105, 34.5], [106, 34.5], [106, 35], [105, 35], [105, 34.5],
        ]]]},
        'invalid': {'type': 'Polygon', 'coordinates': [[*A[:-1], [100, 30, 0]]]},
        'concave': {'type': 'Polygon', 'coordinates': [[
            [100, 30], [104, 30], [104, 34], [103, 34], [103, 31], [102, 31], [102, 34], [100, 34], [100, 30],
        ]]},
    }.get(name, MAP_FEATURE['geometry'])
    dataset = {'features': [{**MAP_FEATURE, 'geometry': case}, NEIGHBOR], 'bounds': [97, 28, 109, 36]}
    if name == 'empty':
        dataset['features'] = []
    return '''<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
        <title>CTAmap editing test</title>
        <style>body{margin:0} #map{height:calc(100dvh - 35px)}</style>
        <button id="replay">回放初始边界</button><div id="map"></div>
        <script type="module">
          import { mountMap } from '/assets/map.js';
          const data = ''' + json.dumps(dataset) + ''';
          const changes = [];
          const map = mountMap(document.querySelector('#map'), {
            dataset: data, basemapControl: false,
            onEdit(id, geometry) {
              changes.push({ id, geometry });
              map.setGeometry(id, geometry);
            },
          });
          map.setBasemap('none');
          map.setTool('vertex');
          document.querySelector('#replay').onclick = () => map.setGeometry('a', data.features[0].geometry);
          window.testState = () => ({ a: map.getGeometry('a'), b: map.getGeometry('b'), changes });
        </script>'''


class Handler(SimpleHTTPRequestHandler):
    def translate_path(self, path):
        if path.startswith('/crowd/'):
            resolved = Path(super().translate_path(path)).relative_to(ROOT)
            return str(ROOT.parent / 'shengshixian-web-crowd/docs/.vuepress/public' / resolved)
        return super().translate_path(path)

    def do_GET(self):
        if not self.path.startswith('/map-test/'):
            return super().do_GET()
        body = fixture(self.path.rsplit('/', 1)[1]).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


@unittest.skipIf(sync_playwright is None, 'Playwright is required for browser regressions')
class MapBrowserTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(Handler, directory=ROOT))
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f'http://127.0.0.1:{cls.server.server_port}'
        cls.playwright = sync_playwright().start()
        browser = os.environ.get('CTA_MAP_BROWSER') or shutil.which('msedge') or shutil.which('chromium')
        edge = Path(os.environ.get('ProgramFiles(x86)', 'C:/Program Files (x86)')) / 'Microsoft/Edge/Application/msedge.exe'
        if not browser and edge.is_file():
            browser = str(edge)
        cls.browser = cls.playwright.chromium.launch(executable_path=browser)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.errors = []

    def open_page(self, case='square', *, touch=False, actual=False):
        context = self.browser.new_context(
            viewport={'width': 430 if touch else 1140, 'height': 700}, has_touch=touch, is_mobile=touch)
        self.addCleanup(context.close)
        page = context.new_page()
        page.on('pageerror', lambda error: self.errors.append(str(error)))
        page.goto(f'{self.base}/' if actual else f'{self.base}/map-test/{case}')
        return page

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def screenshot(self, page, name):
        if SCREENSHOTS:
            directory = Path(SCREENSHOTS)
            directory.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=directory / f'{name}.png')

    def state(self, page):
        return page.evaluate('testState()')

    def ring(self, page):
        return self.state(page)['a']['coordinates'][0]

    def handle(self, page, key):
        return page.locator(f'.ctamap-vertex[data-vertex-key="{key}"]')

    def status(self, page):
        return page.locator('.ctamap-edit-status')

    def center(self, locator):
        expect(locator).to_be_visible()
        box = locator.bounding_box()
        return box['x'] + box['width'] / 2, box['y'] + box['height'] / 2

    def screen_point(self, page, lon, lat):
        mercator = math.degrees(math.asinh(math.tan(math.radians(lat))))
        return page.locator('.ctamap-world').evaluate('''(world, [x, y]) => {
          const point = new DOMPoint(x, y).matrixTransform(world.getScreenCTM());
          return [point.x, point.y];
        }''', [lon * 1000, -mercator * 1000])

    def test_keyboard_insert_close_delete_replay_and_zoom(self):
        page = self.open_page()
        world = page.locator('.ctamap-world')
        expect(world).to_have_attribute('transform', re.compile('scale'))
        before_zoom = world.get_attribute('transform')
        page.locator('.ctamap-canvas').press('+')
        expect(world).not_to_have_attribute('transform', before_zoom)
        original_transform = world.get_attribute('transform')
        page.get_by_role('button', name='插入节点').click()
        self.handle(page, '0:0:3').press('Enter')
        expect(self.status(page)).to_contain_text('已在边上插入节点')
        self.assertEqual(self.ring(page)[-2:], [[100, 32, 25], A[0]])
        self.screenshot(page, '01-inserted-closing-edge')
        page.get_by_role('button', name='移动节点').click()
        start = self.handle(page, '0:0:0')
        start.press('Shift+ArrowRight')
        expect(start).to_be_focused()
        self.assertEqual(self.ring(page)[0], self.ring(page)[-1])
        self.assertEqual(self.ring(page)[0][2], 10)
        self.assertNotEqual(self.ring(page)[0], A[0])
        start.press('Delete')
        self.assertEqual(self.ring(page)[0], self.ring(page)[-1])
        self.assertEqual(len(self.ring(page)), 5)
        page.get_by_role('button', name='回放初始边界').click()
        self.assertEqual(len(self.state(page)['changes']), 3)
        self.assertEqual(self.ring(page), A)
        self.assertEqual(world.get_attribute('transform'), original_transform)
        self.assertEqual(self.state(page)['b'], NEIGHBOR['geometry'])

    def test_drag_invalid_release_and_escape_do_not_commit(self):
        page = self.open_page()
        x, y = self.center(self.handle(page, '0:0:0'))
        before = page.locator('.ctamap-selected-boundary').get_attribute('d')
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + 18, y - 10)
        expect(page.locator('.ctamap-selected-boundary')).not_to_have_attribute('d', before)
        page.mouse.move(*self.screen_point(page, 105, 32))
        expect(self.status(page)).to_contain_text('自交')
        expect(page.locator('.ctamap-selected-boundary')).to_have_attribute('d', before)
        self.screenshot(page, '02-self-intersection-preview')
        page.mouse.up()
        self.assertEqual(self.state(page)['changes'], [])
        self.assertEqual(self.ring(page), A)
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + 12, y + 8)
        page.keyboard.press('Escape')
        page.mouse.up()
        expect(page.locator('.ctamap-selected-boundary')).to_have_attribute('d', before)
        self.assertEqual(self.state(page)['changes'], [])

    def test_minimum_invalid_and_empty_explain(self):
        page = self.open_page('triangle')
        self.handle(page, '0:0:0').press('Delete')
        expect(self.status(page)).to_contain_text('至少需要 3 个不同节点')
        self.assertEqual(self.state(page)['changes'], [])
        self.screenshot(page, '03-minimum-node-feedback')
        invalid = self.open_page('invalid')
        self.handle(invalid, '0:0:0').press('ArrowRight')
        expect(self.status(invalid)).to_contain_text('闭合点不一致')
        self.assertEqual(self.state(invalid)['changes'], [])
        empty = self.open_page('empty')
        expect(self.status(empty)).to_contain_text('先选择')

    def test_hole_blocks_unsafe_removal_and_multipart_keeps_other_part(self):
        page = self.open_page('hole')
        self.handle(page, '0:0:2').press('Delete')
        expect(self.status(page)).to_contain_text('内环必须留在外环内')
        self.screenshot(page, '08-interior-ring-protected')
        self.assertEqual(self.state(page)['changes'], [])
        self.assertEqual(self.state(page)['a']['coordinates'][1], HOLE)
        page = self.open_page('concave')
        self.handle(page, '0:0:1').press('Delete')
        expect(self.status(page)).to_contain_text('自交')
        self.assertEqual(self.state(page)['changes'], [])
        self.screenshot(page, '09-crossing-delete-rejected')
        page = self.open_page('multipart')
        other = self.state(page)['a']['coordinates'][1]
        page.get_by_role('button', name='插入节点').click()
        self.handle(page, '0:0:1').press('Enter')
        edited = self.state(page)['a']
        self.assertEqual(len(edited['coordinates'][0][0]), 6)
        self.assertEqual(edited['coordinates'][1], other)
        self.assertEqual(self.state(page)['b'], NEIGHBOR['geometry'])

    def test_snap_toggle_uses_other_feature_without_changing_it(self):
        page = self.open_page()
        button = page.get_by_role('button', name='邻界节点捕捉')
        expect(button).to_have_attribute('aria-pressed', 'false')
        for enabled in [False, True]:
            if enabled:
                button.click()
                expect(button).to_have_attribute('aria-pressed', 'true')
            tx, ty = self.screen_point(page, *B[1])
            sx, sy = self.center(self.handle(page, '0:0:1'))
            page.mouse.move(sx, sy)
            page.mouse.down()
            page.mouse.move(tx + 6, ty - 2)
            page.mouse.up()
            self.assertEqual(self.ring(page)[1][:2] == B[1], enabled)
            self.assertEqual(self.ring(page)[1][2], 20)
            self.assertEqual(self.ring(page)[0], self.ring(page)[-1])
            self.assertEqual(self.state(page)['b'], NEIGHBOR['geometry'])
            expect(self.status(page)).to_contain_text('已捕捉' if enabled else '已移动')
            if enabled:
                self.screenshot(page, '04-snapped-neighbor-unchanged')
            page.get_by_role('button', name='回放初始边界').click()
        button.click()
        expect(button).to_have_attribute('aria-pressed', 'false')
        self.assertEqual(len(self.state(page)['changes']), 2)

    def test_touch_insertion_removal_and_pinch(self):
        page = self.open_page(touch=True)
        page.get_by_role('button', name='插入节点').tap()
        self.handle(page, '0:0:1').tap()
        self.assertEqual(len(self.ring(page)), 6)
        page.get_by_role('button', name='移动节点').tap()
        self.handle(page, '0:0:0').tap()
        expect(page.get_by_role('button', name='删除节点')).to_have_attribute('aria-disabled', 'false')
        self.screenshot(page, '05-touch-selected-vertex')
        page.get_by_role('button', name='删除节点').tap()
        self.assertEqual(len(self.ring(page)), 5)
        self.assertEqual(self.ring(page)[0], self.ring(page)[-1])
        client = page.context.new_cdp_session(page)
        x, y = self.center(self.handle(page, '0:0:0'))
        client.send('Input.dispatchTouchEvent', {'type': 'touchStart', 'touchPoints': [{'x': x, 'y': y}]})
        client.send('Input.dispatchTouchEvent', {'type': 'touchMove', 'touchPoints': [{'x': x + 14, 'y': y + 14}]})
        client.send('Input.dispatchTouchEvent', {'type': 'touchEnd', 'touchPoints': []})
        expect(self.status(page)).to_contain_text('已移动')
        self.assertEqual(len(self.state(page)['changes']), 3)
        self.assertEqual(self.ring(page)[0], self.ring(page)[-1])
        self.screenshot(page, '10-touch-drag-committed')
        x, y = self.center(self.handle(page, '0:0:0'))
        before = page.locator('.ctamap-world').get_attribute('transform')
        for kind, points in [
            ('touchStart', [{'id': 1, 'x': x, 'y': y}]),
            ('touchMove', [{'id': 1, 'x': x - 12, 'y': y - 12}]),
            ('touchStart', [{'id': 1, 'x': x - 12, 'y': y - 12}, {'id': 2, 'x': x - 90, 'y': y - 60}]),
            ('touchMove', [{'id': 1, 'x': x + 26, 'y': y + 28}, {'id': 2, 'x': x - 90, 'y': y - 110}]),
            ('touchEnd', []),
        ]:
            client.send('Input.dispatchTouchEvent', {'type': kind, 'touchPoints': points})
        expect(page.locator('.ctamap-world')).not_to_have_attribute('transform', before)
        self.assertEqual(len(self.state(page)['changes']), 3)
        self.screenshot(page, '06-touch-pinch')

    def test_basemap_starts_at_center_and_skips_intermediate_viewports(self):
        page = self.open_page('tiles')
        page.wait_for_function('window.tiles?.requests.length >= 4')
        self.assertEqual(page.evaluate('tiles.requests.length'), 4)
        self.assertEqual(page.evaluate('tiles.requests[0]'), '4/7/5')
        page.evaluate('tiles.draw(-700, -624, true)')
        page.evaluate('tiles.draw(-400, -624, true)')
        page.evaluate('tiles.draw(-94, -624, true)')
        self.assertEqual(page.evaluate('tiles.requests.length'), 4)
        page.evaluate('tiles.draw(-94, -624)')
        page.wait_for_function('tiles.requests.length >= 8')
        self.assertEqual(page.evaluate('tiles.requests[4]'), '4/7/9')
        self.assertEqual(page.evaluate('tiles.requests.length'), 8)
        page.evaluate('''() => document.querySelector('.ctamap-tile').dispatchEvent(new Event('load'))''')
        expect(page.locator('.ctamap-basemap-credit')).to_contain_text('Copernicus Sentinel data 2022')
        self.assertEqual(page.evaluate('tiles.requests.length'), 9)
        page.evaluate('tiles.set("none")')
        expect(page.locator('.ctamap-tile')).to_have_count(0)
        expect(page.locator('.ctamap-basemap-status')).to_be_hidden()
        self.assertEqual(page.evaluate('tiles.requests.length'), 9)

    def test_scope_loading_keeps_map_interactive_and_blocks_writes(self):
        page = self.browser.new_page(viewport={'width': 1140, 'height': 700})
        self.addCleanup(page.close)
        page.on('pageerror', lambda error: self.errors.append(str(error)))
        page.add_init_script('''
            window.slowRequests = 0;
            window.canceledRequests = 0;
            const fetchSnapshot = window.fetch;
            window.fetch = (url, options) => {
              if (!String(url).endsWith('/02.json')) return fetchSnapshot(url, options);
              window.slowRequests++;
              return new Promise((resolve, reject) => {
                options?.signal?.addEventListener('abort', () => {
                  window.canceledRequests++;
                  reject(options.signal.reason);
                }, { once: true });
              });
            };
        ''')
        directory = '/assets/catalog/local/'
        labels = {'01': '原范围', '02': '慢范围', '03': '新范围', '04': '失败范围', '05': '损坏范围'}
        provinces = [dict(code=code, name=name, url=f'{code}.json', bbox=[97, 28, 109, 36])
                     for code, name in labels.items()]

        def catalog_route(route):
            file = route.request.url.rsplit('/', 1)[-1]
            if file == 'index.json':
                return route.fulfill(json={'schemaVersion': 1, 'years': [{'year': 2025, 'provinces': provinces}]})
            code = file.split('.')[0]
            if code == '04':
                return route.fulfill(status=503)
            feature_id = f'2025-{code}'
            geometry = {'type': 'Point', 'coordinates': [100, 30]} if code == '05' else MAP_FEATURE['geometry']
            route.fulfill(json={'type': 'FeatureCollection', 'features': [{
                'type': 'Feature', 'id': feature_id, 'geometry': geometry,
                'properties': {'featureId': feature_id, 'code': code, 'name': labels[code]},
            }]})

        page.route(f'**{directory}*', catalog_route)
        page.goto(f'{self.base}/?year=2025&province=01')
        location = page.locator('#map-location')
        select = page.locator('#snapshot-province')
        feedback = page.locator('#map-scope-feedback')
        edit = page.get_by_role('button', name='编辑边界节点')
        world = page.locator('.ctamap-world')
        expect(location).to_contain_text('原范围')
        expect(edit).to_be_enabled()
        select.select_option('02')
        expect(feedback).to_contain_text('慢范围')
        expect(location).to_contain_text('原范围')
        expect(edit).to_be_disabled()
        expect(select).to_be_enabled()
        before = world.get_attribute('transform')
        page.get_by_role('button', name='放大').click()
        expect(world).not_to_have_attribute('transform', before)
        select.select_option('04')
        expect(feedback).to_have_attribute('data-error', 'true')
        expect(location).to_contain_text('原范围')
        expect(select).to_have_value('01')
        expect(edit).to_be_enabled()
        select.select_option('02')
        expect(feedback).to_contain_text('慢范围')
        select.select_option('03')
        expect(location).to_contain_text('新范围')
        expect(feedback).to_be_hidden()
        expect(edit).to_be_enabled()
        expect(world.locator('[data-feature-id="2025-03"]')).to_have_count(1)
        self.assertEqual(page.evaluate('[slowRequests, canceledRequests]'), [2, 2])

        select.select_option('05')
        expect(feedback).to_contain_text('有效的多边形几何')
        expect(location).to_contain_text('新范围')
        expect(select).to_have_value('03')
        expect(world.locator('[data-feature-id="2025-03"]')).to_have_count(1)
        expect(edit).to_be_enabled()

        page.set_viewport_size({'width': 430, 'height': 700})
        drawer_button = page.get_by_role('button', name='图层工作区')
        backdrop = page.locator('#catalog-backdrop')
        drawer_button.click()
        expect(backdrop).to_be_visible()
        select.select_option('02')
        expect(backdrop).to_be_hidden()
        expect(feedback).to_contain_text('慢范围')
        expect(edit).to_be_disabled()
        drawer_button.click()
        select.select_option('03')
        expect(feedback).to_be_hidden()
        expect(location).to_contain_text('新范围')
        self.assertEqual(page.evaluate('[slowRequests, canceledRequests]'), [3, 3])

    def test_actual_preview_starts_editor_and_updates_selected_boundary(self):
        page = self.open_page(actual=True)
        page.get_by_role('button', name='编辑边界节点').click()
        expect(page.get_by_role('button', name='移动节点')).to_be_visible()
        page.get_by_role('button', name='插入节点').click()
        marker = page.locator('.ctamap-vertex--insert').first
        expect(marker).to_be_visible()
        boundary = page.locator('.ctamap-selected-boundary')
        before = boundary.get_attribute('d')
        marker.click()
        expect(boundary).not_to_have_attribute('d', before)
        expect(self.status(page)).to_contain_text('已在边上插入节点')
        self.screenshot(page, '07-actual-map-editor')

    def test_local_related_pending_opens_with_draft_guard_and_excludes_current_proposal(self):
        page = self.browser.new_page(viewport={'width': 1140, 'height': 700})
        self.addCleanup(page.close)
        page.on('pageerror', lambda error: self.errors.append(str(error)))
        page.goto(f'{self.base}/?year=2026&province=yibin', wait_until='domcontentloaded')
        inspector = page.locator('#inspector')
        new = inspector.locator('[data-action="new"]')
        expect(new).to_be_enabled(timeout=15000)
        page.locator('#search').fill('南溪区')
        page.locator('#results [data-feature="511503"]').click()
        new.click()
        related = inspector.locator('#related-pending')
        proposal = related.get_by_role('button', name='查看 南溪区局部边界校订')
        expect(proposal).to_be_visible()
        note = inspector.locator('#draft-note')
        note.fill('正在核对档案')
        dialog = page.locator('#leave-dialog')
        proposal.click()
        expect(dialog).to_be_visible()
        dialog.get_by_role('button', name='继续编辑').click()
        expect(note).to_have_value('正在核对档案')
        proposal.click()
        dialog.get_by_role('button', name='放弃更改').click()
        expect(inspector.get_by_role('heading', name='南溪区局部边界校订')).to_be_visible()
        inspector.locator('[data-action="revise"]').click()
        expect(related).to_have_text('暂无其他待审提案。')

    def test_online_related_pending_lookup_is_public_nonblocking_and_discards_late_results(self):
        page = self.browser.new_page(viewport={'width': 1140, 'height': 700})
        self.addCleanup(page.close)
        page.on('pageerror', lambda error: self.errors.append(str(error)))
        page.add_init_script('''
            const realFetch = window.fetch;
            window.fetch = (url, options) => {
              // Keep the intercepted response deliverable even after the old editor aborts it.
              const target = new URL(url, location.href);
              if (target.pathname !== '/api/proposals' || !target.searchParams.has('featureId')) {
                return realFetch(url, options);
              }
              return realFetch(url, { ...options, signal: undefined }).then((response) => {
                const parse = response.json.bind(response);
                response.json = async () => {
                  const data = await parse();
                  if (data.proposals.some((entry) => entry.id === 'late')) {
                    setTimeout(() => { window.latePendingReplyConsumed = true; }, 0);
                  }
                  return data;
                };
                return response;
              });
            };
        ''')
        shard = (ROOT / 'assets/catalog/demo/shards/2026/110000.geojson').read_bytes()
        features = {feature['id']: feature for feature in json.loads(shard)['features']}
        requests, held = [], []

        def api_route(route):
            url = urlsplit(route.request.url)
            query = parse_qs(url.query)
            if url.path == '/api/config':
                return route.fulfill(json={'postingMode': 'local'})
            if url.path == '/api/years/2026/changes':
                return route.fulfill(json={'year': 2026, 'provinceCode': '110000', 'revision': 'fixture', 'changes': [],
                                           'baseline': {'sha256': hashlib.sha256(shard).hexdigest(), 'count': len(features)}})
            if url.path.startswith('/api/years/2026/features/'):
                feature = features[url.path.rsplit('/', 1)[-1]]
                return route.fulfill(json={'version': {'version': 1, 'feature': feature}})
            if url.path == '/api/proposals':
                feature_id = query.get('featureId', [None])[0]
                if feature_id:
                    requests.append((query, route.request.headers.get('authorization')))
                    if len(requests) == 1:
                        held.append(route)
                        return
                    return route.fulfill(json={'proposals': [
                        {'id': 'hidden', 'year': 2026, 'featureId': feature_id, 'status': 'draft', 'title': '私密草案'},
                        {'id': 'old-year', 'year': 2017, 'featureId': feature_id, 'status': 'pending', 'title': '旧年份待审'},
                        {'id': 'other-feature', 'year': 2026, 'featureId': 'elsewhere', 'status': 'pending', 'title': '其他要素待审'},
                    ]})
                return route.fulfill(json={'proposals': []})
            return route.fulfill(status=404)

        page.route('**/api/**', api_route)
        page.goto(f'{self.base}/?mode=online&year=2026&province=110000', wait_until='domcontentloaded')
        inspector = page.locator('#inspector')
        new = inspector.locator('[data-action="new"]')
        expect(new).to_be_enabled(timeout=15000)
        new.click()
        related = inspector.locator('#related-pending')
        expect(related).to_have_text('正在读取待审提案…')
        note = inspector.locator('#draft-note')
        note.fill('异步查询期间仍可编辑')
        expect(note).to_have_value('异步查询期间仍可编辑')
        inspector.locator('[data-action="leave-edit"]').click()
        page.locator('#leave-dialog [value="discard"]').click()
        new.click()
        expect(related).to_have_text('暂无其他待审提案。')
        self.assertEqual(len(requests), 2)
        first_query, _ = requests[0]
        feature_id = first_query['featureId'][0]
        self.assertIn(feature_id, features)
        for query, authorization in requests:
            self.assertEqual((query['year'], query['featureId'], query['status']), (['2026'], [feature_id], ['pending']))
            self.assertIsNone(authorization)
        note.fill('新工作稿')
        held[0].fulfill(json={'proposals': [
            {'id': 'late', 'year': 2026, 'featureId': feature_id, 'status': 'pending', 'title': '迟到的待审提案'},
        ]})
        page.wait_for_function('window.latePendingReplyConsumed')
        expect(related).to_have_text('暂无其他待审提案。')
        expect(note).to_have_value('新工作稿')
        expect(note).to_be_focused()

    def test_saved_geometry_replay_concurrent_revision_and_review_rework(self):
        page = self.open_page(actual=True)
        inspector = page.locator('#inspector')
        action = lambda name: inspector.locator(f'[data-action="{name}"]')
        boundary = page.locator('.ctamap-selected-boundary')
        action('new').click()
        baseline = boundary.get_attribute('d')
        page.get_by_role('button', name='插入节点').click()
        page.locator('.ctamap-vertex--insert').first.click()
        revised = boundary.get_attribute('d')
        self.assertNotEqual(revised, baseline)
        action('save').click()
        expect(inspector.locator('#draft-state')).to_have_text('已保存')
        action('undo').click()
        expect(boundary).to_have_attribute('d', baseline)
        expect(inspector.locator('#draft-state')).to_have_attribute('data-dirty', 'true')
        action('redo').click()
        expect(boundary).to_have_attribute('d', revised)
        expect(inspector.locator('#draft-state')).to_have_text('已保存')
        action('restore-base').click()
        action('save').click()
        expect(inspector.locator('#draft-state')).to_have_text('已保存')
        action('undo').click()
        expect(boundary).to_have_attribute('d', revised)
        action('redo').click()
        expect(boundary).to_have_attribute('d', baseline)
        action('undo').click()
        action('save').click()
        expect(inspector.locator('#draft-state')).to_have_text('已保存')

        second = page.context.new_page()
        second.on('pageerror', lambda error: self.errors.append(str(error)))
        second.goto(f'{self.base}/')
        expect(second.locator('#inspector [data-action="new"]')).to_be_enabled(timeout=15000)
        second.locator('#all-proposals').click()
        draft = second.locator('#inspector .queue-item').filter(has_text='草案')
        expect(draft).to_be_visible(timeout=15000)
        draft.click()
        second.locator('#inspector [data-action="edit-submit"]').click()
        second.locator('#draft-title').fill('另一页面校订标题')
        second.locator('#inspector [data-action="save"]').click()
        expect(second.locator('#draft-state')).to_have_text('已保存')
        page.locator('#draft-note').fill('本页补充依据')
        action('check-editing').click()
        expect(inspector.get_by_role('heading', name=re.compile('最新提案'))).to_be_visible()
        expect(page.locator('#draft-note')).to_have_value('本页补充依据')
        expect(action('save')).to_be_disabled()
        action('keep-proposal-work').click()
        expect(page.locator('#draft-title')).to_have_value('另一页面校订标题')
        expect(boundary).to_have_attribute('d', revised)
        action('submit').click()
        expect(inspector).to_contain_text('待审核')
        action('reject').click()
        dialog = page.locator('#decision-dialog')
        dialog.locator('#dialog-note').fill('请补充档案编号')
        dialog.locator('[value="ok"]').click()
        expect(inspector).to_contain_text('请补充档案编号')
        action('edit-submit').click()
        page.locator('#draft-note').fill('已补充档案编号')
        action('submit').click()
        expect(inspector).to_contain_text('待审核')
        action('accept').click()
        dialog.locator('[value="ok"]').click()
        expect(inspector).to_contain_text('已采纳')
        expect(inspector.get_by_text('请补充档案编号', exact=True)).to_be_visible()
        action('proposal-base-version').click()
        expect(boundary).to_have_attribute('d', baseline)
        expect(action('restore-version')).to_be_visible()
        action('restore-version').click()
        expect(boundary).to_have_attribute('d', baseline)
        action('save').click()
        expect(inspector.locator('#draft-state')).to_have_text('已保存')
        action('leave-edit').click()
        page.once('dialog', lambda confirmation: confirmation.accept())
        action('void').click()
        expect(inspector).to_contain_text('作者作废草案')

    def test_current_geojson_import_is_scoped_undoable_and_geometry_only(self):
        page = self.open_page(actual=True)
        inspector = page.locator('#inspector')
        expect(inspector).to_contain_text('2026-01-01')
        expect(inspector).to_contain_text('历史观测对照')

        def download(label):
            with page.expect_download() as downloaded:
                inspector.get_by_role('button', name=label).click()
            return json.loads(downloaded.value.path().read_text(encoding='utf-8'))

        original = download('导出当前 GeoJSON')
        self.assertEqual(original['ctamap']['dataset'], 'local-legacy')
        self.assertEqual(original['ctamap']['featureId'], original['id'])
        self.assertEqual(original['ctamap']['kind'], 'current')
        inspector.get_by_role('button', name='编辑此边界').click()
        file_input = inspector.locator('#draft-geojson')
        draft_status = inspector.locator('#draft-state')
        boundary = page.locator('.ctamap-selected-boundary')
        before = boundary.get_attribute('d')
        [x, y, *_] = original['geometry']['coordinates'][0][0] if original['geometry']['type'] == 'Polygon' else \
            original['geometry']['coordinates'][0][0][0]
        ring = [[x, y], [x + .02, y], [x + .02, y + .02], [x, y + .02], [x, y]]
        changed = {**original, 'properties': {**original['properties'], 'name': '错误覆盖测试'},
                   'geometry': {'type': 'Polygon', 'coordinates': [ring]}}

        def upload(contents):
            file_input.set_input_files({'name': 'edit.geojson', 'mimeType': 'application/geo+json',
                                        'buffer': json.dumps(contents).encode()})

        upload({**changed, 'id': 'another-feature'})
        expect(page.locator('#notice')).to_contain_text('与当前要素不符')
        expect(draft_status).to_have_attribute('data-dirty', 'false')
        expect(boundary).to_have_attribute('d', before)
        upload({'type': 'FeatureCollection', 'features': [changed, changed]})
        expect(page.locator('#notice')).to_contain_text('含一个要素')
        expect(draft_status).to_have_attribute('data-dirty', 'false')
        gis_feature = {key: value for key, value in changed.items() if key != 'ctamap'}
        upload({'type': 'FeatureCollection', 'features': [{**gis_feature, 'id': 42}]})
        expect(draft_status).to_have_attribute('data-dirty', 'true')
        expect(boundary).not_to_have_attribute('d', before)
        exported = download('导出工作稿 GeoJSON')
        self.assertEqual(exported['ctamap']['status'], 'unsaved')
        self.assertEqual(exported['geometry'], changed['geometry'])
        self.assertEqual(exported['properties'], original['properties'])
        inspector.get_by_role('button', name='撤销').click()
        expect(draft_status).to_have_attribute('data-dirty', 'false')
        expect(boundary).to_have_attribute('d', before)
        inspector.get_by_role('button', name='重做').click()
        expect(draft_status).to_have_attribute('data-dirty', 'true')
        inspector.get_by_role('button', name='提交审核').click()
        expect(inspector).to_contain_text('待审核')
        proposal = download('导出提案 GeoJSON')
        self.assertEqual(proposal['ctamap']['status'], 'pending')
        self.assertEqual(proposal['geometry'], changed['geometry'])

    def test_lifecycle_draft_is_downloaded_without_touching_feature(self):
        page = self.open_page(actual=True)
        inspector = page.locator('#inspector')
        boundary = page.locator('.ctamap-selected-boundary')
        before = boundary.get_attribute('d')
        inspector.get_by_text('起草沿革提案').click()
        form = inspector.locator('#lifecycle-draft')
        form.locator('[name=eventType]').select_option('merge')
        form.locator('[name=before]').fill('甲区\n乙区')
        form.locator('[name=after]').fill('甲区')
        form.locator('[name=reason]').fill('档案核对')
        form.locator('[name=evidenceLocator]').fill('批复第二条')
        button = form.get_by_role('button', name='下载沿革提案 JSON')
        form.locator('[name=evidenceUrl]').fill('https://example.org/doc?token=private')
        button.click()
        expect(form.get_by_role('status')).to_contain_text('无凭证')
        form.locator('[name=evidenceUrl]').fill('https://www.gov.cn/doc')
        with page.expect_download() as downloaded:
            button.click()
        draft = json.loads(downloaded.value.path().read_text(encoding='utf-8'))
        self.assertEqual(draft['kind'], 'ctamap_lifecycle_review_draft')
        self.assertEqual(draft['before'], ['甲区', '乙区'])
        self.assertEqual(draft['after'], ['甲区'])
        self.assertIsNone(draft['effective_date'])
        expect(boundary).to_have_attribute('d', before)

    def test_crowd_deep_link_selects_only_matching_snapshot_target(self):
        page = self.open_page(actual=True)
        link = page.get_by_role('link', name='打开众包工作台')
        fragment = link.get_attribute('href').split('#', 1)[1]
        feature_id = page.evaluate('(fragment) => new URLSearchParams(fragment).get("feature")', fragment)
        page.goto(f'{self.base}/crowd/#{fragment}')
        expect(page.locator('#editor-target')).to_contain_text('请导入包含该要素的正式快照')
        expect(page.locator('#generate')).to_be_disabled()
        feature = {'feature_id': feature_id, 'year': 2026, 'entity_id': 'target-entity',
                   'old_geometry_sha256': 'a' * 64, 'values': {'备注': '原值'}}

        def upload(features):
            snapshot = {'schema_version': 1, 'base_revision': 1, 'features': features}
            page.locator('#snapshot-file').set_input_files({'name': 'snapshot.json', 'mimeType': 'application/json',
                                                            'buffer': json.dumps(snapshot).encode()})

        upload([{**feature, 'year': 2025}])
        expect(page.locator('#editor-target')).to_contain_text('没有该记录')
        expect(page.locator('#feature')).to_have_value('')
        upload([{**feature, 'feature_id': 'other'}, feature])
        expect(page.locator('#editor-target')).to_contain_text('已从快照选中')
        expect(page.locator('#feature')).to_have_value(feature_id)
        expect(page.locator('#old-value')).to_have_text('原值')
        expect(page.locator('#issue-actions')).to_be_hidden()

    def test_actual_mobile_editor_can_insert_at_initial_view(self):
        page = self.open_page(actual=True, touch=True)
        page.get_by_role('button', name='编辑边界节点').tap()
        page.get_by_role('button', name='插入节点').tap()
        marker = page.locator('.ctamap-vertex--insert').first
        expect(marker).to_be_visible()
        boundary = page.locator('.ctamap-selected-boundary')
        before = boundary.get_attribute('d')
        marker.tap()
        expect(boundary).not_to_have_attribute('d', before)
        expect(self.status(page)).to_contain_text('已在边上插入节点')
        self.screenshot(page, '11-actual-mobile-inserted')

    def test_mobile_catalog_traps_keyboard_and_returns_focus(self):
        page = self.open_page(actual=True, touch=True)
        page.set_viewport_size({'width': 390, 'height': 844})
        expect(page.locator('#workspace-state')).to_have_attribute('data-state', 'local')
        opener = page.locator('#mobile-layers')
        close = page.locator('#hide-layers')
        opener.press('Enter')
        expect(page.get_by_role('dialog', name='图层工作区')).to_be_visible()
        expect(close).to_be_focused()
        page.keyboard.press('Shift+Tab')
        expect(close).not_to_be_focused()
        page.keyboard.press('Tab')
        expect(close).to_be_focused()
        for key in ('Tab', 'Shift+Tab'):
            for _ in range(20):
                page.keyboard.press(key)
                expect(page.locator('#catalog :focus')).to_have_count(1)
        self.screenshot(page, '12-mobile-catalog-focus')
        page.keyboard.press('Escape')
        expect(opener).to_have_attribute('aria-expanded', 'false')
        expect(opener).to_be_focused()
        expect(page.get_by_role('button', name='选择要素')).to_be_enabled()
        opener.press('Enter')
        close.press('Enter')
        expect(opener).to_be_focused()

    def test_catalog_restores_desktop_focus_across_breakpoint(self):
        page = self.open_page(actual=True)
        expect(page.locator('#workspace-state')).to_have_attribute('data-state', 'local')
        opener = page.locator('#mobile-layers')
        search = page.locator('#search')
        page.set_viewport_size({'width': 800, 'height': 844})
        opener.press('Enter')
        expect(page.locator('#hide-layers')).to_be_focused()
        page.set_viewport_size({'width': 801, 'height': 844})
        expect(page.locator('#catalog')).to_be_visible()
        expect(page.locator('#catalog-backdrop')).to_be_hidden()
        expect(search).to_be_focused()
        expect(page.get_by_role('button', name='选择要素')).to_be_enabled()
        page.set_viewport_size({'width': 800, 'height': 844})
        expect(page.locator('#catalog')).to_be_hidden()
        expect(opener).to_be_focused()


if __name__ == '__main__':
    unittest.main(verbosity=2)
