#!/usr/bin/env python3
"""Isolated browser acceptance for the topology editor, against a built site.

    python -B qa/e2e/topology_browser.py --dist <built-directory> [--headed]

Uses the local isolated harness, real 2026 Guangdong features, and a separate
reviewer browser context. No routes or geometry are mocked. Review uses the
isolated review token and /api/topology/reviews; unsupported local topology or
review APIs are reported as BLOCKED, never treated as a pass. Exit 0=pass,
1=assertion failure, 2=environment/API blocked. The harness owns its temporary
server and database; no existing preview or production service is used.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlencode

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from harness import IsolatedSite, PageLog, attach_monitors, install_network_guard  # noqa: E402
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout  # noqa: E402

YEAR, PROVINCE, LEVEL = 2026, '440000', 'county'
SCOPE = urlencode({'year': YEAR, 'level': LEVEL, 'province': PROVINCE})


class Blocked(Exception):
    pass


def require(condition, message):
    if not condition:
        raise AssertionError(message)
    print('PASS', message, flush=True)


def collection(site):
    status, data = site.request('GET', '/api/topology?' + SCOPE, timeout=90)
    if status != 200 or not isinstance(data, dict) or data.get('type') != 'FeatureCollection':
        raise Blocked(f'隔离拓扑图层接口不可用 HTTP {status}: {str(data)[:200]}')
    features = data.get('features')
    if not isinstance(features, list) or len(features) < 2:
        raise Blocked('广东地级拓扑图层没有足够的真实要素')
    return {str(f.get('properties', {}).get('featureId')): f for f in features}


def context_page(browser, site, mobile=False, reviewer=False):
    options = {'viewport': {'width': 390, 'height': 844} if mobile else {'width': 1440, 'height': 900},
               'locale': 'zh-CN', 'is_mobile': mobile, 'has_touch': mobile}
    if reviewer:
        options['extra_http_headers'] = {'X-Review-Token': site.review_token}
    context = browser.new_context(**options)
    log = PageLog()
    install_network_guard(context, site.base_url, log)
    page = context.new_page()
    attach_monitors(page, log)
    return context, page, log


def open_editor(page, site):
    response = page.goto(site.base_url + '/edit/?' + SCOPE, wait_until='domcontentloaded')
    require(response is not None and response.ok, '打开 /edit/')
    page.get_by_test_id('topology-canvas').wait_for(state='visible', timeout=30000)
    page.locator('[data-testid="topology-canvas"] [data-feature-id]').first.wait_for(timeout=60000)
    require(page.get_by_role('region', name='边界地图').is_visible(), '进入即见地图')
    require(page.get_by_role('group', name='地图工具').is_visible(), '地图工具可见')
    require(page.get_by_role('combobox', name='省份').input_value() == PROVINCE, '地图范围为广东')


def shared_candidate(page, before):
    ids = {f['properties'].get('code'): fid for fid, f in before.items()}
    a, b = ids.get('440305'), ids.get('440306')
    require(bool(a and b), '真实数据包含南山区与宝安区')
    points = page.evaluate(r"""([a,b]) => {
      const edges = new Map(), incident = new Map();
      for (const p of document.querySelectorAll('[data-testid="topology-canvas"] [data-feature-id]')) {
        const id=p.dataset.featureId;
        for (const ring of (p.getAttribute('d') || '').split(/(?=M)/)) {
          const pts=[...ring.matchAll(/[ML](-?[\d.eE+]+),(-?[\d.eE+]+)/g)].map(m=>[+m[1],+m[2]]);
          for (let i=0;i+1<pts.length;i++) {
            const x=pts[i].join(','), y=pts[i+1].join(','); if(x===y) continue;
            const key=[x,y].sort().join('|');
            if(!edges.has(key)) edges.set(key,new Set()); edges.get(key).add(id);
            for(const point of [x,y]) { if(!incident.has(point)) incident.set(point,new Set()); incident.get(point).add(key); }
          }
        }
      }
      const result=[];
      for(const [point, links] of incident) {
        if(links.size!==2) continue;
        if([...links].every(k=>edges.get(k).size===2 && edges.get(k).has(a) && edges.get(k).has(b)))
          result.push(point.split(',').map(Number));
      }
      return result;
    }""", [a,b])
    require(bool(points), '算法确认南山宝安共边中间点的两条相连边均共享')
    print('共边中间点候选数:', len(points), flush=True)
    return {'first': a, 'second': b, 'points': points}


def path_d(page, feature_id):
    return page.locator('[data-testid="topology-canvas"] [data-feature-id]').evaluate_all(
        '(nodes,id) => nodes.find(n => n.dataset.featureId === id)?.getAttribute("d") || null', feature_id)


def shortcut_and_selection_flow(page):
    canvas = page.get_by_test_id('topology-canvas')
    # Find a genuinely clickable polygon interior, then select it with the mouse.
    hit = page.evaluate('''() => {
      const svg = document.querySelector('[data-testid="topology-canvas"]');
      const r = svg.getBoundingClientRect();
      for (let y = Math.max(r.top + 5, 5); y < Math.min(r.bottom - 5, innerHeight); y += 8)
        for (let x = Math.max(r.left + 5, 5); x < Math.min(r.right - 5, innerWidth); x += 8) {
          const el = document.elementFromPoint(x, y);
          if (el?.matches('[data-feature-id]')) return {x, y, id: el.dataset.featureId};
        }
      return null;
    }''')
    require(bool(hit), '地图上找到可点击的地区')
    page.mouse.click(hit['x'], hit['y'])
    page.wait_for_function('(id) => new URL(location.href).searchParams.get("featureId") === id', arg=hit['id'])
    selected = canvas.locator('[data-feature-id]').evaluate_all(
        '(nodes,id) => nodes.find(n => n.dataset.featureId === id)?.classList.contains("is-selected")', hit['id'])
    require(selected, '鼠标点击地图选中地区并更新 URL')

    tools = [('1', '选择'), ('2', '移动点'), ('3', '增加点'), ('4', '删除点'), ('5', '分割')]
    for key, label in tools:
        page.keyboard.press(key)
        require(page.get_by_role('button', name=f'{label}（{key}）', exact=True).get_attribute('aria-pressed') == 'true',
                f'快捷键 {key} 切换到{label}')
    page.keyboard.press('Escape')
    require(page.get_by_role('button', name='选择（1）', exact=True).get_attribute('aria-pressed') == 'true',
            'Escape 返回选择工具')
    search = page.get_by_placeholder(re.compile('名称、代码或标识'))
    search.fill('')
    search.press('2')
    require(search.input_value() == '2' and
            page.get_by_role('button', name='选择（1）', exact=True).get_attribute('aria-pressed') == 'true',
            '输入框内的数字不会触发地图快捷键')
    search.fill('')
    page.get_by_role('button', name='选择（1）', exact=True).click()
    transform = lambda: canvas.locator('g').first.get_attribute('transform')
    initial = transform()
    nav_button = page.get_by_role('button', name='画布放大')
    nav_before = nav_button.bounding_box()
    require(bool(nav_before) and nav_before['width'] >= 40 and nav_before['height'] >= 40,
            f'画布导航按钮具有可点击尺寸 {nav_before}')
    page.keyboard.press('+')
    require(transform() != initial, '+ 快捷键放大地图')
    nav_after = nav_button.bounding_box()
    require(bool(nav_after) and all(abs(nav_after[k] - nav_before[k]) < 1 for k in ('x', 'y', 'width', 'height')),
            '缩放地图时画布导航按钮位置和屏幕尺寸保持稳定')
    enlarged = transform()
    page.keyboard.press('-')
    require(transform() != enlarged, '- 快捷键缩小地图')
    page.keyboard.press('+')
    before_fit = transform()
    page.keyboard.press('f')
    fitted = transform()
    require(fitted != before_fit, 'F 快捷键定位选中地区')
    page.keyboard.press('0')
    require(transform() != fitted, '0 快捷键恢复全图范围')


def editor_flow(browser, site, before):
    context, page, log = context_page(browser, site)
    try:
        open_editor(page, site)
        shortcut_and_selection_flow(page)
        pair = shared_candidate(page, before)
        a, b = pair['first'], pair['second']
        require(a in before and b in before and a != b, '识别真实广东相邻面共边')
        # Select via real search so large irregular SVG path bounding boxes do not
        # produce an accidental click on a different polygon.
        page.get_by_placeholder(re.compile('名称、代码或标识')).fill(a)
        page.locator('.results button').first.click()
        page.get_by_role('button', name='增加点（3）', exact=True).click()
        require(page.get_by_test_id('topology-edge').count() > 0, '选中面显示线段')
        page.get_by_role('button', name='移动点（2）', exact=True).click()
        for _ in range(4):
            page.get_by_role('button', name='画布缩小').click()
        vertices = page.get_by_test_id('topology-vertex')
        vertices.first.wait_for(timeout=10000)
        page.get_by_test_id('topology-canvas').scroll_into_view_if_needed()
        points = page.evaluate('''points => {
          const keys = new Set(points.map(p=>p.join(','))), found=[];
          for (const el of document.querySelectorAll('[data-testid="topology-vertex"]')) {
            const x=+el.getAttribute('cx'), y=+el.getAttribute('cy');
            if (!keys.has([x,y].join(','))) continue;
            const p=el.ownerSVGElement.createSVGPoint(); p.x=x;p.y=y;
            const q=p.matrixTransform(el.getScreenCTM());
            const rect=el.ownerSVGElement.getBoundingClientRect();
            if (q.x>rect.left && q.x<rect.right && q.y>rect.top && q.y<rect.bottom && q.x>0 && q.x<innerWidth && q.y>0 && q.y<innerHeight) found.push({x:q.x,y:q.y,cx:x,cy:y});
          }
          return found;
        }''', pair['points'])
        require(bool(points), '定位屏幕可见的共边顶点')
        original = {a: path_d(page, a), b: path_d(page, b)}
        require(all(original.values()), '两个相邻面的原始路径可见')
        point = points[len(points) // 2]
        page.mouse.move(point['x'], point['y'])
        page.mouse.wheel(0, -6000)
        page.wait_for_timeout(300)
        hit = page.evaluate('''points => {
          const keys=new Set(points.map(p=>p.join(',')));
          for (const el of document.querySelectorAll('[data-testid="topology-vertex"]')) {
            const x=+el.getAttribute('cx'),y=+el.getAttribute('cy');
            if(!keys.has([x,y].join(','))) continue;
            const pt=el.ownerSVGElement.createSVGPoint(); pt.x=x;pt.y=y;
            const q=pt.matrixTransform(el.getScreenCTM());
            if(document.elementFromPoint(q.x,q.y)===el)
              return {x:q.x,y:q.y,cx:x,cy:y,transform:el.parentElement.getAttribute('transform'),hit:true};
          }
          return null;
        }''', pair['points'])
        require(bool(hit and hit['hit']), f'放大后鼠标命中目标共边中间顶点 {hit}')
        undo = page.get_by_role('button', name='撤销（Ctrl+Z）', exact=True)
        page.mouse.move(hit['x'], hit['y'])
        page.mouse.down()
        page.mouse.move(hit['x'] + 5, hit['y'] + 4, steps=6)
        page.mouse.up()
        require(undo.is_enabled(), f"共边顶点拖动产生撤销记录；提示={page.locator('[role=alert]').all_text_contents()}")
        changed = {a: path_d(page, a), b: path_d(page, b)}
        print('拖动诊断:', before[a]['properties'].get('name'), before[b]['properties'].get('name'),
              '两侧变化=', [changed[k] != original[k] for k in (a, b)],
              '提示=', page.locator('[role="alert"]').all_text_contents(), flush=True)
        require(all(changed[k] != original[k] for k in (a, b)), '拖动共边顶点后两侧边界均变化')
        page.keyboard.press('Control+z')
        require({a: path_d(page, a), b: path_d(page, b)} == original, 'Ctrl+Z 撤销并恢复两侧边界')
        page.keyboard.press('Control+Shift+z')
        require({a: path_d(page, a), b: path_d(page, b)} == changed, 'Ctrl+Shift+Z 重做并恢复两侧修改')
        page.keyboard.press('Control+z')
        require({a: path_d(page, a), b: path_d(page, b)} == original, '再次撤销恢复两侧边界')
        page.keyboard.press('Control+y')
        require({a: path_d(page, a), b: path_d(page, b)} == changed, 'Ctrl+Y 重做并恢复两侧修改')
        page.get_by_placeholder('填写资料来源或依据').fill('隔离自动化测试依据')
        page.get_by_placeholder('说明修改原因').fill('隔离自动化测试共边拖动')
        with page.expect_response(lambda r: '/api/topology' in r.url and r.request.method == 'POST', timeout=60000) as sent:
            page.get_by_role('button', name='提交待复核').click()
        response = sent.value
        if response.status in (401, 403, 404, 405, 503):
            raise Blocked(f'隔离拓扑提交接口不可用 HTTP {response.status}')
        require(response.ok, f'送审成功 HTTP {response.status}')
        proposal = response.json()
        require(proposal.get('status') == 'pending' and proposal.get('id') is not None, '提案待复核')
        current = collection(site)
        require(all(current[fid]['geometry'] == before[fid]['geometry'] for fid in (a, b)),
                '待审核期间两侧正式几何未改变')
        self_review = page.evaluate('''async ({id, token}) => {
          const res = await fetch('/api/topology/reviews', {method:'POST', credentials:'same-origin',
            headers:{'Content-Type':'application/json', 'X-Review-Token':token},
            body:JSON.stringify({id, decision:'accept', reason:'检查作者不能审核'})});
          return res.status;
        }''', {'id': proposal['id'], 'token': site.review_token})
        require(self_review in (403, 409), f'提交者即使持审核令牌也不能审核自己的提案 HTTP {self_review}')
        current = collection(site)
        require(all(current[fid]['geometry'] == before[fid]['geometry'] for fid in (a, b)),
                '自审被拒后两侧正式几何未改变')
        require(not log.page_errors, f'编辑页面无脚本异常 {log.page_errors[:2]}')
        return proposal['id'], a, b, original, changed
    finally:
        context.close()


def review_flow(browser, site, proposal_id, a, b, before):
    # Distinct browser context, separate from the submitter's cookies/storage.
    context, page, log = context_page(browser, site, reviewer=True)
    try:
        page.goto(site.base_url + '/review/', wait_until='domcontentloaded')
        page.get_by_label('审阅口令', exact=True).fill(site.review_token)
        section = page.locator('.tp-section')
        item_button = section.locator('.tp-item').filter(has_text=f'拓扑变更批次 #{proposal_id}')
        item_button.wait_for(state='visible', timeout=60000)
        item_button.click()
        require(section.locator('.tp-change').count() >= 2, '独立审核页面显示多面变更')
        require(section.locator('.tp-geo-svg').count() > 0, '审核页面显示修订前后图形对照')
        result = page.evaluate('''async id => {
          const res=await fetch('/api/topology/reviews?status=pending', {credentials:'same-origin'});
          const data=await res.json();
          return {status:res.status, item:(data?.items || []).find(p=>String(p.id)===String(id))};
        }''', proposal_id)
        require(result['status'] == 200 and bool(result.get('item')), '独立审阅会话可见待审提案')
        changes = {str(c['id']): c for c in result['item'].get('changes', [])}
        section.locator('#tp-review-reason').fill('隔离独立会话审核')
        with page.expect_response(lambda r: '/api/topology/reviews' in r.url and r.request.method == 'POST', timeout=60000) as accepted:
            section.get_by_role('button', name='采纳批次', exact=True).click()
        response = accepted.value
        require(response.status == 200 and response.json().get('status') == 'accepted', '独立审核页面采纳提案')
        require(a in changes and b in changes, '审核提案包含两个相邻面')
        current = collection(site)
        for fid in (a, b):
            require(current[fid]['geometry'] != before[fid]['geometry'], f'采纳后 {fid} 几何已更新')
            require(current[fid]['geometry'] == changes[fid]['after']['geometry'], f'采纳后 {fid} 与提案一致')
        page.goto(site.base_url + '/edit/?' + SCOPE, wait_until='domcontentloaded')
        page.get_by_test_id('topology-canvas').wait_for(state='visible', timeout=30000)
        page.locator('[data-testid="topology-canvas"] [data-feature-id]').first.wait_for(timeout=60000)
        first = {fid: path_d(page, fid) for fid in (a, b)}
        page.reload(wait_until='domcontentloaded')
        page.locator('[data-testid="topology-canvas"] [data-feature-id]').first.wait_for(timeout=60000)
        require({fid: path_d(page, fid) for fid in (a, b)} == first and all(first.values()), '刷新后两侧地图保持采纳结果')
        require(not log.page_errors, f'审核页面无脚本异常 {log.page_errors[:2]}')
    finally:
        context.close()


def mobile_flow(browser, site):
    context, page, log = context_page(browser, site, mobile=True)
    try:
        open_editor(page, site)
        layout = page.evaluate('''() => {
          const map = document.querySelector('[data-testid="topology-canvas"]').getBoundingClientRect();
          const sidebar = document.querySelector('.sidebar').getBoundingClientRect();
          return {viewport: document.documentElement.clientWidth,
                  width: document.documentElement.scrollWidth,
                  mapBottom: map.bottom, sidebarTop: sidebar.top};
        }''')
        require(layout['width'] <= layout['viewport'] + 1, f'手机页面无横向溢出 {layout}')
        require(layout['sidebarTop'] >= layout['mapBottom'], '手机布局中提交面板位于地图下方')
        page.get_by_role('combobox', name='省份').select_option('330000')
        page.wait_for_function("() => new URL(location.href).searchParams.get('province') === '330000'", timeout=60000)
        page.locator('[data-testid="topology-canvas"] [data-feature-id]').first.wait_for(timeout=60000)
        require(page.get_by_role('combobox', name='省份').input_value() == '330000', '手机切换浙江并更新 URL')
        page.get_by_role('combobox', name='层级').select_option('county')
        page.wait_for_function("() => new URL(location.href).searchParams.get('level') === 'county'", timeout=60000)
        page.locator('[data-testid="topology-canvas"] [data-feature-id]').first.wait_for(timeout=60000)
        require(page.get_by_test_id('topology-canvas').is_visible(), '手机切换县级后地图可见')
        require(not log.page_errors, f'手机页面无脚本异常 {log.page_errors[:2]}')
    finally:
        context.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dist', type=Path, default=None)
    parser.add_argument('--headed', action='store_true')
    args = parser.parse_args()
    try:
        # Keep Python, Playwright and Chromium temporary files on D: as well as
        # the harness database. Retain the run directory for later inspection.
        if HERE.drive.upper() != 'D:':
            raise Blocked('测试脚本必须位于 D 盘，以保证临时文件和隔离数据库位于 D 盘')
        run_root = HERE / '.run'
        run_root.mkdir(parents=True, exist_ok=True)
        temp_root = Path(tempfile.mkdtemp(prefix='topology-browser-', dir=str(run_root)))
        for name in ('TEMP', 'TMP', 'TMPDIR'):
            os.environ[name] = str(temp_root)
        tempfile.tempdir = str(temp_root)
        print(f'浏览器临时目录: {temp_root}', flush=True)
        with IsolatedSite(dist=args.dist, keep_temp=True) as site:
            before = collection(site)
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=not args.headed, args=['--disable-background-networking'])
                try:
                    proposal_id, a, b, _, _ = editor_flow(browser, site, before)
                    review_flow(browser, site, proposal_id, a, b, before)
                    mobile_flow(browser, site)
                finally:
                    browser.close()
        print('PASS 全部拓扑浏览器检查')
        return 0
    except Blocked as exc:
        print(f'BLOCKED {exc}', file=sys.stderr)
        return 2
    except Exception as exc:
        print(f'FAIL {type(exc).__name__}: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
