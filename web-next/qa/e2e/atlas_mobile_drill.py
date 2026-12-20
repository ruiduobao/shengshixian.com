#!/usr/bin/env python3
"""Atlas mobile drill-bar/toolbar/detail/touch browser regression.

Covers 390x844, 360x800, 768x1024 (touch) and 1440x900 (desktop detail state).
Requires Playwright Chromium and an isolated loopback preview serving real 2023
Sichuan native features (no relations / attribute API calls are expected or allowed).
Example:
  python -B qa/e2e/atlas_mobile_drill.py --base-url http://127.0.0.1:8912
Screenshots and browser-results.json are written to --out-dir (default under qa/e2e/.run).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import sync_playwright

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


def interior_point(page, idx=0):
    return page.evaluate("""(idx) => {
      const el = document.querySelectorAll('.stage path.unit')[idx];
      if (!el) return null;
      const r = el.getBoundingClientRect();
      const x0 = Math.max(0, Math.ceil(r.left) + 1), x1 = Math.min(innerWidth - 1, Math.floor(r.right) - 1);
      const y0 = Math.max(0, Math.ceil(r.top) + 1), y1 = Math.min(innerHeight - 1, Math.floor(r.bottom) - 1);
      if (x1 <= x0 || y1 <= y0) return null;
      const sx = Math.max(1, Math.floor((x1 - x0) / 48)), sy = Math.max(1, Math.floor((y1 - y0) / 48));
      for (let y = y0; y <= y1; y += sy) {
        for (let x = x0; x <= x1; x += sx) {
          if (document.elementFromPoint(x, y) === el) return [x, y];
        }
      }
      return null;
    }""", idx)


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
      const db = r('.drill-bar'), tools = r('.tools'), sy = r('.stage__year'), tl = r('.timeline'), detail = r('.detail');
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
      const back = document.querySelector('.drill-bar__back');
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
        viewport: {w: innerWidth, h: innerHeight},
        scrollWidth: document.documentElement.scrollWidth,
        activeLevel: [...document.querySelectorAll('.seg__btn.is-active')].map((e) => e.innerText.trim()),
        paths: document.querySelectorAll('.stage path.unit').length,
        yearText: document.querySelector('.stage__year')?.innerText || '',
        drillText: document.querySelector('.drill-bar')?.innerText.replace(/\\s+/g, ' ').trim() || null,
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
        rec(f'{tag}_drill_z_below_tools',
            (m['rects']['drillBar'] or {}).get('z', 99) < (m['rects']['tools'] or {}).get('z', -1),
            {'drillZ': (m['rects']['drillBar'] or {}).get('z'), 'toolsZ': (m['rects']['tools'] or {}).get('z')})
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
    page_errors = []
    console_errors = []
    page = ctx.new_page()
    page.on('request', lambda req: requests.append(req.url))
    page.on('pageerror', lambda e: page_errors.append(str(e)[:240]))
    page.on('console', lambda msg: console_errors.append(msg.text[:240]) if msg.type == 'error' else None)

    url = BASE + '/atlas/?year=2023&level=province&province=510000'
    page.goto(url, wait_until='domcontentloaded', timeout=45000)
    wait_loaded(page, min_paths=1)
    page.wait_for_timeout(500)
    m0 = layout_metrics(page)
    rec(f'{label}_initial_loaded', m0['activeLevel'] == ['省级'] and m0['paths'] == 1 and '2023' in m0['yearText'],
        {'paths': m0['paths'], 'active': m0['activeLevel'], 'yearText': m0['yearText']})
    page.screenshot(path=str(SHOTS / f'{label}-initial.png'))

    pt = interior_point(page, 0)
    rec(f'{label}_map_path_hit_point', bool(pt), {'pt': pt})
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
    pt = interior_point(page, 0)
    rec(f'{label}_map_path_hit_point_before_drill2', bool(pt), {'pt': pt})
    if touch:
        page.touchscreen.tap(pt[0], pt[1])
        page.wait_for_timeout(90)
        page.touchscreen.tap(pt[0], pt[1])
    else:
        page.mouse.dblclick(pt[0], pt[1], delay=40)
    page.wait_for_function(
        "() => document.querySelectorAll('.stage path.unit').length >= 10 && !document.querySelector('.stage__progress')",
        timeout=45000,
    )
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

    # 4) single touch tap a drilled prefecture opens detail while drill-bar stays usable
    pref_pt = interior_point(page, 0)
    rec(f'{label}_pref_path_hit_point', bool(pref_pt), {'pt': pref_pt})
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
    pref_pt = interior_point(page, 0)
    rec(f'{label}_pref_path_hit_point_for_county', bool(pref_pt), {'pt': pref_pt})
    if pref_pt:
        if touch:
            page.touchscreen.tap(pref_pt[0], pref_pt[1])
            page.wait_for_timeout(90)
            page.touchscreen.tap(pref_pt[0], pref_pt[1])
        else:
            page.mouse.dblclick(pref_pt[0], pref_pt[1], delay=40)
        page.wait_for_function(
            "() => { const b=document.querySelector('.drill-bar'); return b && b.innerText.includes('地级：阿坝藏族羌族自治州') && document.querySelectorAll('.stage path.unit').length >= 1 && !document.querySelector('.stage__progress'); }",
            timeout=45000,
        )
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

        # 6) single tap county opens detail while drill-bar stays usable; then back button tap returns
        cty_pt = interior_point(page, 0)
        rec(f'{label}_county_path_hit_point', bool(cty_pt), {'pt': cty_pt})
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
            back_box = page.locator('.drill-bar__back').bounding_box()
            if back_box:
                if touch:
                    page.touchscreen.tap(back_box['x'] + back_box['width'] / 2, back_box['y'] + back_box['height'] / 2)
                else:
                    page.mouse.click(back_box['x'] + back_box['width'] / 2, back_box['y'] + back_box['height'] / 2)
                page.wait_for_timeout(1200)
                wait_loaded(page, min_paths=10)
                page.wait_for_timeout(500)
                m_back = layout_metrics(page)
                q3 = parse_qs(urlparse(m_back['url']).query)
                rec(f'{label}_back_tap_returns_prefecture',
                    m_back['activeLevel'] == ['地级'] and m_back['paths'] == 21
                    and m_back['drillText'] is None and m_back['detail'] is None
                    and 'drillLevel' not in q3 and 'drillId' not in q3 and q3.get('province') == ['510000'],
                    {'active': m_back['activeLevel'], 'paths': m_back['paths'], 'drillText': m_back['drillText'],
                     'detail': m_back['detail'], 'url': m_back['url']})
                page.screenshot(path=str(SHOTS / f'{label}-after-back.png'))

    # 7) no unexpected network/side effects
    bad_rel = [u for u in requests if '/relations' in u]
    bad_attr = [u for u in requests if 'feature-attributes' in u or 'featureAttributes' in u]
    rec(f'{label}_no_relations_or_attribute_api_requests', not bad_rel and not bad_attr,
        {'relations': bad_rel[:3], 'attributes': bad_attr[:3]})
    rec(f'{label}_no_pageerror_or_console_error', not page_errors and not console_errors,
        {'pageerror': page_errors[:3], 'console_errors': console_errors[:3]})
    ctx.close()


def run_desktop(browser):
    ctx = browser.new_context(viewport={'width': 1440, 'height': 900}, locale='zh-CN')
    page_errors = []
    console_errors = []
    page = ctx.new_page()
    page.on('pageerror', lambda e: page_errors.append(str(e)[:240]))
    page.on('console', lambda msg: console_errors.append(msg.text[:240]) if msg.type == 'error' else None)
    page.goto(BASE + '/atlas/?year=2023&level=province&province=510000', wait_until='domcontentloaded', timeout=45000)
    wait_loaded(page, min_paths=1)
    page.wait_for_timeout(500)
    pt = interior_point(page, 0)
    page.mouse.dblclick(pt[0], pt[1], delay=40)
    page.wait_for_function(
        "() => document.querySelectorAll('.stage path.unit').length >= 10 && !document.querySelector('.stage__progress')",
        timeout=45000,
    )
    page.wait_for_timeout(700)
    m = layout_metrics(page)
    check_layout('desktop_drill_prefecture', m, expect_drill=True, detail_expected=False)
    page.screenshot(path=str(SHOTS / 'desktop-drill-prefecture.png'))
    # click drilled prefecture -> detail open shifts tools left; verify no overlap
    pt2 = interior_point(page, 0)
    page.mouse.click(pt2[0], pt2[1])
    page.wait_for_timeout(450)
    page.wait_for_selector('.detail', timeout=8000)
    m2 = layout_metrics(page)
    check_layout('desktop_drill_detail', m2, expect_drill=True, detail_expected=True)
    page.screenshot(path=str(SHOTS / 'desktop-drill-detail.png'))
    rec('desktop_no_pageerror_or_console_error', not page_errors and not console_errors,
        {'pageerror': page_errors[:3], 'console_errors': console_errors[:3]})
    ctx.close()


def main():
    global BASE, ROOT, SHOTS, HEADLESS
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default=BASE)
    parser.add_argument('--out-dir', type=Path, default=ROOT)
    parser.add_argument('--headed', action='store_true')
    args = parser.parse_args()
    target = urlparse(args.base_url)
    if target.scheme != 'http' or target.hostname not in ('127.0.0.1', 'localhost', '::1'):
        parser.error('base-url must be unauthenticated loopback HTTP')
    BASE = args.base_url.rstrip('/')
    ROOT = args.out_dir.resolve()
    SHOTS = ROOT / 'shots'
    SHOTS.mkdir(parents=True, exist_ok=True)
    HEADLESS = not args.headed
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=HEADLESS, args=['--disable-background-networking', '--no-sandbox'])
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
