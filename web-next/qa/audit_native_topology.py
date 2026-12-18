#!/usr/bin/env python3
"""CTAmap 原生精度年度 GPKG 省/地/县全量拓扑独立查错（只读、单进程、按年断点）。

本脚本是 research-main 603 组独立核验工具。它不读取已有“结论”作为判据，而是
从**实际生效的年度原生 GPKG**重新计算拓扑事实，再与既有证据逐项对照。

实际生效源解析（与 web-next/catalog.py 的 _resolve_gpkg / _resolve_source 等价）：
  * 1995—1999：优先 R2（T{year}_R2.gpkg），缺失才回退 R1；
  * 2011—2026：若 NLD 覆盖清单 status=approved 且 corrected GPKG 哈希吻合，
    使用 T{year}_NLD.gpkg（已审内伶仃岛修正）；否则 R1；
  * 其余年份：R1 的 T{year}.gpkg。
2026 单列（与 1949—2025 分开统计），但同样纳入可调度范围。

检查项：有效性、空面、近零面积、越界、重复几何、同码多行、面内孔洞、
同层重叠（STRtree + 相交面积）、跨级缝隙/孔洞、子层超出父层、父级聚合差、
面积守恒（逐层 sum/union、逐级 union 对照）。

分类（只标注、不修复）：
  ERROR                 明确几何错误（无效/空/越界/重复几何/显著重叠）
  MACHINE_NOISE         边界节点级毛刺、近零面积、微小 union 差
  LEGITIMATE_DISPUTED   中朝共有/争议/未定等合法争议边界
  NOT_COUNTED           “不统计”载体面
  ENCLAVE_OR_PARENT     子层代表点落在父级之外（飞地或父属冲突，待人工判读）
  SAME_CODE_MULTIROW    同码多行（占位码/载体行与真实冲突分开标注）
  PLACEHOLDER           code 为空/0/000000 的占位行，不参与面积守恒

设计约束：
  * 只读：SQLite URI mode=ro&immutable=1、PRAGMA query_only=ON；不写源件。
  * 单进程：无多进程/多线程，逐年逐层顺序处理。
  * 低内存：一次只载入一个年度的三层；几何按块相交；按年落盘后可断点续跑。
  * 成果仅写入 --out（必须显式指定，或经环境变量 CTAMAP_TOPOLOGY_OUT 配置；脚本不内置本机绝对路径）。禁改原件、
    禁读凭据、禁 Git/发布/Node REPL；仅用标准 Python 标准库 + shapely。

示例：
  python -B qa/audit_native_topology.py --verify-evidence
  python -B qa/audit_native_topology.py --plan
  python -B qa/audit_native_topology.py --years 2026 --province 110000 --tag beijing-sample
  python -B qa/audit_native_topology.py --years 1995 2026 --tag year-sample
  python -B qa/audit_native_topology.py --years 1949-2025 --tag full    # 待调度再运行
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import hashlib
import io
import json
import os
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

try:
    import numpy as np
    from shapely import STRtree, area as sarea, intersection, is_empty, is_valid, is_valid_reason, union_all
    from shapely import wkb as swkb
except ImportError as exc:  # pragma: no cover - 环境依赖提示
    raise SystemExit("本脚本需要 numpy + shapely>=2（requirements-annual.txt 已声明）") from exc

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
import local_paths  # noqa: E402

FIRST_YEAR = 1949
LAST_YEAR = 2026
MAIN_YEAR_END = 2025  # 1949—2025 主序列；2026 单列
LEVELS = ("province", "prefecture", "county")
R2_YEARS = frozenset(range(1995, 2000))
NLD_YEARS = frozenset(range(2011, 2027))
PLACEHOLDER_CODES = frozenset({"", "0", "000000", "None"})
NOT_COUNTED_TOKENS = ("不统计",)
DISPUTED_TOKENS = ("共有", "争议", "未定", "待定", "有争议")

# deg^2 阈值：与既有 round2/topology_summary.json 同口径（平面度平方度）。
OVERLAP_MIN_DEG2 = 1e-8     # 低于此值视为几何相同/计算噪声，不记重叠
SLIVER_MAX_DEG2 = 5e-5      # 低于此值归为边界毛刺（机器误差）
AREA_EPS_DEG2 = 1e-9        # 面积为零判定
OUTSIDE_AREA_TOL_DEG2 = 1e-9  # 几何面外差面积容差：只分证据类别，不改旧 finding/CSV/计数
SIGNIFICANT_DEG2 = 1e-3     # 跨级差异的“显著”门槛（ Contest ~0.05 平方度属合法载体）
BOUNDS = (70.0, 1.0, 137.0, 55.0)  # 中国全域外扩容差

# 小块处理：相交候选分块；并集对 ≤4000 要素单次 union_all（实测比 400 分块更快且峰值更低），
# 更大图层仍分块，避免 1980 后巨型几何一次算爆内存。
PAIR_CHUNK = 2000
UNION_CHUNK = 4000
CACHE_VERSION = "levelcache-v2"

# 成果目录不写死本机绝对路径：--out 或环境变量 CTAMAP_TOPOLOGY_OUT 显式给出。
OUT_ENV = "CTAMAP_TOPOLOGY_OUT"


LEVEL_META = {
    "province": {"table_code": "省级码", "name": "省", "parent_code": None, "parent_level": None},
    "prefecture": {"table_code": "区划码", "name": "地名", "parent_code": "省级码", "parent_level": "province"},
    "county": {"table_code": "区划码", "name": "地名", "parent_code": "地级码", "parent_level": "prefecture"},
}

FINDING_FIELDS = (
    "year", "level", "category", "check", "fid", "code", "name",
    "parent_code", "detail", "value", "threshold",
)


# ---------------------------------------------------------------------------
# 路径、源解析与哈希
# ---------------------------------------------------------------------------


def paths_config():
    """只从 local_paths（环境变量 -> runtime/paths.json）取路径；缺项直接抛错。"""
    return {
        "r1_dir": Path(local_paths.get_path("CTAMAP_R1_GPKG_DIR")),
        "r2_dir": Path(local_paths.get_path("CTAMAP_R2_GPKG_DIR")),
        "island_dir": Path(local_paths.get_path("CTAMAP_ISLAND_DIR")),
    }


def _existing(*candidates):
    for candidate in candidates:
        p = Path(candidate)
        if p.is_file():
            return p
    return None


def sha256_file(path, chunk=4 * 1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def _read_sha256_map(path):
    """解析 SHA256SUMS.txt：{相对路径: sha256}。"""
    out = {}
    if not Path(path).is_file():
        return out
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            out[parts[-1].lstrip("*")] = parts[0]
    return out


def load_source_index(cfg):
    """读取已登记哈希期望（R1 GPKG_MANIFEST / R2 SHA256SUMS+manifest / NLD overlay）。"""
    index = {
        "r1_manifest": None, "r1_by_year": {},
        "r2_manifest": None, "r2_sha": {}, "r2_by_name": {},
        "nld": {}, "notes": [],
    }
    r1_manifest_path = _existing(cfg["r1_dir"] / "GPKG_MANIFEST.json")
    if r1_manifest_path is not None:
        try:
            md = json.loads(r1_manifest_path.read_text(encoding="utf-8"))
            index["r1_manifest"] = {
                "file": str(r1_manifest_path), "schema": md.get("schema"),
                "year_count": md.get("year_count"), "database_sha256": md.get("database_sha256"),
            }
            for e in md.get("years", []):
                try:
                    index["r1_by_year"][int(e["year"])] = e
                except (KeyError, TypeError, ValueError):
                    continue
        except (OSError, ValueError, TypeError) as exc:
            index["notes"].append(f"R1 GPKG_MANIFEST 读取失败: {exc}")
    else:
        index["notes"].append("缺 GPKG_MANIFEST.json，R1 哈希无法核对")

    r2_manifest_path = _existing(cfg["r2_dir"] / "manifest.json",
                                 cfg["r2_dir"].parent / "manifest.json")
    if r2_manifest_path is not None:
        try:
            md = json.loads(r2_manifest_path.read_text(encoding="utf-8"))
            index["r2_manifest"] = {
                "file": str(r2_manifest_path), "schema": md.get("schema"),
                "scope": md.get("scope"), "base": md.get("base"), "file_count": md.get("file_count"),
            }
            for f in md.get("files", []):
                index["r2_by_name"][Path(f["path"]).name] = f
        except (OSError, ValueError, TypeError) as exc:
            index["notes"].append(f"R2 manifest 读取失败: {exc}")
    r2_sha_path = _existing(cfg["r2_dir"] / "SHA256SUMS.txt",
                            cfg["r2_dir"].parent / "SHA256SUMS.txt")
    if r2_sha_path is not None:
        index["r2_sha"] = _read_sha256_map(r2_sha_path)

    nld_dir = cfg["island_dir"]
    corrected_dir = nld_dir.parent / "corrected"
    for year in sorted(NLD_YEARS):
        mp = nld_dir / f"{year}.json"
        cp = corrected_dir / f"T{year}_NLD.gpkg"
        rec = {"manifest": mp.is_file(), "corrected": cp.is_file(), "manifest_path": mp, "corrected_path": cp}
        if mp.is_file():
            try:
                md = json.loads(mp.read_text(encoding="utf-8"))
                rec.update({
                    "status": md.get("status"), "version": md.get("version"), "year": md.get("year"),
                    "source_gpkg_sha256": md.get("source_gpkg_sha256"),
                    "corrected_gpkg_sha256": md.get("corrected_gpkg_sha256"),
                    "receipt_sha256": (md.get("review") or {}).get("correction_receipt_sha256"),
                    "raw": md,
                })
            except (OSError, ValueError, TypeError) as exc:
                rec["error"] = str(exc)
        index["nld"][year] = rec
    return index


def _source(status, version, basis, path=None, reason=None, expected=None,
            actual=None, manifest=None):
    return {
        "status": status, "version": version, "basis": basis,
        "reason": reason, "path": str(path) if path is not None else None,
        "expected_sha256": expected, "actual_sha256": actual, "manifest": manifest,
    }


def resolve_effective_source(year, cfg, index=None, verify_hash=True):
    """解析实际生效源并核验哈希；缺 R2/NLD 或哈希不符报 unverified，绝不静默落回 R1。

    status: verified / unverified / missing / planned（verify_hash=False 且文件存在）
    """
    if index is None:
        index = load_source_index(cfg)
    r1 = cfg["r1_dir"] / f"T{year}.gpkg"
    r2 = cfg["r2_dir"] / f"T{year}_R2.gpkg"
    nld_dir = cfg["island_dir"]
    corrected = nld_dir.parent / "corrected" / f"T{year}_NLD.gpkg"

    if year in R2_YEARS:
        if not r2.is_file():
            return _source("unverified", "R2", "1995—1999 应优先 R2",
                           reason=f"预期 R2 但缺 T{year}_R2.gpkg；不静默回退 R1")
        expected = (index["r2_sha"].get(f"data/T{year}_R2.gpkg")
                    or index["r2_sha"].get(f"T{year}_R2.gpkg")
                    or (index["r2_by_name"].get(f"T{year}_R2.gpkg") or {}).get("sha256"))
        if expected is None:
            return _source("unverified", "R2", "1995—1999 应优先 R2", path=r2,
                           reason="缺 R2 登记哈希，无法核验")
        if not verify_hash:
            return _source("planned", "R2", "1995—1999 应优先 R2", path=r2, expected=expected)
        actual = sha256_file(r2)
        if actual != expected:
            return _source("unverified", "R2", "1995—1999 应优先 R2", path=r2,
                           reason="R2 哈希与登记不符", expected=expected, actual=actual)
        return _source("verified", "R2", "1995—1999 应优先 R2", path=r2,
                       expected=expected, actual=actual)

    if year in NLD_YEARS:
        rec = index["nld"].get(year, {})
        if not rec.get("manifest"):
            return _source("unverified", "R1+NLD", "已审内伶仃岛修正（2011—2026）",
                           reason=f"缺 NLD 清单 {year}.json；不静默回退 R1")
        if rec.get("error"):
            return _source("unverified", "R1+NLD", "已审内伶仃岛修正（2011—2026）",
                           reason=f"NLD 清单读取失败: {rec['error']}")
        md = rec.get("raw") or {}
        if md.get("status") != "approved":
            return _source("unverified", "R1+NLD", "已审内伶仃岛修正（2011—2026）",
                           reason=f"NLD 清单 status={md.get('status')!r}，未批准")
        if not corrected.is_file():
            return _source("unverified", "R1+NLD", "已审内伶仃岛修正（2011—2026）",
                           reason="NLD 清单已批准但缺 corrected GPKG")
        expected = md.get("corrected_gpkg_sha256")
        if not expected:
            return _source("unverified", "R1+NLD", "已审内伶仃岛修正（2011—2026）",
                           reason="NLD 清单缺 corrected_gpkg_sha256")
        if not verify_hash:
            return _source("planned", "R1+NLD", "已审内伶仃岛修正（2011—2026）",
                           path=corrected, expected=expected, manifest=md)
        actual = sha256_file(corrected)
        if actual != expected:
            return _source("unverified", "R1+NLD", "已审内伶仃岛修正（2011—2026）", path=corrected,
                           reason="NLD corrected 哈希与清单不符", expected=expected, actual=actual)
        src_expected = md.get("source_gpkg_sha256")
        if not r1.is_file():
            if src_expected:
                return _source("unverified", "R1+NLD", "已审内伶仃岛修正（2011—2026）",
                               path=corrected, reason=f"NLD 需 R1 底座但缺 T{year}.gpkg")
        else:
            r1_actual = sha256_file(r1)
            r1_expected = (index["r1_by_year"].get(year) or {}).get("sha256")
            if src_expected and r1_actual != src_expected:
                return _source("unverified", "R1+NLD", "已审内伶仃岛修正（2011—2026）",
                               path=corrected, reason="NLD source_gpkg_sha256 与当前 R1 不符")
            if r1_expected and r1_actual != r1_expected:
                return _source("unverified", "R1+NLD", "已审内伶仃岛修正（2011—2026）",
                               path=corrected, reason="R1 底座哈希与 GPKG_MANIFEST 不符")
        return _source("verified", "R1+NLD", "已审内伶仃岛修正（2011—2026）", path=corrected,
                       expected=expected, actual=actual, manifest=md)

    if not r1.is_file():
        return _source("missing", "R1", "R1", reason=f"缺 T{year}.gpkg")
    expected = (index["r1_by_year"].get(year) or {}).get("sha256")
    if expected is None:
        return _source("unverified", "R1", "R1", path=r1, reason="缺 R1 登记哈希，无法核验")
    if not verify_hash:
        return _source("planned", "R1", "R1", path=r1, expected=expected)
    actual = sha256_file(r1)
    if actual != expected:
        return _source("unverified", "R1", "R1", path=r1,
                       reason="R1 哈希与 GPKG_MANIFEST 不符", expected=expected, actual=actual)
    return _source("verified", "R1", "R1", path=r1, expected=expected, actual=actual)


def verify_evidence(cfg, index=None, sample_years=(1995, 2011, 2026),
                    topology_csv=None, r1_receipt=None, nld_verify_hash=True):
    """核实既有证据与哈希，返回结构化报告（内部回执可含路径；供 605 汇总须净化）。

    既有证据路径不写死：通过 --evidence-topology-csv / --evidence-r1-receipt 显式给出。
    """
    if index is None:
        index = load_source_index(cfg)
    report = {
        "generated_utc": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "r1_manifest": index.get("r1_manifest") or {"missing": True},
        "r2_manifest": index.get("r2_manifest") or {"missing": True},
        "r2_sha256sums_count": len(index.get("r2_sha") or {}),
        "nld": {},
        "topology_csv": {},
        "r1_receipt": {},
        "effective_source_hashes": {},
        "notes": list(index.get("notes") or []),
    }

    # NLD 覆盖 2011—2026：清单 + corrected 文件 + 哈希
    for year in sorted(NLD_YEARS):
        rec = index["nld"].get(year, {})
        entry = {
            "manifest": rec.get("manifest"), "corrected": rec.get("corrected"),
            "status": rec.get("status"), "version": rec.get("version"), "year": rec.get("year"),
            "source_gpkg_sha256": rec.get("source_gpkg_sha256"),
            "corrected_gpkg_sha256": rec.get("corrected_gpkg_sha256"),
            "receipt_sha256": rec.get("receipt_sha256"),
        }
        if rec.get("error"):
            entry["error"] = rec["error"]
        cp = rec.get("corrected_path")
        if cp is not None and Path(cp).is_file():
            entry["size"] = Path(cp).stat().st_size
            if nld_verify_hash:
                actual = sha256_file(cp)
                entry["actual_corrected_sha256"] = actual
                entry["hash_match"] = (actual == rec.get("corrected_gpkg_sha256"))
        report["nld"][str(year)] = entry

    # 既有 topology_check CSV（234 行：78 年 × 3 层）
    if topology_csv is not None:
        csv_path = Path(topology_csv)
        if not csv_path.is_file():
            raise RuntimeError(f"既有拓扑 CSV 不存在: {csv_path}")
        with csv_path.open(encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
        years = sorted({int(r["year"]) for r in rows if r.get("year", "").isdigit()})
        report["topology_csv"] = {
            "file": str(csv_path),
            "rows": len(rows),
            "years": [min(years), max(years)] if years else [],
            "levels": sorted({r.get("level") for r in rows}),
            "statuses": dict(Counter(r.get("audit_status") for r in rows)),
            "invalid_total": sum(int(r.get("invalid_geometries") or 0) for r in rows),
            "empty_total": sum(int(r.get("empty_geometries") or 0) for r in rows),
        }
    else:
        report["topology_csv"] = {"provided": False,
                                  "note": "未提供 --evidence-topology-csv，未核对既有 CSV"}

    # R1 验收汇总（只读摘要字段，不读任何凭据/会话文件）
    if r1_receipt is not None:
        receipt = Path(r1_receipt)
        if not receipt.is_file():
            raise RuntimeError(f"R1 验收汇总不存在: {receipt}")
        d = json.loads(receipt.read_text(encoding="utf-8"))
        report["r1_receipt"] = {
            "file": str(receipt),
            "schema": d.get("schema"),
            "ok": d.get("ok"),
            "years": d.get("years"),
            "readback_checks": d.get("readback_checks"),
            "database_sha256": d.get("database_sha256"),
        }
        checks_dir = receipt.parent / "checks"
        report["r1_receipt"]["checks_json_count"] = (
            len(list(checks_dir.glob("*.json"))) if checks_dir.is_dir() else 0)
    else:
        report["r1_receipt"] = {"provided": False,
                                "note": "未提供 --evidence-r1-receipt，未核对 R1 验收汇总"}

    # 实际生效源哈希抽样（含 1995 R2、2011 NLD、sample_years 各一例）
    for year in sorted(set(int(y) for y in sample_years)):
        eff = resolve_effective_source(year, cfg, index, verify_hash=True)
        report["effective_source_hashes"][str(year)] = {
            "status": eff["status"], "version": eff["version"], "basis": eff["basis"],
            "reason": eff["reason"], "path": eff["path"],
            "expected_sha256": eff["expected_sha256"],
            "actual_sha256": eff["actual_sha256"],
            "hash_match": (eff["expected_sha256"] == eff["actual_sha256"]
                           if eff["expected_sha256"] and eff["actual_sha256"] else None),
        }
    return report


def _sanitize_for_summary(obj):
    """供 605 的数据清单不得含绝对目录路径；替换为 <path-omitted>。"""
    import re
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in ("path", "file", "r1_dir", "r2_dir", "island_dir", "catalog", "graded_dir") \
                    or kl.endswith("_path") or kl.endswith("_file"):
                continue
            out[k] = _sanitize_for_summary(v)
        return out
    if isinstance(obj, list):
        return [_sanitize_for_summary(x) for x in obj]
    if isinstance(obj, Path):
        return obj.name
    if isinstance(obj, str):
        if re.match(r"^[A-Za-z]:[\\/]", obj) or obj.startswith("\\\\") or obj.startswith("/"):
            return "<path-omitted>"
        return re.sub(r"[A-Za-z]:[\\/][^\s\"'；;,]+", "<path-omitted>", obj)
    return obj


def set_low_priority():
    """Windows 下把当前进程设为 BELOW_NORMAL 优先级（单工低负荷）。"""
    if os.name != "nt":
        return None
    try:
        import ctypes
        import ctypes.wintypes as wt
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.SetPriorityClass.argtypes = [ctypes.c_void_p, wt.DWORD]
        kernel32.SetPriorityClass.restype = wt.BOOL
        BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
        return bool(kernel32.SetPriorityClass(
            kernel32.GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS))
    except Exception:  # noqa: BLE001
        return None


def build_alignment(cfg, index=None, out_dir=None):
    """逐一对齐既有已验收证据与实物 SHA，区分“完全重算”与“证据沿用”。

    返回 (rows, payload)。rows 供内部回执（可含路径）；payload 是供汇总的无路径摘要。
    """
    if index is None:
        index = load_source_index(cfg)
    rows = []
    for year in range(FIRST_YEAR, LAST_YEAR + 1):
        eff = resolve_effective_source(year, cfg, index, verify_hash=True)
        actual = eff.get("actual_sha256")
        expected = eff.get("expected_sha256")
        match = (actual == expected) if (actual and expected) else None
        full = False
        result_file = None
        if out_dir is not None:
            rp = Path(out_dir) / "years" / f"T{year}.json"
            if rp.is_file():
                try:
                    r = json.loads(rp.read_text(encoding="utf-8"))
                    if r.get("status", "verified") == "verified" \
                            and (r.get("source") or {}).get("sha256") == actual \
                            and r.get("levels"):
                        full = True
                        result_file = str(rp)
                except (OSError, ValueError):
                    pass
        if full:
            state = "full_recompute"
        elif eff.get("status") == "verified":
            state = "evidence_sha_aligned"
        else:
            state = "unverified"
        rows.append({
            "year": year, "group": "main" if year <= MAIN_YEAR_END else "2026_separate",
            "version": eff.get("version"), "source_status": eff.get("status"),
            "reason": eff.get("reason"), "path": eff.get("path"),
            "expected_sha256": expected, "actual_sha256": actual,
            "hash_match": match, "verification_state": state,
            "result_file": result_file,
        })
    counts = Counter(r["verification_state"] for r in rows)
    payload = {
        "schema": "ctamap.native-topology-alignment.v1",
        "generated_utc": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "scope": "1949—2025 主序列 + 2026 单列；既有已验收证据 ↔ 实物 SHA 逐年对齐",
        "note": "full_recompute=本工具已按实际生效源完整重算；evidence_sha_aligned=仅完成既有证据与实物 SHA 对齐、尚未重算",
        "counts": {"years": len(rows), "full_recompute": counts.get("full_recompute", 0),
                   "evidence_sha_aligned": counts.get("evidence_sha_aligned", 0),
                   "unverified": counts.get("unverified", 0),
                   "hash_match_true": sum(1 for r in rows if r["hash_match"] is True),
                   "hash_match_false": sum(1 for r in rows if r["hash_match"] is False)},
        # 无路径摘要（供 605 汇总数据清单用）
        "years": [{
            "year": r["year"], "group": r["group"], "version": r["version"],
            "source_status": r["source_status"], "hash_match": r["hash_match"],
            "actual_sha256": r["actual_sha256"], "expected_sha256": r["expected_sha256"],
            "verification_state": r["verification_state"],
        } for r in rows],
    }
    return rows, payload


# ---------------------------------------------------------------------------
# 几何解码与基础指标
# ---------------------------------------------------------------------------


def decode_gpkg_blob(blob):
    """解析 GeoPackage WKB；返回 (geom|None, reason|None)。"""
    if blob is None:
        return None, "null_geometry"
    b = bytes(blob)
    if len(b) < 8:
        return None, "short_blob"
    if b[:2] != b"GP" or b[2] != 0:
        return None, "bad_gpkg_header"
    flags = b[3]
    if flags & 0xE0:
        return None, "unsupported_empty_geometry_flag"
    if flags & 0x10:
        return None, "empty_geometry_flag"
    envelope = (flags >> 1) & 7
    sizes = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}
    if envelope not in sizes:
        return None, "bad_envelope_type"
    order = "little" if flags & 1 else "big"
    srs = int.from_bytes(b[4:8], order, signed=True)
    if srs != 4326:
        return None, f"unexpected_srs_{srs}"
    offset = 8 + sizes[envelope]
    if offset >= len(b):
        return None, "truncated_gpkg_blob"
    try:
        geom = swkb.loads(b[offset:])
    except Exception as exc:  # noqa: BLE001
        return None, f"wkb_parse_error:{type(exc).__name__}"
    return geom, None


def hole_count(geom):
    if geom is None or geom.is_empty:
        return 0
    gt = geom.geom_type
    if gt == "Polygon":
        return len(geom.interiors)
    if gt == "MultiPolygon":
        return sum(len(p.interiors) for p in geom.geoms)
    return 0


def part_count(geom):
    if geom is None or geom.is_empty:
        return 0
    if geom.geom_type == "MultiPolygon":
        return len(geom.geoms)
    if geom.geom_type == "Polygon":
        return 1
    return 0


def classify_by_semantics(code, name):
    """返回语义分类（争议/不统计/占位）；None 表示普通行。"""
    text = str(name or "")
    for token in NOT_COUNTED_TOKENS:
        if token in text:
            return "NOT_COUNTED"
    for token in DISPUTED_TOKENS:
        if token in text:
            return "LEGITIMATE_DISPUTED"
    if str(code or "").strip() in PLACEHOLDER_CODES:
        return "PLACEHOLDER"
    return None


def _finding(year, level, category, check, detail, **kw):
    rec = {
        "year": year, "level": level, "category": category, "check": check,
        "fid": kw.get("fid"), "code": kw.get("code"), "name": kw.get("name"),
        "parent_code": kw.get("parent_code"), "detail": detail,
        "value": kw.get("value"), "threshold": kw.get("threshold"),
    }
    return rec


# ---------------------------------------------------------------------------
# 单层/跨级核验
# ---------------------------------------------------------------------------


def _open_ro(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro&immutable=1"
    con = sqlite3.connect(uri, uri=True, timeout=30)
    con.execute("PRAGMA query_only = ON")
    con.execute("PRAGMA busy_timeout = 30000")
    return con


def _table_columns(cur, table):
    return {row[1]: row[2] for row in cur.execute(f'PRAGMA table_info("{table}")')}


def _load_level(cur, year, level, province_filter=None):
    """读取一层记录；返回 (records, meta)。record 含 geom/area/语义类别。"""
    meta = LEVEL_META[level]
    table = f"T{year}_{level}"
    cols = _table_columns(cur, table)
    if not cols:
        raise RuntimeError(f"缺少图层 {table}")
    code_col = meta["table_code"] if meta["table_code"] in cols else ("省级码" if "省级码" in cols else "区划码")
    name_col = meta["name"] if meta["name"] in cols else ("地名" if "地名" in cols else "省")
    parent_col = meta["parent_code"]
    if parent_col and parent_col not in cols:
        parent_col = None
    prov_col = "省级码" if "省级码" in cols else None

    selects = ["fid", "geom", f'"{code_col}"', f'"{name_col}"']
    if parent_col:
        selects.append(f'"{parent_col}"')
    if prov_col:
        selects.append(f'"{prov_col}"')
    sql = f"SELECT {', '.join(selects)} FROM \"{table}\""
    params = ()
    if province_filter and prov_col:
        sql += f' WHERE "{prov_col}" = ?'
        params = (str(province_filter),)

    records = []
    for row in cur.execute(sql, params):
        idx = 0
        fid = row[idx]; idx += 1
        blob = row[idx]; idx += 1
        code = row[idx]; idx += 1
        name = row[idx]; idx += 1
        parent = row[idx] if parent_col else None
        if parent_col:
            idx += 1
        prov = row[idx] if prov_col else None
        geom, reason = decode_gpkg_blob(blob)
        area = float(sarea(geom)) if geom is not None and not geom.is_empty else 0.0
        str_code = "" if code is None else str(code).strip()
        str_name = "" if name is None else str(name).strip()
        sem = classify_by_semantics(str_code, str_name)
        blob_hash = hashlib.sha256(bytes(blob)).hexdigest() if blob is not None else None
        records.append({
            "fid": fid, "code": str_code, "name": str_name,
            "parent_code": ("" if parent is None else str(parent).strip()),
            "province_code": ("" if prov is None else str(prov).strip()),
            "geom": geom, "decode_reason": reason, "area": area,
            "holes": hole_count(geom), "parts": part_count(geom),
            "semantic": sem, "blob_hash": blob_hash,
        })
    meta_out = {
        "table": table, "code_col": code_col, "name_col": name_col,
        "parent_col": parent_col, "prov_col": prov_col, "column_count": len(cols),
    }
    return records, meta_out


def _union_chunked(geoms, chunk=UNION_CHUNK):
    """分块并集：避免一次 union_all 巨型图层造成内存峰值。"""
    if not geoms:
        return None
    if len(geoms) == 1:
        return geoms[0]
    parts = [union_all(geoms[i:i + chunk]) for i in range(0, len(geoms), chunk)]
    while len(parts) > 1:
        parts = [union_all(parts[i:i + chunk]) for i in range(0, len(parts), chunk)]
    return parts[0]


def peak_rss_mb():
    """当前进程峰值常驻内存（MB）；平台不支持时返回 None。"""
    try:
        if os.name == "nt":
            import ctypes
            import ctypes.wintypes as wt

            class PMC(ctypes.Structure):
                _fields_ = [
                    ("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            kernel32 = ctypes.windll.kernel32
            k32 = kernel32.K32GetProcessMemoryInfo
            k32.argtypes = [wt.HANDLE, ctypes.POINTER(PMC), wt.DWORD]
            k32.restype = wt.BOOL
            kernel32.GetCurrentProcess.restype = wt.HANDLE
            pmc = PMC()
            pmc.cb = ctypes.sizeof(PMC)
            if k32(kernel32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
                return round(pmc.PeakWorkingSetSize / (1024 * 1024), 1)
        else:
            import resource
            return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    except Exception:  # noqa: BLE001
        return None
    return None


def audit_level(year, level, records, meta, findings):
    """单层检查；返回层级摘要（含 union 几何供跨级使用）。"""
    summary = {
        "level": level, "table": meta["table"], "features": len(records),
        "decoded": 0, "null_geometries": 0, "empty_geometries": 0,
        "invalid_geometries": 0, "zero_area": 0, "near_zero_area": 0,
        "out_of_bounds": 0, "holes_total": 0, "multipart": 0,
        "duplicate_geometry_groups": 0, "same_code_groups": 0,
        "overlap_pairs": 0, "overlap_area_deg2": 0.0,
        "max_pair_overlap_deg2": 0.0, "sum_area_deg2": 0.0,
        "union_area_deg2": 0.0, "net_overlap_deg2": 0.0,
        "placeholder_rows": 0, "disputed_rows": 0, "not_counted_rows": 0,
        "semantic_excluded_area_deg2": 0.0, "samples": defaultdict(list),
    }
    valid_records = []
    for r in records:
        sem = r["semantic"]
        if sem == "PLACEHOLDER":
            summary["placeholder_rows"] += 1
        elif sem == "LEGITIMATE_DISPUTED":
            summary["disputed_rows"] += 1
            summary["semantic_excluded_area_deg2"] += r["area"]
        elif sem == "NOT_COUNTED":
            summary["not_counted_rows"] += 1
            summary["semantic_excluded_area_deg2"] += r["area"]
        geom = r["geom"]
        if geom is None:
            summary["null_geometries"] += 1
            findings.append(_finding(
                year, level, "ERROR", "null_geometry",
                f"几何为空/解码失败: {r['decode_reason']}",
                fid=r["fid"], code=r["code"], name=r["name"],
            ))
            continue
        summary["decoded"] += 1
        if geom.is_empty:
            summary["empty_geometries"] += 1
            findings.append(_finding(year, level, "ERROR", "empty_geometry", "空面",
                                     fid=r["fid"], code=r["code"], name=r["name"]))
            continue
        valid_records.append(r)
        if r["area"] <= AREA_EPS_DEG2:
            summary["zero_area"] += 1
            cat = "MACHINE_NOISE" if r["area"] > 0 else "ERROR"
            findings.append(_finding(year, level, cat, "zero_area", f"面积={r['area']:.3e}",
                                     fid=r["fid"], code=r["code"], name=r["name"], value=r["area"]))
        elif r["area"] < SLIVER_MAX_DEG2:
            summary["near_zero_area"] += 1
            findings.append(_finding(year, level, "MACHINE_NOISE", "near_zero_area",
                                     f"近零面积={r['area']:.3e}",
                                     fid=r["fid"], code=r["code"], name=r["name"], value=r["area"]))
        if not is_valid(geom):
            summary["invalid_geometries"] += 1
            reason = is_valid_reason(geom)
            findings.append(_finding(year, level, "ERROR", "invalid_geometry", str(reason),
                                     fid=r["fid"], code=r["code"], name=r["name"]))
        minx, miny, maxx, maxy = geom.bounds
        if minx < BOUNDS[0] or miny < BOUNDS[1] or maxx > BOUNDS[2] or maxy > BOUNDS[3]:
            summary["out_of_bounds"] += 1
            findings.append(_finding(year, level, "ERROR", "out_of_bounds",
                                     f"bbox=({minx:.3f},{miny:.3f},{maxx:.3f},{maxy:.3f})",
                                     fid=r["fid"], code=r["code"], name=r["name"]))
        summary["holes_total"] += r["holes"]
        if r["parts"] > 1:
            summary["multipart"] += 1
        if r["holes"] > 0 and len(summary["samples"]["holes"]) < 10:
            summary["samples"]["holes"].append({"fid": r["fid"], "code": r["code"],
                                                 "name": r["name"], "holes": r["holes"]})

    geoms = [r["geom"] for r in valid_records]
    areas = np.asarray([r["area"] for r in valid_records], dtype=float)
    summary["sum_area_deg2"] = float(areas.sum()) if areas.size else 0.0

    # 重复几何（原始 GPKG blob 字节哈希，只比较解码有效者；避免重复序列化）
    geo_hash = defaultdict(list)
    for r in valid_records:
        h = r.get("blob_hash")
        if not h:
            continue
        geo_hash[h].append(r)
    for h, group in geo_hash.items():
        if len(group) > 1:
            summary["duplicate_geometry_groups"] += 1
            findings.append(_finding(
                year, level, "ERROR", "duplicate_geometry",
                f"同几何 {len(group)} 行: " + ", ".join(f"{x['code']}/{x['name']}" for x in group[:6]),
                fid=group[0]["fid"], code=group[0]["code"], name=group[0]["name"],
            ))

    # 同码多行（占位码与真实代码分开）
    code_groups = defaultdict(list)
    for r in records:
        code_groups[r["code"]].append(r)
    for code, group in code_groups.items():
        if len(group) <= 1:
            continue
        summary["same_code_groups"] += 1
        if code in PLACEHOLDER_CODES:
            cat = "PLACEHOLDER"
            detail = f"占位码 {code!r} 同码 {len(group)} 行（载体/未赋码，不计为错误）"
        else:
            cat = "SAME_CODE_MULTIROW"
            detail = f"真实码 {code!r} 同码 {len(group)} 行，需人工判读"
        findings.append(_finding(
            year, level, cat, "same_code_multirow", detail,
            code=code, name="/".join(x["name"] for x in group[:6]), value=len(group),
        ))

    # 同层重叠（STRtree 候选 + 小块精确相交，降低内存峰值）
    union_geom = _union_chunked(geoms) if geoms else None
    summary["union_area_deg2"] = float(union_geom.area) if union_geom is not None else 0.0
    summary["net_overlap_deg2"] = round(summary["sum_area_deg2"] - summary["union_area_deg2"], 10)
    if len(geoms) >= 2:
        tree = STRtree(geoms)
        pairs = tree.query(geoms)
        ii = np.asarray(pairs[0], dtype=int)
        jj = np.asarray(pairs[1], dtype=int)
        mask = ii < jj
        ii, jj = ii[mask], jj[mask]
        for start in range(0, len(ii), PAIR_CHUNK):
            a = ii[start:start + PAIR_CHUNK]
            b = jj[start:start + PAIR_CHUNK]
            inter = intersection([geoms[int(x)] for x in a], [geoms[int(x)] for x in b])
            ia = np.asarray(sarea(inter), dtype=float)
            for m in np.where(ia > OVERLAP_MIN_DEG2)[0]:
                x, y = int(a[m]), int(b[m])
                ov = float(ia[m])
                summary["overlap_pairs"] += 1
                summary["overlap_area_deg2"] += ov
                summary["max_pair_overlap_deg2"] = max(summary["max_pair_overlap_deg2"], ov)
                cat = "MACHINE_NOISE" if ov <= SLIVER_MAX_DEG2 else "ERROR"
                ra, rb = valid_records[x], valid_records[y]
                findings.append(_finding(
                    year, level, cat, "overlap",
                    f"重叠对 {ra['code']}/{ra['name']} × {rb['code']}/{rb['name']}",
                    fid=ra["fid"], code=ra["code"], name=ra["name"],
                    parent_code=rb["code"], value=round(ov, 10),
                    threshold=SLIVER_MAX_DEG2,
                ))
    summary["overlap_area_deg2"] = round(summary["overlap_area_deg2"], 10)
    summary["sum_area_deg2"] = round(summary["sum_area_deg2"], 10)
    summary["union_area_deg2"] = round(summary["union_area_deg2"], 10)
    summary["max_pair_overlap_deg2"] = round(summary["max_pair_overlap_deg2"], 10)
    summary["semantic_excluded_area_deg2"] = round(summary["semantic_excluded_area_deg2"], 10)
    summary["samples"] = dict(summary["samples"])
    return summary, union_geom, valid_records


CHILD_OUTSIDE_EVIDENCE_FIELDS = (
    "year", "level", "fid", "code", "name", "parent_code", "parent_code_used",
    "parent_scope", "legacy_branch", "legacy_point_gate_triggered",
    "legacy_finding_emitted", "legacy_outside_counted",
    "point_outside", "point_distance_deg", "point_relation",
    "polygon_within_parent", "polygon_outside_area_deg2",
    "outside_area_tolerance_deg2", "outside_evidence_class",
    "outside_evidence_detail", "recheck_reason",
    "independent_face_outside_witness", "legacy_point_gate_missed",
    "attribution_status", "geometry_only", "legal_attribution_assessed",
    "legacy_disposition_retained",
)


def classify_child_outside_evidence(child_geom, parent_geom, point=None,
                                    tolerance=OUTSIDE_AREA_TOL_DEG2):
    """几何证据：分离代表点位置、零面外、容差内非零、确认面外与拓扑异常。

    仅几何面积/距离证据，不等同法律或历史归属；attribution_status 固定为
    not_assessed_by_topology_detector，绝不输出 correct/valid/repaired。
    旧 representative_point 触发/旧 finding/旧 11 列 CSV 字段由调用方原样保留；
    本函数独立计算 polygon 关系，供所有子行（含点父内）使用。
    """
    res = {
        "point_outside": None,
        "point_distance_deg": None,
        "point_relation": "unknown",
        "polygon_within_parent": None,
        "polygon_outside_area_deg2": None,
        "outside_area_tolerance_deg2": tolerance,
        "outside_evidence_class": "topology_exception_recheck_required",
        "outside_evidence_detail": "",
        "recheck_reason": None,
        "attribution_status": "not_assessed_by_topology_detector",
        "geometry_only": True,
        "legal_attribution_assessed": False,
    }
    errors = []
    pt = point
    try:
        if pt is None:
            pt = child_geom.representative_point()
        covered = bool(parent_geom.covers(pt))
        point_outside = not covered
        point_distance = 0.0 if covered else float(parent_geom.distance(pt))
        res["point_outside"] = point_outside
        res["point_distance_deg"] = point_distance
        res["point_relation"] = "outside_parent_by_point" if point_outside else "inside_parent"
    except Exception as exc:  # GEOSException/TopologyException etc.
        errors.append(f"point:{type(exc).__name__}: {exc}")
    try:
        within = bool(parent_geom.covers(child_geom))
        res["polygon_within_parent"] = within
        area = 0.0 if within else float(child_geom.difference(parent_geom).area)
        res["polygon_outside_area_deg2"] = area
    except Exception as exc:
        errors.append(f"polygon:{type(exc).__name__}: {exc}")
        res["polygon_within_parent"] = None
        res["polygon_outside_area_deg2"] = None

    if errors:
        res["outside_evidence_class"] = "topology_exception_recheck_required"
        res["recheck_reason"] = "; ".join(errors)
        res["outside_evidence_detail"] = (
            f"几何证据计算异常，需复查（{res['recheck_reason']}）；"
            "不默认为正确；仅几何检查，不代表法律/历史归属；旧 finding/计数保留"
        )
        return res

    area = float(res["polygon_outside_area_deg2"])
    if area == 0.0:
        cls = "zero_polygon_outside_area"
        area_text = "面外面积=0（零面外）"
    elif area <= tolerance:
        cls = "nonzero_outside_area_within_tolerance"
        area_text = f"面外面积非零但在容差 {tolerance:.0e} 内（{area:.10f}）"
    else:
        cls = "area_outside_confirmed"
        area_text = f"面外面积 {area:.10f} > 容差 {tolerance:.0e}"
    if res["point_outside"]:
        pt_text = f"代表点在父外（点距 {res['point_distance_deg']:.3e} 度）"
    else:
        pt_text = "代表点在父内"
    res["outside_evidence_class"] = cls
    res["outside_evidence_detail"] = (
        f"{area_text}；{pt_text}；polygon_within_parent={res['polygon_within_parent']}；"
        "仅几何证据，不代表法律/历史归属；旧 finding/计数保留，未判定归属正确"
    )
    return res


def _child_outside_evidence_item(r, parent_code, parent_geom, parent_scope,
                                 legacy_branch, legacy_point_gate_triggered,
                                 legacy_finding_emitted, legacy_outside_counted,
                                 point=None):
    ev = classify_child_outside_evidence(r["geom"], parent_geom, point=point)
    area = ev["polygon_outside_area_deg2"]
    witness = bool(area is not None and area > ev["outside_area_tolerance_deg2"])
    item = {
        "fid": r["fid"], "code": r["code"], "name": r["name"],
        "parent_code": r.get("parent_code"),
        "parent_code_used": parent_code,
        "parent_scope": parent_scope,
        "legacy_branch": legacy_branch,
        "legacy_point_gate_triggered": bool(legacy_point_gate_triggered),
        "legacy_finding_emitted": bool(legacy_finding_emitted),
        "legacy_outside_counted": bool(legacy_outside_counted),
        "point_outside": ev["point_outside"],
        "point_distance_deg": ev["point_distance_deg"],
        "point_relation": ev["point_relation"],
        "polygon_within_parent": ev["polygon_within_parent"],
        "polygon_outside_area_deg2": area,
        "outside_area_tolerance_deg2": ev["outside_area_tolerance_deg2"],
        "outside_evidence_class": ev["outside_evidence_class"],
        "outside_evidence_detail": ev["outside_evidence_detail"],
        "recheck_reason": ev["recheck_reason"],
        "independent_face_outside_witness": witness,
        "legacy_point_gate_missed": bool((not legacy_point_gate_triggered) and witness),
        "attribution_status": "not_assessed_by_topology_detector",
        "geometry_only": True,
        "legal_attribution_assessed": False,
        "legacy_disposition_retained": True,
    }
    return ev, item


def audit_cross_level(year, level_summaries, unions, records_by_level, findings):
    """跨级：面积守恒、子层超出父级、父级聚合差、父级相对子级缝隙。

    小心巨型几何：面积差在阈值内时跳过 difference 计算，避免无谓的昂贵运算。
    """
    out = {}
    for child_level, parent_level in (("county", "prefecture"), ("prefecture", "province")):
        cu, pu = unions.get(child_level), unions.get(parent_level)
        key = f"{child_level}_vs_{parent_level}"
        if cu is None or pu is None:
            out[key] = {"available": False}
            continue
        delta = float(cu.area - pu.area)
        gap = outside = 0.0
        if abs(delta) > 1e-8:
            gap = float(pu.difference(cu).area)
            outside = float(cu.difference(pu).area)
        out[key] = {
            "available": True,
            "child_union_deg2": round(float(cu.area), 10),
            "parent_union_deg2": round(float(pu.area), 10),
            "child_minus_parent_union_deg2": round(delta, 10),
            "parent_gap_deg2": round(gap, 10),
            "child_outside_parent_deg2": round(outside, 10),
        }
        for metric, val in (("parent_gap_deg2", gap), ("child_outside_parent_deg2", outside)):
            if abs(val) > SIGNIFICANT_DEG2:
                findings.append(_finding(
                    year, child_level, "REVIEW_PARENT_GAP", "cross_level_area",
                    f"{key} {metric}={val:.6f} 平方度（超过 {SIGNIFICANT_DEG2}），需核对争议/不统计/飞地载体",
                    value=round(val, 10), threshold=SIGNIFICANT_DEG2,
                ))

    # 省级面（用于“直辖市/省直辖”这类无地级父码时的省级归属核验）
    province_by_code = defaultdict(list)
    for r in records_by_level.get("province", []):
        if r["geom"] is not None and not r["geom"].is_empty:
            province_by_code[r["code"]].append(r["geom"])
    province_unions = {code: _union_chunked(gl) if len(gl) > 1 else gl[0]
                       for code, gl in province_by_code.items()}

    # 语义排除载体（争议/不统计）：只作为缺口“可解释性”几何证据，不改变原始差额
    excluded_explainers = []
    for lv in LEVELS:
        for r in records_by_level.get(lv, []):
            if r.get("semantic") in ("LEGITIMATE_DISPUTED", "NOT_COUNTED"):
                g = r.get("geom")
                if g is not None and not g.is_empty:
                    excluded_explainers.append((lv, r))

    # 逐父码：子级代表点是否在父面内 + 子级面积和 vs 父面面积
    for child_level, parent_level in (("county", "prefecture"), ("prefecture", "province")):
        child_recs = records_by_level.get(child_level, [])
        parent_recs = records_by_level.get(parent_level, [])
        parent_by_code = defaultdict(list)
        for r in parent_recs:
            if r["code"] in PLACEHOLDER_CODES:
                continue  # 占位父码不建立巨型并集
            if r["geom"] is not None and not r["geom"].is_empty:
                parent_by_code[r["code"]].append(r["geom"])
        parent_unions = {}
        for code, gl in parent_by_code.items():
            parent_unions[code] = _union_chunked(gl) if len(gl) > 1 else gl[0]

        outside = 0
        no_parent = 0
        direct_province = 0
        agg_large = 0
        agg_explained = 0
        samples = []
        evidence_evaluated_count = 0
        evidence_class_counts = {
            "zero_polygon_outside_area": 0,
            "nonzero_outside_area_within_tolerance": 0,
            "area_outside_confirmed": 0,
            "topology_exception_recheck_required": 0,
        }
        evidence_items = []
        normal_point_outside_count = 0
        direct_province_outside_count = 0
        direct_province_evaluated_count = 0
        point_inside_area_outside_count = 0
        point_outside_area_outside_count = 0
        point_inside_nonzero_within_tol_count = 0
        point_inside_topology_exception_count = 0
        child_area_by_parent = defaultdict(float)
        child_geoms_by_parent = defaultdict(list)
        for r in child_recs:
            if r["geom"] is None or r["geom"].is_empty:
                continue
            pc = str(r["parent_code"] or "").strip()
            child_area_by_parent[pc] += r["area"]
            child_geoms_by_parent[pc].append(r["geom"])
            if pc in PLACEHOLDER_CODES or pc not in parent_unions:
                # 无地级父码（直辖市/省直辖）：核对是否落在本级省面内（旧计数/旧分支原样）
                prov_code = str(r.get("province_code") or "").strip()
                if pc in PLACEHOLDER_CODES and prov_code in province_unions:
                    prov_geom = province_unions[prov_code]
                    pt_prov = r["geom"].representative_point()
                    legacy_covered = prov_geom.covers(pt_prov)
                    if legacy_covered:
                        direct_province += 1
                        legacy_direct_outside_counted = False
                    else:
                        outside += 1
                        direct_province_outside_count += 1
                        legacy_direct_outside_counted = True
                    direct_province_evaluated_count += 1
                    ev, item = _child_outside_evidence_item(
                        r, prov_code, prov_geom, "province_direct_union", "direct_province",
                        legacy_point_gate_triggered=(not legacy_covered),
                        legacy_finding_emitted=False,
                        legacy_outside_counted=legacy_direct_outside_counted,
                        point=pt_prov,
                    )
                    evidence_evaluated_count += 1
                    evidence_class_counts[item["outside_evidence_class"]] += 1
                    if item["outside_evidence_class"] != "zero_polygon_outside_area" or item["point_outside"] or legacy_direct_outside_counted:
                        evidence_items.append(item)
                    if item["outside_evidence_class"] == "area_outside_confirmed":
                        if item["point_outside"]:
                            point_outside_area_outside_count += 1
                        else:
                            point_inside_area_outside_count += 1
                    elif item["outside_evidence_class"] == "nonzero_outside_area_within_tolerance" and not item["point_outside"]:
                        point_inside_nonzero_within_tol_count += 1
                    elif item["outside_evidence_class"] == "topology_exception_recheck_required" and not item["point_outside"]:
                        point_inside_topology_exception_count += 1
                else:
                    no_parent += 1
                continue
            parent_geom = parent_unions[pc]
            pt = r["geom"].representative_point()
            legacy_point_outside = not parent_geom.covers(pt)
            if legacy_point_outside:
                outside += 1
                normal_point_outside_count += 1
                sem = r["semantic"]
                cat = "ENCLAVE_OR_PARENT"
                if sem in ("LEGITIMATE_DISPUTED", "NOT_COUNTED", "PLACEHOLDER"):
                    cat = sem
                ev, item = _child_outside_evidence_item(
                    r, pc, parent_geom, "prefecture_parent_union", "prefecture_parent",
                    legacy_point_gate_triggered=True, legacy_finding_emitted=True,
                    legacy_outside_counted=True, point=pt,
                )
                evidence_evaluated_count += 1
                evidence_class_counts[item["outside_evidence_class"]] += 1
                evidence_items.append(item)
                if item["outside_evidence_class"] == "area_outside_confirmed":
                    point_outside_area_outside_count += 1
                # 旧 value/样本语义严格保留：仅前 50 个样本计算并写数值；异常时为 null，不崩溃
                out_area = None
                if len(samples) < 50 and ev["polygon_outside_area_deg2"] is not None:
                    out_area = round(float(ev["polygon_outside_area_deg2"]), 10)
                if len(samples) < 50:
                    samples.append({"fid": r["fid"], "code": r["code"], "name": r["name"],
                                    "parent_code": pc, "parent_semantic": sem,
                                    "outside_deg2": out_area})
                findings.append(_finding(
                    year, child_level, cat, "child_outside_parent",
                    f"代表点不在父级 {pc} 内{('（' + sem + '）') if sem else ''}",
                    fid=r["fid"], code=r["code"], name=r["name"], parent_code=pc,
                    value=out_area,
                ))
            else:
                # 旧门不触发：仍独立计算面外证据（覆盖 multipart 点父内但外片等错项），不改旧 finding/计数
                ev, item = _child_outside_evidence_item(
                    r, pc, parent_geom, "prefecture_parent_union", "prefecture_parent",
                    legacy_point_gate_triggered=False, legacy_finding_emitted=False,
                    legacy_outside_counted=False, point=pt,
                )
                evidence_evaluated_count += 1
                evidence_class_counts[item["outside_evidence_class"]] += 1
                if item["outside_evidence_class"] != "zero_polygon_outside_area" or item["point_outside"]:
                    evidence_items.append(item)
                if item["outside_evidence_class"] == "area_outside_confirmed":
                    if item["point_outside"]:
                        point_outside_area_outside_count += 1
                    else:
                        point_inside_area_outside_count += 1
                elif item["outside_evidence_class"] == "nonzero_outside_area_within_tolerance" and not item["point_outside"]:
                    point_inside_nonzero_within_tol_count += 1
                elif item["outside_evidence_class"] == "topology_exception_recheck_required" and not item["point_outside"]:
                    point_inside_topology_exception_count += 1
        for pc, child_sum in child_area_by_parent.items():
            if pc in PLACEHOLDER_CODES or pc not in parent_unions:
                continue
            parent_geom = parent_unions[pc]
            diff = child_sum - float(parent_geom.area)
            if abs(diff) <= SIGNIFICANT_DEG2:
                continue
            agg_large += 1
            # 实际几何相交核验：父面 − 子级并集 = 未分配缺口；检验是否恰被同一语义载体完整覆盖
            ch_geoms = child_geoms_by_parent.get(pc) or []
            ch_union = _union_chunked(ch_geoms) if ch_geoms else None
            gap_geom = parent_geom.difference(ch_union) if ch_union is not None else parent_geom
            gap_area = float(gap_geom.area)
            covered_by = []
            expl_geoms = []
            for lv, r in excluded_explainers:
                if r["geom"].intersects(gap_geom):
                    expl_geoms.append(r["geom"])
                    covered_by.append({
                        "level": lv, "code": r["code"], "name": r["name"],
                        "semantic": r["semantic"], "province_code": r["province_code"],
                        "area_deg2": round(float(r["area"]), 10),
                    })
            covered = 0.0
            residual = gap_area
            if expl_geoms:
                exp_union = _union_chunked(expl_geoms) if len(expl_geoms) > 1 else expl_geoms[0]
                covered = float(gap_geom.intersection(exp_union).area)
                residual = float(gap_geom.difference(exp_union).area)
            frac = (covered / gap_area) if gap_area > 0 else 0.0
            cats = {c["semantic"] for c in covered_by}
            explained = gap_area > 0 and frac >= 0.999 and residual <= max(1e-8, 1e-6 * gap_area)
            if explained:
                agg_explained += 1
                cat = "LEGITIMATE_DISPUTED" if "LEGITIMATE_DISPUTED" in cats else "NOT_COUNTED"
                carrier_text = ", ".join(
                    f"{c['level']}:{c['code']}/{c['name']}({c['semantic']},prov={c['province_code']})"
                    for c in covered_by[:3])
                detail = (f"父码 {pc} 子级面积和−父面={diff:.6f} 平方度；未分配缺口 {gap_area:.6f} "
                          f"由 {carrier_text} 覆盖 {frac:.3%}、残差 {residual:.2e}；保留原始差额")
            else:
                cat = "REVIEW_AGGREGATION"
                detail = (f"父码 {pc} 子级面积和−父面={diff:.6f} 平方度；缺口 {gap_area:.6f}，"
                          f"语义载体覆盖 {frac:.3%}、残差 {residual:.3e}，未完全解释")
            findings.append(_finding(
                year, child_level, cat, "parent_aggregation_gap", detail,
                code=pc, value=round(diff, 10), threshold=SIGNIFICANT_DEG2,
            ))
        outside_evidence = {
            "schema": "ctamap.native-topology.child-outside-evidence.v2",
            "tolerance_deg2": OUTSIDE_AREA_TOL_DEG2,
            "geometry_only_note": (
                "仅几何面积/点距证据；不代表法律/历史归属；attribution_status 固定 "
                "not_assessed_by_topology_detector，绝不输出 correct/valid/repaired"
            ),
            "legacy_outside_count": outside,
            "legacy_point_outside_prefecture_count": normal_point_outside_count,
            "legacy_direct_province_outside_count": direct_province_outside_count,
            "legacy_outside_count_reconciliation": bool(
                normal_point_outside_count + direct_province_outside_count == outside),
            "legacy_direct_province_count": direct_province,
            "direct_province_evaluated_count": direct_province_evaluated_count,
            "evidence_evaluated_count": evidence_evaluated_count,
            "evidence_class_counts": evidence_class_counts,
            "point_inside_area_outside_confirmed_count": point_inside_area_outside_count,
            "point_outside_area_outside_confirmed_count": point_outside_area_outside_count,
            "point_inside_nonzero_within_tolerance_count": point_inside_nonzero_within_tol_count,
            "point_inside_topology_exception_count": point_inside_topology_exception_count,
            "items": evidence_items,
        }
        out[f"{child_level}_parent_codes"] = {
            "outside_count": outside, "no_parent_count": no_parent,
            "direct_province_count": direct_province,
            "large_aggregation_groups": agg_large,
            "large_aggregation_explained_groups": agg_explained,
            "outside_samples": samples,
            "outside_evidence": outside_evidence,
        }
    return out


def _level_cache_key(year, level, province_filter, source_sha):
    raw = "|".join(str(x) for x in (
        CACHE_VERSION, year, level, province_filter or "all", source_sha,
        PAIR_CHUNK, UNION_CHUNK, OVERLAP_MIN_DEG2, SLIVER_MAX_DEG2, AREA_EPS_DEG2,
    ))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def audit_year(year, cfg, province_filter=None, tag="", index=None, source=None,
               cache_dir=None, force_cache=False):
    """单年全流程；要求生效源已通过哈希核验，结果落盘由调用方负责。

    分级缓存：每个 level 的摘要/发现/并集几何（WKB）可落盘到 cache_dir，若同源
    同年同范围同阈值重跑可在该层跳过并集与相交计算（断点续跑）。
    """
    eff = source if source is not None else resolve_effective_source(year, cfg, index)
    if eff.get("status") != "verified":
        raise RuntimeError(f"年份 {year} 生效源未通过核验（{eff.get('status')}）: {eff.get('reason')}")
    t0 = time.time()
    src_path = Path(eff["path"])
    actual_hash = eff.get("actual_sha256") or sha256_file(src_path)
    con = _open_ro(src_path)
    findings = []
    cache_dir = Path(cache_dir) if cache_dir else None
    cache_files = []
    try:
        cur = con.cursor()
        summaries = {}
        unions = {}
        recs = {}
        meta_by_level = {}
        timings = {}
        for level in LEVELS:
            t_level = time.time()
            records, meta = _load_level(cur, year, level, province_filter=province_filter)
            cache_hit = False
            cjson = cwkb = None
            if cache_dir is not None:
                key = _level_cache_key(year, level, province_filter, actual_hash)
                cjson = cache_dir / f"T{year}_{level}_{key}.json"
                cwkb = cache_dir / f"T{year}_{level}_{key}.union.wkb"
                if not force_cache and cjson.is_file() and cwkb.is_file():
                    try:
                        part = json.loads(cjson.read_text(encoding="utf-8"))
                        union_geom = swkb.loads(cwkb.read_bytes())
                        summary = part["summary"]
                        findings.extend(part.get("findings") or [])
                        valid = [r for r in records
                                 if r.get("geom") is not None and not r["geom"].is_empty]
                        cache_hit = True
                        print(f"[cache] {year} {level}", flush=True)
                    except (OSError, ValueError, KeyError):
                        cache_hit = False
            if not cache_hit:
                before = len(findings)
                summary, union_geom, valid = audit_level(year, level, records, meta, findings)
                if cache_dir is not None and cjson is not None:
                    cache_dir.mkdir(parents=True, exist_ok=True)
                    cjson.write_text(json.dumps({
                        "year": year, "level": level, "summary": summary,
                        "findings": findings[before:],
                    }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
                    if union_geom is not None:
                        cwkb.write_bytes(swkb.dumps(union_geom))
                    cache_files.extend([cjson, cwkb])
            summaries[level] = summary
            unions[level] = union_geom
            recs[level] = valid
            meta_by_level[level] = meta
            timings[level] = round(time.time() - t_level, 2)
        t_cross = time.time()
        cross = audit_cross_level(year, summaries, unions, recs, findings)
        timings["cross_level"] = round(time.time() - t_cross, 2)
    finally:
        con.close()

    categories = Counter(f["category"] for f in findings)
    result = {
        "year": year,
        "group": "main" if year <= MAIN_YEAR_END else "2026_separate",
        "tag": tag,
        "province_filter": province_filter,
        "source": {
            "path": eff["path"], "version": eff["version"], "basis": eff["basis"],
            "status": eff["status"], "size": src_path.stat().st_size, "sha256": actual_hash,
            "expected_sha256": eff.get("expected_sha256"),
            "source_gpkg_sha256_in_manifest": (eff["manifest"] or {}).get("source_gpkg_sha256"),
            "corrected_gpkg_sha256_in_manifest": (eff["manifest"] or {}).get("corrected_gpkg_sha256"),
        },
        "levels": summaries,
        "cross_level": cross,
        "finding_counts": dict(categories),
        "findings": findings,
        "chunks": {"pair": PAIR_CHUNK, "union": UNION_CHUNK},
        "timings": timings,
        "peak_rss_mb": peak_rss_mb(),
        "seconds": round(time.time() - t0, 2),
        "generated_utc": _dt.datetime.now(_dt.timezone.utc).isoformat(),
    }
    # 整年成功后清理该年的分级缓存（断点续跑文件；成果目录不长期驻留大几何）
    if cache_dir is not None:
        for cf in {c for c in cache_files if c is not None}:
            try:
                if cf.is_file():
                    cf.unlink()
            except OSError:
                pass
    return result


# ---------------------------------------------------------------------------
# 调度、断点、落盘
# ---------------------------------------------------------------------------


def parse_years(specs):
    years = set()
    for spec in specs:
        spec = spec.strip()
        if "-" in spec:
            a, b = spec.split("-", 1)
            years.update(range(int(a), int(b) + 1))
        else:
            years.add(int(spec))
    return sorted(y for y in years if FIRST_YEAR <= y <= LAST_YEAR)


def _atomic_write_bytes(path, data):
    path = Path(path)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{time.time_ns()}")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return path


def _atomic_write_text(path, text, encoding="utf-8"):
    return _atomic_write_bytes(path, text.encode(encoding))


def _atomic_write_report_json(path, payload):
    return _atomic_write_text(
        path, json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )


def _csv_bytes(fieldnames, rows):
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8-sig")


def _iter_finding_rows(results):
    for res in results:
        for f in res.get("findings") or []:
            yield f


def _iter_child_outside_rows(results):
    for res in results:
        year = res.get("year")
        cross = res.get("cross_level") or {}
        for key, section in cross.items():
            if not key.endswith("_parent_codes") or not isinstance(section, dict):
                continue
            child_level = key[: -len("_parent_codes")]
            for item in ((section.get("outside_evidence") or {}).get("items") or []):
                row = dict(item)
                row["year"] = year
                row["level"] = child_level
                yield row


def write_child_outside_evidence_csv(out_dir, results):
    """侧车 CSV：旧 findings.csv 严格保持原 11 列，新证据/错项独立落盘（原子写）。"""
    path = Path(out_dir) / "child_outside_evidence.csv"
    data = _csv_bytes(CHILD_OUTSIDE_EVIDENCE_FIELDS, _iter_child_outside_rows(results))
    return _atomic_write_bytes(path, data)


def write_findings_csv(out_dir, results):
    path = Path(out_dir) / "findings.csv"
    data = _csv_bytes(FINDING_FIELDS, _iter_finding_rows(results))
    _atomic_write_bytes(path, data)
    write_child_outside_evidence_csv(out_dir, results)
    return path


def build_summary_bytes(results, evidence):
    per_year = []
    for r in results:
        levels = r.get("levels") or {}
        per_year.append({
            "year": r["year"], "group": r.get("group"), "status": r.get("status", "verified"),
            "source_version": (r.get("source") or {}).get("version"),
            "source_sha256": (r.get("source") or {}).get("sha256"),
            "finding_counts": r.get("finding_counts", {}), "seconds": r.get("seconds"),
            "peak_rss_mb": r.get("peak_rss_mb"),
            "levels": {lv: {
                "features": s["features"], "invalid": s["invalid_geometries"],
                "empty": s["empty_geometries"], "zero_area": s["zero_area"],
                "overlap_pairs": s["overlap_pairs"],
                "net_overlap_deg2": s["net_overlap_deg2"],
                "sum_area_deg2": s["sum_area_deg2"], "union_area_deg2": s["union_area_deg2"],
            } for lv, s in levels.items()},
        })
    unverified = [r["year"] for r in results if r.get("status", "verified") != "verified"]
    payload = {
        "schema": "ctamap.native-topology-audit.v1",
        "generated_utc": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "scope": "1949—2025 主序列 + 2026 单列；实际生效源（R1/R2/NLD）独立核验",
        "method": "SQLite mode=ro&immutable=1；GPKG WKB→Shapely；STRtree 相交；逐层/跨级面积守恒；只标注不修复",
        "thresholds": {
            "overlap_min_deg2": OVERLAP_MIN_DEG2, "sliver_max_deg2": SLIVER_MAX_DEG2,
            "area_eps_deg2": AREA_EPS_DEG2, "significant_deg2": SIGNIFICANT_DEG2,
        },
        # 供 605 的汇总数据清单：不得含本机绝对目录路径（净化）
        "evidence_recheck": _sanitize_for_summary(evidence),
        "unverified_years": unverified,
        "years_completed": sum(1 for r in results if r.get("status", "verified") == "verified"),
        "years": per_year,
    }
    if isinstance(evidence, dict) and isinstance(evidence.get("publish_gate"), dict):
        payload["publish_gate"] = _sanitize_for_summary(evidence["publish_gate"])
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")


def write_summary(out_dir, results, evidence):
    path = Path(out_dir) / "summary.json"
    return _atomic_write_bytes(path, build_summary_bytes(results, evidence))


def commit_summary_outputs(out_dir, results, evidence, include_csv=True):
    """原子提交 summary + findings + r2 sidecar；任一失败回滚已替换文件。"""
    out_dir = Path(out_dir)
    targets = [(out_dir / "summary.json", build_summary_bytes(results, evidence))]
    if include_csv:
        targets.append((out_dir / "findings.csv", _csv_bytes(FINDING_FIELDS, _iter_finding_rows(results))))
        targets.append((out_dir / "child_outside_evidence.csv",
                        _csv_bytes(CHILD_OUTSIDE_EVIDENCE_FIELDS, _iter_child_outside_rows(results))))
    backups = {path: (path.read_bytes() if path.is_file() else None) for path, _ in targets}
    completed = []
    try:
        for path, data in targets:
            _atomic_write_bytes(path, data)
            completed.append(path)
    except Exception:
        for path in reversed(completed):
            old = backups[path]
            try:
                if old is None:
                    if path.exists():
                        path.unlink()
                else:
                    _atomic_write_bytes(path, old)
            except OSError:
                pass
        raise
    return [p.name for p, _ in targets]


def _write_error_diagnostic(out_dir, kind, payload):
    err_dir = Path(out_dir) / "errors"
    err_dir.mkdir(parents=True, exist_ok=True)
    path = err_dir / "last_error.json"
    doc = {
        "schema": "ctamap.native-topology.error-diagnostic.v1",
        "kind": kind,
        "generated_utc": _dt.datetime.now(_dt.timezone.utc).isoformat(),
    }
    doc.update(payload)
    _atomic_write_text(path, json.dumps(doc, ensure_ascii=False, indent=2, default=str) + "\n",
                       encoding="utf-8")
    return path


def _file_state_hashes(out_dir, names):
    out = {}
    for name in names:
        p = Path(out_dir) / name
        if p.is_file():
            data = p.read_bytes()
            out[name] = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    return out


def _expected_source_for_year(year, cfg, index):
    eff = resolve_effective_source(year, cfg, index, verify_hash=False)
    expected = eff.get("expected_sha256") or eff.get("actual_sha256")
    if not expected or eff.get("status") in ("missing", "unverified"):
        return None
    return {"version": eff.get("version"), "sha256": expected, "status": eff.get("status")}


def _report_scope_compatible(report, year, tag, province_filter, group, expected):
    if not isinstance(report, dict) or expected is None:
        return False
    source = report.get("source") or {}
    return (
        report.get("year") == year
        and report.get("group") == group
        and report.get("status", "verified") == "verified"
        and report.get("tag") == tag
        and report.get("province_filter") == province_filter
        and isinstance(report.get("levels"), dict)
        and bool(report.get("levels"))
        and source.get("version") == expected["version"]
        and source.get("sha256") == expected["sha256"]
    )


def preflight_existing_compatibility(out_dir, requested_years, *, tag, province_filter,
                                      force, source_lookup):
    years_dir = Path(out_dir) / "years"
    conflicts = []
    incompatible = []
    if not years_dir.is_dir():
        return {"conflicts": conflicts, "incompatible": incompatible}
    existing = []
    for p in sorted(years_dir.glob("T*.json")):
        stem = p.stem
        if not (stem.startswith("T") and len(stem) == 5 and stem[1:].isdigit()):
            continue
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if r.get("status", "verified") != "verified":
            continue
        existing.append((int(stem[1:]), r, p))
    if province_filter is None:
        tags = {str(r.get("tag", "")) for _, r, _ in existing if r.get("province_filter") is None}
        if tags and tags != {str(tag)}:
            conflicts.append({"scope": "out_dir_national_tag_mismatch",
                              "existing_national_tags": sorted(tags),
                              "requested_tag": tag})
    for y in requested_years:
        suffix = f"_p{province_filter}" if province_filter else ""
        ypath = years_dir / f"T{y}{suffix}.json"
        if not ypath.is_file() or force:
            continue
        try:
            prev = json.loads(ypath.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if prev.get("status", "verified") != "verified":
            continue
        group = "main" if y <= MAIN_YEAR_END else "2026_separate"
        if prev.get("tag") != tag or prev.get("province_filter") != province_filter \
                or prev.get("group") != group:
            conflicts.append({"year": y, "report": ypath.as_posix(),
                              "existing_tag": prev.get("tag"),
                              "existing_province_filter": prev.get("province_filter"),
                              "existing_group": prev.get("group"),
                              "requested_tag": tag,
                              "requested_province_filter": province_filter})
    if province_filter is None:
        for y, r, p in existing:
            if r.get("province_filter") is not None:
                continue
            if str(r.get("tag", "")) != str(tag):
                continue
            group = "main" if y <= MAIN_YEAR_END else "2026_separate"
            replace_allowed = bool(force and y in requested_years)
            if r.get("group") != group:
                if not replace_allowed:
                    incompatible.append({"year": y, "path": p.as_posix(),
                                         "reason": "group_mismatch",
                                         "report_group": r.get("group"),
                                         "expected_group": group})
                continue
            expected = source_lookup(y)
            src = r.get("source") or {}
            if expected is None:
                if not replace_allowed:
                    incompatible.append({"year": y, "path": p.as_posix(),
                                         "reason": "expected_source_lock_unavailable"})
                continue
            if src.get("version") != expected["version"] or src.get("sha256") != expected["sha256"]:
                if not replace_allowed:
                    incompatible.append({
                        "year": y, "path": p.as_posix(),
                        "reason": "source_version_or_sha_mismatch",
                        "report_source_version": src.get("version"),
                        "report_source_sha256": src.get("sha256"),
                        "expected": expected,
                    })
    return {"conflicts": conflicts, "incompatible": incompatible}


def merge_compatible_year_results(out_dir, current_results, *, tag, province_filter,
                                  source_lookup, years=None):
    """Merge current batch with compatible existing year reports in out_dir.

    Never silently drops existing verified reports whose source version/lock is
    incompatible: those are reported in incompatible_existing so caller refuses
    to rewrite old summary/findings/sidecar.
    """
    years_dir = Path(out_dir) / "years"
    merged = {}
    included_existing = []
    skipped_existing = []
    incompatible_existing = []
    existing_national_tags = set()
    if province_filter is None:
        for y in (years or range(FIRST_YEAR, LAST_YEAR + 1)):
            p = years_dir / f"T{y}.json"
            if not p.is_file():
                continue
            try:
                r = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                skipped_existing.append({"year": y, "reason": "unreadable"})
                continue
            expected = source_lookup(y)
            group = "main" if y <= MAIN_YEAR_END else "2026_separate"
            if r.get("status", "verified") == "verified" and r.get("province_filter") is None:
                existing_national_tags.add(str(r.get("tag", "")))
                if str(r.get("tag", "")) != str(tag):
                    skipped_existing.append({"year": y, "reason": "different_tag",
                                             "report_tag": r.get("tag")})
                    continue
                if r.get("group") != group:
                    incompatible_existing.append({"year": y, "reason": "group_mismatch",
                                                  "report_group": r.get("group"),
                                                  "expected_group": group})
                    continue
                src = r.get("source") or {}
                if expected is None or src.get("version") != expected["version"] \
                        or src.get("sha256") != expected["sha256"]:
                    incompatible_existing.append({
                        "year": y, "reason": "source_version_or_sha_mismatch",
                        "report_source_version": src.get("version"),
                        "report_source_sha256": src.get("sha256"),
                        "expected": expected,
                    })
                    continue
                if _report_scope_compatible(r, y, tag, province_filter, group, expected):
                    merged[y] = r
                    included_existing.append(y)
                else:
                    incompatible_existing.append({"year": y, "reason": "scope_or_status_mismatch"})
            else:
                skipped_existing.append({"year": y, "reason": "not_verified_or_scope",
                                         "report_status": r.get("status"),
                                         "report_province_filter": r.get("province_filter")})
    for r in current_results:
        if isinstance(r, dict) and isinstance(r.get("year"), int):
            merged[r["year"]] = r
    ordered = [merged[y] for y in sorted(merged)]
    mixed_tags = sorted({t for t in existing_national_tags if t != str(tag)})
    return ordered, {
        "policy": "merge compatible verified year reports from same out_dir/tag/province_filter/group/source-lock",
        "included_existing_years": included_existing,
        "skipped_existing": skipped_existing,
        "incompatible_existing": incompatible_existing,
        "mixed_national_tags_present": mixed_tags,
        "current_batch_years": sorted({r["year"] for r in current_results
                                       if isinstance(r, dict) and isinstance(r.get("year"), int)}),
        "merged_years": sorted(merged),
    }


def _read_stable_sha256(path):
    """Read actual file bytes from one fd; return sha + pre/post fstat stability evidence."""
    with open(path, "rb") as fh:
        st_before = os.fstat(fh.fileno())
        h = hashlib.sha256()
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
        st_after = os.fstat(fh.fileno())
    stable = (
        st_before.st_dev == st_after.st_dev
        and st_before.st_ino == st_after.st_ino
        and st_before.st_size == st_after.st_size
        and st_before.st_mtime_ns == st_after.st_mtime_ns
    )
    return h.hexdigest(), {
        "same_fd_read": True,
        "stat_stable_during_read": bool(stable),
        "pre_size": int(st_before.st_size),
        "post_size": int(st_after.st_size),
        "pre_mtime_ns": int(st_before.st_mtime_ns),
        "post_mtime_ns": int(st_after.st_mtime_ns),
    }


def _verify_actual_source_for_publish(year, cfg, index, report, expected):
    """Current-source acceptance: actual file size + stable-fd real SHA read.

    No cross-call/process lock reuse. One publish call reads and hashes each
    year's actual current source once; source_files_read_this_run is true only
    after that real read.
    """
    if expected is None:
        return False, {"year": year, "reason": "expected_source_lock_unavailable"}
    eff = resolve_effective_source(year, cfg, index, verify_hash=False)
    if eff.get("status") in ("missing", "unverified") or not eff.get("path"):
        return False, {"year": year, "reason": "expected_effective_source_unavailable",
                       "source_status": eff.get("status"), "source_reason": eff.get("reason")}
    path = Path(eff["path"])
    if not path.is_file():
        return False, {"year": year, "reason": "actual_source_file_missing",
                       "path": path.as_posix(), "expected": expected}
    st = path.stat()
    size = st.st_size
    src = report.get("source") or {}
    report_size = src.get("size")
    if not isinstance(report_size, int) or isinstance(report_size, bool) or report_size <= 0:
        return False, {"year": year, "reason": "report_source_size_missing_or_nonpositive",
                       "actual_size": size, "report_source_size": report_size,
                       "path": path.as_posix(), "expected": expected}
    if size <= 0 or size != report_size:
        return False, {"year": year, "reason": "actual_source_size_conflict",
                       "actual_size": size, "report_source_size": report_size,
                       "path": path.as_posix(), "expected": expected}
    actual_sha, read_evidence = _read_stable_sha256(path)
    if not read_evidence["stat_stable_during_read"]:
        return False, {"year": year, "reason": "actual_source_changed_during_read",
                       "source_read": True, "actual_size": size,
                       "read_evidence": read_evidence, "path": path.as_posix()}
    if actual_sha != expected["sha256"]:
        return False, {"year": year, "reason": "actual_source_sha256_conflict",
                       "source_read": True, "actual_size": size, "actual_sha256": actual_sha,
                       "expected_sha256": expected["sha256"],
                       "read_evidence": read_evidence, "path": path.as_posix()}
    return True, {
        "verification": "full_file_size_and_sha256_verified_this_publish_call",
        "source_read": True,
        "actual_size": size, "actual_sha256": actual_sha,
        "read_evidence": read_evidence, "path": path.as_posix(),
    }


def _validate_78_reports(out_dir, cfg, index, *, tag):
    out_dir = Path(out_dir)
    years_dir = out_dir / "years"
    expected_years = list(range(FIRST_YEAR, LAST_YEAR + 1))
    results, report_sha, problems = [], {}, []
    for y in expected_years:
        p = years_dir / f"T{y}.json"
        group = "main" if y <= MAIN_YEAR_END else "2026_separate"
        if not p.is_file():
            problems.append({"year": y, "reason": "missing_report"})
            continue
        try:
            raw = p.read_bytes()
            r = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError) as exc:
            problems.append({"year": y, "reason": f"unreadable:{exc}"})
            continue
        expected = _expected_source_for_year(y, cfg, index)
        if not _report_scope_compatible(r, y, tag, None, group, expected):
            problems.append({
                "year": y, "reason": "scope_tag_group_or_declared_source_lock_mismatch",
                "report_group": r.get("group"), "report_tag": r.get("tag"),
                "report_province_filter": r.get("province_filter"),
                "report_status": r.get("status"),
                "report_source_version": (r.get("source") or {}).get("version"),
                "report_source_sha256": (r.get("source") or {}).get("sha256"),
                "expected": expected,
            })
            continue
        results.append(r)
        report_sha[str(y)] = hashlib.sha256(raw).hexdigest()
    return results, report_sha, problems, expected_years


def publish_locked_77_plus_1(out_dir, cfg, index, *, tag, no_csv=False):
    """Publish 77+1 national summary as CURRENT-SOURCE VERIFIED.

    Requires actual same-year source file size and SHA verification by reading
    the actual file in this publish call. No cross-call/process lock reuse.
    Strictly rejects 0-byte, missing, size-conflicting or sha-conflicting
    current sources.
    """
    out_dir = Path(out_dir)
    results, report_sha, problems, expected_years = _validate_78_reports(out_dir, cfg, index, tag=tag)
    verified_files = {}
    source_read_count = 0
    if not problems:
        for r in results:
            y = r["year"]
            expected = _expected_source_for_year(y, cfg, index)
            ok, detail = _verify_actual_source_for_publish(y, cfg, index, r, expected)
            if detail.get("source_read"):
                source_read_count += 1
            if not ok:
                problems.append(detail)
            else:
                verified_files[str(y)] = detail
    if problems or len(results) != len(expected_years):
        return {"publish_status": "refused", "required_years": len(expected_years),
                "valid_reports": len(results) if not problems else 0,
                "historical_report_replay": False, "current_source_verified": False,
                "source_files_read_this_run": bool(source_read_count),
                "source_files_read_count": source_read_count,
                "archive_source_verification": "actual_file_size_and_sha256_required",
                "problems": problems or [{"reason": "incomplete"}]}
    evidence = {
        "publish_gate": {
            "mode": "explicit_publish_summary_current_source_verified_77_plus_1",
            "required_years": 78, "main_years": 77, "separate_2026": 1,
            "tag": tag, "province_filter": None,
            "historical_report_replay": False,
            "current_source_verified": True,
            "source_files_read_this_run": True,
            "source_verification": "full_file_size_and_sha256_verified_this_publish_call",
            "source_files_read_count": source_read_count,
            "report_sha256": report_sha,
            "source_sha256": {str(r["year"]): verified_files[str(r["year"])]["actual_sha256"]
                              for r in results},
            "verified_source_files": verified_files,
        }
    }
    try:
        commit_summary_outputs(out_dir, results, evidence, include_csv=not no_csv)
    except Exception as exc:
        return {"publish_status": "publish_commit_failed_rolled_back",
                "historical_report_replay": False, "current_source_verified": False,
                "error_type": type(exc).__name__, "error": str(exc),
                "rollback_attempted": True}
    return {"publish_status": "published_77_plus_1", "required_years": 78,
            "published_years": len(results),
            "historical_report_replay": False,
            "current_source_verified": True,
            "source_files_read_this_run": source_read_count == 78,
            "source_files_read_count": source_read_count,
            "main_years": sum(1 for r in results if r.get("group") == "main"),
            "separate_2026": sum(1 for r in results if r.get("group") == "2026_separate"),
            "summary": str(out_dir / "summary.json"),
            "findings_csv": str(out_dir / "findings.csv"),
            "child_outside_evidence_csv": str(out_dir / "child_outside_evidence.csv")}


def replay_historical_77_plus_1(out_dir, cfg, index, *, tag, no_csv=False):
    """Explicit HISTORICAL REPORT REPLAY aggregation/recovery of 77+1 reports.

    Does not open or hash current source files and explicitly does not claim
    current-source verification. Summary/receipt label mode historical replay.
    """
    out_dir = Path(out_dir)
    results, report_sha, problems, expected_years = _validate_78_reports(out_dir, cfg, index, tag=tag)
    if problems or len(results) != len(expected_years):
        return {"publish_status": "refused", "required_years": len(expected_years),
                "valid_reports": len(results),
                "historical_report_replay": True, "current_source_verified": False,
                "source_files_read_this_run": False, "source_files_read_count": 0,
                "problems": problems or [{"reason": "incomplete"}]}
    evidence = {
        "publish_gate": {
            "mode": "historical_report_replay_77_plus_1_no_current_source_verification",
            "required_years": 78, "main_years": 77, "separate_2026": 1,
            "tag": tag, "province_filter": None,
            "historical_report_replay": True,
            "current_source_verified": False,
            "source_files_read_this_run": False,
            "source_files_read_count": 0,
            "reports_replayed": 78,
            "report_sha256": report_sha,
            "declared_source_sha256_from_reports": {
                str(r["year"]): (r.get("source") or {}).get("sha256") for r in results
            },
            "note": "纯历史年报聚合/恢复；本次未读取或校验当前源文件；不得作为当前源已核或新公开验收。",
        }
    }
    try:
        commit_summary_outputs(out_dir, results, evidence, include_csv=not no_csv)
    except Exception as exc:
        return {"publish_status": "publish_commit_failed_rolled_back",
                "historical_report_replay": True, "current_source_verified": False,
                "source_files_read_this_run": False,
                "error_type": type(exc).__name__, "error": str(exc),
                "rollback_attempted": True}
    return {"publish_status": "historical_report_replay_77_plus_1",
            "replay_status": "historical_report_replay_77_plus_1",
            "required_years": 78, "published_years": len(results),
            "historical_report_replay": True,
            "current_source_verified": False,
            "source_files_read_this_run": False,
            "source_files_read_count": 0,
            "main_years": sum(1 for r in results if r.get("group") == "main"),
            "separate_2026": sum(1 for r in results if r.get("group") == "2026_separate"),
            "summary": str(out_dir / "summary.json"),
            "findings_csv": str(out_dir / "findings.csv"),
            "child_outside_evidence_csv": str(out_dir / "child_outside_evidence.csv")}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=None,
                    help=f"成果目录（必须显式给出或设 {OUT_ENV}；不写死本机绝对路径）")
    ap.add_argument("--years", nargs="*", default=[], help="年份或区间，如 1995 2011-2013；不填则用 --plan 查看")
    ap.add_argument("--province", default=None, help="只审某省级代码（如 110000 北京）；留空为全国")
    ap.add_argument("--tag", default="", help="本次打样/全量标记，写入结果")
    ap.add_argument("--verify-evidence", action="store_true", help="仅核实既有证据与哈希，不跑拓扑")
    ap.add_argument("--plan", action="store_true", help="只打印实际生效源解析计划，不执行")
    ap.add_argument("--force", action="store_true", help="忽略已完成断点，强制重跑指定年份")
    ap.add_argument("--no-level-cache", action="store_true", help="禁用分级缓存（断点续跑）")
    ap.add_argument("--no-csv", action="store_true", help="不重建 findings.csv/child_outside_evidence.csv")
    ap.add_argument("--publish-summary", action="store_true",
                    help="当前源验收发布：校验同年度实际源文件 size+SHA（仅复用本进程已核锁）后原子发布完整 77+1 汇总")
    ap.add_argument("--replay-historical-summary", action="store_true",
                    help="纯历史报告回放/恢复：只聚合既有 77+1 年报，不读不核当前源，summary/回执明确标注历史重放")
    ap.add_argument("--evidence-topology-csv", default=os.environ.get("CTAMAP_EVIDENCE_TOPOLOGY_CSV") or None,
                    help="既有 topology_check CSV 路径（显式或 CTAMAP_EVIDENCE_TOPOLOGY_CSV）")
    ap.add_argument("--evidence-r1-receipt", default=os.environ.get("CTAMAP_EVIDENCE_R1_RECEIPT") or None,
                    help="R1 验收汇总 JSON 路径（显式或 CTAMAP_EVIDENCE_R1_RECEIPT）")
    ap.add_argument("--alignment", action="store_true",
                    help="仅做既有证据与实物 SHA 逐年对齐（区分完全重算/证据沿用）")
    ap.add_argument("--low-priority", action="store_true", help="Windows 下以 BELOW_NORMAL 低优先级运行")
    args = ap.parse_args(argv)
    if args.low_priority:
        set_low_priority()

    cfg = paths_config()
    out_arg = args.out or (Path(os.environ[OUT_ENV]) if os.environ.get(OUT_ENV) else None)
    if out_arg is None:
        ap.error(f"必须用 --out 或环境变量 {OUT_ENV} 显式指定成果目录")
    out_dir = Path(out_arg).resolve()
    years_dir = out_dir / "years"
    evidence_path = out_dir / "evidence_recheck.json"
    out_dir.mkdir(parents=True, exist_ok=True)
    years_dir.mkdir(parents=True, exist_ok=True)
    index = load_source_index(cfg)

    if args.publish_summary and args.replay_historical_summary:
        ap.error("--publish-summary 与 --replay-historical-summary 不能同时使用（当前源验收 vs 历史报告重放）")
    if args.publish_summary or args.replay_historical_summary:
        if args.replay_historical_summary:
            result = replay_historical_77_plus_1(out_dir, cfg, index, tag=args.tag, no_csv=args.no_csv)
            ok_status = "historical_report_replay_77_plus_1"
            diag_kind = "historical_replay_refused"
        else:
            result = publish_locked_77_plus_1(out_dir, cfg, index, tag=args.tag, no_csv=args.no_csv)
            ok_status = "published_77_plus_1"
            diag_kind = "publish_summary_refused"
        if result["publish_status"] != ok_status:
            diag = _write_error_diagnostic(out_dir, diag_kind,
                                           {"tag": args.tag, "result": result})
            result["error_diagnostic"] = diag.as_posix()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result["publish_status"] == ok_status:
            return 0
        return 1 if result["publish_status"] == "publish_commit_failed_rolled_back" else 3

    if args.alignment:
        rows, payload = build_alignment(cfg, index=index, out_dir=out_dir)
        _atomic_write_text(out_dir / "alignment_sha.json",
                           json.dumps({**payload, "rows": rows}, ensure_ascii=False, indent=2),
                           encoding="utf-8")
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=[
            "year", "group", "version", "source_status", "hash_match",
            "expected_sha256", "actual_sha256", "verification_state"])
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k) for k in writer.fieldnames})
        _atomic_write_bytes(out_dir / "alignment_sha.csv", buf.getvalue().encode("utf-8-sig"))
        print(json.dumps({
            "alignment": str(out_dir / "alignment_sha.json"),
            "alignment_csv": str(out_dir / "alignment_sha.csv"),
            "counts": payload["counts"],
        }, ensure_ascii=False, indent=2))
        return 0

    if args.verify_evidence:
        if not args.evidence_topology_csv or not args.evidence_r1_receipt:
            ap.error("--verify-evidence 需显式提供 --evidence-topology-csv 与 --evidence-r1-receipt（或对应环境变量）")
        evidence = verify_evidence(cfg, index=index,
                                   topology_csv=args.evidence_topology_csv,
                                   r1_receipt=args.evidence_r1_receipt)
        _atomic_write_text(evidence_path, json.dumps(evidence, ensure_ascii=False, indent=2),
                           encoding="utf-8")
        print(json.dumps({
            "evidence_recheck": str(evidence_path),
            "r1_years": evidence["r1_manifest"].get("year_count"),
            "csv_rows": evidence["topology_csv"].get("rows"),
            "nld_years": len(evidence["nld"]),
            "effective_hash_checks": {k: v.get("hash_match")
                                      for k, v in evidence["effective_source_hashes"].items()},
        }, ensure_ascii=False, indent=2))
        return 0

    years = parse_years(args.years) if args.years else []
    if args.plan or not years:
        plan = []
        for y in years or list(range(FIRST_YEAR, LAST_YEAR + 1)):
            eff = resolve_effective_source(y, cfg, index, verify_hash=False)
            plan.append({
                "year": y, "group": "main" if y <= MAIN_YEAR_END else "2026_separate",
                "status": eff["status"], "version": eff["version"], "path": eff["path"],
                "basis": eff["basis"], "reason": eff["reason"],
            })
        _atomic_write_text(out_dir / "source_plan.json",
                           json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
        by_ver = Counter(p["version"] for p in plan)
        by_st = Counter(p["status"] for p in plan)
        print(json.dumps({
            "plan_file": str(out_dir / "source_plan.json"),
            "year_count": len(plan), "versions": dict(by_ver), "statuses": dict(by_st),
            "sample": plan[:3] + (plan[-2:] if len(plan) > 3 else []),
        }, ensure_ascii=False, indent=2))
        return 0

    # 1) preflight existing reports: scope/tag conflicts or wrong version/source lock must not be dropped silently.
    pre = preflight_existing_compatibility(
        out_dir, years, tag=args.tag, province_filter=args.province, force=args.force,
        source_lookup=lambda yy: _expected_source_for_year(yy, cfg, index))
    if pre["conflicts"]:
        diag = _write_error_diagnostic(out_dir, "conflicting_year_scope", {
            "conflicts": pre["conflicts"], "requested_years": years,
            "tag": args.tag, "province": args.province,
            "old_reports_and_index_preserved": True,
        })
        print(json.dumps({"status": "refused_conflicting_year_scope",
                          "conflicts": pre["conflicts"],
                          "old_reports_and_index_preserved": True,
                          "error_diagnostic": diag.as_posix()}, ensure_ascii=False, indent=2))
        return 3
    if pre["incompatible"]:
        diag = _write_error_diagnostic(out_dir, "incompatible_existing_report_preserved", {
            "incompatible_existing": pre["incompatible"], "requested_years": years,
            "tag": args.tag, "province": args.province,
            "old_reports_and_index_preserved": True,
        })
        print(json.dumps({"status": "refused_incompatible_existing_report",
                          "incompatible_existing": pre["incompatible"],
                          "old_reports_and_index_preserved": True,
                          "error_diagnostic": diag.as_posix()}, ensure_ascii=False, indent=2))
        return 4

    # 2) resolve all requested sources (hash verified) BEFORE any write; any unverified -> fail closed, keep old files.
    eff_by_year = {}
    unverified = []
    for y in years:
        eff = resolve_effective_source(y, cfg, index, verify_hash=True)
        eff_by_year[y] = eff
        if eff.get("status") != "verified":
            suffix = f"_p{args.province}" if args.province else ""
            yp = years_dir / f"T{y}{suffix}.json"
            existing_verified = False
            if yp.is_file():
                try:
                    prev = json.loads(yp.read_text(encoding="utf-8"))
                    existing_verified = prev.get("status", "verified") == "verified"
                except (OSError, ValueError):
                    pass
            unverified.append({
                "year": y, "status": eff.get("status"), "reason": eff.get("reason"),
                "source_path": eff.get("path"),
                "source_version": eff.get("version"),
                "expected_sha256": eff.get("expected_sha256"),
                "actual_sha256": eff.get("actual_sha256"),
                "existing_verified_report": existing_verified,
            })
    if unverified:
        preserved = _file_state_hashes(out_dir, ("summary.json", "findings.csv", "child_outside_evidence.csv"))
        diag = _write_error_diagnostic(out_dir, "unverified_batch_preserved", {
            "unverified": unverified, "requested_years": years,
            "tag": args.tag, "province": args.province,
            "old_index_or_sidecar_preserved": preserved,
            "year_reports_preserved": True, "stub_written": False,
        })
        reasons = "; ".join(f"{u['year']}: {u['reason']}" for u in unverified)
        print(json.dumps({
            "status": "unverified_batch_preserved",
            "unverified_years": [u["year"] for u in unverified],
            "unverified": unverified,
            "reason": reasons,
            "old_index_and_sidecar_preserved": True,
            "old_year_reports_preserved": True,
            "stub_written": False,
            "error_diagnostic": diag.as_posix(),
        }, ensure_ascii=False, indent=2))
        return 2

    evidence = verify_evidence(cfg, index=index,
                               topology_csv=args.evidence_topology_csv,
                               r1_receipt=args.evidence_r1_receipt)

    results = []
    current_year = None
    try:
        for y in years:
            current_year = y
            eff = eff_by_year[y]
            suffix = f"_p{args.province}" if args.province else ""
            ypath = years_dir / f"T{y}{suffix}.json"
            group = "main" if y <= MAIN_YEAR_END else "2026_separate"
            if ypath.is_file() and not args.force:
                try:
                    prev = json.loads(ypath.read_text(encoding="utf-8"))
                    psrc = prev.get("source") or {}
                    if (prev.get("status", "verified") == "verified"
                            and psrc.get("sha256") == eff["actual_sha256"]
                            and psrc.get("version") == eff["version"]
                            and prev.get("tag") == args.tag
                            and prev.get("province_filter") == args.province
                            and prev.get("group") == group):
                        print(f"[skip] {y}: 已完成且源哈希未变 -> {ypath}", flush=True)
                        results.append(prev)
                        continue
                except (OSError, ValueError, KeyError):
                    pass
            print(f"[run ] {y} province={args.province or 'all'} ...", flush=True)
            res = audit_year(y, cfg, province_filter=args.province, tag=args.tag, index=index,
                             source=eff,
                             cache_dir=(out_dir / ".cache") if not args.no_level_cache else None,
                             force_cache=args.force)
            _atomic_write_report_json(ypath, res)
            results.append(res)
            print(f"[ done] {y}: {res['seconds']}s peak_rss={res.get('peak_rss_mb')}MB "
                  f"findings={dict(Counter(f['category'] for f in res['findings']))}", flush=True)
    except Exception as exc:
        diag = _write_error_diagnostic(out_dir, "year_audit_exception_index_preserved", {
            "failed_year": current_year, "error_type": type(exc).__name__, "error": str(exc),
            "requested_years": years, "tag": args.tag, "province": args.province,
            "old_index_and_sidecar_preserved": True,
            "completed_year_reports_kept_recoverable": True,
        })
        print(json.dumps({
            "status": "year_audit_exception_index_preserved",
            "failed_year": current_year, "error": f"{type(exc).__name__}: {exc}",
            "old_index_and_sidecar_preserved": True,
            "error_diagnostic": diag.as_posix(),
        }, ensure_ascii=False, indent=2))
        print(f"[ERROR] {current_year}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 1

    if args.province is not None:
        _atomic_write_text(out_dir / f"evidence_recheck_p{args.province}.json",
                           json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({
            "scope_note": "province-scoped run updates only this scope's per-year report/evidence; out-level national summary/findings/sidecar untouched",
            "year_reports": [str(years_dir / f"T{y}_p{args.province}.json") for y in years],
        }, ensure_ascii=False, indent=2))
        return 0

    merged_results, merge_meta = merge_compatible_year_results(
        out_dir, results, tag=args.tag, province_filter=None,
        source_lookup=lambda yy: _expected_source_for_year(yy, cfg, index))
    if merge_meta.get("incompatible_existing") or merge_meta.get("mixed_national_tags_present"):
        diag = _write_error_diagnostic(out_dir, "merge_compatibility_refused_index_preserved", {
            "merge": merge_meta, "tag": args.tag, "requested_years": years,
            "old_index_and_sidecar_preserved": True,
        })
        print(json.dumps({
            "status": "refused_merge_compatibility", "merge": merge_meta,
            "old_index_and_sidecar_preserved": True,
            "error_diagnostic": diag.as_posix(),
        }, ensure_ascii=False, indent=2))
        return 3 if merge_meta.get("mixed_national_tags_present") else 4

    try:
        commit_summary_outputs(out_dir, merged_results, evidence, include_csv=not args.no_csv)
        _atomic_write_text(evidence_path, json.dumps(evidence, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    except Exception as exc:
        diag = _write_error_diagnostic(out_dir, "summary_commit_failed_rolled_back", {
            "error_type": type(exc).__name__, "error": str(exc),
            "tag": args.tag, "rollback_attempted": True,
        })
        print(json.dumps({
            "status": "summary_commit_failed_rolled_back",
            "error": f"{type(exc).__name__}: {exc}", "rollback_attempted": True,
            "error_diagnostic": diag.as_posix(),
        }, ensure_ascii=False, indent=2))
        print(f"[ERROR] summary commit failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 1

    print(json.dumps({
        "out": str(out_dir), "years": len(results),
        "summary_years": len(merged_results),
        "merged_years": merge_meta.get("merged_years", []),
        "merge": merge_meta,
        "summary": str(out_dir / "summary.json"),
        "findings_csv": str(out_dir / "findings.csv"),
        "child_outside_evidence_csv": str(out_dir / "child_outside_evidence.csv"),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
