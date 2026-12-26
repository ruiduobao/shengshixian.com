#!/usr/bin/env python3
"""Isolated local end-to-end harness for the CTAmap next site.

Safety model
------------
* Starts the project's own ``server/serve.py`` on a free 127.0.0.1 port.
* Points ``CTAMAP_PROPOSALS_DB`` at a throw-away sqlite file under
  ``qa/.run/`` and sets a fresh random ``CTAMAP_REVIEW_TOKEN`` that is never
  printed or written to disk (a throw-away secret-file path is also exported
  so the server can never fall back to ``runtime/review_secret.txt``).
* Verifies that ``runtime/proposals.sqlite`` / ``runtime/review_secret.txt``
  are not touched during the run.
* Browser contexts are blocked from contacting anything except the isolated
  local origin (no online publishing, no external comments, no real accounts).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = Path(__file__).resolve().parent
RUN_ROOT = SCRIPT_DIR / ".run"
SCREENSHOT_ROOT = PROJECT_ROOT / "runtime" / "screenshots"
REPORT_ROOT = PROJECT_ROOT / "runtime" / "qa"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
RUNTIME_GUARDED = (
    PROJECT_ROOT / "runtime" / "proposals.sqlite",
    PROJECT_ROOT / "runtime" / "review_secret.txt",
)


class HarnessError(RuntimeError):
    pass


# Artifacts the isolated scenarios depend on.  ``required`` artifacts abort the
# run when absent (nothing works without the shell/assets); ``optional``
# artifacts only downgrade the dependent assertions to explicit skips with an
# actionable hint, so a stale/partial dist never looks like a product bug.
DIST_ARTIFACTS = {
    "shell": {
        "paths": ("index.html",),
        "required": True,
        "hint": "run `npm run build:web` before the e2e instance",
    },
    "assets": {
        "paths": ("assets",),
        "required": True,
        "kind": "dir",
        "hint": "run `npm run build:web` before the e2e instance",
    },
    "year_pages": {
        "paths": ("years/2018/index.html",),
        "required": False,
        "hint": "annual static pages missing; run `npm run build:pages`",
    },
    "changes_index": {
        "paths": ("changes/index.json",),
        "required": False,
        "hint": "changes index missing; run the changes build + `npm run build:web`",
    },
    "sitemap": {
        "paths": ("sitemap.xml",),
        "required": False,
        "hint": "sitemap not generated yet (guide/data docs pending)",
    },
    "llms": {
        "paths": ("llms.txt",),
        "required": False,
        "hint": "public/llms.txt not generated yet (docs pending)",
    },
    "openapi": {
        "paths": ("api/openapi.json",),
        "required": False,
        "hint": "openapi discovery document not published yet (worker/docs pending)",
    },
    "overview": {
        "paths": ("overview",),
        "required": False,
        "kind": "dir",
        "hint": "overview payloads not generated yet (data pending)",
    },
    "home_map": {
        "paths": ("home/map/index.json",),
        "required": False,
        "hint": "homepage map assets not generated yet (data pending)",
    },
}


def _artifact_present(dist: Path, spec) -> bool:
    base = dist / spec["paths"][0]
    if spec.get("kind") == "dir":
        return base.is_dir()
    return base.is_file()


def dist_inventory(dist: Path) -> dict:
    """Return per-artifact presence plus actionable hints for missing pieces."""
    if isinstance(dist, str):
        dist = Path(dist)
    result = {"dist": str(dist), "artifacts": {}, "missing_required": [], "missing_optional": []}
    for name, spec in DIST_ARTIFACTS.items():
        present = _artifact_present(dist, spec)
        result["artifacts"][name] = {
            "present": present,
            "required": spec["required"],
            "paths": list(spec["paths"]),
            "hint": spec["hint"],
        }
        if not present:
            key = "missing_required" if spec["required"] else "missing_optional"
            result[key].append(name)
    return result


def dist_staleness(dist: Path, root: Path) -> list[str]:
    """Cheap freshness probe: does dist predate the current front-end sources?

    A stale dist makes the e2e run test yesterday's bundle instead of today's
    refactor (e.g. Home's hero-note copy).  We cannot rebuild here, so we only
    surface a warning with the offending source mtime.
    """
    if isinstance(dist, str):
        dist = Path(dist)
    if isinstance(root, str):
        root = Path(root)
    try:
        bundle = dist / "assets"
        if not bundle.is_dir():
            return []
        artifacts = [p for p in bundle.iterdir() if p.suffix in (".js", ".css")]
        if not artifacts:
            return []
        newest_dist = max(p.stat().st_mtime for p in artifacts)
    except OSError:
        return []
    watched = [
        root / "src" / "views" / "Home.vue",
        root / "src" / "App.vue",
        root / "src" / "style.css",
        root / "src" / "styles",
    ]
    newer = []
    for source in watched:
        try:
            if source.is_dir():
                stamp = max(p.stat().st_mtime for p in source.rglob("*") if p.is_file())
            elif source.is_file():
                stamp = source.stat().st_mtime
            else:
                continue
        except (OSError, ValueError):
            continue
        if stamp > newest_dist:
            newer.append(source)
    if not newer:
        return []
    names = ", ".join(str(p.relative_to(root)) for p in newer)
    return [
        f"dist/ looks stale: {names} newer than the built assets.  "
        "The e2e run tests the old bundle, not the current sources; rebuild "
        "(`npm run build:web`) before trusting scenario results."
    ]


def _safe_repr(value):  # noqa: D401 - tiny helper used by __repr__
    return "<redacted>" if value else "<empty>"


def _stat_snapshot(paths=RUNTIME_GUARDED):
    snap = {}
    for path in paths:
        try:
            st = path.stat()
            snap[str(path)] = (st.st_size, st.st_mtime_ns)
        except OSError:
            snap[str(path)] = None
    return snap


def pick_free_port(preferred=(18912, 18911, 18913, 18914, 18915, 18916)):
    for port in preferred:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def http_json(url, headers=None, timeout=15):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class IsolatedSite:
    """Owns a throw-away loopback server plus temp proposal database."""

    def __init__(
        self,
        root: Path = PROJECT_ROOT,
        dist: Path | None = None,
        port: int | None = None,
        keep_temp: bool = False,
        reuse_base_url: str | None = None,
        review_token: str | None = None,
        strict_artifacts: bool = False,
    ):
        self.root = Path(root).resolve()
        self.dist = Path(dist).resolve() if dist else self.root / "dist"
        self.port = int(port) if port else pick_free_port()
        self.keep_temp = keep_temp
        self.reuse_base_url = reuse_base_url.rstrip("/") if reuse_base_url else None
        self._external_token = review_token
        self.temp_dir: Path | None = None
        self.db_path: Path | None = None
        self.secret_path: Path | None = None
        self.log_path: Path | None = None
        self.downloads_dir: Path | None = None
        self._proc: subprocess.Popen | None = None
        self._token = ""
        self._guard_before = {}
        self._owns_server = self.reuse_base_url is None
        self.strict_artifacts = bool(strict_artifacts)
        self._inventory: dict | None = None
        self.logs = []

    # -- token handling ---------------------------------------------------
    @property
    def review_token(self) -> str:
        return self._token

    def __repr__(self):
        return (
            f"IsolatedSite(base_url={self.base_url!r}, owns_server={self._owns_server}, "
            f"review_token={_safe_repr(self._token)})"
        )

    @property
    def base_url(self):
        if self.reuse_base_url:
            return self.reuse_base_url
        return f"http://127.0.0.1:{self.port}"

    # -- artifact inventory ----------------------------------------------
    @property
    def inventory(self) -> dict:
        """Cached dist artifact presence map (see :data:`DIST_ARTIFACTS`)."""
        if self._inventory is None:
            self._inventory = dist_inventory(self.dist)
        return self._inventory

    def has_artifact(self, name: str) -> bool:
        return bool(self.inventory["artifacts"].get(name, {}).get("present"))

    def missing_hints(self) -> list[str]:
        hints = []
        for key in ("missing_required", "missing_optional"):
            for name in self.inventory[key]:
                spec = self.inventory["artifacts"][name]
                prefix = "REQUIRED" if spec["required"] else "optional"
                hints.append(f"[{prefix}] dist/{'/'.join(spec['paths'])} - {spec['hint']}")
        return hints

    def staleness_warnings(self) -> list[str]:
        return dist_staleness(self.dist, self.root)

    # -- lifecycle --------------------------------------------------------
    def start(self):
        if not self._owns_server:
            self._assert_loopback(self.reuse_base_url)
            self._token = self._external_token or os.environ.get("CTAMAP_REVIEW_TOKEN", "")
            if not self._token:
                raise HarnessError(
                    "reusing an external server requires a review token via --review-token-env "
                    "or CTAMAP_REVIEW_TOKEN (never printed)"
                )
            return self

        if not (self.dist / "index.html").is_file():
            missing = "; ".join(self.missing_hints()) or "dist/index.html"
            raise HarnessError(
                f"dist not built: missing {self.dist / 'index.html'} "
                "(build the site first; this harness never edits/bakes sources). "
                f"Missing/hint: {missing}"
            )
        serve_py = self.root / "server" / "serve.py"
        if not serve_py.is_file():
            raise HarnessError(f"missing local server entry: {serve_py}")

        RUN_ROOT.mkdir(parents=True, exist_ok=True)
        self.temp_dir = Path(tempfile.mkdtemp(prefix="e2e-", dir=str(RUN_ROOT)))
        self.db_path = self.temp_dir / "proposals.test.sqlite"
        self.secret_path = self.temp_dir / "review_secret.txt"
        self.log_path = self.temp_dir / "server.log"
        self.downloads_dir = self.temp_dir / "downloads"
        self.downloads_dir.mkdir(parents=True, exist_ok=True)

        # Never allow the isolated run to point at the delivery/runtime DB.
        resolved_db = self.db_path.resolve()
        if not str(resolved_db).startswith(str(RUN_ROOT.resolve()) + os.sep):
            raise HarnessError("refusing non-isolated proposal DB path")
        if resolved_db in {p.resolve() for p in RUNTIME_GUARDED}:
            raise HarnessError("refusing delivery proposal DB path")

        self._token = secrets.token_urlsafe(32)
        env = os.environ.copy()
        env["CTAMAP_PROPOSALS_DB"] = str(self.db_path)
        env["CTAMAP_REVIEW_TOKEN"] = self._token
        env["CTAMAP_REVIEW_SECRET_FILE"] = str(self.secret_path)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONUTF8"] = "1"
        # Make sure no inherited env could redirect to the delivery runtime.
        env.pop("CTAMAP_REVIEW_PASSWORD", None)

        self._guard_before = _stat_snapshot()
        cmd = [
            sys.executable,
            "-B",
            str(serve_py),
            "--root",
            str(self.root),
            "--dist",
            str(self.dist),
            "--port",
            str(self.port),
            "--quiet",
            "--log-file",
            str(self.log_path),
        ]
        self._proc = subprocess.Popen(
            cmd,
            cwd=str(self.root),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 25
        last_error = None
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                tail = self._read_log_tail()
                raise HarnessError(
                    f"server exited early (code={self._proc.returncode}); log tail: {tail}"
                )
            try:
                status, payload = http_json(f"{self.base_url}/__ctamap/health", timeout=1.5)
                if status == 200 and payload.get("service") == "ctamap-local-preview":
                    self.logs.append(
                        f"isolated server ready on 127.0.0.1:{self.port} "
                        f"(proposals db={self.db_path}, review token=<redacted>)"
                    )
                    return self
                last_error = f"unexpected health payload: {payload!r}"
            except (OSError, urllib.error.URLError, ValueError) as exc:
                last_error = str(exc)
            time.sleep(0.2)
        self.stop()
        raise HarnessError(f"server did not become healthy: {last_error}")

    def _read_log_tail(self, limit=1200):
        if not self.log_path or not self.log_path.exists():
            return ""
        try:
            data = self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        return self.scrub(data[-limit:])

    def scrub(self, text):
        if not text:
            return text
        token = self._token
        if token:
            text = str(text).replace(token, "[REDACTED-TOKEN]")
        return text

    def stop(self):
        error = None
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=6)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=4)
            except OSError as exc:
                error = exc
        if self._owns_server and self._guard_before:
            after = _stat_snapshot()
            changed = [p for p, before in self._guard_before.items() if after.get(p) != before]
            if changed:
                error = HarnessError(
                    "delivery runtime artifacts changed during isolated run: "
                    + ", ".join(changed)
                )
        if self.temp_dir and not self.keep_temp:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
        if error:
            raise error

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False

    # -- helpers ----------------------------------------------------------
    @staticmethod
    def _assert_loopback(base_url):
        parsed = urlsplit(base_url)
        if parsed.scheme != "http" or parsed.hostname not in LOOPBACK_HOSTS:
            raise HarnessError(f"refusing non-loopback base URL: {base_url!r}")

    def request(self, method, path, *, token=None, json_body=None, headers=None, timeout=20):
        """Direct API request against the isolated origin (stdlib only)."""
        if not path.startswith("/"):
            raise ValueError("path must start with /")
        url = f"{self.base_url}{path}"
        hdrs = {"Accept": "application/json"}
        if headers:
            hdrs.update(headers)
        data = None
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        if token is not None:
            hdrs["X-Review-Token"] = token
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    body = raw.decode("utf-8", "replace")
                return resp.status, body
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                body = json.loads(raw.decode("utf-8"))
            except ValueError:
                body = raw.decode("utf-8", "replace")
            return exc.code, body


# ---------------------------------------------------------------------------
# Browser helpers
# ---------------------------------------------------------------------------


@dataclass
class PageLog:
    console_errors: list = field(default_factory=list)
    page_errors: list = field(default_factory=list)
    failed_requests: list = field(default_factory=list)
    bad_responses: list = field(default_factory=list)
    blocked_external: list = field(default_factory=list)
    downloads: list = field(default_factory=list)


def attach_monitors(page, log: PageLog):
    def on_console(msg):
        if msg.type == "error":
            log.console_errors.append(msg.text[:400])

    def on_pageerror(err):
        log.page_errors.append(str(err)[:400])

    def on_requestfailed(request):
        failure = request.failure
        failure_text = str(failure or "").upper()
        # Fetch aborts during rapid year switching are expected, not network errors.
        if "ABORT" in failure_text or "ERR_ABORTED" in request.url.upper():
            return
        log.failed_requests.append(f"{request.method} {request.url[:300]} ({failure_text[:80]})")

    def on_response(response):
        if response.status >= 400 and response.url.startswith("/"):
            log.bad_responses.append(f"{response.status} {response.url[:250]}")
        elif response.status >= 400 and "127.0.0.1" in response.url:
            log.bad_responses.append(f"{response.status} {response.url[:250]}")

    page.on("console", on_console)
    page.on("pageerror", on_pageerror)
    page.on("requestfailed", on_requestfailed)
    page.on("response", on_response)
    return log


def install_network_guard(context, base_url, log: PageLog):
    """Abort every request that leaves the isolated loopback origin."""
    allowed = urlsplit(base_url)
    allowed_port = allowed.port or 80

    def handler(route, request):
        parsed = urlsplit(request.url)
        if parsed.scheme in ("data", "blob", "about"):
            route.continue_()
            return
        if parsed.hostname in LOOPBACK_HOSTS and (parsed.port or 80) == allowed_port:
            route.continue_()
            return
        log.blocked_external.append(request.url[:300])
        route.abort()

    context.route("**/*", handler)


def redact_before_capture(page):
    """Clear token/password inputs before any screenshot or DOM dump."""
    try:
        page.evaluate(
            """() => {
              const sels = [
                'input[type="password"]',
                'input[name*="token" i]', 'input[id*="token" i]',
                'input[name*="secret" i]', 'input[id*="secret" i]',
                'input[name*="password" i]', 'input[id*="password" i]',
                'input[aria-label*="口令"]', 'input[aria-label*="密码"]',
                'input[placeholder*="口令"]', 'input[placeholder*="密码"]',
                'textarea[name*="token" i]', 'textarea[id*="token" i]'
              ];
              for (const el of document.querySelectorAll(sels.join(','))) {
                try {
                  if (el.value) el.value = '';
                  el.setAttribute('autocomplete', 'off');
                } catch (e) {}
              }
              if (document.activeElement && document.activeElement.blur) {
                try { document.activeElement.blur(); } catch (e) {}
              }
            }"""
        )
    except Exception:
        pass


def screenshot(page, rel_path, *, full_page=False, redact=True):
    path = SCREENSHOT_ROOT / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    if redact:
        redact_before_capture(page)
    page.screenshot(path=str(path), full_page=full_page)
    return path


# Layout/overlap checks evaluated in the browser. Returns a list of issue dicts.
LAYOUT_JS = r"""
() => {
  const issues = [];
  const vw = window.innerWidth;
  const de = document.documentElement;
  if (de.scrollWidth > vw + 2) {
    issues.push({type: 'horizontal-overflow', detail: `document.scrollWidth=${de.scrollWidth} viewport=${vw}`});
  }
  const vis = (el) => {
    if (!el || !(el instanceof Element)) return false;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  };
  const rr = (r) => ({x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)});
  const label = (el) => {
    const t = (el.textContent || el.getAttribute('aria-label') || el.getAttribute('title') || el.tagName || '').trim();
    return `${el.tagName.toLowerCase()}${el.className && typeof el.className === 'string' ? '.' + el.className.split(/\s+/).filter(Boolean).slice(0,2).join('.') : ''} "${t.slice(0, 24)}"`;
  };
  const header = document.querySelector('.site-header');
  let headerRect = null;
  const modalOpen = [...document.querySelectorAll('[role="dialog"], .quick-search-overlay, .re-overlay, .batch-overlay')].some(vis);
  if (header && vis(header)) {
    const hr = header.getBoundingClientRect();
    headerRect = hr;
    if (hr.height < 36) issues.push({type: 'header-too-short', detail: `height=${Math.round(hr.height)}`});
    if (hr.right > vw + 1 || hr.left < -1) issues.push({type: 'header-outside-viewport', detail: JSON.stringify(rr(hr))});
    const brand = header.querySelector('.brand');
    const nav = header.querySelector('.site-nav');
    if (brand && nav && vis(brand) && vis(nav)) {
      const br = brand.getBoundingClientRect(), nr = nav.getBoundingClientRect();
      if (br.right > nr.left + 1) issues.push({type: 'header-brand-nav-overlap', detail: `brand.right=${Math.round(br.right)} nav.left=${Math.round(nr.left)}`});
    }
    if (nav && vis(nav)) {
      const items = [...nav.querySelectorAll('a,button')].filter(vis);
      for (let i = 0; i < items.length; i++) {
        for (let j = i + 1; j < items.length; j++) {
          const a = items[i].getBoundingClientRect(), b = items[j].getBoundingClientRect();
          const ox = Math.min(a.right, b.right) - Math.max(a.left, b.left);
          const oy = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
          if (ox > 2 && oy > 2) issues.push({type: 'nav-item-overlap', detail: `${label(items[i])} / ${label(items[j])}`});
        }
      }
    }
    if (!modalOpen && (window.scrollY || 0) <= 2) {
      const h1 = [...document.querySelectorAll('h1')].filter(vis)[0];
      if (h1 && !header.contains(h1)) {
        const r = h1.getBoundingClientRect();
        const oy = Math.min(hr.bottom, r.bottom) - Math.max(hr.top, r.top);
        const ox = Math.min(hr.right, r.right) - Math.max(hr.left, r.left);
        if (oy > 2 && ox > 2) issues.push({type: 'h1-covered-by-header', detail: `${label(h1)} h1.top=${Math.round(r.top)} header.bottom=${Math.round(hr.bottom)}`});
      }
      // sticky header should be the topmost element at its center
      try {
        const hit = document.elementFromPoint(Math.min(vw - 2, Math.max(2, hr.left + hr.width / 2)), Math.max(2, hr.top + hr.height / 2));
        if (hit && !header.contains(hit) && !hit.closest('[role="dialog"]')) {
          issues.push({type: 'header-covered-by-content', detail: `elementFromPoint=${label(hit)}`});
        }
      } catch (e) {}
    }
  }
  const hasScrollableAncestor = (el) => {
    let n = el.parentElement;
    while (n && n !== document.body) {
      const st = getComputedStyle(n);
      if (/(auto|scroll)/.test(st.overflowX) && n.scrollWidth > n.clientWidth + 2) return true;
      n = n.parentElement;
    }
    return false;
  };
  // 地图要素以 SVG path 暴露 role=button 供键盘/读屏访问；其几何由地图数据决定，
  // 不按 HTML 控件的固定像素目标/视口/兄弟重叠规则约束（也不改几何）。
  const controls = [...document.querySelectorAll('a[href], button, input:not([type="hidden"]), select, textarea, [role="button"], [role="tab"], [role="slider"]')].filter(el => vis(el) && !(el instanceof SVGElement));
  for (const el of controls) {
    const r = el.getBoundingClientRect();
    if ((r.right > vw + 2 || r.left < -2) && !hasScrollableAncestor(el)) {
      issues.push({type: 'control-outside-viewport', detail: `${label(el)} rect=${JSON.stringify(rr(r))}`});
    }
    const isRange = el.tagName === 'INPUT' && el.type === 'range';
    if (!isRange && (r.width < 12 || r.height < 12) && !el.closest('[aria-hidden="true"]')) {
      issues.push({type: 'tiny-click-target', detail: `${label(el)} rect=${JSON.stringify(rr(r))}`});
    }
  }
  // Sibling controls must not overlap each other.
  const groups = new Map();
  for (const el of controls) {
    if (el.closest('.site-nav') || el.closest('[aria-hidden="true"]')) continue;
    const p = el.parentElement;
    if (!p) continue;
    if (!groups.has(p)) groups.set(p, []);
    groups.get(p).push(el);
  }
  for (const els of groups.values()) {
    if (els.length < 2) continue;
    for (let i = 0; i < els.length; i++) {
      for (let j = i + 1; j < els.length; j++) {
        if (els[i].contains(els[j]) || els[j].contains(els[i])) continue;
        const a = els[i].getBoundingClientRect(), b = els[j].getBoundingClientRect();
        const ox = Math.min(a.right, b.right) - Math.max(a.left, b.left);
        const oy = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
        if (ox > 3 && oy > 3) {
          issues.push({type: 'sibling-control-overlap', detail: `${label(els[i])} / ${label(els[j])}`});
        }
      }
    }
  }
  for (const img of document.querySelectorAll('img')) {
    if (vis(img) && img.complete && img.naturalWidth === 0 && img.getAttribute('src')) {
      issues.push({type: 'broken-image', detail: img.getAttribute('src').slice(0, 120)});
    }
  }
  return issues;
}
"""


def layout_issues(page):
    return page.evaluate(LAYOUT_JS)


MODAL_JS = r"""
(sel) => {
  const issues = [];
  const vw = window.innerWidth, vh = window.innerHeight;
  const el = [...document.querySelectorAll(sel)].find((n) => {
    const st = getComputedStyle(n);
    const r = n.getBoundingClientRect();
    return st.display !== 'none' && st.visibility !== 'hidden' && r.width > 1 && r.height > 1;
  });
  if (!el) return [{type: 'modal-missing', detail: sel}];
  const r = el.getBoundingClientRect();
  if (r.left < -1 || r.right > vw + 1) issues.push({type: 'modal-horizontal-clip', detail: `left=${Math.round(r.left)} right=${Math.round(r.right)} vw=${vw}`});
  if (r.top < -1 || r.bottom > vh + 2) issues.push({type: 'modal-vertical-clip', detail: `top=${Math.round(r.top)} bottom=${Math.round(r.bottom)} vh=${vh}`});
  if (el.scrollWidth > el.clientWidth + 2) issues.push({type: 'modal-content-overflow', detail: `scrollWidth=${el.scrollWidth} clientWidth=${el.clientWidth}`});
  const hit = document.elementFromPoint(Math.max(2, Math.min(vw - 2, r.left + r.width / 2)), Math.max(2, Math.min(vh - 2, r.top + r.height / 2)));
  if (hit && !el.contains(hit)) issues.push({type: 'modal-covered', detail: `elementFromPoint=${hit.tagName}.${hit.className}`});
  const buttons = [...el.querySelectorAll('button')].filter((b) => {
    const st = getComputedStyle(b); const br = b.getBoundingClientRect();
    return st.display !== 'none' && st.visibility !== 'hidden' && br.width > 1 && br.height > 1;
  });
  const inScroller = (node) => {
    let n = node.parentElement;
    while (n && n !== el && n !== document.body) {
      const st = getComputedStyle(n);
      if (/(auto|scroll)/.test(st.overflowY) || /(auto|scroll)/.test(st.overflowX)) return true;
      n = n.parentElement;
    }
    return false;
  };
  for (const b of buttons) {
    const br = b.getBoundingClientRect();
    if (br.right > vw + 1 || br.left < -1 || br.bottom > vh + 2 || br.top < -1) {
      if (inScroller(b)) continue;
      issues.push({type: 'modal-button-clipped', detail: `"${(b.textContent || b.getAttribute('aria-label') || '').trim().slice(0, 20)}" rect=${Math.round(br.x)},${Math.round(br.y)},${Math.round(br.width)},${Math.round(br.height)}`});
    }
  }
  return issues;
}
"""


def modal_issues(page, selector):
    return page.evaluate(MODAL_JS, selector)


def clear_log_for_negative_checks(log: PageLog):
    """Keep monitors usable while allowing intentional 4xx API probes."""
    log.bad_responses.clear()


def scrub_obj(value, token):
    if token is None or token == "":
        return value
    if isinstance(value, str):
        return value.replace(token, "[REDACTED-TOKEN]")
    if isinstance(value, list):
        return [scrub_obj(v, token) for v in value]
    if isinstance(value, dict):
        return {k: scrub_obj(v, token) for k, v in value.items()}
    return value


def json_safe(value):
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


# ---------------------------------------------------------------------------
# Scenario reporting
# ---------------------------------------------------------------------------


class ScenarioSkip(Exception):
    """Raised by a scenario to mark a dependency-missing skip (not a failure)."""


class ScenarioResult:
    def __init__(self, name: str):
        self.name = name
        self.status = "pending"  # pass | fail | skip
        self.steps: list[str] = []
        self.error: str | None = None
        self.skip_reason: str | None = None
        self.screenshot: str | None = None
        self.extra_screenshots: list[str] = []
        self.checks: list[dict] = []
        self.console_errors: list[str] = []
        self.page_errors: list[str] = []
        self.failed_requests: list[str] = []
        self.bad_responses: list[str] = []
        self.blocked_external: list[str] = []
        self.duration_ms: int = 0

    def step(self, text: str):
        self.steps.append(text)

    def check(self, ok: bool, message: str):
        self.checks.append({"ok": bool(ok), "message": message})
        if not ok:
            raise AssertionError(message)

    def to_dict(self):
        return {
            "name": self.name,
            "status": self.status,
            "error": self.error,
            "skip_reason": self.skip_reason,
            "repro_steps": self.steps,
            "failure_screenshot": self.screenshot,
            "screenshots": self.extra_screenshots,
            "checks": self.checks,
            "console_errors": self.console_errors,
            "page_errors": self.page_errors,
            "failed_requests": self.failed_requests,
            "bad_responses": self.bad_responses,
            "blocked_external": self.blocked_external,
            "duration_ms": self.duration_ms,
        }


def format_failure(result: ScenarioResult):
    lines = [
        f"FAIL {result.name}: {result.error}",
        f"  screenshot: {result.screenshot}",
        "  repro:",
    ]
    for i, step in enumerate(result.steps, 1):
        lines.append(f"    {i}. {step}")
    return "\n".join(lines)
