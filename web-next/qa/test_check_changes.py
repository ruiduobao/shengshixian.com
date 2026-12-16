#!/usr/bin/env python3
"""Synthetic tests for qa/check_changes.py.

The fixtures are disposable JSON trees under a temporary directory.  They are
never written into public/changes or runtime/.  Run:

  python -B qa/test_check_changes.py
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import sys
import tempfile
import unittest
from collections import defaultdict
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import check_changes as check  # noqa: E402


def public_record(
    feature_id: str,
    code: str,
    name: str,
    *,
    year: int,
    level: str = "county",
    province_code: str = "110000",
    province_name: str = "北京市",
    kind: str = "市辖区",
) -> dict:
    return {
        "featureId": feature_id,
        "code": code,
        "name": name,
        "level": level,
        "provinceCode": province_code,
        "provinceName": province_name,
        "year": year,
        "kind": kind,
    }


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )


def write_package(
    root: Path,
    year: int,
    search_records: list[dict],
    map_records: list[dict] | None = None,
) -> None:
    """Write a minimal real-shaped YYYY/search.json and feature shards."""
    write_json(root / str(year) / "search.json", {"results": search_records})
    records = search_records if map_records is None else map_records
    grouped: dict[Path, list[dict]] = defaultdict(list)
    for record in records:
        level = record["level"]
        if level == "province":
            path = root / str(year) / "features" / "province" / "all.json"
        else:
            path = (
                root
                / str(year)
                / "features"
                / level
                / f"{record['provinceCode']}.json"
            )
        grouped[path].append(
            {
                "type": "Feature",
                "properties": {
                    name: record.get(name) for name in check.LINK_FIELDS
                },
                "geometry": None,
            }
        )
    for path, features in grouped.items():
        write_json(path, {"type": "FeatureCollection", "features": features})


def make_item(
    year: int,
    before: dict | None,
    after: dict | None,
    representative: dict | None = None,
    **overrides,
) -> dict:
    representative = representative or after or before
    assert representative is not None
    identity = json.dumps(
        [year, before and before["featureId"], after and after["featureId"]],
        separators=(",", ":"),
    )
    item = {
        "id": "diff-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24],
        "year": year,
        "title": f"{representative['name']}：合成测试",
        "type": "name",
        "province": representative["provinceName"],
        "name": representative["name"],
        "code": representative["code"],
        "level": representative["level"],
        "source": "合成测试数据，不对应真实行政事件",
        "beforeName": before["name"] if before else None,
        "beforeCode": before["code"] if before else None,
        "afterName": after["name"] if after else None,
        "afterCode": after["code"] if after else None,
        "before": copy.deepcopy(before),
        "after": copy.deepcopy(after),
    }
    item.update(overrides)
    return item


class ChangeIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ctamap-check-")
        self.root = Path(self._tmp.name)
        self.packages = self.root / "packages"
        self.packages.mkdir()
        self.index = self.root / "index.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_check(self, items: list[dict]) -> check.Report:
        write_json(self.index, items)
        return check.check_index(self.index, self.packages)

    def bind_2020_2021(self, *, before_name="甲县", after_name="甲区"):
        before = public_record(
            "b" * 64, "110221", before_name, year=2020, kind="县"
        )
        after = public_record(
            "a" * 64, "110114", after_name, year=2021, kind="市辖区"
        )
        write_package(self.packages, 2020, [before])
        write_package(self.packages, 2021, [after])
        return before, after

    def test_verified_before_and_after(self):
        before, after = self.bind_2020_2021()
        report = self.run_check([make_item(2021, before, after)])
        self.assertTrue(report.ok, report.findings)
        self.assertEqual(report.side_counts["before"]["verified"], 1)
        self.assertEqual(report.side_counts["after"]["verified"], 1)
        self.assertEqual(report.identity_counts["unique"], 2)
        self.assertEqual(report.search_counts["unique"], 2)
        self.assertEqual(report.map_counts["unique"], 2)

    def test_added_and_removed_events_allow_one_absent_side(self):
        before, after = self.bind_2020_2021()
        added = make_item(2021, None, after)
        removed = make_item(2021, before, None, title="甲县：快照消失")
        removed["type"] = "removed"
        report = self.run_check([added, removed])
        self.assertTrue(report.ok, report.findings)
        self.assertEqual(report.side_counts["before"]["absent"], 1)
        self.assertEqual(report.side_counts["after"]["absent"], 1)
        self.assertEqual(report.side_counts["after"]["verified"], 1)
        self.assertEqual(report.side_counts["before"]["verified"], 1)

    def test_unbound_null_with_unique_identity_is_reported(self):
        before, after = self.bind_2020_2021()
        item = make_item(2021, None, after)
        item["beforeName"] = before["name"]
        item["beforeCode"] = before["code"]
        report = self.run_check([item])
        self.assertFalse(report.ok)
        self.assertEqual(report.identity_counts["unique"], 2)
        self.assertIn("unbound_unique", report.finding_counts())
        self.assertEqual(report.side_counts["before"]["mismatch"], 1)

    def test_ambiguous_identity_is_not_located_but_not_a_failure(self):
        before1 = public_record("b" * 64, "110221", "同名县", year=2020)
        before2 = public_record("c" * 64, "110221", "同名县", year=2020)
        after = public_record("a" * 64, "110114", "甲区", year=2021)
        write_package(self.packages, 2020, [before1, before2])
        write_package(self.packages, 2021, [after])
        item = make_item(2021, None, after)
        item["beforeName"] = "同名县"
        item["beforeCode"] = "110221"
        report = self.run_check([item])
        # An unlinked evidence row with ambiguous identity is counted, not
        # treated as a broken link.
        self.assertTrue(report.ok, report.findings)
        self.assertEqual(report.identity_counts["multiple"], 1)
        self.assertEqual(report.side_counts["before"]["unbound_multi_match"], 1)
        self.assertEqual(report.unbound_counts["multi_match"], 1)
        # A multiple match must not be counted as verified or unlocated.
        self.assertEqual(report.side_counts["before"]["verified"], 0)
        self.assertEqual(report.side_counts["before"]["unbound_unlocated"], 0)

    def test_missing_map_feature_is_unlocated(self):
        before, after = self.bind_2020_2021()
        unrelated = dict(after, featureId="z" * 64, code="110115")
        write_package(self.packages, 2021, [after], map_records=[unrelated])
        report = self.run_check([make_item(2021, before, after)])
        self.assertFalse(report.ok)
        self.assertEqual(report.search_counts["unique"], 2)
        self.assertEqual(report.map_counts["none"], 1)
        self.assertEqual(report.side_counts["after"]["unlocated"], 1)
        self.assertIn("map_none", report.finding_counts())

    def test_map_duplicate_feature_is_multi_match(self):
        before, after = self.bind_2020_2021()
        write_package(self.packages, 2021, [after], map_records=[after, after])
        report = self.run_check([make_item(2021, before, after)])
        self.assertFalse(report.ok)
        self.assertEqual(report.map_counts["multiple"], 1)
        self.assertEqual(report.side_counts["after"]["multi_match"], 1)
        self.assertIn("map_multi", report.finding_counts())

    def test_search_duplicate_feature_is_multi_match(self):
        before, after = self.bind_2020_2021()
        write_package(self.packages, 2021, [after, after])
        report = self.run_check([make_item(2021, before, after)])
        self.assertFalse(report.ok)
        self.assertEqual(report.search_counts["multiple"], 1)
        self.assertEqual(report.identity_counts["multiple"], 1)
        self.assertEqual(report.side_counts["after"]["multi_match"], 1)
        self.assertIn("search_multi", report.finding_counts())

    def test_map_property_mismatch_is_reported(self):
        before, after = self.bind_2020_2021()
        changed = dict(after, kind="县")
        write_package(self.packages, 2021, [after], map_records=[changed])
        report = self.run_check([make_item(2021, before, after)])
        self.assertFalse(report.ok)
        self.assertEqual(report.map_counts["mismatch"], 1)
        self.assertIn("map_link_mismatch", report.finding_counts())

    def test_private_path_is_rejected_without_echo(self):
        before, after = self.bind_2020_2021()
        item = make_item(2021, before, after)
        item["source"] = "\\".join(["C:", "Users", "private-user", "notes", "evidence.txt"])
        write_json(self.index, [item])
        buffer = io.StringIO()
        with redirect_stdout(buffer), redirect_stderr(buffer):
            status = check.main(
                ["--index", str(self.index), "--packages", str(self.packages)]
            )
        text = buffer.getvalue()
        self.assertEqual(status, 1)
        self.assertIn("private_path", text)
        self.assertNotIn("private-user", text)
        self.assertNotIn("C:\\\\Users", text)

    def test_sensitive_extra_field_is_rejected_without_echo(self):
        before, after = self.bind_2020_2021()
        item = make_item(2021, before, after)
        item["token"] = "sk-" + "this-must-not-be-printed-123456"
        write_json(self.index, [item])
        buffer = io.StringIO()
        with redirect_stdout(buffer), redirect_stderr(buffer):
            status = check.main(
                ["--index", str(self.index), "--packages", str(self.packages)]
            )
        text = buffer.getvalue()
        self.assertEqual(status, 1)
        self.assertIn("schema", text)
        self.assertNotIn("sk-this", text)

    def test_sensitive_link_field_is_rejected(self):
        before, after = self.bind_2020_2021()
        item = make_item(2021, before, after)
        item["after"]["password"] = "supersecret"
        report = self.run_check([item])
        self.assertFalse(report.ok)
        self.assertEqual(report.invalid_items, 1)
        self.assertIn("sensitive_field", report.finding_counts())

    def test_missing_required_field_is_schema_error(self):
        before, after = self.bind_2020_2021()
        item = make_item(2021, before, after)
        del item["source"]
        report = self.run_check([item])
        self.assertFalse(report.ok)
        self.assertEqual(report.invalid_items, 1)
        self.assertIn("schema", report.finding_counts())

    def test_duplicate_ids_are_rejected(self):
        before, after = self.bind_2020_2021()
        first = make_item(2021, before, after)
        second = make_item(2021, before, after, title="duplicate")
        report = self.run_check([first, second])
        self.assertFalse(report.ok)
        self.assertEqual(report.invalid_items, 1)
        self.assertIn("duplicate_id", report.finding_counts())

    def test_no_linked_side_is_counted_as_unbound_not_a_failure(self):
        representative = public_record("0" * 64, "110114", "无链接", year=2021)
        item = make_item(
            2021,
            None,
            None,
            representative=representative,
            name="无链接",
            code="",
            level="county",
            province="北京市",
            title="无链接事件",
        )
        report = self.run_check([item])
        self.assertTrue(report.ok, report.findings)
        self.assertEqual(report.unbound_items, 1)
        self.assertEqual(report.side_counts["before"]["absent"], 1)
        self.assertEqual(report.side_counts["after"]["absent"], 1)
        self.assertNotIn("no_linked_side", report.finding_counts())

    def test_string_year_and_semicolon_code_list_are_accepted(self):
        before, after = self.bind_2020_2021()
        item = make_item(2021, None, after)
        item["year"] = "2021"
        item["beforeName"] = "甲县"
        item["beforeCode"] = "110221；110222"
        item["name"] = "甲区"
        item["code"] = "110114"
        report = self.run_check([item])
        # The multi-unit identity is an unbound evidence side, not a schema error.
        self.assertTrue(report.ok, report.findings)
        self.assertEqual(report.invalid_items, 0)
        self.assertEqual(report.unbound_counts["no_match"], 1)
        self.assertEqual(report.side_counts["after"]["verified"], 1)

    def test_bound_link_mismatch_still_fails(self):
        before, after = self.bind_2020_2021()
        item = make_item(2021, before, after)
        item["after"]["name"] = "错误名称"
        report = self.run_check([item])
        self.assertFalse(report.ok)
        self.assertIn("search_link_mismatch", report.finding_counts())

    def test_unbound_cross_province_is_failure(self):
        before = public_record('b' * 64, '120101', '外县', year=2020,
                               province_code='120000', province_name='天津市')
        after = public_record('a' * 64, '110114', '甲区', year=2021)
        write_package(self.packages, 2020, [before])
        write_package(self.packages, 2021, [after])
        item = make_item(2021, None, after, beforeName='外县', beforeCode='120101')
        report = self.run_check([item])
        self.assertFalse(report.ok)
        self.assertIn('unbound_cross_province', report.finding_counts())

    def test_unbound_compound_wrong_code_is_failure(self):
        first = public_record('b' * 64, '110101', '甲县', year=2020)
        second = public_record('c' * 64, '110102', '乙县', year=2020)
        after = public_record('a' * 64, '110114', '甲区', year=2021)
        write_package(self.packages, 2020, [first, second])
        write_package(self.packages, 2021, [after])
        item = make_item(2021, None, after, beforeName='甲县；乙县',
                         beforeCode='110102；110101')
        report = self.run_check([item])
        self.assertFalse(report.ok)
        self.assertEqual(report.finding_counts()['unbound_compound_code_mismatch'], 2)

    def test_unbound_unique_missing_map_is_separate_clue(self):
        before, after = self.bind_2020_2021()
        shard = self.packages / '2020' / 'features' / 'county' / '110000.json'
        shard.unlink()
        item = make_item(2021, None, after, beforeName=before['name'], beforeCode=before['code'])
        report = self.run_check([item])
        self.assertTrue(report.ok, report.findings)
        self.assertEqual(report.side_counts['before']['unbound_missing_map'], 1)
        self.assertEqual(report.unbound_counts['missing_map_clue'], 1)

    def test_province_rename_before_is_not_cross_province(self):
        before = public_record('b' * 64, '450000', '广西旧名', year=2020,
                               level='province', province_code='450000', province_name='广西旧名')
        after = public_record('a' * 64, '450000', '广西新名', year=2021,
                              level='province', province_code='450000', province_name='广西新名')
        write_package(self.packages, 2020, [before])
        write_package(self.packages, 2021, [after])
        report = self.run_check([make_item(2021, before, after)])
        self.assertTrue(report.ok, report.findings)

    def test_unrelated_years_and_shards_are_not_read(self):
        before, after = self.bind_2020_2021()
        (self.packages / "2022").mkdir()
        (self.packages / "2022" / "search.json").write_bytes(b"{not json")
        unrelated = (
            self.packages / "2021" / "features" / "prefecture" / "999999.json"
        )
        unrelated.parent.mkdir(parents=True, exist_ok=True)
        unrelated.write_bytes(b"{not json")
        report = self.run_check([make_item(2021, before, after)])
        self.assertTrue(report.ok, report.findings)

    def test_json_summary_is_machine_readable(self):
        before, after = self.bind_2020_2021()
        write_json(self.index, [make_item(2021, before, after)])
        buffer = io.StringIO()
        with redirect_stdout(buffer), redirect_stderr(buffer):
            status = check.main(
                [
                    "--index",
                    str(self.index),
                    "--packages",
                    str(self.packages),
                    "--json",
                ]
            )
        self.assertEqual(status, 0)
        summary = json.loads(buffer.getvalue())
        self.assertTrue(summary["passed"])
        self.assertEqual(summary["changes"], 1)
        self.assertEqual(summary["sides"]["after"]["verified"], 1)
        self.assertEqual(summary["findings"], {})

    def test_empty_array_is_valid(self):
        report = self.run_check([])
        self.assertTrue(report.ok)
        self.assertEqual(report.changes, 0)
        self.assertEqual(report.valid_items, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
