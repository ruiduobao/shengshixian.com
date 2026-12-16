#!/usr/bin/env python3
"""Independent browser test for EditorMap add/delete point drawing.

Builds the app into a throw-away directory (never touches dist/), serves it
through the isolated loopback harness, and mocks only the read APIs with a
synthetic MultiPolygon fixture.  The test then drives the real Editor page with
desktop mouse and mobile touch input.
"""

from __future__ import annotations

import argparse
import json
import hashlib
import re
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import harness  # noqa: E402
from harness import IsolatedSite, PageLog, attach_monitors  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

MAIN_OUTER = [
    [0, 0], [10, 0], [10, 4], [8, 4], [8, 8], [2, 8], [2, 4], [0, 4], [0, 0]
]
MAIN_HOLE = [[4, 1], [6, 1], [5, 3], [4, 1]]
ISLAND = [[20, 0], [22, 0], [21, 2], [20, 0]]
TRAP = [[33, 2], [31, 0], [30, 3], [32, 2], [32, 5], [33, 2]]

FIXTURE_FEATURE = {
    "type": "Feature",
    "properties": {
        "featureId": "draw-test-1",
        "code": "990000",
        "name": "绘制测试要素",
        "level": "province",
        "provinceCode": "990000",
        "provinceName": "绘制测试省",
        "year": 2026,
    },
    "geometry": {
        "type": "MultiPolygon",
        "coordinates": [[MAIN_OUTER, MAIN_HOLE], [ISLAND], [TRAP]],
    },
}

FIXTURE_CATALOG = {
    "year": 2026,
    "sourceYear": 2026,
    "levels": {
        "province": [{"code": "990000", "name": "绘制测试省", "count": 1}],
        "prefecture": [],
        "county": [],
    },
}


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print(f"  ok  {message}")


def polygons(geometry):
    if geometry.get("type") == "MultiPolygon":
        return geometry["coordinates"]
    return [geometry["coordinates"]]


def counts(geometry):
    return [[len(ring) for ring in polygon] for polygon in polygons(geometry)]


def check_closed(geometry):
    closed = all(
        len(ring) >= 4 and ring[0][0] == ring[-1][0] and ring[0][1] == ring[-1][1]
        for polygon in polygons(geometry)
        for ring in polygon
    )
    check(closed, "环保持闭合且至少 4 个坐标点（3 个不同顶点 + 闭合点）")


def check_other_rings_unchanged(before, after, polygon_index, ring_index):
    before_polygons = polygons(before)
    after_polygons = polygons(after)
    check(len(before_polygons) == len(after_polygons), "多边形部件数量不变")
    for p_index, (before_polygon, after_polygon) in enumerate(zip(before_polygons, after_polygons)):
        check(len(before_polygon) == len(after_polygon), f"部件 {p_index} 的环/孔洞数量不变")
        for r_index, (before_ring, after_ring) in enumerate(zip(before_polygon, after_polygon)):
            if p_index == polygon_index and r_index == ring_index:
                continue
            check(before_ring == after_ring, f"未选中的部件/环保持原样（{p_index}-{r_index}）")


def read_geometry(page):
    text = page.evaluate(
        "() => { const el = document.querySelector('.geometry-json pre'); return el ? el.textContent : '' }"
    )
    if not text:
        raise AssertionError("geometry JSON is not rendered")
    return json.loads(text)


def wait_geometry(page, predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            current = read_geometry(page)
        except Exception as exc:  # page may be mid-reload
            last = exc
        else:
            if predicate(current):
                return current
        page.wait_for_timeout(50)
    raise AssertionError(f"timed out waiting for geometry condition; last={last!r}")


def install_fixture_route(context, base_url, log):
    origin = base_url.rstrip("/")

    def handler(route, request):
        if request.url.startswith(origin + "/api/"):
            path = request.url.split(origin, 1)[1].split("?", 1)[0]
            if path == "/api/catalog":
                body = FIXTURE_CATALOG
            elif path in ("/api/features", "/api/topology"):
                body = {"type": "FeatureCollection", "features": [{"type": "Feature", "properties": FIXTURE_FEATURE["properties"], "geometry": json.loads(json.dumps(FIXTURE_FEATURE["geometry"]))}]}
            elif path == "/api/proposals":
                body = {"proposals": []}
            elif path == "/api/session":
                body = {"authenticated": True, "role": "test"}
            else:
                body = {"error": "unexpected test API path"}
            route.fulfill(
                status=200,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=json.dumps(body, ensure_ascii=False),
            )
            return
        if request.url.startswith("data:") or request.url.startswith("blob:") or request.url.startswith("about:"):
            route.continue_()
            return
        if request.url.startswith(origin):
            route.continue_()
            return
        log.blocked_external.append(request.url[:300])
        route.abort()

    context.route("**/*", handler)


def enter_attributes(page):
    page.wait_for_selector('.topology-editor', timeout=15000)
    page.wait_for_function(
        r"""() => {
          const editor = document.querySelector('.topology-editor');
          const count = editor?.querySelector('.changes p')?.textContent || '';
          return !editor?.querySelector('.map-area [role="status"]')
            && /原始\s*[1-9]\d*\s*个要素/.test(count);
        }""", timeout=30000,
    )
    before = parse_qs(urlsplit(page.url).query)
    page.get_by_role('button', name='属性编辑', exact=True).click()
    page.wait_for_url(lambda url: parse_qs(urlsplit(str(url)).query).get('mode') == ['attributes'], timeout=15000)
    after = parse_qs(urlsplit(page.url).query)
    for key in ('year', 'level', 'province', 'featureId'):
        check(after.get(key) == before.get(key), f'切换属性编辑保留 {key}')
    page.wait_for_selector('.editor-page', timeout=15000)


def open_editor(page, base_url):
    response = page.goto(
        base_url + "/edit/?year=2026&level=province",
        wait_until="domcontentloaded",
        timeout=30000,
    )
    check(response is not None and response.status == 200, "编辑页返回 200")
    enter_attributes(page)
    page.wait_for_function(
        """() => (document.querySelector('.feature-head__name')?.textContent || '').includes('绘制测试要素')""",
        timeout=20000,
    )
    page.locator(".field-tab", has_text="边界几何").first.click()
    page.wait_for_selector(".editor-map.is-editable", timeout=10000)
    page.wait_for_selector(".editor-map__tool-btn", timeout=10000)
    page.wait_for_selector(".geometry-json pre", state="attached", timeout=10000)


def reload_editor(page):
    page.reload(wait_until="domcontentloaded")
    check(parse_qs(urlsplit(page.url).query).get('mode') == ['attributes'], '刷新后保留属性编辑模式')
    page.wait_for_selector(".editor-page", timeout=15000)
    page.wait_for_function(
        """() => (document.querySelector('.feature-head__name')?.textContent || '').includes('绘制测试要素')""",
        timeout=20000,
    )
    page.locator(".field-tab", has_text="边界几何").first.click()
    page.wait_for_selector(".editor-map.is-editable", timeout=10000)
    page.wait_for_selector(".geometry-json pre", state="attached", timeout=10000)


def open_advanced(page):
    details = page.locator("details.geometry-advanced")
    if details.count() and details.first.get_attribute("open") is None:
        details.locator("summary").first.click()
    page.wait_for_timeout(100)


def select_component_ring(page, component, ring):
    open_advanced(page)
    if component is not None:
        page.select_option("#editor-component", str(component))
        page.wait_for_timeout(150)
    if ring is not None:
        ring_select = page.locator("#editor-ring")
        if ring_select.is_enabled() and ring_select.input_value() != str(ring):
            ring_select.select_option(str(ring))
            page.wait_for_timeout(150)


def handle_points(page):
    points = page.eval_on_selector_all(
        ".vertex-handle__hit",
        """els => els.map(el => ({x: Number(el.getAttribute('cx')), y: Number(el.getAttribute('cy'))}))""",
    )
    if not points:
        raise AssertionError("no vertex handles rendered")
    return points


def stage_box(page):
    page.locator(".editor-map__stage").evaluate(
        "el => el.scrollIntoView({block: 'center', inline: 'nearest'})"
    )
    page.wait_for_timeout(120)
    box = page.locator(".editor-map__svg").bounding_box()
    if not box:
        raise AssertionError("SVG has no bounding box")
    return box


def view_to_screen(box, point):
    return (
        box["x"] + point["x"] / 1000.0 * box["width"],
        box["y"] + point["y"] / 620.0 * box["height"],
    )


def edge_midpoint_screen(page, edge_index=0):
    points = handle_points(page)
    first = points[edge_index % len(points)]
    second = points[(edge_index + 1) % len(points)]
    mid = {"x": (first["x"] + second["x"]) / 2.0, "y": (first["y"] + second["y"]) / 2.0}
    return view_to_screen(stage_box(page), mid)


def vertex_screen(page, index):
    point = handle_points(page)[index % len(handle_points(page))]
    return view_to_screen(stage_box(page), point)


def click_insert_mode(page, touch=False):
    button = page.get_by_role("button", name="线段增点")
    if touch:
        button.tap()
    else:
        button.click()
    page.wait_for_function(
        """() => document.querySelector('.editor-map')?.classList.contains('is-inserting')""",
        timeout=5000,
    )


def assert_no_page_errors(log, label):
    check(not log.page_errors, f"{label} 无页面异常: {log.page_errors[:2]}")
    check(not log.console_errors, f"{label} 无控制台错误: {log.console_errors[:2]}")
    check(not log.blocked_external, f"{label} 未请求外部网络: {log.blocked_external[:2]}")


def run_desktop(browser, site, log):
    print("[desktop] EditorMap 增删点、撤销、拓扑与拖动")
    context = browser.new_context(viewport={"width": 1440, "height": 980}, locale="zh-CN")
    install_fixture_route(context, site.base_url, log)
    page = context.new_page()
    attach_monitors(page, log)
    try:
        open_editor(page, site.base_url)
        initial = read_geometry(page)
        check(counts(initial) == [[9, 4], [4], [6]], f"初始几何含主岛+孔洞+岛屿多部件 {counts(initial)}")
        check_closed(initial)

        hint = page.locator(".editor-map__hint").inner_text()
        check("线段增点" in hint and "删除所选点" in hint, "提示同时说明选线段增点与选点删除")
        delete_button = page.get_by_role("button", name="删除所选点")
        insert_button = page.get_by_role("button", name="线段增点")
        check(delete_button.is_disabled(), "未选顶点时删除按钮禁用")
        check("点选顶点后按「删除所选点」" in hint, "未选点时提示先点选顶点再删除")
        check(not insert_button.is_disabled(), "几何有效时线段增点可用")

        # 原顶点拖动契约：首移动压一次撤销，拖动后仍可撤销。
        points_before = handle_points(page)
        check(len(points_before) == 8, "所选外环显示 8 个可拖动顶点")
        sx, sy = vertex_screen(page, 1)
        page.mouse.move(sx, sy)
        page.mouse.down()
        page.mouse.move(sx + 9, sy + 8, steps=4)
        page.mouse.up()
        dragged = wait_geometry(page, lambda g: g != initial)
        check_other_rings_unchanged(initial, dragged, 0, 0)
        check_closed(dragged)
        check(dragged["coordinates"][0][0][1] != MAIN_OUTER[1], "拖动顶点修改了所选环坐标")
        page.get_by_role("button", name="撤销", exact=True).click()
        restored = wait_geometry(page, lambda g: g == initial)
        check(restored == initial, "顶点拖动后撤销恢复原始几何")

        # 外环插点：只增加所选环顶点，其余部件/孔洞不变。
        click_insert_mode(page)
        check(page.locator(".ring-edge-hit").count() == 8, "增点模式为所选环线段提供可触控命中区")
        ex, ey = edge_midpoint_screen(page, 0)
        page.mouse.click(ex, ey)
        inserted = wait_geometry(page, lambda g: counts(g) == [[10, 4], [4], [6]])
        check_other_rings_unchanged(initial, inserted, 0, 0)
        check_closed(inserted)
        check("已插入顶点" in page.locator(".editor-map__hint").inner_text(), "插点成功后有明确反馈")
        check(len(page.locator(".vertex-handle.is-selected").all()) == 1, "新插入顶点自动选中")
        check(not delete_button.is_disabled(), "新插入顶点后删除按钮可用")

        # 删除所选顶点：恢复原始闭合环，其余部件/孔洞不变。
        delete_button.click()
        deleted = wait_geometry(page, lambda g: g == initial)
        check(deleted == initial, "删除所选顶点后几何精确恢复，未删除任何部件或环")
        check("其他部件、外环与孔洞未改动" in page.locator(".editor-map__hint").inner_text(), "删点反馈说明其他分量未改动")

        # 每次增/删各只占一个撤销步骤。
        page.get_by_role("button", name="撤销", exact=True).click()
        after_undo_delete = wait_geometry(page, lambda g: counts(g) == [[10, 4], [4], [6]])
        check(after_undo_delete == inserted, "撤销删点恢复插入后的几何")
        page.get_by_role("button", name="撤销", exact=True).click()
        after_undo_insert = wait_geometry(page, lambda g: g == initial)
        check(after_undo_insert == initial, "撤销插点恢复原始几何（每次操作一个快照）")

        # 孔洞插点与删除；外环和其他部件保持不变。
        reload_editor(page)
        initial = read_geometry(page)
        select_component_ring(page, None, 1)
        check(len(handle_points(page)) == 3, "切换孔洞环后显示 3 个顶点")
        click_insert_mode(page)
        ex, ey = edge_midpoint_screen(page, 0)
        page.mouse.click(ex, ey)
        hole_inserted = wait_geometry(page, lambda g: counts(g) == [[9, 5], [4], [6]])
        check_other_rings_unchanged(initial, hole_inserted, 0, 1)
        check_closed(hole_inserted)
        check(hole_inserted["coordinates"][0][0] == initial["coordinates"][0][0], "孔洞插点不改动外环")
        check("已插入顶点" in page.locator(".editor-map__hint").inner_text(), "孔洞环也可选线段插点")
        page.get_by_role("button", name="删除所选点").click()
        hole_deleted = wait_geometry(page, lambda g: g == initial)
        check(hole_deleted == initial, "孔洞删点恢复原始几何，孔洞未被误删")

        # 最小闭合：3 顶点岛屿不能删除任一点，按钮禁用并说明。
        reload_editor(page)
        initial = read_geometry(page)
        select_component_ring(page, 1, 0)
        check(len(handle_points(page)) == 3, "3 顶点岛屿部件显示 3 个顶点")
        vx, vy = vertex_screen(page, 0)
        page.mouse.click(vx, vy)
        page.wait_for_function(
            """() => document.querySelectorAll('.vertex-handle.is-selected').length === 1""",
            timeout=5000,
        )
        delete_button = page.get_by_role("button", name="删除所选点")
        hint = page.locator(".editor-map__hint").inner_text()
        check(delete_button.is_disabled(), "3 顶点环上删除按钮被禁用")
        check("至少保留 3 个" in hint, "最小闭合禁用原因可见")
        check(read_geometry(page) == initial, "最小闭合保护下几何未被修改")
        check(not page.get_by_role("button", name="线段增点").is_disabled(), "3 顶点环仍可安全增点")

        # 岛屿增点后变为 4 顶点，可删除新点并恢复；不误删岛屿分量。
        click_insert_mode(page)
        ex, ey = edge_midpoint_screen(page, 0)
        page.mouse.click(ex, ey)
        island_inserted = wait_geometry(page, lambda g: counts(g) == [[9, 4], [5], [6]])
        check_other_rings_unchanged(initial, island_inserted, 1, 0)
        check_closed(island_inserted)
        page.get_by_role("button", name="删除所选点").click()
        island_deleted = wait_geometry(page, lambda g: g == initial)
        check(island_deleted == initial, "岛屿增点后删点恢复，未误删岛屿部件")

        # 自交保护：删除某点会自交时禁用删除并说明；插点仍可用。
        reload_editor(page)
        initial = read_geometry(page)
        select_component_ring(page, 2, 0)
        check(len(handle_points(page)) == 5, "自交陷阱部件显示 5 个顶点")
        vx, vy = vertex_screen(page, 0)
        page.mouse.click(vx, vy)
        page.wait_for_function(
            """() => document.querySelectorAll('.vertex-handle.is-selected').length === 1""",
            timeout=5000,
        )
        delete_button = page.get_by_role("button", name="删除所选点")
        hint = page.locator(".editor-map__hint").inner_text()
        check(delete_button.is_disabled(), "删点会自交时删除按钮被禁用")
        check("自相交" in hint and "不能删除该顶点" in hint, "自交删除禁用原因可见")
        check(not page.get_by_role("button", name="线段增点").is_disabled(), "合法环仍可增点")
        check(read_geometry(page) == initial, "自交删除保护下几何未被修改")

        # 拖动目标会造成自交时，同样不提交几何、不压撤销。
        reload_editor(page)
        initial = read_geometry(page)
        select_component_ring(page, 2, 0)
        handles = handle_points(page)
        box = stage_box(page)
        # 通过三个已知顶点的屏幕位置做仿射外推，得到 (27.5, -1) 的屏幕点。
        p1, p0, p2 = handles[1], handles[0], handles[2]
        u, v = -1.4375, 0.625  # (31,0)+u*(2,2)+v*(-1,3) = (27.5,-1)
        bad_view = {
            "x": p1["x"] + u * (p0["x"] - p1["x"]) + v * (p2["x"] - p1["x"]),
            "y": p1["y"] + u * (p0["y"] - p1["y"]) + v * (p2["y"] - p1["y"]),
        }
        start_x, start_y = view_to_screen(box, p0)
        bad_x, bad_y = view_to_screen(box, bad_view)
        page.mouse.move(start_x, start_y)
        page.mouse.down()
        page.mouse.move(bad_x, bad_y, steps=1)
        page.mouse.up()
        page.wait_for_timeout(200)
        hint = page.locator(".editor-map__hint").inner_text()
        check(read_geometry(page) == initial, "拖动导致自交时几何保持原样")
        check("未修改几何" in hint or "不可用" in hint, "拖动自交被拒绝时有原因提示")
        undo_button = page.get_by_role("button", name="撤销", exact=True)
        check(undo_button.is_disabled(), "被拒绝的自交拖动未产生撤销快照")

        assert_no_page_errors(log, "桌面")
        print("[desktop] PASS")
    finally:
        context.close()


def run_mobile(browser, site, log):
    print("[mobile] 手机按钮与触控插点")
    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        locale="zh-CN",
        is_mobile=True,
        has_touch=True,
    )
    install_fixture_route(context, site.base_url, log)
    page = context.new_page()
    attach_monitors(page, log)
    try:
        open_editor(page, site.base_url)
        initial = read_geometry(page)
        buttons = page.locator(".editor-map__tool-btn")
        check(buttons.count() == 3, "手机工具栏显示 3 个操作按钮")
        map_box = page.locator(".editor-map").bounding_box()
        for index in range(buttons.count()):
            button = buttons.nth(index)
            box = button.bounding_box()
            check(box is not None and box["height"] >= 40, f"手机按钮 {index + 1} 高度适用于触控: {box and round(box['height'], 1)}px")
            check(
                box is not None
                and box["x"] >= map_box["x"] - 1
                and box["x"] + box["width"] <= map_box["x"] + map_box["width"] + 1,
                f"手机按钮 {index + 1} 完整位于组件宽度内",
            )
        overflow = page.evaluate(
            "() => { const el = document.querySelector('.editor-map'); return el.scrollWidth - el.clientWidth; }"
        )
        check(overflow <= 2, f"组件在 390px 视口无横向溢出: {overflow}px")
        hint = page.locator(".editor-map__hint").inner_text()
        check("线段增点" in hint and "删除所选点" in hint, "手机端提示可见")

        # 未选点和 3 顶点环禁用原因在手机上同样可见。
        select_component_ring(page, 1, 0)
        vx, vy = vertex_screen(page, 0)
        page.touchscreen.tap(vx, vy)
        page.wait_for_function(
            """() => document.querySelectorAll('.vertex-handle.is-selected').length === 1""",
            timeout=5000,
        )
        delete_button = page.get_by_role("button", name="删除所选点")
        check(delete_button.is_disabled(), "手机端点选 3 顶点岛屿后删除按钮禁用")
        check("至少保留 3 个" in page.locator(".editor-map__hint").inner_text(), "手机端最小闭合说明可见")

        # 回到主外环，触控点击线段插点。
        reload_editor(page)
        initial = read_geometry(page)
        click_insert_mode(page, touch=True)
        check(page.get_by_role("button", name="线段增点").get_attribute("aria-pressed") == "true", "手机增点按钮激活状态可读")
        ex, ey = edge_midpoint_screen(page, 0)
        page.touchscreen.tap(ex, ey)
        inserted = wait_geometry(page, lambda g: counts(g) == [[10, 4], [4], [6]])
        check_other_rings_unchanged(initial, inserted, 0, 0)
        check_closed(inserted)
        check("已插入顶点" in page.locator(".editor-map__hint").inner_text(), "手机触控线段插点成功")
        check(not delete_button.is_disabled(), "手机端插入后删除按钮可用")
        delete_button.tap()
        check(wait_geometry(page, lambda g: g == initial) == initial, '手机触控删除插入点后恢复原几何')
        page.get_by_role('button', name='拖动/选点').tap()
        x, y = vertex_screen(page, 1)
        cdp = context.new_cdp_session(page)
        cdp.send('Input.dispatchTouchEvent', {'type': 'touchStart', 'touchPoints': [{'x': x, 'y': y, 'id': 1}]})
        cdp.send('Input.dispatchTouchEvent', {'type': 'touchMove', 'touchPoints': [{'x': x + 8, 'y': y + 8, 'id': 1}]})
        cdp.send('Input.dispatchTouchEvent', {'type': 'touchEnd', 'touchPoints': []})
        moved = wait_geometry(page, lambda g: g != initial)
        check_other_rings_unchanged(initial, moved, 0, 0)
        check_closed(moved)
        check(moved['coordinates'][0][0][1] != initial['coordinates'][0][0][1], '手机触控拖动顶点成功')
        page.get_by_role('button', name='撤销', exact=True).tap()
        check(wait_geometry(page, lambda g: g == initial) == initial, '手机触控拖动可撤销')
        assert_no_page_errors(log, "手机")
        print("[mobile] PASS")
    finally:
        context.close()


def run_isolated_review(browser, site):
    print("[isolated] 真实要素几何提交及页面审核")
    log = PageLog()
    context = browser.new_context(viewport={"width": 1440, "height": 980}, locale="zh-CN")
    harness.install_network_guard(context, site.base_url, log)
    page = context.new_page()
    attach_monitors(page, log)
    try:
        page.goto(site.base_url + "/edit/?year=2018&level=prefecture&province=370000", wait_until="domcontentloaded")
        enter_attributes(page)
        page.wait_for_function("() => document.querySelectorAll('.feature-item').length > 0", timeout=30000)
        page.locator('#editor-search').fill('莱芜')
        page.locator('.feature-item', has_text='莱芜').first.click(timeout=10000)
        page.locator('.field-tab', has_text='边界几何').first.click()
        page.wait_for_selector('.editor-map.is-editable', timeout=10000)
        original = read_geometry(page)
        page.get_by_role('button', name='聚焦所选部件').click()
        click_insert_mode(page)
        points = handle_points(page)
        edge_index = max(range(len(points)), key=lambda i: (points[i]['x'] - points[(i + 1) % len(points)]['x']) ** 2 + (points[i]['y'] - points[(i + 1) % len(points)]['y']) ** 2)
        x, y = edge_midpoint_screen(page, edge_index)
        page.mouse.click(x, y)
        try:
            edited = wait_geometry(page, lambda g: g != original)
        except AssertionError as exc:
            raise AssertionError(f"真实要素插点未成功: {page.locator('.editor-map__hint').inner_text()}") from exc
        check_other_rings_unchanged(original, edited, 0, 0)
        check_closed(edited)
        feature_id = page.evaluate("() => new URL(location.href).searchParams.get('featureId')")
        page.locator('#editor-source').fill('隔离测试来源')
        page.locator('#editor-reason').fill('隔离测试几何插点及审核')
        with page.expect_response(lambda r: '/api/proposals' in r.url and r.request.method == 'POST', timeout=20000) as response_info:
            page.locator('.btn--submit').click()
        response = response_info.value
        payload = response.json()
        check(response.ok and 'proposal' in payload, f"隔离库几何提交成功 HTTP {response.status}: {payload.get('error', '')}")
        proposal = payload['proposal']
        proposal_id = proposal['id']
        check(proposal['status'] == 'pending' and proposal['field'] == 'geometry', '提交状态为待审核且字段为几何')
        check(json.loads(proposal['newValue']) == edited, '隔离库保存的完整几何与界面编辑结果一致')
        page.wait_for_selector('.form-alert--success', timeout=10000)
        status, listing = site.request('GET', f'/api/proposals?year=2018&featureId={feature_id}')
        check(status == 200 and any(item['id'] == proposal_id for item in listing['proposals']), '隔离库提案可重新读取')
        page.goto(site.base_url + '/review/', wait_until='domcontentloaded')
        page.wait_for_selector('input[aria-label="审阅口令"]', timeout=15000)
        page.locator('input[aria-label="审阅口令"]').fill(site.review_token)
        page.locator('.auth-apply').click()
        page.wait_for_selector('.proposal-item', timeout=20000)
        page.locator('input[aria-label="关键词筛选"]').fill(feature_id)
        page.locator('.proposal-item', has_text=feature_id).first.click(timeout=10000)
        page.locator('#review-reason').fill('隔离库测试采纳')
        with page.expect_response(lambda r: '/api/reviews' in r.url and r.request.method == 'POST', timeout=20000) as review_info:
            page.locator('.action-section button', has_text='采纳建议').click()
        review_response = review_info.value
        check(review_response.ok, f'页面审核采纳成功 HTTP {review_response.status}')
        status, accepted = site.request('GET', '/api/reviews?status=accepted', token=site.review_token)
        check(status == 200 and any(item['id'] == proposal_id for item in accepted['proposals']), '采纳状态已写入隔离库并可读取')
        status, listing = site.request('GET', f'/api/proposals?year=2018&featureId={feature_id}')
        saved = next(item for item in listing['proposals'] if item['id'] == proposal_id)
        check(saved['status'] == 'accepted' and json.loads(saved['newValue']) == edited, '审核后几何与采纳状态保持一致')
        check(not log.page_errors, f'提交及审核页面无异常 {log.page_errors[:2]}')
        check(not log.blocked_external, '提交及审核未访问外部网络')
        print('[isolated] PASS')
    finally:
        context.close()


def file_digest(path):
    if not path.exists():
        return None
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def build_temp_dist(root, node):
    out_dir = Path(tempfile.mkdtemp(prefix="ctamap-editor-map-build-"))
    vite = root / "node_modules" / "vite" / "bin" / "vite.js"
    result = subprocess.run(
        [str(node), str(vite), "build", str(root), "--outDir", str(out_dir), "--emptyOutDir"],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    if result.returncode != 0:
        raise RuntimeError(f"temporary build failed:\n{result.stdout}\n{result.stderr}")
    if not (out_dir / "index.html").is_file():
        raise RuntimeError("temporary build produced no index.html")
    print(f"[build] {out_dir}")
    return out_dir


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--build-dir", default="")
    parser.add_argument("--keep-build", action="store_true")
    args = parser.parse_args()

    root = PROJECT_ROOT
    dist_index = root / "dist" / "index.html"
    dist_stat_before = dist_index.stat() if dist_index.exists() else None
    real_db = root / 'runtime' / 'proposals.sqlite'
    real_db_before = file_digest(real_db)
    temp_build = None
    build_dir = Path(args.build_dir) if args.build_dir else None
    try:
        if build_dir is None:
            node = shutil.which("node")
            if not node:
                raise RuntimeError("node executable not found")
            temp_build = build_dir = build_temp_dist(root, node)
        site = IsolatedSite(dist=build_dir)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--disable-background-networking"])
            try:
                with site:
                    desktop_log = PageLog()
                    run_desktop(browser, site, desktop_log)
                    mobile_log = PageLog()
                    run_mobile(browser, site, mobile_log)
                    run_isolated_review(browser, site)
            finally:
                browser.close()
        dist_stat_after = dist_index.stat() if dist_index.exists() else None
        check(
            (dist_stat_before is None and dist_stat_after is None)
            or (
                dist_stat_before is not None
                and dist_stat_after is not None
                and dist_stat_before.st_size == dist_stat_after.st_size
                and dist_stat_before.st_mtime_ns == dist_stat_after.st_mtime_ns
            ),
            "临时构建未覆盖 dist/index.html",
        )
        check(file_digest(real_db) == real_db_before, '真实提案库 SHA-256 未变化')
        print("ALL PASS")
    finally:
        if temp_build is not None and not args.keep_build:
            shutil.rmtree(temp_build, ignore_errors=True)
        elif temp_build is not None:
            print(f"[build kept] {temp_build}")


if __name__ == "__main__":
    main()
