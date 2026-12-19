#!/usr/bin/env python3
"""Bind each side of a boundary-change event to a unique yearly search record.

Input files under runtime/changes default to early.json, modern.json and the
optional supplement.json.  Every event is an object whose `year` is the year
*after* the change.  `before` is therefore looked up only in year - 1, and
`after` only in year.  No neighbouring year is substituted when an index is
missing.

A side is bound only when all of its supplied identity fields match exactly
and exactly one search record remains.  When no record or more than one record
matches, the side is left as JSON null; the script never picks a first match.
An optional --verified-links JSON array can document independently verified
code discrepancies. Each entry must contain eventId, side, year, eventCode,
featureId, and evidence. For these entries the named feature must still match
the exact side name, province, level and year, and must be unique. Evidence is
an operator-provided citation or audit reference, not automatically verified.
Original event objects are copied without modification except for adding the
two derived keys. The output is written atomically.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

REQUIRED_SEARCH_FIELDS = (
    "featureId",
    "year",
    "level",
    "provinceCode",
    "name",
    "code",
)
REQUIRED_EVENT_FILES = ("early.json", "modern.json")
OPTIONAL_EVENT_FILES = ("supplement.json",)
# Only used when a sparse yearly index has provinceCode but no provinceName or
# province-level row from which to learn the label/code pairing.
STANDARD_PROVINCE_CODES = {
    "北京市": "110000",
    "天津市": "120000",
    "河北省": "130000",
    "山西省": "140000",
    "内蒙古自治区": "150000",
    "辽宁省": "210000",
    "吉林省": "220000",
    "黑龙江省": "230000",
    "上海市": "310000",
    "江苏省": "320000",
    "浙江省": "330000",
    "安徽省": "340000",
    "福建省": "350000",
    "江西省": "360000",
    "山东省": "370000",
    "河南省": "410000",
    "湖北省": "420000",
    "湖南省": "430000",
    "广东省": "440000",
    "广西壮族自治区": "450000",
    "海南省": "460000",
    "重庆市": "500000",
    "四川省": "510000",
    "贵州省": "520000",
    "云南省": "530000",
    "西藏自治区": "540000",
    "陕西省": "610000",
    "甘肃省": "620000",
    "青海省": "630000",
    "宁夏回族自治区": "640000",
    "新疆维吾尔自治区": "650000",
    "台湾省": "710000",
    "香港特别行政区": "810000",
    "澳门特别行政区": "820000",
}


def as_text(value: Any) -> str | None:
    """Return a trimmed non-empty string, accepting integral codes too."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        return value or None
    if isinstance(value, int):
        return str(value)
    return None


def as_year(value: Any) -> int | None:
    """Parse a four-digit year without accepting booleans or fractions."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        year = value
    elif isinstance(value, str) and re.fullmatch(r"\d{4}", value.strip()):
        year = int(value.strip())
    else:
        return None
    return year if 1 <= year <= 9999 else None


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8-sig") as handle:
        return json.load(handle)


def load_events(path: Path) -> list[dict[str, Any]]:
    raw = read_json(path)
    if isinstance(raw, dict) and "events" in raw:
        raw = raw["events"]
    if not isinstance(raw, list):
        raise ValueError(f"{path}: expected a JSON array of event objects")
    for index, event in enumerate(raw):
        if not isinstance(event, dict):
            raise ValueError(f"{path}: event at index {index} is not an object")
    return raw


class YearIndex:
    """Search records for one exact year, indexed for conservative lookup."""

    def __init__(self, year: int, records: list[dict[str, Any]]):
        self.year = year
        self.by_code: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.feature_id_counts: Counter[str] = Counter()
        self.province_codes_by_label: dict[str, set[str]] = defaultdict(set)

        for record in records:
            if not isinstance(record, dict):
                continue
            if as_text(record.get("featureId")) is None:
                continue
            if as_year(record.get("year")) != year:
                continue
            if any(field not in record for field in REQUIRED_SEARCH_FIELDS):
                continue

            self.feature_id_counts[as_text(record.get("featureId"))] += 1
            code = as_text(record.get("code"))
            name = as_text(record.get("name"))
            if code is not None:
                self.by_code[code].append(record)
            if name is not None:
                self.by_name[name].append(record)

            province_code = as_text(record.get("provinceCode"))
            province_name = as_text(record.get("provinceName"))
            if province_code and province_name:
                self.province_codes_by_label[province_name].add(province_code)
            record_level = as_text(record.get("level"))
            if record_level and record_level.lower() == "province":
                own_code = code or province_code
                if own_code:
                    for label in (name, province_code, province_name):
                        if label:
                            self.province_codes_by_label[label].add(own_code)


class PackageRepository:
    """Lazy cache for runtime/cloud-release/packages/YYYY/search.json."""

    def __init__(self, packages_dir: Path):
        self.packages_dir = packages_dir
        self._cache: dict[int, YearIndex | None] = {}

    def get(self, year: int) -> YearIndex | None:
        if year in self._cache:
            return self._cache[year]

        path = self.packages_dir / f"{year:04d}" / "search.json"
        if not path.is_file():
            self._cache[year] = None
            return None

        try:
            raw = read_json(path)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}: invalid JSON: {exc}") from exc

        if isinstance(raw, dict):
            if "results" not in raw:
                raise ValueError(f"{path}: expected an array or an object with 'results'")
            records = raw["results"]
        else:
            records = raw
        if not isinstance(records, list):
            raise ValueError(f"{path}: expected 'results' to be an array")

        index = YearIndex(year, records)
        self._cache[year] = index
        return index


def match_division(
    index: YearIndex,
    name: str | None,
    code: str | None,
    level: str | None,
    province: str | None,
    feature_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Return (unique record, None) or (None, unbound reason)."""
    if name is None and code is None:
        return None, "missing_identity"

    # Start with a single indexed field, then enforce every other supplied
    # field as a hard constraint.  Never fall back to a looser query when a
    # supplied field conflicts: that would turn an inconsistent event into a
    # guess.
    if code is not None:
        pool = index.by_code.get(code, ())
    else:
        pool = index.by_name.get(name, ())

    province_targets: set[str] | None = None
    if province is not None:
        if re.fullmatch(r"\d{6}", province):
            province_targets = {province}
        else:
            province_targets = set(index.province_codes_by_label.get(province, ()))
            if not province_targets and province in STANDARD_PROVINCE_CODES:
                province_targets = {STANDARD_PROVINCE_CODES[province]}

    candidates: list[dict[str, Any]] = []
    for record in pool:
        if feature_id is not None and as_text(record.get("featureId")) != feature_id:
            continue
        if name is not None and as_text(record.get("name")) != name:
            continue
        if code is not None and as_text(record.get("code")) != code:
            continue
        if level is not None:
            record_level = as_text(record.get("level"))
            if record_level is None or record_level.lower() != level:
                continue
        if province is not None:
            record_province_code = as_text(record.get("provinceCode"))
            record_province_name = as_text(record.get("provinceName"))
            if province_targets:
                if record_province_code not in province_targets:
                    continue
            elif province not in (record_province_code, record_province_name):
                continue
        candidates.append(record)

    if not candidates:
        return None, "no_match"
    if len(candidates) != 1:
        return None, "ambiguous"
    return candidates[0], None


def load_verified_links(path: Path, events: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """Load explicit, operator-audited event-side references; reject stale entries."""
    raw = read_json(path)
    if not isinstance(raw, list):
        raise ValueError(f"{path}: expected an array of verified link entries")
    event_ids = Counter(as_text(event.get("id")) for event in events)
    links: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError(f"{path}: verified link must be an object")
        event_id = as_text(entry.get("eventId"))
        side = as_text(entry.get("side"))
        if not event_id or side not in ("before", "after"):
            raise ValueError(f"{path}: invalid eventId or side")
        key = (event_id, side)
        if key in links or event_ids[event_id] != 1:
            raise ValueError(f"{path}: duplicate link or missing/non-unique event {key}")
        if (as_year(entry.get("year")) is None or
                not as_text(entry.get("eventCode")) or
                not as_text(entry.get("featureId")) or
                not isinstance(entry.get("evidence"), str) or
                not entry["evidence"].strip()):
            raise ValueError(f"{path}: incomplete verified link {key}")
        links[key] = entry
    return links


def link_events(
    events: list[dict[str, Any]], packages_dir: Path,
    verified_links: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Add before/after bindings to copies of events and return statistics."""
    repository = PackageRepository(packages_dir)
    linked_events: list[dict[str, Any]] = []
    reasons: dict[str, Counter[str]] = {"before": Counter(), "after": Counter()}
    bound = {"before": 0, "after": 0, "both": 0}
    unbound_either = 0
    verified_links = verified_links or {}
    verified_used = 0
    processed_links: set[tuple[str, str]] = set()

    for event in events:
        result = copy.deepcopy(event)
        year = as_year(event.get("year"))
        level = as_text(event.get("level"))
        if level is not None:
            level = level.lower()
        province = as_text(event.get("province"))

        side_matches: dict[str, dict[str, Any] | None] = {}
        for side, target_year, name_key, code_key in (
            ("before", year - 1 if year is not None else None, "beforeName", "beforeCode"),
            ("after", year, "afterName", "afterCode"),
        ):
            name = as_text(event.get(name_key))
            code = as_text(event.get(code_key))
            record = None
            reason = None
            index = None

            if target_year is None or not (1 <= target_year <= 9999):
                reason = "invalid_year"
            else:
                index = repository.get(target_year)
                if index is None:
                    reason = "missing_package"
                else:
                    # The event's province may name the successor in a merger
                    # or rename. Only waive that constraint for a province-level
                    # predecessor identified by BOTH its own name and code.
                    side_province = province
                    if side == "before" and level == "province" and name and code:
                        side_province = None
                    record, reason = match_division(
                        index, name, code, level, side_province
                    )

            key = (as_text(event.get("id")), side)
            verified = verified_links.get(key)
            if verified is not None:
                processed_links.add(key)
                # This escape hatch covers only an independently documented
                # code discrepancy for the same named division. It never
                # fills a missing side or bypasses province/level constraints.
                if index is None:
                    raise ValueError(f"verified link {key}: target year package unavailable")
                if (not name or not code or not level or not province or
                        as_year(verified.get("year")) != target_year or
                        as_text(verified.get("eventCode")) != code or record is not None):
                    raise ValueError(f"verified link {key}: stale or incomplete event identity")
                feature_id = as_text(verified.get("featureId"))
                candidate, candidate_reason = match_division(
                    index, name, None, level, province, feature_id=feature_id
                )
                if (not feature_id or index.feature_id_counts[feature_id] != 1 or
                        candidate_reason is not None or candidate is None or
                        not as_text(candidate.get("code")) or
                        as_text(candidate.get("code")) == code):
                    raise ValueError(f"verified link {key}: feature not uniquely compatible with code discrepancy")
                record, reason = candidate, None
                verified_used += 1

            side_matches[side] = record
            if record is None:
                reasons[side][reason or "no_match"] += 1
            else:
                bound[side] += 1

        result["before"] = side_matches["before"]
        result["after"] = side_matches["after"]
        if result["before"] is not None and result["after"] is not None:
            bound["both"] += 1
        if result["before"] is None or result["after"] is None:
            unbound_either += 1
        linked_events.append(result)

    if set(verified_links) != processed_links:
        raise ValueError("some verified links were not used; check event identifiers and sides")
    total = len(linked_events)
    stats = {
        "total": total,
        "verified_code_discrepancies": verified_used,
        "bound": bound,
        "unbound": {
            "before": total - bound["before"],
            "after": total - bound["after"],
            "either": unbound_either,
        },
        "reasons": {
            side: dict(sorted(counter.items())) for side, counter in reasons.items()
        },
    }
    return linked_events, stats


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, separators=(",", ":"))
            handle.write("\n")
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    project_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Link change events to exact yearly search records."
    )
    parser.add_argument(
        "--changes-dir",
        type=Path,
        default=project_root / "runtime" / "changes",
        help="directory containing early.json, modern.json and optional supplement.json",
    )
    parser.add_argument(
        "--packages-dir",
        type=Path,
        default=project_root / "runtime" / "cloud-release" / "packages",
        help="root of YYYY/search.json packages",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=project_root / "public" / "changes" / "index.json",
        help="output JSON path",
    )
    parser.add_argument(
        "--verified-links", type=Path,
        help="optional JSON array of independently verified code discrepancies",
    )
    parser.add_argument(
        "--require-mapped", action="store_true",
        help="output only events with at least one bound side; save the rest separately",
    )
    parser.add_argument(
        "--unlocated-output", type=Path,
        default=project_root / "runtime" / "changes" / "unlocated.json",
        help="destination for events with neither side bound in --require-mapped mode",
    )
    parser.add_argument(
        "--apply-reviewed-corrections",
        action="store_true",
        help="apply the reviewed raw-event corrections before linking (release build opt-in)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    changes_dir: Path = args.changes_dir
    packages_dir: Path = args.packages_dir
    output_path: Path = args.output

    if not packages_dir.is_dir():
        raise FileNotFoundError(f"packages directory not found: {packages_dir}")

    event_files = [changes_dir / name for name in REQUIRED_EVENT_FILES]
    for path in event_files:
        if not path.is_file():
            raise FileNotFoundError(f"required change file not found: {path}")

    for name in OPTIONAL_EVENT_FILES:
        optional_path = changes_dir / name
        if optional_path.is_file():
            event_files.append(optional_path)

    corrections = None
    if args.apply_reviewed_corrections:
        # Reuse the already reviewed r12b rules without importing on the generic CLI.
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "link_changes_reviewed_corrections",
            Path(__file__).with_name("change_index_corrections.py"),
        )
        if spec is None or spec.loader is None:
            raise ValueError("cannot load reviewed change corrections")
        corrections = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(corrections)
    events: list[dict[str, Any]] = []
    for path in event_files:
        rows = load_events(path)
        if corrections is not None and path.name == "early.json":
            rows, _ = corrections.apply_raw_event_corrections(rows)
        elif corrections is not None and path.name == "modern.json":
            rows, _ = corrections.apply_modern_event_corrections(rows)
        events.extend(rows)

    protected = {path.resolve() for path in event_files}
    if args.verified_links:
        protected.add(args.verified_links.resolve())
    destinations = [output_path]
    if args.require_mapped:
        destinations.append(args.unlocated_output)
    resolved_destinations = [path.resolve() for path in destinations]
    if len(set(resolved_destinations)) != len(resolved_destinations) or any(
        path in protected for path in resolved_destinations
    ):
        raise ValueError("outputs must be distinct and cannot overwrite input files")

    verified_links = load_verified_links(args.verified_links, events) if args.verified_links else {}
    linked_events, stats = link_events(events, packages_dir, verified_links)
    if args.require_mapped:
        unlocated = [event for event in linked_events if event["before"] is None and event["after"] is None]
        mapped = [event for event in linked_events if event["before"] is not None or event["after"] is not None]
        if corrections is not None:
            mapped_ids = [event.get("id") for event in mapped]
            for target in (corrections.ID_1973, corrections.ID_1984, corrections.ID_MODERN):
                if mapped_ids.count(target) != 1:
                    raise ValueError(f"reviewed corrected event not uniquely mapped: {target}")
        write_json_atomic(args.unlocated_output, unlocated)
        write_json_atomic(output_path, mapped)
        stats["published"] = len(mapped)
        stats["unlocated"] = len(unlocated)
    else:
        write_json_atomic(output_path, linked_events)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
