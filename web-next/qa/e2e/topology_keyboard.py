#!/usr/bin/env python3
"""Keyboard-only regression for the topology editor accessibility form.

Builds the app into a throw-away directory (never touches dist/), serves it
through the isolated loopback harness, and mocks only the read APIs with a
synthetic pair of adjacent county polygons.  Every edit is performed through
the keyboard/form alternative (no pointerdown/mousedown/touchstart events):

  * select a region with the form select
  * select a shared vertex, fine-tune coordinates with Arrow keys, apply move
  * select a shared segment, adjust position with Arrow keys, insert a vertex
  * delete the inserted vertex
  * edit split-line coordinates in the form and complete a split

Run: python -B qa/e2e/topology_keyboard.py [--keep-build] [--headed]
Exit 0 = pass, 1 = assertion failure, 2 = environment blocked.
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from harness import IsolatedSite, PageLog, attach_monitors, install_network_guard  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

PROPERTIES_A = {
    "featureId": "a", "code": "990001", "name": "甲区", "level": "county",
    "provinceCode": "990000", "provinceName": "测试省", "year": 2026, "kind": "测试区", "version": 0,
}
PROPERTIES_B = {
    "featureId": "b", "code": "990002", "name": "乙区", "level": "county",
    "provinceCode": "990000", "provinceName": "测试省", "year": 2026, "kind": "测试区", "version": 0,
}
INITIAL_FEATURES = [
    {
        "type": "Feature",
        "properties": PROPERTIES_A,
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[100, 30], [101, 30], [101, 30.5], [101, 31], [100, 31], [100, 30]]],
        },
    },
    {
        "type": "Feature",
        "properties": PROPERTIES_B,
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[101, 30], [102, 30], [102, 31], [101, 31], [101, 30.5], [101, 30]]],
        },
    },
]
FIXTURE_CATALOG = {
    "year": 2026,
    "sourceYear": 2026,
    "inherited": False,
    "levels": {
        "province": [{"code": "990000", "name": "测试省", "count": 2, "bbox": [100, 30, 102, 31]}],
        "prefecture": [],
        "county": [{"code": "990000", "name": "测试省", "count": 2, "bbox": [100, 30, 102, 31]}],
    },
}


class Blocked(Exception):
    pass


def require(condition, message):
    if not condition:
        raise AssertionError(message)
    print("PASS", message, flush=True)


def install_fixture_route(context, base_url, log):
    origin = base_url.rstrip("/")

    def handler(route, request):
        parsed = urlsplit(request.url)
        if request.url.startswith(origin + "/api/"):
            path = parsed.path
            if path == "/api/years":
                body = {"years": [2026]}
            elif path == "/api/catalog":
                body = FIXTURE_CATALOG
            elif path == "/api/topology":
                body = {"type": "FeatureCollection", "features": copy.deepcopy(INITIAL_FEATURES)}
            elif path in ("/api/topology/reviews", "/api/reviews"):
                body = {"items": []}
            elif path == "/api/proposals":
                body = {"proposals": []}
            elif path == "/api/session":
                body = {"authenticated": True, "role": "user"}
            else:
                body = {"error": f"unexpected test API path: {path}"}
            route.fulfill(
                status=200,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=json.dumps(body, ensure_ascii=False),
            )
            return
        if parsed.scheme in ("data", "blob", "about") or request.url.startswith(origin):
            route.continue_()
            return
        log.blocked_external.append(request.url[:300])
        route.abort()

    context.route("**/*", handler)


def build_temp_dist(root, node):
    run_root = HERE / ".run"
    run_root.mkdir(parents=True, exist_ok=True)
    out_dir = Path(tempfile.mkdtemp(prefix="ctamap-topology-keyboard-build-", dir=str(run_root)))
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
    print(f"[build] {out_dir}", flush=True)
    return out_dir


def feature_paths(page):
    return page.evaluate(
        """() => { const out = {};
           for (const el of document.querySelectorAll('[data-testid="topology-canvas"] [data-feature-id]'))
             out[el.dataset.featureId] = el.getAttribute('d');
           return out; }"""
    )


def wait_paths(page, expected, timeout=15000):
    page.wait_for_function(
        """expected => { const out = {};
           for (const el of document.querySelectorAll('[data-testid="topology-canvas"] [data-feature-id]'))
             out[el.dataset.featureId] = el.getAttribute('d');
           const keys = Object.keys(expected);
           return Object.keys(out).length === keys.length && keys.every(key => out[key] === expected[key]); }""",
        arg=expected,
        timeout=timeout,
    )


def wait_paths_changed(page, baseline, timeout=15000):
    page.wait_for_function(
        """baseline => { const out = {};
           for (const el of document.querySelectorAll('[data-testid="topology-canvas"] [data-feature-id]'))
             out[el.dataset.featureId] = el.getAttribute('d');
           return Object.keys(baseline).every(key => Boolean(out[key]) && out[key] !== baseline[key]); }""",
        arg=baseline,
        timeout=timeout,
    )


def wait_feature_count(page, count, timeout=15000):
    page.wait_for_function(
        """n => document.querySelectorAll('[data-testid="topology-canvas"] [data-feature-id]').length === n""",
        arg=count,
        timeout=timeout,
    )


def save_button_text(page):
    return page.locator("button.save-button").inner_text()


def wait_ops(page, count, timeout=15000):
    if count == 0:
        page.wait_for_function(
            """() => !/·\\s*\\d/.test(document.querySelector('button.save-button')?.textContent || '')""",
            timeout=timeout,
        )
    else:
        page.wait_for_function(
            """n => new RegExp('·\\\\s*' + n + '(?!\\\\d)').test(document.querySelector('button.save-button')?.textContent || '')""",
            arg=count,
            timeout=timeout,
        )


def focus_and_press(page, locator, key):
    locator.focus()
    page.keyboard.press(key)


def set_text(page, locator, text):
    locator.focus()
    page.keyboard.press("Control+a")
    page.keyboard.type(str(text))


def open_editor(page, site):
    response = page.goto(
        site.base_url + "/edit/?year=2026&level=county&province=990000",
        wait_until="domcontentloaded",
        timeout=30000,
    )
    require(response is not None and response.ok, "打开 /edit/")
    page.get_by_test_id("topology-canvas").wait_for(state="visible", timeout=30000)
    page.locator('[data-testid="topology-canvas"] [data-feature-id]').first.wait_for(timeout=60000)
    require(page.get_by_test_id("topology-keyboard-editor").is_visible(), "键盘/表单编辑面板可见")


def run_keyboard_flow(browser, site, log):
    context = browser.new_context(viewport={"width": 1440, "height": 960}, locale="zh-CN")
    install_network_guard(context, site.base_url, log)
    install_fixture_route(context, site.base_url, log)
    page = context.new_page()
    page.add_init_script(
        """window.__pointerEvents = [];
           for (const type of ['pointerdown', 'mousedown', 'touchstart']) {
             document.addEventListener(type, () => window.__pointerEvents.push(type), true);
           }"""
    )
    attach_monitors(page, log)
    try:
        open_editor(page, site)
        baseline = feature_paths(page)
        require(set(baseline) == {"a", "b"}, "合成要素甲区/乙区加载完成")

        region_select = page.locator('select[aria-label="表单选择地区"]')
        require(region_select.is_visible() and region_select.is_enabled(), "表单选择地区可用")
        region_select.focus()
        region_select.select_option("a")
        page.wait_for_function(
            """() => new URL(location.href).searchParams.get('featureId') === 'a'""",
            timeout=10000,
        )
        require("甲区" in page.locator(".selection h2").inner_text(), "表单选择地区完成选点")

        vertex_select = page.locator('select[aria-label="选择边界顶点"]')
        page.wait_for_function(
            """() => document.querySelectorAll('select[aria-label="选择边界顶点"] option').length >= 2""",
            timeout=10000,
        )
        options = vertex_select.locator("option").all_inner_texts()
        require(any("101" in text and "30.5" in text for text in options), "顶点选择列出共享边界顶点")
        edge_select = page.locator('select[aria-label="选择加点线段"]')
        require(edge_select.locator("option").count() == 2, "线段加点列出两条共享线段")

        # ---- move: vertex selection + coordinate micro-adjustment + apply ----
        canvas = page.get_by_test_id("topology-canvas")
        focus_and_press(page, canvas, "2")
        require(page.get_by_role("button", name="拖点（2）", exact=True).get_attribute("aria-pressed") == "true",
                "键盘 2 切换到拖点工具")
        vertex_select.select_option("101,30.5")
        lon_input = page.locator('input[aria-label="顶点经度"]')
        lat_input = page.locator('input[aria-label="顶点纬度"]')
        require(lon_input.input_value() == "101" and lat_input.input_value() == "30.5", "选择顶点后回填当前坐标")
        lon_input.focus()
        page.keyboard.press("Tab")
        require(page.evaluate("() => document.activeElement?.getAttribute('aria-label')") == "顶点纬度",
                "Tab 从经度移动到纬度输入框")
        lon_input.focus()
        page.keyboard.press("ArrowRight")
        require(lon_input.input_value() == "101.001", "方向键 → 以步长 0.001 微调经度")
        lat_input.focus()
        page.keyboard.press("ArrowUp")
        require(lat_input.input_value() == "30.501", "方向键 ↑ 以步长 0.001 微调纬度")
        page.keyboard.press("ArrowDown")
        require(lat_input.input_value() == "30.5", "方向键 ↓ 恢复纬度")
        move_button = page.get_by_role("button", name="应用坐标（拖点）", exact=True)
        require(move_button.is_enabled(), "坐标变化后拖点按钮可用")
        focus_and_press(page, move_button, "Enter")
        wait_ops(page, 1)
        wait_paths_changed(page, baseline)
        require(all(feature_paths(page)[fid] != baseline[fid] for fid in ("a", "b")), "表单拖点同步更新甲区与乙区路径")
        require(page.get_by_role("button", name="撤销（Ctrl+Z）", exact=True).is_enabled(), "表单拖点产生撤销记录")
        focus_and_press(page, canvas, "Control+z")
        wait_ops(page, 0)
        wait_paths(page, baseline)
        require(feature_paths(page) == baseline, "Ctrl+Z 恢复拖点前路径")

        # ---- insert: edge selection + position fine-tune ----
        focus_and_press(page, canvas, "3")
        require(page.get_by_role("button", name="加点（3）", exact=True).get_attribute("aria-pressed") == "true",
                "键盘 3 切换到加点工具")
        edge_select.select_option("0")
        percent_input = page.locator('input[aria-label="加点位置百分比"]')
        percent_input.focus()
        page.keyboard.press("ArrowRight")
        require(percent_input.input_value() == "51", "方向键微调加点位置百分比")
        require("101" in page.get_by_test_id("keyboard-insert-point").inner_text()
                and "30.255" in page.get_by_test_id("keyboard-insert-point").inner_text(),
                "加点目标坐标随百分比更新")
        page.keyboard.press("ArrowLeft")
        require(percent_input.input_value() == "50", "方向键恢复加点位置 50%")
        insert_button = page.get_by_role("button", name="添加点", exact=True)
        focus_and_press(page, insert_button, "Enter")
        wait_ops(page, 1)
        wait_paths_changed(page, baseline)
        inserted = feature_paths(page)
        require(all(inserted[fid] != baseline[fid] for fid in ("a", "b")), "表单加点同步更新两侧边界")
        page.wait_for_function(
            """() => [...document.querySelectorAll('select[aria-label="选择边界顶点"] option')]
                     .some(option => option.value === '101,30.25')""",
            timeout=10000,
        )
        require(True, "插入后的新顶点出现在可编辑顶点列表")

        # ---- delete: delete the inserted shared vertex ----
        focus_and_press(page, canvas, "4")
        require(page.get_by_role("button", name="删点（4）", exact=True).get_attribute("aria-pressed") == "true",
                "键盘 4 切换到删点工具")
        delete_button = page.get_by_role("button", name="删除所选点", exact=True)
        require(delete_button.is_enabled(), "插入后自动选中的共享顶点可删除")
        focus_and_press(page, delete_button, "Enter")
        wait_ops(page, 2)
        wait_paths(page, baseline)
        require(feature_paths(page) == baseline, "表单删点恢复甲区与乙区原始路径")

        focus_and_press(page, canvas, "Control+z")
        focus_and_press(page, canvas, "Control+z")
        wait_ops(page, 0)
        wait_paths(page, baseline)
        require(feature_paths(page) == baseline, "连续撤销恢复到初始边界")

        # ---- split: coordinate form for split line ----
        focus_and_press(page, canvas, "5")
        require(page.get_by_role("button", name="分割（5）", exact=True).get_attribute("aria-pressed") == "true",
                "键盘 5 切换到分割工具")
        require(page.get_by_test_id("keyboard-split-editor").is_visible(), "分割线坐标表单可见")
        add_lon = page.locator('input[aria-label="分割线新点经度"]')
        add_lat = page.locator('input[aria-label="分割线新点纬度"]')
        add_point_button = page.get_by_role("button", name="添加分割点", exact=True)
        set_text(page, add_lon, "100.5")
        set_text(page, add_lat, "29.5")
        focus_and_press(page, add_point_button, "Enter")
        page.wait_for_function(
            """() => document.querySelectorAll('[data-testid="keyboard-split-editor"] .keyboard-editor__split-row').length === 1""",
            timeout=10000,
        )
        set_text(page, add_lon, "100.5")
        set_text(page, add_lat, "31.5")
        focus_and_press(page, add_point_button, "Enter")
        page.wait_for_function(
            """() => document.querySelectorAll('[data-testid="keyboard-split-editor"] .keyboard-editor__split-row').length === 2""",
            timeout=10000,
        )
        require("已选 2 个点" in page.locator(".split-fields").inner_text(), "表单添加两个分割线点")
        split_lon_2 = page.locator('input[aria-label="分割点 2 经度"]')
        split_lon_2.focus()
        page.keyboard.press("ArrowRight")
        require(split_lon_2.input_value() == "100.501", f"方向键微调已有分割点坐标（实际 {split_lon_2.input_value()!r}）")
        page.keyboard.press("ArrowLeft")
        require(split_lon_2.input_value() == "100.5", f"方向键恢复分割点坐标（实际 {split_lon_2.input_value()!r}）")
        set_text(page, page.locator(".split-fields input").nth(0), "丙区")
        set_text(page, page.locator(".split-fields input").nth(1), "990003")
        complete_button = page.get_by_role("button", name="完成分割", exact=True)
        focus_and_press(page, complete_button, "Enter")
        wait_ops(page, 1)
        wait_feature_count(page, 3)
        require(page.locator('select[aria-label="表单选择地区"] option').count() == 4,
                "表单分割新增丙区并进入地区列表")
        require(feature_paths(page)["a"] != baseline["a"], "分割后甲区路径改变")
        focus_and_press(page, canvas, "Control+z")
        wait_feature_count(page, 2)
        wait_ops(page, 0)
        wait_paths(page, baseline)
        require(feature_paths(page) == baseline, "Ctrl+Z 撤销分割恢复原始地图")

        pointer_events = page.evaluate("() => window.__pointerEvents || []")
        require(not pointer_events, f"全流程未触发指针事件 {pointer_events}")
        require(not log.page_errors, f"无页面脚本异常 {log.page_errors[:2]}")
        require(not log.console_errors, f"无控制台错误 {log.console_errors[:2]}")
        require(not log.blocked_external, f"未请求外部网络 {log.blocked_external[:2]}")
    finally:
        context.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--dist", type=Path, default=None, help="use an existing built dist instead of building")
    parser.add_argument("--keep-build", action="store_true")
    args = parser.parse_args()
    temp_build = None
    try:
        node = shutil.which("node")
        if not node:
            raise Blocked("node executable not found")
        dist = args.dist
        if dist is None:
            try:
                temp_build = dist = build_temp_dist(PROJECT_ROOT, node)
            except Exception as exc:
                raise Blocked(f"无法构建临时前端: {exc}") from exc
        with IsolatedSite(dist=dist) as site:
            log = PageLog()
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=not args.headed, args=["--disable-background-networking"])
                try:
                    run_keyboard_flow(browser, site, log)
                finally:
                    browser.close()
        print("ALL PASS 键盘/表单无障碍回归通过")
        return 0
    except Blocked as exc:
        print(f"BLOCKED {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"FAIL {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        if temp_build is not None and not args.keep_build:
            shutil.rmtree(temp_build, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
