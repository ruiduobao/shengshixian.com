#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CTAmap 真实 Vite SPA 的本地测试回环白名单服务（不改 server/serve.py）。

默认完全关闭：无 --local-test 时 /research-errata/* 一律 404；SPA /changes/ 正常提供真实 dist。
路由均来自启动时精确白名单，无目录列表、无目录遍历：
  /、/changes、/changes/、/changes/index.html -> dist/index.html（真实 Vite SPA，绝不替换为假 HTML）
  /assets/<构建产物文件名>（仅 dist/assets 中实际存在的普通文件，静态白名单）
  /favicon.svg（若 dist 中存在）
  /changes/index.json -> 外部冻结文件（--changes-index）或 dist/changes/index.json（原字节）
仅 --local-test 且显式 --generated-dir 时增加：
  /research-errata/、/research-errata/index.html、/research-errata/manifest.json（dist 独立入口）
  /research-errata/<manifest 白名单生成文件>（外部真实生成目录；每次读盘核对 SHA-256）
仅允许回环绑定 127.0.0.1 / localhost。

用法：
  python -I -B -X utf8 serve_local_test_site.py --dist-dir <Vite dist副本> \
    [--changes-index <冻结 changes/index.json>] [--local-test --generated-dir <外部真实生成目录>] \
    [--bind 127.0.0.1] [--port 8790]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
DETAIL_RE = re.compile(r"^review/EV_[A-Za-z0-9_]{3,60}/[A-Za-z0-9][A-Za-z0-9._-]{2,120}/index\.html$")
LOOPBACK_BINDS = {"127.0.0.1", "localhost"}
ERRATA_CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
SPA_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
           "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; "
           "frame-src 'self'; base-uri 'none'; form-action 'none'")

VITE_ASSET_SUFFIXES = {'.js', '.mjs', '.css', '.svg', '.png', '.jpg', '.jpeg', '.webp', '.woff', '.woff2', '.ttf', '.ico'}

MIME_BY_SUFFIX = {
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".woff2": "font/woff2", ".woff": "font/woff",
    ".ttf": "font/ttf", ".ico": "image/x-icon", ".txt": "text/plain; charset=utf-8",
}


class LocalSiteError(Exception):
    """配置/白名单错误。"""


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _safe_rel(rel: Any) -> bool:
    if not isinstance(rel, str) or not rel or len(rel) > 300:
        return False
    if "\\" in rel or rel.startswith("/") or re.match(r"(?i)^[a-z]:", rel):
        return False
    if any(seg in ("", ".", "..") for seg in rel.split("/")):
        return False
    return not any(ord(ch) < 32 for ch in rel)


def _validate_vite_dist(dist: Path) -> None:
    index = dist / "index.html"
    assets = dist / "assets"
    if index.is_symlink() or not index.is_file():
        raise LocalSiteError("dist 副本缺少真实 Vite 产物 index.html")
    if assets.is_symlink() or not assets.is_dir():
        raise LocalSiteError("dist 副本缺少真实 Vite 产物 assets/")


def _load_manifest(dist: Path, generated: Path) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    mpath = dist / "research-errata" / "manifest.json"
    if mpath.is_symlink() or not mpath.is_file():
        raise LocalSiteError("缺少 dist/research-errata/manifest.json（请先运行 add_local_errata_entry.py --local-test）")
    try:
        data = json.loads(mpath.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LocalSiteError("manifest.json 不是合法 UTF-8 JSON") from exc
    if not isinstance(data, dict):
        raise LocalSiteError("manifest.json 必须是对象")
    if data.get("schema") != "ctamap.local-research-errata.manifest.v2" or data.get("entry_route") != "/research-errata/":
        raise LocalSiteError("manifest 类型或入口不匹配")
    entry_sha = data.get("entry_sha256")
    generated_sha = data.get("generated_index_sha256")
    entry = dist / "research-errata" / "index.html"
    gen_index = generated / "index.html"
    if (not isinstance(entry_sha, str) or not HEX64_RE.fullmatch(entry_sha)
            or entry.is_symlink() or not entry.is_file() or sha256_bytes(entry.read_bytes()) != entry_sha):
        raise LocalSiteError("研究勘误入口与清单的 SHA-256 不一致")
    if (not isinstance(generated_sha, str) or not HEX64_RE.fullmatch(generated_sha)
            or gen_index.is_symlink() or not gen_index.is_file()
            or sha256_bytes(gen_index.read_bytes()) != generated_sha):
        raise LocalSiteError("外部生成目录与清单不匹配")
    if data.get("mode") != "local-test" or data.get("local_test_only") is not True:
        raise LocalSiteError("manifest 未声明 local-test 模式")
    if data.get("loopback_only") is not True:
        raise LocalSiteError("manifest 未声明 loopback_only")
    if data.get("publish_allowed") is not False:
        raise LocalSiteError("manifest 允许发布，拒绝（仅本地测试）")
    wl = data.get("whitelist")
    if not isinstance(wl, list) or not wl or len(wl) > 100:
        raise LocalSiteError("manifest.whitelist 缺失、为空或过长")
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for idx, ent in enumerate(wl):
        if not isinstance(ent, dict):
            raise LocalSiteError("whitelist[%d] 非对象" % idx)
        rel, sha = ent.get("file"), ent.get("sha256")
        if not _safe_rel(rel) or not DETAIL_RE.fullmatch(rel):
            raise LocalSiteError("whitelist[%d].file 不是允许的详情路径" % idx)
        if ent.get("route") != "/research-errata/" + rel:
            raise LocalSiteError("whitelist[%d].route 与文件不匹配" % idx)
        if not isinstance(sha, str) or not HEX64_RE.fullmatch(sha):
            raise LocalSiteError("whitelist[%d].sha256 非法" % idx)
        if rel in seen:
            raise LocalSiteError("whitelist 重复文件：%s" % rel)
        seen.add(rel)
        fp = (generated / rel).resolve()
        if not _within(fp, generated.resolve()):
            raise LocalSiteError("whitelist 文件越出外部生成目录")
        entries.append((rel, sha))
    return data, entries


def build_routes(dist_dir: Path, generated_dir: Path | None, local_test: bool,
                 changes_index: Path | None = None) -> dict[str, Any]:
    dist = Path(dist_dir).expanduser().resolve()
    if not dist.is_dir():
        raise LocalSiteError("dist 目录不存在")
    _validate_vite_dist(dist)
    routes: dict[str, tuple[str, Path, str | None]] = {}

    index_file = dist / "index.html"
    for route in ("/", "/changes", "/changes/", "/changes/index.html", "/index.html"):
        routes[route] = ("spa", index_file, None)

    assets_dir = dist / "assets"
    for fp in sorted(assets_dir.rglob("*")):
        if fp.is_symlink() or not fp.is_file():
            continue
        if not _within(fp, assets_dir):
            continue
        rel = fp.relative_to(dist).as_posix()
        if (not _safe_rel(rel) or fp.suffix.lower() not in VITE_ASSET_SUFFIXES
                or any(part.startswith('.') for part in Path(rel).parts)):
            continue
        routes["/" + rel] = ("asset", fp, None)
    favicon = dist / "favicon.svg"
    if favicon.is_file() and not favicon.is_symlink():
        routes["/favicon.svg"] = ("static", favicon, None)

    ci: Path | None = None
    if changes_index is not None:
        supplied_index = Path(changes_index).expanduser()
        if supplied_index.is_symlink() or not supplied_index.is_file():
            raise LocalSiteError("--changes-index 不是存在的普通文件")
        ci = supplied_index.resolve()
    else:
        cand = dist / "changes" / "index.json"
        if cand.is_file() and not cand.is_symlink():
            ci = cand.resolve()
    if ci is None:
        raise LocalSiteError("缺少 changes/index.json；请用 --changes-index 指定只读索引")
    index_sha = sha256_bytes(ci.read_bytes())
    routes["/changes/index.json"] = ("changes_index", ci, index_sha)

    if local_test:
        if generated_dir is None:
            raise LocalSiteError("启用 --local-test 必须显式提供 --generated-dir")
        gen = Path(generated_dir).expanduser().resolve()
        if not gen.is_dir():
            raise LocalSiteError("外部生成目录不存在")
        if gen == dist or _within(gen, dist) or _within(dist, gen):
            raise LocalSiteError("--generated-dir 必须在本地 dist 副本之外")
        manifest, entries = _load_manifest(dist, gen)
        pinned_index = manifest.get('public_event_index', {})
        if (not isinstance(pinned_index, dict) or pinned_index.get('present') is not True
                or pinned_index.get('before_sha256') != index_sha
                or pinned_index.get('after_sha256') != index_sha):
            raise LocalSiteError("公开事件索引与本地清单不一致")
        entry = dist / "research-errata" / "index.html"
        manifest_file = dist / "research-errata" / "manifest.json"
        if entry.is_symlink() or not entry.is_file():
            raise LocalSiteError("dist 缺少 research-errata/index.html")
        routes["/research-errata/"] = ("errata_entry", entry, None)
        routes["/research-errata/index.html"] = ("errata_entry", entry, None)
        routes["/research-errata/manifest.json"] = ("errata_manifest", manifest_file, None)
        for rel, sha in entries:
            fp = gen / rel
            if fp.is_symlink() or not fp.is_file() or not _within(fp, gen):
                raise LocalSiteError("白名单生成文件缺失/越界：%s" % rel)
            route = "/research-errata/" + rel
            routes[route] = ("generated", fp, sha)
            if rel.endswith("/index.html"):
                routes["/research-errata/" + rel[:-len("index.html")]] = ("generated", fp, sha)
    return {
        "dist": dist,
        "generated": Path(generated_dir).expanduser().resolve() if generated_dir else None,
        "changes_index": ci,
        "local_test": local_test,
        "routes": routes,
    }


def _content_type(path: Path) -> str:
    return MIME_BY_SUFFIX.get(path.suffix.lower(), "application/octet-stream")


def _csp_for(kind: str) -> str:
    return ERRATA_CSP if kind in ("errata_entry", "errata_manifest", "generated") else SPA_CSP


class LocalTestHandler(BaseHTTPRequestHandler):
    server_version = "CTAmapLocalTest/2.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002
        return

    def _send(self, status: int, body: bytes, content_type: str, head_only: bool,
              kind: str = "spa", extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Robots-Tag", "noindex, nofollow, noarchive")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", _csp_for(kind))
        self.send_header("X-Local-Test-Mode", "on" if self.server.local_test else "off")  # type: ignore[attr-defined]
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if not head_only and body:
            self.wfile.write(body)

    def _not_found(self, head_only: bool) -> None:
        self._send(404, b"Not found\n", "text/plain; charset=utf-8", head_only, kind="errata_manifest")

    def _handle(self, head_only: bool) -> None:
        # Bind 到回环以外，Host 也必须是回环，避免外部域名重绑定读取本地内容。
        try:
            hosts = self.headers.get_all('Host', [])
            authority = urlsplit('//' + hosts[0]) if len(hosts) == 1 else None
            if (authority is None or authority.hostname not in {'127.0.0.1', 'localhost', '::1'}
                    or authority.username or authority.password or authority.path
                    or authority.query or authority.fragment
                    or (authority.port is not None and authority.port != self.server.server_address[1])):
                self._not_found(head_only)
                return
            target = urlsplit(self.path or "/")
            if target.scheme or target.netloc:
                self._not_found(head_only)
                return
            raw_path = target.path
            path = unquote(raw_path)
        except ValueError:
            self._not_found(head_only)
            return
        if not path.startswith("/") or "\\" in raw_path or "\\" in path or "\x00" in path:
            self._not_found(head_only)
            return
        if ".." in raw_path.split("/") or ".." in path.split("/"):
            self._not_found(head_only)
            return
        spec = self.server.routes.get(path)  # type: ignore[attr-defined]
        if not spec:
            self._not_found(head_only)
            return
        kind, fp, expected_sha = spec
        if fp.is_symlink() or not fp.is_file():
            self._not_found(head_only)
            return
        try:
            body = fp.read_bytes()
        except OSError:
            self._not_found(head_only)
            return
        if kind in ("generated", "changes_index"):
            if expected_sha is None or sha256_bytes(body) != expected_sha:
                self._not_found(head_only)
                return
        self._send(200, body, _content_type(fp), head_only, kind=kind)

    def do_GET(self) -> None:  # noqa: N802
        self._handle(False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle(True)


class LocalTestHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr: tuple[str, int], routes: dict[str, Any], local_test: bool):
        self.routes = routes["routes"]
        self.local_test = local_test
        self.dist = routes["dist"]
        self.generated = routes["generated"]
        self.changes_index = routes["changes_index"]
        super().__init__(addr, LocalTestHandler)


def make_server(dist_dir: Path, generated_dir: Path | None = None, local_test: bool = False,
                bind: str = "127.0.0.1", port: int = 8790,
                changes_index: Path | str | None = None) -> LocalTestHTTPServer:
    if bind not in LOOPBACK_BINDS:
        raise LocalSiteError("仅允许回环绑定（127.0.0.1 或 localhost），拒绝：%s" % bind)
    if generated_dir is not None and not local_test:
        raise LocalSiteError("提供了 --generated-dir 但未启用 --local-test；默认完全关闭，拒绝启用研究勘误入口")
    if local_test and generated_dir is None:
        raise LocalSiteError("启用 --local-test 必须显式提供 --generated-dir")
    routes = build_routes(Path(dist_dir), Path(generated_dir) if generated_dir else None, local_test,
                          Path(changes_index) if changes_index else None)
    return LocalTestHTTPServer((bind, port), routes, local_test)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="CTAmap 真实 Vite SPA 本地测试回环白名单服务（默认完全关闭；不建假 Changes 页面）"
    )
    parser.add_argument("--dist-dir", required=True, help="Vite 构建 dist 副本（index.html + assets/）")
    parser.add_argument("--generated-dir", default=None, help="外部真实生成目录（仅 --local-test）")
    parser.add_argument("--changes-index", default=None, help="冻结 changes/index.json（可选，只读原字节）")
    parser.add_argument("--local-test", action="store_true", help="显式启用研究勘误本地测试（默认关闭）")
    parser.add_argument("--bind", default="127.0.0.1", help="回环绑定（仅 127.0.0.1 / localhost）")
    parser.add_argument("--port", type=int, default=8790, help="监听端口（0 为临时端口）")
    args = parser.parse_args(argv)
    try:
        server = make_server(
            Path(args.dist_dir),
            Path(args.generated_dir) if args.generated_dir else None,
            args.local_test,
            args.bind,
            args.port,
            Path(args.changes_index) if args.changes_index else None,
        )
    except (LocalSiteError, OSError) as exc:
        print("启动失败：%s" % exc, file=sys.stderr)
        return 2
    host, port = server.server_address[:2]
    print("本地回环测试站：http://%s:%d/changes/（模式：%s）" % (
        host, port, "local-test：研究勘误入口开启" if args.local_test else "默认完全关闭：无研究勘误入口"))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
