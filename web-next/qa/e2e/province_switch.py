#!/usr/bin/env python3
"""Browser acceptance: clicking a province on the province map must carry that
province when switching to the county / prefecture level.

What is covered for each target province (广东 440000, 浙江 330000, 山东 370000, 四川 510000):
  1. Open /atlas/?year=2026&level=province and click the province on the map.
     Verify the detail drawer, selected path, featureId in URL, and that the
     province-level URL does not carry a stale province parameter.
  2. Switch to county level (and, in a separate fresh run, directly to
     prefecture level). The province dropdown, URL province parameter, and
     loaded map units must all stay on the province that was clicked on the
     map -- never silently fall back to Beijing (110000).
  3. Selection/URL linkage: pick a county / prefecture via the layer search,
     verify detail + selected path + featureId + editor link, close the drawer
     (featureId removed, level/province kept), switch to prefecture (selection
     cleared, province kept), change the province dropdown (URL/province/units
     updated, featureId cleared), switch level again (new province kept),
     reload the URL (state restored), and return to province level (explicit
     province is preserved; the existing province selector is visible and
     operable at single-province province level, including explicit 全国).
  4. Sichuan cross-year flow (2026 -> 2025 -> 2024) while retaining the clicked
     province, clearing selection on year change, and matching each year's
     county/prefecture counts and URL.
  5. Sichuan rapid switching: click province then immediately switch level,
     same-tick level clicks, rapid year changes, and rapid province dropdown
     changes; final state must match the last requested target.
  6. Beijing ordinary order prefecture(110000) -> province keeps 110000; at
     that single-province province level the existing province selector is
     visible and its explicit 全国 option reaches national all provinces directly;
     malformed province query falls back to national all.

Run against the existing local preview (rerun after rebuilding/restarting it):
    python -B qa/e2e/province_switch.py --base-url http://127.0.0.1:8912

Run against a throw-away isolated server serving an independent temp Vite build:
    python -B qa/e2e/province_switch.py --dist <temp-vite-out-dir>
Run against a throw-away isolated server serving the project's dist/:
    python -B qa/e2e/province_switch.py

The script is read-only for the project: no files, dist assets, git state, or
runtime data are modified. It uses the shared qa/e2e/harness.py loopback
isolation, blocks off-origin browser traffic, and prints PASS/FAIL only.
Exit status: 0 all checks passed, 1 at least one check failed, 2 setup blocked.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode, urlsplit

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import harness  # noqa: E402
from harness import (  # noqa: E402
    IsolatedSite,
    PageLog,
    attach_monitors,
    install_network_guard,
)

try:
    from playwright.sync_api import Error as PlaywrightError  # noqa: E402
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError  # noqa: E402
    from playwright.sync_api import sync_playwright  # noqa: E402
except ImportError as exc:  # pragma: no cover
    raise SystemExit(f"Playwright is required (use the Python environment that has it). {exc}")

YEAR = 2026
VIEWPORT = {"width": 1440, "height": 900}
TARGET_CODES = ("440000", "330000", "370000", "510000")
BEIJING = "110000"
LEVEL_LABELS = {"province": "省级", "prefecture": "地级", "county": "县级"}


def query_of(url):
    return parse_qs(urlsplit(url).query, keep_blank_values=True)


def short_province_name(name):
    text = str(name or "").strip()
    return re.sub(r"(壮族自治区|回族自治区|维吾尔自治区|特别行政区|自治区|省|市)$", "", text) or text


def prop(feature):
    properties = feature.get("properties") or {}
    return {
        "featureId": str(properties.get("featureId") or ""),
        "code": str(properties.get("code") or ""),
        "name": str(properties.get("name") or ""),
        "provinceCode": str(properties.get("provinceCode") or ""),
    }


def feature_collection(site, level, province, year=YEAR):
    params = urlencode({"year": year, "level": level, "province": province})
    status, payload = site.request("GET", f"/api/features?{params}", timeout=60)
    if status != 200 or not isinstance(payload, dict):
        raise RuntimeError(f"/api/features?{params} returned {status}")
    features = payload.get("features")
    if not isinstance(features, list):
        raise RuntimeError(f"/api/features?{params} missing features array")
    return [prop(item) for item in features if isinstance(item, dict)]


def load_expected(site, year=YEAR):
    provinces = feature_collection(site, "province", "all", year=year)
    by_code = {item["code"]: item for item in provinces if item["code"]}
    out = {}
    for code in TARGET_CODES:
        province_feature = by_code.get(code)
        if not province_feature:
            raise RuntimeError(f"province feature {code} not found in /api/features")
        counties = feature_collection(site, "county", code, year=year)
        prefectures = feature_collection(site, "prefecture", code, year=year)
        single_province = feature_collection(site, "province", code, year=year)
        if not counties:
            raise RuntimeError(f"no county features for province {code}")
        if not prefectures:
            raise RuntimeError(f"no prefecture features for province {code}")
        if not single_province:
            raise RuntimeError(f"no single-province feature for {code}")
        out[code] = {
            "province_feature": province_feature,
            "province_name": province_feature["name"],
            "short_name": short_province_name(province_feature["name"]),
            "county_feature": counties[0],
            "county_count": len(counties),
            "prefecture_feature": prefectures[0],
            "prefecture_count": len(prefectures),
            "province_single_count": len(single_province),
        }
    return out, len(provinces)


def load_one(site, code, year=YEAR):
    provinces = feature_collection(site, "province", "all", year=year)
    province_feature = next((item for item in provinces if item["code"] == code), None)
    if not province_feature:
        raise RuntimeError(f"province feature {code} not found for year {year}")
    counties = feature_collection(site, "county", code, year=year)
    prefectures = feature_collection(site, "prefecture", code, year=year)
    single_province = feature_collection(site, "province", code, year=year)
    if not counties or not prefectures:
        raise RuntimeError(f"missing county/prefecture features for {code} in {year}")
    if not single_province:
        raise RuntimeError(f"missing single-province feature for {code} in {year}")
    return {
        "province_feature": province_feature,
        "province_name": province_feature["name"],
        "short_name": short_province_name(province_feature["name"]),
        "county_feature": counties[0],
        "county_count": len(counties),
        "prefecture_feature": prefectures[0],
        "prefecture_count": len(prefectures),
        "province_single_count": len(single_province),
    }


class Case:
    def __init__(self, name):
        self.name = name
        self.results = []
        self.skipped = []

    def check(self, condition, message):
        ok = bool(condition)
        self.results.append((ok, message))
        print(f"  {'PASS' if ok else 'FAIL'} {message}")
        return ok

    def fail(self, message):
        return self.check(False, message)

    def skip(self, message):
        self.skipped.append(message)
        print(f"  SKIP {message}")

    @property
    def failures(self):
        return [message for ok, message in self.results if not ok]


# ---------------------------------------------------------------------------
# Page helpers
# ---------------------------------------------------------------------------


def make_page(browser, base_url, log):
    context = browser.new_context(viewport=VIEWPORT, locale="zh-CN")
    install_network_guard(context, base_url, log)
    page = context.new_page()
    attach_monitors(page, log)
    return context, page


def check_page_clean(case, log):
    if log.page_errors:
        case.fail(f"页面脚本错误: {log.page_errors[:2]}")
    if log.console_errors:
        case.fail(f"控制台错误: {log.console_errors[:2]}")
    if log.bad_responses:
        case.fail(f"异常 HTTP 响应: {log.bad_responses[:2]}")
    if log.failed_requests:
        case.fail(f"请求失败: {log.failed_requests[:2]}")
    if log.blocked_external:
        case.fail(f"存在被拦截的外部请求: {log.blocked_external[:2]}")


def wait_level_loaded(page, level_key, level_label=None, province=None, year=YEAR, timeout=40000):
    label = level_label or LEVEL_LABELS[level_key]
    page.wait_for_function(
        """([year, levelKey, levelLabel, province]) => {
          const params = new URLSearchParams(location.search);
          if (params.get('level') !== levelKey) return false;
          if (params.get('year') !== String(year)) return false;
          const pv = params.get('province') || '';
          if (levelKey === 'province') {
            if (province) {
              if (pv !== province) return false;
            } else if (pv !== '') {
              return false;
            }
          } else if (province === 'all') {
            if (pv !== 'all') return false;
          } else {
            if (!/^\\d{6}$/.test(pv)) return false;
            if (province && pv !== province) return false;
          }
          const yearText = (document.querySelector('.stage__year-num')?.textContent || '').trim();
          const unitText = (document.querySelector('.stage__year-unit')?.textContent || '').trim();
          if (yearText !== String(year) || !unitText.includes(levelLabel)) return false;
          if (document.querySelector('.stage__progress') || document.querySelector('.stage__loading')) return false;
          const subText = (document.querySelector('.stage__year-sub')?.textContent || '');
          if (subText.includes('加载中')) return false;
          return document.querySelectorAll('.map__units path.unit').length > 0;
        }""",
        arg=[year, level_key, label, province],
        timeout=timeout,
    )

def open_province_page(page, base_url, year=YEAR):
    page.goto(base_url + f"/atlas/?year={year}&level=province", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_selector(".atlas", timeout=15000)
    wait_level_loaded(page, "province", "省级", year=year)


def click_level(page, level_key):
    label = LEVEL_LABELS[level_key]
    page.locator(".seg__btn", has_text=label).first.click()


def wait_detail_name(page, name, timeout=10000):
    page.wait_for_selector(".detail", timeout=timeout)
    page.wait_for_function(
        "(name) => (document.querySelector('.detail__title h2')?.textContent || '').trim() === name",
        arg=name,
        timeout=timeout,
    )


def wait_detail_closed(page, timeout=5000):
    try:
        page.wait_for_selector(".detail", state="detached", timeout=timeout)
    except PlaywrightTimeoutError:
        pass


def click_province_on_map(page, short_label):
    page.wait_for_function(
        "(label) => [...document.querySelectorAll('.map__label')].some((el) => (el.textContent || '').trim() === label)",
        arg=short_label,
        timeout=15000,
    )
    point = page.evaluate(
        """(label) => {
          const el = [...document.querySelectorAll('.map__label')]
            .find((node) => (node.textContent || '').trim() === label);
          if (!el) return null;
          const svg = document.querySelector('.map__svg');
          if (!svg) return null;
          const p = svg.createSVGPoint();
          p.x = Number(el.getAttribute('x'));
          p.y = Number(el.getAttribute('y'));
          if (!Number.isFinite(p.x) || !Number.isFinite(p.y)) return null;
          const screen = p.matrixTransform(svg.getScreenCTM());
          return {x: screen.x, y: screen.y};
        }""",
        short_label,
    )
    if not point:
        raise AssertionError(f"省级地图上未找到标签 {short_label!r} 的落点")
    page.mouse.click(point["x"], point["y"])


def select_feature_by_search(page, feature):
    search = page.locator("#atlas-search")
    search.fill(feature["code"])
    item = page.locator(".search__item", has_text=feature["code"]).first
    item.wait_for(timeout=12000)
    item.click()
    page.wait_for_function(
        "(id) => new URLSearchParams(location.search).get('featureId') === id",
        arg=feature["featureId"],
        timeout=8000,
    )
    page.wait_for_selector(".detail", timeout=8000)


# ---------------------------------------------------------------------------
# Assertions
# ---------------------------------------------------------------------------


def verify_selected(case, page, *, level_key, province_code, feature, context, year=YEAR):
    q = query_of(page.url)
    case.check(q.get("year") == [str(year)], f"{context}: URL 保留 year={year}（实际 {page.url}）")
    case.check(q.get("level") == [level_key], f"{context}: URL level={level_key}（实际 {q.get('level')}）")
    if province_code is None:
        case.check(
            "province" not in q,
            f"{context}: 省级选中时 URL 不带多余 province 参数（实际 {page.url}）",
        )
    else:
        case.check(
            q.get("province") == [province_code],
            f"{context}: URL province={province_code}（实际 {q.get('province')}）",
        )
    case.check(
        q.get("featureId") == [feature["featureId"]],
        f"{context}: URL featureId 与所选要素一致（实际 {q.get('featureId')}）",
    )
    open_detail = page.locator(".detail").count() > 0
    title = ""
    code_text = ""
    if open_detail:
        title = page.locator(".detail__title h2").first.inner_text().strip()
        code_locator = page.locator(".detail__sub code")
        if code_locator.count():
            code_text = code_locator.first.inner_text().strip()
    case.check(open_detail, f"{context}: 详情抽屉已打开")
    case.check(title == feature["name"], f"{context}: 详情标题为 {feature['name']}（实际 {title!r}）")
    case.check(code_text == feature["code"], f"{context}: 详情代码为 {feature['code']}（实际 {code_text!r}）")
    selected = page.locator(".map__units path.unit.is-selected").count()
    case.check(selected == 1, f"{context}: 地图仅高亮 1 个选中单元（实际 {selected}）")


def verify_edit_link(case, page, *, level_key, province_code, feature, context, year=YEAR):
    link = page.locator(".detail__actions a.btn--primary").first
    href = link.get_attribute("href") if link.count() else ""
    case.check(bool(href), f"{context}: 详情含编辑链接（href={href!r}）")
    if href:
        hq = query_of(href)
        case.check(hq.get("year") == [str(year)], f"{context}: 编辑链接 year={year}（实际 {hq.get('year')}）")
        case.check(hq.get("level") == [level_key], f"{context}: 编辑链接 level={level_key}（实际 {hq.get('level')}）")
        case.check(
            hq.get("province") == [province_code],
            f"{context}: 编辑链接 province={province_code}（实际 {hq.get('province')}）",
        )
        case.check(
            hq.get("featureId") == [feature["featureId"]],
            f"{context}: 编辑链接 featureId 与选中要素一致（实际 {hq.get('featureId')}）",
        )


def verify_province_retained(case, page, *, level_key, target_code, target_name, expected_count, origin, year=YEAR):
    label = LEVEL_LABELS[level_key]
    q = query_of(page.url)
    actual_province = (q.get("province") or [""])[0]
    if actual_province == BEIJING and target_code != BEIJING:
        case.fail(f"{origin}: 切换到{label}后错误地回退到默认北京 {BEIJING}（URL={page.url}）")
    case.check(
        actual_province == target_code,
        f"{origin}: 切换到{label}后应保持 {target_name} province={target_code}（实际 {actual_province!r}）",
    )
    case.check(q.get("level") == [level_key], f"{origin}: URL level={level_key}（实际 {q.get('level')}）")
    case.check(q.get("year") == [str(year)], f"{origin}: URL 保留 year={year}（实际 {q.get('year')}）")
    case.check("featureId" not in q, f"{origin}: 切换层级后 URL 清除 featureId（实际 {page.url}）")
    detail_count = page.locator(".detail").count()
    case.check(detail_count == 0, f"{origin}: 切换层级后详情抽屉关闭（实际仍存在 {detail_count} 个）")
    selected = page.locator(".map__units path.unit.is-selected").count()
    case.check(selected == 0, f"{origin}: 切换层级后清除地图高亮（实际 {selected}）")
    select = page.locator("#atlas-province")
    if select.count() == 1:
        actual_select = select.input_value()
        case.check(
            actual_select == target_code,
            f"{origin}: 省级下拉选中 {target_name}（{target_code}），实际 {actual_select!r}",
        )
    else:
        case.fail(f"{origin}: 省级下拉框应可见（实际数量 {select.count()}）")
    actual_units = page.locator(".map__units path.unit").count()
    case.check(
        actual_units == expected_count,
        f"{origin}: {label}地图应加载 {target_name} 的 {expected_count} 个单元（实际 {actual_units}）",
    )


def verify_province_level_retained(case, page, *, target_code, target_name, expected_count, origin, year=YEAR):
    q = query_of(page.url)
    case.check(q.get("level") == ["province"], f"{origin}: URL level=province（实际 {q.get('level')}）")
    case.check(
        q.get("province") == [target_code],
        f"{origin}: 保持明确省={target_code}（实际 {q.get('province')}，URL={page.url}）",
    )
    case.check(q.get("year") == [str(year)], f"{origin}: URL 保留 year={year}（实际 {q.get('year')}）")
    case.check("featureId" not in q, f"{origin}: URL 清除 featureId（实际 {page.url}）")
    case.check(page.locator(".detail").count() == 0, f"{origin}: 详情抽屉关闭")
    case.check(page.locator(".map__units path.unit.is-selected").count() == 0, f"{origin}: 清除地图高亮")
    select = page.locator("#atlas-province")
    case.check(
        select.count() == 1 and select.is_visible(),
        f"{origin}: 省级单省视图显示既有省份选择器",
    )
    if select.count() == 1:
        case.check(
            select.input_value() == target_code,
            f"{origin}: 省份选择器显示 {target_name}（{target_code}），实际 {select.input_value()!r}",
        )
        all_option_text = page.locator("#atlas-province option[value='all']").first.text_content().strip()
        case.check(all_option_text == "全国", f"{origin}: 省份选择器提供“全国”选项（实际 {all_option_text!r}）")
    units = page.locator(".map__units path.unit").count()
    case.check(
        units == expected_count,
        f"{origin}: 加载 {target_name} 单省 {expected_count} 个省级单元（实际 {units}）",
    )


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------


def scenario_direct_switch(browser, site, datasets, code, year=YEAR):
    ds = datasets[code]
    short = ds["short_name"]
    case = Case(f"{short}({code}) 点击省级地图后直接切换地级")
    log = PageLog()
    context = page = None
    try:
        context, page = make_page(browser, site.base_url, log)
        open_province_page(page, site.base_url, year=year)
        click_province_on_map(page, short)
        wait_detail_name(page, ds["province_name"])
        verify_selected(
            case,
            page,
            level_key="province",
            province_code=None,
            feature=ds["province_feature"],
            context=f"点击{short}省级地图",
            year=year,
        )
        click_level(page, "prefecture")
        wait_level_loaded(page, "prefecture", "地级", year=year)
        wait_detail_closed(page)
        verify_province_retained(
            case,
            page,
            level_key="prefecture",
            target_code=code,
            target_name=ds["province_name"],
            expected_count=ds["prefecture_count"],
            origin=f"点击{short}省级地图后切换地级",
            year=year,
        )
    except Exception as exc:  # noqa: BLE001
        case.fail(f"执行异常 {type(exc).__name__}: {exc}")
    finally:
        if context:
            context.close()
    check_page_clean(case, log)
    return case


def scenario_county_flow(browser, site, datasets, province_count, code, year=YEAR):
    ds = datasets[code]
    short = ds["short_name"]
    case = Case(f"{short}({code}) 点击省级地图后切换县级及选区/URL 联动")
    log = PageLog()
    context = page = None
    try:
        context, page = make_page(browser, site.base_url, log)
        open_province_page(page, site.base_url)
        click_province_on_map(page, short)
        wait_detail_name(page, ds["province_name"])
        verify_selected(
            case,
            page,
            level_key="province",
            province_code=None,
            feature=ds["province_feature"],
            context=f"点击{short}省级地图",
        )

        click_level(page, "county")
        wait_level_loaded(page, "county", "县级")
        wait_detail_closed(page)
        verify_province_retained(
            case,
            page,
            level_key="county",
            target_code=code,
            target_name=ds["province_name"],
            expected_count=ds["county_count"],
            origin=f"点击{short}省级地图后切换县级",
        )

        q = query_of(page.url)
        if q.get("province") != [code]:
            case.skip("当前实现未保持点击的省份，跳过后续选区/下拉/URL 联动检查")
            return case

        county = ds["county_feature"]
        select_feature_by_search(page, county)
        verify_selected(
            case,
            page,
            level_key="county",
            province_code=code,
            feature=county,
            context=f"{short}县级检索选中 {county['name']}",
        )
        verify_edit_link(
            case,
            page,
            level_key="county",
            province_code=code,
            feature=county,
            context=f"{short}县级选区 {county['name']}",
        )

        page.locator(".detail__close").first.click()
        wait_detail_closed(page)
        page.wait_for_function(
            "() => !new URLSearchParams(location.search).has('featureId')",
            timeout=5000,
        )
        q = query_of(page.url)
        case.check("featureId" not in q, f"关闭详情后 URL 移除 featureId（实际 {page.url}）")
        case.check(
            q.get("level") == ["county"] and q.get("province") == [code],
            f"关闭详情后 URL 保留 level=county 与 province={code}（实际 {page.url}）",
        )
        case.check(
            page.locator(".map__units path.unit.is-selected").count() == 0,
            "关闭详情后地图取消选中高亮",
        )

        click_level(page, "prefecture")
        wait_level_loaded(page, "prefecture", "地级")
        wait_detail_closed(page)
        verify_province_retained(
            case,
            page,
            level_key="prefecture",
            target_code=code,
            target_name=ds["province_name"],
            expected_count=ds["prefecture_count"],
            origin=f"{short}县级切换地级",
        )

        prefecture = ds["prefecture_feature"]
        select_feature_by_search(page, prefecture)
        verify_selected(
            case,
            page,
            level_key="prefecture",
            province_code=code,
            feature=prefecture,
            context=f"{short}地级检索选中 {prefecture['name']}",
        )
        verify_edit_link(
            case,
            page,
            level_key="prefecture",
            province_code=code,
            feature=prefecture,
            context=f"{short}地级选区 {prefecture['name']}",
        )

        other_code = next(item for item in TARGET_CODES if item != code)
        other = datasets[other_code]
        other_name = other["province_name"]
        page.select_option("#atlas-province", other_code)
        wait_level_loaded(page, "prefecture", "地级", province=other_code)
        wait_detail_closed(page)
        q = query_of(page.url)
        case.check(
            q.get("province") == [other_code],
            f"省级下拉改选{other_name}后 URL province={other_code}（实际 {q.get('province')}）",
        )
        case.check(q.get("level") == ["prefecture"], f"省级下拉改选后保持地级（实际 {q.get('level')}）")
        case.check("featureId" not in q, f"省级下拉改选后清除 featureId（实际 {page.url}）")
        case.check(page.locator(".detail").count() == 0, "省级下拉改选后关闭详情抽屉")
        case.check(
            page.locator(".map__units path.unit.is-selected").count() == 0,
            "省级下拉改选后清除地图高亮",
        )
        case.check(
            page.locator("#atlas-province").input_value() == other_code,
            f"省级下拉显示已选{other_name}（实际 {page.locator('#atlas-province').input_value()!r}）",
        )
        other_units = page.locator(".map__units path.unit").count()
        case.check(
            other_units == other["prefecture_count"],
            f"改选{other_name}后地级地图加载 {other['prefecture_count']} 个单元（实际 {other_units}）",
        )

        click_level(page, "county")
        wait_level_loaded(page, "county", "县级", province=other_code)
        wait_detail_closed(page)
        verify_province_retained(
            case,
            page,
            level_key="county",
            target_code=other_code,
            target_name=other_name,
            expected_count=other["county_count"],
            origin=f"下拉改选{other_name}后切换县级",
        )

        reload_url = page.url
        page.goto(reload_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_selector(".atlas", timeout=15000)
        wait_level_loaded(page, "county", "县级", province=other_code)
        q = query_of(page.url)
        case.check(page.url == reload_url, f"刷新后 URL 保持不变（期望 {reload_url}，实际 {page.url}）")
        case.check(q.get("province") == [other_code], f"刷新后 URL 保留 province={other_code}")
        case.check(
            page.locator("#atlas-province").input_value() == other_code,
            f"刷新后省级下拉恢复{other_name}",
        )
        reload_units = page.locator(".map__units path.unit").count()
        case.check(
            reload_units == other["county_count"],
            f"刷新后仍加载{other_name}的 {other['county_count']} 个县级单元（实际 {reload_units}）",
        )

        click_level(page, "province")
        wait_level_loaded(page, "province", "省级", province=other_code)
        wait_detail_closed(page)
        verify_province_level_retained(
            case,
            page,
            target_code=other_code,
            target_name=other_name,
            expected_count=other["province_single_count"],
            origin=f"从{other_name}县级返回省级",
            year=YEAR,
        )
    except Exception as exc:  # noqa: BLE001
        case.fail(f"执行异常 {type(exc).__name__}: {exc}")
    finally:
        if context:
            context.close()
    check_page_clean(case, log)
    return case


def slide_year(page, year):
    page.evaluate(
        """(year) => {
          const el = document.querySelector('.timeline__range');
          if (!el) throw new Error('timeline range missing');
          el.value = String(year - 1949);
          el.dispatchEvent(new Event('input', {bubbles: true}));
          el.dispatchEvent(new Event('change', {bubbles: true}));
        }""",
        year,
    )


def slide_years_rapid(page, years):
    page.evaluate(
        """(years) => {
          const el = document.querySelector('.timeline__range');
          if (!el) throw new Error('timeline range missing');
          for (const year of years) {
            el.value = String(year - 1949);
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
          }
        }""",
        years,
    )


def scenario_cross_year(browser, site, datasets, code="510000"):
    ds26 = datasets[code]
    short = ds26["short_name"]
    ds25 = load_one(site, code, 2025)
    ds24 = load_one(site, code, 2024)
    case = Case(f"{short}({code}) 跨年保持省份与选区清除")
    log = PageLog()
    context = page = None
    try:
        context, page = make_page(browser, site.base_url, log)
        open_province_page(page, site.base_url, year=YEAR)
        click_province_on_map(page, short)
        wait_detail_name(page, ds26["province_name"])
        verify_selected(
            case,
            page,
            level_key="province",
            province_code=None,
            feature=ds26["province_feature"],
            context=f"点击{short}省级地图(2026)",
            year=YEAR,
        )
        slide_year(page, 2025)
        wait_level_loaded(page, "province", "省级", year=2025)
        wait_detail_closed(page)
        q = query_of(page.url)
        case.check(q.get("year") == ["2025"], f"跨年到 2025 后 URL year=2025（实际 {page.url}）")
        case.check("featureId" not in q, f"跨年后 URL 清除 featureId（实际 {page.url}）")
        case.check("province" not in q, f"省级跨年后 URL 不带 province 参数（实际 {page.url}）")

        click_level(page, "county")
        wait_level_loaded(page, "county", "县级", year=2025)
        wait_detail_closed(page)
        verify_province_retained(
            case,
            page,
            level_key="county",
            target_code=code,
            target_name=ds25["province_name"],
            expected_count=ds25["county_count"],
            origin=f"{short}跨年到 2025 后切换县级",
            year=2025,
        )
        q = query_of(page.url)
        if q.get("province") != [code]:
            case.skip("跨年切换后未保持目标省，跳过后续跨年选区检查")
            return case

        county = ds25["county_feature"]
        select_feature_by_search(page, county)
        verify_selected(
            case,
            page,
            level_key="county",
            province_code=code,
            feature=county,
            context=f"{short}2025 县级选中 {county['name']}",
            year=2025,
        )

        slide_year(page, 2024)
        wait_level_loaded(page, "county", "县级", year=2024)
        wait_detail_closed(page)
        q = query_of(page.url)
        case.check(q.get("year") == ["2024"], f"再次跨年到 2024 后 URL year=2024（实际 {page.url}）")
        case.check(q.get("level") == ["county"], f"跨年后保持 level=county（实际 {q.get('level')}）")
        case.check(q.get("province") == [code], f"跨年后保持 province={code}（实际 {q.get('province')}）")
        case.check("featureId" not in q, f"跨年后清除选中 featureId（实际 {page.url}）")
        case.check(page.locator(".detail").count() == 0, "跨年后关闭详情抽屉")
        case.check(
            page.locator(".map__units path.unit.is-selected").count() == 0,
            "跨年后清除地图高亮",
        )
        case.check(
            page.locator("#atlas-province").input_value() == code,
            f"跨年后省级下拉仍为 {ds24['province_name']}（实际 {page.locator('#atlas-province').input_value()!r}）",
        )
        actual_units = page.locator(".map__units path.unit").count()
        case.check(
            actual_units == ds24["county_count"],
            f"2024 年县级地图加载 {short} 的 {ds24['county_count']} 个单元（实际 {actual_units}）",
        )

        click_level(page, "prefecture")
        wait_level_loaded(page, "prefecture", "地级", year=2024)
        wait_detail_closed(page)
        verify_province_retained(
            case,
            page,
            level_key="prefecture",
            target_code=code,
            target_name=ds24["province_name"],
            expected_count=ds24["prefecture_count"],
            origin=f"{short}2024 跨年后切换地级",
            year=2024,
        )
    except Exception as exc:  # noqa: BLE001
        case.fail(f"执行异常 {type(exc).__name__}: {exc}")
    finally:
        if context:
            context.close()
    check_page_clean(case, log)
    return case


def scenario_rapid_switch(browser, site, datasets, code="510000", other_code="330000"):
    ds = datasets[code]
    short = ds["short_name"]
    case = Case(f"{short}({code}) 快速切换省份/层级/年份")
    log = PageLog()
    context = page = None
    try:
        context, page = make_page(browser, site.base_url, log)
        open_province_page(page, site.base_url, year=YEAR)
        click_province_on_map(page, short)
        click_level(page, "county")
        wait_level_loaded(page, "county", "县级", year=YEAR)
        wait_detail_closed(page)
        verify_province_retained(
            case,
            page,
            level_key="county",
            target_code=code,
            target_name=ds["province_name"],
            expected_count=ds["county_count"],
            origin=f"点击{short}后立即切换县级",
            year=YEAR,
        )

        page.evaluate(
            """() => {
              const find = (label) => [...document.querySelectorAll('.seg__btn')]
                .find((el) => (el.textContent || '').includes(label));
              for (const label of ['地级', '县级', '地级']) {
                const btn = find(label);
                if (btn) btn.click();
              }
            }"""
        )
        wait_level_loaded(page, "prefecture", "地级", year=YEAR)
        wait_detail_closed(page)
        verify_province_retained(
            case,
            page,
            level_key="prefecture",
            target_code=code,
            target_name=ds["province_name"],
            expected_count=ds["prefecture_count"],
            origin=f"{short}快速连续点击层级",
            year=YEAR,
        )

        slide_years_rapid(page, [2024, 2025, 2026])
        wait_level_loaded(page, "prefecture", "地级", year=YEAR)
        wait_detail_closed(page)
        page.wait_for_timeout(500)
        verify_province_retained(
            case,
            page,
            level_key="prefecture",
            target_code=code,
            target_name=ds["province_name"],
            expected_count=ds["prefecture_count"],
            origin=f"{short}快速连续切换年份",
            year=YEAR,
        )

        other_name = datasets[other_code]["province_name"]
        page.evaluate(
            """([first, last]) => {
              const sel = document.querySelector('#atlas-province');
              if (!sel) throw new Error('province select missing');
              for (const code of [first, last]) {
                sel.value = code;
                sel.dispatchEvent(new Event('change', {bubbles: true}));
              }
            }""",
            [other_code, code],
        )
        wait_level_loaded(page, "prefecture", "地级", province=code, year=YEAR)
        wait_detail_closed(page)
        page.wait_for_timeout(500)
        verify_province_retained(
            case,
            page,
            level_key="prefecture",
            target_code=code,
            target_name=ds["province_name"],
            expected_count=ds["prefecture_count"],
            origin=f"{short}快速连续切换省份（经{other_name}回到{ds['province_name']}）",
            year=YEAR,
        )
    except Exception as exc:  # noqa: BLE001
        case.fail(f"执行异常 {type(exc).__name__}: {exc}")
    finally:
        if context:
            context.close()
    check_page_clean(case, log)
    return case


def scenario_beijing_level_switch_and_national(browser, site, datasets, province_count, year=YEAR):
    ds = load_one(site, BEIJING, year=year)
    case = Case("北京(110000) 地级→省级保持北京与省级内明确全国入口")
    log = PageLog()
    context = page = None
    try:
        context, page = make_page(browser, site.base_url, log)
        page.goto(
            site.base_url + f"/atlas/?year={year}&level=prefecture&province={BEIJING}",
            wait_until="domcontentloaded",
            timeout=30000,
        )
        page.wait_for_selector(".atlas", timeout=15000)
        wait_level_loaded(page, "prefecture", "地级", province=BEIJING, year=year)
        click_level(page, "province")
        wait_level_loaded(page, "province", "省级", province=BEIJING, year=year)
        wait_detail_closed(page)
        verify_province_level_retained(
            case,
            page,
            target_code=BEIJING,
            target_name=ds["province_name"],
            expected_count=ds["province_single_count"],
            origin="北京地级→省级普通切换",
            year=year,
        )

        # 当前已处于北京单省省级视图：直接通过该级可见的既有省份选择器明确选“全国”。
        select = page.locator("#atlas-province")
        select.wait_for(state="visible", timeout=5000)
        all_option_text = page.locator("#atlas-province option[value='all']").first.text_content().strip()
        case.check(all_option_text == "全国", f"省级单省视图省份选择器明确提供“全国”选项（实际 {all_option_text!r}）")
        page.select_option("#atlas-province", "all")
        wait_level_loaded(page, "province", "省级", year=year)
        wait_detail_closed(page)
        q = query_of(page.url)
        case.check(q.get("level") == ["province"], f"省级单省明确选全国后 URL level=province（实际 {page.url}）")
        case.check("province" not in q, f"省级单省明确选全国后 URL 不带 province 参数（实际 {page.url}）")
        case.check("featureId" not in q, f"省级单省明确选全国后 URL 清除 featureId（实际 {page.url}）")
        case.check(page.locator("#atlas-province").count() == 0, "全国省级视图恢复隐藏省份选择器")
        national_units = page.locator(".map__units path.unit").count()
        case.check(
            national_units == province_count,
            f"省级单省明确选全国后加载全部 {province_count} 个省级单元（实际 {national_units}）",
        )
    except Exception as exc:  # noqa: BLE001
        case.fail(f"执行异常 {type(exc).__name__}: {exc}")
    finally:
        if context:
            context.close()
    check_page_clean(case, log)
    return case


def scenario_invalid_province_fallback(browser, site, province_count, year=YEAR):
    case = Case("非法省份参数回退全国总览")
    log = PageLog()
    context = page = None
    try:
        context, page = make_page(browser, site.base_url, log)
        page.goto(
            site.base_url + f"/atlas/?year={year}&level=province&province=not-a-code",
            wait_until="domcontentloaded",
            timeout=30000,
        )
        page.wait_for_selector(".atlas", timeout=15000)
        wait_level_loaded(page, "province", "省级", year=year)
        wait_detail_closed(page)
        q = query_of(page.url)
        case.check(q.get("level") == ["province"], f"非法省回退后 URL level=province（实际 {page.url}）")
        case.check("province" not in q, f"非法省回退后 URL 移除 province 参数（实际 {page.url}）")
        case.check("featureId" not in q, f"非法省回退后 URL 清除 featureId（实际 {page.url}）")
        units = page.locator(".map__units path.unit").count()
        case.check(
            units == province_count,
            f"非法省回退后加载全部 {province_count} 个省级单元（实际 {units}）",
        )
    except Exception as exc:  # noqa: BLE001
        case.fail(f"执行异常 {type(exc).__name__}: {exc}")
    finally:
        if context:
            context.close()
    check_page_clean(case, log)
    return case


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default=None,
        help="reuse an existing loopback preview (e.g. http://127.0.0.1:8912); "
             "omit to start a throw-away isolated server serving dist/",
    )
    parser.add_argument("--headed", action="store_true", help="run Chromium headed")
    parser.add_argument("--slow-mo", type=int, default=0, help="Playwright slow_mo milliseconds")
    parser.add_argument("--no-sandbox", action="store_true", help="pass --no-sandbox to Chromium")
    parser.add_argument(
        "--dist",
        type=Path,
        default=None,
        help="dist directory for the isolated server (e.g. a temporary Vite build); "
             "default <project>/dist",
    )
    args = parser.parse_args()

    try:
        if args.base_url:
            site = IsolatedSite(reuse_base_url=args.base_url, review_token="not-used")
        else:
            site = IsolatedSite(dist=args.dist.resolve() if args.dist else None)
        with site:
            try:
                status, health = harness.http_json(f"{site.base_url}/__ctamap/health", timeout=8)
                if status != 200 or health.get("service") != "ctamap-local-preview":
                    raise harness.HarnessError(f"健康检查异常: {status} {health!r}")
            except (OSError, URLError, ValueError, harness.HarnessError) as exc:
                print(f"BLOCKED 预览服务不可用 ({site.base_url}): {exc}")
                return 2
            datasets, province_count = load_expected(site)
            print(f"预览地址: {site.base_url}")
            print(f"目标省: " + ", ".join(
                f"{datasets[code]['province_name']}({code})" for code in TARGET_CODES
            ))
            print(f"预期基数: 省级 {province_count}，" + "；".join(
                f"{datasets[code]['short_name']} 县级 {datasets[code]['county_count']} / 地级 {datasets[code]['prefecture_count']}"
                for code in TARGET_CODES
            ))

            cases = []
            with sync_playwright() as playwright:
                launch_args = ["--disable-background-networking"]
                if args.no_sandbox:
                    launch_args.append("--no-sandbox")
                browser = playwright.chromium.launch(
                    headless=not args.headed,
                    slow_mo=args.slow_mo,
                    args=launch_args,
                )
                try:
                    for code in TARGET_CODES:
                        print(f"\n=== {datasets[code]['short_name']}({code}) 直接切换地级 ===")
                        cases.append(scenario_direct_switch(browser, site, datasets, code))
                    for code in TARGET_CODES:
                        print(f"\n=== {datasets[code]['short_name']}({code}) 县级流程与选区/URL 联动 ===")
                        cases.append(scenario_county_flow(browser, site, datasets, province_count, code))
                    print("\n=== 四川(510000) 跨年保持省份与选区清除 ===")
                    cases.append(scenario_cross_year(browser, site, datasets, "510000"))
                    print("\n=== 四川(510000) 快速切换省份/层级/年份 ===")
                    cases.append(scenario_rapid_switch(browser, site, datasets, "510000", "330000"))
                    print("\n=== 北京(110000) 地级→省级保持北京与明确全国入口 ===")
                    cases.append(scenario_beijing_level_switch_and_national(browser, site, datasets, province_count))
                    print("\n=== 非法省份参数回退全国总览 ===")
                    cases.append(scenario_invalid_province_fallback(browser, site, province_count))
                finally:
                    browser.close()

            failed = [case for case in cases if case.failures]
            print("\n=== 汇总 ===")
            total_checks = sum(len(case.results) for case in cases)
            failed_checks = sum(len(case.failures) for case in cases)
            skipped_checks = sum(len(case.skipped) for case in cases)
            for case in cases:
                status = "FAIL" if case.failures else "PASS"
                print(f"{status} {case.name} ({len(case.results) - len(case.failures)}/{len(case.results)} 通过)")
                for message in case.failures:
                    print(f"   - {message}")
            print(f"总计: {total_checks - failed_checks}/{total_checks} 通过，失败 {failed_checks}，跳过 {skipped_checks}")

            if failed:
                print("结果: FAIL（已复现/存在缺陷，或修复未达到预期）")
                return 1
            print("结果: PASS（点击省级地图后切换县/地级保持该省，省级普通切层保留明确省，明确全国与非法省回退、选区与 URL 联动正常）")
            return 0
    except (harness.HarnessError, RuntimeError, PlaywrightError) as exc:
        print(f"BLOCKED {type(exc).__name__}: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
