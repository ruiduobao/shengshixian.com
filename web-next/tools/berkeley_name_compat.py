#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only name-field compatibility helpers for Berkeley WFS-like XML (v2).

Historical County XML uses different name columns by source year:
  * most years: COUNTY_CH / CITY_CH / PROV_CH
  * 1990/1991: COUNTY_CN / CITY_CN / PROV_CN
  * 2014 Province: PNAME / SNAME

This module streams a *small local XML file* (no GIS, no shapefile, no GPKG,
no writes) and extracts the name with the source-year schema.  If both CH and
CN fields are non-empty for the same feature and disagree, that feature is
flagged NEEDS_REVIEW and never silently resolved.  It never stores or emits
place names in its report, only counts and masked checks.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

UCB_NS = "{http://UCB}"
AUDIT_SCHEMA = "ctamap.berkeley-name-compat.v1"

# name field candidates by normalized level and source year
NAME_FIELDS: Dict[str, List[str]] = {
    "County": ["COUNTY_CH", "COUNTY_CN"],
    "City": ["CITY_CH", "CITY_CN"],
    "Province": ["PROV_CH", "PROV_CN", "PNAME"],
}

# explicit source-year preference (the field that actually exists in that year)
SOURCE_YEAR_PREFERENCE: Dict[Tuple[int, str], List[str]] = {
    (1990, "County"): ["COUNTY_CN", "COUNTY_CH"],
    (1991, "County"): ["COUNTY_CN", "COUNTY_CH"],
    (1990, "City"): ["CITY_CN", "CITY_CH"],
    (1991, "City"): ["CITY_CN", "CITY_CH"],
    (1992, "City"): ["CITY_CN", "CITY_CH"],
    (1991, "Province"): ["PROV_CN", "PROV_CH"],
    (1992, "Province"): ["PROV_CN", "PROV_CH"],
    (1994, "Province"): ["PROV_CN", "PROV_CH"],
    (2014, "Province"): ["PNAME", "PROV_CH", "PROV_CN"],
}


def normalize_level(level: str) -> str:
    low = str(level or "").strip().lower()
    if low.startswith("county"):
        return "County"
    if low.startswith("city"):
        return "City"
    if low.startswith("province"):
        return "Province"
    return ""


def preference_fields(year: int, level: str) -> List[str]:
    lvl = normalize_level(level)
    if (year, lvl) in SOURCE_YEAR_PREFERENCE:
        return list(SOURCE_YEAR_PREFERENCE[(year, lvl)])
    return list(NAME_FIELDS.get(lvl, []))


def choose_name(values: Dict[str, str], year: int, level: str) -> Tuple[str, str]:
    """Return (chosen_value, resolution) where resolution is one of:
    SINGLE_SOURCE, BOTH_AGREE, CONFLICT_NEEDS_REVIEW, NO_NAME_FIELD.
    """
    prefs = preference_fields(year, level)
    vals = {k: (values.get(k) or "").strip() for k in set(prefs) | set(NAME_FIELDS.get(normalize_level(level), []))}
    nonempty = {k: v for k, v in vals.items() if v}
    if not nonempty:
        return ("", "NO_NAME_FIELD")
    if len(nonempty) > 1 and len(set(nonempty.values())) > 1:
        return ("", "CONFLICT_NEEDS_REVIEW")
    if len(nonempty) > 1:
        return (next(iter(nonempty.values())), "BOTH_AGREE")
    # single non-empty field
    return (next(iter(nonempty.values())), "SINGLE_SOURCE")


def _feature_tag(tag: str) -> bool:
    return tag.startswith(UCB_NS)


def scan_small_xml(path: str, level: str, source_year: int) -> Dict[str, Any]:
    """Stream a small XML FeatureCollection and return masked counts only.

    - feature_count
    - county/city/province name field non-empty counts (no values)
    - name_resolution counts (SINGLE_SOURCE/BOTH_AGREE/CONFLICT_NEEDS_REVIEW/NO_NAME_FIELD)
    - code_field / code_nonempty count for CODE<source_year>
    - conflict_count (features needing review)
    - layer_shape: 'county_like' / 'city_or_province_like' / 'unknown' based on tags
    - first_feature_tags: just field names (safe)
    """
    lvl = normalize_level(level)
    code_tag = f"CODE{source_year}"
    name_candidates = set()
    for v in NAME_FIELDS.values():
        name_candidates.update(v)
    name_candidates.update(["PROV_CH", "PROV_CN", "COUNTY_CH", "COUNTY_CN",
                            "CITY_CH", "CITY_CN", "PNAME"])
    feats = 0
    code_nonempty = 0
    nonempty_by_field: Dict[str, int] = {}
    resolutions: Dict[str, int] = {}
    conflicts = 0
    first_tags: List[str] = []
    cur: Dict[str, str] = {}
    seen_first = False
    try:
        for ev, el in ET.iterparse(path, events=("start", "end")):
            tag = el.tag
            if ev == "start":
                if _feature_tag(tag) and el.attrib.get("fid") is not None:
                    feats += 1
                    cur = {}
                continue
            if _feature_tag(tag) and el.attrib.get("fid") is not None:
                if not seen_first:
                    first_tags = list(cur.keys())
                    seen_first = True
                for f in name_candidates:
                    if cur.get(f, "").strip():
                        nonempty_by_field[f] = nonempty_by_field.get(f, 0) + 1
                if cur.get(code_tag, "").strip():
                    code_nonempty += 1
                _, res = choose_name(cur, source_year, lvl)
                resolutions[res] = resolutions.get(res, 0) + 1
                if res == "CONFLICT_NEEDS_REVIEW":
                    conflicts += 1
                el.clear()
                continue
            if _feature_tag(tag):
                ln = tag.split("}", 1)[1]
                if ln in name_candidates or re.fullmatch(r"CODE\d{4}", ln) or ln in ("DCODE", "PCODE"):
                    cur[ln] = (el.text or "").strip()
                el.clear()
    except ET.ParseError as exc:
        return {"path_alias": "small_xml", "error": "xml_parse_error", "detail": str(exc)[:120]}

    if lvl == "County":
        shape = "county_like" if any(f.startswith("COUNTY_") for f in first_tags) or code_nonempty else "city_or_province_like"
    elif lvl in ("City", "Province"):
        shape = "city_or_province_like" if any(f.startswith(("CITY_", "PNAME", "SNAME")) for f in first_tags) and not any(f.startswith("COUNTY_") for f in first_tags) else "county_like"
    else:
        shape = "unknown"

    return {
        "schema": AUDIT_SCHEMA,
        "level": lvl,
        "source_year": source_year,
        "feature_count": feats,
        "code_tag": code_tag,
        "code_nonempty": code_nonempty,
        "name_field_nonempty": dict(sorted(nonempty_by_field.items())),
        "name_resolution": dict(sorted(resolutions.items())),
        "conflict_needs_review_count": conflicts,
        "first_feature_tags": first_tags,
        "layer_shape": shape,
    }


def masked_sample_row(values: Dict[str, str], year: int, level: str) -> Dict[str, Any]:
    """Return a de-identified row: only field presence + resolution, no names/codes."""
    chosen, res = choose_name(values, year, level)
    return {
        "level": normalize_level(level),
        "source_year": year,
        "present_fields": sorted(k for k, v in values.items()
                                  if k in ("COUNTY_CH", "COUNTY_CN", "CITY_CH", "CITY_CN",
                                           "PROV_CH", "PROV_CN", "PNAME", "SNAME") and (v or "").strip()),
        "name_resolution": res,
        "needs_review": res == "CONFLICT_NEEDS_REVIEW",
        "has_code": bool((values or {}).get("code")),
    }


def main(argv=None) -> int:
    import argparse, json, os, sys
    ap = argparse.ArgumentParser(description="Read-only small XML name-field compatibility stats (no names emitted).")
    ap.add_argument("--xml", required=True, help="small local XML FeatureCollection path (read-only stream)")
    ap.add_argument("--level", required=True, help="County / City / Province")
    ap.add_argument("--year", required=True, type=int, help="source year")
    ap.add_argument("--json-out", help="create a NEW report JSON; refuses to overwrite")
    args = ap.parse_args(argv)
    if args.json_out and os.path.exists(args.json_out):
        sys.stderr.write("refusing to overwrite existing report: %s\n" % os.path.basename(args.json_out))
        return 2
    rep = scan_small_xml(args.xml, args.level, args.year)
    text = json.dumps(rep, ensure_ascii=False, indent=2)
    if args.json_out:
        try:
            with open(args.json_out, "x", encoding="utf-8") as fh:
                fh.write(text + "\n")
        except FileExistsError:
            return 2
    else:
        sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
