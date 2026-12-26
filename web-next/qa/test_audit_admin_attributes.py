#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qa/audit_admin_attributes.py 的单元测试。

覆盖：
- 年份解析、区划码/空白/乱码/网页残片判定、载体识别；
- 多年代列（G1 1949–1979 / G2 1980–1989 / G3 1990–1994 / G4 1995–1999 / G5 2000+）；
- 生效数据源优先级（1995–1999 必须真正 R2、approved NLD overlay 2011–2026、R1 其余），
  1995–1999 缺 R2 或 2011–2026 缺 approved NLD 时默认阻断，研究诊断才允许显式回退 R1；
- 只读 SQLite（不取 geom、query_only、-wal 保护）；
- 各类检查与“真实问题 / 历史合法例外 / 疑点”分类；
- 低置信判定、现代名串旧年、父级一致性、前缀；
- 端到端写盘（含覆盖/空缺汇总、无私有路径、输出独占 5 个文件）。

仅用 Python 标准库 unittest，fixtures 全部写入临时目录。
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (str(HERE), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import audit_admin_attributes as m  # noqa: E402


def make_db(path: Path, tables: dict):
    """tables: {table_name: (columns_sql_list_with_fid_geom, rows_list_of_tuples)}"""
    con = sqlite3.connect(str(path))
    for table, (cols, rows) in tables.items():
        con.execute(f'CREATE TABLE "{table}" ({", ".join(cols)})')
        if rows:
            placeholders = ",".join("?" for _ in cols)
            con.executemany(f'INSERT INTO "{table}" VALUES ({placeholders})', rows)
    con.commit()
    con.close()


def find(findings, check, fid=None, year=None):
    out = []
    for f in findings:
        if f["check"] != check:
            continue
        if fid is not None and f["fid"] != fid:
            continue
        if year is not None and f["year"] != year:
            continue
        out.append(f)
    return out


def base_province_cols():
    return ["fid", "省", "省级码", "省类型", "year", "变动状态标记", "备注", "rc_key"]


def base_pref_cols():
    return [
        "fid", "地名", "区划码", "地级", "地级码", "地级类",
        "省级", "省级码", "year", "变动状态标记", "备注", "rc_key",
    ]


def base_county_cols():
    return [
        "fid", "地名", "区划码", "县级", "县级码", "县级类",
        "地级", "地级码", "地级类", "省级", "省级码", "year",
        "变动状态标记", "备注", "rc_key",
    ]


def prov_row(fid, name, code, typ="省", year=2000, status="", remark="", rc="", **extra):
    d = {
        "fid": fid, "省": name, "省级码": code, "省类型": typ,
        "year": year, "变动状态标记": status, "备注": remark, "rc_key": rc,
    }
    d.update(extra)
    return d


def pref_row(fid, name, code, prov_name, prov_code, typ="地级市", year=2000,
             status="", remark="", rc="", **extra):
    d = {
        "fid": fid, "地名": name, "区划码": code, "地级": name, "地级码": code,
        "地级类": typ, "省级": prov_name, "省级码": prov_code, "year": year,
        "变动状态标记": status, "备注": remark, "rc_key": rc,
    }
    d.update(extra)
    return d


def county_row(fid, name, code, pref_name, pref_code, prov_name, prov_code,
               typ="县", year=2000, status="", remark="", rc="", **extra):
    d = {
        "fid": fid, "地名": name, "区划码": code, "县级": name, "县级码": code,
        "县级类": typ, "地级": pref_name, "地级码": pref_code, "地级类": "地级市",
        "省级": prov_name, "省级码": prov_code, "year": year,
        "变动状态标记": status, "备注": remark, "rc_key": rc,
    }
    d.update(extra)
    return d


class TestHelpers(unittest.TestCase):
    def test_parse_years(self):
        self.assertIsNone(m.parse_years(""))
        self.assertEqual(m.parse_years("1949-1951,2026"), [1949, 1950, 1951, 2026])
        self.assertEqual(m.parse_years("2026,1949"), [1949, 2026])

    def test_text_helpers(self):
        self.assertTrue(m.has_whitespace("北京 市"))
        self.assertTrue(m.has_whitespace("\u3000北京市"))
        self.assertFalse(m.has_whitespace("北京市"))
        self.assertTrue(m.has_garbled_text("北京\ufffd市"))
        self.assertTrue(m.has_garbled_text("北京\x00市"))
        self.assertTrue(m.has_garbled_text("锟斤拷"))
        self.assertFalse(m.has_garbled_text("北京市"))
        self.assertTrue(m.has_web_remnant("（责任编辑： 郭桢 ）"))
        self.assertTrue(m.has_web_remnant("---\n---\nE-mail推荐"))
        self.assertFalse(m.has_web_remnant("国务院批准设立"))

    def test_code_helpers(self):
        self.assertTrue(m.is_6digit("110000"))
        self.assertFalse(m.is_6digit("11000"))
        self.assertFalse(m.is_6digit("1100000"))
        self.assertFalse(m.is_6digit("11000a"))
        self.assertTrue(m.is_placeholder_code("0"))
        self.assertTrue(m.is_placeholder_code("000000"))
        self.assertFalse(m.is_placeholder_code("110000"))


class TestColumnResolution(unittest.TestCase):
    def test_1949_province(self):
        cols = ["fid", "geom", "省", "省级码", "省类型", "ENG_NAME", "VAR_NAME",
                "FIRST_GID", "FIRST_TYPE", "year", "DOC_REF"]
        cm = m.resolve_columns(m.PROVINCE, cols)
        self.assertEqual(cm["name_col"], "省")
        self.assertEqual(cm["code_col"], "省级码")
        self.assertEqual(cm["type_col"], "省类型")

    def test_1980_unified(self):
        cols = ["fid", "geom", "year", "区划码", "地名", "常用名", "级别", "省级码",
                "省级", "省", "省类型", "地级码", "地级", "地级类", "县级类",
                "rc_key", "is_carrier", "备注"]
        cm = m.resolve_columns(m.PROVINCE, cols)
        self.assertEqual(cm["name_col"], "省")
        self.assertEqual(cm["code_col"], "省级码")
        self.assertEqual(cm["type_col"], "省类型")
        cp = m.resolve_columns(m.COUNTY, cols)
        self.assertEqual(cp["name_col"], "地名")
        self.assertEqual(cp["code_col"], "区划码")
        self.assertEqual(cp["type_col"], "县级类")
        self.assertEqual(cp["parent_code_col"], "地级码")
        self.assertEqual(cp["parent_name_col"], "地级")
        self.assertEqual(cp["prov_code_col"], "省级码")
        self.assertEqual(cp["prov_name_col"], "省级")

    def test_1990_province_type_column_absent(self):
        cols = ["fid", "geom", "省", "省级码", "rc_key"]
        cm = m.resolve_columns(m.PROVINCE, cols)
        self.assertEqual(cm["name_col"], "省")
        self.assertEqual(cm["code_col"], "省级码")
        self.assertIsNone(cm["type_col"])

    def test_2000_county(self):
        cols = ["fid", "geom", "地名", "区划码", "县级", "县级码", "县级类",
                "地级", "地级码", "地级类", "省级", "省级码", "省级类", "year"]
        cm = m.resolve_columns(m.COUNTY, cols)
        self.assertEqual(cm["name_col"], "地名")
        self.assertEqual(cm["code_col"], "区划码")
        self.assertEqual(cm["type_col"], "县级类")
        self.assertEqual(cm["parent_code_col"], "地级码")
        self.assertEqual(cm["parent_name_col"], "地级")
        self.assertEqual(cm["prov_code_col"], "省级码")
        self.assertEqual(cm["prov_name_col"], "省级")

    def test_1990_county_fallback(self):
        cols = ["fid", "geom", "省级", "省级码", "地名", "区划码", "地级",
                "地级码", "县级码", "地级类", "县级类", "rc_key"]
        cm = m.resolve_columns(m.COUNTY, cols)
        self.assertEqual(cm["name_col"], "地名")
        self.assertEqual(cm["code_col"], "区划码")
        self.assertEqual(cm["type_col"], "县级类")


class TestEffectiveSource(unittest.TestCase):
    def _tree(self, tmp: Path):
        r1 = tmp / "r1"
        r2 = tmp / "r2"
        island = tmp / "island"
        (island / "corrected").mkdir(parents=True, exist_ok=True)
        (island / "overlay").mkdir(parents=True, exist_ok=True)
        r1.mkdir()
        r2.mkdir()
        for name in ("T1949.gpkg", "T1995.gpkg", "T2011.gpkg", "T2012.gpkg"):
            (r1 / name).write_bytes(b"")
        (r2 / "T1995_R2.gpkg").write_bytes(b"")
        (island / "corrected" / "T2011_NLD.gpkg").write_bytes(b"")
        (island / "corrected" / "T2012_NLD.gpkg").write_bytes(b"")
        (island / "overlay" / "2011.json").write_text(
            json.dumps({"schema": 1, "year": 2011, "version": "R1", "status": "approved"}),
            encoding="utf-8")
        (island / "overlay" / "2012.json").write_text(
            json.dumps({"schema": 1, "year": 2012, "version": "R1", "status": "draft"}),
            encoding="utf-8")
        return r1, r2, island / "overlay"

    def test_priority(self):
        with tempfile.TemporaryDirectory() as td:
            r1, r2, island = self._tree(Path(td))
            s = m.effective_source(1949, r1, r2, island)
            self.assertEqual(s["kind"], "R1")
            self.assertEqual(s["file_name"], "T1949.gpkg")
            s = m.effective_source(1995, r1, r2, island)
            self.assertEqual(s["kind"], "R2")
            self.assertEqual(s["file_name"], "T1995_R2.gpkg")
            s = m.effective_source(2011, r1, r2, island)
            self.assertEqual(s["kind"], "NLD")
            self.assertEqual(s["file_name"], "T2011_NLD.gpkg")
            self.assertEqual(s["review_status"], "approved")
            # 未批准 NLD 回退 R1，并记录 notes
            s = m.effective_source(2012, r1, r2, island)
            self.assertEqual(s["kind"], "R1")
            self.assertEqual(s["file_name"], "T2012.gpkg")
            self.assertTrue(any("draft" in n for n in s["notes"]))
            # 无 R2 文件时回退 R1
            (r2 / "T1995_R2.gpkg").unlink()
            s = m.effective_source(1995, r1, r2, island)
            self.assertEqual(s["kind"], "R1")
            self.assertTrue(any("R2" in n for n in s["notes"]))
            with self.assertRaises(m.SourceProfileError):
                m.collect_audit([1995], r1, r2, island)

    def test_nld_requires_approved_manifest_and_strict_profile(self):
        with tempfile.TemporaryDirectory() as td:
            r1, r2, island = self._tree(Path(td))
            (island / "2011.json").unlink()
            s = m.effective_source(2011, r1, r2, island)
            self.assertEqual(s["kind"], "R1")
            self.assertTrue(any("清单" in n for n in s["notes"]))
            with self.assertRaises(m.SourceProfileError):
                m.collect_audit([2011], r1, r2, island)
            make_db(r1 / "T2011.gpkg", {
                "T2011_province": (
                    ["fid INTEGER", "geom BLOB", "省 TEXT", "省级码 TEXT", "省类型 TEXT", "year INTEGER"],
                    [(1, b"GEOM", "北京市", "110000", "直辖市", 2011)],
                ),
            })
            _findings, summary, _rows, _ = m.collect_audit(
                [2011], r1, r2, island, allow_r1_fallback=True)
            self.assertEqual(summary["by_year"]["2011"]["source"], "R1")
            self.assertTrue(summary["source_profile"]["allow_r1_fallback"])


class TestReadOnly(unittest.TestCase):
    def test_geometry_excluded_and_query_only(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "T1949.gpkg"
            make_db(p, {
                "T1949_province": (
                    ["fid INTEGER", "geom BLOB", "省 TEXT", "省级码 TEXT", "省类型 TEXT", "year INTEGER"],
                    [(1, b"GP\x00\x01" + b"x" * 1000, "北京市", "110000", "直辖市", 1949)],
                ),
            })
            con = m.open_ro(p)
            try:
                cols, rows = m.fetch_attribute_rows(con, "T1949_province")
                self.assertNotIn("geom", cols)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["省"], "北京市")
                with self.assertRaises(sqlite3.DatabaseError):
                    con.execute("INSERT INTO T1949_province (fid) VALUES (999)")
            finally:
                con.close()

    def test_wal_refused(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "T1949.gpkg"
            make_db(p, {"T1949_province": (["fid INTEGER"], [(1,)])})
            Path(str(p) + "-wal").write_bytes(b"x")
            with self.assertRaises(m.ReadOnlyError):
                m.open_ro(p)


class TestCarrierDetection(unittest.TestCase):
    def test_detection_variants(self):
        cols = base_county_cols()
        cm = m.resolve_columns(m.COUNTY, cols)
        rows = [
            {"fid": 1, "地名": "某县", "区划码": "130101", "县级类": "县",
             "变动状态标记": "", "备注": "", "rc_key": "C:130101",
             "pseudo_key": "C:130101"},
            {"fid": 2, "地名": "不统计", "区划码": "0", "县级类": "不统计",
             "变动状态标记": "AUXILIARY_CARRIER", "备注": "", "rc_key": "NA:000000:X"},
            {"fid": 3, "地名": "菱湖区管理区", "区划码": "0", "县级类": "管理区（非建制）",
             "变动状态标记": "AUXILIARY_CARRIER", "备注": "", "rc_key": ""},
            {"fid": 4, "地名": "中朝共有", "区划码": "000000", "县级类": "不统计",
             "变动状态标记": "", "备注": "", "rc_key": ""},
            {"fid": 5, "地名": "澳", "区划码": "0", "县级类": "",
             "变动状态标记": "R2_CARRIER_PATCH", "备注": "由县级面合并的上级载体；不新增边界", "rc_key": "R2:1995:x"},
            {"fid": 6, "地名": "北京", "区划码": "110000", "县级类": "县",
             "变动状态标记": "", "备注": "", "rc_key": "", "is_carrier": 1},
            {"fid": 7, "地名": "某区", "区划码": "110101", "县级类": "市辖区",
             "变动状态标记": "", "备注": "", "rc_key": "AREA:110101"},
        ]
        got = {}
        for r in rows:
            got[r["fid"]] = m.detect_carrier(r, cm)[0]
        self.assertEqual(got, {1: False, 2: True, 3: True, 4: True, 5: True, 6: True, 7: True})


class TestAuditYearChecks(unittest.TestCase):
    def _data(self, year, prov_rows, pref_rows, county_rows, prov_cols=None):
        return {
            m.PROVINCE: {"cols": prov_cols or base_province_cols(), "rows": prov_rows},
            m.PREFECTURE: {"cols": base_pref_cols(), "rows": pref_rows},
            m.COUNTY: {"cols": base_county_cols(), "rows": county_rows},
        }

    def test_name_code_text_checks(self):
        year = 2000
        prov = [
            prov_row(1, "北京市 ", "110000", typ="直辖市", year=year),           # whitespace
            prov_row(2, "天\ufffd市", "120000", typ="直辖市", year=year),        # garbled
            prov_row(3, "河北市", "12345", typ="省", year=year),                 # malformed
            prov_row(4, "", "140000", typ="省", year=year),                      # missing name
            prov_row(5, "山西", "0", typ="省", year=year),                       # placeholder non-carrier
            prov_row(6, "内外", "", typ="省", year=year),                        # missing code non-carrier
            prov_row(7, "辽宁", "210000", typ="省", year=year,
                     remark="（责任编辑： 郭桢 ）\n---\n---\nE-mail推荐"),       # web remnant
            prov_row(8, "吉林", "220000", typ="0", year=year),                   # type placeholder
        ]
        data = self._data(year, prov, [], [])
        findings, stats = m.audit_year(year, "R1", data)
        by_fid = {}
        for f in findings:
            by_fid.setdefault(f["fid"], []).append(f)

        ws = find(findings, "text_whitespace", fid=1)
        self.assertTrue(ws and ws[0]["status"] == m.REAL_PROBLEM)
        self.assertEqual(ws[0]["raw"]["省"], "北京市 ")
        self.assertTrue(find(findings, "text_garbled", fid=2))
        self.assertTrue(find(findings, "code_format_malformed", fid=3))
        self.assertTrue(find(findings, "name_missing", fid=4))
        self.assertTrue(find(findings, "code_placeholder_non_carrier", fid=5))
        self.assertTrue(find(findings, "code_missing", fid=6))
        self.assertTrue(find(findings, "text_web_remnant", fid=7))
        self.assertTrue(find(findings, "type_placeholder", fid=8))
        for f in findings:
            self.assertIn(f["status"], (m.REAL_PROBLEM, m.HISTORICAL_EXCEPTION, m.DOUBT))
            self.assertIn(f["status_zh"], ("真实问题", "历史合法例外", "疑点"))
            self.assertEqual(f["year"], year)
            self.assertIn("evidence", f)
            self.assertIn("raw", f)

    def test_duplicate_code_early_vs_modern(self):
        # 1952 地级历史代码碰撞 -> 历史合法例外 / 异名同码
        d1952 = {
            m.PREFECTURE: {
                "cols": base_pref_cols(),
                "rows": [
                    pref_row(1, "建德专区", "332800", "浙江省", "330000", typ="地区", year=1952),
                    pref_row(2, "温州专区", "332800", "浙江省", "330000", typ="地区", year=1952),
                ],
            }
        }
        f, _ = m.audit_year(1952, "R1", d1952)
        dups = find(f, "duplicate_code")
        self.assertEqual(len(dups), 2)
        self.assertTrue(all(x["status"] == m.HISTORICAL_EXCEPTION for x in dups))
        self.assertTrue(all(x["kind"] == "异名同码" for x in dups))

        # 1998 省级重码（R2 补丁澳门） -> 真实问题
        d1998 = {
            m.PROVINCE: {
                "cols": base_province_cols(),
                "rows": [
                    prov_row(34, "澳门地区", "820000", typ="未回归过渡地区", year=1998),
                    prov_row(36, "澳门", "820000", typ="R2载体", year=1998,
                             status="R2_CARRIER_PATCH",
                             remark="由县级面合并的省级补丁；不新增边界",
                             rc_key="R2:1998:province:820000:36"),
                ],
            }
        }
        f, _ = m.audit_year(1998, "R2", d1998)
        dups = find(f, "duplicate_code")
        self.assertEqual(len(dups), 2)
        self.assertTrue(all(x["status"] == m.REAL_PROBLEM and x["confidence"] == "high" for x in dups))
        self.assertTrue(all(x["kind"] == "异名同码" for x in dups))
        self.assertTrue(find(f, "non_stat_carrier", fid=36))

    def test_same_name_same_parent_diff_code(self):
        rows = [
            pref_row(1, "湖州市", "330500", "浙江省", "330000", year=1955),
            pref_row(2, "湖州市", "339002", "浙江省", "330000", year=1955),
        ]
        f, _ = m.audit_year(1955, "R1", {m.PREFECTURE: {"cols": base_pref_cols(), "rows": rows}})
        hits = find(f, "same_name_same_parent_diff_code")
        self.assertEqual(len(hits), 2)
        self.assertTrue(all(x["status"] == m.HISTORICAL_EXCEPTION for x in hits))

        rows2 = [
            county_row(1, "某县", "130101", "某市", "130100", "河北省", "130000", year=2020),
            county_row(2, "某县", "130102", "某市", "130100", "河北省", "130000", year=2020),
        ]
        f2, _ = m.audit_year(
            2020, "R1",
            {
                m.PROVINCE: {"cols": base_province_cols(), "rows": [
                    prov_row(1, "河北省", "130000", year=2020)]},
                m.PREFECTURE: {"cols": base_pref_cols(), "rows": [
                    pref_row(1, "某市", "130100", "河北省", "130000", year=2020)]},
                m.COUNTY: {"cols": base_county_cols(), "rows": rows2},
            },
        )
        hits2 = find(f2, "same_name_same_parent_diff_code")
        self.assertEqual(len(hits2), 2)
        self.assertTrue(all(x["status"] == m.DOUBT for x in hits2))

    def test_parent_checks(self):
        year = 2020
        prov = [prov_row(1, "河北省", "130000", year=year)]
        pref = [pref_row(1, "某市", "130100", "河北省", "130000", year=year)]
        county = [
            # 父码缺失（现代） -> 真实问题
            county_row(10, "甲县", "130101", "不存在市", "139900", "河北省", "130000", year=year),
            # 父名不一致（现代） -> 真实问题
            county_row(11, "乙县", "130102", "错误市名", "130100", "河北省", "130000", year=year),
            # 前缀与地级父码不一致（现代） -> 真实问题
            county_row(12, "丙县", "140103", "某市", "130100", "河北省", "130000", year=year),
            # 省前缀不一致（现代） -> 真实问题
            county_row(13, "丁县", "230104", "某市", "130100", "河北省", "130000", year=year),
        ]
        f, _ = m.audit_year(year, "R1", {
            m.PROVINCE: {"cols": base_province_cols(), "rows": prov},
            m.PREFECTURE: {"cols": base_pref_cols(), "rows": pref},
            m.COUNTY: {"cols": base_county_cols(), "rows": county},
        })
        self.assertTrue(find(f, "parent_code_missing", fid=10))
        self.assertEqual(find(f, "parent_code_missing", fid=10)[0]["status"], m.REAL_PROBLEM)
        self.assertTrue(find(f, "parent_name_mismatch", fid=11))
        self.assertEqual(find(f, "parent_name_mismatch", fid=11)[0]["status"], m.REAL_PROBLEM)
        self.assertTrue(find(f, "parent_prefix_mismatch", fid=12))
        self.assertTrue(find(f, "parent_prefix_mismatch", fid=13))

        # 早年（1950）父码缺失 -> 疑点（不强套现代闭合规则）
        year_e = 1950
        fe, _ = m.audit_year(year_e, "R1", {
            m.PROVINCE: {"cols": base_province_cols(), "rows": [
                prov_row(1, "内蒙古", "150000", year=year_e)]},
            m.PREFECTURE: {"cols": base_pref_cols(), "rows": []},
            m.COUNTY: {"cols": base_county_cols(), "rows": [
                county_row(1, "某旗", "152101", "锡林郭勒盟", "152500", "内蒙古", "150000", year=year_e),
            ]},
        })
        hit = find(fe, "parent_code_missing", fid=1)
        self.assertTrue(hit)
        self.assertEqual(hit[0]["status"], m.DOUBT)

        # 1980-1999 省直辖/直辖市：父码等同省级码 -> 历史合法例外
        year_r = 1988
        fr, _ = m.audit_year(year_r, "R1", {
            m.PROVINCE: {"cols": base_province_cols(), "rows": [
                prov_row(1, "北京市", "110000", typ="直辖市", year=year_r)]},
            m.PREFECTURE: {"cols": base_pref_cols(), "rows": []},
            m.COUNTY: {"cols": base_county_cols(), "rows": [
                county_row(1, "门头沟区", "110109", "北京市", "110000", "北京市", "110000",
                           typ="区", year=year_r),
            ]},
        })
        hit = find(fr, "parent_code_missing", fid=1)
        self.assertTrue(hit)
        self.assertEqual(hit[0]["status"], m.HISTORICAL_EXCEPTION)

        # 父级载体命名差异 -> 历史合法例外
        year_r2 = 1995
        f2, _ = m.audit_year(year_r2, "R2", {
            m.PROVINCE: {"cols": base_province_cols(), "rows": [
                prov_row(1, "北京市", "110000", typ="直辖市", year=year_r2)]},
            m.PREFECTURE: {"cols": base_pref_cols(), "rows": [
                pref_row(2, "北京市省直辖县级行政单位", "110100", "北京市", "110000",
                         typ="R2载体", year=year_r2, status="R2_CARRIER_PATCH"),
            ]},
            m.COUNTY: {"cols": base_county_cols(), "rows": [
                county_row(1, "东城区", "110101", "市辖区", "110100", "北京市", "110000",
                           typ="市辖区", year=year_r2),
            ]},
        })
        hit = find(f2, "parent_name_mismatch", fid=1)
        self.assertTrue(hit)
        self.assertEqual(hit[0]["status"], m.HISTORICAL_EXCEPTION)

    def test_parent_placeholder_name_conflict(self):
        # 1995 R2 中朝共有：省级码 000000，但 省级=海南省 -> 内部矛盾
        year = 1995
        f, _ = m.audit_year(year, "R2", {
            m.PROVINCE: {"cols": base_province_cols(), "rows": [
                prov_row(31, "不统计", "000000", typ="R2载体", year=year,
                         status="R2_CARRIER_PATCH"),
            ]},
            m.PREFECTURE: {"cols": base_pref_cols(), "rows": [
                pref_row(335, "中朝共有", "000000", "海南省", "000000", typ="R2载体",
                         year=year, status="R2_CARRIER_PATCH"),
            ]},
        })
        hits = find(f, "parent_name_placeholder_conflict", fid=335)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["status"], m.DOUBT)

    def test_modern_name_leak(self):
        # 1955 新疆维吾尔自治区 -> 真实问题
        f, _ = m.audit_year(1955, "R1", {
            m.PROVINCE: {"cols": base_province_cols(), "rows": [
                prov_row(1, "新疆维吾尔自治区", "650000", typ="自治区", year=1955)]},
        })
        hits = find(f, "modern_name_leak")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["status"], m.REAL_PROBLEM)

        # 1955 新疆省 -> 不报
        f, _ = m.audit_year(1955, "R1", {
            m.PROVINCE: {"cols": base_province_cols(), "rows": [
                prov_row(1, "新疆省", "650000", typ="省", year=1955)]},
        })
        self.assertFalse(find(f, "modern_name_leak"))

        # 筹备委员会不是“西藏自治区”本身，不应误报
        f, _ = m.audit_year(1960, "R1", {
            m.PROVINCE: {"cols": base_province_cols(), "rows": [
                prov_row(1, "西藏自治区筹备委员会", "540000", typ="自治区", year=1960)]},
        })
        self.assertFalse(find(f, "modern_name_leak"))

        # 1965 西藏自治区仍早于 1966 -> 报
        f, _ = m.audit_year(1965, "R1", {
            m.PROVINCE: {"cols": base_province_cols(), "rows": [
                prov_row(1, "西藏自治区", "540000", typ="自治区", year=1965)]},
        })
        self.assertTrue(find(f, "modern_name_leak"))

        # 1987 海南省 -> 报
        f, _ = m.audit_year(1987, "R1", {
            m.PROVINCE: {"cols": base_province_cols(), "rows": [
                prov_row(1, "海南省", "460000", typ="省", year=1987)]},
        })
        self.assertTrue(find(f, "modern_name_leak"))

    def test_type_anachronism_and_english_types(self):
        f, _ = m.audit_year(1949, "R1", {
            m.PROVINCE: {"cols": base_province_cols(), "rows": [
                prov_row(1, "香港", "810000", typ="特别行政区", year=1949)]},
        })
        hits = find(f, "type_anachronism")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["status"], m.DOUBT)

        # 1998 810000 香港特别行政区 + 特别行政区 正常
        f, _ = m.audit_year(1998, "R1", {
            m.PROVINCE: {"cols": base_province_cols(), "rows": [
                prov_row(1, "香港特别行政区", "810000", typ="特别行政区", year=1998)]},
        })
        self.assertFalse(find(f, "type_anachronism"))
        self.assertFalse(find(f, "modern_name_leak"))

        # 英文类型字段中文（非载体 -> 真实问题；载体 -> 疑点）
        cols = base_county_cols() + ["TYPE_3", "TYPE_2"]
        rows = [
            county_row(1, "某县", "130101", "某市", "130100", "河北省", "130000",
                       year=2020, TYPE_3="县", TYPE_2="Prefecture-level city"),
            county_row(2, "R2载体", "139000", "某市", "139000", "河北省", "139000",
                       typ="R2载体", year=2020, status="R2_CARRIER_PATCH",
                       TYPE_3="R2载体", TYPE_2="R2载体"),
        ]
        f, _ = m.audit_year(2020, "R1", {
            m.PROVINCE: {"cols": base_province_cols(), "rows": [
                prov_row(1, "河北省", "130000", year=2020)]},
            m.PREFECTURE: {"cols": base_pref_cols(), "rows": [
                pref_row(1, "某市", "130100", "河北省", "130000", year=2020)]},
            m.COUNTY: {"cols": cols, "rows": rows},
        })
        hit1 = find(f, "english_type_cjk", fid=1)
        hit2 = find(f, "english_type_cjk", fid=2)
        self.assertTrue(hit1 and hit1[0]["status"] == m.REAL_PROBLEM)
        self.assertTrue(hit2 and hit2[0]["status"] == m.DOUBT)

    def test_code_missing_with_unresolved_ledger_status_is_doubt(self):
        cols = base_county_cols() + ["名录状态"]
        rows = [
            county_row(1, "某县", "", "某市", "130100", "河北省", "130000", year=1980,
                       名录状态="restored_predecessor_code_unresolved"),
        ]
        f, _ = m.audit_year(1980, "R1", {
            m.COUNTY: {"cols": cols, "rows": rows},
        })
        hits = find(f, "code_missing", fid=1)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["status"], m.DOUBT)
        self.assertEqual(hits[0]["confidence"], "medium")

    def test_year_mismatch_and_duplicate_fid(self):
        cols = base_province_cols()
        rows = [
            prov_row(1, "北京市", "110000", year=1999),
            prov_row(1, "天津市", "120000", year=2000),
        ]
        f, _ = m.audit_year(2000, "R1", {m.PROVINCE: {"cols": cols, "rows": rows}})
        self.assertTrue(find(f, "year_column_mismatch", fid=1))
        self.assertTrue(find(f, "duplicate_fid", fid=1))

    def test_carrier_only_is_not_real_problem(self):
        cols = base_province_cols()
        rows = [
            prov_row(1, "不统计", "000000", typ="R2载体", year=1995,
                     status="R2_CARRIER_PATCH", remark="由县级面合并的省级补丁；不新增边界"),
        ]
        f, _ = m.audit_year(1995, "R2", {m.PROVINCE: {"cols": cols, "rows": rows}})
        self.assertTrue(find(f, "non_stat_carrier", fid=1))
        self.assertFalse([x for x in f if x["fid"] == 1 and x["status"] == m.REAL_PROBLEM])


class TestEndToEnd(unittest.TestCase):
    def _build_tree(self, base: Path):
        r1 = base / "r1"
        r2 = base / "r2"
        island = base / "island"
        for d in (r1, r2, island / "corrected", island / "overlay"):
            d.mkdir(parents=True, exist_ok=True)

        # 1949 (R1): 一个正常省 + 一个带空白的省名真实错误
        make_db(r1 / "T1949.gpkg", {
            "T1949_province": (
                ["fid INTEGER", "geom BLOB", "省 TEXT", "省级码 TEXT", "省类型 TEXT",
                 "year INTEGER", "变动状态标记 TEXT", "备注 TEXT", "rc_key TEXT"],
                [(1, b"GEOM", "北京市", "110000", "直辖市", 1949, "", "", "V:110000"),
                 (2, b"GEOM", "天津 市", "120000", "直辖市", 1949, "", "", "V:120000")],
            ),
            "T1949_prefecture": (
                ["fid INTEGER", "geom BLOB", "地名 TEXT", "区划码 TEXT", "地级 TEXT",
                 "地级码 TEXT", "地级类 TEXT", "省级 TEXT", "省级码 TEXT",
                 "year INTEGER", "变动状态标记 TEXT", "备注 TEXT", "rc_key TEXT"],
                [(1, b"GEOM", "北京市", "110100", "北京市", "110100", "直辖市",
                  "北京市", "110000", 1949, "", "", "V:110100")],
            ),
            "T1949_county": (
                ["fid INTEGER", "geom BLOB", "地名 TEXT", "区划码 TEXT", "县级 TEXT",
                 "县级码 TEXT", "县级类 TEXT", "地级 TEXT", "地级码 TEXT",
                 "地级类 TEXT", "省级 TEXT", "省级码 TEXT", "year INTEGER",
                 "变动状态标记 TEXT", "备注 TEXT", "rc_key TEXT"],
                [(1, b"GEOM", "东城区", "110101", "东城区", "110101", "区",
                  "北京市", "110100", "直辖市", "北京市", "110000", 1949,
                  "", "", "C:110101")],
            ),
        })

        # 1995 (R2): 正常省 + 省级重码 820000 (真实错误)
        make_db(r2 / "T1995_R2.gpkg", {
            "T1995_province": (
                ["fid INTEGER", "geom BLOB", "省 TEXT", "省级码 TEXT", "省类型 TEXT",
                 "year INTEGER", "变动状态标记 TEXT", "备注 TEXT", "rc_key TEXT"],
                [(1, b"GEOM", "北京市", "110000", "直辖市", 1995, "", "", "V:110000"),
                 (2, b"GEOM", "澳门地区", "820000", "未回归过渡地区", 1995, "", "", "V:820000"),
                 (3, b"GEOM", "澳门", "820000", "R2载体", 1995,
                  "R2_CARRIER_PATCH", "由县级面合并的省级补丁；不新增边界",
                  "R2:1995:province:820000:3")],
            ),
        })

        # 2026 (NLD approved): 正常
        make_db(island / "corrected" / "T2026_NLD.gpkg", {
            "T2026_province": (
                ["fid INTEGER", "geom BLOB", "省 TEXT", "省级码 TEXT", "省类型 TEXT",
                 "year TEXT", "变动状态标记 TEXT", "备注 TEXT", "rc_key TEXT"],
                [(1, b"GEOM", "北京市", "110000", "直辖市", "2026", "", "", "V:110000")],
            ),
        })
        (island / "overlay" / "2026.json").write_text(
            json.dumps({"schema": 1, "year": 2026, "version": "R1", "status": "approved"}),
            encoding="utf-8")
        return r1, r2, island / "overlay"

    def test_collect_and_write_outputs(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r1, r2, island = self._build_tree(base)
            out = base / "out"
            findings, summary, source_rows, high_conf = m.collect_audit(
                [1949, 1995, 2026], r1, r2, island)
            files = m.write_outputs(out, findings, summary, source_rows)
            self.assertEqual(set(files), set(m.OUTPUT_FILES))
            self.assertEqual({p.name for p in out.iterdir()}, set(m.OUTPUT_FILES))

            # 覆盖汇总
            self.assertEqual(summary["coverage"]["files_expected"], 3)
            self.assertEqual(summary["coverage"]["files_scanned"], 3)
            self.assertEqual(summary["by_year"]["1949"]["source"], "R1")
            self.assertEqual(summary["by_year"]["1995"]["source"], "R2")
            self.assertEqual(summary["by_year"]["2026"]["source"], "NLD")
            self.assertEqual(summary["by_year"]["2026"]["series"], "2026-compat")
            self.assertEqual(summary["by_year"]["1995"]["series"], "1949-2025")
            # 真实错误：1949 天津 市 空白；1995 820000 重码
            checks = {(f["year"], f["check"]) for f in findings}
            self.assertIn((1949, "text_whitespace"), checks)
            self.assertIn((1995, "duplicate_code"), checks)
            # 高置信集合
            self.assertTrue(high_conf)
            self.assertTrue(all(f["status"] == m.REAL_PROBLEM and f["confidence"] == "high" for f in high_conf))

            # 输出不含绝对/私有路径
            for p in out.iterdir():
                text = p.read_text(encoding="utf-8-sig")
                for marker in ("D:/", "F:/", "Y:/", "C:/", "D:\\", "F:\\", "Y:\\"):
                    self.assertNotIn(marker, text, f"{marker} leaked in {p.name}")
                self.assertNotIn(str(base), text)

            # coverage CSV 行数 = 3 年 × 涉及层级
            cov_lines = (out / m.OUTPUT_COVERAGE_CSV).read_text(encoding="utf-8-sig").strip().splitlines()
            self.assertGreaterEqual(len(cov_lines), 4)

            # 记录字段完整性
            rec = json.loads((out / m.OUTPUT_FINDINGS_JSONL).read_text(encoding="utf-8").splitlines()[0])
            for key in ("year", "series", "level", "fid", "check", "status", "status_zh",
                        "confidence", "source", "raw", "evidence", "source_ref"):
                self.assertIn(key, rec)

            # 不写 geom：raw 中无 geom
            raw_text = (out / m.OUTPUT_FINDINGS_JSONL).read_text(encoding="utf-8")
            self.assertNotIn('"geom"', raw_text)

    def test_missing_file_gap(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r1, r2, island = self._build_tree(base)
            findings, summary, source_rows, _ = m.collect_audit([1950], r1, r2, island)
            self.assertEqual(findings, [])
            self.assertEqual(summary["coverage"]["files_scanned"], 0)
            self.assertTrue(any(g["year"] == 1950 and g["kind"] == "missing_file"
                                for g in summary["gaps"]))

    def test_missing_type_column_gap(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r1 = base / "r1"
            r1.mkdir()
            make_db(r1 / "T1990.gpkg", {
                "T1990_province": (
                    ["fid INTEGER", "geom BLOB", "省 TEXT", "省级码 TEXT", "rc_key TEXT"],
                    [(1, b"GEOM", "北京市", "110000", "V:110000")],
                ),
            })
            findings, summary, source_rows, _ = m.collect_audit([1990], r1, None, None)
            self.assertTrue(any(g["year"] == 1990 and g.get("level") == "province"
                                and g["kind"] == "missing_type_column"
                                for g in summary["gaps"]))
            self.assertEqual(summary["coverage"]["files_scanned"], 1)

    def test_main_with_monkeypatched_paths(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r1, r2, island = self._build_tree(base)
            out = base / "out"
            old_get = m.get_path

            def fake_get(name):
                if name == "CTAMAP_R1_GPKG_DIR":
                    return r1
                if name == "CTAMAP_R2_GPKG_DIR":
                    return r2
                if name == "CTAMAP_ISLAND_DIR":
                    return island
                return base

            m.get_path = fake_get
            try:
                rc = m.main(["--years", "1949", "--output-dir", str(out), "--no-low-priority"])
            finally:
                m.get_path = old_get
            self.assertEqual(rc, 0)
            self.assertEqual({p.name for p in out.iterdir()}, set(m.OUTPUT_FILES))

    def test_main_requires_output_dir(self):
        old = os.environ.pop("CTAMAP_ATTRIBUTES_OUT", None)
        try:
            rc = m.main(["--no-low-priority"])
        finally:
            if old is not None:
                os.environ["CTAMAP_ATTRIBUTES_OUT"] = old
        self.assertEqual(rc, 2)

    def test_lower_priority_callable(self):
        m.lower_priority()  # 不应抛异常


if __name__ == "__main__":
    unittest.main(verbosity=2)
