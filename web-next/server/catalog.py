"""CTAmap 本地年度数据 API（仅本机回环、只读、标准库）。

提供的路由（全部为 GET，未命中路径返回 False 交给后续处理器）：
  /api/years
  /api/catalog?year=YYYY
  /api/features?year=YYYY&level=province|prefecture|county&province=六位代码|all
  /api/download?year=YYYY
  /api/files

数据源（只读，不复制全库、不改源件；路径由项目根 local_paths.get_path 解析，
优先环境变量，其次本机 runtime/paths.json）：
  - 目录：CTAMAP_CATALOG
  - R1 GPKG 目录：CTAMAP_R1_GPKG_DIR（T{year}.gpkg）
  - R2 GPKG 目录：CTAMAP_R2_GPKG_DIR（1995-1999 优先 T{year}_R2.gpkg）
  - 分级参考目录：CTAMAP_GRADED_DIR

错误响应统一为 {"error": "中文说明"}；不发送任何跨域响应头。
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
from contextlib import closing
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import local_paths  # noqa: E402

# 本机路径配置（环境变量优先，其次 runtime/paths.json；缺失时给出明确报错）。
CATALOG_PATH = str(local_paths.get_path("CTAMAP_CATALOG"))
R1_GPKG_DIR = local_paths.get_path("CTAMAP_R1_GPKG_DIR")
R2_GPKG_DIR = local_paths.get_path("CTAMAP_R2_GPKG_DIR")
GRADED_DIR = local_paths.get_path("CTAMAP_GRADED_DIR")

FIRST_YEAR = 1949
LAST_YEAR = 2026
YEARS = tuple(range(FIRST_YEAR, LAST_YEAR + 1))
R2_YEARS = frozenset(range(1995, 2000))
LEVELS = ("province", "prefecture", "county")
PROPERTY_FIELDS = (
    "featureId",
    "code",
    "name",
    "level",
    "provinceCode",
    "provinceName",
    "year",
    "kind",
)

_YEAR_RE = re.compile(r"^[0-9]{4}$")
_PROVINCE_RE = re.compile(r"^[0-9]{6}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})

# 仅缓存归一化后的年份目录（manifest 约 1MB，归一化后只保留必要字段），
# 几何与要素始终按需从 SQLite 读取，避免整库载入内存。
_CATALOG_LOCK = threading.Lock()
_CATALOG_CACHE = {"key": None, "value": None}
_OVERLAY_LOCK = threading.Lock()
_OVERLAY_CACHE = {}


def _q(query, name):
    """从单值 query 字典取值；兼容 parse_qs 产生的单元素列表。"""
    if not isinstance(query, dict):
        return None
    value = query.get(name)
    if isinstance(value, (list, tuple)):
        return value[0] if len(value) == 1 and isinstance(value[0], str) else None
    return value if isinstance(value, str) else None


def _parse_year(query):
    raw = _q(query, "year")
    if raw is None or not _YEAR_RE.match(raw):
        return None
    year = int(raw)
    if FIRST_YEAR <= year <= LAST_YEAR:
        return year
    return None


def _is_local(handler):
    try:
        host = handler.client_address[0]
    except (AttributeError, IndexError, TypeError):
        return False
    if not isinstance(host, str):
        return False
    if host in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _send_json(handler, status, payload):
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    try:
        handler.wfile.write(data)
    except (BrokenPipeError, ConnectionResetError):
        pass


def _connect_ro():
    uri = Path(os.path.abspath(CATALOG_PATH)).resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=10)


def _catalog_index():
    """返回 {year: {sourceYear, inherited, levels}}，带按文件指纹的进程内缓存。"""
    path = os.path.abspath(CATALOG_PATH)
    stat = os.stat(path)
    key = (path, stat.st_mtime_ns, stat.st_size)
    with _CATALOG_LOCK:
        if _CATALOG_CACHE["key"] == key:
            return _CATALOG_CACHE["value"]

    with closing(_connect_ro()) as connection:
        row = connection.execute("SELECT body FROM manifest ORDER BY rowid LIMIT 1").fetchone()
    if row is None:
        raise sqlite3.DatabaseError("manifest 缺失")
    raw = json.loads(row[0])

    index = {}
    for entry in raw.get("years", []) or []:
        if not isinstance(entry, dict):
            continue
        year = entry.get("year")
        if not isinstance(year, int) or not FIRST_YEAR <= year <= LAST_YEAR:
            continue
        raw_levels = entry.get("levels") or {}
        levels = {}
        for level in LEVELS:
            items = []
            for item in raw_levels.get(level, []) or []:
                if not isinstance(item, dict):
                    continue
                items.append(
                    {
                        "code": item.get("code"),
                        "name": item.get("name"),
                        "count": item.get("count"),
                        "bbox": item.get("bbox"),
                    }
                )
            levels[level] = items
        index[year] = {
            "sourceYear": entry.get("sourceYear", year),
            "inherited": bool(entry.get("inherited", False)),
            "levels": levels,
        }

    with _CATALOG_LOCK:
        _CATALOG_CACHE["key"] = key
        _CATALOG_CACHE["value"] = index
    return index


def _resolve_gpkg(year):
    """返回 (Path, version) 或 (None, None)。1995-1999 优先 R2，否则 R1。"""
    if year in R2_YEARS:
        candidate = R2_GPKG_DIR / f"T{year}_R2.gpkg"
        if candidate.is_file():
            return candidate, "R2"
    candidate = R1_GPKG_DIR / f"T{year}.gpkg"
    if candidate.is_file():
        return candidate, "R1"
    return None, None


def _file_token(path):
    """轻量指纹：仅 stat，不重复读取哈希大文件。"""
    if path is None:
        return None
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    return (str(Path(path).resolve()), stat.st_mtime_ns, stat.st_size)


def _overlay_fingerprint(
    overlay_dir,
    manifest_bytes,
    year,
    catalog_path,
    source_path,
    source_version,
    corrected_path,
    island_overlay,
):
    """清单/回执/大文件 stat 变化都会触发重新校验；清单本身很小，按内容哈希。"""
    receipt_tokens = []
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        manifest = None
    if isinstance(manifest, dict) and isinstance(manifest.get("receipts"), list):
        for item in manifest["receipts"]:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                continue
            relative = Path(item["path"])
            if relative.is_absolute():
                continue
            receipt = overlay_dir / relative
            receipt_tokens.append((item["path"], _file_token(receipt)))
    return (
        id(island_overlay),
        str(Path(overlay_dir).resolve()),
        year,
        hashlib.sha256(manifest_bytes).hexdigest(),
        _file_token(catalog_path),
        _file_token(source_path),
        source_version,
        str(Path(corrected_path).resolve()),
        _file_token(corrected_path),
        tuple(receipt_tokens),
    )


def _load_island_overlay(year, source_path, source_version):
    """仅在配置有效且存在该年清单时加载可选修正，并缓存已校验结果。"""
    try:
        overlay_dir = local_paths.get_path("CTAMAP_ISLAND_DIR")
    except (RuntimeError, OSError, ValueError):
        return None
    if not overlay_dir.is_dir() or source_path is None:
        return None
    manifest_path = overlay_dir / f"{year}.json"
    try:
        manifest_bytes = manifest_path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeError(f"无法读取岛屿修正清单 {manifest_path}：{exc}") from exc
    try:
        import island_overlay
    except ImportError as exc:
        raise RuntimeError("已配置岛屿修正但模块不可用") from exc

    corrected_path = overlay_dir.parent / "corrected" / f"T{year}_NLD.gpkg"
    fingerprint = _overlay_fingerprint(
        overlay_dir,
        manifest_bytes,
        year,
        Path(CATALOG_PATH),
        source_path,
        source_version,
        corrected_path,
        island_overlay,
    )
    key = (str(overlay_dir.resolve()), year)
    with _OVERLAY_LOCK:
        cached = _OVERLAY_CACHE.get(key)
        if cached is not None and cached["fingerprint"] == fingerprint:
            if cached["error"] is not None:
                raise RuntimeError(cached["error"])
            return cached["overlay"]

    try:
        overlay = island_overlay.load_overlay(
            overlay_dir,
            year,
            Path(CATALOG_PATH),
            source_path,
            corrected_path,
            source_version,
        )
    except (ValueError, OSError, sqlite3.Error, RuntimeError) as exc:
        message = f"岛屿修正校验失败：{exc}"
        with _OVERLAY_LOCK:
            _OVERLAY_CACHE[key] = {
                "fingerprint": fingerprint,
                "overlay": None,
                "error": message,
            }
        raise

    with _OVERLAY_LOCK:
        _OVERLAY_CACHE[key] = {
            "fingerprint": fingerprint,
            "overlay": overlay,
            "error": None,
        }
    return overlay


def _delivery(year):
    path, version = _resolve_gpkg(year)
    overlay = _load_island_overlay(year, path, version)
    if overlay is not None:
        import island_overlay
        path, version = island_overlay.resolve_download(overlay, year, path, version)
    return path, version, overlay


def _feature_from_row(props_json, geom_json):
    props = json.loads(props_json)
    out = {field: props.get(field) for field in PROPERTY_FIELDS}
    geometry = json.loads(geom_json) if geom_json else None
    return {"type": "Feature", "properties": out, "geometry": geometry}


def _handle_years(handler):
    _send_json(handler, 200, {"years": list(YEARS)})


def _handle_catalog(handler, query):
    year = _parse_year(query)
    if year is None:
        _send_json(handler, 400, {"error": "year 必须是 1949 至 2026 的四位年份"})
        return
    try:
        index = _catalog_index()
    except (OSError, ValueError, sqlite3.Error):
        _send_json(handler, 503, {"error": "目录暂不可用"})
        return
    entry = index.get(year)
    if entry is None:
        _send_json(handler, 404, {"error": "未找到该年份的目录"})
        return
    try:
        path, version = _resolve_gpkg(year)
        overlay = _load_island_overlay(year, path, version)
        result = json.loads(json.dumps({"year": year, **entry}, ensure_ascii=False))
        if overlay is not None:
            import island_overlay
            result = island_overlay.apply_catalog(overlay, year, result)
            result["revision"] = "neilingding-island"
    except (OSError, ValueError, sqlite3.Error, RuntimeError):
        _send_json(handler, 503, {"error": "岛屿修正数据暂不可用"})
        return
    _send_json(handler, 200, result)


def _handle_features(handler, query):
    year = _parse_year(query)
    if year is None:
        _send_json(handler, 400, {"error": "year 必须是 1949 至 2026 的四位年份"})
        return
    level = _q(query, "level")
    if level not in LEVELS:
        _send_json(handler, 400, {"error": "level 必须是 province、prefecture 或 county"})
        return
    province = _q(query, "province")
    if province is None or province == "":
        _send_json(handler, 400, {"error": "缺少 province 参数"})
        return
    if province == "all":
        if level != "province":
            _send_json(handler, 400, {"error": "仅省级层支持 province=all"})
            return
    elif not _PROVINCE_RE.match(province):
        _send_json(handler, 400, {"error": "province 必须是六位省级代码，或省级层的 all"})
        return

    base_sql = (
        "SELECT f.feature_id, f.properties, g.body "
        "FROM feature f LEFT JOIN geometry g ON g.geometry_id = f.geometry_id "
        "WHERE f.year = ? AND f.level = ?"
    )
    if province == "all":
        sql = base_sql + " ORDER BY f.province, f.fid"
        params = (year, level)
    else:
        sql = base_sql + " AND f.province = ? ORDER BY f.fid"
        params = (year, level, province)

    features = []
    try:
        with closing(_connect_ro()) as connection:
            for _feature_id, props_json, geom_json in connection.execute(sql, params):
                features.append(_feature_from_row(props_json, geom_json))
        path, version = _resolve_gpkg(year)
        overlay = _load_island_overlay(year, path, version)
        if overlay is not None:
            import island_overlay
            features = island_overlay.apply_features(overlay, year, level, province, features)
    except (OSError, ValueError, sqlite3.Error, RuntimeError):
        _send_json(handler, 503, {"error": "目录暂不可用"})
        return
    _send_json(handler, 200, {"type": "FeatureCollection", "features": features})


def _handle_download(handler, query):
    year = _parse_year(query)
    if year is None:
        _send_json(handler, 400, {"error": "year 必须是 1949 至 2026 的四位年份"})
        return
    try:
        path, version, overlay = _delivery(year)
    except (OSError, ValueError, sqlite3.Error, RuntimeError):
        _send_json(handler, 503, {"error": "岛屿修正数据暂不可用"})
        return
    if path is None:
        _send_json(handler, 404, {"error": f"未找到 {year} 年的 GPKG 文件"})
        return
    try:
        size = path.stat().st_size
        handle = path.open("rb")
    except OSError:
        _send_json(handler, 503, {"error": "GPKG 文件暂不可读"})
        return
    with handle:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/geopackage+sqlite3")
        handler.send_header("Content-Length", str(size))
        suffix = "_neilingding-island" if overlay is not None else ""
        handler.send_header(
            "Content-Disposition",
            f'attachment; filename="CTAmap_{year}_{version}{suffix}.gpkg"',
        )
        handler.send_header("X-CTAmap-Version", version)
        if overlay is not None:
            handler.send_header("X-CTAmap-Revision", "neilingding-island")
        handler.send_header("X-CTAmap-Year", str(year))
        handler.send_header("X-CTAmap-Layers", "province,prefecture,county")
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        try:
            shutil.copyfileobj(handle, handler.wfile, 256 * 1024)
        except (BrokenPipeError, ConnectionResetError):
            pass


def _handle_files(handler):
    files = []
    for year in YEARS:
        try:
            path, version, overlay = _delivery(year)
            if path is None:
                continue
            size = path.stat().st_size
        except (OSError, ValueError, sqlite3.Error, RuntimeError):
            _send_json(handler, 503, {"error": "下载文件或岛屿修正数据暂不可用"})
            return
        item = {
            "year": year,
            "bytes": size,
            "version": version,
            "url": f"/api/download?year={year}",
        }
        if overlay is not None:
            item["revision"] = "neilingding-island"
        files.append(item)
    _send_json(handler, 200, {"files": files})


_ROUTES = {
    "/api/years": _handle_years,
    "/api/catalog": _handle_catalog,
    "/api/features": _handle_features,
    "/api/download": _handle_download,
    "/api/files": _handle_files,
}


def handle(handler, path, query):
    """处理 catalog 所属路由；未命中返回 False，不发送任何响应。"""
    if not isinstance(path, str):
        return False
    route = path.rstrip("/") if path != "/" else path
    route_handler = _ROUTES.get(route)
    if route_handler is None:
        return False
    if not _is_local(handler):
        _send_json(handler, 403, {"error": "仅允许本机回环访问"})
        return True
    if getattr(handler, "command", "GET") != "GET":
        _send_json(handler, 405, {"error": "仅支持 GET 请求"})
        return True
    if route in ("/api/catalog", "/api/features", "/api/download"):
        route_handler(handler, query if isinstance(query, dict) else {})
    else:
        route_handler(handler)
    return True


def lookup_feature(year, level, province, feature_id):
    """按真实省级代码查找单条要素，返回 GeoJSON Feature 或 None。

    province 为六位省级码（如 110000）。省级层 province=all 返回的要素
    也应使用其 properties.provinceCode 作为此处 province 参数。
    """
    if isinstance(year, str) and _YEAR_RE.match(year):
        year = int(year)
    if not isinstance(year, int) or isinstance(year, bool):
        return None
    if not FIRST_YEAR <= year <= LAST_YEAR:
        return None
    if level not in LEVELS:
        return None
    if not isinstance(province, str) or not _PROVINCE_RE.match(province):
        return None
    if not isinstance(feature_id, str) or not feature_id:
        return None
    try:
        with closing(_connect_ro()) as connection:
            row = connection.execute(
                "SELECT f.properties, g.body "
                "FROM feature f LEFT JOIN geometry g ON g.geometry_id = f.geometry_id "
                "WHERE f.year = ? AND f.level = ? AND f.province = ? AND f.feature_id = ?",
                (year, level, province, feature_id),
            ).fetchone()
    except (OSError, ValueError, sqlite3.Error):
        return None
    try:
        features = [] if row is None else [_feature_from_row(row[0], row[1])]
        path, version = _resolve_gpkg(year)
        overlay = _load_island_overlay(year, path, version)
        if overlay is not None:
            import island_overlay
            # 修正模块可能校验整个分片；传入与 features 接口相同的完整集合。
            with closing(_connect_ro()) as connection:
                rows = connection.execute(
                    "SELECT f.properties, g.body FROM feature f LEFT JOIN geometry g "
                    "ON g.geometry_id = f.geometry_id WHERE f.year = ? AND f.level = ? "
                    "AND f.province = ? ORDER BY f.fid", (year, level, province))
                features = [_feature_from_row(props, geom) for props, geom in rows]
            features = island_overlay.apply_features(overlay, year, level, province, features)
        return next((f for f in features if f.get("properties", {}).get("featureId") == feature_id
                     and f.get("properties", {}).get("provinceCode") == province), None)
    except (OSError, ValueError, TypeError, sqlite3.Error, RuntimeError):
        return None
