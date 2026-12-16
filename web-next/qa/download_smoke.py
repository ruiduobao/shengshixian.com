#!/usr/bin/env python3
"""Streaming download acceptance for the local GPKG API.

Checks years 1949, 1995 and 2026 one at a time against /api/download:
SHA-256 (expected delivery vs received), SQLite quick_check, province/prefecture/
county row counts, MIME type and Content-Disposition. Uses the project's
configured paths via local_paths.get_path and never modifies source files or
the repo. When CTAMAP_ISLAND_DIR points at a verified overlay directory, years
with approved manifests deliver parent/corrected/T{year}_NLD.gpkg,
but outward fields, headers and filenames must not expose any island or
revision identifier.

Run: python -B qa/download_smoke.py [--api-base http://127.0.0.1:8912]
Exit 0 on success, 1 on acceptance failure, 2 on setup error.
Writes no reports and removes only its own temporary files/process.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from local_paths import get_path  # noqa: E402

YEARS = (1949, 1995, 2026)
LEVELS = ("province", "prefecture", "county")
EXPECTED_MIME = "application/geopackage+sqlite3"
EXTERNAL_IDENTIFIER_KEYS = ("revision", "neilingding")
EXTERNAL_IDENTIFIER_VALUES = ("neilingding", "revision", "\u5185\u4f36\u4ed4", "\u4f36\u4ed4",
                              "\u5f52\u5c5e\u4fee\u6b63", "\u5c9b\u5c7f\u4fee\u6b63")
CHUNK = 256 * 1024
DEFAULT_API = "http://127.0.0.1:8912"


def _optional_path(name: str) -> Path | None:
    try:
        return get_path(name)
    except (RuntimeError, OSError, ValueError):
        return None


def _external_identifier_hits(value, path=""):
    hits = []
    if isinstance(value, dict):
        for key, item in value.items():
            key_text = str(key)
            if any(token in key_text.lower() for token in EXTERNAL_IDENTIFIER_KEYS):
                hits.append(f"{path}.{key_text}" if path else key_text)
            hits.extend(_external_identifier_hits(item, f"{path}.{key_text}" if path else key_text))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            hits.extend(_external_identifier_hits(item, f"{path}[{index}]"))
    elif isinstance(value, str):
        if any(token in value.lower() for token in EXTERNAL_IDENTIFIER_VALUES):
            hits.append(f"{path}={value[:80]!r}")
    return hits


def _island_overlay(year: int, source: Path, version: str, island_dir: Path | None, catalog: Path):
    """Return the verified overlay for this year, or None when not configured."""
    if island_dir is None:
        return None
    manifest = Path(island_dir) / f"{year}.json"
    if not manifest.is_file():
        return None
    corrected = Path(island_dir).parent / "corrected" / f"T{year}_NLD.gpkg"
    if not corrected.is_file():
        raise FileNotFoundError(f"island corrected GPKG missing: {corrected.name}")
    server_dir = str(PROJECT_ROOT / "server")
    if server_dir not in sys.path:
        sys.path.insert(0, server_dir)
    import island_overlay

    overlay = island_overlay.load_overlay(
        Path(island_dir), year, catalog, source, corrected, version
    )
    if overlay is None:
        raise AssertionError("island overlay manifest present but not loaded")
    return overlay


def _sqlite_ro(path: Path) -> sqlite3.Connection:
    resolved = path.resolve(strict=True)
    if Path(str(resolved) + "-wal").exists():
        raise RuntimeError(f"WAL exists for {path.name}; refusing immutable open")
    return sqlite3.connect(resolved.as_uri() + "?mode=ro&immutable=1", uri=True)


def _qident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _inspect_gpkg(path: Path, year: int) -> dict:
    con = _sqlite_ro(path)
    try:
        con.execute("PRAGMA query_only=ON")
        quick = [row[0] for row in con.execute("PRAGMA quick_check")]
        if quick != ["ok"]:
            raise AssertionError(f"quick_check={quick!r}")
        tables = {
            row[0]
            for row in con.execute(
                "SELECT table_name FROM gpkg_contents WHERE data_type='features'"
            )
        }
        counts = {}
        for level in LEVELS:
            table = f"T{year}_{level}"
            if table not in tables:
                raise AssertionError(f"missing layer {table}")
            counts[level] = con.execute(
                f"SELECT count(*) FROM {_qident(table)}"
            ).fetchone()[0]
        return {"quick_check": "ok", "counts": counts}
    finally:
        con.close()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def _source_for(year: int, r1_dir: Path, r2_dir: Path) -> tuple[Path, str]:
    if 1995 <= year <= 1999:
        candidate = r2_dir / f"T{year}_R2.gpkg"
        if candidate.is_file():
            return candidate, "R2"
    candidate = r1_dir / f"T{year}.gpkg"
    if candidate.is_file():
        return candidate, "R1"
    raise FileNotFoundError(f"no GPKG configured for {year}")


def _temp_parent(r1_dir: Path, r2_dir: Path) -> Path:
    """Pick the temp directory on the same drive as the configured data."""
    for base in (r1_dir, r2_dir):
        candidate = Path(base.resolve().anchor) / "Temp"
        if candidate.is_dir() and os.access(candidate, os.W_OK):
            return candidate
    return Path(tempfile.gettempdir())


def _get_json(url: str, timeout: float = 2.0) -> dict:
    with urlopen(Request(url, headers={"Accept": "application/json"}), timeout=timeout) as resp:
        if resp.status != 200:
            raise ValueError(f"status={resp.status}")
        return json.load(resp)


def _wait_ready(api_base: str, timeout: float) -> dict | None:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            payload = _get_json(api_base.rstrip("/") + "/api/files", timeout=2.0)
            if isinstance(payload.get("files"), list):
                return payload
            last = "unexpected /api/files payload"
        except (OSError, URLError, HTTPError, ValueError) as exc:
            last = str(exc)
        time.sleep(0.4)
    _ = last
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_temp_server(temp_root: Path) -> tuple[subprocess.Popen, str]:
    serve_py = PROJECT_ROOT / "server" / "serve.py"
    if not serve_py.is_file():
        raise RuntimeError("missing server/serve.py")
    port = _free_port()
    env = os.environ.copy()
    env["CTAMAP_PROPOSALS_DB"] = str(temp_root / "proposals.test.sqlite")
    env["CTAMAP_REVIEW_SECRET_FILE"] = str(temp_root / "review_secret.txt")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    env.pop("CTAMAP_REVIEW_PASSWORD", None)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(serve_py),
            "--root",
            str(PROJECT_ROOT),
            "--port",
            str(port),
            "--quiet",
        ],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    api_base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"temp server exited early (code={proc.returncode})")
        try:
            payload = _get_json(api_base + "/api/files", timeout=1.5)
            if isinstance(payload.get("files"), list):
                return proc, api_base
        except (OSError, URLError, HTTPError, ValueError):
            pass
        time.sleep(0.2)
    _stop_proc(proc)
    raise RuntimeError("temp server did not become ready")


def _stop_proc(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def _expected_filename(year: int, version: str) -> str:
    return f"CTAmap_{year}_{version}.gpkg"


def _check_headers(headers, year: int, version: str) -> tuple[str, str]:
    content_type = headers.get("Content-Type", "")
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime != EXPECTED_MIME:
        raise AssertionError(f"MIME={content_type!r}")
    if headers.get("X-CTAmap-Version") != version:
        raise AssertionError(
            f"X-CTAmap-Version={headers.get('X-CTAmap-Version')!r}, expected={version!r}"
        )
    if headers.get("X-CTAmap-Revision") is not None:
        raise AssertionError(
            f"X-CTAmap-Revision must be absent, got {headers.get('X-CTAmap-Revision')!r}"
        )
    header_hits = []
    for name, value in headers.items():
        text = f"{name}: {value}"
        if _external_identifier_hits(text):
            header_hits.append(text)
    if header_hits:
        raise AssertionError(f"download headers expose forbidden identifiers: {header_hits[:5]}")
    disposition = headers.get("Content-Disposition", "")
    msg = Message()
    msg["content-disposition"] = disposition
    expected_name = _expected_filename(year, version)
    if msg.get_content_disposition() != "attachment" or msg.get_filename() != expected_name:
        raise AssertionError(
            f"Content-Disposition={disposition!r}, expected attachment; "
            f'filename="{expected_name}"'
        )
    return mime, disposition


def _download(year: int, api_base: str, dest: Path):
    url = f"{api_base.rstrip('/')}/api/download?year={year}"
    with urlopen(Request(url), timeout=180) as resp:
        if resp.status != 200:
            raise AssertionError(f"HTTP status={resp.status}")
        headers = resp.headers
        received = 0
        with dest.open("wb") as handle:
            while True:
                block = resp.read(CHUNK)
                if not block:
                    break
                handle.write(block)
                received += len(block)
    return headers, received


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-base", default=DEFAULT_API)
    parser.add_argument("--wait", type=float, default=4.0, help="seconds to wait for the default service")
    args = parser.parse_args(argv)

    try:
        catalog = get_path("CTAMAP_CATALOG")
        r1_dir = get_path("CTAMAP_R1_GPKG_DIR")
        r2_dir = get_path("CTAMAP_R2_GPKG_DIR")
        island_dir = _optional_path("CTAMAP_ISLAND_DIR")
        if island_dir is not None and not island_dir.is_dir():
            island_dir = None
        temp_root = Path(
            tempfile.mkdtemp(prefix="ctamap_dl_smoke_", dir=str(_temp_parent(r1_dir, r2_dir)))
        )
    except (RuntimeError, OSError) as exc:
        print(f"SETUP_FAIL {exc}")
        return 2

    proc: subprocess.Popen | None = None
    failures = 0
    lines: list[str] = []
    try:
        api_base = args.api_base.rstrip("/")
        manifest = _wait_ready(api_base, args.wait)
        if manifest is None:
            proc, api_base = _start_temp_server(temp_root)
            manifest = _wait_ready(api_base, 5.0)
            if manifest is None:
                raise RuntimeError("spawned service did not expose /api/files")

        manifest_hits = _external_identifier_hits(manifest)
        listed = {item.get("year"): item for item in manifest["files"] if isinstance(item, dict)}
        for year in YEARS:
            dest = temp_root / f"received_{year}.gpkg"
            try:
                source, version = _source_for(year, r1_dir, r2_dir)
                overlay = _island_overlay(year, source, version, island_dir, catalog)
                delivery = overlay.corrected_path if overlay is not None else source
                if manifest_hits:
                    raise AssertionError(f"/api/files exposes forbidden identifiers: {manifest_hits[:5]}")
                delivery_size = delivery.stat().st_size
                item = listed.get(year)
                if not item or item.get("version") != version:
                    raise AssertionError(f"/api/files mismatch for {year}: {item!r}")
                item_hits = _external_identifier_hits(item)
                if item_hits:
                    raise AssertionError(f"/api/files item exposes forbidden identifiers: {item_hits[:5]}")
                if item.get("bytes") != delivery_size:
                    raise AssertionError(
                        f"/api/files bytes={item.get('bytes')}, delivery={delivery_size}"
                    )
                headers, received = _download(year, api_base, dest)
                mime, disposition = _check_headers(headers, year, version)
                content_length = headers.get("Content-Length")
                if received != delivery_size:
                    raise AssertionError(f"received bytes={received}, delivery={delivery_size}")
                if content_length != str(delivery_size):
                    raise AssertionError(
                        f"Content-Length={content_length!r}, delivery={delivery_size}"
                    )
                received_sha = _sha256(dest)
                if overlay is not None:
                    delivery_sha = _sha256(delivery)
                    if delivery_sha != received_sha:
                        raise AssertionError(
                            f"sha256 mismatch corrected={delivery_sha} received={received_sha}"
                        )
                else:
                    source_sha = _sha256(source)
                    if source_sha != received_sha:
                        raise AssertionError(
                            f"sha256 mismatch source={source_sha} received={received_sha}"
                        )
                source_info = _inspect_gpkg(source, year)
                received_info = _inspect_gpkg(dest, year)
                if received_info["quick_check"] != "ok" or received_info["counts"] != source_info["counts"]:
                    raise AssertionError(
                        f"sqlite check mismatch source={source_info} received={received_info}"
                    )
                counts = received_info["counts"]
                expected_name = _expected_filename(year, version)
                disp_ok = "attachment" in disposition and f'filename="{expected_name}"' in disposition
                if not disp_ok:
                    raise AssertionError(f"Content-Disposition={disposition!r}")
                lines.append(
                    f"{year} PASS {version} bytes={received} sha256={received_sha} "
                    f"quick_check=ok province={counts['province']} "
                    f"prefecture={counts['prefecture']} county={counts['county']} "
                    f"mime={mime} disposition={disposition}"
                )
            except Exception as exc:  # noqa: BLE001 - report every year, keep 3 lines max
                failures += 1
                lines.append(f"{year} FAIL {type(exc).__name__}: {exc}")
            finally:
                try:
                    dest.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
    finally:
        _stop_proc(proc)
        shutil.rmtree(temp_root, ignore_errors=True)

    for line in lines:
        print(line)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
