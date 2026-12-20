#!/usr/bin/env python3
"""Minimal production-shaped offline assembler for a Cloudflare Pages Advanced
Mode auth-only overlay on the existing static VuePress site.

This script:
  * copies every existing old static asset byte-for-byte (never rewrites old
    HTML/CSS/JS/downloads; refuses links/junctions);
  * verifies the frozen cloud/accounts.mjs and cloud/mail-tencent-ses.mjs
    SHA-256 bindings before bundling;
  * adds only ``_worker.js``, ``login/index.html`` and auth-only header rules,
    plus missing legacy URL alias rules in ``_redirects``;
  * merges (never blindly overwrites) an existing ``_headers``/``_redirects``:
    old lines are preserved, required ``/api/auth/*`` headers are inserted or
    verified, missing alias rules are appended, and conflicts fail closed;
  * never talks to Cloudflare, never runs wrangler, never touches git and never
    uploads anything.

The worker template ``auth_overlay_worker.mjs`` handles only ``/api/auth/*``
(via the real accounts.mjs), preserves old alias redirects, and returns every
other request unchanged through ``env.ASSETS.fetch(request)``.  Dynamic auth
responses always carry no-store/no-cache/no-referrer headers in the worker
itself, independent of whether Pages applies ``_headers`` to worker output.
Old static responses do not get the auth-only Referrer-Policy header.

Usage:
  python -B cloud/package_auth_overlay.py \
      --static-root <existing old static tree> --output <new output dir>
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
from pathlib import Path

# Exact frozen objects for the auth/Tencent-SES/GitHub-callback candidate and
# fixed full SHA-256 bindings. EOL variants (LF worktree vs CRLF archive) of
# the same normalized object are distinguished and reported; no flag can skip
# a check.
FROZEN_ACCOUNTS_KNOWN_RAW_SHA256 = "e4ddef9b253fa28947651be424ff13c3c95189c1ec8113f2d1526ca5c3841686"
FROZEN_ACCOUNTS_LF_SHA256 = "e4ddef9b253fa28947651be424ff13c3c95189c1ec8113f2d1526ca5c3841686"
FROZEN_ACCOUNTS_GIT_BLOB = "ac37696851fab91d5b35dbd7635db7a9bb9ac1b0"
FROZEN_TENCENT_SES_LF_SHA256 = "b7ed2361473b8ae1a9db0ae69a9dc21320081c4ee5c516eafe322e11aa8a49b1"
FROZEN_TENCENT_SES_GIT_BLOB = "a7d385e3ec879a33062b569c1159f4a213049d01"
FROZEN_SESSION_LF_SHA256 = "4c8a77cbc7b044fd8d10b736ca70de53258aabfb9b866a1be7e557241f9c644d"
FROZEN_SESSION_GIT_BLOB = "8c299fad3113e6410585f1659ebda91375c2a72e"
FROZEN_IDENTITY_LF_SHA256 = "80375087063be07cb3ae2c5d296b40bd6b77358ebfbd3eb0f854d447eb3b0da3"
FROZEN_IDENTITY_GIT_BLOB = "3ec34c3913b0877926b9296d807b129d6cfbf675"
FROZEN_ROUTE_MAP_LF_SHA256 = "22d1c7ac1defbf07ddff8d843c37b0e228c450062793c34a698d8bdc045de0a5"
FROZEN_ROUTE_MAP_GIT_BLOB = "24b78cd356e8f336759369ea790c941e17c323cd"
FROZEN_WORKER_TEMPLATE_LF_SHA256 = "723ac5e210c9e22dc43cde178bceeec6522340b1e7ed1c976fbed4b47f2447a9"
FROZEN_WORKER_TEMPLATE_GIT_BLOB = "75bf45f11b2f3e21c2e61e30d552ebeeddd589cf"
FROZEN_ESBUILD_WRAPPER_SHA256 = "3d1037d9a128440856daec17f4358ebb465b73823858a88a5fe1ce702cc17944"
FROZEN_ESBUILD_BINARY_SHA256 = "cae1bbc86f4df800b01d99e28aea0a154b02243de6797e98f48a9b88a64a7be0"
ALLOWED_ALIAS_STATUSES = (301, 302, 307, 308)
DEFAULT_ALIAS_STATUS = 308
MAX_WORKER_BYTES = 3 * 1024 * 1024
MAX_REDIRECTS = 2_000
AUTH_PATTERN = "/api/auth/*"
AUTH_REQUIRED_HEADERS = (
    ("Cache-Control", "no-store"),
    ("CDN-Cache-Control", "no-store"),
    ("Pragma", "no-cache"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
)
CONFIG_FILES = ("_headers", "_redirects")
FORBIDDEN_BUNDLE_SYMBOLS = (
    "handleProposals",
    "handleClues",
    "handleTopology",
    "handleNativeFeatures",
    "handleNativeAnnual",
)
LOGIN_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <meta name="referrer" content="no-referrer">
  <meta name="robots" content="noindex,nofollow">
  <meta name="description" content="CTAmap GitHub 登录入口。">
  <link rel="icon" href="/favicon.svg" type="image/svg+xml">
  <title>GitHub 登录 · CTAmap</title>
</head>
<body>
  <main>
    <h1>CTAmap GitHub 登录</h1>
    <p id="auth-status" role="status" aria-live="polite">正在检查登录状态…</p>
    <section id="logged-out-actions" hidden>
      <p><a id="github-login" class="login-button" href="/api/auth/github?returnTo=%2Flogin%2F">使用 GitHub 登录</a></p>
    </section>
    <section id="logged-in-actions" hidden>
      <p>当前账户：<strong id="auth-user"></strong></p>
      <p><button id="logout-button" type="button">退出登录</button></p>
      <p id="logout-status" role="status" aria-live="polite"></p>
    </section>
    <p><a id="back-home" href="/">返回首页</a></p>
  </main>
  <script>
    (function () {
      var statusEl = document.getElementById('auth-status');
      var userEl = document.getElementById('auth-user');
      var loggedOutActions = document.getElementById('logged-out-actions');
      var loggedInActions = document.getElementById('logged-in-actions');
      var logoutButton = document.getElementById('logout-button');
      var logoutStatus = document.getElementById('logout-status');
      var loggedIn = false;

      function renderUnavailable(message) {
        loggedIn = false;
        userEl.textContent = '';
        logoutStatus.textContent = '';
        loggedOutActions.hidden = true;
        loggedInActions.hidden = true;
        statusEl.textContent = message;
      }
      function renderLoggedOut() {
        if (!loggedIn) logoutButton.disabled = false;
        loggedIn = false;
        userEl.textContent = '';
        logoutStatus.textContent = '';
        loggedOutActions.hidden = false;
        loggedInActions.hidden = true;
        statusEl.textContent = '未登录';
      }
      function renderLoggedIn(name) {
        loggedIn = true;
        userEl.textContent = name;
        logoutStatus.textContent = '';
        logoutButton.disabled = false;
        loggedOutActions.hidden = true;
        loggedInActions.hidden = false;
        statusEl.textContent = '已登录：' + name;
      }
      function applySession(data) {
        if (!data || !data.providers || !data.providers.github) {
          renderUnavailable('GitHub 登录暂不可用');
          return;
        }
        if (data.user && data.user.name) renderLoggedIn(data.user.name);
        else renderLoggedOut();
      }
      function loadSession() {
        return fetch('/api/auth/session', { credentials: 'same-origin' })
          .then(function (r) {
            if (!r.ok) throw new Error('session');
            return r.json();
          });
      }
      logoutButton.addEventListener('click', function () {
        if (!loggedIn) return;
        logoutButton.disabled = true;
        logoutStatus.textContent = '正在退出…';
        fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin' })
          .then(function (r) {
            if (!r.ok) throw new Error('logout');
            return r.json();
          })
          .then(function (data) {
            if (!data || data.ok !== true) throw new Error('logout');
            return loadSession().then(applySession);
          })
          .catch(function () {
            // Keep the current logged-in account/state visible and explain failure.
            logoutButton.disabled = false;
            logoutStatus.textContent = '退出失败，请稍后重试';
          });
      });
      loadSession()
        .then(applySession)
        .catch(function () { renderUnavailable('登录服务暂不可用'); });
    })();
  </script>
</body>
</html>
"""



class OverlayError(ValueError):
    """A safe, user-facing packaging error."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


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


def _lexical_abs(value) -> Path:
    """Absolute path without resolving symlinks/junctions (for link checks)."""
    p = Path(value).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    return Path(os.path.abspath(str(p)))


def _check_no_links(path: Path, label: str) -> None:
    """Reject a link/junction at the path itself or in any existing ancestor."""
    current = path
    while True:
        if _is_link(current):
            raise OverlayError(f"{label} path contains a symbolic link or junction: {current.name or current}")
        parent = current.parent
        if parent == current:
            break
        current = parent


def _git_blob_sha1(data_lf: bytes) -> str:
    h = hashlib.sha1()
    h.update(f"blob {len(data_lf)}\0".encode("ascii"))
    h.update(data_lf)
    return h.hexdigest()


def _eol_normalized_lf(raw: bytes, label: str) -> tuple[bytes, str]:
    lf = raw.replace(b"\r\n", b"\n")
    crlf = lf.replace(b"\n", b"\r\n")
    if raw == lf:
        return lf, "LF"
    if raw == crlf:
        return lf, "CRLF"
    raise OverlayError(f"{label} has mixed or unsupported line endings")


def _verify_frozen_text_object(path: Path, label: str, *, lf_sha256: str,
                               git_blob_sha1: str, known_raw_sha256: str | None = None) -> dict:
    if not path.is_file() or _is_link(path):
        raise OverlayError(f"{label} is missing or not a regular file")
    raw = path.read_bytes()
    lf, eol = _eol_normalized_lf(raw, label)
    raw_sha = _sha256_bytes(raw)
    lf_sha = _sha256_bytes(lf)
    blob_sha = _git_blob_sha1(lf)
    if lf_sha != lf_sha256 or blob_sha != git_blob_sha1:
        raise OverlayError(
            f"{label} frozen object mismatch: raw_sha256={raw_sha} lf_sha256={lf_sha} "
            f"git_blob_sha1={blob_sha}; expected lf_sha256={lf_sha256} git_blob_sha1={git_blob_sha1}"
        )
    return {
        "path": str(path),
        "raw_sha256": raw_sha,
        "lf_sha256": lf_sha,
        "git_blob_sha1": blob_sha,
        "eol": eol,
        "known_raw_sha256": known_raw_sha256,
        "raw_matches_known_frozen_raw": None if known_raw_sha256 is None else raw_sha == known_raw_sha256,
    }


def _verify_fixed_file_sha256(path: Path, expected_sha256: str, label: str) -> dict:
    if not path.is_file() or _is_link(path):
        raise OverlayError(f"{label} is missing or not a regular file")
    actual = _sha256_file(path)
    if actual != expected_sha256:
        raise OverlayError(
            f"{label} fixed SHA-256 mismatch: got {actual}, expected {expected_sha256}"
        )
    return {"path": str(path), "raw_sha256": actual, "expected_sha256": expected_sha256}


def _walk_source(root: Path):
    if _is_link(root) or not root.is_dir():
        raise OverlayError("static root is missing or not a regular directory")
    root = root.resolve()
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        base = Path(current)
        relbase = base.relative_to(root)
        dirs.sort()
        files.sort()
        kept = []
        for name in dirs:
            path = base / name
            if _is_link(path):
                raise OverlayError(f"symbolic link or junction is not allowed: {name}")
            kept.append(name)
        dirs[:] = kept
        for name in files:
            path = base / name
            try:
                info = path.lstat()
            except OSError as exc:
                raise OverlayError(f"cannot inspect static file: {name}") from exc
            if _is_link(path) or not stat.S_ISREG(info.st_mode):
                raise OverlayError(f"link or non-regular file is not allowed: {name}")
            yield (relbase / name).as_posix(), path, info


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def _encode_redirect_path(path: str) -> str:
    return urllib.parse.quote(path, safe="/~!$&'()*+,;=:@-._")


def _validate_redirect_map(compat: Path):
    try:
        data = json.loads(compat.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise OverlayError(f"cannot read legacy route map: {compat.name}") from exc
    except ValueError as exc:
        raise OverlayError(f"legacy route map is not valid JSON: {compat.name}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("aliases"), list):
        raise OverlayError("legacy route map must contain an aliases array")
    aliases = data["aliases"]
    if len(aliases) > MAX_REDIRECTS:
        raise OverlayError(f"legacy route map has too many redirects ({len(aliases)} > {MAX_REDIRECTS})")
    seen = set()
    rules = []
    for item in aliases:
        if not isinstance(item, dict):
            raise OverlayError("invalid alias entry in legacy route map")
        source, target = item.get("from"), item.get("to")
        status = item["status"] if "status" in item else DEFAULT_ALIAS_STATUS
        if not isinstance(source, str) or not source.startswith("/") or not isinstance(target, str) or not target.startswith("/"):
            raise OverlayError("alias paths must be absolute paths")
        if isinstance(status, bool) or status not in ALLOWED_ALIAS_STATUSES:
            raise OverlayError(
                "alias status must be one of 301, 302, 307 or 308; missing status defaults to 308"
            )
        for value in (source, target):
            if any(ord(ch) < 0x20 or ch in "?#\r\n" for ch in value):
                raise OverlayError("alias path contains unsupported characters")
        if source in seen:
            raise OverlayError("duplicate alias source path")
        seen.add(source)
        rules.append((source, target, status))
    return rules


def _render_redirects(rules) -> bytes:
    lines = [
        "# CTAmap legacy URL compatibility, generated from compat/legacy-route-map.json",
        "# Query strings are preserved by Cloudflare Pages redirects.",
    ]
    for source, target, status in rules:
        lines.append(f"{_encode_redirect_path(source)} {_encode_redirect_path(target)} {status}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _line_ending(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _is_subsequence(original, merged) -> bool:
    it = iter(merged)
    return all(any(item == candidate for candidate in it) for item in original)


def _parse_header_blocks(lines):
    """Return list of (pattern, start_idx, end_idx) for non-indented URL rules."""
    blocks = []
    i = 0
    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        if stripped and not raw[:1].isspace() and not stripped.startswith("#") and stripped.startswith("/"):
            j = i + 1
            while j < len(lines) and lines[j][:1] in (" ", "\t"):
                j += 1
            blocks.append((stripped, i, j))
            i = j
        else:
            i += 1
    return blocks


_DETACH_RE = re.compile(r"^(\s+)!\s*([A-Za-z0-9-]+)\s*$")
_HEADER_RE = re.compile(r"^(\s+)([A-Za-z0-9-]+)\s*:\s*(.*?)\s*$")


def _header_block_state(lines, start, end):
    detaches = set()
    headers = []
    indent = "  "
    for idx in range(start + 1, end):
        raw = lines[idx]
        if raw.lstrip().startswith("#"):
            continue
        match = _DETACH_RE.match(raw.rstrip("\r\n"))
        if match:
            indent = match.group(1)
            detaches.add(match.group(2).lower())
            continue
        match = _HEADER_RE.match(raw.rstrip("\r\n"))
        if match:
            indent = match.group(1)
            headers.append((idx, match.group(2).lower(), match.group(3).strip()))
    return detaches, headers, indent


def _verify_auth_headers_text(text: str) -> None:
    lines = text.splitlines(keepends=True)
    blocks = [b for b in _parse_header_blocks(lines) if b[0] == AUTH_PATTERN]
    if not blocks:
        raise OverlayError(f"_headers is missing the required {AUTH_PATTERN} rule")
    for _pattern, start, end in blocks:
        detaches, headers, _indent = _header_block_state(lines, start, end)
        for name, value in AUTH_REQUIRED_HEADERS:
            key = name.lower()
            if key not in detaches:
                raise OverlayError(f"_headers {AUTH_PATTERN} is missing detach line ! {name}")
            found = [v for _idx, n, v in headers if n == key]
            if not found:
                raise OverlayError(f"_headers {AUTH_PATTERN} is missing {name}: {value}")
            if any(v.strip().lower() != value.lower() for v in found):
                raise OverlayError(f"_headers {AUTH_PATTERN} has conflicting {name}")


def merge_headers(existing: bytes | None) -> tuple[bytes, dict]:
    """Preserve existing _headers rules and ensure auth-only required headers."""
    if existing is None:
        lines = [
            "# Auth-only overlay headers; existing static responses stay unchanged.\n",
            f"{AUTH_PATTERN}\n",
        ]
        for name, value in AUTH_REQUIRED_HEADERS:
            lines.append(f"  ! {name}\n")
            lines.append(f"  {name}: {value}\n")
        out = "".join(lines).encode("utf-8")
        _verify_auth_headers_text(out.decode("utf-8"))
        return out, {
            "action": "created", "original_sha256": None,
            "output_sha256": _sha256_bytes(out), "old_lines_preserved": True,
            "blocks_verified": 1,
        }
    try:
        text = existing.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise OverlayError("existing _headers is not valid UTF-8") from exc
    if "\x00" in text:
        raise OverlayError("existing _headers contains NUL")
    nl = _line_ending(text)
    lines = text.splitlines(keepends=True)
    blocks = [b for b in _parse_header_blocks(lines) if b[0] == AUTH_PATTERN]
    if not blocks:
        prefix = text
        if prefix and not prefix.endswith(("\n", "\r")):
            prefix += nl
        if prefix and not prefix.endswith(nl + nl):
            prefix += nl
        block = [f"# Auth-only overlay headers; existing static responses stay unchanged.{nl}",
                 f"{AUTH_PATTERN}{nl}"]
        for name, value in AUTH_REQUIRED_HEADERS:
            block.append(f"  ! {name}{nl}")
            block.append(f"  {name}: {value}{nl}")
        out_text = prefix + "".join(block)
    else:
        # Validate conflicts and insert missing lines into each existing block,
        # working from the bottom so indices stay valid.
        insertions = []
        for _pattern, start, end in sorted(blocks, key=lambda b: b[1], reverse=True):
            detaches, headers, indent = _header_block_state(lines, start, end)
            for name, value in AUTH_REQUIRED_HEADERS:
                key = name.lower()
                found = [v for _idx, n, v in headers if n == key]
                if found:
                    if any(v.strip().lower() != value.lower() for v in found):
                        raise OverlayError(f"existing _headers {AUTH_PATTERN} has conflicting {name}")
                    if key not in detaches:
                        insertions.append((end, f"{indent}! {name}{nl}"))
                    continue
                if key not in detaches:
                    insertions.append((end, f"{indent}! {name}{nl}"))
                insertions.append((end, f"{indent}{name}: {value}{nl}"))
        # Group insertions by position preserving required header order.
        by_pos = {}
        for pos, line in insertions:
            by_pos.setdefault(pos, []).append(line)
        for pos in sorted(by_pos, reverse=True):
            lines[pos:pos] = by_pos[pos]
        out_text = "".join(lines)
    _verify_auth_headers_text(out_text)
    if not _is_subsequence(text.splitlines(keepends=True), out_text.splitlines(keepends=True)):
        raise OverlayError("_headers merge did not preserve original lines")
    out = out_text.encode("utf-8")
    return out, {
        "action": "merged", "original_sha256": _sha256_bytes(existing),
        "output_sha256": _sha256_bytes(out), "old_lines_preserved": True,
        "blocks_verified": len([b for b in _parse_header_blocks(out_text.splitlines(keepends=True)) if b[0] == AUTH_PATTERN]),
    }


def merge_redirects(existing: bytes | None, rules) -> tuple[bytes, dict]:
    """Preserve existing _redirects and append missing legacy alias rules."""
    if existing is None:
        out = _render_redirects(rules)
        return out, {
            "action": "created", "original_sha256": None,
            "output_sha256": _sha256_bytes(out), "old_lines_preserved": True,
            "existing_lines": 0, "added": len(rules), "skipped_duplicate": 0,
            "rules_total": len(rules),
        }
    try:
        text = existing.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise OverlayError("existing _redirects is not valid UTF-8") from exc
    if "\x00" in text:
        raise OverlayError("existing _redirects contains NUL")
    nl = _line_ending(text)
    lines = text.splitlines(keepends=True)
    parsed = 0
    existing_map = {}
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        tokens = stripped.split()
        if len(tokens) < 2:
            raise OverlayError(f"existing _redirects line {idx + 1} is invalid")
        source, target = tokens[0], tokens[1]
        status = 301
        if len(tokens) >= 3 and tokens[2].isdigit():
            status = int(tokens[2])
        decoded_source = urllib.parse.unquote(source)
        decoded_target = urllib.parse.unquote(target)
        existing_map.setdefault(decoded_source, []).append((decoded_target, status, line))
        parsed += 1
    added_lines = []
    skipped = 0
    for source, target, status in rules:
        found = existing_map.get(source)
        if found is not None:
            conflicts = [(t, s, line) for t, s, line in found if not (t == target and s == status)]
            if conflicts:
                raise OverlayError(
                    f"existing _redirects conflicts with legacy alias {source}: expected {target} {status}"
                )
            skipped += len(found)
            continue
        added_lines.append(f"{_encode_redirect_path(source)} {_encode_redirect_path(target)} {status}{nl}")
    if added_lines:
        out_text = text
        if out_text and not out_text.endswith(("\n", "\r")):
            out_text += nl
        out_text += "".join(added_lines)
    else:
        out_text = text
    # Verify every alias rule exists in output with expected target/status.
    verify_map = {}
    for line in out_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        tokens = stripped.split()
        if len(tokens) < 2:
            raise OverlayError("merged _redirects contains an invalid line")
        status = int(tokens[2]) if len(tokens) >= 3 and tokens[2].isdigit() else 301
        verify_map.setdefault(urllib.parse.unquote(tokens[0]), []).append(
            (urllib.parse.unquote(tokens[1]), status)
        )
    for source, target, status in rules:
        entries = verify_map.get(source, ())
        if not entries:
            raise OverlayError(f"merged _redirects is missing legacy alias {source}")
        if any(t != target or s != status for t, s in entries):
            raise OverlayError(f"merged _redirects has conflicting legacy alias {source}")
    if not _is_subsequence(text.splitlines(keepends=True), out_text.splitlines(keepends=True)):
        raise OverlayError("_redirects merge did not preserve original lines")
    out = out_text.encode("utf-8")
    return out, {
        "action": "merged" if added_lines else "preserved_existing",
        "original_sha256": _sha256_bytes(existing),
        "output_sha256": _sha256_bytes(out), "old_lines_preserved": True,
        "existing_lines": parsed, "added": len(added_lines),
        "skipped_duplicate": skipped, "rules_total": len(rules),
    }


def _manifest_digest(hashes: dict[str, str]) -> str:
    h = hashlib.sha256()
    for rel in sorted(hashes):
        h.update(rel.encode("utf-8") + b"\0" + hashes[rel].encode("ascii") + b"\n")
    return h.hexdigest()


def _find_esbuild(explicit: str | None, script: Path) -> tuple[Path, dict]:
    candidates = []
    if explicit:
        candidates.append(_lexical_abs(explicit))
    candidates.extend([
        _lexical_abs(script.parent.parent / "node_modules" / "esbuild" / "bin" / "esbuild"),
        _lexical_abs(Path.cwd() / "node_modules" / "esbuild" / "bin" / "esbuild"),
    ])
    wrapper = None
    for raw in candidates:
        _check_no_links(raw, "esbuild wrapper")
        if raw.is_file():
            wrapper = raw.resolve()
            break
    if wrapper is None:
        raise OverlayError("local esbuild not found (pass --esbuild or run npm install offline first)")
    wrapper_report = _verify_fixed_file_sha256(
        wrapper, FROZEN_ESBUILD_WRAPPER_SHA256, "esbuild wrapper"
    )
    binary_candidates = [
        _lexical_abs(wrapper.parent.parent.parent / "@esbuild" / "win32-x64" / "esbuild.exe"),
        _lexical_abs(Path.cwd() / "node_modules" / "@esbuild" / "win32-x64" / "esbuild.exe"),
        _lexical_abs(script.parent.parent / "node_modules" / "@esbuild" / "win32-x64" / "esbuild.exe"),
    ]
    binary = None
    for raw in binary_candidates:
        _check_no_links(raw, "esbuild platform binary")
        if raw.is_file():
            binary = raw.resolve()
            break
    if binary is None:
        raise OverlayError("esbuild platform binary @esbuild/win32-x64/esbuild.exe not found")
    binary_report = _verify_fixed_file_sha256(
        binary, FROZEN_ESBUILD_BINARY_SHA256, "esbuild platform binary"
    )
    return wrapper, {"wrapper": wrapper_report, "binary": binary_report}


def _bundle_worker(accounts: Path, template: Path, compat: Path, esbuild: Path,
                   workdir: Path, *, bindings: dict) -> tuple[Path, dict]:
    node = shutil.which("node")
    if not node:
        raise OverlayError("node is required to run the locally installed esbuild")
    for label, path in (("accounts", accounts), ("worker template", template), ("legacy route map", compat)):
        if not path.is_file() or _is_link(path):
            raise OverlayError(f"{label} is missing or not a regular file")
    support_dir = accounts.parent
    session = support_dir / "session.mjs"
    identity = support_dir / "review-identity.mjs"
    tencent_ses = support_dir / "mail-tencent-ses.mjs"
    for label, path in (
        ("session.mjs", session),
        ("review-identity.mjs", identity),
        ("mail-tencent-ses.mjs", tencent_ses),
    ):
        if not path.is_file() or _is_link(path):
            raise OverlayError(f"{label} is missing next to accounts.mjs")
    stage = workdir / "bundle"
    if stage.exists():
        shutil.rmtree(stage)
    (stage / "cloud").mkdir(parents=True)
    (stage / "compat").mkdir(parents=True)
    shutil.copyfile(template, stage / "cloud" / "auth_overlay_worker.mjs")
    shutil.copyfile(accounts, stage / "cloud" / "accounts.mjs")
    shutil.copyfile(session, stage / "cloud" / "session.mjs")
    shutil.copyfile(identity, stage / "cloud" / "review-identity.mjs")
    shutil.copyfile(tencent_ses, stage / "cloud" / "mail-tencent-ses.mjs")
    shutil.copyfile(compat, stage / "compat" / "legacy-route-map.json")
    # Re-check staged copies against the same frozen objects.
    _verify_frozen_text_object(
        stage / "cloud" / "accounts.mjs", "staged accounts.mjs",
        lf_sha256=FROZEN_ACCOUNTS_LF_SHA256, git_blob_sha1=FROZEN_ACCOUNTS_GIT_BLOB,
        known_raw_sha256=FROZEN_ACCOUNTS_KNOWN_RAW_SHA256,
    )
    _verify_frozen_text_object(
        stage / "cloud" / "session.mjs", "staged session.mjs",
        lf_sha256=FROZEN_SESSION_LF_SHA256, git_blob_sha1=FROZEN_SESSION_GIT_BLOB,
    )
    _verify_frozen_text_object(
        stage / "cloud" / "review-identity.mjs", "staged review-identity.mjs",
        lf_sha256=FROZEN_IDENTITY_LF_SHA256, git_blob_sha1=FROZEN_IDENTITY_GIT_BLOB,
    )
    _verify_frozen_text_object(
        stage / "cloud" / "mail-tencent-ses.mjs", "staged mail-tencent-ses.mjs",
        lf_sha256=FROZEN_TENCENT_SES_LF_SHA256, git_blob_sha1=FROZEN_TENCENT_SES_GIT_BLOB,
    )
    _verify_frozen_text_object(
        stage / "cloud" / "auth_overlay_worker.mjs", "staged worker template",
        lf_sha256=FROZEN_WORKER_TEMPLATE_LF_SHA256, git_blob_sha1=FROZEN_WORKER_TEMPLATE_GIT_BLOB,
    )
    _verify_frozen_text_object(
        stage / "compat" / "legacy-route-map.json", "staged legacy route map",
        lf_sha256=FROZEN_ROUTE_MAP_LF_SHA256, git_blob_sha1=FROZEN_ROUTE_MAP_GIT_BLOB,
    )
    target = workdir / "_worker.js"
    if target.exists():
        target.unlink()
    command = [
        node, str(esbuild), str(stage / "cloud" / "auth_overlay_worker.mjs"),
        "--bundle", "--format=esm", "--platform=neutral",
        "--main-fields=module,main", "--target=es2022", "--charset=utf8",
        "--legal-comments=none", "--log-level=error", f"--outfile={target}",
    ]
    try:
        result = subprocess.run(
            command, cwd=str(stage), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OverlayError(f"failed to run local esbuild: {type(exc).__name__}") from exc
    if result.returncode != 0:
        message = (result.stderr or result.stdout or "").strip().replace(str(stage), "<stage>")
        raise OverlayError(f"esbuild failed while bundling worker: {message[:600] or 'unknown error'}")
    if not target.is_file() or _is_link(target):
        raise OverlayError("esbuild did not produce _worker.js")
    size = target.stat().st_size
    if size <= 0:
        raise OverlayError("_worker.js is empty")
    if size > MAX_WORKER_BYTES:
        raise OverlayError(f"_worker.js exceeds worker size limit ({size} > {MAX_WORKER_BYTES})")
    text = target.read_text(encoding="utf-8", errors="replace")
    if not re.search(r"\bexport\s+default\b", text) and not re.search(
        r"\bexport\s*\{[^}]*\bdefault\b[^}]*\}", text
    ):
        raise OverlayError("_worker.js does not have a default ESM export")
    if "sourceMappingURL=" in text:
        raise OverlayError("_worker.js must not contain inline source maps")
    for symbol in FORBIDDEN_BUNDLE_SYMBOLS:
        if symbol in text:
            raise OverlayError(f"_worker.js unexpectedly bundles non-auth handler: {symbol}")
    return target, {
        "worker_bytes": size,
        "worker_sha256": _sha256_file(target),
        "bindings": bindings,
    }


def build(static_root, output, accounts, compat, *, worker_template=None, esbuild=None,
          report=None) -> dict:
    script = Path(__file__).resolve()
    raw_source = _lexical_abs(static_root)
    _check_no_links(raw_source, "static root")
    source = raw_source.resolve()
    raw_output = _lexical_abs(output)
    _check_no_links(raw_output, "output directory")
    output_path = raw_output.resolve()
    raw_accounts = _lexical_abs(accounts)
    _check_no_links(raw_accounts, "accounts.mjs")
    accounts_path = raw_accounts.resolve()
    raw_compat = _lexical_abs(compat)
    _check_no_links(raw_compat, "legacy route map")
    compat_path = raw_compat.resolve()
    raw_template = _lexical_abs(worker_template) if worker_template else _lexical_abs(script.with_name("auth_overlay_worker.mjs"))
    _check_no_links(raw_template, "worker template")
    template_path = raw_template.resolve()
    esbuild_path, esbuild_bindings = _find_esbuild(esbuild, script)
    report_path = None
    if report is not None:
        raw_report = _lexical_abs(report)
        _check_no_links(raw_report, "report path")
        report_path = raw_report.resolve()
        if _overlaps(report_path, output_path) or _overlaps(report_path, source):
            raise OverlayError("report path must be outside static root and output")

    if output_path.exists():
        if not output_path.is_dir():
            raise OverlayError("output path exists and is not a directory")
        if any(output_path.iterdir()):
            raise OverlayError("output directory must be new or empty")
    if _overlaps(output_path, source):
        raise OverlayError("output directory must be separate from static root")
    if not source.is_dir():
        raise OverlayError("static root is missing")
    if not accounts_path.is_file() or _is_link(accounts_path):
        raise OverlayError("accounts.mjs is missing or not a regular file")
    if not compat_path.is_file() or _is_link(compat_path):
        raise OverlayError("legacy route map is missing or not a regular file")

    # Bind auth implementation, worker template, alias map and esbuild before
    # reading/using the static tree; EOL variants of frozen Git objects are
    # reported distinctly and no option can skip these checks.
    session_path = accounts_path.parent / "session.mjs"
    identity_path = accounts_path.parent / "review-identity.mjs"
    tencent_ses_path = accounts_path.parent / "mail-tencent-ses.mjs"
    for label, path in (
        ("session.mjs", session_path),
        ("review-identity.mjs", identity_path),
        ("mail-tencent-ses.mjs", tencent_ses_path),
    ):
        _check_no_links(_lexical_abs(path), label)
        if not path.is_file():
            raise OverlayError(f"{label} is missing next to accounts.mjs")
    bindings = {
        "accounts": _verify_frozen_text_object(
            accounts_path, "accounts.mjs",
            lf_sha256=FROZEN_ACCOUNTS_LF_SHA256, git_blob_sha1=FROZEN_ACCOUNTS_GIT_BLOB,
            known_raw_sha256=FROZEN_ACCOUNTS_KNOWN_RAW_SHA256,
        ),
        "session": _verify_frozen_text_object(
            session_path, "session.mjs",
            lf_sha256=FROZEN_SESSION_LF_SHA256, git_blob_sha1=FROZEN_SESSION_GIT_BLOB,
        ),
        "review_identity": _verify_frozen_text_object(
            identity_path, "review-identity.mjs",
            lf_sha256=FROZEN_IDENTITY_LF_SHA256, git_blob_sha1=FROZEN_IDENTITY_GIT_BLOB,
        ),
        "tencent_ses_provider": _verify_frozen_text_object(
            tencent_ses_path, "mail-tencent-ses.mjs",
            lf_sha256=FROZEN_TENCENT_SES_LF_SHA256, git_blob_sha1=FROZEN_TENCENT_SES_GIT_BLOB,
        ),
        "route_map": _verify_frozen_text_object(
            compat_path, "legacy route map",
            lf_sha256=FROZEN_ROUTE_MAP_LF_SHA256, git_blob_sha1=FROZEN_ROUTE_MAP_GIT_BLOB,
        ),
        "worker_template": _verify_frozen_text_object(
            template_path, "worker template",
            lf_sha256=FROZEN_WORKER_TEMPLATE_LF_SHA256, git_blob_sha1=FROZEN_WORKER_TEMPLATE_GIT_BLOB,
        ),
        "esbuild": esbuild_bindings,
    }

    entries = list(_walk_source(source))
    rel_set = {rel for rel, _path, _info in entries}
    if "_worker.js" in rel_set:
        raise OverlayError("static root already contains _worker.js; refusing to overwrite existing worker")
    if "login/index.html" in rel_set:
        raise OverlayError("static root already contains login/index.html; refusing to overwrite")
    login_path = source / "login"
    if login_path.exists() and not login_path.is_dir():
        raise OverlayError("static root contains a non-directory login path")

    input_hashes = {}
    for rel, path, _info in entries:
        input_hashes[rel] = _sha256_file(path)
    existing_headers = (source / "_headers").read_bytes() if "_headers" in rel_set else None
    existing_redirects = (source / "_redirects").read_bytes() if "_redirects" in rel_set else None
    rules = _validate_redirect_map(compat_path)
    merged_headers, headers_report = merge_headers(existing_headers)
    merged_redirects, redirects_report = merge_redirects(existing_redirects, rules)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix=".auth-overlay-work-", dir=str(output_path.parent)))
    try:
        publish = workdir / "publish"
        publish.mkdir()
        for rel, path, _info in entries:
            dst = publish / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dst)
        # Verify copy before modifying only the two config files.
        for rel, digest in input_hashes.items():
            if rel in CONFIG_FILES:
                continue
            if _sha256_file(publish / rel) != digest:
                raise OverlayError(f"old static asset changed during copy: {rel}")
        (publish / "_headers").write_bytes(merged_headers)
        (publish / "_redirects").write_bytes(merged_redirects)
        login_bytes = LOGIN_HTML.encode("utf-8")
        (publish / "login").mkdir(parents=True, exist_ok=True)
        (publish / "login" / "index.html").write_bytes(login_bytes)
        worker_target, worker_report = _bundle_worker(
            accounts_path, template_path, compat_path, esbuild_path, workdir,
            bindings=bindings,
        )
        shutil.copyfile(worker_target, publish / "_worker.js")

        # Final old-asset verification after all writes.
        for rel, digest in input_hashes.items():
            if rel in CONFIG_FILES:
                continue
            if not (publish / rel).is_file() or _sha256_file(publish / rel) != digest:
                raise OverlayError(f"old static asset is not byte-identical in output: {rel}")
        if not (publish / "_worker.js").is_file() or not (publish / "login" / "index.html").is_file():
            raise OverlayError("overlay output is missing required files")

        if output_path.exists():
            output_path.rmdir()
        last_error = None
        for _attempt in range(20):
            try:
                publish.rename(output_path)
                last_error = None
                break
            except PermissionError as exc:
                last_error = exc
                time.sleep(0.25)
        if last_error is not None:
            try:
                shutil.copytree(publish, output_path, copy_function=shutil.copyfile)
            except BaseException as exc:
                shutil.rmtree(output_path, ignore_errors=True)
                raise OverlayError("could not move staged overlay into place") from exc

        output_hashes = {}
        all_files = 0
        total_bytes = 0
        for p in sorted(output_path.rglob("*")):
            if p.is_file():
                rel = p.relative_to(output_path).as_posix()
                output_hashes[rel] = _sha256_file(p)
                all_files += 1
                total_bytes += p.stat().st_size
        added_files = sorted(set(output_hashes) - set(input_hashes))
        expected_added = []
        if "_headers" not in input_hashes:
            expected_added.append("_headers")
        if "_redirects" not in input_hashes:
            expected_added.append("_redirects")
        expected_added.extend(["_worker.js", "login/index.html"])
        if sorted(expected_added) != added_files:
            raise OverlayError(f"unexpected added files: {added_files}")

        result = {
            "schema": "ctamap.auth_overlay_report.v2",
            "output": str(output_path),
            "static_root": str(source),
            "accounts": str(accounts_path),
            "accounts_sha256": bindings["accounts"]["raw_sha256"],
            "accounts_lf_sha256": bindings["accounts"]["lf_sha256"],
            "accounts_git_blob_sha1": bindings["accounts"]["git_blob_sha1"],
            "session_sha256": bindings["session"]["raw_sha256"],
            "session_lf_sha256": bindings["session"]["lf_sha256"],
            "session_git_blob_sha1": bindings["session"]["git_blob_sha1"],
            "review_identity_sha256": bindings["review_identity"]["raw_sha256"],
            "review_identity_lf_sha256": bindings["review_identity"]["lf_sha256"],
            "review_identity_git_blob_sha1": bindings["review_identity"]["git_blob_sha1"],
            "tencent_ses_provider_sha256": bindings["tencent_ses_provider"]["raw_sha256"],
            "tencent_ses_provider_lf_sha256": bindings["tencent_ses_provider"]["lf_sha256"],
            "tencent_ses_provider_git_blob_sha1": bindings["tencent_ses_provider"]["git_blob_sha1"],
            "template_sha256": bindings["worker_template"]["raw_sha256"],
            "template_lf_sha256": bindings["worker_template"]["lf_sha256"],
            "template_git_blob_sha1": bindings["worker_template"]["git_blob_sha1"],
            "compat_route_map_sha256": bindings["route_map"]["raw_sha256"],
            "compat_route_map_lf_sha256": bindings["route_map"]["lf_sha256"],
            "compat_route_map_git_blob_sha1": bindings["route_map"]["git_blob_sha1"],
            **worker_report,
            "login_page_sha256": _sha256_bytes(login_bytes),
            "login_page_bytes": len(login_bytes),
            "old_static_files": len(input_hashes) - len([r for r in CONFIG_FILES if r in input_hashes]),
            "old_static_manifest_sha256": _manifest_digest(input_hashes),
            "old_assets_unchanged": True,
            "added_files": added_files,
            "merged_config_files": [r for r in CONFIG_FILES if r in input_hashes],
            "headers": headers_report,
            "redirects": redirects_report,
            "output_files": all_files,
            "output_bytes": total_bytes,
            "output_manifest_sha256": _manifest_digest(output_hashes),
            "rollback": {
                "added_files": added_files,
                "restore_config_files": [r for r in CONFIG_FILES if r in input_hashes],
                "old_static_manifest_sha256": _manifest_digest(input_hashes),
                "note": "Cloudflare Pages deployments are immutable; promote the previous deployment, or remove added files and restore merged config files from the old snapshot.",
            },
        }
        if report is not None:
            report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return result
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--static-root", required=True, help="existing old static tree to preserve byte-for-byte")
    parser.add_argument("--output", required=True, help="new or empty overlay output directory")
    parser.add_argument("--accounts", default=str(Path(__file__).resolve().with_name("accounts.mjs")),
                        help="frozen cloud/accounts.mjs")
    parser.add_argument("--compat-route-map",
                        default=str(Path(__file__).resolve().parent.parent / "compat" / "legacy-route-map.json"),
                        help="legacy route map JSON")
    parser.add_argument("--worker-template",
                        default=str(Path(__file__).resolve().with_name("auth_overlay_worker.mjs")),
                        help="auth-only worker template")
    parser.add_argument("--esbuild", default=None, help="local esbuild CLI path (hashes fixed below)")
    parser.add_argument("--report", default=None, help="write JSON report outside static root/output")
    args = parser.parse_args(argv)
    try:
        summary = build(
            args.static_root, args.output, args.accounts, args.compat_route_map,
            worker_template=args.worker_template, esbuild=args.esbuild,
            report=args.report,
        )
    except (OverlayError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(
        f"packaged auth overlay {summary['output_files']} files ({summary['output_bytes']} bytes) -> {summary['output']}; "
        f"_worker.js {summary['worker_bytes']} bytes; old static {summary['old_static_files']} unchanged; "
        f"redirects +{summary['redirects']['added']} (skipped {summary['redirects']['skipped_duplicate']}); "
        f"headers {summary['headers']['action']}; added {','.join(summary['added_files'])}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
