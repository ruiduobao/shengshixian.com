#!/usr/bin/env python3
"""CTAmap 1949—1990 省/地/县边界“直线段”只读审计（WGS84 大地线米制、NumPy 矢量化、流式、按年分层落盘）。

本文件是 qa/audit_straight_edges.py（sha256 f5e48688…bfa313）的**独立米制返工版**，
运行在隔离目录，不改动原文件/原测试/原 scan 产物。

旧版（f5e4868）的计量缺陷（本版唯一被替换的部分）：
  * `_seg_lengths_m` 用“逐边中纬度 + 两个常数比例因子”近似；`_project_m` 又用“整环平均
    纬度恒定 cos”的等距圆柱平面算**端点弦长与横向偏离**。两套尺度混用（弧长走逐边尺度、
    弦长走整环尺度），chord/arc 可以 > 1：旧版 1949 年 straightness>1 共 2806 条、最大
    1.17993。且把大地线直边算成“有弓形偏离”（485 km 弦在 40°N 上约 1628 m）。
    实测：新疆巩哈县 1949 长边 Geod(WGS84) = 485776.968 m，旧版 483977.894 m（差 1799 m）；
    42 年官方参考（temporal/official42_edges_fullcoords.csv）同段 = 485776.97 m。

本版全程统一到 WGS84 椭球大地线：
  * 每段长度 / 端点弦长 / 包围盒对角 = `pyproj.Geod(ellps='WGS84').inv` 测地线距离；
  * 转折角 = 相邻两段在顶点处的**几何连续性**：入段在该顶点的反方位 +180° 与出段的
    前方位之差（不是 az12[i]-az12[i-1]，否则大地线固有的子午线收敛会被算成折弯：
    40°N 上 40 km 约 0.23°、485 km 约 2.8°）；
  * 横向偏离 / 沿弦推进 = 球面 cross-track / along-track（半径取 WGS84 长半轴，**球面近似**；
    0–5 km 偏移、≤500 km 弦上实测误差 < 0.15 m，远小于 50 m 判据）。超出端点区间时改用
    真实端点测地线距离；候选横向偏离落在阈值 ±max(5m,0.15×阈值) 内时做**二次精算**
    （沿弦三分搜索真实最近点距离）。
  * chord ≤ arc 由测地线三角不等式**数学保证**，straightness ∈ (0,1]；不做任何裁剪。

算法与旧版一致（六类原因、优先级去重、保护提示、逐要素摘要、环序、CSV/GeoJSON 字段）：
  LONG_SINGLE_SEGMENT / COLLINEAR_RUN / NEAR_STRAIGHT_CHORD /
  CLOSURE_CROSSING_LONG_STRAIGHT / RING_CLOSURE_SUSPECT / SHORT_ANOMALY_SALIENT。
  每条 >= --min-single-km 的原始单段必定输出（不因分类被丢弃）；折返（沿弦推进非单调）
  一律不报。

索引语义：`start_index`/`end_index` 是**去重后分析数组**的 0 基顶点下标（与 GeoJSON 顶点
序列一致）；`src_start_index`/`src_end_index` 是**原始环坐标**（已去闭合重复点）的 0 基
下标，可直接与 temporal 参考的 `seg_index` 对账。`ring_vertex_count` 为去重后顶点数，
`ring_raw_vertex_count` 为原始顶点数。

去重：默认 `--dedupe-min-m 0`（只去掉**完全相同的连续重复点**与末尾闭合点）。设为 >0 时
先用度阈值粗筛候选对，再逐对 `Geod` 确认距离 < 阈值才丢点（绝不凭角度阈值直接丢）；
去重后不足 3 点时不静默跳过，而记账 `skip_reason=too_few_vertices` 并保留原始顶点数。

保护：源按 GPKG_MANIFEST.json 逐项 SHA/bytes 校验，fail-closed；校验不过的年份整年记
unverified 并跳过（`--allow-unverified` 仅用于开发试跑且必须带 --tag）；绝不写源件。
不硬编码任何本机盘符路径（一切经 CLI 或环境变量显式给出）；无伪造身份字段。

输出（写入 --out）：
  T{year}_{level}.features.jsonl / .candidates.jsonl / .candidates.csv / .suspects.geojson
  T{year}_{level}.coverage.json（含 metric 标识、阈值、metric_violations、逐产物 SHA256）
  _run_report.json / _sha_cache.json
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import hashlib
import importlib.util
import json
import math
import os
import shutil
import sys
import time
from pathlib import Path

import numpy as np
from pyproj import Geod

ENV_MANIFEST = "CTAMAP_MANIFEST_PATH"
ENV_R1_DIR = "CTAMAP_R1_GPKG_DIR"
ENV_B_DIR = "CTAMAP_GPKG_B_BACKUP_DIR"
ENV_C_DIR = "CTAMAP_GPKG_C_BACKUP_DIR"
ENV_OUT = "CTAMAP_STRAIGHT_EDGES_OUT"
ENV_LEGACY = "CTAMAP_LEGACY_MODULE"

SCHEMA = "ctamap.straight-edges.v1"
METRIC = "wgs84_geod_inv_geodesic"

REASONS = (
    "LONG_SINGLE_SEGMENT",
    "COLLINEAR_RUN",
    "NEAR_STRAIGHT_CHORD",
    "CLOSURE_CROSSING_LONG_STRAIGHT",
    "RING_CLOSURE_SUSPECT",
    "SHORT_ANOMALY_SALIENT",
)
REASON_PRIORITY = {
    "RING_CLOSURE_SUSPECT": 100,
    "CLOSURE_CROSSING_LONG_STRAIGHT": 90,
    "LONG_SINGLE_SEGMENT": 80,
    "COLLINEAR_RUN": 70,
    "NEAR_STRAIGHT_CHORD": 60,
    "SHORT_ANOMALY_SALIENT": 50,
}

# 仅用于“局部度量平面”的 RDP 预筛与展示；任何长度/角度判据都不用这两个常数。
M_PER_DEG_LON_EQ = 111319.4907932736
M_PER_DEG_LAT = 110574.0
_A_EQ = 6378137.0  # WGS84 长半轴（cross-track/along-track 球面近似半径）

CANDIDATE_FIELDS = (
    "schema", "year", "level", "fid", "code", "name", "parent_code",
    "province_code", "diji_code", "semantic",
    "source_path", "source_file_sha256", "geom_sha256",
    "part", "ring_type", "ring_index", "start_index", "end_index", "vertex_span",
    "start_lon", "start_lat", "end_lon", "end_lat",
    "length_m", "length_deg", "straightness", "max_dev_m",
    "ring_perimeter_m", "ring_max_segment_m", "ring_vertex_count",
    "ring_closed", "closure_seam", "closure_crossing",
    "turn_deg_start", "turn_deg_end", "ring_turn_max_deg",
    "seg_count", "collinear_ratio_ring", "legacy_ratio_ring",
    "reason", "reason_detail", "severity", "threshold",
    "protection_hint", "needs_source_and_visual_review", "review_note",
    # 返工新增（追加，不改既有列序）
    "metric", "length_kind", "chord_m", "arc_m",
    "src_start_index", "src_end_index", "ring_raw_vertex_count",
)

SUMMARY_FIELDS = (
    "schema", "year", "level", "fid", "code", "name", "parent_code",
    "province_code", "diji_code", "semantic", "geom_sha256",
    "geom_type", "decode_reason", "part_count", "ring_count",
    "vertex_count", "ring_perimeter_m_max", "max_segment_m", "max_segment_start_index",
    "max_straight_m", "max_straight_reason", "max_straight_start_index",
    "max_straight_closure_crossing", "candidate_count",
    "legacy_available", "legacy_status", "legacy_longest_chain_deg", "legacy_collinear_ratio",
    "bbox_diag_m", "evaluated",
    "metric", "vertex_raw_count",
)

DEFAULTS = {
    "min_single_km": 5.0,
    "min_collinear_km": 10.0,
    "min_chord_km": 5.0,
    "min_chord_ratio": 0.99,
    "collinear_turn_deg": 1.0,
    "rdp_dev_m": 50.0,
    "run_dev_m": 50.0,
    "collinear_min_segs": 4,
    "single_isolation_ratio": 1.5,
    "corner_turn_deg": 20.0,
    "closure_turn_deg": 30.0,
    "geojson_min_km": 10.0,
    "short_salient_km": 2.0,
    "short_salient_diag_ratio": 0.35,
    "dedupe_min_m": 0.0,
}

REVIEW_NOTE = ("几何度量线索（只提示复核）：不直接判为错误、不自动修改几何；"
               "须结合原始来源、地形/水系/国界依据与视觉复核。")

_GEOD = None


def _geod():
    """进程内单例 Geod(WGS84)。"""
    global _GEOD
    if _GEOD is None:
        _GEOD = Geod(ellps="WGS84")
    return _GEOD


def _load_legacy(path=None):
    """按显式路径加载 qa/audit_native_topology.py（只读 import）。

    不硬编码本机盘符：路径来自 --legacy-module 或 CTAMAP_LEGACY_MODULE；未给出时
    依次尝试本脚本目录、目录上一级同名文件；都找不到就 fail-fast。
    """
    cands = []
    if path:
        cands.append(Path(path))
    hint = os.environ.get(ENV_LEGACY)
    if hint:
        cands.append(Path(hint))
    here = Path(__file__).resolve().parent
    cands.append(here / "audit_native_topology.py")
    cands.append(here.parent / "audit_native_topology.py")
    for cand in cands:
        if cand.is_file():
            spec = importlib.util.spec_from_file_location(
                "ctamap_legacy_native_topology", str(cand))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise SystemExit(
        "无法定位 qa/audit_native_topology.py（读取/解码约定复用失败）；"
        "请用 --legacy-module 或环境变量 " + ENV_LEGACY + " 显式给出路径。"
        "已尝试：" + "；".join(str(c) for c in cands))


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def utc_now():
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path, chunk=4 * 1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def _load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def _write_json_atomic(path, doc):
    """原子写 JSON：唯一 tmp 名 + 重试；同步盘句柄偶发占用时兜底直写。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(8):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                time.sleep(0.15 * (attempt + 1))
        path.write_text(text, encoding="utf-8")
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def parse_years(spec):
    years = []
    for token in str(spec).replace(",", " ").split():
        if "-" in token:
            a, b = token.split("-", 1)
            years.extend(range(int(a), int(b) + 1))
        elif token:
            years.append(int(token))
    out = sorted(set(years))
    bad = [y for y in out if not (1949 <= y <= 1990)]
    if bad:
        raise SystemExit(f"本工具只审 1949—1990（越界年份：{bad}）")
    return out


# ---------------------------------------------------------------------------
# 源解析：manifest + 候选 + SHA（fail-closed）
# ---------------------------------------------------------------------------


def load_manifest(path):
    doc = _load_json(path, None)
    if not isinstance(doc, dict) or not isinstance(doc.get("years"), list):
        raise SystemExit(f"GPKG_MANIFEST 无法解析或缺 years：{path}")
    by_year = {}
    for entry in doc["years"]:
        try:
            by_year[int(entry["year"])] = entry
        except Exception:  # noqa: BLE001
            continue
    return {"path": str(path), "doc": doc, "by_year": by_year}


def candidate_paths(year, r1_dir, b_dir, c_dir):
    cands = [Path(r1_dir) / f"T{year}.gpkg"]
    if year <= 1979:
        cands.append(Path(b_dir) / f"T{year}.gpkg")
    else:
        cands.extend(sorted(Path(c_dir).glob(f"T{year}__*.gpkg")))
    return cands


def resolve_source(year, manifest, cfg, sha_cache, allow_unverified=False):
    base = {"year": year, "status": "unverified", "path": None, "sha256": None,
            "expected_sha256": None, "expected_bytes": None, "basis": None,
            "candidates": [], "notes": []}
    entry = manifest["by_year"].get(year)
    if entry is None:
        base["notes"].append("manifest 缺该年条目")
        if allow_unverified:
            base["status"] = "forced"
        return base
    expected_sha = str(entry.get("sha256") or "")
    expected_bytes = int(entry.get("bytes") or 0)
    base["expected_sha256"] = expected_sha or None
    base["expected_bytes"] = expected_bytes or None
    for cand in candidate_paths(year, cfg["r1_dir"], cfg["b_dir"], cfg["c_dir"]):
        rec = {"path": str(cand), "exists": cand.is_file()}
        if not rec["exists"]:
            rec["verdict"] = "missing"
            base["candidates"].append(rec)
            continue
        try:
            size = cand.stat().st_size
            rec["bytes"] = size
            if expected_bytes and size != expected_bytes:
                rec["verdict"] = "bytes_mismatch"
                base["candidates"].append(rec)
                continue
            sha = _cached_sha(cand, sha_cache, expected_sha)
            rec["sha256"] = sha
            if expected_sha and sha != expected_sha:
                rec["verdict"] = "sha_mismatch"
                base["candidates"].append(rec)
                continue
            rec["verdict"] = "match"
            base["candidates"].append(rec)
            base.update({"status": "verified", "path": str(cand), "sha256": sha,
                         "basis": "manifest_sha256+bytes"})
            return base
        except Exception as exc:  # noqa: BLE001
            rec["verdict"] = f"error:{type(exc).__name__}"
            base["candidates"].append(rec)
    base["notes"].append("全部候选均未通过 manifest SHA/bytes 校验")
    if allow_unverified:
        for cand in candidate_paths(year, cfg["r1_dir"], cfg["b_dir"], cfg["c_dir"]):
            if cand.is_file():
                base.update({"status": "forced", "path": str(cand),
                             "basis": "forced_unverified"})
                break
    return base


def _cached_sha(path, sha_cache, expected_sha=None):
    """取文件 SHA；缓存仅存/复用与 manifest 期望一致（即已核验）的条目。"""
    key = str(Path(path).resolve())
    st = Path(path).stat()
    rec = sha_cache.get(key)
    if isinstance(rec, dict) and expected_sha and rec.get("sha256") == expected_sha \
            and rec.get("bytes") == st.st_size and rec.get("mtime_ns") == st.st_mtime_ns:
        return rec["sha256"]
    digest = sha256_file(path)
    if expected_sha and digest == expected_sha:
        sha_cache[key] = {"bytes": st.st_size, "mtime_ns": st.st_mtime_ns,
                          "sha256": digest}
    return digest


# ---------------------------------------------------------------------------
# 环坐标整理：闭合点 / 精确重复点 / （可选）米制近重复点
# ---------------------------------------------------------------------------


def _ring_coords(ring):
    """环坐标 -> float64 (n,2)，仅去掉末尾闭合重复点；不合并任何近重复点。"""
    try:
        arr = np.asarray(ring.coords, dtype=np.float64)
    except Exception:  # noqa: BLE001
        return None
    if arr.ndim != 2 or arr.shape[1] < 2 or arr.shape[0] < 3:
        return None
    arr = np.ascontiguousarray(arr[:, :2])
    n = arr.shape[0]
    while n >= 2 and np.all(arr[n - 1] == arr[0]):
        n -= 1
    if n < 3:
        return None
    return np.ascontiguousarray(arr[:n])


def _dedupe_keep(arr, dedupe_min_m):
    """保留掩码：默认只去掉“与前一保留点完全相同”的顶点（精确判定，零风险）。

    dedupe_min_m > 0 时：先用保守度阈值挑候选对，再逐对 `Geod.inv` 确认距离
    < dedupe_min_m 才丢点（绝不凭角度阈值直接丢，也不会丢微环或非重复源点）。
    """
    n = arr.shape[0]
    keep = np.ones(n, dtype=bool)
    if n < 3:
        return keep
    if dedupe_min_m <= 0:
        step = np.max(np.abs(arr - np.roll(arr, 1, axis=0)), axis=1)
        keep[step == 0.0] = False   # 与前一顶点完全相同（含闭合缝处的同点）
        return keep
    eps_deg = dedupe_min_m / 111000.0 * 1.2 + 1e-15
    for _ in range(4):
        idx = np.flatnonzero(keep)
        if idx.size < 3:
            break
        cur = arr[idx]
        nxt = np.roll(cur, -1, axis=0)
        d_deg = np.hypot(nxt[:, 0] - cur[:, 0], nxt[:, 1] - cur[:, 1])
        cand = np.flatnonzero(d_deg <= eps_deg)
        if cand.size == 0:
            break
        dist = np.asarray(_geod().inv(cur[cand, 0], cur[cand, 1],
                                      nxt[cand, 0], nxt[cand, 1])[2], dtype=np.float64)
        drop_local = cand[dist < dedupe_min_m]
        if drop_local.size == 0:
            break
        targets = set()
        for c in drop_local.tolist():
            j = (c + 1) % idx.size
            targets.add(int(idx[j]) if j != 0 else int(idx[c]))
        keep[list(targets)] = False
        if np.count_nonzero(keep) < 3:
            break
    return keep


def _ring_arrays_indexed(ring, dedupe_min_m=DEFAULTS["dedupe_min_m"]):
    """环 -> (arr, src_idx, raw_n) 或 None。

    arr     去重后顶点 (n,2)；
    src_idx 长度 n 的 int64，arr[j] 即原始环（已去闭合重复点）的 src_idx[j] 号顶点；
    raw_n   原始环顶点数（已去闭合重复点）。
    """
    raw = _ring_coords(ring)
    if raw is None:
        return None
    raw_n = int(raw.shape[0])
    keep = _dedupe_keep(raw, float(dedupe_min_m))
    arr = np.ascontiguousarray(raw[keep])
    src_idx = np.flatnonzero(keep).astype(np.int64)
    if arr.shape[0] < 3:
        return None
    return arr, src_idx, raw_n


def _ring_arrays(ring, dedupe_min_m=DEFAULTS["dedupe_min_m"]):
    """兼容旧签名：只返回去重后顶点数组（>=3 点），否则 None。"""
    got = _ring_arrays_indexed(ring, dedupe_min_m)
    return None if got is None else got[0]


# ---------------------------------------------------------------------------
# 大地线基础量
# ---------------------------------------------------------------------------


def _project_m(lon, lat):
    """局部等距圆柱“度量平面”，**仅**用于 RDP 选点预筛（任何判据都不用它）。

    恒定 cos(环内平均纬度) 单一尺度、经度先减 lon0。它不保持大地线为直线（485 km 弦在
    40°N 上弓形约 1628 m），所以只用比阈值更严的容差做“多留点”的预筛，真值一律再用
    大地线量复核。
    """
    lon0 = float(lon[0])
    lat0 = float(lat.mean())
    scale = math.cos(math.radians(lat0))
    if not math.isfinite(scale) or scale < 1e-9:
        scale = 1e-9
    xm = (lon - lon0) * (M_PER_DEG_LON_EQ * scale)
    ym = (lat - lat0) * M_PER_DEG_LAT
    return xm, ym


def _segment_geodesics(lon, lat):
    """闭合环逐段大地线：(az12, az21, seg_m)，同一批 Geod.inv。"""
    n = lon.shape[0]
    nxt = np.roll(np.arange(n), -1)
    az12, az21, dist = _geod().inv(lon, lat, lon[nxt], lat[nxt])
    return (np.asarray(az12, dtype=np.float64),
            np.asarray(az21, dtype=np.float64),
            np.asarray(dist, dtype=np.float64))


def _seg_lengths_m(lon, lat):
    """逐段 WGS84 测地线长度（米）。签名与旧版一致，语义改为真值。"""
    return _segment_geodesics(lon, lat)[2]


def _geod_len(a_lon, a_lat, b_lon, b_lat):
    """两点 WGS84 测地线长度（米）；标量/数组按 broadcast_arrays 显式对齐。"""
    alo, ala, blo, bla = np.broadcast_arrays(
        np.asarray(a_lon, dtype=np.float64), np.asarray(a_lat, dtype=np.float64),
        np.asarray(b_lon, dtype=np.float64), np.asarray(b_lat, dtype=np.float64))
    return np.asarray(_geod().inv(alo, ala, blo, bla)[2], dtype=np.float64)


def _turn_degrees(az12, az21):
    """逐顶点“偏离直行”转角（0=直行，180=折返），含顶点 0 的跨缝转角。

    取入段在**本顶点**的反方位 az21[i-1]+180°（几何上真正“继续往前”的方向）与出段
    前方位 az12[i] 之差，避免把大地线固有的子午线收敛算成折弯。
    """
    n = az12.shape[0]
    prev = np.roll(az21, 1) + 180.0
    d = (az12 - prev + 180.0) % 360.0 - 180.0
    out = np.abs(d)
    out[(az12 == 0.0) & (az21 == 0.0)] = 0.0   # 退化零长段
    return np.where(np.isfinite(out), out, 0.0)


def _signed_turn_degrees(az12, az21):
    """逐顶点带符号偏离角（度，右转为正）。"""
    prev = np.roll(az21, 1) + 180.0
    d = (az12 - prev + 180.0) % 360.0 - 180.0
    d[(az12 == 0.0) & (az21 == 0.0)] = 0.0
    return np.where(np.isfinite(d), d, 0.0)


def _cum_lengths(seg_m):
    cum = np.empty(seg_m.shape[0] + 1, dtype=np.float64)
    cum[0] = 0.0
    np.cumsum(seg_m, out=cum[1:])
    return cum


def _cyl(cum, n, a, b):
    """闭合环上顶点 a→b（b 可 >=n 表示跨缝）的大地线弧长（米）。"""
    if b <= n:
        return float(cum[b] - cum[a])
    return float(cum[n] - cum[a] + cum[b - n])


def _cross_along(a_lon, a_lat, a_az12, p_lon, p_lat):
    """相对“从 a 出发、方位 a_az12 的大圆”的 (横向偏离, 沿弦推进)，米。

    球面 cross-track / along-track，半径 _A_EQ（**球面近似**；超端点情形由调用方改用
    真实端点测地线距离，阈值附近再做二次精算）。输入先显式 broadcast，避免
    “标量 + 数组”直接喂给 Geod.inv 触发 Array lengths are not the same。
    """
    alo, ala, plo, pla = np.broadcast_arrays(
        np.asarray(a_lon, dtype=np.float64), np.asarray(a_lat, dtype=np.float64),
        np.asarray(p_lon, dtype=np.float64), np.asarray(p_lat, dtype=np.float64))
    az13, _az31, s13 = _geod().inv(alo, ala, plo, pla)
    ang = np.radians(np.asarray(az13, dtype=np.float64) - np.asarray(a_az12, dtype=np.float64))
    s = np.asarray(s13, dtype=np.float64) / _A_EQ
    xt = np.arcsin(np.sin(s) * np.sin(ang)) * _A_EQ
    al = np.arctan2(np.sin(s) * np.cos(ang), np.cos(s)) * _A_EQ
    return np.asarray(xt, dtype=np.float64), np.asarray(al, dtype=np.float64)


def _exact_dev_point(a_lon, a_lat, az12, s12, p_lon, p_lat):
    """沿弦三分搜索真实最近点距离（米）；用于阈值附近的二次精算。"""
    g = _geod()
    lo = 0.0
    hi = float(s12)
    best = float(_geod_len(a_lon, a_lat, p_lon, p_lat))
    span = hi
    for _ in range(70):
        if hi - lo <= 1e-7 * max(1.0, span):
            break
        m1 = lo + (hi - lo) / 3.0
        m2 = hi - (hi - lo) / 3.0
        f1 = g.fwd(a_lon, a_lat, az12, m1)
        f2 = g.fwd(a_lon, a_lat, az12, m2)
        d1 = float(_geod_len(f1[0], f1[1], p_lon, p_lat))
        d2 = float(_geod_len(f2[0], f2[1], p_lon, p_lat))
        best = min(best, d1, d2)
        if d1 <= d2:
            hi = m2
        else:
            lo = m1
    f = g.fwd(a_lon, a_lat, az12, 0.5 * (lo + hi))
    best = min(best, float(_geod_len(f[0], f[1], p_lon, p_lat)))
    return best


def _chord_check(lon, lat, a, b, tol_m=1.0, dev_tol_m=None):
    """端点大地线弦检验：返回 (max_dev_m, monotonic_ok, chord_m)。

    * 横向偏离为相对**大地线弦**的最大值；顶点落在弦的沿线区间外（超端点）时改用该
      端点的真实测地线距离，避免球面近似外推。
    * `mono` 要求沿弦推进落在 [-tol, chord+tol] 且单调不减 —— 折返/绕圈一律否决。
    * `dev_tol_m` 给出且最大值落在 ±max(5 m, 0.15×dev_tol_m) 内时做二次精算。
    """
    n = lon.shape[0]
    span = int(b - a)
    if span <= 0:
        return 0.0, False, 0.0
    ia = int(a % n)
    ib = int(b % n)
    a_lon, a_lat = float(lon[ia]), float(lat[ia])
    b_lon, b_lat = float(lon[ib]), float(lat[ib])
    az12, _az21, chord = _geod().inv(a_lon, a_lat, b_lon, b_lat)
    chord = float(chord)
    if span == 1:
        return 0.0, True, chord
    idx = np.arange(a + 1, b) % n
    if chord <= 0.0:
        dev = float(np.max(np.asarray(_geod_len(a_lon, a_lat, lon[idx], lat[idx]),
                                      dtype=np.float64))) if idx.size else 0.0
        return dev, False, 0.0
    xt, at = _cross_along(a_lon, a_lat, float(az12), lon[idx], lat[idx])
    out_lo = at < -tol_m
    out_hi = at > chord + tol_m
    devs = np.abs(xt)
    if bool(np.any(out_lo)):
        devs[out_lo] = np.asarray(_geod_len(a_lon, a_lat, lon[idx[out_lo]],
                                            lat[idx[out_lo]]), dtype=np.float64)
    if bool(np.any(out_hi)):
        devs[out_hi] = np.asarray(_geod_len(b_lon, b_lat, lon[idx[out_hi]],
                                            lat[idx[out_hi]]), dtype=np.float64)
    dev = float(np.max(devs)) if devs.size else 0.0
    mono = bool(np.all(at >= -tol_m) and np.all(at <= chord + tol_m)
                and (at.size <= 1 or bool(np.all(np.diff(at) >= -tol_m))))
    if dev_tol_m and devs.size:
        win = max(5.0, 0.15 * float(dev_tol_m))
        if abs(dev - float(dev_tol_m)) <= win:
            k = int(np.argmax(devs))
            dev = max(dev, _exact_dev_point(a_lon, a_lat, float(az12), chord,
                                            float(lon[idx[k]]), float(lat[idx[k]])))
    return dev, mono, chord


def _metric_bbox_diag(lon, lat):
    """包围盒对角 WGS84 测地线长度（米）。"""
    return float(_geod_len(float(lon.min()), float(lat.min()),
                           float(lon.max()), float(lat.max())))


# ---------------------------------------------------------------------------
# RDP 预筛（保持环序的保留下标）
# ---------------------------------------------------------------------------


def _rdp_keep_indices(xs, ys, tol):
    n = xs.shape[0]
    keep = np.zeros(n, dtype=bool)
    if n == 0:
        return keep
    keep[0] = True
    keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        if b <= a + 1:
            continue
        ax, ay = xs[a], ys[a]
        bx, by = xs[b], ys[b]
        vx, vy = bx - ax, by - ay
        L = math.hypot(vx, vy)
        seg = slice(a + 1, b)
        if L <= 0.0:
            d = np.hypot(xs[seg] - ax, ys[seg] - ay)
        else:
            d = np.abs(vx * (ys[seg] - ay) - vy * (xs[seg] - ax)) / L
        if d.size == 0:
            continue
        k = int(np.argmax(d))
        if float(d[k]) > tol:
            idx = a + 1 + k
            keep[idx] = True
            stack.append((a, idx))
            stack.append((idx, b))
    return keep


def _rdp_closed_keep(xs, ys, tol):
    """闭合环 RDP：以离首点最远点 f 劈成两条开链，避免退化弦。"""
    n = xs.shape[0]
    if n < 3:
        return np.ones(n, dtype=bool)
    d2 = (xs - xs[0]) ** 2 + (ys - ys[0]) ** 2
    f = int(np.argmax(d2))
    if f <= 0:
        return _rdp_keep_indices(xs, ys, tol)
    keep = np.zeros(n, dtype=bool)
    ka = _rdp_keep_indices(xs[: f + 1], ys[: f + 1], tol)
    keep[: f + 1] |= ka
    xb = np.concatenate([xs[f:], xs[:1]])
    yb = np.concatenate([ys[f:], ys[:1]])
    kb = _rdp_keep_indices(xb, yb, tol)
    keep[f:] |= kb[: n - f]
    keep[0] = True
    keep[f] = True
    return keep


def _simplify_keep(lon, lat, tol_m):
    """返回保持环序的保留下标（含 0），用于“近直长弦”候选预筛。

    纯 NumPy 闭合环 RDP：无排序、无逐点 Python 匹配。实测 1949 县层 6196 环 3.66M
    顶点合计 0.05 s，比“GEOS simplify + O(n log n) 下标反查”（1.19 s）快一个量级。
    容差由调用方取比判据更严的值，故本步只会多留点，真值由 `_chord_check` 复核。
    """
    xm, ym = _project_m(lon, lat)
    return np.flatnonzero(_rdp_closed_keep(xm, ym, float(tol_m))).astype(np.int64)


# 兼容旧名（旧版走 GEOS；本版改纯 NumPy，理由见 `_simplify_keep`）。
_geos_simplify_keep = _simplify_keep


# ---------------------------------------------------------------------------
# 共线游程（向量化环形游程）
# ---------------------------------------------------------------------------


def _collinear_chains(turn, cum, lon, lat, tol_deg, min_segs, min_len_m,
                      dev_tol_m, min_ratio, max_turn_sum_deg=8.0):
    """闭合环共线游程（可跨缝）；返回 [(a, b, nseg, path_m, chord_m, dev_m, cross)]。

    全部筛选向量化：环形游程用一次 `flatnonzero(~pair)` + 差分算完（旧版逐个 false_idx
    走 Python 循环并对每段调 arange/roll）。只有通过段数/长度/弦弧比预筛的少数游程
    才做一次大地线精确复核（弦 + 横向偏离 + 推进单调）。

    turn[i] 是顶点 i 的转角，pair[i]=turn[i+1]<=tol 表示段 i 与段 i+1 共线。游程起点 a
    覆盖段 a..a+nseg-1，内部顶点是 a+1..a+nseg-1，故内部转角合计
    = cumturn[a+nseg]-cumturn[a+1]（不含入段前的拐角、含最后一个内部拐角）。
    """
    n = cum.shape[0] - 1
    out = []
    if n < min_segs:
        return out
    perimeter = float(cum[n])
    pair = np.roll(turn, -1) <= tol_deg
    cumturn = _cum_lengths(turn)
    if bool(np.all(pair)):
        # 全环相邻皆“缓弯”：只有首尾弦真正近似直线才算，否则一律否决，
        # 避免把整圈细分圆当成一条直线（旧模块 longest_chain_ratio=1.0 根因）。
        if perimeter < min_len_m:
            return out
        dev, mono, _c = _chord_check(lon, lat, 0, n)
        if dev <= dev_tol_m and mono and float(turn[0]) <= tol_deg:
            out.append((0, n, n, perimeter, _ring_chord(lon, lat, 0, n), dev, True))
        return out
    brk = np.flatnonzero(~pair)
    if brk.size == 0:
        return out
    nxt = np.roll(brk, -1)
    p = (nxt - brk - 1) % n
    a = (brk + 1) % n
    span = p + 1
    ok = (p > 0) & (span >= min_segs)
    if not bool(np.any(ok)):
        return out
    a = a[ok]
    span = span[ok]
    cum2 = np.concatenate([cum, cum[n] + cum[1:]])            # 长度 2n-1
    ct2 = np.concatenate([cumturn, cumturn[n] + cumturn[1:]])
    path = cum2[a + span] - cum2[a]
    tsum = ct2[a + span] - ct2[a + 1]
    ok = (path >= min_len_m) & (tsum <= max_turn_sum_deg)
    if not bool(np.any(ok)):
        return out
    a = a[ok]
    span = span[ok]
    path = path[ok]
    endb = a + span
    ia = a % n
    ib = endb % n
    chord = np.asarray(_geod_len(lon[ia], lat[ia], lon[ib], lat[ib]), dtype=np.float64)
    ratio = np.where(path > 0, chord / np.where(path > 0, path, 1.0), 0.0)
    ok = ratio >= min_ratio
    for j in np.flatnonzero(ok).tolist():
        aj = int(a[j])
        bj = int(endb[j])
        dev, mono, _c = _chord_check(lon, lat, aj, bj, dev_tol_m=dev_tol_m)
        if not mono or dev > dev_tol_m:
            continue
        out.append((aj, bj, int(span[j]), float(path[j]), float(chord[j]),
                    float(dev), (aj + int(span[j]) >= n)))
    out.sort(key=lambda t: -t[3])
    return out


def _ring_chord(lon, lat, a, b):
    n = lon.shape[0]
    return float(_geod_len(float(lon[a % n]), float(lat[a % n]),
                           float(lon[b % n]), float(lat[b % n])))


def _dedupe_candidates(cands):
    best = {}
    for c in cands:
        key = (c["part"], c["ring_type"], c["ring_index"],
               c["start_index"], c["end_index"])
        rank = REASON_PRIORITY.get(c["reason"], 0)
        old = best.get(key)
        if old is None or rank > REASON_PRIORITY.get(old["reason"], 0) or (
                rank == REASON_PRIORITY.get(old["reason"], 0)
                and c["length_m"] > old["length_m"]):
            best[key] = c
    return sorted(best.values(), key=lambda c: (-c["length_m"], c["start_index"]))


def _threshold_text(reason, cfg):
    return {
        "LONG_SINGLE_SEGMENT": f"single>={cfg['min_single_km']}km(geodesic)",
        "COLLINEAR_RUN": (f"run>={cfg['min_collinear_km']}km&turn<={cfg['collinear_turn_deg']}"
                          f"deg&segs>={cfg['collinear_min_segs']}&dev<={cfg['run_dev_m']}m"),
        "NEAR_STRAIGHT_CHORD": (f"chord>={cfg['min_chord_km']}km&dev<={cfg['rdp_dev_m']}m"
                                f"&chord/arc>={cfg['min_chord_ratio']}"),
        "CLOSURE_CROSSING_LONG_STRAIGHT": (f"chord>={cfg['min_chord_km']}km&turn@0"
                                          f"<={cfg['collinear_turn_deg']}deg"),
        "RING_CLOSURE_SUSPECT": (f"seam>=max(2km,0.4diag)&turns>={cfg['closure_turn_deg']}"
                                 f"deg"),
        "SHORT_ANOMALY_SALIENT": (f"seg>={cfg['short_salient_km']}km&>="
                                  f"{cfg['short_salient_diag_ratio']}diag"),
    }.get(reason, "")


def _add(cands, rec):
    """mk() 可能因 span 不合法/退化返回 None；非法线段丢弃，不进入候选。"""
    if rec is not None:
        cands.append(rec)


def _skip_floor_m(cfg):
    """环周长低于该值时**可证明**无任何候选（所有判据最小门槛里的最小值）。"""
    return float(min(2000.0, cfg["short_salient_km"] * 1000.0,
                     cfg["min_single_km"] * 1000.0,
                     cfg["min_collinear_km"] * 1000.0,
                     cfg["min_chord_km"] * 1000.0))


def _analyze_ring(lon, lat, part, ring_type, ring_index, cfg, semantic,
                  src_idx=None, raw_n=None):
    n = lon.shape[0]
    az12, az21, seg_m = _segment_geodesics(lon, lat)
    cum = _cum_lengths(seg_m)
    perimeter = float(cum[n])
    turn = _turn_degrees(az12, az21)
    seg_deg = np.hypot(np.roll(lon, -1) - lon, np.roll(lat, -1) - lat)
    diag = _metric_bbox_diag(lon, lat)
    col_pairs = np.roll(turn, -1) <= cfg["collinear_turn_deg"]
    collinear_ratio = float(seg_m[col_pairs].sum()) / perimeter if perimeter > 0 else 0.0

    stat = {
        "part": part, "ring_type": ring_type, "ring_index": ring_index,
        "vertex_count": n, "perimeter_m": perimeter,
        "perimeter_deg": float(seg_deg.sum()),
        "max_segment_m": float(seg_m.max()), "max_segment_start": int(np.argmax(seg_m)),
        "bbox_diag_m": diag, "turn_max_deg": float(turn.max()) if n else 0.0,
        "collinear_ratio": collinear_ratio,
        "closure_segment_m": float(seg_m[-1]),
        "raw_vertex_count": int(raw_n) if raw_n is not None else n,
        "max_straight_m": 0.0, "max_straight_start": None, "max_straight_reason": None,
        "max_straight_closure_crossing": False,
        "evaluated": perimeter > 0, "skip_reason": None if perimeter > 0 else "zero_perimeter",
    }
    cands = []
    if perimeter <= 0.0:
        return stat, cands
    if perimeter < _skip_floor_m(cfg):
        stat["skip_reason"] = "below_candidate_floor"
        return stat, cands

    cum_deg = _cum_lengths(seg_deg)
    sidx = src_idx if src_idx is not None else np.arange(n, dtype=np.int64)

    def mk(a, b, length_m, reason, straightness=1.0, max_dev=0.0,
           severity="long", reason_detail="", span_hint=None,
           length_kind="chord", arc_m=None, chord_m=None):
        """构造候选；a 为入环起点（可跨缝），b 为出环终点（可 >=n）。

        span_hint 显式给出真实跨度（用于 mk(n-1, 0) 这类语义跨缝调用）。
        不变量：0 < span < n（禁止整圈当成一条直线，旋转首点不改变判定），
        且两端点必须是去重后不同顶点（不允许退化零长线）。

        `closure_crossing` 在此**按唯一口径统一计算**，不接受调用方传值：
          沿环正向从 start 前进 span 段后，若 `start + span >= n`，则路径**覆盖**
          首尾闭合边（即 n-1 → 0 那一段），记 closure_crossing=True。
        这样 a+span 恰等于 n（终点正好落在顶点 0）也算覆盖，不会有 >=n-1 的
        过度标记（把终点停在 n-1、并未跨缝的游程误标）。
        `closure_seam` 是**另一个**语义：候选端点是否落在闭合点（顶点 0）上（接触点），
        与是否覆盖闭合边互不等价（起点在 0 的游程接触闭合点但不覆盖闭合边）。
        """
        n_a = int(a % n)
        n_b = int(b % n)
        span = int(span_hint) if span_hint is not None else int(b - a)
        if span <= 0 or span >= n:
            return None
        if n_a == n_b:
            return None
        covers_closure_edge = bool(n_a + span >= n)
        chord = float(length_m if chord_m is None else chord_m)
        arc = float(chord if arc_m is None else arc_m)
        rec = {
            "part": part, "ring_type": ring_type, "ring_index": ring_index,
            "start_index": n_a, "end_index": n_b, "vertex_span": span,
            "start_lon": float(lon[n_a]), "start_lat": float(lat[n_a]),
            "end_lon": float(lon[n_b]), "end_lat": float(lat[n_b]),
            "length_m": round(float(length_m), 3),
            "length_deg": round(_cyl(cum_deg, n, n_a, n_a + span), 6),
            "straightness": round(float(straightness), 6),
            "max_dev_m": round(float(max_dev), 3),
            "ring_perimeter_m": round(perimeter, 3),
            "ring_max_segment_m": round(stat["max_segment_m"], 3),
            "ring_vertex_count": n, "ring_closed": True,
            "closure_seam": bool(n_a == 0 or n_b == 0),
            "closure_crossing": covers_closure_edge,
            "turn_deg_start": round(float(turn[n_a]), 3),
            "turn_deg_end": round(float(turn[n_b]), 3),
            "ring_turn_max_deg": round(stat["turn_max_deg"], 3),
            "seg_count": span, "collinear_ratio_ring": round(collinear_ratio, 6),
            "reason": reason, "reason_detail": reason_detail, "severity": severity,
            "metric": METRIC, "length_kind": length_kind,
            "chord_m": chord, "arc_m": arc,
            "src_start_index": int(sidx[n_a]), "src_end_index": int(sidx[n_b]),
            "ring_raw_vertex_count": stat["raw_vertex_count"],
        }
        hint = ""
        if semantic == "NOT_COUNTED":
            hint = "不统计载体：勿按邻接/直线判错"
        elif semantic == "LEGITIMATE_DISPUTED":
            hint = "争议/共有/未定边界：需来源核对再判读"
        elif semantic == "PLACEHOLDER":
            hint = "占位码：不参与实质判读"
        if max(abs(rec["start_lat"]), abs(rec["end_lat"])) >= 50:
            hint = (hint + "；" if hint else "") + "高纬：复核时注意投影显示差异"
        rec["protection_hint"] = hint
        return rec

    # (1) 超长单段：每条 >= min_single 的原始单段**必定输出**（不因分类丢弃）；
    #     “等长细分圆弧边”降级为 SHORT_ANOMALY_SALIENT（severity=short_marked）且照样输出。
    min_single = cfg["min_single_km"] * 1000.0
    med_seg = float(np.median(seg_m)) if n else 0.0
    iso = max(1.0, cfg["single_isolation_ratio"])
    corner = cfg["corner_turn_deg"]
    for i in np.flatnonzero(seg_m >= min_single).tolist():
        prev_seg = seg_m[(i - 1) % n]
        next_seg = seg_m[(i + 1) % n]
        is_isolated = seg_m[i] >= iso * max(prev_seg, next_seg, med_seg * 0.5, 1.0)
        end_corner = max(turn[i], turn[(i + 1) % n]) >= corner
        if not (is_isolated or end_corner):
            _add(cands, mk(i, i + 1, seg_m[i], "SHORT_ANOMALY_SALIENT",
                           severity="short_marked", length_kind="segment",
                           reason_detail="arc-densified/equal-length edge, not isolated straight"))
            continue
        _add(cands, mk(i, i + 1, seg_m[i], "LONG_SINGLE_SEGMENT",
                       length_kind="segment"))

    # (2) 共线游程（可跨缝；弦偏差 + 弦弧比校验；chord/arc 而非 chord/perimeter）
    for a, b, nseg, path, chord, dev, _cross in _collinear_chains(
            turn, cum, lon, lat, cfg["collinear_turn_deg"],
            cfg["collinear_min_segs"], cfg["min_collinear_km"] * 1000.0,
            cfg["run_dev_m"], cfg["min_chord_ratio"]):
        straight = chord / path if path > 0 else 0.0
        _add(cands, mk(a, b, chord if chord > 0 else path, "COLLINEAR_RUN",
                       straightness=straight, max_dev=dev,
                       span_hint=b - a, arc_m=path, chord_m=chord))

    # (3) RDP 近直长弦（环向闭合；预筛容差取 0.5×，更严，只会多留点）
    min_chord = cfg["min_chord_km"] * 1000.0
    kept = _simplify_keep(lon, lat, 0.5 * cfg["rdp_dev_m"])
    seam_enter = None
    seam_exit = None
    if kept.size >= 2:
        unrolled = np.concatenate([kept, np.array([n], dtype=np.int64)])
        a_arr = unrolled[:-1]
        b_arr = unrolled[1:]
        span_arr = b_arr - a_arr
        ia = a_arr
        ib = np.where(b_arr >= n, b_arr - n, b_arr)
        chords = np.asarray(_geod_len(lon[ia], lat[ia], lon[ib], lat[ib]),
                            dtype=np.float64)
        arcs = cum[b_arr] - cum[a_arr]
        seam_b = (ib == 0) & (ia > 0)
        if bool(np.any(seam_b)):
            seam_enter = int(ia[np.flatnonzero(seam_b)[-1]])
        seam_a = (ia == 0) & (ib > 0) & (b_arr < n)
        if bool(np.any(seam_a)):
            seam_exit = int(ib[np.flatnonzero(seam_a)[0]])
        ok = (span_arr >= 2) & (chords >= min_chord) & (arcs > 0)
        ratio = np.zeros(a_arr.shape[0], dtype=np.float64)
        if bool(np.any(ok)):
            ratio = np.where(arcs > 0, chords / np.where(arcs > 0, arcs, 1.0), 0.0)
            ok = ok & (ratio >= cfg["min_chord_ratio"])
        for j in np.flatnonzero(ok).tolist():
            aj = int(a_arr[j])
            bj = int(b_arr[j])
            dev, mono, _c = _chord_check(lon, lat, aj, bj, dev_tol_m=cfg["rdp_dev_m"])
            if not mono or dev > cfg["rdp_dev_m"]:
                continue
            _add(cands, mk(aj, bj, float(chords[j]), "NEAR_STRAIGHT_CHORD",
                           straightness=float(ratio[j]), max_dev=dev,
                           span_hint=int(span_arr[j]),
                           arc_m=float(arcs[j]), chord_m=float(chords[j])))

    # (4) 两条近直长弦在顶点 0 近似共线相接 -> 跨缝长直（真实端点弦 + 端点弧长）
    if seam_enter is not None and seam_exit is not None and \
            float(turn[0]) <= cfg["collinear_turn_deg"]:
        enter_a = int(seam_enter % n)
        exit_b = int(seam_exit % n)
        span_total = (exit_b - enter_a) % n
        if 0 < span_total < n:
            combined = _ring_chord(lon, lat, enter_a, exit_b)
            arc = _cyl(cum, n, enter_a, enter_a + span_total)
            dev, mono, _c = _chord_check(lon, lat, enter_a, enter_a + span_total,
                                         dev_tol_m=cfg["rdp_dev_m"])
            straight = combined / arc if arc > 0 else 0.0
            if combined >= min_chord and straight >= cfg["min_chord_ratio"] \
                    and dev <= cfg["rdp_dev_m"] and mono:
                _add(cands, mk(enter_a, exit_b, combined,
                               "CLOSURE_CROSSING_LONG_STRAIGHT",
                               straightness=straight, max_dev=dev,
                               span_hint=span_total,
                               reason_detail="endpoint chord across closed seam",
                               arc_m=arc, chord_m=combined))

    # (5) 疑似首尾接错（显式跨缝跨度为 1，绕开 b-a<=0 过滤）
    seam = float(seg_m[-1])
    med = float(np.median(seg_m))
    if seam >= max(2000.0, 0.4 * diag) and seam >= 2.0 * med:
        if float(turn[0]) >= cfg["closure_turn_deg"] and \
                float(turn[-1]) >= cfg["closure_turn_deg"]:
            _add(cands, mk(n - 1, 0, seam, "RING_CLOSURE_SUSPECT",
                           severity="suspect", span_hint=1,
                           length_kind="segment",
                           reason_detail="seam much longer than median segment"))

    # (6) 局部显著短异常（最大段落在 [short, min_single) 且 >= 比例×对角）
    short = cfg["short_salient_km"] * 1000.0
    i = int(np.argmax(seg_m))
    if short <= float(seg_m[i]) < min_single and diag > 0 and \
            float(seg_m[i]) >= cfg["short_salient_diag_ratio"] * diag:
        _add(cands, mk(i, i + 1, seg_m[i], "SHORT_ANOMALY_SALIENT",
                       severity="short_marked", length_kind="segment",
                       reason_detail="salient short segment"))

    cands = _dedupe_candidates(cands)
    if cands:
        top = max(cands, key=lambda c: c["length_m"])
        stat.update({
            "max_straight_m": top["length_m"],
            "max_straight_start": top["start_index"],
            "max_straight_reason": top["reason"],
            "max_straight_closure_crossing": top["closure_crossing"],
        })
    return stat, cands


# ---------------------------------------------------------------------------
# 要素级遍历
# ---------------------------------------------------------------------------


def analyze_geometry(geom, cfg, semantic=None):
    """遍历 Polygon/MultiPolygon 全部环；返回 (ring_stats, candidates, ring_arrays)。

    ring_arrays 的值为 (arr, src_idx, raw_n)：arr 去重后顶点 (n,2)，src_idx 原始环
    下标映射，raw_n 原始顶点数。
    """
    stats, cands, cache = [], [], {}
    if geom is None or geom.is_empty:
        return stats, cands, cache
    gt = getattr(geom, "geom_type", "")
    if gt == "Polygon":
        parts = [(0, geom)]
    elif gt == "MultiPolygon":
        parts = list(enumerate(geom.geoms))
    else:
        return stats, cands, cache
    dedupe = cfg.get("dedupe_min_m", DEFAULTS["dedupe_min_m"])
    for part_idx, poly in parts:
        if poly is None or poly.is_empty:
            continue
        rings = [("exterior", 0, poly.exterior)]
        for k, interior in enumerate(poly.interiors):
            rings.append(("interior", k + 1, interior))
        for ring_type, ring_idx, ring in rings:
            raw = _ring_coords(ring)
            raw_n = 0 if raw is None else int(raw.shape[0])
            got = None if raw is None else _ring_arrays_indexed(ring, dedupe)
            if got is None:
                # 显式记账：绝不在统计里静默消失（<3 有效顶点的退化环）
                stats.append({
                    "part": part_idx, "ring_type": ring_type, "ring_index": ring_idx,
                    "vertex_count": 0, "perimeter_m": 0.0, "perimeter_deg": 0.0,
                    "max_segment_m": 0.0, "max_segment_start": None,
                    "bbox_diag_m": 0.0, "turn_max_deg": 0.0, "collinear_ratio": 0.0,
                    "closure_segment_m": 0.0, "max_straight_m": 0.0,
                    "max_straight_start": None, "max_straight_reason": None,
                    "max_straight_closure_crossing": False,
                    "raw_vertex_count": raw_n, "evaluated": False,
                    "skip_reason": "too_few_vertices" if raw is not None else "bad_coords",
                })
                continue
            arr, src_idx, raw_n = got
            cache[(part_idx, ring_type, ring_idx)] = (arr, src_idx, raw_n)
            st, cs = _analyze_ring(arr[:, 0], arr[:, 1], part_idx, ring_type,
                                   ring_idx, cfg, semantic,
                                   src_idx=src_idx, raw_n=raw_n)
            stats.append(st)
            cands.extend(cs)
    return stats, cands, cache


# ---------------------------------------------------------------------------
# 图层读取（复用旧约定，逐要素流式）
# ---------------------------------------------------------------------------


def _table_columns(cur, table):
    return {row[1]: row[2] for row in cur.execute(f'PRAGMA table_info("{table}")')}


def iter_level_rows(legacy, gpkg_path, year, level, province_filter=None):
    con = legacy._open_ro(gpkg_path)
    try:
        meta = legacy.LEVEL_META[level]
        table = f"T{year}_{level}"
        cur = con.cursor()
        cols = _table_columns(cur, table)
        if not cols:
            raise RuntimeError(f"缺少图层 {table}")
        code_col = meta["table_code"] if meta["table_code"] in cols else (
            "省级码" if "省级码" in cols else "区划码")
        name_col = meta["name"] if meta["name"] in cols else (
            "地名" if "地名" in cols else "省")
        parent_col = meta["parent_code"] if meta["parent_code"] in cols else None
        prov_col = "省级码" if "省级码" in cols else None
        diji_col = "地级码" if level == "prefecture" and "地级码" in cols else None
        selects = ["fid", "geom", f'"{code_col}"', f'"{name_col}"']
        for extra in (parent_col, prov_col, diji_col):
            if extra:
                selects.append(f'"{extra}"')
        sql = f"SELECT {', '.join(selects)} FROM \"{table}\""
        params = ()
        if province_filter and prov_col:
            sql += f' WHERE "{prov_col}" = ?'
            params = (str(province_filter),)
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
            if prov_col:
                idx += 1
            diji = row[idx] if diji_col else None
            geom, reason = legacy.decode_gpkg_blob(blob)
            yield {
                "fid": fid,
                "code": "" if code is None else str(code).strip(),
                "name": "" if name is None else str(name).strip(),
                "parent_code": "" if parent is None else str(parent).strip(),
                "province_code": "" if prov is None else str(prov).strip(),
                "diji_code": "" if diji is None else str(diji).strip(),
                "geom": geom, "decode_reason": reason,
                "geom_sha256": hashlib.sha256(bytes(blob)).hexdigest()
                if blob is not None else None,
            }
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------


def _csv_cell(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, float):
        # 未舍入浮点按 repr 输出（供验收逐位对账）；非有限值写空避免非法数值。
        return repr(value) if math.isfinite(value) else ""
    return value


def _slice_ring(arr, a, b):
    n = arr.shape[0]
    if b >= a:
        idx = np.arange(a, b + 1)
    else:
        idx = np.concatenate([np.arange(a, n), np.arange(0, b + 1)])
    return arr[idx]


OUTPUT_SUFFIXES = (".features.jsonl", ".candidates.jsonl", ".candidates.csv",
                   ".suspects.geojson")


def _collect_outputs(work_dir, out_dir, stem, stage=False):
    """校验/落盘四件产物：算 SHA；暂存目录则复制到 out 并比对 SHA 后删暂存。"""
    shas, sizes = {}, {}
    for suffix in OUTPUT_SUFFIXES:
        src = Path(work_dir) / (stem + suffix)
        dst = Path(out_dir) / (stem + suffix)
        if stage:
            src_sha = sha256_file(src)
            shutil.copyfile(src, dst)
            if src_sha != sha256_file(dst):
                raise RuntimeError(f"暂存复制 SHA 不一致: {suffix}")
            try:
                src.unlink()
            except OSError:
                pass
        shas[suffix] = sha256_file(dst)
        sizes[suffix] = int(dst.stat().st_size)
    return shas, sizes


def _resume_ok(prior, cov_path, stem, out_dir, source_sha, cfg, tool_fingerprint=None):
    """断点复跑须核：完成态、源 SHA、阈值/工具/口径指纹、无 running 残留、产物 SHA。"""
    if not isinstance(prior, dict) or prior.get("status") != "completed":
        return False
    if prior.get("source_file_sha256") != source_sha:
        return False
    if prior.get("thresholds") != dict(cfg):
        return False
    if prior.get("metric") != METRIC:
        return False
    if tool_fingerprint and prior.get("tool_sha256") != tool_fingerprint:
        return False
    out_dir = Path(out_dir)
    if (out_dir / f"{stem}.running").exists():
        return False
    recorded = prior.get("output_sha256")
    if not isinstance(recorded, dict) or not recorded:
        return False
    for suffix, want in recorded.items():
        p = out_dir / (stem + suffix)
        if not p.is_file():
            return False
        try:
            if sha256_file(p) != want:
                return False
        except Exception:  # noqa: BLE001
            return False
    return True


def tool_sha256():
    try:
        return sha256_file(Path(__file__).resolve())
    except Exception:  # noqa: BLE001
        return None


def run_level(legacy, gpkg_path, source_sha, year, level, out_dir, cfg, tag=None,
              legacy_sample=0, stage_dir=None):
    stem = f"T{year}_{level}" + (f".{tag}" if tag else "")
    out_dir = Path(out_dir)
    work_dir = Path(stage_dir) if stage_dir else out_dir
    work_dir.mkdir(parents=True, exist_ok=True)
    feat_path = work_dir / f"{stem}.features.jsonl"
    cand_jsonl = work_dir / f"{stem}.candidates.jsonl"
    cand_csv = work_dir / f"{stem}.candidates.csv"
    geojson_path = work_dir / f"{stem}.suspects.geojson"
    coverage_path = out_dir / f"{stem}.coverage.json"
    tmp_mark = out_dir / f"{stem}.running"
    tmp_mark.write_text("running\n", encoding="utf-8")

    cov = {
        "schema": SCHEMA + ".coverage", "metric": METRIC,
        "year": year, "level": level,
        "source_path": str(gpkg_path), "source_file_sha256": source_sha,
        "feature_count": 0, "feature_evaluated": 0,
        "empty_geom": 0, "decode_error": 0, "non_polygon": 0,
        "analyze_error": 0, "polygon_parts": 0,
        "ring_count": 0, "ring_evaluated": 0, "ring_skipped": 0,
        "ring_skipped_below_floor": 0, "ring_skipped_too_few_vertices": 0,
        "vertex_total": 0, "vertex_raw_total": 0, "unchecked_vertex": 0,
        "candidate_count": 0, "feature_with_candidates": 0,
        "by_reason": {k: 0 for k in REASONS},
        "closure_crossing_count": 0, "short_marked_count": 0, "long_count": 0,
        "long_single_segment_count": 0, "metric_violations": 0,
        "max_straightness": None, "max_chord_over_arc": None,
        "exceptions": [], "thresholds": dict(cfg),
        "tool_sha256": tool_sha256(), "output_sha256": {}, "output_bytes": {},
        "stage_dir": str(stage_dir) if stage_dir else None,
        "elapsed_s": 0.0, "status": "running", "completed_utc": None,
    }
    t0 = time.time()
    geojson_min = cfg["geojson_min_km"] * 1000.0
    best_ratio = [None]
    max_str = [None]
    try:
        fh_feat = feat_path.open("w", encoding="utf-8", newline="\n")
        fh_cand = cand_jsonl.open("w", encoding="utf-8", newline="\n")
        fh_csv = cand_csv.open("w", encoding="utf-8", newline="\n")
        fh_geo = geojson_path.open("w", encoding="utf-8", newline="\n")
        writer = csv.DictWriter(fh_csv, fieldnames=CANDIDATE_FIELDS)
        writer.writeheader()
        fh_geo.write('{"type":"FeatureCollection","schema":"%s","metric":"%s",'
                     '"year":%d,"level":"%s",'
                     '"note":"疑似线段矢量，WGS84 原始顶点序列，不跨环；只供复核，不判错",'
                     '"features":[' % (SCHEMA, METRIC, year, level))
        geo_first = [True]

        def emit_geo(rec, coords):
            fh_geo.write("" if geo_first[0] else ",")
            geo_first[0] = False
            props = {k: rec.get(k) for k in (
                "fid", "code", "name", "parent_code", "semantic", "reason",
                "reason_detail", "part", "ring_type", "ring_index",
                "start_index", "end_index", "src_start_index", "src_end_index",
                "length_m", "length_deg", "chord_m", "arc_m", "length_kind",
                "straightness", "max_dev_m", "closure_seam", "closure_crossing",
                "protection_hint")}
            props.update({"year": year, "level": level, "metric": METRIC,
                          "schema": SCHEMA + ".segment"})
            fh_geo.write(json.dumps({
                "type": "Feature", "properties": props,
                "geometry": {"type": "LineString",
                             "coordinates": [[float(x), float(y)]
                                             for x, y in coords]},
            }, ensure_ascii=False))

        for feat in iter_level_rows(legacy, gpkg_path, year, level):
            cov["feature_count"] += 1
            run_legacy = (legacy_sample > 0 and cov["feature_count"] <= legacy_sample)
            semantic = legacy.classify_by_semantics(feat["code"], feat["name"])
            summ = {k: None for k in SUMMARY_FIELDS}
            summ.update({
                "schema": SCHEMA + ".feature", "metric": METRIC,
                "year": year, "level": level,
                "fid": feat["fid"], "code": feat["code"], "name": feat["name"],
                "parent_code": feat["parent_code"],
                "province_code": feat["province_code"],
                "diji_code": feat["diji_code"], "semantic": semantic,
                "geom_sha256": feat["geom_sha256"],
                "decode_reason": feat["decode_reason"], "evaluated": False,
            })
            geom = feat["geom"]
            if geom is None:
                if feat["decode_reason"] == "null_geometry":
                    cov["empty_geom"] += 1
                else:
                    cov["decode_error"] += 1
                    cov["exceptions"].append({"fid": feat["fid"],
                                              "kind": feat["decode_reason"]})
                fh_feat.write(json.dumps(summ, ensure_ascii=False) + "\n")
                continue
            gt = getattr(geom, "geom_type", "")
            summ["geom_type"] = gt
            summ["part_count"] = legacy.part_count(geom)
            summ["ring_count"] = legacy.hole_count(geom) + (summ["part_count"] or 0)
            if geom.is_empty:
                cov["empty_geom"] += 1
                fh_feat.write(json.dumps(summ, ensure_ascii=False) + "\n")
                continue
            if gt not in ("Polygon", "MultiPolygon"):
                cov["non_polygon"] += 1
                cov["exceptions"].append({"fid": feat["fid"],
                                          "kind": f"non_polygon:{gt}"})
                fh_feat.write(json.dumps(summ, ensure_ascii=False) + "\n")
                continue

            cov["polygon_parts"] += summ["part_count"] or 0
            try:
                stats, cands, cache = analyze_geometry(geom, cfg, semantic)
            except Exception as exc:  # noqa: BLE001
                cov["analyze_error"] += 1
                cov["exceptions"].append({"fid": feat["fid"],
                                          "kind": f"analyze_error:{type(exc).__name__}"})
                fh_feat.write(json.dumps(summ, ensure_ascii=False) + "\n")
                continue
            summ["evaluated"] = True
            cov["feature_evaluated"] += 1
            cov["ring_count"] += len(stats)
            cov["ring_evaluated"] += sum(1 for s in stats if s["evaluated"])
            cov["ring_skipped"] += sum(1 for s in stats if not s["evaluated"])
            cov["ring_skipped_below_floor"] += sum(
                1 for s in stats if s.get("skip_reason") == "below_candidate_floor")
            cov["ring_skipped_too_few_vertices"] += sum(
                1 for s in stats
                if s.get("skip_reason") in ("too_few_vertices", "bad_coords"))
            vsum = sum(int(s["vertex_count"] or 0) for s in stats)
            vrsum = sum(int(s.get("raw_vertex_count") or 0) for s in stats)
            cov["vertex_total"] += vsum
            cov["vertex_raw_total"] += vrsum
            cov["unchecked_vertex"] += sum(
                int(s["vertex_count"] or 0) for s in stats if not s["evaluated"])
            diag_max = max((s["bbox_diag_m"] for s in stats), default=0.0)
            seg_best = (max(stats, key=lambda s: s["max_segment_m"] or 0)
                        if stats else None)
            summ.update({
                "vertex_count": vsum,
                "vertex_raw_count": vrsum,
                "ring_perimeter_m_max": round(
                    max((s["perimeter_m"] for s in stats), default=0.0), 3),
                "bbox_diag_m": round(diag_max, 3),
                "max_segment_m": round(seg_best["max_segment_m"], 3) if seg_best else 0.0,
                "max_segment_start_index":
                    seg_best["max_segment_start"] if seg_best else None,
            })

            if run_legacy:
                try:
                    det = legacy.detect_straight_boundary(geom)
                    summ.update({
                        "legacy_available": bool(det.get("available")),
                        "legacy_status": det.get("status"),
                        "legacy_longest_chain_deg": round(
                            float(det.get("longest_straight_chain_deg") or 0.0), 6),
                        "legacy_collinear_ratio": round(
                            float(det.get("collinear_ratio") or 0.0), 6),
                    })
                except Exception:  # noqa: BLE001
                    pass

            if cands:
                cov["feature_with_candidates"] += 1
                cov["candidate_count"] += len(cands)
                top = max(cands, key=lambda c: c["length_m"])
                summ.update({
                    "max_straight_m": top["length_m"],
                    "max_straight_reason": top["reason"],
                    "max_straight_start_index": top["start_index"],
                    "max_straight_closure_crossing": top["closure_crossing"],
                    "candidate_count": len(cands),
                })
                c_lines = []
                for c in cands:
                    c.update({
                        "schema": SCHEMA + ".segment", "year": year, "level": level,
                        "fid": feat["fid"], "code": feat["code"], "name": feat["name"],
                        "parent_code": feat["parent_code"],
                        "province_code": feat["province_code"],
                        "diji_code": feat["diji_code"], "semantic": semantic,
                        "source_path": str(gpkg_path), "source_file_sha256": source_sha,
                        "geom_sha256": feat["geom_sha256"],
                        "threshold": _threshold_text(c["reason"], cfg),
                        "needs_source_and_visual_review": True,
                        "review_note": REVIEW_NOTE,
                    })
                    # 直度定义域自检：chord<=arc 由测地线三角不等式保证；
                    # 越界只计数并在 coverage 显式暴露，绝不裁剪掩盖。
                    if c["chord_m"] > c["arc_m"] + 1e-6:
                        cov["metric_violations"] += 1
                    r = (c["chord_m"] / c["arc_m"]) if c["arc_m"] > 0 else None
                    if r is not None and (best_ratio[0] is None or r > best_ratio[0]):
                        best_ratio[0] = r
                    if max_str[0] is None or c["straightness"] > max_str[0]:
                        max_str[0] = c["straightness"]
                    cov["by_reason"][c["reason"]] = cov["by_reason"].get(c["reason"], 0) + 1
                    if c["closure_crossing"]:
                        cov["closure_crossing_count"] += 1
                    if c["reason"] == "LONG_SINGLE_SEGMENT":
                        cov["long_single_segment_count"] += 1
                    if c["severity"] == "short_marked":
                        cov["short_marked_count"] += 1
                    else:
                        cov["long_count"] += 1
                    c_lines.append(json.dumps(c, ensure_ascii=True))
                    writer.writerow({k: _csv_cell(c.get(k)) for k in CANDIDATE_FIELDS})
                    if c["length_m"] >= geojson_min or c["reason"] in (
                            "RING_CLOSURE_SUSPECT", "CLOSURE_CROSSING_LONG_STRAIGHT"):
                        got = cache.get((c["part"], c["ring_type"], c["ring_index"]))
                        arr = got[0] if got else None
                        if arr is not None and arr.shape[0] >= 2:
                            seg = _slice_ring(arr, c["start_index"], c["end_index"])
                            if seg.shape[0] >= 2:
                                emit_geo(c, seg)
                if c_lines:
                    fh_cand.write("\n".join(c_lines) + "\n")

            fh_feat.write(json.dumps(summ, ensure_ascii=False) + "\n")

        fh_geo.write("]}\n")
        for fh in (fh_feat, fh_cand, fh_csv, fh_geo):
            fh.close()
        cov["max_straightness"] = max_str[0]
        cov["max_chord_over_arc"] = best_ratio[0]
        cov["output_sha256"], cov["output_bytes"] = _collect_outputs(
            work_dir, out_dir, stem, stage=bool(stage_dir))
        cov["status"] = "completed"
    except Exception as exc:  # noqa: BLE001
        cov["status"] = "failed"
        cov["exceptions"].append({"kind": f"run_error:{type(exc).__name__}",
                                  "detail": str(exc)[:300]})
        raise
    finally:
        cov["elapsed_s"] = round(time.time() - t0, 3)
        cov["completed_utc"] = utc_now()
        _write_json_atomic(coverage_path, cov)
        if tmp_mark.exists():
            tmp_mark.unlink()
    return cov


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def build_config(args):
    cfg = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        val = getattr(args, key, None)
        if val is not None:
            cfg[key] = float(val) if isinstance(default, float) else int(val)
    return cfg


def main(argv=None, legacy=None):
    ap = argparse.ArgumentParser(
        description="CTAmap 1949—1990 边界直线段只读审计（WGS84 大地线米制）")
    ap.add_argument("--years", default="1949-1990")
    ap.add_argument("--levels", nargs="+", default=["province", "prefecture", "county"],
                    choices=["province", "prefecture", "county"])
    ap.add_argument("--out", default=os.environ.get(ENV_OUT))
    ap.add_argument("--manifest", default=os.environ.get(ENV_MANIFEST))
    ap.add_argument("--r1-dir", default=os.environ.get(ENV_R1_DIR))
    ap.add_argument("--b-dir", default=os.environ.get(ENV_B_DIR))
    ap.add_argument("--c-dir", default=os.environ.get(ENV_C_DIR))
    ap.add_argument("--legacy-module", default=None,
                    help="qa/audit_native_topology.py 显式路径（只读 import）")
    ap.add_argument("--province")
    ap.add_argument("--tag")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--allow-unverified", action="store_true")
    ap.add_argument("--legacy-sample", type=int, default=0,
                    help="仅前 N 个要素跑旧环级聚合算法作为对照（0=不跑，全量更快）")
    ap.add_argument("--stop-after-combos", type=int, default=0)
    ap.add_argument("--stage-dir", default=None,
                    help="可选暂存目录；逐组合落盘后复制回 --out 并核 SHA")
    for key, default in DEFAULTS.items():
        ap.add_argument("--" + key.replace("_", "-"), dest=key, type=type(default),
                        default=None)
    args = ap.parse_args(argv)
    if legacy is None:
        legacy = _load_legacy(args.legacy_module)
    if not args.out:
        raise SystemExit("必须显式给出 --out 或环境变量 " + ENV_OUT)
    if not args.manifest:
        raise SystemExit("必须显式给出 --manifest 或环境变量 " + ENV_MANIFEST)
    if not args.r1_dir:
        raise SystemExit("必须显式给出 --r1-dir 或环境变量 " + ENV_R1_DIR)
    if args.allow_unverified and not args.tag:
        raise SystemExit("--allow-unverified 仅用于开发试跑，必须同时给 --tag")
    b_dir = args.b_dir or str(Path(args.r1_dir))
    c_dir = args.c_dir or str(Path(args.r1_dir))
    cfg = build_config(args)
    years = parse_years(args.years)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest(args.manifest)
    sha_cache_path = out_dir / "_sha_cache.json"
    sha_cache = _load_json(sha_cache_path, {})
    if not isinstance(sha_cache, dict):
        sha_cache = {}

    report_path = out_dir / ("_run_report" + (f".{args.tag}" if args.tag else "") + ".json")
    report = _load_json(report_path, {})
    if not isinstance(report, dict) or report.get("schema") != SCHEMA + ".run":
        report = {"schema": SCHEMA + ".run", "started_utc": utc_now(),
                  "combos": {}, "sources": {}}
    report["metric"] = METRIC
    report["thresholds"] = cfg
    report["tool_sha256"] = tool_sha256()
    report["updated_utc"] = utc_now()

    total = len(years) * len(args.levels)
    done = 0
    for year in years:
        src = resolve_source(year, manifest,
                             {"r1_dir": args.r1_dir, "b_dir": b_dir,
                              "c_dir": c_dir}, sha_cache,
                             allow_unverified=args.allow_unverified)
        report["sources"][str(year)] = {k: src[k] for k in
                                        ("status", "path", "sha256", "expected_sha256",
                                         "expected_bytes", "basis", "candidates", "notes")}
        _write_json_atomic(sha_cache_path, sha_cache)
        if src["status"] not in ("verified", "forced"):
            for level in args.levels:
                key = f"{year}:{level}"
                report["combos"][key] = {"status": "unverified_source",
                                         "detail": "；".join(src["notes"]) or "SHA/bytes 不符"}
                done += 1
                print(f"[skip] {key} 源未通过校验", flush=True)
            continue
        for level in args.levels:
            key = f"{year}:{level}"
            stem = f"T{year}_{level}" + (f".{args.tag}" if args.tag else "")
            cov_path = out_dir / f"{stem}.coverage.json"
            if args.resume and cov_path.is_file():
                prior = _load_json(cov_path, {})
                if _resume_ok(prior, cov_path, stem, out_dir, src["sha256"], cfg,
                              tool_fingerprint=report.get("tool_sha256")):
                    report["combos"][key] = {
                        "status": "resumed_completed",
                        "candidate_count": prior.get("candidate_count"),
                        "feature_count": prior.get("feature_count")}
                    done += 1
                    print(f"[resume] {key} 已完成，跳过", flush=True)
                    continue
            print(f"[run] {key} <- {Path(src['path']).name} ({src['status']})", flush=True)
            try:
                cov = run_level(legacy, Path(src["path"]), src["sha256"], year, level,
                                out_dir, cfg, tag=args.tag,
                                legacy_sample=args.legacy_sample,
                                stage_dir=args.stage_dir)
                report["combos"][key] = {
                    "status": "completed", "source": Path(src["path"]).name,
                    "source_status": src["status"],
                    "feature_count": cov["feature_count"],
                    "feature_evaluated": cov["feature_evaluated"],
                    "candidate_count": cov["candidate_count"],
                    "by_reason": cov["by_reason"],
                    "closure_crossing_count": cov["closure_crossing_count"],
                    "ring_count": cov["ring_count"],
                    "ring_skipped": cov["ring_skipped"],
                    "vertex_total": cov["vertex_total"],
                    "unchecked_vertex": cov["unchecked_vertex"],
                    "metric_violations": cov["metric_violations"],
                    "max_straightness": cov["max_straightness"],
                    "max_chord_over_arc": cov["max_chord_over_arc"],
                    "output_sha256": cov.get("output_sha256"),
                    "elapsed_s": cov["elapsed_s"], }
                print(f"[done] {key} features={cov['feature_count']} "
                      f"cand={cov['candidate_count']} "
                      f"long1={cov['long_single_segment_count']} "
                      f"closure_x={cov['closure_crossing_count']} "
                      f"maxstr={cov['max_straightness']} "
                      f"viol={cov['metric_violations']} t={cov['elapsed_s']}s", flush=True)
            except Exception as exc:  # noqa: BLE001
                report["combos"][key] = {"status": "failed",
                                         "error": f"{type(exc).__name__}: {exc}"}
                print(f"[fail] {key} {type(exc).__name__}: {exc}", flush=True)
            done += 1
            _write_json_atomic(report_path, report)
            if args.stop_after_combos and done >= args.stop_after_combos:
                break

    report["finished_utc"] = utc_now()
    report["combos_expected"] = total
    report["combos_processed"] = done
    bad = [k for k, v in report["combos"].items()
           if isinstance(v, dict) and v.get("status") in ("failed", "unverified_source")]
    forced = [k for k, v in report["combos"].items()
              if isinstance(v, dict) and v.get("source_status") == "forced"]
    report["combos_failed"] = len(bad)
    report["combos_forced"] = len(forced)
    _write_json_atomic(report_path, report)
    print(f"[summary] combos {done}/{total} failed={len(bad)} forced={len(forced)} "
          f"-> {report_path}", flush=True)
    if bad or forced:
        return 2
    if done < total:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
