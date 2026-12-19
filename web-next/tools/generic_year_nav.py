#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Contract-aware navigation transform for the existing generic year pages.

This module does not define a new page template. It recognizes any of the four
canonical navigation states generated from the old public-years-input /
public-years-staging generic template (both, map-only, files-only, none) by
unique description/notice/links lines plus the exact year canonical URL, and
rewrites only those three lines to the requested canonical state. Title, CSS,
nav, footer and all other bytes are preserved. Detection is intentionally not
tied to the historical 1509-byte total, so future extended pages remain
transformable; existing published state byte pins are unchanged.
"""
from __future__ import annotations

import hashlib
import json

OLD_TEMPLATE_BYTES = 1509
PROTECTED_YEARS = frozenset({1949, 1999, 2006})
ALWAYS_PROTECTED = frozenset({1999})
STATE_BITS = ((True, True), (True, False), (False, True), (False, False))
_LINE_KEYS = ("desc", "notice", "links")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def old_template_lines(year: int) -> dict:
    y = str(year)
    return {
        "desc": f'<meta name="description" content="查看 {y} 年团队修订的中国行政区划和下载入口。">',
        "notice": '<p class="notice">查看本年度省、市、县行政区划。</p>',
        "links": (
            f'<p><a href="/atlas/?year={y}">查看 {y} 年地图与变更入口</a> · '
            f'<a href="/download/?year={y}">查看 {y} 年数据下载入口</a></p>'
        ),
    }


def scope_lines(year: int, map_available: bool, files_available: bool) -> dict:
    y = str(year)
    old = old_template_lines(year)
    if map_available and files_available:
        return old
    if map_available and not files_available:
        desc = f"查看 {y} 年中国行政区划地图入口；数据下载未纳入。"
        notice = "本年度当前仅提供地图入口，下载见下载总页。"
        notice_pad = 1
        map_href, map_label = f"/atlas/?year={y}", f"查看 {y} 年地图与变更入口"
        dl_href, dl_label = "/download/", "查看下载总页"
    elif files_available and not map_available:
        desc = f"查看 {y} 年中国行政区划下载入口；地图未纳入。"
        notice = "本年度当前仅提供下载入口，地图见地图总页。"
        notice_pad = 4
        map_href, map_label = "/atlas/", "查看动态地图总页"
        dl_href, dl_label = f"/download/?year={y}", f"查看 {y} 年数据下载入口"
    else:
        desc = f"查看 {y} 年中国行政区划范围说明；地图/下载未纳入。"
        notice = "本年度当前未纳入公开地图和下载合同，仅提供动态总页入口。"
        notice_pad = 1
        map_href, map_label = "/atlas/", "查看动态地图总页"
        dl_href, dl_label = "/download/", "查看下载总页"
    lines = {
        "desc": f'<meta name="description" content="{desc}">',
        "notice": f'<p class="notice">{notice}{" " * notice_pad}</p>',
        "links": f'<p><a href="{map_href}">{map_label}</a> · <a href="{dl_href}">{dl_label}</a></p>',
    }
    old_size = sum(len(old[k].encode("utf-8")) + 1 for k in _LINE_KEYS)
    new_size = sum(len(lines[k].encode("utf-8")) + 1 for k in _LINE_KEYS)
    if new_size != old_size:
        raise AssertionError(f"size drift for {year}: {old_size} -> {new_size}")
    return lines


def _canonical_marker(year: int) -> str:
    return f'<link rel="canonical" href="https://www.shengshixian.com/years/{year}/">'


def detect_generic_state(html: str, year: int):
    """Return ((map_available, files_available), lines) or (None, None).

    A page is recognized only when its exact-year canonical marker appears
    once, exactly one canonical state's three lines each appear once, and no
    lines from the other canonical states are present. No total-size check is
    used, so future non-1509 extended pages can still be transformed.
    """
    if html.count(_canonical_marker(year)) != 1:
        return None, None
    matches = []
    for state in STATE_BITS:
        lines = scope_lines(year, *state)
        if all(html.count(lines[k]) == 1 for k in _LINE_KEYS):
            matches.append((state, lines))
    if len(matches) != 1:
        return None, None
    matched_state, matched_lines = matches[0]
    for state in STATE_BITS:
        if state == matched_state:
            continue
        other_lines = scope_lines(year, *state)
        if any(other_lines[k] in html for k in _LINE_KEYS):
            return None, None
    return matched_state, matched_lines


def is_old_generic_template(html: str, year: int) -> bool:
    """Backward-compatible name: true for any of the four canonical states."""
    state, _ = detect_generic_state(html, year)
    return state is not None


def transform_html(html: str, year: int, availability: dict, *, protected_years=()) -> tuple[str, str]:
    """Return (new_html, status): changed/unchanged/protected/not-template."""
    if year in set(PROTECTED_YEARS) | set(protected_years):
        return html, "protected"
    state_in, lines_in = detect_generic_state(html, year)
    if state_in is None:
        return html, "not-template"
    state_out = (
        bool(availability.get("map_available")),
        bool(availability.get("files_available")),
    )
    if state_out == state_in:
        return html, "unchanged"
    lines_out = scope_lines(year, *state_out)
    out = html
    for key in _LINE_KEYS:
        out = out.replace(lines_in[key], lines_out[key], 1)
    if len(out.encode("utf-8")) != len(html.encode("utf-8")):
        raise AssertionError(f"canonical line length drift for {year}")
    return out, "changed"


def transform_directory(
    output_dir,
    contract: dict | None,
    availability_for_year,
    *,
    protected_years=(),
) -> dict:
    from pathlib import Path

    root = Path(output_dir)
    protected = set(PROTECTED_YEARS) | set(protected_years)
    changed = []
    unchanged = []
    skipped_protected = []
    skipped_not_template = []
    states: dict[str, int] = {}
    for year in range(1949, 2027):
        target = root / str(year) / "index.html"
        if not target.is_file():
            raise FileNotFoundError(f"missing year page: {target}")
        raw = target.read_bytes()
        html = raw.decode("utf-8")
        availability = availability_for_year(year, contract)
        state = (
            ("both" if availability["map_available"] and availability["files_available"] else
             "map-only" if availability["map_available"] else
             "files-only" if availability["files_available"] else
             "none")
        )
        out, status = transform_html(
            html, year, availability, protected_years=protected
        )
        if status == "protected":
            skipped_protected.append(year)
            continue
        if status == "not-template":
            skipped_not_template.append(year)
            continue
        states[state] = states.get(state, 0) + 1
        if status == "changed":
            data = out.encode("utf-8")
            target.write_bytes(data)
            changed.append({
                "year": year,
                "state": state,
                "old_bytes": len(raw),
                "old_sha256": sha256_bytes(raw),
                "new_bytes": len(data),
                "new_sha256": sha256_bytes(data),
            })
        else:
            unchanged.append(year)
    summary = {
        "schema": "ctamap.generic_year_navigation_transform.v1",
        "changed_count": len(changed),
        "unchanged_count": len(unchanged),
        "skipped_protected_years": sorted(skipped_protected),
        "skipped_not_template_years": sorted(skipped_not_template),
        "states": states,
        "changed": changed,
    }
    return summary


def load_contract(path) -> dict:
    from pathlib import Path

    p = Path(path)
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != "ctamap.public-availability-contract.v1":
        raise ValueError("availability contract schema mismatch")
    if not isinstance(data.get("map"), dict) or not isinstance(data.get("files"), dict):
        raise ValueError("availability contract must contain map/files objects")
    return data
