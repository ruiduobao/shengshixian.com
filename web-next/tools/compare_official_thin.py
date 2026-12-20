#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Portable read-only same-period official year-end code table vs CTAmap thin index diff.

CLI (required):
  --year YYYY
  --official PATH
  --thin PATH
  --output PATH
Optional:
  --expected-official-sha256 HEX
  --expected-thin-sha256 HEX
  --snapshot-date STR   (default: YYYY-01-01 00:00:00)
  --cutoff STR          (default: (YYYY-1)-12-31)

Design constraints:
  * Standard library only; no network, no GPKG/geometry read, no source writes.
  * No private absolute paths are embedded; inputs/output are caller-supplied.
  * Supports several official table formats: HTML/Excel <td> cell pairs,
    quoted-printable .mhtml/.mht, and whitespace/pipe separated text lines.
  * Formal administrative rows are compared by level; special regions,
    00-ending carriers and non-6-digit placeholders are classified separately.
  * County missing/extra/name diffs and same-name-code-position diffs are
    emitted as *review* items, never auto-confirmed as errors.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import quopri
import re
from datetime import datetime
from pathlib import Path

SCHEMA = "ctamap.official-thin-compare.v1"
SPECIAL_REGIONS = {"710000", "810000", "820000"}
ADMIN_CARRIER_NAMES = {
    "市辖区", "县", "省直辖县级行政区划", "自治区直辖县级行政区划",
}
ADMIN_CARRIER_KINDS = {
    "不统计", "不设区地级市", "县", "市辖区", "省直辖县级行政区划",
    "自治区直辖县级行政区划",
}
HEADER_WORDS = ("代码", "名称", "行政区划", "序号", "备注", "说明", "合计")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def clean_text(value: str) -> str:
    value = re.sub(r"<[^>]+>", " ", value)
    value = html.unescape(value).replace("\xa0", " ")
    return re.sub(r"\s+", " ", value).strip(" \t|,;：:")


def clean_name(value: str) -> str | None:
    name = clean_text(value)
    if not name or len(name) > 40:
        return None
    if not re.search(r"[\u4e00-\u9fff]", name):
        return None
    if re.search(r"\d", name):
        return None
    if any(w in name for w in HEADER_WORDS):
        return None
    return name


CJK_GAP_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")


def name_match_key(value: str) -> str:
    """Collapse only layout whitespace between adjacent CJK characters for matching.

    Raw names are kept unchanged for display; spaces next to non-CJK characters
    (or semantic separators) are not removed.
    """
    return CJK_GAP_RE.sub("", value)


def decode_official_bytes(raw: bytes, path: Path) -> tuple[str, bool]:
    """Return decoded text and whether quoted-printable decoding was applied."""
    lower_head = raw[:4096].lower()
    is_qp = (
        b"quoted-printable" in lower_head
        or path.suffix.lower() in (".mhtml", ".mht")
    )
    if is_qp:
        try:
            raw = quopri.decodestring(raw)
        except Exception:
            pass
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk", "big5", "latin1"):
        try:
            return raw.decode(enc), is_qp
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace"), is_qp


def extract_pairs_from_html(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    # Row-based parsing first: code cell followed by a name cell in same <tr>.
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", text, re.S | re.I):
        cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S | re.I)
        for i, cell in enumerate(cells):
            ctext = clean_text(cell)
            m = re.fullmatch(r"(\d{6})\s+(.+)", ctext)
            if m:
                nm = clean_name(m.group(2))
                if nm:
                    out.setdefault(m.group(1), nm)
                continue
            if re.fullmatch(r"\d{6}", ctext):
                for nxt in cells[i + 1:i + 3]:
                    nm = clean_name(nxt)
                    if nm:
                        out.setdefault(ctext, nm)
                        break
    if out:
        return out
    # Flat <td> fallback for irregular rows.
    cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", text, re.S | re.I)
    vals = [clean_text(c) for c in cells]
    for i, v in enumerate(vals):
        m = re.fullmatch(r"(\d{6})\s+(.+)", v)
        if m:
            nm = clean_name(m.group(2))
            if nm:
                out.setdefault(m.group(1), nm)
            continue
        if re.fullmatch(r"\d{6}", v) and i + 1 < len(vals):
            nm = clean_name(vals[i + 1])
            if nm:
                out.setdefault(v, nm)
    return out


def extract_pairs_from_text(text: str) -> dict[str, str]:
    plain = re.sub(r"<[^>]+>", " ", text)
    plain = html.unescape(plain).replace("\xa0", " ")
    out: dict[str, str] = {}
    for raw_line in plain.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^\s*\|?\s*(\d{6})\s*[\s,，|\t]+(.+?)\s*\|?\s*$", line)
        if m:
            nm = clean_name(m.group(2))
            if nm:
                out.setdefault(m.group(1), nm)
                continue
        # Multiple pairs on one line (e.g. "110000 北京市 120000 天津市").
        for cm in re.finditer(r"(?<!\d)(\d{6})\s+([\u4e00-\u9fff][^\d\n|]{0,39})", line):
            nm = clean_name(cm.group(2))
            if nm:
                out.setdefault(cm.group(1), nm)
    return out


def parse_official(path: Path) -> tuple[dict[str, str], dict]:
    raw = path.read_bytes()
    text, qp = decode_official_bytes(raw, path)
    has_html = bool(re.search(r"<t[dh][^>]*>", text, re.I))
    pairs = extract_pairs_from_html(text) if has_html else {}
    if len(pairs) < 2:
        pairs = extract_pairs_from_text(text)
    if not pairs:
        raise SystemExit(f"could not parse any 6-digit code/name pairs from official table: {path}")
    dup_codes: list[str] = []
    # Detect duplicates independently by a second pass over flat cells/lines is noisy;
    # report duplicates only where pair extraction saw the same code twice is handled
    # by the caller-visible duplicate check below in parse_official_rows.
    plain = re.sub(r"<[^>]+>", " ", text)
    plain = html.unescape(plain).replace("\xa0", " ")
    plain = re.sub(r"\s+", " ", plain)
    meta = {
        "quoted_printable_decoded": qp,
        "html_table_detected": has_html,
        "parser_mode": "html_cells" if has_html and len(pairs) >= 2 else "text_lines",
        "duplicate_codes": dup_codes,
        "plain_text_sample": plain[:300],
    }
    return pairs, meta


def parse_official_with_dups(path: Path) -> tuple[dict[str, str], list[str], dict]:
    """Duplicate-aware parser: count code occurrences before first-wins dedupe."""
    raw = path.read_bytes()
    text, qp = decode_official_bytes(raw, path)
    has_html = bool(re.search(r"<t[dh][^>]*>", text, re.I))
    codes_seen: list[str] = []
    out: dict[str, str] = {}

    def add(code: str, name_cell: str):
        nm = clean_name(name_cell)
        if not nm:
            return
        codes_seen.append(code)
        out.setdefault(code, nm)

    if has_html:
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", text, re.S | re.I):
            cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S | re.I)
            for i, cell in enumerate(cells):
                ctext = clean_text(cell)
                m = re.fullmatch(r"(\d{6})\s+(.+)", ctext)
                if m:
                    add(m.group(1), m.group(2))
                    continue
                if re.fullmatch(r"\d{6}", ctext):
                    for nxt in cells[i + 1:i + 3]:
                        if clean_name(nxt):
                            add(ctext, nxt)
                            break
        if not out:
            cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", text, re.S | re.I)
            vals = [clean_text(c) for c in cells]
            for i, v in enumerate(vals):
                m = re.fullmatch(r"(\d{6})\s+(.+)", v)
                if m:
                    add(m.group(1), m.group(2))
                elif re.fullmatch(r"\d{6}", v) and i + 1 < len(vals):
                    add(v, vals[i + 1])
    else:
        plain = html.unescape(re.sub(r"<[^>]+>", " ", text)).replace("\xa0", " ")
        for raw_line in plain.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            m = re.match(r"^\s*\|?\s*(\d{6})\s*[\s,，|\t]+(.+?)\s*\|?\s*$", line)
            if m:
                add(m.group(1), m.group(2))
                continue
            for cm in re.finditer(r"(?<!\d)(\d{6})\s+([\u4e00-\u9fff][^\d\n|]{0,39})", line):
                add(cm.group(1), cm.group(2))
    if not out:
        raise SystemExit(f"could not parse any 6-digit code/name pairs from official table: {path}")
    counts: dict[str, int] = {}
    for c in codes_seen:
        counts[c] = counts.get(c, 0) + 1
    dups = sorted(c for c, n in counts.items() if n > 1)
    plain = re.sub(r"<[^>]+>", " ", text)
    plain = html.unescape(plain).replace("\xa0", " ")
    plain = re.sub(r"\s+", " ", plain)
    meta = {
        "quoted_printable_decoded": qp,
        "html_table_detected": has_html,
        "parser_mode": "html_cells" if has_html else "text_lines",
        "duplicate_codes": dups,
        "plain_text_sample": plain[:300],
    }
    return out, dups, meta


def official_levels(table: dict[str, str]) -> dict[str, dict[str, str]]:
    province, prefecture, county = {}, {}, {}
    for c, n in table.items():
        if c.endswith("0000"):
            province[c] = n
        elif c.endswith("00"):
            prefecture[c] = n
        else:
            county[c] = n
    return {"province": province, "prefecture": prefecture, "county": county}


STAR_FOOTNOTE_RULE_SCHEMA = "ctamap.official-star-footnote-normalization.v1"


def detect_star_footnote_rule(official_path: Path) -> str | None:
    """Return exact sentence of an explicit same-table '*' footnote rule, else None.

    Requires marker '*', '行政区划代码', code positions 3-4 ('第三、四位'),
    rule value 90, and '汇总码' in the same sentence of the same official table.
    """
    text, _ = decode_official_bytes(official_path.read_bytes(), official_path)
    plain = html.unescape(re.sub(r"<[^>]+>", " ", text)).replace("\xa0", " ")
    plain = re.sub(r"\s+", " ", plain)
    for sentence in re.split(r"(?<=[。；;])", plain):
        s = sentence.strip()
        if (
            "标记" in s
            and "*" in s
            and "行政区划代码" in s
            and re.search(r"第[三3]\s*[、,，]?\s*[四4]\s*位", s)
            and re.search(r"90\s*表示", s)
            and "汇总码" in s
        ):
            return s
    return None


def build_star_footnote_comparison(
    table: dict[str, str], rule_sentence: str | None
) -> tuple[dict[str, str], list[dict], list[dict]]:
    """Narrow comparison-key normalization authorized by the same-table note.

    Raw table/display names are never mutated. Only a single trailing '*' on a
    6-digit code whose positions 3-4 are '90' is normalized; every other star
    shape or mismatching code stays untouched and therefore still reports.
    """
    all_star_codes = [c for c, n in table.items() if "*" in n]
    if not rule_sentence:
        return table, [], [{"code": c, "official_display_raw": table[c]} for c in sorted(all_star_codes)]
    entries: list[dict] = []
    untouched: list[dict] = []
    compare_table = dict(table)
    for code in sorted(all_star_codes):
        raw_name = table[code]
        eligible = (
            bool(re.fullmatch(r"\d{6}", code))
            and code[2:4] == "90"
            and raw_name.endswith("*")
            and raw_name.count("*") == 1
            and len(raw_name) > 1
        )
        if eligible:
            base = raw_name[:-1]
            compare_table[code] = base
            entries.append({
                "code": code,
                "code_positions_3_4": code[2:4],
                "official_display_raw": raw_name,
                "official_comparison_name": base,
                "class": "authorized_star_footnote_marker_only",
            })
        else:
            untouched.append({"code": code, "official_display_raw": raw_name})
    return compare_table, entries, untouched


def infer_level(row: dict) -> str:
    lv = str(row.get("level") or row.get("层级") or "").strip().lower()
    if lv in ("province", "prefecture", "county"):
        return lv
    code = str(row.get("code") or "").strip()
    if re.fullmatch(r"\d{6}", code):
        if code.endswith("0000"):
            return "province"
        if code.endswith("00"):
            return "prefecture"
    return "county"


def classify_prefecture_extra(code: str, name: str, kind: str) -> str:
    if code in SPECIAL_REGIONS:
        return "special_region_carrier"
    if name in ADMIN_CARRIER_NAMES or kind in ADMIN_CARRIER_KINDS:
        return "admin_carrier_row"
    return "unclassified_prefecture_extra_review"


def compare(year: int, official_path: Path, thin_path: Path, snapshot_date: str,
            cutoff: str, expected_official_sha: str | None,
            expected_thin_sha: str | None) -> dict:
    official_sha = sha256_file(official_path)
    thin_sha = sha256_file(thin_path)
    if expected_official_sha and official_sha.lower() != expected_official_sha.lower():
        raise SystemExit(f"official sha256 mismatch: got {official_sha}, expected {expected_official_sha}")
    if expected_thin_sha and thin_sha.lower() != expected_thin_sha.lower():
        raise SystemExit(f"thin sha256 mismatch: got {thin_sha}, expected {expected_thin_sha}")

    table, dups, off_meta = parse_official_with_dups(official_path)
    star_footnote_rule = detect_star_footnote_rule(official_path)
    compare_table, star_footnote_entries, untouched_star_rows = build_star_footnote_comparison(
        table, star_footnote_rule
    )
    off_display = official_levels(table)
    off = official_levels(compare_table)
    footnote_normalized_matches: list[dict] = []

    raw_thin = json.loads(thin_path.read_text(encoding="utf-8"))
    rows = raw_thin.get("results") if isinstance(raw_thin, dict) else raw_thin
    if not isinstance(rows, list):
        raise SystemExit("thin index JSON must be a list or contain a 'results' list")
    for r in rows:
        if not isinstance(r, dict):
            raise SystemExit("thin index row must be an object")
        r["_level"] = infer_level(r)
        r["code"] = str(r.get("code") or "").strip()
        r["name"] = str(r.get("name") or "").strip()
        r["kind"] = str(r.get("kind") or "").strip()

    # Official text anchor hint: previous year-end mention.
    cutoff_year = str(year - 1)
    plain_sample = off_meta.get("plain_text_sample", "")
    plain_sample_compact = re.sub(r"\s+", "", plain_sample)
    anchor_mentions = any(token in plain_sample_compact for token in (
        f"{cutoff_year}年12月", f"截至{cutoff_year}年12月31日", f"截止{cutoff_year}年12月31日",
        f"{cutoff_year}年中华人民共和国行政区划代码",
    ))
    normalized_cjk_space_matches = []

    # ---------------- province
    prov_rows = [r for r in rows if r["_level"] == "province"]
    prov_m: dict[str, str] = {}
    prov_extra_carriers, prov_extra_review = [], []
    for r in prov_rows:
        c = r["code"]
        if c in off["province"]:
            prov_m.setdefault(c, r["name"])
        elif c in SPECIAL_REGIONS:
            prov_extra_carriers.append({"code": c, "name": r["name"], "kind": r["kind"], "class": "special_region_carrier"})
        else:
            prov_extra_review.append({"code": c, "name": r["name"], "kind": r["kind"], "class": "province_extra_review"})
    prov_missing = sorted(set(off["province"]) - set(prov_m))
    prov_nd = []
    for c in sorted(prov_m):
        off_raw, off_cmp = off_display["province"][c], off["province"][c]
        if prov_m[c] == off_raw:
            continue
        if off_raw != off_cmp and prov_m[c] == off_cmp:
            footnote_normalized_matches.append({
                "level": "province", "code": c, "cta_raw": prov_m[c],
                "official_display_raw": off_raw, "official_comparison_name": off_cmp,
                "class": "authorized_star_footnote_marker_only_match",
            })
            continue
        if name_match_key(prov_m[c]) == name_match_key(off_cmp):
            normalized_cjk_space_matches.append({
                "level": "province", "code": c, "cta_raw": prov_m[c], "official_raw": off_raw,
                "match_key": name_match_key(off_cmp), "class": "normalized_cjk_internal_space_match",
            })
        else:
            item = {"code": c, "cta": prov_m[c], "official": off_raw, "class": "province_name_diff_review"}
            if off_raw != off_cmp:
                item["official_comparison_name"] = off_cmp
            prov_nd.append(item)
    province = {
        "official_count": len(off["province"]),
        "cta_rows": len(prov_rows),
        "matched_codes": len(prov_m),
        "missing": [{"code": c, "official": off_display["province"][c], "class": "province_missing_review"} for c in prov_missing],
        "extra_carriers": prov_extra_carriers,
        "extra_review": prov_extra_review,
        "name_diff": prov_nd,
    }

    # ---------------- prefecture
    pref_rows = [r for r in rows if r["_level"] == "prefecture"]
    pref_m: dict[str, str] = {}
    pref_carriers, pref_review = [], []
    for r in pref_rows:
        c = r["code"]
        if c in off["prefecture"]:
            pref_m.setdefault(c, r["name"])
        else:
            cls = classify_prefecture_extra(c, r["name"], r["kind"])
            item = {"code": c, "name": r["name"], "kind": r["kind"], "class": cls}
            if cls == "unclassified_prefecture_extra_review":
                pref_review.append(item)
            else:
                pref_carriers.append(item)
    pref_missing = sorted(set(off["prefecture"]) - set(pref_m))
    pref_nd = []
    for c in sorted(pref_m):
        off_raw, off_cmp = off_display["prefecture"][c], off["prefecture"][c]
        if pref_m[c] == off_raw:
            continue
        if off_raw != off_cmp and pref_m[c] == off_cmp:
            footnote_normalized_matches.append({
                "level": "prefecture", "code": c, "cta_raw": pref_m[c],
                "official_display_raw": off_raw, "official_comparison_name": off_cmp,
                "class": "authorized_star_footnote_marker_only_match",
            })
            continue
        if name_match_key(pref_m[c]) == name_match_key(off_cmp):
            normalized_cjk_space_matches.append({
                "level": "prefecture", "code": c, "cta_raw": pref_m[c], "official_raw": off_raw,
                "match_key": name_match_key(off_cmp), "class": "normalized_cjk_internal_space_match",
            })
        else:
            item = {"code": c, "cta": pref_m[c], "official": off_raw, "class": "prefecture_name_diff_review"}
            if off_raw != off_cmp:
                item["official_comparison_name"] = off_cmp
            pref_nd.append(item)
    prefecture = {
        "official_count": len(off["prefecture"]),
        "cta_rows": len(pref_rows),
        "matched_codes": len(pref_m),
        "missing": [{"code": c, "official": off_display["prefecture"][c], "class": "prefecture_missing_review"} for c in pref_missing],
        "extra_carriers": pref_carriers,
        "extra_review": pref_review,
        "name_diff": pref_nd,
    }

    # ---------------- county
    cty_rows = [r for r in rows if r["_level"] == "county"]
    cty_formal: dict[str, dict] = {}
    cty_placeholders, cty_special_carriers, cty_00_carriers, cty_dups = [], [], [], []
    for r in cty_rows:
        c = r["code"]
        if not re.fullmatch(r"\d{6}", c) or c == "000000":
            cty_placeholders.append({"code": c, "name": r["name"], "kind": r["kind"], "class": "placeholder_non_administrative"})
            continue
        if c.endswith("00") and c not in off["county"]:
            cls = "special_region_carrier" if c in SPECIAL_REGIONS else "00end_special_carrier"
            item = {"code": c, "name": r["name"], "kind": r["kind"], "class": cls}
            if c in SPECIAL_REGIONS:
                cty_special_carriers.append(item)
            else:
                cty_00_carriers.append(item)
            continue
        if c in cty_formal:
            cty_dups.append({"code": c, "first": cty_formal[c]["name"], "second": r["name"]})
            continue
        cty_formal[c] = r

    cta_name_codes: dict[str, list[str]] = {}
    for c, r in cty_formal.items():
        cta_name_codes.setdefault(name_match_key(r["name"]), []).append(c)
    off_name_codes: dict[str, list[str]] = {}
    for c, n in off["county"].items():
        off_name_codes.setdefault(name_match_key(n), []).append(c)

    matched = set(cty_formal) & set(off["county"])
    extra_codes = sorted(set(cty_formal) - set(off["county"]))
    missing_codes = sorted(set(off["county"]) - set(cty_formal))
    review_items = []
    for c in missing_codes:
        on_cmp = off["county"][c]
        on_display = off_display["county"][c]
        other_cta = sorted(cta_name_codes.get(name_match_key(on_cmp), []))
        cls = "same_name_other_cta_code_position_review" if other_cta else "county_missing_name_absent_review"
        item = {
            "kind": "missing_official_code", "code": c, "official_name": on_display,
            "cta_same_name_codes": other_cta, "class": cls,
            "status": "needs_evidence_not_confirmed_error",
        }
        if on_display != on_cmp:
            item["official_name_comparison"] = on_cmp
        review_items.append(item)
    for c in extra_codes:
        cn = cty_formal[c]["name"]
        other_off = sorted(off_name_codes.get(name_match_key(cn), []))
        cls = "same_name_other_official_code_position_review" if other_off else "county_extra_name_absent_review"
        review_items.append({
            "kind": "extra_cta_code", "code": c, "cta_name": cn,
            "official_same_name_codes": other_off, "class": cls,
            "status": "needs_evidence_not_confirmed_error",
        })
    name_diff_items = []
    for c in sorted(matched):
        cn = cty_formal[c]["name"]
        on_display, on_cmp = off_display["county"][c], off["county"][c]
        if cn == on_display:
            continue
        if on_display != on_cmp and cn == on_cmp:
            footnote_normalized_matches.append({
                "level": "county", "code": c, "cta_raw": cn,
                "official_display_raw": on_display, "official_comparison_name": on_cmp,
                "class": "authorized_star_footnote_marker_only_match",
            })
            continue
        if name_match_key(cn) == name_match_key(on_cmp):
            normalized_cjk_space_matches.append({
                "level": "county", "code": c, "cta_raw": cn, "official_raw": on_display,
                "match_key": name_match_key(on_cmp), "class": "normalized_cjk_internal_space_match",
            })
            continue
        cta_other = sorted(off_name_codes.get(name_match_key(cn), []))
        off_other = sorted(cta_name_codes.get(name_match_key(on_cmp), []))
        if cta_other or off_other:
            cls = "same_name_code_pair_swap_or_rebind_hold"
        else:
            cls = "same_code_name_text_diff_review"
        item = {
            "kind": "same_code_name_diff", "code": c, "cta": cn, "official": on_display,
            "cta_name_in_official_codes": cta_other,
            "official_name_in_cta_codes": off_other,
            "class": cls, "status": "needs_evidence_not_confirmed_error",
        }
        if on_display != on_cmp:
            item["official_comparison_name"] = on_cmp
        name_diff_items.append(item)
        review_items.append(item)

    # Same-name code-position groups (covers swaps/position differences without calling them errors).
    code_position_groups = []
    for nm_key in sorted(set(cta_name_codes) & set(off_name_codes)):
        cta_codes = sorted(cta_name_codes[nm_key])
        off_codes = sorted(off_name_codes[nm_key])
        if set(cta_codes) != set(off_codes):
            cta_raw_names = sorted({cty_formal[c]["name"] for c in cta_codes})
            off_raw_names = sorted({off_display["county"][c] for c in off_codes})
            code_position_groups.append({
                "name": nm_key, "cta_raw_names": cta_raw_names, "official_raw_names": off_raw_names,
                "cta_codes": cta_codes, "official_codes": off_codes,
                "class": "same_name_code_position_diff_review",
                "status": "needs_evidence_not_confirmed_error",
            })

    county = {
        "official_count": len(off["county"]),
        "cta_rows": len(cty_rows),
        "cta_formal_rows": len(cty_formal),
        "matched_codes": len(matched),
        "missing_review": [x for x in review_items if x["kind"] == "missing_official_code"],
        "extra_review": [x for x in review_items if x["kind"] == "extra_cta_code"],
        "name_diff_review": name_diff_items,
        "placeholders": cty_placeholders,
        "special_region_carriers": cty_special_carriers,
        "special_00_carriers": cty_00_carriers,
        "duplicate_formal_codes": cty_dups,
    }

    formal_diff_counts = {
        "province_missing": len(prov_missing),
        "province_extra_review": len(prov_extra_review),
        "province_name_diff": len(prov_nd),
        "prefecture_missing": len(pref_missing),
        "prefecture_extra_review": len(pref_review),
        "prefecture_name_diff": len(pref_nd),
        "county_missing_review": len(missing_codes),
        "county_extra_review": len(extra_codes),
        "county_name_diff_review": len(name_diff_items),
    }
    class_counts: dict[str, int] = {}
    for item in review_items:
        class_counts[item["class"]] = class_counts.get(item["class"], 0) + 1
    for item in prov_extra_review:
        class_counts[item["class"]] = class_counts.get(item["class"], 0) + 1
    for item in pref_review:
        class_counts[item["class"]] = class_counts.get(item["class"], 0) + 1
    class_counts["province_formal_match"] = len(prov_m)
    class_counts["prefecture_formal_match"] = len(pref_m)
    class_counts["prefecture_admin_carrier_rows"] = len(pref_carriers)
    class_counts["county_formal_match"] = len(matched)
    class_counts["county_placeholder_non_administrative"] = len(cty_placeholders)
    class_counts["county_special_region_carrier"] = len(cty_special_carriers)
    class_counts["county_00end_special_carrier"] = len(cty_00_carriers)
    class_counts["same_name_code_position_groups"] = len(code_position_groups)
    class_counts["normalized_cjk_internal_space_matches"] = len(normalized_cjk_space_matches)

    result = {
        "schema": SCHEMA,
        "created_local": datetime.now().date().isoformat(),
        "status": "READ_ONLY_THIN_COMPARE_NOT_APPLIED",
        "tool": {"name": "compare_official_thin.py", "version": "1.0"},
        "anchor": {
            "cta_year": year,
            "snapshot_date": snapshot_date,
            "cutoff": cutoff,
            "official_year_end": cutoff,
            "official_cutoff_year": year - 1,
            "official_plain_text_mentions_cutoff_year": anchor_mentions,
        },
        "pins": {
            "official": {
                "path": str(official_path), "bytes": official_path.stat().st_size,
                "sha256": official_sha,
                "expected_sha256": expected_official_sha,
                "expected_sha_match": None if not expected_official_sha else official_sha.lower() == expected_official_sha.lower(),
                "format": off_meta,
            },
            "thin": {
                "path": str(thin_path), "bytes": thin_path.stat().st_size,
                "sha256": thin_sha,
                "expected_sha256": expected_thin_sha,
                "expected_sha_match": None if not expected_thin_sha else thin_sha.lower() == expected_thin_sha.lower(),
            },
        },
        "official": {
            "total_rows": len(table),
            "by_level": {k: len(v) for k, v in off.items()},
            "duplicate_codes": dups,
        },
        "cta_thin": {
            "total_rows": len(rows),
            "by_level": {lv: sum(1 for r in rows if r["_level"] == lv)
                         for lv in ("province", "prefecture", "county")},
        },
        "layers": {"province": province, "prefecture": prefecture, "county": county},
        "formal_diff_counts": formal_diff_counts,
        "difference_classes": class_counts,
        "review_items": review_items,
        "code_position_groups": code_position_groups,
        "normalized_cjk_space_matches": normalized_cjk_space_matches,
        "name_matching_policy": "raw names preserved for display; matching only collapses layout whitespace between adjacent CJK characters; spaces next to non-CJK/semantic separators are not stripped",
        "confirmed_candidates": [],
        "confirmed_candidates_note": (
            "This tool never auto-confirms county missing/extra/name or same-name-code-position "
            "differences as errors. Review items require old geometry/catalog/official-history evidence "
            "and independent verification before any candidate or repair."
        ),
        "boundaries": {
            "read_only": True,
            "gpkg_opened": False,
            "geometry_read": False,
            "network_used": False,
            "source_modified": False,
            "not_full_year_history_or_geometry_pass": True,
        },
    }
    if star_footnote_rule is not None and (star_footnote_entries or untouched_star_rows):
        result["footnote_normalization"] = {
            "schema": STAR_FOOTNOTE_RULE_SCHEMA,
            "enabled": bool(star_footnote_entries),
            "trigger": "same official table explicit note + code positions 3-4=90 + single trailing '*' marker",
            "evidence_note_sentence": star_footnote_rule,
            "raw_display_preserved": True,
            "raw_html_modified": False,
            "generic_strip": False,
            "normalized_count": len(star_footnote_entries),
            "normalized_rows": star_footnote_entries,
            "untouched_star_rows": untouched_star_rows,
            "normalized_matches": footnote_normalized_matches,
        }
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Same-period official year-end code table vs thin index diff (read-only)")
    ap.add_argument("--year", type=int, required=True, help="CTAmap year YYYY; official year-end anchor is YYYY-1")
    ap.add_argument("--official", required=True, help="path to official code table (HTML/MHTML/text)")
    ap.add_argument("--thin", required=True, help="path to thin index JSON (list or {'results': [...]})")
    ap.add_argument("--output", required=True, help="output JSON path")
    ap.add_argument("--expected-official-sha256", default=None)
    ap.add_argument("--expected-thin-sha256", default=None)
    ap.add_argument("--snapshot-date", default=None)
    ap.add_argument("--cutoff", default=None)
    args = ap.parse_args(argv)
    snapshot_date = args.snapshot_date or f"{args.year:04d}-01-01 00:00:00"
    cutoff = args.cutoff or f"{args.year - 1:04d}-12-31"
    result = compare(
        args.year, Path(args.official), Path(args.thin), snapshot_date, cutoff,
        args.expected_official_sha256, args.expected_thin_sha256,
    )
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "year": args.year,
        "official_rows": result["official"]["total_rows"],
        "official_by_level": result["official"]["by_level"],
        "cta_by_level": result["cta_thin"]["by_level"],
        "formal_diff_counts": result["formal_diff_counts"],
        "review_items": len(result["review_items"]),
        "code_position_groups": len(result["code_position_groups"]),
        "output": str(out_path),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
