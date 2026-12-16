#!/usr/bin/env python3
"""Acceptance checks for CTAmap legacy URLs and Twikoo comment identity.

This script is deliberately local-only: it refuses any --base whose hostname is
not a loopback address, sends only GET/HEAD, and never posts comments or reads
secrets. It verifies the locally served legacy mirror (legacy/) and the new-site
homepage against the production route/comment inventory in legacy-links.json.

Run:
    python -I -X utf8 compat/verify_legacy.py
    python -I -X utf8 compat/verify_legacy.py --base http://127.0.0.1:8912
    python -I -X utf8 compat/verify_legacy.py --html-policy baseline
    python -I -X utf8 compat/verify_legacy.py --skip-static --json

Exit codes:
    0  no failures (warnings allowed)
    1  acceptance failures
    2  usage error / server not reachable / unsafe base
"""

from __future__ import annotations

import argparse
import html
import http.client
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

HERE = Path(__file__).resolve().parent
DEFAULT_MANIFEST = HERE / "legacy-links.json"
DEFAULT_STATIC = HERE / "legacy-static-paths.txt"

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
ASSET_PREFIXES = ("/assets/", "/img/", "/legacy/", "/markmap/", "/crowd/")
ARTICLE_KINDS = {"zh-page", "en-page"}
HTML_POLICY_CHOICES = ("redirect", "baseline")


@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: bytes
    url: str

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


@dataclass
class Report:
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checks: int = 0

    def check(self, ok: bool, message: str, warning: bool = False) -> bool:
        self.checks += 1
        if ok:
            return True
        (self.warnings if warning else self.failures).append(message)
        return False


class LocalClient:
    def __init__(self, host: str, port: int, timeout: float):
        self.host = host
        self.port = port
        self.timeout = timeout

    def target(self, path: str, query: str | None = None) -> str:
        encoded = quote(path, safe="/~!$&'()*+,;=:@")
        if query:
            encoded += "?" + quote(query, safe="=&~!$'()*+,;=:@/?")
        return encoded

    def request(self, method: str, path: str, query: str | None = None) -> Response:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        target = self.target(path, query)
        try:
            conn.request(method, target, headers={"Host": self.host, "Accept": "*/*"})
            raw = conn.getresponse()
            headers = {k.lower(): v for k, v in raw.getheaders()}
            body = raw.read() if method != "HEAD" else b""
            return Response(raw.status, headers, body, target)
        finally:
            conn.close()

    def get(self, path: str, query: str | None = None) -> Response:
        return self.request("GET", path, query)

    def head(self, path: str, query: str | None = None) -> Response:
        return self.request("HEAD", path, query)


def split_location(value: str | None) -> tuple[str, str]:
    if not value:
        return "", ""
    parts = urlsplit(value)
    return unquote(parts.path or "/"), parts.query


def expected_title(manifest_page: dict) -> str:
    return html.unescape(manifest_page.get("title") or "")


def has_legacy_marker(body: str) -> bool:
    return 'data-server-rendered="true"' in body or "theme-vdoing" in body


def has_production_twikoo(body: str) -> bool:
    lowered = body.lower()
    needles = (
        "twikoo.shengshixian.com",
        "twikoo.all.min.js",
        "twikoo.init(",
        'id="tcomment"',
    )
    return any(n in lowered for n in needles)


def page_source_paths(page: dict) -> str:
    return page.get("sourceMd") or page.get("legacyFile") or ""


def check_redirect(rep: Report, client: LocalClient, path: str, target: str,
                   label: str, policy: str = "redirect", query: str | None = None,
                   expect_status: int | None = None) -> None:
    resp = client.get(path, query)
    if expect_status is not None:
        if resp.status != expect_status:
            rep.check(False, f"{label}: {path} expected {expect_status}, got {resp.status}")
        return
    if resp.status in (301, 302, 307, 308):
        loc_path, loc_query = split_location(resp.header("location"))
        ok = loc_path == target and (query is None or loc_query == query)
        rep.check(ok, f"{label}: {path} -> {resp.status} {resp.header('location')!r}, expected {target!r} (query {query!r})")
        return
    if policy == "baseline" and resp.status == 404:
        rep.warnings.append(f"{label}: {path} is 404 (old-production baseline); redirect to {target} recommended")
        return
    rep.check(False, f"{label}: {path} returned {resp.status}, expected 301/308 to {target}")


def check_static_file(rep: Report, client: LocalClient, path: str, allow_html: bool = False) -> None:
    resp = client.head(path)
    ok = resp.status == 200
    ctype = (resp.header("content-type") or "").lower()
    if ok and "text/html" in ctype and not allow_html:
        ok = False
    rep.check(ok, f"static: {path} -> {resp.status} {ctype or '(no content-type)'}")


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default="http://127.0.0.1:8912", help="local preview base URL (loopback only)")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--static-list", type=Path, default=DEFAULT_STATIC)
    parser.add_argument("--html-policy", choices=HTML_POLICY_CHOICES, default="redirect",
                        help="redirect: *.html aliases must 301/308 to canonical; baseline: 404 also accepted with warning")
    parser.add_argument("--skip-static", action="store_true", help="skip the 714-file static sweep")
    parser.add_argument("--skip-assets", action="store_true", help="skip local asset-reference resolution")
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--json", action="store_true", help="print a machine-readable summary")
    args = parser.parse_args()

    parts = urlsplit(args.base)
    if parts.scheme not in ("http", "https") or parts.hostname not in LOOPBACK:
        print("ERROR: --base must be a loopback HTTP(S) URL, e.g. http://127.0.0.1:8912", file=sys.stderr)
        return 2
    port = parts.port or (443 if parts.scheme == "https" else 80)
    client = LocalClient(parts.hostname, port, args.timeout)

    if not args.manifest.is_file():
        print(f"ERROR: manifest not found: {args.manifest}", file=sys.stderr)
        return 2
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    rep = Report()
    page_bodies: dict[str, str] = {}

    # 0. reachability
    try:
        home = client.get("/")
    except OSError as exc:
        print(f"ERROR: cannot reach local server {args.base}: {exc}", file=sys.stderr)
        return 2

    # 1. homepage: new site, no production comments
    home_body = home.text()
    rep.check(home.status == 200, f"home: / -> {home.status}, expected 200 (dist/index.html built?)")
    rep.check('id="app"' in home_body, "home: missing new-site #app mount point")
    rep.check("CTAmap" in home_body or "省市县" in home_body, "home: missing CTAmap/省市县 marker")
    rep.check(not has_production_twikoo(home_body), "home: unexpectedly contains production Twikoo/comment markers")

    # 2. all canonical pages
    pages = [p for p in manifest["pages"] if p["path"] != "/"]
    for page in pages:
        path = page["path"]
        resp = client.get(path)
        body = resp.text()
        page_bodies[path] = body
        title = expected_title(page)
        rep.check(resp.status == 200, f"page: {path} -> {resp.status}, expected 200")
        rep.check(resp.header("x-ctamap-legacy") == "1", f"page: {path} missing X-CTAmap-Legacy: 1")
        rep.check(bool(title) and title in body, f"page: {path} title {title!r} not found in HTML")
        rep.check(has_legacy_marker(body), f"page: {path} is not a recognizable legacy VuePress/vdoing page")

        if page.get("productionCommentThread"):
            rep.check(not has_production_twikoo(body), f"page: {path} loads/mentions production Twikoo in local preview")
            csp = (resp.header("content-security-policy") or "").strip().lower()
            rep.check(csp == "connect-src 'self'; form-action 'self'",
                      f"page: {path} CSP {csp!r} must block production comment writes")
            cache = (resp.header("cache-control") or "").lower()
            rep.check("no-store" in cache, f"page: {path} Cache-Control must be no-store in local preview")
            notice = "legacy-comment-notice" in body or "legacy-local-comments-protection" in body
            if page.get("kind") in ARTICLE_KINDS:
                rep.check(notice, f"page: {path} missing local comment notice")
                rep.check("https://www.shengshixian.com" in body and "#tcomment" in body,
                          f"page: {path} comment notice does not link to original comments")
            else:
                if not notice:
                    rep.warnings.append(
                        f"page: {path} has no comment notice (old production did initialize Twikoo on this route)"
                    )

        if path not in ("/",):
            canonical = path
            check_redirect(rep, client, path.rstrip("/"), canonical, "no-slash")
            check_redirect(rep, client, canonical + "index.html", canonical, "index-html")

    # 3. crowd workbench (static, no comments)
    crowd = client.get("/crowd/")
    crowd_body = crowd.text()
    rep.check(crowd.status == 200, f"crowd: /crowd/ -> {crowd.status}, expected 200")
    rep.check("众包工作台" in crowd_body, "crowd: missing 众包工作台 marker")
    rep.check("workbench.mjs" in crowd_body, "crowd: missing workbench.mjs reference")
    rep.check(not has_production_twikoo(crowd_body), "crowd: must not load active production Twikoo")
    rep.check("ctamap-twikoo-root" not in crowd_body, "crowd: must not contain Twikoo mount root")
    rep.check('id="tcomment"' not in crowd_body and "legacy-comment-notice" not in crowd_body,
              "crowd: must not contain comment container/notice")
    check_redirect(rep, client, "/crowd", "/crowd/", "crowd no-slash")
    check_redirect(rep, client, "/crowd/index.html", "/crowd/", "crowd index-html")
    for asset in ("/crowd/workbench.css", "/crowd/workbench.mjs", "/crowd/proposals.mjs"):
        check_static_file(rep, client, asset)

    # 3b. production Twikoo restoration loader embedded in the legacy mirror
    loader_path = "/assets/ctamap-legacy-comments/twikoo.js"
    loader = client.get(loader_path)
    loader_text = loader.text()
    rep.check(loader.status == 200, f"loader: {loader_path} -> {loader.status}, expected 200")
    rep.check("window.location.hostname" in loader_text
              and "host !== 'www.shengshixian.com' && host !== 'shengshixian.com'" in loader_text,
              "loader: must be inert on non-production hosts (localhost preview)")
    for needle in ("twikoo@1.5.9", "envId: 'https://twikoo.shengshixian.com/'", "path: path",
                   "window.location.pathname", "'/en/'", "'/blog/'",
                   r"/^\/pages\/[^/]+\/$/", r"/^\/en\/pages\/[^/]+\/$/"):
        rep.check(needle in loader_text, f"loader: missing production comment-identity fragment {needle!r}")
    allowed_body = loader_text.split("function allowed", 1)[-1].split("}", 1)[0]
    rep.check("crowd" not in allowed_body, "loader: crowd route must stay comment-free")
    rep.check("path === '/'" not in allowed_body and 'path === "/"' not in allowed_body,
              "loader: homepage / must stay comment-free")
    for page in pages:
        if page.get("productionCommentThread"):
            body = page_bodies.get(page["path"], "")
            rep.check("ctamap-legacy-comments/twikoo.js" in body or "twikoo.all.min.js" in body,
                      f"loader: comment route {page['path']} has no Twikoo restoration script reference")

    # 4. key page query/hash/comment identity
    key = client.get("/pages/d35ae5/", "x=1&y=2")
    key_body = key.text()
    rep.check(key.status == 200, f"key: /pages/d35ae5/?x=1&y=2 -> {key.status}, expected 200")
    rep.check("数据下载 | 省市县" in key_body, "key: data-download title missing with query string")
    rep.check('id="引用"' in key_body, "key: fragment target #引用 missing from page")
    check_redirect(rep, client, "/pages/d35ae5", "/pages/d35ae5/", "key no-slash with query",
                   query="x=1")
    check_redirect(rep, client, "/pages/d35ae5/index.html", "/pages/d35ae5/",
                   "key index.html with query", query="x=1")
    if "/pages/d35ae5.html" in {a["from"] for a in manifest["aliases"]}:
        check_redirect(rep, client, "/pages/d35ae5.html", "/pages/d35ae5/",
                       "key derived .html", policy=args.html_policy)

    # 5. aliases from the production VuePress redirect table + derived .html
    for alias in manifest["aliases"]:
        src, dst, kind = alias["from"], alias["to"], alias["kind"]
        if kind == "index-html":
            check_redirect(rep, client, src, dst, "alias/index-html")
        elif kind == "static-index-html":
            check_redirect(rep, client, src, dst, "alias/static-index-html")
        else:
            check_redirect(rep, client, src, dst, f"alias/{kind}", policy=args.html_policy)

    # 6. local asset references from every served legacy page
    if not args.skip_assets:
        refs: set[str] = set()
        attr_re = re.compile(r'\b(?:href|src|data-src|poster)\s*=\s*["\'](/[^"\'#?]+)', re.I)
        for body in list(page_bodies.values()) + [crowd_body]:
            for match in attr_re.finditer(body):
                ref = unquote(match.group(1))
                if not ref.startswith(ASSET_PREFIXES):
                    continue
                # Directory links (.html routes, /crowd/) are pages, not assets.
                if ref.endswith("/") or ref.lower().endswith((".html", ".htm")):
                    continue
                refs.add(ref)
        for ref in sorted(refs):
            check_static_file(rep, client, ref)

    # 7. static public file sweep
    if not args.skip_static and args.static_list.is_file():
        alias_sources = {a["from"] for a in manifest["aliases"]}
        for line in args.static_list.read_text(encoding="utf-8").splitlines():
            path = line.strip()
            if not path or path in alias_sources:
                continue
            check_static_file(rep, client, path, allow_html=path.lower().endswith((".html", ".htm")))

    # 8. unknown paths must 404, not SPA-fallback to the new homepage
    unknown = client.get("/__ctamap_compat_missing__/")
    rep.check(unknown.status == 404, f"unknown path -> {unknown.status}, expected 404")
    rep.check('id="app"' not in unknown.text(), "unknown path should not SPA-fallback to new homepage")
    archives = client.get("/archives/")
    rep.check(archives.status == 404, f"/archives/ -> {archives.status}, expected 404 (old archive is /blog/)")

    summary = {
        "base": args.base,
        "htmlPolicy": args.html_policy,
        "checks": rep.checks,
        "failures": rep.failures,
        "warnings": rep.warnings,
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f"CTAmap legacy compatibility @ {args.base}")
        print(f"checks: {rep.checks}  PASS: {rep.checks - len(rep.failures) - len(rep.warnings)}  "
              f"WARN: {len(rep.warnings)}  FAIL: {len(rep.failures)}")
        if rep.failures:
            print("\nFAIL:")
            for item in rep.failures:
                print("  -", item)
        if rep.warnings:
            print("\nWARN:")
            for item in rep.warnings:
                print("  -", item)
        print("\nKey comment identities:")
        for path, info in manifest["comments"]["keyThreads"].items():
            state = "enabled" if info["enabled"] else "disabled"
            print(f"  {path}  {state}  {info.get('productionCommentUrl') or '-'}")
        print("Rule: Twikoo thread key = window.location.pathname; trailing slash significant; query/hash ignored.")
    return 0 if not rep.failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
