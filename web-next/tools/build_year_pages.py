#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CTAmap 年度静态页与 sitemap-years.xml 生成器（标准库、只读数据源）。

输出（仅这些路径会被写入，不清理 dist，不改旧站文件，不替换 sitemap.xml）：
  dist/years/1949/index.html ... dist/years/2026/index.html  共 78 页
  dist/sitemap-years.xml

数据源（全部只读；路径经项目根 local_paths.get_path 解析，不含硬编码盘符）：
  - CTAMAP_CATALOG      年度目录 manifest：省地县真实数量、省级分流目录
  - CTAMAP_R1_GPKG_DIR  从同层 CTAmap_1949_2026_R1/data/ctamap.sqlite 读版本信息与原生记录数
  - CTAMAP_GRADED_DIR   1949–1979 分级参考年度报告（主层/受限层/名录层）
  - CTAMAP_R2_GPKG_DIR  1995–1999 R2 修正版 GPKG（仅用于展示 R2 下载与 R1 展示差异）
  - CTAMAP_ISLAND_DIR   若存在 YYYY.json，则在该年页面加“修正年份标注”（不展示清单内部字段）

运行：
  python tools/build_year_pages.py [--dist DIR] [--island-dir DIR]
  python tools/build_year_pages.py --public-root PUBLIC_ROOT [--dist DIR]
      （云端公开简化版：只读 PUBLIC_ROOT/packages/YYYY/catalog.json 与
       PUBLIC_ROOT/downloads/index.json，输出公开简化年度页；默认写回 PUBLIC_ROOT）
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

SITE_ROOT = Path(__file__).resolve().parent.parent
if str(SITE_ROOT) not in sys.path:
    sys.path.insert(0, str(SITE_ROOT))

try:
    import local_paths  # type: ignore
except Exception:  # pragma: no cover - 由调用方给出明确报错
    local_paths = None

SITE_ORIGIN = "https://www.shengshixian.com"
FIRST_YEAR = 1949
LAST_YEAR = 2026
YEARS = tuple(range(FIRST_YEAR, LAST_YEAR + 1))
GRADE_YEARS = frozenset(range(1949, 1980))
R2_YEARS = frozenset(range(1995, 2000))
LEVELS = ("province", "prefecture", "county")
LEVEL_CN = {"province": "省级", "prefecture": "地级", "county": "县级"}

_CODE6_RE = re.compile(r"^[0-9]{6}$")
_ISLAND_REVISION = "neilingding-island"
_PUBLIC_NAME_MAX = 128
_PUBLIC_URL_MAX = 500
_PUBLIC_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
_PUBLIC_REVISION_LABELS = {"neilingding-island": "内伶仃岛归属修正"}

BASIS_LABELS = {
    "partitioned_not_unified_jan1": "分区建国初期：按各分区资料时间分别观察，不是全国统一元旦状态。",
    "nominal_old06_unverified": "名义年初：旧 06 源年份按名义年份登记，实际时点未逐界证实。",
    "jan1_label_actual_geom_year_variable": "标注为年初（1 月 1 日），但行级几何年份可变，需结合质量表使用。",
    "jan1_snapshot": "年初快照：以当年 1 月 1 日为标注时点（年内事件另按证据日期记录）。",
}

QUALITY_LABELS = {
    "reference": "参考级",
    "research": "研究级",
}


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def esc(value) -> str:
    """HTML 文本/属性统一转义。"""
    return html.escape("" if value is None else str(value), quote=True)


def open_ro(path: Path, immutable: bool = False) -> sqlite3.Connection:
    path = Path(path).resolve(strict=True)
    uri = path.as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
    con = sqlite3.connect(uri, uri=True)
    con.execute("PRAGMA query_only=ON")
    return con


def get_config_path(env_name: str, explicit: str | None = None) -> Path | None:
    """按 显式参数 -> 环境变量 -> local_paths.get_path 解析路径。"""
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_value = os.environ.get(env_name)
    if env_value and env_value.strip():
        return Path(env_value.strip()).expanduser().resolve()
    if local_paths is not None:
        try:
            return Path(local_paths.get_path(env_name)).resolve()
        except Exception:
            return None
    return None


def resolve_year_db_path(explicit: str | None = None, r1_gpkg_dir: Path | None = None) -> Path:
    """本地 R1 年库路径；始终只读。"""
    if explicit:
        return Path(explicit).expanduser().resolve()
    for env_name in ("CTAMAP_YEAR_DB", "CTAMAP_R1_YEAR_DB"):
        env_value = os.environ.get(env_name)
        if env_value and env_value.strip():
            return Path(env_value.strip()).expanduser().resolve()
    if local_paths is not None:
        try:
            return Path(local_paths.get_path("CTAMAP_R1_YEAR_DB")).resolve()
        except Exception:
            pass
    if r1_gpkg_dir is not None:
        return (r1_gpkg_dir.parent / "CTAmap_1949_2026_R1" / "data" / "ctamap.sqlite").resolve()
    return (SITE_ROOT.parent / "CTAmap_1949_2026_R1" / "data" / "ctamap.sqlite").resolve()


# ---------------------------------------------------------------------------
# 数据读取
# ---------------------------------------------------------------------------

def load_catalog_manifest(catalog_path: Path) -> dict:
    """只读 catalog SQLite manifest，返回 {year: entry} 归一化结构。"""
    with open_ro(catalog_path) as con:
        row = con.execute("SELECT body FROM manifest ORDER BY rowid LIMIT 1").fetchone()
    if not row:
        raise RuntimeError(f"年度目录缺少 manifest：{catalog_path}")
    raw = json.loads(row[0])
    entries = raw.get("years") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        raise RuntimeError("年度目录 manifest 缺少 years 列表")

    result = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        year = item.get("year")
        if isinstance(year, bool) or not isinstance(year, int) or year not in YEARS:
            continue
        raw_levels = item.get("levels") or {}
        levels = {}
        for level in LEVELS:
            cleaned = []
            for entry in raw_levels.get(level, []) or []:
                if not isinstance(entry, dict):
                    continue
                count = entry.get("count")
                if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                    count = 0
                cleaned.append(
                    {
                        "code": str(entry.get("code") or ""),
                        "name": str(entry.get("name") or ""),
                        "count": count,
                    }
                )
            levels[level] = cleaned
        result[year] = {
            "year": year,
            "sourceYear": item.get("sourceYear", year),
            "inherited": bool(item.get("inherited", False)),
            "date": str(item.get("date") or f"{year}-01-01"),
            "levels": levels,
        }
    missing = [y for y in YEARS if y not in result]
    if missing:
        raise RuntimeError(f"年度目录缺少年份：{missing[:8]}（共 {len(missing)} 年）")
    return result


def load_catalog_from_gpkg(r1_gpkg_dir: Path, year: int) -> dict:
    """目录缺失时的只读回退：从 R1 年度 GeoPackage 读取省级分流。"""
    gpkg = r1_gpkg_dir / f"T{year}.gpkg"
    with open_ro(gpkg, immutable=True) as con:
        provs = con.execute(f"SELECT 省级码, 省 FROM T{year}_province").fetchall()
        provinces = []
        used = set()
        for code, name in provs:
            code = str(code or "")
            used.add(code)
            provinces.append({"code": code, "name": str(name or ""), "count": 1})
        levels = {"province": provinces, "prefecture": [], "county": []}
        for level in ("prefecture", "county"):
            rows = con.execute(
                f"SELECT 省级码, 省级, COUNT(*) FROM T{year}_{level} GROUP BY 省级码, 省级 ORDER BY 省级码"
            ).fetchall()
            for code, name, count in rows:
                levels[level].append(
                    {"code": str(code or ""), "name": str(name or ""), "count": int(count)}
                )
    return {
        "year": year,
        "sourceYear": year,
        "inherited": False,
        "date": f"{year}-01-01",
        "levels": levels,
    }


def load_year_db(year_db: Path) -> tuple[dict, dict]:
    """只读 R1 年库：返回 (元数据 by year, 原生记录数 by year)。"""
    meta = {}
    native = {}
    with open_ro(year_db) as con:
        conn_meta = {}
        for row in con.execute(
            "SELECT year, snapshot_label, source_temporal_basis, current_edition, notes, "
            "annex_events, annex_verified, annex_pending, roster_rows, no_face_entries "
            "FROM r1_year"
        ):
            if row[0] in YEARS:
                conn_meta[int(row[0])] = row
        selected = {}
        for row in con.execute(
            "SELECT year, snapshot, edition, quality, evidence_status "
            "FROM v2_snapshot WHERE is_selected = 1"
        ):
            year = int(row[0])
            if year in YEARS and year not in selected:
                selected[year] = row
        counts = {}
        for year, level, total in con.execute(
            "SELECT l.year, l.level, SUM(l.actual_count) "
            "FROM v2_layer l JOIN v2_snapshot s ON s.snapshot_id = l.snapshot_id "
            "WHERE s.is_selected = 1 GROUP BY l.year, l.level"
        ):
            if int(year) in YEARS and level in LEVELS:
                counts.setdefault(int(year), {})[level] = int(total or 0)

    for year in YEARS:
        if year not in counts or set(counts[year]) != set(LEVELS):
            raise RuntimeError(f"年库缺少 {year} 年三层选中记录数")
        native[year] = counts[year]
        r1 = conn_meta.get(year)
        v2 = selected.get(year)
        if r1 is None and v2 is None:
            raise RuntimeError(f"年库缺少 {year} 年版本信息")
        snapshot = str((v2[1] if v2 else "") or (r1[1] if r1 else "") or f"{year}-01-01 00:00:00")
        edition = str((v2[2] if v2 else "") or (r1[3] if r1 else "") or "")
        quality = str((v2[3] if v2 else "") or "")
        evidence_status = str((v2[4] if v2 else "") or quality)
        meta[year] = {
            "snapshot": snapshot,
            "edition": edition,
            "quality": quality,
            "evidence_status": evidence_status,
            "basis": str((r1[2] if r1 else "") or ""),
            "notes": str((r1[4] if r1 else "") or ""),
            "annex_events": int(r1[5] or 0) if r1 else 0,
            "annex_verified": int(r1[6] or 0) if r1 else 0,
            "annex_pending": int(r1[7] or 0) if r1 else 0,
            "roster_rows": int(r1[8] or 0) if r1 else 0,
            "no_face_entries": int(r1[9] or 0) if r1 else 0,
        }
    return meta, native


def load_island_corrections(island_dir: Path | None) -> dict:
    """读取 CTAMAP_ISLAND_DIR 下 YYYY.json 的存在性，返回 {year: 精简标注}。

    仅把年份、批准状态和一个公开版本号（R1/R2）用于页面标注；不读取或
    展示清单中的 SHA、回执路径、坐标、要素 ID 等内部字段。
    """
    result = {}
    if island_dir is None:
        return result
    root = Path(island_dir)
    if not root.is_dir():
        return result
    for year in YEARS:
        path = root / f"{year}.json"
        if not path.is_file():
            continue
        info = {"year": year, "version": "", "approved": False}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        if isinstance(raw, dict):
            version = raw.get("version")
            if version in ("R1", "R2"):
                info["version"] = version
            if raw.get("status") == "approved":
                info["approved"] = True
        result[year] = info
    return result


def load_grade_reports(graded_dir: Path | None) -> dict:
    """读取 1949–1979 分级参考年度报告（缺失时返回 {}）。"""
    result = {}
    if graded_dir is None:
        return result
    for year in GRADE_YEARS:
        report = graded_dir / str(year) / f"T{year}_reference.report.json"
        if not report.is_file():
            continue
        try:
            data = json.loads(report.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        result[year] = {
            "main": int(data.get("main") or 0),
            "limited": int(data.get("limited") or 0),
            "catalog_native": int(data.get("catalog_native") or 0),
            "native": int(data.get("native") or 0),
            "roster_selected_rows": int(data.get("roster_selected_rows") or 0),
            "roster_unmatched": int(data.get("roster_unmatched") or 0),
        }
    return result


def load_r2_counts(r2_dir: Path | None) -> dict:
    """读取 1995–1999 R2 修正版 GPKG 的真实三层行数（缺失时返回 {}）。"""
    result = {}
    if r2_dir is None:
        return result
    for year in R2_YEARS:
        gpkg = r2_dir / f"T{year}_R2.gpkg"
        if not gpkg.is_file():
            continue
        try:
            counts = {}
            with open_ro(gpkg, immutable=True) as con:
                for level in LEVELS:
                    counts[level] = int(
                        con.execute(f"SELECT COUNT(*) FROM T{year}_{level}").fetchone()[0]
                    )
            result[year] = counts
        except sqlite3.Error:
            continue
    return result


def build_province_directory(entry: dict) -> tuple[list[dict], list[dict]]:
    """把目录 manifest 的省级分流整理为省级目录与“其他”分组。"""
    levels = entry["levels"]
    pref_map: dict[str, int] = {}
    pref_name: dict[str, str] = {}
    for item in levels["prefecture"]:
        code = item["code"]
        pref_map[code] = pref_map.get(code, 0) + item["count"]
        if code not in pref_name and item["name"] and not item["name"].isdigit():
            pref_name[code] = item["name"]
    county_map: dict[str, int] = {}
    county_name: dict[str, str] = {}
    for item in levels["county"]:
        code = item["code"]
        county_map[code] = county_map.get(code, 0) + item["count"]
        if code not in county_name and item["name"] and not item["name"].isdigit():
            county_name[code] = item["name"]

    provinces = []
    used = set()
    for item in levels["province"]:
        code = item["code"]
        if code in used:
            continue
        used.add(code)
        provinces.append(
            {
                "code": code,
                "name": item["name"] or code,
                "prefecture": pref_map.get(code, 0),
                "county": county_map.get(code, 0),
                "link": bool(_CODE6_RE.match(code) and code != "000000"),
            }
        )
    others = []
    for code in sorted(set(pref_map) | set(county_map)):
        if code in used:
            continue
        name = pref_name.get(code) or county_name.get(code) or ""
        others.append(
            {
                "code": code,
                "name": name,
                "prefecture": pref_map.get(code, 0),
                "county": county_map.get(code, 0),
                "link": False,
            }
        )
    return provinces, others


def level_totals(entry: dict) -> dict:
    return {
        level: sum(int(item["count"]) for item in entry["levels"][level])
        for level in LEVELS
    }


def collect_year_data(
    *,
    dist_dir: Path | None = None,
    catalog_path: Path | None = None,
    year_db_path: Path | None = None,
    r1_gpkg_dir: Path | None = None,
    graded_dir: Path | None = None,
    r2_dir: Path | None = None,
    island_dir: Path | None = None,
) -> list[dict]:
    """汇总 78 个年度的页面数据。"""
    catalog = None
    catalog_error = None
    if catalog_path is not None and Path(catalog_path).is_file():
        try:
            catalog = load_catalog_manifest(Path(catalog_path))
        except Exception as exc:  # 目录损坏时不静默用假数据，回退到 GPKG 并记录
            catalog_error = exc
    if catalog is None:
        if r1_gpkg_dir is None:
            raise RuntimeError(
                "无法读取年度目录，且未提供 CTAMAP_R1_GPKG_DIR 作为只读回退"
            )
        if catalog_error is not None:
            print(
                f"警告：年度目录读取失败（{catalog_error}），改用 R1 年度 GPKG 只读统计；"
                "1949–1979 年县级展示数可能与地图集目录空间要素数不同。",
                file=sys.stderr,
            )
        catalog = {year: load_catalog_from_gpkg(r1_gpkg_dir, year) for year in YEARS}

    if year_db_path is None or not Path(year_db_path).is_file():
        raise RuntimeError(f"未找到本地年库：{year_db_path}")
    meta, native = load_year_db(Path(year_db_path))
    grades = load_grade_reports(graded_dir)
    r2_counts = load_r2_counts(r2_dir)
    island_corrections = load_island_corrections(island_dir)

    all_data = []
    for year in YEARS:
        entry = catalog[year]
        display = level_totals(entry)
        provinces, others = build_province_directory(entry)
        info = meta[year]
        all_data.append(
            {
                "year": year,
                "snapshot": info["snapshot"],
                "edition": info["edition"],
                "quality": info["quality"],
                "evidence_status": info["evidence_status"],
                "basis": info["basis"],
                "notes": info["notes"],
                "annex_events": info["annex_events"],
                "annex_verified": info["annex_verified"],
                "annex_pending": info["annex_pending"],
                "roster_rows": info["roster_rows"],
                "no_face_entries": info["no_face_entries"],
                "native": native[year],
                "display": display,
                "provinces": provinces,
                "others": others,
                "grade": grades.get(year),
                "r2": r2_counts.get(year),
                "island": island_corrections.get(year),
            }
        )
    return all_data


# ---------------------------------------------------------------------------
# 云端公开数据读取（--public-root；只读公开目录与公开下载索引）
# ---------------------------------------------------------------------------

def _as_year(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if FIRST_YEAR <= value <= LAST_YEAR else None
    if isinstance(value, str) and re.fullmatch(r"\s*\d{4}\s*", value):
        year = int(value.strip())
        return year if FIRST_YEAR <= year <= LAST_YEAR else None
    return None


def _as_nonneg_int(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _sanitize_public_name(value) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or len(text) > _PUBLIC_NAME_MAX:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return ""
    if any(ch in text for ch in "/\\:<>|\"'"):
        return ""
    if ".." in text:
        return ""
    return text


def _sanitize_public_url(value) -> str | None:
    """仅接受站内相对地址或 https 公共地址；拒绝 file:/盘符/穿越/控制字符。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > _PUBLIC_URL_MAX:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in text):
        return None
    if any(ch in text for ch in "\\<>\"'"):
        return None
    if text.startswith("//"):
        return None
    lower = text.lower()
    if re.match(r"^[a-z][a-z0-9+.-]*:", lower):
        if lower.startswith("https://") and len(text) > 8:
            return text
        return None
    if any(part == ".." for part in text.split("/")):
        return None
    if text.startswith("./"):
        text = text[2:]
    if not text:
        return None
    if not text.startswith("/"):
        text = "/" + text
    return text


def _sanitize_public_version(value) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return text if _PUBLIC_VERSION_RE.fullmatch(text) else ""


def _iter_public_download_entries(raw):
    """兼容常见 downloads/index.json 形状，返回待归一化条目列表。"""
    def flatten(entries):
        result = []
        for item in entries:
            if not isinstance(item, dict):
                continue
            year = _as_year(item.get("year"))
            nested = None
            for key in ("files", "downloads", "items", "variants"):
                if isinstance(item.get(key), list):
                    nested = item[key]
                    break
            if nested is not None:
                for sub in nested:
                    if isinstance(sub, dict):
                        entry = dict(sub)
                        if year is not None and entry.get("year") is None:
                            entry["year"] = year
                        result.append(entry)
            else:
                result.append(item)
        return result

    if isinstance(raw, list):
        return flatten(raw)
    if not isinstance(raw, dict):
        return []
    for key in ("files", "downloads", "items", "entries", "list"):
        value = raw.get(key)
        if isinstance(value, list):
            return flatten(value)
        if isinstance(value, dict):
            return flatten(_iter_year_mapping(value))
    years_value = raw.get("years")
    if isinstance(years_value, list):
        return flatten(years_value)
    if isinstance(years_value, dict):
        return flatten(_iter_year_mapping(years_value))
    return flatten(_iter_year_mapping(raw))


def _iter_year_mapping(mapping: dict):
    result = []
    for key, value in mapping.items():
        year = _as_year(key)
        if year is None:
            continue
        if isinstance(value, dict):
            entry = dict(value)
            entry.setdefault("year", year)
            result.append(entry)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    entry = dict(item)
                    entry.setdefault("year", year)
                    result.append(entry)
    return result


def parse_public_download_index(raw) -> dict:
    """归一化公开下载索引；只保留白名单公开字段，丢弃未知/疑似内部字段。"""
    result: dict[int, list[dict]] = {}
    seen: set[tuple] = set()
    for item in _iter_public_download_entries(raw):
        year = _as_year(item.get("year"))
        if year is None:
            continue
        name = ""
        for field in ("name", "filename", "file", "basename"):
            name = _sanitize_public_name(item.get(field))
            if name:
                break
        url = None
        for field in ("url", "href", "download", "path", "key", "object"):
            url = _sanitize_public_url(item.get(field))
            if url:
                break
        version = ""
        for field in ("version", "variant", "edition"):
            version = _sanitize_public_version(item.get(field))
            if version:
                break
        byte_count = None
        for field in ("bytes", "size", "length", "contentLength"):
            byte_count = _as_nonneg_int(item.get(field))
            if byte_count is not None:
                break
        revision = item.get("revision")
        revision = revision if isinstance(revision, str) and revision in _PUBLIC_REVISION_LABELS else ""
        if not name and not url:
            continue
        key = (year, name, url, version, byte_count, revision)
        if key in seen:
            continue
        seen.add(key)
        result.setdefault(year, []).append(
            {
                "year": year,
                "name": name,
                "url": url,
                "version": version,
                "bytes": byte_count,
                "revision": revision,
            }
        )
    return result


def load_public_downloads(public_root: Path) -> dict:
    path = Path(public_root) / "downloads" / "index.json"
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"公开下载索引无法读取：{path}") from exc
    return parse_public_download_index(raw)


def load_public_catalog(public_root: Path, year: int) -> dict:
    path = Path(public_root) / "packages" / str(year) / "catalog.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"公开目录无法读取：{path}") from exc
    if not isinstance(raw, dict):
        raise RuntimeError(f"公开目录格式无效：{path}")
    if raw.get("year") not in (year, str(year)):
        raise RuntimeError(f"公开目录年份不匹配：{path}")
    raw_levels = raw.get("levels")
    if not isinstance(raw_levels, dict):
        raise RuntimeError(f"公开目录缺少 levels：{path}")
    levels = {}
    for level in LEVELS:
        items = raw_levels.get(level)
        if not isinstance(items, list):
            raise RuntimeError(f"公开目录缺少 {level} 层：{path}")
        cleaned = []
        for item in items:
            if not isinstance(item, dict):
                raise RuntimeError(f"公开目录条目无效：{path}")
            code = item.get("code")
            if not isinstance(code, str) or not re.fullmatch(r"[0-9A-Za-z_-]{1,16}", code):
                raise RuntimeError(f"公开目录代码无效：{path}")
            name = item.get("name")
            if not isinstance(name, str):
                name = ""
            count = item.get("count")
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise RuntimeError(f"公开目录数量无效：{path}")
            cleaned.append({"code": code, "name": name, "count": count})
        levels[level] = cleaned
    source_year = _as_year(raw.get("sourceYear", year))
    if source_year is None:
        source_year = year
    return {
        "year": year,
        "sourceYear": source_year,
        "inherited": bool(raw.get("inherited", False)),
        "levels": levels,
    }


def discover_public_years(public_root: Path) -> list[int]:
    packages = Path(public_root) / "packages"
    if not packages.is_dir():
        raise RuntimeError(f"公开根目录缺少 packages 目录：{public_root}")
    years = []
    for child in packages.iterdir():
        if not child.is_dir() or not re.fullmatch(r"\d{4}", child.name):
            continue
        year = int(child.name)
        if year in YEARS and (child / "catalog.json").is_file():
            years.append(year)
    if not years:
        raise RuntimeError("公开根目录未找到有效的 packages/YYYY/catalog.json")
    return sorted(set(years))


def collect_public_data(public_root: Path) -> list[dict]:
    """从公开根目录生成简化版年度页数据；不读取任何本机私有配置/年库。"""
    root = Path(public_root)
    years = discover_public_years(root)
    downloads = load_public_downloads(root)
    all_data = []
    for year in years:
        entry = load_public_catalog(root, year)
        display = level_totals(entry)
        provinces, others = build_province_directory(entry)
        all_data.append(
            {
                "year": year,
                "sourceYear": entry["sourceYear"],
                "inherited": entry["inherited"],
                "display": display,
                "provinces": provinces,
                "others": others,
                "downloads": downloads.get(year, []),
            }
        )
    return all_data


# ---------------------------------------------------------------------------
# HTML 渲染
# ---------------------------------------------------------------------------

BASE_CSS = """
:root{
  --ink:#142f40;--ink-soft:#3c5766;--ink-muted:#6b7f8a;
  --teal:#087f78;--teal-deep:#05635e;--paper:#faf9f5;--paper-raised:#fff;
  --line:#e3ded2;--line-strong:#cfc7b6;--amber-bg:#fbf3e2;--amber-line:#e4d4ae;--amber-ink:#6b4a17;
  --radius:8px;
  --shadow-soft:0 1px 2px rgba(20,47,64,.04),0 12px 32px rgba(20,47,64,.06);
  --font-serif:"Noto Serif SC","Source Han Serif SC","Songti SC","SimSun",Georgia,serif;
  --font-sans:"Inter",-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  --font-mono:"SFMono-Regular","JetBrains Mono",Consolas,"Liberation Mono",monospace;
}
*,*::before,*::after{box-sizing:border-box}
html{-webkit-text-size-adjust:100%;text-size-adjust:100%;scroll-behavior:smooth}
body{margin:0;min-height:100vh;background-color:var(--paper);
  background-image:radial-gradient(1100px 480px at 84% -8%,rgba(8,127,120,.06),transparent 62%),
    radial-gradient(900px 420px at 2% 0%,rgba(20,47,64,.035),transparent 58%);
  background-repeat:no-repeat;color:var(--ink);font-family:var(--font-sans);font-size:16px;line-height:1.72;
  -webkit-font-smoothing:antialiased;-moz-osx-font-smoothing:grayscale}
h1,h2,h3{font-family:var(--font-serif);font-weight:600;line-height:1.3;letter-spacing:.01em;margin:0;color:var(--ink)}
h1{font-size:clamp(1.75rem,4vw,2.6rem)}
h2{font-size:clamp(1.15rem,2.2vw,1.45rem)}
h3{font-size:1.02rem}
p{margin:0}
a{color:var(--teal-deep);text-decoration:none;text-underline-offset:.18em}
a:hover{color:var(--teal);text-decoration:underline}
a:focus-visible{outline:2px solid var(--teal);outline-offset:3px;border-radius:2px}
code{font-family:var(--font-mono);font-size:.88em;background:rgba(20,47,64,.055);border-radius:4px;padding:.08em .36em;overflow-wrap:anywhere}
.wrap{width:100%;max-width:1100px;margin-inline:auto;padding-inline:32px}
.site-header{position:sticky;top:0;z-index:20;background:rgba(250,249,245,.93);backdrop-filter:saturate(140%) blur(10px);border-bottom:1px solid var(--line)}
.header-inner{min-height:66px;display:flex;align-items:center;gap:20px}
.brand{display:inline-flex;align-items:baseline;gap:10px;color:var(--ink);flex-shrink:0;text-decoration:none}
.brand:hover{color:var(--ink);text-decoration:none}
.brand strong{font-family:var(--font-serif);font-size:20px;letter-spacing:.02em}
.brand span{font-size:11px;letter-spacing:.2em;color:var(--ink-muted);white-space:nowrap}
.site-nav{display:flex;align-items:center;gap:4px;margin-left:auto;overflow-x:auto;scrollbar-width:none}
.site-nav::-webkit-scrollbar{display:none}
.site-nav a{display:inline-flex;align-items:center;min-height:36px;padding:0 11px;border-radius:4px;color:var(--ink-soft);font-size:14px;white-space:nowrap}
.site-nav a:hover{color:var(--ink);background:rgba(20,47,64,.05);text-decoration:none}
main{padding-top:26px;padding-bottom:20px}
.crumbs{display:flex;flex-wrap:wrap;align-items:center;gap:8px;font-size:13px;color:var(--ink-muted);margin-bottom:20px}
.crumbs a{color:var(--ink-soft)}
.hero{padding-bottom:4px}
.eyebrow{margin:0 0 8px;color:var(--teal-deep);font-size:12.5px;letter-spacing:.2em;font-weight:700}
.lead{margin-top:14px;max-width:76ch;color:var(--ink-soft);font-size:16.5px}
.chips{list-style:none;display:flex;flex-wrap:wrap;gap:8px;padding:0;margin:18px 0 0}
.chips li{border:1px solid var(--line);background:rgba(255,255,255,.66);border-radius:999px;padding:5px 12px;font-size:12.5px;color:var(--ink-soft);max-width:100%;overflow-wrap:anywhere}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;margin:26px 0 8px}
.stat{background:var(--paper-raised);border:1px solid var(--line);border-radius:var(--radius);padding:18px 20px;box-shadow:var(--shadow-soft);display:flex;flex-direction:column;gap:2px}
.stat-label{font-size:12.5px;letter-spacing:.14em;color:var(--ink-muted)}
.stat-num{font-family:var(--font-serif);font-size:2rem;line-height:1.15;color:var(--ink);font-variant-numeric:tabular-nums}
.stat-unit{font-size:12.5px;color:var(--ink-muted)}
.stat-sub{font-size:12.5px;color:var(--ink-soft);margin-top:4px}
.note{margin-top:10px;font-size:13px;color:var(--ink-muted);line-height:1.65}
.delta{margin-top:6px;font-size:13.5px;color:var(--ink-soft)}
.delta b{font-weight:600;color:var(--ink)}
.actions{display:flex;flex-wrap:wrap;gap:10px;margin:24px 0 4px}
.btn{display:inline-flex;align-items:center;justify-content:center;min-height:42px;padding:0 16px;border-radius:6px;border:1px solid var(--line-strong);background:var(--paper-raised);color:var(--ink);font-size:14.5px;font-weight:600}
.btn:hover{border-color:var(--teal);color:var(--teal-deep);text-decoration:none}
.btn-primary{background:var(--teal);border-color:var(--teal);color:#fff}
.btn-primary:hover{background:var(--teal-deep);border-color:var(--teal-deep);color:#fff}
.card{margin-top:26px;background:var(--paper-raised);border:1px solid var(--line);border-radius:var(--radius);padding:24px 26px;box-shadow:var(--shadow-soft)}
.card h2{margin-bottom:12px}
.card p+p{margin-top:10px}
.card ul,.card ol{margin:10px 0 0;padding-left:1.3em}
.card li+li{margin-top:6px}
.kv{display:grid;grid-template-columns:minmax(96px,150px) 1fr;gap:8px 18px;margin:10px 0 0}
.kv dt{color:var(--ink-muted);font-size:13.5px}
.kv dd{margin:0;min-width:0;overflow-wrap:anywhere;font-size:14.5px;color:var(--ink)}
.callout{margin-top:22px;border:1px solid var(--amber-line);background:var(--amber-bg);border-radius:var(--radius);padding:20px 24px}
.callout h2{color:var(--amber-ink);margin-bottom:8px}
.callout p,.callout li{color:#4d3a1c;font-size:14.5px}
.callout ul{margin:8px 0 0;padding-left:1.3em}
.callout-teal{border-color:rgba(8,127,120,.34);background:rgba(8,127,120,.065)}
.callout-teal h2{color:var(--teal-deep)}
.callout-teal p{color:var(--ink-soft)}
.dl-list{list-style:none;margin:12px 0 0;padding:0}
.dl-item{display:flex;flex-wrap:wrap;align-items:baseline;gap:6px 14px;padding:10px 0;border-bottom:1px solid var(--line)}
.dl-item:last-child{border-bottom:0}
.dl-name{font-weight:600;color:var(--ink);overflow-wrap:anywhere}
.dl-meta{font-size:12.5px;color:var(--ink-muted)}
.dl-link{margin-left:auto;font-weight:600;white-space:nowrap}
.mini-stats{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:14px 0 4px}
.mini-stats div{background:rgba(8,127,120,.055);border-radius:6px;padding:10px 12px;display:flex;flex-direction:column;gap:2px}
.mini-stats b{font-family:var(--font-serif);font-size:1.25rem;color:var(--ink);font-variant-numeric:tabular-nums}
.mini-stats span{font-size:12px;color:var(--ink-soft)}
.table-wrap{overflow-x:auto;margin-top:12px;border:1px solid var(--line);border-radius:6px}
table{border-collapse:collapse;width:100%;min-width:460px;font-size:14px}
th,td{padding:9px 12px;text-align:right;border-bottom:1px solid var(--line);white-space:nowrap}
th:first-child,td:first-child{text-align:left}
thead th{background:rgba(20,47,64,.04);color:var(--ink-soft);font-weight:600}
tbody tr:last-child td{border-bottom:0}
.prov-list{list-style:none;margin:14px 0 0;padding:0;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0 22px}
.prov-row{display:flex;align-items:baseline;gap:10px;padding:8px 0;border-bottom:1px solid var(--line);min-width:0}
.prov-name{display:flex;align-items:baseline;gap:8px;flex:1;min-width:0;flex-wrap:wrap}
.prov-name a,.prov-name span{font-weight:600;color:var(--ink);overflow-wrap:anywhere}
.prov-name code{font-size:12px;color:var(--ink-muted);background:transparent;padding:0}
.prov-count{font-size:12.5px;color:var(--ink-muted);white-space:nowrap}
.prov-count b{color:var(--ink-soft);font-weight:600;font-variant-numeric:tabular-nums}
.others{margin-top:16px;padding:14px 16px;border:1px dashed var(--line-strong);border-radius:6px;background:rgba(250,249,245,.7)}
.others ul{list-style:none;padding:0;margin:8px 0 0}
.others li{font-size:13.5px;color:var(--ink-soft);padding:4px 0;border-bottom:1px solid rgba(227,222,210,.65)}
.others li:last-child{border-bottom:0}
.pager{display:flex;justify-content:space-between;align-items:stretch;gap:12px;margin-top:26px}
.pager a,.pager span{flex:1;display:flex;flex-direction:column;gap:2px;border:1px solid var(--line);border-radius:var(--radius);padding:13px 16px;background:rgba(255,255,255,.7);font-size:14.5px}
.pager a:hover{border-color:var(--teal);text-decoration:none}
.pager a{color:var(--ink);font-weight:600}
.pager a small,.pager span small{font-weight:400;color:var(--ink-muted);font-size:12px;letter-spacing:.08em}
.pager span{color:var(--ink-muted)}
.pager .next{text-align:right;align-items:flex-end}
.all-years{margin-top:22px;border:1px solid var(--line);border-radius:var(--radius);background:rgba(255,255,255,.62);padding:12px 16px}
.all-years summary{cursor:pointer;color:var(--ink-soft);font-size:14px;font-weight:600}
.year-grid{display:grid;grid-template-columns:repeat(13,minmax(0,1fr));gap:5px;margin-top:12px}
.year-grid a{display:flex;align-items:center;justify-content:center;min-height:32px;border:1px solid var(--line);border-radius:4px;font-size:12.5px;color:var(--ink-soft);font-variant-numeric:tabular-nums;background:rgba(255,255,255,.7)}
.year-grid a:hover{border-color:var(--teal);color:var(--teal-deep);text-decoration:none}
.year-grid a[aria-current="page"]{background:var(--teal);border-color:var(--teal);color:#fff;font-weight:700}
.site-footer{margin-top:48px;border-top:1px solid var(--line);background:rgba(255,255,255,.45)}
.footer-inner{padding-block:24px 30px;display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:10px 28px;font-size:13px;color:var(--ink-muted)}
.footer-brand{font-family:var(--font-serif);font-size:14px;color:var(--ink-soft);letter-spacing:.03em}
.footer-links{display:flex;flex-wrap:wrap;gap:6px 16px}
.footer-links a{color:var(--ink-muted)}
.footer-links a:hover{color:var(--teal-deep)}
.footer-note{flex-basis:100%;font-size:12px;color:var(--ink-muted);border-top:1px solid var(--line);padding-top:12px}
@media(max-width:900px){
  .year-grid{grid-template-columns:repeat(10,minmax(0,1fr))}
  .prov-list{grid-template-columns:1fr}
  .mini-stats{grid-template-columns:repeat(2,1fr)}
}
@media(max-width:720px){
  .wrap{padding-inline:18px}
  .brand span{display:none}
  .header-inner{gap:10px;min-height:58px}
  .site-nav a{padding:0 8px;font-size:13px}
  main{padding-top:18px}
  .stats{grid-template-columns:1fr;gap:10px}
  .stat{padding:14px 16px;flex-direction:row;flex-wrap:wrap;align-items:baseline;gap:4px 10px}
  .stat-num{font-size:1.7rem}
  .stat-sub{flex-basis:100%;margin-top:0}
  .card{padding:18px 16px}
  .callout{padding:16px}
  .kv{grid-template-columns:1fr;gap:2px}
  .kv dd{padding-bottom:8px;border-bottom:1px solid var(--line)}
  .year-grid{grid-template-columns:repeat(7,minmax(0,1fr))}
  .pager{flex-direction:column}
  .pager .next{text-align:left;align-items:flex-start}
  .btn{flex:1 1 auto}
}
@media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}}
""".strip()


def _quality_label(quality: str) -> str:
    if quality in QUALITY_LABELS:
        return QUALITY_LABELS[quality]
    return quality or "未标注"


def _quality_full(quality: str) -> str:
    if not quality:
        return "未标注"
    label = _quality_label(quality)
    return f"{label}（{quality}）" if label != quality else quality


def _edition_short(edition: str) -> str:
    if not edition:
        return "未标注"
    if "earlymerge" in edition:
        return "earlymerge R6 参考版"
    if "年度研究交付_1980_2026_v9" in edition:
        return "年度研究交付 v9"
    if "06_output_gpkg_1949_1999" in edition:
        return "1949–1999 旧版研究输出"
    return edition


def _delta_text(value: int) -> str:
    if value == 0:
        return "不变"
    return f"{value:+d}"


def _atlas_link(year: int, province_code: str | None = None) -> str:
    if province_code and _CODE6_RE.match(province_code) and province_code != "000000":
        # 省级目录直接落到该省的县级视图，避免打开后仍停在省级总览。
        return f"/atlas/?year={year}&province={province_code}&level=county"
    return f"/atlas/?year={year}"


def _render_version_section(data: dict) -> str:
    year = data["year"]
    native = data["native"]
    display = data["display"]
    basis = data["basis"]
    basis_text = BASIS_LABELS.get(basis, basis or "未标注")
    quality = data["quality"]
    quality_label = _quality_label(quality)
    evidence = data["evidence_status"]
    if evidence and evidence != quality:
        quality_text = f"{quality_label}（{quality} / {evidence}）"
    elif quality:
        quality_text = f"{quality_label}（{quality}）"
    else:
        quality_text = f"{quality_label}（未标注）"
    notes = data["notes"].strip()
    same = all(native[level] == display[level] for level in LEVELS)
    if same:
        caliber = (
            f"本页地图集要素与原生记录数一致：省级 {native['province']} 条、"
            f"地级 {native['prefecture']} 条、县级 {native['county']} 条。"
            "记录数描述图层内容，不等同法定行政单位数。"
        )
    else:
        catalog_only = data["grade"]["catalog_native"] if data.get("grade") else None
        extra = f"（其中仅名录 {catalog_only} 条）" if catalog_only is not None else ""
        caliber = (
            f"地图集要素：省级 {display['province']} 条、地级 {display['prefecture']} 条、"
            f"县级 {display['county']} 条；原生记录：省级 {native['province']} 条、"
            f"地级 {native['prefecture']} 条、县级 {native['county']} 条{extra}。"
            "记录数描述图层内容，不等同法定行政单位数。"
        )
    notes_html = f"<dt>年度备注</dt><dd>{esc(notes)}</dd>" if notes else ""
    annex_html = ""
    if data["annex_events"]:
        annex_html = (
            f"<dt>年内事件</dt><dd>补编事件 {data['annex_events']} 条"
            f"（自评已核 {data['annex_verified']} 条，待复核 {data['annex_pending']} 条）；"
            "事件按证据日期另记，不自动决定年初快照状态。</dd>"
        )
    return f"""
<section class="card" id="version" aria-labelledby="version-title">
  <h2 id="version-title">数据版本说明与统计口径</h2>
  <dl class="kv">
    <dt>快照时点</dt><dd>{esc(data['snapshot'])}</dd>
    <dt>当前选版</dt><dd><code>{esc(data['edition'] or '未标注')}</code></dd>
    <dt>证据等级</dt><dd>{esc(quality_text)}；项目内部证据等级，不代表政府法定认证。</dd>
    <dt>时间依据</dt><dd>{esc(basis_text)}</dd>
    <dt>记录口径</dt><dd>{esc(caliber)}</dd>{notes_html}{annex_html}
  </dl>
</section>"""


def _render_grade_section(data: dict) -> str:
    year = data["year"]
    if year in GRADE_YEARS and data.get("grade"):
        g = data["grade"]
        native_county = data["native"]["county"]
        spatial = g["main"] + g["limited"]
        conservation = g["main"] + g["limited"] + g["catalog_native"]
        conservation_note = (
            f"县级三池守恒：主层 {g['main']} + 受限层 {g['limited']} + 原生名录 {g['catalog_native']} "
            f"= {conservation} 条原生县级记录。"
        )
        if conservation != native_county:
            conservation_note += (
                f" 注意：年库本年县级原生记录为 {native_county} 条，与分级报告口径相差 "
                f"{native_county - conservation} 条，使用时请以对应版本文件为准。"
            )
        extra = ""
        if year == 1949:
            extra = (
                "<p>1949 年早期位置优先使用同级分级参考包的分级结果，"
                "不把原生县面当作可用位置图层；原生县面存在严重错位。</p>"
            )
        return f"""
<section class="card" id="grades" aria-labelledby="grades-title">
  <h2 id="grades-title">分级参考限制与位置说明（1949–1979）</h2>
  <p>本年适用 1949–1979 R1 分级参考包。该包仅作辅助浏览和制图参考，不是已签史证、权威行政区划、法定边界或可直接用于法定用途的成果；法定规划、权属、执法、统计等用途须另按权威来源与程序核验。</p>
  <div class="mini-stats" aria-label="本年分级参考数量">
    <div><b>{g['main']}</b><span>主层可定位参考</span></div>
    <div><b>{g['limited']}</b><span>受限定位层</span></div>
    <div><b>{g['catalog_native']}</b><span>原生名录层（无几何）</span></div>
    <div><b>{g['roster_unmatched']}</b><span>未匹配档案名录</span></div>
  </div>
  <p>{esc(conservation_note)}</p>
  <p>主层只表示按本版规则通过当年位置、身份与几何核验的参考要素；受限层保留有原生几何但带限制或风险的要素，不得等同主层定位；原生名录层只记录属性和来源，不提供几何，不能据此推断行政单位不存在或原始名录没有记录。</p>
  <p>本年地图集可展示空间要素为 {spatial} 条（主层 + 受限层），仅名录 {g['catalog_native']} 条；主层为 0 的年份属于筛选结果，不表示该年没有数据。{esc('')}</p>{extra}
</section>"""
    return f"""
<section class="card" id="grades" aria-labelledby="grades-title">
  <h2 id="grades-title">分级参考限制与位置说明</h2>
  <p>1949–1979 R1 分级参考包仅覆盖 1949–1979 年，本年（{year} 年）不适用该分级包。</p>
  <p>本年数据仍为项目研究参考，不是法定边界认证成果，不替代法定界线或行政区划文件；用于法定用途时须另按适用的权威来源与程序核验。</p>
</section>"""


def _render_r2_section(data: dict) -> str:
    year = data["year"]
    common = (
        "本页统计与地图集交互视图展示 R1 当前选版；下载接口按年份返回文件："
        "1995–1999 年返回 R2 定向修正版 GeoPackage，其他年份返回 R1 原生 GeoPackage。"
        "R1 主包、原生空间包和验收目录未因 R2 被修改。"
    )
    if year not in R2_YEARS:
        return f"""
<section class="card" id="r2" aria-labelledby="r2-title">
  <h2 id="r2-title">R2 下载与 R1 展示差异</h2>
  <p>{esc(common)}</p>
  <p>本年不在 R2 修正范围内，下载与展示均使用 R1 版本，记录数一致。R2 修正版仅覆盖 1995–1999 年。</p>
</section>"""
    r2 = data.get("r2")
    if not r2:
        return f"""
<section class="card" id="r2" aria-labelledby="r2-title">
  <h2 id="r2-title">R2 下载与 R1 展示差异</h2>
  <p>{esc(common)}</p>
  <p>本年属于 R2 修正范围（1995–1999），但本地未读到 R2 GPKG，暂无法列出 R2 分层行数；下载入口仍指向该版本。</p>
</section>"""
    r1 = data["display"]
    rows = []
    for level in LEVELS:
        diff = r2[level] - r1[level]
        rows.append(
            f"<tr><td>{LEVEL_CN[level]}</td><td>{r1[level]}</td>"
            f"<td>{r2[level]}</td><td>{esc(_delta_text(diff))}</td></tr>"
        )
    extra = ""
    if year == 1995:
        extra = (
            "<p>1995 年县级层另有 5 处备注文本修正在 R2 中生效，记录数不变；"
            "澳门在 R2 中以占位码 0 的省级直辖载体承接 3 个县级面，它不是正式地级单位。</p>"
        )
    elif year in (1996, 1997, 1998, 1999):
        extra = (
            "<p>1996–1999 年省级行数增加来自台湾、香港、澳门、中朝共有等既有县级面的合并，"
            "不代表新增行政单位。</p>"
        )
    return f"""
<section class="card" id="r2" aria-labelledby="r2-title">
  <h2 id="r2-title">R2 下载与 R1 展示差异</h2>
  <p>{esc(common)}</p>
  <p>本年属于 R2 修正范围（1995–1999）。R2 修复 2026-12-15 三遍审查确认的上级覆盖缺口，并纳入 1995 年县级备注的 5 处逐格文本修正。下表对照本页 R1 展示数量与 R2 下载版本行数：</p>
  <div class="table-wrap">
    <table>
      <thead><tr><th>层级</th><th>R1 展示（本页）</th><th>R2 下载</th><th>差值</th></tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
  </div>
  <p class="note">R2 新增的地级/省级要素是把当年已有县级面按缺失父码合并成的上级载体（标识 R2_CARRIER_PATCH），不是官方边界，不能作为法定边界依据；补丁只抬高上级覆盖，不改变县级面。</p>{extra}
</section>"""


def _render_province_section(data: dict) -> str:
    year = data["year"]
    provinces = data["provinces"]
    others = data["others"]
    rows_html = []
    for item in provinces:
        code = item["code"]
        name = item["name"] or code
        if item["link"]:
            name_html = f'<a href="{esc(_atlas_link(year, code))}">{esc(name)}</a>'
        else:
            name_html = f"<span>{esc(name)}</span>"
        rows_html.append(
            f'<li class="prov-row"><span class="prov-name">{name_html}<code>{esc(code)}</code></span>'
            f'<span class="prov-count">地级 <b>{item["prefecture"]}</b></span>'
            f'<span class="prov-count">县级 <b>{item["county"]}</b></span></li>'
        )
    other_html = ""
    if others:
        items = []
        for item in others:
            label = item["name"]
            if not label or label.isdigit():
                label = "其他（无对应省级载体或未统计）"
            items.append(
                f"<li>{esc(label)} <code>{esc(item['code'])}</code>："
                f"地级 {item['prefecture']} 条、县级 {item['county']} 条</li>"
            )
        other_html = (
            '<div class="others"><h3>其他记录（无对应省级载体）</h3>'
            f"<ul>{''.join(items)}</ul></div>"
        )
    note_extra = ""
    if year in GRADE_YEARS and data.get("grade"):
        note_extra = (
            f" 本年另有 {data['grade']['catalog_native']} 条县级仅名录记录（无几何、不进入地图集空间层），"
            "详见上文“分级参考限制与位置说明”。"
        )
    if year in R2_YEARS and data.get("r2"):
        note_extra += (
            " 1995–1999 年 R1 省级目录缺少的上级载体在 R2 下载版本中已补齐，"
            "因此本页省级目录与 R2 下载层数可能不同，详见“R2 下载与 R1 展示差异”。"
        )
    return f"""
<section class="card" id="provinces" aria-labelledby="provinces-title">
  <h2 id="provinces-title">{year} 年省级目录</h2>
  <p>按当年省级载体列出的地图集要素数量，共 {len(provinces)} 个省级条目；点击省级名称可在新站地图集中按年份与省级代码筛选查看。</p>
  <ul class="prov-list">{''.join(rows_html)}</ul>{other_html}
  <p class="note">省级目录中的地级、县级数字为地图集要素数（与地图集筛选口径一致），不是法定行政单位数。{esc(note_extra)}</p>
</section>"""


def _render_all_years(year: int, years: tuple[int, ...] | list[int] | None = None) -> str:
    items = tuple(YEARS) if years is None else tuple(sorted(int(y) for y in years))
    links = []
    for item in items:
        current = ' aria-current="page"' if item == year else ""
        links.append(f'<a href="/years/{item}/"{current}>{item}</a>')
    if items == tuple(YEARS):
        summary = "全部年度（1949–2026）"
        aria = "全部年度"
    elif len(items) == 1:
        summary = f"全部公开年度（{items[0]}）"
        aria = "全部公开年度"
    else:
        summary = f"全部公开年度（{items[0]}–{items[-1]}）" if items else "全部公开年度"
        aria = "全部公开年度"
    return (
        f'<details class="all-years"><summary>{summary}</summary>'
        f'<nav class="year-grid" aria-label="{aria}">{"".join(links)}</nav></details>'
    )


def _render_pager(year: int, years: tuple[int, ...] | list[int] | None = None) -> str:
    if years is not None:
        items = sorted(int(y) for y in years)
        index = items.index(year) if year in items else -1
        prev = items[index - 1] if index > 0 else None
        nxt = items[index + 1] if 0 <= index < len(items) - 1 else None
    else:
        prev = year - 1 if year > FIRST_YEAR else None
        nxt = year + 1 if year < LAST_YEAR else None
    if prev is not None:
        prev_html = (
            f'<a class="prev" href="/years/{prev}/" rel="prev">'
            f'<small>上一年度</small>← {prev} 年</a>'
        )
    else:
        prev_html = "<span><small>上一年度</small>已是起始年度</span>"
    if nxt is not None:
        next_html = (
            f'<a class="next" href="/years/{nxt}/" rel="next">'
            f'<small>下一年度</small>{nxt} 年 →</a>'
        )
    else:
        next_html = '<span class="next"><small>下一年度</small>已是最后年度</span>'
    return f'<nav class="pager" aria-label="年份翻页">{prev_html}{next_html}</nav>'


def _jsonld(data: dict, canonical: str, description: str) -> str:
    payload = {
        "@context": "https://schema.org",
        "@type": "Dataset",
        "name": f"{data['year']} 年中国省市县行政区划数据",
        "description": description,
        "url": canonical,
        "temporalCoverage": str(data["year"]),
        "spatialCoverage": {"@type": "Place", "name": "中国"},
        "isPartOf": {
            "@type": "WebSite",
            "name": "CTAmap 中国时序行政区划地图集",
            "url": SITE_ORIGIN + "/",
        },
        "keywords": [
            f"{data['year']}年行政区划",
            "中国省市县",
            "省级目录",
            "县级行政区划",
            "CTAmap",
        ],
    }
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def render_year_html(data: dict, all_data: list[dict] | None = None) -> str:
    """渲染单个年度页；data 为 collect_year_data 返回的年度字典（可注入测试数据）。"""
    year = int(data["year"])
    if year not in YEARS:
        raise ValueError(f"年份超出范围：{year}")
    native = data["native"]
    display = data["display"]
    canonical = f"{SITE_ORIGIN}/years/{year}/"
    prev_year = year - 1 if year > FIRST_YEAR else None
    next_year = year + 1 if year < LAST_YEAR else None
    title = (
        f"{year} 年中国省市县行政区划数据｜{LEVEL_CN['province']} {display['province']} · "
        f"{LEVEL_CN['prefecture']} {display['prefecture']} · {LEVEL_CN['county']} {display['county']}｜CTAmap"
    )
    early_note = ""
    if year in GRADE_YEARS:
        early_note = f" 本年适用 1949–1979 分级参考限制与位置说明，详见下文。"
    island = data.get("island")
    island_note = " 本年另含内伶仃岛归属修正年份标注。" if island else ""
    description = (
        f"{year} 年中国省市县行政区划数据（CTAmap）：地图集要素 省级 {display['province']} 条、"
        f"地级 {display['prefecture']} 条、县级 {display['county']} 条，原生记录县级 {native['county']} 条。"
        "含数据版本说明、分级参考限制、R2 下载与 R1 展示差异、省级目录与地图集/下载/修订入口。"
        + island_note
    )
    keywords = (
        f"{year}年行政区划,{year}年省市县,{year}年中国行政区划,CTAmap,"
        f"{year}年省级目录,{year}年县级行政区划"
    )

    # 省级统计卡：主数字为地图集要素，副文字为原生记录（早期年份二者不同）。
    grade = data.get("grade")
    stat_cards = []
    for level in LEVELS:
        sub = f"原生记录 {native[level]} 条"
        if native[level] != display[level] and grade and level == "county":
            sub += f"（含仅名录 {grade['catalog_native']} 条）"
        stat_cards.append(
            f'<div class="stat"><span class="stat-label">{LEVEL_CN[level]}</span>'
            f'<strong class="stat-num" id="stat-{level}" data-count="{display[level]}" '
            f'data-native="{native[level]}">{display[level]}</strong>'
            f'<span class="stat-unit">条地图集要素</span>'
            f'<span class="stat-sub">{esc(sub)}</span></div>'
        )

    if year == FIRST_YEAR:
        delta_html = (
            '<p class="delta">1949 年为 CTAmap 年度序列的起始年度，无上一年可比记录。</p>'
        )
    else:
        prev = (
            next((item for item in all_data if item["year"] == year - 1), None)
            if all_data
            else None
        )
        if prev is not None:
            parts = []
            for level in LEVELS:
                diff = display[level] - prev["display"][level]
                parts.append(f"{LEVEL_CN[level]} {esc(_delta_text(diff))}")
            delta_html = (
                f'<p class="delta">较 {year - 1} 年：{ " · ".join(parts) }'
                "（按地图集要素记录数；记录数变化不直接等同行政区划变更）。</p>"
            )
        else:
            delta_html = ""

    if year == 1949:
        early_callout = """
<aside class="callout" id="early-1949" aria-labelledby="early-title">
  <h2 id="early-title">1949 年建国初期例外</h2>
  <p>1949 年为分区建国初期名义快照，<strong>不是全国统一元旦状态</strong>；各分区按各自资料时间观察，日期分区待核。旧底稿已写北京市、四川也以省名列出，不能据此倒推全国同一天的建制。</p>
  <ul>
    <li>日期按批准、实施或观察材料分别记录，没有证据支持的范围不向元旦或相邻年份外推。</li>
    <li>原生县面存在严重错位，原面只供查错，不把原生导出当作可用位置图层；早期位置优先使用 1949–1979 分级参考包的分级结果。</li>
    <li>本年地图集县级要素与原生县级记录数量不同：仅名录记录无几何，详见“分级参考限制与位置说明”。</li>
  </ul>
</aside>"""
    else:
        early_callout = ""

    if island:
        version_text = f"（对应源版本 {esc(island.get('version'))}）" if island.get("version") else ""
        data_version = f' data-island-version="{esc(island.get("version"))}"' if island.get("version") else ""
        island_callout = f"""
<aside class="callout callout-teal" id="island-correction" data-island-correction="{_ISLAND_REVISION}"{data_version} aria-labelledby="island-title">
  <h2 id="island-title">修正年份标注：内伶仃岛归属修正</h2>
  <p>本年（{year}）存在已登记的内伶仃岛（NLD）归属修正清单{version_text}。该修正仅调整相关岛屿要素的归属，广东省界范围不变；本页展示的目录记录数不因该修正增减。</p>
</aside>"""
        island_chip = "<li>修正标注：内伶仃岛归属修正</li>"
    else:
        island_callout = ""
        island_chip = ""

    quality = data["quality"]
    snapshot = data["snapshot"]
    edition = data["edition"]
    jsonld = _jsonld(data, canonical, description)
    main_sections = (
        _render_version_section(data)
        + early_callout
        + island_callout
        + _render_grade_section(data)
        + _render_r2_section(data)
        + _render_province_section(data)
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#faf9f5">
<title>{esc(title)}</title>
<meta name="description" content="{esc(description)}">
<meta name="keywords" content="{esc(keywords)}">
<meta name="robots" content="index,follow">
<meta name="author" content="CTAmap">
<link rel="canonical" href="{esc(canonical)}">
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<meta property="og:type" content="article">
<meta property="og:site_name" content="CTAmap · 中国时序行政区划地图集">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(description)}">
<meta property="og:url" content="{esc(canonical)}">
<meta name="twitter:card" content="summary">
<style>{BASE_CSS}</style>
<script type="application/ld+json">{jsonld}</script>
</head>
<body data-year="{year}">
<header class="site-header">
  <div class="wrap header-inner">
    <a class="brand" href="/"><strong>CTAmap</strong><span>中国时序行政区划地图集</span></a>
    <nav class="site-nav" aria-label="主导航">
      <a href="/">首页</a>
      <a href="/atlas/">年度地图</a>
      <a href="/download/">数据下载</a>
      <a href="/edit/">协作修订</a>
      <a href="/guide/">文档</a>
    </nav>
  </div>
</header>
<main class="wrap">
  <nav class="crumbs" aria-label="面包屑">
    <a href="/">首页</a><span aria-hidden="true">/</span>
    <a href="/guide/">文档</a><span aria-hidden="true">/</span>
    <span aria-current="page">{year} 年</span>
  </nav>
  <section class="hero">
    <p class="eyebrow">年度数据 · {year}</p>
    <h1>{year} 年中国省市县行政区划数据</h1>
    <p class="lead">{year} 年省级、地级、县级三层行政区划记录。地图集要素：省级 {display['province']} 条、地级 {display['prefecture']} 条、县级 {display['county']} 条；原生记录：省级 {native['province']} 条、地级 {native['prefecture']} 条、县级 {native['county']} 条。快照：{esc(snapshot)}；数据版本：{esc(_edition_short(edition))}；证据等级：{esc(_quality_full(quality))}。{esc(early_note)}</p>
    <ul class="chips">
      <li>快照：{esc(snapshot)}</li>
      <li>证据等级：{esc(_quality_full(quality))}</li>
      <li>版本：{esc(_edition_short(edition))}</li>
      <li>年度：{year} / 1949–2026</li>
      {island_chip}
    </ul>
  </section>
  <section class="stats" aria-label="省地县记录数量">{''.join(stat_cards)}</section>
  <p class="note">主数字为地图集要素记录数，副文字为原生记录数；记录数描述图层内容，不等同法定行政单位数。{esc('')}</p>
  {delta_html}
  <div class="actions">
    <a class="btn btn-primary" href="{esc(_atlas_link(year))}">在地图集中查看 {year} 年</a>
    <a class="btn" href="/download/?year={year}">下载 {year} 年数据</a>
    <a class="btn" href="/edit/?year={year}">参与修订 {year} 年</a>
    <a class="btn" href="/guide/">使用指南</a>
  </div>
  {main_sections}
  {_render_pager(year)}
  {_render_all_years(year)}
</main>
<footer class="site-footer">
  <div class="wrap footer-inner">
    <p class="footer-brand">CTAmap · 中国时序行政区划地图集</p>
    <nav class="footer-links" aria-label="页脚导航">
      <a href="/">首页</a>
      <a href="/atlas/">年度地图</a>
      <a href="/download/">数据下载</a>
      <a href="/edit/">协作修订</a>
      <a href="/guide/">文档</a>
    </nav>
    <p class="footer-note">研究参考，不替代法定界线或行政区划文件。本页为年度静态资料说明，数据以对应版本为准。</p>
  </div>
</footer>
</body>
</html>
"""


def _format_bytes(value) -> str:
    if value is None:
        return ""
    number = float(value)
    if number < 1024:
        return f"{int(number)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        number /= 1024.0
        if number < 1024 or unit == "TB":
            return f"{number:.1f} {unit}"
    return f"{int(value)} B"


def _render_public_note(data: dict) -> str:
    year = data["year"]
    inherit = ""
    if data.get("inherited") or data.get("sourceYear", year) != year:
        inherit = f" 本年度目录为继承目录，源年份为 {data.get('sourceYear', year)} 年。"
    return f"""
<section class="card" id="public-note" aria-labelledby="public-title">
  <h2 id="public-title">公开简化版说明</h2>
  <p>本页由云端公开目录 <code>packages/{year}/catalog.json</code> 与公开下载索引 <code>downloads/index.json</code> 直接生成，仅展示公开的省地县统计、省级目录与公开下载条目。</p>
  <p>目录年份 {year}。{esc(inherit.strip())}记录数描述公开目录要素，不等同法定行政单位数。</p>
</section>"""


def _render_public_downloads(data: dict) -> str:
    year = data["year"]
    items = data.get("downloads") or []
    if not items:
        body = '<p class="note">公开下载索引中暂无本年条目。</p>'
    else:
        rows = []
        for item in items:
            meta_parts = []
            if item.get("version"):
                meta_parts.append(f"版本 {item['version']}")
            if item.get("bytes") is not None:
                meta_parts.append(_format_bytes(item["bytes"]))
            if item.get("revision") in _PUBLIC_REVISION_LABELS:
                meta_parts.append(_PUBLIC_REVISION_LABELS[item["revision"]])
            meta = " · ".join(meta_parts)
            link = ""
            if item.get("url"):
                link = f'<a class="dl-link" href="{esc(item["url"])}" rel="noopener">下载</a>'
            rows.append(
                '<li class="dl-item">'
                f'<span class="dl-name">{esc(item.get("name") or "公开下载文件")}</span>'
                f'<span class="dl-meta">{esc(meta)}</span>{link}</li>'
            )
        body = f'<ul class="dl-list">{"".join(rows)}</ul>'
    return f"""
<section class="card" id="downloads" aria-labelledby="downloads-title" data-download-count="{len(items)}">
  <h2 id="downloads-title">{year} 年公开下载</h2>
  <p>以下条目来自公开下载索引 downloads/index.json。</p>
  {body}
</section>"""


def render_public_year_html(data: dict, all_data: list[dict] | None = None) -> str:
    """渲染公开简化版年度页；仅使用 collect_public_data 的公开白名单字段。"""
    year = int(data["year"])
    if year not in YEARS:
        raise ValueError(f"年份超出范围：{year}")
    display = data["display"]
    years = sorted(int(item["year"]) for item in all_data) if all_data else [year]
    canonical = f"{SITE_ORIGIN}/years/{year}/"
    title = (
        f"{year} 年中国省市县行政区划数据（公开简化版）｜{LEVEL_CN['province']} {display['province']} · "
        f"{LEVEL_CN['prefecture']} {display['prefecture']} · {LEVEL_CN['county']} {display['county']}｜CTAmap"
    )
    description = (
        f"{year} 年中国省市县行政区划数据公开简化页（CTAmap）：公开目录省级 {display['province']} 条、"
        f"地级 {display['prefecture']} 条、县级 {display['county']} 条。含公开省级目录与公开下载条目。"
    )
    keywords = (
        f"{year}年行政区划,{year}年省市县,{year}年中国行政区划,CTAmap,{year}年公开数据"
    )
    stat_cards = []
    for level in LEVELS:
        stat_cards.append(
            f'<div class="stat"><span class="stat-label">{LEVEL_CN[level]}</span>'
            f'<strong class="stat-num" id="stat-{level}" data-count="{display[level]}">{display[level]}</strong>'
            f'<span class="stat-unit">条公开目录记录</span>'
            f'<span class="stat-sub">来源：packages/{year}/catalog.json</span></div>'
        )
    jsonld = _jsonld(data, canonical, description)
    sections = (
        _render_public_note(data)
        + _render_public_downloads(data)
        + _render_province_section(data)
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#faf9f5">
<title>{esc(title)}</title>
<meta name="description" content="{esc(description)}">
<meta name="keywords" content="{esc(keywords)}">
<meta name="robots" content="index,follow">
<meta name="author" content="CTAmap">
<link rel="canonical" href="{esc(canonical)}">
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<meta property="og:type" content="article">
<meta property="og:site_name" content="CTAmap · 中国时序行政区划地图集">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(description)}">
<meta property="og:url" content="{esc(canonical)}">
<meta name="twitter:card" content="summary">
<style>{BASE_CSS}</style>
<script type="application/ld+json">{jsonld}</script>
</head>
<body data-year="{year}" data-page-mode="public">
<header class="site-header">
  <div class="wrap header-inner">
    <a class="brand" href="/"><strong>CTAmap</strong><span>中国时序行政区划地图集</span></a>
    <nav class="site-nav" aria-label="主导航">
      <a href="/">首页</a>
      <a href="/atlas/">年度地图</a>
      <a href="/download/">数据下载</a>
      <a href="/edit/">协作修订</a>
      <a href="/guide/">文档</a>
    </nav>
  </div>
</header>
<main class="wrap">
  <nav class="crumbs" aria-label="面包屑">
    <a href="/">首页</a><span aria-hidden="true">/</span>
    <a href="/guide/">文档</a><span aria-hidden="true">/</span>
    <span aria-current="page">{year} 年（公开简化版）</span>
  </nav>
  <section class="hero">
    <p class="eyebrow">公开数据页 · {year}</p>
    <h1>{year} 年中国省市县行政区划数据（公开简化版）</h1>
    <p class="lead">{year} 年公开目录收录省级 {display['province']} 条、地级 {display['prefecture']} 条、县级 {display['county']} 条记录。本页为公开简化版，数据直接取自公开目录与公开下载索引。</p>
    <ul class="chips">
      <li>公开简化版</li>
      <li>年度：{year}</li>
      <li>目录：packages/{year}/catalog.json</li>
    </ul>
  </section>
  <section class="stats" aria-label="省地县公开目录数量">{''.join(stat_cards)}</section>
  <p class="note">数字为公开目录要素记录数，记录数描述目录内容，不等同法定行政单位数。</p>
  <div class="actions">
    <a class="btn btn-primary" href="{esc(_atlas_link(year))}">在地图集中查看 {year} 年</a>
    <a class="btn" href="/download/?year={year}">前往 {year} 年下载页</a>
    <a class="btn" href="/edit/?year={year}">参与修订 {year} 年</a>
    <a class="btn" href="/guide/">使用指南</a>
  </div>
  {sections}
  {_render_pager(year, years)}
  {_render_all_years(year, years)}
</main>
<footer class="site-footer">
  <div class="wrap footer-inner">
    <p class="footer-brand">CTAmap · 中国时序行政区划地图集</p>
    <nav class="footer-links" aria-label="页脚导航">
      <a href="/">首页</a>
      <a href="/atlas/">年度地图</a>
      <a href="/download/">数据下载</a>
      <a href="/edit/">协作修订</a>
      <a href="/guide/">文档</a>
    </nav>
    <p class="footer-note">公开简化页 · 研究参考，不替代法定界线或行政区划文件。数据以公开目录与公开下载索引为准。</p>
  </div>
</footer>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# sitemap 与写文件
# ---------------------------------------------------------------------------

def render_sitemap(years: tuple[int, ...] | list[int] | None = None) -> str:
    items = tuple(YEARS) if years is None else tuple(sorted(int(y) for y in years))
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for year in items:
        lines.append("  <url>")
        lines.append(f"    <loc>{SITE_ORIGIN}/years/{year}/</loc>")
        lines.append("    <changefreq>yearly</changefreq>")
        lines.append("    <priority>0.6</priority>")
        lines.append("  </url>")
    lines.append("</urlset>")
    return "\n".join(lines) + "\n"


def write_outputs(all_data: list[dict], dist_dir: Path) -> dict:
    """只写 78 个年度页与 sitemap-years.xml；不清理、不改动 dist 其他文件。"""
    dist_dir = Path(dist_dir)
    years_dir = dist_dir / "years"
    years_dir.mkdir(parents=True, exist_ok=True)
    written_pages = 0
    for data in all_data:
        year = int(data["year"])
        target_dir = years_dir / str(year)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / "index.html"
        target.write_text(render_year_html(data, all_data), encoding="utf-8")
        written_pages += 1
    sitemap = dist_dir / "sitemap-years.xml"
    sitemap.write_text(render_sitemap(), encoding="utf-8")
    return {"pages": written_pages, "sitemap": str(sitemap), "dist": str(dist_dir)}


def build(dist_dir: Path, **paths) -> dict:
    all_data = collect_year_data(**paths)
    return write_outputs(all_data, dist_dir)


def write_public_outputs(all_data: list[dict], dist_dir: Path) -> dict:
    """写出公开简化版年度页与仅含公开年份的 sitemap-years.xml。"""
    dist_dir = Path(dist_dir)
    years_dir = dist_dir / "years"
    years_dir.mkdir(parents=True, exist_ok=True)
    written_pages = 0
    for data in all_data:
        year = int(data["year"])
        target_dir = years_dir / str(year)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / "index.html"
        target.write_text(render_public_year_html(data, all_data), encoding="utf-8")
        written_pages += 1
    sitemap = dist_dir / "sitemap-years.xml"
    sitemap.write_text(render_sitemap([int(d["year"]) for d in all_data]), encoding="utf-8")
    return {"pages": written_pages, "sitemap": str(sitemap), "dist": str(dist_dir)}


def build_public(public_root: Path, dist_dir: Path) -> dict:
    all_data = collect_public_data(public_root)
    return write_public_outputs(all_data, dist_dir)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 CTAmap 年度静态页与 sitemap-years.xml")
    parser.add_argument("--dist", help="输出目录（默认：本地模式为项目根 dist；--public-root 模式为公开根目录）")
    parser.add_argument("--catalog", help="目录 manifest SQLite（默认 local_paths.get_path('CTAMAP_CATALOG')）")
    parser.add_argument("--year-db", help="本地 R1 年库只读路径（默认由 CTAMAP_R1_GPKG_DIR 推导）")
    parser.add_argument("--r1-gpkg-dir", help="R1 年度 GPKG 目录（默认 local_paths.get_path('CTAMAP_R1_GPKG_DIR')）")
    parser.add_argument("--graded-dir", help="分级参考目录（默认 local_paths.get_path('CTAMAP_GRADED_DIR')）")
    parser.add_argument("--r2-dir", help="R2 修正版 GPKG 目录（默认 local_paths.get_path('CTAMAP_R2_GPKG_DIR')）")
    parser.add_argument("--island-dir", help="岛屿修正清单目录（默认 local_paths.get_path('CTAMAP_ISLAND_DIR')，存在 YYYY.json 即标注该年）")
    parser.add_argument(
        "--public-root",
        help="云端公开根目录（含 packages/YYYY/catalog.json 与 downloads/index.json）；指定后仅用公开数据生成公开简化版年度页，默认输出到该目录（可用 --dist 覆盖）",
    )
    args = parser.parse_args(argv)

    if args.public_root:
        public_root = Path(args.public_root).expanduser().resolve()
        dist_dir = Path(args.dist).expanduser().resolve() if args.dist else public_root
        result = build_public(public_root, dist_dir)
        print(
            f"已生成 {result['pages']} 个公开简化年度页 → {Path(result['dist']) / 'years'}"
            f"；sitemap → {result['sitemap']}"
        )
        return 0

    dist_dir = Path(args.dist).expanduser().resolve() if args.dist else (SITE_ROOT / "dist")
    catalog_path = get_config_path("CTAMAP_CATALOG", args.catalog)
    r1_gpkg_dir = get_config_path("CTAMAP_R1_GPKG_DIR", args.r1_gpkg_dir)
    graded_dir = get_config_path("CTAMAP_GRADED_DIR", args.graded_dir)
    r2_dir = get_config_path("CTAMAP_R2_GPKG_DIR", args.r2_dir)
    island_dir = get_config_path("CTAMAP_ISLAND_DIR", args.island_dir)
    year_db_path = resolve_year_db_path(args.year_db, r1_gpkg_dir)

    result = build(
        dist_dir,
        catalog_path=catalog_path,
        year_db_path=year_db_path,
        r1_gpkg_dir=r1_gpkg_dir,
        graded_dir=graded_dir,
        r2_dir=r2_dir,
        island_dir=island_dir,
    )
    print(
        f"已生成 {result['pages']} 个年度页 → {Path(result['dist']) / 'years'}"
        f"；sitemap → {result['sitemap']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
