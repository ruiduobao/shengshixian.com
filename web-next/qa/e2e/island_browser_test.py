#!/usr/bin/env python3
"""Independent browser acceptance for the 2026 Guangdong island geometry correction.

Run from the project root (after the site has been built):
    python -B qa/e2e/island_browser_test.py

What it does (all against an isolated loopback server with a throw-away
proposal database and random review token, never touching runtime data):
  1. Preflight: the T2026 catalog and feature API must expose no island
     revision or identifier wording; /api/features must still place the inner
     island point in 南山区 (440305) and the outer island point in 香洲区
     (440402).  If corrected geometry is not being served the script exits
     with code 2 and a clear message.
  2. Opens /atlas/?year=2026&level=county&province=440000 in Chromium and
     checks that the expanded data notes and visible interface contain no
     island identifier wording.
  3. Searches both 南山区 (by name and code 440305) and 香洲区 (by name and
     code 440402) in the map search box, clicking the real results.
  4. Uses the real RegionExport dialog (scope=selected, GeoJSON) and saves the
     browser download, checking:
       - exported filename and contents contain no island/revision markers;
       - exported file is a single-feature FeatureCollection for the target;
       - inner island point (113.8, 22.4133) lies inside 南山区's exported geometry;
       - outer island point (114.036352, 22.10129) lies inside 香洲区's exported geometry;
       - the two exported geometries do not both contain either point.
  5. Clicks the detail panel's “协作修订” link and verifies the editor lands on
     /edit/?year=2026&level=county&province=440000&featureId=... with the same
     feature selected (name/code/featureId) and no island identifiers in the
     visible editor.
  6. Confirms no proposal rows were written to the isolated proposal database.

Artifacts (paths derived from the project root, no machine paths hardcoded):
  - runtime/qa/island_browser_report.json
  - runtime/screenshots/island/*.png
  - runtime/screenshots/failures/island_*.png (only on failure)
  - runtime/qa/island_exports/<timestamp>/*.geojson (copies for evidence)
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import harness  # noqa: E402
from harness import (  # noqa: E402
    IsolatedSite,
    PageLog,
    attach_monitors,
    install_network_guard,
    layout_issues,
    redact_before_capture,
    screenshot,
    scrub_obj,
)

try:
    from playwright.sync_api import Error as PlaywrightError  # noqa: E402
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError  # noqa: E402
    from playwright.sync_api import sync_playwright  # noqa: E402
except ImportError as exc:  # pragma: no cover
    raise SystemExit(f"Playwright is required (use the Python environment that has it). {exc}")

VIEWPORT = {"width": 1440, "height": 900}
YEAR = 2026
PROVINCE = "440000"
LEVEL = "county"
ATLAS_URL = f"/atlas/?year={YEAR}&level={LEVEL}&province={PROVINCE}"

INNER_POINT = (113.8, 22.4133)
OUTER_POINT = (114.036352, 22.10129)

# Outward-facing pages, JSON payloads and filenames must not carry these
# island revision identifiers.  Keep them here only as negative assertions.
UI_IDENTIFIERS = ("\u5185\u4f36\u4ed4", "\u4f36\u4ed4", "neilingding", "\u5f52\u5c5e\u4fee\u6b63", "\u5c9b\u5c7f\u4fee\u6b63")

FILENAME_IDENTIFIERS = ("neilingding", "revision", "内伶仃", "伶仃", "归属修正", "岛屿修正", "修订", "修正")
JSON_IDENTIFIER_KEYS = ("revision", "neilingding")
JSON_IDENTIFIER_VALUES = ("neilingding", "内伶仃", "伶仃", "归属修正", "岛屿修正")

TARGETS = [
    {
        "key": "nanshan",
        "name": "南山区",
        "code": "440305",
        "point": INNER_POINT,
        "other_point": OUTER_POINT,
        "point_label": "内岛 (113.8, 22.4133)",
    },
    {
        "key": "xiangzhou",
        "name": "香洲区",
        "code": "440402",
        "point": OUTER_POINT,
        "other_point": INNER_POINT,
        "point_label": "外岛 (114.036352, 22.10129)",
    },
]

EXPORT_ROOT = harness.REPORT_ROOT / "island_exports"


# ---------------------------------------------------------------------------
# Geometry helpers (polygon/multipolygon point containment, holes respected)
# ---------------------------------------------------------------------------


def _point_on_segment(point, a, b, eps=1e-12):
    x, y = point
    ax, ay, bx, by = a[0], a[1], b[0], b[1]
    cross = (x - ax) * (by - ay) - (y - ay) * (bx - ax)
    if abs(cross) > eps:
        return False
    return (min(ax, bx) - eps <= x <= max(ax, bx) + eps
            and min(ay, by) - eps <= y <= max(ay, by) + eps)


def _point_in_ring(point, ring):
    x, y = point
    inside = False
    length = len(ring)
    for index in range(length):
        a = ring[index]
        b = ring[(index + 1) % length]
        if _point_on_segment(point, a, b):
            return True
        ax, ay, bx, by = a[0], a[1], b[0], b[1]
        if (ay > y) != (by > y):
            crossing_x = (bx - ax) * (y - ay) / (by - ay) + ax
            if x < crossing_x:
                inside = not inside
    return inside


def geometry_contains(geometry, point):
    """Return True when a GeoJSON Polygon/MultiPolygon covers point."""
    if not isinstance(geometry, dict):
        return False
    kind = geometry.get("type")
    coords = geometry.get("coordinates")
    if kind == "Polygon":
        polygons = [coords]
    elif kind == "MultiPolygon":
        polygons = coords if isinstance(coords, list) else []
    elif kind == "GeometryCollection":
        return any(geometry_contains(item, point) for item in geometry.get("geometries", []))
    else:
        return False
    for polygon in polygons:
        if not isinstance(polygon, list) or not polygon:
            continue
        exterior = polygon[0]
        if not isinstance(exterior, list) or len(exterior) < 4:
            continue
        if not _point_in_ring(point, exterior):
            continue
        in_hole = False
        for hole in polygon[1:]:
            if isinstance(hole, list) and len(hole) >= 4 and _point_in_ring(point, hole):
                in_hole = True
                break
        if not in_hole:
            return True
    return False


def feature_containing(features, point):
    hits = []
    for feature in features or []:
        if not isinstance(feature, dict):
            continue
        if geometry_contains(feature.get("geometry"), point):
            props = feature.get("properties") or {}
            hits.append({
                "code": str(props.get("code") or ""),
                "name": props.get("name"),
                "featureId": props.get("featureId"),
            })
    return hits


def _contains_identifiers(text, markers):
    haystack = str(text or "").lower()
    return [marker for marker in markers if marker.lower() in haystack]


def _json_identifier_hits(value, path=""):
    hits = []
    if isinstance(value, dict):
        for key, item in value.items():
            key_text = str(key)
            if any(token in key_text.lower() for token in JSON_IDENTIFIER_KEYS):
                hits.append(f"{path}.{key_text}" if path else key_text)
            hits.extend(_json_identifier_hits(item, f"{path}.{key_text}" if path else key_text))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            hits.extend(_json_identifier_hits(item, f"{path}[{index}]"))
    elif isinstance(value, str):
        if any(token in value.lower() for token in JSON_IDENTIFIER_VALUES):
            hits.append(f"{path}={value[:80]!r}")
    return hits


def _assert_no_identifiers(result, text, label, markers=UI_IDENTIFIERS):
    hits = _contains_identifiers(text, markers)
    result.check(not hits, f"{label} contains forbidden island identifiers: {hits}")


# ---------------------------------------------------------------------------
# Browser helpers
# ---------------------------------------------------------------------------


def goto(page, base_url, path, timeout=30000):
    response = page.goto(base_url + path, wait_until="domcontentloaded", timeout=timeout)
    try:
        page.wait_for_load_state("networkidle", timeout=min(timeout, 10000))
    except PlaywrightTimeoutError:
        pass
    return response


def wait_app(page, timeout=20000):
    page.wait_for_selector(".site-header", timeout=timeout)


def wait_atlas_ready(page, timeout=35000):
    page.wait_for_selector(".atlas", timeout=15000)
    page.wait_for_function(
        """([year, levelLabel]) => {
          const yearText = (document.querySelector('.stage__year-num')?.textContent || '').trim();
          const unitText = (document.querySelector('.stage__year-unit')?.textContent || '').trim();
          const subText = (document.querySelector('.stage__year-sub')?.textContent || '').trim();
          if (yearText !== String(year) || !unitText.includes(levelLabel)) return false;
          if (subText.includes('加载中')) return false;
          if (document.querySelector('.stage__progress') || document.querySelector('.stage__loading')) return false;
          return document.querySelectorAll('.map__units path.unit').length > 0
            || Boolean(document.querySelector('.stage__state'));
        }""",
        arg=[YEAR, "县级"],
        timeout=timeout,
    )


def wait_editor_selected(page, expected_name, timeout=30000):
    page.wait_for_selector(".editor-page", timeout=15000)
    page.wait_for_function(
        """(name) => {
          const head = document.querySelector('.feature-head__name');
          if (!head || (head.textContent || '').trim() !== name) return false;
          const pageText = document.querySelector('.editor-page')?.innerText || '';
          if (pageText.includes('正在读取年度目录') || pageText.includes('正在加载要素列表')) return false;
          return true;
        }""",
        arg=expected_name,
        timeout=timeout,
    )


def query_of(url):
    return parse_qs(urlsplit(url).query)


class TargetResult:
    def __init__(self, target):
        self.target = target
        self.status = "pending"
        self.steps = []
        self.checks = []
        self.screenshots = []
        self.exports = []
        self.failure_screenshot = None
        self.error = None
        self.console_errors = []
        self.page_errors = []
        self.failed_requests = []
        self.bad_responses = []
        self.blocked_external = []

    def step(self, text):
        self.steps.append(text)

    def check(self, ok, message):
        self.checks.append({"ok": bool(ok), "message": message})
        if not ok:
            raise AssertionError(message)

    def to_dict(self):
        return {
            "target": {"name": self.target["name"], "code": self.target["code"], "point": self.target["point"]},
            "status": self.status,
            "error": self.error,
            "failure_screenshot": self.failure_screenshot,
            "repro_steps": self.steps,
            "checks": self.checks,
            "screenshots": self.screenshots,
            "exported_files": self.exports,
            "console_errors": self.console_errors,
            "page_errors": self.page_errors,
            "failed_requests": self.failed_requests,
            "bad_responses": self.bad_responses,
            "blocked_external": self.blocked_external,
        }


def _assert_clean(result, log: PageLog):
    if log.page_errors:
        raise AssertionError(f"pageerror: {log.page_errors[:3]}")
    if log.console_errors:
        raise AssertionError(f"console errors: {log.console_errors[:3]}")
    if log.failed_requests:
        raise AssertionError(f"failed requests: {log.failed_requests[:3]}")
    if log.bad_responses:
        raise AssertionError(f"HTTP >=400 responses: {log.bad_responses[:4]}")
    result.check(True, "no JS/page/network errors")


def _layout(result, page, label):
    issues = layout_issues(page)
    if issues:
        raise AssertionError(f"{label} layout issues: {json.dumps(issues[:8], ensure_ascii=False)}")
    result.check(True, f"{label} layout: no overflow/overlap issues")


def _search_and_select(page, result, term, target, expect_text, expect_code):
    result.step(f"地图检索框输入“{term}”，等待真实结果并点击")
    search = page.locator("#atlas-search")
    search.fill(term)
    page.wait_for_function(
        """([needle]) => {
          const items = [...document.querySelectorAll('.search__item')];
          return items.some((el) => (el.innerText || '').includes(needle));
        }""",
        arg=[target["name"]],
        timeout=12000,
    )
    item = page.locator(".search__item", has_text=target["name"]).first
    item_text = item.inner_text()
    result.check(expect_text in item_text, f"search {term!r} result lacks {expect_text!r}: {item_text!r}")
    result.check(expect_code in item_text, f"search {term!r} result lacks {expect_code!r}: {item_text!r}")
    item.click()
    page.wait_for_function(
        """([name, code]) => {
          const title = (document.querySelector('.detail__title h2')?.textContent || '').trim();
          const codeText = (document.querySelector('.detail__sub code')?.textContent || '').trim();
          return title === name && codeText === code;
        }""",
        arg=[target["name"], target["code"]],
        timeout=12000,
    )


def run_target(browser, site: IsolatedSite, target, export_dir: Path):
    result = TargetResult(target)
    log = PageLog()
    ctx = None
    page = None
    started = time.monotonic()
    try:
        ctx = browser.new_context(
            viewport=VIEWPORT,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            accept_downloads=True,
        )
        install_network_guard(ctx, site.base_url, log)
        page = ctx.new_page()
        attach_monitors(page, log)

        result.step(f"打开 {ATLAS_URL}（2026 年广东县级，桌面 1440×900）并等待地图加载")
        response = goto(page, site.base_url, ATLAS_URL)
        result.check(response is not None and response.status == 200,
                     f"atlas HTTP status {response.status if response else None}")
        wait_app(page)
        wait_atlas_ready(page)
        result.check(page.locator(".stage__state--error").count() == 0, "atlas rendered an error state")
        result.check(page.locator(".map__units path.unit").count() > 0, "atlas map has no county units")
        result.check("县级" in page.locator(".stage__year-unit").inner_text(),
                     f"atlas level label unexpected: {page.locator('.stage__year-unit').inner_text()!r}")
        result.check(page.locator("#atlas-province").input_value() == PROVINCE,
                     f"atlas province selector unexpected: {page.locator('#atlas-province').input_value()!r}")
        result.step("点击展开“数据说明与使用限制”，核验界面不含岛屿修订标识")
        notes = page.locator(".rail__notes details")
        result.check(notes.count() == 1, "atlas data notes disclosure missing")
        if notes.get_attribute("open") is None:
            notes.locator("summary").click()
        result.check(notes.get_attribute("open") is not None, "atlas notes did not open")
        notes_text = notes.inner_text()
        result.check("数据说明与使用限制" in notes_text or "非官方研究边界" in notes_text,
                     "atlas notes content is not visible when expanded")
        _assert_no_identifiers(result, notes_text, "atlas notes")
        _assert_no_identifiers(result, page.locator("body").inner_text(), "atlas visible text")
        _assert_no_identifiers(result, page.content(), "atlas page HTML")
        _layout(result, page, "atlas desktop")

        result.step(f"分别按名称“{target['name']}”和代码“{target['code']}”搜索并点击结果")
        _search_and_select(page, result, target["name"], target, target["name"], target["code"])
        _search_and_select(page, result, target["code"], target, target["name"], target["code"])
        first_fid = query_of(page.url).get("featureId", [""])[0]
        result.check(bool(first_fid), f"atlas URL missing featureId after selection: {page.url}")
        result.check(page.locator("svg.map__svg path.unit.is-selected").count() >= 1,
                     "selected county is not highlighted on the map")
        detail_text = page.locator(".detail").inner_text()
        result.check(target["name"] in detail_text and target["code"] in detail_text,
                     f"detail panel does not show {target['name']}/{target['code']}")
        _assert_no_identifiers(result, detail_text, "detail panel")

        atlas_shot = screenshot(page, f"island/atlas-2026-{target['code']}.png")
        result.screenshots.append(str(atlas_shot.resolve()))

        result.step(f"点击“导出当前范围”，选择选中区划 + GeoJSON，真实下载并校验内容")
        page.locator(".re-trigger").first.click()
        page.wait_for_selector(".re-dialog", timeout=8000)
        context_text = page.locator(".re-context").inner_text()
        result.check(str(YEAR) in context_text and "县级" in context_text and PROVINCE in context_text,
                     f"export dialog context unexpected: {context_text!r}")
        selected_radio = page.locator('.re-dialog input[name="re-scope"][value="selected"]')
        result.check(selected_radio.is_enabled(), "selected-scope export radio is disabled after selecting feature")
        selected_radio.check()
        page.locator('.re-dialog input[name="re-format"][value="geojson"]').check()
        expected_filename = f"CTAmap_{YEAR}_{LEVEL}_{PROVINCE}_selected.geojson"
        with page.expect_download(timeout=60000) as download_info:
            page.locator(".re-primary").click()
        download = download_info.value
        suggested = download.suggested_filename
        result.check(suggested == expected_filename,
                     f"export filename expected {expected_filename!r}, got {suggested!r}")
        result.check(not _contains_identifiers(suggested, FILENAME_IDENTIFIERS),
                     f"export filename contains forbidden island/revision marker: {suggested!r}")
        temp_file = site.downloads_dir / suggested
        download.save_as(str(temp_file))
        result.check(temp_file.is_file() and temp_file.stat().st_size > 0,
                     f"downloaded export missing or empty: {temp_file.name}")
        page.wait_for_function(
            "() => (document.querySelector('.re-status')?.textContent || '').includes('已生成 1 个区划')",
            timeout=15000,
        )
        raw_export = temp_file.read_text(encoding="utf-8")
        payload = json.loads(raw_export)
        result.check(not _json_identifier_hits(payload),
                     f"exported GeoJSON contains forbidden island/revision markers: {_json_identifier_hits(payload)[:5]}")
        result.check(not _contains_identifiers(raw_export, JSON_IDENTIFIER_VALUES + ("revision",)),
                     "exported GeoJSON raw content contains forbidden island/revision markers")
        result.check(payload.get("type") == "FeatureCollection", "exported JSON is not a FeatureCollection")
        features = payload.get("features")
        result.check(isinstance(features, list) and len(features) == 1,
                     f"selected export should contain exactly 1 feature, got {len(features) if isinstance(features, list) else features!r}")
        feature = features[0]
        props = feature.get("properties") or {}
        result.check(str(props.get("code")) == target["code"] and props.get("name") == target["name"],
                     f"exported feature identity unexpected: code={props.get('code')!r} name={props.get('name')!r}")
        result.check(props.get("year") == YEAR and props.get("level") == LEVEL
                     and str(props.get("provinceCode")) == PROVINCE,
                     f"exported feature metadata unexpected: year={props.get('year')!r} level={props.get('level')!r} provinceCode={props.get('provinceCode')!r}")
        result.check(str(props.get("featureId")) == first_fid,
                     f"exported featureId {props.get('featureId')!r} differs from selected {first_fid!r}")
        geometry = feature.get("geometry")
        result.check(isinstance(geometry, dict) and geometry.get("type") in ("Polygon", "MultiPolygon"),
                     f"exported geometry type unexpected: {type(geometry).__name__}")
        result.check(geometry_contains(geometry, target["point"]),
                     f"{target['name']} exported geometry does NOT contain {target['point_label']}")
        result.check(not geometry_contains(geometry, target["other_point"]),
                     f"{target['name']} exported geometry unexpectedly contains the other island point {target['other_point']}")

        # Copy the real browser download as evidence before temp cleanup.
        # Keep the actual browser download filename unchanged; only the
        # evidence copy's directory is separated by target code so the two
        # targets never overwrite each other.
        evidence = export_dir / target["code"] / suggested
        evidence.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(temp_file, evidence)
        result.exports.append(str(evidence.resolve()))

        result.step("关闭导出弹窗")
        page.locator(".re-close").click()
        page.wait_for_selector(".re-dialog", state="detached", timeout=8000)

        result.step("点击详情面板“协作修订”，核对 /edit/ 跳转参数与选中要素")
        edit_link = page.locator('.detail__actions a[href^="/edit/"]').first
        edit_href = edit_link.get_attribute("href") or ""
        edit_params = query_of(edit_href)
        result.check(edit_href.startswith("/edit/")
                     and edit_params.get("year") == [str(YEAR)]
                     and edit_params.get("level") == [LEVEL]
                     and edit_params.get("province") == [PROVINCE]
                     and edit_params.get("featureId") == [first_fid],
                     f"edit link params unexpected: {edit_href!r}")
        result.check(not _contains_identifiers(edit_href, FILENAME_IDENTIFIERS),
                     f"edit link contains forbidden island/revision marker: {edit_href!r}")
        edit_link.click()
        page.wait_for_url("**/edit/**", timeout=15000)
        wait_app(page)
        page.wait_for_selector(".topology-editor", timeout=15000)
        page.wait_for_function(
            """(name) => (document.querySelector('.topology-editor .sidebar p')?.innerText || '').includes(name)""",
            arg=target["name"], timeout=30000,
        )
        result.step("在地图编辑页点击“属性编辑”，核验原有表单与选中要素")
        page.get_by_role("button", name="属性编辑", exact=True).click()
        page.wait_for_url(lambda url: query_of(str(url)).get("mode") == ["attributes"], timeout=15000)
        wait_editor_selected(page, target["name"])
        _assert_no_identifiers(result, page.locator(".editor-page").inner_text(), "editor visible text")
        _assert_no_identifiers(result, page.content(), "editor page HTML")
        result.step("等待编辑器完成要素加载并核验选中要素与 URL")
        url_params = query_of(page.url)
        result.check(url_params.get("year") == [str(YEAR)]
                     and url_params.get("level") == [LEVEL]
                     and url_params.get("province") == [PROVINCE]
                     and url_params.get("featureId") == [first_fid]
                     and url_params.get("mode") == ["attributes"],
                     f"editor URL params unexpected: {page.url}")
        result.check(page.locator(".feature-head__name").inner_text().strip() == target["name"],
                     f"editor selected feature name unexpected: {page.locator('.feature-head__name').inner_text()!r}")
        meta_text = page.locator(".feature-meta").inner_text()
        result.check(target["code"] in meta_text, f"editor feature meta lacks code {target['code']}: {meta_text!r}")
        result.step("展开地区标识，核对所选区划与导出文件的 featureId")
        page.locator(".feature-id-details > summary").click()
        page.locator(".feature-meta__fid").wait_for(state="visible")
        fid_text = page.locator(".feature-meta__fid").inner_text().strip()
        result.check(fid_text == first_fid, f"editor featureId display unexpected: {fid_text!r} != {first_fid!r}")
        result.check(page.locator(".feature-item.is-selected").count() >= 1,
                     "editor feature list does not highlight the selected feature")
        result.check("未找到 featureId" not in (page.locator(".notice-banner").inner_text()
                                                if page.locator(".notice-banner").count() else ""),
                     "editor reported missing featureId after navigation")
        result.step("点击展开编辑器“查看地图与边界”，核验所选要素的地图预览")
        disclosure = page.locator("details.map-disclosure")
        result.check(disclosure.count() == 1, "editor map disclosure missing")
        if disclosure.get_attribute("open") is None:
            disclosure.locator("summary").click()
        result.check(disclosure.get_attribute("open") is not None, "editor map disclosure did not open")
        preview = disclosure.locator(".editor-map__svg")
        preview.wait_for(state="visible", timeout=15000)
        chip = disclosure.locator(".editor-map__chip")
        result.check(chip.is_visible() and target["name"] in chip.inner_text()
                     and target["code"] in chip.inner_text(),
                     f"editor map preview does not identify {target['name']}/{target['code']}")
        editor_shot = screenshot(page, f"island/editor-2026-{target['code']}.png")
        result.screenshots.append(str(editor_shot.resolve()))
        _layout(result, page, "editor desktop")

        _assert_clean(result, log)
        result.status = "pass"
    except Exception as exc:  # noqa: BLE001
        result.status = "fail"
        result.error = site.scrub(f"{type(exc).__name__}: {exc}")
        if page is not None and not page.is_closed():
            try:
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                failure = screenshot(page, f"failures/island_{target['code']}__{stamp}.png")
                result.failure_screenshot = str(failure.resolve())
            except Exception as shot_exc:  # pragma: no cover
                result.error += f" | failure screenshot error: {shot_exc}"
    finally:
        result.console_errors = [site.scrub(x) for x in log.console_errors]
        result.page_errors = [site.scrub(x) for x in log.page_errors]
        result.failed_requests = [site.scrub(x) for x in log.failed_requests]
        result.bad_responses = [site.scrub(x) for x in log.bad_responses]
        result.blocked_external = [site.scrub(x) for x in log.blocked_external]
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
    result.duration_ms = int((time.monotonic() - started) * 1000)
    return result


def preflight(site: IsolatedSite):
    """Return (ok, info, errors, exit_code).

    Exit code 2 means the corrected geometry is not being served (setup /
    precondition failure); exit code 1 means outward-facing response
    data leaked island/revision identifiers.
    """
    errors = []
    setup_error = False
    status, catalog = site.request("GET", f"/api/catalog?year={YEAR}")
    if status != 200 or not isinstance(catalog, dict):
        msg = f"GET /api/catalog?year={YEAR} failed (status={status})"
        return False, {"status": status}, [msg], 2
    catalog_markers = _json_identifier_hits(catalog)
    if catalog_markers:
        errors.append(
            f"GET /api/catalog?year={YEAR} exposes forbidden island/revision identifiers: {catalog_markers[:5]}"
        )
    status, collection = site.request("GET", f"/api/features?year={YEAR}&level={LEVEL}&province={PROVINCE}")
    if status != 200 or not isinstance(collection, dict) or not isinstance(collection.get("features"), list):
        msg = f"GET /api/features T{YEAR} county {PROVINCE} failed (status={status})"
        info = {"catalog_marker_count": len(catalog_markers), "features_status": status}
        return False, info, errors + [msg], 2
    feature_markers = _json_identifier_hits(collection)
    if feature_markers:
        errors.append(
            f"GET /api/features T{YEAR} county {PROVINCE} exposes forbidden island/revision identifiers: "
            f"{feature_markers[:5]}"
        )
    features = collection["features"]
    hits = {code: feature_containing(features, point) for code, point in
            (("440305", INNER_POINT), ("440402", OUTER_POINT))}
    info = {"feature_count": len(features),
            "inner_hits": hits["440305"], "outer_hits": hits["440402"],
            "external_identifiers_clean": not (catalog_markers or feature_markers),
            "external_identifier_hits": (catalog_markers + feature_markers)[:10]}
    if [h["code"] for h in hits["440305"]] != ["440305"]:
        errors.append(f"API: inner point {INNER_POINT} should be covered by 440305 only, got {hits['440305']}")
        setup_error = True
    if [h["code"] for h in hits["440402"]] != ["440402"]:
        errors.append(f"API: outer point {OUTER_POINT} should be covered by 440402 only, got {hits['440402']}")
        setup_error = True
    if errors:
        return False, info, errors, 2 if setup_error else 1
    return True, info, [], 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Isolated browser test for T2026 Guangdong island correction")
    parser.add_argument("--headed", action="store_true", help="run Chromium headed")
    parser.add_argument("--slow-mo", type=int, default=0, help="Playwright slow_mo milliseconds")
    parser.add_argument("--no-sandbox", action="store_true", help="pass --no-sandbox to Chromium if needed")
    parser.add_argument("--keep-temp", action="store_true", help="keep the temporary isolated run directory")
    args = parser.parse_args(argv)

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    export_dir = EXPORT_ROOT / stamp
    report = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "mode": "isolated-local",
        "year": YEAR,
        "province": PROVINCE,
        "level": LEVEL,
        "points": {"inner": INNER_POINT, "outer": OUTER_POINT},
        "preflight": {},
        "targets": [],
    }
    exit_code = 0
    site = IsolatedSite(keep_temp=args.keep_temp)
    try:
        with site:
            ok, info, errors, preflight_code = preflight(site)
            report["preflight"] = {"ok": ok, **info, "errors": errors}
            if not ok:
                print("PREFLIGHT FAIL:")
                for message in errors:
                    print("  -", site.scrub(message))
                report["exit_code"] = preflight_code
                exit_code = preflight_code
                return exit_code
            export_dir.mkdir(parents=True, exist_ok=True)
            with sync_playwright() as playwright:
                launch_args = ["--disable-background-networking", "--disable-component-update"]
                if args.no_sandbox:
                    launch_args.append("--no-sandbox")
                browser = playwright.chromium.launch(headless=not args.headed, slow_mo=args.slow_mo or 0,
                                                     args=launch_args)
                try:
                    for target in TARGETS:
                        result = run_target(browser, site, target, export_dir)
                        report["targets"].append(result.to_dict())
                        if result.status == "pass":
                            print(f"PASS {target['name']} ({target['code']}) ({result.duration_ms} ms)")
                            for item in result.screenshots:
                                print(f"  screenshot: {item}")
                            for item in result.exports:
                                print(f"  export: {item}")
                        else:
                            print(f"FAIL {target['name']} ({target['code']}): {result.error}")
                            print(f"  screenshot: {result.failure_screenshot}")
                            for index, step in enumerate(result.steps, 1):
                                print(f"  repro {index}. {step}")
                            exit_code = 1
                finally:
                    browser.close()
            status, data = site.request("GET", "/api/proposals")
            proposals = data.get("proposals") if isinstance(data, dict) else None
            report["isolated_proposals"] = proposals
            if status == 200 and proposals == []:
                print("PASS isolated proposal DB remains empty")
                report.setdefault("checks", []).append({"ok": True, "message": "isolated proposal DB empty"})
            else:
                print(f"FAIL isolated proposal DB unexpected: status={status} count={len(proposals) if isinstance(proposals, list) else proposals!r}")
                report.setdefault("checks", []).append({"ok": False, "message": "isolated proposal DB not empty"})
                exit_code = 1
    except Exception as exc:  # noqa: BLE001
        exit_code = 2
        report["fatal_error"] = site.scrub(f"{type(exc).__name__}: {exc}")
        print(f"FATAL: {report['fatal_error']}")
    finally:
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        report["exit_code"] = exit_code
        report["screenshots_dir"] = str(harness.SCREENSHOT_ROOT.resolve())
        report["exports_dir"] = str(export_dir.resolve())
        report = scrub_obj(report, site.review_token)
        harness.REPORT_ROOT.mkdir(parents=True, exist_ok=True)
        report_path = harness.REPORT_ROOT / "island_browser_report.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"report: {report_path.resolve()}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
