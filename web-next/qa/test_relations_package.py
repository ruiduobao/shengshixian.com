#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lightweight package_site.py tests for external parent-relation packaging.

Synthetic fixtures only; esbuild bundling is replaced by a tiny wrapper-compatible
stub so no full site build or node_modules is required.
Run: python -B -X utf8 qa/test_relations_package.py -v
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WEB_NEXT = Path(__file__).resolve().parent.parent
CLOUD = WEB_NEXT / "cloud"
for entry in (str(WEB_NEXT), str(CLOUD)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import package_site as ps  # noqa: E402
import relations_reader  # noqa: E402

SOURCE_VERSION = "a" * 64


def write_relation_tree(root: Path, *, source_version=SOURCE_VERSION, tamper_pin=False,
                        extra_file=False, index_province_feature=True,
                        shard_province_feature=True) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    manifest = []
    years = {}
    for year, province in ((2026, "110000"), (2025, "310000")):
        doc = {
            "schema": relations_reader.FILE_SCHEMA,
            "year": year,
            "sourceVersionId": source_version,
            "prefectures": {},
            "counties": {"county-1": {"parentFeatureId": "pref-1",
                                       "relationStatus": "resolved_prefecture"}},
        }
        if shard_province_feature:
            doc["provinceFeatureId"] = f"prov-{year}"
        raw = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        rel = f"by-year/{year}/{province}.json"
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        manifest.append(rel)
        sha = hashlib.sha256(raw).hexdigest() if not tamper_pin else "0" * 64
        entry = {"key": rel, "bytes": len(raw), "sha256": sha}
        if index_province_feature:
            entry["provinceFeatureId"] = f"prov-{year}"
        years[str(year)] = {province: entry}
    index = {"schema": relations_reader.INDEX_SCHEMA, "sourceVersionId": source_version,
             "years": years}
    index_raw = json.dumps(index, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    (root / "index.json").write_bytes(index_raw)
    if extra_file:
        (root / "generate.py").write_text("print(1)\n", encoding="utf-8")
    total = len(index_raw) + sum((root / rel).stat().st_size for rel in manifest)
    return {
        "files": len(manifest) + 1,
        "bytes": total,
        "rels": ["index.json", *manifest],
        "sourceVersionId": source_version,
        "indexSha256": hashlib.sha256(index_raw).hexdigest(),
    }


def fake_bundle(_worker: Path, target: Path, _root: Path) -> None:
    target.write_text(
        "const w = { async fetch() { return new Response('ok'); } };\n"
        "export { w as default };\n",
        encoding="utf-8",
    )


class PackageRelationsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ctamap_rel_pkg_")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def make_fixture(self, work_name: str = "") -> dict:
        root = (self.base / work_name / "root") if work_name else (self.base / "root")
        legacy = root / "legacy"
        dist = root / "dist"
        public = root / "public-pages"
        self._write(legacy / "index.html", "<!-- ctamap-legacy-twikoo-loader -->\nLEGACY HOME")
        self._write(legacy / "assets" / "ctamap-legacy-comments" / "twikoo.js", "// loader\n")
        self._write(legacy / "relations" / "index.json", '{"schema":"legacy-decoy"}')
        self._write(dist / "index.html", "<!doctype html>NEW HOME")
        self._write(dist / "assets" / "app.js", "console.log('new');\n")
        self._write(dist / "relations" / "index.json", '{"schema":"dist-decoy"}')
        self._write(dist / "changes" / "index.json", '["CHANGES"]')
        for year in range(1949, 2027):
            self._write(dist / "changes" / "diffs" / f"{year}.json", f'["DIFF_{year}"]')
        self._write(root / "compat" / "legacy-route-map.json", json.dumps({"aliases": []}))
        self._write(root / "cloud" / "worker.mjs",
                    "export default { async fetch() { return new Response('ok'); } };\n")
        for year in range(1949, 2027):
            self._write(public / "years" / str(year) / "index.html", f"<!doctype html>YEAR {year}")
        return {"root": root, "output": root / "runtime" / "cloud-pages", "public": public}

    @staticmethod
    def _write(path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def _env(self, **overrides):
        values = {
            "CTAMAP_RELATIONS_ROOT": "",
            "CTAMAP_RELATIONS_SOURCE_VERSION_ID": "",
            "CTAMAP_RELATIONS_INDEX_SHA256": "",
            "CTAMAP_PATHS_FILE": "",
        }
        values.update(overrides)
        return mock.patch.dict(os.environ, values, clear=False)

    def _build(self, fx, **kwargs):
        with mock.patch.object(ps, "_bundle_worker", side_effect=fake_bundle):
            return ps.build(fx["public"], root=fx["root"], **kwargs)

    def test_without_explicit_root_ignores_implicit_relations_trees(self):
        fx = self.make_fixture()
        with self._env():
            summary = self._build(fx)
        out = fx["output"]
        self.assertTrue(out.is_dir())
        self.assertFalse((out / "relations").exists())
        self.assertEqual(summary["relationsFiles"], 0)
        self.assertEqual(summary["relationsBytes"], 0)
        self.assertIsNone(summary["relationsSourceVersionId"])
        self.assertIsNone(summary["relationsIndexSha256"])
        self.assertNotIn("legacy-decoy", (out / "index.html").read_text(encoding="utf-8"))
        self.assertEqual((out / "changes" / "index.json").read_text(encoding="utf-8"), '["CHANGES"]')

    def test_explicit_root_is_validated_and_copied_byte_identically(self):
        fx = self.make_fixture()
        rel_root = self.base / "external-relations"
        stats = write_relation_tree(rel_root)
        with self._env():
            summary = self._build(
                fx,
                relations_root=rel_root,
                relations_source_version=SOURCE_VERSION,
                relations_index_sha256=stats["indexSha256"],
            )
        out = fx["output"]
        self.assertEqual(summary["relationsFiles"], stats["files"])
        self.assertEqual(summary["relationsBytes"], stats["bytes"])
        self.assertEqual(summary["relationsSourceVersionId"], SOURCE_VERSION)
        self.assertEqual(summary["relationsIndexSha256"], stats["indexSha256"])
        for rel in stats["rels"]:
            self.assertEqual((out / "relations" / rel).read_bytes(),
                             (rel_root / rel).read_bytes(), rel)
        self.assertNotIn("dist-decoy", (out / "relations" / "index.json").read_text(encoding="utf-8"))

    def test_bad_or_missing_root_pin_and_fields_fail_closed(self):
        rel_root = self.base / "bad-root"
        stats_ok = write_relation_tree(rel_root)
        rel_bad = self.base / "bad-pin"
        write_relation_tree(rel_bad, tamper_pin=True)
        rel_extra = self.base / "bad-extra"
        write_relation_tree(rel_extra, extra_file=True)
        rel_version = self.base / "bad-version"
        write_relation_tree(rel_version, source_version="b" * 64)
        rel_province = self.base / "bad-province"
        write_relation_tree(rel_province, index_province_feature=False)

        cases = [
            ({"relations_root": self.base / "missing", "relations_source_version": SOURCE_VERSION},
             "missing or not a regular directory"),
            # Root configured but pin missing -> REQUIRED (real counterexample).
            ({"relations_root": rel_root}, "sourceVersionId pin is required"),
            ({"relations_root": rel_bad, "relations_source_version": SOURCE_VERSION},
             "pin mismatch"),
            ({"relations_root": rel_extra, "relations_source_version": SOURCE_VERSION},
             "unexpected files"),
            ({"relations_root": rel_version, "relations_source_version": SOURCE_VERSION},
             "sourceVersionId mismatch"),
            ({"relations_root": rel_root, "relations_source_version": SOURCE_VERSION,
              "relations_index_sha256": "0" * 64}, "sha256 mismatch"),
            ({"relations_root": rel_province, "relations_source_version": SOURCE_VERSION},
             "provinceFeatureId"),
        ]
        for kwargs, pattern in cases:
            fx = self.make_fixture()
            with self.subTest(pattern=pattern):
                with self._env():
                    with self.assertRaisesRegex(ps.PackageError, pattern):
                        self._build(fx, **kwargs)
                self.assertFalse(fx["output"].exists())

        # Missing provinceFeatureId in the shard (not only index) also fails closed.
        fx_shard_province = self.make_fixture()
        shard_province = self.base / "bad-shard-province"
        write_relation_tree(shard_province, shard_province_feature=False)
        with self._env():
            with self.assertRaisesRegex(ps.PackageError, "provinceFeatureId"):
                self._build(fx_shard_province, relations_root=shard_province,
                            relations_source_version=SOURCE_VERSION)
        self.assertFalse(fx_shard_province["output"].exists())

        # Control: the untampered tree with matching pins still builds.
        fx = self.make_fixture()
        with self._env():
            summary = self._build(fx, relations_root=rel_root,
                                  relations_source_version=SOURCE_VERSION,
                                  relations_index_sha256=stats_ok["indexSha256"])
        self.assertEqual(summary["relationsFiles"], stats_ok["files"])
        self.assertEqual(summary["relationsIndexSha256"], stats_ok["indexSha256"])

    def test_env_root_and_matching_version_pin_are_supported(self):
        fx = self.make_fixture()
        rel_root = self.base / "env-relations"
        stats = write_relation_tree(rel_root)
        with self._env(CTAMAP_RELATIONS_ROOT=str(rel_root),
                       CTAMAP_RELATIONS_SOURCE_VERSION_ID=SOURCE_VERSION,
                       CTAMAP_RELATIONS_INDEX_SHA256=stats["indexSha256"]):
            summary = self._build(fx)
        self.assertEqual(summary["relationsFiles"], stats["files"])
        self.assertEqual(summary["relationsSourceVersionId"], SOURCE_VERSION)
        self.assertEqual(summary["relationsIndexSha256"], stats["indexSha256"])

        # Env root with mismatched pin fails closed.
        fx2 = self.make_fixture("env-mismatch")
        with self._env(CTAMAP_RELATIONS_ROOT=str(rel_root),
                       CTAMAP_RELATIONS_SOURCE_VERSION_ID="b" * 64):
            with self.assertRaisesRegex(ps.PackageError, "sourceVersionId mismatch"):
                self._build(fx2)
        self.assertFalse(fx2["output"].exists())


if __name__ == "__main__":
    unittest.main()
