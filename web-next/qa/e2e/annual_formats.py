#!/usr/bin/env python3
"""Exercise annual downloads through the local browser UI.

Run only after the candidate is ready:
  python -B qa/e2e/annual_formats.py --year 1995 --output PATH_TO_NEW_DIRECTORY
Install Python Playwright and its Chromium browser first. The output directory
must not exist. Screenshots require visual inspection before declaring a pass.
"""
import argparse
import json
import os
import sqlite3
import sys
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree

FORMATS = {"gpkg": "GeoPackage", "shp": "Shapefile", "kml": "KML", "geojson": "GeoJSON"}
LEVELS = {"province", "prefecture", "county"}


def validate(path, fmt):
    if path.stat().st_size == 0:
        raise ValueError("download is empty")
    if fmt == "gpkg":
        with path.open("rb") as stream:
            if stream.read(16) != b"SQLite format 3\x00":
                raise ValueError("not a SQLite database")
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True) as db:
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("SQLite quick_check failed")
            layers = {row[0].lower() for row in db.execute("SELECT table_name FROM gpkg_contents WHERE data_type='features'")}
            missing = {level for level in LEVELS if not any(name == level or name.endswith('_' + level) for name in layers)}
            if missing:
                raise ValueError(f"missing GeoPackage feature layers: {missing}")
        return f"feature layers: {sorted(layers)}"
    if not zipfile.is_zipfile(path):
        raise ValueError("expected a ZIP archive")
    with zipfile.ZipFile(path) as archive:
        bad = archive.testzip()
        if bad:
            raise ValueError(f"corrupt ZIP member: {bad}")
        names = [n for n in archive.namelist() if not n.endswith("/")]
        ext = {"shp": ".shp", "kml": ".kml", "geojson": ".geojson"}[fmt]
        members = [n for n in names if n.lower().endswith(ext)]
        if len(members) < 3:
            raise ValueError(f"expected at least three {ext} files, got {members}")
        for name in members:
            if fmt == "geojson":
                with archive.open(name) as f:
                    obj = json.load(f)
                if obj.get("type") != "FeatureCollection" or not isinstance(obj.get("features"), list):
                    raise ValueError(f"invalid GeoJSON FeatureCollection: {name}")
            elif fmt == "kml":
                with archive.open(name) as f:
                    root = ElementTree.parse(f).getroot()
                if root.tag.rsplit("}", 1)[-1] != "kml":
                    raise ValueError(f"invalid KML root: {name}")
            else:
                stem = name[:-4].lower()
                present = {n.lower() for n in names}
                if any(stem + suffix not in present for suffix in (".shx", ".dbf")):
                    raise ValueError(f"missing Shapefile companion files: {name}")
        return f"ZIP members ({len(names)}): {names}"


def check_batch(page, output, year, fmt):
    page.locator('.batch-trigger').click()
    dialog = page.locator('.batch-dialog')
    dialog.locator('.batch-years input').first.wait_for(timeout=30000)
    selected = dialog.locator('.batch-years input:checked')
    if selected.count() != 1 or selected.first.get_attribute('value') != str(year):
        raise AssertionError('batch default year differs from selected year')
    other = dialog.locator(f'.batch-years input:not([value="{year}"])').first
    other_year = other.get_attribute('value')
    if not other_year or other_year == str(year):
        raise AssertionError('batch needs another available year')
    other.check()
    years = {str(year), other_year}
    rows = dialog.locator('.batch-file')
    if rows.count() != 2:
        raise AssertionError(f'expected two batch rows, got {rows.count()}')
    for i in range(rows.count()):
        row = rows.nth(i)
        row_year = row.locator('strong').inner_text().strip()
        target = urlsplit(row.locator('a').get_attribute('href') or '')
        if row_year not in years or target.path != '/api/download' or parse_qs(target.query) != {'year': [row_year], 'format': [fmt]}:
            raise AssertionError(f'wrong batch row or link: {row_year} {target.geturl()}')
        if fmt != 'gpkg' and ('未知' not in row.inner_text()):
            raise AssertionError('converted format should show unknown metadata')
    page.screenshot(path=str(output / f'{fmt}-batch.png'), full_page=True)
    with page.expect_download(timeout=30000) as event:
        dialog.get_by_role('button', name='导出列表').click()
    download = event.value
    if download.failure():
        raise RuntimeError(f'batch list export failed: {download.failure()}')
    path = output / f'{fmt}-batch-list.txt'
    download.save_as(str(path))
    lines = path.read_text(encoding='utf-8-sig').splitlines()
    if not lines or lines[0] != '年份\t格式\t字节数\t版本\t链接' or len(lines) != 3:
        raise AssertionError(f'invalid exported list header or row count: {lines[:1]}')
    seen = set()
    for line in lines[1:]:
        parts = line.split('\t')
        if len(parts) != 5:
            raise AssertionError(f'invalid TSV row: {line}')
        row_year, row_fmt, size, version, link = parts
        target = urlsplit(link)
        if row_year not in years or row_year in seen or row_fmt != fmt.upper():
            raise AssertionError(f'invalid TSV year or format: {line}')
        if target.scheme != urlsplit(page.url).scheme or target.netloc != urlsplit(page.url).netloc or target.path != '/api/download' or parse_qs(target.query) != {'year': [row_year], 'format': [fmt]}:
            raise AssertionError(f'invalid TSV link: {link}')
        if fmt != 'gpkg' and (size != '未知' or version != '未知'):
            raise AssertionError(f'converted TSV metadata should be unknown: {line}')
        if fmt == 'gpkg' and (not size.endswith(' bytes') or not size[:-6].isdigit() or not version or version == '未知'):
            raise AssertionError(f'invalid GPKG metadata: {line}')
        seen.add(row_year)
    dialog.get_by_role('button', name='关闭').click()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--year", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--url", default="http://127.0.0.1:8912/download/")
    args = parser.parse_args()
    url = urlsplit(args.url)
    if url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost", "::1"} or url.username or url.password:
        parser.error("--url must be an unauthenticated loopback HTTP URL")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    os.environ["TEMP"] = os.environ["TMP"] = str(output)
    from playwright.sync_api import sync_playwright
    failures = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, downloads_path=str(output))
        context = browser.new_context(accept_downloads=True, viewport={"width": 1440, "height": 1000})
        def local_only(route):
            target = urlsplit(route.request.url)
            if target.scheme in {"http", "https"} and target.hostname not in {"127.0.0.1", "localhost", "::1"}:
                route.abort()
            else:
                route.continue_()
        context.route("**/*", local_only)
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda message: errors.append("console: " + message.text) if message.type == "error" else None)
        try:
            page.goto(args.url, wait_until="domcontentloaded", timeout=30000)
            page.locator("#quick-year").wait_for(timeout=30000)
            page.locator("#quick-year").select_option(str(args.year))
            for fmt, label in FORMATS.items():
                try:
                    page.locator(".selection .annual-format label", has_text=label).click()
                    radio = page.locator(f'.selection input[name="annual-format"][value="{fmt}"]')
                    if not radio.is_checked():
                        raise AssertionError("format radio is not selected")
                    button = page.locator(".selection__actions .download-cta")
                    query = parse_qs(urlsplit(button.get_attribute("href") or "").query)
                    if query.get("year") != [str(args.year)] or query.get("format") != [fmt]:
                        raise AssertionError(f"incorrect download target: {query}")
                    check_batch(page, output, args.year, fmt)
                    print(f"AUTOMATED PASS {fmt} batch list; screenshot needs visual review", flush=True)
                    page.screenshot(path=str(output / f"{fmt}-before.png"), full_page=True)
                    with page.expect_download(timeout=180000) as event:
                        button.click()
                    download = event.value
                    failure = download.failure()
                    if failure:
                        raise RuntimeError(f"browser download failed: {failure}")
                    expected = ".gpkg" if fmt == "gpkg" else ".zip"
                    if not download.suggested_filename.lower().endswith(expected):
                        raise ValueError(f"unexpected filename: {download.suggested_filename}")
                    dest = output / (fmt + expected)
                    download.save_as(str(dest))
                    page.screenshot(path=str(output / f"{fmt}-after.png"), full_page=True)
                    detail = validate(dest, fmt)
                    print(f"BASIC STRUCTURE PASS {fmt}: {download.suggested_filename}; {dest.stat().st_size} bytes; {detail}; geometry equivalence not checked; screenshot needs visual review", flush=True)
                except Exception as exc:
                    failures.append((fmt, str(exc)))
                    page.screenshot(path=str(output / f"{fmt}-failure.png"), full_page=True)
                    print(f"FAIL {fmt}: {exc}", flush=True)
                    close = page.locator('.batch-dialog .batch-close')
                    if close.count() and close.is_visible() and close.is_enabled():
                        close.click()
        finally:
            context.close()
            browser.close()
    for error in errors:
        print(f"BROWSER ERROR: {error}", flush=True)
    print(f"Evidence: {output}")
    if errors:
        print("Browser errors require review; they do not by themselves mark a format failed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
