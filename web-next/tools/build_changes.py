#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build the public CTAmap change-event index for 1949-1999 (early.json).

This script is deliberately conservative.  It only emits events whose
predecessor/successor can be found in the R1 annual snapshots, and it never
copies internal paths, review-state fields, hashes or source-row metadata into
the public JSON.

Sources (all read-only; machine-specific paths are supplied explicitly via
--r1-dir, --gpkg-dir, --master or the CTAMAP_R1_DIR, CTAMAP_R1_GPKG_DIR,
CTAMAP_EVENT_MASTER environment variables):
  * <r1-dir>/02_annual_change_docs_1949_1999/*.md
      1980-1989 clean annual change tables and their code-mapping tables.
  * <gpkg-dir>/TYYYY.gpkg
      1990-1999 structured "沿革事件JSON" attributes plus snapshot lookup for
      every year used to validate codes/levels.
  * <r1-dir>/data/ctamap.sqlite
      r1_event: separately curated 1949-1999 event annex with public URLs.
  * <master> (optional; supplied via --master or CTAMAP_EVENT_MASTER)
      Legacy candidate table.  It is read for audit/fallback only: the file has
      cross-row province contamination and bulk code-recode rows, so it is not
      allowed to create an event unless the names are independently found in
      the annual snapshots.

Output:
  runtime/changes/early.json   (array; one object per documented event)

Field whitelist (exactly these keys):
  id, year, title, type, province, name, code, level, source,
  beforeName, beforeCode, afterName, afterCode

`year` is the first annual snapshot AFTER the event took effect.  For an event
in calendar year Y this is normally Y+1.  When the source explicitly gives a
later implementation/observation snapshot, that snapshot is used instead.
If a field cannot be confirmed, it is left as an empty string and the source
string ends with a short public caveat such as "；代码待核" or "；省份待核".
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

SITE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_R1_DIR = Path(
    os.environ.get("CTAMAP_R1_DIR")
    or (SITE_ROOT.parent / "CTAmap_1949_2026_R1")
)
DEFAULT_R1_GPKG_DIR = Path(
    os.environ.get("CTAMAP_R1_GPKG_DIR")
    or (SITE_ROOT.parent / "CTAmap_1949_2026_R1_GPKG")
)
DEFAULT_MASTER = (
    Path(os.environ["CTAMAP_EVENT_MASTER"])
    if os.environ.get("CTAMAP_EVENT_MASTER", "").strip()
    else None
)
DEFAULT_OUTPUT = SITE_ROOT / "runtime" / "changes" / "early.json"

FIELDS = (
    "id", "year", "title", "type", "province", "name", "code", "level",
    "source", "beforeName", "beforeCode", "afterName", "afterCode",
)
LEVELS = ("province", "prefecture", "county")
LEVEL_CN = {"省级": "province", "地级": "prefecture", "县级": "county",
            "province": "province", "prefecture": "prefecture",
            "county": "county"}
PROVINCES = {
    "北京市", "天津市", "河北省", "山西省", "内蒙古自治区", "辽宁省",
    "吉林省", "黑龙江省", "上海市", "江苏省", "浙江省", "安徽省",
    "福建省", "江西省", "山东省", "河南省", "湖北省", "湖南省",
    "广东省", "广西壮族自治区", "海南省", "重庆市", "四川省",
    "贵州省", "云南省", "西藏自治区", "陕西省", "甘肃省", "青海省",
    "宁夏回族自治区", "新疆维吾尔自治区", "台湾省", "香港特别行政区",
    "澳门特别行政区",
}
COMMON_AMBIGUOUS = {
    "城区", "郊区", "市中区", "东区", "西区", "南区", "北区",
    "西城区", "东城区", "矿区", "新区",
}
GENERIC_NAMES = {
    "", "相关辖区", "调整建制", "新行政建制", "新设", "其他", "部分辖区",
    "辽宁省部分辖区", "全国", "当前已核事件未命中", "辅助承载非正式实体",
}
MAP_OPS = ("撤销设立", "整建制隶属调整", "撤销", "设立", "并入", "更名",
           "划出", "划归", "划入", "分出", "分设", "调整", "改设", "升格",
           "恢复", "保留", "转隶", "接管")
NON_EVENT_HINTS = (
    "革委会", "军管会", "机构更替", "不产生可认定", "暂不核定",
    "不等于完成", "批准不等于", "统计", "合计", "名录",
    "代码联动调整", "代码规范化", "仅代码",
)
PRIVATE_PATH_RE = re.compile(
    r"(?i)(?:(?<![\w.])/(?:home|Users|root|mnt)/|"
    r"source_keys|source_file|source_row|sha256|review_state|"
    r"proposal|提案|议案)"
)
# Keep the drive-letter check separate so public URLs such as https://... are
# never mistaken for a Windows drive path.
DRIVE_PATH_RE = re.compile(r"(?i)(?<![A-Za-z0-9])[A-Za-z]:[\\/]")


# ---------------------------------------------------------------------------
# text helpers
# ---------------------------------------------------------------------------

def clean_text(value) -> str:
    if value is None:
        return ""
    text = str(value).replace("\u3000", " ")
    text = text.replace("**", "").replace("`", "")
    text = re.sub(r"^\s*(?:[（(]\s*\d+\s*[）)]|\d+\s*[．.、])\s*", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip(" \t\r\n|")


def split_units(value: str) -> list[str]:
    value = clean_text(value)
    if not value:
        return []
    value = value.replace("（部分）", "").replace("(部分)", "")
    parts = re.split(r"[；;]", value)
    result: list[str] = []
    for part in parts:
        part = clean_text(part)
        part = re.sub(r"^(?:原|旧|当时|前期)", "", part).strip()
        part = re.sub(r"[，,。].*$", "", part).strip()
        if part and part not in GENERIC_NAMES and not part.startswith("相关"):
            result.append(part)
    return list(dict.fromkeys(result))


def strip_unit_suffix_for_match(name: str) -> str:
    text = clean_text(name)
    text = re.sub(r"[（(].*?[）)]", "", text).strip()
    text = re.sub(r"(?:等)?(?:[一二三四五六七八九十\d]+)?(?:个)?(?:县|市|区|旗)$", "", text)
    return text


def normalise_level(value: str) -> str:
    value = clean_text(value)
    if value in LEVEL_CN:
        return LEVEL_CN[value]
    if value in LEVELS:
        return value
    if "省" in value and "地" not in value and "县" not in value:
        return "province"
    if "地" in value or "州" in value or "盟" in value:
        return "prefecture"
    if "县" in value or "区" in value or "旗" in value:
        return "county"
    return ""


def infer_level(name: str) -> str:
    name = clean_text(name)
    if not name:
        return ""
    if name in PROVINCES or re.search(r"(?:省|自治区|特别行政区)$", name):
        return "province"
    if re.search(r"(?:地区|盟|自治州|专区|专署)$", name):
        return "prefecture"
    if re.search(r"(?:县|区|旗|自治县|自治旗)$", name):
        return "county"
    if re.search(r"市$", name):
        # A bare 市 can be prefecture-level or county-level; without a snapshot
        # hit this is not safe, so leave it unresolved rather than guess.
        return ""
    return ""


def classify_type(text: str, fallback: str = "") -> str:
    t = clean_text(text)
    f = clean_text(fallback)
    if "更名" in t or "改称" in t or "改名" in t:
        return "更名"
    if "撤销" in t and ("设立" in t or "改设" in t or "升格" in t):
        return "撤销设立"
    if "撤销" in t and ("并入" in t or "合并" in t or "划归" in t):
        return "撤销合并"
    if "合并" in t or "并入" in t:
        return "合并"
    if "划归" in t or "划入" in t or "划出" in t or "转隶" in t or "隶属" in t:
        return "划转"
    if "升格" in t or "升级" in t:
        return "升格"
    if "设立" in t or "新设" in t or "恢复" in t:
        return "设立"
    if "撤销" in t:
        return "撤销"
    if f in ("撤销设立", "设立", "撤销", "更名", "划转", "合并", "撤销合并",
             "整建制隶属调整", "辖域调整", "迁驻"):
        return f
    return "调整"


def event_id(year: int, *parts: str) -> str:
    digest = hashlib.sha1("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:10]
    return f"early-{year}-{digest}"


def public_text(value) -> str:
    """Remove internal working references from public display/source text."""
    text = clean_text(value)
    text = re.sub(r"[（(][^）)]*(?:提案|议案|W\d+|worklog|review)[^）)]*[）)]", "", text)
    text = re.sub(r"见\s*W\d+[^；;。]*[；;。]?", "", text)
    text = re.sub(r"\bW\d+\b", "", text)
    text = DRIVE_PATH_RE.sub("", text)
    text = PRIVATE_PATH_RE.sub("", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip("；; ,，")


def safe_source(value: str) -> str:
    text = public_text(value)
    text = re.sub(r"\s*[；;]\s*(?=[；;])", "；", text)
    return text.strip("；; ")


def add_caveat(source: str, caveat: str) -> str:
    source = safe_source(source)
    if not caveat:
        return source
    if caveat in source:
        return source
    return (source + "；" + caveat).strip("；") if source else caveat


# ---------------------------------------------------------------------------
# annual snapshot index (read-only GPKG query)
# ---------------------------------------------------------------------------

class SnapshotIndex:
    """Lazy code/name lookup for annual R1 GeoPackages."""

    def __init__(self, gpkg_dir: Path):
        self.gpkg_dir = Path(gpkg_dir)
        self._cache: dict[int, tuple[dict, dict]] = {}

    def _load_year(self, year: int) -> tuple[dict, dict]:
        if year in self._cache:
            return self._cache[year]
        path = self.gpkg_dir / f"T{year}.gpkg"
        by_code: dict[str, tuple[str, str, str, str]] = {}
        by_name: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
        if path.is_file():
            con = sqlite3.connect("file:" + path.as_posix() + "?mode=ro", uri=True)
            try:
                for level in LEVELS:
                    table = f"T{year}_{level}"
                    try:
                        columns = [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]
                    except sqlite3.Error:
                        continue
                    if not columns:
                        continue
                    code_col = next((c for c in (
                        "区划码", "省级码" if level == "province" else "",
                        "地级码" if level == "prefecture" else "",
                        "县级码" if level == "county" else "", "code",
                    ) if c and c in columns), "")
                    name_col = next((c for c in (
                        "地名", "省" if level == "province" else "",
                        "地级" if level == "prefecture" else "",
                        "县级" if level == "county" else "", "常用名",
                    ) if c and c in columns), "")
                    prov_col = "省级" if "省级" in columns else (
                        "省" if "省" in columns else ""
                    )
                    if not code_col or not name_col:
                        continue
                    sql = (f'SELECT "{code_col}", "{name_col}"'
                           + (f', "{prov_col}"' if prov_col else "")
                           + f' FROM "{table}"')
                    for row in con.execute(sql):
                        code = clean_text(row[0])
                        name = clean_text(row[1])
                        province = clean_text(row[2]) if len(row) > 2 else ""
                        if not re.fullmatch(r"\d{6}", code) or not name:
                            continue
                        if code not in by_code:
                            by_code[code] = (level, code, name, province)
                        if name not in by_name:
                            by_name[name] = []
                        entry = (level, code, name, province)
                        if entry not in by_name[name]:
                            by_name[name].append(entry)
            finally:
                con.close()
        result = (dict(by_code), dict(by_name))
        self._cache[year] = result
        return result

    def by_code(self, year: int, code: str):
        if not re.fullmatch(r"\d{6}", clean_text(code)):
            return None
        return self._load_year(year)[0].get(clean_text(code))

    def prefecture_prefix(self, year: int, text: str, province: str = "") -> str:
        """Return the 4-digit code prefix of a prefecture named in `text`."""
        text = clean_text(text)
        if not text:
            return ""
        by_name = self._load_year(year)[1]
        matches = []
        for name, entries in by_name.items():
            if len(name) < 2 or name not in text:
                continue
            for level, code, entry_name, prov in entries:
                if level == "prefecture" and (not province or prov == province):
                    matches.append((len(name), code[:4]))
                    break
        if not matches:
            return ""
        matches.sort(reverse=True)
        return matches[0][1]

    def by_name(self, year: int, name: str):
        name = clean_text(name)
        if not name:
            return []
        candidates = [name]
        # Historical prose often carries a parent prefix ("文登专区威海县") or
        # omits the modern suffix ("北京" vs "北京市").  Try only explicit,
        # conservative variants; never fuzzy-match unrelated names.
        match = re.search(r"(?:专区|地区|省|市)([^省市县区旗盟]{1,12}(?:县|市|区|旗))$", name)
        if match:
            candidates.append(match.group(1))
        if not re.search(r"(?:省|市|县|区|旗|盟|州)$", name):
            for suffix in ("市", "县", "区", "旗", "地区", "盟", "自治州", "省", "自治区"):
                candidates.append(name + suffix)
        for candidate in dict.fromkeys(candidates):
            entries = self._load_year(year)[1].get(candidate, [])
            if entries:
                return list(entries)
        # tolerate source tables that omit the final 县/市/区/旗
        short = strip_unit_suffix_for_match(name)
        if short and short != name:
            out = []
            for candidate, values in self._load_year(year)[1].items():
                if strip_unit_suffix_for_match(candidate) == short:
                    out.extend(values)
            return out
        return []


# ---------------------------------------------------------------------------
# annual Markdown tables (1980-1989)
# ---------------------------------------------------------------------------

class MapEntry:
    __slots__ = ("name", "code", "op", "side")

    def __init__(self, name: str, code: str, op: str, side: str):
        self.name, self.code, self.op, self.side = name, code, op, side


class MapPair:
    __slots__ = ("old", "new", "old_code", "new_code")

    def __init__(self, old: str, new: str, old_code: str, new_code: str):
        self.old, self.new, self.old_code, self.new_code = old, new, old_code, new_code


def _table_cells(line: str) -> list[str]:
    s = line.strip()
    if not (s.startswith("|") and s.endswith("|")):
        return []
    return [clean_text(c) for c in s[1:-1].split("|")]


def _parse_old_side(cell: str) -> list[MapEntry]:
    out: list[MapEntry] = []
    for chunk in re.split(r"[；;]", cell):
        chunk = clean_text(chunk)
        match = re.search(r"(\d{6})", chunk)
        if not match:
            continue
        left = clean_text(chunk[:match.start()])
        right = clean_text(chunk[match.end():])
        for op in MAP_OPS:
            if left.startswith(op + " "):
                left = left[len(op):].strip()
        if left and left not in GENERIC_NAMES:
            out.append(MapEntry(left, match.group(1), right, "old"))
    return out


def _parse_new_side(cell: str) -> list[MapEntry]:
    out: list[MapEntry] = []
    for chunk in re.split(r"[；;]", cell):
        chunk = clean_text(chunk)
        match = re.search(r"(\d{6})", chunk)
        if not match:
            continue
        left = clean_text(chunk[:match.start()])
        right = clean_text(chunk[match.end():])
        op = right
        for token in MAP_OPS:
            if left.startswith(token + " "):
                op = token
                left = left[len(token):].strip()
                break
        if left and left not in GENERIC_NAMES:
            out.append(MapEntry(left, match.group(1), op, "new"))
    return out


def parse_annual_markdown(path: Path, event_year: int) -> list[dict]:
    text = path.read_text(encoding="utf-8-sig")
    section = ""
    mode = ""
    rows: list[tuple[str, list[str]]] = []
    map_rows: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("### "):
            section = re.sub(r"[（(].*?[）)]", "", stripped[4:]).strip()
            mode = ""
            continue
        if stripped.startswith("| 原行政单位"):
            mode = "main"
            continue
        if "**原行政区划名称和代码**" in stripped:
            mode = "map"
            continue
        if not stripped.startswith("|"):
            mode = ""
            continue
        cells = _table_cells(stripped)
        if not cells or all(set(c) <= set(":- ") for c in cells):
            continue
        if mode == "main" and len(cells) >= 7:
            rows.append((section, cells))
        elif mode == "map" and len(cells) == 2:
            map_rows.append((section, cells))

    pairs_by_section: dict[str, list[MapPair]] = defaultdict(list)
    maps_by_section: dict[str, tuple[dict, dict]] = defaultdict(lambda: ({}, {}))
    for section, cells in map_rows:
        old_entries = _parse_old_side(cells[0])
        new_entries = _parse_new_side(cells[1])
        old_index, new_index = maps_by_section[section]
        for entry in old_entries:
            old_index.setdefault(entry.name, []).append(entry)
        for entry in new_entries:
            new_index.setdefault(entry.name, []).append(entry)
        if not old_entries or not new_entries:
            continue
        for old in old_entries:
            for new in new_entries:
                pairs_by_section[section].append(
                    MapPair(old.name, new.name, old.code, new.code)
                )

    events: list[dict] = []
    for section, cells in rows:
        # Right-align the stable tail: operator, document, new, change, date.
        operator = cells[-1]
        document = cells[-2]
        new_cell = cells[-3]
        change = cells[-4]
        date = cells[-5]
        old_cell = cells[0]
        change = clean_text(change)
        if not change or any(hint in change for hint in NON_EVENT_HINTS):
            continue
        if "代码联动调整" in change or "GB/T 2260" in document:
            continue
        old_units = split_units(old_cell)
        new_units = split_units(new_cell)
        all_pairs = pairs_by_section.get(section, [])
        old_cell_clean = clean_text(old_cell)
        new_cell_clean = clean_text(new_cell)

        def context_match(pair: MapPair) -> bool:
            old_short = strip_unit_suffix_for_match(pair.old)
            new_short = strip_unit_suffix_for_match(pair.new)
            old_ok = (
                pair.old in old_units
                or (len(old_short) >= 2 and old_short in old_cell_clean)
                or (len(pair.old) >= 2 and pair.old in change)
            )
            new_ok = (
                pair.new in new_units
                or (len(new_short) >= 2 and new_short in new_cell_clean)
                or (len(pair.new) >= 2 and pair.new in change)
                or (len(new_short) >= 2 and new_short in change)
            )
            return old_ok and new_ok

        candidates: list[MapPair] = [p for p in all_pairs if context_match(p)]
        # Parent-transfer rows often list parents in the two outer cells while
        # the code table lists the actual transferred county.
        if not candidates and re.search(r"(?:划归|划入|划出|转隶|隶属)", change):
            candidates = [
                p for p in all_pairs
                if p.old == p.new and p.old_code != p.new_code
                and (p.old in change or strip_unit_suffix_for_match(p.old) in change)
            ][:8]
        # A short explicit sentence is safer than combining unrelated rows in
        # the same province's code table (the tables contain occasional legacy
        # cross-row noise).
        if not candidates:
            before, after = parse_pair_from_text(change)
            if before or after:
                candidates = [MapPair(before, after, "", "")]
        if not candidates:
            before = old_units[0] if old_units else ""
            after = new_units[0] if new_units else ""
            if before or after:
                candidates = [MapPair(before, after, "", "")]
        if not candidates:
            continue

        seen_pairs = set()
        for pair in candidates:
            before, after = pair.old, pair.new
            if before in GENERIC_NAMES:
                before = ""
            if after in GENERIC_NAMES:
                after = ""
            if not before and not after:
                continue
            if before == after and pair.old_code == pair.new_code:
                continue
            key = (before, after, pair.old_code, pair.new_code)
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            change_type = classify_type(change, operator)
            title = change
            if len(title) > 220:
                title = title[:217] + "…"
            source = document or f"{event_year}年沿革表"
            if "批复" in source and ("当年批复" in source or source in ("国务院/民政部批复", "国务院批复")):
                source = add_caveat(source, "文号及具体日期待核")
            events.append({
                "event_year": event_year,
                "snapshot_hint": event_year + 1,
                "title": title,
                "type": change_type,
                "province": section,
                "beforeName": before,
                "beforeCode": pair.old_code,
                "afterName": after,
                "afterCode": pair.new_code,
                "source": source,
                "raw_key": f"md:{event_year}:{section}:{change}:{before}:{after}",
            })
    return events


# ---------------------------------------------------------------------------
# structured event JSON in 1990-1999 annual GeoPackages
# ---------------------------------------------------------------------------

def _json_events(row_type: str, payload) -> list[dict]:
    if isinstance(payload, list):
        return [p for p in payload if isinstance(p, dict)]
    if isinstance(payload, dict):
        return [payload]
    return []


def _first(value, keys):
    if isinstance(value, dict):
        for key in keys:
            if value.get(key):
                return value[key]
    return None


def _as_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _event_year_from_payload(payload: dict, row_year: int) -> int:
    for key in ("calendar_year", "event_year"):
        value = payload.get(key)
        if isinstance(value, int) and 1900 < value < 2100:
            return value
    date = payload.get("approval_date") or payload.get("implementation_date")
    match = re.search(r"(19\d{2}|20\d{2})", str(date or ""))
    if match:
        return int(match.group(1))
    return row_year - 1 if row_year > 1980 else row_year


def _snapshot_year_from_payload(payload: dict, event_year: int) -> int:
    for key in ("snapshot_after", "snapshot_observed", "snapshot_as_of"):
        value = payload.get(key)
        if isinstance(value, int) and value > 1900:
            return value
        match = re.search(r"(19\d{2}|20\d{2})", str(value or ""))
        if match:
            return int(match.group(1))
    return event_year + 1


def _party(party, level_hint: str) -> dict:
    if not isinstance(party, dict):
        return {}
    return {
        "name": clean_text(party.get("name")),
        "code": clean_text(party.get("code")),
        "level": normalise_level(party.get("level")) or normalise_level(level_hint),
        "province": clean_text(party.get("province")),
        "parent": clean_text(party.get("parent") or party.get("parent_name")),
    }


def parse_gpkg_events(path: Path, row_year: int) -> list[dict]:
    con = sqlite3.connect("file:" + path.as_posix() + "?mode=ro", uri=True)
    events: list[dict] = []
    try:
        for level in LEVELS:
            table = f"T{row_year}_{level}"
            try:
                columns = [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]
            except sqlite3.Error:
                continue
            if "沿革事件JSON" not in columns:
                continue
            name_col = "地名" if "地名" in columns else (
                "省" if "省" in columns else "常用名" if "常用名" in columns else ""
            )
            code_col = "区划码" if "区划码" in columns else (
                "省级码" if level == "province" else
                "地级码" if level == "prefecture" else
                "县级码" if level == "county" else "code"
            )
            prov_col = "省级" if "省级" in columns else ("省" if "省" in columns else "")
            type_col = "沿革事件类型" if "沿革事件类型" in columns else ""
            desc_col = "沿革摘要" if "沿革摘要" in columns else ""
            if not name_col or not code_col:
                continue
            select = [f'"{code_col}"', f'"{name_col}"']
            select.append(f'"{prov_col}"' if prov_col else "''")
            select.append(f'"{type_col}"' if type_col else "''")
            select.append(f'"{desc_col}"' if desc_col else "''")
            select.append('"沿革事件JSON"')
            for row in con.execute(f'SELECT {", ".join(select)} FROM "{table}" '
                                   f'WHERE trim(coalesce("沿革事件JSON",\'\')) NOT IN (\'\',\'[]\')'):
                code, name, province, row_type, description, raw = row
                try:
                    payload = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                for item in _json_events(row_type, payload):
                    event_year = _event_year_from_payload(item, row_year)
                    snapshot_year = _snapshot_year_from_payload(item, event_year)
                    relation = clean_text(item.get("snapshot_relation"))
                    if relation in ("future_successor_lineage", "post_snapshot_no_change"):
                        continue
                    event_type = clean_text(item.get("event_type") or row_type)
                    if event_type in ("当前已核事件未命中", "辅助承载非正式实体",
                                      "后续建置沿革", "属性复原", "空间融合还原",
                                      "空间分割还原", "归属" , "建制承接"):
                        event_type = classify_type(
                            clean_text(item.get("source_line") or "") + " " + clean_text(description)
                        )
                    preds = _as_list(item.get("predecessor") or item.get("predecessors"))
                    succs = _as_list(item.get("successor") or item.get("successors"))
                    target = item.get("target")
                    if isinstance(target, dict):
                        succs = [target] + [s for s in succs if s is not target]
                    summary = clean_text(description)
                    if not preds and not succs:
                        pair_before, pair_after = parse_pair_from_text(
                            clean_text(item.get("source_line") or "") or summary
                        )
                        knob = {"level": level, "name": clean_text(name),
                                "code": clean_text(code), "province": clean_text(province)}
                        if relation.startswith("post_snapshot"):
                            preds = [knob]
                            if pair_after:
                                succs = [{"name": pair_after, "level": level,
                                          "province": province}]
                            elif "撤地设市" in (summary + event_type):
                                after_guess = clean_text(name).replace("地区", "市")
                                if after_guess != clean_text(name):
                                    succs = [{"name": after_guess, "level": level,
                                              "province": province}]
                        elif relation.startswith("research_state"):
                            succs = [knob]
                            if pair_before:
                                preds = [{"name": pair_before, "level": level,
                                          "province": province}]
                        elif relation.startswith("observed"):
                            preds = [knob]
                            if pair_after:
                                succs = [{"name": pair_after, "level": level,
                                          "province": province}]
                        else:
                            continue
                        if relation.startswith("post_snapshot") and snapshot_year <= event_year:
                            snapshot_year = event_year + 1
                    source_line = clean_text(item.get("source_line") or "")
                    title = source_line or clean_text(description) or clean_text(item.get("approval_doc")) or event_type
                    if len(title) > 220:
                        title = title[:217] + "…"
                    document = clean_text(item.get("approval_doc") or "")
                    approval_date = clean_text(item.get("approval_date") or "")
                    clause = clean_text(item.get("clause_id") or "")
                    source = document or "国务院/民政部批复"
                    if approval_date:
                        source = add_caveat(source, approval_date)
                    elif not document:
                        source = add_caveat(source, "文号及具体日期待核")
                    if clause:
                        source = add_caveat(source, f"条款 {clause}")
                    base = {
                        "event_year": event_year,
                        "snapshot_hint": snapshot_year,
                        "title": title,
                        "type": event_type or classify_type(title),
                        "province": clean_text(province),
                        "source": source,
                    }
                    preds = [_party(p, level) for p in preds if isinstance(p, dict)]
                    succs = [_party(s, level) for s in succs if isinstance(s, dict)]
                    if not preds:
                        preds = [{}]
                    if not succs:
                        succs = [{}]
                    for pred in preds[:1]:
                        for succ in succs[:1]:
                            before = pred.get("name", "")
                            after = succ.get("name", "")
                            if not before and not after:
                                continue
                            events.append({
                                **base,
                                "beforeName": before,
                                "beforeCode": pred.get("code", ""),
                                "afterName": after,
                                "afterCode": succ.get("code", ""),
                                "level_hint": succ.get("level") or pred.get("level") or level,
                                "province_hint": succ.get("province") or pred.get("province") or clean_text(province),
                                "raw_key": (f"gpkg:{row_year}:{clause}:"
                                            f"{item.get('edge_id','')}:{before}:{after}:"
                                            f"{event_type}:{approval_date}"),
                            })
    finally:
        con.close()
    return events


# ---------------------------------------------------------------------------
# curated R1 event annex (1949-1979 strongly, also used 1980-1999 if needed)
# ---------------------------------------------------------------------------

def sanitise_unit_name(value: str) -> str:
    """Keep only a unit-name-like public value; drop document/date prose."""
    text = clean_text(value)
    if not text:
        return ""
    text = re.sub(r"^.*?批准", "", text)
    text = re.sub(r"^(?:县级|地级|省级|撤销|撤消|设立|改设|恢复|将|原|旧|前期|实际前态|当时)", "", text)
    text = re.split(r"[；;，,。]", text)[0]
    text = re.sub(r"(?:由|从|改设|改为|并入|划归|管辖|并)$", "", text)
    text = re.sub(r"(?:由|从).*$", "", text)
    text = re.sub(r"(?:东部|西部|南部|北部|中部|部分|全境|全域)$", "", text)
    text = re.sub(r"(?:获批|获批准|批准|获准)$", "", text)
    text = text.strip()
    if not text or not re.search(r"[\u4e00-\u9fa5]", text):
        return ""
    if len(text) > 26 or re.search(r"(?:国函|民行批|相对|快照|研究|实施日)", text):
        # Try a final conservative extraction of a single trailing unit.
        match = re.search(r"([\u4e00-\u9fa5]{1,12}(?:省|自治区|市|地区|盟|自治州|县|区|旗))$", text)
        return clean_text(match.group(1)) if match else ""
    return text


def parse_pair_from_text(text: str) -> tuple[str, str]:
    text = clean_text(text)
    if not text:
        return "", ""
    match = re.search(
        r"批准(.{1,18}?)(?:改设|撤销|撤消|设立|恢复|并入|更名为|改称)"
        r"(.{1,22}?)(?:[，,；;。]|并|相对|快照|实施日|$)",
        text,
    )
    if match:
        return clean_text(match.group(1)), clean_text(match.group(2))
    match = re.search(r"(.{2,20}?)(?:撤销|撤)[、，]\s*(.{2,20}?)(?:设立|改设)", text)
    if match:
        return clean_text(match.group(1)), clean_text(match.group(2))
    match = re.search(r"(.{2,20}?)(?:批准)?整并(.{1,14}?)(?:[；;，,。]|$)", text)
    if match:
        return clean_text(match.group(1)), clean_text(match.group(2))
    match = re.search(r"(?:^|[；;，,。])\s*复(.{1,14}?)(?:入|归)(.{1,14}?)(?:[；;，,。]|$)", text)
    if match:
        return clean_text(match.group(1)), clean_text(match.group(2))
    match = re.search(r"(.{2,8}?)(?:市)?接(.{1,14}?(?:县|市|区|旗))", text)
    if match:
        dest = clean_text(match.group(1))
        if dest in ("北京", "天津", "上海", "重庆"):
            dest += "市"
        return clean_text(match.group(2)), dest
    match = re.search(r"(.{1,16}?)(?:全境|全域)?(?<!划)归(?!属)(.{1,16}?)(?:[；;，,。]|$)", text)
    if match:
        return clean_text(match.group(1)), clean_text(match.group(2))
    match = re.search(r"(.{1,16}?)(?:部分区域|首批.*?)?由(.{1,16}?)(?:管理|管辖)", text)
    if match:
        return clean_text(match.group(1)), clean_text(match.group(2))
    match = re.search(r"撤(?:销|掉)?(.{1,14}?)(?:[；;，,。]|$)", text)
    if match and not re.search(r"撤销|撤消", text[:match.start() + 2]):
        return clean_text(match.group(1)), ""
    match = re.search(r"(.{1,14}?(?:省|市|县|区|旗))(?:恢复|复置|恢复运行|恢复直辖)", text)
    if match:
        return clean_text(match.group(1)), clean_text(match.group(1))
    if "→" in text:
        left, right = text.split("→", 1)
        left = re.split(r"[；;，,。]", left)[0]
        right = re.split(r"[；;，,。]", right)[0]
        left = re.sub(r"^(?:旧|原|前期|当时|同一)", "", left).strip()
        right = re.sub(r"^(?:新|后|正式|同一)", "", right).strip()
        if left and right:
            return left, right
    patterns = (
        (r"撤销(.+?)[，,；;]?\s*(?:设立|改设|恢复)(.+?)(?:[，,；;。]|$)", True),
        (r"(.+?)(?:更名|改称|改名)为(.+?)(?:[，,；;。]|$)", False),
        (r"撤销(.+?)[，,；;]?\s*(?:将|其).*?并入(.+?)(?:[，,；;。]|$)", True),
        (r"将?(.+?)(?:划归|划入|转隶)(.+?)(?:[，,；;。]|$)", False),
    )
    for pattern, reverse in patterns:
        match = re.search(pattern, text)
        if match:
            first, second = clean_text(match.group(1)), clean_text(match.group(2))
            if reverse:
                return first, second
            return first, second
    return "", ""


def parse_master_early(path: Path | None, start_year: int, end_year: int) -> list[dict]:
    """Strict fallback for pre-1980 years where annual series do not exist.

    Only rows with an explicit source statement and concrete before/after (or
    target) names are candidates; every candidate must still pass snapshot
    verification before it can be published.
    """
    if not path or not Path(path).is_file():
        return []
    events: list[dict] = []
    with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            try:
                event_year = int(row.get("year") or 0)
            except ValueError:
                continue
            if not (start_year <= event_year <= min(1979, end_year)):
                continue
            event_type = clean_text(row.get("event_type"))
            if event_type in ("代码调整", "其他", "其他调整"):
                continue
            source = clean_text(row.get("doc_ref"))
            if not source:
                continue
            description = clean_text(row.get("description"))
            if not description:
                continue
            before = clean_text(row.get("before_unit"))
            after = clean_text(row.get("after_unit"))
            target = clean_text(row.get("target_name"))
            if not before and not after and target:
                if event_type in ("设立", "更名", "迁驻"):
                    after = target
                elif event_type in ("撤销", "撤销合并", "合并"):
                    before = target
            if not before and not after:
                continue
            if before and after and before == after:
                continue
            events.append({
                "event_year": event_year,
                "snapshot_hint": event_year + 1,
                "title": description,
                "type": event_type or classify_type(description),
                "province": "",
                "beforeName": before,
                "beforeCode": "",
                "afterName": after,
                "afterCode": "",
                "source": source,
                "raw_key": f"master:{row.get('event_id','')}",
            })
    return events


def parse_r1_events(db_path: Path, start_year: int, end_year: int) -> list[dict]:
    if not db_path.is_file():
        return []
    con = sqlite3.connect("file:" + db_path.as_posix() + "?mode=ro", uri=True)
    events: list[dict] = []
    try:
        rows = con.execute(
            """SELECT event_id, event_year, title_display, object_text,
                      approval_raw, impl_raw, approval_date, impl_date,
                      source_urls_json, pending_text
               FROM r1_event
               WHERE event_year BETWEEN ? AND ?
               ORDER BY event_year, event_id""",
            (start_year, end_year),
        ).fetchall()
    finally:
        con.close()
    for (event_id_value, event_year, title, obj, approval_raw, impl_raw,
         approval_date, impl_date, urls_raw, pending) in rows:
        title = clean_text(title)
        obj = clean_text(obj)
        combined = title + "；" + obj
        if any(hint in combined for hint in NON_EVENT_HINTS):
            continue
        if not title:
            continue
        tb, ta = parse_pair_from_text(title)
        ob, oa = parse_pair_from_text(obj)
        if tb and ta:
            before, after = tb, ta
        else:
            before, after = ob, oa
        try:
            urls = json.loads(urls_raw or "[]")
        except (TypeError, ValueError):
            urls = []
        urls = [str(u) for u in urls if str(u).startswith(("http://", "https://"))]
        source = "R1事件补编"
        if urls:
            source = add_caveat(source, urls[0])
        if not before and not after:
            source = add_caveat(source, "前后名称未载明")
        events.append({
            "event_year": int(event_year),
            "snapshot_hint": int(event_year) + 1,
            "title": title,
            "type": classify_type(combined),
            "province": "",
            "beforeName": before,
            "beforeCode": "",
            "afterName": after,
            "afterCode": "",
            "source": source,
            "raw_key": f"r1:{event_id_value}",
            "r1_event_id": event_id_value,
            "allow_unverified": True,
        })
        # 原条文中的简称、机关和局部划转须与地图上的行政单位区分。
        event = events[-1]
        if event_id_value == 'Y1949-E002' and title == '北平改称北京':
            event.update(beforeName='北平市', afterName='北京市', type='更名',
                         source=add_caveat(source, '1949年地图已用北京市，仅关联更名后的对象'))
        elif event_id_value == 'Y1958-E001' and '公主岭专署' in obj and '四平' in obj:
            event.update(beforeName='公主岭专区', afterName='四平专区', province='吉林省',
                         source=add_caveat(source, '图示专署对应的专区，辖县范围须另核'))
        elif event_id_value == 'Y1961-E001' and '嵊泗列岛→上海' in obj:
            event.update(beforeName='', afterName='上海市', type='划转',
                         source=add_caveat(source, '仅显示接收方上海市全域，非列岛划转范围'))
        elif event_id_value == 'Y1964-E001' and '洋山七队另回嵊泗' in obj:
            event.update(beforeName='', afterName='嵊泗县', province='浙江省', type='划转',
                         title='洋山七队划回嵊泗县', source=add_caveat(source, '仅显示接收县全域，非划转范围'))
        elif event_id_value == 'Y1970-E001' and '尤溪、沙县、将乐、泰宁、建宁五县由南平专区划入三明' in obj:
            events.pop()
            for county in ('尤溪县', '沙县', '将乐县', '泰宁县', '建宁县'):
                events.append(dict(event, beforeName=county, afterName=county, province='福建省',
                                   type='整建制隶属调整', title=f'{county}由南平专区划入三明专区',
                                   raw_key=f'r1:{event_id_value}:{county}'))
    return events


# ---------------------------------------------------------------------------
# validation and materialisation
# ---------------------------------------------------------------------------

PROVINCE_PREFIX = {
    "北京市": "11", "天津市": "12", "河北省": "13", "山西省": "14",
    "内蒙古自治区": "15", "辽宁省": "21", "吉林省": "22", "黑龙江省": "23",
    "上海市": "31", "江苏省": "32", "浙江省": "33", "安徽省": "34",
    "福建省": "35", "江西省": "36", "山东省": "37", "河南省": "41",
    "湖北省": "42", "湖南省": "43", "广东省": "44", "广西壮族自治区": "45",
    "海南省": "46", "重庆市": "50", "四川省": "51", "贵州省": "52",
    "云南省": "53", "西藏自治区": "54", "陕西省": "61", "甘肃省": "62",
    "青海省": "63", "宁夏回族自治区": "64", "新疆维吾尔自治区": "65",
    "台湾省": "71", "香港特别行政区": "81", "澳门特别行政区": "82",
}


def _best_lookup(index: SnapshotIndex, year: int, name: str, code: str,
                 province: str = "", parent_prefix: str = ""):
    code = clean_text(code)
    name = clean_text(name)
    desired_prefix = PROVINCE_PREFIX.get(clean_text(province), "")

    def allowed(entry) -> bool:
        if not desired_prefix:
            return True
        entry_province, entry_code = entry[3], entry[1]
        if entry_province and entry_province != province:
            return False
        # Province-level tables may have an empty province field; the code
        # prefix still lets us reject a same-name unit in another province.
        if not entry_province and entry[0] != "province":
            return True
        return entry_code[:2] == desired_prefix

    hit = index.by_code(year, code)
    if hit and allowed(hit):
        if (not parent_prefix or hit[0] == "province"
                or hit[1][:4] == parent_prefix[:4]):
            return hit
    entries = index.by_name(year, name)
    if not entries:
        return None
    if province:
        entries = [entry for entry in entries if allowed(entry)]
        # A same-province province-level entry (e.g. 安徽省) can have no
        # 省级 column; compare it directly with the requested province name.
        if not entries:
            for entry in index.by_name(year, name):
                if entry[0] == "province" and entry[2] == province:
                    entries.append(entry)
    if not entries:
        return None
    if parent_prefix:
        scoped = [
            entry for entry in entries
            if entry[0] != "province" and entry[1][:4] == parent_prefix[:4]
        ]
        if scoped:
            entries = scoped
        else:
            # A named parent city exists in the story but none of the
            # same-name hits belongs to it: do not guess another prefecture.
            return None
    if code:
        for entry in entries:
            if entry[1] == code:
                return entry
    if len(entries) == 1:
        return entries[0]
    # Repeated names inside the same province are still ambiguous; leave the
    # code unlinked instead of borrowing the first matching district.
    return None


def validate_and_materialise(raw_events: list[dict], index: SnapshotIndex) -> tuple[list[dict], dict]:
    stats = defaultdict(int)
    merged: dict[tuple, dict] = {}
    for raw in raw_events:
        event_year = int(raw["event_year"])
        snapshot_year = int(raw.get("snapshot_hint") or event_year + 1)
        # 将乐县、原阳县、旧县等名称中的首字不能按公文动词剥离。
        def unit_name(field, year):
            text = clean_text(raw.get(field, ''))
            return text if text and index.by_name(year, text) else sanitise_unit_name(text)

        before = unit_name('beforeName', max(1949, snapshot_year - 1))
        after = unit_name('afterName', snapshot_year)
        before_code = clean_text(raw.get("beforeCode", ""))
        after_code = clean_text(raw.get("afterCode", ""))
        province = clean_text(raw.get("province", ""))
        level = normalise_level(raw.get("level_hint", ""))
        allow_unverified = bool(raw.get("allow_unverified"))
        if not before and not after:
            stats["dropped_no_names"] += 1
            continue

        transferish = (
            any(token in raw.get("type", "") for token in ("划转", "迁驻"))
            or any(token in raw.get("title", "") for token in
                   ("划归", "划入", "划出", "转隶", "迁驻"))
        )
        lookup_province = province
        parent_prefix = ""
        if province:
            parent_prefix = index.prefecture_prefix(snapshot_year, raw.get("title", ""), province)
            if not parent_prefix:
                parent_prefix = index.prefecture_prefix(event_year, raw.get("title", ""), province)
        after_hit = None
        before_hit = None
        if after:
            after_hit = _best_lookup(index, snapshot_year, after, after_code,
                                      lookup_province, parent_prefix)
            if not after_hit:
                # Try the exact same year only for sources whose snapshot hint
                # might already include the event; this is not used to move the
                # event earlier, only to recover a code for the recorded snapshot.
                after_hit = _best_lookup(index, event_year, after, after_code,
                                          lookup_province, parent_prefix)
            if not after_hit and transferish and after not in COMMON_AMBIGUOUS:
                after_hit = _best_lookup(index, snapshot_year, after, after_code)
        if before:
            before_hit = _best_lookup(index, event_year, before, before_code,
                                       lookup_province, parent_prefix)
            if not before_hit:
                before_hit = _best_lookup(index, max(event_year - 1, 1949), before,
                                          before_code, lookup_province, parent_prefix)
            if not before_hit and transferish and before not in COMMON_AMBIGUOUS:
                before_hit = _best_lookup(index, event_year, before, before_code)

        # A same-province name can still collide with a city/district name in a
        # distant province.  Reject an after-code from another province unless
        # the documented event is explicitly a transfer/merge across provinces.
        desired_prefix = PROVINCE_PREFIX.get(province, "")
        if (after_hit and desired_prefix and after_hit[1][:2] != desired_prefix
                and not transferish):
            stats["dropped_cross_province_pair"] += 1
            after_hit = None

        ambiguous_cleared = False
        if before and not before_hit and before in COMMON_AMBIGUOUS:
            before = ""
            before_code = ""
            ambiguous_cleared = True
        if after and not after_hit and after in COMMON_AMBIGUOUS and not allow_unverified:
            after = ""
            after_code = ""
            ambiguous_cleared = True
        if not before and not after:
            stats["dropped_no_names"] += 1
            continue

        if after and not after_hit and not allow_unverified:
            stats["dropped_after_unverified"] += 1
            continue
        if not after and not before_hit and not allow_unverified:
            stats["dropped_before_unverified"] += 1
            continue

        if after_hit:
            after_code = after_hit[1]
            level = after_hit[0] or level
            if not province:
                province = after_hit[3]
        elif after and not after_hit:
            # If the source supplied a code but the annual snapshot does not
            # confirm it, do not publish the unverified code.
            after_code = ""
        if before_hit:
            before_code = before_hit[1]
            level = level or before_hit[0]
            if not province:
                province = before_hit[3]
        elif before and not before_hit:
            before_code = ""
        level = normalise_level(level) or infer_level(after or before)
        if not level and allow_unverified:
            level = infer_level(raw.get("title", ""))
        if not level:
            stats["dropped_no_level"] += 1
            continue

        if province not in PROVINCES:
            # A snapshot province hit is authoritative; if it is not available,
            # the event stays national/unknown rather than borrowing a province.
            if province and province not in PROVINCES:
                stats["province_unresolved"] += 1
                province = ""
        # Hong Kong/Macau "地区" rows are repeated geographic carriers across
        # county/prefecture/province tables.  Only the province-level handover
        # event is a historical event; lower-level carriers are not duplicates.
        if any(region in (before + after) for region in ("澳门地区", "香港地区")):
            if level != "province" or "设立特别行政区" not in (raw.get("type", "") + raw.get("title", "")):
                stats["dropped_carrier_duplicate"] += 1
                continue
            if "澳门" in (before + after) and "275" not in raw.get("source", ""):
                stats["dropped_carrier_duplicate"] += 1
                continue

        if not province:
            if after_hit and after_hit[3] in PROVINCES:
                province = after_hit[3]
            elif before_hit and before_hit[3] in PROVINCES:
                province = before_hit[3]
        if not province:
            province = "全国" if level == "province" and not before_hit and not after_hit else ""

        if "澳门地区" in (before + after) and level == "province" and "设立特别行政区" in raw.get("title", ""):
            before = "澳门地区"
            after = "澳门特别行政区"
            after_code = "820000"
            if not province:
                province = "澳门特别行政区"

        name = after or before
        code = after_code if after else before_code
        source = safe_source(raw.get("source", "")) or "年度沿革表"
        caveats = []
        if not code:
            caveats.append("代码待核")
        if ambiguous_cleared:
            caveats.append("同名区县缺少有据上级，名称已留空待核")
        if not province:
            caveats.append("省份待核")
        if allow_unverified and after and not after_hit:
            caveats.append("年度快照未检出后继")
        if after and not before:
            caveats.append("前身名称待核")
        if not after and raw.get("type") != "撤销" and "撤销" not in raw.get("type", ""):
            caveats.append("后继名称待核")
        for caveat in caveats:
            source = add_caveat(source, caveat)

        key = (event_year, snapshot_year, province, level, before, before_code,
               after, after_code)
        candidate = {
            "year": snapshot_year,
            "title": public_text(raw.get("title", "")) or f"{before or after} 区划变更",
            "type": clean_text(raw.get("type", "")) or classify_type(raw.get("title", "")),
            "province": province,
            "name": name,
            "code": code,
            "level": level,
            "source": source,
            "beforeName": before,
            "beforeCode": before_code,
            "afterName": after,
            "afterCode": after_code,
            "_event_year": event_year,
            "_raw_key": raw.get("raw_key", ""),
        }
        previous = merged.get(key)
        if previous is None or len(candidate["title"]) > len(previous["title"]):
            merged[key] = candidate

    events = sorted(
        merged.values(),
        key=lambda e: (e["year"], e["_event_year"], e["province"], e["level"],
                       e["name"], e["beforeName"], e["afterName"], e["title"]),
    )
    result = []
    used_ids: set[str] = set()
    for event in events:
        eid = event_id(event["year"], event["province"], event["level"],
                       event["beforeName"], event["beforeCode"],
                       event["afterName"], event["afterCode"],
                       event["_raw_key"])
        if eid in used_ids:
            eid = event_id(event["year"], event["title"], event["_raw_key"])
        used_ids.add(eid)
        result.append({
            "id": eid,
            "year": event["year"],
            "title": event["title"],
            "type": event["type"],
            "province": event["province"],
            "name": event["name"],
            "code": event["code"],
            "level": event["level"],
            "source": event["source"],
            "beforeName": event["beforeName"],
            "beforeCode": event["beforeCode"],
            "afterName": event["afterName"],
            "afterCode": event["afterCode"],
        })
    stats["emitted"] = len(result)
    return result, dict(stats)


def read_master_audit(path: Path | None, start_year: int, end_year: int) -> dict:
    """Read the legacy master table for audit counts only.

    It is intentionally not a source of public events: many rows are shifted
    across provinces and thousands of rows are bulk code recodes rather than
    administrative changes.  The path is supplied explicitly by the caller.
    """
    if not path:
        return {"present": False, "note": "master path not supplied; audit skipped"}
    path = Path(path)
    if not path.is_file():
        return {"present": False, "note": "master path not found; audit skipped"}
    total = 0
    with_declared_source = 0
    concrete_pairs = 0
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                try:
                    year = int(row.get("year") or 0)
                except ValueError:
                    continue
                if not (start_year <= year <= end_year):
                    continue
                total += 1
                if clean_text(row.get("doc_ref")):
                    with_declared_source += 1
                if (clean_text(row.get("before_unit")) and clean_text(row.get("after_unit"))
                        and row.get("event_type") not in ("代码调整", "其他", "其他调整")):
                    concrete_pairs += 1
    except OSError:
        return {"present": False, "note": "master path unreadable; audit skipped"}
    return {
        "present": True,
        "rows_in_scope": total,
        "rows_with_declared_source": with_declared_source,
        "rows_with_concrete_before_after": concrete_pairs,
        "note": "legacy master is audit-only; not emitted without snapshot verification",
    }


def build(args) -> tuple[list[dict], dict]:
    r1_dir = Path(args.r1_dir).expanduser().resolve()
    gpkg_dir = Path(args.gpkg_dir).expanduser().resolve()
    master_path = Path(args.master).expanduser().resolve() if args.master else None
    annual_dir = r1_dir / "02_annual_change_docs_1949_1999"
    index = SnapshotIndex(gpkg_dir)
    raw_events: list[dict] = []
    stats = defaultdict(int)

    if args.start_year <= 1979:
        raw_events.extend(parse_r1_events(
            r1_dir / "data" / "ctamap.sqlite", args.start_year, min(1979, args.end_year)
        ))
        raw_events.extend(parse_master_early(master_path, args.start_year, args.end_year))
    for year in range(max(1980, args.start_year), min(1989, args.end_year) + 1):
        path = annual_dir / f"{year}年初省市县行政区划数据.md"
        if path.is_file():
            parsed = parse_annual_markdown(path, year)
            raw_events.extend(parsed)
            stats[f"md_{year}"] = len(parsed)
        else:
            stats[f"md_missing_{year}"] += 1
    for year in range(max(1990, args.start_year), min(1999, args.end_year) + 1):
        path = gpkg_dir / f"T{year}.gpkg"
        if path.is_file():
            parsed = parse_gpkg_events(path, year)
            raw_events.extend(parsed)
            stats[f"gpkg_{year}"] = len(parsed)
        else:
            stats[f"gpkg_missing_{year}"] += 1

    events, validation = validate_and_materialise(raw_events, index)
    audit = read_master_audit(master_path, args.start_year, args.end_year)
    report = {
        "scope": {"start_year": args.start_year, "end_year": args.end_year},
        "raw_candidates": len(raw_events),
        "validation": validation,
        "master_audit": audit,
        "year_counts": dict(sorted(
            (str(y), sum(1 for e in events if e["year"] == y))
            for y in sorted({e["year"] for e in events})
        )),
        "level_counts": dict(sorted(
            (level, sum(1 for e in events if e["level"] == level))
            for level in LEVELS
        )),
    }
    return events, report


def source_year_conflict(event: dict) -> bool:
    """Detect explicit source-years that contradict the snapshot/event year."""
    source = re.sub(r"https?://\S+", " ", event.get("source", ""))
    years = {int(y) for y in re.findall(r"(?:19[4-9]\d|20[0-2]\d)", source)}
    if not years or not event.get("year"):
        return False
    expected = int(event["year"]) - 1
    return any(abs(year - expected) > 1 for year in years)


def split_confirmed_and_pending(events: list[dict]) -> tuple[list[dict], list[dict]]:
    confirmed: list[dict] = []
    pending: list[dict] = []
    for event in events:
        if source_year_conflict(event):
            flagged = dict(event)
            if not flagged["title"].startswith("【待核】"):
                flagged["title"] = "【待核】" + flagged["title"]
            flagged["source"] = add_caveat(
                flagged["source"], "来源文号年份与事件年份不一致，待核"
            )
            pending.append(flagged)
        else:
            confirmed.append(event)
    return confirmed, pending


def write_json(path: Path, events: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        json.dumps(events, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp.replace(path)


def validate_public(events: list[dict]) -> None:
    for event in events:
        if tuple(event) != FIELDS:
            raise ValueError(f"event field whitelist mismatch: {event.get('id')}")
        if not re.fullmatch(r"early-\d{4}-[0-9a-f]{10}", event["id"]):
            raise ValueError(f"bad id: {event['id']}")
        if not (1949 <= event["year"] <= 2026):
            raise ValueError(f"bad snapshot year: {event['year']}")
        if event["level"] not in LEVELS:
            raise ValueError(f"bad level: {event['id']}: {event['level']}")
        for key in ("beforeCode", "afterCode", "code"):
            if event[key] and not re.fullmatch(r"\d{6}", event[key]):
                raise ValueError(f"bad code: {event['id']}: {key}={event[key]}")
        text = json.dumps(event, ensure_ascii=False)
        if DRIVE_PATH_RE.search(text) or PRIVATE_PATH_RE.search(text):
            raise ValueError(f"private/internal token leaked: {event['id']}")
    ids = [e["id"] for e in events]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate event ids")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-year", type=int, default=1949)
    parser.add_argument("--end-year", type=int, default=1999)
    parser.add_argument("--r1-dir", default=str(DEFAULT_R1_DIR))
    parser.add_argument("--gpkg-dir", default=str(DEFAULT_R1_GPKG_DIR))
    parser.add_argument("--master", default=str(DEFAULT_MASTER) if DEFAULT_MASTER else None)
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--report", action="store_true",
                        help="write a JSON audit report next to the output")
    args = parser.parse_args(argv)
    if not (1949 <= args.start_year <= args.end_year <= 1999):
        parser.error("this build script intentionally covers only 1949-1999")
    events, report = build(args)
    confirmed, pending = split_confirmed_and_pending(events)
    validate_public(confirmed)
    validate_public(pending)
    output = Path(args.output).expanduser().resolve()
    write_json(output, confirmed)
    pending_path = output.with_name(output.stem + ".pending.json")
    write_json(pending_path, pending)
    report["pending_conflicts"] = len(pending)
    report["year_counts"] = dict(sorted(
        (str(y), sum(1 for e in confirmed if e["year"] == y))
        for y in sorted({e["year"] for e in confirmed})
    ))
    report["level_counts"] = dict(sorted(
        (level, sum(1 for e in confirmed if e["level"] == level))
        for level in LEVELS
    ))
    if args.report:
        report_path = output.with_suffix(".report.json")
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    print(json.dumps({
        "output": str(output),
        "pending_output": str(pending_path),
        "events": len(confirmed),
        "pending_conflicts": len(pending),
        "year_range": [min((e["year"] for e in confirmed), default=None),
                       max((e["year"] for e in confirmed), default=None)],
        "raw_candidates": report["raw_candidates"],
        "validation": report["validation"],
        "level_counts": report["level_counts"],
        "master_audit": report["master_audit"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
