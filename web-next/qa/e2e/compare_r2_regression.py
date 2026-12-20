#!/usr/bin/env python3
"""Minimal Compare R2 browser regressions for the normal qa/e2e runner.

Extracted from the older independent Compare R2/followup harness without
copying its source snapshot or dependency directory links.  The module is imported by
``qa/e2e/run_e2e.py`` and registered as four focused scenarios:

  compare_r2_focus_failure
  compare_r2_real_cancel
  compare_r2_late_answer
  compare_r2_two_year_export

It reuses the existing ``run_e2e.py`` isolated server/browser plumbing and
``unit_export.py`` format validators.  All endpoint paths are relative to the
caller-provided loopback base URL; fixture values come from
``qa/e2e/fixtures/compare_r2_targets.json`` or the JSON file named by
``CTAMAP_COMPARE_R2_FIXTURE``.  No old local preview path or test-only source
copy is referenced here.

The single canonical failure hint for Compare focus failures is the current
``COMPARE_LOAD_FAILED_HINT`` text stored in the fixture as
``labels.focus_failed`` (当前语义：请重试，底图与十段线仍可查看), not the retired
R2 copy.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import unit_export as ue

FIXTURE_ENV = "CTAMAP_COMPARE_R2_FIXTURE"
DEFAULT_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "compare_r2_targets.json"
SCHEMA = "ctamap.compare_r2_e2e_fixture.v1"
EXPECTED_SYNTHETIC_ROOT_VERSION = "607edb86a23be7a2097958dec4cb9a993cdfc461ec49fea3b037d5ac86a1baab"
EXPECTED_SYNTHETIC_ROOT_INDEX_SHA256 = "bd7fa7ec307252ee2c5ba6853a5acb233a618e4d8a07a55df08224c69ee451a8"
EXPECTED_TARGET_GEOMETRY_SHA256 = "428836fc3ff0a7556842cc3f601e12e76dead04afa4ca4ef0d5b4b0a0f08e0ab"
EXPECTED_TARGET_POINT_COUNT = 3608
EXPECTED_FOCUS_HINT = "请重试，底图与十段线仍可查看"
EXPECTED_PRECISION_LABEL = "局部原始精度"
REBUILD_COMMAND = "python -B qa/e2e/fixtures/build_compare_r2_synthetic_fixture.py --out <new-empty-dir>"

_E2E = None

SNAP_JS = r"""() => {
  const txt = el => (el?.textContent || '').replace(/\s+/g, ' ').trim();
  const hash = s => { let h = 2166136261; for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619) } return (h >>> 0).toString(16) };
  const svgs = [...document.querySelectorAll('svg.map-layer')];
  const layerInfo = svgs.map((s, i) => {
    const paths = [...s.querySelectorAll(':scope > path')];
    const ds = paths.map(p => p.getAttribute('d') || '');
    const maritime = [...s.querySelectorAll('.maritime-layer path')];
    return {
      side: i, count: paths.length,
      d_hash: hash(ds.join('|')), d_total_len: ds.reduce((a, b) => a + b.length, 0),
      titles: paths.map(p => txt(p.querySelector('title'))),
      maritime_count: maritime.length,
      maritime_style: maritime[0] ? { stroke: getComputedStyle(maritime[0]).stroke, fill: getComputedStyle(maritime[0]).fill, dash: getComputedStyle(maritime[0]).strokeDasharray } : null
    }
  });
  return {
    url: location.href,
    tags: [...document.querySelectorAll('.year-tag')].map(txt),
    precisionLines: [...document.querySelectorAll('.precision-line')].map(el => ({
      attr: el.getAttribute('data-precision'), text: txt(el),
      drawnCount: txt(el.querySelector('[data-count="drawn"]')),
      focusNote: txt(el.querySelector('[data-focus-note]')),
      chip: txt(el.querySelector('.precision-chip'))
    })),
    tagPrecisions: [...document.querySelectorAll('.year-tag')].map(el => el.getAttribute('data-precision') || ''),
    focusNotes: [...document.querySelectorAll('[data-focus-note]')].map(txt),
    layers: layerInfo,
    mask: !!document.querySelector('.map-status'),
    mapStatusText: txt(document.querySelector('.map-status')),
    alertText: txt(document.querySelector('.error')),
    selected: txt(document.querySelector('.details .selected-name')),
    details: txt(document.querySelector('.details')).slice(0, 700),
    dialogOpen: !!document.querySelector('.re-dialog'),
    dialogContext: txt(document.querySelector('.re-dialog .re-context')),
    dialogStatus: txt(document.querySelector('.re-dialog .re-status')),
    splitValue: document.querySelector('.split-input')?.getAttribute('aria-valuenow') || '',
    splitLeft: [...document.querySelectorAll('[role=slider]')].map(el => el.getAttribute('aria-valuenow'))
  };
}"""

WAIT_PAIR_JS = r"""(spec) => {
  const svgs = [...document.querySelectorAll('svg.map-layer')];
  if (svgs.length !== 2) return false;
  const counts = svgs.map(s => s.querySelectorAll(':scope > path').length);
  if (document.querySelector('.map-status')) return false;
  if (spec.counts && (counts[0] !== spec.counts[0] || counts[1] !== spec.counts[1])) return false;
  if (spec.years) {
    const tags = [...document.querySelectorAll('.year-tag')].map(e => (e.textContent || ''));
    if (!tags[0] || !tags[0].includes(String(spec.years[0]))) return false;
    if (!tags[1] || !tags[1].includes(String(spec.years[1]))) return false;
  }
  return counts[0] > 0 && counts[1] > 0;
}"""

EARLY_HELD_JS = r"""(spec) => {
  const svgs = [...document.querySelectorAll('svg.map-layer')];
  if (svgs.length !== 2) return false;
  const counts = svgs.map(s => s.querySelectorAll(':scope > path').length);
  const tags = [...document.querySelectorAll('.year-tag')].map(e => e.textContent || '');
  return counts[1] > 0 && counts[1] === spec.right_count &&
    Boolean(tags[1] && tags[1].includes(spec.right)) &&
    Boolean(window.__wb && window.__wb.underlyingDone);
}"""

# Test-only fetch wrapper: real server response is fetched immediately but its
# delivery is held until released (ignoring abort) to exercise Compare's
# requestNumber sequence gate without fabricating response data.
LATE_ANSWER_WRAPPER_JS = r"""(() => {
  const realFetch = window.fetch.bind(window);
  window.__wb = { heldUrl: null, underlyingDone: false, delivered: false, released: false, calls: [] };
  let didHold = false;
  window.__wbRelease = () => { window.__wb.released = true; if (window.__wb._resolve) window.__wb._resolve(); };
  window.fetch = async (input, init = {}) => {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    window.__wb.calls.push(url);
    if (!didHold && url.includes('/api/native-features?') && url.includes('year=__HOLD_YEAR__')) {
      didHold = true;
      window.__wb.heldUrl = url;
      const realInit = Object.assign({}, init);
      delete realInit.signal;
      const resp = await realFetch(input, realInit);
      window.__wb.underlyingDone = true;
      return await new Promise((resolve) => {
        window.__wb._resolve = () => { window.__wb.delivered = true; resolve(resp); };
        if (window.__wb.released) window.__wb._resolve();
      });
    }
    return realFetch(input, init);
  };
})();"""


def _e2e():
    if _E2E is None:
        raise RuntimeError("compare_r2_regression.register(run_e2e_module) was not called")
    return _E2E


def bound_page_timeouts(page):
    """Keep every browser wait/action bounded in the long-lived normal runner."""
    page.set_default_timeout(30000)
    page.set_default_navigation_timeout(30000)


def release_pending_route(held):
    """Abort a deliberately held sync route during finally cleanup (bounded)."""
    route = held.pop("route", None) if isinstance(held, dict) else None
    if route is not None:
        try:
            route.abort()
        except Exception:
            pass


def _scenario_items():
    return [
        ("compare_r2_focus_failure", scenario_focus_failure),
        ("compare_r2_real_cancel", scenario_real_cancel),
        ("compare_r2_late_answer", scenario_late_answer),
        ("compare_r2_two_year_export", scenario_two_year_export),
    ]


def register(e2e_module):
    """Bind helpers from run_e2e.py and return the optional scenario list."""
    global _E2E
    _E2E = e2e_module
    return _scenario_items()


def selected_scenarios(args):
    """Only run these optional scenarios when explicitly selected/configured.

    Default ``run_e2e.py`` (no ``--only`` and no explicit
    ``CTAMAP_COMPARE_R2_FIXTURE``) keeps its original behavior and never touches
    the optional Compare R2 scenarios or their synthetic fixture.
    """
    only = [str(item).strip() for item in (getattr(args, "only", None) or []) if str(item).strip()]
    items = _scenario_items()
    if only:
        wanted = set(only)
        return [(name, fn) for name, fn in items if name in wanted]
    if os.environ.get(FIXTURE_ENV, "").strip():
        return items
    return []


def load_fixture(path=None):
    candidate = Path(path) if path else Path(os.environ.get(FIXTURE_ENV) or DEFAULT_FIXTURE)
    data = json.loads(candidate.read_text(encoding="utf-8"))
    if data.get("schema") != SCHEMA:
        raise ValueError(f"unexpected compare R2 fixture schema: {data.get('schema')!r}")
    for key in ("years", "scope", "target", "counts_by_year", "labels", "export_formats"):
        if key not in data:
            raise ValueError(f"compare R2 fixture missing {key!r}: {candidate}")
    if sorted(data["export_formats"]) != sorted(ue.FORMAT_ORDER):
        raise ValueError(f"compare R2 fixture export_formats must match unit_export.FORMAT_ORDER: {candidate}")
    return data


def _preflight_error(message):
    return RuntimeError(
        f"compare_r2 preflight failed: {message}. "
        f"Expected pinned synthetic root {EXPECTED_SYNTHETIC_ROOT_VERSION}; "
        f"rebuild/configure the local synthetic fixture via `{REBUILD_COMMAND}` "
        "and set CTAMAP_NATIVE_ROOT / CTAMAP_PATHS_FILE (do not use old local preview or public site)."
    )


def validate_fixture_pin(fixture):
    synthetic = fixture.get("synthetic_fixture") if isinstance(fixture.get("synthetic_fixture"), dict) else {}
    if synthetic.get("root_version") != EXPECTED_SYNTHETIC_ROOT_VERSION:
        raise _preflight_error(f"fixture synthetic_fixture.root_version={synthetic.get('root_version')!r}")
    if synthetic.get("root_index_sha256") != EXPECTED_SYNTHETIC_ROOT_INDEX_SHA256:
        raise _preflight_error(f"fixture synthetic_fixture.root_index_sha256={synthetic.get('root_index_sha256')!r}")
    labels = fixture.get("labels") if isinstance(fixture.get("labels"), dict) else {}
    if labels.get("focus_failed") != EXPECTED_FOCUS_HINT:
        raise _preflight_error(f"fixture focus hint={labels.get('focus_failed')!r}")
    if labels.get("precision") != EXPECTED_PRECISION_LABEL:
        raise _preflight_error(f"fixture precision label={labels.get('precision')!r}")
    if list(fixture.get("export_formats", [])) != list(ue.FORMAT_ORDER):
        raise _preflight_error("fixture export_formats mismatch")
    years = fixture.get("years") if isinstance(fixture.get("years"), dict) else {}
    left, right = int(years.get("left")), int(years.get("right"))
    scope = fixture.get("scope") if isinstance(fixture.get("scope"), dict) else {}
    level, province = str(scope.get("level") or ""), str(scope.get("province") or "")
    if not level or not re.fullmatch(r"\d{6}", province):
        raise _preflight_error(f"fixture scope invalid: {scope!r}")
    for year in (left, right):
        spec = year_target_spec(fixture, year)
        if str(spec.get("geometry_sha256") or "") != EXPECTED_TARGET_GEOMETRY_SHA256:
            raise _preflight_error(f"fixture geometry_sha256 mismatch for {year}")
        if int(spec.get("point_count") or 0) != EXPECTED_TARGET_POINT_COUNT:
            raise _preflight_error(f"fixture point_count mismatch for {year}")
    return {
        "root_version": EXPECTED_SYNTHETIC_ROOT_VERSION,
        "root_index_sha256": EXPECTED_SYNTHETIC_ROOT_INDEX_SHA256,
        "left": left,
        "right": right,
        "level": level,
        "province": province,
    }


def validate_meta_payload(fixture, status, payload):
    if status != 200 or not isinstance(payload, dict) or payload.get("ok") is not True:
        raise _preflight_error(f"/api/native-features-meta unavailable (status={status})")
    if payload.get("rootVersion") != EXPECTED_SYNTHETIC_ROOT_VERSION:
        raise _preflight_error(
            f"/api/native-features-meta rootVersion={payload.get('rootVersion')!r} != {EXPECTED_SYNTHETIC_ROOT_VERSION}"
        )
    if payload.get("rootIndexSha256") not in (None, EXPECTED_SYNTHETIC_ROOT_INDEX_SHA256):
        raise _preflight_error(f"/api/native-features-meta rootIndexSha256={payload.get('rootIndexSha256')!r}")
    if payload.get("fullCoverage") is not False or payload.get("partial") is not True or payload.get("previewOnly") is not True:
        raise _preflight_error(
            "endpoint meta must be preview-only partial: "
            f"fullCoverage={payload.get('fullCoverage')!r} partial={payload.get('partial')!r} previewOnly={payload.get('previewOnly')!r}"
        )
    coverage = payload.get("coverage")
    if not isinstance(coverage, dict):
        raise _preflight_error("endpoint meta lacks coverage object")
    if coverage.get("complete") is not False or coverage.get("fullCoverage") is not False or coverage.get("notNationwide") is not True:
        raise _preflight_error(f"endpoint coverage flags invalid: {coverage!r}")
    years = coverage.get("years") if isinstance(coverage.get("years"), list) else []
    levels = coverage.get("levels") if isinstance(coverage.get("levels"), list) else []
    provinces = coverage.get("provinces") if isinstance(coverage.get("provinces"), list) else []
    scope_ids = coverage.get("scopeIds") if isinstance(coverage.get("scopeIds"), list) else []
    years_info = fixture.get("years") if isinstance(fixture.get("years"), dict) else {}
    scope_info = fixture.get("scope") if isinstance(fixture.get("scope"), dict) else {}
    left, right = int(years_info.get("left")), int(years_info.get("right"))
    level, province = str(scope_info.get("level") or ""), str(scope_info.get("province") or "")
    for year in (left, right):
        scope_id = f"{year}/{level}/{province}"
        if year not in [int(y) for y in years if str(y).lstrip("-").isdigit()]:
            raise _preflight_error(f"endpoint coverage years lacks {year}")
        if level not in levels:
            raise _preflight_error(f"endpoint coverage levels lacks {level!r}")
        if province not in provinces:
            raise _preflight_error(f"endpoint coverage provinces lacks {province!r}")
        if scope_id not in scope_ids:
            raise _preflight_error(f"endpoint coverage scopeIds lacks {scope_id!r}")
    return {
        "root_version": EXPECTED_SYNTHETIC_ROOT_VERSION,
        "root_index_sha256": EXPECTED_SYNTHETIC_ROOT_INDEX_SHA256,
        "coverage_mode": str(coverage.get("mode") or ""),
        "years": [int(y) for y in years],
        "scopeIds": list(scope_ids),
    }


def preflight(site):
    """Verify loopback endpoint rootVersion/coverage and pinned fixture before browser start."""
    parsed = urlsplit(str(getattr(site, "base_url", "")))
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise _preflight_error(f"non-loopback base URL refused: {getattr(site, 'base_url', '')!r}")
    fixture = load_fixture()
    fixture_info = validate_fixture_pin(fixture)
    status, payload = site.request("GET", "/api/native-features-meta", timeout=20)
    meta_info = validate_meta_payload(fixture, status, payload)
    details = {**fixture_info, **meta_info}
    print(
        "[compare_r2] preflight PASS "
        f"rootVersion={details['root_version']} coverage={details['coverage_mode']} "
        f"years={details['years']} scopeIds={details['scopeIds']}",
        flush=True,
    )
    return details


def compare_path(fixture, left, right, *, province=None):
    scope = fixture["scope"]
    query = urlencode([
        ("year", int(left)),
        ("to", int(right)),
        ("province", scope["province"] if province is None else province),
        ("level", scope["level"]),
    ])
    return f"/compare/?{query}"


def count_for_year(fixture, year):
    counts = fixture["counts_by_year"]
    if str(year) not in counts:
        raise ValueError(f"compare R2 fixture has no expected count for year {year}")
    return int(counts[str(year)])


def counts_for_years(fixture, years):
    return [count_for_year(fixture, year) for year in years]


def year_target_spec(fixture, year):
    target = fixture["target"]
    by_year = target.get("by_year") if isinstance(target.get("by_year"), dict) else {}
    merged = dict(target)
    merged.update(by_year.get(str(year), {}))
    return merged


def target_name_for(fixture, year):
    return str(year_target_spec(fixture, year)["name"])


def target_code_for(fixture, year):
    return str(year_target_spec(fixture, year)["code"])


def find_target_path_index(titles, fixture, year):
    name = target_name_for(fixture, year)
    code = target_code_for(fixture, year)
    matches = [index for index, title in enumerate(titles) if name in str(title) and code in str(title)]
    if len(matches) != 1:
        raise AssertionError(f"expected one visible target path for {name}/{code}, got {matches}: titles={titles[:20]}")
    return matches[0]


def count_geometry_points(geometry):
    points = 0

    def walk(coords):
        nonlocal points
        if isinstance(coords, list):
            if len(coords) >= 2 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in coords[:2]):
                if -180 <= coords[0] <= 180 and -90 <= coords[1] <= 90:
                    points += 1
            else:
                for item in coords:
                    walk(item)

    if isinstance(geometry, dict):
        if geometry.get("type") in ("Polygon", "MultiPolygon"):
            walk(geometry.get("coordinates"))
        elif geometry.get("type") == "GeometryCollection":
            for item in geometry.get("geometries") or []:
                points += count_geometry_points((item or {}).get("coordinates"))
    return points


def geometry_sha256(geometry):
    encoded = json.dumps(geometry, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def fetch_native_source(base, fixture, year):
    scope = fixture["scope"]
    url = base.rstrip("/") + "/api/native-features?" + urlencode([
        ("year", int(year)),
        ("level", scope["level"]),
        ("province", scope["province"]),
    ])
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict) or payload.get("type") != "FeatureCollection" or not isinstance(payload.get("features"), list):
        raise AssertionError(f"unexpected /api/native-features payload for {year}: {type(payload)!r}")
    if str(payload.get("precision", "")).strip().lower() != "native":
        raise AssertionError(f"/api/native-features precision for {year} is not native: {payload.get('precision')!r}")
    name = target_name_for(fixture, year)
    code = target_code_for(fixture, year)
    matches = []
    for feature in payload["features"]:
        props = feature.get("properties") if isinstance(feature, dict) else None
        if isinstance(props, dict) and str(props.get("name")) == name and str(props.get("code")) == code:
            matches.append(feature)
    if len(matches) != 1:
        raise AssertionError(f"expected one source feature for {name}/{code} in {year}, got {len(matches)}")
    return matches[0], payload


def validate_source_feature(source, fixture, year):
    spec = year_target_spec(fixture, year)
    scope = fixture["scope"]
    raw_props = source.get("properties") if isinstance(source, dict) else None
    if not isinstance(raw_props, dict):
        raise AssertionError(f"source feature for {year} lacks properties")
    props = ue.clean_properties(raw_props)
    if str(props.get("name")) != str(spec["name"]) or str(props.get("code")) != str(spec["code"]):
        raise AssertionError(f"source identity mismatch for {year}: {props.get('name')!r}/{props.get('code')!r}")
    if str(props.get("level")) != str(scope["level"]):
        raise AssertionError(f"source level mismatch for {year}: {props.get('level')!r}")
    if str(props.get("provinceCode")) != str(scope["province"]):
        raise AssertionError(f"source province mismatch for {year}: {props.get('provinceCode')!r}")
    if str(props.get("year")) != str(year):
        raise AssertionError(f"source year mismatch for {year}: {props.get('year')!r}")
    if spec.get("properties") is not None and props != spec["properties"]:
        raise AssertionError(f"source properties differ from exact fixture for {year}: {props!r}")
    if spec.get("feature_id") is not None and str(props.get("featureId")) != str(spec["feature_id"]):
        raise AssertionError(f"source featureId differs from exact fixture for {year}: {props.get('featureId')!r}")
    points = count_geometry_points(source.get("geometry"))
    if spec.get("point_count") is not None and points != int(spec["point_count"]):
        raise AssertionError(f"source point count {points} != fixture {spec['point_count']} for {year}")
    digest = geometry_sha256(source.get("geometry"))
    if spec.get("geometry_sha256") is not None and digest != spec["geometry_sha256"]:
        raise AssertionError(f"source geometry digest {digest} != fixture {spec['geometry_sha256']} for {year}")
    return {"properties": props, "point_count": points, "geometry_sha256": digest}


def snapshot(page):
    return page.evaluate(SNAP_JS)


def wait_compare_pair(page, *, years=None, counts=None, timeout=20000):
    page.wait_for_function(
        WAIT_PAIR_JS,
        arg={
            "counts": [int(value) for value in counts] if counts is not None else None,
            "years": [str(value) for value in years] if years is not None else None,
        },
        timeout=timeout,
    )


def move_split(page, key):
    expected = "100" if key == "End" else "0"
    slider = page.locator(".split-input")
    slider.focus()
    slider.press(key)
    page.wait_for_function(
        "(value) => document.querySelector('.split-input')?.getAttribute('aria-valuenow') === value",
        arg=expected,
        timeout=5000,
    )


def click_target_on_side(page, side, fixture, year):
    layer = page.locator("svg.map-layer").nth(side)
    titles = layer.locator(":scope > path").evaluate_all(
        "els => els.map(e => (e.querySelector('title')?.textContent || '').trim())"
    )
    index = find_target_path_index(titles, fixture, year)
    layer.locator(":scope > path").nth(index).click(timeout=8000)
    return titles[index]


def _compared_year_query_value(url, key):
    values = parse_qs(urlsplit(url).query).get(key) or [""]
    return values[0]


def scenario_focus_failure(page, r, log, ctx):
    """503 focus failure keeps the already drawn layer, labels, and paths."""
    e2e = _e2e()
    bound_page_timeouts(page)
    base = e2e.ctx_base(ctx)
    fixture = load_fixture()
    left = int(fixture["years"]["left"])
    right = int(fixture["years"]["right"])
    scope = fixture["scope"]
    counts_left = count_for_year(fixture, left)
    counts_right = count_for_year(fixture, right)
    expected_precision_key = "partial"
    focus_hint = fixture["labels"]["focus_failed"]
    focus_requests = []

    def handler(route, request):
        parsed = urlsplit(request.url)
        query = parse_qs(parsed.query)
        if parsed.path == "/api/native-features" and query.get("featureId"):
            focus_requests.append({"url": request.url, "featureId": query["featureId"][0]})
            route.fulfill(
                status=503,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=json.dumps({"error": "injected focus failure", "code": "focus_failed_test"}),
            )
            return
        route.continue_()

    page.route("**/api/native-features*", handler)
    for side, side_year, split_key in ((0, left, "End"), (1, right, "Home")):
        focus_requests.clear()
        r.step(f"打开 Compare 地级两年视图（{left}/{right}）并等待两层；侧 {side} 点击目标后注入焦点 503")
        response = page.goto(
            base + compare_path(fixture, left, right, province=scope["dense_province"]),
            wait_until="domcontentloaded",
            timeout=30000,
        )
        r.check(response is not None and response.status == 200, f"compare status {response.status if response else None}")
        wait_compare_pair(page, years=[left, right], counts=[counts_left, counts_right], timeout=20000)
        base_snap = snapshot(page)
        r.check(
            base_snap["layers"][0]["count"] == counts_left and base_snap["layers"][1]["count"] == counts_right,
            f"base pair counts unexpected: {[base_snap['layers'][0]['count'], base_snap['layers'][1]['count']]}",
        )
        r.check(
            all(key == expected_precision_key for key in base_snap["tagPrecisions"]),
            f"base tags lack precision state {expected_precision_key!r}: {base_snap['tagPrecisions']!r}",
        )
        move_split(page, split_key)
        click_target_on_side(page, side, fixture, side_year)
        deadline = time.monotonic() + 8
        note_snap = snapshot(page)
        while time.monotonic() < deadline:
            note_snap = snapshot(page)
            if focus_requests and note_snap["precisionLines"][side]["focusNote"]:
                break
            page.wait_for_timeout(100)
        line = note_snap["precisionLines"][side]
        other = note_snap["precisionLines"][1 - side]
        side_count = count_for_year(fixture, side_year)
        r.check(
            len(focus_requests) >= 1
            and all(str(side_year) == _compared_year_query_value(item["url"], "year") for item in focus_requests),
            f"focus requests missing or wrong year: {focus_requests!r}",
        )
        expected_feature_id = year_target_spec(fixture, side_year).get("feature_id")
        if expected_feature_id is not None:
            r.check(
                any(item["featureId"] == str(expected_feature_id) for item in focus_requests),
                f"focus request featureId mismatch: expected {expected_feature_id!r}, got {focus_requests!r}",
            )
        r.check(
            focus_hint in line["focusNote"],
            f"focusNote lacks current COMPARE_LOAD_FAILED_HINT {focus_hint!r}: {line['focusNote']!r}",
        )
        r.check(
            note_snap["layers"][0]["count"] == base_snap["layers"][0]["count"]
            and note_snap["layers"][1]["count"] == base_snap["layers"][1]["count"],
            f"visible layer counts changed after 503 focus failure: "
            f"{[base_snap['layers'][0]['count'], base_snap['layers'][1]['count']]} -> "
            f"{[note_snap['layers'][0]['count'], note_snap['layers'][1]['count']]}",
        )
        r.check(
            note_snap["layers"][0]["d_hash"] == base_snap["layers"][0]["d_hash"]
            and note_snap["layers"][1]["d_hash"] == base_snap["layers"][1]["d_hash"],
            f"visible layer paths changed after 503 focus failure: "
            f"{[base_snap['layers'][0]['d_hash'], base_snap['layers'][1]['d_hash']]} -> "
            f"{[note_snap['layers'][0]['d_hash'], note_snap['layers'][1]['d_hash']]}",
        )
        r.check(
            line["attr"] == expected_precision_key and line["drawnCount"] == f"{side_count} 条",
            f"clicked side precision line downgraded/changed: attr={line['attr']!r} drawn={line['drawnCount']!r} text={line['text']!r}",
        )
        r.check(
            other["attr"] == expected_precision_key and other["text"] == base_snap["precisionLines"][1 - side]["text"],
            f"other side precision line changed: before={base_snap['precisionLines'][1 - side]['text']!r} after={other['text']!r}",
        )
        r.check(not note_snap["mask"], f"unexpected full-map status mask after focus 503: {note_snap['mapStatusText']!r}")
        r.check(not log.page_errors, f"pageerror after focus 503: {log.page_errors[:3]}")
        target_name = target_name_for(fixture, side_year)
        target_code = target_code_for(fixture, side_year)
        r.check(
            target_name in note_snap["selected"] and target_code in note_snap["selected"],
            f"selected feature not retained after focus 503: {note_snap['selected']!r}",
        )


def scenario_real_cancel(page, r, log, ctx):
    """Real browser cancellation yields ERR_ABORTED and leaves the swapped pair final.

    Only the first matching year request is held pending; every other native
    request is continued immediately so the next-year switch (and any burst of
    follow-up switches) is never blocked by the pending route.  A finally block
    aborts the still-pending route so a failed assertion cannot hang cleanup.
    """
    e2e = _e2e()
    bound_page_timeouts(page)
    base = e2e.ctx_base(ctx)
    fixture = load_fixture()
    left = int(fixture["years"]["left"])
    right = int(fixture["years"]["right"])
    scope = fixture["scope"]
    counts_left = count_for_year(fixture, left)
    counts_right = count_for_year(fixture, right)
    failures = []
    page.on("requestfailed", lambda request: failures.append({"url": request.url, "failure": request.failure}))
    held = {"url": None, "route": None, "post_hold": []}

    def handler(route, request):
        parsed = urlsplit(request.url)
        query = parse_qs(parsed.query)
        if parsed.path == "/api/native-features" and query.get("year") == [str(left)] and held["url"] is None:
            held["url"] = request.url
            held["route"] = route
            # Deliberately leave only this request pending; it must be canceled
            # by the page's AbortController when the year switch runs.
            return
        if held["url"] is not None:
            held["post_hold"].append(request.url)
        route.continue_()

    page.route("**/api/native-features*", handler)
    r.step(f"打开 Compare（{left}/{right}）并挂起首个 year={left} native 请求（其余请求立即放行）")
    try:
        response = page.goto(
            base + compare_path(fixture, left, right),
            wait_until="domcontentloaded",
            timeout=30000,
        )
        r.check(response is not None and response.status == 200, f"compare status {response.status if response else None}")
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and not held["url"]:
            page.wait_for_timeout(50)
        r.check(bool(held["url"]), f"未观察到首个 year={left} native 请求: {held['url']!r}")
        r.check(held["route"] is not None, "pending route object was not captured")
        r.step("点击交换按钮，等待换年完成并核对真实取消事件与最终状态")
        page.locator(".swap-button").click(timeout=5000)
        wait_compare_pair(
            page,
            years=[right, left],
            counts=[counts_right, counts_left],
            timeout=20000,
        )
        page.wait_for_timeout(500)
        snap = snapshot(page)
        r.check(
            bool(held["post_hold"]),
            f"pending route 未放行下一次换年的 native 请求（可能被阻塞）: {held['post_hold']!r}",
        )
        aborted = [item for item in failures if "/api/native-features" in item["url"]]
        r.check(
            any(
                "ABORT" in str(item.get("failure", "")).upper() and f"year={left}" in item["url"]
                for item in aborted
            ),
            f"未记录真实 ERR_ABORTED 取消事件: {aborted!r}",
        )
        r.check(
            snap["layers"][0]["count"] == counts_right and snap["layers"][1]["count"] == counts_left,
            f"swapped pair counts unexpected: {[snap['layers'][0]['count'], snap['layers'][1]['count']]}",
        )
        r.check(
            str(right) in snap["tags"][0]
            and str(left) in snap["tags"][1]
            and f"year={right}" in snap["url"]
            and f"to={left}" in snap["url"],
            f"swapped final state unexpected: tags={snap['tags']!r} url={snap['url']!r}",
        )
        r.check(not log.page_errors, f"pageerror after real cancel/swap: {log.page_errors[:3]}")
    finally:
        release_pending_route(held)


def scenario_late_answer(page, r, log, ctx):
    """A late real response delivered to JS is discarded by requestNumber."""
    e2e = _e2e()
    bound_page_timeouts(page)
    base = e2e.ctx_base(ctx)
    fixture = load_fixture()
    left = int(fixture["years"]["left"])
    right = int(fixture["years"]["right"])
    switch_year = int(fixture["years"].get("late_switch_left", right))
    scope = fixture["scope"]
    counts_right = count_for_year(fixture, right)
    page.add_init_script(LATE_ANSWER_WRAPPER_JS.replace('__HOLD_YEAR__', str(left)))
    r.step(f"打开 Compare（{left}/{right}），真实取回但暂缓交付 year={left} 响应")
    try:
        response = page.goto(
            base + compare_path(fixture, left, right),
            wait_until="domcontentloaded",
            timeout=30000,
        )
        r.check(response is not None and response.status == 200, f"compare status {response.status if response else None}")
        page.wait_for_function(
            EARLY_HELD_JS,
            arg={"left": str(left), "right": str(right), "right_count": counts_right},
            timeout=15000,
        )
        early = snapshot(page)
        wb_early = page.evaluate("() => ({heldUrl: window.__wb.heldUrl, underlyingDone: window.__wb.underlyingDone, delivered: window.__wb.delivered})")
        r.check(
            early["layers"][1]["count"] == counts_right and early["layers"][0]["count"] == 0,
            f"early held state counts unexpected: {[early['layers'][0]['count'], early['layers'][1]['count']]}",
        )
        r.check(
            str(right) in early["tags"][1] and "加载中" in early["tags"][0],
            f"early held state tags unexpected: {early['tags']!r}",
        )
        r.check(
            bool(wb_early["underlyingDone"]) and f"year={left}" in str(wb_early["heldUrl"]),
            f"held response did not finish at real server: {wb_early!r}",
        )
        r.step(f"把左侧年份切换到 {switch_year}，等待新 pair 就绪后再释放旧 {left} 响应")
        page.locator(".controls select").nth(0).select_option(str(switch_year))
        switch_count = count_for_year(fixture, switch_year)
        wait_compare_pair(
            page,
            years=[switch_year, switch_year],
            counts=[switch_count, switch_count],
            timeout=15000,
        )
        before = snapshot(page)
        r.check(
            before["layers"][0]["count"] == switch_count
            and before["layers"][1]["count"] == switch_count
            and str(switch_year) in before["tags"][0]
            and str(switch_year) in before["tags"][1]
            and f"year={switch_year}" in before["url"]
            and f"to={switch_year}" in before["url"],
            f"new pair ready state unexpected: tags={before['tags']!r} url={before['url']!r}",
        )
        page.evaluate("() => window.__wbRelease()")
        deadline = time.monotonic() + 5
        wb_after = {}
        while time.monotonic() < deadline:
            wb_after = page.evaluate("() => ({heldUrl: window.__wb.heldUrl, underlyingDone: window.__wb.underlyingDone, delivered: window.__wb.delivered})")
            if wb_after.get("delivered"):
                break
            page.wait_for_timeout(50)
        page.wait_for_timeout(700)
        after = snapshot(page)
        r.check(
            wb_after.get("delivered") is True and wb_after.get("underlyingDone") is True,
            f"late response was not actually delivered to JS: {wb_after!r}",
        )
        r.check(
            after["layers"][0]["count"] == before["layers"][0]["count"]
            and after["layers"][1]["count"] == before["layers"][1]["count"]
            and str(switch_year) in after["tags"][0]
            and str(switch_year) in after["tags"][1]
            and f"year={switch_year}" in after["url"]
            and f"to={switch_year}" in after["url"],
            f"late old-year response overwrote current pair: tags={after['tags']!r} url={after['url']!r}",
        )
        r.check(
            after["layers"][0]["d_hash"] == before["layers"][0]["d_hash"]
            and after["layers"][1]["d_hash"] == before["layers"][1]["d_hash"],
            f"late response changed visible paths: before={[before['layers'][0]['d_hash'], before['layers'][1]['d_hash']]} "
            f"after={[after['layers'][0]['d_hash'], after['layers'][1]['d_hash']]}",
        )
        r.check(not log.page_errors, f"pageerror after controlled late answer: {log.page_errors[:3]}")

    finally:
        try:
            page.evaluate("() => { if (window.__wbRelease) window.__wbRelease() }")
        except Exception:
            pass


def scenario_two_year_export(page, r, log, ctx):
    """Real selected-feature six-format export for both compare years; raw geometry equality."""
    e2e = _e2e()
    bound_page_timeouts(page)
    base = e2e.ctx_base(ctx)
    fixture = load_fixture()
    left = int(fixture["years"]["left"])
    right = int(fixture["years"]["right"])
    scope = fixture["scope"]
    counts_left = count_for_year(fixture, left)
    counts_right = count_for_year(fixture, right)
    downloads_dir = Path(tempfile.mkdtemp(prefix="ctamap-compare-r2-export-"))
    try:
        source_by_year = {}
        for year in (left, right):
            source, _payload = fetch_native_source(base, fixture, year)
            info = validate_source_feature(source, fixture, year)
            source_by_year[year] = (source, info)
        r.step(f"打开 Compare（{left}/{right}，{scope['province']}）并等待两年地图")
        response = page.goto(
            base + compare_path(fixture, left, right),
            wait_until="domcontentloaded",
            timeout=30000,
        )
        r.check(response is not None and response.status == 200, f"compare status {response.status if response else None}")
        wait_compare_pair(page, years=[left, right], counts=[counts_left, counts_right], timeout=20000)
        initial_url = page.url
        pages_before = len(ctx.pages)
        for side, year, split_key in ((0, left, "End"), (1, right, "Home")):
            source, info = source_by_year[year]
            scenario = ue.Scenario(
                f"compare-r2-{year}",
                target_name_for(fixture, year),
                target_code_for(fixture, year),
                scope["level"],
                scope["province"],
                year,
            )
            layout = ue.build_projected_layout(source)
            r.step(f"{year} 侧移动到可见区域，点击目标要素并打开所选区划导出弹窗")
            move_split(page, split_key)
            click_target_on_side(page, side, fixture, year)
            page.wait_for_function(
                """(spec) => {
                  const selected = document.querySelector('.details .selected-name');
                  if (!selected) return false;
                  const text = selected.innerText || '';
                  return text.includes(spec.name) && text.includes(spec.code) && text.includes(String(spec.year));
                }""",
                arg={
                    "name": target_name_for(fixture, year),
                    "code": target_code_for(fixture, year),
                    "year": year,
                },
                timeout=8000,
            )
            selected_snap = snapshot(page)
            r.check(
                target_name_for(fixture, year) in selected_snap["selected"]
                and target_code_for(fixture, year) in selected_snap["selected"]
                and str(year) in selected_snap["selected"],
                f"{year} selected feature identity unexpected: {selected_snap['selected']!r}",
            )
            trigger = page.locator(".details .actions .re-trigger")
            r.check(trigger.count() == 1, f"{year} selected export trigger count unexpected: {trigger.count()}")
            trigger.click(timeout=5000)
            page.wait_for_selector(".re-dialog", state="visible", timeout=8000)
            page.wait_for_function(
                """() => {
                  const buttons = [...document.querySelectorAll('.re-downloads .re-format-btn')];
                  return buttons.length === 6 && buttons.every(button => !button.disabled);
                }""",
                timeout=20000,
            )
            for fmt in fixture["export_formats"]:
                dest = downloads_dir / f"compare_{year}_{fmt}.{ue.EXTENSIONS[fmt]}"
                with page.expect_download(timeout=60000) as download_info:
                    page.locator(f".re-downloads .re-format-btn[data-format='{fmt}']").click()
                download = download_info.value
                download.save_as(str(dest))
                suggested = download.suggested_filename
                expected = ue.expected_filename(scenario, source, fmt)
                r.check(suggested == expected, f"{year} {fmt} filename unexpected: {suggested!r} != {expected!r}")
                errors = ue.validate_download(fmt, dest, source, scenario, layout)
                r.check(not errors, f"{year} {fmt} download validation failed: {errors!r}")
                r.check(page.url == initial_url, f"{year} {fmt} download navigated page: {page.url!r}")
                r.check(len(ctx.pages) == pages_before, f"{year} {fmt} download opened/replaced page: {len(ctx.pages)}")
                r.check(page.locator(".re-dialog").is_visible(), f"{year} {fmt} download closed dialog")
            geojson_path = downloads_dir / f"compare_{year}_geojson.geojson"
            geojson = json.loads(geojson_path.read_text(encoding="utf-8"))
            exported = geojson["features"][0]
            r.check(
                exported.get("geometry") == source.get("geometry"),
                f"{year} GeoJSON geometry differs from source; source_sha={info['geometry_sha256']}",
            )
            r.check(
                exported.get("properties") == info["properties"],
                f"{year} GeoJSON properties differ from source: {exported.get('properties')!r}",
            )
            page.locator(".re-close").click()
            page.wait_for_selector(".re-dialog", state="detached", timeout=5000)
        r.check(page.url == initial_url, f"export changed compare page URL: {page.url!r} != {initial_url!r}")
        r.check(len(ctx.pages) == pages_before, f"export changed page count: {len(ctx.pages)} != {pages_before}")
        r.check(not log.page_errors, f"pageerror during two-year export: {log.page_errors[:3]}")
    finally:
        shutil.rmtree(downloads_dir, ignore_errors=True)
