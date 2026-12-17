#!/usr/bin/env python3
"""Isolated acceptance for historical changes and adjacent-year snapshot diffs.

Run against an isolated D-drive Vite output directory:
    python -B qa/e2e/changes_browser.py --dist D:/path/to/isolated-build [--headed]
Add --diff-hunnan to check the 2015 浑南区 snapshot difference.

The script owns the loopback server and a throw-away proposal database. It
blocks non-GET browser requests and off-origin traffic, never seeds proposals,
never uses an existing server, and does not build or change project data.
Snapshot differences are descriptive data and are not historical events.
Exit status: 0 all checks passed, 1 a check failed, 2 incomplete or blocked.
Each run retains its own D-drive temporary database, logs, and screenshots.
Screenshots need visual inspection.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from harness import IsolatedSite, PageLog, attach_monitors, layout_issues

ROOT = HERE.parents[1]
INDEX = ROOT / 'public/changes/index.json'
DIST = ROOT / 'dist'
SHOTS = None  # Assigned to the isolated run directory before opening a browser.
DIFFS = ROOT / 'public/changes/diffs'


@contextlib.contextmanager
def temp_on_d():
    root = ROOT / 'qa/.run'
    require(root.drive.upper() == 'D:', 'temporary files must be on D:')
    root.mkdir(parents=True, exist_ok=True)
    temp = Path(tempfile.mkdtemp(prefix='changes-browser-temp-', dir=str(root)))
    previous = {key: os.environ.get(key) for key in ('TEMP', 'TMP', 'TMPDIR')}
    previous_tempdir = tempfile.tempdir
    for key in previous:
        os.environ[key] = str(temp)
    tempfile.tempdir = str(temp)
    print('retained process temp directory:', temp)
    try:
        yield
    finally:
        tempfile.tempdir = previous_tempdir
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@contextlib.contextmanager
def prepare_run(site):
    global SHOTS
    require(site.temp_dir is not None and site.temp_dir.drive.upper() == 'D:',
            'isolated run must be on D:')
    SHOTS = site.temp_dir / 'screenshots'
    temp = site.temp_dir / 'browser-temp'
    temp.mkdir()
    previous = {key: os.environ.get(key) for key in ('TEMP', 'TMP', 'TMPDIR')}
    previous_tempdir = tempfile.tempdir
    for key in previous:
        os.environ[key] = str(temp)
    tempfile.tempdir = str(temp)
    print('retained run directory:', site.temp_dir)
    try:
        yield
    finally:
        tempfile.tempdir = previous_tempdir
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class Blocked(Exception):
    pass


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def diff_preflight():
    paths = sorted(DIFFS.glob('[0-9][0-9][0-9][0-9].json'))
    if not paths:
        raise Blocked('年度快照差异文件尚未生成')
    counts = {}
    for path in paths:
        year = int(path.stem)
        data = read_json(path)
        require(isinstance(data, list), f'{path.name}: expected array')
        seen = set()
        for item in data:
            require(isinstance(item, dict) and str(item.get('id', '')).startswith('diff-'),
                    f'{path.name}: invalid record/id')
            require(item['id'] not in seen, f'{path.name}: duplicate id {item["id"]}')
            seen.add(item['id'])
            require(item.get('year') == year, f'{path.name}: wrong year')
            kind = item.get('type')
            require(kind in ('added', 'removed', 'name', 'code', 'geometry'),
                    f'{path.name}: invalid type {kind!r}')
            require('非行政事件' in str(item.get('source', '')), f'{path.name}: missing provenance')
            before, after = item.get('before'), item.get('after')
            require((isinstance(before, dict)) == (kind != 'added') and
                    (isinstance(after, dict)) == (kind != 'removed'), f'{path.name}: invalid sides')
            for side, obj, target in [('before', before, year - 1), ('after', after, year)]:
                if obj is not None:
                    require(str(obj.get('year')) == str(target) and obj.get('featureId') and
                            obj.get('level') in ('province', 'prefecture', 'county') and
                            re.fullmatch(r'\d{6}', str(obj.get('provinceCode', ''))),
                            f'{path.name}: invalid {side} locator')
        if year == 1949:
            require(not data, '1949 baseline must be empty')
        counts[year] = len(data)
    print(f'PASS 年度差异数据结构: {len(paths)} files, {sum(counts.values())} records')
    missing = sorted(set(range(1949, 2027)) - set(counts))
    if missing:
        print(f'BLOCKED 年度差异尚未齐备: {missing}')
    return bool(missing)


def select_sample(data):
    if not isinstance(data, list):
        raise Blocked('事件索引必须是数组')
    for event in data:
        if not isinstance(event, dict):
            continue
        title = str(event.get('title') or event.get('name') or '').strip()
        year = str(event.get('year') or '')
        if (title and re.fullmatch(r'\d{4}', year) and event.get('id') and
                all(isinstance(event.get(k), dict) and event[k].get('featureId') and
                    event[k].get('level') in ('province', 'prefecture', 'county') and
                    re.fullmatch(r'\d{6}', str(event[k].get('provinceCode', ''))) and
                    re.fullmatch(r'\d{4}', str(event[k].get('year', '')))
                    for k in ('before', 'after')) and
                str(event['before']['year']) != year):
            return event
    raise Blocked('事件索引没有可用于前后几何核验的双侧定位记录')


def polygons(g):
    typ = g.get('type')
    if typ == 'Polygon':
        return [g['coordinates']]
    if typ == 'MultiPolygon':
        return g['coordinates']
    if typ == 'GeometryCollection':
        return [p for child in g['geometries'] for p in polygons(child)]
    raise AssertionError(f'unsupported geometry: {typ}')


def project(lon, lat):
    rad = math.pi / 180
    n = (math.sin(25 * rad) + math.sin(47 * rad)) / 2
    c = math.cos(25 * rad) ** 2 + 2 * n * math.sin(25 * rad)
    rho0 = math.sqrt(max(0, c - 2 * n * math.sin(35 * rad))) / n
    phi = max(-math.pi / 2 + .001, min(math.pi / 2 - .001, lat * rad))
    rho = math.sqrt(max(0, c - 2 * n * math.sin(phi))) / n
    theta = n * (lon * rad - 105 * rad)
    return rho * math.sin(theta) * 6371.0088, (rho * math.cos(theta) - rho0) * 6371.0088


def verify_geometry(page, site, event):
    for side in ('before', 'after'):
        item = event[side]
        params = {'year': str(item['year']), 'level': item['level'],
                  'province': 'all' if item['level'] == 'province' else str(item['provinceCode'])}
        status, collection = site.request('GET', '/api/features?' + urlencode(params), timeout=90)
        require(status == 200 and isinstance(collection, dict) and collection.get('type') == 'FeatureCollection',
                f'{side} feature API failed: {status}')
        matches = [f for f in collection.get('features', []) if
                   str(f.get('properties', {}).get('featureId')) == str(item['featureId']) and
                   str(f.get('properties', {}).get('provinceCode')) == str(item['provinceCode'])]
        require(len(matches) == 1, f'{side} expected one original feature, got {len(matches)}')
        rings = [r for p in polygons(matches[0]['geometry']) for r in p]
        expected = [project(float(pt[0]), float(pt[1])) for ring in rings for pt in ring]
        path = page.locator(f'.change-map .{side}-shape')
        path.wait_for(timeout=45000)
        d = path.get_attribute('d') or ''
        chunks = re.findall(r'M([^MZ]+)Z', d)
        require(len(chunks) == len(rings), f'{side}: rendered ring count differs from source')
        nums = [float(n) for n in re.findall(r'[-+]?(?:\d*\.\d+|\d+\.?\d*)(?:[eE][-+]?\d+)?', d)]
        require(len(nums) == 2 * len(expected), f'{side}: rendered coordinate count differs')
        require(all(math.isclose(v, expected[i // 2][i % 2], rel_tol=1e-10, abs_tol=1e-7)
                    for i, v in enumerate(nums)), f'{side}: rendered coordinates differ from source')
        require([len(re.findall(r'[-+]?(?:\d*\.\d+|\d+\.?\d*)(?:[eE][-+]?\d+)?', chunk)) // 2
                 for chunk in chunks] == [len(r) for r in rings], f'{side}: ring boundaries differ')
        print(f'PASS {side} shape matches original feature ({len(expected)} coordinates)')


def snap(page, name):
    require(SHOTS is not None, 'isolated screenshot directory not configured')
    SHOTS.mkdir(parents=True, exist_ok=True)
    path = SHOTS / f'{name}.png'
    page.screenshot(path=str(path), full_page=True)
    print('screenshot:', path)


def guard(ctx, base):
    origin = urlsplit(base)
    def route_request(route, request):
        url = urlsplit(request.url)
        if request.method in ('GET', 'HEAD') and url.scheme in ('http', 'https') and \
                (url.scheme, url.hostname, url.port) == (origin.scheme, origin.hostname, origin.port):
            route.continue_()
        else:
            route.abort()
    ctx.route('**/*', route_request)


def query(url):
    return parse_qs(urlsplit(url).query, keep_blank_values=True)


def verify_map_controls(page):
    """Both original boundaries share one viewport and remain independently controllable."""
    map_section = page.locator('.detail-panel .change-map')
    svg = map_section.locator('svg.map')
    require(svg.is_visible(), 'comparison map is not visible')
    require(svg.locator('.before-shape').count() == 1 and svg.locator('.after-shape').count() == 1,
            'both boundaries must appear in the same map')
    initial = svg.get_attribute('viewBox')
    for side, name in (('before', '旧'), ('after', '新')):
        toggle = map_section.get_by_role('button', name=f'隐藏{name}边界')
        require(toggle.get_attribute('aria-pressed') == 'true', f'{side} layer not enabled')
        toggle.click()
        require(svg.locator(f'.{side}-shape').count() == 0 and
                svg.locator(f'.{"after" if side == "before" else "before"}-shape').count() == 1,
                f'{side} layer toggle changed the wrong boundary')
        require(svg.get_attribute('viewBox') == initial, 'layer toggle changed the shared extent')
        map_section.get_by_role('button', name=f'显示{name}边界').click()
        require(svg.locator(f'.{side}-shape').count() == 1, f'{side} layer did not return')
    map_section.get_by_role('button', name='放大地图').click()
    require(svg.get_attribute('viewBox') != initial, 'zoom did not change map extent')
    map_section.get_by_role('button', name='恢复共同视野').click()
    require(svg.get_attribute('viewBox') == initial, 'reset did not restore shared extent')


def verify_main_map_location(page, event, label):
    require(page.locator('.atlas').is_visible() and page.locator('.detail-panel').is_visible(),
            'main atlas and change detail must be displayed together')
    require(str(event['before']['year']) != str(event['year']),
            'sample must distinguish the event year from the old map year')
    for side in ('before', 'after'):
        item = event[side]
        page.evaluate('() => { window.__changesQaDocument = true }')
        page.locator(f'.change-map .layer.{side} a.atlas-link').click()
        page.wait_for_function('([id, year]) => { const q = new URL(location.href).searchParams; '
                               'return q.get("featureId") === id && '
                               '(q.get("mapYear") || q.get("year")) === year }',
                               arg=[str(item['featureId']), str(item['year'])], timeout=45000)
        require(page.evaluate('() => window.__changesQaDocument === true'),
                f'{side} location navigated away instead of updating the main map')
        params = query(page.url)
        require(params.get('year') == [str(event['year'])] and
                params.get('id') == [str(event['id'])] and
                params.get('level') == [str(item['level'])] and
                params.get('province') == [str(item['provinceCode'])],
                f'{side} location lost the record or locator: {page.url}')
        if str(item['year']) != str(event['year']):
            require(params.get('mapYear') == [str(item['year'])], 'different map year was not preserved')
        page.locator('.map__units .unit.is-selected').wait_for(timeout=45000)
        require(page.locator('.map__units .unit.is-selected').count() == 1 and
                page.locator('.map__outlines .outline--selected').count() == 1,
                f'{side} feature is not highlighted on the main map')
        require(not page.locator('aside.detail[aria-label="区划详情"]').is_visible(),
                'ordinary detail drawer obscures the changes panel')
        require(page.locator('.detail-panel h2').inner_text().strip() ==
                str(event.get('title') or event.get('name')).strip(), 'location lost change detail')
        snap(page, f'{label}-atlas-{side}')
        page.reload(wait_until='domcontentloaded')
        page.locator('.detail-panel h2').wait_for(timeout=30000)
        page.locator('.map__units .unit.is-selected').wait_for(timeout=45000)
        require(page.locator('.map__outlines .outline--selected').count() == 1 and
                not page.locator('aside.detail[aria-label="区划详情"]').is_visible(),
                f'{side} highlight or hidden detail drawer not restored')
        require(query(page.url).get('id') == [str(event['id'])] and
                query(page.url).get('year') == [str(event['year'])] and
                query(page.url).get('featureId') == [str(item['featureId'])] and
                (query(page.url).get('mapYear') or query(page.url).get('year')) == [str(item['year'])],
                f'{side} location or record not restored after refresh')


def verify_legacy_share(page, site, event, term, diff):
    params = {'year': str(event['year']), 'q': term, 'id': str(event['id'])}
    if diff:
        params['tab'] = 'diff'  # Older alias accepted by readQuery.
    page.goto(site.base_url + '/changes/?' + urlencode(params), wait_until='domcontentloaded')
    detail = page.locator('.detail-panel h2')
    detail.wait_for(timeout=30000)
    require(detail.inner_text().strip() == str(event.get('title') or event.get('name')).strip() and
            query(page.url).get('id') == [str(event['id'])], 'legacy share did not restore the record')
    require(page.locator('#changes-tab-diffs' if diff else '#changes-tab-changes').get_attribute('aria-selected') == 'true',
            'legacy share restored the wrong data source')
    require(page.get_by_label('按关键词筛选').input_value() == term and
            page.locator('.field--year select').input_value() == str(event['year']),
            'legacy share did not restore filters')


def run(browser, site, event, mobile, diff=False):
    label = 'mobile' if mobile else 'desktop'
    ctx = browser.new_context(viewport={'width': 390, 'height': 844} if mobile else
                              {'width': 1440, 'height': 900}, locale='zh-CN',
                              is_mobile=mobile, has_touch=mobile, reduced_motion='reduce')
    guard(ctx, site.base_url)
    page = ctx.new_page()
    log = PageLog()
    attach_monitors(page, log)
    title = str(event.get('title') or event.get('name')).strip()
    year, record_id = str(event['year']), str(event['id'])
    layout_failures = []
    try:
        term = '浑南区' if diff else title
        response = page.goto(site.base_url + '/atlas/', wait_until='domcontentloaded')
        require(response and response.status == 200, 'atlas page HTTP error')
        page.locator('.atlas').wait_for(timeout=30000)
        panel = page.locator('.changes-page--embedded')
        require(not panel.is_visible(), 'change panel should be closed by default')
        page.get_by_role('button', name=re.compile('区划变更')).click()
        panel.wait_for(state='visible', timeout=30000)
        require(page.locator('.atlas').is_visible(), 'opening change panel hid the main atlas')
        page.goto(site.base_url + '/changes/', wait_until='domcontentloaded')
        try:
            page.locator('#atlas-changes-dock').wait_for(state='visible', timeout=10000)
        except Exception as exc:
            layout_failures.append(f'/changes/ did not open its panel: {type(exc).__name__}')
            print('FAIL', layout_failures[-1])
        require(page.locator('.atlas').is_visible(), '/changes/ did not retain the main atlas')
        entry_params = {'year': year, 'q': term}
        if diff:
            entry_params['view'] = 'diffs'
        entry = '/changes/?' + urlencode(entry_params)
        response = page.goto(site.base_url + entry, wait_until='domcontentloaded')
        require(response and response.status == 200, 'changes page HTTP error')
        page.locator('.filters').wait_for(timeout=30000)
        snap(page, label + '-initial')
        year_control = page.locator('.field--year select')
        if year_control.is_enabled():
            year_control.select_option(year)
        else:
            require(year_control.input_value() == year, 'embedded panel did not use the requested year')
        page.get_by_label('按关键词筛选').fill(term)
        card = page.locator('.event-card').filter(has=page.locator('strong', has_text=title)).first
        card.wait_for(timeout=15000)
        snap(page, label + '-search')
        card.click()
        page.wait_for_function('(id) => new URL(location.href).searchParams.get("id") === id', arg=record_id)
        detail = page.locator('.detail-panel')
        require(detail.locator('h2').inner_text().strip() == title, 'selected detail title differs')
        params = query(page.url)
        require(params.get('year') == [year] and params.get('q') == [term] and
                (not diff or params.get('view') == ['diffs']), 'year/search URL not retained')
        verify_geometry(page, site, event)
        verify_map_controls(page)
        snap(page, label + '-detail')
        legacy = ctx.new_page()
        attach_monitors(legacy, log)
        try:
            verify_legacy_share(legacy, site, event, term, diff)
            snap(legacy, label + '-legacy-share')
        finally:
            legacy.close()
        if mobile:
            for width in (390, 360):
                page.set_viewport_size({'width': width, 'height': 844})
                issues = [i for i in layout_issues(page) if i['type'] in
                          ('horizontal-overflow', 'control-outside-viewport')]
                require(not issues, f'{width}px overflow: {issues}')
                snap(page, f'mobile-{width}')
        else:
            issues = [i for i in layout_issues(page) if i['type'] in
                      ('horizontal-overflow', 'control-outside-viewport')]
            if issues:
                layout_failures.append(f'desktop overflow: {issues}')
                print('FAIL', layout_failures[-1])
            ctx.grant_permissions(['clipboard-read', 'clipboard-write'], origin=site.base_url)
            detail.locator('.copy-btn').click()
            page.locator('.copy-status').get_by_text('链接已复制', exact=False).wait_for(timeout=10000)
            link = page.evaluate('() => navigator.clipboard.readText()')
            require(urlsplit(link).netloc == urlsplit(site.base_url).netloc and
                    urlsplit(link).path == '/changes/' and all(query(link).get(k) == [v] for k, v in
                    [('year', year), ('q', term), ('id', record_id)] + ([('view', 'diffs')] if diff else [])), f'bad copied URL: {link}')
            other = browser.new_context(locale='zh-CN')
            guard(other, site.base_url)
            try:
                shared = other.new_page()
                attach_monitors(shared, log)
                shared.goto(link, wait_until='domcontentloaded')
                shared.locator('.detail-panel h2').wait_for(timeout=30000)
                require(shared.locator('.detail-panel h2').inner_text().strip() == title and
                        query(shared.url).get('id') == [record_id], 'shared detail did not restore')
                snap(shared, 'share-restored')
                if not diff:
                    shared.set_viewport_size({'width': 360, 'height': 780})
                    shared.goto(link, wait_until='domcontentloaded')
                    shared.locator('.detail-panel h2').wait_for(timeout=15000)
                    require(shared.locator('.detail-panel h2').inner_text().strip() == title,
                            '手机分享链接未恢复原记录')
                    require('待核' in shared.locator('.detail-panel').inner_text(),
                            '手机分享详情缺少待核提示')
                    shared.goto(site.base_url + '/changes/?year=9999&id=missing-record-for-qa')
                    shared.locator('.filters').wait_for(timeout=15000)
                    require(shared.locator('.field--year select').input_value() != '9999',
                            '超出范围的年份未清除')
                    shared.get_by_text(re.compile('失效|不存在|未找到.*记录|找不到.*记录|无法找到')).first.wait_for(timeout=10000)
                    require(not shared.locator('.event-card.selected').count(),
                            '失效分享链接选中了其他记录')
            finally:
                other.close()
            # Read-only public history is served by the isolated temporary database.
            with page.expect_response(lambda r: '/api/reviews?' in r.url, timeout=20000) as history:
                page.locator('#changes-tab-revisions').click()
            response = history.value
            p = query(response.url)
            require(response.status == 200 and p.get('status') == ['accepted'] and
                    p.get('history') == ['1'] and p.get('year') == [year], 'revision history request mismatch')
            page.locator('.rev-timeline .rt-state--empty').wait_for(timeout=20000)
            require(year in page.locator('.rt-state--empty').inner_text(), 'revision year missing')
            snap(page, 'revision-timeline')
            page.locator('#changes-tab-diffs' if diff else '#changes-tab-changes').click()
        verify_main_map_location(page, event, label)
        require(not layout_failures, '; '.join(layout_failures))
        require(not log.page_errors and not log.console_errors and not log.bad_responses and not log.failed_requests,
                f'browser errors: {log.page_errors}, {log.console_errors}, {log.bad_responses}, {log.failed_requests}')
        print(f'PASS {label} functional checks (screenshots require visual review)')
    except Exception:
        try:
            snap(page, label + '-failure')
        except Exception:
            pass
        raise
    finally:
        ctx.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    global DIST
    parser.add_argument('--dist', type=Path, required=True, help='isolated built site directory on D:')
    parser.add_argument('--headed', action='store_true')
    parser.add_argument('--no-sandbox', action='store_true')
    parser.add_argument('--diff-hunnan', action='store_true', help='test the 2015 浑南区 snapshot difference in dist')
    args = parser.parse_args(argv)
    DIST = args.dist.resolve()
    if DIST.drive.upper() != 'D:' or DIST == (ROOT / 'dist').resolve():
        print('BLOCKED: built site must be an isolated D: directory, not project dist')
        return 2
    if args.diff_hunnan:
        try:
            records = read_json(DIST / 'changes/diffs/2015.json')
            matches = [r for r in records if r.get('title') == '浑南区：名称差异']
            if len(matches) != 1:
                raise Blocked(f'expected one 2015 浑南区 name difference, got {len(matches)}')
            from playwright.sync_api import sync_playwright
            failures = []
            with temp_on_d(), IsolatedSite(dist=DIST, keep_temp=True) as site, prepare_run(site), sync_playwright() as pw:
                browser = pw.chromium.launch(headless=not args.headed,
                    args=['--disable-background-networking', '--disable-component-update'] +
                         (['--no-sandbox'] if args.no_sandbox else []))
                try:
                    for mobile in (False, True):
                        try:
                            run(browser, site, matches[0], mobile, diff=True)
                        except Exception as exc:
                            failures.append(f'{"mobile" if mobile else "desktop"}: {type(exc).__name__}: {exc}')
                finally:
                    browser.close()
            for failure in failures:
                print('FAIL:', failure)
            return 1 if failures else 0
        except Exception as exc:
            print(f'BLOCKED: {type(exc).__name__}: {exc}')
            return 2
    blocked = False
    try:
        blocked = diff_preflight()
    except Blocked as exc:
        print('BLOCKED:', exc)
        blocked = True
    except (AssertionError, ValueError, OSError) as exc:
        print('FAIL 年度差异:', exc)
        return 1
    if not INDEX.is_file():
        print('BLOCKED 事件索引尚未生成:', INDEX)
        return 2
    try:
        sample = select_sample(read_json(INDEX))
        dist_index = DIST / 'changes/index.json'
        if not dist_index.is_file() or dist_index.read_bytes() != INDEX.read_bytes():
            raise Blocked('dist 中事件索引缺失或与 public 不一致，请先构建')
        if not (DIST / 'index.html').is_file():
            raise Blocked('dist 未构建')
        from playwright.sync_api import sync_playwright
    except (Blocked, OSError, ValueError, ImportError) as exc:
        print('BLOCKED:', exc)
        return 2
    failures = []
    try:
        with temp_on_d(), IsolatedSite(dist=DIST, keep_temp=True) as site, prepare_run(site), sync_playwright() as pw:
            browser = pw.chromium.launch(headless=not args.headed,
                args=['--disable-background-networking', '--disable-component-update'] +
                     (['--no-sandbox'] if args.no_sandbox else []))
            try:
                for mobile in (False, True):
                    try:
                        run(browser, site, sample, mobile)
                    except Exception as exc:
                        failures.append(f'{"mobile" if mobile else "desktop"}: {type(exc).__name__}: {exc}')
            finally:
                browser.close()
    except Exception as exc:
        print(f'BLOCKED isolated environment: {type(exc).__name__}: {exc}')
        return 2
    for failure in failures:
        print('FAIL:', failure)
    return 1 if failures else 2 if blocked else 0


if __name__ == '__main__':
    sys.exit(main())
