#!/usr/bin/env python3
"""Portable tests for build_history_index.py, reproject_overlay.py and query_history_index.py.

Uses tiny synthetic 78-year fixtures only (no network, no real 52MB data).
Run: python -m unittest test_search_history.py -v
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from search_history_core import (  # noqa: E402
    FIRST_YEAR, FIELDS, LAST_YEAR, LEVELS, YEARS, canonical_json_bytes, sha256_bytes,
)
import build_history_index as builder  # noqa: E402
import reproject_overlay as reprojector  # noqa: E402
import query_history_index as querymod  # noqa: E402


def row(fid, name, code="", level="county", prov_code="110000", prov_name="测试省", kind="县", year=1949):
    return {
        "featureId": fid, "code": code, "name": name, "level": level,
        "provinceCode": prov_code, "provinceName": prov_name, "year": year, "kind": kind,
    }


def make_source(root: Path, overrides=None, duplicate_extra=None):
    """Create 78 tiny valid source years + manifest. overrides: year -> list[rows]."""
    overrides = overrides or {}
    duplicate_extra = duplicate_extra or {}
    (root / "packages").mkdir(parents=True, exist_ok=True)
    manifest = {"schema": "ctamap.native-search-index-manifest.v1",
                "rootIndexSha256": "1" * 64, "updatedYears": [str(y) for y in YEARS], "years": {}}
    for y in YEARS:
        if y in overrides:
            rows = overrides[y]
        else:
            rows = [row(f"base-{y}", f"默认{y}县", code="", level="county", year=y)]
        rows = [dict(r) for r in rows]
        for r in rows:
            r["year"] = y
        all_rows = rows + [dict(r) for r in duplicate_extra.get(y, [])]
        raw = canonical_json_bytes({"results": all_rows})
        pkg = root / "packages" / str(y)
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "search.json").write_bytes(raw)
        unique = []
        seen = set()
        for r in all_rows:
            if r["featureId"] in seen:
                continue
            seen.add(r["featureId"])
            unique.append(r)
        levels = {lv: sum(1 for r in unique if r["level"] == lv) for lv in LEVELS}
        manifest["years"][str(y)] = {
            "key": f"packages/{y}/search.json", "bytes": len(raw),
            "sha256": sha256_bytes(raw), "rows": len(unique),
            "levels": levels, "duplicateIds": len(all_rows) - len(unique),
        }
    mraw = canonical_json_bytes(manifest)
    (root / "search-index-manifest.json").write_bytes(mraw)
    return {"manifest": root / "search-index-manifest.json", "manifestSha": sha256_bytes(mraw),
            "rootSha": "1" * 64}


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ctasearch-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def build(self, src, out_name="out", shards=8, **extra):
        out = self.tmp / out_name
        args = [
            "--source-root", str(src["root"]), "--source-manifest", str(src["manifest"]),
            "--source-manifest-sha256", src["manifestSha"], "--root-index-sha256", src["rootSha"],
            "--version", "fixture-v1", "--out", str(out), "--shards", str(shards),
        ]
        for k, v in extra.items():
            args += [f"--{k}", str(v)]
        rc = builder.main(args)
        self.assertEqual(rc, 0, f"build failed rc={rc}")
        return out

    def make(self, overrides=None, duplicate_extra=None):
        root = self.tmp / "src"
        root.mkdir()
        info = make_source(root, overrides, duplicate_extra)
        info["root"] = root
        return info

    def query(self, index_dir, term, overlay=None, active_version=None):
        out = querymod.query(index_dir, term, Path(overlay) if overlay else None, active_version)
        return out

    def reproject(self, src, changes, active="a" * 64, base="b" * 64, out_name="ov"):
        changes_path = self.tmp / f"{out_name}-changes.json"
        changes_path.write_text(json.dumps({"changes": changes}, ensure_ascii=False), encoding="utf-8")
        out = self.tmp / out_name
        rc = reprojector.main([
            "--source-root", str(src["root"]), "--source-manifest", str(src["manifest"]),
            "--source-manifest-sha256", src["manifestSha"], "--root-index-sha256", src["rootSha"],
            "--version", "fixture-v1", "--base-version", base, "--active-version", active,
            "--changes", str(changes_path), "--out", str(out),
        ])
        self.assertEqual(rc, 0, f"reproject failed rc={rc}")
        return out

    def test_build_deterministic_and_query_real_representative(self):
        # identity 测试县 in 1949 / 1999 / 2026 with different real featureIds
        overrides = {
            1949: [row("fid-49", "测试县", code="110101", year=1949)],
            1999: [row("fid-99", "测试县", code="110101", year=1999)],
            2026: [row("fid-26", "测试县", code="110101", year=2026)],
        }
        src = self.make(overrides)
        out1 = self.build(src, "out1")
        out2 = self.build(src, "out2")
        self.assertEqual((out1 / "manifest.json").read_bytes(), (out2 / "manifest.json").read_bytes())
        m = json.loads((out1 / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["pins"]["version"], "fixture-v1")
        self.assertEqual(m["pins"]["sourceManifestSha256"], src["manifestSha"])
        self.assertEqual(m["pins"]["rootIndexSha256"], src["rootSha"])
        self.assertTrue(all((out1 / o["key"]).is_file() for o in m["objects"]))
        # No geometry ever enters index objects.
        for o in m["objects"]:
            raw = (out1 / o["key"]).read_text(encoding="utf-8")
            self.assertNotIn("geometry", raw)
            self.assertNotIn("coordinates", raw)
        r = self.query(out1, "测试县")
        self.assertEqual(len(r["results"]), 1)
        self.assertEqual(r["results"][0]["year"], 2026)
        self.assertEqual(r["results"][0]["featureId"], "fid-26")
        self.assertEqual(set(r["results"][0].keys()), set(FIELDS))
        # exact code also resolves to representative actual latest year
        r = self.query(out1, "110101")
        self.assertEqual(r["results"][0]["featureId"], "fid-26")

    def test_historical_only_term_returns_real_historical_year(self):
        overrides = {
            1949: [row("fid-only49", "仅一九四九", code="110102", year=1949)],
        }
        src = self.make(overrides)
        out = self.build(src)
        r = self.query(out, "仅一九四九")
        self.assertEqual(len(r["results"]), 1)
        self.assertEqual(r["results"][0]["year"], 1949)
        self.assertEqual(r["results"][0]["featureId"], "fid-only49")

    def test_pins_fail_closed(self):
        src = self.make()
        out = self.tmp / "bad"
        cases = [
            (["--source-manifest-sha256", "0" * 64], "source_manifest_sha_mismatch"),
            (["--root-index-sha256", "0" * 64], "root_index_sha_mismatch"),
        ]
        for extra, code in cases:
            args = ["--source-root", str(src["root"]), "--source-manifest", str(src["manifest"]),
                    "--source-manifest-sha256", src["manifestSha"], "--root-index-sha256", src["rootSha"],
                    "--version", "v1", "--out", str(out)] + extra
            rc = builder.main(args)
            self.assertEqual(rc, 2)
        # tamper one source file bytes/sha
        p = src["root"] / "packages" / "1999" / "search.json"
        p.write_bytes(p.read_bytes() + b" ")
        rc = builder.main(["--source-root", str(src["root"]), "--source-manifest", str(src["manifest"]),
                           "--source-manifest-sha256", src["manifestSha"], "--root-index-sha256", src["rootSha"],
                           "--version", "v1", "--out", str(self.tmp / "bad2")])
        self.assertEqual(rc, 2)

    def test_same_year_duplicate_id_exact_collapsed_and_conflict_fails(self):
        overrides = {2000: [row("dup-fid", "重复县", code="110103", year=2000)]}
        extra = {2000: [row("dup-fid", "重复县", code="110103", year=2000)]}
        src = self.make(overrides, extra)
        out = self.build(src)
        m = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["counts"]["sameYearDuplicateRepresentativeRecords"], 0)
        receipt = json.loads((out / "build-receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["sourceRead"]["sameYearDuplicateRowsCollapsed"], 1)
        r = self.query(out, "重复县")
        self.assertEqual(len(r["results"]), 1)
        # conflicting duplicate featureId in same year must fail closed
        root2 = self.tmp / "src-conflict"
        root2.mkdir()
        def make_conflict():
            base = make_source(root2, {2000: [row("dup-fid", "重复县", code="110103", year=2000)]})
            return base
        # rewrite 2000 file with same fid different name and update manifest pin
        info = make_conflict()
        rows = json.loads((root2 / "packages" / "2000" / "search.json").read_text(encoding="utf-8"))["results"]
        rows.append(row("dup-fid", "冲突县", code="110103", year=2000))
        raw = canonical_json_bytes({"results": rows})
        (root2 / "packages" / "2000" / "search.json").write_bytes(raw)
        mf = json.loads((root2 / "search-index-manifest.json").read_text(encoding="utf-8"))
        mf["years"]["2000"].update({"bytes": len(raw), "sha256": sha256_bytes(raw), "rows": len(rows),
                                    "levels": {lv: sum(1 for x in rows if x["level"] == lv) for lv in LEVELS}})
        mraw = canonical_json_bytes(mf)
        (root2 / "search-index-manifest.json").write_bytes(mraw)
        rc = builder.main(["--source-root", str(root2), "--source-manifest", str(root2 / "search-index-manifest.json"),
                           "--source-manifest-sha256", sha256_bytes(mraw), "--root-index-sha256", "1" * 64,
                           "--version", "v1", "--out", str(self.tmp / "bad-conflict")])
        self.assertEqual(rc, 2)

    def test_same_year_same_identity_distinct_fids_preserved(self):
        overrides = {
            2000: [
                row("fid-a", "同名县", code="", level="county", prov_code="110000", year=2000),
                row("fid-b", "同名县", code="", level="county", prov_code="110000", year=2000),
            ]
        }
        src = self.make(overrides)
        out = self.build(src)
        m = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["counts"]["sameYearDuplicateRepresentativeRecords"], 1)
        r = self.query(out, "同名县")
        self.assertEqual([x["featureId"] for x in r["results"]], ["fid-a", "fid-b"])
        self.assertTrue(all(x["year"] == 2000 for x in r["results"]))

    def test_overlay_delete_latest_restores_previous_real_year(self):
        ident = {"name": "复现县", "code": "110104", "level": "county",
                 "provinceCode": "110000", "provinceName": "测试省", "kind": "县"}
        overrides = {
            1949: [row("fid-49", "复现县", code="110104", year=1949)],
            1999: [row("fid-99", "复现县", code="110104", year=1999)],
            2026: [row("fid-26", "复现县", code="110104", year=2026)],
        }
        src = self.make(overrides)
        out = self.build(src)
        changes = [{"year": 2026, "featureId": "fid-26", "op": "delete", "from": ident}]
        ov = self.reproject(src, changes, active="a" * 64, base="b" * 64, out_name="ov-del")
        ov_doc = json.loads((ov / "overlay.json").read_text(encoding="utf-8"))
        self.assertEqual(len(ov_doc["rows"]), 1)
        self.assertEqual(ov_doc["rows"][0]["year"], 1999)
        self.assertEqual(ov_doc["rows"][0]["featureId"], "fid-99")
        self.assertIn([ident[k] for k in ("name", "level", "provinceCode", "code", "provinceName", "kind")], ov_doc["suppressIdentities"])
        # Without overlay: 2026; with overlay: real prior-image 1999 row
        r = self.query(out, "复现县")
        self.assertEqual(r["results"][0]["year"], 2026)
        r = self.query(out, "复现县", overlay=ov / "overlay.json", active_version="a" * 64)
        self.assertEqual(len(r["results"]), 1)
        self.assertEqual(r["results"][0]["year"], 1999)
        self.assertEqual(r["results"][0]["featureId"], "fid-99")
        # Wrong activeVersion fails closed in query
        with self.assertRaises(Exception):
            self.query(out, "复现县", overlay=ov / "overlay.json", active_version="c" * 64)

    def test_overlay_delete_all_years_removes_old_identity(self):
        ident = {"name": "全删县", "code": "110105", "level": "county",
                 "provinceCode": "110000", "provinceName": "测试省", "kind": "县"}
        src = self.make({1949: [row("fid-49", "全删县", code="110105", year=1949)],
                         2026: [row("fid-26", "全删县", code="110105", year=2026)]})
        out = self.build(src)
        ov = self.reproject(src, [
            {"year": 1949, "featureId": "fid-49", "op": "delete", "from": ident},
            {"year": 2026, "featureId": "fid-26", "op": "delete", "from": ident},
        ], out_name="ov-all")
        r = self.query(out, "全删县", overlay=ov / "overlay.json")
        self.assertEqual(r["results"], [])

    def test_overlay_rename_representative_keeps_old_identity_residual_real_year(self):
        old = {"name": "旧名县", "code": "110106", "level": "county",
               "provinceCode": "110000", "provinceName": "测试省", "kind": "县"}
        src = self.make({
            1949: [row("fid-old49", "旧名县", code="110106", year=1949)],
            2026: [row("fid-old26", "旧名县", code="110106", year=2026)],
        })
        out = self.build(src)
        new_row = dict(old, featureId="fid-old26", name="新名县", year=2026)
        ov = self.reproject(src, [
            {"year": 2026, "featureId": "fid-old26", "op": "update", "from": old, "fields": new_row}
        ], out_name="ov-rename")
        doc = json.loads((ov / "overlay.json").read_text(encoding="utf-8"))
        rows_by_name = {}
        for r in doc["rows"]:
            rows_by_name.setdefault(r["name"], []).append(r)
        self.assertEqual(len(rows_by_name["旧名县"]), 1)
        self.assertEqual(rows_by_name["旧名县"][0]["year"], 1949)
        self.assertEqual(rows_by_name["旧名县"][0]["featureId"], "fid-old49")
        self.assertEqual(len(rows_by_name["新名县"]), 1)
        self.assertEqual(rows_by_name["新名县"][0]["year"], 2026)
        self.assertEqual(rows_by_name["新名县"][0]["featureId"], "fid-old26")
        # old identity still跨年 exists at real 1949 row
        r = self.query(out, "旧名县", overlay=ov / "overlay.json")
        self.assertEqual(r["results"][0]["year"], 1949)
        self.assertEqual(r["results"][0]["featureId"], "fid-old49")
        r = self.query(out, "新名县", overlay=ov / "overlay.json")
        self.assertEqual(r["results"][0]["year"], 2026)
        self.assertEqual(r["results"][0]["featureId"], "fid-old26")

    def test_overlay_add_and_binding_fail_closed(self):
        src = self.make()
        out = self.build(src)
        add_row = row("fid-add", "新增县", code="110107", year=2026)
        ov = self.reproject(src, [{"year": 2026, "featureId": "fid-add", "op": "add", "fields": add_row}],
                            out_name="ov-add")
        r = self.query(out, "新增县", overlay=ov / "overlay.json")
        self.assertEqual(r["results"][0]["featureId"], "fid-add")
        self.assertEqual(r["results"][0]["year"], 2026)
        # bad change.from -> fail closed
        changes_path = self.tmp / "bad-changes.json"
        changes_path.write_text(json.dumps({"changes": [
            {"year": 2026, "featureId": "fid-none", "op": "delete",
             "from": {"name": "不存在", "code": "", "level": "county",
                      "provinceCode": "110000", "provinceName": "测试省", "kind": "县"}}
        ]}), encoding="utf-8")
        rc = reprojector.main([
            "--source-root", str(src["root"]), "--source-manifest", str(src["manifest"]),
            "--source-manifest-sha256", src["manifestSha"], "--root-index-sha256", src["rootSha"],
            "--version", "fixture-v1", "--base-version", "b" * 64, "--active-version", "a" * 64,
            "--changes", str(changes_path), "--out", str(self.tmp / "ov-bad"),
        ])
        self.assertEqual(rc, 2)
        # deterministic overlay
        ov2 = self.reproject(src, [{"year": 2026, "featureId": "fid-add", "op": "add", "fields": add_row}],
                             out_name="ov-add2")
        self.assertEqual((ov / "overlay.json").read_bytes(), (ov2 / "overlay.json").read_bytes())

    def test_query_requires_matching_root_and_manifest_pins(self):
        src = self.make()
        out = self.build(src)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        msha = sha256_bytes((out / "manifest.json").read_bytes())
        with self.assertRaises(querymod.ToolError):
            querymod.query(out, "默认1949县", expected_root_sha256="0" * 64)
        with self.assertRaises(querymod.ToolError):
            querymod.query(out, "默认1949县", expected_manifest_sha256="0" * 64)
        r = querymod.query(out, "默认1949县", expected_manifest_sha256=msha,
                           expected_root_sha256=src["rootSha"])
        self.assertEqual(r["results"][0]["year"], 1949)


if __name__ == "__main__":
    unittest.main(verbosity=2)
