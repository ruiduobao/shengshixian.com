#!/usr/bin/env python3
"""Atlas mobile drill-rail/toolbar/detail/touch browser regression.

Selector/layout contract is aligned with composed-atlas-20261222:
the drill path is the sidebar `.drill-rail` (scope + back), not the old
overlay `.drill-bar`; returning from county to prefecture keeps the
province return entry in the stack (drillLevel=province, drillCode=510000).

Covers 390x844, 360x800, 768x1024 (touch) and 1440x900 (desktop detail state).
Requires Playwright Chromium and an isolated loopback preview serving real 2023
Sichuan native features plus the configured public parent-relation root. Relations are
allowed only at /relations/index.json and /relations/by-year/2023/510000.json;
feature-attributes requests remain forbidden.
Example:
  python -B qa/e2e/atlas_mobile_drill.py --base-url http://127.0.0.1:8912
Screenshots and browser-results.json are written to --out-dir (default under qa/e2e/.run).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright

ROOT = Path(__file__).resolve().parent / '.run' / 'atlas-mobile-drill'
SHOTS = ROOT / 'shots'
BASE = 'http://127.0.0.1:8912'
HEADLESS = True

RESULTS = []
ISSUES = []


def rec(cid, ok, detail):
    ok = bool(ok) if ok is not None else None
    entry = {'id': cid, 'ok': ok, 'detail': detail}
    RESULTS.append(entry)
    print(('PASS ' if ok is True else 'FAIL ' if ok is False else 'OBS  ') + cid + ': ' + json.dumps(detail, ensure_ascii=False)[:1200])
    if ok is False:
        ISSUES.append(entry)
    return ok


LOOPBACK_HOSTS = {'127.0.0.1', 'localhost', '::1'}


def is_loopback_http(url):
    parsed = urlparse(url)
    return parsed.scheme == 'http' and parsed.hostname in LOOPBACK_HOSTS


def guard_local_only(ctx, external):
    def handler(route):
        url = route.request.url
        parsed = urlparse(url)
        if parsed.scheme in ('http', 'https') and parsed.hostname not in LOOPBACK_HOSTS:
            external.append(url)
            route.abort()
        else:
            route.continue_()
    ctx.route('**/*', handler)


def stable_unit_point(page, code, name=''):
    """Find a deep hit point for one real feature identity, never path index 0."""
    return page.evaluate("""({ code, name }) => {
      const token = `代码 ${code}`;
      const matches = [...document.querySelectorAll('.stage path.unit')]
        .filter((el) => String(el.getAttribute('aria-label') || '').includes(token)
          && (!name || String(el.getAttribute('aria-label') || '').includes(name)));
      if (matches.length !== 1) {
        return { point: null, code, name, matches: matches.length,
          labels: matches.slice(0, 3).map((el) => el.getAttribute('aria-label') || '') };
      }
      const el = matches[0];
      const rect = el.getBoundingClientRect();
      const x0 = Math.max(1, Math.ceil(rect.left) + 2);
      const x1 = Math.min(innerWidth - 2, Math.floor(rect.right) - 2);
      const y0 = Math.max(1, Math.ceil(rect.top) + 2);
      const y1 = Math.min(innerHeight - 2, Math.floor(rect.bottom) - 2);
      if (x1 <= x0 || y1 <= y0) {
        return { point: null, code, name, matches: 1, labels: [el.getAttribute('aria-label') || ''], rect: {
          x: rect.x, y: rect.y, width: rect.width, height: rect.height } };
      }
      const hits = [];
      const steps = 48;
      for (let iy = 0; iy <= steps; iy += 1) {
        for (let ix = 0; ix <= steps; ix += 1) {
          const x = x0 + (x1 - x0) * ix / steps;
          const y = y0 + (y1 - y0) * iy / steps;
          const hit = document.elementFromPoint(x, y);
          if (hit === el || (hit && el.contains(hit))) {
            const margin = Math.min(x - x0, x1 - x, y - y0, y1 - y);
            hits.push({ x, y, margin });
          }
        }
      }
      hits.sort((a, b) => b.margin - a.margin);
      const best = hits[0] || null;
      return {
        point: best ? [Math.round(best.x), Math.round(best.y)] : null,
        code, name, matches: 1, hitCandidates: hits.length,
        aria: el.getAttribute('aria-label') || '',
        rect: { x: Math.round(rect.x), y: Math.round(rect.y), width: Math.round(rect.width), height: Math.round(rect.height) }
      };
    }""", {"code": str(code), "name": str(name or '')})


def compact_state(page):
    return page.evaluate("""() => ({
      url: location.href,
      active: [...document.querySelectorAll('.seg__btn.is-active')].map((el) => el.innerText.trim()),
      paths: document.querySelectorAll('.stage path.unit').length,
      progress: Boolean(document.querySelector('.stage__progress')),
      loading: Boolean(document.querySelector('.stage__loading')),
      yearSub: document.querySelector('.stage__year-sub')?.innerText.trim() || '',
      rail: document.querySelector('.drill-rail__scope')?.innerText.trim() || null,
      state: document.querySelector('.stage__state')?.innerText.trim() || null,
      alerts: [...document.querySelectorAll('[role="alert"]')].map((el) => el.innerText.trim()).filter(Boolean).slice(0, 2)
    })""")


def capture_wait_failure(page, label):
    state = compact_state(page)
    path = SHOTS / f'{label}-wait-error.png'
    try:
        page.screenshot(path=str(path), full_page=False)
        state['screenshot'] = path.name
    except Exception as exc:
        state['screenshot_error'] = str(exc)[:120]
    print('WAIT_FAIL ' + label + ': ' + json.dumps(state, ensure_ascii=False, separators=(',', ':'))[:1400])
    return state


def wait_loaded_safe(page, min_paths, label, timeout=45000):
    try:
        wait_loaded(page, min_paths=min_paths, timeout=timeout)
    except PlaywrightTimeoutError:
        capture_wait_failure(page, label)
        raise


def wait_loaded(page, min_paths=1, timeout=45000):
    page.wait_for_function(
        """(minPaths) => {
          if (document.querySelector('.stage__progress') || document.querySelector('.stage__loading')) return false;
          if (document.querySelectorAll('.stage path.unit').length < minPaths) return false;
          const sub = document.querySelector('.stage__year-sub')?.textContent || '';
          return !sub.includes('加载中');
        }""",
        arg=min_paths,
        timeout=timeout,
    )


def wait_rendered_state(page, label, level, paths, scope, timeout=45000):
    try:
        page.wait_for_function("""({ level, paths, scope }) => {
          const active = [...document.querySelectorAll('.seg__btn.is-active')]
            .map((el) => el.innerText.trim());
          const currentScope = document.querySelector('.drill-rail__scope')?.innerText.trim() || '';
          const sub = document.querySelector('.stage__year-sub')?.innerText || '';
          return active.length === 1 && active[0].split('\\n')[0].trim() === level
            && document.querySelectorAll('.stage path.unit').length === paths
            && !document.querySelector('.stage__progress')
            && !document.querySelector('.stage__loading')
            && !sub.includes('加载中')
            && (!scope || currentScope === scope);
        }""", arg={"level": level, "paths": paths, "scope": scope}, timeout=timeout)
    except PlaywrightTimeoutError:
        capture_wait_failure(page, label)
        raise

def check_relations_contract(page, requests, label):
    """Verify real pinned relation routes and reject all other relation paths."""
    allowed = {'/relations/index.json', '/relations/by-year/2023/510000.json'}
    try:
        payload = page.evaluate("""async () => {
          async function read(url) {
            const response = await fetch(url, { headers: { Accept: 'application/json' }, cache: 'no-store' });
            const bytes = await response.arrayBuffer();
            const hash = await crypto.subtle.digest('SHA-256', bytes);
            const sha = Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join('');
            let data = null;
            try { data = JSON.parse(new TextDecoder().decode(bytes)); } catch {}
            return { url, status: response.status, ok: response.ok, data, bytes: bytes.byteLength, sha };
          }
          const index = await read('/relations/index.json');
          const shard = await read('/relations/by-year/2023/510000.json');
          const indexData = index.data || {};
          const entry = indexData.years?.['2023']?.['510000'] || null;
          return {
            index: {
              url: index.url, status: index.status, ok: index.ok,
              schema: indexData.schema || null,
              sourceVersionId: indexData.sourceVersionId || null,
              entry: entry && { provinceFeatureId: entry.provinceFeatureId, key: entry.key || null, bytes: entry.bytes || null, sha256: entry.sha256 || null }
            },
            shard: {
              url: shard.url, status: shard.status, ok: shard.ok,
              schema: shard.data?.schema || null,
              year: shard.data?.year ?? null,
              provinceFeatureId: shard.data?.provinceFeatureId || null,
              bytes: shard.bytes, sha256: shard.sha,
              sourceVersionId: shard.data?.sourceVersionId || null,
              prefectureCount: shard.data?.prefectures && typeof shard.data.prefectures === 'object'
                ? Object.keys(shard.data.prefectures).length : -1,
              countyCount: shard.data?.counties && typeof shard.data.counties === 'object'
                ? Object.keys(shard.data.counties).length : -1
            }
          };
        }""")
    except Exception as exc:
        rec(f'{label}_relations_contract_read', False, {'error': str(exc)[:240]})
        return
    idx = payload['index']
    shard = payload['shard']
    index_ok = (
        idx['status'] == 200 and idx['ok']
        and idx['url'] == '/relations/index.json'
        and idx['schema'] == 'ctamap.public-parent-relation-index.v2'
        and isinstance(idx['sourceVersionId'], str) and len(idx['sourceVersionId']) == 64
        and idx['entry'] and idx['entry']['key'] == 'by-year/2023/510000.json'
        and isinstance(idx['entry']['bytes'], int) and idx['entry']['bytes'] > 0
        and isinstance(idx['entry']['sha256'], str) and len(idx['entry']['sha256']) == 64
    )
    shard_ok = (
        shard['status'] == 200 and shard['ok']
        and shard['url'] == '/relations/by-year/2023/510000.json'
        and shard['schema'] == 'ctamap.public-parent-relation.compact.v1'
        and shard['year'] == 2023 and index_ok
        and shard['provinceFeatureId'] == idx['entry']['provinceFeatureId']
        and isinstance(shard['provinceFeatureId'], str) and len(shard['provinceFeatureId']) == 64
        and shard['bytes'] == idx['entry']['bytes'] and shard['sha256'] == idx['entry']['sha256']
        and shard['sourceVersionId'] == idx['sourceVersionId']
        and shard['prefectureCount'] == 21 and shard['countyCount'] == 183
    )
    observed = {urlparse(url).path for url in requests if urlparse(url).path.startswith('/relations')}
    unexpected = sorted(observed - allowed)
    rec(f'{label}_relations_index_success', index_ok, {'index': idx})
    rec(f'{label}_relations_shard_success', shard_ok, {'shard': shard})
    rec(f'{label}_relations_only_whitelist', not unexpected, {'observed': sorted(observed), 'unexpected': unexpected})

def layout_metrics(page):
    return page.evaluate("""() => {
      const r = (sel) => {
        const e = document.querySelector(sel);
        if (!e) return null;
        const b = e.getBoundingClientRect();
        return {x: Math.round(b.x), y: Math.round(b.y), w: Math.round(b.width), h: Math.round(b.height),
                right: Math.round(b.right), bottom: Math.round(b.bottom),
                z: Number(getComputedStyle(e).zIndex) || 0};
      };
      const overlap = (a, b) => !!(a && b && a.w > 1 && b.w > 1 && !(a.right <= b.x || b.right <= a.x || a.bottom <= b.y || b.bottom <= a.y));
      const db = r('.drill-rail'), tools = r('.tools'), sy = r('.stage__year'), tl = r('.timeline'), detail = r('.detail');
      const buttons = [...document.querySelectorAll('.tools button')].map((b) => {
        const q = b.getBoundingClientRect();
        const cx = q.left + q.width / 2, cy = q.top + q.height / 2;
        const hit = document.elementFromPoint(cx, cy);
        return {
          label: b.getAttribute('aria-label') || b.getAttribute('title') || b.innerText.trim(),
          rect: {x: Math.round(q.x), y: Math.round(q.y), w: Math.round(q.width), h: Math.round(q.height)},
          hitSelf: !!(hit && (hit === b || b.contains(hit))),
          hitCls: hit ? String(hit.getAttribute('class') || '') : ''
        };
      });
      const back = document.querySelector('.drill-rail__back');
      let backInfo = null;
      if (back) {
        const q = back.getBoundingClientRect();
        const cx = q.left + q.width / 2, cy = q.top + q.height / 2;
        const hit = document.elementFromPoint(cx, cy);
        backInfo = {
          rect: {x: Math.round(q.x), y: Math.round(q.y), w: Math.round(q.width), h: Math.round(q.height),
                 right: Math.round(q.right), bottom: Math.round(q.bottom)},
          hitSelf: !!(hit && (hit === back || back.contains(hit))),
          hitTag: hit ? hit.tagName : null,
          text: back.innerText.trim()
        };
      }
      return {
        url: location.href,
        drillInRail: Boolean(document.querySelector('.rail .drill-rail')),
        viewport: {w: innerWidth, h: innerHeight},
        scrollWidth: document.documentElement.scrollWidth,
        activeLevel: [...document.querySelectorAll('.seg__btn.is-active')].map((e) => e.innerText.trim()),
        paths: document.querySelectorAll('.stage path.unit').length,
        yearText: document.querySelector('.stage__year')?.innerText || '',
        drillText: document.querySelector('.drill-rail__scope')?.innerText.replace(/\\s+/g, ' ').trim() || null,
        detail: detail ? {rect: detail, title: document.querySelector('.detail__title h2')?.innerText.trim() || '',
                           code: document.querySelector('.detail__sub code')?.innerText.trim() || ''} : null,
        rects: {drillBar: db, tools, stageYear: sy, timeline: tl, detail},
        overlaps: {
          drill_tools: overlap(db, tools),
          drill_stageYear: overlap(db, sy),
          drill_timeline: overlap(db, tl),
          drill_detail: overlap(db, detail),
          tools_detail: overlap(tools, detail)
        },
        tools: buttons,
        back: backInfo
      };
    }""")


def check_layout(tag, m, expect_drill=True, detail_expected=False):
    rec(f'{tag}_no_horizontal_overflow', m['scrollWidth'] <= m['viewport']['w'] + 1,
        {'scrollWidth': m['scrollWidth'], 'innerWidth': m['viewport']['w']})
    if expect_drill:
        rec(f'{tag}_drill_toolbar_not_overlapping',
            not m['overlaps']['drill_tools'] and not m['overlaps']['drill_stageYear'] and not m['overlaps']['drill_timeline'],
            {'overlaps': m['overlaps'], 'rects': m['rects']})
        # composed-atlas moved the drill path from an overlay bar into the sidebar rail.
        # The current contract is visibility/containment in .rail, not a z-index layer over tools.
        db_rect = m['rects']['drillBar'] or {}
        rec(f'{tag}_drill_rail_visible_in_rail',
            bool(m.get('drillInRail') and db_rect.get('w', 0) > 1 and db_rect.get('h', 0) > 1
                 and db_rect.get('x', -1) >= 0 and db_rect.get('right', 1e9) <= m['viewport']['w'] + 1
                 and db_rect.get('y', -1) >= 0 and db_rect.get('bottom', 1e9) <= m['viewport']['h'] + 1),
            {'drillInRail': m.get('drillInRail'), 'drillRail': db_rect, 'viewport': m['viewport']})
        rec(f'{tag}_tools_not_occluded',
            len(m['tools']) > 0 and all(t['hitSelf'] for t in m['tools']),
            {'tools': m['tools'], 'drillBarRect': m['rects']['drillBar']})
        b = m['back']
        rec(f'{tag}_back_hit_and_in_viewport',
            bool(b and b['hitSelf'] and b['rect']['x'] >= 0 and b['rect']['right'] <= m['viewport']['w'] + 1
                 and b['rect']['y'] >= 0 and b['rect']['bottom'] <= m['viewport']['h'] + 1),
            {'back': b, 'viewport': m['viewport']})
        if detail_expected:
            rec(f'{tag}_detail_layout_visible',
                bool(m['detail']) and not m['overlaps']['drill_detail'] and not m['overlaps']['tools_detail'],
                {'detail': m['detail'], 'overlaps': m['overlaps'], 'rects': m['rects']})
        else:
            rec(f'{tag}_no_unexpected_detail', m['detail'] is None, {'detail': m['detail']})


def run_viewport(browser, width, height, label, touch=True):
    ctx = browser.new_context(
        viewport={'width': width, 'height': height}, locale='zh-CN',
        is_mobile=touch, has_touch=touch, device_scale_factor=1,
    )
    requests = []
    external = []
    page_errors = []
    console_errors = []
    responses = []
    guard_local_only(ctx, external)
    page = ctx.new_page()
    page.on('request', lambda req: requests.append(req.url))
    page.on('pageerror', lambda e: page_errors.append(str(e)[:240]))
    page.on('console', lambda msg: console_errors.append(msg.text[:240]) if msg.type == 'error' else None)
    page.on('response', lambda res: responses.append({'url': res.url, 'status': res.status}))

    url = BASE + '/atlas/?year=2023&level=province&province=510000'
    page.goto(url, wait_until='domcontentloaded', timeout=45000)
    wait_loaded_safe(page, min_paths=1, label=f'{label}_initial')
    page.wait_for_timeout(500)
    m0 = layout_metrics(page)
    rec(f'{label}_initial_loaded', m0['activeLevel'] == ['省级'] and m0['paths'] == 1 and '2023' in m0['yearText'],
        {'paths': m0['paths'], 'active': m0['activeLevel'], 'yearText': m0['yearText']})
    page.screenshot(path=str(SHOTS / f'{label}-initial.png'))

    request_start = len(requests)
    point_info = stable_unit_point(page, '510000', '四川省')
    pt = point_info.get('point')
    rec(f'{label}_map_path_hit_point', bool(pt) and point_info.get('matches') == 1, point_info)
    if not pt:
        ctx.close()
        return

    # 1) single touch tap opens detail
    if touch:
        page.touchscreen.tap(pt[0], pt[1])
    else:
        page.mouse.click(pt[0], pt[1])
    page.wait_for_timeout(450)
    page.wait_for_selector('.detail', timeout=8000)
    m_detail = layout_metrics(page)
    rec(f'{label}_single_tap_opens_detail',
        bool(m_detail['detail']) and m_detail['detail']['title'] == '四川省' and m_detail['detail']['code'] == '510000',
        {'detail': m_detail['detail'], 'url': m_detail['url']})
    page.screenshot(path=str(SHOTS / f'{label}-initial-detail.png'))
    # close detail
    close_btn = page.locator('.detail__close')
    box = close_btn.bounding_box()
    if box:
        if touch:
            page.touchscreen.tap(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
        else:
            page.mouse.click(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
    page.wait_for_timeout(450)
    rec(f'{label}_detail_close_works', page.locator('.detail').count() == 0, {'detail_count': page.locator('.detail').count()})

    # 2) double touch tap drills prov -> prefecture
    point_info = stable_unit_point(page, '510000', '四川省')
    pt = point_info.get('point')
    rec(f'{label}_map_path_hit_point_before_drill2', bool(pt) and point_info.get('matches') == 1, point_info)
    if touch:
        page.touchscreen.tap(pt[0], pt[1])
        page.wait_for_timeout(90)
        page.touchscreen.tap(pt[0], pt[1])
    else:
        page.mouse.dblclick(pt[0], pt[1], delay=40)
    wait_rendered_state(page, f'{label}_prefecture_wait', '地级', 21, '省级：四川省')
    page.wait_for_timeout(700)
    m_drill = layout_metrics(page)
    q = parse_qs(urlparse(m_drill['url']).query)
    rec(f'{label}_double_tap_drills_prefecture',
        m_drill['activeLevel'] == ['地级'] and m_drill['paths'] == 21
        and '省级：四川省' in (m_drill['drillText'] or '')
        and q.get('level') == ['prefecture'] and q.get('province') == ['510000']
        and q.get('drillLevel') == ['province'] and q.get('drillCode') == ['510000'] and 'featureId' not in q,
        {'active': m_drill['activeLevel'], 'paths': m_drill['paths'], 'drillText': m_drill['drillText'],
         'url': m_drill['url'], 'detail': m_drill['detail']})
    check_layout(f'{label}_drill_prefecture', m_drill, expect_drill=True, detail_expected=False)
    page.screenshot(path=str(SHOTS / f'{label}-drill-prefecture.png'))

    # 3) touch tap a toolbar button (复位全图) works and stays on page
    fit = page.locator('.tools button[aria-label="复位全图"]')
    fb = fit.bounding_box()
    if fb:
        if touch:
            page.touchscreen.tap(fb['x'] + fb['width'] / 2, fb['y'] + fb['height'] / 2)
        else:
            page.mouse.click(fb['x'] + fb['width'] / 2, fb['y'] + fb['height'] / 2)
        page.wait_for_timeout(200)
    rec(f'{label}_toolbar_tap_works', page.url == m_drill['url'], {'before': m_drill['url'], 'after': page.url})

    # 4) single touch tap a drilled prefecture opens detail while drill-rail stays usable
    pref_info = stable_unit_point(page, '513200', '阿坝藏族羌族自治州')
    pref_pt = pref_info.get('point')
    rec(f'{label}_pref_path_hit_point', bool(pref_pt) and pref_info.get('matches') == 1, pref_info)
    if pref_pt:
        if touch:
            page.touchscreen.tap(pref_pt[0], pref_pt[1])
        else:
            page.mouse.click(pref_pt[0], pref_pt[1])
        page.wait_for_timeout(450)
        page.wait_for_selector('.detail', timeout=8000)
        m_pref_detail = layout_metrics(page)
        rec(f'{label}_drilled_detail_opens',
            bool(m_pref_detail['detail']) and m_pref_detail['detail']['title'] == '阿坝藏族羌族自治州'
            and m_pref_detail['detail']['code'] == '513200',
            {'detail': m_pref_detail['detail'], 'url': m_pref_detail['url']})
        check_layout(f'{label}_drill_pref_detail', m_pref_detail, expect_drill=True, detail_expected=True)
        page.screenshot(path=str(SHOTS / f'{label}-drill-pref-detail.png'))
        # close detail with close button tap
        close_btn = page.locator('.detail__close')
        box = close_btn.bounding_box()
        if box:
            if touch:
                page.touchscreen.tap(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
            else:
                page.mouse.click(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
        page.wait_for_timeout(450)
        rec(f'{label}_drilled_detail_close_works', page.locator('.detail').count() == 0,
            {'detail_count': page.locator('.detail').count()})

    # 5) double touch tap prefecture -> county drill (geometry containment, no relations)
    pref_info = stable_unit_point(page, '513200', '阿坝藏族羌族自治州')
    pref_pt = pref_info.get('point')
    rec(f'{label}_pref_path_hit_point_for_county', bool(pref_pt) and pref_info.get('matches') == 1, pref_info)
    if pref_pt:
        if touch:
            page.touchscreen.tap(pref_pt[0], pref_pt[1])
            page.wait_for_timeout(90)
            page.touchscreen.tap(pref_pt[0], pref_pt[1])
        else:
            page.mouse.dblclick(pref_pt[0], pref_pt[1], delay=40)
        wait_rendered_state(page, f'{label}_county_wait', '县级', 13, '地级：阿坝藏族羌族自治州')
        page.wait_for_timeout(700)
        m_county = layout_metrics(page)
        q2 = parse_qs(urlparse(m_county['url']).query)
        rec(f'{label}_double_tap_drills_county',
            m_county['activeLevel'] == ['县级'] and m_county['paths'] == 13
            and '地级：阿坝藏族羌族自治州' in (m_county['drillText'] or '')
            and q2.get('level') == ['county'] and q2.get('province') == ['510000']
            and q2.get('drillLevel') == ['prefecture'] and q2.get('drillCode') == ['513200'],
            {'active': m_county['activeLevel'], 'paths': m_county['paths'], 'drillText': m_county['drillText'],
             'url': m_county['url']})
        check_layout(f'{label}_drill_county', m_county, expect_drill=True, detail_expected=False)
        page.screenshot(path=str(SHOTS / f'{label}-drill-county.png'))

        # 6) single tap county opens detail while drill-rail stays usable; then back button tap returns prefecture with province return
        cty_info = stable_unit_point(page, '513231', '阿坝县')
        cty_pt = cty_info.get('point')
        rec(f'{label}_county_path_hit_point', bool(cty_pt) and cty_info.get('matches') == 1, cty_info)
        if cty_pt:
            if touch:
                page.touchscreen.tap(cty_pt[0], cty_pt[1])
            else:
                page.mouse.click(cty_pt[0], cty_pt[1])
            page.wait_for_timeout(450)
            page.wait_for_selector('.detail', timeout=8000)
            m_cty_detail = layout_metrics(page)
            rec(f'{label}_county_detail_opens',
                bool(m_cty_detail['detail']) and m_cty_detail['detail']['title'] == '阿坝县'
                and m_cty_detail['detail']['code'] == '513231',
                {'detail': m_cty_detail['detail'], 'url': m_cty_detail['url']})
            check_layout(f'{label}_drill_county_detail', m_cty_detail, expect_drill=True, detail_expected=True)
            page.screenshot(path=str(SHOTS / f'{label}-drill-county-detail.png'))

            # tap back while detail open
            back_box = page.locator('.drill-rail__back').bounding_box()
            if back_box:
                if touch:
                    page.touchscreen.tap(back_box['x'] + back_box['width'] / 2, back_box['y'] + back_box['height'] / 2)
                else:
                    page.mouse.click(back_box['x'] + back_box['width'] / 2, back_box['y'] + back_box['height'] / 2)
                page.wait_for_timeout(1200)
                wait_rendered_state(page, f'{label}_back_prefecture_wait', '地级', 21, '省级：四川省')
                page.wait_for_timeout(500)
                m_back = layout_metrics(page)
                q3 = parse_qs(urlparse(m_back['url']).query)
                rec(f'{label}_back_tap_returns_prefecture_with_province_return',
                    m_back['activeLevel'] == ['地级'] and m_back['paths'] == 21
                    and m_back['drillText'] == '省级：四川省' and m_back['detail'] is None
                    and q3.get('level') == ['prefecture'] and q3.get('province') == ['510000']
                    and q3.get('drillLevel') == ['province'] and q3.get('drillCode') == ['510000']
                    and 'featureId' not in q3,
                    {'active': m_back['activeLevel'], 'paths': m_back['paths'], 'drillText': m_back['drillText'],
                     'detail': m_back['detail'], 'url': m_back['url']})
                page.screenshot(path=str(SHOTS / f'{label}-after-back.png'))

    # 7) only the real parent-relation whitelist is allowed; feature-attributes remain forbidden.
    observed = {urlparse(u).path for u in requests[request_start:] if urlparse(u).path.startswith('/relations/')}
    rec(f'{label}_actual_drill_requested_relations', observed == {'/relations/index.json', '/relations/by-year/2023/510000.json'}, {'paths': sorted(observed)})
    check_relations_contract(page, requests, label)
    bad_rel = [u for u in requests if urlparse(u).path.startswith('/relations')
               and urlparse(u).path not in {'/relations/index.json', '/relations/by-year/2023/510000.json'}]
    bad_attr = [u for u in requests if 'feature-attributes' in u or 'featureAttributes' in u]
    rec(f'{label}_no_external_requests', not external, {'external': external[:3]})
    rec(f'{label}_relations_only_whitelist_observed', not bad_rel, {'unexpected': bad_rel[:3]})
    rec(f'{label}_no_feature_attributes_requests', not bad_attr, {'attributes': bad_attr[:3]})
    unexpected_responses = [r for r in responses if r['status'] >= 400 and not (r['url'].endswith('/favicon.ico') or r['url'].endswith('/api/auth/session'))]
    generic_404 = [e for e in console_errors if e.startswith('Failed to load resource') and not unexpected_responses]
    console_issues = [e for e in console_errors if e not in generic_404]
    rec(f'{label}_no_pageerror_or_console_error', not page_errors and not console_issues and not unexpected_responses,
        {'pageerror': page_errors[:3], 'console_errors': console_issues[:3], 'unexpected_responses': unexpected_responses[:3]})
    ctx.close()


def run_desktop(browser):
    ctx = browser.new_context(viewport={'width': 1440, 'height': 900}, locale='zh-CN')
    external = []
    page_errors = []
    console_errors = []
    responses = []
    guard_local_only(ctx, external)
    page = ctx.new_page()
    page.on('pageerror', lambda e: page_errors.append(str(e)[:240]))
    page.on('console', lambda msg: console_errors.append(msg.text[:240]) if msg.type == 'error' else None)
    page.on('response', lambda res: responses.append({'url': res.url, 'status': res.status}))
    page.goto(BASE + '/atlas/?year=2023&level=province&province=510000', wait_until='domcontentloaded', timeout=45000)
    wait_loaded_safe(page, min_paths=1, label='desktop_initial')
    page.wait_for_timeout(500)
    pt = stable_unit_point(page, '510000', '四川省').get('point')
    page.mouse.dblclick(pt[0], pt[1], delay=40)
    wait_rendered_state(page, 'desktop_prefecture_wait', '地级', 21, '省级：四川省')
    page.wait_for_timeout(700)
    m = layout_metrics(page)
    check_layout('desktop_drill_prefecture', m, expect_drill=True, detail_expected=False)
    page.screenshot(path=str(SHOTS / 'desktop-drill-prefecture.png'))
    # click drilled prefecture -> detail open shifts tools left; verify no overlap
    pt2 = stable_unit_point(page, '513200', '阿坝藏族羌族自治州').get('point')
    page.mouse.click(pt2[0], pt2[1])
    page.wait_for_timeout(450)
    page.wait_for_selector('.detail', timeout=8000)
    m2 = layout_metrics(page)
    check_layout('desktop_drill_detail', m2, expect_drill=True, detail_expected=True)
    page.screenshot(path=str(SHOTS / 'desktop-drill-detail.png'))
    rec('desktop_no_external_requests', not external, {'external': external[:3]})
    unexpected_responses = [r for r in responses if r['status'] >= 400 and not (r['url'].endswith('/favicon.ico') or r['url'].endswith('/api/auth/session'))]
    generic_404 = [e for e in console_errors if e.startswith('Failed to load resource') and not unexpected_responses]
    console_issues = [e for e in console_errors if e not in generic_404]
    rec('desktop_no_pageerror_or_console_error', not page_errors and not console_issues and not unexpected_responses,
        {'pageerror': page_errors[:3], 'console_errors': console_issues[:3], 'unexpected_responses': unexpected_responses[:3]})
    ctx.close()


def main():
    global BASE, ROOT, SHOTS, HEADLESS
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default=BASE)
    parser.add_argument('--out-dir', type=Path, default=ROOT)
    parser.add_argument('--headed', action='store_true')
    args = parser.parse_args()
    target = urlparse(args.base_url)
    if (target.scheme != 'http' or target.hostname not in LOOPBACK_HOSTS
            or target.username or target.password or target.query or target.fragment):
        parser.error('base-url must be an unauthenticated loopback HTTP origin')
    if target.path not in ('', '/'):
        parser.error('base-url must be an origin-only loopback URL (no path)')
    BASE = f'{target.scheme}://{target.netloc}'
    ROOT = args.out_dir.resolve()
    SHOTS = ROOT / 'shots'
    SHOTS.mkdir(parents=True, exist_ok=True)
    HEADLESS = not args.headed
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=HEADLESS, args=['--disable-background-networking'])
        run_viewport(browser, 390, 844, 'mobile390', touch=True)
        run_viewport(browser, 360, 800, 'mobile360', touch=True)
        run_viewport(browser, 768, 1024, 'tablet768', touch=True)
        run_desktop(browser)
        browser.close()
    (ROOT / 'browser-results.json').write_text(json.dumps({
        'base': BASE,
        'screenshots': sorted(str(p.name) for p in SHOTS.glob('*.png')),
        'checks': RESULTS,
        'issues': ISSUES,
    }, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'\nTOTAL {len(RESULTS)} checks; FAIL={len(ISSUES)}')
    if ISSUES:
        for item in ISSUES:
            print('FAIL:', item['id'], json.dumps(item['detail'], ensure_ascii=False)[:600])
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
