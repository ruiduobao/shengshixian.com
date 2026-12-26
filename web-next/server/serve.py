#!/usr/bin/env python3
"""CTAmap 本地预览主机（仅回环 127.0.0.1，Python 标准库）。

职责
----
* 绑定 127.0.0.1；默认端口 8912（正式本地预览），同一脚本也可用 --port 8911
  启动开发数据服务。绝不监听公网地址。
* 新架构（v4 免登录）：页面与全部业务写入（免登录访客用户名/邮箱提交编辑与
  留言、受权审核、管理员终审）统一由 Node 本机代理
  ``tools/preview-worker.mjs`` 调度的真实 ``cloud/worker.mjs`` 承载；本服务
  在 8911 仅提供只读地图/年度数据源，由预览代理按 GET/HEAD 白名单转发。
* 只从本文件所在目录（server/）导入并按顺序调用同级只读模块
  catalog.py / search.py / native_features.py / topology.py，每个模块暴露
  ``handle(handler, path, query) -> bool``；query 为单值 dict[str, str]。
  模块文件后出现也能被延迟加载（无需重启）；--reload 可在模块变动后热重载。
* 已退役：/login/ 公开登录页、/api/auth/*、普通账号会话（/api/session）、
  旧 /api/proposals、/api/reviews、/api/clues*（含测试写入）、/api/admin*
  与旧拓扑写入路由；均在本服务直接返回 404，不回落 legacy 镜像、不写库。
* 新站只从 dist/ 提供以下页面与资源：
    /、/index.html
    /atlas/、/download/、/edit/、/guide/、/review/、/admin/、/compare/、/changes/、/clues/、/ai/（含无尾斜线与 /index.html）
    /changes/index.json、/changes/diffs/YYYY.json（新站静态事件/差异文件，直接 200，不做目录规范化重定向）
    /relations/index.json、/relations/by-year/YYYY/XXXXXX.json（公开父属关系数据，来自显式外置根；配置根时必须提供匹配 sourceVersionId，缺失时 404）
    /years/YYYY/（直接 dist/years/YYYY/index.html，不做 SPA 兜底）
    /img/years/YYYY/<name>.png（仅 dist 年度页实际引用的公开年度图；1999 澳门图固定字节/SHA 校验）
    /sitemap-years.xml、/favicon.*、/robots.txt、/sitemap.xml、/manifest*
    /assets/...（新站 dist/assets 优先；/assets/js、/assets/css 等旧站前缀优先 legacy）
* 其余旧网址原样走 legacy/ 镜像：保留中文、尾斜线、原始 .html 形式与相对
  静态资源；兼容清单 compat/legacy-route-map.json 的别名 301/308 保留 query；
  */index.html 规范到目录尾斜线。不做全站 SPA 兜底，不把未知路径重写到
  首页；没有镜像或路径缺失时返回可诊断的 404。
* legacy 文章/入口 HTML 接入 tools/legacy_comments.py 与 CSP
  connect-src 'self'; form-action 'self'，防止误写生产评论并重算 Content-Length。
* 安全：仅 GET/HEAD/POST；拒绝跨站 Origin / Sec-Fetch-Site=cross-site、
  DNS 重绑定 Host、路径穿越、空字节、反斜杠、隐藏文件、符号链接逃逸，以及
  任何 server/dist/legacy 之外的本机文件。静态资源逐请求读取并带 ETag，
  磁盘改动立即生效。

本文件不包含任何云平台凭据读写逻辑，也不执行部署。
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import html
import importlib
import importlib.util
import io
import json
import mimetypes
import os
import re
import shutil
import socket
import stat
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from datetime import datetime, timezone
from email.utils import formatdate, parsedate_to_datetime
from html.parser import HTMLParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SERVICE_ID = "ctamap-local-preview"
VERSION = "1.0.0"
DEFAULT_PORT = 8912
LOOPBACK_HOST = "127.0.0.1"
MAX_PATH_BYTES = 4096
DEFAULT_MAX_BODY = 4 * 1024 * 1024
PROBE_TIMEOUT = 0.6
# 退役 POST 在返回 404 前只做有界丢弃：不解码、不持久化、不等待大请求体。
RETIRED_BODY_DISCARD_LIMIT = 64 * 1024
RETIRED_BODY_DISCARD_TIMEOUT = 1.0

SERVER_DIR_DEFAULT = Path(__file__).resolve().parent
SITE_ROOT_DEFAULT = SERVER_DIR_DEFAULT.parent
if str(SITE_ROOT_DEFAULT) not in sys.path:
    sys.path.insert(0, str(SITE_ROOT_DEFAULT))
import relations_reader  # noqa: E402

# 只加载只读数据模块（依赖在前）：accounts/clues/proposals/review 不再挂载。
MODULE_IMPORT_ORDER = ("catalog", "search", "topology", "native_features")
MODULE_CALL_ORDER = ("native_features", "topology", "search", "catalog")
MODULE_RETRY_SECONDS = 2.0

NEW_PAGE_NAMES = frozenset(
    {"atlas", "download", "edit", "guide", "review", "admin", "compare", "changes", "clues", "ai"}
)
PRIVATE_NEW_PAGE_NAMES = frozenset({"edit", "review", "admin", "clues"})
# 已退役的新站/旧站页面命名空间：显式 404，不进入 legacy 镜像。
RETIRED_PAGE_NAMES = frozenset({"login"})
# 已退役的 API：登录/账号会话、旧提案/审阅/留言/后台写入，本地只读数据服务
# 不再提供实现；写入统一由 Node 预览 Worker（cloud/worker.mjs）承载。
RETIRED_API_EXACT = frozenset(
    {
        "/api/auth",
        "/api/session",
        "/api/proposals",
        "/api/reviews",
        "/api/clues",
        "/api/clues/public",
        "/api/topology/reviews",
        "/api/v1/contributions",
        "/api/v1/review-queue",
        "/api/owner-admin/session",
        "/api/owner-admin/verify",
        "/api/owner-admin/logout",
        "/api/admin/messages",
        "/api/admin/contributions",
        "/__ctamap/clues/public/test-write",
        "/__ctamap/clues/public/test-remove",
    }
)
RETIRED_API_PREFIXES = (
    "/api/auth/",
    "/api/clues/",
    "/api/proposals/",
    "/api/reviews/",
    "/api/admin/",
    "/api/owner-admin/",
    "/api/v1/contributions/",
    "/api/v1/review-queue/",
    "/__ctamap/clues/",
)


def _is_retired_api_path(path: str) -> bool:
    route = path.rstrip("/") or "/"
    return route in RETIRED_API_EXACT or route.startswith(RETIRED_API_PREFIXES)
ROOT_WHITELIST = frozenset(
    {
        "/favicon.svg",
        "/favicon.ico",
        "/favicon.png",
        "/apple-touch-icon.png",
        "/robots.txt",
        "/sitemap.xml",
        "/manifest.webmanifest",
        "/site.webmanifest",
    }
)
# 这些目录绝不作为旧站路径对外提供（避免误把工程文件映射出去）。
DENY_FIRST_SEGMENTS = frozenset(
    {"server", "dist", "legacy", "node_modules", "src", "tools"}
)
API_PREFIXES = ("/api/", "/legacy-api/", "/data/")
# 旧站 VitePress 资源目录；这些前缀即使新站 assets/ 同名也优先 legacy/。
LEGACY_ASSET_DIRS = frozenset({"js", "css", "img"})

MIME_OVERRIDES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".cjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".geojson": "application/geo+json; charset=utf-8",
    ".topojson": "application/topojson+json; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".svg": "image/svg+xml; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".tsv": "text/tab-separated-values; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".ico": "image/x-icon",
    ".bmp": "image/bmp",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".eot": "application/vnd.ms-fontobject",
    ".wasm": "application/wasm",
    ".pdf": "application/pdf",
    ".zip": "application/zip",
    ".gz": "application/gzip",
    ".pmtiles": "application/octet-stream",
    ".pbf": "application/x-protobuf",
    ".mvt": "application/vnd.mapbox-vector-tile",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".gpkg": "application/geopackage+sqlite3",
    ".sqlite": "application/vnd.sqlite3",
    ".sqlite3": "application/vnd.sqlite3",
    ".db": "application/vnd.sqlite3",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".webp": "image/webp",
}

_ENC_SLASH_RE = re.compile(r"%(?:2f|5c)", re.IGNORECASE)
_BAD_ENC_RE = re.compile(r"%(?:00|0d|0a)", re.IGNORECASE)
_YEAR_PATH_RE = re.compile(r"^/years/(\d{4})(?:/(.*))?$")
_ANNUAL_IMAGE_PATH_RE = re.compile(
    r"/img/years/([0-9]{4})/([A-Za-z0-9][A-Za-z0-9._-]*\.png)"
)
_CHANGES_DIFF_PATH_RE = re.compile(r"^/changes/diffs/(\d{4})\.json$")
_RELATIONS_SHARD_RE = re.compile(r"^by-year/(\d{4})/(\d{6})\.json$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
CHANGES_DIFF_FIRST_YEAR = 1950
CHANGES_DIFF_LAST_YEAR = 2026
ANNUAL_IMAGE_FIRST_YEAR = 1949
ANNUAL_IMAGE_LAST_YEAR = 2026
PINNED_ANNUAL_IMAGES = {
    "img/years/1999/annual-1999-macau-820000-prefecture.png": {
        "bytes": 320145,
        "sha256": "1b9ad3c411187dbbdf657d5bceb93d6c19656bea11c412037ebe4ad9f1389e33",
    },
}


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------


class LogSink:
    """线程安全的日志输出；--log-file 追加写入，不记录请求体或凭据。"""

    def __init__(self, path: Path | None, quiet: bool = False):
        self.quiet = quiet
        self._lock = threading.Lock()
        self._stream = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._stream = path.open("a", encoding="utf-8", buffering=1, errors="replace")

    def write(self, line: str) -> None:
        line = line.rstrip("\n")
        with self._lock:
            if not self.quiet:
                try:
                    sys.stderr.write(line + "\n")
                    sys.stderr.flush()
                except OSError:
                    pass
            if self._stream is not None:
                try:
                    self._stream.write(line + "\n")
                except OSError:
                    pass

    def close(self) -> None:
        with self._lock:
            if self._stream is not None:
                try:
                    self._stream.close()
                except OSError:
                    pass
                self._stream = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 模块加载与分发
# ---------------------------------------------------------------------------


class ModuleRegistry:
    """延迟导入 server/ 同级模块；缺失时重试，便于其他代理并行交付。"""

    def __init__(
        self,
        server_dir: Path,
        log: LogSink,
        reload_enabled: bool = False,
        disabled: bool = False,
    ):
        self.server_dir = server_dir
        self.log = log
        self.reload_enabled = bool(reload_enabled)
        self.disabled = bool(disabled)
        self._lock = threading.RLock()
        self._slots = {
            name: {
                "module": None,
                "mtime": None,
                "next_retry": 0.0,
                "last_error": None,
                "pending_logged": False,
            }
            for name in MODULE_IMPORT_ORDER
        }

    def _ensure_path(self) -> None:
        directory = str(self.server_dir)
        if directory not in sys.path:
            sys.path.insert(0, directory)

    def refresh(self) -> None:
        if self.disabled:
            return
        with self._lock:
            self._ensure_path()
            now = time.monotonic()
            for name in MODULE_IMPORT_ORDER:
                slot = self._slots[name]
                module_path = self.server_dir / f"{name}.py"
                try:
                    mtime = module_path.stat().st_mtime_ns
                except OSError:
                    if slot["module"] is None and not slot["pending_logged"]:
                        slot["pending_logged"] = True
                        self.log.write(
                            f"[{_now_iso()}] module {name}: waiting for {module_path.name}"
                        )
                    continue

                if slot["module"] is None:
                    if now < slot["next_retry"]:
                        continue
                    try:
                        module = importlib.import_module(name)
                    except Exception as exc:  # noqa: BLE001 - 模块未就绪不应拖垮主机
                        message = f"{type(exc).__name__}: {exc}"
                        if message != slot["last_error"]:
                            slot["last_error"] = message
                            self.log.write(
                                f"[{_now_iso()}] module {name}: import failed ({message})"
                            )
                        slot["next_retry"] = now + MODULE_RETRY_SECONDS
                        continue
                    if not callable(getattr(module, "handle", None)):
                        message = "missing callable handle(handler, path, query)"
                        if message != slot["last_error"]:
                            slot["last_error"] = message
                            self.log.write(
                                f"[{_now_iso()}] module {name}: {message}"
                            )
                        slot["next_retry"] = now + MODULE_RETRY_SECONDS
                        continue
                    slot["module"] = module
                    slot["mtime"] = mtime
                    slot["last_error"] = None
                    slot["pending_logged"] = True
                    self.log.write(f"[{_now_iso()}] module {name}: loaded")
                elif self.reload_enabled and mtime != slot["mtime"]:
                    try:
                        module = importlib.reload(slot["module"])
                    except Exception as exc:  # noqa: BLE001
                        message = f"{type(exc).__name__}: {exc}"
                        if message != slot["last_error"]:
                            slot["last_error"] = message
                            self.log.write(
                                f"[{_now_iso()}] module {name}: reload failed ({message})"
                            )
                        continue
                    if not callable(getattr(module, "handle", None)):
                        self.log.write(
                            f"[{_now_iso()}] module {name}: reloaded but handle is missing"
                        )
                        continue
                    slot["module"] = module
                    slot["mtime"] = mtime
                    slot["last_error"] = None
                    self.log.write(f"[{_now_iso()}] module {name}: reloaded")

    def dispatch(self, handler, path: str, query: dict[str, str]) -> str | None:
        """按 MODULE_CALL_ORDER 调用 handle；返回命中的模块名或 None。"""
        if self.disabled:
            return None
        self.refresh()
        for name in MODULE_CALL_ORDER:
            module = self._slots[name]["module"]
            if module is None:
                continue
            try:
                handled = module.handle(handler, path, query)
            except (BrokenPipeError, ConnectionResetError):
                handler.close_connection = True
                return name
            except Exception:  # noqa: BLE001
                request_id = getattr(handler, "request_id", "-")
                self.log.write(
                    f"[{_now_iso()}] ERROR module={name} request={request_id} "
                    f"path={path!r}\n{traceback.format_exc()}"
                )
                if not getattr(handler, "_ctamap_response_started", False):
                    handler.send_error_json(
                        500,
                        "内部服务错误",
                        f"模块 {name} 处理请求时发生异常",
                    )
                else:
                    handler.close_connection = True
                return name
            if handled:
                return name
        return None

    def status(self) -> dict[str, str]:
        result: dict[str, str] = {}
        with self._lock:
            for name in MODULE_IMPORT_ORDER:
                slot = self._slots[name]
                if slot["module"] is not None:
                    result[name] = "loaded"
                elif slot["last_error"]:
                    result[name] = "error: " + slot["last_error"]
                else:
                    result[name] = "pending"
        return result


class LegacyCommentsAdapter:
    """按需加载 tools/legacy_comments.py，为 legacy HTML 文档做本地评论保护。"""

    def __init__(self, tools_dir: Path, log: LogSink):
        self.tools_dir = tools_dir
        self.log = log
        self._lock = threading.Lock()
        self._module = None
        self._mtime = None
        self._last_error = None
        self._next_retry = 0.0
        self._missing_logged = False

    def _load(self):
        path = self.tools_dir / "legacy_comments.py"
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            mtime = None
            if self._module is not None:
                return self._module
            if not self._missing_logged:
                self._missing_logged = True
                self.log.write(
                    f"[{_now_iso()}] legacy comments: waiting for {path}"
                )
            return None

        with self._lock:
            # 工具更新后自动重新加载，避免继续使用旧版路径判断。
            if self._module is not None and mtime == self._mtime:
                return self._module
            now = time.monotonic()
            if self._module is None and now < self._next_retry:
                return None
            try:
                spec = importlib.util.spec_from_file_location(
                    "ctamap_legacy_comments", path
                )
                if spec is None or spec.loader is None:
                    raise ImportError("无法创建模块 spec")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                if not callable(getattr(module, "response_headers", None)) or not callable(
                    getattr(module, "rewrite_local_html", None)
                ):
                    raise ImportError("缺少 response_headers / rewrite_local_html")
            except Exception as exc:  # noqa: BLE001
                message = f"{type(exc).__name__}: {exc}"
                if message != self._last_error:
                    self._last_error = message
                    self.log.write(
                        f"[{_now_iso()}] legacy comments: load failed ({message})"
                    )
                self._next_retry = now + 2.0
                return self._module
            self._module = module
            self._mtime = mtime
            self._last_error = None
            self.log.write(
                f"[{_now_iso()}] legacy comments: loaded {path.name} (mtime={mtime})"
            )
            return module

    def apply(
        self, html_bytes: bytes, path: str, hostname: str
    ) -> tuple[bytes, dict[str, str]]:
        module = self._load()
        if module is None:
            return html_bytes, {}
        headers: dict[str, str] = {}
        rewritten = html_bytes
        try:
            raw_headers = module.response_headers(path, hostname)
            if isinstance(raw_headers, dict):
                for key, value in raw_headers.items():
                    if isinstance(key, str) and isinstance(value, str):
                        headers[key] = value
        except Exception:  # noqa: BLE001
            self.log.write(
                f"[{_now_iso()}] legacy comments: response_headers failed\n"
                f"{traceback.format_exc()}"
            )
        try:
            result = module.rewrite_local_html(html_bytes, path, hostname)
            if isinstance(result, (bytes, bytearray)):
                rewritten = bytes(result)
            else:
                self.log.write(
                    f"[{_now_iso()}] legacy comments: rewrite returned "
                    f"{type(result).__name__}, keeping original bytes"
                )
        except Exception:  # noqa: BLE001
            self.log.write(
                f"[{_now_iso()}] legacy comments: rewrite failed\n"
                f"{traceback.format_exc()}"
            )
        return rewritten, headers


class RouteAliasTable:
    """加载兼容代理产出的 compat/legacy-route-map.json（按 mtime 自动刷新）。"""

    ALLOWED_STATUS = frozenset({301, 302, 303, 307, 308})

    def __init__(self, path: Path, log: LogSink):
        self.path = path
        self.log = log
        self._lock = threading.Lock()
        self._mtime = None
        self._aliases: dict[str, tuple[int, str]] = {}
        self._loaded = False
        self._last_error = None

    @staticmethod
    def _valid_decoded_path(value) -> bool:
        if not isinstance(value, str) or not value.startswith("/"):
            return False
        if len(value) > MAX_PATH_BYTES or "\\" in value or "\x00" in value:
            return False
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            return False
        return not any(segment in (".", "..") for segment in value.split("/"))

    def _load(self) -> dict[str, tuple[int, str]]:
        try:
            mtime = self.path.stat().st_mtime_ns
        except OSError:
            if not self._loaded:
                self._loaded = True
                self.log.write(
                    f"[{_now_iso()}] compat aliases: not found at {self.path}"
                )
            return self._aliases
        with self._lock:
            if self._mtime == mtime:
                return self._aliases
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
                raw_aliases = payload.get("aliases")
                if not isinstance(raw_aliases, list):
                    raise ValueError("aliases 不是数组")
                aliases: dict[str, tuple[int, str]] = {}
                skipped = 0
                for item in raw_aliases:
                    if not isinstance(item, dict):
                        skipped += 1
                        continue
                    source = item.get("from")
                    target = item.get("to")
                    status = item.get("status", 308)
                    if (
                        not self._valid_decoded_path(source)
                        or not self._valid_decoded_path(target)
                        or not isinstance(status, int)
                        or status not in self.ALLOWED_STATUS
                    ):
                        skipped += 1
                        continue
                    if source in aliases:
                        skipped += 1
                        continue
                    aliases[source] = (status, target)
            except Exception as exc:  # noqa: BLE001
                message = f"{type(exc).__name__}: {exc}"
                if message != self._last_error:
                    self._last_error = message
                    self.log.write(
                        f"[{_now_iso()}] compat aliases: load failed ({message})"
                    )
                return self._aliases
            self._mtime = mtime
            self._aliases = aliases
            self._last_error = None
            self.log.write(
                f"[{_now_iso()}] compat aliases: loaded {len(aliases)} "
                f"(skipped {skipped}) from {self.path.name}"
            )
            return self._aliases

    def lookup(self, path: str) -> tuple[int, str] | None:
        return self._load().get(path)

    def count(self) -> int:
        return len(self._load())


# ---------------------------------------------------------------------------
# 路径工具
# ---------------------------------------------------------------------------


def _is_loopback_hostname(hostname: str | None) -> bool:
    if not hostname:
        return False
    host = hostname.strip().lower().strip("[]")
    if host in ("127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"):
        return True
    # IPv4 127.0.0.0/8
    if host.startswith("127."):
        return True
    return False


def _host_from_header(value: str) -> str | None:
    value = value.strip()
    if not value:
        return None
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            return None
        return value[1:end]
    return value.rsplit(":", 1)[0] if ":" in value else value


def _within(root: Path, target: Path) -> bool:
    try:
        root_n = os.path.normcase(os.path.realpath(os.fspath(root)))
        target_n = os.path.normcase(os.path.realpath(os.fspath(target)))
        return os.path.commonpath([root_n, target_n]) == root_n
    except (ValueError, OSError):
        return False


def _guess_content_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in MIME_OVERRIDES:
        return MIME_OVERRIDES[suffix]
    guessed, _encoding = mimetypes.guess_type(str(path))
    if guessed:
        if guessed.startswith("text/") and "charset" not in guessed:
            return guessed + "; charset=utf-8"
        return guessed
    return "application/octet-stream"


def _quote_path_for_location(path: str) -> str:
    return urllib.parse.quote(path, safe="/:@!$&'()*+,;=-._~")


class _AnnualImageReferences(HTMLParser):
    """收集真实 <img src> / <a href>；注释与 script/style 文本不参与。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.refs: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attribute = {"img": "src", "a": "href"}.get(tag)
        if attribute is None:
            return
        for name, value in attrs:
            if name == attribute and value is not None:
                self.refs.add(value)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)


def _is_retired_route(path: str) -> str | None:
    """返回退役原因（login/api），否则 None。"""
    stripped = path.rstrip("/") or "/"
    first = stripped.lstrip("/").split("/", 1)[0].lower()
    if first in RETIRED_PAGE_NAMES:
        return "login"
    if _is_retired_api_path(stripped):
        return "api"
    return None


# ---------------------------------------------------------------------------
# HTTP 处理器
# ---------------------------------------------------------------------------


class PreviewHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"CTAmapLocalPreview/{VERSION}"
    sys_version = ""

    # ---- 基础钩子 --------------------------------------------------------

    def version_string(self) -> str:  # noqa: D401
        return self.server_version

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        # 统一由 _dispatch 输出结构化访问日志，避免重复。
        return

    def send_response(self, code: int, message: str | None = None) -> None:
        self._ctamap_status = int(code)
        self._ctamap_response_started = True
        super().send_response(code, message)

    def send_header(self, keyword: str, value: str) -> None:
        headers = getattr(self, "_ctamap_headers", None)
        if headers is not None:
            headers[keyword.lower()] = value
        super().send_header(keyword, value)

    def end_headers(self) -> None:
        headers = getattr(self, "_ctamap_headers", None)
        if headers is not None:
            # 所有响应（包括模块自行发送的响应）统一补齐基础安全头。
            if "x-content-type-options" not in headers:
                self.send_header("X-Content-Type-Options", "nosniff")
            if "referrer-policy" not in headers:
                self.send_header("Referrer-Policy", "same-origin")
            if "x-frame-options" not in headers:
                self.send_header("X-Frame-Options", "SAMEORIGIN")
            if "cross-origin-resource-policy" not in headers:
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            if "x-request-id" not in headers:
                request_id = getattr(self, "request_id", None)
                if request_id:
                    self.send_header("X-Request-Id", request_id)
        status = getattr(self, "_ctamap_status", None)
        method = getattr(self, "command", "GET")
        if (
            status not in (204, 304)
            and method != "HEAD"
            and headers is not None
            and "content-length" not in headers
            and "transfer-encoding" not in headers
        ):
            # 模块响应若未声明长度，关闭连接，避免 HTTP/1.1 持久连接悬挂。
            self.close_connection = True
        super().end_headers()

    # ---- 请求入口 --------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch()

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch()

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch()

    def __getattr__(self, name: str):
        # 未显式实现的 HTTP 方法（PUT/DELETE/OPTIONS/...）统一走 405，
        # 而不是 BaseHTTPRequestHandler 默认的 501。
        if name.startswith("do_"):
            return self._dispatch
        raise AttributeError(name)

    def _dispatch(self) -> None:
        start = time.perf_counter()
        self.request_id = uuid.uuid4().hex[:12]
        self._ctamap_status = None
        self._ctamap_response_started = False
        self._ctamap_headers = {}
        self._ctamap_module = None
        self._ctamap_route = None
        self._ctamap_body_length = 0
        self._ctamap_path = None
        try:
            if not self._check_host():
                return
            if not self._check_cross_site():
                return
            method = self.command.upper()
            if method not in ("GET", "HEAD", "POST"):
                self._method_not_allowed()
                return
            if not self.path.startswith("/"):
                self._error(400, "请求目标无效", "只接受 origin-form 路径（以 / 开头）。")
                return
            if not self._check_request_body(method):
                return

            split = urllib.parse.urlsplit(self.path)
            raw_path = split.path or "/"
            path = self._decode_path(raw_path)
            if path is None:
                return
            query = self._parse_query(split.query, path)
            self._ctamap_path = path
            self._ctamap_raw_query = split.query
            self._ctamap_query = query
            self.query = query
            self.site_root = self.server.site_root
            self.dist_root = self.server.dist_root
            self.legacy_root = self.server.legacy_root
            self.server_root = self.server.modules.server_dir
            self.max_body_bytes = self.server.max_body

            if path == "/__ctamap/health":
                self._route = "health"
                self._health()
                return

            # 已退役的登录页/账号与旧写入接口：本地只读服务明确 404，
            # 不进入模块分发，也不回落 legacy 镜像。
            retired = _is_retired_route(path)
            if retired is not None:
                self._ctamap_route = f"retired:{retired}"
                if method == "POST":
                    self.close_connection = True
                    self._discard_declared_body(
                        getattr(self, "_ctamap_body_length", 0),
                        RETIRED_BODY_DISCARD_LIMIT,
                        RETIRED_BODY_DISCARD_TIMEOUT,
                    )
                if retired == "login":
                    self._error(404, "页面不存在", f"路径 {path} 已退役，不再提供公开登录页。")
                else:
                    self.send_error_json(
                        404,
                        "接口不存在",
                        f"{path} 已退役；本地业务提交请使用新版 Worker 预览入口。",
                    )
                return

            # 所有动态/API 模块优先；它们自行决定是否接管路径。
            module_name = self.server.modules.dispatch(self, path, query)
            if module_name is not None:
                self._ctamap_module = module_name
                self._ctamap_route = f"module:{module_name}"
                if method == "POST":
                    # 未读完请求体的风险由关闭连接消除。
                    self.close_connection = True
                return

            if method == "POST":
                # 静态页面/镜像不支持 POST；接口未命中即 404。
                if self._is_api_path(path):
                    self._error_json(404, "接口不存在", f"没有模块处理 POST {path}")
                else:
                    self._error(404, "未找到可提交的接口", f"路径 {path} 不支持 POST。")
                return

            if DENY_FIRST_SEGMENTS & set(
                seg.lower() for seg in path.split("/")[1:2] if seg
            ):
                self._error(404, "页面不存在", "该路径不在站点公开范围内。")
                return

            # 兼容清单（compat/legacy-route-map.json）优先于静态镜像查找，
            # 只做 301/308 等重定向并保留原始 query。
            if self._route_alias(path):
                return
            if self._route_new_page(path):
                return
            if self._route_special(path):
                return
            if self._route_new_page_namespace(path):
                return
            if self._route_assets(path):
                return
            if self._route_legacy(path):
                return
            self._not_found(path)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:  # noqa: BLE001
            self.server.log.write(
                f"[{_now_iso()}] ERROR request={self.request_id} "
                f"method={getattr(self, 'command', '?')} path={self._safe_log_path()!r}\n"
                f"{traceback.format_exc()}"
            )
            if not getattr(self, "_ctamap_response_started", False):
                self._error(
                    500,
                    "服务器内部错误",
                    f"请求编号 {self.request_id}；请查看服务端日志。",
                )
            else:
                self.close_connection = True
        finally:
            elapsed = (time.perf_counter() - start) * 1000.0
            status = self._ctamap_status if self._ctamap_status is not None else 0
            route = self._ctamap_route or self._ctamap_module or "-"
            self.server.log.write(
                f"[{_now_iso()}] {self.client_address[0]} {self.command} "
                f"{self._safe_log_path()} {status} "
                f"{elapsed:.1f}ms route={route} id={self.request_id}"
            )

    def _safe_log_path(self) -> str:
        """日志只记录解码后的路径，绝不包含 query（OAuth code/state 等）。"""
        path = getattr(self, "_ctamap_path", None)
        if isinstance(path, str) and path:
            return path.split("?", 1)[0]
        raw = getattr(self, "path", "-")
        if isinstance(raw, str):
            return raw.split("?", 1)[0]
        return "-"

    # ---- 安全校验 --------------------------------------------------------

    def _check_host(self) -> bool:
        host_header = self.headers.get("Host")
        if host_header is None:
            self._error(400, "缺少 Host", "HTTP/1.1 请求必须提供 Host 头。")
            return False
        hostname = _host_from_header(host_header)
        if not _is_loopback_hostname(hostname):
            self._error_json(403, "仅允许本机访问", "Host 头必须是本机回环地址。")
            return False
        return True

    def _check_cross_site(self) -> bool:
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site == "cross-site":
            self._error_json(403, "拒绝跨站请求", "Sec-Fetch-Site 为 cross-site。")
            return False

        origin = self.headers.get("Origin")
        if origin is not None:
            if not self._origin_allowed(origin):
                self._error_json(403, "拒绝跨站请求", "Origin 不是本机允许的来源。")
                return False
        else:
            referer = self.headers.get("Referer")
            if referer and not self._origin_allowed(referer, allow_path=True):
                if self.command == "POST":
                    self._error_json(403, "拒绝跨站请求", "Referer 不是本机允许的来源。")
                    return False
        return True

    def _origin_allowed(self, value: str, allow_path: bool = False) -> bool:
        value = value.strip()
        if value.lower() == "null":
            return False
        try:
            parts = urllib.parse.urlsplit(value)
        except ValueError:
            return False
        if parts.scheme.lower() not in ("http", "https"):
            return False
        if not _is_loopback_hostname(parts.hostname):
            return False
        try:
            port = parts.port
        except ValueError:
            return False
        effective_port = port if port is not None else (443 if parts.scheme == "https" else 80)
        allowed_ports = {80, 443, 8910, 8911, 8912, int(self.server.server_port)}
        if effective_port not in allowed_ports:
            return False
        if not allow_path and (parts.path not in ("", "/") or parts.query or parts.fragment):
            # 浏览器 Origin 通常不含路径；含路径的只有 Referer，单独处理。
            return False
        return True

    def _check_request_body(self, method: str) -> bool:
        te = self.headers.get("Transfer-Encoding")
        cl = self.headers.get("Content-Length")
        if te is not None and cl is not None:
            self._error(400, "请求头冲突", "同时提供了 Content-Length 与 Transfer-Encoding。")
            return False
        if te is not None and te.strip().lower() not in ("", "identity"):
            self._error(
                411,
                "需要 Content-Length",
                "本机服务不支持分块传输（Transfer-Encoding），请提供 Content-Length。",
            )
            self.close_connection = True
            return False
        if method == "POST":
            if cl is None:
                self._error(411, "需要 Content-Length", "POST 请求必须提供 Content-Length。")
                self.close_connection = True
                return False
            try:
                length = int(cl, 10)
            except (TypeError, ValueError):
                self._error(400, "Content-Length 无效", "Content-Length 必须是整数。")
                self.close_connection = True
                return False
            if length < 0:
                self._error(400, "Content-Length 无效", "Content-Length 不能为负数。")
                self.close_connection = True
                return False
            if length > self.server.max_body:
                # 先有限度地排空请求体，避免客户端仍在写入时被重置连接看不到 413。
                self._drain_body(length)
                self._error(
                    413,
                    "请求体过大",
                    f"最大允许 {self.server.max_body} 字节。",
                )
                self.close_connection = True
                return False
            self._ctamap_body_length = length
        elif cl is not None:
            try:
                length = int(cl, 10)
            except ValueError:
                length = 0
            if length > 0:
                # GET/HEAD 携带请求体罕见；不读取，直接关闭连接防止串包。
                self.close_connection = True
        return True

    def _discard_declared_body(self, length: int, max_bytes: int, timeout: float) -> None:
        """有界丢弃已声明的原始请求体：不解码、不持久化，超上限/超时即停。

        每次迭代只调用一次 ``read1``（至多一轮底层读取），并在读取前按
        monotonic 截止时间收紧 socket 超时；若无法建立受限超时且不是
        BytesIO 等内存流，则直接不读，避免退化为无界等待。
        """
        remaining = min(max(0, int(length)), max(0, int(max_bytes)))
        if remaining <= 0:
            return
        reader = getattr(self, "rfile", None)
        if reader is None:
            return
        read_once = getattr(reader, "read1", None)
        in_memory = isinstance(reader, io.BytesIO)
        if not callable(read_once):
            if not in_memory:
                return
            read_once = reader.read
        connection = getattr(self, "connection", None)
        can_timeout = (
            connection is not None
            and hasattr(connection, "settimeout")
            and hasattr(connection, "gettimeout")
        )
        previous = None
        has_previous = False
        if can_timeout:
            try:
                previous = connection.gettimeout()
                has_previous = True
            except OSError:
                can_timeout = False
        if not can_timeout and not in_memory:
            return
        try:
            deadline = time.monotonic() + max(0.0, float(timeout))
            while remaining > 0:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                if can_timeout:
                    try:
                        connection.settimeout(left)
                    except OSError:
                        can_timeout = False
                        if not in_memory:
                            break
                try:
                    chunk = read_once(min(remaining, 8192))
                except (OSError, ValueError):
                    break
                if not chunk:
                    break
                remaining -= len(chunk)
        finally:
            if has_previous:
                try:
                    connection.settimeout(previous)
                except OSError:
                    pass

    def _drain_body(self, length: int) -> None:
        """丢弃超大请求体（最多 16 MiB、1 秒），便于客户端正常收到 413 响应。"""
        self._discard_declared_body(
            length,
            16 * 1024 * 1024,
            RETIRED_BODY_DISCARD_TIMEOUT,
        )

    def _decode_path(self, raw_path: str) -> str | None:
        if len(raw_path) > MAX_PATH_BYTES:
            self._error(414, "路径过长", "请求路径超过长度限制。")
            return None
        if _BAD_ENC_RE.search(raw_path):
            self._error(400, "路径无效", "路径包含空字节或控制字符。")
            return None
        try:
            decoded = urllib.parse.unquote(raw_path, encoding="utf-8", errors="strict")
        except UnicodeDecodeError:
            self._error(400, "路径编码无效", "路径必须是合法的 UTF-8 百分号编码。")
            return None
        if not decoded.startswith("/"):
            self._error(400, "路径无效", "路径必须以 / 开头。")
            return None
        if "\x00" in decoded or "\\" in decoded:
            self._error(400, "路径无效", "路径不能包含空字节或反斜杠。")
            return None
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded):
            self._error(400, "路径无效", "路径不能包含控制字符。")
            return None
        segments = decoded.split("/")
        for segment in segments:
            if segment in (".", ".."):
                self._error(403, "拒绝路径穿越", "路径不能包含 . 或 .. 段。")
                return None
            if segment.startswith("."):
                # 隐藏文件（.git/.env 等）不通过镜像暴露。
                self._error(404, "页面不存在", "不提供隐藏文件或目录。")
                return None
            if _DRIVE_RE.match(segment):
                self._error(403, "拒绝路径穿越", "路径不能包含盘符。")
                return None
        return decoded

    def _parse_query(self, raw_query: str, path: str = "") -> dict[str, str]:
        if not raw_query:
            return {}
        try:
            pairs = urllib.parse.parse_qs(
                raw_query, keep_blank_values=True, strict_parsing=False
            )
        except ValueError:
            return {}
        result: dict[str, str] = {}
        for key, values in pairs.items():
            # 年度下载的 year/format 必须唯一；空值交给 catalog 统一报错。
            if ((path.rstrip("/") == "/api/download" and key in ("year", "format", "layer"))
                    or (path.rstrip("/") == "/api/files" and key in ("year", "format", "layer"))) and len(values) > 1:
                result[key] = ""
            elif (path.rstrip("/") == "/api/native-features-meta"
                    and key in ("year", "level") and len(values) > 1):
                # 元数据范围查询的 year/level 必须唯一；重复值交给 native_features 统一报 400。
                result[key] = values
            else:
                # 其余路由保留重复参数取第一个值的约定。
                result[key] = values[0] if values else ""
        return result

    # ---- 响应工具 --------------------------------------------------------

    def _is_api_path(self, path: str) -> bool:
        return path.startswith(API_PREFIXES) or path == "/api"

    def _wants_json(self, path: str | None = None) -> bool:
        target = path if path is not None else getattr(self, "_ctamap_path", "")
        if self._is_api_path(target or ""):
            return True
        accept = (self.headers.get("Accept") or "").lower()
        return "application/json" in accept and "text/html" not in accept

    def _send_payload(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
        cache_control: str = "no-store",
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

    def send_error_json(
        self,
        status: int,
        title: str,
        detail: str = "",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        payload = {
            "error": title,
            "status": status,
            "requestId": getattr(self, "request_id", ""),
        }
        if detail:
            payload["detail"] = detail
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._ctamap_route = self._ctamap_route or "error"
        self._send_payload(
            status,
            data,
            "application/json; charset=utf-8",
            extra_headers=extra_headers,
        )

    def _error_json(self, status: int, title: str, detail: str = "") -> None:
        self.send_error_json(status, title, detail)

    def _error(
        self,
        status: int,
        title: str,
        detail: str = "",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        if self._wants_json():
            self.send_error_json(status, title, detail, extra_headers=extra_headers)
            return
        try:
            reason = HTTPStatus(status).phrase
        except ValueError:
            reason = "Error"
        request_path = getattr(self, "_ctamap_path", "") or ""
        request_id = getattr(self, "request_id", "")
        dist_state = "存在" if (self.server.dist_root / "index.html").is_file() else "缺失"
        legacy_state = "存在" if self.server.legacy_root.is_dir() else "缺失"
        module_state = ", ".join(
            f"{k}={v}" for k, v in self.server.modules.status().items()
        )
        page = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<title>{status} {html.escape(title)} · CTAmap 本地预览</title>
<style>
:root {{ color-scheme: light; --paper:#f6f3e9; --panel:#fffdf6; --ink:#263831; --muted:#61736a; --green:#315f4c; --green-dark:#244735; --line:#d8ded2; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--paper); color:var(--ink); font:15px/1.6 "Noto Sans SC","Microsoft YaHei",sans-serif; }}
main {{ width:min(760px, calc(100% - 32px)); margin:48px auto; padding:26px 28px; background:var(--panel); border:1px solid var(--line); border-radius:16px; }}
.kicker {{ color:var(--muted); font-size:12px; letter-spacing:.08em; }}
h1 {{ margin:.3rem 0 .6rem; color:var(--green-dark); font-size:clamp(1.4rem,4vw,2rem); }}
code {{ background:#edf2e9; padding:2px 6px; border-radius:5px; overflow-wrap:anywhere; }}
a {{ color:var(--green-dark); }}
ul {{ padding-left:1.2rem; }}
.meta {{ margin-top:18px; padding-top:14px; border-top:1px solid var(--line); color:var(--muted); font-size:12.5px; }}
</style>
</head>
<body>
<main>
<div class="kicker">CTAmap 本地预览 · {SERVICE_ID}</div>
<h1>{status} · {html.escape(title)}</h1>
<p>{html.escape(detail)}</p>
<p>请求路径：<code>{html.escape(request_path)}</code></p>
<ul>
<li>新站页面仅提供 <a href="/">/</a>、<a href="/atlas/">/atlas/</a>、<a href="/download/">/download/</a>、<a href="/edit/">/edit/</a>、<a href="/guide/">/guide/</a>、<a href="/review/">/review/</a>、<a href="/admin/">/admin/</a>、<a href="/compare/">/compare/</a>、<a href="/changes/">/changes/</a>、<a href="/clues/">/clues/</a>、<a href="/ai/">/ai/</a> 与 <code>/years/YYYY/</code>。</li>
<li>旧网址按原路径到 <code>legacy/</code> 镜像查找；未知路径不会回退到首页。</li>
<li>当前状态：dist={html.escape(dist_state)}，legacy={html.escape(legacy_state)}；modules: {html.escape(module_state)}</li>
</ul>
<p class="meta">HTTP {status} {html.escape(reason)} · 请求编号 {html.escape(request_id)} · {html.escape(_now_iso())}</p>
</main>
</body>
</html>
"""
        data = page.encode("utf-8")
        self._ctamap_route = self._ctamap_route or "error"
        page_headers = dict(extra_headers or {})
        page_headers.setdefault("X-Robots-Tag", "noindex, nofollow")
        self._send_payload(
            status,
            data,
            "text/html; charset=utf-8",
            extra_headers=page_headers,
        )

    def _not_found(self, path: str) -> None:
        if self._is_api_path(path):
            self._error_json(404, "接口不存在", f"没有模块处理 {path}")
            return
        if not self.server.legacy_root.is_dir():
            detail = (
                "没有找到 legacy/ 旧站镜像，因此旧网址无法提供。"
                "请确认 legacy/ 已由对应构建步骤生成；新站页面仍可从首页访问。"
            )
            self._error(404, "旧站镜像尚未就绪", detail)
        else:
            detail = (
                "legacy/ 镜像存在，但该路径下没有对应文件或 index.html。"
                "请核对旧网址是否包含原始 .html、尾斜线或中文路径。"
            )
            self._error(404, "页面不存在", detail)

    def _redirect(self, status: int, location: str) -> None:
        body = (
            f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            f'<meta name="robots" content="noindex,nofollow">'
            f"<title>{status} 重定向 · CTAmap</title></head><body>"
            f'<p>已重定向至 <a href="{html.escape(location, quote=True)}">'
            f"{html.escape(location)}</a></p></body></html>"
        ).encode("utf-8")
        self._ctamap_route = self._ctamap_route or "redirect"
        self._send_payload(
            status,
            body,
            "text/html; charset=utf-8",
            extra_headers={"Location": location},
        )

    def _method_not_allowed(self) -> None:
        self._error(
            405,
            "方法不允许",
            "仅支持 GET、HEAD、POST。",
            extra_headers={"Allow": "GET, HEAD, POST"},
        )

    # ---- 健康检查 --------------------------------------------------------

    def _health(self) -> None:
        payload = {
            "service": SERVICE_ID,
            "version": VERSION,
            "pid": os.getpid(),
            "port": self.server.server_port,
            "bind": f"{self.server.server_address[0]}:{self.server.server_port}",
            "siteRoot": str(self.server.site_root),
            "dist": {
                "path": str(self.server.dist_root),
                "exists": self.server.dist_root.is_dir(),
                "index": (self.server.dist_root / "index.html").is_file(),
            },
            "legacy": {
                "path": str(self.server.legacy_root),
                "exists": self.server.legacy_root.is_dir(),
            },
            "modules": self.server.modules.status(),
            "compatAliases": self.server.aliases.count(),
            "maxBodyBytes": self.server.max_body,
            "uptimeSeconds": round(time.monotonic() - self.server.started_monotonic, 1),
            "time": _now_iso(),
        }
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self._send_payload(200, data, "application/json; charset=utf-8")

    # ---- 文件解析与发送 --------------------------------------------------

    def _resolve_under(self, root: Path, rel: str) -> tuple[Path | None, str]:
        if not root.is_dir():
            return None, "missing-root"
        rel = rel.lstrip("/")
        if not rel:
            return None, "notfile"
        target = root.joinpath(*rel.split("/"))
        try:
            resolved = target.resolve(strict=True)
        except FileNotFoundError:
            return None, "missing"
        except (OSError, RuntimeError):
            return None, "missing"
        if not _within(root, resolved):
            return None, "forbidden"
        try:
            if not resolved.is_file():
                return None, "notfile"
        except OSError:
            return None, "missing"
        return resolved, "ok"

    def _serve_resolved(
        self,
        resolved: Path,
        extra_headers: dict[str, str] | None = None,
        route: str = "static",
        cache_control: str = "no-cache",
    ) -> None:
        try:
            stream = resolved.open("rb")
        except FileNotFoundError:
            self._error(404, "文件不存在", "请求的静态文件不存在。")
            return
        except PermissionError:
            self._error(403, "无法读取文件", "服务进程没有读取权限。")
            return
        except OSError:
            self._error(500, "文件读取失败", "无法打开请求的静态文件。")
            return

        try:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode):
                stream.close()
                self._error(404, "文件不存在", "请求目标不是普通文件。")
                return
            etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
            last_modified = formatdate(st.st_mtime, usegmt=True)
            if self._is_not_modified(etag, st.st_mtime):
                self._ctamap_status = 304
                self._ctamap_route = route
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Last-Modified", last_modified)
                self.send_header("Cache-Control", cache_control)
                if extra_headers:
                    for key, value in extra_headers.items():
                        self.send_header(key, value)
                self.end_headers()
                stream.close()
                return

            self._ctamap_route = route
            self.send_response(200)
            self.send_header("Content-Type", _guess_content_type(resolved))
            self.send_header("Content-Length", str(st.st_size))
            self.send_header("Last-Modified", last_modified)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache_control)
            if extra_headers:
                for key, value in extra_headers.items():
                    self.send_header(key, value)
            self.end_headers()
            if self.command == "HEAD":
                stream.close()
                return
            try:
                shutil.copyfileobj(stream, self.wfile, length=64 * 1024)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def _is_not_modified(self, etag: str, mtime: float) -> bool:
        inm = self.headers.get("If-None-Match")
        if inm is not None:
            candidates = [item.strip() for item in inm.split(",")]
            if "*" in candidates:
                return True
            normalized = etag[2:] if etag.startswith("W/") else etag
            for candidate in candidates:
                cand = candidate[2:] if candidate.startswith("W/") else candidate
                if cand == normalized:
                    return True
            return False
        ims = self.headers.get("If-Modified-Since")
        if ims:
            try:
                parsed = parsedate_to_datetime(ims)
            except (TypeError, ValueError, IndexError):
                return False
            if parsed is None:
                return False
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(mtime) <= int(parsed.timestamp()) + 1
        return False

    # ---- 新站路由 --------------------------------------------------------

    def _index_dir_location(self, path: str) -> str | None:
        """把 .../index.html 规范化为目录 URL（尾斜线），保留原始 query。"""
        if not path.lower().endswith("/index.html"):
            return None
        base = path[: -len("index.html")]
        if not base:
            base = "/"
        location = _quote_path_for_location(base)
        if getattr(self, "_ctamap_raw_query", ""):
            location += "?" + self._ctamap_raw_query
        return location

    def _rotate_to_index_dir(self, path: str) -> bool:
        location = self._index_dir_location(path)
        if location is None:
            return False
        self._redirect(308, location)
        return True

    def _new_page_name(self, path: str) -> str | None:
        if path in ("/", "/index.html", "/index.htm"):
            return ""
        stripped = path.rstrip("/")
        name = stripped[1:] if stripped.startswith("/") else stripped
        if name in NEW_PAGE_NAMES:
            return name
        if path.endswith("/index.html") or path.endswith("/index.htm"):
            base = stripped.rsplit("/", 1)[0]
            candidate = base[1:] if base.startswith("/") else base
            if candidate in NEW_PAGE_NAMES:
                return candidate
        return None

    def _route_alias(self, path: str) -> bool:
        alias = self.server.aliases.lookup(path)
        if alias is None:
            return False
        status, target = alias
        location = _quote_path_for_location(target)
        if getattr(self, "_ctamap_raw_query", ""):
            location += "?" + self._ctamap_raw_query
        self._redirect(status, location)
        return True

    def _route_new_page(self, path: str) -> bool:
        page = self._new_page_name(path)
        if page is None:
            return False
        dist = self.server.dist_root
        if not dist.is_dir():
            self._error(
                404,
                "新站尚未构建",
                f"未找到 {dist.name}/ 目录。请在站点根目录执行 npm run build 后再访问。",
            )
            return True
        if page == "":
            candidates = [dist / "index.html"]
        else:
            candidates = [
                dist / page / "index.html",
                dist / f"{page}.html",
                dist / "index.html",  # 已知新站路由才允许 SPA 兜底
            ]
        target: Path | None = None
        for candidate in candidates:
            resolved, why = self._resolve_under(dist, candidate.relative_to(dist).as_posix())
            if resolved is not None:
                target = resolved
                break
        if target is None:
            self._error(
                404,
                "新站页面不存在",
                f"dist/ 中未找到页面 {path} 的构建产物。",
            )
            return True
        if self._rotate_to_index_dir(path):
            return True
        private_page = page in PRIVATE_NEW_PAGE_NAMES
        extra_headers = {"X-CTAmap-Site": "next"}
        if private_page:
            extra_headers["X-Robots-Tag"] = "noindex, nofollow"
        self._serve_resolved(
            target,
            extra_headers=extra_headers,
            route=f"new:{page or 'home'}",
            cache_control="no-store" if private_page else "no-cache",
        )
        return True

    def _route_new_page_namespace(self, path: str) -> bool:
        """已知新站路由命名空间下的未知子路径不回落旧站，与 Worker 保持 404 一致。"""
        first = path.strip("/").split("/", 1)[0]
        if first not in NEW_PAGE_NAMES:
            return False
        self._error(404, "页面不存在", f"路径 {path} 不在站点公开范围内。")
        return True

    def _metadata_consumer_diff_error(self, year: int):
        cfg_present = "CTAMAP_METADATA_CONSUMER_CONFIG" in os.environ
        sha_present = "CTAMAP_METADATA_CONSUMER_CONFIG_SHA256" in os.environ
        if not cfg_present and not sha_present:
            return None
        cfg = os.environ.get("CTAMAP_METADATA_CONSUMER_CONFIG", "")
        cfg_sha = os.environ.get("CTAMAP_METADATA_CONSUMER_CONFIG_SHA256", "")
        if not cfg_present or not sha_present or not cfg.strip() or not cfg_sha.strip():
            return "metadata_consumer_config_incomplete"
        tools_dir = str(Path(__file__).resolve().parents[1] / "tools")
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        try:
            import native_metadata_consumer_pin as consumer_pin
            consumer_pin.verify_consumer_entry(
                "diffs", diff_root_override=str(self.server.dist_root), diff_year=year
            )
        except Exception as exc:
            return getattr(exc, "code", "metadata_consumer_pin_failed")
        return None

    def _route_special(self, path: str) -> bool:
        dist = self.server.dist_root

        # /relations/ 是公开父属关系命名空间：只从显式外置根提供，
        # 绝不读取 dist/legacy 中的同名文件，也不做 SPA 兜底或重定向。
        if path == "/relations" or path.startswith("/relations/"):
            self._route_relations(path)
            return True

        # /changes/ 是新站命名空间：事件文件与差异清单只从 dist/changes/
        # 逐请求提供，绝不进入 legacy 镜像，也不做 SPA 兜底或目录重定向。
        if path.startswith("/changes/"):
            if path == "/changes/index.json":
                return self._serve_dist_exact(
                    "changes/index.json", route="changes-index"
                )
            match = _CHANGES_DIFF_PATH_RE.match(path)
            if match:
                year = int(match.group(1))
                if CHANGES_DIFF_FIRST_YEAR <= year <= CHANGES_DIFF_LAST_YEAR:
                    pin_error = self._metadata_consumer_diff_error(year)
                    if pin_error is not None:
                        self._error(409, "元数据版本 pin 校验失败", f"changes/diffs/{year}.json: {pin_error}")
                        return True
                    return self._serve_dist_exact(
                        f"changes/diffs/{year}.json",
                        route=f"changes-diff:{year}",
                    )
            self._error(
                404,
                "文件不存在",
                f"dist/changes/ 中未提供 {path.lstrip('/')}。",
            )
            return True

        # /img/years/ 是新站年度图命名空间：只从 dist/ 提供对应年度页
        # 实际引用的公开年度图，绝不回退 legacy 镜像或提供陈旧同名图。
        if path == "/img/years" or path.startswith("/img/years/"):
            return self._route_annual_image(path)

        if path == "/sitemap-years.xml":
            return self._serve_dist_exact("sitemap-years.xml", route="sitemap-years")

        if path in ROOT_WHITELIST:
            name = path.lstrip("/")
            return self._serve_dist_exact(name, route="new-root-file")

        if path in ("/years", "/years/"):
            return self._serve_dist_exact("years/index.html", route="years-index")

        match = _YEAR_PATH_RE.match(path)
        if match:
            year = match.group(1)
            rest = match.group(2)
            if rest is None:
                # 无尾斜线：规范跳转到 /years/YYYY/，保持相对资源解析正确。
                location = f"/years/{year}/"
                if getattr(self, "_ctamap_raw_query", ""):
                    location += "?" + self._ctamap_raw_query
                self._redirect(308, location)
                return True
            rest = rest or ""
            if rest in ("", "index.html", "index.htm"):
                rel = f"years/{year}/index.html"
            else:
                if rest.endswith("/"):
                    self._not_found(path)
                    return True
                # 允许年度页同目录的静态资源（仍严格限制在 dist 内）。
                rel = f"years/{year}/{rest}"
            resolved, why = self._resolve_under(dist, rel)
            if resolved is not None:
                if self._rotate_to_index_dir(path):
                    return True
                self._serve_resolved(
                    resolved,
                    extra_headers={
                        "X-CTAmap-Site": "next",
                        "X-CTAmap-Year": year,
                    },
                    route=f"year:{year}",
                )
                return True
            self._error(
                404,
                "年度页面不存在",
                f"未找到 dist/years/{year}/index.html；请确认年度页构建步骤已执行。",
            )
            return True

        return False

    def _relations_store(self):
        """Resolve explicit root + required version pin; fail closed on any config error."""
        explicit_root = getattr(self.server, "relations_root", None)
        explicit_version = getattr(self.server, "relations_source_version", None)
        explicit_index_sha = getattr(self.server, "relations_index_sha256", None)
        try:
            config = relations_reader.resolve_config(
                self.server.site_root,
                root=explicit_root,
                source_version=explicit_version,
                index_sha256=explicit_index_sha,
            )
            if config is None:
                return None
        except relations_reader.RelationsDataError:
            return None
        key = (str(config.root), config.source_version, config.index_sha256 or "")
        if getattr(self.server, "relations_store_key", None) != key:
            self.server.relations_store = relations_reader.RelationStore(
                config.root,
                expected_version=config.source_version,
                expected_index_sha256=config.index_sha256,
            )
            self.server.relations_store_key = key
        return self.server.relations_store

    def _route_relations(self, path: str) -> None:
        rel = path[len("/relations/"):] if path.startswith("/relations/") else ""
        if not rel or rel.endswith("/") or rel.startswith("/"):
            self._error(404, "关系文件不存在", "公开父属关系文件不存在。")
            return
        store = self._relations_store()
        if store is None:
            # 未配置或数据根缺失时正常降级为 404，绝不回退 legacy/dist，也不暴露路径。
            self._error(404, "关系数据暂不可用", "未配置或未找到公开父属关系数据根。")
            return
        try:
            if rel == "index.json":
                store.load_index()
                resolved = store.index_path()
                route = "relations-index"
            else:
                match = _RELATIONS_SHARD_RE.match(rel)
                if not match:
                    self._error(404, "关系文件不存在", "公开父属关系文件不存在。")
                    return
                year = int(match.group(1))
                province = match.group(2)
                resolved, _doc = store.load_shard(year, province)
                route = f"relations:{year}/{province}"
        except relations_reader.RelationsDataError:
            self._error(404, "关系文件不存在", "公开父属关系文件不存在或未通过版本校验。")
            return
        self._serve_resolved(
            resolved,
            extra_headers={"X-CTAmap-Site": "next"},
            route=route,
        )

    def _serve_dist_exact(self, rel: str, route: str = "new-static") -> bool:
        dist = self.server.dist_root
        resolved, why = self._resolve_under(dist, rel)
        if resolved is None:
            if why == "missing-root":
                self._error(
                    404,
                    "新站尚未构建",
                    "未找到 dist/ 目录。请先执行 npm run build。",
                )
            else:
                self._error(404, "文件不存在", f"dist/ 中未找到 {rel}。")
            return True
        self._serve_resolved(
            resolved,
            extra_headers={"X-CTAmap-Site": "next"},
            route=route,
        )
        return True

    def _route_annual_image(self, path: str) -> bool:
        match = _ANNUAL_IMAGE_PATH_RE.fullmatch(path)
        if match is None:
            self._error(404, "年度图件不存在", "未提供该年度图件。")
            return True
        year = int(match.group(1))
        if not (ANNUAL_IMAGE_FIRST_YEAR <= year <= ANNUAL_IMAGE_LAST_YEAR):
            self._error(404, "年度图件不存在", "年度图件年份不在公开范围内。")
            return True
        dist = self.server.dist_root
        page, _why = self._resolve_under(dist, f"years/{year}/index.html")
        if page is None:
            self._error(404, "年度图件不存在", "对应年度页不存在，不提供该图件。")
            return True
        try:
            page_text = page.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            self._error(404, "年度图件不存在", "对应年度页无法读取。")
            return True
        parser = _AnnualImageReferences()
        try:
            parser.feed(page_text)
            parser.close()
        except Exception:  # noqa: BLE001
            self._error(404, "年度图件不存在", "对应年度页无法解析。")
            return True
        if path not in parser.refs:
            self._error(404, "年度图件不存在", "该文件未被对应年度页引用。")
            return True
        rel = path.lstrip("/")
        resolved, why = self._resolve_under(dist, rel)
        if resolved is None:
            if why == "forbidden":
                self._error(403, "拒绝访问", "年度图件路径解析到 dist/ 之外。")
            else:
                self._error(404, "年度图件不存在", "dist/ 中未找到该年度图件。")
            return True
        pin = PINNED_ANNUAL_IMAGES.get(rel)
        if pin is not None:
            try:
                raw = resolved.read_bytes()
            except OSError:
                self._error(404, "年度图件不存在", "年度图件无法读取。")
                return True
            if (
                len(raw) != pin["bytes"]
                or hashlib.sha256(raw).hexdigest() != pin["sha256"]
            ):
                self._error(
                    404,
                    "年度图件不存在",
                    "年度图件未通过固定字节与 SHA-256 校验。",
                )
                return True
        self._serve_resolved(
            resolved,
            extra_headers={"X-CTAmap-Site": "next"},
            route=f"annual-image:{year}",
        )
        return True

    def _request_hostname(self) -> str:
        """返回已校验的回环主机名（不含端口）；legacy_comments 只接受两种写法。"""
        host = _host_from_header(self.headers.get("Host") or "")
        if not host:
            return ""
        host = host.strip().lower()
        if host in ("127.0.0.1", "localhost"):
            return host
        return ""

    def _route_assets(self, path: str) -> bool:
        if not path.startswith("/assets/"):
            return False
        rel = path[len("/assets/") :]
        if not rel or rel.endswith("/"):
            self._error(404, "资源不存在", "缺少资源文件名。")
            return True
        dist = self.server.dist_root
        legacy = self.server.legacy_root
        first_segment = rel.split("/", 1)[0].lower()
        prefer_legacy = (
            first_segment in LEGACY_ASSET_DIRS or self._legacy_referer_context()
        )
        order = (
            [("legacy", legacy, "assets/" + rel), ("dist", dist, "assets/" + rel)]
            if prefer_legacy
            else [("dist", dist, "assets/" + rel), ("legacy", legacy, "assets/" + rel)]
        )
        forbidden = False
        for label, root, target_rel in order:
            resolved, why = self._resolve_under(root, target_rel)
            if resolved is not None:
                extra = {
                    "X-CTAmap-Asset-Root": label,
                }
                if label == "legacy":
                    extra["X-CTAmap-Legacy"] = "1"
                else:
                    extra["X-CTAmap-Site"] = "next"
                self._serve_resolved(resolved, extra_headers=extra, route=f"assets:{label}")
                return True
            if why == "forbidden":
                forbidden = True
        if forbidden:
            self._error(403, "拒绝访问", "资源路径解析到站点根目录之外。")
        else:
            self._error(
                404,
                "静态资源不存在",
                "dist/assets/ 与 legacy/assets/ 中均未找到该文件。",
            )
        return True

    def _legacy_referer_context(self) -> bool:
        referer = self.headers.get("Referer")
        if not referer:
            return False
        try:
            parts = urllib.parse.urlsplit(referer)
        except ValueError:
            return False
        if not _is_loopback_hostname(parts.hostname):
            return False
        raw = parts.path or "/"
        try:
            ref_path = urllib.parse.unquote(raw, encoding="utf-8", errors="strict")
        except UnicodeDecodeError:
            return False
        if ref_path in ("/", "/index.html") or self._new_page_name(ref_path) is not None:
            return False
        if ref_path.startswith(("/assets/", "/years/", "/sitemap")):
            return False
        return True

    # ---- 旧站镜像 --------------------------------------------------------

    def _route_legacy(self, path: str) -> bool:
        legacy = self.server.legacy_root
        if not legacy.is_dir():
            return False
        rel = path.lstrip("/")
        if not rel or rel.strip("/") == "":
            return False
        query_suffix = (
            "?" + self._ctamap_raw_query if getattr(self, "_ctamap_raw_query", "") else ""
        )

        if path.endswith("/"):
            for index_name in ("index.html", "index.htm"):
                resolved, why = self._resolve_under(legacy, rel + index_name)
                if resolved is not None:
                    self._serve_legacy(resolved)
                    return True
            self._error(
                404,
                "旧站目录没有首页",
                f"legacy/{rel} 目录下没有 index.html；不提供目录列表。",
            )
            return True

        resolved, why = self._resolve_under(legacy, rel)
        if resolved is not None:
            # 仅当对应的 index.html 真实存在时，才把 .../index.html 规范到目录 URL。
            if self._rotate_to_index_dir(path):
                return True
            self._serve_legacy(resolved)
            return True
        if why == "forbidden":
            self._error(403, "拒绝访问", "路径解析到 legacy/ 镜像之外。")
            return True
        if why == "notfile":
            # 目录缺少尾斜线：保持旧路径身份，仅做规范化尾斜线跳转。
            location = _quote_path_for_location(path) + "/" + query_suffix
            self._redirect(308, location)
            return True
        return False

    def _serve_legacy(self, resolved: Path) -> None:
        if resolved.suffix.lower() in (".html", ".htm"):
            self._serve_legacy_html(resolved)
            return
        self._serve_resolved(
            resolved,
            extra_headers={"X-CTAmap-Legacy": "1"},
            route="legacy",
        )

    @staticmethod
    def _looks_like_vuepress(raw: bytes) -> bool:
        sample = raw[:262144].lower()
        return b"vuepress" in sample or b"data-server-rendered" in sample

    def _serve_legacy_html(self, resolved: Path) -> None:
        """legacy 文章 HTML：调用 tools/legacy_comments.py，重算 Content-Length。"""
        try:
            st = resolved.stat()
            if st.st_size > 32 * 1024 * 1024:
                # 超大 HTML 不做内存重写，回退普通文件发送。
                self._serve_resolved(
                    resolved,
                    extra_headers={"X-CTAmap-Legacy": "1"},
                    route="legacy",
                )
                return
            raw = resolved.read_bytes()
        except OSError:
            self._serve_resolved(
                resolved,
                extra_headers={"X-CTAmap-Legacy": "1"},
                route="legacy",
            )
            return

        path = self._ctamap_path or "/"
        hostname = self._request_hostname()
        rewritten, protection_headers = self.server.legacy_comments.apply(
            raw, path, hostname
        )

        # 旧 VuePress 入口页（/en/、/blog/ 等）虽非文章页，但可 SPA 跳到文章并
        # 触发旧评论脚本；统一补 CSP 防止误写生产评论。非 VuePress 页面不受影响。
        has_csp = any(key.lower() == "content-security-policy" for key in protection_headers)
        has_cache_control = any(key.lower() == "cache-control" for key in protection_headers)
        if not has_csp and self._looks_like_vuepress(raw):
            protection_headers["Content-Security-Policy"] = (
                "connect-src 'self'; form-action 'self'"
            )
            if not has_cache_control:
                protection_headers["Cache-Control"] = "no-store"

        if not protection_headers:
            # 非文章页（或保护模块判定不适用）：保持原始字节与常规缓存头。
            if rewritten == raw:
                self._serve_resolved(
                    resolved,
                    extra_headers={"X-CTAmap-Legacy": "1"},
                    route="legacy",
                )
            else:
                # 模块仅改写未声明响应头时，仍按重写后的字节发送。
                self._ctamap_route = "legacy-html"
                self.send_response(200)
                self.send_header("Content-Type", _guess_content_type(resolved))
                self.send_header("Content-Length", str(len(rewritten)))
                self.send_header("Last-Modified", formatdate(st.st_mtime, usegmt=True))
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-CTAmap-Legacy", "1")
                self.end_headers()
                if self.command != "HEAD" and rewritten:
                    try:
                        self.wfile.write(rewritten)
                    except (BrokenPipeError, ConnectionResetError):
                        self.close_connection = True
            return

        # 文章页保护响应：逐请求重写、禁止缓存、重算 Content-Length。
        self._ctamap_route = "legacy-html"
        self.send_response(200)
        self.send_header("Content-Type", _guess_content_type(resolved))
        self.send_header("Content-Length", str(len(rewritten)))
        self.send_header("Last-Modified", formatdate(st.st_mtime, usegmt=True))
        for key, value in protection_headers.items():
            self.send_header(key, value)
        self.send_header("X-CTAmap-Legacy", "1")
        self.end_headers()
        if self.command != "HEAD" and rewritten:
            try:
                self.wfile.write(rewritten)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True


# ---------------------------------------------------------------------------
# 服务器
# ---------------------------------------------------------------------------


class PreviewServer(ThreadingHTTPServer):
    # Windows 上 SO_REUSEADDR 会允许抢占已有监听端口，必须关闭以防覆盖已有进程。
    allow_reuse_address = False
    allow_reuse_port = False
    daemon_threads = True
    block_on_close = False
    request_queue_size = 64

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        site_root: Path,
        dist_root: Path,
        legacy_root: Path,
        modules: ModuleRegistry,
        log: LogSink,
        max_body: int,
        relations_root: Path | None = None,
        relations_source_version: str | None = None,
        relations_index_sha256: str | None = None,
    ):
        self.site_root = site_root
        self.dist_root = dist_root
        self.legacy_root = legacy_root
        self.modules = modules
        self.log = log
        self.max_body = int(max_body)
        self.relations_root = relations_root
        self.relations_source_version = relations_source_version
        self.relations_index_sha256 = relations_index_sha256
        self.relations_store = None
        self.relations_store_key = None
        self.legacy_comments = LegacyCommentsAdapter(site_root / "tools", log)
        self.aliases = RouteAliasTable(
            site_root / "compat" / "legacy-route-map.json", log
        )
        self.started_monotonic = time.monotonic()
        super().__init__(server_address, PreviewHandler)


def _probe_service(port: int) -> tuple[str, dict | None]:
    """探测本机端口：free / ours / foreign。不会终止或干扰已有进程。"""
    try:
        with socket.create_connection((LOOPBACK_HOST, port), timeout=PROBE_TIMEOUT) as sock:
            sock.settimeout(PROBE_TIMEOUT)
            request = (
                f"GET /__ctamap/health HTTP/1.1\r\n"
                f"Host: {LOOPBACK_HOST}:{port}\r\n"
                f"Connection: close\r\n"
                f"Accept: application/json\r\n\r\n"
            ).encode("ascii")
            sock.sendall(request)
            chunks = []
            total = 0
            while total < 65536:
                try:
                    chunk = sock.recv(8192)
                except socket.timeout:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
    except OSError:
        return "free", None

    raw = b"".join(chunks)
    try:
        header, _, body = raw.partition(b"\r\n\r\n")
        status_line = header.split(b"\r\n", 1)[0].decode("ascii", "replace")
        if " 200 " not in status_line + " ":
            return "foreign", None
        payload = json.loads(body.decode("utf-8", "replace"))
        if isinstance(payload, dict) and payload.get("service") == SERVICE_ID:
            return "ours", payload
    except (ValueError, UnicodeDecodeError):
        pass
    return "foreign", None


def _format_module_status(status: dict[str, str]) -> str:
    return ", ".join(f"{name}={state}" for name, state in status.items())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="CTAmap 本地预览主机（只绑定 127.0.0.1，不发布公网）"
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"监听端口（默认 {DEFAULT_PORT}；开发数据服务常用 8911）",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=SITE_ROOT_DEFAULT,
        help="站点根目录（包含 dist/、legacy/、server/；默认 server/ 的上级）",
    )
    parser.add_argument("--dist", type=Path, default=None, help="新站构建目录（默认 <root>/dist）")
    parser.add_argument(
        "--legacy", type=Path, default=None, help="旧站镜像目录（默认 <root>/legacy）"
    )
    parser.add_argument(
        "--relations-root",
        type=Path,
        default=None,
        help="公开父属关系显式数据根（含 index.json 与 by-year/；未配置时 /relations/ 404）",
    )
    parser.add_argument(
        "--relations-source-version-id",
        default=None,
        help="配置 relations-root 时必填：公开父属关系 index sourceVersionId（64 位十六进制）",
    )
    parser.add_argument(
        "--relations-index-sha256",
        default=None,
        help="可选：公开父属关系 index.json 的精确 SHA-256 pin（64 位十六进制）",
    )
    parser.add_argument(
        "--server-dir",
        type=Path,
        default=SERVER_DIR_DEFAULT,
        help="同级 Python 模块目录（默认本文件所在 server/）",
    )
    parser.add_argument("--log-file", type=Path, default=None, help="追加写入日志文件")
    parser.add_argument("--quiet", action="store_true", help="不在终端输出访问日志")
    parser.add_argument(
        "--check",
        action="store_true",
        help="仅探测端口：退出码 0=空闲，10=本服务已在运行，20=被其他程序占用",
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="server/*.py 修改后自动重载模块（默认仅延迟加载缺失模块）",
    )
    parser.add_argument(
        "--no-modules", action="store_true", help="不加载只读模块 catalog/search/topology/native_features"
    )
    parser.add_argument(
        "--max-body",
        type=int,
        default=DEFAULT_MAX_BODY,
        help=f"请求体上限字节数（默认 {DEFAULT_MAX_BODY}）",
    )
    return parser


def _resolve_paths(args: argparse.Namespace) -> tuple[Path, Path, Path, Path, Path | None]:
    site_root = args.root.expanduser().resolve()
    dist_root = (args.dist.expanduser().resolve() if args.dist else site_root / "dist")
    legacy_root = (
        args.legacy.expanduser().resolve() if args.legacy else site_root / "legacy"
    )
    server_dir = args.server_dir.expanduser().resolve()
    log_path = args.log_file
    if log_path is not None:
        log_path = log_path.expanduser()
        if not log_path.is_absolute():
            log_path = (site_root / log_path).resolve()
    return site_root, dist_root, legacy_root, server_dir, log_path


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not (1 <= args.port <= 65535):
        parser.error("--port 必须在 1..65535 之间")
    if args.max_body < 0:
        parser.error("--max-body 不能为负数")

    state, health = _probe_service(args.port)
    if args.check:
        if state == "free":
            print(f"free: 127.0.0.1:{args.port}")
            return 0
        if state == "ours":
            pid = health.get("pid") if health else "?"
            print(f"running: {SERVICE_ID} pid={pid} at http://127.0.0.1:{args.port}/")
            return 10
        print(f"occupied: 127.0.0.1:{args.port} 被其他进程占用")
        return 20

    if state == "ours":
        pid = health.get("pid") if health else "?"
        print(
            f"CTAmap 本地预览已在 http://127.0.0.1:{args.port}/ 运行（pid={pid}），"
            "未启动重复进程。"
        )
        return 0
    if state == "foreign":
        print(
            f"错误：127.0.0.1:{args.port} 已被其他进程占用；为避免覆盖已有进程，"
            "本服务不启动。请更换端口或先自行停止占用者。",
            file=sys.stderr,
        )
        return 2

    site_root, dist_root, legacy_root, server_dir, log_path = _resolve_paths(args)
    if not site_root.is_dir():
        print(f"错误：站点根目录不存在：{site_root}", file=sys.stderr)
        return 2

    log = LogSink(log_path, quiet=args.quiet)
    modules = ModuleRegistry(
        server_dir,
        log,
        reload_enabled=args.reload,
        disabled=args.no_modules,
    )
    modules.refresh()

    try:
        server = PreviewServer(
            (LOOPBACK_HOST, args.port),
            site_root=site_root,
            dist_root=dist_root,
            legacy_root=legacy_root,
            modules=modules,
            log=log,
            max_body=args.max_body,
            relations_root=args.relations_root,
            relations_source_version=args.relations_source_version_id,
            relations_index_sha256=args.relations_index_sha256,
        )
    except OSError as exc:
        state, health = _probe_service(args.port)
        if state == "ours":
            pid = health.get("pid") if health else "?"
            log.write(
                f"[{_now_iso()}] 端口 {args.port} 上本服务已运行（pid={pid}），未覆盖。"
            )
            log.close()
            print(
                f"CTAmap 本地预览已在 http://127.0.0.1:{args.port}/ 运行（pid={pid}），"
                "未启动重复进程。"
            )
            return 0
        reason = exc.strerror or str(exc)
        log.write(
            f"[{_now_iso()}] 无法绑定 {LOOPBACK_HOST}:{args.port}: "
            f"{errno.errorcode.get(exc.errno, exc.errno)} {reason}"
        )
        log.close()
        print(
            f"错误：无法绑定 127.0.0.1:{args.port}（{reason}）；"
            "不会终止或覆盖已有进程。",
            file=sys.stderr,
        )
        return 2

    dist_state = (
        "present" if (dist_root / "index.html").is_file() else "MISSING (dist/index.html)"
    )
    legacy_state = "present" if legacy_root.is_dir() else "MISSING (legacy/)"
    lines = [
        f"[{_now_iso()}] {SERVICE_ID} {VERSION} 已启动",
        f"  地址     http://{LOOPBACK_HOST}:{args.port}/",
        f"  站点根   {site_root}",
        f"  dist     {dist_root} [{dist_state}]",
        f"  legacy   {legacy_root} [{legacy_state}]",
        f"  模块     {_format_module_status(modules.status())}",
        f"  静态资源逐请求读取（ETag/no-cache），改动无需重启；"
        f"server/*.py 改动请重启或使用 --reload。",
        f"  健康检查 http://{LOOPBACK_HOST}:{args.port}/__ctamap/health",
    ]
    for line in lines:
        log.write(line)
    if log_path is not None and not args.quiet:
        print(f"  日志     {log_path}")

    try:
        server.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        log.write(f"[{_now_iso()}] 收到中断，正在停止 127.0.0.1:{args.port}")
    finally:
        try:
            server.server_close()
        except OSError:
            pass
        log.write(f"[{_now_iso()}] 已停止 127.0.0.1:{args.port}")
        log.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
