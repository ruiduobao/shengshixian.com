#!/usr/bin/env python3
"""Local-only browser regression for the CTAmap map interaction flows.

Covers, against a running local preview (default http://127.0.0.1:8912):
  * /atlas/ rapid year switching on the timeline
  * /atlas/ switching administrative levels and selecting a province
  * /atlas/ searching the current layer by name and by code
  * /compare/ clicking both map layers, then following the /edit/ link and
    verifying that year, province, level, code and featureId survive

Safety:
  * every request outside the loopback origin is aborted (never sent);
  * non-GET requests are aborted as well, so no form/API write can happen;
  * nothing is filled or submitted on /edit/; only read-only inspection is done;
  * no files are written (no screenshots, no reports).

Run: python -B qa/map_interactions.py [--base-url http://127.0.0.1:8912] [--headed]
Exit codes: 0 all checks pass, 1 a check failed, 2 prerequisites unavailable.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
YEAR_MIN, YEAR_MAX = 1949, 2026
ISLAND_MARKERS = ("内伶仃", "伶仃", "neilingding", "归属修正", "岛屿修正")
SELECTED_FORMATS = [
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


class CheckFailure(AssertionError):
    pass


@dataclass
class Case:
    name: str
    checks: list = field(default_factory=list)
    error: str | None = None
    started: float = field(default_factory=time.monotonic)
    page_errors: list = field(default_factory=list)
    console_errors: list = field(default_factory=list)
    bad_responses: list = field(default_factory=list)
    request_failures: list = field(default_factory=list)

    def check(self, ok: bool, message: str, *, fatal: bool = True) -> bool:
        self.checks.append({"ok": bool(ok), "message": message})
        if not ok and fatal:
            raise CheckFailure(message)
        return bool(ok)

    @property
    def ok(self) -> bool:
        return (
            self.error is None
            and all(check["ok"] for check in self.checks)
            and not self.page_errors
            and not self.console_errors
            and not self.bad_responses
            and not self.request_failures
        )


@dataclass
class Run:
    cases: list = field(default_factory=list)
    blocked_external: list = field(default_factory=list)
    blocked_mutations: list = field(default_factory=list)
    requests: list = field(default_factory=list)


def path_of(url: str) -> str:
    return urlsplit(url).path


def query_of(url: str) -> dict:
    return {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}


def year_index(year: int) -> int:
    return int(year) - YEAR_MIN


def atlas_state(page) -> dict:
    return page.evaluate(
        """() => {
          const text = (sel) => (document.querySelector(sel)?.textContent || '').trim();
          return {
            year: text('.stage__year-num'),
            unit: text('.stage__year-unit'),
            sub: text('.stage__year-sub'),
            units: document.querySelectorAll('svg.map__svg path.unit').length,
            selected: document.querySelectorAll('svg.map__svg path.unit.is-selected').length,
            state: text('.stage__state'),
            loading: !!document.querySelector('.stage__loading') || text('.stage__year-sub').includes('加载中'),
            url: location.href
          };
        }"""
    )


def wait_atlas_ready(page, year: int | None = None, level: str | None = None, timeout: int = 30000):
    page.wait_for_function(
        """([year, level]) => {
          const text = (sel) => (document.querySelector(sel)?.textContent || '').trim();
          const yearText = text('.stage__year-num');
          const unitText = text('.stage__year-unit');
          const sub = text('.stage__year-sub');
          const units = document.querySelectorAll('svg.map__svg path.unit').length;
          if (!yearText || yearText.includes('—')) return false;
          if (year && yearText !== String(year)) return false;
          if (level && !unitText.includes(level)) return false;
          if (sub.includes('加载中')) return false;
          if (document.querySelector('.stage__loading')) return false;
          return units > 0 || !!document.querySelector('.stage__state');
        }""",
        arg=[str(year) if year else None, level],
        timeout=timeout,
    )


def wait_compare_ready(page, timeout: int = 30000):
    page.wait_for_function(
        """() => {
          const paths = document.querySelectorAll('.map-layer path');
          const status = [...document.querySelectorAll('.map-status')].map((n) => n.textContent || '').join('|');
          const errors = document.querySelector('.error');
          return paths.length > 0 && !status.includes('正在加载') && !errors;
        }""",
        timeout=timeout,
    )


def wait_editor_ready(page, timeout: int = 30000):
    page.wait_for_function(
        """() => {
          if (!document.querySelector('.editor-page')) return false;
          const body = document.querySelector('.editor-page').innerText || '';
          if (body.includes('正在加载要素列表') || body.includes('正在读取年度目录')) return false;
          return !!document.querySelector('.feature-head__name')
            || !!document.querySelector('.notice-banner')
            || !!document.querySelector('.empty-panel');
        }""",
        timeout=timeout,
    )


def slide_year(page, year: int):
    page.evaluate(
        """(value) => {
          const el = document.querySelector('.timeline__range');
          if (!el) throw new Error('timeline range missing');
          el.value = String(value);
          el.dispatchEvent(new Event('input', { bubbles: true }));
          el.dispatchEvent(new Event('change', { bubbles: true }));
        }""",
        year_index(year),
    )


def atlas_unit_count_from_text(sub: str) -> int | None:
    match = re.search(r"(\d+)\s*个单元", sub or "")
    return int(match.group(1)) if match else None


def parse_path_title(title: str) -> tuple[str, str]:
    parts = (title or "").strip().rsplit(" ", 1)
    if len(parts) == 2 and re.fullmatch(r"[0-9A-Za-z_-]+", parts[1]):
        return parts[0].strip(), parts[1]
    return (title or "").strip(), ""


def find_visible_path_point(page, layer_index: int, prefer_text: str = ""):
    return page.evaluate(
        """([layerIndex, preferText]) => {
          const layer = document.querySelectorAll('svg.map-layer')[layerIndex];
          if (!layer) return { error: 'map layer missing' };
          const map = layer.closest('.map');
          const rect = map.getBoundingClientRect();
          const paths = [...layer.querySelectorAll('path')].map((path) => ({
            path,
            title: (path.querySelector('title')?.textContent || '').trim()
          }));
          if (preferText) {
            paths.sort((a, b) => Number(b.title.includes(preferText)) - Number(a.title.includes(preferText)));
          }
          const inVisibleHalf = (x) => layerIndex === 0
            ? x >= rect.left + 2 && x <= rect.left + rect.width * 0.46
            : x >= rect.left + rect.width * 0.54 && x <= rect.right - 2;
          for (const item of paths) {
            const box = item.path.getBoundingClientRect();
            if (box.width < 4 || box.height < 4) continue;
            for (let iy = 1; iy <= 7; iy++) {
              for (let ix = 1; ix <= 7; ix++) {
                const x = box.left + (box.width * ix) / 8;
                const y = box.top + (box.height * iy) / 8;
                if (!inVisibleHalf(x)) continue;
                let hit = null;
                try {
                  const ctm = item.path.getScreenCTM();
                  if (!ctm) continue;
                  const local = new DOMPoint(x, y).matrixTransform(ctm.inverse());
                  if (!item.path.isPointInFill(local)) continue;
                  hit = document.elementFromPoint(x, y);
                } catch (error) {
                  continue;
                }
                if (hit !== item.path) continue;
                return { x, y, title: item.title };
              }
            }
          }
          return {
            error: 'no visible hit-testable path',
            count: paths.length,
            rect: [rect.left, rect.top, rect.width, rect.height]
          };
        }""",
        [layer_index, prefer_text],
    )


def compare_selection(page) -> dict:
    return page.evaluate(
        """() => ({
          name: (document.querySelector('.selected-name strong')?.textContent || '').trim(),
          code: (document.querySelector('.selected-name code')?.textContent || '').trim(),
          crumb: (document.querySelector('.selected-name span')?.textContent || '').trim(),
          editHref: document.querySelector('.actions a[href^="/edit/"]')?.getAttribute('href') || '',
          atlasHref: document.querySelector('.actions a[href^="/atlas/"]')?.getAttribute('href') || '',
          downloadHrefs: [...document.querySelectorAll('.actions a[href]')]
            .map((a) => a.getAttribute('href') || '')
            .filter((href) => href.includes('/download') || href.includes('/api/download')),
          downloadTriggerCount: document.querySelectorAll('.actions .re-trigger').length,
          downloadTriggerText: (document.querySelector('.actions .re-trigger')?.textContent || '').trim()
        })"""
    )


def detail_download_state(page) -> dict:
    return page.evaluate(
        """() => {
          const detail = document.querySelector('.detail');
          const actions = detail ? detail.querySelector('.detail__actions') : null;
          if (!actions) return { hrefs: [], triggerCount: 0, triggerText: '' };
          return {
            hrefs: [...actions.querySelectorAll('a[href]')]
              .map((a) => a.getAttribute('href') || ''),
            triggerCount: actions.querySelectorAll('.detail__export .re-trigger').length,
            triggerText: (actions.querySelector('.detail__export .re-trigger')?.textContent || '').trim()
          };
        }"""
    )


def assert_no_island_markers(case: Case, text: str, label: str):
    hits = island_hits(text)
    case.check(not hits, f"{label} exposes forbidden island/revision markers: {hits}")


def assert_no_yearly_download_links(case: Case, hrefs: list, label: str):
    bad = [href for href in hrefs if "/download" in href or "/api/download" in href]
    case.check(not bad, f"{label} still jumps to yearly download: {bad}")


def selected_download_dialog_state(page) -> dict:
    return page.evaluate(
        """() => {
          const dialog = document.querySelector('.re-dialog');
          if (!dialog) return null;
          const buttons = [...dialog.querySelectorAll('.re-downloads .re-format-btn')];
          return {
            title: (dialog.querySelector('#re-title')?.textContent || '').trim(),
            context: (dialog.querySelector('.re-context')?.textContent || '').trim(),
            labels: buttons.map((button) => (button.textContent || '').trim()),
            formats: buttons.map((button) => button.dataset.format || ''),
            anchors: [...dialog.querySelectorAll('a[href]')].map((a) => a.getAttribute('href') || ''),
            text: dialog.innerText || ''
          };
        }"""
    )


def verify_selected_download_dialog(
    page,
    case: Case,
    trigger_selector: str,
    *,
    year: int,
    level_label: str,
    name: str,
    code: str,
    label: str,
):
    trigger = page.locator(trigger_selector)
    case.check(trigger.count() == 1 and trigger.is_visible(), f"{label}: download trigger is visible")
    case.check(normalize_ws(trigger.inner_text()) == "下载", f"{label}: download trigger text is 下载")
    trigger.click()
    page.wait_for_selector(".re-dialog", timeout=8000)
    if name or code:
        page.wait_for_function(
            """([name, code]) => {
              const text = document.querySelector('.re-dialog .re-context')?.textContent || '';
              return (!name || text.includes(name)) && (!code || text.includes(code));
            }""",
            arg=[name or "", code or ""],
            timeout=12000,
        )
    state = selected_download_dialog_state(page)
    case.check(isinstance(state, dict), f"{label}: selected download dialog opened")
    case.check(state["title"] == "下载所选区划", f"{label}: dialog title is 下载所选区划 (got {state['title']!r})")
    context = normalize_ws(state["context"])
    case.check(
        str(year) in context and level_label in context
        and (not name or name in context) and (not code or code in context),
        f"{label}: dialog context carries year/level/selection (got {context!r})",
    )
    case.check(
        state["labels"] == [text for _, text in SELECTED_FORMATS],
        f"{label}: dialog format labels match ({state['labels']!r})",
    )
    case.check(
        state["formats"] == [key for key, _ in SELECTED_FORMATS],
        f"{label}: dialog format keys match ({state['formats']!r})",
    )
    assert_no_yearly_download_links(case, state["anchors"], f"{label} dialog")
    assert_no_island_markers(case, state["text"], f"{label} dialog")
    page.locator(".re-dialog .re-close").click()
    page.wait_for_selector(".re-dialog", state="detached", timeout=8000)


def click_visible_path(page, layer_index: int, prefer_text: str = "") -> str:
    point = find_visible_path_point(page, layer_index, prefer_text)
    if point.get("error"):
        raise CheckFailure(f"{point}")
    page.mouse.click(point["x"], point["y"])
    page.wait_for_selector(".detail-content", timeout=5000)
    return point.get("title", "")


def wait_for_url_params(page, expected: dict, timeout: int = 10000):
    page.wait_for_function(
        """(expected) => {
          const params = new URLSearchParams(location.search);
          return Object.entries(expected).every(([key, value]) => params.get(key) === value);
        }""",
        arg=expected,
        timeout=timeout,
    )


def scenario_atlas_rapid_year(context, run: Run) -> Case:
    case = Case("atlas-rapid-year")
    page = context.new_page()
    attach(page, case, run)
    try:
        page.goto("/atlas/", wait_until="domcontentloaded")
        wait_atlas_ready(page, YEAR_MAX, "省级")
        state = atlas_state(page)
        case.check(state["unit"].endswith("省级"), f"default atlas level is province ({state['unit']})")
        case.check(state["units"] > 0, f"default atlas map has units ({state['units']})")

        sequence = [1995, 2026, 1979, 2019]
        for year in sequence:
            slide_year(page, year)
            page.wait_for_timeout(280)

        wait_atlas_ready(page, 2019, "省级")
        page.wait_for_timeout(250)
        state = atlas_state(page)
        params = query_of(state["url"])
        case.check(state["year"] == "2019", f"final year is 2019 (got {state['year']})")
        case.check(params.get("year") == "2019", f"URL year=2019 (got {state['url']})")
        case.check(params.get("level") == "province", f"URL level=province (got {state['url']})")
        case.check("province" not in params, f"URL drops province at province level (got {state['url']})")
        case.check(not state["state"], f"no empty/error state after rapid switching (got {state['state']!r})")
        expected = atlas_unit_count_from_text(state["sub"])
        case.check(expected is not None and expected > 0, f"unit count text present ({state['sub']!r})")
        if expected is not None:
            case.check(
                state["units"] == expected,
                f"rendered units match the 2019 count ({state['units']} vs {expected})",
            )
        final_requests = [
            url for url in run.requests if "/api/features" in url and "year=2019" in url and "level=province" in url
        ]
        case.check(bool(final_requests), "a features request for the final 2019/province state was issued")
        assert_no_island_markers(case, page.locator("body").inner_text(), "atlas rapid-year page")
    except CheckFailure as exc:
        case.error = str(exc)
    except Exception as exc:  # noqa: BLE001 - report browser-level failures
        case.error = f"{type(exc).__name__}: {exc}"
    finally:
        page.close()
    return case


def scenario_atlas_levels(context, run: Run) -> Case:
    case = Case("atlas-levels-province")
    page = context.new_page()
    attach(page, case, run)
    try:
        page.goto("/atlas/?year=2019&level=province", wait_until="domcontentloaded")
        wait_atlas_ready(page, 2019, "省级")
        assert_no_island_markers(case, page.locator("body").inner_text(), "atlas levels page")

        # "two layers": the local-revision overlay toggle is present and either
        # toggles cleanly (when accepted revisions exist) or is disabled with an
        # explanatory title (current local DB has no accepted revisions).
        toggle = page.locator(".tool--switch")
        case.check(toggle.count() == 1, "local revision layer toggle is present")
        page.wait_for_function(
            """() => {
              const el = document.querySelector('.tool--switch');
              return !!el && !(el.getAttribute('title') || '').includes('正在加载');
            }""",
            timeout=8000,
        )
        if toggle.is_enabled():
            toggle.click()
            page.wait_for_timeout(200)
            case.check(
                toggle.get_attribute("aria-pressed") == "true"
                and page.locator(".legend__swatch--local").count() >= 1,
                "revision overlay can be switched on",
            )
            toggle.click()
            page.wait_for_timeout(200)
            case.check(toggle.get_attribute("aria-pressed") == "false", "revision overlay can be switched off")
        else:
            title = toggle.get_attribute("title") or ""
            case.check(
                "暂无" in title or "暂不可用" in title or "正在加载" in title,
                f"disabled revision toggle explains why ({title!r})",
            )

        page.locator(".seg__btn", has_text="地级").first.click()
        wait_for_url_params(page, {"year": "2019", "level": "prefecture"})
        wait_atlas_ready(page, 2019, "地级")
        select = page.locator("#atlas-province")
        case.check(select.count() == 1 and select.is_visible(), "province select is visible for prefecture level")
        options = select.locator("option").count()
        case.check(options > 0, f"province select has options ({options})")
        default_province = select.input_value()
        case.check(bool(re.fullmatch(r"\d{6}", default_province)), f"default province code is six digits ({default_province})")

        page.select_option("#atlas-province", "370000")
        wait_for_url_params(page, {"year": "2019", "level": "prefecture", "province": "370000"})
        wait_atlas_ready(page, 2019, "地级")
        page.wait_for_timeout(200)
        state = atlas_state(page)
        params = query_of(state["url"])
        count_text = atlas_unit_count_from_text(state["sub"])
        case.check(params.get("province") == "370000", f"URL province=370000 (got {state['url']})")
        case.check(state["units"] > 0, f"prefecture map has units ({state['units']})")
        if count_text is not None:
            case.check(
                state["units"] == count_text,
                f"prefecture unit count matches text ({state['units']} vs {count_text})",
            )

        page.locator(".seg__btn", has_text="县级").first.click()
        wait_for_url_params(page, {"year": "2019", "level": "county", "province": "370000"})
        wait_atlas_ready(page, 2019, "县级")
        page.wait_for_timeout(200)
        county_state = atlas_state(page)
        case.check(county_state["units"] > 0, f"county map has units ({county_state['units']})")
        case.check(
            page.locator("#atlas-province").input_value() == "370000",
            "province stays 370000 when switching to county level",
        )

        page.locator(".seg__btn", has_text="省级").first.click()
        wait_atlas_ready(page, 2019, "省级")
        wait_for_url_params(page, {"year": "2019", "level": "province", "province": "370000"})
        page.wait_for_timeout(200)
        province_state = atlas_state(page)
        case.check(province_state["units"] > 0, f"province map restored ({province_state['units']})")
        province_select = page.locator("#atlas-province")
        case.check(
            province_select.count() == 1 and province_select.is_visible(),
            "province selector is visible at single-province province level",
        )
        case.check(
            province_select.input_value() == "370000",
            "province selector keeps 370000 at province level",
        )
        case.check(
            page.locator("#atlas-province option[value='all']").first.text_content().strip() == "全国",
            "province selector offers explicit 全国 option",
        )
        single_province_units = province_state["units"]

        # 显式选择全国仍应回到全国省级总览，并恢复隐藏省份选择器。
        page.select_option("#atlas-province", "all")
        wait_atlas_ready(page, 2019, "省级")
        page.wait_for_function(
            "() => { const p = new URLSearchParams(location.search); return p.get('level') === 'province' && !p.has('province'); }",
            timeout=10000,
        )
        page.wait_for_timeout(200)
        national_state = atlas_state(page)
        case.check(
            national_state["units"] > single_province_units,
            f"explicit 全国 loads all province units ({national_state['units']} > {single_province_units})",
        )
        case.check(
            page.locator("#atlas-province").count() == 0,
            "province selector is hidden again in national province view",
        )
        case.check(
            "province" not in query_of(national_state["url"]),
            "URL drops province after explicit 全国 at province level",
        )
    except CheckFailure as exc:
        case.error = str(exc)
    except Exception as exc:  # noqa: BLE001
        case.error = f"{type(exc).__name__}: {exc}"
    finally:
        page.close()
    return case


def scenario_atlas_search(context, run: Run) -> Case:
    case = Case("atlas-layer-search")
    page = context.new_page()
    attach(page, case, run)
    try:
        page.goto(
            "/atlas/?year=2019&level=prefecture&province=370000",
            wait_until="domcontentloaded",
        )
        wait_atlas_ready(page, 2019, "地级")

        search = page.locator("#atlas-search")
        search.fill("济南")
        page.wait_for_selector(".search__item", timeout=8000)
        first_item = page.locator(".search__item").first
        first_text = first_item.inner_text()
        case.check("济南" in first_text, f"name search result is 济南 ({first_text!r})")
        first_item.click()

        page.wait_for_selector(".detail", timeout=8000)
        page.wait_for_timeout(200)
        detail = page.evaluate(
            """() => ({
              title: (document.querySelector('.detail__title h2')?.textContent || '').trim(),
              code: (document.querySelector('.detail__sub code')?.textContent || '').trim(),
              selected: document.querySelectorAll('svg.map__svg path.unit.is-selected').length,
              editHref: document.querySelector('.detail__actions a[href^="/edit/"]')?.getAttribute('href') || '',
              url: location.href
            })"""
        )
        params = query_of(detail["url"])
        case.check(detail["title"] == "济南市", f"search selected 济南市 (got {detail['title']!r})")
        case.check(detail["code"] == "370100", f"selected code is 370100 (got {detail['code']!r})")
        case.check(detail["selected"] >= 1, f"selected map unit is highlighted ({detail['selected']})")
        case.check(
            bool(params.get("featureId"))
            and params.get("year") == "2019"
            and params.get("level") == "prefecture"
            and params.get("province") == "370000",
            f"URL carries featureId without losing year/level/province ({detail['url']})",
        )
        first_fid = params.get("featureId", "")
        edit_params = query_of(detail["editHref"]) if detail["editHref"] else {}
        case.check(
            edit_params.get("year") == "2019"
            and edit_params.get("level") == "prefecture"
            and edit_params.get("province") == "370000"
            and edit_params.get("featureId") == first_fid
            and detail["editHref"].startswith("/edit/"),
            f"edit link preserves year/region/featureId ({detail['editHref']})",
        )
        download_state = detail_download_state(page)
        assert_no_yearly_download_links(case, download_state["hrefs"], "atlas selected detail")
        case.check(
            download_state["triggerCount"] == 1 and download_state["triggerText"] == "下载",
            f"atlas detail exposes a selected-region download trigger ({download_state})",
        )
        verify_selected_download_dialog(
            page,
            case,
            ".detail__export .re-trigger",
            year=2019,
            level_label="地级",
            name="济南市",
            code="370100",
            label="atlas selected download",
        )
        assert_no_island_markers(case, page.locator(".detail").inner_text(), "atlas selected detail")
        assert_no_island_markers(case, page.locator("body").inner_text(), "atlas search page")

        search = page.locator("#atlas-search")
        search.fill("370200")
        page.wait_for_selector(".search__item", timeout=8000)
        search.press("Enter")
        page.wait_for_function(
            """() => (document.querySelector('.detail__title h2')?.textContent || '').trim() === '青岛市'""",
            timeout=8000,
        )
        page.wait_for_timeout(200)
        code_detail = page.evaluate(
            """() => ({
              title: (document.querySelector('.detail__title h2')?.textContent || '').trim(),
              code: (document.querySelector('.detail__sub code')?.textContent || '').trim(),
              url: location.href
            })"""
        )
        code_params = query_of(code_detail["url"])
        case.check(code_detail["title"] == "青岛市", f"code search selected 青岛市 (got {code_detail['title']!r})")
        case.check(code_detail["code"] == "370200", f"selected code is 370200 (got {code_detail['code']!r})")
        case.check(
            bool(code_params.get("featureId")) and code_params.get("featureId") != first_fid,
            "code search changes the selected featureId",
        )
    except CheckFailure as exc:
        case.error = str(exc)
    except Exception as exc:  # noqa: BLE001
        case.error = f"{type(exc).__name__}: {exc}"
    finally:
        page.close()
    return case


def editor_observation(page) -> dict:
    return page.evaluate(
        """() => {
          const text = (sel) => (document.querySelector(sel)?.textContent || '').trim();
          const activeLevel = [...document.querySelectorAll('.segmented__btn')]
            .find((b) => b.classList.contains('is-active'));
          return {
            year: document.querySelector('#editor-year')?.value ?? '',
            province: document.querySelector('#editor-province')?.value ?? '',
            level: (activeLevel?.textContent || '').trim(),
            name: text('.feature-head__name'),
            tags: text('.feature-head__tags'),
            meta: text('.feature-meta'),
            featureId: text('.feature-meta__fid'),
            notice: text('.notice-banner'),
            empty: text('.empty-panel'),
            url: location.href
          };
        }"""
    )


def scenario_compare_to_edit(context, run: Run) -> Case:
    case = Case("compare-click-to-edit")
    page = context.new_page()
    attach(page, case, run)
    try:
        page.goto(
            "/compare/?year=2018&to=2019&province=370000&level=prefecture",
            wait_until="domcontentloaded",
        )
        wait_compare_ready(page)
        tags = page.evaluate(
            """() => ({
              left: (document.querySelector('.left-tag')?.textContent || '').replace(/\\s+/g, ' ').trim(),
              right: (document.querySelector('.right-tag')?.textContent || '').replace(/\\s+/g, ' ').trim(),
              caption: (document.querySelector('.map-caption')?.textContent || '').replace(/\\s+/g, ' ').trim()
            })"""
        )
        case.check("2018" in tags["left"], f"left layer is 2018 ({tags['left']!r})")
        case.check("2019" in tags["right"], f"right layer is 2019 ({tags['right']!r})")
        case.check(
            normalize_ws(tags["caption"]) == "370000 / 地级 / 2018 — 2019",
            f"compare caption reflects province/level/year ({tags['caption']!r})",
        )

        page.locator(".compare-page .map").evaluate("el => el.scrollIntoView({ block: 'center' })")
        page.wait_for_timeout(250)

        right_title = click_visible_path(page, 1)
        right_name, right_code = parse_path_title(right_title)
        right = compare_selection(page)
        right_params = query_of(right["editHref"]) if right["editHref"] else {}
        case.check("2019" in right["crumb"], f"right-layer click is tagged 2019 ({right['crumb']!r})")
        case.check(
            bool(right["name"]) and (not right_code or right["code"] == right_code),
            f"right-layer detail matches clicked path ({right_title!r} -> {right['name']!r}/{right['code']!r})",
        )
        case.check(
            right_params.get("year") == "2019"
            and right_params.get("province") == "370000"
            and right_params.get("level") == "prefecture"
            and right_params.get("code") == right["code"]
            and bool(right_params.get("featureId")),
            f"right-layer edit link keeps 2019/370000/level/code/featureId ({right['editHref']})",
        )
        assert_no_yearly_download_links(case, right["downloadHrefs"], "compare right selected detail")
        case.check(
            right["downloadTriggerCount"] == 1 and normalize_ws(right["downloadTriggerText"]) == "下载",
            f"right-layer detail exposes selected-region download trigger ({right['downloadTriggerCount']}/{right['downloadTriggerText']!r})",
        )

        left_title = click_visible_path(page, 0, "莱芜")
        left_name, left_code = parse_path_title(left_title)
        left = compare_selection(page)
        left_params = query_of(left["editHref"]) if left["editHref"] else {}
        case.check("2018" in left["crumb"], f"left-layer click is tagged 2018 ({left['crumb']!r})")
        case.check(
            bool(left["name"]) and (not left_code or left["code"] == left_code),
            f"left-layer detail matches clicked path ({left_title!r} -> {left['name']!r}/{left['code']!r})",
        )
        case.check(
            left_params.get("year") == "2018"
            and left_params.get("province") == "370000"
            and left_params.get("level") == "prefecture"
            and left_params.get("code") == left["code"]
            and bool(left_params.get("featureId")),
            f"left-layer edit link keeps 2018/370000/level/code/featureId ({left['editHref']})",
        )
        assert_no_yearly_download_links(case, left["downloadHrefs"], "compare left selected detail")
        case.check(
            left["downloadTriggerCount"] == 1 and normalize_ws(left["downloadTriggerText"]) == "下载",
            f"left-layer detail exposes selected-region download trigger ({left['downloadTriggerCount']}/{left['downloadTriggerText']!r})",
        )
        verify_selected_download_dialog(
            page,
            case,
            ".detail-content .actions .re-trigger",
            year=2018,
            level_label="地级",
            name=left["name"],
            code=left["code"],
            label="compare selected download",
        )
        assert_no_island_markers(case, page.locator(".detail-content").inner_text(), "compare selected detail")
        assert_no_island_markers(case, page.locator("body").inner_text(), "compare page")

        expected = {
            "year": "2018",
            "province": "370000",
            "level": "prefecture",
            "code": left["code"],
            "featureId": left_params.get("featureId", ""),
        }
        page.locator('.actions a[href^="/edit/"]').click()
        page.wait_for_url(re.compile(r".*/edit/"), timeout=15000)
        page.wait_for_selector(".topology-editor", timeout=15000)
        page.wait_for_function(
            """() => {
              const year = document.querySelector('.topology-editor select[aria-label="年份"]');
              return year && !year.disabled;
            }""",
            timeout=30000,
        )
        map_params = query_of(page.url)
        case.check("mode" not in map_params, f"default editor opens in map mode ({page.url})")
        case.check(page.locator(".editor-page").count() == 0,
                   "attribute form is absent before clicking 属性编辑")
        for key, value in expected.items():
            case.check(map_params.get(key) == value,
                       f"map editor keeps {key}={value!r} (got {map_params.get(key)!r})")
        page.get_by_role("button", name="属性编辑", exact=True).click()
        page.wait_for_function(
            "() => new URL(location.href).searchParams.get('mode') === 'attributes'",
            timeout=15000,
        )
        wait_editor_ready(page)
        case.check(query_of(page.url).get("mode") == "attributes",
                   f"attribute editor mode is present after click ({page.url})")
        case.check(page.locator(".topology-editor").count() == 0,
                   "map editor is replaced by attribute editor after click")
        page.wait_for_timeout(500)
        observed = editor_observation(page)
        current_params = query_of(observed["url"])

        for key, value in expected.items():
            case.check(
                current_params.get(key) == value,
                f"/edit/ URL keeps {key}={value!r} (got {current_params.get(key)!r}; {observed['url']})",
            )
        case.check(
            observed["year"] == "2018",
            f"/edit/ year control stays 2018 (got {observed['year']!r})",
        )
        case.check(
            observed["province"] == "370000",
            f"/edit/ province control stays 370000 (got {observed['province']!r})",
        )
        case.check(
            "地级" in observed["level"],
            f"/edit/ level control stays 地级 (got {observed['level']!r})",
        )
        case.check(
            observed["name"] == left["name"],
            f"/edit/ shows the clicked feature name ({observed['name']!r} vs {left['name']!r})",
        )
        case.check(
            left["code"] in observed["meta"] and "2018" in observed["tags"],
            f"/edit/ meta shows code and 2018 ({observed['meta']!r} / {observed['tags']!r})",
        )
        case.check(
            observed["featureId"] == left_params.get("featureId", ""),
            f"/edit/ featureId matches the compare selection ({observed['featureId']!r} vs {left_params.get('featureId')!r})",
        )
        case.check(
            "未找到" not in observed["notice"],
            f"/edit/ did not report a missing featureId ({observed['notice']!r})",
        )
        assert_no_island_markers(case, page.locator(".editor-page").inner_text(), "editor page")
        if any(not check["ok"] for check in case.checks):
            case.error = case.error or "one or more checks failed"
    except CheckFailure as exc:
        case.error = str(exc)
    except Exception as exc:  # noqa: BLE001
        case.error = f"{type(exc).__name__}: {exc}"
    finally:
        page.close()
    return case


def attach(page, case: Case, run: Run):
    def on_console(message):
        if message.type == "error":
            case.console_errors.append(message.text[:400])

    def on_pageerror(error):
        case.page_errors.append(str(error)[:400])

    def on_request(request):
        run.requests.append(request.url)

    def on_requestfailed(request):
        failure = request.failure or ""
        if "ERR_ABORTED" in str(failure):
            return
        case.request_failures.append(f"{request.method} {request.url[:300]} {failure}")

    def on_response(response):
        url = response.url
        if response.status >= 400 and (
            url.startswith("/") or "127.0.0.1" in url or "localhost" in url
        ):
            case.bad_responses.append(f"{response.status} {url[:300]}")

    page.on("console", on_console)
    page.on("pageerror", on_pageerror)
    page.on("request", on_request)
    page.on("requestfailed", on_requestfailed)
    page.on("response", on_response)


def browser_candidates() -> list:
    """Prefer already-installed local browsers rather than downloading anything."""
    import glob
    import os
    from pathlib import Path

    candidates = []
    env_exe = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "").strip()
    if env_exe:
        candidates.append(env_exe)
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidates.extend(
            sorted(
                glob.glob(
                    os.path.join(
                        local_app,
                        "ms-playwright",
                        "chromium_headless_shell-*",
                        "chrome-headless-shell-win64",
                        "chrome-headless-shell.exe",
                    )
                ),
                reverse=True,
            )
        )
        candidates.extend(
            sorted(
                glob.glob(
                    os.path.join(
                        local_app,
                        "ms-playwright",
                        "chromium-*",
                        "chrome-win64",
                        "chrome.exe",
                    )
                ),
                reverse=True,
            )
        )
    for key, relative in (
        ("PROGRAMFILES(X86)", "Microsoft/Edge/Application/msedge.exe"),
        ("PROGRAMFILES", "Microsoft/Edge/Application/msedge.exe"),
        ("PROGRAMFILES", "Google/Chrome/Application/chrome.exe"),
    ):
        root = os.environ.get(key)
        if root:
            candidates.append(str(Path(root) / relative))
    seen = set()
    existing = []
    for path in candidates:
        if path and path not in seen and Path(path).is_file():
            seen.add(path)
            existing.append(path)
    return existing


def launch_browser(playwright, headed: bool = False):
    last_error = None
    for executable in browser_candidates():
        try:
            return playwright.chromium.launch(
                headless=not headed,
                executable_path=executable,
                args=["--no-sandbox", "--disable-gpu", "--disable-background-networking"],
                timeout=30000,
            )
        except Exception as exc:  # noqa: BLE001 - try the next local browser
            last_error = exc
    try:
        return playwright.chromium.launch(headless=not headed, timeout=30000)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"{last_error or exc}") from exc


def install_guards(context, base_url: str, run: Run):
    base = urlsplit(base_url)
    base_port = base.port or 80

    def handler(route, request):
        parsed = urlsplit(request.url)
        if parsed.scheme in ("data", "blob", "about"):
            route.continue_()
            return
        if parsed.hostname in LOOPBACK_HOSTS and (parsed.port or 80) == base_port:
            if request.method not in ("GET", "HEAD"):
                run.blocked_mutations.append(f"{request.method} {request.url[:300]}")
                route.abort()
                return
            route.continue_()
            return
        run.blocked_external.append(request.url[:300])
        route.abort()

    context.route("**/*", handler)


def print_case(case: Case):
    status = "PASS" if case.ok else "FAIL"
    elapsed = time.monotonic() - case.started
    passed = sum(1 for check in case.checks if check["ok"])
    print(f"{status} {case.name}: {passed}/{len(case.checks)} checks, {elapsed:.1f}s")
    if not case.ok:
        if case.error:
            print(f"  error: {case.error}")
        for check in case.checks:
            if not check["ok"]:
                print(f"  failed: {check['message']}")
        for kind, items in (
            ("pageerror", case.page_errors),
            ("console", case.console_errors),
            ("http", case.bad_responses),
            ("requestfailed", case.request_failures),
        ):
            for item in items[:5]:
                print(f"  {kind}: {item}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Local CTAmap map interaction regression")
    parser.add_argument("--base-url", default="http://127.0.0.1:8912", help="loopback preview origin")
    parser.add_argument("--headed", action="store_true", help="show the browser window")
    args = parser.parse_args(argv)

    parsed = urlsplit(args.base_url)
    if parsed.scheme != "http" or parsed.hostname not in LOOPBACK_HOSTS:
        print(f"refusing non-loopback base URL: {args.base_url!r}", file=sys.stderr)
        return 2
    base = args.base_url.rstrip("/")
    try:
        import json
        import urllib.request

        with urllib.request.urlopen(f"{base}/__ctamap/health", timeout=5) as response:
            health = json.loads(response.read().decode("utf-8"))
        if health.get("service") != "ctamap-local-preview":
            raise ValueError(f"unexpected health service: {health.get('service')!r}")
        print(
            f"target {base} ok: service={health.get('service')} "
            f"dist={health.get('dist', {}).get('index')} modules={health.get('modules')}"
        )
    except Exception as exc:  # noqa: BLE001
        print(f"local preview unavailable at {base}: {exc}", file=sys.stderr)
        return 2

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("playwright is not installed; cannot run browser regression", file=sys.stderr)
        return 2

    run = Run()
    with sync_playwright() as playwright:
        try:
            browser = launch_browser(playwright, headed=args.headed)
        except Exception as exc:  # noqa: BLE001
            print(f"cannot launch local Chromium/Edge: {exc}", file=sys.stderr)
            return 2
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            locale="zh-CN",
            base_url=base,
        )
        install_guards(context, base, run)
        context.set_default_timeout(20000)
        try:
            for scenario in (
                scenario_atlas_rapid_year,
                scenario_atlas_levels,
                scenario_atlas_search,
                scenario_compare_to_edit,
            ):
                case = scenario(context, run)
                run.cases.append(case)
                print_case(case)
        finally:
            context.close()
            browser.close()

    global_failed = bool(run.blocked_external or run.blocked_mutations)
    if run.blocked_external:
        print(f"blocked external requests: {len(run.blocked_external)}")
        for url in run.blocked_external[:8]:
            print(f"  external: {url}")
    if run.blocked_mutations:
        print(f"blocked non-GET requests: {len(run.blocked_mutations)}")
        for item in run.blocked_mutations[:8]:
            print(f"  mutation: {item}")

    failed = [case for case in run.cases if not case.ok]
    print(
        f"summary: {len(run.cases) - len(failed)}/{len(run.cases)} scenarios passed; "
        f"{len(run.requests)} local requests; external blocked={len(run.blocked_external)}; "
        f"mutations blocked={len(run.blocked_mutations)}"
    )
    return 0 if not failed and not global_failed else 1


if __name__ == "__main__":
    sys.exit(main())
