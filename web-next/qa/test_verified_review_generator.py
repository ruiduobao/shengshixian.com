#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立审签 + 主线逐文件核对生成器测试（仅标准库）。

运行（合成夹具始终运行；真实回执/主线通过命名环境变量启用）：
  CTAMAP_VERIFIED_MAINLINE_GIT=<主线 git 仓库>
  CTAMAP_VERIFIED_JIAOQU_ADMISSION=<原始 jiaoqu 审签回执>
  CTAMAP_VERIFIED_JIAOQU_ADMISSION_SHA256=<外部固定 SHA256>
  CTAMAP_VERIFIED_LESHAN_ADMISSION=<原始 leshan 审签回执>
  CTAMAP_VERIFIED_LESHAN_ADMISSION_SHA256=<外部固定 SHA256>
  python -I -B -X utf8 web-next/qa/test_verified_review_generator.py -v
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

WEB_NEXT = Path(__file__).resolve().parents[1]
TOOL = WEB_NEXT / "tools" / "verified_review_generator.py"
ENV_GIT = "CTAMAP_VERIFIED_MAINLINE_GIT"
ENV_JQ = "CTAMAP_VERIFIED_JIAOQU_ADMISSION"
ENV_JQ_SHA = "CTAMAP_VERIFIED_JIAOQU_ADMISSION_SHA256"
ENV_LS = "CTAMAP_VERIFIED_LESHAN_ADMISSION"
ENV_LS_SHA = "CTAMAP_VERIFIED_LESHAN_ADMISSION_SHA256"
ENV_REF = "CTAMAP_VERIFIED_MAINLINE_REF"

spec = importlib.util.spec_from_file_location("verified_review_generator", TOOL)
assert spec and spec.loader
MOD = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = MOD
spec.loader.exec_module(MOD)


def sha_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sha_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def wjson(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


LOCATOR = {
    "atlas_layer": "T1961_county", "atlas_page_no": 30, "atlas_page_file": "pages/page-0030.png",
    "atlas_page_sha256": "b" * 64, "atlas_page_pixel_sha256": "c" * 64,
    "atlas_page_size_px": [1560, 1022], "atlas_cell_id": "r1c1",
    "atlas_row": 1, "atlas_col": 1, "atlas_cell_rect_px": [10, 20, 310, 250],
}


def build_jiaoqu_pkg(pkg: Path) -> dict:
    pkg.mkdir(parents=True, exist_ok=True)
    event_id = "EV_1962_0534"
    revision_root = "1961-jiaoqu-remarks-isolation-r2-20261222"
    issue_id = "ISSUE-TEST-JIAOQU-1"
    rev_key = "sha256:" + "0" * 64
    quote = "撤销广州市芳村、黄浦、江村3区，设立郊区"
    sources = [
        {"id": "PUB-SRC-1", "title": "测试公开源一", "publisher": "测试出版社",
         "url": "https://example.org/src1", "chapter_or_locator": "测试章节一",
         "quote": quote, "event_year": 1962},
        {"id": "PUB-SRC-2", "title": "测试公开源二", "publisher": "测试出版社二",
         "url": "https://example.org/src2", "chapter_or_locator": "测试章节二",
         "quote": "1962年5月，黄埔区、江村区、芳村区合并为郊区。", "event_year": 1962},
    ]
    ps = {
        "schema": "ctamap.public.research-diff.v1", "created_local": "2026-12-22",
        "title": "测试勘误候选", "research_only": True, "apply_allowed": False, "publish_allowed": False,
        "formal_ingestion": False, "event_id": event_id, "event_id_namespace": "ctamap.test",
        "event_id_public_citation_note": "稳定引用标识。", "event_year": 1962,
        "event_title_evidence": [dict(x) for x in sources], "issue_id": issue_id,
        "revision_root": revision_root, "summary": "测试摘要。", "diff_policy": "仅备注字段",
        "required_supplementary_materials": "待补本地史料。", "uncertainty": "公开来源日期记载略有差异。",
        "source_disclaimer": "仅作研究候选。", "public_source_text_variant": {"policy": "逐字保留异文。"},
        "quote_verbatim_check": {"passed": True},
    }
    row = {
        "fid": 583, "code": "210311", "name": "郊区", "prefecture": "鞍山市", "prefecture_code": "210300",
        "province": "辽宁省", "province_code": "210000", "original_remark": quote,
        "proposed_derived_remark": "【研究勘误·尚需补充资料】测试标记",
        "isolated_history_ref": "jiaoqu-1961-fid583-remark#isolated_history.original_value",
        "screenshot_locator": dict(LOCATOR),
    }
    iss = {
        "schema": "ctamap.jiaoqu.test.issue.v1", "issue_id": issue_id, "revision_root": revision_root,
        "revision_root_key": rev_key, "event_id": event_id,
        "event_kind": "real_historical_event_referenced_by_misattached_remark",
        "event": {"event_id": event_id, "year": 1962, "event_type": "设立", "level": "县级",
                  "target_name": "郊区", "description": quote},
        "public_sources": sources,
        "scope": {"year": 1961, "level": "county", "table": "T1961_county", "field": "备注",
                  "target_count": 1, "fids": [583]},
        "rows": [row],
        "boundaries": {"research_only": True, "apply_allowed": False, "publish_allowed": False,
                       "formal_ingestion": False, "source_modified": False},
    }
    wjson(pkg / "public-summary.json", ps)
    wjson(pkg / "issue.json", iss)
    return {"issue_id": issue_id, "event_id": event_id, "revision_root": revision_root,
            "revision_root_key": rev_key, "fids": [583], "field": "备注"}


def build_leshan_pkg(pkg: Path) -> dict:
    pkg.mkdir(parents=True, exist_ok=True)
    package_id = "leshan-1954-1955-parent-code-portable-candidate"

    def target(key, year, level, table, fid, name, fields):
        return {"key": key, "year": year, "level": level, "table": table, "source_fid": fid, "name": name,
                "operation": "UPDATE_ATTRIBUTES", "fields": fields, "issue_refs": ["i1"],
                "root_cause_role": "test_role", "rationale": "测试推断依据"}

    f4 = {k: {"before": "513900", "after": "512600"} for k in ("区划码", "地级码", "code", "code_2")}
    f2 = {k: {"before": "513900", "after": "512600"} for k in ("地级码", "code_2")}
    targets = [
        target("1954:prefecture:352", 1954, "prefecture", "T1954_prefecture", 352, "乐山专区", f4),
        target("1954:county:1438", 1954, "county", "T1954_county", 1438, "眉山县", f2),
        target("1955:prefecture:323", 1955, "prefecture", "T1955_prefecture", 323, "乐山专区", f4),
        target("1955:county:1441", 1955, "county", "T1955_county", 1441, "眉山县", f2),
    ]
    ops = [{"key": t["key"], "table": t["table"], "fid": t["source_fid"]} for t in targets]
    wjson(pkg / "MANIFEST.json", {
        "schema": "ctamap.leshan-1954-1955.portable-manifest.v1", "package_id": package_id,
        "generated_utc": "2026-12-21T17:37:00Z",
        "status": "RESEARCH_CANDIDATE_NOT_APPLIED_PENDING_INDEPENDENT_REVIEW",
        "research_only": True, "not_formal_historical_code": True, "original_values_rollbackable": True,
        "payload_set_sha256": "d" * 64, "file_count": 12})
    wjson(pkg / "sources.json", {
        "schema": "ctamap.leshan-1954-1955.portable-sources.v1", "no_public_citation": True,
        "note": "未取得公开网址/公报，不编造引用。", "pins": [
            {"id": "chronology_csv", "role": "chronology", "root": "r1_source_root", "relpath": "chronology/test.csv", "sha256": "e" * 64, "bytes": 10},
            {"id": "dots_csv", "role": "chronology_index", "root": "r1_source_root", "relpath": "chronology/dots.csv", "sha256": "f" * 64, "bytes": 11},
            {"id": "roster_1954", "role": "annual_roster", "root": "r1_source_root", "relpath": "rosters/1954/primary/roster_T1954.csv", "sha256": "a" * 64, "bytes": 12},
            {"id": "roster_1955", "role": "annual_roster", "root": "r1_source_root", "relpath": "rosters/1955/primary/roster_T1955.csv", "sha256": "b" * 64, "bytes": 13},
            {"id": "roster_with_issues_1954", "role": "annual_roster_with_qa_flags", "root": "r1_source_root", "relpath": "early/rosters_with_issues/roster_T1954_with_issues.csv", "sha256": "c" * 64, "bytes": 14},
            {"id": "roster_with_issues_1955", "role": "annual_roster_with_qa_flags", "root": "r1_source_root", "relpath": "early/rosters_with_issues/roster_T1955_with_issues.csv", "sha256": "d" * 64, "bytes": 15},
        ]})
    wjson(pkg / "patch/patch_spec.json", {
        "schema": "ctamap.leshan-1954-1955.parent-code-patch-spec.v1", "research_only": True,
        "applied": False, "apply_allowed": False, "publish_allowed": False, "source_modified": False,
        "geometry_changed": False, "original_values_rollbackable": True, "not_formal_historical_code": True,
        "scope_statement": "仅研究项目编码推断，非正式历史代码", "targets": targets,
        "operations": {"forward": ops, "reverse": ops}})
    wjson(pkg / "witnesses/expected_state.json", {
        "row_count": 53, "non_target_row_count": 49, "target_keys": [t["key"] for t in targets],
        "sample_before_file_sha256": "1" * 64, "sample_after_file_sha256": "2" * 64,
        "sample_before_canonical_sha256": "3" * 64, "sample_after_canonical_sha256": "4" * 64,
        "non_target_canonical_sha256_before": "5" * 64, "non_target_canonical_sha256_after": "5" * 64,
        "rollback_restores_before_file_sha256": "1" * 64})
    wjson(pkg / "witnesses/chronology_event_EV_1953_0024.json", {
        "schema": "ctamap.leshan-1954-1955.portable-chronology-witness.v1",
        "source_pin_id": "chronology_csv", "dots_pin_id": "dots_csv",
        "event": {"event": {"event_id": "EV_1953_0024", "year": "1953",
                            "description": "眉山专区撤销，原辖县分别划归乐山、温江二专区",
                            "doc_ref": "", "_data_row_index_1based": 24},
                  "source_file_sha256": "e" * 64,
                  "dots_index_row": {"event_id": "EV_1953_0024", "description": "眉山专区撤销，原辖县分别划归乐山、温江二专区",
                                     "doc_ref": "", "source_row": "25", "source_sha256": "e" * 64,
                                     "original_document_status": "未核原件", "effective_date": "",
                                     "implementation_date": "", "snapshot_applied": "", "review_state": "候选待核"},
                  "original_document_status": "未核原件", "review_state": "候选待核",
                  "source_pin_id": "chronology_csv", "source_relpath": "chronology/test.csv",
                  "note": "本地年表见证，无公开 URL"},
        "note": "Local chronology witness only; no public URL."})
    wjson(pkg / "witnesses/review_required.json", {
        "review_required": True, "independent_review_required": True, "self_review_passed": False,
        "apply_allowed": False, "publish_allowed": False, "blocked_actions": ["publish", "git_write"],
        "required_before_any_apply": ["独立复核", "取得原件"]})
    wjson(pkg / "witnesses/uncertainty.json", {"uncertainties": [
        {"id": "U1", "topic": "primary_gazette_not_obtained", "statement": "未取得原件，仅内部推断",
         "impact": "不得当史实", "next": "取得原件"}]})
    wjson(pkg / "witnesses/source_facts.json", {
        "confidence": "research inference pending independent review",
        "coding_convention": "512600 乐山专区；513900 已撤销眉山专区", "defect_localization": "地级行错码",
        "historical_identity": "1954-1955 乐山专区 16 县"})
    wjson(pkg / "witnesses/screenshot_locators.json", {"copied_in_package": False, "images": [
        {"id": "image_1954_county", "year": 1954, "level": "county", "relpath": "1954/pilot_r1_T1954_county.png",
         "mainline_sha256": "6" * 64, "dimensions": [1840, 1160], "copy_in_package": False,
         "visual_read": {"observed": "全国总览", "limitations": "不能证明父码"}},
        {"id": "image_1955_county", "year": 1955, "level": "county", "relpath": "1955/pilot_r1_T1955_county.png",
         "mainline_sha256": "7" * 64, "dimensions": [1840, 1160], "copy_in_package": False,
         "visual_read": {"observed": "全国总览", "limitations": "不能证明父码"}}]})
    roster = ("year,区划码,县级,县级码,地级,地级码,省级,省级码,ENTITY_UID,NOTE,_qa_issues,_row,_position_usage,_source_pin_id,_qa_pin_id\n"
              "1954,512622,眉山县,512622,乐山专区,513900,四川省,510000,UID_1,,父码前4位断裂,1090,,roster_1954,roster_with_issues_1954\n"
              "1955,512622,眉山县,512622,乐山专区,513900,四川省,510000,UID_1,,父码前4位断裂,1076,,roster_1955,roster_with_issues_1955\n")
    (pkg / "witnesses/roster_excerpt_1953_1956.csv").parent.mkdir(parents=True, exist_ok=True)
    (pkg / "witnesses/roster_excerpt_1953_1956.csv").write_text(roster, encoding="utf-8")
    wjson(pkg / "receipts/verification_self_contained.json", {
        "status": "PASS_SELF_CONTAINED", "independent_review_signed": False, "self_review_passed": False,
        "checks_total": 1, "checks_passed": 1, "checks_failed": 0})
    return {"package_id": package_id, "event_id": "EV_1953_0024"}


def _files_under(pkg: Path, prefix: str) -> list[dict]:
    out = []
    for fp in sorted(pkg.rglob("*")):
        if not fp.is_file():
            continue
        rel = fp.relative_to(pkg).as_posix()
        raw = fp.read_bytes()
        h = sha_bytes(raw)
        out.append({"path": prefix + "/" + rel, "source": "D:/secret/author/" + rel, "preimageSha256": None,
                    "sourceSha256": h, "postimageSha256": h, "bytes": len(raw)})
    return out


def build_admissions(tmp: Path, tree: Path) -> tuple[Path, Path, dict, dict]:
    jp = tree / "research/jiaoqu-1961-remarks-r2"
    lp = tree / "research/leshan-1954-1955-parent-code"
    jmeta = build_jiaoqu_pkg(jp)
    lmeta = build_leshan_pkg(lp)
    jprefix = "research/jiaoqu-1961-remarks-r2"
    lprefix = "research/leshan-1954-1955-parent-code"
    jfiles = _files_under(jp, jprefix)
    lfiles = _files_under(lp, lprefix)
    j_adm = {
        "schema": "ctamap.jiaoqu-remarks-1961-r2.independent-admission.v1",
        "generated_at": "2026-12-22T02:48:18+08:00", "independent": True,
        "reviewer_role": "independent-reviewer", "issued_by_independent_reviewer": True,
        "author_candidate_used_as_basis": False, "admission": "PASS", "status": "PASS", "verdict": "PASS",
        "ok": True, "failures": [], "research_only": True, "apply_allowed": False, "publish_allowed": False,
        "formal_ingestion": False, "production_release_authorized": False,
        "local_private_research_patch_only": True, "formal_application_performed": False,
        "issue_id": jmeta["issue_id"], "event_id": jmeta["event_id"], "revision_root": jmeta["revision_root"],
        "revision_root_key": jmeta["revision_root_key"], "candidate_work_dir": "<local-ctamap>/work/secret-jiaoqu",
        "source_root": "F:/private/secret-jiaoqu", "package_dir": jprefix, "base_commit": "a0f111d",
        "approved_paths": [f["path"] for f in jfiles], "files": jfiles,
        "verification": {"package_files_checked": len(jfiles)},
        "scope_boundaries": {"changed_field": "备注", "target_rows": 1, "target_fids": [583],
                             "changed_columns": ["备注"], "geometry_changed": False,
                             "division_codes_changed": False, "border_touched": False,
                             "hk_macau_taiwan_touched": False, "source_or_production_write": False},
    }
    l_adm = {
        "schema": "ctamap.leshan-independent.admission.v1", "receipt_type": "independent_admission",
        "issued_utc": "2026-12-21T17:53:43Z", "status": "PASS", "verdict": "PASS", "admission": "PASS",
        "independent": True, "reviewer_role": "independent-reviewer", "issued_by_independent_reviewer": True,
        "author_candidate_used_as_basis": False, "base_commit": "a0f111d",
        "reviewed_package": "<local-ctamap>/work/secret-leshan", "reviewed_leaf": lprefix + "/",
        "approved_prefix": lprefix + "/", "approved_file_count": len(lfiles),
        "approved_paths": [f["path"] for f in lfiles], "files": lfiles,
        "research_only": True, "not_formal_historical_code": True, "apply_allowed": False,
        "publish_allowed": False, "formal_ingestion": False, "production_release_authorized": False,
        "review_scope": "仅本地私有研究证据。", "substantive_basis": {"d2_resolved": "chronology_event_EV_1953_0024 已核对"},
        "review_evidence": {"path": "<local-ctamap>/work/secret-leshan/evidence.json", "sha256": "9" * 64},
    }
    adm_dir = tmp / "admissions"
    jp_adm = adm_dir / "jiaoqu.json"
    lp_adm = adm_dir / "leshan.json"
    wjson(jp_adm, j_adm)
    wjson(lp_adm, l_adm)
    return jp_adm, lp_adm, j_adm, l_adm


class VerifiedReviewTests(unittest.TestCase):
    maxDiff = 1200

    def _generate(self, tmp: Path, tree: Path, j_adm: Path, j_sha: str, l_adm: Path, l_sha: str):
        out = tmp / "out"
        ml = MOD.TreeMainline(str(tree), "test-tree-commit")
        res = MOD.generate_verified([(j_adm, j_sha), (l_adm, l_sha)], out, ml)
        return res, out

    def test_tree_verified_jiaoqu_and_leshan_insufficient_fields(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            tree = tmp / "tree"
            j_adm, l_adm, _, _ = build_admissions(tmp, tree)
            res, out = self._generate(tmp, tree, j_adm, sha_file(j_adm), l_adm, sha_file(l_adm))
            self.assertTrue(res["ok"])
            self.assertEqual(res["mainline_engine"], "tree")
            self.assertEqual(len(res["admissions"]), 2)
            a_jq, a_ls = res["admissions"][0], res["admissions"][1]
            self.assertEqual(a_jq["kind"], "jiaoqu")
            self.assertEqual(a_jq["state"], "verified")
            self.assertTrue(a_jq["sha_match"] and a_jq["counts_ok"] and a_jq["paths_ok"] and a_jq["files_all_ok"])
            self.assertEqual(a_jq["files"], a_jq["actual_files"])
            self.assertIn("issue_id", a_jq["objects_verified"])
            self.assertIn("revision_root_key", a_jq["objects_verified"])
            self.assertIn("scope_boundaries.target_fids", a_jq["objects_verified"])
            self.assertTrue(any("approved_file_count" in x for x in a_jq["field_notes"]))
            self.assertTrue(any("无内嵌签名" in x for x in a_jq["field_notes"]))
            self.assertEqual(a_ls["kind"], "leshan")
            self.assertEqual(a_ls["state"], "insufficient")
            self.assertTrue(a_ls["files_all_ok"])
            self.assertEqual(a_ls["files"], a_ls["actual_files"])
            self.assertEqual(set(a_ls["objects_missing"]), {"event_id", "package_id", "revision_root", "target_rows", "target_fids"})
            self.assertEqual(a_ls["object_binding_status"], "insufficient")
            self.assertTrue(any("缺结构化对象绑定字段" in x for x in a_ls["field_notes"]))

            list_html = (out / "index.html").read_text(encoding="utf-8")
            jdet = (out / "review/EV_1962_0534/1961-jiaoqu-remarks-isolation-r2-20261222/index.html").read_text(encoding="utf-8")
            ldet = (out / "review/EV_1953_0024/leshan-1954-1955-parent-code-portable-candidate/index.html").read_text(encoding="utf-8")
            self.assertIn("独立审签：已核验", jdet)
            self.assertIn("独立审签状态：已核验", jdet)
            self.assertIn("独立审签状态：文件级通过，但字段不足", ldet)
            self.assertIn("缺结构化对象绑定字段", ldet)
            self.assertIn("event_id、package_id、revision_root、target_rows、target_fids", ldet)
            self.assertIn("缺顶层 approved_file_count", jdet)
            self.assertIn("无内嵌签名字段", jdet)
            self.assertIn("外部固定 SHA-256", list_html)
            self.assertEqual(jdet.count('class="row-card"'), 1)
            self.assertEqual(ldet.count('class="field-details"'), 4)
            for page in (list_html, jdet, ldet):
                self.assertNotIn("<script", page.lower())
                self.assertNotIn("{{", page)
                self.assertIsNone(MOD.has_host_path(page) or None)
                for secret in ("D:/secret", "F:/private", "D:\\secret", "candidate_work_dir", "reviewed_package",
                               "review_evidence", "reviewer_role", "Administrator", "work/"):
                    self.assertNotIn(secret, page)
            # 乐山无外部链接；jiaoqu 仅两条真实公开源。
            self.assertEqual([h for h in re.findall(r'href="([^"]+)"', ldet) if not h.startswith("#")], ["../../../index.html"])
            jh = [h for h in re.findall(r'href="([^"]+)"', jdet) if not h.startswith("#")]
            self.assertIn("https://example.org/src1", jh)
            self.assertIn("../../../index.html", jh)

    def test_failure_paths_never_show_verified(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            tree = tmp / "tree"
            j_adm, l_adm, _, _ = build_admissions(tmp, tree)
            j_ok, l_ok = sha_file(j_adm), sha_file(l_adm)

            def rerun(jp=j_adm, js=None, lp=l_adm, ls=None, expect="invalid", kind_idx=0):
                js = j_ok if js is None else js
                ls = l_ok if ls is None else ls
                out = tmp / ("out-" + str(len(list(tmp.glob("out-*")))))
                res = MOD.generate_verified([(jp, js), (lp, ls)], out, MOD.TreeMainline(str(tree), "test-tree"))
                a = res["admissions"][kind_idx]
                self.assertEqual(a["state"], expect, a.get("problems"))
                return res, out, a

            # 1) 外部固定 SHA 不符
            res, out, a = rerun(js="0" * 64)
            self.assertIn("ADMISSION_SHA256_MISMATCH", a["problems"])
            det = (out / "review/EV_1962_0534/1961-jiaoqu-remarks-isolation-r2-20261222/index.html").read_text(encoding="utf-8")
            self.assertIn("核验未通过", det)
            self.assertNotIn("独立审签状态：已核验", det)

            # 2) 主线文件被改动（哈希/字节不符）；保持 JSON 可解析
            jps = tree / "research/jiaoqu-1961-remarks-r2/public-summary.json"
            orig = jps.read_bytes()
            jps.write_bytes(orig + b"\n")
            try:
                res, out, a = rerun()
                self.assertIn("FILE_HASH_OR_SET_MISMATCH", a["problems"])
                self.assertEqual(a["files_all_ok"], False)
            finally:
                jps.write_bytes(orig)

            # 3) 主线多出回执未列文件（文件数/集合不符）
            extra = tree / "research/jiaoqu-1961-remarks-r2/extra.txt"
            extra.write_text("extra\n", encoding="utf-8")
            try:
                res, out, a = rerun()
                self.assertIn("FILE_COUNT_MISMATCH", a["problems"])
            finally:
                extra.unlink()

            # 4) 审批路径越界
            bad = json.loads(j_adm.read_text(encoding="utf-8"))
            bad["approved_paths"].append("research/other/evil.txt")
            bad_p = tmp / "admissions/jiaoqu-badpath.json"
            wjson(bad_p, bad)
            res, out, a = rerun(jp=bad_p, js=sha_file(bad_p))
            self.assertIn("APPROVAL_PATHS_FAILED", a["problems"])

            # 5) verdict 非 PASS / 越权发布
            bad2 = json.loads(j_adm.read_text(encoding="utf-8"))
            bad2["verdict"] = "FAIL"
            bad2["publish_allowed"] = True
            bad2_p = tmp / "admissions/jiaoqu-badverdict.json"
            wjson(bad2_p, bad2)
            res, out, a = rerun(jp=bad2_p, js=sha_file(bad2_p))
            self.assertIn("VERDICT_NOT_PASS:verdict", a["problems"])
            self.assertIn("BOUNDARY_VIOLATION", a["problems"])

            # 6) leshan 结构化对象 mismatch -> invalid
            bad3 = json.loads(l_adm.read_text(encoding="utf-8"))
            bad3["event_id"] = "EV_WRONG"
            bad3_p = tmp / "admissions/leshan-wrong.json"
            wjson(bad3_p, bad3)
            res, out, a = rerun(lp=bad3_p, ls=sha_file(bad3_p), kind_idx=1)
            self.assertIn("OBJECT_BINDING_MISMATCH", a["problems"])

    def test_output_guard_cli_and_no_fixed_paths(self):
        gen_text = TOOL.read_text(encoding="utf-8")
        for bad in ("D:" + "/CTAmap", "F:" + "/SHENGSHIXIAN", "jiaoqu-cited-independent-2026" + "1222"):
            self.assertNotIn(bad, gen_text)
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            tree = tmp / "tree"
            j_adm, l_adm, _, _ = build_admissions(tmp, tree)
            ml = MOD.TreeMainline(str(tree), "test-tree")
            for rel in (Path("public") / "demo", Path(".git") / "demo", tree / "out"):
                with self.assertRaises(MOD.OutputPathError):
                    MOD.generate_verified([(j_adm, sha_file(j_adm))], tmp / rel if not str(rel).startswith(str(tmp)) else rel, ml)
            out = tmp / "cli-out"
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", str(TOOL),
                 "--mainline-tree", str(tree), "--mainline-label", "test-tree",
                 "--admission-pin", "%s=%s" % (j_adm, sha_file(j_adm)),
                 "--admission-pin", "%s=%s" % (l_adm, sha_file(l_adm)),
                 "--out-dir", str(out), "--json"],
                capture_output=True, text=True, encoding="utf-8", cwd=str(tmp),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual([a["state"] for a in payload["admissions"]], ["verified", "insufficient"])
            self.assertTrue((out / "index.html").is_file())
            # CLI 错误：缺失 pin 格式
            proc_bad = subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", str(TOOL),
                 "--mainline-tree", str(tree), "--admission-pin", "noequal", "--out-dir", str(tmp / "x"), "--json"],
                capture_output=True, text=True, encoding="utf-8", cwd=str(tmp),
            )
            self.assertEqual(proc_bad.returncode, 2)
            self.assertFalse((tmp / "x").exists())

    @unittest.skipUnless(os.environ.get(ENV_GIT) and os.environ.get(ENV_JQ) and os.environ.get(ENV_JQ_SHA)
                         and os.environ.get(ENV_LS) and os.environ.get(ENV_LS_SHA),
                         "未设置 CTAMAP_VERIFIED_* 环境变量，跳过真实回执/主线测试")
    def test_real_admissions_and_mainline_git(self):
        git_dir = os.environ[ENV_GIT]
        jq_path = Path(os.environ[ENV_JQ])
        ls_path = Path(os.environ[ENV_LS])
        jq_sha = os.environ[ENV_JQ_SHA]
        ls_sha = os.environ[ENV_LS_SHA]
        self.assertEqual(sha_file(jq_path), jq_sha.lower())
        self.assertEqual(sha_file(ls_path), ls_sha.lower())
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ml = MOD.GitMainline(git_dir, os.environ.get(ENV_REF, "master"))
            out = tmp / "out"
            res = MOD.generate_verified([(jq_path, jq_sha), (ls_path, ls_sha)], out, ml)
            self.assertTrue(res["ok"])
            self.assertEqual(res["mainline_engine"], "git")
            self.assertRegex(res["mainline_commit"], r"^[0-9a-f]{40}$")
            a_jq, a_ls = res["admissions"]
            self.assertEqual(a_jq["kind"], "jiaoqu")
            self.assertEqual(a_jq["state"], "verified")
            self.assertEqual(a_jq["files"], 16)
            self.assertEqual(a_jq["actual_files"], 16)
            self.assertEqual(a_jq["matched"], 16)
            self.assertTrue(a_jq["sha_match"] and a_jq["counts_ok"] and a_jq["paths_ok"] and a_jq["files_all_ok"])
            self.assertTrue(a_jq["base"]["ok"])
            self.assertTrue(a_jq["base"]["exists"] and a_jq["base"]["is_ancestor"])
            self.assertEqual(a_jq["base"]["base_prefix_count"], 0)
            for k in ("issue_id", "event_id", "revision_root", "revision_root_key",
                      "scope_boundaries.target_rows", "scope_boundaries.target_fids",
                      "scope_boundaries.changed_field", "scope_boundaries.changed_columns", "package_dir"):
                self.assertIn(k, a_jq["objects_verified"])
            self.assertTrue(any("approved_file_count" in x for x in a_jq["field_notes"]))
            self.assertTrue(any("无内嵌签名" in x for x in a_jq["field_notes"]))

            self.assertEqual(a_ls["kind"], "leshan")
            self.assertEqual(a_ls["state"], "insufficient")
            self.assertEqual(a_ls["files"], 28)
            self.assertEqual(a_ls["actual_files"], 28)
            self.assertEqual(a_ls["matched"], 28)
            self.assertTrue(a_ls["sha_match"] and a_ls["counts_ok"] and a_ls["paths_ok"] and a_ls["files_all_ok"])
            self.assertEqual(a_ls["declared_approved_file_count"], 28)
            self.assertTrue(a_ls["base"]["ok"])
            self.assertEqual(set(a_ls["objects_missing"]), {"event_id", "package_id", "revision_root", "target_rows", "target_fids"})
            self.assertIn("reviewed_leaf/approved_prefix", a_ls["objects_verified"])
            self.assertTrue(any("缺结构化对象绑定字段" in x for x in a_ls["field_notes"]))

            list_html = (out / "index.html").read_text(encoding="utf-8")
            jdet = (out / "review/EV_1962_0534/1961-jiaoqu-remarks-isolation-r2-20261222/index.html").read_text(encoding="utf-8")
            ldet = (out / "review/EV_1953_0024/leshan-1954-1955-parent-code-portable-candidate/index.html").read_text(encoding="utf-8")
            for sha in (jq_sha, ls_sha, res["mainline_commit"]):
                self.assertIn(sha, list_html)
            self.assertIn("撤销广州市芳村、黄浦、江村3区，设立郊区", jdet)
            self.assertNotIn("撤销广州市芳村、黄浦、江村3区，设立郊区。", jdet)
            self.assertIn("1962年5月，黄埔区、江村区、芳村区合并为郊区。", jdet)
            self.assertEqual(jdet.count('class="row-card"'), 15)
            self.assertIn("独立审签状态：已核验", jdet)
            self.assertIn("独立审签状态：文件级通过，但字段不足", ldet)
            self.assertIn("EV_1953_0024", ldet)
            self.assertEqual(ldet.count('class="field-details"'), 4)
            self.assertIn("roster_with_issues_1954", ldet)
            self.assertIn("_qa_pin_id", ldet)
            self.assertIn("原始年表正文（chronology_csv）", ldet)
            self.assertIn("dots 原始事件索引（dots_csv）", ldet)
            self.assertIn("严禁把推断当史实", ldet)
            self.assertEqual([h for h in re.findall(r'href="([^"]+)"', ldet) if not h.startswith("#")], ["../../../index.html"])
            for page in (list_html, jdet, ldet):
                self.assertIsNone(MOD.has_host_path(page) or None)
                self.assertNotIn("<script", page.lower())
                for tok in ("candidate_work_dir", "reviewed_package", "f_bare_repo", "review_evidence",
                            "reviewer_role", "Administrator", "SHENGSHIXIAN", "jiaoqu-cited-independent", "leshan-independent"):
                    self.assertNotIn(tok, page)


if __name__ == "__main__":
    unittest.main(verbosity=2)
