#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CTAmap 年度静态页与 sitemap-years.xml 生成器（标准库、只读数据源）。

输出（仅这些路径会被写入，不清理 dist，不改旧站文件，不替换 sitemap.xml）：
  dist/years/1949/index.html ... dist/years/2026/index.html  共 78 页
  dist/years/index.html  年度索引（供 /years/ 路由消费）
  dist/sitemap-years.xml

数据源（全部只读；路径经项目根 local_paths.get_path 解析，不含硬编码盘符）：
  - CTAMAP_CATALOG      年度目录 manifest：省地县真实数量、省级分流目录
  - CTAMAP_R1_GPKG_DIR  从同层 CTAmap_1949_2026_R1/data/ctamap.sqlite 读版本信息与原生记录数
  - CTAMAP_GRADED_DIR   1949–1979 分级参考年度报告（主层/受限层/名录层）
  - CTAMAP_R2_GPKG_DIR  1995–1999 R2 修正版 GPKG（仅用于展示 R2 下载与 R1 展示差异）

运行：
  python tools/build_year_pages.py [--dist DIR]
  python tools/build_year_pages.py --public-root PUBLIC_ROOT [--dist DIR]
      （云端公开目录版：只读 PUBLIC_ROOT/packages/YYYY/catalog.json 与
       PUBLIC_ROOT/downloads/index.json，输出团队修订公开版年度页；默认写回 PUBLIC_ROOT）
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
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
PRODUCT_VERSION_LABEL = "CTAmap 团队修订公开版（1949–2026）"
PRODUCT_VERSION_SHORT = "团队修订公开版"
NATIVE_STATS_SCHEMA = "ctamap.year_page.native_stats_artifact.v1"
NATIVE_STATS_ENV = {
    "artifact": "CTAMAP_NATIVE_STATS_ARTIFACT",
    "artifact_sha256": "CTAMAP_NATIVE_STATS_ARTIFACT_SHA256",
    "manifest_sha256": "CTAMAP_NATIVE_MANIFEST_SHA256",
    "root_index_sha256": "CTAMAP_NATIVE_ROOT_INDEX_SHA256",
    "registry_sha256": "CTAMAP_NATIVE_REGISTRY_SHA256",
}
GRADE_YEARS = frozenset(range(1949, 1980))
R2_YEARS = frozenset(range(1995, 2000))
AVAILABILITY_CONTRACT_SCHEMA = "ctamap.public-availability-contract.v1"
FIG_1949_PATH = "/img/years/1949/fig-1949-partition-timeline.png"
FIG_1949_SHA256 = "49bc44aa94d7fe549af1e400b889359f61fd4b8f951a487966d903f3187d725d"
FIG_1949_BYTES = 80094
FIG_1949_WIDTH = 1000
FIG_1949_HEIGHT = 540
FIG_1949_AUTHORIZATION_SHA256 = "988984f524aebb6992b0acc725a9061e43c0a0125c1cef40f18208a48173bd29"
FIG_1949_MANIFEST_SHA256 = "d43d14595b160113c58c888253932c22629ef3c4719642dc6f73036f9aaa595f"
LEVELS = ("province", "prefecture", "county")
LEVEL_CN = {"province": "省级", "prefecture": "地级", "county": "县级"}

# 构建输入检查：图件资产与 1999 Macau 媒体注册/变换 spec 的固定 SHA 不可被静默替换。
PUBLIC_ASSETS_DIR = SITE_ROOT / "public"
ANNUAL_MEDIA_1999_DIR = SITE_ROOT / "tools" / "annual-media" / "1999"
MACAU_1999_META_FILE = "annual-1999-macau-820000-prefecture.json"
MACAU_1999_DELTA_SPEC_FILE = "year-pages-transform-spec-1999-media-delta.json"
MACAU_1999_FIGURE_ID = "fig-1999-macau-820000"
MACAU_1999_FIGURE_SHA256 = "1b9ad3c411187dbbdf657d5bceb93d6c19656bea11c412037ebe4ad9f1389e33"
MACAU_1999_FIGURE_BYTES = 320145
MACAU_1999_FIGURE_WIDTH = 1440
MACAU_1999_FIGURE_HEIGHT = 1080

_CODE6_RE = re.compile(r"^[0-9]{6}$")
_PUBLIC_NAME_MAX = 128
_PUBLIC_URL_MAX = 500
_PUBLIC_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
# 内部维护批次的文件后缀不应出现在用户界面或下载文件名中。
_INTERNAL_SUFFIX_RE = re.compile(
    r"(?i)_(?:neilingding-island|nld)(?=\.(?:gpkg|zip|7z)(?:[?#]|$)|[?#/]|$)"
)

# 年度图件媒体清单（最小公开 schema）。研究候选图中的 license_unconfirmed /
# internal-only-* 不得进入公开年度页；清单中的路径均为 packages/YYYY/ 下的相对路径。
ANNUAL_MEDIA_SCHEMA = "ctamap.annual_media.v1"
ANNUAL_MEDIA_MANIFEST_NAME = "media.json"
PUBLIC_MEDIA_LICENSE_STATUSES = frozenset({"public-license-verified", "approved-public"})
_MEDIA_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MEDIA_PATH_RE = re.compile(r"^assets/[A-Za-z0-9][A-Za-z0-9._/-]*$")
_MEDIA_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_MEDIA_FORBIDDEN_TOKENS = ("legacy", "pages/", "pics", "public-simplified")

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


def _strip_internal_suffix(value: str) -> str:
    """去掉内部维护批次追加的文件名后缀，避免进入用户界面。"""
    while True:
        cleaned = _INTERNAL_SUFFIX_RE.sub("", value)
        if cleaned == value:
            return cleaned
        value = cleaned


def _sanitize_public_name(value) -> str:
    if not isinstance(value, str):
        return ""
    text = _strip_internal_suffix(value.strip())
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
    text = _strip_internal_suffix(value.strip())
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
        if not name and not url:
            continue
        key = (year, name, url, version, byte_count)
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


def _media_is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if hasattr(os.path, "isjunction") and os.path.isjunction(path):
            return True
    except OSError:
        return True
    return False


def _media_sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _media_require_sha(value, label: str) -> str:
    if not isinstance(value, str) or not _MEDIA_SHA256_RE.fullmatch(value):
        raise RuntimeError(f"{label} 必须是 64 位小写 sha256")
    return value


def _media_require_int(value, label: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise RuntimeError(f"{label} 必须是 >= {minimum} 的整数")
    return value


def _media_require_text(value, label: str, *, max_len: int = 4000) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"{label} 必须是非空字符串")
    text = value.strip()
    if len(text) > max_len:
        raise RuntimeError(f"{label} 超过长度上限 {max_len}")
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in text):
        raise RuntimeError(f"{label} 含控制字符")
    return text


def _media_require_label(value, label: str, *, max_len: int = 300) -> str:
    text = _media_require_text(value, label, max_len=max_len)
    parts = text.split("/")
    if ":" in text or "\\" in text or text.startswith("/") or any(part in ("", ".", "..") for part in parts):
        raise RuntimeError(f"{label} 必须是公开可展示的相对标签，不得含本机路径")
    return text


def _media_safe_path(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"{label} 必须是非空相对路径")
    text = value.strip()
    if "\\" in text or text.startswith("/") or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", text):
        raise RuntimeError(f"{label} 必须是 assets/ 下的站内相对路径")
    if not _MEDIA_PATH_RE.fullmatch(text):
        raise RuntimeError(f"{label} 必须匹配 assets/<文件名>")
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise RuntimeError(f"{label} 不得含穿越或空路径段")
    if any(token in text.lower() for token in _MEDIA_FORBIDDEN_TOKENS):
        raise RuntimeError(f"{label} 不得来自旧归档/旧图库：{text}")
    if Path(text).suffix.lower() not in _MEDIA_SUFFIXES:
        raise RuntimeError(f"{label} 仅支持 png/jpg/jpeg/webp 图件：{text}")
    return text


def load_public_media(public_root: Path, year: int) -> dict:
    """读取 packages/YYYY/media.json；不存在时返回空图件列表。

    只接受公开清权（public-license-verified/approved-public）且实际字节 SHA 匹配的
    图件；任何 license_unconfirmed/internal-only-* 都会拒绝，避免研究候选图误入公网。
    """
    package_dir = (Path(public_root) / "packages" / str(year)).resolve()
    manifest_path = package_dir / ANNUAL_MEDIA_MANIFEST_NAME
    if _media_is_link(manifest_path):
        raise RuntimeError(f"{year} 年度媒体清单不是常规文件：{manifest_path.name}")
    if not manifest_path.exists():
        return {"figures": [], "release_ready": False}
    if not manifest_path.is_file():
        raise RuntimeError(f"{year} 年度媒体清单不是常规文件：{manifest_path.name}")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"{year} 年度媒体清单无法读取或不是有效 JSON：{manifest_path.name}") from exc
    if not isinstance(raw, dict):
        raise RuntimeError(f"{year} 年度媒体清单必须是 JSON 对象")
    if raw.get("schema") != ANNUAL_MEDIA_SCHEMA:
        raise RuntimeError(f"{year} 年度媒体清单 schema 必须为 {ANNUAL_MEDIA_SCHEMA}")
    if raw.get("year") not in (year, str(year)):
        raise RuntimeError(f"{year} 年度媒体清单年份不匹配")
    top_release_ready = raw.get("release_ready", False)
    if not isinstance(top_release_ready, bool):
        raise RuntimeError(f"{year} 年度媒体清单 release_ready 必须是布尔值")
    dataset = raw.get("dataset")
    top_dataset_sha = None
    top_dataset_file = ""
    if dataset is not None:
        if not isinstance(dataset, dict):
            raise RuntimeError(f"{year} 年度媒体清单 dataset 必须是对象")
        top_dataset_sha = _media_require_sha(dataset.get("sha256"), f"{year} dataset.sha256")
        if dataset.get("file") is not None:
            top_dataset_file = _media_require_label(dataset.get("file"), f"{year} dataset.file")
    items = raw.get("figures", [])
    if not isinstance(items, list):
        raise RuntimeError(f"{year} 年度媒体清单 figures 必须是数组")
    figures = []
    seen_paths = set()
    seen_roles = set()
    for index, item in enumerate(items):
        label = f"{year} media.figures[{index}]"
        if not isinstance(item, dict):
            raise RuntimeError(f"{label} 必须是对象")
        if "year" in item and item.get("year") not in (year, str(year)):
            raise RuntimeError(f"{label} year 与页面年份不匹配")
        rel_path = _media_safe_path(item.get("path"), f"{label}.path")
        if rel_path in seen_paths:
            raise RuntimeError(f"{label} 图件路径重复：{rel_path}")
        seen_paths.add(rel_path)
        role = _media_require_text(item.get("figure_role"), f"{label}.figure_role", max_len=160)
        if role in seen_roles:
            raise RuntimeError(f"{label} figure_role 重复：{role}")
        seen_roles.add(role)
        comparison_kind = _media_require_text(
            item.get("comparison_kind"), f"{label}.comparison_kind", max_len=200
        )
        source_year = _media_require_int(item.get("source_year"), f"{label}.source_year", minimum=1)
        width = _media_require_int(item.get("width"), f"{label}.width", minimum=1)
        height = _media_require_int(item.get("height"), f"{label}.height", minimum=1)
        if width > 100000 or height > 100000:
            raise RuntimeError(f"{label} 图件尺寸超出上限")
        alt = _media_require_text(item.get("alt"), f"{label}.alt", max_len=2000)
        caption = _media_require_text(item.get("caption"), f"{label}.caption", max_len=8000)
        license_status = item.get("license_status")
        if license_status not in PUBLIC_MEDIA_LICENSE_STATUSES:
            raise RuntimeError(
                f"{label} 图件许可未公开清权（{license_status!r}）；"
                "license_unconfirmed/internal-only-* 仅可用于本机 fixture，不得进入公开年度页"
            )
        license_text = _media_require_text(item.get("license"), f"{label}.license", max_len=2000)
        evidence_sha = _media_require_sha(item.get("evidence_sha256"), f"{label}.evidence_sha256")
        evidence_label = ""
        if item.get("evidence_label") is not None:
            evidence_label = _media_require_label(item.get("evidence_label"), f"{label}.evidence_label")
        release_ready = item.get("release_ready", top_release_ready)
        if not isinstance(release_ready, bool):
            raise RuntimeError(f"{label}.release_ready 必须是布尔值")

        asset_path = (package_dir / Path(*rel_path.split("/"))).resolve()
        try:
            asset_path.relative_to(package_dir)
        except ValueError as exc:
            raise RuntimeError(f"{label} 图件路径越出 packages/{year}") from exc
        if _media_is_link(asset_path) or not asset_path.is_file():
            raise RuntimeError(f"{label} 图件文件缺失或不是常规文件：{rel_path}")
        data = asset_path.read_bytes()
        declared_bytes = _media_require_int(item.get("bytes"), f"{label}.bytes", minimum=0)
        if len(data) != declared_bytes:
            raise RuntimeError(f"{label} 图件字节数与清单不一致：{rel_path}")
        image_sha = _media_require_sha(item.get("sha256"), f"{label}.sha256")
        actual_sha = _media_sha256_bytes(data)
        if actual_sha != image_sha:
            raise RuntimeError(f"{label} 图件实际 SHA256 与清单不一致：{rel_path}")
        source_sha = _media_require_sha(item.get("source_sha256"), f"{label}.source_sha256")
        if source_sha != image_sha:
            raise RuntimeError(f"{label} source_sha256 必须等于实际图件 sha256（未改字节复制）")
        if "source_image_sha256" in item:
            source_image_sha = _media_require_sha(
                item.get("source_image_sha256"), f"{label}.source_image_sha256"
            )
            if source_image_sha != image_sha:
                raise RuntimeError(f"{label} source_image_sha256 必须等于实际图件 sha256")
        dataset_sha = _media_require_sha(item.get("dataset_sha256"), f"{label}.dataset_sha256")
        if dataset_sha == image_sha:
            raise RuntimeError(f"{label} 同源数据 SHA 与图像 SHA 必须属于不同值类")
        if top_dataset_sha is not None and dataset_sha != top_dataset_sha:
            raise RuntimeError(f"{label} dataset_sha256 与顶层 dataset.sha256 不一致")
        if item.get("dataset_file") is not None:
            dataset_file = _media_require_label(item.get("dataset_file"), f"{label}.dataset_file")
        else:
            dataset_file = top_dataset_file
        if not dataset_file:
            raise RuntimeError(f"{label} 缺少 dataset_file（或顶层 dataset.file）")
        figures.append(
            {
                "path": rel_path,
                "bytes": declared_bytes,
                "sha256": image_sha,
                "source_sha256": image_sha,
                "source_image_sha256": image_sha,
                "dataset_file": dataset_file,
                "dataset_sha256": dataset_sha,
                "source_year": source_year,
                "comparison_kind": comparison_kind,
                "figure_role": role,
                "width": width,
                "height": height,
                "alt": alt,
                "caption": caption,
                "license": license_text,
                "license_status": license_status,
                "evidence_sha256": evidence_sha,
                "evidence_label": evidence_label,
                "release_ready": release_ready,
            }
        )
    return {"figures": figures, "release_ready": top_release_ready}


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


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_digest(obj) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256_bytes(raw)


def _is_sha256_hex(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def resolve_native_stats_config(artifact=None, artifact_sha256=None, manifest_sha256=None,
                                root_index_sha256=None, registry_sha256=None) -> dict | None:
    """Resolve optional native stats inputs; all absent => legacy flow; partial => fail closed."""
    explicit = {
        "artifact": artifact,
        "artifact_sha256": artifact_sha256,
        "manifest_sha256": manifest_sha256,
        "root_index_sha256": root_index_sha256,
        "registry_sha256": registry_sha256,
    }
    vals = {}
    present = False
    for key, env_name in NATIVE_STATS_ENV.items():
        if explicit[key] is not None:
            present = True
            raw = explicit[key]
        elif env_name in os.environ:
            present = True
            raw = os.environ.get(env_name, "")
        else:
            vals[key] = None
            continue
        vals[key] = os.fspath(raw) if isinstance(raw, os.PathLike) else str(raw)
        vals[key] = vals[key].strip()
    if not present:
        return None
    required = ("artifact", "artifact_sha256", "manifest_sha256", "root_index_sha256", "registry_sha256")
    missing = [k for k in required if not vals.get(k)]
    if missing:
        raise RuntimeError("native stats config incomplete: missing " + ", ".join(missing))
    for key in ("artifact_sha256", "manifest_sha256", "root_index_sha256", "registry_sha256"):
        vals[key] = vals[key].lower()
        if not _is_sha256_hex(vals[key]):
            raise RuntimeError(f"native stats {key} must be 64 lowercase hex chars")
    return vals

def load_native_stats_artifact(artifact_path, artifact_sha256: str, manifest_sha256: str,
                               root_index_sha256: str, registry_sha256: str | None = None) -> dict:
    """Validate a pinned native-stats artifact and return year->{stats,scope_counts}."""
    p = Path(artifact_path).expanduser().resolve()
    if not p.is_file():
        raise RuntimeError(f"native stats artifact missing: {p}")
    raw = p.read_bytes()
    actual_sha = _sha256_bytes(raw)
    if actual_sha != artifact_sha256:
        raise RuntimeError(f"native stats artifact SHA mismatch: {actual_sha} != {artifact_sha256}")
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError(f"native stats artifact invalid JSON: {exc}") from exc
    if not isinstance(obj, dict) or obj.get("schema") != NATIVE_STATS_SCHEMA:
        raise RuntimeError("native stats artifact schema mismatch")
    if obj.get("precision") != "native" or obj.get("simplified") is not False or obj.get("scope") != "full-national":
        raise RuntimeError("native stats artifact precision/simplified/scope mismatch")
    nr = obj.get("native_root")
    if not isinstance(nr, dict):
        raise RuntimeError("native stats artifact native_root missing")
    if nr.get("full_root_manifest_sha256") != manifest_sha256:
        raise RuntimeError("native stats root manifest pin mismatch")
    if nr.get("root_index_sha256") != root_index_sha256:
        raise RuntimeError("native stats root index pin mismatch")
    registry_pin = nr.get("full_scope_registry_sha256")
    if not _is_sha256_hex(registry_pin):
        raise RuntimeError("native stats artifact registry pin missing/invalid")
    if not _is_sha256_hex(registry_sha256) or registry_pin != registry_sha256:
        raise RuntimeError("native stats registry pin missing/mismatch")
    if obj.get("years_checked") != 78 or nr.get("years_checked") != 78:
        raise RuntimeError("native stats artifact years_checked must be 78")
    if obj.get("first_year") != FIRST_YEAR or obj.get("last_year") != LAST_YEAR:
        raise RuntimeError("native stats artifact year range mismatch")
    future_years = {str(y) for y in YEARS}
    per_year = obj.get("per_year_index_pins")
    stats = obj.get("stats")
    scopes = obj.get("scope_counts")
    for label, value in (("per_year_index_pins", per_year), ("stats", stats), ("scope_counts", scopes)):
        if not isinstance(value, dict) or set(value) != future_years:
            raise RuntimeError(f"native stats artifact {label} must cover exactly 1949..2026")
    digest = obj.get("stats_digest_sha256")
    if not _is_sha256_hex(digest) or digest != _canonical_digest(stats):
        raise RuntimeError("native stats artifact stats digest mismatch")
    years_out = {}
    for y in YEARS:
        key = str(y)
        pin = per_year[key]
        if (not isinstance(pin, dict) or isinstance(pin.get("bytes"), bool) or not isinstance(pin.get("bytes"), int)
                or pin["bytes"] < 0 or not _is_sha256_hex(pin.get("sha256"))):
            raise RuntimeError(f"native stats per-year pin invalid for {y}")
        st = stats[key]
        sc = scopes[key]
        if (not isinstance(st, dict) or st.get("year") != y or st.get("precision") != "native"
                or st.get("simplified") is not False):
            raise RuntimeError(f"native stats year metadata mismatch for {y}")
        levels = st.get("levels")
        if not isinstance(levels, dict) or set(levels) != set(LEVELS):
            raise RuntimeError(f"native stats levels mismatch for {y}")
        if not isinstance(sc, dict) or set(sc) != set(LEVELS):
            raise RuntimeError(f"native scope_counts levels mismatch for {y}")
        for level in LEVELS:
            lv = levels[level]
            smap = sc[level]
            if not isinstance(lv, dict) or not isinstance(smap, dict) or not smap:
                raise RuntimeError(f"native stats missing {y}/{level}")
            for k in ("records_total", "catalogue_only_ids", "scope_000000_records", "records_excluding_000000"):
                v = lv.get(k)
                if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                    raise RuntimeError(f"native stats invalid {y}/{level}/{k}: {v!r}")
            if lv["records_excluding_000000"] != lv["records_total"] - lv["scope_000000_records"]:
                raise RuntimeError(f"native stats scope000 arithmetic mismatch {y}/{level}")
            sum_features = 0
            sum_catalogue = 0
            for code, sv in smap.items():
                if not isinstance(code, str) or re.fullmatch(r"\d{6}", code) is None or code == "all":
                    raise RuntimeError(f"native scope code invalid {y}/{level}: {code!r}")
                if not isinstance(sv, dict):
                    raise RuntimeError(f"native scope value invalid {y}/{level}/{code}")
                f = sv.get("features")
                c = sv.get("catalogue_only_ids")
                if (isinstance(f, bool) or not isinstance(f, int) or f < 0
                        or isinstance(c, bool) or not isinstance(c, int) or c < 0 or c > f):
                    raise RuntimeError(f"native scope counts invalid {y}/{level}/{code}")
                sum_features += f
                sum_catalogue += c
            if sum_features != lv["records_total"]:
                raise RuntimeError(f"native scope feature sum mismatch {y}/{level}")
            if sum_catalogue != lv["catalogue_only_ids"]:
                raise RuntimeError(f"native scope catalogueOnly sum mismatch {y}/{level}")
            if int((smap.get("000000") or {}).get("features", 0)) != lv["scope_000000_records"]:
                raise RuntimeError(f"native scope 000000 mismatch {y}/{level}")
        years_out[y] = {"stats": st, "scope_counts": sc}
    return {
        "artifact_path": p.as_posix(),
        "artifact_sha256": artifact_sha256,
        "manifest_sha256": manifest_sha256,
        "root_index_sha256": root_index_sha256,
        "registry_sha256": registry_pin,
        "stats_digest_sha256": digest,
        "years": years_out,
    }


def load_native_stats_from_env(**overrides) -> dict | None:
    cfg = resolve_native_stats_config(**overrides)
    if cfg is None:
        return None
    return load_native_stats_artifact(
        cfg["artifact"], cfg["artifact_sha256"], cfg["manifest_sha256"],
        cfg["root_index_sha256"], cfg["registry_sha256"],
    )


def build_native_province_directory(entry: dict, year_stats: dict, year_scopes: dict) -> tuple[list[dict], list[dict]]:
    legacy_provinces, legacy_others = build_province_directory(entry)
    # Same-year credible province-level names only; never borrow across years or levels.
    province_names = {}
    for item in (entry.get("levels") or {}).get("province", []):
        code = item.get("code")
        name = item.get("name")
        if not code or code in province_names or not isinstance(name, str):
            continue
        cleaned = name.strip()
        if cleaned and not cleaned.isdigit():
            province_names[code] = cleaned
    legacy_other_names = {}
    for item in legacy_others:
        code = item.get("code")
        name = item.get("name")
        if code and code not in legacy_other_names and isinstance(name, str) and name and not name.isdigit():
            legacy_other_names[code] = name
    prov_scopes = year_scopes["province"]
    pref_scopes = year_scopes["prefecture"]
    county_scopes = year_scopes["county"]
    native_prov_codes = {code for code in prov_scopes if code != "000000"}
    ordered = []
    for item in legacy_provinces:
        code = item.get("code")
        if code in native_prov_codes and code not in ordered:
            ordered.append(code)
    ordered.extend(sorted(code for code in native_prov_codes if code not in ordered))
    provinces = []
    for code in ordered:
        provinces.append({
            "code": code,
            "name": province_names.get(code, ""),
            "prefecture": int((pref_scopes.get(code) or {}).get("features", 0)),
            "county": int((county_scopes.get(code) or {}).get("features", 0)),
            "link": bool(_CODE6_RE.match(code) and code != "000000"),
        })
    used = set(ordered)
    other_codes = sorted((set(prov_scopes) | set(pref_scopes) | set(county_scopes)) - used)
    others = []
    for code in other_codes:
        name = legacy_other_names.get(code, "")
        if code == "000000":
            name = ""
        others.append({
            "code": code,
            "name": name,
            "prefecture": int((pref_scopes.get(code) or {}).get("features", 0)),
            "county": int((county_scopes.get(code) or {}).get("features", 0)),
            "link": False,
        })
    pref_sum = sum(int(x["prefecture"]) for x in provinces) + sum(int(x["prefecture"]) for x in others)
    county_sum = sum(int(x["county"]) for x in provinces) + sum(int(x["county"]) for x in others)
    if pref_sum != int(year_stats["levels"]["prefecture"]["records_total"]):
        raise RuntimeError("native province directory prefecture sum mismatch")
    if county_sum != int(year_stats["levels"]["county"]["records_total"]):
        raise RuntimeError("native province directory county sum mismatch")
    return provinces, others

def collect_public_data(public_root: Path, native_stats: dict | None = None) -> list[dict]:
    """从公开根目录生成团队修订公开版年度页数据；不读取任何本机私有配置/年库。

    When a pinned native stats artifact is configured (explicit or via env), native
    records_total / catalogueOnly / per-scope breakdown replace the legacy public
    catalog counts; otherwise the existing legacy flow is preserved unchanged.
    """
    root = Path(public_root)
    years = discover_public_years(root)
    downloads = load_public_downloads(root)
    entries = [(year, load_public_catalog(root, year)) for year in years]
    if native_stats is None:
        native_stats = load_native_stats_from_env()
    all_data = []
    for year, entry in entries:
        display = level_totals(entry)
        provinces, others = build_province_directory(entry)
        media = load_public_media(root, year)
        item = {
            "year": year,
            "sourceYear": entry["sourceYear"],
            "inherited": entry["inherited"],
            "display": display,
            "provinces": provinces,
            "others": others,
            "downloads": downloads.get(year, []),
            "figures": media["figures"],
            "media_release_ready": media["release_ready"],
        }
        if native_stats is not None:
            ymeta = native_stats["years"].get(year)
            if ymeta is None:
                raise RuntimeError(f"native stats artifact missing year {year}")
            ystats = ymeta["stats"]
            yscopes = ymeta["scope_counts"]
            provinces, others = build_native_province_directory(entry, ystats, yscopes)
            item["provinces"] = provinces
            item["others"] = others
            item["native_stats"] = {
                "precision": "native",
                "simplified": False,
                "year": year,
                "levels": ystats["levels"],
                "stats_digest_sha256": native_stats["stats_digest_sha256"],
                "manifest_sha256": native_stats["manifest_sha256"],
                "root_index_sha256": native_stats["root_index_sha256"],
                "registry_sha256": native_stats["registry_sha256"],
                "artifact_sha256": native_stats["artifact_sha256"],
            }
        all_data.append(item)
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
.annual-downloads{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:14px 0 0}
.annual-downloads .label{font-weight:600;color:var(--ink-soft);font-size:14px}
.annual-downloads .btn{min-height:38px;padding:0 12px;font-size:13px}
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
/* annual-media-mobile-wrap */
html,body{max-width:100%}
main,.wrap,.card,.figure-wrap,.figure-grid{min-width:0;max-width:100%}
.year-figures{margin-top:22px}
.figure-grid{display:grid;grid-template-columns:1fr;gap:16px;margin-top:14px}
.figure-wrap{margin:0;padding:14px;border:1px solid var(--line);border-radius:var(--radius);background:var(--paper-raised);box-shadow:var(--shadow-soft)}
.figure-link{display:block;min-width:0;max-width:100%}
.figure-wrap img{display:block;width:100%;max-width:100%;height:auto;border:1px solid var(--line);border-radius:6px}
.figure-wrap figcaption{margin-top:10px;font-size:13.5px;line-height:1.65;color:var(--ink-soft);overflow-wrap:anywhere;word-break:break-word}
.figure-meta{display:block;margin-top:8px;font-family:var(--font-mono);font-size:11.5px;line-height:1.55;color:var(--ink-muted);overflow-wrap:anywhere;word-break:break-word}
.figure-open{display:inline-block;margin-top:6px;font-weight:600;overflow-wrap:anywhere;word-break:break-word}
.figure-wrap a{overflow-wrap:anywhere;word-break:break-word}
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
  .figure-wrap{padding:10px}
  .figure-wrap figcaption{font-size:13px}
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


def _public_version_label(value: str) -> str:
    """Map internal source/version labels to reader-facing Chinese labels."""
    if value in ("R1", "r1"):
        return "原生参考版"
    if value in ("R2", "r2"):
        return "定向修正版"
    if value == "R1/R2":
        return "原生参考版与定向修正版"
    if value:
        return value.replace("R1/R2", "原生参考版与定向修正版").replace("R1", "原生参考版").replace("R2", "定向修正版")
    return ""


def _edition_short(edition: str) -> str:
    if not edition:
        return "未标注"
    if "earlymerge" in edition:
        return "早期参考版（earlymerge）"
    if "年度研究交付_1980_2026_v9" in edition:
        return "年度研究交付 v9"
    if "06_output_gpkg_1949_1999" in edition:
        return "1949–1999 旧版研究输出"
    return _public_version_label(edition) or edition


def _delta_text(value: int) -> str:
    if value == 0:
        return "不变"
    return f"{value:+d}"


def _atlas_link(year: int, province_code: str | None = None) -> str:
    if province_code and _CODE6_RE.match(province_code) and province_code != "000000":
        # 省级目录直接落到该省的县级视图，避免打开后仍停在省级总览。
        return f"/atlas/?year={year}&province={province_code}&level=county"
    return f"/atlas/?year={year}"


def _render_annual_downloads(year: int) -> str:
    """无需脚本即可直接下载年度四种格式。"""
    links = []
    for fmt, label in (("gpkg", "GPKG"), ("shp", "SHP ZIP"),
                       ("kml", "KML ZIP"), ("geojson", "GeoJSON ZIP")):
        url = esc(f"/api/download?year={year}&format={fmt}")
        primary = " btn-primary" if fmt == "gpkg" else ""
        links.append(f'<a class="btn{primary}" href="{url}">{label}</a>')
    return (f'<div class="annual-downloads" aria-label="{year} 年数据下载">'
            f'<span class="label">直接下载</span>{"".join(links)}</div>'
            '<p class="note">GPKG 为单文件；SHP、KML 和 GeoJSON 为省、地、县三级 ZIP。</p>')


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
        )
    else:
        catalog_only = data["grade"]["catalog_native"] if data.get("grade") else None
        extra = f"（其中仅名录 {catalog_only} 条）" if catalog_only is not None else ""
        caliber = (
            f"地图集要素：省级 {display['province']} 条、地级 {display['prefecture']} 条、"
            f"县级 {display['county']} 条；原生记录：省级 {native['province']} 条、"
            f"地级 {native['prefecture']} 条、县级 {native['county']} 条{extra}。"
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
    <dt>当前选版</dt><dd><code>{esc(_edition_short(data['edition']) if data['edition'] else '未标注')}</code></dd>
    <dt>证据等级</dt><dd>{esc(quality_text)}；项目研究分级，不代表政府法定认证。</dd>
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
                "<p>1949 年早期位置优先使用本级分级参考结果，"
                "不把原生县面当作可用位置图层。</p>"
            )
        return f"""
<section class="card" id="grades" aria-labelledby="grades-title">
  <h2 id="grades-title">分级参考限制与位置说明（1949–1979）</h2>
  <p>本年适用 1949–1979 分级参考包。该包仅作辅助浏览和制图参考，不是已签史证、权威行政区划、法定边界或可直接用于法定用途的成果；法定规划、权属、执法、统计等用途须另按权威来源与程序核验。</p>
  <div class="mini-stats" aria-label="本年分级参考数量">
    <div><b>{g['main']}</b><span>主层可定位参考</span></div>
    <div><b>{g['limited']}</b><span>受限定位层</span></div>
    <div><b>{g['catalog_native']}</b><span>原生名录层（无几何）</span></div>
    <div><b>{g['roster_unmatched']}</b><span>未匹配档案名录</span></div>
  </div>
  <p>{esc(conservation_note)}</p>
  <p>主层只表示按本版规则通过当年位置、身份与几何核验的参考要素；受限层保留有原生几何但带限制或风险的要素，不得等同主层定位；原生名录层只记录属性和来源，不提供几何，不能据此推断行政单位不存在或原始名录没有记录。</p>
  <p>本年地图集可展示空间要素为 {spatial} 条（主层 + 受限层），仅名录 {g['catalog_native']} 条；主层为 0 的年份属于筛选结果，不表示该年没有数据。</p>{extra}
</section>"""
    return f"""
<section class="card" id="grades" aria-labelledby="grades-title">
  <h2 id="grades-title">分级参考限制与位置说明</h2>
  <p>1949–1979 分级参考包仅覆盖 1949–1979 年，本年（{year} 年）不适用该分级包。</p>
  <p>本年数据仍为项目研究参考，不是法定边界认证成果，不替代法定界线或行政区划文件；用于法定用途时须另按适用的权威来源与程序核验。</p>
</section>"""


def _render_r2_section(data: dict) -> str:
    year = data["year"]
    common = (
        "本页统计与地图集展示当前选版；下载接口 1995–1999 年返回定向修正版 GeoPackage，"
        "其他年份返回原生 GeoPackage。主包与验收目录不因下载修正而修改。"
    )
    if year not in R2_YEARS:
        return f"""
<section class="card" id="r2" aria-labelledby="r2-title">
  <h2 id="r2-title">下载版本与本页展示差异</h2>
  <p>{esc(common)}</p>
  <p>本年不在下载修正范围内，下载与展示均使用同一版本，记录数一致。</p>
</section>"""
    r2 = data.get("r2")
    if not r2:
        return f"""
<section class="card" id="r2" aria-labelledby="r2-title">
  <h2 id="r2-title">下载版本与本页展示差异</h2>
  <p>{esc(common)}</p>
  <p>本年属于下载修正范围（1995–1999），但暂未读到修正版 GPKG 数据，暂无法列出修正后分层行数；下载入口仍提供该版本。</p>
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
            "<p>1995 年县级层另有 5 处备注文本修正在下载修正版中生效，记录数不变；"
            "澳门在下载修正版中以占位码 0 的省级直辖载体承接 3 个县级面，它不是正式地级单位。</p>"
        )
    elif year in (1996, 1997, 1998, 1999):
        extra = (
            "<p>1996–1999 年省级行数增加来自台湾、香港、澳门、中朝共有等既有县级面的合并，"
            "不代表新增行政单位。</p>"
        )
    return f"""
<section class="card" id="r2" aria-labelledby="r2-title">
  <h2 id="r2-title">下载版本与本页展示差异</h2>
  <p>{esc(common)}</p>
  <p>本年属于下载修正范围（1995–1999）。下载修正版修复 2026-12-15 三遍审查确认的上级覆盖缺口，并纳入 1995 年县级备注的 5 处逐格文本修正。下表对照本页当前选版展示数量与下载版本行数：</p>
  <div class="table-wrap">
    <table>
      <thead><tr><th>层级</th><th>本页展示（当前选版）</th><th>下载版本</th><th>差值</th></tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
  </div>
  <p class="note">下载修正版新增的地级/省级要素是把当年已有县级面按缺失父码合并成的上级载体（补齐上级载体），不是官方边界，不能作为法定边界依据；补丁只抬高上级覆盖，不改变县级面。</p>{extra}
</section>"""


def _render_province_section(data: dict, map_available: bool = True) -> str:
    year = data["year"]
    provinces = data["provinces"]
    others = data["others"]
    native = isinstance(data.get("native_stats"), dict)
    rows_html = []
    for item in provinces:
        code = item["code"]
        name = item["name"]
        if native and not name:
            name_html = ""
        else:
            name = name or code
            if item["link"] and map_available:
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
            if item.get("code") == "000000":
                label = "未归入省级载体的记录"
            elif not label or label.isdigit():
                label = "其他（无对应省级载体或未统计）"
            code_html = "" if item.get("code") == "000000" else f" <code>{esc(item['code'])}</code>"
            items.append(
                f"<li>{esc(label)}{code_html}："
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
            " 1995–1999 年当前选版省级目录缺少的上级载体在下载修正版中已补齐，"
            "因此本页省级目录与下载层数可能不同，详见“下载版本与本页展示差异”。"
        )
    if native:
        if map_available:
            province_help = f"按当年省级范围列出原生原始精度索引记录数，共 {len(provinces)} 个省级条目；点击省级名称可在新站地图集中按年份与省级代码筛选查看。"
        else:
            province_help = f"按当年省级范围列出原生原始精度索引记录数，共 {len(provinces)} 个省级条目；当前未提供本年专属地图入口，省级名称不提供地图跳转，请使用动态地图总页。"
        note_base = "地级、县级数字为原生原始精度索引各范围记录数（含未归入省级载体的记录与仅名录记录）；不等同几何面数或法定行政单位数。"
    else:
        if map_available:
            province_help = f"按当年省级载体列出地图集要素数量，共 {len(provinces)} 个省级条目；点击省级名称可在新站地图集中按年份与省级代码筛选查看。"
        else:
            province_help = f"按当年省级载体列出地图集要素数量，共 {len(provinces)} 个省级条目；当前未提供本年专属地图入口，省级名称不提供地图跳转，请使用动态地图总页。"
        note_base = "地级、县级数字为地图集要素数（与地图集筛选口径一致）。"
    return f"""
<section class="card" id="provinces" aria-labelledby="provinces-title">
  <h2 id="provinces-title">{year} 年省级目录</h2>
  <p>{esc(province_help)}</p>
  <ul class="prov-list">{''.join(rows_html)}</ul>{other_html}
  <p class="note">{esc(note_base)}{esc(note_extra)}</p>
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


def _jsonld(data: dict, canonical: str, description: str, name: str | None = None) -> str:
    payload = {
        "@context": "https://schema.org",
        "@type": "Dataset",
        "name": name or f"{data['year']} 年中国省市县行政区划数据",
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


def load_availability_contract(path: Path | None) -> dict:
    """读取实际公开 map/files 可用范围合同；缺省返回空合同（1949 按不可用保守呈现）。"""
    if path is None:
        return {}
    contract_path = Path(path)
    if not contract_path.is_file():
        raise RuntimeError(f"公开可用范围合同不存在：{contract_path}")
    try:
        raw = json.loads(contract_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"公开可用范围合同无法读取或不是有效 JSON：{contract_path}") from exc
    if not isinstance(raw, dict) or raw.get("schema") != AVAILABILITY_CONTRACT_SCHEMA:
        raise RuntimeError(f"公开可用范围合同 schema 必须为 {AVAILABILITY_CONTRACT_SCHEMA}")
    if not isinstance(raw.get("map"), dict) or not isinstance(raw.get("files"), dict):
        raise RuntimeError("公开可用范围合同必须包含 map 与 files 对象")
    return raw


def _availability_year_set(values) -> set[int]:
    result: set[int] = set()
    if not isinstance(values, list):
        return result
    for value in values:
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            year = value
        elif isinstance(value, str) and re.fullmatch(r"\d{4}", value.strip()):
            year = int(value.strip())
        else:
            continue
        if FIRST_YEAR <= year <= LAST_YEAR:
            result.add(year)
    return result


def _availability_for_year(year: int, contract: dict | None) -> dict:
    trusted = (
        isinstance(contract, dict)
        and contract.get("schema") == AVAILABILITY_CONTRACT_SCHEMA
        and isinstance(contract.get("map"), dict)
        and isinstance(contract.get("files"), dict)
    )
    contract = contract if trusted else {}
    map_part = contract.get("map") if isinstance(contract.get("map"), dict) else {}
    files_part = contract.get("files") if isinstance(contract.get("files"), dict) else {}
    map_years = sorted(_availability_year_set(map_part.get("years")))
    files_years = sorted(
        _availability_year_set(files_part.get("availableYears", files_part.get("years", [])))
    )
    files_enabled = files_part.get("downloadsEnabled") is True
    return {
        "contract_present": bool(contract),
        "map_available": year in map_years,
        "files_available": files_enabled and year in files_years,
        "map_years": map_years,
        "files_years": files_years,
    }


def _render_1949_early_callout() -> str:
    return """
<aside class="callout" id="early-1949" aria-labelledby="early-title">
  <h2 id="early-title">1949 年建国初期例外</h2>
  <p>1949 年为分区建国初期名义快照，<strong>不是全国统一元旦状态</strong>；各分区按各自资料时间观察，日期分区待核。旧底稿已写北京市、四川也以省名列出，不能据此倒推全国同一天的建制。</p>
  <ul>
    <li>日期按批准、实施或观察材料分别记录，没有证据支持的范围不向元旦或相邻年份外推。</li>
    <li>原生县面存在严重错位，原面只供查错，不把原生导出当作可用位置图层，也不把县面当法定界线；早期位置优先使用 1949–1979 分级参考包的分级结果。</li>
    <li>本年地图集县级要素与原生县级记录数量不同：仅名录记录无几何，详见“分级参考限制与位置说明”。</li>
    <li>本页保留 1949 参考级（reference）标注；1949 源年份/时点错误问题未另行确证前，不升级为认证结论或法定界线。</li>
  </ul>
</aside>"""


def _render_1949_availability(year: int, availability: dict) -> str:
    if availability["map_available"]:
        map_text = "1949 年地图已按当前公开合同纳入，可使用 1949 年地图入口。"
    else:
        map_text = "1949 年本年尚未纳入当前公开地图范围，本页不提供 1949 年专属地图入口。"
    if availability["files_available"]:
        files_text = "1949 年下载已按当前公开合同纳入，可使用 1949 年下载入口。"
    else:
        files_text = "1949 年本年尚未纳入当前公开下载范围，本页不提供 1949 年专属下载入口。"
    hub_items = []
    if not availability["map_available"]:
        hub_items.append('<a href="/atlas/">前往动态地图总页</a>')
    if not availability["files_available"]:
        hub_items.append('<a href="/download/">前往下载总页</a>')
    hub_html = (
        f'<p class="note">请通过动态总页查看当前实际可用年份：{" · ".join(hub_items)}。</p>'
        if hub_items else ""
    )
    return f"""
<section class="card" id="public-availability" aria-labelledby="public-availability-title"
  data-page-year="{year}" data-map-available="{'true' if availability['map_available'] else 'false'}"
  data-files-available="{'true' if availability['files_available'] else 'false'}"
  data-contract-present="{'true' if availability['contract_present'] else 'false'}">
  <h2 id="public-availability-title">1949 年公开范围状态（按实际 map/files 合同）</h2>
  <p data-status="map">{esc(map_text)}</p>
  <p data-status="files">{esc(files_text)}</p>
  {hub_html}
  <p class="note">本页在线入口只依据构建时的实际公开 map/files 合同生成，不依据通用模板默认推断；1949 年本身未纳入时保留保守呈现并指向动态总页。CTAmap 同团队 1949–2026 年度产品序列保持不变；1949 层保留 reference 参考标注，源年份/时点错误问题未另行确证前不升级为认证结论。</p>
</section>"""


def _render_1949_figure() -> str:
    pic_open, pic_close = _picture_open(
        FIG_1949_PATH, width=FIG_1949_WIDTH, height=FIG_1949_HEIGHT
    )
    return f"""
<section class="card year-figures" id="year-figures" aria-labelledby="year-figures-title" data-figure-count="1">
  <h2 id="year-figures-title">1949 年相关图件</h2>
  <figure id="fig-1949-partition-timeline" data-page-year="1949"
    data-source-year="1949" data-figure-kind="original-explanatory-timeline"
    data-boundary-redraw="false" data-image-bytes="{FIG_1949_BYTES}"
    style="margin:18px 0 0">
    <a href="{FIG_1949_PATH}" rel="noopener" aria-label="打开 1949 年分区时间说明图原图" style="display:block">
      {pic_open}<img src="{FIG_1949_PATH}" alt="1949 年分区建国初期名义快照原创时间说明图：1949-01-01 统一元旦不采用；1949-06（月级批次）文件/批准与 1949-07-03 实施/观察记录北平郊区改号及重组；1949-09-27 实施/观察记录北平改称北京；1949 层仅作研究参考，原生县面严重错位，不把县面当法定界线。"
        width="{FIG_1949_WIDTH}" height="{FIG_1949_HEIGHT}" loading="lazy" decoding="async"
        style="display:block;width:100%;max-width:100%;height:auto">{pic_close}
    </a>
    <figcaption style="margin-top:12px;color:#2a4743;font-size:.9rem;line-height:1.75">
      <p><strong>1949 年分区名义快照时间说明图（原创，无界线重绘）。</strong>本图只列读者需要的两个已核时点组：
      北平郊区改号及重组（1949-06 月级批次文件/批准；1949-07-03 实施/观察）与北平改称北京（1949-09-27 实施/观察）。
      本图不是全国统一元旦状态；其他分区按各自资料日期与观察范围记述，未列或未核日期不猜测、不外推。</p>
      <p><strong>来源：</strong>CTAmap 1949 年度公开说明；判读依据：北京市标准地名图集印21、第一版自然年工作底稿。</p>
      <p><strong>参考局限：</strong>1949 层仅作研究参考，待逐界证实；不把县面当法定界线，不替代行政区划文件；
      原生县面存在严重错位，原面只供查错，不作为可用位置图层；记录数描述图层内容，不等同行政单位数。</p>
      <p style="color:#5d736f;font-size:.82rem">图件：<code>fig-1949-partition-timeline.png</code> · {FIG_1949_WIDTH}×{FIG_1949_HEIGHT} ·
      {FIG_1949_BYTES} B。</p>
    </figcaption>
  </figure>
</section>"""




def _is_link_path(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if hasattr(os.path, "isjunction") and os.path.isjunction(path):
            return True
        return False
    except OSError:
        return True


def _read_regular_bytes(path: Path, label: str) -> bytes:
    if _is_link_path(path) or not path.is_file():
        raise RuntimeError(f"build input missing or not a regular file: {label}")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"build input unreadable: {label}") from exc


def _read_json_input(path: Path, label: str):
    raw = _read_regular_bytes(path, label)
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError(f"build input is not valid JSON: {label}") from exc


def _verify_public_asset(src: str, expected_bytes: int, expected_sha256: str, label: str) -> bytes:
    if not isinstance(src, str) or not src.startswith("/img/years/"):
        raise RuntimeError(f"build input asset path invalid: {label}")
    rel = src.lstrip("/")
    if ".." in rel.split("/") or "\\" in rel:
        raise RuntimeError(f"build input asset path invalid: {label}")
    path = PUBLIC_ASSETS_DIR / rel
    data = _read_regular_bytes(path, label)
    if len(data) != expected_bytes:
        raise RuntimeError(f"build input asset bytes mismatch: {label}")
    if _sha256_bytes(data) != expected_sha256:
        raise RuntimeError(f"build input asset SHA-256 mismatch: {label}")
    return data


# ---------------------------------------------------------------------------
# 年页图件的无损 WebP 兄弟文件（由 tools/build_year_page_webp.py 生成）。
# PNG 仍是字节/SHA 锁定的规范输入，不参与 <picture> 协商；WebP 只在文件存在且
# 尺寸与锁定的 width/height 一致时才通过 <source type="image/webp"> 暴露，
# 因此旧构建树、测试临时资产目录与合成 fixture 的页面字节都保持原样（无文件 =
# 无 <picture> 包裹，渲染完全不变）。
_RIFF_MAGIC = b"RIFF"
_WEBP_MAGIC = b"WEBP"


def _webp_rel_path(png_rel: str) -> str | None:
    if not png_rel.lower().endswith(".png"):
        return None
    return png_rel[: -len(".png")] + ".webp"


def _webp_dimensions(data: bytes) -> tuple[int, int] | None:
    """读取 RIFF/WEBP 画布尺寸（VP8X/VP8L/VP8），仅做结构定位，不依赖 Pillow。"""
    if len(data) < 16 or data[:4] != _RIFF_MAGIC or data[8:12] != _WEBP_MAGIC:
        return None
    pos = 12
    while pos + 8 <= len(data):
        tag = data[pos:pos + 4]
        size = int.from_bytes(data[pos + 4:pos + 8], "little")
        body = pos + 8
        if tag == b"VP8X" and body + 10 <= len(data):
            w = int.from_bytes(data[body + 4:body + 7], "little") + 1
            h = int.from_bytes(data[body + 7:body + 10], "little") + 1
            return w, h
        if tag == b"VP8L" and body + 5 <= len(data):
            bits = int.from_bytes(data[body + 1:body + 5], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if tag == b"VP8 " and body + 10 <= len(data):
            if data[body + 3:body + 6] == b"\x9d\x01\x2a":
                w = int.from_bytes(data[body + 6:body + 8], "little") & 0x3FFF
                h = int.from_bytes(data[body + 8:body + 10], "little") & 0x3FFF
                return w, h
            return None
        pos = body + size + (size & 1)
    return None


def _webp_sibling(png_src: str, *, width: int | None = None, height: int | None = None) -> dict | None:
    """返回可用的 WebP 兄弟文件信息；缺失/不合规时返回 None（页面保持纯 PNG）。

    只在 WebP 确实更小、尺寸与锁定值一致、且 PNG 原图存在时才启用，避免把
    「更大的 WebP」或与 PNG 尺寸不符的派生文件推给浏览器。
    """
    if not isinstance(png_src, str) or not png_src.startswith("/img/years/"):
        return None
    rel = png_src.lstrip("/")
    if ".." in rel.split("/") or "\\" in rel:
        return None
    webp_rel = _webp_rel_path(rel)
    if webp_rel is None:
        return None
    png_path = PUBLIC_ASSETS_DIR / rel
    webp_path = PUBLIC_ASSETS_DIR / webp_rel
    if _is_link_path(png_path) or not png_path.is_file():
        return None
    if _is_link_path(webp_path) or not webp_path.is_file():
        return None
    try:
        png_bytes = png_path.stat().st_size
        data = webp_path.read_bytes()
    except OSError:
        return None
    dims = _webp_dimensions(data)
    if dims is None:
        return None
    if width is not None and height is not None and dims != (int(width), int(height)):
        return None
    if len(data) >= png_bytes:
        return None
    return {
        "src": "/" + webp_rel,
        "bytes": len(data),
        "saved": png_bytes - len(data),
    }


def _picture_open(png_src: str, *, width: int | None = None, height: int | None = None) -> tuple[str, str]:
    """返回 (图件包裹前缀, 包裹后缀)：有 WebP 时 <picture><source>，否则空串。"""
    webp = _webp_sibling(png_src, width=width, height=height)
    if webp is None:
        return "", ""
    return (
        f'<picture><source type="image/webp" srcset="{esc(webp["src"])}">',
        "</picture>",
    )


def _load_1999_macau_fragment() -> dict:
    """Consume the 1999 Macau media registration and delta spec with fail-closed pins."""
    meta_path = ANNUAL_MEDIA_1999_DIR / MACAU_1999_META_FILE
    meta = _read_json_input(meta_path, MACAU_1999_META_FILE)
    if not isinstance(meta, dict) or meta.get("schema") != "ctamap.annual_media_figures.media.v1":
        raise RuntimeError("1999 Macau media metadata schema mismatch")
    if (
        meta.get("id") != "1999-prefecture-820000-macau-original-precision"
        or meta.get("year") != 1999
        or meta.get("level") != "prefecture"
        or str(meta.get("code")) != "820000"
        or meta.get("precision") != "native"
        or meta.get("simplified") is not False
    ):
        raise RuntimeError("1999 Macau media metadata identity mismatch")
    asset = meta.get("asset")
    if not isinstance(asset, dict):
        raise RuntimeError("1999 Macau media metadata missing asset")
    if asset.get("bytes") != MACAU_1999_FIGURE_BYTES or asset.get("sha256") != MACAU_1999_FIGURE_SHA256:
        raise RuntimeError("1999 Macau media asset pin mismatch")
    if asset.get("width_px") != MACAU_1999_FIGURE_WIDTH or asset.get("height_px") != MACAU_1999_FIGURE_HEIGHT:
        raise RuntimeError("1999 Macau media dimensions mismatch")
    src = asset.get("page_embed_src")
    if src != asset.get("public_src"):
        raise RuntimeError("1999 Macau media public src mismatch")
    _verify_public_asset(src, MACAU_1999_FIGURE_BYTES, MACAU_1999_FIGURE_SHA256, "annual-1999-macau-820000-prefecture.png")

    spec_path = ANNUAL_MEDIA_1999_DIR / MACAU_1999_DELTA_SPEC_FILE
    spec = _read_json_input(spec_path, MACAU_1999_DELTA_SPEC_FILE)
    if not isinstance(spec, dict) or spec.get("schema") != "ctamap.years_transform.v1":
        raise RuntimeError("1999 Macau transform spec schema mismatch")
    if spec.get("appliesTo") != "years/1999/index.html":
        raise RuntimeError("1999 Macau transform spec appliesTo mismatch")
    baseline = spec.get("baseline")
    if not isinstance(baseline, dict) or baseline.get("year") != 1999:
        raise RuntimeError("1999 Macau transform baseline mismatch")
    if not isinstance(baseline.get("afterImageBytes"), int) or isinstance(baseline.get("afterImageBytes"), bool):
        raise RuntimeError("1999 Macau transform baseline bytes invalid")
    if not _is_sha256_hex(baseline.get("afterImageSha256")):
        raise RuntimeError("1999 Macau transform baseline SHA invalid")
    replacements = spec.get("replacements")
    if not isinstance(replacements, list) or len(replacements) != 1:
        raise RuntimeError("1999 Macau transform spec must contain one replacement")
    rule = replacements[0]
    if not isinstance(rule, dict) or rule.get("years") != [1999]:
        raise RuntimeError("1999 Macau transform replacement target mismatch")
    if rule.get("required") is not True or rule.get("expectedCount") not in (1, None):
        raise RuntimeError("1999 Macau transform replacement count contract mismatch")
    old, new = rule.get("old"), rule.get("new")
    if not isinstance(old, str) or not isinstance(new, str) or not old or not new.startswith(old):
        raise RuntimeError("1999 Macau transform replacement anchor mismatch")
    fragment = new[len(old):].lstrip("\n")
    if not fragment.startswith(f'<figure id="{MACAU_1999_FIGURE_ID}"') or not fragment.endswith("</figure>"):
        raise RuntimeError("1999 Macau figure fragment contract mismatch")
    required_fragments = (
        f'<img src="{src}"',
        f'width="{MACAU_1999_FIGURE_WIDTH}"',
        f'height="{MACAU_1999_FIGURE_HEIGHT}"',
        f'data-image-sha256="{MACAU_1999_FIGURE_SHA256}"',
        f'SHA256 <code>{MACAU_1999_FIGURE_SHA256}</code>',
        str(asset.get("alt") or ""),
    )
    for expected in required_fragments:
        if not expected or expected not in fragment:
            raise RuntimeError("1999 Macau figure fragment does not match registered metadata")
    return {"meta": meta, "spec": spec, "fragment": fragment}


def validate_build_inputs() -> None:
    """Check every referenced figure/media input before writing any output."""
    if not PUBLIC_ASSETS_DIR.is_dir() or _is_link_path(PUBLIC_ASSETS_DIR):
        raise RuntimeError("build input public asset directory missing")
    fixed = (
        (FIG_1949_PATH, FIG_1949_BYTES, FIG_1949_SHA256, "fig-1949-partition-timeline.png"),
        ("/img/years/2006/annual-2006-jiangyuan-220625-timeline.png", FIG_2006_BYTES, FIG_2006_SHA256, "annual-2006-jiangyuan-220625-timeline.png"),
        ("/img/years/2010/annual-2010-luxi-mangshi-533103-timeline.png", FIG_2010_BYTES, FIG_2010_SHA256, "annual-2010-luxi-mangshi-533103-timeline.png"),
    )
    for src, size, sha, label in fixed:
        _verify_public_asset(src, size, sha, label)
    for year, card in sorted(_load_year_page_content_cards().items()):
        fig = card.get("figure") or {}
        src = fig.get("path")
        _verify_public_asset(
            src,
            int(fig.get("bytes") or 0),
            str(fig.get("sha256") or ""),
            f"year_page_content/{year}.json figure",
        )
    _load_1999_macau_fragment()


def _render_1999_macau_update() -> str:
    fragment = _load_1999_macau_fragment()["fragment"]
    return (
        '\n<section class="card year-figures" id="macau-1999-update" '
        'aria-labelledby="macau-1999-update-title" data-figure-count="1">\n'
        '  <h2 id="macau-1999-update-title">1999 年相关图件</h2>\n'
        f'  {fragment}\n'
        '</section>'
    )


def _validated_output_years(all_data: list[dict]) -> list[int]:
    if not isinstance(all_data, list) or not all_data:
        raise ValueError("year page data is empty")
    years: list[int] = []
    for item in all_data:
        if not isinstance(item, dict):
            raise ValueError("year page data item is not an object")
        year = item.get("year")
        if isinstance(year, bool) or not isinstance(year, int) or year not in YEARS:
            raise ValueError(f"年份超出范围：{year}")
        if year in years:
            raise ValueError(f"duplicate year page data: {year}")
        years.append(year)
    return sorted(years)


def render_years_index_html(all_data: list[dict], public_mode: bool = False) -> str:
    """Render the /years/ hub consumed by serve.py and the Pages worker."""
    years = _validated_output_years(all_data)
    title = "年度索引｜CTAmap 中国时序行政区划地图集"
    canonical = f"{SITE_ORIGIN}/years/"
    if len(years) == 1:
        scope_text = f"当前构建包含 {years[0]} 年年度页面。"
    else:
        scope_text = f"当前构建包含 {len(years)} 个年度页面（{years[0]}–{years[-1]} 年）。"
    description = (
        "CTAmap 中国省市县行政区划年度页面索引："
        + scope_text
        + "点击年份查看对应年度的行政区划数据说明与公开入口。"
    )
    keywords = "CTAmap,年度索引,中国行政区划,省市县行政区划"
    links = "".join(
        f'<a href="/years/{year}/" data-year="{year}">{year}</a>'
        for year in years
    )
    jsonld = json.dumps(
        {
            "@context": "https://schema.org",
            "@type": "CollectionPage",
            "name": "CTAmap 中国省市县行政区划年度页面索引",
            "description": description,
            "url": canonical,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).replace("<", "\\u003c")
    page_mode_attr = ' data-page-mode="public"' if public_mode else ""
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
<meta property="og:type" content="website">
<meta property="og:site_name" content="CTAmap · 中国时序行政区划地图集">
<meta property="og:locale" content="zh_CN">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(description)}">
<meta property="og:url" content="{esc(canonical)}">
<meta name="twitter:card" content="summary">
<meta name="twitter:title" content="{esc(title)}">
<meta name="twitter:description" content="{esc(description)}">
<style>{BASE_CSS}</style>
<script type="application/ld+json">{jsonld}</script>
</head>
<body{page_mode_attr}>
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
    <span aria-current="page">年度索引</span>
  </nav>
  <section class="hero">
    <p class="eyebrow">年度索引</p>
    <h1>中国省市县行政区划年度页面</h1>
    <p class="lead">{esc(scope_text)}</p>
  </section>
  <section class="card" id="years-index" aria-labelledby="years-index-title">
    <h2 id="years-index-title">全部年度页面</h2>
    <nav class="year-grid" aria-label="年度页面">{links}</nav>
  </section>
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
    <p class="footer-note">研究参考，不替代法定界线或行政区划文件；数据以对应版本为准。</p>
  </div>
</footer>
</body>
</html>
"""

def render_year_html(data: dict, all_data: list[dict] | None = None, availability_contract: dict | None = None) -> str:
    """渲染单个年度页；data 为 collect_year_data 返回的年度字典（可注入测试数据）。"""
    year = int(data["year"])
    if year not in YEARS:
        raise ValueError(f"年份超出范围：{year}")
    native = data["native"]
    display = data["display"]
    canonical = f"{SITE_ORIGIN}/years/{year}/"
    prev_year = year - 1 if year > FIRST_YEAR else None
    next_year = year + 1 if year < LAST_YEAR else None
    year_availability = _availability_for_year(year, availability_contract)
    availability = (
        year_availability
        if year in (FIRST_YEAR, 2006) or year_availability["contract_present"]
        else None
    )
    title = (
        f"{year} 年中国省市县行政区划数据｜{LEVEL_CN['province']} {display['province']} · "
        f"{LEVEL_CN['prefecture']} {display['prefecture']} · {LEVEL_CN['county']} {display['county']}｜CTAmap"
    )
    early_note = ""
    if year == FIRST_YEAR:
        early_note = " 1949 为分区建国初期名义快照，日期分区待核；证据等级 reference；当前公开范围见下方 map/files 合同状态。"
    elif year in GRADE_YEARS:
        early_note = " 本年适用 1949–1979 分级参考限制，详见下文。"
    if year == FIRST_YEAR:
        title = "1949 年中国省市县行政区划数据（分区名义快照·参考级）｜CTAmap"
        if availability["map_available"] or availability["files_available"]:
            online_text = "1949 年专属地图/下载入口按实际公开合同生成。"
        else:
            online_text = "1949 年专属地图/下载入口尚未纳入当前公开范围，可查看动态地图总页与下载总页的实际可用年份。"
        description = (
            "1949 年中国省市县行政区划数据（CTAmap）：1949 为分区建国初期名义快照，日期分区待核；"
            "证据等级 reference，原生县面存在严重错位，不把县面当法定界线。"
            + online_text
            + " 同团队 1949–2026 年度产品序列保持不变。"
        )
    else:
        if year == 2006:
            map_text = "地图入口按公开合同提供" if availability["map_available"] else "当前公开地图合同未包含 2006 年专属地图入口"
            files_text = "下载入口按公开合同提供" if availability["files_available"] else "当前公开下载合同未包含 2006 年专属下载入口"
            description = (
                f"{year} 年中国省市县行政区划数据（CTAmap）：地图集要素 省级 {display['province']} 条、"
                f"地级 {display['prefecture']} 条、县级 {display['county']} 条，原生记录县级 {native['county']} 条。"
                f"含数据版本、分级参考、下载版本说明、省级目录与江源县批复说明；{map_text}；{files_text}。"
            )
        elif availability is not None:
            map_text = "地图入口按公开合同提供" if availability["map_available"] else f"当前公开地图合同未包含 {year} 年专属地图入口"
            files_text = "下载入口按公开合同提供" if availability["files_available"] else f"当前公开下载合同未包含 {year} 年专属下载入口"
            description = (
                f"{year} 年中国省市县行政区划数据（CTAmap）：地图集要素 省级 {display['province']} 条、"
                f"地级 {display['prefecture']} 条、县级 {display['county']} 条，原生记录县级 {native['county']} 条。"
                f"含数据版本、分级参考、下载版本说明与省级目录；{map_text}；{files_text}。"
            )
        else:
            description = (
                f"{year} 年中国省市县行政区划数据（CTAmap）：地图集要素 省级 {display['province']} 条、"
                f"地级 {display['prefecture']} 条、县级 {display['county']} 条，原生记录县级 {native['county']} 条。"
                "含数据版本、分级参考、下载版本说明、省级目录与地图集/下载/修订入口。"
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

    if year == FIRST_YEAR:
        early_callout = _render_1949_early_callout()
    else:
        early_callout = ""

    if year == FIRST_YEAR:
        availability_section = _render_1949_availability(year, availability)
        figure_section = _render_1949_figure()
        action_items = []
        if availability["map_available"]:
            action_items.append(
                f'<a class="btn btn-primary" href="{esc(_atlas_link(year))}">在地图集中查看 {year} 年</a>'
            )
        else:
            action_items.append('<a class="btn btn-primary" href="/atlas/">查看动态地图总页</a>')
        if availability["files_available"]:
            action_items.append(
                f'<a class="btn" href="/download/?year={year}">下载 {year} 年数据</a>'
            )
        else:
            action_items.append('<a class="btn" href="/download/">查看下载总页</a>')
        action_items.append(
            f'<a class="btn" href="/edit/?year={year}">参与修订 {year} 年</a>'
        )
        action_items.append('<a class="btn" href="/guide/">使用指南</a>')
        actions_html = '<div class="actions">' + ''.join(action_items) + '</div>'
        downloads_html = _render_annual_downloads(year) if availability["files_available"] else ""
    else:
        if year == 2006:
            availability_section = _render_2006_availability(year, availability)
            figure_section = _render_public_2006_update()
            action_items = []
            if availability["map_available"]:
                action_items.append(
                    f'<a class="btn btn-primary" href="{esc(_atlas_link(year))}">在地图集中查看 {year} 年</a>'
                )
            else:
                action_items.append('<a class="btn btn-primary" href="/atlas/">查看动态地图总页</a>')
            if availability["files_available"]:
                action_items.append(
                    f'<a class="btn" href="/download/?year={year}">下载 {year} 年数据</a>'
                )
            else:
                action_items.append('<a class="btn" href="/download/">查看下载总页</a>')
            action_items.append(
                f'<a class="btn" href="/edit/?year={year}">参与修订 {year} 年</a>'
            )
            action_items.append('<a class="btn" href="/guide/">使用指南</a>')
            actions_html = '<div class="actions">' + ''.join(action_items) + '</div>'
            downloads_html = _render_annual_downloads(year) if availability["files_available"] else ""
        elif availability is not None:
            availability_section = _render_generic_availability(year, availability)
            figure_section = ""
            action_items = []
            if availability["map_available"]:
                action_items.append(
                    f'<a class="btn btn-primary" href="{esc(_atlas_link(year))}">在地图集中查看 {year} 年</a>'
                )
            else:
                action_items.append('<a class="btn btn-primary" href="/atlas/">查看动态地图总页</a>')
            if availability["files_available"]:
                action_items.append(
                    f'<a class="btn" href="/download/?year={year}">下载 {year} 年数据</a>'
                )
            else:
                action_items.append('<a class="btn" href="/download/">查看下载总页</a>')
            action_items.append(
                f'<a class="btn" href="/edit/?year={year}">参与修订 {year} 年</a>'
            )
            action_items.append('<a class="btn" href="/guide/">使用指南</a>')
            actions_html = '<div class="actions">' + ''.join(action_items) + '</div>'
            downloads_html = _render_annual_downloads(year) if availability["files_available"] else ""
        else:
            availability_section = ""
            figure_section = ""
            actions_html = (
                '<div class="actions">\n'
                f'    <a class="btn btn-primary" href="{esc(_atlas_link(year))}">在地图集中查看 {year} 年</a>\n'
                f'    <a class="btn" href="/download/?year={year}">下载 {year} 年数据</a>\n'
                f'    <a class="btn" href="/edit/?year={year}">参与修订 {year} 年</a>\n'
                '    <a class="btn" href="/guide/">使用指南</a>\n'
                '  </div>'
            )
            downloads_html = _render_annual_downloads(year)

    quality = data["quality"]
    snapshot = data["snapshot"]
    edition = data["edition"]
    jsonld = _jsonld(data, canonical, description)
    map_available_for_links = True if availability is None else availability["map_available"]
    r2_section = _render_r2_section(data)
    if year == 2006 and availability is not None and not availability["files_available"]:
        r2_section = ""
    content_section = _render_year_page_content(year)
    figure_1999 = _render_1999_macau_update() if year == 1999 else ""
    main_sections = (
        _render_version_section(data)
        + early_callout
        + figure_section
        + figure_1999
        + content_section
        + _render_grade_section(data)
        + r2_section
        + _render_province_section(data, map_available=map_available_for_links)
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
<meta property="og:locale" content="zh_CN">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(description)}">
<meta property="og:url" content="{esc(canonical)}">
<meta name="twitter:card" content="summary">
<meta name="twitter:title" content="{esc(title)}">
<meta name="twitter:description" content="{esc(description)}">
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
    <p class="lead">{year} 年省级、地级、县级三层行政区划记录；地图集要素与原生记录数量见下方统计。{esc(early_note)}</p>
    <ul class="chips">
      <li>快照：{esc(snapshot)}</li>
      <li>证据等级：{esc(_quality_full(quality))}</li>
      <li>版本：{esc(_edition_short(edition))}</li>
      <li>年度：{year} / 1949–2026</li>
    </ul>
  </section>
  <section class="stats" aria-label="省地县记录数量">{''.join(stat_cards)}</section>
  <p class="note">主数字为地图集要素记录数，副文字为原生记录数；记录数描述图层内容，不等同法定行政单位数。</p>
  {delta_html}
  {availability_section}
  {actions_html}
  {downloads_html}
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
    <p class="footer-note">研究参考，不替代法定界线或行政区划文件；数据以对应版本为准。</p>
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


FIG_2006_PATH = "/img/years/2006/annual-2006-jiangyuan-220625-timeline.png"
FIG_2006_SHA256 = "075aa5d60090adcdf27cd79b7c3653f3de91ef1f5b984430f4a6c57610c83060"
FIG_2006_BYTES = 312405
FIG_2006_WIDTH = 2000
FIG_2006_HEIGHT = 1248
FIG_2006_APPROVAL_DATE = "2006-06-05"
FIG_2006_DOC_NUMBER = "国函〔2006〕44号"
FIG_2006_INDEX_NUMBER = "000014349/2006-00104"


def _render_2006_availability(year: int, availability: dict) -> str:
    map_text = (
        f"{year} 年地图已按当前公开合同纳入，可使用 {year} 年地图入口。"
        if availability["map_available"]
        else f"{year} 年当前未纳入公开地图合同，本页不提供 {year} 年专属地图入口。"
    )
    files_text = (
        f"{year} 年下载已按当前公开合同纳入，可使用 {year} 年下载入口。"
        if availability["files_available"]
        else f"{year} 年当前未纳入公开下载合同，本页不提供 {year} 年专属下载入口。"
    )
    hub_items = []
    if not availability["map_available"]:
        hub_items.append('<a href="/atlas/">前往动态地图总页</a>')
    if not availability["files_available"]:
        hub_items.append('<a href="/download/">前往下载总页</a>')
    hub_html = (
        f'<p class="note">请通过动态总页查看当前实际可用年份：{" · ".join(hub_items)}。</p>'
        if hub_items else ""
    )
    return f"""
<section class="card" id="public-availability" aria-labelledby="public-availability-title"
  data-page-year="{year}" data-map-available="{'true' if availability['map_available'] else 'false'}"
  data-files-available="{'true' if availability['files_available'] else 'false'}"
  data-contract-present="{'true' if availability['contract_present'] else 'false'}">
  <h2 id="public-availability-title">{year} 年公开范围状态（按实际 map/files 合同）</h2>
  <p data-status="map">{esc(map_text)}</p>
  <p data-status="files">{esc(files_text)}</p>
  {hub_html}
  <p class="note">本页 2006 年专属地图/下载入口只依据构建时的实际公开 map/files 合同生成；当前未纳入时保留保守呈现并指向动态总页，江源县批复日期与图件说明不受影响。</p>
</section>"""


def _render_generic_availability(year: int, availability: dict) -> str:
    """Render the generic availability status card for non-1949/2006 years."""
    if availability["map_available"]:
        map_text = f"{year} 年地图已按当前公开合同纳入，可使用 {year} 年地图入口。"
    else:
        map_text = f"{year} 年当前未纳入公开地图合同，本页不提供 {year} 年专属地图入口。"
    if availability["files_available"]:
        files_text = f"{year} 年下载已按当前公开合同纳入，可使用 {year} 年下载入口。"
    else:
        files_text = f"{year} 年当前未纳入公开下载合同，本页不提供 {year} 年专属下载入口。"
    hub_items = []
    if not availability["map_available"]:
        hub_items.append('<a href="/atlas/">前往动态地图总页</a>')
    if not availability["files_available"]:
        hub_items.append('<a href="/download/">前往下载总页</a>')
    hub_html = (
        f'<p class="note">请通过动态总页查看当前实际可用年份：{" · ".join(hub_items)}。</p>'
        if hub_items else ""
    )
    if availability["contract_present"]:
        note_text = (
            f"本页 {year} 年专属地图/下载入口只依据构建时的实际公开 map/files 合同生成；"
            "当前未纳入时保留保守呈现并指向动态总页。"
        )
    else:
        note_text = "构建时未提供可靠公开 map/files 合同，本页仅保留动态地图总页与下载总页入口。"
    return f"""
<section class="card" id="public-availability" aria-labelledby="public-availability-title"
  data-page-year="{year}" data-map-available="{'true' if availability['map_available'] else 'false'}"
  data-files-available="{'true' if availability['files_available'] else 'false'}"
  data-contract-present="{'true' if availability['contract_present'] else 'false'}">
  <h2 id="public-availability-title">{year} 年公开范围状态（按实际 map/files 合同）</h2>
  <p data-status="map">{esc(map_text)}</p>
  <p data-status="files">{esc(files_text)}</p>
  {hub_html}
  <p class="note">{esc(note_text)}</p>
</section>"""


def _render_public_2006_update() -> str:
    """Render the minimal 2006 amendment/figure section on the public /years/2006/ page."""
    pic_open, pic_close = _picture_open(
        FIG_2006_PATH, width=FIG_2006_WIDTH, height=FIG_2006_HEIGHT
    )
    return f"""
<section class="card" id="jiangyuan-2006-update" aria-labelledby="jiangyuan-2006-update-title"
  data-page-year="2006" data-source-year="2006" data-approval-date="{FIG_2006_APPROVAL_DATE}"
  data-figure-role="jiangyuan-220625-official-date-timeline" data-not-map="true"
  data-cloud-data-switch-claimed="false">
  <h2 id="jiangyuan-2006-update-title">2006 年江源县 220625 与白山市江源区 220605：批复日期与年初快照</h2>
  <p><strong>本次校正江源县批复日期；2006 年初仍为江源县；实施日待核。</strong>{FIG_2006_DOC_NUMBER}批复日期为 <strong>{FIG_2006_APPROVAL_DATE}</strong>（中国政府网国务院公报/目录索引号 {FIG_2006_INDEX_NUMBER}；白山市人民政府页）。旧说明写“4 月 17 日”，与官方目录不一致；4 月 17 日仅见于无关文书国办函〔2006〕31号。</p>
  <p><strong>年初快照与批复后实体：</strong>2006 年年初快照保留变更前状态：江源县（220625）仍在快照中；批复后的江源区（220605）为年内后续实体，尚未据以改写年初快照，实施时态为批准待实施，实施与挂牌日期待核。</p>
  <figure id="fig-2006-jiangyuan-220625" style="margin:18px 0 0">
    <a href="{FIG_2006_PATH}" rel="noopener" aria-label="打开 2006 年江源县 220625 年初快照与年内批复时间线原图" style="display:block">
      {pic_open}<img src="{FIG_2006_PATH}" alt="2006 年年初快照中的江源县 220625 与年内批复：国函〔2006〕44号批复日期 2006-06-05，批复后实体为白山市江源区 220605（挂牌/实施日待核）。文字时间线示意，非地图。" width="{FIG_2006_WIDTH}" height="{FIG_2006_HEIGHT}" loading="lazy" decoding="async" data-image-bytes="{FIG_2006_BYTES}" style="display:block;width:100%;max-width:100%;height:auto">{pic_close}
    </a>
    <figcaption style="margin-top:12px;color:#2a4743;font-size:.9rem;line-height:1.75">
      <p><strong>2006 年江源县 220625 与白山市江源区 220605：年初快照、年内批复与批复后实体时间线。</strong>本图为项目原创文字时间线示意，非地图；不推定实施或挂牌日期，不承诺已向云端切换数据。</p>
      <p><strong>来源：</strong>中国政府网国务院公报/目录（索引号 {FIG_2006_INDEX_NUMBER}）、白山市人民政府页、官方公开文字与 CTAmap 项目原创版式。</p>
      <p style="color:#5d736f;font-size:.82rem">图件：<code>annual-2006-jiangyuan-220625-timeline.png</code> · {FIG_2006_WIDTH}×{FIG_2006_HEIGHT} · {FIG_2006_BYTES} B</p>
    </figcaption>
  </figure>
</section>"""


FIG_2010_PATH = "/img/years/2010/annual-2010-luxi-mangshi-533103-timeline.png"
FIG_2010_SHA256 = "62336c765c3ef8617722ea0439e39ca7b36e793b993eb4919af84da886bc6412"
FIG_2010_BYTES = 369475
FIG_2010_WIDTH = 2000
FIG_2010_HEIGHT = 1248
FIG_2010_APPROVAL_DATE = "2010-07-12"
FIG_2010_DOC_NUMBER = "民函〔2010〕166号"


def _render_public_2010_update() -> str:
    """Render the minimal 2010 Luxi/Mangshi correction/figure section on the public /years/2010/ page."""
    pic_open, pic_close = _picture_open(
        FIG_2010_PATH, width=FIG_2010_WIDTH, height=FIG_2010_HEIGHT
    )
    return f"""
<section class="card" id="luxi-mangshi-2010-update" aria-labelledby="luxi-mangshi-2010-update-title"
  data-page-year="2010" data-source-year="2010" data-approval-date="{FIG_2010_APPROVAL_DATE}"
  data-figure-role="luxi-mangshi-533103-date-timeline" data-not-map="true"
  data-cloud-data-switch-claimed="false">
  <h2 id="luxi-mangshi-2010-update-title">2010 年潞西市 533103 与芒市 533103：批复日期与快照说明</h2>
  <p><strong>本次仅确证批复日期 2010-07-12；不将年初名称/代码、挂牌或实施写成已证变化。</strong>{FIG_2010_DOC_NUMBER}批复日期为 <strong>{FIG_2010_APPROVAL_DATE}</strong>（官方芒市年鉴记国务院批准；民政部目录列“潞西市更名为芒市”；批复转录落款同日期，原件未直接见）。旧说明写“7 月 2 日”，与官方来源不一致。</p>
  <p><strong>快照与实施口径：</strong>2010 年年初页面目录保持原样，不据本次日期校正改写年初名称或代码；实施时态保留“批准待实施”，实施与挂牌日期待核。</p>
  <figure id="fig-2010-luxi-mangshi-533103" style="margin:18px 0 0">
    <a href="{FIG_2010_PATH}" rel="noopener" aria-label="打开 2010 年潞西市 533103 与芒市 533103 批复日期时间线原图" style="display:block">
      {pic_open}<img src="{FIG_2010_PATH}" alt="2010 年潞西市 533103 与芒市 533103：民函〔2010〕166号批复日期 2010-07-12，2010 年年初快照背景与批复后名称；实施/挂牌日待核。文字时间线示意，非地图。" width="{FIG_2010_WIDTH}" height="{FIG_2010_HEIGHT}" loading="lazy" decoding="async" data-image-bytes="{FIG_2010_BYTES}" style="display:block;width:100%;max-width:100%;height:auto">{pic_close}
    </a>
    <figcaption style="margin-top:12px;color:#2a4743;font-size:.9rem;line-height:1.75">
      <p><strong>2010 年潞西市 533103 与芒市 533103：年初快照背景、年内批复日期与批复后名称时间线。</strong>本图为项目原创文字时间线示意，非地图；仅确证批准/批复日期 2010-07-12，不将年初名称/代码、挂牌或实施写成已证变化，不推定实施或挂牌日期，不承诺已向云端切换数据。</p>
      <p><strong>来源：</strong>芒市人民政府《2020年芒市统计年鉴》（记 2010-07-12 国务院批准潞西市更名为芒市）；民政部全国行政区划信息查询平台 2010 年云南省县级以上行政区划变更情况（列“潞西市更名为芒市”，未载日期/文号）；民政部民函〔2010〕166号批复转录（落款 2010-07-12，原件未直接见）；官方公开文字与 CTAmap 项目原创版式。</p>
      <p style="color:#5d736f;font-size:.82rem">图件：<code>annual-2010-luxi-mangshi-533103-timeline.png</code> · {FIG_2010_WIDTH}×{FIG_2010_HEIGHT} · {FIG_2010_BYTES} B</p>
    </figcaption>
  </figure>
</section>"""



YEAR_PAGE_CONTENT_DIR = Path(__file__).resolve().parent / "year_page_content"
YEAR_PAGE_CONTENT_SCHEMA = "ctamap.year_page_content_card.v1"

# 民政部“全国行政区划信息查询平台”只解析明文 HTTP（主机 xzqh.mca.gov.cn 的 HTTPS
# 探测为 000/超时，不可达）。年度页本身是 HTTPS 页面，因此该主机的引用一律不渲染
# 成可点击外链（避免混合内容与死链），只保留来源文字并显式标注不可达。
XZQH_PLATFORM_HOST = "xzqh.mca.gov.cn"
XZQH_PLATFORM_RE = re.compile(
    r"https?://xzqh\.mca\.gov\.cn/description\?dcpid=(\d{4})"
)
XZQH_WITHHELD_NOTE = "（该平台仅明文 HTTP 可达、HTTPS 不可达；此处仅列文字来源，不提供外链）"
# 明确禁止出现在年度页卡片中的明文 HTTP；只有站内相对路径或 https 才允许外链。
_PLAINTEXT_HTTP_RE = re.compile(r"(?i)(?<![a-z0-9])http://")


def _normalize_year_content_card(raw: dict, *, name: str) -> dict:
    """Make a content card publishable: no plaintext-HTTP links, no dead xzqh links.

    The 民政部 xzqh.mca.gov.cn platform is only reachable over plaintext HTTP, so
    every reference to it (as a source ``url`` or inline in ``text``) is turned
    into a text-only citation with an explicit unreachable note. Any remaining
    plaintext ``http://`` URL in card text is rejected so a future card cannot
    reintroduce mixed content on an HTTPS page.
    """
    card = json.loads(json.dumps(raw))  # deep copy; never mutate the file data
    sources = card.get("sources")
    if not isinstance(sources, list):
        raise ValueError(f"year page content card sources invalid: {name}")
    for src in sources:
        if not isinstance(src, dict):
            raise ValueError(f"year page content card source invalid: {name}")
        url = src.get("url")
        if isinstance(url, str) and XZQH_PLATFORM_HOST in url:
            # Drop the unreachable host link entirely; keep the citation text
            # plus a plain-text dcpid identifier so provenance stays readable.
            dcpid = XZQH_PLATFORM_RE.search(url)
            src.pop("url", None)
            text = str(src.get("text", "")).strip()
            if dcpid and f"dcpid={dcpid.group(1)}" not in text:
                text = f"{text}（平台 dcpid={dcpid.group(1)} 条目）"
            if XZQH_WITHHELD_NOTE not in text:
                src["text"] = f"{text}{XZQH_WITHHELD_NOTE}"
        text = src.get("text")
        if isinstance(text, str) and XZQH_PLATFORM_RE.search(text):
            # Inline platform URL: keep the dcpid as a plain-text identifier so
            # provenance is readable, but never emit an http:// link.
            text = XZQH_PLATFORM_RE.sub(
                lambda m: f"民政部该平台 dcpid={m.group(1)} 条目", text
            )
            if XZQH_WITHHELD_NOTE not in text:
                text = f"{text}{XZQH_WITHHELD_NOTE}"
            src["text"] = text
    for key in ("paragraphs", "required_page_text"):
        for item in card.get(key) or []:
            if isinstance(item, str) and _PLAINTEXT_HTTP_RE.search(item):
                raise ValueError(
                    f"year page content card {name} {key} contains a plaintext http:// URL; "
                    "use https or a relative path"
                )
    return card


def _load_year_page_content_cards() -> dict[int, dict]:
    """Load data-only per-year content cards from year_page_content/<YYYY>.json."""
    cards: dict[int, dict] = {}
    if not YEAR_PAGE_CONTENT_DIR.is_dir():
        return cards
    for path in sorted(YEAR_PAGE_CONTENT_DIR.glob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("schema") != YEAR_PAGE_CONTENT_SCHEMA:
            raise ValueError(f"year page content card schema mismatch: {path.name}")
        year = raw.get("year")
        if isinstance(year, bool) or not isinstance(year, int) or year not in YEARS:
            raise ValueError(f"year page content card year invalid: {path.name}")
        if year in cards:
            raise ValueError(f"duplicate year page content card: {year}")
        for key in ("section_id", "title", "paragraphs", "figure", "sources"):
            if not raw.get(key):
                raise ValueError(f"year page content card missing {key}: {path.name}")
        cards[year] = _normalize_year_content_card(raw, name=path.name)
    return cards


def _render_year_page_content(year: int) -> str:
    """Render optional data-driven year content cards via one shared card structure.

    New years add only year_page_content/<YYYY>.json and image assets; no per-year
    builder branches are required. Existing 1949/2006/2010 blocks remain unchanged.
    """
    card = _load_year_page_content_cards().get(year)
    if card is None:
        return ""
    fig = card["figure"]
    extra_attrs = "".join(
        f' {esc(str(k))}="{esc(str(v))}"'
        for k, v in sorted(card.get("page_attrs", {}).items())
    )
    paragraph_html = "".join(card.get("paragraphs", []))
    caption_html = "".join(fig.get("captions", []))
    source_items = []
    for src in card.get("sources", []):
        source_text = esc(src.get("text", ""))
        url = src.get("url")
        if url:
            source_items.append(f'<a href="{esc(url)}" rel="noopener">{source_text}</a>')
        else:
            source_items.append(source_text)
    source_html = "；".join(source_items)
    filename = Path(fig["path"]).name
    pic_open, pic_close = _picture_open(
        fig["path"], width=int(fig["width"]), height=int(fig["height"])
    )
    return f"""
<section class="card" id="{esc(card["section_id"])}" aria-labelledby="{esc(card["section_id"])}-title"
  data-page-year="{year}" data-source-year="{year}"{extra_attrs}
  data-cloud-data-switch-claimed="false">
  <h2 id="{esc(card["section_id"])}-title">{esc(card["title"])}</h2>
  {paragraph_html}
  <figure id="{esc(fig["id"])}" style="margin:18px 0 0">
    <a href="{esc(fig["path"])}" rel="noopener" aria-label="{esc(fig["aria_label"])}" style="display:block">
      {pic_open}<img src="{esc(fig["path"])}" alt="{esc(fig["alt"])}" width="{int(fig["width"])}" height="{int(fig["height"])}" loading="lazy" decoding="async" data-image-bytes="{int(fig["bytes"])}" style="display:block;width:100%;max-width:100%;height:auto">{pic_close}
    </a>
    <figcaption style="margin-top:12px;color:#2a4743;font-size:.9rem;line-height:1.75">
      {caption_html}
      <p><strong>来源：</strong>{source_html}</p>
      <p style="color:#5d736f;font-size:.82rem">图件：<code>{esc(filename)}</code> · {int(fig["width"])}×{int(fig["height"])} · {int(fig["bytes"])} B</p>
    </figcaption>
  </figure>
</section>"""


def _render_public_note(data: dict, downloads_available: bool = True) -> str:
    year = data["year"]
    native = isinstance(data.get("native_stats"), dict)
    inherit = ""
    if data.get("inherited") or data.get("sourceYear", year) != year:
        inherit = f" 本年度目录为继承目录，源年份为 {data.get('sourceYear', year)} 年。"
    if native:
        if downloads_available:
            source_html = (
                f"  <p>省地县统计来自已按外部清单/索引固定的逐年原生原始精度年度索引；"
                "公开年度目录与公开下载索引仅用于省级名称/链接与公开下载条目。"
                "旧公开目录统计为历史统计口径（不含未归入省级载体的记录与仅名录记录），不作为本页当前统计。</p>"
            )
        else:
            source_html = (
                f"  <p>省地县统计来自已按外部清单/索引固定的逐年原生原始精度年度索引；"
                "公开年度目录仅用于省级名称/链接与历史目录对照；"
                "旧公开目录统计为历史统计口径（不含未归入省级载体的记录与仅名录记录），不作为本页当前统计。</p>"
            )
        title = "公开目录与统计口径说明"
    else:
        if downloads_available:
            source_html = f"  <p>本页由公开年度目录与公开下载索引生成，仅展示公开的省地县统计、省级目录与公开下载条目。</p>"
        else:
            update_suffix = "与江源县批复说明" if year == 2006 else ""
            source_html = f"  <p>本页由公开年度目录生成，仅展示公开的省地县统计、省级目录{update_suffix}。</p>"
        title = "公开目录说明"
    return f"""
<section class="card" id="public-note" aria-labelledby="public-title">
  <h2 id="public-title">{title}</h2>
{source_html}
  <p>目录年份 {year}。{esc(inherit.strip())}</p>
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
                shown_version = _public_version_label(str(item["version"]))
                if shown_version:
                    meta_parts.append(f"版本 {shown_version}")
            if item.get("bytes") is not None:
                meta_parts.append(_format_bytes(item["bytes"]))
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
  <p>以下条目来自公开下载索引。</p>
  {body}
</section>"""


def _render_public_figures(data: dict) -> str:
    """渲染年度媒体清单中的真实 HTML 图件；无图件时保持原页面不变。"""
    year = int(data["year"])
    figures = data.get("figures") or []
    if not figures:
        return ""
    items = []
    for figure in figures:
        license_status = figure.get("license_status")
        if license_status not in PUBLIC_MEDIA_LICENSE_STATUSES:
            raise ValueError(f"{year} 配图许可未公开清权：{license_status!r}")
        rel_path = _media_safe_path(figure.get("path"), f"{year} figure path")
        src = "./" + rel_path
        release = "true" if figure.get("release_ready") else "false"
        source_image_sha = figure.get("source_image_sha256", figure["sha256"])
        items.append(
            f'<figure class="figure-wrap" data-page-year="{year}" '
            f'data-source-year="{esc(figure["source_year"])}" '
            f'data-comparison-kind="{esc(figure["comparison_kind"])}" '
            f'data-figure-role="{esc(figure["figure_role"])}" '
            f'data-image-sha256="{esc(figure["sha256"])}" '
            f'data-source-image-sha256="{esc(source_image_sha)}" '
            f'data-dataset-sha256="{esc(figure["dataset_sha256"])}" '
            f'data-dataset-file="{esc(figure["dataset_file"])}" '
            f'data-evidence-sha256="{esc(figure["evidence_sha256"])}" '
            f'data-license-status="{esc(license_status)}" data-release-ready="{release}">'
            f'<a class="figure-link" href="{esc(src)}" rel="noopener">'
            f'<img src="{esc(src)}" alt="{esc(figure["alt"])}" '
            f'width="{int(figure["width"])}" height="{int(figure["height"])}" '
            f'loading="lazy" decoding="async"></a>'
            f'<figcaption><strong>{esc(figure["caption"])}</strong>'
            f'<span class="figure-meta">来源年份 {esc(figure["source_year"])} · '
            f'同源数据 {esc(figure["dataset_file"])} SHA256 <code>{esc(figure["dataset_sha256"])}</code> · '
            f'图件 SHA256 <code>{esc(figure["sha256"])}</code> · '
            f'证据 SHA256 <code>{esc(figure["evidence_sha256"])}</code> · '
            f'使用状态 {esc(license_status)} · 许可 {esc(figure["license"])}</span>'
            f'<a class="figure-open" href="{esc(src)}" rel="noopener">点击打开原图</a>'
            f'</figcaption></figure>'
        )
    return f"""
<section class="card year-figures" id="annual-media-figures" aria-labelledby="annual-media-figures-title" data-figure-count="{len(figures)}">
  <h2 id="annual-media-figures-title">{year} 年相关图件</h2>
  <p class="note">图件由 packages/{year}/{ANNUAL_MEDIA_MANIFEST_NAME} 年度媒体清单嵌入；保留图像 SHA、同源数据 SHA 与使用状态，点击图片或“点击打开原图”查看原图。</p>
  <div class="figure-grid">
    {''.join(items)}
  </div>
</section>"""


def render_public_year_html(data: dict, all_data: list[dict] | None = None, availability_contract: dict | None = None) -> str:
    """渲染团队修订公开版年度页；仅使用 collect_public_data 的公开白名单字段。"""
    year = int(data["year"])
    if year not in YEARS:
        raise ValueError(f"年份超出范围：{year}")
    display = data["display"]
    native_stats = data.get("native_stats") if isinstance(data.get("native_stats"), dict) else None
    is_native = native_stats is not None
    totals = (
        {level: int(native_stats["levels"][level]["records_total"]) for level in LEVELS}
        if is_native else {level: int(display[level]) for level in LEVELS}
    )
    catalogue_only = (
        {level: int(native_stats["levels"][level]["catalogue_only_ids"]) for level in LEVELS}
        if is_native else None
    )
    county_catalogue_note = (
        f"（县级其中仅名录 {catalogue_only['county']} 条）"
        if is_native and catalogue_only["county"] > 0 else ""
    )
    years = sorted(int(item["year"]) for item in all_data) if all_data else [year]
    canonical = f"{SITE_ORIGIN}/years/{year}/"
    availability = _availability_for_year(year, availability_contract)
    title = (
        f"{year} 年中国省市县行政区划数据（{PRODUCT_VERSION_SHORT}）｜{LEVEL_CN['province']} {totals['province']} · "
        f"{LEVEL_CN['prefecture']} {totals['prefecture']} · {LEVEL_CN['county']} {totals['county']}｜CTAmap"
    )
    if year == FIRST_YEAR:
        title = "1949 年中国省市县行政区划数据（分区名义快照·参考级）｜CTAmap"
        if availability["map_available"] or availability["files_available"]:
            online_text = "1949 年专属地图/下载入口按实际公开合同生成。"
        else:
            online_text = "1949 年专属地图/下载入口尚未纳入当前公开范围，可查看动态地图总页与下载总页的实际可用年份。"
        if is_native:
            description = (
                "1949 年中国省市县行政区划数据（CTAmap）：1949 为分区建国初期名义快照，日期分区待核；"
                "证据等级 reference，原生县面存在严重错位，不把县面当法定界线。"
                f"原生原始精度索引记录 省级 {totals['province']} 条、地级 {totals['prefecture']} 条、县级 {totals['county']} 条{county_catalogue_note}。"
                + online_text
                + " 同团队 1949–2026 年度产品序列保持不变。"
            )
        else:
            description = (
                "1949 年中国省市县行政区划数据（CTAmap）：1949 为分区建国初期名义快照，日期分区待核；"
                "证据等级 reference，原生县面存在严重错位，不把县面当法定界线。"
                + online_text
                + " 同团队 1949–2026 年度产品序列保持不变。"
            )
    else:
        if year == 2006:
            map_text = "地图入口按公开合同提供" if availability["map_available"] else "当前公开地图合同未包含 2006 年专属地图入口"
            files_text = "下载条目按公开合同提供" if availability["files_available"] else "当前公开下载合同未包含 2006 年专属下载条目"
            if is_native:
                description = (
                    f"{year} 年中国省市县行政区划数据（{PRODUCT_VERSION_SHORT}，CTAmap）：原生原始精度索引记录 省级 {totals['province']} 条、"
                    f"地级 {totals['prefecture']} 条、县级 {totals['county']} 条{county_catalogue_note}。"
                    f"含公开省级目录与江源县批复说明；{map_text}；{files_text}。"
                )
            else:
                description = (
                    f"{year} 年中国省市县行政区划数据（{PRODUCT_VERSION_SHORT}，CTAmap）：公开目录省级 {display['province']} 条、"
                    f"地级 {display['prefecture']} 条、县级 {display['county']} 条。"
                    f"含公开省级目录与江源县批复说明；{map_text}；{files_text}。"
                )
        else:
            download_text = "含公开省级目录与公开下载条目。" if availability["files_available"] else "含公开省级目录。"
            if is_native:
                description = (
                    f"{year} 年中国省市县行政区划数据（{PRODUCT_VERSION_SHORT}，CTAmap）：原生原始精度索引记录 省级 {totals['province']} 条、"
                    f"地级 {totals['prefecture']} 条、县级 {totals['county']} 条{county_catalogue_note}。{download_text}"
                )
            else:
                description = (
                    f"{year} 年中国省市县行政区划数据（{PRODUCT_VERSION_SHORT}，CTAmap）：公开目录省级 {display['province']} 条、"
                    f"地级 {display['prefecture']} 条、县级 {display['county']} 条。{download_text}"
                )
    keywords = (
        f"{year}年行政区划,{year}年省市县,{year}年中国行政区划,CTAmap,{year}年公开数据"
    )
    stat_cards = []
    for level in LEVELS:
        if is_native:
            co = int(catalogue_only[level])
            sub = f'<span class="stat-sub">其中仅名录 {co} 条</span>' if co > 0 else ""
            stat_cards.append(
                f'<div class="stat"><span class="stat-label">{LEVEL_CN[level]}</span>'
                f'<strong class="stat-num" id="stat-{level}" data-count="{totals[level]}" '
                f'data-catalogue-only="{co}" data-stats-source="native-index">{totals[level]}</strong>'
                f'<span class="stat-unit">条原生索引记录</span>{sub}</div>'
            )
        else:
            stat_cards.append(
                f'<div class="stat"><span class="stat-label">{LEVEL_CN[level]}</span>'
                f'<strong class="stat-num" id="stat-{level}" data-count="{display[level]}">{display[level]}</strong>'
                f'<span class="stat-unit">条公开目录记录</span></div>'
            )
    jsonld_name = (
        f"{year} 年中国省市县行政区划数据（{PRODUCT_VERSION_SHORT}）"
        if year != FIRST_YEAR
        else None
    )
    jsonld = _jsonld(data, canonical, description, name=jsonld_name)
    if year == FIRST_YEAR:
        availability_section = _render_1949_availability(year, availability)
        sections = (
            _render_1949_early_callout()
            + _render_1949_figure()
            + (_render_public_downloads(data) if availability["files_available"] else "")
            + _render_province_section(data, map_available=availability["map_available"])
        )
        action_items = []
        if availability["map_available"]:
            action_items.append(
                f'<a class="btn btn-primary" href="{esc(_atlas_link(year))}">在地图集中查看 {year} 年</a>'
            )
        else:
            action_items.append('<a class="btn btn-primary" href="/atlas/">查看动态地图总页</a>')
        if availability["files_available"]:
            action_items.append(
                f'<a class="btn" href="/download/?year={year}">前往 {year} 年下载页</a>'
            )
        else:
            action_items.append('<a class="btn" href="/download/">查看下载总页</a>')
        action_items.append(
            f'<a class="btn" href="/edit/?year={year}">参与修订 {year} 年</a>'
        )
        action_items.append('<a class="btn" href="/guide/">使用指南</a>')
        actions_html = '<div class="actions">' + ''.join(action_items) + '</div>'
        downloads_html = _render_annual_downloads(year) if availability["files_available"] else ""
        crumbs_label = f"{year} 年"
        eyebrow = f"年度数据 · {year}"
        h1_text = f"{year} 年中国省市县行政区划数据"
        lead_text = "1949 年分区建国初期名义快照，日期分区待核；证据等级 reference；公开入口按实际 map/files 合同呈现在下方。"
        chips_html = (
            '<ul class="chips">'
            '<li>快照：1949 分区建国初期（日期分区待核）</li>'
            '<li>证据等级：参考级（reference）</li>'
            '<li>年度：1949 / 1949–2026</li>'
            '</ul>'
        )
        note_text = (
            "数字为原生原始精度索引记录数（含未归入省级载体的记录与仅名录记录），具体各层仅名录数见统计卡；不是几何面数，也不等同法定行政单位数。"
            "旧公开目录统计为历史统计口径（不含未归入省级载体的记录与仅名录记录），不作为本页当前统计。"
            if is_native else "数字为公开目录记录数，记录数描述目录内容，不等同法定行政单位数。"
        )
        footer_note = "研究参考，不替代法定界线或行政区划文件；数据以对应版本为准。"
    else:
        map_available_year = availability["map_available"]
        files_available_year = availability["files_available"]
        if year == 2006:
            availability_section = _render_2006_availability(year, availability)
        else:
            availability_section = _render_generic_availability(year, availability)
        sections = (
            _render_public_note(data, downloads_available=files_available_year)
            + (_render_public_downloads(data) if files_available_year else "")
            + _render_province_section(data, map_available=map_available_year)
        )
        action_items = []
        if map_available_year:
            action_items.append(
                f'<a class="btn btn-primary" href="{esc(_atlas_link(year))}">在地图集中查看 {year} 年</a>'
            )
        else:
            action_items.append('<a class="btn btn-primary" href="/atlas/">查看动态地图总页</a>')
        if files_available_year:
            action_items.append(
                f'<a class="btn" href="/download/?year={year}">前往 {year} 年下载页</a>'
            )
        else:
            action_items.append('<a class="btn" href="/download/">查看下载总页</a>')
        action_items.append(
            f'<a class="btn" href="/edit/?year={year}">参与修订 {year} 年</a>'
        )
        action_items.append('<a class="btn" href="/guide/">使用指南</a>')
        actions_html = '<div class="actions">' + ''.join(action_items) + '</div>'
        downloads_html = _render_annual_downloads(year) if files_available_year else ""
        crumbs_label = f"{year} 年（{PRODUCT_VERSION_SHORT}）"
        eyebrow = f"{PRODUCT_VERSION_SHORT} · {year}"
        h1_text = f"{year} 年中国省市县行政区划数据（{PRODUCT_VERSION_SHORT}）"
        if year == 2006:
            if not map_available_year and not files_available_year:
                lead_text = f"{year} 年{PRODUCT_VERSION_SHORT}页面；公开目录记录数量见下方统计；当前公开地图/下载合同未包含 {year} 年专属入口，本页仅保留年度说明与图件。"
            elif not map_available_year:
                lead_text = f"{year} 年{PRODUCT_VERSION_SHORT}页面；公开目录记录数量见下方统计；当前公开地图合同未包含 {year} 年专属入口。"
            elif not files_available_year:
                lead_text = f"{year} 年{PRODUCT_VERSION_SHORT}页面；公开目录记录数量见下方统计；当前公开下载合同未包含 {year} 年专属入口。"
            else:
                lead_text = f"{year} 年{PRODUCT_VERSION_SHORT}页面；公开目录记录数量见下方统计，来源为公开目录与公开下载索引。"
            footer_note = f"{PRODUCT_VERSION_SHORT} · 研究参考，不替代法定界线或行政区划文件。年度专属入口以实际公开 map/files 合同为准。"
        else:
            if not map_available_year and not files_available_year:
                lead_text = f"{year} 年{PRODUCT_VERSION_SHORT}页面；公开目录记录数量见下方统计；当前公开地图/下载合同未包含 {year} 年专属入口。"
            elif not map_available_year:
                lead_text = f"{year} 年{PRODUCT_VERSION_SHORT}页面；公开目录记录数量见下方统计；当前公开地图合同未包含 {year} 年专属入口。"
            elif not files_available_year:
                lead_text = f"{year} 年{PRODUCT_VERSION_SHORT}页面；公开目录记录数量见下方统计；当前公开下载合同未包含 {year} 年专属入口。"
            else:
                lead_text = f"{year} 年{PRODUCT_VERSION_SHORT}页面；公开目录记录数量见下方统计，来源为公开目录与公开下载索引。"
            if not map_available_year or not files_available_year:
                footer_note = f"{PRODUCT_VERSION_SHORT} · 研究参考，不替代法定界线或行政区划文件。年度专属入口以实际公开 map/files 合同为准。"
            else:
                footer_note = f"{PRODUCT_VERSION_SHORT} · 研究参考，不替代法定界线或行政区划文件。数据以公开目录与公开下载索引为准。"
        if is_native:
            lead_text = lead_text.replace("公开目录记录数量", "原生原始精度索引记录数量")
            lead_text = lead_text.replace("来源为公开目录与公开下载索引", "统计来自原生原始精度索引，下载条目来自公开下载索引")
        chips_html = (
            '<ul class="chips">'
            f'<li>{PRODUCT_VERSION_LABEL}</li>'
            + ('<li>统计：原生原始精度索引</li>' if is_native else '')
            + f'<li>年度：{year}</li>'
            + f'<li>目录：公开年度目录</li>'
            + '</ul>'
        )
        note_text = (
            "数字为原生原始精度索引记录数（含未归入省级载体的记录与仅名录记录），具体各层仅名录数见统计卡；不是几何面数，也不等同法定行政单位数。"
            if is_native else "数字为公开目录要素记录数，记录数描述目录内容，不等同法定行政单位数。"
        )
    update_1999 = _render_1999_macau_update() if year == 1999 else ""
    update_2006 = _render_public_2006_update() if year == 2006 else ""
    update_2010 = _render_public_2010_update() if year == 2010 else ""
    content_section = _render_year_page_content(year)
    media_figures = _render_public_figures(data)
    stats_aria = "省地县原生原始精度索引记录数量" if is_native else "省地县公开目录数量"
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
<meta property="og:locale" content="zh_CN">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(description)}">
<meta property="og:url" content="{esc(canonical)}">
<meta name="twitter:card" content="summary">
<meta name="twitter:title" content="{esc(title)}">
<meta name="twitter:description" content="{esc(description)}">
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
    <span aria-current="page">{crumbs_label}</span>
  </nav>
  <section class="hero">
    <p class="eyebrow">{eyebrow}</p>
    <h1>{h1_text}</h1>
    <p class="lead">{lead_text}</p>
    {chips_html}
  </section>
  <section class="stats" aria-label="{stats_aria}">{''.join(stat_cards)}</section>
  <p class="note">{note_text}</p>
  {availability_section}{update_1999}{update_2006}{update_2010}{content_section}{media_figures}
  {actions_html}
  {downloads_html}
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
    <p class="footer-note">{footer_note}</p>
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


def write_outputs(all_data: list[dict], dist_dir: Path, availability_contract: dict | None = None) -> dict:
    """只写年度页、年度索引与 sitemap-years.xml；不清理、不改动 dist 其他文件。"""
    _validated_output_years(all_data)
    validate_build_inputs()
    dist_dir = Path(dist_dir)
    years_dir = dist_dir / "years"
    years_dir.mkdir(parents=True, exist_ok=True)
    written_pages = 0
    for data in all_data:
        year = int(data["year"])
        target_dir = years_dir / str(year)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / "index.html"
        target.write_text(render_year_html(data, all_data, availability_contract), encoding="utf-8")
        written_pages += 1
    index_path = years_dir / "index.html"
    index_path.write_text(render_years_index_html(all_data, public_mode=False), encoding="utf-8")
    sitemap = dist_dir / "sitemap-years.xml"
    sitemap.write_text(render_sitemap(), encoding="utf-8")
    return {
        "pages": written_pages,
        "index": str(index_path),
        "sitemap": str(sitemap),
        "dist": str(dist_dir),
    }


def build(dist_dir: Path, availability_contract: dict | None = None, **paths) -> dict:
    all_data = collect_year_data(**paths)
    return write_outputs(all_data, dist_dir, availability_contract)


def _write_public_media(data: dict, target_dir: Path, source_root: Path | None) -> int:
    """复制年度图件并写出脱敏媒体清单；字节不改并再次核对 SHA。"""
    year = int(data["year"])
    figures = data.get("figures") or []
    if not figures:
        return 0
    if source_root is None:
        raise RuntimeError(f"{year} 含年度图件时必须提供公开根目录以复制图件字节")
    source_root = Path(source_root)
    copied = 0
    for figure in figures:
        rel_path = _media_safe_path(figure.get("path"), f"{year} figure path")
        source = source_root / "packages" / str(year) / Path(*rel_path.split("/"))
        target = target_dir / Path(*rel_path.split("/"))
        if _media_is_link(source) or not source.is_file():
            raise RuntimeError(f"{year} 图件源文件缺失或不是常规文件：{rel_path}")
        raw = source.read_bytes()
        if len(raw) != int(figure["bytes"]) or _media_sha256_bytes(raw) != figure["sha256"]:
            raise RuntimeError(f"{year} 图件源文件字节或 SHA 与清单不一致：{rel_path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        copied_raw = target.read_bytes()
        if copied_raw != raw or _media_sha256_bytes(copied_raw) != figure["sha256"]:
            raise RuntimeError(f"{year} 复制后的图件未保持字节/SHA：{rel_path}")
        copied += 1
    manifest = {
        "schema": ANNUAL_MEDIA_SCHEMA,
        "year": year,
        "release_ready": bool(data.get("media_release_ready", False)),
        "figures": figures,
    }
    manifest_path = target_dir / ANNUAL_MEDIA_MANIFEST_NAME
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return copied


def write_public_outputs(
    all_data: list[dict], dist_dir: Path, availability_contract: dict | None = None,
    source_root: Path | None = None,
) -> dict:
    """写出团队修订公开版年度页、年度索引与仅含公开年份的 sitemap-years.xml。"""
    _validated_output_years(all_data)
    validate_build_inputs()
    dist_dir = Path(dist_dir)
    years_dir = dist_dir / "years"
    years_dir.mkdir(parents=True, exist_ok=True)
    written_pages = 0
    copied_assets = 0
    for data in all_data:
        year = int(data["year"])
        target_dir = years_dir / str(year)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / "index.html"
        target.write_text(render_public_year_html(data, all_data, availability_contract), encoding="utf-8")
        copied_assets += _write_public_media(data, target_dir, source_root)
        written_pages += 1
    index_path = years_dir / "index.html"
    index_path.write_text(render_years_index_html(all_data, public_mode=True), encoding="utf-8")
    sitemap = dist_dir / "sitemap-years.xml"
    sitemap.write_text(render_sitemap([int(d["year"]) for d in all_data]), encoding="utf-8")
    return {
        "pages": written_pages,
        "index": str(index_path),
        "sitemap": str(sitemap),
        "dist": str(dist_dir),
        "mediaAssets": copied_assets,
    }


def build_public(public_root: Path, dist_dir: Path, availability_contract: dict | None = None,
                 native_stats: dict | None = None) -> dict:
    all_data = collect_public_data(public_root, native_stats=native_stats)
    return write_public_outputs(all_data, dist_dir, availability_contract, source_root=public_root)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 CTAmap 年度静态页与 sitemap-years.xml")
    parser.add_argument("--dist", help="输出目录（默认：本地模式为项目根 dist；--public-root 模式为公开根目录）")
    parser.add_argument("--catalog", help="目录 manifest SQLite（默认 local_paths.get_path('CTAMAP_CATALOG')）")
    parser.add_argument("--year-db", help="本地 R1 年库只读路径（默认由 CTAMAP_R1_GPKG_DIR 推导）")
    parser.add_argument("--r1-gpkg-dir", help="R1 年度 GPKG 目录（默认 local_paths.get_path('CTAMAP_R1_GPKG_DIR')）")
    parser.add_argument("--graded-dir", help="分级参考目录（默认 local_paths.get_path('CTAMAP_GRADED_DIR')）")
    parser.add_argument("--r2-dir", help="R2 修正版 GPKG 目录（默认 local_paths.get_path('CTAMAP_R2_GPKG_DIR')）")
    parser.add_argument(
        "--availability-contract",
        help="公开 map/files 可用范围合同 JSON；1949 页按实际合同呈现在线范围（缺省按不可用保守呈现，只导到动态 /atlas/ 与 /download/ 总页）",
    )
    parser.add_argument(
        "--public-root",
        help="云端公开根目录（含 packages/YYYY/catalog.json 与 downloads/index.json）；指定后仅用公开数据生成团队修订公开版年度页，默认输出到该目录（可用 --dist 覆盖）",
    )
    parser.add_argument("--native-stats-artifact", help="可选：已固定的逐年原生统计数据 artifact JSON 路径")
    parser.add_argument("--native-stats-artifact-sha256", help="可选：native stats artifact 原始 SHA-256 pin")
    parser.add_argument("--native-manifest-sha256", help="可选：sealed native root manifest 原始 SHA-256 pin")
    parser.add_argument("--native-root-index-sha256", help="可选：sealed native root index 原始 SHA-256 pin")
    parser.add_argument("--native-registry-sha256", help="可选：sealed native full-scope registry 原始 SHA-256 pin")
    args = parser.parse_args(argv)

    contract_arg = args.availability_contract or os.environ.get("CTAMAP_AVAILABILITY_CONTRACT")
    if not contract_arg:
        default_contract = SITE_ROOT / "runtime" / "public-availability-contract.json"
        if default_contract.is_file():
            contract_arg = str(default_contract)
    availability_contract = load_availability_contract(
        Path(contract_arg).expanduser().resolve() if contract_arg else None
    )

    if args.public_root:
        public_root = Path(args.public_root).expanduser().resolve()
        dist_dir = Path(args.dist).expanduser().resolve() if args.dist else public_root
        native_stats = load_native_stats_from_env(
            artifact=args.native_stats_artifact,
            artifact_sha256=args.native_stats_artifact_sha256,
            manifest_sha256=args.native_manifest_sha256,
            root_index_sha256=args.native_root_index_sha256,
            registry_sha256=args.native_registry_sha256,
        )
        result = build_public(public_root, dist_dir, availability_contract, native_stats=native_stats)
        print(
            f"已生成 {result['pages']} 个团队修订公开版年度页 → {Path(result['dist']) / 'years'}"
            f"；年度索引 → {result['index']}；sitemap → {result['sitemap']}"
        )
        return 0

    dist_dir = Path(args.dist).expanduser().resolve() if args.dist else (SITE_ROOT / "dist")
    catalog_path = get_config_path("CTAMAP_CATALOG", args.catalog)
    r1_gpkg_dir = get_config_path("CTAMAP_R1_GPKG_DIR", args.r1_gpkg_dir)
    graded_dir = get_config_path("CTAMAP_GRADED_DIR", args.graded_dir)
    r2_dir = get_config_path("CTAMAP_R2_GPKG_DIR", args.r2_dir)
    year_db_path = resolve_year_db_path(args.year_db, r1_gpkg_dir)

    result = build(
        dist_dir,
        availability_contract=availability_contract,
        catalog_path=catalog_path,
        year_db_path=year_db_path,
        r1_gpkg_dir=r1_gpkg_dir,
        graded_dir=graded_dir,
        r2_dir=r2_dir,
    )
    print(
        f"已生成 {result['pages']} 个年度页 → {Path(result['dist']) / 'years'}"
        f"；年度索引 → {result['index']}；sitemap → {result['sitemap']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
