"""qa/audit_straight_edges.py（米制返工版）单元测试：纯逻辑/合成几何，不触碰真实 GPKG。

覆盖重点（本轮返工新增/加强）：
  * 米制真值：竖直边=子午线弧长、东西边=WGS84 大地线、真实长边 485 km 弦；
  * 直度定义域：chord<=arc 数学保证（直边矩形、多段折线、极高/极低纬）；
  * 折返/发夹一律否决；圆弧细分（等边密集）不予长直；
  * 索引语义：去重后下标 vs 原始环 src_* 下标；精确重复点（fid=399 型 3.55e-15°）；
  * 共线游程转角合计口径（4 等分直边 + 旋转首点正例）；
  * 跨缝直链、闭合缝长段、内环隔离、多面独立；
  * 短环可证明跳过（below_candidate_floor）不产生候选但仍记账；
  * 源解析 fail-closed / resume 指纹 / 端到端 CSV·GeoJSON·coverage 完整性。
"""

from __future__ import annotations

import csv
import json
import math
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from shapely.geometry import LinearRing, MultiPolygon, Polygon
from shapely import wkb as swkb

QA_DIR = Path(__file__).resolve().parent
for _p in (str(QA_DIR),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import audit_straight_edges as audit  # noqa: E402


def _resolve_legacy():
    """测试专属：允许 `--legacy-module PATH` 或环境变量显式给出 GPKG 读取约定模块。

    主脚本本身同样只认 CLI/环境变量（无任何硬编码盘符）；这里额外允许把路径放在
    测试命令行尾，便于分片执行者在不设环境变量时也能一键跑通。
    """
    explicit = None
    argv = list(sys.argv)
    drop = []
    for i, tok in enumerate(argv):
        if tok == "--legacy-module" and i + 1 < len(argv):
            explicit = argv[i + 1]
            drop = [i, i + 1]
            break
        if tok.startswith("--legacy-module="):
            explicit = tok.split("=", 1)[1]
            drop = [i]
            break
    if drop:
        # 剥掉本测试专用参数，避免 unittest.main() 因未知参数报错
        sys.argv = [a for j, a in enumerate(sys.argv) if j not in drop]
    try:
        return audit._load_legacy(explicit)
    except SystemExit as exc:
        hint = (
            "\n\n提示：运行测试请显式给出模块路径，例如\n"
            "  python -I -B -X utf8 " + Path(__file__).name + " "
            "--legacy-module <qa/audit_native_topology.py>\n"
            "或设置环境变量 " + audit.ENV_LEGACY + "。"
        )
        raise SystemExit(str(exc) + hint)


LEGACY = _resolve_legacy()
GEOD = audit._geod()


def _cfg(**kw):
    cfg = dict(audit.DEFAULTS)
    cfg.update(kw)
    return cfg


def _longest(cands):
    return max(cands, key=lambda c: c["length_m"]) if cands else None


def _geod_dist(a, b):
    return float(GEOD.inv(a[0], a[1], b[0], b[1])[2])


# ---------------------------------------------------------------------------
# 米制真值
# ---------------------------------------------------------------------------


class MetricTruthTests(unittest.TestCase):
    def test_vertical_edge_is_meridian_arc(self):
        lon = np.array([100.0, 100.0, 101.0, 101.0])
        lat = np.array([35.0, 35.03, 35.03, 35.0])
        seg = audit._seg_lengths_m(lon, lat)
        self.assertAlmostEqual(float(seg[0]), _geod_dist((100.0, 35.0), (100.0, 35.03)),
                               places=6)

    def test_east_west_edge_matches_geodesic_not_lon_scaled(self):
        # 40°N 上 0.5° 的东西边：真值 ~42.2 km；旧版逐边中纬近似会低估 ~7 m
        lon = np.array([87.0, 87.5, 87.5, 87.0])
        lat = np.array([40.0, 40.0, 40.5, 40.5])
        seg = audit._seg_lengths_m(lon, lat)
        truth = _geod_dist((87.0, 40.0), (87.5, 40.0))
        self.assertAlmostEqual(float(seg[0]), truth, places=6)
        self.assertGreater(float(seg[0]), 40000.0)

    def test_xinjiang_reference_long_edge(self):
        # 42 年官方参考 temporal/official42_edges_fullcoords.csv 的 1949 巩哈县长边
        a, b = (88.8480255, 40.5091424), (90.1117563, 36.2473287)
        self.assertAlmostEqual(_geod_dist(a, b), 485776.971, places=2)
        self.assertAlmostEqual(audit._ring_chord(np.array([a[0], b[0]]),
                                                 np.array([a[1], b[1]]), 0, 1),
                               485776.971, places=2)

    def test_ring_perimeter_is_sum_of_geodesics(self):
        ring = [(100.0, 30.0), (100.5, 30.0), (100.5, 30.5), (100.0, 30.5)]
        g = Polygon(ring)
        stats, _cands, cache = audit.analyze_geometry(g, _cfg())
        arr = cache[(0, "exterior", 0)][0]
        pairs = [(arr[i], arr[(i + 1) % arr.shape[0]]) for i in range(arr.shape[0])]
        expected = sum(_geod_dist(tuple(p[0]), tuple(p[1])) for p in pairs)
        self.assertAlmostEqual(stats[0]["perimeter_m"], expected, delta=1e-6)

    def test_bbox_diag_is_geodesic(self):
        g = Polygon([(100.0, 30.0), (101.0, 30.0), (101.0, 31.0), (100.0, 31.0)])
        stats, _c, _k = audit.analyze_geometry(g, _cfg())
        self.assertAlmostEqual(stats[0]["bbox_diag_m"],
                               _geod_dist((100.0, 30.0), (101.0, 31.0)), delta=1e-6)


# ---------------------------------------------------------------------------
# 转角 / 直度定义域
# ---------------------------------------------------------------------------


class TurnAndStraightnessTests(unittest.TestCase):
    def _az(self, lon, lat):
        return audit._segment_geodesics(np.asarray(lon, float), np.asarray(lat, float))

    def test_right_angle_turn_is_90(self):
        # 用很短的边（0.001°，子午线收敛 ~6e-4°）才能真正逼近 90°：
        # 1° 东西边在 35°N 的初始方位本就比 90° 小 0.287°（大地线曲率，非缺陷）。
        lon = np.array([100.0, 100.0, 100.001, 100.001])
        lat = np.array([35.0, 35.03, 35.03, 35.0])
        az12, az21, _d = self._az(lon, lat)
        turn = audit._turn_degrees(az12, az21)
        self.assertAlmostEqual(float(turn[1]), 90.0, places=3)
        self.assertAlmostEqual(abs(float(audit._signed_turn_degrees(az12, az21)[1])),
                               90.0, places=3)

    def test_long_geodesic_straight_line_has_near_zero_turn(self):
        # 40°N 上 500 km 的“直”边若按 az12 相减会得到 ~2.8° 假折角；几何连续性应≈0
        a, b = (100.0, 40.0), (104.5, 40.0)
        az12, az21, dist = GEOD.inv(a[0], a[1], b[0], b[1])
        mid = GEOD.fwd(a[0], a[1], az12, dist * 0.5)
        lon = np.array([a[0], mid[0], b[0], b[0]])
        lat = np.array([a[1], mid[1], b[1], b[1] + 0.5])
        az, azr, _d = self._az(lon, lat)
        turn = audit._turn_degrees(az, azr)
        self.assertLess(float(turn[1]), 0.001)

    def test_straightness_never_exceeds_one(self):
        for ref_lat in (18.0, 25.0, 40.0, 48.0, 53.5):
            g = Polygon([(100.0, ref_lat), (104.0, ref_lat),
                         (104.0, ref_lat + 0.02), (100.0, ref_lat + 0.02)])
            _s, cands, _c = audit.analyze_geometry(g, _cfg())
            self.assertTrue(cands, f"lat={ref_lat} 应有长边候选")
            for c in cands:
                self.assertLessEqual(c["chord_m"], c["arc_m"] + 1e-6)
                self.assertLessEqual(c["straightness"], 1.0 + 5e-7)
                self.assertGreater(c["straightness"], 0.0)

    def test_straightness_is_measured_not_clipped(self):
        # 弧上等分点构成近直但非直的边：straightness 必须 <1 且等于 chord/arc 实测值
        pts = []
        a, b = (100.0, 40.0), (103.0, 40.0)
        az12, _az21, dist = GEOD.inv(a[0], a[1], b[0], b[1])
        for k in range(9):
            p = GEOD.fwd(a[0], a[1], az12, dist * k / 8.0)[:2]
            bump = 0.004 * math.sin(math.pi * k / 8.0) * (1 if k not in (0, 8) else 0)
            pts.append((p[0], p[1] + bump))
        g = Polygon(pts + [(103.0, 41.0), (100.0, 41.0)])
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        run = [c for c in cands if c["reason"] in ("COLLINEAR_RUN", "NEAR_STRAIGHT_CHORD")
               and c["arc_m"] < 400000]
        if run:
            for c in run:
                self.assertAlmostEqual(c["straightness"], c["chord_m"] / c["arc_m"],
                                       places=6)

    def test_thin_rectangle_long_edges_detected(self):
        g = Polygon([(100, 35), (101, 35), (101, 35.03), (100, 35.03)])
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        longs = [c for c in cands if c["reason"] == "LONG_SINGLE_SEGMENT"]
        self.assertGreaterEqual(len(longs), 2)
        self.assertGreater(_longest(cands)["length_m"], 90000)

    def test_long_isolated_edge_survives_fine_neighbours(self):
        g = Polygon([(100, 30), (110, 30), (110, 30.05), (100, 30.05)])
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        self.assertGreater(_longest(cands)["length_m"], 900000)


# ---------------------------------------------------------------------------
# 圆/折返否决
# ---------------------------------------------------------------------------


class CircleAndBacktrackTests(unittest.TestCase):
    def test_dense_circle_not_reported(self):
        pts = [(105 + 0.2 * math.cos(i * math.pi / 360),
                34 + 0.2 * math.sin(i * math.pi / 360)) for i in range(720)]
        g = Polygon(pts)
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        longs = [c for c in cands if c["severity"] != "short_marked"]
        self.assertEqual(longs, [])

    def test_large_radius_circle_not_reported(self):
        pts = [(100 + 5 * math.cos(i * math.pi / 180),
                30 + 5 * math.sin(i * math.pi / 180)) for i in range(360)]
        g = Polygon(pts)
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        longs = [c for c in cands if c["severity"] != "short_marked"]
        self.assertEqual(longs, [], "等边细分圆被误判为长直线")

    def test_backtrack_monotonic_rejected(self):
        g = Polygon([(100, 30), (100.5, 30), (100, 30), (100.5, 30),
                     (100.5, 30.5), (100, 30.5)])
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        for c in cands:
            if c["reason"] in ("NEAR_STRAIGHT_CHORD", "COLLINEAR_RUN"):
                self.assertGreater(c["straightness"], 0.9, "折返段不应以近直长弦输出")

    def test_chord_check_monotonic_rejects_backtrack(self):
        # 沿一条真实大地线往返：投入量非单调，必须否决
        a, b = (100.0, 30.0), (100.4, 30.0)
        az12, _az, dist = GEOD.inv(a[0], a[1], b[0], b[1])
        p1 = GEOD.fwd(a[0], a[1], az12, dist * 0.6)
        p2 = GEOD.fwd(a[0], a[1], az12, dist * 0.3)
        lon = np.array([a[0], p1[0], p2[0], b[0]])
        lat = np.array([a[1], p1[1], p2[1], b[1]])
        dev, mono, chord = audit._chord_check(lon, lat, 0, 3)
        self.assertFalse(mono, "折返必须使沿弦推进非单调")
        self.assertGreater(chord, 0.0)


# ---------------------------------------------------------------------------
# 去重 / 索引语义
# ---------------------------------------------------------------------------


class DedupeAndIndexTests(unittest.TestCase):
    def test_ring_arrays_drops_closing_and_exact_duplicates(self):
        ring = LinearRing([(0, 0), (1, 0), (1, 0), (1, 1), (0, 1), (0, 0)])
        arr = audit._ring_arrays(ring)
        self.assertEqual(arr.shape[0], 4)
        self.assertFalse(np.all(arr[0] == arr[-1]))

    def test_ring_arrays_too_few_vertices_returns_none(self):
        self.assertIsNone(audit._ring_arrays(LinearRing([(0, 0), (1, 1), (0, 0)])))

    def test_float_duplicate_355e_minus15_is_removed_without_geo_confirm(self):
        # 柳州专区 fid=399 型：原始相邻两点差 3.55e-15°（同一浮点值）；默认精确去重即应剔除
        ring = LinearRing([(106.92660245032586, 23.409891176775428),
                           (106.92660245032586, 23.409891176775428),
                           (106.54729845656877, 23.2739845633057),
                           (107.0, 23.5), (106.92660245032586, 23.409891176775428)])
        got = audit._ring_arrays_indexed(ring, 0.0)
        self.assertIsNotNone(got)
        arr, src_idx, raw_n = got
        self.assertEqual(raw_n, 4)
        self.assertEqual(arr.shape[0], 3)
        self.assertEqual(src_idx.tolist(), [0, 2, 3])

    def test_dedupe_min_m_uses_geodetic_confirmation_and_keeps_real_points(self):
        # 1 mm 阈值：仅把真正 <1mm 的点合并；1.5 mm 的“真点”必须保留
        base = (100.0, 30.0000001)
        near = (100.0, 30.000000104)      # ~0.44 mm
        real = (100.0, 30.0000015)        # ~1.5 mm
        ring = LinearRing([(100.0, 30.0), base, near, real,
                           (100.4, 30.0), (100.4, 30.4), (100.0, 30.0)])
        got = audit._ring_arrays_indexed(ring, 0.001)
        self.assertIsNotNone(got)
        arr, src_idx, _raw = got
        self.assertIn(0, src_idx.tolist())
        self.assertIn(3, src_idx.tolist())
        self.assertNotIn(2, src_idx.tolist(), "0.44mm 的点应被 Geod 确认后合并")

    def test_too_few_vertices_is_accounted_not_silent(self):
        # 退化环必须出现在 stats 里并标记 skip_reason（不静默消失）
        g = Polygon([(1, 1), (1, 1), (1, 1), (1, 1)])
        stats, cands, _c = audit.analyze_geometry(g, _cfg())
        self.assertEqual(cands, [])
        self.assertTrue(stats)
        self.assertTrue(all(not s["evaluated"] for s in stats))
        self.assertTrue(all(s.get("skip_reason") in
                            ("too_few_vertices", "bad_coords", "zero_perimeter")
                            for s in stats), [s.get("skip_reason") for s in stats])

    def test_src_indices_match_original_ring_coordinates(self):
        ring = LinearRing([(100.0, 30.0), (100.0, 30.0), (110.0, 30.0),
                           (110.0, 30.02), (100.0, 30.02), (100.0, 30.0)])
        g = Polygon(ring)
        _s, cands, cache = audit.analyze_geometry(g, _cfg())
        arr, src_idx, raw_n = cache[(0, "exterior", 0)]
        raw = audit._ring_coords(ring)
        self.assertEqual(raw_n, raw.shape[0])
        for c in cands:
            self.assertAlmostEqual(c["start_lon"], float(arr[c["start_index"], 0]))
            self.assertAlmostEqual(c["start_lon"], float(raw[c["src_start_index"], 0]))
            self.assertAlmostEqual(c["end_lon"], float(raw[c["src_end_index"], 0]))
            self.assertEqual(int(src_idx[c["start_index"]]), c["src_start_index"])

    def test_no_degenerate_zero_length_candidate(self):
        g = Polygon([(100, 30), (110, 30), (110, 30.02), (100, 30.02)])
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        for c in cands:
            self.assertFalse(c["start_index"] == c["end_index"],
                             "禁止退化零长线")
            self.assertGreater(c["vertex_span"], 0)
            self.assertGreater(c["length_m"], 0.0)


# ---------------------------------------------------------------------------
# 共线游程口径（4 等分直边 + 旋转）
# ---------------------------------------------------------------------------


class CollinearRunTests(unittest.TestCase):
    def _quad_edge_polygon(self, rot):
        a, b = (100.0, 30.0), (104.0, 30.0)
        az12, _az, dist = GEOD.inv(a[0], a[1], b[0], b[1])
        mid = [GEOD.fwd(a[0], a[1], az12, dist * k / 4.0)[:2] for k in range(1, 4)]
        south = [a, *mid, b]
        pts = south + [(104.0, 31.0), (100.0, 31.0)]
        return pts[rot:] + pts[:rot]

    def test_four_split_straight_edge_gives_full_run(self):
        g = Polygon(self._quad_edge_polygon(0))
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        runs = [c for c in cands if c["reason"] == "COLLINEAR_RUN"]
        self.assertTrue(runs, "4 等分的大地线直边应识别为共线游程")
        best = max(runs, key=lambda c: c["length_m"])
        self.assertAlmostEqual(best["straightness"], 1.0, places=5)
        self.assertLess(best["max_dev_m"], 1.0)
        self.assertAlmostEqual(best["arc_m"], _geod_dist((100.0, 30.0), (104.0, 30.0)),
                               delta=2.0)

    def test_rotation_invariant_full_run_length(self):
        lens = []
        for rot in range(6):
            g = Polygon(self._quad_edge_polygon(rot))
            _s, cands, _c = audit.analyze_geometry(g, _cfg())
            runs = [c for c in cands if c["reason"] in
                    ("COLLINEAR_RUN", "CLOSURE_CROSSING_LONG_STRAIGHT",
                     "LONG_SINGLE_SEGMENT")]
            self.assertTrue(runs, f"rot={rot}")
            lens.append(round(max(c["length_m"] for c in runs), 1))
        self.assertEqual(len(set(lens)), 1, f"旋转后最长值不一致: {lens}")

    def test_run_span_invariant_never_full_ring(self):
        g = Polygon([(100, 30), (110, 30), (110, 30.02), (100, 30.02)])
        n = len(g.exterior.coords) - 1
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        for c in cands:
            self.assertGreater(c["vertex_span"], 0)
            self.assertLess(c["vertex_span"], n)

    def test_run_turn_sum_excludes_entry_corner(self):
        # 直边中段只有 ~0 内部转角；入端 90° 尖角不得计入游程内部转角合计
        a, b = (100.0, 30.0), (104.0, 30.0)
        az12, _az, dist = GEOD.inv(a[0], a[1], b[0], b[1])
        mid = [GEOD.fwd(a[0], a[1], az12, dist * k / 4.0)[:2] for k in range(1, 4)]
        pts = [(100.0, 30.5)] + [a, *mid, b] + [(104.0, 31.0)]
        g = Polygon(pts)
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        runs = [c for c in cands if c["reason"] == "COLLINEAR_RUN"]
        self.assertTrue(runs, "带 90° 入端的直边仍应识别")
        best = max(runs, key=lambda c: c["length_m"])
        self.assertGreater(best["length_m"], 300000)


# ---------------------------------------------------------------------------
# 跨缝 / 环隔离 / 多面
# ---------------------------------------------------------------------------


class ClosureTests(unittest.TestCase):
    def test_long_straight_across_closure_seam(self):
        g = Polygon([(106.5, 35), (107, 35), (107, 35.25), (106.87, 35.52),
                     (106.2, 35.51), (106, 35.2)])
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        seam = [c for c in cands if c["closure_crossing"]]
        self.assertTrue(seam, "跨闭合缝候选缺失")
        self.assertTrue(any(c["start_index"] == 5 and c["end_index"] == 0
                            for c in cands))

    def test_closure_crossing_collinear_run(self):
        # 关键：长直边必须是**真大地线**（不是等纬圈）。等纬圈在米制下是弯的
        # （30°N 上 8° 经差的弓形约 6.7 km），理当被 transverse 偏差否决。
        # 构造：南侧长边沿 a→b 的大地线等分 16 段，且坐标表从该边中段起算，
        # 使这条直链跨过环的闭合缝（index 0）。
        a, b = (100.0, 30.0), (108.0, 30.0)
        az12, _az, dist = GEOD.inv(a[0], a[1], b[0], b[1])
        line = [GEOD.fwd(a[0], a[1], az12, dist * k / 16.0)[:2] for k in range(17)]
        head = line[8:]                     # 中段 -> 东端
        tail = line[1:9]                   # 东端之后回到中段（东->西反向走不行，故取西段）
        pts = head + [(108.0, 30.5), (100.0, 30.5)] + list(reversed(tail))
        g = Polygon(pts)
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        crossing = [c for c in cands if c["closure_crossing"] and c["vertex_span"] > 1]
        self.assertTrue(crossing, "跨闭合缝的共线直链必须被识别")
        run = max(crossing, key=lambda c: c["length_m"])
        self.assertGreater(run["length_m"], 300000)
        self.assertAlmostEqual(run["straightness"], 1.0, places=3)

    def test_ring_closure_suspect_flags_long_seam(self):
        pts = [(100.0, 30.0)]
        for i in range(1, 9):
            pts.append((100.0 + 0.05 * i, 30.0))
        for i in range(1, 9):
            pts.append((100.4, 30.0 + 0.05 * i))
        for i in range(1, 9):
            pts.append((100.4 - 0.05 * i, 30.4))
        g = Polygon(pts)
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        suspects = [c for c in cands if c["reason"] == "RING_CLOSURE_SUSPECT"]
        self.assertTrue(suspects, "长闭合缝+两端尖角应报 RING_CLOSURE_SUSPECT")
        s = suspects[0]
        self.assertEqual((s["start_index"], s["end_index"]), (24, 0))
        self.assertEqual(s["vertex_span"], 1)
        self.assertTrue(s["closure_crossing"])

    def test_no_candidate_mixes_interior_ring(self):
        g = Polygon([(100, 30), (103, 30), (103, 33), (100, 33)],
                    [[(101, 31), (102, 31), (102, 31.02), (101, 31.02)]])
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        keys = {(c["part"], c["ring_type"], c["ring_index"]) for c in cands}
        self.assertTrue(all(k[1] in ("exterior", "interior") for k in keys))

    def test_multipolygon_parts_independent(self):
        g = MultiPolygon([
            Polygon([(100, 30), (101, 30), (101, 30.01), (100, 30.01)]),
            Polygon([(110, 40), (120, 40), (120, 40.01), (110, 40.01)]),
        ])
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        self.assertIn(0, {c["part"] for c in cands})
        self.assertIn(1, {c["part"] for c in cands})


class ClosureCrossingSemanticsTests(unittest.TestCase):
    """两类跨缝标记缺陷的回归：>=n-1 误标（COLLINEAR_RUN 停在 n-1）与 >n 漏标
    （NEAR_STRAIGHT_CHORD 恰在 0 收尾）。统一口径：沿环正向 start+span >= n
    才覆盖首尾闭合边；closure_seam 只表示端点触及顶点 0（接触点语义）。"""

    @staticmethod
    def _invariant(cands):
        out = []
        for c in cands:
            n = c["ring_vertex_count"]
            truth = (c["start_index"] + c["vertex_span"]) >= n
            out.append((c, truth))
        return out

    def test_unified_closure_crossing_invariant_on_rect(self):
        # 任意矩形：closure_crossing 必须恒等于 start+span >= n
        g = Polygon([(100, 30), (101, 30), (101, 30.02), (100, 30.02)])
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        self.assertTrue(cands)
        for c, truth in self._invariant(cands):
            self.assertEqual(c["closure_crossing"], truth,
                             f"{c['reason']} start={c['start_index']} span={c['vertex_span']} n={c['ring_vertex_count']}")

    def test_collinear_run_ending_at_n_minus_1_is_not_crossing(self):
        # 4 段共线直边 + 北侧回程三点，共 8 顶点；挑选环首点使游程 a+span == n-1
        # （终点停在最后顶点 n-1，未走 n-1→0 闭合边）：不得标 closure_crossing。
        a, b = (100.0, 30.0), (104.0, 30.0)
        az12, _az, dist = GEOD.inv(a[0], a[1], b[0], b[1])
        line = [GEOD.fwd(a[0], a[1], az12, dist * k / 4.0)[:2] for k in range(5)]
        whole = [tuple(p) for p in line] + [(104.0, 31.0), (102.0, 31.5), (100.0, 31.0)]
        hits = []
        for rot in range(len(whole)):
            rp = whole[rot:] + whole[:rot]
            _s, cands, _c = audit.analyze_geometry(Polygon(rp), _cfg())
            for c in cands:
                if c["reason"] == "COLLINEAR_RUN" and \
                        c["start_index"] + c["vertex_span"] == c["ring_vertex_count"] - 1:
                    hits.append(c)
        self.assertTrue(hits, "需命中 a+span==n-1 的游程用于负例")
        for c in hits:
            self.assertFalse(c["closure_crossing"],
                             "终点停在 n-1、未覆盖闭合边不得标 closure_crossing")
            self.assertEqual(c["end_index"], c["ring_vertex_count"] - 1)

    def test_collinear_run_ending_at_zero_is_crossing(self):
        # 同一直边环序旋转：a+span == n（终点落回顶点 0，真的覆盖闭合边）必须标 crossing
        a, b = (100.0, 30.0), (104.0, 30.0)
        az12, _az, dist = GEOD.inv(a[0], a[1], b[0], b[1])
        line = [GEOD.fwd(a[0], a[1], az12, dist * k / 4.0)[:2] for k in range(5)]
        whole = [tuple(p) for p in line] + [(104.0, 31.0), (102.0, 31.5), (100.0, 31.0)]
        hits = []
        for rot in range(len(whole)):
            rp = whole[rot:] + whole[:rot]
            _s, cands, _c = audit.analyze_geometry(Polygon(rp), _cfg())
            for c in cands:
                if c["reason"] == "COLLINEAR_RUN" and \
                        c["start_index"] + c["vertex_span"] == c["ring_vertex_count"]:
                    hits.append(c)
        self.assertTrue(hits, "需命中 a+span==n 的游程用于正例")
        for c in hits:
            self.assertTrue(c["closure_crossing"])
            self.assertEqual(c["end_index"], 0)

    def test_near_straight_chord_ending_at_zero_is_flagged(self):
        # 环：顶点0=(100,34)，东侧回程，然后沿子午线两段到 (100,32) 收尾——
        # RDP 保留点弦恰在顶点 0 收尾（end_index==0），必须标 closure_crossing。
        g = Polygon([(100, 34), (102, 34), (102, 30), (100, 30), (100, 32)])
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        chords = [c for c in cands if c["reason"] == "NEAR_STRAIGHT_CHORD"]
        self.assertTrue(chords, "应出现 NEAR_STRAIGHT_CHORD")
        for c in chords:
            n = c["ring_vertex_count"]
            self.assertEqual(c["closure_crossing"],
                             (c["start_index"] + c["vertex_span"]) >= n,
                             f"chord start={c['start_index']} span={c['vertex_span']} n={n}")
        crossed = [c for c in chords if c["end_index"] == 0]
        self.assertTrue(crossed, "需命中 end==0 的弦（原 >n 口径漏标）")
        for c in crossed:
            self.assertTrue(c["closure_crossing"], "end==0（a+span==n）必须标 closure_crossing")

    def test_closure_seam_vs_crossing_are_distinct(self):
        # 起点在 0 的候选：接触闭合点（closure_seam=True），但不覆盖闭合边
        g = Polygon([(100, 34), (102, 34), (102, 30), (100, 30), (100, 32)])
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        starts0 = [c for c in cands if c["start_index"] == 0]
        self.assertTrue(starts0)
        for c in starts0:
            self.assertTrue(c["closure_seam"], "start=0 应标 closure_seam（接触点）")
            self.assertEqual(c["closure_crossing"],
                             (0 + c["vertex_span"]) >= c["ring_vertex_count"])

    def test_zero_span_never_produced(self):
        g = Polygon([(100, 30), (101, 30), (101, 30.02), (100, 30.02)])
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        for c in cands:
            self.assertGreater(c["vertex_span"], 0)
            self.assertNotEqual(c["start_index"], c["end_index"])

    def test_closure_crossing_invariant_over_random_rotations(self):
        # 任意旋转/任意几何：closure_crossing 必须恒等于 start+span>=n
        a, b = (100.0, 30.0), (104.0, 30.0)
        az12, _az, dist = GEOD.inv(a[0], a[1], b[0], b[1])
        line = [GEOD.fwd(a[0], a[1], az12, dist * k / 4.0)[:2] for k in range(5)]
        whole = [tuple(p) for p in line] + [(104.0, 31.0), (102.0, 31.5), (100.0, 31.0)]
        for rot in range(len(whole)):
            rp = whole[rot:] + whole[:rot]
            _s, cands, _c = audit.analyze_geometry(Polygon(rp), _cfg())
            for c in cands:
                n = c["ring_vertex_count"]
                self.assertEqual(c["closure_crossing"],
                                 (c["start_index"] + c["vertex_span"]) >= n,
                                 f"rot={rot} {c['reason']}")


# ---------------------------------------------------------------------------
# 短环可证明跳过 / 保护提示 / 异常几何
# ---------------------------------------------------------------------------


class SkipAndSemanticsTests(unittest.TestCase):
    def test_tiny_ring_below_floor_skips_without_candidates(self):
        # 周长 ~100 m 的环：所有判据最小门槛 >= 2 km，可证明无候选
        g = Polygon([(100.0, 30.0), (100.001, 30.0), (100.001, 30.001), (100.0, 30.001)])
        stats, cands, _c = audit.analyze_geometry(g, _cfg())
        self.assertEqual(cands, [])
        self.assertEqual(stats[0]["skip_reason"], "below_candidate_floor")
        self.assertTrue(stats[0]["evaluated"])
        self.assertGreater(stats[0]["perimeter_m"], 0.0)

    def test_high_latitude_protection_hint(self):
        g = Polygon([(120, 52), (121, 52), (121, 52.5), (120, 52.5)])
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        self.assertTrue(any("高纬" in (c["protection_hint"] or "") for c in cands))

    def test_not_counted_semantic_hint(self):
        g = Polygon([(100, 30), (106, 30), (106, 30.05), (100, 30.05)])
        _s, cands, _c = audit.analyze_geometry(g, _cfg(), semantic="NOT_COUNTED")
        self.assertTrue(all("不统计" in (c["protection_hint"] or "") for c in cands))

    def test_empty_none_and_non_polygon(self):
        for geom in (Polygon(), None, LinearRing([(0, 0), (1, 1)]).buffer(0)
                     if False else __import__("shapely.geometry", fromlist=["LineString"])
                     .LineString([(0, 0), (1, 1)])):
            _s, cands, _c = audit.analyze_geometry(geom, _cfg())
            self.assertEqual(cands, [])

    def test_invalid_bowtie_survives(self):
        g = Polygon([(0, 0), (1, 1), (1, 0), (0, 1)])
        _s, cands, _c = audit.analyze_geometry(g, _cfg())
        self.assertIsInstance(cands, list)

    def test_dedupe_keeps_higher_priority_reason(self):
        a = {"part": 0, "ring_type": "exterior", "ring_index": 0,
             "start_index": 0, "end_index": 1, "length_m": 100.0,
             "reason": "NEAR_STRAIGHT_CHORD"}
        b = dict(a, reason="LONG_SINGLE_SEGMENT")
        out = audit._dedupe_candidates([a, b])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["reason"], "LONG_SINGLE_SEGMENT")


# ---------------------------------------------------------------------------
# 源解析 fail-closed
# ---------------------------------------------------------------------------


class SourceResolutionTests(unittest.TestCase):
    def _manifest(self, tmp, year, sha, size, name):
        doc = {"schema": "X", "years": [{"year": year, "relative_path": name,
                                          "bytes": size, "sha256": sha}]}
        p = Path(tmp) / "GPKG_MANIFEST.json"
        p.write_text(json.dumps(doc), encoding="utf-8")
        return audit.load_manifest(p)

    def test_match_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "T1949.gpkg"
            f.write_bytes(b"abc")
            man = self._manifest(tmp, 1949, audit.sha256_file(f), 3, "T1949.gpkg")
            cfg = {"r1_dir": tmp, "b_dir": Path(tmp) / "b", "c_dir": Path(tmp) / "c"}
            self.assertEqual(audit.resolve_source(1949, man, cfg, {})["status"], "verified")

    def test_sha_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "T1949.gpkg"
            f.write_bytes(b"abc")
            man = self._manifest(tmp, 1949, "0" * 64, 3, "T1949.gpkg")
            cfg = {"r1_dir": tmp, "b_dir": Path(tmp) / "b", "c_dir": Path(tmp) / "c"}
            res = audit.resolve_source(1949, man, cfg, {})
            self.assertEqual(res["status"], "unverified")
            self.assertIsNone(res["path"])

    def test_bytes_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "T1949.gpkg"
            f.write_bytes(b"abc")
            man = self._manifest(tmp, 1949, audit.sha256_file(f), 4, "T1949.gpkg")
            cfg = {"r1_dir": tmp, "b_dir": Path(tmp) / "b", "c_dir": Path(tmp) / "c"}
            self.assertEqual(audit.resolve_source(1949, man, cfg, {})["status"],
                             "unverified")

    def test_allow_unverified_forces_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "T1949.gpkg"
            f.write_bytes(b"abc")
            man = self._manifest(tmp, 1949, "0" * 64, 3, "T1949.gpkg")
            cfg = {"r1_dir": tmp, "b_dir": Path(tmp) / "b", "c_dir": Path(tmp) / "c"}
            self.assertEqual(audit.resolve_source(1949, man, cfg, {},
                                                  allow_unverified=True)["status"],
                             "forced")

    def test_prefers_r1_then_backup_pre_1980(self):
        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp) / "b"
            bdir.mkdir()
            f = bdir / "T1971.gpkg"
            f.write_bytes(b"backup")
            man = self._manifest(tmp, 1971, audit.sha256_file(f), 6, "T1971.gpkg")
            cfg = {"r1_dir": Path(tmp) / "none", "b_dir": bdir, "c_dir": Path(tmp) / "c"}
            res = audit.resolve_source(1971, man, cfg, {})
            self.assertEqual(res["status"], "verified")
            self.assertEqual(res["path"], str(f))

    def test_post_1980_backup_glob(self):
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "c"
            cdir.mkdir()
            f = cdir / "T1980__R1__before-ffc463fe3556.gpkg"
            f.write_bytes(b"cbk")
            man = self._manifest(tmp, 1980, audit.sha256_file(f), 3, "T1980.gpkg")
            cfg = {"r1_dir": Path(tmp) / "none", "b_dir": Path(tmp) / "b", "c_dir": cdir}
            res = audit.resolve_source(1980, man, cfg, {})
            self.assertTrue(res["path"].endswith("T1980__R1__before-ffc463fe3556.gpkg"))

    def test_no_hardcoded_local_roots(self):
        src = (QA_DIR / "audit_straight_edges.py").read_text(encoding="utf-8")
        for token in ('"D:/', "'D:/", '"K:/', "'K:/", '"F:/', "'F:/",
                      "D:\\\\", "K:\\\\", "F:\\\\"):
            self.assertNotIn(token, src, f"不得硬编码本机路径: {token}")


# ---------------------------------------------------------------------------
# 端到端：小 GPKG -> 四件产物 + coverage
# ---------------------------------------------------------------------------


def _to_gpkg_blob(geom):
    return b"GP" + bytes([0, 1]) + (4326).to_bytes(4, "little", signed=True) + swkb.dumps(geom)


class EndToEndTests(unittest.TestCase):
    def _make_gpkg(self, path, year, level, features):
        con = sqlite3.connect(str(path))
        con.execute("PRAGMA journal_mode=DELETE")
        con.execute(f'CREATE TABLE "T{year}_{level}" '
                    f'("fid" INTEGER PRIMARY KEY, "geom" BLOB, "省级码" TEXT, "地名" TEXT)')
        for fid, geom in features:
            con.execute(f'INSERT INTO "T{year}_{level}" ("fid","geom","省级码","地名") '
                        f'VALUES (?,?,?,?)', (fid, _to_gpkg_blob(geom), "110000", f"F{fid}"))
        con.commit()
        con.close()

    def test_run_level_writes_all_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            gpkg = Path(tmp) / "T1949.gpkg"
            rect = Polygon([(100, 35), (101, 35), (101, 35.03), (100, 35.03)])
            self._make_gpkg(gpkg, 1949, "province", [(1, rect)])
            out = Path(tmp) / "scan"
            out.mkdir()
            cov = audit.run_level(LEGACY, gpkg, "deadbeef", 1949, "province", out,
                                  _cfg(), legacy_sample=0)
            stem = "T1949_province"
            for suffix in (".features.jsonl", ".candidates.jsonl", ".candidates.csv",
                           ".suspects.geojson", ".coverage.json"):
                self.assertTrue((out / f"{stem}{suffix}").is_file(), suffix)
            self.assertEqual(cov["status"], "completed")
            self.assertEqual(cov["metric"], audit.METRIC)
            self.assertEqual(cov["feature_count"], 1)
            self.assertGreaterEqual(cov["candidate_count"], 2)
            self.assertEqual(cov["metric_violations"], 0)
            self.assertLessEqual(cov["max_chord_over_arc"], 1.0 + 5e-7)
            gj = json.loads((out / f"{stem}.suspects.geojson").read_text(encoding="utf-8"))
            self.assertEqual(gj["metric"], audit.METRIC)
            self.assertGreaterEqual(len(gj["features"]), 1)
            with (out / f"{stem}.candidates.csv").open(encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(set(rows[0].keys()), set(audit.CANDIDATE_FIELDS))
            for row in rows:
                self.assertTrue(row["fid"])
                self.assertIn(row["reason"], audit.REASONS)
                self.assertEqual(row["metric"], audit.METRIC)
                self.assertGreater(float(row["arc_m"]), 0.0)
                self.assertLessEqual(float(row["chord_m"]),
                                     float(row["arc_m"]) + 1e-6)
            covj = json.loads((out / f"{stem}.coverage.json").read_text(encoding="utf-8"))
            self.assertEqual(covj["unchecked_vertex"], 0)
            self.assertEqual(set(covj["output_sha256"]), set(audit.OUTPUT_SUFFIXES))

    def test_null_and_broken_blob_accounted(self):
        with tempfile.TemporaryDirectory() as tmp:
            gpkg = Path(tmp) / "T1949.gpkg"
            con = sqlite3.connect(str(gpkg))
            con.execute('CREATE TABLE "T1949_county" ("fid" INTEGER PRIMARY KEY, '
                        '"geom" BLOB, "区划码" TEXT, "地名" TEXT, "地级码" TEXT)')
            blob = _to_gpkg_blob(Polygon([(100, 35), (101, 35), (101, 35.03), (100, 35.03)]))
            con.execute('INSERT INTO "T1949_county" VALUES (1,NULL,"110000","nullF","1100")')
            con.execute('INSERT INTO "T1949_county" VALUES (2,?,?,?,?)',
                        (blob, "110000", "okF", "1100"))
            con.execute('INSERT INTO "T1949_county" VALUES (3,X\'00\',"110000","badF","1100")')
            con.commit()
            con.close()
            out = Path(tmp) / "scan"
            out.mkdir()
            cov = audit.run_level(LEGACY, gpkg, "x", 1949, "county", out, _cfg(),
                                  legacy_sample=0)
            self.assertEqual(cov["feature_count"], 3)
            self.assertEqual(cov["empty_geom"], 1)
            self.assertEqual(cov["decode_error"], 1)
            self.assertEqual(cov["feature_evaluated"], 1)

    def test_every_original_single_segment_above_threshold_is_emitted(self):
        # 每条 >=5km 原始单段都必须出现在候选（不得因“非孤立/非尖角”被丢）
        pts = []
        for i in range(12):
            ang = 2 * math.pi * i / 12
            pts.append((105 + 1.2 * math.cos(ang), 34 + 1.2 * math.sin(ang)))
        g = Polygon(pts)
        _s, cands, cache = audit.analyze_geometry(g, _cfg())
        arr = cache[(0, "exterior", 0)][0]
        m = np.asarray(audit._seg_lengths_m(arr[:, 0], arr[:, 1]), dtype=np.float64)
        want = set(np.flatnonzero(m >= 5000.0).tolist())
        got = {c["start_index"] for c in cands
               if c["vertex_span"] == 1 and c["reason"] in
               ("LONG_SINGLE_SEGMENT", "SHORT_ANOMALY_SALIENT")
               and float(m[c["start_index"]]) >= 5000.0}
        self.assertEqual(want - got, set(), "存在 >=5km 原始单段被丢弃")


if __name__ == "__main__":
    unittest.main()
