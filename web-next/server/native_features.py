"""原始精度年度要素接口（只读、本机回环、标准库）。

路由
----
GET /api/native-features?year=YYYY&level=province|prefecture|county&province=all|六位&featureId=可选

返回 GeoJSON ``FeatureCollection``，顶层 ``precision='native'``。几何逐字节
取自年度原始精度 GPKG（不删顶点、不简化、不用目录压缩几何补空），仅解析
GeoPackage WKB 为 GeoJSON 坐标。1995–1999 使用现有 ``_resolve_gpkg`` 的 R2
优先规则，并按现有已审岛屿修正解析为修正版 GPKG。支持省级 ``province=all``、
指定省级区域的任一层级，以及可选 ``featureId`` 单要素查询；地级/县级的全国
``all`` 查询在 HTTP 接口中拒绝，避免一次载入全国原始几何。

身份映射
--------
1. 目录 SQLite 的 ``feature`` 表按 ``(year, level, fid)`` 与原始 GPKG 的
   ``fid`` 精确绑定（目录 ``fid`` 即 ``identity.nativeFid``），并校验年份、
   层级与 ``properties.featureId`` 一致、原始行名称/区划码与目录一致后，
   使用目录白名单的 8 个属性；对不上时不冒充目录身份（防错挂）。省码修正
   统一复用 ``catalog_identity.apply_catalog_province_fix``（目录组权威表）。
2. 1949–1979 年县级目录只含主层/限制层；原始 GPKG 中额外的县级要素按
   分级参考 GPKG 的 ``catalog_only.source_fid`` 映射其真实 ``feature_id``，
   并核对代码/名称，避免按行政代码跨年猜测。这些「仅名录」成员保留 8 字段
   与全部原始坐标（原文件几何 NULL 时保持 ``geometry=None``），只能按明确
   请求查取，不作默认地图/编辑/已核实边界；HTTP 顶层 ``catalogueOnlyIds``
   （未命中为空数组）列出其 featureId 并附 warning。云与分片脚本复用
   ``catalogue_only_feature_ids`` 保持同一判定。
3. 仍无法确证身份的少量原始要素（例如 1995–1999 R2 中目录未收录的行）
   不丢弃、不冒充目录 ID，使用基于公开字段与行序的确定性回退 ID。

``load_native_features`` 返回纯原始数据（含已审岛屿修正），不叠加任何本机
协作/拓扑修订；HTTP ``handle`` 在返回前才通过 ``topology.overlay_features``
叠加已审拓扑修订，并附加一般精度/历史参考提示。响应顶层明确 ``year``、
``level``、``province``（仅请求指定时回显 ``featureId``）。有已审修订时必须
核验完整范围的锁定原生基线：旧简化基线锁或不一致基线不叠加（不污染原图），
并在 ``reviewedOverlay``（是否叠加、计数）与 ``warnings``/``precisionNote``
中明确说明差异。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import struct
from contextlib import closing
from pathlib import Path

import catalog
try:
    import catalog_identity
except ImportError:  # 891/b43 local server has no catalog_identity module
    class _CatalogIdentityFallback:
        @staticmethod
        def fixed_fids(year, level, province):
            return ()

        @staticmethod
        def apply_catalog_province_fix(year, level, fid, props):
            return props

    catalog_identity = _CatalogIdentityFallback()

API_PATH = "/api/native-features"
FIRST_YEAR = 1949
LAST_YEAR = 2026
GRADED_FIRST_YEAR = 1949
GRADED_LAST_YEAR = 1979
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
# 目录 feature.properties 在 1980–1989 把已登记覆盖载体（identity.isCarrier=True，
# 源 GPKG is_carrier=1 / early_status=coverage_carrier）的 kind 置为空串。
# 公开投影只在“kind 为空且目录身份明确标记载体”时恢复源分类列“覆盖载体”；
# 不按名称推断，不改正常行政单位，也不改变目录原始载荷。
CARRIER_KIND = "覆盖载体"


def _registered_carrier(props):
    identity = props.get("identity") if isinstance(props, dict) else None
    return isinstance(identity, dict) and identity.get("isCarrier") is True


def _public_kind(props):
    kind = props.get("kind")
    if (kind is None or not str(kind).strip()) and _registered_carrier(props):
        return CARRIER_KIND
    return kind

_YEAR_RE = re.compile(r"^[0-9]{4}$")
_PROVINCE_RE = re.compile(r"^[0-9]{6}$")
_FEATURE_ID_RE = re.compile(r"^[^\s\x00-\x1f\x7f]{1,256}$")
_ENVELOPE_SIZES = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}


# ---------------------------------------------------------------------------
# 参数、路径与只读连接
# ---------------------------------------------------------------------------


def _normalize_year(year):
    if isinstance(year, bool):
        raise ValueError("year 必须是 1949 至 2026 的四位年份")
    if isinstance(year, str):
        if not _YEAR_RE.fullmatch(year):
            raise ValueError("year 必须是 1949 至 2026 的四位年份")
        year = int(year)
    if not isinstance(year, int) or not FIRST_YEAR <= year <= LAST_YEAR:
        raise ValueError("year 必须是 1949 至 2026 的四位年份")
    return year


def _normalize_level(level):
    if level not in LEVELS:
        raise ValueError("level 必须是 province、prefecture 或 county")
    return level


def _normalize_province(province):
    if not isinstance(province, str):
        raise ValueError("province 必须是六位省级代码，或 all")
    if province == "all":
        return province
    if not _PROVINCE_RE.fullmatch(province):
        raise ValueError("province 必须是六位省级代码，或 all")
    return province


def _normalize_feature_id(feature_id):
    if feature_id is None:
        return None
    if not isinstance(feature_id, str) or not _FEATURE_ID_RE.fullmatch(feature_id):
        raise ValueError("featureId 参数无效")
    return feature_id


def _connect_ro(path):
    resolved = Path(path).resolve()
    uri = resolved.as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _resolve_gpkg(year):
    """与 catalog 相同的年度源解析规则（1995–1999 优先 R2）。"""
    return catalog._resolve_gpkg(year)


def _resolve_source(year):
    """返回 (原始/已审修正 GPKG 路径, version)；缺失返回 (None, None)。"""
    path, version = _resolve_gpkg(year)
    if path is None:
        return None, None
    overlay = catalog._load_island_overlay(year, path, version)
    if overlay is not None:
        import island_overlay

        path, version = island_overlay.resolve_download(overlay, year, path, version)
    return path, version


# ---------------------------------------------------------------------------
# 文本与目录/分级参考映射
# ---------------------------------------------------------------------------


def _plain_text(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return ""
        if value.is_integer():
            return str(int(value))
        return repr(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value
    return str(value)


def _parse_catalog_props(feature_id, year, level, raw_props):
    if not isinstance(feature_id, str) or not feature_id:
        return None
    try:
        props = json.loads(raw_props) if isinstance(raw_props, str) else raw_props
    except (TypeError, ValueError):
        return None
    if not isinstance(props, dict):
        return None
    if props.get("featureId") not in (None, feature_id):
        return None
    if props.get("year") not in (None, year):
        return None
    if props.get("level") not in (None, level):
        return None
    out = {field: props.get(field) for field in PROPERTY_FIELDS}
    out["featureId"] = feature_id
    out["level"] = level
    out["year"] = year
    out["kind"] = _public_kind(props)
    return out


def _catalog_identity_matches(props, row):
    """核对目录 fid 绑定的原始行与目录属性是否同一要素（防错挂）。

    只在双方都提供且不同的名称/区划码上判冲突；原图空白编码由目录补码
    （如 1980 年覆盖载体）视为可解释，不判错挂。省码由目录规范化，不在此处
    约束，避免把既有省码约定误判成错挂。
    """
    raw_name = _plain_text(row.get("_name"))
    raw_code = _plain_text(row.get("_code"))
    cat_name = _plain_text(props.get("name"))
    cat_code = _plain_text(props.get("code"))
    if cat_name and raw_name and cat_name != raw_name:
        return False
    if cat_code and raw_code and cat_code != raw_code:
        return False
    return True


def _catalog_scope_map(conn, year, level, province):
    """按 fid -> 白名单属性 读取目录；不读取目录几何。"""
    if province == "all":
        rows = conn.execute(
            "SELECT fid, feature_id, properties FROM feature WHERE year=? AND level=?",
            (year, level),
        )
    else:
        extra = sorted(catalog_identity.fixed_fids(year, level, province))
        if extra:
            marks = ",".join(["?"] * len(extra))
            rows = conn.execute(
                "SELECT fid, feature_id, properties FROM feature "
                f"WHERE year=? AND level=? AND (province=? OR fid IN ({marks}))",
                (year, level, province, *extra),
            )
        else:
            rows = conn.execute(
                "SELECT fid, feature_id, properties FROM feature "
                "WHERE year=? AND level=? AND province=?",
                (year, level, province),
            )
    result = {}
    for row in rows:
        props = _parse_catalog_props(row["feature_id"], year, level, row["properties"])
        if props is None:
            continue
        try:
            fid = int(row["fid"])
        except (TypeError, ValueError):
            continue
        props = catalog_identity.apply_catalog_province_fix(year, level, fid, props)
        if province != "all" and props.get("provinceCode") != province:
            continue
        if fid in result:
            raise ValueError("目录要素 fid 重复")
        result[fid] = props
    return result


def _catalog_lookup(conn, year, level, feature_id):
    row = conn.execute(
        "SELECT fid, feature_id, properties FROM feature "
        "WHERE year=? AND level=? AND feature_id=?",
        (year, level, feature_id),
    ).fetchone()
    if row is None:
        return None
    props = _parse_catalog_props(row["feature_id"], year, level, row["properties"])
    if props is None:
        return None
    try:
        fid = int(row["fid"])
    except (TypeError, ValueError):
        return None
    props = catalog_identity.apply_catalog_province_fix(year, level, fid, props)
    return fid, props


def _is_graded_county(year, level):
    return level == "county" and GRADED_FIRST_YEAR <= year <= GRADED_LAST_YEAR


def _graded_reference_path(year):
    base = getattr(catalog, "GRADED_DIR", None)
    if base is None:
        return None
    path = Path(base) / str(year) / f"T{year}_reference.gpkg"
    return path if path.is_file() else None


def _load_reference_entries(year, feature_id=None):
    """读取 1949–1979 分级参考的 catalog_only 映射（source_fid -> feature_id）。"""
    path = _graded_reference_path(year)
    if path is None:
        return {}
    try:
        conn = _connect_ro(path)
    except (OSError, sqlite3.Error):
        return {}
    try:
        columns = {row[1] for row in conn.execute('PRAGMA table_info("catalog_only")')}
        if not {"source_fid", "feature_id"} <= columns:
            return {}
        select = ["source_fid", "feature_id"]
        for name in ("code", "name"):
            select.append(name if name in columns else f"NULL AS {name}")
        where, params = [], []
        if "level" in columns:
            where.append("level = ?")
            params.append("county")
        if "year" in columns:
            where.append("year = ?")
            params.append(year)
        if feature_id is not None:
            where.append("feature_id = ?")
            params.append(feature_id)
        sql = "SELECT " + ", ".join(select) + ' FROM "catalog_only"'
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    result = {}
    for row in rows:
        try:
            fid = int(row["source_fid"])
        except (TypeError, ValueError):
            continue
        value = row["feature_id"]
        if not isinstance(value, str) or not value:
            continue
        entry = {"featureId": value, "code": row["code"], "name": row["name"]}
        if fid in result:
            result[fid] = None
        else:
            result[fid] = entry
    return result


def _reference_feature_id(entry, raw_code, raw_name):
    if not isinstance(entry, dict):
        return None
    fid = entry.get("featureId")
    if not isinstance(fid, str) or not fid:
        return None
    ref_code = _plain_text(entry.get("code"))
    ref_name = _plain_text(entry.get("name"))
    if ref_code and ref_code != raw_code:
        return None
    if ref_name and ref_name != raw_name:
        return None
    return fid


# ---------------------------------------------------------------------------
# 原始 GPKG 读取与几何解析
# ---------------------------------------------------------------------------


def _table_columns(conn, table):
    return [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]


def _column_info(conn, year, level):
    table = f"T{year}_{level}"
    columns = _table_columns(conn, table)
    if not columns:
        raise ValueError(f"GPKG 缺少图层 {table}")

    def pick(candidates, required=False):
        for name in candidates:
            if name in columns:
                return name
        if required:
            raise ValueError(f"图层 {table} 缺少必需字段")
        return None

    if level == "province":
        code_col = pick(("省级码",), True)
        name_col = pick(("省",), True)
        kind_col = pick(("省类型",))
        pcode_col = pick(("省级码",), True)
        pname_col = pick(("省级", "省"), True)
    else:
        code_col = pick(("区划码", "县级码", "地级码"), True)
        name_col = pick(("地名", "县级", "地级"), True)
        kind_col = pick(("地级类",) if level == "prefecture" else ("县级类",))
        pcode_col = pick(("省级码", "code_1"), True)
        pname_col = pick(("省级",), True)

    geom_col = None
    try:
        row = conn.execute(
            "SELECT column_name FROM gpkg_geometry_columns WHERE table_name=?",
            (table,),
        ).fetchone()
        if row is not None:
            geom_col = row[0]
    except sqlite3.Error:
        geom_col = None
    if geom_col not in columns:
        geom_col = "geom" if "geom" in columns else None
    return {
        "table": table,
        "code": code_col,
        "name": name_col,
        "kind": kind_col,
        "pcode": pcode_col,
        "pname": pname_col,
        "geom": geom_col,
    }


def _ident(name):
    return '"' + str(name).replace('"', '""') + '"'


def _raw_select(info, with_geometry=True):
    fields = [
        "fid",
        f"{_ident(info['code'])} AS _code",
        f"{_ident(info['name'])} AS _name",
        f"{_ident(info['kind'])} AS _kind" if info["kind"] else "NULL AS _kind",
        f"{_ident(info['pcode'])} AS _pcode",
        f"{_ident(info['pname'])} AS _pname",
    ]
    if with_geometry:
        fields.append(
            f"{_ident(info['geom'])} AS _geom" if info["geom"] else "NULL AS _geom"
        )
    return ", ".join(fields)


def _row_dict(row):
    return {
        "fid": int(row["fid"]),
        "_code": row["_code"],
        "_name": row["_name"],
        "_kind": row["_kind"],
        "_pcode": row["_pcode"],
        "_pname": row["_pname"],
        "geom": row["_geom"] if "_geom" in row.keys() else None,
    }


def _scope_clause(info, province, catalog_fids):
    if province == "all":
        return "", []
    clauses = [f"{_ident(info['pcode'])} = ?"]
    params = [province]
    fids = sorted({int(fid) for fid in catalog_fids})
    if fids:
        clauses.append("fid IN (" + ",".join(["?"] * len(fids)) + ")")
        params.extend(fids)
    return "(" + " OR ".join(clauses) + ")", params


def _fetch_raw_one(conn, info, fid):
    sql = f"SELECT {_raw_select(info, True)} FROM {_ident(info['table'])} WHERE fid = ?"
    row = conn.execute(sql, (fid,)).fetchone()
    return None if row is None else _row_dict(row)


def _decode_gpkg_geometry(blob):
    """把 GeoPackage WKB 几何原样解析为 GeoJSON Polygon/MultiPolygon。"""
    if blob is None:
        return None
    if isinstance(blob, memoryview):
        blob = blob.tobytes()
    if not isinstance(blob, (bytes, bytearray)):
        raise ValueError("GPKG 几何不是二进制")
    data = bytes(blob)
    if not data:
        return None
    if len(data) < 8 or data[:2] != b"GP" or data[2] != 0:
        raise ValueError("GPKG 几何头无效")
    flags = data[3]
    if flags & 0x20:
        raise ValueError("不支持扩展 GPKG 几何")
    if flags & 0x10:
        return None
    envelope = (flags >> 1) & 7
    if envelope not in _ENVELOPE_SIZES:
        raise ValueError("GPKG 包围盒类型无效")
    endian = "<" if flags & 1 else ">"
    srs_id = struct.unpack_from(endian + "i", data, 4)[0]
    if srs_id != 4326:
        raise ValueError("原始几何不是 EPSG:4326")
    offset = 8 + _ENVELOPE_SIZES[envelope]
    if offset >= len(data):
        raise ValueError("GPKG 几何被截断")

    def read_polygon(pos, byte_order):
        if pos + 4 > len(data):
            raise ValueError("WKB 环数缺失")
        ring_count = struct.unpack_from(byte_order + "I", data, pos)[0]
        pos += 4
        if ring_count == 0 or ring_count > 100000:
            raise ValueError("WKB 环数无效")
        rings = []
        for _ in range(ring_count):
            if pos + 4 > len(data):
                raise ValueError("WKB 点数缺失")
            point_count = struct.unpack_from(byte_order + "I", data, pos)[0]
            pos += 4
            if point_count < 4 or point_count > 100000000 or pos + point_count * 16 > len(data):
                raise ValueError("WKB 点数无效")
            values = struct.unpack_from(byte_order + str(point_count * 2) + "d", data, pos)
            pos += point_count * 16
            ring = []
            for index in range(0, len(values), 2):
                x = float(values[index])
                y = float(values[index + 1])
                if not (math.isfinite(x) and math.isfinite(y)):
                    raise ValueError("WKB 坐标非有限值")
                if not (-180.0 <= x <= 180.0 and -90.0 <= y <= 90.0):
                    raise ValueError("WKB 坐标超出经纬度范围")
                ring.append([x, y])
            if ring[0] != ring[-1]:
                raise ValueError("WKB 环未闭合")
            rings.append(ring)
        return rings, pos

    def read_wkb(pos):
        if pos + 5 > len(data):
            raise ValueError("WKB 头被截断")
        order = data[pos]
        if order == 1:
            byte_order = "<"
        elif order == 0:
            byte_order = ">"
        else:
            raise ValueError("WKB 字节序无效")
        geom_type = struct.unpack_from(byte_order + "I", data, pos + 1)[0]
        pos += 5
        if geom_type == 3:
            rings, pos = read_polygon(pos, byte_order)
            return "Polygon", rings, pos
        if geom_type == 6:
            if pos + 4 > len(data):
                raise ValueError("WKB 多多边形数量缺失")
            count = struct.unpack_from(byte_order + "I", data, pos)[0]
            pos += 4
            if count == 0 or count > 100000:
                raise ValueError("WKB 多多边形数量无效")
            polygons = []
            for _ in range(count):
                child, rings, pos = read_wkb(pos)
                if child != "Polygon":
                    raise ValueError("多多边形子几何不是面")
                polygons.append(rings)
            return "MultiPolygon", polygons, pos
        raise ValueError("不支持的 WKB 几何类型")

    geom_type, coordinates, end = read_wkb(offset)
    if end != len(data):
        raise ValueError("GPKG 几何尾部存在多余字节")
    if geom_type == "Polygon":
        geometry = {"type": "Polygon", "coordinates": coordinates}
    else:
        geometry = {"type": "MultiPolygon", "coordinates": coordinates}
    empty = True
    if geom_type == "Polygon":
        empty = not coordinates
    else:
        empty = not coordinates or not any(coordinates)
    return None if empty else geometry


def _make_raw_props(row, year, level, feature_id):
    values = {
        "featureId": feature_id,
        "code": _plain_text(row["_code"]),
        "name": _plain_text(row["_name"]),
        "level": level,
        "provinceCode": _plain_text(row["_pcode"]),
        "provinceName": _plain_text(row["_pname"]),
        "year": year,
        "kind": _plain_text(row["_kind"]),
    }
    return {field: values[field] for field in PROPERTY_FIELDS}


def _fallback_feature_id(conn, info, row, year, level):
    """与公开本地 GPKG 导出相同的确定性回退标识（含重复序数）。"""
    code = _plain_text(row["_code"])
    name = _plain_text(row["_name"])
    base = f"ctamap|{year}|{level}|{code}|{name}"
    sql = (
        f"SELECT COUNT(*) FROM {_ident(info['table'])} "
        f"WHERE {_ident(info['code'])} IS ? AND {_ident(info['name'])} IS ? AND fid < ?"
    )
    prior = int(conn.execute(sql, (row["_code"], row["_name"], row["fid"])).fetchone()[0])
    token = base if prior == 0 else f"{base}|{prior}"
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _build_feature(row, props, info):
    geometry = _decode_gpkg_geometry(row["geom"]) if row.get("geom") is not None else None
    if geometry is None:
        info["missingGeometry"] += 1
    return {
        "type": "Feature",
        "properties": {field: props.get(field) for field in PROPERTY_FIELDS},
        "geometry": geometry,
    }


def _ledger(version):
    return {"catalog": 0, "reference": 0, "fallback": 0, "missingGeometry": 0, "version": version}


# ---------------------------------------------------------------------------
# 加载器
# ---------------------------------------------------------------------------


def _load_single(conn, cat, info, year, level, province, feature_id):
    found = _catalog_lookup(cat, year, level, feature_id)
    if found is not None:
        fid, props = found
        if province != "all" and props.get("provinceCode") != province:
            return []
        row = _fetch_raw_one(conn, info, fid)
        if row is None:
            return []
        # 目录 fid 必须确实指向同名同码的原始行；不一致时不冒充目录身份。
        if _catalog_identity_matches(props, row):
            info["catalog"] += 1
            return [_build_feature(row, props, info)]

    if _is_graded_county(year, level):
        entries = _load_reference_entries(year, feature_id)
        for fid, entry in entries.items():
            if not isinstance(entry, dict) or entry.get("featureId") != feature_id:
                continue
            row = _fetch_raw_one(conn, info, fid)
            if row is None:
                return []
            raw_code = _plain_text(row["_code"])
            raw_name = _plain_text(row["_name"])
            if _reference_feature_id(entry, raw_code, raw_name) != feature_id:
                return []
            props = _make_raw_props(row, year, level, feature_id)
            if province != "all" and props.get("provinceCode") != province:
                return []
            info["reference"] += 1
            return [_build_feature(row, props, info)]

    # 回退标识只对未被目录/参考映射的原始行计算；只扫描元数据，命中后再取几何。
    catalog_map = _catalog_scope_map(cat, year, level, province)
    ref_map = _load_reference_entries(year) if _is_graded_county(year, level) else {}
    where, params = _scope_clause(info, province, catalog_map.keys())
    sql = (
        f"SELECT {_raw_select(info, False)} FROM {_ident(info['table'])}"
        + (" WHERE " + where if where else "")
        + " ORDER BY fid"
    )
    for row in conn.execute(sql, params):
        data = _row_dict(row)
        fid = data["fid"]
        if fid in catalog_map:
            continue
        raw_code = _plain_text(data["_code"])
        raw_name = _plain_text(data["_name"])
        if ref_map and _reference_feature_id(ref_map.get(fid), raw_code, raw_name):
            continue
        if _fallback_feature_id(conn, info, data, year, level) != feature_id:
            continue
        full = _fetch_raw_one(conn, info, fid)
        if full is None:
            return []
        props = _make_raw_props(full, year, level, feature_id)
        if province != "all" and props.get("provinceCode") != province:
            return []
        info["fallback"] += 1
        return [_build_feature(full, props, info)]
    return []


def _load_scope(conn, cat, info, year, level, province):
    catalog_map = _catalog_scope_map(cat, year, level, province)
    ref_map = _load_reference_entries(year) if _is_graded_county(year, level) else {}
    global_catalog = None

    def catalog_props_for(fid):
        nonlocal global_catalog
        props = catalog_map.get(fid)
        if props is not None:
            return props
        if global_catalog is None:
            global_catalog = _catalog_scope_map(cat, year, level, "all")
        return global_catalog.get(fid)

    where, params = _scope_clause(info, province, catalog_map.keys())
    sql = (
        f"SELECT {_raw_select(info, True)} FROM {_ident(info['table'])}"
        + (" WHERE " + where if where else "")
        + " ORDER BY fid"
    )
    features = []
    seen = set()
    for row in conn.execute(sql, params):
        data = _row_dict(row)
        fid = data["fid"]
        props = catalog_props_for(fid)
        if props is not None and not _catalog_identity_matches(props, data):
            # 目录 fid 绑到的原始行名称/代码对不上，不能把目录身份错挂到该几何上。
            props = None
        if props is not None:
            source = "catalog"
        else:
            raw_code = _plain_text(data["_code"])
            raw_name = _plain_text(data["_name"])
            ref_id = _reference_feature_id(
                ref_map.get(fid) if ref_map else None, raw_code, raw_name
            )
            if ref_id is not None:
                props = _make_raw_props(data, year, level, ref_id)
                source = "reference"
            else:
                props = _make_raw_props(
                    data,
                    year,
                    level,
                    _fallback_feature_id(conn, info, data, year, level),
                )
                source = "fallback"
        if province != "all" and props.get("provinceCode") != province:
            continue
        feature_id = props.get("featureId")
        if not isinstance(feature_id, str) or not feature_id:
            raise ValueError("要素标识无效")
        if feature_id in seen:
            raise ValueError("要素标识重复")
        seen.add(feature_id)
        info[source] += 1
        features.append(_build_feature(data, props, info))
    return features


def _load_native(year, level, province, feature_id=None):
    year = _normalize_year(year)
    level = _normalize_level(level)
    province = _normalize_province(province)
    feature_id = _normalize_feature_id(feature_id)
    path, version = _resolve_source(year)
    if path is None:
        raise FileNotFoundError(f"未找到 {year} 年的 GPKG 文件")
    info = _ledger(version)
    with closing(_connect_ro(path)) as conn:
        table_info = _column_info(conn, year, level)
        info.update(table_info)
        with closing(_connect_ro(catalog.CATALOG_PATH)) as cat:
            if feature_id is not None:
                features = _load_single(
                    conn, cat, info, year, level, province, feature_id
                )
            else:
                features = _load_scope(conn, cat, info, year, level, province)
    return features, {
        "version": version,
        "fallback": info["fallback"],
        "reference": info["reference"],
        "missingGeometry": sum(1 for feature in features if feature.get("geometry") is None),
    }


def load_native_features(year, level, province, feature_id=None):
    """返回原始精度 ``features`` 列表（纯数据，不叠加本机协作修订）。"""
    features, _info = _load_native(year, level, province, feature_id)
    return features


def catalogue_only_feature_ids(year, level, province="all", feature_id=None):
    """可复用查询：返回范围内「仅名录」(分级参考) 成员的 featureId 列表。

    仅 1949–1979 年县级存在分级参考 ``catalog_only`` 成员：它们不在目录
    ``feature`` 表中，接口按参考 ``source_fid`` 确证身份后返回原始几何。
    这些要素只能按用户明确请求查取（原始坐标原样保留，原文件 NULL 也如实为
    ``geometry=None``），不应静默进入默认地图、编辑或当作已核实边界。
    判定逻辑与 ``_load_scope``/``_load_single`` 的 reference 分支一致，供云
    导出与分片脚本复用，返回按原图 fid 顺序排列的 featureId 字符串列表。
    """
    year = _normalize_year(year)
    level = _normalize_level(level)
    province = _normalize_province(province)
    feature_id = _normalize_feature_id(feature_id)
    if not _is_graded_county(year, level):
        return []
    ref_map = _load_reference_entries(year)
    if not ref_map:
        return []
    path, _version = _resolve_source(year)
    if path is None:
        raise FileNotFoundError(f"未找到 {year} 年的 GPKG 文件")
    result = []
    with closing(_connect_ro(path)) as conn:
        info = _column_info(conn, year, level)
        with closing(_connect_ro(catalog.CATALOG_PATH)) as cat:
            scoped_catalog = _catalog_scope_map(cat, year, level, province)
            all_catalog = (
                scoped_catalog
                if province == "all"
                else _catalog_scope_map(cat, year, level, "all")
            )
        where, params = _scope_clause(info, province, scoped_catalog.keys())
        sql = (
            f"SELECT {_raw_select(info, False)} FROM {_ident(info['table'])}"
            + (" WHERE " + where if where else "")
            + " ORDER BY fid"
        )
        for row in conn.execute(sql, params):
            data = _row_dict(row)
            fid = data["fid"]
            # 目录身份优先；其余行才可能是分级参考的仅名录成员。
            if fid in all_catalog:
                continue
            ref_id = _reference_feature_id(
                ref_map.get(fid),
                _plain_text(data["_code"]),
                _plain_text(data["_name"]),
            )
            if ref_id is None:
                continue
            if province != "all" and _plain_text(data["_pcode"]) != province:
                continue
            if feature_id is not None and ref_id != feature_id:
                continue
            result.append(ref_id)
    return result


# ---------------------------------------------------------------------------
# 已审拓扑修订叠加与 HTTP 处理
# ---------------------------------------------------------------------------


def _project_reviewed_features(items, province, feature_id):
    result = []
    seen = set()
    for feature in items:
        if not isinstance(feature, dict) or feature.get("type") != "Feature":
            continue
        props = feature.get("properties")
        if not isinstance(props, dict):
            continue
        if feature_id is not None and props.get("featureId") != feature_id:
            continue
        if province != "all" and props.get("provinceCode") != province:
            continue
        clean = {field: props.get(field) for field in PROPERTY_FIELDS}
        fid = clean.get("featureId")
        if not isinstance(fid, str) or not fid:
            continue
        if fid in seen:
            raise ValueError("要素标识重复")
        seen.add(fid)
        result.append(
            {
                "type": "Feature",
                "properties": clean,
                "geometry": feature.get("geometry"),
            }
        )
    return result


def _reviewed_row_count(scope):
    import topology

    path = topology.proposals.db_path()
    if not path.is_file():
        return 0
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    ) as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='local_topology_features'"
        ).fetchone()
        if not exists:
            return 0
        row = db.execute(
            "SELECT COUNT(*) FROM local_topology_features "
            "WHERE year=? AND level=? AND province=?",
            scope,
        ).fetchone()
    return int(row[0]) if row else 0


def _overlay_reviewed(year, level, province, feature_id, features):
    """叠加已审拓扑修订；有修订时必须核验完整范围的锁定原生基线。

    单区/单要素查询不能拿子集摘要去比锁；旧简化基线锁与原图冲突时都不能
    污染原精度视图，只返回原图并在 report/warnings 中明确说明。
    """
    import topology

    scope_province = "all" if level == "province" else province
    scope = (year, level, scope_province)
    report = {"applied": False, "status": "none", "count": 0, "scopeCount": 0}

    scope_count = _reviewed_row_count(scope)
    report["scopeCount"] = scope_count
    if scope_count == 0:
        return _project_reviewed_features(features, province, feature_id), report

    # 有已审修订：按完整拓扑范围解析锁定基线（不能只用请求子集的摘要）。
    try:
        resolved_base, precision = topology._resolve_base(scope)
    except FileExistsError:
        report["status"] = "conflict"
        return _project_reviewed_features(features, province, feature_id), report

    if precision != topology.NATIVE_PRECISION:
        # 旧简化基线锁：不在原始精度视图上叠加这些已审几何。
        report["status"] = "legacy"
        report["legacySource"] = "legacy"
        return _project_reviewed_features(features, province, feature_id), report

    try:
        overlaid_full = topology.overlay_features(
            year,
            level,
            scope_province,
            resolved_base,
            include_version=False,
            validate_base=True,
        )
    except FileExistsError:
        report["status"] = "conflict"
        return _project_reviewed_features(features, province, feature_id), report

    projected = _project_reviewed_features(overlaid_full, province, feature_id)
    base_by_id = {f["properties"]["featureId"]: f for f in resolved_base}
    over_by_id = {f["properties"]["featureId"]: f for f in overlaid_full}
    changed = 0
    for fid in set(base_by_id) | set(over_by_id):
        if base_by_id.get(fid) == over_by_id.get(fid):
            continue
        ref = over_by_id.get(fid) or base_by_id.get(fid)
        props = ref.get("properties", {}) if isinstance(ref, dict) else {}
        if feature_id is not None and props.get("featureId") != feature_id:
            continue
        if province != "all" and props.get("provinceCode") != province:
            continue
        changed += 1
    report["applied"] = changed > 0
    report["status"] = "applied"
    report["count"] = changed
    return projected, report


def _error(handler, status, message):
    catalog._send_json(handler, status, {"error": message})
    return True


def _handle_gpkg(handler, query=None, *args):
    """处理 /api/native-features；写入响应并返回 True。"""
    if args:
        query = args[0] if len(args) == 1 else None
    if not isinstance(query, dict):
        query = {}

    address = getattr(handler, "client_address", None)
    if address is not None and not catalog._is_local(handler):
        return _local_gpkg_error_response(handler, 403, "forbidden", "仅允许本机回环访问")
    method = getattr(handler, "command", "GET")
    if method != "GET":
        return _local_gpkg_error_response(handler, 405, "method_not_allowed", "仅支持 GET 请求")

    year = catalog._parse_year(query)
    if year is None:
        return _local_gpkg_error_response(handler, 400, "invalid_request", "year 必须是 1949 至 2026 的四位年份")
    level = catalog._q(query, "level")
    if level not in LEVELS:
        return _local_gpkg_error_response(handler, 400, "invalid_request", "level 必须是 province、prefecture 或 county")
    province = catalog._q(query, "province")
    if province is None or province == "":
        return _local_gpkg_error_response(handler, 400, "invalid_request", "缺少 province 参数")
    if province != "all" and not _PROVINCE_RE.fullmatch(province):
        return _local_gpkg_error_response(handler, 400, "invalid_request", "province 必须是六位省级代码，或 all")
    if level != "province" and province == "all":
        return _local_gpkg_error_response(
            handler, 400, "invalid_request", "全国地级/县级原始精度范围过大，请指定六位省级代码"
        )
    feature_id = catalog._q(query, "featureId")
    if feature_id is not None and not _FEATURE_ID_RE.fullmatch(feature_id):
        return _local_gpkg_error_response(handler, 400, "invalid_request", "featureId 参数无效")

    try:
        features, info = _load_native(year, level, province, feature_id)
    except FileNotFoundError:
        return _local_gpkg_error_response(handler, 404, "not_found", f"未找到 {year} 年的 GPKG 文件")
    except (OSError, ValueError, sqlite3.Error, RuntimeError):
        return _local_gpkg_error_response(handler, 503, "unavailable", "原始年度数据暂不可用")

    try:
        features, overlay_report = _overlay_reviewed(
            year, level, province, feature_id, features
        )
    except (OSError, ValueError, sqlite3.Error, RuntimeError, ImportError):
        return _local_gpkg_error_response(handler, 503, "unavailable", "已审核修订暂不可用")

    historical = GRADED_FIRST_YEAR <= year <= GRADED_LAST_YEAR
    warnings = []
    if historical:
        warnings.append(
            "1949–1979 年原始资料为历史分级参考，部分边界或位置可能不可靠，仅作浏览参考。"
        )
    if overlay_report.get("status") == "legacy":
        warnings.append(
            "已审核拓扑修订基于旧简化底图基线，未叠加到原始精度视图；请在旧来源查看。"
        )
    elif overlay_report.get("status") == "conflict":
        warnings.append(
            "已审核拓扑修订的底图基线不一致，未叠加到原始精度视图。"
        )
    if info.get("fallback"):
        warnings.append(
            f"{info['fallback']} 个要素未匹配到目录真实标识，使用确定性回退标识。"
        )
    missing_geometry = sum(1 for feature in features if feature.get("geometry") is None)
    if missing_geometry:
        warnings.append(
            f"{missing_geometry} 个要素在原始 GPKG 中无几何（原文件 NULL/空，未用简化几何补齐）。"
        )
    try:
        catalogue_ids = catalogue_only_feature_ids(year, level, province, feature_id)
    except (OSError, ValueError, sqlite3.Error, RuntimeError):
        return _local_gpkg_error_response(handler, 503, "unavailable", "原始年度数据暂不可用")
    returned_ids = {feature["properties"]["featureId"] for feature in features}
    catalogue_ids = [fid for fid in catalogue_ids if fid in returned_ids]
    if catalogue_ids:
        warnings.append(
            f"{len(catalogue_ids)} 个要素属于仅名录（分级参考）成员，原始坐标仅供明确查取，"
            "不应静默进入默认地图、编辑或作为已核实边界。"
        )
    if overlay_report.get("applied"):
        precision_note = (
            f"几何取自年度原始精度 GPKG，其中 {overlay_report['count']} 个要素已叠加"
            "已审核拓扑修订，其几何与原始 GPKG 不同；其余要素保留全部顶点、未简化，"
            "不代表法定测绘精度。"
        )
    else:
        precision_note = (
            "几何直接取自年度原始精度 GPKG，保留全部顶点、未简化，不代表法定测绘精度。"
        )
    contract = _local_gpkg_contract()
    payload = {
        "type": "FeatureCollection",
        "year": year,
        "level": level,
        "province": province,
        "precision": "native",
        "features": features,
        "catalogueOnlyIds": catalogue_ids,
        "reviewedOverlay": overlay_report,
        "historicalReference": historical,
        "precisionNote": precision_note,
        "warnings": warnings,
        **_local_gpkg_contract_payload(contract),
    }
    if feature_id is not None:
        payload["featureId"] = feature_id
    _root_send_json(handler, 200, payload, contract)
    return True



# ---------------------------------------------------------------------------
# Local native root contract (same index/meta/partial contract as cloud module)
# ---------------------------------------------------------------------------

ROOT_ENV = "CTAMAP_NATIVE_ROOT"
ROOT_PREVIEW_ENV = "CTAMAP_NATIVE_PREVIEW_ROOT"
ROOT_PREFIX = "native-features/"
ROOT_FORMAT = "ctamap-native-features"
ROOT_MANIFEST_KEY = ".native-features-manifest.json"
ROOT_FULL_SCOPE_REGISTRY_KEY = ".native-features-full-scope-registry.json"
ROOT_FULL_SCOPE_REGISTRY_SCHEMA = "ctamap-native-full-scope-registry-v1"
ROOT_FULL_REGISTRY_ENV = "NATIVE_FULL_SCOPE_REGISTRY_SHA256"
ROOT_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
ROOT_MAX_INDEX_BYTES = 512 * 1024
ROOT_MAX_MANIFEST_BYTES = 16 * 1024 * 1024
ROOT_MAX_SCOPE_REGISTRY_BYTES = 8 * 1024 * 1024
ROOT_MAX_SHARD_BYTES = 8 * 1024 * 1024
ROOT_MAX_CHUNK_BYTES = 8 * 1024 * 1024
ROOT_MAX_SCOPE_INDEX_BYTES = 4 * 1024 * 1024

# Incremental native-feature update chain (same object contract as
# cloud/native-feature-updates.mjs). Local root reads consume only the immutable
# current -> version -> manifest -> patch graph; base root objects stay read-only.
ROOT_UPDATE_SCHEMA = "ctamap-native-feature-updates-v1"
ROOT_UPDATE_MANIFEST_SCHEMA = "ctamap-native-feature-update-manifest-v1"
ROOT_PATCH_SCHEMA = "ctamap-native-feature-patch-v1"
ROOT_PATCH_SCHEMA_V2 = "ctamap-native-feature-patch-v2"
# v2 schema is ported for parity only; production v2 is not authorized. Keep off.
ROOT_UPDATE_ALLOW_PATCH_V2 = False
ROOT_UPDATE_PREFIX = "native-features/updates/"
ROOT_PATCH_PREFIX = "native-features/patches/"
ROOT_UPDATE_LIMITS = {
    "maxCurrentBytes": 512 * 1024,
    "maxVersionBytes": 512 * 1024,
    "maxManifestBytes": 4 * 1024 * 1024,
    "maxPatchBytes": 8 * 1024 * 1024,
    "maxPatchEntries": 20000,
}
ROOT_UPDATE_PUBLIC_FIELDS = PROPERTY_FIELDS
ROOT_UPDATE_V2_PATCH_TOP_KEYS = (
    "schema", "sourceTable", "year", "level", "featureId", "baseVersion",
    "sourceFid", "baseFeatureSha256", "from", "to",
)
ROOT_UPDATE_V2_SIDE_KEYS = (
    "provinceCode", "bbox", "featureSha256", "geometrySha256", "geometryBytes",
    "geometryEncoding", "geometryPrecision", "geometryCrs",
)
ROOT_UPDATE_V2_TO_KEYS = ROOT_UPDATE_V2_SIDE_KEYS + ("feature",)
ROOT_UPDATE_SOURCE_TABLE_RE = re.compile(r"^T([0-9]{4})_(province|prefecture|county)$")
ROOT_UPDATE_MANIFEST_KEY_RE = re.compile(
    r"^native-features/updates/manifests/([0-9]{4})/(province|prefecture|county)/([0-9a-f]{64})\.json$"
)
ROOT_UPDATE_PATCH_KEY_RE = re.compile(
    r"^native-features/patches/([0-9]{4})/(province|prefecture|county)/([0-9a-f]{64})\.json$"
)
ROOT_UPDATE_SCOPE_RE = re.compile(r"^([0-9]{4})/(province|prefecture|county)$")
ROOT_UPDATE_FEATURE_ID_MAX = 256
ROOT_UPDATE_GEOMETRY_ENCODING = "geojson"
ROOT_UPDATE_GEOMETRY_PRECISION = "native"
ROOT_UPDATE_GEOMETRY_CRS = "EPSG:4326"
ROOT_UPDATE_NULL_GEOMETRY_SHA = hashlib.sha256(b"null").hexdigest()
ROOT_UPDATE_NULL_GEOMETRY_BYTES = 4


class RootContractError(Exception):
    def __init__(self, status, code, message, context=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.context = context


def _root_fail(status, code, message, context=None):
    raise RootContractError(status, code, message, context)


def _root_sha_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _root_canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def _root_is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _root_read_bytes(root, rel, max_bytes, label, optional=False):
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        _root_fail(503, "corrupt", f"{label}路径无效")
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        _root_fail(503, "corrupt", f"{label}路径无效")
    target = (root / Path(*parts)).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        _root_fail(503, "corrupt", f"{label}路径越界")
    if not target.is_file():
        if optional:
            return None
        return b""
    try:
        size = target.stat().st_size
        if size > max_bytes:
            _root_fail(503, "corrupt", f"{label}体积过大")
        return target.read_bytes()
    except RootContractError:
        raise
    except OSError:
        _root_fail(503, "unavailable", f"{label}暂不可用")


def _root_parse_json(data, label):
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError):
        _root_fail(503, "corrupt", f"{label}格式无效")


def _root_validate_header(data, label):
    if (not isinstance(data, dict) or data.get("schemaVersion") != 1
            or data.get("format") != ROOT_FORMAT or data.get("precision") != "native"
            or data.get("simplified") is not False):
        _root_fail(503, "corrupt", f"{label}无效")


def _root_env_pins(env_name):
    raw = os.environ.get(env_name, "")
    values = raw.split(",")
    return {item.strip().lower() for item in values if ROOT_SHA_RE.fullmatch(item.strip().lower())}


def _root_public_scope(scope):
    if not isinstance(scope, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", scope):
        return "unknown"
    return scope


def _root_public_coverage(coverage):
    if not isinstance(coverage, dict):
        return None
    out = {}
    mode = coverage.get("mode")
    if isinstance(mode, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", mode):
        out["mode"] = mode
    for key in ("complete", "fullCoverage", "notNationwide"):
        if isinstance(coverage.get(key), bool):
            out[key] = coverage[key]
    if isinstance(coverage.get("years"), list):
        out["years"] = sorted({y for y in coverage["years"] if _root_is_int(y)})
    if isinstance(coverage.get("levels"), list):
        out["levels"] = [lv for lv in LEVELS if lv in coverage["levels"]]
    if isinstance(coverage.get("provinces"), list):
        out["provinces"] = sorted({c for c in coverage["provinces"]
                                   if isinstance(c, str) and _PROVINCE_RE.fullmatch(c)})
    if isinstance(coverage.get("scopeIds"), list):
        valid = []
        for item in coverage["scopeIds"]:
            if (isinstance(item, str)
                    and re.fullmatch(r"[0-9]{4}/(?:province|prefecture|county)/(?:all|[0-9]{6})", item)
                    and item not in valid):
                valid.append(item)
        out["scopeIds"] = valid
    if isinstance(coverage.get("completeScopeIds"), list):
        valid = []
        for item in coverage["completeScopeIds"]:
            if (isinstance(item, str)
                    and re.fullmatch(r"[0-9]{4}/province/all", item)
                    and item not in valid):
                valid.append(item)
        out["completeScopeIds"] = valid
    if isinstance(coverage.get("unsupported"), list):
        out["unsupported"] = [
            item for item in coverage["unsupported"][:32]
            if isinstance(item, str) and len(item) <= 120
            and not re.search(r"[/:\\\x00-\x1f\x7f]", item)
        ]
    return out


def _root_public_overlay(overlay):
    if not isinstance(overlay, dict):
        return None
    out = {}
    if isinstance(overlay.get("kind"), str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", overlay["kind"]):
        out["kind"] = overlay["kind"]
    for key in ("notNationwide", "fullDomainExcluded"):
        if isinstance(overlay.get(key), bool):
            out[key] = overlay[key]
    if isinstance(overlay.get("years"), list):
        out["years"] = sorted({y for y in overlay["years"] if _root_is_int(y)})
    if isinstance(overlay.get("levels"), list):
        out["levels"] = [lv for lv in LEVELS if lv in overlay["levels"]]
    if isinstance(overlay.get("compositionPlanSchema"), str) and re.fullmatch(
            r"[A-Za-z0-9._-]{1,128}", overlay["compositionPlanSchema"]):
        out["compositionPlanSchema"] = overlay["compositionPlanSchema"]
    cv = overlay.get("contentVersion")
    if isinstance(cv, (int, float)) and not isinstance(cv, bool):
        out["contentVersion"] = cv
    elif isinstance(cv, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", cv):
        out["contentVersion"] = cv
    return out


def _root_public_baseline(dep):
    if not isinstance(dep, dict):
        return None
    out = {}
    for key in ("stateSha256", "journalSha256"):
        if isinstance(dep.get(key), str) and ROOT_SHA_RE.fullmatch(dep[key]):
            out[key] = dep[key]
    return out or None


def _root_contract_payload(contract):
    if not contract:
        return {}
    # Only the opaque public version and coverage contract cross the public API.
    # Internal root/baseline digests stay server-side; local tooling reads the
    # immutable root files directly to compute pins.
    return {
        "rootVersion": contract.get("versionId"),
        "scope": _root_public_scope(contract.get("scope")),
        "fullCoverage": contract.get("fullCoverage") is True,
        "partial": contract.get("partial") is True,
        "previewOnly": contract.get("mode") == "preview",
        "nationwideForYear": contract.get("fullCoverage") is True and contract.get("nationwideForYear") is True,
        "coverage": _root_public_coverage(contract.get("coverage")),
        "overlay": _root_public_overlay(contract.get("overlay")),
    }


def _root_error_contract_view(contract):
    if not contract:
        return None
    out = dict(contract)
    out["fullCoverage"] = False
    out["partial"] = True
    out["nationwideForYear"] = False
    return out


def _root_contract_headers(contract):
    if not contract:
        return {}
    nationwide = contract.get("fullCoverage") is True and contract.get("nationwideForYear") is True
    def clean(value):
        return re.sub(r"[^\x21-\x7e]", "_", str("" if value is None else value))
    return {
        "X-CTAmap-Root-Version": clean(contract.get("versionId")),
        "X-CTAmap-Data-Scope": clean(_root_public_scope(contract.get("scope"))),
        "X-CTAmap-Full-Coverage": "true" if contract.get("fullCoverage") is True else "false",
        "X-CTAmap-Partial-Coverage": "true" if contract.get("partial") is True else "false",
        "X-CTAmap-Nationwide-For-Year": "true" if nationwide else "false",
    }


def _root_send_json(handler, status, payload, contract=None, extra_headers=None):
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {}
    headers.update(_root_contract_headers(contract))
    headers.update(extra_headers or {})
    try:
        handler.send_response(status)
    except (BrokenPipeError, ConnectionResetError):
        return True
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    for name, value in headers.items():
        handler.send_header(name, value)
    handler.end_headers()
    if getattr(handler, "command", "GET") != "HEAD":
        try:
            handler.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass
    return True


def _root_error_response(handler, status, code, message, contract=None):
    error_contract = _root_error_contract_view(contract)
    payload = {
        "error": message,
        "code": code,
        "precision": "native",
        **_root_contract_payload(error_contract),
    }
    return _root_send_json(handler, status, payload, error_contract)


# ---------------------------------------------------------------------------
# Local GPKG source response contract
# ---------------------------------------------------------------------------
# When no immutable native root is configured the server reads annual GPKGs
# directly. That source is intentionally NOT a cloud full-root contract: it
# never claims fullCoverage=true / partial=false. It still publishes the same
# versioned contract fields Atlas/Compare/Editor validate on both meta and
# FeatureCollection responses, including the scopes for which a nationwide
# province=all response is complete. Without those fields Atlas fails closed
# and renders the rejected native frame as 0 units.
LOCAL_GPKG_ROOT_VERSION = "local-gpkg"
LOCAL_GPKG_SCOPE = "local-gpkg"
LOCAL_GPKG_COVERAGE_MODE = "local-gpkg-source"


def _local_gpkg_coverage():
    return {
        "mode": LOCAL_GPKG_COVERAGE_MODE,
        "complete": False,
        "fullCoverage": False,
        "notNationwide": True,
        # Local annual GPKG sources serve complete province-level nationwide
        # scopes for every supported year; nation-level prefecture/county
        # requests remain refused by the handler and are never declared here.
        "completeScopeIds": [
            f"{year}/province/all" for year in range(FIRST_YEAR, LAST_YEAR + 1)
        ],
    }


def _local_gpkg_contract():
    return {
        "mode": LOCAL_GPKG_SCOPE,
        "scope": LOCAL_GPKG_SCOPE,
        "fullCoverage": False,
        "partial": True,
        "previewOnly": False,
        "nationwideForYear": False,
        "coverage": _local_gpkg_coverage(),
        "overlay": None,
        "versionId": LOCAL_GPKG_ROOT_VERSION,
        "rootIndexSha256": None,
        "manifestSha256": None,
        "fullScopeRegistrySha256": None,
        "baselineDependency": None,
    }


def _local_gpkg_contract_payload(contract=None):
    return _root_contract_payload(contract or _local_gpkg_contract())


def _local_gpkg_error_response(handler, status, code, message, contract=None):
    error_contract = _root_error_contract_view(contract or _local_gpkg_contract())
    payload = {
        "error": message,
        "code": code,
        "precision": "native",
        **_root_contract_payload(error_contract),
    }
    return _root_send_json(handler, status, payload, error_contract)


def _root_dir_from_env():
    raw = os.environ.get(ROOT_ENV, "")
    used_env = ROOT_ENV
    if not raw or not raw.strip():
        raw = os.environ.get(ROOT_PREVIEW_ENV, "")
        used_env = ROOT_PREVIEW_ENV
    if not raw or not raw.strip():
        return None
    root = Path(raw.strip()).expanduser().resolve()
    if not root.is_dir():
        _root_fail(503, "unavailable", f"{used_env} 不是有效目录")
    return root


def _root_derive_coverage(root, manifest, mode, overlay):
    source = root.get("coverage") if isinstance(root.get("coverage"), dict) and root.get("coverage") else None
    if source is None:
        source = manifest.get("coverage") if isinstance(manifest, dict) and isinstance(manifest.get("coverage"), dict) else {}
    cov = dict(source or {})
    ov = overlay if isinstance(overlay, dict) else {}
    if mode == "overlay":
        if not isinstance(cov.get("years"), list) and isinstance(ov.get("years"), list):
            cov["years"] = ov["years"]
        if not isinstance(cov.get("levels"), list) and isinstance(ov.get("levels"), list):
            cov["levels"] = ov["levels"]
        cov["mode"] = cov.get("mode") or "five-prefecture-layer-overlay"
        cov["complete"] = False
        cov["fullCoverage"] = False
        cov["notNationwide"] = True
    elif mode == "preview":
        cov["mode"] = cov.get("mode") or root.get("scope") or "narrow-preview-only"
        cov["complete"] = False
        cov["fullCoverage"] = False
        cov["notNationwide"] = True
    elif mode == "legacy-local":
        cov["mode"] = "legacy-local-only"
        cov["complete"] = False
        cov["fullCoverage"] = False
        cov["notNationwide"] = True
        if not isinstance(cov.get("years"), list):
            cov["years"] = sorted(int(y) for y in (root.get("years") or {}).keys() if str(y).isdigit())
    elif mode == "full":
        cov["mode"] = cov.get("mode") or "full"
        cov["complete"] = True
        cov["fullCoverage"] = True
        cov["notNationwide"] = False
        if not isinstance(cov.get("years"), list):
            cov["years"] = list(range(FIRST_YEAR, LAST_YEAR + 1))
    return cov


def _root_contract_context(root, root_sha, manifest, manifest_sha, **options):
    mode = options["mode"]
    scope = options["scope"]
    full = options.get("fullCoverage") is True
    overlay = options.get("overlay")
    coverage = options.get("coverage")
    if coverage is None:
        coverage = _root_derive_coverage(root, manifest, mode, overlay)
    partial = mode in ("overlay", "preview", "legacy-local") or not full
    baseline = manifest.get("baselineDependency") if isinstance(manifest, dict) else None
    return {
        "mode": mode,
        "scope": scope,
        "fullCoverage": full,
        "partial": partial,
        "previewOnly": mode == "preview",
        "nationwideForYear": False,
        "coverage": coverage,
        "overlay": overlay,
        "versionId": options["versionId"],
        "rootIndexKey": ROOT_PREFIX + "index.json",
        "rootIndexSha256": root_sha,
        "manifestKey": ROOT_MANIFEST_KEY if manifest is not None else None,
        "manifestSha256": manifest_sha,
        "fullScopeRegistrySha256": options.get("fullScopeRegistrySha256"),
        "baselineDependency": baseline,
    }


def _root_unsupported_context(root, manifest, manifest_sha, root_sha, version_id):
    root_scope = root.get("scope") if isinstance(root.get("scope"), str) else None
    man_scope = manifest.get("scope") if isinstance(manifest, dict) and isinstance(manifest.get("scope"), str) else None
    root_overlay = root.get("overlay") if isinstance(root.get("overlay"), dict) else None
    man_overlay = manifest.get("overlay") if isinstance(manifest, dict) and isinstance(manifest.get("overlay"), dict) else None
    overlay_intent = (root_scope == "five-prefecture-layer-overlay"
                      or (root_overlay or {}).get("notNationwide") is True
                      or man_scope == "five-prefecture-layer-overlay"
                      or (man_overlay or {}).get("notNationwide") is True)
    base_cov = root.get("coverage") if isinstance(root.get("coverage"), dict) else (
        manifest.get("coverage") if isinstance(manifest, dict) and isinstance(manifest.get("coverage"), dict) else {})
    coverage = dict(base_cov)
    coverage["mode"] = coverage.get("mode") or ("five-prefecture-layer-overlay" if overlay_intent else "rejected-partial")
    coverage["complete"] = False
    coverage["fullCoverage"] = False
    coverage["notNationwide"] = True
    return _root_contract_context(
        root, root_sha, manifest, manifest_sha,
        mode="overlay" if overlay_intent else "rejected",
        scope="five-prefecture-layer-overlay" if overlay_intent else (root_scope or man_scope or "unknown"),
        fullCoverage=False,
        overlay=root_overlay or man_overlay,
        coverage=coverage,
        versionId=version_id,
    )


def _root_expected_years():
    return [str(y) for y in range(FIRST_YEAR, LAST_YEAR + 1)]


def _root_validate_full_basics(root, manifest, coverage, error_ctx):
    def fail_full(message):
        _root_fail(503, "incomplete_full_coverage", message, error_ctx("incomplete-full-coverage"))
    expected_years = _root_expected_years()
    def same_years(value):
        return isinstance(value, list) and [str(x) for x in value] == expected_years
    def same_levels(value):
        return isinstance(value, list) and list(value) == list(LEVELS)
    def check_cov(value, label):
        if not isinstance(value, dict):
            return
        if value.get("complete") is False or value.get("fullCoverage") is False or value.get("notNationwide") is True:
            fail_full(f"{label} 声明局部/非全国覆盖，不能作为完整根")
        if isinstance(value.get("years"), list) and not same_years(value["years"]):
            fail_full(f"{label} 年份集合未覆盖现有配置全部年份")
        if isinstance(value.get("levels"), list):
            if len(value["levels"]) != len(LEVELS) or any(lv not in value["levels"] for lv in LEVELS):
                fail_full(f"{label} 层级集合未覆盖现有配置全部层级")
    check_cov(root.get("coverage"), "根索引 coverage")
    if isinstance(root.get("coverage"), dict) and isinstance(manifest.get("coverage"), dict):
        if _root_canonical(root["coverage"]) != _root_canonical(manifest["coverage"]):
            _root_fail(503, "corrupt", "根索引与总清单 coverage 标记不一致", error_ctx("coverage-mismatch"))
    check_cov(manifest.get("coverage"), "总清单 coverage")
    root_years = root.get("years") if isinstance(root.get("years"), dict) else {}
    if not same_years(sorted(root_years.keys())):
        fail_full("完整根必须登记现有配置全部年份索引，不能将有限年份样本标为全国")
    if not same_years(manifest.get("years")):
        fail_full("完整根总清单 years 未覆盖现有配置全部年份")
    if not same_levels(manifest.get("levels")):
        fail_full("完整根总清单 levels 未覆盖现有配置全部层级")
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        fail_full("完整根总清单缺少 files 索引登记")
    registered = {}
    total_bytes = 0
    shard_count = 0
    scope_count = 0
    for item in files:
        if (not isinstance(item, dict) or not isinstance(item.get("key"), str)
                or not item["key"].startswith(ROOT_PREFIX)
                or not _root_is_int(item.get("bytes")) or item["bytes"] < 1
                or not isinstance(item.get("sha256"), str) or not ROOT_SHA_RE.fullmatch(item["sha256"])
                or item["key"] in registered):
            fail_full("完整根总清单 files 登记无效或重复")
        key = item["key"]
        registered[key] = item
        total_bytes += item["bytes"]
        if "/shards/" in key or "/chunks/" in key:
            shard_count += 1
        if "/scopes/" in key:
            scope_count += 1
    if (manifest.get("shardCount") != shard_count or manifest.get("scopeCount") != scope_count
            or manifest.get("totalBytes") != total_bytes):
        fail_full("完整根总清单 shardCount/scopeCount/totalBytes 与 files 登记不一致")
    root_key = ROOT_PREFIX + "index.json"
    root_record = registered.get(root_key)
    entry_index = manifest.get("entryIndex") if isinstance(manifest.get("entryIndex"), dict) else {}
    if not root_record or root_record.get("bytes") != entry_index.get("bytes") or root_record.get("sha256") != entry_index.get("sha256"):
        fail_full("完整根总清单 files 缺少根索引登记")
    for year in expected_years:
        entry = root_years.get(year)
        year_key = f"{ROOT_PREFIX}index/{year}.json"
        if (not isinstance(entry, dict) or entry.get("key") != year_key
                or not _root_is_int(entry.get("bytes")) or entry["bytes"] < 1
                or entry["bytes"] > ROOT_MAX_INDEX_BYTES
                or not isinstance(entry.get("sha256"), str) or not ROOT_SHA_RE.fullmatch(entry["sha256"])):
            fail_full("完整根年份索引登记无效")
        record = registered.get(year_key)
        if not record or record.get("bytes") != entry["bytes"] or record.get("sha256") != entry["sha256"]:
            fail_full("完整根总清单 files 未按实际索引登记年份索引")
    return registered


def _root_parse_scope_registry(registry, root_bytes_len, root_sha, error_ctx):
    def fail_reg(message):
        _root_fail(503, "corrupt", f"原生要素全量范围登记合同无效：{message}", error_ctx("full-scope-registry-invalid"))
    if not isinstance(registry, dict) or registry.get("schema") != ROOT_FULL_SCOPE_REGISTRY_SCHEMA:
        fail_reg("schema 无效")
    ri = registry.get("rootIndex")
    if (not isinstance(ri, dict) or ri.get("key") != ROOT_PREFIX + "index.json"
            or ri.get("bytes") != root_bytes_len or ri.get("sha256") != root_sha):
        fail_reg("未锁定根索引 bytes/SHA")
    if registry.get("firstYear") != FIRST_YEAR or registry.get("lastYear") != LAST_YEAR:
        fail_reg("年份配置与现有配置不一致")
    if registry.get("levels") != list(LEVELS):
        fail_reg("层级配置与现有配置不一致")
    years = registry.get("years")
    expected_years = _root_expected_years()
    if not isinstance(years, dict) or sorted(years.keys()) != expected_years:
        fail_reg("years 未覆盖现有配置全部年份")
    out = {}
    for year in expected_years:
        yinfo = years.get(year)
        if not isinstance(yinfo, dict):
            fail_reg(f"{year} 年不是对象")
        normal = {}
        for level in LEVELS:
            item = yinfo.get(level)
            if not isinstance(item, dict):
                fail_reg(f"{year}/{level} 缺少 scope 登记")
            pcs = item.get("provinceCodes")
            scopes = item.get("scopeKeys")
            if (not isinstance(pcs, list) or not pcs
                    or any(not isinstance(c, str) or not _PROVINCE_RE.fullmatch(c) for c in pcs)
                    or len(set(pcs)) != len(pcs)):
                fail_reg(f"{year}/{level} provinceCodes 无效")
            if (not isinstance(scopes, list) or not scopes
                    or any(not isinstance(s, str) for s in scopes)
                    or len(set(scopes)) != len(scopes)):
                fail_reg(f"{year}/{level} scopeKeys 无效")
            sorted_codes = sorted(pcs)
            expected_scopes = sorted(sorted_codes + (["all"] if level == "province" else []))
            if level == "province" and item.get("allScope") != "all":
                fail_reg(f"{year}/province 缺少 allScope='all' 登记")
            if level != "province" and item.get("allScope") is not None:
                fail_reg(f"{year}/{level} 不应声明省级 allScope")
            if sorted(scopes) != expected_scopes:
                fail_reg(f"{year}/{level} scopeKeys 与 provinceCodes/省级 all 登记不一致")
            normal[level] = {
                "provinceCodes": sorted_codes,
                "scopeKeys": expected_scopes,
                "allScope": "all" if level == "province" else None,
            }
        out[year] = normal
    return out


def _root_load_scope_registry(root, manifest, root_bytes_len, root_sha, error_ctx):
    ref = manifest.get("fullScopeRegistry")
    if (not isinstance(ref, dict) or ref.get("key") != ROOT_FULL_SCOPE_REGISTRY_KEY
            or not _root_is_int(ref.get("bytes")) or ref["bytes"] < 1
            or ref["bytes"] > ROOT_MAX_SCOPE_REGISTRY_BYTES
            or not isinstance(ref.get("sha256"), str) or not ROOT_SHA_RE.fullmatch(ref["sha256"])):
        _root_fail(503, "full_scope_registry_missing",
                   "完整根缺少独立可信的 fullScopeRegistry 合同登记",
                   error_ctx("full-scope-registry-missing"))
    raw = _root_read_bytes(root, ROOT_FULL_SCOPE_REGISTRY_KEY, ROOT_MAX_SCOPE_REGISTRY_BYTES,
                           "原生要素全量范围登记合同", optional=True)
    if raw is None:
        _root_fail(503, "full_scope_registry_missing", "完整根 fullScopeRegistry 合同对象缺失",
                   error_ctx("full-scope-registry-missing"))
    if len(raw) != ref["bytes"]:
        _root_fail(503, "corrupt", "完整根 fullScopeRegistry 合同体积不一致",
                   error_ctx("full-scope-registry-bytes"))
    sha = _root_sha_bytes(raw)
    if sha != ref["sha256"]:
        _root_fail(503, "corrupt", "完整根 fullScopeRegistry 合同 SHA 不一致",
                   error_ctx("full-scope-registry-sha"))
    if sha not in _root_env_pins(ROOT_FULL_REGISTRY_ENV):
        _root_fail(503, "full_scope_registry_unapproved",
                   "完整根缺少独立批准的全量范围登记合同发布键",
                   error_ctx("full-scope-registry-unapproved"))
    parsed = _root_parse_json(raw, "原生要素全量范围登记合同")
    return {"registrySha256": sha,
            "yearScopes": _root_parse_scope_registry(parsed, root_bytes_len, root_sha, error_ctx)}


def _root_assert_scope_registration(registered, year_scopes, error_ctx):
    def fail_full(message):
        _root_fail(503, "incomplete_full_coverage", message, error_ctx("incomplete-full-coverage"))
    patterns = (
        re.compile(r"^native-features/shards/([0-9]{4})/(province|prefecture|county)/([^/]+)\.json$"),
        re.compile(r"^native-features/chunks/([0-9]{4})/(province|prefecture|county)/([^/]+)/[0-9]+\.json$"),
        re.compile(r"^native-features/scopes/([0-9]{4})/(province|prefecture|county)/([^/]+)\.json$"),
    )
    registered_scopes = set()
    for key in registered:
        for pattern in patterns:
            match = pattern.match(key)
            if match:
                registered_scopes.add(f"{match.group(1)}/{match.group(2)}/{match.group(3)}")
                break
    for year, levels_map in year_scopes.items():
        for level in LEVELS:
            for scope in levels_map[level]["scopeKeys"]:
                if f"{year}/{level}/{scope}" not in registered_scopes:
                    fail_full(f"完整根总清单未登记 {year}/{level}/{scope} 层对象，不能声称全国完整")


def _root_load_base_contract(root):
    index_path = root / "native-features" / "index.json"
    if not index_path.is_file():
        _root_fail(404, "not_built", "原生要素数据尚未构建")
    root_raw = _root_read_bytes(root, ROOT_PREFIX + "index.json", ROOT_MAX_INDEX_BYTES, "原生要素索引")
    if not root_raw:
        _root_fail(404, "not_built", "原生要素数据尚未构建")
    root_data = _root_parse_json(root_raw, "原生要素索引")
    _root_validate_header(root_data, "原生要素索引")
    if not isinstance(root_data.get("years"), dict):
        _root_fail(503, "corrupt", "原生要素索引无效")
    root_sha = _root_sha_bytes(root_raw)
    manifest_raw = _root_read_bytes(root, ROOT_MANIFEST_KEY, ROOT_MAX_MANIFEST_BYTES,
                                    "原生要素总清单", optional=True)
    manifest = None
    manifest_sha = None
    if manifest_raw is not None:
        manifest = _root_parse_json(manifest_raw, "原生要素总清单")
        manifest_sha = _root_sha_bytes(manifest_raw)
    version_text = (f"manifest:{manifest_sha}:root:{root_sha}"
                    if manifest_raw is not None else f"root:{root_sha}")
    version_id = _root_sha_bytes(version_text.encode("utf-8"))
    def error_ctx(reason):
        return _root_unsupported_context(root_data, manifest, manifest_sha, root_sha, version_id)
    if manifest_raw is not None:
        try:
            _root_validate_header(manifest, "原生要素总清单")
        except RootContractError:
            _root_fail(503, "corrupt", "原生要素总清单无效", error_ctx("invalid-manifest-header"))
        entry_index = manifest.get("entryIndex") if isinstance(manifest, dict) else None
        if (not isinstance(entry_index, dict) or entry_index.get("key") != ROOT_PREFIX + "index.json"
                or entry_index.get("bytes") != len(root_raw)
                or entry_index.get("sha256") != root_sha):
            _root_fail(503, "corrupt", "原生要素总清单与根索引双锁不一致", error_ctx("entry-index-mismatch"))
        root_scope = root_data.get("scope") if isinstance(root_data.get("scope"), str) else None
        root_full = root_data.get("fullCoverage") if isinstance(root_data.get("fullCoverage"), bool) else None
        man_scope = manifest.get("scope") if isinstance(manifest.get("scope"), str) else None
        man_full = manifest.get("fullCoverage") if isinstance(manifest.get("fullCoverage"), bool) else None
        if None in (root_scope, root_full, man_scope, man_full):
            _root_fail(503, "corrupt", "根索引与总清单缺少 scope/fullCoverage 双标记",
                       error_ctx("missing-scope-marker"))
        if root_scope != man_scope or root_full != man_full:
            _root_fail(503, "corrupt", "根索引与总清单 scope/fullCoverage 标记不一致",
                       error_ctx("scope-mismatch"))
        root_overlay = root_data.get("overlay")
        man_overlay = manifest.get("overlay")
        if _root_canonical(root_overlay) != _root_canonical(man_overlay):
            _root_fail(503, "corrupt", "根索引与总清单 overlay 标记不一致", error_ctx("overlay-mismatch"))
        if root_scope == "five-prefecture-layer-overlay":
            if root_full is not False or not isinstance(root_overlay, dict) or root_overlay.get("notNationwide") is not True:
                _root_fail(503, "corrupt", "overlay 根标记必须声明 fullCoverage=false/notNationwide=true",
                           error_ctx("overlay-marker-invalid"))
            dep = manifest.get("baselineDependency")
            if (not isinstance(dep, dict)
                    or not isinstance(dep.get("stateSha256"), str) or not ROOT_SHA_RE.fullmatch(dep["stateSha256"])
                    or not isinstance(dep.get("journalSha256"), str) or not ROOT_SHA_RE.fullmatch(dep["journalSha256"])):
                _root_fail(503, "corrupt", "overlay 总清单缺少 baselineDependency 双摘要锁",
                           error_ctx("baseline-dependency-missing"))
            if isinstance(manifest.get("coverage"), dict) and isinstance(root_data.get("coverage"), dict):
                if _root_canonical(manifest["coverage"]) != _root_canonical(root_data["coverage"]):
                    _root_fail(503, "corrupt", "根索引与总清单 coverage 标记不一致",
                               error_ctx("coverage-mismatch"))
            coverage = _root_derive_coverage(root_data, manifest, "overlay", root_overlay)
            contract = _root_contract_context(root_data, root_sha, manifest, manifest_sha,
                                              mode="overlay", scope=root_scope, fullCoverage=False,
                                              overlay=root_overlay, coverage=coverage, versionId=version_id)
            contract["_root"] = root
            contract["_rootData"] = root_data
            return contract
        if root_full is not True:
            _root_fail(503, "corrupt", "非 overlay 总清单根必须声明 fullCoverage=true",
                       error_ctx("full-marker-invalid"))
        if isinstance(root_overlay, dict) and root_overlay.get("notNationwide") is True:
            _root_fail(503, "corrupt", "完整根不能携带 overlay notNationwide 标记",
                       error_ctx("full-overlay-conflict"))
        coverage = _root_derive_coverage(root_data, manifest, "full", None)
        registered = _root_validate_full_basics(root_data, manifest, coverage, error_ctx)
        reg_info = _root_load_scope_registry(root, manifest, len(root_raw), root_sha, error_ctx)
        _root_assert_scope_registration(registered, reg_info["yearScopes"], error_ctx)
        contract = _root_contract_context(
            root_data, root_sha, manifest, manifest_sha,
            mode="full", scope=root_scope, fullCoverage=True, overlay=None,
            coverage=coverage, versionId=version_id,
            fullScopeRegistrySha256=reg_info["registrySha256"],
        )
        contract["_root"] = root
        contract["_rootData"] = root_data
        contract["_scopeRegistry"] = reg_info["yearScopes"]
        contract["_registeredFiles"] = registered
        return contract
    # no manifest
    root_scope = root_data.get("scope")
    overlay_intent = (root_scope == "five-prefecture-layer-overlay"
                      or (isinstance(root_data.get("overlay"), dict)
                          and root_data["overlay"].get("notNationwide") is True))
    if overlay_intent:
        _root_fail(503, "overlay_manifest_missing",
                   "根索引声明 overlay 覆盖但缺少 .native-features-manifest.json 双锁",
                   error_ctx("manifest-missing"))
    full_claim = (root_data.get("fullCoverage") is True or root_scope == "full-national"
                  or (isinstance(root_scope, str) and root_scope.startswith("full-domain")))
    if full_claim:
        _root_fail(503, "full_scope_registry_missing",
                   "根索引声称完整覆盖但缺少 manifest 与独立 fullScopeRegistry 合同",
                   error_ctx("full-claim-without-registry"))
    preview_like = (root_data.get("previewOnly") is True or root_data.get("complete") is False
                    or (isinstance(root_data.get("coverage"), dict)
                        and (root_data["coverage"].get("complete") is False
                             or (root_data.get("fullCoverage") is False))))
    if preview_like:
        if not isinstance(root_data.get("coverage"), dict):
            _root_fail(503, "corrupt", "局部根缺少声明 coverage", error_ctx("preview-coverage-missing"))
        coverage = _root_derive_coverage(root_data, None, "preview", root_data.get("overlay"))
        contract = _root_contract_context(
            root_data, root_sha, None, None, mode="preview",
            scope=(root_scope if isinstance(root_scope, str) else coverage.get("mode") or "narrow-preview-only"),
            fullCoverage=False, overlay=root_data.get("overlay") if isinstance(root_data.get("overlay"), dict) else None,
            coverage=coverage, versionId=version_id)
        contract["_root"] = root
        contract["_rootData"] = root_data
        return contract
    coverage = _root_derive_coverage(root_data, None, "legacy-local", None)
    contract = _root_contract_context(
        root_data, root_sha, None, None, mode="legacy-local", scope="legacy-local-only",
        fullCoverage=False, overlay=None, coverage=coverage, versionId=version_id)
    contract["_root"] = root
    contract["_rootData"] = root_data
    return contract


def _root_ensure_scope_allowed(contract, year, level, province):
    if contract.get("fullCoverage") is True:
        return
    if province == "all":
        _root_fail(409, "partial_coverage_nationwide_unavailable",
                   f"当前根仅声明有限局部覆盖（{_root_public_scope(contract.get('scope'))}），province=all 不宣称全国，已拒绝",
                   contract)
    cov = contract.get("coverage") if isinstance(contract.get("coverage"), dict) else {}
    scope_id = f"{year}/{level}/{province}"
    if isinstance(cov.get("years"), list) and year not in {int(y) for y in cov["years"] if str(y).isdigit()}:
        _root_fail(404, "not_found", f"当前有限覆盖根未声明范围 {scope_id}，不宣称全国", contract)
    if isinstance(cov.get("levels"), list) and level not in cov["levels"]:
        _root_fail(404, "not_found", f"当前有限覆盖根未声明范围 {scope_id}，不宣称全国", contract)
    if isinstance(cov.get("provinces"), list) and province not in cov["provinces"]:
        _root_fail(404, "not_found", f"当前有限覆盖根未声明范围 {scope_id}，不宣称全国", contract)
    if isinstance(cov.get("scopeIds"), list) and scope_id not in cov["scopeIds"]:
        _root_fail(404, "not_found", f"当前有限覆盖根未声明范围 {scope_id}，不宣称全国", contract)


def _root_parse_entry(raw, year, level, province, contract=None):
    if not isinstance(raw, dict):
        _root_fail(503, "corrupt", "原生要素分片索引无效", contract)
    if "manifest" in raw or "key" not in raw:
        manifest = raw.get("manifest")
        expected_manifest = f"{ROOT_PREFIX}scopes/{year}/{level}/{province}.json"
        if (not isinstance(manifest, dict) or manifest.get("key") != expected_manifest
                or not _root_is_int(manifest.get("bytes")) or manifest["bytes"] < 1
                or manifest["bytes"] > ROOT_MAX_SCOPE_INDEX_BYTES
                or not isinstance(manifest.get("sha256"), str) or not ROOT_SHA_RE.fullmatch(manifest["sha256"])):
            _root_fail(503, "corrupt", "原生要素范围索引无效", contract)
        if (not _root_is_int(raw.get("bytes")) or raw["bytes"] < 1
                or not _root_is_int(raw.get("features")) or raw["features"] < 0
                or not _root_is_int(raw.get("chunks")) or raw["chunks"] < 1):
            _root_fail(503, "corrupt", "原生要素范围索引无效", contract)
        return {
            "kind": "chunked", "province": province,
            "manifest": {"key": expected_manifest, "bytes": manifest["bytes"], "sha256": manifest["sha256"]},
            "bytes": raw["bytes"], "features": raw["features"], "chunks": raw["chunks"],
            "catalogueOnlyIds": raw.get("catalogueOnlyIds") if isinstance(raw.get("catalogueOnlyIds"), list) else [],
        }
    expected_key = f"{ROOT_PREFIX}shards/{year}/{level}/{province}.json"
    if raw.get("key") != expected_key:
        _root_fail(503, "corrupt", "原生要素分片路径无效", contract)
    if (not _root_is_int(raw.get("bytes")) or raw["bytes"] < 1 or raw["bytes"] > ROOT_MAX_SHARD_BYTES
            or not isinstance(raw.get("sha256"), str) or not ROOT_SHA_RE.fullmatch(raw["sha256"])):
        _root_fail(503, "corrupt", "原生要素分片索引无效", contract)
    if raw.get("features") is not None and (not _root_is_int(raw["features"]) or raw["features"] < 0):
        _root_fail(503, "corrupt", "原生要素分片索引无效", contract)
    return {
        "kind": "single", "province": province, "key": expected_key,
        "bytes": raw["bytes"], "sha256": raw["sha256"],
        "features": raw.get("features"),
        "catalogueOnlyIds": raw.get("catalogueOnlyIds") if isinstance(raw.get("catalogueOnlyIds"), list) else [],
    }


def _root_verify_year(contract, year, year_index):
    def fail_year(message):
        _root_fail(503, "year_scope_registry_mismatch", message, _root_error_contract_view(contract))
    scope_registry = contract.get("_scopeRegistry")
    if not isinstance(scope_registry, dict):
        fail_year("完整根缺少独立 fullScopeRegistry 合同")
    year_info = scope_registry.get(str(year))
    if not isinstance(year_info, dict):
        fail_year(f"完整根独立范围登记合同缺少 {year} 年")
    registered = contract.get("_registeredFiles") or {}
    levels = year_index.get("levels") if isinstance(year_index.get("levels"), dict) else {}
    for level in LEVELS:
        expected = year_info.get(level)
        if not expected:
            fail_year(f"完整根 {year} 年缺少 {level} 层登记")
        entries = levels.get(level)
        if not isinstance(entries, dict):
            fail_year(f"完整根 {year} 年索引缺少 {level} 层")
        if sorted(entries.keys()) != expected["scopeKeys"]:
            fail_year(f"{year}/{level} 年索引范围与独立范围登记合同不一致")
        if level == "province" and "all" not in entries:
            fail_year(f"完整根 {year} 年省级索引缺少 all 登记")
        if level != "province" and "all" in entries:
            fail_year(f"{year}/{level} 年索引不应以 all 冒充省级范围")
        for scope in expected["scopeKeys"]:
            try:
                parsed = _root_parse_entry(entries.get(scope), year, level, scope, contract)
            except RootContractError:
                fail_year(f"{year}/{level}/{scope} 年索引条目无效")
            single = parsed["kind"] == "single"
            top_key = parsed["key"] if single else parsed["manifest"]["key"]
            top_bytes = parsed["bytes"] if single else parsed["manifest"]["bytes"]
            top_sha = parsed["sha256"] if single else parsed["manifest"]["sha256"]
            record = registered.get(top_key)
            if not record or record.get("bytes") != top_bytes or record.get("sha256") != top_sha:
                fail_year(f"{year}/{level}/{scope} 年索引条目未按总清单登记")
    contract["nationwideForYear"] = True


def _root_read_scope_entry(root, contract, year, level, province, entry):
    parsed = _root_parse_entry(entry, year, level, province, contract)
    features = []
    catalogue = parsed["catalogueOnlyIds"]
    if parsed["kind"] == "single":
        raw = _root_read_bytes(root, parsed["key"], ROOT_MAX_SHARD_BYTES, "原生要素分片")
        if not raw:
            _root_fail(404, "not_found", "未找到对应原生要素数据", contract)
        if len(raw) != parsed["bytes"]:
            _root_fail(503, "corrupt", "原生要素分片体积不一致", contract)
        if _root_sha_bytes(raw) != parsed["sha256"]:
            _root_fail(503, "corrupt", "原生要素分片校验失败", contract)
        data = _root_parse_json(raw, "原生要素分片")
        if not isinstance(data, dict) or data.get("type") != "FeatureCollection" or not isinstance(data.get("features"), list):
            _root_fail(503, "corrupt", "原生要素分片格式无效", contract)
        if parsed["features"] is not None and len(data["features"]) != parsed["features"]:
            _root_fail(503, "corrupt", "原生要素分片数量不一致", contract)
        features = data["features"]
    else:
        manifest_ref = parsed["manifest"]
        raw = _root_read_bytes(root, manifest_ref["key"], ROOT_MAX_SCOPE_INDEX_BYTES, "原生要素范围索引")
        if not raw:
            _root_fail(404, "not_found", "未找到对应原生要素数据", contract)
        if len(raw) != manifest_ref["bytes"]:
            _root_fail(503, "corrupt", "原生要素范围索引体积不一致", contract)
        if _root_sha_bytes(raw) != manifest_ref["sha256"]:
            _root_fail(503, "corrupt", "原生要素范围索引校验失败", contract)
        man = _root_parse_json(raw, "原生要素范围索引")
        _root_validate_header(man, "原生要素范围索引")
        chunks = man.get("chunks")
        if (man.get("year") != year or man.get("level") != level or man.get("province") != province
                or not isinstance(chunks, list) or len(chunks) != parsed["chunks"]
                or len(chunks) > 512):
            _root_fail(503, "corrupt", "原生要素范围索引无效", contract)
        total_bytes = 0
        total_features = 0
        for index, chunk in enumerate(chunks):
            if not isinstance(chunk, dict):
                _root_fail(503, "corrupt", "原生要素细块索引无效", contract)
            expected_key = f"{ROOT_PREFIX}chunks/{year}/{level}/{province}/{index}.json"
            if (chunk.get("key") != expected_key
                    or not _root_is_int(chunk.get("bytes")) or chunk["bytes"] < 1
                    or chunk["bytes"] > ROOT_MAX_CHUNK_BYTES
                    or not isinstance(chunk.get("sha256"), str) or not ROOT_SHA_RE.fullmatch(chunk["sha256"])):
                _root_fail(503, "corrupt", "原生要素细块索引无效", contract)
            total_bytes += chunk["bytes"]
            craw = _root_read_bytes(root, expected_key, ROOT_MAX_CHUNK_BYTES, "原生要素细块")
            if not craw:
                _root_fail(404, "not_found", "未找到对应原生要素数据", contract)
            if len(craw) != chunk["bytes"]:
                _root_fail(503, "corrupt", "原生要素细块体积不一致", contract)
            if _root_sha_bytes(craw) != chunk["sha256"]:
                _root_fail(503, "corrupt", "原生要素细块校验失败", contract)
            cdata = _root_parse_json(craw, "原生要素细块")
            if not isinstance(cdata, dict) or cdata.get("type") != "FeatureCollection" or not isinstance(cdata.get("features"), list):
                _root_fail(503, "corrupt", "原生要素细块格式无效", contract)
            if chunk.get("features") is not None and len(cdata["features"]) != chunk["features"]:
                _root_fail(503, "corrupt", "原生要素细块数量不一致", contract)
            features.extend(cdata["features"])
        if total_bytes != parsed["bytes"]:
            _root_fail(503, "corrupt", "原生要素范围索引无效", contract)
        if isinstance(man.get("catalogueOnlyIds"), list):
            catalogue = man["catalogueOnlyIds"]
    present = {str((f.get("properties") or {}).get("featureId")) for f in features
               if isinstance(f, dict) and isinstance(f.get("properties"), dict)}
    catalogue = sorted({fid for fid in catalogue if isinstance(fid, str) and fid in present})
    return features, catalogue



# ---------------------------------------------------------------------------
# Local incremental update reader (v1 + v2 patches, current/version rollback)
# ---------------------------------------------------------------------------


def _ru_fail(status, code, message, context=None):
    _root_fail(status, code, message, context)


def _ru_is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _ru_is_object(value):
    return isinstance(value, dict)


def _ru_has_exact_keys(value, keys):
    return isinstance(value, dict) and len(value) == len(keys) and all(k in value for k in keys)


def _ru_valid_sha(value):
    return isinstance(value, str) and bool(ROOT_SHA_RE.fullmatch(value))


def _ru_valid_feature_id(value):
    return (isinstance(value, str) and 0 < len(value) <= ROOT_UPDATE_FEATURE_ID_MAX
            and not re.search(r"[\x00-\x1f\x7f]", value))


def _ru_js_number(value):
    """ECMAScript Number::toString-compatible finite number serialization."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _ru_fail(503, "corrupt", "原生要素数值字段无效")
    if isinstance(value, int):
        return str(value)
    if math.isnan(value) or math.isinf(value):
        _ru_fail(503, "corrupt", "原生要素坐标非有限值")
    if value == 0:
        return "0"
    negative = value < 0
    ax = -value if negative else value
    text = repr(ax)
    if "e" in text or "E" in text:
        mantissa, exponent_text = re.split(r"[eE]", text, maxsplit=1)
        exponent = int(exponent_text)
    else:
        mantissa, exponent = text, 0
    if "." in mantissa:
        int_part, frac_part = mantissa.split(".", 1)
    else:
        int_part, frac_part = mantissa, ""
    digits = (int_part + frac_part).lstrip("0")
    if not digits:
        return "0"
    base_exp = exponent - len(frac_part)
    stripped = digits.rstrip("0")
    base_exp += len(digits) - len(stripped)
    digits = stripped
    k = len(digits)
    n = k + base_exp
    if k <= n <= 21:
        out = digits + "0" * (n - k)
    elif 0 < n <= 21:
        out = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        out = "0." + "0" * (-n) + digits
    else:
        head = digits[0] if k == 1 else digits[0] + "." + digits[1:]
        out = head + "e" + ("+" if n - 1 >= 0 else "-") + str(abs(n - 1))
    return "-" + out if negative else out


def _ru_canonical_string(value):
    return json.dumps(value, ensure_ascii=False)


def _ru_canonical(value):
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return _ru_canonical_string(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        return _ru_js_number(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_ru_canonical(item) for item in value) + "]"
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            _ru_fail(503, "corrupt", "原生要素对象键无效")
        return "{" + ",".join(
            _ru_canonical_string(key) + ":" + _ru_canonical(value[key])
            for key in sorted(value)
        ) + "}"
    _ru_fail(503, "corrupt", "原生要素值类型无效")


def _ru_raw_json(value):
    """Insertion-ordered compact JSON with JS-compatible number serialization."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return _ru_canonical_string(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        return _ru_js_number(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_ru_raw_json(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(
            _ru_canonical_string(key) + ":" + _ru_raw_json(value[key])
            for key in value
        ) + "}"
    _ru_fail(503, "corrupt", "原生要素值类型无效")


def _ru_stable_sha(value):
    return _root_sha_bytes(_ru_canonical(value).encode("utf-8"))


def _ru_raw_sha(value):
    return _root_sha_bytes(_ru_raw_json(value).encode("utf-8"))


def _ru_normalize_province_code(value, label):
    if value is None:
        return None
    if not isinstance(value, str) or not _PROVINCE_RE.fullmatch(value):
        _ru_fail(503, "corrupt", f"{label}无效")
    return value


def _ru_normalize_bbox(value, label, allow_null=True):
    if value is None:
        if allow_null:
            return None
        _ru_fail(503, "corrupt", f"{label}不能为空")
    if not isinstance(value, list) or len(value) != 4:
        _ru_fail(503, "corrupt", f"{label}无效")
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(float(item)):
            _ru_fail(503, "corrupt", f"{label}无效")
    vals = [float(x) for x in value]
    if vals[0] < -180 or vals[2] > 180 or vals[1] < -90 or vals[3] > 90:
        _ru_fail(503, "corrupt", f"{label}超出 WGS84 范围")
    if vals[0] > vals[2] or vals[1] > vals[3]:
        _ru_fail(503, "corrupt", f"{label}范围无效")
    return vals


def _ru_same_bbox(a, b, tolerance=1e-9):
    if a is None or b is None:
        return a is None and b is None
    if not isinstance(a, list) or not isinstance(b, list) or len(a) != 4 or len(b) != 4:
        return False
    return all(abs(float(a[i]) - float(b[i])) <= tolerance for i in range(4))


def _ru_scan_geometry(geometry, label, strict_rings=False):
    if geometry is None:
        return None
    if not isinstance(geometry, dict):
        _ru_fail(503, "corrupt", f"{label}几何无效")
    if set(geometry.keys()) != {"type", "coordinates"}:
        _ru_fail(503, "corrupt", f"{label}几何字段无效")
    gtype = geometry.get("type")
    if gtype not in ("Polygon", "MultiPolygon"):
        _ru_fail(503, "corrupt", f"{label}几何类型无效")
    coordinates = geometry.get("coordinates")
    if not isinstance(coordinates, list):
        _ru_fail(503, "corrupt", f"{label}几何坐标无效")
    min_x = min_y = math.inf
    max_x = max_y = -math.inf
    points = 0

    def scan_ring(ring):
        nonlocal min_x, min_y, max_x, max_y, points
        if not isinstance(ring, list):
            _ru_fail(503, "corrupt", f"{label}几何环无效")
        if strict_rings and len(ring) < 4:
            _ru_fail(503, "corrupt", f"{label}几何环无效")
        for position in ring:
            if (not isinstance(position, list) or len(position) < 2
                    or any(isinstance(v, bool) or not isinstance(v, (int, float))
                           or not math.isfinite(float(v)) for v in position)):
                _ru_fail(503, "corrupt", f"{label}几何坐标无效")
            x, y = float(position[0]), float(position[1])
            if x < -180 or x > 180 or y < -90 or y > 90:
                _ru_fail(503, "corrupt", f"{label}几何坐标超出 WGS84 范围")
            min_x, max_x = min(min_x, x), max(max_x, x)
            min_y, max_y = min(min_y, y), max(max_y, y)
            points += 1
        if strict_rings:
            first, last = ring[0], ring[-1]
            if float(first[0]) != float(last[0]) or float(first[1]) != float(last[1]):
                _ru_fail(503, "corrupt", f"{label}几何环未闭合")

    def scan_polygon(polygon):
        if not isinstance(polygon, list):
            _ru_fail(503, "corrupt", f"{label}几何多边形无效")
        if strict_rings and not polygon:
            _ru_fail(503, "corrupt", f"{label}几何多边形无效")
        for ring in polygon:
            scan_ring(ring)

    if gtype == "Polygon":
        scan_polygon(coordinates)
    else:
        for polygon in coordinates:
            scan_polygon(polygon)
    if points == 0:
        _ru_fail(503, "corrupt", f"{label}几何无坐标")
    return [min_x, min_y, max_x, max_y]


def _ru_normalize_public_feature(raw, label):
    if not isinstance(raw, dict) or raw.get("type") != "Feature" or not isinstance(raw.get("properties"), dict):
        _ru_fail(503, "corrupt", f"{label}格式无效")
    if set(raw.keys()) != {"type", "properties", "geometry"}:
        _ru_fail(503, "corrupt", f"{label}字段无效")
    source = raw["properties"]
    if len(source) != len(ROOT_UPDATE_PUBLIC_FIELDS) or any(f not in source for f in ROOT_UPDATE_PUBLIC_FIELDS):
        _ru_fail(503, "corrupt", f"{label}属性字段无效")
    if not _ru_valid_feature_id(source.get("featureId")):
        _ru_fail(503, "corrupt", f"{label}要素标识无效")
    if source.get("level") not in LEVELS:
        _ru_fail(503, "corrupt", f"{label}层级字段无效")
    year_value = source.get("year")
    valid_year = (_ru_is_int(year_value) and FIRST_YEAR <= year_value <= LAST_YEAR) or (
        isinstance(year_value, str) and bool(re.fullmatch(r"(?:19[4-9][0-9]|20[0-2][0-9])", year_value))
    )
    if not valid_year:
        _ru_fail(503, "corrupt", f"{label}年度字段无效")
    for field in ("code", "name", "provinceName", "kind"):
        value = source.get(field)
        if value is not None and (not isinstance(value, str) or len(value) > 512
                                  or re.search(r"[\x00-\x1f\x7f]", value)):
            _ru_fail(503, "corrupt", f"{label}{field}字段无效")
    pcode = source.get("provinceCode")
    if pcode not in (None, "") and (not isinstance(pcode, str) or not _PROVINCE_RE.fullmatch(pcode)):
        _ru_fail(503, "corrupt", f"{label}省码字段无效")
    properties = {field: source.get(field) for field in ROOT_UPDATE_PUBLIC_FIELDS}
    geometry = None
    if raw.get("geometry") is not None:
        _ru_scan_geometry(raw["geometry"], label, strict_rings=False)
        geometry = {"type": raw["geometry"]["type"], "coordinates": raw["geometry"]["coordinates"]}
    return {"type": "Feature", "properties": properties, "geometry": geometry}


def _ru_feature_sha(feature):
    return _ru_stable_sha(_ru_normalize_public_feature(feature, "要素"))


def _ru_raw_feature_sha(feature):
    return _ru_raw_sha(_ru_normalize_public_feature(feature, "要素"))


def _ru_feature_digest_matches(feature, expected, label):
    if not _ru_valid_sha(expected):
        _ru_fail(503, "corrupt", f"{label}字段无效")
    return _ru_feature_sha(feature) == expected or _ru_raw_feature_sha(feature) == expected


def _ru_normalize_source_fid(value, label):
    if not isinstance(value, dict) or "base" not in value or "next" not in value:
        _ru_fail(503, "corrupt", f"{label}无效")
    out = {}
    for key in ("base", "next"):
        item = value.get(key)
        if item is not None and (not _ru_is_int(item) or item < 0):
            _ru_fail(503, "corrupt", f"{label}无效")
        out[key] = item
    return out


def _ru_validate_source_table(value, year, level, label):
    if not isinstance(value, str):
        _ru_fail(503, "corrupt", f"{label}源表无效")
    match = ROOT_UPDATE_SOURCE_TABLE_RE.match(value)
    if not match or int(match.group(1)) != year or match.group(2) != level:
        _ru_fail(503, "corrupt", f"{label}源表与年份/层级不一致")
    return value


def _ru_validate_v2_side_meta(side, label, require_feature=False):
    expected_keys = ROOT_UPDATE_V2_TO_KEYS if require_feature else ROOT_UPDATE_V2_SIDE_KEYS
    if not _ru_has_exact_keys(side, expected_keys):
        _ru_fail(503, "corrupt", f"{label}字段不符合 v2 白名单")
    province_code = _ru_normalize_province_code(side.get("provinceCode"), f"{label}.provinceCode")
    bbox = _ru_normalize_bbox(side.get("bbox"), f"{label}.bbox")
    if (not _ru_valid_sha(side.get("featureSha256")) or not _ru_valid_sha(side.get("geometrySha256"))
            or not _ru_is_int(side.get("geometryBytes"))
            or not (1 <= side["geometryBytes"] <= ROOT_UPDATE_LIMITS["maxPatchBytes"])):
        _ru_fail(503, "corrupt", f"{label}摘要/字节字段无效")
    if (side.get("geometryEncoding") != ROOT_UPDATE_GEOMETRY_ENCODING
            or side.get("geometryPrecision") != ROOT_UPDATE_GEOMETRY_PRECISION
            or side.get("geometryCrs") != ROOT_UPDATE_GEOMETRY_CRS):
        _ru_fail(503, "corrupt", f"{label}几何编码/精度/坐标系无效")
    return {
        "provinceCode": province_code,
        "bbox": bbox,
        "featureSha256": side["featureSha256"],
        "geometrySha256": side["geometrySha256"],
        "geometryBytes": side["geometryBytes"],
    }


def _ru_geometry_digest(geometry):
    raw = _ru_canonical(geometry).encode("utf-8")
    return _root_sha_bytes(raw), len(raw)


def _ru_validate_patch_v2(raw, expected):
    if not _ru_has_exact_keys(raw, ROOT_UPDATE_V2_PATCH_TOP_KEYS):
        _ru_fail(503, "corrupt", "原生要素 v2 补丁字段不符合白名单")
    if not _ru_valid_sha(raw.get("baseVersion")):
        _ru_fail(503, "corrupt", "原生要素 v2 补丁 baseVersion 无效")
    if expected.get("baseVersion") and raw["baseVersion"] != expected["baseVersion"]:
        _ru_fail(503, "corrupt", "原生要素 v2 补丁 baseVersion 不匹配")
    source_fid = _ru_normalize_source_fid(raw.get("sourceFid"), "原生要素补丁 sourceFid")
    if raw.get("from") is not None and not _ru_valid_sha(raw.get("baseFeatureSha256")):
        _ru_fail(503, "corrupt", "原生要素补丁 baseFeatureSha256 无效")
    if raw.get("from") is None and raw.get("baseFeatureSha256") is not None:
        _ru_fail(503, "corrupt", "原生要素补丁新增项不得携带 baseFeatureSha256")
    if raw.get("from") is None and raw.get("to") is None:
        _ru_fail(503, "corrupt", "原生要素补丁没有变更内容")
    if raw.get("from") is None:
        if source_fid["base"] is not None:
            _ru_fail(503, "corrupt", "原生要素补丁源行 fid 与 from 不一致")
    elif not _ru_is_int(source_fid["base"]):
        _ru_fail(503, "corrupt", "原生要素补丁源行 fid 无效")
    if raw.get("to") is None:
        if source_fid["next"] is not None:
            _ru_fail(503, "corrupt", "原生要素补丁源行 fid 与 to 不一致")
    elif not _ru_is_int(source_fid["next"]):
        _ru_fail(503, "corrupt", "原生要素补丁源行 fid 无效")

    from_meta = None
    if raw.get("from") is not None:
        meta = _ru_validate_v2_side_meta(raw["from"], "原生要素补丁 from", require_feature=False)
        if meta["featureSha256"] != raw["baseFeatureSha256"]:
            _ru_fail(503, "corrupt", "原生要素补丁 from.featureSha256 与 baseFeatureSha256 不一致")
        if meta["bbox"] is None and (meta["geometrySha256"] != ROOT_UPDATE_NULL_GEOMETRY_SHA
                                     or meta["geometryBytes"] != ROOT_UPDATE_NULL_GEOMETRY_BYTES):
            _ru_fail(503, "corrupt", "原生要素补丁 from.bbox 与几何摘要不一致")
        from_meta = dict(meta)

    to_meta = None
    feature = None
    if raw.get("to") is not None:
        meta = _ru_validate_v2_side_meta(raw["to"], "原生要素补丁 to", require_feature=True)
        if meta["provinceCode"] is None:
            _ru_fail(503, "corrupt", "原生要素补丁 to.provinceCode 无效")
        feature = _ru_normalize_public_feature(raw["to"].get("feature"), "原生要素补丁要素")
        if (feature["properties"]["featureId"] != expected["featureId"]
                or feature["properties"]["level"] != expected["level"]
                or str(feature["properties"]["year"]) != str(expected["year"])
                or feature["properties"]["provinceCode"] != meta["provinceCode"]):
            _ru_fail(503, "corrupt", "原生要素补丁要素身份与元数据不一致")
        geom = feature["geometry"]
        computed = _ru_scan_geometry(geom, "原生要素补丁要素", strict_rings=True)
        if not _ru_same_bbox(meta["bbox"], computed):
            _ru_fail(503, "corrupt", "原生要素补丁 to.bbox 与几何不一致")
        gsha, gbytes = _ru_geometry_digest(geom)
        if gsha != meta["geometrySha256"] or gbytes != meta["geometryBytes"]:
            _ru_fail(503, "corrupt", "原生要素补丁 to.geometrySha256/geometryBytes 校验失败")
        if _ru_feature_sha(feature) != meta["featureSha256"]:
            _ru_fail(503, "corrupt", "原生要素补丁 to.featureSha256 校验失败")
        to_meta = dict(meta)
        to_meta["feature"] = feature

    return {
        "schema": raw["schema"],
        "sourceTable": raw["sourceTable"],
        "level": raw["level"],
        "year": raw["year"],
        "featureId": raw["featureId"],
        "sourceFid": source_fid,
        "baseFeatureSha256": raw["baseFeatureSha256"],
        "baseVersion": raw["baseVersion"],
        "from": from_meta,
        "to": to_meta,
        "feature": feature,
        "catalogueOnly": False,
        "review": None,
    }


def _ru_validate_patch(raw, expected):
    if not isinstance(raw, dict):
        _ru_fail(503, "corrupt", "原生要素补丁无效")
    if raw.get("schema") not in (ROOT_PATCH_SCHEMA, ROOT_PATCH_SCHEMA_V2):
        _ru_fail(503, "corrupt", "原生要素补丁 schema 无效")
    if raw.get("schema") == ROOT_PATCH_SCHEMA_V2 and not ROOT_UPDATE_ALLOW_PATCH_V2:
        _ru_fail(503, "corrupt", "原生要素补丁 schema 无效")
    if not _ru_is_int(raw.get("year")) or raw.get("year") != expected["year"]:
        _ru_fail(503, "corrupt", "原生要素补丁年份无效")
    if raw.get("level") != expected["level"]:
        _ru_fail(503, "corrupt", "原生要素补丁层级无效")
    if not _ru_valid_feature_id(raw.get("featureId")) or raw.get("featureId") != expected["featureId"]:
        _ru_fail(503, "corrupt", "原生要素补丁要素标识无效")
    _ru_validate_source_table(raw.get("sourceTable"), expected["year"], expected["level"], "原生要素补丁")
    if expected.get("sourceTable") is not None and raw.get("sourceTable") != expected["sourceTable"]:
        _ru_fail(503, "corrupt", "原生要素补丁源表身份不匹配")
    if raw["schema"] == ROOT_PATCH_SCHEMA_V2:
        return _ru_validate_patch_v2(raw, expected)

    source_fid = _ru_normalize_source_fid(raw.get("sourceFid"), "原生要素补丁 sourceFid")
    if "baseFeatureSha256" not in raw:
        _ru_fail(503, "corrupt", "原生要素补丁缺少 baseFeatureSha256")
    if raw.get("from") is not None and not _ru_valid_sha(raw.get("baseFeatureSha256")):
        _ru_fail(503, "corrupt", "原生要素补丁 baseFeatureSha256 无效")
    if raw.get("from") is None and raw.get("baseFeatureSha256") is not None:
        _ru_fail(503, "corrupt", "原生要素补丁新增项不得携带 baseFeatureSha256")
    if "from" not in raw or "to" not in raw:
        _ru_fail(503, "corrupt", "原生要素补丁缺少 from/to")
    if raw.get("from") is None and raw.get("to") is None:
        _ru_fail(503, "corrupt", "原生要素补丁没有变更内容")
    if raw.get("from") is None:
        if source_fid["base"] is not None:
            _ru_fail(503, "corrupt", "原生要素补丁源行 fid 与 from 不一致")
    elif not _ru_is_int(source_fid["base"]):
        _ru_fail(503, "corrupt", "原生要素补丁源行 fid 无效")
    if raw.get("to") is None:
        if source_fid["next"] is not None:
            _ru_fail(503, "corrupt", "原生要素补丁源行 fid 与 to 不一致")
    elif not _ru_is_int(source_fid["next"]):
        _ru_fail(503, "corrupt", "原生要素补丁源行 fid 无效")

    from_obj = None
    if raw.get("from") is not None:
        f = raw["from"]
        if not isinstance(f, dict) or "provinceCode" not in f or "bbox" not in f or not _ru_valid_sha(f.get("featureSha256")):
            _ru_fail(503, "corrupt", "原生要素补丁 from 无效")
        from_obj = {
            "provinceCode": _ru_normalize_province_code(f.get("provinceCode"), "原生要素补丁 from.provinceCode"),
            "bbox": _ru_normalize_bbox(f.get("bbox"), "原生要素补丁 from.bbox"),
            "featureSha256": f["featureSha256"],
        }

    to_obj = None
    feature = None
    if raw.get("to") is not None:
        t = raw["to"]
        if (not isinstance(t, dict) or "provinceCode" not in t or "bbox" not in t
                or not _ru_valid_sha(t.get("featureSha256")) or "feature" not in t):
            _ru_fail(503, "corrupt", "原生要素补丁 to 无效")
        province_code = _ru_normalize_province_code(t.get("provinceCode"), "原生要素补丁 to.provinceCode")
        if province_code is None:
            _ru_fail(503, "corrupt", "原生要素补丁 to.provinceCode 无效")
        bbox = _ru_normalize_bbox(t.get("bbox"), "原生要素补丁 to.bbox")
        feature = _ru_normalize_public_feature(t.get("feature"), "原生要素补丁要素")
        if (feature["properties"]["featureId"] != expected["featureId"]
                or feature["properties"]["level"] != expected["level"]
                or str(feature["properties"]["year"]) != str(expected["year"])
                or feature["properties"]["provinceCode"] != province_code):
            _ru_fail(503, "corrupt", "原生要素补丁要素身份与元数据不一致")
        computed = _ru_scan_geometry(feature["geometry"], "原生要素补丁要素", strict_rings=False)
        if not _ru_same_bbox(bbox, computed):
            _ru_fail(503, "corrupt", "原生要素补丁 to.bbox 与几何不一致")
        if not _ru_feature_digest_matches(feature, t["featureSha256"], "原生要素补丁 to.featureSha256"):
            _ru_fail(503, "corrupt", "原生要素补丁 to.featureSha256 校验失败")
        to_obj = {"provinceCode": province_code, "bbox": bbox,
                  "featureSha256": t["featureSha256"], "feature": feature}

    catalogue_only = False
    if "catalogueOnly" in raw:
        if not isinstance(raw["catalogueOnly"], bool):
            _ru_fail(503, "corrupt", "原生要素补丁 catalogueOnly 无效")
        catalogue_only = raw["catalogueOnly"]
    review = None
    if "review" in raw:
        if raw["review"] is not None and not isinstance(raw["review"], dict):
            _ru_fail(503, "corrupt", "原生要素补丁 review 无效")
        review = raw["review"]
    if "op" in raw:
        if (not isinstance(raw["op"], str) or not (0 < len(raw["op"]) <= 32)):
            _ru_fail(503, "corrupt", "原生要素补丁 op 无效")
    return {
        "schema": raw["schema"],
        "sourceTable": raw["sourceTable"],
        "level": raw["level"],
        "year": raw["year"],
        "featureId": raw["featureId"],
        "sourceFid": source_fid,
        "baseFeatureSha256": raw["baseFeatureSha256"],
        "from": from_obj,
        "to": to_obj,
        "feature": feature,
        "catalogueOnly": catalogue_only,
        "review": review,
    }


def _ru_optional_province(entry, key, nested_key, label):
    if key in entry:
        return _ru_normalize_province_code(entry[key], label), True
    nested = entry.get(nested_key)
    if isinstance(nested, dict) and "provinceCode" in nested:
        return _ru_normalize_province_code(nested["provinceCode"], label), True
    return None, False


def _ru_optional_manifest_bbox(entry, key, nested_key, label):
    if key in entry:
        if entry[key] is None:
            return None, True
        return _ru_normalize_bbox(entry[key], label), True
    nested = entry.get(nested_key)
    if isinstance(nested, dict) and "bbox" in nested:
        return _ru_normalize_bbox(nested["bbox"], label), True
    return None, False


def _ru_validate_manifest_entry(raw, year, level):
    if not isinstance(raw, dict):
        _ru_fail(503, "corrupt", "原生要素更新清单条目无效")
    if not _ru_valid_sha(raw.get("sha256")):
        _ru_fail(503, "corrupt", "原生要素更新清单条目摘要无效")
    expected_key = f"{ROOT_PATCH_PREFIX}{year}/{level}/{raw['sha256']}.json"
    if raw.get("key") != expected_key:
        _ru_fail(503, "corrupt", "原生要素更新清单条目路径无效")
    if (not _ru_is_int(raw.get("bytes"))
            or not (1 <= raw["bytes"] <= ROOT_UPDATE_LIMITS["maxPatchBytes"])):
        _ru_fail(503, "corrupt", "原生要素更新清单条目体积无效")
    if not _ru_valid_feature_id(raw.get("featureId")):
        _ru_fail(503, "corrupt", "原生要素更新清单条目标识无效")
    _ru_validate_source_table(raw.get("sourceTable"), year, level, "原生要素更新清单条目")
    entry = {
        "key": raw["key"],
        "bytes": raw["bytes"],
        "sha256": raw["sha256"],
        "featureId": raw["featureId"],
        "sourceTable": raw["sourceTable"],
    }
    from_province, has_from_p = _ru_optional_province(raw, "fromProvince", "from", "原生要素更新清单 fromProvince")
    to_province, has_to_p = _ru_optional_province(raw, "toProvince", "to", "原生要素更新清单 toProvince")
    if has_from_p:
        entry["fromProvince"] = from_province
    if has_to_p:
        entry["toProvince"] = to_province
    old_bbox, has_old_b = _ru_optional_manifest_bbox(raw, "oldBBox", "from", "原生要素更新清单 oldBBox")
    new_bbox, has_new_b = _ru_optional_manifest_bbox(raw, "newBBox", "to", "原生要素更新清单 newBBox")
    if has_old_b:
        entry["oldBBox"] = old_bbox
    if has_new_b:
        entry["newBBox"] = new_bbox
    if "baseFeatureSha256" in raw:
        value = raw["baseFeatureSha256"]
        if value is not None and not _ru_valid_sha(value):
            _ru_fail(503, "corrupt", "原生要素更新清单 baseFeatureSha256 无效")
        entry["baseFeatureSha256"] = value
    if "sourceFid" in raw:
        entry["sourceFid"] = _ru_normalize_source_fid(raw["sourceFid"], "原生要素更新清单 sourceFid")
    if "catalogueOnly" in raw:
        if not isinstance(raw["catalogueOnly"], bool):
            _ru_fail(503, "corrupt", "原生要素更新清单 catalogueOnly 无效")
        entry["catalogueOnly"] = raw["catalogueOnly"]
    if "review" in raw:
        if raw["review"] is not None and not isinstance(raw["review"], dict):
            _ru_fail(503, "corrupt", "原生要素更新清单 review 无效")
        entry["review"] = raw["review"]
    if "op" in raw:
        if not isinstance(raw["op"], str) or not (0 < len(raw["op"]) <= 32):
            _ru_fail(503, "corrupt", "原生要素更新清单 op 无效")
        entry["op"] = raw["op"]
    return entry


def _ru_validate_manifest(raw, year, level):
    if not isinstance(raw, dict):
        _ru_fail(503, "corrupt", "原生要素更新清单无效")
    if raw.get("schema") != ROOT_UPDATE_MANIFEST_SCHEMA:
        _ru_fail(503, "corrupt", "原生要素更新清单 schema 无效")
    if raw.get("year") != year or raw.get("level") != level:
        _ru_fail(503, "corrupt", "原生要素更新清单年份/层级不一致")
    base_raw = raw.get("base")
    if not isinstance(base_raw, dict):
        _ru_fail(503, "corrupt", "原生要素更新清单缺少 base")
    if not _ru_valid_sha(base_raw.get("baseVersion")):
        _ru_fail(503, "corrupt", "原生要素更新清单 baseVersion 无效")
    if not _ru_valid_sha(base_raw.get("rootIndexSha256")):
        _ru_fail(503, "corrupt", "原生要素更新清单 rootIndexSha256 无效")
    msha = base_raw.get("manifestSha256")
    if msha is not None and not _ru_valid_sha(msha):
        _ru_fail(503, "corrupt", "原生要素更新清单 manifestSha256 无效")
    base = {"baseVersion": base_raw["baseVersion"],
            "rootIndexSha256": base_raw["rootIndexSha256"],
            "manifestSha256": msha}
    patches = raw.get("patches")
    if not isinstance(patches, list):
        _ru_fail(503, "corrupt", "原生要素更新清单缺少 patches")
    if len(patches) > ROOT_UPDATE_LIMITS["maxPatchEntries"]:
        _ru_fail(413, "too_large", "原生要素更新清单补丁数量过多")
    entries = []
    by_feature = {}
    identities = set()
    for item in patches:
        entry = _ru_validate_manifest_entry(item, year, level)
        identity = f"{entry['sourceTable']}|{year}|{level}|{entry['featureId']}"
        if identity in identities or entry["featureId"] in by_feature:
            _ru_fail(503, "corrupt", "原生要素更新清单同一身份存在多个补丁")
        identities.add(identity)
        by_feature[entry["featureId"]] = entry
        entries.append(entry)
    fid_claims = {}
    for entry in entries:
        if "sourceFid" not in entry:
            continue
        for side in ("base", "next"):
            fid = entry["sourceFid"][side]
            if fid is None:
                continue
            key = f"{side}:{fid}"
            existing = fid_claims.get(key)
            if existing is not None and existing != entry["featureId"]:
                _ru_fail(503, "corrupt", "原生要素更新清单同一源表 FID 被多个身份引用")
            fid_claims[key] = entry["featureId"]
    catalogue_only_ids = []
    if "catalogueOnlyIds" in raw:
        if not isinstance(raw["catalogueOnlyIds"], list):
            _ru_fail(503, "corrupt", "原生要素更新清单 catalogueOnlyIds 无效")
        seen = set()
        for fid in raw["catalogueOnlyIds"]:
            if not _ru_valid_feature_id(fid) or fid in seen:
                _ru_fail(503, "corrupt", "原生要素更新清单 catalogueOnlyIds 无效")
            seen.add(fid)
            catalogue_only_ids.append(fid)
    return {"base": base, "entries": entries, "byFeature": by_feature,
            "catalogueOnlyIds": catalogue_only_ids}


def _ru_normalize_current(raw):
    if not isinstance(raw, dict):
        _ru_fail(503, "corrupt", "原生要素更新当前指针无效")
    if raw.get("schema") != ROOT_UPDATE_SCHEMA:
        _ru_fail(503, "corrupt", "原生要素更新当前指针 schema 无效")
    if not _ru_is_int(raw.get("generation")) or raw["generation"] < 0:
        _ru_fail(503, "corrupt", "原生要素更新当前指针 generation 无效")
    if not _ru_valid_sha(raw.get("version")):
        _ru_fail(503, "corrupt", "原生要素更新当前指针 version 无效")
    out = {"schema": raw["schema"], "generation": raw["generation"], "version": raw["version"]}
    if "baseVersion" in raw:
        if not _ru_valid_sha(raw["baseVersion"]):
            _ru_fail(503, "corrupt", "原生要素更新当前指针 baseVersion 无效")
        out["baseVersion"] = raw["baseVersion"]
    if "parentVersion" in raw:
        if raw["parentVersion"] is not None and not _ru_valid_sha(raw["parentVersion"]):
            _ru_fail(503, "corrupt", "原生要素更新当前指针 parentVersion 无效")
        out["parentVersion"] = raw["parentVersion"]
    if "scopes" in raw:
        if not isinstance(raw["scopes"], dict):
            _ru_fail(503, "corrupt", "原生要素更新当前指针 scopes 无效")
        out["scopes"] = raw["scopes"]
    if "activatedVersions" in raw:
        if not isinstance(raw["activatedVersions"], list) or len(raw["activatedVersions"]) > 256:
            _ru_fail(503, "corrupt", "原生要素更新当前指针 activatedVersions 无效")
        seen = set()
        versions = []
        for item in raw["activatedVersions"]:
            if not _ru_valid_sha(item) or item in seen:
                _ru_fail(503, "corrupt", "原生要素更新当前指针 activatedVersions 无效")
            seen.add(item)
            versions.append(item)
        out["activatedVersions"] = versions
    return out


def _ru_normalize_scope_ref(raw, scope_key):
    if not isinstance(raw, dict):
        _ru_fail(503, "corrupt", "原生要素更新范围索引无效")
    if not _ru_valid_sha(raw.get("sha256")):
        _ru_fail(503, "corrupt", "原生要素更新范围索引摘要无效")
    match = ROOT_UPDATE_MANIFEST_KEY_RE.match(str(raw.get("key") or ""))
    if not match or f"{match.group(1)}/{match.group(2)}" != scope_key or match.group(3) != raw["sha256"]:
        _ru_fail(503, "corrupt", "原生要素更新范围索引路径无效")
    if (not _ru_is_int(raw.get("bytes")) or raw["bytes"] < 1
            or raw["bytes"] > ROOT_UPDATE_LIMITS["maxManifestBytes"]):
        _ru_fail(503, "corrupt", "原生要素更新范围索引体积无效")
    return {"key": raw["key"], "bytes": raw["bytes"], "sha256": raw["sha256"]}


def _ru_validate_snapshot(raw):
    if not isinstance(raw, dict):
        _ru_fail(503, "corrupt", "原生要素更新版本无效")
    if raw.get("schema") != ROOT_UPDATE_SCHEMA:
        _ru_fail(503, "corrupt", "原生要素更新版本 schema 无效")
    if "version" in raw:
        _ru_fail(503, "corrupt", "原生要素更新版本不得包含自身 version")
    if not _ru_valid_sha(raw.get("baseVersion")):
        _ru_fail(503, "corrupt", "原生要素更新版本缺少 baseVersion")
    if raw.get("parentVersion") is not None and not _ru_valid_sha(raw.get("parentVersion")):
        _ru_fail(503, "corrupt", "原生要素更新版本 parentVersion 无效")
    if not isinstance(raw.get("scopes"), dict):
        _ru_fail(503, "corrupt", "原生要素更新版本缺少 scopes")
    return {"schema": raw["schema"], "baseVersion": raw["baseVersion"],
            "parentVersion": raw.get("parentVersion"), "scopes": raw["scopes"]}


def _ru_validate_scopes(scopes):
    if not isinstance(scopes, dict):
        _ru_fail(503, "corrupt", "原生要素更新版本 scopes 无效")
    normalized = {}
    for scope_key in scopes:
        if not isinstance(scope_key, str) or not ROOT_UPDATE_SCOPE_RE.fullmatch(scope_key):
            _ru_fail(503, "corrupt", "原生要素更新版本 scopes 键无效")
        normalized[scope_key] = _ru_normalize_scope_ref(scopes[scope_key], scope_key)
    return normalized


def _ru_load_activation(root, contract, explicit_version):
    base_version = contract.get("baseVersion") or contract.get("versionId")
    if not _ru_valid_sha(base_version):
        _ru_fail(503, "corrupt", "原生要素更新基线版本无效", contract)
    if explicit_version is not None and not _ru_valid_sha(explicit_version):
        _ru_fail(400, "invalid_request", "更新版本必须是 64 位小写十六进制", contract)

    current_raw = _root_read_bytes(
        root, ROOT_UPDATE_PREFIX + "current.json", ROOT_UPDATE_LIMITS["maxCurrentBytes"],
        "原生要素更新当前指针", optional=True,
    )
    if current_raw is None:
        if explicit_version is not None:
            _ru_fail(404, "not_found", "未找到已激活的原生要素更新版本", contract)
        return None
    current = _ru_normalize_current(_root_parse_json(current_raw, "原生要素更新当前指针"))
    version = current["version"]
    if explicit_version is not None:
        activated = {current["version"], *current.get("activatedVersions", [])}
        if explicit_version not in activated:
            _ru_fail(404, "not_found", "未找到已激活的原生要素更新版本", contract)
        version = explicit_version

    version_bytes = _root_read_bytes(
        root, f"{ROOT_UPDATE_PREFIX}versions/{version}.json",
        ROOT_UPDATE_LIMITS["maxVersionBytes"], "原生要素更新版本", optional=True,
    )
    if version_bytes is None:
        if explicit_version is not None:
            _ru_fail(404, "not_found", "未找到指定原生要素更新版本", contract)
        _ru_fail(503, "unavailable", "原生要素更新版本暂不可用", contract)
    if _root_sha_bytes(version_bytes) != version:
        _ru_fail(503, "corrupt", "原生要素更新版本摘要校验失败", contract)
    snapshot_raw = _ru_validate_snapshot(_root_parse_json(version_bytes, "原生要素更新版本"))
    scopes = _ru_validate_scopes(snapshot_raw["scopes"])

    if "baseVersion" in current and current["baseVersion"] != snapshot_raw["baseVersion"]:
        _ru_fail(503, "corrupt", "原生要素更新当前指针 baseVersion 不一致", contract)
    if version == current["version"]:
        if "parentVersion" in current and current["parentVersion"] != snapshot_raw["parentVersion"]:
            _ru_fail(503, "corrupt", "原生要素更新当前指针 parentVersion 不一致", contract)
        if "scopes" in current:
            if _ru_canonical(current["scopes"]) != _ru_canonical(snapshot_raw["scopes"]):
                _ru_fail(503, "corrupt", "原生要素更新当前指针 scopes 不一致", contract)
    if snapshot_raw["baseVersion"] != base_version:
        _ru_fail(409, "stale_base_version", "原生要素更新版本基线不匹配", contract)
    return {
        "activeVersion": version,
        "baseVersion": snapshot_raw["baseVersion"],
        "parentVersion": snapshot_raw["parentVersion"],
        "scopes": scopes,
        "generation": current["generation"],
        "explicit": explicit_version is not None,
    }


def _ru_load_scope_updates(root, contract, activation, year, level):
    scope_key = f"{year}/{level}"
    if scope_key not in activation.get("scopes", {}):
        return None
    ref = activation["scopes"][scope_key]
    raw_bytes = _root_read_bytes(root, ref["key"], ROOT_UPDATE_LIMITS["maxManifestBytes"],
                                 "原生要素更新清单", optional=True)
    if raw_bytes is None:
        _ru_fail(503, "unavailable", "原生要素更新清单暂不可用", contract)
    if len(raw_bytes) != ref["bytes"]:
        _ru_fail(503, "corrupt", "原生要素更新清单体积不一致", contract)
    if _root_sha_bytes(raw_bytes) != ref["sha256"]:
        _ru_fail(503, "corrupt", "原生要素更新清单摘要校验失败", contract)
    manifest = _ru_validate_manifest(_root_parse_json(raw_bytes, "原生要素更新清单"), year, level)
    base = manifest["base"]
    if base["baseVersion"] != activation["baseVersion"] or base["baseVersion"] != contract.get("baseVersion"):
        _ru_fail(409, "stale_base_version", "原生要素更新清单基线版本不匹配", contract)
    if base["rootIndexSha256"] != contract.get("rootIndexSha256"):
        _ru_fail(409, "stale_base_version", "原生要素更新清单根索引基线不匹配", contract)
    expected_manifest_sha = contract.get("manifestSha256")
    if base["manifestSha256"] != expected_manifest_sha:
        _ru_fail(409, "stale_base_version", "原生要素更新清单总清单基线不匹配", contract)
    return {
        "year": year,
        "level": level,
        "key": ref["key"],
        "sha256": ref["sha256"],
        "base": base,
        "entries": manifest["entries"],
        "byFeature": manifest["byFeature"],
        "catalogueOnlyIds": manifest["catalogueOnlyIds"],
    }


def _ru_load_patch_object(root, entry, year, level, base_version=None):
    if not isinstance(entry, dict) or not _ru_valid_feature_id(entry.get("featureId")):
        _ru_fail(503, "corrupt", "原生要素补丁索引无效")
    expected_key = f"{ROOT_PATCH_PREFIX}{year}/{level}/{entry.get('sha256')}.json"
    if entry.get("key") != expected_key:
        _ru_fail(503, "corrupt", "原生要素补丁路径无效")
    if (not _ru_is_int(entry.get("bytes"))
            or not (1 <= entry["bytes"] <= ROOT_UPDATE_LIMITS["maxPatchBytes"])):
        _ru_fail(413, "too_large", "原生要素补丁体积无效")
    raw_bytes = _root_read_bytes(root, entry["key"], ROOT_UPDATE_LIMITS["maxPatchBytes"],
                                 "原生要素补丁", optional=True)
    if raw_bytes is None:
        _ru_fail(503, "unavailable", "原生要素补丁暂不可用")
    if len(raw_bytes) != entry["bytes"]:
        _ru_fail(503, "corrupt", "原生要素补丁体积不一致")
    if _root_sha_bytes(raw_bytes) != entry["sha256"]:
        _ru_fail(503, "corrupt", "原生要素补丁摘要校验失败")
    raw = _root_parse_json(raw_bytes, "原生要素补丁")
    expected = {"year": year, "level": level, "featureId": entry["featureId"],
                "sourceTable": entry.get("sourceTable")}
    if _ru_valid_sha(base_version):
        expected["baseVersion"] = base_version
    patch = _ru_validate_patch(raw, expected)
    from_province = patch["from"]["provinceCode"] if patch.get("from") else None
    to_province = patch["to"]["provinceCode"] if patch.get("to") else None
    if "fromProvince" in entry and entry.get("fromProvince") != from_province:
        _ru_fail(503, "corrupt", "原生要素补丁 fromProvince 与索引不一致")
    if "toProvince" in entry and entry.get("toProvince") != to_province:
        _ru_fail(503, "corrupt", "原生要素补丁 toProvince 与索引不一致")
    old_bbox = patch["from"]["bbox"] if patch.get("from") else None
    new_bbox = patch["to"]["bbox"] if patch.get("to") else None
    if "oldBBox" in entry and not _ru_same_bbox(entry.get("oldBBox"), old_bbox):
        _ru_fail(503, "corrupt", "原生要素补丁 oldBBox 与索引不一致")
    if "newBBox" in entry and not _ru_same_bbox(entry.get("newBBox"), new_bbox):
        _ru_fail(503, "corrupt", "原生要素补丁 newBBox 与索引不一致")
    if "baseFeatureSha256" in entry and entry.get("baseFeatureSha256") != patch.get("baseFeatureSha256"):
        _ru_fail(503, "corrupt", "原生要素补丁 baseFeatureSha256 与索引不一致")
    if "sourceFid" in entry:
        ef = entry.get("sourceFid") or {}
        pf = patch.get("sourceFid") or {}
        if ef.get("base") != pf.get("base") or ef.get("next") != pf.get("next"):
            _ru_fail(503, "corrupt", "原生要素补丁 sourceFid 与索引不一致")
    out = dict(patch)
    out.update({
        "key": entry["key"],
        "bytes": entry["bytes"],
        "sha256": entry["sha256"],
        "entry": entry,
        "fromProvince": from_province,
        "toProvince": to_province,
        "oldBBox": old_bbox,
        "newBBox": new_bbox,
        "catalogueOnly": entry.get("catalogueOnly") is True or patch.get("catalogueOnly") is True,
    })
    return out


def _ru_entry_relevant(entry, province_filter):
    if province_filter is None:
        return True
    if "fromProvince" not in entry and "toProvince" not in entry:
        return True
    frm = entry.get("fromProvince") if "fromProvince" in entry else None
    to = entry.get("toProvince") if "toProvince" in entry else None
    if frm is None and to is None:
        return True
    return frm == province_filter or to == province_filter


def _ru_select_patch_feature(patch, province_filter):
    frm = patch.get("fromProvince")
    to = patch.get("toProvince")
    feature = patch["to"]["feature"] if patch.get("to") else patch.get("feature")
    if province_filter is None:
        return True, feature
    if to == province_filter:
        return True, feature
    if frm == province_filter:
        return True, None
    return False, None


def _ru_apply_patches(features, patches, province_filter, catalogue_ids):
    if not patches:
        present = {f["properties"]["featureId"] for f in features
                   if isinstance(f, dict) and isinstance(f.get("properties"), dict)}
        return features, sorted({fid for fid in (catalogue_ids or []) if fid in present})
    by_id = {}
    for patch in patches:
        fid = patch.get("featureId")
        if not _ru_valid_feature_id(fid):
            _ru_fail(503, "corrupt", "原生要素补丁身份无效")
        if fid in by_id:
            _ru_fail(503, "corrupt", "同一范围存在重复补丁身份")
        by_id[fid] = patch
    base_cat = set(catalogue_ids or [])
    patch_cat = {p["featureId"] for p in patches
                 if p.get("catalogueOnly") is True or (p.get("entry") or {}).get("catalogueOnly") is True}
    seen = set()
    applied = []
    for feature in features:
        props = feature.get("properties") if isinstance(feature, dict) else None
        fid = props.get("featureId") if isinstance(props, dict) else None
        if not _ru_valid_feature_id(fid):
            _ru_fail(503, "corrupt", "原生要素补丁基础要素标识无效")
        if fid in seen:
            _ru_fail(503, "corrupt", "同一范围基础要素身份重复")
        seen.add(fid)
        patch = by_id.pop(fid, None)
        if patch is None:
            if province_filter is not None and props.get("provinceCode") != province_filter:
                continue
            applied.append(feature)
            continue
        matched, selected = _ru_select_patch_feature(patch, province_filter)
        if not matched:
            _ru_fail(503, "corrupt", "原生要素补丁身份与查询范围不一致")
        if selected is not None:
            applied.append(selected)
    for patch in by_id.values():
        matched, selected = _ru_select_patch_feature(patch, province_filter)
        if matched and selected is not None:
            applied.append(selected)
    present = {f["properties"]["featureId"] for f in applied}
    cats = sorted({fid for fid in (base_cat | patch_cat) if fid in present})
    return applied, cats


def _ru_apply_scope_updates(root, contract, year, level, features, catalogue_ids,
                            province_filter, feature_id):
    activation = contract.get("updateState")
    if not activation:
        return features, catalogue_ids
    scope_updates = _ru_load_scope_updates(root, contract, activation, year, level)
    if not scope_updates:
        return features, catalogue_ids
    if feature_id is not None:
        entry = scope_updates["byFeature"].get(feature_id)
        if entry is not None:
            patch = _ru_load_patch_object(root, entry, year, level,
                                          base_version=scope_updates["base"]["baseVersion"])
            matched, selected = _ru_select_patch_feature(patch, province_filter)
            if matched and selected is not None:
                cats = [feature_id] if patch.get("catalogueOnly") is True else []
                return [selected], cats
            return [], []
        filtered = [f for f in features
                    if isinstance(f, dict) and isinstance(f.get("properties"), dict)
                    and str(f["properties"].get("featureId", "")) == feature_id]
        present = {f["properties"]["featureId"] for f in filtered}
        return filtered, sorted({fid for fid in (catalogue_ids or []) if fid in present})
    patches = []
    for entry in scope_updates["entries"]:
        if not _ru_entry_relevant(entry, province_filter):
            continue
        patches.append(_ru_load_patch_object(root, entry, year, level,
                                             base_version=scope_updates["base"]["baseVersion"]))
    return _ru_apply_patches(features, patches, province_filter, catalogue_ids)


def _root_load_contract(root, explicit_version=None):
    contract = _root_load_base_contract(root)
    base_version = contract.get("versionId")
    contract["baseVersion"] = base_version
    contract["updateState"] = None
    activation = _ru_load_activation(root, contract, explicit_version)
    if activation is not None:
        contract["updateState"] = activation
        if contract.get("manifestSha256") is not None:
            base_text = f"manifest:{contract['manifestSha256']}:root:{contract['rootIndexSha256']}"
        else:
            base_text = f"root:{contract['rootIndexSha256']}"
        contract["versionId"] = _root_sha_bytes(
            f"updates:{activation['activeVersion']}:{base_text}".encode("utf-8")
        )
    return contract


def _root_lookup_scope(features, province, feature_id):
    out = []
    for feature in features:
        props = feature.get("properties") if isinstance(feature, dict) and isinstance(feature.get("properties"), dict) else {}
        if province is not None and str(props.get("provinceCode", "")) != province:
            continue
        if feature_id is not None and str(props.get("featureId", "")) != feature_id:
            continue
        out.append(feature)
    return out


def _handle_root_native(handler, root, query):
    try:
        version_raw = catalog._q(query, "version")
        if version_raw is not None and not _ru_valid_sha(version_raw):
            _root_fail(400, "invalid_request", "更新版本必须是 64 位小写十六进制")
        contract = _root_load_contract(root, version_raw)
        year = catalog._parse_year(query)
        if year is None:
            return _root_error_response(handler, 400, "invalid_request", "year 必须是 1949 至 2026 的四位年份")
        level = catalog._q(query, "level")
        if level not in LEVELS:
            return _root_error_response(handler, 400, "invalid_request", "level 必须是 province、prefecture 或 county")
        province = catalog._q(query, "province")
        if province is None or province == "":
            return _root_error_response(handler, 400, "invalid_request", "缺少 province 参数")
        if province != "all" and not _PROVINCE_RE.fullmatch(province):
            return _root_error_response(handler, 400, "invalid_request", "province 必须是六位省级代码，或 all")
        feature_id = catalog._q(query, "featureId")
        if feature_id is not None and not _FEATURE_ID_RE.fullmatch(feature_id):
            return _root_error_response(handler, 400, "invalid_request", "featureId 参数无效")
        _root_ensure_scope_allowed(contract, year, level, province)
        root_data = contract["_rootData"]
        year_meta = (root_data.get("years") or {}).get(str(year))
        if not isinstance(year_meta, dict):
            _root_fail(404, "not_found", "未找到该年份的原生要素数据", contract)
        expected_key = f"{ROOT_PREFIX}index/{year}.json"
        if (year_meta.get("key") != expected_key or not _root_is_int(year_meta.get("bytes"))
                or year_meta["bytes"] < 1 or year_meta["bytes"] > ROOT_MAX_INDEX_BYTES
                or not isinstance(year_meta.get("sha256"), str) or not ROOT_SHA_RE.fullmatch(year_meta["sha256"])):
            _root_fail(503, "corrupt", "原生要素索引无效", contract)
        yraw = _root_read_bytes(root, expected_key, ROOT_MAX_INDEX_BYTES, "原生要素索引")
        if not yraw:
            _root_fail(503, "unavailable", "原生要素索引暂不可用", contract)
        if len(yraw) != year_meta["bytes"]:
            _root_fail(503, "corrupt", "原生要素索引体积不一致", contract)
        if _root_sha_bytes(yraw) != year_meta["sha256"]:
            _root_fail(503, "corrupt", "原生要素索引校验失败", contract)
        year_index = _root_parse_json(yraw, "原生要素索引")
        _root_validate_header(year_index, "原生要素索引")
        if year_index.get("year") != year or not isinstance(year_index.get("levels"), dict):
            _root_fail(503, "corrupt", "原生要素索引无效", contract)
        if contract.get("fullCoverage") is True:
            contract["nationwideForYear"] = False
            _root_verify_year(contract, year, year_index)
        levels = year_index["levels"]
        features = []
        catalogue_ids = []
        patch_province_filter = None
        if level == "province":
            entries = levels.get(level)
            if not isinstance(entries, dict):
                _root_fail(404, "not_found", "未找到对应原生要素数据", contract)
            if province == "all":
                if "all" not in entries:
                    _root_fail(404, "not_found", "未找到对应原生要素数据", contract)
                features, catalogue_ids = _root_read_scope_entry(root, contract, year, level, "all", entries["all"])
                patch_province_filter = None
            elif province in entries:
                features, catalogue_ids = _root_read_scope_entry(root, contract, year, level, province, entries[province])
                patch_province_filter = province
            elif "all" in entries:
                all_features, _ = _root_read_scope_entry(root, contract, year, level, "all", entries["all"])
                features = _root_lookup_scope(all_features, province, feature_id)
                catalogue_ids = []
                patch_province_filter = province
            else:
                _root_fail(404, "not_found", "未找到对应原生要素数据", contract)
        else:
            entries = levels.get(level)
            if not isinstance(entries, dict):
                _root_fail(404, "not_found", "未找到对应原生要素数据", contract)
            if province == "all":
                if "all" in entries:
                    features, catalogue_ids = _root_read_scope_entry(root, contract, year, level, "all", entries["all"])
                else:
                    codes = sorted(code for code in entries.keys() if _PROVINCE_RE.fullmatch(str(code)))
                    if not codes:
                        _root_fail(404, "not_found", "未找到对应原生要素数据", contract)
                    for code in codes:
                        part, part_cat = _root_read_scope_entry(root, contract, year, level, code, entries[code])
                        features.extend(part)
                        catalogue_ids.extend(part_cat)
                patch_province_filter = None
            else:
                if province not in entries:
                    _root_fail(404, "not_found", "未找到对应原生要素数据", contract)
                features, catalogue_ids = _root_read_scope_entry(root, contract, year, level, province, entries[province])
                patch_province_filter = province
        features, catalogue_ids = _ru_apply_scope_updates(
            root, contract, year, level, features, catalogue_ids,
            patch_province_filter, feature_id,
        )
        if feature_id is not None:
            filters = []
            for feature in features:
                props = feature.get("properties") if isinstance(feature, dict) else {}
                if str((props or {}).get("featureId", "")) == feature_id:
                    filters.append(feature)
            features = filters
        present_ids = {str((f.get("properties") or {}).get("featureId")) for f in features
                       if isinstance(f, dict) and isinstance(f.get("properties"), dict)}
        catalogue_ids = sorted({fid for fid in catalogue_ids if isinstance(fid, str) and fid in present_ids})
        payload = {
            "type": "FeatureCollection",
            "year": year,
            "level": level,
            "province": province,
            "precision": "native",
            "features": features,
            "catalogueOnlyIds": catalogue_ids,
            **_root_contract_payload(contract),
        }
        if feature_id is not None:
            payload["featureId"] = feature_id
        return _root_send_json(handler, 200, payload, contract)
    except RootContractError as exc:
        return _root_error_response(handler, exc.status, exc.code, exc.message, exc.context)


def _root_meta_scope_requested(query):
    return isinstance(query, dict) and ("year" in query or "level" in query)


def _root_meta_query_single(query, name):
    if not isinstance(query, dict) or name not in query:
        _root_fail(400, "invalid_request", f"缺少 {name} 参数")
    raw = query.get(name)
    if isinstance(raw, (list, tuple)):
        if len(raw) == 0:
            _root_fail(400, "invalid_request", f"缺少 {name} 参数")
        if len(raw) > 1:
            _root_fail(400, "invalid_request", f"{name} 参数重复")
        raw = raw[0]
    if not isinstance(raw, str):
        return ""
    return raw


def _root_meta_validate_query(query):
    year_raw = _root_meta_query_single(query, "year")
    if not _YEAR_RE.fullmatch(year_raw):
        _root_fail(400, "invalid_request", "year 必须是 1949 至 2026 的四位年份")
    year = int(year_raw)
    if not FIRST_YEAR <= year <= LAST_YEAR:
        _root_fail(400, "invalid_request", "year 必须是 1949 至 2026 的四位年份")
    level_raw = _root_meta_query_single(query, "level")
    if level_raw not in LEVELS:
        _root_fail(400, "invalid_request", "level 必须是 province、prefecture 或 county")
    for key in query.keys():
        if key not in ("year", "level"):
            _root_fail(400, "invalid_request", f"未知参数 {key}")
    return year, level_raw


def _root_valid_scope_bbox(bbox):
    if bbox is None:
        return True
    if not isinstance(bbox, list) or len(bbox) != 4:
        return False
    for value in bbox:
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value)):
            return False
    min_lon, min_lat, max_lon, max_lat = bbox
    return (min_lon >= -180 and max_lon <= 180
            and min_lat >= -90 and max_lat <= 90
            and min_lon <= max_lon and min_lat <= max_lat)


def _root_load_year_index(root, contract, year):
    root_data = contract.get("_rootData")
    year_meta = (root_data.get("years") or {}).get(str(year)) if isinstance(root_data, dict) else None
    if not isinstance(year_meta, dict):
        _root_fail(404, "not_found", "未找到该年份的原生要素数据", contract)
    expected_key = f"{ROOT_PREFIX}index/{year}.json"
    if (year_meta.get("key") != expected_key or not _root_is_int(year_meta.get("bytes"))
            or year_meta["bytes"] < 1 or year_meta["bytes"] > ROOT_MAX_INDEX_BYTES
            or not isinstance(year_meta.get("sha256"), str)
            or not ROOT_SHA_RE.fullmatch(year_meta["sha256"])):
        _root_fail(503, "corrupt", "原生要素索引无效", contract)
    yraw = _root_read_bytes(root, expected_key, ROOT_MAX_INDEX_BYTES, "原生要素索引")
    if not yraw:
        _root_fail(503, "unavailable", "原生要素索引暂不可用", contract)
    if len(yraw) != year_meta["bytes"]:
        _root_fail(503, "corrupt", "原生要素索引体积不一致", contract)
    if _root_sha_bytes(yraw) != year_meta["sha256"]:
        _root_fail(503, "corrupt", "原生要素索引校验失败", contract)
    year_index = _root_parse_json(yraw, "原生要素索引")
    _root_validate_header(year_index, "原生要素索引")
    if year_index.get("year") != year or not isinstance(year_index.get("levels"), dict):
        _root_fail(503, "corrupt", "原生要素索引无效", contract)
    if contract.get("fullCoverage") is True:
        contract["nationwideForYear"] = False
        _root_verify_year(contract, year, year_index)
    return year_index["levels"]


def _root_scope_bboxes_payload(contract, levels, year, level):
    entries = levels.get(level) if isinstance(levels, dict) else None
    if not isinstance(entries, dict):
        _root_fail(404, "not_found", "未找到对应原生要素数据", contract)
    provinces = []
    with_bbox = 0
    without_bbox = 0
    for code in sorted(entries.keys()):
        if not isinstance(code, str) or not _PROVINCE_RE.fullmatch(code):
            continue
        try:
            _root_ensure_scope_allowed(contract, year, level, code)
        except RootContractError as exc:
            if exc.status == 404:
                continue
            raise
        if contract.get("fullCoverage") is not True:
            cov = contract.get("coverage") if isinstance(contract.get("coverage"), dict) else {}
            scope_id = f"{year}/{level}/{code}"
            explicit_scope = isinstance(cov.get("scopeIds"), list) and scope_id in cov["scopeIds"]
            explicit_product = (
                isinstance(cov.get("years"), list)
                and str(year) in {str(y) for y in cov["years"]}
                and isinstance(cov.get("levels"), list) and level in cov["levels"]
                and isinstance(cov.get("provinces"), list) and code in cov["provinces"]
            )
            if not explicit_scope and not explicit_product:
                continue
        raw = entries[code]
        if not isinstance(raw, dict):
            _root_fail(503, "corrupt", "原生要素分片索引无效", contract)
        _root_parse_entry(raw, year, level, code, contract)
        if "bbox" in raw:
            if not _root_valid_scope_bbox(raw["bbox"]):
                _root_fail(503, "corrupt", "原生要素范围 bbox 无效", contract)
            bbox = raw["bbox"]
            provinces.append({"code": code, "bbox": None if bbox is None else list(bbox)})
            with_bbox += 1
        else:
            without_bbox += 1
    state = "no-bbox" if with_bbox == 0 else ("complete" if without_bbox == 0 else "partial")
    return {"year": year, "level": level, "state": state, "provinces": provinces}


def _root_scoped_level_counts(contract, levels, year):
    """Same additive counts contract as cloud/native-features.mjs scopedLevelCountsPayload.

    Counts come only from the already root/year-locked native year index; no
    shard/chunk geometry is read. Full roots stay strict (corrupt/missing counts
    fail closed); partial roots degrade omitted fields to null.
    """
    records = {level: None for level in LEVELS}
    catalogue_only = {level: None for level in LEVELS}
    scope_000000 = {level: None for level in LEVELS}
    strict = bool(contract and (contract.get("fullCoverage") is True or contract.get("mode") == "full"))

    def safe_features(value):
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0

    def fail_counts():
        _root_fail(503, "corrupt", "原生要素索引计数无效", contract)

    for level in LEVELS:
        entries = levels.get(level) if isinstance(levels, dict) else None
        if not isinstance(entries, dict):
            if strict:
                fail_counts()
            continue
        count = 0
        catalogue = 0
        carrier = 0
        count_known = True
        catalogue_known = True
        carrier_known = True
        if level == "province":
            all_entry = entries.get("all")
            if not isinstance(all_entry, dict):
                if strict:
                    fail_counts()
                count_known = False
            else:
                parsed_all = _root_parse_entry(all_entry, year, level, "all", contract)
                if not safe_features(parsed_all.get("features")):
                    if strict:
                        fail_counts()
                    count_known = False
                else:
                    count = parsed_all["features"]
            if "000000" in entries:
                parsed_carrier = _root_parse_entry(entries["000000"], year, level, "000000", contract)
                if not safe_features(parsed_carrier.get("features")):
                    if strict:
                        fail_counts()
                    carrier_known = False
                else:
                    carrier = parsed_carrier["features"]
        for scope in entries:
            if scope == "all":
                continue
            if not isinstance(scope, str) or not _PROVINCE_RE.fullmatch(scope):
                fail_counts()
            parsed = _root_parse_entry(entries[scope], year, level, scope, contract)
            features = parsed.get("features")
            if not safe_features(features):
                if strict:
                    fail_counts()
                if level != "province":
                    count_known = False
                if scope == "000000":
                    carrier_known = False
            elif level != "province":
                count += features
                if scope == "000000":
                    carrier = features
            catalogue += len(parsed.get("catalogueOnlyIds") or [])
        records[level] = count if count_known else None
        catalogue_only[level] = catalogue if catalogue_known else None
        scope_000000[level] = carrier if carrier_known else None

    def sum_known(group):
        total = 0
        known = False
        for level in LEVELS:
            value = group[level]
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                total += value
                known = True
        return total if known else None

    return {
        "levelCounts": {"year": year, **records, "total": sum_known(records)},
        "catalogueOnly": {**catalogue_only, "total": sum_known(catalogue_only)},
        "scope000000": {**scope_000000, "total": sum_known(scope_000000)},
    }


def _handle_root_meta(handler, query=None):
    try:
        query = query if isinstance(query, dict) else {}
        scope_requested = _root_meta_scope_requested(query)
        year = level = None
        if scope_requested:
            year, level = _root_meta_validate_query(query)
        root = _root_dir_from_env()
        if root is None:
            contract = _local_gpkg_contract()
            payload = {
                "ok": True,
                "precision": "native",
                **_local_gpkg_contract_payload(contract),
            }
            if scope_requested:
                payload["bboxScopes"] = {"year": year, "level": level,
                                         "state": "no-bbox", "provinces": []}
            return _root_send_json(handler, 200, payload, contract)
        contract = _root_load_contract(root)
        if not scope_requested:
            contract["nationwideForYear"] = False
            payload = {"ok": True, **_root_contract_payload(contract)}
            return _root_send_json(handler, 200, payload, contract)
        levels = _root_load_year_index(root, contract, year)
        bbox_scopes = _root_scope_bboxes_payload(contract, levels, year, level)
        counts = _root_scoped_level_counts(contract, levels, year)
        payload = {
            "ok": True,
            **_root_contract_payload(contract),
            "bboxScopes": bbox_scopes,
            "levelCounts": counts["levelCounts"],
            "catalogueOnly": counts["catalogueOnly"],
            "scope000000": counts["scope000000"],
        }
        return _root_send_json(handler, 200, payload, contract)
    except RootContractError as exc:
        error_contract = _root_error_contract_view(exc.context)
        payload = {"ok": False, "error": exc.message, "code": exc.code,
                   "precision": "native", **_root_contract_payload(error_contract)}
        return _root_send_json(handler, exc.status, payload, error_contract)


def handle(handler, query=None, *args):
    """Dispatch /api/native-features and /api/native-features-meta.

    Supports both 891/b43 old dispatch handle(handler, path, query) and e0
    query-only dispatch handle(handler, query).
    """
    path = API_PATH
    if isinstance(query, str):
        path = query
        query = args[0] if args and isinstance(args[0], dict) else {}
    elif args and isinstance(args[0], dict):
        query = args[0]
    norm_path = (path or API_PATH).rstrip("/") or "/"
    if norm_path not in (API_PATH, API_PATH + "-meta"):
        return False
    if not isinstance(query, dict):
        query = {}
    address = getattr(handler, "client_address", None)
    if address is not None and not catalog._is_local(handler):
        return _error(handler, 403, "仅允许本机回环访问")
    method = getattr(handler, "command", "GET")
    if method != "GET":
        return _error(handler, 405, "仅支持 GET 请求")
    if norm_path == API_PATH + "-meta":
        return _handle_root_meta(handler, query)
    try:
        root = _root_dir_from_env()
    except RootContractError as exc:
        return _root_error_response(handler, exc.status, exc.code, exc.message, exc.context)
    if root is not None:
        return _handle_root_native(handler, root, query)
    return _handle_gpkg(handler, query)
