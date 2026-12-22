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
* Public parent-relation data is optional and external: an explicit
  ``--relations-root`` (or ``CTAMAP_RELATIONS_ROOT``) containing ``index.json``
  and ``by-year/YYYY/XXXXXX.json`` is validated (schema, sourceVersionId,
  bytes/SHA pins, no extra files) and copied to ``relations/``.  When a root is
  configured a matching ``sourceVersionId`` pin is REQUIRED (explicit
  ``--relations-source-version-id`` / ``CTAMAP_RELATIONS_SOURCE_VERSION_ID`` /
  ``runtime/paths.json`` key); optional ``--relations-index-sha256`` pins the
  exact index bytes.  Implicit ``public/relations``, ``dist/relations`` or
  ``legacy/relations`` trees are never mounted; when no root is configured the
  site is packaged without ``/relations/`` assets.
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
import hashlib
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
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import relations_reader  # noqa: E402

RELATIONS_INDEX_SCHEMA = relations_reader.INDEX_SCHEMA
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
SPA_ROUTES = ("atlas", "download", "edit", "guide", "review", "admin", "compare", "changes", "login", "clues")
SITE_ORIGIN = "https://www.shengshixian.com"

# Published annual figure pins; if dist ships the asset or a page references
# it, the bytes must match this pin instead of a silently replaced image.
PINNED_PUBLIC_FIGURES = {
    "img/years/1999/annual-1999-macau-820000-prefecture.png": {
        "bytes": 320145,
        "sha256": "1b9ad3c411187dbbdf657d5bceb93d6c19656bea11c412037ebe4ad9f1389e33",
    },
}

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


ANNUAL_MEDIA_SCHEMA = "ctamap.annual_media.v1"
ANNUAL_MEDIA_MANIFEST_NAME = "media.json"
ANNUAL_MEDIA_PUBLIC_LICENSE_STATUSES = frozenset({"public-license-verified", "approved-public"})
_ANNUAL_MEDIA_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_ANNUAL_MEDIA_PATH_RE = re.compile(r"^assets/[A-Za-z0-9][A-Za-z0-9._/-]*$")
_ANNUAL_MEDIA_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_ANNUAL_MEDIA_FORBIDDEN_TOKENS = ("legacy", "pages/", "pics", "public-simplified")
_ANNUAL_LEGACY_FIXED_IMG_RE = re.compile(r"^/img/years/[0-9]{4}/[A-Za-z0-9][A-Za-z0-9._/-]*$")


class _AnnualMediaHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.figures = []
        self.all_imgs = []
        self._current = None

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attrd = {str(key).lower(): ("" if value is None else value) for key, value in attrs}
        if tag == "figure":
            self._current = {"attrs": attrd, "imgs": []}
            self.figures.append(self._current)
        elif tag == "img":
            self.all_imgs.append(attrd)
            if self._current is not None:
                self._current["imgs"].append(attrd)
            else:
                self.figures.append({"attrs": {}, "imgs": [attrd], "orphan": True})

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() == "figure":
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag.lower() == "figure":
            self._current = None


def _annual_sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _annual_require_sha(value, label: str) -> str:
    if not isinstance(value, str) or not _ANNUAL_MEDIA_SHA_RE.fullmatch(value):
        raise PackageError(f"{label} 必须是 64 位小写 sha256")
    return value


def _annual_require_int(value, label: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise PackageError(f"{label} 必须是 >= {minimum} 的整数")
    return value


def _annual_require_text(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PackageError(f"{label} 必须是非空字符串")
    return value.strip()


def _annual_require_rel(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PackageError(f"{label} 必须是非空相对路径")
    text = value.strip()
    if "\\" in text or text.startswith("/") or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", text):
        raise PackageError(f"{label} 必须是 assets/ 下的站内相对路径")
    if not _ANNUAL_MEDIA_PATH_RE.fullmatch(text):
        raise PackageError(f"{label} 必须匹配 assets/<文件名>")
    if any(part in ("", ".", "..") for part in text.split("/")):
        raise PackageError(f"{label} 不得含穿越或空路径段")
    if any(token in text.lower() for token in _ANNUAL_MEDIA_FORBIDDEN_TOKENS):
        raise PackageError(f"{label} 不得来自旧归档/旧图库：{text}")
    if Path(text).suffix.lower() not in _ANNUAL_MEDIA_SUFFIXES:
        raise PackageError(f"{label} 仅支持 png/jpg/jpeg/webp 图件：{text}")
    return text


def _annual_legacy_fixed_image_for_year(attrs: dict, year: int) -> bool:
    """Existing built-in /img/years/YYYY/ figures stay outside media.json."""
    src = (attrs.get("src") or "").strip()
    prefix = f"/img/years/{year}/"
    if not src.startswith(prefix):
        return False
    if not _ANNUAL_LEGACY_FIXED_IMG_RE.fullmatch(src):
        return False
    if any(part in ("", ".", "..") for part in src.lstrip("/").split("/")):
        return False
    return Path(src).suffix.lower() in _ANNUAL_MEDIA_SUFFIXES


def _load_public_media_manifest(years_root: Path, year: int):
    manifest_path = years_root / str(year) / ANNUAL_MEDIA_MANIFEST_NAME
    if _is_link(manifest_path):
        raise PackageError(f"{year} 年度媒体清单不是常规文件")
    if not manifest_path.exists():
        return None
    if not manifest_path.is_file():
        raise PackageError(f"{year} 年度媒体清单不是常规文件")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise PackageError(f"{year} 年度媒体清单无法读取或不是有效 JSON") from exc
    if not isinstance(raw, dict):
        raise PackageError(f"{year} 年度媒体清单必须是 JSON 对象")
    if raw.get("schema") != ANNUAL_MEDIA_SCHEMA:
        raise PackageError(f"{year} 年度媒体清单 schema 必须为 {ANNUAL_MEDIA_SCHEMA}")
    if raw.get("year") not in (year, str(year)):
        raise PackageError(f"{year} 年度媒体清单年份不匹配")
    top_release_ready = raw.get("release_ready", False)
    if not isinstance(top_release_ready, bool):
        raise PackageError(f"{year} 年度媒体清单 release_ready 必须是布尔值")
    items = raw.get("figures", [])
    if not isinstance(items, list):
        raise PackageError(f"{year} 年度媒体清单 figures 必须是数组")
    figures = []
    seen_paths = set()
    seen_roles = set()
    for index, item in enumerate(items):
        label = f"{year} media.figures[{index}]"
        if not isinstance(item, dict):
            raise PackageError(f"{label} 必须是对象")
        if "year" in item and item.get("year") not in (year, str(year)):
            raise PackageError(f"{label} year 与页面年份不匹配")
        rel_path = _annual_require_rel(item.get("path"), f"{label}.path")
        if rel_path in seen_paths:
            raise PackageError(f"{label} 图件路径重复：{rel_path}")
        seen_paths.add(rel_path)
        role = _annual_require_text(item.get("figure_role"), f"{label}.figure_role")
        if role in seen_roles:
            raise PackageError(f"{label} figure_role 重复：{role}")
        seen_roles.add(role)
        source_year = _annual_require_int(item.get("source_year"), f"{label}.source_year", minimum=1)
        width = _annual_require_int(item.get("width"), f"{label}.width", minimum=1)
        height = _annual_require_int(item.get("height"), f"{label}.height", minimum=1)
        if width > 100000 or height > 100000:
            raise PackageError(f"{label} 图件尺寸超出上限")
        alt = _annual_require_text(item.get("alt"), f"{label}.alt")
        caption = _annual_require_text(item.get("caption"), f"{label}.caption")
        comparison_kind = _annual_require_text(item.get("comparison_kind"), f"{label}.comparison_kind")
        license_status = item.get("license_status")
        if license_status not in ANNUAL_MEDIA_PUBLIC_LICENSE_STATUSES:
            raise PackageError(
                f"{label} 配图许可未公开清权（{license_status!r}）；"
                "license_unconfirmed/internal-only-* 不得进入公网打包"
            )
        license_text = _annual_require_text(item.get("license"), f"{label}.license")
        evidence_sha = _annual_require_sha(item.get("evidence_sha256"), f"{label}.evidence_sha256")
        dataset_sha = _annual_require_sha(item.get("dataset_sha256"), f"{label}.dataset_sha256")
        dataset_file = _annual_require_text(item.get("dataset_file"), f"{label}.dataset_file")
        release_ready = item.get("release_ready", top_release_ready)
        if not isinstance(release_ready, bool):
            raise PackageError(f"{label}.release_ready 必须是布尔值")

        year_dir = (years_root / str(year)).resolve()
        asset_path = (years_root / str(year) / Path(*rel_path.split("/"))).resolve()
        try:
            asset_path.relative_to(year_dir)
        except ValueError as exc:
            raise PackageError(f"{label} 图件路径越出 years/{year}") from exc
        if _is_link(asset_path) or not asset_path.is_file():
            raise PackageError(f"{label} 图件文件缺失或不是常规文件：{rel_path}")
        data = asset_path.read_bytes()
        declared_bytes = _annual_require_int(item.get("bytes"), f"{label}.bytes", minimum=0)
        if len(data) != declared_bytes:
            raise PackageError(f"{label} 图件字节数与清单不一致：{rel_path}")
        image_sha = _annual_require_sha(item.get("sha256"), f"{label}.sha256")
        if _annual_sha256_bytes(data) != image_sha:
            raise PackageError(f"{label} 图件实际 SHA256 与清单不一致：{rel_path}")
        source_sha = _annual_require_sha(item.get("source_sha256"), f"{label}.source_sha256")
        if source_sha != image_sha:
            raise PackageError(f"{label} source_sha256 必须等于实际图件 sha256")
        if "source_image_sha256" in item:
            source_image_sha = _annual_require_sha(
                item.get("source_image_sha256"), f"{label}.source_image_sha256"
            )
            if source_image_sha != image_sha:
                raise PackageError(f"{label} source_image_sha256 必须等于实际图件 sha256")
        if dataset_sha == image_sha:
            raise PackageError(f"{label} 同源数据 SHA 与图像 SHA 必须属于不同值类")
        figures.append(
            {
                "path": rel_path,
                "bytes": declared_bytes,
                "sha256": image_sha,
                "source_sha256": image_sha,
                "source_image_sha256": image_sha,
                "dataset_file": dataset_file,
                "dataset_sha256": dataset_sha,
                "source_year": source_year,
                "comparison_kind": comparison_kind,
                "figure_role": role,
                "width": width,
                "height": height,
                "alt": alt,
                "caption": caption,
                "license": license_text,
                "license_status": license_status,
                "evidence_sha256": evidence_sha,
                "evidence_label": item.get("evidence_label", "") if isinstance(item.get("evidence_label"), str) else "",
                "release_ready": release_ready,
            }
        )

    assets_dir = years_root / str(year) / "assets"
    declared_paths = {figure["path"] for figure in figures}
    actual_paths = set()
    if assets_dir.exists():
        if _is_link(assets_dir) or not assets_dir.is_dir():
            raise PackageError(f"{year} 年度图件目录不是常规目录")
        for current, dirs, files in os.walk(assets_dir, topdown=True, followlinks=False):
            base = Path(current)
            for name in list(dirs):
                if _is_link(base / name):
                    raise PackageError(f"{year} 年度图件目录不得含链接")
            for name in files:
                file_path = base / name
                if _is_link(file_path) or not file_path.is_file():
                    raise PackageError(f"{year} 年度图件必须是常规文件")
                rel = (file_path.relative_to(years_root / str(year))).as_posix()
                actual_paths.add(rel)
    extra = sorted(actual_paths - declared_paths)
    if extra:
        raise PackageError(f"{year} 年度图件目录含未在媒体清单声明的文件：{extra[0]}")
    missing = sorted(declared_paths - actual_paths)
    if missing:
        raise PackageError(f"{year} 年度媒体清单声明的图件缺失：{missing[0]}")
    return figures


def _validate_public_media_year(years_root: Path, year: int, page_text: str) -> int:
    parser = _AnnualMediaHTMLParser()
    parser.feed(page_text)
    parser.close()
    figures = _load_public_media_manifest(years_root, year)
    managed_figures = []
    managed_img_count = 0
    for node in parser.figures:
        imgs = node.get("imgs") or []
        if not imgs:
            managed_figures.append(node)
            continue
        legacy_flags = [_annual_legacy_fixed_image_for_year(img, year) for img in imgs]
        if all(legacy_flags):
            continue
        if any(legacy_flags):
            raise PackageError(f"{year} 页面图件混合固定图与年度媒体清单图")
        managed_figures.append(node)
        managed_img_count += len(imgs)

    assets_dir = years_root / str(year) / "assets"
    if figures is None:
        if _is_link(assets_dir) or assets_dir.exists():
            raise PackageError(f"{year} 存在年度图件资产但缺少 years/{year}/{ANNUAL_MEDIA_MANIFEST_NAME} 年度媒体清单")
        if managed_figures or managed_img_count:
            raise PackageError(f"{year} 页面含图片但缺少 years/{year}/{ANNUAL_MEDIA_MANIFEST_NAME} 年度媒体清单")
        return 0
    if not figures:
        if managed_figures or managed_img_count:
            raise PackageError(f"{year} 页面含未在媒体清单声明的图片")
        return 0
    if len(managed_figures) != len(figures) or managed_img_count != len(figures):
        raise PackageError(f"{year} 页面 figure 数量与年度媒体清单不一致")
    for index, (node, figure) in enumerate(zip(managed_figures, figures)):
        attrs = node.get("attrs") or {}
        if "data-source-sha256" in attrs:
            raise PackageError(f"{year} 页面含歧义属性 data-source-sha256")
        expected = {
            "data-page-year": str(year),
            "data-source-year": str(figure["source_year"]),
            "data-comparison-kind": figure["comparison_kind"],
            "data-figure-role": figure["figure_role"],
            "data-image-sha256": figure["sha256"],
            "data-source-image-sha256": figure["source_image_sha256"],
            "data-dataset-sha256": figure["dataset_sha256"],
            "data-dataset-file": figure["dataset_file"],
            "data-evidence-sha256": figure["evidence_sha256"],
            "data-license-status": figure["license_status"],
            "data-release-ready": "true" if figure["release_ready"] else "false",
        }
        for key, expected_value in expected.items():
            if attrs.get(key) != expected_value:
                raise PackageError(
                    f"{year} 第 {index + 1} 张图件页面属性 {key} 与媒体清单不一致"
                )
        if attrs.get("data-license-status") not in ANNUAL_MEDIA_PUBLIC_LICENSE_STATUSES:
            raise PackageError(f"{year} 第 {index + 1} 张图件许可未公开清权")
        imgs = node.get("imgs") or []
        if len(imgs) != 1:
            raise PackageError(f"{year} 第 {index + 1} 张图件必须且只能有 1 个 img")
        img_attrs = imgs[0]
        if "data-source-sha256" in img_attrs:
            raise PackageError(f"{year} 页面含歧义属性 data-source-sha256")
        src = (img_attrs.get("src") or "").strip()
        if not src or src.startswith(("data:", "http://", "https://", "/")) or ".." in src or "\\" in src:
            raise PackageError(f"{year} 第 {index + 1} 张图件含不允许的图片地址")
        normalized_src = src[2:] if src.startswith("./") else src
        if normalized_src != figure["path"]:
            raise PackageError(f"{year} 第 {index + 1} 张图件 img src 与媒体清单不一致")
        if (img_attrs.get("alt") or "") != figure["alt"]:
            raise PackageError(f"{year} 第 {index + 1} 张图件 img alt 与媒体清单不一致")
        if img_attrs.get("width") != str(figure["width"]):
            raise PackageError(f"{year} 第 {index + 1} 张图件 img width 与媒体清单不一致")
        if img_attrs.get("height") != str(figure["height"]):
            raise PackageError(f"{year} 第 {index + 1} 张图件 img height 与媒体清单不一致")
    return len(figures)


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

    for year in YEARS:
        try:
            page_text = sources[year].read_bytes().decode("utf-8", errors="replace")
        except OSError as exc:
            raise PackageError(f"public annual page is unreadable: {year}") from exc
        _validate_public_media_year(years_root, year, page_text)

    index_path = years_root / "index.html"
    try:
        index_info = index_path.lstat()
    except FileNotFoundError:
        index_info = None
    except OSError as exc:
        raise PackageError("public years index.html could not be inspected") from exc
    if index_info is not None:
        if _is_link(index_path) or not stat.S_ISREG(index_info.st_mode):
            raise PackageError("public years index.html is not a regular file")
        if index_info.st_size <= 0:
            raise PackageError("public years index.html is empty")
        if index_info.st_size > MAX_TEXT_SCAN_BYTES:
            raise PackageError("public years index.html exceeds scan size limit")
        try:
            index_text = index_path.read_bytes().decode("utf-8", errors="replace")
        except OSError as exc:
            raise PackageError("public years index.html is unreadable") from exc
        if INTERNAL_YEAR_PAGE_MARKER.search(index_text):
            raise PackageError("public years index.html contains an internal maintenance marker")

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


def _verify_pinned_public_figures(dist_path: Path, year_sources: dict):
    """Reject missing/tampered published annual figures referenced by year pages."""
    for rel, pin in sorted(PINNED_PUBLIC_FIGURES.items()):
        asset = dist_path / rel
        referenced = False
        needle = ("/" + rel).encode("utf-8")
        for year in sorted(year_sources):
            try:
                page_bytes = year_sources[year].read_bytes()
            except OSError as exc:
                raise PackageError(f"public year page is unreadable: {year}") from exc
            if needle in page_bytes:
                referenced = True
                break
        if not referenced and not asset.exists():
            continue
        if _is_link(asset) or not asset.is_file():
            raise PackageError(f"pinned public figure is not a regular file: {rel}")
        info = asset.lstat()
        if info.st_size != pin["bytes"]:
            raise PackageError(f"pinned public figure bytes mismatch: {rel}")
        try:
            digest = hashlib.sha256(asset.read_bytes()).hexdigest()
        except OSError as exc:
            raise PackageError(f"pinned public figure is unreadable: {rel}") from exc
        if digest != pin["sha256"]:
            raise PackageError(f"pinned public figure SHA mismatch: {rel}")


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
  admin: { title: "管理后台 · CTAmap", description: "CTAmap 管理后台。", public: false },
  login: { title: "登录 · CTAmap", description: "使用邮箱验证码或 GitHub 登录 CTAmap 账户。", public: false },
  clues: { title: "提供线索 · CTAmap", description: "提交行政区划线索、补充资料或公开留言，并查看本人提交记录。", public: false }
};
const ctamapPrivatePages = new Set(['review', 'admin', 'login', 'clues']);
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
    const match = /^\/(?:(atlas|download|edit|guide|compare|changes|review|admin|login|clues)(?:\/+index\.htm)?\/*|index\.htm)?$/i.exec(path);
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
          worker=None, twikoo_source=None, root=None, relations_root=None,
          relations_source_version=None, relations_index_sha256=None):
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
    try:
        relations_config = relations_reader.resolve_config(
            root_path,
            root=relations_root,
            source_version=relations_source_version,
            index_sha256=relations_index_sha256,
        )
    except relations_reader.RelationsDataError as exc:
        raise PackageError(str(exc)) from exc
    relations_path = relations_config.root if relations_config is not None else None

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
    overlap_sources = [
        ("legacy", legacy_path), ("dist", dist_path), ("compat", compat_path),
        ("worker", worker_path), ("public-pages", public_path),
    ]
    if relations_path is not None:
        overlap_sources.append(("relations-root", relations_path))
    for label, source in overlap_sources:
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
        try:
            records = json.loads(payload.read_bytes())
        except ValueError as exc:
            raise PackageError(f'invalid changes/{name}') from exc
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
    _verify_pinned_public_figures(dist_path, year_sources)
    redirect_rules = _validate_redirect_map(compat_path)

    # Explicit optional relation data: validate schema/version/pins before staging.
    relations_info = None
    if relations_config is not None:
        try:
            relations_info = relations_reader.validate_relations_tree(
                relations_config.root,
                expected_version=relations_config.source_version,
                expected_index_sha256=relations_config.index_sha256,
            )
        except relations_reader.RelationsDataError as exc:
            raise PackageError(str(exc)) from exc

    # Validate trees early (links/conflicts) before writing anything.
    # Implicit relations trees are never mounted; only relations_path may supply
    # /relations/ assets, so stale public/dist/legacy copies cannot leak in.
    legacy_rels = {
        rel for rel, _p, _i in _walk_source(legacy_path, skip_top_dirs=("relations",))
    }
    dist_rels = {
        rel for rel, _p, _i in _walk_source(
            dist_path, skip_top_dirs=("years", "relations"),
            skip_top_files=("sitemap-years.xml",),
        )
    }
    # Public tree is walked once to reject links before writing anything.
    public_tree_rels = {rel for rel, _p, _i in _walk_source(years_root)}

    runtime.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".cloud-pages-staging-", dir=str(runtime)))
    try:
        # 1. Old legacy mirror (Twikoo loader already present in its HTML).
        _copy_tree(legacy_path, staging, skip_top_dirs=("relations",))
        legacy_html_rels = {rel for rel in legacy_rels if rel.lower().endswith((".html", ".htm"))}

        # 2. New Vite site overlay; local dist/years, dist/relations and sitemap are skipped.
        _copy_tree(
            dist_path, staging, skip_top_dirs=("years", "relations"),
            skip_top_files=("sitemap-years.xml",),
        )
        overlaid = set(dist_rels)

        # 2b. Optional explicit public parent-relation static assets.
        relations_rels = set()
        if relations_info is not None:
            for rel in sorted(relations_info["rels"]):
                _copy_file(relations_path / rel, staging / "relations" / rel)
                relations_rels.add(f"relations/{rel}")
            overlaid.update(relations_rels)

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
        for rel in sorted(relations_rels):
            if not (staging / rel).is_file():
                raise PackageError(f"assembled site is missing a relations file: {rel}")
            source_rel = rel[len("relations/"):]
            if (staging / rel).read_bytes() != (relations_path / source_rel).read_bytes():
                raise PackageError(f"assembled relations file was modified: {rel}")
        for rel in sorted(public_tree_rels):
            source_rel = Path(*rel.split("/"))
            staged_file = staging / "years" / source_rel
            if not staged_file.is_file() or staged_file.read_bytes() != (years_root / source_rel).read_bytes():
                raise PackageError(f"assembled public file does not match --public-pages: {rel}")
        for year in YEARS:
            rel = f"years/{year}/index.html"
            if (staging / rel).read_bytes() != year_sources[year].read_bytes():
                raise PackageError(f"assembled year page does not match --public-pages: {year}")
            if rel in legacy_rels:  # pragma: no cover - legacy has no /years
                raise PackageError("legacy unexpectedly contains annual pages")
        years_index_src = years_root / "index.html"
        if years_index_src.is_file():
            years_index_rel = "years/index.html"
            if not (staging / years_index_rel).is_file():
                raise PackageError("assembled site is missing years/index.html")
            if (staging / years_index_rel).read_bytes() != years_index_src.read_bytes():
                raise PackageError("assembled years index does not match --public-pages")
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
        "relationsFiles": (relations_info or {}).get("files", 0),
        "relationsBytes": (relations_info or {}).get("bytes", 0),
        "relationsSourceVersionId": (relations_info or {}).get("sourceVersionId"),
        "relationsIndexSha256": (relations_info or {}).get("indexSha256"),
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
    parser.add_argument(
        "--relations-root", default=None,
        help="explicit public parent-relation data root (index.json + by-year/); "
             "omitted means no /relations/ assets are packaged",
    )
    parser.add_argument(
        "--relations-source-version-id", default=None,
        help="required when a relations root is configured: expected index sourceVersionId (64 hex)",
    )
    parser.add_argument(
        "--relations-index-sha256", default=None,
        help="optional expected relations/index.json sha256 pin (64 hex)",
    )
    args = parser.parse_args(argv)
    try:
        summary = build(args.public_pages, output=args.output, root=root,
                        relations_root=args.relations_root,
                        relations_source_version=args.relations_source_version_id,
                        relations_index_sha256=args.relations_index_sha256)
    except (PackageError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(
        f"packaged {summary['files']} files ({summary['bytes']} bytes) -> {summary['output']}; "
        f"_worker.js {summary['workerBytes']} bytes; redirects {summary['redirects']}; "
        f"public years {summary['publicYears']}; relations {summary['relationsFiles']}; "
        f"index {summary['relationsIndexSha256'] or '-'}; twikoo injected {summary['twikooInjected']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
