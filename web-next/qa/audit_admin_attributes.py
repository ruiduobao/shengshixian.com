#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CTAmap 生效年度 GPKG 行政属性逐行审计（只读 SQLite，不取几何）。

审计范围
- 1949—2025 按年逐行主序列；2026 作为单列兼容序列（记录 ``series`` 字段）。
- 每年度解析“生效”GPKG：1995—1999 仅接受真正 R2 修正文件（T{year}_R2.gpkg）；
  2011—2026 仅接受当前 F ``island_overlay`` v1 清单 ``overlay/<year>.json``
  且 ``status=approved`` 的 NLD 修正版（本工具只核对清单 schema/year/version/status，
  不重算大文件哈希）；其余年份 R1。路径经 ``local_paths.get_path`` 获取，不写死在代码里。
- 默认严格：1995—1999 缺少真正 R2、或 2011—2026 缺少 approved NLD 时拒绝继续；
  只有显式研究诊断参数 ``--allow-r1-fallback`` 才允许回退 R1（带可机读来源记录），
  并在报告 notes/source_profile 中标明。
- 只读：SQLite 以 ``mode=ro&immutable=1`` 打开并设置 ``PRAGMA query_only=ON``，
  仅 SELECT 非 geom 属性列，不读取几何。
- 输出：逐条 year/level/fid 与原始值、证据/状态，以及覆盖/空缺汇总。
  输出目录由 ``--output-dir`` 或环境变量 ``CTAMAP_ATTRIBUTES_OUT`` 指定；
  目录必须不存在或为空，拒绝覆盖已有输出。

状态分类
- ``real_problem``           真实问题（高/中置信）
- ``historical_exception``   历史合法例外（含非统计/辅助载体、早年历史代码碰撞等）
- ``doubt``                  疑点（需结合历史资料人工核实，不套用现代规则直接判错）

本模块只依赖 Python 标准库。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

SITE = Path(__file__).resolve().parent.parent
if str(SITE) not in sys.path:
    sys.path.insert(0, str(SITE))

try:  # 允许在未安装配置的测试环境中导入本模块
    from local_paths import get_path  # noqa: E402
except Exception:  # pragma: no cover - 仅作导入保护
    get_path = None  # type: ignore

PROVINCE = "province"
PREFECTURE = "prefecture"
COUNTY = "county"
LEVELS = (PROVINCE, PREFECTURE, COUNTY)

MAIN_YEARS = tuple(range(1949, 2026))  # 1949-2025
COMPAT_YEARS = (2026,)
ALL_YEARS = MAIN_YEARS + COMPAT_YEARS

SERIES_MAIN = "1949-2025"
SERIES_COMPAT_2026 = "2026-compat"

REAL_PROBLEM = "real_problem"
HISTORICAL_EXCEPTION = "historical_exception"
DOUBT = "doubt"
STATUS_ZH = {
    REAL_PROBLEM: "真实问题",
    HISTORICAL_EXCEPTION: "历史合法例外",
    DOUBT: "疑点",
}

OUTPUT_FINDINGS_JSONL = "findings.jsonl"
OUTPUT_FINDINGS_CSV = "findings.csv"
OUTPUT_HIGH_CONFIDENCE_JSONL = "high_confidence_errors.jsonl"
OUTPUT_SUMMARY_JSON = "summary.json"
OUTPUT_COVERAGE_CSV = "coverage_by_year_level.csv"
OUTPUT_FILES = (
    OUTPUT_FINDINGS_JSONL,
    OUTPUT_FINDINGS_CSV,
    OUTPUT_HIGH_CONFIDENCE_JSONL,
    OUTPUT_SUMMARY_JSON,
    OUTPUT_COVERAGE_CSV,
)

# ---------------------------------------------------------------------------
# 证据/来源（仅公开文档名/事实，不含本机私有路径）

SRC_GB = "GB/T 2260《中华人民共和国行政区划代码》六位代码规则"
SRC_AUDIT = "独立全面审核报告（CTAmap 1949–2026）C-2/C-3/C-4/A-2/A-5"
SRC_AUDIT03 = "独立审核报告 audit_03_codes_and_history"
SRC_AUDIT04 = "独立审核报告 audit_04_attribute_anomalies"
SRC_R2README = "CTAmap 1995–1999 R2 修正 README（上级覆盖补丁/1995 县级文本修正）"
SRC_R1_README = "CTAmap 1949–2026 R1 README 与年度图层说明"
SRC_NLD = "CTAmap 内伶仃岛核验 corrected/T{year}_NLD.gpkg（overlay review=approved）"
SRC_TIMELINE = (
    "国务院行政区划沿革：1955-10-01 新疆维吾尔自治区成立；1965-09 西藏自治区成立；"
    "1958-03-05 广西僮族自治区成立、1965-10-12 改名广西壮族自治区；"
    "1988-04-13 设立海南省；1997-03-14 重庆设直辖市；"
    "1997-07-01 香港回归；1999-12-20 澳门回归"
)

# ---------------------------------------------------------------------------
# 文本与代码常量

CODE6_RE = re.compile(r"^\d{6}$")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
PLACEHOLDER_CODES = {"", "0", "000000", "None", "null", "nan"}

WHITESPACE_CHARS = set(
    "\t\n\r\f\v \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005"
    "\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
    "\u200b\u200c\u200d\ufeff"
)
GARBLED_MARKERS = (
    "\ufffd",  # replacement character
    "锟斤拷",
    "ï¿½",
    "Ã©",
    "â€™",
    "â€œ",
    "â€\x9d",
)
WEB_REMNANT_TOKENS = ("责任编辑", "E-mail推荐", "E-mail", "http://", "https://", "www.")

CARRIER_TYPES = {
    "不统计",
    "制图占位",
    "分配待核",
    "非行政聚合",
    "管理区（非建制）",
    "R2载体",
    "覆盖载体",
}
CARRIER_NAMES = {"不统计", "中朝共有", "外缘与归属待核覆盖"}
PLACEHOLDER_PARENT_NAMES = {"", "不统计", "0", "000000"}
GENERIC_DUPLICATE_NAMES = {
    "市辖区",
    "城区",
    "郊区",
    "矿区",
    "市区",
    "新城区",
    "第一区",
    "第二区",
    "第三区",
    "第四区",
    "第五区",
    "第六区",
    "第七区",
    "第八区",
    "第九区",
    "第十区",
    "第十一区",
    "第十二区",
    "第十三区",
    "县",
}

# 明显现代名串到旧年的高置信规则：(level, code, exact_name, min_year, explanation, source_ref)
MODERN_NAME_RULES = (
    (
        PROVINCE,
        "650000",
        "新疆维吾尔自治区",
        1956,
        "1955-10-01 新疆维吾尔自治区成立，T1955 及以前应为新疆省",
        SRC_TIMELINE + "；" + SRC_AUDIT,
    ),
    (
        PROVINCE,
        "540000",
        "西藏自治区",
        1966,
        "1965-09 西藏自治区成立，T1965 及以前应为西藏地方/自治区筹备委员会",
        SRC_TIMELINE + "；" + SRC_AUDIT,
    ),
    (
        PROVINCE,
        "450000",
        "广西壮族自治区",
        1966,
        "1965-10-12 改名广西壮族自治区，T1966 起",
        SRC_TIMELINE + "；" + SRC_AUDIT,
    ),
    (
        PROVINCE,
        "450000",
        "广西僮族自治区",
        1959,
        "1958-03-05 成立广西僮族自治区，T1959 起",
        SRC_TIMELINE + "；" + SRC_AUDIT,
    ),
    (
        PROVINCE,
        "460000",
        "海南省",
        1989,
        "1988-04-13 决定设立海南省；T1988 应为广东省海南行政区，T1989 起为海南省",
        SRC_TIMELINE + "；" + SRC_AUDIT,
    ),
    (
        PROVINCE,
        "500000",
        "重庆市",
        1998,
        "1997-03-14 批准设立重庆直辖市，T1998 起",
        SRC_TIMELINE + "；" + SRC_AUDIT,
    ),
    (
        PROVINCE,
        "810000",
        "香港特别行政区",
        1998,
        "1997-07-01 香港回归并设立特别行政区，T1998 起",
        SRC_TIMELINE + "；" + SRC_AUDIT,
    ),
    (
        PROVINCE,
        "820000",
        "澳门特别行政区",
        2000,
        "1999-12-20 澳门回归并设立特别行政区，T2000 起",
        SRC_TIMELINE + "；" + SRC_AUDIT,
    ),
)

# 现代行政类型串到旧年（置信度设为疑点，属性类型可能是编表口径差异）：
# (level, code, exact_type, min_year, explanation, source_ref)
TYPE_ANACHRONISM_RULES = (
    (
        PROVINCE,
        "810000",
        "特别行政区",
        1998,
        "1997-07-01 香港回归前不应使用“特别行政区”类型",
        SRC_TIMELINE + "；" + SRC_AUDIT,
    ),
    (
        PROVINCE,
        "820000",
        "特别行政区",
        2000,
        "1999-12-20 澳门回归前不应使用“特别行政区”类型",
        SRC_TIMELINE + "；" + SRC_AUDIT,
    ),
    (
        PROVINCE,
        "540000",
        "自治区",
        1966,
        "1965-09 西藏自治区成立前为西藏地方/自治区筹备委员会",
        SRC_TIMELINE + "；" + SRC_AUDIT,
    ),
    (
        PROVINCE,
        "450000",
        "自治区",
        1959,
        "1958-03-05 广西僮族自治区成立前为广西省",
        SRC_TIMELINE + "；" + SRC_AUDIT,
    ),
)

RAW_FIELDS = (
    "fid",
    "省",
    "地名",
    "省级码",
    "区划码",
    "地级码",
    "县级码",
    "省类型",
    "地级类",
    "县级类",
    "省级",
    "地级",
    "县级",
    "year",
    "rc_key",
    "pseudo_key",
    "is_carrier",
    "变动状态标记",
    "备注",
    "常用名",
    "曾用名",
    "FIRST_TYPE",
    "TYPE_1",
    "TYPE_2",
    "TYPE_3",
    "NAME_1",
    "NAME_2",
    "NAME_3",
    "ENG_NAME",
    "VAR_NAME",
)


# ---------------------------------------------------------------------------
# 基础工具


def _s(value) -> str:
    if value is None:
        return ""
    return str(value)


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def parse_years(spec: str):
    """解析 ``1949-2025,2026`` 形式的年份参数；空串返回 None。"""
    if not spec or not spec.strip():
        return None
    years = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            start, end = int(a), int(b)
            years.extend(range(start, end + 1))
        else:
            years.append(int(part))
    ordered = []
    seen = set()
    for y in sorted(years):
        if y not in seen:
            seen.add(y)
            ordered.append(y)
    return ordered


def lower_priority():
    """尽力降低当前进程优先级（单线程低优先运行）。失败时静默忽略。"""
    try:
        if hasattr(os, "nice"):
            os.nice(10)
    except Exception:
        pass
    if os.name == "nt":
        try:
            import ctypes

            BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetCurrentProcess()
            kernel32.SetPriorityClass(handle, BELOW_NORMAL_PRIORITY_CLASS)
        except Exception:
            pass


def is_6digit(code: str) -> bool:
    return bool(isinstance(code, str) and CODE6_RE.match(code))


def is_placeholder_code(code: str) -> bool:
    return _s(code) in PLACEHOLDER_CODES


def has_whitespace(text: str) -> bool:
    for ch in _s(text):
        if ch in WHITESPACE_CHARS or ch.isspace():
            return True
    return False


def has_control_chars(text: str) -> bool:
    for ch in _s(text):
        cp = ord(ch)
        if cp < 32 and ch not in "\t\n\r\f\v":
            return True
        if 0x7F <= cp <= 0x9F:
            return True
    return False


def has_garbled_text(text: str) -> bool:
    text = _s(text)
    if not text:
        return False
    if has_control_chars(text):
        return True
    if any(marker in text for marker in GARBLED_MARKERS):
        return True
    for ch in text:
        cp = ord(ch)
        if 0xD800 <= cp <= 0xDFFF:
            return True
    return False


def has_web_remnant(text: str) -> bool:
    text = _s(text)
    if not text:
        return False
    if "责任编辑" in text or "E-mail推荐" in text or "E-mail" in text:
        return True
    if "http://" in text or "https://" in text or "www." in text:
        return True
    return text.count("---") >= 2


# ---------------------------------------------------------------------------
# SQLite 只读访问


class ReadOnlyError(RuntimeError):
    pass


class SourceProfileError(RuntimeError):
    """2011-2026 official-source profile requires an approved F NLD overlay."""


def open_ro(path: Path) -> sqlite3.Connection:
    """以只读、不可变方式打开 SQLite；存在 -wal 时拒绝不安全快照。"""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(str(path))
    wal = Path(str(path) + "-wal")
    if wal.exists():
        raise ReadOnlyError(f"WAL exists and cannot be safely read-only snapshotted: {path.name}")
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        con.execute("PRAGMA query_only=ON")
    except sqlite3.DatabaseError as exc:  # pragma: no cover
        con.close()
        raise ReadOnlyError(str(exc)) from exc
    return con


def list_tables(con: sqlite3.Connection):
    rows = con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    return {r[0] for r in rows}


def table_columns(con: sqlite3.Connection, table: str):
    return [r[1] for r in con.execute(f"PRAGMA table_info({_quote_ident(table)})")]


def fetch_attribute_rows(con: sqlite3.Connection, table: str):
    """读取表内非 geom 列（全量），返回 (columns, rows)。"""
    cols = table_columns(con, table)
    attr_cols = [c for c in cols if c.lower() != "geom"]
    if not attr_cols:
        return [], []
    sql = "SELECT " + ",".join(_quote_ident(c) for c in attr_cols) + f" FROM {_quote_ident(table)}"
    rows = [dict(zip(attr_cols, row)) for row in con.execute(sql)]
    return attr_cols, rows


# ---------------------------------------------------------------------------
# 生效数据源解析


def _overlay_status(overlay_dir: Path | None, year: int, source_version: str):
    """核对当前 F overlay v1 清单元数据；返回 status 或错误原因。"""
    if overlay_dir is None:
        return "missing_overlay_dir"
    manifest_path = Path(overlay_dir) / f"{year}.json"
    if not manifest_path.is_file():
        return "missing_manifest"
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return "unreadable_manifest"
    if not isinstance(data, dict):
        return "invalid_manifest"
    if data.get("schema") != 1:
        return f"invalid_schema:{data.get('schema')!r}"
    if data.get("year") != year:
        return f"year_mismatch:{data.get('year')!r}"
    if data.get("version") != source_version:
        return f"version_mismatch:{data.get('version')!r}"
    status = data.get("status")
    return status if isinstance(status, str) else "invalid_manifest"


def effective_source(year: int, r1_dir: Path, r2_dir: Path | None, island_dir: Path | None):
    """返回该年度生效数据源描述 dict(kind, path, file_name, review_status, notes)。

    优先级：
    - 1995—1999：仅真正 R2 修正版（T{year}_R2.gpkg）；缺失时记录 notes，默认由
      collect_audit 阻断，研究诊断显式 allow_r1_fallback 才回退 R1；
    - 2011—2026：仅当前 F overlay v1 清单 ``overlay/<year>.json`` 的
      ``status=approved`` 且 year/version 匹配时采用 NLD（corrected/
      T{year}_NLD.gpkg）；否则回退 R1 并记录 notes（由 collect_audit 默认阻断）；
    - 其余年份：R1（T{year}.gpkg）。
    """
    r1_dir = Path(r1_dir)
    notes = []
    if 1995 <= year <= 1999:
        if r2_dir is None:
            notes.append("未配置 CTAMAP_R2_GPKG_DIR；1995-1999 无真正 R2 文件")
        else:
            p = Path(r2_dir) / f"T{year}_R2.gpkg"
            if p.is_file():
                return {
                    "kind": "R2",
                    "path": p,
                    "file_name": p.name,
                    "review_status": None,
                    "notes": notes,
                }
            notes.append("R2文件缺失，不能作为正式来源")
    if 2011 <= year <= 2026:
        if island_dir is None:
            notes.append("未配置 CTAMAP_ISLAND_DIR；2011-2026 无 approved NLD 清单")
        else:
            # CTAMAP_ISLAND_DIR 指向 overlay 目录；修正版 GPKG 位于其父目录的 corrected/ 下。
            overlay_dir = Path(island_dir)
            p = overlay_dir.parent / "corrected" / f"T{year}_NLD.gpkg"
            status = _overlay_status(overlay_dir, year, "R1")
            if p.exists() and status == "approved":
                return {
                    "kind": "NLD",
                    "path": p,
                    "file_name": p.name,
                    "review_status": status,
                    "notes": notes,
                }
            if not p.exists():
                notes.append("NLD修正文件缺失，不能作为正式来源")
            elif status != "approved":
                notes.append(f"NLD overlay 清单不可用({status})，不能作为正式来源")
            else:
                notes.append("NLD 源文件缺失")
    p = r1_dir / f"T{year}.gpkg"
    return {
        "kind": "R1",
        "path": p,
        "file_name": p.name,
        "review_status": None,
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# 列解析与行预处理


def resolve_columns(level: str, cols):
    """按年代/层级（schema 有 G1..G5 多代）解析规范字段列名。"""
    s = set(cols)
    cm = {
        "name_col": None,
        "code_col": None,
        "type_col": None,
        "parent_code_col": None,
        "parent_name_col": None,
        "prov_code_col": None,
        "prov_name_col": None,
    }
    if level == PROVINCE:
        cm["name_col"] = "省" if "省" in s else ("地名" if "地名" in s else None)
        cm["code_col"] = "省级码" if "省级码" in s else ("区划码" if "区划码" in s else None)
        cm["type_col"] = "省类型" if "省类型" in s else None
    elif level == PREFECTURE:
        cm["name_col"] = "地名" if "地名" in s else ("省" if "省" in s else None)
        cm["code_col"] = "区划码" if "区划码" in s else ("地级码" if "地级码" in s else None)
        cm["type_col"] = "地级类" if "地级类" in s else None
        cm["parent_code_col"] = "省级码" if "省级码" in s else None
        cm["parent_name_col"] = "省级" if "省级" in s else None
        cm["prov_code_col"] = cm["parent_code_col"]
        cm["prov_name_col"] = cm["parent_name_col"]
    else:  # COUNTY
        cm["name_col"] = "地名" if "地名" in s else None
        cm["code_col"] = "区划码" if "区划码" in s else ("县级码" if "县级码" in s else None)
        cm["type_col"] = "县级类" if "县级类" in s else None
        cm["parent_code_col"] = "地级码" if "地级码" in s else None
        cm["parent_name_col"] = "地级" if "地级" in s else None
        cm["prov_code_col"] = "省级码" if "省级码" in s else None
        cm["prov_name_col"] = "省级" if "省级" in s else None
    return cm


def detect_carrier(row, cm):
    """识别非统计/辅助载体。返回 (is_carrier, reasons)。"""
    reasons = []
    if "is_carrier" in row and _s(row.get("is_carrier")) not in ("", "0", "None", "False", "false"):
        reasons.append("is_carrier=" + _s(row.get("is_carrier")))
    status = _s(row.get("变动状态标记"))
    if "CARRIER" in status:
        reasons.append("变动状态标记=" + status)
    for tcol in ("省类型", "地级类", "县级类"):
        if tcol in row and row.get(tcol) is not None:
            value = _s(row.get(tcol))
            if value in CARRIER_TYPES or "载体" in value:
                reasons.append(f"{tcol}={value}")
    name_col = cm.get("name_col")
    name = _s(row.get(name_col)) if name_col and name_col in row else ""
    if name in CARRIER_NAMES or "覆盖载体" in name or "外缘与归属待核" in name:
        reasons.append("name=" + name)
    rc = _s(row.get("rc_key"))
    if rc.startswith(("NA:", "AREA:", "R2:")) or rc.startswith("province:unassigned"):
        reasons.append("rc_key=" + rc[:80])
    pseudo = _s(row.get("pseudo_key"))
    if pseudo.startswith(("NA:", "AREA:", "R2:")) or "pseudo" in pseudo.lower():
        reasons.append("pseudo_key=" + pseudo[:80])
    remark = _s(row.get("备注"))
    for token in ("不新增边界", "由县级面合并", "非官方边界", "pseudo-key", "pseudo_key", "覆盖载体"):
        if token in remark:
            reasons.append("备注:" + token)
            break
    return bool(reasons), reasons


def prepare_level(level: str, cols, rows):
    cm = resolve_columns(level, cols)
    prepared = []
    for row in rows:
        name = _s(row.get(cm["name_col"])) if cm["name_col"] and cm["name_col"] in row else ""
        code = _s(row.get(cm["code_col"])) if cm["code_col"] and cm["code_col"] in row else ""
        type_value = _s(row.get(cm["type_col"])) if cm["type_col"] and cm["type_col"] in row else ""
        parent_code = (
            _s(row.get(cm["parent_code_col"]))
            if cm["parent_code_col"] and cm["parent_code_col"] in row
            else ""
        )
        parent_name = (
            _s(row.get(cm["parent_name_col"]))
            if cm["parent_name_col"] and cm["parent_name_col"] in row
            else ""
        )
        prov_code = (
            _s(row.get(cm["prov_code_col"]))
            if cm["prov_code_col"] and cm["prov_code_col"] in row
            else ""
        )
        prov_name = (
            _s(row.get(cm["prov_name_col"]))
            if cm["prov_name_col"] and cm["prov_name_col"] in row
            else ""
        )
        carrier, reasons = detect_carrier(row, cm)
        prepared.append(
            {
                "level": level,
                "row": row,
                "fid": row.get("fid"),
                "name": name,
                "code": code,
                "type": type_value,
                "parent_code": parent_code,
                "parent_name": parent_name,
                "prov_code": prov_code,
                "prov_name": prov_name,
                "carrier": carrier,
                "carrier_reasons": reasons,
                "cm": cm,
            }
        )
    return prepared, cm


def raw_snapshot(row):
    return {k: row[k] for k in RAW_FIELDS if k in row}


# ---------------------------------------------------------------------------
# 审计逻辑


def _finding(year, series, level, fid, check, status, confidence, evidence, source, source_ref, raw=None, extra=None):
    item = {
        "year": year,
        "series": series,
        "level": level,
        "fid": fid,
        "check": check,
        "status": status,
        "status_zh": STATUS_ZH[status],
        "confidence": confidence,
        "source": source,
        "raw": raw if raw is not None else {},
        "evidence": evidence,
        "source_ref": source_ref,
    }
    if extra:
        item.update(extra)
    return item


def _era(year: int) -> str:
    if year < 1980:
        return "early"
    if year < 2000:
        return "reform"
    return "modern"


def audit_year(year: int, source_kind: str, level_data: dict):
    """审计单个年度。``level_data``: level -> {'cols': [...], 'rows': [...]}。"""
    series = SERIES_COMPAT_2026 if year == 2026 else SERIES_MAIN
    findings = []
    stats = {
        "rows": {},
        "carriers": {},
        "missing": {},
        "by_check": Counter(),
        "by_status": Counter(),
    }

    prepared = {}
    columns = {}
    for level, data in level_data.items():
        recs, cm = prepare_level(level, data["cols"], data["rows"])
        prepared[level] = recs
        columns[level] = cm
        stats["rows"][level] = len(recs)
        stats["carriers"][level] = sum(1 for r in recs if r["carrier"])
        stats["missing"][level] = {
            "name": sum(1 for r in recs if not r["name"]),
            "code": sum(1 for r in recs if not r["code"]),
            "type": sum(1 for r in recs if columns[level]["type_col"] and not r["type"]),
            "parent_code": sum(
                1
                for r in recs
                if columns[level]["parent_code_col"] and not r["parent_code"]
            ),
            "parent_name": sum(1 for r in recs if columns[level]["parent_name_col"] and not r["parent_name"]),
        }

    def emit(rec, check, status, confidence, evidence, source_ref, extra=None):
        f = _finding(
            year,
            series,
            rec["level"],
            rec["fid"],
            check,
            status,
            confidence,
            evidence,
            source_kind,
            source_ref,
            raw=raw_snapshot(rec["row"]),
            extra=extra,
        )
        findings.append(f)
        stats["by_check"][check] += 1
        stats["by_status"][status] += 1

    # ---- 0. fid 唯一性 / year 列一致性 -----------------------------------
    for level in LEVELS:
        recs = prepared.get(level)
        if not recs:
            continue
        seen_fid = {}
        for rec in recs:
            fid = rec["fid"]
            if fid in seen_fid:
                emit(rec, "duplicate_fid", REAL_PROBLEM, "high",
                     f"同一图层内 fid={fid!r} 重复出现", SRC_GB)
            else:
                seen_fid[fid] = rec
        has_year = "year" in (recs[0]["row"].keys() if recs else [])
        if has_year:
            for rec in recs:
                yv = _s(rec["row"].get("year"))
                if yv and yv != str(year):
                    emit(rec, "year_column_mismatch", REAL_PROBLEM, "high",
                         f"year 列={yv!r} 与图层年度 {year} 不一致", SRC_GB)

    # ---- 1. 代码格式 / 空白 / 乱码 / 网页残片 / 缺失 ---------------------
    for level in LEVELS:
        recs = prepared.get(level)
        if not recs:
            continue
        cm = columns[level]
        for rec in recs:
            row = rec["row"]
            name = rec["name"]
            code = rec["code"]
            # 名称缺失
            if not name.strip():
                if rec["carrier"]:
                    emit(rec, "name_missing", DOUBT, "medium",
                         "载体行名称为空，需确认载体命名口径", SRC_R2README if source_kind != "R1" else SRC_R1_README)
                else:
                    emit(rec, "name_missing", REAL_PROBLEM, "high",
                         "非载体要素名称为空/缺失", SRC_GB)
            # 代码缺失 / 占位 / 格式
            ledger_status = _s(row.get("名录状态"))
            unresolved_marker = (
                "unresolved" in ledger_status.lower()
                or "待核" in ledger_status
                or "unresolved" in _s(row.get("early_note")).lower()
            )
            if code == "":
                if rec["carrier"]:
                    pass  # 载体占位码为空属结构设计
                elif unresolved_marker:
                    emit(
                        rec,
                        "code_missing",
                        DOUBT,
                        "medium",
                        f"非载体要素区划码为空，但 名录状态={ledger_status!r} 明示代码未定/待核；"
                        "按疑点处理，不列为高置信真实错例",
                        SRC_R1_README + "（年度沿革复核说明）",
                    )
                else:
                    emit(rec, "code_missing", REAL_PROBLEM, "high",
                         "非载体要素区划码为空/缺失", SRC_GB)
            elif is_placeholder_code(code):
                if not rec["carrier"]:
                    if unresolved_marker:
                        emit(
                            rec,
                            "code_placeholder_non_carrier",
                            DOUBT,
                            "medium",
                            f"非载体要素使用占位码 {code!r}，名录状态={ledger_status!r} 明示代码未定/待核",
                            SRC_R1_README + "（年度沿革复核说明）",
                        )
                    else:
                        emit(rec, "code_placeholder_non_carrier", REAL_PROBLEM, "high",
                             f"非载体要素使用了占位码 {code!r}", SRC_GB)
            elif not is_6digit(code):
                emit(rec, "code_format_malformed", REAL_PROBLEM, "high",
                     f"区划码 {code!r} 不符合六位数字格式", SRC_GB)
            # 名称/代码空白
            for label, value, col in (
                ("name", name, cm.get("name_col")),
                ("code", code, cm.get("code_col")),
                ("parent_name", rec["parent_name"], cm.get("parent_name_col")),
                ("prov_name", rec["prov_name"], cm.get("prov_name_col")),
            ):
                if value and has_whitespace(value):
                    emit(rec, "text_whitespace", REAL_PROBLEM, "high" if label in ("name", "code") else "medium",
                         f"字段 {col} 原始值 {value!r} 含空白/不可见字符", SRC_AUDIT04)
            # 乱码
            for label, value, col in (
                ("name", name, cm.get("name_col")),
                ("parent_name", rec["parent_name"], cm.get("parent_name_col")),
                ("prov_name", rec["prov_name"], cm.get("prov_name_col")),
            ):
                if value and has_garbled_text(value):
                    emit(rec, "text_garbled", REAL_PROBLEM, "high",
                         f"字段 {col} 原始值 {value!r} 含乱码/控制字符", SRC_AUDIT04)
            # 网页残片（备注/名称）
            for label, value, col in (
                ("name", name, cm.get("name_col")),
                ("备注", _s(row.get("备注")), "备注"),
            ):
                if value and has_web_remnant(value):
                    emit(rec, "text_web_remnant", REAL_PROBLEM, "high",
                         f"字段 {col} 含网页模板残片（责任编辑/E-mail推荐/--- 等），疑似抓取残留",
                         SRC_R2README + "；" + SRC_AUDIT04)
            # 类型占位
            tcol = cm.get("type_col")
            if tcol and rec["type"] in ("0",) and not rec["carrier"]:
                emit(rec, "type_placeholder", REAL_PROBLEM, "high",
                     f"{tcol} 原始值为占位符 '0'", SRC_AUDIT + "（A-5）")
            # 英文类型字段含中文
            for ecol in ("FIRST_TYPE", "TYPE_1", "TYPE_2", "TYPE_3"):
                if ecol in row and row.get(ecol) is not None:
                    ev = _s(row.get(ecol))
                    if ev and CJK_RE.search(ev):
                        if rec["carrier"]:
                            emit(rec, "english_type_cjk", DOUBT, "medium",
                                 f"{ecol}={ev!r} 为中文；载体行英文受控词表未标准化",
                                 SRC_R2README if source_kind != "R1" else SRC_AUDIT + "（A-2）",
                                 extra={"field": ecol})
                        else:
                            emit(rec, "english_type_cjk", REAL_PROBLEM, "high",
                                 f"{ecol}={ev!r} 为中文，未映射为标准英文受控词表",
                                 SRC_AUDIT + "（A-2）", extra={"field": ecol})

    # ---- 2. 非统计/辅助载体识别 ------------------------------------------
    for level in LEVELS:
        for rec in prepared.get(level, []):
            if rec["carrier"]:
                emit(rec, "non_stat_carrier", HISTORICAL_EXCEPTION, "high",
                     "命中非统计/辅助载体标记：" + "; ".join(rec["carrier_reasons"][:4]) +
                     "；按项目设计为合法结构载体（非真实行政单元），不作真实错例",
                     SRC_R2README if source_kind != "R1" else SRC_R1_README)

    # ---- 3. 重复身份 / 异名同码 ------------------------------------------
    for level in LEVELS:
        recs = prepared.get(level, [])
        groups = defaultdict(list)
        for rec in recs:
            code = rec["code"]
            if is_6digit(code) and code != "000000":
                groups[code].append(rec)
        for code, members in groups.items():
            if len(members) < 2:
                continue
            names = sorted({m["name"] for m in members})
            kind = "异名同码" if len(names) > 1 else "同名同码"
            group_desc = {
                "group_code": code,
                "group_names": names,
                "group_fids": [m["fid"] for m in members],
                "kind": kind,
            }
            if year <= 1979:
                status, conf = HISTORICAL_EXCEPTION, "medium"
                evidence = (
                    f"{level} 层代码 {code} 在同一图层出现 {len(members)} 次（{kind}：{names}）；"
                    "1949–1979 历史代码体系存在代码复用/碰撞（参考独立审核报告 audit_03，"
                    "19 个年份地级层重复），不以现代唯一码规则直接判错，列为历史遗留例外"
                )
                sref = SRC_AUDIT03 + "；" + SRC_AUDIT + "（C-3）"
            else:
                status, conf = REAL_PROBLEM, "high"
                evidence = (
                    f"{level} 层代码 {code} 在同一图层重复出现 {len(members)} 次"
                    f"（{kind}：{names}，fid={[m['fid'] for m in members]}）；"
                    "同一生效年度内区划码应唯一标识一个行政单元"
                )
                sref = SRC_GB + "；" + SRC_AUDIT + "（C-3）"
            for m in members:
                emit(m, "duplicate_code", status, conf, evidence, sref, extra=group_desc)

    # ---- 4. 同名异码（同一父级） ----------------------------------------
    for level in (PREFECTURE, COUNTY):
        recs = prepared.get(level, [])
        groups = defaultdict(set)
        for rec in recs:
            if rec["carrier"]:
                continue
            if not rec["name"] or rec["name"] in GENERIC_DUPLICATE_NAMES:
                continue
            if not is_6digit(rec["code"]):
                continue
            if not rec["parent_code"] or is_placeholder_code(rec["parent_code"]):
                continue
            groups[(rec["name"], rec["parent_code"])].add(rec["code"])
        for (name, parent), codes in groups.items():
            if len(codes) < 2:
                continue
            if year < 1990:
                status, conf = HISTORICAL_EXCEPTION, "medium"
                evidence = (
                    f"同名 {name!r} 在同一父级 {parent} 下出现多个代码 {sorted(codes)}；"
                    "1950 年代可见地级市与其省直辖载体双码等历史表达，列为历史合法例外/需核"
                )
                sref = SRC_AUDIT03 + "；" + SRC_AUDIT
            else:
                status, conf = DOUBT, "medium"
                evidence = (
                    f"同名 {name!r} 在同一父级 {parent} 下出现多个代码 {sorted(codes)}，"
                    "需人工核实是否双码载体或代码错误"
                )
                sref = SRC_AUDIT03
            for rec in recs:
                if (
                    rec["name"] == name
                    and rec["parent_code"] == parent
                    and rec["code"] in codes
                    and not rec["carrier"]
                ):
                    emit(
                        rec,
                        "same_name_same_parent_diff_code",
                        status,
                        conf,
                        evidence,
                        sref,
                        extra={"group_names": [name], "group_codes": sorted(codes), "parent_code": parent},
                    )

    # ---- 5. 完全相同身份重复行 -------------------------------------------
    for level in LEVELS:
        recs = prepared.get(level, [])
        groups = defaultdict(list)
        for rec in recs:
            if rec["carrier"]:
                continue
            if not rec["name"] or not is_6digit(rec["code"]):
                continue
            groups[(rec["name"], rec["code"], rec["parent_code"])].append(rec)
        for key, members in groups.items():
            if len(members) < 2:
                continue
            for m in members:
                emit(
                    m,
                    "duplicate_row_identity",
                    REAL_PROBLEM,
                    "high",
                    f"相同 (名称, 代码, 父码) 身份 {key!r} 在同一图层重复 {len(members)} 行",
                    SRC_GB,
                    extra={"group_fids": [x["fid"] for x in members]},
                )

    # ---- 6. 父级代码/名称一致性与前缀 -----------------------------------
    prov_map = {}
    for rec in prepared.get(PROVINCE, []):
        if is_6digit(rec["code"]) and rec["code"] != "000000":
            prov_map.setdefault(rec["code"], rec)
    pref_map = {}
    for rec in prepared.get(PREFECTURE, []):
        if is_6digit(rec["code"]) and rec["code"] != "000000":
            pref_map.setdefault(rec["code"], rec)

    def classify_parent_missing(rec, parent_code, parent_scope):
        era = _era(year)
        if era == "early":
            return (
                DOUBT,
                "medium",
                f"{parent_scope}父码 {parent_code} 不在对应父级图层中；1949–1979 早年存在虚拟/历史父码"
                "（参考 audit_03 county_pref_orphan_codes），不套用现代闭合规则直接判错，列为疑点",
                SRC_AUDIT03,
            )
        if era == "reform":
            if parent_scope == "province" or parent_code == rec.get("prov_code"):
                return (
                    HISTORICAL_EXCEPTION,
                    "high",
                    f"{parent_scope}父码 {parent_code} 未在父级图层单独列面（直辖市/省直辖县级单位直接上挂省级），"
                    "属历史结构表达",
                    SRC_AUDIT + "（C-4）",
                )
            if "直辖" in rec["parent_name"] or "直辖" in rec["name"]:
                return (
                    HISTORICAL_EXCEPTION,
                    "high",
                    f"{parent_scope}父码 {parent_code} 未在父级图层单独列面（省直辖/代管历史表达）",
                    SRC_AUDIT + "（C-4）",
                )
            return (
                DOUBT,
                "medium",
                f"{parent_scope}父码 {parent_code} 不在对应父级图层中，需核实历史父级结构",
                SRC_AUDIT03,
            )
        return (
            REAL_PROBLEM,
            "high",
            f"{parent_scope}父码 {parent_code} 不在对应父级图层中；2000 年后上下级代码应闭合",
            SRC_GB,
        )

    def check_parent_link(rec, parent_map, parent_code, parent_name, parent_scope, check_missing, check_name, check_prefix, prefix_len):
        if not parent_code or is_placeholder_code(parent_code):
            # 占位父码下若给出真实父名，检查矛盾
            if parent_name and parent_name not in PLACEHOLDER_PARENT_NAMES:
                if (
                    parent_name != rec["name"]
                    and "直辖" not in parent_name
                    and "载体" not in parent_name
                ):
                    emit(
                        rec,
                        "parent_name_placeholder_conflict",
                        DOUBT,
                        "medium",
                        f"父码为占位 {parent_code!r}，但父名为真实名称 {parent_name!r}，"
                        "与占位父码不一致（载体系或与父级未定代码相关，需人工核对）",
                        SRC_R2README if source_kind != "R1" else SRC_R1_README,
                    )
            return
        parent = parent_map.get(parent_code)
        if parent is None:
            if rec["carrier"]:
                return
            status, conf, evidence, sref = classify_parent_missing(rec, parent_code, parent_scope)
            emit(rec, check_missing, status, conf, evidence, sref,
                 extra={"parent_code": parent_code, "parent_name": parent_name})
            return
        # 父级名称一致性
        if not parent_name:
            status = REAL_PROBLEM if _era(year) == "modern" else DOUBT
            emit(
                rec,
                "parent_name_missing",
                status,
                "high" if status == REAL_PROBLEM else "medium",
                f"{parent_scope}父码 {parent_code} 存在，但父名字段为空",
                SRC_GB,
                extra={"parent_code": parent_code, "expected_parent_name": parent["name"]},
            )
        elif parent_name != parent["name"]:
            if parent["carrier"]:
                status, conf, evidence, sref = (
                    HISTORICAL_EXCEPTION,
                    "high",
                    f"{parent_scope}父码 {parent_code} 对应载体行名称 {parent['name']!r}，"
                    f"子行父名 {parent_name!r} 不同，属载体命名约定",
                    SRC_R2README if source_kind != "R1" else SRC_R1_README,
                )
            elif _era(year) == "modern":
                status, conf, evidence, sref = (
                    REAL_PROBLEM,
                    "high",
                    f"{parent_scope}父码 {parent_code} 在父级图层名称为 {parent['name']!r}，"
                    f"子行父名为 {parent_name!r}，不一致",
                    SRC_GB,
                )
            else:
                status, conf, evidence, sref = (
                    DOUBT,
                    "medium",
                    f"{parent_scope}父码 {parent_code} 对应名称 {parent['name']!r} 与子行父名 {parent_name!r} "
                    "不一致（早年存在“省直辖/代管”等描述性父名），需人工核实",
                    SRC_AUDIT03,
                )
            emit(rec, check_name, status, conf, evidence, sref,
                 extra={"parent_code": parent_code, "child_parent_name": parent_name, "parent_layer_name": parent["name"]})
        # 前缀一致性
        code = rec["code"]
        if is_6digit(code) and is_6digit(parent_code):
            if code[:prefix_len] != parent_code[:prefix_len]:
                era = _era(year)
                if era == "early":
                    status, conf = HISTORICAL_EXCEPTION, "medium"
                    evidence = (
                        f"代码 {code} 与{parent_scope}父码 {parent_code} 前缀不一致；"
                        "1949–1979 存在历史不规则码段，属早年历史代码体系，不按现代码构成规则判错"
                    )
                    sref = SRC_AUDIT03
                elif era == "reform":
                    status, conf = DOUBT, "medium"
                    evidence = (
                        f"代码 {code} 与{parent_scope}父码 {parent_code} 前缀不一致；"
                        "1980–1999 存在省直辖/代管载体等历史口径，需核实"
                    )
                    sref = SRC_AUDIT03 + "；" + SRC_AUDIT + "（C-4）"
                else:
                    status, conf = REAL_PROBLEM, "high"
                    evidence = (
                        f"代码 {code} 与{parent_scope}父码 {parent_code} 前缀不一致；"
                        "2000 年后区划码层级前缀应与父级一致"
                    )
                    sref = SRC_GB
                emit(
                    rec,
                    check_prefix,
                    status,
                    conf,
                    evidence,
                    sref,
                    extra={"code": code, "parent_code": parent_code, "prefix_len": prefix_len},
                )

    for rec in prepared.get(PREFECTURE, []):
        check_parent_link(
            rec,
            prov_map,
            rec["parent_code"],
            rec["parent_name"],
            "province",
            "parent_code_missing",
            "parent_name_mismatch",
            "parent_prefix_mismatch",
            2,
        )
    for rec in prepared.get(COUNTY, []):
        # 省父级
        check_parent_link(
            rec,
            prov_map,
            rec["prov_code"],
            rec["prov_name"],
            "province",
            "parent_code_missing",
            "parent_name_mismatch",
            "parent_prefix_mismatch",
            2,
        )
        # 地级父级
        check_parent_link(
            rec,
            pref_map,
            rec["parent_code"],
            rec["parent_name"],
            "prefecture",
            "parent_code_missing",
            "parent_name_mismatch",
            "parent_prefix_mismatch",
            4,
        )

    # ---- 7. 明显现代名串到旧年 / 类型时代错置 ---------------------------
    for level in (PROVINCE,):
        for rec in prepared.get(level, []):
            for rule_level, rule_code, rule_name, min_year, explanation, sref in MODERN_NAME_RULES:
                if rule_level != level:
                    continue
                if year < min_year and rec["code"] == rule_code and rec["name"] == rule_name:
                    emit(
                        rec,
                        "modern_name_leak",
                        REAL_PROBLEM,
                        "high",
                        f"名称 {rec['name']!r} 在 T{year} 出现，{explanation}",
                        sref,
                        extra={"code": rec["code"], "min_year": min_year},
                    )
            tcol = columns[level].get("type_col")
            if tcol:
                for rule_level, rule_code, rule_type, min_year, explanation, sref in TYPE_ANACHRONISM_RULES:
                    if year < min_year and rec["code"] == rule_code and rec["type"] == rule_type:
                        emit(
                            rec,
                            "type_anachronism",
                            DOUBT,
                            "medium",
                            f"{tcol}={rec['type']!r} 在 T{year} 出现；{explanation}",
                            sref,
                            extra={"code": rec["code"], "min_year": min_year},
                        )

    return findings, stats


# ---------------------------------------------------------------------------
# 整体运行、覆盖/空缺与输出


def collect_audit(years, r1_dir, r2_dir, island_dir, allow_r1_fallback: bool = False):
    """扫描指定年份，返回 (findings, summary)。不写任何文件。

    默认拒绝 1995-1999 缺少真正 R2、以及 2011-2026 缺少 approved NLD 的源；
    研究诊断可显式传入 ``allow_r1_fallback=True``，届时的回退会保留在
    notes 与 source_profile 中。
    """
    findings = []
    source_rows = []
    gaps = []
    null_counts = []
    year_summaries = {}
    files_scanned = 0
    files_expected = len(years)

    for year in years:
        src = effective_source(year, r1_dir, r2_dir, island_dir)
        gap_notes = list(src.get("notes") or [])
        if 1995 <= year <= 1999 and src["kind"] != "R2" and not allow_r1_fallback:
            detail = "；".join(gap_notes) or "无真正 R2 文件"
            raise SourceProfileError(
                f"{year} 年属于 1995-1999 R2 范围，未解析到真正 R2 "
                f"({detail})；如仅做研究诊断，请显式使用 --allow-r1-fallback"
            )
        if 2011 <= year <= 2026 and src["kind"] != "NLD" and not allow_r1_fallback:
            detail = "；".join(gap_notes) or "无 approved NLD overlay"
            raise SourceProfileError(
                f"{year} 年属于 2011-2026 正式来源范围，未解析到 approved NLD "
                f"({detail})；如仅做研究诊断，请显式使用 --allow-r1-fallback"
            )
        if not Path(src["path"]).is_file():
            gaps.append({
                "year": year,
                "kind": "missing_file",
                "source": src["kind"],
                "file": src["file_name"],
                "detail": "生效年度文件不存在",
            })
            year_summaries[str(year)] = {
                "series": SERIES_COMPAT_2026 if year == 2026 else SERIES_MAIN,
                "source": src["kind"],
                "file": src["file_name"],
                "scanned": False,
                "notes": gap_notes,
            }
            continue
        files_scanned += 1
        try:
            con = open_ro(src["path"])
        except Exception as exc:
            gaps.append({
                "year": year,
                "kind": "open_failed",
                "source": src["kind"],
                "file": src["file_name"],
                "detail": f"{type(exc).__name__}: {exc}",
            })
            year_summaries[str(year)] = {
                "series": SERIES_COMPAT_2026 if year == 2026 else SERIES_MAIN,
                "source": src["kind"],
                "file": src["file_name"],
                "scanned": False,
                "notes": gap_notes,
            }
            continue

        level_data = {}
        try:
            tables = list_tables(con)
            for level in LEVELS:
                table = f"T{year}_{level}"
                if table not in tables:
                    gaps.append({
                        "year": year,
                        "level": level,
                        "kind": "missing_table",
                        "source": src["kind"],
                        "file": src["file_name"],
                        "detail": f"缺少年度表 {table}",
                    })
                    continue
                try:
                    cols, rows = fetch_attribute_rows(con, table)
                except Exception as exc:
                    gaps.append({
                        "year": year,
                        "level": level,
                        "kind": "read_failed",
                        "source": src["kind"],
                        "file": src["file_name"],
                        "detail": f"{type(exc).__name__}: {exc}",
                    })
                    continue
                level_data[level] = {"cols": cols, "rows": rows}
                cm = resolve_columns(level, cols)
                # 覆盖/空缺：检查列覆盖
                needed = []
                if cm["name_col"] is None:
                    needed.append("name_column")
                if cm["code_col"] is None:
                    needed.append("code_column")
                if level == PROVINCE:
                    if cm["type_col"] is None:
                        needed.append("type_column")
                else:
                    if cm["parent_code_col"] is None:
                        needed.append("parent_code_column")
                    if cm["parent_name_col"] is None:
                        needed.append("parent_name_column")
                for missing in needed:
                    gaps.append({
                        "year": year,
                        "level": level,
                        "kind": "missing_" + missing,
                        "source": src["kind"],
                        "file": src["file_name"],
                        "detail": f"表 {table} 未提供对应列，相关检查按空缺记录",
                    })
            if level_data:
                y_findings, stats = audit_year(year, src["kind"], level_data)
                findings.extend(y_findings)
                for level in LEVELS:
                    if level not in level_data:
                        continue
                    source_rows.append({
                        "year": year,
                        "series": SERIES_COMPAT_2026 if year == 2026 else SERIES_MAIN,
                        "level": level,
                        "source": src["kind"],
                        "file": src["file_name"],
                        "rows": stats["rows"].get(level, 0),
                        "carriers": stats["carriers"].get(level, 0),
                        "missing_name": stats["missing"].get(level, {}).get("name", 0),
                        "missing_code": stats["missing"].get(level, {}).get("code", 0),
                        "missing_type": stats["missing"].get(level, {}).get("type", 0),
                        "missing_parent_name": stats["missing"].get(level, {}).get("parent_name", 0),
                    })
                year_summaries[str(year)] = {
                    "series": SERIES_COMPAT_2026 if year == 2026 else SERIES_MAIN,
                    "source": src["kind"],
                    "file": src["file_name"],
                    "review_status": src.get("review_status"),
                    "scanned": True,
                    "rows": stats["rows"],
                    "carriers": stats["carriers"],
                    "findings_by_status": dict(stats["by_status"]),
                    "findings_by_check": dict(stats["by_check"]),
                    "notes": gap_notes,
                }
            else:
                gaps.append({
                    "year": year,
                    "kind": "no_level_tables",
                    "source": src["kind"],
                    "file": src["file_name"],
                    "detail": "该年度无任何可读省/地/县属性表",
                })
        finally:
            con.close()

    # 全局汇总
    by_status = Counter(f["status"] for f in findings)
    by_check = Counter(f["check"] for f in findings)
    by_status_check = defaultdict(Counter)
    for f in findings:
        by_status_check[f["status"]][f["check"]] += 1
    high_conf = [
        f for f in findings if f["status"] == REAL_PROBLEM and f["confidence"] == "high"
    ]
    summary = {
        "tool": "qa/audit_admin_attributes.py",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "scope": {
            "years": [years[0], years[-1]] if years else [],
            "main_series": "1949-2025",
            "compat_2026": 2026 in years,
            "levels": list(LEVELS),
            "read_only_sqlite": True,
            "geometry_selected": False,
            "single_thread": True,
        },
        "source_priority": {
            "1995-1999": "real R2 file required; strict default",
            "2011-2026": "approved current-F NLD overlay manifest (overlay/<year>.json, status=approved); strict default",
            "others": "R1",
        },
        "source_profile": {
            "name": "f-current-overlay-v1-metadata",
            "diagnostic_only": True,
            "manifest": "web-next/server/island_overlay.py v1 <year>.json; schema/year/version/status checked, large-file SHA not recomputed",
            "strict_1995_1999_r2": not allow_r1_fallback,
            "strict_2011_2026_nld": not allow_r1_fallback,
            "allow_r1_fallback": bool(allow_r1_fallback),
            "note": (
                "1995-1999 requires a real R2 file and 2011-2026 requires approved NLD by default; "
                "--allow-r1-fallback is a research-diagnostic escape hatch and any R1 fallback "
                "stays visible in by_year notes/source fields."
            ),
        },
        "coverage": {
            "files_expected": files_expected,
            "files_scanned": files_scanned,
            "years_scanned": sorted(int(y) for y in year_summaries if year_summaries[y].get("scanned")),
        },
        "totals": {
            "rows_audited": sum(int(r["rows"]) for r in source_rows),
            "by_level": {
                lv: sum(int(r["rows"]) for r in source_rows if r["level"] == lv) for lv in LEVELS
            },
            "carriers": sum(int(r["carriers"]) for r in source_rows),
            "findings": len(findings),
            "high_confidence_real_problems": len(high_conf),
            "by_status": dict(by_status),
            "by_check": dict(by_check),
            "by_status_check": {k: dict(v) for k, v in by_status_check.items()},
        },
        "by_year": year_summaries,
        "gaps": gaps,
        "null_and_missing_counts": source_rows,
        "classification_notes": {
            "real_problem": "高/中置信真实属性问题，建议另组按证据修正",
            "historical_exception": "历史合法例外（非统计/辅助载体、早年历史代码碰撞、直辖市/省直辖结构等）",
            "doubt": "需结合历史资料人工核实的疑点；未使用现代规则强套早年",
        },
    }
    return findings, summary, source_rows, high_conf


def _sort_key(f):
    level_order = {PROVINCE: 0, PREFECTURE: 1, COUNTY: 2}
    fid = f.get("fid")
    fid_key = fid if isinstance(fid, int) else 10**12
    return (f.get("year", 0), level_order.get(f.get("level"), 9), fid_key, f.get("check", ""))


def write_outputs(output_dir: Path, findings, summary, source_rows):
    """写入结果文件（仅写输出目录下的固定文件）。返回写入文件名列表。"""
    output_dir = Path(output_dir)
    if output_dir.exists():
        if not output_dir.is_dir():
            raise RuntimeError(f"输出路径已存在但不是目录：{output_dir}")
        if any(output_dir.iterdir()):
            raise RuntimeError(f"输出目录已存在且非空，拒绝覆盖已有输出：{output_dir}")
    else:
        output_dir.mkdir(parents=True, exist_ok=True)
    findings_sorted = sorted(findings, key=_sort_key)

    def atomic_write_text(name, text):
        target = output_dir / name
        fd, tmp = tempfile.mkstemp(prefix=".tmp_", suffix=".part", dir=str(output_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    # findings.jsonl
    lines = [json.dumps(f, ensure_ascii=False) for f in findings_sorted]
    atomic_write_text(OUTPUT_FINDINGS_JSONL, "\n".join(lines) + ("\n" if lines else ""))

    # high_confidence_errors.jsonl
    high_sorted = sorted(
        [f for f in findings_sorted if f["status"] == REAL_PROBLEM and f["confidence"] == "high"],
        key=_sort_key,
    )
    high_lines = [json.dumps(f, ensure_ascii=False) for f in high_sorted]
    atomic_write_text(OUTPUT_HIGH_CONFIDENCE_JSONL, "\n".join(high_lines) + ("\n" if high_lines else ""))

    # findings.csv
    csv_cols = [
        "year", "series", "level", "fid", "check", "status", "status_zh",
        "confidence", "source", "raw_json", "evidence", "source_ref",
    ]
    tmp_fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".part", dir=str(output_dir))
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=csv_cols)
            writer.writeheader()
            for f in findings_sorted:
                row = {k: f.get(k, "") for k in csv_cols if k != "raw_json"}
                row["raw_json"] = json.dumps(f.get("raw", {}), ensure_ascii=False)
                writer.writerow(row)
        os.replace(tmp_path, output_dir / OUTPUT_FINDINGS_CSV)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    # coverage_by_year_level.csv
    cov_cols = [
        "year", "series", "level", "source", "file", "rows", "carriers",
        "missing_name", "missing_code", "missing_type", "missing_parent_name",
    ]
    tmp_fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".part", dir=str(output_dir))
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=cov_cols)
            writer.writeheader()
            for row in sorted(source_rows, key=lambda r: (r["year"], LEVELS.index(r["level"]))):
                writer.writerow({k: row.get(k, "") for k in cov_cols})
        os.replace(tmp_path, output_dir / OUTPUT_COVERAGE_CSV)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    # summary.json
    atomic_write_text(OUTPUT_SUMMARY_JSON, json.dumps(summary, ensure_ascii=False, indent=2))
    return list(OUTPUT_FILES)


def build_parser():
    parser = argparse.ArgumentParser(
        description="CTAmap 生效年度 GPKG 行政属性逐行审计（只读、不取几何）"
    )
    parser.add_argument(
        "--output-dir",
        default=os.environ.get("CTAMAP_ATTRIBUTES_OUT", ""),
        help="结果输出目录（也可用环境变量 CTAMAP_ATTRIBUTES_OUT）；不写入代码",
    )
    parser.add_argument(
        "--years",
        default="",
        help="年份范围，例如 1949-2025,2026；默认全部 1949-2026",
    )
    parser.add_argument(
        "--allow-r1-fallback",
        action="store_true",
        help="仅研究诊断：允许 1995-1999 缺真正 R2 或 2011-2026 缺 approved NLD 时回退 R1；报告中标记来源",
    )
    parser.add_argument(
        "--no-low-priority",
        action="store_true",
        help="不主动降低进程优先级（默认尽量降低）",
    )
    parser.add_argument("--quiet", action="store_true", help="只输出最终汇总计数")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if not args.output_dir or not args.output_dir.strip():
        print(
            "错误：必须通过 --output-dir 或环境变量 CTAMAP_ATTRIBUTES_OUT 指定输出目录",
            file=sys.stderr,
        )
        return 2
    if not args.no_low_priority:
        lower_priority()
    years = parse_years(args.years) or list(ALL_YEARS)
    if get_path is None:
        print("错误：无法导入 local_paths.get_path", file=sys.stderr)
        return 2
    try:
        r1_dir = get_path("CTAMAP_R1_GPKG_DIR")
        r2_dir = get_path("CTAMAP_R2_GPKG_DIR")
    except Exception as exc:
        print(f"错误：读取数据路径配置失败：{exc}", file=sys.stderr)
        return 2
    try:
        island_dir = get_path("CTAMAP_ISLAND_DIR")
        if island_dir is not None and not Path(island_dir).is_dir():
            island_dir = None
    except Exception:
        island_dir = None

    try:
        findings, summary, source_rows, high_conf = collect_audit(
            years, Path(r1_dir), Path(r2_dir) if r2_dir is not None else None,
            Path(island_dir) if island_dir is not None else None,
            allow_r1_fallback=args.allow_r1_fallback,
        )
    except SourceProfileError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    try:
        write_outputs(Path(args.output_dir), findings, summary, source_rows)
    except RuntimeError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    totals = summary["totals"]
    print(
        "AUDIT_DONE "
        f"years={summary['coverage']['files_expected']} "
        f"files_scanned={summary['coverage']['files_scanned']} "
        f"rows={totals['rows_audited']} "
        f"findings={totals['findings']} "
        f"high_conf={totals['high_confidence_real_problems']} "
        f"by_status={json.dumps(totals['by_status'], ensure_ascii=False)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
