#!/usr/bin/env python3
"""Compare 页遥感底图入口/图层切换浏览器回归（离线，无外部网络）。

    python -B qa/e2e/compare_basemap.py [--dist DIR] [--headed] [--no-sandbox]

覆盖：
  1. 初始只渲染行政边界：不加载 AtlasBasemap 模块、无底图 SVG、无瓦片请求；
  2. 打开底图面板并有意识启用后才动态加载图源与底图，发出可见瓦片请求；
  3. 图源清单来自既有 atlasSatelliteSources（门禁默认：localhost 10 源 / 公开 8 源；
     本测试无显式配置，含 OSM/NASA/Google/Esri/Bing/高德，默认不得出现 geovis/jilin），
     切换图源会按新服务重新取瓦片并更新署名；
  4. 面板内滚轮不缩放 Compare 地图（viewBox 不变），关闭/卸载后底图移除；
  5. 桌面 1440×900 与手机 390×844 两套视口都不会让底图面板溢出视口。

服务与数据：
  * 复用 qa/e2e/harness.py 的一次性本地服务器（仅 dist 静态构建 + 隔离提案库）；
  * /api/* 与合法瓦片域名由 Playwright route 在内存中回放最小夹具/1×1 PNG；
    未匹配的外部 host 由兜底 route 统一记录并 abort，断言零意外外发，不读写交付库。
"""
from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from harness import IsolatedSite  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)
ROOT_VERSION = "compare-basemap-smoke-v1"
MIN_ATLAS_SOURCE_COUNT = 8


def feature(year: int, code: str, name: str, bbox: list[float]) -> dict:
    x0, y0, x1, y1 = bbox
    return {
        "type": "Feature",
        "properties": {
            "featureId": f"{year}-{code}",
            "code": code,
            "name": name,
            "level": "prefecture",
            "provinceCode": "370000",
            "provinceName": "山东省",
            "year": year,
            "kind": "地级市",
        },
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]],
        },
    }


def api_payload(parsed) -> dict | None:
    query = parse_qs(parsed.query)
    if parsed.path == "/api/years":
        return {"years": [2018, 2019]}
    if parsed.path == "/api/files":
        return {
            "precision": "native",
            "scope": {"availableYears": [2018, 2019]},
            "files": [
                {"year": 2018, "bytes": 1024, "url": "/api/download?year=2018"},
                {"year": 2019, "bytes": 1024, "url": "/api/download?year=2019"},
            ],
        }
    if parsed.path == "/api/catalog":
        year = int(query.get("year", ["2018"])[0])
        return {
            "year": year,
            "sourceYear": year,
            "inherited": False,
            "levels": {
                "province": [{"code": "370000", "name": "山东省", "count": 1, "bbox": [114.8, 34.4, 122.7, 38.4]}],
                "prefecture": [
                    {"code": "370100", "name": "济南市", "count": 1, "bbox": [116.6, 36.5, 117.5, 37.0]},
                    {"code": "370200", "name": "青岛市", "count": 1, "bbox": [120.0, 36.0, 120.7, 36.5]},
                ],
                "county": [],
            },
        }
    if parsed.path == "/api/native-features-meta":
        return {
            "ok": True,
            "rootVersion": ROOT_VERSION,
            "scope": "compare-basemap-smoke",
            "fullCoverage": True,
            "partial": False,
            "previewOnly": False,
        }
    if parsed.path == "/api/native-features":
        year = int(query.get("year", ["2018"])[0])
        level = query.get("level", ["prefecture"])[0]
        province = query.get("province", ["370000"])[0]
        features = []
        if level == "prefecture":
            features = [
                feature(year, "370100", "济南市", [116.7, 36.55, 117.4, 36.95]),
                feature(year, "370200", "青岛市", [120.1, 36.05, 120.6, 36.45]),
            ]
        return {
            "type": "FeatureCollection",
            "year": year,
            "level": level,
            "province": province,
            "precision": "native",
            "rootVersion": ROOT_VERSION,
            "scope": "compare-basemap-smoke",
            "fullCoverage": True,
            "partial": False,
            "previewOnly": False,
            "features": features,
            "catalogueOnlyIds": [],
            "warnings": [],
            "reviewedOverlay": {"applied": False, "status": "none", "count": 0, "scopeCount": 0},
            "historicalReference": False,
            "precisionNote": "",
        }
    if parsed.path == "/api/reviews":
        return {"proposals": []}
    return None


def run_viewport(browser, base_url: str, viewport: dict, label: str) -> dict:
    context = browser.new_context(viewport=viewport)
    page = context.new_page()
    page_errors = []
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    tile_urls = []
    unexpected_external = []

    def external_guard(route):
        parsed = urlsplit(route.request.url)
        if parsed.scheme in ("data", "blob", "about") or parsed.hostname in {"127.0.0.1", "localhost", "::1"}:
            route.continue_()
            return
        unexpected_external.append(route.request.url)
        route.abort("blockedbyclient")

    def api_handler(route):
        parsed = urlsplit(route.request.url)
        if parsed.path == "/api/auth/session":
            route.fulfill(status=200, content_type="application/json", body='{"authenticated":false}')
            return
        payload = api_payload(parsed)
        if payload is None:
            route.fulfill(status=404, content_type="application/json", body='{"error":"not mocked"}')
            return
        route.fulfill(status=200, content_type="application/json", body=json.dumps(payload, ensure_ascii=False))

    def tile_handler(route):
        tile_urls.append(route.request.url)
        route.fulfill(status=200, content_type="image/png", body=PNG)

    # 兜底 guard 先注册（Playwright 后注册 route 优先匹配）；API 与全部合法瓦片随后显式 mock。
    page.route("**/*", external_guard)
    page.route(f"{base_url}/api/**", api_handler)
    page.route("https://tile.openstreetmap.org/**", tile_handler)
    page.route("https://tile.openstreetmap.de/**", tile_handler)
    page.route("https://gibs.earthdata.nasa.gov/**", tile_handler)
    page.route("https://tiles.maps.eox.at/**", tile_handler)
    page.route("https://server.arcgisonline.com/**", tile_handler)
    page.route("https://mt0.google.com/**", tile_handler)
    page.route("https://ecn.t3.tiles.virtualearth.net/**", tile_handler)
    page.route("https://webst01.is.autonavi.com/**", tile_handler)

    url = base_url + "/compare/?year=2018&to=2019&province=370000&level=prefecture"
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_selector(".compare-page", timeout=15000)
    page.wait_for_function(
        "() => !document.querySelector('.map-status') && document.querySelectorAll('.map-layer path').length > 0",
        timeout=15000,
    )
    control = page.locator('[data-testid="compare-basemap-control"]')
    assert control.count() == 1, f"{label}: basemap control missing"
    assert page.locator(".basemap-layer").count() == 0, f"{label}: basemap rendered before opt-in"
    assert not tile_urls, f"{label}: tile requests before opt-in: {tile_urls[:2]}"
    viewbox_before = page.locator("svg.map-layer").first.get_attribute("viewBox")
    control.locator(".basemap__toggle").click()
    assert page.locator("#compare-basemap-panel").is_visible(), f"{label}: panel did not open"
    panel_box = page.locator("#compare-basemap-panel").bounding_box()
    assert panel_box and panel_box["x"] >= 0 and panel_box["y"] >= 0, f"{label}: panel outside viewport: {panel_box}"
    assert panel_box["x"] + panel_box["width"] <= viewport["width"] + 1, f"{label}: panel overflows width: {panel_box}"
    control.locator('input[aria-label="启用底图"]').check()
    page.wait_for_selector(".basemap-layer canvas", timeout=10000)
    page.wait_for_timeout(350)
    assert len(tile_urls) > 0, f"{label}: no tile requests after enabling basemap"
    option_meta = control.locator('select[aria-label="底图图源"] option').evaluate_all(
        "els => els.map((el) => ({ value: el.value || '', text: (el.textContent || '').trim() }))"
    )
    options = [item["text"] for item in option_meta]
    assert len(options) in (8, 10), f"{label}: expected 8 (public) or 10 (localhost) atlas sources, got {len(options)}"
    assert any("Esri" in option for option in options), f"{label}: Esri source option missing: {options}"
    assert any("OpenStreetMap" in option for option in options), f"{label}: OpenStreetMap source option missing: {options}"
    assert not any(
        "geovis" in item["value"].lower() or "jilin" in item["value"].lower()
        or "星图" in item["text"] or "吉林" in item["text"]
        for item in option_meta
    ), f"{label}: gated geovis/jilin sources must stay hidden without explicit config: {option_meta}"
    default_source_id = control.get_attribute("data-source-id")
    assert default_source_id in {"osm-standard", "eox-s2cloudless-2024"}, f"{label}: unexpected default source {default_source_id!r}"
    assert any(mark in control.inner_text() for mark in ("OpenStreetMap", "EOxCloudless", "©")), f"{label}: attribution missing"

    control.locator("#compare-basemap-panel").hover()
    page.mouse.wheel(0, 300)
    viewbox_after = page.locator("svg.map-layer").first.get_attribute("viewBox")
    assert viewbox_before == viewbox_after, f"{label}: panel wheel changed map view: {viewbox_before} -> {viewbox_after}"

    before_switch = len(tile_urls)
    control.locator('select[aria-label="底图图源"]').select_option("esri-world-imagery")
    page.wait_for_timeout(350)
    assert any("server.arcgisonline.com" in tile for tile in tile_urls[before_switch:]), f"{label}: Esri tiles not requested"
    assert control.get_attribute("data-source-id") == "esri-world-imagery", f"{label}: source id did not switch"
    assert "Esri" in control.inner_text(), f"{label}: attribution did not switch"

    control.locator('input[aria-label="启用底图"]').uncheck()
    page.wait_for_function("() => !document.querySelector('.basemap-layer')", timeout=5000)
    assert page.locator("svg.map-layer path").count() > 0, f"{label}: vector layers missing after disabling basemap"
    assert not page_errors, f"{label}: page errors: {page_errors}"
    assert not unexpected_external, f"{label}: unexpected external requests attempted: {unexpected_external[:5]}"
    context.close()
    return {
        "label": label,
        "source_options": len(options),
        "tile_requests": len(tile_urls),
        "esri_requests": len(tile_urls) - before_switch,
        "unexpected_external_requests": len(unexpected_external),
        "viewbox_stable_on_panel_wheel": viewbox_before == viewbox_after,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dist", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--no-sandbox", action="store_true")
    args = parser.parse_args()
    root = HERE.parents[1]
    dist = Path(args.dist).resolve() if args.dist else root / "dist"
    with IsolatedSite(root=root, dist=dist, port=args.port) as site:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=not args.headed,
                args=["--no-sandbox"] if args.no_sandbox else None,
            )
            try:
                results = [
                    run_viewport(browser, site.base_url, {"width": 1440, "height": 900}, "desktop"),
                    run_viewport(browser, site.base_url, {"width": 390, "height": 844}, "mobile"),
                ]
            finally:
                browser.close()
    print(json.dumps({"ok": True, "results": results}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
