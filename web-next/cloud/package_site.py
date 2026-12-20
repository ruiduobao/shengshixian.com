#!/usr/bin/env python3
"""Offline assembler for a Cloudflare Pages publish directory.

This script only builds a local directory under ``runtime/``.  It never talks
to Cloudflare, never runs wrangler, never uploads anything, and never touches
git.  The resulting directory is meant to be inspected before any manual
deployment.

Layout of the assembled site
----------------------------
* ``legacy/`` (the old VuePress mirror, including its Twikoo loader and
  comment asset) is copied first.
* ``dist/`` (the new Vite site) is overlaid on top, so the new homepage
  (``index.html``), its assets and its routes replace old files with the same
  names.  Local ``dist/years/`` is *never* copied.
* Yearly pages are copied from an explicitly supplied ``--public-pages``
  directory that was built separately from public data.  All years
  1949..2026 must be present there.
* ``compat/legacy-route-map.json`` is rendered into Cloudflare Pages
  ``_redirects`` rules for legacy URL compatibility.
* ``cloud/worker.mjs`` is bundled with the locally installed Vite/esbuild
  dependency into ``_worker.js`` (ESM, Cloudflare Pages advanced mode).

Before the staging directory is promoted, every output file is checked for
sensitive names/content and Cloudflare Pages size limits.  See README-style
comments in the source and ``cloud/test_package_site.py`` for the contract.

Usage:
  python -B cloud/package_site.py --public-pages <public-year-pages-dir>
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / "runtime"
OUTPUT = RUNTIME / "cloud-pages"
LEGACY = ROOT / "legacy"
DIST = ROOT / "dist"
COMPAT = ROOT / "compat" / "legacy-route-map.json"
WORKER = ROOT / "cloud" / "worker.mjs"
TWIKOO_SOURCE = ROOT / "tools" / "legacy-theme" / "twikoo.js"

# Cloudflare Pages / Workers limits used by the pre-publish checks.
MAX_FILES = 20_000
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024 * 1024
MAX_WORKER_BYTES = 3 * 1024 * 1024
MAX_REDIRECTS = 2_000
MAX_TEXT_SCAN_BYTES = 16 * 1024 * 1024

YEARS = tuple(range(1949, 2027))
# Homepage is handled by dist/index.html.  These are the eight named SPA
# pages; together with the homepage they are the new-site routes.  The
# changes route also keeps any dist/changes/index.json intact.
SPA_ROUTES = ("atlas", "download", "edit", "guide", "review", "compare", "changes", "login", "clues")
SITE_ORIGIN = "https://www.shengshixian.com"

TWIKOO_MARKER = b"<!-- ctamap-legacy-twikoo-loader -->"
TWIKOO_TAG = (
    TWIKOO_MARKER
    + b'\n<script defer data-ctamap-twikoo-loader '
    + b'src="/assets/ctamap-legacy-comments/twikoo.js"></script>\n'
)
TWIKOO_REL = "assets/ctamap-legacy-comments/twikoo.js"
HEAD_END = re.compile(br"</head\s*>", re.IGNORECASE)

TEXT_EXTENSIONS = {
    ".html", ".htm", ".js", ".mjs", ".cjs", ".css", ".json", ".map",
    ".txt", ".xml", ".svg", ".webmanifest", ".yaml", ".yml", ".toml",
}
DATABASE_EXTENSIONS = {".sqlite", ".sqlite3", ".db", ".db3", ".s3db"}
TOOL_EXTENSIONS = {".py", ".pyc", ".pyo", ".sh", ".bat", ".cmd", ".ps1", ".exe", ".dll"}
KEY_EXTENSIONS = {".pem", ".key", ".p12", ".pfx", ".keystore"}
SENSITIVE_NAMES = re.compile(
    r"(?i)(?:^|[._-])(?:credentials?|secrets?|passwords?|private[._-]?key|proposals?|提案|议案)(?:$|[._-])"
)
WINDOWS_PATH = re.compile(
    r"(?i)(?<![a-z0-9])(?:[a-z]:[\\/]{1,2}(?:users|documents and settings|地理所)[\\/]{1,2}"
    r"|[a-z]:[\\/]{1,2}(?:[^\\/\s\"'<>]+[\\/]{1,2}){1,})"
)
UNIX_PATH = re.compile(r"(?<![a-zA-Z0-9])/(?:home|Users|root)/[^/\s\"'<>]+/")
PRIVATE_KEY = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")
SECRET = re.compile(
    r"(?i)(?:[\"']?(?:password|passwd|pwd|api[_-]?key|access[_-]?token|client[_-]?secret|secret[_-]?key)[\"']?)"
    r"\s*[:=]\s*[\"']([^\"'\r\n]{8,})[\"']"
)
PLACEHOLDER = re.compile(
    r"(?i)^(?:your[-_ ]|example|dummy|placeholder|changeme|replace|test[-_ ]|<|\$\{|\*+|x{4,}|redacted|none|null)"
)
PROPOSAL_CONTENT = re.compile(r'(?i)["\'](?:proposals?|提案|议案)["\']\s*:\s*\[\s*\{')
# 旧公开年度页可能残留内部维护批次的岛屿修订标记；组装前必须拒绝，
# 防止把上一次未清理的年度页误当公开版打包发布。
INTERNAL_YEAR_PAGE_MARKER = re.compile(
    r"(?i)neilingding-island|内伶仃岛归属修正|_NLD\.gpkg"
)
TOKEN_PATTERN = re.compile(
    r"(?i)(?:AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|sk-[A-Za-z0-9]{20,}|cf_(?:api|token)[A-Za-z0-9_-]{10,})"
)

# Public legacy assets whose names/content trip generic scanners.  They are
# still scanned for credentials, private keys and proposal-record payloads.
ALLOWED_SENSITIVE_NAMES = frozenset({"crowd/proposals.mjs"})
ALLOWED_MACHINE_PATHS = frozenset({
    "pages/486c47/index.html",
    "en/pages/486c47/index.html",
    # Same historical code sample bundled into the old VuePress JS chunks.
    "assets/js/app.3c06aabe.js",
    "assets/js/36.270565e9.js",
    "assets/js/69.5cacc19f.js",
})


class PackageError(ValueError):
    """A safe, user-facing packaging error."""


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if hasattr(os.path, "isjunction") and os.path.isjunction(path):
            return True
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        return stat.S_ISLNK(info.st_mode)
    except OSError:
        return True


def _display_name(rel: str) -> str:
    """Do not echo suspicious names verbatim in diagnostics."""
    parts = []
    for part in Path(rel).as_posix().split("/"):
        if SECRET.search(part) or PRIVATE_KEY.search(part) or SENSITIVE_NAMES.search(part):
            part = "[redacted-name]"
        parts.append(part.encode("unicode_escape").decode("ascii"))
    return "/".join(parts)


def _resolve_path(value, base: Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def _walk_source(root: Path, *, skip_top_dirs=(), skip_top_files=()):
    """Yield (relative posix path, Path, lstat_result), rejecting links."""
    if _is_link(root) or not root.is_dir():
        raise PackageError(f"source directory is missing or not a directory: {root.name}")
    root = root.resolve()
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        base = Path(current)
        relbase = base.relative_to(root)
        at_top = relbase == Path(".")
        dirs.sort()
        files.sort()
        kept = []
        for name in dirs:
            path = base / name
            if _is_link(path):
                raise PackageError(f"symbolic link or junction is not allowed: {name}")
            if at_top and name in skip_top_dirs:
                continue
            kept.append(name)
        dirs[:] = kept
        for name in files:
            path = base / name
            info = path.lstat()
            if _is_link(path) or not stat.S_ISREG(info.st_mode):
                raise PackageError(f"link or non-regular file is not allowed: {name}")
            rel = (relbase / name).as_posix()
            if at_top and name in skip_top_files:
                continue
            yield rel, path, info


def _copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() and (dst.is_dir() or _is_link(dst)):
        raise PackageError(f"cannot overwrite directory or link with file: {dst.name}")
    shutil.copyfile(src, dst)


def _copy_tree(src: Path, dst: Path, *, skip_top_dirs=(), skip_top_files=()):
    copied = set()
    for rel, path, _info in _walk_source(src, skip_top_dirs=skip_top_dirs, skip_top_files=skip_top_files):
        _copy_file(path, dst / rel)
        copied.add(rel)
    return copied


def _locate_years_root(public_pages: Path):
    """Accept <dir>/years/YYYY/index.html or <dir>/YYYY/index.html."""
    if (public_pages / "years").is_dir():
        return public_pages / "years", public_pages
    if (public_pages / "1949").is_dir():
        return public_pages, public_pages
    raise PackageError(
        "--public-pages must contain years/YYYY/index.html or YYYY/index.html for 1949..2026"
    )


def _validate_public_years(public_pages: Path):
    """Validate the separate public-page tree before anything is copied."""
    pub = public_pages.resolve(strict=True)
    if not pub.is_dir() or _is_link(pub):
        raise PackageError("--public-pages must be a regular directory")
    years_root, pub_root = _locate_years_root(pub)
    if _is_link(years_root) or not years_root.is_dir():
        raise PackageError("public years directory is not a regular directory")

    missing = []
    sources = {}
    year_re = re.compile(r"^[0-9]{4}$")
    for rel, path, info in _walk_source(years_root):
        parts = rel.split("/")
        if len(parts) >= 1 and year_re.fullmatch(parts[0]):
            year = int(parts[0])
            if year not in YEARS:
                raise PackageError(f"public pages contain unsupported year directory: {parts[0]}")
            # Reject stale public annual pages carrying internal maintenance
            # markers before anything is staged or copied.
            if path.suffix.lower() in {".html", ".htm"}:
                if info.st_size > MAX_TEXT_SCAN_BYTES:
                    raise PackageError(f"public annual page exceeds scan size limit: {parts[0]}")
                try:
                    text = path.read_bytes().decode("utf-8", errors="replace")
                except OSError as exc:
                    raise PackageError(f"public annual page is unreadable: {parts[0]}") from exc
                if INTERNAL_YEAR_PAGE_MARKER.search(text):
                    raise PackageError(
                        f"public annual page contains an internal maintenance marker: {rel}"
                    )
    for year in YEARS:
        path = years_root / str(year) / "index.html"
        try:
            info = path.lstat()
        except OSError:
            missing.append(year)
            continue
        if _is_link(path) or not stat.S_ISREG(info.st_mode):
            raise PackageError(f"public year page is not a regular file: {year}")
        if info.st_size <= 0:
            raise PackageError(f"public year page is empty: {year}")
        sources[year] = path
    if missing:
        shown = ", ".join(str(y) for y in missing[:8])
        more = "" if len(missing) <= 8 else f" (+{len(missing) - 8} more)"
        raise PackageError(f"public pages missing year index.html: {shown}{more}")

    sitemap = None
    candidates = [pub_root / "sitemap-years.xml"]
    if years_root != pub_root:
        candidates.append(years_root / "sitemap-years.xml")
    for candidate in candidates:
        if candidate.exists():
            if _is_link(candidate) or not candidate.is_file():
                raise PackageError("public sitemap-years.xml is not a regular file")
            sitemap = candidate
            break
    return years_root, pub_root, sources, sitemap


def _validate_redirect_map(compat: Path):
    try:
        data = json.loads(compat.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PackageError(f"cannot read legacy route map: {compat.name}") from exc
    except ValueError as exc:
        raise PackageError(f"legacy route map is not valid JSON: {compat.name}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("aliases"), list):
        raise PackageError("legacy route map must contain an aliases array")
    aliases = data["aliases"]
    if len(aliases) > MAX_REDIRECTS:
        raise PackageError(f"legacy route map has too many redirects ({len(aliases)} > {MAX_REDIRECTS})")
    seen = set()
    rules = []
    for item in aliases:
        if not isinstance(item, dict):
            raise PackageError("invalid alias entry in legacy route map")
        source, target, status = item.get("from"), item.get("to"), item.get("status", 308)
        if not isinstance(source, str) or not source.startswith("/") or not isinstance(target, str) or not target.startswith("/"):
            raise PackageError("alias paths must be absolute paths")
        if status not in (301, 302, 303, 307, 308):
            raise PackageError("alias status must be a redirect status")
        for value in (source, target):
            if any(ord(ch) < 0x20 or ch in "?#\r\n" for ch in value):
                raise PackageError("alias path contains unsupported characters")
        if source in seen:
            raise PackageError("duplicate alias source path")
        seen.add(source)
        rules.append((source, target, status))
    return rules


def _encode_redirect_path(path: str) -> str:
    # _redirects is whitespace separated and URLs are percent-encoded on the
    # wire; encoding spaces/UTF-8 makes the rules match encoded requests.
    return urllib.parse.quote(path, safe="/~!$&'()*+,;=:@-._")


def _render_redirects(rules) -> bytes:
    lines = [
        "# CTAmap legacy URL compatibility, generated from compat/legacy-route-map.json",
        "# Query strings are preserved by Cloudflare Pages redirects.",
    ]
    for source, target, status in rules:
        lines.append(f"{_encode_redirect_path(source)} {_encode_redirect_path(target)} {status}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _render_sitemap_years() -> bytes:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for year in YEARS:
        lines.extend([
            "  <url>",
            f"    <loc>{SITE_ORIGIN}/years/{year}/</loc>",
            "    <changefreq>yearly</changefreq>",
            "    <priority>0.6</priority>",
            "  </url>",
        ])
    lines.append("</urlset>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _ensure_robots(staging: Path):
    """Preserve existing crawler rules and advertise the annual sitemap."""
    path = staging / "robots.txt"
    data = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    sitemap = f"{SITE_ORIGIN}/sitemap-years.xml"
    if not any(re.match(r"^\s*sitemap\s*:\s*" + re.escape(sitemap) + r"\s*(?:#.*)?$", line, re.I)
               for line in data.splitlines()):
        data = data.rstrip("\r\n") + ("\n" if data else "") + f"Sitemap: {sitemap}\n"
        path.write_text(data, encoding="utf-8")


def _add_seo_wrapper(target: Path):
    """Wrap the bundled worker without changing its routing or redirects."""
    text = target.read_text(encoding="utf-8")
    pattern = re.compile(r"export\s*\{\s*([A-Za-z_$][\w$]*)\s+as\s+default\s*\};?\s*$")
    match = pattern.search(text)
    if not match:
        raise PackageError("cannot wrap worker default export for page metadata")
    original = match.group(1)
    wrapper = r'''
const ctamapSeoOrigin = 'https://www.shengshixian.com';
const ctamapEscapeAttr = (value) => String(value).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;');
const ctamapSeoPages = {
  "": { title: "CTAmap · 中国时序行政区划地图集", description: "CTAmap · 中国时序行政区划地图集。1949 年以来逐年县级行政区划数据、地图与文档。", public: true },
  atlas: { title: "地图与变更 · CTAmap", description: "查看全国逐年行政区划地图：按年份、省市县层级缩放检索，叠加查看历史边界、协作修订与数据说明。", public: true },
  download: { title: "数据下载 · CTAmap", description: "按年份、图层和格式下载已核验开放的行政区划数据；下载范围以页面当前清单为准。", public: true },
  edit: { title: "协作修订 · CTAmap", description: "协作修正行政区划边界与属性：选择地区、修改内容并填写依据，提交审核后进入修订队列。", public: true },
  guide: { title: "文档 · CTAmap", description: "CTAmap 数据目录、使用说明、引用与许可信息；了解各年度数据范围与正确使用方式。", public: true },
  compare: { title: "双年对照 · CTAmap", description: "同一视野并排比较两年行政区划边界：选择年份、省份和层级，拖动分割线查看差异。", public: true },
  changes: { title: "地图与变更 · CTAmap", description: "查看全国逐年行政区划变更记录与年度差异：按年份、层级和筛选条件检索，核对变更前后信息与依据。", public: true },
  review: { title: "修订审核 · CTAmap", description: "审核协作提交的行政区划修订建议。", public: false },
  login: { title: "登录 · CTAmap", description: "使用邮箱验证码或 GitHub 登录 CTAmap 账户。", public: false },
  clues: { title: "提供线索 · CTAmap", description: "提交行政区划线索、补充资料或公开留言，并查看本人提交记录。", public: false }
};
const ctamapPrivatePages = new Set(['review', 'login', 'clues']);
const ctamapRemovableMeta = [
  'link[rel="canonical"]', 'meta[name="description"]', 'meta[name="robots"]',
  'meta[property="og:type"]', 'meta[property="og:site_name"]', 'meta[property="og:locale"]',
  'meta[property="og:title"]', 'meta[property="og:description"]', 'meta[property="og:url"]',
  'meta[name="twitter:card"]', 'meta[name="twitter:title"]', 'meta[name="twitter:description"]'
];
const ctamapSeoWorker = {
  async fetch(request, env, ctx) {
    const response = await ORIGINAL.fetch(request, env, ctx);
    const url = new URL(request.url);
    let path;
    try { path = decodeURIComponent(url.pathname); } catch { return response; }
    const match = /^\/(?:(atlas|download|edit|guide|compare|changes|review|login|clues)(?:\/+index\.htm)?\/*|index\.htm)?$/i.exec(path);
    if (!match || !response.ok || !['GET', 'HEAD'].includes(request.method)) return response;
    const page = (match[1] || '').toLowerCase();
    const config = ctamapSeoPages[page] || ctamapSeoPages[""];
    const privatePage = ctamapPrivatePages.has(page) || !config.public;
    const headers = new Headers(response.headers);
    if (privatePage) headers.set('X-Robots-Tag', 'noindex, nofollow');
    const result = new Response(response.body, {status: response.status, statusText: response.statusText, headers});
    if (request.method === 'HEAD' || !/\btext\/html\b/i.test(headers.get('content-type') || '')) return result;
    const canonical = page ? `${ctamapSeoOrigin}/${page}/` : `${ctamapSeoOrigin}/`;
    const metadata = privatePage
      ? '<meta name="robots" content="noindex,nofollow">'
      : [
          `<link rel="canonical" href="${canonical}">`,
          '<meta name="robots" content="index,follow">',
          '<meta property="og:type" content="website">',
          '<meta property="og:site_name" content="CTAmap · 中国时序行政区划地图集">',
          '<meta property="og:locale" content="zh_CN">',
          `<meta property="og:title" content="${ctamapEscapeAttr(config.title)}">`,
          `<meta property="og:description" content="${ctamapEscapeAttr(config.description)}">`,
          `<meta property="og:url" content="${canonical}">`,
          '<meta name="twitter:card" content="summary">',
          `<meta name="twitter:title" content="${ctamapEscapeAttr(config.title)}">`,
          `<meta name="twitter:description" content="${ctamapEscapeAttr(config.description)}">`
        ].join('');
    const descriptionMeta = privatePage
      ? ''
      : `<meta name="description" content="${ctamapEscapeAttr(config.description)}">`;
    const rewriter = new HTMLRewriter()
      .on('title', {element(el) { el.setInnerContent(config.title); }});
    for (const selector of ctamapRemovableMeta) {
      rewriter.on(selector, {element(el) { el.remove(); }});
    }
    if (descriptionMeta) {
      rewriter.on('head', {element(el) { el.append(descriptionMeta, {html: true}); }});
    }
    return rewriter
      .on('head', {element(el) { el.append(metadata, {html: true}); }})
      .transform(result);
  }
};
export { ctamapSeoWorker as default };
'''.replace('ORIGINAL.fetch', f'{original}.fetch')
    target.write_text(text[:match.start()] + wrapper, encoding="utf-8")


def _ensure_twikoo(staging: Path, legacy: Path, twikoo_source: Path, legacy_html_rels):
    """Make sure legacy pages keep/load Twikoo; never touch the new dist HTML."""
    asset = staging / TWIKOO_REL
    if not asset.is_file():
        source = legacy / TWIKOO_REL
        if not source.is_file():
            source = twikoo_source
        if not source.is_file():
            raise PackageError("Twikoo loader asset is missing from legacy and tools/legacy-theme")
        if _is_link(source) or not source.is_file():
            raise PackageError("Twikoo source is not a regular file")
        _copy_file(source, asset)

    injected = 0
    for rel in sorted(legacy_html_rels):
        target = staging / rel
        if not target.is_file():
            continue
        raw = target.read_bytes()
        if TWIKOO_MARKER in raw:
            continue
        match = HEAD_END.search(raw)
        if match:
            updated = raw[:match.start()] + TWIKOO_TAG + raw[match.start():]
        else:
            updated = TWIKOO_TAG + raw
        target.write_bytes(updated)
        injected += 1
    return injected


def _bundle_worker(worker: Path, target: Path, root: Path):
    if _is_link(worker) or not worker.is_file():
        raise PackageError("cloud/worker.mjs is missing")
    node = shutil.which("node")
    if not node:
        raise PackageError("node is required to run the locally installed esbuild")
    cli = None
    for candidate_root in (root, ROOT):
        candidate = candidate_root / "node_modules" / "esbuild" / "bin" / "esbuild"
        if candidate.is_file():
            cli = candidate
            break
    if cli is None:
        raise PackageError("local esbuild not found under node_modules (run npm install offline first)")
    if _is_link(cli):
        raise PackageError("local esbuild CLI must not be a link")
    command = [
        node, str(cli), str(worker),
        "--bundle",
        "--format=esm",
        "--platform=neutral",
        "--main-fields=module,main",
        "--target=es2022",
        "--charset=utf8",
        "--legal-comments=none",
        "--log-level=error",
        f"--outfile={target}",
    ]
    try:
        result = subprocess.run(
            command, cwd=str(root), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PackageError(f"failed to run local esbuild: {type(exc).__name__}") from exc
    if result.returncode != 0:
        message = (result.stderr or result.stdout or "").strip().replace(str(root), "<root>")
        message = message[:600]
        raise PackageError(f"esbuild failed while bundling worker: {message or 'unknown error'}")
    if not target.is_file() or _is_link(target):
        raise PackageError("esbuild did not produce _worker.js")
    size = target.stat().st_size
    if size <= 0:
        raise PackageError("_worker.js is empty")
    if size > MAX_WORKER_BYTES:
        raise PackageError(f"_worker.js exceeds worker size limit ({size} > {MAX_WORKER_BYTES})")
    text = target.read_text(encoding="utf-8", errors="replace")
    if not re.search(r"\bexport\s+default\b", text) and not re.search(
        r"\bexport\s*\{[^}]*\bdefault\b[^}]*\}", text
    ):
        raise PackageError("_worker.js does not have a default ESM export")
    if "sourceMappingURL=" in text:
        raise PackageError("_worker.js must not contain inline source maps")
    return size


def scan_output(output: Path, *, max_files=None, max_file_bytes=None,
                max_total_bytes=None, max_worker_bytes=None):
    """Return (findings, stats); findings are (safe_name, reason), never bodies."""
    if max_files is None:
        max_files = MAX_FILES
    if max_file_bytes is None:
        max_file_bytes = MAX_FILE_BYTES
    if max_total_bytes is None:
        max_total_bytes = MAX_TOTAL_BYTES
    if max_worker_bytes is None:
        max_worker_bytes = MAX_WORKER_BYTES
    findings = []
    file_count = 0
    total_bytes = 0
    worker_bytes = 0
    output = output.resolve()

    def report(rel, reason):
        findings.append((_display_name(rel), reason))

    def walk_error(_error):
        findings.append(("[directory]", "directory could not be read"))

    for current, dirs, files in os.walk(output, topdown=True, followlinks=False, onerror=walk_error):
        base = Path(current)
        dirs.sort()
        files.sort()
        kept = []
        for name in dirs:
            path = base / name
            rel = path.relative_to(output).as_posix()
            if _is_link(path):
                report(rel, "linked directory not scanned")
                continue
            if name.startswith("."):
                report(rel, "hidden directory")
                continue
            if name.lower() in {"__pycache__", "node_modules", ".git"}:
                report(rel, "development or tool directory")
                continue
            kept.append(name)
        dirs[:] = kept
        for name in files:
            path = base / name
            rel = path.relative_to(output).as_posix()
            file_count += 1
            try:
                info = path.lstat()
            except OSError:
                report(rel, "file could not be inspected")
                continue
            if _is_link(path) or not stat.S_ISREG(info.st_mode):
                report(rel, "link or non-regular file not scanned")
                continue
            size = info.st_size
            total_bytes += size
            if size > max_file_bytes:
                report(rel, "file exceeds size limit")
            if rel == "_worker.js":
                worker_bytes = size
                if size > max_worker_bytes:
                    report(rel, "worker bundle exceeds size limit")
            low = name.lower()
            suffix = path.suffix.lower()
            if low.startswith("."):
                report(rel, "hidden file")
            if low == ".env" or low.startswith(".env.") or low.endswith(".env"):
                report(rel, "environment file")
                continue
            if suffix in DATABASE_EXTENSIONS or re.search(r"(?i)\.(?:sqlite3?|db3?)(?:-wal|-shm|-journal)$", low):
                report(rel, "database file")
                continue
            if suffix in KEY_EXTENSIONS:
                report(rel, "key file")
                continue
            if SENSITIVE_NAMES.search(low) and rel not in ALLOWED_SENSITIVE_NAMES:
                report(rel, "sensitive or proposal data filename")
                continue
            if suffix in TOOL_EXTENSIONS or low in {"package.json", "package-lock.json", "vite.config.js"}:
                report(rel, "build or executable tool file")
                continue
            if suffix not in TEXT_EXTENSIONS:
                continue
            if size > MAX_TEXT_SCAN_BYTES:
                report(rel, "text file exceeds scan size limit")
                continue
            try:
                data = path.read_bytes()
            except OSError:
                report(rel, "file could not be inspected")
                continue
            if len(data) > MAX_TEXT_SCAN_BYTES:
                report(rel, "text file exceeds scan size limit")
                continue
            text = data.decode("utf-8", errors="replace")
            if (WINDOWS_PATH.search(text) or UNIX_PATH.search(text)) and rel not in ALLOWED_MACHINE_PATHS:
                report(rel, "machine-private path pattern")
            if PRIVATE_KEY.search(text):
                report(rel, "private key pattern")
            if TOKEN_PATTERN.search(text):
                report(rel, "token pattern")
            if any(not PLACEHOLDER.match(match.group(1).strip()) for match in SECRET.finditer(text)):
                report(rel, "credential assignment pattern")
            if PROPOSAL_CONTENT.search(text):
                report(rel, "proposal record pattern")

    if file_count > max_files:
        findings.append(("[site]", f"file count exceeds limit ({file_count} > {max_files})"))
    if total_bytes > max_total_bytes:
        findings.append(("[site]", f"total size exceeds limit ({total_bytes} > {max_total_bytes})"))
    findings.sort()
    return findings, {"files": file_count, "bytes": total_bytes, "workerBytes": worker_bytes}


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def build(public_pages, *, output=None, legacy=None, dist=None, compat=None,
          worker=None, twikoo_source=None, root=None):
    """Assemble and verify the publish directory, returning a summary dict."""
    root_path = Path(root).resolve() if root is not None else ROOT
    runtime = root_path / "runtime"
    output_path = _resolve_path(output if output is not None else "runtime/cloud-pages", root_path)
    legacy_path = _resolve_path(legacy if legacy is not None else "legacy", root_path)
    dist_path = _resolve_path(dist if dist is not None else "dist", root_path)
    compat_path = _resolve_path(compat if compat is not None else "compat/legacy-route-map.json", root_path)
    worker_path = _resolve_path(worker if worker is not None else "cloud/worker.mjs", root_path)
    twikoo_path = _resolve_path(
        twikoo_source if twikoo_source is not None else "tools/legacy-theme/twikoo.js", root_path
    )
    public_path = _resolve_path(public_pages, root_path)

    # Destination policy: new/empty directory strictly inside runtime/, never
    # overlapping an input tree.
    if _is_link(output_path):
        raise PackageError("output directory must not be a symbolic link or junction")
    if output_path == runtime or runtime not in output_path.parents:
        raise PackageError("output directory must be created inside runtime/")
    if output_path.exists():
        if not output_path.is_dir():
            raise PackageError("output path exists and is not a directory")
        if any(output_path.iterdir()):
            raise PackageError("output directory must be new or empty")
    for label, source in (
        ("legacy", legacy_path), ("dist", dist_path), ("compat", compat_path),
        ("worker", worker_path), ("public-pages", public_path),
    ):
        if _overlaps(output_path, source):
            raise PackageError(f"output directory must be separate from {label}")

    if not legacy_path.is_dir() or _is_link(legacy_path):
        raise PackageError("legacy/ directory is missing")
    if not dist_path.is_dir() or _is_link(dist_path):
        raise PackageError("dist/ directory is missing")
    if not public_path.is_dir() or _is_link(public_path):
        raise PackageError("--public-pages directory is missing")
    # 防止缺少历史索引或沿用旧构建中的年度差异。
    for name in ['index.json', *(f'diffs/{year}.json' for year in range(1949, 2027))]:
        payload = dist_path / 'changes' / name
        source = root_path / 'public' / 'changes' / name
        if not payload.is_file() or _is_link(payload) or not payload.stat().st_size:
            raise PackageError(f'missing changes/{name}')
        if source.exists() and source.read_bytes() != payload.read_bytes():
            raise PackageError(f'stale changes/{name}')
        records = json.loads(payload.read_bytes())
        if not isinstance(records, list) or (name == 'index.json' and not records):
            raise PackageError(f'invalid changes/{name}')
    # Never allow the local annual pages (dist/years) to be passed as public.
    local_years = (dist_path / "years").resolve()
    dist_res = dist_path.resolve()
    if _overlaps(public_path, dist_res) or _overlaps(public_path, local_years):
        raise PackageError("--public-pages must be a separate public build, not local dist/annual pages")
    if compat_path.is_dir() or _is_link(compat_path) or not compat_path.is_file():
        raise PackageError("compat/legacy-route-map.json is missing")
    if not worker_path.is_file() or _is_link(worker_path):
        raise PackageError("cloud/worker.mjs is missing")
    dist_index = dist_path / "index.html"
    if _is_link(dist_index) or not dist_index.is_file():
        raise PackageError("dist/index.html is missing; build the new site first")

    years_root, pub_root, year_sources, public_sitemap = _validate_public_years(public_path)
    redirect_rules = _validate_redirect_map(compat_path)

    # Validate trees early (links/conflicts) before writing anything.
    legacy_rels = {rel for rel, _p, _i in _walk_source(legacy_path)}
    dist_rels = {
        rel for rel, _p, _i in _walk_source(
            dist_path, skip_top_dirs=("years",), skip_top_files=("sitemap-years.xml",)
        )
    }
    # Public tree is walked once to reject links before writing anything.
    _ = {rel for rel, _p, _i in _walk_source(years_root)}

    runtime.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".cloud-pages-staging-", dir=str(runtime)))
    try:
        # 1. Old legacy mirror (Twikoo loader already present in its HTML).
        _copy_tree(legacy_path, staging)
        legacy_html_rels = {rel for rel in legacy_rels if rel.lower().endswith((".html", ".htm"))}

        # 2. New Vite site overlay; local dist/years and dist sitemap are skipped.
        _copy_tree(dist_path, staging, skip_top_dirs=("years",), skip_top_files=("sitemap-years.xml",))
        overlaid = set(dist_rels)

        # 3. Public annual pages only.
        for rel, path, _info in _walk_source(years_root):
            _copy_file(path, staging / "years" / rel)
            overlaid.add(f"years/{rel}")
        if public_sitemap is not None:
            _copy_file(public_sitemap, staging / "sitemap-years.xml")
            overlaid.add("sitemap-years.xml")
        else:
            (staging / "sitemap-years.xml").write_bytes(_render_sitemap_years())
            overlaid.add("sitemap-years.xml")

        # 4. Known SPA routes: dist route file if built, otherwise dist index
        #    fallback, so /atlas/, /download/, etc. always resolve statically.
        dist_index_bytes = dist_index.read_bytes()
        for route in SPA_ROUTES:
            rel = f"{route}/index.html"
            if rel in dist_rels:
                continue
            target = staging / rel
            if target.exists() and target.is_dir():
                raise PackageError(f"route path conflicts with a directory: {route}")
            _copy_file(dist_index, target)
            overlaid.add(rel)

        # 5. Twikoo on surviving legacy HTML only; never on the new site/pages.
        surviving_legacy_html = legacy_html_rels - overlaid
        injected = _ensure_twikoo(staging, legacy_path, twikoo_path, surviving_legacy_html)
        if not (staging / TWIKOO_REL).is_file():
            raise PackageError("Twikoo loader asset is missing in assembled site")

        # 6. Preserve existing crawler rules and advertise the annual sitemap.
        _ensure_robots(staging)

        # Legacy URL compatibility rules.
        (staging / "_redirects").write_bytes(_render_redirects(redirect_rules))

        # 7. Bundle the worker and add route-specific metadata to its responses.
        _bundle_worker(worker_path, staging / "_worker.js", root_path)
        _add_seo_wrapper(staging / "_worker.js")
        worker_bytes = (staging / "_worker.js").stat().st_size
        if worker_bytes > MAX_WORKER_BYTES:
            raise PackageError("_worker.js exceeds worker size limit after metadata wrapper")

        # 8. Verify the new homepage/routes/public years are exactly the sources.
        if (staging / "index.html").read_bytes() != dist_index_bytes:
            raise PackageError("assembled homepage does not match dist/index.html")
        for route in SPA_ROUTES:
            rel = f"{route}/index.html"
            expected_source = dist_path / rel if rel in dist_rels else dist_index
            if (staging / rel).read_bytes() != expected_source.read_bytes():
                raise PackageError(f"assembled route does not match dist: {rel}")
        # Every other dist file (including changes/index.json and
        # changes/diffs/YYYY.json) must be present byte-for-byte.
        for rel in sorted(dist_rels):
            if rel == "robots.txt":  # Existing rules are preserved with one sitemap directive added.
                continue
            if not (staging / rel).is_file():
                raise PackageError(f"assembled site is missing a dist file: {rel}")
            if (staging / rel).read_bytes() != (dist_path / rel).read_bytes():
                raise PackageError(f"assembled dist file was modified: {rel}")
        for year in YEARS:
            rel = f"years/{year}/index.html"
            if (staging / rel).read_bytes() != year_sources[year].read_bytes():
                raise PackageError(f"assembled year page does not match --public-pages: {year}")
            if rel in legacy_rels:  # pragma: no cover - legacy has no /years
                raise PackageError("legacy unexpectedly contains annual pages")
        for rel in surviving_legacy_html:
            target = staging / rel
            if target.is_file() and TWIKOO_MARKER not in target.read_bytes():
                raise PackageError(f"legacy page missing Twikoo loader: {rel}")

        # 9. Sensitive-file/content and size gate before publishing anything.
        findings, stats = scan_output(staging)
        if findings:
            details = "; ".join(f"{name}: {reason}" for name, reason in findings[:20])
            more = "" if len(findings) <= 20 else f" (+{len(findings) - 20} more)"
            raise PackageError(f"publish directory failed safety scan: {details}{more}")

        # 10. Promote from the staging directory.  On Windows a scanner can
        # briefly hold freshly copied files, so retry rename and then fall back
        # to an explicit copy rather than publishing a partially moved tree.
        if output_path.exists():
            output_path.rmdir()  # verified empty above
        last_error = None
        for _attempt in range(20):
            try:
                staging.rename(output_path)
                last_error = None
                break
            except PermissionError as exc:  # pragma: no cover - Windows timing
                last_error = exc
                time.sleep(0.25)
        if last_error is not None:  # pragma: no cover - Windows file locking
            try:
                shutil.copytree(staging, output_path, copy_function=shutil.copyfile)
            except BaseException as exc:
                shutil.rmtree(output_path, ignore_errors=True)
                raise PackageError("could not move the staged site into place (file may be in use)") from exc
            shutil.rmtree(staging, ignore_errors=True)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    return {
        "output": output_path,
        "files": stats["files"],
        "bytes": stats["bytes"],
        "workerBytes": worker_bytes,
        "redirects": len(redirect_rules),
        "legacyFiles": len(legacy_rels),
        "publicYears": len(year_sources),
        "routes": ("/",) + tuple(f"/{route}/" for route in SPA_ROUTES),
        "twikooInjected": injected,
        "sitemap": "public" if public_sitemap is not None else "generated",
    }


def main(argv=None, *, root=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--public-pages", required=True,
        help="separately built public annual pages (years/YYYY/index.html or YYYY/index.html, 1949..2026)",
    )
    parser.add_argument(
        "--output", default=None,
        help="new/empty output directory inside runtime/ (default: runtime/cloud-pages)",
    )
    args = parser.parse_args(argv)
    try:
        summary = build(args.public_pages, output=args.output, root=root)
    except (PackageError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(
        f"packaged {summary['files']} files ({summary['bytes']} bytes) -> {summary['output']}; "
        f"_worker.js {summary['workerBytes']} bytes; redirects {summary['redirects']}; "
        f"public years {summary['publicYears']}; twikoo injected {summary['twikooInjected']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
