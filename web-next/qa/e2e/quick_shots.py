#!/usr/bin/env python3
"""Capture screenshots of pages that are already packaged in dist/.

Read-only pages only (home, compare, download).  Runs against an isolated
loopback server with a throw-away proposal DB/token and blocks non-loopback
network requests.  Screenshots land in runtime/screenshots/.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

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
    screenshot,
)
from playwright.sync_api import sync_playwright  # noqa: E402

VIEWPORTS = {"desktop": {"width": 1440, "height": 900}, "mobile": {"width": 390, "height": 844},
             "narrow": {"width": 360, "height": 780}}


def goto(page, base, path):
    resp = page.goto(base + path, wait_until="domcontentloaded", timeout=25000)
    try:
        page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:
        pass
    return resp


def wait_home(page):
    page.wait_for_selector(".home", timeout=20000)
    page.wait_for_function(
        """() => document.querySelector('.map-frame[aria-busy="false"]')
                 && document.querySelectorAll('.provinces path').length > 5""",
        timeout=30000,
    )


def wait_compare(page):
    page.wait_for_selector(".compare-page", timeout=20000)
    page.wait_for_function(
        """() => {
          const layers = document.querySelectorAll('.map-layer');
          if (layers.length !== 2) return false;
          if (document.querySelector('.map-status')) return false;
          return [...layers].every(l => l.querySelectorAll('path').length > 0);
        }""",
        timeout=30000,
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--keep-temp", action="store_true")
    args = parser.parse_args()
    site = IsolatedSite(reuse_base_url=args.base_url, keep_temp=args.keep_temp)
    if args.base_url:
        site._token = "not-used"
    issues_all = []
    outputs = {}
    try:
        with site:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, args=["--disable-background-networking"])
                logs = []

                def make_page(viewport_name):
                    log = PageLog()
                    logs.append(log)
                    mobile = viewport_name != "desktop"
                    ctx = browser.new_context(
                        viewport=VIEWPORTS[viewport_name], locale="zh-CN",
                        is_mobile=mobile, has_touch=mobile, accept_downloads=True,
                    )
                    install_network_guard(ctx, site.base_url, log)
                    page = ctx.new_page()
                    attach_monitors(page, log)
                    return ctx, page, log

                def check(tag, page, log, path):
                    probs = layout_issues(page)
                    if log.page_errors:
                        probs.append({"type": "pageerror", "detail": str(log.page_errors[:2])})
                    if log.console_errors:
                        probs.append({"type": "console-error", "detail": str(log.console_errors[:2])})
                    if log.bad_responses:
                        probs.append({"type": "bad-response", "detail": str(log.bad_responses[:3])})
                    if log.failed_requests:
                        probs.append({"type": "request-failed", "detail": str(log.failed_requests[:3])})
                    if probs:
                        issues_all.append({"shot": tag, "page": path, "issues": probs})

                # Desktop home
                ctx, page, log = make_page("desktop")
                goto(page, site.base_url, "/")
                wait_home(page)
                shot = screenshot(page, "desktop/home.png", full_page=True)
                outputs["desktop/home.png"] = str(shot.resolve())
                check("desktop/home.png", page, log, "/")
                ctx.close()

                # Mobile home (390 + narrow layout check)
                ctx, page, log = make_page("mobile")
                goto(page, site.base_url, "/")
                wait_home(page)
                shot = screenshot(page, "mobile/home.png", full_page=True)
                outputs["mobile/home.png"] = str(shot.resolve())
                check("mobile/home.png", page, log, "/ @390")
                page.set_viewport_size(VIEWPORTS["narrow"])
                check("mobile/home.png", page, log, "/ @360")
                ctx.close()

                # Desktop compare
                compare_url = "/compare/?year=2018&to=2019&province=370000&level=prefecture"
                ctx, page, log = make_page("desktop")
                goto(page, site.base_url, compare_url)
                wait_compare(page)
                shot = screenshot(page, "desktop/compare.png", full_page=True)
                outputs["desktop/compare.png"] = str(shot.resolve())
                check("desktop/compare.png", page, log, compare_url)
                ctx.close()

                # Mobile compare
                ctx, page, log = make_page("mobile")
                goto(page, site.base_url, compare_url)
                wait_compare(page)
                shot = screenshot(page, "mobile/compare.png", full_page=True)
                outputs["mobile/compare.png"] = str(shot.resolve())
                check("mobile/compare.png", page, log, compare_url + " @390")
                page.set_viewport_size(VIEWPORTS["narrow"])
                check("mobile/compare.png", page, log, compare_url + " @360")
                ctx.close()

                # Desktop download (already packaged)
                ctx, page, log = make_page("desktop")
                goto(page, site.base_url, "/download/?year=1995")
                page.wait_for_selector(".selection__number", timeout=20000)
                shot = screenshot(page, "desktop/download-1995.png", full_page=False)
                outputs["desktop/download-1995.png"] = str(shot.resolve())
                check("desktop/download-1995.png", page, log, "/download/?year=1995")
                ctx.close()

                # Mobile download
                ctx, page, log = make_page("mobile")
                goto(page, site.base_url, "/download/?year=1995")
                page.wait_for_selector(".selection__number", timeout=20000)
                shot = screenshot(page, "mobile/download-1995.png", full_page=False)
                outputs["mobile/download-1995.png"] = str(shot.resolve())
                check("mobile/download-1995.png", page, log, "/download/?year=1995 @390")
                page.set_viewport_size(VIEWPORTS["narrow"])
                check("mobile/download-1995.png", page, log, "/download/?year=1995 @360")
                ctx.close()

                browser.close()
    finally:
        for line in site.logs:
            print(line)

    for key, value in outputs.items():
        print(f"SHOT {key}: {value}")
    if issues_all:
        print("ISSUES " + json.dumps(issues_all, ensure_ascii=False, indent=2))
        return 1
    print("ISSUES none")
    return 0


if __name__ == "__main__":
    sys.exit(main())
