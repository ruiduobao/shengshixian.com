#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-contained tests for cloud/package_site.py (offline, temp fixtures).

Run:
  python -B -X utf8 cloud/test_package_site.py -v
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import package_site as ps  # noqa: E402

ALIASES = [
    {"from": "/pages/demo.html", "to": "/pages/demo/", "status": 301, "kind": "derived-html"},
    {"from": "/01.数据/10.2002年初省市县数据.html", "to": "/pages/demo/", "status": 301, "kind": "source-html"},
    {"from": "/en/1.Data Download.html", "to": "/en/pages/demo/", "status": 301, "kind": "source-html"},
]


class Fixture:
    def __init__(self, base: Path):
        self.root = base
        self.runtime = base / "runtime"
        self.legacy = base / "legacy"
        self.dist = base / "dist"
        self.compat = base / "compat" / "legacy-route-map.json"
        self.worker = base / "cloud" / "worker.mjs"
        self.public = base / "public-pages"
        self.output = self.runtime / "cloud-pages"
        self.runtime.mkdir(parents=True)
        self._write_legacy()
        self._write_dist()
        self._write_compat()
        self._write_worker()
        self._write_public_pages()

    @staticmethod
    def _write(path: Path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_bytes(data)

    def _write_legacy(self):
        self._write(self.legacy / "index.html", "LEGACY HOME OLD")
        self._write(self.legacy / "404.html", "<!-- ctamap-legacy-twikoo-loader -->\n404 OLD")
        self._write(self.legacy / "pages" / "demo" / "index.html",
                    "<!doctype html><html><head><title>Demo</title></head><body>legacy demo</body></html>")
        # Historical code article: documented local drive path is allowed.
        self._write(self.legacy / "pages" / "486c47" / "index.html",
                    "<html><head></head><body><code>" + "\\".join(["F:", "地理所", "论文", "demo.gdb"]) + "</code></body></html>")
        self._write(self.legacy / "en" / "pages" / "486c47" / "index.html",
                    "<html><head></head><body><code>F:\\PAPER\\demo.gdb</code></body></html>")
        # Public client module with a scanner-sensitive name (allowed legacy asset).
        self._write(self.legacy / "crowd" / "proposals.mjs", "export const version = 1;\n")
        self._write(self.legacy / "crowd" / "index.html", "<html><head></head><body>crowd</body></html>")
        self._write(self.legacy / "assets" / "ctamap-legacy-comments" / "twikoo.js", "// twikoo loader\n")
        self._write(self.legacy / "assets" / "legacy.css", "body{}\n")
        # Legacy route collision that the new dist routes must override.
        self._write(self.legacy / "atlas" / "index.html", "LEGACY ATLAS SHOULD BE OVERRIDDEN")

    def _write_dist(self):
        self._write(self.dist / "index.html", "<!doctype html>NEW HOME <script src=/assets/app.js></script>")
        self._write(self.dist / "favicon.svg", "<svg></svg>")
        self._write(self.dist / "assets" / "app.js", "console.log('new');\n")
        # Dist-provided route must win over the fallback.
        self._write(self.dist / "guide" / "index.html", "<!doctype html>DIST GUIDE")
        # New /changes/ route ships JSON payloads that must not be overwritten.
        self._write(self.dist / "changes" / "index.json", '["CHANGES_JSON_SENTINEL"]')
        for year in range(1949, 2027):
            self._write(self.dist / 'changes' / 'diffs' / f'{year}.json', f'["DIFF_{year}"]')
        # Local annual pages sentinel: must never reach the publish directory.
        self._write(self.dist / "years" / "1999" / "index.html", "LOCAL_ANNUAL_PAGE_SENTINEL")
        self._write(self.dist / "sitemap-years.xml", "LOCAL_SITEMAP_SENTINEL")

    def _write_compat(self):
        self._write(self.compat, json.dumps({
            "version": 1,
            "description": "fixture",
            "pathEncoding": "decoded UTF-8 path",
            "queryPreservation": True,
            "aliases": ALIASES,
        }, ensure_ascii=False))

    def _write_worker(self):
        self._write(self.worker.parent / "helper.mjs",
                    "export const message = 'BUNDLED_WORKER_SENTINEL';\n")
        self._write(self.worker,
                    "import { message } from './helper.mjs';\n"
                    "export default { async fetch() { return new Response(message); } };\n")

    def _write_public_pages(self, years=ps.YEARS, sitemap=None):
        for year in years:
            self._write(self.public / "years" / str(year) / "index.html",
                        f"<!doctype html>PUBLIC YEAR {year}")
        if sitemap is not None:
            self._write(self.public / "sitemap-years.xml", sitemap)

    def build(self, **kwargs):
        return ps.build(self.public, root=self.root, **kwargs)


class PackageSiteTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ctamap_package_test_")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def fixture(self):
        return Fixture(self.base)

    def _staging_leftovers(self, runtime: Path):
        return [p for p in runtime.iterdir() if p.name.startswith(".cloud-pages-staging-")]

    def test_build_success(self):
        fx = self.fixture()
        summary = fx.build()

        out = fx.output
        self.assertTrue(out.is_dir())
        self.assertEqual(self._staging_leftovers(fx.runtime), [])

        # New homepage and assets override legacy, legacy pages survive.
        self.assertEqual((out / "index.html").read_text(encoding="utf-8"),
                         (fx.dist / "index.html").read_text(encoding="utf-8"))
        self.assertEqual((out / "assets" / "app.js").read_text(encoding="utf-8"), "console.log('new');\n")
        self.assertEqual((out / "assets" / "legacy.css").read_text(encoding="utf-8"), "body{}\n")
        self.assertTrue((out / "crowd" / "proposals.mjs").is_file())
        self.assertTrue((out / "pages" / "486c47" / "index.html").is_file())

        # All seven new routes resolve statically; dist route wins, fallback
        # from dist/index.html overrides legacy.
        self.assertEqual((out / "guide" / "index.html").read_text(encoding="utf-8"),
                         (fx.dist / "guide" / "index.html").read_text(encoding="utf-8"))
        for route in ps.SPA_ROUTES:
            if route == "guide":
                continue
            self.assertEqual((out / route / "index.html").read_bytes(),
                             (fx.dist / "index.html").read_bytes(), route)
        self.assertEqual((out / "changes" / "index.json").read_bytes(),
                         (fx.dist / "changes" / "index.json").read_bytes())
        for year in ("1950", "2026"):
            self.assertEqual((out / "changes" / "diffs" / f"{year}.json").read_bytes(),
                             (fx.dist / "changes" / "diffs" / f"{year}.json").read_bytes())
        self.assertNotIn("LEGACY ATLAS SHOULD BE OVERRIDDEN",
                         (out / "atlas" / "index.html").read_text(encoding="utf-8"))

        # Twikoo loader: injected into legacy HTML only, never duplicated,
        # never added to the new dist homepage.
        self.assertTrue((out / "assets" / "ctamap-legacy-comments" / "twikoo.js").is_file())
        demo = (out / "pages" / "demo" / "index.html").read_bytes()
        self.assertEqual(demo.count(ps.TWIKOO_MARKER), 1)
        self.assertEqual((out / "404.html").read_bytes().count(ps.TWIKOO_MARKER), 1)
        self.assertNotIn(ps.TWIKOO_MARKER, (out / "index.html").read_bytes())
        self.assertEqual(summary["twikooInjected"], 4)  # demo, 486c47 zh/en, crowd

        # Annual pages come exclusively from --public-pages.
        for year in ps.YEARS:
            self.assertEqual((out / "years" / str(year) / "index.html").read_text(encoding="utf-8"),
                             f"<!doctype html>PUBLIC YEAR {year}")
        for path in out.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"LOCAL_ANNUAL_PAGE_SENTINEL", path.read_bytes(), path)
                self.assertNotIn(b"LOCAL_SITEMAP_SENTINEL", path.read_bytes(), path)
        sitemap = (out / "sitemap-years.xml").read_text(encoding="utf-8")
        self.assertIn("https://www.shengshixian.com/years/1949/", sitemap)
        self.assertIn("https://www.shengshixian.com/years/2026/", sitemap)
        self.assertNotIn("LOCAL_SITEMAP_SENTINEL", sitemap)

        # Legacy URL compatibility is rendered as encoded Pages redirect rules.
        lines = [line for line in (out / "_redirects").read_text(encoding="utf-8").splitlines()
                 if line and not line.startswith("#")]
        self.assertEqual(len(lines), len(ALIASES))
        parsed = []
        for line in lines:
            source, target, status = line.split()
            self.assertNotIn(" ", source)
            parsed.append((urllib.parse.unquote(source), urllib.parse.unquote(target), int(status)))
        self.assertEqual(parsed, [(a["from"], a["to"], a["status"]) for a in ALIASES])
        self.assertTrue(any("%E6%95%B0%E6%8D%AE" in line for line in (out / "_redirects").read_text(encoding="utf-8").splitlines()))
        self.assertTrue(any("%20" in line for line in (out / "_redirects").read_text(encoding="utf-8").splitlines()))

        # Worker is bundled ESM from cloud/worker.mjs with local esbuild.
        worker = (out / "_worker.js").read_text(encoding="utf-8")
        self.assertIn("BUNDLED_WORKER_SENTINEL", worker)
        self.assertTrue("export default" in worker or " as default" in worker)
        self.assertNotIn("./helper.mjs", worker)
        self.assertEqual(summary["workerBytes"], (out / "_worker.js").stat().st_size)
        self.assertGreater(summary["workerBytes"], 0)

        findings, stats = ps.scan_output(out)
        self.assertEqual(findings, [])
        self.assertEqual(stats["files"], summary["files"])
        self.assertEqual(stats["bytes"], summary["bytes"])
        self.assertEqual(summary["publicYears"], len(ps.YEARS))
        self.assertEqual(summary["redirects"], len(ALIASES))
        self.assertEqual(summary["routes"], ("/", "/atlas/", "/download/", "/edit/", "/guide/", "/review/", "/compare/", "/changes/", "/login/", "/clues/"))

    def test_robots_preserves_rules_and_avoids_duplicate_sitemap(self):
        fx = self.fixture()
        rules = 'User-agent: *\nDisallow: /old-private/\nSitemap: https://example.org/old.xml\n'
        fx._write(fx.legacy / 'robots.txt', rules)
        fx.build()
        robots = (fx.output / 'robots.txt').read_text(encoding='utf-8')
        self.assertTrue(robots.startswith(rules))
        self.assertEqual(robots.count('Sitemap: ' + ps.SITE_ORIGIN + '/sitemap-years.xml'), 1)
        ps._ensure_robots(fx.output)
        self.assertEqual((fx.output / 'robots.txt').read_text(encoding='utf-8'), robots)

    def test_real_worker_metadata_and_share_queries(self):
        bundle = self.base / 'worker.mjs'
        ps._bundle_worker(ps.WORKER, bundle, ps.ROOT)
        ps._add_seo_wrapper(bundle)
        script = r'''
import assert from 'node:assert/strict';
const calls = [];
globalThis.HTMLRewriter = class {
  constructor() { this.handlers = []; }
  on(selector, handler) { this.handlers.push([selector, handler]); return this; }
  transform(response) {
    const handlers = this.handlers;
    return new Response(new ReadableStream({async start(controller) {
      let html = await response.text();
      for (const [selector, handler] of handlers) {
        if (selector === 'title') html = html.replace(/<title>.*?<\/title>/i, () => {
          let title = ''; handler.element({setInnerContent(value) { title = value; }}); return `<title>${title}</title>`;
        });
        const selectors = {
          'link[rel="canonical"]': /<link rel="canonical"[^>]*>/gi,
          'meta[name="description"]': /<meta name="description"[^>]*>/gi,
          'meta[name="robots"]': /<meta name="robots"[^>]*>/gi,
          'meta[property="og:type"]': /<meta property="og:type"[^>]*>/gi,
          'meta[property="og:site_name"]': /<meta property="og:site_name"[^>]*>/gi,
          'meta[property="og:locale"]': /<meta property="og:locale"[^>]*>/gi,
          'meta[property="og:title"]': /<meta property="og:title"[^>]*>/gi,
          'meta[property="og:description"]': /<meta property="og:description"[^>]*>/gi,
          'meta[property="og:url"]': /<meta property="og:url"[^>]*>/gi,
          'meta[name="twitter:card"]': /<meta name="twitter:card"[^>]*>/gi,
          'meta[name="twitter:title"]': /<meta name="twitter:title"[^>]*>/gi,
          'meta[name="twitter:description"]': /<meta name="twitter:description"[^>]*>/gi,
        };
        if (selectors[selector]) html = html.replace(selectors[selector], () => {
          let remove = false; handler.element({remove() { remove = true; }});
          return remove ? '' : html;
        });
        if (selector === 'head') {
          let extra = ''; handler.element({append(value) { extra += value; }});
          html = html.replace('</head>', extra + '</head>');
        }
      }
      controller.enqueue(new TextEncoder().encode(html)); controller.close();
    }}), {status: response.status, headers: response.headers});
  }
};
const {default: worker} = await import(process.argv[1]);
const env = {ASSETS: {async fetch(req) {
  const url = new URL(req.url); calls.push(url.pathname + url.search);
  return new Response('<html><head><title>old</title><link rel="canonical" href="https://old/"></head><body>app</body></html>', {headers: {'Content-Type': 'text/html'}});
}}};
const call = (path, method='GET') => worker.fetch(new Request('https://preview.example' + path, {method}), env, {});
let res = await call('/atlas/?year=2026&level=county');
let html = await res.text();
assert.match(html, /<title>地图与变更 · CTAmap<\/title>/);
assert.match(html, /href="https:\/\/www.shengshixian.com\/atlas\/"/);
assert.match(html, /<meta name="description" content="查看全国逐年行政区划地图[：:]/);
assert.match(html, /<meta property="og:title" content="地图与变更 · CTAmap">/);
assert.match(html, /<meta property="og:description" content="查看全国逐年行政区划地图[：:]/);
assert.match(html, /<meta property="og:url" content="https:\/\/www.shengshixian.com\/atlas\/">/);
assert.match(html, /<meta name="twitter:card" content="summary">/);
assert.match(html, /<meta name="twitter:title" content="地图与变更 · CTAmap">/);
assert.match(html, /<meta name="twitter:description" content="查看全国逐年行政区划地图[：:]/);
assert.doesNotMatch(html, /https:\/\/old\//);
assert.ok(calls.includes('/?year=2026&level=county'));
res = await call('/atlas/index.html?year=2026');
assert.equal(res.status, 308); assert.equal(res.headers.get('location'), '/atlas/?year=2026');
res = await call('/review/'); html = await res.text();
assert.match(html, /noindex,nofollow/); assert.doesNotMatch(html, /rel="canonical"/);
assert.doesNotMatch(html, /og:title/); assert.doesNotMatch(html, /twitter:title/);
assert.doesNotMatch(html, /name="description"/);
assert.match(res.headers.get('x-robots-tag'), /noindex/);
res = await call('/review/', 'HEAD'); assert.match(res.headers.get('x-robots-tag'), /noindex/);
res = await call('/review/index.htm?share=1'); html = await res.text();
assert.match(html, /noindex,nofollow/); assert.match(res.headers.get('x-robots-tag'), /noindex/);
res = await call('/%72eview/'); assert.match(res.headers.get('x-robots-tag'), /noindex/);
for (const page of ['', 'download', 'edit', 'guide', 'compare', 'changes']) {
  res = await call('/' + (page ? page + '/' : '')); html = await res.text();
  assert.match(html, /rel="canonical"/); assert.doesNotMatch(html, /<title>old<\/title>/);
  assert.match(html, /<meta name="robots" content="index,follow">/);
  assert.match(html, /<meta name="description" content="[^"]+">/);
  assert.match(html, /<meta property="og:title" content="[^"]+">/);
  assert.match(html, /<meta property="og:url" content="https:\/\/www.shengshixian.com\//);
  assert.match(html, /<meta name="twitter:card" content="summary">/);
  assert.match(html, /<meta name="twitter:title" content="[^"]+">/);
}
res = await call('/pages/example/'); html = await res.text(); assert.match(html, /https:\/\/old\//);
'''
        result = subprocess.run([shutil.which('node'), '--input-type=module', '-e', script, bundle.as_uri()],
                                capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_public_sitemap_is_used_when_provided(self):
        fx = self.fixture()
        fx._write_public_pages(sitemap="PUBLIC SITEMAP SENTINEL")
        summary = fx.build()
        self.assertEqual((fx.output / "sitemap-years.xml").read_text(encoding="utf-8"),
                         "PUBLIC SITEMAP SENTINEL")
        self.assertEqual(summary["sitemap"], "public")

    def test_public_pages_direct_year_layout(self):
        fx = self.fixture()
        # An alternate layout: <dir>/1949/index.html directly.
        direct = self.base / "public-direct"
        for year in ps.YEARS:
            fx._write(direct / str(year) / "index.html", f"DIRECT {year}")
        summary = ps.build(direct, root=fx.root)
        self.assertEqual(summary["publicYears"], len(ps.YEARS))
        self.assertEqual((fx.output / "years" / "2026" / "index.html").read_text(encoding="utf-8"),
                         "DIRECT 2026")

    def test_main_cli(self):
        fx = self.fixture()
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            code = ps.main(["--public-pages", str(fx.public)], root=fx.root)
        self.assertEqual(code, 0, stream.getvalue())
        self.assertTrue((fx.output / "_worker.js").is_file())

        # A missing required argument fails at argparse level.
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            ps.main([], root=fx.root)
        self.assertNotEqual(ctx.exception.code, 0)

    def test_requires_current_changes(self):
        for name in ('index.json', 'diffs/1987.json'):
            with self.subTest(name=name):
                fx = Fixture(self.base / Path(name).stem)
                path = fx.dist / 'changes' / name
                path.unlink()
                with self.assertRaisesRegex(ps.PackageError, 'missing changes'):
                    fx.build()
                path.write_text('[1]', encoding='utf8')
                fx._write(fx.root / 'public' / 'changes' / name, '[2]')
                with self.assertRaisesRegex(ps.PackageError, 'stale changes'):
                    fx.build()
                self.assertFalse(fx.output.exists())

    def test_requires_complete_public_years(self):
        fx = self.fixture()
        (fx.public / "years" / "1950" / "index.html").unlink()
        with self.assertRaises(ps.PackageError) as ctx:
            fx.build()
        self.assertIn("1950", str(ctx.exception))
        self.assertFalse(fx.output.exists())
        self.assertEqual(self._staging_leftovers(fx.runtime), [])

    def test_rejects_stale_public_year_pages_with_internal_markers(self):
        markers = (
            "neilingding-island",
            "内伶仃岛归属修正",
            "_NLD.gpkg",
        )
        for index, marker in enumerate(markers):
            with self.subTest(marker=index):
                fx = Fixture(self.base / f"stale-year-{index}")
                page = (fx.public / "years" / "2011" / "index.html")
                page.write_text(
                    "<!doctype html>PUBLIC YEAR 2011 " + marker, encoding="utf-8"
                )
                with self.assertRaises(ps.PackageError) as ctx:
                    fx.build()
                self.assertIn("internal maintenance marker", str(ctx.exception))
                self.assertIn("2011", str(ctx.exception))
                self.assertFalse(fx.output.exists())
                self.assertEqual(self._staging_leftovers(fx.runtime), [])

        # A year-directory HTML other than index.html is rejected as well.
        fx = Fixture(self.base / "stale-year-extra")
        fx._write(fx.public / "years" / "2011" / "notes.html",
                  "revision=neilingding-island")
        with self.assertRaises(ps.PackageError):
            fx.build()
        self.assertFalse(fx.output.exists())

    def test_refuses_local_dist_or_local_years_as_public_pages(self):
        fx = self.fixture()
        for candidate in (fx.dist, fx.dist / "years"):
            with self.subTest(candidate=str(candidate)):
                with self.assertRaises(ps.PackageError):
                    ps.build(candidate, root=fx.root)
                self.assertFalse(fx.output.exists())
        # Passing a directory containing dist also overlaps and is rejected.
        with self.assertRaises(ps.PackageError):
            ps.build(fx.root, root=fx.root)

    def test_refuses_missing_public_pages(self):
        fx = self.fixture()
        with self.assertRaises(ps.PackageError):
            ps.build(fx.root / "does-not-exist", root=fx.root)
        self.assertFalse(fx.output.exists())

    def test_refuses_nonempty_or_outside_output(self):
        fx = self.fixture()
        fx.output.mkdir(parents=True)
        (fx.output / "keep.txt").write_text("KEEP", encoding="utf-8")
        with self.assertRaises(ps.PackageError):
            fx.build()
        self.assertEqual((fx.output / "keep.txt").read_text(encoding="utf-8"), "KEEP")

        fx2 = Fixture(self.base / "second")
        with self.assertRaises(ps.PackageError):
            ps.build(fx2.public, root=fx2.root, output=self.base / "outside-runtime")
        self.assertFalse((self.base / "outside-runtime").exists())

    def test_empty_existing_output_is_allowed(self):
        fx = self.fixture()
        fx.output.mkdir(parents=True)
        fx.build()
        self.assertTrue((fx.output / "index.html").is_file())

    def test_rejects_sensitive_filename_and_content(self):
        # Sensitive filename in dist.
        fx = self.fixture()
        fx._write(fx.dist / "assets" / "secrets.json", '{"ok": true}')
        with self.assertRaises(ps.PackageError):
            fx.build()
        self.assertFalse(fx.output.exists())
        self.assertEqual(self._staging_leftovers(fx.runtime), [])

        # Credential assignment content in dist.
        fx2 = Fixture(self.base / "second")
        fx2._write(fx2.dist / "leak.txt", 'password="long-enough-value"')
        with self.assertRaises(ps.PackageError):
            fx2.build()
        self.assertFalse(fx2.output.exists())

        # Machine path in dist content.
        fx3 = Fixture(self.base / "third")
        fx3._write(fx3.dist / "leak.js", 'const p = "C:\\\\Users\\\\Administrator\\\\secret.txt";')
        with self.assertRaises(ps.PackageError):
            fx3.build()
        self.assertFalse(fx3.output.exists())

        # Private key block in public annual page content.
        fx4 = Fixture(self.base / "fourth")
        fx4._write(fx4.public / "years" / "2000" / "index.html",
                   "\n".join(["-----BEGIN " + "PRIVATE KEY-----", "synthetic",
                              "-----END " + "PRIVATE KEY-----"]))
        with self.assertRaises(ps.PackageError):
            fx4.build()
        self.assertFalse(fx4.output.exists())

    def test_rejects_database_and_env_files(self):
        for rel in ("assets/local.sqlite", ".env", "cloudflare.env"):
            with self.subTest(rel=rel):
                base = self.base / ("db_" + rel.replace("/", "_").replace(".", "_"))
                fx = Fixture(base)
                fx._write(fx.dist / rel, "data")
                with self.assertRaises(ps.PackageError):
                    fx.build()
                self.assertFalse(fx.output.exists())

    def test_rejects_oversized_file(self):
        fx = self.fixture()
        fx._write(fx.dist / "assets" / "big.bin", b"x" * 200)
        with mock.patch.object(ps, "MAX_FILE_BYTES", 100):
            with self.assertRaises(ps.PackageError) as ctx:
                fx.build()
        self.assertIn("size", str(ctx.exception).lower())
        self.assertFalse(fx.output.exists())

    def test_rejects_patched_total_size_and_file_count(self):
        fx = self.fixture()
        with mock.patch.object(ps, "MAX_TOTAL_BYTES", 10):
            with self.assertRaises(ps.PackageError) as ctx:
                fx.build()
        self.assertIn("total size", str(ctx.exception).lower())
        self.assertFalse(fx.output.exists())

        fx2 = Fixture(self.base / "second")
        with mock.patch.object(ps, "MAX_FILES", 5):
            with self.assertRaises(ps.PackageError) as ctx:
                fx2.build()
        self.assertIn("file count", str(ctx.exception).lower())
        self.assertFalse(fx2.output.exists())

    def test_worker_resolves_package_with_main_entry(self):
        fx = self.fixture()
        package = fx.root / "node_modules" / "main-only-package"
        fx._write(package / "package.json", '{"main":"index.js"}')
        fx._write(package / "index.js", "module.exports = 'MAIN_ENTRY_SENTINEL';")
        fx._write(fx.worker,
                  "import message from 'main-only-package';\n"
                  "export default { fetch() { return new Response(message); } };\n")
        fx.build()
        self.assertIn("MAIN_ENTRY_SENTINEL", (fx.output / "_worker.js").read_text(encoding="utf-8"))

    def test_rejects_oversized_worker_bundle(self):
        fx = self.fixture()
        with mock.patch.object(ps, "MAX_WORKER_BYTES", 10):
            with self.assertRaises(ps.PackageError):
                fx.build()
        self.assertFalse(fx.output.exists())

    def test_rejects_missing_or_invalid_worker(self):
        fx = self.fixture()
        fx.worker.unlink()
        with self.assertRaises(ps.PackageError):
            fx.build()
        self.assertFalse(fx.output.exists())

        fx2 = Fixture(self.base / "second")
        fx2.worker.write_text("export const notDefault = 1;\n", encoding="utf-8")
        with self.assertRaises(ps.PackageError):
            fx2.build()
        self.assertFalse(fx2.output.exists())

    def test_rejects_missing_twikoo_asset(self):
        fx = self.fixture()
        (fx.legacy / "assets" / "ctamap-legacy-comments" / "twikoo.js").unlink()
        with self.assertRaises(ps.PackageError):
            fx.build()
        self.assertFalse(fx.output.exists())

        # A separate tools/legacy-theme/twikoo.js is an acceptable fallback.
        base = self.base / "second"
        fx2 = Fixture(base)
        (fx2.legacy / "assets" / "ctamap-legacy-comments" / "twikoo.js").unlink()
        fx2._write(base / "tools" / "legacy-theme" / "twikoo.js", "// tools loader\n")
        fx2.build()
        self.assertTrue((fx2.output / "assets" / "ctamap-legacy-comments" / "twikoo.js").is_file())

    def test_rejects_links_in_sources(self):
        fx = self.fixture()
        outside = self.base / "outside-secret.txt"
        outside.write_text("outside", encoding="utf-8")
        link = fx.dist / "assets" / "linked.txt"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available on this platform")
        with self.assertRaises(ps.PackageError):
            fx.build()
        self.assertFalse(fx.output.exists())

    def test_scan_output_reports_without_leaking_name(self):
        scan_dir = self.base / "scan"
        scan_dir.mkdir()
        (scan_dir / "credentials.txt").write_text('api_key = "abcdefghijk"', encoding="utf-8")
        findings, _stats = ps.scan_output(scan_dir)
        self.assertTrue(findings)
        rendered = repr(findings)
        self.assertNotIn("abcdefghijk", rendered)
        self.assertIn("[redacted-name]", rendered)

    def test_lead_slash_paths_are_not_treated_as_absolute_output(self):
        fx = self.fixture()
        # Output is resolved relative to the project root and must stay in runtime.
        with self.assertRaises(ps.PackageError):
            fx.build(output="/tmp/outside-runtime")


if __name__ == "__main__":
    unittest.main(verbosity=2)
