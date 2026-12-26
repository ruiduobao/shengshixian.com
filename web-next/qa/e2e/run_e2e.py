#!/usr/bin/env python3
"""Repeatable local end-to-end checks for the CTAmap next site.

Usage (from the project root, using the Python that has Playwright installed):
    python -B qa/e2e/run_e2e.py

By default the script starts ``server/serve.py`` on a free 127.0.0.1 port with
a throw-away proposal sqlite under ``qa/.run/`` and a random review token that
is never printed or written to disk.  It never talks to the internet (beyond
loopback) and never writes to the delivery/runtime proposal database.

Screenshots go to ``runtime/screenshots/``; the machine-readable report goes
to ``runtime/qa/e2e_report.json``.  Use ``--only`` to run selected scenarios.
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import harness  # noqa: E402
import compare_r2_regression  # noqa: E402
from harness import (  # noqa: E402
    IsolatedSite,
    PageLog,
    ScenarioResult,
    attach_monitors,
    install_network_guard,
    layout_issues,
    modal_issues,
    redact_before_capture,
    screenshot,
    scrub_obj,
    format_failure,
)

try:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright
except ImportError as exc:  # pragma: no cover - environment guard
    raise SystemExit(
        "Playwright is required. Use a Python environment that already has it "
        f"(run with: python -B qa/e2e/run_e2e.py). {exc}"
    )

VIEWPORTS = {
    "desktop": {"width": 1440, "height": 900},
    "mobile": {"width": 390, "height": 844},
    "narrow": {"width": 360, "height": 780},
}

TEST_REASON = "本地隔离端到端测试（临时提案库），不写入交付库，不对外发布。"
TEST_SOURCE = "qa/e2e/run_e2e.py"
_SHARED = {}
_ARGS = [None]


def goto(page, base, path, timeout=25000):
    url = path if path.startswith("http") else base + path
    resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout)
    try:
        page.wait_for_load_state("networkidle", timeout=min(timeout, 10000))
    except PlaywrightTimeoutError:
        pass
    return resp


def wait_for_app(page, timeout=20000):
    page.wait_for_selector(".site-header", timeout=timeout)


def wait_for_text(page, text, timeout=15000):
    page.wait_for_function(
        """(needle) => (document.body && document.body.innerText || '').includes(needle)""",
        arg=text,
        timeout=timeout,
    )


def assert_layout(result: ScenarioResult, page, label, *, allow_types=()):
    issues = layout_issues(page)
    # Inline links can wrap across lines: their bounding boxes overlap even
    # when the individual painted fragments do not. Closed details also have
    # measurable descendants in Chromium, although they are not visible.
    false_overlap = 'a "早期数据说明" / a "阅读完整资料与使用说明"'
    if any(i.get("type") == "sibling-control-overlap" and i.get("detail") == false_overlap for i in issues):
        real_overlap = page.evaluate("""() => {
          const links = [...document.querySelectorAll('.page-notes__body a')];
          const a = links.find(el => el.textContent.trim() === '早期数据说明');
          const b = links.find(el => el.textContent.trim() === '阅读完整资料与使用说明');
          if (!a || !b) return true;
          const closed = el => {
            for (let parent = el.parentElement; parent; parent = parent.parentElement) {
              if (parent.tagName === 'DETAILS' && !parent.open) return true;
            }
            return false;
          };
          if (closed(a) || closed(b)) return false;
          return [...a.getClientRects()].some(x => [...b.getClientRects()].some(y =>
            Math.min(x.right, y.right) - Math.max(x.left, y.left) > 3 &&
            Math.min(x.bottom, y.bottom) - Math.max(x.top, y.top) > 3));
        }""")
        if not real_overlap:
            issues = [i for i in issues if not (i.get("type") == "sibling-control-overlap" and i.get("detail") == false_overlap)]
    if allow_types:
        issues = [i for i in issues if i.get("type") not in allow_types]
    if issues:
        raise AssertionError(
            f"{label} layout issues: {json.dumps(issues[:8], ensure_ascii=False)}"
        )
    result.check(True, f"{label} layout: no overflow/overlap issues")


def assert_modal(result: ScenarioResult, page, selector, label):
    issues = modal_issues(page, selector)
    if issues:
        raise AssertionError(
            f"{label} modal issues: {json.dumps(issues[:8], ensure_ascii=False)}"
        )
    result.check(True, f"{label} modal fits viewport and is not covered")


def assert_clean(result: ScenarioResult, log: PageLog, *, allowed_bad=(), label=""):
    unexpected_bad = [b for b in log.bad_responses if not any(p in b for p in allowed_bad)]
    if log.page_errors:
        raise AssertionError(f"pageerror{label}: {log.page_errors[:3]}")
    if log.console_errors:
        raise AssertionError(f"console errors{label}: {log.console_errors[:3]}")
    if log.failed_requests:
        raise AssertionError(f"failed requests{label}: {log.failed_requests[:3]}")
    if unexpected_bad:
        raise AssertionError(f"HTTP >=400 responses{label}: {unexpected_bad[:4]}")
    result.check(True, f"no JS/page/network errors{(' ' + label) if label else ''}")


def capture(result: ScenarioResult, page, rel_path, *, full_page=False):
    path = screenshot(page, rel_path, full_page=full_page)
    result.extra_screenshots.append(str(path.resolve()))
    return path


# Outward-facing pages, JSON payloads and dialogs must not expose internal
# island-revision identifiers or wording. Keep these only as negative checks.
ISLAND_MARKERS = ("内伶仃", "伶仃", "neilingding", "归属修正", "岛屿修正")

SELECTED_DOWNLOAD_FORMATS = [
    ("geojson", "下载 GeoJSON"),
    ("jpg", "下载 JPG"),
    ("svg", "下载 SVG"),
    ("kml", "下载 KML"),
    ("shp", "下载 SHP（ZIP）"),
    ("csv", "下载 CSV"),
]


def normalize_ws(text: str) -> str:
    return " ".join((text or "").split())


def island_hits(text: str) -> list[str]:
    haystack = (text or "").lower()
    return [marker for marker in ISLAND_MARKERS if marker.lower() in haystack]


def assert_no_island_markers(result: ScenarioResult, text: str, label: str):
    hits = island_hits(text)
    result.check(not hits, f"{label} exposes forbidden island/revision markers: {hits}")


def assert_no_island_fields(result: ScenarioResult, payload, label: str):
    hits: list[str] = []

    def walk(node, trail="$"):
        if isinstance(node, dict):
            for key, value in node.items():
                key_text = str(key)
                if key_text.lower() in ("revision", "neilingding") or island_hits(key_text):
                    hits.append(f"{trail}.{key_text}")
                walk(value, f"{trail}.{key_text}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{trail}[{index}]")
        elif isinstance(node, str) and island_hits(node):
            hits.append(f"{trail}={node[:80]!r}")

    walk(payload)
    result.check(not hits, f"{label} exposes forbidden island/revision fields: {hits[:8]}")


def assert_no_yearly_download_links(result: ScenarioResult, scope, label: str):
    hrefs = scope.locator("a[href]").evaluate_all(
        "els => els.map(el => el.getAttribute('href') || '')"
    )
    bad = [href for href in hrefs if "/download" in href or "/api/download" in href]
    result.check(
        not bad,
        f"{label} still jumps to the yearly download entry: {bad}",
    )


def assert_selected_download_dialog(
    result: ScenarioResult,
    page,
    dialog,
    *,
    year,
    level_label: str,
    name: str,
    code: str,
    label: str,
):
    if name or code:
        page.wait_for_function(
            """([name, code]) => {
              const text = document.querySelector('.re-dialog .re-context')?.textContent || '';
              return (!name || text.includes(name)) && (!code || text.includes(code));
            }""",
            arg=[name or "", code or ""],
            timeout=15000,
        )
    title = normalize_ws(dialog.locator("#re-title").inner_text())
    result.check(title == "下载所选区划", f"{label} dialog title unexpected: {title!r}")
    context = normalize_ws(dialog.locator(".re-context").inner_text())
    result.check(str(year) in context, f"{label} dialog context lacks year {year}: {context!r}")
    result.check(level_label in context, f"{label} dialog context lacks level {level_label!r}: {context!r}")
    if name:
        result.check(name in context, f"{label} dialog context lacks selected name {name!r}: {context!r}")
    if code:
        result.check(code in context, f"{label} dialog context lacks selected code {code!r}: {context!r}")
    buttons = dialog.locator(".re-downloads .re-format-btn")
    result.check(buttons.count() == len(SELECTED_DOWNLOAD_FORMATS),
                 f"{label} dialog format count unexpected: {buttons.count()}")
    labels = [normalize_ws(text) for text in buttons.all_inner_texts()]
    expected_labels = [label_text for _, label_text in SELECTED_DOWNLOAD_FORMATS]
    result.check(labels == expected_labels,
                 f"{label} dialog format labels unexpected: {labels!r} != {expected_labels!r}")
    formats = buttons.evaluate_all("els => els.map(el => el.dataset.format || '')")
    expected_formats = [key for key, _ in SELECTED_DOWNLOAD_FORMATS]
    result.check(formats == expected_formats,
                 f"{label} dialog format keys unexpected: {formats!r} != {expected_formats!r}")
    hrefs = dialog.locator("a[href]").evaluate_all(
        "els => els.map(el => el.getAttribute('href') || '')"
    )
    result.check(
        not hrefs,
        f"{label} selected download dialog must not link to yearly download: {hrefs}",
    )
    assert_no_island_markers(result, dialog.inner_text(), f"{label} dialog")


class Runner:
    def __init__(self, site: IsolatedSite, args):
        self.site = site
        self.args = args
        self.results: list[ScenarioResult] = []
        self.shared: dict = {}
        self.playwright = None
        self.browser = None

    # -- browser plumbing -------------------------------------------------
    def start(self):
        self.playwright = sync_playwright().start()
        launch_args = ["--disable-background-networking", "--disable-component-update"]
        if self.args.no_sandbox:
            launch_args.append("--no-sandbox")
        self.browser = self.playwright.chromium.launch(
            headless=not self.args.headed,
            slow_mo=self.args.slow_mo or 0,
            args=launch_args,
        )

    def stop(self):
        if self.browser is not None:
            self.browser.close()
            self.browser = None
        if self.playwright is not None:
            self.playwright.stop()
            self.playwright = None

    def new_context(self, viewport_name, log: PageLog):
        mobile = viewport_name in ("mobile", "narrow")
        ctx = self.browser.new_context(
            viewport=VIEWPORTS[viewport_name],
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            accept_downloads=True,
            service_workers="block",
            is_mobile=mobile,
            has_touch=mobile,
            device_scale_factor=1,
        )
        install_network_guard(ctx, self.site.base_url, log)
        return ctx

    def run(self, name, fn, viewport="desktop"):
        if self.args.only and name not in self.args.only:
            return None
        result = ScenarioResult(name)
        log = PageLog()
        ctx = None
        page = None
        start = time.monotonic()
        try:
            ctx = self.new_context(viewport, log)
            page = ctx.new_page()
            attach_monitors(page, log)
            fn(page, result, log, ctx)
            result.status = "pass"
            print(f"PASS {name} ({int((time.monotonic() - start) * 1000)} ms)")
        except harness.ScenarioSkip as skip:
            result.status = "skip"
            result.skip_reason = self.site.scrub(str(skip))
            print(f"SKIP {name}: {result.skip_reason}")
        except Exception as exc:  # noqa: BLE001 - report every failure with evidence
            result.status = "fail"
            result.error = self.site.scrub(f"{type(exc).__name__}: {exc}")
            if page is not None and not page.is_closed():
                try:
                    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", name)
                    path = screenshot(page, f"failures/{safe}__{stamp}.png")
                    result.screenshot = str(path.resolve())
                except Exception as shot_exc:  # pragma: no cover
                    result.error += f" | failure screenshot failed: {shot_exc}"
            print(format_failure(result))
        finally:
            result.console_errors = [self.site.scrub(x) for x in log.console_errors]
            result.page_errors = [self.site.scrub(x) for x in log.page_errors]
            result.failed_requests = [self.site.scrub(x) for x in log.failed_requests]
            result.bad_responses = [self.site.scrub(x) for x in log.bad_responses]
            result.blocked_external = [self.site.scrub(x) for x in log.blocked_external]
            result.duration_ms = int((time.monotonic() - start) * 1000)
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:
                    pass
            self.results.append(result)
        return result


# ---------------------------------------------------------------------------
# Shared page helpers
# ---------------------------------------------------------------------------


def open_quick_search(page, trigger="click"):
    if trigger == "keyboard":
        page.keyboard.press("Control+k")
    else:
        page.locator('button[aria-label="打开快速查找"]').first.click()
    page.wait_for_selector(".quick-search-dialog", timeout=8000)


def open_attribute_editor(page, result: ScenarioResult):
    page.wait_for_selector(".topology-editor", timeout=15000)
    page.wait_for_function(
        """() => {
          const year = document.querySelector('.topology-editor select[aria-label="年份"]');
          return year && !year.disabled;
        }""",
        timeout=30000,
    )
    before = parse_qs(urlsplit(page.url).query, keep_blank_values=True)
    result.check("mode" not in before, f"default editor unexpectedly has a mode: {page.url}")
    result.check(page.locator(".editor-page").count() == 0,
                 "attribute form appeared before clicking 属性编辑")
    page.get_by_role("button", name="属性编辑", exact=True).click()
    page.wait_for_function(
        "() => new URL(location.href).searchParams.get('mode') === 'attributes'",
        timeout=15000,
    )
    page.wait_for_selector(".editor-page", timeout=15000)
    after = parse_qs(urlsplit(page.url).query, keep_blank_values=True)
    result.check(after.get("mode") == ["attributes"]
                 and all(after.get(key) == value for key, value in before.items())
                 and set(after) <= set(before) | {"mode", "featureId"},
                 f"attribute editor did not preserve query parameters: before={before}, after={after}")
    result.check(page.locator(".topology-editor").count() == 0,
                 "map editor still displayed after switching to attributes")


def close_quick_search(page):
    page.keyboard.press("Escape")
    page.wait_for_selector(".quick-search-dialog", state="detached", timeout=5000)


def search_in_dialog(page, year, term):
    page.locator('.quick-search-dialog select[aria-label="选择年份"]').select_option(str(year))
    box = page.locator('.quick-search-dialog input[type="search"]')
    box.fill(term)
    page.wait_for_function(
        """() => {
          const dlg = document.querySelector('.quick-search-dialog');
          if (!dlg) return false;
          const status = dlg.querySelector('.status');
          if (status && /正在查找/.test(status.textContent || '')) return false;
          return dlg.querySelectorAll('.results-list li').length > 0 ||
                 (status && /没有找到|暂时不可用/.test(status.textContent || ''));
        }""",
        timeout=15000,
    )


# ---------------------------------------------------------------------------
# Scenarios: home + search
# ---------------------------------------------------------------------------


def scenario_home_desktop(page, r: ScenarioResult, log: PageLog, ctx):
    r.step("打开首页 /（1440×900）并等待省级地图加载")
    resp = goto(page, ctx_base(ctx), "/")
    r.check(resp is not None and resp.status == 200, f"/ HTTP status {resp.status if resp else None}")
    wait_for_app(page)
    page.wait_for_selector(".home", timeout=15000)
    page.wait_for_function(
        """() => document.querySelectorAll('.provinces path').length > 5
                 && document.querySelector('.map-frame[aria-busy="false"]')""",
        timeout=25000,
    )
    r.step("检查标题、主导航与快捷查找入口")
    page.wait_for_function("() => document.title.includes('CTAmap')")
    h1 = page.locator("#home-title").inner_text()
    r.check(normalize_ws(h1) == "中国历史 行政区划", f"home h1 unexpected: {h1!r}")
    r.check(normalize_ws(page.locator(".years").inner_text()) == "1949 — 2026",
            f"home year range unexpected: {page.locator('.years').inner_text()!r}")
    nav_labels = [
        t.strip() for t in page.locator(".site-nav a.nav-link").all_inner_texts()
    ]
    r.check(
        nav_labels == ["首页", "地图与变更", "双年对照", "数据下载", "协作修订", "留言与线索"],
        f"main nav labels unexpected: {nav_labels}",
    )
    footer_labels = [
        t.strip() for t in page.locator(".site-footer__links a").all_inner_texts()
    ]
    footer_hrefs = page.locator(".site-footer__links a").evaluate_all(
        "els => els.map(e => e.getAttribute('href'))"
    )
    r.check(footer_labels == ["文档", "管理员审核台"] and footer_hrefs == ["/guide/", "/review/"],
            f"footer links unexpected: labels={footer_labels!r} hrefs={footer_hrefs!r}")
    r.check(page.locator(".site-nav .quick-search-trigger").is_visible(), "quick search trigger hidden")
    r.check(page.locator(".site-nav .nav-github").is_visible(), "github link hidden")
    primary = page.locator('.actions .explore-links a[href^="/atlas/"]').first
    secondary = page.locator(".actions .download-controls a.primary").first
    change_link = page.locator('.actions .explore-links a[href^="/changes/"]').first
    r.check(normalize_ws(primary.inner_text()) == "查看地图 →", f"map action text unexpected: {primary.inner_text()!r}")
    r.check(primary.get_attribute("href") == "/atlas/?year=2026", f"map action href unexpected: {primary.get_attribute('href')!r}")
    r.check(normalize_ws(secondary.inner_text()) == "下载 2026 年数据 ↓", f"download action text unexpected: {secondary.inner_text()!r}")
    r.check(secondary.get_attribute("href") == "/api/download?year=2026&format=gpkg",
            f"home download must target the direct download endpoint: {secondary.get_attribute('href')!r}")
    status, single_2026 = self_site().request("GET", "/api/files?year=2026")
    r.check(status == 200 and isinstance(single_2026, dict), f"/api/files?year=2026 status {status}")
    home_file = check_single_year_manifest(r, single_2026, 2026) if status == 200 else None
    home_expected_formats = expected_download_formats(home_file)
    r.check(
        home_expected_formats[:1] == ["gpkg"],
        f"2026 API must expose GPKG with bytes/url, got {home_file!r}",
    )
    page.wait_for_selector(".actions .annual-format input[name='annual-format']", timeout=10000)
    home_format_inputs = page.locator(".actions .annual-format input[name='annual-format']")
    home_ui_formats = home_format_inputs.evaluate_all("els => els.map(el => el.value)")
    r.check(home_ui_formats == home_expected_formats,
            f"home download format options {home_ui_formats!r} != API formats {home_expected_formats!r}")
    home_ui_labels = page.locator(".actions .annual-format label").evaluate_all(
        "els => els.map(el => (el.innerText || '').trim())"
    )
    home_expected_labels = [DOWNLOAD_UI_FORMAT_LABELS[fmt] for fmt in home_expected_formats]
    r.check(home_ui_labels == home_expected_labels,
            f"home download format labels {home_ui_labels!r} != expected {home_expected_labels!r}")
    home_gpkg = page.locator('.actions .annual-format input[value="gpkg"]')
    r.check(home_gpkg.count() == 1 and home_gpkg.is_checked(), "home default format is not GeoPackage")
    if "shp" not in home_expected_formats:
        r.check(page.locator('.actions .annual-format input[value="shp"]').count() == 0,
                "home SHP option present although 2026 API formats does not advertise shp")
    for fmt in home_expected_formats:
        if fmt == "gpkg":
            continue
        page.locator(f'.actions .annual-format input[value="{fmt}"]').check()
        r.check(secondary.get_attribute("href") == f"/api/download?year=2026&format={fmt}",
                f"home {fmt} selection did not update download link")
    home_gpkg.check()
    r.check(secondary.get_attribute("href") == "/api/download?year=2026&format=gpkg", "home download link did not restore GeoPackage")
    r.check(
        normalize_ws(change_link.inner_text()) == "区划变更 →"
        and change_link.get_attribute("href") == "/changes/?year=2026",
        f"changes action unexpected: {change_link.inner_text()!r} / {change_link.get_attribute('href')!r}",
    )
    # Home.vue renders an interpolated "{{ year }} 年单位统计" label; the default
    # year is 2026, so the hero note must read "2026 年单位统计" (not the retired
    # static "区划统计" copy).
    r.check(normalize_ws(page.locator(".hero-note .stats-label").inner_text()) == "2026 年单位统计",
            f"home stats label unexpected: {page.locator('.hero-note .stats-label').inner_text()!r}")
    r.check(normalize_ws(page.locator(".map-heading").inner_text()) == "2026 年 · 省级区划",
            f"home map heading unexpected: {page.locator('.map-heading').inner_text()!r}")
    r.check(page.locator('.actions a[href^="/download/"]').count() == 0,
            "home still links to the old /download/?year= page instead of direct download")
    r.check(page.locator(".home .intro").count() == 0, "retired home intro copy is still rendered")

    r.step("检查首页布局（无横向溢出/控件重叠/标题被页头遮挡）")
    assert_layout(r, page, "home desktop")
    capture(r, page, "desktop/home.png", full_page=True)

    r.step("真实点击时间轴刻度按钮 1949，确认年份显示、地图与下载目标同步")
    page.locator(".ticks button", has_text="1949").first.click()
    page.wait_for_function(
        """() => document.querySelector('.year-display strong')?.textContent.trim() === '1949'
                 && document.querySelector('.map-frame[aria-busy="false"]')
                 && document.querySelectorAll('.provinces path').length > 5""",
        timeout=25000,
    )
    r.check(page.locator('.ticks button.selected').inner_text().strip() == '1949', "timeline selection did not update to 1949")
    r.check(normalize_ws(primary.inner_text()) == "查看地图 →", f"map link text unexpected after selecting 1949: {primary.inner_text()!r}")
    r.check(normalize_ws(page.locator(".map-heading").inner_text()) == "1949 年 · 省级区划",
            f"map heading not updated after 1949: {page.locator('.map-heading').inner_text()!r}")
    r.check(primary.get_attribute("href") == "/atlas/?year=1949", f"primary href not synced after 1949: {primary.get_attribute('href')!r}")
    r.check(secondary.get_attribute("href") == "/api/download?year=1949&format=gpkg",
            f"home download href not synced after 1949: {secondary.get_attribute('href')!r}")
    r.check(change_link.get_attribute("href") == "/changes/?year=1949", f"changes href not synced after 1949: {change_link.get_attribute('href')!r}")

    r.step("真实点击首页“下载数据”，确认直接触发 1949 年下载且不跳转旧下载页")
    home_download_requests = []

    def _home_download_route(route):
        url = route.request.url
        if "/api/download" not in url:
            route.continue_()
            return
        home_download_requests.append(url)
        route.fulfill(
            status=200,
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Disposition": 'attachment; filename="CTAmap_1949_home-download.gpkg"',
            },
            body=b"home-download-e2e",
        )

    page.route("**/api/download**", _home_download_route)
    with page.expect_download(timeout=15000) as dl_info:
        secondary.click()
    home_download = dl_info.value
    r.check(home_download.suggested_filename == "CTAmap_1949_home-download.gpkg",
            f"home download filename unexpected: {home_download.suggested_filename!r}")
    r.check(
        len(home_download_requests) == 1 and "year=1949" in home_download_requests[0],
        f"home download request unexpected: {home_download_requests!r}",
    )
    page.wait_for_timeout(200)
    r.check(urlsplit(page.url).path == "/" and page.locator(".home").count() == 1,
            f"home download navigated away from the homepage: {page.url}")
    page.unroute("**/api/download**", _home_download_route)

    r.step("真实点击“进入地图”，确认跳转到 /atlas/?year=1949")
    primary.click()
    page.wait_for_url("**/atlas/?year=1949", timeout=15000)
    parsed = urlsplit(page.url)
    r.check(parsed.path == "/atlas/" and parse_qs(parsed.query).get("year") == ["1949"],
            f"unexpected atlas url after click: {page.url}")
    page.wait_for_selector(".atlas", timeout=15000)
    wait_atlas_loaded(page, 1949)
    assert_no_island_markers(r, page.locator("body").inner_text(), "home atlas target")
    assert_clean(r, log, label="home")


def scenario_search_desktop(page, r: ScenarioResult, log: PageLog, ctx):
    base = ctx_base(ctx)
    r.step("首页点击“快速查找”，选 2018 年搜索“莱芜”，确认真实结果并点击进入地图")
    goto(page, base, "/")
    wait_for_app(page)
    open_quick_search(page)
    search_in_dialog(page, 2018, "莱芜")
    results = page.locator(".quick-search-dialog .results-list li")
    r.check(results.count() >= 1, "search 莱芜 2018 returned no results")
    text = page.locator(".quick-search-dialog .results-list").inner_text()
    r.check("莱芜" in text, f"search results lack 莱芜: {text[:200]!r}")
    capture(r, page, "desktop/search-results.png")
    first_href = results.first.locator("a").get_attribute("href") or ""
    first_params = parse_qs(urlsplit(first_href).query)
    r.check(urlsplit(first_href).path == "/atlas/", f"search result link unexpected: {first_href!r}")
    r.check(
        first_params.get("year") == ["2018"]
        and first_params.get("province") == ["370000"]
        and first_params.get("level") == ["prefecture"]
        and bool(first_params.get("featureId")),
        f"search result link params unexpected: {first_href!r}",
    )
    results.first.locator("a").click()
    page.wait_for_url("**/atlas/**", timeout=15000)
    q = parse_qs(urlsplit(page.url).query)
    r.check(q.get("year") == ["2018"] and q.get("province") == ["370000"],
            f"search result navigation params unexpected: {page.url}")
    r.step("等待地图页完成查询参数驱动的加载")
    wait_for_app(page)
    page.wait_for_function(
        """() => document.body.innerText.includes('2018') && !document.querySelector('.app-loading')""",
        timeout=25000,
    )

    r.step("在 /guide/ 页按 Ctrl+K 打开全站搜索，切 2021 年搜索“南山区”")
    goto(page, base, "/guide/")
    wait_for_app(page)
    open_quick_search(page, trigger="keyboard")
    assert_modal(r, page, ".quick-search-dialog", "quick search")
    search_in_dialog(page, 2021, "南山区")
    res_text = page.locator(".quick-search-dialog .results-list").inner_text()
    r.check("南山区" in res_text and ("440305" in res_text or "230404" in res_text),
            f"2021 南山区 results unexpected: {res_text[:300]!r}")
    r.step("按 Esc 关闭搜索弹窗")
    close_quick_search(page)
    r.check(page.locator(".quick-search-dialog").count() == 0, "search dialog still present after Esc")
    assert_layout(r, page, "guide after search close")
    assert_clean(r, log, label="search")


def ctx_base(ctx):
    # The guard records the allowed origin; derive it from the page's base URL.
    # All requests are loopback to the isolated server.
    return _BASE_URL[0]


_BASE_URL = [""]


# ---------------------------------------------------------------------------
# Scenarios: download / guide / compare / years
# ---------------------------------------------------------------------------


FILES_MANIFEST_BASE_KEYS = frozenset({
    "year", "bytes", "version", "url", "formats",
})
LOCAL_FILES_MANIFEST_KEYS = FILES_MANIFEST_BASE_KEYS | {"source", "precision"}
CLOUD_FILES_MANIFEST_OPTIONAL_KEYS = frozenset({"layers"})
LOCAL_FILES_MANIFEST_OPTIONAL_KEYS = frozenset({
    "layers", "whole", "previewOnly", "previewName",
})


def check_files_manifest_contract(r, files, envelope=None):
    """Validate the two proven /api/files item contracts.

    Local preview items require 7 keys and allow optional whole/layers (plus
    manifest preview fields). Cloud native-annual items require 5 keys with
    top-level/envelope precision='native', allow optional layers, and may use
    version='native-annual' without per-item source/precision.
    """
    if envelope is not None:
        r.check(
            isinstance(envelope, dict) and envelope.get("precision") == "native",
            "/api/files envelope precision unexpected: "
            f"{envelope.get('precision') if isinstance(envelope, dict) else envelope!r}",
        )
    for f in files:
        keys = set(f.keys())
        local_ok = LOCAL_FILES_MANIFEST_KEYS <= keys <= (
            LOCAL_FILES_MANIFEST_KEYS | LOCAL_FILES_MANIFEST_OPTIONAL_KEYS
        )
        cloud_ok = FILES_MANIFEST_BASE_KEYS <= keys <= (
            FILES_MANIFEST_BASE_KEYS | CLOUD_FILES_MANIFEST_OPTIONAL_KEYS
        )
        r.check(local_ok or cloud_ok,
                f"file keys unexpected for {f.get('year')}: {sorted(keys)}")
        formats = f.get("formats")
        r.check(isinstance(formats, dict) and set(formats) <= {"kml", "shp", "geojson"},
                f"file formats unexpected for {f.get('year')}: {formats!r}")
        if isinstance(formats, dict):
            for fmt, meta in formats.items():
                r.check(
                    isinstance(meta, dict)
                    and "size" in meta
                    and set(meta.keys()) <= {"size", "sha256"}
                    and type(meta.get("size")) is int
                    and meta["size"] > 0
                    and (
                        "sha256" not in meta
                        or (isinstance(meta["sha256"], str)
                            and re.fullmatch(r"[0-9a-f]{64}", meta["sha256"]) is not None)
                    ),
                    f"file {fmt} format metadata unexpected for {f.get('year')}: {meta!r}",
                )
        version = f.get("version")
        if local_ok:
            source = f.get("source")
            r.check(f.get("precision") == "native",
                    f"file precision unexpected for {f.get('year')}: {f.get('precision')!r}")
            r.check(
                isinstance(version, str) and isinstance(source, str)
                and source in (version, f"{version}-corrected"),
                f"file source unexpected for {f.get('year')}: {source!r}",
            )
        if "layers" in f:
            r.check(isinstance(f["layers"], (list, dict)),
                    f"file layers unexpected for {f.get('year')}: {type(f['layers']).__name__}")
        if "whole" in f:
            r.check(isinstance(f["whole"], dict),
                    f"file whole unexpected for {f.get('year')}: {type(f['whole']).__name__}")
        if "previewOnly" in f:
            r.check(isinstance(f["previewOnly"], bool),
                    f"file previewOnly unexpected for {f.get('year')}: {f['previewOnly']!r}")
        if "previewName" in f:
            r.check(isinstance(f["previewName"], str),
                    f"file previewName unexpected for {f.get('year')}: {f['previewName']!r}")


DOWNLOAD_UI_FORMAT_LABELS = {
    "gpkg": "GeoPackage",
    "shp": "Shapefile",
    "kml": "KML",
    "geojson": "GeoJSON",
}


def expected_download_formats(file):
    """Expected Downloads.vue/AnnualFormat order for a trusted 1995 legacy row."""
    if not isinstance(file, dict):
        return []
    formats = file.get("formats")
    if not isinstance(formats, dict):
        return []
    expected = []
    bytes_value = file.get("bytes")
    url = file.get("url")
    if (
        isinstance(bytes_value, int)
        and not isinstance(bytes_value, bool)
        and bytes_value > 0
        and isinstance(url, str)
        and url.startswith("/api/download?")
    ):
        expected.append("gpkg")
    for fmt in ("shp", "kml", "geojson"):
        if fmt in formats:
            expected.append(fmt)
    return expected


def check_single_year_manifest(r, payload, year):
    """Validate GET /api/files?year=YYYY and return its sole item (or None)."""
    expected_year = int(year)
    if not isinstance(payload, dict):
        r.check(False, f"/api/files?year={expected_year} payload must be an object: {payload!r}")
        return None
    files = payload.get("files")
    if not (
        isinstance(files, list)
        and len(files) == 1
        and isinstance(files[0], dict)
        and files[0].get("year") == expected_year
    ):
        r.check(False, f"/api/files?year={expected_year} expected one {expected_year} item, got {files!r}")
        return None
    item = files[0]
    check_files_manifest_contract(r, [item], payload)
    bytes_value = item.get("bytes")
    version = item.get("version")
    r.check(
        isinstance(bytes_value, int)
        and not isinstance(bytes_value, bool)
        and bytes_value > 0,
        f"{expected_year} bytes unexpected: {bytes_value!r}",
    )
    r.check(
        item.get("url") == f"/api/download?year={expected_year}",
        f"{expected_year} url unexpected: {item.get('url')!r}",
    )
    if "source" in item and "precision" in item:
        expected_version = "R2" if 1995 <= expected_year <= 1999 else "R1"
        r.check(
            version == expected_version,
            f"{expected_year} version expected {expected_version}, got {version!r}",
        )
        r.check(
            item.get("precision") == "native",
            f"{expected_year} precision expected native, got {item.get('precision')!r}",
        )
        r.check(
            item.get("source") in (expected_version, f"{expected_version}-corrected"),
            f"{expected_year} source unexpected: {item.get('source')!r}",
        )
    else:
        r.check(
            isinstance(version, str) and bool(version),
            f"{expected_year} cloud-shape version unexpected: {version!r}",
        )
    return item


def scenario_download_1995(page, r: ScenarioResult, log: PageLog, ctx):
    base = ctx_base(ctx)
    r.step("打开 /download/?year=1995 并等待 /api/files 清单渲染")
    resp = goto(page, base, "/download/?year=1995")
    r.check(resp is not None and resp.status == 200, f"download status {resp.status if resp else None}")
    wait_for_app(page)
    page.wait_for_selector(".selection__number", timeout=20000)
    r.check(normalize_ws(page.locator(".downloads h1").inner_text()) == "下载年度行政区划数据",
            f"download h1 unexpected: {page.locator('.downloads h1').inner_text()!r}")
    r.check(normalize_ws(page.locator(".downloads .lede").inner_text()) == "选择年份、图层和格式，下载当年行政区划数据。年度包为发布快照，不含后续协作修订；当前可下载年份以本页显示为准。",
            f"download lede unexpected: {page.locator('.downloads .lede').inner_text()!r}")
    sel = page.locator(".selection__number").inner_text()
    r.check(sel.strip().startswith("1995"), f"initial selected year not 1995: {sel!r}")
    batch_text = normalize_ws(page.locator(".selection__batch").inner_text())
    r.check(batch_text == "十段线 / 省级 / 地级 / 县级分层可选", f"1995 visible batch label unexpected: {batch_text!r}")
    r.check(page.locator(".selection__batch .sr-only").count() == 0,
            "download page still renders hidden batch/version copy in .selection__batch")

    r.step("先检查 API 清单与 1995 单年格式契约，再操作格式 UI")
    status, data = self_site().request("GET", "/api/files")
    r.check(status == 200 and isinstance(data, dict), f"/api/files status {status}")
    files = data.get("files", []) if isinstance(data, dict) else []
    r.check(len(files) == 78 and [f.get("year") for f in files] == list(range(1949, 2027)),
            f"/api/files years unexpected: count={len(files)}")
    check_files_manifest_contract(r, files, data)
    for f in files:
        version = f.get("version")
        if "source" in f and "precision" in f:
            expected = "R2" if 1995 <= f["year"] <= 1999 else "R1"
            r.check(bool(version) and expected in str(version),
                    f"file version unexpected for {f.get('year')}: {version!r}")
        else:
            r.check(isinstance(version, str) and bool(version),
                    f"file version unexpected for {f.get('year')}: {version!r}")
        r.check(f.get("url") == f"/api/download?year={f['year']}",
                f"file url unexpected for {f.get('year')}: {f.get('url')!r}")
    assert_no_island_fields(r, data, "/api/files")
    status, single_1995 = self_site().request("GET", "/api/files?year=1995")
    r.check(status == 200 and isinstance(single_1995, dict),
            f"/api/files?year=1995 status {status}")
    file_1995 = check_single_year_manifest(r, single_1995, 1995) if status == 200 else None
    expected_formats = expected_download_formats(file_1995)
    r.check(
        expected_formats[:1] == ["gpkg"],
        f"1995 API must expose GPKG with bytes/url, got {file_1995!r}",
    )
    status, catalog_1995 = self_site().request("GET", "/api/catalog?year=1995")
    r.check(status == 200 and isinstance(catalog_1995, dict), f"/api/catalog?year=1995 status {status}")
    r.check("revision" not in catalog_1995, f"/api/catalog?year=1995 must not expose revision: {list(catalog_1995)[:8]}")
    assert_no_island_fields(r, catalog_1995, "/api/catalog?year=1995")

    r.step("校验 UI 格式选项与 1995 真实可选格式逐项一致")
    page.wait_for_selector(".selection .annual-format input[name='annual-format']", timeout=10000)
    format_inputs = page.locator(".selection .annual-format input[name='annual-format']")
    ui_formats = format_inputs.evaluate_all("els => els.map(el => el.value)")
    r.check(ui_formats == expected_formats,
            f"download format options {ui_formats!r} != API formats {expected_formats!r}")
    ui_labels = page.locator(".selection .annual-format label").evaluate_all(
        "els => els.map(el => (el.innerText || '').trim())"
    )
    expected_labels = [DOWNLOAD_UI_FORMAT_LABELS[fmt] for fmt in expected_formats]
    r.check(ui_labels == expected_labels,
            f"download format labels {ui_labels!r} != expected {expected_labels!r}")
    gpkg_input = page.locator('.selection .annual-format input[value="gpkg"]')
    r.check(gpkg_input.count() == 1 and gpkg_input.is_checked(),
            "download default format is not GeoPackage")
    if "shp" not in expected_formats:
        r.check(page.locator('.selection .annual-format input[value="shp"]').count() == 0,
                "SHP option present although 1995 API formats does not advertise shp")
    major = page.locator(".selection__actions a.button--primary").get_attribute("href") or ""
    r.check(major == "/api/download?year=1995&format=gpkg", f"primary download link unexpected: {major!r}")
    for fmt in expected_formats:
        if fmt == "gpkg":
            continue
        page.locator(f'.selection .annual-format input[value="{fmt}"]').check()
        r.check(
            page.locator(".selection__actions a.button--primary").get_attribute("href")
            == f"/api/download?year=1995&format={fmt}",
            f"{fmt} selection did not update download link",
        )
        r.check(
            parse_qs(urlsplit(page.url).query).get("format") == [fmt],
            f"{fmt} selection not reflected in URL: {page.url}",
        )
    gpkg_input.check()
    r.check(
        page.locator(".selection__actions a.button--primary").get_attribute("href")
        == "/api/download?year=1995&format=gpkg",
        "download link did not restore GeoPackage",
    )
    r.check(
        parse_qs(urlsplit(page.url).query).get("format") == ["gpkg"],
        f"format selection not restored to gpkg in URL: {page.url}",
    )
    r.check(normalize_ws(page.locator(".selection__actions .download-cta__title").inner_text()) == "一键下载 1995 年数据",
            f"primary download CTA title unexpected: {page.locator('.selection__actions .download-cta__title').inner_text()!r}")
    r.check("GeoPackage" in page.locator(".selection__actions .download-cta__meta").inner_text(),
            f"primary download CTA meta unexpected: {page.locator('.selection__actions .download-cta__meta').inner_text()!r}")
    detail_link = page.locator(".selection__actions a.text-link").get_attribute("href") or ""
    r.check(detail_link == "/years/1995/", f"year detail link unexpected: {detail_link!r}")
    r.check(normalize_ws(page.locator(".selection__actions a.text-link").inner_text()) == "查看 1995 年资料 →",
            f"year detail link text unexpected: {page.locator('.selection__actions a.text-link').inner_text()!r}")
    r.check("批量下载" in normalize_ws(page.locator(".batch-trigger").inner_text()),
            f"batch trigger text unexpected: {page.locator('.batch-trigger').inner_text()!r}")
    assert_no_island_markers(r, page.locator("body").inner_text(), "download page")
    assert_no_island_markers(r, page.content(), "download page HTML")

    assert_layout(r, page, "download desktop")
    capture(r, page, "desktop/download-1995.png")

    r.step("真实点击年份区间 2020–2026，再点年份卡 2025")
    page.locator(".segments button", has_text="2020–2026").click()
    page.wait_for_function(
        "() => document.querySelector('.selection__number')?.textContent.trim().startsWith('2026')",
        timeout=10000,
    )
    r.check("year=2026" in page.url, f"URL not updated after segment click: {page.url}")
    page.locator(".year-card__select", has_text="2025").first.click()
    page.wait_for_function(
        "() => document.querySelector('.selection__number')?.textContent.trim().startsWith('2025')",
        timeout=8000,
    )
    r.check("year=2025" in page.url, f"URL not updated after year card click: {page.url}")
    page.locator(".segments button", has_text="1990–1999").click()
    page.locator(".year-card__select", has_text="1995").first.click()
    page.wait_for_function(
        "() => document.querySelector('.selection__number')?.textContent.trim().startsWith('1995')",
        timeout=8000,
    )

    r.step("点击“批量下载”，检查 78 年列表、默认勾选 1995 与清单条目")
    page.locator(".batch-trigger").click()
    page.wait_for_selector(".batch-dialog", timeout=10000)
    r.check(normalize_ws(page.locator(".batch-dialog #batch-title").inner_text()) == "批量下载",
            f"batch dialog heading unexpected: {page.locator('.batch-dialog #batch-title').inner_text()!r}")
    r.check(
        normalize_ws(page.locator(".batch-dialog .batch-header p").inner_text()) == "选择年份，复制列表或直接下载。",
        f"batch dialog hint unexpected: {page.locator('.batch-dialog .batch-header p').inner_text()!r}",
    )
    r.check("选择年份，轻松下载" not in page.locator(".batch-dialog").inner_text(),
            "batch dialog still shows the retired heading copy")
    r.check(page.locator(".batch-dialog .batch-year__rev").count() == 0,
            "batch dialog still renders island revision badges")
    r.check(page.locator(".batch-dialog .batch-revision-note").count() == 0,
            "batch dialog still renders island revision notes")
    page.wait_for_function(
        "() => document.querySelectorAll('.batch-year input[type=checkbox]').length === 78",
        timeout=15000,
    )
    r.check(page.locator(".batch-year input[type=checkbox]").count() == 78, "batch list does not have 78 years")
    checkbox_labels = page.locator(".batch-year input[type=checkbox]").evaluate_all(
        "els => els.map(el => el.getAttribute('aria-label') || '')"
    )
    r.check(all(re.fullmatch(r"\d{4} 年", label) for label in checkbox_labels),
            f"batch checkbox aria labels leaked extra wording: {checkbox_labels[:5]}")
    r.check(page.locator(".batch-dialog .batch-file__revision").count() == 0,
            "batch list still renders island revision labels")
    assert_no_island_markers(r, page.locator(".batch-dialog").inner_text(), "batch dialog")
    assert_no_island_markers(r, page.locator(".batch-dialog").evaluate("el => el.outerHTML"), "batch dialog HTML")
    summary = page.locator(".batch-summary").inner_text()
    r.check("已选 1 年" in summary, f"batch default summary unexpected: {summary!r}")
    rows = page.locator(".batch-list .batch-file")
    r.check(rows.count() == 1, f"batch default list count unexpected: {rows.count()}")
    row_text = rows.first.inner_text()
    r.check(
        "1995" in row_text and "GPKG" in row_text
        and "CTAmap 团队修订公开版（1949–2026）" in row_text
        and "原始精度" in row_text,
        f"batch 1995 row unexpected: {row_text!r}",
    )
    r.check("内伶仃" not in row_text and "伶仃" not in row_text, f"batch 1995 row leaked island label: {row_text!r}")
    link_href = rows.first.locator("a").get_attribute("href") or ""
    r.check(link_href == "/api/download?year=1995&format=gpkg", f"batch download link unexpected: {link_href!r}")

    r.step("勾选 1996 年，确认已选 2 年与两条文件信息")
    page.locator('.batch-year input[type=checkbox][value="1996"]').click()
    page.wait_for_function(
        "() => (document.querySelector('.batch-summary')?.innerText || '').includes('已选 2 年')",
        timeout=8000,
    )
    r.check(page.locator(".batch-list .batch-file").count() == 2, "batch list should have 2 rows")
    list_text = page.locator(".batch-list").inner_text()
    r.check("1996" in list_text and "/api/download?year=1996" in list_text, "batch list missing 1996 entry")

    r.step("设置区间 1990 至 1992 并点击“添加区间”，确认列表合并为 5 年")
    selects = page.locator(".batch-range select")
    selects.nth(0).select_option("1990")
    selects.nth(1).select_option("1992")
    page.locator(".batch-range button", has_text="添加区间").click()
    page.wait_for_function(
        "() => (document.querySelector('.batch-summary')?.innerText || '').includes('已选 5 年')",
        timeout=8000,
    )
    r.check(page.locator(".batch-list .batch-file").count() == 5, "batch list should have 5 rows after range add")
    assert_modal(r, page, ".batch-dialog", "batch download")

    r.step("点击“清空选择”，再重新勾选 1995/1996 并确认列表恢复")
    page.locator(".batch-controls button", has_text="清空选择").click()
    page.wait_for_function(
        "() => (document.querySelector('.batch-summary')?.innerText || '').includes('已选 0 年')",
        timeout=8000,
    )
    page.locator('.batch-year input[type=checkbox][value="1995"]').click()
    page.locator('.batch-year input[type=checkbox][value="1996"]').click()
    page.wait_for_function(
        "() => (document.querySelector('.batch-summary')?.innerText || '').includes('已选 2 年')",
        timeout=8000,
    )
    r.check(page.locator(".batch-list .batch-file").count() == 2, "batch list should be 2 after reselect")
    r.step("按 Esc 关闭批量下载弹窗")
    page.keyboard.press("Escape")
    page.wait_for_selector(".batch-dialog", state="detached", timeout=8000)
    assert_clean(r, log, label="download")


def scenario_guide_and_years(page, r: ScenarioResult, log: PageLog, ctx):
    base = ctx_base(ctx)
    r.step("打开 /guide/，检查标题、目录、内部链接与旧站反馈原文")
    resp = goto(page, base, "/guide/")
    r.check(resp is not None and resp.status == 200, f"guide status {resp.status if resp else None}")
    wait_for_app(page)
    page.wait_for_selector("article.guide", timeout=15000)
    r.check(normalize_ws(page.locator("article.guide h1").inner_text()) == "资料目录与使用说明",
            f"guide h1 unexpected: {page.locator('article.guide h1').inner_text()!r}")
    r.check(page.locator(".toc a").count() == 5, f"guide toc entries unexpected: {page.locator('.toc a').count()}")
    r.check(
        [normalize_ws(t) for t in page.locator(".toc a").all_inner_texts()]
        == ["快速开始", "资料目录", "使用说明", "引用与许可", "旧站反馈"],
        f"guide toc labels unexpected: {[t.strip() for t in page.locator('.toc a').all_inner_texts()]}",
    )
    hrefs = page.locator("article.guide a[href]").evaluate_all("els => els.map(e => e.getAttribute('href'))")
    for needed in ("/download/", "/atlas/", "/years/1949/"):
        r.check(needed in hrefs or any(h and h.endswith(needed) for h in hrefs),
                f"guide missing link {needed!r}")
    r.check(
        [normalize_ws(t) for t in page.locator(".steps .step h3").all_inner_texts()]
        == ["下载一个地区", "下载一整年", "查历年变更"],
        f"guide quick-start step titles unexpected: {page.locator('.steps .step h3').all_inner_texts()}",
    )
    r.check(
        [el.get_attribute("href") for el in page.locator(".steps .step a").all()]
        == ["/atlas/", "/download/", "/changes/"],
        f"guide quick-start links unexpected: {[a.get_attribute('href') for a in page.locator('.steps .step a').all()]}",
    )
    guide_text = page.locator("article.guide").inner_text()
    r.check("在地图上选中地区，点“下载”并选择格式。" in guide_text,
            "guide quick-start does not describe the selected-region download flow")
    r.check("选择年份，一次下载省、市、县三层数据。" in guide_text,
            "guide quick-start does not describe the yearly download flow")
    for retired in ("GUIDE · 资料与说明", "选择年份并下载", "进入年度地图", "版本与使用范围"):
        r.check(retired not in guide_text, f"guide still contains retired copy: {retired!r}")
    assert_no_island_markers(r, guide_text, "guide")
    r.check(page.locator("#early-data").count() == 1, "guide missing #early-data section")
    r.check("呼中区" in guide_text, "legacy feedback quote missing")
    r.step("真实点击目录“引用与许可”，确认滚动到对应章节")
    page.locator(".toc a", has_text="引用与许可").click()
    page.wait_for_function(
        """() => {
          const el = document.querySelector('#citation');
          if (!el) return false;
          const r = el.getBoundingClientRect();
          return window.scrollY > 100 && r.top >= 0 && r.top < window.innerHeight;
        }""",
        timeout=8000,
    )
    assert_layout(r, page, "guide desktop")
    capture(r, page, "desktop/guide.png")

    if not self_site().has_artifact("year_pages"):
        # Optional annual static pages not built (e.g. npm run build:pages not
        # run): skip just this sub-block; --strict-artifacts still fails it.
        msg = ("/years/2018/ skipped: dist/years/2018/index.html missing "
               "(run `npm run build:pages` before the full e2e)")
        if self_site().strict_artifacts:
            r.check(False, f"STRICT-ARTIFACTS: {msg}")
        r.step(f"跳过：{msg}")
        r.checks.append({"ok": True, "message": f"SKIP {msg}"})
    else:
        r.step("打开 /years/2018/ 静态年度页，确认 200 且为 2018 年内容页")
        resp = goto(page, base, "/years/2018/")
        r.check(resp is not None and resp.status == 200, f"/years/2018/ status {resp.status if resp else None}")
        body = page.locator("body").inner_text()
        r.check("2018" in body, "/years/2018/ body does not mention 2018")
        for bad_marker in ("404", "页面未找到", "Not Found"):
            r.check(bad_marker not in body, f"/years/2018/ looks like an error page ({bad_marker})")
        r.check(page.locator("body *").count() > 10, "/years/2018/ rendered almost nothing")
        r.check(page.locator('a[href*="/download/"], a[href*="/atlas/"]').count() >= 1,
                "/years/2018/ missing atlas/download links")
        assert_layout(r, page, "years/2018 desktop")
        capture(r, page, "desktop/year-2018.png")
    assert_clean(r, log, label="guide+years")


def scenario_compare_desktop(page, r: ScenarioResult, log: PageLog, ctx):
    base = ctx_base(ctx)
    r.step("打开 /compare/ 默认参数（2018 vs 2019 山东地级）并等待两层地图绘制")
    resp = goto(page, base, "/compare/?year=2018&to=2019&province=370000&level=prefecture")
    r.check(resp is not None and resp.status == 200, f"compare status {resp.status if resp else None}")
    wait_for_app(page)
    page.wait_for_selector(".compare-page", timeout=15000)
    page.wait_for_function(
        """() => {
          const layers = document.querySelectorAll('.map-layer');
          if (layers.length !== 2) return false;
          if (document.querySelector('.map-status')) return false;
          return [...layers].every(l => l.querySelectorAll('path').length > 0);
        }""",
        timeout=30000,
    )
    r.check(page.locator(".map-layer").count() == 2, "compare should render 2 map layers")
    counts = page.locator(".map-layer").evaluate_all(
        "els => els.map(e => e.querySelectorAll('path').length)"
    )
    r.check(all(c > 0 for c in counts), f"compare layer feature counts unexpected: {counts}")
    caption = normalize_ws(page.locator(".map-caption").inner_text())
    r.check(caption == "370000 / 地级 / 2018 — 2019",
            f"compare caption unexpected: {caption!r}")
    left_opts = page.locator(".controls select").nth(0).locator("option").count()
    right_opts = page.locator(".controls select").nth(1).locator("option").count()
    r.check(left_opts == 78 and right_opts == 78,
            f"compare year options should be 78: left={left_opts} right={right_opts}")
    assert_layout(r, page, "compare desktop")
    capture(r, page, "desktop/compare.png")

    r.step("切换为 2018/2019 山东县级，确认 URL、caption 与地图更新")
    selects = page.locator(".controls select")
    selects.nth(3).select_option("county")
    page.wait_for_function(
        """() => {
          const u = new URL(location.href);
          return u.searchParams.get('level') === 'county' &&
                 !document.querySelector('.map-status') &&
                 document.querySelectorAll('.map-layer path').length > 0;
        }""",
        timeout=30000,
    )
    caption = normalize_ws(page.locator(".map-caption").inner_text())
    r.check(caption == "370000 / 县级 / 2018 — 2019", f"caption did not update level: {caption!r}")
    r.check("level=county" in page.url, f"URL not synced for level: {page.url}")

    r.step("调整分割线（键盘 Right/Home/End）与缩放按钮")
    slider = page.locator(".split-input")
    slider.focus()
    page.keyboard.press("ArrowRight")
    r.check(slider.get_attribute("aria-valuenow") == "52",
            f"split slider not 52 after ArrowRight: {slider.get_attribute('aria-valuenow')}")
    page.keyboard.press("Home")
    r.check(slider.get_attribute("aria-valuenow") == "0", "split slider Home failed")
    page.keyboard.press("End")
    r.check(slider.get_attribute("aria-valuenow") == "100", "split slider End failed")
    before_box = page.locator(".map-layer").first.get_attribute("viewBox")
    page.get_by_role("button", name="放大地图").click()
    after_box = page.locator(".map-layer").first.get_attribute("viewBox")
    r.check(before_box != after_box, f"zoom did not change viewBox: {before_box!r} -> {after_box!r}")
    page.get_by_role("button", name="全图").click()
    r.check(page.locator(".map-layer").first.get_attribute("viewBox") != after_box,
            "fit button did not change viewBox back")

    r.step("点击地图区域，确认区域信息、修订入口与“下载”所选区划弹窗（不再跳全年下载）")
    target = page.locator(".map-layer").first.locator("path").first
    target.click(force=True)
    page.wait_for_selector(".detail-content", timeout=12000)
    detail = page.locator(".detail-content")
    r.check(detail.is_visible(), "detail panel did not appear after map click")
    detail_text = detail.inner_text()
    r.check(
        "查看年度地图" in detail_text and "提交修订" in detail_text and "查看变更" in detail_text,
        f"detail actions missing: {detail_text[:200]!r}",
    )
    assert_no_yearly_download_links(r, detail, "compare selected detail")
    r.check("下载数据" not in detail_text and "下载全年" not in detail_text,
            f"compare detail still shows yearly-download copy: {detail_text[:240]!r}")
    detail_hrefs = detail.locator("a").evaluate_all(
        "els => els.map(e => ({ href: e.getAttribute('href') || '', text: (e.textContent || '').trim() }))"
    )
    atlas_links = [item for item in detail_hrefs if item["href"].startswith("/atlas/")]
    r.check(len(atlas_links) >= 1, f"detail atlas link missing: {detail_hrefs}")
    atlas_params = parse_qs(urlsplit(atlas_links[0]["href"]).query)
    selected_code = normalize_ws(detail.locator(".selected-name code").inner_text())
    selected_name = normalize_ws(detail.locator(".selected-name strong").inner_text())
    selected_crumb = normalize_ws(detail.locator(".selected-name span").inner_text())
    r.check(bool(selected_name) and bool(selected_code),
            f"compare selected identity unexpected: name={selected_name!r} code={selected_code!r}")
    r.check(selected_crumb == "2018 年 · 县级", f"compare selected crumb unexpected: {selected_crumb!r}")
    r.check(
        atlas_params.get("year") == ["2018"]
        and atlas_params.get("province") == ["370000"]
        and atlas_params.get("level") == ["county"]
        and atlas_params.get("code") == [selected_code]
        and bool(atlas_params.get("featureId")),
        f"detail atlas link params unexpected: {atlas_links[0]['href']!r}",
    )
    r.check(
        any(item["href"].startswith("/edit/") and "提交修订" in item["text"] for item in detail_hrefs),
        f"detail edit link missing: {detail_hrefs}",
    )
    r.check(
        any(item["href"].startswith("/changes/") and "查看变更" in item["text"] for item in detail_hrefs),
        f"detail changes link missing: {detail_hrefs}",
    )
    download_trigger = detail.locator(".actions .re-trigger")
    r.check(download_trigger.count() == 1 and normalize_ws(download_trigger.inner_text()) == "下载",
            f"compare selected download trigger unexpected: count={download_trigger.count()} text={download_trigger.inner_text() if download_trigger.count() else ''!r}")
    download_trigger.click()
    page.wait_for_selector(".re-dialog", timeout=8000)
    compare_dialog = page.locator(".re-dialog")
    assert_selected_download_dialog(
        r,
        page,
        compare_dialog,
        year=2018,
        level_label="县级",
        name=selected_name,
        code=selected_code,
        label="compare selected download",
    )
    page.locator(".re-dialog .re-close").click()
    page.wait_for_selector(".re-dialog", state="detached", timeout=8000)
    assert_no_island_markers(r, detail.inner_text(), "compare detail")
    assert_no_island_markers(r, page.locator("body").inner_text(), "compare page")
    assert_clean(r, log, label="compare")


# ---------------------------------------------------------------------------
# Scenarios: atlas / edit / review (filled once their views are available)
# ---------------------------------------------------------------------------


def wait_atlas_loaded(page, expected_year=None, timeout=35000):
    page.wait_for_function(
        """(expected) => {
          const num = document.querySelector('.stage__year-num');
          if (!num || !num.textContent.trim()) return false;
          if (expected !== null && num.textContent.trim() !== String(expected)) return false;
          if (document.querySelector('.stage__progress')) return false;
          const sub = document.querySelector('.stage__year-sub');
          if (sub && /加载中/.test(sub.textContent || '')) return false;
          if (document.querySelector('.stage__state--error')) return true;
          return document.querySelectorAll('.map__units path.unit').length > 0 || Boolean(document.querySelector('.stage__state'));
        }""",
        arg=str(expected_year) if expected_year is not None else None,
        timeout=timeout,
    )


def scenario_atlas_1949(page, r: ScenarioResult, log: PageLog, ctx):
    base = ctx_base(ctx)
    r.step("打开 /atlas/?year=1949 并等待地图、目录与年份控件加载")
    resp = goto(page, base, "/atlas/?year=1949")
    r.check(resp is not None and resp.status == 200, f"atlas status {resp.status if resp else None}")
    wait_for_app(page)
    page.wait_for_selector(".atlas", timeout=15000)
    wait_atlas_loaded(page, 1949)
    r.check(page.locator(".stage__state--error").count() == 0, "atlas rendered an error state for 1949")
    r.check(page.locator(".stage__year-num").inner_text().strip() == "1949",
            f"atlas year unexpected: {page.locator('.stage__year-num').inner_text()!r}")
    r.check("个单元" in page.locator(".stage__year-sub").inner_text(),
            f"atlas unit count missing: {page.locator('.stage__year-sub').inner_text()!r}")
    path_count = page.locator(".map__units path.unit").count()
    r.check(path_count > 10, f"atlas 1949 province paths too few: {path_count}")
    r.check(page.locator(".rail__title").inner_text().strip() == "年度地图", "atlas rail title unexpected")
    r.check(page.locator('.seg__btn', has_text="省级").get_attribute("aria-pressed") == "true",
            "atlas default level is not 省级")
    rail_export = page.locator(".rail__utils .re-trigger")
    r.check(rail_export.count() == 1 and normalize_ws(rail_export.inner_text()) == "导出当前范围",
            f"atlas rail export trigger unexpected: {rail_export.inner_text() if rail_export.count() else ''!r}")
    compare_href = page.locator(".rail__link").get_attribute("href") or ""
    r.check("/compare/" in compare_href and "year=1949" in compare_href,
            f"atlas compare link unexpected: {compare_href!r}")

    r.step("检查 atlas 布局（无横向溢出/控件重叠/页头遮挡）与数据说明（无岛屿修订标识）")
    assert_layout(r, page, "atlas desktop")
    capture(r, page, "desktop/atlas-1949.png")
    notes = page.locator(".rail__notes details")
    r.check(notes.count() == 1, "atlas data notes disclosure missing")
    if notes.get_attribute("open") is None:
        notes.locator("summary").click()
    r.check(notes.get_attribute("open") is not None, "atlas notes did not open")
    notes_text = page.locator(".rail__notes-body").inner_text()
    r.check("参考数据" in notes_text and "边界声明" in notes_text and "非官方研究边界" in notes_text,
            f"atlas 1949 notes content unexpected: {notes_text[:240]!r}")
    assert_no_island_markers(r, notes_text, "atlas notes")
    assert_no_island_markers(r, page.locator("body").inner_text(), "atlas page")
    assert_no_island_markers(r, page.content(), "atlas page HTML")

    r.step("在 atlas 检索框输入“山东”并点击结果，确认详情抽屉、URL featureId 与“下载”所选区划弹窗")
    page.locator("#atlas-search").fill("山东")
    page.wait_for_selector(".search__item", timeout=10000)
    first_result = page.locator(".search__item").first
    name_text = first_result.locator(".search__name").inner_text()
    r.check(first_result.locator(".search__name").inner_text().strip() == "山东省",
            f"atlas search result name unexpected: {first_result.locator('.search__name').inner_text()!r}")
    r.check("370000" in first_result.locator(".search__meta").inner_text(),
            f"atlas search result meta unexpected: {first_result.locator('.search__meta').inner_text()!r}")
    first_result.click()
    page.wait_for_selector(".detail", timeout=10000)
    detail = page.locator(".detail")
    detail_name = normalize_ws(detail.locator(".detail__title h2").inner_text())
    r.check("山东" in detail_name, f"detail feature unexpected: {detail_name!r}")
    detail_code = normalize_ws(detail.locator(".detail__sub code").inner_text())
    r.check(detail_code == "370000", f"detail feature code unexpected: {detail_code!r}")
    detail_params = parse_qs(urlsplit(page.url).query)
    r.check(
        bool(detail_params.get("featureId"))
        and detail_params.get("year") == ["1949"]
        and detail_params.get("level") == ["province"],
        f"atlas URL after selection unexpected: {page.url}",
    )
    assert_no_yearly_download_links(r, detail, "atlas selected detail")
    detail_text = detail.inner_text()
    r.check("下载数据" not in detail_text and "下载全年" not in detail_text,
            f"atlas detail still shows yearly-download copy: {detail_text[:240]!r}")
    edit_link = detail.locator('.detail__actions a[href^="/edit/"]')
    r.check(edit_link.count() == 1 and "协作修订" in edit_link.inner_text(),
            f"atlas detail edit link unexpected: {edit_link.count()}")
    selected_trigger = detail.locator(".detail__export .re-trigger")
    r.check(selected_trigger.count() == 1 and normalize_ws(selected_trigger.inner_text()) == "下载",
            f"atlas detail download trigger unexpected: {selected_trigger.inner_text() if selected_trigger.count() else ''!r}")
    selected_trigger.click()
    page.wait_for_selector(".re-dialog", timeout=8000)
    atlas_dialog = page.locator(".re-dialog")
    assert_selected_download_dialog(
        r,
        page,
        atlas_dialog,
        year=1949,
        level_label="省级",
        name=detail_name,
        code=detail_code,
        label="atlas selected download",
    )
    page.locator(".re-dialog .re-close").click()
    page.wait_for_selector(".re-dialog", state="detached", timeout=8000)
    r.check(page.locator(".detail").is_visible(), "atlas detail closed unexpectedly after download dialog")
    page.locator(".detail__close").click()
    page.wait_for_selector(".detail", state="detached", timeout=8000)
    assert_no_island_markers(r, page.locator("body").inner_text(), "atlas after selection")
    assert_clean(r, log, label="atlas")


def scenario_atlas_years(page, r: ScenarioResult, log: PageLog, ctx):
    base = ctx_base(ctx)
    r.step("核对 /api/years 返回完整 78 年（1949–2026）")
    status, data = self_site().request("GET", "/api/years")
    r.check(status == 200 and isinstance(data, dict), f"/api/years status {status}")
    years = data.get("years")
    r.check(isinstance(years, list) and [int(y) for y in years] == list(range(1949, 2027)),
            f"/api/years unexpected: {years!r}")
    status, catalog_2026 = self_site().request("GET", "/api/catalog?year=2026")
    r.check(status == 200 and isinstance(catalog_2026, dict), f"/api/catalog?year=2026 status {status}")
    r.check("revision" not in catalog_2026,
            f"/api/catalog?year=2026 must not expose revision: {list(catalog_2026)[:8]}")
    assert_no_island_fields(r, catalog_2026, "/api/catalog?year=2026")
    r.step("打开 /atlas/?year=1949，检查时间轴 range 覆盖 78 个年份")
    goto(page, base, "/atlas/?year=1949")
    wait_for_app(page)
    page.wait_for_selector(".atlas", timeout=15000)
    wait_atlas_loaded(page, 1949)
    slider = page.locator("input.timeline__range")
    r.check(slider.get_attribute("min") == "0" and slider.get_attribute("max") == "77"
            and slider.get_attribute("step") == "1",
            f"timeline range attrs unexpected: min={slider.get_attribute('min')} max={slider.get_attribute('max')} step={slider.get_attribute('step')}")
    r.check(slider.get_attribute("aria-valuetext") == "1949 年",
            f"timeline aria-valuetext unexpected: {slider.get_attribute('aria-valuetext')!r}")
    slider.focus()
    r.step("真实按 End 跳到 2026 年，再按 Home 回到 1949 年")
    page.keyboard.press("End")
    wait_atlas_loaded(page, 2026)
    r.check("year=2026" in page.url, f"URL not synced to 2026: {page.url}")
    page.keyboard.press("Home")
    wait_atlas_loaded(page, 1949)
    r.check("year=1949" in page.url, f"URL not synced to 1949: {page.url}")

    fast = getattr(_ARGS[0], "fast_years", False)
    targets = [1959, 1979, 1995, 2000, 2010, 2026] if fast else list(range(1950, 2027))
    r.step(
        "逐年使用键盘 ArrowRight 切换时间轴 "
        + ("抽查年份 " + ",".join(map(str, targets)) if fast else "遍历全部 1949–2026（78 年）")
    )
    current = 1949
    for target in targets:
        while current < target:
            page.keyboard.press("ArrowRight")
            current += 1
        wait_atlas_loaded(page, target, timeout=40000)
        r.check(page.locator(".stage__state--error").count() == 0, f"year {target} shows error state")
        r.check(page.locator(".map__units path.unit").count() > 0, f"year {target} has no map paths")
        r.check(f"year={target}" in page.url, f"year {target} URL not synced: {page.url}")
    r.check(True, f"year switching verified through {len(targets)} target years ending at {targets[-1]}")

    r.step("测试播放/暂停年份切换按钮")
    if page.locator('button[aria-label="播放年份变化"]').count():
        if current >= 2026:
            page.locator('button[aria-label="播放年份变化"]').click()
            page.wait_for_selector('button[aria-label="暂停年份播放"]', timeout=8000)
            page.wait_for_function(
                "() => document.querySelector('.stage__year-num')?.textContent.trim() !== '2026'",
                timeout=10000,
            )
            page.locator('button[aria-label="暂停年份播放"]').click()
            page.wait_for_selector('button[aria-label="播放年份变化"]', timeout=8000)
    assert_clean(r, log, label="atlas 78 years")


def scenario_region_export_download(page, r: ScenarioResult, log: PageLog, ctx):
    base = ctx_base(ctx)
    downloads_dir = self_site().downloads_dir
    r.step("打开 /atlas/?year=1949，等待地图与“导出当前范围”按钮可用")
    goto(page, base, "/atlas/?year=1949")
    wait_for_app(page)
    page.wait_for_selector(".atlas", timeout=15000)
    wait_atlas_loaded(page, 1949)
    page.wait_for_selector(".re-trigger", timeout=15000)
    rail_export = page.locator(".rail__utils .re-trigger")
    r.check(rail_export.count() == 1 and normalize_ws(rail_export.inner_text()) == "导出当前范围",
            f"rail export trigger unexpected: {rail_export.inner_text() if rail_export.count() else ''!r}")
    r.step("真实点击“导出当前范围”，打开导出弹窗")
    rail_export.click()
    page.wait_for_selector(".re-dialog", timeout=8000)
    assert_modal(r, page, ".re-dialog", "region export")
    r.check(normalize_ws(page.locator(".re-dialog #re-title").inner_text()) == "导出当前范围",
            f"region export dialog title unexpected: {page.locator('.re-dialog #re-title').inner_text()!r}")
    context_text = normalize_ws(page.locator(".re-context").inner_text())
    r.check("1949" in context_text and "省级" in context_text and "全国" in context_text,
            f"export dialog context unexpected: {context_text!r}")
    r.check(page.locator('.re-dialog input[name="re-scope"][value="selected"]').is_disabled(),
            "selected-scope export radio should be disabled before choosing a region")
    annual_link = page.locator(".re-dialog .re-link")
    r.check(
        annual_link.count() == 1
        and normalize_ws(annual_link.inner_text()) == "下载 1949 年 GeoPackage"
        and annual_link.get_attribute("href") == "/api/download?year=1949",
        f"region export yearly link unexpected: count={annual_link.count()} text={annual_link.inner_text() if annual_link.count() else ''!r}",
    )

    r.step("选择 GeoJSON 并点击“下载展示数据”，等待浏览器实际下载并校验文件")
    with page.expect_download(timeout=60000) as dl_info:
        page.locator(".re-primary").click()
    download = dl_info.value
    suggested = download.suggested_filename
    expected_geojson = "CTAmap_1949_province_all_region.geojson"
    r.check(suggested == expected_geojson, f"unexpected export filename: {suggested!r}")
    dest = downloads_dir / suggested
    download.save_as(str(dest))
    r.check(dest.is_file() and dest.stat().st_size > 0, f"downloaded file missing/empty: {dest}")
    raw_geojson = dest.read_text(encoding="utf-8")
    payload = json.loads(raw_geojson)
    r.check(payload.get("type") == "FeatureCollection" and len(payload.get("features", [])) > 0,
            f"exported geojson invalid: keys={list(payload)[:5]}")
    r.check(all(feature.get("type") == "Feature" for feature in payload.get("features", [])),
            "exported GeoJSON contains non-Feature entries")
    r.check(
        set(payload["features"][0].get("properties", {}).keys())
        == {"featureId", "code", "name", "level", "provinceCode", "provinceName", "year", "kind"},
        f"exported GeoJSON properties unexpected: {sorted(payload['features'][0].get('properties', {}).keys())}",
    )
    assert_no_island_fields(r, payload, "region export GeoJSON")
    assert_no_island_markers(r, raw_geojson, "region export GeoJSON raw")
    page.wait_for_function(
        "() => (document.querySelector('.re-status')?.textContent || '').includes('已生成')",
        timeout=15000,
    )
    r.step("切到 CSV 再次导出，确认浏览器下载与内容有效")
    page.locator('.re-dialog input[type="radio"][value="csv"]').check()
    with page.expect_download(timeout=60000) as dl_info2:
        page.locator(".re-primary").click()
    download2 = dl_info2.value
    suggested2 = download2.suggested_filename
    expected_csv = "CTAmap_1949_province_all_region.csv"
    r.check(suggested2 == expected_csv, f"unexpected CSV export filename: {suggested2!r}")
    dest2 = downloads_dir / suggested2
    download2.save_as(str(dest2))
    csv_text = dest2.read_text(encoding="utf-8-sig")
    csv_lines = csv_text.splitlines()
    expected_header = '"featureId","code","name","level","provinceCode","provinceName","year","kind"'
    r.check(csv_lines[0] == expected_header, f"exported CSV header unexpected: {csv_lines[0]!r}")
    r.check(len(csv_lines) == len(payload["features"]) + 1,
            f"exported CSV rows unexpected: {len(csv_lines)} vs features {len(payload['features'])}")
    assert_no_island_markers(r, csv_text, "region export CSV")
    r.step("真实点击关闭按钮关闭导出弹窗")
    page.locator(".re-close").click()
    page.wait_for_selector(".re-dialog", state="detached", timeout=8000)

    r.step("选中山东后确认详情“下载”打开“下载所选区划”弹窗并真实下载单个区划")
    page.locator("#atlas-search").fill("山东")
    page.wait_for_selector(".search__item", timeout=10000)
    page.locator(".search__item").first.click()
    page.wait_for_selector(".detail", timeout=10000)
    detail = page.locator(".detail")
    selected_name = normalize_ws(detail.locator(".detail__title h2").inner_text())
    selected_code = normalize_ws(detail.locator(".detail__sub code").inner_text())
    selected_params = parse_qs(urlsplit(page.url).query)
    r.check(selected_name == "山东省" and selected_code == "370000",
            f"selected feature unexpected: {selected_name!r}/{selected_code!r}")
    r.check(bool(selected_params.get("featureId")),
            f"atlas URL missing featureId after selecting region: {page.url}")
    assert_no_yearly_download_links(r, detail, "atlas selected detail")
    selected_trigger = detail.locator(".detail__export .re-trigger")
    r.check(selected_trigger.count() == 1 and normalize_ws(selected_trigger.inner_text()) == "下载",
            f"selected download trigger unexpected: {selected_trigger.inner_text() if selected_trigger.count() else ''!r}")
    selected_trigger.click()
    page.wait_for_selector(".re-dialog", timeout=8000)
    selected_dialog = page.locator(".re-dialog")
    assert_selected_download_dialog(
        r,
        page,
        selected_dialog,
        year=1949,
        level_label="省级",
        name=selected_name,
        code=selected_code,
        label="selected region download",
    )
    expected_selected = f"CTAmap_{selected_name}_1949_{selected_code}.geojson"
    with page.expect_download(timeout=60000) as dl_info3:
        selected_dialog.locator('.re-format-btn[data-format="geojson"]').click()
    download3 = dl_info3.value
    r.check(download3.suggested_filename == expected_selected,
            f"selected download filename unexpected: {download3.suggested_filename!r}")
    dest3 = downloads_dir / download3.suggested_filename
    download3.save_as(str(dest3))
    r.check(dest3.is_file() and dest3.stat().st_size > 0,
            f"selected download missing/empty: {dest3}")
    raw_selected = dest3.read_text(encoding="utf-8")
    selected_payload = json.loads(raw_selected)
    features = selected_payload.get("features", [])
    r.check(selected_payload.get("type") == "FeatureCollection" and len(features) == 1,
            f"selected download must contain exactly one feature: {len(features) if isinstance(features, list) else features!r}")
    props = features[0].get("properties", {})
    r.check(
        props.get("name") == selected_name
        and str(props.get("code")) == selected_code
        and str(props.get("featureId")) == selected_params.get("featureId", [""])[0]
        and props.get("year") == 1949
        and props.get("level") == "province"
        and str(props.get("provinceCode")) == "370000",
        f"selected feature identity unexpected: {props}",
    )
    r.check(features[0].get("geometry", {}).get("type") in ("Polygon", "MultiPolygon"),
            "selected download geometry unexpected")
    assert_no_island_fields(r, selected_payload, "selected region GeoJSON")
    assert_no_island_markers(r, raw_selected, "selected region GeoJSON raw")
    page.wait_for_function(
        """(name) => (document.querySelector('.re-status')?.textContent || '').includes(`已生成 CTAmap_${name}_1949_370000.geojson`)""",
        arg=selected_name,
        timeout=15000,
    )
    selected_dialog.locator(".re-close").click()
    page.wait_for_selector(".re-dialog", state="detached", timeout=8000)
    r.check(detail.is_visible(), "atlas detail should remain after selected download dialog closes")
    assert_no_island_markers(r, page.locator("body").inner_text(), "region export page")
    assert_clean(r, log, label="region export")


def scenario_edit_proposal(page, r: ScenarioResult, log: PageLog, ctx):
    base = ctx_base(ctx)
    runid = datetime.now().strftime("%H%M%S")
    new_name = f"E2E临时名称{runid}"
    new_note = f"E2E临时备注{runid}"
    r.step("打开地图编辑，点击属性编辑并等待目录与要素列表")
    resp = goto(page, base, "/edit/?year=2018&level=prefecture&province=370000")
    r.check(resp is not None and resp.status == 200, f"edit status {resp.status if resp else None}")
    wait_for_app(page)
    open_attribute_editor(page, r)
    params = parse_qs(urlsplit(page.url).query)
    r.check(params.get("year") == ["2018"] and params.get("level") == ["prefecture"]
            and params.get("province") == ["370000"] and params.get("mode") == ["attributes"],
            f"attribute editor scope unexpected: {page.url}")
    page.wait_for_function(
        """() => document.querySelector('#editor-year')?.value === '2018'
                 && document.querySelectorAll('.feature-item').length > 0""",
        timeout=30000,
    )
    r.step("在“查找要素”中输入“莱芜”并真实点击莱芜市")
    page.locator("#editor-search").fill("莱芜")
    page.wait_for_function(
        "() => [...document.querySelectorAll('.feature-item')].some(b => (b.innerText || '').includes('莱芜'))",
        timeout=10000,
    )
    page.locator(".feature-item", has_text="莱芜").first.click()
    page.wait_for_selector(".feature-head__name", timeout=10000)
    head_name = page.locator(".feature-head__name").inner_text()
    r.check("莱芜" in head_name, f"selected feature unexpected: {head_name!r}")
    r.check(normalize_ws(page.locator(".editor-hero h1").inner_text()) == "协作修订台",
            f"editor h1 unexpected: {page.locator('.editor-hero h1').inner_text()!r}")
    r.check(normalize_ws(page.locator(".editor-hero .lede").inner_text()) == "选择地区 → 修改内容 → 填写依据并提交审核。 审核前不影响正式数据。",
            f"editor lede unexpected: {page.locator('.editor-hero .lede').inner_text()!r}")
    r.check(
        [normalize_ws(t) for t in page.locator(".field-tab").all_inner_texts()]
        == ["名称", "代码", "备注", "边界几何"],
        f"editor field tabs unexpected: {[t.strip() for t in page.locator('.field-tab').all_inner_texts()]}",
    )
    tags_text = normalize_ws(page.locator(".feature-head__tags").inner_text())
    r.check("地级" in tags_text and "2018" in tags_text,
            f"editor selected tags unexpected: {tags_text!r}")
    r.check(normalize_ws(page.locator(".btn--submit").inner_text()) == "提交审核",
            f"editor submit button text unexpected: {page.locator('.btn--submit').inner_text()!r}")
    feature_id = parse_qs(urlsplit(page.url).query).get("featureId", [""])[0]
    if not feature_id:
        page.wait_for_function("() => new URL(location.href).searchParams.get('featureId')", timeout=5000)
        feature_id = parse_qs(urlsplit(page.url).query).get("featureId", [""])[0]
    r.check(bool(feature_id), f"edit URL missing featureId after selection: {page.url}")
    assert_no_island_markers(r, page.locator(".editor-page").inner_text(), "editor page")
    assert_no_island_markers(r, page.content(), "editor page HTML")

    assert_layout(r, page, "edit desktop")
    capture(r, page, "desktop/edit.png", full_page=True)

    r.step("填写名称修订（新值/来源/理由）并点击提交审核")
    page.locator("#editor-new-name").fill(new_name)
    page.locator("#editor-source").fill(TEST_SOURCE)
    page.locator("#editor-reason").fill(TEST_REASON)
    page.locator(".btn--submit").click()
    page.wait_for_selector(".form-alert--success", timeout=15000)
    success_text = page.locator(".form-alert--success").inner_text()
    match = re.search(r"#(\d+)", success_text)
    r.check(match is not None, f"submit success lacks proposal id: {success_text[:120]!r}")
    proposal_name_id = int(match.group(1))
    r.check(
        normalize_ws(success_text).startswith(f"已提交修订提案 #{proposal_name_id} · 待复核"),
        f"submit success status unexpected: {success_text[:120]!r}",
    )

    r.step("调用只读接口核对临时库中的待审议提案")
    status, data = self_site().request("GET", f"/api/proposals?year=2018&featureId={feature_id}")
    r.check(status == 200 and isinstance(data, dict), f"/api/proposals status {status}")
    rows = [p for p in data.get("proposals", []) if p.get("id") == proposal_name_id]
    r.check(len(rows) == 1, f"created name proposal missing from API: ids={[p.get('id') for p in data.get('proposals', [])]}")
    row = rows[0]
    r.check(row.get("status") == "pending" and row.get("field") == "name" and row.get("newValue") == new_name,
            f"created name proposal fields unexpected: {row}")
    page.wait_for_function(
        """(name) => [...document.querySelectorAll('.history-item')].some(el => (el.innerText || '').includes(name))""",
        arg=new_name,
        timeout=10000,
    )
    hist_text = page.locator("section.history").inner_text()
    r.check("待复核" in hist_text, "history does not show 待复核 for pending proposal")
    r.check(normalize_ws(page.locator("section.history h2").inner_text()) == "本要素修订历史",
            f"history heading unexpected: {page.locator('section.history h2').inner_text()!r}")
    r.check(page.locator("section.history .history-item").count() == 1,
            f"history should show exactly one pending proposal: {page.locator('section.history .history-item').count()}")
    r.check(page.locator("section.history .status-badge").first.inner_text().strip() == "待复核",
            f"history status badge unexpected: {page.locator('section.history .status-badge').first.inner_text()!r}")

    r.step("刷新页面（URL 保留 featureId），确认名称提案仍显示")
    reloaded = page.reload(wait_until="domcontentloaded")
    r.check(reloaded is not None and reloaded.status == 200, "edit reload failed")
    wait_for_app(page)
    page.wait_for_selector(".editor-page", timeout=15000)
    page.wait_for_function(
        """(name) => document.querySelector('.feature-head__name')
                 && [...document.querySelectorAll('.history-item')].some(el => (el.innerText || '').includes(name))""",
        arg=new_name,
        timeout=30000,
    )
    r.check("莱芜" in page.locator(".feature-head__name").inner_text(),
            "feature selection not restored after refresh")
    refreshed_params = parse_qs(urlsplit(page.url).query)
    r.check(refreshed_params.get("mode") == ["attributes"]
            and refreshed_params.get("featureId") == [feature_id],
            f"attribute mode or feature selection lost after refresh: {page.url}")

    r.step("切到“备注”字段，提交第二条修订提案，再刷新确认两条均保留")
    page.locator(".field-tab", has_text="备注").first.click()
    page.wait_for_selector("#editor-new-note", timeout=8000)
    page.locator("#editor-new-note").fill(new_note)
    page.locator("#editor-source").fill(TEST_SOURCE)
    page.locator("#editor-reason").fill(TEST_REASON)
    page.locator(".btn--submit").click()
    page.wait_for_selector(".form-alert--success", timeout=15000)
    success2 = page.locator(".form-alert--success").inner_text()
    match2 = re.search(r"#(\d+)", success2)
    r.check(match2 is not None, f"second submit success lacks proposal id: {success2[:120]!r}")
    proposal_note_id = int(match2.group(1))
    r.check(proposal_note_id != proposal_name_id, "second proposal reused same id")
    r.check(
        normalize_ws(success2).startswith(f"已提交修订提案 #{proposal_note_id} · 待复核"),
        f"second submit success status unexpected: {success2[:120]!r}",
    )
    status, data = self_site().request("GET", f"/api/proposals?year=2018&featureId={feature_id}")
    all_rows = data.get("proposals", []) if isinstance(data, dict) else []
    ids = {p.get("id") for p in all_rows}
    r.check(proposal_name_id in ids and proposal_note_id in ids, f"proposals not persisted in temp DB: {sorted(ids)}")
    page.wait_for_function(
        """(note) => [...document.querySelectorAll('.history-item')].some(el => (el.innerText || '').includes(note))""",
        arg=new_note,
        timeout=10000,
    )
    page.reload(wait_until="domcontentloaded")
    wait_for_app(page)
    page.wait_for_selector(".editor-page", timeout=15000)
    page.wait_for_function(
        """([name, note]) => {
          const text = [...document.querySelectorAll('.history-item')].map(el => el.innerText || '').join('\\n');
          return text.includes(name) && text.includes(note);
        }""",
        arg=[new_name, new_note],
        timeout=30000,
    )
    r.check(True, "both proposals persisted after second refresh")
    r.check(page.locator("section.history .history-item").count() == 2,
            f"history should show both test proposals: {page.locator('section.history .history-item').count()}")
    r.check(
        all(badge.strip() == "待复核" for badge in page.locator("section.history .status-badge").all_inner_texts()),
        f"history statuses unexpected: {page.locator('section.history .status-badge').all_inner_texts()}",
    )
    assert_no_island_markers(r, page.locator(".editor-page").inner_text(), "editor after proposals")
    assert_no_island_markers(r, page.content(), "editor HTML after proposals")

    _SHARED["edit"] = {
        "proposal_ids": [proposal_name_id, proposal_note_id],
        "new_name": new_name,
        "new_note": new_note,
        "feature_id": feature_id,
        "runid": runid,
    }
    assert_clean(r, log, label="edit")


def _seed_proposal_via_api(runid):
    """Fallback seed only when the edit scenario did not produce proposals."""
    site = self_site()
    status, data = site.request("GET", "/api/features?year=2018&level=prefecture&province=370000")
    if status != 200 or not isinstance(data, dict) or not data.get("features"):
        raise AssertionError(f"cannot seed proposal: /api/features status={status}")
    feature = data["features"][0]
    props = feature.get("properties", {})
    new_name = f"E2E兜底名称{runid}"
    payload = {
        "year": 2018,
        "level": "prefecture",
        "province": str(props.get("provinceCode") or "370000"),
        "featureId": str(props.get("featureId")),
        "field": "name",
        "newValue": new_name,
        "reason": TEST_REASON,
        "source": TEST_SOURCE,
    }
    status, body = site.request("POST", "/api/proposals", json_body=payload)
    if status != 201:
        raise AssertionError(f"fallback proposal seed failed: {status} {body}")
    pid = body["proposal"]["id"]
    return {
        "proposal_ids": [pid],
        "new_name": new_name,
        "new_note": None,
        "feature_id": payload["featureId"],
        "runid": runid,
    }


def wait_review_logged_in(page, timeout=20000):
    page.wait_for_function(
        """() => {
          const apply = document.querySelector('.auth-apply');
          const controls = document.querySelector('.auth-controls');
          return Boolean(apply && controls
            && !apply.disabled
            && !(apply.innerText || '').includes('登录中')
            && (controls.innerText || '').includes('已登录'));
        }""",
        timeout=timeout,
    )


def wait_review_login_gate(page, timeout=15000):
    page.wait_for_function(
        """() => {
          const bar = document.querySelector('.auth-bar');
          const input = document.querySelector('input[aria-label="审阅口令"]');
          const controls = document.querySelector('.auth-controls');
          return Boolean(
            bar && (bar.innerText || '').includes('审核登录')
            && (bar.innerText || '').includes('输入审核密码')
            && input && input.type === 'password' && input.value === ''
            && controls && !(controls.innerText || '').includes('已登录')
          );
        }""",
        timeout=timeout,
    )


def scenario_review_flow(page, r: ScenarioResult, log: PageLog, ctx):
    base = ctx_base(ctx)
    site = self_site()
    token = site.review_token
    r.step("准备提案数据（来自 edit 场景；缺失时仅在隔离临时库通过 API 兜底创建）")
    state = _SHARED.get("edit")
    if not state:
        state = _seed_proposal_via_api(datetime.now().strftime("%H%M%S"))
        _SHARED["edit"] = state
    ids = list(state["proposal_ids"])
    new_name = state["new_name"]
    new_note = state.get("new_note")
    runid = state["runid"]

    r.step("API 鉴权检查：无口令 GET pending=401，无口令 POST=401，错误口令=401，accepted 免口令=200")
    st, _ = site.request("GET", "/api/reviews?status=pending")
    r.check(st == 401, f"GET pending without token expected 401, got {st}")
    st, _ = site.request("GET", "/api/reviews?status=accepted")
    r.check(st == 200, f"GET accepted without token expected 200, got {st}")
    st, _ = site.request("POST", "/api/reviews", json_body={"id": ids[0], "decision": "accept", "reason": "x"})
    r.check(st == 401, f"POST without token expected 401, got {st}")
    wrong_token = secrets.token_urlsafe(32)
    while wrong_token == token:
        wrong_token = secrets.token_urlsafe(32)
    st, _ = site.request("GET", "/api/reviews?status=pending", token=wrong_token)
    r.check(st == 401, f"GET pending with wrong token expected 401, got {st}")
    st, data = site.request("GET", "/api/reviews?status=pending", token=token)
    r.check(st == 200 and isinstance(data, dict), f"GET pending with token expected 200, got {st}")
    pending_ids = {p.get("id") for p in data.get("proposals", [])}
    r.check(set(ids) <= pending_ids, f"pending list missing created proposals: need={ids} got={sorted(pending_ids)[:10]}")

    r.step("打开 /review/：确认未登录时显示审核登录且不泄露提案数据")
    resp = goto(page, base, "/review/")
    r.check(resp is not None and resp.status == 200, f"review status {resp.status if resp else None}")
    wait_for_app(page)
    page.wait_for_selector(".review-page", timeout=15000)
    page.wait_for_selector('input[aria-label="审阅口令"]', timeout=15000)
    wait_review_login_gate(page, timeout=15000)
    # Initial unauthenticated load intentionally receives 401; clear expected noise.
    log.bad_responses.clear()
    log.console_errors.clear()
    log.failed_requests.clear()
    r.check(page.locator('input[aria-label="审阅口令"]').get_attribute("type") == "password",
            "review token input should be password by default")
    assert_layout(r, page, "review desktop (locked)")

    r.step("在页面口令框填入隔离测试口令（不记录、不截图明文）并点击“登录”")
    page.locator('input[aria-label="审阅口令"]').fill(token)
    page.locator(".auth-apply").click()
    wait_review_logged_in(page)
    page.wait_for_function(
        "(count) => document.querySelectorAll('.proposal-item').length >= count",
        arg=len(ids),
        timeout=20000,
    )
    r.check(page.locator(".proposal-item").count() >= len(ids),
            f"pending list too small: {page.locator('.proposal-item').count()}")
    r.step("用关键词筛选（featureId）定位测试提案并选中名称提案")
    page.locator('input[aria-label="关键词筛选"]').fill(state["feature_id"])
    page.wait_for_function(
        """(needle) => [...document.querySelectorAll('.proposal-item')].some(el => (el.innerText || '').includes(needle))""",
        arg=new_name,
        timeout=10000,
    )
    item_name = page.locator(".proposal-item", has_text=new_name).first
    item_name.click()
    page.wait_for_selector(".detail-card", timeout=10000)
    r.check(new_name in page.locator(".detail-card").inner_text(),
            "selected proposal detail does not show the test name")

    r.step("填写审阅理由并点击“采纳建议”，确认 UI 与 API 状态变为 accepted")
    page.locator("#review-reason").fill("E2E临时测试采纳理由")
    page.locator(".action-section button", has_text="采纳建议").click()
    page.wait_for_function(
        """() => (document.body.innerText || '').includes('已采纳该建议') ||
                  [...document.querySelectorAll('.detail-card .pill')].some(el => (el.innerText || '').includes('已采纳'))""",
        timeout=20000,
    )
    st, acc = site.request("GET", "/api/reviews?status=accepted", token=token)
    r.check(st == 200 and ids[0] in {p.get("id") for p in acc.get("proposals", [])},
            f"accept not reflected in accepted list: status={st}")
    st, pub = site.request("GET", "/api/reviews?status=accepted")
    r.check(st == 200 and ids[0] in {p.get("id") for p in pub.get("proposals", [])},
            "accepted proposal not readable without token via public accepted list")

    r.step("刷新 /review/：确认登录态清空且不泄露提案，重新登录后切到“已采纳”确认持久化")
    page.reload(wait_until="domcontentloaded")
    wait_for_app(page)
    page.wait_for_selector(".review-page", timeout=15000)
    page.wait_for_selector('input[aria-label="审阅口令"]', timeout=15000)
    wait_review_login_gate(page, timeout=15000)
    log.bad_responses.clear()
    log.console_errors.clear()
    log.failed_requests.clear()
    page.locator('input[aria-label="审阅口令"]').fill(token)
    page.locator(".auth-apply").click()
    wait_review_logged_in(page)
    page.locator('.status-tab', has_text="已采纳").click()
    page.wait_for_function(
        """(needle) => [...document.querySelectorAll('.proposal-item')].some(el => (el.innerText || '').includes(needle))""",
        arg=new_name,
        timeout=15000,
    )
    page.locator(".proposal-item", has_text=new_name).first.click()
    page.wait_for_selector(".detail-card", timeout=10000)
    r.check("已采纳" in page.locator(".detail-card").inner_text(), "accepted status did not persist after refresh")
    r.step("填写撤回理由并点击“撤回采纳 · 恢复待审”，确认 API 状态回到 pending")
    page.locator("#review-reason").fill("E2E临时测试撤回理由")
    page.locator(".action-section button", has_text="撤回采纳").click()
    page.wait_for_function(
        """() => (document.body.innerText || '').includes('已撤回') ||
                  [...document.querySelectorAll('.detail-card .pill')].some(el => (el.innerText || '').includes('待审'))""",
        timeout=20000,
    )
    st, pend = site.request("GET", "/api/reviews?status=pending", token=token)
    r.check(st == 200 and ids[0] in {p.get("id") for p in pend.get("proposals", [])},
            "revert did not restore pending status")

    if new_note and len(ids) > 1:
        r.step("切到“待审”，选中备注提案，填写理由后点击“驳回建议”，确认 rejected")
        page.locator('.status-tab', has_text="待审").click()
        page.locator('input[aria-label="关键词筛选"]').fill(state["feature_id"])
        page.wait_for_function(
            """(needle) => [...document.querySelectorAll('.proposal-item')].some(el => (el.innerText || '').includes(needle))""",
            arg=new_note,
            timeout=15000,
        )
        page.locator(".proposal-item", has_text=new_note).first.click()
        page.wait_for_selector(".detail-card", timeout=10000)
        page.locator("#review-reason").fill("E2E临时测试驳回理由")
        page.locator(".action-section button", has_text="驳回建议").click()
        page.wait_for_function(
            """() => (document.body.innerText || '').includes('已驳回该建议') ||
                      [...document.querySelectorAll('.detail-card .pill')].some(el => (el.innerText || '').includes('已驳回'))""",
            timeout=20000,
        )
        st, rej = site.request("GET", "/api/reviews?status=rejected", token=token)
        r.check(st == 200 and ids[1] in {p.get("id") for p in rej.get("proposals", [])},
                "reject not reflected in rejected list")

        r.step("刷新并重填口令，切到“已驳回”确认持久化，再撤回恢复待审")
        page.reload(wait_until="domcontentloaded")
        wait_for_app(page)
        page.wait_for_selector(".review-page", timeout=15000)
        page.wait_for_selector('input[aria-label="审阅口令"]', timeout=15000)
        log.bad_responses.clear()
        log.console_errors.clear()
        log.failed_requests.clear()
        page.locator('input[aria-label="审阅口令"]').fill(token)
        page.locator(".auth-apply").click()
        wait_review_logged_in(page)
        page.locator('.status-tab', has_text="已驳回").click()
        page.wait_for_function(
            """(needle) => [...document.querySelectorAll('.proposal-item')].some(el => (el.innerText || '').includes(needle))""",
            arg=new_note,
            timeout=15000,
        )
        page.locator(".proposal-item", has_text=new_note).first.click()
        page.wait_for_selector(".detail-card", timeout=10000)
        r.check("已驳回" in page.locator(".detail-card").inner_text(), "rejected status did not persist after refresh")
        page.locator("#review-reason").fill("E2E临时测试撤回驳回理由")
        page.locator(".action-section button", has_text="撤回驳回").click()
        page.wait_for_function(
            """() => [...document.querySelectorAll('.detail-card .pill')].some(el => (el.innerText || '').includes('待审')) ||
                      (document.body.innerText || '').includes('已撤回')""",
            timeout=20000,
        )
        st, pend2 = site.request("GET", "/api/reviews?status=pending", token=token)
        r.check(st == 200 and ids[1] in {p.get("id") for p in pend2.get("proposals", [])},
                "revert rejected proposal did not restore pending status")

    # Ensure screen never retains token after test; UI reload clears it by design.
    redact_before_capture(page)
    assert_clean(r, log, label="review")


# ---------------------------------------------------------------------------
# Scenarios: mobile / narrow
# ---------------------------------------------------------------------------


def _mobile_layout_pass(page, r, base, viewport, routes, screenshots=None):
    for path, wait_sel in routes:
        r.step(f"移动端 {viewport} 打开 {path} 并检查布局")
        page.set_viewport_size(VIEWPORTS[viewport])
        resp = goto(page, base, path)
        r.check(resp is not None and resp.status == 200, f"{path} status {resp.status if resp else None}")
        if wait_sel:
            try:
                page.wait_for_selector(wait_sel, timeout=18000)
            except PlaywrightTimeoutError:
                pass
        try:
            page.wait_for_load_state("networkidle", timeout=6000)
        except PlaywrightTimeoutError:
            pass
        if screenshots and path in screenshots:
            capture(r, page, screenshots[path], full_page=True)
        assert_layout(r, page, f"{path} @{viewport}")


def scenario_mobile_home_atlas_edit(page, r: ScenarioResult, log: PageLog, ctx):
    base = ctx_base(ctx)
    # Home
    _mobile_layout_pass(
        page, r, base, "mobile",
        [("/", ".home")],
        screenshots={"/": "mobile/home.png"},
    )
    page.set_viewport_size(VIEWPORTS["narrow"])
    assert_layout(r, page, "home @narrow")
    page.set_viewport_size(VIEWPORTS["mobile"])
    r.step("移动端首页点击时间轴 1949 并确认年份更新")
    page.locator(".ticks button", has_text="1949").first.click()
    page.wait_for_function(
        "() => document.querySelector('.year-display strong')?.textContent.trim() === '1949'",
        timeout=10000,
    )
    r.step("移动端点击“菜单”展开导航，再点击“地图与变更”确认真实跳转")
    page.locator(".menu-toggle").click()
    page.wait_for_selector(".site-nav.is-open", timeout=8000)
    page.locator(".site-nav.is-open a.nav-link", has_text="地图与变更").click()
    page.wait_for_url("**/atlas/**", timeout=15000)
    r.check(urlsplit(page.url).path == "/atlas/", f"mobile nav to atlas failed: {page.url}")

    # Atlas
    _mobile_layout_pass(
        page, r, base, "mobile",
        [("/atlas/?year=1949", ".atlas")],
        screenshots={"/atlas/?year=1949": "mobile/atlas-1949.png"},
    )
    page.set_viewport_size(VIEWPORTS["narrow"])
    assert_layout(r, page, "atlas @narrow")
    page.set_viewport_size(VIEWPORTS["mobile"])
    if page.locator(".re-trigger").count():
        r.step("移动端打开导出弹窗并检查弹窗在窄屏内可操作")
        page.locator(".re-trigger").first.click()
        page.wait_for_selector(".re-dialog", timeout=8000)
        assert_modal(r, page, ".re-dialog", "mobile region export")
        page.keyboard.press("Escape")

    # Edit: inspect the default map editor, then the attribute form via its UI.
    _mobile_layout_pass(
        page, r, base, "mobile",
        [("/edit/?year=2018", ".topology-editor")],
    )
    r.step("移动端点击属性编辑，检查属性表单布局")
    open_attribute_editor(page, r)
    r.check(parse_qs(urlsplit(page.url).query).get("year") == ["2018"],
            f"mobile attribute editor lost year: {page.url}")
    capture(r, page, "mobile/edit.png", full_page=True)
    assert_layout(r, page, "attribute edit @mobile")
    page.set_viewport_size(VIEWPORTS["narrow"])
    assert_layout(r, page, "edit @narrow")

    # Remaining routes at mobile + narrow without screenshots.  /years/2018/ is
    # dropped when the annual static pages were not built (optional artifact);
    # --strict-artifacts keeps it and fails on the missing page instead.
    years_available = self_site().has_artifact("year_pages")
    mobile_routes = [
        ("/download/?year=1995", ".selection__number"),
        ("/guide/", "article.guide"),
        ("/compare/", ".compare-page"),
        ("/review/", ".review-page"),
    ]
    narrow_routes = [
        ("/download/?year=1995", ".selection__number"),
        ("/guide/", "article.guide"),
        ("/compare/", ".compare-page"),
        ("/review/", ".site-main"),
    ]
    if years_available or self_site().strict_artifacts:
        mobile_routes.append(("/years/2018/", "body"))
        narrow_routes.append(("/years/2018/", "body"))
    else:
        r.step("跳过：移动端 /years/2018/ 布局检查（dist/years/2018/index.html 缺失）")
    _mobile_layout_pass(page, r, base, "mobile", mobile_routes)
    page.set_viewport_size(VIEWPORTS["narrow"])
    for path, wait_sel in narrow_routes:
        r.step(f"窄屏 {path} 布局检查")
        page.set_viewport_size(VIEWPORTS["narrow"])
        goto(page, base, path)
        if wait_sel:
            try:
                page.wait_for_selector(wait_sel, timeout=15000)
            except PlaywrightTimeoutError:
                pass
        assert_layout(r, page, f"{path} @narrow")
    # Locked review pages request both pending queues without a token; only
    # their expected 401 responses are excluded from the network check.
    log.bad_responses = [
        b for b in log.bad_responses
        if not (b.startswith('401 ') and any(
            path in b for path in ('/api/reviews?status=pending', '/api/topology/reviews?status=pending')
        ))
    ]
    log.console_errors = [c for c in log.console_errors if '401' not in c]
    assert_clean(r, log, label="mobile")


def scenario_mobile_dialogs(page, r: ScenarioResult, log: PageLog, ctx):
    base = ctx_base(ctx)
    r.step("移动端 /download/?year=1995 打开批量下载弹窗并检查选择/列表")
    page.set_viewport_size(VIEWPORTS["mobile"])
    goto(page, base, "/download/?year=1995")
    wait_for_app(page)
    page.wait_for_selector(".batch-trigger", timeout=15000)
    page.locator(".batch-trigger").click()
    page.wait_for_selector(".batch-dialog", timeout=10000)
    page.wait_for_function(
        "() => document.querySelectorAll('.batch-year input[type=checkbox]').length === 78",
        timeout=15000,
    )
    page.locator('.batch-year input[type=checkbox][value="1996"]').click()
    page.wait_for_function(
        "() => (document.querySelector('.batch-summary')?.innerText || '').includes('已选 2 年')",
        timeout=8000,
    )
    assert_modal(r, page, ".batch-dialog", "mobile batch download")
    page.keyboard.press("Escape")

    r.step("移动端展开菜单并打开“快速查找”，检查弹窗在窄屏内完整可用")
    page.locator(".menu-toggle").click()
    page.wait_for_selector(".site-nav.is-open", timeout=8000)
    open_quick_search(page)
    assert_modal(r, page, ".quick-search-dialog", "mobile quick search")
    search_in_dialog(page, 2018, "莱芜")
    r.check(page.locator(".quick-search-dialog .results-list li").count() >= 1, "mobile search no results")
    page.keyboard.press("Escape")
    assert_clean(r, log, label="mobile dialogs")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def self_site():
    return _SITE[0]


_SITE = [None]


def build_parser():
    parser = argparse.ArgumentParser(description="CTAmap next site isolated E2E checks")
    parser.add_argument("--base-url", default=None, help="reuse an already isolated loopback server")
    parser.add_argument("--port", type=int, default=None, help="port for the isolated local server")
    parser.add_argument("--dist", type=Path, default=None, help="dist directory to serve (default <root>/dist)")
    parser.add_argument("--keep-temp", action="store_true", help="keep temp run dir (proposal DB/logs)")
    parser.add_argument("--headed", action="store_true", help="run Chromium headed")
    parser.add_argument("--slow-mo", type=int, default=0, help="Playwright slow_mo milliseconds")
    parser.add_argument("--no-sandbox", action="store_true", help="pass --no-sandbox to Chromium if needed")
    parser.add_argument(
        "--fast-years",
        action="store_true",
        help="sample years instead of walking all 78 years with ArrowRight",
    )
    parser.add_argument(
        "--only",
        default="",
        help="comma-separated scenario names to run (default: all)",
    )
    parser.add_argument(
        "--strict-artifacts",
        action="store_true",
        help="treat missing optional dist artifacts (year pages, sitemap, llms, "
             "openapi, overview, home map, changes) as hard failures instead of skips",
    )
    return parser


SCENARIOS = [
    ("home_desktop", scenario_home_desktop),
    ("search_desktop", scenario_search_desktop),
    ("atlas_1949", scenario_atlas_1949),
    ("atlas_years", scenario_atlas_years),
    ("region_export_download", scenario_region_export_download),
    ("download_1995", scenario_download_1995),
    ("edit_proposal", scenario_edit_proposal),
    ("review_flow", scenario_review_flow),
    ("guide_and_years", scenario_guide_and_years),
    ("compare_desktop", scenario_compare_desktop),
    ("mobile_home_atlas_edit", scenario_mobile_home_atlas_edit),
    ("mobile_dialogs", scenario_mobile_dialogs),
]
COMPARE_R2_SCENARIOS = compare_r2_regression.register(sys.modules[__name__])


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.base_url:
        parsed = urlsplit(args.base_url)
        if parsed.scheme != "http" or parsed.hostname not in harness.LOOPBACK_HOSTS:
            raise SystemExit("--base-url must be an http loopback URL")
    args.only = [x.strip() for x in args.only.split(",") if x.strip()]
    _ARGS[0] = args
    compare_r2_selected = compare_r2_regression.selected_scenarios(args)

    token = None
    if args.base_url:
        token = __import__("os").environ.get("CTAMAP_REVIEW_TOKEN", "")
        if not token:
            raise SystemExit(
                "reusing --base-url requires CTAMAP_REVIEW_TOKEN in the environment "
                "(value is never printed)"
            )

    site = IsolatedSite(
        port=args.port,
        dist=args.dist,
        keep_temp=args.keep_temp,
        reuse_base_url=args.base_url,
        review_token=token,
        strict_artifacts=getattr(args, "strict_artifacts", False),
    )
    _SITE[0] = site
    _BASE_URL[0] = site.base_url
    runner = Runner(site, args)
    started = datetime.now(timezone.utc)
    report = {
        "started_at": started.isoformat(),
        "base_url": site.base_url,
        "mode": "reused" if args.base_url else "isolated-local",
        "strict_artifacts": getattr(args, "strict_artifacts", False),
        "results": [],
    }
    exit_code = 0
    try:
        site.start()
        for line in site.logs:
            print(line)
        _BASE_URL[0] = site.base_url
        # Report which dependent artifacts exist so stale/partial dist runs are
        # obvious up-front; missing optional ones downgrade their scenarios to SKIP.
        inventory = site.inventory
        report["dist_inventory"] = inventory
        if inventory["missing_required"]:
            print(f"dist artifacts missing (required): {inventory['missing_required']}")
        if inventory["missing_optional"]:
            print(f"dist artifacts missing (optional -> those scenarios will SKIP): "
                  f"{inventory['missing_optional']}")
            for hint in site.missing_hints():
                if hint.startswith("[optional]"):
                    print(f"    {hint}")
        staleness = site.staleness_warnings()
        report["dist_staleness"] = staleness
        for warning in staleness:
            print(f"WARNING: {warning}")
        if compare_r2_selected:
            compare_r2_regression.preflight(site)
        runner.start()
        for name, fn in SCENARIOS:
            if args.only and name not in args.only:
                continue
            runner.run(name, fn)
        for name, fn in compare_r2_selected:
            runner.run(name, fn)
        failed = [r for r in runner.results if r.status == "fail"]
        skipped = [r for r in runner.results if r.status == "skip"]
        if failed:
            exit_code = 1
        print("\n===== SUMMARY =====")
        for r in runner.results:
            line = f"{r.status.upper():4} {r.name} ({r.duration_ms} ms)"
            if r.status == "fail":
                line += f" -> {r.screenshot}"
            elif r.status == "skip":
                line += f" -> {r.skip_reason}"
            print(line)
        if skipped:
            print(f"{len(skipped)} skipped scenario(s) (missing artifacts); "
                  "see the optional hints above and re-run after the full build.")
        if failed:
            print(f"{len(failed)} failed scenario(s); see failure screenshots and repro steps above.")
    except Exception as exc:  # noqa: BLE001 - top-level environment failure
        exit_code = 2
        traceback.print_exc()
        report["fatal_error"] = site.scrub(f"{type(exc).__name__}: {exc}")
        print(f"FATAL: {report['fatal_error']}")
    finally:
        runner.stop()
        try:
            site.stop()
        except Exception as stop_exc:  # noqa: BLE001
            report["stop_error"] = str(stop_exc)
            exit_code = exit_code or 2
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        report["exit_code"] = exit_code
        report["results"] = [scrub_obj(r.to_dict(), site.review_token) for r in runner.results]
        report["screenshots_dir"] = str(harness.SCREENSHOT_ROOT)
        if site.temp_dir and site.temp_dir.exists():
            report["temp_dir"] = str(site.temp_dir)
        harness.REPORT_ROOT.mkdir(parents=True, exist_ok=True)
        report_path = harness.REPORT_ROOT / "e2e_report.json"
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"report: {report_path.resolve()}")
        print(f"screenshots: {harness.SCREENSHOT_ROOT.resolve()}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
