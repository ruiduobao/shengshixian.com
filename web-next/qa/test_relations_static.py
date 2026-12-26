#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lightweight regression tests for external parent-relation static serving.

Synthetic fixtures only; never reads the 2639 production shards.
Run: python -B -X utf8 qa/test_relations_static.py -v
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

WEB_NEXT = Path(__file__).resolve().parent.parent
SERVER_DIR = WEB_NEXT / "server"
for entry in (str(WEB_NEXT), str(SERVER_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import relations_reader  # noqa: E402
import serve  # noqa: E402

NEW_HOME = '<!doctype html><div id="app">NEW HOME APP</div>'
LEGACY_JSON = '{"schema":"legacy-decoy"}'
SOURCE_VERSION = "a" * 64


def relation_fixture(root: Path, *, year=2026, province="110000",
                     source_version=SOURCE_VERSION, index_source_version=None,
                     shard_source_version=None, tamper_pin=False,
                     index_province_feature=True, shard_province_feature=True) -> dict:
    shard_rel = f"by-year/{year}/{province}.json"
    index_version = source_version if index_source_version is None else index_source_version
    shard_version = source_version if shard_source_version is None else shard_source_version
    doc = {
        "schema": relations_reader.FILE_SCHEMA,
        "year": year,
        "sourceVersionId": shard_version,
        "prefectures": {
            "pref-1": {
                "parentFeatureId": f"prov-{year}",
                "relationStatus": "resolved_province",
                "childCount": 1,
                "noLowerLevel": False,
                "childrenStatus": "has_children",
            }
        },
        "counties": {
            "county-1": {
                "parentFeatureId": "pref-1",
                "relationStatus": "resolved_prefecture",
            }
        },
    }
    if shard_province_feature:
        doc["provinceFeatureId"] = f"prov-{year}"
    raw = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    shard = root / shard_rel
    shard.parent.mkdir(parents=True, exist_ok=True)
    shard.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    if tamper_pin:
        sha = "0" * 64
    entry = {
        "key": shard_rel,
        "bytes": len(raw),
        "sha256": sha,
    }
    if index_province_feature:
        entry["provinceFeatureId"] = f"prov-{year}"
    index = {
        "schema": relations_reader.INDEX_SCHEMA,
        "sourceVersionId": index_version,
        "years": {str(year): {province: entry}},
    }
    index_raw = json.dumps(index, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    (root / "index.json").write_bytes(index_raw)
    return {
        "shard_rel": shard_rel,
        "index_raw": index_raw,
        "shard_raw": raw,
        "index_sha256": hashlib.sha256(index_raw).hexdigest(),
        "bytes": len(raw) + len(index_raw),
    }


def empty_env(**overrides):
    values = {
        "CTAMAP_RELATIONS_ROOT": "",
        "CTAMAP_RELATIONS_SOURCE_VERSION_ID": "",
        "CTAMAP_RELATIONS_INDEX_SHA256": "",
        "CTAMAP_PATHS_FILE": "",
    }
    values.update(overrides)
    return patch.dict(os.environ, values, clear=False)


class RelationsReaderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ctamap_rel_reader_")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "external-relations"
        self.root.mkdir()

    def test_root_and_required_source_version_resolution(self):
        explicit = self.base / "explicit"
        self.assertEqual(
            relations_reader.resolve_root(self.base, explicit), explicit.resolve()
        )
        with empty_env(CTAMAP_RELATIONS_ROOT=str(explicit)):
            self.assertEqual(relations_reader.resolve_root(self.base), explicit.resolve())

        # Root configured without sourceVersionId pin must fail (not optional).
        with empty_env():
            with self.assertRaisesRegex(relations_reader.RelationsDataError, "pin is required"):
                relations_reader.resolve_config(self.base, root=explicit)

        index_sha = "b" * 64
        config = relations_reader.resolve_config(
            self.base, root=explicit, source_version=SOURCE_VERSION, index_sha256=index_sha
        )
        self.assertEqual(config.root, explicit.resolve())
        self.assertEqual(config.source_version, SOURCE_VERSION)
        self.assertEqual(config.index_sha256, index_sha)

        # paths.json supplies root + sourceVersionId + optional index sha.
        config_path = self.base / "paths.json"
        config_path.write_text(json.dumps({
            "CTAMAP_RELATIONS_ROOT": "configured",
            "CTAMAP_RELATIONS_SOURCE_VERSION_ID": SOURCE_VERSION,
            "CTAMAP_RELATIONS_INDEX_SHA256": index_sha,
        }), encoding="utf-8")
        with empty_env(CTAMAP_PATHS_FILE=str(config_path)):
            config = relations_reader.resolve_config(self.base)
            self.assertEqual(config.root, (self.base / "configured").resolve())
            self.assertEqual(config.source_version, SOURCE_VERSION)
            self.assertEqual(config.index_sha256, index_sha)

        # No root configured -> None; no pin required.
        with empty_env():
            self.assertIsNone(relations_reader.resolve_config(self.base))
            self.assertIsNone(relations_reader.resolve_root(self.base))

        # Malformed pin lengths fail closed.
        with self.assertRaisesRegex(relations_reader.RelationsDataError, "sourceVersionId is invalid"):
            relations_reader.resolve_config(self.base, root=explicit, source_version="not-a-sha")
        with self.assertRaisesRegex(relations_reader.RelationsDataError, "sha256 pin is invalid"):
            relations_reader.resolve_config(
                self.base, root=explicit, source_version=SOURCE_VERSION,
                index_sha256="not-a-sha",
            )

    def test_validate_tree_pins_schema_and_unexpected_files(self):
        fixture = relation_fixture(self.root)
        info = relations_reader.validate_relations_tree(
            self.root, expected_version=SOURCE_VERSION,
            expected_index_sha256=fixture["index_sha256"],
        )
        self.assertEqual(info["files"], 2)
        self.assertEqual(info["byYearFiles"], 1)
        self.assertEqual(info["bytes"], fixture["bytes"])
        self.assertEqual(info["sourceVersionId"], SOURCE_VERSION)
        self.assertEqual(info["indexSha256"], fixture["index_sha256"])

        # Required sourceVersionId pin: missing / mismatch / invalid all fail.
        with empty_env():
            with self.assertRaisesRegex(relations_reader.RelationsDataError, "pin is required"):
                relations_reader.validate_relations_tree(self.root)
        with self.assertRaisesRegex(relations_reader.RelationsDataError, "sourceVersionId mismatch"):
            relations_reader.validate_relations_tree(self.root, expected_version="b" * 64)
        with self.assertRaisesRegex(relations_reader.RelationsDataError, "sourceVersionId is invalid"):
            relations_reader.validate_relations_tree(self.root, expected_version="short")

        # Optional index.json sha pin mismatch fails closed.
        with self.assertRaisesRegex(relations_reader.RelationsDataError, "sha256 mismatch"):
            relations_reader.validate_relations_tree(
                self.root, expected_version=SOURCE_VERSION,
                expected_index_sha256="0" * 64,
            )

        (self.root / "generate.py").write_text("print(1)\n", encoding="utf-8")
        with self.assertRaisesRegex(relations_reader.RelationsDataError, "unexpected files"):
            relations_reader.validate_relations_tree(self.root, expected_version=SOURCE_VERSION)
        (self.root / "generate.py").unlink()

        bad = self.base / "bad-pin"
        bad.mkdir()
        relation_fixture(bad, tamper_pin=True)
        with self.assertRaisesRegex(relations_reader.RelationsDataError, "pin mismatch"):
            relations_reader.validate_relations_tree(bad, expected_version=SOURCE_VERSION)

        bad_key = self.base / "bad-key"
        bad_key.mkdir()
        relation_fixture(bad_key)
        index_path = bad_key / "index.json"
        data = json.loads(index_path.read_text(encoding="utf-8"))
        data["years"]["2026"]["110000"]["key"] = "by-year/2025/110000.json"
        index_path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(relations_reader.RelationsDataError, "key does not match|pin mismatch|missing"):
            relations_reader.validate_relations_tree(bad_key, expected_version=SOURCE_VERSION)

        # provinceFeatureId is required in index and shard (cross-province hardening).
        no_index_province = self.base / "no-index-province"
        no_index_province.mkdir()
        relation_fixture(no_index_province, index_province_feature=False)
        with self.assertRaisesRegex(relations_reader.RelationsDataError, "provinceFeatureId"):
            relations_reader.validate_relations_tree(no_index_province, expected_version=SOURCE_VERSION)

        no_shard_province = self.base / "no-shard-province"
        no_shard_province.mkdir()
        relation_fixture(no_shard_province, shard_province_feature=False)
        with self.assertRaisesRegex(relations_reader.RelationsDataError, "provinceFeatureId"):
            relations_reader.validate_relations_tree(no_shard_province, expected_version=SOURCE_VERSION)

    def test_source_version_hex_case_equivalence_format_and_content(self):
        lower = "a1" * 32
        upper = lower.upper()
        mixed = ("aB" * 32)

        # Uppercase and mixed-case 64-hex are equivalent to lowercase in index/shard/pin.
        for name, index_version, shard_version, pin, normalized in (
            ("upper-both", upper, upper, lower, lower),
            ("index-lower-shard-upper", lower, upper, upper, lower),
            ("index-upper-shard-lower", upper, lower, lower, lower),
            ("mixed-case", mixed, mixed, mixed.lower(), mixed.lower()),
        ):
            with self.subTest(case=name):
                root = self.base / name
                root.mkdir()
                relation_fixture(root, index_source_version=index_version,
                                 shard_source_version=shard_version)
                info = relations_reader.validate_relations_tree(root, expected_version=pin)
                self.assertEqual(info["sourceVersionId"], normalized)
                store = relations_reader.RelationStore(root, expected_version=pin)
                path, doc = store.load_shard(2026, "110000")
                self.assertEqual(doc["sourceVersionId"], shard_version)
                self.assertTrue(path.is_file())

        # Format violations: non-64-hex / wrong length are rejected.
        bad_index_format = self.base / "bad-index-format"
        bad_index_format.mkdir()
        relation_fixture(bad_index_format, index_source_version="g" * 64)
        with self.assertRaisesRegex(relations_reader.RelationsDataError, "sourceVersionId is invalid"):
            relations_reader.validate_relations_tree(bad_index_format, expected_version=lower)

        for bad_shard in ("a1" * 31, "g" * 64, ""):
            with self.subTest(bad_shard=bad_shard):
                root = self.base / ("bad-shard-" + str(len(bad_shard)))
                root.mkdir(exist_ok=True)
                relation_fixture(root, index_source_version=lower,
                                 shard_source_version=bad_shard)
                store = relations_reader.RelationStore(root, expected_version=lower)
                with self.assertRaisesRegex(relations_reader.RelationsDataError, "sourceVersionId"):
                    store.load_shard(2026, "110000")

        # Different valid content must be rejected (case-insensitive compare is not fuzzy).
        different = self.base / "different-content"
        different.mkdir()
        relation_fixture(different, index_source_version=lower,
                         shard_source_version="b2" * 32)
        with self.assertRaisesRegex(relations_reader.RelationsDataError, "sourceVersionId mismatch"):
            relations_reader.validate_relations_tree(different, expected_version=lower)

        # Expected pin format is also strict 64-hex.
        with self.assertRaisesRegex(relations_reader.RelationsDataError, "sourceVersionId is invalid"):
            relations_reader.validate_relations_tree(self.root, expected_version="g" * 64)

    def test_errors_never_leak_absolute_root(self):
        with self.assertRaisesRegex(relations_reader.RelationsDataError, "pin is required"):
            relations_reader.RelationStore(self.base / "missing-root")
        missing_store = relations_reader.RelationStore(
            self.base / "missing-root", expected_version=SOURCE_VERSION
        )
        with self.assertRaises(relations_reader.RelationsDataError) as ctx:
            missing_store.validate_tree()
        self.assertNotIn(str(self.base), str(ctx.exception))
        self.assertEqual(ctx.exception.code, "root_missing")


class ServeRelationsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ctamap_rel_serve_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.dist = self.root / "dist"
        self.legacy = self.root / "legacy"
        self.relations = self.root / "params" / "relations"
        self.relations.mkdir(parents=True)
        self._write(self.dist / "index.html", NEW_HOME)
        self._write(self.legacy / "index.html", "<!doctype html>LEGACY HOME</div>")
        # Same-name decoys in implicit locations must never be mounted.
        self._write(self.legacy / "relations" / "index.json", LEGACY_JSON)
        self._write(self.dist / "relations" / "index.json", LEGACY_JSON)
        self._fixture = relation_fixture(self.relations)

        log = serve.LogSink(None, quiet=True)
        modules = serve.ModuleRegistry(
            self.root / "server", log, reload_enabled=False, disabled=True
        )
        self.server = serve.PreviewServer(
            ("127.0.0.1", 0),
            site_root=self.root,
            dist_root=self.dist,
            legacy_root=self.legacy,
            modules=modules,
            log=log,
            max_body=serve.DEFAULT_MAX_BODY,
            relations_root=self.relations,
            relations_source_version=SOURCE_VERSION,
            relations_index_sha256=self._fixture["index_sha256"],
        )
        self.addCleanup(self._close_server)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self.thread.start()

    @staticmethod
    def _write(path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def _close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, path: str, method: str = "GET", headers: dict | None = None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, headers=headers or {})
            response = connection.getresponse()
            body = response.read()
            return response.status, response.headers, body
        finally:
            connection.close()

    def _assert_not_found(self, path: str, method: str = "GET"):
        status, headers, body = self.request(path, method=method)
        self.assertEqual(status, 404, path)
        self.assertIsNone(headers.get("Location"), path)
        text = body.decode("utf-8", errors="replace")
        self.assertNotIn("NEW HOME APP", text, path)
        self.assertNotIn("legacy-decoy", text, path)
        self.assertNotIn(self.root.as_posix(), text, path)
        self.assertNotIn(str(self.relations), text, path)

    def test_index_and_shard_are_exact_bytes_from_explicit_root(self):
        status, headers, body = self.request("/relations/index.json")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/json; charset=utf-8")
        self.assertEqual(headers.get("X-CTAmap-Site"), "next")
        self.assertIsNone(headers.get("X-CTAmap-Legacy"))
        self.assertIsNone(headers.get("Location"))
        self.assertEqual(body, self._fixture["index_raw"])
        self.assertNotIn(b"legacy-decoy", body)

        shard_path = "/relations/" + self._fixture["shard_rel"]
        status, headers, body = self.request(shard_path)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-CTAmap-Site"), "next")
        self.assertEqual(body, self._fixture["shard_raw"])

        status, headers, body = self.request(shard_path, method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(int(headers.get("Content-Length")), len(self._fixture["shard_raw"]))
        self.assertEqual(body, b"")

    def test_unknown_and_malformed_relation_paths_do_not_fallback(self):
        for path in (
            "/relations",
            "/relations/",
            "/relations/index.json/",
            "/relations//index.json",
            "/relations/by-year/2026/999999.json",
            "/relations/by-year/2026/110000.JSON",
            "/relations/by-year/2026/110000.json/",
            "/relations/by-year/2025/110000.json",
            "/relations/by-year/2026/110000.json/extra",
            "/relations/notes.txt",
        ):
            with self.subTest(path=path):
                self._assert_not_found(path)

        status, headers, _body = self.request("/relations/index.json", method="POST")
        self.assertEqual(status, 404)
        self.assertIsNone(headers.get("Location"))

    def test_missing_root_or_shard_degrades_to_404_without_leaking_paths(self):
        self.server.relations_root = None
        with empty_env():
            self._assert_not_found("/relations/index.json")
            self._assert_not_found("/relations/" + self._fixture["shard_rel"])

        # Env var root + required version pin works.
        self.server.relations_source_version = None
        self.server.relations_index_sha256 = None
        with empty_env(
            CTAMAP_RELATIONS_ROOT=str(self.relations),
            CTAMAP_RELATIONS_SOURCE_VERSION_ID=SOURCE_VERSION,
        ):
            status, _headers, body = self.request("/relations/index.json")
            self.assertEqual(status, 200)
            self.assertEqual(body, self._fixture["index_raw"])

        self.server.relations_root = self.relations
        shard = self.relations / self._fixture["shard_rel"]
        saved = shard.read_bytes()
        shard.unlink()
        self._assert_not_found("/relations/" + self._fixture["shard_rel"])
        shard.write_bytes(saved)

    def test_tampered_shard_and_version_mismatch_fail_closed(self):
        shard = self.relations / self._fixture["shard_rel"]
        saved = shard.read_bytes()
        shard.write_bytes(saved + b" ")
        self._assert_not_found("/relations/" + self._fixture["shard_rel"])
        shard.write_bytes(saved)

        # Root configured + missing required pin -> 404.
        self.server.relations_source_version = None
        with empty_env():
            self._assert_not_found("/relations/index.json")
            self._assert_not_found("/relations/" + self._fixture["shard_rel"])

        # Mismatched / invalid pin -> 404; matching env pin -> 200.
        with empty_env(CTAMAP_RELATIONS_SOURCE_VERSION_ID="b" * 64):
            self._assert_not_found("/relations/index.json")
        with empty_env(CTAMAP_RELATIONS_SOURCE_VERSION_ID="short"):
            self._assert_not_found("/relations/index.json")
        with empty_env(CTAMAP_RELATIONS_SOURCE_VERSION_ID=SOURCE_VERSION):
            status, _headers, _body = self.request("/relations/index.json")
            self.assertEqual(status, 200)

        self.server.relations_source_version = SOURCE_VERSION
        # Optional index sha pin mismatch -> 404; matching -> 200.
        self.server.relations_index_sha256 = "0" * 64
        self._assert_not_found("/relations/index.json")
        self.server.relations_index_sha256 = self._fixture["index_sha256"]
        status, _headers, _body = self.request("/relations/index.json")
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
