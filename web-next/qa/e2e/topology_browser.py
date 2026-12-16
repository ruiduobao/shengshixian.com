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
import re
import sys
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


def editor_flow(browser, site, before):
    context, page, log = context_page(browser, site)
    try:
        open_editor(page, site)
        pair = shared_candidate(page, before)
        a, b = pair['first'], pair['second']
        require(a in before and b in before and a != b, '识别真实广东相邻面共边')
        # Select via real search so large irregular SVG path bounding boxes do not
        # produce an accidental click on a different polygon.
        page.get_by_placeholder('名称、代码或标识').fill(a)
        page.locator('.results button').first.click()
        page.get_by_role('button', name='增加点', exact=True).click()
        require(page.get_by_test_id('topology-edge').count() > 0, '选中面显示线段')
        page.get_by_role('button', name='移动点', exact=True).click()
        for _ in range(4):
            page.get_by_role('button', name='缩小地图').click()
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
        undo = page.get_by_role('button', name='撤销', exact=True)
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
        page.get_by_role('button', name='撤销', exact=True).click()
        require({a: path_d(page, a), b: path_d(page, b)} == original, '撤销恢复两侧边界')
        page.get_by_role('button', name='重做', exact=True).click()
        require({a: path_d(page, a), b: path_d(page, b)} == changed, '重做恢复两侧修改')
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
        require(not log.page_errors, f'编辑页面无脚本异常 {log.page_errors[:2]}')
        return proposal['id'], a, b, original, changed
    finally:
        context.close()


def review_flow(browser, site, proposal_id, a, b, before):
    # Distinct browser context, separate from the submitter's cookies/storage.
    context, page, log = context_page(browser, site, reviewer=True)
    try:
        page.goto(site.base_url + '/review/', wait_until='domcontentloaded')
        result = page.evaluate('''async id => {
          const list=await fetch('/api/topology/reviews?status=pending', {credentials:'same-origin'});
          let data; try { data=await list.json(); } catch { data=null; }
          if (!list.ok) return {status:list.status, data};
          const item=(data?.items || []).find(p=>String(p.id)===String(id));
          if (!item) return {status:list.status, missing:true};
          const res=await fetch('/api/topology/reviews', {method:'POST', credentials:'same-origin',
            headers:{'Content-Type':'application/json'},
            body:JSON.stringify({id,decision:'accept',reason:'隔离独立会话审核'})});
          let body; try { body=await res.json(); } catch { body=null; }
          return {status:res.status, body, item};
        }''', proposal_id)
        if result['status'] in (401, 403, 404, 405, 503):
            raise Blocked(f"独立审阅会话或拓扑审核接口不可用 HTTP {result['status']}")
        require(not result.get('missing'), '独立审阅会话可见待审提案')
        require(result['status'] == 200 and result.get('body', {}).get('status') == 'accepted', '独立会话采纳提案')
        changes = {str(c['id']): c for c in result['item'].get('changes', [])}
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
