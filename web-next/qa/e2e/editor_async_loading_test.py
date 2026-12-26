#!/usr/bin/env python3
"""Isolated browser regression for Editor.vue async editor chunks.

    python -B qa/e2e/editor_async_loading_test.py --dist <built-directory> \
        [--shots-dir <directory>] [--report <json>]

Verifies for both TopologyEditor and AttributeEditor that:
  * a delayed chunk shows a visible loading component immediately (never blank);
  * a failed chunk shows an actionable error component plus retry entry;
  * clicking "重试加载" really reloads the page and mounts the editor;
  * a timed-out chunk (20s) shows the timeout error and recovers after retry.

Only loopback requests are allowed; API reads are fulfilled with synthetic
fixtures so no delivery data or production service is touched. Screenshots and
a JSON report are written for independent review. Exit 0 = pass, 1 = fail.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from harness import IsolatedSite  # noqa: E402
from playwright.async_api import async_playwright  # noqa: E402

FEATURE = {
    "type": "Feature",
    "properties": {
        "featureId": "test-1",
        "code": "990001",
        "name": "测试地区",
        "level": "prefecture",
        "provinceCode": "990000",
        "provinceName": "测试省",
        "year": 2026,
        "kind": "prefecture",
    },
    "geometry": {
        "type": "Polygon",
        "coordinates": [[[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]],
    },
}
CATALOG = {
    "year": 2026,
    "sourceYear": 2026,
    "levels": {
        "province": [{"code": "990000", "name": "测试省", "count": 1}],
        "prefecture": [{"code": "990000", "name": "测试省", "count": 1}],
        "county": [],
    },
}
ROOT_VERSION = "a" * 64
META = {
    "ok": True,
    "rootVersion": ROOT_VERSION,
    "scope": "full",
    "fullCoverage": True,
    "partial": False,
    "previewOnly": False,
    "coverage": {"mode": "full", "complete": True, "fullCoverage": True, "notNationwide": False},
}
TOPOLOGY_URL = "/edit/?year=2026&level=province"
ATTRIBUTE_URL = "/edit/?year=2026&level=prefecture&province=990000&mode=attributes"


def api_payload(path):
    if path == "/api/years":
        return {"years": [2026]}
    if path == "/api/catalog":
        return CATALOG
    if path in ("/api/topology", "/api/features"):
        return {"type": "FeatureCollection", "features": [FEATURE]}
    if path == "/api/native-features-meta":
        return META
    if path == "/api/native-features":
        return {
            "type": "FeatureCollection",
            "features": [FEATURE],
            "precision": "native",
            "rootVersion": ROOT_VERSION,
            "scope": "full",
            "fullCoverage": True,
            "partial": False,
            "previewOnly": False,
            "coverage": META["coverage"],
            "catalogueOnlyIds": [],
            "warnings": [],
            "reviewedOverlay": None,
        }
    if path == "/api/proposals":
        return {"proposals": []}
    if path == "/api/session":
        return {"authenticated": True, "role": "test"}
    return {"ok": True}


class ChunkController:
    def __init__(self, pattern, mode="pass"):
        self.pattern = re.compile(pattern)
        self.mode = mode
        self.requests = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.hold = asyncio.Event()

    async def handle(self, route, request):
        self.requests += 1
        if self.mode == "fail":
            await route.abort("failed")
        elif self.mode == "delay":
            self.started.set()
            await self.release.wait()
            await route.continue_()
        elif self.mode == "hang":
            self.started.set()
            await self.hold.wait()
            try:
                await route.abort("failed")
            except Exception:
                pass
        else:
            await route.continue_()


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print(f"  ok  {message}", flush=True)


async def make_context(browser, site, controller):
    context = await browser.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN")
    origin = urlsplit(site.base_url)

    async def handler(route, request):
        parsed = urlsplit(request.url)
        if parsed.scheme in ("data", "blob", "about"):
            return await route.continue_()
        if parsed.hostname not in ("127.0.0.1", "localhost") or (parsed.port or 80) != (origin.port or 80):
            return await route.abort()
        if parsed.path.startswith("/assets/") and controller.pattern.search(parsed.path):
            return await controller.handle(route, request)
        if parsed.path.startswith("/api/"):
            return await route.fulfill(
                status=200,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=json.dumps(api_payload(parsed.path), ensure_ascii=False),
            )
        return await route.continue_()

    await context.route("**/*", handler)
    return context


async def wait_loading(page, label):
    loading = page.locator('[data-editor-async-state="loading"]')
    await loading.wait_for(state="visible", timeout=10000)
    text = await loading.inner_text()
    check(f"正在加载{label}" in text, f"{label}延迟时显示加载界面: {text!r}")
    box = await loading.bounding_box()
    check(bool(box) and box["width"] > 0 and box["height"] > 0, f"{label}加载界面可见且占据页面区域")


RAW_ERROR_LEAK_TOKENS = (
    "Failed to fetch", "dynamically imported", "Loading chunk", "http://", "https://",
    "127.0.0.1", ".js", "TypeError", "ReferenceError", "Error:", "at ", "stack",
    "timed out", "20000", "ms",
)


def assert_no_raw_error_leak(text, label):
    for token in RAW_ERROR_LEAK_TOKENS:
        check(token not in text, f"{label}错误界面不泄漏原始错误信息 {token!r}: {text!r}")


async def wait_error(page, label):
    error = page.locator('[data-editor-async-state="error"]')
    await error.wait_for(state="visible", timeout=15000)
    text = await error.inner_text()
    check(f"{label}暂时未能加载" in text, f"{label}失败后显示错误界面")
    check(f"{label}暂时未能加载，请稍后重试。" in text, f"{label}失败后显示固定中文错误提示")
    assert_no_raw_error_leak(text, label)
    check(await page.locator('[data-editor-retry]').is_visible(), f"{label}错误界面提供重试入口")


async def scenario_delayed(browser, site, shots, label, url, chunk_pattern, target_selector, shot_prefix):
    controller = ChunkController(chunk_pattern, "delay")
    context = await make_context(browser, site, controller)
    page = await context.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    try:
        await page.goto(site.base_url + url, wait_until="domcontentloaded")
        await wait_loading(page, label)
        await page.screenshot(path=str(shots / f"{shot_prefix}-loading.png"))
        controller.release.set()
        await page.locator(target_selector).wait_for(state="visible", timeout=15000)
        check(controller.requests == 1, f"{label} chunk 延迟后完成加载（请求数 {controller.requests}）")
        await page.wait_for_timeout(300)
        await page.screenshot(path=str(shots / f"{shot_prefix}-loaded.png"))
        check(not errors, f"{label}延迟场景无未捕获页面异常: {errors[:2]}")
    finally:
        await context.close()


async def scenario_failure_retry(browser, site, shots, label, url, chunk_pattern, target_selector, shot_prefix):
    controller = ChunkController(chunk_pattern, "fail")
    context = await make_context(browser, site, controller)
    page = await context.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    try:
        await page.goto(site.base_url + url, wait_until="domcontentloaded")
        await wait_error(page, label)
        error_text = await page.locator('[data-editor-async-state="error"]').inner_text()
        check(f"{label}暂时未能加载，请稍后重试。" in error_text,
              f"{label}错误界面展示固定中文提示")
        assert_no_raw_error_leak(error_text, label)
        check(await page.locator('[data-editor-retry]').is_visible(), f"{label}失败界面保留重试入口")
        await page.screenshot(path=str(shots / f"{shot_prefix}-error.png"))
        controller.mode = "pass"
        await page.locator('[data-editor-retry]').click()
        await page.locator(target_selector).wait_for(state="visible", timeout=15000)
        check(controller.requests >= 2, f"{label}重试后重新请求 chunk（请求数 {controller.requests}）")
        check(page.url.startswith(site.base_url + "/edit/") and "mode=attributes" in page.url if "mode=attributes" in url else
              page.url.startswith(site.base_url + "/edit/"), f"{label}重试保留地址参数: {page.url}")
        await page.wait_for_timeout(300)
        await page.screenshot(path=str(shots / f"{shot_prefix}-retried.png"))
        check(not errors, f"{label}失败重试场景无未捕获页面异常: {errors[:2]}")
    finally:
        await context.close()


async def scenario_timeout_retry(browser, site, shots):
    controller = ChunkController(r"/assets/TopologyEditor-[^/]+\.js$", "hang")
    context = await make_context(browser, site, controller)
    page = await context.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    try:
        await page.goto(site.base_url + TOPOLOGY_URL, wait_until="domcontentloaded")
        await wait_loading(page, "边界编辑器")
        error = page.locator('[data-editor-async-state="error"]')
        await error.wait_for(state="visible", timeout=25000)
        text = await error.inner_text()
        check("边界编辑器加载超时" in text, "边界编辑器 chunk 超时后显示超时提示")
        check("请检查网络后重试" in text, "超时提示引导检查网络后重试")
        check("20000" not in text and "ms" not in text and "超过" not in text,
              "超时错误界面不暴露内部毫秒字段")
        assert_no_raw_error_leak(text, "边界编辑器")
        check(await page.locator('[data-editor-retry]').is_visible(), "超时错误界面提供重试入口")
        await page.screenshot(path=str(shots / "topology-timeout.png"))
        controller.mode = "pass"
        controller.hold.set()
        await page.locator('[data-editor-retry]').click()
        await page.locator(".topology-editor").wait_for(state="visible", timeout=15000)
        check(controller.requests >= 2, f"超时后重试重新请求 chunk（请求数 {controller.requests}）")
        await page.wait_for_timeout(300)
        await page.screenshot(path=str(shots / "topology-timeout-retried.png"))
        check(not errors, f"超时重试场景无未捕获页面异常: {errors[:2]}")
    finally:
        await context.close()


async def run(args):
    shots = Path(args.shots_dir).resolve() if args.shots_dir else PROJECT_ROOT / "runtime" / "screenshots" / "editor-async-loading"
    shots.mkdir(parents=True, exist_ok=True)
    dist = Path(args.dist).resolve() if args.dist else PROJECT_ROOT / "dist"
    report = {
        "schema": "ctamap.editor_async_loading_browser_regression.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "dist": str(dist),
        "screenshots_dir": str(shots),
        "scenarios": [],
        "status": "running",
    }
    with IsolatedSite(dist=dist) as site:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--disable-background-networking"])
            try:
                scenarios = [
                    ("topology-delayed", lambda: scenario_delayed(
                        browser, site, shots, "边界编辑器", TOPOLOGY_URL,
                        r"/assets/TopologyEditor-[^/]+\.js$", ".topology-editor", "topology")),
                    ("topology-failure-retry", lambda: scenario_failure_retry(
                        browser, site, shots, "边界编辑器", TOPOLOGY_URL,
                        r"/assets/TopologyEditor-[^/]+\.js$", ".topology-editor", "topology")),
                    ("topology-timeout-retry", lambda: scenario_timeout_retry(browser, site, shots)),
                    ("attribute-delayed", lambda: scenario_delayed(
                        browser, site, shots, "属性编辑器", ATTRIBUTE_URL,
                        r"/assets/AttributeEditor-[^/]+\.js$", ".editor-page", "attribute")),
                    ("attribute-failure-retry", lambda: scenario_failure_retry(
                        browser, site, shots, "属性编辑器", ATTRIBUTE_URL,
                        r"/assets/AttributeEditor-[^/]+\.js$", ".editor-page", "attribute")),
                ]
                for name, fn in scenarios:
                    print(f"[{name}]", flush=True)
                    await fn()
                    report["scenarios"].append({"name": name, "status": "pass"})
                    print(f"  PASS {name}", flush=True)
            finally:
                await browser.close()
    report["status"] = "pass"
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("ALL PASS", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dist", default="")
    parser.add_argument("--shots-dir", default="")
    parser.add_argument("--report", default="")
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except Exception as exc:
        print(f"FAIL: {type(exc).__name__}: {exc}", flush=True)
        raise


if __name__ == "__main__":
    main()
