"""CTAmap 本地年度数据 API（仅本机回环、只读、标准库）。

提供的路由（全部为 GET，未命中路径返回 False 交给后续处理器）：
  /api/years
  /api/catalog?year=YYYY
  /api/features?year=YYYY&level=province|prefecture|county&province=六位代码|all
  /api/download?year=YYYY
  /api/files
  /api/files?year=YYYY

数据源（只读，不复制全库、不改源件；路径由项目根 local_paths.get_path 解析，
优先环境变量，其次本机 runtime/paths.json）：
  - 目录：CTAMAP_CATALOG
  - R1 GPKG 目录：CTAMAP_R1_GPKG_DIR（T{year}.gpkg）
  - R2 GPKG 目录：CTAMAP_R2_GPKG_DIR（1995-1999 优先 T{year}_R2.gpkg）
  - 分级参考目录：CTAMAP_GRADED_DIR

精度与来源标注（本机）：本服务提供年度原始精度研究包（R1，1995–1999 为 R2），
2011–2026 年经审核的内伶仃岛归属修正已生效并改变实际交付文件。因此本机
/api/files 与下载响应明确标注 precision='native'（几何取自 GPKG，未简化）、
source_version（R1/R2）以及修正包标识；derived 格式（shp/kml/geojson）为同精度
格式转换，不简化几何。云端简化包仍沿用旧的简化标签，二者不可混淆。

错误响应统一为 {"error": "中文说明"}；不发送任何跨域响应头。
"""

from __future__ import annotations

import datetime
import collections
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
# 公开目录（feature 表 properties）在 1980–1989 把覆盖载体的 kind 置为空串。
# 载体是源 GPKG 的 is_carrier=1 / early_status=coverage_carrier 行，源分类列为
# “覆盖载体”；这里只在公开投影中恢复该已注册字段，不按名称猜测，也不改动
# 正常行政单位的 kind。目录原始 properties 仍保留原值供目录侧核验。
CARRIER_KIND = "覆盖载体"


def _is_registered_carrier(props):
    identity = props.get("identity") if isinstance(props, dict) else None
    return isinstance(identity, dict) and identity.get("isCarrier") is True


def _public_kind(props):
    kind = props.get("kind")
    if (kind is None or not str(kind).strip()) and _is_registered_carrier(props):
        return CARRIER_KIND
    return kind

_YEAR_RE = re.compile(r"^[0-9]{4}$")
_PROVINCE_RE = re.compile(r"^[0-9]{6}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})

# 仅缓存归一化后的年份目录（manifest 约 1MB，归一化后只保留必要字段），
# 几何与要素始终按需从 SQLite 读取，避免整库载入内存。
_CATALOG_LOCK = threading.Lock()
_CATALOG_CACHE = {"key": None, "value": None}
_OVERLAY_LOCK = threading.Lock()
_OVERLAY_CACHE = {}

# 可重建的派生元数据缓存：图层清单按文件身份缓存解析结果；/api/files 单年
# 条目按全部输入身份（源文件、清单、对象文件、尺寸索引、转换器摘要等）缓存。
# 键使用路径+完整 stat 身份，任一输入变化即失效；不缓存任何下载对象本身。
_LAYERS_MANIFEST_LOCK = threading.Lock()
_LAYERS_MANIFEST_CACHE = {"stamp": None, "data": None}
_FILES_ENTRY_LOCK = threading.Lock()
_FILES_ENTRY_CACHE = collections.OrderedDict()
_FILES_ENTRY_CACHE_LIMIT = 512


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


def _send_json(handler, status, payload, extra_headers=None):
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    for name, value in (extra_headers or {}).items():
        handler.send_header(name, value)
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


def _cache_file_token(path):
    """缓存键用的文件身份；比 _file_token 多含 dev/ino/ctime，变化更易感知。"""
    if path is None:
        return None
    try:
        resolved = Path(path).resolve()
        stat = resolved.stat()
    except OSError:
        return None
    return (
        str(resolved),
        getattr(stat, "st_dev", 0),
        getattr(stat, "st_ino", 0),
        stat.st_size,
        stat.st_mtime_ns,
        getattr(stat, "st_ctime_ns", 0),
    )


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
    out["kind"] = _public_kind(props)
    geometry = json.loads(geom_json) if geom_json else None
    return {"type": "Feature", "properties": out, "geometry": geometry}


def _handle_years(handler):
    _send_json(handler, 200, {"years": list(YEARS)})


def _metadata_consumer_pin_error():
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
            "catalog", catalog_path_override=CATALOG_PATH
        )
    except Exception as exc:
        return getattr(exc, "code", "metadata_consumer_pin_failed")
    return None


def _handle_catalog(handler, query):
    pin_error = _metadata_consumer_pin_error()
    if pin_error is not None:
        _send_json(handler, 409, {"error": "元数据版本 pin 校验失败", "code": pin_error})
        return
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
    pin_error = _metadata_consumer_pin_error()
    if pin_error is not None:
        _send_json(handler, 409, {"error": "元数据版本 pin 校验失败", "code": pin_error})
        return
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

# 本机年度下载是原始精度研究包（不是云端的公开简化版）。精度标注只描述几何保真，
# 不代表法定测绘精度；岛屿修正只改归属、不改变解析度。
NATIVE_PRECISION = "native"

# 图层候选合同：十段线/县级/地级/省级；无 layer 参数保持旧整年整包语义。
LAYER_CODES = ("maritime", "county", "prefecture", "province")
LAYER_MESSAGE = "layer 必须是 maritime、county、prefecture 或 province"
LAYER_FORMATS = ("gpkg", "shp", "kml", "geojson")
# 共享十段线现代参考锁定物料版本；对象键必须包含该固定版本与格式。
LOCKED_MARITIME_MATERIAL_VERSION = "maritime-v1-df79084baadc"
LAYER_MATERIAL_VERSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
LAYER_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
LAYERS_MANIFEST_PATH = os.environ.get(
    "CTAMAP_LAYERS_MANIFEST",
    str(_PROJECT_ROOT / "runtime" / "layers-manifest.json"),
)
# 本地图层对象根：清单只写规范 key，路径一律由已配置对象根 + 规范 key 解析；
# 绝不接受清单/请求参数直接拼任意文件路径。
LAYERS_OBJECTS_ROOT = os.environ.get(
    "CTAMAP_LAYERS_OBJECTS_ROOT",
    str(_PROJECT_ROOT / "runtime" / "layer-objects"),
)
# 可选的登记阶段全字节验证记录（只读配置，按规范 key 绑定已验字节/文件身份，
# 不包含对象路径；冷 /api/files 命中登记身份时无需重新读取大件）。
LAYERS_VERIFICATION_RECORD_PATH = os.environ.get(
    "CTAMAP_LAYERS_VERIFICATION_RECORD", ""
)


def _source_label(path, version, overlay):
    """返回下载来源标识，不含内部修正代号或路径，避免暴露研究内部元数据。

    - 未修正：R1 / R2（实际 GPKG 版次）。
    - 经审核岛屿修正生效：R1-corrected / R2-corrected（仅表明已含修正）。
    """
    version = version or "unknown"
    return f"{version}-corrected" if overlay is not None else version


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


def _size_index_key(source, year, fmt, converter=None):
    # DBF 写入日期和地理库、压缩库版本可能影响生成的字节。
    context = (_converter_environment(), datetime.date.today().isoformat() if fmt == "shp" else None)
    return hashlib.sha256(repr((_archive_key(source, year, fmt, converter), context)).encode("utf-8")).hexdigest()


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


def _files_archive_size(source, year, fmt, converter=None):
    """文件列表使用实测索引，或仅检查 ZIP 目录；不记录完整校验结果。"""
    index = _ARCHIVE_ROOT / "size-index" / (_size_index_key(source, year, fmt, converter) + ".json")
    size = None
    try:
        record = json.loads(index.read_text(encoding="utf-8"))
        if type(record["size"]) is int and record["size"] > 0:
            size = record["size"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    archive = _ARCHIVE_ROOT / (_archive_key(source, year, fmt, converter) + ".zip")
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


_LAYER_FORMATS = ("gpkg", "shp", "kml", "geojson")


def _layer_format_ext(fmt):
    return "gpkg" if fmt == "gpkg" else f"{fmt}.zip"


def _expected_layer_object_key(code, year, fmt, material_version):
    """规范唯一对象键：行政层绑定真实年/层/格式；共享十段线绑定固定物料版本/层/格式。"""
    ext = _layer_format_ext(fmt)
    if code == "maritime":
        return f"layers/maritime/{material_version}/{fmt}/maritime.{ext}"
    return f"layers/{code}/{year}/{fmt}/T{year}.{ext}"


WHOLE_PACKAGE_LAYERS_HEADER = "province,prefecture,county,maritime"
_PREVIEW_HASH_CACHE = collections.OrderedDict()
_PREVIEW_HASH_CACHE_LIMIT = 64
_PREVIEW_HASH_LOCK = threading.Lock()


def _expected_whole_object_key(year, fmt):
    return f"whole/{year}/{fmt}/T{year}.{_layer_format_ext(fmt)}"


def _stat_identity(st):
    return (
        getattr(st, "st_dev", 0),
        getattr(st, "st_ino", 0),
        st.st_size,
        st.st_mtime_ns,
        st.st_ctime_ns,
    )


def _hash_stream_sha256(handle):
    return hashlib.file_digest(handle, "sha256").hexdigest()


def _preview_cache_get(path_key, identity):
    with _PREVIEW_HASH_LOCK:
        entry = _PREVIEW_HASH_CACHE.get(path_key)
        if entry is None or entry[0] != identity:
            return None
        _PREVIEW_HASH_CACHE.move_to_end(path_key)
        return entry[1]


def _preview_cache_put(path_key, identity, digest):
    with _PREVIEW_HASH_LOCK:
        _PREVIEW_HASH_CACHE[path_key] = (identity, digest)
        _PREVIEW_HASH_CACHE.move_to_end(path_key)
        while len(_PREVIEW_HASH_CACHE) > _PREVIEW_HASH_CACHE_LIMIT:
            _PREVIEW_HASH_CACHE.popitem(last=False)


_VERIFICATION_RECORD_CACHE = {"stamp": None, "data": None}
_VERIFICATION_RECORD_LOCK = threading.Lock()
_VERIFICATION_IDENTITY_KEYS = ("dev", "ino", "size", "mtime_ns", "ctime_ns")


def _verification_record_configured():
    return bool(str(LAYERS_VERIFICATION_RECORD_PATH or "").strip())


def _parse_verification_identity(raw_identity):
    if not isinstance(raw_identity, dict) or set(raw_identity.keys()) != set(_VERIFICATION_IDENTITY_KEYS):
        raise ValueError("对象验证登记记录文件身份无效")
    values = {}
    for name in _VERIFICATION_IDENTITY_KEYS:
        value = raw_identity.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError("对象验证登记记录文件身份无效")
        values[name] = value
    return (values["dev"], values["ino"], values["size"], values["mtime_ns"], values["ctime_ns"])


def _load_verification_record():
    raw_path = str(LAYERS_VERIFICATION_RECORD_PATH or "").strip()
    if not raw_path:
        return None
    path = Path(raw_path)
    try:
        st = path.stat()
    except OSError as exc:
        raise ValueError("对象验证登记记录不可读") from exc
    stamp = (str(path.resolve()), st.st_size, st.st_mtime_ns)
    with _VERIFICATION_RECORD_LOCK:
        if _VERIFICATION_RECORD_CACHE["stamp"] == stamp:
            return _VERIFICATION_RECORD_CACHE["data"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("对象验证登记记录不可读") from exc
    if (not isinstance(data, dict) or data.get("schemaVersion") != 2
            or data.get("kind") != "ctamap-layer-object-verification-record"
            or not isinstance(data.get("objects"), dict)):
        raise ValueError("对象验证登记记录无效")
    with _VERIFICATION_RECORD_LOCK:
        _VERIFICATION_RECORD_CACHE["stamp"] = stamp
        _VERIFICATION_RECORD_CACHE["data"] = data
    return data


def _registered_verification_identity(registry_key, expected_sha, expected_bytes):
    """Return registered identity only if the record is well-formed and its
    verified bytes/SHA exactly match the canonical manifest expectations.
    Missing record/key returns None -> caller must verify actual bytes itself.
    Any mismatch/corruption raises (fail-closed 503)."""
    data = _load_verification_record()
    if data is None or not registry_key:
        return None
    entry = data["objects"].get(registry_key)
    if entry is None:
        return None
    if not isinstance(entry, dict) or set(entry.keys()) != {"bytes", "sha256", "identity", "verification"}:
        raise ValueError("对象验证登记条目无效")
    if entry.get("verification") != "same-fd-full-byte-sha256":
        raise ValueError("对象验证登记方式无效")
    if entry.get("bytes") != expected_bytes or entry.get("sha256") != expected_sha:
        raise ValueError("对象验证登记记录与清单不一致")
    return _parse_verification_identity(entry.get("identity"))


def _verify_preview_handle(handle, path, expected_sha, expected_bytes=None, registry_key=None):
    """Verify explicitly registered local preview file from the live handle.
    Trust order: (1) previously full-hashed identity cache, (2) registration -
    stage full-byte verified identity record bound to canonical key (identity
    still checked on this live descriptor), else (3) full-byte SHA-256 of the
    actual descriptor. Same-size replacement / mount drift changes identity =>
    neither trusted cache nor registered identity applies => full re-hash of
    actual bytes => mismatch fail. Self-reported manifest SHA alone is never
    accepted as proof."""
    st = os.fstat(handle.fileno())
    if expected_bytes is not None and st.st_size != expected_bytes:
        raise ValueError("研究预览对象大小与清单不一致")
    identity = _stat_identity(st)
    path_key = str(Path(path).resolve())
    cached = _preview_cache_get(path_key, identity)
    if cached is not None:
        if cached != expected_sha:
            raise ValueError("研究预览对象摘要不匹配")
        handle.seek(0)
        return
    registered_identity = _registered_verification_identity(registry_key, expected_sha, st.st_size)
    if registered_identity is not None and registered_identity == identity:
        _preview_cache_put(path_key, identity, expected_sha)
        handle.seek(0)
        return
    handle.seek(0)
    digest = _hash_stream_sha256(handle)
    after = _stat_identity(os.fstat(handle.fileno()))
    handle.seek(0)
    if after != identity:
        raise OSError("研究预览对象在读取期间发生变化")
    if digest != expected_sha:
        raise ValueError("研究预览对象摘要不匹配")
    _preview_cache_put(path_key, identity, digest)


def _verify_preview_path(path, expected_sha, expected_bytes=None, registry_key=None):
    try:
        with Path(path).open("rb") as handle:
            _verify_preview_handle(
                handle, path, expected_sha, expected_bytes, registry_key=registry_key
            )
    except OSError as exc:
        raise OSError("研究预览对象文件不可读") from exc


def _layers_manifest():
    """读取可选图层清单（schemaVersion 2）；缺失时返回空清单（旧整年兼容）。

    按路径与文件身份缓存解析/校验后的只读结果，避免 /api/files 对 78 年
    重复解析同一清单；文件变化后自动失效。调用方不得修改返回对象。
    """
    path = Path(LAYERS_MANIFEST_PATH)
    token = _cache_file_token(path)
    if token is not None:
        try:
            if not path.is_file():
                token = None
        except OSError:
            token = None
    stamp = (str(path), token)
    with _LAYERS_MANIFEST_LOCK:
        if _LAYERS_MANIFEST_CACHE["stamp"] == stamp:
            return _LAYERS_MANIFEST_CACHE["data"]
    if token is None:
        data = {"schemaVersion": 2, "years": {}}
        with _LAYERS_MANIFEST_LOCK:
            _LAYERS_MANIFEST_CACHE["stamp"] = stamp
            _LAYERS_MANIFEST_CACHE["data"] = data
        return data
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("图层清单不可读")
    if (not isinstance(data, dict) or data.get("schemaVersion") != 2
            or not isinstance(data.get("years"), dict)):
        raise ValueError("图层清单无效")
    maritime_ref = None
    for entry in data.get("years", {}).values():
        if not isinstance(entry, dict):
            continue
        layers = entry.get("layers")
        if not isinstance(layers, dict) or "maritime" not in layers:
            continue
        layer = layers.get("maritime")
        if not isinstance(layer, dict):
            raise ValueError("图层条目无效")
        ref = json.dumps(
            [layer.get("materialVersion"), layer.get("sourceSha256"), layer.get("objects")],
            sort_keys=True, ensure_ascii=False,
        )
        if maritime_ref is None:
            maritime_ref = ref
        elif maritime_ref != ref:
            raise ValueError("共享十段线对象不一致")
    for key, entry in data["years"].items():
        if not isinstance(entry, dict):
            raise ValueError("图层年度条目无效")
        if "previewOnly" in entry:
            if entry["previewOnly"] is not True or not re.fullmatch(r"[0-9]{4}", str(key)) or not FIRST_YEAR <= int(key) <= LAST_YEAR:
                raise ValueError("研究预览注册无效")
            name = entry.get("previewName")
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name):
                raise ValueError("研究预览名称无效")
    with _LAYERS_MANIFEST_LOCK:
        _LAYERS_MANIFEST_CACHE["stamp"] = stamp
        _LAYERS_MANIFEST_CACHE["data"] = data
    return data


def _layer_objects_root():
    return Path(LAYERS_OBJECTS_ROOT).resolve()


def _layer_object_path(root, key):
    """由已配置只读对象根 + 规范 key 解析对象路径；词法检查越界，
    允许对象根下预注册的只读符号链接挂载（不跟随链接越界判断）。"""
    if not isinstance(key, str) or not key or Path(key).is_absolute():
        raise ValueError("图层对象路径越界")
    if any(part in ("", ".", "..") for part in key.replace("\\", "/").split("/")):
        raise ValueError("图层对象路径越界")
    root = Path(root).resolve()
    target = Path(os.path.normpath(str(root / key)))
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError("图层对象路径越界") from exc
    return target


def _layer_object_checked(meta, expected_key, root):
    if not isinstance(meta, dict) or set(meta.keys()) != {"key", "bytes", "sha256"}:
        raise ValueError("图层对象元数据无效")
    if meta.get("key") != expected_key:
        raise ValueError("图层对象键与年/层/格式或物料版本不匹配")
    declared = meta.get("bytes")
    if not isinstance(declared, int) or isinstance(declared, bool) or declared <= 0:
        raise ValueError("图层对象大小无效")
    sha = meta.get("sha256")
    if not isinstance(sha, str) or not LAYER_SHA_RE.match(sha):
        raise ValueError("图层对象 SHA-256 无效")
    path = _layer_object_path(root, expected_key)
    try:
        actual = path.stat().st_size
    except OSError as exc:
        raise OSError("图层对象文件不可读") from exc
    if declared != actual:
        raise ValueError("图层对象大小与清单不一致")
    # 运行时策略：仅核对规范键、声明大小与实际大小，不做全量字节哈希；
    # 全字节 SHA-256 由发布校验工具 verify_layer_release.py 在部署前执行。
    return {"path": path, "key": expected_key, "bytes": actual, "sha256": sha}


def _validate_layer_entry(code, year, raw_layer, preview=False):
    if not isinstance(raw_layer, dict):
        raise ValueError("图层条目无效")
    allowed = {"objects", "label", "geometryType", "sourceSha256", "sourceVersion",
               "materialVersion", "shared", "temporal", "historicalUse"}
    if set(raw_layer.keys()) - allowed:
        raise ValueError("图层条目无效")
    for required in ("objects", "sourceSha256", "materialVersion"):
        if required not in raw_layer:
            raise ValueError("图层元数据缺失")
    source_sha = raw_layer.get("sourceSha256")
    if not isinstance(source_sha, str) or not LAYER_SHA_RE.match(source_sha):
        raise ValueError("图层来源校验无效")
    material_version = raw_layer.get("materialVersion")
    if not isinstance(material_version, str) or not LAYER_MATERIAL_VERSION_RE.match(material_version):
        raise ValueError("图层物料版本无效")
    if code == "maritime":
        if material_version != LOCKED_MARITIME_MATERIAL_VERSION:
            raise ValueError("共享十段线物料版本不受支持")
        if raw_layer.get("shared") is not True:
            raise ValueError("共享十段线必须标记 shared")
        if raw_layer.get("historicalUse") is not False:
            raise ValueError("共享十段线不得作为逐年历史界")
        if raw_layer.get("temporal") != "shared-modern-reference":
            raise ValueError("共享十段线时间语义无效")
    else:
        if raw_layer.get("shared") is True:
            raise ValueError("行政图层不得标记 shared")
        if raw_layer.get("historicalUse") is True:
            raise ValueError("行政图层不得标记历史共享参考")
    for key in ("label", "geometryType", "sourceVersion", "temporal"):
        if key in raw_layer and not isinstance(raw_layer[key], str):
            raise ValueError("图层元数据无效")
    for key in ("shared", "historicalUse"):
        if key in raw_layer and not isinstance(raw_layer[key], bool):
            raise ValueError("图层元数据无效")
    objects = raw_layer.get("objects")
    if not isinstance(objects, dict) or set(objects.keys()) != set(_LAYER_FORMATS):
        raise ValueError("图层对象无效")
    root = _layer_objects_root()
    checked = {}
    for fmt in _LAYER_FORMATS:
        checked[fmt] = _layer_object_checked(
            objects[fmt], _expected_layer_object_key(code, year, fmt, material_version), root)
        if preview:
            _verify_preview_path(
                checked[fmt]["path"], checked[fmt]["sha256"], checked[fmt]["bytes"],
                registry_key=checked[fmt]["key"],
            )
    return {
        "objects": checked,
        "label": raw_layer.get("label") if isinstance(raw_layer.get("label"), str) else None,
        "geometryType": raw_layer.get("geometryType") if isinstance(raw_layer.get("geometryType"), str) else None,
        "sourceSha256": source_sha,
        "sourceVersion": raw_layer.get("sourceVersion") if isinstance(raw_layer.get("sourceVersion"), str) else None,
        "materialVersion": material_version,
        "shared": raw_layer.get("shared") is True,
        "temporal": raw_layer.get("temporal") if isinstance(raw_layer.get("temporal"), str) else None,
        "historicalUse": raw_layer.get("historicalUse") if isinstance(raw_layer.get("historicalUse"), bool) else None,
    }


def _layer_entries_for_year(year):
    """该年各层公共规范化元数据；无清单条目返回 None。"""
    manifest = _layers_manifest()
    years = manifest.get("years", {})
    year_entry = years.get(str(year))
    if not isinstance(year_entry, dict):
        return None
    if "layers" not in year_entry:
        return None
    raw_layers = year_entry.get("layers")
    if not isinstance(raw_layers, dict):
        raise ValueError("图层条目无效")
    version = manifest.get("version")
    version = version.strip() if isinstance(version, str) and version.strip() else "layer-native-v1"
    layers = {}
    for code in LAYER_CODES:
        if code not in raw_layers:
            continue
        preview = year_entry.get("previewOnly") is True
        entry = _validate_layer_entry(code, year, raw_layers[code], preview=preview)
        objects = entry["objects"]
        payload = {
            "bytes": objects["gpkg"]["bytes"],
            "sha256": objects["gpkg"]["sha256"],
            "version": version,
            "precision": NATIVE_PRECISION,
            "sourceSha256": entry["sourceSha256"],
            "materialVersion": entry["materialVersion"],
            "url": f"/api/download?year={year}&format=gpkg&layer={code}",
            "formats": {
                fmt: {
                    "size": objects[fmt]["bytes"],
                    "sha256": objects[fmt]["sha256"],
                    "url": f"/api/download?year={year}&format={fmt}&layer={code}",
                }
                for fmt in _LAYER_FORMATS
            },
        }
        for key in ("label", "geometryType", "sourceVersion", "temporal", "historicalUse"):
            if entry[key] is not None:
                payload[key] = entry[key]
        if entry["shared"]:
            payload["shared"] = True
        if preview:
            payload["previewOnly"] = True
            payload["previewName"] = year_entry["previewName"]
        layers[code] = payload
    return layers or None


def _layer_download_target(year, code, fmt):
    manifest = _layers_manifest()
    year_entry = manifest.get("years", {}).get(str(year))
    if not isinstance(year_entry, dict):
        return None
    if "layers" not in year_entry:
        return None
    raw_layers = year_entry.get("layers")
    if not isinstance(raw_layers, dict):
        raise ValueError("图层条目无效")
    if code not in raw_layers:
        return None
    preview = year_entry.get("previewOnly") is True
    entry = _validate_layer_entry(code, year, raw_layers[code], preview=preview)
    obj = entry["objects"][fmt]
    version = manifest.get("version")
    version = version.strip() if isinstance(version, str) and version.strip() else "layer-native-v1"
    source = entry["sourceVersion"] or version
    return {
        "path": obj["path"],
        "key": obj["key"],
        "version": version,
        "source": source,
        "sourceSha256": entry["sourceSha256"],
        "materialVersion": entry["materialVersion"],
        "previewOnly": preview,
        "objectSha256": obj["sha256"],
        "objectBytes": obj["bytes"],
    }


def _serve_layer_download(handler, year, layer, fmt):
    try:
        target = _layer_download_target(year, layer, fmt)
    except (OSError, ValueError):
        _send_json(handler, 503, {"error": "图层下载文件暂不可用"})
        return
    if target is None:
        _send_json(handler, 404, {"error": f"未找到 {year} 年的 {layer} 图层文件"})
        return
    try:
        handle = target["path"].open("rb")
        size = os.fstat(handle.fileno()).st_size
        if target["previewOnly"]:
            try:
                _verify_preview_handle(
                    handle, target["path"], target["objectSha256"], target["objectBytes"],
                    registry_key=target.get("key"),
                )
            except Exception:
                handle.close()
                raise
    except (OSError, ValueError):
        _send_json(handler, 503, {"error": "图层下载文件暂不可读"})
        return
    content_type = "application/geopackage+sqlite3" if fmt == "gpkg" else "application/zip"
    if fmt == "gpkg":
        filename = f"CTAmap_{year}_{layer}_{target['version']}.gpkg"
    else:
        filename = f"CTAmap_{year}_{layer}_{fmt.upper()}.zip"
    with handle:
        handler.send_response(200)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(size))
        handler.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        handler.send_header("X-CTAmap-Version", target["version"])
        handler.send_header("X-CTAmap-Source", target["source"])
        handler.send_header("X-CTAmap-Precision", NATIVE_PRECISION)
        handler.send_header("X-CTAmap-Year", str(year))
        handler.send_header("X-CTAmap-Layer", layer)
        handler.send_header("X-CTAmap-Format", fmt)
        handler.send_header("X-CTAmap-Source-SHA256", target["sourceSha256"])
        handler.send_header("X-CTAmap-Material-Version", target["materialVersion"])
        if target["previewOnly"]:
            handler.send_header("X-CTAmap-Preview-Only", "true")
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        if getattr(handler, "command", "GET") != "HEAD":
            try:
                shutil.copyfileobj(handle, handler.wfile, 256 * 1024)
            except (BrokenPipeError, ConnectionResetError):
                pass


def _four_layer_index_digest(layer_entries):
    canonical = {}
    for code in sorted(LAYER_CODES):
        entry = layer_entries.get(code)
        if entry is None:
            continue
        objects = entry["objects"]
        canonical[code] = {
            "objects": {
                fmt: {
                    "key": objects[fmt]["key"],
                    "bytes": objects[fmt]["bytes"],
                    "sha256": objects[fmt]["sha256"],
                }
                for fmt in _LAYER_FORMATS
            },
            "sourceSha256": entry["sourceSha256"],
            "sourceVersion": entry["sourceVersion"],
            "materialVersion": entry["materialVersion"],
        }
    payload = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _validate_whole_entry(year, raw_whole, year_entry):
    if not isinstance(raw_whole, dict):
        raise ValueError("whole 配置无效")
    allowed = {"version", "layers", "indexSha256", "formats"}
    if set(raw_whole.keys()) - allowed:
        raise ValueError("whole 配置无效")
    version = raw_whole.get("version")
    if not isinstance(version, str) or not LAYER_MATERIAL_VERSION_RE.match(version):
        raise ValueError("whole 版本无效")
    declared_layers = raw_whole.get("layers")
    if (not isinstance(declared_layers, list) or len(declared_layers) != len(LAYER_CODES)
            or set(declared_layers) != set(LAYER_CODES)):
        raise ValueError("whole 四层绑定无效")
    index_sha = raw_whole.get("indexSha256")
    if not isinstance(index_sha, str) or not LAYER_SHA_RE.match(index_sha):
        raise ValueError("whole 索引摘要无效")
    raw_formats = raw_whole.get("formats")
    if not isinstance(raw_formats, dict) or not raw_formats or set(raw_formats) - set(_LAYER_FORMATS):
        raise ValueError("whole 格式配置无效")
    root = _layer_objects_root()
    whole_formats = {}
    for fmt, meta in raw_formats.items():
        expected_key = _expected_whole_object_key(year, fmt)
        if not isinstance(meta, dict) or set(meta.keys()) != {"key", "bytes", "sha256"}:
            raise ValueError("whole 对象元数据无效")
        if meta.get("key") != expected_key:
            raise ValueError("whole 对象键与年/格式不匹配")
        if not isinstance(meta.get("bytes"), int) or isinstance(meta.get("bytes"), bool) or meta["bytes"] <= 0:
            raise ValueError("whole 对象大小无效")
        if not isinstance(meta.get("sha256"), str) or not LAYER_SHA_RE.match(meta["sha256"]):
            raise ValueError("whole 对象 SHA-256 无效")
        path = _layer_object_path(root, expected_key)
        whole_formats[fmt] = {
            "path": path,
            "key": expected_key,
            "bytes": meta["bytes"],
            "sha256": meta["sha256"],
        }
    preview = year_entry.get("previewOnly") is True
    raw_layers = year_entry.get("layers")
    if not isinstance(raw_layers, dict) or any(code not in raw_layers for code in LAYER_CODES):
        return {"mode": "legacy-fallback", "reason": "incomplete-layers"}
    validated = {}
    for code in LAYER_CODES:
        validated[code] = _validate_layer_entry(code, year, raw_layers[code], preview=False)
    digest = _four_layer_index_digest(validated)
    if digest != index_sha:
        raise ValueError("whole 与四层索引绑定不一致")
    source_versions = {e["sourceVersion"] for e in validated.values() if e["sourceVersion"]}
    source = next(iter(source_versions)) if len(source_versions) == 1 else version
    return {
        "mode": "whole",
        "version": version,
        "previewOnly": preview,
        "previewName": year_entry.get("previewName") if preview else None,
        "formats": whole_formats,
        "declaredLayers": list(declared_layers),
        "indexSha256": index_sha,
        "source": source,
        "year": year,
    }


def _whole_request_plan(year, fmt):
    manifest = _layers_manifest()
    year_entry = manifest.get("years", {}).get(str(year))
    if not isinstance(year_entry, dict) or year_entry.get("whole") is None:
        return {"mode": "legacy", "reason": None}
    plan = _validate_whole_entry(year, year_entry["whole"], year_entry)
    if plan["mode"] != "whole":
        return plan
    if fmt not in plan["formats"]:
        return {"mode": "legacy-fallback", "reason": "missing-format"}
    meta = plan["formats"][fmt]
    try:
        actual = meta["path"].stat().st_size
    except OSError:
        return {"mode": "legacy-fallback", "reason": "missing-format-object"}
    if actual != meta["bytes"]:
        raise ValueError("whole 对象大小与清单不一致")
    plan["target"] = meta
    return plan


def _serve_whole_download(handler, year, fmt, plan):
    target = plan["target"]
    handle = None
    try:
        handle = target["path"].open("rb")
        size = os.fstat(handle.fileno()).st_size
        if size != target["bytes"]:
            handle.close()
            raise ValueError("whole 对象大小与清单不一致")
        _verify_preview_handle(
            handle, target["path"], target["sha256"], target["bytes"],
            registry_key=target.get("key"),
        )
    except (OSError, ValueError):
        if handle is not None:
            handle.close()
        _send_json(handler, 503, {"error": "研究预览整包对象不可用"})
        return
    content_type = "application/geopackage+sqlite3" if fmt == "gpkg" else "application/zip"
    if fmt == "gpkg":
        filename = f"CTAmap_{year}_{plan['version']}.gpkg"
    else:
        filename = f"CTAmap_{year}_{fmt.upper()}.zip"
    with handle:
        handler.send_response(200)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(size))
        handler.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        handler.send_header("X-CTAmap-Version", plan["version"])
        handler.send_header("X-CTAmap-Source", plan["source"])
        handler.send_header("X-CTAmap-Precision", NATIVE_PRECISION)
        handler.send_header("X-CTAmap-Year", str(year))
        handler.send_header("X-CTAmap-Format", fmt)
        handler.send_header("X-CTAmap-Layers", WHOLE_PACKAGE_LAYERS_HEADER)
        handler.send_header("X-CTAmap-Whole-Package", "four-layer")
        handler.send_header("X-CTAmap-Whole-SHA256", target["sha256"])
        if plan["previewOnly"]:
            handler.send_header("X-CTAmap-Preview-Only", "true")
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        if getattr(handler, "command", "GET") != "HEAD":
            try:
                shutil.copyfileobj(handle, handler.wfile, 256 * 1024)
            except (BrokenPipeError, ConnectionResetError):
                pass


def _whole_object_has_trusted_identity(path, expected_sha, expected_bytes, registry_key=None):
    """Listing-only proof check: reuse existing trusted full-byte cache/registration.

    Never hashes object bytes during listing. Missing proof returns False
    (unverified -> format omitted); malformed/mismatched trust data fails closed.
    """
    try:
        with path.open("rb") as handle:
            st = os.fstat(handle.fileno())
    except OSError:
        return False
    if not path.is_file():
        return False
    if st.st_size != expected_bytes:
        raise ValueError("whole 对象大小与清单不一致")
    identity = _stat_identity(st)
    path_key = str(Path(path).resolve())
    cached = _preview_cache_get(path_key, identity)
    if cached is not None:
        if cached != expected_sha:
            raise ValueError("研究预览对象摘要不匹配")
        return True
    registered = _registered_verification_identity(registry_key, expected_sha, st.st_size)
    return registered is not None and registered == identity


def _whole_public_entry(year):
    """Optional /api/files same-year whole metadata for a valid complete
    four-layer registration; old years without whole keep their old payload."""
    manifest = _layers_manifest()
    year_entry = manifest.get("years", {}).get(str(year))
    if not isinstance(year_entry, dict) or year_entry.get("whole") is None:
        return None
    plan = _validate_whole_entry(year, year_entry["whole"], year_entry)
    if plan["mode"] != "whole":
        return None
    formats = {}
    for fmt, meta in plan["formats"].items():
        try:
            actual = meta["path"].stat().st_size
        except OSError:
            continue
        if actual != meta["bytes"]:
            raise ValueError("whole 对象大小与清单不一致")
        if not _whole_object_has_trusted_identity(
            meta["path"], meta["sha256"], meta["bytes"], registry_key=meta["key"]
        ):
            if _verification_record_configured():
                continue
            # No registration record configured: retain original whole-package
            # behavior (verify real bytes once and populate the trusted cache).
            _verify_preview_path(
                meta["path"], meta["sha256"], meta["bytes"], registry_key=meta["key"]
            )
        formats[fmt] = {
            "size": meta["bytes"],
            "sha256": meta["sha256"],
            "url": f"/api/download?year={year}&format={fmt}",
        }
    if not formats:
        return None
    payload = {
        "version": plan["version"],
        "layers": plan["declaredLayers"],
        "indexSha256": plan["indexSha256"],
        "source": plan["source"],
        "precision": NATIVE_PRECISION,
        "formats": formats,
        "url": f"/api/download?year={year}",
    }
    if plan["previewOnly"]:
        payload["previewOnly"] = True
        if isinstance(plan.get("previewName"), str) and plan["previewName"]:
            payload["previewName"] = plan["previewName"]
    return payload


def _handle_download(handler, query):
    year = _parse_year(query)
    if year is None:
        _send_json(handler, 400, {"error": "year 必须是 1949 至 2026 的四位年份"})
        return
    fmt = "gpkg" if "format" not in query else _q(query, "format")
    if fmt not in _DOWNLOAD_FORMATS:
        _send_json(handler, 400, {"error": "format 必须是 gpkg、shp、kml 或 geojson"})
        return
    if "layer" in query:
        layer = _q(query, "layer")
        if layer not in LAYER_CODES:
            _send_json(handler, 400, {"error": LAYER_MESSAGE})
            return
        # 显式 layer 只服务工作图层；缺失/失败绝不回落到整年整包或旧数据。
        _serve_layer_download(handler, year, layer, fmt)
        return
    fallback_reason = None
    try:
        whole_plan = _whole_request_plan(year, fmt)
    except (OSError, ValueError):
        _send_json(handler, 503, {"error": "整包图层文件暂不可用"})
        return
    if whole_plan["mode"] == "whole":
        _serve_whole_download(handler, year, fmt, whole_plan)
        return
    if whole_plan["mode"] == "legacy-fallback":
        fallback_reason = whole_plan.get("reason")
    try:
        path, version, overlay = _delivery(year)
    except (OSError, ValueError, sqlite3.Error, RuntimeError):
        _send_json(handler, 503, {"error": "岛屿修正数据暂不可用"})
        return
    if path is None:
        _send_json(handler, 404, {"error": f"未找到 {year} 年的 GPKG 文件"})
        return
    source_label = _source_label(path, version, overlay)
    if fmt == "gpkg":
        try:
            handle = path.open("rb")
            size = os.fstat(handle.fileno()).st_size
        except OSError:
            _send_json(handler, 503, {"error": "GPKG 文件暂不可读"})
            return
        content_type = "application/geopackage+sqlite3"
        # 文件名保持既有约定，兼容已有下载链接与校验脚本；来源/精度的如实标注
        # 通过 X-CTAmap-Source / X-CTAmap-Precision 响应头与 /api/files 字段提供。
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
        handler.send_header("X-CTAmap-Source", source_label)
        handler.send_header("X-CTAmap-Precision", NATIVE_PRECISION)
        handler.send_header("X-CTAmap-Year", str(year))
        handler.send_header("X-CTAmap-Layers", "province,prefecture,county")
        if fallback_reason is not None:
            handler.send_header("X-CTAmap-Whole-Fallback", fallback_reason)
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        if getattr(handler, "command", "GET") != "HEAD":
            try:
                shutil.copyfileobj(handle, handler.wfile, 256 * 1024)
            except (BrokenPipeError, ConnectionResetError):
                pass


def _manifest_files_entry(year, layers, whole):
    """由已批准图层/四层整包清单构建条目（不依赖旧版 R1/R2 GPKG 目录）。

    仅使用清单声明的版本、来源、大小与摘要；不读取对象内容、不输出本机路径。
    """
    if not whole:
        return None
    gpkg = whole.get("formats", {}).get("gpkg")
    if not isinstance(gpkg, dict):
        return None
    bytes_value = gpkg.get("size")
    if not isinstance(bytes_value, int) or isinstance(bytes_value, bool) or bytes_value <= 0:
        return None
    formats = {}
    for fmt, meta in whole.get("formats", {}).items():
        if fmt == "gpkg" or not isinstance(meta, dict):
            continue
        size = meta.get("size")
        if isinstance(size, int) and not isinstance(size, bool) and size > 0:
            entry = {"size": size}
            if isinstance(meta.get("sha256"), str) and meta["sha256"]:
                entry["sha256"] = meta["sha256"]
            formats[fmt] = entry
    item = {
        "year": year,
        "bytes": bytes_value,
        "version": whole.get("version") or "layer-native-v1",
        "source": whole.get("source") or whole.get("version") or "",
        "precision": NATIVE_PRECISION,
        "url": f"/api/download?year={year}",
        "formats": formats,
    }
    if whole.get("previewOnly"):
        item["previewOnly"] = True
        if isinstance(whole.get("previewName"), str) and whole["previewName"]:
            item["previewName"] = whole["previewName"]
    if layers:
        item["layers"] = layers
    item["whole"] = whole
    return item


def _files_layer_object_tokens(year_entry):
    """收集该年清单引用的图层/整包对象文件身份，供清单条目缓存失效判断。"""
    if not isinstance(year_entry, dict):
        return ()
    tokens = []
    root_holder = []

    def add_meta(meta):
        if not isinstance(meta, dict):
            tokens.append(("meta-invalid", repr(meta)))
            return
        key = meta.get("key")
        if not isinstance(key, str):
            tokens.append(("key-invalid", repr(key)))
            return
        try:
            if not root_holder:
                root_holder.append(_layer_objects_root())
            object_path = _layer_object_path(root_holder[0], key)
        except (OSError, ValueError):
            tokens.append(("key-invalid", key))
            return
        token = _cache_file_token(object_path)
        preview = None
        try:
            resolved = object_path.resolve()
            st = resolved.stat()
            preview = _preview_cache_get(str(resolved), _stat_identity(st))
        except OSError:
            pass
        tokens.append((key, token, preview))

    layers = year_entry.get("layers")
    if isinstance(layers, dict):
        for code in sorted(layers):
            raw_layer = layers[code]
            objects = raw_layer.get("objects") if isinstance(raw_layer, dict) else None
            if isinstance(objects, dict):
                for fmt in sorted(objects):
                    add_meta(objects[fmt])
            else:
                tokens.append(("layer-invalid", code, repr(raw_layer)))
    elif "layers" in year_entry:
        tokens.append(("layers-invalid", repr(layers)))
    whole = year_entry.get("whole")
    if isinstance(whole, dict):
        formats = whole.get("formats")
        if isinstance(formats, dict):
            for fmt in sorted(formats):
                add_meta(formats[fmt])
        else:
            tokens.append(("whole-formats-invalid", repr(formats)))
    elif whole is not None:
        tokens.append(("whole-invalid", repr(whole)))
    return tuple(tokens)


def _files_archive_tokens(path, year, converter):
    """收集该年大小索引/已缓存 ZIP 的身份；索引或 ZIP 变化会重建条目。"""
    if path is None:
        return ()
    tokens = []
    for fmt in ("kml", "shp", "geojson"):
        try:
            size_key = _size_index_key(path, year, fmt, converter)
            archive_key = _archive_key(path, year, fmt, converter)
        except (OSError, ValueError):
            tokens.append((fmt, "key-unavailable"))
            continue
        index = _ARCHIVE_ROOT / "size-index" / (size_key + ".json")
        archive = _ARCHIVE_ROOT / (archive_key + ".zip")
        tokens.append((
            fmt,
            size_key,
            archive_key,
            _cache_file_token(index),
            _cache_file_token(archive),
        ))
    return tuple(tokens)


def _files_entry_cache_key(year, delivery, converter):
    path, version, overlay = delivery
    manifest = _layers_manifest()
    years = manifest.get("years", {}) if isinstance(manifest, dict) else {}
    manifest_year = years.get(str(year)) if isinstance(years, dict) else None
    verification_path = LAYERS_VERIFICATION_RECORD_PATH
    raw = repr((
        "ctamap-files-entry-v1",
        year,
        _cache_file_token(path),
        version,
        overlay is not None,
        str(LAYERS_MANIFEST_PATH),
        _cache_file_token(LAYERS_MANIFEST_PATH),
        str(LAYERS_OBJECTS_ROOT),
        str(verification_path),
        _cache_file_token(verification_path)
        if str(verification_path or "").strip() else None,
        str(_ARCHIVE_ROOT),
        converter,
        _converter_environment(),
        _files_layer_object_tokens(manifest_year),
        _files_archive_tokens(path, year, converter),
    )).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _build_files_entry(year, path, version, overlay, converter=None):
    if path is None:
        layers = _layer_entries_for_year(year)
        whole = _whole_public_entry(year)
        return _manifest_files_entry(year, layers, whole)
    size = path.stat().st_size
    formats = {}
    for fmt in ("kml", "shp", "geojson"):
        known = _files_archive_size(path, year, fmt, converter)
        if known is not None:
            formats[fmt] = {"size": known}
    item = {
        "year": year,
        "bytes": size,
        "version": version,
        "source": _source_label(path, version, overlay),
        "precision": NATIVE_PRECISION,
        "url": f"/api/download?year={year}",
        "formats": formats,
    }
    # 可选图层元数据：只有存在图层清单时才附加，旧整年条目逐字节不变。
    layers = _layer_entries_for_year(year)
    if layers:
        item["layers"] = layers
    whole = _whole_public_entry(year)
    if whole:
        item["whole"] = whole
    return item


def _files_entry(year):
    """构建单一年度的 /api/files 条目；无可下载文件时返回 None。

    旧版 R1/R2 GPKG 存在时保持原字段与行为；不存在时若已配置批准图层/整包
    清单则按清单元数据返回（版本/来源均取清单声明，不猜测、不暴露路径）。
    """
    path, version, overlay = _delivery(year)
    return _build_files_entry(year, path, version, overlay)


def _files_entry_cached(year, context=None):
    """缓存单年清单条目；命中时跳过图层清单/索引/整包校验等重建工作。

    仍先解析 delivery，确保源件/修正件变化或错误状态不会命中旧条目。
    """
    delivery = _delivery(year)
    path, version, overlay = delivery
    converter = context.get("converter") if isinstance(context, dict) else None
    if converter is None and path is not None:
        converter = _converter_fingerprint()
        if isinstance(context, dict):
            context["converter"] = converter
    key = _files_entry_cache_key(year, delivery, converter)
    cache_key = (year, key)
    with _FILES_ENTRY_LOCK:
        item = _FILES_ENTRY_CACHE.get(cache_key)
        if item is not None:
            _FILES_ENTRY_CACHE.move_to_end(cache_key)
            return item
    item = _build_files_entry(year, path, version, overlay, converter)
    if item is not None:
        with _FILES_ENTRY_LOCK:
            _FILES_ENTRY_CACHE[cache_key] = item
            _FILES_ENTRY_CACHE.move_to_end(cache_key)
            while len(_FILES_ENTRY_CACHE) > _FILES_ENTRY_CACHE_LIMIT:
                _FILES_ENTRY_CACHE.popitem(last=False)
    return item


def _handle_files(handler, query=None):
    # 旧行为保持：不带 year 的请求仍然构建全部 78 年清单。
    # 带 year 时只构建该年条目，使按 URL/控件选单年不必等待其余年度；
    # year 非法沿用 /api/catalog 的 400 口径，正常/错误/旧请求三种入口
    # 返回的信封结构一致（{"precision": "native", "files": [...]}）。
    for name in ("year", "format", "layer"):
        if isinstance(query, dict) and name in query and _q(query, name) in (None, ""):
            _send_json(handler, 400, {"error": f"{name} 参数无效或重复"})
            return
    raw_year = _q(query, "year")
    if raw_year is None:
        wanted_years = YEARS
    else:
        year = _parse_year(query)
        if year is None:
            _send_json(handler, 400, {"error": "year 必须是 1949 至 2026 的四位年份"})
            return
        wanted_years = (year,)
    files = []
    context = {}
    for year in wanted_years:
        try:
            item = _files_entry_cached(year, context)
        except (OSError, ValueError, sqlite3.Error, RuntimeError):
            _send_json(handler, 503, {"error": "下载文件或岛屿修正数据暂不可用"})
            return
        if item is None:
            continue
        files.append(item)
    _send_json(
        handler,
        200,
        {"precision": NATIVE_PRECISION, "files": files},
        extra_headers={"X-CTAmap-Precision": NATIVE_PRECISION},
    )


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
    if route in ("/api/catalog", "/api/features", "/api/download", "/api/files"):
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
