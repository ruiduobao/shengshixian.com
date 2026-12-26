"""只读、逐年、低负荷的特征身份一致性审计（研究组 604）。

目标
----
对照 1949--2026 每一年、每一级的三类"真实生效"数据源：

* 年度原始 GPKG：经当前 F ``server/native_features.py::_resolve_source``
  解析（R1；1995--1999 必须真正 R2；2011--2026 仅在 F ``island_overlay`` v1
  overlay 清单通过校验时采用 NLD 修正版）；
* 只读目录 SQLite（``feature`` 表，不读 ``geometry.body``）；
* 1949--1979 分级参考 GPKG 的 ``catalog_only.source_fid`` 映射；
* 以及 ``native_features`` 接口所采用的身份解析规则。

默认严格：1995--1999 若 current-F API 未解析到真正 R2、或 2011--2026 未返回
NLD 修正版，则阻断审计；显式 ``--allow-r1-fallback`` 仅供研究诊断，并在报告
中保留实际来源文件与可机读标记。输出目录必须由 ``--out`` 或
``CTAMAP_IDENTITY_OUT`` 显式指定，且不得覆盖已有非空目录。

检查项：错挂（目录 fid 绑到属性不同的原图行）、fid 错位（目录
``identity.nativeFid`` 与 fid 不一致、目录行在原图中不存在）、仅原图有 /
仅展示有、重复 featureId、同名多行、省码错标。明确区分"早年缺成员但由
分级参考确证身份"这类既有现象与真正的错配。

约束：全部 SQLite 连接 ``mode=ro`` + ``query_only``；SQL 从不选择几何列；
单进程、逐年、按 (year, level) 顺序处理；只在工作完成时写输出文件。

用法
----
    python -I qa/audit_feature_identity.py --out <out_dir>
    python -I qa/audit_feature_identity.py --out <out_dir> --years 1949,1950,2026 --levels county
    python -I qa/audit_feature_identity.py --out <out_dir> --spotcheck 0

输出（均为数据文件，非业务文件）：
    identity_summary.csv    每年每级覆盖数 / 各类计数
    identity_findings.csv   逐条可核实的 year/level/fid/code/name 差异
    identity_audit.json     完整结构化结果（含漏项、小样 API 对照）
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
SERVER_DIR = PROJECT_ROOT / "server"
for _p in (str(SERVER_DIR), str(PROJECT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

import catalog  # noqa: E402
import native_features as nf  # noqa: E402

LEVELS = ("province", "prefecture", "county")
FIRST_YEAR = nf.FIRST_YEAR
LAST_YEAR = nf.LAST_YEAR

# 目录 provinceCode 为 000000 的载体 / 特殊地区属于既有约定，单独归类而非直接判为错误。
CARRIER_NAMES = ("中朝共有", "中俄共有", "不统计", "其他")
SPECIAL_PCODES = frozenset(("710000", "810000", "820000"))

SEVERITY_ORDER = {"HIGH": 0, "MEDIUM": 1, "LOW": 2, "INFO": 3}


class SourceProfileError(RuntimeError):
    """2011-2026 current-F source profile requires an approved NLD overlay."""


# ---------------------------------------------------------------------------
# 只读元数据读取（绝不取几何列 / geometry.body）
# ---------------------------------------------------------------------------


def _ro(path):
    """返回只读、query_only 的 SQLite 连接。"""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def read_catalog_rows(year, level):
    """目录侧：按 fid 读取属性白名单，不读几何。"""
    rows = {}
    with closing(_ro(catalog.CATALOG_PATH)) as conn:
        for r in conn.execute(
            "SELECT fid, feature_id, province, properties FROM feature "
            "WHERE year=? AND level=? ORDER BY fid",
            (year, level),
        ):
            fid = int(r["fid"])
            try:
                props = json.loads(r["properties"]) if isinstance(r["properties"], str) else r["properties"]
            except (TypeError, ValueError):
                props = None
            if not isinstance(props, dict):
                rows[fid] = {"fid": fid, "feature_id": r["feature_id"], "props": {}, "invalid": True,
                             "row_province": r["province"]}
                continue
            identity = props.get("identity") if isinstance(props.get("identity"), dict) else {}
            rows[fid] = {
                "fid": fid,
                "feature_id": r["feature_id"],
                "props": props,
                "identity": identity,
                "row_province": r["province"],
                "invalid": False,
            }
    return rows


def read_raw_rows(year, level, allow_r1_fallback: bool = False):
    """原图侧：只读属性字段（含 fid），不读几何；返回 (rows, meta)。"""
    try:
        path, version = nf._resolve_source(year)
    except Exception as exc:
        if 1995 <= year <= 1999 or 2011 <= year <= 2026:
            raise SourceProfileError(
                f"{year} 年解析 current-F 生效来源失败：{type(exc).__name__}: {exc}"
            ) from exc
        raise
    nld_applied = bool(
        path is not None and Path(path).name == f"T{year}_NLD.gpkg"
    )
    r2_applied = bool(
        path is not None
        and version == "R2"
        and Path(path).name == f"T{year}_R2.gpkg"
    )
    if 1995 <= year <= 1999 and not r2_applied and not allow_r1_fallback:
        actual = Path(path).name if path is not None else "<missing>"
        raise SourceProfileError(
            f"{year} 年属于 1995-1999 R2 范围，current-F API 未返回真正 R2 "
            f"（实际解析为 {actual}，version={version!r}）；如仅做研究诊断，"
            "请显式使用 --allow-r1-fallback"
        )
    if 2011 <= year <= 2026 and not nld_applied and not allow_r1_fallback:
        actual = Path(path).name if path is not None else "<missing>"
        raise SourceProfileError(
            f"{year} 年属于 2011-2026 正式来源范围，current-F API 未返回 approved "
            f"NLD（实际解析为 {actual}）；如仅做研究诊断，请显式使用 "
            "--allow-r1-fallback"
        )
    meta_common = {
        "version": version,
        "source_file": Path(path).name if path is not None else None,
        "r2_applied": r2_applied,
        "nld_applied": nld_applied,
        "source_profile": "f-current-api",
    }
    if path is None:
        return [], {"path": None, "table": None, **meta_common}
    with closing(_ro(path)) as conn:
        info = nf._column_info(conn, year, level)
        sel = nf._raw_select(info, False)
        out = []
        for r in conn.execute(f"SELECT {sel} FROM {nf._ident(info['table'])} ORDER BY fid"):
            out.append({
                "fid": int(r["fid"]),
                "code": nf._plain_text(r["_code"]),
                "name": nf._plain_text(r["_name"]),
                "kind": nf._plain_text(r["_kind"]),
                "pcode": nf._plain_text(r["_pcode"]),
                "pname": nf._plain_text(r["_pname"]),
                # 保留原值供 fallback 的 SQLite `IS` 语义计数（NULL 与 '' 不同）
                "_code_raw": r["_code"],
                "_name_raw": r["_name"],
            })
    return out, {
        "path": str(Path(path).resolve()),
        "table": info["table"],
        "code_col": info["code"],
        "name_col": info["name"],
        "pcode_col": info["pcode"],
        **meta_common,
    }


def read_reference(year, level):
    """分级参考 source_fid -> {featureId, code, name}；非分级县级返回 {}。"""
    if not nf._is_graded_county(year, level):
        return {}
    return nf._load_reference_entries(year)


def reference_integrity(year, level):
    """统计分级参考 catalog_only 的完整性与 source_fid 归属（只读元数据）。

    返回 dict：native/roster-only 行数、缺失 source_fid/feature_id 数、重复
    source_fid 数、roster-only 纯参考行数（无 source_fid 无几何）。
    """
    empty = {
        "ref_total_rows": 0,
        "ref_native_rows": 0,
        "ref_roster_only_rows": 0,
        "ref_native_missing_source_fid": 0,
        "ref_native_missing_feature_id": 0,
        "ref_duplicate_source_fid": 0,
        "ref_roster_only_missing_source_fid": 0,
    }
    if not nf._is_graded_county(year, level):
        return empty
    path = nf._graded_reference_path(year)
    if path is None:
        return empty
    stats = dict(empty)
    try:
        with closing(_ro(path)) as conn:
            cols = {r[1] for r in conn.execute('PRAGMA table_info("catalog_only")')}
            if "record_kind" not in cols or "source_fid" not in cols:
                return stats
            select = ["record_kind", "source_fid"]
            select.append("feature_id" if "feature_id" in cols else "NULL AS feature_id")
            where, params = [], []
            if "level" in cols:
                where.append("level = ?")
                params.append("county")
            if "year" in cols:
                where.append("year = ?")
                params.append(year)
            sql = "SELECT " + ", ".join(select) + ' FROM "catalog_only"'
            if where:
                sql += " WHERE " + " AND ".join(where)
            rows = conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        return stats
    seen_fids = Counter()
    for row in rows:
        stats["ref_total_rows"] += 1
        kind = row["record_kind"]
        fid = row["source_fid"]
        if kind == "native_catalogue_only":
            stats["ref_native_rows"] += 1
            if fid is None or fid == "":
                stats["ref_native_missing_source_fid"] += 1
            else:
                try:
                    seen_fids[int(fid)] += 1
                except (TypeError, ValueError):
                    stats["ref_native_missing_source_fid"] += 1
            if not row["feature_id"]:
                stats["ref_native_missing_feature_id"] += 1
        else:
            stats["ref_roster_only_rows"] += 1
            if fid is None or fid == "":
                stats["ref_roster_only_missing_source_fid"] += 1
    stats["ref_duplicate_source_fid"] = sum(1 for n in seen_fids.values() if n > 1)
    return stats


# ---------------------------------------------------------------------------
# 身份解析（镜像 native_features._load_scope 的纯元数据部分）
# ---------------------------------------------------------------------------


def fallback_feature_id(year, level, code, name, prior):
    """与 native_features._fallback_feature_id 一致的确定性 ID。"""
    token = f"ctamap|{year}|{level}|{code}|{name}"
    if prior:
        token += f"|{prior}"
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def resolve_identities(raw_rows, cat_rows, ref_map, year, level):
    """按接口顺序为每个原图 fid 解析身份；返回 {fid: identity}。

    source 取值：catalog / reference / fallback。不读取几何，因此与接口
    ``_load_scope`` 在属性与身份上等价（几何缺失计数不在本审计范围）。
    """
    out = {}
    prior_counter = Counter()
    for row in raw_rows:
        fid = row["fid"]
        if fid in cat_rows and not cat_rows[fid]["invalid"]:
            props = cat_rows[fid]["props"]
            out[fid] = {
                "featureId": props.get("featureId") or cat_rows[fid]["feature_id"],
                "source": "catalog",
                "refEntry": None,
            }
            continue

        entry = ref_map.get(fid) if ref_map else None
        ref_id = nf._reference_feature_id(entry, row["code"], row["name"])
        if ref_id is not None:
            out[fid] = {"featureId": ref_id, "source": "reference", "refEntry": entry}
            continue

        key = (row["_code_raw"], row["_name_raw"])
        prior = prior_counter[key]
        out[fid] = {
            "featureId": fallback_feature_id(year, level, row["code"], row["name"], prior),
            "source": "fallback",
            "refEntry": entry,  # 存在但校验失败的参考项，供后续 sort 报错
        }
        prior_counter[key] += 1
    return out


# ---------------------------------------------------------------------------
# 判定辅助（纯函数，便于单测）
# ---------------------------------------------------------------------------


def _plain(value):
    return nf._plain_text(value)


def compare_field(cat_value, raw_value):
    """返回 (类别, 说明)；只在同一年双方均非空且不同时判为差异。"""
    c, r = _plain(cat_value), _plain(raw_value)
    if not c or not r or c == r:
        return None
    return "DIFF"


def carrier_like(name, pcode=""):
    return any(word in _plain(name) for word in CARRIER_NAMES) or pcode in ("", "0", "000000")


def classify_pcode(year, level, cat_pc, raw_pc, name):
    """省码比较分类：None=无差异/可解释，或返回 (category, severity, note)。"""
    c, r = _plain(cat_pc), _plain(raw_pc)
    if not c or not r or c == r:
        return None
    # 原图用 '0' 表示无省级归属，目录规范成 000000：格式差异，非错标。
    if r == "0" and c == "000000":
        return ("PCODE_FORMAT_ZERO", "LOW", "原图省码 0 规范化为目录 000000")
    # 特殊地区载体在目录中统一归入 000000：既有约定。
    if c == "000000" and (r in SPECIAL_PCODES or carrier_like(name)):
        return ("PCODE_SPECIAL_CARRIER", "LOW", "特殊地区/载体在目录归入 000000")
    # 1995/1996 中朝共有被标到海南省：省码与原图严重不符。
    return ("PCODE_MISLABEL", "HIGH", "目录省码与原图省码不同且不可由既有约定解释")


def finding(year, level, category, severity, fid, cat, raw, note, **extra):
    rec = {
        "year": year,
        "level": level,
        "category": category,
        "severity": severity,
        "fid": fid,
        "catalog_featureId": (cat or {}).get("featureId", ""),
        "catalog_code": (cat or {}).get("code", ""),
        "catalog_name": (cat or {}).get("name", ""),
        "catalog_pcode": (cat or {}).get("pcode", ""),
        "raw_code": (raw or {}).get("code", ""),
        "raw_name": (raw or {}).get("name", ""),
        "raw_pcode": (raw or {}).get("pcode", ""),
        "resolved_featureId": extra.get("resolved_featureId", ""),
        "identity_source": extra.get("identity_source", ""),
        "note": note,
    }
    rec.update({k: v for k, v in extra.items() if k not in rec})
    return rec


def _cat_view(cat_rows, fid):
    row = cat_rows.get(fid)
    if row is None:
        return None
    p = row.get("props", {})
    return {
        "featureId": row.get("feature_id"),
        "code": _plain(p.get("code")),
        "name": _plain(p.get("name")),
        "pcode": _plain(p.get("provinceCode")),
        "identity": row.get("identity", {}),
    }


def _raw_view(raw):
    if raw is None:
        return None
    return {k: raw.get(k, "") for k in ("code", "name", "pcode", "pname", "kind", "fid")}


# ---------------------------------------------------------------------------
# 逐年逐级的完整检查
# ---------------------------------------------------------------------------


def audit_year_level(year, level, allow_r1_fallback: bool = False):
    """审计单一年份/层级，返回 (summary, findings)。"""
    findings = []
    cat_rows = read_catalog_rows(year, level)
    raw_rows, meta = read_raw_rows(year, level, allow_r1_fallback=allow_r1_fallback)
    ref_map = read_reference(year, level)
    raw_by_fid = {r["fid"]: r for r in raw_rows}
    identities = resolve_identities(raw_rows, cat_rows, ref_map, year, level)

    cat_fids, raw_fids = set(cat_rows), set(raw_by_fid)
    both = cat_fids & raw_fids
    cat_only = cat_fids - raw_fids
    raw_only = raw_fids - cat_fids
    graded = nf._is_graded_county(year, level)
    ref_stats = reference_integrity(year, level)

    summary = {
        "year": year,
        "level": level,
        "source_version": meta["version"],
        "source_file": meta.get("source_file"),
        "r2_applied": meta.get("r2_applied", False),
        "nld_applied": meta.get("nld_applied", False),
        "source_profile": meta.get("source_profile", "f-current-api"),
        "source_table": meta["table"],
        "catalog_count": len(cat_fids),
        "raw_count": len(raw_fids),
        "reference_count": len(ref_map),
        "catalog_raw_overlap": len(both),
        "only_catalog": len(cat_only),
        "only_raw": len(raw_only),
        "identity_catalog": sum(1 for v in identities.values() if v["source"] == "catalog"),
        "identity_reference": sum(1 for v in identities.values() if v["source"] == "reference"),
        "identity_fallback": sum(1 for v in identities.values() if v["source"] == "fallback"),
        "expected_reference_members": 0,
        "raw_only_reference_members": 0,
        "raw_only_fallback_members": 0,
        "raw_only_reference_missing_pcode": 0,
        "raw_only_reference_missing_pname": 0,
        "raw_only_fallback_missing_pcode": 0,
        "raw_only_fallback_missing_pname": 0,
        "ref_mismatch_entries": 0,
        "ref_unused_catalog": 0,
        "ref_orphan": 0,
        "pcode_mismatch": 0,
        "name_mismatch": 0,
        "code_mismatch": 0,
        "fid_offset": 0,
        "duplicate_featureId": 0,
        "same_name_multi_groups": 0,
        "high_findings": 0,
        "medium_findings": 0,
    }
    summary.update(ref_stats)
    summary["ref_unused_catalog"] = sum(1 for fid in ref_map if fid in cat_fids)
    summary["ref_orphan"] = sum(1 for fid in ref_map if fid not in raw_by_fid)
    summary["ref_integrity_ok"] = (not graded) or (
        ref_stats["ref_native_missing_source_fid"] == 0
        and ref_stats["ref_native_missing_feature_id"] == 0
        and ref_stats["ref_duplicate_source_fid"] == 0
        and len(ref_map) == ref_stats["ref_native_rows"]
    )

    # 1. 双向对照：错挂、省码错标、目录内部 fid 错位
    for fid in sorted(both):
        cat = _cat_view(cat_rows, fid)
        raw = _raw_view(raw_by_fid[fid])
        ident = identities[fid]

        # 1a. 名称错挂：双方均非空且不同 —— 最高优先级（身份绑到了错误的原图行）。
        if compare_field(cat["name"], raw["name"]):
            summary["name_mismatch"] += 1
            findings.append(finding(
                year, level, "MISATTACH_NAME", "HIGH", fid, cat, raw,
                "目录名称与原图同 fid 行名称不一致（疑似错挂）",
                resolved_featureId=ident["featureId"], identity_source=ident["source"],
            ))

        # 1b. 代码错挂：双方均非空且不同；原图空白代码是目录补码，不算错挂。
        if compare_field(cat["code"], raw["code"]):
            summary["code_mismatch"] += 1
            findings.append(finding(
                year, level, "MISATTACH_CODE", "HIGH", fid, cat, raw,
                "目录区划码与原图同 fid 行区划码不一致",
                resolved_featureId=ident["featureId"], identity_source=ident["source"],
            ))
        elif cat["code"] and not raw["code"]:
            findings.append(finding(
                year, level, "CODE_FILLED_RAW_BLANK", "MEDIUM", fid, cat, raw,
                "原图区划码为空，目录补码（覆盖载体/历史缺码），需确认依据",
                resolved_featureId=ident["featureId"], identity_source=ident["source"],
            ))

        # 1c. 省码错标（区分格式差异与特殊载体约定）。
        pc = classify_pcode(year, level, cat["pcode"], raw["pcode"], raw["name"])
        if pc:
            category, severity, note = pc
            summary["pcode_mismatch"] += 1
            findings.append(finding(
                year, level, category, severity, fid, cat, raw, note,
                resolved_featureId=ident["featureId"], identity_source=ident["source"],
            ))
        elif cat["pcode"] != raw["pcode"]:
            findings.append(finding(
                year, level, "PCODE_EMPTY_SIDE", "LOW", fid, cat, raw,
                "省码一侧为空，未判为错标",
                resolved_featureId=ident["featureId"], identity_source=ident["source"],
            ))

        # 1d. 目录内部 fid 错位：identity.nativeFid 与主键 fid 不一致。
        native_fid = cat["identity"].get("nativeFid")
        if native_fid not in (None, "") and str(native_fid) != str(fid):
            summary["fid_offset"] += 1
            findings.append(finding(
                year, level, "FID_OFFSET_NATIVEFID", "HIGH", fid, cat, raw,
                f"目录 identity.nativeFid={native_fid}，但目录 fid={fid}",
                nativeFid=native_fid, resolved_featureId=ident["featureId"],
                identity_source=ident["source"],
            ))

        # 1e. 目录行 province 列与实际 provinceCode 不一致。
        row_pc = cat_rows[fid].get("row_province")
        if row_pc and cat["pcode"] and row_pc != cat["pcode"]:
            findings.append(finding(
                year, level, "CATALOG_PROVINCE_COLUMN_MISMATCH", "MEDIUM", fid, cat, raw,
                f"目录 province 列={row_pc}，provinceCode 属性={cat['pcode']}",
                resolved_featureId=ident["featureId"], identity_source=ident["source"],
            ))

        # 1f. 分级参考项与同 fid 原图行属性不符（参考映射挂错行）。
        entry = ident.get("refEntry")
        if ident["source"] in ("reference", "fallback") and isinstance(entry, dict) and entry:
            ref_code = _plain(entry.get("code"))
            ref_name = _plain(entry.get("name"))
            if (ref_code and ref_code != raw["code"]) or (ref_name and ref_name != raw["name"]):
                findings.append(finding(
                    year, level, "REFERENCE_MISATTACH", "HIGH", fid, cat, raw,
                    f"分级参考 source_fid={fid} 的 code/name=({ref_code!r},{ref_name!r}) 与原图不符",
                    resolved_featureId=ident["featureId"], identity_source=ident["source"],
                    reference_code=ref_code, reference_name=ref_name,
                ))

        # 1g. 参考项确证身份存在，但目录也已用不同 ID 占用该 fid。
        if ident["source"] == "catalog" and isinstance(entry, dict) and entry:
            ref_id = nf._reference_feature_id(entry, raw["code"], raw["name"])
            if ref_id and ref_id != ident["featureId"]:
                findings.append(finding(
                    year, level, "REFERENCE_CATALOG_ID_CONFLICT", "MEDIUM", fid, cat, raw,
                    f"目录 ID={ident['featureId']}，同 fid 参考 ID={ref_id}",
                    resolved_featureId=ident["featureId"], identity_source=ident["source"],
                    reference_featureId=ref_id,
                ))

    # 2. 仅展示有：目录行在原图无对应 fid。
    for fid in sorted(cat_only):
        cat = _cat_view(cat_rows, fid)
        native_fid = cat["identity"].get("nativeFid")
        raw_hit = None
        if native_fid not in (None, ""):
            try:
                raw_hit = raw_by_fid.get(int(native_fid))
            except (TypeError, ValueError):
                raw_hit = None
        if raw_hit is not None:
            summary["fid_offset"] += 1
            findings.append(finding(
                year, level, "FID_OFFSET_CATALOG_ONLY", "HIGH", fid, cat, _raw_view(raw_hit),
                f"目录 fid={fid} 无同 fid 原图行，但其 nativeFid={native_fid} 指向原图行",
                nativeFid=native_fid, resolved_featureId="", identity_source="catalog",
            ))
        else:
            # 早年目录含参考登记表（无本地几何），属于既有缺成员，单独归类。
            ref_by_id = {v.get("featureId"): (k, v) for k, v in ref_map.items() if isinstance(v, dict)}
            is_expected = cat["featureId"] in ref_by_id if ref_map else False
            category = "ONLY_CATALOG_EXPECTED_EARLY" if is_expected else "ONLY_CATALOG"
            severity = "LOW" if is_expected else "MEDIUM"
            findings.append(finding(
                year, level, category, severity, fid, cat, None,
                "目录行在原图无同 fid 行；早期已登记成员" if is_expected
                else "目录行在原图无同 fid 行（展示独有）",
                resolved_featureId="", identity_source="catalog",
            ))

    # 3. 仅原图有：分级参考确证 vs 真回退。
    for fid in sorted(raw_only):
        raw = _raw_view(raw_by_fid[fid])
        ident = identities[fid]
        entry = ident.get("refEntry")
        if ident["source"] == "reference":
            summary["expected_reference_members"] += 1
            summary["raw_only_reference_members"] += 1
            if not raw["pcode"]:
                summary["raw_only_reference_missing_pcode"] += 1
            if not raw["pname"]:
                summary["raw_only_reference_missing_pname"] += 1
            findings.append(finding(
                year, level, "ONLY_RAW_REFERENCE_MEMBER", "INFO", fid, None, raw,
                "早年缺目录成员，但由分级参考 source_fid 确证身份（既有现象）",
                resolved_featureId=ident["featureId"], identity_source="reference",
                reference_code=_plain((entry or {}).get("code")),
                reference_name=_plain((entry or {}).get("name")),
            ))
        else:
            summary["raw_only_fallback_members"] += 1
            if not raw["pcode"]:
                summary["raw_only_fallback_missing_pcode"] += 1
            if not raw["pname"]:
                summary["raw_only_fallback_missing_pname"] += 1
            if isinstance(entry, dict) and entry:
                summary["ref_mismatch_entries"] += 1
            special = raw["pcode"] in SPECIAL_PCODES or carrier_like(raw["name"], raw["pcode"])
            category = "ONLY_RAW_R2_FALLBACK" if meta["version"] == "R2" and special else "ONLY_RAW_FALLBACK"
            severity = "LOW" if special else "MEDIUM"
            findings.append(finding(
                year, level, category, severity, fid, None, raw,
                f"原图行未进入目录且无有效参考映射，接口以确定性回退 ID 展示"
                + ("（R2 特殊地区载体，已确认）" if special else ""),
                resolved_featureId=ident["featureId"], identity_source="fallback",
            ))

    summary["ref_accounted"] = (
        summary["raw_only_reference_members"]
        + summary["ref_mismatch_entries"]
        + summary["ref_unused_catalog"]
        + summary["ref_orphan"]
    )
    summary["ref_accounted_ok"] = (not graded) or (
        summary["ref_accounted"] == ref_stats["ref_native_rows"]
    )

    # 4. 重复 featureId：接口解析结果唯一性（接口遇重复会抛错）。
    id_groups = defaultdict(list)
    for fid, ident in identities.items():
        id_groups[ident["featureId"]].append(fid)
    for feature_id, fids in id_groups.items():
        if len(fids) > 1:
            summary["duplicate_featureId"] += 1
            for fid in sorted(fids):
                findings.append(finding(
                    year, level, "DUPLICATE_FEATURE_ID", "HIGH", fid,
                    _cat_view(cat_rows, fid), _raw_view(raw_by_fid[fid]),
                    f"接口身份 {feature_id} 被 {len(fids)} 个 fid 共用：{sorted(fids)}",
                    resolved_featureId=feature_id,
                    identity_source=identities[fid]["source"],
                    duplicate_fids=sorted(fids),
                ))

    # 5. 同名多行：正常现象（跨省同名），但同省同码同名是强重复信号。
    by_name = defaultdict(list)
    for r in raw_rows:
        if r["name"]:
            by_name[r["name"]].append(r)
    for name, group in by_name.items():
        if len(group) <= 1:
            continue
        summary["same_name_multi_groups"] += 1
        by_pc_code = defaultdict(list)
        for r in group:
            by_pc_code[(r["pcode"], r["code"])].append(r["fid"])
        exact_dups = {k: v for k, v in by_pc_code.items() if len(v) > 1}
        category = "SAME_NAME_EXACT_DUP" if exact_dups else "SAME_NAME_MULTI"
        severity = "HIGH" if exact_dups else "INFO"
        codes = [(r["pcode"], r["code"], r["fid"]) for r in group]
        findings.append(finding(
            year, level, category, severity, group[0]["fid"],
            None, _raw_view(group[0]),
            f"同名 {name!r} 共 {len(group)} 行；fid={[r['fid'] for r in group]}；"
            f"(pcode,code,fid)={codes}",
            same_name=name,
            same_name_fids=[r["fid"] for r in group],
            same_name_codes=[r["code"] for r in group],
            exact_duplicate_groups={f"{k[0]}|{k[1]}": v for k, v in exact_dups.items()},
        ))

    # 6. 目录 feature_id 列重复（SQLite UNIQUE 保证不应发生，保留核查）。
    feat_groups = defaultdict(list)
    for fid, row in cat_rows.items():
        feat_groups[row["feature_id"]].append(fid)
    for feature_id, fids in feat_groups.items():
        if len(fids) > 1:
            summary["duplicate_featureId"] += 1
            for fid in sorted(fids):
                findings.append(finding(
                    year, level, "DUPLICATE_CATALOG_FEATURE_ID", "HIGH", fid,
                    _cat_view(cat_rows, fid), _raw_view(raw_by_fid.get(fid)),
                    f"目录 feature_id={feature_id} 重复出现于 fid={sorted(fids)}",
                    resolved_featureId=feature_id, identity_source="catalog",
                ))

    findings.sort(key=lambda x: (SEVERITY_ORDER.get(x["severity"], 9), x["category"], x["fid"]))
    for f in findings:
        f.setdefault("source_version", meta["version"])
    summary["high_findings"] = sum(1 for f in findings if f["severity"] == "HIGH")
    summary["medium_findings"] = sum(1 for f in findings if f["severity"] == "MEDIUM")
    summary["total_findings"] = len(findings)
    return summary, findings, meta


# ---------------------------------------------------------------------------
# 小样接口对照（每个案例仅单要素，几何量极小）
# ---------------------------------------------------------------------------


def api_spotcheck(candidates, limit=12):
    """对少量代表性案例调用真实接口的 featureId 单要素查询。"""
    checked = []
    for item in candidates[:limit]:
        rec = {
            "year": item["year"], "level": item["level"], "province": item.get("province", "all"),
            "featureId": item["featureId"], "category": item["category"],
            "expected_code": item.get("code", ""), "expected_name": item.get("name", ""),
        }
        try:
            feats = nf.load_native_features(
                item["year"], item["level"], item.get("province", "all"), item["featureId"]
            )
            rec["api_count"] = len(feats)
            if feats:
                p = feats[0]["properties"]
                rec["api_code"] = _plain(p.get("code"))
                rec["api_name"] = _plain(p.get("name"))
                rec["api_pcode"] = _plain(p.get("provinceCode"))
                rec["matches_expected"] = (
                    rec["api_code"] == rec["expected_code"]
                    and rec["api_name"] == rec["expected_name"]
                )
            else:
                rec["matches_expected"] = False
        except Exception as exc:  # noqa: BLE001 - 小样对照允许失败并记录
            rec["api_error"] = f"{type(exc).__name__}: {exc}"
            rec["matches_expected"] = False
        checked.append(rec)
    return checked


def _spotcheck_candidates(findings, limit=12):
    """每类挑少量 H/M 级案例；查询用 province=all 避免重复读取原图。"""
    buckets = defaultdict(list)
    for f in findings:
        if f["severity"] in ("HIGH", "MEDIUM") and f.get("resolved_featureId"):
            buckets[f["category"]].append(f)
    out = []
    for category in sorted(buckets):
        for f in buckets[category][:3]:
            out.append({
                "year": f["year"], "level": f["level"], "province": "all",
                "featureId": f["resolved_featureId"],
                "category": category,
                "code": f["raw_code"] or f["catalog_code"],
                "name": f["raw_name"] or f["catalog_name"],
            })
    return out[:limit]


# ---------------------------------------------------------------------------
# 主流程 / 输出
# ---------------------------------------------------------------------------


def parse_years(text):
    if not text:
        return list(range(FIRST_YEAR, LAST_YEAR + 1))
    years = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            years.extend(range(int(a), int(b) + 1))
        else:
            years.append(int(part))
    return [y for y in dict.fromkeys(years) if FIRST_YEAR <= y <= LAST_YEAR]


def write_outputs(out_dir, summaries, all_findings, spots, meta_by_year, source_profile=None):
    out_dir = Path(out_dir)
    if out_dir.exists():
        if not out_dir.is_dir():
            raise RuntimeError(f"输出路径已存在但不是目录：{out_dir}")
        if any(out_dir.iterdir()):
            raise RuntimeError(f"输出目录已存在且非空，拒绝覆盖已有输出：{out_dir}")
    else:
        out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_dir / "identity_summary.csv", "w", newline="", encoding="utf-8-sig") as fh:
        cols = list(summaries[0].keys()) if summaries else []
        writer = csv.DictWriter(fh, fieldnames=cols)
        writer.writeheader()
        writer.writerows(summaries)
    with open(out_dir / "identity_findings.csv", "w", newline="", encoding="utf-8-sig") as fh:
        keys = sorted({k for f in all_findings for k in f})
        writer = csv.DictWriter(fh, fieldnames=keys)
        writer.writeheader()
        for f in all_findings:
            writer.writerow({k: json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v
                             for k, v in f.items()})
    # 605 脱敏汇总：仅逐年逐级覆盖/身份分类计数，不含路径或要素标识。
    cols_605 = [
        "year", "level", "source_version",
        "catalog_count", "raw_count", "catalog_raw_overlap", "only_catalog", "only_raw",
        "raw_only_reference_members", "raw_only_fallback_members",
        "ref_mismatch_entries", "ref_unused_catalog", "ref_orphan",
        "ref_native_rows", "ref_roster_only_rows", "ref_native_missing_source_fid",
        "ref_native_missing_feature_id", "ref_duplicate_source_fid",
        "ref_integrity_ok", "ref_accounted_ok",
        "raw_only_reference_missing_pcode", "raw_only_reference_missing_pname",
        "raw_only_fallback_missing_pcode", "raw_only_fallback_missing_pname",
        "name_mismatch", "code_mismatch", "pcode_mismatch", "fid_offset",
        "duplicate_featureId", "same_name_multi_groups", "high_findings", "medium_findings",
    ]
    with open(out_dir / "identity_summary_605.csv", "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=cols_605)
        writer.writeheader()
        for s in summaries:
            writer.writerow({k: s.get(k, "") for k in cols_605})
    # 逐年跨层级合并（仅计数求和；完整性为各层级与）。
    per_year = {}
    for s in summaries:
        y = s.get("year")
        if y is None:
            continue
        agg = per_year.setdefault(y, Counter())
        for k in cols_605:
            v = s.get(k)
            if isinstance(v, (int, bool)) and k not in ("year", "ref_integrity_ok", "ref_accounted_ok"):
                agg[k] += int(v)
        agg["_ok_ref_integrity"] += int(bool(s.get("ref_integrity_ok")))
        agg["_ok_ref_accounted"] += int(bool(s.get("ref_accounted_ok")))
        agg["_levels"] += 1
    with open(out_dir / "identity_yearly_605.csv", "w", newline="", encoding="utf-8-sig") as fh:
        cols_year = [c for c in cols_605
                     if c not in ("level", "source_version", "ref_integrity_ok", "ref_accounted_ok")] + [
            "levels_seen", "all_ref_integrity_ok", "all_ref_accounted_ok",
        ]
        writer = csv.DictWriter(fh, fieldnames=cols_year)
        writer.writeheader()
        for y in sorted(per_year):
            agg = per_year[y]
            row = {k: agg.get(k, 0) for k in cols_605
                   if k not in ("level", "source_version", "year",
                                "ref_integrity_ok", "ref_accounted_ok")}
            row["year"] = y
            row.update({
                "levels_seen": agg["_levels"],
                "all_ref_integrity_ok": agg["_ok_ref_integrity"] == agg["_levels"],
                "all_ref_accounted_ok": agg["_ok_ref_accounted"] == agg["_levels"],
            })
            writer.writerow(row)
    payload = {
        "schemaVersion": 1,
        "scope": {"firstYear": FIRST_YEAR, "lastYear": LAST_YEAR, "levels": list(LEVELS)},
        "source_profile": source_profile or {
            "name": "f-current-api",
            "diagnostic_only": True,
            "source_resolver": "web-next/server/native_features.py::_resolve_source",
            "overlay": "web-next/server/island_overlay.py v1 (current-F API validates hashes/review)",
            "version_semantics": "source_version is base R1/R2 from F API; actual R2/NLD use is shown by source_file, r2_applied and nld_applied",
            "strict_1995_1999_r2": True,
            "strict_2011_2026_nld": True,
            "note": "1995-1999 real R2 and 2011-2026 NLD strict; research diagnostic only",
        },
        "sources": {str(y): meta_by_year.get(y, {}) for y in sorted(meta_by_year)},
        "summary": summaries,
        "findings": all_findings,
        "api_spotcheck": spots,
    }
    with open(out_dir / "identity_audit.json", "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=os.environ.get("CTAMAP_IDENTITY_OUT", ""),
                        help="输出目录（必须显式指定，也可用 CTAMAP_IDENTITY_OUT；不得覆盖非空目录）")
    parser.add_argument("--years", default="", help="年份范围，如 1949,1950,1995-1999；默认全量")
    parser.add_argument("--levels", default="province,prefecture,county", help="逗号分隔层级")
    parser.add_argument("--spotcheck", type=int, default=12, help="小样 API 对照上限，0 关闭")
    parser.add_argument(
        "--allow-r1-fallback",
        action="store_true",
        help="仅研究诊断：允许 1995-1999 缺真正 R2 或 2011-2026 缺 NLD 时回退 R1；报告中标记实际来源",
    )
    args = parser.parse_args(argv)
    if not args.out or not args.out.strip():
        parser.error("必须通过 --out 或 CTAMAP_IDENTITY_OUT 显式指定隔离输出目录")
    source_profile = {
        "name": "f-current-api",
        "diagnostic_only": True,
        "source_resolver": "web-next/server/native_features.py::_resolve_source",
        "overlay": "web-next/server/island_overlay.py v1 (current-F API validates hashes/review)",
        "version_semantics": "source_version is base R1/R2 from F API; actual R2/NLD use is shown by source_file, r2_applied and nld_applied",
        "strict_1995_1999_r2": not args.allow_r1_fallback,
        "strict_2011_2026_nld": not args.allow_r1_fallback,
        "allow_r1_fallback": bool(args.allow_r1_fallback),
        "note": (
            "Sources are resolved by current-F API; 1995-1999 requires a real R2 "
            "and 2011-2026 requires approved NLD by default. --allow-r1-fallback "
            "is a research-diagnostic escape hatch and actual source_file/r2_applied/"
            "nld_applied stay visible in outputs."
        ),
    }

    years = parse_years(args.years)
    levels = [x.strip() for x in args.levels.split(",") if x.strip() in LEVELS]
    summaries, findings = [], []
    meta_by_year = {}

    for year in years:
        for level in levels:
            try:
                summary, rows, meta = audit_year_level(
                    year, level, allow_r1_fallback=args.allow_r1_fallback
                )
            except SourceProfileError as exc:
                print(f"错误：{exc}", file=sys.stderr)
                return 2
            except Exception as exc:  # noqa: BLE001 - 单年失败不阻断全量
                print(f"AUDIT-ERROR {year} {level}: {type(exc).__name__}: {exc}", file=sys.stderr)
                summaries.append({"year": year, "level": level, "error": f"{type(exc).__name__}: {exc}"})
                continue
            summaries.append(summary)
            findings.extend(rows)
            meta_by_year[year] = meta
            high = summary.get("high_findings", 0)
            print(f"{year} {level:10s} [{summary['source_version']}] "
                  f"cat={summary['catalog_count']:4d} raw={summary['raw_count']:4d} "
                  f"ref={summary['reference_count']:4d} high={high:3d}")

    candidates = _spotcheck_candidates(findings, args.spotcheck)
    spots = api_spotcheck(candidates, args.spotcheck) if args.spotcheck else []
    out_dir = Path(args.out)
    try:
        write_outputs(out_dir, summaries, findings, spots, meta_by_year, source_profile)
    except RuntimeError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    print(f"\nWROTE {out_dir}  findings={len(findings)}  high={sum(1 for f in findings if f['severity'] == 'HIGH')} "
          f"medium={sum(1 for f in findings if f['severity'] == 'MEDIUM')}  spotcheck={len(spots)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
