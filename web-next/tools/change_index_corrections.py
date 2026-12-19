#!/usr/bin/env python3
"""Reproduce the reviewed change-index corrections through the real chain.

Path-free: all inputs/outputs are CLI arguments. The authoritative generation
entry remains ``tools/link_changes.py`` next to this script.

Corrections (strict pre-state checked, only these raw events change):
  1. early-1973-a1ae321091: province/name/code/afterName/afterCode
     宁夏 640103 新城区 -> 陕西 610105 阎良区 (西安市 610100, 陕西省 610000)
  2. early-1984-a3a3a14a90: beforeCode 362223 -> 322201 (江苏 清江市)
  3. modern-EVT-2005-010: source only, 国函〔2005〕44号 -> 41号 (one-byte
     substring 44号->41号 in the existing string; code/after/name untouched).
     The modern rule is retryable: the exact corrected source is accepted as a
     no-op, while any other source or changed protected field is rejected.
  4. modern-EVT-2005-011: source only, 国函〔2005〕41号 -> 52号 for Zigong
     Ziliujing 510302 (two ASCII digit bytes 41->52; code/after/name untouched).
     This is distinct from modern-EVT-2005-010 (Xuzhou 320323 keeps 41号).
     Retryable the same way: new source is a no-op, any other source is refused.
  5-11. A01-A07 seven early-2000 successor completions (1999 approvals, T2000
     first snapshot): fill name/code/afterName/afterCode for the successor and
     drop only the trailing '；后继名称待核' from source. before*/year/title/type/
     province/date bytes are unchanged; the pipeline links real before/after
     objects from the yearly packages. Approved official docs/dates are pinned
     in change_index_correction_evidence.v1.json caliber["2000"].
     A01 early-2000-cc0a92dccb 青浦县 310229 -> 青浦区 310118
     A02 early-2000-5c53161492 石拐矿区 150205 -> 石拐区 150205
     A03 early-2000-96c167bb87 郊区 150207 -> 九原区 150207 (包头市郊区)
     A04 early-2000-05c0418309 昌平县 110221 -> 昌平区 110114
     A05 early-2000-59c446a31a 郊区 330411 -> 秀洲区 330411 (嘉兴市郊区)
     A06 early-2000-0a45003348 南山矿区 650107 -> 南泉区 650107
     A07 early-2000-0677476c00 盘县特区 520202 -> 盘县 520222
  12. modern-EVT-2001-010: source only for T2002 余杭区 330110 (before T2001
     余杭市 330184; State Council approval 国函〔2001〕13号 2001-02-02;
     snapshot/event year remains 2002): 国函〔2021〕29号 -> 国函〔2001〕13号,
     adding the official State Council Gazette URL while keeping the valid MCA
     2001 citation. Retryable: exact new source is a no-op; any other source or
     protected field is refused.
  13. early-1998-523b52515e (南城区 140102) and early-1998-2d34598b1a
     (小店区 140105): for the 1997-05-08 Taiyuan five-to-six district reform
     (State Council approval 国函〔1997〕33号 dated 1997-05-08), only the
     reviewed title and source fields of these two raw early events replace
     the erroneous 国函〔1997〕34号 with 33号. year/type/province/name/code/
     level/before*/after* stay unchanged; 34号 is only their strict pre-state.

Everything else (2433 index rows, supplement input) must stay unchanged.
Original inputs are read-only; output goes only to --out-dir.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHAIN_ENTRY = HERE / "link_changes.py"
DEFAULT_EVIDENCE = HERE / "change_index_correction_evidence.v1.json"

ID_1973 = "early-1973-a1ae321091"
ID_1984 = "early-1984-a3a3a14a90"
ID_MODERN = "modern-EVT-2005-010"
ID_ZIGONG = "modern-EVT-2005-011"

EXPECTED_RAW_1973 = {
    "year": 1973,
    "province": "宁夏回族自治区",
    "name": "新城区",
    "code": "640103",
    "level": "county",
    "beforeName": "东红区",
    "beforeCode": "610105",
    "afterName": "新城区",
    "afterCode": "640103",
}
FIX_1973 = {
    "province": "陕西省",
    "name": "阎良区",
    "code": "610105",
    "afterName": "阎良区",
    "afterCode": "610105",
}
EXPECTED_RAW_1984 = {
    "year": 1984,
    "province": "江苏省",
    "name": "灌云县",
    "code": "320723",
    "level": "county",
    "beforeName": "清江市",
    "beforeCode": "362223",
    "afterName": "灌云县",
    "afterCode": "320723",
}
FIX_1984 = {"beforeCode": "322201"}
EXPECTED_RAW_MODERN = {
    "year": 2006,
    "title": "将铜山县大黄山镇和大庙镇划归徐州市鼓楼区管辖",
    "type": "划转",
    "province": "江苏省",
    "name": "鼓楼区",
    "code": "320323",
    "level": "county",
    "beforeName": "铜山县",
    "beforeCode": "320323",
    "afterName": "鼓楼区",
    "afterCode": "",
}
MODERN_SOURCE_OLD = "国函〔2005〕44号（国务院）；http://xzqh.mca.gov.cn/description?dcpid=2005"
MODERN_SOURCE_NEW = "国函〔2005〕41号（国务院）；http://xzqh.mca.gov.cn/description?dcpid=2005"
EXPECTED_RAW_ZIGONG = {
    "year": 2006,
    "title": "将自贡市大安区的红旗乡，自贡市沿滩区的仲权镇、舒坪镇、高峰乡、农团乡、漆树乡和自贡市贡井区的荣边镇划归自贡市自流井区管辖",
    "type": "划转",
    "province": "四川省",
    "name": "自流井区",
    "code": "510302",
    "level": "county",
    "beforeName": "大安区；沿滩区；贡井区",
    "beforeCode": "510304；510311；510303",
    "afterName": "自流井区",
    "afterCode": "510302",
}
ZIGONG_SOURCE_OLD = "国函〔2005〕41号（国务院）；http://xzqh.mca.gov.cn/description?dcpid=2005"
ZIGONG_SOURCE_NEW = "国函〔2005〕52号（国务院）；http://xzqh.mca.gov.cn/description?dcpid=2005"

ID_YUHANG_2002 = "modern-EVT-2001-010"
YUHANG_SOURCE_OLD = "国函〔2021〕29号（国务院）；http://xzqh.mca.gov.cn/description?dcpid=2001"
YUHANG_SOURCE_NEW = (
    "国函〔2001〕13号（国务院）；"
    "https://www.gov.cn/gongbao/content/2001/content_60695.htm；"
    "http://xzqh.mca.gov.cn/description?dcpid=2001"
)
EXPECTED_RAW_YUHANG = {
    "year": 2002,
    "title": "撤销县级余杭市，设立杭州市余杭区",
    "type": "撤销设立",
    "province": "浙江省",
    "name": "余杭区",
    "code": "330110",
    "level": "county",
    "beforeName": "余杭市",
    "beforeCode": "330184",
    "afterName": "余杭区",
    "afterCode": "330110",
}

ID_TAIYUAN_NANCHENG_1998 = "early-1998-523b52515e"
ID_TAIYUAN_XIAODIAN_1998 = "early-1998-2d34598b1a"
TAIYUAN_SOURCE_FIX_NANCHENG = {
    "title": "【年内批准待实施】: 1997-05-08 国函〔1997〕33号 批准重大县级几何调整：太原市原5区重组为新6区；相对TY1997(元旦)属年内后续事件，该研究快照保持前身状态；实施日未核定",
    "source": "国函〔1997〕33号；1997-05-08；后继名称待核",
}
TAIYUAN_SOURCE_FIX_XIAODIAN = {
    "title": "1997-05-08 国函〔1997〕33号 批准重大县级几何调整：太原市原5区重组为新6区；该研究快照采用后继状态；实施日未核定",
    "source": "国函〔1997〕33号；1997-05-08；前身名称待核",
}
EXPECTED_RAW_TAIYUAN_NANCHENG = {
    "year": 1998,
    "title": "【年内批准待实施】: 1997-05-08 国函〔1997〕34号 批准重大县级几何调整：太原市原5区重组为新6区；相对TY1997(元旦)属年内后续事件，该研究快照保持前身状态；实施日未核定",
    "type": "市辖区全面重组",
    "province": "山西省",
    "name": "南城区",
    "code": "140102",
    "level": "county",
    "source": "国函〔1997〕34号；1997-05-08；后继名称待核",
    "beforeName": "南城区",
    "beforeCode": "140102",
    "afterName": "",
    "afterCode": "",
}
EXPECTED_RAW_TAIYUAN_XIAODIAN = {
    "year": 1998,
    "title": "1997-05-08 国函〔1997〕34号 批准重大县级几何调整：太原市原5区重组为新6区；该研究快照采用后继状态；实施日未核定",
    "type": "市辖区全面重组",
    "province": "山西省",
    "name": "小店区",
    "code": "140105",
    "level": "county",
    "source": "国函〔1997〕34号；1997-05-08；前身名称待核",
    "beforeName": "",
    "beforeCode": "",
    "afterName": "小店区",
    "afterCode": "140105",
}
TAIYUAN_1997_RAW_SPECS = (
    (ID_TAIYUAN_NANCHENG_1998, EXPECTED_RAW_TAIYUAN_NANCHENG, TAIYUAN_SOURCE_FIX_NANCHENG),
    (ID_TAIYUAN_XIAODIAN_1998, EXPECTED_RAW_TAIYUAN_XIAODIAN, TAIYUAN_SOURCE_FIX_XIAODIAN),
)

ID_FUJIAN_2021_004 = "modern-EVT-2021-004"
FUJIAN_2021_004_EXPECTED = {
    "year": 2021,
    "title": "三元区 撤销；设立 三元区",
    "type": "撤销设立",
    "province": "福建省",
    "name": "三元区",
    "code": "350404",
    "level": "county",
    "source": "国函〔2021〕9号（国务院，2021）；http://xzqh.mca.gov.cn/description?dcpid=2021",
    "beforeName": "三元区",
    "beforeCode": "350403",
    "afterName": "三元区",
    "afterCode": "350404",
}


def apply_fujian_2021_004_year_correction(modern: list) -> tuple[list, list]:
    """Reviewed pre-link year correction for modern-EVT-2021-004 only.

    The event is approved in 2021 but first appears in the T2022 snapshot, so
    the display-year contract requires year=2022 (before=T2021, after=T2022).
    Only the raw ``year`` field changes, before link_changes.py runs; all other
    raw fields (eventId/title/type/province/name/code/level/source/before*/
    after*) are protected. Retryable: already-corrected year=2022 is a no-op.
    """
    _require(isinstance(modern, list), "modern events must be a JSON array")
    idxs = [i for i, event in enumerate(modern) if isinstance(event, dict) and event.get("id") == ID_FUJIAN_2021_004]
    _require(len(idxs) == 1, f"target id not unique/present: {ID_FUJIAN_2021_004}")
    corrected = [dict(event) for event in modern]
    idx = idxs[0]
    target = corrected[idx]
    _require(set(target) == (set(FUJIAN_2021_004_EXPECTED) | {"id"}), f"{ID_FUJIAN_2021_004}: raw keys mismatch")
    for key, value in FUJIAN_2021_004_EXPECTED.items():
        if key == "year":
            continue
        _require(target.get(key) == value,
                 f"{ID_FUJIAN_2021_004}: raw {key} mismatch (expected {value!r}, got {target.get(key)!r})")
    year = target.get("year")
    _require(year in (2021, 2022), f"{ID_FUJIAN_2021_004}: raw year mismatch (expected 2021 or 2022, got {year!r})")
    if year == 2021:
        corrected[idx]["year"] = 2022
        return corrected, [{
            "id": ID_FUJIAN_2021_004,
            "changed_fields": {"year": {"from": 2021, "to": 2022}},
        }]
    return corrected, []


EARLY_2000_SPECS = (
    ('early-2000-cc0a92dccb', {
        'year': 2000,
        'province': '上海市',
        'name': '青浦县',
        'code': '310229',
        'level': 'county',
        'beforeName': '青浦县',
        'beforeCode': '310229',
        'afterName': '',
        'afterCode': '',
        'source': '国函〔1999〕113号；1999-09-16；后继名称待核',
    }, {
        'name': '青浦区',
        'code': '310118',
        'afterName': '青浦区',
        'afterCode': '310118',
        'source': '国函〔1999〕113号；1999-09-16',
    }),
    ('early-2000-5c53161492', {
        'year': 2000,
        'province': '内蒙古自治区',
        'name': '石拐矿区',
        'code': '150205',
        'level': 'county',
        'beforeName': '石拐矿区',
        'beforeCode': '150205',
        'afterName': '',
        'afterCode': '',
        'source': '民发〔1999〕22号；1999-08-10；后继名称待核',
    }, {
        'name': '石拐区',
        'code': '150205',
        'afterName': '石拐区',
        'afterCode': '150205',
        'source': '民发〔1999〕22号；1999-08-10',
    }),
    ('early-2000-96c167bb87', {
        'year': 2000,
        'province': '内蒙古自治区',
        'name': '郊区',
        'code': '150207',
        'level': 'county',
        'beforeName': '郊区',
        'beforeCode': '150207',
        'afterName': '',
        'afterCode': '',
        'source': '民发〔1999〕22号；1999-08-10；后继名称待核',
    }, {
        'name': '九原区',
        'code': '150207',
        'afterName': '九原区',
        'afterCode': '150207',
        'source': '民发〔1999〕22号；1999-08-10',
    }),
    ('early-2000-05c0418309', {
        'year': 2000,
        'province': '北京市',
        'name': '昌平县',
        'code': '110221',
        'level': 'county',
        'beforeName': '昌平县',
        'beforeCode': '110221',
        'afterName': '',
        'afterCode': '',
        'source': '国函〔1999〕112号；1999-09-16；后继名称待核',
    }, {
        'name': '昌平区',
        'code': '110114',
        'afterName': '昌平区',
        'afterCode': '110114',
        'source': '国函〔1999〕112号；1999-09-16',
    }),
    ('early-2000-59c446a31a', {
        'year': 2000,
        'province': '浙江省',
        'name': '郊区',
        'code': '330411',
        'level': 'county',
        'beforeName': '郊区',
        'beforeCode': '330411',
        'afterName': '',
        'afterCode': '',
        'source': '民行批〔1999〕44号；1999-06-21；后继名称待核',
    }, {
        'name': '秀洲区',
        'code': '330411',
        'afterName': '秀洲区',
        'afterCode': '330411',
        'source': '民行批〔1999〕44号；1999-06-21',
    }),
    ('early-2000-0a45003348', {
        'year': 2000,
        'province': '新疆维吾尔自治区',
        'name': '南山矿区',
        'code': '650107',
        'level': 'county',
        'beforeName': '南山矿区',
        'beforeCode': '650107',
        'afterName': '',
        'afterCode': '',
        'source': '民发〔1999〕23号；1999-08-10；后继名称待核',
    }, {
        'name': '南泉区',
        'code': '650107',
        'afterName': '南泉区',
        'afterCode': '650107',
        'source': '民发〔1999〕23号；1999-08-10',
    }),
    ('early-2000-0677476c00', {
        'year': 2000,
        'province': '贵州省',
        'name': '盘县特区',
        'code': '520202',
        'level': 'county',
        'beforeName': '盘县特区',
        'beforeCode': '520202',
        'afterName': '',
        'afterCode': '',
        'source': '民行批〔1999〕16号；1999-02-28；后继名称待核',
    }, {
        'name': '盘县',
        'code': '520222',
        'afterName': '盘县',
        'afterCode': '520222',
        'source': '民行批〔1999〕16号；1999-02-28',
    }),
)

RAW_SPECS = (
    (ID_1973, EXPECTED_RAW_1973, FIX_1973),
    (ID_1984, EXPECTED_RAW_1984, FIX_1984),
    *EARLY_2000_SPECS,
    *TAIYUAN_1997_RAW_SPECS,
)
EXPECTED_CORRECTED_IDS = {ID_1973, ID_1984, ID_MODERN, ID_ZIGONG, ID_YUHANG_2002, ID_TAIYUAN_NANCHENG_1998, ID_TAIYUAN_XIAODIAN_1998, ID_FUJIAN_2021_004, *(spec[0] for spec in EARLY_2000_SPECS)}

ALLOWED_FIELDS = {
    ID_1973: {"province", "name", "code", "afterName", "afterCode", "after"},
    ID_1984: {"beforeCode"},
    ID_MODERN: {"source"},
    ID_ZIGONG: {"source"},
    ID_YUHANG_2002: {"source"},
    ID_FUJIAN_2021_004: {"year", "before", "after"},
    ID_TAIYUAN_NANCHENG_1998: {"title", "source"},
    ID_TAIYUAN_XIAODIAN_1998: {"title", "source"},
    **{
        spec[0]: {"name", "code", "afterName", "afterCode", "after", "source"}
        for spec in EARLY_2000_SPECS
    },
}

def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8", newline="\n",
    )


def _require(cond: bool, message: str) -> None:
    if not cond:
        raise ValueError(message)


def apply_raw_event_corrections(early: list) -> tuple[list, list]:
    """Return (corrected_events, changed_report); strict pre-state checks."""
    _require(isinstance(early, list), "early events must be a JSON array")
    seen = {target: [] for target, _expected, _fix in RAW_SPECS}
    for i, event in enumerate(early):
        _require(isinstance(event, dict), f"event {i} not an object")
        for target in seen:
            if event.get("id") == target:
                seen[target].append(i)
    for target, idxs in seen.items():
        _require(len(idxs) == 1, f"target id not unique/present: {target}")

    for target, expected, _fix in RAW_SPECS:
        idx = seen[target][0]
        for key, value in expected.items():
            _require(early[idx].get(key) == value,
                     f"{target}: raw {key} mismatch (expected {value!r}, got {early[idx].get(key)!r})")

    corrected = [dict(event) for event in early]
    for target, _expected, fix in RAW_SPECS:
        corrected[seen[target][0]].update(fix)

    changed = []
    for old, new in zip(early, corrected):
        if old == new:
            continue
        target = new.get("id")
        changed_keys = {k for k in set(old) | set(new) if old.get(k) != new.get(k)}
        _require(not (changed_keys - ALLOWED_FIELDS.get(target, set())),
                 f"{target}: unexpected raw changed fields {sorted(changed_keys)}")
        changed.append({
            "id": target,
            "changed_fields": {
                k: {"from": old.get(k), "to": new.get(k)} for k in sorted(changed_keys)
            },
        })
    _require({c["id"] for c in changed} == set(seen),
             f"unexpected raw changed set: {changed}")
    return corrected, changed


def apply_modern_event_corrections(modern: list) -> tuple[list, list]:
    """Return (corrected_events, changed_report) for the reviewed modern sources.

    Only modern-EVT-2005-010 (Xuzhou 44号->41号), modern-EVT-2005-011
    (Zigong 41号->52号), and modern-EVT-2001-010 (T2002 余杭区 source
    2021号->2001号 + official Gazette URL) may change, and only their
    ``source`` field. Retryable: the exact already-corrected source is a no-op;
    every other source value, duplicate/missing id, or protected-field mismatch
    is rejected.
    """
    _require(isinstance(modern, list), "modern events must be a JSON array")
    for i, event in enumerate(modern):
        _require(isinstance(event, dict), f"event {i} not an object")

    specs = (
        (ID_MODERN, EXPECTED_RAW_MODERN, MODERN_SOURCE_OLD, MODERN_SOURCE_NEW),
        (ID_ZIGONG, EXPECTED_RAW_ZIGONG, ZIGONG_SOURCE_OLD, ZIGONG_SOURCE_NEW),
        (ID_YUHANG_2002, EXPECTED_RAW_YUHANG, YUHANG_SOURCE_OLD, YUHANG_SOURCE_NEW),
    )
    corrected = [dict(event) for event in modern]
    changed = []
    for target_id, expected, old_source, new_source in specs:
        idxs = [i for i, event in enumerate(modern) if event.get("id") == target_id]
        _require(len(idxs) == 1, f"target id not unique/present: {target_id}")
        idx = idxs[0]
        target = modern[idx]
        for key, value in expected.items():
            _require(target.get(key) == value,
                     f"{target_id}: raw {key} mismatch (expected {value!r}, got {target.get(key)!r})")
        source = target.get("source")
        _require(source in (old_source, new_source),
                 f"{target_id}: source mismatch (expected old/new reviewed value, got {source!r})")
        if source == old_source:
            corrected[idx]["source"] = new_source
            changed.append({
                "id": target_id,
                "changed_fields": {
                    "source": {"from": old_source, "to": new_source}
                },
            })
    corrected, fujian_changed = apply_fujian_2021_004_year_correction(corrected)
    changed.extend(fujian_changed)
    return corrected, changed


def prepare_corrected_changes(changes_dir: Path, out_dir: Path) -> dict:
    """Copy changes dir to out_dir, rewriting only corrected event inputs."""
    _require(changes_dir.is_dir(), f"changes dir not found: {changes_dir}")
    early_path = changes_dir / "early.json"
    modern_path = changes_dir / "modern.json"
    _require(early_path.is_file(), f"missing early.json in {changes_dir}")
    _require(modern_path.is_file(), f"missing modern.json in {changes_dir}")
    early = load_json(early_path)
    corrected_early, changed = apply_raw_event_corrections(early)
    modern = load_json(modern_path)
    has_modern_target = isinstance(modern, list) and any(
        isinstance(event, dict) and event.get("id") in (ID_MODERN, ID_ZIGONG, ID_YUHANG_2002, ID_FUJIAN_2021_004)
        for event in modern
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    # Copy every other regular file byte-for-byte (supplement untouched).
    for src in sorted(changes_dir.iterdir()):
        if src.is_file() and src.name not in ("early.json", "modern.json"):
            shutil.copyfile(src, out_dir / src.name)
    write_json(out_dir / "early.json", corrected_early)
    if has_modern_target:
        corrected_modern, changed_modern = apply_modern_event_corrections(modern)
        write_json(out_dir / "modern.json", corrected_modern)
        changed = changed + changed_modern
    else:
        shutil.copyfile(modern_path, out_dir / "modern.json")
    return {
        "raw_changed": changed,
        "input_hashes": {
            "early.json": sha256_file(early_path),
            "modern.json": sha256_file(modern_path),
            "supplement.json": sha256_file(changes_dir / "supplement.json") if (changes_dir / "supplement.json").is_file() else None,
        },
    }


def verify_correction(original_items: list, corrected_items: list,
                      expected_ids: set[str] | None = None) -> dict:
    """Confirm only allowed entries differ; all other rows are identical."""
    expected_ids = (
        set(EXPECTED_CORRECTED_IDS)
        if expected_ids is None else set(expected_ids)
    )
    _require(isinstance(original_items, list) and isinstance(corrected_items, list),
             "indexes must be JSON arrays")
    _require(len(original_items) == len(corrected_items),
             "original/corrected index length differs")
    _require([x.get("id") for x in original_items] == [x.get("id") for x in corrected_items],
             "index id order differs")
    changed = []
    for old, new in zip(original_items, corrected_items):
        if old == new:
            continue
        target = new.get("id")
        changed_keys = {k for k in set(old) | set(new) if old.get(k) != new.get(k)}
        _require(not (changed_keys - ALLOWED_FIELDS.get(target, set())),
                 f"{target}: unexpected changed fields {sorted(changed_keys)}")
        changed.append({
            "id": target,
            "changed_fields": {
                k: {"from": old.get(k), "to": new.get(k)} for k in sorted(changed_keys)
            },
        })
    _require({c["id"] for c in changed} == expected_ids,
             f"unexpected changed set: {changed}")
    untouched = len(original_items) - len(changed)
    _require(untouched == len(original_items) - len(expected_ids),
             f"unexpected untouched count {untouched}")
    return {
        "items_total": len(original_items),
        "items_changed": len(changed),
        "unchanged_items": untouched,
        "changed_ids": [c["id"] for c in changed],
    }


def run_chain(web_root: Path, changes_dir: Path, packages_dir: Path, out_dir: Path) -> Path:
    """Run tools/link_changes.py into an isolated output directory."""
    chain_entry = web_root / "tools" / "link_changes.py"
    _require(chain_entry.is_file(), f"link chain entry not found: {chain_entry}")
    out_dir.mkdir(parents=True, exist_ok=True)
    index_out = out_dir / "index.json"
    unlocated_out = out_dir / "unlocated.json"
    cmd = [
        sys.executable, "-I", "-B", "-X", "utf8", str(chain_entry),
        "--changes-dir", str(changes_dir),
        "--packages-dir", str(packages_dir),
        "--output", str(index_out),
        "--require-mapped",
        "--unlocated-output", str(unlocated_out),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    (out_dir / "link_changes.log").write_text(
        (proc.stdout or "") + (proc.stderr or ""), encoding="utf-8"
    )
    _require(proc.returncode == 0, f"link_changes failed rc={proc.returncode}")
    _require(index_out.is_file(), "link_changes produced no index.json")
    return index_out


def _evidence_hash(evidence: dict, *path):
    cur = evidence
    for key in path:
        _require(isinstance(cur, dict) and key in cur, f"missing evidence key {'.'.join(path)}")
        cur = cur[key]
    return cur


def verify_index_files(public_index: Path, corrected_index: Path, evidence: dict) -> dict:
    original_items = load_json(public_index)
    corrected_items = load_json(corrected_index)
    expected_ids = {c["id"] for c in evidence.get("corrections", [])}
    report = verify_correction(original_items, corrected_items, expected_ids)
    report.update({
        "original_sha256": sha256_file(public_index),
        "corrected_sha256": sha256_file(corrected_index),
    })
    exp_orig = _evidence_hash(evidence, "original", "sha256")
    exp_corr = _evidence_hash(evidence, "corrected", "sha256")
    _require(report["original_sha256"] == exp_orig, "original index sha mismatch")
    _require(report["corrected_sha256"] == exp_corr, "corrected index sha mismatch")
    return report


def build(changes_dir: Path, packages_dir: Path, public_index: Path,
          out_dir: Path, evidence_path: Path) -> dict:
    evidence = load_json(evidence_path)
    _require(evidence.get("schema") == "ctamap.change_index_correction_evidence.v1",
             "unexpected evidence schema")
    _require({c["id"] for c in evidence.get("corrections", [])} ==
             EXPECTED_CORRECTED_IDS,
             "unexpected evidence corrections")
    _require(public_index.is_file(), f"public index not found: {public_index}")
    _require(sha256_file(public_index) == _evidence_hash(evidence, "input_hashes", "public_index.json"),
             "public index input hash mismatch")
    for name in ("early.json", "modern.json", "supplement.json"):
        p = changes_dir / name
        _require(p.is_file(), f"missing input changes file: {name}")
        _require(sha256_file(p) == _evidence_hash(evidence, "input_hashes", name),
                 f"input hash mismatch: {name}")

    prep = prepare_corrected_changes(changes_dir, out_dir / "changes")
    chain_dir = out_dir / "chain_corrected"
    chain_index = run_chain(HERE.parent, out_dir / "changes", packages_dir, chain_dir)
    chain_sha = sha256_file(chain_index)
    _require(chain_sha == _evidence_hash(evidence, "corrected", "sha256"),
             f"chain output sha mismatch: {chain_sha}")
    report = verify_index_files(public_index, chain_index, evidence)
    report["raw_changed"] = prep["raw_changed"]
    report["input_hashes"] = prep["input_hashes"]
    report["chain_sha256"] = chain_sha
    (out_dir / "verification_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--changes-dir", type=Path)
    ap.add_argument("--packages-dir", type=Path)
    ap.add_argument("--public-index", type=Path)
    ap.add_argument("--out-dir", type=Path)
    ap.add_argument("--evidence", type=Path, default=DEFAULT_EVIDENCE)
    ap.add_argument("--verify-index", type=Path,
                    help="verify an existing corrected index against --public-index/evidence")
    args = ap.parse_args(argv)
    evidence = load_json(args.evidence)
    if args.verify_index is not None:
        _require(args.public_index is not None, "--public-index required for --verify-index")
        report = verify_index_files(args.public_index, args.verify_index, evidence)
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0
    for name in ("changes_dir", "packages_dir", "public_index", "out_dir"):
        _require(getattr(args, name) is not None, f"--{name.replace('_','-')} is required")
    report = build(args.changes_dir, args.packages_dir, args.public_index,
                   args.out_dir, args.evidence)
    print(json.dumps({
        "status": "PASS",
        "items_total": report["items_total"],
        "items_changed": report["items_changed"],
        "unchanged_items": report["unchanged_items"],
        "original_sha256": report["original_sha256"],
        "corrected_sha256": report["corrected_sha256"],
        "changed_ids": report["changed_ids"],
    }, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
