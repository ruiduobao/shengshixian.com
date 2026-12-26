#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build the public region-event query index from the published change index.

Input (read-only, explicit path):
  * ``--changes-index``: the already published ``changes/index.json``
    (a flat JSON array of documented events; each item has exactly
    ``id, year, title, type, province, name, code, level, source,
    beforeName, beforeCode, afterName, afterCode, before, after``).

This builder never invents an event, never derives a historical code from a
modern code, and never chooses a "first" candidate when a side is unbound.  It
only re-groups already published rows into a bounded-lookup index so a Worker
can answer a region query without downloading 78 yearly packages.

Output layout (content addressed by the source bytes):
  ``<out>/v1/index.json``          directory + selectors + coverage + shard pins
  ``<out>/v1/shards/NN.json``      ``{"schema":..,"rows":[<event row>...]}``

Selectors are global ordinals into a single deterministic event order
(sorted by ``(year, id)``), so a shard range is year-monotone and a year filter
prunes shards without reading them.

Honesty rules enforced here (build fails closed otherwise):
  * An event whose ``before``/``after`` is not a complete public search record
    stays ``null``; no identity is synthesized from name/code similarity.
  * ``provinceCode`` is only copied from a bound side's ``provinceCode`` (or a
    six digit ``province`` value); otherwise it is ``null`` and the row records
    ``provinceCodeSource = "unstated"``.  It is never guessed from a name.
  * ``date`` is never parsed out of free text; ``when`` reports the snapshot
    basis only.
  * No absolute filesystem path, no internal hash/source-row field, no
    credential-like text may reach the public index.

Usage (paths are explicit; nothing is written outside ``--out``):
  python -B -X utf8 tools/build_region_event_index.py \
      --changes-index <published changes/index.json> \
      --out <dir>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "ctamap.region-event-index.v1"
SHARD_SCHEMA = "ctamap.region-event-shard.v1"
ROW_SCHEMA = "ctamap.region-event.v1"
INDEX_VERSION_PREFIX = "v1"
SHARD_SIZE = 256
MAX_SOURCE_BYTES = 32 * 1024 * 1024
LEVELS = ("province", "prefecture", "county")
PUBLIC_SIDE_FIELDS = ("featureId", "code", "name", "level", "provinceCode", "provinceName", "year", "kind")
CODE_RE = re.compile(r"^[0-9]{6}$")
YEAR_RE = re.compile(r"^[0-9]{4}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# Public rejection patterns: internal paths / internal bookkeeping / secrets.
PRIVATE_PATH_RE = re.compile(
    r"(?i)(?:(?<![\w.])/(?:home|Users|root|mnt|private|var/folders)/|"
    r"source_keys|source_file|source_row|review_state|sha256|"
    r"authorization|api[_-]?key|access[_-]?token|password|bearer\s)"
)
DRIVE_PATH_RE = re.compile(r"(?i)(?<![A-Za-z0-9])[A-Za-z]:[\\/]")


class BuildError(Exception):
    """Build failure with a stable, path-free code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def canonical_json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=False).encode("utf-8")


def read_source(path: Path) -> tuple[bytes, list]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise BuildError("source_missing", "changes index is unreadable") from exc
    if not raw:
        raise BuildError("source_empty", "changes index is empty")
    if len(raw) > MAX_SOURCE_BYTES:
        raise BuildError("source_too_large", "changes index exceeds the 32MB bound")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BuildError("source_invalid", "changes index is not UTF-8 JSON") from exc
    if not isinstance(doc, list):
        raise BuildError("source_invalid", "changes index must be a JSON array of events")
    return raw, doc


def scrub(value: str) -> str:
    """Reject (never rewrite) text that would leak internal machinery."""
    if PRIVATE_PATH_RE.search(value) or DRIVE_PATH_RE.search(value):
        raise BuildError("source_leak", "published event text contains a private field or path")
    return value


def text_of(item: dict, field: str) -> str:
    value = item.get(field)
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise BuildError("source_invalid", f"event field {field} has an unsupported type")
    return scrub(str(value))


def normalize_side(raw, event_year: int, side: str):
    """Accept only a complete published search record; never synthesize one."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise BuildError("source_invalid", f"event {side} is not an object or null")
    for field in PUBLIC_SIDE_FIELDS:
        if field not in raw:
            return None
    feature_id = raw.get("featureId")
    if not isinstance(feature_id, str) or not feature_id or len(feature_id) > 256:
        return None
    level = raw.get("level")
    if not isinstance(level, str) or level not in LEVELS:
        return None
    code = raw.get("code")
    if not isinstance(code, str) or len(code) > 256:
        return None
    year = raw.get("year")
    if isinstance(year, bool) or not isinstance(year, int):
        return None
    expected_year = event_year - 1 if side == "before" else event_year
    if year != expected_year:
        # A side pinned to the wrong snapshot year is not a usable identity.
        return None
    province_code = raw.get("provinceCode")
    if not isinstance(province_code, str) or len(province_code) > 256:
        return None
    province_name = raw.get("provinceName")
    if not isinstance(province_name, str) or len(province_name) > 256:
        return None
    kind = raw.get("kind")
    if kind is not None and (not isinstance(kind, str) or len(kind) > 256):
        return None
    for value in (code, raw.get("name"), province_code, province_name, kind):
        if isinstance(value, str) and value:
            scrub(value)
    name = raw.get("name")
    if not isinstance(name, str) or not name:
        return None
    return {
        "featureId": feature_id,
        "code": code,
        "name": name,
        "level": level,
        "provinceCode": province_code,
        "provinceName": province_name,
        "year": year,
        "kind": kind if isinstance(kind, str) else None,
    }


def build_row(item: dict, ordinal: int) -> dict:
    if not isinstance(item, dict):
        raise BuildError("source_invalid", "event row is not an object")
    event_id = item.get("id")
    if not isinstance(event_id, str) or not event_id or len(event_id) > 120:
        raise BuildError("source_invalid", "event id is missing or invalid")
    scrub(event_id)
    year = item.get("year")
    if isinstance(year, bool) or not isinstance(year, int) or not (1949 <= year <= 2026):
        raise BuildError("source_invalid", "event year is out of range")
    level = item.get("level")
    if not isinstance(level, str) or level not in LEVELS:
        raise BuildError("source_invalid", "event level is invalid")
    subject_code = text_of(item, "code")
    province = text_of(item, "province")
    before = normalize_side(item.get("before"), year, "before")
    after = normalize_side(item.get("after"), year, "after")

    # provinceCode / provinceName are copied from a bound side only. A six digit
    # `province` value is already a code; a name is never converted into one.
    province_code = None
    province_name = None
    province_code_source = "unstated"
    if CODE_RE.match(province):
        province_code = province
        province_code_source = "event.province"
    for side in (after, before):
        if side is None:
            continue
        if province_code is None and CODE_RE.match(side["provinceCode"]):
            province_code = side["provinceCode"]
            province_code_source = "bound-side"
        if province_name is None and side["provinceName"]:
            province_name = side["provinceName"]
            break
    if province_name is None and province and not CODE_RE.match(province):
        province_name = province

    row = {
        "schema": ROW_SCHEMA,
        "ordinal": ordinal,
        "id": event_id,
        "year": year,
        "type": text_of(item, "type"),
        "title": text_of(item, "title"),
        "level": level,
        # Subject name/code exactly as the published event states them.
        "name": text_of(item, "name"),
        "code": subject_code if CODE_RE.match(subject_code) else (subject_code or None),
        "province": province or None,
        "provinceCode": province_code,
        "provinceName": province_name,
        "provinceCodeSource": province_code_source,
        "beforeName": text_of(item, "beforeName") or None,
        "beforeCode": text_of(item, "beforeCode") or None,
        "afterName": text_of(item, "afterName") or None,
        "afterCode": text_of(item, "afterCode") or None,
        "source": text_of(item, "source") or None,
        "before": before,
        "after": after,
        "when": {
            "year": year,
            "basis": "first-annual-snapshot-after-change",
            "calendarDate": None,
            "note": "事件年份为变更生效后的首个年度快照；正文批复日期请查 source 原文，本接口不解析自由文本中的日期",
        },
        "identityBinding": {
            "before": before is not None,
            "after": after is not None,
            "both": before is not None and after is not None,
            "neither": before is None and after is None,
        },
    }
    return row


def add_selector(selectors: dict, bucket: str, key: str, ordinal: int) -> None:
    if not key:
        return
    selectors.setdefault(bucket, {}).setdefault(key, []).append(ordinal)


def build_index(doc: list, source_raw: bytes, source_name: str) -> tuple[dict, list[dict]]:
    rows = [build_row(item, index) for index, item in enumerate(doc)]
    # Deterministic order: year ascending, then id (binary compare).
    rows.sort(key=lambda row: (row["year"], row["id"]))
    for ordinal, row in enumerate(rows):
        row["ordinal"] = ordinal
    ids = [row["id"] for row in rows]
    if len(set(ids)) != len(ids):
        raise BuildError("source_invalid", "event ids are not unique")

    selectors: dict[str, dict[str, list[int]]] = {
        "codes": {}, "names": {}, "featureIds": {}, "provinceCodes": {}, "provinceNames": {}, "years": {},
    }
    side_counts = {"before": 0, "after": 0, "both": 0, "neither": 0}
    level_counts = {level: 0 for level in LEVELS}
    type_values: dict[str, int] = {}
    for row in rows:
        ordinal = row["ordinal"]
        add_selector(selectors, "years", str(row["year"]), ordinal)
        level_counts[row["level"]] += 1
        if row["type"]:
            type_values[row["type"]] = type_values.get(row["type"], 0) + 1
        # Every name the published event states, so historical/已废止 names are
        # searchable without inventing a global alias table.
        for key in (row["name"], row["beforeName"], row["afterName"]):
            add_selector(selectors, "names", key or "", ordinal)
        # Every six digit code the published event states. Non-six-digit values
        # (empty or legacy) never enter the code selector, so a code query can
        # never match a non-code.
        for key in (row["code"], row["beforeCode"], row["afterCode"]):
            if isinstance(key, str) and CODE_RE.match(key):
                add_selector(selectors, "codes", key, ordinal)
        for key in (row["provinceCode"], row["provinceName"], row["province"]):
            if not key:
                continue
            if CODE_RE.match(key):
                add_selector(selectors, "provinceCodes", key, ordinal)
            else:
                add_selector(selectors, "provinceNames", key, ordinal)
        for side in ("before", "after"):
            bound = row[side]
            if bound is None:
                continue
            side_counts[side] += 1
            add_selector(selectors, "featureIds", bound["featureId"], ordinal)
            # A bound side's own name/code is a published fact of that side and
            # is what the runtime matches on; both must be candidates here so
            # the selector can never be narrower than the row predicate.
            add_selector(selectors, "names", bound["name"], ordinal)
            if CODE_RE.match(bound["code"]):
                add_selector(selectors, "codes", bound["code"], ordinal)
            # A bound side's own province code is a published fact; it is
            # indexed so a province query does not depend on the subject row.
            if CODE_RE.match(bound["provinceCode"]):
                add_selector(selectors, "provinceCodes", bound["provinceCode"], ordinal)
            if bound["provinceName"]:
                add_selector(selectors, "provinceNames", bound["provinceName"], ordinal)
        if row["before"] is not None and row["after"] is not None:
            side_counts["both"] += 1
        if row["before"] is None and row["after"] is None:
            side_counts["neither"] += 1

    for bucket in selectors.values():
        for key in bucket:
            bucket[key] = sorted(set(bucket[key]))

    shards = []
    shard_docs = []
    for shard_ordinal, start in enumerate(range(0, len(rows), SHARD_SIZE)):
        chunk = rows[start:start + SHARD_SIZE]
        if not chunk:
            continue
        shard_doc = {"schema": SHARD_SCHEMA, "rows": chunk}
        shard_bytes = canonical_json_bytes(shard_doc)
        shards.append({
            "key": f"region-events/{INDEX_VERSION_PREFIX}/shards/{shard_ordinal:02d}.json",
            "file": f"shards/{shard_ordinal:02d}.json",
            "first": chunk[0]["ordinal"],
            "count": len(chunk),
            "firstYear": chunk[0]["year"],
            "lastYear": chunk[-1]["year"],
            "bytes": len(shard_bytes),
            "sha256": sha256_bytes(shard_bytes),
        })
        shard_docs.append((f"shards/{shard_ordinal:02d}.json", shard_bytes))

    years = sorted({row["year"] for row in rows})
    present = {int(year) for year in selectors["years"]}
    missing = [year for year in range(1949, 2027) if year not in present]
    index = {
        "schema": SCHEMA,
        "indexVersion": INDEX_VERSION_PREFIX,
        "version": f"{INDEX_VERSION_PREFIX}-{sha256_bytes(source_raw)}",
        "generatedAt": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "source": {
            "kind": source_name,
            "sha256": sha256_bytes(source_raw),
            "bytes": len(source_raw),
            "eventCount": len(rows),
            "order": "year-then-id",
        },
        "coverage": {
            "eventYears": {"first": years[0], "last": years[-1], "years": years, "missingYears": missing},
            "publishedEventCount": len(rows),
            "levels": level_counts,
            "sideBinding": side_counts,
            "types": dict(sorted(type_values.items())),
            "notes": [
                "仅统计已公开事件；缺失年份表示该年没有任何已公开事件记录，不等于该年没有行政区划调整",
                "before 为变更前一年（year-1）快照身份，after 为变更当年（year）快照身份；未唯一匹配的一侧保持 null，不做名称/代码相似度推断",
                "provinceCode 仅取自事件自身六位 province 或已绑定侧的 provinceCode；unstated 表示公开事件未给出可核归属",
                "当年代码区分：afterCode 属于 year，beforeCode 属于 year-1，code 为事件主题记录值（可能为空或非六位）",
            ],
        },
        "selectors": selectors,
        "shards": shards,
        "rowCount": len(rows),
    }
    return index, shard_docs


def write_atomic(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--changes-index", required=True, type=Path,
                        help="published changes/index.json (read only)")
    parser.add_argument("--out", required=True, type=Path,
                        help="output root; writes <out>/v1/index.json and <out>/v1/shards/")
    parser.add_argument("--json", action="store_true", help="print the build receipt as JSON")
    args = parser.parse_args(argv)
    try:
        source_raw, doc = read_source(args.changes_index)
        index, shard_docs = build_index(doc, source_raw, "changes/index.json")
        root = args.out / INDEX_VERSION_PREFIX
        write_atomic(root / "index.json", canonical_json_bytes(index))
        for name, raw in shard_docs:
            write_atomic(root / name, raw)
        receipt = {
            "ok": True,
            "schema": SCHEMA,
            "version": index["version"],
            "out": str(root),
            "rowCount": index["rowCount"],
            "shards": len(index["shards"]),
            "indexBytes": (root / "index.json").stat().st_size,
            "selectorKeys": {bucket: len(keys) for bucket, keys in index["selectors"].items()},
            "coverage": index["coverage"]["eventYears"],
            "sideBinding": index["coverage"]["sideBinding"],
        }
        if args.json:
            print(json.dumps(receipt, ensure_ascii=False, indent=1))
        else:
            print(f"built {receipt['rowCount']} events in {receipt['shards']} shards -> {receipt['out']}")
        return 0
    except BuildError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "error": exc.message}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
