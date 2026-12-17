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

import datetime
import functools
import hashlib
import importlib.metadata
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import uuid
import zipfile
import zlib
from contextlib import closing, contextmanager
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
    if getattr(handler, "command", "GET") != "HEAD":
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
    if province != "all" and not _PROVINCE_RE.match(province):
        _send_json(handler, 400, {"error": "province 必须是六位省级代码，或 all"})
        return

    try:
        scope_province = 'all' if (level == 'province' or province == 'all') else province
        features = load_features(year, level, scope_province)
        import topology
        if scope_province == 'all' and level != 'province':
            # Nationwide views combine each province's own verified edit overlay.
            groups = {}
            for feature in features:
                code = feature['properties'].get('provinceCode') or ''
                groups.setdefault(code, []).append(feature)
            combined = []
            for code, group in groups.items():
                if _PROVINCE_RE.match(str(code)):
                    combined.extend(topology.overlay_features(year, level, code, group, include_version=False, validate_base=False))
                else:
                    combined.extend(group)
            features = combined
        else:
            features = topology.overlay_features(year, level, scope_province, features, include_version=False)
        if level == 'province' and province != 'all':
            features = [feature for feature in features if feature['properties']['provinceCode'] == province]
    except (OSError, ValueError, sqlite3.Error, RuntimeError):
        _send_json(handler, 503, {"error": "目录暂不可用"})
        return
    _send_json(handler, 200, {"type": "FeatureCollection", "features": features})


def load_features(year, level, province):
    """从只读目录和已验证的岛屿修正加载同一范围的底图。"""
    if province == "all" and level != "province":
        # Nationwide browsing uses the compact catalog geometry plus the verified
        # island overlay; detailed per-province edit layers are loaded on demand
        # when a single province is selected.
        with closing(_connect_ro()) as connection:
            rows = connection.execute(
                "SELECT f.properties, g.body FROM feature f LEFT JOIN geometry g "
                "ON g.geometry_id = f.geometry_id WHERE f.year = ? AND f.level = ? "
                "ORDER BY f.province, f.fid", (year, level)).fetchall()
        features = [_feature_from_row(props, geom) for props, geom in rows]
        path, version = _resolve_gpkg(year)
        overlay = _load_island_overlay(year, path, version)
        if overlay is not None:
            import island_overlay
            features = island_overlay.apply_features(overlay, year, level, '440000', features)
        return features
    sql = ("SELECT f.properties, g.body FROM feature f LEFT JOIN geometry g "
           "ON g.geometry_id = f.geometry_id WHERE f.year = ? AND f.level = ?")
    params = [year, level]
    if province != "all":
        sql += " AND f.province = ?"
        params.append(province)
    sql += " ORDER BY f.province, f.fid"
    with closing(_connect_ro()) as connection:
        features = [_feature_from_row(props, geom) for props, geom in connection.execute(sql, params)]
    path, version = _resolve_gpkg(year)
    overlay = _load_island_overlay(year, path, version)
    if overlay is not None:
        import island_overlay
        features = island_overlay.apply_features(overlay, year, level, province, features)
    edit_path = _PROJECT_ROOT / 'runtime' / 'edit-layers' / str(year) / 'features' / level / (province + '.json')
    if not edit_path.is_file():
        return features
    with edit_path.open('r', encoding='utf-8') as stream:
        layer = json.load(stream, parse_constant=lambda value: (_ for _ in ()).throw(ValueError('非有限数值')))
    if not isinstance(layer, dict) or layer.get('type') != 'FeatureCollection' or not isinstance(layer.get('features'), list):
        raise ValueError('编辑底图格式无效')
    original = {f['properties']['featureId']: f for f in features}
    if len(original) != len(features):
        raise ValueError('原始要素标识重复')
    geometries = {}
    for feature in layer['features']:
        if not isinstance(feature, dict) or feature.get('type') != 'Feature' or not isinstance(feature.get('properties'), dict):
            raise ValueError('编辑底图要素无效')
        props = feature['properties']
        fid = props.get('featureId')
        if not isinstance(fid, str) or fid in geometries or fid not in original or set(props) != set(PROPERTY_FIELDS):
            raise ValueError('编辑底图标识或字段不匹配')
        if props != original[fid]['properties'] or props.get('year') != year or props.get('level') != level:
            raise ValueError('编辑底图属性不匹配')
        geometry = feature.get('geometry')
        if not isinstance(geometry, dict) or geometry.get('type') not in ('Polygon', 'MultiPolygon') or not isinstance(geometry.get('coordinates'), list):
            raise ValueError('编辑底图几何无效')
        geometries[fid] = geometry
    if set(geometries) != set(original):
        raise ValueError('编辑底图要素集合不匹配')
    result = [{'type': 'Feature', 'properties': f['properties'],
               'geometry': geometries[f['properties']['featureId']]} for f in features]
    if overlay is not None and province == '440000' and level in ('prefecture', 'county'):
        result = _validate_edit_islands(result, level)
    return result


def _validate_edit_islands(features, level):
    """保留编辑底图大陆边界，仅迁移内伶仃岛并验证内外岛归属。"""
    import island_overlay
    source_code, target_code = island_overlay._CODES[level]
    by_code = {}
    for feature in features:
        code = feature['properties']['code']
        if code in (source_code, target_code):
            if code in by_code:
                raise ValueError('岛屿归属要素不唯一')
            by_code[code] = feature
    if set(by_code) != {source_code, target_code}:
        raise ValueError('岛屿归属要素缺失')
    polygons = {f['properties']['featureId']: island_overlay._polygons(f['geometry']) for f in features}

    def matches(point):
        return [(f, index) for f in features
                for index, poly in enumerate(polygons[f['properties']['featureId']])
                if island_overlay._contains(poly, point)]

    inner = matches([113.80, 22.412])
    if len(inner) != 1 or inner[0][0]['properties']['code'] not in (source_code, target_code):
        raise ValueError('内伶仃岛点位归属无效')
    if inner[0][0]['properties']['code'] == source_code:
        source = by_code[source_code]
        target = by_code[target_code]
        source_polys = polygons[source['properties']['featureId']]
        target_polys = polygons[target['properties']['featureId']]
        island = source_polys.pop(inner[0][1])
        bbox = island_overlay._bbox(island)
        if not (113.75 <= bbox[0] <= bbox[2] <= 113.85 and 22.38 <= bbox[1] <= bbox[3] <= 22.45):
            raise ValueError('内伶仃岛几何范围无效')
        target_polys.append(island)
        source['geometry'] = island_overlay._make_geometry(source_polys)
        target['geometry'] = island_overlay._make_geometry(target_polys)
    for point, expected in (([113.80, 22.412], target_code), ([114.03, 22.10], source_code)):
        found = matches(point)
        if len(found) != 1 or found[0][0]['properties']['code'] != expected:
            raise ValueError('岛屿点位归属校验失败')
    return features


_ARCHIVE_ROOT = _PROJECT_ROOT / "runtime" / "annual-downloads"
_CONVERTER_PATH = _PROJECT_ROOT / "tools" / "annual_formats.py"
_ARCHIVE_LOCK = threading.Lock()
_VALID_ARCHIVES = {}
_DOWNLOAD_FORMATS = frozenset(("gpkg", "shp", "kml", "geojson"))


@contextmanager
def _archive_process_lock():
    """Serialize archive creation across server processes as well as threads."""
    _ARCHIVE_ROOT.mkdir(parents=True, exist_ok=True)
    with _ARCHIVE_LOCK, (_ARCHIVE_ROOT / ".lock").open("a+b") as lock_file:
        if os.name == "nt":
            import msvcrt
            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            # LK_LOCK has a short fixed retry limit; wait until the builder finishes.
            import time
            while True:
                try:
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.1)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)


def _build_annual_archive(source, year, fmt, target):
    # Isolate the builder's temporary-file environment from other server threads.
    env = os.environ.copy()
    for name in ("TMP", "TEMP", "TMPDIR"):
        env[name] = str(_ARCHIVE_ROOT.resolve())
    code = (
        "import sys; from pathlib import Path; "
        "sys.pycache_prefix = sys.argv[5] + '.pycache'; "
        "sys.path.insert(0, sys.argv[1]); "
        "from tools.annual_formats import build_archive; "
        "build_archive(Path(sys.argv[2]), int(sys.argv[3]), sys.argv[4], Path(sys.argv[5]))"
    )
    subprocess.run(
        [sys.executable, "-B", "-c", code, str(_PROJECT_ROOT), str(source.resolve()),
         str(year), fmt, str(target.resolve())],
        cwd=str(_ARCHIVE_ROOT.resolve()), env=env, check=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )


def _converter_fingerprint():
    """Hash converter contents so replacements invalidate all derived archives."""
    return hashlib.sha256(_CONVERTER_PATH.read_bytes()).hexdigest()


def _archive_key(source, year, fmt, converter=None):
    fingerprint = _file_token(source)
    if fingerprint is None:
        raise OSError("年度源文件不可读")
    converter = converter or _converter_fingerprint()
    return hashlib.sha256(repr((fingerprint, converter, year, fmt)).encode("utf-8")).hexdigest()


@functools.lru_cache(maxsize=1)
def _converter_environment():
    versions = []
    for package in ("geopandas", "pyogrio", "shapely", "pyproj", "numpy", "pandas"):
        try:
            versions.append(importlib.metadata.version(package))
        except importlib.metadata.PackageNotFoundError:
            versions.append(None)
    return (sys.version, sys.platform, _file_token(sys.executable),
            zlib.ZLIB_RUNTIME_VERSION, tuple(versions))


def _size_index_key(source, year, fmt):
    # DBF 写入日期和地理库、压缩库版本可能影响生成的字节。
    context = (_converter_environment(), datetime.date.today().isoformat() if fmt == "shp" else None)
    return hashlib.sha256(repr((_archive_key(source, year, fmt), context)).encode("utf-8")).hexdigest()


def _valid_cached_archive(archive):
    token = _file_token(archive)
    if token is None:
        return False
    if _VALID_ARCHIVES.get(str(archive)) == token:
        return True
    try:
        with zipfile.ZipFile(archive) as zipped:
            valid = zipped.testzip() is None
        if valid and _file_token(archive) == token:
            _VALID_ARCHIVES[str(archive)] = token
            return True
    except (OSError, zipfile.BadZipFile, RuntimeError, EOFError):
        pass
    return False


def _known_archive_size(source, year, fmt):
    """只返回当前输入的缓存或逐项实测值；不会启动转换。"""
    key = _archive_key(source, year, fmt)
    archive = _ARCHIVE_ROOT / (key + ".zip")
    if _valid_cached_archive(archive):
        return archive.stat().st_size
    if archive.exists():
        return None
    index = _ARCHIVE_ROOT / "size-index" / (_size_index_key(source, year, fmt) + ".json")
    try:
        record = json.loads(index.read_text(encoding="utf-8"))
        size = record["size"]
        if type(size) is int and size > 0:
            return size
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _files_archive_size(source, year, fmt):
    """文件列表使用实测索引，或仅检查 ZIP 目录；不记录完整校验结果。"""
    index = _ARCHIVE_ROOT / "size-index" / (_size_index_key(source, year, fmt) + ".json")
    size = None
    try:
        record = json.loads(index.read_text(encoding="utf-8"))
        if type(record["size"]) is int and record["size"] > 0:
            size = record["size"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    archive = _ARCHIVE_ROOT / (_archive_key(source, year, fmt) + ".zip")
    token = _file_token(archive)
    if token is None:
        return size
    if size is not None and size == token[2]:
        return size
    try:
        with zipfile.ZipFile(archive) as zipped:
            zipped.infolist()
        if _file_token(archive) == token:
            return token[2]
    except (OSError, zipfile.BadZipFile, RuntimeError, EOFError):
        pass
    return None


def _index_one(source, year, fmt):
    """离线生成一个真实 ZIP 的大小，仅移除本次专属工作目录。"""
    import tempfile
    root = _ARCHIVE_ROOT / "size-work"
    root.mkdir(parents=True, exist_ok=True)
    key = _size_index_key(source, year, fmt)
    source_token = _file_token(source)
    converter = _converter_fingerprint()
    with tempfile.TemporaryDirectory(prefix="index-", dir=root) as work:
        target = Path(work) / "archive.zip"
        _build_annual_archive(Path(source), year, fmt, target)
        if _file_token(source) != source_token or _converter_fingerprint() != converter:
            raise OSError("年度源文件或转换器在构建期间发生变化")
        if _size_index_key(source, year, fmt) != key or not zipfile.is_zipfile(target):
            raise OSError("转换环境发生变化或 ZIP 无效")
        size = target.stat().st_size
        index_dir = _ARCHIVE_ROOT / "size-index"
        index_dir.mkdir(parents=True, exist_ok=True)
        # 独占临时文件确保并发进程不会互相覆盖半成品。
        temporary = Path(work) / "record.json"
        temporary.write_text(json.dumps({"size": size}), encoding="utf-8")
        os.replace(temporary, index_dir / (key + ".json"))
    return size


@contextmanager
def _index_process_lock():
    """离线工具同时只运行一个；下载请求不等待这个锁。"""
    directory = _ARCHIVE_ROOT / "size-work"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a+b") as lock_file:
        if os.name == "nt":
            import msvcrt
            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            try:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("另一个大小索引任务正在运行") from exc
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("另一个大小索引任务正在运行") from exc
            try:
                yield
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)


def _index_next():
    """每次处理一项，KML 优先且年份从新到旧。"""
    with _index_process_lock():
        return _index_next_locked()


def _index_next_locked():
    for fmt in ("kml", "shp", "geojson"):
        for year in reversed(YEARS):
            source, _version, _overlay = _delivery(year)
            if source is None or _known_archive_size(source, year, fmt) is not None:
                continue
            size = _index_one(source, year, fmt)
            return year, fmt, size
    return None


def _annual_archive(source, year, fmt):
    source = Path(source)
    with _archive_process_lock():
        fingerprint = _file_token(source)
        if fingerprint is None:
            raise OSError("年度源文件不可读")
        converter = _converter_fingerprint()
        key = hashlib.sha256(repr((fingerprint, converter, year, fmt)).encode("utf-8")).hexdigest()
        archive = _ARCHIVE_ROOT / f"{key}.zip"
        if _valid_cached_archive(archive):
            return archive
        if archive.exists():
            raise OSError("年度下载缓存校验失败")
        expected_size = _known_archive_size(source, year, fmt)
        # The builder receives a unique target on the same volume as the cache.
        target = _ARCHIVE_ROOT / f"{key}.{uuid.uuid4().hex}.tmp.zip"
        _build_annual_archive(source, year, fmt, target)
        if _file_token(source) != fingerprint:
            raise OSError("年度源文件在构建期间发生变化")
        if _converter_fingerprint() != converter:
            raise OSError("年度转换器在构建期间发生变化")
        if not zipfile.is_zipfile(target):
            raise ValueError("年度下载构建结果不是 ZIP 文件")
        os.replace(target, archive)
        if expected_size is not None and archive.stat().st_size != expected_size:
            # 缓存优先于旧索引；本次拒绝响应，重试即可取得实际大小。
            raise OSError("重新生成的下载大小与索引不一致，请重试")
        return archive


def _handle_download(handler, query):
    year = _parse_year(query)
    if year is None:
        _send_json(handler, 400, {"error": "year 必须是 1949 至 2026 的四位年份"})
        return
    fmt = "gpkg" if "format" not in query else _q(query, "format")
    if fmt not in _DOWNLOAD_FORMATS:
        _send_json(handler, 400, {"error": "format 必须是 gpkg、shp、kml 或 geojson"})
        return
    try:
        path, version, _overlay = _delivery(year)
    except (OSError, ValueError, sqlite3.Error, RuntimeError):
        _send_json(handler, 503, {"error": "岛屿修正数据暂不可用"})
        return
    if path is None:
        _send_json(handler, 404, {"error": f"未找到 {year} 年的 GPKG 文件"})
        return
    if fmt == "gpkg":
        try:
            handle = path.open("rb")
            size = os.fstat(handle.fileno()).st_size
        except OSError:
            _send_json(handler, 503, {"error": "GPKG 文件暂不可读"})
            return
        content_type = "application/geopackage+sqlite3"
        filename = f"CTAmap_{year}_{version}.gpkg"
    else:
        try:
            archive = _annual_archive(path, year, fmt)
            handle = archive.open("rb")
            size = os.fstat(handle.fileno()).st_size
        except Exception:
            _send_json(handler, 503, {"error": "年度下载文件暂不可用"})
            return
        content_type = "application/zip"
        filename = f"CTAmap_{year}_{fmt.upper()}.zip"
    with handle:
        handler.send_response(200)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(size))
        handler.send_header(
            "Content-Disposition",
            f'attachment; filename="{filename}"',
        )
        handler.send_header("X-CTAmap-Version", version)
        handler.send_header("X-CTAmap-Year", str(year))
        handler.send_header("X-CTAmap-Layers", "province,prefecture,county")
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        if getattr(handler, "command", "GET") != "HEAD":
            try:
                shutil.copyfileobj(handle, handler.wfile, 256 * 1024)
            except (BrokenPipeError, ConnectionResetError):
                pass


def _handle_files(handler):
    files = []
    for year in YEARS:
        try:
            path, version, _overlay = _delivery(year)
            if path is None:
                continue
            size = path.stat().st_size
            formats = {}
            for fmt in ("kml", "shp", "geojson"):
                known = _files_archive_size(path, year, fmt)
                if known is not None:
                    formats[fmt] = {"size": known}
        except (OSError, ValueError, sqlite3.Error, RuntimeError):
            _send_json(handler, 503, {"error": "下载文件或岛屿修正数据暂不可用"})
            return
        item = {
            "year": year,
            "bytes": size,
            "version": version,
            "url": f"/api/download?year={year}",
            "formats": formats,
        }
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
    method = getattr(handler, "command", "GET")
    if method != "GET" and not (route == "/api/download" and method == "HEAD"):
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
        import topology
        scope_province = 'all' if level == 'province' else province
        features = load_features(year, level, scope_province)
        features = topology.overlay_features(year, level, scope_province, features, include_version=False)
        return next((f for f in features if f.get('properties', {}).get('featureId') == feature_id
                     and f.get('properties', {}).get('provinceCode') == province), None)
    except (OSError, ValueError, TypeError, sqlite3.Error, RuntimeError):
        return None


if __name__ == "__main__":
    if sys.argv[1:] != ["--index-next"]:
        print("用法: python -B server/catalog.py --index-next", file=sys.stderr)
        raise SystemExit(2)
    try:
        result = _index_next()
        print(json.dumps({"year": result[0], "format": result[1], "size": result[2]}
                         if result else {"complete": True}, ensure_ascii=False))
    except Exception as exc:
        print(f"大小索引生成失败：{exc}", file=sys.stderr)
        raise SystemExit(1)
