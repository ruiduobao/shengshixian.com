#!/usr/bin/env python3
"""Build conservative, source-linked leads for uncovered snapshot years.

The database is opened read-only. A date categorised as implementation and
precise to the day is necessary, but is not itself proof of territorial
handover: every generated item is explicitly labelled pending review. The
year is the first subsequent 1 January label; early labels are nominal.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
CHANGES = ROOT / "runtime" / "changes"
PACKAGES = ROOT / "runtime" / "cloud-release" / "packages"
FIELDS = ("id", "year", "title", "type", "province", "name", "code", "level",
          "source", "beforeName", "beforeCode", "afterName", "afterCode")
SAFE_TITLE = re.compile(r"^[\u3400-\u9fffA-Za-z0-9０-９\s、，。；：·（）()〔〕—–－-]+$")
OPS = ("撤销设立", "更名", "改称", "撤销", "设立", "恢复", "并入", "划归", "划入", "划出", "改隶", "调整", "分立", "改设")


def government_url(value: object) -> str | None:
    if not isinstance(value, str) or re.search(r"[\s\\<>\"']", value):
        return None
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port:
            return None
        if not (host == "gov.cn" or host.endswith(".gov.cn")):
            return None
        return value
    except ValueError:
        return None


def source_for(locator: str, urls_json: str) -> str:
    try:
        urls = json.loads(urls_json or "[]")
    except (TypeError, ValueError):
        return ""
    if not isinstance(urls, list):
        return ""
    for raw in urls:
        url = government_url(raw)
        if not url or url not in locator:
            continue
        # Use only the short title immediately preceding the URL, never the
        # following evidence excerpt or local path.
        prefix = locator.split(url, 1)[0].rsplit("；", 1)[-1].strip(" ：:，,。")
        if not prefix or len(prefix) > 50 or not SAFE_TITLE.fullmatch(prefix):
            prefix = "政府公开资料"
        return f"{prefix}；{url}"
    return ""


def normal_title(value: str) -> str:
    return re.sub(r"[^\u3400-\u9fffA-Za-z0-9]", "", value).lower()


def load_events(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig") as f:
        data = json.load(f)
    if not isinstance(data, list) or any(not isinstance(x, dict) for x in data):
        raise ValueError(f"Expected an event array: {path.name}")
    return data


def find_unique_record(packages: Path, year: int, title: str) -> dict | None:
    path = packages / str(year) / "search.json"
    if not path.is_file():
        return None
    with path.open(encoding="utf-8-sig") as f:
        raw = json.load(f)
    rows = raw.get("results", []) if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        raise ValueError(f"Invalid search package for {year}")
    matches = []
    for row in rows:
        if not isinstance(row, dict) or row.get("year") != year:
            continue
        name, code, level = row.get("name"), row.get("code"), row.get("level")
        # Only bind an explicitly named resulting unit, not a place mentioned
        # as the source of a partial transfer (e.g. 通县七乡).
        if (isinstance(name, str) and len(name) >= 2
                and any(title.endswith(prefix + name) for prefix in ("改称", "更名为", "改为", "改", "撤为", "设立", "设"))
                and isinstance(code, str) and re.fullmatch(r"[0-9]{6}", code)
                and level in ("province", "prefecture", "county")
                and isinstance(row.get("provinceName"), str)
                and isinstance(row.get("featureId"), str) and row["featureId"]):
            matches.append(row)
    return matches[0] if len(matches) == 1 else None


def build(db: Path, changes: Path, packages: Path) -> list[dict]:
    existing = load_events(changes / "early.json") + load_events(changes / "modern.json")
    if any(type(e.get("year")) is not int for e in existing):
        raise ValueError("Existing event years must be integers")
    covered = {e["year"] for e in existing}
    existing_titles = {normal_title(str(e.get("title", ""))) for e in existing}
    seen_titles = set(existing_titles)
    result = []
    uri = db.resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as con:
        con.row_factory = sqlite3.Row
        years = {r[0] for r in con.execute("SELECT year FROM r1_year WHERE current_selected=1")}
        rows = con.execute("""
            SELECT e.event_id, e.title_display, e.source_locator, e.source_urls_json,
                   e.post_t2026, d.date_iso
            FROM r1_event e JOIN r1_event_date d ON d.event_id=e.event_id
            WHERE d.field_name='implementation' AND d.claim_type='implementation'
              AND d.precision='day' AND d.date_iso IS NOT NULL
            ORDER BY e.event_id, d.date_iso
        """).fetchall()
        grouped: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            grouped.setdefault(row["event_id"], []).append(row)
        for event_id, claims in grouped.items():
            if len({r["date_iso"] for r in claims}) != 1:
                continue
            r = claims[0]
            if r["post_t2026"] != 0:
                continue
            try:
                date = dt.date.fromisoformat(r["date_iso"])
            except (TypeError, ValueError):
                continue
            # An event dated 1 January is not assumed to precede that day's
            # snapshot. Use the following January, never a snapshot in 2027.
            year = date.year + 1
            if year not in years or year in covered or not 1949 <= year <= 2026:
                continue
            title = (r["title_display"] or "").strip()
            if not title or len(title) > 100 or not SAFE_TITLE.fullmatch(title):
                continue
            if any(x in title for x in ("革委会", "军管会", "时点", "名录", "核查")):
                continue
            key = normal_title(title)
            if not key or key in seen_titles:
                continue
            source = source_for(r["source_locator"] or "", r["source_urls_json"])
            if not source:
                continue
            record = find_unique_record(packages, year, title)
            name = record["name"] if record else ""
            code = record["code"] if record else ""
            province = record["provinceName"] if record else ""
            level = record["level"] if record else ""
            kind = next((x for x in OPS if x in title), "调整")
            if kind == "改称":
                kind = "更名"
            event = dict(zip(FIELDS, (
                "supplement-" + event_id, year,
                f"{title}（{date.isoformat()}事件线索；快照归属待核）",
                kind, province, name, code, level, source, "", "", "", "",
            )))
            result.append(event)
            seen_titles.add(key)
    return sorted(result, key=lambda e: (e["year"], e["id"]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="R1 SQLite database (read-only)")
    parser.add_argument("--changes-dir", type=Path, default=CHANGES)
    parser.add_argument("--packages-dir", type=Path, default=PACKAGES)
    parser.add_argument("--output", type=Path, default=CHANGES / "supplement.json")
    args = parser.parse_args()
    output = args.output.resolve()
    protected = {(args.changes_dir / n).resolve() for n in ("early.json", "modern.json")}
    protected |= {(CHANGES / n).resolve() for n in ("early.json", "modern.json")}
    if output in protected or output == args.db.resolve():
        parser.error("output must not overwrite the input database, early.json or modern.json")
    events = build(args.db, args.changes_dir, args.packages_dir)
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".supplement-", suffix=".tmp", dir=output.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(events, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(temp_name, output)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    print(f"{len(events)} pending leads; snapshot years: {', '.join(map(str, sorted({e['year'] for e in events})))}")


if __name__ == "__main__":
    main()
