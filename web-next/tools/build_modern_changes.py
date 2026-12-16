#!/usr/bin/env python3
"""Build the public 2000-2026 modern administrative-change index.

Read-only inputs (paths are supplied at run time, never hard-coded)
-------------------------------------------------------------------
* --baseline: change_events_v2.csv from the baseline evidence package
  (event skeleton + public document numbers).
* --search-root: yearly public packages containing YYYY/search.json.
  Defaults to this project's runtime/cloud-release/packages.
* R1/modern QA and 03_event_tables are consulted only as read-only evidence
  during preparation; this builder only needs the two inputs above.

Output
------
runtime/changes/modern.json, a JSON array. Each object has exactly:
id, year, title, type, province, name, code, level, source,
beforeName, beforeCode, afterName, afterCode.

`year` is the first New-Year snapshot after the change takes effect.  The
downstream linker looks up `before*` only in year-1 and `after*` only in year.
No local filesystem paths are written into the public output.  Events without
a public document number or a public official-change page are not invented;
the MCA annual change page is used as the public fallback citation.
Single process, sequential, no writes to source data.

Example (pass machine paths explicitly)::

    python tools/build_modern_changes.py \
        --baseline "PATH_TO/change_events_v2.csv" \
        --search-root "PATH_TO/runtime/cloud-release/packages" \
        --output "runtime/changes/modern.json"
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import os
import re
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASELINE: Path | None = None
DEFAULT_SEARCH_ROOT = PROJECT_ROOT / "runtime/cloud-release/packages"
DEFAULT_OUTPUT = PROJECT_ROOT / "runtime/changes/modern.json"

CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
CJK_RE = re.compile(r"[\u3400-\u9fff]")
DOC_RE = re.compile(
    r"[\u4e00-\u9fa5]{1,8}(?:〔\d{4}〕\d{1,3}号|\[\d{4}\]\d{1,3}号|\d{4}〕\d{1,3}号)"
)
BR_RE = re.compile(r"<br\s*/?\s*>", re.IGNORECASE)
TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"[ \t\u3000]+")
SEP_RE = re.compile(r"[\n\r；;、|]+")

LEVEL_ORDER = {"province": 0, "prefecture": 1, "county": 2}
TYPE_ALIASES = {
    "撤县设区": "撤销设立",
    "撤市设区": "撤销设立",
    "撤县设市": "撤销设立",
    "撤地设市": "撤销设立",
    "撤地设市、设区": "撤销设立",
}

PROVINCES = [
    "北京市", "天津市", "河北省", "山西省", "内蒙古自治区", "辽宁省", "吉林省",
    "黑龙江省", "上海市", "江苏省", "浙江省", "安徽省", "福建省", "江西省",
    "山东省", "河南省", "湖北省", "湖南省", "广东省", "广西壮族自治区",
    "海南省", "重庆市", "四川省", "贵州省", "云南省", "西藏自治区",
    "陕西省", "甘肃省", "青海省", "宁夏回族自治区", "新疆维吾尔自治区",
    "台湾省", "香港特别行政区", "澳门特别行政区",
]
PROVINCE_BY_CODE = {
    "110000": "北京市", "120000": "天津市", "130000": "河北省", "140000": "山西省",
    "150000": "内蒙古自治区", "210000": "辽宁省", "220000": "吉林省",
    "230000": "黑龙江省", "310000": "上海市", "320000": "江苏省",
    "330000": "浙江省", "340000": "安徽省", "350000": "福建省",
    "360000": "江西省", "370000": "山东省", "410000": "河南省",
    "420000": "湖北省", "430000": "湖南省", "440000": "广东省",
    "450000": "广西壮族自治区", "460000": "海南省", "500000": "重庆市",
    "510000": "四川省", "520000": "贵州省", "530000": "云南省",
    "540000": "西藏自治区", "610000": "陕西省", "620000": "甘肃省",
    "630000": "青海省", "640000": "宁夏回族自治区", "650000": "新疆维吾尔自治区",
    "710000": "台湾省", "810000": "香港特别行政区", "820000": "澳门特别行政区",
}


def text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def clean(value: Any) -> str:
    """Turn the transcribed HTML tables into plain, single-line Chinese text."""
    raw = html.unescape(text(value))
    raw = BR_RE.sub("；", raw)
    raw = TAG_RE.sub("", raw)
    raw = raw.replace("\xa0", " ").replace("\u3000", " ")
    raw = raw.replace("／", "/")
    raw = SPACE_RE.sub(" ", raw)
    raw = re.sub(r"\s*([；;，,、])\s*", r"\1", raw)
    return raw.strip(" ；;，,、\n\r\t")


def split_units(value: Any) -> list[str]:
    """Split a transcription cell into individual division names."""
    raw = clean(value)
    if not raw or raw in {"无", "—", "-", "－", "未核"}:
        return []
    raw = CODE_RE.sub(" ", raw)
    raw = raw.replace("新的", "")
    raw = re.sub(r"(撤销|设立|更名|改设|调整|划归|划入|部分区域|部分|管辖|县级|地级|省直辖|自治区直辖)", " ", raw)
    raw = re.sub(r"（[^）]*）|\([^)]*\)", "", raw)
    raw = raw.replace("参考20", "；参考20")
    raw = raw.split("参考")[0]
    parts = [p.strip(" 。.；;，,、") for p in SEP_RE.split(raw)]
    result: list[str] = []
    for part in parts:
        part = SPACE_RE.sub("", part)
        if not part or part in {"无", "—", "-", "未核"}:
            continue
        if len(part) < 2 or not CJK_RE.search(part):
            continue
        if len(part) > 30:
            continue
        if part not in result:
            result.append(part)
    return result


def extract_docs(value: Any) -> list[str]:
    seen: list[str] = []
    for match in DOC_RE.findall(clean(value)):
        match = match.strip("，,。；; ")
        if match and match not in seen:
            seen.append(match)
    return seen


def join_codes(value: Any) -> list[str]:
    """Extract ordered six-digit codes without passing through split_units()."""
    return CODE_RE.findall(clean(value))


def joined(values: Iterable[str]) -> str:
    return "；".join(dict.fromkeys(v for v in values if v))


def province_of(region: str, hint: str = "") -> str:
    raw = clean(region)
    for name in sorted(PROVINCES, key=len, reverse=True):
        if raw.startswith(name) or name in raw:
            return name
    for name in sorted(PROVINCES, key=len, reverse=True):
        if name and name in hint:
            return name
    return ""


class YearIndex:
    def __init__(self, year: int, records: list[dict[str, Any]]):
        self.year = year
        self.records = records
        self.by_code: dict[str, list[dict[str, Any]]] = {}
        self.by_name: dict[str, list[dict[str, Any]]] = {}
        for record in records:
            code = text(record.get("code"))
            name = text(record.get("name"))
            if code:
                self.by_code.setdefault(code, []).append(record)
            if name:
                self.by_name.setdefault(name, []).append(record)

    def find(
        self,
        name: str | None = None,
        code: str | None = None,
        level: str | None = None,
        province: str | None = None,
    ) -> dict[str, Any] | None:
        if code:
            pool = self.by_code.get(code, [])
        elif name:
            pool = list(self.by_name.get(name, []))
        else:
            return None
        generic = {"县", "区", "市", "省", "盟", "旗", "镇", "乡", "街道"}

        def usable_suffix(short: str) -> bool:
            return (
                len(short) >= 2
                and short not in generic
                and name is not None
                and len(name) > len(short)
                and name.endswith(short)
            )

        candidates: list[dict[str, Any]] = []
        for record in pool:
            rec_name = text(record.get("name"))
            if code is not None:
                if text(record.get("code")) != code:
                    continue
                if name is not None and rec_name != name and not usable_suffix(rec_name):
                    continue
            elif name is not None and rec_name != name:
                continue
            if level is not None and text(record.get("level")) != level:
                continue
            if province:
                if text(record.get("provinceName")) != province and text(record.get("provinceCode")) != province:
                    continue
            candidates.append(record)
        if not candidates and code is None and name:
            # Retry with the longest unique, non-generic suffix only.
            suffix = [
                record for record in self.records
                if usable_suffix(text(record.get("name")))
                and (level is None or text(record.get("level")) == level)
                and (not province or text(record.get("provinceName")) == province)
            ]
            if suffix:
                longest = max(len(text(r.get("name"))) for r in suffix)
                candidates = [r for r in suffix if len(text(r.get("name"))) == longest]
        if len(candidates) == 1:
            return candidates[0]
        return None


def load_indexes(root: Path) -> dict[int, YearIndex]:
    indexes: dict[int, YearIndex] = {}
    for directory in sorted(root.iterdir()):
        if not directory.is_dir() or not re.fullmatch(r"\d{4}", directory.name):
            continue
        path = directory / "search.json"
        if not path.is_file():
            continue
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        records = data.get("results", []) if isinstance(data, dict) else data
        records = [r for r in records if isinstance(r, dict)]
        indexes[int(directory.name)] = YearIndex(int(directory.name), records)
    return indexes


def lookup(
    indexes: dict[int, YearIndex],
    name: str | None,
    code: str | None,
    year: int,
    level: str | None,
    province: str | None,
) -> dict[str, Any] | None:
    index = indexes.get(year)
    if index is None:
        return None
    record = index.find(name=name, code=code, level=level, province=province)
    if record is None and name and level:
        record = index.find(name=name, code=code, province=province)
    return record


def resolve_codes(
    indexes: dict[int, YearIndex],
    names: list[str],
    year: int,
    level: str | None,
    province: str | None,
    explicit: list[tuple[str, str]],
    prefer_last: bool = False,
) -> list[str]:
    codes: list[str] = []
    by_name: dict[str, list[str]] = {}
    for name, code in explicit:
        by_name.setdefault(name, []).append(code)
    for name in names:
        explicit_codes = by_name.get(name, [])
        explicit_code = (
            explicit_codes[-1] if prefer_last and explicit_codes
            else (explicit_codes[0] if explicit_codes else None)
        )
        record = lookup(indexes, name, explicit_code, year, level, province)
        if record is not None:
            code = text(record.get("code"))
            if code:
                codes.append(code)
                continue
        codes.append(explicit_code or "")
    if names and len(codes) == len(names) and sum(bool(c) for c in codes) >= max(1, len(names) - 1):
        return codes
    return codes


def explicit_pairs(value: Any) -> list[tuple[str, str]]:
    raw = clean(value)
    pairs: list[tuple[str, str]] = []
    for match in re.finditer(r"([\u4e00-\u9fa5]{2,12})\s*(\d{6})", raw):
        name, code = match.group(1), match.group(2)
        name = re.sub(r"(撤销|设立|更名|部分|县级|地级)$", "", name)
        if name and (name, code) not in pairs:
            pairs.append((name, code))
    return pairs


def detect_snapshot(
    indexes: dict[int, YearIndex],
    event_year: int,
    before_names: list[str],
    after_names: list[str],
    before_codes: list[str],
    after_codes: list[str],
    level: str,
    province: str,
    default_year: int,
) -> int:
    """First New-Year snapshot in which all after units exist and before-only units do not."""
    after_only = [n for n in after_names if n not in before_names]
    before_only = [n for n in before_names if n not in after_names]
    if not after_names and not after_codes:
        return default_year
    for candidate in range(max(2000, event_year), min(2026, event_year + 2) + 1):
        after_ok = True
        for name, code in zip(
            after_names + [""] * len(after_codes),
            after_codes + [""] * len(after_names),
        ):
            if not name and not code:
                continue
            if lookup(indexes, name or None, code or None, candidate, level, province) is None:
                after_ok = False
                break
        if not after_ok:
            continue
        before_gone = True
        for name, code in zip(
            before_only + [""] * len(before_codes),
            before_codes + [""] * len(before_only),
        ):
            if not name and not code:
                continue
            if lookup(indexes, name or None, code or None, candidate, level, province) is not None:
                before_gone = False
                break
        added = False
        for name, code in zip(
            after_only + [""] * len(after_codes),
            after_codes + [""] * len(after_names),
        ):
            if not name and not code:
                continue
            if lookup(indexes, name or None, code or None, candidate - 1, level, province) is None:
                added = True
                break
        if before_gone and (added or not before_only):
            return candidate
        # Rename with an unchanged code: same code, new name.
        if before_gone and before_only:
            return candidate
    return default_year


# A few reviewed public corrections.  They do not add events: they only fix the
# year, identity or citation of rows already present in the baseline table.
CORRECTIONS: dict[str, dict[str, str]] = {
    "EVT-2000-005": {"beforeName": "马山区；郊区", "beforeCode": "320205；320211"},
    "EVT-2002-017": {"beforeName": "城区；石湾区", "beforeCode": "440602；440603"},
    "EVT-2005-005": {"beforeName": "新芜区；镜湖区", "beforeCode": "340204；340202"},
    "EVT-2009-005": {"beforeName": "塘沽区；汉沽区；大港区", "beforeCode": "120107；120108；120109"},
    "EVT-2009-006": {"drop": "1"},
    "EVT-2009-007": {"drop": "1"},
    "EVT-2001-035": {
        "title": "撤销固原地区和固原县，设立地级固原市、原州区",
        "province": "宁夏回族自治区",
        "beforeName": "固原地区", "beforeCode": "642400",
        "afterName": "固原市", "afterCode": "640400",
        "source": "国函〔2001〕80号（国务院，2001-07-07）；http://xzqh.mca.gov.cn/description?dcpid=2001",
    },
    "EVT-2013-014": {
        "title": "撤销南京市鼓楼区、下关区，设立新的南京市鼓楼区",
        "province": "江苏省",
        "beforeName": "鼓楼区；下关区", "beforeCode": "320106；320107",
        "afterName": "鼓楼区", "afterCode": "320106",
        "source": "国函〔2013〕24号（国务院，2013-02-08）；https://www.js.gov.cn/art/2013/2/25/art_46143_2542513.html",
    },
    "EVT-2013-015": {"drop": "1"},
    "EVT-2014-036": {
        "title": "沈阳市东陵区更名为浑南区",
        "source": (
            "民函〔2014〕171号（民政部，2014-06-17）；"
            "沈阳市人民政府沈政发〔2014〕34号 "
            "https://www.shenyang.gov.cn/zwgk/zcwj/zfwj/szfwj/202112/t20211201_1700481.html"
        ),
    },
    "EVT-2019-017": {"drop": "1"},
    "EVT-2022-001": {
        "title": "新建区流湖镇划归红谷滩区",
        "beforeName": "新建区",
        "beforeCode": "360112",
        "afterName": "红谷滩区",
        "afterCode": "360113",
        "source": (
            "赣府发〔2022〕36号；2022-06-27江西省人民政府批准；2022-08-16南昌市人民政府公告；"
            "https://www.xzqh.org/show/china/2022/36/360113.html"
        ),
    },
    "EVT-2022-002": {
        "title": "尉氏县岗李乡、大马乡划归新郑市",
        "beforeName": "尉氏县",
        "beforeCode": "410223",
        "afterName": "新郑市",
        "afterCode": "410184",
        "source": (
            "豫办〔2021〕23号；2022-07-01整体移交；"
            "https://www.xzqh.org/show/china/2023/51/511525.html"
        ),
    },
    "EVT-2023-001": {
        "year": "2024",
        "beforeName": "米林县",
        "beforeCode": "540422",
        "afterName": "米林市",
        "afterCode": "540481",
        "title": "撤销米林县，设立县级米林市",
        "source": (
            "西藏自治区人民政府2023-04-03公告；"
            "https://www.bomi.gov.cn/bmx/c100228/202304/736d2f9b15d94ba7a455359366c6c5a6.shtml"
        ),
    },
    "EVT-2023-002": {
        "year": "2024",
        "beforeName": "错那县",
        "beforeCode": "540530",
        "afterName": "错那市",
        "afterCode": "540581",
        "title": "撤销错那县，设立县级错那市",
        "source": (
            "西藏自治区人民政府2023-04-03公告；"
            "https://www.bomi.gov.cn/bmx/c100228/202304/736d2f9b15d94ba7a455359366c6c5a6.shtml"
        ),
    },
    "EVT-2023-003": {
        "year": "2024",
        "beforeName": "",
        "beforeCode": "",
        "afterName": "白杨市",
        "afterCode": "659012",
        "title": "设立自治区直辖县级白杨市",
        "source": (
            "新疆维吾尔自治区人民政府2023-01-20公告；"
            "https://www.xinjiang.gov.cn/xinjiang/tzgg/202301/8bd4c6578fae4c469680d068c187c7b0.shtml"
        ),
    },
    "EVT-2024-001": {
        "beforeName": "",
        "beforeCode": "",
        "afterName": "和康县",
        "afterCode": "653228",
        "title": "设立和康县（和田地区）",
        "source": (
            "新疆维吾尔自治区人民政府2024-12-27公告；"
            "https://www.xinjiang.gov.cn/xinjiang/tzgg/202412/624c97cbd6ef462e8b4ce0f234ac58c1.shtml"
        ),
    },
    "EVT-2024-002": {
        "beforeName": "",
        "beforeCode": "",
        "afterName": "和安县",
        "afterCode": "653229",
        "title": "设立和安县（和田地区）",
        "source": (
            "新疆维吾尔自治区人民政府2024-12-27公告；"
            "https://www.xjpcsc.gov.cn/article/ab5bf544a63e4e9da5de246b95f604b5"
        ),
    },
    "EVT-2024-003": {
        "beforeName": "维西傈僳族自治县",
        "beforeCode": "533423",
        "afterName": "德钦县",
        "afterCode": "533422",
        "title": "维西傈僳族自治县叶枝镇、巴迪乡划归德钦县",
        "source": (
            "迪庆州文化和旅游局公示记载，2024年9月叶枝镇和巴迪乡划归德钦县；"
            "https://www.diqing.gov.cn/zfxxgk_dqzzf_zwhhlyj/artview/15/40013.html"
        ),
    },
    "EVT-2025-001": {
        "title": "撤销江北区、渝北区，设立两江新区",
        "source": (
            "渝府发〔2025〕15号（重庆市人民政府，2025-11-07）；"
            "https://www.cq.gov.cn/zwgk/zfxxgkml/szfwj/qtgw/202511/t20251107_15148513.html"
        ),
    },
    "EVT-2025-002": {
        "title": "撤销江北区、渝北区，设立两江新区",
        "source": (
            "渝府发〔2025〕15号（重庆市人民政府，2025-11-07）；"
            "https://www.cq.gov.cn/zwgk/zfxxgkml/szfwj/qtgw/202511/t20251107_15148513.html"
        ),
    },
    "EVT-2025-003": {"drop": "1"},
}

DOC_BY_AFTER = {
    "龙海区": "国函〔2021〕8号", "长泰区": "国函〔2021〕8号",
    "梅列区": "国函〔2021〕9号", "三元区": "国函〔2021〕9号", "沙县区": "国函〔2021〕9号",
    "偃师区": "国函〔2021〕10号", "孟津区": "国函〔2021〕10号", "吉利区": "国函〔2021〕10号",
    "凤翔区": "国函〔2021〕11号",
    "上城区": "国函〔2021〕29号", "江干区": "国函〔2021〕29号", "下城区": "国函〔2021〕29号",
    "拱墅区": "国函〔2021〕29号", "余杭区": "国函〔2021〕29号", "临平区": "国函〔2021〕29号",
    "钱塘区": "国函〔2021〕29号",
    "祁阳市": "民函〔2021〕8号", "横州市": "民函〔2021〕7号", "会理市": "民函〔2021〕5号",
    "黔西市": "民函〔2021〕9号", "禄丰市": "民函〔2021〕10号", "旬阳市": "民函〔2021〕6号",
    "沙湾市": "民函〔2021〕4号",
}


SUPPLEMENTS: list[dict[str, Any]] = [
    {
        "id": "modern-supp-2009-haiyuan-seat", "year": 2009,
        "title": "海原县人民政府驻地由海城镇迁至黑城镇", "type": "驻地迁移",
        "province": "宁夏回族自治区", "name": "海原县", "code": "640522", "level": "county",
        "beforeName": "海原县", "beforeCode": "640522", "afterName": "海原县", "afterCode": "640522",
        "source": "民函〔2008〕178号（2008-06-20）；民政部年度变更情况转录 https://github.com/lizy14/division-changes/blob/master/descriptions/source-b/2008.txt",
    },
    {
        "id": "modern-supp-2009-maanshan-seat", "year": 2009,
        "title": "马鞍山市人民政府驻地由花山区迁至雨山区", "type": "驻地迁移",
        "province": "安徽省", "name": "马鞍山市", "code": "340500", "level": "prefecture",
        "beforeName": "马鞍山市", "beforeCode": "340500", "afterName": "马鞍山市", "afterCode": "340500",
        "source": "国函〔2008〕78号（2008-08-21）；民政部年度变更情况转录 https://github.com/lizy14/division-changes/blob/master/descriptions/source-b/2008.txt",
    },
    {
        "id": "modern-supp-2010-suixian", "year": 2010,
        "title": "调整曾都区并设立随县", "type": "撤销设立",
        "province": "湖北省", "name": "随县", "code": "421321", "level": "county",
        "beforeName": "曾都区", "beforeCode": "421303", "afterName": "随县", "afterCode": "421321",
        "source": "国函〔2009〕35号（2009-03-23）；民政部年度变更情况转录 https://github.com/lizy14/division-changes/blob/master/descriptions/source-b/2009.txt",
    },
    {
        "id": "modern-supp-2019-laiwu-prefecture",
        "year": 2019, "title": "撤销地级莱芜市，其所辖区域划归济南市", "type": "撤销设立",
        "province": "山东省", "name": "济南市", "code": "370100", "level": "prefecture",
        "beforeName": "莱芜市", "beforeCode": "371200",
        "afterName": "济南市", "afterCode": "370100",
        "source": (
            "国函〔2018〕163号（国务院，2018-12-26）；2019-01-06山东省人民政府公布；"
            "https://www.xinhuanet.com/politics/2019-01/09/c_1123965998.htm"
        ),
    },
    {
        "id": "modern-supp-2019-laiwu-laicheng",
        "year": 2019, "title": "原莱芜市莱城区改设济南市莱芜区", "type": "撤销设立",
        "province": "山东省", "name": "莱芜区", "code": "370116", "level": "county",
        "beforeName": "莱城区", "beforeCode": "371202",
        "afterName": "莱芜区", "afterCode": "370116",
        "source": (
            "国函〔2018〕163号（国务院，2018-12-26）；2019-01-06山东省人民政府公布；"
            "https://www.xinhuanet.com/politics/2019-01/09/c_1123965998.htm"
        ),
    },
    {
        "id": "modern-supp-2019-laiwu-gangcheng",
        "year": 2019, "title": "原莱芜市钢城区改设济南市钢城区", "type": "撤销设立",
        "province": "山东省", "name": "钢城区", "code": "370117", "level": "county",
        "beforeName": "钢城区", "beforeCode": "371203",
        "afterName": "钢城区", "afterCode": "370117",
        "source": (
            "国函〔2018〕163号（国务院，2018-12-26）；2019-01-06山东省人民政府公布；"
            "https://www.xinhuanet.com/politics/2019-01/09/c_1123965998.htm"
        ),
    },
    {
        "id": "modern-supp-2021-sansha",
        "year": 2021, "title": "三沙市设立西沙区、南沙区", "type": "设立",
        "province": "海南省", "name": "西沙区；南沙区", "code": "460302；460303",
        "level": "county", "beforeName": "", "beforeCode": "",
        "afterName": "西沙区；南沙区", "afterCode": "460302；460303",
        "source": (
            "民政部2020-04-18公告；"
            "https://www.zjsjw.gov.cn/shizhengzhaibao/202004/t20200419_2616234.shtml"
        ),
    },
    {
        "id": "modern-supp-2021-gongzhuling",
        "year": 2021, "title": "公主岭市由四平市代管改由长春市代管", "type": "代管调整",
        "province": "吉林省", "name": "公主岭市", "code": "220184", "level": "county",
        "beforeName": "公主岭市", "beforeCode": "220381",
        "afterName": "公主岭市", "afterCode": "220184",
        "source": "国函〔2020〕84号（国务院，2020-06-05）；http://xzqh.mca.gov.cn/description?dcpid=2020",
    },
    {
        "id": "modern-supp-2020-yichun-fenglin",
        "year": 2020, "title": "新青区、红星区、五营区合并设立丰林县", "type": "撤销设立",
        "province": "黑龙江省", "name": "丰林县", "code": "230724", "level": "county",
        "beforeName": "新青区；红星区；五营区", "beforeCode": "230707；230715；230710",
        "afterName": "丰林县", "afterCode": "230724",
        "source": "国函〔2019〕63号（国务院，2019-06-29）；http://xzqh.mca.gov.cn/description?dcpid=2019",
    },
    {
        "id": "modern-supp-2020-yichun-daqingshan",
        "year": 2020, "title": "撤销带岭区设立大箐山县", "type": "撤销设立",
        "province": "黑龙江省", "name": "大箐山县", "code": "230725", "level": "county",
        "beforeName": "带岭区", "beforeCode": "230713",
        "afterName": "大箐山县", "afterCode": "230725",
        "source": "国函〔2019〕63号（国务院，2019-06-29）；http://xzqh.mca.gov.cn/description?dcpid=2019",
    },
    {
        "id": "modern-supp-2020-yichun-nancha",
        "year": 2020, "title": "撤销南岔区设立南岔县", "type": "撤销设立",
        "province": "黑龙江省", "name": "南岔县", "code": "230726", "level": "county",
        "beforeName": "南岔区", "beforeCode": "230703",
        "afterName": "南岔县", "afterCode": "230726",
        "source": "国函〔2019〕63号（国务院，2019-06-29）；http://xzqh.mca.gov.cn/description?dcpid=2019",
    },
    {
        "id": "modern-supp-2020-yichun-yimei",
        "year": 2020, "title": "乌马河区、伊春区、美溪区合并设立伊美区", "type": "撤销设立",
        "province": "黑龙江省", "name": "伊美区", "code": "230717", "level": "county",
        "beforeName": "乌马河区；伊春区；美溪区", "beforeCode": "230711；230702；230708",
        "afterName": "伊美区", "afterCode": "230717",
        "source": "国函〔2019〕63号（国务院，2019-06-29）；http://xzqh.mca.gov.cn/description?dcpid=2019",
    },
    {
        "id": "modern-supp-2020-yichun-wucui",
        "year": 2020, "title": "翠峦区改设乌翠区", "type": "撤销设立",
        "province": "黑龙江省", "name": "乌翠区", "code": "230718", "level": "county",
        "beforeName": "翠峦区", "beforeCode": "230706",
        "afterName": "乌翠区", "afterCode": "230718",
        "source": "国函〔2019〕63号（国务院，2019-06-29）；http://xzqh.mca.gov.cn/description?dcpid=2019",
    },
    {
        "id": "modern-supp-2020-yichun-youhao",
        "year": 2020, "title": "友好区、上甘岭区合并设立新的友好区", "type": "撤销设立",
        "province": "黑龙江省", "name": "友好区", "code": "230719", "level": "county",
        "beforeName": "友好区；上甘岭区", "beforeCode": "230704；230716",
        "afterName": "友好区", "afterCode": "230719",
        "source": "国函〔2019〕63号（国务院，2019-06-29）；http://xzqh.mca.gov.cn/description?dcpid=2019",
    },
    {
        "id": "modern-supp-2020-yichun-jinlin",
        "year": 2020, "title": "西林区、金山屯区合并设立金林区", "type": "撤销设立",
        "province": "黑龙江省", "name": "金林区", "code": "230751", "level": "county",
        "beforeName": "西林区；金山屯区", "beforeCode": "230705；230709",
        "afterName": "金林区", "afterCode": "230751",
        "source": "国函〔2019〕63号（国务院，2019-06-29）；http://xzqh.mca.gov.cn/description?dcpid=2019",
    },
    {
        "id": "modern-supp-2022-xinxing",
        "year": 2022, "title": "设立自治区直辖县级新星市", "type": "设立",
        "province": "新疆维吾尔自治区", "name": "新星市", "code": "659011", "level": "county",
        "beforeName": "", "beforeCode": "",
        "afterName": "新星市", "afterCode": "659011",
        "source": "国函〔2021〕7号（国务院，2021）；http://xzqh.mca.gov.cn/description?dcpid=2021",
    },
    {
        "id": "modern-supp-2026-tumxuk-2025",
        "year": 2026, "title": "疏勒、疏附、英吉沙、叶城、巴楚部分区域划归图木舒克市",
        "type": "划转", "province": "新疆维吾尔自治区", "name": "图木舒克市", "code": "659003",
        "level": "county",
        "beforeName": "疏勒县；疏附县；英吉沙县；叶城县；巴楚县",
        "beforeCode": "653122；653121；653123；653126；653130",
        "afterName": "图木舒克市", "afterCode": "659003",
        "source": (
            "第三师图木舒克市民政局2025-07-15公告（区划地名网转录）；"
            "https://www.xzqh.org/show/china/2025/65/659003.html"
        ),
    },
]


def first_snapshot(indexes: dict[int, YearIndex], row: dict[str, Any], event_year: int) -> int:
    candidate = int(text(row.get("snapshot_year")) or 0)
    if candidate <= 0:
        candidate = event_year + 1
    # A documented correction can pin the reviewed snapshot year.
    correction = CORRECTIONS.get(text(row.get("event_id")), {})
    if correction.get("year"):
        return int(correction["year"])
    return candidate


def infer_old_new(row: dict[str, Any]) -> tuple[list[str], list[str], list[tuple[str, str]], list[tuple[str, str]]]:
    method = clean(row.get("method_text"))
    old_text = text(row.get("old_unit"))
    new_text = text(row.get("new_unit"))
    old_pairs = explicit_pairs(old_text + " " + method)
    new_pairs = explicit_pairs(new_text + " " + method)
    old_names = split_units(old_text)
    new_names = split_units(new_text)
    # Recover rows whose name columns were lost in transcription.
    if not old_names:
        match = re.search(r"撤销(.+?)(?:[，,；;。]|\s*设立|\s*改设)", method)
        if match:
            old_names = split_units(match.group(1))
    if not new_names:
        match = re.search(r"设立(?:新的)?(.+?)(?:[，,；;。]|以原|，其|$)", method)
        if match:
            new_names = split_units(match.group(1))
    if not old_names:
        match = re.search(r"将(.+?)(?:的)?(?:部分)?(?:区域)?划归", method)
        if match:
            old_names = split_units(match.group(1))
    if not new_names:
        match = re.search(r"划归(.+?)(?:管辖|$)", method)
        if match:
            new_names = split_units(match.group(1))
    return old_names, new_names, old_pairs, new_pairs


def build_item(
    row: dict[str, Any],
    indexes: dict[int, YearIndex],
) -> dict[str, Any] | None:
    event_id = text(row.get("event_id"))
    correction = CORRECTIONS.get(event_id, {})
    if correction.get("drop"):
        return None
    event_year = int(text(row.get("year")) or 0)
    if not (2000 <= event_year <= 2026):
        return None

    level = text(row.get("level")) or "county"
    province = province_of(text(row.get("region")), text(row.get("method_text")))
    old_names, new_names, old_pairs, new_pairs = infer_old_new(row)

    if correction.get("province"):
        province = correction["province"]
    if correction.get("beforeName") is not None:
        old_names = split_units(correction["beforeName"])
    if correction.get("afterName") is not None:
        new_names = split_units(correction["afterName"])
    if not old_names and not new_names:
        return None

    default_year = first_snapshot(indexes, row, event_year)
    snapshot = detect_snapshot(
        indexes, event_year, old_names, new_names,
        join_codes(correction.get("beforeCode", "")),
        join_codes(correction.get("afterCode", "")),
        level, province, default_year,
    )
    if correction.get("year"):
        snapshot = int(correction["year"])
    if snapshot < 2000 or snapshot > 2026:
        return None
    # Never invent a T2027 state: 2026 events without a 2026 object are dropped.
    if event_year >= 2026 and snapshot > 2026:
        return None

    if correction.get("beforeCode") is not None:
        before_codes = join_codes(correction["beforeCode"])
    else:
        before_codes = resolve_codes(indexes, old_names, snapshot - 1, level, province, old_pairs)
    if correction.get("afterCode") is not None:
        after_codes = join_codes(correction["afterCode"])
    else:
        after_codes = resolve_codes(indexes, new_names, snapshot, level, province, new_pairs, prefer_last=True)

    # A partial list cannot be aligned to names; leave it empty rather than
    # publish a misleading positional association.
    def aligned_codes(names: list[str], codes: list[str]) -> str:
        if len(names) != len(codes) or not all(codes):
            return ""
        return "；".join(codes)

    before_code = aligned_codes(old_names, before_codes)
    after_code = aligned_codes(new_names, after_codes)

    # Canonicalize a qualified name only if its code and full name resolve to
    # one record in the correct snapshot and province. Never alter composites.
    def canonical_names(names: list[str], codes: list[str], year: int) -> list[str]:
        if len(names) != 1 or len(codes) != 1 or not codes[0]:
            return names
        record = lookup(indexes, names[0], codes[0], year, level, province)
        return [text(record.get("name"))] if record else names

    old_names = canonical_names(old_names, before_codes, snapshot - 1)
    new_names = canonical_names(new_names, after_codes, snapshot)

    if not province:
        for name, code in zip(old_names + new_names, before_codes + after_codes):
            record = lookup(indexes, name, code, snapshot, level, None)
            if record:
                province = text(record.get("provinceName"))
                break
    if not province:
        for code in before_codes + after_codes:
            if re.fullmatch(r"\d{6}", code or ""):
                province = PROVINCE_BY_CODE.get(code[:2] + "0000", "")
                if province:
                    break

    if not province:
        return None

    if level not in LEVEL_ORDER:
        level = "county"

    event_type = TYPE_ALIASES.get(text(row.get("event_type")), text(row.get("event_type")) or "调整")
    if old_names and new_names and old_names == new_names:
        event_type = "调整" if before_code == after_code else "撤销设立"
    elif old_names and not new_names:
        event_type = "撤销"
    elif new_names and not old_names:
        event_type = "设立"
    elif old_names and new_names and before_code and before_code == after_code and old_names != new_names:
        event_type = "更名"

    title = correction.get("title") or clean(row.get("method_text"))
    if "同上" in title or title.count("；") >= 5:
        title = f"{joined(old_names) or '无'}→{joined(new_names) or '无'}（{event_type}）"
    title = CODE_RE.sub("", title)
    title = re.sub(r"\s+", " ", title)
    title = re.sub(r"\s*[|｜]\s*", "；", title)
    title = re.sub(r"[；;]{2,}", "；", title).strip("；;，,。 ")
    if not title or len(title) < 4:
        title = f"{joined(old_names) or '无'}→{joined(new_names) or '无'}（{event_type}）"
    if len(title) > 180:
        title = title[:178].rstrip("，,；;。 ") + "…"

    doc = text(row.get("approval_no_norm"))
    if not doc:
        docs = extract_docs(row.get("method_text")) or extract_docs(row.get("source_quote"))
        doc = docs[0] if docs else ""
    if not doc:
        for name in new_names + old_names:
            if name in DOC_BY_AFTER:
                doc = DOC_BY_AFTER[name]
                break

    issuer = text(row.get("issuer"))
    if not issuer and doc:
        if doc.startswith("国函"):
            issuer = "国务院"
        elif doc.startswith("民函"):
            issuer = "民政部"
    date = clean(row.get("approval_date"))
    date = re.sub(r"(\d{4})年", r"\1-", date)
    date = date.replace("月", "-").replace("日", "")
    date = re.sub(r"[；;].*$", "", date).strip(" -")
    if not re.fullmatch(r"\d{4}(?:-\d{1,2})?(?:-\d{1,2})?", date):
        date = ""

    url = text(row.get("official_url"))
    if not re.match(r"https?://", url):
        url = ""

    if correction.get("source"):
        source = correction["source"]
    else:
        pieces: list[str] = []
        if doc:
            pieces.append(doc)
            if issuer:
                pieces[-1] += f"（{issuer}" + (f"，{date}" if date else "") + "）"
        else:
            pieces.append(f"民政部《{event_year}年县级以上行政区划变更情况》")
        if not url:
            url = f"http://xzqh.mca.gov.cn/description?dcpid={event_year}"
        pieces.append(url)
        source = "；".join(pieces)

    # Public whitelist: never allow a filesystem path into the output.
    source = re.sub(r"(?<![A-Za-z])[A-Za-z]:[\\/][^\s；;]*", "", source)
    source = re.sub(r"(?:CTAmap/[^\s；;]*|[\w.-]+\.(?:md|csv|json|tsv|xlsx|gpkg))", "", source)
    source = re.sub(r"\s+", " ", source).strip("；;，, ")

    item = {
        "id": f"modern-{event_id}" if event_id else "modern-" + hashlib.sha256(
            f"{snapshot}|{title}|{before_code}|{after_code}".encode("utf-8")
        ).hexdigest()[:16],
        "year": int(snapshot),
        "title": title,
        "type": event_type,
        "province": province,
        "name": joined(new_names) or joined(old_names),
        "code": after_code or before_code,
        "level": level,
        "source": source,
        "beforeName": joined(old_names),
        "beforeCode": before_code,
        "afterName": joined(new_names),
        "afterCode": after_code,
    }
    return item


def dedupe(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, ...]] = set()
    result: list[dict[str, Any]] = []
    for item in items:
        key = (
            item["year"], item["level"], item["beforeCode"], item["afterCode"],
            item["beforeName"], item["afterName"],
        )
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def validate(items: list[dict[str, Any]], indexes: dict[int, YearIndex] | None = None) -> None:
    required = {
        "id", "year", "title", "type", "province", "name", "code", "level",
        "source", "beforeName", "beforeCode", "afterName", "afterCode",
    }
    ids: set[str] = set()
    for index, item in enumerate(items):
        if set(item) != required:
            raise ValueError(f"item {index} key set mismatch: {sorted(set(item) ^ required)}")
        if not isinstance(item["year"], int) or not (2000 <= item["year"] <= 2026):
            raise ValueError(f"item {index} bad year: {item['year']!r}")
        if item["level"] not in LEVEL_ORDER:
            raise ValueError(f"item {index} bad level: {item['level']}")
        if item["id"] in ids:
            raise ValueError(f"duplicate id: {item['id']}")
        ids.add(item["id"])
        for field in ("beforeCode", "afterCode", "code"):
            value = item[field]
            if value and not re.fullmatch(r"\d{6}(?:；\d{6})*", value):
                raise ValueError(f"item {index} bad {field}: {value}")
        for field in ("beforeCode", "afterCode"):
            first_code = item[field][:6] if item[field] else ""
            if first_code:
                expected = PROVINCE_BY_CODE.get(first_code[:2] + "0000")
                if expected and item["province"] != expected:
                    raise ValueError(
                        f"item {index} province/code mismatch: {item['province']} vs {first_code}"
                    )
        for side, year in (("before", item["year"] - 1), ("after", item["year"])):
            names = item[side + "Name"].split("；") if item[side + "Name"] else []
            codes = item[side + "Code"].split("；") if item[side + "Code"] else []
            if codes and len(names) != len(codes):
                raise ValueError(f"{item['id']} {side}: names and codes are not aligned")
            if indexes and year in indexes and len(names) > 1:
                for name, code in zip(names, codes):
                    candidates = [r for r in indexes[year].by_code.get(code, [])
                                  if text(r.get("provinceName")) == item["province"]
                                  and text(r.get("level")) == item["level"]]
                    if len(candidates) == 1 and not name.endswith(text(candidates[0].get("name"))):
                        raise ValueError(f"{item['id']} {side}: {name} does not match {code}")
        if re.search(r"(?<![A-Za-z])[A-Za-z]:[\\/]|CTAmap/|\.md\b", item["source"]):
            raise ValueError(f"item {index} source leaks a path: {item['source']}")
        if "http://" not in item["source"] and "https://" not in item["source"]:
            raise ValueError(f"item {index} source has no public URL: {item['source']}")


def write_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="change_events_v2.csv path; required unless CTAMAP_MODERN_BASELINE is set",
    )
    parser.add_argument(
        "--search-root",
        type=Path,
        default=Path(os.environ.get("CTAMAP_MODERN_SEARCH_ROOT", str(DEFAULT_SEARCH_ROOT))),
        help="directory of YYYY/search.json packages",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(os.environ.get("CTAMAP_MODERN_OUTPUT", str(DEFAULT_OUTPUT))),
        help="output JSON path",
    )
    args = parser.parse_args(argv)
    if args.baseline is None:
        env_baseline = os.environ.get("CTAMAP_MODERN_BASELINE", "").strip()
        if not env_baseline:
            parser.error("--baseline is required (or set CTAMAP_MODERN_BASELINE); machine paths are not hard-coded")
        args.baseline = Path(env_baseline)

    if not args.baseline.is_file():
        raise SystemExit(f"baseline not found: {args.baseline}")
    if not args.search_root.is_dir():
        raise SystemExit(f"search packages not found: {args.search_root}")

    indexes = load_indexes(args.search_root)
    if not indexes:
        raise SystemExit("no YYYY/search.json packages found")

    with args.baseline.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))

    items: list[dict[str, Any]] = []
    skipped: Counter[str] = Counter()
    for row in rows:
        try:
            item = build_item(row, indexes)
        except (ValueError, KeyError) as exc:
            skipped[f"error:{exc}"] += 1
            continue
        if item is None:
            skipped[text(row.get("event_id")) or "unknown"] += 1
            continue
        items.append(item)

    for supplement in SUPPLEMENTS:
        item = dict(supplement)
        item["year"] = int(item["year"])
        for key in ("beforeCode", "afterCode", "code"):
            item[key] = joined(join_codes(item.get(key, "")))
        items.append(item)

    items = dedupe(items)
    order = (
        "id", "year", "title", "type", "province", "name", "code", "level", "source",
        "beforeName", "beforeCode", "afterName", "afterCode",
    )
    items = [{key: item[key] for key in order} for item in items]
    items.sort(key=lambda i: (
        int(i["year"]), LEVEL_ORDER.get(i["level"], 9),
        i["province"], i["name"], i["id"],
    ))
    validate(items, indexes)
    write_atomic(args.output, items)

    by_year = Counter(int(i["year"]) for i in items)
    print(f"wrote {len(items)} events -> {args.output}")
    print("by year:", " ".join(f"{y}:{by_year[y]}" for y in sorted(by_year)))
    if skipped:
        print("skipped:", dict(skipped.most_common(8)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
