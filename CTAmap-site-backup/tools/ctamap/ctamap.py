#!/usr/bin/env python3
"""统一读取 CTAmap 时态区划库，并转发导出与众包命令。"""

import argparse
import csv
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from importlib import import_module
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_DB = ROOT / "data" / "ctamap.sqlite"
LEVELS = ("province", "prefecture", "county")
LEVEL_FIELDS = {"province": "省级", "prefecture": "地级", "county": "县级"}
DELEGATES = {"export": "export_year", "contribute": "contribute"}
COMPARE_COLUMNS = (
    "change", "year_before", "year_after", "revision_before", "revision_after", "level",
    "entity_id", "feature_id_before", "feature_id_after", "code_before", "code_after",
    "name_before", "name_after", "geometry_id_before", "geometry_id_after", "fields_changed",
)


def positive_int(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("须为正整数")
    return value


def build_parser():
    parser = argparse.ArgumentParser(description="CTAmap 时态区划系统 v1", allow_abbrev=False)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="数据库文件，默认 data/ctamap.sqlite")
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="查看来源、几何去重和数据库修订")
    status.add_argument("--sources", action="store_true", help="列出所有原始年度层路径及 SHA-256")

    query = commands.add_parser("query", help="按地名、代码或年度要素 ID 查询")
    selectors = query.add_mutually_exclusive_group(required=True)
    selectors.add_argument("--name", help="地名子串")
    selectors.add_argument("--code", help="区划代码，精确匹配")
    selectors.add_argument("--feature-id", help="单年单层的要素 ID")
    query.add_argument("--year", type=int, help="元旦观测年")
    query.add_argument("--level", choices=LEVELS, help="查名称或代码时默认为 county")
    query.add_argument("--revision", type=positive_int, help="数据库修订号，默认最新已接受修订")
    query.add_argument("--limit", type=positive_int, default=20, help="最多显示多少行，默认 20")

    entity = commands.add_parser("entity", help="按稳定实体 ID 查看历年轨迹和有据谱系")
    entity.add_argument("entity_id")
    entity.add_argument("--revision", type=positive_int, help="数据库修订号，默认最新已接受修订")

    compare = commands.add_parser("compare", help="比较两个观测年或同一观测年的两次数据库修订")
    compare.add_argument("year", type=int, help="起始元旦观测年")
    compare.add_argument("other_year", type=int, nargs="?", help="目标观测年，无修订参数时默认下一年")
    compare.add_argument("--level", choices=LEVELS, default="county", help="默认 county")
    compare.add_argument("--from-revision", type=positive_int, help="起始数据库修订号")
    compare.add_argument("--to-revision", type=positive_int, help="目标数据库修订号")
    compare.add_argument("--entity-id", help="只比较指定实体")
    compare.add_argument("--limit", type=positive_int, default=15, help="终端最多显示的差异行数，默认 15")
    compare.add_argument("--csv", type=Path, help="将全部差异写入一个新的 UTF-8 CSV 文件")

    commands.add_parser("export", add_help=False, help="转发年度 GeoPackage 导出，运行 export --help 查看参数")
    commands.add_parser("contribute", add_help=False, help="转发众包与审核命令，运行 contribute --help 查看参数")
    return parser


def write_json(data):
    print(json.dumps(data, ensure_ascii=False, indent=2))


def resolve_revision(conn, store, revision):
    head = store.latest_accepted_revision(conn)
    if revision is None:
        return head
    if revision > head or conn.execute(
        "SELECT 1 FROM revision WHERE revision_id = ?", (revision,)
    ).fetchone() is None:
        raise ValueError(f"数据库没有已接受修订 {revision}，当前发布头为 {head}")
    return revision


def require_year(conn, year, level=None):
    if level is None:
        present = conn.execute("SELECT 1 FROM snapshot WHERE year = ?", (year,)).fetchone()
    else:
        present = conn.execute("SELECT 1 FROM layer WHERE year = ? AND level = ?", (year, level)).fetchone()
    if present is None:
        suffix = f" {level}" if level else ""
        raise ValueError(f"没有 T{year}{suffix} 元旦观测")


def show_status(conn, store, args):
    revisions = conn.execute(
        "SELECT revision_id, parent_revision, created_at, message FROM revision ORDER BY revision_id"
    )
    layers = conn.execute("SELECT count(*), sum(row_count) FROM layer").fetchone()
    years = [row[0] for row in conn.execute("SELECT year FROM snapshot ORDER BY year")]
    references, used_geometries = conn.execute(
        "SELECT count(geometry_id), count(DISTINCT geometry_id) FROM feature"
    ).fetchone()
    geometry_objects = conn.execute("SELECT count(*) FROM geometry").fetchone()[0]
    sources = {key: value for key, value in conn.execute("SELECT name, value FROM metadata ORDER BY name")}
    result = {
        "database": str(args.db),
        "schema_version": conn.execute("PRAGMA user_version").fetchone()[0],
        "source_baseline": "CTAmap P2 / T1990–T2026 / revision 1",
        "metadata": sources,
        "observation_years": years,
        "layers": layers[0],
        "base_features": layers[1],
        "geometry_deduplication": {
            "base_geometry_references": references,
            "distinct_geometries_used_by_base": used_geometries,
            "base_repeated_references": references - used_geometries,
            "stored_geometry_objects_all_revisions": geometry_objects,
        },
        "latest_accepted_revision": store.latest_accepted_revision(conn),
        "revisions": [dict(row) for row in revisions],
    }
    if args.sources:
        result["sources"] = [dict(row) for row in conn.execute(
            "SELECT year, level, source_path, source_sha256, row_count "
            "FROM layer ORDER BY year, level"
        )]
    write_json(result)


def observation(row):
    props = row["properties"]
    field = LEVEL_FIELDS[row["level"]]
    if row["level"] == "province":
        name = props.get("省") or props.get("地名") or props.get(field)
        code = props.get(f"{field}码") or props.get("区划码")
    else:
        name = props.get("地名") or props.get(field)
        code = props.get("区划码") or props.get(f"{field}码")
    if isinstance(code, float) and code.is_integer():
        code = int(code)
    return {
        "year": row["year"],
        "level": row["level"],
        "source_fid": row["source_fid"],
        "feature_id": row["feature_id"],
        "entity_id": row["entity_id"],
        "name": name,
        "code": None if code is None else str(code),
        "province": props.get("省级") or props.get("省"),
        "prefecture": props.get("地级"),
        "geometry_id": row["geometry_id"],
    }


def layer_rows(conn, store, year, level, revision):
    return store.read_layer(conn, year, level, revision=revision, include_geometry=False)[1]


def show_query(conn, store, args):
    revision = resolve_revision(conn, store, args.revision)
    if args.feature_id is not None:
        if args.year is not None:
            require_year(conn, args.year, args.level)
        feature_id = args.feature_id.strip()
        if not feature_id:
            raise ValueError("年度要素 ID 不能为空")
        key = conn.execute(
            "SELECT year, level FROM observation WHERE feature_id = ?", (feature_id,)
        ).fetchone()
        results = []
        if key and args.year in (None, key["year"]) and args.level in (None, key["level"]):
            row = store.get_feature(conn, feature_id, revision=revision, include_geometry=False)
            results.append(observation(row))
        write_json({"revision": revision, "results": results, "truncated": False})
        return

    term = (args.name if args.name is not None else args.code).strip()
    if not term:
        raise ValueError("地名或代码不能为空")
    level = args.level or "county"
    if args.year is not None:
        require_year(conn, args.year, level)
    years = conn.execute(
        "SELECT year FROM layer WHERE level = ? AND (? IS NULL OR year = ?) ORDER BY year",
        (level, args.year, args.year),
    )
    results = []
    for (year,) in years:
        for row in layer_rows(conn, store, year, level, revision):
            current = observation(row)
            if args.name is not None:
                matches = term.casefold() in str(current["name"] or "").casefold()
            else:
                matches = term == current["code"]
            if matches:
                results.append(current)
                if len(results) > args.limit:
                    write_json({"revision": revision, "results": results[:args.limit], "truncated": True})
                    return
    write_json({"revision": revision, "results": results, "truncated": False})


def show_entity(conn, store, args):
    revision = resolve_revision(conn, store, args.revision)
    keys = conn.execute(
        "SELECT feature_id FROM observation WHERE entity_id = ? ORDER BY year, level, source_fid",
        (args.entity_id,),
    )
    observations = []
    for (key,) in keys:
        row = store.get_feature(conn, key, revision=revision, include_geometry=False)
        observations.append(observation(row))
    if not observations:
        raise ValueError(f"没有找到实体 {args.entity_id}")
    relations = conn.execute(
        "SELECT r.kind, r.from_feature_id, r.to_feature_id, r.from_entity_id, r.to_entity_id, "
        "f.year AS from_year, t.year AS to_year, r.source, r.detail, r.evidence_status "
        "FROM identity_relation AS r "
        "LEFT JOIN observation AS f ON f.feature_id = r.from_feature_id "
        "LEFT JOIN observation AS t ON t.feature_id = r.to_feature_id "
        "WHERE r.from_entity_id = ? OR r.to_entity_id = ? ORDER BY r.relation_id",
        (args.entity_id, args.entity_id),
    )
    write_json({
        "entity_id": args.entity_id,
        "revision": revision,
        "observations": observations,
        "evidenced_relations": [dict(relation) for relation in relations],
    })


def collect_layer(conn, store, year, level, revision, entity_id):
    if entity_id is not None:
        key = conn.execute(
            "SELECT feature_id FROM observation WHERE year = ? AND level = ? AND entity_id = ?",
            (year, level, entity_id),
        ).fetchone()
        if key is None:
            return {}
        row = store.get_feature(conn, key[0], revision=revision, include_geometry=False)
        return {entity_id: (observation(row), row["properties"])}
    return {
        row["entity_id"]: (observation(row), row["properties"])
        for row in layer_rows(conn, store, year, level, revision)
    }


def differences(before, after, between_years):
    missing = object()
    keys = before[1].keys() | after[1].keys()
    fields = []
    for key in sorted(keys):
        if between_years and key.casefold() in {"fid", "year"}:
            continue
        old, new = before[1].get(key, missing), after[1].get(key, missing)
        if type(old) is not type(new) or old != new:
            fields.append(key)
    if before[0]["geometry_id"] != after[0]["geometry_id"]:
        fields.append("geometry_id")
    return fields


def show_compare(conn, store, args):
    has_revisions = args.from_revision is not None or args.to_revision is not None
    if has_revisions and (args.from_revision is None or args.to_revision is None):
        raise ValueError("比较数据库修订请同时提供 --from-revision 和 --to-revision")
    other_year = args.other_year if args.other_year is not None else args.year + (0 if has_revisions else 1)
    between_years = args.year != other_year
    if between_years and has_revisions and args.from_revision != args.to_revision:
        raise ValueError("比较两次数据库修订需使用同一观测年")
    if not between_years and (not has_revisions or args.from_revision == args.to_revision):
        raise ValueError("比较同一年请指定两个不同的数据库修订号")
    revision_before = resolve_revision(conn, store, args.from_revision)
    revision_after = resolve_revision(conn, store, args.to_revision)
    require_year(conn, args.year, args.level)
    require_year(conn, other_year, args.level)
    before = collect_layer(conn, store, args.year, args.level, revision_before, args.entity_id)
    after = collect_layer(conn, store, other_year, args.level, revision_after, args.entity_id)
    if args.entity_id and not (before or after):
        raise ValueError(f"两次观测均没有指定实体 {args.entity_id}")

    counts = Counter(added=0, removed=0, modified=0)
    rows = []
    for entity_id in sorted(before.keys() | after.keys()):
        old, new = before.get(entity_id), after.get(entity_id)
        fields = []
        if old is None:
            change = "added"
        elif new is None:
            change = "removed"
        else:
            fields = differences(old, new, between_years)
            if not fields:
                continue
            change = "modified"
        counts[change] += 1
        row = {
            "change": change, "year_before": args.year, "year_after": other_year,
            "revision_before": revision_before, "revision_after": revision_after,
            "level": args.level, "entity_id": entity_id, "fields_changed": fields,
        }
        for side, value in (("before", old), ("after", new)):
            for key in ("feature_id", "name", "code", "geometry_id"):
                row[f"{key}_{side}"] = value[0][key] if value else None
        rows.append(row)

    result = {
        "year_before": args.year, "year_after": other_year,
        "revision_before": revision_before, "revision_after": revision_after,
        "level": args.level, "counts": dict(counts),
    }
    if args.csv:
        with args.csv.open("x", encoding="utf-8-sig", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=COMPARE_COLUMNS)
            writer.writeheader()
            for row in rows:
                writer.writerow({**row, "fields_changed": json.dumps(row["fields_changed"], ensure_ascii=False)})
        result["csv"] = str(args.csv)
    else:
        result.update(results=rows[:args.limit], truncated=len(rows) > args.limit)
    write_json(result)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = build_parser()
    args, remaining = parser.parse_known_args(argv)
    # -I excludes the entry-point directory from the module search path.
    sys.path.insert(0, str(ROOT / "src"))
    if args.command in DELEGATES:
        if args.command == "export" and not any(
            value == "--db" or value.startswith("--db=") for value in remaining
        ):
            remaining = ["--db", str(args.db), *remaining]
        if args.command == "contribute" and args.db != DEFAULT_DB:
            parser.error("众包命令请在其子命令中指定数据库，详见 contribute --help")
        return import_module(DELEGATES[args.command]).main(remaining)
    if remaining:
        parser.error(f"未识别的参数 {' '.join(remaining)}")

    import store

    commands = {"status": show_status, "query": show_query, "entity": show_entity, "compare": show_compare}
    try:
        with closing(store.open_db(args.db, readonly=True)) as conn:
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("BEGIN")
            commands[args.command](conn, store, args)
    except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
        parser.exit(2, f"错误：{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
