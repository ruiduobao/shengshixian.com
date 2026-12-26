#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline pre-import check for historical administrative layers (v2, read-only).

This v2 tightens the r1 candidate after review:
  * joint (inventory_id, level, year) validation; duplicate or conflicting
    inventory rows never fall back to "first row wins";
  * County requires BOTH ``CODE<source_year>`` AND a county name field, so a
    county file with a name but a wrong-year code, or only a code without a
    name, now fails;
  * source-year schema exceptions are explicit data (see SCHEMA_EXCEPTIONS),
    e.g. 1990/1991 County use COUNTY_CN, 2014 Province uses PNAME/SNAME, 1950
    County carries a legacy CODE1949 tag beside CODE1950, and 2004 City title
    "City1 Boundaries, China, 2004" is matched by id and accepted with a note;
  * samples may fill missing observed values only; they can never overwrite
    inventory_id / level / year (or existing observed fields) -- conflicts are
    reported as problems;
  * empty batches, duplicate requests, conflicting duplicate requests and
    incomplete inventory coverage are reported as non-PASS (never a silent
    "all ok");
  * output is created exclusively as a new file; existing reports and input
    paths are never overwritten (--force was removed).  The tool never runs
    attachments and never writes into source data.

All rules are pure standard library and read-only.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

SCHEMA = "ctamap.historical-layer-precheck.v2"

LEVEL_COUNTY = "County"
LEVEL_CITY = "City"
LEVEL_PROVINCE = "Province"

DEFAULT_NAME_FIELDS = {
    LEVEL_COUNTY: ["COUNTY_CH"],
    LEVEL_CITY: ["CITY_CH"],
    LEVEL_PROVINCE: ["PROV_CH"],
}

# Explicit source-year schema exceptions, derived from the real 198-item
# first-feature detail index.  Key = (source year, normalized level).
SCHEMA_EXCEPTIONS: Dict[Tuple[int, str], Dict[str, Any]] = {
    (1950, LEVEL_COUNTY): {
        "name_fields": ["COUNTY_CH"],
        "allowed_extra_code_tags": ["CODE1949"],
        "note": "1950 County source carries legacy CODE1949 beside CODE1950; allowed by source-year exception",
    },
    (1990, LEVEL_COUNTY): {
        "name_fields": ["COUNTY_CN"],
        "note": "1990 County source uses COUNTY_CN (not COUNTY_CH); allowed by source-year exception",
    },
    (1991, LEVEL_COUNTY): {
        "name_fields": ["COUNTY_CN"],
        "note": "1991 County source uses COUNTY_CN/CITY_CN/PROV_CN; allowed by source-year exception",
    },
    (1990, LEVEL_CITY): {
        "name_fields": ["CITY_CN"],
        "note": "1990 City source uses CITY_CN with PROV_CH; allowed by source-year exception",
    },
    (1991, LEVEL_CITY): {
        "name_fields": ["CITY_CN"],
        "note": "1991 City source uses CITY_CN with PROV_CN; allowed by source-year exception",
    },
    (1992, LEVEL_CITY): {
        "name_fields": ["CITY_CN"],
        "note": "1992 City schema uses CITY_CN with PROV_CN; allowed by source-year exception (separate from E file copy anomaly)",
    },
    (1994, LEVEL_CITY): {
        "name_fields": ["CITY_CH"],
        "province_fields": ["PROV_CN"],
        "note": "1994 City source uses CITY_CH with PROV_CN; allowed by source-year exception",
    },
    (1991, LEVEL_PROVINCE): {
        "name_fields": ["PROV_CN"],
        "note": "1991 Province source uses PROV_CN; allowed by source-year exception",
    },
    (1992, LEVEL_PROVINCE): {
        "name_fields": ["PROV_CN"],
        "note": "1992 Province source uses PROV_CN; allowed by source-year exception",
    },
    (1994, LEVEL_PROVINCE): {
        "name_fields": ["PROV_CN"],
        "note": "1994 Province source uses PROV_CN; allowed by source-year exception",
    },
    (2014, LEVEL_PROVINCE): {
        "name_fields": ["PNAME", "SNAME"],
        "note": "2014 Province source uses PNAME/SNAME with PCODE; allowed by source-year exception",
    },
}

TITLE_EXCEPTIONS = {
    "berkeley-s7ph5q": {
        "inventory_title_contains": "City1 Boundaries, China, 2004",
        "note": "City1 title typo in inventory; matched by id and accepted with note",
    }
}

IDENTITY_KEYS = ("inventory_id", "level", "year")
OBSERVED_KEYS = ("first_feature_typeName", "typeName", "field_tags", "fields",
                 "field_count", "has_year_tag", "year_tag_value", "size_bytes", "mtime_local")


def _norm_level(level: str) -> str:
    low = str(level or "").strip().lower()
    if low.startswith("county"):
        return LEVEL_COUNTY
    if low.startswith("city1") or low.startswith("city"):
        return LEVEL_CITY
    if low.startswith("province"):
        return LEVEL_PROVINCE
    return ""


def _safe_int(value: Any) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def _tags_list(raw: Any) -> List[str]:
    if isinstance(raw, str):
        return [t.strip() for t in raw.replace(",", "|").split("|") if t.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(t).strip() for t in raw if str(t).strip()]
    return []


def _tag_set(tags: List[str]) -> set:
    return {t.upper() for t in tags}


def _title_exception_for(inv_id: str, idx_row: Dict[str, str]) -> Optional[str]:
    ex = TITLE_EXCEPTIONS.get(inv_id)
    if not ex:
        return None
    title = str(idx_row.get("inventory_title") or idx_row.get("level") or "")
    short = ex["inventory_title_contains"].split(",")[0]
    if ex["inventory_title_contains"] in title or short in title or "City1" in title:
        return ex["note"]
    return None


def _check_fields(level: str, year: int, tags: List[str]) -> Tuple[bool, List[str], List[str], List[str]]:
    """Exact schema check for one (level, source_year).

    Returns (ok, problems, signals, notes).  Required fields are checked jointly;
    a name column alone does not allow a missing/wrong-year code.
    """
    problems: List[str] = []
    signals: List[str] = []
    notes: List[str] = []
    upper = _tag_set(tags)
    has = lambda *names: any(n in upper for n in names)
    code_tags = {t for t in upper if re.fullmatch(r"CODE\d{4}", t)}
    exc = SCHEMA_EXCEPTIONS.get((year, level), {})
    if exc:
        signals.append("source_year_schema_exception")
        notes.append(exc.get("note", "source-year schema exception"))

    if level == LEVEL_COUNTY:
        name_fields = exc.get("name_fields") or DEFAULT_NAME_FIELDS[LEVEL_COUNTY]
        required_code = f"CODE{year}"
        allowed_extra = {c.upper() for c in exc.get("allowed_extra_code_tags", [])}
        name_present = any(n in upper for n in name_fields)
        if name_present:
            chosen = next(n for n in name_fields if n in upper)
            signals.append("county_name_field=" + chosen)
        else:
            problems.append("missing_county_name")
        if has("COUNTY_CH", "COUNTY_CN"):
            signals.append("has_county_name_field")
            if has("COUNTY_CH") and has("COUNTY_CN"):
                signals.append("has_both_county_name_fields")
        if required_code in upper:
            signals.append("county_code_field=" + required_code)
        else:
            problems.append("missing_code_for_year")
            if code_tags:
                problems.append("code_year_mismatch")
                signals.append("wrong_year_code=" + ",".join(sorted(code_tags)))
        extra_codes = code_tags - {required_code}
        unexpected_extra = extra_codes - allowed_extra
        if unexpected_extra:
            problems.append("unexpected_extra_code_tags")
            signals.append("unexpected_extra_code=" + ",".join(sorted(unexpected_extra)))
        if extra_codes & allowed_extra:
            signals.append("allowed_extra_code=" + ",".join(sorted(extra_codes & allowed_extra)))
        if not has("DCODE"):
            problems.append("missing_DCODE")
        if not has("PCODE"):
            problems.append("missing_PCODE")
        # A city-only layer must not pass as County even if it has a name case.
        if has("CITY_CH", "CITY_CN") and not name_present and required_code not in upper:
            problems.append("looks_like_city_layer")

    elif level == LEVEL_CITY:
        name_fields = exc.get("name_fields") or DEFAULT_NAME_FIELDS[LEVEL_CITY]
        prov_fields = exc.get("province_fields") or ["PROV_CH", "PROV_CN"]
        if any(n in upper for n in name_fields):
            signals.append("city_name_field=" + next(n for n in name_fields if n in upper))
        else:
            problems.append("missing_city_fields")
        if has("CITY_CH") and has("CITY_CN"):
            signals.append("has_both_city_name_fields")
        if not has("DCODE"):
            problems.append("missing_DCODE")
        if not has("PCODE"):
            problems.append("missing_PCODE")
        if not any(n in upper for n in prov_fields):
            problems.append("missing_province_field")
        if has("COUNTY_CH", "COUNTY_CN") or code_tags:
            problems.append("carries_county_fields_duplicate_layer")

    elif level == LEVEL_PROVINCE:
        name_fields = exc.get("name_fields") or ["PROV_CH", "PROV_CN"]
        if any(n in upper for n in name_fields):
            signals.append("province_name_field=" + next(n for n in name_fields if n in upper))
        else:
            problems.append("missing_province_fields")
        if not has("PCODE"):
            problems.append("missing_PCODE")
        if has("COUNTY_CH", "COUNTY_CN") or has("CITY_CH", "CITY_CN") or code_tags:
            problems.append("carries_subprovince_fields")

    else:
        problems.append("unknown_level")

    return (not problems, problems, signals, notes)


def load_header_index(path: str) -> List[Dict[str, str]]:
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _row_identity(row: Dict[str, Any]) -> Tuple[str, str, int]:
    return (str(row.get("inventory_id") or "").strip(),
            _norm_level(row.get("level", "")),
            _safe_int(row.get("year")))


def build_indexes(rows: List[Dict[str, str]]) -> Tuple[Dict[str, List[Dict[str, str]]],
                                                      Dict[str, List[Dict[str, Any]]],
                                                      Dict[Tuple[str, int], List[Dict[str, str]]]]:
    by_id: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    by_type: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_key: Dict[Tuple[str, int], List[Dict[str, str]]] = defaultdict(list)
    for row in rows:
        inv_id = str(row.get("inventory_id") or "").strip()
        if inv_id:
            by_id[inv_id].append(row)
        tn = str(row.get("typeName") or "").strip()
        lvl = _norm_level(row.get("level", ""))
        yr = _safe_int(row.get("year"))
        if tn:
            by_type[tn].append({"inventory_id": inv_id, "level": lvl, "year": yr})
        if lvl and yr:
            by_key[(lvl, yr)].append(row)
    return by_id, by_type, by_key


def _check_one(request: Dict[str, Any], rows: List[Dict[str, str]],
               by_id: Dict[str, List[Dict[str, str]]],
               by_type: Dict[str, List[Dict[str, Any]]],
               by_key: Dict[Tuple[str, int], List[Dict[str, str]]]) -> Dict[str, Any]:
    inv_id = str(request.get("inventory_id") or "").strip()
    level = _norm_level(request.get("level", ""))
    year = _safe_int(request.get("year"))
    file_type = str(request.get("first_feature_typeName") or request.get("typeName") or "").strip()
    tags = _tags_list(request.get("field_tags", request.get("fields", [])))

    signals: List[str] = list(request.get("__sample_signals__", []))
    problems: List[str] = list(request.get("__sample_problems__", []))
    notes: List[str] = list(request.get("__sample_notes__", []))

    if not inv_id or not level or not year:
        missing = []
        if not inv_id: missing.append("inventory_id")
        if not level: missing.append("level")
        if not year: missing.append("year")
        problems.append("missing_request_key:" + ",".join(missing))
        return _result(inv_id, level, year, file_type, "fail", problems, signals, notes, request)

    rows_for_id = by_id.get(inv_id, [])
    if not rows_for_id:
        problems.append("inventory_id_not_found")
        return _result(inv_id, level, year, file_type, "fail", problems, signals, notes, request)
    if len(rows_for_id) > 1:
        identities = {(str(r.get("level") or ""), _safe_int(r.get("year")), str(r.get("typeName") or "")) for r in rows_for_id}
        if len(identities) > 1:
            problems.append("conflicting_inventory_id_rows")
        else:
            problems.append("duplicate_inventory_id_rows")
        problems.append("ambiguous_inventory_id")
        return _result(inv_id, level, year, file_type, "fail", problems, signals, notes, request)

    idx_row = rows_for_id[0]
    idx_level = _norm_level(idx_row.get("level", ""))
    idx_year = _safe_int(idx_row.get("year"))
    idx_type = str(idx_row.get("typeName") or "").strip()
    signals.append("inventory_index_matched")
    title_note = _title_exception_for(inv_id, idx_row)
    if title_note:
        notes.append(title_note)
    if idx_level != level or idx_year != year:
        problems.append("request_differs_from_inventory")
    # (level, year) must identify exactly one inventory record.
    same_key = by_key.get((level, year), [])
    same_ids = {str(r.get("inventory_id") or "").strip() for r in same_key}
    if len(same_ids) > 1:
        problems.append("duplicate_level_year_inventory_index")

    expected_type = inv_id[len("berkeley-"):] if inv_id.startswith("berkeley-") else idx_type
    if idx_type and expected_type and idx_type != expected_type:
        problems.append("inventory_index_type_conflict")
    if expected_type:
        signals.append("expected_id_type=" + expected_type)
    if not file_type:
        problems.append("missing_typeName")
    if file_type and expected_type and file_type != expected_type:
        problems.append("typeName_mismatch_inventory")
        others = by_type.get(file_type, [])
        observed_types = {str(r.get("typeName") or "").strip() for r in rows}
        if expected_type not in observed_types:
            problems.append("expected_typeName_not_present_in_files")
        if others:
            problems.append("duplicate_typeName_across_layers")
        for other in others:
            if (other["level"], other["year"]) != (level, year):
                problems.append(f"typeName_belongs_to:{other['level']}/{other['year']}:{other['inventory_id']}")

    # A typeName shared by more than one (level, year) is a copied/wrong layer.
    users = by_type.get(file_type or expected_type, [])
    distinct = {(u["level"], u["year"]) for u in users}
    if len(distinct) > 1:
        if file_type and expected_type and file_type != expected_type:
            problems.append("duplicate_typeName_across_layers")
        else:
            signals.append("typeName_shared_with_other_layer_owner")

    ok_fields, f_problems, f_signals, f_notes = _check_fields(level, year, tags)
    problems.extend(f_problems)
    signals.extend(f_signals)
    notes.extend(f_notes)

    if "has_year_tag" in request:
        signals.append("year_tag_ignored_advisory")
    if not tags:
        problems.append("no_field_signature")
    if not file_type:
        problems.append("missing_observed_typeName")
    if not request.get("first_feature_typeName") and not request.get("typeName"):
        problems.append("missing_observed_fields")

    status = "fail" if problems else "ok"
    return _result(inv_id, level, year, file_type, status, problems, signals, notes, request)


def _result(inv_id: str, level: str, year: int, file_type: str, status: str,
            problems: List[str], signals: List[str], notes: List[str],
            request: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "inventory_id": inv_id,
        "level": level or str(request.get("level") or ""),
        "year": year,
        "first_feature_typeName": file_type,
        "status": status,
        "problems": sorted(dict.fromkeys(problems)),
        "signals": sorted(dict.fromkeys(signals)),
        "notes": list(dict.fromkeys(notes)),
    }


def apply_samples(requests: List[Dict[str, Any]], samples: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Fill only missing observed fields; never overwrite identity or existing observed fields.

    Returns new request dicts; conflicts are recorded in hidden keys and turned
    into problems by _check_one.
    """
    merged: List[Dict[str, Any]] = []
    samples = samples or {}
    for req in requests:
        r = dict(req)
        r.setdefault("__sample_problems__", [])
        r.setdefault("__sample_signals__", [])
        r.setdefault("__sample_notes__", [])
        inv_id = str(r.get("inventory_id") or "").strip()
        s = samples.get(inv_id)
        if isinstance(s, dict):
            for identity in IDENTITY_KEYS:
                if identity in s:
                    if str(s.get(identity) or "").strip() != str(r.get(identity) or "").strip():
                        r["__sample_problems__"].append("sample_identity_conflict:" + identity)
                    else:
                        r["__sample_signals__"].append("sample_identity_echo_ignored:" + identity)
            for key in OBSERVED_KEYS:
                if key not in s:
                    continue
                if key not in r or r.get(key) in (None, "", []):
                    r[key] = s[key]
                    r["__sample_signals__"].append("sample_filled:" + key)
                elif str(r.get(key)) != str(s.get(key)):
                    r["__sample_problems__"].append("sample_observed_conflict:" + key)
        merged.append(r)
    return merged


def run(rows: List[Dict[str, str]], requests: List[Dict[str, Any]],
        samples: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    by_id, by_type, by_key = build_indexes(rows)
    merged = apply_samples(requests, samples)

    # Exact-key duplicate / conflicting request detection.
    groups: Dict[Tuple[str, str, int], List[Tuple[int, Dict[str, Any]]]] = defaultdict(list)
    for idx, req in enumerate(merged):
        groups[_row_identity(req)].append((idx, req))

    group_problems: Dict[Tuple[str, str, int], List[str]] = {}
    for key, items in groups.items():
        if len(items) > 1:
            sigs = {(str(r.get("first_feature_typeName") or r.get("typeName") or ""),
                     tuple(_tags_list(r.get("field_tags", r.get("fields", [])))))
                    for _, r in items}
            if len(sigs) > 1:
                group_problems[key] = ["conflicting_duplicate_requests"]
            else:
                group_problems[key] = ["duplicate_request_rows"]

    results: List[Dict[str, Any]] = []
    for idx, req in enumerate(merged):
        key = _row_identity(req)
        res = _check_one(req, rows, by_id, by_type, by_key)
        if key in group_problems:
            res["problems"] = sorted(dict.fromkeys(res["problems"] + group_problems[key]))
            res["status"] = "fail"
        results.append(res)

    # Global duplicate/wrong-layer report.
    dup: Dict[str, List[Dict[str, Any]]] = {}
    for tn, users in by_type.items():
        distinct = {(u["level"], u["year"]) for u in users}
        if len(distinct) > 1:
            dup[tn] = users
    for res in results:
        tn = res.get("first_feature_typeName") or ""
        users = by_type.get(tn, [])
        if tn and "typeName_mismatch_inventory" in res["problems"]:
            dup.setdefault(tn, users or [{"inventory_id": res["inventory_id"],
                                          "level": res["level"], "year": res["year"]}])
            if "duplicate_typeName_across_layers" not in res["problems"]:
                res["problems"] = sorted(dict.fromkeys(res["problems"] + ["duplicate_typeName_across_layers"]))
                res["status"] = "fail"

    requested_ids = {str(r.get("inventory_id") or "").strip() for r in merged}
    unchecked = [str(r.get("inventory_id") or "").strip() for r in rows
                 if str(r.get("inventory_id") or "").strip() not in requested_ids]
    fail_count = sum(1 for x in results if x["status"] == "fail")
    ok_count = sum(1 for x in results if x["status"] == "ok")

    if not merged:
        overall = "EMPTY"
    elif fail_count > 0 or group_problems or len(dup) > 0:
        overall = "FAIL"
    elif unchecked:
        overall = "INCOMPLETE"
    else:
        overall = "PASS"

    return {
        "schema": SCHEMA,
        "summary": {
            "requests": len(merged),
            "unique_request_keys": len(groups),
            "ok": ok_count,
            "fail": fail_count,
            "duplicate_request_groups": sum(1 for p in group_problems.values() if "duplicate_request_rows" in p),
            "conflicting_request_groups": sum(1 for p in group_problems.values() if "conflicting_duplicate_requests" in p),
            "duplicate_typeName_groups": len(dup),
            "unchecked_inventory_ids": len(unchecked),
            "batch_empty": len(merged) == 0,
            "overall_status": overall,
            "full_pass": overall == "PASS",
        },
        "results": results,
        "duplicate_typeName_groups": dup,
        "unchecked_inventory_ids_sample": unchecked[:20],
        "read_only": True,
    }


def _resolve_path(p: str) -> str:
    return os.path.normcase(os.path.abspath(p))


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--header-index", required=True, help="CSV with inventory_id,level,year,typeName,field_tags")
    ap.add_argument("--requests", help="JSON file: list of {inventory_id, level, year, observed fields}")
    ap.add_argument("--samples", help="optional JSON file mapping inventory_id -> observed fields (never identity)")
    ap.add_argument("--json-out", help="create a NEW report JSON; refuses to overwrite or target an input")
    args = ap.parse_args(argv)

    input_paths = [_resolve_path(args.header_index)]
    if args.requests:
        input_paths.append(_resolve_path(args.requests))
    if args.samples:
        input_paths.append(_resolve_path(args.samples))
    if args.json_out and _resolve_path(args.json_out) in input_paths:
        sys.stderr.write("refusing to write report over an input path\n")
        return 2
    if args.json_out and os.path.exists(args.json_out):
        sys.stderr.write("refusing to overwrite existing report: %s\n" % os.path.basename(args.json_out))
        return 2

    rows = load_header_index(args.header_index)
    reqs: List[Dict[str, Any]] = []
    if args.requests:
        with open(args.requests, "r", encoding="utf-8") as fh:
            reqs = json.load(fh)
    samples: Dict[str, Any] = {}
    if args.samples:
        with open(args.samples, "r", encoding="utf-8") as fh:
            samples = json.load(fh)

    report = run(rows, reqs, samples)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        try:
            with open(args.json_out, "x", encoding="utf-8") as fh:
                fh.write(text + "\n")
        except FileExistsError:
            sys.stderr.write("refusing to overwrite existing report\n")
            return 2
    else:
        sys.stdout.write(text + "\n")
    overall = report["summary"]["overall_status"]
    if overall == "PASS":
        return 0
    if overall == "FAIL":
        return 1
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
